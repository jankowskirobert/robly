# robly — iPod / iPhone Sync Protocol Reference

Consolidated reference for building device communication (tracks, playlists, sync
operations, and file transfer) in the pure-Python **robly** tool.

This document synthesises:

- Reverse-engineering notes in `C:\Users\Robert\.claude\projects\D--\memory\`
  (`robly-project.md`, `robly-lockdownd-protocol.md`, `robly-itunesdb-hash.md`,
  `robly-sync-protocol.md`, `robly-cig-signer-hunt.md`).
- Real captured sync artifacts under
  `D:\robly\scripts\frida_xp\touch4g\captures_20260721_115017\`
  (parsed for this document).
- The robly source in `D:\robly\robly\`.

Every structural claim below cites the capture file or memory note it comes from.
Where something is unverified or unknown, it is called out explicitly.

> **Two device families, two completely different mechanisms.** robly targets
> both an **iPod Touch 1G (iPod1,1, iOS 1.1.2)** and an **iPod Touch 4G
> (iPod4,1, iOS 6.x)**. These use *different* library formats and *different*
> update mechanisms. Do not mix them up:
>
> | Device | Library store | Update mechanism | Integrity blocker |
> |---|---|---|---|
> | Touch 1G / iOS 1.1.2 | `iTunesDB` (binary mhbd) | robly rewrites `iTunesDB` directly | `hash58` — **SOLVED** |
> | Touch 4G / iOS 6.x | `MediaLibrary.sqlitedb` | declarative `Sync_XXXX.plist` commands applied device-side | `.cig` MAC — **OPEN / BLOCKED** |

---

## 1. Overview — end-to-end sync flow

### 1.1 Transport stack (common to both device families)

Source: `robly-lockdownd-protocol.md`, `robly/device.py`, `robly/lockdown.py`,
`robly/afc.py`.

```
usbmuxd (localhost)  ──►  lockdownd (device port 62078, framed plist)
     │                        │
     │                        ├─ QueryType
     │                        ├─ ValidatePair   { HostID }          → Success (grants trust)
     │                        ├─ StartSession   { HostID, SystemBUID }→ EnableSessionSSL + SessionID
     │                        └─ (socket upgraded to SSL/TLS)
     │
     └──► StartService "com.apple.afc"      → AFC file conduit (music files, sync plists)
     └──► StartService "com.apple.mobile.notification_proxy" → sync-phase signalling
