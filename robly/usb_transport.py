"""Direct-USB transport for iOS devices — an alternative to routing through
Apple's AMDS named pipe.

This is Phase 1 of the "standalone robly, no iTunes required" work:

  - Loads libusb 1.0 via the bundled DLL from `libusb-package` (no system
    install needed).
  - Enumerates all attached USB devices.
  - Filters to Apple iOS devices (VID 0x05AC) that expose the usbmux
    interface (class 0xFF, subclass 0xFE, protocol 0x02).
  - Discovers the bulk IN/OUT endpoints of that interface so later phases
    can send/receive raw mux packets.

Later phases will implement the mux packet framing (Phase 2), the
lockdown/AFC transport adapter (Phase 3), and host-side pairing (Phase 4).

Nothing here modifies the running system. Everything is user-mode libusb
transfers — but Windows still requires *some* driver to claim the Apple
VID/PID interface. Apple's `usbaapl64.sys` claims it by default, so on a
box with iTunes installed we can't grab it via libusb without a Zadig-style
driver swap. That's a Phase 5 problem.
"""
from __future__ import annotations
import ctypes
import os
from dataclasses import dataclass, field

APPLE_VID = 0x05AC

# usbmux interface signature. Every iOS device advertises this triple on
# exactly one interface once it's in normal (non-DFU/non-recovery) mode.
# The interface has two bulk endpoints — one IN, one OUT.
MUX_IFACE_CLASS    = 0xFF
MUX_IFACE_SUBCLASS = 0xFE
MUX_IFACE_PROTOCOL = 0x02

# Known iOS PIDs. Not exhaustive — libusb enumeration doesn't rely on this
# list, only on the mux interface signature. Kept for pretty-printing.
_IOS_PID_NAMES = {
    0x1290: "iPhone",
    0x1291: "iPod Touch 1G",
    0x1292: "iPhone 3G",
    0x1293: "iPod Touch 2G",
    0x1294: "iPhone 3GS",
    0x1296: "iPhone 4 (GSM)",
    0x1297: "iPhone 4",
    0x1299: "iPod Touch 3G",
    0x129A: "iPad",
    0x129C: "iPhone 4 (CDMA)",
    0x129E: "iPod Touch 4G",
    0x12A0: "iPhone 4S",
    0x12A2: "iPad 2",
    0x12A3: "iPad Mini",
    0x12A4: "iPad 3",
    0x12A5: "iPad 4",
    0x12A6: "iPad 4 (Retina)",
    0x12A8: "iPhone 5+",
    0x12AA: "iPad Air / newer",
    0x12AB: "iPad Mini",
}


def _load_libusb():
    """Load libusb 1.0 via libusb-package's bundled DLL. Returns (usb1, ctx).

    We avoid relying on a system-wide libusb install — libusb-package ships
    the DLL as a Python wheel so a fresh venv just works.
    """
    import libusb_package
    lib_path = str(libusb_package.get_library_path())
    # Force-load the DLL before importing usb1 so its find_library falls back
    # to the already-loaded module. Prevents "no libusb on PATH" errors.
    ctypes.CDLL(lib_path)
    os.environ.setdefault("LIBUSB_LIBRARY", lib_path)
    import usb1
    return usb1, usb1.USBContext()


@dataclass
class DiscoveredDevice:
    """One iOS device found via direct USB scan."""
    vid: int
    pid: int
    bus: int
    address: int
    serial: str = ""
    model: str = ""
    # Interface + endpoint info for the mux interface (Phase 2+)
    iface_num: int = -1
    ep_in:  int = 0     # bulk IN endpoint address (from device to host)
    ep_out: int = 0     # bulk OUT endpoint address (from host to device)
    # Raw handle to the libusb device object — kept so callers can open it.
    _libusb_dev: object = field(default=None, repr=False)

    @property
    def is_ios(self) -> bool:
        return self.iface_num >= 0

    @property
    def display(self) -> str:
        name = self.model or _IOS_PID_NAMES.get(self.pid) or f"PID {self.pid:#06x}"
        return f"{name} ({self.serial[:12] or '?'})"

    # Adapter to match the shape existing code expects from usbmux.list_devices()
    def as_mux_descriptor(self, device_id: int) -> dict:
        return {
            "DeviceID": device_id,          # synthesized (libusb has none)
            "SerialNumber": self.serial,    # aka UDID
            "ProductID": self.pid,
            "ConnectionType": "USB",
        }


