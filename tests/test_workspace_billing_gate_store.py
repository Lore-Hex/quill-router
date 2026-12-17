# ruff: noqa: F811 - shared fixtures
"""The workspace gate around the real authorize and settle transactions.

These drive the route handlers (authorize, settle, the two-commit fallback,
the drain's frozen apply) against the Spanner fake, whose transactions
conflict on a shared row the way the real ones do: a transaction that read a
counter row another transaction has since written is aborted and redone. A
short hold between a transaction's statements and its commit makes concurrent
transactions of one workspace overlap, so the test sees how many are inside
the store at once and how many are redone, with the gate off and on.

What they pin:

* with the gate on, the credit-row transactions of one workspace that hold
  its slot in this process are inside the store one at a time; a caller runs
  beside them only after waiting out the whole of its bound, and when none
  had to, nothing is redone. With it off they pile up and abort each other;
* the money is identical either way: the gate changes when a transaction
  starts, never what it writes;
* a caller over the waiter cap or past the wait bound runs as it does with
  the gate off, and is charged exactly once;
* a waiting settle goes before a waiting reserve;
* every request-path transaction that writes the credit row takes the gate,
  by name, inside the deadline it already had; nothing takes it when the
  setting is off, the transaction writes no credit row (BYOK only), the
  workspace is sharded or its shard count is not known to this process, the
  caller has no deadline (the drain) or the authorize is a strict-budget
  key's;
* what the wait costs: a near-deadline caller behind a slow holder waits at
  most a quarter of its budget at each of the four call sites, all of one
  request's waits add up to at most the configured bound, and a transaction
  that needed more than what the wait left it fails on its deadline in the
  way that call site already fails on one.

The fake holds no locks, so it cannot show Spanner's lock queue, and the
Spanner emulator runs one read-write transaction at a time, so neither can
show the production effect in seconds of lock wait. See the pull request for
what was and was not measured.
"""

from __future__ import annotations

import logging
import math
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

import pytest
from fastapi import BackgroundTasks, HTTPException
from google.api_core.exceptions import Aborted, DeadlineExceeded

from tests.fakes.spanner import FakeSpannerDatabase
from tests.test_settle_one_commit import (  # noqa: F401  (fixtures)
    INTERNAL,
    _authorize_route,
    _contend_one_commit,
    _money,
    _run_background,
    _settle_route,
    fixed_catalog,
    prod_store,
)
from trusted_router import (
    storage_gcp,
    storage_gcp_authorize,
    storage_gcp_io,
    workspace_billing_gate,
)
from trusted_router.config import Settings
from trusted_router.services import settle_outbox_drain as drain_mod
from trusted_router.services.settle_outbox_apply import ApplyOutcome, apply_frozen_settle
from trusted_router.workspace_billing_gate import (
    ALLOWANCE_SPENT,
    FREE,
    OFF,
    TIMEOUT,
    WAITED,
    WAITERS_FULL,
    FifoKeyedGate,
    GatePass,
)

WORKSPACE = "ws-one-commit"
COST = 49  # one settle of the fixed catalog route, in microdollars
HANG_GUARD_SECONDS = 120.0
# Every transaction that writes the workspace's credit row.
CREDIT_ROW_TAGS = frozenset({
    "tr_authorize", "tr_settle_one_commit", "tr_refund_one_commit", "tr_finalize",
    "tr_refund_finalize",
})


def _gate_settings(**overrides: Any) -> Settings:
    options: dict[str, Any] = {
        "environment": "test", "service_surface": "internal",
        "workspace_billing_gate_width": 1,
        # The longest bound the setting allows. Each wait is also held to a
        # quarter of the Spanner budget its caller has left (five seconds for
        # a reserve, 1.25 for a one-commit settle). Both are counted on the
        # clock the test installs (_install_fake_clock), so a stalled runner
        # sends no waiting caller around.
        "workspace_billing_gate_wait_ms": 5000,
    }
    options.update(overrides)
    return Settings(**options)


@pytest.fixture(autouse=True)
def fresh_gate(monkeypatch: pytest.MonkeyPatch) -> Iterator[FifoKeyedGate]:
    """Each test gets its own gate, so a failure cannot leave a slot behind,
    and starts as a new request with its full allowance of waits, which it
    leaves to the next one too: its own are counted on its own clock."""
    gate = FifoKeyedGate()
    monkeypatch.setattr(workspace_billing_gate, "WORKSPACE_GATE", gate)
    workspace_billing_gate.forget_request_waits()
    yield gate
    workspace_billing_gate.forget_request_waits()


class _TimeProxy:
    """Replace monotonic() on a module's time attribute without touching stdlib time.
    A sleep, as between two attempts, takes its time on that clock."""

    def __init__(self, clock: Callable[[], float], advance: Callable[[float], None]) -> None:
        self._clock = clock
        self._advance = advance

    def monotonic(self) -> float:
        return self._clock()

    def sleep(self, seconds: float) -> None:
        assert seconds >= 0
        self._advance(seconds)

    def __getattr__(self, name: str) -> Any:
        # What a call took, for its metrics, and the time of day. No limit is
        # measured on any clock but the one above.
        assert name in ("perf_counter", "time"), f"time.{name} is not on the test's clock"
        return getattr(time, name)


def _install_fake_clock(
    patch: pytest.MonkeyPatch,
    gate: FifoKeyedGate,
    store: Any = None,
    *,
    expire_waits: bool = False,
    on_waiter: Callable[[bool], None] | None = None,
    on_wait: Callable[[float | None], None] | None = None,
) -> tuple[list[float], list[float | None]]:
    now = [1000.53125]
    waits: list[float | None] = []
    lock = threading.Lock()

    def clock() -> float:
        with lock:
            return now[0]

    def advance(seconds: float) -> None:
        with lock:
            now[0] += seconds

    real_waiter = workspace_billing_gate._Waiter
    events: list[threading.Event] = []

    def make_waiter(*, first: bool = False) -> Any:
        """The gate's own waiter, its wait alone controlled."""
        waiter = real_waiter(first=first)
        event = waiter.event

        def wait(timeout: float | None = None) -> bool:
            with lock:
                waits.append(timeout)
            if on_wait is not None:
                on_wait(timeout)
            assert timeout is not None, "a wait for a slot has a limit"
            if event.is_set():
                return True
            if expire_waits:
                with lock:
                    target = now[0] + timeout
                    while target - now[0] < timeout:
                        target = math.nextafter(target, math.inf)
                    now[0] = target
                return False
            return threading.Event.wait(event, HANG_GUARD_SECONDS)

        with lock:
            assert all(event is not other for other in events), "a waiter is woken with another"
            events.append(event)
        patch.setattr(event, "wait", wait)
        if on_waiter is not None:
            on_waiter(first)
        return waiter

    proxy = _TimeProxy(clock, advance)
    patch.setattr(storage_gcp, "time", proxy)
    patch.setattr(storage_gcp_io, "time", proxy)
    patch.setattr(workspace_billing_gate, "time", proxy)
    patch.setattr(workspace_billing_gate, "_Waiter", make_waiter)
    # Each has the clock that its callers' limits are on, until the test moves it.
    assert gate._clock is time.monotonic
    patch.setattr(gate, "_clock", clock)
    if store is not None:
        assert store._credit_shard_counts._clock is time.monotonic
        patch.setattr(store._credit_shard_counts, "_clock", clock)
    return now, waits


