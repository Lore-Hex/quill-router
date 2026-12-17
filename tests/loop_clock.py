"""An event loop whose waits take no time.

A test that sleeps, or sets a limit, keeps its numbers. The loop's clock moves
only when nothing is left to run, and then straight to the next timer, so what
happens first does not depend on how fast the machine is.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

HANG_GUARD_SECONDS = 120


def skip_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    """Skip the running loop's waits for the rest of the test. The clock stands
    still while a job of the loop's executor is at work."""
    loop: Any = asyncio.get_running_loop()
    now = 0.0
    at_work: set[asyncio.Future[Any]] = set()
    time, select = loop.time, loop._selector.select
    run_in_executor, shutdown = loop.run_in_executor, loop.shutdown_default_executor

    def counted(*args: Any) -> asyncio.Future[Any]:
        job = run_in_executor(*args)
        at_work.add(job)
        job.add_done_callback(at_work.discard)
        return job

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
        assert found, "nothing is left to run, and the test is not over"
        return found

    monkeypatch.setattr(loop, "time", lambda: now)
    monkeypatch.setattr(loop, "run_in_executor", counted)
    monkeypatch.setattr(loop, "shutdown_default_executor", shutdown_in_real_time)
    monkeypatch.setattr(loop._selector, "select", select_or_skip)
