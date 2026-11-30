import asyncio
import warnings

import pytest

from gateway import main
from gateway.config import settings

_GUARDED = (
    "auth_enabled",
    "api_keys",
    "rate_limit_enabled",
    "max_requests_per_minute",
    "max_tokens_per_minute",
    "default_model",
    "model_fast",
    "model_balanced",
    "model_powerful",
    "backend",
    "tier_fast",
    "tier_balanced",
    "tier_powerful",
    "aws_region",
    "ollama_url",
    "openai_url",
)


@pytest.fixture(autouse=True)
def fresh_queue():
    """Give every test its own queue semaphore.

    `main._queue` is a module-level semaphore, and a test that builds a streaming
    response without draining it never runs the cleanup that gives the slot back. Four
    such tests exhaust the default four slots, and from then on every test that opens a
    stream blocks on `_acquire_slot` -- the suite hangs instead of failing, with the
    blame landing on whichever test happens to run fifth.

    Resetting after each test makes the tests independent, which is what this is for.
    The warning is so a leak is still *visible*: a test leaking a slot usually means the
    response it built was never finished, which is worth knowing even when it no longer
    breaks the run.
    """
    yield
    leaked = settings.max_concurrent_requests - main._queue._value
    main._queue = asyncio.Semaphore(settings.max_concurrent_requests)
    if leaked > 0:
        warnings.warn(
            f"test left {leaked} queue slot(s) held — a streaming response was built "
            f"but never drained or closed, so _StreamCleanup never ran",
            UserWarning, stacklevel=2)


@pytest.fixture(autouse=True)
def restore_settings():
    """Settings is a module-level singleton, so tests that flip it must put it back."""
    saved = {name: getattr(settings, name) for name in _GUARDED}
    yield
    for name, value in saved.items():
        setattr(settings, name, value)
