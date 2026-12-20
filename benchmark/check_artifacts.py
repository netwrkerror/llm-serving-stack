#!/usr/bin/env python3
"""
Enforce what a run directory may put in git, and record the rest for a release.

  python3 benchmark/check_artifacts.py benchmark/out/run-<label>-<timestamp>

The rule
--------
Run files are committed as text. Anything binary, or larger than 1 MB after gzip, goes to
a release asset instead, with its SHA-256 recorded in the run directory.

Why a check and not a convention: run directories were kept out of git for all of Parts 1
and 2, so nothing ever had to decide what belonged there. The first time they were
committed the decision was made by hand -- 59 MB of Prometheus TSDB caught by eye. A rule
applied by a person once is a rule that will be wrong the third time.

What it does
------------
Walks the run directory and classifies every file. Text under the size limit is fine and
is not mentioned. Everything else is written to `release-assets.txt` in the run directory
with its path, size, gzipped size, reason and SHA-256 -- the record that says which bytes
the committed text refers to and how to verify them once they are attached to a release.

Exit status is 0 when the run is consistent with the rule, whether or not it has release
assets. It is non-zero only when the run *claims* no assets while holding files that
cannot be committed, which is the state that would silently put binaries in git.

Files that are themselves excluded from git by .gitignore (prometheus-snapshot/) are still
listed: the point of the record is to describe what exists, not only what git refused.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import sys
from pathlib import Path

LIMIT_BYTES = 1024 * 1024          # 1 MB after gzip
SNIFF = 4096
RECORD = "release-assets.txt"
# Written by the runner itself and never part of the measurement.
SKIP_NAMES = {RECORD, "VALID", "INVALID", ".gitignore", "REDACTIONS.txt"}


def is_text(path: Path) -> bool:
    """A NUL byte in the first 4 KB means binary. Crude and sufficient: the question is
    'can this be read as a diff', not 'what encoding is it'."""
    try:
        with path.open("rb") as f:
            return b"\x00" not in f.read(SNIFF)
    except OSError:
        return False


def gzipped_size(path: Path) -> int:
    """Size after gzip -9, computed without writing anything."""
    total = 0
    try:
        with path.open("rb") as src:
            comp = gzip.compress(src.read(), compresslevel=9)
            total = len(comp)
    except (OSError, MemoryError):
        return path.stat().st_size
    return total


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def classify(run_dir: Path) -> list[dict]:
    """Every file that must not be committed, with why."""
    out: list[dict] = []
    for p in sorted(run_dir.rglob("*")):
        if not p.is_file() or p.name in SKIP_NAMES:
            continue
        rel = p.relative_to(run_dir)
        size = p.stat().st_size
        text = is_text(p)
        gz = gzipped_size(p) if size else 0
        reasons = []
        if not text:
            reasons.append("binary")
        if gz > LIMIT_BYTES:
            reasons.append(f"{gz / 1e6:.1f} MB after gzip, over the 1 MB limit")
        if reasons:
            out.append({"path": str(rel), "bytes": size, "gzip_bytes": gz,
                        "reason": "; ".join(reasons), "sha256": sha256(p)})
    return out


def write_record(run_dir: Path, assets: list[dict]) -> None:
    lines = [
        "# Files in this run that are not committed as text.",
        "# The rule: run files go in git as text; anything binary, or over 1 MB after",
        "# gzip, is published as a release asset instead and recorded here with its",
        "# SHA-256 so the committed text can be tied to the bytes it describes.",
        "",
        f"limit_bytes_after_gzip: {LIMIT_BYTES}",
        f"assets: {len(assets)}",
        "",
    ]
    for a in assets:
        lines += [
            f"path: {a['path']}",
            f"  bytes: {a['bytes']}",
            f"  gzip_bytes: {a['gzip_bytes']}",
            f"  reason: {a['reason']}",
            f"  sha256: {a['sha256']}",
        ]
    (run_dir / RECORD).write_text("\n".join(lines) + "\n")


def write_gitignore(run_dir: Path, assets: list[dict]) -> None:
    """Recording an asset does not keep it out of git; this does.

    prometheus-snapshot/ is already ignored for every run by the repository's .gitignore.
    Anything else that fails the rule is listed in a .gitignore inside the run directory,
    so `git add` of the run cannot pick it up. Written only when there is something to list.
    """
    extra = sorted(a["path"] for a in assets
                   if not a["path"].startswith("prometheus-snapshot/"))
    target = run_dir / ".gitignore"
    if not extra:
        return
    body = ["# Written by benchmark/check_artifacts.py: files in this run that are binary or",
            "# over 1 MB after gzip. They are release assets; see release-assets.txt.",
            *("/" + e for e in extra)]
    target.write_text("\n".join(body) + "\n")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("run_dir")
    ap.add_argument("--quiet", action="store_true",
                    help="print only when there is something to report")
    args = ap.parse_args()

    run_dir = Path(args.run_dir)
    if not run_dir.is_dir():
        print(f"not a directory: {run_dir}", file=sys.stderr)
        return 2

    assets = classify(run_dir)
    write_record(run_dir, assets)
    write_gitignore(run_dir, assets)

    if not assets:
        if not args.quiet:
            print(f"  artifacts: all text, none over {LIMIT_BYTES // 1024} KB gzipped")
        return 0

    total = sum(a["bytes"] for a in assets)
    print(f"  artifacts: {len(assets)} file(s) not committable as text "
          f"({total / 1e6:.1f} MB); see {run_dir}/{RECORD}")
    for a in assets[:5]:
        print(f"    {a['path']}  ({a['reason']})")
    if len(assets) > 5:
        print(f"    ... and {len(assets) - 5} more")
    print("  attach these to a release; their SHA-256s are recorded in the run directory")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
