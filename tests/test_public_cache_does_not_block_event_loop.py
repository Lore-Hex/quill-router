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
import selectors
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from starlette.background import BackgroundTasks

from tests.loop_clock import HANG_GUARD_SECONDS
from trusted_router.config import Settings
from trusted_router.routes import public as public_routes

# A shorter wait is a pause. One this long is a limit, and none runs out here:
# a build is held until the test lets it go.
LIMIT_SECONDS = 0.1


class _WatchedLock:
    """One of the cache's locks, which can be taken with a limit too."""

    def __init__(self, lock: Any, watch: Callable[[Callable[..., Any]], Callable[..., Any]]) -> None:
        self._lock = lock
        self.acquire = watch(lock.acquire)

    def __enter__(self) -> bool:
        return bool(self.acquire())

    def __exit__(self, *_: Any) -> None:
        self._lock.release()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._lock, name)


def _limits_run_out(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Each limit that runs out, or would, from now to the end of the test. A
    wait that ends by itself can hide that it held up every other request. On
    the loop's own thread a pause, or a wait with a limit, is refused. A wait
    there without one needs no help: the build that it waits for needs the loop."""
    loop: Any = asyncio.get_running_loop()
    found: list[str] = []
    others = set(threading.enumerate())

    def watch(owner: Any, name: str, limit: int) -> None:
        call: Callable[..., Any] = getattr(owner, name)

        def watched(*args: Any, **kwargs: Any) -> Any:
            seconds = kwargs.get("timeout", args[limit] if len(args) > limit else None) or 0
            if seconds > 0 and asyncio._get_running_loop() is loop and args[0] is not loop._selector:
                found.append(f"{name} of {seconds} s on the loop")
                raise AssertionError(f"the event loop's thread waits: {found[-1]}")
            answer = call(*args, **kwargs)
            # A join says nothing of how it ended, and a pause always runs out.
            ran_out = args[0].is_alive() if name == "join" else not answer
            if seconds >= LIMIT_SECONDS and ran_out and threading.current_thread() not in others:
                found.append(f"{name} of {seconds} s in a thread")
            return answer

        monkeypatch.setattr(owner, name, watched)

    watch(time, "sleep", 0)
    watch(threading.Thread, "join", 1)
    # A future, an event, a semaphore and a queue wait on a condition.
    watch(threading.Condition, "wait", 1)
    watch(selectors.DefaultSelector, "select", 1)

    def watch_lock(acquire: Callable[..., Any]) -> Callable[..., Any]:
        def watched(blocking: bool = True, timeout: float = -1) -> Any:
            if timeout > 0 and asyncio._get_running_loop() is loop:
                found.append(f"a lock for {timeout} s on the loop")
                raise AssertionError(f"the event loop's thread waits: {found[-1]}")
            taken = acquire(blocking, timeout)
            if timeout >= LIMIT_SECONDS and not taken:
                found.append(f"a lock for {timeout} s in a thread")
            return taken

        return watched

    locks = (type(threading.Lock()), type(threading.RLock()))
    for name, value in list(vars(public_routes).items()):
        if isinstance(value, locks):
            monkeypatch.setattr(public_routes, name, _WatchedLock(value, watch_lock))
    call_at = loop.call_at

    def timer(when: float, callback: Callable[..., Any], *args: Any, **options: Any) -> Any:
        seconds = round(when - loop.time(), 2)  # Set a moment ago.

        def ran_out(*args: Any) -> None:
            found.append(f"a timer of {seconds} s of the loop")
            callback(*args)

        return call_at(when, callback if seconds < LIMIT_SECONDS else ran_out, *args, **options)

    monkeypatch.setattr(loop, "call_at", timer)
    return found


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
    settings: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = asyncio.get_running_loop()
    ran_out = _limits_run_out(monkeypatch)

    def slow_build() -> bytes:
        # Stands in for the blocking ClickHouse round trip, which is over only
        # once the loop has gone round ten times. A blocked loop never does.
        for _ in range(10):
            turned = threading.Event()
            loop.call_soon_threadsafe(turned.set)
            assert turned.wait(HANG_GUARD_SECONDS), "event loop was starved during build"
        return b"payload"

    assert await _render(settings, "test:evloop", slow_build) == b"payload"
    assert ran_out == []


@pytest.mark.anyio
async def test_concurrent_slow_builds_overlap_instead_of_serializing(
    settings: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two cold renders must run concurrently, not one-after-the-other.

    Serialization is what turned one slow ClickHouse query into a
    whole-instance stall.
    """
    # The second build starts because nothing holds it, and not because it
    # stopped waiting for the first.
    ran_out = _limits_run_out(monkeypatch)
    both_running = threading.Barrier(2, timeout=HANG_GUARD_SECONDS)

    def slow_build() -> bytes:
        both_running.wait()
        return b"payload"

    bodies = await asyncio.gather(
        _render(settings, "test:a", slow_build), _render(settings, "test:b", slow_build),
    )

    assert bodies == [b"payload", b"payload"]
    assert ran_out == []
