"""Lease id persistence and tr_lease admission guards on Python's leased
admission path (SpannerStore._authorize_gateway_leased, tag
tr_authorize_leased; docs/design/fast-admission-terminals.md section 4.1),
and rejection of a lease id without an envelope in authorize_gateway_typed.
"""

from __future__ import annotations

import base64
import dataclasses
import datetime as dt
import json
import time
from collections.abc import Callable, Iterator
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException, Request
from google.api_core.datetime_helpers import DatetimeWithNanoseconds
from google.api_core.exceptions import (
    Aborted,
    DeadlineExceeded,
    NotFound,
    PermissionDenied,
    ServiceUnavailable,
    Unknown,
)
from google.cloud.spanner_v1 import _helpers as sdk_helpers
from google.cloud.spanner_v1 import param_types as spanner_param_types
from google.cloud.spanner_v1.session import Session
from google.cloud.spanner_v1.types import (
    CommitResponse,
    ExecuteBatchDmlResponse,
    PartialResultSet,
    ResultSet,
    ResultSetStats,
    Transaction,
)
from google.protobuf.struct_pb2 import NULL_VALUE
from google.rpc import code_pb2
from google.rpc.status_pb2 import Status

from tests.fakes.spanner import _FakeTransaction, make_fake_store
from tests.test_fastpath_frontdoor import _Door, _transport
from tests.video_vehicles import archived_video_routes  # noqa: F401 - fixture
from trusted_router import storage_gcp, storage_gcp_request_records
from trusted_router import storage_gcp_io as gcp_io
from trusted_router.config import Settings
from trusted_router.routes.internal import gateway
from trusted_router.schemas import GatewayAuthorizeRequest
from trusted_router.services import fastpath_frontdoor as fd
from trusted_router.storage import _STORE_PROXY, configure_store
from trusted_router.storage_errors import LeasedOutcomeUnknown
from trusted_router.storage_gcp_authorize import AuthorizeOutcome, authorize_atomic
from trusted_router.storage_gcp_counters import CREDIT_BALANCE_TABLE
from trusted_router.storage_gcp_keys import (
    SpannerApiKeys,
    _gateway_authorization_idempotency_index_id,
)
from trusted_router.storage_gcp_request_records import (
    _INSERT_GATEWAY_AUTHORIZATION_SQL,
    _INSERT_GATEWAY_AUTHORIZATION_WITH_LEASE_SQL,
    _SELECT_LEASE_ADMIT_GUARD_SQL,
    AuthorizationDataError,
    _timestamp_ns,
    read_gateway_authorization,
)
from trusted_router.storage_models import CreditAccount, GatewayAuthorization, Workspace
from trusted_router.types import UsageType

WORKSPACE = "ws-lease-id"
MODEL = "anthropic/claude-haiku-4.5"
LEASE_ID = "AbCdEfGhIjKlMnOpQrSt0_"
FIXED_NOW = dt.datetime(2026, 10, 19, 2, 0, 0, 123456, tzinfo=dt.UTC)
EXPIRES_AT = FIXED_NOW + dt.timedelta(hours=2)
ADMIT_WITH_LEASE = {
    "Status": "admitted",
    "Envelope": "sealed-lease-test",
    "EndOfLife": "2026-10-19T04:00:00Z",
    "Lease": LEASE_ID,
}
ADMIT_WITHOUT_LEASE = {
    "Status": "admitted",
    "Envelope": "sealed-lease-test",
    "EndOfLife": "2026-10-19T04:00:00Z",
}


def _pilot(**overrides: Any) -> Settings:
    options: dict[str, Any] = {
        "environment": "test",
        "service_surface": "internal",
        "fastpath_pilot_enabled": True,
        "fastpath_pilot_workspaces": WORKSPACE,
        "settle_outbox_enabled": True,
    }
    options.update(overrides)
    return Settings(**options)


@pytest.fixture
def seeded() -> Any:
    prev = _STORE_PROXY.target
    store, database = make_fake_store(
        request_record_write_mode="typed",
        operational_analytics_outbox_enabled=True,
        generation_records_enabled=True,
        analytics_outbox_enabled=True,
    )
    workspace = Workspace(id=WORKSPACE, name="LeaseId", owner_user_id="user-lease")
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
        workspace_id=workspace.id, name="lease-key", creator_user_id=workspace.owner_user_id,
    )
    configure_store(store)
    try:
        yield store, database, key
    finally:
        if prev is not None:
            configure_store(prev)


def _seed_lease(
    database: Any,
    *,
    workspace_id: str = WORKSPACE,
    lease_id: str = LEASE_ID,
    retire_at: dt.datetime | None = None,
    admit_floor: dt.datetime | None = None,
) -> None:
    database.fastpath_leases[lease_id] = {
        "workspace_id": workspace_id,
        "state": "closed" if retire_at is not None else "open",
        "retire_at": retire_at,
        "admit_floor": admit_floor,
    }


