#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
split_oversized.py — block-partition files that exceed jsDelivr's 20 MB limit.

jsDelivr refuses ANY single file over 20 MB with HTTP 403
("File size exceeded the configured limit of 20 MB"). This tool partitions
those files into fixed 16 MB blocks stored beside the logical file, keeps a
root-level index (splits.json), verifies reassembly, and (phase 3 only)
swaps manifest.json over to the parts contract.

See SPLITTING.md (repo root) for the full picture and the phase sequencing —
the order is load-bearing: removing an oversized original before the game's
downloader understands `parts` makes that character undownloadable.

Subcommands
    plan      List oversized files (working-tree scan by default;
              --from-api sizes blobs via the GitHub API without a full clone).
    split     Write .partNNN files + splits.json (originals are KEPT).
    verify    Reassemble every split, check md5s; --enforce also fails on
              any oversized file without a splits.json entry (phase-3 guard).
    manifest  Preview (default) or --apply the manifest.json `parts` injection.
    cutover   split + verify + manifest --apply + git rm originals — phase 3
              only, gated behind --confirm-downloader-support.

Python 3.6+, standard library only.
"""

import argparse
import hashlib
import json
import os
import posixpath
import subprocess
import sys
import urllib.parse
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SPLITS_PATH = REPO / "splits.json"
MANIFEST_PATH = REPO / "manifest.json"

# jsDelivr's hard per-file limit. A file STRICTLY over this is 403'd forever.
LIMIT_MB = 20
# Block size with a comfortable margin under the limit.
DEFAULT_BLOCK_MB = 16
API_BASE = "https://api.github.com"
REPO_SLUG = "FightingGameEngine/DemoAssets"
BRANCH = "main"


# ---------------------------------------------------------------- helpers

def md5_file(path):
    """Streaming md5 of a file (never allocates the whole file)."""
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def load_splits():
    if SPLITS_PATH.exists():
        with open(SPLITS_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    return {"format": 1, "limitMB": LIMIT_MB, "blockMB": DEFAULT_BLOCK_MB,
            "splits": {}}


def save_splits(d):
    with open(SPLITS_PATH, "w", encoding="utf-8") as f:
        json.dump(d, f, indent=2, ensure_ascii=False)
        f.write("\n")


def git(*args):
    return subprocess.run(["git", "-C", str(REPO)] + list(args),
                          capture_output=True, text=True)


def api_json(url, token=None):
    req = urllib.request.Request(url)
    if token:
        req.add_header("Authorization", "token " + token)
    req.add_header("User-Agent", "split-oversized")
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode("utf-8"))


def github_token():
    tok = os.environ.get("GITHUB_TOKEN", "").strip()
    if not tok:
        print("  NOTE: GITHUB_TOKEN not set — unauthenticated API is limited "
              "to ~60 requests/hour per IP.", file=sys.stderr)
    return tok or None


# ---------------------------------------------------------------- scanning

def scan_disk():
    """All files in the working tree (skipping .git) over the limit."""
    out = []
    for root, dirs, files in os.walk(REPO):
        dirs[:] = [d for d in dirs if d != ".git"]
        for name in files:
            p = Path(root) / name
            try:
                size = p.stat().st_size
            except OSError:
                continue
            if size > LIMIT_MB * 1024 * 1024:
                out.append((str(p.relative_to(REPO)).replace(os.sep, "/"), size))
    return sorted(out)


def scan_api():
    """All blobs over the limit, sized via the GitHub trees API (no blobs)."""
    token = github_token()
    data = api_json(
        f"{API_BASE}/repos/{REPO_SLUG}/git/trees/{BRANCH}?recursive=1", token)
    if data.get("truncated"):
        print("  ERROR: GitHub tree API response truncated; run a full scan "
              "from a real clone instead.", file=sys.stderr)
        sys.exit(2)
    out = []
    for t in data.get("tree", []):
        if t.get("type") == "blob" and t.get("size", 0) > LIMIT_MB * 1024 * 1024:
            out.append((t["path"], t["size"]))
    return sorted(out)


def oversize_unsupplied(split_index):
    """Oversized files (disk) with no splits.json entry — the guard's list."""
    have = {k.casefold() for k in split_index.get("splits", {})}
    return [p for p, _ in scan_disk() if p.casefold() not in have]


