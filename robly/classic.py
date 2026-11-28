"""iPod Classic / Nano / Video / iPod 4G-5G device access via USB Mass Storage.

Older iPods (everything before iPod Touch and iPhone) don't use usbmuxd —
they mount as a plain USB Mass Storage disk. On Windows this gets a drive
letter (E:\\, F:\\ etc.). All communication is direct filesystem I/O.

Directory layout on the iPod's disk:

    <mount>/
      iPod_Control/          (hidden, HSA attributes on the FAT/HFS+ partition)
        Device/
          SysInfo            (text: model, serial, firmware version)
        iTunes/
          iTunesDB           (main media database — same mhbd format as Touch)
          iTunesPState       (playback state)
          iTunesEQPresets    (EQ)
        Music/
          F00/ F01/ ... F49/ (up to 50 subfolders for load balancing)
        Artwork/             (album art database + thumbnails)

Note the folder name — Classic uses `iPod_Control`, Touch uses `iTunes_Control`.

Hash algorithm required per model:
  - iPod 3G / 4G (2003-2004): NONE (older format, no signature)
  - iPod 5G (Video) / Nano 1G-2G: hash58
  - iPod Classic 6G+ / Nano 3G-5G: hash58
  - iPod Nano 6G / Touch 4G+: hashAB (not implemented)
"""
from __future__ import annotations
import os
import sys
import re
import string
import shutil
import getpass
import subprocess
from pathlib import Path

# ctypes/wintypes are only needed for the Windows-native safe-eject path.
# The import is harmless on Linux/macOS, but keep it lazy-friendly.
import ctypes
try:
    from ctypes import wintypes
except Exception:  # pragma: no cover - non-Windows without wintypes
    wintypes = None

from .itunesdb import iTunesDB
from .itunesdb_writer import (add_track, can_add_track,
                              delete_track as _itdb_delete_track,
                              edit_track_metadata)
from .itunesdb_hash import write_hash58, algo_for_product_type
from .mp3_metadata import resolve_metadata


IPOD_CONTROL = "iPod_Control"


# ─── Detection ──────────────────────────────────────────────────────────────

def find_classic_ipods(auto_mount: bool = True) -> list[dict]:
    """Scan all mounted volumes for iPods (Classic, Nano, Video, 4G/5G).

    Cross-platform: on Windows this walks drive letters (E:\\, F:\\ …); on
    Linux/macOS it walks real mountpoints (``/run/media/<user>/IPOD``,
    ``/media/<user>/IPOD``, ``/Volumes/IPOD`` …). A volume counts as an iPod
    when it has an ``iPod_Control`` directory at its root.

    When ``auto_mount`` is true (the default) and we are on Linux, any iPod
    that is plugged in but not mounted — e.g. because the desktop auto-mounter
    tripped over an odd/corrupt FAT volume label — is mounted first via
    ``udisksctl`` so it shows up like any other volume. Mounting is
    best-effort: failures are swallowed here (see :func:`find_unmounted_ipods`
    if you need to report them to the user).

    Returns descriptor dicts with keys: type, mount, name, model, family,
    serial, sysinfo (dict).
    """
    if auto_mount and os.name != "nt":
        try:
            for cand in find_unmounted_ipods():
                try:
                    mount_ipod_device(cand["part"])
                except Exception:
                    pass
        except Exception:
            pass
    roots = _windows_drive_roots() if os.name == "nt" else _unix_mount_roots()
    found = []
    seen = set()
    for root in roots:
        if root in seen:
            continue
        seen.add(root)
        try:
            control_dir = os.path.join(root, IPOD_CONTROL)
            if not os.path.isdir(control_dir):
                continue
            # This IS an iPod — grab metadata
            sysinfo = _read_sysinfo(control_dir)
            name = (sysinfo.get("visibleName")
                    or sysinfo.get("ModelNumStr")
                    or f"iPod ({root})")
            found.append({
                "type": "classic",
                "mount": root,
                "name": name,
                "model": sysinfo.get("ModelNumStr", "unknown"),
                "family": sysinfo.get("FamilyID", "unknown"),
                "serial": sysinfo.get("pszSerialNumber", ""),
                "product_type": _guess_product_type(sysinfo),
                "sysinfo": sysinfo,
            })
        except Exception:
            pass
    return found


def _windows_drive_roots() -> list[str]:
    """Every existing drive letter root: 'C:\\', 'E:\\', …"""
    roots = []
    for letter in string.ascii_uppercase:
        root = f"{letter}:\\"
        try:
            if os.path.exists(root):
                roots.append(root)
        except Exception:
            pass
    return roots


