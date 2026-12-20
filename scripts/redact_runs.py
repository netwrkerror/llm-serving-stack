#!/usr/bin/env python3
"""
Remove every trace of the local directory structure from run directories before they
are committed.

  python3 scripts/redact_runs.py --check  benchmark/out/run-*      # report hits, change nothing
  python3 scripts/redact_runs.py --apply  benchmark/out/run-*      # rewrite text files in place

Why
---
Run directories were kept out of git for all of Parts 1 and 2. Their transcripts print
the run directory's absolute path, Ollama's log prints the model store's path, and lsof
output names the process owner. Committing them as they are would publish the home
directory layout of the machine they ran on. The rule: no part of the local directory
structure appears in anything committed -- not the username, not the folders above the
repo, not folder names inside the home directory.

What is replaced, in this order (longest match first, so a path is caught whole):

    <repo absolute path>                  -> <repo>
    <Ollama model store>                  -> <ollama-models>     (subpath kept: blob hashes
                                                                  are not local structure)
    any other absolute path under $HOME   -> <local-path>        (whole, no subpath kept)
    ~/... and $HOME/...                   -> <local-path>
    the username on its own               -> <user>
    the machine's host names              -> <host>
    a parent-folder name as a path segment -> /<local-path>/     (should never survive the
                                                                  first rule; reported if
                                                                  it does)

Every value is derived at run time from this machine -- $HOME, the login name, the git
top-level directory, `scutil` / `hostname` -- so this file contains none of them and can
itself be committed.

With --record, each touched directory gets a REDACTIONS.txt: which placeholders were used
and how many replacements were made per file. It never contains an original value, and it
is not committed (.gitignore); the counts that matter are written up in NOTES.

Only text files are touched. Prometheus snapshots are binary and stay out of git.
"""
from __future__ import annotations

import argparse
import getpass
import os
import re
import subprocess
import sys
from collections import Counter, defaultdict
from pathlib import Path

PLACEHOLDERS = ("<repo>", "<ollama-models>", "<local-path>", "<user>", "<host>")


def _run(cmd: list[str]) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=10).stdout.strip()
    except Exception:
        return ""


def local_values(repo_root: Path | None = None) -> dict:
    """Everything about this machine that must not appear in a committed file."""
    home = Path(os.environ.get("HOME") or Path.home()).resolve()
    user = getpass.getuser()
    repo = (repo_root or Path(_run(["git", "rev-parse", "--show-toplevel"]) or ".")).resolve()
    ollama = Path(os.environ.get("OLLAMA_MODELS") or (home / ".ollama" / "models"))
    hosts = {h for h in (
        _run(["hostname", "-s"]), _run(["hostname"]),
        _run(["scutil", "--get", "LocalHostName"]), _run(["scutil", "--get", "ComputerName"]),
        _run(["scutil", "--get", "HostName"]),
    ) if h and h.lower() not in ("localhost",)}
    # Folder names between $HOME and the repo -- the "folders above the repo" -- which
    # must not appear as path segments either.
    try:
        parents = [p for p in repo.relative_to(home).parts[:-1]]
    except ValueError:
        parents = [p for p in repo.parts[1:-1] if p not in ("Users", "home", user)]
    return {"home": home, "user": user, "repo": repo, "ollama": ollama,
            "hosts": sorted(hosts, key=len, reverse=True), "parents": parents}


def build_rules(v: dict) -> list[tuple[str, re.Pattern, str]]:
    """(placeholder, pattern, replacement), applied in order."""
    path_tail = r"[^\s\"'`<>|;:,)\]]*"
    rules: list[tuple[str, re.Pattern, str]] = [
        ("<repo>", re.compile(re.escape(str(v["repo"]))), "<repo>"),
        ("<ollama-models>", re.compile(re.escape(str(v["ollama"]))), "<ollama-models>"),
        ("<local-path>", re.compile(re.escape(str(v["home"])) + path_tail), "<local-path>"),
        ("<local-path>", re.compile(r"(?<![\w/])~/" + path_tail), "<local-path>"),
        ("<local-path>", re.compile(r"\$HOME" + path_tail), "<local-path>"),
        ("<user>", re.compile(r"(?<![\w.-])" + re.escape(v["user"]) + r"(?![\w.-])"), "<user>"),
    ]
    for h in v["hosts"]:
        rules.append(("<host>", re.compile(r"(?<![\w.-])" + re.escape(h) + r"(\.local)?(?![\w-])"),
                      "<host>"))
    if v["parents"]:
        seg = "|".join(re.escape(p) for p in v["parents"])
        rules.append(("<local-path>", re.compile(rf"/(?:{seg})(?=/)"), "/<local-path>"))
    return rules


