"""First-run USB-driver installer for iOS devices.

The direct-USB path in robly requires a specific driver on the mux interface
of iOS devices. On a stock Windows box the Apple driver `usbaapl64.sys` sits
there — good for AMDS/iTunes but useless for libusb-based user-mode code.

For the standalone path we need to swap in a libusb-friendly driver on that
one specific interface. Options:
  · WinUSB — Microsoft's generic driver, ships with Windows, but has known
             composite-device quirks on pre-USB-3 iOS models that surface
             as `CreateFile returned ERROR_NOT_SUPPORTED`.
  · libusbK — purpose-built for libusb-style user-mode access, sidesteps
             all the WinUSB composite quirks. This is what we install.

Signing a driver package properly requires either a WHQL-signed catalog
(hundreds of dollars/year) or Microsoft attestation signing. Zadig already
solves this via `libwdi` and ships WHQL-catalog templates in-binary. Rather
than reinvent that, we bundle Zadig and launch it with the target device
pre-selected. Zadig then does one UAC prompt and the install; user clicks
`Replace Driver` in its window and comes back to robly.

Later, if we get funding for a code-signing cert or convert `libwdi` to a
DLL binding, this can become a completely silent one-click install.
"""
from __future__ import annotations
import os
import subprocess
import sys
from pathlib import Path
from dataclasses import dataclass

from .driver_helper import enumerate_apple_devices, DriverBinding

# iOS PIDs whose mux interface we ever want to talk to via libusb.
# Kept in sync with robly.usb_transport._IOS_PID_NAMES.
IOS_MUX_PIDS = {
    0x1290, 0x1291, 0x1292, 0x1293, 0x1294, 0x1296, 0x1297, 0x1299,
    0x129A, 0x129C, 0x129E, 0x12A0, 0x12A2, 0x12A3, 0x12A4, 0x12A5,
    0x12A6, 0x12A8, 0x12AA, 0x12AB,
}


@dataclass
class InstallStatus:
    device: DriverBinding             # what we found on USB
    action: str                       # "ready", "install", "unsupported"
    reason: str                       # human-readable explanation


def check(dev: DriverBinding) -> InstallStatus:
    """Decide what needs to happen for one Apple device."""
    if dev.pid not in IOS_MUX_PIDS:
        # Classic / Nano / Video — already standalone via mass storage
        return InstallStatus(
            device=dev, action="ready",
            reason="mass-storage device, no driver install needed")

    if not dev.hardware_id.upper().endswith("MI_01"):
        # Composite parent or PTP interface — we don't touch these
        return InstallStatus(
            device=dev, action="ready",
            reason="composite parent / PTP interface, not the mux one")

    if dev.is_winusb:
        return InstallStatus(
            device=dev, action="unsupported",
            reason=("WinUSB is bound but robly's direct path is stuck on "
                    "CreateFile ERROR_NOT_SUPPORTED for pre-USB-3 iOS "
                    "devices. Rerun the installer to switch to libusbK, "
                    "which handles this case cleanly."))

    if "libusbk" in dev.driver_service.lower():
        return InstallStatus(
            device=dev, action="ready",
            reason="libusbK driver bound — direct-USB path is enabled")

    if dev.is_apple_driver:
        return InstallStatus(
            device=dev, action="install",
            reason="Apple driver bound. robly can use AMDS today, or install "
                   "libusbK to become independent of iTunes.")

    return InstallStatus(
        device=dev, action="install",
        reason=f"unknown driver ({dev.driver_service!r}) — recommend "
               f"installing libusbK")


def find_zadig() -> Path | None:
    """Return the path to the bundled Zadig executable, or None if missing."""
    for candidate in (
        Path(__file__).parent.parent / "drivers" / "zadig.exe",
        Path(sys.prefix)             / "drivers" / "zadig.exe",
        Path(os.environ.get("PROGRAMFILES", "")) / "robly" / "drivers" / "zadig.exe",
    ):
        if candidate.exists():
            return candidate
    return None


