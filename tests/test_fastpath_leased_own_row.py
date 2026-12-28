"""A leased authorize (SpannerStore._authorize_gateway_leased, tag
tr_authorize_leased) that meets its own rows: the transaction callback runs
again after a run whose commit applied, so the second run's inserts fail
with AlreadyExists on the rows the first run wrote. Those rows are this
attempt's own authorization, admitted: ACCEPTED, the lease's hold kept, as
Go's own-id check answers it (Landed, docs/design/fast-admission-e2-decide.md
section 8.4). Another attempt's row under the same idempotency scope, or any
row under our id that is not ours, still answers as today, and the hold this
attempt took goes back. Once a commit could have been sent, any other failure
(Unknown, DataLoss, Cancelled, a deadline, a resent commit refused) reads our
row back by the same check and never gives the hold back; a failure before
any commit could be sent gives it back.

The fault is injected: the first commit applies on the fake server and the
client is answered Aborted, which the client library's runner retries by
running the callback again. Spanner documents that an Aborted commit applied
nothing, and the Python client resends a commit that met a transport error
as the same transaction rather than running the callback again, so for
Python this is the defensive case the check covers; section 8.4 lists the
codes after which Go's client runs again a callback whose commit may have
applied. Everything after the injected answer is real: the transactions run
through the google-cloud-spanner Session and Transaction (inline begin on
batch DML, commit, the retry on Aborted, rollback, storage_gcp_io's RPC
deadlines), on a plain and a multiplexed session, with only the RPCs
answered from the fake database.
"""

from __future__ import annotations

import datetime as dt
import time
from collections.abc import Callable, Iterator
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException, Request
from google.api_core.exceptions import (
    Aborted,
    AlreadyExists,
    Cancelled,
    DataLoss,
    DeadlineExceeded,
    FailedPrecondition,
    InternalServerError,
    NotFound,
    PermissionDenied,
    ServiceUnavailable,
    Unauthenticated,
    Unknown,
)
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
from trusted_router.storage_errors import LeasedOutcomeUnknown
from trusted_router.storage_gcp_authorize import AuthorizeOutcome
from trusted_router.storage_gcp_counters import CREDIT_BALANCE_TABLE
from trusted_router.storage_gcp_keys import (
    SpannerApiKeys,
    _gateway_authorization_idempotency_index_id,
)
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

    def __init__(self, fake_db: Any, monkeypatch: pytest.MonkeyPatch, *, multiplexed: bool) -> None:
        self._fake_db = fake_db
        self._tx_seq = 0
        self._staged: dict[bytes, _FakeTransaction] = {}
        self.calls: list[str] = []
        self.batch_codes: list[int] = []
        # Run before a batch's statements (one entry per batch RPC, None to
        # pass), and in place of a commit's apply (one entry per commit).
        self.batch_hooks: list[Callable[[], None] | None] = []
        self.commit_actions: list[Callable[[_FakeTransaction | None], None]] = []
        # The transaction each commit RPC named, in order.
        self.commit_tx_ids: list[bytes] = []
        # Assertions that failed inside a stubbed RPC (every stub is wrapped
        # by _recorded). The store reads any
        # failure after a commit could be sent as an outcome not known, so
        # one raised there would not fail the test: the autouse fixture
        # below fails it instead.
        self.harness_errors: list[AssertionError] = []
        monkeypatch.setattr(sdk_helpers, "time", SimpleNamespace(sleep=lambda _s: None, time=time.time))
        self.spanner_api = SimpleNamespace(
            execute_streaming_sql=self._recorded(self._execute_streaming_sql),
            execute_batch_dml=self._recorded(self._execute_batch_dml),
            begin_transaction=self._recorded(self._begin_transaction),
            commit=self._recorded(self._commit),
            rollback=self._recorded(self._rollback),
        )
        # Production's read-write transactions may run on a multiplexed
        # session (the client then carries the aborted run's transaction id
        # into the retry); the tests run both kinds.
        self.session = Session(self, is_multiplexed=multiplexed)
        self.session._session_id = "offline"
        gcp_io.configure_spanner_rpc_deadlines(self)

    def _recorded(self, rpc: Callable[..., Any]) -> Callable[..., Any]:
        """A stubbed RPC whose failed assertions (its own checks, a hook's,
        a commit action's, the fake database's) are recorded for the autouse
        fixture, then raised as the RPC's failure."""

        def call(**kwargs: Any) -> Any:
            try:
                return rpc(**kwargs)
            except AssertionError as exc:
                self.harness_errors.append(exc)
                raise

        return call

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
        self.commit_tx_ids.append(tx_id)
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


