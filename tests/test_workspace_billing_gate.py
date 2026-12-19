"""The process-local queue for one workspace's credit-row transactions.

The primitive: a slot is free at once when nobody holds it, callers wait in
arrival order, the wait is bounded and ends in running ungated, the waiters
are capped per workspace and per process, and a slot is given back on every
exit. Nothing here touches a store; tests/test_workspace_billing_gate_store.py
drives the real authorize and settle code through it.
"""

from __future__ import annotations

import logging
import queue
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from tests.real_time_free import (
    GUARD,
    FakeClock,
    WaitRecorder,
    WatchingLock,
    family_logs,
    record_waits,
    timed_waits_so_far,
    unwatched,
)
from trusted_router import workspace_billing_gate as gate_module
from trusted_router.config import Settings
from trusted_router.workspace_billing_gate import (
    ALLOWANCE_SPENT,
    FREE,
    NO_BUDGET,
    OFF,
    REENTRANT,
    SUBJECTS_FULL,
    TIMEOUT,
    WAITED,
    WAITERS_FULL,
    FifoKeyedGate,
    forget_request_waits,
    ungated,
    wait_bound,
    workspace_billing_gate,
)

WS = "ws-gate"
LONG = GUARD


@pytest.fixture(autouse=True)
def a_new_request() -> Iterator[None]:
    """Each test starts and ends with a request's full allowance of waits."""
    forget_request_waits()
    try:
        yield
    finally:
        forget_request_waits()


def _start_checked(
    errors: list[BaseException],
    errors_lock: threading.Lock,
    target: Callable[..., object],
    *args: Any,
    waits: WaitRecorder | None = None,
    **kwargs: Any,
) -> threading.Thread:
    """Start target on a thread whose failure lands in errors. With waits,
    the thread is the test's recorder's; without, it runs under a recorder
    of its own, and its timed waits must total no more than the 10 s a join
    of it used to allow."""

    def run() -> None:
        try:
            if waits is not None:
                target(*args, **kwargs)
                return
            with record_waits(clock=FakeClock(1000.375)) as own:
                target(*args, **kwargs)
            spent = sum(own.waits)
            assert spent <= 10, f"a caller's timed waits took {spent:.3f}s of virtual time, over 10s"
        except BaseException as exc:  # noqa: BLE001 - asserted on the test thread
            with errors_lock:
                errors.append(exc)

    thread = threading.Thread(target=run)
    if waits is not None:
        waits.watch(thread)
    thread.start()
    return thread


class _BlockingEvent:
    def __init__(self, entered: queue.Queue[float | None]) -> None:
        self._event = threading.Event()
        self._entered = entered

    def wait(self, timeout: float | None = None) -> bool:
        spent = timed_waits_so_far()
        self._entered.put(timeout)
        assert spent <= 5, f"a caller's timed waits before it joined the queue took {spent:.3f}s, over 5s"
        # The test releases the slot; the wait for it is the test's.
        with unwatched():
            return self._event.wait(GUARD if timeout is None else timeout)

    def set(self) -> None:
        self._event.set()


def _join_unwatched(thread: threading.Thread, waits: WaitRecorder) -> None:
    with waits.unwatched():
        thread.join(timeout=GUARD)
    assert not thread.is_alive()


@contextmanager
def _timeout_gate(
    **gate_kwargs: Any,
) -> Iterator[tuple[FifoKeyedGate, FakeClock, WaitRecorder]]:
    clock = FakeClock(1000.375)
    gate = FifoKeyedGate(clock=clock.monotonic, **gate_kwargs)
    gate._lock = WatchingLock(gate._lock)  # type: ignore[assignment]
    with record_waits(clock=clock) as waits:
        yield gate, clock, waits


def _blocking_waiters(monkeypatch: pytest.MonkeyPatch) -> queue.Queue[float | None]:
    entered: queue.Queue[float | None] = queue.Queue()

    class _BlockingWaiter(gate_module._Waiter):
        def __init__(self, first: bool = False) -> None:
            super().__init__(first=first)
            self.event = _BlockingEvent(entered)  # type: ignore[assignment]

    monkeypatch.setattr(gate_module, "_Waiter", _BlockingWaiter)
    return entered


