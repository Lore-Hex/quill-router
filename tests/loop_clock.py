"""An event loop whose waits take no time.

A test that sleeps, or sets a limit, keeps its numbers. The loop's clock moves
only when nothing is left to run, and then straight to the next timer, so what
happens first does not depend on how fast the machine is.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import Callable
from typing import Any

import anyio.to_thread
import pytest

HANG_GUARD_SECONDS = 120


def skip_waits(monkeypatch: pytest.MonkeyPatch) -> float:
    """Skip the running loop's waits for the rest of the test, and return the
    instant its clock starts at. The clock stands
    still while a function handed to a thread is at work, also once nobody waits
    for it any more, and until its caller has gone on with the answer. Such a
    function must not wait for one of the loop's timers."""
    loop: Any = asyncio.get_running_loop()
    started = now = 1234.5546875  # A length of time taken for an instant is long past.
    at_work: set[object] = set()
    time, select = loop.time, loop._selector.select
    run_in_executor, shutdown = loop.run_in_executor, loop.shutdown_default_executor
    run_sync = anyio.to_thread.run_sync

    def counted(func: Callable[..., Any]) -> tuple[Callable[..., Any], Callable[..., None]]:
        """The function, and what to call when its caller has the answer or no
        longer waits. It is at work until that and its return, whichever is
        later. One that has not begun when its caller leaves never does, as if
        it had still been in its queue, also when a thread has taken it."""
        job = object()
        begun = returned = gone = False
        turn = threading.Lock()
        at_work.add(job)

        def look() -> None:
            if gone and (returned or not begun):
                at_work.discard(job)

        def work(*args: Any) -> Any:
            nonlocal begun, returned
            with turn:
                if gone:
                    return None
                begun = True
            try:
                return func(*args)
            finally:
                returned = True
                with contextlib.suppress(RuntimeError):  # The loop has closed.
                    loop.call_soon_threadsafe(look)

        def left(*_: Any) -> None:
            nonlocal gone
            with turn:
                gone = True
            look()

        return work, left

    def in_executor(executor: Any, func: Callable[..., Any], *args: Any) -> asyncio.Future[Any]:
        work, left = counted(func)
        try:
            future = run_in_executor(executor, work, *args)
        except BaseException:
            left()
            raise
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
    return started
