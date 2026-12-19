"""The suite-wide fixtures that make a front door call and a cold shard count
wait for their worker hide no wait of the worker's own (tests/conftest.py)."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import inspect
import itertools
import queue
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

import anyio
import pytest

from tests import metered_waits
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
from trusted_router import request_body_limit, storage_gcp_io
from trusted_router import storage_gcp_leased_key_usage as usage
from trusted_router.routes.token_exchange_not_found import NewYorkNotFound
from trusted_router.services import fastpath_frontdoor, safe_egress
from trusted_router.services.trust_release import TrustReleaseResolver
from trusted_router.storage_gcp_credit_shards import CreditShardCountCache
from trusted_router.workspace_billing_gate import FifoKeyedGate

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


@pytest.mark.parametrize("start", ["a_thread", "a_new_worker", "an_idle_worker"])
def test_a_wait_before_the_work_was_started_makes_its_answer_late(start: str) -> None:
    event, read = PatientEvent(), []
    with ThreadPoolExecutor(1) as pool:
        if start == "an_idle_worker":
            pool.submit(int).result()

        def starts_it_late() -> None:
            time.sleep(SHORT)
            clock = FakeClock(0.0)  # Made after the wait, which is none of its.

            def work() -> None:
                read.append(clock.monotonic())
                event.set()

            if start == "a_thread":
                threading.Thread(target=work).start()
            else:
                pool.submit(work)

        threading.Thread(target=starts_it_late).start()
        assert not event.wait(0.5 * SHORT)
    assert len(take_late_answers()) == 1
    assert read == [0.0]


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
        # Work that comes after other work is as late as that made its thread,
        # also if the thread had waited before this was submitted.
        waited = threading.Event()
        pool.submit(lambda: (time.sleep(SHORT), waited.set()))
        assert waited.wait(GUARD)
        assert clock.monotonic() == pytest.approx(1.0 + 4 * SHORT, abs=SHORT / 1e3)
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


@pytest.mark.parametrize("fails", [False, True])
def test_a_loop_is_as_late_as_the_work_it_gave_to_a_thread(fails: bool) -> None:
    clock = FakeClock(0.0)

    def work() -> None:
        time.sleep(SHORT)
        if fails:
            raise ValueError

    async def main() -> float:
        # asyncio asks a future for its exception, and one that has one for nothing else.
        done = await asyncio.gather(asyncio.to_thread(work), return_exceptions=True)
        assert [type(answer) for answer in done] == [ValueError if fails else type(None)]
        return clock.monotonic()

    assert asyncio.run(main()) == SHORT


def test_a_future_takes_its_outcome_by_name() -> None:
    done, failed = Future(), Future()
    done.set_result(result=1)
    failed.set_exception(exception=ValueError())
    assert done.result() == 1 and isinstance(failed.exception(), ValueError)


@pytest.mark.parametrize("wait", [
    lambda work: _started(threading.Thread(target=work)).join(),
    lambda work: _in_a_pool(work).result(),
    lambda work: _in_a_pool(work).exception(),
    lambda work: _answer_after(work).wait(),
], ids=["join", "result", "exception", "event"])
def test_a_watched_thread_that_waits_for_another_has_waited_as_long(wait) -> None:
    def work() -> None:
        time.sleep(SHORT)
        FakeClock()  # A moment between the two.
        time.sleep(2 * SHORT)

    with record_waits() as waits:
        wait(work)
        wait(int)
    assert waits.waits == [SHORT, 2 * SHORT]


def test_a_wait_that_the_watching_clock_has_spent_is_not_recorded_twice() -> None:
    thread = threading.Thread(target=lambda: time.sleep(1.0))
    with record_waits() as waits:
        waits.watch(thread)
        _started(thread).join()
    assert waits.waits == [1.0] and waits.clock.monotonic() == 1001.375


def _started(thread: threading.Thread) -> threading.Thread:
    thread.start()
    return thread


def _in_a_pool(work) -> Future:
    with ThreadPoolExecutor(1) as pool:
        return pool.submit(work)


@pytest.mark.parametrize("wait", [
    lambda of: queue.Queue().get(timeout=of),
    lambda of: _full_queue().put(1, timeout=of),
    lambda of: threading.Semaphore(0).acquire(timeout=of),
    lambda of: _on_condition(lambda ready: ready.wait_for(bool, of)),
    lambda of: _on_condition(lambda ready: ready.wait_for(bool, timeout=of)),
], ids=["get", "put", "acquire", "wait_for", "wait_for_by_name"])
def test_a_wait_that_ran_out_was_all_of_its_timeout(wait, monkeypatch: pytest.MonkeyPatch) -> None:
    """These ask the machine's clock how much is left each time that something
    wakes them. Here it has moved on by most of the timeout at each look, as
    when the thread is run late."""
    clock, real = FakeClock(0.0), metered_waits._COND_WAIT
    for_nothing = [True]
    monkeypatch.setattr(
        metered_waits, "_COND_WAIT", lambda self, timeout: for_nothing.pop() if for_nothing else real(self, timeout)
    )
    for module, name in ((queue, "time"), (threading, "_time")):
        monkeypatch.setattr(module, name, functools.partial(next, itertools.count(0.0, 0.75 * SHORT)))
    try:
        assert not wait(SHORT)
    except (queue.Empty, queue.Full):
        pass
    monkeypatch.undo()
    assert not for_nothing
    assert clock.monotonic() == SHORT


def test_a_wait_that_ended_in_time_or_was_for_nothing_spends_nothing() -> None:
    clock, full = FakeClock(0.0), _full_queue()
    assert full.get(timeout=GUARD) == 1
    full.put(1, timeout=GUARD)
    with pytest.raises(queue.Full):
        full.put(1, False, GUARD)
    with pytest.raises(queue.Empty):
        queue.Queue().get(False, GUARD)
    assert threading.Semaphore(1).acquire(timeout=GUARD)
    assert not threading.Semaphore(0).acquire(False)
    assert _on_condition(lambda ready: ready.wait_for(lambda: True, GUARD))
    assert clock.monotonic() == 0.0


def _full_queue() -> queue.Queue:
    full = queue.Queue(1)
    full.put(1)
    return full


def _on_condition(wait) -> bool:
    ready = threading.Condition()
    with ready:
        return wait(ready)


@pytest.mark.parametrize("loop", [asyncio.new_event_loop, FakeTimeLoop])
@pytest.mark.parametrize(("limit", "waits"), [
    (lambda now: asyncio.timeout(SHORT), 1),
    (lambda now: asyncio.timeout_at(now() + SHORT), 1),
    (lambda now: _rescheduled(GUARD, lambda: now() + SHORT), 1),
    (lambda now: _rescheduled(None, lambda: now() + SHORT), 1),
    (lambda now: _rescheduled(SHORT, lambda: None), 0),
    (lambda now: asyncio.timeout_at(now() - SHORT), 0),
], ids=["timeout", "timeout_at", "shortened", "from_none", "taken_away", "over_already"])
def test_a_loops_timer_is_as_long_as_it_was_asked_for(loop, limit, waits: int) -> None:
    clock = FakeClock(0.0)

    async def main() -> None:
        now = asyncio.get_running_loop().time
        with contextlib.suppress(TimeoutError):
            async with limit(now):
                if waits:
                    await asyncio.Event().wait()
                await asyncio.sleep(0)

    asyncio.run(main(), loop_factory=loop)
    assert clock.monotonic() == pytest.approx(waits * SHORT, rel=1e-2)


async def _asyncio_limit(seconds: float) -> None:
    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(seconds):
            await asyncio.Event().wait()


async def _anyio_limit(seconds: float) -> None:
    with anyio.move_on_after(seconds):
        await asyncio.Event().wait()


@pytest.mark.parametrize("wait", [asyncio.sleep, _asyncio_limit, _anyio_limit])
def test_a_timer_is_exactly_as_long_as_it_was_asked_for(wait, monkeypatch: pytest.MonkeyPatch) -> None:
    """Though the time goes on between two looks at the loop's clock, as AnyIO
    takes, and a float cannot hold all of the sum that the timer is set for."""
    clock, now = FakeClock(0.0), [32760.01]
    assert now[0] + 15.0 - now[0] != 15.0

    def look(loop: object) -> float:
        now[0] += 2**-10
        return now[0]

    monkeypatch.setattr(metered_waits, "_LOOP_TIME", look)

    async def main() -> None:
        loop = asyncio.get_running_loop()
        select = loop._selector.select

        def skip(timeout: float | None = None):
            now[0] += timeout or 0.0
            return select(0)

        monkeypatch.setattr(loop._selector, "select", skip)
        await wait(15.0)

    asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop)
    assert clock.monotonic() == 15.0


@contextlib.asynccontextmanager
async def _rescheduled(first: float | None, when):
    async with asyncio.timeout(first) as limit:
        limit.reschedule(when())
        yield


def test_a_loop_in_debug_mode_takes_no_coroutine_for_a_callback() -> None:
    async def late() -> None: ...

    async def main() -> None:
        with pytest.raises(TypeError, match="call_at"):
            asyncio.get_running_loop().call_at(0, late)

    asyncio.run(main(), debug=True)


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
    # One that spends the thread's time is not spent again.
    other = FakeClock(0.0)
    monkeypatch.setattr(time, "sleep", other.sleep)
    storage_gcp_io.time.sleep(2.0)
    assert (other.monotonic(), storage_gcp_io.time.monotonic(), frozen.sleeps) == (2.0, 1005.375, [1.0, 2.0, 2.0])
    monkeypatch.setattr(time, "monotonic", lambda: 7.0)
    assert storage_gcp_io.time.monotonic() == 7.0 and storage_gcp_io.time.perf_counter() == 1005.375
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


@pytest.mark.parametrize("module", [request_body_limit, safe_egress])
def test_what_is_here_already_comes_in_any_limit_that_is_not_spent(module) -> None:
    async def here() -> str:
        await asyncio.sleep(0)
        return "here"

    assert asyncio.run(module.asyncio.wait_for(here(), timeout=1e-9)) == "here"
    assert asyncio.run(module.asyncio.wait_for(here(), timeout=None)) == "here"
    late = here()
    with pytest.raises(TimeoutError):
        asyncio.run(module.asyncio.wait_for(late, timeout=0))
    assert inspect.getcoroutinestate(late) == inspect.CORO_CLOSED


def test_production_goes_by_the_machines_clock(
    front_door_default_clock: Callable[[], float], cold_shard_counts_wait_for_their_read: Callable[[], float]
) -> None:
    """The tests of these give them a clock of their own. Each measures how long
    ago something was, which a clock of the process's work would not."""
    assert front_door_default_clock is cold_shard_counts_wait_for_their_read is time.monotonic
    for of, name in ((CreditShardCountCache, "clock"), (FifoKeyedGate, "clock"), (NewYorkNotFound, "clock"),
                     (TrustReleaseResolver, "monotonic")):
        assert inspect.signature(of).parameters[name].default is time.monotonic, of
    assert inspect.signature(TrustReleaseResolver).parameters["wall_clock"].default is time.time
