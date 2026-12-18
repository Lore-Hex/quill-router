"""The suite-wide fixtures that make a front door call and a cold shard count
wait for their worker hide no wait of the worker's own (tests/conftest.py)."""

from __future__ import annotations

import asyncio
import queue
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from tests.real_time_free import (
    GUARD,
    FakeClock,
    FakeTimeLoop,
    PatientEvent,
    PatientThreading,
    StillTime,
    freeze_spanner_clock,
    record_waits,
    take_late_answers,
)
from trusted_router import storage_gcp_io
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
    import threading
    import time
    event = PatientEvent()
    threading.Thread(target=lambda: (time.sleep(1e-6), event.set())).start()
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
    other = _thread_that_waited(SHORT)
    event.set()
    assert event.wait(SHORT / 2)
    assert take_late_answers() == []
    other.join()


def _thread_that_waited(*waits: float) -> threading.Thread:
    """It has, and nothing here has waited for it by a way that is counted."""
    waited = threading.Event()

    def work() -> None:
        for wait in waits:
            time.sleep(wait)
        waited.set()

    thread = threading.Thread(target=work)
    thread.start()
    assert waited.wait(GUARD)
    return thread


def test_a_worker_of_a_pool_counts_as_well() -> None:
    with ThreadPoolExecutor(1) as pool:
        for budget, late in ((0.5 * SHORT, 1), (1.5 * SHORT, 0), (0.5 * SHORT, 1)):
            event = PatientEvent()
            pool.submit(time.sleep, SHORT)
            pool.submit(event.set)
            assert event.wait(budget) is not bool(late)
            assert len(take_late_answers()) == late
        # Who has waited for the work already has the whole of a wait left.
        event = PatientEvent()
        pool.submit(time.sleep, SHORT).result()
        event.set()
        assert event.wait(0.5 * SHORT)
        # Nor is its own wait, before the event was made, the idle worker's.
        time.sleep(9 * SHORT)
        event = PatientEvent()
        pool.submit(event.set)
        assert event.wait(0.5 * SHORT)


def test_a_wait_before_the_worker_was_started_makes_its_answer_late() -> None:
    event = PatientEvent()

    def starts_it_late() -> None:
        time.sleep(SHORT)
        threading.Thread(target=event.set).start()

    threading.Thread(target=starts_it_late).start()
    assert not event.wait(0.5 * SHORT)
    assert len(take_late_answers()) == 1


def test_a_fake_clock_moves_by_the_waits_of_the_thread_that_reads_it_alone() -> None:
    time.sleep(SHORT)
    clock = FakeClock(1000.0)
    other = _thread_that_waited(SHORT)
    assert clock.monotonic() == clock.perf_counter() == 1000.0
    # What `from time import sleep` gives the code that a test has clock.sleep for.
    time.sleep(SHORT)
    assert clock.monotonic() == clock.perf_counter() == 1000.0 + SHORT
    clock.sleep(2.0)
    assert not threading.Event().wait(SHORT)
    assert clock.monotonic() == 1002.0 + 2 * SHORT
    assert clock.sleeps == [2.0]
    other.join()


def test_every_fake_clock_moves_by_a_threads_wait_on_one_of_them() -> None:
    one, two = FakeClock(0.0), FakeClock(10.0)
    one.sleep(2.0)
    late = FakeClock(20.0)
    with record_waits() as waits:
        time.sleep(1.0)
        assert not threading.Event().wait(0.5)
        with pytest.raises(queue.Empty):
            queue.Queue().get(timeout=0.25)
    assert waits.waits == [1.0, 0.5, 0.25]
    assert [clock.monotonic() for clock in (one, two, late)] == [3.75, 13.75, 21.75]
    two.advance(5.0)  # A test sets its clocks one by one.
    assert [clock.monotonic() for clock in (one, two, late)] == [3.75, 18.75, 21.75]


def test_a_thread_begins_with_its_starters_waits_and_who_joins_it_is_as_late() -> None:
    clock, read = FakeClock(0.0), []
    time.sleep(SHORT)

    def work() -> None:
        read.append(clock.monotonic())
        time.sleep(SHORT)
        FakeClock()  # A moment between the two.
        time.sleep(2 * SHORT)
        read.append(clock.monotonic())
        assert ended.wait(GUARD)

    ended = threading.Event()
    thread = threading.Thread(target=work)
    thread.start()
    assert clock.monotonic() == SHORT
    thread.join(SHORT)  # Meanwhile.
    assert clock.monotonic() == 2 * SHORT
    ended.set()
    thread.join()
    assert read == [SHORT, 4 * SHORT]
    assert clock.monotonic() == pytest.approx(4 * SHORT, abs=SHORT / 1e3)
    thread.join()
    assert clock.monotonic() == pytest.approx(4 * SHORT, abs=SHORT / 1e3)


