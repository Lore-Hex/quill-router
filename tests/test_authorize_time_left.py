"""An authorize works no longer than its caller waits for the answer.

A gateway waits 28 seconds for all its tries of one authorize together, and a
try may take the whole billing budget of 20. The second try after such a first
one has some seven seconds left, which it tells in ``X-TR-Time-Left-Ms``. A
hold made after them is used by no request and given back by none.

The requests go through the whole application, and the transactions of the
tests at the commit through the real Spanner client's Session and Transaction,
all on one clock that is moved by hand.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import grpc
import httpx
import pytest
from fastapi.testclient import TestClient
from google.api_core.exceptions import (
    Aborted,
    DeadlineExceeded,
    InternalServerError,
    ServiceUnavailable,
)
from google.api_core.retry import retry_base, retry_unary
from google.cloud.spanner_v1 import _helpers as sdk_helpers
from google.cloud.spanner_v1 import param_types as spanner_param_types
from google.cloud.spanner_v1 import session as sdk_session
from google.cloud.spanner_v1 import transaction as sdk_transaction
from google.cloud.spanner_v1.services.spanner import SpannerClient
from google.cloud.spanner_v1.services.spanner.transports import SpannerGrpcTransport
from google.cloud.spanner_v1.snapshot import Snapshot
from google.cloud.spanner_v1.types import (
    BeginTransactionRequest,
    CommitRequest,
    CommitResponse,
    ExecuteBatchDmlRequest,
    ExecuteBatchDmlResponse,
    PartialResultSet,
    ResultSetMetadata,
    RollbackRequest,
    StructType,
    Transaction,
)
from google.protobuf.empty_pb2 import Empty
from starlette.requests import Request

from tests.fakes.spanner import _FakeTransaction
from tests.test_fastpath_lease_id import (
    _HARNESSES,
    ADMIT_WITH_LEASE,
    ADMIT_WITHOUT_LEASE,
    FIXED_NOW,
    WORKSPACE,
    _freeze_gateway_clock,
    _harness_assertions_hold,
    _install_door,
    _pilot,
    _SdkLeasedDatabase,
    _seed_lease,
    seeded,
)
from tests.test_fastpath_leased_own_row import ENCLAVE_KEY
from tests.test_gateway_authorize_spanner_operations import (
    _seed_typed_gateway_store,
    fixed_operation_catalog,
)
from trusted_router import authorize_time_left, storage_gcp_io
from trusted_router.auth import settings_from_request
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.routes.internal import gateway
from trusted_router.storage_gcp_counters import CREDIT_BALANCE_TABLE
from trusted_router.storage_gcp_io import (
    commit_never_sent,
    shared_rpc_budget_remaining,
    spanner_rpc_deadline,
    spanner_rpc_until,
)
from trusted_router.storage_gcp_request_records import _SELECT_LEASE_ADMIT_GUARD_SQL

__all__ = ["_harness_assertions_hold", "fixed_operation_catalog", "seeded"]

PATHS = ["/internal/gateway/authorize", "/v1/internal/gateway/authorize"]


class Clock:
    """The one clock that the application and the storage read, moved by hand."""

    def __init__(self) -> None:
        self.now = 1_000.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    made = Clock()
    for module in (authorize_time_left, storage_gcp_io):
        monkeypatch.setattr(module, "time", made)
    return made


def _app(settings: Settings | None = None, **options: Any) -> TestClient:
    app = create_app(
        settings or Settings(environment="test", **options), configure_store_arg=False, init_observability=False,
    )
    return TestClient(app)


def _post(client: TestClient, key_hash: str, *told: str, path: str = PATHS[0], **more: str) -> httpx.Response:
    body = {
        "api_key_hash": key_hash, "model": "anthropic/claude-haiku-4.5", "estimated_input_tokens": 100,
        "max_output_tokens": 100, "stream": False, "route_type": "chat.completions",
    }
    headers = [("X-TR-Time-Left-Ms", value) for value in told]
    return client.post(path, json=body | more, headers=[*headers, ("X-TR-Boot-Auth", "kid=boot-own-row,sig=x")])


def _record_budgets(monkeypatch: pytest.MonkeyPatch) -> list[float | None]:
    """What each authorize has left of the storage's budget as it begins."""
    seen: list[float | None] = []

    def work(*_args: Any) -> dict[str, Any]:
        seen.append(shared_rpc_budget_remaining())
        return {"data": {}}

    monkeypatch.setattr(gateway, "_authorize_gateway_sync_impl", work)
    return seen


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize(
    ("told", "budget"),
    [
        # Nobody says: the billing budget, as ever.
        ((), 20.0),
        # A first try, and the last value that leaves the budget whole.
        (("28000",), 20.0),
        (("20500",), 20.0),
        (("20499",), 19.999),
        # A second try after a first that took it all.
        (("7500",), 7.0),
        (("501",), 0.001),
        (("500",), 0.0),
        (("0",), 0.0),
        (("007500",), 7.0),
        (("999999",), 20.0),
        # What is no number of milliseconds, or not one, says nothing.
        (("0007500",), 20.0),
        (("",), 20.0),
        (("-1",), 20.0),
        (("+7500",), 20.0),
        (("7.5",), 20.0),
        (("7500ms",), 20.0),
        (("1e3",), 20.0),
        (("7500", "7500"), 20.0),
    ],
)
def test_the_work_ends_before_the_caller_stops_waiting(
    clock: Clock, monkeypatch: pytest.MonkeyPatch, told: tuple[str, ...], budget: float, path: str
) -> None:
    seen = _record_budgets(monkeypatch)
    client = _app()
    assert _post(client, "key", *told, path=path).status_code == 200
    # The next request has its own time.
    assert _post(client, "key", path=path).status_code == 200
    assert seen == [pytest.approx(budget, abs=1e-6), pytest.approx(20.0, abs=1e-6)]


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("waits_for", ["a worker for the settings", "its body", "a worker for the work"])
def test_the_callers_time_runs_from_the_requests_arrival(
    clock: Clock, monkeypatch: pytest.MonkeyPatch, waits_for: str, path: str
) -> None:
    seen = _record_budgets(monkeypatch)
    client = _app()
    settings = client.app.state.settings  # type: ignore[attr-defined]
    if waits_for == "a worker for the settings":

        def queued() -> Settings:
            clock.now += 3
            return settings

        client.app.dependency_overrides[settings_from_request] = queued  # type: ignore[attr-defined]
    elif waits_for == "its body":
        arrives = [3.0]
        read = Request.body

        async def slow(self: Request) -> bytes:
            clock.now += arrives.pop() if arrives else 0
            return await read(self)

        monkeypatch.setattr(Request, "body", slow)
    else:
        dispatch = gateway.run_in_threadpool

        async def late(*args: Any, **kwargs: Any) -> Any:
            clock.now += 3
            return await dispatch(*args, **kwargs)

        monkeypatch.setattr(gateway, "run_in_threadpool", late)
    assert _post(client, "key", "7500", path=path).status_code == 200
    assert seen == [pytest.approx(4.0)]


