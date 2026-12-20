# llm-serving-stack

A production-grade LLM inference stack built layer by layer — OpenAI-compatible gateway, Prometheus observability, Grafana dashboards, and benchmarking.

Backed locally by [Ollama](https://ollama.com) (Metal-accelerated on Apple Silicon). Speaks the OpenAI protocol too, so vLLM or TGI can sit behind it; only tested against Ollama's own /v1 so far.

---

## Architecture

```
Client (curl / Python / OpenAI SDK)
         │
         ▼
┌────────────────────────────┐
│     FastAPI Gateway        │  :8000
│  ─────────────────────     │
│  • OpenAI-compatible API   │
│  • Async request queue     │  ← admission control: caps in-flight requests; batching is the backend's
│  • SSE streaming           │  ← same wire format as vLLM / TGI
│  • Prometheus metrics      │  ← TTFT, latency p95, TPS, queue depth
└────────────┬───────────────┘
             │ http
             ▼
    ┌─────────────────┐
    │  Ollama Backend │  (host machine, Metal-accelerated)
    │  llama3.2:1b    │  swappable → vLLM / TGI
    └─────────────────┘

┌──────────────┐     ┌────────────┐
│  Prometheus  │◀────│  /metrics  │  scraped every 5s
│  :9090       │     └────────────┘
└──────┬───────┘
       │ PromQL
       ▼
┌────────────┐
│  Grafana   │  :3000  auto-provisioned dashboard
└────────────┘
```

### How it maps to production stacks

| Concept | vLLM / TGI | This project |
|---------|-----------|--------------|
| OpenAI-compatible API | ✓ | ✓ |
| SSE streaming | ✓ | ✓ |
| Admission control | continuous-batching scheduler | `asyncio.Semaphore`, fixed slot count |
| Batching | several sequences share a forward pass | none — the backend decides |
| KV-cache memory | PagedAttention | not managed here |
| TTFT metric | internal | Prometheus histogram |
| Tokens per second | internal | Prometheus histogram |
| Health endpoint | ✓ | `/health` |
| Prometheus metrics | ✓ | `/metrics` |

The semaphore is admission control, not batching. It caps how many requests reach the
backend at once; it cannot make them share a forward pass. PagedAttention is a separate
idea again — it is how vLLM manages KV-cache memory in pages so more sequences fit in
VRAM, which is what makes aggressive batching practical.

---

## Stack

| Layer | What it does |
|-------|-------------|
| `gateway/` | FastAPI app — admission control, sync + streaming inference, routing, auth, rate limiting |
| `observability/` | Prometheus + Grafana, Jaeger traces, Loki/Promtail logs |
| `benchmark/` | 5-scenario load test, ending oversubscribed so gateway queueing shows up |
| Routing | Precedence: a named `model` wins, then `routing: {"tier": ...}`, then the key's policy, then prompt complexity. A named model is honoured as-is and never re-routed. `X-Model-Tier` / `X-Routed-Model` / `X-Routed-Backend` / `X-Routing-Policy` on the response |
| Policy | Per-key `routing_policy`: `auto`, `local_only` (never a paid backend; automatic routes are downgraded, explicit ones get 403), or a pinned tier. See [benchmark/NOTES.md](benchmark/NOTES.md) for the full precedence table |
| Fallback | A tier may list several backends. Tried **only before the first chunk reaches the client**; after that a failure is an in-band error chunk. A 400/404/413/422 is never retried — the next backend would give the same answer and charge for it |
| First-byte budget | Optional per-tier deadline on the wait for the first chunk, **off by default**. Starts after the queue slot is granted, so queue wait never counts. Cancels and falls back; never hedges. See "Choosing a budget" in [benchmark/RESULTS.md](benchmark/RESULTS.md) before setting one — the right value is a property of your admission setting and prompt lengths, not of the backend |
| Backends | `ollama`, `openai` (vLLM / TGI / Ollama's `/v1`), and `bedrock` (Converse API, async via aioboto3). Built per kind at startup, closed on shutdown. **Bedrock is untested against the live API** — see [benchmark/RESULTS.md](benchmark/RESULTS.md) |
| Auth | API key middleware — **off by default**, set `GATEWAY_AUTH_ENABLED` and `GATEWAY_API_KEYS` |
| Rate limiting | Per-key requests/min and token budget — **off by default**, set `GATEWAY_RATE_LIMIT_ENABLED` |
| Tracing | OpenTelemetry spans — **tested with Jaeger only**; any OTLP collector should work, untested |

---

## Quickstart

### Prerequisites

```bash
# Ollama (Mac)
brew install ollama
ollama serve &
ollama pull llama3.2:1b

# Docker Desktop — https://www.docker.com/products/docker-desktop/
```

### Run the full stack

```bash
docker compose up --build
```

| Service | URL |
|---------|-----|
| Gateway API docs | http://localhost:8000/docs |
| Grafana | http://localhost:3000 |
| Prometheus | http://localhost:9090 |
| Jaeger | http://localhost:16686 |
| Loki | http://localhost:3100 (query via Grafana) |

Stop and resume:
```bash
docker compose stop   # pause, data preserved
docker compose start  # resume
```

---

## Usage

### curl

```bash
# Non-streaming
curl http://localhost:8000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "llama3.2:1b",
    "messages": [{"role": "user", "content": "What is PagedAttention?"}]
  }' | python3 -m json.tool

# Streaming
curl -N http://localhost:8000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "llama3.2:1b",
    "messages": [{"role": "user", "content": "Explain vLLM in 3 sentences."}],
    "stream": true
  }'

# Let the gateway choose the tier: omit "model", or send "auto".
# Naming a model instead — as the two calls above do — is always honoured as-is.
curl -i http://localhost:8000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "auto",
    "messages": [{"role": "user", "content": "Compare paged and contiguous KV cache."}]
  }' | grep -i "x-model-tier\|x-routed-model"
```

### OpenAI Python SDK

```python
from openai import OpenAI

client = OpenAI(base_url="http://localhost:8000/v1", api_key="local")

# Streaming
for chunk in client.chat.completions.create(
    model="llama3.2:1b",
    messages=[{"role": "user", "content": "Explain GPU MIG in 2 sentences."}],
    stream=True,
):
    print(chunk.choices[0].delta.content or "", end="", flush=True)
```

### Tests

```bash
make test
```

Creates `.venv` on first run. 220 tests across nine files: routing precedence and the
explicit-model invariant, per-key policy and fallback chains, the first-byte budget,
stream cancellation on disconnect (including a shield test that asserts the *unshielded*
path fails), Bedrock request translation, the rate limiter, the auth middleware, the
eval's mechanical checks pinned against the completions that broke them, and the
benchmark runners' own validity machinery. The citation audit over `RESULTS.md` runs as a
warning, not a failure.

What tests do **not** cover: anything that needs a live backend. The measured behaviour
in `benchmark/RESULTS.md` came from running the stack, and every number there names the
run directory it came from.

### Benchmark

```bash
python3 -m pip install httpx
python3 benchmark/bench.py
```

For a full comparison run, use the suite script instead — it launches Ollama itself and
aborts if `OLLAMA_NUM_PARALLEL` did not reach the server:

```bash
./benchmark/run_suite.sh 1    # then take screenshots
./benchmark/run_suite.sh 4
```

Measured results, with the conditions they were taken under, are in
[`benchmark/RESULTS.md`](benchmark/RESULTS.md).

#### What a run leaves behind

Runs do not destroy each other. Each writes a directory:

```
benchmark/out/run-<n>-<timestamp>/
    transcript.txt              everything the script printed
    prometheus-snapshot/        that run's TSDB, exported at the end
    traces-oversubscribed.txt   trace IDs for the c=8 scenario, with queue wait
                                and the ollama.* timings, so they can be found later
```

Jaeger keeps every run's spans — it is configured with badger on a named volume
rather than the all-in-one default of in-memory storage, which loses everything when
the container is replaced. Look a trace up by ID from `traces-oversubscribed.txt`.

Prometheus is a single instance, so `llm_*` series are cleared at the start of each
run to keep the live dashboard showing only the current one. The previous run's data
is snapshotted out first, so nothing is lost.

#### Reading an earlier run

Run directories under `benchmark/out/` are committed as text. Prometheus snapshots for
Parts 1 and 2 are in the release asset `part1-2-prometheus-snapshots-20261219.tar.gz`
(SHA-256 `7562c8c90221a1dbe3f87264dcb2695fbe1fca962271fa73e0a094379f2b1a48`).

The dashboard has a **Data source** variable at the top. It defaults to the live
Prometheus, and pointing it at an archived run needs no edits to any panel.

Serve the snapshot on a spare port:

```bash
cp -R benchmark/out/run-1-20261115-100640/prometheus-snapshot /tmp/old-run
docker run --rm -d --name prom-old -p 9091:9090 \
  -v /tmp/old-run:/prometheus \
  -v "$PWD/observability/prometheus.yml:/etc/prometheus/prometheus.yml:ro" \
  prom/prometheus:v2.55.0 \
  --config.file=/etc/prometheus/prometheus.yml --storage.tsdb.path=/prometheus
```

Copy first — Prometheus writes a lock file, so it will not open a read-only mount.

In Grafana, add a Prometheus data source pointing at
`http://host.docker.internal:9091`, then open the dashboard and pick it from the
**Data source** dropdown. Every panel repopulates. Set an **absolute** time range
covering the run — the run directory's name is its start timestamp, and the
transcript records how long it took. Two runs compared side by side should use
windows of equal length.

To compare two archived runs, serve both on different ports, add both as data
sources, and switch the variable between them without touching the time range.

`docker rm -f prom-old` when finished.

#### Setting OLLAMA_NUM_PARALLEL

Ollama's concurrency is set on the **server process**, not the client. On macOS the
menu-bar app runs its own server and will respawn it without your shell's environment,
so `OLLAMA_NUM_PARALLEL=4 ollama serve` silently has no effect while the app is running —
and `pkill ollama` just hands control back to the app.

Quit the menu-bar app first, then launch the server yourself:

```bash
osascript -e 'quit app "Ollama"'
pkill ollama
OLLAMA_NUM_PARALLEL=4 ollama serve > /tmp/ollama.log 2>&1 &
```

Confirm it took effect — this must show the value you set:

```bash
grep -o "OLLAMA_NUM_PARALLEL:[0-9]*" /tmp/ollama.log | tail -1
# OLLAMA_NUM_PARALLEL:4
```

Check the log of the server you started. `~/.ollama/logs/server.log` is the menu-bar
app's server log, so it only ever reflects that server; a server launched from the shell
logs to stdout, wherever you redirect it.

---

## Observability

All three signals, correlated: a log line carries the `trace_id` of its trace.

| Signal | Where | What |
|--------|-------|------|
| Metrics | Grafana, http://localhost:3000 → **LLM Serving Stack** | rates, latency, TTFT, queue depth |
| Traces | Jaeger, http://localhost:16686 → service `llm-serving-stack` | per-request span waterfall |
| Logs | Grafana → Explore → Loki, `{container=~".*gateway.*"}` | structured JSON with `trace_id` |

### Metrics

| Metric | Description |
|--------|-------------|
| `llm_requests_total` | Request count by model, status, stream |
| `llm_active_requests` | In-flight: accepted and not yet fully returned, **including those waiting for a slot** |
| `llm_queue_waiting_requests` | Blocked waiting for a slot. In-flight minus this is the number actually generating |
| `llm_request_duration_seconds` | End-to-end, arrival to last byte, including queue wait. Labelled by `status` so failures are separable |
| `llm_time_to_first_token_seconds` | Arrival to first streamed token, **including queue wait** |
| `llm_tokens_per_second` | Generation throughput, excluding queue wait |
| `llm_tokens_generated_total` | Cumulative token count, taken from the backend's `usage` when it reports one — all three kinds do, streaming and not — and from the streamed-delta count only when it does not (a cancelled request never receives the final chunk). **Correction:** until Part 3 the `openai` kind's stream parser stopped at the `finish_reason` chunk and never read the usage chunk that follows it, so for that kind this metric was the delta count, no usage chunk reached clients, and `finish_reason` was always `"stop"`. Fixed and tested against the protocol's real chunk order; see `benchmark/NOTES.md` |
| `llm_requests_cancelled_total` | Streaming requests whose client hung up mid-stream. Separate from `llm_requests_total` so success/error ratios there keep their meaning |
| `llm_fallbacks_total` | Times a tier's next backend was tried after the previous failed. Labelled by `tier`, `from_kind`, `to_kind`, `reason` (`upstream_error`, `no_output`, `first_byte_timeout`, …). Only ever incremented **before** the first chunk reaches the client |
| `llm_policy_downgrades_total` | Automatic routes rewritten to a cheaper tier by `local_only`. Labelled by `from_tier`, `to_tier`; `X-Model-Tier` reports the tier that served the request |

Every request carries a `req_id`, returned as `X-Request-Id` and present on every log line for that request — including `slot_acquired` (when it left the queue), `backend_stream_closed` (how long `aclose()` took) and `request_cancelled`. `request_completed` carries `first_byte_ms` — the post-slot wait for the first chunk, which is the quantity a first-byte budget bounds and the one to read when choosing a value. `/health` returns `now_ms`, the server's own wall clock, so a caller can measure the offset between its clock and the gateway's rather than assume it is zero.

### Trace spans

Each request produces three spans: `llm.request` wraps `llm.queue.wait` (time to acquire
a slot) and `llm.inference` (generation). `llm.inference` carries a `first_token` event
and, on the Ollama backend, the backend's own phase timings:

| Attribute | Meaning |
|-----------|---------|
| `ollama.total_ms` | What Ollama reports for the whole call — **includes its own queue wait** |
| `ollama.load_ms` / `prompt_eval_ms` / `eval_ms` | Per-phase breakdown |
| `ollama.unattributed_ms` | `total` minus those phases. Tracks backend contention — it grows when requests wait on each other inside Ollama. Measured values, with the scenario behind each, are in [benchmark/RESULTS.md](benchmark/RESULTS.md) |
| `llm.outcome` | On `llm.request` and `llm.inference`: `completed`, `error`, or `cancelled` (client hung up mid-stream) |

---

## Configuration

Everything is `GATEWAY_`-prefixed. Security features are off by default so the stack runs
with no configuration; turn them on explicitly.

| Variable | Default | Notes |
|----------|---------|-------|
| `GATEWAY_BACKEND` | `ollama` | `ollama` or `openai`. The default **kind** for any tier that does not name its own |
| `GATEWAY_TIER_FAST` / `_BALANCED` / `_POWERFUL` | _(empty → local)_ | `kind:model`, kind in `ollama` \| `openai` \| `bedrock`, e.g. `bedrock:<model-id>`. A bare model name uses `GATEWAY_BACKEND` as its kind. Comma-separated for a **fallback chain**: `"ollama:llama3.2:1b,openai:llama3.2:1b"`. **All three ship empty, so nothing in automatic routing can reach a paid backend unless you set one** |
| `GATEWAY_OLLAMA_URL` / `GATEWAY_OPENAI_URL` | _(empty → `GATEWAY_BACKEND_URL`)_ | per-kind base URLs, so a chain can span two servers |
| `GATEWAY_AWS_REGION` | _(empty → credential chain)_ | Bedrock region. Credentials come from the standard AWS chain only — never from config |
| `GATEWAY_BEDROCK_TIMEOUT` | `120.0` | read timeout for Bedrock calls, seconds |
| `GATEWAY_BACKEND_URL` | `http://localhost:11434` | must match the protocol — add `/v1` for `openai` |
| `GATEWAY_BACKEND_API_KEY` | _(empty)_ | sent as a bearer token when set |
| `GATEWAY_MAX_CONCURRENT_REQUESTS` | `4` | slot count; requests beyond this wait |
| `GATEWAY_REQUEST_TIMEOUT` | `120.0` | seconds, applied to the backend HTTP client |
| `GATEWAY_DEFAULT_MODEL` | `llama3.2:1b` | fallback only — the model used for a tier that has not been configured |
| `GATEWAY_MODEL_FAST` / `_BALANCED` / `_POWERFUL` | _(empty → `GATEWAY_DEFAULT_MODEL`)_ | routing tiers, all the same model until you pull more |
| `GATEWAY_AUTH_ENABLED` | `false` | **off by default** |
| `GATEWAY_API_KEYS` | _(empty)_ | comma-separated; `/health`, `/metrics`, `/v1/models` stay open. A key may carry a routing policy after `=`: `"k1,k2=local_only,k3=fast"`. Policies are `auto` (default), `local_only`, or a tier name. An unrecognised policy **refuses startup** rather than defaulting to `auto` |
| `GATEWAY_RATE_LIMIT_ENABLED` | `false` | **off by default** |
| `GATEWAY_MAX_REQUESTS_PER_MINUTE` | `60` | per key, fixed window |
| `GATEWAY_MAX_TOKENS_PER_MINUTE` | `10000` | charged upfront from `max_tokens` |
| `GATEWAY_TIER_FAST_FIRST_BYTE_BUDGET` / `_BALANCED_` / `_POWERFUL_` | `0` (off) | seconds a tier's backend gets to produce its first chunk before the next backend in its chain is tried. Measured from slot grant, not arrival. Applies only while a *different* backend remains; never on the last entry, never to an explicitly named model, never on the non-streaming path |
| `GATEWAY_TRACING_ENABLED` | `false` (`true` in compose) | |
| `GATEWAY_OTLP_ENDPOINT` | `http://localhost:4317` | **tested with Jaeger only** |
| `GATEWAY_GC_INTERVAL_SECONDS` | `0` (off) | **diagnostic only.** Forces `gc.collect()` on a timer. Exists to prove the cause of the late-finalization fault measured in Stage 1b, not to fix it |
| `GATEWAY_DIAG_STUCK_SECONDS` | `0` (off) | **diagnostic only.** Reports a streaming request whose cleanup has not run after this long, with what still references its generator. Perturbs what it measures — see the observer effect in `benchmark/NOTES.md` |
| `GATEWAY_GC_SAVEALL` | `false` | **diagnostic only.** `gc.DEBUG_SAVEALL`; memory grows for as long as it is on |

---

## Choosing a backend

`GATEWAY_BACKEND` selects the wire protocol, and `GATEWAY_BACKEND_URL` must match it:

| | `ollama` (default) | `openai` |
|---|---|---|
| Endpoint | `/api/chat` | `/v1/chat/completions` |
| URL form | `http://host:11434` | `http://host:11434/v1` |
| Sends | the `messages` list | the `messages` list |
| Backend timings on spans | yes | no |

```yaml
# docker-compose.yml — Ollama's own OpenAI-compatible endpoint
GATEWAY_BACKEND: "openai"
GATEWAY_BACKEND_URL: "http://host.docker.internal:11434/v1"
GATEWAY_BACKEND_API_KEY: ""   # if the backend requires one
```

Everything else — the gateway API, metrics, dashboard, traces — stays identical.

Both send roles to an endpoint that applies the model's chat template once, so prompts
tokenize identically — 27 prompt tokens for the same message on `llama3.2:1b` either way.
The native path is worth keeping because it reports per-phase timings (`ollama.load_ms`,
`prompt_eval_ms`, `eval_ms`) that the OpenAI protocol has no field for; those show up as
span attributes in Jaeger.

**Tested against Ollama's `/v1` only.** vLLM and TGI both speak this protocol, but
neither has been run here — that is Part 3, on a rented GPU. Until then, treat vLLM
and TGI support as untested.

---

## Project layout

```
llm-serving-stack/
├── gateway/
│   ├── main.py         FastAPI app — routes, admission control, SSE, spans, fallback, first-byte budget
│   ├── backend.py      Backend protocol + Ollama, OpenAI-compatible and Bedrock clients
│   ├── router.py       Tier selection: named model › routing.tier › key policy › classify()
│   ├── auth.py         API key middleware, per-key routing policy
│   ├── limiter.py      Fixed-window request and token budget
│   ├── metrics.py      Prometheus metric definitions
│   ├── tracing.py      OpenTelemetry setup
│   ├── logger.py       JSON logging with trace_id injection
│   ├── schemas.py      OpenAI-compatible Pydantic models
│   ├── config.py       Settings via env vars
│   ├── Dockerfile
│   └── requirements.txt
├── benchmark/
│   ├── RESULTS.md      Measured numbers; every table names the run directory it came from
│   ├── NOTES.md        What was learned, including what was wrong first
│   ├── run_suite.sh                 Part 1: the 5-scenario comparison at NUM_PARALLEL 1 vs 4
│   ├── run_disconnect.sh            Stage 1: client disconnects mid-stream
│   ├── run_queued_disconnect.sh     Stage 1b: disconnect with a request queued behind it
│   ├── run_fallback.sh              Stage 3: primary killed mid-run
│   ├── run_first_byte_budget.sh     budget under overload, and at matched admission
│   ├── run_stalled_backend.sh       budget against a backend that accepts and never answers
│   ├── lib/validity.sh              declare expectations before a run, VALID/INVALID after
│   ├── runmeta.py                   refuse to report an INVALID or incomplete run
│   ├── check_citations.py           list RESULTS tables with numbers and no cited source
│   ├── bench.py, disconnect.py, queued_disconnect.py, fallback_load.py   load generators
│   ├── stall_server.py              a backend that stalls, timing each connection from its side
│   └── after_close.py, budget_analysis.py, stall_intervals.py, ...       per-run analysis
├── eval/
│   ├── prompts.jsonl   30 fixed prompts; the commit hash is part of every report's conditions
│   ├── run.py          runs them through each tier at temperature 0
│   ├── report.py       merges hand grades, verifies completion hashes
│   ├── replay.py       re-grades a finished run with the current checks, without re-running
│   └── grades.jsonl    two graders per item; the author's column is the result
├── tests/              220 tests (make test) — see "Tests" above
├── observability/
│   ├── prometheus.yml
│   ├── loki/           Log store config
│   ├── promtail/       Ships container logs to Loki
│   └── grafana/        Auto-provisioned datasources + dashboard
├── docker-compose.yml
```

Run output lands in `benchmark/out/run-<label>-<timestamp>/`. Run files are committed as
text; anything binary, or over 1 MB after gzip, goes to a release asset with its SHA-256
recorded in the run directory (`benchmark/check_artifacts.py` applies that rule at the end
of every run). Runs are never destroyed; a run that fails its own declared expectations is
kept and marked `INVALID`, and the report scripts refuse to read its numbers. Paths written
into run files are repo-relative, and the pre-commit scan refuses absolute home paths, host
names and the folders above the repo.

---

## License

MIT
