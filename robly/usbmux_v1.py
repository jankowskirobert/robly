"""usbmux protocol version 1 — the on-the-wire framing that iOS 1.x-3.x
devices speak on their bulk mux endpoints.

This is the transport layer that AMDS runs internally: application code
opens "a TCP connection to port 62078 on the phone" via the usbmuxd daemon,
which frames each byte in a v1 mux packet like the one described below and
pumps it across the USB bulk pipe. Newer devices (iOS 4+) speak a plist-
based version 2 instead — we don't implement that here.

Header format (all big-endian, 28 bytes, no trailing data on SYN/ACK):

    uint32 protocol       # 6 = TCP
    uint32 length         # total incl. header (28 + len(payload))
    uint16 sport          # source port (host allocates; we start at 32768)
    uint16 dport          # destination port (e.g. 62078 for lockdownd)
    uint32 seq            # our sequence number (bytes sent so far)
    uint32 ack            # last byte we've acknowledged from peer
    uint8  data_offset    # tcp-style: header size / 4 in the upper 4 bits.
                          # ALWAYS 0x50 for our packets (20-byte TCP part).
                          # Getting this wrong is why old code got RSTs.
    uint8  flags          # TCP-like: SYN=0x02, RST=0x04, ACK=0x10
    uint16 window         # receive window (we don't rate-limit, keep max)
    uint16 checksum       # unused on iOS mux, sent as 0
    uint16 urgent         # unused on iOS mux, sent as 0
    ...payload bytes...

Reverse-engineered from a USBPcap of iTunes 11.2 talking to an iPod Touch 1G
(see scripts/re/parse_usbmux_v1.py). Handshake works exactly like TCP:
host sends SYN → device sends SYN|ACK → host sends ACK → data flows.
"""
from __future__ import annotations
import os
import ctypes
import struct
import threading
import time
from dataclasses import dataclass

PROTOCOL_TCP = 6

# TCP-style flags
FLAG_SYN = 0x02
FLAG_RST = 0x04
FLAG_ACK = 0x10
FLAG_SYN_ACK = FLAG_SYN | FLAG_ACK

HEADER_SIZE = 28
# proto(4) length(4) sport(2) dport(2) seq(4) ack(4) offset(1) flags(1)
# window(2) checksum(2) urgent(2)  = 28 bytes total
_HDR = struct.Struct(">IIHHIIBBHHH")
_TCP_DATA_OFFSET = 0x50   # data_offset = 5 (5*4 = 20-byte TCP header)

DEFAULT_WINDOW = 65535    # max uint16 — advertise a huge window, never rate-limit


class MuxError(Exception): pass


def pack_v1(*, sport: int, dport: int, seq: int, ack: int, flags: int,
            window: int = DEFAULT_WINDOW, payload: bytes = b"") -> bytes:
    """Build one usbmux-v1 packet."""
    total = HEADER_SIZE + len(payload)
    return _HDR.pack(PROTOCOL_TCP, total, sport, dport, seq, ack,
                     _TCP_DATA_OFFSET, flags, window, 0, 0) + payload


@dataclass
class MuxPacket:
    protocol: int
    length:   int
    sport:    int
    dport:    int
    seq:      int
    ack:      int
    flags:    int
    window:   int
    payload:  bytes

    @property
    def is_syn(self) -> bool: return bool(self.flags & FLAG_SYN)
    @property
    def is_ack(self) -> bool: return bool(self.flags & FLAG_ACK)
    @property
    def is_rst(self) -> bool: return bool(self.flags & FLAG_RST)


def parse_v1(data: bytes) -> tuple[MuxPacket | None, int]:
    """Return (packet, bytes_consumed). If not enough data, returns (None, 0)."""
    if len(data) < HEADER_SIZE:
        return None, 0
    proto, length, sport, dport, seq, ack, _off, flags, window, _cs, _urg = \
        _HDR.unpack_from(data, 0)
    if proto != PROTOCOL_TCP:
        raise MuxError(f"unexpected protocol {proto} (expected {PROTOCOL_TCP})")
    if length < HEADER_SIZE or length > 200_000:
        raise MuxError(f"absurd packet length {length}")
    if len(data) < length:
        return None, 0
    payload = bytes(data[HEADER_SIZE:length])
    return MuxPacket(proto, length, sport, dport, seq, ack, flags, window,
                     payload), length