# ---------------------------------------------------------------- plan

def cmd_plan(args):
    rows = scan_api() if args.from_api else scan_disk()
    if not rows:
        print("OK: no files over %d MB." % LIMIT_MB)
        return 0
    splits = load_splits()
    # case-insensitive: repo dirs (venom/, Onslaught/) and manifest cdnBase
    # (Venom/, onslaught/) disagree on case, and splits.json keys use the
    # REAL repo paths — never assume exact case between the two sources.
    have = {k.casefold(): k for k in splits.get("splits", {})}
    total = sum(s for _, s in rows)
    print("%d file(s) over %d MB, %0.1f MB total (per jsDelivr these are "
          "permanent 403s):" % (len(rows), LIMIT_MB, total / 1048576))
    for path, size in rows:
        key = have.get(path.casefold())
        status = "SPLIT (%d parts)" % len(
            splits["splits"][key]["parts"]) if key else "UNSPLIT"
        print("  %8.1f MB  %-70s %s" % (size / 1048576, path, status))
    unsupplied = [p for p, _ in rows if p.casefold() not in have]
    if unsupplied:
        print("\n%d unsplit — run: python3 tools/split_oversized.py split"
              % len(unsupplied))
    return 0


# ---------------------------------------------------------------- split

def split_one(root, rel_path, block_bytes):
    """Write .partNNN files beside the original and index them. Returns entry."""
    src = root / rel_path
    size = src.stat().st_size
    n_parts = (size + block_bytes - 1) // block_bytes
    parts = []
    whole = hashlib.md5()
    with open(src, "rb") as f:
        for i in range(n_parts):
            data = f.read(block_bytes)
            if not data:
                break
            whole.update(data)
            part_rel = rel_path + ".part%03d" % i
            part_abs = root / part_rel
            part_abs.parent.mkdir(parents=True, exist_ok=True)
            with open(part_abs, "wb") as pf:
                pf.write(data)
            parts.append({"path": part_rel, "bytes": len(data),
                          "md5": hashlib.md5(data).hexdigest()})
            print("    part%03d  %8.2f MB  %s" % (i, len(data) / 1048576,
                                                  part_rel))
    if len(parts) != n_parts:
        raise RuntimeError("short read while splitting %s" % rel_path)
    return {"size": size, "md5": whole.hexdigest(), "parts": parts}


def cmd_split(args):
    files = scan_disk()
    if args.only:
        want = set(args.only)
        files = [f for f in files if f[0] in want]
        missing = want - {p for p, _ in files}
        if missing:
            print("ERROR: not oversized/not found: %s" % sorted(missing),
                  file=sys.stderr)
            return 2
    if not files:
        print("OK: nothing over %d MB to split." % LIMIT_MB)
        return 0
    block_bytes = args.block_mb * 1024 * 1024
    splits = load_splits()
    splits["limitMB"] = LIMIT_MB
    splits["blockMB"] = args.block_mb
    print("Splitting %d file(s) into %d MB blocks (originals are KEPT until "
          "the phase-3 cutover):" % (len(files), args.block_mb))
    for path, size in files:
        print("  %s  (%.1f MB)" % (path, size / 1048576))
        splits["splits"][path] = split_one(REPO, path, block_bytes)
    save_splits(splits)
    print("\nWrote %s." % SPLITS_PATH.relative_to(REPO))
    print("NEXT: python3 tools/split_oversized.py verify")
    print("REMINDER: keep this repo's >20MB originals until the phase-3 "
          "cutover (SPLITTING.md section 3) — the game's downloader must "
          "support `parts` before they are removed.")
    return 0


# ---------------------------------------------------------------- verify