def _demangle_mount(field: str) -> str:
    """Decode the octal escapes (``\\040`` for space, etc.) that /proc/mounts
    and /etc/mtab use for whitespace and backslashes in paths."""
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), field)


def _unix_mount_roots() -> list[str]:
    """Candidate volume roots on Linux/macOS.

    Combines the live mount table (``/proc/mounts``) with the directories that
    desktop auto-mounters use, so we catch an iPod however it got mounted.
    """
    candidates: set[str] = set()

    # 1. Live mount table (Linux). macOS has no /proc/mounts — the dir scan
    #    below (/Volumes) covers it.
    try:
        with open("/proc/mounts", "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2:
                    candidates.add(_demangle_mount(parts[1]))
    except OSError:
        pass

    # 2. Common auto-mount parents. udisks2/GNOME use /run/media/<user>/<label>,
    #    older setups /media/<user> or /media, macOS uses /Volumes.
    try:
        user = getpass.getuser()
    except Exception:
        user = os.environ.get("USER", "")
    parents = [f"/run/media/{user}", f"/media/{user}", "/media",
               "/run/media", "/mnt", "/Volumes"]
    for parent in parents:
        try:
            for name in os.listdir(parent):
                candidates.add(os.path.join(parent, name))
        except OSError:
            pass

    return [c for c in candidates if os.path.isdir(c)]


# ─── Unmounted-iPod detection + on-demand mounting (Linux) ───────────────────
#
# robly normally finds an iPod by scanning *mounted* volumes for iPod_Control.
# That misses an iPod the desktop never mounted — which happens e.g. when the
# FAT volume label has non-UTF-8 bytes and the auto-mounter bails. These
# helpers find the Apple mass-storage disk directly (USB vendor 05ac) and mount
# its data partition with udisksctl, so no root and no manual `mount` is needed.

_APPLE_VENDOR_ID = "05ac"
_IPOD_FS_TYPES = ("vfat", "hfsplus", "hfs", "exfat")


def _udev_props(dev_path: str) -> dict:
    """Properties udev knows about a block device (``KEY=VALUE`` lines).

    Returns {} if udevadm is missing or errors — callers fall back to sysfs.
    """
    try:
        res = subprocess.run(
            ["udevadm", "info", "--query=property", "--name", dev_path],
            capture_output=True, text=True, timeout=5)
    except Exception:
        return {}
    props = {}
    for line in (res.stdout or "").splitlines():
        if "=" in line:
            k, _, v = line.partition("=")
            props[k.strip()] = v.strip()
    return props


def _mounted_device_paths() -> set[str]:
    """Device nodes that currently appear as a mount source in /proc/mounts."""
    paths: set[str] = set()
    try:
        with open("/proc/mounts", "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                src = line.split(" ", 1)[0]
                if src.startswith("/dev/"):
                    paths.add(src)
                    paths.add(os.path.realpath(src))
    except OSError:
        pass
    return paths


def _disk_is_apple(disk: str, props: dict) -> bool:
    """Is this whole-disk block device an Apple iPod? Prefer udev, fall back
    to the SCSI model string in sysfs (``.../device/model`` == 'iPod')."""
    vendor = props.get("ID_VENDOR_ID", "").lower()
    model = (props.get("ID_MODEL", "") or props.get("ID_USB_MODEL", "")).lower()
    if vendor == _APPLE_VENDOR_ID or "ipod" in model:
        return True
    try:
        with open(f"/sys/block/{disk}/device/model", "r",
                  encoding="latin-1", errors="ignore") as f:
            if "ipod" in f.read().strip().lower():
                return True
    except OSError:
        pass
    return False


def find_unmounted_ipods() -> list[dict]:
    """Linux: iPods plugged in as USB mass storage but not currently mounted.

    Desktop auto-mounters sometimes skip a volume (e.g. a corrupt/non-UTF-8
    FAT label), leaving the iPod invisible to the mount-table scan that
    :func:`find_classic_ipods` relies on. This finds the Apple (USB vendor
    05ac) disks directly via sysfs/udev and reports their unmounted data
    partitions so they can be mounted on demand.

    Returns dicts with keys: disk (``/dev/sda``), part (``/dev/sda2``),
    fstype, model, serial. Empty list on Windows/macOS (their auto-mounters
    handle this, and the sysfs layout differs).
    """
    if os.name == "nt" or sys.platform == "darwin":
        return []
    out: list[dict] = []
    sys_block = "/sys/block"
    try:
        disks = sorted(os.listdir(sys_block))
    except OSError:
        return out
    mounted = _mounted_device_paths()
    for disk in disks:
        # Skip obvious non-removable/virtual devices early.
        if disk.startswith(("loop", "ram", "dm-", "zram", "md", "sr")):
            continue
        devpath = f"/dev/{disk}"
        props = _udev_props(devpath)
        if not _disk_is_apple(disk, props):
            continue
        # Partitions are sysfs subdirs whose name starts with the disk name;
        # a disk with a bare filesystem (no partition table) has none, so we
        # fall back to treating the whole disk as the candidate.
        try:
            entries = os.listdir(os.path.join(sys_block, disk))
        except OSError:
            entries = []
        parts = [e for e in entries if e.startswith(disk)] or [disk]
        for part in parts:
            partpath = f"/dev/{part}"
            pprops = _udev_props(partpath)
            fstype = pprops.get("ID_FS_TYPE", "").lower()
            if fstype not in _IPOD_FS_TYPES:
                continue  # firmware partition / no filesystem → skip
            if partpath in mounted or os.path.realpath(partpath) in mounted:
                continue  # already mounted somewhere
            out.append({
                "disk":   devpath,
                "part":   partpath,
                "fstype": fstype,
                "model":  props.get("ID_MODEL", "iPod") or "iPod",
                "serial": props.get("ID_SERIAL_SHORT", ""),
            })
    return out


def mount_ipod_device(part_path: str) -> str:
    """Mount a block device via ``udisksctl`` (no root) and return its
    mountpoint. Raises RuntimeError with a human-readable message on failure.
    """
    try:
        res = subprocess.run(["udisksctl", "mount", "-b", part_path],
                             capture_output=True, text=True, timeout=30)
    except FileNotFoundError:
        raise RuntimeError(
            "udisksctl not found — install the 'udisks2' package to let robly "
            "mount iPods automatically, or mount the iPod manually.")
    except Exception as e:
        raise RuntimeError(f"could not run udisksctl: {e}")
    text = ((res.stdout or "") + (res.stderr or "")).strip()

    def _clean(path: str) -> str:
        # udisksctl prints the "already mounted" path wrapped as `…' — strip
        # any surrounding backtick/quote/period/space.
        return path.strip().strip("`'\".")

    # Success: "Mounted /dev/sda2 at /run/media/<user>/<label>."
    m = re.search(r"\bat (.+?)\s*$", text, re.MULTILINE)
    if res.returncode == 0 and m:
        return _clean(m.group(1))
    # Already mounted (treat as success): ".. already mounted at <path>"
    m2 = re.search(r"already mounted at (.+?)\s*$", text, re.MULTILINE)
    if m2:
        return _clean(m2.group(1))
    raise RuntimeError(text or f"udisksctl exited with code {res.returncode}")


def _read_sysinfo(control_dir: str) -> dict:
    """Parse the SysInfo text file if present. Format is `Key: Value` per line."""
    path = os.path.join(control_dir, "Device", "SysInfo")
    if not os.path.exists(path):
        return {}
    try:
        text = open(path, "r", encoding="latin-1", errors="ignore").read()
    except Exception:
        return {}
    out = {}
    for line in text.splitlines():
        if ":" in line:
            k, _, v = line.partition(":")
            out[k.strip()] = v.strip()
    return out


def _guess_product_type(sysinfo: dict) -> str:
    """Convert SysInfo family/model to something like 'iPod4,1'."""
    family = sysinfo.get("FamilyID", "")
    # Best-effort mapping. If we don't know, return the raw family so the
    # hash-algo lookup in itunesdb_hash can still try.
    return family or "iPod"


# ─── Device class ───────────────────────────────────────────────────────────

class ClassicDevice:
    """iPod Classic / Nano / Video via USB Mass Storage (Windows drive letter).

    Presents the same public surface as `robly.Device` so the GUI and CLI can
    treat both interchangeably: `info`, `is_alive`, `reconnect`,
    `backup_itunesdb`, `restore_itunesdb`, `download_music`, `upload_music`,
    `upload_music_batch`, `sync_session`.
    """

    device_type = "classic"
    music_root  = "/iPod_Control/Music"
    itunesdb_path = "/iPod_Control/iTunes/iTunesDB"

    def __init__(self, descriptor: dict):
        if descriptor.get("type") != "classic":
            raise ValueError(f"Not a classic-iPod descriptor: {descriptor}")
        self.descriptor = descriptor
        self.mount = descriptor["mount"]
        self.udid = descriptor.get("serial", "")
        self.sysinfo = descriptor.get("sysinfo", {})
        self._product_type = descriptor.get("product_type", "iPod")

        control = os.path.join(self.mount, IPOD_CONTROL)
        if not os.path.isdir(control):
            raise FileNotFoundError(
                f"iPod_Control not found at {control!r} — is the iPod still mounted?"
            )

        # Cached iTunesDB for quick UI reads
        self.afc = _FilesystemAFC(control)

    def __enter__(self): return self
    def __exit__(self, *a): self.close()
    def close(self): pass  # filesystem — nothing to close

    # ── safe eject / dismount ──────────────────────────────────────────────
    def eject(self, physical_eject: bool = True) -> None:
        """Flush + dismount the iPod's volume so it can be unplugged safely.

        Windows: locks the volume (fails if some file is still open), flushes,
        dismounts, and optionally sends ``IOCTL_STORAGE_EJECT_MEDIA``.
        Linux: unmounts via ``udisksctl`` (same path the desktop uses — no root
        needed) and, when `physical_eject`, powers the USB device off.
        macOS: ``diskutil eject``.
        """
        if os.name == "nt":
            drive = self.mount.rstrip("\\").rstrip(":") + ":"
            _win32_eject_volume(drive, physical_eject=physical_eject)
        else:
            _unix_eject_volume(self.mount, physical_eject=physical_eject)

    def _path(self, *parts) -> str:
        return os.path.join(self.mount, IPOD_CONTROL, *parts)

    # ── introspection ──────────────────────────────────────────────────────
    def info(self) -> dict:
        return {
            "DeviceName": self.descriptor.get("name") or "iPod",
            "ProductType": self._product_type,
            "ProductVersion": self.sysinfo.get("visibleBuildID", "?"),
            "SerialNumber": self.udid,
            "Mount": self.mount,
            "Model": self.descriptor.get("model", ""),
            "Family": self.descriptor.get("family", ""),
        }

    def is_alive(self) -> bool:
        return os.path.exists(self._path("iTunes", "iTunesDB"))

    def reconnect(self):
        # Nothing to do — filesystem is always fresh.
        if not self.is_alive():
            raise RuntimeError(
                f"iPod at {self.mount!r} disappeared. Reconnect and eject cleanly?"
            )

    def capabilities(self, refresh: bool = False) -> dict:
        """Mass-storage iPods have no lockdown capability dicts (that's an
        iOS/lockdownd concept). Return the same empty shape Device uses so
        callers can treat both device classes interchangeably."""
        return {"base": {}, "itunes": {}, "fairplay": {}}

    # ── iTunesDB ───────────────────────────────────────────────────────────
    def read_itunesdb(self) -> bytes:
        return open(self._path("iTunes", "iTunesDB"), "rb").read()

    def write_itunesdb(self, data: bytes):
        with open(self._path("iTunes", "iTunesDB"), "wb") as f:
            f.write(data)

    def backup_itunesdb(self, dest_path: str) -> int:
        data = self.read_itunesdb()
        with open(dest_path, "wb") as f: f.write(data)
        return len(data)

    def restore_itunesdb(self, src_path: str):
        data = open(src_path, "rb").read()
        self.write_itunesdb(data)

    # ── sync mode — no-op on filesystem-backed iPods ───────────────────────
    from contextlib import contextmanager
    @contextmanager
    def sync_session(self):
        """No sync locks on Classic-style iPods — just yield.

        Physical safety: user must eject the drive from Windows after upload
        (via the taskbar Safely Remove Hardware) so the iPod flushes buffers
        and re-reads iTunesDB. robly can't force that.
        """
        yield None

    # ── music download ──────────────────────────────────────────────────────
    def download_music(self, dest_dir: str, *,
                       name_template: str = "{artist} - {title}.mp3",
                       skip_existing: bool = True,
                       progress=True,
                       cancel_event=None) -> list[dict]:
        """Copy every track referenced by iTunesDB to a local folder.

        `progress` can be:
          - True (default): print to stdout
          - False: no output
          - callable(n, total, track): called before each file with the track dict
            (or None if skipped early). Great for wiring to a GUI status bar.

        `cancel_event` is an optional `threading.Event`. If set, the loop stops
        at the next iteration and returns partial results.
        """
        os.makedirs(dest_dir, exist_ok=True)
        db_bytes = self.read_itunesdb()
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

            if not t.location:
                results.append({"id": t.id, "status": "no-location",
                                "display": display})
                continue
            fs_rel = t.location.lstrip(":").replace(":", os.sep)
            src = os.path.join(self.mount, fs_rel)
            if not os.path.exists(src):
                results.append({"id": t.id, "status": f"missing: {src}",
                                "display": display})
                continue

            ext = os.path.splitext(src)[1] or ".mp3"
            name = name_template.format(
                artist=t.artist or "Unknown", title=t.title or f"track{t.id}",
                album=t.album or "", year="", id=t.id,
                file_type=t.file_type or "",
            )
            name = os.path.splitext(name)[0] + ext
            name = _sanitize_local(name)
            local = os.path.join(dest_dir, name)

            if skip_existing and os.path.exists(local):
                results.append({"id": t.id, "status": "skipped",
                                "path": local, "display": display})
                continue
            try:
                shutil.copy2(src, local)
                results.append({"id": t.id, "status": "ok", "path": local,
                                "bytes": os.path.getsize(local),
                                "display": display})
            except Exception as e:
                results.append({"id": t.id, "status": f"error: {e}",
                                "display": display})
        return results

    # ── music upload ────────────────────────────────────────────────────────
    def upload_music(self, mp3_path: str, **kwargs) -> dict:
        """Upload one track. Uses upload_music_batch internally so we go through
        the same code path for both single and batch."""
        results = self.upload_music_batch([{"path": mp3_path, **kwargs}],
                                          hash_algo=kwargs.pop("hash_algo", None))
        r = results[0]
        if not r["ok"]:
            raise RuntimeError(r["error"])
        return r

    def upload_music_batch(self, items, *, hash_algo: str = None,
                           progress=None,
                           pre_delete_ids: list = None) -> list[dict]:
        import re
        # Normalize items to dicts
        normalized = []
        for it in items:
            if isinstance(it, str):
                normalized.append({"path": it})
            elif isinstance(it, dict) and "path" in it:
                normalized.append(it)
            else:
                raise TypeError(f"unsupported item: {it!r}")

        # Pick hash algo. Older iPods (4G-) don't sign iTunesDB at all.
        if hash_algo is None:
            hash_algo = algo_for_product_type(self._product_type)
            # Family = iPod (unknown or pre-5G): assume no hash — safest fallback
            if self._product_type == "iPod":
                hash_algo = "none"
        if hash_algo == "hash72":
            raise NotImplementedError("hash72 not implemented for Classic yet")
        if hash_algo == "hashAB":
            raise NotImplementedError("hashAB not implemented")
        if hash_algo not in ("hash58", "none"):
            raise ValueError(f"Unknown hash_algo: {hash_algo!r}")

        # Read DB once, modify in memory, write once
        db = self.read_itunesdb()

        # Fail fast BEFORE copying any audio onto the device: if the writer
        # can't register tracks in this iTunesDB (empty library / unsupported
        # mhit format), abort now so we don't litter the iPod with files that
        # can never show up. (pre_delete 'replace' can still proceed below for
        # formats we support, because the check passes there.)
        ok, reason = can_add_track(db)
        if not ok:
            raise RuntimeError(reason)

        # Pre-delete any 'replace' targets. Remove the physical file first
        # (path exists only while the mhit is still present), then strip DB.
        if pre_delete_ids:
            id_to_rel = {}
            for t in iTunesDB(db).tracks:
                if t.id in pre_delete_ids and t.location:
                    id_to_rel[t.id] = t.location.lstrip(":").replace(":", os.sep)
            for tid in pre_delete_ids:
                rel = id_to_rel.get(tid)
                if rel:
                    full = os.path.join(self.mount, rel)
                    try: os.remove(full)
                    except OSError as e:
                        print(f"[replace] remove {full}: {e}")
                try:
                    db = _itdb_delete_track(db, tid)
                except ValueError:
                    pass

        results = []
        for i, it in enumerate(normalized, 1):
            mp3_path = it["path"]
            dest_fs = None   # track what we copied so we can roll it back
            if progress:
                progress(i, len(normalized), os.path.basename(mp3_path))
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

                # The iPod resolves the audio file from the iTunesDB path with
                # its FAT driver, which only reliably reads 8.3 short names, so
                # we store music under short iTunes-style names (SGVX.mp3) spread
                # across F00..F49 — a long VFAT name makes the track bounce on
                # Play. An explicit folder/on_device_name override is honoured
                # (e.g. for re-uploads); otherwise we generate an 8.3-safe one.
                music_dir = self._path("Music")
                ext = os.path.splitext(mp3_path)[1] or ".mp3"
                if it.get("on_device_name"):
                    folder = it.get("folder", "F00")
                    on_device_name = it["on_device_name"]
                else:
                    folder, on_device_name = _ipod_device_name(music_dir, ext)

                dest_fs = self._path("Music", folder, on_device_name)
                os.makedirs(os.path.dirname(dest_fs), exist_ok=True)
                shutil.copyfile(mp3_path, dest_fs)

                # iTunesDB stores the path as ":iPod_Control:Music:F00:filename"
                location = f":{IPOD_CONTROL}:Music:{folder}:{on_device_name}"

                db = add_track(
                    db, title=title, artist=artist, album=album,
                    location=location, file_size=file_size,
                    duration_ms=duration_ms, bitrate=bitrate,
                    sample_rate=sample_rate << 16, year=year,
                )
                results.append({
                    "ok": True, "path": mp3_path,
                    "title": title, "artist": artist, "album": album,
                    "on_device": dest_fs,
                })
            except Exception as e:
                # Roll back the just-copied audio file: an unregistered file is
                # an orphan the iPod can't see but that still eats space.
                if dest_fs and os.path.exists(dest_fs):
                    try:
                        os.remove(dest_fs)
                    except OSError:
                        pass
                results.append({"ok": False, "path": mp3_path, "error": str(e)})

        # Sign + write DB
        if hash_algo == "hash58":
            db = write_hash58(db, self.udid)
        self.write_itunesdb(db)
        return results

    # ── edit / delete existing tracks ──────────────────────────────────────
    def _pick_hash_algo(self, hash_algo: str = None) -> str:
        if hash_algo is None:
            hash_algo = algo_for_product_type(self._product_type)
            if self._product_type == "iPod":
                hash_algo = "none"
        if hash_algo not in ("hash58", "none"):
            raise NotImplementedError(f"hash_algo {hash_algo!r} not supported here")
        return hash_algo

    def edit_track(self, track_id: int, **kw) -> None:
        self.edit_tracks([track_id], **kw)

    def edit_tracks(self, track_ids: list, *,
                    title: str = None, artist: str = None,
                    album: str = None, year: int = None,
                    hash_algo: str = None) -> None:
        if not track_ids: return
        algo = self._pick_hash_algo(hash_algo)
        db = self.read_itunesdb()
        for tid in track_ids:
            try:
                db = edit_track_metadata(db, tid, title=title, artist=artist,
                                         album=album, year=year)
            except ValueError as e:
                print(f"[edit_tracks] id {tid}: {e}")
        if algo == "hash58":
            db = write_hash58(db, self.udid)
        self.write_itunesdb(db)

    def delete_track(self, track_id: int, *, delete_file: bool = True,
                     hash_algo: str = None) -> dict:
        res = self.delete_tracks([track_id], delete_files=delete_file,
                                 hash_algo=hash_algo)
        removed = res["removed_files"][0] if res["removed_files"] else None
        return {"ok": True, "removed_file": removed}

    def delete_tracks(self, track_ids: list, *, delete_files: bool = True,
                      hash_algo: str = None) -> dict:
        if not track_ids:
            return {"ok": True, "removed_files": []}
        algo = self._pick_hash_algo(hash_algo)
        db = self.read_itunesdb()

        # Snapshot paths for each id BEFORE mutating db
        id_to_full = {}
        for t in iTunesDB(db).tracks:
            if t.id in track_ids and t.location:
                rel = t.location.lstrip(":").replace(":", os.sep)
                id_to_full[t.id] = os.path.join(self.mount, rel)

        removed = []
        for tid in track_ids:
            try:
                db = _itdb_delete_track(db, tid)
            except ValueError:
                continue
            if delete_files:
                p = id_to_full.get(tid)
                if p:
                    try:
                        os.remove(p)
                        removed.append(p)
                    except OSError as e:
                        print(f"[delete_tracks] could not remove {p}: {e}")

        if algo == "hash58":
            db = write_hash58(db, self.udid)
        self.write_itunesdb(db)
        return {"ok": True, "removed_files": removed}


# ─── Helpers ───────────────────────────────────────────────────────────────

def _parse_filename(base: str) -> dict:
    import re
    m = re.match(r"^\s*(?:\d+[\.\s\-]+)?(?P<artist>.+?)\s*-\s*(?P<title>.+?)\s*$",
                 base)
    if m:
        return {"artist": m.group("artist").strip(),
                "title": m.group("title").strip()}
    return {"artist": "Unknown", "title": base.strip()}

def _sanitize_filename(name: str) -> str:
    import re
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("_")
    return safe or "track.mp3"


def _ipod_device_name(music_dir: str, ext: str) -> tuple[str, str]:
    """Pick an iTunes-style on-device location for a new track.

    Older iPods (iPod 4G and other mass-storage models) resolve the audio file
    from the path stored in the iTunesDB using their built-in FAT driver, which
    only reliably reads **8.3 short names** — a long VFAT name such as
    ``Dave_Brubeck_Quartet_-_A_Fine_Romance.mp3`` is written fine by Linux but
    the iPod can't open it, so the track shows in the menu yet bounces straight
    back on Play. iTunes and libgpod always store music under short, 8.3-safe
    names (e.g. ``SGVX.mp3``) spread across the ``F00``..``F49`` folders (which
    also keeps any single FAT directory small). We do the same.

    Returns ``(folder, filename)``; ``filename`` is a true 8.3 name (4 uppercase
    letters + the original extension) that doesn't collide with anything already
    in the chosen folder on this device. The human-readable title lives in the
    iTunesDB title field, so the cryptic filename is never shown to the user.
    """
    import random
    ext = (ext or ".mp3").lower()
    if not ext.startswith("."):
        ext = "." + ext
    # Keep the stem 8.3-compliant: 4 chars keeps base+ext within 8.3 so VFAT
    # stores it as a plain short entry with no long-name record.
    for _ in range(10000):
        folder = f"F{random.randint(0, 49):02d}"
        stem = "".join(random.choice("ABCDEFGHIJKLMNOPQRSTUVWXYZ") for _ in range(4))
        name = stem + ext
        if not os.path.exists(os.path.join(music_dir, folder, name)):
            return folder, name
    raise RuntimeError("could not find a free on-device filename")

def _sanitize_local(name: str) -> str:
    import re
    safe = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip() or "track.mp3"
    return _cap_filename(safe)


def _cap_filename(name: str, max_bytes: int = 255) -> str:
    """Keep a filename within the filesystem's NAME_MAX (255 bytes on ext4 and
    most Linux/macOS filesystems), truncating the stem but keeping the
    extension. Operates on UTF-8 bytes so multibyte names cut cleanly — without
    it, long names fail the copy with [Errno 36] File name too long."""
    if len(name.encode("utf-8")) <= max_bytes:
        return name
    stem, ext = os.path.splitext(name)
    budget = max_bytes - len(ext.encode("utf-8"))
    if budget <= 0:
        return name.encode("utf-8")[:max_bytes].decode("utf-8", "ignore") or "track"
    stem = stem.encode("utf-8")[:budget].decode("utf-8", "ignore").rstrip()
    return (stem + ext) if stem else ("track" + ext)


# ─── Unix volume eject (Linux / macOS) ─────────────────────────────────────

def _device_for_mount(mount_point: str) -> str | None:
    """Resolve a mountpoint back to its block device via /proc/mounts."""
    mount_point = mount_point.rstrip("/") or "/"
    try:
        with open("/proc/mounts", "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2 and _demangle_mount(parts[1]).rstrip("/") == mount_point:
                    return parts[0]
    except OSError:
        pass
    return None


def _unix_eject_volume(mount_point: str, *, physical_eject: bool = True) -> None:
    """Safe-eject on Linux/macOS. Mirrors the semantics of the Win32 path."""
    mp = mount_point.rstrip("/") or "/"

    if sys.platform == "darwin":
        try:
            subprocess.run(["diskutil", "eject", mp],
                           check=True, capture_output=True, text=True)
            return
        except FileNotFoundError:
            raise OSError("`diskutil` not found — cannot eject on this system")
        except subprocess.CalledProcessError as e:
            raise OSError((e.stderr or e.stdout or str(e)).strip())

    # Linux. Prefer udisksctl: it runs unprivileged for user-mounted media and
    # matches whatever auto-mounted the iPod in the first place.
    errors = []
    dev = _device_for_mount(mp)
    if shutil.which("udisksctl") and dev:
        try:
            subprocess.run(["udisksctl", "unmount", "-b", dev],
                           check=True, capture_output=True, text=True)
            if physical_eject:
                # Best effort — powers the USB bridge down. Harmless if denied.
                subprocess.run(["udisksctl", "power-off", "-b", dev],
                               capture_output=True, text=True)
            return
        except subprocess.CalledProcessError as e:
            errors.append((e.stderr or e.stdout or str(e)).strip())

    # Fallback: plain umount (may require privileges / the volume being idle).
    if shutil.which("umount"):
        try:
            subprocess.run(["umount", mp],
                           check=True, capture_output=True, text=True)
            return
        except subprocess.CalledProcessError as e:
            errors.append((e.stderr or e.stdout or str(e)).strip())

    raise OSError(
        f"could not unmount {mp!r}"
        + (": " + "; ".join(x for x in errors if x) if errors else
           " — no udisksctl/umount available"))


# ─── Win32 volume eject ────────────────────────────────────────────────────

_GENERIC_READ  = 0x80000000
_GENERIC_WRITE = 0x40000000
_FILE_SHARE_RW = 0x00000003
_OPEN_EXISTING = 3
_INVALID_HANDLE = ctypes.c_void_p(-1).value
_FSCTL_LOCK_VOLUME        = 0x00090018
_FSCTL_DISMOUNT_VOLUME    = 0x00090020
_IOCTL_STORAGE_EJECT_MEDIA = 0x002D4808

def _win32_eject_volume(drive_letter_colon: str, *, physical_eject: bool = True):
    """Windows-native safe eject. drive_letter_colon = 'E:', 'F:' etc."""
    if os.name != "nt":
        raise RuntimeError("safe eject is Windows-only")

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype  = wintypes.HANDLE
    k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                                wintypes.HANDLE]
    k32.DeviceIoControl.restype  = wintypes.BOOL
    k32.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                    ctypes.c_void_p, wintypes.DWORD,
                                    ctypes.c_void_p, wintypes.DWORD,
                                    ctypes.POINTER(wintypes.DWORD),
                                    ctypes.c_void_p]
    k32.CloseHandle.restype  = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]

    path = "\\\\.\\" + drive_letter_colon
    handle = k32.CreateFileW(
        path, _GENERIC_READ | _GENERIC_WRITE, _FILE_SHARE_RW,
        None, _OPEN_EXISTING, 0, None,
    )
    if not handle or handle == _INVALID_HANDLE:
        raise OSError(f"CreateFile({path}) failed: WinError {ctypes.get_last_error()}")

    try:
        n = wintypes.DWORD(0)

        # 1) Lock — fails if any file is still open on the volume.
        # Retry a few times because our own AFC read may have just closed
        # a handle and Windows may need a moment to release it.
        import time
        locked = False
        for _ in range(6):
            if k32.DeviceIoControl(handle, _FSCTL_LOCK_VOLUME,
                                    None, 0, None, 0, ctypes.byref(n), None):
                locked = True
                break
            time.sleep(0.3)
        if not locked:
            raise OSError(
                f"Lock volume {drive_letter_colon} failed (WinError "
                f"{ctypes.get_last_error()}). Close any programs that "
                f"have files open on it, then try again.")

        # 2) Dismount — tells the filesystem to flush and mark itself gone.
        if not k32.DeviceIoControl(handle, _FSCTL_DISMOUNT_VOLUME,
                                   None, 0, None, 0, ctypes.byref(n), None):
            raise OSError(
                f"Dismount volume {drive_letter_colon} failed: WinError "
                f"{ctypes.get_last_error()}")

        # 3) (Optional) Physical eject — harmless if the device isn't ejectable.
        if physical_eject:
            k32.DeviceIoControl(handle, _IOCTL_STORAGE_EJECT_MEDIA,
                                None, 0, None, 0, ctypes.byref(n), None)
    finally:
        k32.CloseHandle(handle)


