"""Shared helpers for tests that must not depend on real elapsed time.

WaitRecorder observes Python timed waits on watched threads: time.sleep,
time.monotonic, time.perf_counter (including direct bindings in loaded
trusted_router modules), Condition.wait, Thread.join, and locks wrapped in
WatchingLock. It cannot see CPU work or a block inside a C call that is not
one of these, such as socket I/O, DNS lookups, or an unwrapped C lock.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import importlib
import logging
import math
import queue
import sys
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any

from tests import metered_waits  # first: the waits this module calls real are its

# How long a test waits for what always comes. It only ends a test that hangs.
GUARD = 120.0

_REAL_SLEEP = time.sleep
_REAL_MONOTONIC = time.monotonic
_REAL_PERF_COUNTER = time.perf_counter
_REAL_COND_WAIT = threading.Condition.wait
_REAL_THREAD_JOIN = threading.Thread.join
_PATCH_LOCK = threading.Lock()
_PATCH_DEPTH = 0
_ACTIVE_WAITS: dict[threading.Thread, WaitRecorder] = {}
_REPLACED_GLOBALS: list[tuple[dict[str, Any], str, Any, Any]] = []
_UNWATCHED = threading.local()
# The clock freeze_spanner_clock installed, while it is on: run_threads starts
# its workers' clocks at its reading.
_FROZEN_SPANNER_CLOCK: FakeClock | None = None
_ANYIO_LOCK = threading.Lock()
_ANYIO_LOOPS: dict[asyncio.AbstractEventLoop, FakeTimeLoop] = {}
_ANYIO_MODULE: Any = None
# AnyIO's WorkerThread.start as it was before the first patch: kept once set,
# so a wrapper a thread fetched before a teardown still has it to call.
_REAL_ANYIO_START: Callable[[Any], None] | None = None
# Whether WorkerThread had a start of its own (else it inherits one, and the
# teardown deletes the patch rather than leaving a copy on the class).
_ANYIO_START_OWNED = False


class FakeClock:
    """Stands in for the time module: sleep() and advance() move it, and so
    does every other timed wait of the thread that reads it (metered_waits): on
    another clock of the test, or a real one, because the code has sleep() by a
    name of its own. How long a machine takes does not."""

    def __init__(self, start: float = 1000.375) -> None:
        self._lock = threading.Lock()
        self._made = metered_waits.mark()
        self.now = start
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        with self._lock:
            return self.now + metered_waits.spent_since(self._made, unless_counted_by=self)

    def perf_counter(self) -> float:
        return self.monotonic()

    def sleep(self, seconds: float, *, left: float | None = None) -> None:
        """`left` is what another clock has not spent of it already."""
        with self._lock:
            self.sleeps.append(seconds)
        self.spend(seconds if left is None else left)

    def spend(self, seconds: float, *others: FakeClock) -> None:
        """The calling thread waits so long: these clocks move for every
        thread, and the rest for this one."""
        for clock in (self, *others):
            clock.advance(seconds)
        metered_waits.spend(seconds, self, *others)

    def advance(self, seconds: float) -> None:
        """Move this clock alone."""
        with self._lock:
            self.now += seconds


class WaitRecorder:
    """Records timed waits requested by watched threads without real waiting."""

    def __init__(self, clock: FakeClock, *, _is_loop: bool = False) -> None:
        self.clock = clock
        self.waits: list[float] = []
        self._lock = threading.Lock()
        self._threads: set[threading.Thread] = set()
        self._previous: dict[threading.Thread, WaitRecorder] = {}
        self._extra_clocks: set[FakeClock] = set()
        self._is_loop = _is_loop
        self._closed = False

    def watch(self, thread: threading.Thread) -> None:
        with _PATCH_LOCK:
            if self._closed:
                raise RuntimeError("WaitRecorder is closed")
            existing = _ACTIVE_WAITS.get(thread)
            assert existing is None or existing is self, "thread is already watched"
            _ACTIVE_WAITS[thread] = self
            self._threads.add(thread)

    def _release_thread_locked(self, thread: threading.Thread) -> None:
        if _ACTIVE_WAITS.get(thread) is self:
            previous = self._previous.pop(thread, None)
            if previous is not None and not previous._closed:
                _ACTIVE_WAITS[thread] = previous
            else:
                del _ACTIVE_WAITS[thread]
        else:
            self._previous.pop(thread, None)

    def unwatch(self, thread: threading.Thread) -> None:
        with _PATCH_LOCK:
            self._release_thread_locked(thread)
            self._threads.discard(thread)

    @contextmanager
    def watch_current(self) -> Iterator[None]:
        thread = threading.current_thread()
        with _PATCH_LOCK:
            if self._closed:
                raise RuntimeError("WaitRecorder is closed")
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

    def _wait(self, seconds: float) -> None:
        with self._lock:
            self.waits.append(seconds)
            extras = tuple(self._extra_clocks)
        if seconds > 0:
            self.clock.spend(seconds, *extras)

    def _on_sleep(self, seconds: float) -> None:
        if math.isnan(seconds) or seconds < 0:
            raise ValueError("sleep length must be non-negative")
        with self.clock._lock:
            self.clock.sleeps.append(seconds)
        self._wait(seconds)

    def _on_cond_wait(self, cond: threading.Condition, timeout: float) -> bool:
        if not cond._is_owned():  # type: ignore[attr-defined]
            raise RuntimeError("cannot wait on un-acquired lock")
        if timeout > 0:
            self._wait(timeout)
        return False

    def _on_lock_timeout(self, timeout: float) -> None:
        self._wait(timeout)

    def _on_join_timeout(self, timeout: float) -> None:
        if timeout > 0:
            self._wait(timeout)


def _current_recorder() -> WaitRecorder | None:
    if getattr(_UNWATCHED, "depth", 0):
        return None
    return _ACTIVE_WAITS.get(threading.current_thread())


def _record_real_wait(seconds: float, counted: tuple[int, ...]) -> None:
    """A watched thread waited for real: by a name of its own for sleep(), or
    for another thread, which spent so long."""
    recorder = _current_recorder()
    if recorder is not None and id(recorder.clock) not in counted:
        with recorder._lock:
            recorder.waits.append(seconds)


metered_waits.tell = _record_real_wait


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


def _wrap_thread_join(self: threading.Thread, timeout: float | None = None) -> None:
    recorder = _current_recorder()
    if recorder is None or timeout is None:
        _REAL_THREAD_JOIN(self, timeout)
        return
    _REAL_THREAD_JOIN(self, 0)
    if not self.is_alive():
        return
    recorder._on_join_timeout(timeout)


_REAL_TO_WRAP: dict[int, tuple[Any, Any]] = {
    id(_REAL_SLEEP): (_REAL_SLEEP, _wrap_sleep),
    id(_REAL_MONOTONIC): (_REAL_MONOTONIC, _wrap_monotonic),
    id(_REAL_PERF_COUNTER): (_REAL_PERF_COUNTER, _wrap_perf_counter),
}
_WRAP_TO_REAL: dict[int, tuple[Any, Any]] = {
    id(_wrap_sleep): (_wrap_sleep, _REAL_SLEEP),
    id(_wrap_monotonic): (_wrap_monotonic, _REAL_MONOTONIC),
    id(_wrap_perf_counter): (_wrap_perf_counter, _REAL_PERF_COUNTER),
}


def _trusted_router_dicts() -> Iterator[dict[str, Any]]:
    for name, module in list(sys.modules.items()):
        if module is None or (name != "trusted_router" and not name.startswith("trusted_router.")):
            continue
        mod_dict = getattr(module, "__dict__", None)
        if isinstance(mod_dict, dict):
            yield mod_dict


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
        assert threading.Thread.join is _REAL_THREAD_JOIN, (
            f"Thread.join already replaced: {threading.Thread.join!r}"
        )
        assert queue.time is _REAL_MONOTONIC, f"queue.time already replaced: {queue.time!r}"  # type: ignore[attr-defined]
        assert threading._time is _REAL_MONOTONIC, (  # type: ignore[attr-defined]
            f"threading._time already replaced: {threading._time!r}"  # type: ignore[attr-defined]
        )
        time.sleep = _wrap_sleep
        time.monotonic = _wrap_monotonic
        time.perf_counter = _wrap_perf_counter
        threading.Condition.wait = _wrap_cond_wait  # type: ignore[method-assign]
        threading.Thread.join = _wrap_thread_join  # type: ignore[method-assign]
        queue.time = _wrap_monotonic  # type: ignore[attr-defined]
        threading._time = _wrap_monotonic  # type: ignore[attr-defined]
        for mod_dict in _trusted_router_dicts():
            for attr, value in list(mod_dict.items()):
                pair = _REAL_TO_WRAP.get(id(value))
                if pair is not None and value is pair[0]:
                    real, wrap = pair
                    mod_dict[attr] = wrap
                    _REPLACED_GLOBALS.append((mod_dict, attr, real, wrap))
    else:
        assert time.sleep is _wrap_sleep
        assert time.monotonic is _wrap_monotonic
        assert time.perf_counter is _wrap_perf_counter
        assert threading.Condition.wait is _wrap_cond_wait
        assert threading.Thread.join is _wrap_thread_join
        assert queue.time is _wrap_monotonic  # type: ignore[attr-defined]
        assert threading._time is _wrap_monotonic  # type: ignore[attr-defined]
    _PATCH_DEPTH += 1


def _uninstall_wait_patches(recorder: WaitRecorder) -> None:
    global _PATCH_DEPTH
    if recorder._closed:
        return  # run_threads took it down already, after a hang
    recorder._closed = True
    for thread in list(recorder._threads):
        recorder._release_thread_locked(thread)
    recorder._threads.clear()
    recorder._previous.clear()
    _PATCH_DEPTH -= 1
    if _PATCH_DEPTH == 0:
        for mod_dict, attr, real, wrap in reversed(_REPLACED_GLOBALS):
            if mod_dict.get(attr) is wrap:
                mod_dict[attr] = real
        _REPLACED_GLOBALS.clear()
        for mod_dict in _trusted_router_dicts():
            for attr, value in list(mod_dict.items()):
                pair = _WRAP_TO_REAL.get(id(value))
                if pair is not None and value is pair[0]:
                    mod_dict[attr] = pair[1]
        time.sleep = _REAL_SLEEP
        time.monotonic = _REAL_MONOTONIC
        time.perf_counter = _REAL_PERF_COUNTER
        threading.Condition.wait = _REAL_COND_WAIT  # type: ignore[method-assign]
        threading.Thread.join = _REAL_THREAD_JOIN  # type: ignore[method-assign]
        queue.time = _REAL_MONOTONIC  # type: ignore[attr-defined]
        threading._time = _REAL_MONOTONIC  # type: ignore[attr-defined]


@contextmanager
def _record_waits(
    threads: Iterable[threading.Thread] | None = None,
    *,
    clock: FakeClock | None = None,
    is_loop: bool = False,
) -> Iterator[WaitRecorder]:
    recorder = WaitRecorder(clock if clock is not None else FakeClock(), _is_loop=is_loop)
    current = threading.current_thread()
    initial = (current,) if threads is None else tuple(threads)
    installed = False
    try:
        with _PATCH_LOCK:
            previous: dict[threading.Thread, WaitRecorder] = {}
            for thread in initial:
                existing = _ACTIVE_WAITS.get(thread)
                if existing is not None:
                    if existing._is_loop and not is_loop and thread is current:
                        previous[thread] = existing
                    else:
                        raise AssertionError("thread is already watched")
            _install_wait_patches()
            installed = True
            for thread, prev in previous.items():
                recorder._previous[thread] = prev
                if clock is None:
                    recorder.clock = prev.clock
                elif prev.clock is not recorder.clock:
                    recorder._extra_clocks.add(prev.clock)
            for thread in initial:
                _ACTIVE_WAITS[thread] = recorder
                recorder._threads.add(thread)
        yield recorder
    finally:
        with _PATCH_LOCK:
            if installed:
                _uninstall_wait_patches(recorder)
            else:
                recorder._closed = True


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
    with _record_waits(threads=threads, clock=clock) as recorder:
        yield recorder


def freeze_spanner_clock(
    monkeypatch: Any,
    *,
    clock: FakeClock | None = None,
    freeze_drain: bool = False,
) -> FakeClock:
    """Keep storage_gcp_io (and optionally settle_outbox_drain._monotonic) on one
    FakeClock across setup and worker threads.

    storage_gcp_async_admission builds the deadlines storage_gcp_io checks
    (started + its read deadline), so its module clock is the same FakeClock:
    a deadline from the machine's monotonic clock checked against the frozen
    one would be long past on a machine booted less than its start ago.
    Its wall clock (time.time) stays the machine's. A copy of that module
    run beside it (a frozen fixture) is given the module's `time` as well.

    On a thread watched by record_waits(), reads and sleeps delegate to that
    recorder's clock so timed waits stay recorded. Elsewhere a test's own patch
    of the time module applies here as it does to the rest of the application:
    its clock is read, and its sleep() is told of each one.
    """
    from trusted_router import storage_gcp_io

    frozen = clock if clock is not None else FakeClock()
    monkeypatch.setattr(sys.modules[__name__], "_FROZEN_SPANNER_CLOCK", frozen)

    def monotonic() -> float:
        recorder = _current_recorder()
        if recorder is None and time.monotonic not in (_REAL_MONOTONIC, _wrap_monotonic):
            return time.monotonic()
        return recorder.clock.monotonic() if recorder is not None else frozen.monotonic()

    def perf_counter() -> float:
        recorder = _current_recorder()
        if recorder is None and time.perf_counter not in (_REAL_PERF_COUNTER, _wrap_perf_counter):
            return time.perf_counter()
        return recorder.clock.perf_counter() if recorder is not None else frozen.perf_counter()

    def sleep(seconds: float) -> None:
        recorder = _current_recorder()
        if recorder is not None:
            recorder._on_sleep(seconds)
            return
        began = metered_waits.mark()
        if time.sleep not in (_REAL_SLEEP, _wrap_sleep):
            time.sleep(seconds)
        frozen.sleep(seconds, left=seconds - metered_waits.spent_since(began))

    monkeypatch.setattr(
        storage_gcp_io,
        "time",
        SimpleNamespace(monotonic=monotonic, perf_counter=perf_counter, sleep=sleep),
    )
    from trusted_router import storage_gcp_async_admission

    monkeypatch.setattr(
        storage_gcp_async_admission,
        "time",
        # time.time is looked up at each call, so a test's own patch of it
        # applies here too.
        SimpleNamespace(monotonic=monotonic, perf_counter=perf_counter, sleep=sleep, time=lambda: time.time()),
    )
    if freeze_drain:
        from trusted_router.services import settle_outbox_drain

        monkeypatch.setattr(settle_outbox_drain, "_monotonic", monotonic)
    return frozen


def _wrap_anyio_start(self: Any) -> None:
    loop = getattr(self, "loop", None)
    with _ANYIO_LOCK:
        owner = _ANYIO_LOOPS.get(loop) if loop is not None else None
        if owner is not None:
            owner._anyio_workers.add(self)
            recorder = owner._worker_recorder
            if recorder is not None:
                recorder.watch(self)
    if _ANYIO_START_OWNED:
        assert _REAL_ANYIO_START is not None
        _REAL_ANYIO_START(self)
    else:
        # Inherited: Thread.start as it is now, which a family may have
        # wrapped since the first loop.
        threading.Thread.start(self)


def _register_anyio_loop(loop: FakeTimeLoop) -> None:
    global _ANYIO_MODULE, _REAL_ANYIO_START, _ANYIO_START_OWNED
    module = _ANYIO_MODULE
    if module is None:
        module = importlib.import_module("anyio._backends._asyncio")
    with _ANYIO_LOCK:
        if not _ANYIO_LOOPS:
            _ANYIO_MODULE = module
            current = module.WorkerThread.start
            assert current is not _wrap_anyio_start, "WorkerThread.start is still patched"
            if _REAL_ANYIO_START is None:
                _REAL_ANYIO_START = current
            _ANYIO_START_OWNED = "start" in module.WorkerThread.__dict__
            module.WorkerThread.start = _wrap_anyio_start
        _ANYIO_LOOPS[loop] = loop


def _unregister_anyio_loop(loop: FakeTimeLoop) -> list[Any]:
    with _ANYIO_LOCK:
        owner = _ANYIO_LOOPS.pop(loop, None)
        workers = list(owner._anyio_workers) if owner is not None else []
        if owner is not None:
            owner._anyio_workers.clear()
            owner._worker_recorder = None
        if not _ANYIO_LOOPS and _ANYIO_MODULE is not None:
            worker_class = _ANYIO_MODULE.WorkerThread
            if worker_class.__dict__.get("start") is _wrap_anyio_start:
                if _ANYIO_START_OWNED:
                    worker_class.start = _REAL_ANYIO_START
                else:
                    del worker_class.start
        return workers


class FakeTimeLoop(asyncio.SelectorEventLoop):
    """An event loop whose time stands still while anything is ready to run,
    and then is the next timer's: asyncio.run(main(), loop_factory=FakeTimeLoop).
    The loop thread is watched while running so blocking timed waits also move
    loop.time(), and its timers move the test's other clocks. With no timer left it waits for another thread to call it; not
    for code that waits for a thread under a timeout, which would end at once."""

    spends_its_own_time = True

    def __init__(self) -> None:
        super().__init__()
        self._clock = FakeClock(1000.375)
        self._clock_lock = threading.Lock()
        self._post_seq = 0
        self._anyio_workers: set[Any] = set()
        self._executor_workers: set[threading.Thread] = set()
        self._worker_recorder: WaitRecorder | None = None
        _register_anyio_loop(self)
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
                    self._clock.spend(timeout)
            return ready

        selector.select = skip

    def run_forever(self) -> None:
        thread = threading.current_thread()
        with _PATCH_LOCK:
            existing = _ACTIVE_WAITS.get(thread)
        if existing is not None:
            added = existing.clock is not self._clock
            if added:
                with existing._lock:
                    existing._extra_clocks.add(self._clock)
            try:
                super().run_forever()
            finally:
                if added:
                    with existing._lock:
                        existing._extra_clocks.discard(self._clock)
            return
        with _record_waits(clock=self._clock, is_loop=True):
            super().run_forever()

    @contextmanager
    def watch_workers(self, recorder: WaitRecorder) -> Iterator[set[Any]]:
        """Watch, from its start, every worker thread of this loop: AnyIO's
        (run_in_threadpool) and the default executor's (asyncio.to_thread)."""
        with _ANYIO_LOCK:
            self._worker_recorder = recorder
            existing = list(self._anyio_workers)
            for worker in existing:
                recorder.watch(worker)
        try:
            with self._watched_executor(recorder):
                yield self._anyio_workers
        finally:
            with _ANYIO_LOCK:
                if self._worker_recorder is recorder:
                    self._worker_recorder = None

    @contextmanager
    def _watched_executor(self, recorder: WaitRecorder) -> Iterator[None]:
        def started() -> None:
            with _ANYIO_LOCK:
                self._executor_workers.add(threading.current_thread())
            recorder.watch(threading.current_thread())

        executor = concurrent.futures.ThreadPoolExecutor(initializer=started)
        self.set_default_executor(executor)
        try:
            yield
        finally:
            executor.shutdown(wait=True)
            self._default_executor = None

    @contextmanager
    def watch_executor(self) -> Iterator[WaitRecorder]:
        """Give the loop a default executor whose threads are watched from
        their start on the loop's own clock, so a timed wait in one (a sleep
        before the work, say) moves loop.time() as one on the loop would.
        Afterwards the loop makes itself an executor when it next needs one,
        as a new loop does."""
        with _record_waits(threads=(), clock=self._clock) as recorder, self._watched_executor(recorder):
            yield recorder

    def owns_worker(self, thread: threading.Thread) -> bool:
        with _ANYIO_LOCK:
            return thread in self._anyio_workers or thread in self._executor_workers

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

    def close(self) -> None:
        workers = _unregister_anyio_loop(self)
        try:
            for worker in workers:
                if worker.is_alive() and not getattr(worker, "stopping", False):
                    worker.stop()
                if worker.ident is not None:
                    _REAL_THREAD_JOIN(worker, GUARD)
                assert not worker.is_alive(), "AnyIO worker thread did not exit"
        finally:
            super().close()

    def time(self) -> float:
        return self._clock.monotonic()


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
                if not block:
                    raise queue.Empty
                self.idle.set()
                if self._closed:
                    raise queue.Empty
                if self._expired:
                    self._expired -= 1
                    raise queue.Empty
                assert _REAL_COND_WAIT(self.not_empty, GUARD)
            item = self._get()
            self.not_full.notify()
            return item


