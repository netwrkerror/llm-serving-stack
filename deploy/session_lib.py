"""
Everything a Part 3 session does inside the Modal container, with no Modal imports.

Kept separate from deploy/modal_vllm.py so it can be unit-tested on a laptop and read
without Modal in the way. The Modal app calls `run_session()` once per GPU session.

A session is: start vLLM -> wait for /health -> capture validity facts -> start the
gateway -> warm up -> run the plan's cells -> final scrapes -> validate -> return. The
caller commits the Volume. Nothing here spends money on its own; the function timeout the
caller sets is the ceiling.

Sources for the vLLM flags are in the comments beside them; every one was read from the
0.35.0 wheel (vllm/config/*.py, vllm/engine/arg_utils.py) at Checkpoint 1.
"""
from __future__ import annotations

import csv
import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

# ----------------------------------------------------------------------------------------
# Pins. Changing any of these changes what the run measures; they are recorded in every
# run's conditions.json and checked by the validity expectations.
# ----------------------------------------------------------------------------------------
VLLM_VERSION = "0.35.0"
MODEL_REPO = "meta-llama/Llama-3.1-8B-Instruct"
# https://huggingface.co/api/models/meta-llama/Llama-3.1-8B-Instruct -> "sha", 2026-12-19
MODEL_SHA = "0e9e39f249a16976918f6564b8830bc894c89659"
SERVED_NAME = "llama-3.1-8b-instruct"
MAX_MODEL_LEN = 32768
MAX_NUM_SEQS = 256               # resolved default for a 48 GB GPU, arg_utils.py:3005-3106
MAX_NUM_BATCHED_TOKENS = 2048    # same source, OPENAI_API_SERVER context
GPU_MEMORY_UTILIZATION = 1.0     # resolved default with the extensible KV cache, cache.py:493
ASYNC_SCHEDULING_DEPTH = 2       # scheduler.py:280
GATEWAY_SLOTS = 64               # above every baseline concurrency, so it never throttles
MAX_TOKENS = 256

VLLM_PORT = 8000
GATEWAY_PORT = 8080

# Container paths. Mount points are chosen by deploy/modal_vllm.py; these must match.
HF_CACHE = Path("/cache/hf/hub")
VLLM_CACHE = Path("/cache/vllm")
RUNS_ROOT = Path("/runs")
REPO = Path("/repo")
GATEWAY_VENV = Path("/opt/gateway")

# How close to the function timeout we stop starting new cells. The Volume commit and
# validate_run need to happen before Modal kills the container.
DEADLINE_MARGIN_S = 90


# ----------------------------------------------------------------------------------------
# Modal rates, read from https://modal.com/pricing on 2026-12-19. Passed into the
# container so each run records what it was billed at, not what the code assumed.
# ----------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Rates:
    read_on: str = "2026-12-19"
    source: str = "https://modal.com/pricing"
    gpu_l40s_per_s: float = 0.000553
    cpu_per_core_s: float = 0.0000131
    mem_per_gib_s: float = 0.00000222


def ceiling_usd(timeout_s: int, cpu_cores: float, mem_mib: int, rates: Rates,
                gpu: bool = True) -> float:
    """The most a function with this timeout and these reservations can cost.

    Modal bills CPU and memory on "whichever is higher: your request or actual usage"
    (https://modal.com/docs/guide/resources), so the reservation is the ceiling.
    """
    per_s = (rates.gpu_l40s_per_s if gpu else 0.0) \
        + cpu_cores * rates.cpu_per_core_s \
        + (mem_mib / 1024) * rates.mem_per_gib_s
    return round(per_s * timeout_s, 2)


# ----------------------------------------------------------------------------------------
# Plans
# ----------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Cell:
    path: str        # "direct" (vLLM :8000) or "gateway" (:8080)
    concurrency: int
    requests: int
    repeat: int
    label: str = field(init=False)

    def __post_init__(self):
        object.__setattr__(self, "label",
                           f"rep{self.repeat}-{self.path}-c{self.concurrency}")


@dataclass(frozen=True)
class Plan:
    name: str
    timeout_s: int
    cells: tuple[Cell, ...]
    warmup: dict[str, int]
    gauge_ms: int = 250
    scrape_s: int = 5
    # vllm bench serve, matched to our settings. None = no calibration cell.
    calibration: dict | None = None


def _baseline_cells() -> tuple[Cell, ...]:
    """direct, gateway, gateway, direct per concurrency, across the two repeats.

    Alternating within the pair of repeats means a slow drift over the session cannot
    masquerade as gateway overhead: each path is measured once early and once late.
    """
    sizes = ((1, 20), (8, 64), (32, 128))
    out: list[Cell] = []
    for c, n in sizes:
        out.append(Cell("direct", c, n, repeat=1))
        out.append(Cell("gateway", c, n, repeat=1))
        out.append(Cell("gateway", c, n, repeat=2))
        out.append(Cell("direct", c, n, repeat=2))
    return tuple(out)


# Plans whose results are compared against predictions written and committed beforehand.
PREDICTION_FILES = {"baseline": "benchmark/predictions/part3-baseline.md"}

PLANS: dict[str, Plan] = {
    # Purpose: every expectation passes and the pull-back works. Not a measurement.
    "smoke": Plan(
        name="smoke", timeout_s=600,
        cells=(Cell("direct", 1, 5, repeat=1), Cell("gateway", 1, 5, repeat=1)),
        warmup={"direct": 2, "gateway": 2},
        calibration={"num_prompts": 8, "max_concurrency": 4},
    ),
    "baseline": Plan(
        name="baseline", timeout_s=2700,
        cells=_baseline_cells(),
        warmup={"direct": 8, "gateway": 8},
        calibration={"num_prompts": 64, "max_concurrency": 8},
    ),
}


def vllm_argv() -> list[str]:
    """`vllm serve` with every flag explicit. Defaults are stated, not relied on."""
    return [
        "vllm", "serve", MODEL_REPO,
        "--revision", MODEL_SHA,                                   # config/model.py:260
        "--served-model-name", SERVED_NAME,                        # config/model.py:348
        "--dtype", "bfloat16",                                     # config/model.py:218
        "--max-model-len", str(MAX_MODEL_LEN),                     # config/model.py:271
        "--gpu-memory-utilization", str(GPU_MEMORY_UTILIZATION),   # config/cache.py:220
        "--max-num-seqs", str(MAX_NUM_SEQS),                       # arg_utils.py:603
        "--max-num-batched-tokens", str(MAX_NUM_BATCHED_TOKENS),   # arg_utils.py:596
        "--enable-prefix-caching",                                 # arg_utils.py:578, default True
        "--enable-chunked-prefill",                                # arg_utils.py:704, default True
        "--async-scheduling",                                      # arg_utils.py:843, default on
        "--async-scheduling-depth", str(ASYNC_SCHEDULING_DEPTH),   # arg_utils.py:844
        "--no-enforce-eager",                                      # config/model.py:298, default False
        # In 0.35.0 the registry maps LlamaForCausalLM to the Transformers backend
        # (models/registry.py:810); there is no native entry for --model-impl vllm to
        # select. Stated so the condition is explicit, and checked below.
        "--model-impl", "auto",                                    # config/model.py:425
        "--host", "127.0.0.1", "--port", str(VLLM_PORT),
    ]


