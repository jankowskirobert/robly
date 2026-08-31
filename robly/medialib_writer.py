"""Add a track to iOS 6's MediaLibrary.sqlitedb.

iOS 4-6 (Touch 2G through Touch 4G / iPhone 3G-4S / iPad 1-2) uses SQLite
`MediaLibrary.sqlitedb` under `/iTunes_Control/iTunes/` as the primary
music library. iTunesDB is created but ignored by Music.app on those
versions. To add a track we need to INSERT into ~13 tables, respecting
foreign keys and Apple's proprietary encoding for the sort/collation
fields.

Reverse-engineered by comparing DB snapshots before / after syncing 8
tracks (Michael Jackson × 6 + Pure Relaxing Music × 2) via iTunes. Findings:

  · Reusable PIDs — artist / album / album_artist / genre rows are shared
    across tracks by (case-normalised name). We reuse existing PIDs if
    the name matches, otherwise mint a new random 64-bit signed int.

  · `grouping_key` — Apple's compact collation code. For plain letters it
    is `2 * (upper_index_of_letter) + 39`, case-insensitive; space → 0x04.
    Digits and punctuation get multi-byte prefixed encodings we don't
    handle yet (rare in music metadata).

  · `title_order_section` — 0-indexed alphabet position of the first
    letter, treating "The " as article and stripping it.

  · `title_order` — monotonic int64 that ordering libraries recognise.
    Empirically each section spans ~2^63 / 26 of the int64 range. We use
    the section as high bits and a stable hash of the sort-title as low
    bits — as long as values are unique, iOS 6 uses them for its section
    grouping and internal Sqlite ORDER BY.

  · `integrity` — 57-byte per-file blob starting `04 00`. Unknown format;
    for now we copy the first existing track's blob as a smoke test.

  · `entity_revision` + `_MLDatabaseProperties` bookkeeping — every new row
    bumps a revision counter; iOS uses these for cloud sync deltas.

This is enough to make new tracks appear in Music.app IF the device does
not validate `integrity` cryptographically. If it does, we'll see the
tracks either play a different file (matching the copied integrity) or
get filtered out on the next MediaLibrary open.
"""
from __future__ import annotations
import hashlib
import random
import sqlite3
import string
import struct


# ─── grouping_key encoder ──────────────────────────────────────────────────

_LETTER_BASE = 39
def _encode_grouping_key(name: str) -> bytes:
    """Apple's compact collation code: (2*letter_index + 39) per letter,
    case-insensitive, space→0x04. Unknown chars pass through as 0x00 —
    imperfect but sufficient for Music.app to sort things."""
    out = bytearray()
    for ch in name.strip():
        if ch == " ":
            out.append(0x04)
        elif ch.isascii() and ch.isalpha():
            out.append(_LETTER_BASE + 2 * (ord(ch.upper()) - ord("A")))
        else:
            # Digits and punctuation get real multi-byte codes we haven't
            # reverse-engineered — zero-pad and hope iOS is forgiving.
            out.append(0x00)
    return bytes(out)


# ─── Section (first-letter alphabet position, "The " stripped) ─────────────

_ARTICLES = ("the ", "a ", "an ")


def _sort_title(name: str) -> str:
    n = name.strip()
    for art in _ARTICLES:
        if n.lower().startswith(art):
            return n[len(art):]
    return n


def _first_letter_section(name: str) -> int:
    """Return 0-25 for A-Z (case-insensitive), 26 for anything else."""
    stripped = _sort_title(name).lstrip()
    if not stripped:
        return 26
    ch = stripped[0].upper()
    if "A" <= ch <= "Z":
        return ord(ch) - ord("A")
    return 26


# ─── Monotonic title_order in the section's slice of int64 ─────────────────

_INT64_MAX = 0x7FFFFFFFFFFFFFFF
_SECTION_SLICE = _INT64_MAX // 26   # ~354e15 per section


def _title_order_for(section: int, sort_title: str) -> int:
    """Deterministic int64: section high, hash of sort-title low. Keeps
    within-section ordering stable across syncs."""
    base = section * _SECTION_SLICE
    # Use a stable hash to distribute within the slice
    digest = hashlib.sha1(sort_title.encode("utf-8")).digest()
    offset = int.from_bytes(digest[:7], "big") % _SECTION_SLICE
    return base + offset


