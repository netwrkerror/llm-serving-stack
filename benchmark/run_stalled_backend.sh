#!/usr/bin/env bash
#
# The fault the first-byte budget is actually for: a backend that accepts and goes silent.
#
#   ./benchmark/run_stalled_backend.sh
#   QUICK=1 ./benchmark/run_stalled_backend.sh      # tiny samples, smoke only
#
# The companion to run_first_byte_budget.sh. That one measures what a budget costs when
# nothing is wrong; this measures what it buys when something is. The difference between
# the two is the whole argument for choosing a value.
#
# The primary is benchmark/stall_server.py: it answers /api/tags so the gateway's health
# check passes, then accepts POST /api/chat and never responds. No error, no close. The
# secondary is a real Ollama. Two arms:
#
#   nobudget  no budget, GATEWAY_REQUEST_TIMEOUT lowered so the run ends this decade.
#             Every request waits the full timeout and fails, holding a queue slot.
#   budget    GATEWAY_TIER_FAST_FIRST_BYTE_BUDGET set. Two repeats.
#
# The nobudget arm is deliberately small: its result is a duration per request, not a
# distribution, and at n=24 it would take request_timeout x 6 waves to learn the same
# thing.
#
# Nothing is destroyed. Writes:
#
#   benchmark/out/run-stalled-backend-<timestamp>/
#       transcript.txt            everything printed below
#       nobudget/report.txt       what a stall costs with no budget
#       rep<N>/report.txt         the budget arm, per repeat
#       nobudget-gateway.log      gateway JSON log per arm
#       rep<N>-gateway.log
#       stall-server.log          every accept, and every abandon it could detect
#       ollama-secondary.log      the server fallbacks land on
#       metrics-*.txt             llm_fallbacks_total around each arm
#       prometheus-snapshot/      this run's TSDB

set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
STACK_DIR="$PWD"
RUN_ID="run-stalled-backend${LABEL:+-$LABEL}-$(date +%Y%m%d-%H%M%S)"
RUN_DIR="benchmark/out/$RUN_ID"   # repo-relative on purpose: it is printed into the transcript
mkdir -p "$RUN_DIR"
OUT="$RUN_DIR/transcript.txt"

MODEL="${MODEL:-llama3.2:1b}"
GATEWAY="http://localhost:8000"
PROM="http://localhost:9090"
STALL_PORT=11436
SECONDARY_PORT=11435
# One stall-server instance per phase, each with its own log, so an arm can assert the
# interval distribution *it* produced. A single shared log would mix the 4 s probe and
# the 15 s no-budget waits into the budget arm's numbers.
STALL_LOG="$RUN_DIR/stall-probe.log"
# held_ms below this logs held=under. 2 s: comfortably above the 1 s budget plus the
# fallback's prefill (~1.16 s measured), far below request_timeout.
UNDER_MS="${UNDER_MS:-2000}"
SECONDARY_LOG="$RUN_DIR/ollama-secondary.log"
BUDGET="${BUDGET:-1.0}"
# Lowered only for the nobudget arm, so "the slot is held for the whole timeout" can be
# demonstrated in 15 s rather than the shipped 120 s. The ratio is what matters.
NOBUDGET_TIMEOUT="${NOBUDGET_TIMEOUT:-15}"
NOBUDGET_N=4
C=4
SLOTS="${SLOTS:-4}"
MAX_TOKENS="${MAX_TOKENS:-120}"
if [[ -n "${QUICK:-}" ]]; then N=6; REPS=1; else N="${N:-24}"; REPS="${REPS:-2}"; fi
LABEL="${LABEL:-}"

# shellcheck source=benchmark/lib/validity.sh
source "$STACK_DIR/benchmark/lib/validity.sh"
validity_init "$RUN_DIR"
expect "the secondary was on Metal"               "$SECONDARY_LOG" "library=Metal" 1
expect_absent "the secondary was not CPU-only"    "$SECONDARY_LOG" "library=cpu"
# The experiment is void if the stall server never stalled, or if the gateway never
# tried it -- both of which look like a clean "no fallbacks" result.
expect "the stall server accepted requests"       "$RUN_DIR/stall-rep1.log" "accepted #" "$N"
expect "it stalled rather than answering"         "$RUN_DIR/stall-rep1.log" "stalling forever" "$N"
expect "the nobudget arm ran with no budget"      "$RUN_DIR/transcript.txt" \
       "nobudget arm: budget unset"
expect "the budget arm ran with the budget set"   "$RUN_DIR/transcript.txt" \
       "budget arm: ${BUDGET}s" "$REPS"
expect "every budget-arm request fell back"       "$RUN_DIR/transcript.txt" \
       "fell back  *$N" "$REPS"
expect "and none of them failed"                  "$RUN_DIR/transcript.txt" \
       "failed  *0" "$REPS"
expect "the gateway ran at the slot count asked for" "$RUN_DIR/transcript.txt" \
       "\"queue_slots\":$SLOTS"
