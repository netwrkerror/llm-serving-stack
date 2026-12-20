#!/usr/bin/env bash
#
# The first-byte budget under overload: what does it cost when nothing is broken?
#
#   ./benchmark/run_first_byte_budget.sh
#   QUICK=1 ./benchmark/run_first_byte_budget.sh      # tiny samples, smoke only
#
# This is the overload case, and it runs first because it is what decides the guidance
# for choosing a budget. The question is not "does the mechanism fire" -- the unit tests
# answer that -- but "what happens when a healthy backend is simply busy".
#
# One Ollama at OLLAMA_NUM_PARALLEL=1, a second Ollama behind it in the chain, and the
# at-capacity scenario (n=24, c=4, streaming). Two arms over the same load:
#
#   control  no budget configured. Records each request's post-slot first-byte wait and
#            its outcome, which is the only way to answer "would it have succeeded".
#   budget   GATEWAY_TIER_FAST_FIRST_BYTE_BUDGET set *below* the measured at-capacity
#            first-byte time, which is the mistake an operator makes by reading an idle
#            number off a dashboard.
#
# Nothing is destroyed. Writes:
#
#   benchmark/out/run-first-byte-budget-<timestamp>/
#       transcript.txt          everything printed below
#       control/report.txt      per-request table, the unbounded arm
#       control/samples.json    per-request records
#       budget/report.txt       the same with the budget set
#       budget/samples.json
#       control-gateway.log     gateway JSON log for the control window
#       budget-gateway.log      and for the budget window
#       budget-analysis.txt     the counterfactual: who a budget would abandon
#       ollama-primary.log      the single-slot server the budget guards
#       ollama-secondary.log    the one fallbacks land on
#       metrics-*.txt           llm_fallbacks_total around each arm
#       prometheus-snapshot/    this run's TSDB

set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
STACK_DIR="$PWD"
RUN_ID="run-first-byte-budget${LABEL:+-$LABEL}-$(date +%Y%m%d-%H%M%S)"
RUN_DIR="benchmark/out/$RUN_ID"   # repo-relative on purpose: it is printed into the transcript
mkdir -p "$RUN_DIR"
OUT="$RUN_DIR/transcript.txt"

MODEL="${MODEL:-llama3.2:1b}"
# The whole point: one slot, so requests 2..4 of each wave wait on the backend rather
# than on the gateway. A busy backend is what the budget has to be judged against.
PARALLEL=1
GATEWAY="http://localhost:8000"
PROM="http://localhost:9090"
PRIMARY_LOG="$RUN_DIR/ollama-primary.log"
SECONDARY_LOG="$RUN_DIR/ollama-secondary.log"
# Below the 2.26 s at-capacity TTFT measured in RESULTS, and above the ~0.3 s idle
# first-byte time. A budget in that gap does not detect a stalled backend; it detects a
# busy one. Deliberately the wrong value, because its cost is the finding.
BUDGET="${BUDGET:-1.0}"
C=4
# Gateway admission. The shipped 4 against Ollama's 1 is what puts the queue *inside*
# the backend, which is what makes the at-capacity first-byte figure large. SLOTS=1
# matches admission to backend parallelism and moves that queue back to the gateway,
# where the budget does not see it.
SLOTS="${SLOTS:-4}"
MAX_TOKENS="${MAX_TOKENS:-120}"
if [[ -n "${QUICK:-}" ]]; then N=6; else N="${N:-24}"; fi
LABEL="${LABEL:-}"

# shellcheck source=benchmark/lib/validity.sh
source "$STACK_DIR/benchmark/lib/validity.sh"
validity_init "$RUN_DIR"
expect "primary Ollama on Metal"                  "$PRIMARY_LOG"   "library=Metal" 1
expect "secondary Ollama on Metal"                "$SECONDARY_LOG" "library=Metal" 1
expect_absent "neither server on a CPU build"     "$PRIMARY_LOG"   "library=cpu"
expect_absent "nor the secondary"                 "$SECONDARY_LOG" "library=cpu"
expect "the primary really had one slot"          "$PRIMARY_LOG"   "OLLAMA_NUM_PARALLEL:1"
expect "the control arm ran with NO budget"       "$RUN_DIR/transcript.txt" \
       "control arm budget: unset"
