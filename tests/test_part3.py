"""Part 3 harness, tested without Modal, a GPU, or vLLM.

What these pin down: the OpenMetrics conversion promtool will be fed; the ceiling math
the budget refusal depends on; the ledger's remaining-balance rule; the baseline plan's
alternating order; the load generator's payload (temperature 0, distinct nonces); the
validity expectation list; and the credential scan, with a negative control.
"""
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "deploy"))

import session_lib as sl  # noqa: E402


# --- OpenMetrics conversion ------------------------------------------------------------

TEXT = """# HELP llm_requests_total Request count
# TYPE llm_requests_total counter
llm_requests_total{model="m",status="ok"} 3.0
# HELP vllm:kv_cache_usage_perc KV-cache usage. 1 means 100 percent usage.
# TYPE vllm:kv_cache_usage_perc gauge
vllm:kv_cache_usage_perc{engine="0"} 0.25
# HELP some_thing Untyped thing
# TYPE some_thing untyped
some_thing 1
# TYPE h histogram
h_bucket{le="0.1"} 1
h_bucket{le="+Inf"} 2
h_sum 0.3
h_count 2
"""


def test_counter_family_loses_total_in_type_but_keeps_it_on_the_sample():
    out = sl.text_to_openmetrics(TEXT, ts=1700000000.5)
    assert "# TYPE llm_requests counter" in out
    assert 'llm_requests_total{model="m",status="ok"} 3.0 1700000000.500' in out


def test_untyped_becomes_unknown_and_every_sample_gets_the_timestamp():
    out = sl.text_to_openmetrics(TEXT, ts=1.0)
    assert "# TYPE some_thing unknown" in out
    samples = [l for l in out.splitlines() if l and not l.startswith("#")]
    assert samples, "no samples"
    assert all(l.endswith(" 1.000") for l in samples), samples


def test_histogram_and_gauge_pass_through_unchanged():
    out = sl.text_to_openmetrics(TEXT, ts=2.0)
    assert "# TYPE vllm:kv_cache_usage_perc gauge" in out
    assert "# TYPE h histogram" in out
    assert 'h_bucket{le="+Inf"} 2 2.000' in out


def test_stream_ends_with_eof_and_can_suppress_repeated_metadata(tmp_path):
    s = sl.OpenMetricsStream(tmp_path / "x.openmetrics", metadata_every=False)
    s.append(TEXT, 1.0)
    s.append(TEXT, 2.0)
    s.finish()
    body = (tmp_path / "x.openmetrics").read_text()
    assert body.endswith("# EOF\n")
    assert body.count("# TYPE llm_requests counter") == 1, "metadata should appear once"
    assert body.count("llm_requests_total") == 2, "but both samples are kept"


def test_gauge_parser_reads_the_three_gauges_and_ignores_the_rest():
    g = sl.parse_gauges(TEXT + 'vllm:num_requests_running{engine="0"} 4.0\n'
                        'vllm:num_requests_waiting{engine="0"} 0.0\n')
    assert g == {"vllm:kv_cache_usage_perc": 0.25, "vllm:num_requests_running": 4.0,
                 "vllm:num_requests_waiting": 0.0}


# --- ceiling math -----------------------------------------------------------------------

def test_ceiling_is_timeout_times_reserved_rates():
    r = sl.Rates()
    # 600 s * (0.000553 + 8*0.0000131 + 32*0.00000222)
    expected = round(600 * (0.000553 + 8 * 0.0000131 + 32 * 0.00000222), 2)
    assert sl.ceiling_usd(600, 8, 32768, r) == expected == 0.44


def test_download_ceiling_has_no_gpu_term():
    r = sl.Rates()
    assert sl.ceiling_usd(1800, 2, 8192, r, gpu=False) == round(
        1800 * (2 * 0.0000131 + 8 * 0.00000222), 2) == 0.08


def test_plan_timeouts_match_the_prompt():
    assert sl.PLANS["smoke"].timeout_s == 600
    assert sl.PLANS["baseline"].timeout_s == 2700
    assert sl.ceiling_usd(2700, 8, 32768, sl.Rates()) == 1.97