@pytest.mark.parametrize(("takes", "read"), [(6.0, True), (7.0, False)])
def test_the_managed_key_is_read_in_the_same_time(
    seeded: Any, clock: Clock, monkeypatch: pytest.MonkeyPatch, takes: float, read: bool
) -> None:
    """The one read after the hold: with no time left it isn't sent, and the
    authorize is answered all the same, naming no key."""
    store, database, _key = seeded
    sdk = _timed_sdk(store, database, monkeypatch, clock)
    monkeypatch.setattr(database, "snapshot", lambda **options: nullcontext(Snapshot(sdk.session, **options)))

    def work(*_args: Any) -> dict[str, Any]:
        clock.now += takes
        return {"data": {"provider": "minimax", "usage_type": "Credits"}}

    monkeypatch.setattr(gateway, "_authorize_gateway_sync_impl", work)
    generation = "0" * 64
    answer = _post(_app(managed_key_generations={"minimax": generation}), "key", "7500")
    assert answer.status_code == 200, answer.text
    named = f"primary:{generation}" if read else "unavailable"
    assert answer.json()["data"]["managed_key_cutovers"] == {"minimax": named}
    assert sdk.calls == (["read"] if read else [])


def test_a_request_whose_arrival_nobody_noted_counts_from_now(clock: Clock) -> None:
    request = Request({"type": "http", "headers": [(b"x-tr-time-left-ms", b"7500")]})
    assert authorize_time_left.caller_waits_until(request) == pytest.approx(clock.now + 7)