def _acquire(gate: FifoKeyedGate, subject: str = WS, **overrides: Any) -> tuple[int | None, Any]:
    options: dict[str, Any] = {"width": 1, "max_waiters": 8, "wait_seconds": LONG}
    options.update(overrides)
    return gate.acquire(subject, **options)


def test_a_free_slot_is_taken_at_once_and_the_entry_goes_when_it_is_given_back() -> None:
    gate = FifoKeyedGate()
    token, passed = _acquire(gate)
    assert token is not None
    assert (passed.outcome, passed.held, passed.wait_seconds, passed.queued) == (FREE, True, 0.0, 0)
    assert (gate.holders(WS), gate.waiting(WS), gate.subjects()) == (1, 0, 1)
    gate.release(WS, token, width=1)
    assert (gate.holders(WS), gate.waiting(WS), gate.subjects()) == (0, 0, 0)


def test_waiters_get_the_slot_in_arrival_order(monkeypatch: pytest.MonkeyPatch) -> None:
    entered = _blocking_waiters(monkeypatch)
    gate = FifoKeyedGate(clock=FakeClock(1000.375).monotonic)
    first, _ = _acquire(gate)
    assert first is not None
    order: list[int] = []
    outcomes: list[tuple[str, int]] = []
    errors: list[BaseException] = []
    errors_lock = threading.Lock()
    threads: list[threading.Thread] = []
    released = False

    def worker(index: int) -> None:
        token, passed = _acquire(gate)
        try:
            assert token is not None
            order.append(index)
            outcomes.append((passed.outcome, passed.queued))
        finally:
            if token is not None:
                gate.release(WS, token, width=1)

    try:
        for index in range(5):
            threads.append(_start_checked(errors, errors_lock, worker, index))
            # Arrival order is the order each caller joined the queue.
            assert entered.get(timeout=GUARD) == LONG
            assert gate.waiting(WS) == index + 1
        assert gate.holders(WS) == 1 and gate.total_waiting() == 5
        gate.release(WS, first, width=1)
        released = True
    finally:
        if not released:
            gate.release(WS, first, width=1)
        for thread in threads:
            thread.join(timeout=GUARD)
            assert not thread.is_alive()
    assert errors == [], errors
    assert order == [0, 1, 2, 3, 4]
    assert outcomes == [(WAITED, queued) for queued in range(5)]
    assert (gate.holders(WS), gate.total_waiting(), gate.subjects()) == (0, 0, 0)


def test_first_callers_go_before_the_rest_and_each_group_keeps_arrival_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered = _blocking_waiters(monkeypatch)
    gate = FifoKeyedGate(clock=FakeClock(1000.375).monotonic)
    holder, _ = _acquire(gate)
    assert holder is not None
    order: list[str] = []
    queued: dict[str, int] = {}
    errors: list[BaseException] = []
    errors_lock = threading.Lock()
    threads: list[threading.Thread] = []
    released = False

    def worker(name: str, first: bool) -> None:
        token, passed = _acquire(gate, first=first)
        try:
            assert token is not None and passed.outcome == WAITED
            order.append(name)
            queued[name] = passed.queued
        finally:
            if token is not None:
                gate.release(WS, token, width=1)

    # Arrival: a reserve, a settle, a reserve, a settle.
    arrivals = [("reserve-1", False), ("settle-1", True), ("reserve-2", False), ("settle-2", True)]
    try:
        for index, (name, first) in enumerate(arrivals):
            threads.append(_start_checked(errors, errors_lock, worker, name, first))
            assert entered.get(timeout=GUARD) == LONG
            assert gate.waiting(WS) == index + 1
        gate.release(WS, holder, width=1)
        released = True
    finally:
        if not released:
            gate.release(WS, holder, width=1)
        for thread in threads:
            thread.join(timeout=GUARD)
            assert not thread.is_alive()
    assert errors == [], errors
    # Both settles before both reserves, each pair in the order it arrived.
    assert order == ["settle-1", "settle-2", "reserve-1", "reserve-2"]
    # What each found ahead of it: a settle only the settles before it, a
    # reserve everyone already waiting.
    assert queued == {"reserve-1": 0, "settle-1": 0, "reserve-2": 2, "settle-2": 1}
    assert (gate.holders(WS), gate.total_waiting(), gate.subjects()) == (0, 0, 0)