def gateway_env() -> dict[str, str]:
    """One tier, the openai kind, pointed at vLLM on loopback. Everything else shipped
    defaults: auth off, rate limits off, tracing off, no first-byte budget."""
    tier = f"openai:{SERVED_NAME}"
    return {
        "GATEWAY_BACKEND": "openai",
        "GATEWAY_OPENAI_URL": f"http://127.0.0.1:{VLLM_PORT}/v1",
        "GATEWAY_BACKEND_URL": f"http://127.0.0.1:{VLLM_PORT}/v1",
        "GATEWAY_TIER_FAST": tier,
        "GATEWAY_TIER_BALANCED": tier,
        "GATEWAY_TIER_POWERFUL": tier,
        "GATEWAY_DEFAULT_MODEL": SERVED_NAME,
        "GATEWAY_MAX_CONCURRENT_REQUESTS": str(GATEWAY_SLOTS),
        "GATEWAY_REQUEST_TIMEOUT": "120",
        "GATEWAY_TRACING_ENABLED": "false",
    }


# ----------------------------------------------------------------------------------------
# Prometheus text format -> OpenMetrics, for `promtool tsdb create-blocks-from openmetrics`
# ----------------------------------------------------------------------------------------
# From the OpenMetrics spec (github.com/prometheus/OpenMetrics, specification/OpenMetrics.md):
#   - sample timestamps are Unix epoch *seconds*, a real number;
#   - "Expositions MUST end with EOF";
#   - a counter's MetricFamily name has no suffix in "# TYPE", its sample carries "_total".
# prometheus_client's text format writes "# TYPE x_total counter" and "x_total 1.0", and
# "untyped" where OpenMetrics says "unknown". Those are the three transformations here.

def text_to_openmetrics(text: str, ts: float, metadata: bool = True) -> str:
    out: list[str] = []
    for line in text.splitlines():
        if not line.strip() or line.startswith("# EOF"):
            continue
        if line.startswith("# TYPE "):
            if not metadata:
                continue
            _, _, name, typ = line.split(" ", 3)
            typ = typ.strip()
            if typ == "counter" and name.endswith("_total"):
                name = name[: -len("_total")]
            if typ == "untyped":
                typ = "unknown"
            out.append(f"# TYPE {name} {typ}")
        elif line.startswith("# HELP "):
            if not metadata:
                continue
            parts = line.split(" ", 3)
            name = parts[2]
            if name.endswith("_total"):
                name = name[: -len("_total")]
            rest = parts[3] if len(parts) > 3 else ""
            out.append(f"# HELP {name} {rest}".rstrip())
        elif line.startswith("#"):
            continue
        else:
            out.append(f"{line} {ts:.3f}")
    return "\n".join(out) + "\n"


class OpenMetricsStream:
    """Appends converted scrapes to one file; `finish()` writes the required `# EOF`.

    `metadata_every` repeats HELP/TYPE on every scrape. Whether promtool accepts that is
    verified against the real binary in tests/ and before the first session; the
    alternative (metadata once) is one flag away.
    """

    def __init__(self, path: Path, metadata_every: bool = True) -> None:
        self.path = path
        self.metadata_every = metadata_every
        self._first = True
        self._lock = threading.Lock()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("")

    def append(self, text: str, ts: float) -> None:
        meta = self.metadata_every or self._first
        chunk = text_to_openmetrics(text, ts, metadata=meta)
        with self._lock:
            with self.path.open("a") as f:
                f.write(chunk)
            self._first = False

    def finish(self) -> None:
        with self._lock:
            with self.path.open("a") as f:
                f.write("# EOF\n")


# ----------------------------------------------------------------------------------------
# Small HTTP helpers (stdlib only; httpx is present but urllib keeps this importable
# anywhere).
# ----------------------------------------------------------------------------------------
def gzip_file(path: Path) -> Path:
    """gzip `path` in place (path -> path.gz), removing the original. Lossless."""
    import gzip
    out = path.with_suffix(path.suffix + ".gz")
    with path.open("rb") as src, gzip.open(out, "wb", compresslevel=9) as dst:
        shutil.copyfileobj(src, dst)
    path.unlink()
    return out


def http_get(url: str, timeout: float = 5.0) -> tuple[int, str]:
    import urllib.error
    import urllib.request
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:  # noqa: S310 (loopback)
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace") if e.fp else ""
    except Exception:
        return 0, ""


def wait_http_ok(url: str, timeout_s: float, proc: subprocess.Popen | None = None,
                 interval: float = 2.0) -> float:
    """Poll until 200, returning seconds waited. Raises if `proc` dies first."""
    t0 = time.monotonic()
    while True:
        if proc is not None and proc.poll() is not None:
            raise RuntimeError(f"process exited with {proc.returncode} before {url} was ready")
        status, _ = http_get(url, timeout=3.0)
        if status == 200:
            return time.monotonic() - t0
        if time.monotonic() - t0 > timeout_s:
            raise TimeoutError(f"{url} not ready after {timeout_s:.0f}s")
        time.sleep(interval)


# ----------------------------------------------------------------------------------------
# Pollers. Each is a daemon thread writing one CSV. Zero footprint on the request path:
# they only read /metrics, nvidia-smi and /proc.
# ----------------------------------------------------------------------------------------
GAUGES = ("vllm:kv_cache_usage_perc", "vllm:num_requests_running", "vllm:num_requests_waiting")
_SAMPLE = re.compile(r'^(vllm:[a-z_]+)(\{[^}]*\})?\s+([0-9.eE+-]+|NaN|Inf)')


def parse_gauges(text: str) -> dict[str, float]:
    found: dict[str, float] = {}
    for line in text.splitlines():
        m = _SAMPLE.match(line)
        if m and m.group(1) in GAUGES:
            try:
                found[m.group(1)] = float(m.group(3))
            except ValueError:
                pass
    return found