# --- ledger -----------------------------------------------------------------------------

# The entrypoint module imports `modal`, which the repo venv does not have. The ledger
# functions are pure; re-import them via a tiny shim that stubs modal.
@pytest.fixture(autouse=True, scope="module")
def _modal_stub():
    import types
    if "modal" not in sys.modules:
        stub = types.ModuleType("modal")

        class _Any:
            def __init__(self, *a, **k): pass
            def __call__(self, *a, **k): return self
            def __getattr__(self, _): return _Any()
        stub.App = _Any
        stub.Volume = _Any()
        stub.Secret = _Any()
        stub.Image = _Any()
        stub.Function = object
        stub.is_local = lambda: False      # never run the import-time clean check in tests
        sys.modules["modal"] = stub
    yield


def _import_entry():
    import importlib
    if "modal_vllm" in sys.modules:
        del sys.modules["modal_vllm"]
    return importlib.import_module("modal_vllm")


def test_ledger_rows_parse_and_refusal_math_holds(tmp_path):
    m = _import_entry()
    ledger = tmp_path / "ledger.md"
    ledger.write_text(
        "| date | session | purpose | estimate | ceiling | actual | remaining after |\n"
        "|---|---|---|---|---|---|---|\n"
        "| 2026-12-20 | download | weights | $0.04 | $0.08 | $0.05 | $39.95 |\n"
        "| 2026-12-20 | smoke | run-x | $0.31 | $0.44 |  | $39.51 |\n")
    # 40 - 0.05 (actual) - 0.44 (ceiling, unreconciled)
    assert m.ledger_remaining(ledger, cap=40.0) == 39.51
    m.ledger_append(ledger, "2026-12-21", "baseline", "run-y", 1.18, 1.97, 37.54)
    assert m.ledger_remaining(ledger, cap=40.0) == round(40 - 0.05 - 0.44 - 1.97, 2)


def test_empty_ledger_means_the_full_cap(tmp_path):
    m = _import_entry()
    assert m.ledger_remaining(tmp_path / "missing.md", cap=40.0) == 40.0


# --- plan -------------------------------------------------------------------------------

def test_baseline_alternates_paths_within_each_concurrency():
    cells = sl.PLANS["baseline"].cells
    by_c = {}
    for c in cells:
        by_c.setdefault(c.concurrency, []).append(c.path)
    assert set(by_c) == {1, 8, 32}
    for c, paths in by_c.items():
        assert paths == ["direct", "gateway", "gateway", "direct"], (c, paths)


def test_baseline_request_counts_and_labels():
    sizes = {c.concurrency: c.requests for c in sl.PLANS["baseline"].cells}
    assert sizes == {1: 20, 8: 64, 32: 128}
    labels = [c.label for c in sl.PLANS["baseline"].cells]
    assert len(labels) == len(set(labels)) == 12


def test_vllm_argv_states_every_pinned_flag():
    argv = " ".join(sl.vllm_argv())
    for frag in ("--revision 0e9e39f249a16976918f6564b8830bc894c89659",
                 "--served-model-name llama-3.1-8b-instruct", "--dtype bfloat16",
                 "--max-model-len 32768", "--gpu-memory-utilization 1.0",
                 "--max-num-seqs 256", "--max-num-batched-tokens 2048",
                 "--enable-prefix-caching", "--enable-chunked-prefill",
                 "--async-scheduling --async-scheduling-depth 2", "--no-enforce-eager",
                 "--host 127.0.0.1 --port 8000"):
        assert frag in argv, frag


def test_expectations_cover_every_cell_and_the_pins(tmp_path):
    items = sl.expectations_for(tmp_path, sl.PLANS["smoke"])
    descs = [d for d, *_ in items]
    assert "GPU is an L40S" in descs
    assert "gateway venv has the pinned starlette" in descs
    assert "CUDA major version is 13" in descs
    assert any("rep1-direct-c1: all requests succeeded" == d for d in descs)
    assert any("rep1-gateway-c1: every response routed to openai" == d for d in descs)
    # direct cells must NOT demand a routed_backend header
    assert not any("rep1-direct-c1: every response routed" in d for d in descs)