def launch_zadig_for(dev: DriverBinding, wait: bool = True) -> bool:
    """Launch bundled Zadig with the mux interface's VID/PID pre-selected.

    Zadig ships with `requireAdministrator` in its manifest, so
    `subprocess.Popen` fails with WinError 740 (ELEVATION_REQUIRED). We use
    `ShellExecuteExW` with the "runas" verb to trigger the UAC prompt.

    If `wait` is True, blocks until Zadig closes. Returns True if Zadig was
    launched successfully (regardless of whether the user actually installed
    a driver in the ensuing GUI).

    Zadig 2.9 CLI flags used:
        --vid <hex>     preselect vendor id
        --pid <hex>     preselect product id
    """
    import ctypes
    from ctypes import wintypes as wt

    zadig = find_zadig()
    if not zadig:
        return False

    # SHELLEXECUTEINFO — full struct so we can request the process handle
    class SHELLEXECUTEINFOW(ctypes.Structure):
        _fields_ = [
            ("cbSize",       wt.DWORD),
            ("fMask",        wt.ULONG),
            ("hwnd",         wt.HWND),
            ("lpVerb",       wt.LPCWSTR),
            ("lpFile",       wt.LPCWSTR),
            ("lpParameters", wt.LPCWSTR),
            ("lpDirectory",  wt.LPCWSTR),
            ("nShow",        ctypes.c_int),
            ("hInstApp",     wt.HINSTANCE),
            ("lpIDList",     ctypes.c_void_p),
            ("lpClass",      wt.LPCWSTR),
            ("hkeyClass",    wt.HKEY),
            ("dwHotKey",     wt.DWORD),
            ("DUMMYUNIONNAME", wt.HANDLE),
            ("hProcess",     wt.HANDLE),
        ]

    SEE_MASK_NOCLOSEPROCESS = 0x00000040
    SEE_MASK_NOASYNC        = 0x00000100
    SW_SHOWNORMAL = 1
    INFINITE = 0xFFFFFFFF

    params = f"--vid {dev.vid:04x} --pid {dev.pid:04x}"
    sei = SHELLEXECUTEINFOW()
    sei.cbSize       = ctypes.sizeof(SHELLEXECUTEINFOW)
    sei.fMask        = SEE_MASK_NOCLOSEPROCESS | SEE_MASK_NOASYNC
    sei.lpVerb       = "runas"       # → triggers UAC
    sei.lpFile       = str(zadig)
    sei.lpParameters = params
    sei.lpDirectory  = str(zadig.parent)
    sei.nShow        = SW_SHOWNORMAL

    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    shell32.ShellExecuteExW.restype = wt.BOOL
    shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(SHELLEXECUTEINFOW)]

    if not shell32.ShellExecuteExW(ctypes.byref(sei)):
        err = ctypes.get_last_error()
        # 1223 = ERROR_CANCELLED (user clicked No on UAC) — surface it
        print(f"  ShellExecuteEx failed (WinError {err})"
              + ("  — UAC was declined" if err == 1223 else ""))
        return False

    if wait and sei.hProcess:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.WaitForSingleObject(sei.hProcess, INFINITE)
        kernel32.CloseHandle(sei.hProcess)
    return True


def scan_and_check() -> list[InstallStatus]:
    """Cross-reference every Apple device with what libusb needs from it."""
    return [check(d) for d in enumerate_apple_devices()]


# ─── CLI: run manually to see what robly will do ────────────────────────────

def main():
    statuses = scan_and_check()
    if not statuses:
        print("No Apple USB devices found. Plug something in and re-run.")
        return

    print(f"{'Device':52s}  Action        Reason")
    print("-" * 100)
    for s in statuses:
        name = (s.device.description or "?")[:50]
        print(f"{name:52s}  {s.action:12s}  {s.reason}")

    todo = [s for s in statuses if s.action in ("install", "unsupported")]
    if not todo:
        print("\nAll iOS devices are ready — libusbK is already bound.")
        return
    zadig = find_zadig()
    if not zadig:
        print("\nBundled Zadig not found under drivers/zadig.exe — cannot "
              "launch installer flow. Get it manually from https://zadig.akeo.ie/")
        return
    print(f"\nFound bundled Zadig at: {zadig}")
    print(f"{len(todo)} device(s) need a driver swap. Run:")
    print("  python -m robly.driver_install install")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "install":
        statuses = scan_and_check()
        targets = [s for s in statuses if s.action in ("install", "unsupported")]
        if not targets:
            print("Nothing needs installing.")
            sys.exit(0)
        for s in targets:
            print(f"Launching Zadig for {s.device.description}…")
            print("  Windows will show a UAC prompt — approve it.")
            print("  In the Zadig window that opens:")
            print("    1. Options → List All Devices")
            print("    2. Options → Ignore Hubs or Composite Parents (unchecked)")
            print("    3. Pick 'iPod (Interface 1)' from the dropdown")
            print("    4. Change the target driver to libusbK")
            print("    5. Click 'Replace Driver'")
            print("    6. Wait for success, close Zadig")
            print()
            ok = launch_zadig_for(s.device, wait=True)
            if not ok:
                print("  Zadig didn't launch — check drivers/zadig.exe exists "
                      "and UAC wasn't cancelled.")
                continue
            print("  Zadig closed. Re-scanning driver state…\n")
        # Re-report state
        for s in scan_and_check():
            print(f"  {s.device.description[:60]:62s} → {s.reason}")
    else:
        main()
