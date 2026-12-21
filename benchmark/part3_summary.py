#!/usr/bin/env python3
"""
Per-cell summary of a Part 3 run, derived only from files in the run directory.

  python3 benchmark/part3_summary.py benchmark/out/run-part3-baseline-<ts>

Writes benchmark/analysis/<run id>/summary.txt and waves.txt -- outside the run directory,
which must keep matching its manifest exactly. Everything here is a reduction of something
the session recorded: cells/<label>/report.txt and samples.json (client side),
cells/<label>/vllm-delta.txt and metrics/raw/*.prom (the engine's counters and histogram
sums), gauges.csv, gpu.csv, cpu.csv, gateway.log, calibration/bench-serve.json. A cell's
time window is its first request's start to its last request's end, from samples.json.
"""
import csv
import json
import re
import statistics as st
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from runmeta import require_valid  # noqa: E402


def kv(path):
    out = {}
    if path.is_file():
        for line in path.read_text().splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                out[k] = v
    return out


def pct(vals, q):
    s = sorted(vals)
    return s[max(0, min(len(s) - 1, round(q / 100 * (len(s) - 1))))] if s else None


def hist(text, name):
    tot = {}
    for part in ("sum", "count"):
        m = re.search(rf"^{re.escape(name)}_{part}\{{[^}}]*\}}\s+([0-9.eE+-]+)", text, re.M)
        tot[part] = float(m.group(1)) if m else 0.0
    return tot