def test_expected_txt_is_in_validity_sh_format(tmp_path):
    sl.declare_expectations(tmp_path, [("a thing", tmp_path / "f.txt", "^x=1$", 1)])
    line = (tmp_path / "expected.txt").read_text().rstrip("\n")
    assert line.split("\t") == ["a thing", str(tmp_path / "f.txt"), "^x=1$", "1"]


def test_kv_capacity_line_parses():
    log = ("INFO ... GPU KV cache size: 1,234,567 tokens, Maximum concurrency for 32,768 "
           "tokens per request: 37.68x")
    assert sl.parse_kv_capacity(log) == {"kv_cache_tokens": 1234567, "max_model_len": 32768,
                                         "max_concurrency_x": 37.68}


# --- load generator payload -------------------------------------------------------------

def test_loader_sends_temperature_zero_and_distinct_nonces(tmp_path):
    """Run part3_load.py against a tiny fake SSE server and inspect what it sent."""
    import http.server
    import threading

    received = []

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a): pass

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            received.append(json.loads(self.rfile.read(n)))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("X-Routed-Backend", "openai")
            self.end_headers()
            for tok in ("a", "b"):
                self.wfile.write(f'data: {json.dumps({"choices":[{"delta":{"content":tok}}]})}\n\n'.encode())
            self.wfile.write(f'data: {json.dumps({"choices":[{"delta":{},"finish_reason":"length"}],"usage":{"prompt_tokens":40,"completion_tokens":256}})}\n\n'.encode())
            self.wfile.write(b"data: [DONE]\n\n")

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        proc = subprocess.run([sys.executable, str(ROOT / "benchmark" / "part3_load.py"),
                               "--base-url", f"http://127.0.0.1:{srv.server_port}",
                               "--path-label", "gateway", "--model", "m", "-n", "4", "-c", "2",
                               "--max-tokens", "256", "--label", "t", "--out", str(tmp_path)],
                              capture_output=True, text=True, timeout=60)
    finally:
        srv.shutdown()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert len(received) == 4
    assert all(p["temperature"] == 0 for p in received)
    assert all(p["stream"] is True and p["stream_options"] == {"include_usage": True} for p in received)
    nonces = [re.match(r"\[([0-9a-f]{12})\] ", p["messages"][0]["content"]).group(1) for p in received]
    assert len(set(nonces)) == 4, "every prompt must carry a distinct nonce"
    report = (tmp_path / "report.txt").read_text()
    assert "succeeded=4" in report and "status_5xx=0" in report
    assert "routed_backend_openai=4" in report
    assert "hit_max_tokens=4" in report
    assert "prompt_tokens_mean=40.0" in report


# --- credential scan --------------------------------------------------------------------

SCAN = ROOT / "scripts" / "scan_staged.sh"


def _scan(tmp_path, text):
    f = tmp_path / "f.txt"
    f.write_text(text)
    return subprocess.run(["bash", str(SCAN), str(f)], capture_output=True, text=True)


@pytest.mark.parametrize("leak", [
    "HF_TOKEN=hf_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4",                 # scan:allow
    "token_id = ak-0123456789abcdefghijkl",                          # scan:allow
    "token_secret = as-0123456789abcdefghijkl",                      # scan:allow
    "aws_access_key_id = AKIA" + "ABCDEFGHIJKLMNOP",                  # scan:allow
    "-----BEGIN RSA PRIVATE KEY-----",                               # scan:allow
])
def test_scan_catches_each_credential_shape(tmp_path, leak):
    proc = _scan(tmp_path, f"x = 1\n{leak}\ny = 2\n")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "REFUSING" in proc.stderr


@pytest.mark.parametrize("benign", [
    "tokens as-is, not a secret",
    "ak-47 is not a token",
    "hf_hub_cache = /cache/hf/hub",
    'the word "token" appears 400 times in RESULTS',
    "AKIA is a prefix but AKIAshort is not a key",
])
def test_scan_lets_ordinary_text_through(tmp_path, benign):
    proc = _scan(tmp_path, benign + "\n")
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_scan_script_and_hook_are_executable():
    for p in (SCAN, ROOT / ".githooks" / "pre-commit"):
        assert p.stat().st_mode & stat.S_IXUSR, f"{p} is not executable"