expect "the budget arm ran with the budget set"   "$RUN_DIR/transcript.txt" \
       "budget arm budget: ${BUDGET}s"
# Without this the control arm's first-byte waits are missing and the counterfactual
# cannot be computed -- the failure mode that would otherwise look like "0 abandoned".
expect "the control arm logged first-byte waits"  "$RUN_DIR/control-gateway.log" \
       "first_byte_ms" "$N"
expect "both arms produced a report"              "$RUN_DIR/control/report.txt" \
       "requests  *$N"
expect "the counterfactual was computed"          "$RUN_DIR/budget-analysis.txt" \
       "would have succeeded"
# The arm is void if the gateway did not actually run at the slot count under test:
# the whole point of SLOTS=1 is where the queue sits.
expect "the gateway ran at the slot count asked for" "$RUN_DIR/transcript.txt" \
       "\"queue_slots\":$SLOTS"

die() { echo "ABORT: $*" >&2; exit 1; }
step() { echo; echo "=== $* ==="; }

PY=""
for cand in "${PYTHON:-}" "$STACK_DIR/.venv/bin/python" python3 python; do
    [[ -n "$cand" ]] || continue
    command -v "$cand" >/dev/null 2>&1 || continue
    if "$cand" -c "import sys,httpx; sys.exit(0 if sys.version_info >= (3,10) else 1)" >/dev/null 2>&1; then
        PY="$cand"; break
    fi
done
[[ -n "$PY" ]] || die "no Python >= 3.10 with httpx installed. Easiest fix: make test"

exec > >(tee "$OUT") 2>&1

echo "first-byte budget under overload | n=$N c=$C budget=${BUDGET}s max_tokens=$MAX_TOKENS"
echo "host: $(uname -m) | $(sysctl -n machdep.cpu.brand_string 2>/dev/null)"
echo "ollama: $(ollama --version 2>&1 | tr -d '\n') | python: $($PY -V 2>&1)"
echo "model=$MODEL OLLAMA_NUM_PARALLEL=$PARALLEL (one slot, deliberately)"
echo "gateway admission: GATEWAY_MAX_CONCURRENT_REQUESTS=$SLOTS"
echo "run id: $RUN_ID"
echo "git HEAD: $(git -C "$STACK_DIR" rev-parse --short HEAD 2>/dev/null || echo unknown)"
[[ -n "${QUICK:-}" ]] && echo "QUICK mode: n=$N, results are not publishable"

step "1. Rosetta guard"
ARCH="$(uname -m)"
echo "  shell arch: $ARCH"
if [[ "$ARCH" != "arm64" && "$(sysctl -n hw.optional.arm64 2>/dev/null)" == "1" ]]; then
    die "running translated: uname says $ARCH on an arm64 machine. Rosetta's ollama
  build has no Metal, so this would measure CPU-only inference."
fi

step "2. Stop the menu-bar app and any running servers"
osascript -e 'quit app "Ollama"' 2>/dev/null || true
sleep 1
pkill -f "Ollama.app" 2>/dev/null || true
pkill ollama 2>/dev/null || true
sleep 2
pgrep -f "Ollama.app" >/dev/null 2>&1 && die "the Ollama menu-bar app is still running"
echo "  clear"