_HARNESSES: list[_SdkDatabase] = []


@pytest.fixture(autouse=True)
def _harness_assertions_hold() -> Iterator[None]:
    """An assertion that failed inside a stubbed RPC fails the test, though
    the store answered the failure."""
    _HARNESSES.clear()
    yield
    errors = [error for harness in _HARNESSES for error in harness.harness_errors]
    _HARNESSES.clear()
    assert not errors, f"assertions failed inside the stubbed RPCs: {errors!r}"


def _attach_sdk_runner(
    store: Any, database: Any, monkeypatch: pytest.MonkeyPatch, *, multiplexed: bool = False,
) -> _SdkDatabase:
    sdk_db = _SdkDatabase(database, monkeypatch, multiplexed=multiplexed)
    _HARNESSES.append(sdk_db)
    store._param_types = spanner_param_types
    monkeypatch.setattr(database, "run_in_transaction", sdk_db.run_in_transaction)
    return sdk_db


SESSIONS = pytest.mark.parametrize("multiplexed", [False, True], ids=["session", "multiplexed"])


def _commit_then_lose_the_answer(database: Any) -> Callable[[_FakeTransaction | None], None]:
    """The injected fault: the first commit applies on the server and the
    client is answered Aborted, which its own runner retries by running the
    callback again."""

    def action(staged: _FakeTransaction | None) -> None:
        assert staged is not None and database._try_commit(staged)
        raise Aborted("lost commit answer")

    return action


def _scope_row(database: Any, key_hash: str, idempotency_key: str) -> dict[str, Any]:
    scope = _gateway_authorization_idempotency_index_id(WORKSPACE, key_hash, idempotency_key)
    return dict(database.reservations[database.reservation_idemp[scope]])


def _land_with_the_fake_runner(
    store: Any, database: Any, sdk_db: _SdkDatabase, fake_run: Any, **kwargs: Any,
) -> Any:
    """Another authorize, committed through the fake database's own runner
    while this attempt's transaction is in flight."""
    database.run_in_transaction = fake_run
    try:
        outcome, landed = _ORIGINAL_AUTHORIZE(store, **kwargs)
    finally:
        database.run_in_transaction = sdk_db.run_in_transaction
    assert outcome == AuthorizeOutcome.ACCEPTED and landed is not None
    return landed


def _record_typed_reads(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, bool]]:
    """The (authorization_id, require_reservation_match) calls made to
    read_gateway_authorization, as storage_gcp calls it (the own-row check
    and checked replay reads)."""
    reads: list[tuple[str, bool]] = []
    original = storage_gcp.read_gateway_authorization

    def recorded(
        snapshot: Any,
        param_types: Any,
        authorization_id: str,
        *,
        require_reservation_match: bool = False,
    ) -> Any:
        reads.append((authorization_id, require_reservation_match))
        return original(
            snapshot,
            param_types,
            authorization_id,
            require_reservation_match=require_reservation_match,
        )

    monkeypatch.setattr(storage_gcp, "read_gateway_authorization", recorded)
    return reads


def _fail_legacy_authorization_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    """The legacy entity store (get_gateway_authorization's fallback) is
    away: a leased row is never there, so no answer may depend on it."""

    def unavailable(self: Any, authorization_id: str) -> Any:
        raise ServiceUnavailable("legacy authorization store unavailable")

    monkeypatch.setattr(SpannerApiKeys, "get_gateway_authorization", unavailable)


