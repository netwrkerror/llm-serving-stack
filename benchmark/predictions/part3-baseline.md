# Predictions — Part 3 baseline

Written before the run, committed, and never edited afterwards. The run records this
file's commit hash in its conditions and will not start without one.

**The question.** What does the gateway cost in front of a batching engine, at 1, 8 and
32 concurrent requests?

**What is fixed.** vLLM 0.35.0, `meta-llama/Llama-3.1-8B-Instruct` at
`0e9e39f249a16976918f6564b8830bc894c89659`, bfloat16, one L40S, `--max-num-seqs 256`,
`--max-num-batched-tokens 2048`, prefix caching on, chunked prefill on, async scheduling
on, the Transformers modeling backend. Gateway admission limit 64, so it never throttles;
first-byte budget off. Streaming, `max_tokens=256`, `temperature=0`, a distinct nonce per
prompt, ~83 prompt tokens. Cells: direct and gateway × c = 1, 8, 32 × 2 repeats, in the
order direct, gateway, gateway, direct. 20 / 64 / 128 requests per cell.

**What is already known**, from two smoke runs at c=1, n=5 (not publishable): client TTFT
about 35 ms direct and 38 ms through the gateway; about 47 output tokens/s for a single
request; KV capacity about 215,000–219,000 tokens; cold start 75–90 s from launch to ready.

Fill in every blank. A range is fine. "I don't know" is an answer, and a more useful one
than a guess dressed as a number. One line of reasoning per section is enough.

---

## 1. Client TTFT

| | c=1 | c=8 | c=32 |
|---|---|---|---|
| direct, p50 (ms) | 33–38 | 60–100 | 120–250 |
| direct, p90 (ms) | 40–60 | 90–130 | 220–350 |
| gateway, p50 (ms) | 36–42 | 65–105 | 125–265 |
| gateway, p90 (ms) | 45–65 | 95–140 | 230–370 |

Reasoning: TTFT here is prefill time, and prefill grows with the number of prompt tokens
that arrive at once. The loader is closed-loop and every request runs to 256 tokens, so
requests travel in waves. c=8 is about 670 prompt tokens per wave and fits in one step. c=32
is about 2,690, which is more than the 2,048-token step budget, so part of each wave waits a
step.

## 2. End-to-end latency, p50

| | c=1 | c=8 | c=32 |
|---|---|---|---|
| direct (s) | 5.42–5.46 | 5.6–6.0 | 6.2–7.3 |
| gateway (s) | 5.42–5.47 | 5.6–6.0 | 6.2–7.3 |

Reasoning: e2e ≈ TTFT + 255 × TPOT. I expect about 22–23.5 ms at c=8 and 23.5–28 ms at c=32. The gateway only
adds TTFT milliseconds, which are lost in a 5–7 s total.

## 3. Output tokens per second

| | c=1 | c=8 | c=32 |
|---|---|---|---|
| per request, p50, direct | 47–48 | 43–46 | 35–43 |
| aggregate, direct | 46–47.5 | 330–365 | 1,050–1,300 |
| aggregate, gateway | 46–47.5 | 325–365 | 1,030–1,300 |

Does aggregate throughput scale linearly from c=1 to c=8? From 8 to 32? Where does it bend,
and why?

From 1 to 8, nearly linear: about 7.4× of 8×. From 8 to 32, about 3.3–3.5× of 4×, so a mild
bend. The bend at 32 could be from per-sequence KV reads, the
wave-start prefill bursts, and TTFT growing.

Reasoning: every decode step reads all ~16 GB of weights once, whatever the batch size. Each extra sequence only adds its KV reads (128 KiB/token × ~210 tokens) and a little compute, so the batch rides almost free on the weight read.

## 4. Gateway overhead (gateway − direct)

| | c=1 | c=8 | c=32 |
|---|---|---|---|
| TTFT p50 (ms) | +2 to +5 | +3 to +8 | +5 to +20 |
| aggregate tokens/s (%) | 0 to −0.5 | 0 to −1.5 | 0 to −2.5 |

Is any of it above the ~2% noise floor? Does it grow with concurrency?

Yes for TTFT: +3 ms on 35 ms is about 9%, well above 2%.

Reasoning: the gateway's per-request fixed cost (an extra localhost hop, pydantic, auth,
router, spans, etc) lands on TTFT. Its per-token cost is CPU in another process and does not slow the GPU...

## 5. Is the gateway's single uvicorn process a bottleneck at c=32?

Yes / no / don't know: No.

What in the per-process CPU record would show it (gateway CPU %, at which concurrency):
don't know

## 6. The gateway's own `first_byte_ms`

