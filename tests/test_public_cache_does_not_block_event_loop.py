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
from contextlib import suppress

import pytest
from starlette.background import BackgroundTasks

from trusted_router.config import Settings
from trusted_router.routes import public as public_routes

HANG_GUARD_SECONDS = 120


@pytest.mark.anyio
async def test_slow_build_does_not_block_the_event_loop() -> None:
    settings = Settings(environment="test")
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()

    def slow_build() -> bytes:
        # Stands in for the blocking query. It only returns after a coroutine on
        # the event loop sets `release`, so blocking the loop stalls it until
        # the hang guard fires.
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(timeout=HANG_GUARD_SECONDS), (
            "event loop did not run while build was blocked"
        )
        return b"payload"

    async def releaser() -> None:
        await asyncio.wait_for(entered.wait(), timeout=HANG_GUARD_SECONDS)
        release.set()

    task = asyncio.create_task(releaser())
    try:
        response = await asyncio.wait_for(
            public_routes._cached_public_response(
                settings,
                key="test:evloop",
                media_type="text/plain",
                ttl_seconds=1,
                stale_seconds=1,
                background_tasks=BackgroundTasks(),
                build=slow_build,
            ),
            timeout=HANG_GUARD_SECONDS,
        )
        await task
    finally:
        release.set()
        if not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    assert response.status_code == 200
    assert response.body == b"payload"


@pytest.mark.anyio
async def test_concurrent_slow_builds_overlap_instead_of_serializing() -> None:
    """Two cold renders must run concurrently, not one-after-the-other.

    Serialization is what turned one slow ClickHouse query into a
    whole-instance stall.
    """
    settings = Settings(environment="test")
    both_running = threading.Barrier(2, timeout=HANG_GUARD_SECONDS)

    def slow_build() -> bytes:
        both_running.wait()
        return b"payload"

    async def one(key: str) -> bytes:
        response = await public_routes._cached_public_response(
            settings,
            key=key,
            media_type="text/plain",
            ttl_seconds=1,
            stale_seconds=1,
            background_tasks=BackgroundTasks(),
            build=slow_build,
        )
        assert response.status_code == 200
        return bytes(response.body)

    try:
        bodies = await asyncio.wait_for(
            asyncio.gather(one("test:a"), one("test:b")),
            timeout=HANG_GUARD_SECONDS,
        )
    finally:
        both_running.abort()

    assert bodies == [b"payload", b"payload"]
