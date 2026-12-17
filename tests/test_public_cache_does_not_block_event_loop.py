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

import _socket
import asyncio
import os
import queue
import select
import selectors
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import suppress
from typing import Any

import pytest
from starlette.background import BackgroundTasks

from trusted_router.config import Settings
from trusted_router.routes import public as public_routes

HANG_GUARD_SECONDS = 120


_LOCKS = (type(threading.Lock()), type(threading.RLock()))
_OF_THE_LOOP = tuple(
    os.path.dirname(module.__file__) if module is asyncio else module.__file__
    for module in (threading, selectors, asyncio)
)


def _waits(call: Any) -> str | None:
    """The name of a call of the interpreter's own that can wait."""
    owner = getattr(call, "__self__", None)
    if isinstance(owner, _LOCKS) and call.__name__ == "acquire":
        return "lock.acquire"
    if isinstance(owner, queue.SimpleQueue) and call.__name__ == "get":
        return "SimpleQueue.get"
    if isinstance(owner, _socket.socket) and call.__name__ in {"accept", "connect", "recv", "recv_into"}:
        return f"socket.{call.__name__}"
    return {time.sleep: "time.sleep", select.select: "select.select"}.get(call)


@pytest.fixture
def waits_on_the_loop() -> Iterator[list[str]]:
    """Who waited on the event loop's own thread, where every other request
    waits with them, even if the wait had a limit. Every call on this thread is
    seen. A future, an event, a semaphore and a Queue wait on a Condition. A
    call that only asks, with a limit of nothing, is not a wait, and neither is
    a new thread's word that it runs, or what the loop itself does."""
    found: list[str] = []

    def see(frame: Any, event: str, arg: Any) -> None:
        if asyncio._get_running_loop() is None:
            return
        kind = None
        if event == "call":
            kind = {
                threading.Condition.wait.__code__: "Condition.wait",
                threading.Thread.join.__code__: "Thread.join",
            }.get(frame.f_code)
            if kind is None or frame.f_locals["timeout"] == 0:
                return
            frame = frame.f_back
            while frame.f_code.co_filename == threading.__file__:
                if frame.f_code is threading.Thread.start.__code__:
                    return
                frame = frame.f_back
        elif event == "c_call":
            kind = _waits(arg)
        if kind is not None and not frame.f_code.co_filename.startswith(_OF_THE_LOOP):
            found.append(f"{kind} in {frame.f_code.co_name}")

    sys.setprofile(see)
    try:
        yield found
    finally:
        sys.setprofile(None)


def test_a_wait_on_the_loop_is_seen(waits_on_the_loop: list[str]) -> None:
    """The fixture itself: each kind of wait is found on the loop's thread,
    and none on another, nor a call that only asks. Each limit here is reached
    whatever the time it takes."""
    from concurrent.futures import Future, ThreadPoolExecutor

    def waits() -> None:
        with suppress(TimeoutError):
            Future[None]().result(timeout=0.001)
        threading.Event().wait(timeout=0.001)
        threading.Semaphore(0).acquire(timeout=0.001)
        with suppress(queue.Empty):
            queue.Queue[None]().get(timeout=0.001)
        with suppress(queue.Empty):
            queue.SimpleQueue[None]().get(timeout=0.001)
        lock = threading.Lock()
        with lock:
            lock.acquire(timeout=0.001)
        thread = threading.Thread(target=lambda: None)
        thread.start()
        thread.join()
        time.sleep(0)
        select.select([], [], [], 0)

    async def asks() -> None:
        threading.Semaphore(0).acquire(timeout=0)
        threading.Semaphore(0).acquire(blocking=False)
        assert await asyncio.to_thread(lambda: "done") == "done"

    async def scenario() -> None:
        waits()

    with ThreadPoolExecutor(1) as pool:
        pool.submit(waits).result()
    asyncio.run(asks())
    assert waits_on_the_loop == []
    asyncio.run(scenario())
    assert waits_on_the_loop == [
        "Condition.wait in result",
        "Condition.wait in waits",
        "Condition.wait in waits",
        "Condition.wait in get",
        "SimpleQueue.get in waits",
        "lock.acquire in waits",
        "Thread.join in waits",
        "time.sleep in waits",
        "select.select in waits",
    ]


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
