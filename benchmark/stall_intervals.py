#!/usr/bin/env python3
"""
How long the stalled backend held each connection, per arm.

  python3 benchmark/stall_intervals.py <run-dir>

The stall server times every stalled POST from accept to close. This collects those
intervals per arm and reports the distribution, which is the evidence that a budget
closed a connection *when it said it would* rather than at some later point.

Counting closes alone cannot show that. A socket the gateway held until
`request_timeout`, and a socket closed because the server was shut down at the end of
the run, both produce exactly one close. The no-budget arm is the control: the same
sockets, the same code path, held for ~request_timeout instead of ~budget. If both arms
reported the same interval the measurement would be meaningless, and that is visible
here rather than inferred.

Only stalled POSTs appear. Health checks and model listings are GETs and are never
timed.
"""
import re
import statistics
import sys
from pathlib import Path

CLOSED = re.compile(r"closed #(\d+) outcome=(\w+) held_ms=([0-9.]+) held=(\w+)")

# Arm name -> what that arm is expected to show, for the reader of the report. The
# script does not enforce these; validity.sh does. They are here so the numbers are
# legible without opening the runner.
EXPECTED = {
    "nobudget": "~request_timeout — the control that the timer measures something real",
    "probe": "~4 s — the pre-run check that the stall server really stalls",
}


def fmt(v):
    return "-" if v is None else f"{v:.0f}"


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    run = Path(sys.argv[1])

    logs = sorted(run.glob("stall-*.log"))
    if not logs:
        print(f"no stall-*.log in {run}")
        return 1

    lines = ["Stalled-connection hold times, by arm",
             "held_ms is accept -> close, per stalled POST; GETs are never timed", ""]
    lines.append(f"  {'arm':<12}{'n':>5}{'held_ms p50':>13}{'min':>9}{'max':>9}"
                 f"{'under':>8}{'over':>7}{'OPEN':>6}   note")
    lines.append("  " + "-" * 86)

    for log in logs:
        arm = log.stem.replace("stall-", "")
        held, under, over, still_open = [], 0, 0, 0
        for line in log.read_text(errors="replace").splitlines():
            m = CLOSED.search(line)
            if not m:
                continue
            held.append(float(m.group(3)))
            # "n/a" is a connection the gateway never closed, caught by the server's
            # own shutdown. It has no interval to judge and must not be counted as a
            # late close, or a leak would be reported as a timing problem.
            bucket = m.group(4)
            if bucket == "under":
                under += 1
            elif bucket == "over":
                over += 1
            else:
                still_open += 1
        if not held:
            lines.append(f"  {arm:<12}{0:>5}{'-':>13}{'-':>9}{'-':>9}{0:>8}{0:>7}"
                         f"{0:>6}   no timed connections")
            continue
        note = EXPECTED.get(arm, "~budget — the arm under test")
        lines.append(
            f"  {arm:<12}{len(held):>5}{fmt(statistics.median(held)):>13}"
            f"{fmt(min(held)):>9}{fmt(max(held)):>9}{under:>8}{over:>7}"
            f"{still_open:>6}   {note}")

    lines.append("")
    lines.append("  OPEN is connections still held when the server was told to stop —")
    lines.append("  i.e. ones the gateway never closed at all. Any non-zero value there")
    lines.append("  invalidates the arm, and is a different failure from a late close.")
    lines.append("")
    lines.append("  under/over is against the server's --under-ms threshold. The arms")
    lines.append("  separating cleanly is the result; a budget arm drifting towards the")
    lines.append("  no-budget arm's interval would mean the budget stopped firing even")
    lines.append("  though every connection still closed.")

    report = "\n".join(lines)
    print(report)
    (run / "stall-intervals.txt").write_text(report + "\n")
    print()
    print(f"wrote {run / 'stall-intervals.txt'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