def test_a_first_caller_counts_toward_the_same_waiter_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered = _blocking_waiters(monkeypatch)
    gate = FifoKeyedGate(clock=FakeClock(1000.375).monotonic)
    holder, _ = _acquire(gate)
    assert holder is not None
    done = threading.Event()
    errors: list[BaseException] = []
    errors_lock = threading.Lock()

    def park() -> None:
        tok, _ = _acquire(gate, max_waiters=2)
        try:
            with unwatched():
                assert done.wait(GUARD)
        finally:
            if tok is not None:
                gate.release(WS, tok, width=1)

    parked: list[threading.Thread] = []
    try:
        for _ in range(2):
            parked.append(_start_checked(errors, errors_lock, park))
        for _ in range(2):
            assert entered.get(timeout=GUARD) == LONG
        assert gate.waiting(WS) == 2
        # Going first is an order, not extra room: the cap is the workspace's.
        gate._lock = WatchingLock(gate._lock)  # type: ignore[assignment]
        with record_waits() as waits:
            token, passed = _acquire(gate, max_waiters=2, first=True)
        assert token is None and passed.outcome == WAITERS_FULL and passed.queued == 2
        assert waits.waits == []
        assert sum(waits.waits) == 0
        assert entered.empty()
    finally:
        done.set()
        gate.release(WS, holder, width=1)
        for thread in parked:
            thread.join(timeout=GUARD)
            assert not thread.is_alive()
    assert errors == [], errors


def test_width_bounds_the_holders_and_the_rest_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    entered = _blocking_waiters(monkeypatch)
    gate = FifoKeyedGate(clock=FakeClock(1000.375).monotonic)
    inside = 0
    peak = 0
    lock = threading.Lock()
    two_inside = threading.Event()
    release = threading.Event()
    errors: list[BaseException] = []
    errors_lock = threading.Lock()

    def worker() -> None:
        nonlocal inside, peak
        token, passed = _acquire(gate, width=2)
        try:
            assert token is not None and passed.held
            with lock:
                inside += 1
                peak = max(peak, inside)
                if inside == 2:
                    two_inside.set()
            try:
                with unwatched():
                    assert release.wait(GUARD)
            finally:
                with lock:
                    inside -= 1
        finally:
            if token is not None:
                gate.release(WS, token, width=2)

    threads: list[threading.Thread] = []
    try:
        for _ in range(6):
            threads.append(_start_checked(errors, errors_lock, worker))
        assert two_inside.wait(timeout=GUARD)
        for _ in range(4):
            assert entered.get(timeout=GUARD) == LONG
        assert gate.holders(WS) == 2 and gate.waiting(WS) == 4
    finally:
        release.set()
        for thread in threads:
            thread.join(timeout=GUARD)
            assert not thread.is_alive()
    assert errors == [], errors
    assert peak == 2
    assert gate.subjects() == 0


def test_a_wait_past_its_bound_ends_ungated_and_leaves_no_waiter() -> None:
    with _timeout_gate() as (gate, _clock, waits):
        holder, _ = _acquire(gate)
        assert holder is not None
        try:
            token, passed = _acquire(gate, wait_seconds=0.05)
            assert token is None
            assert (passed.outcome, passed.held) == (TIMEOUT, False)
            assert waits.waits == [0.05]
            assert sum(waits.waits) < 2.0
            assert passed.wait_seconds == pytest.approx(0.05)
            # The timed-out caller is gone from the queue: the holder's release finds
            # nobody to hand the slot to, and never grants it to a caller that left.
            assert (gate.holders(WS), gate.waiting(WS), gate.total_waiting()) == (1, 0, 0)
        finally:
            gate.release(WS, holder, width=1)
        assert gate.subjects() == 0


def test_no_wait_budget_means_no_wait() -> None:
    with _timeout_gate() as (gate, clock, waits):
        holder, _ = _acquire(gate)
        assert holder is not None
        try:
            token, passed = _acquire(gate, wait_seconds=0.0)
            assert token is None and passed.outcome == NO_BUDGET and not passed.held
            assert waits.waits == []
            assert sum(waits.waits) == 0
            assert clock.monotonic() == 1000.375
            assert gate.waiting(WS) == 0
        finally:
            gate.release(WS, holder, width=1)


