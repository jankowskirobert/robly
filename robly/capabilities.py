"""
Device capability reading + sync/signing auto-decision for robly.

iTunes does NOT keep a hardcoded "iPod4,1 = iOS6 = algorithm X" table. It
queries the device over lockdown and branches on what the device reports back.
robly does the same here: after the lockdown session is up, we issue the same
`GetValue` queries iTunes uses and turn the reported versions into an explicit
sync/signing plan.

Ground truth for every key/value/threshold below is the reverse-engineering
writeup at  D:\\robly\\reverse\\device_capabilities_re.md  (values read verbatim
from an iPod touch 4G / iPod4,1 / iOS 6.1.6 on iTunes 11.2 — actual, not guessed).

Three lockdown domain queries carry everything we need:
  · GetValue(domain=None)                       -> base ident dict
  · GetValue(domain="com.apple.mobile.iTunes")  -> the big capability dict
  · GetValue(domain="com.apple.fairplay")       -> FairPlay / signing versions

The FairPlayCBMin/MaxVersion range is the signing-algorithm negotiator: our
recovered `.cig` signer (0x01 || HMAC-SHA1(KEY,plist) XOR MASK, see
reverse/cig_demo.py) is the version a ContentBag 3-4 device negotiated, so we
only claim `.cig` support when the device's advertised range overlaps [3, 4].
"""
from __future__ import annotations


# FairPlay ContentBag range our recovered `.cig` signer was captured against.
# See reverse/cig_demo.py + robly-cig-signer-hunt: the algorithm is the one an
# iPod4,1 negotiating CB 3-4 used. Outside this range the device negotiates a
# different/older FairPlay algorithm we have not recovered.
CIG_CB_MIN = 3
CIG_CB_MAX = 4

# Capability flags iTunes reads from com.apple.mobile.iTunes to decide what
# content it may offer to sync. Key on the device -> friendly label for the UI.
# (device_capabilities_re.md, "flags" row.)
_CONTENT_FLAGS = [
    ("PlaylistFoldersSupported", "Playlist folders"),
    ("PodcastsSupported",        "Podcasts"),
    ("RentalsSupported",         "Rentals"),
    ("Ringtones",                "Ringtones"),
    ("PhotoEventsSupported",     "Photo events"),
    ("PhotoFacesSupported",      "Photo faces"),
    ("VideosSupported",          "Videos"),
    # Likely-present on iOS 6+ per the RE doc ("and likely SQLiteDB /
    # SupportsAirTraffic"); harmless if absent.
    ("SQLiteDB",                 "SQLite media library"),
    ("SupportsAirTraffic",       "Wireless (AirTraffic) sync"),
]


def read_all(lockdown) -> dict:
    """Read the three capability domains iTunes uses off a connected device.

    `lockdown` is a LockdownClient with an active (post-StartSession) session.
    Every query is wrapped defensively — a device that doesn't answer a domain
    yields {} for that section instead of raising. Returns:

        {"base": {...}, "itunes": {...}, "fairplay": {...}}
    """
    return {
        # GetValue(domain=None) -> ProductType/ProductVersion/DeviceClass/BuildVersion
        "base":     _safe_get(lockdown, None),
        # The big capability dict: versions, flags, screen, artwork specs, ...
        "itunes":   _safe_get(lockdown, "com.apple.mobile.iTunes"),
        # FairPlay / signing negotiation: FairPlayCBMin/MaxVersion, cert, GUID
        "fairplay": _safe_get(lockdown, "com.apple.fairplay"),
    }


def _safe_get(lockdown, domain) -> dict:
    """GetValue for one domain; return {} on any failure or non-dict answer."""
    try:
        v = lockdown.get_value(domain=domain)
    except Exception:
        return {}
    return v if isinstance(v, dict) else {}


def decide_sync_form(caps: dict) -> dict:
    """Map read capability values to an explicit sync/signing plan.

    Reads from `caps` (the read_all() structure) and returns a readable plan:

        {"db_version": int|None,   # which iTunesDB format to write (DBVersion)
         "rb_version": int|None,   # which sync request protocol (RBRequestVersion)
         "cig_signing": bool,      # does our recovered .cig signer apply?
         "cig_note": str,          # human explanation of the signing decision
         "supports": [str, ...],   # content types the device advertises
         "summary": str}           # one-line human string

    See device_capabilities_re.md for the meaning of each source key.
    """
    itunes = caps.get("itunes") or {}
    fairplay = caps.get("fairplay") or {}

    # DBVersion -> which iTunesDB format version to write (iPod4,1 reports 5).
    db_version = _as_int(itunes.get("DBVersion"))
    # RBRequestVersion -> which sync request-protocol to speak (iPod4,1 -> 3).
    rb_version = _as_int(itunes.get("RBRequestVersion"))

    # FairPlay ContentBag range = the signing-algorithm negotiator. Our `.cig`
    # signer is valid iff the device's advertised [min, max] overlaps [3, 4].
    cb_min = _as_int(fairplay.get("FairPlayCBMinVersion"))
    cb_max = _as_int(fairplay.get("FairPlayCBMaxVersion"))
    cig_signing, cig_note = _decide_cig(cb_min, cb_max)

    # Content flags -> what robly could offer to sync on this device.
    supports = [label for key, label in _CONTENT_FLAGS if itunes.get(key)]

    product = (itunes.get("ProductType")
               or (caps.get("base") or {}).get("ProductType") or "?")
    version = (itunes.get("ProductVersion")
               or (caps.get("base") or {}).get("ProductVersion") or "?")
    summary = (
        f"{product} iOS {version} — iTunesDB v{_show(db_version)}, "
        f"sync protocol v{_show(rb_version)}, "
        f"{'.cig signing OK' if cig_signing else '.cig signing unavailable'}"
    )

    return {
        "db_version": db_version,
        "rb_version": rb_version,
        "cig_signing": cig_signing,
        "cig_note": cig_note,
        "supports": supports,
        "summary": summary,
    }