# Direct evidence that the budget *closed the connection* rather than merely stopping
# reading from it. Without this the stall server could be holding every abandoned socket
# open and the run would look identical: same fallbacks, same latencies, a backend still
# generating for nobody. One per budget-arm request, across all repeats.
# Counting closes is not enough: a socket held until request_timeout, or until the
# server was shut down at the end of the run, closes exactly like one abandoned on time.
# These assert the interval, per connection, per arm.
expect "every budget-arm connection closed"       "$RUN_DIR/stall-rep1.log" \
       "client abandoned #" "$N"
expect "and each within ${UNDER_MS}ms of being accepted" "$RUN_DIR/stall-rep1.log" \
       "held=under" "$N"
expect_absent "no budget-arm connection was held longer" "$RUN_DIR/stall-rep1.log" \
       "held=over"
# The control that the timer measures something real: with no budget the same sockets
# must be held for ~request_timeout, i.e. the other side of the same threshold.
expect "no-budget connections were held to the timeout" "$RUN_DIR/stall-nobudget.log" \
       "held=over" "$NOBUDGET_N"
expect_absent "none of them closed early"         "$RUN_DIR/stall-nobudget.log" \
       "held=under"
expect "the interval report was written"          "$RUN_DIR/stall-intervals.txt" \
       "held_ms"
# A connection the gateway never closed is a leak, not a slow close. Logged as its own
# outcome so it fails as itself rather than as a timing miss.
expect_absent "no budget-arm connection outlived the run"  "$RUN_DIR/stall-rep1.log" \
       "outcome=shutdown"
expect_absent "nor any no-budget one"             "$RUN_DIR/stall-nobudget.log" \
       "outcome=shutdown"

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

echo "stalled backend | n=$N c=$C reps=$REPS budget=${BUDGET}s"
echo "nobudget arm: n=$NOBUDGET_N request_timeout=${NOBUDGET_TIMEOUT}s"
echo "gateway admission: GATEWAY_MAX_CONCURRENT_REQUESTS=$SLOTS"
echo "host: $(uname -m) | $(sysctl -n machdep.cpu.brand_string 2>/dev/null)"
echo "ollama: $(ollama --version 2>&1 | tr -d '\n') | python: $($PY -V 2>&1)"
echo "run id: $RUN_ID"
echo "git HEAD: $(git -C "$STACK_DIR" rev-parse --short HEAD 2>/dev/null || echo unknown)"
[[ -n "${QUICK:-}" ]] && echo "QUICK mode: n=$N reps=$REPS, results are not publishable"

step "1. Rosetta guard"
ARCH="$(uname -m)"
echo "  shell arch: $ARCH"
if [[ "$ARCH" != "arm64" && "$(sysctl -n hw.optional.arm64 2>/dev/null)" == "1" ]]; then
    die "running translated: uname says $ARCH on an arm64 machine."
fi

step "2. Stop the menu-bar app, any ollama, and any old stall server"
osascript -e 'quit app "Ollama"' 2>/dev/null || true
sleep 1
pkill -f "Ollama.app" 2>/dev/null || true
pkill ollama 2>/dev/null || true
pkill -f stall_server.py 2>/dev/null || true
sleep 2
echo "  clear"

STALL_PID=""
start_stall() {   # $1 = log file
    STALL_LOG="$1"
    "$PY" benchmark/stall_server.py --port "$STALL_PORT" --stall-seconds 0 \
        --under-ms "$UNDER_MS" > "$STALL_LOG" 2>&1 &
    STALL_PID=$!
    local i
    for i in $(seq 1 20); do
        curl -fsS --max-time 2 "http://127.0.0.1:$STALL_PORT/api/tags" >/dev/null 2>&1 && return
        sleep 0.5
    done
    die "stall server did not come up on $STALL_PORT"
}
stop_stall() {
    [[ -n "$STALL_PID" ]] || return 0
    # SIGTERM so the server prints its own summary line before exiting.
    kill "$STALL_PID" 2>/dev/null || true
    wait "$STALL_PID" 2>/dev/null || true
    STALL_PID=""
    sleep 1
}

step "3. Launch the stall server and the real secondary"
start_stall "$RUN_DIR/stall-probe.log"
OLLAMA_HOST=127.0.0.1:$SECONDARY_PORT OLLAMA_NUM_PARALLEL=4 nohup ollama serve \
    > "$SECONDARY_LOG" 2>&1 &
sleep 6
curl -fsS --max-time 5 "http://127.0.0.1:$STALL_PORT/api/tags" >/dev/null \
    || die "stall server not answering /api/tags on $STALL_PORT"
curl -fsS --max-time 5 "http://127.0.0.1:$SECONDARY_PORT/api/tags" >/dev/null \
    || die "no Ollama answering on $SECONDARY_PORT"
echo "  stall server up on $STALL_PORT (pid $STALL_PID), secondary up on $SECONDARY_PORT"

trap stop_stall EXIT

