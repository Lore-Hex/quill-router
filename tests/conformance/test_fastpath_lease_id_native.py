"""Native Spanner emulator coverage for lease_id persistence and tr_lease
admission guards on Python's leased admission path
(docs/design/fast-admission-terminals.md section 4.1)."""

from __future__ import annotations

import base64
import datetime as dt
import json
from collections.abc import Iterator
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import pytest
from fastapi import HTTPException, Request
from google.api_core.datetime_helpers import DatetimeWithNanoseconds
from google.cloud.spanner_v1 import KeySet
from google.cloud.spanner_v1 import param_types as pt
from google.cloud.spanner_v1.transaction import Transaction

from tests.conformance.spanner_emulator import emulator_store
from tests.test_fastpath_frontdoor import _Door, _transport
from trusted_router.config import Settings
from trusted_router.routes.internal import gateway
from trusted_router.schemas import GatewayAuthorizeRequest
from trusted_router.services import fastpath_frontdoor as fd
from trusted_router.storage import _STORE_PROXY, configure_store
from trusted_router.storage_errors import LeasedOutcomeUnknown
from trusted_router.storage_gcp_authorize import AuthorizeOutcome, authorize_atomic
from trusted_router.storage_gcp_request_records import (
    _INSERT_GATEWAY_AUTHORIZATION_SQL,
    _INSERT_GATEWAY_AUTHORIZATION_WITH_LEASE_SQL,
    _SELECT_LEASE_ADMIT_GUARD_SQL,
    AuthorizationDataError,
    _timestamp_ns,
)
from trusted_router.storage_models import CreditAccount, GatewayAuthorization, Workspace
from trusted_router.types import UsageType

pytestmark = pytest.mark.xdist_group("conformance-spanner-emulator")

MODEL = "anthropic/claude-haiku-4.5"
FIXED_NOW = dt.datetime(2026, 10, 19, 2, 0, 0, 123456, tzinfo=dt.UTC)
EXPIRES_AT = FIXED_NOW + dt.timedelta(hours=2)


def _new_lease_id() -> str:
    return base64.urlsafe_b64encode(uuid4().bytes).decode("ascii").rstrip("=")


@pytest.fixture(params=["spanner-emulator"], ids=lambda backend: f"backend={backend}")
def native_store(request: pytest.FixtureRequest, native_emulator_resources: Any) -> Iterator[Any]:
    assert request.param == "spanner-emulator"
    _, instance_id = native_emulator_resources
    prev = _STORE_PROXY.target
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        configure_store(store)
        try:
            yield store
        finally:
            if prev is not None:
                configure_store(prev)


def _seed_workspace(store: Any) -> tuple[str, Any]:
    ws_id = "ws-nat-" + uuid4().hex[:12]
    workspace = Workspace(id=ws_id, name="NativeLease", owner_user_id="user-" + uuid4().hex[:8])
    store._write_entity("workspace", workspace.id, workspace)
    store._write_entity("credit", workspace.id, CreditAccount(workspace_id=workspace.id))
    with store._database.batch() as batch:
        batch.insert(
            "tr_credit_balance",
            columns=("workspace_id", "shard", "total_credits", "total_usage", "reserved"),
            values=[(workspace.id, 0, 50_000_000, 0, 0)],
        )
    _raw, key = store.api_keys.create(
        workspace_id=workspace.id, name="native-key", creator_user_id=workspace.owner_user_id,
    )
    return ws_id, key


def _seed_lease(
    database: Any,
    *,
    workspace_id: str,
    lease_id: str,
    retire_at: dt.datetime | None = None,
    admit_floor: dt.datetime | None = None,
) -> None:
    cols = [
        "workspace_id", "lease_id", "region", "workspace_shard", "owner_node",
        "owner_epoch", "state", "granted", "allocation", "expiry", "key_status_version",
    ]
    expiry = retire_at if retire_at is not None else FIXED_NOW + dt.timedelta(hours=1)
    vals: list[Any] = [
        workspace_id, lease_id, "us-central1", 0, "node-1",
        1, "closed" if retire_at is not None else "open", 100, 100,
        expiry, 1,
    ]
    if retire_at is not None:
        cols.extend(["fence_time", "drained_by", "closed_at", "close_kind", "retire_at"])
        vals.extend([retire_at, "auditor", retire_at, "auditor", retire_at])
    if admit_floor is not None:
        cols.append("admit_floor")
        vals.append(admit_floor)
    with database.batch() as batch:
        batch.insert_or_update("tr_lease", columns=tuple(cols), values=[tuple(vals)])


