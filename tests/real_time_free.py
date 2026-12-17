"""Shared helpers for tests that must not depend on real elapsed time."""

from __future__ import annotations

import asyncio
import math
import queue
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from typing import Any

# How long a test waits for what always comes. It only ends a test that hangs.
GUARD = 120.0

_REAL_SLEEP = time.sleep
_REAL_MONOTONIC = time.monotonic
_REAL_PERF_COUNTER = time.perf_counter
_REAL_COND_WAIT = threading.Condition.wait
_PATCH_LOCK = threading.Lock()
_PATCH_DEPTH = 0
_ACTIVE_WAITS: dict[threading.Thread, WaitRecorder] = {}
_UNWATCHED = threading.local()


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


class WaitRecorder:
    """Records timed waits requested by watched threads without real waiting."""

    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.waits: list[float] = []
        self._lock = threading.Lock()
        self._threads: set[threading.Thread] = set()

    def watch(self, thread: threading.Thread) -> None:
        with _PATCH_LOCK:
            existing = _ACTIVE_WAITS.get(thread)
            assert existing is None or existing is self, "thread is already watched"
            _ACTIVE_WAITS[thread] = self
            self._threads.add(thread)

    def unwatch(self, thread: threading.Thread) -> None:
        with _PATCH_LOCK:
            if _ACTIVE_WAITS.get(thread) is self:
                del _ACTIVE_WAITS[thread]
            self._threads.discard(thread)

    @contextmanager
    def watch_current(self) -> Iterator[None]:
        thread = threading.current_thread()
        with _PATCH_LOCK:
            already = _ACTIVE_WAITS.get(thread) is self
            if not already:
                assert _ACTIVE_WAITS.get(thread) is None, "thread is already watched"
                _ACTIVE_WAITS[thread] = self
                self._threads.add(thread)
        try:
            yield
        finally:
            if not already:
                self.unwatch(thread)

    @contextmanager
    def unwatched(self) -> Iterator[None]:
        depth = getattr(_UNWATCHED, "depth", 0)
        _UNWATCHED.depth = depth + 1
        try:
            yield
        finally:
            _UNWATCHED.depth = depth

    def _on_sleep(self, seconds: float) -> None:
        if math.isnan(seconds) or seconds < 0:
            raise ValueError("sleep length must be non-negative")
        with self._lock:
            self.waits.append(seconds)
        self.clock.sleep(seconds)

    def _on_cond_wait(self, cond: threading.Condition, timeout: float) -> bool:
        if not cond._is_owned():  # type: ignore[attr-defined]
            raise RuntimeError("cannot wait on un-acquired lock")
        if timeout > 0:
            with self._lock:
                self.waits.append(timeout)
            self.clock.advance(timeout)
        return False

    def _on_lock_timeout(self, timeout: float) -> None:
        with self._lock:
            self.waits.append(timeout)
        if timeout > 0:
            self.clock.advance(timeout)


def _current_recorder() -> WaitRecorder | None:
    if getattr(_UNWATCHED, "depth", 0):
        return None
    return _ACTIVE_WAITS.get(threading.current_thread())


def _wrap_sleep(seconds: float) -> None:
    recorder = _current_recorder()
    if recorder is None:
        _REAL_SLEEP(seconds)
        return
    recorder._on_sleep(seconds)


def _wrap_monotonic() -> float:
    recorder = _current_recorder()
    if recorder is None:
        return _REAL_MONOTONIC()
    return recorder.clock.monotonic()


def _wrap_perf_counter() -> float:
    recorder = _current_recorder()
    if recorder is None:
        return _REAL_PERF_COUNTER()
    return recorder.clock.perf_counter()


def _wrap_cond_wait(self: threading.Condition, timeout: float | None = None) -> bool:
    recorder = _current_recorder()
    if recorder is None or timeout is None:
        return bool(_REAL_COND_WAIT(self, timeout))
    return recorder._on_cond_wait(self, timeout)