def test_scan_staged_path_catches_a_leak_in_a_real_index(tmp_path):
    """End to end through `git diff --cached`, the path a commit hook actually uses.

    The first version was only exercised on file arguments; its staged-diff pipeline used
    `grep -E '^\\+'`, which BSD grep rejects, and the error made it print "scan clean".
    """
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x"}
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, env=env)
    (tmp_path / "ok.txt").write_text("nothing to see\n")
    subprocess.run(["git", "-C", str(tmp_path), "add", "ok.txt"], check=True, env=env)
    clean = subprocess.run(["bash", str(SCAN)], cwd=tmp_path, capture_output=True, text=True)
    assert clean.returncode == 0, clean.stdout + clean.stderr
    assert "scan clean" in clean.stdout

    (tmp_path / "leak.env").write_text("HF_TOKEN=hf_" + "Z" * 30 + "\n")   # scan:allow
    subprocess.run(["git", "-C", str(tmp_path), "add", "leak.env"], check=True, env=env)
    leak = subprocess.run(["bash", str(SCAN)], cwd=tmp_path, capture_output=True, text=True)
    assert leak.returncode == 1, leak.stdout + leak.stderr
    assert "REFUSING" in leak.stderr and "hf_" in leak.stderr


def test_scan_fails_closed_when_it_cannot_run(tmp_path):
    """A scan that cannot run must refuse, not pass."""
    proc = subprocess.run(["bash", str(SCAN), str(tmp_path / "does-not-exist.txt")],
                          capture_output=True, text=True)
    assert proc.returncode == 2
    assert "REFUSING" in proc.stderr
    assert "scan clean" not in proc.stdout


def test_scan_skips_lines_that_carry_the_allow_marker_and_says_so(tmp_path):
    proc = _scan(tmp_path, "HF_TOKEN=hf_" + "Q" * 30 + "  # scan:allow\n")   # scan:allow
    assert proc.returncode == 0, proc.stdout + proc.stderr
    # An allow is never silent: the skipped line is echoed so a reader of the commit
    # output sees exactly what was waved through.
    assert "skipping 1 line(s) marked scan:allow" in proc.stderr
    assert "skipped: HF_TOKEN=hf_" in proc.stderr