# ── libusb-backed transport ─────────────────────────────────────────────────

def _load_libusb():
    """Load bundled libusb DLL and import usb1."""
    import libusb_package
    ctypes.CDLL(str(libusb_package.get_library_path()))
    os.environ.setdefault("LIBUSB_LIBRARY", str(libusb_package.get_library_path()))
    import usb1  # noqa: E402
    return usb1


class MuxTransport:
    """Owns the libusb device + interface. Handles bulk I/O and demultiplexes
    incoming packets across multiple concurrently-open `MuxTunnel`s.

    Every tunnel registers itself by its host-side `sport` on creation.
    When any tunnel's `recv()` runs out of buffered data it calls
    `pump_once()`, which reads one bulk transfer, parses however many mux
    packets fit in it, and routes each packet's payload to the destination
    tunnel by matching `packet.dport == tunnel.sport`. Packets for tunnels
    we don't know are silently dropped (should be rare — usually only if a
    tunnel was closed but the device sends one last packet).

    Writes are serialized behind a lock — libusb bulk endpoints don't like
    interleaved concurrent writers.
    """
    def __init__(self, vid: int, pid: int, iface_num: int,
                 ep_in: int, ep_out: int):
        self._vid = vid; self._pid = pid
        self._iface = iface_num
        self._ep_in = ep_in; self._ep_out = ep_out

        self._usb1 = _load_libusb()
        self._ctx = self._usb1.USBContext()
        dev = None
        for d in self._ctx.getDeviceList(skip_on_error=True):
            if d.getVendorID() == vid and d.getProductID() == pid:
                dev = d; break
        if dev is None:
            raise MuxError(f"No device VID={vid:04x} PID={pid:04x} on USB")
        self._dev = dev
        self._handle = dev.open()
        self._handle.claimInterface(iface_num)

        self._tunnels: dict[int, MuxTunnel] = {}   # sport → tunnel
        self._write_lock = threading.Lock()

    # ── raw bulk ─────────────────────────────────────────────────────────
    def _raw_write(self, data: bytes, timeout_ms: int = 5000) -> int:
        with self._write_lock:
            return self._handle.bulkWrite(self._ep_out, data, timeout=timeout_ms)

    def _raw_read(self, size: int = 65536, timeout_ms: int = 200) -> bytes:
        try:
            return bytes(self._handle.bulkRead(self._ep_in, size,
                                                timeout=timeout_ms))
        except self._usb1.USBError as e:
            if getattr(e, "value", 0) == -7:  # LIBUSB_ERROR_TIMEOUT
                return b""
            raise

    # Legacy API kept for backwards compat with the direct-write path.
    def write(self, data: bytes, timeout_ms: int = 5000) -> int:
        return self._raw_write(data, timeout_ms)

    def read(self, size: int = 65536, timeout_ms: int = 200) -> bytes:
        return self._raw_read(size, timeout_ms)

    # ── demux ────────────────────────────────────────────────────────────
    def register(self, tunnel: "MuxTunnel"):
        self._tunnels[tunnel.sport] = tunnel

    def unregister(self, tunnel: "MuxTunnel"):
        self._tunnels.pop(tunnel.sport, None)

    def pump_once(self, timeout_ms: int = 200):
        """Read one bulk transfer, dispatch every complete packet to its
        destination tunnel by dport→sport match."""
        raw = self._raw_read(65536, timeout_ms=timeout_ms)
        if not raw:
            return
        offset = 0
        while offset + HEADER_SIZE <= len(raw):
            try:
                pkt, consumed = parse_v1(raw[offset:])
            except MuxError:
                break
            if pkt is None: break
            offset += consumed
            tun = self._tunnels.get(pkt.dport)
            if tun is not None:
                tun._deliver(pkt)

    def close(self):
        try: self._handle.releaseInterface(self._iface)
        except Exception: pass
        try: self._handle.close()
        except Exception: pass
        try: self._ctx.close()
        except Exception: pass

    def __enter__(self): return self
    def __exit__(self, *a): self.close()


