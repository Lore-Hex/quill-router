"""A leased authorize (SpannerStore._authorize_gateway_leased, tag
tr_authorize_leased) whose first commit applied but whose answer was lost:
the Spanner client runs the transaction again by itself, and the second
run's inserts meet the first run's rows (AlreadyExists). Those rows are this
attempt's own authorization, admitted, so the answer is ACCEPTED and the
lease's hold is kept, as Go's own-id check answers it (Landed,
docs/design/fast-admission-e2-decide.md section 8.4). Another attempt's row
under the same idempotency scope still answers as a replay, and the hold
this attempt took goes back.

The transaction runs through the real google-cloud-spanner Session and
Transaction (run_in_transaction, batch_update, commit, rollback), with only
the RPCs answered from the fake database: the second run, and the
AlreadyExists it meets, are the client library's own.
"""

from __future__ import annotations

import datetime as dt
import time
from collections.abc import Callable
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException, Request
from google.api_core.exceptions import Aborted, AlreadyExists, ServiceUnavailable
from google.cloud.spanner_v1 import _helpers as sdk_helpers
from google.cloud.spanner_v1 import param_types as spanner_param_types
from google.cloud.spanner_v1.session import Session
from google.cloud.spanner_v1.types import (
    CommitResponse,
    ExecuteBatchDmlResponse,
    ResultSet,
    ResultSetMetadata,
    ResultSetStats,
    Transaction,
)
from google.rpc import code_pb2
from google.rpc.status_pb2 import Status

from tests.fakes.spanner import _FakeTransaction, make_fake_store
from tests.test_fastpath_frontdoor import _Door, _transport
from trusted_router import storage_gcp
from trusted_router import storage_gcp_io as gcp_io
from trusted_router.config import Settings
from trusted_router.routes.internal import gateway
from trusted_router.schemas import GatewayAuthorizeRequest
from trusted_router.services import fastpath_frontdoor as fd
from trusted_router.storage import _STORE_PROXY, configure_store
from trusted_router.storage_gcp_authorize import AuthorizeOutcome
from trusted_router.storage_gcp_counters import CREDIT_BALANCE_TABLE
from trusted_router.storage_gcp_keys import _gateway_authorization_idempotency_index_id
from trusted_router.storage_models import CreditAccount, Workspace

WORKSPACE = "ws-leased-own-row"
MODEL = "anthropic/claude-haiku-4.5"
# The key the enclave presents on every authorize (and on its retry after a
# lost answer): the production idempotency scope is derived from it.
ENCLAVE_KEY = "tr-gateway-" + "ab" * 16
ADMIT = {"Status": "admitted", "Envelope": "sealed-own-attempt", "EndOfLife": "2026-12-14T20:00:00Z"}
REFUND_WON = {"Status": "won", "Kind": "refund", "Charge": 0}
COMMIT_TIMESTAMP = dt.datetime(2026, 12, 14, 18, 0, tzinfo=dt.UTC)
_ORIGINAL_AUTHORIZE = storage_gcp.SpannerStore.authorize_gateway_typed


def _pilot() -> Settings:
    return Settings(
        environment="test",
        service_surface="internal",
        fastpath_pilot_enabled=True,
        fastpath_pilot_workspaces=WORKSPACE,
        settle_outbox_enabled=True,
    )


@pytest.fixture
def seeded() -> Any:
    prev = _STORE_PROXY.target
    store, database = make_fake_store(
        request_record_write_mode="typed",
        operational_analytics_outbox_enabled=True,
        generation_records_enabled=True,
        analytics_outbox_enabled=True,
    )
    workspace = Workspace(id=WORKSPACE, name="LeasedOwnRow", owner_user_id="user-own-row")
    store._write_entity("workspace", workspace.id, workspace)
    store._write_entity("credit", workspace.id, CreditAccount(workspace_id=workspace.id))
    database.typed.setdefault(CREDIT_BALANCE_TABLE, {})[(workspace.id, 0)] = {
        "workspace_id": workspace.id,
        "shard": 0,
        "total_credits": 50_000_000,
        "total_usage": 0,
        "reserved": 0,
        "source_updated_at": None,
        "updated_at": None,
    }
    _raw, key = store.api_keys.create(
        workspace_id=workspace.id, name="own-row-key", creator_user_id=workspace.owner_user_id,
    )
    configure_store(store)
    try:
        yield store, database, key
    finally:
        if prev is not None:
            configure_store(prev)