@pytest.mark.parametrize("sign", [b"\xb2", b"7\xb9", b"\xbc"], ids=["a square", "a power of one", "a quarter"])
def test_a_sign_that_python_takes_for_a_digit_says_nothing(sign: bytes) -> None:
    """As the wire gives it: a test's client would write it in two bytes."""
    request = Request({"type": "http", "headers": [(b"x-tr-time-left-ms", sign)]})
    assert authorize_time_left.caller_waits_until(request) is None


def test_an_earlier_deadline_stands(clock: Clock) -> None:
    with spanner_rpc_until(clock.now + 5):
        with spanner_rpc_until(clock.now + 9):
            assert shared_rpc_budget_remaining() == pytest.approx(5)
        with spanner_rpc_until(None):
            assert shared_rpc_budget_remaining() == pytest.approx(5)
        with pytest.raises(ValueError, match="its own"):
            with spanner_rpc_until(clock.now + 3):
                assert shared_rpc_budget_remaining() == pytest.approx(3)
                raise ValueError("its own")
        assert shared_rpc_budget_remaining() == pytest.approx(5)
    assert shared_rpc_budget_remaining() is None


@pytest.mark.parametrize(
    ("told", "contended", "made"),
    [
        # The row is another's for six of the seven seconds: still in time.
        (("7500",), 6.0, True),
        # For seven: nobody waits any more, and no hold is made.
        (("7500",), 7.0, False),
        # The same for a caller that waits longer, or doesn't say.
        (("28000",), 7.0, True),
        ((), 7.0, True),
        ((), 20.0, False),
        # Told that nothing is left, it doesn't begin.
        (("400",), 0.0, False),
    ],
)
def test_no_hold_is_made_that_nobody_waits_for(
    fixed_operation_catalog: None,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
    told: tuple[str, ...],
    contended: float,
    made: bool,
) -> None:
    _store, database, key = _seed_typed_gateway_store()
    run = database.run_in_transaction  # type: ignore[attr-defined]
    waits = [contended] if contended else []

    def contended_run(*args: Any, **kwargs: Any) -> Any:
        if waits:
            clock.now += waits.pop()
            raise Aborted("the row is another transaction's")
        return run(*args, **kwargs)

    monkeypatch.setattr(database, "run_in_transaction", contended_run)
    client = _app(gateway_authorize_max_in_flight_per_key=1)
    answer = _post(client, key.hash, *told)  # type: ignore[attr-defined]
    if made:
        assert answer.status_code == 200, answer.text
    else:
        # It may be tried again.
        assert (answer.status_code, answer.headers["Retry-After"]) == (503, "1")
        assert database.reservations == {}  # type: ignore[attr-defined]
        # The key's one place among those under way is free: the next goes through.
        answer = _post(client, key.hash, "28000")  # type: ignore[attr-defined]
        assert answer.status_code == 200, answer.text
    assert list(database.reservations) == [answer.json()["data"]["credit_reservation_id"]]  # type: ignore[attr-defined]


class _TimedSdkDatabase(_SdkLeasedDatabase):
    """The same client, for any transaction's first read (whether the request
    was made before, which it was not), and with hooks at the answers to the
    statements that change rows."""

    hooks: dict[str, list[Callable[[], None]]]

    def _execute_streaming_sql(self, **kwargs: Any) -> Any:
        request = kwargs["request"]
        if request.sql == _SELECT_LEASE_ADMIT_GUARD_SQL:
            return super()._execute_streaming_sql(**kwargs)
        self.calls.append("read")
        tx_id = self._new_tx_id()
        staged = self._staged[tx_id] = _FakeTransaction(self._fake_db)
        assert staged.execute_sql(request.sql, params=self._decode_params(request, request.param_types)) == []
        return iter([PartialResultSet(metadata=ResultSetMetadata(
            transaction=Transaction(id=tx_id), row_type=StructType(fields=[]),
        ))])

    def _execute_batch_dml(self, **kwargs: Any) -> ExecuteBatchDmlResponse:
        begins = not kwargs["request"].transaction.id
        answer = super()._execute_batch_dml(**kwargs)
        if begins:
            # A first statement begins its transaction, and its answer names it.
            answer.result_sets[0].metadata = ResultSetMetadata(transaction=Transaction(id=next(reversed(self._staged))))
        self._answered("batch_dml")
        return answer

    def _execute_sql(self, **kwargs: Any) -> Any:
        answer = super()._execute_sql(**kwargs)
        self._answered("update")
        return answer

    def _answered(self, name: str) -> None:
        if self.hooks[name]:
            self.hooks[name].pop(0)()


