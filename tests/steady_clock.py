"""time.monotonic for the test process, without the time the machine took away.

A busy CI runner stops the whole test process for seconds at a time. Production
code gives its work real limits (half a second for an enqueue, five for a
settle), so a stop at the wrong moment made it give up, and a test that was
about something else failed. Longer limits would not help: the stops have no
upper bound, and the limits are part of what production does.

So, in tests, a moment when nothing in the process ran does not count. A ticker
notes the time every TICK_SECONDS; whenever more than CAP_SECONDS pass without a
tick, the process was stopped, and the clock moves on by CAP_SECONDS only. Real
waits still count in full, because the ticker runs while other threads wait.

Every clock that measures how long something takes leaves out the same stops, so
their readings still compare. time.time is untouched. A test that wants a budget
to run out moves a clock of its own, as before; one that compares these clocks
with time.time or with another process runs under every_second_counts(). No test
may ask for a least duration either: a stop right after a short wait can hide
part of the wait too. How a lock or a socket was asked says how long it waits.

A wait on another thread (Event, Condition, Queue, Semaphore, Thread.join) ends
by this clock too. The machine counts a stop into such a wait: after one, the
thread that waited may run first, and gave up on another that only needed its
turn. It waits on for what is left. Not covered, because they are not written in
Python: Lock.acquire(timeout=...), and a socket's own timeout.

Importing this module installs it; tests/conftest.py does so before it imports
anything that reads a clock.
"""

from __future__ import annotations

import _thread
import builtins
import os
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from types import FunctionType
from typing import Any

SECOND = 1_000_000_000
TICK_SECONDS = 0.05
CAP_SECONDS = 0.25
_CAP = round(CAP_SECONDS * SECOND)
_NO_CAP = 1 << 62


class _Tick:
    """When the clock ticked, the stops left out by then, how long a gap counts
    in full from there, and the tick after it."""

    __slots__ = ("after", "cap", "left_out", "seen")

    def __init__(self, seen: int, left_out: int, cap: int) -> None:
        self.seen, self.left_out, self.cap = seen, left_out, cap
        self.after: dict[str, _Tick] = {}


class SteadyClock:
    """Nanoseconds of ``real``, less its stops.

    There is no lock: a thread stopped while it held one would hold up the
    clock. Whoever ticks adds to the end of the chain in one step
    (dict.setdefault), so a thread stopped at any point delays nobody.

    A reading may be up to its tick's cap after that tick, and the tick after
    it may still come from any moment since: by a thread stopped on its way, or
    behind the back of the one that reads. If that one has a smaller cap, the
    clock would go back. So a reading goes without a tick of its own only under
    the smallest cap there is, _CAP; under any other the next tick starts from
    it, and the clock never goes back."""

    def __init__(self, real: Callable[[], int]) -> None:
        self._real = real
        self._tick = _Tick(real(), 0, _CAP)

    def _last(self) -> _Tick:
        # The attribute may be behind: a thread stopped before it wrote it.
        tick = self._tick
        while tick.after:
            tick = tick.after["tick"]
        return tick

    def _add(self, last: _Tick, now: int, cap: int) -> _Tick | None:
        """The tick after LAST, unless another thread's got there first."""
        mine = _Tick(now, last.left_out + max(0, now - last.seen - last.cap), cap)
        self._tick = after = last.after.setdefault("tick", mine)
        return mine if after is mine else None

    def _read(self) -> tuple[int, int]:
        """The real clock, and how much of it is left out."""
        while True:
            last = self._last()  # before the real clock
            now = self._real()
            if now - last.seen <= last.cap == _CAP:
                return now, last.left_out
            # Whoever reads first after a stop ends it there. Until the ticker
            # runs, the clock would stand still, and what one measured would
            # take no time.
            if mine := self._add(last, now, last.cap):
                return now, mine.left_out

    def now(self) -> int:
        now, left_out = self._read()
        return now - left_out

    def left_out(self) -> int:
        """How far this clock is behind the real one: the stops so far."""
        return self._read()[1]

    def tick(self, cap: int | None = None) -> None:
        assert cap is None or cap >= _CAP, "a smaller cap could turn the clock back"
        while True:
            last = self._last()
            if self._add(last, self._real(), last.cap if cap is None else cap):
                return

    def wait(self, wait: Callable[[float], bool], seconds: float) -> bool:
        """WAIT(seconds) and, if the machine stopped meanwhile, on for the rest."""
        end = self.now() + round(seconds * SECOND)
        while not wait(seconds):
            seconds = (end - self.now()) / SECOND
            if seconds <= 0:
                return False
        return True

    @contextmanager
    def every_second_counts(self) -> Iterator[None]:
        self.tick(_NO_CAP)
        try:
            yield
        finally:
            self.tick(_CAP)