def test_one_workspace_parks_at_most_its_cap_and_the_next_caller_runs_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered = _blocking_waiters(monkeypatch)
    clock = FakeClock(1000.375)
    gate = FifoKeyedGate(clock=clock.monotonic)
    holder, _ = _acquire(gate)
    assert holder is not None
    done = threading.Event()
    errors: list[BaseException] = []
    errors_lock = threading.Lock()

    def park() -> None:
        tok, _ = _acquire(gate, max_waiters=2)
        try:
            with unwatched():
                assert done.wait(GUARD)
        finally:
            if tok is not None:
                gate.release(WS, tok, width=1)

    waiters: list[threading.Thread] = []
    try:
        for _ in range(2):
            waiters.append(_start_checked(errors, errors_lock, park))
        for _ in range(2):
            assert entered.get(timeout=GUARD) == LONG
        assert gate.waiting(WS) == 2
        gate._lock = WatchingLock(gate._lock)  # type: ignore[assignment]
        with record_waits(clock=clock) as waits:
            token, passed = _acquire(gate, max_waiters=2)
        assert token is None
        assert (passed.outcome, passed.held, passed.queued) == (WAITERS_FULL, False, 2)
        assert waits.waits == []
        assert sum(waits.waits) == 0
        assert clock.monotonic() == 1000.375
        assert entered.empty()
        assert gate.waiting(WS) == 2
    finally:
        done.set()
        gate.release(WS, holder, width=1)
        for thread in waiters:
            thread.join(timeout=GUARD)
            assert not thread.is_alive()
    assert errors == [], errors


def test_the_process_parks_at_most_its_total_and_other_workspaces_are_not_blocked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered = _blocking_waiters(monkeypatch)
    gate = FifoKeyedGate(max_total_waiters=2, clock=FakeClock(1000.375).monotonic)
    holders = {}
    for subject in ("ws-a", "ws-b", "ws-c"):
        token, passed = _acquire(gate, subject)
        # A held workspace never delays another workspace's free slot.
        assert token is not None and passed.outcome == FREE
        holders[subject] = token
    done = threading.Event()
    errors: list[BaseException] = []
    errors_lock = threading.Lock()

    def park(subject: str) -> None:
        tok, _ = _acquire(gate, subject)
        try:
            with unwatched():
                assert done.wait(GUARD)
        finally:
            if tok is not None:
                gate.release(subject, tok, width=1)

    parked: list[threading.Thread] = []
    try:
        for subject in ("ws-a", "ws-b"):
            parked.append(_start_checked(errors, errors_lock, park, subject))
        for _ in range(2):
            assert entered.get(timeout=GUARD) == LONG
        assert gate.total_waiting() == 2
        gate._lock = WatchingLock(gate._lock)  # type: ignore[assignment]
        with record_waits() as waits:
            token, passed = _acquire(gate, "ws-c")
        assert token is None and passed.outcome == WAITERS_FULL
        assert waits.waits == []
        assert sum(waits.waits) == 0
        assert entered.empty()
        assert gate.waiting("ws-c") == 0
    finally:
        done.set()
        for subject, held in holders.items():
            gate.release(subject, held, width=1)
        for thread in parked:
            thread.join(timeout=GUARD)
            assert not thread.is_alive()
    assert errors == [], errors


def test_the_map_is_bounded_and_a_caller_past_it_runs_ungated() -> None:
    gate = FifoKeyedGate(max_subjects=2, clock=FakeClock(1000.375).monotonic)
    first, _ = _acquire(gate, "ws-a")
    second, _ = _acquire(gate, "ws-b")
    assert first is not None and second is not None
    token, passed = _acquire(gate, "ws-c")
    assert token is None and passed.outcome == SUBJECTS_FULL and not passed.held
    assert gate.subjects() == 2
    gate.release("ws-a", first, width=1)
    token, passed = _acquire(gate, "ws-c")
    assert token is not None and passed.outcome == FREE