def _read_auth_lease_id(database: Any, authorization_id: str) -> tuple[bool, str | None]:
    with database.snapshot() as snapshot:
        rows = list(snapshot.execute_sql(
            "SELECT lease_id FROM tr_gateway_authorization WHERE authorization_id=@aid",
            params={"aid": authorization_id},
            param_types={"aid": pt.STRING},
        ))
    if not rows:
        return False, None
    return True, rows[0][0]


def _read_auth_created_at(database: Any, authorization_id: str) -> Any:
    with database.snapshot() as snapshot:
        rows = list(snapshot.execute_sql(
            "SELECT created_at FROM tr_gateway_authorization WHERE authorization_id=@aid",
            params={"aid": authorization_id},
            param_types={"aid": pt.STRING},
        ))
    assert len(rows) == 1
    return rows[0][0]


def _read_auth_reservation_binding(database: Any, authorization_id: str) -> tuple[str | None, str | None]:
    with database.snapshot() as snapshot:
        rows = list(snapshot.execute_sql(
            "SELECT reservation_id, payload FROM tr_gateway_authorization WHERE authorization_id=@aid",
            params={"aid": authorization_id},
            param_types={"aid": pt.STRING},
        ))
    assert len(rows) == 1
    typed_res_id, payload = rows[0]
    payload_res_id = json.loads(payload).get("credit_reservation_id") if payload else None
    return (str(typed_res_id) if typed_res_id is not None else None, payload_res_id)


def _read_scope_reservation_id(database: Any, idempotency_scope: str) -> tuple[str, str]:
    with database.snapshot() as snapshot:
        rows = list(snapshot.execute_sql(
            "SELECT reservation_id, authorization_id FROM tr_reservation WHERE idempotency_scope=@scope",
            params={"scope": idempotency_scope},
            param_types={"scope": pt.STRING},
        ))
    assert len(rows) == 1
    return str(rows[0][0]), str(rows[0][1])


def _index_open_auths_for_lease(database: Any, lease_id: str) -> list[str]:
    with database.snapshot() as snapshot:
        rows = list(snapshot.execute_sql(
            "SELECT authorization_id FROM tr_gateway_authorization"
            "@{FORCE_INDEX=tr_gateway_authorization_by_lease} "
            "WHERE lease_id=@lid AND settled=false",
            params={"lid": lease_id},
            param_types={"lid": pt.STRING},
        ))
    return [str(row[0]) for row in rows]


def _reservation_count(database: Any, workspace_id: str) -> int:
    with database.snapshot() as snapshot:
        rows = list(snapshot.execute_sql(
            "SELECT COUNT(*) FROM tr_reservation WHERE workspace_id=@ws",
            params={"ws": workspace_id},
            param_types={"ws": pt.STRING},
        ))
    return int(rows[0][0])


def _credit_reserved(database: Any, workspace_id: str) -> int:
    with database.snapshot() as snapshot:
        rows = list(snapshot.execute_sql(
            "SELECT reserved FROM tr_credit_balance WHERE workspace_id=@ws AND shard=0",
            params={"ws": workspace_id},
            param_types={"ws": pt.STRING},
        ))
    return int(rows[0][0])


def _pilot(workspace_id: str, **overrides: Any) -> Settings:
    options: dict[str, Any] = {
        "environment": "test",
        "service_surface": "internal",
        "fastpath_pilot_enabled": True,
        "fastpath_pilot_workspaces": workspace_id,
        "settle_outbox_enabled": True,
    }
    options.update(overrides)
    return Settings(**options)


