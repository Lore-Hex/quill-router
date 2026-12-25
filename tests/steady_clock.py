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

Importing this module installs it; tests/conftest.py does so before it imports
anything that reads a clock.
"""

from __future__ import annotations

import _thread
import os
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager

SECOND = 1_000_000_000
TICK_SECONDS = 0.05
CAP_SECONDS = 0.25
_CAP = round(CAP_SECONDS * SECOND)
_NO_CAP = 1 << 62


class SteadyClock:
    """Nanoseconds of ``real``, less its stops."""

    def __init__(self, real: Callable[[], int]) -> None:
        self._real = real
        self._writing = _thread.allocate_lock()
        # The last tick, the stops left out by then, and how long a gap counts
        # in full. One tuple, replaced whole: a reader never sees half of a
        # tick. It has to be read before the real clock.
        self._tick = (real(), 0, _CAP)

    def now(self) -> int:
        seen, left_out, cap = tick = self._tick
        now = self._real()
        stopped = now - seen - cap
        if stopped <= 0:
            return now - left_out
        # Whoever reads first after a stop ends it there. Until the ticker runs,
        # the clock would stand still, and what one measured would take no time.
        if self._writing.acquire(False):
            try:
                if self._tick is tick:
                    self._tick = (now, left_out + stopped, cap)
            finally:
                self._writing.release()
        return now - left_out - stopped

    def left_out(self) -> int:
        """How far this clock is behind the real one: the stops so far."""
        seen, left_out, cap = self._tick
        return left_out + max(0, self._real() - seen - cap)

    def tick(self, cap: int | None = None) -> None:
        with self._writing:
            seen, left_out, old = self._tick
            now = self._real()
            self._tick = (now, left_out + max(0, now - seen - old), old if cap is None else cap)

    @contextmanager
    def every_second_counts(self) -> Iterator[None]:
        self.tick(_NO_CAP)
        try:
            yield
        finally:
            self.tick(_CAP)

    def after_fork(self) -> None:
        self._writing = _thread.allocate_lock()
        self.tick()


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
    _clock.after_fork()
    _start_ticking()


_sleep = time.sleep
_clock = SteadyClock(time.monotonic_ns)
for _name, _read in clocks(_clock).items():
    setattr(time, _name, _read)
monotonic = time.monotonic
every_second_counts = _clock.every_second_counts
_start_ticking()
os.register_at_fork(after_in_child=_tick_in_a_forked_child)


def left_out() -> float:
    """What to take off another process's time.monotonic() to compare it here."""
    return _clock.left_out() / SECOND