@dataclass(frozen=True)
class GateCall:
    """One call to ``FifoKeyedGate.acquire``: the wait bound it was given,
    how long it took on the monotonic clock, how it got past, whether it
    was a ``first`` caller (every kind but a reserve), whether it was handed
    a slot token, and the limit of each wait it made for one."""

    bound: float
    elapsed: float
    passed: GatePass
    first: bool
    has_token: bool
    limits: tuple[float | None, ...] = ()


@dataclass
class RowTraffic:
    """How many of the credit-row transactions are inside the fake at once.

    ``on_hold`` is called between a transaction's statements and its commit,
    the window in which the real transaction holds its row. Once
    ``watch`` is given the gate, the transactions whose caller holds one of
    its slots are counted apart from those that run without one.
    """

    on_hold: Callable[[str], None] | None = None
    on_behind_gate_overlap: Callable[[], None] | None = None
    inside: int = 0
    peak: int = 0
    # Of those inside, the ones whose caller holds a slot: what the gate
    # promises is about these.
    inside_behind_gate: int = 0
    peak_behind_gate: int = 0
    attempts: Counter[str] = field(default_factory=Counter)
    finished: Counter[str] = field(default_factory=Counter)
    # The slot tokens each thread holds.
    holding: dict[int, set[int]] = field(default_factory=dict)
    # Every call to the gate: the wait bound it was given, how long it took
    # on the monotonic clock, and how it got past.
    passes: list[GateCall] = field(default_factory=list)
    # The limits of the waits each thread's present call has made.
    limits: dict[int, list[float | None]] = field(default_factory=dict)
    # A thread's call that got no slot, until its transaction runs.
    pending_around: dict[int, GateCall] = field(default_factory=dict)
    # For each transaction that ran without a slot, its tag and the call its
    # own thread made just before that got none (None: it made no such call).
    ungated: list[tuple[str, GateCall | None]] = field(default_factory=list)
    # Calls that got no slot and whose transaction never ran without one:
    # the thread called the gate again, or left the gate, first.
    unused_around: list[GateCall] = field(default_factory=list)
    lock: Any = field(default_factory=threading.Lock)

    def set_aside(self) -> None:
        """Move this thread's call that got no slot, if any, to
        ``unused_around``: no transaction of its own used it."""
        with self.lock:
            call = self.pending_around.pop(threading.get_ident(), None)
            if call is not None:
                self.unused_around.append(call)

    def waiting(self, limit: float | None) -> None:
        """This thread's call to the gate begins a wait of at most ``limit``."""
        with self.lock:
            self.limits.setdefault(threading.get_ident(), []).append(limit)

    def install(self, patch: pytest.MonkeyPatch) -> None:
        original = FakeSpannerDatabase.run_in_transaction
        traffic = self

        def run(database: Any, fn: Any, **kwargs: Any) -> Any:
            tag = kwargs.get("transaction_tag")
            if tag not in CREDIT_ROW_TAGS:
                return original(database, fn, **kwargs)

            def held(txn: Any) -> Any:
                with traffic.lock:
                    traffic.attempts[tag] += 1
                result = fn(txn)
                if traffic.on_hold is not None:
                    traffic.on_hold(tag)
                return result

            with traffic.lock:
                thread = threading.get_ident()
                behind = bool(traffic.holding.get(thread))
                traffic.inside += 1
                traffic.peak = max(traffic.peak, traffic.inside)
                if behind:
                    traffic.inside_behind_gate += 1
                    traffic.peak_behind_gate = max(
                        traffic.peak_behind_gate, traffic.inside_behind_gate,
                    )
                    if traffic.peak_behind_gate > 1 and traffic.on_behind_gate_overlap is not None:
                        traffic.on_behind_gate_overlap()
                else:
                    traffic.ungated.append((tag, traffic.pending_around.pop(thread, None)))
            try:
                return original(database, held, **kwargs)
            finally:
                with traffic.lock:
                    traffic.inside -= 1
                    if behind:
                        traffic.inside_behind_gate -= 1
                    traffic.finished[tag] += 1

        patch.setattr(FakeSpannerDatabase, "run_in_transaction", run)

    def watch(self, patch: pytest.MonkeyPatch, gate: FifoKeyedGate) -> None:
        """Note which slot tokens each thread holds, from when ``gate`` hands
        one over until it is given back, and for each call the bound it was
        given (as ``gate.acquire`` received it) and how long it took. A call
        that got no slot is matched to the next transaction its own thread
        runs, before that thread calls the gate again or leaves the gate's
        ``with``. The gate's own behaviour is unchanged."""
        acquire, release = gate.acquire, gate.release
        enter_gate = storage_gcp.workspace_billing_gate
        traffic = self

        @contextmanager
        def entered(*args: Any, **kwargs: Any) -> Iterator[GatePass]:
            try:
                with enter_gate(*args, **kwargs) as passed:
                    yield passed
            finally:
                traffic.set_aside()

        def acquired(subject: str, **bounds: Any) -> tuple[int | None, GatePass]:
            traffic.set_aside()
            began = gate._clock()
            token, passed = acquire(subject, **bounds)
            with traffic.lock:
                thread = threading.get_ident()
                call = GateCall(
                    bounds["wait_seconds"], gate._clock() - began, passed,
                    bool(bounds.get("first", False)), token is not None,
                    tuple(traffic.limits.pop(thread, ())),
                )
                traffic.passes.append(call)
                if token is not None:
                    traffic.holding.setdefault(thread, set()).add(token)
                else:
                    traffic.pending_around[thread] = call
            return token, passed

        def released(subject: str, token: int, **bounds: Any) -> None:
            with traffic.lock:
                tokens = traffic.holding.get(threading.get_ident(), set())
                tokens.discard(token)
                if not tokens:
                    traffic.holding.pop(threading.get_ident(), None)
            release(subject, token, **bounds)

        patch.setattr(gate, "acquire", acquired)
        patch.setattr(gate, "release", released)
        patch.setattr(storage_gcp, "workspace_billing_gate", entered)

    @property
    def redone(self) -> int:
        """Attempts beyond one per transaction: each is an abort and a redo."""
        return sum(self.attempts.values()) - sum(self.finished.values())


def _burst(
    key: Any, *, workers: int, rounds: int, label: str,
) -> tuple[list[dict[str, Any]], list[BackgroundTasks]]:
    """``workers`` clients of one workspace, each authorizing then settling
    ``rounds`` requests back to back, all started together."""
    start = threading.Barrier(workers, timeout=HANG_GUARD_SECONDS)
    settled: list[dict[str, Any]] = []
    background: list[BackgroundTasks] = []
    lock = threading.Lock()

    def client(index: int) -> None:
        start.wait(timeout=HANG_GUARD_SECONDS)
        for round_index in range(rounds):
            # Each request has its own allowance of waits, as each request
            # does in production (its own context); one thread plays several.
            # The settle is a request of its own, apart from its reserve.
            workspace_billing_gate.forget_request_waits()
            authorized = _authorize_route(key, f"gate-{label}-{index}-{round_index}")
            workspace_billing_gate.forget_request_waits()
            data, tasks = _settle_route(authorized)
            with lock:
                settled.append(data)
                background.append(tasks)

    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for future in [pool.submit(client, index) for index in range(workers)]:
                future.result(timeout=HANG_GUARD_SECONDS)
    finally:
        start.abort()
    return settled, background