# ── TCP-like tunnel ─────────────────────────────────────────────────────────

class MuxTunnel:
    """One TCP-like connection tunneled over the mux bulk endpoints.

    Multiple `MuxTunnel`s can be open on the same `MuxTransport` concurrently.
    Each registers its host-side `sport` with the transport at construction
    time; incoming packets are dispatched to the matching tunnel by
    `packet.dport == tunnel.sport`.
    """
    _next_sport = 32800

    def __init__(self, transport: MuxTransport, dport: int):
        self._t = transport
        MuxTunnel._next_sport += 1
        self.sport = MuxTunnel._next_sport
        self.dport = dport
        self.seq = 0
        self.ack = 0
        self._peer_ack = 0        # highest ack we've seen from peer
        self._rx_buf = bytearray()
        self._alive = True
        self._got_syn_ack = False
        self._t.register(self)

    # ── called by the transport's demux ────────────────────────────────
    def _deliver(self, pkt: MuxPacket):
        """Feed a packet the demux routed to us."""
        if pkt.is_rst:
            self._alive = False
            return
        # Every packet from the peer carries its ack — advance our
        # "highest confirmed" counter so `sendall` can release flow control.
        if pkt.ack > self._peer_ack:
            self._peer_ack = pkt.ack
        if pkt.is_syn and pkt.is_ack and not self._got_syn_ack:
            # Handshake response: peer's initial seq becomes our next ack.
            self.ack = pkt.seq + 1
            self.seq = 1
            self._peer_ack = 1
            self._got_syn_ack = True
            return
        if pkt.payload:
            self._rx_buf.extend(pkt.payload)
            self.ack = pkt.seq + len(pkt.payload)
            # Send bare ACK to keep peer's window advancing.
            try:
                self._t._raw_write(pack_v1(
                    sport=self.sport, dport=self.dport,
                    seq=self.seq, ack=self.ack, flags=FLAG_ACK))
            except Exception:
                self._alive = False

    # ── handshake ──
    def open(self, timeout_ms: int = 3000):
        """Send SYN, pump the transport until we see SYN|ACK, send final ACK."""
        syn = pack_v1(sport=self.sport, dport=self.dport,
                      seq=0, ack=0, flags=FLAG_SYN)
        self._t._raw_write(syn)

        deadline = time.monotonic() + timeout_ms / 1000
        while not self._got_syn_ack and self._alive:
            if time.monotonic() >= deadline:
                raise MuxError(f"handshake timeout to port {self.dport}")
            self._t.pump_once(timeout_ms=200)

        if not self._alive:
            raise MuxError(f"tunnel to port {self.dport} refused (RST)")

        # Final ACK to complete three-way handshake.
        self._t._raw_write(pack_v1(sport=self.sport, dport=self.dport,
                                    seq=self.seq, ack=self.ack, flags=FLAG_ACK))

    # Empirical: iOS 1.x rejects mux packets much bigger than this. iTunes
    # chunks the same way. 8 KiB is well under the limit but big enough to
    # keep throughput close to the raw USB rate.
    MAX_PAYLOAD = 8 * 1024

    # Peek every N packets. Each `pump_once(timeout_ms=1)` acts as both a
    # RST-check and a small pacing pause — the bulk-in read blocks up to
    # 1 ms whether or not the device has anything queued.
    # Empirical calibration on iPod 1G / iOS 1.1.2 through libusbK:
    #   32 → 500 KiB uploads RST-crash
    #    4 → 500 KiB OK, 2 MiB RST-crash after ~128 packets
    #    2 → survives multi-MB, throughput scales linearly:
    #         500 KiB → 544 KiB/s, 2 MiB → 823 KiB/s, 5 MiB → 1007 KiB/s
    _PEEK_EVERY = 2

    # ── socket-like API ──
    def sendall(self, data: bytes):
        """Chunk `data` into mux packets and pump them out.

        iOS 1.x seems to want each mux packet in its own bulk transfer
        (concatenating multiple packets into one bulkWrite gets us RSTs),
        so we call bulkWrite once per packet — but we only peek for
        RST/ACK every _PEEK_EVERY packets, which cuts the per-packet
        overhead by ~30×.

        We deliberately DON'T do TCP-style receive-window blocking:
        iOS piggybacks ACKs on the response, so blocking on `_peer_ack`
        would deadlock (we'd wait for an ACK; device would wait for our
        full command to finish arriving).
        """
        if not self._alive:
            raise MuxError(f"tunnel closed (dport {self.dport})")
        view = memoryview(data)
        packet_no = 0
        for i in range(0, len(view), self.MAX_PAYLOAD):
            chunk = bytes(view[i:i + self.MAX_PAYLOAD])
            pkt = pack_v1(sport=self.sport, dport=self.dport,
                          seq=self.seq, ack=self.ack, flags=FLAG_ACK,
                          payload=chunk)
            self._t._raw_write(pkt)
            self.seq += len(chunk)
            packet_no += 1
            if packet_no % self._PEEK_EVERY == 0:
                self._t.pump_once(timeout_ms=1)
                if not self._alive:
                    raise MuxError(f"tunnel closed by peer mid-send "
                                   f"(dport {self.dport})")

    send = sendall

    def recv(self, n: int, timeout_ms: int = 5000) -> bytes:
        """Return up to `n` bytes. Blocks until at least 1 byte or timeout.
        Data is fed asynchronously by `MuxTransport.pump_once()` (called
        from the polling loop below)."""
        deadline = time.monotonic() + timeout_ms / 1000
        while not self._rx_buf and self._alive:
            if time.monotonic() >= deadline:
                return b""
            self._t.pump_once(timeout_ms=200)
        if not self._rx_buf:
            return b""
        out = bytes(self._rx_buf[:n])
        del self._rx_buf[:n]
        return out

    def discard_buffer(self):
        """Drop whatever is sitting in our receive buffer. Callers use this
        when their protocol has desynced (e.g. AFC got the wrong response
        type) so that stale bytes from a broken exchange don't get parsed
        as the header of the next one."""
        self._rx_buf.clear()

    def close(self):
        if not self._alive:
            self._t.unregister(self); return
        try:
            self._t._raw_write(pack_v1(sport=self.sport, dport=self.dport,
                                        seq=self.seq, ack=self.ack,
                                        flags=FLAG_RST))
        except Exception: pass
        self._alive = False
        self._t.unregister(self)