step "3. Launch both Ollama servers, the primary with ONE slot"
OLLAMA_HOST=127.0.0.1:11434 OLLAMA_NUM_PARALLEL=1 nohup ollama serve > "$PRIMARY_LOG" 2>&1 &
OLLAMA_HOST=127.0.0.1:11435 OLLAMA_NUM_PARALLEL=4 nohup ollama serve > "$SECONDARY_LOG" 2>&1 &
sleep 6
for port in 11434 11435; do
    curl -fsS --max-time 5 "http://127.0.0.1:$port/api/tags" >/dev/null \
        || die "no Ollama answering on $port"
    echo "  $port up"
done

step "4. Confirm Metal and the slot count"
for log in "$PRIMARY_LOG" "$SECONDARY_LOG"; do
    APPLIED="$(grep -o "OLLAMA_NUM_PARALLEL:[0-9]*" "$log" | tail -1 || true)"
    COMPUTE="$(grep -o 'library=[A-Za-z]*' "$log" | head -1 || true)"
    echo "  $(basename "$log"): ${APPLIED:-no setting line} ${COMPUTE:-no compute line}"
    grep -q "library=cpu" <<<"$COMPUTE" && die "$log reports CPU-only inference"
done
grep -q "OLLAMA_NUM_PARALLEL:1" "$PRIMARY_LOG" || die "the primary did not get one slot"

step "5. Warm both servers"
for port in 11434 11435; do
    curl -fsS --max-time 300 "http://127.0.0.1:$port/api/generate" \
         -d "{\"model\":\"$MODEL\",\"prompt\":\"hi\",\"stream\":false}" > /dev/null \
        || die "warm-up failed on $port (is $MODEL pulled?)"
    echo "  $port warm"
done

step "6. Refuse to run if a stray server owns the gateway port"
STRAY="$(lsof -nP -iTCP:8000 -sTCP:LISTEN 2>/dev/null \
         | tail -n +2 | grep -viE "com\.docke|docker|vpnkit" || true)"
if [[ -n "$STRAY" ]]; then
    echo "$STRAY"
    die "something other than the compose gateway is listening on :8000"
fi

export GATEWAY_TIER_FAST="ollama:$MODEL,openai:$MODEL"
export GATEWAY_OLLAMA_URL="http://host.docker.internal:11434"
export GATEWAY_OPENAI_URL="http://host.docker.internal:11435/v1"

bring_up() {   # $1 = budget in seconds, or "" for none
    local budget="$1"
    cat > "$RUN_DIR/compose-override.yml" <<YML
services:
  gateway:
    environment:
      GATEWAY_TIER_FAST: "${GATEWAY_TIER_FAST}"
      GATEWAY_OLLAMA_URL: "${GATEWAY_OLLAMA_URL}"
      GATEWAY_OPENAI_URL: "${GATEWAY_OPENAI_URL}"
      GATEWAY_TIER_FAST_FIRST_BYTE_BUDGET: "${budget:-0}"
      GATEWAY_MAX_CONCURRENT_REQUESTS: "${SLOTS}"
YML
    COMPOSE=(docker compose -f docker-compose.yml -f "$RUN_DIR/compose-override.yml")
    "${COMPOSE[@]}" up -d --build 2>&1 | tail -2
    "${COMPOSE[@]}" restart gateway >/dev/null
    local i
    for i in $(seq 1 30); do
        curl -fsS --max-time 3 "$GATEWAY/health" >/dev/null 2>&1 && break
        sleep 2
        [[ $i -lt 30 ]] || die "gateway did not become reachable"
    done
    local health
    health="$(curl -fsS --max-time 5 "$GATEWAY/health")"
    echo "  health: $health"
    grep -q '"ollama": *true' <<<"$health" || die "ollama backend not healthy"
    grep -q '"openai": *true' <<<"$health" || die "secondary not healthy — no fallback target"
    curl -fsS --max-time 300 "$GATEWAY/v1/chat/completions" \
         -H 'Content-Type: application/json' \
         -d "{\"model\":\"$MODEL\",\"messages\":[{\"role\":\"user\",\"content\":\"hi\"}],\"max_tokens\":8}" \
         > /dev/null || die "warm-up through the gateway failed"
}