def _gate_lines(caplog: pytest.LogCaptureFixture) -> Counter[tuple[str, str]]:
    return Counter(
        (record.outcome, record.kind)  # type: ignore[attr-defined]
        for record in caplog.records
        if getattr(record, "metric", None) == "workspace_billing_gate"
    )


def _assert_charged_exactly_once(
    db: FakeSpannerDatabase, key: Any, settled: list[dict[str, Any]], requests: int,
) -> None:
    assert len(settled) == requests
    assert all(data["settled"] is True and data["disposition"] == "finalized" for data in settled)
    assert all(data["cost_microdollars"] == COST for data in settled)
    # Usage is the sum of the charges, and every hold is released, on both
    # the workspace's credit row and the key's cap row.
    assert _money(db, WORKSPACE, key.hash) == (COST * requests, 0, COST * requests, 0)
    rows = [row for (_aid, kind), row in db.settle_outbox.items() if kind == "settle"]
    assert len(rows) == requests
    assert all((row["status"], row["attempts"]) == ("done", 1) for row in rows)
    assert all(reservation["settled"] for reservation in db.reservations.values())
    assert len(db.generation_records) == requests


@pytest.mark.parametrize("gate_on", [False, True], ids=["gate_off", "gate_on"])
def test_one_workspaces_burst_runs_one_credit_row_transaction_at_a_time_behind_the_gate(
    prod_store: tuple[Any, FakeSpannerDatabase, Any],
    fresh_gate: FifoKeyedGate,
    caplog: pytest.LogCaptureFixture,
    gate_on: bool,
) -> None:
    store, db, key = prod_store
    workers, rounds = 8, 3
    store.trust_settings = _gate_settings(workspace_billing_gate_width=1 if gate_on else 0)
    caplog.set_level(logging.INFO, logger=workspace_billing_gate.__name__)
    auth_waited = threading.Event()
    settle_waited = threading.Event()
    overlap = threading.Barrier(2, timeout=HANG_GUARD_SECONDS)
    hold_lock = threading.Lock()
    auth_seen = [0]
    overlap_seen = [0]

    def on_hold(tag: str) -> None:
        if tag != "tr_authorize":
            return
        if gate_on:
            with hold_lock:
                auth_seen[0] += 1
                which = auth_seen[0]
            if which == 1:
                assert auth_waited.wait(timeout=HANG_GUARD_SECONDS)
            elif which == 2:
                assert settle_waited.wait(timeout=HANG_GUARD_SECONDS)
            return
        with hold_lock:
            if overlap_seen[0] >= 2:
                return
            overlap_seen[0] += 1
        overlap.wait(timeout=HANG_GUARD_SECONDS)

    def release_holds() -> None:
        auth_waited.set()
        settle_waited.set()

    traffic = RowTraffic(on_hold=on_hold, on_behind_gate_overlap=release_holds)
    with pytest.MonkeyPatch.context() as patch:
        _install_fake_clock(
            patch, fresh_gate, store,
            on_waiter=lambda first: (settle_waited if first else auth_waited).set(),
            on_wait=traffic.waiting,
        )
        traffic.install(patch)
        traffic.watch(patch, fresh_gate)
        try:
            settled, background = _burst(key, workers=workers, rounds=rounds, label="burst")
        finally:
            release_holds()
            overlap.abort()
    for tasks in background:
        _run_background(tasks)

    # The money does not depend on the gate.
    _assert_charged_exactly_once(db, key, settled, workers * rounds)
    assert traffic.finished["tr_authorize"] == traffic.finished["tr_settle_one_commit"] == 24
    lines = _gate_lines(caplog)
    if gate_on:
        # Every credit-row transaction called the gate exactly once, and each
        # call was handed a slot token exactly when it reported holding one.
        assert len(traffic.passes) == sum(traffic.finished.values())
        assert all(call.has_token == call.passed.held for call in traffic.passes)
        # Behind the gate, one at a time: no two transactions whose callers
        # held the workspace's slot were ever inside the store together.
        assert traffic.peak_behind_gate == 1
        assert all(call.passed.held for call in traffic.passes)
        # Each had the whole of its own bound to wait, however many were ahead
        # of it: five seconds for a reserve, and for a settle a quarter of its
        # budget. One that found the slot free did not wait.
        assert {(call.first, call.bound) for call in traffic.passes} == {(False, 5.0), (True, 1.25)}
        assert all(
            call.limits == ((call.bound,) if call.passed.outcome == WAITED else ())
            for call in traffic.passes
        )
        assert not traffic.ungated and not traffic.pending_around and not traffic.unused_around
        assert set(lines) == {(WAITED, "authorize"), (WAITED, "settle_one_commit")}
        assert traffic.redone == 0
    else:
        # Eight clients' transactions pile up on the one row and abort each
        # other; the gate wrote nothing because it was never entered.
        assert traffic.peak > 1
        assert traffic.redone > 0
        assert not lines
        assert not traffic.passes
    # No slot or waiter is left behind either way.
    assert (fresh_gate.subjects(), fresh_gate.total_waiting()) == (0, 0)


def test_a_caller_over_the_waiter_cap_runs_at_once_and_is_charged_once(
    prod_store: tuple[Any, FakeSpannerDatabase, Any],
    fresh_gate: FifoKeyedGate,
    caplog: pytest.LogCaptureFixture,
) -> None:
    store, db, key = prod_store
    # One holder and one waiter per workspace, both in place before the burst:
    # every transaction of eight clients finds the waiters full and goes
    # around the gate at once, exactly as it runs with the gate off.
    #
    # The holder and the waiter are this test's, not two of the burst's own
    # transactions. When they were, the waiter's outcome depended on the
    # runner's speed: the holder's transaction runs beside the callers that
    # went around and is aborted and redone by them, and on a loaded CI
    # runner each attempt took hundreds of milliseconds, so the holder could
    # outlast the waiter's bound (seconds) and the waiter went around as a
    # timeout. That is the gate working as designed and is pinned by the
    # wait-bound tests below; here nothing waits, so time decides nothing.
    store.trust_settings = _gate_settings(workspace_billing_gate_max_waiters=1)
    caplog.set_level(logging.INFO, logger=workspace_billing_gate.__name__)
    parked: dict[str, tuple[int | None, GatePass]] = {}
    overlap = threading.Barrier(2, timeout=HANG_GUARD_SECONDS)
    overlap_lock = threading.Lock()
    overlap_seen = [0]

    def on_hold(tag: str) -> None:
        if tag != "tr_authorize":
            return
        with overlap_lock:
            if overlap_seen[0] >= 2:
                return
            overlap_seen[0] += 1
        overlap.wait(timeout=HANG_GUARD_SECONDS)

    traffic = RowTraffic(on_hold=on_hold)
    waiting = threading.Semaphore(0)  # One for each wait begun.
    with pytest.MonkeyPatch.context() as patch:
        _install_fake_clock(patch, fresh_gate, store, on_wait=lambda _limit: waiting.release())
        holder, _passed = fresh_gate.acquire(
            WORKSPACE, width=1, max_waiters=1, wait_seconds=HANG_GUARD_SECONDS,
        )
        assert holder is not None

        def park() -> None:
            # Served when the holder releases, below; the bound only ends the
            # thread if the test fails before that.
            parked["turn"] = fresh_gate.acquire(
                WORKSPACE, width=1, max_waiters=1, wait_seconds=HANG_GUARD_SECONDS,
            )

        waiter = threading.Thread(target=park, daemon=True)
        waiter.start()
        try:
            assert waiting.acquire(timeout=HANG_GUARD_SECONDS), "the waiter never parked"
            assert fresh_gate.waiting(WORKSPACE) == 1
            traffic.install(patch)
            settled, background = _burst(key, workers=8, rounds=2, label="cap")
        finally:
            overlap.abort()
            fresh_gate.release(WORKSPACE, holder, width=1)
            waiter.join(timeout=HANG_GUARD_SECONDS)
    token, turn = parked["turn"]
    assert (turn.outcome, token is not None) == (WAITED, True)
    fresh_gate.release(WORKSPACE, token, width=1)
    for tasks in background:
        _run_background(tasks)
    _assert_charged_exactly_once(db, key, settled, 16)
    lines = _gate_lines(caplog)
    # Every gated transaction of the burst went around at once: none waited,
    # so none could time out.
    assert {outcome for outcome, _kind in lines} == {WAITERS_FULL}
    assert TIMEOUT not in {outcome for outcome, _kind in lines}
    assert {kind for _outcome, kind in lines} == {"authorize", "settle_one_commit"}
    assert all(
        record.value == 0  # type: ignore[attr-defined]
        for record in caplog.records
        if getattr(record, "metric", None) == "workspace_billing_gate"
    )
    assert traffic.peak > 1
    assert (fresh_gate.subjects(), fresh_gate.total_waiting()) == (0, 0)


