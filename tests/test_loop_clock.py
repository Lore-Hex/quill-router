"""What tests/loop_clock.py says of its clock."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import anyio.to_thread
import pytest

from tests.loop_clock import HANG_GUARD_SECONDS, skip_waits
from tests.patience import HANG


def test_waits_take_their_own_time_and_no_more(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        began = skip_waits(monkeypatch)
        assert loop.time() == began > 1000  # Not zero, where a length passes for an instant.
        order: list[tuple[str, float]] = []

        async def sleeper(name: str, seconds: float) -> None:
            await asyncio.sleep(seconds)
            order.append((name, round(loop.time() - began, 6)))

        await asyncio.gather(sleeper("hour", 3600), sleeper("instant", 0.001), sleeper("second", 1))
        assert order == [("instant", 0.001), ("second", 1), ("hour", 3600)]

    asyncio.run(scenario())


def test_the_clock_stands_still_until_a_threads_answer_is_taken(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        skip_waits(monkeypatch)
        loop: Any = asyncio.get_running_loop()
        here, hand_over = threading.get_ident(), loop.call_soon_threadsafe
        told: list[Callable[..., Any]] = []
        turned_round = asyncio.Semaphore(0)

        def slowly(callback: Callable[..., Any], *args: Any, **options: Any) -> Any:
            """The loop goes round many times after each thing a worker tells it."""
            if threading.get_ident() == here:
                return hand_over(callback, *args, **options)
            told.append(callback)
            handle = hand_over(callback, *args, **options)
            for _ in range(20):
                turned = threading.Event()
                hand_over(turned.set)
                assert turned.wait(HANG_GUARD_SECONDS)
            hand_over(turned_round.release)
            return handle

        began = loop.time()
        with monkeypatch.context() as patch:
            patch.setattr(loop, "call_soon_threadsafe", slowly)
            async with asyncio.timeout(HANG):
                assert await asyncio.to_thread(lambda: 7) == 7
                assert await anyio.to_thread.run_sync(lambda: 8) == 8
            assert loop.time() == began
            # No worker is left waiting for a loop that has closed.
            assert told
            for _ in told:
                await turned_round.acquire()
        # With nothing at work, it moves again.
        await asyncio.sleep(10)
        assert loop.time() == began + 10

    asyncio.run(scenario())


def test_the_clock_stands_still_for_a_function_its_caller_has_left(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        skip_waits(monkeypatch)
        loop = asyncio.get_running_loop()
        entered, release, over = asyncio.Event(), threading.Event(), []

        def held() -> None:
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(HANG_GUARD_SECONDS)
            over.append(loop.time())

        call = asyncio.create_task(asyncio.to_thread(held))
        await entered.wait()
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        began = loop.time()
        loop.call_soon(release.set)
        await asyncio.sleep(10)
        assert over == [began] and loop.time() == began + 10

    asyncio.run(scenario())


@pytest.mark.parametrize("through", ["executor", "anyio"])
def test_a_function_whose_caller_left_before_it_began_never_runs(
    monkeypatch: pytest.MonkeyPatch, through: str,
) -> None:
    """Cancelled after a thread took it and before its first line, when no
    cancelling can stop the thread: the clock has moved on by then."""
    taken, release, over = threading.Event(), threading.Event(), threading.Event()
    ran: list[float] = []

    def held(func: Callable[..., Any], *args: Any) -> Any:
        taken.set()
        assert release.wait(HANG_GUARD_SECONDS)
        try:
            return func(*args)
        finally:
            over.set()

    class Taking(ThreadPoolExecutor):
        def submit(self, func: Callable[..., Any], /, *args: Any, **options: Any) -> Any:
            return super().submit(held, func, *args, **options)

    run_sync = anyio.to_thread.run_sync
    calls: list[asyncio.Future[Any]] = []

    async def taking(func: Callable[..., Any], *args: Any, **options: Any) -> Any:
        # The call itself goes on, so its worker has a loop to answer to.
        calls.append(asyncio.ensure_future(run_sync(held, func, *args, **options)))
        return await asyncio.shield(calls[-1])

    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        loop.set_default_executor(Taking(max_workers=1))
        monkeypatch.setattr(anyio.to_thread, "run_sync", taking)
        began = skip_waits(monkeypatch)
        work = lambda: ran.append(loop.time())  # noqa: E731
        call = asyncio.create_task(
            asyncio.to_thread(work) if through == "executor" else anyio.to_thread.run_sync(work),
        )
        try:
            while not taken.is_set():
                await asyncio.sleep(0)
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await call
            await asyncio.sleep(10)
            assert loop.time() == began + 10
        finally:
            release.set()
        assert over.wait(HANG_GUARD_SECONDS)
        await asyncio.gather(*calls)

    asyncio.run(scenario())
    assert ran == []


def test_a_function_no_thread_took_is_not_at_work(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        skip_waits(monkeypatch)
        loop = asyncio.get_running_loop()
        closed = ThreadPoolExecutor(max_workers=1)
        closed.shutdown()
        with pytest.raises(RuntimeError):
            loop.run_in_executor(closed, print)
        began = loop.time()
        await asyncio.sleep(10)
        assert loop.time() == began + 10

    asyncio.run(scenario())