def _install_wait_patches() -> None:
    global _PATCH_DEPTH
    if _PATCH_DEPTH == 0:
        assert time.sleep is _REAL_SLEEP, f"time.sleep already replaced: {time.sleep!r}"
        assert time.monotonic is _REAL_MONOTONIC, f"time.monotonic already replaced: {time.monotonic!r}"
        assert time.perf_counter is _REAL_PERF_COUNTER, (
            f"time.perf_counter already replaced: {time.perf_counter!r}"
        )
        assert threading.Condition.wait is _REAL_COND_WAIT, (
            f"Condition.wait already replaced: {threading.Condition.wait!r}"
        )
        assert queue.time is _REAL_MONOTONIC, f"queue.time already replaced: {queue.time!r}"  # type: ignore[attr-defined]
        assert threading._time is _REAL_MONOTONIC, (  # type: ignore[attr-defined]
            f"threading._time already replaced: {threading._time!r}"  # type: ignore[attr-defined]
        )
        time.sleep = _wrap_sleep
        time.monotonic = _wrap_monotonic
        time.perf_counter = _wrap_perf_counter
        threading.Condition.wait = _wrap_cond_wait  # type: ignore[method-assign]
        queue.time = _wrap_monotonic  # type: ignore[attr-defined]
        threading._time = _wrap_monotonic  # type: ignore[attr-defined]
    else:
        assert time.sleep is _wrap_sleep
        assert time.monotonic is _wrap_monotonic
        assert time.perf_counter is _wrap_perf_counter
        assert threading.Condition.wait is _wrap_cond_wait
        assert queue.time is _wrap_monotonic  # type: ignore[attr-defined]
        assert threading._time is _wrap_monotonic  # type: ignore[attr-defined]
    _PATCH_DEPTH += 1


def _uninstall_wait_patches(recorder: WaitRecorder) -> None:
    global _PATCH_DEPTH
    for thread in list(recorder._threads):
        if _ACTIVE_WAITS.get(thread) is recorder:
            del _ACTIVE_WAITS[thread]
    recorder._threads.clear()
    _PATCH_DEPTH -= 1
    if _PATCH_DEPTH == 0:
        time.sleep = _REAL_SLEEP
        time.monotonic = _REAL_MONOTONIC
        time.perf_counter = _REAL_PERF_COUNTER
        threading.Condition.wait = _REAL_COND_WAIT  # type: ignore[method-assign]
        queue.time = _REAL_MONOTONIC  # type: ignore[attr-defined]
        threading._time = _REAL_MONOTONIC  # type: ignore[attr-defined]


@contextmanager
def record_waits(
    threads: Iterable[threading.Thread] | None = None,
    *,
    clock: FakeClock | None = None,
) -> Iterator[WaitRecorder]:
    """Intercept timed waits and monotonic clocks only for the chosen threads.

    Defaults to the entering thread when ``threads`` is None. Other threads keep
    calling the original primitives untouched.
    """
    recorder = WaitRecorder(clock if clock is not None else FakeClock())
    initial = (threading.current_thread(),) if threads is None else tuple(threads)
    installed = False
    try:
        with _PATCH_LOCK:
            for thread in initial:
                assert thread not in _ACTIVE_WAITS, "thread is already watched"
            _install_wait_patches()
            installed = True
            for thread in initial:
                _ACTIVE_WAITS[thread] = recorder
                recorder._threads.add(thread)
        yield recorder
    finally:
        if installed:
            with _PATCH_LOCK:
                _uninstall_wait_patches(recorder)


class FakeTimeLoop(asyncio.SelectorEventLoop):
    """An event loop whose time stands still while anything is ready to run,
    and then is the next timer's: asyncio.run(main(), loop_factory=FakeTimeLoop).
    With no timer left it waits for another thread to call it; not for code that
    waits for a thread under a timeout, which would end at once."""

    def __init__(self) -> None:
        super().__init__()
        self._now = 1000.375
        self._clock_lock = threading.Lock()
        self._post_seq = 0
        selector = self._selector  # type: ignore[attr-defined]
        select = selector.select

        def skip(timeout: float | None = None) -> Any:
            if timeout is None:
                ready = select(GUARD)
                assert ready, "nothing is left that could wake the loop"
                return ready
            with self._clock_lock:
                seq = self._post_seq
            ready = select(0)
            with self._clock_lock:
                if (
                    not ready
                    and seq == self._post_seq
                    and not self._ready  # type: ignore[attr-defined]
                    and not self._stopping  # type: ignore[attr-defined]
                ):
                    self._now += timeout
            return ready

        selector.select = skip

    def call_soon_threadsafe(
        self, callback: Callable[..., Any], *args: Any, context: Any = None
    ) -> asyncio.Handle:
        with self._clock_lock:
            self._post_seq += 1
            return super().call_soon_threadsafe(callback, *args, context=context)

    async def shutdown_default_executor(self, timeout: float | None = None) -> None:
        # Never run out on fake time while joining executor threads.
        del timeout
        await super().shutdown_default_executor(timeout=None)

    def time(self) -> float:
        with self._clock_lock:
            return self._now