def test_a_waiting_settle_goes_before_a_reserve_that_arrived_first(
    prod_store: tuple[Any, FakeSpannerDatabase, Any],
    fresh_gate: FifoKeyedGate,
    caplog: pytest.LogCaptureFixture,
) -> None:
    store, db, key = prod_store
    store.trust_settings = _gate_settings()
    authorized = _authorize_route(key, "gate-order-settle")
    caplog.set_level(logging.INFO, logger=workspace_billing_gate.__name__)
    caplog.clear()
    order: list[str | None] = []
    original = FakeSpannerDatabase.run_in_transaction

    def run(database: Any, fn: Any, **kwargs: Any) -> Any:
        if kwargs.get("transaction_tag") in CREDIT_ROW_TAGS:
            order.append(kwargs.get("transaction_tag"))
        return original(database, fn, **kwargs)

    results: dict[str, Any] = {}
    started: list[threading.Thread] = []
    released = False
    waiting = threading.Semaphore(0)  # One for each wait begun.
    with pytest.MonkeyPatch.context() as patch:
        _install_fake_clock(patch, fresh_gate, store, on_wait=lambda _limit: waiting.release())
        store._credit_shard_counts._put(WORKSPACE, 1)
        # Another of the workspace's transactions holds the slot.
        holder, _passed = fresh_gate.acquire(
            WORKSPACE, width=1, max_waiters=8, wait_seconds=HANG_GUARD_SECONDS,
        )
        assert holder is not None
        patch.setattr(FakeSpannerDatabase, "run_in_transaction", run)
        try:
            reserve = threading.Thread(
                target=lambda: results.__setitem__(
                    "reserve", _authorize_route(key, "gate-order-reserve"),
                ),
            )
            reserve.start()
            started.append(reserve)
            assert waiting.acquire(timeout=HANG_GUARD_SECONDS)
            assert fresh_gate.waiting(WORKSPACE) == 1
            settle = threading.Thread(
                target=lambda: results.__setitem__("settle", _settle_route(authorized)[0]),
            )
            settle.start()
            started.append(settle)
            assert waiting.acquire(timeout=HANG_GUARD_SECONDS)
            assert fresh_gate.waiting(WORKSPACE) == 2
            assert order == []  # both are waiting; neither has started
            fresh_gate.release(WORKSPACE, holder, width=1)
            released = True
        finally:
            # Whatever failed above, give the slot back and wait for both
            # callers here, so neither wakes later against another test's
            # store.
            if not released:
                fresh_gate.release(WORKSPACE, holder, width=1)
            for thread in started:
                thread.join(timeout=HANG_GUARD_SECONDS)
        assert not any(thread.is_alive() for thread in started)
    # The reserve arrived first; the settle started first.
    assert order == ["tr_settle_one_commit", "tr_authorize"]
    # Both were handed the slot after waiting for it; neither went around.
    assert _gate_lines(caplog) == Counter({
        (WAITED, "settle_one_commit"): 1, (WAITED, "authorize"): 1,
    })
    assert results["settle"]["settled"] is True and results["reserve"]["authorization_id"]
    assert _money(db, WORKSPACE, key.hash)[0] == COST
    assert (fresh_gate.subjects(), fresh_gate.total_waiting()) == (0, 0)


def test_a_caller_past_the_wait_bound_runs_as_before_and_is_charged_once(
    prod_store: tuple[Any, FakeSpannerDatabase, Any],
    fresh_gate: FifoKeyedGate,
    caplog: pytest.LogCaptureFixture,
) -> None:
    store, db, key = prod_store
    store.trust_settings = _gate_settings(workspace_billing_gate_wait_ms=20)
    caplog.set_level(logging.INFO, logger=workspace_billing_gate.__name__)
    first = _authorize_route(key, "gate-bound-first")
    second = _authorize_route(key, "gate-bound-second")
    caplog.clear()
    inside = threading.Event()
    release = threading.Event()
    original = FakeSpannerDatabase.run_in_transaction
    slow_once = [True]

    def run(database: Any, fn: Any, **kwargs: Any) -> Any:
        if kwargs.get("transaction_tag") == "tr_settle_one_commit" and slow_once[0]:
            slow_once[0] = False
            inside.set()
            # The first settle sits on the row until after the second returns.
            assert release.wait(timeout=HANG_GUARD_SECONDS)
        return original(database, fn, **kwargs)

    results: dict[str, dict[str, Any]] = {}
    with pytest.MonkeyPatch.context() as patch:
        _now, waits = _install_fake_clock(patch, fresh_gate, store, expire_waits=True)
        store._credit_shard_counts._put(WORKSPACE, 1)
        patch.setattr(FakeSpannerDatabase, "run_in_transaction", run)
        slow = threading.Thread(
            target=lambda: results.__setitem__("first", _settle_route(first)[0]),
        )
        slow.start()
        try:
            assert inside.wait(timeout=HANG_GUARD_SECONDS)
            results["second"], _tasks = _settle_route(second)
            # Settled without the slot while the first settle still held it.
            assert not release.is_set()
        finally:
            release.set()
            slow.join(timeout=HANG_GUARD_SECONDS)
        assert not slow.is_alive()
    assert waits == [pytest.approx(0.02)]
    assert _gate_lines(caplog) == Counter({(TIMEOUT, "settle_one_commit"): 1})
    assert all(data["settled"] is True for data in results.values())
    assert _money(db, WORKSPACE, key.hash) == (2 * COST, 0, 2 * COST, 0)
    assert (fresh_gate.subjects(), fresh_gate.total_waiting()) == (0, 0)


