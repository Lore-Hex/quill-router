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
import sys
import threading
import time
from contextlib import suppress
from typing import Any

import pytest
from starlette.background import BackgroundTasks

from trusted_router.config import Settings
from trusted_router.routes import public as public_routes

HANG_GUARD_SECONDS = 120


@pytest.fixture
def waits_on_the_loop(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Who waited on the event loop's own thread, where every other request
    waits with them, even if the wait had a limit. A future's result, an
    event, a queue and a semaphore all wait on a Condition."""
    found: list[str] = []

    def on_the_loop() -> bool:
        return asyncio._get_running_loop() is not None

    condition_wait, join, sleep = threading.Condition.wait, threading.Thread.join, time.sleep

    def watched_wait(self: threading.Condition, timeout: float | None = None) -> bool:
        caller: Any = sys._getframe(1)
        if caller.f_code is threading.Event.wait.__code__:
            caller = caller.f_back
        # A new thread says that it runs before start() returns.
        if on_the_loop() and caller.f_code is not threading.Thread.start.__code__:
            found.append(caller.f_code.co_name)
        return condition_wait(self, timeout)

    def watched_join(self: threading.Thread, timeout: float | None = None) -> None:
        if on_the_loop():
            found.append("Thread.join")
        join(self, timeout)

    def watched_sleep(seconds: float) -> None:
        if on_the_loop():
            found.append("time.sleep")
        sleep(seconds)

    monkeypatch.setattr(threading.Condition, "wait", watched_wait)
    monkeypatch.setattr(threading.Thread, "join", watched_join)
    monkeypatch.setattr(time, "sleep", watched_sleep)
    return found


def test_a_wait_on_the_loop_is_seen(waits_on_the_loop: list[str]) -> None:
    """The fixture itself: each kind of wait is found on the loop's thread,
    and none on another."""
    from concurrent.futures import Future, ThreadPoolExecutor

    def all_kinds() -> None:
        with suppress(TimeoutError):
            Future[None]().result(timeout=0)
        threading.Event().wait(timeout=0)
        thread = threading.Thread(target=lambda: None)
        thread.start()
        thread.join()
        time.sleep(0)

    async def scenario() -> None:
        all_kinds()

    with ThreadPoolExecutor(1) as pool:
        pool.submit(all_kinds).result()
    assert waits_on_the_loop == []
    asyncio.run(scenario())
    assert waits_on_the_loop == ["result", "all_kinds", "Thread.join", "time.sleep"]


@pytest.mark.anyio
async def test_slow_build_does_not_block_the_event_loop(waits_on_the_loop: list[str]) -> None:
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
    assert waits_on_the_loop == []


@pytest.mark.anyio
async def test_concurrent_slow_builds_overlap_instead_of_serializing(
    waits_on_the_loop: list[str],
) -> None:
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
    assert waits_on_the_loop == []