def _request() -> Request:
    return Request({
        "type": "http",
        "method": "POST",
        "path": "/",
        "headers": [(b"x-tr-boot-auth", b"kid=boot-own-row,sig=x")],
    })


def _body(key_hash: str, **overrides: Any) -> GatewayAuthorizeRequest:
    options: dict[str, Any] = {
        "api_key_hash": key_hash,
        "model": MODEL,
        "estimated_input_tokens": 100,
        "max_output_tokens": 100,
        "stream": False,
        "route_type": "chat.completions",
    }
    options.update(overrides)
    return GatewayAuthorizeRequest(**options)


def _install_door(monkeypatch: pytest.MonkeyPatch) -> _Door:
    monkeypatch.setattr(gateway, "verify_boot_auth", lambda **_kwargs: True)
    door = _Door({"/v1/authorize": dict(ADMIT), "/v1/refund": dict(REFUND_WON)})
    client = fd.FrontDoorClient(
        lambda _budget: ("10.0.0.1:8080",),
        timeout_seconds=1.5,
        clock=lambda: 0.0,
        transport=_transport({"10.0.0.1:8080": door}),
    )
    monkeypatch.setattr(gateway, "_fastpath_client", client)
    return door


def _record_authorize_calls(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The keyword arguments the route gives the store, so a test can name
    this attempt's authorization id and idempotency key, or make another
    attempt of the same request. Patched on the class, never the proxy."""
    calls: list[dict[str, Any]] = []

    def recording(self: Any, **kwargs: Any) -> Any:
        calls.append(dict(kwargs))
        return _ORIGINAL_AUTHORIZE(self, **kwargs)

    monkeypatch.setattr(storage_gcp.SpannerStore, "authorize_gateway_typed", recording)
    return calls


class _SdkDatabase:
    """The real google-cloud-spanner Session and Transaction, answered from
    the fake database: Session.run_in_transaction and its retry of Aborted,
    Transaction.batch_update with its inline begin, Transaction.commit and
    rollback, and storage_gcp_io's RPC deadlines, with no network and no
    sleeping. Only the RPCs are stubbed: begin, batch DML, commit, rollback.
    The leased insert reads nothing inside its transaction, so a read RPC
    fails the test.
    """

    name = "projects/offline/instances/offline/databases/offline"
    database_id = "offline"
    _route_to_leader_enabled = False
    _directed_read_options = None
    _next_nth_request = 1
    log_commit_stats = False
    default_transaction_options = SimpleNamespace(default_read_write_transaction_options=None)
    _instance = SimpleNamespace(
        instance_id="offline",
        _client=SimpleNamespace(project="offline", _client_context=None, _query_options=None),
    )

    def __init__(self, fake_db: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        self._fake_db = fake_db
        self._tx_seq = 0
        self._staged: dict[bytes, _FakeTransaction] = {}
        self.calls: list[str] = []
        self.batch_codes: list[int] = []
        # Run before a batch's statements (one entry per batch RPC, None to
        # pass), and in place of a commit's apply (one entry per commit).
        self.batch_hooks: list[Callable[[], None] | None] = []
        self.commit_actions: list[Callable[[_FakeTransaction | None], None]] = []
        monkeypatch.setattr(sdk_helpers, "time", SimpleNamespace(sleep=lambda _s: None, time=time.time))
        self.spanner_api = SimpleNamespace(
            execute_streaming_sql=self._execute_streaming_sql,
            execute_batch_dml=self._execute_batch_dml,
            begin_transaction=self._begin_transaction,
            commit=self._commit,
            rollback=self._rollback,
        )
        self.session = Session(self)
        self.session._session_id = "offline"
        gcp_io.configure_spanner_rpc_deadlines(self)

    def _new_tx_id(self) -> bytes:
        self._tx_seq += 1
        return f"sdk-tx-{self._tx_seq}".encode()

    def _begin_transaction(self, **_kwargs: Any) -> Transaction:
        self.calls.append("begin")
        tx_id = self._new_tx_id()
        self._staged[tx_id] = _FakeTransaction(self._fake_db)
        return Transaction(id=tx_id)

    def _execute_streaming_sql(self, **_kwargs: Any) -> Any:
        raise AssertionError("the leased insert reads nothing inside its transaction")

    def _execute_batch_dml(self, **kwargs: Any) -> ExecuteBatchDmlResponse:
        self.calls.append("batch_dml")
        request = kwargs["request"]
        inline_begin = not request.transaction.id
        tx_id = self._new_tx_id() if inline_begin else bytes(request.transaction.id)
        staged = self._staged.setdefault(tx_id, _FakeTransaction(self._fake_db))
        statements = [
            (
                statement.sql,
                {
                    name: sdk_helpers._parse_value_pb(value, statement.param_types[name], name)
                    for name, value in statement._pb.params.fields.items()
                },
                statement.param_types,
            )
            for statement in request.statements
        ]
        if self.batch_hooks:
            hook = self.batch_hooks.pop(0)
            if hook is not None:
                hook()
        status, counts = staged.batch_update(statements)
        self.batch_codes.append(status.code)
        result_sets = [ResultSet(stats=ResultSetStats(row_count_exact=count)) for count in counts]
        if inline_begin:
            if result_sets:
                # The inline begin's transaction id rides on the first
                # result set, as Spanner answers it.
                result_sets[0].metadata = ResultSetMetadata(transaction=Transaction(id=tx_id))
            else:
                # A first statement that failed began no transaction.
                self._staged.pop(tx_id, None)
        return ExecuteBatchDmlResponse(
            status=Status(code=status.code, message=status.message),
            result_sets=result_sets,
        )

    def _commit(self, **kwargs: Any) -> CommitResponse:
        self.calls.append("commit")
        req = kwargs.get("request")
        tx_id = bytes(req.transaction_id if req is not None else kwargs["transaction_id"])
        staged = self._staged.pop(tx_id, None)
        if self.commit_actions:
            self.commit_actions.pop(0)(staged)
        else:
            assert staged is not None and self._fake_db._try_commit(staged)
        return CommitResponse(commit_timestamp=COMMIT_TIMESTAMP)

    def _rollback(self, **kwargs: Any) -> None:
        self.calls.append("rollback")
        self._staged.pop(bytes(kwargs["transaction_id"]), None)

    def metadata_and_request_id(self, _nth_request: Any, _attempt: Any, metadata: Any, _span: Any) -> tuple[Any, None]:
        return metadata, None

    def with_error_augmentation(self, *_args: Any) -> tuple[list[Any], Any]:
        return [], nullcontext()

    def run_in_transaction(self, callback: Any, **kwargs: Any) -> Any:
        return self.session.run_in_transaction(callback, **kwargs)


def _attach_sdk_runner(store: Any, database: Any, monkeypatch: pytest.MonkeyPatch) -> _SdkDatabase:
    sdk_db = _SdkDatabase(database, monkeypatch)
    store._param_types = spanner_param_types
    monkeypatch.setattr(database, "run_in_transaction", sdk_db.run_in_transaction)
    return sdk_db


def _commit_then_lose_the_answer(database: Any) -> Callable[[_FakeTransaction | None], None]:
    """The first commit applies on the server; its answer is lost, and the
    client sees Aborted, which its own runner retries."""

    def action(staged: _FakeTransaction | None) -> None:
        assert staged is not None and database._try_commit(staged)
        raise Aborted("lost commit answer")

    return action


def _scope_row(database: Any, key_hash: str, idempotency_key: str) -> dict[str, Any]:
    scope = _gateway_authorization_idempotency_index_id(WORKSPACE, key_hash, idempotency_key)
    return dict(database.reservations[database.reservation_idemp[scope]])


@pytest.mark.parametrize("presented", [ENCLAVE_KEY, None], ids=["enclave_key", "minted_key"])
def test_own_rows_landed_by_a_lost_commit_answer_are_accepted_and_keep_the_hold(
    seeded: Any, monkeypatch: pytest.MonkeyPatch, presented: str | None,
) -> None:
    store, database, key = seeded
    sdk_db = _attach_sdk_runner(store, database, monkeypatch)
    door = _install_door(monkeypatch)
    calls = _record_authorize_calls(monkeypatch)
    sdk_db.commit_actions.append(_commit_then_lose_the_answer(database))

    body = _body(key.hash, idempotency_key=presented) if presented else _body(key.hash)
    data = gateway._authorize_gateway_sync(_request(), body, _pilot())["data"]

    # The client ran the transaction again by itself, and the second run's
    # inserts met the first run's rows.
    assert sdk_db.calls == ["batch_dml", "commit", "batch_dml"]
    assert sdk_db.batch_codes == [code_pb2.OK, code_pb2.ALREADY_EXISTS]
    (call,) = calls
    own_id = call["authorization_id"]
    idempotency_key = call["idempotency_key"]
    if presented is not None:
        assert idempotency_key == presented
    # The rows are this attempt's, under the production idempotency scope.
    scope_row = _scope_row(database, key.hash, idempotency_key)
    assert scope_row["authorization_id"] == own_id
    assert list(database.gateway_authorizations) == [own_id]
    assert len(database.reservations) == 1
    stored = store.get_gateway_authorization(own_id)
    assert stored is not None
    assert stored.credit_reservation_id == scope_row["reservation_id"]
    assert stored.fastpath_envelope == ADMIT["Envelope"] and not stored.settled
    # Accepted: this attempt's own authorization answers, not as a replay.
    assert data["authorization_id"] == own_id
    assert not data.get("idempotent_replay")
    # The hold is kept: the front door admitted it and was never asked to
    # refund it.
    assert [path for path, _sent in door.seen] == ["/v1/authorize"]


@pytest.mark.parametrize(
    "lands",
    ["before_the_first_statement", "while_the_commit_answer_is_lost"],
)
def test_another_attempts_row_still_replays_and_gives_this_hold_back(
    seeded: Any, monkeypatch: pytest.MonkeyPatch, lands: str,
) -> None:
    """The control: the same AlreadyExists, from the scope's unique index,
    for a row another attempt of the same request (the same key and body,
    its own authorization id and lease) committed first."""
    store, database, key = seeded
    fake_run = database.run_in_transaction
    sdk_db = _attach_sdk_runner(store, database, monkeypatch)
    door = _install_door(monkeypatch)
    calls = _record_authorize_calls(monkeypatch)
    other_id = "auth-other-attempt"
    other_envelope = "sealed-other-attempt"

    def other_attempt_lands() -> None:
        (call,) = calls
        database.run_in_transaction = fake_run
        try:
            outcome, other = _ORIGINAL_AUTHORIZE(
                store, **{**call, "authorization_id": other_id, "fastpath_envelope": other_envelope},
            )
        finally:
            database.run_in_transaction = sdk_db.run_in_transaction
        assert outcome == AuthorizeOutcome.ACCEPTED
        assert other is not None and other.id == other_id

    if lands == "before_the_first_statement":
        sdk_db.batch_hooks.append(other_attempt_lands)
        expected_calls = ["batch_dml"]
        expected_codes = [code_pb2.ALREADY_EXISTS]
    else:
        def lose_the_answer(_staged: _FakeTransaction | None) -> None:
            # This attempt's commit did not apply; the other's landed meanwhile.
            other_attempt_lands()
            raise Aborted("lost commit answer")

        sdk_db.commit_actions.append(lose_the_answer)
        expected_calls = ["batch_dml", "commit", "batch_dml"]
        expected_codes = [code_pb2.OK, code_pb2.ALREADY_EXISTS]

    data = gateway._authorize_gateway_sync(
        _request(), _body(key.hash, idempotency_key=ENCLAVE_KEY), _pilot(),
    )["data"]

    assert sdk_db.calls == expected_calls
    assert sdk_db.batch_codes == expected_codes
    (call,) = calls
    # The other attempt's authorization answers, as a replay.
    assert data["authorization_id"] == other_id
    assert data.get("idempotent_replay") is True
    assert _scope_row(database, key.hash, ENCLAVE_KEY)["authorization_id"] == other_id
    assert list(database.gateway_authorizations) == [other_id]
    assert call["authorization_id"] not in database.gateway_authorizations
    # This attempt's hold, not the other's, goes back.
    assert [path for path, _sent in door.seen] == ["/v1/authorize", "/v1/refund"]
    assert door.seen[1][1]["Envelope"] == ADMIT["Envelope"]


def test_an_own_row_check_that_cannot_read_keeps_the_hold_and_answers_503(
    seeded: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After AlreadyExists, the row under our id cannot be read: it may be
    our own, so the hold is kept (503, Retry-After), never refunded."""
    store, database, key = seeded
    sdk_db = _attach_sdk_runner(store, database, monkeypatch)
    door = _install_door(monkeypatch)
    calls = _record_authorize_calls(monkeypatch)
    lost = _commit_then_lose_the_answer(database)
    answer_lost: list[bool] = []

    def commit_then_lose_the_answer(staged: _FakeTransaction | None) -> None:
        answer_lost.append(True)
        lost(staged)

    original_get = storage_gcp.SpannerStore.get_gateway_authorization

    def get_after_the_lost_answer(self: Any, authorization_id: str) -> Any:
        if answer_lost:
            raise ServiceUnavailable("read unavailable")
        return original_get(self, authorization_id)

    monkeypatch.setattr(storage_gcp.SpannerStore, "get_gateway_authorization", get_after_the_lost_answer)
    sdk_db.commit_actions.append(commit_then_lose_the_answer)

    with pytest.raises(HTTPException) as caught:
        gateway._authorize_gateway_sync(_request(), _body(key.hash, idempotency_key=ENCLAVE_KEY), _pilot())

    assert caught.value.status_code == 503
    assert (caught.value.headers or {}).get("Retry-After") == "1"
    assert sdk_db.calls == ["batch_dml", "commit", "batch_dml"]
    (call,) = calls
    assert list(database.gateway_authorizations) == [call["authorization_id"]]
    assert [path for path, _sent in door.seen] == ["/v1/authorize"]


def test_own_rows_without_an_idempotency_scope_are_accepted(
    seeded: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A store caller without an idempotency key (the route always has one):
    no scope to replay by, and the own-id check alone answers the second
    run's AlreadyExists, which before was raised."""
    store, database, key = seeded
    sdk_db = _attach_sdk_runner(store, database, monkeypatch)
    sdk_db.commit_actions.append(_commit_then_lose_the_answer(database))

    verdict, authorization = store.authorize_gateway_typed(
        workspace_id=WORKSPACE,
        key_hash=key.hash,
        authorization_id="auth-own-row-unscoped",
        estimate=1_000,
        has_credit_candidate=True,
        reservation_usage_type="Credits",
        model_id=MODEL,
        provider="anthropic",
        requested_model_id=None,
        candidate_model_ids=[MODEL],
        region="us-central1",
        endpoint_id="ep-1",
        candidate_endpoint_ids=["ep-1"],
        idempotency_key=None,
        idempotency_fingerprint=None,
        skip_key_limit=True,
        created_at=COMMIT_TIMESTAMP,
        fastpath_envelope="sealed-unscoped",
        fastpath_end_of_life="2026-12-14T20:00:00Z",
    )

    assert sdk_db.calls == ["batch_dml", "commit", "batch_dml"]
    assert sdk_db.batch_codes == [code_pb2.OK, code_pb2.ALREADY_EXISTS]
    assert verdict == AuthorizeOutcome.ACCEPTED
    assert authorization is not None and authorization.id == "auth-own-row-unscoped"
    assert list(database.gateway_authorizations) == ["auth-own-row-unscoped"]
    assert database.reservation_idemp == {}


def test_the_sdk_runner_raises_already_exists_from_the_second_run(
    seeded: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The harness's own control: the transaction alone, through
    run_in_transaction_with_retry, after a lost commit answer, ends in the
    client's AlreadyExists, so the store's handler is what the tests above
    exercise."""
    store, database, key = seeded
    sdk_db = _attach_sdk_runner(store, database, monkeypatch)
    sdk_db.commit_actions.append(_commit_then_lose_the_answer(database))
    from trusted_router.storage_gcp_batch_dml import execute_batch_dml
    from trusted_router.storage_gcp_counter_dml import reservation_insert_statement

    statement = reservation_insert_statement(
        spanner_param_types,
        reservation_id="res-harness",
        workspace_id=WORKSPACE,
        key_hash=key.hash,
        ws_shard=0,
        credit_shard=0,
        key_shard=0,
        credit_reserved_micro=0,
        key_reserved_micro=0,
        hold_usage_type="Credits",
        authorization_id="auth-harness",
        idempotency_scope=None,
        idempotency_fingerprint=None,
        expires_at=COMMIT_TIMESTAMP + dt.timedelta(hours=2),
    )
    with pytest.raises(AlreadyExists):
        gcp_io.run_in_transaction_with_retry(
            database, lambda transaction: execute_batch_dml(transaction, [statement], [(1,)]),
        )
    assert sdk_db.calls == ["batch_dml", "commit", "batch_dml"]
    assert "res-harness" in database.reservations