def _timed_sdk(
    store: Any, database: Any, monkeypatch: pytest.MonkeyPatch, clock: Clock, *, multiplexed: bool = False,
) -> _TimedSdkDatabase:
    sdk = _TimedSdkDatabase(database, monkeypatch, multiplexed=multiplexed)
    sdk.hooks = {"batch_dml": [], "update": []}
    _HARNESSES.append(sdk)
    # The client's own waits and deadlines go by the same clock.
    for module in (sdk_helpers, sdk_session):
        monkeypatch.setattr(module, "time", SimpleNamespace(time=clock.monotonic, sleep=lambda _seconds: None))
    store._param_types = spanner_param_types
    monkeypatch.setattr(database, "run_in_transaction", sdk.run_in_transaction)
    snapshot = database.snapshot

    def snapshot_in_time(**options: Any) -> Any:
        if shared_rpc_budget_remaining() == 0:
            raise DeadlineExceeded("the client sends no read")
        return snapshot(**options)

    monkeypatch.setattr(database, "snapshot", snapshot_in_time)
    return sdk


# Who makes the hold: the reserve itself, or a lease's owner, whose insert reads
# the lease first once the owner names it.
HOLDS: dict[str, tuple[dict[str, Any] | None, list[str]]] = {
    "reserved": (None, ["read", "batch_dml"]),
    "leased": (ADMIT_WITHOUT_LEASE, ["batch_dml"]),
    "leased by name": (ADMIT_WITH_LEASE, ["read", "batch_dml"]),
}
holds = pytest.mark.parametrize("hold", HOLDS)
sessions = pytest.mark.parametrize("multiplexed", [False, True], ids=["session", "multiplexed"])


def _held(hold: str, database: Any, monkeypatch: pytest.MonkeyPatch) -> tuple[TestClient, Callable[[], list[str]]]:
    """The application for such a hold, and what the owner was asked."""
    answer, _statements = HOLDS[hold]
    door, _client = _install_door(monkeypatch, answer or ADMIT_WITHOUT_LEASE)
    _seed_lease(database)
    _freeze_gateway_clock(monkeypatch, FIXED_NOW)
    settings = _pilot() if answer else Settings(environment="test", settle_outbox_enabled=True)
    return _app(settings), lambda: [path for path, _body in door.seen]


@sessions
@holds
@pytest.mark.parametrize("ends", ["with the last statement", "before the commit", "with the commit's answer"])
def test_the_callers_time_ends_at_the_commit(
    seeded: Any, clock: Clock, monkeypatch: pytest.MonkeyPatch, ends: str, hold: str, multiplexed: bool
) -> None:
    """With no time left no commit is sent, the transaction is rolled back and
    a lease's hold goes back; a commit answered as the time ends is the answer
    all the same."""
    store, database, key = seeded
    sdk = _timed_sdk(store, database, monkeypatch, clock, multiplexed=multiplexed)
    client, asked = _held(hold, database, monkeypatch)
    end = clock.now + 7

    def runs_out() -> None:
        clock.now = end

    def answered_at_the_end(staged: _FakeTransaction) -> None:
        assert database._try_commit(staged)
        runs_out()

    if ends == "with the last statement":
        sdk.hooks["batch_dml"].append(runs_out)
    elif ends == "with the commit's answer":
        sdk.commit_actions.append(answered_at_the_end)
    else:
        commit = sdk_transaction.Transaction.commit

        def late(self: Any, *args: Any, **kwargs: Any) -> Any:
            runs_out()
            return commit(self, *args, **kwargs)

        monkeypatch.setattr(sdk_transaction.Transaction, "commit", late)
    answer = _post(client, key.hash, "7500", idempotency_key=ENCLAVE_KEY)
    leased, statements = HOLDS[hold]
    if ends != "with the commit's answer":
        assert (answer.status_code, answer.headers["Retry-After"]) == (503, "1")
        assert sdk.calls == [*statements, "rollback"] and sdk._staged == {}
        assert database.gateway_authorizations == {} and database.reservations == {}
        assert asked() == (["/v1/authorize", "/v1/refund"] if leased else [])
        return
    assert answer.status_code == 200, answer.text
    assert sdk.calls == [*statements, "commit"]
    data = answer.json()["data"]
    assert list(database.gateway_authorizations) == [data["authorization_id"]]
    assert list(database.reservations) == [data["credit_reservation_id"]]
    assert asked() == (["/v1/authorize"] if leased else [])


