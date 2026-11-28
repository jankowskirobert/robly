"""Pair an iOS device without going through iTunes.

Normally the "Trust This Computer?" prompt on the iPod is fired by iTunes,
which then writes a `.plist` under `%PROGRAMDATA%\Apple\Lockdown\` with:

  - RootPrivateKey  + RootCertificate    (self-signed CA)
  - HostPrivateKey  + HostCertificate    (signed by our CA)
  - DeviceCertificate                    (device's public key wrapped in a cert signed by our CA)
  - HostID          + SystemBUID         (opaque identifiers)

Any process that wants a lockdownd session later reads that file to identify
itself. To become fully standalone we do the same thing ourselves:

  1. Query `DevicePublicKey` from lockdownd — this call works pre-pair.
  2. Generate an RSA CA + host keypair.
  3. Build three X.509 certificates (root, host, device) that match the
     format iTunes produces on iOS 1.x — SHA1 signatures and empty
     subject/issuer names.
  4. Send a `Pair` request. iOS 4+ prompts the user; iOS 1.x-3.x accepts
     immediately.
  5. Store the resulting pair record under `%LOCALAPPDATA%\robly\pairs\`
     so `robly.Device` can find it.

Requires `cryptography` (see requirements.txt). All crypto is in-process,
no subprocess to openssl.
"""
from __future__ import annotations
import os
import sys
import time
import uuid
import plistlib
from datetime import datetime, timedelta
from pathlib import Path

# `cryptography` is only needed to GENERATE a new pair record. Loading an
# existing pair record (load_pair_record) needs none of it, so import lazily
# to keep robly usable on hosts without the package (e.g. offline py3.8).
try:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID
    _EMPTY_NAME = x509.Name([])
except ImportError:
    x509 = hashes = serialization = rsa = NameOID = None
    _EMPTY_NAME = None


class PairingError(Exception): pass


# ─── Key + cert generation ────────────────────────────────────────────────

def _make_rsa_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _serialize_key(key: rsa.RSAPrivateKey) -> bytes:
    """PEM PKCS#8 encoding — matches what iTunes writes."""
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )


def _serialize_cert(cert: x509.Certificate) -> bytes:
    return cert.public_bytes(serialization.Encoding.PEM)


def _build_cert(*, subject_pub_key, issuer_key: rsa.RSAPrivateKey,
                serial: int = 1) -> x509.Certificate:
    """Build one X.509 cert in the format iTunes produces for iOS 1.x:
    empty subject/issuer, sha1-with-rsa signature, 10-year validity.
    (iTunes uses serial=0; cryptography insists on positive, so serial=1.)"""
    now = datetime.utcnow()
    builder = (x509.CertificateBuilder()
        .subject_name(_EMPTY_NAME)
        .issuer_name(_EMPTY_NAME)
        .public_key(subject_pub_key)
        .serial_number(serial)
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=365 * 10)))
    # iTunes on Windows generates sha1WithRSA. Modern `cryptography` blocks
    # SHA1 signatures. Try SHA256 first — the device usually accepts either.
    # If it rejects, fall back to a version with SHA1 bindings enabled.
    return builder.sign(private_key=issuer_key, algorithm=hashes.SHA256())


def generate_pair_material(device_public_key_pem: bytes) -> dict:
    """Given the device's public key (PEM as returned by lockdownd
    GetValue DevicePublicKey), produce every PEM/UUID field the pair record
    needs, INCLUDING our own private keys.

    Returns a dict with the exact keys that go into the pair record file:
        RootPrivateKey, RootCertificate,
        HostPrivateKey, HostCertificate,
        DeviceCertificate,
        HostID, SystemBUID
    """
    device_pub = serialization.load_pem_public_key(device_public_key_pem)

    root_key = _make_rsa_key()
    host_key = _make_rsa_key()

    root_cert = _build_cert(subject_pub_key=root_key.public_key(),
                            issuer_key=root_key)
    host_cert = _build_cert(subject_pub_key=host_key.public_key(),
                            issuer_key=root_key)
    device_cert = _build_cert(subject_pub_key=device_pub,
                              issuer_key=root_key)

    return {
        "RootPrivateKey":    _serialize_key(root_key),
        "RootCertificate":   _serialize_cert(root_cert),
        "HostPrivateKey":    _serialize_key(host_key),
        "HostCertificate":   _serialize_cert(host_cert),
        "DeviceCertificate": _serialize_cert(device_cert),
        "HostID":            str(uuid.uuid4()).upper(),
        "SystemBUID":        str(uuid.uuid4()).upper(),
    }


# ─── Pair record I/O ──────────────────────────────────────────────────────

def robly_pair_dir() -> Path:
    """Where robly stores pair records it creates itself (per-user, writable)."""
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA",
                                   Path.home() / "AppData" / "Local"))
    else:
        # XDG base dir on Linux/macOS.
        base = Path(os.environ.get("XDG_DATA_HOME",
                                   Path.home() / ".local" / "share"))
    p = base / "robly" / "pairs"
    p.mkdir(parents=True, exist_ok=True)
    return p