def test_scanner_can_stage_itself(tmp_path):
    """The script and its tests contain the shapes they look for. With the per-line
    marker they must pass; without it the scanner would refuse its own commit."""
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x"}
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, env=env)
    for src in (SCAN, ROOT / "tests" / "test_part3.py"):
        (tmp_path / src.name).write_text(src.read_text())
        subprocess.run(["git", "-C", str(tmp_path), "add", src.name], check=True, env=env)
    proc = subprocess.run(["bash", str(SCAN)], cwd=tmp_path, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stdout + proc.stderr


# --- startup phases ---------------------------------------------------------------------

COLD_LOG = """INFO 12-20 Starting to load model meta-llama/Llama-3.1-8B-Instruct...
INFO 12-20 Loading weights took 41.37 seconds
INFO 12-20 Model loading took 14.99 GiB memory and 43.102341 seconds
INFO 12-20 Using cache directory: /cache/vllm/torch_compile_cache/abc for vLLM's torch.compile
INFO 12-20 Dynamo bytecode transform time: 9.81 s
INFO 12-20 Cache the graph of compile range (1, 2048) for later use
INFO 12-20 Compiling a graph for compile range (1, 2048) takes 31.20 s
INFO 12-20 Capturing CUDA graphs
INFO 12-20 Graph capturing finished in 22 secs, took 0.61 GiB
INFO 12-20 Available KV cache memory: 25.31 GiB
INFO 12-20 init engine (profile, create kv cache, warmup model) took 78.44 s
"""
WARM_LOG = COLD_LOG.replace(
    "INFO 12-20 Cache the graph of compile range (1, 2048) for later use\n"
    "INFO 12-20 Compiling a graph for compile range (1, 2048) takes 31.20 s\n",
    "INFO 12-20 Directly load the compiled graph(s) for compile range (1, 2048) from the cache, took 2.113 s\n")


def test_startup_phases_cold_start_is_a_cache_miss():
    ph = sl.startup_phases(COLD_LOG)
    assert ph["weights_load_s"] == 41.37
    assert ph["model_load_s"] == 43.102341 and ph["model_load_gib"] == 14.99
    assert ph["dynamo_transform_s"] == 9.81
    assert ph["compile_s"] == 31.2
    assert ph["graph_capture_s"] == 22.0 and ph["graph_capture_gib"] == 0.61
    assert ph["engine_init_s"] == 78.44
    assert ph["kv_available_gib"] == 25.31
    assert ph["compile_cache"] == "miss"
    assert len(ph["lines"]) == 7, "every matched timing line is kept verbatim"


def test_startup_phases_warm_start_is_a_cache_hit():
    ph = sl.startup_phases(WARM_LOG)
    assert "compile_s" not in ph
    assert ph["compile_cache_load_s"] == 2.113
    assert ph["compile_cache"] == "hit"


def test_startup_phases_absent_log_is_unknown_not_zero():
    ph = sl.startup_phases("nothing relevant here\n")
    assert ph == {"lines": [], "compile_cache": "unknown"}


def test_ledger_is_excluded_from_the_image_and_the_clean_check():
    """The runner writes the ledger; it must not ship or dirty the tree the next session
    needs. The first smoke attempt refused on its own download's ledger row."""
    src = (ROOT / "deploy" / "modal_vllm.py").read_text()
    assert '"*.md"' in src, "the ledger (and every write-up) must be out of the image via *.md"
    assert ':(exclude){LEDGER_REL}' in src, "clean check does not exclude the ledger"


def test_clean_check_ignores_only_the_ledger(tmp_path):
    """Run the same git invocation the entrypoint uses, in a scratch repo."""
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x"}
    g = lambda *a: subprocess.run(["git", "-C", str(tmp_path), *a], check=True, env=env,
                                  capture_output=True, text=True).stdout
    g("init", "-q")
    (tmp_path / "benchmark").mkdir()
    (tmp_path / "benchmark" / "part3-budget.md").write_text("| a |\n")
    (tmp_path / "code.py").write_text("x = 1\n")
    g("add", "-A"); g("commit", "-q", "-m", "base")
    (tmp_path / "benchmark" / "part3-budget.md").write_text("| a |\n| b |\n")
    excl = ":(exclude)benchmark/part3-budget.md"
    assert g("status", "--porcelain", "--", ".", excl) == "", "a ledger edit must not count"
    (tmp_path / "code.py").write_text("x = 2\n")
    assert "code.py" in g("status", "--porcelain", "--", ".", excl), "code edits must"


# --- Checkpoint 3 changes ---------------------------------------------------------------

def test_run_text_is_tracked_snapshots_and_strays_are_not(tmp_path):
    """Uses the repo's real .gitignore in a scratch repo. Text of every run-* directory and
    run-*.txt transcript is tracked; prometheus-snapshot/ inside a run, and anything not
    named run-*, stays ignored. `benchmark/out/` would block all the negations."""
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x"}
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, env=env)
    (tmp_path / ".gitignore").write_text((ROOT / ".gitignore").read_text())
    out = tmp_path / "benchmark" / "out"
    for d in ("run-part3-smoke-1", "run-fallback-1"):
        (out / d).mkdir(parents=True)
        (out / d / "facts.txt").write_text("x\n")
    (out / "run-fallback-1" / "prometheus-snapshot" / "01ABC").mkdir(parents=True)
    (out / "run-fallback-1" / "prometheus-snapshot" / "01ABC" / "index").write_bytes(b"\x00")
    (out / "run-1-20261114-1.txt").write_text("transcript\n")
    (out / "orphaned-1").mkdir(); (out / "orphaned-1" / "x").write_text("x\n")
    (out / ".last-exported").write_text("run-1\n")
    status = subprocess.run(["git", "-C", str(tmp_path), "status", "--porcelain", "-uall"],
                            capture_output=True, text=True, env=env).stdout
    assert "benchmark/out/run-part3-smoke-1/facts.txt" in status
    assert "benchmark/out/run-fallback-1/facts.txt" in status
    assert "benchmark/out/run-1-20261114-1.txt" in status
    assert "prometheus-snapshot" not in status
    assert "orphaned-1" not in status and ".last-exported" not in status