def _find_mux_interface(usb1, dev) -> tuple:
    """Given a libusb device, return (iface_num, bulk_in_ep, bulk_out_ep) if
    it exposes the mux interface, else (-1, 0, 0)."""
    try:
        for cfg in dev.iterConfigurations():
            for iface in cfg:
                for alt in iface:
                    if (alt.getClass()    == MUX_IFACE_CLASS
                        and alt.getSubClass() == MUX_IFACE_SUBCLASS
                        and alt.getProtocol() == MUX_IFACE_PROTOCOL):
                        # Grab first bulk IN and OUT
                        ep_in = ep_out = 0
                        for ep in alt:
                            addr = ep.getAddress()
                            attr = ep.getAttributes()
                            # Transfer type 2 = BULK
                            if (attr & 0x03) != 0x02:
                                continue
                            if addr & 0x80:      # IN endpoint
                                if not ep_in: ep_in = addr
                            else:                # OUT endpoint
                                if not ep_out: ep_out = addr
                        if ep_in and ep_out:
                            return alt.getNumber(), ep_in, ep_out
    except Exception:
        pass
    return -1, 0, 0


def scan(include_non_ios: bool = False) -> list[DiscoveredDevice]:
    """Scan the USB bus for Apple devices. Returns list of DiscoveredDevice.

    If `include_non_ios` is True, also lists Apple mass-storage/AirPods/etc.
    that don't expose the mux interface — useful for diagnostics ("I can
    see the iPod Classic on bus 3").
    """
    usb1, ctx = _load_libusb()
    out: list[DiscoveredDevice] = []
    for dev in ctx.getDeviceList(skip_on_error=True):
        try:
            vid = dev.getVendorID()
        except Exception:
            continue
        if vid != APPLE_VID:
            continue

        pid = dev.getProductID()
        iface_num, ep_in, ep_out = _find_mux_interface(usb1, dev)

        if iface_num < 0 and not include_non_ios:
            continue

        # Try to read the serial number string descriptor. Requires opening
        # the device — may fail if another driver has already claimed it
        # (e.g. Apple's usbaapl64.sys), so we treat it as best-effort.
        serial = ""
        try:
            h = dev.open()
            try:
                sn_idx = dev.getSerialNumberDescriptor()
                if sn_idx:
                    serial = h.getASCIIStringDescriptor(sn_idx) or ""
            finally:
                try: h.close()
                except Exception: pass
        except Exception:
            pass

        out.append(DiscoveredDevice(
            vid=vid, pid=pid,
            bus=dev.getBusNumber(), address=dev.getDeviceAddress(),
            serial=serial,
            model=_IOS_PID_NAMES.get(pid, ""),
            iface_num=iface_num, ep_in=ep_in, ep_out=ep_out,
            _libusb_dev=dev,
        ))
    # Note: we deliberately don't close `ctx` — the DiscoveredDevice holds a
    # reference to a libusb device object which becomes invalid once its
    # parent context is freed. Caller keeps the list alive; Python GC handles
    # the rest via libusb's own refcounting.
    return out


def list_ios_devices() -> list[dict]:
    """Same output shape as `robly.usbmux.list_devices()` so higher layers
    can use whichever transport is available. Assigns synthetic DeviceIDs
    starting at 1 in scan order (usbmuxd uses similar ephemeral IDs)."""
    out = []
    for i, d in enumerate(scan(include_non_ios=False), 1):
        out.append(d.as_mux_descriptor(device_id=i))
    return out


# ─── Quick manual test / diagnostic tool ───────────────────────────────────

def _print_scan(include_non_ios: bool = True):
    devs = scan(include_non_ios=include_non_ios)
    if not devs:
        print("No Apple USB devices found.")
        return
    print(f"Found {len(devs)} Apple device(s):")
    for d in devs:
        tag = "iOS/mux" if d.is_ios else "non-mux"
        print(f"  [{tag}] VID={d.vid:04x} PID={d.pid:04x}  "
              f"bus={d.bus} addr={d.address}")
        print(f"           model:  {d.model or '(unknown PID)'}")
        print(f"           serial: {d.serial or '(hidden — driver has device open)'}")
        if d.is_ios:
            print(f"           mux iface {d.iface_num}, "
                  f"ep_in={d.ep_in:#04x}, ep_out={d.ep_out:#04x}")


if __name__ == "__main__":
    _print_scan()
