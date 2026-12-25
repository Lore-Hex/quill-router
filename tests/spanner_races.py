"""Races against the fake Spanner database that a slow machine cannot call off.

The fake waits ten seconds for the workers to meet and then commits without
the race, so a test could pass with nothing raced. Here the workers wait as long
as it takes, and a test whose workers did not meet fails.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Sequence
from types import SimpleNamespace
from typing import Any, TypeVar

import pytest

from tests.loop_clock import HANG_GUARD_SECONDS
from trusted_router import storage_gcp_io

T = TypeVar("T")
CLEANUP_SECONDS = 10


class StartBarrier(threading.Barrier):
    """A meeting with no limit but the guard against a hang, whatever its caller asks."""

    def wait(self, timeout: float | None = None) -> int:
        return super().wait(HANG_GUARD_SECONDS)


def run_threads(targets: Sequence[Callable[[], T]], *, db: Any | None = None) -> list[T]:
    """Run the targets at once and return their answers in order, or raise the
    first failure of any of them.

    The workers meet first: without `db` before any of them begins, and with it
    at their first commits, so that every one of them has read before any of
    them writes. Afterwards a transaction waits for nobody.
    The transport's budget stands still meanwhile: a long wait for the others
    must not use up the time a worker has for its own calls."""
    answers: dict[int, T] = {}
    failures: list[BaseException] = []
    met = threading.Event()

    def meet() -> None:
        if db is not None:
            db._ready_barrier = None
        met.set()

    barrier = StartBarrier(len(targets), action=meet)

    def work(index: int, target: Callable[[], T]) -> None:
        try:
            if db is None:
                barrier.wait()
            answers[index] = target()
        except BaseException as exc:  # noqa: BLE001 - raised on the test's thread
            failures.append(exc)
        finally:
            # A worker that is done will not come to the meeting. The others
            # then commit without it, and the test fails.
            if not met.is_set():
                barrier.abort()

    threads = [
        threading.Thread(target=work, args=(index, target), daemon=True) for index, target in enumerate(targets)
    ]
    started = time.monotonic()

    def join_until(end: float) -> list[threading.Thread]:
        for thread in threads:
            if thread.ident is not None:
                thread.join(max(0.0, end - time.monotonic()))
        return [thread for thread in threads if thread.is_alive()]

    with pytest.MonkeyPatch.context() as patch:
        if db is not None:
            db._ready_barrier = barrier
            patch.setattr(storage_gcp_io, "time", SimpleNamespace(**{**vars(time), "monotonic": lambda: started}))
        hung: list[threading.Thread] = []
        try:
            for thread in threads:
                thread.start()
            hung = join_until(started + HANG_GUARD_SECONDS)
        finally:
            if not met.is_set():
                barrier.abort()
            # Those that only waited for a hung worker, or for one that did not
            # start, end now and not during a later test. The database keeps the
            # broken barrier until then: a worker may just be on its way to it.
            join_until(time.monotonic() + (CLEANUP_SECONDS if hung else HANG_GUARD_SECONDS))
            if db is not None:
                db._ready_barrier = None
    if failures:
        raise failures[0]
    assert not hung, f"{len(hung)} of {len(threads)} workers hang"
    assert met.is_set(), "the workers never met"
    return [answers[index] for index in range(len(targets))]
