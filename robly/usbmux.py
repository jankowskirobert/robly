"""
Pure-Python usbmuxd client — cross-platform.

Everyone speaks the exact same framed-plist usbmuxd protocol; only the local
endpoint differs:

  · Windows  — Apple Mobile Device Service (AMDS) listens on TCP 127.0.0.1:27015.
  · Linux    — the `usbmuxd` daemon (from libimobiledevice) listens on the Unix
               socket /var/run/usbmuxd.
  · macOS    — Apple's built-in usbmuxd listens on /var/run/usbmuxd too.

`USBMUXD_SOCKET_ADDRESS` (libimobiledevice convention: "UNIX:/path" or
"HOST:PORT") overrides the default when set. We bypass any vendor library and
just send framed plist messages over whichever socket applies.
"""
from __future__ import annotations
import os
import socket
import struct
import plistlib
import threading

# Windows AMDS endpoint.
USBMUXD_HOST = "127.0.0.1"
USBMUXD_PORT = 27015
# Default Unix-domain endpoint used by usbmuxd on Linux/macOS.
USBMUXD_UNIX_PATH = "/var/run/usbmuxd"


def usbmuxd_address() -> tuple[str, object]:
    """Resolve the local usbmuxd endpoint.

    Returns ('unix', path) or ('tcp', (host, port)). Honors the
    `USBMUXD_SOCKET_ADDRESS` environment variable first, then falls back to the
    platform default (TCP on Windows, Unix socket elsewhere).
    """
    env = os.environ.get("USBMUXD_SOCKET_ADDRESS")
    if env:
        if env.startswith("UNIX:"):
            return ("unix", env[len("UNIX:"):])
        host, sep, port = env.rpartition(":")
        if sep and port.isdigit():
            return ("tcp", (host, int(port)))
        # Bare path given.
        return ("unix", env)
    if os.name == "nt":
        return ("tcp", (USBMUXD_HOST, USBMUXD_PORT))
    return ("unix", USBMUXD_UNIX_PATH)


# header: <length(4) version(4) message_type(4) tag(4)>  all little-endian
_HDR = struct.Struct("<IIII")
VERSION_PLIST = 1
MSG_PLIST = 8


class MuxError(Exception): pass


class MuxConnection:
    """One framed connection to usbmuxd.  After Connect, the same socket
    transitions to a raw tunneled stream to the device — caller takes it."""

    def __init__(self):
        kind, addr = usbmuxd_address()
        if kind == "unix":
            if not hasattr(socket, "AF_UNIX"):
                raise MuxError("this platform has no AF_UNIX socket support")
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        else:
            self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            self.sock.connect(addr)
        except (FileNotFoundError, ConnectionRefusedError, OSError) as e:
            hint = ("is the `usbmuxd` daemon running? (install libimobiledevice "
                    "/ usbmuxd)" if kind == "unix"
                    else "is Apple Mobile Device Service running? (install iTunes)")
            raise MuxError(f"cannot reach usbmuxd at {addr!r}: {e} — {hint}")
        self._tag = 0
        self._lock = threading.Lock()

    def _next_tag(self) -> int:
        with self._lock:
            self._tag += 1
            return self._tag

    def send_plist(self, payload: dict) -> int:
        body = plistlib.dumps(payload, fmt=plistlib.FMT_XML)
        tag = self._next_tag()
        hdr = _HDR.pack(_HDR.size + len(body), VERSION_PLIST, MSG_PLIST, tag)
        self.sock.sendall(hdr + body)
        return tag

    def recv_plist(self) -> dict:
        hdr = _recv_exact(self.sock, _HDR.size)
        total, version, msg, tag = _HDR.unpack(hdr)
        body = _recv_exact(self.sock, total - _HDR.size)
        if msg != MSG_PLIST:
            raise MuxError(f"unexpected message type {msg}")
        return plistlib.loads(body)

    def request(self, payload: dict) -> dict:
        self.send_plist(payload)
        return self.recv_plist()

    def close(self):
        try: self.sock.close()
        except Exception: pass


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise MuxError("connection closed")
        buf += chunk
    return bytes(buf)


# ── High-level helpers ────────────────────────────────────────────────────────

def list_devices() -> list[dict]:
    """Returns a list of dicts: {DeviceID, SerialNumber, ProductID, ConnectionType, ...}"""
    c = MuxConnection()
    try:
        resp = c.request({
            "MessageType": "ListDevices",
            "ClientVersionString": "robly",
            "ProgName": "robly",
            "kLibUSBMuxVersion": 3,
        })
        out = []
        for d in resp.get("DeviceList", []):
            props = d.get("Properties", {})
            out.append({"DeviceID": props.get("DeviceID"),
                        "SerialNumber": props.get("SerialNumber"),
                        "ProductID": props.get("ProductID"),
                        "ConnectionType": props.get("ConnectionType")})
        return out
    finally:
        c.close()


def connect_tunnel(device_id: int, port: int) -> socket.socket:
    """Open a usbmux Connect to a device port.  Returns a raw socket tunneled
    to the device once the Connect succeeds."""
    c = MuxConnection()
    # usbmuxd expects port in network byte order in the PortNumber field
    port_be = socket.htons(port)
    resp = c.request({
        "MessageType": "Connect",
        "ClientVersionString": "robly",
        "ProgName": "robly",
        "DeviceID": device_id,
        "PortNumber": port_be,
    })
    n = resp.get("Number", -1)
    if n != 0:
        c.close()
        raise MuxError(f"Connect to port {port} failed: Number={n} ({resp})")
    return c.sock  # caller now owns this socket