def _request() -> Request:
    return Request({
        "type": "http",
        "method": "POST",
        "path": "/",
        "headers": [(b"x-tr-boot-auth", b"kid=boot-native,sig=x")],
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


def _spy_tx_trace() -> tuple[list[tuple[Any, ...]], Any]:
    trace: list[tuple[Any, ...]] = []
    orig_sql = Transaction.execute_sql
    orig_batch = Transaction.batch_update

    def rec_sql(self: Any, sql: str, *args: Any, **kwargs: Any) -> Any:
        trace.append(("execute_sql", self, sql, tuple(sorted((kwargs.get("params") or {}).keys()))))
        return orig_sql(self, sql, *args, **kwargs)

    def rec_batch(self: Any, statements: Any, *args: Any, **kwargs: Any) -> Any:
        shape = tuple((sql, tuple(sorted(params.keys()))) for sql, params, _types in statements)
        trace.append(("batch_update", self, shape))
        return orig_batch(self, statements, *args, **kwargs)

    class _Ctx:
        def __enter__(self) -> None:
            self._p1 = patch.object(Transaction, "execute_sql", rec_sql)
            self._p2 = patch.object(Transaction, "batch_update", rec_batch)
            self._p1.__enter__()
            self._p2.__enter__()

        def __exit__(self, *exc: Any) -> None:
            self._p2.__exit__(*exc)
            self._p1.__exit__(*exc)

    return trace, _Ctx()


# --- Path 1: leased insert (tr_authorize_leased) + gateway route on emulator ---


def test_native_leased_insert_writes_lease_id_and_admits_equal_floor(
    native_store: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws_id, key = _seed_workspace(native_store)
    lease_id = _new_lease_id()
    _seed_lease(native_store._database, workspace_id=ws_id, lease_id=lease_id)
    _freeze_gateway_clock(monkeypatch, FIXED_NOW)
    admit = {"Status": "admitted", "Envelope": "sealed-native", "EndOfLife": "2026-10-19T04:00:00Z", "Lease": lease_id}
    door, client = _install_door(monkeypatch, admit)

    trace, spy = _spy_tx_trace()
    idem_key = "idem-nat-write-" + uuid4().hex[:8]
    with spy:
        data = gateway._authorize_gateway_sync(
            _request(), _body(key.hash, idempotency_key=idem_key), _pilot(ws_id),
        )["data"]
    auth_id = data["authorization_id"]
    found, stored_lease = _read_auth_lease_id(native_store._database, auth_id)
    assert found and stored_lease == lease_id
    from trusted_router.storage_gcp_keys import _gateway_authorization_idempotency_index_id

    scope = _gateway_authorization_idempotency_index_id(ws_id, key.hash, idem_key)
    scope_res_id, scope_auth_id = _read_scope_reservation_id(native_store._database, scope)
    typed_res_id, payload_res_id = _read_auth_reservation_binding(native_store._database, auth_id)
    assert scope_auth_id == auth_id
    assert scope_res_id == typed_res_id == payload_res_id == data["credit_reservation_id"]
    assert _index_open_auths_for_lease(native_store._database, lease_id) == [auth_id]
    assert [path for path, _ in door.seen] == ["/v1/authorize"]
    assert client.malformed_lease_ids == 0
    lease_reads = [
        (idx, entry)
        for idx, entry in enumerate(trace)
        if entry[0] == "execute_sql" and entry[2] == _SELECT_LEASE_ADMIT_GUARD_SQL
    ]
    assert len(lease_reads) == 1
    read_idx, read_entry = lease_reads[0]
    batches = [(idx, entry) for idx, entry in enumerate(trace) if entry[0] == "batch_update"]
    assert len(batches) == 1
    batch_idx, batch_entry = batches[0]
    assert read_entry[1] is batch_entry[1]
    assert read_idx < batch_idx
    assert batch_entry[2][1][0] == _INSERT_GATEWAY_AUTHORIZATION_WITH_LEASE_SQL

    # admit_floor equal to created_at admits and writes lease_id with exact created_at.
    floor_eq = DatetimeWithNanoseconds(2026, 10, 19, 2, 0, 0, nanosecond=123456000, tzinfo=dt.UTC)
    _seed_lease(
        native_store._database,
        workspace_id=ws_id,
        lease_id=lease_id,
        admit_floor=floor_eq,
    )
    data_eq = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot(ws_id))["data"]
    found_eq, stored_lease_eq = _read_auth_lease_id(native_store._database, data_eq["authorization_id"])
    assert found_eq and stored_lease_eq == lease_id
    assert _timestamp_ns(_read_auth_created_at(native_store._database, data_eq["authorization_id"])) == _timestamp_ns(
        floor_eq,
    )

    # Sub-microsecond nanosecond floor equality: persisted typed created_at must
    # match the exact nanosecond floor that was checked (not truncated to micros).
    floor_ns = DatetimeWithNanoseconds(2026, 10, 19, 2, 0, 0, nanosecond=123456789, tzinfo=dt.UTC)
    _seed_lease(
        native_store._database,
        workspace_id=ws_id,
        lease_id=lease_id,
        admit_floor=floor_ns,
    )
    auth_ns_id = "gwa-nat-floor-ns-" + uuid4().hex[:8]
    outcome_ns, auth_ns = native_store.authorize_gateway_typed(
        workspace_id=ws_id,
        key_hash=key.hash,
        authorization_id=auth_ns_id,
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
        idempotency_key="idem-nat-floor-ns-" + uuid4().hex[:8],
        idempotency_fingerprint="fp-nat-floor-ns",
        skip_key_limit=True,
        created_at=floor_ns,
        fastpath_envelope="sealed-native",
        fastpath_end_of_life="2026-10-19T04:00:00Z",
        fastpath_lease_id=lease_id,
    )
    assert outcome_ns == AuthorizeOutcome.ACCEPTED and auth_ns is not None
    found_ns, stored_lease_ns = _read_auth_lease_id(native_store._database, auth_ns_id)
    assert found_ns and stored_lease_ns == lease_id
    typed_res_ns, payload_res_ns = _read_auth_reservation_binding(native_store._database, auth_ns_id)
    assert typed_res_ns == payload_res_ns == auth_ns.credit_reservation_id
    stored_created_at_ns = _read_auth_created_at(native_store._database, auth_ns_id)
    assert _timestamp_ns(stored_created_at_ns) == _timestamp_ns(floor_ns)
    assert stored_created_at_ns.rfc3339() == "2026-10-19T02:00:00.123456789Z"
    with native_store._database.snapshot() as snapshot:
        before_floor = list(snapshot.execute_sql(
            "SELECT authorization_id FROM tr_gateway_authorization"
            "@{FORCE_INDEX=tr_gateway_authorization_by_lease} "
            "WHERE lease_id=@lid AND settled=false AND created_at < @floor",
            params={"lid": lease_id, "floor": floor_ns},
            param_types={"lid": pt.STRING, "floor": pt.TIMESTAMP},
        ))
    assert auth_ns_id not in [str(row[0]) for row in before_floor]


@pytest.mark.parametrize(
    ("case", "retire_at", "admit_floor", "seed_row"),
    [
        ("missing", None, None, False),
        ("retired", FIXED_NOW - dt.timedelta(seconds=10), None, True),
        ("floor_after", None, FIXED_NOW + dt.timedelta(microseconds=1), True),
        (
            "floor_1ns_after",
            None,
            DatetimeWithNanoseconds(2026, 10, 19, 2, 0, 0, nanosecond=123456001, tzinfo=dt.UTC),
            True,
        ),
    ],
)
def test_native_leased_insert_refusals_refund_hold_and_answer_503(
    native_store: Any,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    retire_at: dt.datetime | None,
    admit_floor: dt.datetime | None,
    seed_row: bool,
) -> None:
    ws_id, key = _seed_workspace(native_store)
    lease_id = _new_lease_id()
    if seed_row:
        _seed_lease(
            native_store._database,
            workspace_id=ws_id,
            lease_id=lease_id,
            retire_at=retire_at,
            admit_floor=admit_floor,
        )
    _freeze_gateway_clock(monkeypatch, FIXED_NOW)
    admit = {"Status": "admitted", "Envelope": "sealed-native", "EndOfLife": "2026-10-19T04:00:00Z", "Lease": lease_id}
    door, _client = _install_door(monkeypatch, admit)

    with pytest.raises(HTTPException) as caught:
        gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot(ws_id))
    assert caught.value.status_code == 503
    assert (caught.value.headers or {}).get("Retry-After") == "1"
    assert _reservation_count(native_store._database, ws_id) == 0
    assert _index_open_auths_for_lease(native_store._database, lease_id) == []
    assert [path for path, _ in door.seen] == ["/v1/authorize", "/v1/refund"]
    refund_sent = door.seen[1][1]
    assert refund_sent["Envelope"] == "sealed-native"
    assert base64.b64decode(json.loads(base64.b64decode(refund_sent["Money"]))["boot"]) == b"boot-native"


def test_native_leased_insert_absent_and_malformed_lease_behaviour(
    native_store: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """Absent Lease (older front door) writes NULL lease_id with today's exact
    SQL; present but malformed Lease releases the hold, answers 503 with
    Retry-After 1, keeps the counter and warning, and writes nothing.

    Replaces the earlier expectation that a malformed Lease fell back to an
    unguarded NULL lease_id insert.
    """
    ws_id, key = _seed_workspace(native_store)
    _freeze_gateway_clock(monkeypatch, FIXED_NOW)

    # Absent Lease in front door answer: NULL lease_id, no tr_lease read, exact 25-col SQL.
    admit_absent = {"Status": "admitted", "Envelope": "sealed-native", "EndOfLife": "2026-10-19T04:00:00Z"}
    _door, client = _install_door(monkeypatch, admit_absent)
    trace, spy = _spy_tx_trace()
    with spy:
        data = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot(ws_id))["data"]
    found, stored_lease = _read_auth_lease_id(native_store._database, data["authorization_id"])
    assert found and stored_lease is None
    assert client.malformed_lease_ids == 0
    assert not any("tr_lease" in str(entry) for entry in trace)
    batches = [entry[2] for entry in trace if entry[0] == "batch_update"]
    assert len(batches) == 1 and len(batches[0]) == 2
    assert batches[0][1][0] == _INSERT_GATEWAY_AUTHORIZATION_SQL
    assert "lease_id" not in batches[0][1][1]

    # Malformed Lease in front door answer: release hold, answer 503 Retry-After: 1,
    # count and warn, and write nothing.
    admit_bad = {**admit_absent, "Lease": "bad+lease+id+123456789"}
    door2, client2 = _install_door(monkeypatch, admit_bad)
    trace2, spy2 = _spy_tx_trace()
    with caplog.at_level("WARNING", logger="trusted_router.fastpath"), spy2:
        with pytest.raises(HTTPException) as caught:
            gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot(ws_id))
    assert caught.value.status_code == 503
    assert (caught.value.headers or {}).get("Retry-After") == "1"
    assert client2.malformed_lease_ids == 1
    assert "malformed lease id" in caplog.text
    assert _reservation_count(native_store._database, ws_id) == 1  # only the absent-lease row above
    assert trace2 == []
    assert [path for path, _ in door2.seen] == ["/v1/authorize", "/v1/refund"]
    assert door2.seen[1][1]["Envelope"] == "sealed-native"


