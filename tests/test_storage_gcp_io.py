from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from google.api_core.exceptions import (
    Aborted,
    AlreadyExists,
    DeadlineExceeded,
    InternalServerError,
    ResourceExhausted,
    ServiceUnavailable,
)
from google.api_core.retry import Retry, if_exception_type

from tests.fakes.spanner import FakeAborted, FakeAlreadyExists
from trusted_router import storage_gcp_io as io_mod
from trusted_router.storage_gcp_io import (
    TXN_BUDGET_SECONDS,
    configure_spanner_rpc_deadlines,
    run_in_transaction_with_retry,
    spanner_rpc_budget,
)


class _RetryingDatabase:
    def __init__(self, aborts_before_success: int) -> None:
        self.aborts_before_success = aborts_before_success
        self.calls = 0
        self.timeouts: list[float | None] = []
        self.transaction_tags: list[str | None] = []

    def run_in_transaction(
        self,
        func: Callable[..., str],
        *,
        timeout_secs: float | None = None,
        transaction_tag: str | None = None,
    ) -> str:
        self.calls += 1
        self.timeouts.append(timeout_secs)
        self.transaction_tags.append(transaction_tag)
        if self.calls <= self.aborts_before_success:
            raise Aborted("spanner aborted")
        return func("txn")


def _txn(_transaction: object) -> str:
    return "ok"