metrics() {
    curl -fsS --max-time 10 "$GATEWAY/metrics" \
        | grep -E "^llm_fallbacks_total|^llm_requests_total" || true
}

run_arm() {   # $1 = arm name, $2 = budget or ""
    local arm="$1" budget="$2"
    step "7.$arm  bring the stack up"
    bring_up "$budget"
    if [[ -n "$budget" ]]; then
        echo "  $arm arm budget: ${budget}s"
    else
        echo "  $arm arm budget: unset"
    fi
    metrics > "$RUN_DIR/metrics-before-$arm.txt"
    local since
    since=$(date -u +%Y-%m-%dT%H:%M:%S)

    step "8.$arm  at capacity, n=$N c=$C against a single-slot backend"
    "$PY" benchmark/fallback_load.py -n "$N" -c "$C" --max-tokens "$MAX_TOKENS" \
          --model "$MODEL" --gateway "$GATEWAY" --kill-after 0 \
          --label "$arm" --out "$RUN_DIR/$arm" \
          2>&1 | tee "$RUN_DIR/$arm-load.txt" || echo "  (loader exited non-zero)"

    metrics > "$RUN_DIR/metrics-after-$arm.txt"
    # The trailing Z matters: without it docker reads the timestamp as local time,
    # which on a UTC-7 machine is seven hours in the future, and returns no lines at
    # all. The smoke run caught this as "gateway log: 0 lines" and an expectation
    # failure on first_byte_ms, not as a silently empty counterfactual.
    docker compose logs gateway --since "${since}Z" --no-log-prefix \
        > "$RUN_DIR/$arm-gateway.log" 2>/dev/null || true
    echo "  gateway log: $(wc -l < "$RUN_DIR/$arm-gateway.log" | tr -d ' ') lines"
}

# Control first: its first-byte distribution is what the budget arm is judged against,
# and running it first means the budget arm cannot be blamed for warming the model.
run_arm control ""
run_arm budget "$BUDGET"

step "9. The counterfactual"
# --during-run: the validity marker is written after this step, by construction, so the
# gate that protects a later reader would always refuse here.
"$PY" benchmark/budget_analysis.py "$RUN_DIR" --during-run \
    || echo "  (analysis exited non-zero)"

step "10. Export this run's Prometheus data"
SNAP="$(curl -fsS -XPOST "$PROM/api/v1/admin/tsdb/snapshot" 2>/dev/null \
        | "$PY" -c 'import json,sys; print(json.load(sys.stdin)["data"]["name"])' 2>/dev/null || true)"
if [[ -n "$SNAP" ]]; then
    docker compose cp "prometheus:/prometheus/snapshots/$SNAP" \
        "$RUN_DIR/prometheus-snapshot" >/dev/null 2>&1 && echo "  exported" \
        || echo "  snapshot copy failed"
else
    echo "  no snapshot (is --web.enable-admin-api set?)"
fi

step "11. Restore the default stack"
rm -f "$RUN_DIR/compose-override.yml"
unset GATEWAY_TIER_FAST GATEWAY_OLLAMA_URL GATEWAY_OPENAI_URL
docker compose up -d --build >/dev/null 2>&1 || true
pkill ollama 2>/dev/null || true
sleep 2
OLLAMA_NUM_PARALLEL=4 nohup ollama serve > /tmp/ollama_p4.log 2>&1 &
echo "  gateway back to shipped config, Ollama back to NUM_PARALLEL=4"

step "done"
echo "run dir: $RUN_DIR"
# Logs copied into the run (Ollama's, lsof output) name local paths; the runner's own
# output does not. Redact before anything is recorded or committed.
"$PY" scripts/redact_runs.py --apply "$RUN_DIR" > /dev/null || true
"$PY" benchmark/check_artifacts.py "$RUN_DIR" || true
validate_run