class WakeableQueue(queue.Queue[Any]):
    """A queue for single-consumer tests whose blocking get() never waits by the
    clock: it raises queue.Empty only after expire(), once for each call, or
    after close(). Non-blocking get_nowait() (or block=False) still raises
    queue.Empty immediately when empty without expire() or close(). The idle
    event is set when a blocking get() finds the queue empty and stays set until
    the caller clears it. The timeouts list records each blocking get() timeout."""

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
                assert _REAL_COND_WAIT(self.not_empty, GUARD)
            item = self._get()
            self.not_full.notify()
            return item


def _parse_acquire_args(blocking: bool = True, timeout: float = -1) -> tuple[bool, float]:
    return bool(blocking), float(timeout)


class WatchingLock:
    """A lock that records timeouts and tells of each caller that waits for it."""

    def __init__(self, inner: Any, on_contend: Callable[[], object]) -> None:
        self._inner = inner
        self._on_contend = on_contend
        self.timeouts: list[float] = []
        self._timeouts_lock = threading.Lock()

    def acquire(self, *args: Any, **kwargs: Any) -> bool:
        if args or kwargs:
            # Validate arguments against an unlocked real lock for exact errors.
            threading.Lock().acquire(*args, **kwargs)
            blocking, timeout = _parse_acquire_args(*args, **kwargs)
        else:
            blocking, timeout = True, -1.0
        if timeout != -1.0:
            with self._timeouts_lock:
                self.timeouts.append(timeout)
        if self._inner.acquire(blocking=False):
            return True
        if not blocking or timeout == 0.0:
            return bool(self._inner.acquire(*args, **kwargs))
        if timeout != -1.0:
            recorder = _current_recorder()
            if recorder is not None:
                recorder._on_lock_timeout(timeout)
                return False
        self._on_contend()
        return bool(self._inner.acquire(*args, **kwargs))

    def release(self) -> None:
        self._inner.release()

    def locked(self) -> bool:
        return bool(self._inner.locked())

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


def run_threads(
    targets: Sequence[Callable[[], object]],
    *,
    db: Any | None = None,
) -> None:
    """Run callables concurrently on daemon threads, join them in finally,
    verify all exited, and raise any failure on the calling thread. When db is
    given, synchronize their first commits with ready_barrier."""
    errors: list[BaseException] = []
    errors_lock = threading.Lock()

    def run(fn: Callable[[], object]) -> None:
        try:
            fn()
        except BaseException as exc:  # noqa: BLE001
            with errors_lock:
                errors.append(exc)
            if db is not None:
                barrier = getattr(db, "_ready_barrier", None)
                if barrier is not None:
                    barrier.abort()

    threads = [threading.Thread(target=run, args=(fn,), daemon=True) for fn in targets]

    def join_all() -> None:
        for thread in threads:
            if thread.ident is not None:
                thread.join(timeout=GUARD)

    if db is None:
        try:
            for thread in threads:
                thread.start()
        finally:
            join_all()
    else:
        with ready_barrier(db, len(threads)) as tripped:
            try:
                for thread in threads:
                    thread.start()
            except BaseException:
                barrier = getattr(db, "_ready_barrier", None)
                if barrier is not None:
                    barrier.abort()
                raise
            finally:
                join_all()
        if not errors:
            assert tripped.is_set(), "ready barrier did not trip"

    assert all(not thread.is_alive() for thread in threads), "worker hang"
    if errors:
        primary = next(
            (exc for exc in errors if not isinstance(exc, threading.BrokenBarrierError)),
            errors[0],
        )
        raise primary