@SESSIONS
@pytest.mark.parametrize("presented", [ENCLAVE_KEY, None], ids=["enclave_key", "minted_key"])
def test_own_rows_landed_by_a_lost_commit_answer_are_accepted_and_keep_the_hold(
    seeded: Any, monkeypatch: pytest.MonkeyPatch, presented: str | None, multiplexed: bool,
) -> None:
    store, database, key = seeded
    sdk_db = _attach_sdk_runner(store, database, monkeypatch, multiplexed=multiplexed)
    door = _install_door(monkeypatch)
    calls = _record_authorize_calls(monkeypatch)
    typed_reads = _record_typed_reads(monkeypatch)
    lost = _commit_then_lose_the_answer(database)
    snapshots_before_the_read: list[int] = []

    def commit_then_lose_the_answer(staged: _FakeTransaction | None) -> None:
        snapshots_before_the_read.append(len(database.snapshot_calls))
        lost(staged)

    sdk_db.commit_actions.append(commit_then_lose_the_answer)

    body = _body(key.hash, idempotency_key=presented) if presented else _body(key.hash)
    data = gateway._authorize_gateway_sync(_request(), body, _pilot())["data"]

    # The client ran the transaction again by itself, and the second run's
    # inserts met the first run's rows.
    assert sdk_db.calls == ["batch_dml", "commit", "batch_dml"]
    assert sdk_db.batch_codes == [code_pb2.OK, code_pb2.ALREADY_EXISTS]
    # The first read after the AlreadyExists is the own-id check's, and it is
    # strong: a stale snapshot could miss our row and send it to replay().
    (mark,) = snapshots_before_the_read
    assert database.snapshot_calls[mark] == {}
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
    # The own-row check reads strictly by typed row.
    assert typed_reads == [(own_id, True)]
    stored = store.get_gateway_authorization(own_id)
    assert stored is not None
    assert stored.credit_reservation_id == scope_row["reservation_id"]
    assert stored.fastpath_envelope == ADMIT["Envelope"] and not stored.settled
    # Accepted: this attempt's own authorization answers, not as a replay.
    assert data["authorization_id"] == own_id
    assert data["idempotent_replay"] is False
    # The hold is kept: the front door admitted it and was never asked to
    # refund it.
    assert [path for path, _sent in door.seen] == ["/v1/authorize"]


@SESSIONS
@pytest.mark.parametrize("legacy_reads", ["legacy_up", "legacy_down"])
@pytest.mark.parametrize(
    "lands",
    ["before_the_first_statement", "while_the_commit_answer_is_lost"],
)
def test_another_attempts_row_still_replays_and_gives_this_hold_back(
    seeded: Any, monkeypatch: pytest.MonkeyPatch, lands: str, legacy_reads: str, multiplexed: bool,
) -> None:
    """The control: the same AlreadyExists, from the scope's unique index,
    for a row another attempt of the same request (the same key and body,
    its own authorization id and lease) committed first. The legacy entity
    store being away changes nothing: the own-id check reads the typed row
    only."""
    store, database, key = seeded
    fake_run = database.run_in_transaction
    sdk_db = _attach_sdk_runner(store, database, monkeypatch, multiplexed=multiplexed)
    door = _install_door(monkeypatch)
    calls = _record_authorize_calls(monkeypatch)
    if legacy_reads == "legacy_down":
        _fail_legacy_authorization_reads(monkeypatch)
    typed_reads = _record_typed_reads(monkeypatch)
    other_id = "auth-other-attempt"
    other_envelope = "sealed-other-attempt"

    def other_attempt_lands() -> None:
        (call,) = calls
        other = _land_with_the_fake_runner(
            store, database, sdk_db, fake_run,
            **{**call, "authorization_id": other_id, "fastpath_envelope": other_envelope},
        )
        assert other.id == other_id

    if lands == "before_the_first_statement":
        sdk_db.batch_hooks.append(other_attempt_lands)
        expected_calls = ["batch_dml"]
        expected_codes = [code_pb2.ALREADY_EXISTS]
        # No run finished its statements, so no commit was sent: the row is
        # not ours and the own-row check does not read.
        expected_own_reads = 0
    else:
        def lose_the_answer(_staged: _FakeTransaction | None) -> None:
            # This attempt's commit did not apply; the other's landed meanwhile.
            other_attempt_lands()
            raise Aborted("lost commit answer")

        sdk_db.commit_actions.append(lose_the_answer)
        expected_calls = ["batch_dml", "commit", "batch_dml"]
        expected_codes = [code_pb2.OK, code_pb2.ALREADY_EXISTS]
        expected_own_reads = 1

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
    own_reads = [strict for auth_id, strict in typed_reads if auth_id == call["authorization_id"]]
    assert own_reads == [True] * expected_own_reads
    replay_reads = [strict for auth_id, strict in typed_reads if auth_id == other_id]
    assert replay_reads == [True]
    # This attempt's hold, not the other's, goes back.
    assert [path for path, _sent in door.seen] == ["/v1/authorize", "/v1/refund"]
    assert door.seen[1][1]["Envelope"] == ADMIT["Envelope"]


