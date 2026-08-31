"""hash72 signature for iTunesDB on iOS 4+ / iPod Touch 2G-4G / iPhone 3G-4S.

The mhbd header of every iTunesDB carries a per-device signature at offset
0x72 (46 bytes) that iOS checks before it agrees to display any tracks the
DB advertises. Without a valid hash72 the tracks stay hidden even though
the mhit entries exist and the audio files are on disk.

Algorithm (reverse-engineered by Chris Lee + Christophe Fergeau in libgpod
via `itdb_hash72.c`):

  1. Zero out three fields in the mhbd header:
       0x18  db_id       (8 bytes)
       0x58  hash58      (20 bytes — this is the older signature, not used here)
       0x72  hash72      (46 bytes — the field we're computing)
  2. Set `hashing_scheme` at offset 0x30 to 2 (== ITDB_CHECKSUM_HASH72).
  3. Compute SHA-1 over the entire (zeroed) DB → 20 bytes.
  4. Signature = 0x01 0x00 || random[12] || AES-CBC-encrypt(sha1 || random, iv=iv)
  5. Write the 46-byte signature back at offset 0x72.

Two unknowns per device:
  · `iv`      — 16-byte AES-CBC IV, unique to this iPod. Stable across syncs.
  · `random`  — 12 random bytes; we can pick any value here, it's echoed in
                the signature at bytes 2..13 so the verifier reads them back
                and decrypts using them as input.

Where the IV comes from: iTunes gets it from device's fairplayd but for
robly's purposes it's easier to recover it from an existing valid hash72 —
`extract_iv(itunesdb_bytes)` reverses the AES-CBC to expose the IV that
must have been used to sign this DB. Once cached per-UDID, robly reuses it
for every subsequent write.

Chicken-and-egg: a factory-fresh iPod has no iTunesDB, so no IV to extract.
The user has to sync at least one track via iTunes first; from then on
robly can take over.
"""
from __future__ import annotations
import hashlib
import os
import plistlib
import secrets
import struct
from pathlib import Path

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes


# Hard-coded AES key from libgpod's reverse-engineering of iTunes. Confirmed
# working for iPod Touch 1G/2G/3G/4G, iPhone 3G/4, iPad 1, and several
# Nano / Classic models that use this scheme.
AES_KEY = bytes([
    0x61, 0x8c, 0xa1, 0x0d, 0xc7, 0xf5, 0x7f, 0xd3,
    0xb4, 0x72, 0x3e, 0x08, 0x15, 0x74, 0x63, 0xd7,
])

# mhbd header offsets (from libgpod's _MhbdHeader struct)
OFF_DB_ID   = 0x18   # 8 bytes
OFF_HASHING = 0x30   # 2 bytes  (set to 2 = HASH72)
OFF_HASH58  = 0x58   # 20 bytes (zeroed here; the older hash lives here)
OFF_HASH72  = 0x72   # 46 bytes (zeroed, then filled with signature)

ITDB_CHECKSUM_HASH72 = 2


def _compute_sha1(itdb_data: bytes) -> bytes:
    """SHA-1 of the mhbd-normalised iTunesDB (db_id + both hashes zeroed,
    hashing_scheme forced to 2)."""
    data = bytearray(itdb_data)
    # Zero the three fields we exclude from the hash
    for i in range(OFF_DB_ID,  OFF_DB_ID  + 8):  data[i] = 0
    for i in range(OFF_HASH58, OFF_HASH58 + 20): data[i] = 0
    for i in range(OFF_HASH72, OFF_HASH72 + 46): data[i] = 0
    # Force the hashing scheme flag
    struct.pack_into("<H", data, OFF_HASHING, ITDB_CHECKSUM_HASH72)
    return hashlib.sha1(bytes(data)).digest()


def _aes_cbc_encrypt(iv: bytes, plaintext: bytes) -> bytes:
    cipher = Cipher(algorithms.AES(AES_KEY), modes.CBC(iv))
    enc = cipher.encryptor()
    return enc.update(plaintext) + enc.finalize()


def _aes_ecb_decrypt(ciphertext: bytes) -> bytes:
    cipher = Cipher(algorithms.AES(AES_KEY), modes.ECB())
    dec = cipher.decryptor()
    return dec.update(ciphertext) + dec.finalize()


