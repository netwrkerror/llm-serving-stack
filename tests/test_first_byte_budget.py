"""The per-tier first-byte budget: abandon a backend that has not started answering.

What these pin down, and why each one needs a test rather than a reading of the code:

* The budget covers the first chunk only, and starts **after** the queue slot is
  granted. Measured from arrival instead, a busy gateway would abandon every queued
  request the moment it was admitted.
* It applies only when a *different* backend remains. On the last entry of a chain the
  deadline could only turn a late answer into no answer.
* `local_only` still wins. A timeout must not be a side door to a paid backend that the
  policy has already removed.
* An explicitly named model has no budget: the caller named the backend.
* The abandoned wait is recorded, because it is latency the client paid for nothing.

`Stalls` waits on an event that is never set, so these run in milliseconds and do not
depend on wall-clock timing for their *result* -- only the budget itself is a duration.
"""
import asyncio

import pytest
from prometheus_client import REGISTRY

from gateway import main
from gateway.config import TierConfig, settings
from gateway.router import Route, resolve_route
from gateway.schemas import ChatCompletionRequest, ChatMessage

BUDGET = 0.05  # seconds; long enough not to be flaky, short enough to be free


def req(prompt="hello there", **kw) -> ChatCompletionRequest:
    return ChatCompletionRequest(
        model=kw.pop("model", "auto"),
        messages=[ChatMessage(role="user", content=prompt)],
        **kw,
    )


def fallback_count(tier, from_kind, to_kind, reason) -> float:
    return REGISTRY.get_sample_value("llm_fallbacks_total", {
        "tier": tier, "from_kind": from_kind, "to_kind": to_kind, "reason": reason}) or 0.0


class Stalls:
    """Never produces a first chunk. Records whether it was closed."""

    def __init__(self):
        self.calls = 0
        self.closed = 0

    async def generate_stream(self, req):
        self.calls += 1
        try:
            await asyncio.Event().wait()
            yield "never", False, 1, {}      # pragma: no cover
        finally:
            self.closed += 1

    async def generate(self, req):
        self.calls += 1
        await asyncio.Event().wait()         # pragma: no cover


class SlowThenWorks:
    """Stalls for `delay` seconds, then answers normally."""

    def __init__(self, delay):
        self.delay = delay
        self.calls = 0

    async def generate_stream(self, req):
        self.calls += 1
        await asyncio.sleep(self.delay)
        yield "ok", False, 1, {}
        yield "", True, 1, {"timings": {}, "usage": {"completion_tokens": 1}}


class Works:
    def __init__(self, text="ok"):
        self.text = text
        self.calls = 0

    async def generate_stream(self, req):
        self.calls += 1
        yield self.text, False, 1, {}
        yield "", True, 1, {"timings": {}, "usage": {"completion_tokens": 1}}

    async def generate(self, req):
        self.calls += 1
        return self.text, 1, 1, {"timings": {}, "usage": {}}


def chain_route(tier="fast", entries=(("a", "m1"), ("b", "m2")), explicit=False) -> Route:
    cfgs = tuple(TierConfig(k, m) for k, m in entries)
    return Route(tier=tier, model=cfgs[0].model, kind=cfgs[0].kind, explicit=explicit,
                 chain=cfgs)


@pytest.fixture
def registry():
    saved = dict(main._backends)
    main._backends.clear()
    yield main._backends
    main._backends.clear()
    main._backends.update(saved)


@pytest.fixture
def budget_fast():
    saved = settings.tier_fast_first_byte_budget
    settings.tier_fast_first_byte_budget = BUDGET
    yield BUDGET
    settings.tier_fast_first_byte_budget = saved


# Every call here goes through this, because the failure mode of a broken budget is a
# *hang*, not an exception: the stalled backend waits forever. Verified by negative
# control -- with _budget_for_attempt stubbed to None, an unbounded asyncio.run() in
# these tests never returns, so a regression would stall the suite instead of reporting.
HANG_LIMIT = 5.0


def run(coro, limit: float = HANG_LIMIT):
    async def bounded():
        return await asyncio.wait_for(coro, limit)
    return asyncio.run(bounded())


async def drain(resp):
    return [chunk async for chunk in resp.body_iterator]


# --- the budget fires ----------------------------------------------------------------

def test_a_stalled_backend_is_abandoned_for_the_next_one(registry, budget_fast):
    primary, secondary = Stalls(), Works()
    registry.update({"a": primary, "b": secondary})
    before = fallback_count("fast", "a", "b", "first_byte_timeout")

    resp, used = run(
        main._stream_response(req(stream=True), "fast", 0.0, chain_route()))
    chunks = run(drain(resp))

    assert primary.calls == 1 and secondary.calls == 1
    assert used.kind == "b"
    assert any("ok" in c for c in chunks)
    assert fallback_count("fast", "a", "b", "first_byte_timeout") == before + 1


def test_the_abandoned_attempt_is_closed_not_left_running(registry, budget_fast):
    """The point of cancelling rather than hedging: the first attempt must stop.

    If the generator were left suspended the backend would keep generating for a client
    that is now being served elsewhere -- the same waste Stage 1b measured on disconnect,
    arriving by a different route.
    """
    primary, secondary = Stalls(), Works()
    registry.update({"a": primary, "b": secondary})

    resp, _used = run(main._stream_response(req(stream=True), "fast", 0.0, chain_route()))
    run(drain(resp))      # finishing the response is what returns the queue slot

    assert primary.closed == 1, "the abandoned backend's stream was never closed"