# ─── Random 64-bit signed PID ──────────────────────────────────────────────

def _random_pid(rng: random.Random = random) -> int:
    v = rng.getrandbits(64)
    return v - (1 << 64) if v >= (1 << 63) else v


# ─── Lookup-or-insert helpers ──────────────────────────────────────────────

def _artist_pid(conn: sqlite3.Connection, table: str, pid_col: str,
                name_col: str, name: str, is_album_artist: bool = False) -> int:
    """Find existing artist row by name, else insert. Returns PID."""
    row = conn.execute(
        f'SELECT {pid_col} FROM {table} WHERE {name_col} = ? LIMIT 1',
        (name,)).fetchone()
    if row:
        return row[0]
    pid = _random_pid()
    gk = _encode_grouping_key(name)
    if is_album_artist:
        conn.execute(
            f'INSERT INTO {table} ({pid_col}, {name_col}, sort_{name_col}, '
            f'grouping_key, cloud_status, artwork_cache_id, '
            f'representative_item_pid) VALUES (?, ?, ?, ?, 0, 0, 0)',
            (pid, name, _sort_title(name), gk))
    else:
        conn.execute(
            f'INSERT INTO {table} ({pid_col}, {name_col}, sort_{name_col}, '
            f'series_name, sort_series_name, grouping_key, cloud_status, '
            f'representative_item_pid) VALUES (?, ?, ?, ?, NULL, ?, 0, 0)',
            (pid, name, _sort_title(name), '', gk))
    return pid


def _album_pid(conn: sqlite3.Connection, album: str, album_artist_pid: int) -> int:
    row = conn.execute(
        'SELECT album_pid FROM album WHERE album = ? AND album_artist_pid = ? LIMIT 1',
        (album, album_artist_pid)).fetchone()
    if row: return row[0]
    pid = _random_pid()
    gk = _encode_grouping_key(album)
    conn.execute(
        'INSERT INTO album (album_pid, album, sort_album, album_artist_pid, '
        'representative_item_pid, grouping_key, cloud_status, artwork_cache_id, '
        'user_rating, all_compilations, feed_url, season_number) '
        'VALUES (?, ?, ?, ?, 0, ?, 0, 0, 0, 0, NULL, NULL)',
        (pid, album, _sort_title(album), album_artist_pid, gk))
    return pid


def _genre_id(conn: sqlite3.Connection, genre: str) -> int:
    row = conn.execute('SELECT genre_id FROM genre WHERE genre = ? LIMIT 1',
                        (genre,)).fetchone()
    if row: return row[0]
    gid = _random_pid()
    gk = _encode_grouping_key(genre)
    conn.execute('INSERT INTO genre (genre_id, genre, grouping_key, '
                 'cloud_status, representative_item_pid) VALUES (?, ?, ?, 0, 0)',
                 (gid, genre, gk))
    return gid


def _base_location_id(conn: sqlite3.Connection, path: str) -> int:
    row = conn.execute(
        'SELECT base_location_id FROM base_location WHERE path = ? LIMIT 1',
        (path,)).fetchone()
    if row: return row[0]
    bid = _random_pid()
    conn.execute('INSERT INTO base_location (base_location_id, path) VALUES (?, ?)',
                 (bid, path))
    return bid


def _location_kind_id(conn: sqlite3.Connection, kind: str = "MPEG audio file") -> int:
    row = conn.execute(
        'SELECT location_kind_id FROM location_kind WHERE kind = ? LIMIT 1',
        (kind,)).fetchone()
    if row: return row[0]
    lkid = _random_pid()
    conn.execute('INSERT INTO location_kind (location_kind_id, kind) VALUES (?, ?)',
                 (lkid, kind))
    return lkid


