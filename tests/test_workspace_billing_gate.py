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
from pathlib import Path
from typing import Any

import pytest

from tests.real_time_free import GUARD, FakeClock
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
def a_new_request() -> None:
    """Each test starts with a request's full allowance of waits."""
    forget_request_waits()


class _TimeoutEvent:
    def __init__(self, clock: FakeClock) -> None:
        self._clock = clock

    def wait(self, timeout: float | None = None) -> bool:
        assert timeout is not None
        self._clock.sleep(timeout)
        return False

    def set(self) -> None:
        return None


class _BlockingEvent:
    def __init__(self, entered: queue.Queue[float | None]) -> None:
        self._event = threading.Event()
        self._entered = entered

    def wait(self, timeout: float | None = None) -> bool:
        self._entered.put(timeout)
        return self._event.wait(GUARD if timeout is None else timeout)

    def set(self) -> None:
        self._event.set()


def _timeout_gate(
    monkeypatch: pytest.MonkeyPatch, **gate_kwargs: Any
) -> tuple[FifoKeyedGate, FakeClock]:
    clock = FakeClock(1000.375)
    monkeypatch.setattr(gate_module, "time", clock)

    class _TimeoutWaiter(gate_module._Waiter):
        def __init__(self, first: bool = False) -> None:
            super().__init__(first=first)
            self.event = _TimeoutEvent(clock)  # type: ignore[assignment]

    monkeypatch.setattr(gate_module, "_Waiter", _TimeoutWaiter)
    return FifoKeyedGate(clock=clock.monotonic, **gate_kwargs), clock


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
    threads = []

    def worker(index: int) -> None:
        token, passed = _acquire(gate)
        assert token is not None
        order.append(index)
        outcomes.append((passed.outcome, passed.queued))
        gate.release(WS, token, width=1)

    for index in range(5):
        thread = threading.Thread(target=worker, args=(index,))
        thread.start()
        threads.append(thread)
        # Arrival order is the order each caller joined the queue.
        assert entered.get(timeout=GUARD) == LONG
        assert gate.waiting(WS) == index + 1
    assert gate.holders(WS) == 1 and gate.total_waiting() == 5
    gate.release(WS, first, width=1)
    for thread in threads:
        thread.join(timeout=GUARD)
        assert not thread.is_alive()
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
    threads = []

    def worker(name: str, first: bool) -> None:
        token, passed = _acquire(gate, first=first)
        assert token is not None and passed.outcome == WAITED
        order.append(name)
        queued[name] = passed.queued
        gate.release(WS, token, width=1)

    # Arrival: a reserve, a settle, a reserve, a settle.
    arrivals = [("reserve-1", False), ("settle-1", True), ("reserve-2", False), ("settle-2", True)]
    for index, (name, first) in enumerate(arrivals):
        thread = threading.Thread(target=worker, args=(name, first))
        thread.start()
        threads.append(thread)
        assert entered.get(timeout=GUARD) == LONG
        assert gate.waiting(WS) == index + 1
    gate.release(WS, holder, width=1)
    for thread in threads:
        thread.join(timeout=GUARD)
        assert not thread.is_alive()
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

    def park() -> None:
        tok, _ = _acquire(gate, max_waiters=2)
        assert done.wait(GUARD)
        if tok is not None:
            gate.release(WS, tok, width=1)

    parked = [threading.Thread(target=park) for _ in range(2)]
    for thread in parked:
        thread.start()
    try:
        for _ in range(2):
            assert entered.get(timeout=GUARD) == LONG
        assert gate.waiting(WS) == 2
        # Going first is an order, not extra room: the cap is the workspace's.
        token, passed = _acquire(gate, max_waiters=2, first=True)
        assert token is None and passed.outcome == WAITERS_FULL and passed.queued == 2
        assert entered.empty()
    finally:
        done.set()
        gate.release(WS, holder, width=1)
        for thread in parked:
            thread.join(timeout=GUARD)
            assert not thread.is_alive()


def test_width_bounds_the_holders_and_the_rest_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    entered = _blocking_waiters(monkeypatch)
    gate = FifoKeyedGate(clock=FakeClock(1000.375).monotonic)
    inside = 0
    peak = 0
    lock = threading.Lock()
    release = threading.Event()

    def worker() -> None:
        nonlocal inside, peak
        token, passed = _acquire(gate, width=2)
        assert token is not None and passed.held
        with lock:
            inside += 1
            peak = max(peak, inside)
        assert release.wait(GUARD)
        with lock:
            inside -= 1
        gate.release(WS, token, width=2)

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for thread in threads:
        thread.start()
    try:
        for _ in range(4):
            assert entered.get(timeout=GUARD) == LONG
        assert gate.holders(WS) == 2 and gate.waiting(WS) == 4
    finally:
        release.set()
        for thread in threads:
            thread.join(timeout=GUARD)
            assert not thread.is_alive()
    assert peak == 2
    assert gate.subjects() == 0


