"""The test process's clock leaves out the time when nothing in it ran."""

from __future__ import annotations

import time

import pytest

from tests import steady_clock
from tests.steady_clock import CAP_SECONDS, TICK_SECONDS, SteadyClock
from trusted_router import serve, storage_gcp_io


class Machine:
    now = 1000.0

    def __call__(self) -> float:
        return self.now


def run(machine: Machine, clock: SteadyClock, seconds: float) -> None:
    """The process runs, or waits, for SECONDS: the ticker keeps ticking."""
    for _ in range(round(seconds / TICK_SECONDS)):
        machine.now += TICK_SECONDS
        clock.tick()


def test_time_that_passes_while_the_process_runs_counts_in_full() -> None:
    machine = Machine()
    clock = SteadyClock(machine)
    started = clock.now()
    run(machine, clock, 30.0)
    assert clock.now() - started == pytest.approx(30.0)


@pytest.mark.parametrize("read_before_the_tick", [True, False])
def test_a_stop_of_any_length_costs_at_most_the_cap(read_before_the_tick: bool) -> None:
    machine = Machine()
    clock = SteadyClock(machine)
    started = clock.now()
    run(machine, clock, 1.0)
    machine.now += 3600.0
    # Whichever thread the machine resumes first.
    if read_before_the_tick:
        assert clock.now() - started == pytest.approx(1.0 + CAP_SECONDS)
    clock.tick()
    assert clock.now() - started == pytest.approx(1.0 + CAP_SECONDS)
    run(machine, clock, 1.0)
    assert clock.now() - started == pytest.approx(2.0 + CAP_SECONDS)


def test_the_clock_never_goes_back() -> None:
    machine = Machine()
    clock = SteadyClock(machine)
    readings = [clock.now()]
    for step in (0.01, 0.2, 0.05, 0.3, 7.0, 0.0, 0.04):
        machine.now += step
        readings.append(clock.now())
        clock.tick()
        readings.append(clock.now())
    assert readings == sorted(readings)


def test_the_suite_and_production_read_it() -> None:
    assert time.monotonic is steady_clock.monotonic
    assert time.perf_counter is steady_clock.perf_counter
    assert storage_gcp_io.time.monotonic is steady_clock.monotonic
    assert serve.monotonic is steady_clock.monotonic