class _Waiter:
    """The lock that a thread waits on in Condition.wait."""

    def __init__(self, clock: SteadyClock, lock: Any) -> None:
        self._clock, self._lock = clock, lock
        self.release = lock.release

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        if timeout <= 0:
            return self._lock.acquire(blocking, timeout)
        return self._clock.wait(lambda seconds: self._lock.acquire(True, seconds), timeout)


def condition_wait(clock: SteadyClock, new_lock: Callable[[], Any]) -> Callable[..., bool]:
    """Condition.wait, waiting on such a lock. It has to be in there: whoever
    calls it again after it gave up has missed the notification in between."""
    wait = _condition_wait
    names = {"__builtins__": builtins, "_allocate_lock": lambda: _Waiter(clock, new_lock())}
    return FunctionType(wait.__code__, names, wait.__name__, wait.__defaults__)


def thread_join(clock: SteadyClock, join: Callable[..., None]) -> Callable[..., None]:
    def patient_join(self: threading.Thread, timeout: float | None = None) -> None:
        if timeout is None or timeout <= 0:
            return join(self, timeout)

        def ended(seconds: float) -> bool:
            join(self, seconds)
            return not self.is_alive()

        clock.wait(ended, timeout)
        return None

    return patient_join


def _offset(other: Callable[[], int], monotonic_ns: Callable[[], int]) -> int:
    """How far `other` is ahead. Of many looks the shortest counts: a stop in
    the middle of one would stay in the offset for good."""
    looks = []
    for _ in range(100):
        before, there, after = monotonic_ns(), other(), monotonic_ns()
        looks.append((after - before, there - before))
    return min(looks)[1]


def clocks(clock: SteadyClock) -> dict[str, Callable[..., float]]:
    """The functions of the time module that measure how long something takes."""
    clock_gettime, clock_gettime_ns = time.clock_gettime, time.clock_gettime_ns
    # Linux and macOS read time.monotonic and time.perf_counter off one clock.
    # The others differ from it by where they start; a suspended machine, which
    # only some of them count, is one more stop.
    offsets = {number: _offset(lambda number=number: clock_gettime_ns(number), time.monotonic_ns)
               for name in ("CLOCK_MONOTONIC", "CLOCK_BOOTTIME")
               if (number := getattr(time, name, None)) is not None}
    return {
        "monotonic": lambda: clock.now() / SECOND,
        "monotonic_ns": lambda: clock.now(),
        "perf_counter": lambda: clock.now() / SECOND,
        "perf_counter_ns": lambda: clock.now(),
        "clock_gettime": lambda number: ((clock.now() + offsets[number]) / SECOND if number in offsets
                                         else clock_gettime(number)),
        "clock_gettime_ns": lambda number: (clock.now() + offsets[number] if number in offsets
                                            else clock_gettime_ns(number)),
    }


def _keep_ticking(sleep: Callable[[float], None]) -> None:
    while True:
        sleep(TICK_SECONDS)
        _clock.tick()


def _start_ticking() -> None:
    # Not a threading.Thread: tests count those, and look for ones left behind.
    _thread.start_new_thread(_keep_ticking, (_sleep,))


def _tick_in_a_forked_child() -> None:
    # Only the forking thread lives on there, and it is not the ticker.
    _clock.tick()
    _start_ticking()


_sleep = time.sleep
_clock = SteadyClock(time.monotonic_ns)
_condition_wait = threading.Condition.wait
_native = {getattr(time, _name): _read for _name, _read in clocks(_clock).items()}
# Some modules, threading and queue among them, already took one by its name.
for _module in list(sys.modules.values()):
    for _name, _value in list(getattr(_module, "__dict__", {}).items()):
        if type(_value) is type(_sleep) and _value in _native:
            setattr(_module, _name, _native[_value])
threading.Condition.wait = condition_wait(_clock, _thread.allocate_lock)  # type: ignore[method-assign, assignment]
threading.Thread.join = thread_join(_clock, threading.Thread.join)  # type: ignore[method-assign]
monotonic = time.monotonic
every_second_counts = _clock.every_second_counts
_start_ticking()
os.register_at_fork(after_in_child=_tick_in_a_forked_child)


def left_out() -> float:
    """What to take off another process's time.monotonic() to compare it here."""
    return _clock.left_out() / SECOND