def test_a_wait_past_its_bound_ends_ungated_and_leaves_no_waiter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gate, clock = _timeout_gate(monkeypatch)
    holder, _ = _acquire(gate)
    assert holder is not None
    token, passed = _acquire(gate, wait_seconds=0.05)
    assert token is None
    assert (passed.outcome, passed.held) == (TIMEOUT, False)
    assert clock.sleeps == [0.05]
    assert passed.wait_seconds == pytest.approx(0.05)
    # The timed-out caller is gone from the queue: the holder's release finds
    # nobody to hand the slot to, and never grants it to a caller that left.
    assert (gate.holders(WS), gate.waiting(WS), gate.total_waiting()) == (1, 0, 0)
    gate.release(WS, holder, width=1)
    assert gate.subjects() == 0


def test_no_wait_budget_means_no_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    gate, clock = _timeout_gate(monkeypatch)
    holder, _ = _acquire(gate)
    assert holder is not None
    token, passed = _acquire(gate, wait_seconds=0.0)
    assert token is None and passed.outcome == NO_BUDGET and not passed.held
    assert clock.sleeps == []
    assert clock.monotonic() == 1000.375
    assert gate.waiting(WS) == 0
    gate.release(WS, holder, width=1)


def test_one_workspace_parks_at_most_its_cap_and_the_next_caller_runs_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered = _blocking_waiters(monkeypatch)
    gate = FifoKeyedGate(clock=FakeClock(1000.375).monotonic)
    holder, _ = _acquire(gate)
    assert holder is not None
    done = threading.Event()

    def park() -> None:
        tok, _ = _acquire(gate, max_waiters=2)
        assert done.wait(GUARD)
        if tok is not None:
            gate.release(WS, tok, width=1)

    waiters = [threading.Thread(target=park) for _ in range(2)]
    for thread in waiters:
        thread.start()
    try:
        for _ in range(2):
            assert entered.get(timeout=GUARD) == LONG
        assert gate.waiting(WS) == 2
        token, passed = _acquire(gate, max_waiters=2)
        assert token is None
        assert (passed.outcome, passed.held, passed.queued) == (WAITERS_FULL, False, 2)
        assert entered.empty()
        assert gate.waiting(WS) == 2
    finally:
        done.set()
        gate.release(WS, holder, width=1)
        for thread in waiters:
            thread.join(timeout=GUARD)
            assert not thread.is_alive()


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

    def park(subject: str) -> None:
        tok, _ = _acquire(gate, subject)
        assert done.wait(GUARD)
        if tok is not None:
            gate.release(subject, tok, width=1)

    parked = [threading.Thread(target=park, args=(subject,)) for subject in ("ws-a", "ws-b")]
    for thread in parked:
        thread.start()
    try:
        for _ in range(2):
            assert entered.get(timeout=GUARD) == LONG
        assert gate.total_waiting() == 2
        token, passed = _acquire(gate, "ws-c")
        assert token is None and passed.outcome == WAITERS_FULL
        assert entered.empty()
        assert gate.waiting("ws-c") == 0
    finally:
        done.set()
        for subject, held in holders.items():
            gate.release(subject, held, width=1)
        for thread in parked:
            thread.join(timeout=GUARD)
            assert not thread.is_alive()


def test_the_map_is_bounded_and_a_caller_past_it_runs_ungated() -> None:
    gate = FifoKeyedGate(max_subjects=2)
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
    gate = FifoKeyedGate()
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