```

Key facts:

- **lockdownd is framed plist** with a 4-byte **big-endian** length prefix
  (`robly/lockdown.py`). AFC and notification_proxy each get their own tunnelled
  socket via `StartService`.
- **ValidatePair must precede StartSession.** On iOS 1.1.2 the PairRecord in
  `ValidatePair` contains **only `HostID`** — no certs, no SystemBUID
  (`robly-lockdownd-protocol.md`). Skipping ValidatePair yields a session that
  works for reads but lacks the trust state needed for `mode=3` AFC writes into
  `/iTunes_Control/...`.
- `HostID` and `SystemBUID` come from the host pair record at
  `C:\ProgramData\Apple\Lockdown\<UDID>.plist`. `SystemBUID` equals the usbmuxd
  BUID.
- **SSL version differs by iOS:** iOS 1.x–3.x needs SSL 3.0 / AES256-SHA (robly
  uses the bundled OpenSSL 1.0.2 wrapper `nassl_wrap.py`); iOS 4+ (Touch 4G)
  speaks TLS 1.0+ and works with Python's stdlib `ssl` (`lockdown.wrap_tls`),
  though it needs `@SECLEVEL=0` and the pair-record client cert/key.

### 1.2 AFC (Apple File Conduit) framing

Source: `robly/afc.py`, `robly-project.md`.

```
magic   8 bytes   "CFA6LPAA"
total   u64 LE    total bytes in this AFC message (header + payload)
hdr_sz  u64 LE    bytes of header + "head" portion of payload
pkt_no  u64 LE    monotonic per-direction counter
op      u64 LE    operation code
payload ...
```

Operation codes (from `robly/afc.py`): `STATUS=0x01`, `DATA=0x02`,
`READ_DIR=0x03`, `GET_FILE_INFO=0x0A`, `GET_DEVINFO=0x0B`, `FILE_OPEN=0x0D`,
`FILE_OPEN_RES=0x0E`, `READ=0x0F`, `WRITE=0x10`, `CLOSE=0x14`, `MAKE_DIR=0x09`,
`REMOVE=0x08`, `FILE_LOCK=0x1B`. Open modes: `1=RDONLY`, `2=RW`, `3=WRONLY`
(create+truncate).

**iOS 1.1.2 AFC quirk (verified, `robly-project.md`):** for `FILE_OPEN` the mode
**and** the path must be in the HEAD portion of the frame
(`hdr_sz = 40 + 8 + len(path) + 1`). Splitting head/body makes iOS 1.1.2 return
`status=8` (OBJECT_NOT_FOUND). `READ_DIR` / `GET_FILE_INFO` / `MAKE_DIR` are fine
with the path in the body. robly's `AFCClient.open()` already puts
`mode + path + NUL` in the head.

### 1.3 The iTunes-style "sync session" (lock dance)

Source: `robly/device.py::sync_session`, `robly-project.md`.

Both families require the device be put into sync mode so it reloads its library
when robly finishes. robly replicates iTunes 11.2 exactly:

1. Open (touch) `/iTunes_Control/iTunes/iTunesLock`, close it.
2. Open `/iTunes_Control/iTunes/iTunesControl` (mode RW), keep open.
3. `notification_proxy` → post `com.apple.itunes-mobdev.syncWillStart`.
4. Filler `stat()` calls (give the device a moment to drop its own lock).
5. Open `/com.apple.itunes.lock_sync` (RW) and `flock(LOCK_EX|LOCK_NB)`.
6. Post `syncDidStart`; open+close `/com.apple.itunes.syncing` (the "syncing" flag).
7. **Do the work** (write DB / write sync plists / transfer media).
8. Unwind: remove `syncing`, `flock(LOCK_UN)`, close handles, post
   `syncDidFinish`, remove `iTunesLock`. Device reloads its library.

This whole dance is confirmed working on the Touch 1G ("Synchronizing" UI shows,
DB reloads). It is transport-level and reusable for the Touch 4G path too.

### 1.4 What "applying a sync" means on each family

- **Touch 1G:** robly downloads `iTunesDB`, splices in a new track (mhit + mhods +
  playlist mhip), recomputes `hash58`, and writes `iTunesDB` back. The device
  reloads and shows the track. **No declarative commands.**
- **Touch 4G / iOS 6:** iTunes never hand-edits `MediaLibrary.sqlitedb` over the
  wire. Instead it **drops declarative command files via AFC** and iOS applies
  everything server-side (including the SQLite writes and the integrity blob).
  robly must produce the same files. This is the mechanism documented in
  sections 3–6.

---

## 2. Track / media file structure on the device

### 2.1 Where audio lives

| Device | Audio path | Notes |
|---|---|---|
| Touch 1G | `/iTunes_Control/Music/F%02d/<name>.mp3` | robly writes e.g. `/iTunes_Control/Music/F00/...`; referenced from an mhod (type 2, location) in `iTunesDB`. Confirmed working (`robly-project.md`). |
| Touch 4G | `/Airlock/Media/<int64_pid>.mp3` | Media staged under `/Airlock/Media/`; the int64 pid can be negative (`robly-sync-protocol.md`). |

For the Touch 4G capture the raw audio is transferred as a sequence of large AFC
writes (see the `len1048576` capture files — 1 MB chunks; the capture tool only
saved the first 8192 bytes of each). The first audio chunk begins with an
`ID3` tag (`write_00040.80s_len1048576.bin` starts `49 44 33 03` = "ID3" v2.3),
confirming these are the MP3 bytes. Artwork is transferred the same way (PNG
`89504e47…` and JPEG `ffd8ffe0…` chunks appear in the same burst).

### 2.2 Metadata needed for a track (Touch 4G, from real capture)

Every field below is taken from the parsed `insert_track` operation in
`write_00038.36s_len2433.bin` (track "Dirty harry" / Gorillaz / Demon days). See
§4 for the surrounding structure. The `item` sub-dict is the track's metadata:

| Field | Example value | Notes |
|---|---|---|
| `title` | `"Dirty harry"` | |
| `album` | `"Demon days"` | |
| `artist` | `"Gorillaz"` | |
| `album_pid` | `5872128763135693765` | links to the `insert_album` op |
| `artist_pid` | `-8546577321144624322` | links to the `insert_artist` op |
| `genre` | `"Alternative Rock"` | |
| `year` | `2005` | |
| `track_number` | `5` | |
| `total_time_ms` | `223764` | duration in ms |
| `sort_name` / `sort_album` / `sort_artist` | `"Dirty harry"` / `"Demon days"` / `"Gorillaz"` | collation keys |
| `is_song` | `True` | |
| `remember_bookmark` | `False` | |
| `artwork_cache_id` | `119` | |
| `artwork_checksum` | `271224` | |
| `date_created` | `2026-07-21 09:50:50` | UTC datetime |

The **audio format** is carried in a sibling `avformat_info` dict (real values
from the same capture):

| Field | Value | Notes |
|---|---|---|
| `audio_format` | `301` | 301 = MP3 |
| `bit_rate` | `128` | kbps |
| `channels` | `2` | |
| `sample_rate` | `44100.0` | float |
| `duration` | `9865464` | media-timescale units (not ms) |
| `gapless_encoding_delay` | `528` | |
| `gapless_encoding_drain` | `2040` | |
| `gapless_heuristic_info` | `33554435` | |
| `gapless_last_frame_resynch` | `3568686` | |

And a `location` dict: `{'kind': 'plik audio MPEG'}` (localised "MPEG audio
file" — the capturing iTunes ran in Polish; the string is a display label, not a
path).

robly already extracts most of this from the MP3 itself via
`robly/mp3_metadata.py` (`resolve_metadata`): ID3v2.3/2.4 text frames + first
MPEG frame header for real bitrate / sample rate / duration.

---

## 3. Touch 4G declarative sync — the file bundle

Source: `robly-sync-protocol.md` + parsed capture directory
`captures_20260721_115017/`.

Adding one track over the wire produces a **burst of AFC writes**. Reconstructed
from the capture filenames (`write_<seconds>s_len<N>.bin`) for the first track
add (~t=38–46s):

| Order (t) | Len | Content (magic) | Meaning |
|---|---|---|---|
| 38.36s | 2433 | `bplist00` | **`Sync_XXXX.plist`** — declarative commands (§4) |
| 38.45s | 6478 | `mhbd` | iTunesCDB (compressed/secondary iTunes database, §5) |
| 38.87s | 21 | `01 …` | **`.cig`** signature of the sync plist (§6) |
| 39.15s | 1232 | `frpd` | iTunesPrefs blob |
| 39.68s | 6481 | XML plist | device inventory (`MusicTrackIDs`, `MusicAlbumIDs`, `MusicArtistIDs`, `ApplicationIDs`, … — see below) |
| 40.21s | 181 | XML plist | empty `<dict/>` (ack / placeholder) |
| 40.51s | 2056 | `mhfd` | ArtworkDB header |
| 40.80s+ | 1 MB × N | ID3 / PNG / JPEG | the actual MP3 audio + artwork, chunked |
| 43.98s | 4957 | `mhbd` | iTunesCDB rewrite after media landed |

The XML "inventory" plists (`write_00039.68s_len6481.bin`,
`write_00046.43s_len2853.bin`) are dictionaries of ID lists the device and host
exchange to agree on library contents. Verified top-level keys include:
`ApplicationIDs`, `AudiobookPlaylistIDs`, `AudiobookTrackIDs`, `BookTrackIDs`,
`EstimatedDeviceTotals`, `LibraryBookTrackIDs`, `MoviePlaylistIDs`,
`MovieTrackIDs`, `MusicAlbumIDs`, `MusicArtistIDs`, `MusicGenreNames`,
`MusicPlaylistIDs`, `MusicTrackIDs`.

**The load-bearing pair is the `Sync_XXXX.plist` + its `.cig`.** iOS applies the
declarative operations (and writes `MediaLibrary.sqlitedb` itself) once these
files land and the sync completes; the other files are supporting state. The
memory note summarises the minimal set as three files:

1. `/Airlock/Media/<int64_pid>.mp3` — raw audio.
2. `/iTunes_Control/Sync/Media/Sync_NNNNNNNN.plist` — the bplist (§4).
3. `/iTunes_Control/Sync/Media/Sync_NNNNNNNN.plist.cig` — 21-byte signature (§6).

Sync is triggered via `SetModTime` on the mp3 after all three are written
(`robly-sync-protocol.md`). `NNNNNNNN` is a zero-padded 8-hex counter (iTunes
used names like `Sync_0000003C.plist`, per the PCFA path string in
`robly-cig-signer-hunt.md`).

---

## 4. `Sync_XXXX.plist` format (parsed from real captures)

Format: **Apple binary plist** (magic `bplist00`). Parse with
`plistlib.loads(raw_bytes)`. Two real captures were parsed for this document:

- `write_00038.36s_len2433.bin` — revision 89, track "Dirty harry" / Gorillaz.
- `write_00068.77s_len2664.bin` — revision 90, track "Lover To Lover" /
  Florence + The Machine / Ceremonials (Deluxe Version).

### 4.1 Top-level keys

| Key | Type | Example | Notes |
|---|---|---|---|
| `revision` | int | `89`, `90` | monotonic sync counter; increments by 1 per sync |
| `timestamp` | datetime | `2026-07-21 09:51:00.515861` | UTC |
| `operations` | array | 5 entries | ordered list of command dicts (§4.2) |

Both captures contained exactly 5 operations in the same order:
`update_db_info`, `insert_album`, `insert_artist`, `insert_track`,
`update_playlist`.

### 4.2 Operation entries

Every entry is a dict with an `operation` string and an int64 `pid`. **pids are
signed 64-bit integers** minted by iTunes (a local hash of some identifier); they
can be negative. Tracks, albums, artists and playlists all reference each other
by pid — no SQLite touched by the host.

Observed operations (superset from both captures and `robly-sync-protocol.md`):

| `operation` | Extra keys | Purpose |
|---|---|---|
| `update_db_info` | `db_info{audio_language,subtitle_language,primary_container_pid}` | sets the container / db-level metadata; `pid` is the container pid |
| `insert_album` | `album{kind:2, name}` | create an album row |
| `insert_artist` | `artist{kind:2, name}` | create an artist row |
| `insert_track` | `item{…}`, `avformat_info{…}`, `location{kind}`, `item_stats{…}` | create a track (metadata in §2.2) |
| `update_playlist` | `container{…}`, `container_ui{…}`, `item_to_container[…]` | (re)define a playlist and its membership (§7) |
| `delete_track` | `pid` only | remove a track (from memory note) |
| `delete_artist` | `pid` only | remove an artist (from memory note) |
| `delete_album` | `pid` only | remove an album (from memory note) |
| `update_track` | `item_stats{…}` | update play/skip counts etc. (from memory note) |

`item_stats` (on `insert_track` / `update_track`) carries playback bookkeeping:
`has_been_played`, `play_count_recent`, `play_count_user`, `skip_count_recent`,
`skip_count_user` (all `0` / `False` for a fresh track).

### 4.3 Abbreviated real example

From `write_00038.36s_len2433.bin` (pids shortened for readability; they are full
int64 in the file):

```python
{
  'revision': 89,
  'timestamp': datetime(2026, 7, 21, 9, 51, 0, 515861),
  'operations': [
    {'operation': 'update_db_info',
     'pid': 2360594540391229597,
     'db_info': {'audio_language': -1, 'subtitle_language': -1,
                 'primary_container_pid': -3955241294559675470}},

    {'operation': 'insert_album',
     'pid': 5872128763135693765,
     'album': {'kind': 2, 'name': 'Demon days'}},

    {'operation': 'insert_artist',
     'pid': -8546577321144624322,
     'artist': {'kind': 2, 'name': 'Gorillaz'}},

    {'operation': 'insert_track',
     'pid': -8534246639965460725,
     'item': {'title': 'Dirty harry', 'album': 'Demon days',
              'artist': 'Gorillaz', 'genre': 'Alternative Rock',
              'year': 2005, 'track_number': 5, 'total_time_ms': 223764,
              'album_pid': 5872128763135693765,
              'artist_pid': -8546577321144624322,
              'artwork_cache_id': 119, 'artwork_checksum': 271224,
              'is_song': True, 'remember_bookmark': False,
              'sort_name': 'Dirty harry', 'sort_album': 'Demon days',
              'sort_artist': 'Gorillaz',
              'date_created': datetime(2026, 7, 21, 9, 50, 50)},
     'avformat_info': {'audio_format': 301, 'bit_rate': 128, 'channels': 2,
                       'sample_rate': 44100.0, 'duration': 9865464,
                       'gapless_encoding_delay': 528,
                       'gapless_encoding_drain': 2040,
                       'gapless_heuristic_info': 33554435,
                       'gapless_last_frame_resynch': 3568686},
     'location': {'kind': 'plik audio MPEG'},
     'item_stats': {'has_been_played': False, 'play_count_recent': 0,
                    'play_count_user': 0, 'skip_count_recent': 0,
                    'skip_count_user': 0}},

    {'operation': 'update_playlist', 'pid': 9164580410537624361,
     'container': {...smart-playlist definition...},          # see §7
     'container_ui': {...},
     'item_to_container': [ ...int64 track pids..., -8534246639965460725 ]},
  ]
}
```

Note the cross-references: the track's `album_pid` / `artist_pid` exactly match
the pids of the preceding `insert_album` / `insert_artist` ops, and the new
track's pid (`-8534246639965460725`) appears as the **last** element of the
playlist's `item_to_container` list.

---

## 5. iTunesDB / iTunesCDB

### 5.1 iTunesDB binary structure (Touch 1G path)

Source: `robly/itunesdb.py`, `robly/itunesdb_writer.py`.

Chunked binary at `/iTunes_Control/iTunes/iTunesDB`. Each chunk: 4-byte magic,
u32 LE header_size, u32 LE total_size, then chunk-specific fields and children.

```
mhbd                              database (244-byte header)
  mhsd (type=1) → mhlt → mhit*    master track list
                          mhod*   data objects (title, location, album, …)
  mhsd (type=2) → mhlp → mhyp*    playlists
  mhsd (type=3) → album list      (newer DBs)