# ── Quick live test ─────────────────────────────────────────────────────────

def _live_test():
    """Open transport to Touch (via usb_transport scan) and shoot a SYN at
    lockdownd (port 62078). Prints whatever comes back."""
    from . import usb_transport
    devs = usb_transport.scan(include_non_ios=False)
    ios = [d for d in devs if d.is_ios]
    if not ios:
        print("No iOS device with mux interface found. Plug in an iPod Touch.")
        return
    d = ios[0]
    print(f"Using: {d.display}")
    print(f"  iface={d.iface_num}  ep_in={d.ep_in:#04x}  ep_out={d.ep_out:#04x}")

    with MuxTransport(d.vid, d.pid, d.iface_num, d.ep_in, d.ep_out) as t:
        print("Transport open. Handshaking with lockdownd (port 62078)…")
        tun = MuxTunnel(t, dport=62078)
        try:
            tun.open(timeout_ms=3000)
            print(f"  connected! sport={tun.sport}  ack={tun.ack}")
            # lockdownd speaks a plist protocol on top; first thing it usually
            # does is stay quiet until we send a QueryType request. Let's just
            # do a small recv to see if we get anything unsolicited.
            data = tun.recv(4096, timeout_ms=500)
            print(f"  idle recv: {len(data)} bytes")
            if data:
                print(f"  data preview: {data[:80]!r}")
        finally:
            tun.close()


if __name__ == "__main__":
    _live_test()
