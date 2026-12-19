#!/usr/bin/env python3
"""
Re-grade a finished run's completions with the *current* checks, without re-running.

  python3 eval/replay.py benchmark/out/run-eval-1bad7ca-20261116-174250

The run's `results.json` holds every completion the models produced. This applies the
checks in `eval/prompts.jsonl` as they are now to those stored completions, and prints
three columns per cell: what the check said at the time, what it says now, and what the
author graded. Where the check changed, the third column is the arbiter.

Why this exists
---------------
Fixing an eval's checks after seeing the results is how an eval stops measuring anything,
so the v1 checks stay as committed at `1bad7ca` and v1's numbers stay as reported. But a
fix still has to be shown to be a fix. Replaying the new checks against the old
completions does that without spending a model run on it: if a corrected check now agrees
with the hand grade on the cells it was wrong about, and changes nothing else, it is a
correction. If it flips cells the author did not flag, it is a different test.

Nothing here is a new measurement. It is the old measurement, re-read.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from run import grade, load_prompts  # noqa: E402

ROOT = Path(__file__).resolve().parent
GRADES = ROOT / "grades.jsonl"


def author_grades(run_dir: Path) -> dict[tuple[str, str], bool]:
    """(prompt_id, tier) -> author's `content` grade, for this run only."""
    out = {}
    if not GRADES.is_file():
        return out
    for line in GRADES.read_text().splitlines():
        if not line.strip():
            continue
        g = json.loads(line)
        if g.get("grader") != "author" or g.get("dimension") != "content":
            continue
        if Path(g.get("run_dir", "")).name != run_dir.name:
            continue
        out[(g["prompt_id"], g["tier"])] = bool(g["passed"])
    return out


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    run_dir = Path(sys.argv[1])
    results = json.loads((run_dir / "results.json").read_text())["results"]
    checks = {r["id"]: r["check"] for r in load_prompts(ROOT / "prompts.jsonl")}
    author = author_grades(run_dir)

    lines = [f"replay of {run_dir.name} against eval/prompts.jsonl as currently committed",
             "", f"  {'prompt':<10}{'tier':<10}{'then':>6}{'now':>6}{'author':>8}   note",
             "  " + "-" * 60]
    changed = agree = disagree = 0
    for r in results:
        pid, tier = r["prompt_id"], r["tier"]
        check = checks.get(pid)
        if check is None or check["type"] == "rubric":
            continue
        then = r.get("passed")
        now = grade(check, r.get("completion", ""))
        if then == now:
            continue
        changed += 1
        auth = author.get((pid, tier))
        if auth is None:
            note = "no author grade"
        elif auth == now:
            agree += 1
            note = "now agrees with the author"
        else:
            disagree += 1
            note = "DISAGREES with the author"
        fmt = lambda v: "-" if v is None else ("pass" if v else "FAIL")
        lines.append(f"  {pid:<10}{tier:<10}{fmt(then):>6}{fmt(now):>6}{fmt(auth):>8}   {note}")

    lines += ["",
              f"  cells whose mechanical result changed: {changed}",
              f"  of those, now agreeing with the author's grade: {agree}",
              f"  now disagreeing: {disagree}",
              "",
              "  A disagreement is not automatically a bug in the new check. It can also",
              "  be a check that is now stricter than the hand grade on purpose; RESULTS",
              "  says which, per cell. This script only reports.",
              "",
              "  v1's reported numbers are unchanged by this. The run directory is not",
              "  modified; this output is written beside it as replay.txt."]
    report = "\n".join(lines)
    print(report)
    (run_dir / "replay.txt").write_text(report + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
