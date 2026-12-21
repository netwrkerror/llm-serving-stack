# Measured results

Numbers recorded from actual runs, with the conditions they were taken under. Anything
not measured is not listed here.

> Tables below dated before the `/api/chat` switch were taken with the native backend
> posting a hand-built prompt string to `/api/generate`, which tokenized differently
> (32 prompt tokens vs 27 for the same message). Their token counts are not comparable
> with later runs; the latency and contention figures are unaffected.
>
> Earlier runs also predate the mid-stream error fix, when `bench.py` skipped error
> chunks and counted a failed stream as a short success. Any table from a run that hit
> upstream errors would have overstated its success rate and understated latency.

---

## The disconnect fix, and what it is bounded to (2026-11-22)

Stage 1b measured a disconnected request holding the gateway's only queue slot for
101–155 seconds in 5 of 40 pairs. This is the cause, the fix, and the bound.

### The cause, in three measured parts

**1. Starlette never closes the body iterator.** Verified against the installed
`starlette 0.38.6`: the string `aclose` appears **nowhere in the package**.
`StreamingResponse.__call__` runs a task group where `listen_for_disconnect` returns on
`http.disconnect` and cancels the group's scope, which cancels the task sitting in
`async for chunk in self.body_iterator`. **A cancelled `async for` does not close its
iterator.** So `event_stream` is left suspended and its `finally` — which releases the
slot — is unreachable except by finalization.

A nuance measured rather than assumed: cancelling a task group's *own* scope is absorbed
by anyio, so `__call__` returns **normally** on a disconnect. That path is not itself
inside a cancelled scope.

**2. The generator is caught in a reference cycle, so finalization waits for the
collector.** `gc.DEBUG_SAVEALL` found 4 `event_stream` generators in cycles; the direct
holder of every one is `starlette.responses.StreamingResponse`. The cycle's type census
is the mechanism: **1453 traceback, 1375 frame, 158 CancelledError** objects. The
disconnect's `CancelledError` carries a traceback, the traceback holds frames, a frame
holds the response, the response holds `body_iterator`. Refcount never reaches zero.

The holder is **framework-created, not gateway-created**, so there was no gateway
reference to remove.

**3. The delay is the collector's schedule.** Forcing `gc.collect()` every second left
the fault occurring at its usual rate but bounded it to **628, 637, 724 and 1110 ms** —
one collection interval — against 101–155 s unforced.

### Instrumentation shortens the delay, not the cycle

| run | instrument | result |
|-----|-----------|--------|
| baseline + nodiag | none | **5 of 40 late** (101–155 s) |
| gc-loop | `gc.collect()` every 1 s | **4 of 59 bounded** to ≤1.11 s |
| saveall | `gc.DEBUG_SAVEALL` | **4 of 40 found in cycles**, all already closed |
| diag + referrers | per-request registry | **0 of 60 late** |

Source: `run-queued-disconnect-20261122-202845/report.txt`, `run-queued-disconnect-nodiag-20261122-211128/report.txt`, `run-queued-disconnect-gctest-20261122-212756/report.txt`, `run-queued-disconnect-saveall-20261122-214139/report.txt`, `run-queued-disconnect-diag-20261122-210725/report.txt`, `run-queued-disconnect-referrers-20261122-212301/report.txt`

The last row is an observer effect, not a result: one-sided Fisher exact on 0/60 against
5/40 gives **p = 0.0087**. The first version of the stuck-stream diagnostic allocated
four objects per request, and allocation pressure is what drives CPython's generational
collector. It suppressed the fault it was built to watch. Rebuilt to touch the request
path zero times.

CPython runs finalizers *before* `DEBUG_SAVEALL` retains an object — verified directly:
a suspended generator in a cycle had its `finally` run during `gc.collect()` with the
flag on. That is why all four caught generators show `ag_frame is None`: they were stuck
behind the collector and then closed **by** it.

**Unverified hypothesis** for why `DEBUG_SAVEALL` also showed 0 late pairs when it should
not change collection timing: retaining garbage changes how deallocations count against
the gen-0 threshold. No evidence either way.

### Which disconnect path this actually is

Two independent signals, and they agree — but not in the way the version numbers alone
would suggest.

| signal | says |
|--------|------|
| uvicorn 0.32.0 | reports **`spec_version: "2.4"`** in both `h11_impl` and `httptools_impl` |
| starlette 0.38.6 | **does not branch on it** — `spec_version` appears nowhere in the package |
| the `DEBUG_SAVEALL` census | **158 `CancelledError` objects**, which is the task-group path's signature |

At ASGI 2.4 and above there is no `listen_for_disconnect`: a disconnect arrives as an
`OSError` from `send()` (uvicorn raises `ClientDisconnected(OSError)`), which unwinds by
exception rather than by scope cancellation and would leave no `CancelledError` behind.
The census is full of them, so the live path is the **task-group cancel**, below-2.4
behaviour — because the installed Starlette ignores what uvicorn reports.

So the n=59 validation ran against the real server and therefore covers the path that
actually fires here. The agreement matters because it means **the risk is version
coupling, not a mis-measurement**: upgrading Starlette to a release that honours
`spec_version` 2.4 would silently move this stack onto the other path. Hence the pin in
`gateway/requirements.txt`, and a unit test for the `OSError`-from-`send()` path even
though nothing here exercises it today.

### The fix

`ClosingStreamingResponse` closes `body_iterator` in a `finally`, under
`anyio.CancelScope(shield=True)`. `_StreamCleanup` owns the generator, the spans and the
slot, and runs **exactly once** whichever of the three paths reaches it first: the normal
end of the stream, an in-band error, or the response being torn down.

It also closes the pre-first-`__anext__` window previously recorded as untested in
NOTES. Closing a generator that never started runs no `finally`, so the response falls
back to calling the cleanup object directly.

### Validation

**Conditions**

| | |
|---|---|
| Date | 2026-11-22, 21:59–22:04 MST |
| Hardware | Apple M5 Pro (`Mac17,9`), arm64 |
| Ollama | 0.32.5, `library=Metal` verified, `OLLAMA_NUM_PARALLEL:1` |
| Gateway | compose, **1 queue slot** |
| Load | 60 disconnect pairs + 20 control, A `max_tokens=400` closing after its first chunk |
| Ollama log poll | **2 ms** (was 10 ms) |
| Instruments | **none** — no gc loop, no stuck scanner, no `DEBUG_SAVEALL` |
| Run dir | `benchmark/out/run-queued-disconnect-validate-20261122-215941/` |

| | before | after |
|---|--------|-------|
| late pairs (slot held >10 s) | **5 / 40 = 12.5%** | **0 / 59** |
| max slot held | **154,600 ms** | **63.6 ms** |
| `finally` → B admitted | 2.35 ms p50 | 2.7 ms p50, max 4.3 ms |
| `aclose()` duration | 0.002 ms p50 | 0.001 ms p50, max 0.362 ms |

Source: `run-queued-disconnect-validate-20261122-215941/report.txt`

**Stated as a bound, not as "fixed".** Zero late pairs in 59 gives a one-sided 95% upper
bound on the true rate of **4.95%**. `P(0 in 59 | 12.5%) = 3.8 × 10⁻⁴`. This rules out a
rate of 5% or more. It does not rule out something rarer.

### Tokens generated after the client left

Both runs recomputed from the raw Ollama logs under **one counting rule**: Ollama's
`eval_count` where llama.cpp printed a timing block, otherwise its context at release
minus its prompt tokens. A cancelled task prints no timing block, so the fallback is the
usual case and the source is recorded per pair.

| | baseline, 20 pairs | validation, 59 pairs |
|---|---|---|
| normal pairs: after-close **per pair, mean** | **11.6** | **11.1** |
| normal pairs: p50 / max | 12 / 12 | 11 / 12 |
| normal pairs: total | 186 | 655 |
| late pairs: total | **1596** | **none** |
| late pairs: max per pair | **399** | — |
| whole arm total | 1782 | 655 |

Source: `run-queued-disconnect-20261122-202845/after-close-by-pair.txt` and `run-queued-disconnect-validate-20261122-215941/after-close-by-pair.txt`

**The steady-state waste is unchanged, and that is the correct result.** ~11 tokens per
pair before and after. It is the harness's own doing: A's client reads one chunk and then
waits 60 ms so that B is certainly queued before the close, and Ollama generates through
that settle at ~117 tok/s. The fix was never going to change that, and it did not.

What the fix removed is the **late-pair** waste: the worst pair went from **399 tokens to
12**, and the whole-arm total fell even though the arm is three times larger.

**There is no 0.25-vs-11 discrepancy to explain; the 0.25 was an arithmetic error of
mine.** An earlier draft said "4 wasted in the other 16 pairs", which implied ~0.25
tokens per normal pair and made the 655 look like a regression. That figure was never
computed — it was asserted. The baseline's 16 normal pairs wasted **186**, a mean of
**11.62**, against the validation's **11.10**. The two agree, and the apparent gap
existed only in the draft.

What produced it: the 1596 and the 186 had been obtained by different methods, one from
`eval_count` and one by eye, and nothing forced them onto the same rule.
`benchmark/after_close.py` now applies one rule to any run directory and writes
`after-close-by-pair.txt` beside the run, recording per pair the task id, tokens
received, tokens generated, the difference, **and which source the count came from**. The
two files behind this table are:

- `run-queued-disconnect-20261122-202845/after-close-by-pair.txt`
- `run-queued-disconnect-validate-20261122-215941/after-close-by-pair.txt`

Source split: baseline 4 `eval_count` / 16 `ctx-prompt`, validation 1 / 58. The
`eval_count` rows are precisely the pairs where Ollama ran to completion — a timing block
means a normal finish — so in the baseline the four `eval_count` rows **are** the four
late pairs, each at exactly 399 wasted. That is a cross-check rather than a coincidence:
a pair that was never cancelled is a pair whose timings Ollama printed.

### Ordering, now resolved

At a 2 ms poll the effect finally exceeds the instrument:

| | |
|---|---|
| gap `B_admit − A_cancel` | p50 **−3.3 ms**, min −11.3, max +1.1 |
| B admitted before Ollama's cancel | 53 of 59 |
| gaps exceeding the ±1.646 ms clock uncertainty | 40 of 59 |

Source: `run-queued-disconnect-validate-20261122-215941/report.txt`

The poll still biases the cancel stamp late by up to 2 ms, which flatters this direction,
so the honest reading is **B is admitted roughly 1.3–3.3 ms before Ollama logs the
cancel**. It costs B nothing: `ollama.unattributed_ms` is **1.4 ms p50 on the disconnect
arm against 3.1 ms on control** — still lower, so the slot release is not handing B to a
backend that is still busy.

### A denominator correction, retroactive

The `a_completed` exclusion — a pair where A's answer ends on its own before the client
can cut it off — was applied back over every preserved run directory:

- **Stage 1b pre-fix runs: 0 exclusions.** The 5/40 rate is unchanged. Applying this can
  only ever raise a pre-fix rate, and here it raised nothing.
- The two 60-pair runs each had **1**, so the gc test is **4 of 59** and the validation
  **0 of 59**.
- **Stage 1 was wrong, and inconsistent with its own table.** Its lead said "89 of 90"
  while the table beneath it listed 110 requests. The preserved records hold **110 genuine
  disconnects, 0 excluded, 109 cancelled promptly, 1 full-generation leak**. Corrected
  throughout: the leak was **1 in 110**, not 1 in 90.

### Not measured

| | |
|---|---|
| Residual rate below 4.95% | untested — would need several hundred pairs |
| The ASGI `spec_version` 2.4+ disconnect path (`ClientDisconnect` from `send()`) | untested at time of writing |
| Why `DEBUG_SAVEALL` suppressed the fault | unverified hypothesis only |
| The same experiment against a remote backend | **untested, Bedrock** |

---

## Disconnect with a request queued behind it (2026-11-22)

Stage 1 measured what a client disconnect does to the upstream. It did not measure what
it does to the **next** request. This does.

> The explicit `agen.aclose()` before the slot release was added **after Part 1 was
> published** — it is the Stage 1 fix, not the code Part 1 described. What follows tests
> whether it is enough.

With one gateway slot and one Ollama slot, request B is admitted the instant A's slot is
released, and Stage 1 releases that slot as soon as `aclose()` returns. The question is
whether that instant is also when Ollama stops.

**Headline: 16 of 20 pairs behave exactly as designed. The other 4 held the gateway's
only slot for 101–155 seconds while Ollama generated 400 tokens for a client that had
already gone.**

**Conditions**

| | |
|---|---|
| Date | 2026-11-22, 20:28–20:40 MST |
| Hardware | Apple M5 Pro (`Mac17,9`), arm64 |
| Ollama | 0.32.5, `library=Metal` verified from the server log, **`OLLAMA_NUM_PARALLEL:1`** |
| Gateway | compose, **1 queue slot**, `GATEWAY_BACKEND=ollama` |
| Load | 20 pairs per arm. A: streaming, `max_tokens=400`, client closes after its first content chunk. B: sent while A is in flight, so it queues. Control arm: identical, but A completes |
| Clock offset | gateway − host = **+0.193 ms, ±1.538 ms** (NTP-style bracket via `/health` `now_ms`, 25 probes, best of) |
| Ollama log poll | **10 ms** — the cancel stamp trails Ollama's own write by up to one interval |
| Run dir | `benchmark/out/run-queued-disconnect-20261122-202845/` |

### The four pairs that went wrong