@contextmanager
def _recorded_gate(
    patch: pytest.MonkeyPatch, seen: list[tuple[str, str, float]],
    first: dict[str, bool] | None = None,
) -> Iterator[None]:
    """Replace the gate with one that only records who entered it."""

    @contextmanager
    def record(workspace_id: str, *, kind: str, budget_seconds: float, **bounds: Any) -> Iterator[GatePass]:
        seen.append((workspace_id, kind, budget_seconds))
        if first is not None:
            first[kind] = bounds["first"]
        yield GatePass(FREE, held=True)

    patch.setattr(storage_gcp, "workspace_billing_gate", record)
    yield


def test_every_credit_row_transaction_takes_the_gate_inside_its_own_budget(
    prod_store: tuple[Any, FakeSpannerDatabase, Any],
    fresh_gate: FifoKeyedGate,
) -> None:
    store, db, key = prod_store
    store.trust_settings = _gate_settings()
    seen: list[tuple[str, str, float]] = []
    first: dict[str, bool] = {}
    with pytest.MonkeyPatch.context() as patch, _recorded_gate(patch, seen, first):
        now, _waits = _install_fake_clock(patch, fresh_gate, store)
        # The ordinary request: a reserve, then the one-commit settle.
        authorized = _authorize_route(key, "gate-kinds-one-commit")
        data, tasks = _settle_route(authorized)
        _run_background(tasks)
        assert data["disposition"] == "finalized"
        assert [(ws, kind) for ws, kind, _budget in seen] == [
            (WORKSPACE, "authorize"), (WORKSPACE, "settle_one_commit"),
        ]
        # The wait is spent inside the budget the transaction already had:
        # the route's 20 seconds for the reserve, the attempt's 5 for the
        # one-commit settle.
        (_ws, _kind, authorize_budget), (_ws2, _kind2, settle_budget) = seen
        assert authorize_budget == pytest.approx(20.0)
        assert settle_budget == pytest.approx(5.0)

        # A one-commit settle that loses to the store, with the deferral off:
        # the two-commit finalize takes the gate too.
        seen.clear()
        authorized = _authorize_route(key, "gate-kinds-two-commit")
        inline = INTERNAL.model_copy(update={"settle_contention_defers_to_drain": False})
        with pytest.MonkeyPatch.context() as contended:
            _contend_one_commit(contended, Aborted("wounded on the credit row"))
            data, tasks = _settle_route(authorized, settings=inline)
            _run_background(tasks)
        assert data["disposition"] == "finalized"
        assert [kind for _ws, kind, _budget in seen] == [
            "authorize", "settle_one_commit", "finalize",
        ]

        # The same loss with the deferral on leaves the intent to a frozen
        # apply. Run inside a deadline, as the snapshot settle runs it (two
        # seconds), the frozen apply takes the gate.
        seen.clear()
        authorized = _authorize_route(key, "gate-kinds-frozen")
        with pytest.MonkeyPatch.context() as contended:
            _contend_one_commit(contended, Aborted("wounded on the credit row"))
            data, tasks = _settle_route(authorized)
            _run_background(tasks)
        assert data["disposition"] == "intent_durable"
        row = drain_mod.spanner_settle_outbox().get(authorized["authorization_id"], "settle")
        assert row is not None
        with storage_gcp_io.spanner_rpc_deadline(now[0] + 2):
            assert apply_frozen_settle(row) == ApplyOutcome.SETTLED_NOW
        assert [kind for _ws, kind, _budget in seen] == [
            "authorize", "settle_one_commit", "frozen_finalize",
        ]
        assert seen[-1][2] == pytest.approx(2.0)
        assert {ws for ws, _kind, _budget in seen} == {WORKSPACE}

        # The drain has no deadline to wait inside: a wait there would be
        # extra time, and its applies already take turns. It is not gated.
        seen.clear()
        authorized = _authorize_route(key, "gate-kinds-drain")
        with pytest.MonkeyPatch.context() as contended:
            _contend_one_commit(contended, Aborted("wounded on the credit row"))
            data, tasks = _settle_route(authorized)
            _run_background(tasks)
        assert data["disposition"] == "intent_durable"
        drained = drain_mod.drain_settle_outbox(10)["outcomes"]
        # This request's intent, and the replay of the one applied above.
        assert drained[ApplyOutcome.SETTLED_NOW] == 1 and sum(drained.values()) == 2
        assert [kind for _ws, kind, _budget in seen] == ["authorize", "settle_one_commit"]
    # Everything that completes a request waits ahead of a reserve.
    assert first == {
        "authorize": False, "settle_one_commit": True, "finalize": True, "frozen_finalize": True,
    }
    assert _money(db, WORKSPACE, key.hash) == (4 * COST, 0, 4 * COST, 0)


def test_a_refund_takes_the_gate(
    prod_store: tuple[Any, FakeSpannerDatabase, Any], fresh_gate: FifoKeyedGate,
) -> None:
    store, db, key = prod_store
    store.trust_settings = _gate_settings()
    seen: list[tuple[str, str, float]] = []
    with pytest.MonkeyPatch.context() as patch, _recorded_gate(patch, seen):
        _install_fake_clock(patch, fresh_gate, store)
        authorized = _authorize_route(key, "gate-kinds-refund")
        data, tasks = _settle_route(authorized, success=False)
        _run_background(tasks)
    # The refund's one commit (tr_refund_one_commit) releases the hold and
    # books nothing, through the same store method and the same gate.
    assert data["settled"] is True
    assert [kind for _ws, kind, _budget in seen] == ["authorize", "settle_one_commit"]
    assert _money(db, WORKSPACE, key.hash) == (0, 0, 0, 0)


def test_nothing_takes_the_gate_unless_it_is_known_to_write_the_one_credit_row(
    prod_store: tuple[Any, FakeSpannerDatabase, Any], fresh_gate: FifoKeyedGate,
) -> None:
    store, _db, key = prod_store
    seen: list[tuple[str, str, float]] = []

    @storage_gcp_io.spanner_rpc_budget(20.0)
    def in_a_request(workspace_id: str | None, kind: str, *, writes: bool = True) -> str:
        with store._credit_row_gate(workspace_id, kind, writes_credit_row=writes) as turn:
            assert turn.wait_seconds == 0.0
            return turn.outcome

    with pytest.MonkeyPatch.context() as patch, _recorded_gate(patch, seen):
        _install_fake_clock(patch, fresh_gate, store)
        store._credit_shard_counts._put(WORKSPACE, 1)
        # No settings at all (a store built without them) and the default
        # setting both leave the gate out.
        for settings in (None, Settings(environment="test", service_surface="internal")):
            store.trust_settings = settings
            assert in_a_request(WORKSPACE, "authorize") == OFF
        data, tasks = _settle_route(_authorize_route(key, "gate-off"))
        _run_background(tasks)
        assert data["disposition"] == "finalized" and seen == []

        store.trust_settings = _gate_settings()
        # No workspace to key on (a finalize without its authorization).
        assert in_a_request(None, "frozen_finalize") == OFF
        # A transaction that writes no credit row has no row to take turns on.
        assert in_a_request(WORKSPACE, "authorize", writes=False) == OFF
        # A workspace this process knows to be sharded spreads its
        # transactions over rows by design: it is left alone.
        store._credit_shard_counts._put(WORKSPACE, 4)
        assert in_a_request(WORKSPACE, "authorize") == OFF
        # A count this process has not loaded (or whose cache entry expired)
        # is not guessed: the workspace may be sharded. The peek never loads.
        store._credit_shard_counts.invalidate(WORKSPACE)
        assert in_a_request(WORKSPACE, "finalize") == OFF
        assert store._credit_shard_counts.peek(WORKSPACE) is None
        # A caller with no Spanner deadline has nothing to wait inside.
        store._credit_shard_counts._put(WORKSPACE, 1)
        with store._credit_row_gate(WORKSPACE, "frozen_finalize", writes_credit_row=True) as turn:
            assert turn.outcome == OFF
        assert seen == []
        # Known to have exactly one credit shard, writing it, inside a
        # deadline: gated.
        assert in_a_request(WORKSPACE, "authorize") == FREE
        assert in_a_request(WORKSPACE, "finalize") == FREE
        assert [kind for _ws, kind, _budget in seen] == ["authorize", "finalize"]


