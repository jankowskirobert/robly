"""
Read the music library off a MODERN iPod/iOS device.

iOS ~7+ replaced the flat `iTunes_Control/iTunes/iTunesDB` with a SQLite
database at `iTunes_Control/iTunes/MediaLibrary.sqlitedb` (+ -wal / -shm).
This module pulls that DB over AFC and turns it into a plain track list, so
robly can browse + download music from devices that have no iTunesDB.

Schema map (iOS 15.8.4 / iPod9,1, 42 tables — the ones we use):
  item            core row: item_pid, media_type(8=audio), *_pid links,
                  base_location_id, track/disc number, genre_id, date_added
  item_extra      title, location(filename), total_time_ms, file_size, year,
                  media_kind(1=song), comment, bpm
  item_artist     item_artist_pid -> item_artist (name)
  album           album_pid -> album (name)
  genre           genre_id -> genre (name)
  base_location   base_location_id -> path ('iTunes_Control/Music/F49')
  item_stats      user_rating, play_count_user, date_played, ...
  item_store      is_protected (FairPlay DRM), store ids
  container       playlists (name, ...);  container_item links item_pid
The on-device file path is  '/' + base_location.path + '/' + item_extra.location.
"""
from __future__ import annotations

import os
import sqlite3
import tempfile

MEDIALIB_DIR = "/iTunes_Control/iTunes"
MEDIALIB_NAME = "MediaLibrary.sqlitedb"


def has_medialib(afc) -> bool:
    """True if this device uses the modern SQLite library (vs old iTunesDB)."""
    try:
        return MEDIALIB_NAME in afc.listdir(MEDIALIB_DIR)
    except Exception:
        return False


def pull_db(afc, dest_dir: str) -> str:
    """Copy MediaLibrary.sqlitedb (+ -wal/-shm so pending writes are visible)
    off the device via AFC into `dest_dir`. Returns the local .sqlitedb path."""
    os.makedirs(dest_dir, exist_ok=True)
    main = None
    for suffix in ("", "-wal", "-shm"):
        name = MEDIALIB_NAME + suffix
        try:
            data = afc.read_file(f"{MEDIALIB_DIR}/{name}")
        except Exception:
            if suffix == "":
                raise
            continue  # -wal / -shm may legitimately be absent
        p = os.path.join(dest_dir, name)
        with open(p, "wb") as f:
            f.write(data)
        if suffix == "":
            main = p
    return main


# Column expressions kept separate so a schema that lacks an optional table
# (older/newer iOS) degrades to NULL instead of raising.
_TRACK_SQL = """
SELECT
    i.item_pid                          AS item_pid,
    ie.title                            AS title,
    ia.item_artist                      AS artist,
    al.album                            AS album,
    g.genre                             AS genre,
    ie.total_time_ms                    AS duration_ms,
    ie.year                             AS year,
    i.track_number                      AS track_number,
    i.disc_number                       AS disc_number,
    ie.file_size                        AS file_size,
    ist.user_rating                     AS rating,
    ist.play_count_user                 AS play_count,
    i.date_added                        AS date_added,
    sto.is_protected                    AS protected,
    ie.media_kind                       AS media_kind,
    bl.path                             AS base_path,
    ie.location                         AS location
FROM item i
JOIN      item_extra   ie  ON ie.item_pid = i.item_pid
LEFT JOIN item_artist  ia  ON ia.item_artist_pid = i.item_artist_pid
LEFT JOIN album        al  ON al.album_pid = i.album_pid
LEFT JOIN genre        g   ON g.genre_id  = i.genre_id
LEFT JOIN base_location bl ON bl.base_location_id = i.base_location_id
LEFT JOIN item_stats   ist ON ist.item_pid = i.item_pid
LEFT JOIN item_store   sto ON sto.item_pid = i.item_pid
WHERE i.media_type = 8
ORDER BY ia.item_artist, al.album, i.disc_number, i.track_number, ie.title
"""


def read_tracks(db_path: str) -> list[dict]:
    """Return a list of track dicts from a pulled MediaLibrary.sqlitedb.

    Each dict: item_pid, title, artist, album, genre, duration_ms, year,
    track_number, disc_number, file_size, rating, play_count, date_added,
    protected(bool), afc_path (on-device path, or None if unresolved).
    """
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(_TRACK_SQL).fetchall()
    finally:
        con.close()

    out = []
    for r in rows:
        base = r["base_path"]
        loc = r["location"]
        afc_path = None
        if base and loc:
            afc_path = "/" + base.strip("/") + "/" + loc.lstrip("/")
        out.append({
            "item_pid": r["item_pid"],
            "title": r["title"],
            "artist": r["artist"],
            "album": r["album"],
            "genre": r["genre"],
            "duration_ms": r["duration_ms"],
            "year": r["year"],
            "track_number": r["track_number"],
            "disc_number": r["disc_number"],
            "file_size": r["file_size"],
            "rating": r["rating"],
            "play_count": r["play_count"],
            "date_added": r["date_added"],
            "protected": bool(r["protected"]),
            "afc_path": afc_path,
        })
    return out


def read_playlists(db_path: str) -> list[dict]:
    """Return playlists: [{name, item_pids:[...]}]. Skips the master/hidden
    containers where we can tell (distinguished_kind, is_hidden)."""
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    try:
        conts = con.execute(
            "SELECT container_pid, name, distinguished_kind, is_hidden "
            "FROM container ORDER BY name").fetchall()
        out = []
        for c in conts:
            if c["is_hidden"]:
                continue
            items = con.execute(
                "SELECT item_pid FROM container_item WHERE container_pid=? "
                "ORDER BY position", (c["container_pid"],)).fetchall()
            out.append({
                "name": c["name"],
                "distinguished_kind": c["distinguished_kind"],
                "item_pids": [it["item_pid"] for it in items],
            })
        return out
    finally:
        con.close()


def read_from_device(device, workdir: str = None) -> dict:
    """Convenience: pull the DB off a connected robly Device and parse it.
    Returns {"tracks": [...], "playlists": [...], "db_path": <local path>}."""
    workdir = workdir or tempfile.mkdtemp(prefix="robly_medialib_")
    db = pull_db(device.afc, workdir)
    return {
        "tracks": read_tracks(db),
        "playlists": read_playlists(db),
        "db_path": db,
    }


if __name__ == "__main__":
    # Live smoke test against a connected device.
    import sys
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from robly import usbmux
    from robly.device import Device

    d = usbmux.list_devices()[0]
    d["transport"] = "amds"
    dev = Device(d)
    try:
        if not has_medialib(dev.afc):
            print("device has no MediaLibrary.sqlitedb (old iTunesDB device?)")
            sys.exit(0)
        lib = read_from_device(dev)
        tracks, pls = lib["tracks"], lib["playlists"]
        print(f"{len(tracks)} tracks, {len(pls)} playlists\n")
        for t in tracks[:12]:
            dur = (t["duration_ms"] or 0) // 1000
            print(f"  {(t['artist'] or '-')[:20]:<20} | "
                  f"{(t['title'] or '?')[:28]:<28} | {dur:>4}s | "
                  f"{'DRM' if t['protected'] else '   '} | {t['afc_path']}")
        print("\nplaylists:")
        for p in pls:
            print(f"  {p['name']!r}: {len(p['item_pids'])} items")
    finally:
        dev.close()