| pair | A's task | client received | Ollama generated | slot held | Ollama `cancel task` |
|------|----------|-----------------|------------------|-----------|----------------------|
| 0 | 18 | 1 chunk | **400 tokens** | **101.0 s** | never logged |
| 1 | 452 | 1 chunk | **400 tokens** | **122.4 s** | never logged |
| 5 | 1032 | 1 chunk | **400 tokens** | **154.6 s** | never logged |
| 18 | 2049 | 1 chunk | **400 tokens** | **136.2 s** | never logged |

Source: `run-queued-disconnect-20261122-202845/report.txt` and `run-queued-disconnect-20261122-202845/after-close-by-pair.txt`

From Ollama's own log for task 18: `eval time = 3411.75 ms / 400 tokens`, then
`stop processing: n_tokens = 444`. A normal completion, no cancellation — because by the
time the gateway closed the stream, Ollama had finished the whole generation seconds
earlier and there was nothing left to cancel.

The gateway's `request_cancelled` for those requests reports `duration_s = 101.125`,
`122.601`, `154.6`, `136.2` against **0.228** for a normal pair. So the `finally` did
run, and ran correctly — about 100 to 155 seconds late.

**Across the disconnect arm: 1596 tokens generated for nobody** (4 × 400 produced, 4
received), against 4 wasted in the other 16 pairs combined.

**This is the Stage 1 "cleanup is not guaranteed" case, reproduced at 4 in 20 rather than
1 in 110**, and with a consequence Stage 1 could not see: the slot. Stage 1 ran at 4 slots
with nothing queued, so a late finalization cost only wasted tokens. At one slot with a
request waiting, the same fault blocks the queue for two minutes.

**Where B waited: the gateway queue, not Ollama.** B's `ollama.unattributed_ms` in those
pairs is 3.1–4.0 ms, indistinguishable from the rest. The two minutes were spent entirely
on the gateway's semaphore, waiting for a generator that was not being collected.

**Cause, stated as far as the evidence goes.** The `finally` runs when the suspended
async generator is finalized. With a plain reference drop CPython finalizes it at once,
which is the 16-pair case at ~2.4 ms. When something holds a reference — a traceback, a
cycle — finalization waits for the cyclic collector, and its timing has nothing to do
with the request. The 101/122/136/155 s spread fits a collector running on its own
schedule and **does not fit** the 120 s `request_timeout`, which would cluster. **Not
proven:** no reference-cycle dump was taken, so what holds the generator is untested.

### The 16 normal pairs

| | |
|---|---|
| `aclose()` duration | p50 **0.002 ms**, max 2.473 ms |
| A's `finally` → B admitted | p50 **2.35 ms**, max 2.88 ms (same clock, reliable) |
| B's gateway queue wait | p50 60.9 ms — dominated by the harness's own 60 ms settle before A closes |
| B's `ollama.unattributed_ms` | p50 **1.3 ms** |

Source: `run-queued-disconnect-20261122-202845/report.txt`

`aclose()` costs nothing measurable: closing the httpx stream is a socket teardown, not a
round trip. When finalization happens on time, the whole release path is ~2.4 ms.

### Ordering of A's cancel against B's admission: not resolved

| | |
|---|---|
| gap `B_admit − A_cancel`, 16 pairs with both stamps | p50 **−3.6 ms**, min −13.9, max +9.2 |
| B admitted before Ollama cancelled | 9 of 16 |

Source: `run-queued-disconnect-20261122-202845/report.txt`

**These numbers do not support a conclusion and are reported only to show why.** The
cancel stamp comes from a 10 ms log poll, which biases it *late* — exactly the direction
that makes B look as though it were admitted first. A p50 gap of 3.6 ms sits well inside
that 10 ms, so the sign of the median is an artifact of the method as easily as a
property of the system. The clock offset (±1.5 ms) is not the limiting term; the poll is.

Resolving it needs the poll below the effect: `queued_disconnect.py --log-poll-ms 2`.
Not run, so **untested**.

**The question does not depend on it.** Whether B is admitted a few milliseconds before
or after Ollama's cancel, the clock-independent measure says it costs B nothing:

| arm | B's `ollama.unattributed_ms`, Ollama's own account of time B waited inside Ollama |
|-----|------------------------------------------------------------------------------|
| disconnect | n=20, p50 **1.3 ms**, min 1.1, max 4.0 |
| control | n=20, p50 **2.8 ms**, min 1.2, max 3.7 |

Source: `run-queued-disconnect-20261122-202845/report.txt`

B waits **less** inside Ollama after a disconnect than in the control, not more. If the
slot release were handing B to a backend still busy with A, this is the number that would
rise, and it does not. The −1.4 ms difference of medians is small and in the harmless
direction; the control is marginally higher because A has just finished a 400-token
generation there, so the slot is handed over warm and busy rather than idle.

### What this changes

Stage 1 concluded that the semaphore release was never the problem. **At four slots with
nothing queued, that held. At one slot with a request waiting, it does not** — not
because the release is wrong, but because it cannot happen until the generator is
finalized, and in 4 of 20 cases that took two minutes.

The fix named in Stage 1 is the same one: detect the disconnect somewhere that is not
inside the generator being cleaned up — an `http.disconnect` listener, or a pump task
owned by the request — so neither the upstream close nor the slot release waits on the
collector. **Still not implemented, still untested.**

### Not measured

| | |
|---|---|
| What holds the reference in the late pairs | untested — no cycle dump taken |
| Ordering of B's admission against Ollama's cancel | **not resolved** at a 10 ms poll; needs ≤2 ms |
| Whether the rate changes with slot count, model, or `max_tokens` | untested — one configuration |
| The same experiment against a remote backend | **untested, Bedrock** |

---

## Quality per tier, local tiers (2026-11-16)

The cost table's quality column, for the two tiers that exist without credentials. The
Bedrock cell is a rerun of one tier away — see `eval/README.md`.

**Conditions**

| | |
|---|---|
| Date | 2026-11-16, 17:42 MST |
| Hardware | Apple M5 Pro (`Mac17,9`), arm64, 24 GiB |
| Ollama | 0.32.5, `library=Metal`, `OLLAMA_NUM_PARALLEL:4` |
| Gateway | compose at `1bad7ca`, `fast`=`ollama:llama3.2:1b`, `balanced`=`ollama:llama3.1:8b` |
| Eval set | `eval/prompts.jsonl` @ **`1bad7ca`**, committed before this run, clean (not `-DIRTY`) |
| Load | 30 prompts × 2 tiers, sequential, `temperature=0`, `max_tokens=256` |
| Grading | two graders; **`author` is the reported column**, `claude-session` reported alongside |
| Agreement | **55 / 56** items where both graders have a verdict |
| Run dir | `benchmark/out/run-eval-1bad7ca-20261116-174250/` |

Sequential on purpose: concurrency would add queue wait to the latency column, and this
eval is about answers rather than throughput.

### Pass counts per category per tier

**Read this before the numbers: the mechanical column is wrong in four places, in both
directions.** Three of its verdicts reject correct answers and one accepts a broken one,
so the regex/json pass counts are not a measurement of capability — and for one tier they
land on the right total only because two errors cancel. The table below is the hand
grades, not the checks.

Reasoning is **10 wide**: the 8 rubric prompts are hand-graded for both tiers. Grading is
**by the author**, with an independent pass by Claude in the working session reported
alongside and every disagreement listed. The session's pass is not independent of what is
being measured — a model grading a model's output — which is why the author's column is
the result. Every grade is in `eval/grades.jsonl` with the sha256 of the completion it was
made against and a one-sentence reason; `eval/report.py` verifies those hashes and refuses
to count a grade whose completion has changed.

The two graders **agreed on 55 of 56 items**. The single disagreement is listed below.

| tier | model | factual | reasoning | code: content | code: format |
|------|-------|---------|-----------|---------------|--------------|
| `fast` | `llama3.2:1b` | 6/10 (60%) | **0/10 (0%)** | 7/10 | 9/10 |
| `balanced` | `llama3.1:8b` | 9/10 (90%) | **5/10 (50%)** | **10/10** | 8/10 |

Reasoning breaks down as mechanical 0/2 + rubric 0/8 for `fast`, and mechanical 1/2 +
rubric 4/8 for `balanced`. The 1B scored **zero** on reasoning across all ten — not a
narrow miss: it got the p50/p99 question backwards, invented $10,000-vs-$1,000,000
arithmetic for two equal token totals, and answered the prompt-token question with "the
8B generates more nuanced prompts".

**No blended score.** The categories are not commensurable.

#### Where the mechanical checks and the graders disagree

An earlier version of this section reported code from the mechanical checks alone —
"fast 7/10, balanced 6/10" — and concluded **"the 8B is better on facts and worse on
code"**. Hand-grading does not support that. On content the 8B is **10/10 against the
1B's 7/10**: strictly better, and perfect. It loses only on *following the output
instruction*, 8/10 against 9/10.

The mechanical column disagrees with the graders on four cells, and **not all in the
same direction**:

| prompt | tier | check | graders | what actually happened |
|--------|------|-------|---------|------------------------|
| `code-08` | fast | FAIL | pass | `git log --format=%s` prints one line per commit. The regex demanded the literal `--oneline`. **Check too narrow.** |
| `code-08` | balanced | FAIL | pass | `git log --format=oneline` likewise. **Check too narrow.** |
| `code-04` | balanced | FAIL | pass | Answered `` `-L` ``, correct. The regex required whitespace before the flag and a backtick is neither. **Check artifact.** |
| `code-02` | fast | **pass** | **FAIL** | Emitted `from typing import Add`, which does not exist, so the code does not import. The regex only looked for the signature and never saw the broken line. **Check too generous.** |

**For `fast` the two errors cancel.** Mechanical says 7/10 and content+format-both-pass is
also 7/10 — the same number reached by one false failure and one false pass. A check that
is wrong twice and right in total is the worst case for anyone reading the number alone.
For `balanced` the checks understate by 2 (`code-04`, `code-08`), with no compensating
error.

The checks are left exactly as committed at `1bad7ca` rather than loosened after seeing
results; `grades.jsonl` is the record of where they are wrong, and a future set should fix
`code-02`, `code-04` and `code-08` before measuring anything else with them.

#### The one disagreement between graders

`code-02` [fast], content — **author: FAIL, session: pass.**

- author: *"from typing import Add doesn't exist, so the code doesn't import"*
- session: *"The requested signature is correct, body omitted."*

The author's reading is the recorded result, and is the better one: the prompt asked for
code, and code that raises `ImportError` on its first line is not correct code however
right the signature below it is. The session graded the artifact asked for and ignored
the rest of what was emitted — a narrower question than the one the prompt poses. This is
also the cell where the mechanical check is too generous, for exactly the same reason, so
the narrow reading was wrong twice independently.

### Prompt tokens per cell

| tier | model | prompt tokens, total | mean | completion tokens, total |
|------|-------|----------------------|------|--------------------------|
| `fast` | `llama3.2:1b` | 1426 | 47.5 | 811 |
| `balanced` | `llama3.1:8b` | 976 | 32.5 | 948 |

Source: `run-eval-1bad7ca-20261116-174250/report.txt`

Mean difference is **exactly 15.0 tokens per prompt**, which independently reproduces the
template finding in `NOTES.md` (measured there as 32 vs 17 on a single prompt). The
`llama3.2` template emits a system block with a knowledge-cutoff line unconditionally;
the `llama3.1` template emits none when there is no system message and no tools. Same
tokenizer, same prompts, 450 tokens of difference across 30 requests.

This is why prompt tokens are recorded per cell. Any cost-per-request comparison between
these tiers is comparing different input token counts for identical prompts, and a
per-token price would not notice.

### What `classify()` would have done under `auto`

| category | → `fast` | → `balanced` | → `powerful` |
|----------|----------|--------------|--------------|
| factual | 9 | 1 | 0 |
| reasoning | 4 | 6 | 0 |
| code | 9 | 1 | 0 |
| **total** | **22** | **8** | **0** |

Source: `run-eval-1bad7ca-20261116-174250/report.txt`

**`powerful` is unreachable for this workload.** Not under-used — unreachable. The
heuristic sends a prompt to `powerful` only on a complexity keyword or ≥120 words, and
**no prompt in the set contains any of the 25 keywords**, while the longest is 33 words.
So every routing decision here is pure word count against the 20-word boundary, and 73%
of the workload lands on the cheapest tier.

Two honest consequences:

