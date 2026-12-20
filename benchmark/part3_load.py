#!/usr/bin/env python3
"""
Part 3 load generator: the same requests at either vLLM directly or the gateway.

  python3 benchmark/part3_load.py --base-url http://127.0.0.1:8000 --path-label direct \
      --model llama-3.1-8b-instruct -n 64 -c 8 --max-tokens 256 --label rep1-direct-c8 --out DIR

Built from fallback_load.py's shape. What is different, and why:

* `temperature: 0` is sent explicitly. bench.py sends none, so the gateway's default
  (0.7) would apply on one arm and vLLM's own default on the other -- a difference that
  is not the path.
* Every user message starts with a distinct 12-hex nonce, so no two prompts share a
  prefix beyond the chat template. Prefix caching stays at its default; the per-cell hit
  rate is read from vLLM's counters by the session, not hidden by the prompt set.
* Prompts ask for long, multi-paragraph answers so completions run to max_tokens. Whether
  they did is recorded per request (`hit_max_tokens`), not assumed.
* Per request: wall-clock start, TTFT, first-token time, end, e2e, prompt and completion
  tokens from `usage`, finish_reason, `X-Routed-Backend` and `X-Request-Id` (to join
  gateway cells with `first_byte_ms` in the gateway log).

report.txt is key=value lines so the run's validity expectations can grep it.
"""
import argparse
import asyncio
import json
import secrets
import statistics
import time
from dataclasses import asdict, dataclass
from pathlib import Path

import httpx

# Open-ended, so a 256-token budget is used up. Rotated per request.
PROMPTS = [
    "Explain how continuous batching works in an LLM inference server, including how new "
    "requests join a running batch, what happens when one finishes early, and why this "
    "improves GPU utilisation. Be thorough and use several paragraphs.",
    "Describe the full lifecycle of an HTTP request through an async Python web server, "
    "from socket accept to response flush, covering the event loop, backpressure and "
    "cancellation. Write at length with concrete detail.",
    "Compare paged and contiguous KV-cache memory management for transformer inference. "
    "Discuss fragmentation, preemption, prefix sharing and the trade-offs each makes. "
    "Several paragraphs, no bullet points.",
    "Walk through how a Prometheus histogram is stored, scraped and queried, including "
    "what a bucket is, how rate() applies to buckets, and how quantiles are estimated. "
    "Explain carefully and at length.",
    "Explain tail latency in a queueing system: why p99 diverges from p50 under load, how "
    "admission control changes the picture, and what a service owner should measure. "
    "Give a detailed, multi-paragraph answer.",
    "Describe how speculative decoding accelerates autoregressive generation, what the "
    "draft model does, how acceptance is verified, and when it fails to help. Be "
    "thorough.",
    "Explain how a bounded semaphore differs from a batching scheduler in front of a model "
    "server, what each can and cannot do about throughput and latency, and give a worked "
    "example. Write several paragraphs.",
    "Describe the trade-offs between cancelling a slow backend attempt and hedging it with "
    "a second request, considering load, cost and latency. Write a thorough explanation.",
]


@dataclass
class Sample:
    index: int
    nonce: str
    prompt_index: int
    started_wall: float          # time.time() at send
    started_at: float            # seconds since the cell began (monotonic)
    status: int | None = None
    ttft: float | None = None
    first_token_wall: float | None = None
    ended_wall: float | None = None
    e2e: float | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    chunk_tokens: int = 0
    finish_reason: str | None = None
    hit_max_tokens: bool | None = None
    routed_backend: str | None = None
    request_id: str | None = None
    error: str | None = None
    # "usage" when completion_tokens came from the backend's usage block, "chunks" when it
    # had to be the count of content deltas. The gateway's openai-kind path drops the
    # usage chunk (see NOTES), so gateway cells report chunk counts; direct cells report
    # the backend's count. Both are recorded so the two are never silently mixed.
    tokens_source: str | None = None

    @property
    def output_tokens(self) -> int | None:
        if self.completion_tokens is not None:
            return self.completion_tokens
        return self.chunk_tokens if self.status == 200 else None