def main():
    run = Path(sys.argv[1])
    require_valid(run)
    cond = json.loads((run / "conditions.json").read_text())
    r = cond["rates"]
    usd_per_h = 3600 * (r["gpu_l40s_per_s"] + cond["cpu_cores"] * r["cpu_per_core_s"]
                        + cond["memory_mib"] / 1024 * r["mem_per_gib_s"])
    gauges = [(float(x["ts"]), x) for x in csv.DictReader((run / "gauges.csv").open()) if x["ts"]]
    cpu = [(float(x["ts"]), x) for x in csv.DictReader((run / "cpu.csv").open())]
    gpu = []
    for row in csv.reader((run / "gpu.csv").open()):
        try:
            t = datetime.strptime(row[0].strip(), "%Y/%m/%d %H:%M:%S.%f").replace(tzinfo=timezone.utc)
            gpu.append((t.timestamp(), float(row[1]), float(row[3])))
        except Exception:
            pass
    gw = []
    for line in (run / "gateway.log").read_text(errors="replace").splitlines():
        if '"request_completed"' in line:
            try:
                j = json.loads(line)
                if j.get("first_byte_ms") is not None:
                    gw.append((j["at_ms"] / 1000, j["first_byte_ms"]))
            except Exception:
                pass

    L = [f"summary of {run.name}", f"reserved cost: ${usd_per_h:.4f}/h (rates read {r['read_on']})", ""]
    hdr = (f"{'cell':<20}{'ttft50':>7}{'ttft90':>7}{'ttftmx':>7}{'e2e50':>7}{'tps/rq':>7}{'aggtps':>8}"
           f"{'hitmax':>8}{'vllmtok':>8}{'usage':>7}{'chunks':>7}{'fb50':>6}{'run':>5}{'wait':>5}{'kv%':>6}"
           f"{'qms':>6}{'vttft':>6}{'gpu%':>5}{'gpuGiB':>7}{'cpuV':>6}{'cpuG':>6}{'cpuL':>6}{'pfx':>5}{'$/M':>7}")
    L += [hdr, "-" * len(hdr)]
    rows = {}
    for cell in cond["cells"]:
        lab = cell["label"]; cd = run / "cells" / lab
        rep, dl = kv(cd / "report.txt"), kv(cd / "vllm-delta.txt")
        s = json.loads((cd / "samples.json").read_text())["samples"]
        t0, t1 = min(x["started_wall"] for x in s), max(x["ended_wall"] for x in s)
        g = [x for t, x in gauges if t0 <= t <= t1]
        running = [float(x["num_requests_running"] or 0) for x in g]
        waiting = [float(x["num_requests_waiting"] or 0) for x in g]
        kvp = [float(x["kv_cache_usage_perc"] or 0) for x in g]
        gp = [(m, u) for t, m, u in gpu if t0 <= t <= t1]
        def cpu_of(p):
            v = [float(x["cpu_percent"]) for t, x in cpu if t0 <= t <= t1 and x["process"] == p]
            return (st.mean(v), max(v)) if v else (0, 0)
        fb = [v for t, v in gw if t0 <= t <= t1 + 1]
        raw = run / "metrics" / "raw"
        b, a = (raw / f"vllm-{lab}-before.prom").read_text(), (raw / f"vllm-{lab}-after.prom").read_text()
        def hmean(name):
            hb, ha = hist(b, name), hist(a, name)
            n = ha["count"] - hb["count"]
            return 1000 * (ha["sum"] - hb["sum"]) / n if n else 0
        agg = float(rep["output_tps_aggregate"])
        q = float(dl.get("prefix_cache_queries_total", 0) or 0)
        d = dict(ttft50=1000 * float(rep["ttft_p50_s"]), ttft90=1000 * float(rep["ttft_p90_s"]),
                 ttftmx=1000 * float(rep["ttft_max_s"]), e2e50=float(rep["e2e_p50_s"]),
                 tpsrq=float(rep["output_tps_per_request_p50"]), agg=agg,
                 hit=f"{rep['hit_max_tokens']}/{rep['requests']}",
                 vtok=int(float(dl["generation_tokens_total"])), usage=int(rep["usage_tokens_total"]),
                 chunks=int(rep["chunk_tokens_total"]),
                 fb50=st.median(fb) if fb and cell["path"] == "gateway" else None,
                 run=st.median(running) if running else 0, wait=max(waiting) if waiting else 0,
                 kv=100 * max(kvp) if kvp else 0, qms=hmean("vllm:request_queue_time_seconds"),
                 vttft=hmean("vllm:time_to_first_token_seconds"),
                 gpu=st.median(u for _, u in gp) if gp else 0, mem=max(m for m, _ in gp) / 1024 if gp else 0,
                 cpuV=cpu_of("vllm"), cpuG=cpu_of("gateway"), cpuL=cpu_of("loader"),
                 pfx=100 * float(dl.get("prefix_cache_hits_total", 0) or 0) / q if q else 0,
                 usdM=usd_per_h / (agg * 3600 / 1e6), preempt=dl.get("num_preemptions_total"),
                 abort=dl.get("request_success_total_finished_reason_abort"), wall=float(rep["wall_s"]))
        rows[lab] = d
        fbs = "-" if d["fb50"] is None else f"{d['fb50']:.0f}"
        L.append(f"{lab:<20}{d['ttft50']:>7.0f}{d['ttft90']:>7.0f}{d['ttftmx']:>7.0f}{d['e2e50']:>7.2f}"
                 f"{d['tpsrq']:>7.1f}{d['agg']:>8.1f}{d['hit']:>8}{d['vtok']:>8}{d['usage']:>7}{d['chunks']:>7}"
                 f"{fbs:>6}{d['run']:>5.0f}{d['wait']:>5.0f}{d['kv']:>6.2f}{d['qms']:>6.2f}{d['vttft']:>6.0f}"
                 f"{d['gpu']:>5.0f}{d['mem']:>7.1f}{d['cpuV'][0]:>6.0f}{d['cpuG'][0]:>6.0f}{d['cpuL'][0]:>6.0f}"
                 f"{d['pfx']:>5.1f}{d['usdM']:>7.2f}")
    L += ["", "columns: ttft/e2e client side (ms, s); tps/rq = per-request output tokens/s p50; aggtps = cell",
          "output tokens / wall; vllmtok = vLLM generation_tokens delta; usage/chunks = loader cross-checks;",
          "fb50 = gateway first_byte_ms p50; run = median num_requests_running; wait = peak",
          "num_requests_waiting; kv% = peak kv_cache_usage_perc x100; qms / vttft = vLLM mean queue time and",
          "mean TTFT over the cell (histogram sum/count deltas, ms); gpu% median; gpuGiB max memory.used;",
          "cpuV/G/L = mean CPU% of the vLLM tree, gateway, loader (100 = one core); pfx = prefix-cache hit",
          "rate %; $/M = reserved $/h / (aggtps x 3600 / 1e6).", "",
          "gateway overhead = gateway - direct, per concurrency, per repeat"]
    for c in (1, 8, 32):
        for rep_ in (1, 2):
            dd, gg = rows[f"rep{rep_}-direct-c{c}"], rows[f"rep{rep_}-gateway-c{c}"]
            L.append(f"  c={c:<2} rep{rep_}: TTFT p50 {gg['ttft50'] - dd['ttft50']:+6.1f} ms   "
                     f"aggregate tokens/s {100 * (gg['agg'] - dd['agg']) / dd['agg']:+5.2f}%   "
                     f"gateway CPU mean {gg['cpuG'][0]:.0f}% max {gg['cpuG'][1]:.0f}%   "
                     f"loader CPU mean {gg['cpuL'][0]:.0f}%")
        d2 = [rows[f"rep{i}-direct-c{c}"]["agg"] for i in (1, 2)]
        L.append(f"  c={c:<2} direct repeat-to-repeat spread in aggregate tokens/s: "
                 f"{100 * abs(d2[0] - d2[1]) / st.mean(d2):.2f}%")
    L.append(f"  preemptions, any cell: {sorted({r_['preempt'] for r_ in rows.values()})}   "
             f"aborts: {sorted({r_['abort'] for r_ in rows.values()})}")
    cal = run / "calibration" / "bench-serve.json"
    if cal.is_file():
        c = json.loads(cal.read_text())
        ours = [rows[f"rep{i}-direct-c8"] for i in (1, 2)]
        o_t, o_a = st.mean(x["ttft50"] for x in ours), st.mean(x["agg"] for x in ours)
        L += ["", "calibration: vllm bench serve, direct, c=8",
              f"  theirs: median TTFT {c['median_ttft_ms']:.1f} ms, output throughput {c['output_throughput']:.1f} tok/s, "
              f"median ITL {c['median_itl_ms']:.2f} ms, completed {c['completed']}/{c['num_prompts']}, "
              f"output tokens {c['total_output_tokens']}, input tokens {c['total_input_tokens']}, "
              f"max_concurrent_requests reported {c.get('max_concurrent_requests')}",
              f"  ours (mean of 2 direct c=8 cells): TTFT p50 {o_t:.1f} ms, aggregate {o_a:.1f} tok/s",
              f"  difference (ours - theirs): TTFT {100 * (o_t - c['median_ttft_ms']) / c['median_ttft_ms']:+.1f}%, "
              f"throughput {100 * (o_a - c['output_throughput']) / c['output_throughput']:+.1f}%"]
    out = "\n".join(L)
    print(out)
    dest = Path(__file__).resolve().parent / "analysis" / run.name
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "summary.txt").write_text(out + "\n")
    w = waves(run, cond)
    print(w)
    (dest / "waves.txt").write_text(w + "\n")