class Poller(threading.Thread):
    def __init__(self, name: str, interval_s: float) -> None:
        super().__init__(name=name, daemon=True)
        self.interval_s = interval_s
        self._stop = threading.Event()

    def stop(self) -> None:
        self._stop.set()

    def tick(self) -> None:  # pragma: no cover - overridden
        raise NotImplementedError

    def run(self) -> None:
        while not self._stop.is_set():
            t = time.monotonic()
            try:
                self.tick()
            except Exception as exc:  # a poller must never take the run down
                print(f"  [{self.name}] tick failed: {exc!r}", flush=True)
            self._stop.wait(max(0.0, self.interval_s - (time.monotonic() - t)))


class GaugePoller(Poller):
    def __init__(self, url: str, out: Path, interval_ms: int) -> None:
        super().__init__("gauges", interval_ms / 1000)
        self.url = url
        self.f = out.open("w", newline="")
        self.w = csv.writer(self.f)
        self.w.writerow(["ts", *[g.split(":")[1] for g in GAUGES]])

    def tick(self) -> None:
        status, text = http_get(self.url, timeout=1.0)
        if status != 200:
            return
        g = parse_gauges(text)
        self.w.writerow([f"{time.time():.3f}", *[g.get(k, "") for k in GAUGES]])
        self.f.flush()


class ScrapePoller(Poller):
    """Full /metrics of several targets into OpenMetrics streams."""

    def __init__(self, targets: dict[str, str], out_dir: Path, interval_s: int) -> None:
        super().__init__("scrape", interval_s)
        self.targets = targets
        self.streams = {name: OpenMetricsStream(out_dir / f"{name}.openmetrics")
                        for name in targets}

    def scrape_once(self, tag: str | None = None, raw_dir: Path | None = None) -> None:
        ts = time.time()
        for name, url in self.targets.items():
            status, text = http_get(url, timeout=3.0)
            if status != 200:
                continue
            self.streams[name].append(text, ts)
            if tag and raw_dir is not None:
                raw_dir.mkdir(parents=True, exist_ok=True)
                (raw_dir / f"{name}-{tag}.prom").write_text(text)

    def tick(self) -> None:
        self.scrape_once()

    def finish(self) -> None:
        self.stop()
        for s in self.streams.values():
            s.finish()


class CpuPoller(Poller):
    """Per-process CPU% and RSS for the vLLM tree, the gateway, and the live loader."""

    def __init__(self, out: Path, vllm_pid: int, gateway_pid: int) -> None:
        super().__init__("cpu", 1.0)
        import psutil  # a vLLM dependency (wheel METADATA: Requires-Dist: psutil)
        self.psutil = psutil
        self.vllm = psutil.Process(vllm_pid)
        self.gateway = psutil.Process(gateway_pid)
        self.f = out.open("w", newline="")
        self.w = csv.writer(self.f)
        self.w.writerow(["ts", "process", "pid", "cpu_percent", "rss_mb", "n_procs"])
        # prime cpu_percent counters
        for p in self._vllm_tree() + [self.gateway]:
            try:
                p.cpu_percent(None)
            except Exception:
                pass

    def _vllm_tree(self):
        try:
            return [self.vllm, *self.vllm.children(recursive=True)]
        except Exception:
            return []

    def _loaders(self):
        out = []
        for p in self.psutil.process_iter(["pid", "cmdline"]):
            try:
                cmd = " ".join(p.info.get("cmdline") or [])
                if "part3_load.py" in cmd or "vllm bench serve" in cmd or "benchmarks/serve" in cmd:
                    out.append(p)
            except Exception:
                pass
        return out

    def _row(self, label: str, procs) -> None:
        cpu = rss = 0.0
        pids = []
        for p in procs:
            try:
                cpu += p.cpu_percent(None)
                rss += p.memory_info().rss / 1e6
                pids.append(p.pid)
            except Exception:
                pass
        if pids:
            self.w.writerow([f"{time.time():.3f}", label, pids[0], f"{cpu:.1f}",
                             f"{rss:.0f}", len(pids)])

    def tick(self) -> None:
        self._row("vllm", self._vllm_tree())
        self._row("gateway", [self.gateway])
        self._row("loader", self._loaders())
        self.f.flush()


def start_nvidia_smi(out: Path) -> subprocess.Popen | None:
    """`nvidia-smi -l 1` streams one CSV row per second until killed."""
    if shutil.which("nvidia-smi") is None:
        return None
    f = out.open("w")
    f.write("timestamp,memory_used_mib,memory_total_mib,utilization_gpu_pct\n")
    f.flush()
    return subprocess.Popen(
        ["nvidia-smi", "--query-gpu=timestamp,memory.used,memory.total,utilization.gpu",
         "--format=csv,noheader,nounits", "-l", "1"],
        stdout=f, stderr=subprocess.DEVNULL)


# ----------------------------------------------------------------------------------------
# Validity: declare before, verify after, through the same bash library as every runner.
# ----------------------------------------------------------------------------------------
VALIDITY_SH = REPO / "benchmark" / "lib" / "validity.sh"


def declare_expectations(run_dir: Path, items: list[tuple[str, Path | str, str, int]]) -> None:
    """Write expected.txt in validity.sh's format: description\\tfile\\tpattern\\tmin.

    Written before vLLM starts, so a run that dies half way still records what it
    believed about itself -- the same property every Part 1/2 runner has.
    """
    run_dir.mkdir(parents=True, exist_ok=True)
    for marker in ("VALID", "INVALID"):
        (run_dir / marker).unlink(missing_ok=True)
    with (run_dir / "expected.txt").open("w") as f:
        for description, file, pattern, minimum in items:
            f.write(f"{description}\t{file}\t{pattern}\t{minimum}\n")


def validate(run_dir: Path) -> bool:
    """Run validity.sh's validate_run over expected.txt. Returns True if VALID."""
    script = (f'source "{VALIDITY_SH}"; _VALIDITY_RUN_DIR="{run_dir}"; validate_run')
    proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    (run_dir / "validate-run.log").write_text(proc.stdout + proc.stderr)
    print(proc.stdout, flush=True)
    return proc.returncode == 0


