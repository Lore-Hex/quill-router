"""Races against the fake Spanner database that a slow machine cannot call off.

The fake waits ten seconds for the workers to meet and then commits without
the race, so a test could pass with nothing raced. Here the workers wait as long
as it takes, and a test whose workers did not meet fails.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Sequence
from typing import Any, TypeVar

from tests.loop_clock import HANG_GUARD_SECONDS

T = TypeVar("T")


class StartBarrier(threading.Barrier):
    """A meeting with no limit but the guard against a hang, whatever its caller asks."""

    def wait(self, timeout: float | None = None) -> int:
        return super().wait(HANG_GUARD_SECONDS)


def run_threads(targets: Sequence[Callable[[], T]], *, db: Any | None = None) -> list[T]:
    """Run the targets at once and return their answers in order, or raise the
    first failure of any of them.

    With `db`, the workers must meet at their first commits: every one of them
    has read before any of them writes. Afterwards a transaction waits for nobody."""
    answers: dict[int, T] = {}
    failures: list[BaseException] = []
    met = threading.Event()

    def meet() -> None:
        db._ready_barrier = None
        met.set()

    barrier = StartBarrier(len(targets), action=meet) if db is not None else None

    def work(index: int, target: Callable[[], T]) -> None:
        try:
            answers[index] = target()
        except BaseException as exc:  # noqa: BLE001 - raised on the test's thread
            failures.append(exc)
        finally:
            # A worker that is done will not come to the meeting. The others
            # then commit without it, and the test fails.
            if barrier is not None and not met.is_set():
                barrier.abort()

    threads = [
        threading.Thread(target=work, args=(index, target), daemon=True) for index, target in enumerate(targets)
    ]
    if db is not None:
        db._ready_barrier = barrier
    try:
        for thread in threads:
            thread.start()
        ends = time.monotonic() + HANG_GUARD_SECONDS
        for thread in threads:
            thread.join(max(0.0, ends - time.monotonic()))
        hung = sum(thread.is_alive() for thread in threads)
    finally:
        if db is not None:
            db._ready_barrier = None
    if failures:
        raise failures[0]
    assert not hung, f"{hung} of {len(threads)} workers hang"
    assert db is None or met.is_set(), "the workers never met"
    return [answers[index] for index in range(len(targets))]