def verify_one(root, rel_path, entry):
    """Reassemble from parts by hashing; check sizes and both md5 layers."""
    whole = hashlib.md5()
    total = 0
    for part in entry["parts"]:
        p = root / part["path"]
        if not p.exists():
            return "missing part %s" % part["path"]
        actual = p.stat().st_size
        if actual != part["bytes"]:
            return "part %s is %d B, index says %d" % (
                part["path"], actual, part["bytes"])
        h = hashlib.md5()
        with open(p, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
        if h.hexdigest() != part["md5"]:
            return "part %s md5 mismatch (corrupted or stale)" % part["path"]
        with open(p, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                whole.update(chunk)
        total += actual
    if total != entry["size"]:
        return "reassembled %d B, index says %d" % (total, entry["size"])
    if whole.hexdigest() != entry["md5"]:
        return "whole-file md5 mismatch (index stale vs parts?)"
    return None


def cmd_verify(args):
    splits = load_splits()
    entries = splits.get("splits", {})
    failures = 0
    for path, entry in sorted(entries.items()):
        err = verify_one(REPO, path, entry)
        if err:
            failures += 1
            print("FAIL %s: %s" % (path, err), file=sys.stderr)
        else:
            print("OK   %s  (%d parts, %.1f MB, md5 %s...)" % (
                path, len(entry["parts"]), entry["size"] / 1048576,
                entry["md5"][:8]))
    bad = oversize_unsupplied(splits)
    for p in bad:
        print("GUARD %s is over %d MB with no splits entry" % (p, LIMIT_MB),
              file=sys.stderr)
    if args.enforce and (failures or bad):
        print("ENFORCE: failing (%d broken split(s), %d unsplit oversized)."
              % (failures, len(bad)), file=sys.stderr)
        return 1
    if failures:
        return 1
    if bad:
        print("\n%d oversized file(s) not yet split — fine in phase 1/2, "
              "forbidden after the cutover." % len(bad))
    elif entries:
        print("\nAll splits verified; no unsupplied oversized files remain.")
    return 0


# ---------------------------------------------------------------- manifest

def char_repo_dir(entry):
    """charsMARVEL/Venom from a manifest entry's cdnBase (unquotes %20)."""
    marker = "@main/"
    base = entry.get("cdnBase", "")
    if marker not in base:
        return None
    rel = base.split(marker, 1)[1].rstrip("/")
    return posixpath.normpath(urllib.parse.unquote(rel))


def manifest_changes():
    """Load manifest.json, inject parts for split files.

    Contract notes (documented in SPLITTING.md):
    - `parts` entries are keyed by the file name relative to cdnBase and are
      consumed by the downloader INDEPENDENTLY of `files` — a split file that
      no .def [Files] section lists (e.g. Ironfistend.sff, referenced only
      from state files) still gets downloaded and injected into the VFS.
    - Block paths keep the REAL on-disk casing including subdirectories
      (SPRITES/Venom.sff.part000); raw/jsDelivr resolve them case-insensitively
      in practice, but the real path is what exists.
    - splits.json keys use real repo paths; manifest cdnBase case can differ
      (venom/ vs Venom/) — all matching below is case-insensitive.
    """
    with open(MANIFEST_PATH, "r", encoding="utf-8") as f:
        manifest = json.load(f)
    entries = load_splits().get("splits", {})
    lower_entries = {k.casefold(): k for k in entries}
    report, touched = [], 0
    matched = set()
    for c in manifest.get("characters", []):
        d = char_repo_dir(c)
        if not d:
            continue
        dl = d.casefold() + "/"
        c_splits = {}  # cdnBase-relative name (real casing) -> split entry
        for cl, orig in lower_entries.items():
            if cl.startswith(dl) and orig.count("/") >= 2:
                # the remainder after the REAL two-component dir prefix is
                # exactly the cdnBase-relative path (real casing, subdirs kept)
                remainder = orig.split("/", 2)[2]
                c_splits[remainder] = entries[orig]
                matched.add(cl)
        if not c_splits:
            continue
        cl_keys = {k.casefold() for k in c_splits}
        dropped = [f for f in c.get("files", []) if f.casefold() in cl_keys]
        orphans = [k for k in sorted(c_splits, key=str.casefold)
                   if k.casefold() not in {f.casefold() for f in dropped}]
        c["files"] = [f for f in c.get("files", []) if f.casefold() not in cl_keys]
        c["parts"] = {}
        for k in sorted(c_splits, key=str.casefold):
            e = c_splits[k]
            c["parts"][k] = {
                "size": e["size"], "md5": e["md5"],
                "blocks": [{"path": p["path"].split("/", 2)[2],
                            "bytes": p["bytes"], "md5": p["md5"]}
                           for p in e["parts"]],
            }
        touched += 1
        note = ("; ORPHAN (not in files, consumed via parts): %s" %
                ", ".join(orphans)) if orphans else ""
        report.append("  %s: %d file(s) -> parts (%s)%s" % (
            c["id"], len(c_splits),
            ", ".join(sorted(c_splits, key=str.casefold)), note))
    orphans = [lower_entries[k] for k in sorted(lower_entries) if k not in matched]
    if orphans:
        report.append("  UNMATCHED split(s) — no manifest character claims "
                      "them; the cutover must NOT git rm these: %s" %
                      ", ".join(orphans))
    return manifest, report, touched, orphans


def cmd_manifest(args):
    manifest, report, touched, unmatched = manifest_changes()
    if not touched:
        print("OK: no manifest changes needed (nothing split, or oversized "
              "files already moved to parts).")
        return 0
    print("%d character(s) would change:" % touched)
    print("\n".join(report))
    if not args.apply:
        print("\nDRY RUN — nothing written. Phase-3 only: "
              "python3 tools/split_oversized.py manifest --apply")
        return 0
    with open(MANIFEST_PATH, "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2, ensure_ascii=False)
        f.write("\n")
    print("Wrote %s. REMINDER: only do this AFTER the game downloader "
          "supports `parts` (SPLITTING.md section 3)." % MANIFEST_PATH.name)
    return 0


# ---------------------------------------------------------------- cutover

def cmd_cutover(args):
    if not args.confirm_downloader_support:
        print("REFUSING: the cutover removes the oversized originals and "
              "moves manifest.json to the parts contract. That is phase 3 "
              "and is only safe once the game downloader (FightingGameEngine"
              "-Demo F-057) actually consumes `parts`. Re-run with "
              "--confirm-downloader-support when it does.", file=sys.stderr)
        return 2
    print("[1/4] split")
    rc = cmd_split(argparse.Namespace(only=None, block_mb=DEFAULT_BLOCK_MB))
    if rc:
        return rc
    print("\n[2/4] verify")
    if cmd_verify(argparse.Namespace(enforce=True)):
        return 1
    print("\n[3/4] manifest --apply")
    _, _, _, unmatched = manifest_changes()
    if unmatched:
        print("REFUSING: %d split(s) match no manifest character; removing "
              "them would orphan bytes the game never downloads. Resolve the "
              "manifest first:" % len(unmatched), file=sys.stderr)
        for u in unmatched:
            print("  " + u, file=sys.stderr)
        return 1
    if cmd_manifest(argparse.Namespace(apply=True)):
        return 1
    print("\n[4/4] git rm the oversized originals")
    for path in load_splits().get("splits", {}):
        if path.casefold() in {u.casefold() for u in unmatched}:
            print("  skipped (unmatched) %s" % path)
            continue
        r = git("rm", "-q", "--", path)
        if r.returncode:
            print("git rm failed for %s: %s" % (path, r.stderr.strip()),
                  file=sys.stderr)
            return 1
        print("  removed %s" % path)
    print("\nCutover staged. ONE commit with all of it, then push:")
    print('  git add -A && git commit -m "split: block-partition oversized '
          'files (SPLITTING.md phase 3)" && git push')
    print("Then purge the new part URLs (see SPLITTING.md section 2) and "
          "run: python3 tools/split_oversized.py verify --enforce")
    return 0


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(
        description="Block-partition files over jsDelivr's 20 MB limit "
                    "(see SPLITTING.md)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("plan", help="list oversized files")
    p.add_argument("--from-api", action="store_true",
                   help="size blobs via GitHub API (thin clones)")
    p.set_defaults(fn=cmd_plan)

    p = sub.add_parser("split", help="write .partNNN + splits.json")
    p.add_argument("--block-mb", type=int, default=DEFAULT_BLOCK_MB)
    p.add_argument("--only", nargs="*", help="restrict to these repo paths")
    p.set_defaults(fn=cmd_split)

    p = sub.add_parser("verify", help="reassemble + md5 + guard")
    p.add_argument("--enforce", action="store_true",
                   help="fail on broken splits AND unsplit oversized files")
    p.set_defaults(fn=cmd_verify)

    p = sub.add_parser("manifest", help="manifest.json parts injection")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(fn=cmd_manifest)

    p = sub.add_parser("cutover", help="phase-3 chain (gated)")
    p.add_argument("--confirm-downloader-support", action="store_true")
    p.set_defaults(fn=cmd_cutover)

    args = ap.parse_args()
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