def _decide_cig(cb_min, cb_max):
    """Decide whether our recovered `.cig` signer applies, with an explanation.

    Overlap test: the device range [cb_min, cb_max] overlaps our supported
    [CIG_CB_MIN, CIG_CB_MAX] iff cb_min <= CIG_CB_MAX and cb_max >= CIG_CB_MIN.
    """
    if cb_min is None or cb_max is None:
        return (False,
                "device did not report FairPlay ContentBag versions — "
                "cannot confirm the signing algorithm")
    if cb_min <= CIG_CB_MAX and cb_max >= CIG_CB_MIN:
        return (True,
                f"device negotiates FairPlay ContentBag {cb_min}-{cb_max}, "
                f"which overlaps our recovered .cig range "
                f"[{CIG_CB_MIN},{CIG_CB_MAX}]")
    return (False,
            f"unsupported signer — this generation negotiates a different "
            f"algorithm (FairPlay ContentBag {cb_min}-{cb_max}, outside our "
            f"recovered range [{CIG_CB_MIN},{CIG_CB_MAX}])")


def summarize(caps: dict, decision: dict) -> str:
    """Compact multi-line human string for the UI."""
    itunes = caps.get("itunes") or {}
    base = caps.get("base") or {}
    fairplay = caps.get("fairplay") or {}

    model = itunes.get("ProductType") or base.get("ProductType") or "?"
    osver = itunes.get("ProductVersion") or base.get("ProductVersion") or "?"
    cb_min = _as_int(fairplay.get("FairPlayCBMinVersion"))
    cb_max = _as_int(fairplay.get("FairPlayCBMaxVersion"))
    if cb_min is not None and cb_max is not None:
        cb_range = f"{cb_min}-{cb_max}"
    else:
        cb_range = "unknown"
    supports = ", ".join(decision.get("supports") or []) or "(none reported)"

    lines = [
        f"Model         : {model}",
        f"OS            : {osver}",
        f"iTunesDB ver  : {_show(decision.get('db_version'))}",
        f"Sync protocol : v{_show(decision.get('rb_version'))} (RBRequestVersion)",
        f"FairPlay CB   : {cb_range}",
        f"Decision      : {decision.get('summary', '')}",
        f"Supports      : {supports}",
    ]
    return "\n".join(lines)


# ── small helpers ─────────────────────────────────────────────────────────────
def _as_int(v):
    """Coerce a reported value to int, or None if it isn't numeric."""
    if isinstance(v, bool):        # bools are ints in Python — don't treat as version
        return None
    if isinstance(v, int):
        return v
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _show(v):
    return "?" if v is None else str(v)


# ── offline selftest ──────────────────────────────────────────────────────────
if __name__ == "__main__":
    # SYNTHETIC caps using the iPod4,1 / iOS 6.1.6 values from
    # device_capabilities_re.md. Runs fully offline — no device needed.
    caps = {
        "base": {
            "ProductType": "iPod4,1", "ProductVersion": "6.1.6",
            "DeviceClass": "iPod", "BuildVersion": "10B500",
        },
        "itunes": {
            "ProductType": "iPod4,1", "ProductVersion": "6.1.6",
            "FamilyID": 10008, "DBVersion": 5, "RBRequestVersion": 3,
            "KeyTypeSupportVersion": 236, "MinITunesVersion": "10.6.3",
            "PlaylistFoldersSupported": True, "PodcastsSupported": True,
            "RentalsSupported": True, "Ringtones": True,
            "PhotoEventsSupported": True, "PhotoFacesSupported": True,
            "VideosSupported": True,
            "ScreenWidth": 640, "ScreenHeight": 960, "ScreenScaleFactor": 2,
        },
        "fairplay": {
            "FairPlayCBMinVersion": 3, "FairPlayCBMaxVersion": 4,
            "FairPlayDeviceType": 71, "FairPlayGUID": "07d322dd6e8e",
        },
    }

    decision = decide_sync_form(caps)
    print("decide_sync_form:")
    for k, v in decision.items():
        print(f"  {k}: {v}")
    print("\nsummarize:")
    print(summarize(caps, decision))

    assert decision["cig_signing"] is True, "expected .cig signing for CB 3-4"
    assert decision["db_version"] == 5, "expected DBVersion 5 for iPod4,1"
    assert decision["rb_version"] == 3, "expected RBRequestVersion 3"
    print("\nselftest PASS")