def test_a_backend_inside_its_budget_is_left_alone(registry, budget_fast):
    primary, secondary = SlowThenWorks(BUDGET / 5), Works("secondary")
    registry.update({"a": primary, "b": secondary})

    resp, used = run(
        main._stream_response(req(stream=True), "fast", 0.0, chain_route()))
    chunks = run(drain(resp))

    assert used.kind == "a"
    assert secondary.calls == 0, "fell back while the primary was still inside its budget"
    assert any("ok" in c for c in chunks)


def test_the_wait_the_client_paid_for_nothing_is_recorded(registry, budget_fast):
    class Recorder:
        def __init__(self):
            self.attrs = {}

        def set_attribute(self, k, v):
            self.attrs[k] = v

        def add_event(self, *a, **kw):
            pass

        def record_exception(self, *a, **kw):
            pass

        def end(self):
            pass

    registry.update({"a": Stalls(), "b": Works()})
    span = Recorder()
    agen, _first, _used = run(
        main._open_first_chunk(chain_route(), req(stream=True), span))
    run(agen.aclose())

    assert span.attrs["llm.abandoned.0.kind"] == "a"
    assert span.attrs["llm.abandoned.0.budget_ms"] == pytest.approx(BUDGET * 1000)
    waited = span.attrs["llm.abandoned.0.waited_ms"]
    assert waited >= BUDGET * 1000 * 0.9, f"recorded wait {waited}ms is below the budget"


# --- the budget deliberately does not fire -------------------------------------------

def test_the_last_backend_in_the_chain_runs_unbounded(registry, budget_fast):
    """A deadline on the final entry could only turn a late answer into no answer."""
    only = SlowThenWorks(BUDGET * 4)
    registry.update({"a": only})

    resp, used = run(main._stream_response(
        req(stream=True), "fast", 0.0, chain_route(entries=(("a", "m1"),))))
    chunks = run(drain(resp))

    assert used.kind == "a", "abandoned the only backend it had"
    assert any("ok" in c for c in chunks)


def test_a_chain_repeating_one_backend_does_not_time_out_into_itself(registry,
                                                                     budget_fast):
    """Re-dispatching a timeout to the backend that just missed its budget spends the
    budget twice on the same queue."""
    only = SlowThenWorks(BUDGET * 4)
    registry.update({"a": only})

    resp, used = run(main._stream_response(
        req(stream=True), "fast", 0.0,
        chain_route(entries=(("a", "m1"), ("a", "m1")))))
    run(drain(resp))

    assert used.kind == "a"
    assert only.calls == 1, "the same backend was dispatched to twice on a timeout"


def test_no_budget_means_no_deadline(registry):
    """Every tier ships at 0, so the default gateway waits as long as it used to."""
    assert settings.first_byte_budget("fast") is None
    slow = SlowThenWorks(0.02)
    registry.update({"a": slow, "b": Works("secondary")})

    resp, used = run(
        main._stream_response(req(stream=True), "fast", 0.0, chain_route()))
    run(drain(resp))

    assert used.kind == "a"


def test_an_explicitly_named_model_has_no_budget():
    """The caller named the backend, so serving them from another one is not ours to do."""
    settings.tier_fast_first_byte_budget = BUDGET
    try:
        assert settings.first_byte_budget(None) is None
    finally:
        settings.tier_fast_first_byte_budget = 0.0


def test_the_budget_is_per_tier():
    settings.tier_fast_first_byte_budget = 1.5
    settings.tier_powerful_first_byte_budget = 0.0
    try:
        assert settings.first_byte_budget("fast") == 1.5
        assert settings.first_byte_budget("powerful") is None
        assert settings.first_byte_budget("balanced") is None
    finally:
        settings.tier_fast_first_byte_budget = 0.0


# --- the budget does not outrank the policy ------------------------------------------

def test_local_only_is_not_escapable_by_timing_out(registry, budget_fast):
    """A timeout must not reach a paid backend the policy has already removed.

    The chain a local_only request runs on is built with the remote entries stripped, so
    there is nothing for the budget to fall back *to* -- and with one entry left, the
    budget does not apply at all.
    """
    settings.tier_fast = "ollama:local-m,bedrock:paid-m"
    route = resolve_route(req(stream=True), policy="local_only")

    assert [c.kind for c in route.chain] == ["ollama"], \
        "local_only left a paid backend in the chain"
    assert main._budget_for_attempt(BUDGET, list(route.chain), 0) is None


def test_budget_applies_to_a_fallback_attempt_that_still_has_somewhere_to_go():
    chain = [TierConfig("a", "m1"), TierConfig("b", "m2"), TierConfig("c", "m3")]
    assert main._budget_for_attempt(BUDGET, chain, 0) == BUDGET
    assert main._budget_for_attempt(BUDGET, chain, 1) == BUDGET, \
        "a fallback attempt with a further backend behind it should be bounded too"
    assert main._budget_for_attempt(BUDGET, chain, 2) is None