class _Clock:
    """Deterministic monotonic clock; ``sleep`` advances it so backoff spends budget."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def _install_clock(monkeypatch: pytest.MonkeyPatch, clock: _Clock) -> None:
    monkeypatch.setattr("trusted_router.storage_gcp_io.time.monotonic", clock.monotonic)
    monkeypatch.setattr("trusted_router.storage_gcp_io.time.sleep", clock.sleep)


def test_run_in_transaction_with_retry_records_winning_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("trusted_router.storage_gcp_io.time.sleep", lambda _seconds: None)

    first_try = _RetryingDatabase(aborts_before_success=0)
    attempts_box: list[int] = []
    assert run_in_transaction_with_retry(first_try, _txn, attempts_out=attempts_box) == "ok"
    assert attempts_box == [1]
    assert first_try.calls == 1

    retried = _RetryingDatabase(aborts_before_success=2)
    attempts_box = []
    assert run_in_transaction_with_retry(retried, _txn, attempts=4, attempts_out=attempts_box) == "ok"
    assert attempts_box == [3]
    assert retried.calls == 3

    omitted = _RetryingDatabase(aborts_before_success=1)
    assert run_in_transaction_with_retry(omitted, _txn, attempts=3) == "ok"
    assert omitted.calls == 2


def test_run_in_transaction_with_retry_forwards_stable_tag_to_every_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("trusted_router.storage_gcp_io.time.sleep", lambda _seconds: None)

    database = _RetryingDatabase(aborts_before_success=2)
    assert (
        run_in_transaction_with_retry(
            database,
            _txn,
            attempts=4,
            transaction_tag="tr_authorize",
        )
        == "ok"
    )
    assert database.transaction_tags == ["tr_authorize"] * 3


def test_run_in_transaction_with_retry_does_not_record_exhausted_attempts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("trusted_router.storage_gcp_io.time.sleep", lambda _seconds: None)

    database = _RetryingDatabase(aborts_before_success=5)
    attempts_out: list[int] = []
    with pytest.raises(Aborted):
        run_in_transaction_with_retry(database, _txn, attempts=3, attempts_out=attempts_out)

    assert attempts_out == []


def test_passes_remaining_budget_as_inner_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """The first inner attempt is handed ~the full budget as timeout_secs."""
    clock = _Clock()
    _install_clock(monkeypatch, clock)

    database = _RetryingDatabase(aborts_before_success=0)
    assert run_in_transaction_with_retry(database, _txn, total_budget_seconds=17.0) == "ok"
    assert database.timeouts == [pytest.approx(17.0)]


def test_default_budget_is_below_http_timeout() -> None:
    # The whole point of the cap: it must fail retryably before the upstream 30s
    # HTTP timeout turns the hang into an upstream 502.
    assert TXN_BUDGET_SECONDS < 30.0


class _TimedAbortingDatabase:
    """Aborts every attempt, advancing the clock to simulate a contended txn and
    recording the ``timeout_secs`` it was handed each call."""

    def __init__(self, clock: _Clock, attempt_cost: float) -> None:
        self.clock = clock
        self.attempt_cost = attempt_cost
        self.calls = 0
        self.timeouts: list[float | None] = []

    def run_in_transaction(
        self, func: Callable[..., str], *, timeout_secs: float | None = None,
        transaction_tag: str | None = None,
    ) -> str:
        self.calls += 1
        self.timeouts.append(timeout_secs)
        budget = timeout_secs if timeout_secs is not None else self.attempt_cost
        self.clock.now += min(self.attempt_cost, budget)
        raise Aborted("contended")


def test_budget_bounds_total_wall_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _Clock()
    _install_clock(monkeypatch, clock)

    start = clock.now
    budget = 10.0
    attempt_cost = 3.0
    database = _TimedAbortingDatabase(clock, attempt_cost=attempt_cost)

    with pytest.raises(Aborted):
        # attempts far exceeds what the budget can fit — the wall-clock, not the
        # attempt count, must be what stops the loop.
        run_in_transaction_with_retry(
            database, _txn, attempts=1000, total_budget_seconds=budget
        )

    elapsed = clock.now - start
    # A single in-flight attempt may overrun the deadline by at most its own cost.
    assert elapsed <= budget + attempt_cost
    # Budget, not the 1000 attempt cap, terminated the loop.
    assert database.calls < 1000
    # Every inner attempt got a positive deadline that never exceeded the budget.
    assert database.timeouts
    assert all(t is not None and 0.0 < t <= budget + 1e-9 for t in database.timeouts)


def test_backoff_never_sleeps_past_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _Clock()
    _install_clock(monkeypatch, clock)

    start = clock.now
    budget = 5.0
    # attempt_cost 0 => all elapsed time comes from backoff sleeps; if backoff ever
    # slept past the deadline this would overrun.
    database = _TimedAbortingDatabase(clock, attempt_cost=0.0)

    with pytest.raises(Aborted):
        run_in_transaction_with_retry(
            database, _txn, attempts=1000, total_budget_seconds=budget
        )

    assert clock.now - start <= budget


def test_non_aborted_exceptions_are_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("trusted_router.storage_gcp_io.time.sleep", lambda _seconds: None)

    class _Boom:
        def __init__(self, exc: Exception) -> None:
            self.exc = exc
            self.calls = 0

        def run_in_transaction(
            self, func: Callable[..., str], *, timeout_secs: float | None = None,
            transaction_tag: str | None = None,
        ) -> str:
            self.calls += 1
            raise self.exc

    for exc in (ValueError("boom"), TypeError("bad signature"), RuntimeError("x")):
        database = _Boom(exc)
        with pytest.raises(type(exc)):
            run_in_transaction_with_retry(database, _txn, attempts=5)
        assert database.calls == 1


class _RollbackTrackingTransaction:
    def __init__(self, *, rollback_error: Exception | None = None) -> None:
        self.rollbacks = 0
        self.rollback_deadlines: list[float | None] = []
        self._rollback_error = rollback_error

    def rollback(self) -> None:
        self.rollbacks += 1
        self.rollback_deadlines.append(io_mod._SPANNER_RPC_DEADLINE.get())
        if self._rollback_error is not None:
            raise self._rollback_error


class _CallbackDatabase:
    """Hands the callback a transaction the way ``Session.run_in_transaction``
    does, and — like both the real client and the test fake — re-invokes the
    callback on an abort. It never rolls back itself: the real client skips
    rollback on GoogleAPICallError, which is exactly the gap under test."""

    def __init__(self, *, rollback_error: Exception | None = None) -> None:
        self.calls = 0
        self.transactions: list[_RollbackTrackingTransaction] = []
        self._rollback_error = rollback_error

    def run_in_transaction(
        self,
        func: Callable[..., str],
        *,
        timeout_secs: float | None = None,
        transaction_tag: str | None = None,
    ) -> str:
        while True:
            self.calls += 1
            txn = _RollbackTrackingTransaction(rollback_error=self._rollback_error)
            self.transactions.append(txn)
            try:
                return func(txn)
            except (FakeAborted, Aborted):
                continue


def test_api_call_error_rolls_back_the_transaction_exactly_once() -> None:
    boom = FakeAlreadyExists("tr_gateway_authorization_by_gateway_request_id")

    def failing(_transaction: object) -> str:
        raise boom

    database = _CallbackDatabase()
    with pytest.raises(AlreadyExists) as excinfo:
        run_in_transaction_with_retry(database, failing, attempts=5)

    assert excinfo.value is boom, "the API error must propagate unchanged"
    assert database.calls == 1, "a deterministic API error is never retried"
    [txn] = database.transactions
    assert txn.rollbacks == 1


def test_rollback_failure_never_masks_the_original_api_error() -> None:
    boom = FakeAlreadyExists("duplicate")

    def failing(_transaction: object) -> str:
        raise boom

    # Real Transaction.rollback raises ValueError when the transaction was
    # never begun; a best-effort rollback must swallow that and re-raise boom.
    database = _CallbackDatabase(rollback_error=ValueError("Transaction is not begun"))
    with pytest.raises(AlreadyExists) as excinfo:
        run_in_transaction_with_retry(database, failing, attempts=5)
    assert excinfo.value is boom
    assert database.transactions[0].rollbacks == 1


@pytest.mark.parametrize("abort", [FakeAborted("fake abort"), Aborted("spanner aborted")])
def test_aborted_is_left_to_the_client_retry_without_rollback(abort: Exception) -> None:
    outcomes = iter([abort, None])

    def flaky(_transaction: object) -> str:
        exc = next(outcomes)
        if exc is not None:
            raise exc
        return "ok"

    database = _CallbackDatabase()
    assert run_in_transaction_with_retry(database, flaky, attempts=5) == "ok"
    assert database.calls == 2, "the client-side retry re-ran the callback"
    assert [txn.rollbacks for txn in database.transactions] == [0, 0]


def test_rollback_gets_a_deadline_floor_after_the_budget_is_spent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The failing statement usually exhausted the shared RPC budget; the
    bounded rollback RPC must still get a positive deadline or the locks stay
    held for Spanner's idle reap."""
    from types import SimpleNamespace

    clock = _Clock()
    _install_clock(monkeypatch, clock)

    def failing(_transaction: object) -> str:
        clock.now += 5.0  # the statement consumes the caller's budget
        raise FakeAlreadyExists("duplicate")

    database = _CallbackDatabase()
    rpc_timeouts: list[float] = []

    def rollback_rpc(*args: Any, **kwargs: Any) -> None:
        rpc_timeouts.append(kwargs["timeout"])

    api = SimpleNamespace(rollback=rollback_rpc)
    configured = SimpleNamespace(spanner_api=api, run_in_transaction=database.run_in_transaction)
    configure_spanner_rpc_deadlines(configured)
    original_rollback = _RollbackTrackingTransaction.rollback

    def rollback(transaction: _RollbackTrackingTransaction) -> None:
        original_rollback(transaction)
        api.rollback(request="rollback")

    monkeypatch.setattr(_RollbackTrackingTransaction, "rollback", rollback)
    spent = clock.now + 4.0
    token = io_mod._SPANNER_RPC_DEADLINE.set(spent)
    try:
        with pytest.raises(AlreadyExists):
            run_in_transaction_with_retry(database, failing, attempts=5)
        # The floor is scoped to the rollback RPC; the caller's budget is untouched.
        assert io_mod._SPANNER_RPC_DEADLINE.get() == spent
    finally:
        io_mod._SPANNER_RPC_DEADLINE.reset(token)
    [txn] = database.transactions
    [deadline] = txn.rollback_deadlines
    assert deadline is not None
    assert deadline - clock.now >= 1.0
    assert len(rpc_timeouts) == 1
    assert 1.0 <= rpc_timeouts[0] <= 2.0


