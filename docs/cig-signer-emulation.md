# robly `.cig` signer — reverse engineering & offline emulation

**Status: 2026-07-23.** The offline emulator reproduces the real signer
**bit-for-bit for 10 318 of 17 687 instructions (58 %), covering the entire hash
loop.** The remaining divergence is a diff-tooling artifact (crypto-stub
alignment), not an algorithm bug. This document explains exactly how the current
setup works, end to end, so the final fix can be finished and the algorithm
ported to pure Python.

---

## 0. TL;DR

- The `.cig` file that signs each `Sync_XXXX.plist` is **21 bytes = `0x01` + a
  20-byte MAC**. The MAC is produced by a heavily obfuscated Apple function.
- Signer entry: **`iTunes.dll + 0xfc2730`** (`FUN_10fc2730`). Custom
  register-based calling convention. Runs on the **main thread**.
- The actual hashing runs from **anonymous execute-only memory** (a runtime-
  generated VM) — which is why years of static analysis of `iTunes.dll` found no
  crypto.
- We **cannot** run Frida Stalker (instruction tracer) on the Windows XP VM (the
  XP-compatible Frida is ancient and Stalker crashes). We **can** on a **Windows
  7 VM with modern Frida 16.2.1**, using the **same iTunes 11.2** binary.
- Approach: on Win7, in **one** signer call, capture a full **memory snapshot** +
  a **Stalker instruction trace** (registers per instruction) + the **ground-truth
  MAC**. Then a **Unicorn-based emulator** replays the snapshot and **diffs every
  instruction against the trace**. The first divergence pinpoints any bug.
- Result: perfect match through the whole hash loop; the last 42 % diverges only
  because of how the crypto call is stubbed in the tracer vs the emulator.

---

## 1. What the signer is

`FUN_10fc2730` (at `iTunes.dll + 0xfc2730` in iTunes 11.2.0.114) is Apple's
universal integrity signer. It signs sync bplists, `iTunesCDB`, prefs, artwork,
etc. — same code path. For our purposes it signs `Sync_XXXX.plist` producing
`Sync_XXXX.plist.cig`.

**Calling convention (custom, register-based):**

| Register / arg | Meaning |
|---|---|
| `EAX` | pointer to input bytes (the bplist) |
| `ESI` | input length |
| `EDI` | operation-id / per-call tag (looks random, e.g. `0xee0c3f7`) |
| `[esp+4]` | also the input pointer (stack arg) |
| `[esp+0x14]` (`arg4`) | pointer to the output descriptor: signer writes `[length, ptr→cig]` here |

**Output:** a 21-byte buffer `0x01 || MAC[20]`, allocated on the heap during the
call (`CFDataCreateWithBytesNoCopy(21)`), with its length + pointer written into
the `arg4` descriptor.

**Determinism:** the MAC is a deterministic function of the input plist. Verified
by capturing multiple input→output pairs, and by confirming the MAC is identical
whether the internal CryptoAPI calls run for real or are stubbed (see §2).

---

## 2. The obfuscation (why this was hard)