def _request() -> Request:
    return Request({
        "type": "http",
        "method": "POST",
        "path": "/",
        "headers": [(b"x-tr-boot-auth", b"kid=boot-lease,sig=x")],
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


def _install_door(monkeypatch: pytest.MonkeyPatch, admit_answer: dict[str, Any]) -> tuple[_Door, fd.FrontDoorClient]:
    monkeypatch.setattr(gateway, "verify_boot_auth", lambda **_kwargs: True)
    door = _Door({
        "/v1/authorize": dict(admit_answer),
        "/v1/refund": {"Status": "won", "Kind": "refund", "Charge": 0},
    })
    client = fd.FrontDoorClient(
        lambda _budget: ("10.0.0.1:8080",),
        timeout_seconds=60.0,  # a guard against a hang alone
        clock=lambda: 0.0,
        transport=_transport({"10.0.0.1:8080": door}),
    )
    monkeypatch.setattr(gateway, "_fastpath_client", client)
    return door, client


def _freeze_gateway_clock(monkeypatch: pytest.MonkeyPatch, instant: dt.datetime) -> None:
    class _FrozenDT(dt.datetime):
        @classmethod
        def now(cls, tz: dt.tzinfo | None = None) -> dt.datetime:
            return instant if tz is not None else instant.replace(tzinfo=None)

    fake_dt = type("dt_mod", (), {
        "datetime": _FrozenDT,
        "timedelta": dt.timedelta,
        "UTC": dt.UTC,
        "timezone": dt.timezone,
    })
    monkeypatch.setattr(gateway, "dt", fake_dt)


def _record_tx_trace(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    trace: list[tuple[Any, ...]] = []
    orig_sql = _FakeTransaction.execute_sql
    orig_batch = _FakeTransaction.batch_update
    orig_upd = _FakeTransaction.execute_update

    def rec_sql(self: Any, sql: str, *args: Any, **kwargs: Any) -> Any:
        trace.append(("execute_sql", self, sql, tuple(sorted((kwargs.get("params") or {}).keys()))))
        return orig_sql(self, sql, *args, **kwargs)

    def rec_batch(self: Any, statements: Any, *args: Any, **kwargs: Any) -> Any:
        shape = tuple((sql, tuple(sorted(params.keys()))) for sql, params, _types in statements)
        trace.append(("batch_update", self, shape))
        return orig_batch(self, statements, *args, **kwargs)

    def rec_upd(self: Any, sql: str, *args: Any, **kwargs: Any) -> Any:
        trace.append(("execute_update", self, sql, tuple(sorted((kwargs.get("params") or {}).keys()))))
        return orig_upd(self, sql, *args, **kwargs)

    monkeypatch.setattr(_FakeTransaction, "execute_sql", rec_sql)
    monkeypatch.setattr(_FakeTransaction, "batch_update", rec_batch)
    monkeypatch.setattr(_FakeTransaction, "execute_update", rec_upd)
    return trace


def _build_auth(workspace_id: str, key_hash: str) -> Any:
    def build(authorization_id: str, reservation_id: str) -> GatewayAuthorization:
        return GatewayAuthorization(
            id=authorization_id,
            workspace_id=workspace_id,
            key_hash=key_hash,
            model_id=MODEL,
            provider="anthropic",
            usage_type=UsageType.CREDITS,
            estimated_microdollars=1_000,
            credit_reservation_id=reservation_id,
        )

    return build


# --- Path 1: leased insert (tr_authorize_leased) and gateway route ---


def test_leased_insert_writes_lease_id_and_checks_floor_equal(
    seeded: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, database, key = seeded
    _seed_lease(database, admit_floor=None)
    _freeze_gateway_clock(monkeypatch, FIXED_NOW)
    door, client = _install_door(monkeypatch, ADMIT_WITH_LEASE)

    data = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    auth_id = data["authorization_id"]
    auth_row = database.gateway_authorizations[auth_id]
    assert auth_row["lease_id"] == LEASE_ID
    res_id = auth_row["reservation_id"]
    assert res_id in database.reservations
    assert database.reservations[res_id]["authorization_id"] == auth_id
    assert json.loads(auth_row["payload"])["credit_reservation_id"] == res_id
    assert data["credit_reservation_id"] == res_id
    assert [path for path, _ in door.seen] == ["/v1/authorize"]
    assert client.malformed_lease_ids == 0

    # admit_floor equal to created_at admits and writes lease_id.
    _seed_lease(database, admit_floor=FIXED_NOW)
    data_eq = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    auth_row_eq = database.gateway_authorizations[data_eq["authorization_id"]]
    assert auth_row_eq["lease_id"] == LEASE_ID
    res_id_eq = auth_row_eq["reservation_id"]
    assert res_id_eq in database.reservations
    assert database.reservations[res_id_eq]["authorization_id"] == data_eq["authorization_id"]
    assert json.loads(auth_row_eq["payload"])["credit_reservation_id"] == res_id_eq
    assert data_eq["credit_reservation_id"] == res_id_eq
    assert [path for path, _ in door.seen] == ["/v1/authorize", "/v1/authorize"]


@pytest.mark.parametrize(
    ("case", "retire_at", "admit_floor", "seed_row", "want_outcome"),
    [
        ("missing", None, None, False, AuthorizeOutcome.LEASE_MISSING),
        ("retired", FIXED_NOW - dt.timedelta(seconds=10), None, True, AuthorizeOutcome.LEASE_RETIRED),
        ("floor_after", None, FIXED_NOW + dt.timedelta(microseconds=1), True, AuthorizeOutcome.LEASE_ADMIT_FLOOR),
    ],
)
def test_leased_insert_refuses_refunds_hold_and_answers_503(
    seeded: Any,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    retire_at: dt.datetime | None,
    admit_floor: dt.datetime | None,
    seed_row: bool,
    want_outcome: str,
) -> None:
    store, database, key = seeded
    if seed_row:
        _seed_lease(database, retire_at=retire_at, admit_floor=admit_floor)
    _freeze_gateway_clock(monkeypatch, FIXED_NOW)
    door, _client = _install_door(monkeypatch, ADMIT_WITH_LEASE)

    # Direct store call returns the specific refusal outcome and writes nothing.
    outcome, auth = store.authorize_gateway_typed(
        workspace_id=WORKSPACE,
        key_hash=key.hash,
        authorization_id=f"auth-direct-{case}",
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
        created_at=FIXED_NOW,
        fastpath_envelope="sealed-lease-test",
        fastpath_end_of_life="2026-10-19T04:00:00Z",
        fastpath_lease_id=LEASE_ID,
    )
    assert outcome == want_outcome and auth is None
    assert database.gateway_authorizations == {}
    assert database.reservations == {}

    # Through the route: hold is given back via /v1/refund and 503 Retry-After: 1
    # is returned, matching today's failed leased insert.
    with pytest.raises(HTTPException) as caught:
        gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())
    assert caught.value.status_code == 503
    assert (caught.value.headers or {}).get("Retry-After") == "1"
    assert database.gateway_authorizations == {}
    assert database.reservations == {}
    assert [path for path, _ in door.seen] == ["/v1/authorize", "/v1/refund"]
    refund_sent = door.seen[1][1]
    assert refund_sent["Envelope"] == "sealed-lease-test"
    assert base64.b64decode(json.loads(base64.b64decode(refund_sent["Money"]))["boot"]) == b"boot-lease"


def test_leased_insert_without_lease_id_writes_null_and_exact_todays_sql_trace(
    seeded: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _store, database, key = seeded
    _freeze_gateway_clock(monkeypatch, FIXED_NOW)
    _install_door(monkeypatch, ADMIT_WITHOUT_LEASE)
    trace = _record_tx_trace(monkeypatch)

    data = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    auth_id = data["authorization_id"]
    row = database.gateway_authorizations[auth_id]
    assert row.get("lease_id") is None
    # No tr_lease read and exact 25-column insert SQL in the 2-statement batch.
    assert not any("tr_lease" in str(entry) for entry in trace)
    batches = [entry[2] for entry in trace if entry[0] == "batch_update"]
    assert len(batches) == 1
    assert len(batches[0]) == 2
    auth_sql, auth_param_keys = batches[0][1]
    assert auth_sql == _INSERT_GATEWAY_AUTHORIZATION_SQL
    assert "lease_id" not in auth_param_keys


def test_leased_insert_with_lease_id_reads_tr_lease_and_names_the_mark(
    seeded: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _store, database, key = seeded
    _seed_lease(database)
    _freeze_gateway_clock(monkeypatch, FIXED_NOW)
    _install_door(monkeypatch, ADMIT_WITH_LEASE)
    trace = _record_tx_trace(monkeypatch)

    data = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    auth_row = database.gateway_authorizations[data["authorization_id"]]
    assert auth_row["lease_id"] == LEASE_ID
    res_id = auth_row["reservation_id"]
    assert res_id in database.reservations
    assert database.reservations[res_id]["authorization_id"] == data["authorization_id"]
    assert json.loads(auth_row["payload"])["credit_reservation_id"] == res_id
    assert data["credit_reservation_id"] == res_id
    lease_reads = [
        (idx, entry)
        for idx, entry in enumerate(trace)
        if entry[0] == "execute_sql" and entry[2] == _SELECT_LEASE_ADMIT_GUARD_SQL
    ]
    assert len(lease_reads) == 1
    read_idx, read_entry = lease_reads[0]
    assert read_entry[3] == ("lease_id", "workspace_id")
    batches = [(idx, entry) for idx, entry in enumerate(trace) if entry[0] == "batch_update"]
    assert len(batches) == 1
    batch_idx, batch_entry = batches[0]
    # The tr_lease read and the batch DML must use the identical transaction
    # object, with the read executed before the DML.
    assert read_entry[1] is batch_entry[1]
    assert read_idx < batch_idx
    auth_sql, auth_param_keys = batch_entry[2][1]
    assert auth_sql == _INSERT_GATEWAY_AUTHORIZATION_WITH_LEASE_SQL
    columns = [each.strip() for each in auth_sql.partition("(")[2].partition(")")[0].split(",")]
    assert (len(columns), columns[-2:]) == (27, ["lease_id", "lease_mark"])
    assert {"lease_id", "lease_mark"} <= set(auth_param_keys)
    assert "lease_mark" in auth_row and auth_row["lease_mark"] is None


def test_leased_insert_nanosecond_admit_floor_refuses_and_equal_admits(
    seeded: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, database, key = seeded
    _freeze_gateway_clock(monkeypatch, FIXED_NOW)
    door, _client = _install_door(monkeypatch, ADMIT_WITH_LEASE)

    # A floor 1 nanosecond after created_at refuses on both direct and route
    # paths (catching any microsecond truncation).
    floor_plus_1ns = DatetimeWithNanoseconds(2026, 10, 19, 2, 0, 0, nanosecond=123456001, tzinfo=dt.UTC)
    _seed_lease(database, admit_floor=floor_plus_1ns)
    outcome, auth = store.authorize_gateway_typed(
        workspace_id=WORKSPACE,
        key_hash=key.hash,
        authorization_id="auth-ns-refuse",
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
        idempotency_key="idem-ns-refuse",
        idempotency_fingerprint="fp-ns-refuse",
        skip_key_limit=True,
        created_at=FIXED_NOW,
        fastpath_envelope="sealed-lease-test",
        fastpath_end_of_life="2026-10-19T04:00:00Z",
        fastpath_lease_id=LEASE_ID,
    )
    assert outcome == AuthorizeOutcome.LEASE_ADMIT_FLOOR and auth is None
    assert database.gateway_authorizations == {}

    with pytest.raises(HTTPException) as caught:
        gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())
    assert caught.value.status_code == 503
    assert (caught.value.headers or {}).get("Retry-After") == "1"
    assert [path for path, _ in door.seen] == ["/v1/authorize", "/v1/refund"]
    assert database.gateway_authorizations == {}

    # Exact nanosecond equality still admits (for both whole-microsecond and
    # sub-microsecond timestamps).
    floor_eq = DatetimeWithNanoseconds(2026, 10, 19, 2, 0, 0, nanosecond=123456000, tzinfo=dt.UTC)
    _seed_lease(database, admit_floor=floor_eq)
    outcome_eq, auth_eq = store.authorize_gateway_typed(
        workspace_id=WORKSPACE,
        key_hash=key.hash,
        authorization_id="auth-ns-eq",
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
        idempotency_key="idem-ns-eq",
        idempotency_fingerprint="fp-ns-eq",
        skip_key_limit=True,
        created_at=FIXED_NOW,
        fastpath_envelope="sealed-lease-test",
        fastpath_end_of_life="2026-10-19T04:00:00Z",
        fastpath_lease_id=LEASE_ID,
    )
    assert outcome_eq == AuthorizeOutcome.ACCEPTED and auth_eq is not None
    assert database.gateway_authorizations["auth-ns-eq"]["lease_id"] == LEASE_ID
    assert _timestamp_ns(database.gateway_authorizations["auth-ns-eq"]["created_at"]) == _timestamp_ns(floor_eq)

    created_ns = DatetimeWithNanoseconds(2026, 10, 19, 2, 0, 0, nanosecond=123456789, tzinfo=dt.UTC)
    _seed_lease(
        database,
        admit_floor=DatetimeWithNanoseconds(2026, 10, 19, 2, 0, 0, nanosecond=123456790, tzinfo=dt.UTC),
    )
    outcome_sub_refuse, auth_sub_refuse = store.authorize_gateway_typed(
        workspace_id=WORKSPACE,
        key_hash=key.hash,
        authorization_id="auth-ns-sub-refuse",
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
        idempotency_key="idem-ns-sub-refuse",
        idempotency_fingerprint="fp-ns-sub-refuse",
        skip_key_limit=True,
        created_at=created_ns,
        fastpath_envelope="sealed-lease-test",
        fastpath_end_of_life="2026-10-19T04:00:00Z",
        fastpath_lease_id=LEASE_ID,
    )
    assert outcome_sub_refuse == AuthorizeOutcome.LEASE_ADMIT_FLOOR and auth_sub_refuse is None

    _seed_lease(database, admit_floor=created_ns)
    outcome_sub_eq, auth_sub_eq = store.authorize_gateway_typed(
        workspace_id=WORKSPACE,
        key_hash=key.hash,
        authorization_id="auth-ns-sub-eq",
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
        idempotency_key="idem-ns-sub-eq",
        idempotency_fingerprint="fp-ns-sub-eq",
        skip_key_limit=True,
        created_at=created_ns,
        fastpath_envelope="sealed-lease-test",
        fastpath_end_of_life="2026-10-19T04:00:00Z",
        fastpath_lease_id=LEASE_ID,
    )
    assert outcome_sub_eq == AuthorizeOutcome.ACCEPTED and auth_sub_eq is not None
    assert database.gateway_authorizations["auth-ns-sub-eq"]["lease_id"] == LEASE_ID
    persisted_sub_eq = database.gateway_authorizations["auth-ns-sub-eq"]["created_at"]
    assert _timestamp_ns(persisted_sub_eq) == _timestamp_ns(created_ns)
    assert isinstance(persisted_sub_eq, DatetimeWithNanoseconds)
    assert persisted_sub_eq.rfc3339() == "2026-10-19T02:00:00.123456789Z"

    # Also verify through the real Spanner SDK parameter encoder that the
    # inserted typed created_at preserves the exact checked nanosecond floor
    # (never truncated through authorization.created_at's microsecond string).
    sdk_db = _attach_sdk_runner(store, database, monkeypatch)
    outcome_sdk_eq, auth_sdk_eq = store.authorize_gateway_typed(
        workspace_id=WORKSPACE,
        key_hash=key.hash,
        authorization_id="auth-ns-sub-eq-sdk",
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
        idempotency_key="idem-ns-sub-eq-sdk",
        idempotency_fingerprint="fp-ns-sub-eq-sdk",
        skip_key_limit=True,
        created_at=created_ns,
        fastpath_envelope="sealed-lease-test",
        fastpath_end_of_life="2026-10-19T04:00:00Z",
        fastpath_lease_id=LEASE_ID,
    )
    assert outcome_sdk_eq == AuthorizeOutcome.ACCEPTED and auth_sdk_eq is not None
    assert sdk_db.calls == ["read", "batch_dml", "commit"]
    assert database.gateway_authorizations["auth-ns-sub-eq-sdk"]["lease_id"] == LEASE_ID
    persisted_sdk_eq = database.gateway_authorizations["auth-ns-sub-eq-sdk"]["created_at"]
    assert _timestamp_ns(persisted_sdk_eq) == _timestamp_ns(created_ns)
    assert isinstance(persisted_sdk_eq, DatetimeWithNanoseconds)
    assert persisted_sdk_eq.rfc3339() == "2026-10-19T02:00:00.123456789Z"


def test_leased_route_malformed_lease_id_releases_hold_and_answers_503(
    seeded: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """A present but malformed Lease releases the hold, answers 503 with
    Retry-After 1, keeps the counter and warning, and writes nothing.

    Replaces the earlier test that allowed a malformed Lease to fall back to
    an unguarded NULL lease_id insert: malformed-id fallback must never write
    unguarded rows before the census becomes authoritative.
    """
    _store, database, key = seeded
    _freeze_gateway_clock(monkeypatch, FIXED_NOW)
    door, client = _install_door(monkeypatch, {**ADMIT_WITH_LEASE, "Lease": "too-short!"})
    trace = _record_tx_trace(monkeypatch)

    with caplog.at_level("WARNING", logger="trusted_router.fastpath"):
        with pytest.raises(HTTPException) as caught:
            gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())
    assert caught.value.status_code == 503
    assert (caught.value.headers or {}).get("Retry-After") == "1"
    assert client.malformed_lease_ids == 1
    assert "malformed lease id" in caplog.text
    assert database.gateway_authorizations == {}
    assert database.reservations == {}
    assert trace == []
    assert [path for path, _ in door.seen] == ["/v1/authorize", "/v1/refund"]
    refund_sent = door.seen[1][1]
    assert refund_sent["Envelope"] == "sealed-lease-test"
    assert base64.b64decode(json.loads(base64.b64decode(refund_sent["Money"]))["boot"]) == b"boot-lease"


def test_leased_insert_refusal_on_retry_reads_back_and_never_refunds(
    seeded: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, database, key = seeded
    _seed_lease(database)
    orig_run = database.run_in_transaction

    # Case 1: run 1 commits our row, reply is lost as Aborted, census raises
    # admit_floor before run 2 -> run 2 hits _LeaseRefused -> read-back finds
    # our open row -> ACCEPTED.
    aborted_once = [False]

    def lose_reply_then_raise_floor(callback: Any, *args: Any, **kwargs: Any) -> Any:
        def wrapped(tx: Any) -> Any:
            result = callback(tx)
            if not aborted_once[0]:
                aborted_once[0] = True
                assert database._try_commit(tx)
                database.fastpath_leases[LEASE_ID]["admit_floor"] = FIXED_NOW + dt.timedelta(seconds=1)
                raise Aborted("lost reply", errors=(object(),))
            return result

        return orig_run(wrapped, *args, **kwargs)

    monkeypatch.setattr(database, "run_in_transaction", lose_reply_then_raise_floor)
    outcome, auth = store.authorize_gateway_typed(
        workspace_id=WORKSPACE,
        key_hash=key.hash,
        authorization_id="auth-retry-landed",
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
        idempotency_key="idem-retry-landed",
        idempotency_fingerprint="fp-retry-landed",
        skip_key_limit=True,
        created_at=FIXED_NOW,
        fastpath_envelope="sealed-lease-test",
        fastpath_end_of_life="2026-10-19T04:00:00Z",
        fastpath_lease_id=LEASE_ID,
    )
    assert outcome == AuthorizeOutcome.ACCEPTED and auth is not None and auth.id == "auth-retry-landed"

    # Case 2: run 1 aborts before applying, lease retires before run 2 ->
    # run 2 hits _LeaseRefused -> read-back finds nothing -> LeasedOutcomeUnknown.
    _seed_lease(database)
    aborted_once[0] = False

    def abort_then_retire(callback: Any, *args: Any, **kwargs: Any) -> Any:
        def wrapped(tx: Any) -> Any:
            result = callback(tx)
            if not aborted_once[0]:
                aborted_once[0] = True
                tx.rollback()
                database.fastpath_leases[LEASE_ID]["retire_at"] = FIXED_NOW
                raise Aborted("conflict", errors=(object(),))
            return result

        return orig_run(wrapped, *args, **kwargs)

    monkeypatch.setattr(database, "run_in_transaction", abort_then_retire)
    with pytest.raises(LeasedOutcomeUnknown):
        store.authorize_gateway_typed(
            workspace_id=WORKSPACE,
            key_hash=key.hash,
            authorization_id="auth-retry-unknown",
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
            idempotency_key="idem-retry-unknown",
            idempotency_fingerprint="fp-retry-unknown",
            skip_key_limit=True,
            created_at=FIXED_NOW,
            fastpath_envelope="sealed-lease-test",
            fastpath_end_of_life="2026-10-19T04:00:00Z",
            fastpath_lease_id=LEASE_ID,
        )
    assert "auth-retry-unknown" not in database.gateway_authorizations


def test_leased_insert_retry_readback_already_settled_is_not_accepted(
    seeded: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, database, key = seeded
    _seed_lease(database)
    orig_run = database.run_in_transaction
    aborted_once = [False]

    # Run 1 commits our row with production idempotency scope, the row is then
    # settled and the lease retires before run 2. Run 2 hits _LeaseRefused;
    # read-back finds our row already settled and must raise LeasedOutcomeUnknown,
    # never returning ACCEPTED.
    def commit_settle_retire_and_abort(callback: Any, *args: Any, **kwargs: Any) -> Any:
        def wrapped(tx: Any) -> Any:
            result = callback(tx)
            if not aborted_once[0]:
                aborted_once[0] = True
                assert database._try_commit(tx)
                database.gateway_authorizations["auth-retry-settled"]["settled"] = True
                database.fastpath_leases[LEASE_ID]["retire_at"] = FIXED_NOW
                raise Aborted("lost reply after settle", errors=(object(),))
            return result

        return orig_run(wrapped, *args, **kwargs)

    monkeypatch.setattr(database, "run_in_transaction", commit_settle_retire_and_abort)
    with pytest.raises(LeasedOutcomeUnknown):
        store.authorize_gateway_typed(
            workspace_id=WORKSPACE,
            key_hash=key.hash,
            authorization_id="auth-retry-settled",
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
            idempotency_key="idem-retry-settled",
            idempotency_fingerprint="fp-retry-settled",
            skip_key_limit=True,
            created_at=FIXED_NOW,
            fastpath_envelope="sealed-lease-test",
            fastpath_end_of_life="2026-10-19T04:00:00Z",
            fastpath_lease_id=LEASE_ID,
        )
    assert database.gateway_authorizations["auth-retry-settled"]["settled"] is True

    # Through the route with the real SDK runner and a failing rollback:
    # answers 503 with Retry-After 1 and never refunds the hold.
    _seed_lease(database, retire_at=None, admit_floor=None)
    _freeze_gateway_clock(monkeypatch, FIXED_NOW)
    sdk_db = _attach_sdk_runner(store, database, monkeypatch)
    door, _client = _install_door(monkeypatch, ADMIT_WITH_LEASE)

    def sdk_commit_settle_retire(staged: _FakeTransaction) -> None:
        assert database._try_commit(staged)
        for aid, row in database.gateway_authorizations.items():
            if aid != "auth-retry-settled":
                row["settled"] = True
        database.fastpath_leases[LEASE_ID]["retire_at"] = FIXED_NOW
        raise Aborted("lost reply after settle")

    sdk_db.commit_actions.append(sdk_commit_settle_retire)
    sdk_db.rollback_errors.append(DeadlineExceeded("rollback deadline"))
    with pytest.raises(HTTPException) as caught:
        gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())
    assert caught.value.status_code == 503
    assert (caught.value.headers or {}).get("Retry-After") == "1"
    assert [path for path, _ in door.seen] == ["/v1/authorize"]
    route_settled_ids = set(database.gateway_authorizations) - {"auth-retry-settled"}
    assert len(route_settled_ids) == 1
    assert database.gateway_authorizations[next(iter(route_settled_ids))]["settled"] is True


def _timestamp_rfc3339(value: Any) -> str:
    rfc3339 = getattr(value, "rfc3339", None)
    if callable(rfc3339):
        return str(rfc3339())
    return value.astimezone(dt.UTC).isoformat().replace("+00:00", "Z")


class _SdkLeasedDatabase:
    """Real google-cloud-spanner Session/Transaction runner backed by FakeSpannerDatabase.

    Exercises the real Session.run_in_transaction, Transaction.execute_sql,
    Transaction.batch_update, Transaction.commit, Transaction.rollback, and
    storage_gcp_io.configure_spanner_rpc_deadlines / _rollback_on_api_error
    without network I/O or sleeping.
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

    def __init__(
        self,
        fake_db: Any,
        monkeypatch: pytest.MonkeyPatch,
        *,
        multiplexed: bool = False,
    ) -> None:
        self._fake_db = fake_db
        self._tx_seq = 0
        self._staged: dict[bytes, _FakeTransaction] = {}
        self.calls: list[str] = []
        self.batch_codes: list[int] = []
        self.read_actions: list[Any] = []
        self.rollback_errors: list[Exception] = []
        self.commit_actions: list[Any] = []
        # Assertions that failed inside a stubbed RPC (every stub is wrapped
        # by _recorded). The store reads any failure after a commit could be
        # sent as an outcome not known, so one raised there would not fail the
        # test: the autouse fixture below fails it instead.
        self.harness_errors: list[AssertionError] = []
        monkeypatch.setattr(sdk_helpers, "time", SimpleNamespace(sleep=lambda _s: None, time=time.time))
        self.spanner_api = SimpleNamespace(
            execute_streaming_sql=self._recorded(self._execute_streaming_sql),
            execute_batch_dml=self._recorded(self._execute_batch_dml),
            begin_transaction=self._recorded(self._begin_transaction),
            commit=self._recorded(self._commit),
            rollback=self._recorded(self._rollback),
        )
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

    def _recorded_stream(self, stream: Iterator[Any]) -> Iterator[Any]:
        """Wrap a streaming RPC iterator so lazy AssertionErrors are recorded."""
        try:
            yield from stream
        except AssertionError as exc:
            self.harness_errors.append(exc)
            raise

    def _new_tx_id(self) -> bytes:
        self._tx_seq += 1
        return f"sdk-tx-{self._tx_seq}".encode()

    def _decode_params(self, container: Any, param_types: Any) -> dict[str, Any]:
        out: dict[str, Any] = {}
        pb = getattr(container, "_pb", container)
        params_pb = getattr(pb, "params", None)
        if params_pb is None:
            return out
        for name, value_pb in params_pb.fields.items():
            out[name] = sdk_helpers._parse_value_pb(value_pb, param_types[name], name)
        return out

    def _begin_transaction(self, **_kwargs: Any) -> Transaction:
        self.calls.append("begin")
        tx_id = self._new_tx_id()
        self._staged[tx_id] = _FakeTransaction(self._fake_db)
        return Transaction(id=tx_id)

    def _execute_streaming_sql(self, **kwargs: Any) -> Any:
        self.calls.append("read")
        request = kwargs["request"]
        if request.transaction.id:
            tx_id = bytes(request.transaction.id)
        else:
            tx_id = self._new_tx_id()
            self._staged[tx_id] = _FakeTransaction(self._fake_db)
        if self.read_actions:
            action = self.read_actions.pop(0)
            if action is not None:
                if isinstance(action, BaseException):
                    raise action
                return self._recorded_stream(action(tx_id, request))
        params = self._decode_params(request, request.param_types)
        if request.sql == _SELECT_LEASE_ADMIT_GUARD_SQL:
            ws = params["workspace_id"]
            lid = params["lease_id"]
            row = self._fake_db.fastpath_leases.get(lid)
            response = PartialResultSet(
                metadata={
                    "transaction": {"id": tx_id},
                    "row_type": {
                        "fields": [
                            {"name": "retire_at", "type_": {"code": "TIMESTAMP"}},
                            {"name": "admit_floor", "type_": {"code": "TIMESTAMP"}},
                        ],
                    },
                },
            )
            if row is not None and row.get("workspace_id") == ws:
                for col in ("retire_at", "admit_floor"):
                    val = row.get(col)
                    if val is None:
                        response._pb.values.add(null_value=NULL_VALUE)
                    else:
                        response._pb.values.add(string_value=_timestamp_rfc3339(val))
            return iter([response])
        assert "FROM tr_reservation WHERE idempotency_scope=@scope" in request.sql, request.sql
        scope_val = params["scope"]
        res_id = self._fake_db.reservation_idemp.get(scope_val)
        res_row = self._fake_db.reservations.get(res_id) if res_id is not None else None
        response = PartialResultSet(
            metadata={
                "transaction": {"id": tx_id},
                "row_type": {
                    "fields": [
                        {"name": "reservation_id", "type_": {"code": "STRING"}},
                        {"name": "credit_reserved_micro", "type_": {"code": "INT64"}},
                        {"name": "key_reserved_micro", "type_": {"code": "INT64"}},
                        {"name": "hold_usage_type", "type_": {"code": "STRING"}},
                        {"name": "authorization_id", "type_": {"code": "STRING"}},
                        {"name": "idempotency_fingerprint", "type_": {"code": "STRING"}},
                        {"name": "settled", "type_": {"code": "BOOL"}},
                        {"name": "credit_shard", "type_": {"code": "INT64"}},
                        {"name": "ws_shard", "type_": {"code": "INT64"}},
                        {"name": "key_shard", "type_": {"code": "INT64"}},
                    ],
                },
            },
        )
        if res_row is not None:
            for col, kind in (
                ("reservation_id", "STRING"),
                ("credit_reserved_micro", "INT64"),
                ("key_reserved_micro", "INT64"),
                ("hold_usage_type", "STRING"),
                ("authorization_id", "STRING"),
                ("idempotency_fingerprint", "STRING"),
                ("settled", "BOOL"),
                ("credit_shard", "INT64"),
                ("ws_shard", "INT64"),
                ("key_shard", "INT64"),
            ):
                val = res_row.get(col)
                if val is None:
                    response._pb.values.add(null_value=NULL_VALUE)
                elif kind == "BOOL":
                    response._pb.values.add(bool_value=bool(val))
                else:
                    response._pb.values.add(string_value=str(val))
        return iter([response])

    def _execute_batch_dml(self, **kwargs: Any) -> ExecuteBatchDmlResponse:
        self.calls.append("batch_dml")
        request = kwargs["request"]
        if request.transaction.id:
            tx_id = bytes(request.transaction.id)
        else:
            tx_id = self._new_tx_id()
        staged = self._staged.setdefault(tx_id, _FakeTransaction(self._fake_db))
        stmts = [
            (stmt.sql, self._decode_params(stmt, stmt.param_types), stmt.param_types)
            for stmt in request.statements
        ]
        status, counts = staged.batch_update(stmts)
        self.batch_codes.append(status.code)
        return ExecuteBatchDmlResponse(
            status=Status(code=status.code, message=status.message),
            result_sets=[ResultSet(stats=ResultSetStats(row_count_exact=c)) for c in counts],
        )

    def _commit(self, **kwargs: Any) -> CommitResponse:
        self.calls.append("commit")
        req = kwargs.get("request")
        tx_id = bytes(req.transaction_id if req is not None else kwargs["transaction_id"])
        staged = self._staged.pop(tx_id, None)
        if self.commit_actions:
            action = self.commit_actions.pop(0)
            action(staged)
        else:
            assert staged is not None and self._fake_db._try_commit(staged)
        return CommitResponse(commit_timestamp=FIXED_NOW)

    def _rollback(self, **kwargs: Any) -> None:
        self.calls.append("rollback")
        tx_id = bytes(kwargs["transaction_id"])
        self._staged.pop(tx_id, None)
        if self.rollback_errors:
            raise self.rollback_errors.pop(0)

    def metadata_and_request_id(self, _nth_request: Any, _attempt: Any, metadata: Any, _span: Any) -> tuple[Any, None]:
        return metadata, None

    def with_error_augmentation(self, *_args: Any) -> tuple[list[Any], Any]:
        return [], nullcontext()

    def run_in_transaction(self, callback: Any, **kwargs: Any) -> Any:
        return self.session.run_in_transaction(callback, **kwargs)


_HARNESSES: list[_SdkLeasedDatabase] = []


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
    store: Any,
    database: Any,
    monkeypatch: pytest.MonkeyPatch,
    *,
    multiplexed: bool = False,
) -> _SdkLeasedDatabase:
    sdk_db = _SdkLeasedDatabase(database, monkeypatch, multiplexed=multiplexed)
    _HARNESSES.append(sdk_db)
    store._param_types = spanner_param_types
    monkeypatch.setattr(database, "run_in_transaction", sdk_db.run_in_transaction)
    return sdk_db


def _record_typed_auth_reads(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, bool]]:
    """Record (authorization_id, require_reservation_match) calls to
    read_gateway_authorization as storage_gcp invokes it."""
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


@pytest.mark.parametrize(
    "rollback_error",
    [
        DeadlineExceeded("rollback deadline"),
        PermissionDenied("rollback denied"),
        ServiceUnavailable("rollback unavailable"),
    ],
    ids=["deadline", "permission_denied", "unavailable"],
)
def test_sdk_first_run_refusal_survives_rollback_failure(
    seeded: Any, monkeypatch: pytest.MonkeyPatch, rollback_error: Exception,
) -> None:
    store, database, key = seeded
    _seed_lease(database, admit_floor=FIXED_NOW + dt.timedelta(seconds=1))
    _freeze_gateway_clock(monkeypatch, FIXED_NOW)
    sdk_db = _attach_sdk_runner(store, database, monkeypatch)
    door, _client = _install_door(monkeypatch, ADMIT_WITH_LEASE)

    # Direct store call: returns refusal outcome rather than LeasedOutcomeUnknown
    # or the rollback exception.
    sdk_db.rollback_errors.append(rollback_error)
    outcome, auth = store.authorize_gateway_typed(
        workspace_id=WORKSPACE,
        key_hash=key.hash,
        authorization_id="auth-sdk-r1-rollback-fail",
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
        idempotency_key="idem-sdk-r1-direct",
        idempotency_fingerprint="fp-sdk-r1-direct",
        skip_key_limit=True,
        created_at=FIXED_NOW,
        fastpath_envelope="sealed-lease-test",
        fastpath_end_of_life="2026-10-19T04:00:00Z",
        fastpath_lease_id=LEASE_ID,
    )
    assert outcome == AuthorizeOutcome.LEASE_ADMIT_FLOOR and auth is None
    assert sdk_db.calls == ["read", "rollback"]
    assert database.gateway_authorizations == {}
    assert database.reservations == {}

    # Through the route: hold is refunded via /v1/refund and 503 Retry-After: 1
    # is returned instead of keeping the hold under LeasedOutcomeUnknown.
    sdk_db.calls.clear()
    sdk_db.rollback_errors.append(type(rollback_error)("route rollback failure"))
    with pytest.raises(HTTPException) as caught:
        gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())
    assert caught.value.status_code == 503
    assert (caught.value.headers or {}).get("Retry-After") == "1"
    assert sdk_db.calls == ["read", "rollback"]
    assert [path for path, _ in door.seen] == ["/v1/authorize", "/v1/refund"]
    assert database.gateway_authorizations == {}
    assert database.reservations == {}


@pytest.mark.parametrize(
    "rollback_error",
    [
        PermissionDenied("rollback denied"),
        DeadlineExceeded("rollback deadline"),
    ],
    ids=["permission_denied", "deadline"],
)
def test_sdk_later_run_refusal_after_lost_commit_survives_rollback_failure_and_never_refunds(
    seeded: Any, monkeypatch: pytest.MonkeyPatch, rollback_error: Exception,
) -> None:
    store, database, key = seeded
    _seed_lease(database, admit_floor=None)
    _freeze_gateway_clock(monkeypatch, FIXED_NOW)
    sdk_db = _attach_sdk_runner(store, database, monkeypatch)
    door, _client = _install_door(monkeypatch, ADMIT_WITH_LEASE)

    # Run 1 applies the commit on the server, then loses the reply as Aborted
    # while a census raises admit_floor before run 2. Run 2 refuses and its
    # rollback fails with PermissionDenied/DeadlineExceeded: _LeaseRefused must
    # still reach read-back, return ACCEPTED, and never refund the committed hold.
    def commit_then_lose_reply(staged: _FakeTransaction) -> None:
        assert database._try_commit(staged)
        database.fastpath_leases[LEASE_ID]["admit_floor"] = FIXED_NOW + dt.timedelta(seconds=1)
        raise Aborted("lost commit answer")

    sdk_db.commit_actions.append(commit_then_lose_reply)
    sdk_db.rollback_errors.append(rollback_error)

    data = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
    auth_id = data["authorization_id"]
    assert database.gateway_authorizations[auth_id]["lease_id"] == LEASE_ID
    assert sdk_db.calls == ["read", "batch_dml", "commit", "read", "rollback"]
    assert [path for path, _ in door.seen] == ["/v1/authorize"]


def test_sdk_later_run_refusal_absent_row_survives_rollback_failure_and_never_refunds(
    seeded: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, database, key = seeded
    _seed_lease(database, admit_floor=None)
    _freeze_gateway_clock(monkeypatch, FIXED_NOW)
    sdk_db = _attach_sdk_runner(store, database, monkeypatch)
    door, _client = _install_door(monkeypatch, ADMIT_WITH_LEASE)

    # Run 1 aborts without applying; the lease retires before run 2; run 2
    # refuses and rollback raises PermissionDenied. Read-back sees no row,
    # raises LeasedOutcomeUnknown, and the route answers 503 without refunding.
    def abort_before_apply(_staged: _FakeTransaction) -> None:
        database.fastpath_leases[LEASE_ID]["retire_at"] = FIXED_NOW
        raise Aborted("conflict before commit")

    sdk_db.commit_actions.append(abort_before_apply)
    sdk_db.rollback_errors.append(PermissionDenied("rollback denied"))

    with pytest.raises(HTTPException) as caught:
        gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())
    assert caught.value.status_code == 503
    assert (caught.value.headers or {}).get("Retry-After") == "1"
    assert sdk_db.calls == ["read", "batch_dml", "commit", "read", "rollback"]
    assert [path for path, _ in door.seen] == ["/v1/authorize"]
    assert database.gateway_authorizations == {}


@pytest.mark.parametrize(
    "read_error",
    [
        PermissionDenied("lease read denied"),
        NotFound("lease table missing"),
    ],
    ids=["permission_denied", "not_found"],
)
def test_sdk_later_run_guard_read_failure_after_lost_commit_accepts_open_row_and_replays(
    seeded: Any, monkeypatch: pytest.MonkeyPatch, read_error: Exception,
) -> None:
    store, database, key = seeded
    _seed_lease(database, admit_floor=None)
    _freeze_gateway_clock(monkeypatch, FIXED_NOW)
    sdk_db = _attach_sdk_runner(store, database, monkeypatch)
    door, _client = _install_door(monkeypatch, {**ADMIT_WITH_LEASE, "Envelope": "sealed-hold-1"})
    idem_key = f"idem-sdk-read-fail-{type(read_error).__name__}"

    # Run 1 applies the commit with the production idempotency scope and loses
    # the reply as Aborted. Run 2's lease guard read fails with PermissionDenied
    # or NotFound. Read-back finds our open row, returns ACCEPTED without
    # refunding hold 1, and a replay afterwards returns that authorization while
    # refunding only the replay's fresh hold.
    def commit_then_lose_reply(staged: _FakeTransaction) -> None:
        assert database._try_commit(staged)
        raise Aborted("lost commit answer")

    sdk_db.commit_actions.append(commit_then_lose_reply)
    sdk_db.read_actions.extend([None, read_error])

    first = gateway._authorize_gateway_sync(
        _request(), _body(key.hash, idempotency_key=idem_key), _pilot(),
    )["data"]
    auth_id = first["authorization_id"]
    assert first.get("idempotent_replay") is not True
    assert database.gateway_authorizations[auth_id]["lease_id"] == LEASE_ID
    assert database.gateway_authorizations[auth_id]["settled"] is False
    assert sdk_db.calls == ["read", "batch_dml", "commit", "read"]
    assert [path for path, _ in door.seen] == ["/v1/authorize"]

    # Replay the same idempotency key: the stored authorization is returned and
    # only the replay's newly granted hold is refunded.
    door.answers["/v1/authorize"] = {**ADMIT_WITH_LEASE, "Envelope": "sealed-hold-2"}
    again = gateway._authorize_gateway_sync(
        _request(), _body(key.hash, idempotency_key=idem_key), _pilot(),
    )["data"]
    assert again["authorization_id"] == auth_id
    assert again.get("idempotent_replay") is True
    assert [path for path, _ in door.seen] == ["/v1/authorize", "/v1/authorize", "/v1/refund"]
    assert door.seen[2][1]["Envelope"] == "sealed-hold-2"
    stored = store.get_gateway_authorization(auth_id)
    assert stored is not None
    assert stored.fastpath_envelope == "sealed-hold-1"
    assert stored.idempotency_key == idem_key


def test_sdk_later_run_guard_read_deadline_after_settle_never_accepts_or_refunds(
    seeded: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, database, key = seeded
    _seed_lease(database, admit_floor=None)
    _freeze_gateway_clock(monkeypatch, FIXED_NOW)
    sdk_db = _attach_sdk_runner(store, database, monkeypatch)
    door, _client = _install_door(monkeypatch, {**ADMIT_WITH_LEASE, "Envelope": "sealed-hold-settled"})
    idem_key = "idem-sdk-read-deadline-settled"

    # Run 1 applies the commit, the committed row settles before run 2, and run
    # 1 loses the reply as Aborted. Run 2's lease guard read raises
    # DeadlineExceeded. Read-back sees the row is already settled, raises
    # LeasedOutcomeUnknown, answers 503 Retry-After: 1 without refunding hold 1,
    # and a replay afterwards returns the stored authorization while refunding
    # only the replay's fresh hold.
    def commit_settle_and_lose_reply(staged: _FakeTransaction) -> None:
        assert database._try_commit(staged)
        for row in database.gateway_authorizations.values():
            row["settled"] = True
        raise Aborted("lost commit answer after settle")

    sdk_db.commit_actions.append(commit_settle_and_lose_reply)
    sdk_db.read_actions.extend([None, DeadlineExceeded("lease read deadline")])

    with pytest.raises(HTTPException) as caught:
        gateway._authorize_gateway_sync(
            _request(), _body(key.hash, idempotency_key=idem_key), _pilot(),
        )
    assert caught.value.status_code == 503
    assert (caught.value.headers or {}).get("Retry-After") == "1"
    assert sdk_db.calls == ["read", "batch_dml", "commit", "read"]
    assert [path for path, _ in door.seen] == ["/v1/authorize"]
    assert len(database.gateway_authorizations) == 1
    committed_auth_id, committed_row = next(iter(database.gateway_authorizations.items()))
    assert committed_row["lease_id"] == LEASE_ID
    assert committed_row["settled"] is True

    # Replay of the same idempotency key stays consistent with the hold kept.
    door.answers["/v1/authorize"] = {**ADMIT_WITH_LEASE, "Envelope": "sealed-hold-replay"}
    again = gateway._authorize_gateway_sync(
        _request(), _body(key.hash, idempotency_key=idem_key), _pilot(),
    )["data"]
    assert again["authorization_id"] == committed_auth_id
    assert again.get("idempotent_replay") is True
    assert [path for path, _ in door.seen] == ["/v1/authorize", "/v1/authorize", "/v1/refund"]
    assert door.seen[2][1]["Envelope"] == "sealed-hold-replay"


def test_sdk_guard_read_failure_first_run_and_later_run_absent_behaviour(
    seeded: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """Before any run finishes its statements, any guard-read failure
    (permanent or transient DeadlineExceeded) propagates without reading back
    and the route refunds the hold. After a run finishes its statements, a
    later run's guard-read failure (even non-API mid-stream with a failing
    rollback) reads back strictly and answers 503 with Retry-After 1 while
    keeping the hold when no row landed."""
    store, database, key = seeded
    _seed_lease(database, admit_floor=None)
    _freeze_gateway_clock(monkeypatch, FIXED_NOW)
    sdk_db = _attach_sdk_runner(store, database, monkeypatch)
    door, _client = _install_door(monkeypatch, ADMIT_WITH_LEASE)
    typed_reads = _record_typed_auth_reads(monkeypatch)

    # Before any commit could be sent, permanent guard-read failures propagate
    # without reading back and the route refunds the hold.
    for first_err in (PermissionDenied("r1 denied"), NotFound("r1 missing")):
        door.seen.clear()
        sdk_db.calls.clear()
        typed_reads.clear()
        sdk_db.read_actions.append(first_err)
        with pytest.raises(type(first_err)):
            gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())
        assert sdk_db.calls == ["read"]
        assert typed_reads == []
        assert [path for path, _ in door.seen] == ["/v1/authorize", "/v1/refund"]
        assert door.seen[1][1]["Envelope"] == ADMIT_WITH_LEASE["Envelope"]
        assert database.gateway_authorizations == {}
        assert database.reservations == {}

    # Before any commit could be sent, transient DeadlineExceeded on the first
    # guard read also propagates without reading back, and the route refunds
    # the hold rather than keeping it under LeasedOutcomeUnknown.
    sdk_db.calls.clear()
    typed_reads.clear()
    sdk_db.read_actions.append(DeadlineExceeded("r1 guard deadline direct"))
    with pytest.raises(DeadlineExceeded):
        store.authorize_gateway_typed(
            workspace_id=WORKSPACE,
            key_hash=key.hash,
            authorization_id="auth-r1-guard-deadline",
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
            idempotency_key="idem-r1-guard-deadline",
            idempotency_fingerprint="fp-r1-guard-deadline",
            skip_key_limit=True,
            created_at=FIXED_NOW,
            fastpath_envelope="sealed-lease-test",
            fastpath_end_of_life="2026-10-19T04:00:00Z",
            fastpath_lease_id=LEASE_ID,
        )
    assert sdk_db.calls == ["read"]
    assert typed_reads == []
    assert database.gateway_authorizations == {}
    assert database.reservations == {}

    door.seen.clear()
    sdk_db.calls.clear()
    typed_reads.clear()
    caplog.clear()
    sdk_db.read_actions.append(DeadlineExceeded("r1 guard deadline"))
    with caplog.at_level("WARNING", logger="trusted_router.routes.internal.gateway"):
        with pytest.raises(DeadlineExceeded):
            gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())
    assert sdk_db.calls == ["read"]
    assert typed_reads == []
    assert [path for path, _ in door.seen] == ["/v1/authorize", "/v1/refund"]
    assert door.seen[1][1]["Envelope"] == ADMIT_WITH_LEASE["Envelope"]
    assert "fastpath pilot hold kept" not in caplog.text
    assert database.gateway_authorizations == {}
    assert database.reservations == {}

    # Later run after a run finished its statements, with no landed row and a
    # mid-stream non-API read error plus a failing rollback: reads back
    # strictly, keeps the hold, and answers 503 with Retry-After: 1 without
    # refunding.
    door.seen.clear()
    sdk_db.calls.clear()
    typed_reads.clear()

    def abort_before_apply(_staged: _FakeTransaction) -> None:
        raise Aborted("conflict before commit")

    def mid_stream_failure(tx_id: bytes, _request: Any) -> Any:
        first_chunk = PartialResultSet(
            metadata={
                "transaction": {"id": tx_id},
                "row_type": {
                    "fields": [
                        {"name": "retire_at", "type_": {"code": "TIMESTAMP"}},
                        {"name": "admit_floor", "type_": {"code": "TIMESTAMP"}},
                    ],
                },
            },
        )

        def chunks() -> Any:
            yield first_chunk
            raise RuntimeError("mid-stream decode failure")

        return chunks()

    sdk_db.commit_actions.append(abort_before_apply)
    sdk_db.read_actions.extend([None, mid_stream_failure])
    sdk_db.rollback_errors.append(PermissionDenied("rollback denied"))

    with pytest.raises(HTTPException) as caught:
        gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())
    assert caught.value.status_code == 503
    assert (caught.value.headers or {}).get("Retry-After") == "1"
    assert sdk_db.calls == ["read", "batch_dml", "commit", "read", "rollback"]
    assert len(typed_reads) == 1 and typed_reads[0][1] is True
    assert [path for path, _ in door.seen] == ["/v1/authorize"]
    assert database.gateway_authorizations == {}


@pytest.mark.parametrize("multiplexed", [False, True], ids=["session", "multiplexed"])
def test_sdk_aborted_first_guard_read_then_second_run_refusal_answers_refusal_and_refunds(
    seeded: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    multiplexed: bool,
) -> None:
    """When the first guard read aborts before any statement ran and the second
    finds the lease retired, no commit could have been sent: the refusal
    answers without reading back and the route refunds the hold. A second-run
    guard-read DeadlineExceeded before any statement ran also raises and
    refunds."""
    store, database, key = seeded
    _seed_lease(database, admit_floor=None)
    _freeze_gateway_clock(monkeypatch, FIXED_NOW)
    sdk_db = _attach_sdk_runner(store, database, monkeypatch, multiplexed=multiplexed)
    door, _client = _install_door(monkeypatch, ADMIT_WITH_LEASE)
    typed_reads = _record_typed_auth_reads(monkeypatch)

    def abort_guard_and_retire(_tx_id: bytes, _request: Any) -> Any:
        database.fastpath_leases[LEASE_ID]["retire_at"] = FIXED_NOW
        raise Aborted("first guard read aborted")

    # Direct store call: returns LEASE_RETIRED without calling own_row().
    sdk_db.read_actions.append(abort_guard_and_retire)
    outcome, auth = store.authorize_gateway_typed(
        workspace_id=WORKSPACE,
        key_hash=key.hash,
        authorization_id="auth-r1-guard-abort-r2-retired",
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
        idempotency_key="idem-r1-guard-abort-r2-retired",
        idempotency_fingerprint="fp-r1-guard-abort-r2-retired",
        skip_key_limit=True,
        created_at=FIXED_NOW,
        fastpath_envelope="sealed-lease-test",
        fastpath_end_of_life="2026-10-19T04:00:00Z",
        fastpath_lease_id=LEASE_ID,
    )
    assert outcome == AuthorizeOutcome.LEASE_RETIRED and auth is None
    assert sdk_db.calls == ["read", "read", "rollback"]
    assert typed_reads == []
    assert database.gateway_authorizations == {}
    assert database.reservations == {}

    # Through the route (including a failing rollback on run 2): answers 503
    # with Retry-After: 1, logs the refusal, and refunds the hold.
    _seed_lease(database, retire_at=None, admit_floor=None)
    door.seen.clear()
    sdk_db.calls.clear()
    typed_reads.clear()
    caplog.clear()
    sdk_db.read_actions.append(abort_guard_and_retire)
    sdk_db.rollback_errors.append(PermissionDenied("rollback denied"))
    with caplog.at_level("WARNING", logger="trusted_router.routes.internal.gateway"):
        with pytest.raises(HTTPException) as caught:
            gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())
    assert caught.value.status_code == 503
    assert (caught.value.headers or {}).get("Retry-After") == "1"
    assert sdk_db.calls == ["read", "read", "rollback"]
    assert typed_reads == []
    assert [path for path, _ in door.seen] == ["/v1/authorize", "/v1/refund"]
    assert door.seen[1][1]["Envelope"] == ADMIT_WITH_LEASE["Envelope"]
    assert "fastpath pilot leased insert refused reason=lease_retired" in caplog.text
    assert "fastpath pilot hold kept" not in caplog.text
    assert database.gateway_authorizations == {}
    assert database.reservations == {}

    # First guard read aborts and second guard read raises DeadlineExceeded:
    # still before any commit could be sent, so no read-back and hold refunded.
    _seed_lease(database, retire_at=None, admit_floor=None)
    door.seen.clear()
    sdk_db.calls.clear()
    typed_reads.clear()
    caplog.clear()
    sdk_db.read_actions.extend([
        Aborted("first guard read aborted"),
        DeadlineExceeded("second guard read deadline"),
    ])
    with caplog.at_level("WARNING", logger="trusted_router.routes.internal.gateway"):
        with pytest.raises(DeadlineExceeded):
            gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())
    assert sdk_db.calls == ["read", "read"]
    assert typed_reads == []
    assert [path for path, _ in door.seen] == ["/v1/authorize", "/v1/refund"]
    assert door.seen[1][1]["Envelope"] == ADMIT_WITH_LEASE["Envelope"]
    assert "fastpath pilot hold kept" not in caplog.text
    assert database.gateway_authorizations == {}
    assert database.reservations == {}


@pytest.mark.parametrize("multiplexed", [False, True], ids=["session", "multiplexed"])
@pytest.mark.parametrize(
    "outcome_kind",
    ["lost_answer_own_rows", "unknown", "permission_denied", "deadline_exceeded"],
)
def test_sdk_guarded_committed_outcomes_accept_own_row_and_keep_hold(
    seeded: Any,
    monkeypatch: pytest.MonkeyPatch,
    multiplexed: bool,
    outcome_kind: str,
) -> None:
    """With the lease guard active, all four ambiguous committed outcomes
    (lost commit answer whose retry meets its own rows, Unknown,
    PermissionDenied, DeadlineExceeded) read back our row strictly from the
    typed table only, answer ACCEPTED, and keep the hold without refunding."""
    store, database, key = seeded
    _seed_lease(database, admit_floor=None)
    _freeze_gateway_clock(monkeypatch, FIXED_NOW)
    sdk_db = _attach_sdk_runner(store, database, monkeypatch, multiplexed=multiplexed)
    door, _client = _install_door(
        monkeypatch, {**ADMIT_WITH_LEASE, "Envelope": f"sealed-guarded-{outcome_kind}"},
    )
    typed_reads = _record_typed_auth_reads(monkeypatch)
    monkeypatch.setattr(
        SpannerApiKeys,
        "get_gateway_authorization",
        lambda self, aid: (_ for _ in ()).throw(
            ServiceUnavailable(f"legacy read must not run for {aid}")
        ),
    )

    snapshots_before_read: list[int] = []
    commit_errors: dict[str, Exception] = {
        "lost_answer_own_rows": Aborted("lost commit answer"),
        "unknown": Unknown("commit outcome unknown"),
        "permission_denied": PermissionDenied("commit permission denied"),
        "deadline_exceeded": DeadlineExceeded("commit deadline"),
    }

    def commit_then_fail(staged: _FakeTransaction) -> None:
        assert database._try_commit(staged)
        snapshots_before_read.append(len(database.snapshot_calls))
        raise commit_errors[outcome_kind]

    sdk_db.commit_actions.append(commit_then_fail)
    idem_key = f"idem-guarded-{outcome_kind}-{multiplexed}"
    data = gateway._authorize_gateway_sync(
        _request(), _body(key.hash, idempotency_key=idem_key), _pilot(),
    )["data"]
    auth_id = data["authorization_id"]

    if outcome_kind == "lost_answer_own_rows":
        assert sdk_db.calls == ["read", "batch_dml", "commit", "read", "batch_dml", "rollback"]
        assert sdk_db.batch_codes == [code_pb2.OK, code_pb2.ALREADY_EXISTS]
    else:
        assert sdk_db.calls == ["read", "batch_dml", "commit"]
        assert sdk_db.batch_codes == [code_pb2.OK]

    (mark,) = snapshots_before_read
    assert database.snapshot_calls[mark] == {}
    assert typed_reads == [(auth_id, True)]
    assert data["idempotent_replay"] is False
    assert [path for path, _ in door.seen] == ["/v1/authorize"]
    auth_row = database.gateway_authorizations[auth_id]
    assert auth_row["lease_id"] == LEASE_ID
    assert auth_row["settled"] is False
    assert json.loads(auth_row["payload"])["fastpath_envelope"] == f"sealed-guarded-{outcome_kind}"


@pytest.mark.parametrize(
    "commit_error",
    [
        Unknown("unapplied commit unknown"),
        PermissionDenied("unapplied commit denied"),
        DeadlineExceeded("unapplied commit deadline"),
    ],
    ids=["unknown", "permission_denied", "deadline_exceeded"],
)
def test_sdk_guarded_unapplied_commit_errors_keep_hold_and_answer_503(
    seeded: Any,
    monkeypatch: pytest.MonkeyPatch,
    commit_error: Exception,
) -> None:
    """With the lease guard active, once a commit could be sent, an unapplied
    Unknown, PermissionDenied, or DeadlineExceeded reads back strictly, finds
    no row, keeps the hold, and answers 503 with Retry-After 1."""
    store, database, key = seeded
    _seed_lease(database, admit_floor=None)
    _freeze_gateway_clock(monkeypatch, FIXED_NOW)
    sdk_db = _attach_sdk_runner(store, database, monkeypatch)
    door, _client = _install_door(monkeypatch, ADMIT_WITH_LEASE)
    typed_reads = _record_typed_auth_reads(monkeypatch)
    legacy_calls: list[str] = []

    def fail_legacy(self: Any, aid: str) -> Any:
        legacy_calls.append(aid)
        raise ServiceUnavailable(f"legacy read must not run for {aid}")

    monkeypatch.setattr(SpannerApiKeys, "get_gateway_authorization", fail_legacy)

    def fail_without_apply(_staged: _FakeTransaction) -> None:
        raise commit_error

    sdk_db.commit_actions.append(fail_without_apply)
    with pytest.raises(HTTPException) as caught:
        gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())

    assert caught.value.status_code == 503
    assert (caught.value.headers or {}).get("Retry-After") == "1"
    assert sdk_db.calls == ["read", "batch_dml", "commit"]
    assert len(typed_reads) == 1 and typed_reads[0][1] is True
    assert legacy_calls == []
    unknown = caught.value.__cause__
    assert isinstance(unknown, LeasedOutcomeUnknown)
    assert unknown.__cause__ is commit_error
    assert [path for path, _ in door.seen] == ["/v1/authorize"]
    assert database.gateway_authorizations == {}
    assert database.reservations == {}


def test_sdk_guarded_lost_answer_own_rows_rejects_inconsistent_reservation_on_strict_readback(
    seeded: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the lease guard active, if a lost commit answer applied our rows
    and the retry hits AlreadyExists, own_row() reads strictly: a row whose
    typed reservation_id disagrees with its payload credit_reservation_id is
    refused with 503 Retry-After 1 and the hold kept, never accepted."""
    store, database, key = seeded
    _seed_lease(database, admit_floor=None)
    _freeze_gateway_clock(monkeypatch, FIXED_NOW)
    sdk_db = _attach_sdk_runner(store, database, monkeypatch)
    door, _client = _install_door(monkeypatch, ADMIT_WITH_LEASE)

    def commit_corrupt_typed_res_then_abort(staged: _FakeTransaction) -> None:
        assert database._try_commit(staged)
        for row in database.gateway_authorizations.values():
            row["reservation_id"] = "foreign-typed-res"
        raise Aborted("lost commit answer")

    sdk_db.commit_actions.append(commit_corrupt_typed_res_then_abort)
    with pytest.raises(HTTPException) as caught:
        gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())

    assert caught.value.status_code == 503
    assert (caught.value.headers or {}).get("Retry-After") == "1"
    assert sdk_db.calls == ["read", "batch_dml", "commit", "read", "batch_dml", "rollback"]
    assert sdk_db.batch_codes == [code_pb2.OK, code_pb2.ALREADY_EXISTS]
    assert [path for path, _ in door.seen] == ["/v1/authorize"]
    unknown = caught.value.__cause__
    assert isinstance(unknown, LeasedOutcomeUnknown)
    assert unknown.reason == "insert_outcome_unknown"
    assert isinstance(unknown.__cause__, AuthorizationDataError)
    assert store.leased_replay_reservation_mismatches == 0


def test_leased_retry_readback_different_reservation_stays_unknown_and_never_refunds(
    seeded: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, database, key = seeded
    _seed_lease(database, admit_floor=None)
    _freeze_gateway_clock(monkeypatch, FIXED_NOW)
    sdk_db = _attach_sdk_runner(store, database, monkeypatch)
    door, _client = _install_door(monkeypatch, ADMIT_WITH_LEASE)

    # Run 1 commits a row under our authorization_id, then we replace its
    # credit_reservation_id with a different reservation while keeping it open,
    # retire the lease, and lose run 1's reply as Aborted. Run 2 hits
    # _LeaseRefused; read-back finds an open row with a different reservation
    # under our authorization_id and must treat it as LeasedOutcomeUnknown
    # (503 Retry-After: 1, never accepted and never refunded).
    def commit_swap_reservation_and_abort(staged: _FakeTransaction) -> None:
        assert database._try_commit(staged)
        for row in database.gateway_authorizations.values():
            row["reservation_id"] = "foreign-reservation-id"
            payload = json.loads(row["payload"])
            payload["credit_reservation_id"] = "foreign-reservation-id"
            row["payload"] = json.dumps(payload)
            row["settled"] = False
        database.fastpath_leases[LEASE_ID]["retire_at"] = FIXED_NOW
        raise Aborted("lost commit answer")

    sdk_db.commit_actions.append(commit_swap_reservation_and_abort)
    with pytest.raises(HTTPException) as caught:
        gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())
    assert caught.value.status_code == 503
    assert (caught.value.headers or {}).get("Retry-After") == "1"
    assert sdk_db.calls == ["read", "batch_dml", "commit", "read", "rollback"]
    assert [path for path, _ in door.seen] == ["/v1/authorize"]
    assert len(database.gateway_authorizations) == 1
    route_auth_id = next(iter(database.gateway_authorizations))
    route_row = database.gateway_authorizations[route_auth_id]
    assert route_row["lease_id"] == LEASE_ID
    assert route_row["reservation_id"] == "foreign-reservation-id"
    assert json.loads(route_row["payload"])["credit_reservation_id"] == "foreign-reservation-id"
    assert route_row["settled"] is False

    # Direct store call also raises LeasedOutcomeUnknown, never ACCEPTED.
    _seed_lease(database, retire_at=None, admit_floor=None)
    sdk_db.calls.clear()
    sdk_db.commit_actions.append(commit_swap_reservation_and_abort)
    with pytest.raises(LeasedOutcomeUnknown):
        store.authorize_gateway_typed(
            workspace_id=WORKSPACE,
            key_hash=key.hash,
            authorization_id="auth-retry-foreign-res",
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
            idempotency_key="idem-retry-foreign-res",
            idempotency_fingerprint="fp-retry-foreign-res",
            skip_key_limit=True,
            created_at=FIXED_NOW,
            fastpath_envelope="sealed-lease-test",
            fastpath_end_of_life="2026-10-19T04:00:00Z",
            fastpath_lease_id=LEASE_ID,
        )
    assert sdk_db.calls == ["read", "batch_dml", "commit", "read", "rollback"]
    assert set(database.gateway_authorizations) == {route_auth_id, "auth-retry-foreign-res"}
    direct_row = database.gateway_authorizations["auth-retry-foreign-res"]
    assert direct_row["lease_id"] == LEASE_ID
    assert direct_row["reservation_id"] == "foreign-reservation-id"
    assert json.loads(direct_row["payload"])["credit_reservation_id"] == "foreign-reservation-id"
    assert direct_row["settled"] is False


def test_sdk_first_commit_deadline_readback_accepts_only_matching_open_row(
    seeded: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """First commit applies and immediately raises DeadlineExceeded (no second
    callback): generic transient-error read-back accepts our open row and keeps
    the hold, while refusing a settled row or a different reservation with 503
    Retry-After 1, hold kept, and no refund."""
    store, database, key = seeded
    _seed_lease(database, admit_floor=None)
    _freeze_gateway_clock(monkeypatch, FIXED_NOW)
    sdk_db = _attach_sdk_runner(store, database, monkeypatch)

    # Case 1: ours and open -> ACCEPTED, hold kept, no second callback, replay works.
    door, _client = _install_door(monkeypatch, {**ADMIT_WITH_LEASE, "Envelope": "sealed-transient-open"})
    idem_open = "idem-sdk-transient-open"

    def commit_open_then_deadline(staged: _FakeTransaction) -> None:
        assert database._try_commit(staged)
        raise DeadlineExceeded("first commit deadline after apply")

    sdk_db.commit_actions.append(commit_open_then_deadline)
    first = gateway._authorize_gateway_sync(
        _request(), _body(key.hash, idempotency_key=idem_open), _pilot(),
    )["data"]
    auth_id_open = first["authorization_id"]
    assert first.get("idempotent_replay") is not True
    assert sdk_db.calls == ["read", "batch_dml", "commit"]
    assert [path for path, _ in door.seen] == ["/v1/authorize"]
    assert database.gateway_authorizations[auth_id_open]["lease_id"] == LEASE_ID
    assert database.gateway_authorizations[auth_id_open]["settled"] is False
    open_scope = _gateway_authorization_idempotency_index_id(WORKSPACE, key.hash, idem_open)
    assert open_scope in database.reservation_idemp
    assert database.gateway_authorizations[auth_id_open]["reservation_id"] == database.reservation_idemp[open_scope]
    assert set(database.gateway_authorizations) == {auth_id_open}

    door.answers["/v1/authorize"] = {**ADMIT_WITH_LEASE, "Envelope": "sealed-transient-open-replay"}
    replayed_open = gateway._authorize_gateway_sync(
        _request(), _body(key.hash, idempotency_key=idem_open), _pilot(),
    )["data"]
    assert replayed_open["authorization_id"] == auth_id_open
    assert replayed_open.get("idempotent_replay") is True
    assert [path for path, _ in door.seen] == ["/v1/authorize", "/v1/authorize", "/v1/refund"]
    assert door.seen[2][1]["Envelope"] == "sealed-transient-open-replay"

    # Case 2: ours but already settled -> 503 Retry-After: 1, hold kept, no refund.
    door, _client = _install_door(monkeypatch, {**ADMIT_WITH_LEASE, "Envelope": "sealed-transient-settled"})
    sdk_db.calls.clear()
    idem_settled = "idem-sdk-transient-settled"
    seen_before_settled = set(database.gateway_authorizations)

    def commit_settled_then_deadline(staged: _FakeTransaction) -> None:
        assert database._try_commit(staged)
        for aid, row in database.gateway_authorizations.items():
            if aid not in seen_before_settled:
                row["settled"] = True
                res_id = row["reservation_id"]
                if res_id in database.reservations:
                    database.reservations[res_id]["settled"] = True
        raise DeadlineExceeded("first commit deadline after settle")

    sdk_db.commit_actions.append(commit_settled_then_deadline)
    with pytest.raises(HTTPException) as caught_settled:
        gateway._authorize_gateway_sync(
            _request(), _body(key.hash, idempotency_key=idem_settled), _pilot(),
        )
    assert caught_settled.value.status_code == 503
    assert (caught_settled.value.headers or {}).get("Retry-After") == "1"
    assert sdk_db.calls == ["read", "batch_dml", "commit"]
    assert [path for path, _ in door.seen] == ["/v1/authorize"]
    settled_scope = _gateway_authorization_idempotency_index_id(WORKSPACE, key.hash, idem_settled)
    assert settled_scope in database.reservation_idemp
    settled_res_id = database.reservation_idemp[settled_scope]
    settled_auth_id = database.reservations[settled_res_id]["authorization_id"]
    assert database.gateway_authorizations[settled_auth_id]["settled"] is True
    assert database.gateway_authorizations[settled_auth_id]["lease_id"] == LEASE_ID
    assert database.gateway_authorizations[settled_auth_id]["reservation_id"] == settled_res_id
    assert set(database.gateway_authorizations) == {auth_id_open, settled_auth_id}

    # Replaying the legitimately settled row still replays and refunds only the replay's hold.
    door.answers["/v1/authorize"] = {**ADMIT_WITH_LEASE, "Envelope": "sealed-transient-settled-replay"}
    replayed_settled = gateway._authorize_gateway_sync(
        _request(), _body(key.hash, idempotency_key=idem_settled), _pilot(),
    )["data"]
    assert replayed_settled["authorization_id"] == settled_auth_id
    assert replayed_settled.get("idempotent_replay") is True
    assert [path for path, _ in door.seen] == ["/v1/authorize", "/v1/authorize", "/v1/refund"]
    assert door.seen[2][1]["Envelope"] == "sealed-transient-settled-replay"

    # Case 3: open row with a different reservation -> 503 Retry-After: 1, hold kept, no refund.
    door, _client = _install_door(monkeypatch, {**ADMIT_WITH_LEASE, "Envelope": "sealed-transient-foreign"})
    sdk_db.calls.clear()
    idem_foreign = "idem-sdk-transient-foreign"
    seen_before_foreign = set(database.gateway_authorizations)

    def commit_foreign_then_deadline(staged: _FakeTransaction) -> None:
        assert database._try_commit(staged)
        for aid, row in database.gateway_authorizations.items():
            if aid not in seen_before_foreign:
                row["reservation_id"] = "foreign-reservation-id"
                payload = json.loads(row["payload"])
                payload["credit_reservation_id"] = "foreign-reservation-id"
                row["payload"] = json.dumps(payload)
                row["settled"] = False
        raise DeadlineExceeded("first commit deadline with foreign reservation")

    sdk_db.commit_actions.append(commit_foreign_then_deadline)
    with pytest.raises(HTTPException) as caught_foreign:
        gateway._authorize_gateway_sync(
            _request(), _body(key.hash, idempotency_key=idem_foreign), _pilot(),
        )
    assert caught_foreign.value.status_code == 503
    assert (caught_foreign.value.headers or {}).get("Retry-After") == "1"
    assert sdk_db.calls == ["read", "batch_dml", "commit"]
    assert [path for path, _ in door.seen] == ["/v1/authorize"]
    foreign_scope = _gateway_authorization_idempotency_index_id(WORKSPACE, key.hash, idem_foreign)
    assert foreign_scope in database.reservation_idemp
    foreign_res_id = database.reservation_idemp[foreign_scope]
    foreign_auth_id = database.reservations[foreign_res_id]["authorization_id"]
    foreign_row = database.gateway_authorizations[foreign_auth_id]
    assert foreign_row["lease_id"] == LEASE_ID
    assert foreign_row["reservation_id"] == "foreign-reservation-id"
    assert json.loads(foreign_row["payload"])["credit_reservation_id"] == "foreign-reservation-id"
    assert foreign_row["settled"] is False
    assert set(database.gateway_authorizations) == {auth_id_open, settled_auth_id, foreign_auth_id}

    # Direct store calls also raise LeasedOutcomeUnknown on settled and foreign rows.
    sdk_db.calls.clear()
    seen_before_direct_settled = set(database.gateway_authorizations)

    def direct_settled_deadline(staged: _FakeTransaction) -> None:
        assert database._try_commit(staged)
        for aid, row in database.gateway_authorizations.items():
            if aid not in seen_before_direct_settled:
                row["settled"] = True
        raise DeadlineExceeded("direct settled deadline")

    sdk_db.commit_actions.append(direct_settled_deadline)
    with pytest.raises(LeasedOutcomeUnknown):
        store.authorize_gateway_typed(
            workspace_id=WORKSPACE,
            key_hash=key.hash,
            authorization_id="auth-transient-direct-settled",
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
            idempotency_key="idem-transient-direct-settled",
            idempotency_fingerprint="fp-transient-direct-settled",
            skip_key_limit=True,
            created_at=FIXED_NOW,
            fastpath_envelope="sealed-lease-test",
            fastpath_end_of_life="2026-10-19T04:00:00Z",
            fastpath_lease_id=LEASE_ID,
        )
    assert sdk_db.calls == ["read", "batch_dml", "commit"]
    direct_settled_row = database.gateway_authorizations["auth-transient-direct-settled"]
    assert direct_settled_row["lease_id"] == LEASE_ID
    assert direct_settled_row["settled"] is True
    direct_settled_scope = _gateway_authorization_idempotency_index_id(
        WORKSPACE, key.hash, "idem-transient-direct-settled",
    )
    assert direct_settled_scope in database.reservation_idemp
    assert direct_settled_row["reservation_id"] == database.reservation_idemp[direct_settled_scope]
    assert set(database.gateway_authorizations) == {
        auth_id_open, settled_auth_id, foreign_auth_id, "auth-transient-direct-settled",
    }

    sdk_db.calls.clear()
    seen_before_direct_foreign = set(database.gateway_authorizations)

    def direct_foreign_deadline(staged: _FakeTransaction) -> None:
        assert database._try_commit(staged)
        for aid, row in database.gateway_authorizations.items():
            if aid not in seen_before_direct_foreign:
                row["reservation_id"] = "foreign-direct-res"
                payload = json.loads(row["payload"])
                payload["credit_reservation_id"] = "foreign-direct-res"
                row["payload"] = json.dumps(payload)
                row["settled"] = False
        raise DeadlineExceeded("direct foreign deadline")

    sdk_db.commit_actions.append(direct_foreign_deadline)
    with pytest.raises(LeasedOutcomeUnknown):
        store.authorize_gateway_typed(
            workspace_id=WORKSPACE,
            key_hash=key.hash,
            authorization_id="auth-transient-direct-foreign",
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
            idempotency_key="idem-transient-direct-foreign",
            idempotency_fingerprint="fp-transient-direct-foreign",
            skip_key_limit=True,
            created_at=FIXED_NOW,
            fastpath_envelope="sealed-lease-test",
            fastpath_end_of_life="2026-10-19T04:00:00Z",
            fastpath_lease_id=LEASE_ID,
        )
    assert sdk_db.calls == ["read", "batch_dml", "commit"]
    direct_foreign_row = database.gateway_authorizations["auth-transient-direct-foreign"]
    assert direct_foreign_row["lease_id"] == LEASE_ID
    assert direct_foreign_row["reservation_id"] == "foreign-direct-res"
    assert json.loads(direct_foreign_row["payload"])["credit_reservation_id"] == "foreign-direct-res"
    assert direct_foreign_row["settled"] is False
    assert set(database.gateway_authorizations) == {
        auth_id_open,
        settled_auth_id,
        foreign_auth_id,
        "auth-transient-direct-settled",
        "auth-transient-direct-foreign",
    }


def test_sdk_aborted_first_commit_then_aborted_second_guard_read_retries_and_accepts(
    seeded: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A genuinely aborted first commit, an aborted second guard read, and a
    successful third callback must retry via Aborted and accept with the row
    written."""
    store, database, key = seeded
    _seed_lease(database, admit_floor=None)
    _freeze_gateway_clock(monkeypatch, FIXED_NOW)
    sdk_db = _attach_sdk_runner(store, database, monkeypatch)
    door, _client = _install_door(monkeypatch, {**ADMIT_WITH_LEASE, "Envelope": "sealed-aborted-third"})
    idem_key = "idem-sdk-aborted-3rd-callback"

    def genuinely_abort_first_commit(_staged: _FakeTransaction) -> None:
        raise Aborted("first commit genuinely aborted")

    sdk_db.commit_actions.append(genuinely_abort_first_commit)
    sdk_db.read_actions.extend([None, Aborted("second guard read aborted"), None])

    data = gateway._authorize_gateway_sync(
        _request(), _body(key.hash, idempotency_key=idem_key), _pilot(),
    )["data"]
    auth_id = data["authorization_id"]
    assert data.get("idempotent_replay") is not True
    assert sdk_db.calls == ["read", "batch_dml", "commit", "read", "read", "batch_dml", "commit"]
    assert [path for path, _ in door.seen] == ["/v1/authorize"]
    assert auth_id in database.gateway_authorizations
    assert database.gateway_authorizations[auth_id]["lease_id"] == LEASE_ID
    assert database.gateway_authorizations[auth_id]["settled"] is False
    expected_scope = _gateway_authorization_idempotency_index_id(WORKSPACE, key.hash, idem_key)
    assert expected_scope in database.reservation_idemp
    res_id = database.reservation_idemp[expected_scope]
    assert database.reservations[res_id]["authorization_id"] == auth_id
    assert database.gateway_authorizations[auth_id]["reservation_id"] == res_id
    assert json.loads(database.gateway_authorizations[auth_id]["payload"])["credit_reservation_id"] == res_id


@pytest.mark.parametrize(
    "corrupt_mode",
    ["typed_only", "typed_null", "both", "payload_only", "missing_payload"],
)
def test_sdk_readback_and_replay_refuse_inconsistent_reservation_bindings(
    seeded: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    corrupt_mode: str,
) -> None:
    """Read-back accepts only when typed reservation_id and payload
    credit_reservation_id both match ours. Replay refuses any disagreement
    among the scope's reservation, the typed column, and the payload, answering
    503 Retry-After 1 and incrementing the mismatch counter; when detected
    before a commit could be sent, only the retry's fresh hold is refunded."""
    store, database, key = seeded
    _seed_lease(database, admit_floor=None)
    _freeze_gateway_clock(monkeypatch, FIXED_NOW)
    sdk_db = _attach_sdk_runner(store, database, monkeypatch)
    door, _client = _install_door(monkeypatch, {**ADMIT_WITH_LEASE, "Envelope": f"sealed-inc-1-{corrupt_mode}"})
    idem_key = f"idem-inconsistent-{corrupt_mode}"

    def _corrupt(row: dict[str, Any]) -> None:
        if corrupt_mode == "typed_only":
            row["reservation_id"] = "foreign-typed-res"
        elif corrupt_mode == "typed_null":
            row["reservation_id"] = None
        elif corrupt_mode == "both":
            row["reservation_id"] = "foreign-both-res"
            payload = json.loads(row["payload"])
            payload["credit_reservation_id"] = "foreign-both-res"
            row["payload"] = json.dumps(payload)
        elif corrupt_mode == "payload_only":
            payload = json.loads(row["payload"])
            payload["credit_reservation_id"] = "foreign-payload-res"
            row["payload"] = json.dumps(payload)
        elif corrupt_mode == "missing_payload":
            row["payload"] = None
        row["settled"] = False

    # 1. Generic transient DeadlineExceeded read-back (no second callback):
    # refuses inconsistent row with 503 Retry-After 1 and keeps hold 1.
    def commit_corrupt_then_deadline(staged: _FakeTransaction) -> None:
        assert database._try_commit(staged)
        for row in database.gateway_authorizations.values():
            _corrupt(row)
        raise DeadlineExceeded("lost commit reply")

    sdk_db.commit_actions.append(commit_corrupt_then_deadline)
    caplog.clear()
    with caplog.at_level("ERROR", logger="trusted_router"):
        with pytest.raises(HTTPException) as caught_first:
            gateway._authorize_gateway_sync(
                _request(), _body(key.hash, idempotency_key=idem_key), _pilot(),
            )
    assert caught_first.value.status_code == 503
    assert (caught_first.value.headers or {}).get("Retry-After") == "1"
    assert sdk_db.calls == ["read", "batch_dml", "commit"]
    assert [path for path, _ in door.seen] == ["/v1/authorize"]
    assert store.leased_replay_reservation_mismatches == 0
    assert isinstance(caught_first.value.__cause__, LeasedOutcomeUnknown)
    assert caught_first.value.__cause__.commit_could_be_sent is True
    assert "fastpath pilot hold kept, insert outcome unknown" in caplog.text
    assert "authorization replay reservation mismatch" not in caplog.text
    assert len(database.gateway_authorizations) == 1
    orig_auth_id = next(iter(database.gateway_authorizations))
    orig_envelope = f"sealed-inc-1-{corrupt_mode}"
    retry_envelope = f"sealed-inc-2-{corrupt_mode}"
    orig_row_snapshot = dict(database.gateway_authorizations[orig_auth_id])

    # 2. Replay of the same production scope (initial lookup, before any
    # transaction) refuses to return the mismatched authorization: answers 503
    # Retry-After 1, refunds only the retry's fresh envelope, increments
    # leased_replay_reservation_mismatches, and logs the mismatch error without
    # a hold-kept log.
    sdk_db.calls.clear()
    door.answers["/v1/authorize"] = {**ADMIT_WITH_LEASE, "Envelope": retry_envelope}
    caplog.clear()
    with caplog.at_level("ERROR", logger="trusted_router"):
        with pytest.raises(HTTPException) as caught_replay:
            gateway._authorize_gateway_sync(
                _request(), _body(key.hash, idempotency_key=idem_key), _pilot(),
            )
    assert caught_replay.value.status_code == 503
    assert (caught_replay.value.headers or {}).get("Retry-After") == "1"
    assert sdk_db.calls == []
    assert [path for path, _ in door.seen] == ["/v1/authorize", "/v1/authorize", "/v1/refund"]
    assert door.seen[2][1]["Envelope"] == retry_envelope
    assert door.seen[2][1]["Envelope"] != orig_envelope
    assert database.gateway_authorizations[orig_auth_id] == orig_row_snapshot
    if corrupt_mode != "missing_payload":
        assert json.loads(database.gateway_authorizations[orig_auth_id]["payload"])["fastpath_envelope"] == orig_envelope
    assert isinstance(caught_replay.value.__cause__, LeasedOutcomeUnknown)
    assert caught_replay.value.__cause__.commit_could_be_sent is False
    assert store.leased_replay_reservation_mismatches == 1
    assert "authorization replay reservation mismatch" in caplog.text
    assert "fastpath pilot replay reservation mismatch" not in caplog.text
    assert "fastpath pilot hold kept" not in caplog.text
    assert "insert outcome unknown" not in caplog.text

    # 2b. Same-key retry when the front door answers busy takes the ordinary
    # atomic path; its replay must still refuse the inconsistent binding with
    # 503 Retry-After 1, take no credit hold, count it, and log only the
    # mismatch error (no hold-kept log, since no lease hold was admitted).
    reserved_before = database.typed[CREDIT_BALANCE_TABLE][(WORKSPACE, 0)]["reserved"]
    door.answers["/v1/authorize"] = {"Status": "busy"}
    caplog.clear()
    with caplog.at_level("ERROR", logger="trusted_router"):
        with pytest.raises(HTTPException) as caught_busy:
            gateway._authorize_gateway_sync(
                _request(), _body(key.hash, idempotency_key=idem_key), _pilot(),
            )
    assert caught_busy.value.status_code == 503
    assert (caught_busy.value.headers or {}).get("Retry-After") == "1"
    assert [path for path, _ in door.seen] == ["/v1/authorize", "/v1/authorize", "/v1/refund", "/v1/authorize"]
    assert database.typed[CREDIT_BALANCE_TABLE][(WORKSPACE, 0)]["reserved"] == reserved_before
    assert store.leased_replay_reservation_mismatches == 2
    assert "authorization replay reservation mismatch" in caplog.text
    assert "fastpath pilot replay reservation mismatch" not in caplog.text
    assert "fastpath pilot hold kept" not in caplog.text

    # 2c. Same-key retry with the pilot disabled also takes the ordinary atomic
    # path, refuses the inconsistent binding, and emits no hold-kept log.
    caplog.clear()
    with caplog.at_level("ERROR", logger="trusted_router"):
        with pytest.raises(HTTPException) as caught_off:
            gateway._authorize_gateway_sync(
                _request(),
                _body(key.hash, idempotency_key=idem_key),
                _pilot(fastpath_pilot_enabled=False),
            )
    assert caught_off.value.status_code == 503
    assert (caught_off.value.headers or {}).get("Retry-After") == "1"
    assert [path for path, _ in door.seen] == ["/v1/authorize", "/v1/authorize", "/v1/refund", "/v1/authorize"]
    assert database.typed[CREDIT_BALANCE_TABLE][(WORKSPACE, 0)]["reserved"] == reserved_before
    assert store.leased_replay_reservation_mismatches == 3
    assert "authorization replay reservation mismatch" in caplog.text
    assert "fastpath pilot replay reservation mismatch" not in caplog.text
    assert "fastpath pilot hold kept" not in caplog.text

    # 2d. The direct scoped idempotency lookup uses the same checked reader.
    caplog.clear()
    with caplog.at_level("ERROR", logger="trusted_router"):
        with pytest.raises(LeasedOutcomeUnknown) as caught_lookup:
            store.get_typed_authorization_by_idempotency(WORKSPACE, key.hash, idem_key)
    assert caught_lookup.value.reason == "replay_reservation_mismatch"
    assert caught_lookup.value.commit_could_be_sent is False
    assert "authorization replay reservation mismatch" in str(caught_lookup.value)
    assert "leased insert outcome unknown" not in str(caught_lookup.value)
    assert store.leased_replay_reservation_mismatches == 4
    assert "authorization replay reservation mismatch" in caplog.text
    assert "fastpath pilot replay reservation mismatch" not in caplog.text
    assert "fastpath pilot hold kept" not in caplog.text

    # 3. Direct store replay raises LeasedOutcomeUnknown and counts again.
    expected_scope = _gateway_authorization_idempotency_index_id(WORKSPACE, key.hash, idem_key)
    scope_res_id = database.reservation_idemp[expected_scope]
    scope_fp = database.reservations[scope_res_id]["idempotency_fingerprint"]
    with pytest.raises(LeasedOutcomeUnknown) as caught_direct_replay:
        store.authorize_gateway_typed(
            workspace_id=WORKSPACE,
            key_hash=key.hash,
            authorization_id=f"auth-direct-replay-{corrupt_mode}",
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
            idempotency_key=idem_key,
            idempotency_fingerprint=scope_fp,
            skip_key_limit=True,
            created_at=FIXED_NOW,
            fastpath_envelope="sealed-lease-test",
            fastpath_end_of_life="2026-10-19T04:00:00Z",
            fastpath_lease_id=LEASE_ID,
        )
    assert caught_direct_replay.value.reason == "replay_reservation_mismatch"
    assert caught_direct_replay.value.commit_could_be_sent is False
    assert "authorization replay reservation mismatch" in str(caught_direct_replay.value)
    assert store.leased_replay_reservation_mismatches == 5

    # 4. Retry-refusal read-back (run 1 applies + corrupts + retires + Aborted,
    # run 2 hits _LeaseRefused) also rejects the inconsistent row and keeps hold.
    sdk_db.calls.clear()
    seen_before_retry = set(database.gateway_authorizations)
    door_retry, _client = _install_door(monkeypatch, {**ADMIT_WITH_LEASE, "Envelope": f"sealed-inc-retry-{corrupt_mode}"})

    def commit_corrupt_retire_abort(staged: _FakeTransaction) -> None:
        assert database._try_commit(staged)
        for aid, row in database.gateway_authorizations.items():
            if aid not in seen_before_retry:
                _corrupt(row)
        database.fastpath_leases[LEASE_ID]["retire_at"] = FIXED_NOW
        raise Aborted("lost reply before retire")

    sdk_db.commit_actions.append(commit_corrupt_retire_abort)
    with pytest.raises(HTTPException) as caught_retry:
        gateway._authorize_gateway_sync(
            _request(), _body(key.hash, idempotency_key=f"idem-inc-retry-{corrupt_mode}"), _pilot(),  # gitleaks:allow (idempotency key literal, not a secret)
        )
    assert caught_retry.value.status_code == 503
    assert (caught_retry.value.headers or {}).get("Retry-After") == "1"
    assert sdk_db.calls == ["read", "batch_dml", "commit", "read", "rollback"]
    assert [path for path, _ in door_retry.seen] == ["/v1/authorize"]
    retry_new_ids = set(database.gateway_authorizations) - seen_before_retry
    assert len(retry_new_ids) == 1


@pytest.mark.parametrize("corrupt_mode", ["typed_only", "both", "usage_type_array"])
def test_leased_replay_after_already_exists_refuses_mismatched_reservation(
    seeded: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    corrupt_mode: str,
) -> None:
    """When AlreadyExists drives replay() before the commit mark is set, a
    winning scope row whose authorization fails the checked read answers 503
    Retry-After 1, increments the mismatch counter, and refunds only the
    retry's fresh envelope while leaving the winner untouched."""
    store, database, key = seeded
    _seed_lease(database, admit_floor=None)
    _freeze_gateway_clock(monkeypatch, FIXED_NOW)
    sdk_db = _attach_sdk_runner(store, database, monkeypatch)
    orig_envelope = f"sealed-ae-1-{corrupt_mode}"
    retry_envelope = f"sealed-ae-2-{corrupt_mode}"
    door, _client = _install_door(monkeypatch, {**ADMIT_WITH_LEASE, "Envelope": orig_envelope})
    idem_key = f"idem-ae-mismatch-{corrupt_mode}"

    # First authorize normally so we have a real production scope + rows.
    first = gateway._authorize_gateway_sync(
        _request(), _body(key.hash, idempotency_key=idem_key), _pilot(),
    )["data"]
    auth_id = first["authorization_id"]
    row = database.gateway_authorizations[auth_id]
    if corrupt_mode == "typed_only":
        row["reservation_id"] = "foreign-ae-typed"
    elif corrupt_mode == "both":
        row["reservation_id"] = "foreign-ae-both"
        payload = json.loads(row["payload"])
        payload["credit_reservation_id"] = "foreign-ae-both"
        row["payload"] = json.dumps(payload)
    else:
        row["payload"] = _payload_with_raw_usage_type(row["payload"], "[]")
    winner_snapshot = dict(row)

    # Simulate a concurrent race where the pre-txn replay() snapshot missed the
    # winner (first read returns None), the first batch DML hits AlreadyExists
    # on the scope before the commit mark is set, and except AlreadyExists
    # calls replay() and finds the inconsistent winner.
    from trusted_router import storage_gcp_counter_dml as counter_dml

    orig_read_scope = counter_dml.read_reservation_by_idempotency
    calls = [0]

    def miss_first_then_hit(snapshot: Any, pt: Any, scope: str) -> Any:
        calls[0] += 1
        if calls[0] == 1:
            return None
        return orig_read_scope(snapshot, pt, scope)

    monkeypatch.setattr(counter_dml, "read_reservation_by_idempotency", miss_first_then_hit)
    sdk_db.calls.clear()
    sdk_db.batch_codes.clear()
    door.answers["/v1/authorize"] = {**ADMIT_WITH_LEASE, "Envelope": retry_envelope}

    caplog.clear()
    with caplog.at_level("ERROR", logger="trusted_router"):
        with pytest.raises(HTTPException) as caught:
            gateway._authorize_gateway_sync(
                _request(), _body(key.hash, idempotency_key=idem_key), _pilot(),
            )
    assert caught.value.status_code == 503
    assert (caught.value.headers or {}).get("Retry-After") == "1"
    assert calls[0] == 2
    assert sdk_db.calls == ["read", "batch_dml", "rollback"]
    assert sdk_db.batch_codes == [code_pb2.ALREADY_EXISTS]
    assert [path for path, _ in door.seen] == ["/v1/authorize", "/v1/authorize", "/v1/refund"]
    assert door.seen[2][1]["Envelope"] == retry_envelope
    assert door.seen[2][1]["Envelope"] != orig_envelope
    assert database.gateway_authorizations[auth_id] == winner_snapshot
    assert json.loads(database.gateway_authorizations[auth_id]["payload"])["fastpath_envelope"] == orig_envelope
    assert isinstance(caught.value.__cause__, LeasedOutcomeUnknown)
    assert caught.value.__cause__.commit_could_be_sent is False
    assert store.leased_replay_reservation_mismatches == 1
    assert "authorization replay reservation mismatch" in caplog.text
    assert "fastpath pilot hold kept" not in caplog.text


@pytest.mark.parametrize("corrupt_mode", ["typed_only", "both", "usage_type_array"])
def test_leased_replay_after_already_exists_post_mark_keeps_hold(
    seeded: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    corrupt_mode: str,
) -> None:
    """When AlreadyExists drives replay() after the commit mark is set (run 1
    finished its batch DML, then aborted while a concurrent winner with an
    inconsistent authorization took the scope, and run 2 hit AlreadyExists),
    the route answers 503 Retry-After 1, increments the mismatch counter, and
    keeps this attempt's hold conservatively (no /v1/refund)."""
    store, database, key = seeded
    _seed_lease(database, admit_floor=None)
    _freeze_gateway_clock(monkeypatch, FIXED_NOW)
    sdk_db = _attach_sdk_runner(store, database, monkeypatch)
    winner_envelope = f"sealed-ae-post-winner-{corrupt_mode}"
    retry_envelope = f"sealed-ae-post-retry-{corrupt_mode}"
    door, _client = _install_door(monkeypatch, {**ADMIT_WITH_LEASE, "Envelope": winner_envelope})
    idem_key = f"idem-ae-post-mark-{corrupt_mode}"
    scope = _gateway_authorization_idempotency_index_id(WORKSPACE, key.hash, idem_key)

    # Create a real winning authorization and corrupt it, then hide its scope
    # until the retry's first commit RPC so the retry finishes run 1's DML
    # (setting commit_could_be_sent) before the winner's scope collides on run 2.
    winner = gateway._authorize_gateway_sync(
        _request(), _body(key.hash, idempotency_key=idem_key), _pilot(),
    )["data"]
    winner_auth_id = winner["authorization_id"]
    winner_row = database.gateway_authorizations[winner_auth_id]
    if corrupt_mode == "typed_only":
        winner_row["reservation_id"] = "foreign-ae-post-typed"
    elif corrupt_mode == "both":
        winner_row["reservation_id"] = "foreign-ae-post-both"
        payload = json.loads(winner_row["payload"])
        payload["credit_reservation_id"] = "foreign-ae-post-both"
        winner_row["payload"] = json.dumps(payload)
    else:
        winner_row["payload"] = _payload_with_raw_usage_type(winner_row["payload"], "[]")
    winner_snapshot = dict(winner_row)
    winner_res_id = database.reservation_idemp.pop(scope)

    def abort_and_publish_winner(_staged: _FakeTransaction) -> None:
        database.reservation_idemp[scope] = winner_res_id
        raise Aborted("lost commit answer after concurrent winner landed")

    sdk_db.calls.clear()
    sdk_db.batch_codes.clear()
    sdk_db.commit_actions.append(abort_and_publish_winner)
    door.seen.clear()
    door.answers["/v1/authorize"] = {**ADMIT_WITH_LEASE, "Envelope": retry_envelope}

    caplog.clear()
    with caplog.at_level("ERROR", logger="trusted_router"):
        with pytest.raises(HTTPException) as caught:
            gateway._authorize_gateway_sync(
                _request(), _body(key.hash, idempotency_key=idem_key), _pilot(),
            )
    assert caught.value.status_code == 503
    assert (caught.value.headers or {}).get("Retry-After") == "1"
    assert sdk_db.calls == ["read", "batch_dml", "commit", "read", "batch_dml", "rollback"]
    assert sdk_db.batch_codes == [code_pb2.OK, code_pb2.ALREADY_EXISTS]
    assert [path for path, _ in door.seen] == ["/v1/authorize"]
    assert list(database.gateway_authorizations) == [winner_auth_id]
    assert database.gateway_authorizations[winner_auth_id] == winner_snapshot
    assert isinstance(caught.value.__cause__, LeasedOutcomeUnknown)
    assert caught.value.__cause__.reason == "replay_reservation_mismatch"
    assert caught.value.__cause__.commit_could_be_sent is True
    assert store.leased_replay_reservation_mismatches == 1
    assert "authorization replay reservation mismatch" in caplog.text
    assert "fastpath pilot hold kept, replay reservation mismatch" in caplog.text
    assert "insert outcome unknown" not in caplog.text


def test_leased_legitimate_settled_replay_still_replays_and_keeps_counter_zero(
    seeded: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A legitimately settled row whose scope, typed column, and payload
    reservation IDs all agree still replays normally and refunds only the
    replay's fresh hold."""
    store, database, key = seeded
    _seed_lease(database, admit_floor=None)
    _freeze_gateway_clock(monkeypatch, FIXED_NOW)
    _attach_sdk_runner(store, database, monkeypatch)
    door, _client = _install_door(monkeypatch, {**ADMIT_WITH_LEASE, "Envelope": "sealed-settled-orig"})
    idem_key = "idem-legitimate-settled-replay"

    first = gateway._authorize_gateway_sync(
        _request(), _body(key.hash, idempotency_key=idem_key), _pilot(),
    )["data"]
    auth_id = first["authorization_id"]
    res_id = first["credit_reservation_id"]
    database.gateway_authorizations[auth_id]["settled"] = True
    database.gateway_authorizations[auth_id]["finalization_outcome"] = "settled"
    database.reservations[res_id]["settled"] = True

    door.answers["/v1/authorize"] = {**ADMIT_WITH_LEASE, "Envelope": "sealed-settled-replay-hold"}
    again = gateway._authorize_gateway_sync(
        _request(), _body(key.hash, idempotency_key=idem_key), _pilot(),
    )["data"]
    assert again["authorization_id"] == auth_id
    assert again["credit_reservation_id"] == res_id
    assert again.get("idempotent_replay") is True
    assert store.leased_replay_reservation_mismatches == 0
    assert [path for path, _ in door.seen] == ["/v1/authorize", "/v1/authorize", "/v1/refund"]
    assert door.seen[2][1]["Envelope"] == "sealed-settled-replay-hold"

    # Cross-path settled replay (busy front door and pilot disabled) also
    # replays cleanly without taking a credit hold or counting a mismatch.
    reserved_before = database.typed[CREDIT_BALANCE_TABLE][(WORKSPACE, 0)]["reserved"]
    door.answers["/v1/authorize"] = {"Status": "busy"}
    busy_again = gateway._authorize_gateway_sync(
        _request(), _body(key.hash, idempotency_key=idem_key), _pilot(),
    )["data"]
    assert busy_again["authorization_id"] == auth_id
    assert busy_again["credit_reservation_id"] == res_id
    assert busy_again.get("idempotent_replay") is True
    assert database.typed[CREDIT_BALANCE_TABLE][(WORKSPACE, 0)]["reserved"] == reserved_before
    assert store.leased_replay_reservation_mismatches == 0

    off_again = gateway._authorize_gateway_sync(
        _request(),
        _body(key.hash, idempotency_key=idem_key),
        _pilot(fastpath_pilot_enabled=False),
    )["data"]
    assert off_again["authorization_id"] == auth_id
    assert off_again["credit_reservation_id"] == res_id
    assert off_again.get("idempotent_replay") is True
    assert database.typed[CREDIT_BALANCE_TABLE][(WORKSPACE, 0)]["reserved"] == reserved_before
    assert store.leased_replay_reservation_mismatches == 0


@pytest.mark.parametrize("second_leased", [False, True], ids=["unleased_b", "leased_b"])
def test_busy_and_pilot_off_retries_refuse_foreign_valid_reservation_and_already_exists_replay(
    seeded: Any, monkeypatch: pytest.MonkeyPatch, second_leased: bool,
) -> None:
    """When authorization A's typed and payload reservation IDs are rewritten
    to a second valid reservation B while A's scope still names A's reservation,
    busy, pilot-disabled, and atomic AlreadyExists retries all refuse with 503
    Retry-After 1 instead of returning B's reservation."""
    store, database, key = seeded
    _seed_lease(database, admit_floor=None)
    _freeze_gateway_clock(monkeypatch, FIXED_NOW)
    _attach_sdk_runner(store, database, monkeypatch)
    door, _client = _install_door(monkeypatch, {**ADMIT_WITH_LEASE, "Envelope": "sealed-a"})

    first_a = gateway._authorize_gateway_sync(
        _request(), _body(key.hash, idempotency_key="idem-foreign-a"), _pilot(),  # gitleaks:allow (idempotency key literal, not a secret)
    )["data"]
    auth_a = first_a["authorization_id"]

    if second_leased:
        door.answers["/v1/authorize"] = {**ADMIT_WITH_LEASE, "Envelope": "sealed-b"}
        first_b = gateway._authorize_gateway_sync(
            _request(), _body(key.hash, idempotency_key="idem-foreign-b"), _pilot(),  # gitleaks:allow (idempotency key literal, not a secret)
        )["data"]
    else:
        first_b = gateway._authorize_gateway_sync(
            _request(),
            _body(key.hash, idempotency_key="idem-foreign-b"),  # gitleaks:allow (idempotency key literal, not a secret)
            _pilot(fastpath_pilot_enabled=False),
        )["data"]
    res_b = first_b["credit_reservation_id"]

    row_a = database.gateway_authorizations[auth_a]
    row_a["reservation_id"] = res_b
    payload_a = json.loads(row_a["payload"])
    payload_a["credit_reservation_id"] = res_b
    row_a["payload"] = json.dumps(payload_a)

    reserved_before = database.typed[CREDIT_BALANCE_TABLE][(WORKSPACE, 0)]["reserved"]
    door.answers["/v1/authorize"] = {"Status": "busy"}
    with pytest.raises(HTTPException) as caught_busy:
        gateway._authorize_gateway_sync(
            _request(), _body(key.hash, idempotency_key="idem-foreign-a"), _pilot(),  # gitleaks:allow (idempotency key literal, not a secret)
        )
    assert caught_busy.value.status_code == 503
    assert (caught_busy.value.headers or {}).get("Retry-After") == "1"
    assert database.typed[CREDIT_BALANCE_TABLE][(WORKSPACE, 0)]["reserved"] == reserved_before
    assert database.reservations[res_b]["settled"] is False
    assert store.leased_replay_reservation_mismatches == 1

    with pytest.raises(HTTPException) as caught_off:
        gateway._authorize_gateway_sync(
            _request(),
            _body(key.hash, idempotency_key="idem-foreign-a"),  # gitleaks:allow (idempotency key literal, not a secret)
            _pilot(fastpath_pilot_enabled=False),
        )
    assert caught_off.value.status_code == 503
    assert (caught_off.value.headers or {}).get("Retry-After") == "1"
    assert database.typed[CREDIT_BALANCE_TABLE][(WORKSPACE, 0)]["reserved"] == reserved_before
    assert database.reservations[res_b]["settled"] is False
    assert store.leased_replay_reservation_mismatches == 2

    # Atomic AlreadyExists race: pre-insert read misses once, insert conflicts
    # on the scope's unique index, replay_txn returns REPLAY, and the checked
    # replay reader still refuses with 503 and leaves credit holds unchanged.
    from trusted_router import storage_gcp_authorize as auth_mod

    orig_read = auth_mod.read_reservation_by_idempotency
    calls = [0]

    def miss_once(tx: Any, pt: Any, scope: str) -> Any:
        calls[0] += 1
        if calls[0] == 1:
            return None
        return orig_read(tx, pt, scope)

    monkeypatch.setattr(auth_mod, "read_reservation_by_idempotency", miss_once)
    with pytest.raises(HTTPException) as caught_ae:
        gateway._authorize_gateway_sync(
            _request(),
            _body(key.hash, idempotency_key="idem-foreign-a"),  # gitleaks:allow (idempotency key literal, not a secret)
            _pilot(fastpath_pilot_enabled=False),
        )
    assert caught_ae.value.status_code == 503
    assert (caught_ae.value.headers or {}).get("Retry-After") == "1"
    assert calls[0] == 2
    assert database.typed[CREDIT_BALANCE_TABLE][(WORKSPACE, 0)]["reserved"] == reserved_before
    assert database.reservations[res_b]["settled"] is False
    assert store.leased_replay_reservation_mismatches == 3


@pytest.mark.usefixtures("archived_video_routes")
def test_idempotency_lookup_route_callers_refuse_inconsistent_reservation_with_503(
    seeded: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Route callers of get_typed_authorization_by_idempotency convert a
    checked-replay mismatch into 503 Retry-After 1 instead of 200 or 500."""
    from trusted_router.routes.internal import video_jobs

    store, database, key = seeded
    _freeze_gateway_clock(monkeypatch, FIXED_NOW)
    settings = _pilot(fastpath_pilot_enabled=False)
    video_body = GatewayAuthorizeRequest(
        api_key_hash=key.hash,
        model="minimax/hailuo-3",
        route_type="videos",
        estimated_input_tokens=0,
        max_output_tokens=1,
        additional_cost_reservation_microdollars=850_500,
        idempotency_key="idem-video-corrupt",
        request_fingerprint="a" * 64,
        region="us-central1",
    )
    first = gateway._authorize_gateway_sync(_request(), video_body, settings)["data"]
    auth_id = first["authorization_id"]
    row = database.gateway_authorizations[auth_id]
    row["reservation_id"] = "foreign-video-res"
    payload = json.loads(row["payload"])
    payload["credit_reservation_id"] = "foreign-video-res"
    row["payload"] = json.dumps(payload)

    # 1. Early video replay lookup in gateway._authorize_gateway_sync.
    with pytest.raises(HTTPException) as caught_early:
        gateway._authorize_gateway_sync(_request(), video_body, settings)
    assert caught_early.value.status_code == 503
    assert (caught_early.value.headers or {}).get("Retry-After") == "1"
    assert store.leased_replay_reservation_mismatches == 1

    # 2. Cross-region video fallback after IDEMPOTENCY_MISMATCH in gateway.py:
    # simulate a main-era stored fingerprint so authorize_atomic returns
    # IDEMPOTENCY_MISMATCH and line 2218 falls back to
    # get_typed_authorization_by_idempotency.
    res_id = first["credit_reservation_id"]
    database.reservations[res_id]["idempotency_fingerprint"] = "legacy-video-fp"
    real_lookup = storage_gcp.SpannerStore.get_typed_authorization_by_idempotency
    lookup_calls = [0]

    def miss_early_then_real(self: Any, ws_id: str, kh: str, ik: str) -> Any:
        lookup_calls[0] += 1
        if lookup_calls[0] == 1:
            return None
        return real_lookup(self, ws_id, kh, ik)

    with monkeypatch.context() as patch_lookup:
        patch_lookup.setattr(
            storage_gcp.SpannerStore, "get_typed_authorization_by_idempotency", miss_early_then_real,
        )
        cross_region_body = video_body.model_copy(update={"region": "europe-west4"})
        with pytest.raises(HTTPException) as caught_fallback:
            gateway._authorize_gateway_sync(_request(), cross_region_body, settings)
    assert caught_fallback.value.status_code == 503
    assert (caught_fallback.value.headers or {}).get("Retry-After") == "1"
    assert lookup_calls[0] == 2
    assert store.leased_replay_reservation_mismatches == 2

    # 3. Read-only /internal/gateway/video/replay-lookup endpoint.
    monkeypatch.setattr(video_jobs, "require_internal_gateway", lambda *_a: None)
    monkeypatch.setattr(gateway, "_api_key_for_gateway_lookup", lambda **_k: key)
    lookup_body = video_body.model_copy(
        update={
            "api_key_hash": None,
            "api_key_lookup_hash": "f" * 64,
            "additional_cost_reservation_microdollars": 0,
        },
    )
    with pytest.raises(HTTPException) as caught_ro:
        video_jobs._replay_lookup(_request(), lookup_body, settings)
    assert caught_ro.value.status_code == 503
    assert (caught_ro.value.headers or {}).get("Retry-After") == "1"
    assert store.leased_replay_reservation_mismatches == 3


@pytest.mark.parametrize(
    ("outcome_kind", "expected_control_status"),
    [
        ("idempotency_mismatch", 409),
        ("key_window_limit_exceeded", 429),
    ],
)
def test_pilot_video_fallback_releases_fresh_hold_on_inconsistent_winner(
    seeded: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
    outcome_kind: str,
    expected_control_status: int,
) -> None:
    """When a pilot-admitted token-priced video retry hits IDEMPOTENCY_MISMATCH
    or KEY_WINDOW_LIMIT_EXCEEDED and the cross-region fallback sees an
    inconsistent winning binding, the route must release this attempt's fresh
    lease hold before answering 503 Retry-After 1, leaving the winner untouched.
    Intact-binding controls answer 409 / 429 and release the fresh hold."""
    import copy

    from tests.pinned_manifests import serve_committed_route
    from trusted_router import spend_windows
    from trusted_router.storage_gcp_counters import KEY_LIMIT_TABLE

    store, database, key = seeded
    serve_committed_route(monkeypatch, tmp_path, "bytedance/seedance-2.5@byteplus/prepaid")
    _seed_lease(database, admit_floor=None)
    _freeze_gateway_clock(monkeypatch, FIXED_NOW)
    monkeypatch.setattr(spend_windows, "dt", gateway.dt)

    if outcome_kind == "key_window_limit_exceeded":
        _raw, active_key = store.api_keys.create(
            workspace_id=WORKSPACE,
            name="video-daily-window-key",
            creator_user_id="user-lease",
            limit_daily_microdollars=4_000_000,
            budget_alert_only=False,
        )
        settings = _pilot(fastpath_pilot_key_windows="enforce")
    else:
        active_key = key
        settings = _pilot()

    idem_key = f"idem-video-pilot-fallback-{outcome_kind}"
    winner_body = GatewayAuthorizeRequest(
        api_key_hash=active_key.hash,
        model="bytedance/seedance-2.5",
        route_type="videos",
        estimated_input_tokens=0,
        max_tokens=300_000,
        video_resolution="1080p",
        additional_cost_reservation_microdollars=0,
        provider={"only": ["byteplus"]},
        idempotency_key=idem_key,
        request_fingerprint="a" * 64,
        region="us-central1",
    )

    door, _client = _install_door(
        monkeypatch, {**ADMIT_WITH_LEASE, "Envelope": f"sealed-video-winner-{outcome_kind}"},
    )
    winner = gateway._authorize_gateway_sync(_request(), winner_body, settings)["data"]
    winner_auth_id = winner["authorization_id"]
    winner_res_id = winner["credit_reservation_id"]
    assert [path for path, _ in door.seen] == ["/v1/authorize"]
    assert door.seen[0][1]["Estimate"] == 3_703_050
    assert database.gateway_authorizations[winner_auth_id]["lease_id"] == LEASE_ID

    if outcome_kind == "key_window_limit_exceeded":
        daily_floor = spend_windows.window_floors(FIXED_NOW)["daily"]
        key_row = database.typed[KEY_LIMIT_TABLE][(active_key.hash, 0)]
        key_row["day_usage"] = 3_703_050
        key_row["day_start"] = daily_floor

    retry_body = winner_body.model_copy(update={"request_fingerprint": "b" * 64})
    real_lookup = storage_gcp.SpannerStore.get_typed_authorization_by_idempotency
    lookup_calls = [0]

    def miss_early_then_real(self: Any, ws_id: str, kh: str, ik: str) -> Any:
        lookup_calls[0] += 1
        if lookup_calls[0] == 1:
            return None
        return real_lookup(self, ws_id, kh, ik)

    monkeypatch.setattr(
        storage_gcp.SpannerStore, "get_typed_authorization_by_idempotency", miss_early_then_real,
    )

    # Control: intact winning binding returns 409 / 429 and refunds the fresh hold.
    control_envelope = f"sealed-video-control-{outcome_kind}"
    door.answers["/v1/authorize"] = {**ADMIT_WITH_LEASE, "Envelope": control_envelope}
    door.seen.clear()
    winner_auth_intact = copy.deepcopy(database.gateway_authorizations[winner_auth_id])
    winner_res_intact = copy.deepcopy(database.reservations[winner_res_id])

    with pytest.raises(HTTPException) as caught_control:
        gateway._authorize_gateway_sync(_request(), retry_body, settings)
    assert caught_control.value.status_code == expected_control_status
    assert lookup_calls[0] == 2
    assert [path for path, _ in door.seen] == ["/v1/authorize", "/v1/refund"]
    assert door.seen[0][1]["Estimate"] == 3_703_050
    assert door.seen[1][1]["Envelope"] == control_envelope
    assert len(database.gateway_authorizations) == 1
    assert len(database.reservations) == 1
    assert database.gateway_authorizations[winner_auth_id] == winner_auth_intact
    assert database.reservations[winner_res_id] == winner_res_intact
    assert store.leased_replay_reservation_mismatches == 0

    # Regression: NULL typed reservation_id on the winning authorization answers
    # 503 Retry-After 1, refunds the fresh hold exactly once, and leaves the
    # winner's authorization and reservation unchanged.
    database.gateway_authorizations[winner_auth_id]["reservation_id"] = None
    winner_auth_corrupt = copy.deepcopy(database.gateway_authorizations[winner_auth_id])
    inconsistent_envelope = f"sealed-video-inconsistent-{outcome_kind}"
    door.answers["/v1/authorize"] = {**ADMIT_WITH_LEASE, "Envelope": inconsistent_envelope}
    door.seen.clear()
    lookup_calls[0] = 0
    caplog.clear()

    with caplog.at_level("ERROR", logger="trusted_router"):
        with pytest.raises(HTTPException) as caught_inconsistent:
            gateway._authorize_gateway_sync(_request(), retry_body, settings)
    assert caught_inconsistent.value.status_code == 503
    assert (caught_inconsistent.value.headers or {}).get("Retry-After") == "1"
    assert lookup_calls[0] == 2
    assert [path for path, _ in door.seen] == ["/v1/authorize", "/v1/refund"]
    assert door.seen[0][1]["Estimate"] == 3_703_050
    assert door.seen[1][1]["Envelope"] == inconsistent_envelope
    assert base64.b64decode(json.loads(base64.b64decode(door.seen[1][1]["Money"]))["boot"]) == b"boot-lease"
    assert len(database.gateway_authorizations) == 1
    assert len(database.reservations) == 1
    assert database.gateway_authorizations[winner_auth_id] == winner_auth_corrupt
    assert database.reservations[winner_res_id] == winner_res_intact
    assert store.leased_replay_reservation_mismatches == 1
    assert "fastpath pilot hold kept" not in caplog.text


@pytest.mark.parametrize(
    "readback_error",
    [
        PermissionDenied("read-back denied"),
        DeadlineExceeded("read-back deadline"),
    ],
    ids=["permission_denied", "deadline"],
)
def test_leased_retry_refusal_readback_failure_answers_503_without_refund(
    seeded: Any, monkeypatch: pytest.MonkeyPatch, readback_error: Exception,
) -> None:
    store, database, key = seeded
    _seed_lease(database, admit_floor=None)
    _freeze_gateway_clock(monkeypatch, FIXED_NOW)
    sdk_db = _attach_sdk_runner(store, database, monkeypatch)
    door, _client = _install_door(monkeypatch, ADMIT_WITH_LEASE)

    # Run 1 aborts and the lease retires before run 2. Run 2 hits _LeaseRefused;
    # the subsequent read-back itself fails. Must raise LeasedOutcomeUnknown and
    # answer 503 with Retry-After: 1 without refunding the hold.
    def abort_and_retire(_staged: _FakeTransaction) -> None:
        database.fastpath_leases[LEASE_ID]["retire_at"] = FIXED_NOW
        raise Aborted("lost commit answer")

    readback_calls: list[tuple[str, bool]] = []

    def failing_readback(
        snapshot: Any,
        param_types: Any,
        authorization_id: str,
        *,
        require_reservation_match: bool = False,
    ) -> Any:
        readback_calls.append((authorization_id, require_reservation_match))
        raise readback_error

    legacy_calls: list[str] = []

    def fail_legacy(self: Any, aid: str) -> Any:
        legacy_calls.append(aid)
        raise AssertionError(f"legacy read must not run for {aid}")

    monkeypatch.setattr(storage_gcp, "read_gateway_authorization", failing_readback)
    monkeypatch.setattr(SpannerApiKeys, "get_gateway_authorization", fail_legacy)

    sdk_db.commit_actions.append(abort_and_retire)
    with pytest.raises(HTTPException) as caught:
        gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())
    assert caught.value.status_code == 503
    assert (caught.value.headers or {}).get("Retry-After") == "1"
    assert sdk_db.calls == ["read", "batch_dml", "commit", "read", "rollback"]
    assert [path for path, _ in door.seen] == ["/v1/authorize"]
    assert len(readback_calls) == 1 and readback_calls[0][1] is True
    assert legacy_calls == []
    unknown = caught.value.__cause__
    assert isinstance(unknown, LeasedOutcomeUnknown)
    assert unknown.__cause__ is readback_error

    # Direct store call raises LeasedOutcomeUnknown, never the raw read-back error.
    _seed_lease(database, retire_at=None, admit_floor=None)
    sdk_db.calls.clear()
    sdk_db.commit_actions.append(abort_and_retire)
    with pytest.raises(LeasedOutcomeUnknown) as direct_caught:
        store.authorize_gateway_typed(
            workspace_id=WORKSPACE,
            key_hash=key.hash,
            authorization_id="auth-retry-readback-fail",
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
            idempotency_key="idem-retry-readback-fail",
            idempotency_fingerprint="fp-retry-readback-fail",
            skip_key_limit=True,
            created_at=FIXED_NOW,
            fastpath_envelope="sealed-lease-test",
            fastpath_end_of_life="2026-10-19T04:00:00Z",
            fastpath_lease_id=LEASE_ID,
        )
    assert direct_caught.value.__cause__ is readback_error
    assert direct_caught.value.reason == "insert_outcome_unknown"
    assert "leased insert outcome unknown" in str(direct_caught.value)
    assert len(readback_calls) == 2 and readback_calls[1] == ("auth-retry-readback-fail", True)


def test_strict_read_rejects_null_typed_reservation_and_leaves_default_reader_unaffected(
    seeded: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A NULL typed reservation_id beside a populated payload reservation fails
    strict reads explicitly, while ordinary reads stay unaffected and the old
    ContextVar helper is removed."""
    from trusted_router import storage_gcp_request_records as rr

    assert not hasattr(rr, "require_consistent_authorization_reservation")
    assert not hasattr(rr, "_REQUIRE_AUTHORIZATION_RESERVATION_MATCH")

    store, database, key = seeded
    _seed_lease(database, admit_floor=None)
    _freeze_gateway_clock(monkeypatch, FIXED_NOW)
    _attach_sdk_runner(store, database, monkeypatch)
    _install_door(monkeypatch, {**ADMIT_WITH_LEASE, "Envelope": "sealed-null-typed"})
    first = gateway._authorize_gateway_sync(
        _request(), _body(key.hash, idempotency_key="idem-null-typed-direct"), _pilot(),  # gitleaks:allow (idempotency key literal, not a secret)
    )["data"]
    auth_id = first["authorization_id"]
    orig_res_id = first["credit_reservation_id"]
    database.gateway_authorizations[auth_id]["reservation_id"] = None

    with database.snapshot() as snapshot:
        with pytest.raises(AuthorizationDataError):
            read_gateway_authorization(
                snapshot, store._param_types, auth_id, require_reservation_match=True,
            )
    with pytest.raises(AuthorizationDataError):
        store._get_gateway_authorization(auth_id, require_reservation_match=True)

    # Ordinary reads remain non-strict immediately after a failed strict read.
    default_read = store.get_gateway_authorization(auth_id)
    assert default_read is not None
    assert default_read.id == auth_id
    assert default_read.credit_reservation_id == orig_res_id
    with database.snapshot() as snapshot:
        non_strict = read_gateway_authorization(snapshot, store._param_types, auth_id)
    assert non_strict is not None
    assert non_strict.credit_reservation_id == orig_res_id


_DEEPLY_NESTED_JSON_OBJECT = '{"a":' * 15_000 + "1" + "}" * 15_000
_DEEPLY_NESTED_JSON_ARRAY = "[" * 15_000 + "]" * 15_000


@pytest.mark.parametrize(
    ("bad_payload", "ordinary_exc"),
    [
        ("{}", TypeError),
        ("null", TypeError),
        ("{not-valid-json", json.JSONDecodeError),
        (_DEEPLY_NESTED_JSON_OBJECT, RecursionError),
        (_DEEPLY_NESTED_JSON_ARRAY, RecursionError),
    ],
    ids=[
        "empty_object",
        "json_null",
        "invalid_json",
        "deeply_nested_object",
        "deeply_nested_array",
    ],
)
def test_strict_read_normalizes_unreadable_payloads_without_hiding_db_errors_or_changing_ordinary_reader(
    seeded: Any,
    monkeypatch: pytest.MonkeyPatch,
    bad_payload: str,
    ordinary_exc: type[Exception],
) -> None:
    """In strict mode, unreadable payloads become AuthorizationDataError while
    ordinary reads keep their existing errors and database errors still propagate."""
    store, database, key = seeded
    _seed_lease(database, admit_floor=None)
    _freeze_gateway_clock(monkeypatch, FIXED_NOW)
    _install_door(monkeypatch, {**ADMIT_WITH_LEASE, "Envelope": "sealed-unreadable-direct"})
    first = gateway._authorize_gateway_sync(
        _request(), _body(key.hash, idempotency_key="idem-unreadable-direct"), _pilot(),  # gitleaks:allow (idempotency key literal, not a secret)
    )["data"]
    auth_id = first["authorization_id"]
    database.gateway_authorizations[auth_id]["payload"] = bad_payload

    with database.snapshot() as snapshot:
        with pytest.raises(AuthorizationDataError):
            read_gateway_authorization(
                snapshot, store._param_types, auth_id, require_reservation_match=True,
            )
    with pytest.raises(AuthorizationDataError):
        store._get_gateway_authorization(auth_id, require_reservation_match=True)

    # Ordinary reader behavior stays unchanged.
    with database.snapshot() as snapshot:
        with pytest.raises(ordinary_exc):
            read_gateway_authorization(snapshot, store._param_types, auth_id)
    with pytest.raises(ordinary_exc):
        store.get_gateway_authorization(auth_id)

    # Database errors during the read must never be converted to AuthorizationDataError.
    class _FailingReader:
        def __init__(self, exc: Exception) -> None:
            self._exc = exc

        def execute_sql(self, *_args: Any, **_kwargs: Any) -> Any:
            raise self._exc

    for db_exc in (
        DeadlineExceeded("spanner read timeout"),
        PermissionDenied("denied"),
        TypeError("spanner read type error"),
        ValueError("spanner read value error"),
    ):
        with pytest.raises(type(db_exc)) as exc_info:
            read_gateway_authorization(
                _FailingReader(db_exc), store._param_types, auth_id, require_reservation_match=True,
            )
        assert exc_info.value is db_exc
        assert not isinstance(exc_info.value, AuthorizationDataError)


def _pairs_array_payload(valid_payload: str) -> str:
    """Encode a valid authorization object as a JSON array of [key, value] pairs
    that dict() would otherwise reconstruct into the original mapping."""
    decoded = json.loads(valid_payload)
    pairs = list(decoded.items())
    assert dict(pairs) == decoded
    return json.dumps(pairs)


def test_strict_read_rejects_json_array_of_valid_field_value_pairs(
    seeded: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Positive control for the Mapping guard: a JSON array of the valid
    authorization's field-value pairs is rebuilt by dict() on the ordinary
    reader, but strict mode rejects it as a non-object AuthorizationDataError."""
    store, database, key = seeded
    _seed_lease(database, admit_floor=None)
    _freeze_gateway_clock(monkeypatch, FIXED_NOW)
    _install_door(monkeypatch, {**ADMIT_WITH_LEASE, "Envelope": "sealed-pairs-array-direct"})
    first = gateway._authorize_gateway_sync(
        _request(), _body(key.hash, idempotency_key="idem-pairs-array-direct"), _pilot(),  # gitleaks:allow (idempotency key literal, not a secret)
    )["data"]
    auth_id = first["authorization_id"]
    orig_res_id = first["credit_reservation_id"]
    valid_payload = database.gateway_authorizations[auth_id]["payload"]
    database.gateway_authorizations[auth_id]["payload"] = _pairs_array_payload(valid_payload)

    # Without the Mapping guard, dict(payload) reconstructs the valid authorization.
    with database.snapshot() as snapshot:
        ordinary = read_gateway_authorization(snapshot, store._param_types, auth_id)
    assert ordinary is not None
    assert ordinary.id == auth_id
    assert ordinary.credit_reservation_id == orig_res_id

    # Strict mode must reject the array as a non-object.
    with database.snapshot() as snapshot:
        with pytest.raises(AuthorizationDataError, match="must be a JSON object"):
            read_gateway_authorization(
                snapshot, store._param_types, auth_id, require_reservation_match=True,
            )
    with pytest.raises(AuthorizationDataError, match="must be a JSON object"):
        store._get_gateway_authorization(auth_id, require_reservation_match=True)


@pytest.mark.parametrize(
    "helper_name",
    ["merge_authorization_typed_columns", "_authorization_from_payload"],
    ids=["merge_helper", "payload_constructor"],
)
@pytest.mark.parametrize(
    "exc_type",
    [TypeError, ValueError],
    ids=["type_error", "value_error"],
)
def test_strict_read_propagates_merge_and_construction_defects(
    seeded: Any,
    monkeypatch: pytest.MonkeyPatch,
    helper_name: str,
    exc_type: type[Exception],
) -> None:
    """Defects inside merge_authorization_typed_columns or payload construction
    on a valid row must propagate unchanged rather than turning into
    AuthorizationDataError."""
    store, database, key = seeded
    _seed_lease(database, admit_floor=None)
    _freeze_gateway_clock(monkeypatch, FIXED_NOW)
    _install_door(monkeypatch, {**ADMIT_WITH_LEASE, "Envelope": "sealed-merge-defect-direct"})
    first = gateway._authorize_gateway_sync(
        _request(), _body(key.hash, idempotency_key="idem-merge-defect-direct"), _pilot(),  # gitleaks:allow (idempotency key literal, not a secret)
    )["data"]
    auth_id = first["authorization_id"]

    injected = exc_type(f"injected {helper_name} defect")

    def _broken_helper(*_args: Any, **_kwargs: Any) -> Any:
        raise injected

    monkeypatch.setattr(storage_gcp_request_records, helper_name, _broken_helper)

    with database.snapshot() as snapshot:
        with pytest.raises(exc_type) as direct_exc:
            read_gateway_authorization(
                snapshot, store._param_types, auth_id, require_reservation_match=True,
            )
    assert direct_exc.value is injected
    assert not isinstance(direct_exc.value, AuthorizationDataError)

    with pytest.raises(exc_type) as store_exc:
        store._get_gateway_authorization(auth_id, require_reservation_match=True)
    assert store_exc.value is injected
    assert not isinstance(store_exc.value, AuthorizationDataError)


def _setup_checked_replay_asgi(
    seeded: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> dict[str, Any]:
    """Seed one valid chat authorization and one valid video authorization
    through the ASGI app, verify all four checked replay paths answer 200,
    and return handles for fault injection."""
    from fastapi.testclient import TestClient

    from tests.pinned_manifests import serve_committed_route
    from trusted_router.main import create_app
    from trusted_router.security import lookup_hash_api_key

    store, database, _seeded_key = seeded
    serve_committed_route(monkeypatch, tmp_path, "bytedance/seedance-2.5@byteplus/prepaid")
    _seed_lease(database, admit_floor=None)
    _freeze_gateway_clock(monkeypatch, FIXED_NOW)

    raw_key, key = store.api_keys.create(
        workspace_id=WORKSPACE, name="unreadable-key", creator_user_id="user-lease",
    )
    key_lookup_hash = lookup_hash_api_key(raw_key)
    internal_header = "hdr-unreadable-payload"
    settings = _pilot(
        internal_gateway_token=internal_header,
        rate_limit_ip_per_window=1_000_000_000,
        rate_limit_internal_per_window=1_000_000_000,
    )
    app = create_app(settings, configure_store_arg=False, init_observability=False)
    client = TestClient(app, raise_server_exceptions=False)
    auth_headers = {
        "x-trustedrouter-internal-token": internal_header,
        "x-tr-boot-auth": "kid=boot-lease,sig=x",
    }
    lookup_headers = {"x-trustedrouter-internal-token": internal_header}

    door, _fd_client = _install_door(
        monkeypatch, {**ADMIT_WITH_LEASE, "Envelope": "sealed-chat-orig"},
    )
    chat_body = {
        "api_key_hash": key.hash,
        "model": MODEL,
        "estimated_input_tokens": 100,
        "max_output_tokens": 100,
        "stream": False,
        "route_type": "chat.completions",
        "idempotency_key": "idem-unreadable-chat",
    }
    chat_first = client.post("/internal/gateway/authorize", json=chat_body, headers=auth_headers)
    assert chat_first.status_code == 200, chat_first.text
    chat_data = chat_first.json()["data"]
    chat_auth_id = chat_data["authorization_id"]
    chat_res_id = chat_data["credit_reservation_id"]

    door.answers["/v1/authorize"] = {**ADMIT_WITH_LEASE, "Envelope": "sealed-video-orig"}
    video_body = {
        "api_key_hash": key.hash,
        "model": "bytedance/seedance-2.5",
        "route_type": "videos",
        "estimated_input_tokens": 0,
        "max_tokens": 300_000,
        "video_resolution": "1080p",
        "additional_cost_reservation_microdollars": 0,
        "provider": {"only": ["byteplus"]},
        "idempotency_key": "idem-unreadable-video",
        "request_fingerprint": "a" * 64,
        "region": "us-central1",
    }
    video_first = client.post("/internal/gateway/authorize", json=video_body, headers=auth_headers)
    assert video_first.status_code == 200, video_first.text
    video_data = video_first.json()["data"]
    video_auth_id = video_data["authorization_id"]
    video_res_id = video_data["credit_reservation_id"]

    video_lookup_body = {
        "api_key_lookup_hash": key_lookup_hash,
        "model": "bytedance/seedance-2.5",
        "route_type": "videos",
        "estimated_input_tokens": 0,
        "max_tokens": 300_000,
        "video_resolution": "1080p",
        "additional_cost_reservation_microdollars": 0,
        "provider": {"only": ["byteplus"]},
        "idempotency_key": "idem-unreadable-video",
        "request_fingerprint": "a" * 64,
        "region": "us-central1",
    }

    # Valid controls: all four paths answer 200 and increment no mismatch count.
    door.seen.clear()
    door.answers["/v1/authorize"] = {**ADMIT_WITH_LEASE, "Envelope": "sealed-valid-admit-replay"}
    ok_admit = client.post("/internal/gateway/authorize", json=chat_body, headers=auth_headers)
    assert ok_admit.status_code == 200, ok_admit.text
    assert ok_admit.json()["data"]["idempotent_replay"] is True
    assert [path for path, _ in door.seen] == ["/v1/authorize", "/v1/refund"]
    assert door.seen[1][1]["Envelope"] == "sealed-valid-admit-replay"

    door.seen.clear()
    door.answers["/v1/authorize"] = {"Status": "busy"}
    ok_busy = client.post("/internal/gateway/authorize", json=chat_body, headers=auth_headers)
    assert ok_busy.status_code == 200, ok_busy.text
    assert ok_busy.json()["data"]["idempotent_replay"] is True
    assert [path for path, _ in door.seen] == ["/v1/authorize"]

    door.seen.clear()
    ok_early_video = client.post("/internal/gateway/authorize", json=video_body, headers=auth_headers)
    assert ok_early_video.status_code == 200, ok_early_video.text
    assert ok_early_video.json()["data"]["idempotent_replay"] is True
    assert door.seen == []

    door.seen.clear()
    ok_lookup = client.post(
        "/internal/gateway/video/replay-lookup", json=video_lookup_body, headers=lookup_headers,
    )
    assert ok_lookup.status_code == 200, ok_lookup.text
    assert ok_lookup.json()["data"]["found"] is True
    assert ok_lookup.json()["data"]["authorization"]["authorization_id"] == video_auth_id
    assert door.seen == []
    assert store.leased_replay_reservation_mismatches == 0

    return {
        "store": store,
        "database": database,
        "client": client,
        "door": door,
        "auth_headers": auth_headers,
        "lookup_headers": lookup_headers,
        "chat_body": chat_body,
        "chat_auth_id": chat_auth_id,
        "chat_res_id": chat_res_id,
        "video_body": video_body,
        "video_auth_id": video_auth_id,
        "video_res_id": video_res_id,
        "video_lookup_body": video_lookup_body,
    }


@pytest.mark.parametrize(
    "corrupt_payload",
    [
        lambda _valid: "{}",
        lambda _valid: "null",
        lambda _valid: "{not-valid-json",
        lambda _valid: _DEEPLY_NESTED_JSON_OBJECT,
        lambda _valid: _DEEPLY_NESTED_JSON_ARRAY,
        _pairs_array_payload,
    ],
    ids=[
        "empty_object",
        "json_null",
        "invalid_json",
        "deeply_nested_object",
        "deeply_nested_array",
        "pairs_array",
    ],
)
def test_unreadable_payload_answers_503_across_all_checked_replay_paths(
    seeded: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    corrupt_payload: Any,
) -> None:
    """Through the ASGI app, valid rows answer 200 on admitted replay, busy
    replay, early video replay, and video replay-lookup; once payload is {},
    JSON null, invalid JSON, deeply nested past the decoder recursion limit, or
    a JSON array of valid field-value pairs, all four paths answer 503 with
    Retry-After: 1, increment the mismatch counter, leave reservations
    unsettled, and on admitted replay refund only the retry's fresh hold."""
    env = _setup_checked_replay_asgi(seeded, monkeypatch, tmp_path)
    store = env["store"]
    database = env["database"]
    client = env["client"]
    door = env["door"]
    auth_headers = env["auth_headers"]
    lookup_headers = env["lookup_headers"]
    chat_body = env["chat_body"]
    chat_auth_id = env["chat_auth_id"]
    chat_res_id = env["chat_res_id"]
    video_body = env["video_body"]
    video_auth_id = env["video_auth_id"]
    video_res_id = env["video_res_id"]
    video_lookup_body = env["video_lookup_body"]

    # Corrupt both persisted payloads to the malformed payload under test.
    database.gateway_authorizations[chat_auth_id]["payload"] = corrupt_payload(
        database.gateway_authorizations[chat_auth_id]["payload"]
    )
    database.gateway_authorizations[video_auth_id]["payload"] = corrupt_payload(
        database.gateway_authorizations[video_auth_id]["payload"]
    )
    reserved_before = database.typed[CREDIT_BALANCE_TABLE][(WORKSPACE, 0)]["reserved"]

    # 1. Admitted replay (before commit): 503 Retry-After: 1, fresh retry hold
    # refunded (distinct from sealed-chat-orig), counter +1.
    door.seen.clear()
    retry_envelope = "sealed-bad-admit-replay"
    door.answers["/v1/authorize"] = {**ADMIT_WITH_LEASE, "Envelope": retry_envelope}
    bad_admit = client.post("/internal/gateway/authorize", json=chat_body, headers=auth_headers)
    assert bad_admit.status_code == 503, bad_admit.text
    assert bad_admit.headers.get("Retry-After") == "1"
    assert [path for path, _ in door.seen] == ["/v1/authorize", "/v1/refund"]
    assert door.seen[1][1]["Envelope"] == retry_envelope
    assert door.seen[1][1]["Envelope"] != "sealed-chat-orig"
    assert store.leased_replay_reservation_mismatches == 1
    assert database.typed[CREDIT_BALANCE_TABLE][(WORKSPACE, 0)]["reserved"] == reserved_before
    assert database.reservations[chat_res_id]["settled"] is False
    assert database.gateway_authorizations[chat_auth_id]["settled"] is False

    # 2. Busy replay: 503 Retry-After: 1, no hold taken or refunded, counter +1.
    door.seen.clear()
    door.answers["/v1/authorize"] = {"Status": "busy"}
    bad_busy = client.post("/internal/gateway/authorize", json=chat_body, headers=auth_headers)
    assert bad_busy.status_code == 503, bad_busy.text
    assert bad_busy.headers.get("Retry-After") == "1"
    assert [path for path, _ in door.seen] == ["/v1/authorize"]
    assert store.leased_replay_reservation_mismatches == 2
    assert database.typed[CREDIT_BALANCE_TABLE][(WORKSPACE, 0)]["reserved"] == reserved_before
    assert database.reservations[chat_res_id]["settled"] is False
    assert database.gateway_authorizations[chat_auth_id]["settled"] is False

    # 3. Early video replay: 503 Retry-After: 1, no door call, counter +1.
    door.seen.clear()
    bad_early_video = client.post("/internal/gateway/authorize", json=video_body, headers=auth_headers)
    assert bad_early_video.status_code == 503, bad_early_video.text
    assert bad_early_video.headers.get("Retry-After") == "1"
    assert door.seen == []
    assert store.leased_replay_reservation_mismatches == 3
    assert database.typed[CREDIT_BALANCE_TABLE][(WORKSPACE, 0)]["reserved"] == reserved_before
    assert database.reservations[video_res_id]["settled"] is False
    assert database.gateway_authorizations[video_auth_id]["settled"] is False

    # 4. Video replay lookup: 503 Retry-After: 1, no door call, counter +1.
    door.seen.clear()
    bad_lookup = client.post(
        "/internal/gateway/video/replay-lookup", json=video_lookup_body, headers=lookup_headers,
    )
    assert bad_lookup.status_code == 503, bad_lookup.text
    assert bad_lookup.headers.get("Retry-After") == "1"
    assert door.seen == []
    assert store.leased_replay_reservation_mismatches == 4
    assert database.typed[CREDIT_BALANCE_TABLE][(WORKSPACE, 0)]["reserved"] == reserved_before
    assert database.reservations[video_res_id]["settled"] is False
    assert database.gateway_authorizations[video_auth_id]["settled"] is False


def _payload_with_raw_usage_type(valid_payload: str, raw_usage_type_json: str) -> str:
    """Replace only usage_type in a valid authorization payload with raw JSON,
    preserving every other required field and the reservation binding."""
    decoded = json.loads(valid_payload)
    assert "usage_type" in decoded
    sentinel = "__RAW_USAGE_TYPE_SENTINEL__"
    decoded["usage_type"] = sentinel
    return json.dumps(decoded).replace(json.dumps(sentinel), raw_usage_type_json, 1)


def _nested_json_container(kind: str, depth: int) -> str:
    if kind == "array":
        return "[" * depth + "]" * depth
    return '{"a":' * depth + "1" + "}" * depth


def test_strict_read_rejects_non_string_usage_type_shallow_and_nested(
    seeded: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In strict mode, shallow and deeply nested non-string usage_type values
    are rejected as AuthorizationDataError before construction, while the
    ordinary reader keeps its existing coercion and RecursionError behaviour."""
    store, database, key = seeded
    _seed_lease(database, admit_floor=None)
    _freeze_gateway_clock(monkeypatch, FIXED_NOW)
    _install_door(monkeypatch, {**ADMIT_WITH_LEASE, "Envelope": "sealed-usage-type-direct"})
    first = gateway._authorize_gateway_sync(
        _request(), _body(key.hash, idempotency_key="idem-usage-type-direct"), _pilot(),  # gitleaks:allow (idempotency key literal, not a secret)
    )["data"]
    auth_id = first["authorization_id"]
    orig_res_id = first["credit_reservation_id"]
    valid_payload = database.gateway_authorizations[auth_id]["payload"]

    for raw_value in ("[]", "{}", "null", "123", "true"):
        database.gateway_authorizations[auth_id]["payload"] = _payload_with_raw_usage_type(
            valid_payload, raw_value,
        )
        # Ordinary reader still coerces non-string usage_type to Credits.
        with database.snapshot() as snapshot:
            ordinary = read_gateway_authorization(snapshot, store._param_types, auth_id)
        assert ordinary is not None
        assert ordinary.usage_type is UsageType.CREDITS
        assert ordinary.credit_reservation_id == orig_res_id

        # Strict reader rejects it before GatewayAuthorization construction.
        with database.snapshot() as snapshot:
            with pytest.raises(AuthorizationDataError, match="usage_type must be a string"):
                read_gateway_authorization(
                    snapshot, store._param_types, auth_id, require_reservation_match=True,
                )
        with pytest.raises(AuthorizationDataError, match="usage_type must be a string"):
            store._get_gateway_authorization(auth_id, require_reservation_match=True)

    # Deeply nested array and object that decode in json.loads but overflow
    # str() inside GatewayAuthorization.__post_init__ -> UsageType.coerce.
    for kind in ("array", "object"):
        boundary_payload: str | None = None
        for depth in range(9_998, 9_950, -1):
            candidate = _payload_with_raw_usage_type(
                valid_payload, _nested_json_container(kind, depth),
            )
            try:
                json.loads(candidate)
            except RecursionError:
                continue
            database.gateway_authorizations[auth_id]["payload"] = candidate
            try:
                with database.snapshot() as snapshot:
                    read_gateway_authorization(snapshot, store._param_types, auth_id)
            except RecursionError:
                boundary_payload = candidate
                break
        assert boundary_payload is not None, f"could not locate str() recursion boundary for {kind}"
        database.gateway_authorizations[auth_id]["payload"] = boundary_payload

        with database.snapshot() as snapshot:
            with pytest.raises(AuthorizationDataError, match="usage_type must be a string"):
                read_gateway_authorization(
                    snapshot, store._param_types, auth_id, require_reservation_match=True,
                )
        with pytest.raises(AuthorizationDataError, match="usage_type must be a string"):
            store._get_gateway_authorization(auth_id, require_reservation_match=True)


@pytest.mark.parametrize(
    ("chat_raw_usage_type", "video_raw_usage_type"),
    [
        ("[]", "[]"),
        ("{}", "{}"),
        (_nested_json_container("array", 9_991), _nested_json_container("array", 9_993)),
        (_nested_json_container("object", 9_990), _nested_json_container("object", 9_992)),
    ],
    ids=[
        "shallow_empty_array",
        "shallow_empty_object",
        "nested_array",
        "nested_object",
    ],
)
def test_non_string_usage_type_answers_503_across_all_checked_replay_paths(
    seeded: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    chat_raw_usage_type: str,
    video_raw_usage_type: str,
) -> None:
    """Shallow and deeply nested non-string usage_type values answer 503 with
    Retry-After 1 on admitted replay, busy replay, early video replay, and
    video replay-lookup, counting one mismatch per path."""
    env = _setup_checked_replay_asgi(seeded, monkeypatch, tmp_path)
    store = env["store"]
    database = env["database"]
    client = env["client"]
    door = env["door"]
    auth_headers = env["auth_headers"]
    lookup_headers = env["lookup_headers"]
    chat_body = env["chat_body"]
    chat_auth_id = env["chat_auth_id"]
    chat_res_id = env["chat_res_id"]
    video_body = env["video_body"]
    video_auth_id = env["video_auth_id"]
    video_res_id = env["video_res_id"]
    video_lookup_body = env["video_lookup_body"]

    database.gateway_authorizations[chat_auth_id]["payload"] = _payload_with_raw_usage_type(
        database.gateway_authorizations[chat_auth_id]["payload"],
        chat_raw_usage_type,
    )
    database.gateway_authorizations[video_auth_id]["payload"] = _payload_with_raw_usage_type(
        database.gateway_authorizations[video_auth_id]["payload"],
        video_raw_usage_type,
    )
    reserved_before = database.typed[CREDIT_BALANCE_TABLE][(WORKSPACE, 0)]["reserved"]
    read_errors: list[str] = []
    orig_read = storage_gcp.read_gateway_authorization

    def spy_read(*args: Any, **kwargs: Any) -> Any:
        try:
            return orig_read(*args, **kwargs)
        except AuthorizationDataError as exc:
            read_errors.append(str(exc))
            raise

    monkeypatch.setattr(storage_gcp, "read_gateway_authorization", spy_read)

    # 1. Admitted replay (before commit): 503 Retry-After: 1, fresh retry hold
    # refunded (distinct from sealed-chat-orig), counter +1.
    door.seen.clear()
    retry_envelope = "sealed-bad-usage-type-admit"
    door.answers["/v1/authorize"] = {**ADMIT_WITH_LEASE, "Envelope": retry_envelope}
    bad_admit = client.post("/internal/gateway/authorize", json=chat_body, headers=auth_headers)
    assert bad_admit.status_code == 503, bad_admit.text
    assert bad_admit.headers.get("Retry-After") == "1"
    assert [path for path, _ in door.seen] == ["/v1/authorize", "/v1/refund"]
    assert door.seen[1][1]["Envelope"] == retry_envelope
    assert door.seen[1][1]["Envelope"] != "sealed-chat-orig"
    assert store.leased_replay_reservation_mismatches == 1
    assert database.typed[CREDIT_BALANCE_TABLE][(WORKSPACE, 0)]["reserved"] == reserved_before
    assert database.reservations[chat_res_id]["settled"] is False
    assert database.gateway_authorizations[chat_auth_id]["settled"] is False

    # 2. Busy replay: 503 Retry-After: 1, no hold taken or refunded, counter +1.
    door.seen.clear()
    door.answers["/v1/authorize"] = {"Status": "busy"}
    bad_busy = client.post("/internal/gateway/authorize", json=chat_body, headers=auth_headers)
    assert bad_busy.status_code == 503, bad_busy.text
    assert bad_busy.headers.get("Retry-After") == "1"
    assert [path for path, _ in door.seen] == ["/v1/authorize"]
    assert store.leased_replay_reservation_mismatches == 2
    assert database.typed[CREDIT_BALANCE_TABLE][(WORKSPACE, 0)]["reserved"] == reserved_before
    assert database.reservations[chat_res_id]["settled"] is False
    assert database.gateway_authorizations[chat_auth_id]["settled"] is False

    # 3. Early video replay: 503 Retry-After: 1, no door call, counter +1.
    door.seen.clear()
    bad_early_video = client.post("/internal/gateway/authorize", json=video_body, headers=auth_headers)
    assert bad_early_video.status_code == 503, bad_early_video.text
    assert bad_early_video.headers.get("Retry-After") == "1"
    assert door.seen == []
    assert store.leased_replay_reservation_mismatches == 3
    assert database.typed[CREDIT_BALANCE_TABLE][(WORKSPACE, 0)]["reserved"] == reserved_before
    assert database.reservations[video_res_id]["settled"] is False
    assert database.gateway_authorizations[video_auth_id]["settled"] is False

    # 4. Video replay lookup: 503 Retry-After: 1, no door call, counter +1.
    door.seen.clear()
    bad_lookup = client.post(
        "/internal/gateway/video/replay-lookup", json=video_lookup_body, headers=lookup_headers,
    )
    assert bad_lookup.status_code == 503, bad_lookup.text
    assert bad_lookup.headers.get("Retry-After") == "1"
    assert door.seen == []
    assert store.leased_replay_reservation_mismatches == 4
    assert database.typed[CREDIT_BALANCE_TABLE][(WORKSPACE, 0)]["reserved"] == reserved_before
    assert database.reservations[video_res_id]["settled"] is False
    assert database.gateway_authorizations[video_auth_id]["settled"] is False
    assert len(read_errors) == 4
    # The nested values sit at the JSON decoder's own depth limit. Which side of
    # it they fall on depends on the interpreter and on whether coverage is
    # recorded; the strict read refuses them either way.
    refusals = ["usage_type must be a string"]
    if len(chat_raw_usage_type) > 2:
        refusals.append("payload unreadable")
    assert all(any(refusal in msg for refusal in refusals) for msg in read_errors), read_errors


_GATEWAY_AUTHORIZATION_REQUIRED_FIELDS: tuple[str, ...] = (
    "id",
    "workspace_id",
    "key_hash",
    "model_id",
    "provider",
    "usage_type",
    "estimated_microdollars",
)


def _payload_without_field(valid_payload: str, field_name: str) -> str:
    """Delete one field from an otherwise valid authorization JSON object."""
    decoded = json.loads(valid_payload)
    assert isinstance(decoded, dict) and field_name in decoded
    del decoded[field_name]
    return json.dumps(decoded)


@pytest.mark.parametrize("missing_field", _GATEWAY_AUTHORIZATION_REQUIRED_FIELDS)
def test_missing_required_field_answers_503_and_leaves_ordinary_reader_unchanged(
    seeded: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    missing_field: str,
) -> None:
    """Deleting any single required GatewayAuthorization field from an
    otherwise valid stored authorization causes strict reads to raise
    AuthorizationDataError and all four ASGI replay paths to answer 503 with
    Retry-After: 1 and one mismatch increment each, while ordinary reads keep
    raising TypeError."""
    assert _GATEWAY_AUTHORIZATION_REQUIRED_FIELDS == tuple(
        item.name
        for item in dataclasses.fields(GatewayAuthorization)
        if item.init
        and item.default is dataclasses.MISSING
        and item.default_factory is dataclasses.MISSING
    )

    env = _setup_checked_replay_asgi(seeded, monkeypatch, tmp_path)
    store = env["store"]
    database = env["database"]
    client = env["client"]
    door = env["door"]
    auth_headers = env["auth_headers"]
    lookup_headers = env["lookup_headers"]
    chat_body = env["chat_body"]
    chat_auth_id = env["chat_auth_id"]
    chat_res_id = env["chat_res_id"]
    video_body = env["video_body"]
    video_auth_id = env["video_auth_id"]
    video_res_id = env["video_res_id"]
    video_lookup_body = env["video_lookup_body"]

    database.gateway_authorizations[chat_auth_id]["payload"] = _payload_without_field(
        database.gateway_authorizations[chat_auth_id]["payload"],
        missing_field,
    )
    database.gateway_authorizations[video_auth_id]["payload"] = _payload_without_field(
        database.gateway_authorizations[video_auth_id]["payload"],
        missing_field,
    )

    # Direct strict reads reject the missing required field as AuthorizationDataError.
    with database.snapshot() as snapshot:
        with pytest.raises(AuthorizationDataError, match=rf"missing required fields.*{missing_field}"):
            read_gateway_authorization(
                snapshot, store._param_types, chat_auth_id, require_reservation_match=True,
            )
    with pytest.raises(AuthorizationDataError, match=rf"missing required fields.*{missing_field}"):
        store._get_gateway_authorization(chat_auth_id, require_reservation_match=True)

    # Ordinary reader behaviour stays unchanged (TypeError from dataclass construction).
    with database.snapshot() as snapshot:
        with pytest.raises(TypeError) as direct_ordinary:
            read_gateway_authorization(snapshot, store._param_types, chat_auth_id)
    assert not isinstance(direct_ordinary.value, AuthorizationDataError)
    with pytest.raises(TypeError) as store_ordinary:
        store.get_gateway_authorization(chat_auth_id)
    assert not isinstance(store_ordinary.value, AuthorizationDataError)

    reserved_before = database.typed[CREDIT_BALANCE_TABLE][(WORKSPACE, 0)]["reserved"]

    # 1. Admitted replay (before commit): 503 Retry-After: 1, fresh retry hold
    # refunded (distinct from sealed-chat-orig), counter +1.
    door.seen.clear()
    retry_envelope = f"sealed-missing-{missing_field}"
    door.answers["/v1/authorize"] = {**ADMIT_WITH_LEASE, "Envelope": retry_envelope}
    bad_admit = client.post("/internal/gateway/authorize", json=chat_body, headers=auth_headers)
    assert bad_admit.status_code == 503, bad_admit.text
    assert bad_admit.headers.get("Retry-After") == "1"
    assert [path for path, _ in door.seen] == ["/v1/authorize", "/v1/refund"]
    assert door.seen[1][1]["Envelope"] == retry_envelope
    assert door.seen[1][1]["Envelope"] != "sealed-chat-orig"
    assert store.leased_replay_reservation_mismatches == 1
    assert database.typed[CREDIT_BALANCE_TABLE][(WORKSPACE, 0)]["reserved"] == reserved_before
    assert database.reservations[chat_res_id]["settled"] is False
    assert database.gateway_authorizations[chat_auth_id]["settled"] is False

    # 2. Busy replay: 503 Retry-After: 1, no hold taken or refunded, counter +1.
    door.seen.clear()
    door.answers["/v1/authorize"] = {"Status": "busy"}
    bad_busy = client.post("/internal/gateway/authorize", json=chat_body, headers=auth_headers)
    assert bad_busy.status_code == 503, bad_busy.text
    assert bad_busy.headers.get("Retry-After") == "1"
    assert [path for path, _ in door.seen] == ["/v1/authorize"]
    assert store.leased_replay_reservation_mismatches == 2
    assert database.typed[CREDIT_BALANCE_TABLE][(WORKSPACE, 0)]["reserved"] == reserved_before
    assert database.reservations[chat_res_id]["settled"] is False
    assert database.gateway_authorizations[chat_auth_id]["settled"] is False

    # 3. Early video replay: 503 Retry-After: 1, no door call, counter +1.
    door.seen.clear()
    bad_early_video = client.post("/internal/gateway/authorize", json=video_body, headers=auth_headers)
    assert bad_early_video.status_code == 503, bad_early_video.text
    assert bad_early_video.headers.get("Retry-After") == "1"
    assert door.seen == []
    assert store.leased_replay_reservation_mismatches == 3
    assert database.typed[CREDIT_BALANCE_TABLE][(WORKSPACE, 0)]["reserved"] == reserved_before
    assert database.reservations[video_res_id]["settled"] is False
    assert database.gateway_authorizations[video_auth_id]["settled"] is False

    # 4. Video replay lookup: 503 Retry-After: 1, no door call, counter +1.
    door.seen.clear()
    bad_lookup = client.post(
        "/internal/gateway/video/replay-lookup", json=video_lookup_body, headers=lookup_headers,
    )
    assert bad_lookup.status_code == 503, bad_lookup.text
    assert bad_lookup.headers.get("Retry-After") == "1"
    assert door.seen == []
    assert store.leased_replay_reservation_mismatches == 4
    assert database.typed[CREDIT_BALANCE_TABLE][(WORKSPACE, 0)]["reserved"] == reserved_before
    assert database.reservations[video_res_id]["settled"] is False
    assert database.gateway_authorizations[video_auth_id]["settled"] is False


def test_strict_read_rejects_payload_id_mismatch_across_all_replay_paths(
    seeded: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Changing only payload['id'] while leaving the typed primary key and
    both typed and payload reservation IDs intact causes strict reads to raise
    AuthorizationDataError and all four ASGI replay paths to answer 503 with
    Retry-After: 1 and one mismatch increment each (refunding only the retry's
    fresh hold on admitted replay), while ordinary reads stay unchanged."""
    env = _setup_checked_replay_asgi(seeded, monkeypatch, tmp_path)
    store = env["store"]
    database = env["database"]
    client = env["client"]
    door = env["door"]
    auth_headers = env["auth_headers"]
    lookup_headers = env["lookup_headers"]
    chat_body = env["chat_body"]
    chat_auth_id = env["chat_auth_id"]
    chat_res_id = env["chat_res_id"]
    video_body = env["video_body"]
    video_auth_id = env["video_auth_id"]
    video_res_id = env["video_res_id"]
    video_lookup_body = env["video_lookup_body"]

    def _with_payload_id(valid_payload: str, new_id: Any) -> str:
        decoded = json.loads(valid_payload)
        decoded["id"] = new_id
        return json.dumps(decoded)

    orig_chat_payload = database.gateway_authorizations[chat_auth_id]["payload"]
    for bad_id in ("gwa-foreign-id", None, 123, []):
        database.gateway_authorizations[chat_auth_id]["payload"] = _with_payload_id(
            orig_chat_payload, bad_id,
        )
        with database.snapshot() as snapshot:
            with pytest.raises(AuthorizationDataError, match="authorization_id disagrees with payload id"):
                read_gateway_authorization(
                    snapshot, store._param_types, chat_auth_id, require_reservation_match=True,
                )
        with pytest.raises(AuthorizationDataError, match="authorization_id disagrees with payload id"):
            store._get_gateway_authorization(chat_auth_id, require_reservation_match=True)

    foreign_id = "gwa-foreign-id"
    database.gateway_authorizations[chat_auth_id]["payload"] = _with_payload_id(
        orig_chat_payload, foreign_id,
    )
    database.gateway_authorizations[video_auth_id]["payload"] = _with_payload_id(
        database.gateway_authorizations[video_auth_id]["payload"], foreign_id,
    )
    # Typed primary keys and reservation IDs remain intact.
    assert database.gateway_authorizations[chat_auth_id]["reservation_id"] == chat_res_id
    assert json.loads(database.gateway_authorizations[chat_auth_id]["payload"])["credit_reservation_id"] == chat_res_id
    assert database.gateway_authorizations[video_auth_id]["reservation_id"] == video_res_id
    assert json.loads(database.gateway_authorizations[video_auth_id]["payload"])["credit_reservation_id"] == video_res_id

    # Ordinary reads remain unaffected.
    with database.snapshot() as snapshot:
        ordinary = read_gateway_authorization(snapshot, store._param_types, chat_auth_id)
    assert ordinary is not None and ordinary.id == foreign_id and ordinary.credit_reservation_id == chat_res_id

    reserved_before = database.typed[CREDIT_BALANCE_TABLE][(WORKSPACE, 0)]["reserved"]

    # 1. Admitted replay: 503 Retry-After: 1, retry's fresh hold refunded, counter +1.
    door.seen.clear()
    retry_envelope = "sealed-foreign-id-admit"
    door.answers["/v1/authorize"] = {**ADMIT_WITH_LEASE, "Envelope": retry_envelope}
    bad_admit = client.post("/internal/gateway/authorize", json=chat_body, headers=auth_headers)
    assert bad_admit.status_code == 503, bad_admit.text
    assert bad_admit.headers.get("Retry-After") == "1"
    assert [path for path, _ in door.seen] == ["/v1/authorize", "/v1/refund"]
    assert door.seen[1][1]["Envelope"] == retry_envelope
    assert door.seen[1][1]["Envelope"] != "sealed-chat-orig"
    assert store.leased_replay_reservation_mismatches == 1
    assert database.typed[CREDIT_BALANCE_TABLE][(WORKSPACE, 0)]["reserved"] == reserved_before
    assert database.reservations[chat_res_id]["settled"] is False
    assert database.gateway_authorizations[chat_auth_id]["settled"] is False

    # 2. Busy replay: 503 Retry-After: 1, no hold taken or refunded, counter +1.
    door.seen.clear()
    door.answers["/v1/authorize"] = {"Status": "busy"}
    bad_busy = client.post("/internal/gateway/authorize", json=chat_body, headers=auth_headers)
    assert bad_busy.status_code == 503, bad_busy.text
    assert bad_busy.headers.get("Retry-After") == "1"
    assert [path for path, _ in door.seen] == ["/v1/authorize"]
    assert store.leased_replay_reservation_mismatches == 2
    assert database.typed[CREDIT_BALANCE_TABLE][(WORKSPACE, 0)]["reserved"] == reserved_before
    assert database.reservations[chat_res_id]["settled"] is False
    assert database.gateway_authorizations[chat_auth_id]["settled"] is False

    # 3. Early video replay: 503 Retry-After: 1, no door call, counter +1.
    door.seen.clear()
    bad_early_video = client.post("/internal/gateway/authorize", json=video_body, headers=auth_headers)
    assert bad_early_video.status_code == 503, bad_early_video.text
    assert bad_early_video.headers.get("Retry-After") == "1"
    assert door.seen == []
    assert store.leased_replay_reservation_mismatches == 3
    assert database.typed[CREDIT_BALANCE_TABLE][(WORKSPACE, 0)]["reserved"] == reserved_before
    assert database.reservations[video_res_id]["settled"] is False
    assert database.gateway_authorizations[video_auth_id]["settled"] is False

    # 4. Video replay lookup: 503 Retry-After: 1, no door call, counter +1.
    door.seen.clear()
    bad_lookup = client.post(
        "/internal/gateway/video/replay-lookup", json=video_lookup_body, headers=lookup_headers,
    )
    assert bad_lookup.status_code == 503, bad_lookup.text
    assert bad_lookup.headers.get("Retry-After") == "1"
    assert door.seen == []
    assert store.leased_replay_reservation_mismatches == 4
    assert database.typed[CREDIT_BALANCE_TABLE][(WORKSPACE, 0)]["reserved"] == reserved_before
    assert database.reservations[video_res_id]["settled"] is False
    assert database.gateway_authorizations[video_auth_id]["settled"] is False


@pytest.mark.parametrize(
    "outcome_kind",
    ["lost_answer_own_rows", "unknown", "permission_denied", "deadline_exceeded"],
)
def test_sdk_own_row_rejects_payload_id_mismatch_after_lost_commit_answer(
    seeded: Any,
    monkeypatch: pytest.MonkeyPatch,
    outcome_kind: str,
) -> None:
    """After a lost commit answer where our row applied, changing only
    payload['id'] while leaving the typed key and both reservation IDs intact
    must prevent own_row() from accepting the row: answer 503 Retry-After 1
    with the hold kept and AuthorizationDataError as the cause."""
    store, database, key = seeded
    _seed_lease(database, admit_floor=None)
    _freeze_gateway_clock(monkeypatch, FIXED_NOW)
    sdk_db = _attach_sdk_runner(store, database, monkeypatch)
    door, _client = _install_door(
        monkeypatch, {**ADMIT_WITH_LEASE, "Envelope": f"sealed-own-foreign-id-{outcome_kind}"},
    )
    typed_reads = _record_typed_auth_reads(monkeypatch)
    commit_errors: dict[str, Exception] = {
        "lost_answer_own_rows": Aborted("lost commit answer"),
        "unknown": Unknown("commit outcome unknown"),
        "permission_denied": PermissionDenied("commit permission denied"),
        "deadline_exceeded": DeadlineExceeded("commit deadline"),
    }

    def commit_swap_payload_id_then_fail(staged: _FakeTransaction) -> None:
        assert database._try_commit(staged)
        for row in database.gateway_authorizations.values():
            decoded = json.loads(row["payload"])
            decoded["id"] = "gwa-foreign-id"
            row["payload"] = json.dumps(decoded)
            row["settled"] = False
        raise commit_errors[outcome_kind]

    sdk_db.commit_actions.append(commit_swap_payload_id_then_fail)
    idem_key = f"idem-own-foreign-id-{outcome_kind}"
    with pytest.raises(HTTPException) as caught:
        gateway._authorize_gateway_sync(
            _request(), _body(key.hash, idempotency_key=idem_key), _pilot(),
        )
    assert caught.value.status_code == 503
    assert (caught.value.headers or {}).get("Retry-After") == "1"
    if outcome_kind == "lost_answer_own_rows":
        assert sdk_db.calls == ["read", "batch_dml", "commit", "read", "batch_dml", "rollback"]
        assert sdk_db.batch_codes == [code_pb2.OK, code_pb2.ALREADY_EXISTS]
    else:
        assert sdk_db.calls == ["read", "batch_dml", "commit"]
        assert sdk_db.batch_codes == [code_pb2.OK]
    assert [path for path, _ in door.seen] == ["/v1/authorize"]
    assert len(database.gateway_authorizations) == 1
    row_id = next(iter(database.gateway_authorizations))
    assert row_id != "gwa-foreign-id"
    row = database.gateway_authorizations[row_id]
    scope = _gateway_authorization_idempotency_index_id(WORKSPACE, key.hash, idem_key)
    res_id = database.reservation_idemp[scope]
    assert row["reservation_id"] == res_id
    assert json.loads(row["payload"])["credit_reservation_id"] == res_id
    assert json.loads(row["payload"])["id"] == "gwa-foreign-id"
    assert typed_reads == [(row_id, True)]
    unknown = caught.value.__cause__
    assert isinstance(unknown, LeasedOutcomeUnknown)
    assert unknown.reason == "insert_outcome_unknown"
    assert unknown.commit_could_be_sent is True
    assert isinstance(unknown.__cause__, AuthorizationDataError)
    assert "authorization_id disagrees with payload id" in str(unknown.__cause__)
    assert store.leased_replay_reservation_mismatches == 0


@pytest.mark.parametrize(
    "helper_name",
    ["merge_authorization_typed_columns", "_authorization_from_payload"],
    ids=["merge_helper", "payload_constructor"],
)
@pytest.mark.parametrize(
    "exc_type",
    [TypeError, ValueError],
    ids=["type_error", "value_error"],
)
def test_merge_helper_defects_answer_500_across_all_checked_replay_paths(
    seeded: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    helper_name: str,
    exc_type: type[Exception],
) -> None:
    """An injected TypeError or ValueError inside merge_authorization_typed_columns
    or _authorization_from_payload on valid persisted rows answers 500 on all
    four checked replay paths with no mismatch count, and the admitted path
    refunds its fresh lease hold."""
    env = _setup_checked_replay_asgi(seeded, monkeypatch, tmp_path)
    store = env["store"]
    database = env["database"]
    client = env["client"]
    door = env["door"]
    auth_headers = env["auth_headers"]
    lookup_headers = env["lookup_headers"]
    chat_body = env["chat_body"]
    chat_auth_id = env["chat_auth_id"]
    chat_res_id = env["chat_res_id"]
    video_body = env["video_body"]
    video_auth_id = env["video_auth_id"]
    video_res_id = env["video_res_id"]
    video_lookup_body = env["video_lookup_body"]

    def _broken_helper(*_args: Any, **_kwargs: Any) -> Any:
        raise exc_type(f"injected {helper_name} defect")

    monkeypatch.setattr(storage_gcp_request_records, helper_name, _broken_helper)
    reserved_before = database.typed[CREDIT_BALANCE_TABLE][(WORKSPACE, 0)]["reserved"]

    # 1. Admitted replay: 500, no Retry-After, fresh hold refunded, counter unchanged.
    door.seen.clear()
    caplog.clear()
    door.answers["/v1/authorize"] = {**ADMIT_WITH_LEASE, "Envelope": "sealed-merge-defect-admit"}
    with caplog.at_level("ERROR", logger="trusted_router.routes.internal.gateway"):
        admit_resp = client.post("/internal/gateway/authorize", json=chat_body, headers=auth_headers)
    assert admit_resp.status_code == 500, admit_resp.text
    assert "Retry-After" not in admit_resp.headers
    assert [path for path, _ in door.seen] == ["/v1/authorize", "/v1/refund"]
    assert door.seen[1][1]["Envelope"] == "sealed-merge-defect-admit"
    assert store.leased_replay_reservation_mismatches == 0
    assert not any("fastpath pilot hold kept" in rec.getMessage() for rec in caplog.records)
    assert database.typed[CREDIT_BALANCE_TABLE][(WORKSPACE, 0)]["reserved"] == reserved_before
    assert database.reservations[chat_res_id]["settled"] is False
    assert database.gateway_authorizations[chat_auth_id]["settled"] is False

    # 2. Busy replay: 500, no Retry-After, counter unchanged.
    door.seen.clear()
    door.answers["/v1/authorize"] = {"Status": "busy"}
    busy_resp = client.post("/internal/gateway/authorize", json=chat_body, headers=auth_headers)
    assert busy_resp.status_code == 500, busy_resp.text
    assert "Retry-After" not in busy_resp.headers
    assert [path for path, _ in door.seen] == ["/v1/authorize"]
    assert store.leased_replay_reservation_mismatches == 0
    assert database.typed[CREDIT_BALANCE_TABLE][(WORKSPACE, 0)]["reserved"] == reserved_before
    assert database.reservations[chat_res_id]["settled"] is False
    assert database.gateway_authorizations[chat_auth_id]["settled"] is False

    # 3. Early video replay: 500, no Retry-After, no door call, counter unchanged.
    door.seen.clear()
    early_video_resp = client.post("/internal/gateway/authorize", json=video_body, headers=auth_headers)
    assert early_video_resp.status_code == 500, early_video_resp.text
    assert "Retry-After" not in early_video_resp.headers
    assert door.seen == []
    assert store.leased_replay_reservation_mismatches == 0
    assert database.typed[CREDIT_BALANCE_TABLE][(WORKSPACE, 0)]["reserved"] == reserved_before
    assert database.reservations[video_res_id]["settled"] is False
    assert database.gateway_authorizations[video_auth_id]["settled"] is False

    # 4. Video replay lookup: 500, no Retry-After, no door call, counter unchanged.
    door.seen.clear()
    lookup_resp = client.post(
        "/internal/gateway/video/replay-lookup", json=video_lookup_body, headers=lookup_headers,
    )
    assert lookup_resp.status_code == 500, lookup_resp.text
    assert "Retry-After" not in lookup_resp.headers
    assert door.seen == []
    assert store.leased_replay_reservation_mismatches == 0
    assert database.typed[CREDIT_BALANCE_TABLE][(WORKSPACE, 0)]["reserved"] == reserved_before
    assert database.reservations[video_res_id]["settled"] is False
    assert database.gateway_authorizations[video_auth_id]["settled"] is False


def test_leased_writer_with_lease_id_persists_production_idempotency_scope_and_replays(
    seeded: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, database, key = seeded
    _seed_lease(database, admit_floor=None)
    _freeze_gateway_clock(monkeypatch, FIXED_NOW)
    _attach_sdk_runner(store, database, monkeypatch)
    door, _client = _install_door(monkeypatch, {**ADMIT_WITH_LEASE, "Envelope": "sealed-idem-1"})
    idem_key = "idem-leased-prod-scope"
    expected_scope = _gateway_authorization_idempotency_index_id(WORKSPACE, key.hash, idem_key)

    first = gateway._authorize_gateway_sync(
        _request(), _body(key.hash, idempotency_key=idem_key), _pilot(),
    )["data"]
    auth_id = first["authorization_id"]
    auth_row = database.gateway_authorizations[auth_id]
    assert auth_row["lease_id"] == LEASE_ID
    assert expected_scope in database.reservation_idemp
    res_id = database.reservation_idemp[expected_scope]
    assert database.reservations[res_id]["idempotency_scope"] == expected_scope
    assert database.reservations[res_id]["authorization_id"] == auth_id
    assert auth_row["reservation_id"] == res_id
    assert json.loads(auth_row["payload"])["credit_reservation_id"] == res_id
    assert first["credit_reservation_id"] == res_id

    # A replay with the same idempotency key finds the persisted scope, returns
    # the original authorization, writes no second row, and refunds only the
    # replay's fresh hold.
    door.answers["/v1/authorize"] = {**ADMIT_WITH_LEASE, "Envelope": "sealed-idem-2"}
    again = gateway._authorize_gateway_sync(
        _request(), _body(key.hash, idempotency_key=idem_key), _pilot(),
    )["data"]
    assert again["authorization_id"] == auth_id
    assert again.get("idempotent_replay") is True
    assert len(database.gateway_authorizations) == 1
    assert len(database.reservations) == 1
    assert [path for path, _ in door.seen] == ["/v1/authorize", "/v1/authorize", "/v1/refund"]
    assert door.seen[2][1]["Envelope"] == "sealed-idem-2"

    # A different request body under the same idempotency key conflicts (409)
    # and refunds the conflicting attempt's hold.
    door.answers["/v1/authorize"] = {**ADMIT_WITH_LEASE, "Envelope": "sealed-idem-3"}
    with pytest.raises(HTTPException) as conflict:
        gateway._authorize_gateway_sync(
            _request(),
            _body(key.hash, idempotency_key=idem_key, estimated_input_tokens=200),
            _pilot(),
        )
    assert conflict.value.status_code == 409
    assert [path for path, _ in door.seen] == [
        "/v1/authorize", "/v1/authorize", "/v1/refund", "/v1/authorize", "/v1/refund",
    ]
    assert door.seen[4][1]["Envelope"] == "sealed-idem-3"


# --- Unleased authorize_atomic and caller-error guard ---


def test_authorize_gateway_typed_rejects_lease_id_without_envelope(seeded: Any) -> None:
    store, database, key = seeded
    _seed_lease(database, admit_floor=None)
    with pytest.raises(ValueError, match="fastpath_lease_id requires fastpath_envelope"):
        store.authorize_gateway_typed(
            workspace_id=WORKSPACE,
            key_hash=key.hash,
            authorization_id="auth-lease-no-envelope",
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
            created_at=FIXED_NOW,
            fastpath_envelope=None,
            fastpath_end_of_life=None,
            fastpath_lease_id=LEASE_ID,
        )
    assert database.gateway_authorizations == {}
    assert database.reservations == {}
    assert database.typed[CREDIT_BALANCE_TABLE][(WORKSPACE, 0)]["reserved"] == 0


def test_authorize_atomic_writes_null_lease_id_and_exact_todays_sql_trace(
    seeded: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, database, key = seeded
    trace = _record_tx_trace(monkeypatch)

    res = authorize_atomic(
        database,
        store._param_types,
        workspace_id=WORKSPACE,
        key_hash=key.hash,
        estimate=1_000,
        has_credit_candidate=True,
        reservation_usage_type="Credits",
        idempotency_scope=None,
        idempotency_fingerprint=None,
        expires_at=EXPIRES_AT,
        created_at=FIXED_NOW,
        build_authorization=_build_auth(WORKSPACE, key.hash),
        request_record_write_mode="typed",
        skip_key_limit=True,
        authorization_id="auth-atomic-no-lease",
    )
    assert res["outcome"] == AuthorizeOutcome.ACCEPTED
    assert database.gateway_authorizations["auth-atomic-no-lease"].get("lease_id") is None
    stored = store.get_gateway_authorization("auth-atomic-no-lease")
    assert stored is not None
    assert stored.fastpath_envelope is None
    assert stored.fastpath_end_of_life is None
    assert not any("tr_lease" in str(entry) for entry in trace)
    batches = [entry[2] for entry in trace if entry[0] == "batch_update"]
    assert len(batches) == 1
    assert len(batches[0]) == 3  # credit UPDATE, reservation INSERT, authorization INSERT
    auth_sql, auth_param_keys = batches[0][2]
    assert auth_sql == _INSERT_GATEWAY_AUTHORIZATION_SQL
    assert "lease_id" not in auth_param_keys


def test_fastpath_deploy_runbook_enforces_lease_id_rollback_floor_and_reaper_order() -> None:
    """Every rollback section in docs/runbooks/fastpath-deploy.md naming an
    older release must carry the 6cca24c2e floor once lease_id has been
    written, and the runbook must state that the later reaper release and the
    mark's writers go back before any Go rollback."""
    root = Path(__file__).resolve().parents[1]
    deploy = (root / "docs" / "runbooks" / "fastpath-deploy.md").read_text(encoding="utf-8")

    def section(heading: str) -> str:
        start = deploy.index(heading)
        rest = deploy[start + len(heading):]
        end = rest.find("\n## ")
        return deploy[start : start + len(heading) + end] if end != -1 else deploy[start:]

    pinned = section("## Taking a pinned release")
    assert "6cca24c2e" in pinned
    assert "never\npin any node below `6cca24c2e`" in pinned or "never pin any node below `6cca24c2e`" in " ".join(pinned.split())
    assert "reaper" in pinned and "before rolling back any Go release" in " ".join(pinned.split())

    hedge = section("## The settle log's hedge")
    assert "ffb606338" in hedge and "6cca24c2e" in hedge
    assert "never pin `ffb606338`" in " ".join(hedge.split())

    cache_wait = section("## The decide cache's wait")
    assert "#2903" in cache_wait and "6cca24c2e" in cache_wait
    assert "never pin a release before #2903" in " ".join(cache_wait.split())

    publish_wait = section("## The front door's publish wait and its minute line")
    assert "6cca24c2e" in publish_wait

    holds_rollback = deploy[deploy.index("### Rolling back below PR 4"):deploy.index("## Writing `lease_id`")]
    assert "6cca24c2e" in holds_rollback
    assert "never pin any Go node below the retirement guard release (`6cca24c2e`)" in " ".join(holds_rollback.split())

    lease_order = section("## Writing `lease_id` on leased rows: the release order")
    lease_flat = " ".join(lease_order.split())
    assert "never pin any Go node below `6cca24c2e`" in lease_flat
    assert "Immediate rollback of this writer release" in lease_flat
    assert "Later step 4 rollback sequence" in lease_flat

    # Immediate rollback subsection: must name 6cca24c2e as the rollback target
    # (never ffb606338) and require repeating the wait and final backfill on
    # roll-forward.
    immediate_start = lease_flat.index("Immediate rollback of this writer release")
    later_start = lease_flat.index("Later step 4 rollback sequence")
    assert immediate_start < later_start
    immediate = lease_flat[immediate_start:later_start]
    assert "rolling Go back to the guard release `6cca24c2e`" in immediate
    assert "ffb606338" not in immediate
    assert "repeats the wait for old writers and the final backfill" in immediate

    # Later step 4 rollback sequence subsection: reaper/mark writers first,
    # then router heartbeat senders before Go writers, no rollback to
    # 6cca24c2e once full-heartbeat records exist, and roll-forward repeats
    # the wait for old writers, the final backfill, and the older-stream wait
    # before the reaper changes.
    later = lease_flat[later_start:]
    assert "roll back the reaper and the mark's writers on the router" in later
    assert "before any Go rollback" in later
    assert "roll back the router's heartbeat senders before their Go writers" in later
    assert "keeping readers that accept the newer records" in later
    assert "do not roll Go back to `6cca24c2e` once newer full-heartbeat records exist" in later
    assert "DisallowUnknownFields" in later
    assert "fastpath/internal/record/record.go" in later
    assert "repeats the wait for old writers and the final backfill" in later
    assert "repeats the wait for older streams" in later
    assert "before the reaper changes" in later
    assert later.index("roll back the reaper and the mark's writers") < later.index(
        "roll back the router's heartbeat senders before their Go writers"
    )
    assert later.index("roll back the router's heartbeat senders before their Go writers") < later.index(
        "do not roll Go back to `6cca24c2e`"
    )
    assert later.index("repeats the wait for old writers and the final backfill") < later.index(
        "before the reaper changes"
    )
    assert later.index("repeats the wait for older streams") < later.index("before the reaper changes")