def test_aborted_retries_then_succeeds_within_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _Clock()
    _install_clock(monkeypatch, clock)

    database = _RetryingDatabase(aborts_before_success=3)
    attempts_box: list[int] = []
    assert (
        run_in_transaction_with_retry(
            database, _txn, attempts=8, attempts_out=attempts_box, total_budget_seconds=20.0
        )
        == "ok"
    )
    assert attempts_box == [4]
    assert database.calls == 4
    # Each attempt's inner deadline shrank as the shared budget was consumed by backoff.
    handed = [t for t in database.timeouts if t is not None]
    assert handed[0] == pytest.approx(20.0)
    assert all(0.0 < t <= 20.0 + 1e-9 for t in handed)
    assert handed == sorted(handed, reverse=True)


class _WrappedRpc:
    def __init__(self) -> None:
        self._retry = Retry(
            predicate=if_exception_type(ResourceExhausted, ServiceUnavailable),
            timeout=3600.0,
        )


class _CommitTransport:
    def __init__(self) -> None:
        self.commit = object()
        self._wrapped_methods = {self.commit: _WrappedRpc()}


class _CommitApi:
    def __init__(self, clock: _Clock | None = None, *, fail: bool = False) -> None:
        self._transport = _CommitTransport()
        self.clock = clock
        self.fail = fail
        self.calls: list[dict[str, object]] = []

    def commit(self, *args: object, timeout: Any, **kwargs: object) -> str:
        # As the client's: a time that is no number makes each attempt's.
        first = timeout(lambda *, timeout: timeout)() if callable(timeout) else timeout
        self.calls.append({**kwargs, "timeout": first})
        if self.clock is not None:
            self.clock.now += 6.0
        if self.fail:
            raise InternalServerError("RST_STREAM")
        return "committed"


