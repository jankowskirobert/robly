"""
High-level Device API for robly.

    from robly import find_devices, Device

    devs = find_devices()
    with Device(devs[0]) as dev:
        for f in dev.afc.listdir("/iTunes_Control/Music"):
            print(f)
"""
from __future__ import annotations
import os
import re
import time
import plistlib
import contextlib

from . import usbmux
from .lockdown import LockdownClient, LOCKDOWN_PORT, LockdownError
from .afc import AFCClient, MODE_WRONLY, MODE_RW, LOCK_EX, LOCK_NB, LOCK_UN
from .itunesdb import iTunesDB
from .itunesdb_writer import (add_track,
                              delete_track as _itdb_delete_track,
                              edit_track_metadata,
                              sanitize_leaked_artwork)
from .itunesdb_hash import write_hash58, algo_for_product_type
from .notification_proxy import NotificationProxy
from .mp3_metadata import resolve_metadata


def find_devices() -> list[dict]:
    """Return a list of device descriptors from usbmuxd.  Each has
    DeviceID, SerialNumber (= UDID), ProductID, ConnectionType."""
    return usbmux.list_devices()


class Device:
    """High-level handle: lockdownd session + AFC client.

    Supports two USB transports:
      · "amds"   — through Apple's Mobile Device Service (named pipe).
                   Descriptor comes from `usbmux.list_devices()`.
      · "libusb" — direct via libusb + libusbK driver (fully standalone).
                   Descriptor comes from `usb_transport.scan()`.
    The transport is picked from `descriptor["transport"]`; when absent we
    default to "amds" for backwards compatibility with older callers.
    """

    def __init__(self, descriptor: dict):
        self.descriptor = descriptor
        self.transport = descriptor.get("transport", "amds")
        self._mux_transport = None   # libusb path only
        self._lockdown_tunnel = None
        self._afc_tunnel = None

        if self.transport == "libusb":
            self._init_libusb()
        else:
            self._init_amds()

    def _load_pair(self) -> dict:
        from .pairing import load_pair_record
        rec = load_pair_record(self.udid)
        if rec is None:
            raise FileNotFoundError(
                f"No pair record for {self.udid}.\n"
                f"  On the AMDS path: plug the iPod in with iTunes running so "
                f"it creates the pairing.\n"
                f"  On the libusb path: run `Device.pair(descriptor)` (or the "
                f"GUI's Pair button) to trust this iPod on this machine.")
        return rec

    def _init_amds(self):
        """Open lockdownd + AFC via AMDS-tunneled sockets (needs iTunes)."""
        self.udid = self.descriptor["SerialNumber"]
        self.device_id = self.descriptor["DeviceID"]
        self._pair = self._load_pair()

        # lockdownd session
        self._ld_sock = usbmux.connect_tunnel(self.device_id, LOCKDOWN_PORT)
        self.lockdown = LockdownClient(self._ld_sock)
        self.lockdown.query_type()

        # Read ProductType BEFORE StartSession so we know which SSL wrapper
        # to use — iOS 1.x needs nassl (SSL 3.0), iOS 4+ needs stdlib TLS.
        # Both are unauthenticated GetValues and work pre-session.
        product_type = ""
        try:
            product_type = self.lockdown.get_value("ProductType") or ""
        except Exception:
            pass
        self._is_ios_1x = product_type in ("iPod1,1",)  # Touch 1G only

        # ValidatePair is a LEGACY request. iOS 1.x–6 accept it (1.x sets
        # Result: Success; iOS 4–6 reply with just {'Request': 'ValidatePair'}
        # and we can only fail on an explicit 'Error'). Modern iOS (~10+, e.g.
        # iOS 15 on iPod9,1) REJECTS it by dropping the connection — the next
        # request then dies with WinError 10053. StartSession validates the
        # pairing on its own, so treat ValidatePair as best-effort: if the
        # device closes the socket on it, reopen a fresh lockdown connection
        # and go straight to StartSession (the modern flow, matching
        # reverse/modern/open_modern_session.py).
        try:
            vp = self.lockdown.validate_pair(self._pair["HostID"])
        except (LockdownError, ConnectionError, OSError):
            self._ld_sock = usbmux.connect_tunnel(self.device_id, LOCKDOWN_PORT)
            self.lockdown = LockdownClient(self._ld_sock)
            self.lockdown.query_type()
        else:
            if vp.get("Error"):
                raise RuntimeError(f"ValidatePair failed: {vp}")

        r = self.lockdown.request({
            "Request": "StartSession",
            "ProtocolVersion": "2",
            "HostID":     self._pair["HostID"],
            "SystemBUID": self._pair["SystemBUID"],
        })
        if r.get("Error"):
            raise RuntimeError(f"StartSession failed: {r}")
        if r.get("EnableSessionSSL"):
            self.lockdown.sock = self._wrap_session_ssl(self.lockdown.sock)

        # AFC service
        afc_port = self.lockdown.start_service("com.apple.afc")
        afc_sock = usbmux.connect_tunnel(self.device_id, afc_port)
        self.afc = AFCClient(afc_sock)

    def _wrap_session_ssl(self, sock):
        """Choose the right wrapper based on iOS generation. iOS 1.x (Touch 1G
        / iPhone 2G) speaks only SSL 3.0 — needs nassl's bundled legacy
        OpenSSL. iOS 4+ speaks TLS 1.0-1.2 — Python's stdlib handles it."""
        if self._is_ios_1x:
            from .nassl_wrap import NasslSocket
            return NasslSocket(sock,
                                self._pair["HostCertificate"],
                                self._pair["HostPrivateKey"])
        from .lockdown import wrap_tls
        return wrap_tls(sock, self._pair["HostCertificate"],
                         self._pair["HostPrivateKey"])

    def _init_libusb(self):
        """Open lockdownd + AFC via direct libusb → mux tunnels (no iTunes).

        Requires the libusbK driver on the mux interface (see driver_install)
        and a pair record either from robly or from a prior iTunes session.
        """
        from .usbmux_v1 import MuxTransport, MuxTunnel
        libusb_dev = self.descriptor.get("libusb_device")
        if libusb_dev is None:
            raise RuntimeError("libusb descriptor missing 'libusb_device' hint")

        self.udid = libusb_dev.serial or self.descriptor.get("serial", "")
        self.device_id = 0  # not meaningful under libusb path
        self._pair = self._load_pair()

        # Own the USB interface for the whole life of this Device.
        self._mux_transport = MuxTransport(
            libusb_dev.vid, libusb_dev.pid,
            libusb_dev.iface_num, libusb_dev.ep_in, libusb_dev.ep_out)

        # Tunnel #1: lockdownd on port 62078
        ld_tun = MuxTunnel(self._mux_transport, dport=LOCKDOWN_PORT)
        ld_tun.open(timeout_ms=3000)
        self._lockdown_tunnel = ld_tun
        self.lockdown = LockdownClient(ld_tun)
        self.lockdown.query_type()

        vp = self.lockdown.validate_pair(self._pair["HostID"])
        if vp.get("Result") != "Success":
            raise RuntimeError(f"ValidatePair failed: {vp}")

        r = self.lockdown.request({
            "Request": "StartSession",
            "ProtocolVersion": "2",
            "HostID":     self._pair["HostID"],
            "SystemBUID": self._pair["SystemBUID"],
        })
        if r.get("Error"):
            raise RuntimeError(f"StartSession failed: {r}")
        if r.get("EnableSessionSSL"):
            from .nassl_wrap import NasslSocket
            self.lockdown.sock = NasslSocket(ld_tun,
                                             self._pair["HostCertificate"],
                                             self._pair["HostPrivateKey"])

        # Tunnel #2: AFC on whatever port lockdown gives us
        afc_port = self.lockdown.start_service("com.apple.afc")
        afc_tun = MuxTunnel(self._mux_transport, dport=afc_port)
        afc_tun.open(timeout_ms=3000)
        self._afc_tunnel = afc_tun
        self.afc = AFCClient(afc_tun)

    # ── pairing entry point (libusb path only) ─────────────────────────────
    @classmethod
    def pair(cls, descriptor: dict, *, wait_for_trust_ms: int = 60_000) -> dict:
        """Perform first-time pairing with a device we discovered via libusb.

        Returns the pair record on success. Raises `pairing.PairingError` if
        the user taps 'Don't Trust' or the device is locked.

        Only meaningful when descriptor['transport'] == 'libusb'. For the
        AMDS path, pairing is done by iTunes; robly just reads the resulting
        record.
        """
        from .pairing import pair, load_pair_record
        if descriptor.get("transport") != "libusb":
            raise ValueError(
                "Device.pair only supports the libusb transport — "
                "AMDS-visible devices are already paired by iTunes.")

        from .usbmux_v1 import MuxTransport, MuxTunnel
        libusb_dev = descriptor["libusb_device"]
        udid = libusb_dev.serial or descriptor.get("serial", "")
        if not udid:
            raise RuntimeError("cannot pair: no UDID visible on descriptor")

        # Short-lived transport — closes when the with-block exits.
        with MuxTransport(libusb_dev.vid, libusb_dev.pid,
                          libusb_dev.iface_num,
                          libusb_dev.ep_in, libusb_dev.ep_out) as t:
            tun = MuxTunnel(t, dport=LOCKDOWN_PORT)
            tun.open(timeout_ms=3000)
            ld = LockdownClient(tun)
            ld.query_type()
            try:
                return pair(ld, udid, wait_for_trust_ms=wait_for_trust_ms)
            finally:
                tun.close()

    device_type = "touch"
    music_root  = "/iTunes_Control/Music"
    itunesdb_path = "/iTunes_Control/iTunes/iTunesDB"

    def read_itunesdb(self) -> bytes:
        return self.afc.read_file(self.itunesdb_path)

    # ── convenience ──────────────────────────────────────────────────────────
    def info(self) -> dict:
        out = {}
        for k in ("DeviceName", "ProductType", "ProductVersion",
                  "BuildVersion", "DeviceClass", "SerialNumber",
                  "UniqueDeviceID"):
            try:
                v = self.lockdown.get_value(k)
                if v is not None: out[k] = v
            except Exception:
                pass
        out["UDID"] = self.udid
        try:
            di = self.afc.devinfo()
            for k in ("FSTotalBytes", "FSFreeBytes", "Model"):
                if k in di: out[k] = di[k]
        except Exception:
            pass
        return out

    def capabilities(self, refresh: bool = False) -> dict:
        """Read the device's lockdown capability/version dicts (base +
        com.apple.mobile.iTunes + com.apple.fairplay) that iTunes uses to
        auto-decide the sync/signing form. Cached after the first call unless
        `refresh=True`. Fully defensive — a domain the device won't answer
        yields {} for that section, never raises. See robly/capabilities.py."""
        if not refresh and getattr(self, "_caps", None) is not None:
            return self._caps
        from . import capabilities as _caps_mod   # lazy: avoid import cycle
        try:
            self._caps = _caps_mod.read_all(self.lockdown)
        except Exception:
            self._caps = {"base": {}, "itunes": {}, "fairplay": {}}
        return self._caps

    def close(self):
        try: self.afc.sock.close()
        except Exception: pass
        try: self.lockdown.close()
        except Exception: pass
        # libusb-path: release USB interface handles
        if self._afc_tunnel is not None:
            try: self._afc_tunnel.close()
            except Exception: pass
        if self._lockdown_tunnel is not None:
            try: self._lockdown_tunnel.close()
            except Exception: pass
        if self._mux_transport is not None:
            try: self._mux_transport.close()
            except Exception: pass

    def __enter__(self): return self
    def __exit__(self, *a): self.close()

    def reconnect(self):
        """Tear down and re-establish lockdown + AFC. Use if you hit a
        WinError 10053 (WSAECONNABORTED) from an idle session."""
        try: self.close()
        except Exception: pass
        # Re-run __init__ on the same descriptor
        Device.__init__(self, self.descriptor)

    def is_alive(self) -> bool:
        """Quick socket health check — does a no-op AFC call."""
        try:
            self.afc.devinfo()
            return True
        except Exception:
            return False

    def eject(self, physical_eject: bool = True):
        """Gracefully close the session so the cable can be unplugged.

        On iOS via usbmuxd there's no OS-level 'safely remove' step — the
        device is always ready to unplug. We just tear down lockdown + AFC
        cleanly. `physical_eject` is accepted for API symmetry with
        ClassicDevice but ignored here.
        """
        self.close()

    def _safety_snapshot(self, db_bytes: bytes) -> str:
        """Save a copy of iTunesDB just before a write. Automatic rescue if
        the write fails mid-flight and the on-device copy gets truncated."""
        if os.name == "nt":
            root = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        else:
            root = (os.environ.get("XDG_DATA_HOME")
                    or os.path.expanduser("~/.local/share"))
        base = os.path.join(root, "robly", "backups")
        os.makedirs(base, exist_ok=True)
        # Keep the last few — one file per session start
        ts = time.strftime("%Y%m%d_%H%M%S")
        path = os.path.join(base, f"{self.udid}_{ts}.itunesdb")
        with open(path, "wb") as f:
            f.write(db_bytes)
        # Prune to newest 5 for this udid
        prefix = f"{self.udid}_"
        existing = sorted(
            (p for p in os.listdir(base) if p.startswith(prefix)),
            reverse=True)
        for old in existing[5:]:
            try: os.remove(os.path.join(base, old))
            except OSError: pass
        return path

    # ── sync mode ─────────────────────────────────────────────────────────────
    def _open_service_tunnel(self, service_name: str):
        """Ask lockdown to start `service_name`, then open a socket-like
        object tunneled to the port it returned. Works on either transport."""
        port = self.lockdown.start_service(service_name)
        if self.transport == "libusb":
            from .usbmux_v1 import MuxTunnel
            tun = MuxTunnel(self._mux_transport, dport=port)
            tun.open(timeout_ms=3000)
            return tun
        return usbmux.connect_tunnel(self.device_id, port)

    @contextlib.contextmanager
    def sync_session(self):
        """Acquire the iTunes-style sync locks so the iPod shows its
        'Synchronizing' screen and will reload iTunesDB when we release.

        Yields a `NotificationProxy` for posting custom messages if needed.

        On exit: removes the syncing flag, releases flock, closes handles,
        posts syncDidFinish, removes iTunesLock. iPod then reloads iTunesDB.
        """
        np_sock = self._open_service_tunnel("com.apple.mobile.notification_proxy")
        np = NotificationProxy(np_sock)

        # Cleanup ALL stale sync-mode files from previous crashed run.
        # `/com.apple.itunes.lock_sync` is critical here — without removing it
        # the subsequent flock(LOCK_EX|LOCK_NB) fails because iOS still holds
        # the exclusive lock on behalf of the ghost session.
        for stale in ("/com.apple.itunes.syncing",
                      "/com.apple.itunes.lock_sync",
                      "/iTunes_Control/iTunes/iTunesLock"):
            try: self.afc.remove(stale)
            except Exception: pass

        # iTunes-style acquire sequence (replicated exactly from iTunes 11.2)
        h_lock = self.afc.open("/iTunes_Control/iTunes/iTunesLock", MODE_WRONLY)
        self.afc.close_file(h_lock)
        h_ctrl = self.afc.open("/iTunes_Control/iTunes/iTunesControl", MODE_RW)
        np.post(NotificationProxy.SYNC_WILL_START)
        # iTunes does filler stats here — gives the iPod a moment to release its lock
        for p in ("/com.apple.itunes.lock_sync",
                  "/iTunes_Control/iTunes/iTunesUMediaLibraryDeletes.plist"):
            try: self.afc.stat(p)
            except Exception: pass
        h_sync = self.afc.open("/com.apple.itunes.lock_sync", MODE_RW)
        try:
            self.afc.flock(h_sync, LOCK_EX | LOCK_NB)
        except Exception:
            # Lock is held by ghost — remove the lock file, reopen, retry once
            try: self.afc.close_file(h_sync)
            except Exception: pass
            try: self.afc.remove("/com.apple.itunes.lock_sync")
            except Exception: pass
            h_sync = self.afc.open("/com.apple.itunes.lock_sync", MODE_RW)
            self.afc.flock(h_sync, LOCK_EX | LOCK_NB)
        np.post(NotificationProxy.SYNC_DID_START)
        h_syncing = self.afc.open("/com.apple.itunes.syncing", MODE_WRONLY)
        self.afc.close_file(h_syncing)

        try:
            yield np
        finally:
            for action in (
                lambda: self.afc.remove("/com.apple.itunes.syncing"),
                lambda: self.afc.flock(h_sync, LOCK_UN | LOCK_NB),
                lambda: self.afc.close_file(h_sync),
                lambda: self.afc.close_file(h_ctrl),
                lambda: np.post(NotificationProxy.SYNC_DID_FINISH),
                lambda: self.afc.remove("/iTunes_Control/iTunes/iTunesLock"),
            ):
                try: action()
                except Exception: pass
            try: np.close()
            except Exception: pass

    # ── download / backup ─────────────────────────────────────────────────────
    def backup_itunesdb(self, dest_path: str) -> int:
        """Download iPod's iTunesDB to local file. Returns size in bytes.

        Read-only — works even WITHOUT pair record (any plugged iPod).
        Save this file before any upload_music() call so you can restore if needed.
        """
        if not self.is_alive(): self.reconnect()
        data = self.afc.read_file("/iTunes_Control/iTunes/iTunesDB")
        with open(dest_path, "wb") as f:
            f.write(data)
        return len(data)

    def restore_itunesdb(self, src_path: str):
        """Upload a previously-backed-up iTunesDB back to the iPod.
        Requires trust state (paired host)."""
        if not self.is_alive(): self.reconnect()
        data = open(src_path, "rb").read()
        with self.sync_session():
            self.afc.write_file("/iTunes_Control/iTunes/iTunesDB", data, chunk=256*1024)

    def fix_leaked_artwork(self, only_ids: list = None,
                           hash_algo: str = None) -> int:
        """One-shot cleanup for tracks the old writer added: zeros out the
        artwork_count / artwork_id fields in every mhit (or only the ids in
        `only_ids`) that inherited them from the cloned template. Returns
        the number of tracks that got touched.

        After this runs, uploaded tracks won't show a default album cover
        anymore until we add real per-track artwork (a future feature)."""
        algo = self._pick_hash_algo(hash_algo)
        if not self.is_alive(): self.reconnect()
        with self.sync_session():
            db = self.afc.read_file("/iTunes_Control/iTunes/iTunesDB")
            self._safety_snapshot(db)
            db, n = sanitize_leaked_artwork(db, only_ids=only_ids)
            if n == 0:
                return 0
            db = self._sign_db(db, algo)
            self.afc.write_file("/iTunes_Control/iTunes/iTunesDB", db,
                                chunk=256*1024)
        return n

    def download_music(self, dest_dir: str, *,
                       name_template: str = "{artist} - {title}.mp3",
                       skip_existing: bool = True,
                       progress=True,
                       cancel_event=None) -> list[dict]:
        """Download every track in iTunesDB to `dest_dir` as regular MP3 files.

        Each track is named via `name_template` (placeholders: artist, title,
        album, year, id, file_type). Falls back to track id if metadata missing.

        Returns a list of dicts with what was downloaded (or skipped).

        Read-only — works without trust state, but iTunesDB must be readable
        (it is — `/iTunes_Control/iTunes/iTunesDB` is world-readable on all
        iPod generations).
        """
        if not self.is_alive(): self.reconnect()
        os.makedirs(dest_dir, exist_ok=True)
        db_bytes = self.afc.read_file("/iTunes_Control/iTunes/iTunesDB")
        db = iTunesDB(db_bytes)

        def _tick(n, total, track):
            if callable(progress):
                try: progress(n, total, track)
                except Exception: pass
            elif progress is True:
                who = track.get("display", "?") if isinstance(track, dict) else "?"
                print(f"[{n}/{total}] {who}")

        results = []
        total = len(db.tracks)
        for n, t in enumerate(db.tracks, 1):
            if cancel_event is not None and cancel_event.is_set():
                break
            display = f"{t.artist or '?'} — {t.title or '?'}"
            _tick(n, total, {"id": t.id, "display": display})

            if not t.afc_path:
                results.append({"id": t.id, "status": "no-location",
                                "display": display})
                continue
            ext = os.path.splitext(t.afc_path)[1] or ".mp3"
            name = name_template.format(
                artist=t.artist or "Unknown", title=t.title or f"track{t.id}",
                album=t.album or "", year="", id=t.id,
                file_type=t.file_type or "",
            )
            name = os.path.splitext(name)[0] + ext
            name = _sanitize_path_component(name)
            local = os.path.join(dest_dir, name)

            if skip_existing and os.path.exists(local):
                results.append({"id": t.id, "status": "skipped",
                                "path": local, "display": display})
                continue

            try:
                data = self.afc.read_file(t.afc_path)
                with open(local, "wb") as f: f.write(data)
                results.append({"id": t.id, "status": "ok", "path": local,
                                "bytes": len(data), "display": display})
            except Exception as e:
                results.append({"id": t.id, "status": f"error: {e}",
                                "display": display})

        return results

    def download_tree(self, remote_root: str, local_dir: str, *,
                      skip_existing: bool = True,
                      progress=None,
                      cancel_event=None) -> list[dict]:
        """Recursively copy an AFC directory tree to `local_dir`, mirroring the
        remote structure. Raw filesystem copy — works on ANY device/DB
        generation (unlike download_music, which needs a readable iTunesDB), so
        it's the way to pull music off a modern device whose library lives in
        MediaLibrary.sqlitedb.

        `remote_root` is an AFC path ('/' for the whole media partition, or e.g.
        '/iTunes_Control/Music'). Symlinks are skipped (avoids loops/escapes).
        `progress(n, total, item)` is called before each file, where item is
        {"display": <rel path>, "remote": <afc path>}.

        Returns a list of per-file dicts: {status: ok|skipped|error:...,
        remote, local, bytes}.
        """
        if not self.is_alive(): self.reconnect()
        root = "/" + remote_root.strip("/")
        base = root if root != "/" else ""

        # Pass 1: walk the tree (listdir+stat only) to collect regular files,
        # so we can show an accurate total and a deterministic order.
        files = []
        stack = [root]
        while stack:
            if cancel_event is not None and cancel_event.is_set():
                break
            cur = stack.pop()
            try:
                entries = self.afc.listdir(cur)
            except Exception:
                continue
            for name in entries:
                if name in (".", ".."):
                    continue
                child = (cur.rstrip("/") + "/" + name) if cur != "/" else "/" + name
                try:
                    st = self.afc.stat(child)
                except Exception:
                    continue
                ifmt = st.get("st_ifmt", "")
                if ifmt == "S_IFDIR":
                    stack.append(child)
                elif ifmt == "S_IFLNK":
                    continue
                else:
                    files.append(child)
        files.sort()

        total = len(files)
        results = []
        for n, rpath in enumerate(files, 1):
            if cancel_event is not None and cancel_event.is_set():
                break
            rel = rpath[len(base):].lstrip("/")
            local = os.path.join(local_dir, *rel.split("/"))
            if callable(progress):
                try: progress(n, total, {"display": rel, "remote": rpath})
                except Exception: pass
            if skip_existing and os.path.exists(local):
                results.append({"status": "skipped", "remote": rpath, "local": local})
                continue
            try:
                os.makedirs(os.path.dirname(local), exist_ok=True)
                data = self.afc.read_file(rpath)
                with open(local, "wb") as f: f.write(data)
                results.append({"status": "ok", "remote": rpath,
                                "local": local, "bytes": len(data)})
            except Exception as e:
                results.append({"status": f"error: {e}", "remote": rpath})

        return results

    # ── public music upload ───────────────────────────────────────────────────
    def upload_music(self, mp3_path: str, *,
                     title: str = None, artist: str = None, album: str = None,
                     year: int = 0, bitrate_kbps: int = 128,
                     sample_rate: int = 44100, folder: str = "F00",
                     on_device_name: str = None,
                     hash_algo: str = None) -> dict:
        """Upload a single MP3 to the iPod and make it appear in Music UI.

        Performs the full iTunes-replacement flow: enters sync mode, uploads
        the file via AFC, modifies iTunesDB to add a track entry, computes a
        valid hash58 signature, and exits sync mode so the iPod reloads.

        Required: `mp3_path` exists locally.

        Metadata: if title/artist/album are not provided, robly tries to
        parse them from the filename pattern `Artist - Title.mp3` or just
        `Title.mp3`. Album defaults to artist.

        Returns a dict with paths and parsed/used metadata.
        """
        if not os.path.exists(mp3_path):
            raise FileNotFoundError(mp3_path)

        data = open(mp3_path, "rb").read()
        file_size = len(data)

        # ID3 → filename → explicit overrides
        meta = resolve_metadata(mp3_path, overrides={
            "title": title, "artist": artist, "album": album,
            "year": year,
            "bitrate_kbps": bitrate_kbps if bitrate_kbps != 128 else None,
            "sample_rate":  sample_rate  if sample_rate  != 44100 else None,
        })
        title, artist, album = meta["title"], meta["artist"], meta["album"]
        year = meta["year"]
        bitrate_kbps = meta["bitrate_kbps"]
        sample_rate  = meta["sample_rate"]
        duration_ms  = meta["duration_ms"]

        # Build on-device path. Default name = sanitized version of mp3 basename.
        if on_device_name is None:
            on_device_name = _sanitize_filename(os.path.basename(mp3_path))
        on_device = f"/iTunes_Control/Music/{folder}/{on_device_name}"
        location  = on_device.replace("/", ":")

        # Heal stale connections before entering sync mode
        if not self.is_alive():
            self.reconnect()

        with self.sync_session():
            # 1. Upload the MP3
            self.afc.makedirs(f"/iTunes_Control/Music/{folder}")
            self.afc.write_file(on_device, data, chunk=256 * 1024)

            # 2. Pull, modify, sign, push iTunesDB
            db = self.afc.read_file("/iTunes_Control/iTunes/iTunesDB")
            db = add_track(
                db, title=title, artist=artist, album=album,
                location=location, file_size=file_size,
                duration_ms=duration_ms, bitrate=bitrate_kbps,
                sample_rate=sample_rate << 16, year=year,
            )
            # Pick hash algorithm. Auto-detect by device ProductType unless
            # the caller forced one with hash_algo=...
            if hash_algo is None:
                product = self.lockdown.get_value("ProductType") or ""
                hash_algo = algo_for_product_type(product)
            if hash_algo == "hashAB":
                raise NotImplementedError(
                    "hashAB (Nano 6G, iOS 4+) not implemented yet.")
            if hash_algo not in ("hash58", "hash72", "none"):
                raise ValueError(f"Unknown hash_algo: {hash_algo!r}")
            db = self._sign_db(db, hash_algo)

            self.afc.write_file("/iTunes_Control/iTunes/iTunesDB", db, chunk=256 * 1024)

        return {
            "title": title, "artist": artist, "album": album,
            "on_device": on_device, "file_size": file_size,
            "udid": self.udid,
        }

    def upload_music_batch(self, items, *, hash_algo: str = None,
                            progress=None,
                            pre_delete_ids: list = None) -> list[dict]:
        """Upload many MP3s in ONE sync session (much safer than calling
        upload_music() in a loop, which opens/closes sync mode each time and
        eventually hits WSAECONNABORTED on the notification_proxy).

        items can be either:
          - list of file paths (uses filename for metadata)
          - list of dicts: {'path': ..., 'title': ..., 'artist': ..., 'album': ...,
                             'year': ..., 'folder': ..., 'on_device_name': ...}

        progress: optional callable(i, total, current_filename) for UI updates.
        """
        normalized = []
        for it in items:
            if isinstance(it, str):
                normalized.append({"path": it})
            elif isinstance(it, dict) and "path" in it:
                normalized.append(it)
            else:
                raise TypeError(f"unsupported item: {it!r}")

        # Resolve hash algorithm ONCE for the whole batch
        if hash_algo is None:
            product = self.lockdown.get_value("ProductType") or ""
            hash_algo = algo_for_product_type(product)
        if hash_algo == "hashAB":
            raise NotImplementedError("hashAB not implemented yet")
        if hash_algo not in ("hash58", "hash72", "none"):
            raise ValueError(f"Unknown hash_algo: {hash_algo!r}")

        # hash72 needs an AES-CBC IV. Two theories on how iOS validates:
        #   H1 — iOS derives IV from signature+sha1 (same math as our
        #        `hash_extract`) and just checks internal consistency, so
        #        ANY iv works and the sig is effectively self-verifying.
        #   H2 — iOS has a stored per-device IV and rejects sigs that don't
        #        decrypt with exactly that iv.
        # We try in priority: (1) cached, (2) extract from existing DB,
        # (3) invent a random one. If H1 is right, (3) works out of the box.
        # If H2 is right, only (1) or (2) work — and the error message tells
        # the user to sync one song via iTunes first.
        hash72_iv = None
        if hash_algo == "hash72":
            import secrets
            from .itunesdb_hash72 import (load_cached_iv, store_cached_iv,
                                          extract_iv_from_existing_db)
            hash72_iv = load_cached_iv(self.udid)
            src = "cache"
            if hash72_iv is None:
                try:
                    current_db = self.afc.read_file(
                        "/iTunes_Control/iTunes/iTunesDB")
                    hash72_iv = extract_iv_from_existing_db(current_db)
                    src = "existing DB"
                except Exception:
                    # Fallback: use random. iOS may accept via self-verify.
                    hash72_iv = secrets.token_bytes(16)
                    src = "random (fresh device, testing self-verify theory)"
                store_cached_iv(self.udid, hash72_iv)
            print(f"[hash72] IV source: {src}  udid={self.udid[:12]}…")

        # Heal stale connections — if the GUI / process has been idle for a
        # while, lockdownd's SSL session may have timed out, causing WinError
        # 10053 on the very first call inside sync_session().
        if not self.is_alive():
            self.reconnect()

        results = []
        with self.sync_session():
            # Pull iTunesDB ONCE, modify in memory across all uploads, push ONCE
            try:
                db = self.afc.read_file("/iTunes_Control/iTunes/iTunesDB")
            except Exception as e:
                # iOS 6 (Touch 4G / iPhone 4+) doesn't create iTunesDB —
                # music lives in MediaLibrary.sqlitedb instead, and that
                # store needs a completely different writer we haven't
                # built yet. Give a specific error instead of the raw AFC
                # status=8 (OBJECT_NOT_FOUND) that confuses the UI.
                if "/iTunes_Control/iTunes/MediaLibrary.sqlitedb" in \
                        [n for n in self.afc.listdir("/iTunes_Control/iTunes")]:
                    raise RuntimeError(
                        "This device (iOS 6+) uses MediaLibrary.sqlitedb "
                        "for its music library, not iTunesDB. robly can't "
                        "write to MediaLibrary yet — it's a much bigger "
                        "schema. For now you can browse the filesystem, "
                        "back things up, and download files. Music upload "
                        "isn't supported on iOS 6+ devices.")
                raise
            # Belt-and-suspenders: snapshot to disk BEFORE we write anything.
            self._safety_snapshot(db)

            # Pre-delete any 'replace' targets from the same sync session.
            # Remove the physical MP3 first (path only exists while the mhit
            # is still in DB), then strip the DB entry.
            if pre_delete_ids:
                id_to_afc = {t.id: t.afc_path
                             for t in iTunesDB(db).tracks if t.afc_path}
                for tid in pre_delete_ids:
                    p = id_to_afc.get(tid)
                    if p:
                        try: self.afc.remove(p)
                        except Exception as e:
                            print(f"[replace] remove {p}: {e}")
                    try:
                        db = _itdb_delete_track(db, tid)
                    except ValueError:
                        pass  # id already gone

            from .usbmux_v1 import MuxError as _MuxError
            batch_aborted = False
            for i, it in enumerate(normalized, 1):
                mp3_path = it["path"]
                if batch_aborted:
                    # Tunnel is dead — don't bother trying, don't lie in the UI
                    results.append({"ok": False, "path": mp3_path,
                                    "error": "skipped (previous file killed "
                                             "the tunnel)"})
                    continue
                if progress: progress(i, len(normalized), os.path.basename(mp3_path))

                try:
                    if not os.path.exists(mp3_path):
                        raise FileNotFoundError(mp3_path)
                    data = open(mp3_path, "rb").read()
                    file_size = len(data)

                    meta = resolve_metadata(mp3_path, overrides={
                        "title":  it.get("title"),
                        "artist": it.get("artist"),
                        "album":  it.get("album"),
                        "year":   it.get("year"),
                        "bitrate_kbps": it.get("bitrate_kbps"),
                        "sample_rate":  it.get("sample_rate"),
                    })
                    title, artist, album = meta["title"], meta["artist"], meta["album"]
                    year        = meta["year"]
                    bitrate     = meta["bitrate_kbps"]
                    sample_rate = meta["sample_rate"]
                    duration_ms = meta["duration_ms"]

                    folder = it.get("folder", "F00")
                    on_device_name = it.get("on_device_name") or _sanitize_filename(
                        os.path.basename(mp3_path))
                    on_device = f"/iTunes_Control/Music/{folder}/{on_device_name}"
                    location = on_device.replace("/", ":")

                    self.afc.makedirs(f"/iTunes_Control/Music/{folder}")
                    self.afc.write_file(on_device, data, chunk=256*1024)
                    db = add_track(
                        db, title=title, artist=artist, album=album,
                        location=location, file_size=file_size,
                        duration_ms=duration_ms, bitrate=bitrate,
                        sample_rate=sample_rate << 16, year=year,
                    )
                    results.append({"ok": True, "path": mp3_path,
                                    "title": title, "artist": artist,
                                    "on_device": on_device})
                except _MuxError as e:
                    # A tunnel died mid-file. Every subsequent write_file
                    # would fail the same way and the UI would blaze through
                    # them showing "30 tracks/sec" of fake progress. Bail out
                    # of the whole batch instead.
                    results.append({"ok": False, "path": mp3_path,
                                    "error": f"tunnel died: {e}"})
                    batch_aborted = True
                    print(f"[upload_batch] tunnel died on {mp3_path}: {e} — "
                          f"aborting batch (remaining files will be marked "
                          f"as skipped)")
                except Exception as e:
                    results.append({"ok": False, "path": mp3_path, "error": str(e)})

            if batch_aborted:
                # DB write would just fail too, and we don't want to push a
                # half-built DB. Return with what we have.
                raise RuntimeError(
                    "upload aborted mid-batch — mux tunnel closed by device. "
                    "Reset the iPod (Menu+Select for 8s) and try again with "
                    "fewer / smaller files first to isolate what triggers it.")

            # Sign + push the final DB once for the whole batch
            if hash_algo == "hash58":
                db = write_hash58(db, self.udid)
            elif hash_algo == "hash72":
                from .itunesdb_hash72 import sign_hash72
                db = sign_hash72(db, hash72_iv)
            self.afc.write_file("/iTunes_Control/iTunes/iTunesDB", db, chunk=256*1024)

        return results

    # ── edit / delete existing tracks ─────────────────────────────────────────
    def _pick_hash_algo(self, hash_algo: str = None) -> str:
        """Same auto-detect the upload flow uses."""
        if hash_algo is None:
            product = self.lockdown.get_value("ProductType") or ""
            hash_algo = algo_for_product_type(product)
        if hash_algo not in ("hash58", "hash72", "none"):
            raise NotImplementedError(f"hash_algo {hash_algo!r} not supported here")
        return hash_algo

    def _sign_db(self, db: bytes, algo: str) -> bytes:
        """Sign an iTunesDB using the algorithm the device requires."""
        if algo == "hash58":
            return write_hash58(db, self.udid)
        if algo == "hash72":
            import secrets
            from .itunesdb_hash72 import (load_cached_iv, extract_iv_from_existing_db,
                                          store_cached_iv, sign_hash72)
            iv = load_cached_iv(self.udid)
            if iv is None:
                try:
                    current = self.afc.read_file("/iTunes_Control/iTunes/iTunesDB")
                    iv = extract_iv_from_existing_db(current)
                except Exception:
                    iv = secrets.token_bytes(16)   # H1: sig is self-verifying
                store_cached_iv(self.udid, iv)
            return sign_hash72(db, iv)
        return db  # "none"

    def edit_track(self, track_id: int, **kw) -> None:
        """Rewrite this track's metadata in iTunesDB. Pass only the fields
        you want to change — others are left untouched. The physical MP3 file
        is not moved; only iTunesDB entries are changed."""
        self.edit_tracks([track_id], **kw)

    def edit_tracks(self, track_ids: list, *,
                    title: str = None, artist: str = None,
                    album: str = None, year: int = None,
                    hash_algo: str = None) -> None:
        """Bulk metadata edit — same values applied to every track_id.
        Runs inside ONE sync session so the iPod reloads exactly once."""
        if not track_ids: return
        algo = self._pick_hash_algo(hash_algo)
        if not self.is_alive(): self.reconnect()
        with self.sync_session():
            db = self.afc.read_file("/iTunes_Control/iTunes/iTunesDB")
            for tid in track_ids:
                try:
                    db = edit_track_metadata(db, tid,
                                             title=title, artist=artist,
                                             album=album, year=year)
                except ValueError as e:
                    print(f"[edit_tracks] id {tid}: {e}")
            db = self._sign_db(db, algo)
            self.afc.write_file("/iTunes_Control/iTunes/iTunesDB", db,
                                chunk=256*1024)

    def delete_track(self, track_id: int, *, delete_file: bool = True,
                     hash_algo: str = None) -> dict:
        """Remove a single track. Delegates to delete_tracks."""
        res = self.delete_tracks([track_id], delete_files=delete_file,
                                 hash_algo=hash_algo)
        removed = res["removed_files"][0] if res["removed_files"] else None
        return {"ok": True, "removed_file": removed}

    def delete_tracks(self, track_ids: list, *, delete_files: bool = True,
                      hash_algo: str = None) -> dict:
        """Bulk-delete tracks + their MP3 files in ONE sync session.
        Returns {'ok': True, 'removed_files': [paths_that_got_deleted]}."""
        if not track_ids:
            return {"ok": True, "removed_files": []}
        algo = self._pick_hash_algo(hash_algo)
        if not self.is_alive(): self.reconnect()

        # Snapshot the AFC path for each id BEFORE the DB is mutated.
        db0 = self.afc.read_file("/iTunes_Control/iTunes/iTunesDB")
        id_to_path = {t.id: t.afc_path
                      for t in iTunesDB(db0).tracks if t.afc_path}

        removed = []
        with self.sync_session():
            db = self.afc.read_file("/iTunes_Control/iTunes/iTunesDB")
            for tid in track_ids:
                try:
                    db = _itdb_delete_track(db, tid)
                except ValueError:
                    continue
                if delete_files:
                    p = id_to_path.get(tid)
                    if p:
                        try:
                            self.afc.remove(p)
                            removed.append(p)
                        except Exception as e:
                            print(f"[delete_tracks] could not remove {p}: {e}")
            db = self._sign_db(db, algo)
            self.afc.write_file("/iTunes_Control/iTunes/iTunesDB", db,
                                chunk=256*1024)
        return {"ok": True, "removed_files": removed}


