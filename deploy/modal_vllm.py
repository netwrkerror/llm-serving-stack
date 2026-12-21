"""
Part 3: vLLM 0.35.0 on a Modal L40S, behind the same gateway, in one container.

  python deploy/modal_vllm.py --plan smoke                  # estimate, ceiling, remaining; NO Modal contact
  modal run deploy/modal_vllm.py --plan download            # weights to the cache Volume (CPU only)
  modal run deploy/modal_vllm.py --plan smoke               # 10-minute ceiling
  modal run deploy/modal_vllm.py --plan baseline            # 45-minute ceiling

`modal run` builds every image the app references as soon as the app starts, even if no
function is called -- so there is no such thing as a free `modal run`. The estimate path
is plain `python`, which imports this file and never starts the app.

Design decisions this file implements (see the Part 3 prompt):
  1. vLLM, the gateway and the load generator share one container and talk over
     127.0.0.1. Nothing runs on the laptop but `modal run` and the pull-back.
  2. A session is one scripted `modal run`; the function `timeout` is the spend ceiling.
     Ephemeral apps stop when the local process exits (modal.com/docs/guide/apps), so
     nothing is left running. No `modal deploy` anywhere in this file.
  3. The container's code is a commit: this refuses to run from a dirty tree and records
     the commit hash in the run's conditions. No `git clone` inside the container.
  4. Two virtualenvs: vLLM 0.35.0 needs fastapi>=0.133, starlette>=1.0.1, pydantic>=2.12
     and opentelemetry>=1.45.1; the gateway pins fastapi 0.115.0, starlette 0.38.6,
     pydantic 2.9.2, opentelemetry 1.27.0, and the starlette pin is load-bearing for
     Part 2's disconnect results. So the gateway gets /opt/gateway.

Credentials: the Modal token lives in ~/.modal.toml; the Hugging Face token is the Modal
Secret `huggingface-secret` exposing HF_TOKEN. Neither is written anywhere by this file.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import modal

# session_lib lives beside this file on the laptop (deploy/) and at /repo/deploy in the
# image. Modal mounts the entrypoint itself at /root/modal_vllm.py, so Path(__file__) is
# the wrong place to look inside the container -- the first download session failed on
# exactly that import. Search both; fail loudly if neither has it.
HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
for _cand in (HERE, Path("/repo/deploy")):
    if (_cand / "session_lib.py").is_file():
        sys.path.insert(0, str(_cand))
        break
else:
    raise ImportError(f"session_lib.py not found beside {__file__} or in /repo/deploy")
from session_lib import PLANS, Rates, ceiling_usd  # noqa: E402

APP_NAME = "llm-serving-part3"
app = modal.App(APP_NAME)

# ----------------------------------------------------------------------------------------
# Reservations. cpu/memory are your decision 4; they are also part of the ceiling.
# ----------------------------------------------------------------------------------------
SESSION_CPU = 8.0
SESSION_MEM_MIB = 32768
DOWNLOAD_CPU = 2.0
DOWNLOAD_MEM_MIB = 8192
DOWNLOAD_TIMEOUT_S = 1800

RATES = Rates()
LEDGER = REPO_ROOT / "benchmark" / "part3-budget.md"
LEDGER_REL = "benchmark/part3-budget.md"
PART3_CAP_USD = 40.0

# ----------------------------------------------------------------------------------------
# Volumes and the Secret
# ----------------------------------------------------------------------------------------
# modal.Volume.from_name(name, create_if_missing=True): modal.com/docs/guide/volumes.
hf_volume = modal.Volume.from_name("huggingface-cache", create_if_missing=True)
vllm_volume = modal.Volume.from_name("vllm-cache", create_if_missing=True)
runs_volume = modal.Volume.from_name("llm-serving-runs", create_if_missing=True)
VOLUMES = {"/cache/hf": hf_volume, "/cache/vllm": vllm_volume, "/runs": runs_volume}

# required_keys makes a secret that lacks HF_TOKEN fail at function start, not at the
# gated download. HF_TOKEN is the current variable name; HUGGING_FACE_HUB_TOKEN is
# deprecated (huggingface_hub docs, environment_variables).
hf_secret = modal.Secret.from_name("huggingface-secret", required_keys=["HF_TOKEN"])

# ----------------------------------------------------------------------------------------
# Image
# ----------------------------------------------------------------------------------------
# Python 3.12: the vLLM wheel is cp38-abi3 for >=3.11,<3.15; torch 2.14.0 has a cp312
# wheel; pydantic-core 2.23.4 (the gateway's pydantic 2.9.2) has cp312 and no cp314.
#
# add_local_dir(copy=True) bakes the files into a layer, which the 1.7.0 docstring says
# "is required if you want to run additional build steps after this one" -- the gateway
# venv is built from the copied requirements file. `ignore` keeps benchmark/out out.
image = (
    modal.Image.debian_slim(python_version="3.12")
    .pip_install(f"vllm==0.35.0")
    .env({
        # huggingface_hub reads HF_HUB_CACHE; default is ~/.cache/huggingface/hub.
        "HF_HUB_CACHE": "/cache/hf/hub",
        # vLLM's compile/kernel cache root (vllm/envs.py:34), default ~/.cache/vllm.
        "VLLM_CACHE_ROOT": "/cache/vllm",
        "HF_XET_HIGH_PERFORMANCE": "1",
        "PYTHONUNBUFFERED": "1",
    })
    .add_local_dir(REPO_ROOT / "gateway", "/repo/gateway", copy=True, ignore=["__pycache__"])
    .run_commands(
        "python -m venv /opt/gateway",
        "/opt/gateway/bin/pip install --no-cache-dir -r /repo/gateway/requirements.txt",
    )
    # The ledger is written by the local entrypoint after every session and read by
    # nothing in the container; shipping it would rebuild this layer on every run and
    # make the runner dirty the tree it requires to be clean. The first smoke attempt
    # refused on exactly that.
    # Nothing in the container reads the write-ups, the predictions or the ledger; shipping
    # them would rebuild this layer on every edit. The clean-tree check still covers NOTES,
    # RESULTS and predictions -- they are written by a person and must be committed -- and
    # excludes only the ledger, which the runner itself writes.
    .add_local_dir(REPO_ROOT / "benchmark", "/repo/benchmark", copy=True,
                   ignore=["out", "out/**", "__pycache__", "**/__pycache__", "*.pyc", "**/*.pyc",
                           "*.md", "**/*.md", "predictions", "predictions/**"])
    .add_local_dir(REPO_ROOT / "deploy", "/repo/deploy", copy=True, ignore=["__pycache__"])
)


# ----------------------------------------------------------------------------------------
# Weights, CPU only
# ----------------------------------------------------------------------------------------
@app.function(image=image, cpu=DOWNLOAD_CPU, memory=DOWNLOAD_MEM_MIB,
              timeout=DOWNLOAD_TIMEOUT_S, volumes={"/cache/hf": hf_volume},
              secrets=[hf_secret])
def download_weights() -> dict:
    """Download the pinned revision into the Hugging Face cache Volume. No GPU."""
    import time

    from huggingface_hub import snapshot_download

    sys.path.insert(0, "/repo/deploy")
    from session_lib import HF_CACHE, MODEL_REPO, MODEL_SHA

    t0 = time.monotonic()
    # original/* is the 16 GB of consolidated .pth checkpoints vLLM never reads.
    path = snapshot_download(MODEL_REPO, revision=MODEL_SHA, cache_dir=str(HF_CACHE),
                             ignore_patterns=["original/*"])
    assert Path(path).name == MODEL_SHA, f"snapshot dir {path} is not the pinned SHA"
    size = sum(p.stat().st_size for p in Path(path).rglob("*") if p.is_file())
    hf_volume.commit()
    return {"snapshot": path, "bytes": size, "elapsed_s": round(time.monotonic() - t0, 1)}


# ----------------------------------------------------------------------------------------
# GPU sessions: one function per plan, because `timeout` is a decorator constant and the
# timeout *is* the ceiling.
# ----------------------------------------------------------------------------------------
def _session_body(plan_name: str, commit: str, ceiling: float,
                  predictions: dict | None = None, note: str = "") -> dict:
    sys.path.insert(0, "/repo/deploy")
    from session_lib import PLANS as _PLANS, Rates as _Rates, run_session

    plan = _PLANS[plan_name]
    result = run_session(plan_name=plan_name, commit=commit, rates=_Rates(**RATES.__dict__),
                         timeout_s=plan.timeout_s, ceiling=ceiling,
                         cpu_cores=SESSION_CPU, mem_mib=SESSION_MEM_MIB,
                         on_ready=vllm_volume.commit, predictions=predictions, note=note)
    # Make the run directory -- and the compile cache -- visible outside the container.
    # Both smokes missed the compile cache because only runs_volume was committed: the
    # Volume kept the two files vLLM writes early and lost vllm_compile_cache.py and
    # inductor_cache/, which are written when compilation ends.
    vllm_volume.commit()
    runs_volume.commit()
    return result


SESSIONS: dict[str, modal.Function] = {}
for _name, _plan in PLANS.items():
    SESSIONS[_name] = app.function(
        image=image,
        gpu="L40S",                       # modal.com/docs/guide/gpu
        cpu=SESSION_CPU,                  # physical cores (modal.com/docs/guide/resources)
        memory=SESSION_MEM_MIB,           # MiB
        timeout=_plan.timeout_s,          # seconds; the spend ceiling
        volumes=VOLUMES,
        secrets=[hf_secret],
        name=f"session_{_name}",
    )(_session_body)


# ----------------------------------------------------------------------------------------
# Budget ledger
# ----------------------------------------------------------------------------------------
_ROW = re.compile(r"^\|\s*(\d{4}-\d{2}-\d{2})\s*\|\s*([^|]+?)\s*\|\s*([^|]*?)\s*\|\s*\$?([\d.]+)\s*\|"
                  r"\s*\$?([\d.]+)\s*\|\s*\$?([\d.]*)\s*\|")


def ledger_remaining(path: Path = LEDGER, cap: float = PART3_CAP_USD) -> float:
    """Cap minus the sum of each row's actual cost where filled, else its ceiling.

    Reserving the ceiling until the dashboard figure is written in keeps the refusal
    check conservative: a session that has not been reconciled counts at its maximum.
    """
    spent = 0.0
    if path.is_file():
        for line in path.read_text().splitlines():
            m = _ROW.match(line)
            if not m:
                continue
            _date, _session, _purpose, _estimate, ceiling, actual = m.groups()
            spent += float(actual) if actual else float(ceiling)
    return round(cap - spent, 2)


def ledger_append(path: Path, date: str, session: str, purpose: str, estimate: float,
                  ceiling: float, remaining_after: float) -> None:
    row = (f"| {date} | {session} | {purpose} | ${estimate:.2f} | ${ceiling:.2f} | "
           f" | ${remaining_after:.2f} |\n")
    with path.open("a") as f:
        f.write(row)


# ----------------------------------------------------------------------------------------
# Local entrypoint: estimate, refuse, confirm, run, pull back, record.
# ----------------------------------------------------------------------------------------
def _git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=REPO_ROOT, capture_output=True, text=True,
                          check=True).stdout.strip()


def _estimate_usd(plan_name: str) -> float:
    """A rough expected cost: the ceiling scaled by how much of the timeout we expect to
    use. Smoke ~70% (startup dominates), baseline ~60%. The ceiling is the number that
    matters for the refusal; the estimate is for the ledger's first column."""
    plan = PLANS[plan_name]
    c = ceiling_usd(plan.timeout_s, SESSION_CPU, SESSION_MEM_MIB, RATES)
    return round(c * {"smoke": 0.7, "baseline": 0.6}.get(plan_name, 0.7), 2)