@pytest.mark.parametrize("fails", [False, True])
def test_a_pools_thread_goes_on_from_its_submitter_and_who_takes_the_result_is_as_late(fails: bool) -> None:
    clock = FakeClock(0.0)

    def work() -> float:
        began = clock.monotonic()
        clock.sleep(1.0)
        time.sleep(3 * SHORT)
        if fails:
            raise ValueError(began)
        return began

    with ThreadPoolExecutor(1) as pool:
        pool.submit(int).result()  # Its thread is started before the wait.
        time.sleep(SHORT)
        answer = pool.submit(work)
        try:
            began = answer.result()
        except ValueError as exc:
            [began] = exc.args
        assert began == SHORT
        assert clock.monotonic() == pytest.approx(1.0 + 4 * SHORT, abs=SHORT / 1e3)
        # Work that waited for the work before it is as late.
        pool.submit(time.sleep, SHORT)
        pool.submit(int).result()
        assert clock.monotonic() == pytest.approx(1.0 + 5 * SHORT, abs=SHORT / 1e3)
        # Nothing is counted again by asking again, or by the next work.
        pool.submit(int).result()
        answer.exception()
        assert clock.monotonic() == pytest.approx(1.0 + 5 * SHORT, abs=SHORT / 1e3)


def test_a_waiter_is_as_late_as_the_worker_it_waited_for() -> None:
    clock = FakeClock(0.0)
    assert _answer_after(lambda: time.sleep(SHORT)).wait(3 * SHORT)
    assert clock.monotonic() == SHORT
    assert not _answer_after(lambda: time.sleep(9 * SHORT)).wait(3 * SHORT)
    assert len(take_late_answers()) == 1
    assert clock.monotonic() == pytest.approx(4 * SHORT, abs=SHORT / 1e3)


@pytest.mark.parametrize("loop", [asyncio.new_event_loop, FakeTimeLoop])
def test_a_fake_clock_moves_by_the_timers_of_its_threads_event_loop(loop) -> None:
    clock = FakeClock(0.0)
    waits = [SHORT, 4 * SHORT, 2 * SHORT]

    async def main() -> None:
        await asyncio.sleep(SHORT)
        await asyncio.gather(*map(asyncio.sleep, waits))  # Side by side.
        cancelled = asyncio.ensure_future(asyncio.sleep(GUARD))
        await asyncio.sleep(0)
        cancelled.cancel()
        for wait in (asyncio.wait_for(asyncio.Event().wait(), SHORT), in_time()):
            with pytest.raises(TimeoutError):
                await wait
        async with asyncio.timeout(GUARD):
            pass

    async def in_time() -> None:
        async with asyncio.timeout(2 * SHORT):
            await asyncio.Event().wait()

    asyncio.run(main(), loop_factory=loop)
    assert clock.monotonic() == pytest.approx(8 * SHORT, abs=SHORT / 1e3)


def test_a_wait_moves_the_watching_clock_and_the_loops_once_each() -> None:
    clock = FakeClock(0.0)

    async def main() -> None:
        loop = asyncio.get_running_loop()
        began = loop.time()
        time.sleep(1.0)
        await asyncio.sleep(2.0)
        assert loop.time() - began == clock.monotonic() == 3.0

    with record_waits(clock=clock) as waits:
        asyncio.run(main(), loop_factory=FakeTimeLoop)
    assert waits.waits == [1.0]


def test_a_real_wait_of_a_watched_thread_is_recorded() -> None:
    sleep = time.sleep  # As a default argument keeps it.
    with record_waits() as waits:
        sleep(SHORT)
        assert waits.waits == [SHORT]
        assert waits.clock.monotonic() == 1000.375 + SHORT
        with waits.unwatched():
            sleep(SHORT)
    assert waits.waits == [SHORT]


def test_a_tests_own_patch_of_time_is_what_spanner_code_gets(monkeypatch: pytest.MonkeyPatch) -> None:
    frozen, slept = freeze_spanner_clock(monkeypatch), []
    storage_gcp_io.time.sleep(1.0)
    assert storage_gcp_io.time.monotonic() == frozen.monotonic() == 1001.375
    monkeypatch.setattr(time, "sleep", slept.append)
    storage_gcp_io.time.sleep(2.0)
    assert slept == [2.0] and storage_gcp_io.time.monotonic() == 1003.375
    monkeypatch.setattr(time, "monotonic", lambda: 7.0)
    assert storage_gcp_io.time.monotonic() == 7.0 and storage_gcp_io.time.perf_counter() == 1003.375
    monkeypatch.setattr(time, "perf_counter", lambda: 8.0)
    assert storage_gcp_io.time.perf_counter() == 8.0


def test_the_fixtures_are_on_for_every_test() -> None:
    for module in (fastpath_frontdoor, usage):
        assert isinstance(module.threading, PatientThreading)
    assert usage.time.monotonic() == StillTime.monotonic() > 0 and usage.time.sleep is time.sleep
    # The wait is no longer than was asked for, so a worker that spends that long is late.
    assert 0 < (usage.time.monotonic() + usage.WAIT_SECONDS) - usage.time.monotonic() <= usage.WAIT_SECONDS
    for of in (fastpath_frontdoor.FrontDoorClient, usage.LeasedKeyUsageShardCache):
        assert of.__init__.__kwdefaults__["clock"] is StillTime.monotonic