| | c=1 | c=8 | c=32 |
|---|---|---|---|
| p50 (ms) | 33–37 | 60–100 | 120–250 |

How will it compare with client TTFT on the gateway arm, and what is the gap made of?

It should be 3–5 ms below client TTFT at c=1, with the gap
widening to ~5–15 ms at c=32. The gap is the client→gateway hop, uvicorn parsing,
validation, auth, limiter and router..

Reasoning: first_byte_ms will track direct client TTFT not undercut it.

## 7. Inside vLLM

| | c=1 | c=8 | c=32 |
|---|---|---|---|
| `num_requests_running`, typical | 1 | 8 | 32 (dips at wave edges) |
| `num_requests_waiting`, peak | 0 | 0–2 | 0–10 |
| `kv_cache_usage_perc`, peak | ~0.002 (0.2%) | ~0.014 (1.4%) | ~0.056 (5.6%) |
| preemptions | 0 | 0 | 0 |
| vLLM queue time, p50 (ms) | <1 | 1–15 | 5–40 |

Reasoning: A sequence of
84(~83) + 256 = 340 tokens holds 6 of the 3,424 blocks (64 tokens, 8 MiB each), so 32 sequences
hold 192 blocks. That is nowhere near full, so there are no preemptions. Requests wait only
between steps of a prefill burst, and the 250 ms gauge may miss that entirely.

## 8. Prefix cache

Hit rate (hits ÷ queries, in tokens) per cell, given a distinct nonce at the start of every
user message: 

0.0% in every cell, on both arms, and in calibration.

What is being hit, if anything:

maybe nothing.

## 9. GPU

| | c=1 | c=8 | c=32 |
|---|---|---|---|
| utilization, typical (%) | ~100 | ~100 | ~100 |
| memory used (GiB) | ~42.9 (43,975 MiB) | ~42.9 | ~42.9 |

Will memory used differ between concurrencies? (See NOTES on lazy KV page commitment.)

No. The smoke's vLLM log has "Extended KV cache to 3424 blocks (26.75 GiB)" at engine init,
so the whole range was committed before the first request. There is nothing left to commit lazily at this capacity.. 

Reasoning: nvidia-smi utilization is the share of time any kernel is running, so it
saturates at c=1 and cannot see batching. Throughput and
kv_cache_usage_perc are the measures that move.

## 10. Output length

How many requests reach `max_tokens=256`, per cell: 

all of them. The prompts ask for several paragraphs and greedy decoding will not stop inside ~190 words. One early stop would surprise me but would not break anything.

Will the three token counts agree — vLLM's `generation_tokens` delta, the loader's usage
total, the loader's chunk count — on both arms? 

Maybe.

## 11. Calibration against `vllm bench serve` (direct, c=8)

Difference between our harness and vLLM's tool, in TTFT and in throughput (%): TTFT
+10–35% higher in `vllm bench serve`; throughput within ±3%.

Which direction, and why: 
bench serve's TTFT should be higher because its prompts are
longer. --random-input-len 84 is our *post-template* mean, and bench serve applies the
chat template on top.

## 12. Cost per million output tokens

At $1.99/h for the L40S plus 8 cores and 32 GiB, with the GPU fully reserved:

| | c=1 | c=8 | c=32 |
|---|---|---|---|
| $ per 1M output tokens | ~$15.5 | $2.0–2.2 | $0.56–0.70 |

$2.624/h = $0.000553 + 8 × $0.0000131 + 32 × $0.00000222 per second; $/1M =
728.8 ÷ aggregate tok/s. Prompt tokens and idle time are not counted.

## 13. Startup

This is the first run with the compile cache committed to its Volume.

`startup_compile_cache` will read (hit / miss / mixed): 

hit mostly based on smoke runs. There is only one compile range, (1, 2048), so "mixed" is unlikely.

Launch → ready (s), against 75–90 s cold: 60–72 s. Only the compile part (~14 s, of which
Inductor is ~4 s and Dynamo ~8 s) can shrink.

## 14. Part 1 and Part 2

Part 1: the gateway's semaphore is admission control, not batching. Here the limit (64) is above every concurrency, so vLLM does all the batching.

Will anything in this run contradict Part 1 or Part 2? If so, what: 

no contradiction expected. On vLLM the
queue lives inside the engine, so first_byte_ms includes vLLM's waiting and prefill
contention and grows with c. A budget tuned at c=1 (~40 ms) would fire at c=8 and c=32.

## 15. What would surprise me

The result I would least expect, and what it would mean: c=32 TPOT above ~35 ms (direct
aggregate under ~900 tok/s). That could mean decode is not weight-bandwidth-bound at
batch 32 on this stack.
