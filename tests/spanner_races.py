"""Races against the fake Spanner database that no slow machine can lose.

The workers meet before their first commit however long that takes, and the
store's own deadlines and backoffs run on a clock that only a sleep moves. A
real limit is left only to end a test that hangs.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from tests.loop_clock import HANG_GUARD_SECONDS

_WORKER = threading.local()


class StoppedClock:
    """Moves when something sleeps on it, for every thread."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._now = 1000.375

    def monotonic(self) -> float:
        with self._lock:
            return self._now

    def sleep(self, seconds: float) -> None:
        with self._lock:
            self._now += seconds
        if hasattr(_WORKER, "slept"):
            _WORKER.slept += seconds


def freeze_spanner_clock(monkeypatch: pytest.MonkeyPatch) -> StoppedClock:
    """Put the Spanner transport and the admission reads that hand it their
    deadlines on one StoppedClock. Their wall clock stays the machine's."""
    from trusted_router import storage_gcp_async_admission, storage_gcp_io

    clock = StoppedClock()
    stopped = {"monotonic": clock.monotonic, "perf_counter": clock.monotonic, "sleep": clock.sleep}
    monkeypatch.setattr(storage_gcp_io, "time", SimpleNamespace(**stopped))
    monkeypatch.setattr(
        storage_gcp_async_admission, "time", SimpleNamespace(**stopped, time=lambda: time.time()))
    return clock


class StartBarrier(threading.Barrier):
    """A meeting of a test's workers, whatever limit the caller asks for."""

    def wait(self, timeout: float | None = None) -> int:
        return super().wait(HANG_GUARD_SECONDS)


@contextmanager
def ready_barrier(db: Any, parties: int) -> Iterator[threading.Event]:
    """Each party's first transaction waits for the others' before it commits.
    The event says that they met; from then on a transaction waits for nobody."""
    met = threading.Event()

    def clear() -> None:
        db._ready_barrier = None
        met.set()

    barrier = db._ready_barrier = StartBarrier(parties, action=clear)
    try:
        yield met
    finally:
        db._ready_barrier = None
        if not met.is_set():
            barrier.abort()


def run_threads(targets: Sequence[Callable[[], object]], *, within: float, db: Any | None = None) -> None:
    """Run the targets at once and raise the first failure of any of them.

    With `db`, their first transactions must meet before they commit. A
    worker's sleeps take no time, and more than `within` seconds of them fail."""
    failures: list[BaseException] = []
    real_sleep = time.sleep

    def sleep(seconds: float) -> None:
        if hasattr(_WORKER, "slept"):
            _WORKER.slept += seconds
        else:
            real_sleep(seconds)

    def work(target: Callable[[], object], met: threading.Barrier | None) -> None:
        _WORKER.slept = 0.0
        try:
            target()
            assert _WORKER.slept <= within, f"a worker slept {_WORKER.slept:.3f}s, over {within}s"
        except BaseException as exc:  # noqa: BLE001 - raised on the test's thread
            failures.append(exc)
            if met is not None:
                met.abort()

    def run(met: threading.Barrier | None) -> None:
        threads = [threading.Thread(target=work, args=(target, met), daemon=True) for target in targets]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(HANG_GUARD_SECONDS)
        assert not any(thread.is_alive() for thread in threads), "worker hang"

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(time, "sleep", sleep)
        if db is None:
            run(None)
        else:
            with ready_barrier(db, len(targets)) as together:
                run(db._ready_barrier)
            if not failures:
                assert together.is_set(), "the workers never met"
    for failure in sorted(failures, key=lambda exc: isinstance(exc, threading.BrokenBarrierError)):
        raise failure
