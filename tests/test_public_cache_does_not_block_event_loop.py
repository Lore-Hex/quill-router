"""A slow public-page render must not stall the worker's event loop.

`_cached_public_response`'s `build` reaches ClickHouse through a SYNCHRONOUS
httpx client with a 20-second timeout (`OperationalAnalytics._query`). It used
to be called inline from `async def` route handlers, so one cold /status render
against a slow ClickHouse blocked the entire event loop: with
containerConcurrency=8 every other in-flight request on that instance queued
behind it, including /internal/gateway/authorize and /settle on the paid
inference path.

Observed in production 2026-09-01 14:41-14:42Z: a burst of 503s, all from a
single instanceId, with authorize latencies of exactly 20.017s -- the
`timeout_seconds: float = 20.0` default -- and victims queued behind at 43-78s,
with NO traffic spike (51-146 req/min, flat).

The test asserts the property (the loop keeps turning during a slow build),
not the call shape, so it still fails if someone reintroduces the inline call
by a different route.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from starlette.background import BackgroundTasks

from tests.loop_clock import HANG_GUARD_SECONDS
from trusted_router.config import Settings
from trusted_router.routes import public as public_routes


@pytest.fixture
def ran_out_on_the_loop(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """No limit runs out while a build is held, so a wait with one cannot end
    by itself and hide that it held up every other request. A pause or a limited
    wait on an event loop's own thread is refused and noted. A wait there without
    a limit needs no help: the build that it waits for needs the loop."""
    found: list[str] = []

    def refused_on_the_loop(owner: Any, name: str, limit: int) -> None:
        call: Callable[..., Any] = getattr(owner, name)

        def checked(*args: Any, **kwargs: Any) -> Any:
            seconds = kwargs.get("timeout", args[limit] if len(args) > limit else None)
            if seconds and asyncio._get_running_loop() is not None:
                found.append(f"{name} of {seconds} s")
                raise AssertionError(f"the event loop's thread waits: {found[-1]}")
            return call(*args, **kwargs)

        monkeypatch.setattr(owner, name, checked)

    refused_on_the_loop(time, "sleep", 0)
    refused_on_the_loop(threading.Thread, "join", 1)
    # A future, an event, a semaphore and a queue wait on a condition.
    refused_on_the_loop(threading.Condition, "wait", 1)
    yield found


# The route answers a test uncached; a page anywhere else goes through the cache.
@pytest.fixture(params=["test", "local"])
def settings(request: pytest.FixtureRequest) -> Iterator[Settings]:
    yield Settings(environment=request.param)
    with public_routes._STATUS_RESPONSE_CACHE_LOCK:
        for key in ("test:evloop", "test:a", "test:b"):
            public_routes._STATUS_RESPONSE_CACHE.pop(key, None)


async def _render(settings: Settings, key: str, build: Callable[[], bytes]) -> bytes:
    response = await public_routes._cached_public_response(
        settings,
        key=key,
        media_type="text/plain",
        ttl_seconds=1,
        stale_seconds=1,
        background_tasks=BackgroundTasks(),
        build=build,
    )
    assert response.status_code == 200
    return bytes(response.body)


@pytest.mark.anyio
async def test_slow_build_does_not_block_the_event_loop(
    settings: Settings, ran_out_on_the_loop: list[str],
) -> None:
    loop = asyncio.get_running_loop()

    def slow_build() -> bytes:
        # Stands in for the blocking ClickHouse round trip, which is over only
        # once the loop has gone round ten times. A blocked loop never does.
        for _ in range(10):
            turned = threading.Event()
            loop.call_soon_threadsafe(turned.set)
            assert turned.wait(HANG_GUARD_SECONDS), "event loop was starved during build"
        return b"payload"

    assert await _render(settings, "test:evloop", slow_build) == b"payload"
    assert ran_out_on_the_loop == []


@pytest.mark.anyio
async def test_concurrent_slow_builds_overlap_instead_of_serializing(
    settings: Settings, ran_out_on_the_loop: list[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two cold renders must run concurrently, not one-after-the-other.

    Serialization is what turned one slow ClickHouse query into a
    whole-instance stall.
    """
    # Nor does a limit of the loop's own run out: the second build starts
    # because nothing holds it, and not because it stopped waiting for the first.
    loop = asyncio.get_running_loop()
    now = loop.time()
    monkeypatch.setattr(loop, "time", lambda: now)
    both_running = threading.Barrier(2, timeout=HANG_GUARD_SECONDS)

    def slow_build() -> bytes:
        both_running.wait()
        return b"payload"

    bodies = await asyncio.gather(
        _render(settings, "test:a", slow_build), _render(settings, "test:b", slow_build),
    )

    assert bodies == [b"payload", b"payload"]
    assert ran_out_on_the_loop == []
