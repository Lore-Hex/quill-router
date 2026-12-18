"""The suite-wide fixtures that make a front door call and a cold shard count
wait for their worker hide no wait of the worker's own (tests/conftest.py)."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from tests.real_time_free import (
    GUARD,
    FakeClock,
    PatientEvent,
    PatientThreading,
    StillTime,
    take_late_answers,
)
from trusted_router import storage_gcp_leased_key_usage as usage
from trusted_router.services import fastpath_frontdoor

SHORT = 1e-6


def _answer_after(*waits) -> PatientEvent:
    """An event its worker sets after those waits."""
    module = PatientThreading()
    done = module.Event()

    def work() -> None:
        for wait in waits:
            wait()
        done.set()

    module.Thread(target=work, daemon=True).start()
    return done


@pytest.mark.parametrize(("wait", "timed_out"), [
    (lambda: time.sleep(SHORT), True),
    (lambda: threading.Event().wait(SHORT), True),
    (lambda: threading.BoundedSemaphore(0).acquire(timeout=SHORT), True),
    (lambda: threading.Event().wait(0), False),
])
def test_only_a_workers_own_timed_waits_make_its_answer_late(wait, timed_out: bool) -> None:
    assert _answer_after(wait, wait).wait(1.5 * SHORT) is not timed_out
    assert len(take_late_answers()) == timed_out
    # One of them is the whole of a shorter budget, with nothing left to answer in.
    assert _answer_after(wait).wait(SHORT) is not timed_out
    assert len(take_late_answers()) == timed_out
    # The same two are within a longer one.
    assert _answer_after(wait, wait).wait(3 * SHORT)
    assert take_late_answers() == []


def test_a_worker_that_runs_late_is_waited_for(monkeypatch: pytest.MonkeyPatch) -> None:
    gate = threading.Lock()
    gate.acquire()
    done = _answer_after(gate.acquire)
    waits = []

    def wait(self: threading.Event, timeout: float | None = None) -> bool:
        waits.append(timeout)
        gate.release()  # The worker goes on only once its caller waits.
        return real_wait(self, timeout)

    real_wait = threading.Event.wait
    monkeypatch.setattr(threading.Event, "wait", wait)
    assert done.wait(SHORT)
    assert waits == [GUARD]
    assert take_late_answers() == []


def test_a_wait_that_something_ended_spends_nothing() -> None:
    ready, waits = threading.Condition(), threading.Event()

    def wait() -> None:
        with ready:
            waits.set()
            assert ready.wait(GUARD)

    done = _answer_after(wait)
    assert waits.wait(GUARD)
    with ready:  # The worker has it until it waits.
        ready.notify()
    assert done.wait(SHORT)
    assert take_late_answers() == []


def test_a_late_answer_fails_its_test(tmp_path: Path) -> None:
    inner = tmp_path / "test_inner.py"
    inner.write_text("""
import pytest
from tests.conftest import no_worker_waits_longer_than_its_caller
from tests.real_time_free import PatientEvent

@pytest.mark.parametrize("budget", [0.5e-6, 2e-6])
def test_inner(budget):
    import time
    event = PatientEvent()
    time.sleep(1e-6)
    event.set()
    event.wait(budget)
""")

    class Outcomes:
        def __init__(self) -> None:
            self.failed: list[str] = []

        def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
            if report.failed:
                self.failed.append(f"{report.when} {report.nodeid.rpartition('::')[2]}")

    outcomes = Outcomes()
    assert pytest.main([
        str(inner), "-q", "-p", "no:cacheprovider", "--confcutdir=" + str(tmp_path), "--import-mode=importlib", "-o", "addopts=",
    ], plugins=[outcomes]) == pytest.ExitCode.TESTS_FAILED
    assert outcomes.failed == ["teardown test_inner[5e-07]"]


def test_only_the_setters_waits_since_the_event_was_made_count() -> None:
    time.sleep(SHORT)
    event = PatientEvent()
    other = threading.Thread(target=time.sleep, args=(SHORT,))
    other.start()
    other.join()
    event.set()
    assert event.wait(SHORT / 2)
    assert take_late_answers() == []


def test_a_worker_of_a_pool_counts_as_well() -> None:
    with ThreadPoolExecutor(1) as pool:
        for budget, late in ((0.5 * SHORT, 1), (1.5 * SHORT, 0), (0.5 * SHORT, 1)):
            event = PatientEvent()
            pool.submit(time.sleep, SHORT).result()
            pool.submit(event.set).result()
            assert event.wait(budget) is not bool(late)
            assert len(take_late_answers()) == late


def test_a_fake_clock_moves_by_the_waits_of_the_thread_that_reads_it_alone() -> None:
    time.sleep(SHORT)
    clock = FakeClock(1000.0)
    other = threading.Thread(target=time.sleep, args=(SHORT,))
    other.start()
    other.join()
    assert clock.monotonic() == clock.perf_counter() == 1000.0
    # What `from time import sleep` gives the code that a test has clock.sleep for.
    time.sleep(SHORT)
    assert clock.monotonic() == clock.perf_counter() == 1000.0 + SHORT
    clock.sleep(2.0)
    assert not threading.Event().wait(SHORT)
    assert clock.monotonic() == 1002.0 + 2 * SHORT
    assert clock.sleeps == [2.0]


def test_the_fixtures_are_on_for_every_test() -> None:
    for module in (fastpath_frontdoor, usage):
        assert isinstance(module.threading, PatientThreading)
    assert usage.time.monotonic() == StillTime.monotonic() > 0 and usage.time.sleep is time.sleep
    # The wait is no longer than was asked for, so a worker that spends that long is late.
    assert 0 < (usage.time.monotonic() + usage.WAIT_SECONDS) - usage.time.monotonic() <= usage.WAIT_SECONDS
    for of in (fastpath_frontdoor.FrontDoorClient, usage.LeasedKeyUsageShardCache):
        assert of.__init__.__kwdefaults__["clock"] is StillTime.monotonic