def expectations_for(run_dir: Path, plan: Plan) -> list[tuple[str, Path | str, str, int]]:
    vllm_log = run_dir / "vllm.log"
    facts = run_dir / "facts.txt"
    health = run_dir / "gateway-health.json"
    items: list[tuple[str, Path | str, str, int]] = [
        ("GPU is an L40S", run_dir / "nvidia-smi.txt", "L40S", 1),
        (f"vLLM is {VLLM_VERSION}", facts, f"^vllm_version={re.escape(VLLM_VERSION)}$", 1),
        ("CUDA major version is 13", facts, "^cuda_major=13$", 1),
        ("weights snapshot is the pinned revision", facts, f"^snapshot_sha={MODEL_SHA}$", 1),
        ("vLLM loaded the pinned revision", vllm_log, f"revision={MODEL_SHA}", 1),
        ("dtype resolved to bfloat16", vllm_log, r"dtype=torch\.bfloat16", 1),
        (f"max_model_len resolved to {MAX_MODEL_LEN}", vllm_log, f"max_seq_len={MAX_MODEL_LEN}", 1),
        ("prefix caching resolved on", vllm_log, "enable_prefix_caching=True", 1),
        ("chunked prefill resolved on", vllm_log, "enable_chunked_prefill=True", 1),
        ("served model name", vllm_log, f"served_model_name={SERVED_NAME}", 1),
        # Not in the engine-config repr. Accepted from any of: the "non-default args"
        # dict (startup.py:96), a config repr key, or the argv header this session writes
        # as vllm.log's first line. A value equal to a default is absent from the first
        # and must be found in the others; the expectation itself is never dropped.
        (f"max_num_seqs {MAX_NUM_SEQS}", vllm_log,
         f"'max_num_seqs': {MAX_NUM_SEQS}|max_num_seqs={MAX_NUM_SEQS}|--max-num-seqs {MAX_NUM_SEQS}", 1),
        (f"max_num_batched_tokens {MAX_NUM_BATCHED_TOKENS}", vllm_log,
         f"'max_num_batched_tokens': {MAX_NUM_BATCHED_TOKENS}|max_num_batched_tokens={MAX_NUM_BATCHED_TOKENS}"
         f"|--max-num-batched-tokens {MAX_NUM_BATCHED_TOKENS}", 1),
        ("gpu_memory_utilization 1.0", vllm_log,
         r"'gpu_memory_utilization': 1\.0|gpu_memory_utilization=1\.0|--gpu-memory-utilization 1\.0", 1),
        ("async scheduling on", vllm_log,
         "'async_scheduling': True|async_scheduling=True|--async-scheduling( |$)", 1),
        (f"async scheduling depth {ASYNC_SCHEDULING_DEPTH}", vllm_log,
         f"'async_scheduling_depth': {ASYNC_SCHEDULING_DEPTH}|async_scheduling_depth={ASYNC_SCHEDULING_DEPTH}"
         f"|--async-scheduling-depth {ASYNC_SCHEDULING_DEPTH}", 1),
        ("CUDA graphs on (enforce_eager False)", vllm_log, "enforce_eager=False|--no-enforce-eager", 1),
        ("attention backend was recorded", facts, "^attention_backend_line=", 1),
        ("model implementation was recorded", facts, "^model_impl_line=", 1),
        ("Llama served through the Transformers modeling backend", vllm_log,
         "Using Transformers modeling backend", 1),
        ("KV capacity line recorded verbatim", facts, "^kv_capacity_line=.*Maximum concurrency for", 1),
        ("startup duration recorded", facts, "^startup_total_s=[0-9.]+$", 1),
        ("container-to-launch time recorded", facts, "^startup_container_to_launch_s=[0-9.]+$", 1),
        ("compile cache verdict recorded", facts, "^startup_compile_cache=(hit|miss|mixed|unknown)$", 1),
        ("chat-template probe recorded", facts, "^template_probe_prompt_tokens_direct=[0-9]+$", 1),
        ("KV capacity was logged", vllm_log, "KV cache size: ", 1),
        (f"gateway came up with {GATEWAY_SLOTS} slots", health, f'"queue_slots":{GATEWAY_SLOTS}', 1),
        ("fast tier resolves to the openai kind", health, f'"fast":"openai:{SERVED_NAME}"', 1),
        ("gateway venv has the pinned starlette", run_dir / "gateway-pip-freeze.txt",
         "^starlette==0.38.6$", 1),
        (f"vllm venv has vllm {VLLM_VERSION}", run_dir / "vllm-pip-freeze.txt",
         f"^vllm=={re.escape(VLLM_VERSION)}$", 1),
        ("vLLM pid unchanged across cells", facts, "^vllm_pid_changed=false$", 1),
        # Any skip makes the run INVALID: a plan that did not finish is a different plan.
        ("no cell skipped for the deadline", facts, "^cells_skipped_for_deadline=0$", 1),
        ("calibration not skipped for the deadline", facts, "^calibration_skipped_for_deadline=", 0),
    ]
    items.append(("artifact rule applied", run_dir / "release-assets.txt", "^assets: [0-9]+$", 1))
    if plan.name in PREDICTION_FILES:
        items.append(("predictions were committed before the run", facts,
                      "^predictions_commit=[0-9a-f]{7,}$", 1))
    if plan.calibration:
        # The smoke run validated with calibration_rc=1 because only the *skip* was an
        # expectation. A calibration that ran and failed is a failed calibration.
        items.append(("calibration exited 0", facts, "^calibration_rc=0$", 1))
    for cell in plan.cells:
        report = run_dir / "cells" / cell.label / "report.txt"
        items.append((f"{cell.label}: all requests succeeded", report,
                      f"^succeeded={cell.requests}$", 1))
        items.append((f"{cell.label}: no 5xx", report, "^status_5xx=0$", 1))
        if cell.path == "gateway":
            items.append((f"{cell.label}: every response routed to openai", report,
                          f"^routed_backend_openai={cell.requests}$", 1))
        items.append((f"{cell.label}: vLLM generation-token delta recorded",
                      run_dir / "cells" / cell.label / "vllm-delta.txt",
                      "^generation_tokens_total=[0-9]", 1))
    return items


# ----------------------------------------------------------------------------------------
# Facts
# ----------------------------------------------------------------------------------------
class Facts:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.write_text("")

    def put(self, key: str, value) -> None:
        with self.path.open("a") as f:
            f.write(f"{key}={value}\n")


KV_LINE = re.compile(r"KV cache size: ([\d,]+) tokens, Maximum concurrency for ([\d,]+) "
                     r"tokens per request: ([\d.]+)x")


def parse_kv_capacity(log_text: str) -> dict[str, float] | None:
    m = KV_LINE.search(log_text)
    if not m:
        return None
    return {"kv_cache_tokens": int(m.group(1).replace(",", "")),
            "max_model_len": int(m.group(2).replace(",", "")),
            "max_concurrency_x": float(m.group(3))}


