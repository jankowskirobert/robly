"""Windows driver-binding helper for iOS-over-libusb.

We can't take over a device's USB interface from userland via libusb if some
other kernel driver already claims it. On a stock Windows with iTunes
installed, that driver is Apple's `usbaapl64.sys`. To make robly's direct-USB
path work we need `WinUSB.sys` (Microsoft's generic user-mode-friendly USB
driver) bound to the device instead.

This module doesn't touch the driver stack — that's a job for
Zadig / `pnputil` / Device Manager, all of which need admin rights and
Windows' own signing story. What we *do* offer:

  1. **`detect_state(vid_pid)`** — read the Windows setup database via
     `Setup*` APIs and report which driver is currently bound.
  2. **`describe_action_plan(state)`** — turn that state into user-facing
     next-step instructions.
  3. CLI: `python -m robly.driver_helper` prints a report for every iOS
     device it can see.

No changes are made to the system. Driver swap happens outside robly,
guided by [docs/DRIVER_SWAP.md](../docs/DRIVER_SWAP.md).
"""
from __future__ import annotations
import ctypes
import ctypes.wintypes as wt
import os
import re
from dataclasses import dataclass

# ─── Setup API bindings ───────────────────────────────────────────────────
_setupapi = ctypes.WinDLL("setupapi", use_last_error=True)

DIGCF_ALLCLASSES = 0x00000004
DIGCF_PRESENT    = 0x00000002

SPDRP_DRIVER     = 0x00000009   # registry key path to driver
SPDRP_SERVICE    = 0x00000009   # (same numeric — service is a substring)
SPDRP_HARDWAREID = 0x00000001
SPDRP_DEVICEDESC = 0x00000000
SPDRP_MFG        = 0x0000000B


class SP_DEVINFO_DATA(ctypes.Structure):
    _fields_ = [("cbSize", wt.DWORD),
                ("ClassGuid", ctypes.c_byte * 16),
                ("DevInst", wt.DWORD),
                ("Reserved", ctypes.c_void_p)]


_setupapi.SetupDiGetClassDevsW.restype = wt.HANDLE
_setupapi.SetupDiGetClassDevsW.argtypes = [
    ctypes.c_void_p, wt.LPCWSTR, wt.HWND, wt.DWORD]

_setupapi.SetupDiEnumDeviceInfo.restype = wt.BOOL
_setupapi.SetupDiEnumDeviceInfo.argtypes = [
    wt.HANDLE, wt.DWORD, ctypes.POINTER(SP_DEVINFO_DATA)]

_setupapi.SetupDiGetDeviceRegistryPropertyW.restype = wt.BOOL
_setupapi.SetupDiGetDeviceRegistryPropertyW.argtypes = [
    wt.HANDLE, ctypes.POINTER(SP_DEVINFO_DATA), wt.DWORD,
    ctypes.POINTER(wt.DWORD), ctypes.c_void_p, wt.DWORD,
    ctypes.POINTER(wt.DWORD)]

_setupapi.SetupDiDestroyDeviceInfoList.restype = wt.BOOL
_setupapi.SetupDiDestroyDeviceInfoList.argtypes = [wt.HANDLE]

_setupapi.SetupDiGetDeviceInstanceIdW.restype = wt.BOOL
_setupapi.SetupDiGetDeviceInstanceIdW.argtypes = [
    wt.HANDLE, ctypes.POINTER(SP_DEVINFO_DATA),
    wt.LPWSTR, wt.DWORD, ctypes.POINTER(wt.DWORD)]


