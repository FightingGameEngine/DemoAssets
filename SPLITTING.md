# SPLITTING.md — Oversized files and the block-partitioning scheme

**Status: Phase 1 shipped (docs + tools). Phase 2 (the actual split + game-side
consumer) is pending — see "Phases" below.**
Designed 2026-12-10 after the F-056 audit (game repo:
`FightingGameEngine-Demo`, FINDINGS.md F-055/F-056).

---

## 1. Why this exists

Characters in this repo are served to players through **jsDelivr**
(`https://cdn.jsdelivr.net/gh/FightingGameEngine/DemoAssets@main/...`), which
the game fetches **directly from the browser**. jsDelivr has a hard per-file
limit:

> `File size exceeded the configured limit of 20 MB.` — jsDelivr's actual
> response body for any file over 20 MB (HTTP 403, permanent, not transient).

13 of the 87 roster characters carried at least one file over that limit
at audit time; the live census (`plan --from-api`) found **15 files across
14 characters**, 495 MB total. For those files jsDelivr returns 403 forever,
and every player download is rescued by the game's `/api/cdn` proxy (Vercel
serverless → raw.githubusercontent, no edge cache), which:

- burns the Vercel **Fast Origin Transfer** quota (10 GB/month on Hobby) —
  one Ironfist or Venom download is ~55 MB of proxy traffic, onslaught ~75 MB;
- is slower than the CDN edge for everyone.

Files **under** 20 MB are unaffected and must stay exactly as they are.

### The measured offenders (2026-12-10, GitHub trees API — the live census
is authoritative: `python3 tools/split_oversized.py plan --from-api`)

| Character | Oversized file | Size |
|---|---|---|
| Agent venom | `Agent venom.sff` | 35.9 MB |
| Cyclops | `Cyclops.sff` | 25.0 MB |
| DoctorStrange | `DoctorStrange.sff` | 41.9 MB |
| Groot | `Groot4.snd` | 30.3 MB |
| Ironfist | `Ironfistend.sff` | 56.4 MB |
| M.O.D.O.K | `M.O.D.O.K.snd` | 20.2 MB |
| Namor | `MarvelTemplate.snd` | 21.2 MB |
| onslaught | `onslaught.sff` | 32.8 MB |
| onslaught | `onslaught.snd` | 42.0 MB |
| Phoenix | `Phoenix.snd` | 22.8 MB |
| RHINO_EOH | `RHINO_EOH.snd` | 21.0 MB |
| Taskmaster | `Taskmaster.sff` | 27.9 MB |
| Thanos | `thanos.sff` | 36.2 MB |
| venom | `SPRITES/Venom.sff` | 55.5 MB |
| Warmachine | `Warmachine.sff` | 26.4 MB |

Two census traps this table proves, both handled by the tool:

- **`Ironfistend.sff` is in NO manifest `files` list** — it is referenced
  only from state files, which is exactly why a manifest-based enumeration
  missed it. The tool's census scans the repo tree, and the manifest contract
  consumes `parts` entries independently of `files` ("orphan" files).
- **Repo dir casing and manifest cdnBase casing disagree** (`charsMARVEL/venom/`
  on disk vs `.../charsMARVEL/Venom/` in cdnBase; `Onslaught` vs `onslaught`).
  All tool matching is case-insensitive; block paths keep the real on-disk
  casing.

> Note: jsDelivr ALSO permanently refuses every `.cmd` file (bare `Forbidden`
> response — an extension-based refusal, unrelated to size). Splitting cannot
> fix that one; the game's proxy fallback already handles it and the files are
> tiny. Don't confuse the two 403 classes.

---

## 2. The scheme (block partitioning)

Each oversized file is partitioned into **fixed 16 MB blocks** (a comfortable
margin under the 20 MB limit) that live **next to the logical file**:

```
charsMARVEL/Venom/SPRITES/Venom.sff          ← 55.5 MB original
  → charsMARVEL/Venom/SPRITES/Venom.sff.part000   (16 MB)
  → charsMARVEL/Venom/SPRITES/Venom.sff.part001   (16 MB)
  → charsMARVEL/Venom/SPRITES/Venom.sff.part002   (16 MB)
  → charsMARVEL/Venom/SPRITES/Venom.sff.part003   (7.5 MB remainder)
```

- Blocks are **plain binary slices** (`part(N) = file[N*16MB : (N+1)*16MB]`) —
  reassembly is byte concatenation, nothing clever.
- The index is **`splits.json`** at the repo root:

```json
{
  "format": 1,
  "limitMB": 20,
  "blockMB": 16,
  "splits": {
    "charsMARVEL/Venom/SPRITES/Venom.sff": {
      "size": 58169958,
      "md5": "<md5 of the reassembled whole>",
      "parts": [
        { "path": "charsMARVEL/Venom/SPRITES/Venom.sff.part000",
          "bytes": 16777216, "md5": "<per-part md5>" }
      ]
    }
  }
}
```