# --- Unleased authorize_atomic and caller-error guard on emulator ---


def test_native_authorize_gateway_typed_rejects_lease_id_without_envelope(native_store: Any) -> None:
    ws_id, key = _seed_workspace(native_store)
    lease_id = _new_lease_id()
    _seed_lease(native_store._database, workspace_id=ws_id, lease_id=lease_id)
    auth_id = "gwa-nat-no-env-" + uuid4().hex[:8]
    with pytest.raises(ValueError, match="fastpath_lease_id requires fastpath_envelope"):
        native_store.authorize_gateway_typed(
            workspace_id=ws_id,
            key_hash=key.hash,
            authorization_id=auth_id,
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
            fastpath_lease_id=lease_id,
        )
    found, _ = _read_auth_lease_id(native_store._database, auth_id)
    assert not found
    assert _reservation_count(native_store._database, ws_id) == 0
    assert _credit_reserved(native_store._database, ws_id) == 0


def test_native_authorize_atomic_writes_null_lease_id_and_todays_sql(native_store: Any) -> None:
    ws_id, key = _seed_workspace(native_store)
    auth_id = "gwa-nat-nolease-" + uuid4().hex[:8]
    trace, spy = _spy_tx_trace()
    with spy:
        res = authorize_atomic(
            native_store._database,
            pt,
            workspace_id=ws_id,
            key_hash=key.hash,
            estimate=1_000,
            has_credit_candidate=True,
            reservation_usage_type="Credits",
            idempotency_scope=None,
            idempotency_fingerprint=None,
            expires_at=EXPIRES_AT,
            created_at=FIXED_NOW,
            build_authorization=_build_auth(ws_id, key.hash),
            request_record_write_mode="typed",
            skip_key_limit=True,
            authorization_id=auth_id,
        )
    assert res["outcome"] == AuthorizeOutcome.ACCEPTED
    found, stored_lease = _read_auth_lease_id(native_store._database, auth_id)
    assert found and stored_lease is None
    stored = native_store.get_gateway_authorization(auth_id)
    assert stored is not None
    assert stored.fastpath_envelope is None
    assert stored.fastpath_end_of_life is None
    assert not any("tr_lease" in str(entry) for entry in trace)
    batches = [entry[2] for entry in trace if entry[0] == "batch_update"]
    assert len(batches) == 1 and len(batches[0]) == 3
    assert batches[0][2][0] == _INSERT_GATEWAY_AUTHORIZATION_SQL
    assert "lease_id" not in batches[0][2][1]