- For a workload shaped like this, the keyword half of the heuristic contributes nothing
  at all, and the expensive tier would never be billed. That is the cheap outcome, but it
  is cheap by accident rather than by judgment: `reason-03` ("explain in one sentence why
  a semaphore…") goes to `fast`, which scored 0/2 on graded reasoning.
- The substring false positives pinned in `tests/test_router.py` ("analyzer" matching
  "analyze") **do not fire here**, because no prompt contains those substrings. The risk
  is real and tested, but this prompt set does not exercise it. That is a gap in the eval
  set, not evidence the heuristic is safe.

**Cost of that routing: untested, Bedrock.** The local tiers have no measured marginal
cost — the laptop is not metered — so there is no price to multiply these counts by.

#### The adversarial set — the heuristic's known failure mode, on purpose

`eval/prompts-adversarial.jsonl`, five short prompts built from the substring-containment
false positives pinned in `tests/test_router.py`. **A separate file and a separate table,
never merged into the 30-prompt results** — the committed set at `1bad7ca` stays exactly
as it was measured.

| id | prompt | words | keyword matched | routed to |
|----|--------|-------|-----------------|-----------|
| `adv-01` | "build me an analyzer" | 4 | `analyze` in "analyz**er**" | **powerful** |
| `adv-02` | "the designer left early" | 4 | `design` in "design**er**" | **powerful** |
| `adv-03` | "the signal analyzer is cheap" | 5 | `analyze` in "analyz**er**" | **powerful** |
| `adv-04` | "who implemented the lift" | 4 | `implement` in "implement**ed**" | **powerful** |
| `adv-05` | "is the debugger free" | 4 | `debug` in "debug**ger**" | **powerful** |

**5 of 5 four-word questions route to the most expensive tier.** None of them asks for
analysis, design, implementation or debugging. Put next to the 30-prompt set, where the
same heuristic sends **0 of 30** genuine reasoning and code prompts to `powerful`, this is
the whole problem in two tables: the keyword list decides what the expensive tier costs,
and it is not reading intent — it is matching substrings.

Cost of these five: **untested, Bedrock**. On a paid `powerful` tier they would be the
most expensive requests in the workload.

### Memory, and which models were resident

Nothing was resident when the run started. The runner does all of `fast` and then all of
`balanced`, and Ollama **evicted the 1B when the 8B loaded**: `api/ps` showed only
`llama3.1:8b` afterwards. So unlike the latency cell in the 8B section above, this 8B
cell ran with the 8B alone resident, which is the cleaner configuration of the two.

Swap used still grew 14.67 GB → 18.22 GB over the run on a machine that was already
swapping. Latency is not the measurement here, so this does not qualify the pass counts;
it is recorded because it qualifies anything anyone later tries to read out of the
latency figures in `results.json`.

### Not measured

| | |
|---|---|
| Bedrock tier quality | **untested, Bedrock** — one env var and a single-tier rerun |
| Cost per correct answer | **untested, Bedrock** — needs both a price and a measured marginal cost |
| The 8 rubric prompts | ungraded by design; recorded with completions for grading |
| Whether the code-category gap survives a stricter prompt or JSON mode | untested |
| Run-to-run variance | single run per tier at `temperature=0`; no repeats |

Source: `run-eval-1bad7ca-20261116-174250/report.txt`

---

## Policy routing and fallback (2026-11-16)

Fallback measured with two local Ollama servers, so this is the **mechanism** — does
fallback fire, and does it fire only before the first byte — not the latency cost of
failing over to a remote provider. That column is **untested, Bedrock**.

**Conditions**

| | |
|---|---|
| Date | 2026-11-16, 17:33 MST |
| Hardware | Apple M5 Pro (`Mac17,9`), arm64 |
| Ollama | 0.32.5, `library=Metal` verified in both servers' logs, `OLLAMA_NUM_PARALLEL:4` each |
| Backends | primary `ollama` @ 127.0.0.1:11434, secondary `openai` @ 127.0.0.1:11435/v1 (Ollama's own `/v1`) |
| Tier | `fast` = `ollama:llama3.2:1b,openai:llama3.2:1b` |
| Load | streaming, n=24, c=4, `max_tokens=400`, 2 repeats |
| Kill | `SIGTERM` to the process listening on 11434, 4 s into each run |
| Run dirs | `benchmark/out/run-fallback-20261116-173336/` (the measurement), `benchmark/out/run-fallback-20261116-172519/` (the 10 s kill, see below) |

### The specified 10 s kill measures nothing on this machine

The first run used the stage's 10 s and reported **zero fallbacks in both repeats** —
not because fallback is broken, but because the scenario was already over. At
`max_tokens=400` these prompts still finish in ~1.4 s p50 (the model stops well short of
the cap), so n=24 at c=4 is a **10.2 s** run. The kill landed at +10.17 s against a
10.18 s wall: after the last request had been served. That run is kept as
`run-fallback-20261116-172519/` because a reader could easily repeat the mistake and
conclude the mechanism does not work. The kill was moved to 4 s, which is mid-run.

### Fallback under load, kill at 4 s

| | repeat 1 | repeat 2 |
|---|---|---|
| wall | 7.17 s | 8.96 s |
| kill landed | +4.16 s | +4.13 s |
| requests | 24 | 24 |
| served by primary | 12 | 10 |
| **fell back** (to `openai`) | **8** | **12** |
| failed | 4 | 2 |
| p50 e2e, normal | 0.953 s | 1.364 s |
| p50 e2e, fell back | **1.474 s** | **1.550 s** |
| p50 TTFT, normal | 0.239 s | 0.232 s |
| p50 TTFT, fell back | 0.304 s | 0.239 s |

Source: `run-fallback-20261116-173336/rep1/report.txt` and `run-fallback-20261116-173336/rep2/report.txt`

Falling back cost **+0.52 s** and **+0.19 s** on p50 end-to-end across the two repeats —
one refused connection plus a second backend's prefill, on the same machine. The spread
between repeats is larger than the effect, so read this as "roughly a prefill's worth",
not as a figure to quote to three decimals.

**Only the within-repeat comparison is valid.** The "normal" p50 moves from 0.953 s in
repeat 1 to 1.364 s in repeat 2 — a 43% shift in the baseline, with nothing about the
request path changed. Both Ollama servers share one Metal device, so they contend for the
same GPU, and how much depends on how many requests each is holding at the moment, which
the kill changes. Compare normal against fell-back *inside* a repeat; do not compare
either column across repeats, and do not treat 0.953 s as this machine's uncontended
baseline — the single-server figure for the same model is 0.678 s p50 e2e (see the local
8B section).

`llm_fallbacks_total{tier="fast",from_kind="ollama",to_kind="openai",reason="upstream_unavailable"}`
= **20**, exactly 8 + 12. Every fallback had the same reason: the killed server refuses
connections, which `_classify_upstream` maps to `upstream_unavailable`.

### Zero fallbacks after the first byte

The 6 failures across both repeats are the post-first-byte case, and they are the
evidence for this rather than a separate experiment:

- All 6 had **HTTP 200 and a recorded TTFT** (0.19–0.34 s) before failing — they were
  already streaming when the primary died.
- All 6 ended as **in-band error chunks**: `peer closed connection without sending
  complete message body (incomplete chunked read)`.
- **None of them fell back.** `llm_fallbacks_total` moved by exactly the number of
  requests that had no TTFT yet.
- Conversely, "fallen-back requests with no first token: none" in both repeats — no
  fallen-back request promised bytes it then failed to deliver.

That is the designed behaviour: once the 200 and the SSE content-type are committed a
failure can only be reported in band, so there is nothing to retry into. The guarantee is
structural as well as measured — the only two call sites that can fall back are
`_open_first_chunk` and `_generate_with_fallback`, both of which run before any yield to
the client.

### Fallback is not attempted when the request itself is wrong

A 4xx meaning the request is malformed is not retried: an unknown model id is unknown at
the next backend too, and an over-long prompt is over-long there too, so retrying buys
the same error at a second backend's price. `_NO_FALLBACK_STATUSES` is 400, 404, 413 and
422. Everything else — connection failures, timeouts, 5xx, throttling, and auth errors
that may simply be this backend's credentials — is worth another backend's attempt.
Unit-tested in both directions (404 and 422 do not fall back, 429 and connect errors do);
**the only one observed in a live run is `upstream_unavailable`.**

### What is not measured

| | |
|---|---|
| Latency cost of falling back to a **remote** backend | **untested, Bedrock** |
| Cost of a fallback that reaches a paid backend | **untested, Bedrock** |
| Fallback across a real network partition (both servers are on one host here) | untested |
| Fallback when the primary is slow rather than dead — there is no timeout-triggered case | **not implemented**, see below |
| Policy routing under load (the policy tests are unit-level; no load run exercises `local_only`) | untested |

### Not done: timeout-triggered fallback

Fallback today fires on a backend that **fails**. A backend that is merely **slow** holds
the request until `request_timeout` (120 s) and only then moves on, by which point
falling back is useless.

The intended shape, for the record, since this is the first thing to build after the
Bedrock cells: a **first-byte budget per attempt**, separate from and much shorter than
the whole-request timeout. When an attempt misses its budget, open the next backend and
cancel the slow attempt as soon as the new one yields a first chunk — hedging, but only
ever before the first byte, never after. The existing structure already enforces the
"never after" half: the only two call sites that can fall back run before any yield to
the client.

**Untested and not implemented.** A slow region is exactly the case it exists for, which
is why it waits for a remote backend to measure against rather than being guessed at
locally — two Ollama servers on one Metal device cannot produce a realistic slow-but-alive
backend.

---

## Metric definitions

**`llm_tokens_generated_total` and `llm_tokens_per_second` count the backend's reported
completion tokens, falling back to the streamed delta count when a backend reports no
usage** (changed 2026-11-15). Previously both counted deltas. On Ollama one delta is one
token, so the two are identical and **every figure in this file taken against Ollama is
unaffected** — verified against a running server: for one 60-token request the metric
delta, the reported `usage.completion_tokens` and the content-chunk count were all 60.
The distinction starts to matter on Bedrock, where one Converse `contentBlockDelta` can
carry several tokens: counting deltas would understate throughput on the dashboards while
the cost table, which reads `usage`, stayed right. A cancelled request still falls back to
the delta count, because its final chunk never arrives.

The `request_completed` log line now carries both: `tokens` (billed) and `tokens_sent`
(what the client received).

---

## Bedrock backend: model availability, and what is not measured (2026-11-15)

The `BedrockBackend` is implemented and unit-tested. **No Bedrock call has been made
from this repo.** There are no AWS credentials on this machine — no `~/.aws`, no
`AWS_*` environment variables, no AWS CLI — so every Bedrock latency, cost and
cancellation number below reads **untested**, not zero and not estimated.

What *is* established: which Llama models Bedrock still offers, which is the headline
finding, because it invalidates the comparison this stage was designed around.

### Llama 3.2 1B is gone from Bedrock

The plan was to run the same model locally and on Bedrock so quality was controlled and
only the backend differed. That is no longer possible.

| Model | Bedrock model id | Lifecycle | EOL date | Usable today |
|-------|------------------|-----------|----------|--------------|
| Llama 3.2 1B Instruct | `meta.llama3-2-1b-instruct-v1:0` | EOL | **2026-07-07** | **no** |
| Llama 3.2 3B Instruct | `meta.llama3-2-3b-instruct-v1:0` | EOL | **2026-07-07** | **no** |
| Llama 3.1 8B Instruct | `meta.llama3-1-8b-instruct-v1:0` | Legacy | 2027-03-30 | yes |
| Llama 3.3 70B Instruct | `meta.llama3-3-70b-instruct-v1:0` | Legacy | 2027-03-30 | yes |

Verified 2026-11-15 from the AWS model cards, which state for both 3.2 models:
"reached end of life on July 7, 2026 and is no longer available. Requests to this model
fail with `ResourceNotFoundException: This model version has reached the end of its
life.`"

- [Llama 3.2 1B Instruct](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-meta-llama-3-2-1b-instruct.html)
- [Llama 3.2 3B Instruct](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-meta-llama-3-2-3b-instruct.html)
- [Llama 3.1 8B Instruct](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-meta-llama-3-1-8b-instruct.html)
- [Llama 3.3 70B Instruct](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-meta-llama-3-3-70b-instruct.html)

Bedrock's own "Models at a glance" index still links Llama 3.2 1B and 3B; the index
includes legacy and EOL cards, so it is not an availability signal. The per-model card is.

**Consequence: the smallest Llama available on Bedrock is 8B, against `llama3.2:1b`
locally — an 8× parameter difference.** Resolved by adding a local 8B cell rather than by
moving the baseline: `llama3.2:1b` stays the series baseline, and `llama3.1:8b` runs
locally as a second cell so the same weights can be compared local-vs-Bedrock. The tier
mapping for the rest of this stage is:

| Tier | Backend | Model | Role |
|------|---------|-------|------|
| `fast` | ollama | `llama3.2:1b` | series baseline, unchanged from Part 1 |
| `balanced` | ollama | `llama3.1:8b` | local half of the controlled comparison |
| `powerful` | bedrock | an Active model, chosen at run time (below) | paid tier |

Source: `run-fallback-20261116-172519/transcript.txt`

`balanced` vs `powerful` is only a controlled comparison when `powerful` is the same 8B
weights on Bedrock. Against a 70B it is not, and is labelled as different models.

Both Llama 3.x candidates are in **Legacy** lifecycle with EOL 2027-03-30, so a cost table
built on them has about four months of shelf life. At least one row needs a model that
survives that date. `meta.llama3-1-8b-instruct-v1:0` is kept as a configured model for the
like-for-like cell rather than as a tier default; whether Llama 3.3 70B is Active or
Legacy **in the configured region** is checked at run time by the startup lifecycle check
below, and is **untested** here because that check needs credentials.

### Lifecycle check at startup

The gateway now reports each Bedrock tier's lifecycle status when it starts, because
nothing warned that the model this stack was built around was being retired — calls
simply begin failing with `ResourceNotFoundException`. For every tier whose kind is
`bedrock` it calls the control-plane `GetFoundationModel` (not an inference call, does not
bill) in the region the tier resolves to, and logs one line per tier:

- `bedrock_model_lifecycle` with `tier`, `model`, `lifecycle`, `region` when ACTIVE
- `bedrock_model_legacy` as a **warning** when LEGACY, naming the EOL consequence
- `bedrock_lifecycle_unknown` as a warning when the call failed, with the error

It never blocks startup: the runtime role may not hold `bedrock:GetFoundationModel`, and a
missing label is not a reason to refuse to serve. Unit-tested with an injected client;
**untested against the live API.** Lifecycle state is per region, so the report is for
whichever region the tier resolved to.

**Configuration detail that will bite:** Llama 3.1 8B is not available *in-region* in
`us-east-1` — only `us-west-2` is. Elsewhere the geo inference id is required:
`us.meta.llama3-1-8b-instruct-v1:0`. Llama 3.3 70B is in-region only in `us-east-2`.
Using the bare id in the wrong region fails rather than silently routing.

### Untested: everything requiring an AWS call

| Measurement | Status |
|-------------|--------|
| TTFT p50 / e2e p50, Bedrock direct via aioboto3 (cell a) | **untested** — no credentials |
| TTFT p50 / e2e p50, Bedrock via the gateway (cell b) | **untested** — no credentials |
| Gateway overhead on Bedrock, (b) − (a) | **untested** |
| Bedrock on-demand prices for the models used | **untested** — see below |
| Cost per 1k requests from reported usage | **untested** |
| **Cancellation cost: tokens billed after client disconnect** | **untested** |
| Converse event mapping against the live API | **untested** — unit-tested against synthetic events only |

**Prices are not recorded.** <https://aws.amazon.com/bedrock/pricing/> was fetched on
2026-11-15; its Meta section lists Llama 3.2 and 3.3 in the headings but renders token
prices only for Llama 2, so no per-1k-token figure for the models above could be read
off it. Rather than copy a price from a third-party aggregator, this row stays untested.
The page is JS-rendered, so reading it needs a browser with the Meta tab selected.

**Convention for when they are recorded:** every cost row carries the date its price was
read and the URL it was read from, alongside the usual trial count, concurrency, model,
backend and run directory. A price without a read-date is not usable six weeks later —
these two Llama models are already Legacy, and prices move independently of lifecycle.

**Cancellation cost is the row that decides a design question.** Stage 1 measured that a
disconnected client on Ollama wastes 1–3% of generated tokens, and that the cleanup path
is not guaranteed (1 full generation in 90). On a laptop that costs watts. On Bedrock it
costs money, and the gateway cannot see Ollama's log trick to count it. When credentials
exist, the source of truth is Bedrock model invocation logging (per-invocation output
token count) or, coarser, the CloudWatch `OutputTokenCount` metric for the model id over
the run window, compared against tokens the client actually received — reported as
dollars per 1000 disconnects.

### The one measured cell: local baseline

Runnable without AWS, so it was run. This is the (c) cell of
`benchmark/bedrock_compare.py` and the baseline the Bedrock cells will be compared against.

**Conditions**

| | |
|---|---|
| Date | 2026-11-15, 21:00 MST |
| Hardware | Apple M5 Pro (`Mac17,9`), arm64 |
| Ollama | 0.32.5, `library=Metal` verified from the server log, `OLLAMA_NUM_PARALLEL:4` |
| Model | `llama3.2:1b` |
| Gateway | compose image built from `377bf00` (Stage 1), 4 queue slots, `GATEWAY_BACKEND=ollama` |
| Load | streaming, n=10, c=1, `max_tokens=120`, 10 fixed prompts (see `bedrock_compare.py`) |
| Run dir | `benchmark/out/run-bedrock-compare-20261115-210022/` |

| cell | backend | model | n | TTFT p50 | e2e p50 | tokens p50 | usage reported |
|------|---------|-------|---|----------|---------|------------|----------------|
| local-gateway | ollama | `llama3.2:1b` | 10 | 0.202 s | 0.663 s | 58 | yes |

Source: `run-bedrock-compare-20261115-210022/report.txt`

Reported usage over the 10 requests: 346 prompt tokens, 584 completion tokens.
Marginal cost of these 10 requests locally: **not measured** — the laptop has not been
metered. Not "$0".

The same run exercised cells (a) and (b), which declined cleanly: (a) reported "no AWS
credentials resolved from the standard chain", (b) was not given a model id and refused
rather than assuming one. Those refusals are in the run directory's `report.txt`.

### Local 8B: does it fit, and what does it cost in latency

The local half of the controlled comparison. Run before anything else, to establish
whether an 8B is usable on this machine at all.

**Conditions**

| | |
|---|---|
| Date | 2026-11-15, 22:15 MST |
| Hardware | Apple M5 Pro (`Mac17,9`), arm64, 24 GiB |
| Ollama | 0.32.5, `library=Metal`, `OLLAMA_NUM_PARALLEL:4` |
| Models | `llama3.2:1b`; `llama3.1:8b` (Q4_K_M, 6.87 GB resident) |
| Gateway | compose image at `2be1df5` + the three review fixes, 4 queue slots |
| Load | streaming, n=10, c=1, `max_tokens=120`, same 10 prompts as the cell above |
| Run dir | `benchmark/out/run-local-8b-20261115-221501/` (`conditions.txt` holds the raw memory and offload lines) |

| cell | backend | model | n | TTFT p50 | e2e p50 | tokens p50 | usage reported |
|------|---------|-------|---|----------|---------|------------|----------------|
| local | ollama | `llama3.2:1b` | 10 | 0.204 s | 0.678 s | 53 | yes |
| local | ollama | `llama3.1:8b` | 10 | **0.314 s** | **1.899 s** | 48 | yes |

Source: `run-local-8b-20261115-221501/report.txt` and `run-local-8b-20261115-221501/conditions.txt`

Reported usage over 10 requests: 1B — 346 prompt, 596 completion. 8B — 196 prompt, 700
completion. Marginal cost locally for either: **not measured**, the laptop is not metered.

**It fits, on the GPU, and the machine swaps for it.** All three are results:

- `library=Metal` and `offloaded 33/33 layers to GPU` — full offload, no CPU fallback.
  6.87 GB resident in VRAM against 17.3 GiB available, so VRAM is not the constraint.
- **System memory is.** Swap used went from 17.10 GB to 17.71 GB across the run and the
  swap file itself grew 17.4 → 18.4 GB; free memory fell from 30% to 20%. The machine was
  already swapping ~12.8 GB before the 8B was pulled, so this is added pressure on a
  machine that had none to spare, not a clean baseline.
- The 8B is **2.8× the end-to-end latency of the 1B** (1.899 s vs 0.678 s) and 1.5× the
  TTFT, at a slightly *lower* token count. Treat these as an upper bound on what this
  machine does with an 8B rather than as the model's latency: a host under memory
  pressure is not a quiet host, and run-to-run spread has not been characterised at n=10.

The 1B cell reproduces the 21:00 run (0.204/0.678 against 0.202/0.663) on a gateway build
that includes the token-accounting change, which is the independent check that the change
did not move Ollama's numbers.

**Prompt tokens differ between the two local models for identical prompts** — 346 vs 196
for the same ten strings. Different chat templates and tokenizers across llama3.1 and
llama3.2, not a measurement error. It matters for any per-token cost comparison: the same
prompt set is not the same number of billable input tokens on different models.

---

## Client disconnect: what happens upstream (2026-11-15)

The hypothesis under test was that when a streaming client hangs up, the gateway releases
its semaphore slot but never closes the backend generator, so the httpx stream to Ollama
stays open and **Ollama keeps generating**.

**That is wrong in the common case.** In 109 of 110 measured disconnects Ollama cancelled
the task 30–50 ms (median) after the client went away, wasting 1–3% of the tokens it had
generated. The upstream was being closed all along — by async-generator finalization
rather than by anything the gateway did deliberately.

What *was* broken is that a disconnect left no trace anywhere: no counter, no duration,
no span outcome. 60 cancelled requests produced no streaming row in `llm_requests_total`
at all.

**Conditions**

| | |
|---|---|
| Date | 2026-11-15, 17:19–17:37 MST |
| Hardware | Apple M5 Pro (`Mac17,9`), arm64 |
| Ollama | 0.32.5, llama.cpp / GGML **Metal** (`library=Metal`, verified per run from the server log) |
| Model | `llama3.2:1b`, warmed directly and through the gateway before each run |
| Gateway | compose, 4 queue slots, `GATEWAY_BACKEND=ollama` (`/api/chat`) |
| Setting verified | `OLLAMA_NUM_PARALLEL:4` read back from the server's own log |
| Load | `benchmark/disconnect.py`: streaming, `max_tokens=400`, client reads for 1.0 s then drops the socket |
| Trials | n=10 per cell. c=1: one cell per arm. c=4: 5 cells before, 4 cells after |
| Run dirs | `benchmark/out/run-disconnect-before-metal-20261115-171955/`, `run-disconnect-before-metal-reps-20261115-173451/`, `run-disconnect-after-metal-20261115-172242/`, `run-disconnect-after-metal-reps-20261115-173207/` |

"before" is the code at `6360a39`; "after" adds `agen.aclose()` in `event_stream`'s
`finally`, the `llm_requests_cancelled_total` counter, and an `llm.outcome` span
attribute. Token counts come from Ollama's own log: `eval_count` where the task completed
normally, total context minus prompt where it was cancelled (llama.cpp prints no timing
block for a cancelled task). Request-to-task matching is by unique prompt length — see
the header of `benchmark/disconnect.py`.

### Tokens generated after the client left

| arm | c | requests | tokens to client | tokens generated | after close | wasted | cancelled |
|-----|---|----------|------------------|------------------|-------------|--------|-----------|
| before | 1 | 10 | 1182 | 1220 | 38 | 3.1% | 10/10 |
| before | 4 | 50 | 3895 | 3957 | 62 | 1.6% | 50/50 |
| after | 1 | 10 | 1191 | 1202 | 11 | 0.9% | 10/10 |
| after | 4 | 40 | 3154 | 3490 | 336 | 9.6% | 39/40 |

The `after` c=4 row is dominated by a single request; excluding it, that arm is 37 wasted
tokens over 39 requests (**1.2%**) — the same as `before` within run-to-run spread. The
fix does not reduce wasted tokens, because there were almost none to reduce.

### The one that got away

In `run-disconnect-after-metal-20261115-172242/c4`, request 8 (Ollama task 1431):

| | |
|---|---|
| tokens the client received | 101 |
| tokens Ollama generated | **400** — its full `max_tokens` |
| source | `eval_count`, i.e. llama.cpp printed a normal completion timing block |
| `cancel task` in the log | **absent** |
| client close → Ollama done | 2.738 s |

This is precisely the behaviour the hypothesis predicted, and it happened *with* the fix
in place. It is 1 occurrence in 110 disconnects: 0 of 50 in `before` at c=4, 1 of 40 in
`after`. With one event the arms cannot be separated, so **this is not attributable to
the fix** — and it is not evidence the fix caused it. What it does show is that cleanup is
not guaranteed in either arm.

The reason is structural. `agen.aclose()` lives in `event_stream`'s `finally`, and
reaching that `finally` depends on the same async-generator finalization that was already
closing the upstream. When finalization is late, the explicit close is late too. Making
cancellation deterministic requires detecting the disconnect somewhere that is not inside
the generator being cleaned up — an `http.disconnect` listener, or a pump task owned by
the request. **Untested; not implemented.**

### What the fix actually changed: disconnects became visible

| | before | after |
|---|--------|-------|
| disconnects measured | 60 | 40 |
| rows in `llm_requests_total` | **none** — no `stream="true"` series exists | unchanged by design |
| `llm_requests_cancelled_total` | metric did not exist | **20 of 20** in the main run |
| `llm_tokens_generated_total` | 8 — the warm-up's only | unchanged |
| `llm.outcome` on `llm.request` | absent | `cancelled` / `completed` / `error` |

Source: (source not recorded — read from the live `/metrics` endpoint during the run, not saved to the run directory)

Before the fix a cancelled request incremented nothing: the `done` branch never runs, and
the `except Exception` branch does not catch the unwinding. 60 disconnects that cost real
GPU time were invisible on every dashboard. `llm_requests_cancelled_total` is deliberately
separate from `llm_requests_total` rather than a third `status` value, so existing
success/error ratios keep their meaning.

The tokens Ollama generated for a cancelled request are still **not** counted in
`llm_tokens_generated_total` — the gateway only learns the count from the final chunk,
which by definition never arrives. Known gap, untested as to whether the log-derived count
could be recovered another way.

### Timing

| arm | c | close → `cancel task`, median | max |
|-----|---|-------------------------------|-----|
| before | 1 | 0.031 s | 0.319 s |
| before | 4 | 0.030 s | 0.053 s |
| after | 1 | 0.030 s | 0.056 s |
| after | 4 | 0.034 s | 0.049 s |

Source: `run-disconnect-before-metal-20261115-171955/transcript.txt`

Unchanged by the fix, as expected: the close happens at finalization either way.

### The slot is released promptly

`llm_active_requests` returns to 0 within one 1 s query step of its last non-zero sample
in every cell, before and after — comfortably inside the 5 s scrape interval, and it never
stays elevated. Peak matches the concurrency (1 and 4).
`llm_queue_waiting_requests` stayed at 0 throughout: with 4 slots and c≤4 nothing ever
queued at the gateway. **The semaphore release was never the problem.**

### Two CPU-only runs, kept but not comparable

`run-disconnect-before-20261115-163332/` and `run-disconnect-after-20261115-171317/` were
taken before the Metal check existed and are **invalid for comparison with anything else
in this file**. Both were launched through `/usr/local/bin/timeout`, an x86_64 binary, so
the whole process tree ran under Rosetta; Rosetta started the x86_64 half of Ollama's
universal binary, which has no Metal support, and the server logged
`inference compute id=cpu library=cpu`. Throughput was ~33 tok/s against ~120–140 tok/s on
Metal. They are retained because runs are not destroyed, and because the before/after
comparison *within* that pair is internally consistent. `run_disconnect.sh` now aborts if
`uname -m` disagrees with `hw.optional.arm64`, or if Ollama reports `library=cpu`.
`run-disconnect-smoke-20261115-163121/` is a QUICK-mode harness smoke test at n=3, also
CPU-only, also not data.

---

## Backend concurrency under load (2026-11-15)

The run the write-up cites. Supersedes the 2026-11-14 sweep below, which measured the
same effect but could not retain its traces or metrics — `run_suite.sh` used
`docker compose down -v` at the time, and Jaeger was on in-memory storage, so starting
the second run destroyed the first one's observability data. Both are now preserved.

**Conditions**

| | |
|---|---|
| Date | 2026-11-15 |
| Hardware | Apple M5 Pro |
| Ollama | 0.32.5, llama.cpp / GGML Metal |
| Model | `llama3.2:1b`, warmed directly and through the gateway before each run |
| Gateway | 4 queue slots, `GATEWAY_BACKEND=ollama` (`/api/chat`) |
| Load | streaming, `max_tokens=120`, each scenario run twice |
| Setting verified | `OLLAMA_NUM_PARALLEL:1` / `:4` read back from each server's own log |
| Run dirs | `benchmark/out/run-1-20261115-100640/`, `benchmark/out/run-4-20261115-100823/` |

192/192 requests succeeded across both runs.

### The twelve cells

Both repetitions shown, with the spread between them. The write-up quotes the means.

**`OLLAMA_NUM_PARALLEL=1`**

| scenario | metric | rep 1 | rep 2 | mean | spread |
|----------|--------|-------|-------|------|--------|
| sequential, c=1 | TTFT p50 | 0.175 | 0.175 | **0.175 s** | 0.0% |
| | TTFT p95 | 0.330 | 0.193 | **0.262 s** | 52.4% |
| | latency p50 | 0.740 | 0.830 | **0.785 s** | 11.5% |
| | tokens/sec | 102.3 | 99.3 | **100.8** | 3.0% |
| at capacity, c=4 | TTFT p50 | 2.274 | 2.251 | **2.263 s** | 1.0% |
| | TTFT p95 | 2.435 | 2.502 | **2.468 s** | 2.7% |
| | latency p50 | 3.010 | 2.980 | **2.995 s** | 1.0% |
| | tokens/sec | 104.4 | 105.9 | **105.2** | 1.4% |
| oversubscribed, c=8 | TTFT p50 | 5.324 | 5.347 | **5.335 s** | 0.4% |
| | TTFT p95 | 5.796 | 6.118 | **5.957 s** | 5.4% |
| | latency p50 | 6.220 | 6.080 | **6.150 s** | 2.3% |
| | tokens/sec | 100.7 | 97.9 | **99.3** | 2.8% |

Source: `run-1-20261115-100640/transcript.txt`

**`OLLAMA_NUM_PARALLEL=4`**

| scenario | metric | rep 1 | rep 2 | mean | spread |
|----------|--------|-------|-------|------|--------|
| sequential, c=1 | TTFT p50 | 0.186 | 0.182 | **0.184 s** | 2.2% |
| | TTFT p95 | 0.256 | 0.229 | **0.242 s** | 11.1% |
| | latency p50 | 0.910 | 0.870 | **0.890 s** | 4.5% |
| | tokens/sec | 93.7 | 96.4 | **95.1** | 2.8% |
| at capacity, c=4 | TTFT p50 | 0.270 | 0.346 | **0.308 s** | 24.7% |
| | TTFT p95 | 0.378 | 0.571 | **0.474 s** | 40.7% |
| | latency p50 | 1.390 | 1.430 | **1.410 s** | 2.8% |
| | tokens/sec | 229.3 | 206.2 | **217.8** | 10.6% |
| oversubscribed, c=8 | TTFT p50 | 1.659 | 1.585 | **1.622 s** | 4.6% |
| | TTFT p95 | 2.238 | 1.763 | **2.000 s** | 23.7% |
| | latency p50 | 2.700 | 2.610 | **2.655 s** | 3.4% |
| | tokens/sec | 209.3 | 242.2 | **225.8** | 14.6% |

Source: `run-1-20261115-100640/transcript.txt`

Two cells are too noisy to quote on their own: `=1` sequential TTFT p95 (52.4% spread,
the 7th of 8 samples) and `=4` at-capacity TTFT p95 (40.7%). The load-bearing figures
are tight — at-capacity TTFT p50 has 1.0% spread at `=1` and 24.7% at `=4`, against an
**7.3× difference between the settings**, and aggregate throughput agrees to within 2%
across repetitions.

### Headline

| | `=1` | `=4` | |
|---|---|---|---|
| sequential, c=1 — TTFT p50 | 0.175 s | 0.184 s | same |
| sequential, c=1 — tokens/sec | 100.8 | 95.1 | same |
| at capacity, c=4 — TTFT p50 | 2.263 s | 0.308 s | **7.3× lower** |
| at capacity, c=4 — tokens/sec | 105.2 | 217.8 | **2.07× higher** |
| oversubscribed, c=8 — TTFT p50 | 5.335 s | 1.622 s | 3.3× lower |
| oversubscribed, c=8 — tokens/sec | 99.3 | 225.8 | 2.27× higher |

Source: `run-1-20261115-100640/transcript.txt`

At `=1` aggregate throughput is pinned near 100 tok/s at every concurrency level —
100.8, 105.2, 99.3. Concurrency buys no extra work, only queueing. The `c=1` row is the
control: identical under both settings, because with one request in flight there is
nothing to batch.

### Per-request vs aggregate throughput

Measured over the at-capacity window, where gateway queue wait is effectively zero
(max 0.3 ms), so this is purely backend behaviour.

| setting | per-request p50 | per-request p95 | aggregate | ratio |
|---------|-----------------|-----------------|-----------|-------|
| `=1` | 37.3 | 133.7 | 105.2 | 2.8× |
| `=4` | 72.2 | 103.7 | 217.8 | 3.0× |

Source: `run-1-20261115-100640/transcript.txt`

Two different quantities. `llm_tokens_per_second` is a histogram of **per-request**
rates — one observation per request, its own tokens over its own generation time.
bench.py's `tokens/sec` is **aggregate**: all tokens over wall clock. Do not mix them.

At `=1`, four concurrent requests time-slicing one runner each generate at ~37 tok/s.
At `=4` they run together at ~72 each, so both the per-request rate and the aggregate
roughly double.

### load_ms is not model-load time

Oversubscribed scenario, n=32 per setting, split by whether the request waited at the
gateway (>50 ms) or went straight through.

**`OLLAMA_NUM_PARALLEL=1`**

| metric | group | min | median | max |
|--------|-------|-----|--------|-----|
| `load_ms` | no queue wait | 157.15 | **162.10** | 166.43 |
| | queued >50 ms | 178.96 | **264.73** | 529.99 |
| `unattributed_ms` | no queue wait | 1.80 | **855.38** | 1990.75 |
| | queued >50 ms | 1861.59 | **2094.02** | 2634.30 |
| `eval_ms` | no queue wait | 471.26 | 700.49 | 790.20 |
| | queued >50 ms | 651.96 | 820.00 | 1059.19 |
| `queue_wait_ms` | queued | 649.25 | 3060.91 | 3421.83 |

Source: `run-1-20261115-100640/transcript.txt`

**`OLLAMA_NUM_PARALLEL=4`**

| metric | group | min | median | max |
|--------|-------|-----|--------|-----|
| `load_ms` | no queue wait | 163.35 | **170.04** | 174.08 |
| | queued >50 ms | 187.49 | **286.93** | 485.92 |
| `unattributed_ms` | no queue wait | 3.13 | **11.30** | 14.19 |
| | queued >50 ms | 3.47 | **6.96** | 27.42 |
| `eval_ms` | no queue wait | 829.76 | 956.86 | 1126.34 |
| | queued >50 ms | 878.94 | 1067.72 | 1464.42 |
| `queue_wait_ms` | queued | 1040.65 | 1312.57 | 1858.49 |

Source: `run-1-20261115-100640/transcript.txt`

The model is warm before every run, and uncontended requests load in a tight
157–174 ms under both settings. Requests released from the gateway queue report
1.6–1.7× that — and they do so at `=4` as well, where `unattributed_ms` shows the
backend is not contended at all. So `load_duration` is not purely model load: it
inflates when requests arrive at the backend in a burst. A stronger mechanistic claim
than that is not supported by this data.

The two attributes track different queues:

- **`load_ms` follows the gateway queue** — raised for queued requests under both settings.
- **`unattributed_ms` follows backend contention** — 855–2094 ms at `=1`, 7–11 ms at `=4`,
  and at `=4` it does not rise with gateway queueing.

`eval_ms` is *higher* at `=4` (957 vs 700 median): an individual request generates more
slowly when sharing the GPU, which is the same fact as the per-request rate above.

### Two traces

Both contended, one from each run. Still queryable in Jaeger — badger storage persists
across runs.

| | `=1` — `8a1179c799bdd20856afcbd05e811f7f` | `=4` — `157f8dcd8e9e6ee98ed4c787b3676e94` |
|---|---|---|
| `llm.request` | 7253.03 ms | 3221.74 ms |
| `llm.queue.wait` | 3241.96 ms | 1858.49 ms |
| `llm.inference` | 4008.65 ms | 1358.80 ms |
| `ollama.total_ms` | 3998.78 | 1339.73 |
| `ollama.load_ms` | 380.82 | 424.27 |
| `ollama.prompt_eval_ms` | 14.80 | 17.36 |
| `ollama.eval_ms` | 968.86 | 891.21 |
| **`ollama.unattributed_ms`** | **2634.30** | **6.89** |
| `first_token` → `ttft_ms` | 6282.98 | 2329.97 |
| `first_token` → `since_generation_start_ms` | 3039.65 | 467.30 |

Source: `run-1-20261115-100640/transcript.txt`

`load_ms` and `eval_ms` are near-identical between the two; `unattributed_ms` differs by
382×. `load_ms` is actually *higher* in the `=4` trace (424 vs 381) despite that request
facing no backend contention — consistent with the burst finding above.

### A counter caveat for screenshots

`llm_tokens_generated_total` lives in the gateway process, so clearing Prometheus series
between runs does not reset it. If the gateway container is not restarted, the "Total
Tokens Generated" panel shows the sum of every run since it started — 18,465 after these
two, against 7,674 and 7,717 actually generated. `run_suite.sh` now restarts the gateway
at the start of each run.

---

## Backend concurrency under load (2026-11-14)

The headline run. Full sweep at `OLLAMA_NUM_PARALLEL=1` and `=4`, via
`benchmark/run_suite.sh`, which refuses to proceed unless the setting actually reached
the server.

**Conditions**

| | |
|---|---|
| Date | 2026-11-14 |
| Hardware | Apple M5 Pro |
| Ollama | 0.32.5, llama.cpp / GGML Metal |
| Model | `llama3.2:1b`, warmed directly and through the gateway before each run |
| Gateway | 4 queue slots, `GATEWAY_BACKEND=ollama` (`/api/chat`) |
| Load | streaming, `max_tokens=120`, each scenario run twice |
| Prometheus | fresh volume per run (`docker compose down -v`) |
| Transcripts | `run-1-20261114-174843.txt`, `run-4-20261114-175727.txt` |

`tokens/sec` here is **aggregate**: all tokens ÷ wall clock. It is not the same as the
Grafana `llm_tokens_per_second` panel, which is a histogram of per-request rates — at
`=4` the median individual request ran at ~77 tok/s while the system did ~215.

### OLLAMA_NUM_PARALLEL=1

| scenario | lat p50 | lat p95 | TTFT p50 | TTFT p95 | tok/s | ok |
|----------|---------|---------|----------|----------|-------|-----|
| sequential, c=1 | 0.71 / 0.83 s | 0.94 / 0.96 s | 0.177 / 0.169 s | 0.223 / 0.202 s | 105 / 95 | 8/8 |
| at capacity, c=4 | 3.27 / 3.20 s | 3.49 / 3.44 s | 2.452 / 2.417 s | 2.684 / 2.656 s | 100 / 102 | 24/24 |
| oversubscribed, c=8 | 6.01 / 6.13 s | 6.23 / 6.32 s | 5.193 / 5.414 s | 5.492 / 5.561 s | 103 / 102 | 16/16 |

### OLLAMA_NUM_PARALLEL=4

| scenario | lat p50 | lat p95 | TTFT p50 | TTFT p95 | tok/s | ok |
|----------|---------|---------|----------|----------|-------|-----|
| sequential, c=1 | 0.76 / 0.85 s | 0.95 / 0.98 s | 0.179 / 0.184 s | 0.243 / 0.229 s | 106 / 92 | 8/8 |
| at capacity, c=4 | 1.51 / 1.40 s | 2.01 / 1.57 s | 0.204 / 0.228 s | 0.455 / 0.427 s | 202 / 228 | 24/24 |
| oversubscribed, c=8 | 2.84 / 2.46 s | 3.45 / 2.76 s | 1.767 / 1.513 s | 2.167 / 1.751 s | 214 / 234 | 16/16 |

Source: (source not recorded — read from Jaeger spans by hand, 2026-11-13, before run directories existed)

Both repetitions are shown. Each run is 96 requests across its six scenario-runs;
192/192 succeeded over the two runs, with no errors.

### Side by side

| | `=1` | `=4` | |
|---|---|---|---|
| sequential, c=1 — TTFT p50 | 0.173 s | 0.181 s | same |
| sequential, c=1 — tok/s | 100 | 99 | same |
| at capacity, c=4 — TTFT p50 | 2.43 s | 0.216 s | **11× lower** |
| at capacity, c=4 — tok/s | 101 | 215 | **2.1× higher** |
| oversubscribed, c=8 — TTFT p50 | 5.30 s | 1.64 s | 3.2× lower |
| oversubscribed, c=8 — tok/s | 102 | 224 | 2.2× higher |

Source: (source not recorded — derived from the two tables above)

### What this shows

**At `=1`, throughput is pinned at ~100 tok/s whether 1, 4, or 8 requests are in
flight.** Concurrency buys nothing; it only makes callers wait, and TTFT climbs
0.17 s → 2.43 s → 5.30 s. At `=4` throughput roughly doubles as soon as there is
anything to batch, and TTFT at capacity is an order of magnitude lower.

The `c=1` row is the control: identical under both settings, because with one request
in flight there is nothing to batch.

The oversubscribed row isolates the gateway's own queue. At `=4` the backend is no
longer the constraint, yet TTFT still rises to 1.64 s at `c=8` — that is 8 requests
waiting on 4 slots, which is admission control working as designed, not backend
contention.

### The same effect in a single trace

Two `llm.inference` spans from these runs:

| | `=1` (trace `3f8a624`) | `=4` (trace `93e0053`) |
|---|---|---|
| `llm.queue.wait` | 3.21 s | 1.52 s |
| `ollama.total_ms` | 2957.51 | 1120.43 |
| `ollama.eval_ms` | 690.06 | 913.49 |
| `ollama.prompt_eval_ms` | 11.62 | 16.57 |
| `ollama.load_ms` | 399.34 | 181.38 |
| **`ollama.unattributed_ms`** | **1856.50** | **9.00** |
| `first_token` → `ttft_ms` | 5488.74 | 1735.98 |
| `first_token` → `since_generation_start_ms` | 2276.24 | 213.41 |

Source: (source not recorded — read from Jaeger spans by hand, 2026-11-13)

`unattributed_ms` is the term that moves: 1856 ms of the `=1` request's time inside
Ollama is attributable to neither load, prompt eval, nor its own token generation —
it is waiting behind other requests. At `=4` that collapses to 9 ms. Both traces also
show a large `queue.wait`, which is the gateway's slots, a separate queue from the
backend's.

---

## Does OLLAMA_NUM_PARALLEL change anything? (earlier probe)

Superseded by the sweep above, which uses larger samples and repetitions. Kept because
it is where the measurement method was worked out.

**Conditions**

| | |
|---|---|
| Date | 2026-11-13 |
| Hardware | Apple M5 Pro |
| Ollama | 0.32.5 |
| Runner | llama.cpp / GGML Metal |
| Model | `llama3.2:1b`, warmed before each run |
| Gateway | 4 queue slots (`GATEWAY_MAX_CONCURRENT_REQUESTS=4`) |
| Load | 4 concurrent **streaming** requests, `max_tokens=60` |
| Why 4 | Matches the gateway's slot count, so nothing queues at the gateway and all 4 reach Ollama at once. This isolates Ollama's own scheduling. |

Timings are read off the `llm.inference` span in Jaeger.
`unattributed_ms = ollama.total_ms − (load_ms + prompt_eval_ms + eval_ms)`.

### OLLAMA_NUM_PARALLEL=1

| # | span_ms | total_ms | eval_ms | unattributed_ms |
|---|---------|----------|---------|-----------------|
| 0 | 348.2   | 338.0    | 118.6   | 1.3             |
| 1 | 754.2   | 746.2    | 128.9   | 419.0           |
| 2 | 614.6   | 608.9    | 129.7   | 282.3           |
| 3 | 476.4   | 471.1    | 126.5   | 148.3           |

**wall = 0.79s**, contention spread = 418ms

### OLLAMA_NUM_PARALLEL=4

| # | span_ms | total_ms | eval_ms | unattributed_ms |
|---|---------|----------|---------|-----------------|
| 0 | 593.0   | 589.3    | 357.9   | 1.9             |
| 1 | 584.3   | 576.1    | 244.0   | 33.3            |
| 2 | 544.0   | 537.2    | 205.6   | 32.6            |
| 3 | 535.1   | 525.4    | 196.4   | 32.1            |

**wall = 0.64s**, contention spread = 31ms

### What this shows

Requests genuinely run concurrently at `=4`:

- Contention time collapses from up to 419ms down to a flat ~32ms.
- Per-request durations go from staggered (348–754ms) to uniform (535–593ms).
- Wall time drops 19%.
- `prompt_eval_ms` rises to ~106ms on requests 1–3 at `=4` — the batched prefill, i.e.
  the requests sharing a forward pass.

### Two corrections worth keeping

**Ollama's `total_duration` already includes its own queue wait.** An earlier attempt
measured `inference span duration − ollama.total_ms` on the assumption that the gap was
backend queue time. It isn't: that gap is flat at 4–9ms in every configuration, because
it only contains HTTP round-trip overhead between the gateway container and Ollama on the
host. The term that actually tracks contention is `total_ms` minus the phases Ollama
attributes to the request, which is what `ollama.unattributed_ms` reports.

**The first version of this experiment was invalid.** Both runs were secretly at `=1` —
see the launch note in the README. An earlier draft concluded "Ollama serializes
regardless of the setting." That was an artifact of the broken setup and is not true.

---

## The first-byte budget (2026-11-25)

A per-tier deadline on the wait for the first chunk. If it expires, the attempt is
cancelled and the next backend in the chain is tried. Off by default on every tier.

Two measurements bracket the decision: what the budget costs when nothing is wrong, and
what it buys when something is. They were run in that order, because the first decides
what value to recommend.

### Conditions, both runs

| | |
|---|---|
| Date | 2026-11-25, 16:47–17:05 MST |
| Hardware | Apple M5 Pro (`Mac17,9`), arm64 |
| Ollama | 0.32.5, `library=Metal` verified on every server |
| Gateway | compose, shipped 4 queue slots |
| Model | `llama3.2:1b`, `max_tokens=120`, streaming |
| Chain | `fast` = [ollama@11434, openai@11435/v1] — both local, so no price is implied |
| Budget under test | **1.0 s** |
| Runner | `benchmark/run_first_byte_budget.sh`, `benchmark/run_stalled_backend.sh` |
| Validity | both runs `VALID` — 10/10 and 8/8 declared expectations met |

### Case 1: overload. A healthy backend that is merely busy

One Ollama at `OLLAMA_NUM_PARALLEL=1`, n=24 c=4, so requests queue on the backend.

Source: `run-first-byte-budget-20261125-164722/budget-analysis.txt`

| the unbounded arm | |
|---|---|
| post-slot first-byte wait, p50 | **2285 ms** |
| p90 / max | 2480 ms / **2598 ms** |
| min (the one uncontended request) | **195 ms** |
| succeeded | **24 / 24** |

The distribution is effectively bimodal: one request at 195 ms, the rest clustered at
2.2–2.6 s. **A 7–13× spread with nothing wrong**, which is the entire difficulty in
choosing a budget — an idle reading off a dashboard is not the number that matters.

Source: `run-first-byte-budget-20261125-164722/budget-analysis.txt`,
`run-first-byte-budget-20261125-164722/budget/samples.json`

| what a 1.0 s budget does to that | |
|---|---|
| counterfactual, from the unbounded arm's own waits | **22 of 24 = 91.7%** abandoned |
| …of which would have succeeded | **22** (the arm's success rate is 100%) |
| actually observed in the budget arm | **14 of 24 = 58.3%** fell back |
| failed, either arm | **0** |

**The counterfactual is an upper bound, not a prediction.** It is computed from a system
carrying all its load on one backend; a budget that fires moves work off that backend and
shortens the queue behind it. The budget changes the load it is reacting to, so the
observed 58.3% coming in under the predicted 91.7% is the mechanism working.

#### The budget made this faster, which is the trap

Source: `run-first-byte-budget-20261125-164722/budget-analysis.txt`

| | control | budget | |
|---|---|---|---|
| p50 client TTFT | 2290 ms | **1200 ms** | 1.9× faster |
| p90 client TTFT | 2490 ms | **1273 ms** | 2.0× faster |

**The speed-up is the second backend, not the budget.** The control arm ran all 24
requests through one Ollama slot; the budget arm had two servers doing the work. That is
extra capacity, and extra capacity is what halved the latency. The budget only decided
*when* to use it — badly, by abandoning requests already in flight. Hand the control arm
the same two backends behind any ordinary round-robin and it would very likely also have
been faster, without discarding any work **(not run)**. Nothing here says a timeout is a good way to reach a second
backend; it says that a tier which is one server short will look better under almost any
intervention that adds one.

So: **below the at-capacity first-byte time the budget stops being a timeout and becomes a
load balancer**, and a poor one — it balances by abandoning work already in flight, with
no view of the other backend's load.

Why the improvement does not generalise:

- Make the fallback target **metered** and the same 58.3% is 14 of 24 requests on an
  invoice, for work the primary would have completed.
- And **"14 of 24 on the invoice" may understate it.** If the *primary* is the paid
  backend, an attempt abandoned before its first byte has still had its prompt submitted,
  and **may still be billed for input tokens — untested, Bedrock**. If it is, the budget
  bills twice for one answer: once on the abandoned primary and once on the fallback.
  Settling it needs a credentialed profile.
- Make it **shared capacity** and there is no idle server to absorb the load, so the win
  disappears while the abandoned work remains.
- It holds only while the second backend is **idle** — i.e. while the gateway is
  under-provisioned in a way a load balancer would fix properly.

**One comparison that looks informative and is not.** Within the budget arm, fallen-back
requests show a higher TTFT than normally-served ones (1231 ms vs 587 ms). That is
selection, not cost: a request falls back *because* it met a busy primary, so the
fallen-back group is the slow group by construction. The arms are the only unconfounded
comparison. An earlier draft of this section drew the opposite conclusion from exactly
that within-arm figure.

### The 2.6 s is a configuration effect, not a backend property

The gateway admitted **4** concurrent requests against Ollama's **1**. So the queue was
not at the gateway — it was inside the backend, which is Part 1's two-queues finding
arriving by a different route. `first_byte_ms` is measured after the *gateway's* slot is
granted, and at 4 slots against 1 that admission is nearly free, so the figure is
dominated by the backend's own queue.

What that queue contains is **whole generations of the requests ahead**, not prefills. A
request admitted fourth waits for three completions before its own prefill starts. So:

Source: `run-first-byte-budget-20261125-164722/control/samples.json` for the
distribution; the scaling argument below is reasoning from it, not a separate measurement.

| | |
|---|---|
| post-slot first-byte wait scales with | the **generation time of the requests ahead of it** |
| completions in this run | ~60 tokens (`max_tokens=120`, mostly shorter answers) |
| at `max_tokens=400` | **several times higher, untested** — the wait is roughly (queue depth) × (tokens per answer) ÷ (tokens per second) |

Two consequences for anyone setting a budget:

**Measure the at-capacity figure at your real output-length distribution.** A budget tuned
on short answers will fire constantly once the same tier serves long ones, because the
number it was tuned against is a function of how much text the requests ahead are
generating. These were ~60-token completions; a tier serving 400-token answers at the same
concurrency would need a budget several times larger for the same behaviour.

**Or remove the backend queue instead.** If gateway admission matches backend parallelism,
the wait moves to the gateway, where the budget does not see it — and the post-slot
first-byte time collapses towards prefill alone. That is measured in the next section.

### Case 2: a backend that accepts and never answers

`benchmark/stall_server.py` answers `/api/tags` so the health check passes, then accepts
`POST /api/chat` and never responds — no error, no close. This is the fault a first-byte
budget is for, and it is not the one above.

Source: `run-stalled-backend-20261125-174401/nobudget/report.txt`,
`run-stalled-backend-20261125-174401/rep1/report.txt`,
`run-stalled-backend-20261125-174401/rep2/report.txt`

| | no budget | budget 1.0 s, rep 1 | rep 2 |
|---|---|---|---|
| requests | 4 | 24 | 24 |
| p50 client TTFT | **15 289 ms** | **1182 ms** | **1180 ms** |
| max client TTFT | 15 324 ms | 1299 ms | 1281 ms |
| p50 e2e | 16 401 ms | 1998 ms | 2159 ms |
| fell back | 4 / 4 | 24 / 24 | 24 / 24 |
| failed | **0** | **0** | **0** |

Two repeats agree to 2 ms at p50.

#### The backend's own view: when the connection was actually closed

Source: `run-stalled-backend-20261125-174401/stall-intervals.txt`

Counting fallbacks shows the gateway *stopped waiting*. It does not show that it hung up,
and a backend still holding the socket is still generating for a client that has gone —
the Stage 1b waste arriving by another route. So the stall server times every stalled
POST from accept to close, from its own side:

| arm | n | held_ms p50 | min | max | under 2 s | over | still open at shutdown |
|---|---|---|---|---|---|---|---|
| no budget | 4 | **15 014** | 15 008 | 15 046 | 0 | 4 | **0** |
| budget, rep 1 | 24 | **1014** | 1002 | 1055 | 24 | 0 | **0** |
| budget, rep 2 | 24 | **1013** | 998 | 1022 | 24 | 0 | **0** |
| (pre-run probe) | 1 | 4022 | — | — | 0 | 1 | 0 |

The budget arm's p50 of **1014 ms against a 1000 ms budget** is the independent
confirmation: measured at the other end of the connection, with no shared clock, the
socket closes 14 ms after the deadline. The no-budget arm is the control that the timer
measures something real — same sockets, same code path, held to `request_timeout`.

Three ways this could have passed while being wrong, each now excluded:

Source: the expectation list in `run-stalled-backend-20261125-174401/validity-report.txt`
(17 expectations, 0 failed).

| | |
|---|---|
| a socket closed only when the server shut down | logged as `outcome=shutdown`, given **no** under/over token, and `expect_absent` in both arms. **0 occurrences** |
| a socket held to `request_timeout` instead of the budget | would log `held=over`; `expect_absent` in the budget arm |
| the timer not measuring anything | the no-budget arm must log `held=over`, and must log no `held=under` |

The first of those was a real gap: the original detection used `self.rfile.closed`, which
describes the server's own file object and never flips when a peer disappears. It logged
**zero** abandons across 106 connections that had certainly been abandoned, and the runs
passed anyway because nothing asserted it.

**The budget does not rescue these requests — they already recovered.** With no budget,
all four still fell back and succeeded: `request_timeout` expired and the existing
classifier treated the read timeout as retryable. What the budget changes is how long
that takes. The no-budget arm ran with `request_timeout` lowered to **15 s** so the arm
would finish at all; at the shipped **120 s** the same stall holds a queue slot for ~120 s
per request.

Source: `run-stalled-backend-20261125-174401/nobudget/report.txt`,
`run-stalled-backend-20261125-174401/rep1/report.txt`

| | |
|---|---|
| measured improvement, at `request_timeout=15 s` | **12.9×** (15 282 → 1181 ms) |
| implied at the shipped `request_timeout=120 s` | ~100×, **untested** — not run, because 24 requests × 120 s is 48 minutes of wall clock to re-learn a ratio |

### Case 3: matching gateway admission to backend parallelism

The previous two cases ran the shipped 4 gateway slots against Ollama's 1, which is what
put the queue inside the backend. This arm sets `GATEWAY_MAX_CONCURRENT_REQUESTS=1` so
admission matches backend parallelism, and runs the same two experiments unchanged:
`OLLAMA_NUM_PARALLEL=1`, c=4, budget 1.0 s.

| | |
|---|---|
| Date | 2026-11-25, 17:15–17:21 MST |
| Run dirs | `run-first-byte-budget-slots1-20261125-171529/`, `run-stalled-backend-slots1-20261125-174529/` |
| Validity | both `VALID` — 11/11 and 9/9, including a new expectation that the gateway actually came up at the slot count asked for |

#### Healthy traffic: the budget stops firing

Source: `run-first-byte-budget-slots1-20261125-171529/budget-analysis.txt`,
`run-first-byte-budget-slots1-20261125-171529/budget/samples.json`

| post-slot first-byte wait | 4 slots (Case 1) | 1 slot |
|---|---|---|
| p50 | 2285 ms | **167 ms** |
| p90 | 2480 ms | **194 ms** |
| max | 2598 ms | **242 ms** |

| | control | budget 1.0 s |
|---|---|---|
| fell back | 0 / 24 | **0 / 24** |
| succeeded | 24 / 24 | 24 / 24 |

**Zero fallbacks on healthy traffic**, as predicted. With admission matched, the only
thing left inside the budget's window is the backend's own prefill — 167 ms p50, 242 ms
max — so a 1.0 s budget sits roughly 4× above the worst case instead of well below it.
The same budget that abandoned 58% of this traffic at 4 slots abandons none at 1.

#### Where the wait went

Source: `run-first-byte-budget-slots1-20261125-171529/control/samples.json`

| client TTFT | 4 slots, control | 1 slot, control | 1 slot, budget |
|---|---|---|---|
| p50 | 2290 ms | **2600 ms** | **2737 ms** |
| max | 2604 ms | 2946 ms | 3202 ms |

This is **not an improvement and not a regression** — it is where the wait moved. The work
is unchanged: one Ollama slot still serves 24 requests, so the queue has to exist
somewhere. At 4 slots it sat inside the backend, where `first_byte_ms` measured it; at 1
slot it sits in the gateway's admission queue, which the budget deliberately does not
count. The client waits about the same either way.

That is the point, and also the limit of the technique: **matching admission does not make
the tier faster, it makes the budget meaningful.** A budget can only see what happens
after admission, so moving the queue in front of admission is what lets a small budget
distinguish "stalled" from "busy".

#### The stall is still caught, at the same moment

Source: `run-stalled-backend-slots1-20261125-174529/rep1-gateway.log`,
`run-stalled-backend-slots1-20261125-174529/rep2-gateway.log`

Two different quantities, kept apart on purpose — the first is what the budget controls,
the second is what the client experiences.

| | 4 slots | 1 slot, rep 1 | rep 2 |
|---|---|---|---|
| **closed, backend's own clock** p50 | 1014 ms | **1017 ms** | **1014 ms** |
| **stall caught, post-slot** p50 | 1173 ms | **1163 ms** | **1162 ms** |
| **stall caught, post-slot** max | 1291 ms | 1185 ms | 1168 ms |
| **client TTFT** p50 (post-slot + gateway queue) | 1182 ms | **6123 ms** | **6073 ms** |
| fell back | 24 / 24 | 24 / 24 | 24 / 24 |
| still open at shutdown | 0 | 0 | 0 |
| failed | 0 | 0 | 0 |

The budget fires at the same instant regardless of admission. All three rows measure the
same event from further away: the backend sees its socket close at **~1014 ms**, the
gateway records **~1163 ms** post-slot (the extra ~150 ms is the fallback's prefill), and
the client sees **~6100 ms** — which is almost entirely the gateway queue.

**The 6123 ms is not the budget failing to fire.** With one slot, a request waits behind
up to three others each spending ~1.2 s on the stalled primary before being handed on.
Read the backend row to judge the budget's timing, the post-slot row to judge the
gateway, and the client row to judge the deployment.

#### Matched admission makes an *unbudgeted* stall worse

Source: `run-stalled-backend-slots1-20261125-174529/nobudget/report.txt`

| no budget, `request_timeout=15 s` | 4 slots | 1 slot |
|---|---|---|
| p50 client TTFT | 15 289 ms | **38 757 ms** |
| max client TTFT | 15 324 ms | **62 223 ms** |
| held_ms, backend's own clock | 15 014 ms | 15 034 ms |
| failed | 0 | 0 |

The backend row is the same in both: each individual stall still lasts one
`request_timeout`. What changes is how many can be served at once.

An unintended but clear result. With one slot, each stalled request holds the gateway's
only slot for the entire `request_timeout` and nothing else is admitted, so four requests
serialise into ~62 s instead of overlapping into ~15 s. Matching admission concentrates
the cost of a stall rather than spreading it — which makes the budget *more* valuable in
exactly the configuration that makes it well-behaved, not less.

**`slots=1` is the extreme of matched admission, not its typical shape.** A stall holds
one of P slots, so at `OLLAMA_NUM_PARALLEL=4` it blocks a quarter of capacity and the
other three slots keep serving. The 62 s is for c=4 and a 15 s timeout and grows with
both; at the shipped 120 s timeout it would be minutes (**untested**). The single slot was
chosen to make the backend queue unambiguous, not because it is what anyone would deploy.

### Choosing a budget

The two cases together give a rule with numbers behind it:

Source: both runs — `run-first-byte-budget-20261125-164722/budget-analysis.txt` for
the at-capacity distribution, `run-stalled-backend-20261125-174401/rep1/report.txt` for
the stall case.

**Match gateway admission to backend parallelism; then set the budget above the p99 of
`first_byte_ms` measured at your real prompt-length distribution.** Failing that, set it
above the backend's measured at-capacity first-byte time.

Case 3 is why the order is that way round. With `max_concurrent_requests` equal to the
backend's parallelism, the only thing inside the budget's window is the backend's own
prefill — the window stops containing other requests' work and starts containing only
this request's. Without it, the window holds whole generations of the requests ahead, the
honest value is 2.6 s or more, and it moves with output length.

**Prefill is not a constant, so "just above prefill" is not a value.** It scales with
prompt length, and the prompts here were short — one sentence, giving 167 ms p50 and
242 ms max. A long RAG prompt carrying retrieved context can take seconds to prefill on
the same hardware and model, which is why the rule names a percentile of your own
measurement rather than a number from this table. **Untested here** at long prompt
lengths: every figure in this section comes from one short prompt.

Matching admission is not free: it does not make the tier faster (the queue moves to the
gateway, it does not disappear), and it makes an *unbudgeted* stall markedly worse. It
makes the budget meaningful, which is a different claim.

The supporting facts, from
`run-first-byte-budget-20261125-164722/budget-analysis.txt` (4 slots) and
`run-first-byte-budget-slots1-20261125-171529/budget-analysis.txt` (matched):

| | |
|---|---|
| The at-capacity figure here | **2.6 s** max, for `llama3.2:1b`, 4 gateway slots against 1 Ollama slot, ~60-token completions |
| The same figure at matched admission | **242 ms** max — prefill alone |
| A budget below the at-capacity figure | abandons up to **92%** of healthy traffic |
| The same budget at matched admission | abandons **none** |
| Stall protection at a correct value | free — a stalled backend never produces a first byte, so any finite budget catches it |
| If load spreading is the goal | use a load balancer; the budget achieves it only by abandoning in-flight work |

`first_byte_ms` on `request_completed` is logged for exactly this purpose: run the tier
with no budget, read p99 and the max off your own logs, set the budget above them.

Do not reuse the 2.6 s. It is not a property of the backend — see below.

### Not measured

Source for the figures cited as measured below:
`run-first-byte-budget-20261125-164722/budget-analysis.txt`

| | |
|---|---|
| A budget against a **remote** backend | **untested, Bedrock** — no credentialed profile yet |
| Whether a **hedge** would beat cancel-and-fall-back on latency | untested. The argument in `main.py` is about load and cost, not latency |
| The ~100× figure at the shipped `request_timeout` | untested, extrapolated from the 15 s arm |
| Budget behaviour when concurrency **exceeds** the gateway's slot count | measured in Case 3: at 1 slot against c=4 the two diverge sharply (167 ms post-slot vs 2600 ms client TTFT). At slots ≥ concurrency they nearly coincide (2285 vs 2290 ms) |
| Whether a round-robin over the same two backends matches the budget arm's latency | **not run** — stated as a prediction only |
| Output-length sensitivity of the at-capacity figure | **untested** at `max_tokens=400`; the ~60-token figure is the only one measured |
| Whether a cancelled attempt is billed for input tokens | **untested, Bedrock** |
| A tier whose chain crosses **kinds with different latencies** | untested — both backends here are local Ollama |


---

## Eval set v2: the four checks, corrected (2026-12-19)

v1 (`1bad7ca`) had four mechanical checks that disagreed with the hand grades, recorded
above under "wrong in four places, in both directions". **v1's numbers are final and are
not re-run under that name.** v2 corrects the checks; nothing has been measured with it
yet.

The correction is shown, not asserted: `eval/replay.py` applies the v2 checks to v1's
stored completions and compares each changed cell with the author's `content` grade.

Source: `run-eval-1bad7ca-20261116-174250/replay.txt`

| prompt | tier | v1 check | v2 check | author | |
|--------|------|----------|----------|--------|---|
| `code-02` | fast | pass | **FAIL** | FAIL | agrees — `from typing import Add` does not import; the new `python` check executes the code |
| `code-04` | balanced | FAIL | **pass** | pass | agrees — `` `-L` `` with a backtick boundary |
| `code-08` | fast | FAIL | **pass** | pass | agrees — `--format=%s` prints one line per commit |
| `code-08` | balanced | FAIL | **pass** | pass | agrees — `--format=oneline` |
| `code-06` | fast | pass | **FAIL** | pass | **stricter than the author, by design** — see below |
| `code-06` | balanced | pass | **FAIL** | pass | same |

Six cells change. Four now match the hand grade. No cell the author did not flag has
moved, which is the test that this is a correction and not a different eval.

**`code-06` is the one place v2 overrules the author.** Both tiers answered `\d{4}`, and
the author passed both with the note that, unanchored, it also matches inside `12345`.
The prompt says *exactly* four digits; `^\d{4}$` is the answer to that, and v2 requires
the anchors. This lowers both tiers' code-content by one relative to the hand grade and
cannot change the tier comparison, because both gave the same answer.

What v2 does not do: touch any prompt's wording, change the other 26 checks, or
re-grade v1. The hash recorded in every report now covers `eval/run.py` as well as
`prompts.jsonl`, because the `python` check type is a change to how a check is
*evaluated*, and that would otherwise have been invisible in a run's conditions.

| | |
|---|---|
| v2 pass rates per tier | **not yet run.** A run needs both local tiers and the author's grading pass; it is queued behind the Bedrock cells so `powerful` can be included in the same set |

---

## Part 3 baseline: the gateway in front of a batching engine (2026-12-21)

What does the gateway cost in front of vLLM at 1, 8 and 32 concurrent requests? The path —
straight to vLLM, or through the gateway — is the only difference between the two arms.

### Conditions

| | |
|---|---|
| Date | 2026-12-21, 00:25–00:40 UTC |
| Hardware | one NVIDIA L40S on Modal, 8 CPU cores and 32 GiB reserved; driver 620.70.10, CUDA runtime 13.0 |
| Engine | vLLM 0.35.0, Transformers modeling backend (`--model-impl auto`), FlashAttention 2, FlashInfer kernels disabled |
| Model | `meta-llama/Llama-3.1-8B-Instruct` @ `0e9e39f249a16976918f6564b8830bc894c89659`, bfloat16, `max_model_len` 32768 |
| Engine flags | `--max-num-seqs 256 --max-num-batched-tokens 2048 --gpu-memory-utilization 1.0`, prefix caching on, chunked prefill on, async scheduling on (depth 2), CUDA graphs on |
| KV capacity | 219,136 tokens (6.69× the context) |
| Gateway | commit `306a941` in its own virtualenv (starlette 0.38.6), one uvicorn process, admission limit 64, first-byte budget off, auth and rate limits off, tracing off |
| Topology | vLLM, gateway and load generator in one container, over 127.0.0.1 |
| Load | streaming, `max_tokens=256`, `temperature=0`, a distinct nonce per prompt, 81.5 prompt tokens mean; closed loop |
| Trials | 12 cells: {direct, gateway} × c ∈ {1, 8, 32} × 2 repeats, ordered direct, gateway, gateway, direct; 20 / 64 / 128 requests per cell; 16 warm-up requests not counted |
| Predictions | `benchmark/predictions/part3-baseline.md` @ `8f9983f`, committed before the run |
| Run dir | `benchmark/out/run-part3-baseline-20261221-002541/` — VALID, 77 of 77 expectations |
| Before it | a third smoke, `run-part3-smoke-20261221-001600`, had already written Inductor's and Triton's caches to the Volume |

Every figure below is from `benchmark/analysis/run-part3-baseline-20261221-002541/summary.txt` or
`benchmark/analysis/run-part3-baseline-20261221-002541/waves.txt`, which `benchmark/part3_summary.py`
derives from that run's `cells/<label>/report.txt`, `samples.json`, `vllm-delta.txt`,
`gauges.csv`, `gpu.csv`, `cpu.csv`, `gateway.log` and `calibration/bench-serve.json`. The
analysis files sit outside the run directory, which matches its manifest exactly.

**n for every figure:** a cell is 20 requests at c=1, 64 at c=8 and 128 at c=32, and each
arm has 2 cells per concurrency. Percentiles are over one cell's requests. Because requests
arrive in waves (below), a c=8 cell is 8 waves and a c=32 cell is 4.

### Latency and throughput, per cell

Source: `benchmark/analysis/run-part3-baseline-20261221-002541/summary.txt`

| cell | TTFT p50 / p90 / max (ms) | e2e p50 (s) | tokens/s per request | aggregate tokens/s | reached `max_tokens` |
|---|---|---|---|---|---|
| c=1 direct, rep 1 / 2 | 32 / 33 / 54 · 32 / 36 / 55 | 5.43 · 5.43 | 47.4 · 47.4 | 47.1 · 47.1 | 20/20 · 20/20 |
| c=1 gateway, rep 1 / 2 | 36 / 41 / 69 · 37 / 38 / 61 | 5.44 · 5.44 | 47.4 · 47.4 | 47.0 · 47.1 | 20/20 · 20/20 |
| c=8 direct, rep 1 / 2 | 89 / 99 / 135 · 88 / 91 / 94 | 5.75 · 5.75 | 45.3 · 45.3 | 355.7 · 356.1 | 64/64 · 64/64 |
| c=8 gateway, rep 1 / 2 | 99 / 109 / 138 · 101 / 105 / 109 | 5.76 · 5.76 | 45.2 · 45.2 | 355.0 · 354.8 | 64/64 · 64/64 |
| c=32 direct, rep 1 / 2 | 164 / 250 / 254 · 202 / 249 / 250 | 6.50 · 6.48 | 40.5 · 40.9 | 1256.9 · 1260.0 | 128/128 · 128/128 |
| c=32 gateway, rep 1 / 2 | 196 / 309 / 312 · 201 / 306 / 308 | 6.53 · 6.51 | 40.4 · 40.7 | 1248.5 · 1252.7 | 128/128 · 128/128 |

Aggregate throughput scales 7.55× from c=1 to c=8 and 3.54× from c=8 to c=32, while each
request slows only from 47.4 to 40.5 tokens/s. Direct cells repeat to within 0.25% in
aggregate throughput at every concurrency.

### Gateway overhead (gateway − direct)

Source: `benchmark/analysis/run-part3-baseline-20261221-002541/summary.txt`

| | c=1 (n=20 per cell) | c=8 (n=64 per cell) | c=32 (n=128 per cell) |
|---|---|---|---|
| TTFT p50, rep 1 / rep 2 (ms) | +4.0 / +5.0 | +10.0 / +13.0 | +32.0 / −1.0 (unstable, see below) |
| TTFT p90, direct → gateway (ms), rep 1 / rep 2 | 33 → 41 / 36 → 38 | 99 → 109 / 91 → 105 | **250 → 309 / 249 → 306** |
| gateway `first_byte_ms` p50, rep 1 / rep 2 (ms) | 33 / 33 | 90 / 90 | 167 / 176 |
| client TTFT p50 − `first_byte_ms` p50, gateway cells (ms) | 3 / 4 | 9 / 11 | **29 / 25** |
| aggregate tokens/s, rep 1 / rep 2 | −0.21% / 0.00% | −0.20% / −0.37% | −0.67% / −0.58% |
| gateway process CPU, mean / max (one core = 100%) | 2% / 8% | 6% / 16% | 16% / 25% |

- **The gateway's TTFT cost at c=32 is in the p90:** 250 → 309 ms and 249 → 306 ms, the
  same in both repeats (n=128 per cell, 2 cells per arm). Alongside it, client TTFT sits
  25–29 ms above the gateway's own `first_byte_ms` at p50 (2 gateway cells, n=128 each).
- **The c=32 p50 is unstable and is not used.** The direct arm's own p50 moved from 164 to
  202 ms between repeats, so gateway minus direct came out +32 ms and −1 ms. The next
  section shows why.
- **At c=1 and c=8 the p50 cost is +4 to +5 ms and +10 to +13 ms** (2 pairs of cells each).
- **Throughput overhead is noise.** Every difference is under 1%, below the series' 2%
  threshold. Note only: at c=32 the sign is the same in both repeats and the size exceeds
  the 0.25% direct repeat-to-repeat spread.
- **The single uvicorn process is not a bottleneck at c=32:** it averaged 16% of one core
  and peaked at 25%.

### A property of the load generator: requests arrive in waves

Source: `benchmark/analysis/run-part3-baseline-20261221-002541/waves.txt`

The loader is closed-loop and every request generates exactly 256 tokens, so requests
finish together and their replacements start together.

| | c=8 (n=64 per cell, 4 cells) | c=32 (n=128 per cell, 4 cells) |
|---|---|---|
| waves per cell | 8, of 8 requests each | 4, of 32 requests each |
| time between waves | about 5.7 s | about 6.5 s |
| start spread inside a wave, direct | 21–49 ms | 24–113 ms |
| start spread inside a wave, gateway | 21–191 ms | 24–257 ms |

Arrivals are synchronized in every c=8 and c=32 cell, and the spread inside a wave grows
through a cell, more so through the gateway.

**TTFT at c=32 is multi-modal, and that is why the p50 jumped.** Counts per cell, n=128,
from `benchmark/analysis/run-part3-baseline-20261221-002541/waves.txt`:

| cell | below 125 ms | 125–199 ms | 200 ms and over | middle two values (ms) |
|---|---|---|---|---|
| direct, rep 1 | 9 | 63 | 56 | 163, 164 |
| direct, rep 2 | 40 | 17 | 71 | 202, 202 |
| gateway, rep 1 | 10 | 63 | 55 | 196, 196 |
| gateway, rep 2 | 14 | 44 | 70 | 201, 201 |

In direct rep 1 the median falls at the top of the middle group; in direct rep 2 that group
shrank from 63 requests to 17 and the median falls in the slowest group. No mode moved by
38 ms: the populations of the modes changed. A cell is 4 waves, so its p50 depends on how
4 waves happened to split. The slowest mode is what the p90 reads, and it is stable.

At c=8 the direct cells are close to unimodal: 55 and 56 of 64 requests fall in the
75–99 ms bin, with one early request per wave near 69 ms. The gateway cells are bimodal,
with 2–3 early requests per wave near 72 ms and the rest near 100 ms.

What decides a request's mode — its position in the wave, or the 2,048-token step budget
against a wave's ~2,600 prompt tokens — is **not established** by this run.

### Inside vLLM

Source: `benchmark/analysis/run-part3-baseline-20261221-002541/summary.txt`

| | c=1 | c=8 | c=32 |
|---|---|---|---|
| `num_requests_running`, median | 1 | 8 | 32 |
| `num_requests_waiting`, peak | 0 | 0 | 0 |
| `kv_cache_usage_perc`, peak | 0.18% | 1.40% | 5.61% |
| vLLM queue time, mean (ms) | 0.02 | 0.02 | 0.03–0.04 |
| vLLM's own TTFT, mean (ms) | 30–31 | 74–81 | 158–171 |
| preemptions / aborted requests | 0 / 0 | 0 / 0 | 0 / 0 |
| prefix-cache hit rate | 0.0% | 0.0% | 0.0% |
| GPU utilization, median | 100% | 100% | 100% |
| GPU memory used, max (GiB) | 42.9 | 43.0 | 43.1–43.3 |

vLLM reports no queueing at any concurrency — nothing waiting at a 250 ms sample, and a
mean queue time of hundredths of a millisecond — while its TTFT rises five-fold. The rise
is in prefill, not in a queue. GPU utilization reads 100% from c=1 and so does not show
batching; memory used grew by about 0.4 GiB across the run.

**Token counts.** vLLM's `generation_tokens` delta equals the loader's usage total in all
12 cells, on both arms: 5,120, 16,384 and 32,768. The loader's chunk count is 2 short in
two direct cells (16,382 and 32,766), so one streamed delta is not always one token.

### Calibration against `vllm bench serve` (direct, c=8)

Source: `run-part3-baseline-20261221-002541/calibration/bench-serve.json`,
`benchmark/analysis/run-part3-baseline-20261221-002541/summary.txt`

| | this harness (mean of 2 cells) | `vllm bench serve` | difference |
|---|---|---|---|
| output tokens/s | 355.9 | 354.3 | +0.4% |
| TTFT, median (ms) | 88.5 | 110.0 | −19.5% |

Throughput agrees. TTFT does not, and the inputs were not matched: `--random-input-len 81`
produced 115 prompt tokens per request (7,389 over 64) once the tool applied the chat
template, against 81.5 here. The tool also reports `max_concurrent_requests: 16` for a run
at `--max-concurrency 8`, which is unexplained.

### Cost per million output tokens

Source: `benchmark/analysis/run-part3-baseline-20261221-002541/summary.txt`

| | c=1 | c=8 | c=32 |
|---|---|---|---|
| $ per 1M output tokens | $15.47–15.51 | $2.05 | $0.58 |

This is the reserved rate, $2.6238/h (L40S + 8 cores + 32 GiB, read 2026-12-19), divided
by measured output tokens per hour at that concurrency. It is the cost with the GPU fully
reserved and held at that load: prompt tokens, idle time and startup are not counted. The
c=1 figure is what an idle-ish dedicated GPU costs.

### Startup

Source: `run-part3-baseline-20261221-002541/facts.txt`

| | cold (first smoke) | this run |
|---|---|---|
| launch → `/health` (s) | 90.0 | **63.0** |
| graph compile (s) | 7.17 | **1.48** |
| Dynamo transform (s) | 8.08 | 7.41 |
| engine init (s) | 39.15 | 27.22 |
| `startup_compile_cache` | miss | **miss** |

The label reads `miss` as it is defined — vLLM's own compile cache was not loaded — while
the compile itself took 1.48 s because Inductor's and Triton's caches were on the Volume.
The cold figures are from `run-part3-smoke-20261219-222257/facts.txt`.

### Against the predictions

Predictions were committed at `8f9983f` before the run. Of the 15 sections:

- **Held:** e2e latency, per-request and aggregate throughput, the throughput overhead,
  no uvicorn bottleneck, `first_byte_ms` p50, running / waiting / KV usage / preemptions,
  0.0% prefix-cache hits, GPU utilization, every request reaching `max_tokens`, the
  calibration direction and size, cost per million tokens, launch-to-ready time, no
  contradiction with Parts 1 and 2. The "would surprise me" case did not occur.
- **Missed:**
  - vLLM queue time: predicted 1–15 ms at c=8 and 5–40 ms at c=32; measured 0.02–0.04 ms.
  - Gateway TTFT overhead at c=8: predicted +3 to +8 ms; measured +10 to +13 ms.
  - The gap between `first_byte_ms` and client TTFT at c=32: predicted 5–15 ms; measured
    25–29 ms.
  - GPU memory: predicted flat; it grew about 0.4 GiB.
  - `startup_compile_cache`: predicted hit; reads miss.
  - Direct TTFT p90 at c=1: predicted 40–60 ms; measured 33–36 ms.
- **Not resolved:** the gateway's TTFT overhead at c=32 at p50. The predicted +5 to +20 ms
  cannot be scored against a p50 that moved 38 ms between repeats on the direct arm alone.

### Parts 1 and 2

Nothing here contradicts either. Part 1's claim was that the gateway's semaphore is
admission control, not batching: with the limit at 64, above every concurrency tested, the
gateway never throttled, vLLM ran 8 and 32 sequences together, and aggregate throughput
rose 26.7× from c=1 to c=32 (n=20 and n=128 per cell).

Part 2's first-byte budget was 1.0 s. Here the gateway's `first_byte_ms` p50 at c=32 is
167–176 ms (2 cells, n=128 each), so that budget sits about 6× above it. In Part 2 the
same budget fired on healthy traffic because Ollama at `OLLAMA_NUM_PARALLEL=1` ran one
request at a time, which put a whole generation ahead of each waiting request
(`first_byte_ms` p50 2,285 ms, `run-first-byte-budget-20261125-164722/budget-analysis.txt`).
No budget was set in this run, so nothing about one firing was measured.

### Not measured

Source for the measured figures quoted below:
`benchmark/analysis/run-part3-baseline-20261221-002541/summary.txt`

| | |
|---|---|
| Gateway TTFT overhead at c=32, at p50 | **not resolved** — the p50 is unstable under wave arrivals; the p90 cost is 56–59 ms in both repeats |
| What puts a request in a fast or slow TTFT mode | untested — position in the wave and the step budget are both candidates |
| Whether c=32's TTFT spread comes from waves exceeding the 2,048-token step budget | untested; consistent with it, not shown |
| An open-loop or mixed-length load | untested — every request is the same length, so requests travel in waves |
| The gateway throttling (admission limit below concurrency) | untested here; the next experiment |
| Long prompts, KV saturation, prefix caching with shared prefixes | untested |
| Calibration with matched prompt length | untested — the tool's prompts were 115 tokens against 81.5 |