The signer uses commercial-grade VM/obfuscation (Apple's FairPlay-style):

1. **Execute-only anonymous code.** The real hashing runs from anonymous memory
   pages marked **`--x` (execute, no read)**. A "builder" materialises the code
   at runtime from a compact/encrypted blob in `iTunes.dll` data. Normal memory
   dumpers get an access violation on those pages; we force them readable with
   `Memory.protect(base, size, 'rwx')` before dumping. (This is why static
   analysis of `iTunes.dll` on disk found nothing — the code isn't there as code.)

2. **Name-hash resolvers.** Instead of direct calls, the code does
   `target = RESOLVE(hash_constant)` then `call target`. Four resolvers:
   `0xfcc850` (A), `0xfd9dd0` (B), `0xfbfba0` (C), `0xfd7be0` (D). They walk a
   table and XOR-deobfuscate a function pointer.

3. **`rdtsc` everywhere, driving control flow.** `rdtsc` is read constantly and
   mixed into state and **into branch conditions** (opaque predicates / anti-
   debug timing). Changing the `rdtsc` values changes the emulated instruction
   count dramatically. Crucially the `rdtsc` contribution **cancels** — the final
   MAC is `rdtsc`-independent (that's why the MAC is deterministic across real
   runs with different real TSCs).

4. **Computed jumps** with duplicated jump tables at multiple bases (Ghidra
   "could not recover jumptable").

5. **CryptoAPI as entropy only.** The signer calls `CryptAcquireContextA` +
   `CryptGenRandom` (via a thunk at `iTunes.dll+0x10d0d80` → `advapi32`), but
   **never `CryptCreateHash`/`CryptHashData`**. The random is obfuscation that
   cancels: stubbing `CryptAcquireContext`→fake handle, `CryptGenRandom`→`0xA5`
   bytes, `CryptReleaseContext`→TRUE yields the **identical** ground-truth MAC.
   So the MAC is a custom internal hash, not Windows crypto.

The core mixing looks like this (dumped from execute-only memory around
`0x8fddf1f` on XP; addresses are per-run):

```asm
imul ecx, eax, 0xEFD035AB        ; multiply by a mixing constant
mov  edi, 0xBFA02FE9
mul  edi ; shr edx,7 ; imul eax,edx,0x156 ; sub ecx,eax   ; ecx mod 342 (magic-number division)
xor  esi, 0xA04DF715
imul esi, 0xBE711D03              ; second mixing constant
...
lea  eax, [ecx*4 + <table>]       ; index a 342-entry table
mov  eax, [eax]                   ; table lookup
```

The constants (`0xEFD035AB`, `0xBFA02FE9`, `0xA04DF715`, `0xBE711D03`) are **not**
SHA/MD5/any standard constants — they are custom Apple mixing multipliers. The
`mod 342` + table lookup is a hash-map / substitution structure.

---

## 3. Why the platform matters

| | Windows XP VM | Windows 7 VM |
|---|---|---|
| iTunes | 11.2.0.114 (32-bit) | **same 11.2.0.114** |
| Frida | ancient (XP support dropped ~2018) | **16.2.1 (modern)** |
| Interceptor hooks | work | work |
| **Stalker (instruction tracer)** | **crashes** (Frida-age bug) | **works** |

The XP crashes were **Frida's age**, not anti-analysis — proven by hooking the
pipeline functions on XP while the signer still produced the correct MAC. Moving
to Win7 with modern Frida gives a working Stalker, which is the whole key: we get
a per-instruction ground-truth trace to diff the emulator against.

`iTunes.dll` loads at a different base per OS/run (ASLR). On the current Win7 run
the base is **`0x67490000`**; the emulator rebases all constants by
`DELTA = base − 0x10000000`.

---

## 4. The tooling pipeline

All under `D:\robly\reverse\`. `D:\robly` is a **read-only** shared folder from
the Win7 VM, so Win7 scripts write locally and the user copies results back to
`D:\robly\reverse\w7_out\`.

### 4.1 `w7\snap_trace_w7.py` — run on Win7

One signer invocation captures **everything for the same call**:

1. **Hook** `iTunes.dll+0xfc2730` (signer entry).
2. **Snapshot** all memory at entry: every `rw-` range (heap + globals) + all
   anonymous `--x`/`rwx`/`r-x` (the execute-only VM, made readable via
   `Memory.protect`) + `iTunes.dll` `r-x`/`r--` + the system DLLs
   (`kernel32`/`ntdll`/`advapi32`). ~200–220 MB, ~1200 ranges → `snap/rw_*.bin`
   + `snap/manifest.json` (registers, base, range list) + `snap/stack.bin`.
3. **Stalker-trace the body**: on each executed instruction, log
   `(offset, eax, ebx, ecx, edx, esi, edi, esp)`. To make the trace usable:
   - `rdtsc` is intercepted (deterministic sequence intended);
   - **CryptoAPI stubbed** (`Interceptor.replace` → deterministic) so it doesn't
     eat the 30 000-instruction budget;
   - **system-DLL instructions are executed but NOT logged** (so the budget
     covers only `iTunes.dll` + the VM = the actual algorithm).
   The full body is ~**17 687 instructions**.
4. **Ground truth**: on return, read `arg4`'s descriptor → the 21-byte `.cig`.

Outputs (copied to `D:\robly\reverse\w7_out\w7snap\`):
`snap/`, `stalker_full_trace.txt`, `ground_truth.json`.

### 4.2 `emulate_w7.py` — run on the Windows-11 host

1. Loads the Win7 snapshot at **absolute** addresses (no rebasing of the data —
   it's already at Win7 addresses; only the emulator's *constants* are rebased by
   `DELTA`).
2. Restores the **6-byte** signer prologue (Frida's inline hook clobbered the
   entry; must restore only 6 bytes — `55 89 e5 83 e4 f8` — not more, or Win7-
   relocated instructions get overwritten with XP `disp32` operands).
3. Sets registers from the manifest, sets up **FS → TEB** via a ring-0 flat GDT
   (so `fs:[0x18]`/PEB accesses work), maps `KUSER_SHARED_DATA` as a zero page.
4. Runs under Unicorn with a `UC_HOOK_CODE` that, for every instruction:
   - **injects `rdtsc`** values from the trace (the trace records the post-`rdtsc`
     `eax/edx`; `rdtsc` cancels, so using the trace's exact values keeps the emu
     aligned);
   - **stubs the CryptoAPI thunks** (`0x10d0d80`/`d86`/`d8c`) — fake handle,
     `0xA5` random, TRUE — matching the tracer;
   - **diffs**: compares `(offset, eax, ebx, ecx, edx, esi, edi, esp)` against
     `trace[tstart + insn]`. On an address mismatch it **resyncs** (advances the
     trace past a stubbed function the emu skipped). On a register mismatch it
     **stops and reports** the exact instruction + expected vs got.

Alignment: the trace starts mid-prologue at offset `0xfc2736` (Stalker engages a
few bytes in), so the diff aligns there (`ALIGN_OFF = 0xfc2736`).

---

## 5. Current results

Running `emulate_w7.py` against the current Win7 capture (input `@0x5488328`,
len `0x911`, ground truth `01ed72f0c9e7fb1d18d06d80b6db9a7b637c76a1b8`):

- **Matches perfectly for 10 318 / 17 687 instructions (58 %).**
- This spans: prologue → name-hash resolver → `memset` (SSE-aligned zeroing) →
  the **entire VM state setup** (incl. `rdtsc` mixing) → the **whole hash loop**
  (`get_block`/`update` × N iterations) → into finalization (`final2` @
  `0xfdffc0`).
- Everything the emulator could get "wrong" through the deterministic part — it
  gets right, bit-for-bit.

### What the 58 % proves

The algorithm **is** faithfully reproducible offline. The hash math, the VM
dispatch, the `rdtsc` cancellation, the resolvers, the memset — all correct. This
is the hard part and it works.

---

## 6. The remaining divergence (a diff-tooling artifact, NOT an algorithm bug)

**Where:** finalization `final2`, at `0xfdffd2`:

```asm
0xfdffcc: mov eax,[ebp+8]      ; arg0 = hash context
0xfdffcf: mov eax,[eax+0x10]   ; eax = state buffer (this run: 0xfa6f230)
0xfdffd2: mov ecx,[eax+0x10]   ; ecx = state+0x10  ← DIVERGES
                                ;   trace ecx = 0
                                ;   emu   ecx = 0xfa6f298 (a stale stack ptr)
0xfdffdf: mov edx,[eax]         ; loads the rest of the final state words → the MAC
```

`state+0x10` (stack `0xfa6f240`) should be `0` but the emulator has a stale
pointer left over from an earlier loop iteration.

**Root cause:** how the CryptoAPI call is stubbed differs between the tracer and
the emulator:

- The tracer uses `Interceptor.replace` on `advapi32!CryptAcquireContextA` etc.
  Frida redirects the call to a **NativeCallback trampoline living in anonymous
  memory (~`0x9ebf…`)**. So in the trace the crypto path goes
  `call → VM-dispatch(0x9ebf…) → [NativeCallback] → return`.
- The emulator stubs at the **thunk** (`0x10d0d80`) and, when the trace's crypto
  path doesn't line up, **teleport-resyncs** to the return address, injecting all
  registers from the trace.
- That teleport **skips VM-dispatch instructions that write memory** — including
  the write that clears `state+0x10` to `0`. The emulator's registers are then
  correct (injected) but one **memory** location is stale → surfaces 987
  instructions later when finalization reads it.

The relevant `advapi32` IAT entries this run (`base + …`):

| IAT slot | function | value |
|---|---|---|
| `+0x12930c4` | `CryptAcquireContextA` | `0x77269143` |
| `+0x12930c0` | `CryptGenRandom` | `0x7726df30` |
| `+0x12930bc` | `CryptReleaseContext` | `0x7726e08c` |

(These are ASLR-dependent; read them from the IAT at load time, don't hardcode.)

---

## 7. The fix (planned — this is the "A" path)

Make the crypto handling **identical** on both sides so **no memory writes are
skipped**:

**Option 1 (preferred): stub the crypto in the emulator at the `advapi32`
entries, not the thunk, and stop teleporting.**
- Tracer: **remove** the `Interceptor.replace` crypto stub. Let real `advapi32`
  run — it's a system DLL, so it's **not logged** (doesn't eat the trace budget),
  and the trace's crypto path becomes plain `call → thunk → advapi32(unlogged) →
  return`.
- Emulator: read the `advapi32` crypto entry addresses from the IAT
  (`base+0x12930c4/c0/bc`) and **stub at those entries** (fill handle / `0xA5`
  random, return, stdcall-clean). Do **not** stub the thunk; let the emulator run
  the whole VM dispatch normally so its memory writes (incl. the `state+0x10`
  clear, which lives in `iTunes.dll`/VM on the signer's stack — *not* in
  `advapi32`) execute. Use only the normal address-resync to skip the unlogged
  `advapi32` body.
- Caveat to watch: real `CryptGenRandom` returns real random while the emulator
  writes `0xA5`. Since the random cancels, the final MAC is unaffected, but the
  *intermediate* register/memory values differ → the diff would flag them. So the
  tracer must still make `CryptGenRandom` deterministic **without** moving its
  address — i.e. stub it via the **Stalker `transform`** (like `rdtsc`: detect the
  call/instruction and emit a callout), keeping it at the thunk/`advapi32` address
  rather than `Interceptor.replace` (which relocates it).

**Option 2: stub the crypto via the Stalker `transform` at the thunk** (both
tracer and emulator stub at `0x10d0d80`, no address change, no teleport). The
emulator then executes everything up to the thunk (all writes happen) and only
the thunk itself is replaced.

Either way, once the crypto stub no longer skips memory writes, the diff should
run to the end and the emulator should output
`01ed72f0c9e7fb1d18d06d80b6db9a7b637c76a1b8` (the ground truth) — completing the
offline reproduction.

Then: **port the matched instruction sequence to pure Python** (the hash is now
fully understood from the trace + snapshot) → standalone `.cig` generation, no
iTunes required.

---

## 8. File / command reference

| File | Where it runs | Purpose |
|---|---|---|
| `D:\robly\reverse\w7\snap_trace_w7.py` | Win7 VM | snapshot + Stalker trace + ground truth (one call). `python snap_trace_w7.py 180`, then change a star rating; copy `w7snap\` to `D:\robly\reverse\w7_out\`. |
| `D:\robly\reverse\emulate_w7.py` | Win11 host | load Win7 snapshot, diff vs trace. `python emulate_w7.py` (optionally `<hex-addr>` to watch writes to an address). |
| `D:\robly\reverse\w7_out\w7snap\snap\` | — | the memory snapshot (`rw_*.bin`, `manifest.json`, `stack.bin`). |
| `D:\robly\reverse\w7_out\w7snap\stalker_full_trace.txt` | — | per-instruction register trace (`idx  I+0xoff  eax=… … esp=…`). |
| `D:\robly\reverse\w7_out\w7snap\ground_truth.json` | — | the real 21-byte `.cig` for this input. |
| Emulator constants | — | signer `0xfc2730`; resolvers `0xfcc850/0xfd9dd0/0xfbfba0/0xfd7be0`; crypto thunks `0x10d0d80/d86/d8c`; align `0xfc2736`. All rebased by `DELTA = base − 0x10000000`. |

Prerequisites: 32-bit Python + `unicorn` + `iced-x86` on the Win11 host; modern
`frida-tools` on the Win7 VM.

---

## 9. Related documents / memory

- `D:\robly\docs\sync-protocol-reference.md` — the surrounding sync protocol
  (transport, plist/operation/track/playlist structure, iTunesDB). Notes there
  that the **biggest untested unknown** is whether iOS 6 even enforces `.cig` — if
  it soft-fails, this whole signer effort can be bypassed.
- Persistent memory: `robly-cig-signer-hunt.md` (full RE history),
  `robly-sync-protocol.md`, `robly-project.md`, `robly-itunesdb-hash.md`,
  `robly-lockdownd-protocol.md`.