def _predictions_for(plan: str) -> dict | None:
    """The prediction file for a plan and the commit that last touched it.

    Refuses if the plan needs predictions and the file is missing or was never committed.
    Uncommitted edits are already refused by the clean-tree check, which covers this file.
    """
    from session_lib import PREDICTION_FILES
    rel = PREDICTION_FILES.get(plan)
    if not rel:
        return None
    if not (REPO_ROOT / rel).is_file():
        raise SystemExit(f"REFUSING: {plan} needs {rel}; write and commit predictions first")
    sha = _git("log", "-1", "--format=%h", "--", rel)
    if not sha:
        raise SystemExit(f"REFUSING: {rel} exists but has never been committed")
    return {"path": rel, "commit": sha}


def _plan_costs(plan: str) -> tuple[float, float]:
    """(estimate, ceiling) in USD for a plan name, or exit on an unknown plan."""
    if plan == "download":
        ceiling = ceiling_usd(DOWNLOAD_TIMEOUT_S, DOWNLOAD_CPU, DOWNLOAD_MEM_MIB, RATES, gpu=False)
        return round(ceiling * 0.5, 2), ceiling
    if plan in PLANS:
        return _estimate_usd(plan), ceiling_usd(PLANS[plan].timeout_s, SESSION_CPU, SESSION_MEM_MIB, RATES)
    raise SystemExit(f"unknown plan {plan!r}; one of download, {', '.join(PLANS)}")