def test_a_leaked_slot_stops_counting_and_its_late_release_is_ignored() -> None:
    now = [100.0]
    gate = FifoKeyedGate(abandoned_hold_seconds=60.0, clock=lambda: now[0])
    leaked, _ = _acquire(gate)
    assert leaked is not None
    now[0] += 59.0
    token, passed = _acquire(gate, wait_seconds=0.0)
    assert token is None and passed.outcome == NO_BUDGET
    now[0] += 1.0
    token, passed = _acquire(gate)
    assert token is not None and passed.outcome == FREE
    assert gate.abandoned == 1 and gate.holders(WS) == 1
    # The leaked holder finally returns: it must not free the new holder's slot.
    gate.release(WS, leaked, width=1)
    assert gate.holders(WS) == 1
    gate.release(WS, token, width=1)
    assert gate.subjects() == 0


def test_a_full_map_forgets_subjects_whose_only_holders_leaked() -> None:
    now = [0.0]
    gate = FifoKeyedGate(max_subjects=1, abandoned_hold_seconds=60.0, clock=lambda: now[0])
    leaked, _ = _acquire(gate, "ws-a")
    assert leaked is not None
    token, passed = _acquire(gate, "ws-b")
    assert token is None and passed.outcome == SUBJECTS_FULL
    now[0] = 61.0
    token, passed = _acquire(gate, "ws-b")
    assert token is not None and passed.outcome == FREE
    assert gate.subjects() == 1 and gate.holders("ws-a") == 0


def test_an_interrupted_wait_leaves_no_waiter_and_passes_on_a_slot_it_was_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gate = FifoKeyedGate(clock=FakeClock(1000.375).monotonic)
    acquired, _ = _acquire(gate)
    assert acquired is not None
    holder: int = acquired

    class Interrupted(gate_module._Waiter):
        granted_first = False

        def __init__(self, first: bool = False) -> None:
            super().__init__(first=first)
            waiter = self

            class Event:
                def wait(self, _timeout: float) -> bool:
                    if waiter.granted_first:
                        # The holder hands this waiter the slot, and only
                        # then does the wait blow up.
                        gate.release(WS, holder, width=1)
                        assert waiter.token is not None
                    raise KeyboardInterrupt

                def set(self) -> None:
                    return None

            self.event = Event()  # type: ignore[assignment]

    monkeypatch.setattr(gate_module, "_Waiter", Interrupted)
    with pytest.raises(KeyboardInterrupt):
        _acquire(gate)
    # Interrupted before any grant: the waiter is withdrawn, the holder stays.
    assert (gate.holders(WS), gate.waiting(WS), gate.total_waiting()) == (1, 0, 0)

    Interrupted.granted_first = True
    with pytest.raises(KeyboardInterrupt):
        _acquire(gate)
    # Interrupted after the grant: the slot it was given is released, so the
    # next caller finds it free instead of waiting on a caller that left.
    assert (gate.holders(WS), gate.waiting(WS), gate.subjects()) == (0, 0, 0)
    monkeypatch.undo()
    token, passed = _acquire(gate)
    assert token is not None and passed.outcome == FREE


def test_bounds_must_be_positive() -> None:
    with pytest.raises(ValueError):
        FifoKeyedGate(max_subjects=0)
    with pytest.raises(ValueError):
        FifoKeyedGate(max_total_waiters=0)
    with pytest.raises(ValueError):
        FifoKeyedGate(abandoned_hold_seconds=0)
    gate = FifoKeyedGate()
    with pytest.raises(ValueError):
        gate.acquire("", width=1, max_waiters=1, wait_seconds=1)
    with pytest.raises(ValueError):
        gate.acquire(WS, width=0, max_waiters=1, wait_seconds=1)
    with pytest.raises(ValueError):
        gate.acquire(WS, width=1, max_waiters=0, wait_seconds=1)


