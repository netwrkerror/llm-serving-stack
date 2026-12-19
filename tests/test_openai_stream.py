"""The openai-kind stream parser against the protocol's actual chunk order.

With `stream_options.include_usage`, an OpenAI-compatible server (vLLM 0.35.0 measured)
sends: content chunks -> a chunk with `finish_reason` -> a chunk with empty `choices` and
`usage` -> `[DONE]`. The first version of the parser stopped at the finish_reason chunk,
so usage never arrived: the client got no usage chunk, `llm_tokens_generated_total` was
fed the delta count under the backend-count label, and the final chunk said "stop" even
when the backend said "length". Part 3's smoke run is where that showed up.

Each test here feeds that exact sequence through a fake SSE server. The metrics test uses
a usage count deliberately different from the delta count, so the old fallback would be
caught, not merely tolerated.
"""
import asyncio
import http.server
import json
import threading

import pytest
from prometheus_client import REGISTRY

from gateway import backend as backend_mod
from gateway import main
from gateway.config import TierConfig, settings
from gateway.router import Route
from gateway.schemas import ChatCompletionRequest, ChatMessage

CONTENT = ["Hel", "lo", "!"]
USAGE = {"prompt_tokens": 41, "completion_tokens": 300}   # != 3 deltas, on purpose


class _SSE(http.server.BaseHTTPRequestHandler):
    finish_reason = "length"
    send_usage = True
    received: list = []

    def log_message(self, *a):  # noqa: D401
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        type(self).received.append(json.loads(self.rfile.read(n)))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        w = lambda obj: self.wfile.write(f"data: {json.dumps(obj)}\n\n".encode())
        for tok in CONTENT:
            w({"choices": [{"index": 0, "delta": {"content": tok}, "finish_reason": None}]})
        w({"choices": [{"index": 0, "delta": {}, "finish_reason": type(self).finish_reason}]})
        if type(self).send_usage:
            w({"choices": [], "usage": USAGE})          # the chunk the old loop never read
        self.wfile.write(b"data: [DONE]\n\n")


@pytest.fixture
def sse_server():
    _SSE.received = []
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _SSE)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}/v1"
    srv.shutdown()


@pytest.fixture
def openai_backend(sse_server):
    saved = settings.openai_url, settings.backend_url
    settings.openai_url = sse_server
    settings.backend_url = sse_server
    b = backend_mod.OpenAICompatBackend()
    yield b
    asyncio.run(b.close())
    settings.openai_url, settings.backend_url = saved


def req():
    return ChatCompletionRequest(model="m", stream=True,
                                 messages=[ChatMessage(role="user", content="hi")])


async def collect(agen):
    return [item async for item in agen]


def test_parser_reads_past_finish_reason_and_captures_usage(openai_backend):
    items = asyncio.run(collect(openai_backend.generate_stream(req())))
    tokens = [t for t, done, *_ in items if not done]
    assert tokens == CONTENT
    _, done, count, meta = items[-1]
    assert done and count == 3
    assert meta["usage"] == USAGE, "usage chunk after finish_reason must be read"
    assert meta["finish_reason"] == "length"


def test_parser_still_terminates_when_no_usage_chunk_follows(openai_backend):
    _SSE.send_usage = False
    try:
        items = asyncio.run(collect(openai_backend.generate_stream(req())))
    finally:
        _SSE.send_usage = True
    _, done, count, meta = items[-1]
    assert done and count == 3 and meta["usage"] == {} and meta["finish_reason"] == "length"


# --- through the gateway, as a client sees it ------------------------------------------

@pytest.fixture
def registry(openai_backend):
    saved = dict(main._backends)
    main._backends.clear()
    main._backends["openai"] = openai_backend
    yield
    main._backends.clear()
    main._backends.update(saved)


def route():
    cfg = TierConfig("openai", "m")
    return Route(tier="fast", model="m", kind="openai", explicit=False, chain=(cfg,))


async def drain(resp):
    return [c async for c in resp.body_iterator]


def stream_through_gateway():
    """Open and drain in ONE event loop: the backend holds a live httpx stream, and closing
    it from a second asyncio.run() is a different-loop error, not a gateway behaviour."""
    async def go():
        resp, used = await main._stream_response(req(), "fast", 0.0, route())
        return await drain(resp), used
    return asyncio.run(go())


def _chunks(sse_lines):
    out = []
    for line in sse_lines:
        for part in line.split("\n\n"):
            part = part.strip()
            if part.startswith("data:") and part != "data: [DONE]":
                out.append(json.loads(part[5:].strip()))
    return out


def test_client_receives_usage_chunk_and_real_finish_reason(registry):
    lines, used = stream_through_gateway()
    chunks = _chunks(lines)
    finals = [c for c in chunks if c.get("choices") and c["choices"][0].get("finish_reason")]
    assert finals and finals[-1]["choices"][0]["finish_reason"] == "length", \
        "the backend said length; the gateway must not say stop"
    usage_chunks = [c for c in chunks if c.get("usage")]
    assert usage_chunks and usage_chunks[-1]["usage"] == USAGE
    assert usage_chunks[-1]["choices"] == []


def test_token_metrics_use_the_usage_count_not_the_delta_count(registry):
    before = REGISTRY.get_sample_value("llm_tokens_generated_total", {"model": "m"}) or 0.0
    stream_through_gateway()
    after = REGISTRY.get_sample_value("llm_tokens_generated_total", {"model": "m"}) or 0.0
    assert after - before == USAGE["completion_tokens"] == 300, \
        f"metric moved by {after - before}; the delta count would have been 3"


def test_finish_reason_default_and_converse_mapping():
    assert main._finish_reason({}) == "stop"
    assert main._finish_reason({"finish_reason": None}) == "stop"
    assert main._finish_reason({"finish_reason": "length"}) == "length"
    assert main._finish_reason({"finish_reason": "max_tokens"}) == "length"
    assert main._finish_reason({"finish_reason": "end_turn"}) == "stop"


# --- Ollama: same class of bug, same fix -----------------------------------------------

class _NDJSON(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(n)
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.end_headers()
        for tok in CONTENT:
            self.wfile.write((json.dumps({"message": {"content": tok}, "done": False}) + "\n").encode())
        self.wfile.write((json.dumps({"message": {"content": ""}, "done": True,
                                      "done_reason": "length", "eval_count": 3,
                                      "prompt_eval_count": 9}) + "\n").encode())


def test_ollama_done_reason_is_passed_through():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _NDJSON)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    saved = settings.ollama_url, settings.backend_url
    settings.ollama_url = settings.backend_url = f"http://127.0.0.1:{srv.server_port}"
    try:
        b = backend_mod.OllamaBackend()
        items = asyncio.run(collect(b.generate_stream(req())))
        asyncio.run(b.close())
    finally:
        settings.ollama_url, settings.backend_url = saved
        srv.shutdown()
    _, done, count, meta = items[-1]
    assert done and count == 3
    assert meta["finish_reason"] == "length"
    assert meta["usage"].get("completion_tokens") == 3