def _build_sort_key(name: str) -> bytes:
    """Reproduce Apple's sort_map binary format we observed in captured
    Michael Jackson / Pop / Billie Jean rows:

        0x30                (prefix)
        <grouping_key>      (same encoding as grouping_key column)
        0x01 <len> 0x01     (some length-ish marker; len = len of name+1)
        for each word: 0x8f <byte-per-word>
        0x00                (terminator)

    The per-word `<byte>` values don't perfectly decode from what we've
    seen — iTunes must be running a full Unicode collation algorithm.
    Our simplified reproduction is enough for iOS 6 to not crash and for
    the row to satisfy the NOT NULL constraint; ordering may be off but
    Music.app also has `name_order` (the int64) to fall back on.
    """
    gk = _encode_grouping_key(name)
    n_words = max(1, len(name.split()))
    word_bytes = b"".join(b"\x8f" + bytes([len(w) & 0xff])
                          for w in name.split()) or b"\x8f\x00"
    return b"\x30" + gk + b"\x01" + bytes([len(name) & 0xff]) + b"\x01" \
           + word_bytes + b"\x00"


def _sort_map_upsert(conn: sqlite3.Connection, name: str) -> None:
    """Ensure sort_map row exists for `name`."""
    if not name: return
    row = conn.execute('SELECT 1 FROM sort_map WHERE name = ? LIMIT 1',
                        (name,)).fetchone()
    if row: return
    section = _first_letter_section(name)
    order = _title_order_for(section, _sort_title(name))
    conn.execute(
        'INSERT INTO sort_map (name, name_order, name_section, sort_key) '
        'VALUES (?, ?, ?, ?)', (name, order, section, _build_sort_key(name)))


def _bump_revision(conn: sqlite3.Connection, entity_pid: int, cls: int) -> int:
    row = conn.execute(
        'SELECT COALESCE(MAX(revision), 0) FROM entity_revision').fetchone()
    new = int(row[0]) + 1
    conn.execute(
        'INSERT INTO entity_revision (revision, entity_pid, deleted, class, '
        'revision_type) VALUES (?, ?, 0, ?, 0)', (new, entity_pid, cls))
    return new


# Class codes from RE — one per entity kind
_CLS_ITEM         = 0
_CLS_CONTAINER    = 1
_CLS_ITEM_ARTIST  = 2
_CLS_GENRE        = 3
_CLS_ALBUM        = 4
_CLS_ALBUM_ARTIST = 6      # not observed in one-track sync but implied
_CLS_BASE_LOC     = 7


# ─── Public API ────────────────────────────────────────────────────────────

def pick_random_ondev_name(existing_names: set) -> str:
    """iTunes-style 4-uppercase-letter filename. Loops until unique."""
    while True:
        name = "".join(random.choice(string.ascii_uppercase) for _ in range(4))
        if name + ".mp3" not in existing_names:
            return name + ".mp3"