def is_text(path: Path, sniff: int = 4096) -> bool:
    try:
        with path.open("rb") as f:
            chunk = f.read(sniff)
    except OSError:
        return False
    return b"\x00" not in chunk


def redact_text(text: str, rules) -> tuple[str, Counter]:
    counts: Counter = Counter()
    for placeholder, rx, repl in rules:
        text, n = rx.subn(repl, text)
        if n:
            counts[placeholder] += n
    return text, counts


def scan_dir(d: Path, rules, apply: bool, skip_dirs=("prometheus-snapshot",)):
    """Returns {relative file: Counter} of replacements (made or that would be made)."""
    per_file: dict[str, Counter] = {}
    files = [d] if d.is_file() else sorted(p for p in d.rglob("*") if p.is_file())
    for p in files:
        if any(s in p.parts for s in skip_dirs) or p.name == "REDACTIONS.txt":
            continue
        if not is_text(p):
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="surrogateescape")
        except OSError:
            continue
        new, counts = redact_text(text, rules)
        if counts:
            rel = str(p.relative_to(d)) if d.is_dir() else p.name
            per_file[rel] = counts
            if apply and new != text:
                p.write_text(new, encoding="utf-8", errors="surrogateescape")
    return per_file


def write_redactions(d: Path, per_file: dict[str, Counter]) -> None:
    used = sorted({ph for c in per_file.values() for ph in c})
    lines = ["# Redactions applied before this run directory entered git.",
             "# Placeholders stand for parts of the local directory structure of the",
             "# machine the run was made on. Unredacted originals are kept locally, with",
             "# SHA-256s, and are never committed.",
             "",
             "placeholders: " + ", ".join(used),
             ""]
    for rel in sorted(per_file):
        parts = ", ".join(f"{ph}={n}" for ph, n in sorted(per_file[rel].items()))
        lines.append(f"{rel}: {parts}")
    (d / "REDACTIONS.txt").write_text("\n".join(lines) + "\n")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="report, change nothing")
    mode.add_argument("--apply", action="store_true", help="rewrite in place")
    ap.add_argument("paths", nargs="+", help="run directories or transcript files")
    ap.add_argument("--repo-root", default=None)
    ap.add_argument("--record", action="store_true",
                    help="also write REDACTIONS.txt (placeholder counts per file) into each "
                         "touched directory. Off by default: the counts belong in NOTES, "
                         "and the files are not committed.")
    args = ap.parse_args()

    v = local_values(Path(args.repo_root) if args.repo_root else None)
    rules = build_rules(v)
    totals: Counter = Counter()
    touched = 0
    transcripts: dict[str, Counter] = {}
    for raw in args.paths:
        d = Path(raw)
        if not d.exists():
            print(f"missing: {d}", file=sys.stderr)
            continue
        per_file = scan_dir(d, rules, apply=args.apply)
        if not per_file:
            continue
        touched += 1
        for c in per_file.values():
            totals.update(c)
        if d.is_dir():
            print(f"{d.name}: {len(per_file)} file(s), " +
                  ", ".join(f"{k}={n}" for k, n in sorted(Counter(sum(per_file.values(), Counter())).items())))
            if args.apply and args.record:
                write_redactions(d, per_file)
        else:
            transcripts[d.name] = per_file[d.name]
    if transcripts and args.apply and args.record:
        # Top-level transcript files share one REDACTIONS.txt in their directory.
        write_redactions(Path(args.paths[0]).resolve().parent, transcripts)
    for name, c in transcripts.items():
        print(f"{name}: " + ", ".join(f"{k}={n}" for k, n in sorted(c.items())))
    print()
    print(f"{'applied' if args.apply else 'would apply'}: " +
          ", ".join(f"{k}={n}" for k, n in sorted(totals.items())) +
          f"  across {touched} path(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