def _print_budget(plan: str) -> tuple[float, float, float]:
    """Print estimate, ceiling and remaining; exit if the ceiling is not affordable."""
    estimate, ceiling = _plan_costs(plan)
    remaining = ledger_remaining()
    print(f"plan:       {plan}")
    print(f"rates:      L40S ${RATES.gpu_l40s_per_s}/s, CPU ${RATES.cpu_per_core_s}/core/s, "
          f"mem ${RATES.mem_per_gib_s}/GiB/s  (read {RATES.read_on}, {RATES.source})")
    if plan != "download":
        p = PLANS[plan]
        print(f"reserve:    gpu=L40S cpu={SESSION_CPU} memory={SESSION_MEM_MIB} MiB "
              f"timeout={p.timeout_s}s")
    else:
        print(f"reserve:    cpu={DOWNLOAD_CPU} memory={DOWNLOAD_MEM_MIB} MiB "
              f"timeout={DOWNLOAD_TIMEOUT_S}s, no GPU")
    print(f"estimate:   ${estimate:.2f}")
    print(f"ceiling:    ${ceiling:.2f}   (timeout x reserved rates)")
    print(f"remaining:  ${remaining:.2f} of ${PART3_CAP_USD:.2f}  (benchmark/part3-budget.md)")
    if ceiling > remaining:
        raise SystemExit(f"REFUSING: ceiling ${ceiling:.2f} exceeds remaining ${remaining:.2f}")
    return estimate, ceiling, remaining