def _parse_acquire_args(blocking: bool = True, timeout: float = -1) -> tuple[bool, float]:
    return bool(blocking), float(timeout)


class WatchingLock:
    """A lock that records timeouts and tells of each caller that waits for it."""

    def __init__(self, inner: Any, on_contend: Callable[[], object] | None = None) -> None:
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
        if self._on_contend is not None:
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


def timed_waits_so_far() -> float:
    """What the calling thread's recorder has recorded so far, in seconds: the
    bound a test keeps on getting this far. 0 on a thread nothing watches."""
    recorder = _ACTIVE_WAITS.get(threading.current_thread())
    if recorder is None:
        return 0.0
    with recorder._lock:
        return sum(recorder.waits)


_LATE_ANSWERS: list[str] = []


def take_late_answers() -> list[str]:
    """Each PatientEvent wait since the last call that production would have
    given up on, whatever the machine did."""
    late = list(_LATE_ANSWERS)
    del _LATE_ANSWERS[: len(late)]
    return late


class PatientEvent(threading.Event):
    """An event whose timed wait is for what always comes: it lasts until the
    event is set, so how long a busy machine takes to run the thread that sets
    it decides nothing. What that thread spent in timed waits since the event
    was made, past what the waiting one did, does: where it is all of the wait
    or more, the wait has run out, and the test is told
    (take_late_answers); where it is less, the waiting thread is later by it.
    On a thread a recorder watches it is as any other: the wait is recorded and
    spends the fake clock."""

    def __init__(self) -> None:
        super().__init__()
        self._made = metered_waits.mark()
        self._waits: list[metered_waits.Wait] = []

    def set(self) -> None:
        self._waits = metered_waits.waits_since(self._made)
        super().set()

    def wait(self, timeout: float | None = None) -> bool:
        patient = timeout is not None and timeout > 0 and _current_recorder() is None
        if not super().wait(GUARD if patient else timeout):
            return False
        if patient:
            assert timeout is not None
            spent = sum(wait.seconds for wait in self._waits) - metered_waits.spent_since(self._made)
            if spent >= timeout:
                _LATE_ANSWERS.append(f"{spent:g} s of a wait for {timeout:g} s")
                metered_waits.spend(timeout)
                return False
        metered_waits.catch_up(self._waits, self._made)
        return True