step "4. Prove the stall server really stalls before trusting the run to it"
START=$(date +%s)
curl -s --max-time 4 -X POST "http://127.0.0.1:$STALL_PORT/api/chat" \
     -d "{\"model\":\"$MODEL\"}" >/dev/null 2>&1 || true
ELAPSED=$(( $(date +%s) - START ))
[[ $ELAPSED -ge 4 ]] || die "the stall server answered in ${ELAPSED}s — it is not stalling"
echo "  held a request open for ${ELAPSED}s without answering"

step "5. Confirm the secondary is on Metal, and warm it"
grep -q "library=cpu" "$SECONDARY_LOG" && die "secondary reports CPU-only inference"
grep -o 'library=[A-Za-z]*' "$SECONDARY_LOG" | head -1
curl -fsS --max-time 300 "http://127.0.0.1:$SECONDARY_PORT/api/generate" \
     -d "{\"model\":\"$MODEL\",\"prompt\":\"hi\",\"stream\":false}" > /dev/null \
    || die "warm-up failed on the secondary (is $MODEL pulled?)"
echo "  warm"

step "6. Refuse to run if a stray server owns the gateway port"
STRAY="$(lsof -nP -iTCP:8000 -sTCP:LISTEN 2>/dev/null \
         | tail -n +2 | grep -viE "com\.docke|docker|vpnkit" || true)"
if [[ -n "$STRAY" ]]; then
    echo "$STRAY"
    die "something other than the compose gateway is listening on :8000"
fi

# The stall server is the ollama-kind primary; the real server is the openai-kind
# fallback. The gateway cannot tell the difference at configuration time, which is the
# situation being modelled.
export GATEWAY_TIER_FAST="ollama:$MODEL,openai:$MODEL"
export GATEWAY_OLLAMA_URL="http://host.docker.internal:$STALL_PORT"
export GATEWAY_OPENAI_URL="http://host.docker.internal:$SECONDARY_PORT/v1"

bring_up() {   # $1 = budget ("" for none), $2 = request timeout
    cat > "$RUN_DIR/compose-override.yml" <<YML
services:
  gateway:
    environment:
      GATEWAY_TIER_FAST: "${GATEWAY_TIER_FAST}"
      GATEWAY_OLLAMA_URL: "${GATEWAY_OLLAMA_URL}"
      GATEWAY_OPENAI_URL: "${GATEWAY_OPENAI_URL}"
      GATEWAY_TIER_FAST_FIRST_BYTE_BUDGET: "${1:-0}"
      GATEWAY_MAX_CONCURRENT_REQUESTS: "${SLOTS}"
      GATEWAY_REQUEST_TIMEOUT: "${2}"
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
    curl -fsS --max-time 5 "$GATEWAY/health"
    echo
}

metrics() {
    curl -fsS --max-time 10 "$GATEWAY/metrics" \
        | grep -E "^llm_fallbacks_total|^llm_requests_total" || true
}

load() {   # $1 = label, $2 = n
    "$PY" benchmark/fallback_load.py -n "$2" -c "$C" --max-tokens "$MAX_TOKENS" \
          --model "$MODEL" --gateway "$GATEWAY" --kill-after 0 \
          --label "$1" --out "$RUN_DIR/$1" \
          2>&1 | tee "$RUN_DIR/$1-load.txt" || echo "  (loader exited non-zero)"
}

step "7. No budget: what a stall costs when nothing abandons it"
stop_stall
start_stall "$RUN_DIR/stall-nobudget.log"
bring_up "" "$NOBUDGET_TIMEOUT"
echo "  nobudget arm: budget unset, request_timeout=${NOBUDGET_TIMEOUT}s"
metrics > "$RUN_DIR/metrics-before-nobudget.txt"
SINCE=$(date -u +%Y-%m-%dT%H:%M:%S)
load nobudget "$NOBUDGET_N"
metrics > "$RUN_DIR/metrics-after-nobudget.txt"
docker compose logs gateway --since "${SINCE}Z" --no-log-prefix \
    > "$RUN_DIR/nobudget-gateway.log" 2>/dev/null || true

for rep in $(seq 1 "$REPS"); do
    step "8.$rep  budget set, repeat $rep/$REPS"
    stop_stall
    start_stall "$RUN_DIR/stall-rep$rep.log"
    bring_up "$BUDGET" 120
    echo "  budget arm: ${BUDGET}s"
    metrics > "$RUN_DIR/metrics-before-rep$rep.txt"
    SINCE=$(date -u +%Y-%m-%dT%H:%M:%S)
    load "rep$rep" "$N"
    metrics > "$RUN_DIR/metrics-after-rep$rep.txt"
    docker compose logs gateway --since "${SINCE}Z" --no-log-prefix \
        > "$RUN_DIR/rep$rep-gateway.log" 2>/dev/null || true
done

step "9. What the stall server saw"
# Stop it first so each log carries the server's own closing summary line.
stop_stall
"$PY" benchmark/stall_intervals.py "$RUN_DIR" || echo "  (interval report exited non-zero)"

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
stop_stall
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