def test_a_nested_transaction_of_the_same_workspace_does_not_wait_for_itself(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gate, clock = _timeout_gate(monkeypatch)
    with _gated(gate) as outer:
        assert outer.outcome == FREE
        with _gated(gate) as inner:
            assert (inner.outcome, inner.held) == (REENTRANT, False)
            assert gate.holders(WS) == 1
        assert clock.sleeps == []
        # The inner exit must not give the outer slot back.
        assert gate.holders(WS) == 1
    assert gate.subjects() == 0


def test_a_caller_that_times_out_still_runs_and_frees_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gate, clock = _timeout_gate(monkeypatch)
    with _gated(gate):
        ran = []

        def late() -> None:
            with _gated(gate, wait_seconds=0.05) as passed:
                ran.append((passed.outcome, passed.held))

        thread = threading.Thread(target=late)
        thread.start()
        thread.join(timeout=GUARD)
        assert not thread.is_alive()
        assert ran == [(TIMEOUT, False)]
        assert clock.sleeps == [0.05]
        # Its exit released nothing: the first caller still holds the slot.
        assert gate.holders(WS) == 1
    assert gate.subjects() == 0


def test_the_budget_caps_the_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    gate, clock = _timeout_gate(monkeypatch)
    with _gated(gate):
        result = []

        def short_budget() -> None:
            with _gated(gate, wait_seconds=LONG, budget_seconds=0.2) as passed:
                result.append((passed.outcome, passed.wait_seconds))

        thread = threading.Thread(target=short_budget)
        thread.start()
        thread.join(timeout=GUARD)
        assert not thread.is_alive()
    (outcome, waited), = result
    # A quarter of the 200 ms it had left, not the configured guard.
    assert outcome == TIMEOUT
    assert clock.sleeps == [pytest.approx(0.05)]
    assert waited == pytest.approx(0.05)


def test_only_callers_that_waited_or_went_around_are_logged_and_never_by_id(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gate, clock = _timeout_gate(monkeypatch)
    caplog.set_level(logging.INFO, logger=gate_module.__name__)
    outcomes: list[str] = []

    def late() -> None:
        with _gated(gate, wait_seconds=0.05, kind="authorize") as passed:
            outcomes.append(passed.outcome)

    with _gated(gate):
        assert caplog.records == []  # the uncontended path logs nothing
        thread = threading.Thread(target=late)
        thread.start()
        thread.join(timeout=GUARD)
        assert not thread.is_alive()
    assert outcomes == [TIMEOUT]
    assert clock.sleeps == [0.05]
    (record,) = caplog.records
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
    gate, clock = _timeout_gate(monkeypatch)
    first, _ = _acquire(gate)
    assert first is not None
    ran: list[tuple[str, bool]] = []

    def broken_log(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("log sink failed")

    def waiter(**overrides: Any) -> None:
        with _gated(gate, **overrides) as passed:
            # The billing transaction: it runs whatever happened to the line.
            ran.append((passed.outcome, passed.held))

    monkeypatch.setattr(gate_module.logger, "info", broken_log)
    # A caller that reaches its bound and goes around.
    bypass = threading.Thread(target=waiter, kwargs={"wait_seconds": 0.05})
    bypass.start()
    bypass.join(timeout=GUARD)
    assert not bypass.is_alive()
    assert ran == [(TIMEOUT, False)]
    assert clock.sleeps == [0.05]
    # A caller that is handed the slot after waiting.
    entered = _blocking_waiters(monkeypatch)
    granted = threading.Thread(target=waiter)
    granted.start()
    assert entered.get(timeout=GUARD) == LONG
    assert gate.waiting(WS) == 1
    gate.release(WS, first, width=1)
    granted.join(timeout=GUARD)
    assert not granted.is_alive()
    assert ran == [(TIMEOUT, False), (WAITED, True)]
    # And it gave the slot back afterwards.
    assert (gate.holders(WS), gate.waiting(WS), gate.subjects()) == (0, 0, 0)


def test_one_requests_waits_add_up_to_at_most_the_configured_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gate, clock = _timeout_gate(monkeypatch)
    holder, _ = _acquire(gate)
    assert holder is not None
    # First transaction of the request: its budget allows 50 ms (a quarter).
    with _gated(gate, wait_seconds=0.2, budget_seconds=0.2) as one:
        assert one.outcome == TIMEOUT and one.wait_seconds == pytest.approx(0.05)
    # Second: a large budget, but the request has 150 ms of waits left.
    with _gated(gate, wait_seconds=0.2) as two:
        assert two.outcome == TIMEOUT and two.wait_seconds == pytest.approx(0.15)
    # Third and later: nothing left, so no wait at all, however large the budget.
    for _ in range(3):
        with _gated(gate, wait_seconds=0.2) as more:
            assert (more.outcome, more.held, more.wait_seconds) == (ALLOWANCE_SPENT, False, 0.0)
    assert clock.sleeps == pytest.approx([0.05, 0.15])
    assert one.wait_seconds + two.wait_seconds == pytest.approx(0.2)
    # A free slot is still taken at once: the allowance limits waiting only.
    gate.release(WS, holder, width=1)
    with _gated(gate, wait_seconds=0.2) as free:
        assert (free.outcome, free.held) == (FREE, True)


def test_another_request_has_its_own_allowance_and_a_reused_context_starts_afresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gate, clock = _timeout_gate(monkeypatch)
    holder, _ = _acquire(gate)
    assert holder is not None
    with _gated(gate, wait_seconds=0.0625) as spent:
        assert spent.outcome == TIMEOUT
    with _gated(gate, wait_seconds=0.0625) as none_left:
        assert none_left.outcome == ALLOWANCE_SPENT
    # Another request (its own context, as every route call has): a full allowance.
    outcomes: list[str] = []

    def other_request() -> None:
        with _gated(gate, wait_seconds=0.0625) as passed:
            outcomes.append(passed.outcome)

    thread = threading.Thread(target=other_request)
    thread.start()
    thread.join(timeout=GUARD)
    assert not thread.is_alive()
    assert outcomes == [TIMEOUT]
    # The same context, played again as a new request.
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
    assert clock.sleeps == [0.0625, 0.0625, 0.0625, 0.0625]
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