def hash_generate(sha1: bytes, iv: bytes, random_bytes: bytes) -> bytes:
    """Compose a 46-byte hash72 signature: prefix + random + AES-CBC(sha1||random)."""
    if len(sha1) != 20:
        raise ValueError(f"sha1 must be 20 bytes, got {len(sha1)}")
    if len(iv) != 16:
        raise ValueError(f"iv must be 16 bytes, got {len(iv)}")
    if len(random_bytes) != 12:
        raise ValueError(f"random must be 12 bytes, got {len(random_bytes)}")
    plaintext = sha1 + random_bytes    # 32 bytes = 2 AES blocks
    cipher_text = _aes_cbc_encrypt(iv, plaintext)
    return bytes([0x01, 0x00]) + random_bytes + cipher_text


def hash_extract(signature: bytes, sha1: bytes) -> tuple[bytes, bytes]:
    """Given a valid 46-byte hash72 signature and the SHA-1 of its
    (zeroed-out) iTunesDB, recover the (iv, random) pair the signature was
    built from. Used the first time we see a device, to learn its IV."""
    if len(signature) != 46 or signature[0] != 0x01 or signature[1] != 0x00:
        raise ValueError(f"not a hash72 signature (prefix={signature[:2].hex()})")
    random_bytes = signature[2:14]
    ciphertext   = signature[14:46]  # 32 bytes
    # AES-CBC decryption of block 0: pt[0..15] = AES_ECB_dec(ct[0..15]) XOR iv
    # We know pt[0..15] = sha1[0..15], so iv = AES_ECB_dec(ct[0..15]) XOR sha1[0..15]
    dec0 = _aes_ecb_decrypt(ciphertext[0:16])
    iv = bytes(a ^ b for a, b in zip(dec0, sha1[0:16]))
    return iv, random_bytes


# ─── High-level: sign a whole iTunesDB ──────────────────────────────────────

def sign_hash72(itdb_data: bytes, iv: bytes,
                random_bytes: bytes = None) -> bytes:
    """Return a new iTunesDB bytes with a valid hash72 signature in place.

    `iv` is the per-device 16-byte AES-CBC IV — recover once via
    `extract_iv_from_existing_db()` and cache it.

    `random_bytes` defaults to fresh crypto-quality randomness; you can pass
    in a specific value if you want deterministic output for testing."""
    if random_bytes is None:
        random_bytes = secrets.token_bytes(12)
    sha1 = _compute_sha1(itdb_data)
    signature = hash_generate(sha1, iv, random_bytes)
    out = bytearray(itdb_data)
    out[OFF_HASH72:OFF_HASH72 + 46] = signature
    # Also make sure the hashing scheme flag reflects HASH72
    struct.pack_into("<H", out, OFF_HASHING, ITDB_CHECKSUM_HASH72)
    return bytes(out)


def extract_iv_from_existing_db(itdb_data: bytes) -> bytes:
    """Recover the per-device IV by inspecting an already-signed iTunesDB.
    Raises ValueError if the DB doesn't have a valid hash72 (e.g. it's a
    fresh device that has never been synced)."""
    if itdb_data[:4] != b"mhbd":
        raise ValueError("not an iTunesDB")
    signature = itdb_data[OFF_HASH72:OFF_HASH72 + 46]
    if signature[0] != 0x01 or signature[1] != 0x00:
        raise ValueError(
            "existing DB has no hash72 signature — either it uses a "
            "different signing scheme or the device has never been synced")
    sha1 = _compute_sha1(itdb_data)
    iv, _random = hash_extract(signature, sha1)
    return iv


# ─── Per-device IV caching ──────────────────────────────────────────────────

def _cache_path() -> Path:
    p = Path(os.environ.get("LOCALAPPDATA",
                             Path.home() / "AppData" / "Local")) \
        / "robly" / "hash72_iv.plist"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def load_cached_iv(udid: str) -> bytes | None:
    p = _cache_path()
    if not p.exists(): return None
    try:
        with open(p, "rb") as f: cache = plistlib.load(f)
    except Exception:
        return None
    v = cache.get(udid)
    return v if isinstance(v, bytes) and len(v) == 16 else None


def store_cached_iv(udid: str, iv: bytes) -> None:
    if len(iv) != 16:
        raise ValueError(f"iv must be 16 bytes, got {len(iv)}")
    p = _cache_path()
    cache: dict = {}
    if p.exists():
        try:
            with open(p, "rb") as f: cache = plistlib.load(f) or {}
        except Exception: cache = {}
    cache[udid] = iv
    with open(p, "wb") as f: plistlib.dump(cache, f, fmt=plistlib.FMT_XML)
