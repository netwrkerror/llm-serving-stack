#!/usr/bin/env python3
"""
Replay a Part 3 run's metrics into the local Prometheus + Grafana.

  python3 benchmark/replay_metrics.py benchmark/out/run-part3-smoke-<ts>

The Modal container has no Prometheus; the session scrapes vLLM's and the gateway's
/metrics into OpenMetrics streams (metrics/vllm.openmetrics, metrics/gateway.openmetrics)
with a timestamp on every sample and `# EOF` at the end. This turns each stream into TSDB
blocks with promtool, using the compose stack's own prom/prometheus image so no extra
install is needed, then prints the exact commands to serve them on :9091 and point the
dashboard's **Data source** variable at them -- the same flow the README already
describes under "Reading an earlier run".

promtool reference: https://prometheus.io/docs/prometheus/latest/storage/ (backfilling
from OpenMetrics). Blocks land in <run>/prometheus-blocks/.
"""
import argparse
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from runmeta import require_valid  # noqa: E402

IMAGE = "prom/prometheus:v2.55.0"


def materialize(stream: Path, work: Path) -> Path:
    """A plain-text copy of `stream` for promtool, decompressing .gz if needed."""
    import gzip
    if stream.suffix != ".gz":
        return stream
    work.mkdir(parents=True, exist_ok=True)
    out = work / stream.name[:-3]
    with gzip.open(stream, "rb") as src, out.open("wb") as dst:
        shutil.copyfileobj(src, dst)
    return out


def promtool_backfill(stream: Path, out_dir: Path) -> subprocess.CompletedProcess:
    out_dir.mkdir(parents=True, exist_ok=True)
    cmd = ["docker", "run", "--rm",
           "-v", f"{stream.parent.resolve()}:/in:ro",
           "-v", f"{out_dir.resolve()}:/out",
           "--entrypoint", "promtool", IMAGE,
           "tsdb", "create-blocks-from", "openmetrics", f"/in/{stream.name}", "/out"]
    return subprocess.run(cmd, capture_output=True, text=True, timeout=600)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("run_dir")
    ap.add_argument("--port", type=int, default=9091)
    ap.add_argument("--allow-invalid", action="store_true",
                    help="replay an INVALID run anyway, for debugging it")
    args = ap.parse_args()
    run = Path(args.run_dir)
    if not args.allow_invalid:
        require_valid(run)
    if shutil.which("docker") is None:
        print("docker not found; promtool is taken from the prom/prometheus image")
        return 2

    streams = sorted((run / "metrics").glob("*.openmetrics")) + \
        sorted((run / "metrics").glob("*.openmetrics.gz"))
    if not streams:
        print(f"no metrics/*.openmetrics[.gz] under {run}")
        return 1
    blocks = run / "prometheus-blocks"
    work = run / "prometheus-blocks" / "_plain"
    for s in streams:
        print(f"backfilling {s.name} ...")
        proc = promtool_backfill(materialize(s, work), blocks)
        print(proc.stdout.strip())
        if proc.returncode != 0:
            print(proc.stderr.strip())
            print(f"promtool failed on {s.name}")
            return proc.returncode
    shutil.rmtree(work, ignore_errors=True)
    made = sorted(p.name for p in blocks.iterdir() if p.is_dir())
    print(f"blocks: {len(made)} in {blocks}")
    print()
    print("Serve them (copy first; Prometheus writes a lock file):")
    print(f"  cp -R {blocks} /tmp/part3-blocks")
    print(f"  docker run --rm -d --name prom-part3 -p {args.port}:9090 \\")
    print(f"    -v /tmp/part3-blocks:/prometheus \\")
    print(f"    -v \"$PWD/observability/prometheus.yml:/etc/prometheus/prometheus.yml:ro\" \\")
    print(f"    {IMAGE} --config.file=/etc/prometheus/prometheus.yml "
          f"--storage.tsdb.path=/prometheus --storage.tsdb.retention.time=10y")
    print()
    print(f"Then in Grafana add a Prometheus data source at http://host.docker.internal:{args.port},")
    print("pick it in the dashboard's Data source variable, and set an absolute time range")
    print("covering the run (conditions.json has started_utc; facts.txt has elapsed_s).")
    print("`docker rm -f prom-part3` when done.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