@sessions
@holds
@pytest.mark.parametrize("first", ["aborted", "reset", "reset once applied"])
def test_a_commit_sent_before_the_last_one_may_have_applied(
    seeded: Any,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
    first: str,
    hold: str,
    multiplexed: bool,
) -> None:
    """The last commit is not sent, but one before it was: of an earlier run,
    or of the same transaction, which the client sends again after a reset.
    Nobody knows whether that one applied, so a lease's hold stays."""
    store, database, key = seeded
    sdk = _timed_sdk(store, database, monkeypatch, clock, multiplexed=multiplexed)
    client, asked = _held(hold, database, monkeypatch)
    end = clock.now + 7
    applied = first == "reset once applied"

    def runs_out() -> None:
        clock.now = end

    def unanswered(staged: _FakeTransaction) -> None:
        assert not applied or database._try_commit(staged)
        if first == "aborted":
            sdk.hooks["batch_dml"].append(runs_out)  # in the run that follows
            raise Aborted("lost commit answer")
        runs_out()
        raise InternalServerError("RST_STREAM")

    sdk.commit_actions.append(unanswered)
    answer = _post(client, key.hash, "7500", idempotency_key=ENCLAVE_KEY)
    assert (answer.status_code, answer.headers["Retry-After"]) == (503, "1")
    leased, statements = HOLDS[hold]
    # What was sent can't be rolled back; the run that sent nothing is.
    assert sdk.calls == [*statements, "commit", *([*statements, "rollback"] if first == "aborted" else [])]
    assert sdk._staged == {}
    assert len(database.gateway_authorizations) == len(database.reservations) == applied
    assert asked() == (["/v1/authorize"] if leased else [])


@sessions
def test_a_refusal_as_the_time_ends_is_still_the_answer(
    seeded: Any, clock: Clock, monkeypatch: pytest.MonkeyPatch, multiplexed: bool
) -> None:
    """The client rolls a refused transaction back itself, and what it can't
    send hides the refusal."""
    store, database, key = seeded
    database.typed[CREDIT_BALANCE_TABLE][(WORKSPACE, 0)]["total_credits"] = 0
    sdk = _timed_sdk(store, database, monkeypatch, clock, multiplexed=multiplexed)
    client, _asked = _held("reserved", database, monkeypatch)
    end = clock.now + 7

    def runs_out() -> None:
        clock.now = end

    # The batch finds no credit, and the reserve looks at the row by itself.
    sdk.hooks["update"].append(runs_out)
    answer = _post(client, key.hash, "7500", idempotency_key=ENCLAVE_KEY)
    assert answer.status_code == 402, answer.text
    assert sdk.calls == ["read", "batch_dml", "rollback", "read", "update", "rollback"]
    assert database.reservations == {}


@pytest.mark.parametrize(
    ("told", "door_waits", "asked"),
    [
        ((), 1.5, True),
        (("28000",), 1.5, True),
        # Three seconds go by before, and half a one is the answer's margin.
        (("5000",), 1.5, True),
        (("4999",), 1.5, False),
        (("4999",), 1.0, True),
        (("4499",), 1.0, False),
        (("3500",), 1.0, False),
    ],
)
def test_a_front_door_is_asked_only_with_its_whole_time_left(
    seeded: Any,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    told: tuple[str, ...],
    door_waits: float,
    asked: bool,
) -> None:
    """The owner holds before it answers, so an answer that comes too late to
    be used leaves a hold that nobody can give back. With less time the reserve
    makes its own."""
    _store, database, key = seeded
    door, _client = _install_door(monkeypatch, ADMIT_WITHOUT_LEASE)
    _freeze_gateway_clock(monkeypatch, FIXED_NOW)

    def verified(**_kwargs: Any) -> bool:
        clock.now += 3
        return True

    monkeypatch.setattr(gateway, "verify_boot_auth", verified)
    caplog.set_level("INFO")
    client = _app(_pilot(fastpath_front_door_timeout_seconds=door_waits))
    answer = _post(client, key.hash, *told, idempotency_key=ENCLAVE_KEY)
    if told == ("3500",):
        assert answer.status_code == 503, answer.text  # nothing is left for a reserve either
        assert database.reservations == {}
    else:
        assert answer.status_code == 200, answer.text
        assert list(database.reservations) == [answer.json()["data"]["credit_reservation_id"]]
    assert [path for path, _body in door.seen] == (["/v1/authorize"] if asked else [])
    passed_over = f"fastpath pilot passed over reason=time_left workspace_id={WORKSPACE}"
    assert [record.getMessage() for record in caplog.records].count(passed_over) == (0 if asked else 1)


