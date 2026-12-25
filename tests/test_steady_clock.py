"""The test process's clock leaves out the time when nothing in it ran."""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests import steady_clock
from tests.patience import HANG
from tests.steady_clock import CAP_SECONDS, SECOND, TICK_SECONDS, SteadyClock, _offset, clocks
from trusted_router import serve, storage_gcp_io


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


def test_a_reading_inside_a_tick_does_not_wait_for_it() -> None:
    # A signal handler or a finalizer may run there, in the ticking thread.
    machine = Machine()
    clock = SteadyClock(machine)
    started = clock.now()
    machine.passes(7)
    with clock._writing:
        assert clock.now() - started == CAP_SECONDS * SECOND
    assert clock.now() - started == CAP_SECONDS * SECOND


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


FORKED = """
import os, time
from tests import steady_clock

child = os.fork()
if child == 0:
    started = time.monotonic()
    for _ in range(20):
        time.sleep(steady_clock.TICK_SECONDS)
    # Without a ticker it would have stood still after CAP_SECONDS.
    os._exit(0 if time.monotonic() - started > 2 * steady_clock.CAP_SECONDS else 1)
assert os.waitpid(child, 0)[1] == 0
"""


def test_a_forked_child_keeps_a_clock_that_moves() -> None:
    root = Path(__file__).resolve().parents[1]
    subprocess.run(  # noqa: S603 - this interpreter and a fixed script
        [sys.executable, "-c", FORKED], cwd=root, check=True, timeout=HANG)


def test_the_suite_and_production_read_it() -> None:
    assert time.monotonic is steady_clock.monotonic
    assert storage_gcp_io.time.monotonic is steady_clock.monotonic
    assert serve.monotonic is steady_clock.monotonic
