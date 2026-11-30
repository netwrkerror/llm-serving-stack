#!/usr/bin/env python3
"""
What a first-byte budget would have cost, measured from a run that had none.

  python3 benchmark/budget_analysis.py <run-dir>

Reads the control arm's gateway log — a run with no budget configured — and asks, for
each candidate budget, how many requests it would have abandoned and how many of those
went on to succeed. Then compares that prediction against the arm that actually had the
budget set.

Why the counterfactual comes from the control arm
-------------------------------------------------
The question "how many requests fell back that would have succeeded" cannot be answered
from the budget arm alone: once a request has been abandoned, whether it would have
finished is unobservable. The control arm answers it directly. Every request there ran
unbounded, so its post-slot first-byte wait is known *and* so is its outcome. A
candidate budget B abandons exactly the control requests whose wait exceeded B, and the
outcome column says what each of those would have lost.

This needs `first_byte_ms`, which is measured from the instant the budget starts — after
the queue slot is granted. The obvious alternative, `ttft`, includes the queue wait that
the budget deliberately excludes, and would inflate every count below.

The run directory is checked for validity first: numbers from a run that failed its own
expectations are not reported. The runner itself passes --during-run, because it calls
this before writing the validity marker — at that moment the run is "incomplete" by
construction, and the gate would always refuse.
"""
import argparse
import json
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from runmeta import require_valid  # noqa: E402

CANDIDATES = (0.5, 0.75, 1.0, 1.5, 2.0, 2.5, 3.0, 4.0)


def read_log(path: Path) -> list[dict]:
    """request_completed lines from a gateway JSON log."""
    out = []
    if not path.is_file():
        return out
    for line in path.read_text(errors="replace").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if rec.get("event") == "request_completed" or "first_byte_ms" in rec:
            out.append(rec)
    return out


def pct(values, q):
    if not values:
        return None
    s = sorted(values)
    k = max(0, min(len(s) - 1, round(q / 100 * (len(s) - 1))))
    return s[k]


def fmt(v, unit="ms"):
    return "-" if v is None else f"{v:.0f}{unit}"


def describe(label: str, waits: list[float]) -> list[str]:
    if not waits:
        return [f"{label}: no first_byte_ms recorded — "
                f"is this a run from before the field was logged?"]
    return [
        f"{label}: n={len(waits)}",
        f"  p50 {fmt(statistics.median(waits))}   "
        f"p90 {fmt(pct(waits, 90))}   p99 {fmt(pct(waits, 99))}   "
        f"max {fmt(max(waits))}   min {fmt(min(waits))}",
    ]