_ATTN = re.compile(r".*(attention backend|Using .*[Bb]ackend|FlashInfer|FLASH_ATTN|FlashAttention).*")


def attention_backend_lines(log_text: str) -> list[str]:
    """Log lines that name the attention backend, verbatim, deduplicated, at most 5."""
    seen: list[str] = []
    for line in log_text.splitlines():
        if _ATTN.match(line) and "Registered new attention backend" not in line:
            t = line.strip()
            if t not in seen:
                seen.append(t)
        if len(seen) >= 5:
            break
    return seen


# The README's own example question. Fixed, so the count is comparable across runs.
TEMPLATE_PROBE_MESSAGE = "What is PagedAttention?"


def template_probe(port: int, model: str = SERVED_NAME) -> int | None:
    """prompt_tokens for one fixed message, non-streaming, max_tokens=1."""
    import urllib.request
    body = json.dumps({"model": model, "max_tokens": 1, "temperature": 0,
                       "messages": [{"role": "user", "content": TEMPLATE_PROBE_MESSAGE}]}).encode()
    req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/chat/completions", data=body,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:  # noqa: S310 (loopback)
            data = json.loads(r.read().decode())
        return int(data["usage"]["prompt_tokens"])
    except Exception:
        return None


# Startup phases, from vLLM 0.35.0's own log lines. Format strings copied from the wheel:
#   model_loader/*.py      "Loading weights took %.2f seconds"
#                          "Model loading took %s GiB memory and %.6f seconds"
#   compilation/backends.py "Dynamo bytecode transform time: %.2f s"
#                          "Compiling a graph for compile range %s takes %.2f s"   (cache miss)
#                          "Directly load the compiled graph(s) for compile range %s from the
#                           cache, took %.3f s"                                    (cache hit)
#   worker/gpu_model_runner.py "Graph capturing finished in %.0f secs, took %.2f GiB"
#   engine/core.py         "init engine (profile, create kv cache, warmup model) took %.2f s"
#   worker/gpu_worker.py   "Available KV cache memory: %s GiB"
# Total launch -> /health 200 comes from this session's own clock, not the log.
_PHASES = {
    "weights_load_s":        re.compile(r"Loading weights took ([\d.]+) seconds"),
    "model_load_s":          re.compile(r"Model loading took ([\d.]+) GiB memory and ([\d.]+) seconds"),
    "dynamo_transform_s":    re.compile(r"Dynamo bytecode transform time: ([\d.]+) s"),
    "compile_s":             re.compile(r"Compiling a graph for compile range .*? takes ([\d.]+) s"),
    "compile_cache_load_s":  re.compile(r"from the cache, took ([\d.]+) s"),
    "graph_capture_s":       re.compile(r"Graph capturing finished in ([\d.]+) secs, took ([\d.]+) GiB"),
    "engine_init_s":         re.compile(r"init engine \(profile, create kv cache, warmup model\) took ([\d.]+) s"),
    "kv_available_gib":      re.compile(r"Available KV cache memory: ([\d.]+) GiB"),
}


def startup_phases(log_text: str) -> dict:
    """Whatever phase timings the log allows, summed where a phase logs per range.

    Nothing here is asserted; a phase the log did not mention is simply absent. The
    compile cache verdict is "hit" if graphs were loaded from the cache and none were
    compiled, "miss" if any were compiled, "mixed" if both, "unknown" if neither logged.
    Every matched line is kept verbatim so the numbers can be checked against the log.
    """
    out: dict = {"lines": []}
    for line in log_text.splitlines():
        for key, rx in _PHASES.items():
            m = rx.search(line)
            if not m:
                continue
            out["lines"].append(line.strip())
            if key == "model_load_s":
                out["model_load_gib"] = float(m.group(1))
                out[key] = float(m.group(2))
            elif key == "graph_capture_s":
                out[key] = float(m.group(1))
                out["graph_capture_gib"] = float(m.group(2))
            elif key in ("compile_s", "compile_cache_load_s"):
                out[key] = round(out.get(key, 0.0) + float(m.group(1)), 3)
            else:
                out[key] = float(m.group(1))
    compiled, cached = "compile_s" in out, "compile_cache_load_s" in out
    out["compile_cache"] = ("mixed" if compiled and cached else "miss" if compiled
                            else "hit" if cached else "unknown")
    return out


def snapshot_shas() -> list[str]:
    d = snapshot_path().parent
    return sorted(p.name for p in d.iterdir()) if d.is_dir() else []


# Which modeling implementation vLLM built. In 0.35.0 the registry maps LlamaForCausalLM
# to the Transformers backend ("Using Transformers modeling backend."); recorded verbatim
# so the condition is on file whichever way --model-impl is eventually pinned.
_IMPL = re.compile(r"Resolved architecture:|Using Transformers modeling backend|Backends selected for|model_impl")


def model_impl_lines(log_text: str) -> list[str]:
    seen: list[str] = []
    for line in log_text.splitlines():
        if _IMPL.search(line):
            t = line.strip()
            if t not in seen:
                seen.append(t)
    return seen[:6]


def cuda_version() -> str:
    proc = subprocess.run(["python", "-c", "import torch; print(torch.version.cuda or '')"],
                          capture_output=True, text=True, timeout=120)
    return proc.stdout.strip()


def pip_freeze(python: str, out: Path) -> None:
    proc = subprocess.run([python, "-m", "pip", "freeze"], capture_output=True, text=True,
                          timeout=120)
    out.write_text(proc.stdout)


# ----------------------------------------------------------------------------------------
# Cells
# ----------------------------------------------------------------------------------------
def run_load(cell_dir: Path, path: str, concurrency: int, n: int, label: str,
             warmup: bool = False) -> subprocess.CompletedProcess:
    base = f"http://127.0.0.1:{VLLM_PORT}" if path == "direct" else f"http://127.0.0.1:{GATEWAY_PORT}"
    cmd = ["python", str(REPO / "benchmark" / "part3_load.py"),
           "--base-url", base, "--path-label", path, "--model", SERVED_NAME,
           "-n", str(n), "-c", str(concurrency), "--max-tokens", str(MAX_TOKENS),
           "--label", label, "--out", str(cell_dir)]
    if warmup:
        cmd.append("--warmup")
    return subprocess.run(cmd, capture_output=True, text=True, timeout=1800)


def snapshot_path() -> Path:
    return HF_CACHE / f"models--{MODEL_REPO.replace('/', '--')}" / "snapshots" / MODEL_SHA