class PatientThreading:
    """The threading module, for a module under test, with PatientEvent."""

    Event = PatientEvent

    def __getattr__(self, name: str) -> Any:
        return getattr(threading, name)


class StillTime:
    """The time module, for a module under test, with a monotonic clock that
    stands still. Not at 0, where a time of it is also how long to wait for it."""

    @staticmethod
    def monotonic() -> float:
        return 100.53125

    def __getattr__(self, name: str) -> Any:
        return getattr(time, name)


@contextmanager
def unwatched() -> Iterator[None]:
    """A wait of the test's own (a rendezvous, a gate the test holds) on a
    watched thread: real, and not recorded."""
    depth = getattr(_UNWATCHED, "depth", 0)
    _UNWATCHED.depth = depth + 1
    try:
        yield
    finally:
        _UNWATCHED.depth = depth


class _Family:
    """The thread that opened it, each thread a member starts, and so on."""

    def __init__(self) -> None:
        self.members = {threading.current_thread()}

    def __contains__(self, thread: object) -> bool:
        with _FAMILY_LOCK:
            return thread in self.members


_FAMILY_LOCK = threading.Lock()
_FAMILIES: list[_Family] = []
# What Thread.start was when _family_start last took its place.
_BEFORE_FAMILY_START: Callable[[threading.Thread], None] = threading.Thread.start


