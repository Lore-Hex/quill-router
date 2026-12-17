"""An event loop whose waits take no time.

A test that sleeps, or sets a limit, keeps its numbers. The loop's clock moves
only when nothing is left to run, and then straight to the next timer, so what
happens first does not depend on how fast the machine is.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from typing import Any

import anyio.to_thread
import pytest

HANG_GUARD_SECONDS = 120


def skip_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    """Skip the running loop's waits for the rest of the test. The clock stands
    still while a function handed to a thread is at work, also once nobody waits
    for it any more. Such a function must not wait for one of the loop's timers."""
    loop: Any = asyncio.get_running_loop()
    now = 0.0
    at_work: set[object] = set()
    time, select = loop.time, loop._selector.select
    run_in_executor, shutdown = loop.run_in_executor, loop.shutdown_default_executor
    run_sync = anyio.to_thread.run_sync

    def counted(func: Callable[..., Any]) -> tuple[Callable[..., Any], Callable[..., None]]:
        """The function, at work until it returns, and what to call when its
        caller no longer waits: one that never began is not at work."""
        job, begun = object(), [False]
        at_work.add(job)

        def work(*args: Any) -> Any:
            begun[0] = True
            at_work.add(job)
            try:
                return func(*args)
            finally:
                with contextlib.suppress(RuntimeError):  # The loop has closed.
                    loop.call_soon_threadsafe(at_work.discard, job)

        def left(*_: Any) -> None:
            if not begun[0]:
                at_work.discard(job)

        return work, left

    def in_executor(executor: Any, func: Callable[..., Any], *args: Any) -> asyncio.Future[Any]:
        work, left = counted(func)
        future = run_in_executor(executor, work, *args)
        future.add_done_callback(left)
        return future

    async def in_anyio(func: Callable[..., Any], *args: Any, **options: Any) -> Any:
        work, left = counted(func)
        try:
            return await run_sync(work, *args, **options)
        finally:
            left()

    async def shutdown_in_real_time(*args: Any) -> None:
        # The closing loop joins the executor's threads, with a limit.
        loop.time, loop._selector.select = time, select
        await shutdown(*args)

    def select_or_skip(timeout: float | None = None) -> Any:
        nonlocal now
        found = select(0)
        if found or timeout == 0:
            return found
        if timeout is not None and not at_work:
            now += timeout
            return found
        found = select(HANG_GUARD_SECONDS)
        assert found, "nothing is left to run but a thread that has not ended"
        return found

    monkeypatch.setattr(loop, "time", lambda: now)
    monkeypatch.setattr(loop, "run_in_executor", in_executor)
    monkeypatch.setattr(anyio.to_thread, "run_sync", in_anyio)
    monkeypatch.setattr(loop, "shutdown_default_executor", shutdown_in_real_time)
    monkeypatch.setattr(loop._selector, "select", select_or_skip)
