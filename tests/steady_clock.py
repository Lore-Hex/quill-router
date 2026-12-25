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

Importing this module installs it; tests/conftest.py does so before it imports
anything that reads a clock.
time.time is untouched. A test that wants a budget to run out moves a clock of
its own, as before.
"""

from __future__ import annotations

import _thread
import time
from collections.abc import Callable

TICK_SECONDS = 0.05
CAP_SECONDS = 0.25


class SteadyClock:
    def __init__(self, real: Callable[[], float]) -> None:
        self._real = real
        now = real()
        # When the last tick was, by the real clock and by this one. One tuple,
        # replaced whole: a reader never sees half of a tick.
        self._tick = (now, now)

    def now(self) -> float:
        seen, steady = self._tick
        return steady + min(self._real() - seen, CAP_SECONDS)

    def tick(self) -> None:
        now = self._real()
        seen, steady = self._tick
        self._tick = (now, steady + min(now - seen, CAP_SECONDS))


_monotonic = SteadyClock(time.monotonic)
_perf_counter = SteadyClock(time.perf_counter)
_clocks = [_monotonic, _perf_counter]
# Some budgets run on the clock that also counts a suspended machine. It has to
# lose the same stops, or it runs ahead of time.monotonic.
_BOOTTIME = getattr(time, "CLOCK_BOOTTIME", None)
_clock_gettime = time.clock_gettime
if _BOOTTIME is not None:
    _boottime = SteadyClock(lambda: _clock_gettime(_BOOTTIME))
    _clocks.append(_boottime)


def monotonic() -> float:
    return _monotonic.now()


def perf_counter() -> float:
    return _perf_counter.now()


def clock_gettime(clock: int) -> float:
    return _boottime.now() if clock == _BOOTTIME else _clock_gettime(clock)


def _keep_ticking(sleep: Callable[[float], None]) -> None:
    while True:
        sleep(TICK_SECONDS)
        for clock in _clocks:
            clock.tick()


time.monotonic = monotonic
time.perf_counter = perf_counter
time.clock_gettime = clock_gettime
# Not a threading.Thread: tests count those, and look for ones left behind.
_thread.start_new_thread(_keep_ticking, (time.sleep,))