def add_track(db_path: str, *,
              title: str, artist: str, album: str, album_artist: str = None,
              genre: str = None,
              on_device_folder: str,      # e.g. "F00"
              on_device_name: str,        # e.g. "ABCD.mp3"
              file_size: int, duration_ms: int, bitrate: int = 320,
              sample_rate: float = 44100.0, track_number: int = 1,
              disc_number: int = 1, integrity_blob: bytes = None) -> int:
    """Insert one track into MediaLibrary.sqlitedb at `db_path`.

    All the boilerplate (item_stats, purgeable_list, sort_map, revision)
    is filled with safe defaults. Returns the new item_pid.

    `integrity_blob` — if you have a valid 57-byte blob to use, pass it;
    otherwise we copy the first existing track's blob (self-verification
    theory test). Set to `b'\\x00' * 57` to explicitly zero it.
    """
    if album_artist is None: album_artist = artist
    if genre is None:        genre = "Music"

    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    try:
        # 1. Look up or create FK'd rows
        item_artist_pid  = _artist_pid(conn, "item_artist", "item_artist_pid",
                                         "item_artist", artist)
        album_artist_pid = _artist_pid(conn, "album_artist", "album_artist_pid",
                                         "album_artist", album_artist,
                                         is_album_artist=True)
        album_pid = _album_pid(conn, album, album_artist_pid)
        genre_id  = _genre_id(conn, genre)
        base_loc  = _base_location_id(conn,
                                       f"iTunes_Control/Music/{on_device_folder}")
        loc_kind  = _location_kind_id(conn, "MPEG audio file")

        # 2. Sort_map entries
        for nm in (_sort_title(title), album, artist, genre):
            _sort_map_upsert(conn, nm)

        # 3. Item PID + orders
        item_pid = _random_pid()
        title_section = _first_letter_section(title)
        title_order   = _title_order_for(title_section, _sort_title(title))

        artist_section = _first_letter_section(artist)
        artist_order   = _title_order_for(artist_section, artist)

        album_section = _first_letter_section(album)
        album_order   = _title_order_for(album_section, album)

        genre_section = _first_letter_section(genre)
        genre_order   = _title_order_for(genre_section, genre)

        # 4. INSERT item
        conn.execute("""
            INSERT INTO item (
                item_pid, media_type,
                title_order, title_order_section,
                item_artist_pid, item_artist_order, item_artist_order_section,
                series_name_order, series_name_order_section,
                album_pid, album_order, album_order_section,
                album_artist_pid, album_artist_order, album_artist_order_section,
                composer_pid, composer_order, composer_order_section,
                genre_id, genre_order, genre_order_section,
                disc_number, track_number,
                location_kind_id, episode_sort_id, store_link_id, category_id,
                base_location_id, exclude_from_shuffle
            ) VALUES (?, 8,
                      ?, ?,
                      ?, ?, ?,
                      0, 0,
                      ?, ?, ?,
                      ?, ?, ?,
                      0, 0, 0,
                      ?, ?, ?,
                      ?, ?,
                      ?, 0, 0, 0,
                      ?, 0)
        """, (item_pid,
              title_order, title_section,
              item_artist_pid, artist_order, artist_section,
              album_pid, album_order, album_section,
              album_artist_pid, artist_order, artist_section,
              genre_id, genre_order, genre_section,
              disc_number, track_number,
              loc_kind, base_loc))

        # 5. INSERT item_extra — 111 columns, most zero/null
        if integrity_blob is None:
            row = conn.execute(
                'SELECT integrity FROM item_extra WHERE integrity IS NOT NULL '
                'ORDER BY item_pid LIMIT 1').fetchone()
            integrity_blob = row[0] if row else b'\x00' * 57

        # Compute duration in AudioFormat "samples" ≈ duration_ms * 44.1 for
        # 44.1 kHz; iTunes stores it as total_time_ms * sample_rate / 1000
        samples = int(duration_ms * sample_rate / 1000)

        # Gapless heuristic values — iTunes sets non-trivial numbers here for
        # MP3s. Zeros are fine for playback.
        conn.execute("""
            INSERT INTO item_extra (
                item_pid, title, sort_title, disc_count, track_count,
                artwork_cache_id, location_type, location, extension,
                date_created, file_size, file_creator, file_type,
                num_dir_levels_file, num_dir_levels_lib, integrity,
                media_kind, date_modified, year, content_rating,
                content_rating_level, is_user_disabled, remember_bookmark,
                start_time_ms, stop_time_ms, total_time_ms, total_burn_time_ms,
                bpm, relative_volume, eq_preset, genius_id, comment, grouping,
                description, description_long, collection_description,
                is_ota_purchased, is_compilation, is_itunes_u,
                is_audible_audio_book, copyright, chosen_by_auto_fill,
                is_temporary_cloud_download, is_streaming_quality,
                store_bookmark_timestamp, store_bookmark_entity_revision,
                is_podcast, external_guid, feed_url, store_kind,
                date_purchased, date_released, account_id, key_versions,
                key_platform_id, key_id, store_item_id, store_artist_id,
                store_composer_id, store_genre_id, store_playlist_id,
                storefront_id, redownload_action_params, artwork_url,
                store_xid, store_flavor, store_saga_id, store_matched_status,
                store_redownloaded_status, audio_format, sample_rate, duration,
                gapless_heuristic_info, gapless_encoding_delay,
                gapless_encoding_drain, gapless_last_frame_resynch,
                analysis_inhibit_flags, audio_fingerprint,
                volume_normalization_energy, is_rental, is_demo,
                rental_duration, rental_playback_duration,
                rental_playback_date_started, rental_date_started,
                has_alternate_audio, has_subtitles, is_hd, season_number,
                audio_language, audio_track_index, audio_track_id,
                subtitle_language, subtitle_track_index, subtitle_track_id,
                episode_id, network_name, extended_content_rating, movie_info,
                bit_rate, pending_genius_checksum, jalisco_token, codec_type,
                codec_subtype, format, data_kind, data_url, has_video,
                key_id_2, has_chapter_data, purchase_history_id
            ) VALUES (
                ?, ?, ?, 0, 0,
                0, 0, ?, 0,
                0, ?, 0, 0,
                0, 0, ?,
                1, 0, 0, 0,
                0, 0, 0,
                0.0, 0.0, ?, 0.0,
                0, NULL, NULL, 0, NULL, NULL,
                NULL, NULL, NULL,
                0, 0, 0, 0, NULL, 0,
                0, 0,
                NULL, NULL,
                0, NULL, NULL, 0,
                0, 0, 0, 0,
                0, 0, 0, 0,
                0, 0, 0,
                0, NULL, NULL,
                NULL, NULL, 0, 0,
                0, 301, ?, ?,
                33554435, 528, 948, 0,
                0, 0,
                0, 0, 0,
                0, 0,
                0, 0,
                0, 0, 0, 0,
                0, 0, 0,
                0, 0, 0,
                '', '', '', '',
                ?, 0, 0, 0,
                0, NULL, 0, NULL, 0,
                0, 0, 0
            )
        """, (item_pid, title, _sort_title(title),
              on_device_name, file_size, integrity_blob,
              duration_ms, sample_rate, samples,
              bitrate))

        # 6. item_search
        conn.execute("""
            INSERT INTO item_search (item_pid, search_title, search_album,
                                      search_artist, search_composer,
                                      search_album_artist)
            VALUES (?, ?, ?, ?, 0, ?)
        """, (item_pid, title_order, album_order, artist_order, artist_order))

        # 7. item_stats — zeros
        conn.execute("""
            INSERT INTO item_stats (item_pid, has_been_played, date_played,
                play_count_user, play_count_recent, date_skipped,
                skip_count_user, skip_count_recent, bookmark_time_ms,
                user_rating, hidden, is_downloading, download_identifier)
            VALUES (?, 0, 0, 0, 0, 0, 0, 0, NULL, 0, 0, 0, NULL)
        """, (item_pid,))

        # 8. purgeable_list
        conn.execute(
            "INSERT INTO purgeable_list (item_pid, is_alarm, date_last_used) "
            "VALUES (?, 0, 0)", (item_pid,))

        # 9. entity_revision + _MLDatabaseProperties
        new_rev = _bump_revision(conn, item_pid, _CLS_ITEM)
        for key, val in [
            ("MLSyncClientLastSyncedRevision", str(new_rev)),
            ("MLSyncClientSyncAnchor",         str(new_rev + 1)),
            ("MLSyncClientGenerationID",       str(_random_pid())),
            # HasPendingAssets = 0 marks the DB as fully caught up; iOS 6's
            # Music.app filters out items when this is 1.
            ("MLSyncClientHasPendingAssets",   "0"),
        ]:
            conn.execute(
                "UPDATE _MLDatabaseProperties SET value=? WHERE key=?",
                (val, key))

        # 10. container_items — THE visibility gate. Every item Music.app
        # actually shows on the device lives in a packed int64 array here,
        # keyed by container_pid. Without appending our new PID the row
        # exists in `item` but Music.app filters it out on load.
        prim = conn.execute(
            "SELECT primary_container_pid FROM db_info").fetchone()[0]
        cur_blob = conn.execute(
            "SELECT item_pid_data FROM container_items WHERE container_pid = ?",
            (prim,)).fetchone()
        pids = []
        if cur_blob and cur_blob[0]:
            blob = cur_blob[0]
            for i in range(0, len(blob), 8):
                pids.append(struct.unpack("<q", blob[i:i+8])[0])
        if item_pid not in pids:
            pids.append(item_pid)
        new_blob = b"".join(struct.pack("<q", p) for p in pids)
        if cur_blob is None:
            conn.execute(
                "INSERT INTO container_items (container_pid, item_pid_data) "
                "VALUES (?, ?)", (prim, new_blob))
        else:
            conn.execute(
                "UPDATE container_items SET item_pid_data = ? WHERE container_pid = ?",
                (new_blob, prim))

        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()

    return item_pid