_ANSWERS: dict[str, Any] = {
    "Commit": CommitResponse(), "ExecuteBatchDml": ExecuteBatchDmlResponse(),
    "BeginTransaction": Transaction(), "Rollback": Empty(),
}


class _Channel(grpc.Channel):
    """The network below the generated Spanner client: every call takes a time
    and answers as told."""

    def __init__(self, clock: Clock, answers: list[tuple[float, Exception | None]]) -> None:
        self.clock, self.answers = clock, answers
        # Each attempt: its method, when it began, and how long it was given.
        self.attempts: list[tuple[str, float, float]] = []

    def unary_unary(self, method: str, *_args: Any, **_kwargs: Any) -> Any:
        name = method.removeprefix("/google.spanner.v1.Spanner/")

        def call(_request: Any, *, timeout: float, **_kwargs: Any) -> tuple[Any, Any]:
            self.attempts.append((name, self.clock.now, timeout))
            takes, error = self.answers.pop(0)
            self.clock.now += min(takes, timeout)
            if takes > timeout:
                raise DeadlineExceeded("the attempt's own time")
            if error is not None:
                raise error
            return _ANSWERS[name], None

        return SimpleNamespace(with_call=call)

    def unary_stream(self, *_args: Any, **_kwargs: Any) -> Any:
        return lambda *_args, **_kwargs: pytest.fail("a stream")

    stream_unary = stream_stream = unary_stream

    def subscribe(self, *_args: Any, **_kwargs: Any) -> None: ...

    def unsubscribe(self, *_args: Any, **_kwargs: Any) -> None: ...

    def close(self) -> None: ...

    def __enter__(self) -> _Channel:
        return self

    def __exit__(self, *_args: Any) -> None: ...


def _generated_client(clock: Clock, channel: _Channel, monkeypatch: pytest.MonkeyPatch, oversleeps: float = 0) -> Any:
    """The generated client on this network, under the storage's deadlines."""
    api = SpannerClient(transport=SpannerGrpcTransport(channel=channel))
    storage_gcp_io.configure_spanner_rpc_deadlines(
        SimpleNamespace(spanner_api=api, run_in_transaction=lambda *_args, **_kwargs: None)
    )
    monkeypatch.setattr(retry_base, "time", clock)
    monkeypatch.setattr(retry_unary, "time", SimpleNamespace(
        monotonic=clock.monotonic, sleep=lambda seconds: clock.sleep(seconds + oversleeps),
    ))
    return api


def _commit() -> CommitRequest:
    """Of a transaction of its own: Spanner gives no ID twice."""
    return CommitRequest(session="a session", transaction_id=uuid4().bytes)


# The calls of a transaction that the generated client tries again by itself.
TRIED_AGAIN = pytest.mark.parametrize(("name", "method", "asks"), [
    ("Commit", "commit", _commit),
    ("ExecuteBatchDml", "execute_batch_dml", lambda: ExecuteBatchDmlRequest(session="a session")),
    ("BeginTransaction", "begin_transaction", lambda: BeginTransactionRequest(session="a session")),
], ids=["commit", "batch", "begin"])