@pytest.mark.parametrize(
    ("wait", "budget", "expected"),
    [
        (5.0, 20.0, 5.0),  # a reserve: five of its twenty seconds
        (5.0, 5.0, 1.25),  # a one-commit settle: a quarter of its five
        (5.0, 2.0, 0.5),  # the snapshot settle's two seconds keep one and a half
        (1.0, 20.0, 1.0),  # a shorter configured bound wins
        (1.0, 1.2, 0.3),  # never more than a quarter of what is left
        (1.0, 0.0, 0.0),  # a spent budget waits for nothing
    ],
)
def test_the_wait_is_the_configured_bound_and_at_most_a_quarter_of_the_budget_left(
    wait: float, budget: float, expected: float,
) -> None:
    assert wait_bound(wait, budget) == pytest.approx(expected)


def _gated(gate: FifoKeyedGate, **overrides: Any) -> Any:
    options: dict[str, Any] = {
        # A budget large enough that the configured wait is the bound.
        "width": 1, "max_waiters": 8, "wait_seconds": LONG, "budget_seconds": 3600.0,
        "kind": "settle_one_commit", "gate": gate,
    }
    options.update(overrides)
    return workspace_billing_gate(WS, **options)


def test_the_slot_is_given_back_when_the_transaction_raises() -> None:
    gate = FifoKeyedGate()
    with pytest.raises(RuntimeError, match="commit failed"):
        with _gated(gate) as passed:
            assert passed.held and gate.holders(WS) == 1
            raise RuntimeError("commit failed")
    assert gate.subjects() == 0
    with _gated(gate) as passed:
        assert passed.outcome == FREE


def test_a_nested_transaction_of_the_same_workspace_does_not_wait_for_itself() -> None:
    with _timeout_gate() as (gate, _clock, waits):
        with _gated(gate) as outer:
            assert outer.outcome == FREE
            with _gated(gate) as inner:
                assert (inner.outcome, inner.held) == (REENTRANT, False)
                assert gate.holders(WS) == 1
            assert waits.waits == []
            # The inner exit must not give the outer slot back.
            assert gate.holders(WS) == 1
        assert gate.subjects() == 0


def test_a_caller_that_times_out_still_runs_and_frees_nothing() -> None:
    errors: list[BaseException] = []
    errors_lock = threading.Lock()
    with _timeout_gate() as (gate, _clock, waits):
        with _gated(gate):
            ran = []

            def late() -> None:
                with _gated(gate, wait_seconds=0.05) as passed:
                    ran.append((passed.outcome, passed.held))

            thread = _start_checked(errors, errors_lock, late, waits=waits)
            _join_unwatched(thread, waits)
            assert errors == [], errors
            assert ran == [(TIMEOUT, False)]
            assert waits.waits == [0.05]
            # Its exit released nothing: the first caller still holds the slot.
            assert gate.holders(WS) == 1
        assert gate.subjects() == 0


def test_the_budget_caps_the_wait() -> None:
    errors: list[BaseException] = []
    errors_lock = threading.Lock()
    with _timeout_gate() as (gate, _clock, waits):
        with _gated(gate):
            result = []

            def short_budget() -> None:
                with _gated(gate, wait_seconds=LONG, budget_seconds=0.2) as passed:
                    result.append((passed.outcome, passed.wait_seconds))

            thread = _start_checked(errors, errors_lock, short_budget, waits=waits)
            _join_unwatched(thread, waits)
        assert errors == [], errors
        (outcome, waited), = result
        # A quarter of the 200 ms it had left, not the configured guard.
        assert outcome == TIMEOUT
        assert waits.waits == pytest.approx([0.05])
        assert sum(waits.waits) < 2.0
        assert waited == pytest.approx(0.05)


def test_only_callers_that_waited_or_went_around_are_logged_and_never_by_id(
    caplog: pytest.LogCaptureFixture,
) -> None:
    errors: list[BaseException] = []
    errors_lock = threading.Lock()
    # Only what this thread and the one it starts write, through any logger and
    # at any level.
    with _timeout_gate() as (gate, _clock, waits), family_logs(caplog.handler):
        caplog.set_level(logging.DEBUG, logger=gate_module.__name__)
        caplog.set_level(logging.DEBUG)
        outcomes: list[str] = []

        def late() -> None:
            with _gated(gate, wait_seconds=0.05, kind="authorize") as passed:
                outcomes.append(passed.outcome)

        with _gated(gate):
            assert caplog.records == []  # the uncontended path logs nothing
            thread = _start_checked(errors, errors_lock, late, waits=waits)
            _join_unwatched(thread, waits)
        assert errors == [], errors
        assert outcomes == [TIMEOUT]
        assert waits.waits == [0.05]
        assert sum(waits.waits) == pytest.approx(0.05)
        (record,) = caplog.records  # one line for the two of them, and no other
    assert record.name == gate_module.__name__ and record.levelno == logging.INFO
    message = record.getMessage()
    assert message == "metric=workspace_billing_gate outcome=timeout kind=authorize wait_ms=50.0 queued=0"
    assert WS not in message
    assert (record.metric, record.outcome, record.kind, record.queued) == (  # type: ignore[attr-defined]
        "workspace_billing_gate", TIMEOUT, "authorize", 0,
    )
    assert WS not in repr(record.__dict__)