class _CommitDatabase:
    def __init__(self, api: _CommitApi, *, retry_commit: bool = False) -> None:
        self.spanner_api = api
        self.retry_commit = retry_commit
        self.timeouts: list[float | None] = []

    def run_in_transaction(
        self,
        func: Callable[..., str],
        *,
        timeout_secs: float | None = None,
    ) -> str:
        self.timeouts.append(timeout_secs)
        result = func("txn")
        try:
            self.spanner_api.commit(request="commit")
        except InternalServerError:
            if not self.retry_commit:
                raise
            # Model Transaction.commit's private RST_STREAM retry. The second
            # call must inherit the original transaction deadline.
            self.spanner_api.commit(request="commit")
        return result


@pytest.mark.parametrize("error_class", [DeadlineExceeded, ServiceUnavailable, InternalServerError])
def test_failed_rpc_records_only_fixed_operation_and_elapsed_time(
    monkeypatch: pytest.MonkeyPatch, error_class: type[Exception],
) -> None:
    clock = _Clock()
    _install_clock(monkeypatch, clock)
    error = error_class("private backend detail")

    class FailingApi(_CommitApi):
        def commit(self, *args: object, **kwargs: object) -> str:
            clock.now += 0.125
            raise error

    database = _CommitDatabase(FailingApi())
    configure_spanner_rpc_deadlines(database)
    with pytest.raises(error_class) as raised:
        database.spanner_api.commit(request="private SQL or values")
    assert raised.value is error
    assert io_mod.spanner_failure_fields(error) == {
        "spanner_rpc_method": "commit", "spanner_rpc_elapsed_ms": 125,
    }


@pytest.mark.parametrize("method", [None, [], {}, 4, "private SQL", "commit\nprivate"])
def test_failed_rpc_metadata_rejects_unrecognized_methods(method: Any) -> None:
    error = DeadlineExceeded("private")
    error.tr_spanner_rpc_method = method
    error.tr_spanner_rpc_elapsed_ms = 1
    assert io_mod.spanner_failure_fields(error) == {}


@pytest.mark.parametrize("elapsed", [None, "private", True, -1, 2**31, float("inf")])
def test_failed_rpc_metadata_rejects_unbounded_or_private_timing(elapsed: Any) -> None:
    error = DeadlineExceeded("private")
    error.tr_spanner_rpc_method = "execute_streaming_sql"
    error.tr_spanner_rpc_elapsed_ms = elapsed
    assert io_mod.spanner_failure_fields(error) == {"spanner_rpc_method": "execute_streaming_sql"}


def test_configure_spanner_rpc_deadlines_caps_commit_and_retry_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _Clock()
    _install_clock(monkeypatch, clock)
    database = _CommitDatabase(_CommitApi())
    configure_spanner_rpc_deadlines(database, max_seconds=7.0)

    assert database.run_in_transaction(_txn, timeout_secs=100.0) == "ok"
    assert database.timeouts == [pytest.approx(7.0)]
    commit_call = database.spanner_api.calls[0]
    assert commit_call["timeout"] == pytest.approx(7.0, abs=0.001)
    retry = commit_call["retry"]
    assert isinstance(retry, Retry)
    assert retry._timeout == pytest.approx(7.0, abs=0.001)


def test_per_rpc_cap_is_nested_context_local_and_does_not_shorten_total_budget(monkeypatch):
    import contextvars

    clock = _Clock()
    _install_clock(monkeypatch, clock)
    api = _CommitApi()
    database = _CommitDatabase(api)
    configure_spanner_rpc_deadlines(database, max_seconds=7.)
    with pytest.raises(ValueError, match='injected'):
        with io_mod.spanner_rpc_deadline(clock.now+1, max_rpc_seconds=.2):
            assert io_mod.remaining_rpc_budget(10) == pytest.approx(1.)
            database.run_in_transaction(_txn, timeout_secs=1.)
            assert database.timeouts == [pytest.approx(1.)]
            with io_mod.spanner_rpc_deadline(clock.now+10, max_rpc_seconds=.5):
                api.commit()
            with io_mod.spanner_rpc_deadline(clock.now+1, max_rpc_seconds=.1):
                api.commit()
            with io_mod.spanner_rpc_deadline(clock.now+1):
                api.commit()
            contextvars.Context().run(api.commit)
            clock.now += .95
            api.commit()
            clock.now += .1
            with pytest.raises(DeadlineExceeded):
                api.commit()
            raise ValueError('injected')
    api.commit()
    assert [call['timeout'] for call in api.calls] == pytest.approx([.2, .2, .1, .2, 7., .05, 7.])
    assert [call['retry']._timeout for call in api.calls] == pytest.approx([.2, .2, .1, .2, 7., .05, 7.])