def test_image_excludes_writeups_predictions_and_ledger_but_clean_check_keeps_writeups():
    src = (ROOT / "deploy" / "modal_vllm.py").read_text()
    for pat in ('"*.md"', '"predictions"', '"out"'):
        assert pat in src, f"{pat} missing from the benchmark/ image ignore list"
    assert ':(exclude){LEDGER_REL}' in src
    assert ':(exclude)benchmark/NOTES.md' not in src, "NOTES must stay in the clean check"


def test_clean_check_runs_at_import_when_local_and_not_under_main():
    src = (ROOT / "deploy" / "modal_vllm.py").read_text()
    guard = 'if modal.is_local() and __name__ != "__main__":\n    _require_clean_commit()'
    assert guard in src
    # and it sits before the __main__ block, i.e. at module import
    assert src.index(guard) < src.index('if __name__ == "__main__":')


def test_calibration_passes_the_local_snapshot_as_tokenizer(monkeypatch, tmp_path):
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        class P: returncode = 0; stdout = ""; stderr = ""
        return P()

    monkeypatch.setattr(sl.subprocess, "run", fake_run)
    sl.run_calibration(tmp_path, 8, 4, 83)
    cmd = seen["cmd"]
    i = cmd.index("--tokenizer")
    assert cmd[i + 1] == str(sl.snapshot_path())
    assert cmd[i + 1].endswith(sl.MODEL_SHA)
    assert "--ignore-eos" not in cmd


def test_smoke_plan_now_requires_calibration_to_exit_zero(tmp_path):
    descs = [d for d, *_ in sl.expectations_for(tmp_path, sl.PLANS["smoke"])]
    assert "calibration exited 0" in descs
    assert "model implementation was recorded" in descs


def test_model_impl_lines_capture_the_registry_decision():
    log = ("(APIServer pid=17) INFO [model.py:788] Resolved architecture: LlamaForCausalLM\n"
           "(EngineCore pid=63) INFO [base.py:189] Using Transformers modeling backend.\n"
           "(EngineCore pid=63) INFO [utils.py:415] Backends selected for TransformersForCausalLM (...)\n"
           "unrelated\n")
    lines = sl.model_impl_lines(log)
    assert len(lines) == 3 and "Transformers modeling backend" in lines[1]


def test_session_applies_the_artifact_rule_and_no_longer_gzips_in_place():
    src = (ROOT / "deploy" / "session_lib.py").read_text()
    body = src[src.index("def run_session"):]
    assert "check_artifacts.py" in body
    assert "gzip_file(stream)" not in body, "in-place gzip makes a committed binary"
    descs = [d for d, *_ in sl.expectations_for(Path("/x"), sl.PLANS["smoke"])]
    assert "artifact rule applied" in descs


def test_gzip_roundtrip_through_replay_materialize(tmp_path):
    sys.path.insert(0, str(ROOT / "benchmark"))
    import replay_metrics as rm
    s = sl.OpenMetricsStream(tmp_path / "metrics" / "vllm.openmetrics")
    s.append(TEXT, 1.0); s.finish()
    gz = sl.gzip_file(tmp_path / "metrics" / "vllm.openmetrics")
    assert gz.name == "vllm.openmetrics.gz" and not (tmp_path / "metrics" / "vllm.openmetrics").exists()
    plain = rm.materialize(gz, tmp_path / "work")
    assert plain.name == "vllm.openmetrics"
    assert plain.read_text().endswith("# EOF\n")
    # a plain stream passes through untouched
    assert rm.materialize(plain, tmp_path / "work2") == plain