def test_a_settle_is_never_gated_on_a_guess_about_the_shard_count(
    prod_store: tuple[Any, FakeSpannerDatabase, Any],
    fresh_gate: FifoKeyedGate,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An instance that has not loaded the workspace's shard count (it only
    sees its settles, or the cache entry expired) must not make two settles
    of a sharded workspace, on different rows, take turns: the one behind
    would lose part of its budget for nothing. Unknown means not gated."""
    store, db, key = prod_store
    store.trust_settings = _gate_settings()
    caplog.set_level(logging.INFO, logger=workspace_billing_gate.__name__)
    authorized = [_authorize_route(key, f"gate-unknown-{index}") for index in range(3)]
    with pytest.MonkeyPatch.context() as patch:
        _now, waits = _install_fake_clock(patch, fresh_gate, store, expire_waits=True)
        # Another settle of the workspace holds the slot for the whole test, as a
        # slow settle on another shard would.
        holder, _passed = fresh_gate.acquire(
            WORKSPACE, width=1, max_waiters=8, wait_seconds=HANG_GUARD_SECONDS,
        )
        assert holder is not None
        caplog.clear()

        def settle(index: int) -> None:
            data, tasks = _settle_route(authorized[index])
            _run_background(tasks)
            assert data["disposition"] == "finalized"

        # The cache entry has expired on this instance: not gated, no wait.
        store._credit_shard_counts.invalidate(WORKSPACE)
        settle(0)
        assert waits == []
        # Known to be sharded: not gated either.
        store._credit_shard_counts._put(WORKSPACE, 4)
        settle(1)
        assert waits == []
        assert not _gate_lines(caplog)
        # Only once the process knows there is one credit row does the settle
        # wait for the holder (a quarter of the attempt's five seconds).
        store._credit_shard_counts._put(WORKSPACE, 1)
        settle(2)
        assert waits == [pytest.approx(1.25)]
        fresh_gate.release(WORKSPACE, holder, width=1)
    assert _gate_lines(caplog) == Counter({(TIMEOUT, "settle_one_commit"): 1})
    assert _money(db, WORKSPACE, key.hash) == (3 * COST, 0, 3 * COST, 0)


def test_a_byok_only_request_writes_no_credit_row_and_is_never_gated(
    prod_store: tuple[Any, FakeSpannerDatabase, Any],
    fresh_gate: FifoKeyedGate,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import datetime as dt

    store, _db, key = prod_store
    store.trust_settings = _gate_settings()
    with pytest.MonkeyPatch.context() as patch:
        _now, waits = _install_fake_clock(patch, fresh_gate, store, expire_waits=True)
        store._credit_shard_counts._put(WORKSPACE, 1)
        caplog.set_level(logging.INFO, logger=workspace_billing_gate.__name__)
        # Another of the workspace's transactions holds the slot throughout.
        holder, _passed = fresh_gate.acquire(
            WORKSPACE, width=1, max_waiters=8, wait_seconds=HANG_GUARD_SECONDS,
        )
        assert holder is not None

        @storage_gcp_io.spanner_rpc_budget(20.0)
        def request(*, credit: bool) -> Any:
            usage = "Credits" if credit else "BYOK"
            outcome, authorization = store.authorize_gateway_typed(
                workspace_id=WORKSPACE, key_hash=key.hash, estimate=10,
                has_credit_candidate=credit, reservation_usage_type=usage,
                model_id="anthropic/claude-opus-4.7", provider="anthropic",
                requested_model_id="anthropic/claude-opus-4.7",
                candidate_model_ids=["anthropic/claude-opus-4.7"], region="us",
                endpoint_id="anthropic/claude-opus-4.7@anthropic/byok",
                candidate_endpoint_ids=["anthropic/claude-opus-4.7@anthropic/byok"],
                idempotency_key=None, idempotency_fingerprint=None,
                expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
            )
            assert authorization is not None, outcome
            result = store.typed_finalize_gateway_authorization_result(
                authorization.id, success=True, actual_microdollars=0 if not credit else 5,
                selected_usage_type=usage,
            )
            assert result.finalized is True
            return authorization

        # A BYOK-only reserve and its settle: no credit held, nothing waits,
        # nothing is written about the gate, although the slot is taken.
        authorization = request(credit=False)
        assert str(authorization.usage_type) == "BYOK"
        assert waits == []
        assert not _gate_lines(caplog)
        # The same request on credit does wait for the holder, spending its
        # 60 ms allowance on authorize and leaving finalize with ALLOWANCE_SPENT.
        store.trust_settings = _gate_settings(workspace_billing_gate_wait_ms=60)
        workspace_billing_gate.forget_request_waits()
        request(credit=True)
        assert waits == [pytest.approx(0.06)]
        lines = _gate_lines(caplog)
        assert lines == Counter({(TIMEOUT, "authorize"): 1, (ALLOWANCE_SPENT, "finalize"): 1})
        fresh_gate.release(WORKSPACE, holder, width=1)


def test_the_wait_never_exceeds_a_quarter_of_the_budget_the_transaction_has_left(
    prod_store: tuple[Any, FakeSpannerDatabase, Any],
    fresh_gate: FifoKeyedGate,
) -> None:
    store, _db, _key = prod_store
    store.trust_settings = _gate_settings()
    with pytest.MonkeyPatch.context() as patch:
        _now, waits = _install_fake_clock(patch, fresh_gate, store, expire_waits=True)
        store._credit_shard_counts._put(WORKSPACE, 1)
        holder, _passed = fresh_gate.acquire(
            WORKSPACE, width=1, max_waiters=8, wait_seconds=HANG_GUARD_SECONDS,
        )
        assert holder is not None

        @storage_gcp_io.spanner_rpc_budget(0.4)
        def transaction_with_400_ms_left() -> tuple[GatePass, float]:
            with store._credit_row_gate(WORKSPACE, "frozen_finalize", writes_credit_row=True) as turn:
                remaining = storage_gcp_io.shared_rpc_budget_remaining()
                assert remaining is not None
                return turn, remaining

        turn, remaining = transaction_with_400_ms_left()
        # Five configured seconds, but only a quarter of the 400 ms it had: it
        # went around after 100 ms with three quarters of its budget left.
        assert (turn.outcome, turn.held) == (TIMEOUT, False)
        assert waits == [pytest.approx(0.1)]
        assert turn.wait_seconds == pytest.approx(0.1)
        assert remaining == pytest.approx(0.3)
        fresh_gate.release(WORKSPACE, holder, width=1)
    assert fresh_gate.subjects() == 0


def test_a_caller_behind_another_waiter_waits_all_of_its_own_bound(
    prod_store: tuple[Any, FakeSpannerDatabase, Any],
    fresh_gate: FifoKeyedGate,
) -> None:
    store, _db, _key = prod_store
    second: list[tuple[int | None, GatePass]] = []

    def join_the_queue(_limit: float | None) -> None:
        # The first waiter is in the queue and about to wait; the next caller
        # arrives behind it, and its wait runs out.
        if not second:
            second.append((None, GatePass(FREE, held=False)))
            second[0] = fresh_gate.acquire(WORKSPACE, width=1, max_waiters=8, wait_seconds=0.75)

    with pytest.MonkeyPatch.context() as patch:
        now, waits = _install_fake_clock(
            patch, fresh_gate, store, expire_waits=True, on_wait=join_the_queue,
        )
        holder, _passed = fresh_gate.acquire(WORKSPACE, width=1, max_waiters=8, wait_seconds=5.0)
        assert holder is not None
        began = now[0]
        token, passed = fresh_gate.acquire(WORKSPACE, width=1, max_waiters=8, wait_seconds=2.0)
        assert waits == [2.0, 0.75]
        assert second == [(None, GatePass(
            TIMEOUT, held=False, wait_seconds=pytest.approx(0.75), queued=1))]
        assert (token, passed) == (None, GatePass(
            TIMEOUT, held=False, wait_seconds=pytest.approx(2.75), queued=0))
        assert now[0] - began == pytest.approx(2.75)
        assert fresh_gate.total_waiting() == 0
        fresh_gate.release(WORKSPACE, holder, width=1)
    assert fresh_gate.subjects() == 0


class _SlowStore:
    """Makes a credit-row transaction that has no budget left fail on its
    deadline as a Spanner RPC does, and records the budget each one started
    with. The fake itself has no deadlines."""

    def __init__(self, patch: pytest.MonkeyPatch) -> None:
        self.started_with: list[float] = []
        original = FakeSpannerDatabase.run_in_transaction
        slow = self

        def run(database: Any, fn: Any, **kwargs: Any) -> Any:
            if kwargs.get("transaction_tag") in CREDIT_ROW_TAGS:
                remaining = storage_gcp_io.shared_rpc_budget_remaining()
                assert remaining is not None
                slow.started_with.append(remaining)
                left = storage_gcp_io.shared_rpc_budget_remaining()
                if left is not None and left <= 0:
                    raise DeadlineExceeded("deadline exceeded in the credit-row transaction")
            return original(database, fn, **kwargs)

        patch.setattr(FakeSpannerDatabase, "run_in_transaction", run)


def _near_deadline_call(
    kind: str, store: Any, key: Any, patch: pytest.MonkeyPatch, budget: float,
) -> Any:
    """Run one call site with ``budget`` seconds left for its credit-row
    transaction, and return what its caller gets."""
    if kind == "authorize":
        @storage_gcp_io.spanner_rpc_budget(budget)
        def reserve() -> Any:
            try:
                return _authorize_route(key, f"near-deadline-{time.monotonic_ns()}")
            except (DeadlineExceeded, HTTPException):
                return "storage_unavailable"

        return reserve()
    authorized = _authorize_route(key, f"near-deadline-{kind}-{time.monotonic_ns()}")
    workspace_billing_gate.forget_request_waits()  # the settle is its own request
    if kind == "settle_one_commit":
        # The attempt's own budget (five seconds in production), shortened.
        patch.setattr(storage_gcp_authorize, "ONE_COMMIT_SETTLE_BUDGET_SECONDS", budget)
        data, _tasks = _settle_route(authorized)
        return data["disposition"]
    if kind == "finalize":
        @storage_gcp_io.spanner_rpc_budget(budget)
        def finalize() -> Any:
            try:
                return store.typed_finalize_gateway_authorization_result(
                    authorized["authorization_id"], success=True, actual_microdollars=COST,
                    selected_usage_type="Credits",
                ).finalized
            except DeadlineExceeded:
                return "deadline_exceeded"

        return finalize()
    assert kind == "frozen_finalize"
    # A deferred settle leaves the frozen intent the snapshot settle applies.
    with pytest.MonkeyPatch.context() as contended:
        _contend_one_commit(contended, Aborted("wounded on the credit row"))
        data, _tasks = _settle_route(authorized)
    assert data["disposition"] == "intent_durable"
    row = drain_mod.spanner_settle_outbox().get(authorized["authorization_id"], "settle")
    assert row is not None
    workspace_billing_gate.forget_request_waits()
    with storage_gcp_io.spanner_rpc_deadline(storage_gcp_io.time.monotonic() + budget):
        return apply_frozen_settle(row)


_SUCCESS = {
    "authorize": dict, "settle_one_commit": "finalized", "finalize": True,
    "frozen_finalize": ApplyOutcome.SETTLED_NOW,
}
# What each call site's caller gets when its transaction runs out of time,
# with or without the gate: the reserve's storage error (the app answers it
# 503 "storage unavailable", and the gateway retries that), the deferral to
# the drain, the error the inline finalize raises, and the park that the
# snapshot settle answers 503 for.
_ON_DEADLINE = {
    "authorize": "storage_unavailable", "settle_one_commit": "intent_durable",
    "finalize": "deadline_exceeded", "frozen_finalize": ApplyOutcome.PARK_TYPED_UNAVAILABLE,
}
_KINDS = ["authorize", "settle_one_commit", "finalize", "frozen_finalize"]


@pytest.mark.parametrize("kind", _KINDS)
def test_a_near_deadline_caller_behind_a_slow_holder_waits_a_quarter_and_then_runs(
    prod_store: tuple[Any, FakeSpannerDatabase, Any],
    fresh_gate: FifoKeyedGate,
    caplog: pytest.LogCaptureFixture,
    kind: str,
) -> None:
    store, _db, key = prod_store
    store.trust_settings = _gate_settings()
    budget = 0.6
    caplog.set_level(logging.INFO, logger=workspace_billing_gate.__name__)
    with pytest.MonkeyPatch.context() as patch:
        _install_fake_clock(patch, fresh_gate, store, expire_waits=True)
        _authorize_route(key, "warm-the-shard-count")
        # A slow transaction of the workspace holds the slot throughout.
        holder, _passed = fresh_gate.acquire(
            WORKSPACE, width=1, max_waiters=8, wait_seconds=HANG_GUARD_SECONDS,
        )
        assert holder is not None
        slow = _SlowStore(patch)
        caplog.clear()
        workspace_billing_gate.forget_request_waits()
        result = _near_deadline_call(kind, store, key, patch, budget)
        fresh_gate.release(WORKSPACE, holder, width=1)
    expected = _SUCCESS[kind]
    assert isinstance(result, dict) if expected is dict else result == expected
    # It waited once, for a quarter of what it had, and went around.
    waits = [
        record.value for record in caplog.records  # type: ignore[attr-defined]
        if getattr(record, "metric", None) == "workspace_billing_gate"
        and record.kind == kind  # type: ignore[attr-defined]
    ]
    assert waits == [pytest.approx(budget * 250)]
    # And its transaction started with three quarters of the budget.
    assert slow.started_with[-1] == pytest.approx(0.75 * budget)


@pytest.mark.parametrize("kind", _KINDS)
@pytest.mark.parametrize("gate_on", [False, True], ids=["gate_off", "gate_on"])
def test_a_transaction_that_needs_more_than_the_wait_left_fails_as_on_any_deadline(
    prod_store: tuple[Any, FakeSpannerDatabase, Any],
    fresh_gate: FifoKeyedGate,
    kind: str,
    gate_on: bool,
) -> None:
    """The gate's cost, stated as a test. A transaction that needs 85% of its
    budget finishes with the gate off. Behind a slow holder with the gate on,
    it waits a quarter, has 75% left, and runs out of time: its caller gets
    what that call site already answers on a deadline, nothing new."""
    store, _db, key = prod_store
    store.trust_settings = _gate_settings(workspace_billing_gate_width=1 if gate_on else 0)
    budget = 0.6
    with pytest.MonkeyPatch.context() as patch:
        now, _waits = _install_fake_clock(patch, fresh_gate, store, expire_waits=True)
        _authorize_route(key, "warm-the-shard-count")
        holder, _passed = fresh_gate.acquire(
            WORKSPACE, width=1, max_waiters=8, wait_seconds=HANG_GUARD_SECONDS,
        )
        assert holder is not None
        workspace_billing_gate.forget_request_waits()
        setup = _SlowStore(patch)  # instantaneous while the request is set up
        del setup
        original = FakeSpannerDatabase.run_in_transaction
        armed = [False]

        def run(database: Any, fn: Any, **kwargs: Any) -> Any:
            if armed[0] and kwargs.get("transaction_tag") in CREDIT_ROW_TAGS:
                armed[0] = False  # the transaction under test, once
                now[0] += 0.85 * budget
                left = storage_gcp_io.shared_rpc_budget_remaining()
                if left is not None and left <= 0:
                    raise DeadlineExceeded("deadline exceeded in the credit-row transaction")
            return original(database, fn, **kwargs)

        if kind == "authorize":
            armed[0] = True
            patch.setattr(FakeSpannerDatabase, "run_in_transaction", run)
            result = _near_deadline_call(kind, store, key, patch, budget)
        else:
            # Arm after the request's own reserve: only its settle is slow.
            reserve = _authorize_route

            def reserve_then_arm(*args: Any, **kwargs: Any) -> Any:
                authorized = reserve(*args, **kwargs)
                armed[0] = kind != "frozen_finalize"
                return authorized

            patch.setattr(FakeSpannerDatabase, "run_in_transaction", run)
            patch.setattr(sys.modules[__name__], "_authorize_route", reserve_then_arm)
            if kind == "frozen_finalize":
                frozen = apply_frozen_settle

                def arm_then_apply(row: Any) -> Any:
                    armed[0] = True
                    return frozen(row)

                patch.setattr(sys.modules[__name__], "apply_frozen_settle", arm_then_apply)
            result = _near_deadline_call(kind, store, key, patch, budget)
        fresh_gate.release(WORKSPACE, holder, width=1)
    if gate_on:
        assert result == _ON_DEADLINE[kind]
    else:
        expected = _SUCCESS[kind]
        assert isinstance(result, dict) if expected is dict else result == expected


def test_one_requests_two_gated_transactions_share_one_allowance(
    prod_store: tuple[Any, FakeSpannerDatabase, Any],
    fresh_gate: FifoKeyedGate,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A settle whose one-commit attempt loses to the store and then
    finalizes inline meets the gate twice. Its waits are counted together:
    the second transaction does not wait again once the request's bound is
    spent."""
    store, db, key = prod_store
    store.trust_settings = _gate_settings(workspace_billing_gate_wait_ms=150)
    caplog.set_level(logging.INFO, logger=workspace_billing_gate.__name__)
    authorized = _authorize_route(key, "gate-allowance")
    inline = INTERNAL.model_copy(update={"settle_contention_defers_to_drain": False})
    with pytest.MonkeyPatch.context() as contended:
        _now, _waits = _install_fake_clock(contended, fresh_gate, store, expire_waits=True)
        store._credit_shard_counts._put(WORKSPACE, 1)
        holder, _passed = fresh_gate.acquire(
            WORKSPACE, width=1, max_waiters=8, wait_seconds=HANG_GUARD_SECONDS,
        )
        assert holder is not None
        workspace_billing_gate.forget_request_waits()
        caplog.clear()
        _contend_one_commit(contended, Aborted("wounded on the credit row"))
        data, tasks = _settle_route(authorized, settings=inline)
        _run_background(tasks)
        fresh_gate.release(WORKSPACE, holder, width=1)
    assert data["disposition"] == "finalized"
    # 150 ms at the one-commit attempt, none at the inline finalize.
    assert _gate_lines(caplog) == Counter({
        (TIMEOUT, "settle_one_commit"): 1, (ALLOWANCE_SPENT, "finalize"): 1,
    })
    waited_ms = sum(
        record.value for record in caplog.records  # type: ignore[attr-defined]
        if getattr(record, "metric", None) == "workspace_billing_gate"
    )
    assert waited_ms == pytest.approx(150.0)
    assert _money(db, WORKSPACE, key.hash) == (COST, 0, COST, 0)