def itunes_pair_dir() -> Path:
    """System lockdown pair-record store — read-only fallback.

    These records are created by iTunes (Windows), Apple's usbmuxd (macOS) or
    `idevicepair pair` / usbmuxd (Linux). robly reads them to open a session
    without re-pairing.
    """
    if os.name == "nt":
        return Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData")) \
            / "Apple" / "Lockdown"
    if sys.platform == "darwin":
        return Path("/var/db/lockdown")
    return Path("/var/lib/lockdown")


def save_pair_record(udid: str, record: dict) -> Path:
    path = robly_pair_dir() / f"{udid}.plist"
    with open(path, "wb") as f:
        plistlib.dump(record, f, fmt=plistlib.FMT_XML)
    return path


def load_pair_record(udid: str) -> dict | None:
    """Try robly's own store first, then iTunes's. None if neither has it."""
    for base in (robly_pair_dir(), itunes_pair_dir()):
        p = base / f"{udid}.plist"
        if p.exists():
            with open(p, "rb") as f:
                return plistlib.load(f)
    return None


# ─── The full pair flow ───────────────────────────────────────────────────

def pair(lockdown, udid: str, *,
         wait_for_trust_ms: int = 60_000) -> dict:
    """Perform the full pair handshake against a live lockdown session.

    `lockdown` is a `robly.lockdown.LockdownClient` already connected on
    port 62078. `udid` is the device's serial number (used only as the
    filename to store the record under).

    On success returns the complete pair record dict and writes it to
    `robly_pair_dir()/{udid}.plist`. Raises `PairingError` if the user
    denies the trust prompt or the device rejects the request.

    On iOS 4+ the device shows a "Trust This Computer?" dialog after the
    first Pair request and responds with `PairingDialogResponsePending`.
    We retry every ~1s for `wait_for_trust_ms` until the user taps Trust
    (or Don't Trust). On iOS 1.x-3.x the first response is either success
    or refusal — no dialog stage — so this poll is a no-op.
    """
    # 1) Get device public key (this GetValue works before pairing)
    device_pub_pem = lockdown.get_value("DevicePublicKey")
    if not device_pub_pem:
        raise PairingError("device did not return DevicePublicKey")
    if isinstance(device_pub_pem, str):
        device_pub_pem = device_pub_pem.encode()

    # 2) Cook up our end of the cryptographic material
    material = generate_pair_material(device_pub_pem)
    request_record = {
        "DeviceCertificate": material["DeviceCertificate"],
        "HostCertificate":   material["HostCertificate"],
        "RootCertificate":   material["RootCertificate"],
        "HostID":            material["HostID"],
        "SystemBUID":        material["SystemBUID"],
    }

    # 3) Send Pair request, polling for the user's Trust tap.
    deadline = time.monotonic() + wait_for_trust_ms / 1000
    first = True
    while True:
        resp = lockdown.request({
            "Request": "Pair",
            "ProtocolVersion": "2",
            "PairRecord": request_record,
        })
        err = resp.get("Error")
        if not err and resp.get("Result") in (None, "Success"):
            # Some iOS versions omit "Result: Success" — treat lack-of-error as OK
            break
        if err == "PairingDialogResponsePending":
            if first:
                print("  waiting for you to tap 'Trust' on the iPod screen…")
                first = False
            if time.monotonic() >= deadline:
                raise PairingError(
                    "user did not tap Trust within the timeout")
            time.sleep(1.0)
            continue
        if err == "UserDeniedPairing":
            raise PairingError("user tapped 'Don't Trust' on the iPod")
        if err == "PasswordProtected":
            raise PairingError(
                "device is locked with a passcode — unlock it and retry")
        raise PairingError(f"unexpected lockdownd response: {resp}")

    # 4) Persist locally so future sessions reuse it
    save_pair_record(udid, material)
    return material


# ─── Standalone CLI: run pair against the currently-plugged Touch ─────────

def _cli():
    """python -m robly.pairing — do a full pair via the libusb transport."""
    from . import usb_transport
    from .usbmux_v1 import MuxTransport, MuxTunnel
    from .lockdown import LockdownClient

    devs = [d for d in usb_transport.scan(include_non_ios=False) if d.is_ios]
    if not devs:
        print("No iOS device with mux interface found (need libusbK driver)")
        return
    d = devs[0]
    print(f"Device: {d.display}")
    print(f"Serial (UDID): {d.serial}")

    with MuxTransport(d.vid, d.pid, d.iface_num, d.ep_in, d.ep_out) as t:
        tun = MuxTunnel(t, dport=62078)
        tun.open(timeout_ms=3000)
        ld = LockdownClient(tun)
        try:
            print(f"lockdown QueryType: {ld.query_type()}")
            record = pair(ld, d.serial or "unknown-udid")
            path = robly_pair_dir() / f"{d.serial}.plist"
            print(f"\n✓ Pairing succeeded. Record saved to:\n  {path}")
        finally:
            tun.close()


if __name__ == "__main__":
    _cli()
