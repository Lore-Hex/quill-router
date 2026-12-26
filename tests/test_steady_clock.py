"""The test process's clock leaves out the time when nothing in it ran."""

from __future__ import annotations

import queue
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from tests import steady_clock
from tests.patience import HANG, HOLD
from tests.steady_clock import (
    CAP_SECONDS,
    SECOND,
    TICK_SECONDS,
    SteadyClock,
    _offset,
    clocks,
    condition_wait,
    thread_join,
)
from trusted_router import serve, storage_gcp_io

# How long one waits below, on the machine's clock; and for what never comes, where
# any time will do.
ASKED, NEVER = 2.0, 0.01


class Machine:
    now = 1000 * SECOND

    def __call__(self) -> int:
        return self.now

    def passes(self, seconds: float) -> None:
        self.now += round(seconds * SECOND)


def run(machine: Machine, clock: SteadyClock, seconds: float) -> None:
    """The process runs, or waits, for SECONDS: the ticker keeps ticking."""
    for _ in range(round(seconds / TICK_SECONDS)):
        machine.passes(TICK_SECONDS)
        clock.tick()


def test_time_that_passes_while_the_process_runs_counts_in_full() -> None:
    machine = Machine()
    clock = SteadyClock(machine)
    started = clock.now()
    run(machine, clock, 30.0)
    assert clock.now() - started == 30 * SECOND


@pytest.mark.parametrize("read_before_the_tick", [True, False])
def test_a_stop_of_any_length_costs_at_most_the_cap(read_before_the_tick: bool) -> None:
    machine = Machine()
    clock = SteadyClock(machine)
    started = clock.now()
    run(machine, clock, 1.0)
    machine.passes(3600)
    # Whichever thread the machine resumes first.
    if read_before_the_tick:
        assert clock.now() - started == (1 + CAP_SECONDS) * SECOND
    clock.tick()
    assert clock.now() - started == (1 + CAP_SECONDS) * SECOND
    run(machine, clock, 1.0)
    assert clock.now() - started == (2 + CAP_SECONDS) * SECOND


def test_time_goes_on_after_a_stop_before_the_ticker_runs() -> None:
    machine = Machine()
    clock = SteadyClock(machine)
    machine.passes(7)
    started = clock.now()
    machine.passes(0.001)
    assert clock.now() - started == 0.001 * SECOND
    clock.tick()
    machine.passes(0.1)
    assert clock.now() - started == 0.101 * SECOND
    assert clock.left_out() == (7 - CAP_SECONDS) * SECOND