def test_a_strict_budget_authorize_keeps_its_own_slot_and_never_waits_at_the_gate(
    prod_store: tuple[Any, FakeSpannerDatabase, Any],
    fresh_gate: FifoKeyedGate,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A strict-budget key's authorize already takes turns on its per-key
    slot. Waiting here while holding that slot would make the key's next
    authorize a strict-budget-busy 503, so the two are never nested. Its
    settle holds no strict slot and takes the gate like any other."""
    from trusted_router import strict_budget

    store, db, _key = prod_store
    store.trust_settings = _gate_settings()
    # The route's budgets, the strict slot's too, are the test's clock's.
    _install_fake_clock(monkeypatch, fresh_gate, store)
    monkeypatch.setattr(strict_budget, "time", storage_gcp.time)
    order: list[str] = []
    original_slot = strict_budget.strict_budget_slot

    @contextmanager
    def slot(key_hash: str) -> Iterator[float]:
        order.append("strict_slot")
        with original_slot(key_hash) as deadline:
            yield deadline
        order.append("strict_slot_released")

    @contextmanager
    def gate(workspace_id: str, *, kind: str, **_bounds: Any) -> Iterator[GatePass]:
        order.append(f"gate:{kind}")
        yield GatePass(FREE, held=True)
        order.append("gate_released")

    monkeypatch.setattr(strict_budget, "strict_budget_slot", slot)
    monkeypatch.setattr(storage_gcp, "workspace_billing_gate", gate)
    _raw, strict_key = store.api_keys.create(
        workspace_id=WORKSPACE, name="strict", creator_user_id="user-one-commit",
        limit_microdollars=40_000_000, budget_strict=True,
    )
    authorized = _authorize_route(strict_key, "gate-strict-order")
    assert order == ["strict_slot", "strict_slot_released"]
    data, tasks = _settle_route(authorized)
    _run_background(tasks)
    assert data["disposition"] == "finalized"
    assert order == [
        "strict_slot", "strict_slot_released", "gate:settle_one_commit", "gate_released",
    ]
    assert _money(db, WORKSPACE, strict_key.hash) == (COST, 0, COST, 0)