def test_loader_falls_back_to_chunk_counts_when_usage_is_absent(tmp_path):
    """The gateway path drops the usage chunk (NOTES). The report must still carry output
    tokens, and must say they came from chunks, not usage."""
    import http.server
    import threading

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a): pass

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(n)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("X-Routed-Backend", "openai")
            self.end_headers()
            for tok in ("a", "b", "c"):
                self.wfile.write(f'data: {json.dumps({"choices":[{"delta":{"content":tok}}]})}\n\n'.encode())
            # finish chunk, no usage chunk at all -- what the gateway sends today
            self.wfile.write(f'data: {json.dumps({"choices":[{"delta":{},"finish_reason":"stop"}]})}\n\n'.encode())
            self.wfile.write(b"data: [DONE]\n\n")

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        proc = subprocess.run([sys.executable, str(ROOT / "benchmark" / "part3_load.py"),
                               "--base-url", f"http://127.0.0.1:{srv.server_port}",
                               "--path-label", "gateway", "--model", "m", "-n", "2", "-c", "1",
                               "--max-tokens", "3", "--label", "t", "--out", str(tmp_path)],
                              capture_output=True, text=True, timeout=60)
    finally:
        srv.shutdown()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    report = (tmp_path / "report.txt").read_text()
    assert "tokens_source=chunks" in report
    assert "usage_present=0" in report
    assert "output_tokens_total=6" in report
    assert "hit_max_tokens=2" in report, "3 chunks against max_tokens=3 counts as hitting it"


# --- per-cell vLLM counter deltas ---------------------------------------------------------

SCRAPE_BEFORE = """# TYPE vllm:generation_tokens counter
vllm:generation_tokens_total{engine="0",model_name="m"} 1026.0
vllm:request_success_total{engine="0",finished_reason="length",model_name="m"} 6.0
vllm:request_success_total{engine="0",finished_reason="stop",model_name="m"} 0.0
vllm:prefix_cache_hits_total{engine="0"} 10.0
vllm:prefix_cache_queries_total{engine="0"} 100.0
vllm:num_preemptions_total{engine="0"} 0.0
vllm:generation_tokens_created{engine="0"} 1.7e9
"""
SCRAPE_AFTER = (SCRAPE_BEFORE.replace("1026.0", "2306.0")
                .replace('"length",model_name="m"} 6.0', '"length",model_name="m"} 11.0')
                .replace('queries_total{engine="0"} 100.0', 'queries_total{engine="0"} 1000.0'))


def test_counter_deltas_difference_only_the_listed_counters_and_split_finished_reason():
    d = sl.counter_deltas(SCRAPE_BEFORE, SCRAPE_AFTER)
    assert d["vllm:generation_tokens_total"] == 1280.0
    assert d["vllm:request_success_total{finished_reason=length}"] == 5.0
    assert d["vllm:request_success_total{finished_reason=stop}"] == 0.0
    assert d["vllm:prefix_cache_queries_total"] == 900.0
    assert not any("_created" in k for k in d), "_created gauges are not counters we track"


def test_counter_deltas_on_the_real_smoke_scrapes():
    """The engine's own count for the smoke's two cells: 5 x 256 each, exactly."""
    raw = ROOT / "benchmark" / "out" / "run-part3-smoke-20261219-222257" / "metrics" / "raw"
    if not raw.is_dir():
        pytest.skip("smoke run directory not present")
    for cell in ("rep1-direct-c1", "rep1-gateway-c1"):
        d = sl.counter_deltas((raw / f"vllm-{cell}-before.prom").read_text(),
                              (raw / f"vllm-{cell}-after.prom").read_text())
        assert d["vllm:generation_tokens_total"] == 1280.0, (cell, d)
        assert d["vllm:request_success_total{finished_reason=length}"] == 5.0
        assert d.get("vllm:request_success_total{finished_reason=abort}", 0.0) == 0.0