@pytest.mark.parametrize("cap", [None, 3 * SECOND])
def test_a_thread_stopped_halfway_through_a_tick_holds_nobody_up(cap: int | None) -> None:
    # It has read the time, and the machine stops. Another thread goes on first;
    # it could also be a signal handler in the same one.
    machine, meanwhile = Machine(), []

    def read() -> int:
        now = machine()
        if ticking and not meanwhile:
            meanwhile.append(None)
            machine.passes(7)
            for _ in range(3):
                machine.passes(0.001)
                meanwhile.append(clock.now() - started)
        return now

    ticking = False
    clock = SteadyClock(read)
    started = clock.now()
    ticking = True
    clock.tick(cap)
    assert meanwhile[1:] == [CAP_SECONDS * SECOND + step * SECOND // 1000 for step in (0, 1, 2)]
    assert clock.now() - started == meanwhile[-1]
    # The tick was not lost: from here on a gap counts for as long as it said.
    machine.passes(2)
    assert clock.now() - started == meanwhile[-1] + (cap and 2 * SECOND or CAP_SECONDS * SECOND)


@pytest.mark.parametrize("answers", [True, False])
def test_a_wait_goes_on_for_what_a_stop_took_of_it(answers: bool) -> None:
    machine, asked = Machine(), []
    clock = SteadyClock(machine)

    def wait(seconds: float) -> bool:
        asked.append(seconds)
        if len(asked) == 1:
            machine.passes(7)  # past the time of the wait, which so ends
            return False
        if not answers:
            run(machine, clock, seconds)
        return answers

    assert clock.wait(wait, ASKED) is answers
    assert asked == [ASKED, ASKED - CAP_SECONDS]


def test_an_event_set_after_a_stop_is_seen() -> None:
    machine, asked = Machine(), []
    clock = SteadyClock(machine)

    class StoppedLock:
        def __init__(self) -> None:
            self.lock = threading.Lock()
            self.release = self.lock.release

        def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
            if timeout > 0:
                asked.append(timeout)
                if len(asked) == 1:
                    machine.passes(7)
                    return False
                event.set()  # the other thread had its turn
            return self.lock.acquire(blocking, timeout)

    class Condition(threading.Condition):
        wait = condition_wait(clock, StoppedLock)

    event = threading.Event()
    event._cond = Condition(threading.Lock())
    assert event.wait(ASKED)
    assert asked == [ASKED, ASKED - CAP_SECONDS]


def test_a_thread_that_ends_after_a_stop_was_joined() -> None:
    machine, asked = Machine(), []
    clock = SteadyClock(machine)
    release = threading.Event()

    def join(thread: threading.Thread, timeout: float | None) -> None:
        asked.append(timeout)
        if len(asked) == 1:
            machine.passes(7)
        else:
            release.set()
            native_join(thread)

    thread = threading.Thread(target=release.wait, args=(HANG,))
    native_join = threading.Thread.join
    thread.start()
    thread_join(clock, join)(thread, ASKED)
    assert not thread.is_alive()
    assert asked == [ASKED, ASKED - CAP_SECONDS]


def test_waits_that_do_not_end_or_do_not_begin() -> None:
    assert not threading.Event().wait(NEVER)
    assert not threading.Event().wait(0)
    condition = threading.Condition()
    with pytest.raises(RuntimeError, match="un-acquired lock"):
        condition.wait(NEVER)
    with pytest.raises(queue.Empty):
        queue.Queue().get(timeout=NEVER)
    assert not threading.Semaphore(0).acquire(timeout=NEVER)
    with pytest.raises(RuntimeError, match="cannot join"):
        threading.current_thread().join(NEVER)


def test_the_clock_never_goes_back() -> None:
    machine = Machine()
    clock = SteadyClock(machine)
    readings = [clock.now()]
    for step in (0.01, 0.2, 0.05, 0.3, 7.0, 0.0, 0.04):
        machine.passes(step)
        readings.append(clock.now())
        clock.tick()
        readings.append(clock.now())
    assert readings == sorted(readings)


def test_every_clock_leaves_out_the_same_stops() -> None:
    # One reads a start on one clock and an end on another.
    machine = Machine()
    clock = SteadyClock(machine)
    read = clocks(clock)
    numbers = [getattr(time, name) for name in ("CLOCK_MONOTONIC", "CLOCK_BOOTTIME") if hasattr(time, name)]

    def readings() -> list[int]:
        return [read["monotonic_ns"](), read["perf_counter_ns"](),
                round(read["monotonic"]() * SECOND), round(read["perf_counter"]() * SECOND),
                *(read["clock_gettime_ns"](number) for number in numbers)]

    before = readings()
    machine.passes(7)
    clock.tick()
    machine.passes(0.1)
    after = readings()
    assert after[:2] == [before[0] + round((CAP_SECONDS + 0.1) * SECOND)] * 2
    assert [b - a for a, b in zip(before, after, strict=True)] == pytest.approx(
        [(CAP_SECONDS + 0.1) * SECOND] * len(after), abs=1000)
    assert read["clock_gettime"](time.CLOCK_REALTIME) > 1_700_000_000


@pytest.mark.parametrize("stopped", [0, 1, 150, 299])
def test_a_stop_while_two_clocks_are_compared_does_not_stay_in_them(stopped: int) -> None:
    # Before, between or after the two readings, in any of the hundred looks.
    machine, looks = Machine(), iter(range(300))

    def reading(ahead: int) -> int:
        if next(looks) == stopped:
            machine.passes(7)
        machine.now += 50
        return machine.now + ahead

    assert _offset(lambda: reading(9 * SECOND), lambda: reading(0)) == pytest.approx(9 * SECOND, abs=100)
    assert next(looks, None) is None


def test_a_stop_counts_where_a_test_says_that_every_second_does() -> None:
    machine = Machine()
    clock = SteadyClock(machine)
    machine.passes(7)
    started, behind = clock.now(), clock.left_out()
    with clock.every_second_counts():
        machine.passes(7)
        assert clock.now() - started == 7 * SECOND
        clock.tick()
        machine.passes(7)
        assert clock.now() - started == 14 * SECOND
        assert clock.left_out() == behind == (7 - CAP_SECONDS) * SECOND
        assert machine.now - clock.left_out() == clock.now()
    machine.passes(7)
    assert clock.now() - started == (14 + CAP_SECONDS) * SECOND


@pytest.mark.parametrize("stopped", ["before it looked at the machine's clock", "after it looked"])
@pytest.mark.parametrize("who", ["the one that reads", "the one that restores the cap"])
@pytest.mark.parametrize("cap", [3 * SECOND, None])
def test_the_clock_never_goes_back_when_the_cap_returns(cap: int | None, who: str, stopped: str) -> None:
    # One thread is stopped on its way, before or after its look at the
    # machine's clock, and the other gets all of its work done meanwhile.
    readings: list[int] = []
    meanwhile: list[Callable[[], None]] = []

    class Interrupted(Machine):
        def __call__(self) -> int:
            looked = self.now
            if meanwhile:
                meanwhile.pop()()
            return looked if stopped == "after it looked" else self.now

    machine = Interrupted()
    clock = SteadyClock(machine)
    every_second_counts = clock.every_second_counts()

    def read() -> None:
        readings.append(clock.now())

    def restore() -> None:
        every_second_counts.__exit__(None, None, None)

    def passes_meanwhile() -> None:
        machine.passes(7 if cap is None else 2)  # within the cap

    def other() -> None:
        if who == "the one that reads":
            restore()
            passes_meanwhile()
        else:
            passes_meanwhile()
            read()

    every_second_counts.__enter__()
    if cap is not None:
        clock.tick(cap)
    machine.passes(1)
    read()
    meanwhile.append(other)
    if who == "the one that reads":
        read()
    else:
        restore()
    assert not meanwhile
    read()
    machine.passes(0.1)
    read()
    assert len(readings) == 4
    assert readings == sorted(readings)
    # The cap is back, whoever was stopped.
    machine.passes(7)
    read()
    assert readings[-1] - readings[-2] <= CAP_SECONDS * SECOND


# The ticker is a thread, and only the thread that forks lives on in the child.
# Native waits: the steady clock may stand still there.
FORKED = f"""
import _thread, os
from tests import steady_clock

child = os.fork()
if child == 0:
    tickers, ticked, tick = [], _thread.allocate_lock(), steady_clock._clock.tick
    ticked.acquire()

    def counted():
        tick()
        tickers.append(_thread.get_ident())
        if len(tickers) == 3:
            ticked.release()

    steady_clock._clock.tick = counted
    os._exit(0 if ticked.acquire(True, {HANG}) and _thread.get_ident() not in tickers else 1)
assert os.waitpid(child, 0)[1] == 0
"""


def test_a_forked_child_keeps_a_clock_that_moves() -> None:
    root = Path(__file__).resolve().parents[1]
    subprocess.run(  # noqa: S603 - this interpreter and a fixed script
        [sys.executable, "-c", FORKED], cwd=root, check=True, timeout=HOLD)


def test_the_suite_and_production_read_it() -> None:
    assert time.monotonic is steady_clock.monotonic
    assert time.monotonic.__module__ == steady_clock.__name__
    assert threading._time is queue.time is subprocess._time is steady_clock.monotonic  # type: ignore[attr-defined]
    assert storage_gcp_io.time.monotonic is steady_clock.monotonic
    assert serve.monotonic is steady_clock.monotonic