def pct(values, q):
    if not values:
        return None
    s = sorted(values)
    k = max(0, min(len(s) - 1, round(q / 100 * (len(s) - 1))))
    return s[k]


def fmt_s(v):
    return "-" if v is None else f"{v:.3f}"


async def one(client: httpx.AsyncClient, base: str, model: str, max_tokens: int,
              index: int, t0: float) -> Sample:
    nonce = secrets.token_hex(6)
    pi = index % len(PROMPTS)
    s = Sample(index=index, nonce=nonce, prompt_index=pi, started_wall=time.time(),
               started_at=time.monotonic() - t0)
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": f"[{nonce}] {PROMPTS[pi]}"}],
        "max_tokens": max_tokens,
        "temperature": 0,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    start = time.monotonic()
    try:
        async with client.stream("POST", f"{base}/v1/chat/completions", json=payload) as resp:
            s.status = resp.status_code
            s.routed_backend = resp.headers.get("X-Routed-Backend")
            s.request_id = resp.headers.get("X-Request-Id")
            if resp.status_code != 200:
                body = (await resp.aread()).decode(errors="replace")[:200]
                s.error = f"HTTP {resp.status_code}: {body}"
                s.e2e = time.monotonic() - start
                s.ended_wall = time.time()
                return s
            async for line in resp.aiter_lines():
                if not line.startswith("data:"):
                    continue
                raw = line[len("data:"):].strip()
                if raw == "[DONE]":
                    break
                try:
                    data = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if data.get("error"):
                    s.error = f"in-band: {str(data['error'])[:160]}"
                    continue
                usage = data.get("usage")
                if usage:
                    s.prompt_tokens = usage.get("prompt_tokens")
                    s.completion_tokens = usage.get("completion_tokens")
                for choice in data.get("choices") or []:
                    token = (choice.get("delta") or {}).get("content") or ""
                    if token:
                        s.chunk_tokens += 1
                        if s.ttft is None:
                            s.ttft = time.monotonic() - start
                            s.first_token_wall = time.time()
                    if choice.get("finish_reason"):
                        s.finish_reason = choice["finish_reason"]
        s.e2e = time.monotonic() - start
        s.ended_wall = time.time()
        s.tokens_source = "usage" if s.completion_tokens is not None else "chunks"
        # finish_reason is not used here: the gateway reports "stop" regardless (NOTES).
        s.hit_max_tokens = (s.output_tokens or 0) >= max_tokens
    except Exception as exc:
        s.error = f"{type(exc).__name__}: {exc}"
        s.e2e = time.monotonic() - start
        s.ended_wall = time.time()
    return s


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base-url", required=True)
    ap.add_argument("--path-label", required=True, choices=["direct", "gateway"])
    ap.add_argument("--model", required=True)
    ap.add_argument("-n", "--requests", type=int, default=20)
    ap.add_argument("-c", "--concurrency", type=int, default=1)
    ap.add_argument("--max-tokens", type=int, default=256)
    ap.add_argument("--label", default="cell")
    ap.add_argument("--out", required=True)
    ap.add_argument("--warmup", action="store_true",
                    help="run, but mark the report as not a measurement")
    ap.add_argument("--timeout", type=float, default=180.0)
    args = ap.parse_args()

    sem = asyncio.Semaphore(args.concurrency)
    t0 = time.monotonic()
    wall_start = time.time()
    samples: list[Sample] = []

    async with httpx.AsyncClient(timeout=httpx.Timeout(args.timeout)) as client:
        async def bounded(i: int):
            async with sem:
                samples.append(await one(client, args.base_url, args.model,
                                         args.max_tokens, i, t0))
        await asyncio.gather(*(bounded(i) for i in range(args.requests)))

    wall = time.monotonic() - t0
    samples.sort(key=lambda s: s.index)
    ok = [s for s in samples if s.status == 200 and not s.error]
    failed = [s for s in samples if s not in ok]
    ttfts = [s.ttft for s in ok if s.ttft is not None]
    e2es = [s.e2e for s in ok if s.e2e is not None]
    comp = [s.output_tokens for s in ok if s.output_tokens is not None]
    per_req_tps = [s.output_tokens / (s.e2e - s.ttft)
                   for s in ok if s.output_tokens and s.e2e and s.ttft and s.e2e > s.ttft]
    sources = {s.tokens_source for s in ok if s.tokens_source}
    tokens_source = sources.pop() if len(sources) == 1 else ("mixed" if sources else "-")
    total_out = sum(comp)
    prompt_toks = [s.prompt_tokens for s in ok if s.prompt_tokens]
    routed = {}
    for s in samples:
        routed[s.routed_backend or "none"] = routed.get(s.routed_backend or "none", 0) + 1

    lines = [
        f"label={args.label}",
        f"path={args.path_label}",
        f"base_url={args.base_url}",
        f"model={args.model}",
        f"warmup={'true' if args.warmup else 'false'}",
        f"requests={args.requests}",
        f"concurrency={args.concurrency}",
        f"max_tokens={args.max_tokens}",
        f"temperature=0",
        f"wall_s={wall:.3f}",
        f"wall_clock_start={time.strftime('%Y-%m-%dT%H:%M:%S%z', time.localtime(wall_start))}",
        f"succeeded={len(ok)}",
        f"failed={len(failed)}",
        f"status_5xx={sum(1 for s in samples if s.status and s.status >= 500)}",
        f"ttft_p50_s={fmt_s(pct(ttfts, 50))}",
        f"ttft_p90_s={fmt_s(pct(ttfts, 90))}",
        f"ttft_max_s={fmt_s(max(ttfts) if ttfts else None)}",
        f"e2e_p50_s={fmt_s(pct(e2es, 50))}",
        f"e2e_p90_s={fmt_s(pct(e2es, 90))}",
        f"e2e_max_s={fmt_s(max(e2es) if e2es else None)}",
        f"output_tokens_total={total_out}",
        f"chunk_tokens_total={sum(s.chunk_tokens for s in ok)}",
        f"usage_tokens_total={sum(s.completion_tokens for s in ok if s.completion_tokens is not None)}",
        f"output_tps_aggregate={(total_out / wall) if wall > 0 else 0:.1f}",
        f"output_tps_per_request_p50={fmt_s(pct(per_req_tps, 50)) if per_req_tps else '-'}",
        f"hit_max_tokens={sum(1 for s in ok if s.hit_max_tokens)}",
        f"completion_tokens_mean={statistics.mean(comp):.1f}" if comp else "completion_tokens_mean=-",
        f"prompt_tokens_mean={statistics.mean(prompt_toks):.1f}" if prompt_toks else "prompt_tokens_mean=-",
        f"usage_present={sum(1 for s in ok if s.completion_tokens is not None)}",
        f"tokens_source={tokens_source}",
    ]
    for backend, n in sorted(routed.items()):
        lines.append(f"routed_backend_{backend}={n}")
    if failed:
        lines.append("")
        lines.append("failures:")
        for s in failed[:10]:
            lines.append(f"  #{s.index} status={s.status} {s.error}")
    report = "\n".join(lines)
    print(report)

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "report.txt").write_text(report + "\n")
    (out / "samples.json").write_text(json.dumps({
        "conditions": {
            "label": args.label, "path": args.path_label, "base_url": args.base_url,
            "model": args.model, "requests": args.requests, "concurrency": args.concurrency,
            "max_tokens": args.max_tokens, "temperature": 0, "warmup": args.warmup,
            "wall_s": wall, "wall_clock_start": wall_start,
        },
        "samples": [asdict(s) for s in samples],
    }, indent=1))
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