def _family_start(self: threading.Thread) -> None:
    caller = threading.current_thread()
    with _FAMILY_LOCK:
        for family in _FAMILIES:
            if caller in family.members:
                family.members.add(self)
    _BEFORE_FAMILY_START(self)


@contextmanager
def thread_family() -> Iterator[_Family]:
    """Follow the calling thread's family while this is open. Families may
    nest or overlap: one wrapper of Thread.start serves them all, and goes
    with the last."""
    global _BEFORE_FAMILY_START
    family = _Family()
    with _FAMILY_LOCK:
        if threading.Thread.start is not _family_start:
            _BEFORE_FAMILY_START = threading.Thread.start
            threading.Thread.start = _family_start  # type: ignore[method-assign]
        _FAMILIES.append(family)
    try:
        yield family
    finally:
        with _FAMILY_LOCK:
            _FAMILIES.remove(family)
            if not _FAMILIES and threading.Thread.start is _family_start:
                threading.Thread.start = _BEFORE_FAMILY_START  # type: ignore[method-assign]


@contextmanager
def family_logs(handler: logging.Handler) -> Iterator[None]:
    """Keep on `handler` (caplog.handler) only the records the calling
    thread writes, or a thread it starts while this is open, or one those
    start, and so on: the threads taking part in what the test runs. A line
    from a thread another test left running is not the test's to judge, so
    read the records before this closes."""
    with thread_family() as family:

        def own(_record: logging.LogRecord) -> bool:
            return threading.current_thread() in family

        handler.addFilter(own)
        try:
            yield
        finally:
            handler.removeFilter(own)