# ── helpers ──────────────────────────────────────────────────────────────────
_FILENAME_RE = re.compile(r"^\s*(?:\d+[\.\s\-]+)?(?P<artist>.+?)\s*-\s*(?P<title>.+?)\s*$")

def _parse_filename(base: str) -> dict:
    """Best-effort artist/title parse from filename. Falls back to (Unknown, base)."""
    m = _FILENAME_RE.match(base)
    if m:
        return {"artist": m.group("artist").strip(), "title": m.group("title").strip()}
    return {"artist": "Unknown", "title": base.strip()}

def _sanitize_filename(name: str) -> str:
    """Sanitize for AFC + iPod filesystem. Replaces spaces with underscores,
    strips characters that often break on the device."""
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("_")
    return safe or "track.mp3"

def _sanitize_path_component(name: str) -> str:
    """Sanitize for local filesystem (Windows-safe). Keeps spaces, replaces
    only characters that are invalid in filenames."""
    safe = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip()
    safe = re.sub(r"\s+", " ", safe)
    return _cap_filename(safe or "track.mp3")


def _cap_filename(name: str, max_bytes: int = 255) -> str:
    """Keep a filename within the filesystem's NAME_MAX (255 bytes on ext4 and
    most Linux/macOS filesystems), truncating the stem but keeping the
    extension. Operates on UTF-8 bytes so multibyte names cut cleanly. Without
    this, long names (e.g. classical tracks with many performers) fail the
    download with [Errno 36] File name too long."""
    if len(name.encode("utf-8")) <= max_bytes:
        return name
    stem, ext = os.path.splitext(name)
    budget = max_bytes - len(ext.encode("utf-8"))
    if budget <= 0:
        return name.encode("utf-8")[:max_bytes].decode("utf-8", "ignore") or "track"
    stem = stem.encode("utf-8")[:budget].decode("utf-8", "ignore").rstrip()
    return (stem + ext) if stem else ("track" + ext)