Per-part md5 means a corrupted block is retried **alone**, not the whole 55 MB.
The whole-file md5 is what the game verifies before trusting the bytes
(netplay requires byte-consistent rosters).

### The manifest contract (what the game reads)

The game reads `manifest.json` (proxied by the game repo's
`/api/assets-manifest` route). A character entry whose files are split gains a
`parts` map **keyed by the original file name relative to `cdnBase`**, and the
oversized name is **removed from `files`**:

```json
{
  "id": "Venom",
  "cdnBase": "https://cdn.jsdelivr.net/gh/FightingGameEngine/DemoAssets@main/charsMARVEL/Venom/",
  "files": ["Venom.def", "Venom.cmd", "..."],
  "parts": {
    "SPRITES/Venom.sff": {
      "size": 58169958, "md5": "...",
      "blocks": [ { "path": "SPRITES/Venom.sff.part000", "bytes": 16777216, "md5": "..." } ]
    }
  }
}
```

The game-side downloader (phase 2) then: fetches every block **directly from
jsDelivr** in parallel (stamped `?v=` like every other asset) → concatenates →
verifies the whole-file md5 → stores the reassembled blob in IndexedDB under
the original logical path. **`parts` entries are consumed independently of
`files`** — that is what covers state-file-referenced bytes like
`Ironfistend.sff` that no `.def [Files]` section lists. The engine's VFS
keeps opening `chars/Venom/SPRITES/Venom.sff` — the wasm never learns about
parts.

Fallbacks stay intact: during jsDelivr's branch-ref propagation window (minutes
up to ~12 h for `@main`) a fresh block may 404 on the CDN — the downloader's
`/api/cdn` proxy fallback covers it (raw.githubusercontent serves the new
commit instantly). After the phase-2 cutover, a purge of the split files
accelerates propagation: <https://purge.jsdelivr.net/gh/FightingGameEngine/DemoAssets@main/<path>>.

---

## 3. Phases (sequencing is safety-critical)

**Phase 1 — shipped: docs + tools.** No `.part` files exist yet, `manifest.json`
untouched, players see zero change. Running `split` at this point only ADDS
parts alongside the originals (harmless but heavy: ~460 MB of new blobs) —
don't run it before phase 2 unless you want the CDN warm-up.

**Phase 2 — pending (game repo `FightingGameEngine-Demo`, item F-057):** the
downloader learns the `parts` contract. ONLY AFTER that support is deployed:

**Phase 3 — cutover, one atomic commit in this repo:**

```
python3 tools/split_oversized.py split            # write .partNNN + splits.json
python3 tools/split_oversized.py verify           # reassemble + md5, guard scan
python3 tools/split_oversized.py manifest --apply # inject `parts`, drop oversized from `files`
git rm "charsMARVEL/Venom/SPRITES/Venom.sff"      # (every oversized original)
# one commit with all of the above, then push
```

`tools/split_oversized.py cutover` chains those steps and refuses to run
without `--confirm-downloader-support` because **the phase order is load-bearing**:
removing the originals (or emptying their `files` entries) before the game
understands `parts` makes those 13 characters undownloadable for everyone.

After the cutover, `plan` must report zero oversized-and-unsupplied files —
that is also the standing rule:

> **Rule: no file over 20 MB may ever be committed to this repo without a
> `splits.json` entry.** `verify --enforce` exits non-zero otherwise; wire it
> into your pre-push habit (or CI) after phase 3.

---

## 4. Tool reference (`tools/split_oversized.py`)

```
plan                  List oversized files. Scans the working tree, or uses
  --from-api            the GitHub API to size blobs without a full clone
                        (respects GITHUB_TOKEN for rate limits).
split                 Partition every (or --only PATH) oversized file into
  [--block-mb N]        16 MB parts, write splits.json, verify each
                        reassembly md5 as it goes. Originals are KEPT.
verify                Reassemble every split from parts and check md5s
  [--enforce]           (streaming — never allocates the whole file).
                        --enforce additionally FAILS on any oversized file
                        without a splits.json entry (phase-3 guard).
manifest              Print the manifest.json `parts` injection as a preview
  [--apply]             (default) or write it. Refuses if splits.json is
                        missing entries for oversized manifest files.
cutover               split + verify + manifest --apply + git rm originals in
  --confirm-            one guided sequence. Requires
  downloader-support    --confirm-downloader-support (phase 3 only).
```

Requires Python 3.6+, standard library only. `plan --from-api` and `cutover`
need `GITHUB_TOKEN` set (Contents read; cutover runs locally on a clone you
push yourself).

---

## 5. Background reading

- Why the direct-to-jsDelivr design exists and what the proxy fallback costs:
  game repo `src/app/api/cdn/[...path]/route.ts` header comments (the Oct-2025
  content-length incident) and FINDINGS.md F-056 in `FightingGameEngine-Demo`.
- The other permanent 403 class (.cmd files): FINDINGS.md F-056, class 2.
- Character adding guide for this repo: `INSTRUCTIONS.md`.