@contextmanager
def family_failures() -> Iterator[list[BaseException]]:
    """Raise what ended a thread of the calling thread's family. A join says
    that a thread ended, not how: what it raised goes to threading.excepthook,
    which pytest only warns of. Join the threads before this closes."""
    failures: list[BaseException] = []
    with thread_family() as family:
        before = threading.excepthook

        def hook(args: Any) -> None:
            if args.thread is not None and args.thread in family:
                failures.append(args.exc_value)
            else:
                before(args)

        threading.excepthook = hook
        try:
            yield failures
        finally:
            threading.excepthook = before
    if failures:
        raise failures[0]


class StartBarrier(threading.Barrier):
    """A rendezvous for a test's workers, waited for up to GUARD whatever the
    caller asks. It is the test's wait, not the code's, so a worker's
    recorder neither counts it nor answers it at once."""

    def wait(self, timeout: float | None = None) -> int:
        with unwatched():
            return super().wait(GUARD)


class _ReadyBarrier(StartBarrier):
    """The fake database gives up after ten seconds, and its caller then
    commits with no race: here a slow one is waited for."""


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
    within: float,
    db: Any | None = None,
) -> None:
    """Run callables concurrently on daemon threads, join them in finally,
    verify all exited, and raise any failure on the calling thread. When db is
    given, synchronize their first commits with ready_barrier.

    Each worker runs under its own WaitRecorder, on a FakeClock started at
    freeze_spanner_clock's reading when that is on: a timed wait (sleep, a
    timed lock, condition or join) spends virtual time instead of real time,
    and a worker whose timed waits total more than ``within`` seconds fails,
    the bound a timed join of that worker used to keep."""
    errors: list[BaseException] = []
    recorders: list[WaitRecorder] = []
    errors_lock = threading.Lock()

    def run(fn: Callable[[], object]) -> None:
        try:
            frozen = _FROZEN_SPANNER_CLOCK
            clock = FakeClock(frozen.monotonic()) if frozen is not None else FakeClock()
            with record_waits(clock=clock) as recorder:
                with errors_lock:
                    recorders.append(recorder)
                fn()
            spent = sum(recorder.waits)
            assert spent <= within, f"a worker's timed waits took {spent:.3f}s of virtual time, over {within}s"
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
                _REAL_THREAD_JOIN(thread, GUARD)
        if any(thread.is_alive() for thread in threads):
            # This test fails of it. The next must not find its patches.
            with errors_lock, _PATCH_LOCK:
                for recorder in recorders:
                    _uninstall_wait_patches(recorder)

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
