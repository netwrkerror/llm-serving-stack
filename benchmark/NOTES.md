# Benchmark notes

Append-only working notes for the measurement work: what surprised us, what didn't work,
and what we are not sure is right. Measured numbers and their conditions live in
`RESULTS.md`; this file is the honest margin around them. Newest stage at the bottom.

## Stage 0 — paying down what Part 1 exposed (2026-11-15)

No measurements in this stage; corrections and one small refactor only.

**The `~400ms` docstring figure was wrong twice over, not just uncited.** It traced to the
2026-11-13 probe in `RESULTS.md`, which is itself marked superseded. In that run the
419 ms `unattributed_ms` belonged to request **#1 of four at `OLLAMA_NUM_PARALLEL=1`** —
the docstring called it "the last of four concurrent", and the actual last request (#3)
was 148 ms. The docstring also framed it as a `=1` vs `=4` result, but ~400 ms only ever
appears at `=1`; at `=4` the same term is 3–14 ms. Replaced with a pointer to
`RESULTS.md` rather than a qualified number, so the figures live in exactly one place.

**The duplicate `classify()` call was load-bearing in a way worth writing down.** The
obvious "compute the tier once and index the tier→model map" would have changed behavior:
when a client names a non-default model, the old code returned that model from
`select_model` but *still* reported the heuristic's tier from the second `classify()`
call. So the tier header has always described what the heuristic thought, not what was
used. `resolve_route()` preserves that deliberately, and says so. Verified the four
cases (short/no-pref, complex/no-pref, explicit-other, explicit-equals-default) return
the same (tier, model) pairs as before.

**Renamed `select_model` → `resolve_route`** since it now returns `(tier, model)`. Nothing
referenced it outside `main.py` — no tests covered it, which is its own small finding:
the routing heuristic is currently untested. Stage 4 exercises it over 30 fixed prompts,
which will be the first real coverage it gets.

**Unsure / flagged:** the explicit-model gap is only a comment, as Stage 0 asked. Until
Stage 3 lands, a client that deliberately asks for `llama3.2:1b` (the default) still gets
re-routed by prompt content. With all three tiers currently pointing at `llama3.2:1b` this
is invisible; it starts to matter the moment Stage 2 puts Bedrock on a tier, because a
client asking for the local model by name could be silently sent to a paid backend. Worth
ordering Stage 3 carefully, or shipping Stage 2 with `powerful` left on Ollama by default.

**Gotcha for anyone adding tests:** `TestClient` runs each request in a fresh event loop,
but the backend singleton's `httpx.AsyncClient` binds to the first one. A streaming
request issued *after* a non-streaming one in the same process fails with
`Event loop is closed` and a 500. Pre-existing, unrelated to this stage's changes — the
same stream succeeds as the first request in a fresh process. Stage 2's backend registry
built in `lifespan` should make this go away; if it doesn't, tests need one client per loop.

**`.gitignore` change, worth a look in review.** The root `NOTES.md` is ignored on
purpose (`NOTES.md`, no slash — so it matches at every level, including this file). The
hand-back asks for notes under `benchmark/`, and the write-up is built from `RESULTS.md`
+ `NOTES.md`, so this file needs to be tracked to be reviewable alongside the numbers it
annotates. Added a `!benchmark/NOTES.md` negation rather than loosening the root rule —
the root file stays private. `benchmark/out/` stays ignored, so "runs are never
destroyed" means on disk, not in git; run directories are referenced by name here and in
`RESULTS.md` but their contents are local.

## Pre-Stage 1 — the explicit-model invariant, and the heuristic's first tests (2026-11-15)

Still no measurements. This closes the gap Stage 0 only commented on, before any tier can
point at a paid backend.

**Supersedes the "Unsure / flagged" note above.** That note said the gap would wait for
Stage 3 and suggested shipping Stage 2 with `powerful` left local. The gap is now fixed
outright instead, which is the better order: Stage 2 can point a tier at Bedrock without
a client's named model being able to drift onto it.

**The invariant.** A request that names a model goes to that model and is never
re-routed; only `model` absent or `"auto"` goes through `classify()`. `model` is now
optional in `schemas.py` with `"auto"` as the sentinel, so absent and `"auto"` collapse
to one path and nothing downstream sees `None`.

**What changed in behaviour, and it is worth being clear about it.** Before, `X-Model-Tier`
reported what the heuristic *thought* even when the client's own model was used — Stage 0
preserved that deliberately. It cannot survive this invariant, because the tier now picks
the **backend**, not just the model. A tier is only meaningful if it says where the
request actually went. So for a named model the tier is now the tier *serving that model*,
found by reverse lookup over `settings.tier_models`. Verified against a real uvicorn
server: naming `llama3.2:1b` on a prompt `auto` would have sent to `powerful` now reports
`tier: fast` and stays there.

**Two edges that needed a decision, not a default:**

- *A named model matching no configured tier* (`mistral:7b`) is still honoured — the
  backend decides whether it exists — but it has no tier, so `Route.tier` is `None` and
  the header reads `none`. Confirmed end-to-end: the gateway passes it through and Ollama
  returns a clean 404 with `X-Model-Tier: none`. The alternative, inventing a tier for it,
  would have meant guessing a backend for a model nobody configured.
- *Several tiers on the same model* is the shipped default (all three are `llama3.2:1b`),
  so the reverse lookup needs a tie-break. It takes the first match in
  `fast → balanced → powerful` order, i.e. the cheapest tier wins. Documented in
  `Settings.tier_models` because the dict's insertion order is now load-bearing.

**`default_model` is now only a fallback,** as asked: the three per-tier models default to
empty and resolve to `default_model` when unset. Shipped behaviour is unchanged (all
tiers → `llama3.2:1b`), but the fallback is real rather than three copies of the same
literal. `schemas.py` no longer hardcodes `llama3.2:1b` either.

**The heuristic had zero tests; now it has 62.** Pinning it first turned up two sharp
edges that are pinned as-is rather than fixed, because Stage 4 is where they get judged:

- *Keyword matching is plain substring containment.* "build me an analyzer" classifies as
  `powerful` because "analyzer" contains "analyze"; so does "the designer left". For a
  mixed workload this will over-route to the expensive tier, which is exactly the number
  Stage 4 step 3 is supposed to produce.
- *Only `user` messages are classified.* A keyword-heavy `system` prompt has no effect on
  the tier. Defensible, but it means a long system prompt costs tokens the router never
  sees — relevant once a tier is billed per token.

Boundaries pinned exactly where the constants say: 20 words is still `fast`, 21 is
`balanced`, 119 is `balanced`, 120 is `powerful`. An empty prompt is `fast`.

**Correction to the Stage 0 TestClient note.** I wrote that a streaming request after a
non-streaming one fails with `Event loop is closed`, and guessed Stage 2's registry would
fix it. The first half is right but my framing was too narrow — *any* request after the
first in one `TestClient` process can hit it, sync or streaming, and it is intermittent.
It is purely a test-harness artifact: the same four-request sequence against a real
uvicorn server returns 200/200/200/404 with correct headers throughout. Live checks in
this repo should go through a real server, not `TestClient`.

## Stage 1 — client disconnect (2026-11-15)

**The hypothesis was wrong, and that is the interesting part.** Ollama does not keep
generating after a streaming client leaves: 109 of 110 measured disconnects were cancelled
within 30–50 ms, wasting 1–3% of tokens. The upstream connection was already being closed
— by CPython dropping the last reference to the suspended async generator and asyncio's
finalizer hook scheduling `aclose()`. Nothing in the gateway was doing it on purpose,
which is why it looked like a leak when reading the code.

**What was actually broken was observability, and badly.** A cancelled request
incremented *nothing*: the `done` branch never runs and `except Exception` does not catch
the unwinding, so 60 disconnects produced no `stream="true"` row in `llm_requests_total`
at all, and `llm_tokens_generated_total` stayed at the warm-up's 8. Real GPU time, zero
trace on any dashboard. That is the defect worth writing about, and it is not the one we
set out to find.

**The fix is in `event_stream`'s `finally`, and it is weaker than it looks.** Reaching
that `finally` depends on the same generator finalization that was already closing the
upstream, so an explicit `aclose()` there cannot make cleanup deterministic — it only
makes it *stated*. I had written a comment claiming it fixed the determinism problem;
the measurements contradicted it and the comment is now corrected. Doing this properly
needs disconnect detection outside the generator being cleaned up (an `http.disconnect`
listener, or a pump task owned by the request). Not implemented, not tested, flagged in
both the comment and `RESULTS.md`.

**One disconnect out of 90 ran to its full 400 `max_tokens` anyway** — with the fix in
place, no `cancel task` line, 2.738 s after the client left. 0 of 50 in `before` at c=4,
1 of 40 in `after`. One event cannot separate the arms, so I have not claimed the fix
caused it, and I have not claimed it is unrelated either. It is the clearest evidence
that the cleanup path is not guaranteed, and it is exactly the behaviour the original
hypothesis described — just rare rather than routine.

**Two runs were silently invalid and I nearly wrote them up.** I launched the script
through `/usr/local/bin/timeout`, which is an x86_64 binary, so the entire process tree
ran under Rosetta — and Rosetta started the x86_64 half of Ollama's universal binary,
which has no Metal. Ollama logged `inference compute id=cpu library=cpu` and ran at
~33 tok/s instead of ~120–140. I caught it only because the transcript's `uname -m` said
`x86_64` while `RESULTS.md` claims an M5 Pro. The before/after pair was internally
consistent, so nothing looked wrong in the numbers themselves. Both runs are kept and
labelled invalid; the script now aborts when `uname -m` disagrees with
`hw.optional.arm64`, or when Ollama reports `library=cpu`.

This also mattered for sensitivity, not just labelling: on CPU the cancel window is worth
~1–3 tokens, so "almost nothing wasted" was partly an artifact of slow generation. On
Metal the same 30–50 ms is worth ~5 tokens, and the 2.7 s outlier is worth 299.

**A port collision wasted an hour and produced a confidently wrong conclusion.** A
locally-run `uvicorn --port 8000` binds `127.0.0.1` while compose binds `*:8000`, and both
can be up at once; requests then go to whichever the resolver prefers. I concluded from
this that the `finally` block "never runs on disconnect" — it does, I was reading metrics
from the compose container while exercising my local working copy. `run_disconnect.sh`
now refuses to start if a non-docker process is listening on 8000. Note that `lsof`
truncates COMMAND to 9 characters, so Docker Desktop appears as `com.docke` and a guard
matching `docker` never fires — the first version of this check was itself broken.

**Things the harness needed that were not obvious:**

- `--after` has to be enforced by cancelling the read, not by checking the clock after
  each chunk. The first version only looked at the deadline once a chunk had arrived, so
  a request still waiting on its first token hung up late — 1.5 s instead of 0.5 s — which
  quietly stops being a disconnect mid-generation.
- Ollama's log has no sub-second timestamps and only puts them on `[GIN]` lines, so the
  harness stamps lines itself as it tails them (50 ms poll).
- A cancelled task prints no llama.cpp timing block, so `eval_count` is simply absent for
  exactly the requests this experiment cares about. Total context minus prompt tokens
  gives the same number; the report labels which source each row used.
- Matching an HTTP request to an Ollama task needed a trick: each request is padded to a
  unique prompt length, and tasks are rank-matched by the `task.n_tokens` the log reports.
  No tokenizer knowledge required, only monotonicity.

**Unsure / flagged:** tokens generated for a cancelled request are still not counted in
`llm_tokens_generated_total`, because the gateway learns the count from a final chunk that
never arrives. The log has it, but the gateway cannot see the log. Left as a known gap.
Also untested: everything here is Ollama via `/api/chat`. Whether an OpenAI-compatible
backend cancels as promptly is unknown, and Bedrock in Stage 2 has no streaming
cancellation story I have verified at all.

**One more copy of the ~400 ms figure, found late.** Stage 0 corrected it in the
`_record_backend_timings` docstring, but the same misattribution was also in the README's
trace-attribute table ("~400 ms for the last of four when `OLLAMA_NUM_PARALLEL=1`") and I
missed it then. Same error as before: in that 2026-11-13 probe the 419 ms belonged to
request #1 of four, and the actual last request was 148 ms. Now points at `RESULTS.md`
like the docstring does. Worth remembering that a number which appears twice usually
appears three times.

## Stage 2 — Bedrock backend (2026-11-15)

**The model this stage was designed around no longer exists.** Llama 3.2 1B Instruct
reached end of life on Bedrock on 2026-07-07, and so did 3.2 3B. The whole point of
using 1B on both sides was to control for quality and isolate the backend; that is now
impossible. The smallest Llama Bedrock still serves is 3.1 8B, against `llama3.2:1b`
locally — 8× the parameters, so any comparison between them measures model *and*
backend at once. `RESULTS.md` labels it as different models, as the stage plan required.

**The cheaper fix nobody asked for: move the local side, not the remote one.** Bedrock's
floor is 8B, but Ollama will happily run `llama3.1:8b`. Pulling that locally restores a
genuine like-for-like comparison — same weights, same prompt set, one side local and one
side billed — and it is a `ollama pull` plus a `GATEWAY_TIER_FAST` change, no code. I
have not done it: it changes Part 1's local baseline model, which every earlier table in
`RESULTS.md` is measured against, and that is a decision about the write-up rather than
a gap in the code. Worth deciding before the cost table is built, because it is the
difference between "Bedrock costs N× local" and "a 70B costs N× a 1B, also one is remote".

**Bedrock's own index page is not an availability signal.** "Models at a glance" still
links Llama 3.2 1B and 3B; both per-model cards say EOL and that calls fail with
`ResourceNotFoundException`. I nearly recorded the index listing as confirmation. The
per-model card is the authority, and it is the one with the dates on it.

**Region availability is per-model and asymmetric, which is a config trap.** Llama 3.1 8B
is in-region only in `us-west-2`; Llama 3.3 70B only in `us-east-2`. Anywhere else the
geo inference id (`us.meta.…`) is required. So a tier string that works in one region
fails in another, and the failure is a model-not-found rather than anything that hints at
the real cause. Noted in `RESULTS.md` next to the ids.

**Why async, concretely.** Using `boto3` in a thread would have made Stage 1's rare leak
routine: a synchronous `converse_stream` drained from a worker thread cannot be
cancelled, so every disconnect would bill for a full generation. With `aioboto3`, closing
the event stream closes the connection, which gets us at least the finalization-driven
behaviour measured on Ollama. `generate_stream` closes the stream in a `finally`, and
there is a test that an early-exiting consumer closes it. Whether Bedrock then *stops
billing* is untested and is the measurement that matters most here.

**What the unit tests do and do not prove.** 33 tests cover the Converse mapping: system
messages to `system` rather than the message list, `inferenceConfig`, usage translated to
the `prompt_tokens`/`completion_tokens` keys the other backends use, usage arriving in a
`metadata` event *after* `messageStop` (which is why `messageStop` is not treated as the
end of the stream), empty deltas not counted as tokens, and the event stream being closed
on early exit. All of it against synthetic events. The contract itself is unverified —
if Bedrock's event shapes differ from the documented ones, every one of these tests still
passes. The one real check I could make: constructing an actual `bedrock-runtime` client
via aioboto3 and confirming it exposes `converse` and `converse_stream`, which it does,
and that the docs' own Converse example matches the argument shape I build.

**`health_check` lied until I looked at it.** Building a Bedrock client succeeds with no
credentials at all, so the first version reported the backend healthy on a machine that
cannot call AWS. It now resolves credentials explicitly and returns False when none
exist — verified, since this machine is exactly that case. It still does not prove the
model is callable or the caller is authorised, because that would mean paying for a
health check; `/health` green means "configured", not "reachable".

**Reaching Bedrock without pointing a tier at it.** The stage said Bedrock should be
reachable when a client names a Bedrock model id, but a registry built only from
configured tiers has no Bedrock client to hand such a request to — it returned a 503. The
rule now is that setting `GATEWAY_AWS_REGION` is the operator opting in, and that builds
the client even with all tiers local. Clients name it as `bedrock:<model-id>`; there is
deliberately no heuristic that guesses whether a model id "looks like" Bedrock, because
guessing wrong sends a request somewhere that charges for it.

**A stale container made a routing test look like a routing bug.** `bedrock_compare.py`
cell (b) sent `bedrock:<id>` and the request arrived at Ollama. That was the compose image
still running Stage 1 code, which read the whole string as a model name. Against the new
code the same request is a 503 naming the kinds that were built. Same family of mistake as
the Stage 1 port collision: the thing answering was not the thing I was editing. Checking
`X-Routed-Backend` on the response is the cheap way to tell.

**Unsure / flagged:** the `llm_tokens_streamed_total` counter suggested after Stage 1 is
deliberately not in this PR — it would give cancelled requests a non-zero lower bound on
dashboards, but it is independent of Bedrock and this change is already large. The
`/v1/models` endpoint now merges configured tier models with whatever each backend can
enumerate, because Bedrock cannot enumerate itself from the runtime client; that is a
behaviour change to an endpoint nothing in the benchmarks reads, and it is untested
against a real multi-backend setup.

**Untested edge, carried over from Stage 1 review:** if the client disconnects between
`return StreamingResponse(...)` and Starlette's first `__anext__`, the generator body
never starts, so its `finally` never runs — the slot, `IN_FLIGHT`, and both spans leak,
and `llm_requests_cancelled_total` does not count it. The window is a few microseconds,
so n=90 would not have seen it and did not. Not fixed, not measured. The
`http.disconnect`-listener mechanism named in `RESULTS.md` would close this too, since
cleanup would no longer live inside the generator being cleaned up — one more reason
that is the right shape when it is built.

**The TestClient event-loop bug is fixed, measured rather than predicted.** The
mechanism was as described in review: `backend = _make_backend()` ran at import, so the
`httpx.AsyncClient` and its pool were created outside any event loop, and TestClient
drives each request through its own short-lived loop — a pooled connection from request 1
belonged to a loop that was gone by request 2, which is why it was intermittent rather
than constant. The Stage 2 registry builds clients inside `lifespan`, on the running
loop, and `with TestClient(app):` is what runs `lifespan`. Verified: four consecutive
requests alternating sync and streaming through one TestClient all return 200, where
before the second could 500 with `Event loop is closed`.
`tests/test_bedrock.py::test_registry_is_built_in_lifespan_and_closed_after` pins it with
a fake backend, so it does not need a live Ollama.

## Stage 2 follow-up — review fixes and the local 8B cell (2026-11-15)

**The 8B fits, and the honest version of "fits" has three parts.** Metal, full offload
(`offloaded 33/33 layers to GPU`), 6.87 GB resident against 17.3 GiB of VRAM — so the GPU
was never the question. System memory was: the machine was *already* swapping ~12.8 GB
before `llama3.1:8b` was pulled, and the run pushed swap to 17.7 GB with free memory down
to 20%. So the 8B latency figures (e2e p50 1.899 s, 2.8× the 1B) are an upper bound for
this host rather than a property of the model. Recorded as the result, since that is what
was asked for; worth re-running on a quiet machine before anything leans on the ratio.

**An unasked-for finding that affects the cost table: the same prompts are not the same
number of input tokens across models.** The ten fixed prompts tokenize to 346 prompt
tokens on `llama3.2:1b` and 196 on `llama3.1:8b` — different chat templates and
tokenizers. Any "cost per 1k requests for the measured prompt set" is therefore
per-model, not per-prompt-set, and comparing two models' costs on "the same prompts"
silently compares different input-token counts. This is an argument for reading cost from
reported `usage` per cell, which `bedrock_compare.py` already does, and never computing it
once and reusing it.

**The token-metric fix is the kind of change that could have silently rewritten history.**
`TOKENS_GENERATED`/`THROUGHPUT` now prefer `usage.completion_tokens` over the delta count.
On Ollama those are equal, so Part 1's numbers are untouched — but "should be equal" is
not evidence, so it was checked against a running server: one 60-token request moved the
metric by exactly 60, which matched both the reported usage and the content-chunk count.
The 1B latency cell also reproduces the earlier run on the new build (0.204/0.678 against
0.202/0.663). The fallback is load-bearing in one specific place: a cancelled request
never receives the final chunk, so usage never arrives and the delta count is all there is.

**`_bedrock_config`'s docstring was confidently wrong in the safe direction**, which is
the easy kind to leave in. It claimed retries were left alone to avoid paying twice for a
retried generation, while the code asks for standard mode (three attempts). The behaviour
was fine — botocore retries throttles and pre-response failures, and a mid-stream failure
is surfaced rather than retried, so a retried attempt generated nothing billable — but the
comment described a decision that had not been made. Docstring now says what the code does.

**The lifecycle check is the gateway's answer to this stage's main finding.** Nothing told
us Llama 3.2 1B was being retired; at EOL, calls just start returning
`ResourceNotFoundException`. Now every `bedrock` tier gets a `GetFoundationModel` lookup at
startup (control-plane, not inference, so no bill) and one log line each: info when ACTIVE,
**warning** when LEGACY, warning with the error when the call failed. It never blocks
startup — the runtime role may well not hold `bedrock:GetFoundationModel`, and refusing to
serve because a label could not be read would be worse than not knowing. Needs a second
client (`bedrock`, not `bedrock-runtime`), built lazily on the same exit stack. Tested with
an injected client, including the permission-denied and missing-field paths, plus a test
that a fully local configuration makes no AWS call at startup at all. **Untested against
the live API**, like everything else Bedrock-side.

**The credential guard flagged its own source first.** `bedrock_compare.py` now refuses to
run if AWS credentials appear in `.env`, `docker-compose.yml`, or any tracked file — but
the first version matched the literal strings in its own help text and abort message, and
would also have flagged `AWS_REGION: "${AWS_REGION}"`, which is correct passthrough rather
than a leak. Both now pass: it skips itself, ignores `${...}` and `<...>` placeholders and
empty values, and always flags key material (`AKIA…`, `ASIA…`, `aws_secret_access_key=`).
Verified in all three directions — clean repo runs, a planted `.env` aborts, commented
examples in compose do not fire. A guard that cries wolf is a guard people learn to skip.

**Unsure / flagged:** the 8B cell was measured with both local models resident at once
(1B 1.3 GB + 8B 6.87 GB), because one invocation runs both cells. That is additional
memory pressure the single-model runs did not have, and it is the configuration the tier
mapping implies anyway, so it was not separated out. If the 8B numbers get used for
anything load-bearing, run it alone first and compare.

**Next, when credentials arrive** (`AWS_PROFILE=serving-stack` in the launching shell,
never in `.env` — the guard above enforces that). Each its own run directory, n=10, c=1,
`max_tokens=120`, same prompt set:

1. Bedrock direct, 8B — cell (a).
2. Bedrock via the gateway, 8B — cell (b). Overhead is (b) − (a), reported with both p50s,
   the region and the hour. Bedrock latency drifts, so no averaging across hours.
3. Both cells again for whichever `powerful` model the startup lifecycle check reports
   ACTIVE in the configured region.
4. Disconnect cell on Bedrock, 8B, `disconnect.py` shape (read 1.0 s, drop the socket,
   `max_tokens=400`). Billed tokens come from Bedrock model invocation logging to
   CloudWatch Logs for the run window (per-invocation output token count), or failing that
   the CloudWatch `OutputTokenCount` metric for the model id. Report billed-after-close as
   tokens and as dollars per 1k disconnects. Until this runs, the cost table keeps its
   "cancellation cost: untested" row.
5. Prices from the pricing page in a browser with the Meta tab selected — it is
   JS-rendered, which is why fetching it returned only Llama 2 rows. Screenshot it, check
   the screenshot for account details before keeping it, and record price, date, URL.
   Cost per 1k requests from reported `usage`, per model, not per prompt set.

**On the 8B cell — unified memory means swap can reach the generation, not just the
host.** Calling the 17.3 GiB "VRAM" is a convenience; on Apple Silicon it is the same
physical memory the OS is swapping out of. So host swap pressure is not merely noise
around the measurement — it can touch the pages the model is generating from. That is a
second, stronger reason to treat 1.899 s as an upper bound rather than this model's
latency on this machine.

*Rerun condition, recorded so it is not re-litigated later:* if the balanced-vs-powerful
comparison ever rests on this cell, rerun it with everything else quit and the 8B resident
alone — same n=10, c=1, `max_tokens=120`, same ten prompts — and compare against
`run-local-8b-20261115-221501/`. Until that is done, any ratio derived from this cell
carries the swap caveat with it.

**On 346 vs 196 prompt tokens: it is the chat template, and the mechanism is more
specific than "llama3.2 adds a preamble".** Verified by diffing `ollama show --template`
for both models, then confirmed against the running gateway.

Both templates contain the `Cutting Knowledge Date: December 2023` line, so the
difference is not that one has it and the other does not — it is *when* each emits a
system block at all:

- `llama3.2:1b` opens `<|start_header_id|>system<|end_header_id|>` **unconditionally** and
  always emits the cutoff line, whether or not the request has a system message or tools.
- `llama3.1:8b` wraps the entire system block in `{{- if or .System .Tools }}`, and keeps
  the cutoff line inside the `{{- if .Tools }}` branch. With neither a system message nor
  tools — which is every prompt in this set — it emits **no system block whatsoever**.

Measured on the gateway with one identical prompt, `max_tokens=4`:

| | `llama3.2:1b` | `llama3.1:8b` | difference |
|---|---|---|---|
| no system message | 32 | 17 | **15** |
| with a system message | 35 | 25 | 10 |

15 tokens per request is exactly the aggregate gap: (346 − 196) / 10 = 15. The gap
narrows to 10 once a system message is present, because the 8B then emits a block too
while the 1B still carries its unconditional cutoff line. Same Llama 3 tokenizer in both;
the tokenizer was never the variable.

**Consequence, stated plainly: Converse applies its own template server-side, so local 8B
and Bedrock 8B will also see different prompt tokens for an identical request.** The
like-for-like cell is therefore "same weights, different prompt", not "same weights,
different hosting". It is still the best controlled comparison available — the weights are
the expensive variable and they are held fixed — but the write-up must not claim the
prompt is identical, and cost-per-request must come from each cell's own reported `usage`.

**Carried into Stage 4 before it is built:** the quality eval must record **prompt token
count per prompt per cell**, alongside the pass/fail. Without it, a tier difference and a
template difference are indistinguishable after the fact, and the only way to tell them
apart is to re-run everything. With it, "did the 70B do better, or did it just receive a
different prompt" is answerable from the saved records.

## Stage 3 — policy routing and fallback (2026-11-16)

**The precedence table, as it ended up:**

| Order | Source | Beats | Under `local_only`, if it resolves to a non-local backend |
|-------|--------|-------|-----------------------------------------------------------|
| 1 | a named `model` | everything | **403** — never re-routed, so refused instead |
| 2 | `routing.tier` | the policy, classify() | **403** |
| 3 | the key's policy, when it names a tier | classify() | **403** |
| 4 | `classify()` | — | **downgraded** to the nearest local tier, logged |

Two things in that table are decisions rather than consequences, and both could have
gone the other way:

*`routing.tier` beats a tier policy.* So a key whose policy is `fast` can still ask for
`powerful`. That makes a tier policy a **default, not a cap** — which is the right
reading of "then the policy" in the precedence, but it means a tier policy is not a
spend control. `local_only` is the spend control, and it is deliberately not
expressible as a tier so it cannot be overridden the same way.

*Automatic routing is downgraded, everything else is refused.* The asymmetry is the
point: automatic routing was never promised a particular tier, so rewriting it keeps
faith with the client. An explicit request was promised exactly what it asked for, so
the honest answer is 403 with the tier and the policy named. Silently serving a cheaper
tier would be the quality-side mirror of the paid-backend leak — and the harder one to
notice, because nothing fails, the answers just get worse.

*The downgrade goes down, not sideways.* `_first_local_tier` walks from the requested
tier **downwards** through `fast → balanced → powerful`, so a blocked `powerful` becomes
`balanced` if that is local, not `fast`. A downgrade should cost capability, never add
it.

**A misspelt policy refuses startup.** `GATEWAY_API_KEYS="k=localonly"` raises rather
than defaulting to `auto`, because defaulting would hand that key exactly the paid
backends it was configured not to reach, and nothing downstream would look wrong. This
is the one place in the gateway that refuses to boot on bad config, and it earns it.

**Policies live on the key, after an `=`.** `GATEWAY_API_KEYS="k1,k2=local_only"`.
`=` rather than `:` because `:` already separates kind from model everywhere else, and a
key is far more likely to contain a colon than an equals sign. Part 1's plain
comma-separated list still parses, every entry defaulting to `auto`.

**Policy is `auto` whenever auth is off**, which is the shipped default. A policy
attached to an unauthenticated caller is theatre: anyone could choose their own by
omitting the header.

### What surprised me about fallback

**The specified 10 s kill measured nothing, twice, and looked like a clean result.**
Both repeats reported 24/24 succeeded and zero fallbacks. Nothing in that output says
"your kill was too late" — it reads exactly like "fallback never fired", and if I had
stopped there I would have written up a broken mechanism as a working one, or a working
one as broken, with equal confidence. The giveaway was the loader printing `wall 10.18s`
next to `killed at +10.17s`. The run is kept, and the loader now prints
`kill landed mid-run: yes/no` precisely so this cannot be read past again. The cause is
mundane: `max_tokens=400` does not mean 400 tokens, it means *up to* 400, and these
prompts finish in ~60.

**`bench.py` could not answer the question.** It records latency but not which backend
served each request, so "p50 of fallen-back requests vs normal" is unanswerable from it.
That is why `fallback_load.py` exists: it records `X-Routed-Backend` per request and
kills the primary itself, so the kill is correlated with the requests rather than raced
against them by a background `sleep`.

**The post-first-byte case produced better evidence than a dedicated test would have.**
I expected to have to construct a case where a request fails mid-stream. The kill
produced 6 of them for free (4 and 2), and they are unambiguous: HTTP 200, a recorded
TTFT of 0.19–0.34 s, then an in-band `incomplete chunked read`, and **not one of them
fell back**. `llm_fallbacks_total` moved by exactly the count of requests with no TTFT
yet. That is the invariant stated as a measurement rather than as a comment.

**Falling back is cheap here, and that number is the least trustworthy one in the
table.** +0.52 s and +0.19 s on p50 across two repeats — a refused connection plus a
second prefill, between two servers on one machine. The between-repeat spread is larger
than the effect. The number worth having is the remote one, and it is untested.

**Unsure / flagged:** there is no timeout-triggered fallback. A backend that is *slow*
rather than dead will hold the request until `request_timeout` (120 s) and only then
fall back, which at that point is far past useful. A per-attempt budget shorter than the
whole-request timeout is the obvious fix and is not implemented. Also untested: fallback
across a real network partition, and policy routing under load — the `local_only` tests
are all unit-level.

## Stage 4 — quality per tier, local tiers (2026-11-16)

**The 8B is worse than the 1B at code, and the reason is formatting, not capability.**
70% → 60%. The two lost prompts are both "output only JSON": the 8B answered correctly
and then kept explaining, 113 and 77 completion tokens against the 1B's 22 and 12, so the
JSON check failed on the surrounding prose. That makes this column a measure of
instruction-following as much as of ability, which is worth saying out loud before anyone
reads "bigger model, lower score" as a surprise about model quality. Untested whether a
stricter prompt or a JSON-mode request reverses it — and if it does, that is a finding
about the eval, not the models.

**`powerful` is unreachable for this workload, not merely unused.** Zero of 30 prompts
contain any of the 25 complexity keywords, and the longest is 33 words against a 120-word
threshold. So every decision is the 20-word boundary, 22 prompts go to `fast`, 8 to
`balanced`, and the keyword half of the heuristic contributes **nothing at all**. The
cheap outcome, arrived at by accident: `reason-03` goes to `fast`, which scored 0/2 on
graded reasoning.

**My own eval set does not exercise the heuristic's known failure mode.** The
substring-containment false positives pinned in `tests/test_router.py` — "analyzer"
matching "analyze", "designer" matching "design" — never fire here, because no prompt
contains those substrings. I wrote the prompts to be a realistic mixed workload and
separately know the router has that bug, and did not connect the two until reading the
`auto` column. The 0 in the `powerful` column is therefore not evidence the heuristic is
safe; it is evidence this set does not test that path. A deliberate adversarial prompt or
two would fix it, and would also change the routing distribution, which is why it is
flagged rather than quietly added after the fact.

**The 15-token template gap reproduced exactly at scale.** 47.5 vs 32.5 mean prompt
tokens across 30 prompts, against 32 vs 17 measured on one prompt last stage. 450 tokens
of difference for identical inputs, same tokenizer, purely because `llama3.2`'s template
emits an unconditional system block and `llama3.1`'s does not. This is the clearest
argument for the per-cell token column being mandatory rather than nice to have: a
per-token cost comparison between these tiers would silently compare different inputs.

**Rubrics are recorded, not guessed.** 8 of the 10 reasoning prompts are rubric checks,
and the runner returns `None` for them rather than attempting a grade. The cost is an
honest two-prompt-wide graded reasoning column; the alternative was a plausible-looking
rate built on the runner's opinion of its own output. Flagged in `eval/README.md` so the
narrow column is not mistaken for a measurement.

**On the 1B-resident caveat, which this run avoids.** Nothing was resident at the start,
and Ollama evicted the 1B when the 8B loaded — `api/ps` showed only `llama3.1:8b`
afterwards. The runner does all of one tier then all of the next, so the 8B cell ran with
the 8B alone, unlike the latency cell where both were resident. That is the cleaner
configuration, and it happened by Ollama's choice rather than mine. Swap still grew
14.67 → 18.22 GB, which does not qualify pass counts but does qualify the latency numbers
sitting in `results.json`.

**Unsure / flagged:** single run per tier, `temperature=0`, no repeats — so no
variance figure, and `temperature=0` is not fully deterministic across a batched backend
anyway. The regex checks are hand-written and loose where the prompt does not demand
terseness; a model could pass `fact-05` by saying "time to first token" inside an
otherwise wrong answer. And the graded rates are not comparable across categories, which
is exactly why there is no blended number.

## Stage 3 follow-up — observability for the decisions (2026-11-16)

**A downgrade now has a counter, and the reason is the Stage 1 lesson applied early.**
`llm_policy_downgrades_total{from_tier,to_tier}`. `X-Model-Tier` already reported the
tier that *served* the request, which is right, but it means the tier that was *asked
for* left no trace at all once the log line scrolled away — exactly the shape of the
disconnect defect in Stage 1, where 60 cancelled requests produced no metric. Caught here
by analogy rather than by measurement, which is the cheaper way to catch it.

**Two legal settings that are dangerous together.** Auth off is the shipped default; a
paid tier is a deliberate choice. Together they mean any caller who can reach the port
can spend money — and because a routing policy attaches to an API key, there is no key
and therefore no policy that can stop them. `remote_tiers_configured_without_auth` is now
its own warning event rather than a sentence inside the existing one, so it can be
alerted on. Tested in all four combinations.

**The 401/403 fallback decision, written down because it could reasonably go either
way.** A backend auth failure *does* fall back. Credentials are per backend, not per
request: a 401 from Bedrock says this gateway's AWS credentials are wrong, and says
nothing about whether the next backend — often with separate credentials, or none, for a
local one — can serve the request. Not falling back would let one misconfigured backend
take down a tier that has a working fallback behind it. The cost of being wrong this way
is bounded and visible: a second failed attempt, and a
`llm_fallbacks_total{reason="upstream_error"}` series that makes a chain-wide auth problem
obvious. The cost of the other way is a tier that is down while a healthy backend sits
unused. **Untested against a real 401** — no credentialed backend exists yet.

**The fallback table's baseline moves between repeats and the reason is the test rig.**
"normal" p50 is 0.953 s in repeat 1 and 1.364 s in repeat 2, with nothing in the request
path changed. Both Ollama servers share one Metal device, so they contend for the same
GPU, and the kill changes how much. Only the within-repeat normal-vs-fell-back comparison
is valid; neither column is comparable across repeats, and 0.953 s is not this machine's
uncontended baseline — the single-server figure for the same model is 0.678 s. Noted in
`RESULTS.md` next to the table, because a reader would otherwise reasonably read those
two numbers as a trend.

## Stage 4 follow-up — grading, and what the split revealed (2026-11-16)

**Hand-grading reversed the code finding, and the earlier version was wrong in a way
that sounded insightful.** I had written "the 8B is better on facts and worse on code"
from the mechanical column, with a tidy explanation about chattier models failing
format checks. On content the 8B is **10/10 against the 1B's 8/10** — strictly better,
and perfect. It only loses on following the output instruction. Worse, two of its four
mechanical failures are not the model at all: `code-04` answered `` `-L` `` and my regex
required whitespace before the flag, and `code-08` answered `git log --format=oneline`,
which genuinely prints one line per commit, while my regex demanded the literal
`--oneline`. So the mechanical column understates both tiers, and the story I told about
it was built on two of my own bugs. The checks stay as committed at `1bad7ca` — loosening
them after seeing results is how an eval stops measuring anything — and `grades.jsonl`
records where they are wrong.

**The lesson generalises past this table:** a single mechanical column that mixes "is the
answer right" with "did it do as it was told" will attribute every failure to capability,
because that is the only story the number can tell.

**The 1B scored zero on reasoning, all ten.** Not a narrow miss. It got p50-vs-p99
backwards, invented $10,000-vs-$1,000,000 arithmetic for two equal token totals, and
explained differing prompt-token counts with "the 8B generates more nuanced prompts". The
router sends 4 of the 10 reasoning prompts to exactly this tier.

**Grades carry the hash of what was graded, and `report.py` checks it.** A grade silently
attached to a different completion is worse than no grade, because it looks like evidence.
0 stale, 0 orphaned on this run. Grader is me, by hand, named in the file and in
`eval/README.md`; no model-as-judge, so the reasoning column is a human opinion with its
reasons written down rather than a model's opinion of its own output.

**The adversarial set lands 5 of 5 on `powerful`** — four-word questions like "the
designer left early" routing to the most expensive tier. Separate file, separate table,
never merged into the 30-prompt results. Side by side with 0 of 30 genuine reasoning and
code prompts reaching `powerful`, that is the finding in full: the heuristic is matching
substrings, not reading intent.

**Carry into the write-up:** on this workload the router has a tier it never uses — no
prompt reached 120 words or matched a keyword — so the expensive tier's cost is set
entirely by the keyword list, not by the workload.

**The 8B ran alone by Ollama's choice, not by the runner's.** Nothing was resident at the
start; the runner does all of one tier then the next, and Ollama evicted the 1B when the
8B loaded (`api/ps` showed only `llama3.1:8b` afterwards). That is the cleaner
configuration, but **nobody should rely on the ordering**: it is the scheduler's eviction
policy, not an arrangement the eval makes or asserts. If a future run needs the 8B alone,
make it so explicitly rather than assuming this repeats.

**Grading went to two graders, and the session's column lost the one disagreement.**
Author and session agreed on 55 of 56. The exception is `code-02` [fast] content: the
model emitted `from typing import Add` — which does not exist — above a correct function
signature. The session passed it on the grounds that the requested artifact (the
signature) was right. The author failed it: the prompt asked for code, and code that
raises `ImportError` on line one is not correct code. The author's reading is the result
and is the better one.

Worth noting *why* the session got it wrong, because the mechanical check got it wrong
the same way: both graded the fragment the prompt named and ignored the rest of what was
emitted. The regex looked for the signature and never saw the broken import; I did the
same thing in prose. A narrow question asked twice gives the same wrong answer twice, and
two sources agreeing is not corroboration when they share the error.

**And the sentence I was asked to add turned out to be false.** The review asked for "the
mechanical column understates both tiers" next to the quality table. The author's grades
do not support it: the checks understate `balanced` by 2, but for `fast` they are wrong
twice in opposite directions — a false FAIL on `code-08` and a false pass on `code-02` —
and land on 7/10 either way. A check that is wrong twice and right in total is worse than
one that is simply wrong, because nothing in the number invites a second look. RESULTS now
says "wrong in four places, in both directions" instead.

## Stage 1b — disconnect with a request queued behind it (2026-11-22)

**Stage 1's "1 in 110" turned into 4 in 20, and the consequence got much worse.** Stage 1
saw one request out of 110 run to full `max_tokens` after its client left, and recorded
it as evidence that cleanup is not guaranteed. At one gateway slot with a request queued
behind, the same fault showed up in 4 of 20 pairs — and this time it did not just waste
tokens, it **held the gateway's only slot for 101 to 155 seconds**. B sat on the
semaphore the whole time. Ollama, meanwhile, had finished generating all 400 tokens
within ~3.4 s and logged no cancellation at all, because by the time the gateway closed
the stream there was nothing left to cancel.

The giveaway was in the gateway's own log once it carried a timestamp:
`request_cancelled duration_s = 101.125` against `0.228` for a normal pair. The `finally`
ran, and ran correctly. It ran a hundred seconds late.

**Why the rate differs between the two experiments is not established.** Stage 1 ran at
4 slots with nothing queued; this runs at 1 slot with a request waiting. Whether the
queued request changes the reference graph, or 4-in-20 and 1-in-90 are the same rate
seen through different sample sizes, is untested. The 101/122/136/155 s spread fits a
cyclic collector running on its own schedule and does not fit the 120 s
`request_timeout`, which would cluster — but no reference-cycle dump was taken, so what
holds the generator is a hypothesis, not a finding.

**It also corrects something Stage 1 said.** Stage 1 concluded "the semaphore release was
never the problem", and at 4 slots with an empty queue that was true and measured. At 1
slot with a request waiting it is false — not because the release is wrong, but because
it cannot run until the generator is finalized. The release was never the problem; the
*precondition* for the release is.

**The ordering question is below the measurement's resolution, and saying so is the
result.** The gap between B's admission and Ollama's cancel has a p50 of −3.6 ms, which
would read as "B is admitted before Ollama stops". But the cancel stamp comes from a
10 ms log poll that biases it late — precisely the direction that produces that sign. A
3.6 ms effect measured with a 10 ms instrument is not a measurement. The clock offset
(±1.5 ms, NTP-style against `/health`'s new `now_ms`) is not the limiting term; the poll
is. `--log-poll-ms` now exists to tighten it; it has not been run.

**The question survived the unresolvable part, which is why it was designed that way.**
B's `ollama.unattributed_ms` needs no cross-process clock at all: Ollama's own accounting
of how long B waited inside Ollama. Disconnect p50 1.3 ms against control p50 2.8 ms — B
waits *less* after a disconnect, not more. Had the slot release been handing B to a
backend still working on A, that number would rise. Worth remembering as a design habit:
the figure that did not depend on aligning three clocks is the one that answered the
question, and the two that did are the ones reported as inconclusive.

**Instrumentation added for this, useful beyond it:** a `req_id` on every request, echoed
as `X-Request-Id` and carried through every log line for that request. Without it two
concurrent requests for the same model are indistinguishable in the log, which is exactly
the case this experiment had to take apart. Also `slot_acquired` (the end of
`llm.queue.wait`, logged rather than only traced), `backend_stream_closed` with how long
`aclose()` took, millisecond stamps on `request_cancelled`, Ollama's phase timings on
`request_completed`, and `now_ms` on `/health` so a caller can measure the clock offset
rather than assume it.

**Unsure / flagged:** one configuration only — 1 slot, `llama3.2:1b`, `max_tokens=400`.
Whether the late-finalization rate moves with slot count, model size or token budget is
untested, and 4 of 20 is a wide confidence interval on a rate. `aclose()` itself costs
0.002 ms p50, so nothing here argues against calling it; the cost is in *reaching* it.

## The disconnect fix — follow-ups (2026-11-23)

**Which disconnect path is live, and why the version numbers alone mislead.** uvicorn
0.32.0 reports ASGI `spec_version: "2.4"` in both `h11_impl` and `httptools_impl`. At
2.4+ there is no `listen_for_disconnect`: a disconnect arrives as an `OSError` from
`send()` (uvicorn raises `ClientDisconnected(OSError)`) and unwinds by exception rather
than by scope cancellation. So on the version numbers, our live path should be that one.
It is not: `spec_version` appears **nowhere** in starlette 0.38.6, which always uses the
task-group cancel. The `DEBUG_SAVEALL` census settles it independently — **158
`CancelledError` objects**, which the exception path would not leave behind. Two signals
agreeing is what makes the n=59 validation relevant: it ran on the path that actually
fires.

**The upgrade is the risk, not the current code.** A starlette release that reads
`spec_version` moves this stack onto the untested path with no change on our side. Hence
the pin, and the pin's comment says to re-run `run_queued_disconnect.sh`, not just the
test suite — the 0/59 result is a real-server measurement and a green suite does not
substitute for it.

**The `OSError`-from-`send()` tests failed first, and the fix was innocent.** The
exception comes back **wrapped in an `ExceptionGroup`**, because `stream_response` runs
in starlette's anyio task group. My first version caught bare `OSError`, so the test
errored while `backend_stream_closed` was plainly in the log. A negative control settles
that the tests are not vacuous: with plain `StreamingResponse` the same scenario leaves
`backend_closed=False, slot_returned=False`.

**Someone has already reported this upstream.** [Kludex/starlette PR #3685, "Close
`StreamingResponse` iterator on disconnect"](https://github.com/Kludex/starlette/pull/3685)
— **open, not merged** at the time of writing. It closes the body iterator around both
HTTP paths before the background task runs, and covers the same three cases we do:
spec_version 2.0 disconnect, spec_version 2.4 send error, and outer cancellation. So this
is a known framework gap rather than something peculiar to this gateway, and
`ClosingStreamingResponse` is the local version of a fix that may eventually land
upstream. Nothing filed from here.

**Their shielding is better than mine, and it is a real cost difference.** They shield
the close *only* when an exception is propagating, and close unshielded on normal exit,
explicitly "to avoid creating a `CancelScope` on every response". I shield
unconditionally, so every streaming response pays for a `CancelScope` it will never use.
Measured earlier: the cleanup path has no cancellation checkpoints in the normal case, so
the shield is doing nothing there. Worth adopting; not done, because it is a
micro-optimisation on a path that has just been stabilised and I would rather change one
thing at a time. **Untested either way** — no measurement of what a `CancelScope` per
response costs.

**OTel's `Failed to detach context` is fixed rather than carried.** It was two ERROR
lines per cancelled request, pre-existing (8 in the Stage 1b run, 8 in the gc test) but
about to become routine once external closing was the normal path. Cause: `use_span`
held across the `yield`s in `event_stream`. Its exit resets a contextvar token, and a
generator closed from another task resets it in a different Context, which raises.

The fix cost exactly what I guessed it might, so it is worth recording that the first
version was wrong: removing the managers took the errors to zero **and dropped
`trace_id` from `request_completed`**, because the log filter reads
`get_current_span()`. Spans are now attached only around non-yielding sections — the
first-token event, the completion recording, the in-band error, and the cleanup's own two
log lines. All four lines carry `trace_id` again, with zero detach errors.

Parentage was never at risk: a span's parent is fixed when it is created, and both spans
are created in `_stream_response` where the request span is still attached. Rather than
check Jaeger by eye, `test_inference_span_is_still_a_child_of_the_request_span` asserts
it. That test needed a real SDK `TracerProvider` — with tracing off, the shipped default,
every span is a `NonRecordingSpan` with no parentage, and the first version of the test
failed on `AttributeError` instead of passing vacuously.

**The per-pair waste figure, reconciled — the discrepancy was mine.** An earlier draft
said the baseline wasted "4 tokens across the other 16 pairs", implying ~0.25 per pair
against the validation's ~11, which looked like the fix had made steady-state waste 40×
worse. That 4 was never computed; it was asserted. Recomputed from raw logs under one
rule, the baseline's 16 normal pairs wasted **186, a mean of 11.62**, against the
validation's **11.10**. They agree. Steady-state waste is unchanged, which is the correct
result — it is the harness's own 60 ms settle, and no code change was going to move it.
What the fix removed is the late pairs' **1596**, and the worst pair went from **399
tokens to 12**.

The real lesson is the one about method, not arithmetic: the 1596 and the 4 had been
produced by different procedures, and nothing forced them onto the same rule.
`benchmark/after_close.py` now applies one rule to any run directory and writes
`after-close-by-pair.txt` beside the run, recording **per pair** which source each count
came from. Two runs cannot silently diverge again.

**The shield stays unconditional, deliberately differing from upstream.** Kludex/starlette
PR #3685 shields the close only while an exception is propagating and closes unshielded
on normal exit, to avoid building a `CancelScope` on every response. This gateway shields
every time, for two reasons. The cost is microseconds of scope setup against a request
measured in hundreds of milliseconds, so it is not a trade worth making. And the
unconditional version covers a case the conditional one does not: a shutdown cancellation
arriving in the middle of an ordinary close still lets that close finish, rather than
being cut off because no exception happened to be in flight when it started. Recorded as
a divergence rather than an oversight; nothing queued to change it.

**A timeout below a backend's at-capacity latency is a load balancer, not a timeout.**
The first-byte budget measurement was built expecting to show the cost of a badly chosen
value. It showed the opposite: a 1.0 s budget against a single-slot Ollama whose
at-capacity first byte takes 2.3 s relocated 58% of the tier and nearly *halved* p50 TTFT
(2290 → 1200 ms). The reason is that the fallback target was an idle, identical, unmetered
local server, so "abandon and retry elsewhere" was free. Point the chain at a metered
backend and the same 58% is a bill for work the primary would have finished. The lesson
for the write-up is that a latency improvement is not evidence that a timeout value is
right — it can equally be evidence that the timeout has quietly become capacity routing.

**Fallen-back vs normally-served, within one arm, is a confounded comparison.** A request
falls back precisely because it met a busy backend, so the fallen-back group is the slow
group by selection. I drew the wrong conclusion from exactly that figure (1231 ms vs
587 ms, "fallback is slower") before running the control arm. Arms, not subgroups.

**The budget does not fix stalls; it shortens them.** A backend that accepts and never
answers was already recovered from without any budget — `request_timeout` expires and the
existing classifier treats the read timeout as retryable, so the chain moves on and the
request succeeds. The budget turns a `request_timeout`-length wait into a budget-length
one: 15 282 → 1181 ms measured with the timeout lowered to 15 s. Worth stating precisely,
because "the budget rescues stalled requests" is the easy sentence and it is false.

**A broken timeout hangs rather than fails, so its tests need their own deadline.** The
failure mode of a first-byte budget that stops firing is a test that waits forever on a
stalled backend. Every call in `tests/test_first_byte_budget.py` goes through a 5 s
bounded helper for that reason; with `_budget_for_attempt` stubbed out, the suite reports
4 failures in 16 s instead of stalling. A test that hangs blames whatever ran next.

**`main._queue` is module-level, so an undrained streaming response leaks a slot between
tests.** Four leaks exhaust the default slot count and every later test blocks on
`_acquire_slot` — the suite hangs, and the blame lands on the fifth test rather than the
first. `tests/conftest.py` now resets the semaphore per test and warns when a slot was
left held, which immediately named two pre-existing offenders in `test_policy.py`.

**The budget's window is a configuration choice, not a backend property.** The 2.6 s
at-capacity first-byte figure that made a 1 s budget look reckless was an artifact of
admitting 4 requests against Ollama's 1: the queue sat inside the backend, so the wait
the budget measures contained whole generations of the requests ahead. Setting
`max_concurrent_requests` to the backend's parallelism moved that queue in front of
admission and the same measurement collapsed to 167 ms p50 / 242 ms max — prefill alone —
taking the same 1 s budget from 58% of healthy traffic abandoned to zero. Part 1's two
queues again, deciding the answer to a question that looked like it was about timeouts.

What matching admission does *not* do: make the tier faster. Client TTFT stayed at
~2.6 s because one Ollama slot still serves the same work; the queue moved, it did not
disappear. It also makes an unbudgeted stall worse, because one slot held for the whole
`request_timeout` serialises everything behind it (62 s worst case at 1 slot against 15 s
at 4). The honest claim is that it makes the budget *meaningful*, which is why the
guidance leads with it and then says what it costs.

**"The fallback fired" is not "the gateway hung up".** The stall measurement counted
fallbacks and latencies and looked complete, but every number in it was compatible with
the abandoned backend still holding its socket and still generating for a client that had
gone — Stage 1b's waste arriving by another route. Timing the connection from the
*backend's* side closed that gap: the stall server now records accept-to-close per
request, and the budget arm's p50 of 1014 ms against a 1000 ms budget is independent
confirmation, measured at the other end with no shared clock.

Getting there took two corrections worth keeping. The first detection used
`self.rfile.closed`, which describes the server's own file object and never flips when a
peer disappears without writing; it logged zero abandons across 106 connections that had
certainly been abandoned, and two runs passed anyway because nothing asserted it. The
working check is `select()` for readability plus `recv(1, MSG_PEEK)` — readable with zero
bytes is EOF.

The second: counting closes is still not enough, because a socket the server closes at
its own shutdown closes exactly like one abandoned on time. Verified by holding a socket
open and sending SIGTERM — it recorded 2027 ms, which would have been read as a *late
close* 27 ms the wrong side of the 2 s threshold. Those are now `outcome=shutdown` with
no under/over token and an `expect_absent` in both arms, so a connection the gateway never
closed fails as a leak rather than as bad timing. A test that can only fail one way will
eventually report the wrong cause.


**A fixed check has to be shown to be a fix.** Loosening eval checks after seeing results
is how an eval stops measuring anything, so v1 stays frozen at `1bad7ca`. But that cuts
both ways: a v2 that simply asserts "the four checks are now right" is a claim with the
same shape as the one that was wrong. `eval/replay.py` re-grades the stored v1 completions
with the v2 checks and lines each changed cell up against the author's hand grade. Four
agree; the two that do not are both `code-06`, where v2 is stricter than the author on
purpose; and no cell the author did not flag moved. That last fact is the actual test —
a correction changes exactly the cells that were wrong, and a different eval changes
others too.

The hash on every eval report now covers `run.py` as well as `prompts.jsonl`. The
`python` check type changed how a check is evaluated, not what it says, and the prompts
file alone would have reported the same hash for a different test. Same class of mistake
as `git diff HEAD` skipping untracked files: the thing being verified was right, the
thing doing the verifying had a blind spot shaped exactly like the change.

## Part 3 — queued before the first GPU session (2026-12-19)

**(a) The gateway's default `temperature` (0.7) is not the backend's.** A client that sends
no `temperature` gets 0.7 from `ChatCompletionRequest`'s default and the gateway forwards
that number explicitly, while the same request sent straight to vLLM gets vLLM's own
default (the model's `generation_config`, or 1.0). So "the same request" through the two
paths is not the same request. For Part 3 the load generator sends `temperature: 0` on
both arms, which sidesteps it. The contract question — should the gateway forward only
what the client sent, and let the backend's default stand? — is deferred; it changes
observable behaviour for every existing client and belongs in its own PR with a test.

**(b) Fixed-length outputs are not possible through the gateway today.** `_payload`
forwards `model, messages, temperature, top_p, max_tokens` and nothing else, and the
schema sets no `extra=`, so pydantic silently drops `ignore_eos`, `min_tokens`, `seed`
and `stop`. vLLM accepts `ignore_eos`; `vllm bench serve` uses it. The baseline therefore
lets outputs run naturally and records how many reached `max_tokens` rather than forcing
them, and the direct arm does **not** use `ignore_eos` either, or the arms would differ by
more than the path. Queued for a later iteration of the baseline: forward `ignore_eos` /
`min_tokens` through the gateway (a contract change, same PR shape as (a)), or measure a
fixed-length cell direct-only and say so.

**With lazy KV page commitment, `nvidia-smi` memory is not a measure of KV fullness.** In
0.35.0 the extensible KV cache reserves the whole KV address range up front and commits
physical pages on demand (`vllm/v1/worker/extensible_kv_cache.py`, "commits a prefix of
blocks on demand"). So `memory.used` from `nvidia-smi` rises as pages are first touched and
then stays high; it tells you how much of the cache has *ever* been committed, not how much
is in use now. `vllm:kv_cache_usage_perc` is used blocks over the fixed capacity
(`block_pool.get_usage()`, `num_gpu_blocks - 1`), which is the quantity that answers "is
the cache full". For the KV-saturation experiment the prediction has to be written against
the gauge, and the `nvidia-smi` series kept as what it is: a floor on committed memory.

## Part 3 — smoke run findings (2026-12-19, `run-part3-smoke-20261219-222257`)

**Gateway bug, recorded and not fixed (Part 3 rule): the openai-kind stream parser drops
the usage chunk.** `OpenAICompatBackend.generate_stream` breaks out of the SSE loop on the
first chunk carrying `finish_reason`. The OpenAI protocol — and vLLM — send `usage` in a
*separate, later* chunk with empty `choices`, so the gateway leaves before reading it.
Three consequences, all visible in the smoke: the client gets no usage chunk on the
gateway path (direct: 256/256 from usage; gateway: none), the gateway's own
`request_completed.tokens` is the content-delta count wearing the backend-count label
(`_completion_tokens` falls back silently), and the client sees `finish_reason: "stop"`
where vLLM said `"length"`, because the gateway's final chunk hardcodes it. Part 2's
README line "token metrics use the backend's count" is therefore true for Ollama and
false for the openai kind. Queued as a gateway fix with a test that feeds the parser a
finish_reason chunk followed by a usage chunk. For Part 3, `part3_load.py` records
`tokens_source=usage|chunks` per request and the cell report says which it used; the
baseline's gateway cells will report chunk counts and say so.

**vLLM 0.35.0 serves Llama through the Transformers modeling backend by registry.**
`models/registry.py:810` maps `"LlamaForCausalLM"` to `("transformers",
"TransformersForCausalLM")`; the log says `Resolved architecture: LlamaForCausalLM` and
then `Using Transformers modeling backend.`, with vLLM's own fused layers substituted in
(`Fused: q_proj + k_proj + v_proj -> qkv_proj`). This is the engine's intended default
in this version, not a fallback, but it is a condition every Part 3 number carries, and
`--model-impl` (`auto|vllm|transformers|terratorch`) is explicit in 0.35.0. Recorded as
`model_impl_line=` facts; whether to pin `--model-impl vllm` is decided before the
baseline, not silently.

**The smoke validated with a failed calibration.** `vllm bench serve` exited 1 — it tried
to resolve the *served* model name against the Hub for a tokenizer, under
`HF_HUB_OFFLINE=1` — and the run was still VALID, because the only calibration expectation
was "not skipped for the deadline". A tool that ran and failed is a failed tool: the
expectation `calibration_rc=0` is now declared whenever a plan has a calibration cell, and
the tokenizer is passed as the local snapshot path.

**Cold start, measured** (`facts.txt`): function entry → `vllm serve` launch 4.9 s;
launch → `/health` 90.0 s; of which model load 9.8 s (weights 6.1 s, 14.96 GiB), engine
init 39.2 s (compile 16.9 s = Dynamo 8.1 + graph 7.2; CUDA-graph capture 6 s; the rest
KV profiling and warm-up), and 41.1 s unaccounted — process start, imports, the FlashInfer
probe, API-server bring-up. `startup_compile_cache=miss`, cache directory on the
`vllm-cache` Volume. The baseline is the first warm start; the difference is the first
Part 3 number worth having. Also on file: CUDA runtime 13.0 (torch 2.14.0) on driver
620.70.10 / CUDA 13.5; attention `FLASH_ATTN` (FlashAttention 2 — FA3 is Hopper-only);
FlashInfer kernels disabled (no cubin, no nvcc); KV capacity 215,040 tokens = 6.56× the
32,768 context; chat-template probe 41 prompt tokens on both paths.

**The runner dirtied the tree it then required to be clean.** The download session's
ledger row made the first smoke attempt refuse — after the image layer had rebuilt,
because the check sat in the entrypoint body. Now: the ledger is excluded from the image
and the clean check (the runner writes it); the check runs at module import under
`modal.is_local()`, before the app starts; and `*.md` and `predictions/` are excluded
from the image but kept in the check, because a person writes those and the run records
their commit.

**The openai-kind usage bug, fixed, with what it did and did not touch.** The fix is
exactly the protocol: keep reading after the `finish_reason` chunk, take `usage` from the
empty-`choices` chunk that follows, stop at `[DONE]`, and carry the backend's
`finish_reason` into the final tuple so the client sees `length` when the answer was cut
off. `_completion_tokens` already preferred usage; once usage arrives, the token metrics
are the backend's count on every kind. Ollama's `done_reason` and Converse's `stopReason`
are passed through the same way, because the hardcoded `"stop"` was the same bug on all
three. Tests feed each parser the real chunk order, and the metrics test uses a usage
count (300) deliberately unequal to the delta count (3), so the old fallback fails rather
than coincides.

Three questions asked of the smoke's own data: **(a)** did the early break make vLLM count
the gateway's requests as aborted? **No** — `request_success_total{finished_reason="abort"}`
stayed at 0 for the whole run; the gateway's five requests landed as `length`, like the
direct cell's, because the break came after vLLM had finished. **(b)** did any published
Part 1 or 2 number go through the openai kind's stream? The openai kind appears in
RESULTS only as the *fallback* target in Stage 3 and the first-byte-budget runs, and
every number reported there is a count or a latency — TTFT, e2e, how many fell back — not
a token count. The one openai-kind token figure in the repo, "27 prompt tokens either
way" in the README, came from the non-streaming path, which reads `usage` from the JSON
body and was never affected. So no published number changes; the gateway's
`request_completed.tokens` for fallen-back requests was a delta count, numerically equal
to the token count for Ollama's `/v1`, which emits one delta per token. **(c)** do the
other kinds share the bug? No: Ollama reports usage in the same `done: true` chunk it
stops on, and the Bedrock parser already waits for the `metadata` event after
`messageStop`. Only the finish-reason hardcoding was common to all three.

**vLLM 0.35.0 serves Llama through the Transformers modeling backend — pinned and
checked.** `--model-impl auto` is now explicit in the argv and "Using Transformers
modeling backend" is a validity expectation, so the condition is asserted rather than
noticed. There is no native alternative to pin: `registry.py:810` is the only entry for
`LlamaForCausalLM`, and `_VLLM_MODELS` is a union that includes the Transformers table.
vLLM still substitutes its fused QKV projection and its attention backend; the modeling
*structure* comes from `transformers`. Every Part 3 number carries this.

**The engine's counters are the primary output-token count.** Per cell, the before/after
scrapes are differenced for `generation_tokens_total`, `prompt_tokens_total`,
`request_success_total` by `finished_reason`, prefix-cache hits and queries, and
preemptions, written to `cells/<label>/vllm-delta.txt` with the loader's usage and chunk
totals beside them as cross-checks. In the smoke both cells moved `generation_tokens_total`
by exactly 1280 = 5 × 256, matching usage on the direct arm and the chunk count on the
gateway arm. The engine's view is independent of the path and of whether a usage chunk
ever reached the client, which is why it is the one the baseline reports.

**The first smoke run's VALID stands on expectations that did not cover calibration.**
`run-part3-smoke-20261219-222257` carries a `VALID` marker, 35 of 35, and a
`calibration_rc=1` fact. Both are true: the only calibration expectation declared at the
time was "not skipped for the deadline". The run directory is not rewritten — it records
what the run believed about itself, which is the point of writing expectations down
first — and the plan now declares `calibration_rc=0`, so a second smoke cannot validate
the same way.


## Part 3 — second smoke, and the Part 1/2 runs enter the repo (2026-12-19)

**`run-part3-smoke-20261219-230109`: VALID, 40 of 40, calibration exited 0, usage flows
through the gateway.** Both cells report `tokens_source=usage`, and three independent
counts agree exactly on each: the loader's usage total, its chunk total, and vLLM's own
`generation_tokens_total` delta — 1280 = 5 × 256. Client TTFT p50 35 ms direct, 38 ms
through the gateway. `--model-impl auto` resolved to the Transformers backend and the
expectation on it passed. The manifest matched the pull exactly (49 = 49); the streams are
gzipped (vLLM's 1.5 MB → 137 KB). Not publishable — n=5, c=1 — but every mechanism the
baseline depends on has now run once end to end.

**It was not a warm start, and the reason is not what I assumed.** `startup_compile_cache`
read `miss` again. The cache key was identical across both smokes (`377bc0ec61`) and the
`vllm-cache` Volume held that directory before the second run, so persistence and keying
both worked. vLLM still compiled — in 3.98 s instead of 7.17 s, which looks like partial
reuse. The Volume's cache directory held only `computation_graph.py` and
`cache_key_factors.json` — the two files vLLM writes early — and neither
`vllm_compile_cache.py` (the handles vLLM loads from, `compilation/backends.py:155`) nor
`inductor_cache/` (which vLLM keeps under the same base directory,
`compiler_interface.py:30-32`), both written when compilation ends. The session committed
`runs_volume` explicitly and `vllm_volume` never; Modal's background commit caught the
early files and not the late ones. Fixed: the cache Volume is committed the moment vLLM
answers `/health`, and again at the end. The baseline should be the first true warm start. Launch→ready fell from
90.0 s to 75.0 s, but almost all of that is the *unaccounted* phase (41.1 → 28.8 s —
process start, imports, API server), not compilation. A true warm-start number is still
owed.

## 2026-12-20 — run directories enter git; the artifact rule

**History.** Every run directory and transcript from Parts 1 and 2 was kept only on the
machine that produced it until 2026-12-19: `benchmark/out/` had been ignored since the
first runner was written, so `RESULTS.md` cited 27 sources no reader could open. They are
now committed as text. Before anything was changed, all of them were copied byte-for-byte
outside the repository with a SHA-256 for each of 2,012 files; those originals stay local.

**The artifact rule.** Run files are committed as text. Anything binary, or over 1 MB
after gzip, goes to a release asset with its SHA-256 recorded in the run directory.
`benchmark/check_artifacts.py` applies it at the end of every runner and of every Part 3
session: it writes `release-assets.txt` (path, size, gzipped size, reason, SHA-256 per
file) and, for anything not already ignored repo-wide, a `.gitignore` inside the run
directory — because a record alone does not stop `git add`. Across the 43 existing run
directories the only files that fail the rule are Prometheus TSDB snapshots.

**Release assets.** Built with numeric owner and group 0, no owner names, no extended
attributes or AppleDouble files, and `gzip -n` so the header carries no name or time:

| asset | contents | bytes | SHA-256 |
|---|---|---|---|
| `part1-2-prometheus-snapshots-20261219.tar.gz` | 32 runs' snapshots | 15,922,792 | `7562c8c90221a1dbe3f87264dcb2695fbe1fca962271fa73e0a094379f2b1a48` |
| `pathcheck-prometheus-snapshots-20261220.tar.gz` | the three verification runs below | 2,639,183 | `5d4af64c556b0ba56f3aeb33832a9ba9529f2e063f044046dd191cff3b8716e8` |

Every per-file SHA-256 in the run directories was checked against the bytes inside the
tarballs, with no mismatch.

**Two things the rule changed that had been decided otherwise.** The second smoke run
gzipped its two metrics streams in place; under this rule a `.gz` is a binary, so sessions
now leave the streams as text and let the check decide by gzipped size. Run
`run-part3-smoke-20261219-230109` keeps its two `.gz` files (147 KB) as committed — it
predates the rule and run directories are not rewritten. And `REDACTIONS.txt` files are
written only with `--record` and are ignored by git; the counts live here.

**The runner change is paths only, and a fresh run still needed redacting.** The six
runners now set `RUN_DIR` relative to the repository root (each `cd`s there once, first
thing, and never again), so their own output prints `benchmark/out/...`. That was not
enough: `ollama.log`, which the runner copies in, names the model store's absolute path
seven times. So each runner now redacts its run directory before recording artifacts.
`run_queued_disconnect.sh` was re-run to show the disconnect check still reproduces:
`run-queued-disconnect-pathcheck2-20261220-080842`, VALID 7 of 7, 3 of 3 pairs usable, 0
late, slot held at most 60.8 ms, `finally` → B admitted 2.6 ms p50 — against 63.6 ms and
2.7 ms in the published validation run. QUICK mode, three pairs: a mechanism check, not a
measurement.

**The first verification run does not count, and why it is kept.**
`run-queued-disconnect-pathcheck-20261220-080422` is also VALID, but I edited the runner
script while bash was executing it. Bash reads a script incrementally, so the run executed
a file that changed underneath it; it happened to pick up the inserted line cleanly. The
same hazard was written down earlier in this file and I did it anyway. The run is kept,
because runs are, and the clean one above is the evidence; its script was hashed before
and after.

**Predictions are part of a run's conditions.** A plan listed in
`session_lib.PREDICTION_FILES` refuses to start unless its prediction file exists and is
committed, and records that file's last commit in `conditions.json` and `facts.txt`, with
an expectation on it. A prediction file is never edited after its commit.

**The order of redaction, marker and hashes, and what checks it.** Redaction rewrites
text, so it has to run before `validate_run` writes VALID and before the artifact hashes
are recorded. Four runners already had that order. `run_suite.sh` and `run_disconnect.sh`
did not: they call `validate_run` before exporting the snapshot, and the redaction line had
been added at the very end. It now sits immediately before `validate_run` in both; the
artifact check stays after the export so the snapshot is hashed. An order test covers all
six runners.

`run_disconnect.sh` was then run end to end in QUICK mode, its script hashed before and
after: `run-disconnect-ordercheck-20261220-084553`, VALID 5 of 5, both cells 3 of 3
requests disconnected, validity written before the export and the artifact record after
it, 63 snapshot files recorded, no local value in any file. One limit on what that shows:
this run's log slice contained nothing to redact, so it exercises the order and not the
rewriting, which `run-queued-disconnect-pathcheck2` exercised. Three requests per cell: a
mechanism check, not a measurement.

`run_suite.sh` has not been run since the change. It is covered only by `bash -n` and the
order test, so its next run is its end-to-end check.

## 2026-12-21 — Part 3 baseline

**The baseline ran once, VALID, and most of what was predicted held.**
`run-part3-baseline-20261221-002541`, 77 of 77 expectations, 879 s. The gateway costs
under 1% of aggregate throughput at c=1, 8 and 32 and 4–13 ms of TTFT at c=1 and c=8; its
one uvicorn process peaked at a quarter of a core. Numbers and citations are in RESULTS.

**What the predictions got wrong is more useful than what they got right.** vLLM's queue
time was predicted in milliseconds at c=8 and c=32 and measured in hundredths of one, with
nothing ever waiting. TTFT still rose five-fold from c=1 to c=32. So the growth is prefill
work inside running steps, not requests waiting to be scheduled — which matters for the
admission sweep, because "the queue lives inside the engine" was the mental model carried
over from Ollama, and on this engine at these loads there is no queue to move.

**The load generator sends waves, and that decides what its percentiles mean.** It is
closed-loop and every request generates exactly 256 tokens, so requests finish together
and their replacements start together: every c=8 cell is 8 waves of 8, every c=32 cell is
4 waves of 32, in all eight cells. TTFT at c=32 is multi-modal — groups below 125 ms, at
125–199 ms and at 200 ms and over — and between the two direct repeats the middle group
went from 63 requests to 17. The p50 moved from 164 to 202 ms because the median crossed
from one mode to the next, not because anything got 38 ms slower. With 4 waves per cell, a
p50 is a statement about how 4 waves split. The p90 reads the slowest mode and repeated:
250 → 309 and 249 → 306 ms, direct to gateway. So the replicated gateway cost at c=32 is
in the p90, and the p50 difference (+32 and −1 ms) is not used. What assigns a request to
a mode was not established. An experiment that needs a stable median needs mixed output
lengths or open-loop arrivals; this is a property of `part3_load.py`, not of vLLM.

**The throughput overhead is noise by the series' own rule.** Under 1% at every
concurrency, against a 2% threshold. The same sign in both c=32 repeats is a note, not a
finding.

**One streamed delta is not always one token.** vLLM's counter and the usage total agreed
in all 12 cells; the loader's chunk count was 2 short in two direct cells. The second
smoke's "256 = 256 on all 5" was n=5. Usage is the count; chunk counting is the fallback
it always was.

**The calibration matched on throughput and not on TTFT, for a reason I set up.**
`--random-input-len` was set to our post-template mean, 81, and the tool then applied the
chat template on top: 115 prompt tokens against 81.5. Its TTFT was 24% higher than ours.
The prediction named exactly this. Matching would need the pre-template length.

**Analysis output lives outside the run directory.** `benchmark/part3_summary.py` writes
`benchmark/analysis/<run id>/summary.txt` and `waves.txt`. A first version wrote into the
run directory, which left it one file larger than its manifest; a run directory matches
its manifest exactly, so derived files go elsewhere and name their run.

**The run's vLLM metrics stream is a release asset.** At 13.1 MB of text it gzips to
1.08 MB, just over the rule's 1 MB limit, so `check_artifacts.py` recorded its SHA-256 in
`release-assets.txt` and wrote a `.gitignore` for it inside the run directory. The
gateway's stream and the per-cell raw scrapes are committed.

**Queued: redefine the compile-cache verdict.** After the baseline, separate three states
instead of hit / miss: vLLM's own compile cache loaded; Inductor's and Triton's caches warm
with vLLM's own cache missing (this run: compile 1.48 s, label `miss`); and cold (7.17 s).
The label is left as defined for this run because the predictions were written against it.

**Queued: calibration with matched input length.** `vllm bench serve` applies the chat
template on top of `--random-input-len`, so setting it to our post-template mean (81) gave
115-token prompts. Re-run the calibration cell with the pre-template length that yields
81–82 prompt tokens, then compare TTFT again; throughput already agrees to +0.4%.