def test_a_failure_to_write_the_line_never_stops_the_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    errors: list[BaseException] = []
    errors_lock = threading.Lock()
    ran: list[tuple[str, bool]] = []

    def broken_log(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("log sink failed")

    monkeypatch.setattr(gate_module.logger, "info", broken_log)
    with _timeout_gate() as (gate, _clock, waits):
        first, _ = _acquire(gate)
        assert first is not None
        released = False
        granted: threading.Thread | None = None

        def waiter(**overrides: Any) -> None:
            with _gated(gate, **overrides) as passed:
                # The billing transaction: it runs whatever happened to the line.
                ran.append((passed.outcome, passed.held))

        try:
            # A caller that reaches its bound and goes around.
            bypass = _start_checked(errors, errors_lock, waiter, waits=waits, wait_seconds=0.05)
            _join_unwatched(bypass, waits)
            assert errors == [], errors
            assert ran == [(TIMEOUT, False)]
            assert waits.waits == [0.05]
            # A caller that is handed the slot after waiting.
            entered = _blocking_waiters(monkeypatch)
            granted = _start_checked(errors, errors_lock, waiter)
            with waits.unwatched():
                assert entered.get(timeout=GUARD) == LONG
            assert gate.waiting(WS) == 1
            gate.release(WS, first, width=1)
            released = True
        finally:
            if not released:
                gate.release(WS, first, width=1)
            if granted is not None:
                _join_unwatched(granted, waits)
        assert errors == [], errors
        assert ran == [(TIMEOUT, False), (WAITED, True)]
        # And it gave the slot back afterwards.
        assert (gate.holders(WS), gate.waiting(WS), gate.subjects()) == (0, 0, 0)


def test_one_requests_waits_add_up_to_at_most_the_configured_bound() -> None:
    with _timeout_gate() as (gate, _clock, waits):
        holder, _ = _acquire(gate)
        assert holder is not None
        try:
            # First transaction of the request: its budget allows 50 ms (a quarter).
            with _gated(gate, wait_seconds=0.2, budget_seconds=0.2) as one:
                assert one.outcome == TIMEOUT and one.wait_seconds == pytest.approx(0.05)
            assert waits.waits == pytest.approx([0.05])
            # Second: a large budget, but the request has 150 ms of waits left.
            with _gated(gate, wait_seconds=0.2) as two:
                assert two.outcome == TIMEOUT and two.wait_seconds == pytest.approx(0.15)
            assert waits.waits == pytest.approx([0.05, 0.15])
            # Third and later: nothing left, so no wait at all, however large the budget.
            for _ in range(3):
                with _gated(gate, wait_seconds=0.2) as more:
                    assert (more.outcome, more.held, more.wait_seconds) == (
                        ALLOWANCE_SPENT, False, 0.0
                    )
                assert waits.waits == pytest.approx([0.05, 0.15])
            assert sum(waits.waits) == pytest.approx(0.2)
            assert sum(waits.waits) < 0.6
            assert one.wait_seconds + two.wait_seconds == pytest.approx(0.2)
            # A free slot is still taken at once: the allowance limits waiting only.
            gate.release(WS, holder, width=1)
            holder = None
            with _gated(gate, wait_seconds=0.2) as free:
                assert (free.outcome, free.held) == (FREE, True)
            assert waits.waits == pytest.approx([0.05, 0.15])
        finally:
            if holder is not None:
                gate.release(WS, holder, width=1)


def test_another_request_has_its_own_allowance_and_a_reused_context_starts_afresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    errors: list[BaseException] = []
    errors_lock = threading.Lock()
    with _timeout_gate() as (gate, clock, waits):
        holder, _ = _acquire(gate)
        assert holder is not None
        try:
            with _gated(gate, wait_seconds=0.0625) as spent:
                assert spent.outcome == TIMEOUT
            with _gated(gate, wait_seconds=0.0625) as none_left:
                assert none_left.outcome == ALLOWANCE_SPENT
            # Another request (its own context, as every route call has): a full allowance.
            outcomes: list[str] = []

            def other_request() -> None:
                with _gated(gate, wait_seconds=0.0625) as passed:
                    outcomes.append(passed.outcome)

            thread = _start_checked(errors, errors_lock, other_request, waits=waits)
            _join_unwatched(thread, waits)
            assert errors == [], errors
            assert outcomes == [TIMEOUT]
            # The same context, played again as a new request.
            assert gate_module.REQUEST_WINDOW_SECONDS == 30.0
            forget_request_waits()
            since = clock.monotonic()
            with _gated(gate, wait_seconds=0.0625) as again:
                assert again.outcome == TIMEOUT
            # Still inside the request window just before REQUEST_WINDOW_SECONDS.
            clock.advance((since + gate_module.REQUEST_WINDOW_SECONDS - 0.125) - clock.monotonic())
            with _gated(gate, wait_seconds=0.0625) as still_spent:
                assert still_spent.outcome == ALLOWANCE_SPENT
            # At the exact REQUEST_WINDOW_SECONDS boundary, the reused context starts afresh.
            clock.advance((since + gate_module.REQUEST_WINDOW_SECONDS) - clock.monotonic())
            with _gated(gate, wait_seconds=0.0625) as later:
                assert later.outcome == TIMEOUT
            assert waits.waits == [0.0625, 0.0625, 0.0625, 0.0625]
            # A zero request window resets the allowance immediately.
            monkeypatch.setattr(gate_module, "REQUEST_WINDOW_SECONDS", 0.0)
            forget_request_waits()
            with _gated(gate, wait_seconds=0.0625) as zero_first:
                assert zero_first.outcome == TIMEOUT
            with _gated(gate, wait_seconds=0.0625) as zero_second:
                assert zero_second.outcome == TIMEOUT
            assert waits.waits == [0.0625] * 6
        finally:
            gate.release(WS, holder, width=1)


def test_the_gate_that_does_not_apply_runs_the_body_at_once() -> None:
    with ungated() as passed:
        assert (passed.outcome, passed.held, passed.wait_seconds) == (OFF, False, 0.0)


def test_the_setting_is_off_by_default_bounded_and_on_as_a_literal_in_rollout() -> None:
    settings = Settings(environment="test")
    # Off in code, so no revision inherits it; production turns it on in
    # rollout.sh's literal, and 0 there is the way back.
    assert settings.workspace_billing_gate_width == 0
    rollout = (Path(__file__).resolve().parents[1] / "scripts/deploy/rollout.sh").read_text()
    assert rollout.count('"TR_WORKSPACE_BILLING_GATE_WIDTH=1"') == 1
    assert rollout.count("TR_WORKSPACE_BILLING_GATE_WIDTH=") == 1
    assert settings.workspace_billing_gate_wait_ms == 5000
    assert settings.workspace_billing_gate_max_waiters == 8
    # The per-workspace cap stays below the per-process cap, which stays
    # below an instance's 16 request slots; the wait bound is at most a
    # quarter of the longest billing budget (twenty seconds).
    assert 8 < gate_module.MAX_TOTAL_WAITERS < 16
    assert Settings(environment="test", workspace_billing_gate_wait_ms=5000)
    for bad in (
        {"workspace_billing_gate_width": -1},
        {"workspace_billing_gate_width": 5},
        {"workspace_billing_gate_wait_ms": 0},
        {"workspace_billing_gate_wait_ms": 5001},
        {"workspace_billing_gate_max_waiters": 0},
        {"workspace_billing_gate_max_waiters": 9},
    ):
        with pytest.raises(ValueError):
            Settings(environment="test", **bad)  # type: ignore[arg-type]
