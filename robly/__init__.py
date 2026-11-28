"""robly — iPod music browser/uploader.

Supports two device families:
  · iPod Touch / iPhone (iOS) — via usbmuxd + lockdownd + AFC
  · iPod Classic / Nano / Video / older (mass storage) — via Windows drive letter

Use `find_all_devices()` to enumerate BOTH and `connect(descriptor)` to open one.
"""
from __future__ import annotations
from .device import Device, find_devices
from .classic import (ClassicDevice, find_classic_ipods,
                       find_unmounted_ipods, mount_ipod_device)
from .afc import AFCError
from .itunesdb import iTunesDB, Track
from .mp3_metadata import (
    read_metadata, resolve_metadata, has_missing_metadata, write_id3v2,
)


def find_all_devices() -> list[dict]:
    """List every iPod robly can see, across ALL available transports.

    Enumerates:
      - iOS devices via AMDS (Apple Mobile Device Service named pipe)
      - iOS devices via libusb + libusbK (fully standalone, no iTunes needed)
      - Classic/Nano/Video via Windows drive letter

    Deduplicates by UDID: if both AMDS and libusb see the same iOS device,
    the AMDS descriptor wins (it's the battle-tested path). Libusb-only
    devices get their own descriptor with `transport = "libusb"`.

    Returned dicts have a `type` key ('touch' or 'classic'), a `serial`
    (UDID for iOS), and a `paired` boolean showing whether a pair record is
    available. Pass one to `connect()`.
    """
    from .pairing import load_pair_record
    ios_by_udid: dict[str, dict] = {}

    # libusb path FIRST — if the mux interface has libusbK bound, we can
    # talk to the device directly. This is preferred over AMDS because:
    #   · works without iTunes installed
    #   · uses robly's own pair record (which we know matches the device)
    #   · when AMDS sees a device but its driver on our interface has been
    #     replaced, the AMDS ValidatePair fails with empty response —
    #     libusb doesn't have that failure mode
    try:
        from .usb_transport import scan
        for d in scan(include_non_ios=False):
            if not d.is_ios: continue
            udid = d.serial
            if not udid:
                # Interface descriptor didn't yield UDID. Skip.
                continue
            ios_by_udid[udid] = {
                "type": "touch",
                "transport": "libusb",
                "libusb_device": d,
                "name": d.model or udid[:16],
                "serial": udid,
                "paired": load_pair_record(udid) is not None,
            }
    except Exception:
        pass

    # AMDS path — fallback for devices libusb didn't see (e.g. driver
    # still bound to usbaapl64.sys, no libusbK swap done).
    try:
        from .usb_transport import _IOS_PID_NAMES
        for d in find_devices():
            udid = d.get("SerialNumber", "")
            if not udid: continue
            if udid in ios_by_udid:
                continue  # libusb already claimed this UDID
            model_name = _IOS_PID_NAMES.get(d.get("ProductID", 0), "iPod")
            ios_by_udid[udid] = {
                "type": "touch",
                "transport": "amds",
                "descriptor": d,
                "name": model_name,
                "serial": udid,
                "paired": True,  # AMDS-visible devices have iTunes pair
            }
    except Exception:
        pass

    # Classic / Nano / Video (mass storage) — separate namespace
    devs: list[dict] = list(ios_by_udid.values())
    try:
        devs.extend(find_classic_ipods())
    except Exception:
        pass
    return devs


def connect(descriptor: dict):
    """Factory: open the right device class for a descriptor from find_all_devices()."""
    t = descriptor.get("type")
    if t == "touch":
        # AMDS descriptor has an inner dict; libusb descriptor is flat.
        if descriptor.get("transport") == "libusb":
            return Device(descriptor)
        return Device(descriptor.get("descriptor", descriptor))
    if t == "classic":
        return ClassicDevice(descriptor)
    raise ValueError(f"Unknown device type: {t!r}")


__all__ = [
    "Device", "ClassicDevice", "find_devices", "find_classic_ipods",
    "find_unmounted_ipods", "mount_ipod_device",
    "find_all_devices", "connect", "AFCError", "iTunesDB", "Track",
    "read_metadata", "resolve_metadata", "has_missing_metadata", "write_id3v2",
]
__version__ = "0.2.0"