```

mhod data-object types robly reads: `1=title, 2=location, 3=album, 4=artist,
5=genre, 6=file_type, 8=comment, 12=composer`. Strings are UTF-16-LE
(`itunesdb_writer._build_string_mhod`).

robly's `add_track` strategy (`itunesdb_writer.py`): clone the first existing
mhit as a template, patch `track_id`/`file_size` and the 5 mhods
(title/artist/album/file_type/location), add an mhip into each master playlist,
splice into the binary, fix parent sizes/counts. Minimum-viable for iOS 1.1.2.

### 5.2 mhbd header — integrity fields

Source: `robly-itunesdb-hash.md`.

| Offset | Size | Field | Notes |
|---|---|---|---|
| `0x08` | 4 | `total_size` | must equal actual file length |
| `0x18` | 8 | `db_id` / `session_id` | random per-sync seed; input to the hash |
| `0x30` | 2 | `hashing_scheme` | 1 = hash58, 2 = hash72 |
| `0x32` | 20 | `unk_0x32` | zeroed during hashing, restored after |
| `0x58` | 20 | **`hash58`** | HMAC-SHA1 integrity hash |
| `0x72`/`0x74` | 46 | **`hash72`** | AES-CBC signature (newer devices) |

### 5.3 hash58 — SOLVED

Source: `robly-itunesdb-hash.md`, `robly/itunesdb_hash.py`.

**Status: solved and verified** against 3 captured iTunesDBs. Pure-Python port of
libgpod's `itdb_hash58.c` lives in `robly/itunesdb_hash.py` (`write_hash58`).

Algorithm summary: zero `db_id`, `unk_0x32`, `hash58`; set `hashing_scheme=1`;
derive a key from `firewire_id = UDID[:8]` via AES S-box substitution of the LCM
of byte-pairs, then `key_seed = SHA1(fixed_18B_const || y16)`,
`key = key_seed || 44 zero bytes`; standard HMAC-SHA1 over the cleaned DB;
restore fields; write result at `0x58`. The iPod Touch 1G **validates hash58**
(despite libgpod's device table nominally reporting hash72 for the Touch
generation).

### 5.4 hash72 — partial

Source: `robly-itunesdb-hash.md`, `robly/itunesdb_hash72.py`.

Signature at offset `0x72` (46 bytes): `01 00 || random[12] ||
AES-CBC(sha1(zeroed_db) || random, iv)`. The per-device **16-byte AES-CBC IV** is
the unknown — robly can `extract_iv_from_existing_db()` from a previously
iTunes-signed DB and cache it per UDID, but a factory-fresh device has no DB to
extract from (chicken-and-egg; user must sync once via iTunes first). It is
**unverified** whether iOS validates the IV (H2) or the signature is
self-verifying (H1); `robly/device.py::upload_music_batch` tries cache → extract →
random in that order. **Note:** the Touch 1G does *not* validate hash72, so this
matters only for the hash72-family devices, which in practice use the
`MediaLibrary.sqlitedb` path anyway (§1.4).

### 5.5 iTunesCDB (the `mhbd` in the Touch 4G capture)

The `mhbd` files in the Touch 4G capture (`write_00038.45s_len6478.bin`,
`…len4957`, `…len5408`) are the iTunes**C**DB — a same-magic database iTunes still
writes on iOS 6 devices for compatibility. Per `robly-cig-signer-hunt.md` it is
**also `.cig`-signed by the same universal signer** as the sync plist. On the
Touch 4G, though, the authoritative store is `MediaLibrary.sqlitedb`, populated by
iOS from the declarative operations — so robly does **not** need to hand-build a
valid iTunesCDB to get tracks to show, provided the declarative path works.

---

## 6. The `.cig` signature — OPEN BLOCKER

Source: `robly-sync-protocol.md`, `robly-cig-signer-hunt.md`, captured 21-byte
files.

### 6.1 What it is

A **21-byte** file sitting next to each signable artifact:

```
byte 0      = 0x01                 (version / type marker)
bytes 1..20 = 20-byte MAC          (custom Apple keyed hash of the file's bytes)
```

Written to `/iTunes_Control/Sync/Media/Sync_NNNNNNNN.plist.cig` (alongside the
plist). The same signer also produces `.cig`-style integrity blobs for the
iTunesCDB (`mhbd`), iTunesPrefs (`frpd`), ArtworkDB (`mhff`), auxiliary XML
plists, and FairPlay MP3 content hashes — it is a **universal Apple signer**.

### 6.2 Verified input → output pairs (ground truth)

Parsed from the capture directory (MACs confirmed against `robly-sync-protocol.md`
test-cases):

| Sync plist | Length | `.cig` MAC (20 bytes) |
|---|---|---|
| `write_00038.36s_len2433.bin` | 2433 | `3fee75d398a9274b3692c85e6fcd309d68f0ba42` |
| `write_00068.77s_len2664.bin` | 2664 | `1ddac7e6266ef60479cdaa1066d6521148bc51a7` |

Additional captured pairs on disk elsewhere (Win7/Win11 RE):
`ml_capture/signer_deep/` (1435-byte plist → `8ee4dba4…3d11`) and Win7 ground
truth (`snapshot/ground_truth.json`, input len 0x911 → `ed72f0c9…76a1b8`).

### 6.3 Current status — the MAC algorithm is NOT recovered

This is the single biggest blocker to standalone Touch 4G sync. Extensive RE
(`robly-cig-signer-hunt.md`) established:

- The signer is `iTunes.dll+0xfc2730` (iTunes 11.2) / `iTunes.exe+0xC2FE00`
  (iTunes 12). Calling convention is known (EAX=input ptr, ESI=len, EDI=op-id
  hash, arg3=PCFA descriptor with the on-device path string, arg4=output slot
  `[len, ptr→21B]`). It fires once per signable file.
- It is **NOT** any standard primitive. Exhaustively ruled out: plain
  SHA1/MD5/HMAC-SHA1/HMAC-SHA256[:20] with 60+ candidate keys (empty, zeros,
  "iTunes", "CFA6LPAA", "pmcc", filenames, IPAD/OPAD, …); Windows CryptoAPI
  (CSP/CNG hooks never fire — advapi32 is touched only for
  `CryptAcquireContext`/`CryptGenRandom`/`CryptReleaseContext`, i.e. a context
  handle + entropy); all lockdown pair-record and EscrowBag values as keys; every
  slice of the signer singleton.
- The real algorithm runs from **execute-only (`--x`) anonymous memory** — an
  Apple obfuscation VM (~11 MB region at `0x8f51000`) reached via name-hash
  dispatch. This is why 3 years of static iTunes.dll analysis found no crypto.
  The discovered core is a custom table-driven mixer (`imul 0xEFD035AB`,
  `mod 342` via `0xBFA02FE9` reciprocal, table lookup, second multiplier
  `0xBE711D03`) — **not** standard crypto.
- **Offline emulation status:** a Unicorn-based emulator
  (`D:\robly\reverse\emulate_w7.py`, driven by a Win7 + modern-Frida Stalker
  snapshot) reproduces the signer **bit-exact for 831 instructions** — through the
  name-hash resolver, memset, and the entire VM state setup — before hitting the
  CryptoAPI stub. The `rdtsc`/`esi seed` "divergence" was proven to be a red
  herring (rdtsc cancels: stubbed vs real crypto yield the same MAC). Remaining
  work to finish the offline diff and pinpoint the hashing-loop bug: rdtsc
  injection from the trace, module-based system-DLL skip, and sync-fn stubs. This
  is **close but unfinished**, and open-ended.

### 6.4 Practical paths forward (from the RE notes)

1. **Signer-as-a-service (recommended for shipping):** attach Frida to a running,
   paired iTunes, call the signer live (`FUN_10fc2730`) with robly's plist bytes,
   read back the 21-byte `.cig`. De-risked (calling convention + ground truth
   known). Trade-off: iTunes must be running and paired.
2. **Behavioural bypass (research):** check whether iOS 6 on the Touch 4G actually
   hard-fails `.cig` verification — try `01 || zeros(20)` or `01 || sha1(plist)`,
   or dropping the plist with no `.cig`. Would sidestep the whole problem if
   verification is soft.
3. **Finish the offline emulator:** complete the Win7 Stalker-trace diff to find
   the hashing-loop divergence. Highest-effort, only fully-standalone option.

---

## 7. Playlists

Source: parsed `update_playlist` op in `write_00038.36s_len2433.bin`.

A playlist is defined by an `update_playlist` operation with three parts:

- **`container`** — the playlist definition. For the captured "Ostatnio dodane"
  (Polish "Recently Added") it is a **smart playlist**:

  | Field | Value |
  |---|---|
  | `name` | `'Ostatnio dodane'` |
  | `parent_pid` | `0` |
  | `distinguished_kind` | `204` (a built-in/distinguished playlist id) |
  | `date_created` / `date_modified` | datetimes |
  | `smart_is_dynamic` | `True` |
  | `smart_is_filtered` | `True` |
  | `smart_is_folder` | `False` |
  | `smart_is_genius` | `False` |
  | `smart_is_limited` | `False` |
  | `smart_enabled_only` | `False` |
  | `smart_evaluation_order` | `7` |
  | `smart_limit_kind` | `2` |
  | `smart_limit_order` | `2` |
  | `smart_limit_value` | `25` |
  | `smart_reverse_limit_order` | `0` |
  | `smart_criteria` | ~316-byte binary blob starting `SLst\x00\x01…` (the encoded smart-playlist rules; **format not decoded** — treat as opaque, copy from a captured template if a smart playlist is needed) |

- **`container_ui`** — display state: `album_field_order`, `has_been_shuffled`,
  `is_reversed`, `play_order`, `repeat_mode`, `shuffle_items`.

- **`item_to_container`** — an ordered array of **int64 track pids** that are
  members of the playlist. In the capture this contained 7 pids; the last one
  (`-8534246639965460725`) is exactly the pid of the track inserted by the
  `insert_track` op in the same sync, i.e. the new track is appended to the
  "Recently Added" playlist.

For a **plain (non-smart) playlist**, the `container` would omit the `smart_*`
fields and `item_to_container` would list the chosen track pids in order. This
plain-playlist shape is **inferred, not captured** — the only playlist in these
captures is the distinguished smart "Recently Added" list.

The `pid` on the `update_playlist` op (`9164580410537624361`) is the playlist's
own container pid.

---

## 8. What robly implements today vs. what remains

### 8.1 Implemented and working (Touch 1G / iOS 1.1.2)

| Capability | Module |
|---|---|
| usbmux enumeration + transport | `usbmux.py`, `usb_transport.py` |
| lockdownd QueryType / ValidatePair / StartSession / SSL upgrade | `lockdown.py`, `device.py` |
| AFC client (browse, stat, read, **mode-3 write**, mkdir, flock, remove) | `afc.py` |
| iTunes-style sync-lock session (Synchronizing UI + DB reload) | `device.py::sync_session` |
| iTunesDB parse | `itunesdb.py` |
| iTunesDB add/delete/edit track (mhit/mhod/mhip splice) | `itunesdb_writer.py` |
| **hash58 (SOLVED, verified)** | `itunesdb_hash.py` |
| MP3 metadata (ID3v2 + MPEG frame header) | `mp3_metadata.py` |
| Download / backup / restore, mobilebackup | `download.py`, `backup.py` |
| notification_proxy sync signalling | `notification_proxy.py` |

Net result on the Touch 1G: **music upload works end-to-end** — files land, DB is
rewritten with a valid hash58, and the device shows the new tracks.

### 8.2 Partial / experimental

- **hash72** (`itunesdb_hash72.py`): algorithm implemented, but the per-device
  AES-CBC IV recovery and the H1-vs-H2 validation question are unresolved (§5.4).
- **MediaLibrary.sqlitedb writer** (`medialib_writer.py`): reverse-engineers the
  ~13-table iOS 6 SQLite schema (reusable artist/album pids, `grouping_key`,
  `title_order`, `_MLDatabaseProperties` bookkeeping) but the per-track
  **`integrity` blob** (57 bytes, `04 00…`) format is unknown — the code copies an
  existing track's blob as a smoke test. This module is **not wired into
  `device.py`'s upload path** and is superseded in practice by the declarative
  sync mechanism (§3), which lets iOS write the SQLite itself.

### 8.3 Not yet implemented (Touch 4G / iOS 6 declarative sync)

- **No `Sync_XXXX.plist` builder in the robly package.** The bplist structure is
  fully reverse-engineered (§4) and trivially constructible with `plistlib.dumps`
  in the Apple-binary format, but no module yet emits it. `device.py` currently
  **raises `RuntimeError`** for iOS 6+ devices in `upload_music_batch`, telling
  the user music upload isn't supported there yet.
- **No `.cig` generation** — blocked on the unrecovered MAC (§6). This is the
  gating item; without a valid `.cig`, the declarative sync files are rejected.
- **No `/Airlock/Media/` staging + `SetModTime` trigger** wired into the package
  (the sequence is understood from captures but not coded).

---

## 9. Biggest open unknowns (what still blocks working Touch 4G communication)

1. **The `.cig` MAC algorithm (critical).** The universal Apple signer is a custom
   keyed hash executing from execute-only obfuscated VM memory; no standard
   primitive matches, and offline emulation is bit-exact only up to the crypto
   stub (831 instructions). Until this is either reproduced offline, obtained via
   signer-as-a-service, or bypassed (if iOS soft-fails verification), **standalone
   Touch 4G music sync cannot be built.** This is *the* blocker.

2. **Whether iOS 6 actually enforces `.cig`.** Untested. If verification is
   soft-fail (accepts `01 || zeros(20)` or `01 || sha1(plist)`), the entire signer
   problem disappears. This cheap experiment has not been run and would decide the
   whole architecture — worth doing first.

3. **The `MediaLibrary.sqlitedb` `integrity` blob** (57-byte `04 00…` per track).
   Only relevant if robly ever writes the SQLite directly instead of going through
   declarative sync; its format is unknown. The declarative path avoids it by
   design, but if that path proves unviable this becomes the fallback blocker.

Secondary/opaque items (workable by copying templates, not true blockers):
the `smart_criteria` `SLst…` blob format (§7), the hash72 per-device IV /
validation model (§5.4), and the internal structure of the iTunesCDB `mhbd` on
iOS 6 (not needed if the declarative path works).