def counterfactual(waits: list[float], n_total: int, n_ok: int) -> list[str]:
    """For each candidate budget: who it abandons, out of requests that all succeeded."""
    lines = [
        "",
        "If a budget had been set, from the unbounded arm's own first-byte waits:",
        "",
        f"  {'budget':>8}  {'abandoned':>10}  {'% of run':>9}  {'that would have succeeded':>26}",
        f"  {'-'*8}  {'-'*10}  {'-'*9}  {'-'*26}",
    ]
    success_rate = (n_ok / n_total) if n_total else 0.0
    for b in CANDIDATES:
        over = [w for w in waits if w > b * 1000]
        share = 100 * len(over) / len(waits) if waits else 0
        # Every request in this arm ran unbounded, so the ones a budget would have
        # abandoned are exactly these -- and the arm's success rate says what became of
        # them. At a 100% success rate, every abandoned request is one that would have
        # been served.
        lines.append(f"  {b:>7.2f}s  {len(over):>10}  {share:>8.1f}%  "
                     f"{len(over) * success_rate:>26.1f}")
    lines.append("")
    lines.append(f"  arm success rate: {n_ok}/{n_total} = {100 * success_rate:.1f}%")
    lines.append("")
    lines.append("  This is an UPPER BOUND, not a prediction. The counterfactual is")
    lines.append("  computed from a system carrying all of its load on one backend. A")
    lines.append("  budget that actually fires moves work off that backend, which")
    lines.append("  shortens the queue for everything behind it, so the observed")
    lines.append("  fallback rate below is expected to come in *under* this table. The")
    lines.append("  budget changes the load it is reacting to; it is not a filter")
    lines.append("  applied to a fixed distribution.")
    return lines


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("run_dir")
    ap.add_argument("--control-log", default="control-gateway.log")
    ap.add_argument("--budget-log", default="budget-gateway.log")
    ap.add_argument("--control-samples", default="control/samples.json")
    ap.add_argument("--budget-samples", default="budget/samples.json")
    ap.add_argument("--during-run", action="store_true",
                    help="invoked by the runner, before validate_run has written a "
                         "marker. Skips the validity gate, which would otherwise "
                         "always refuse: the run is 'incomplete' until it ends.")
    args = ap.parse_args()

    run = Path(args.run_dir)
    if args.during_run:
        print(f"[in-run] {run.name} — validity is checked after this step, not here")
    else:
        require_valid(run)

    lines: list[str] = []
    control = read_log(run / args.control_log)
    control_waits = [r["first_byte_ms"] for r in control
                     if isinstance(r.get("first_byte_ms"), (int, float))]

    lines.append("=== unbounded arm: what the backend actually did ===")
    lines += describe("post-slot first-byte wait", control_waits)

    n_total = n_ok = 0
    csamples_data: list[dict] = []
    csamples = run / args.control_samples
    if csamples.is_file():
        data = json.loads(csamples.read_text())
        samples = data.get("samples", [])
        n_total = len(samples)
        n_ok = sum(1 for s in samples if s.get("status") == 200 and not s.get("error"))
        csamples_data = samples
        ttfts = [s["ttft"] * 1000 for s in samples if s.get("ttft")]
        lines.append("")
        lines += describe("client-observed TTFT (includes queue wait)", ttfts)
        lines.append("  NOTE the two distributions above are different quantities. The "
                     "budget bounds the first,")
        lines.append("  not the second; the gap between them is queue wait. With the")
        lines.append("  gateway's slot count >= the client's concurrency there is no")
        lines.append("  queue wait to speak of and the two nearly coincide -- which is")
        lines.append("  a property of this configuration, not a general one. Raise")
        lines.append("  concurrency above the slot count and they diverge.")

    lines += counterfactual(control_waits, n_total, n_ok)

    budget = read_log(run / args.budget_log)
    bsamples = run / args.budget_samples
    if bsamples.is_file():
        data = json.loads(bsamples.read_text())
        samples = data.get("samples", [])
        fell = [s for s in samples if s.get("backend") and s["backend"] != "ollama"]
        ok = [s for s in samples if s.get("status") == 200 and not s.get("error")]
        lines.append("")
        lines.append("=== the arm that actually had a budget set ===")
        lines.append(f"  requests          {len(samples)}")
        lines.append(f"  succeeded         {len(ok)}")
        lines.append(f"  fell back         {len(fell)}")
        if samples:
            lines.append(f"  observed fallback rate  "
                         f"{100 * len(fell) / len(samples):.1f}%")
            lines.append("")
            lines.append("  Compare against the counterfactual row for this budget. The")
            lines.append("  observed rate being lower is the feedback effect described")
            lines.append("  above, not a measurement error -- and it is the reason the")
            lines.append("  cost of a badly chosen budget cannot be read off the")
            lines.append("  unbounded arm alone.")
        bwaits = [r["first_byte_ms"] for r in budget
                  if isinstance(r.get("first_byte_ms"), (int, float))]
        if bwaits:
            lines.append("")
            lines += describe("  first-byte wait of requests that were served", bwaits)

        # The comparison that is valid, and the one that is not.
        #
        # Comparing fell-back against normal *within* the budget arm is confounded by
        # selection: a request falls back precisely because it met a busy primary, so
        # the fallen-back group is the slow group by construction. That comparison
        # makes fallback look expensive whatever the truth is.
        #
        # The arms are the comparison. Same load, same hardware, one knob.
        cttfts = []
        if csamples_data:
            cttfts = [s["ttft"] * 1000 for s in csamples_data if s.get("ttft")]
        bttfts = [s["ttft"] * 1000 for s in samples if s.get("ttft")]
        if cttfts and bttfts:
            lines.append("")
            lines.append("=== arm against arm: the only unconfounded comparison ===")
            lines.append(f"  {'':<22}{'control':>12}{'budget':>12}")
            lines.append(f"  {'p50 client TTFT':<22}"
                         f"{statistics.median(cttfts):>11.0f}ms"
                         f"{statistics.median(bttfts):>11.0f}ms")
            lines.append(f"  {'p90 client TTFT':<22}"
                         f"{pct(cttfts, 90):>11.0f}ms{pct(bttfts, 90):>11.0f}ms")
            lines.append("")
            lines.append("  Within the budget arm, comparing fallen-back requests")
            lines.append("  against normally-served ones is CONFOUNDED: a request falls")
            lines.append("  back because it met a busy primary, so that group is the")
            lines.append("  slow group by selection. Do not read it as the cost of")
            lines.append("  falling back.")

    report = "\n".join(lines)
    print(report)
    (run / "budget-analysis.txt").write_text(report + "\n")
    print()
    print(f"wrote {run / 'budget-analysis.txt'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