def run_calibration(out_dir: Path, num_prompts: int, max_concurrency: int,
                    random_input_len: int) -> subprocess.CompletedProcess:
    """vLLM's own benchmark, matched to ours: same endpoint, temperature 0, 256 output
    tokens, no --ignore-eos (the gateway cannot forward it, so neither arm uses it).

    Flags from vllm/benchmarks/serve.py in the 0.35.0 wheel. `--tokenizer` is the local
    snapshot directory: the tool otherwise resolves the *served* name against the Hub,
    which under HF_HUB_OFFLINE=1 fails -- the smoke run's calibration died exactly there.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    cmd = ["vllm", "bench", "serve",
           "--backend", "openai-chat", "--endpoint", "/v1/chat/completions",
           "--base-url", f"http://127.0.0.1:{VLLM_PORT}",
           "--model", SERVED_NAME, "--served-model-name", SERVED_NAME,
           "--tokenizer", str(snapshot_path()),
           "--dataset-name", "random",
           "--random-input-len", str(random_input_len),
           "--random-output-len", str(MAX_TOKENS),
           "--num-prompts", str(num_prompts), "--max-concurrency", str(max_concurrency),
           "--temperature", "0",
           "--percentile-metrics", "ttft,tpot,itl,e2el",
           "--save-result", "--result-dir", str(out_dir), "--result-filename", "bench-serve.json",
           "--disable-tqdm"]
    (out_dir / "command.txt").write_text(" ".join(cmd) + "\n")
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=1200,
                          env=dict(os.environ))
    (out_dir / "stdout.txt").write_text(proc.stdout)
    (out_dir / "stderr.txt").write_text(proc.stderr)
    return proc


# Per-cell deltas of vLLM's own counters, from the before/after scrapes. These are the
# primary output-token count for both arms: the engine's view, independent of which path
# the request took and of whether the client ever saw a usage chunk. The loader's usage
# and chunk totals are cross-checks written beside them.
_COUNTER = re.compile(r'^(vllm:[a-z_]+_total)(\{([^}]*)\})?\s+([0-9.eE+-]+)', re.M)
DELTA_COUNTERS = ("vllm:generation_tokens_total", "vllm:prompt_tokens_total",
                  "vllm:prefix_cache_hits_total", "vllm:prefix_cache_queries_total",
                  "vllm:num_preemptions_total", "vllm:request_success_total")


def counter_values(text: str) -> dict[str, float]:
    """{name or name{finished_reason=...}: value} for the counters we difference."""
    out: dict[str, float] = {}
    for m in _COUNTER.finditer(text):
        name, labels, value = m.group(1), m.group(3) or "", float(m.group(4))
        if name not in DELTA_COUNTERS:
            continue
        key = name
        fr = re.search(r'finished_reason="([^"]+)"', labels)
        if fr:
            key = f"{name}{{finished_reason={fr.group(1)}}}"
        out[key] = out.get(key, 0.0) + value   # summed over engines/models
    return out


def counter_deltas(before: str, after: str) -> dict[str, float]:
    b, a = counter_values(before), counter_values(after)
    return {k: round(a.get(k, 0.0) - b.get(k, 0.0), 3) for k in sorted(set(a) | set(b))}


def write_cell_delta(cell_dir: Path, raw_dir: Path, label: str, report: Path) -> None:
    """cells/<label>/vllm-delta.txt: the engine's counters over the cell, plus the loader's
    two token totals for the cross-check. Numbers only; the comparison is the reader's."""
    try:
        before = (raw_dir / f"vllm-{label}-before.prom").read_text(errors="replace")
        after = (raw_dir / f"vllm-{label}-after.prom").read_text(errors="replace")
    except FileNotFoundError:
        (cell_dir / "vllm-delta.txt").write_text("missing_scrape=true\n")
        return
    d = counter_deltas(before, after)
    lines = [f"{k.replace('vllm:', '').replace('{', '_').replace('}', '').replace('=', '_')}={v:g}"
             for k, v in d.items()]
    usage = chunks = None
    if report.is_file():
        for line in report.read_text().splitlines():
            if line.startswith("output_tokens_total="):
                usage = line.split("=", 1)[1]
            if line.startswith("chunk_tokens_total="):
                chunks = line.split("=", 1)[1]
    lines.append(f"crosscheck_loader_output_tokens_total={usage if usage is not None else '-'}")
    lines.append(f"crosscheck_loader_chunk_tokens_total={chunks if chunks is not None else '-'}")
    (cell_dir / "vllm-delta.txt").write_text("\n".join(lines) + "\n")


def mean_prompt_tokens(run_dir: Path) -> int | None:
    vals: list[int] = []
    for samples in (run_dir / "cells").glob("*/samples.json"):
        try:
            for s in json.loads(samples.read_text()).get("samples", []):
                if s.get("prompt_tokens"):
                    vals.append(int(s["prompt_tokens"]))
        except Exception:
            pass
    return round(sum(vals) / len(vals)) if vals else None