@pytest.mark.parametrize('limit', [0., -1., float('inf'), float('nan')])
def test_invalid_per_rpc_cap_does_not_install_a_deadline(limit):
    with pytest.raises(ValueError, match='finite and positive'):
        with io_mod.spanner_rpc_deadline(0., max_rpc_seconds=limit):
            pytest.fail('invalid cap entered')
    assert io_mod.remaining_rpc_budget(7.) == 7.


def test_commit_rst_retry_cannot_receive_a_fresh_transaction_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _Clock()
    _install_clock(monkeypatch, clock)
    api = _CommitApi(clock, fail=True)
    database = _CommitDatabase(api, retry_commit=True)
    configure_spanner_rpc_deadlines(database, max_seconds=5.0)

    with pytest.raises(DeadlineExceeded, match="transaction deadline exceeded"):
        database.run_in_transaction(_txn)

    # The first stuck commit consumes the budget. The retry is rejected before
    # reaching the transport instead of starting another one-hour default RPC.
    assert len(api.calls) == 1


def test_hot_path_budget_is_shared_across_multiple_transactions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _Clock()
    _install_clock(monkeypatch, clock)
    api = _CommitApi(clock)
    database = _CommitDatabase(api)
    configure_spanner_rpc_deadlines(database, max_seconds=20.0)

    @spanner_rpc_budget(10.0)
    def two_transactions() -> None:
        database.run_in_transaction(_txn)
        database.run_in_transaction(_txn)

    two_transactions()

    assert len(api.calls) == 2
    assert api.calls[0]["timeout"] == pytest.approx(10.0)
    assert api.calls[1]["timeout"] == pytest.approx(4.0)


@pytest.mark.parametrize("method", ["execute_sql", "execute_batch_dml"])
def test_statement_rpc_shares_total_transaction_deadline(
    monkeypatch: pytest.MonkeyPatch, method: str,
) -> None:
    clock = _Clock()
    _install_clock(monkeypatch, clock)
    api = _CommitApi(clock)
    # execute_update uses execute_sql; batch_update uses execute_batch_dml.
    setattr(api, method, api.commit)
    setattr(api._transport, method, api._transport.commit)
    database = _CommitDatabase(api)
    configure_spanner_rpc_deadlines(database)

    def transaction(_tx: object) -> str:
        for _ in range(5):
            getattr(api, method)(request=method)
        return "unreachable"

    with pytest.raises(DeadlineExceeded, match="transaction deadline exceeded"):
        database.run_in_transaction(transaction)
    assert [call['timeout'] for call in api.calls] == [20.0, 14.0, 8.0, 2.0]
    assert [call['retry']._timeout for call in api.calls] == [20.0, 14.0, 8.0, 2.0]


def test_an_untagged_transaction_is_tagged_with_its_function_name() -> None:
    """SPANNER_SYS statistics attribute a transaction only by its tag; an
    untagged one is anonymous. The default is the function's name, bounded to
    Spanner's 50-character limit, and an explicit tag is kept as given."""

    from trusted_router.storage_gcp_io import default_transaction_tag, run_in_transaction_with_retry

    tags: list[str] = []

    class Database:
        def run_in_transaction(self, func: Any, **kwargs: Any) -> Any:
            tags.append(kwargs["transaction_tag"])
            return func(object())

    def repair_google_ads_delivery_queue() -> Any:
        def txn(transaction: Any) -> int:
            return 1

        return txn

    txn = repair_google_ads_delivery_queue()
    assert run_in_transaction_with_retry(Database(), txn) == 1
    assert run_in_transaction_with_retry(Database(), txn, transaction_tag="tr_settle_one_commit") == 1
    tag = default_transaction_tag(txn)
    assert tags == [tag, "tr_settle_one_commit"]
    assert tag.startswith("auto:") and tag.endswith("repair_google_ads_delivery_queue.txn")
    assert len(tag) <= 50 and "<locals>" not in tag
    assert default_transaction_tag(lambda transaction: None).endswith(".<lambda>")