@pytest.mark.parametrize("corrupt_mode", ["typed_only", "typed_null", "both"])
def test_native_leased_replay_refuses_inconsistent_reservation_and_allows_settled_replay(
    native_store: Any, monkeypatch: pytest.MonkeyPatch, corrupt_mode: str,
) -> None:
    ws_id, key = _seed_workspace(native_store)
    lease_id = _new_lease_id()
    _seed_lease(native_store._database, workspace_id=ws_id, lease_id=lease_id)
    _freeze_gateway_clock(monkeypatch, FIXED_NOW)
    admit = {"Status": "admitted", "Envelope": "sealed-native-1", "EndOfLife": "2026-10-19T04:00:00Z", "Lease": lease_id}
    door, _client = _install_door(monkeypatch, admit)

    # First verify a legitimately settled row still replays on the emulator.
    settled_idem = "idem-nat-settled-" + uuid4().hex[:8]
    settled_first = gateway._authorize_gateway_sync(
        _request(), _body(key.hash, idempotency_key=settled_idem), _pilot(ws_id),
    )["data"]
    settled_aid = settled_first["authorization_id"]
    settled_rid = settled_first["credit_reservation_id"]
    with native_store._database.batch() as batch:
        batch.update(
            "tr_gateway_authorization",
            columns=("authorization_id", "settled"),
            values=[(settled_aid, True)],
        )
        batch.update(
            "tr_reservation",
            columns=("reservation_id", "settled"),
            values=[(settled_rid, True)],
        )
    door.answers["/v1/authorize"] = {**admit, "Envelope": "sealed-native-settled-replay"}
    settled_again = gateway._authorize_gateway_sync(
        _request(), _body(key.hash, idempotency_key=settled_idem), _pilot(ws_id),
    )["data"]
    assert settled_again["authorization_id"] == settled_aid
    assert settled_again["credit_reservation_id"] == settled_rid
    assert settled_again.get("idempotent_replay") is True
    assert native_store.leased_replay_reservation_mismatches == 0
    assert [path for path, _ in door.seen] == ["/v1/authorize", "/v1/authorize", "/v1/refund"]
    assert door.seen[2][1]["Envelope"] == "sealed-native-settled-replay"

    # Cross-path settled replay (busy front door and pilot disabled) also
    # succeeds on the emulator without counting a mismatch.
    door.answers["/v1/authorize"] = {"Status": "busy"}
    settled_busy = gateway._authorize_gateway_sync(
        _request(), _body(key.hash, idempotency_key=settled_idem), _pilot(ws_id),
    )["data"]
    assert settled_busy["authorization_id"] == settled_aid
    assert settled_busy["credit_reservation_id"] == settled_rid
    assert settled_busy.get("idempotent_replay") is True
    assert native_store.leased_replay_reservation_mismatches == 0

    settled_off = gateway._authorize_gateway_sync(
        _request(),
        _body(key.hash, idempotency_key=settled_idem),
        _pilot(ws_id, fastpath_pilot_enabled=False),
    )["data"]
    assert settled_off["authorization_id"] == settled_aid
    assert settled_off["credit_reservation_id"] == settled_rid
    assert settled_off.get("idempotent_replay") is True
    assert native_store.leased_replay_reservation_mismatches == 0

    # Now inject an inconsistent reservation binding and verify initial-lookup
    # replay answers 503 Retry-After 1, refunds only the retry's fresh hold,
    # leaves the winner's envelope untouched, and increments the mismatch counter.
    door.seen.clear()
    door.answers["/v1/authorize"] = {**admit, "Envelope": f"sealed-native-inc-{corrupt_mode}"}
    bad_idem = f"idem-nat-inc-{corrupt_mode}-" + uuid4().hex[:8]
    bad_first = gateway._authorize_gateway_sync(
        _request(), _body(key.hash, idempotency_key=bad_idem), _pilot(ws_id),
    )["data"]
    bad_aid = bad_first["authorization_id"]
    with native_store._database.snapshot() as snapshot:
        orig_payload = list(snapshot.execute_sql(
            "SELECT payload FROM tr_gateway_authorization WHERE authorization_id=@aid",
            params={"aid": bad_aid},
            param_types={"aid": pt.STRING},
        ))[0][0]
    if corrupt_mode == "typed_only":
        with native_store._database.batch() as batch:
            batch.update(
                "tr_gateway_authorization",
                columns=("authorization_id", "reservation_id"),
                values=[(bad_aid, "foreign-native-typed")],
            )
    elif corrupt_mode == "typed_null":
        with native_store._database.batch() as batch:
            batch.update(
                "tr_gateway_authorization",
                columns=("authorization_id", "reservation_id"),
                values=[(bad_aid, None)],
            )
        with pytest.raises(AuthorizationDataError):
            native_store._get_gateway_authorization(bad_aid, require_reservation_match=True)
        with pytest.raises(AuthorizationDataError):
            native_store.get_gateway_authorization(bad_aid)
    else:
        corrupted = json.loads(orig_payload)
        corrupted["credit_reservation_id"] = "foreign-native-both"
        with native_store._database.batch() as batch:
            batch.update(
                "tr_gateway_authorization",
                columns=("authorization_id", "reservation_id", "payload"),
                values=[(bad_aid, "foreign-native-both", json.dumps(corrupted))],
            )

    orig_envelope = f"sealed-native-inc-{corrupt_mode}"
    retry_envelope = f"sealed-native-inc-replay-{corrupt_mode}"
    door.answers["/v1/authorize"] = {**admit, "Envelope": retry_envelope}
    with pytest.raises(HTTPException) as caught:
        gateway._authorize_gateway_sync(
            _request(), _body(key.hash, idempotency_key=bad_idem), _pilot(ws_id),
        )
    assert caught.value.status_code == 503
    assert (caught.value.headers or {}).get("Retry-After") == "1"
    assert [path for path, _ in door.seen] == ["/v1/authorize", "/v1/authorize", "/v1/refund"]
    assert door.seen[2][1]["Envelope"] == retry_envelope
    assert door.seen[2][1]["Envelope"] != orig_envelope
    with native_store._database.snapshot() as snapshot:
        ((payload_after,),) = snapshot.read(
            "tr_gateway_authorization", columns=("payload",), keyset=KeySet(keys=[(bad_aid,)]))
    assert json.loads(payload_after)["fastpath_envelope"] == orig_envelope
    assert native_store.leased_replay_reservation_mismatches == 1

    # Busy front door and pilot-disabled retries take the atomic path and must
    # still refuse with 503 Retry-After 1 and count the mismatch.
    door.answers["/v1/authorize"] = {"Status": "busy"}
    with pytest.raises(HTTPException) as caught_busy:
        gateway._authorize_gateway_sync(
            _request(), _body(key.hash, idempotency_key=bad_idem), _pilot(ws_id),
        )
    assert caught_busy.value.status_code == 503
    assert (caught_busy.value.headers or {}).get("Retry-After") == "1"
    assert [path for path, _ in door.seen] == ["/v1/authorize", "/v1/authorize", "/v1/refund", "/v1/authorize"]
    assert native_store.leased_replay_reservation_mismatches == 2

    with pytest.raises(HTTPException) as caught_off:
        gateway._authorize_gateway_sync(
            _request(),
            _body(key.hash, idempotency_key=bad_idem),
            _pilot(ws_id, fastpath_pilot_enabled=False),
        )
    assert caught_off.value.status_code == 503
    assert (caught_off.value.headers or {}).get("Retry-After") == "1"
    assert [path for path, _ in door.seen] == ["/v1/authorize", "/v1/authorize", "/v1/refund", "/v1/authorize"]
    assert native_store.leased_replay_reservation_mismatches == 3

    with pytest.raises(LeasedOutcomeUnknown):
        native_store.get_typed_authorization_by_idempotency(ws_id, key.hash, bad_idem)
    assert native_store.leased_replay_reservation_mismatches == 4