# ----------------------------------------------------------------------------------------
# The session
# ----------------------------------------------------------------------------------------
def run_session(plan_name: str, commit: str, rates: Rates, timeout_s: int, ceiling: float,
                cpu_cores: float, mem_mib: int, run_id: str | None = None,
                on_ready=None, predictions: dict | None = None, note: str = "") -> dict:
    """`on_ready` is called once vLLM answers /health -- the moment its compile cache is
    complete on disk. The Modal app passes a Volume commit there, so the cache survives
    even a session that later hits its timeout."""
    plan = PLANS[plan_name]
    # Offline for the whole GPU session, and only here -- never on the image, so
    # download_weights() can still reach the Hub. A cache miss must fail in seconds, not
    # start a 16 GB download on the GPU clock.
    os.environ["HF_HUB_OFFLINE"] = "1"
    # t_start is the function body's entry. Everything before vLLM is launched -- the
    # nvidia-smi probe, torch import for the CUDA version, two pip freezes, the HF cache
    # listing -- is container time the cold start pays for, and is recorded as such.
    t_start = time.monotonic()
    entry_utc = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    deadline = t_start + timeout_s - DEADLINE_MARGIN_S
    run_id = run_id or f"run-part3-{plan.name}-{time.strftime('%Y%m%d-%H%M%S')}"
    run_dir = RUNS_ROOT / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "cells").mkdir(exist_ok=True)
    log = (run_dir / "session.log").open("a")

    def say(msg: str) -> None:
        line = f"[{time.monotonic() - t_start:7.1f}s] {msg}"
        print(line, flush=True)
        log.write(line + "\n")
        log.flush()

    conditions = {
        "run_id": run_id, "plan": plan.name, "commit": commit,
        "started_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "gpu": "L40S", "cpu_cores": cpu_cores, "memory_mib": mem_mib,
        "timeout_s": timeout_s, "ceiling_usd": ceiling,
        "rates": rates.__dict__,
        "vllm_version_pinned": VLLM_VERSION, "model": MODEL_REPO, "revision": MODEL_SHA,
        "served_model_name": SERVED_NAME, "vllm_argv": vllm_argv(),
        "gateway_env": gateway_env(), "max_tokens": MAX_TOKENS,
        "cells": [c.__dict__ for c in plan.cells], "warmup": plan.warmup,
        "calibration": plan.calibration,
        # {"path": ..., "commit": ...} of the prediction file written before this run, or
        # None for plans that have none. Predictions are committed first and never edited.
        "predictions": predictions,
        # Free text from the operator about how this run relates to others -- for example
        # that an earlier session already wrote the compile cache. Conditions the plan
        # itself cannot know.
        "note": note,
    }
    (run_dir / "conditions.json").write_text(json.dumps(conditions, indent=2))
    facts = Facts(run_dir / "facts.txt")
    facts.put("function_entry_utc", entry_utc)
    if note:
        facts.put("operator_note", note)
    if predictions:
        facts.put("predictions_file", predictions["path"])
        facts.put("predictions_commit", predictions["commit"])
    facts.put("vllm_argv", " ".join(vllm_argv()))

    # 1. Facts that need no servers.
    say("capturing environment facts")
    smi = subprocess.run(["nvidia-smi"], capture_output=True, text=True)
    (run_dir / "nvidia-smi.txt").write_text(smi.stdout + smi.stderr)
    try:
        from importlib.metadata import version as _v
        facts.put("vllm_version", _v("vllm"))
    except Exception as exc:
        facts.put("vllm_version", f"unknown ({exc})")
    cuda = cuda_version()
    facts.put("cuda_version", cuda)
    facts.put("cuda_major", cuda.split(".")[0] if cuda else "unknown")
    for sha in snapshot_shas():
        facts.put("snapshot_sha", sha)
    pip_freeze("python", run_dir / "vllm-pip-freeze.txt")
    pip_freeze(str(GATEWAY_VENV / "bin" / "python"), run_dir / "gateway-pip-freeze.txt")

    # 2. Declare what must be true, before anything that could make it true.
    declare_expectations(run_dir, expectations_for(run_dir, plan))
    say(f"declared {len(expectations_for(run_dir, plan))} expectations")

    vllm_proc = gateway_proc = smi_proc = None
    pollers: list[Poller] = []
    scraper: ScrapePoller | None = None
    skipped = 0
    try:
        # 3. vLLM.
        say("starting vllm serve")
        vllm_log = (run_dir / "vllm.log").open("w")
        # The argv goes in as the log's first line, so every pinned value has a third
        # place to be found: the non-default-args line, the engine-config repr, or this.
        vllm_log.write("argv: " + " ".join(vllm_argv()) + "\n")
        vllm_log.flush()
        t_launch = time.monotonic()
        vllm_proc = subprocess.Popen(vllm_argv(), stdout=vllm_log, stderr=subprocess.STDOUT,
                                     env=dict(os.environ))
        facts.put("vllm_pid", vllm_proc.pid)
        facts.put("vllm_launch_utc", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        # Function entry -> vLLM launch: the part of the cold start that is ours, not vLLM's.
        facts.put("startup_container_to_launch_s", f"{t_launch - t_start:.1f}")
        waited = wait_http_ok(f"http://127.0.0.1:{VLLM_PORT}/health",
                              timeout_s=max(60, timeout_s - DEADLINE_MARGIN_S - 120),
                              proc=vllm_proc, interval=3.0)
        facts.put("vllm_ready_after_s", f"{waited:.1f}")
        say(f"vllm ready after {waited:.0f}s")
        if on_ready is not None:
            try:
                on_ready()
                say("compile cache committed to its Volume")
            except Exception as exc:  # never fail the run over a cache commit
                say(f"cache commit failed: {exc!r}")
        log_text = (run_dir / "vllm.log").read_text(errors="replace")
        # Startup, launch -> /health 200, split as far as the log allows. Recorded on
        # every session so a warm start (compile cache hit, weights in page cache) can be
        # compared with this cold one.
        facts.put("startup_total_s", f"{waited:.1f}")                       # launch -> /health
        facts.put("startup_entry_to_ready_s", f"{time.monotonic() - t_start:.1f}")  # entry -> /health
        phases = startup_phases(log_text)
        for k, v in phases.items():
            if k != "lines":
                facts.put(f"startup_{k}", v)
        for line in phases["lines"]:
            facts.put("startup_line", line)
        known = sum(phases.get(k, 0.0) for k in ("model_load_s", "engine_init_s"))
        if known:
            # model load and engine init are sequential; the remainder is process start,
            # tokenizer/config load and API-server bring-up.
            facts.put("startup_unaccounted_s", f"{waited - known:.1f}")
        say(f"startup phases: " + ", ".join(f"{k}={v}" for k, v in phases.items()
                                            if k not in ("lines",)))
        kv = parse_kv_capacity(log_text)
        if kv:
            for k, v in kv.items():
                facts.put(k, v)
            # The literal line, next to the parsed numbers, so "Maximum concurrency for
            # 32,768 tokens per request" is on record as vLLM printed it.
            facts.put("kv_capacity_line", KV_LINE.search(log_text).group(0))
            say(f"KV capacity {kv['kv_cache_tokens']:,} tokens, "
                f"{kv['max_concurrency_x']:.2f}x at {kv['max_model_len']:,}")
        else:
            facts.put("kv_cache_tokens", "not found in log")
        # Which attention backend vLLM chose. Recorded as the log line(s) themselves,
        # because the phrasing is version-specific; the regex only has to find them.
        for line in attention_backend_lines(log_text):
            facts.put("attention_backend_line", line)
        for line in model_impl_lines(log_text):
            facts.put("model_impl_line", line)
        # Chat-template probe: one fixed message, max_tokens=1, prompt_tokens from usage.
        # Part 2 found a 15-token template gap between two Ollama endpoints; this is the
        # same question asked of vLLM, through both paths. The gateway forwards to the
        # same /v1 endpoint, so the two counts should match; if they do not, that is a
        # finding about what the gateway sends.
        for path, port in (("direct", VLLM_PORT), ("gateway", GATEWAY_PORT)):
            if path == "gateway":
                continue  # the gateway is not up yet; probed after step 4 below
            n = template_probe(port)
            facts.put(f"template_probe_prompt_tokens_{path}", n if n is not None else "none")
        facts.put("template_probe_message", TEMPLATE_PROBE_MESSAGE)

        # 4. Gateway, from its own venv.
        say("starting gateway")
        gw_log = (run_dir / "gateway.log").open("w")
        gateway_proc = subprocess.Popen(
            [str(GATEWAY_VENV / "bin" / "uvicorn"), "gateway.main:app",
             "--host", "127.0.0.1", "--port", str(GATEWAY_PORT)],
            cwd=str(REPO), stdout=gw_log, stderr=subprocess.STDOUT,
            env={**os.environ, **gateway_env()})
        facts.put("gateway_pid", gateway_proc.pid)
        wait_http_ok(f"http://127.0.0.1:{GATEWAY_PORT}/health", 120, proc=gateway_proc)
        _, health = http_get(f"http://127.0.0.1:{GATEWAY_PORT}/health")
        (run_dir / "gateway-health.json").write_text(health)
        say(f"gateway health: {health.strip()[:200]}")
        n = template_probe(GATEWAY_PORT)
        facts.put("template_probe_prompt_tokens_gateway", n if n is not None else "none")

        # 5. Pollers.
        targets = {"vllm": f"http://127.0.0.1:{VLLM_PORT}/metrics",
                   "gateway": f"http://127.0.0.1:{GATEWAY_PORT}/metrics"}
        scraper = ScrapePoller(targets, run_dir / "metrics", plan.scrape_s)
        pollers = [GaugePoller(targets["vllm"], run_dir / "gauges.csv", plan.gauge_ms),
                   scraper, CpuPoller(run_dir / "cpu.csv", vllm_proc.pid, gateway_proc.pid)]
        for p in pollers:
            p.start()
        smi_proc = start_nvidia_smi(run_dir / "gpu.csv")

        # 6. Warm-up, not counted.
        for path, n in plan.warmup.items():
            say(f"warm-up {path} x{n}")
            run_load(run_dir / "warmup" / path, path, min(n, 4), n, f"warmup-{path}", warmup=True)

        # 7. Cells.
        vllm_pid0 = vllm_proc.pid
        for cell in plan.cells:
            if time.monotonic() > deadline:
                skipped += 1
                say(f"SKIPPING {cell.label}: within {DEADLINE_MARGIN_S}s of the timeout")
                continue
            if vllm_proc.poll() is not None:
                facts.put("vllm_died_before", cell.label)
                say(f"vLLM exited ({vllm_proc.returncode}) before {cell.label}; stopping")
                break
            cell_dir = run_dir / "cells" / cell.label
            cell_dir.mkdir(parents=True, exist_ok=True)
            scraper.scrape_once(tag=f"{cell.label}-before", raw_dir=run_dir / "metrics" / "raw")
            say(f"cell {cell.label}: n={cell.requests} c={cell.concurrency}")
            proc = run_load(cell_dir, cell.path, cell.concurrency, cell.requests, cell.label)
            (cell_dir / "loader-stdout.txt").write_text(proc.stdout)
            (cell_dir / "loader-stderr.txt").write_text(proc.stderr)
            scraper.scrape_once(tag=f"{cell.label}-after", raw_dir=run_dir / "metrics" / "raw")
            write_cell_delta(cell_dir, run_dir / "metrics" / "raw", cell.label,
                             cell_dir / "report.txt")
            say(f"cell {cell.label} done (loader rc={proc.returncode})")
        facts.put("vllm_pid_changed", str(vllm_proc.pid != vllm_pid0).lower())
        facts.put("cells_skipped_for_deadline", skipped)

        # 8. Calibration against vLLM's own tool, input length matched to our prompts.
        if plan.calibration and time.monotonic() < deadline:
            mean_in = mean_prompt_tokens(run_dir) or 64
            facts.put("calibration_random_input_len", mean_in)
            say(f"calibration: vllm bench serve, n={plan.calibration['num_prompts']} "
                f"c={plan.calibration['max_concurrency']} input_len={mean_in}")
            scraper.scrape_once(tag="calibration-before", raw_dir=run_dir / "metrics" / "raw")
            proc = run_calibration(run_dir / "calibration", plan.calibration["num_prompts"],
                                   plan.calibration["max_concurrency"], mean_in)
            scraper.scrape_once(tag="calibration-after", raw_dir=run_dir / "metrics" / "raw")
            facts.put("calibration_rc", proc.returncode)
            say(f"calibration done rc={proc.returncode}")
        elif plan.calibration:
            facts.put("calibration_skipped_for_deadline", "true")

    finally:
        # 9. Stop everything we started; the container exits anyway, but the logs should
        #    end cleanly and the streams need their EOF.
        for p in pollers:
            p.stop()
        if scraper is not None:
            scraper.finish()
        if smi_proc is not None:
            smi_proc.send_signal(signal.SIGINT)
        for proc in (gateway_proc, vllm_proc):
            if proc is not None and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(15)
                except subprocess.TimeoutExpired:
                    proc.kill()
        facts.put("elapsed_s", f"{time.monotonic() - t_start:.1f}")

        # 10. The artifact rule: run files are committed as text; anything binary, or over
        #     1 MB after gzip, is a release asset recorded with its SHA-256. The streams
        #     are therefore left as plain text -- gzipping them in place, as the second
        #     smoke did, turns diffable text into a binary -- and the check decides per
        #     file, writing release-assets.txt and a .gitignore for whatever fails.
        art = subprocess.run(["python", str(REPO / "benchmark" / "check_artifacts.py"),
                              str(run_dir)], capture_output=True, text=True)
        say(art.stdout.strip() or "artifact check produced no output")

        # 11. Validate, then write the manifest LAST so its count is exact (it counts
        #     itself). The pull-back refuses on anything but equality.
        valid = validate(run_dir)
        say(f"validity: {'VALID' if valid else 'INVALID'}")
        log.close()
        files = sorted(str(p.relative_to(run_dir)) for p in run_dir.rglob("*")
                       if p.is_file() and p.name != "manifest.json")
        files.append("manifest.json")
        (run_dir / "manifest.json").write_text(json.dumps(
            {"run_id": run_id, "file_count": len(files), "files": files}, indent=2))

    return {"run_id": run_id, "valid": valid, "elapsed_s": round(time.monotonic() - t_start, 1),
            "file_count": len(files), "cells_skipped": skipped}