def _require_clean_commit() -> str:
    """Everything that ships into the container must be committed.

    The ledger is the one exception: the runner itself appends to it after each session
    and it is excluded from the image, so a pending ledger row is not uncommitted code.
    """
    dirty = _git("status", "--porcelain", "--", ".", f":(exclude){LEDGER_REL}")
    if dirty:
        raise SystemExit("REFUSING: working tree is not clean; commit first.\n" + dirty)
    commit = _git("rev-parse", "--short=12", "HEAD")
    print(f"commit:     {commit}")
    return commit


@app.local_entrypoint()
def main(plan: str = "smoke", yes: bool = False, note: str = "") -> None:
    """The spending path. For a no-contact estimate use:  python deploy/modal_vllm.py --plan X

    `modal run` builds every image the app references as soon as the app starts, so a
    dry run through this entrypoint is not free of side effects -- the first one built
    the vLLM image. The __main__ block below never imports anything that talks to Modal.
    """
    today = subprocess.run(["date", "+%Y-%m-%d"], capture_output=True, text=True).stdout.strip()
    estimate, ceiling, remaining = _print_budget(plan)
    commit = _require_clean_commit()
    pred = _predictions_for(plan)
    if pred:
        print(f"predictions: {pred['path']} @ {pred['commit']}")
    if not yes:
        answer = input("Proceed? [y/N] ").strip().lower()
        if answer != "y":
            print("aborted.")
            return
    if plan == "download":
        result = download_weights.remote()
        print(json.dumps(result, indent=2))
        ledger_append(LEDGER, today, "download", "weights to Volume (CPU)", estimate, ceiling,
                      round(remaining - ceiling, 2))
        print("ledger row appended; fill `actual` from the Modal dashboard.")
        return

    result = SESSIONS[plan].remote(plan, commit, ceiling, _predictions_for(plan), note)
    print(json.dumps(result, indent=2))
    run_id = result["run_id"]

    # Pull back, then check the count against the run's own manifest.
    dest = REPO_ROOT / "benchmark" / "out" / run_id
    dest.mkdir(parents=True, exist_ok=True)
    print(f"pulling {run_id} -> {dest}")
    subprocess.run(["modal", "volume", "get", "--force", "llm-serving-runs", run_id,
                    str(dest.parent)], check=True)
    got = sum(1 for p in dest.rglob("*") if p.is_file())
    manifest = json.loads((dest / "manifest.json").read_text())
    ok = got == manifest["file_count"]        # manifest is written last and counts itself
    print(f"pulled {got} files; manifest says {manifest['file_count']} -> "
          f"{'OK' if ok else 'MISMATCH'}")
    if not ok:
        raise SystemExit("pull-back incomplete; do not trust this run directory yet")
    # The session runs in a container that knows nothing about this machine, so there is
    # nothing for it to redact and its manifest, hashes and VALID marker are written over
    # final content. This verifies that, without modifying the run: any local value in a
    # pulled file stops here rather than at the pre-commit scan.
    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    import redact_runs
    hits = redact_runs.scan_dir(dest, redact_runs.build_rules(redact_runs.local_values(REPO_ROOT)),
                                apply=False)
    if hits:
        raise SystemExit(f"REFUSING: local values found in pulled run files: {sorted(hits)}")
    print("local-structure check on the pulled run: clean")
    for marker in ("VALID", "INVALID"):
        if (dest / marker).is_file():
            print(f"run is {marker}: {(dest / marker).read_text().strip()}")

    ledger_append(LEDGER, today, plan, f"{run_id}", estimate, ceiling,
                  round(remaining - ceiling, 2))
    print("ledger row appended; fill `actual` from the Modal dashboard, then run "
          "`modal app list` and confirm nothing from this project is running.")


# `modal run` imports this module on the laptop before it starts the app, and starting the
# app is what rebuilds changed image layers. Checking the tree here, at import, refuses a
# dirty tree before any layer is rebuilt -- the entrypoint body runs too late for that
# (the first smoke attempt rebuilt a layer and then refused). In the container
# modal.is_local() is False; under `python deploy/modal_vllm.py` the estimate prints first
# and the check runs afterwards from __main__.
if modal.is_local() and __name__ != "__main__":
    _require_clean_commit()


if __name__ == "__main__":
    # No-contact dry run: estimate, ceiling, remaining, and the clean-tree check, with no
    # app start and therefore no image build. `modal run` is only for spending.
    import argparse
    ap = argparse.ArgumentParser(description="Part 3 budget dry run (no Modal contact)")
    ap.add_argument("--plan", default="smoke")
    a = ap.parse_args()
    _print_budget(a.plan)
    try:
        _require_clean_commit()
    except SystemExit as exc:
        print(exc)
    print("dry run: nothing started, nothing charged.")