def test_write_cell_delta_includes_the_loader_crosscheck(tmp_path):
    raw = tmp_path / "raw"; raw.mkdir()
    (raw / "vllm-c-before.prom").write_text(SCRAPE_BEFORE)
    (raw / "vllm-c-after.prom").write_text(SCRAPE_AFTER)
    cell = tmp_path / "cell"; cell.mkdir()
    (cell / "report.txt").write_text("output_tokens_total=1280\nchunk_tokens_total=1278\n")
    sl.write_cell_delta(cell, raw, "c", cell / "report.txt")
    body = (cell / "vllm-delta.txt").read_text()
    assert "generation_tokens_total=1280" in body
    assert "request_success_total_finished_reason_length=5" in body
    assert "crosscheck_loader_output_tokens_total=1280" in body
    assert "crosscheck_loader_chunk_tokens_total=1278" in body


def test_model_impl_auto_is_explicit_and_checked(tmp_path):
    assert "--model-impl auto" in " ".join(sl.vllm_argv())
    descs = [d for d, *_ in sl.expectations_for(tmp_path, sl.PLANS["smoke"])]
    assert "Llama served through the Transformers modeling backend" in descs
    assert any("vLLM generation-token delta recorded" in d for d in descs)


# --- local directory structure must not be committed ------------------------------------

@pytest.mark.parametrize("leak", [
    "run dir: /Users/someone/work/proj/benchmark/out/run-x",       # scan:allow
    "model store at /home/alice/.ollama/models/blobs",             # scan:allow
])
def test_scan_refuses_home_directory_paths(tmp_path, leak):
    proc = _scan(tmp_path, leak + "\n")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "REFUSING" in proc.stderr


def test_scan_refuses_this_machines_hostname_and_parent_folders(tmp_path):
    """Derived the same way the script derives them, so the test holds on any machine and
    the real values stay out of this file."""
    import socket
    host = subprocess.run(["hostname", "-s"], capture_output=True, text=True).stdout.strip() \
        or socket.gethostname().split(".")[0]
    proc = _scan(tmp_path, f"copied from {host} at noon\n")
    assert proc.returncode == 1, f"hostname {host!r} was not refused: {proc.stdout}{proc.stderr}"
    home = Path.home().resolve()
    try:
        parents = ROOT.resolve().relative_to(home).parts[:-1]
    except ValueError:
        pytest.skip("repo is not under $HOME; parent-folder rule derives nothing")
    if parents:
        proc = _scan(tmp_path, f"see /{parents[0]}/something/else\n")
        assert proc.returncode == 1, "a parent folder name as a path segment must be refused"


def test_scan_still_passes_ordinary_repo_relative_paths(tmp_path):
    proc = _scan(tmp_path, "run dir: benchmark/out/run-part3-smoke-1\nsee deploy/session_lib.py\n")
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_session_commits_the_compile_cache_volume():
    src = (ROOT / "deploy" / "modal_vllm.py").read_text()
    assert "on_ready=vllm_volume.commit" in src, "cache must be committed when vLLM is ready"
    assert src.count("vllm_volume.commit()") >= 1
    import inspect
    assert "on_ready" in inspect.signature(sl.run_session).parameters


def test_baseline_requires_committed_predictions_and_records_their_commit(tmp_path):
    assert sl.PREDICTION_FILES == {"baseline": "benchmark/predictions/part3-baseline.md"}
    descs = [d for d, *_ in sl.expectations_for(tmp_path, sl.PLANS["baseline"])]
    assert "predictions were committed before the run" in descs
    smoke = [d for d, *_ in sl.expectations_for(tmp_path, sl.PLANS["smoke"])]
    assert "predictions were committed before the run" not in smoke
    src = (ROOT / "deploy" / "modal_vllm.py").read_text()
    assert "_predictions_for(plan)" in src and "never been committed" in src


def test_operator_note_reaches_conditions_and_facts():
    import inspect
    assert "note" in inspect.signature(sl.run_session).parameters
    src = (ROOT / "deploy" / "session_lib.py").read_text()
    assert '"note": note' in src and 'facts.put("operator_note", note)' in src
    entry = (ROOT / "deploy" / "modal_vllm.py").read_text()
    assert "_predictions_for(plan), note)" in entry and "note: str" in entry