@SESSIONS
def test_a_row_under_our_id_naming_another_reservation_is_not_ours_and_replays(
    seeded: Any, monkeypatch: pytest.MonkeyPatch, multiplexed: bool,
) -> None:
    """Pins the reservation id in the own-id check: a row under our
    authorization id that names a reservation this attempt did not write is
    not ours, even unsettled, and answers as today (the route cannot mint a
    second request with our id; the test lands one directly)."""
    store, database, key = seeded
    fake_run = database.run_in_transaction
    sdk_db = _attach_sdk_runner(store, database, monkeypatch, multiplexed=multiplexed)
    door = _install_door(monkeypatch)
    calls = _record_authorize_calls(monkeypatch)
    same_id_envelope = "sealed-same-id"

    def same_id_lands_then_lose_the_answer(_staged: _FakeTransaction | None) -> None:
        # This attempt's commit did not apply. A row under our id, through
        # the same scope and with its own reservation id, landed meanwhile.
        (call,) = calls
        _land_with_the_fake_runner(
            store, database, sdk_db, fake_run, **{**call, "fastpath_envelope": same_id_envelope},
        )
        raise Aborted("lost commit answer")

    sdk_db.commit_actions.append(same_id_lands_then_lose_the_answer)
    data = gateway._authorize_gateway_sync(
        _request(), _body(key.hash, idempotency_key=ENCLAVE_KEY), _pilot(),
    )["data"]

    assert sdk_db.calls == ["batch_dml", "commit", "batch_dml"]
    assert sdk_db.batch_codes == [code_pb2.OK, code_pb2.ALREADY_EXISTS]
    (call,) = calls
    stored = store.get_gateway_authorization(call["authorization_id"])
    assert stored is not None and not stored.settled
    assert stored.fastpath_envelope == same_id_envelope
    assert stored.credit_reservation_id == _scope_row(database, key.hash, ENCLAVE_KEY)["reservation_id"]
    # Not accepted: the stored row answers as a replay, and this attempt's
    # hold goes back.
    assert data["idempotent_replay"] is True
    assert [path for path, _sent in door.seen] == ["/v1/authorize", "/v1/refund"]
    assert door.seen[1][1]["Envelope"] == ADMIT["Envelope"]


@SESSIONS
def test_our_own_row_settled_before_the_read_answers_as_a_replay(
    seeded: Any, monkeypatch: pytest.MonkeyPatch, multiplexed: bool,
) -> None:
    """Pins `not settled` in the own-id check: our own row, settled before
    the second run's AlreadyExists is read, is answered as before (replay
    and release). Go answers this row Unknown (hold kept); the release here
    moves no money, since the lease's owner answers a request's later
    terminal with its first (docs/design/fast-admission-e2-decide.md 8.4)."""
    store, database, key = seeded
    sdk_db = _attach_sdk_runner(store, database, monkeypatch, multiplexed=multiplexed)
    door = _install_door(monkeypatch)
    calls = _record_authorize_calls(monkeypatch)

    def commit_settle_then_lose_the_answer(staged: _FakeTransaction | None) -> None:
        assert staged is not None and database._try_commit(staged)
        (call,) = calls
        database.gateway_authorizations[call["authorization_id"]]["settled"] = True
        raise Aborted("lost commit answer")

    sdk_db.commit_actions.append(commit_settle_then_lose_the_answer)
    data = gateway._authorize_gateway_sync(
        _request(), _body(key.hash, idempotency_key=ENCLAVE_KEY), _pilot(),
    )["data"]

    assert sdk_db.calls == ["batch_dml", "commit", "batch_dml"]
    assert sdk_db.batch_codes == [code_pb2.OK, code_pb2.ALREADY_EXISTS]
    (call,) = calls
    stored = store.get_gateway_authorization(call["authorization_id"])
    assert stored is not None and stored.settled
    assert stored.fastpath_envelope == ADMIT["Envelope"]
    assert data["authorization_id"] == call["authorization_id"]
    assert data["idempotent_replay"] is True
    assert [path for path, _sent in door.seen] == ["/v1/authorize", "/v1/refund"]