def _reg_prop(dev_info, dev_data, prop) -> str:
    """Read a device registry property as UTF-16 string. Empty if missing."""
    needed = wt.DWORD(0)
    _setupapi.SetupDiGetDeviceRegistryPropertyW(
        dev_info, ctypes.byref(dev_data), prop,
        None, None, 0, ctypes.byref(needed))
    if needed.value == 0:
        return ""
    buf = ctypes.create_unicode_buffer(needed.value // 2 + 1)
    ok = _setupapi.SetupDiGetDeviceRegistryPropertyW(
        dev_info, ctypes.byref(dev_data), prop,
        None, ctypes.cast(buf, ctypes.c_void_p), needed.value, None)
    if not ok:
        return ""
    return buf.value


def _instance_id(dev_info, dev_data) -> str:
    needed = wt.DWORD(0)
    _setupapi.SetupDiGetDeviceInstanceIdW(
        dev_info, ctypes.byref(dev_data), None, 0, ctypes.byref(needed))
    if needed.value == 0:
        return ""
    buf = ctypes.create_unicode_buffer(needed.value + 1)
    ok = _setupapi.SetupDiGetDeviceInstanceIdW(
        dev_info, ctypes.byref(dev_data), buf, needed.value, None)
    return buf.value if ok else ""


# ─── State model ──────────────────────────────────────────────────────────

@dataclass
class DriverBinding:
    """What Windows currently has bound to a specific USB device."""
    instance_id: str      # e.g. "USB\\VID_05AC&PID_1291\\5&12345678&0"
    vid: int
    pid: int
    description: str      # human name from device descriptor
    hardware_id: str      # "USB\\VID_05AC&PID_1291"
    driver_service: str   # service name — "usbaapl64", "WinUSB", "usbstor", ...
    manufacturer: str

    @property
    def is_apple_driver(self) -> bool:
        return "usbaapl" in self.driver_service.lower()

    @property
    def is_winusb(self) -> bool:
        return "winusb" in self.driver_service.lower()

    @property
    def is_libusbk(self) -> bool:
        return "libusbk" in self.driver_service.lower()

    @property
    def is_mass_storage(self) -> bool:
        return "usbstor" in self.driver_service.lower()

    @property
    def libusb_can_claim(self) -> bool:
        """True if a userland libusb open() would succeed on this device.
        libusbK is the confirmed-working path for pre-USB-3 iOS composites;
        WinUSB advertises support but returns ERROR_NOT_SUPPORTED at CreateFile
        for iOS 1.x-era devices."""
        return self.is_libusbk


def enumerate_apple_devices() -> list[DriverBinding]:
    """Scan the Windows setup database for any USB device with Apple VID.

    Unlike libusb enumeration (which just reads USB descriptors), this reads
    which *driver* Windows has bound. That's what determines whether libusb
    can then take the interface.
    """
    h = _setupapi.SetupDiGetClassDevsW(
        None, "USB", None, DIGCF_ALLCLASSES | DIGCF_PRESENT)
    if h in (None, ctypes.c_void_p(-1).value):
        return []

    out: list[DriverBinding] = []
    idx = 0
    try:
        while True:
            di = SP_DEVINFO_DATA()
            di.cbSize = ctypes.sizeof(SP_DEVINFO_DATA)
            if not _setupapi.SetupDiEnumDeviceInfo(h, idx, ctypes.byref(di)):
                break
            idx += 1

            inst_id = _instance_id(h, di)
            m = re.search(r"VID_([0-9A-F]{4})&PID_([0-9A-F]{4})",
                          inst_id, re.IGNORECASE)
            if not m:
                continue
            vid = int(m.group(1), 16)
            pid = int(m.group(2), 16)
            if vid != 0x05AC:
                continue

            out.append(DriverBinding(
                instance_id    = inst_id,
                vid            = vid,
                pid            = pid,
                description    = _reg_prop(h, di, SPDRP_DEVICEDESC),
                hardware_id    = _reg_prop(h, di, SPDRP_HARDWAREID)
                                   .split("\x00", 1)[0],
                # SPDRP_SERVICE = 4 (yes, different from SPDRP_DRIVER)
                driver_service = _reg_prop(h, di, 4),
                manufacturer   = _reg_prop(h, di, SPDRP_MFG),
            ))
    finally:
        _setupapi.SetupDiDestroyDeviceInfoList(h)
    return out


# ─── Action plan / user-facing report ─────────────────────────────────────

# Same PID list as usb_transport, kept in sync manually.
_IOS_PIDS = {
    0x1290, 0x1291, 0x1292, 0x1293, 0x1294, 0x1296, 0x1297, 0x1299,
    0x129A, 0x129C, 0x129E, 0x12A0, 0x12A2, 0x12A3, 0x12A4, 0x12A5,
    0x12A6, 0x12A8, 0x12AA, 0x12AB,
}


def describe(bindings: list[DriverBinding]) -> str:
    """Human-readable summary + next-step instructions."""
    if not bindings:
        return ("No Apple USB devices found.\n"
                "Plug in your iPod and re-run this command.\n")

    lines = [f"Found {len(bindings)} Apple USB device(s):\n"]
    for b in bindings:
        is_ios = b.pid in _IOS_PIDS
        family = "iOS device" if is_ios else "iPod Classic / Nano / Video"
        lines.append(f"  ▪ {b.description or family}")
        lines.append(f"      hardware id : {b.hardware_id}")
        lines.append(f"      driver bound: {b.driver_service or '(none)'}")
        if is_ios:
            if b.is_libusbk:
                lines.append(f"      status      : ✓ libusbK — direct-USB "
                             f"path is enabled (no iTunes needed)")
            elif b.is_apple_driver:
                lines.append(f"      status      : Apple driver — reachable "
                             f"via AMDS only (iTunes must be installed)")
                lines.append(f"                    Run robly.driver_install "
                             f"install to switch to libusbK")
            elif b.is_winusb:
                lines.append(f"      status      : ⚠ WinUSB — Zadig set it "
                             f"but WinUSB is known to fail on iOS 1.x "
                             f"composite. Swap to libusbK instead.")
            elif b.driver_service.lower() in ("usbccgp", "wudfwpdmtp"):
                lines.append(f"      status      : (composite parent / PTP "
                             f"interface — not the mux one)")
            else:
                lines.append(f"      status      : ? unknown driver "
                             f"({b.driver_service!r})")
        else:
            if b.is_mass_storage:
                lines.append(f"      status      : ✓ mass storage — already "
                             f"fully standalone, uses Windows built-in driver")
            else:
                lines.append(f"      status      : (non-iOS Apple device)")
        lines.append("")

    # Nudge the user if any iOS device is still on the wrong driver
    needs_swap = any(
        b.pid in _IOS_PIDS
        and b.hardware_id.upper().endswith("MI_01")
        and not b.is_libusbk
        for b in bindings)
    if needs_swap:
        lines.append("─" * 60)
        lines.append("An iOS mux interface still isn't on libusbK.")
        lines.append("Run the bundled installer to swap:")
        lines.append("  python -m robly.driver_install install")
        lines.append("")
        lines.append("To reverse (get iTunes/AMDS back for that device):")
        lines.append("  Device Manager → find the device → Update Driver")
        lines.append("  → Browse My Computer → Let Me Pick →")
        lines.append("    'Apple Mobile Device USB Driver'")
        lines.append("")
    return "\n".join(lines)


def main():
    print(describe(enumerate_apple_devices()))


if __name__ == "__main__":
    main()
