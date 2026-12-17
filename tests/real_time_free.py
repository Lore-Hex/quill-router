"""Shared helpers for tests that must not depend on real elapsed time."""

from __future__ import annotations

import asyncio
import queue
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

# How long a test waits for what always comes. It only ends a test that hangs.
GUARD = 120.0


class FakeClock:
    """Stands in for the time module: sleep() and advance() alone move it."""

    def __init__(self, start: float = 1000.375) -> None:
        self._lock = threading.Lock()
        self.now = start
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        with self._lock:
            return self.now

    def perf_counter(self) -> float:
        return self.monotonic()

    def sleep(self, seconds: float) -> None:
        with self._lock:
            self.sleeps.append(seconds)
            self.now += seconds

    def advance(self, seconds: float) -> None:
        with self._lock:
            self.now += seconds


class FakeTimeLoop(asyncio.SelectorEventLoop):
    """An event loop whose time stands still while anything is ready to run,
    and then is the next timer's: asyncio.run(main(), loop_factory=FakeTimeLoop).
    With no timer left it waits for another thread to call it; not for code that
    waits for a thread under a timeout, which would end at once."""

    def __init__(self) -> None:
        super().__init__()
        self._now = 1000.375
        selector = self._selector  # type: ignore[attr-defined]
        select = selector.select

        def skip(timeout: float | None = None) -> Any:
            if timeout is None:
                ready = select(GUARD)
                assert ready, "nothing is left that could wake the loop"
                return ready
            ready = select(0)
            if not ready:
                self._now += timeout
            return ready

        selector.select = skip

    def time(self) -> float:
        return self._now


class WakeableQueue(queue.Queue[Any]):
    """A queue whose get() never waits by the clock: it finds nothing only after
    expire(), once for each call, or after close(). The event tells that a get()
    found the queue empty, and the list what timeout each was given."""

    def __init__(self, maxsize: int = 0) -> None:
        super().__init__(maxsize=maxsize)
        self._closed = False
        self._expired = 0
        self.idle = threading.Event()
        self.timeouts: list[float | None] = []

    def expire(self) -> None:
        with self.not_empty:
            self._expired += 1
            self.not_empty.notify_all()

    def close(self) -> None:
        with self.not_empty:
            self._closed = True
            self.not_empty.notify_all()

    def get(self, block: bool = True, timeout: float | None = None) -> Any:
        with self.not_empty:
            if block:
                self.timeouts.append(timeout)
            while not self._qsize():
                if not block or self._closed:
                    raise queue.Empty
                if self._expired:
                    self._expired -= 1
                    raise queue.Empty
                self.idle.set()
                assert self.not_empty.wait(GUARD)
            item = self._get()
            self.not_full.notify()
            return item


class WatchingLock:
    """A lock that tells of each caller that has to wait for it."""

    def __init__(self, inner: Any, on_contend: Callable[[], object]) -> None:
        self._inner = inner
        self._on_contend = on_contend

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        if self._inner.acquire(blocking=False):
            return True
        if not blocking:
            return False
        self._on_contend()
        return bool(self._inner.acquire(True, timeout))

    def release(self) -> None:
        self._inner.release()

    def __enter__(self) -> bool:
        return self.acquire()

    def __exit__(self, *args: object) -> None:
        self.release()


class _ReadyBarrier(threading.Barrier):
    def wait(self, timeout: float | None = None) -> int:
        """The fake database gives up after ten seconds, and its caller then
        commits with no race: here a slow one is waited for."""
        return super().wait(GUARD)


@contextmanager
def ready_barrier(db: Any, parties: int) -> Iterator[threading.Event]:
    """Each of the parties' first transactions waits, before it commits, for
    the others'. Once they have met, as the event then says, a transaction
    waits for nobody."""
    met = threading.Event()

    def clear() -> None:
        db._ready_barrier = None
        met.set()

    barrier = _ReadyBarrier(parties, action=clear)
    db._ready_barrier = barrier
    try:
        yield met
    finally:
        db._ready_barrier = None
        if not met.is_set():
            barrier.abort()