@TRIED_AGAIN
@pytest.mark.parametrize(
    ("answers", "oversleeps", "attempts", "answered"),
    [
        # Answered at once.
        ([(6.0, None)], 0.0, 1, True),
        # Tried again with less than a second left, and answered in time.
        ([(6.25, ServiceUnavailable("reset")), (0.25, None)], 0.0, 2, True),
        # Tried again, and cut at the caller's end.
        ([(6.25, ServiceUnavailable("reset")), (1.25, None)], 0.0, 2, False),
        # Not tried again once the wait for it took the rest.
        ([(6.25, ServiceUnavailable("reset"))], 1.0, 1, False),
    ],
)
def test_a_call_tried_again_has_what_is_left_and_no_more(
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    method: str,
    asks: Callable[[], Any],
    answers: list[tuple[float, Exception | None]],
    oversleeps: float,
    attempts: int,
    answered: bool,
) -> None:
    """The generated client itself tries such a call again that met
    Unavailable, and gives it all of the first one's time again when under a
    second is left. Here it has what is left of the caller's."""
    channel = _Channel(clock, list(answers))
    api = _generated_client(clock, channel, monkeypatch, oversleeps)
    end = clock.now + 7
    failed = None
    with spanner_rpc_until(end):
        try:
            getattr(api, method)(asks())
        except DeadlineExceeded as error:
            failed = error
    assert (failed is None) == answered
    # One was sent, whatever became of the last.
    assert failed is None or not commit_never_sent(failed)
    assert [made for made, _began, _given in channel.attempts] == [name] * attempts
    assert channel.answers == []
    for _made, began, given in channel.attempts:
        assert given > 0 and began + given == pytest.approx(end)
    assert clock.now <= end or oversleeps


@TRIED_AGAIN
@pytest.mark.parametrize(("pause", "sent"), [(0.0, True), (6.75, True), (7.0, False), (8.0, False)])
def test_a_pause_before_a_call_is_part_of_its_time(
    clock: Clock, monkeypatch: pytest.MonkeyPatch, name: str, method: str, asks: Callable[[], Any], pause: float, sent: bool
) -> None:
    """The process may stand still between the look at the clock and the call."""
    channel = _Channel(clock, [(0.0, None)])
    api = _generated_client(clock, channel, monkeypatch)
    with_timeout = retry_base._BaseRetry.with_timeout

    def paused(self: Any, timeout: float | None) -> Any:
        clock.now += pause
        return with_timeout(self, timeout)

    monkeypatch.setattr(retry_base._BaseRetry, "with_timeout", paused)
    began = clock.now
    with spanner_rpc_until(began + 7):
        if sent:
            getattr(api, method)(asks())
        else:
            with pytest.raises(DeadlineExceeded) as refused:
                getattr(api, method)(asks())
            assert commit_never_sent(refused.value) == (name == "Commit")
    assert channel.attempts == ([(name, began + pause, pytest.approx(7 - pause))] if sent else [])


def test_only_a_transaction_that_sent_no_commit_says_so(clock: Clock, monkeypatch: pytest.MonkeyPatch) -> None:
    """A commit may be answered with a token for one more, and the client sends
    one again after a reset: the first may have applied."""
    channel = _Channel(clock, [(1.0, None)])
    api = _generated_client(clock, channel, monkeypatch)

    def refused(request: CommitRequest) -> bool:
        with pytest.raises(DeadlineExceeded) as error:
            api.commit(request)
        return commit_never_sent(error.value)

    one = _commit()
    with spanner_rpc_until(clock.now + 1):
        api.commit(one)
        assert refused(one) is False
        assert refused(_commit()) is True
        # One of no transaction has nothing to roll back, and nobody to tell.
        assert refused(CommitRequest(session="a session")) is False
    assert not commit_never_sent(ValueError("another error"))
    assert len(channel.attempts) == 1


def test_a_rollback_has_its_floor_whatever_is_left(clock: Clock, monkeypatch: pytest.MonkeyPatch) -> None:
    channel = _Channel(clock, [(0.0, None)] * 3)
    api = _generated_client(clock, channel, monkeypatch)
    rollback = RollbackRequest(session="a session", transaction_id=b"a transaction")
    with spanner_rpc_until(clock.now + 7):
        api.rollback(rollback)
        clock.now += 5.5
        api.rollback(rollback)
        clock.now += 8
        api.rollback(rollback)
        assert shared_rpc_budget_remaining() == 0
    assert [given for _name, _began, given in channel.attempts] == [pytest.approx(7), pytest.approx(2), pytest.approx(2)]
    # The asynchronous settle counts its rollbacks into its own time.
    another = RollbackRequest(session="a session", transaction_id=b"another transaction")
    with spanner_rpc_deadline(clock.now + 1), pytest.raises(DeadlineExceeded) as refused:
        clock.now += 1
        api.rollback(another)
    assert not commit_never_sent(refused.value)
    assert len(channel.attempts) == 3