def test_a_row_under_our_id_in_another_scope_leaves_already_exists_and_rolls_back(
    seeded: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A conflict on the second statement: our reservation insert is staged
    and the authorization insert meets a row under our id that names another
    reservation in another scope. The client rolls back (a Rollback RPC: the
    inline begin had returned a transaction), and no run finished its
    statements, so no commit was sent and the row is not ours: the own-row
    check does not read, the scope holds nothing to replay, and the
    AlreadyExists stands, as before."""
    store, database, key = seeded
    fake_run = database.run_in_transaction
    sdk_db = _attach_sdk_runner(store, database, monkeypatch)
    shared_id = "auth-shared-id"
    common: dict[str, Any] = {
        "workspace_id": WORKSPACE,
        "key_hash": key.hash,
        "authorization_id": shared_id,
        "estimate": 1_000,
        "has_credit_candidate": True,
        "reservation_usage_type": "Credits",
        "model_id": MODEL,
        "provider": "anthropic",
        "requested_model_id": None,
        "candidate_model_ids": [MODEL],
        "region": "us-central1",
        "endpoint_id": "ep-1",
        "candidate_endpoint_ids": ["ep-1"],
        "skip_key_limit": True,
        "created_at": COMMIT_TIMESTAMP,
        "fastpath_end_of_life": "2026-12-14T20:00:00Z",
    }
    _land_with_the_fake_runner(
        store, database, sdk_db, fake_run,
        **common, idempotency_key="key-other", idempotency_fingerprint="fp-other",
        fastpath_envelope="sealed-other-scope",
    )
    (other_reservation,) = database.reservations
    typed_reads = _record_typed_reads(monkeypatch)

    with pytest.raises(AlreadyExists):
        store.authorize_gateway_typed(
            **common, idempotency_key="key-ours", idempotency_fingerprint="fp-ours",
            fastpath_envelope="sealed-ours",
        )

    assert sdk_db.calls == ["batch_dml", "rollback"]
    assert sdk_db.batch_codes == [code_pb2.ALREADY_EXISTS]
    assert typed_reads == []
    assert list(database.reservations) == [other_reservation]
    ours = _gateway_authorization_idempotency_index_id(WORKSPACE, key.hash, "key-ours")
    assert ours not in database.reservation_idemp
    stored = store.get_gateway_authorization(shared_id)
    assert stored is not None and stored.fastpath_envelope == "sealed-other-scope"


@SESSIONS
@pytest.mark.parametrize(
    "read_failure",
    [ServiceUnavailable, RuntimeError],
    ids=["unavailable", "not_a_google_error"],
)
def test_an_own_row_check_that_cannot_read_keeps_the_hold_and_answers_503(
    seeded: Any, monkeypatch: pytest.MonkeyPatch, read_failure: type[Exception], multiplexed: bool,
) -> None:
    """After AlreadyExists, the typed row under our id cannot be read: it may
    be our own, so the hold is kept (503, Retry-After), never refunded,
    whatever the read raised."""
    store, database, key = seeded
    sdk_db = _attach_sdk_runner(store, database, monkeypatch, multiplexed=multiplexed)
    door = _install_door(monkeypatch)
    calls = _record_authorize_calls(monkeypatch)
    lost = _commit_then_lose_the_answer(database)
    answer_lost: list[bool] = []

    def commit_then_lose_the_answer(staged: _FakeTransaction | None) -> None:
        answer_lost.append(True)
        lost(staged)

    original_read = storage_gcp.read_gateway_authorization
    read_failed: list[Exception] = []
    strict_reads: list[bool] = []

    def read_after_the_lost_answer(
        snapshot: Any,
        param_types: Any,
        authorization_id: str,
        *,
        require_reservation_match: bool = False,
    ) -> Any:
        if answer_lost:
            strict_reads.append(require_reservation_match)
            read_failed.append(read_failure("read failed"))
            raise read_failed[-1]
        return original_read(
            snapshot,
            param_types,
            authorization_id,
            require_reservation_match=require_reservation_match,
        )

    monkeypatch.setattr(storage_gcp, "read_gateway_authorization", read_after_the_lost_answer)
    sdk_db.commit_actions.append(commit_then_lose_the_answer)

    with pytest.raises(HTTPException) as caught:
        gateway._authorize_gateway_sync(_request(), _body(key.hash, idempotency_key=ENCLAVE_KEY), _pilot())

    assert caught.value.status_code == 503
    assert (caught.value.headers or {}).get("Retry-After") == "1"
    assert sdk_db.calls == ["batch_dml", "commit", "batch_dml"]
    # The second run met our own rows: the AlreadyExists the check answers.
    assert sdk_db.batch_codes == [code_pb2.OK, code_pb2.ALREADY_EXISTS]
    (call,) = calls
    # The 503 is the failed read's: LeasedOutcomeUnknown raised from it.
    unknown = caught.value.__cause__
    assert isinstance(unknown, LeasedOutcomeUnknown)
    assert unknown.authorization_id == call["authorization_id"]
    (failure,) = read_failed
    assert strict_reads == [True]
    assert unknown.__cause__ is failure
    assert list(database.gateway_authorizations) == [call["authorization_id"]]
    assert [path for path, _sent in door.seen] == ["/v1/authorize"]


@SESSIONS
@pytest.mark.parametrize("applied", [True, False], ids=["applied", "not_applied"])
@pytest.mark.parametrize(
    "answer",
    [
        Unknown("commit outcome unknown"),
        DataLoss("commit data loss"),
        Cancelled("commit cancelled"),
        RuntimeError("client library failure after the commit"),
    ],
    ids=["unknown", "data_loss", "cancelled", "not_a_google_error"],
)
def test_a_commit_answered_with_an_open_outcome_reads_back_and_never_refunds(
    seeded: Any, monkeypatch: pytest.MonkeyPatch, answer: Exception, applied: bool, multiplexed: bool,
) -> None:
    """Commit answers a code that leaves its outcome open and that the store
    does not count transient (Spanner answers UNKNOWN when it has lost track
    of a commit's outcome). The client does not run the callback again for
    these. Before, the store raised them and the route's catch-all gave the
    hold back, even when the row had landed. Now they read back as a
    deadline does: our row is this authorization, admitted; no row of ours
    is an outcome not known (503, the hold kept)."""
    store, database, key = seeded
    sdk_db = _attach_sdk_runner(store, database, monkeypatch, multiplexed=multiplexed)
    door = _install_door(monkeypatch)
    calls = _record_authorize_calls(monkeypatch)

    def commit_answered(staged: _FakeTransaction | None) -> None:
        if applied:
            assert staged is not None and database._try_commit(staged)
        raise answer

    sdk_db.commit_actions.append(commit_answered)
    body = _body(key.hash, idempotency_key=ENCLAVE_KEY)
    if applied:
        data = gateway._authorize_gateway_sync(_request(), body, _pilot())["data"]
        (call,) = calls
        assert data["authorization_id"] == call["authorization_id"]
        assert data["idempotent_replay"] is False
        assert list(database.gateway_authorizations) == [call["authorization_id"]]
    else:
        with pytest.raises(HTTPException) as caught:
            gateway._authorize_gateway_sync(_request(), body, _pilot())
        assert caught.value.status_code == 503
        assert (caught.value.headers or {}).get("Retry-After") == "1"
        assert database.gateway_authorizations == {} and database.reservations == {}
    assert sdk_db.calls == ["batch_dml", "commit"]
    assert [path for path, _sent in door.seen] == ["/v1/authorize"]


@SESSIONS
def test_a_deadline_after_our_row_was_settled_keeps_the_hold(
    seeded: Any, monkeypatch: pytest.MonkeyPatch, multiplexed: bool,
) -> None:
    """The read-back after a deadline uses the same own-id check: our row,
    applied and then settled before the read, is not answered ACCEPTED (it
    was before); the outcome stays unknown and the hold is kept, as Go
    answers such a row."""
    store, database, key = seeded
    sdk_db = _attach_sdk_runner(store, database, monkeypatch, multiplexed=multiplexed)
    door = _install_door(monkeypatch)
    calls = _record_authorize_calls(monkeypatch)

    def commit_settle_then_deadline(staged: _FakeTransaction | None) -> None:
        assert staged is not None and database._try_commit(staged)
        (call,) = calls
        database.gateway_authorizations[call["authorization_id"]]["settled"] = True
        raise DeadlineExceeded("commit deadline")

    sdk_db.commit_actions.append(commit_settle_then_deadline)
    with pytest.raises(HTTPException) as caught:
        gateway._authorize_gateway_sync(_request(), _body(key.hash, idempotency_key=ENCLAVE_KEY), _pilot())

    assert caught.value.status_code == 503
    assert sdk_db.calls == ["batch_dml", "commit"]
    assert [path for path, _sent in door.seen] == ["/v1/authorize"]


@SESSIONS
@pytest.mark.parametrize("applied", [True, False], ids=["applied", "not_applied"])
@pytest.mark.parametrize(
    "refusal",
    [PermissionDenied, Unauthenticated, NotFound, FailedPrecondition],
    ids=["permission_denied", "unauthenticated", "not_found", "failed_precondition"],
)
def test_a_resent_commit_refused_after_a_broken_stream_reads_back_and_never_refunds(
    seeded: Any, monkeypatch: pytest.MonkeyPatch, refusal: type[Exception], applied: bool, multiplexed: bool,
) -> None:
    """The first commit's stream breaks (Internal, RST_STREAM) and the client
    resends the same transaction's commit by itself; the resend is refused
    (a transaction Spanner no longer remembers, or credentials). The first
    commit may have applied, so the refusal proves nothing: our row read
    back is this authorization, admitted; none is an outcome not known (503,
    the hold kept). Before, the refusal reached the route's catch-all, which
    gave the hold back even when the row had landed."""
    store, database, key = seeded
    sdk_db = _attach_sdk_runner(store, database, monkeypatch, multiplexed=multiplexed)
    door = _install_door(monkeypatch)
    calls = _record_authorize_calls(monkeypatch)

    def stream_broken(staged: _FakeTransaction | None) -> None:
        if applied:
            assert staged is not None and database._try_commit(staged)
        raise InternalServerError("Received RST_STREAM with error code 2")

    refused: list[Exception] = []

    def resend_refused(_staged: _FakeTransaction | None) -> None:
        refused.append(refusal("resent commit refused"))
        raise refused[-1]

    sdk_db.commit_actions.extend([stream_broken, resend_refused])
    body = _body(key.hash, idempotency_key=ENCLAVE_KEY)
    if applied:
        data = gateway._authorize_gateway_sync(_request(), body, _pilot())["data"]
        (call,) = calls
        assert data["authorization_id"] == call["authorization_id"]
        assert data["idempotent_replay"] is False
        assert list(database.gateway_authorizations) == [call["authorization_id"]]
    else:
        with pytest.raises(HTTPException) as caught:
            gateway._authorize_gateway_sync(_request(), body, _pilot())
        assert caught.value.status_code == 503
        assert (caught.value.headers or {}).get("Retry-After") == "1"
        assert database.gateway_authorizations == {} and database.reservations == {}
        # The 503 is the refusal's: LeasedOutcomeUnknown raised from it.
        unknown = caught.value.__cause__
        assert isinstance(unknown, LeasedOutcomeUnknown)
        assert unknown.__cause__ is refused[0]
    # The client resent the same transaction's commit by itself, and the
    # resend was refused.
    assert sdk_db.calls == ["batch_dml", "commit", "commit"]
    first_tx, resent_tx = sdk_db.commit_tx_ids
    assert first_tx == resent_tx
    assert len(refused) == 1 and isinstance(refused[0], refusal)
    assert [path for path, _sent in door.seen] == ["/v1/authorize"]


@SESSIONS
@pytest.mark.parametrize(
    "failure",
    [Unknown, DataLoss, Cancelled, DeadlineExceeded, ServiceUnavailable, PermissionDenied, RuntimeError],
    ids=[
        "unknown", "data_loss", "cancelled", "deadline_exceeded", "unavailable", "permission_denied",
        "not_a_google_error",
    ],
)
def test_a_failure_before_any_commit_could_be_sent_gives_the_hold_back(
    seeded: Any, monkeypatch: pytest.MonkeyPatch, failure: type[Exception], multiplexed: bool,
) -> None:
    """The first batch DML fails, so the callback never returned and the
    client sent no commit: nothing of ours can have applied, whatever the
    code. The store raises the failure without reading back, and the route
    gives the hold back rather than keep it until the lease's owner releases
    it after its end of life and grace."""
    store, database, key = seeded
    sdk_db = _attach_sdk_runner(store, database, monkeypatch, multiplexed=multiplexed)
    door = _install_door(monkeypatch)
    calls = _record_authorize_calls(monkeypatch)
    typed_reads = _record_typed_reads(monkeypatch)

    def statements_fail() -> None:
        raise failure("batch DML failed")

    sdk_db.batch_hooks.append(statements_fail)
    with pytest.raises(failure):
        gateway._authorize_gateway_sync(_request(), _body(key.hash, idempotency_key=ENCLAVE_KEY), _pilot())

    assert sdk_db.calls == ["batch_dml"]
    (call,) = calls
    assert all(auth_id != call["authorization_id"] for auth_id, _strict in typed_reads)
    assert database.gateway_authorizations == {} and database.reservations == {}
    assert [path for path, _sent in door.seen] == ["/v1/authorize", "/v1/refund"]
    assert door.seen[1][1]["Envelope"] == ADMIT["Envelope"]


@SESSIONS
def test_after_an_open_commit_outcome_a_row_under_our_id_naming_another_reservation_keeps_the_hold(
    seeded: Any, monkeypatch: pytest.MonkeyPatch, multiplexed: bool,
) -> None:
    """Pins both own-row guards on the read-back after an open outcome: the
    commit is answered with a deadline (not applied), and a row under our
    id, with its own reservation, landed meanwhile. It is not ours, so the
    outcome stays unknown (503, the hold kept), as Go answers anything but
    our row; and the read is the typed one, never the legacy store's."""
    store, database, key = seeded
    fake_run = database.run_in_transaction
    sdk_db = _attach_sdk_runner(store, database, monkeypatch, multiplexed=multiplexed)
    door = _install_door(monkeypatch)
    calls = _record_authorize_calls(monkeypatch)
    same_id_envelope = "sealed-same-id"
    legacy_reads: list[str] = []
    other_landed: list[bool] = []
    store_getter = storage_gcp.SpannerStore.get_gateway_authorization

    def recorded_getter(self: Any, authorization_id: str) -> Any:
        if other_landed:
            legacy_reads.append(authorization_id)
        return store_getter(self, authorization_id)

    monkeypatch.setattr(storage_gcp.SpannerStore, "get_gateway_authorization", recorded_getter)

    def same_id_lands_then_deadline(_staged: _FakeTransaction | None) -> None:
        (call,) = calls
        _land_with_the_fake_runner(
            store, database, sdk_db, fake_run, **{**call, "fastpath_envelope": same_id_envelope},
        )
        other_landed.append(True)
        raise DeadlineExceeded("commit deadline")

    sdk_db.commit_actions.append(same_id_lands_then_deadline)
    with pytest.raises(HTTPException) as caught:
        gateway._authorize_gateway_sync(_request(), _body(key.hash, idempotency_key=ENCLAVE_KEY), _pilot())

    assert caught.value.status_code == 503
    assert (caught.value.headers or {}).get("Retry-After") == "1"
    assert sdk_db.calls == ["batch_dml", "commit"]
    (call,) = calls
    assert legacy_reads == []
    stored = store.get_gateway_authorization(call["authorization_id"])
    assert stored is not None and not stored.settled
    assert stored.fastpath_envelope == same_id_envelope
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