def waves(run, cond):
    """Arrival structure and TTFT distribution per cell.

    The loader is closed-loop and every request generates the same number of tokens, so
    requests finish together and the next ones start together. A wave is a group of starts
    with no gap over 1 s inside it. TTFT is binned at 25 ms; a percentile over a
    multi-modal set moves when the populations of the modes shift, not when latency does.
    """
    L = [f"arrival waves and TTFT distribution, {run.name}",
         "wave = starts with no gap > 1 s; spread = last start - first start in the wave (ms)", ""]
    for cell in cond["cells"]:
        lab = cell["label"]
        s = sorted(json.loads((run / "cells" / lab / "samples.json").read_text())["samples"],
                   key=lambda x: x["started_at"])
        ws = [[s[0]]]
        for x in s[1:]:
            (ws.append([x]) if x["started_at"] - ws[-1][-1]["started_at"] > 1.0 else ws[-1].append(x))
        t = sorted(1000 * x["ttft"] for x in s)
        bins = {}
        for v in t:
            bins[int(v // 25) * 25] = bins.get(int(v // 25) * 25, 0) + 1
        L.append(f"{lab}: n={len(s)}  waves={len(ws)}  sizes={sorted(set(len(w) for w in ws))}  "
                 f"start spread per wave (ms)={[round(1000 * (w[-1]['started_at'] - w[0]['started_at'])) for w in ws]}")
        L.append(f"  wave starts (s): {[round(w[0]['started_at'], 2) for w in ws]}")
        L.append(f"  TTFT per wave, median (ms): {[round(st.median(1000 * x['ttft'] for x in w)) for w in ws]}")
        L.append("  TTFT histogram, 25 ms bins (bin start: count): " +
                 "  ".join(f"{k}:{n}" for k, n in sorted(bins.items())))
        mid = len(t) // 2
        L.append(f"  below 125 ms: {sum(v < 125 for v in t)}   125-199 ms: {sum(125 <= v < 200 for v in t)}   "
                 f"200 ms and over: {sum(v >= 200 for v in t)}   middle two values: {t[mid - 1]:.0f}, {t[mid]:.0f}")
        L.append("")
    return "\n".join(L)


if __name__ == "__main__":
    main()