# ─── Filesystem-backed AFC-like adapter ────────────────────────────────────

class _FilesystemAFC:
    """Minimal AFC-look-alike so the GUI can browse a Classic iPod's files
    with the same code path it uses for Touch's AFC."""

    def __init__(self, root_control_dir: str):
        # root_control_dir = e.g. "E:\iPod_Control"
        self._root = os.path.dirname(root_control_dir)  # e.g. "E:\"

    def _abs(self, path: str) -> str:
        # `path` from the GUI is POSIX-style relative to the iPod's root,
        # e.g. "/iPod_Control/Music" or "/iPod_Control/Music/F00/foo.mp3"
        rel = path.lstrip("/").replace("/", os.sep)
        return os.path.join(self._root, rel)

    def listdir(self, path: str) -> list[str]:
        return sorted(os.listdir(self._abs(path)))

    def stat(self, path: str) -> dict:
        st = os.stat(self._abs(path))
        return {
            "st_size": st.st_size,
            "st_blocks": (st.st_size + 511) // 512,
            "st_ifmt": "S_IFDIR" if os.path.isdir(self._abs(path)) else "S_IFREG",
            "st_mtime": st.st_mtime,
        }

    def read_file(self, path: str) -> bytes:
        with open(self._abs(path), "rb") as f: return f.read()
