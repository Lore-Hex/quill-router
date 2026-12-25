"""Tests for the router's zero-reap settle handlers (readers-only release).

Covers step 4's readers-only router release in docs/design/fast-admission-terminals.md
section 4.4: reading zero_reap_at and typed finalized_generation_id, recording
delayed settles after a zero reap on both wires, in memory handoff and in the
drain, retries and races, deleted generations, byte-for-byte parity on unmarked
settled rows, differential parity with today's zero-cost leased settle, SQL
guards, and atomic intent done-marks.
"""

from __future__ import annotations

import copy
import dataclasses
import datetime as dt
import hashlib
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from google.api_core.exceptions import DeadlineExceeded, FailedPrecondition

from tests.fakes.spanner import (
    FakeAlreadyExists,
    _FakeSnapshot,
    _FakeTransaction,
    _ParamTypes,
    make_fake_store,
)
from tests.test_async_settle_handler import NOW as ASYNC_NOW
from tests.test_async_settle_handler import _drain_async, call, prepare, row_for
from tests.test_async_settle_memory import Clock, ParkedThread, writer_clock
from tests.test_async_settle_ticket import runtime as async_runtime
from tests.test_async_settle_ticket import settings as async_settings
from tests.test_fastpath_pilot_route import MODEL
from tests.test_fastpath_streams_terminals import _Fleet
from tests.zero_reap_read_trace import (
    CURRENT_MEMORY_OUTBOX_GET_SQL,
    FROZEN_INTENT_INPUT_FIELDS,
    FROZEN_INTENT_INVALID_INPUTS,
    PARENT_ASYNC_ADMISSION_SQL,
    PARENT_OUTBOX_COLUMNS,
    PARENT_OUTBOX_GET_SQL,
    PARENT_READ_AUTH_SQL,
    normalize_zero_reap_memory_admission_trace,
    normalize_zero_reap_memory_duplicate_trace,
    normalize_zero_reap_read_trace,
)
from trusted_router import (
    storage_gcp,
    storage_gcp_async_settle,
    storage_gcp_settle_outbox,
    storage_models,
)
from trusted_router.routes.internal import gateway
from trusted_router.schemas import GatewaySettleRequest
from trusted_router.services import async_settle_memory as async_memory
from trusted_router.services import fastpath_frontdoor as fd
from trusted_router.services import settle_outbox_drain, settle_outbox_worker
from trusted_router.storage import InMemoryStore, configure_store
from trusted_router.storage_gcp_analytics_outbox import SpannerAnalyticsOutbox
from trusted_router.storage_gcp_codec import json_body
from trusted_router.storage_gcp_counters import CREDIT_BALANCE_TABLE, KEY_LIMIT_TABLE
from trusted_router.storage_gcp_request_records import (
    gateway_authorization_insert_statement,
    gateway_authorization_settled_statement,
    gateway_authorization_zero_reap_settle_statement,
    read_gateway_authorization,
)
from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox
from trusted_router.storage_models import (
    GatewayAuthorization,
    Generation,
    SettleOutboxRow,
    generation_id_for_authorization,
)
from trusted_router.types import UsageType

FIXED_NOW = dt.datetime(2026, 12, 12, 12, 0, 0, tzinfo=dt.UTC)
FIXED_ISO = "2026-12-12T12:00:00Z"
TRACE_ID = "rlog_00112233445566778899aabbccddeeff"
ENDPOINT_ID = f"{MODEL}@anthropic/prepaid"
LEASED_OVERLAP = {
    "authorization_id": "gwa-zero-reap-async-000000000001",
    "fastpath_envelope": "sealed-zero-reap",
    "fastpath_end_of_life": "2099-01-01T00:00:00Z",
}
CATALOG_CASE: dict[str, Any] = {
    "reservation_estimate_micro": 500,
    "snapshot": {
        "v": 1, "kind": "credits_endpoint", "minimum_charge": "one_micro_if_positive",
        "charge_cap": None, "tier_basis": "total_prompt", "tier_boundary": "inclusive",
        "tier_fallback": "last_tier",
        "candidates": [{
            "endpoint_id": ENDPOINT_ID, "provider": "anthropic", "model_id": MODEL,
            "usage_type": "Credits", "price_history_version": 1, "tiers": [], "request_fee_micro": 0,
            "rounding": "half_up_per_million", "prompt_convention": "excludes_cache",
            "output_convention": "includes_reasoning",
            "rates": {
                "input_micro_per_million": 1055000, "cached_input_micro_per_million": 105500,
                "cache_creation_micro_per_million": 1318750, "output_micro_per_million": 5275000,
            },
        }],
    },
    "context": {}, "selected_endpoint": ENDPOINT_ID,
    "raw_usage": {"input_tokens": 90, "output_tokens": 40, "cache_read_tokens": 0, "cache_creation_tokens": 0, "reasoning_tokens": 0},
    "expected_normalized_usage": {"uncached_input_tokens": 90, "total_prompt_tokens": 90, "output_tokens": 40, "cache_read_tokens": 0, "cache_creation_tokens": 0, "reasoning_tokens": 0},
    "expected_charge_micro": 306,
}
RICH_USAGE_CASE: dict[str, Any] = {
    **CATALOG_CASE,
    "reservation_estimate_micro": 1000,
    "raw_usage": {
        "input_tokens": 90, "output_tokens": 40,
        "cache_read_tokens": 200, "cache_creation_tokens": 150, "reasoning_tokens": 30,
    },
    "expected_normalized_usage": {
        "uncached_input_tokens": 90, "total_prompt_tokens": 440, "output_tokens": 40,
        "cache_read_tokens": 200, "cache_creation_tokens": 150, "reasoning_tokens": 30,
    },
    "expected_charge_micro": 525,
}


@pytest.fixture(autouse=True)
def _reset_store() -> Any:
    try:
        yield
    finally:
        configure_store(InMemoryStore())


@dataclass
class _Env:
    store: Any
    db: Any
    rt: Any
    cfg: Any
    fleet: _Fleet
    body: dict[str, Any]
    auth: GatewayAuthorization
    key: Any
    older_body: GatewaySettleRequest
    monkeypatch: pytest.MonkeyPatch

    @property
    def pair(self) -> tuple[Any, Any, Any, Any]:
        return (self.store, self.db, self.rt, self.cfg)

    def mark_settled(self, **kwargs: Any) -> None:
        _mark_row(self.db, self.auth.id, **kwargs)

    def enqueue_intent(self, *, intent_kind: str = "settle", due_now: bool = True, delay_seconds: int = 0) -> None:
        SpannerSettleOutbox(self.db, _ParamTypes).enqueue(
            SettleOutboxRow(
                authorization_id=self.auth.id, intent_kind=intent_kind, settle_origin="typed",
                actual_cost_micro=306 if intent_kind == "settle" else 0,
                reservation_id=self.auth.credit_reservation_id, selected_endpoint_id=ENDPOINT_ID,
                model_id=MODEL, selected_usage_type="Credits",
                settle_body=self.older_body.model_dump_json(exclude_none=True),
            ),
            initial_delay_seconds=delay_seconds,
        )
        if due_now:
            self.db.settle_outbox[(self.auth.id, intent_kind)]["next_attempt_at"] = "2020-01-01T00:00:00Z"

    def money_snapshot(self) -> tuple[dict[str, Any], dict[str, Any], dict[int, dict[str, Any]]]:
        assert self.auth.credit_reservation_id is not None
        return (
            copy.deepcopy(self.db.reservations[self.auth.credit_reservation_id]),
            copy.deepcopy(self.db.typed[CREDIT_BALANCE_TABLE][(self.auth.workspace_id, 0)]),
            _key_usage_snapshot(self.db, self.key.hash),
        )

    def sample_generation(self, *, cost_micro: int = 306, request_id: str = "req-zr") -> Generation:
        return Generation.from_settle_body(
            authorization=self.auth, provider_name="Anthropic", model_id=MODEL,
            usage_type=UsageType.CREDITS, provider="anthropic",
            body={"request_id": request_id, "elapsed_seconds": 1.0, "status": "success", "gateway_request_id": TRACE_ID},
            input_tokens=90, output_tokens=40, actual_cost_microdollars=cost_micro,
        )

    def run_path(self, path: str) -> Any:
        if path == "older":
            return gateway._settle_gateway_authorization(self.older_body, success=True, settings=self.cfg)["data"]
        if path == "async_sync":
            return call(self.pair, self.body, synchronous=True)
        if path == "memory":
            clock = Clock()
            writer = async_memory.MemoryHandoff(clock=clock)
            writer.thread = ParkedThread()
            self.rt.memory = writer
            accepted = call(self.pair, self.body, synchronous=False)
            assert accepted.status_code == 202
            with writer_clock(self.monkeypatch, clock):
                assert writer.write_once()
            assert not writer.index and writer.lost == 0
            enqueued = self.db.settle_outbox.get((self.auth.id, "settle"))
            if enqueued is not None and enqueued.get("status") == "pending":
                enqueued["next_attempt_at"] = "2020-01-01T00:00:00Z"
                _drain_async(concurrency=1)
                assert self.db.settle_outbox[(self.auth.id, "settle")]["status"] == "done"
            return accepted
        if path == "drained":
            outbox_row = self.db.settle_outbox[(self.auth.id, "settle")]
            outbox_row.update(
                status="pending", lease_owner=None, leased_until=None,
                next_attempt_at="2020-01-01T00:00:00Z",
                settle_body=row_for(self.pair, self.body).settle_body,
            )
            return _drain_async(concurrency=1)
        raise ValueError(f"unknown path: {path}")


def _install_fleet(monkeypatch: pytest.MonkeyPatch) -> _Fleet:
    monkeypatch.setattr(gateway, "verify_boot_auth", lambda **_kw: True)
    fleet = _Fleet()
    monkeypatch.setattr(
        gateway, "_fastpath_client",
        fd.FrontDoorClient(lambda _b: ("10.0.0.1:8080",), timeout_seconds=60.0, clock=lambda: 0.0, transport=fleet.transport()),
    )
    return fleet


def _setup_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    handoff_mode: str = "outbox",
    with_trace: bool = False,
    case: dict[str, Any] = CATALOG_CASE,
) -> _Env:
    import time as time_mod

    fleet = _install_fleet(monkeypatch)
    store, db = make_fake_store(
        request_record_write_mode="typed", operational_analytics_outbox_enabled=True,
        generation_records_enabled=True, analytics_outbox_enabled=True,
    )
    if store.generation_store.analytics_outbox is None:
        store.generation_store._analytics_outbox = SpannerAnalyticsOutbox(db, _ParamTypes)
    configure_store(store)
    rt = async_runtime()
    cfg = async_settings(settle_outbox_enabled=True, service_surface="combined", async_settle_handoff_mode=handoff_mode)
    cfg.fastpath_pilot_workspaces = "ws-v1"
    cfg.parse_fastpath_pilot()
    cfg.async_settle_fastpath_overlap_workspaces = "ws-v1"
    cfg.parse_fastpath_overlap_workspaces()
    store.trust_settings = cfg
    store.settle_outbox._async_fence = True
    monkeypatch.setattr(time_mod, "time", lambda: ASYNC_NOW)
    body, auth, key = prepare((store, db, rt, cfg), case=case, authorize=LEASED_OVERLAP)
    first = body["billing_snapshot"]["candidates"][0]
    usage = body["terminal"]["usage"]
    older_body = GatewaySettleRequest(
        authorization_id=auth.id, actual_input_tokens=usage["uncached_input_tokens"],
        actual_output_tokens=usage["output_tokens"], cache_read_input_tokens=usage["cache_read_tokens"],
        cache_creation_input_tokens=usage["cache_creation_tokens"], reasoning_tokens=usage["reasoning_tokens"],
        request_id="req-zero-reap", finish_reason="stop", status="success", streamed=False,
        elapsed_seconds=1.0, selected_model=first["model_id"], selected_endpoint=first["endpoint_id"],
        gateway_request_id=TRACE_ID if with_trace else None,
    )
    return _Env(
        store=store, db=db, rt=rt, cfg=cfg, fleet=fleet, body=body,
        auth=auth, key=key, older_body=older_body, monkeypatch=monkeypatch,
    )


def _mark_row(
    database: Any,
    authorization_id: str,
    *,
    marked_at: dt.datetime = FIXED_NOW,
    mark: bool = True,
    usage_type: str = "Credits",
    outcome: str = "refunded",
    cost_micro: int = 0,
    generation_id: str | None = None,
    typed_generation_id: str | None = None,
    terminal_at: dt.datetime | None = FIXED_NOW,
) -> None:
    """Seed a settled authorization row (with or without zero_reap_at)."""
    row = database.gateway_authorizations[authorization_id]
    payload = json.loads(row["payload"])
    payload.update(
        settled=True, finalization_outcome=outcome, finalized_cost_microdollars=cost_micro,
        finalized_usage_type=usage_type, finalized_model_id=row["model_id"],
        finalized_provider=row["provider"], finalized_region=payload.get("region"),
        finalized_input_tokens=0, finalized_output_tokens=0,
        finalized_reasoning_tokens=0, finalized_cached_input_tokens=0,
    )
    if generation_id is not None:
        payload["finalized_generation_id"] = generation_id
    else:
        payload.pop("finalized_generation_id", None)
    payload.pop("zero_reap_at", None)
    row.update(
        settled=True, finalization_outcome=outcome, finalized_cost_microdollars=cost_micro,
        payload=json_body(payload), terminal_at=terminal_at,
    )
    if mark:
        row["zero_reap_at"] = marked_at
    else:
        row.pop("zero_reap_at", None)
    if typed_generation_id is not None:
        row["finalized_generation_id"] = typed_generation_id
    else:
        row.pop("finalized_generation_id", None)
    rid = row.get("reservation_id")
    if rid and rid in database.reservations:
        database.reservations[rid].update(
            settled=True, actual_micro=cost_micro, settled_usage_type=usage_type, terminal_at=terminal_at
        )
    database._global_version += 1
    database.gateway_authorization_versions[authorization_id] = database._global_version


def _generations(db: Any) -> list[dict[str, Any]]:
    return [json.loads(r["payload"]) for r in db.generation_records.values()]


def _activities(db: Any, workspace_id: str) -> list[dict[str, Any]]:
    return [json.loads(r["payload"]) for r in db.operational_analytics_outbox if json.loads(r["payload"]).get("workspace_id") == workspace_id]


def _benchmarks(db: Any) -> list[dict[str, Any]]:
    return [json.loads(r["payload"]) if isinstance(r.get("payload"), str) else r for r in db.analytics_outbox]


def _key_usage_snapshot(db: Any, key_hash: str) -> dict[int, dict[str, Any]]:
    return {shard: copy.deepcopy(row) for (kh, shard), row in sorted(db.typed.get(KEY_LIMIT_TABLE, {}).items()) if kh == key_hash}


_RPC_COUNTERS = (
    "snapshot_execute_sql_calls",
    "transaction_execute_sql_calls",
    "transaction_execute_update_calls",
    "transaction_batch_update_calls",
    "commits",
    "rollback_calls",
)


def _record_full_trace(
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[str, str, tuple[Any, ...], dict[str, Any]]]:
    trace: list[tuple[str, str, tuple[Any, ...], dict[str, Any]]] = []
    for owner, methods in (
        (_FakeSnapshot, ("execute_sql",)),
        (_FakeTransaction, ("execute_sql", "execute_update", "batch_update")),
    ):
        for method in methods:
            real = getattr(owner, method)

            def wrapped(
                self: Any,
                *args: Any,
                _cls: str = owner.__name__,
                _method: str = method,
                _real: Any = real,
                **kwargs: Any,
            ) -> Any:
                trace.append((_cls, _method, copy.deepcopy(args), copy.deepcopy(kwargs)))
                return _real(self, *args, **kwargs)

            monkeypatch.setattr(owner, method, wrapped)
    return trace


def _rpc_counts(db: Any, before: list[int]) -> dict[str, int]:
    return {
        name: getattr(db, name) - prev
        for name, prev in zip(_RPC_COUNTERS, before, strict=True)
    }


_FROZEN_OUTBOX_INSERT_BASE_COLUMNS = (
    "authorization_id",
    "intent_kind",
    "settle_origin",
    "reservation_id",
    "actual_cost_micro",
    "selected_endpoint_id",
    "model_id",
    "selected_usage_type",
    "settle_body",
    "status",
    "attempts",
    "last_error",
    "next_attempt_at",
    "lease_owner",
    "leased_until",
    "created_at",
    "updated_at",
    "terminal_at",
    "auto_refill_workspace_id",
    "auto_refill_status",
    "auto_refill_attempts",
    "auto_refill_last_error",
    "auto_refill_next_attempt_at",
    "auto_refill_lease_owner",
    "auto_refill_leased_until",
    "auto_refill_enqueued_at",
    "auto_refill_updated_at",
    "auto_refill_terminal_at",
)
_FROZEN_OUTBOX_INSERT_ASYNC_COLUMNS = (
    *_FROZEN_OUTBOX_INSERT_BASE_COLUMNS,
    "async_version",
    "workspace_id",
    "snapshot_hash",
    "payload_hash",
)
_FROZEN_ASYNC_OUTBOX_INSERT_SQL = (
    "INSERT INTO tr_settle_outbox ("  # noqa: S608 - frozen literal columns
    + ", ".join(_FROZEN_OUTBOX_INSERT_ASYNC_COLUMNS)
    + ") VALUES ("
    + ", ".join(f"@{col}" for col in _FROZEN_OUTBOX_INSERT_ASYNC_COLUMNS)
    + ")"
)
_FROZEN_OLDER_OUTBOX_INSERT_SQL = (
    "INSERT INTO tr_settle_outbox ("  # noqa: S608 - frozen literal columns
    + ", ".join(_FROZEN_OUTBOX_INSERT_BASE_COLUMNS)
    + ") VALUES ("
    + ", ".join(f"@{col}" for col in _FROZEN_OUTBOX_INSERT_BASE_COLUMNS)
    + ")"
)
_FROZEN_AUTH_RETENTION_CLEAR_SQL = (
    "UPDATE tr_gateway_authorization SET terminal_at=NULL "
    "WHERE authorization_id=@authorization_id AND terminal_at IS NOT NULL"
)
_FROZEN_RES_RETENTION_CLEAR_SQL = (
    "UPDATE tr_reservation SET terminal_at=NULL "
    "WHERE reservation_id=@rid AND terminal_at IS NOT NULL"
)
_FROZEN_DONE_ROW_SQL = (
    "UPDATE tr_settle_outbox SET status=@status, attempts=COALESCE(attempts, 0)+1, "
    "last_error=NULL, next_attempt_at=NULL, lease_owner=NULL, leased_until=NULL, "
    "updated_at=@now, terminal_at=@now, settle_body=NULL "
    "WHERE authorization_id=@aid AND intent_kind=@kind AND status='pending' "
    "AND ((@lease_owner IS NULL AND lease_owner IS NULL) OR "
    "(@lease_owner IS NOT NULL AND lease_owner=@lease_owner)) "
    "THEN RETURN reservation_id"
)
_FROZEN_DONE_MISS_SQL = (
    "SELECT status, lease_owner FROM tr_settle_outbox "
    "WHERE authorization_id=@aid AND intent_kind=@kind"
)
_FROZEN_SHARD_DUE_SQL = (
    "SELECT "  # noqa: S608 - frozen literal columns
    + ", ".join(PARENT_OUTBOX_COLUMNS)
    + " FROM tr_settle_outbox@{FORCE_INDEX=tr_settle_outbox_due_v2} "
    "WHERE queue_shard IS NOT NULL AND queue_shard=@shard "
    "AND next_attempt_at IS NOT NULL AND status='pending' AND next_attempt_at <= @now "
    "AND (leased_until IS NULL OR leased_until < @now) "
    "ORDER BY next_attempt_at LIMIT @limit"
)
_FROZEN_SIBLING_SQL = (
    "EXISTS (SELECT 1 FROM tr_settle_outbox s WHERE s.authorization_id=@aid "
    "AND s.intent_kind != @kind AND s.status IN ('pending', 'dead'))"
)
_FROZEN_DONE_AUTH_RETENTION_SQL = (
    f"UPDATE tr_gateway_authorization SET terminal_at=IF({_FROZEN_SIBLING_SQL}, NULL, @now) "  # noqa: S608
    f"WHERE authorization_id=@record_id AND IF({_FROZEN_SIBLING_SQL}, terminal_at IS NOT NULL, "
    "settled=true AND terminal_at IS NULL AND NOT EXISTS "
    "(SELECT 1 FROM tr_settle_outbox o "
    "WHERE o.authorization_id = tr_gateway_authorization.authorization_id "
    "AND o.status IN ('pending', 'dead')))"
)
_FROZEN_DONE_RES_RETENTION_SQL = (
    f"UPDATE tr_reservation SET terminal_at=IF({_FROZEN_SIBLING_SQL}, NULL, @now) "  # noqa: S608
    f"WHERE reservation_id=@record_id AND IF({_FROZEN_SIBLING_SQL}, terminal_at IS NOT NULL, "
    "settled=true AND terminal_at IS NULL AND NOT EXISTS "
    "(SELECT 1 FROM tr_settle_outbox o "
    "WHERE o.authorization_id = tr_reservation.authorization_id "
    "AND o.status IN ('pending', 'dead')))"
)
_FROZEN_API_KEY_READ_SQL = "SELECT body FROM tr_entities WHERE kind=@kind AND id=@id"
_FROZEN_SETTLED_AUTH_SQL = (
    "UPDATE tr_gateway_authorization SET settled=true, "
    "payload=TO_JSON_STRING(PARSE_JSON(CONCAT(SUBSTR(@payload,1,LENGTH(@payload)-1),"
    "IF(COALESCE(JSON_TYPE(IF(heartbeat_seq IS NULL,JSON_QUERY(PARSE_JSON(payload),'$.heartbeat_seq'),"
    "TO_JSON(heartbeat_seq))),'null')='null','',CONCAT(',\"heartbeat_seq\":',TO_JSON_STRING("
    "IF(heartbeat_seq IS NULL,JSON_QUERY(PARSE_JSON(payload),'$.heartbeat_seq'),TO_JSON(heartbeat_seq))))),"
    "IF(COALESCE(JSON_TYPE(IF(heartbeat_at IS NULL,JSON_QUERY(PARSE_JSON(payload),'$.heartbeat_at'),"
    "TO_JSON(FORMAT_TIMESTAMP(IF(MOD(UNIX_MICROS(heartbeat_at),1000000)=0,'%Y-%m-%dT%H:%M:%SZ',"
    "'%Y-%m-%dT%H:%M:%E6SZ'),heartbeat_at,'UTC')))),'null')='null','',CONCAT(',\"heartbeat_at\":',"
    "TO_JSON_STRING(IF(heartbeat_at IS NULL,JSON_QUERY(PARSE_JSON(payload),'$.heartbeat_at'),"
    "TO_JSON(FORMAT_TIMESTAMP(IF(MOD(UNIX_MICROS(heartbeat_at),1000000)=0,'%Y-%m-%dT%H:%M:%SZ',"
    "'%Y-%m-%dT%H:%M:%E6SZ'),heartbeat_at,'UTC')))))),"
    "IF(COALESCE(JSON_TYPE(IF(heartbeat_hash IS NULL,JSON_QUERY(PARSE_JSON(payload),'$.heartbeat_hash'),"
    "TO_JSON(heartbeat_hash))),'null')='null','',CONCAT(',\"heartbeat_hash\":',TO_JSON_STRING("
    "IF(heartbeat_hash IS NULL,JSON_QUERY(PARSE_JSON(payload),'$.heartbeat_hash'),TO_JSON(heartbeat_hash))))),"
    "IF(COALESCE(JSON_TYPE(IF(started_at IS NULL,JSON_QUERY(PARSE_JSON(payload),'$.started_at'),"
    "TO_JSON(FORMAT_TIMESTAMP(IF(MOD(UNIX_MICROS(started_at),1000000)=0,'%Y-%m-%dT%H:%M:%SZ',"
    "'%Y-%m-%dT%H:%M:%E6SZ'),started_at,'UTC')))),'null')='null','',CONCAT(',\"started_at\":',"
    "TO_JSON_STRING(IF(started_at IS NULL,JSON_QUERY(PARSE_JSON(payload),'$.started_at'),"
    "TO_JSON(FORMAT_TIMESTAMP(IF(MOD(UNIX_MICROS(started_at),1000000)=0,'%Y-%m-%dT%H:%M:%SZ',"
    "'%Y-%m-%dT%H:%M:%E6SZ'),started_at,'UTC')))))),"
    "IF(COALESCE(JSON_TYPE(IF(selected_endpoint_id IS NULL,"
    "JSON_QUERY(PARSE_JSON(payload),'$.selected_endpoint_id'),TO_JSON(selected_endpoint_id))),'null')='null','',"
    "CONCAT(',\"selected_endpoint_id\":',TO_JSON_STRING(IF(selected_endpoint_id IS NULL,"
    "JSON_QUERY(PARSE_JSON(payload),'$.selected_endpoint_id'),TO_JSON(selected_endpoint_id))))),"
    "IF(COALESCE(JSON_TYPE(IF(delivered_usage IS NULL,JSON_QUERY(PARSE_JSON(payload),'$.delivered_usage'),"
    "TO_JSON(delivered_usage))),'null')='null','',CONCAT(',\"delivered_usage\":',TO_JSON_STRING("
    "IF(delivered_usage IS NULL,JSON_QUERY(PARSE_JSON(payload),'$.delivered_usage'),TO_JSON(delivered_usage))))),"
    "'}'))), "
    "finalization_outcome=@finalization_outcome, finalized_cost_microdollars=@finalized_cost_microdollars, "
    "gateway_request_id=@gateway_request_id WHERE authorization_id=@authorization_id AND settled=false"
)
_FROZEN_CLAIM_RES_SQL = (
    "UPDATE tr_reservation SET settled=true, actual_micro=@actual, "
    "settled_usage_type=@sut, terminal_at=@terminal_at "
    "WHERE reservation_id=@rid AND settled=false"
)
_FROZEN_GEN_INSERT_SQL = (
    "INSERT INTO tr_generation ("
    "generation_id, workspace_id, key_hash, created_at, terminal_at, payload"
    ") VALUES ("
    "@generation_id, @workspace_id, @key_hash, @created_at, @terminal_at, @payload"
    ")"
)
_FROZEN_ACTIVITY_INSERT_SQL = (
    "INSERT INTO tr_operational_analytics_outbox "
    "(shard, commit_ts, event_kind, event_id, payload) "
    "VALUES (@shard, PENDING_COMMIT_TIMESTAMP(), @event_kind, @event_id, @payload)"
)
_FROZEN_BENCHMARK_INSERT_SQL = (
    "INSERT INTO tr_analytics_outbox "
    "(shard, commit_ts, event_id, payload) "
    "VALUES (@shard, PENDING_COMMIT_TIMESTAMP(), @event_id, @payload)"
)


def _frozen_canonical_hash(obj: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    ).hexdigest()


def _frozen_outbox_insert_types(*, async_metadata: bool) -> dict[str, Any]:
    pt = _ParamTypes
    types: dict[str, Any] = {
        "authorization_id": pt.STRING,
        "intent_kind": pt.STRING,
        "settle_origin": pt.STRING,
        "reservation_id": pt.STRING,
        "actual_cost_micro": pt.INT64,
        "selected_endpoint_id": pt.STRING,
        "model_id": pt.STRING,
        "selected_usage_type": pt.STRING,
        "settle_body": pt.STRING,
        "status": pt.STRING,
        "attempts": pt.INT64,
        "last_error": pt.STRING,
        "next_attempt_at": pt.TIMESTAMP,
        "lease_owner": pt.STRING,
        "leased_until": pt.TIMESTAMP,
        "created_at": pt.TIMESTAMP,
        "updated_at": pt.TIMESTAMP,
        "terminal_at": pt.TIMESTAMP,
        "auto_refill_workspace_id": pt.STRING,
        "auto_refill_status": pt.STRING,
        "auto_refill_attempts": pt.INT64,
        "auto_refill_last_error": pt.STRING,
        "auto_refill_next_attempt_at": pt.TIMESTAMP,
        "auto_refill_lease_owner": pt.STRING,
        "auto_refill_leased_until": pt.TIMESTAMP,
        "auto_refill_enqueued_at": pt.TIMESTAMP,
        "auto_refill_updated_at": pt.TIMESTAMP,
        "auto_refill_terminal_at": pt.TIMESTAMP,
    }
    if async_metadata:
        types.update({
            "async_version": pt.INT64,
            "workspace_id": pt.STRING,
            "snapshot_hash": pt.STRING,
            "payload_hash": pt.STRING,
        })
    return types


def _frozen_async_enqueue_batch(
    aid: str,
    rid: str,
    body: dict[str, Any],
    *,
    now: str = FIXED_ISO,
) -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
    """Frozen parent async-enqueue batch built independently of live SQL builders."""
    pt = _ParamTypes
    repair_body = json.dumps(
        {
            "authorization_id": aid,
            "selected_endpoint": ENDPOINT_ID,
            "actual_input_tokens": 90,
            "actual_output_tokens": 40,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
            "reasoning_tokens": 0,
            "route_type": "chat.completions",
            "streamed": False,
        },
        separators=(",", ":"),
    )
    insert_values: dict[str, Any] = {
        "authorization_id": aid,
        "intent_kind": "settle",
        "settle_origin": "typed",
        "reservation_id": rid,
        "actual_cost_micro": 306,
        "selected_endpoint_id": ENDPOINT_ID,
        "model_id": MODEL,
        "selected_usage_type": "Credits",
        "settle_body": repair_body,
        "status": "pending",
        "attempts": 0,
        "last_error": None,
        "next_attempt_at": now,
        "lease_owner": None,
        "leased_until": None,
        "created_at": now,
        "updated_at": now,
        "terminal_at": None,
        "auto_refill_workspace_id": None,
        "auto_refill_status": None,
        "auto_refill_attempts": 0,
        "auto_refill_last_error": None,
        "auto_refill_next_attempt_at": None,
        "auto_refill_lease_owner": None,
        "auto_refill_leased_until": None,
        "auto_refill_enqueued_at": None,
        "auto_refill_updated_at": None,
        "auto_refill_terminal_at": None,
        "async_version": 1,
        "workspace_id": "ws-v1",
        "snapshot_hash": _frozen_canonical_hash(body["billing_snapshot"]),
        "payload_hash": _frozen_canonical_hash(body["terminal"]),
    }
    return [
        (_FROZEN_ASYNC_OUTBOX_INSERT_SQL, insert_values, _frozen_outbox_insert_types(async_metadata=True)),
        (_FROZEN_AUTH_RETENTION_CLEAR_SQL, {"authorization_id": aid}, {"authorization_id": pt.STRING}),
        (_FROZEN_RES_RETENTION_CLEAR_SQL, {"rid": rid}, {"rid": pt.STRING}),
        (PARENT_ASYNC_ADMISSION_SQL, {"rid": rid, "aid": aid}, {"rid": pt.STRING, "aid": pt.STRING}),
    ]


def _frozen_older_enqueue_batch(
    aid: str,
    rid: str,
    *,
    now: str = FIXED_ISO,
    next_attempt_at: str = "2026-12-12T12:01:00Z",
) -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
    """Frozen parent older-wire enqueue batch built independently of live SQL builders."""
    pt = _ParamTypes
    settle_body = json.dumps(
        {
            "authorization_id": aid,
            "actual_input_tokens": 90,
            "actual_output_tokens": 40,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
            "reasoning_tokens": 0,
            "request_id": "req-zero-reap",
            "finish_reason": "stop",
            "status": "success",
            "streamed": False,
            "usage_estimated": False,
            "elapsed_seconds": 1.0,
            "selected_model": MODEL,
            "selected_endpoint": ENDPOINT_ID,
            "additional_cost_microdollars": 0,
        },
        separators=(",", ":"),
    )
    insert_values: dict[str, Any] = {
        "authorization_id": aid,
        "intent_kind": "settle",
        "settle_origin": "typed",
        "reservation_id": rid,
        "actual_cost_micro": 306,
        "selected_endpoint_id": ENDPOINT_ID,
        "model_id": MODEL,
        "selected_usage_type": "Credits",
        "settle_body": settle_body,
        "status": "pending",
        "attempts": 0,
        "last_error": None,
        "next_attempt_at": next_attempt_at,
        "lease_owner": None,
        "leased_until": None,
        "created_at": now,
        "updated_at": now,
        "terminal_at": None,
        "auto_refill_workspace_id": None,
        "auto_refill_status": None,
        "auto_refill_attempts": 0,
        "auto_refill_last_error": None,
        "auto_refill_next_attempt_at": None,
        "auto_refill_lease_owner": None,
        "auto_refill_leased_until": None,
        "auto_refill_enqueued_at": None,
        "auto_refill_updated_at": None,
        "auto_refill_terminal_at": None,
    }
    return [
        (_FROZEN_OLDER_OUTBOX_INSERT_SQL, insert_values, _frozen_outbox_insert_types(async_metadata=False)),
        (_FROZEN_AUTH_RETENTION_CLEAR_SQL, {"authorization_id": aid}, {"authorization_id": pt.STRING}),
        (_FROZEN_RES_RETENTION_CLEAR_SQL, {"rid": rid}, {"rid": pt.STRING}),
    ]


def _frozen_leased_finalize_batch(
    aid: str,
    rid: str,
    key_hash: str,
    *,
    request_id: str,
    elapsed_ms: int | None,
    route_type: str | None,
    speed_tps: float,
) -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
    """Frozen parent leased-finalize batch built independently of live SQL builders."""
    pt = _ParamTypes
    gid = "gen-3def079261ec5e4cb2e47991c51e15b3"
    bench_id = "bench-5a82b1d79bfa517d8e8bf07e76b3b746"
    tenant_id = hashlib.sha256(b"trustedrouter:workspace:ws-v1").hexdigest()
    key_id = hashlib.sha256(f"trustedrouter:api-key:{key_hash}".encode()).hexdigest()
    auth_payload = json.dumps(
        {
            "additional_cost_reservation_microdollars": 0,
            "app_id": "",
            "app_markup_basis_points": 0,
            "app_owner_user_id": "",
            "candidate_endpoint_ids": [ENDPOINT_ID],
            "candidate_model_ids": [MODEL],
            "created_at": FIXED_ISO,
            "credit_reservation_id": rid,
            "custom_model_markup_basis_points": 0,
            "custom_model_owner_user_id": "",
            "endpoint_id": ENDPOINT_ID,
            "estimated_microdollars": 500,
            "fastpath_end_of_life": "2099-01-01T00:00:00Z",
            "fastpath_envelope": "sealed-zero-reap",
            "finalization_outcome": "settled",
            "finalized_cached_input_tokens": 0,
            "finalized_cost_microdollars": 306,
            "finalized_generation_id": gid,
            "finalized_input_tokens": 90,
            "finalized_model_id": MODEL,
            "finalized_output_tokens": 40,
            "finalized_provider": "anthropic",
            "finalized_reasoning_tokens": 0,
            "finalized_region": "us-central1",
            "finalized_usage_type": "Credits",
            "id": aid,
            "key_hash": key_hash,
            "model_id": MODEL,
            "native_batch_eligible": False,
            "provider": "anthropic",
            "receipt_fee_basis_points": 0,
            "region": "us-central1",
            "requested_model_id": MODEL,
            "settled": True,
            "settlement": "local",
            "usage_type": "Credits",
            "workspace_id": "ws-v1",
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    gen_payload = json.dumps(
        {
            "app": "TrustedRouter Gateway",
            "app_categories": [],
            "app_id": "",
            "app_markup_microdollars": 0,
            "cached_input_tokens": 0,
            "client_arch": None,
            "client_attempt": None,
            "client_failover_used": None,
            "client_lang": None,
            "client_os": None,
            "client_prev_elapsed_ms": None,
            "client_prev_error_class": None,
            "client_prev_host": None,
            "client_prev_outcome": None,
            "client_runtime": None,
            "client_sdk": None,
            "client_sdk_version": None,
            "client_since_first_ms": None,
            "client_source": None,
            "client_stream": None,
            "client_timeout_ms": None,
            "created_at": FIXED_ISO,
            "custom_model_id": None,
            "custom_model_markup_microdollars": 0,
            "elapsed_milliseconds": elapsed_ms,
            "finish_reason": "stop",
            "first_token_milliseconds": None,
            "gateway_request_id": None,
            "http_referer": None,
            "id": gid,
            "key_hash": key_hash,
            "model": MODEL,
            "operator_cost_microdollars": None,
            "provider": "anthropic",
            "provider_name": "Anthropic",
            "reasoning_tokens": 0,
            "region": "us-central1",
            "request_id": request_id,
            "requested_model": MODEL,
            "route_type": route_type,
            "session_id": None,
            "settled_from": None,
            "speed_tokens_per_second": speed_tps,
            "status": "success",
            "streamed": False,
            "synthetic": False,
            "tags": {},
            "tokens_completion": 40,
            "tokens_prompt": 90,
            "total_cost_microdollars": 306,
            "ttfb_milliseconds": None,
            "usage_estimated": False,
            "usage_type": "Credits",
            "user": None,
            "video_aspect_ratio": None,
            "video_duration_seconds": None,
            "video_generate_audio": None,
            "video_input_mode": None,
            "video_resolution": None,
            "workspace_id": "ws-v1",
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    activity_payload_str = json.dumps(
        {
            "app": "TrustedRouter Gateway",
            "app_categories": [],
            "app_id": None,
            "app_markup_microdollars": 0,
            "cached_input_tokens": 0,
            "client_arch": None,
            "client_attempt": None,
            "client_failover_used": None,
            "client_lang": None,
            "client_os": None,
            "client_prev_elapsed_ms": None,
            "client_prev_error_class": None,
            "client_prev_host": None,
            "client_prev_outcome": None,
            "client_runtime": None,
            "client_sdk": None,
            "client_sdk_version": None,
            "client_since_first_ms": None,
            "client_source": None,
            "client_stream": None,
            "client_timeout_ms": None,
            "created_at": FIXED_ISO,
            "custom_model_markup_microdollars": 0,
            "elapsed_milliseconds": elapsed_ms,
            "finish_reason": "stop",
            "first_token_milliseconds": None,
            "gateway_request_id": None,
            "generation_id": gid,
            "http_referer": None,
            "key_id": key_id,
            "model": MODEL,
            "provider": "anthropic",
            "provider_name": "Anthropic",
            "reasoning_tokens": 0,
            "region": "us-central1",
            "request_id": request_id,
            "requested_model": MODEL,
            "session_id": None,
            "speed_tokens_per_second": speed_tps,
            "status": "success",
            "streamed": False,
            "synthetic": False,
            "tags": {},
            "tenant_id": tenant_id,
            "tokens_completion": 40,
            "tokens_prompt": 90,
            "total_cost_microdollars": 306,
            "ttfb_milliseconds": None,
            "usage_estimated": False,
            "usage_type": "Credits",
            "user": None,
            "workspace_id": "ws-v1",
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    bench_obj: dict[str, Any] = {
        "app": "TrustedRouter Gateway",
        "created_at": FIXED_ISO,
        "finish_reason": "stop",
        "id": bench_id,
        "input_tokens": 90,
        "model": MODEL,
        "output_tokens": 40,
        "provider": "anthropic",
        "provider_name": "Anthropic",
        "region": "us-central1",
        "source": "organic",
        "status": "success",
        "streamed": False,
        "total_cost_microdollars": 306,
        "usage_type": "Credits",
        "workspace_id": "ws-v1",
    }
    if elapsed_ms is not None:
        bench_obj["elapsed_milliseconds"] = elapsed_ms
        bench_obj["speed_tokens_per_second"] = speed_tps
    if route_type is not None:
        bench_obj["route_type"] = route_type
    bench_payload = json.dumps(bench_obj, sort_keys=True, separators=(",", ":"))
    return [
        (
            _FROZEN_SETTLED_AUTH_SQL,
            {
                "authorization_id": aid,
                "payload": auth_payload,
                "finalization_outcome": "settled",
                "finalized_cost_microdollars": 306,
                "gateway_request_id": None,
            },
            {
                "authorization_id": pt.STRING,
                "payload": pt.STRING,
                "finalization_outcome": pt.STRING,
                "finalized_cost_microdollars": pt.INT64,
                "gateway_request_id": pt.STRING,
            },
        ),
        (
            _FROZEN_CLAIM_RES_SQL,
            {"rid": rid, "actual": 0, "sut": "Credits", "terminal_at": None},
            {"rid": pt.STRING, "actual": pt.INT64, "sut": pt.STRING, "terminal_at": pt.TIMESTAMP},
        ),
        (
            _FROZEN_GEN_INSERT_SQL,
            {
                "generation_id": gid,
                "workspace_id": "ws-v1",
                "key_hash": key_hash,
                "created_at": FIXED_NOW,
                "terminal_at": FIXED_NOW,
                "payload": gen_payload,
            },
            {
                "generation_id": pt.STRING,
                "workspace_id": pt.STRING,
                "key_hash": pt.STRING,
                "created_at": pt.TIMESTAMP,
                "terminal_at": pt.TIMESTAMP,
                "payload": pt.STRING,
            },
        ),
        (
            _FROZEN_ACTIVITY_INSERT_SQL,
            {"shard": 10, "event_kind": "activity", "event_id": gid, "payload": activity_payload_str},
            {"shard": pt.INT64, "event_kind": pt.STRING, "event_id": pt.STRING, "payload": pt.STRING},
        ),
        (
            _FROZEN_BENCHMARK_INSERT_SQL,
            {"shard": 3, "event_id": bench_id, "payload": bench_payload},
            {"shard": pt.INT64, "event_id": pt.STRING, "payload": pt.STRING},
        ),
    ]


def _parent_auth_read_entry(
    authorization_id: str, *, cls_name: str = "_FakeSnapshot",
) -> tuple[str, str, tuple[Any, ...], dict[str, Any]]:
    return (
        cls_name,
        "execute_sql",
        (PARENT_READ_AUTH_SQL,),
        {
            "params": {"authorization_id": authorization_id},
            "param_types": {"authorization_id": _ParamTypes.STRING},
        },
    )


def _outbox_get_entry(authorization_id: str, kind: str = "settle") -> tuple[str, str, tuple[Any, ...], dict[str, Any]]:
    return (
        "_FakeSnapshot",
        "execute_sql",
        (PARENT_OUTBOX_GET_SQL,),
        {
            "params": {"aid": authorization_id, "kind": kind},
            "param_types": {"aid": _ParamTypes.STRING, "kind": _ParamTypes.STRING},
        },
    )


def _assert_zero_reap_records(
    env: _Env,
    *,
    money_before: tuple[dict[str, Any], dict[str, Any], dict[int, dict[str, Any]]],
    expected_gateway_request_id: str | None = None,
    allow_reservation_terminal_at: bool = False,
) -> None:
    res_before, credit_before, key_before = money_before
    aid = env.auth.id
    expected_gid = generation_id_for_authorization(aid)

    gens = _generations(env.db)
    assert len(gens) == 1
    assert (gens[0]["id"], gens[0]["total_cost_microdollars"], gens[0]["tokens_prompt"], gens[0]["tokens_completion"], gens[0]["model"], gens[0]["provider"]) == (expected_gid, 0, 90, 40, MODEL, "anthropic")

    acts = _activities(env.db, env.auth.workspace_id)
    assert len(acts) == 1 and acts[0]["generation_id"] == expected_gid and acts[0]["total_cost_microdollars"] == 0

    benches = _benchmarks(env.db)
    assert len(benches) == 1 and (benches[0]["total_cost_microdollars"], benches[0]["input_tokens"], benches[0]["output_tokens"]) == (0, 90, 40)

    raw = env.db.gateway_authorizations[aid]
    assert (raw["settled"], raw["finalization_outcome"], raw["finalized_cost_microdollars"], raw["finalized_generation_id"], raw["zero_reap_at"]) == (True, "refunded", 0, expected_gid, FIXED_NOW)
    raw_payload = json.loads(raw["payload"])
    assert "zero_reap_at" not in raw_payload
    assert (raw_payload["finalized_generation_id"], raw_payload["finalization_outcome"], raw_payload["finalized_cost_microdollars"], raw_payload["finalized_usage_type"]) == (expected_gid, "refunded", 0, "Credits")

    stored = env.store.get_gateway_authorization(aid)
    assert stored is not None
    assert (stored.settled, stored.finalization_outcome, stored.finalized_cost_microdollars, stored.finalized_usage_type, stored.zero_reap_at) == (True, "refunded", 0, "Credits", FIXED_ISO)
    assert (stored.finalized_generation_id, stored.finalized_model_id, stored.finalized_provider, stored.finalized_region) == (expected_gid, MODEL, "anthropic", env.auth.region)
    assert (stored.finalized_input_tokens, stored.finalized_output_tokens, stored.finalized_reasoning_tokens, stored.finalized_cached_input_tokens) == (90, 40, 0, 0)
    if expected_gateway_request_id is not None:
        assert stored.gateway_request_id == raw["gateway_request_id"] == expected_gateway_request_id

    assert _key_usage_snapshot(env.db, env.key.hash) == key_before
    assert env.db.typed[CREDIT_BALANCE_TABLE][(env.auth.workspace_id, 0)] == credit_before
    assert stored.credit_reservation_id is not None
    res_after = dict(env.db.reservations[stored.credit_reservation_id])
    if allow_reservation_terminal_at:
        res_after["terminal_at"] = res_before["terminal_at"]
    assert res_after == res_before


# -- Step 1: reading zero_reap_at and typed finalized_generation_id -----------


def test_read_zero_reap_at_and_finalized_generation_id_typed_and_payload_fallback() -> None:
    store, db = make_fake_store(request_record_write_mode="typed")
    auth = GatewayAuthorization(
        id="gwa-read-test-1", workspace_id="ws-read", key_hash="kh-read", model_id=MODEL,
        provider="anthropic", usage_type=UsageType.CREDITS, estimated_microdollars=100,
        credit_reservation_id="res-read-1",
    )
    sql, params, types = gateway_authorization_insert_statement(_ParamTypes, auth, created_at=FIXED_NOW)
    db.run_in_transaction(lambda tx: tx.execute_update(sql, params=params, param_types=types))

    # Pre-release row: finalized_generation_id in payload only, typed NULL.
    _mark_row(db, auth.id, mark=False, outcome="settled", cost_micro=50, generation_id="gen-old")
    reread = store.get_gateway_authorization(auth.id)
    assert reread is not None and reread.finalized_generation_id == "gen-old" and reread.zero_reap_at is None

    # Spoofed payload zero_reap_at is ignored while typed zero_reap_at is NULL.
    raw = db.gateway_authorizations[auth.id]
    raw["payload"] = json_body({**json.loads(raw["payload"]), "zero_reap_at": FIXED_ISO})
    reread = store.get_gateway_authorization(auth.id)
    assert reread is not None and reread.zero_reap_at is None

    # Non-NULL typed finalized_generation_id wins; typed zero_reap_at formats UTC Z.
    raw["finalized_generation_id"] = "gen-typed-wins"
    raw["zero_reap_at"] = FIXED_NOW
    reread = store.get_gateway_authorization(auth.id)
    assert reread is not None and reread.finalized_generation_id == "gen-typed-wins" and reread.zero_reap_at == FIXED_ISO

    # Empty-payload fallback still reads both typed columns.
    raw["payload"] = ""
    with db.snapshot() as reader:
        fallback = read_gateway_authorization(reader, _ParamTypes, auth.id)
    assert fallback is not None and fallback.finalized_generation_id == "gen-typed-wins" and fallback.zero_reap_at == FIXED_ISO


# -- Rollback tests (plan section 4.4) ----------------------------------------


def _mark_via_refund(env: _Env, monkeypatch: pytest.MonkeyPatch) -> None:
    """Record the zero-reap mark through the refund path rather than seeding it."""
    from tests.test_fastpath_streams_terminals import ZERO_REAP

    env.db.now = FIXED_NOW
    env.fleet.answers["/v1/refund"] = (200, ZERO_REAP)
    refund_body = copy.deepcopy(env.body)
    refund_body["terminal"].update(terminal_kind="refund", charge_micro=0)
    prev_mode = env.cfg.async_settle_handoff_mode
    env.cfg.async_settle_handoff_mode = "outbox"
    try:
        accepted = call(env.pair, refund_body, synchronous=False, monkeypatch=monkeypatch)
        assert accepted.status_code == 202
    finally:
        env.cfg.async_settle_handoff_mode = prev_mode
    settle_row = env.db.settle_outbox.get((env.auth.id, "settle"))
    saved_settle_due = settle_row["next_attempt_at"] if settle_row is not None else None
    if settle_row is not None and settle_row.get("status") == "pending":
        settle_row["next_attempt_at"] = "2099-01-01T00:00:00Z"
    env.db.settle_outbox[(env.auth.id, "refund")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
    _drain_async(concurrency=1)
    if settle_row is not None:
        settle_row["next_attempt_at"] = saved_settle_due
    assert env.db.settle_outbox[(env.auth.id, "refund")]["status"] == "done"
    stored = env.store.get_gateway_authorization(env.auth.id)
    assert stored is not None and stored.settled and stored.finalization_outcome == "refunded"
    assert stored.zero_reap_at == FIXED_ISO and stored.finalized_generation_id is None


def test_rollback_zero_reap_refund_then_delayed_older_wire_settle(monkeypatch: pytest.MonkeyPatch) -> None:
    env = _setup_env(monkeypatch, with_trace=True)
    _mark_via_refund(env, monkeypatch)
    env.fleet.seen.clear()
    money_before = env.money_snapshot()

    assert env.run_path("older") == {
        "authorization_id": env.auth.id, "settled": False, "already_settled": True,
        "disposition": "already_finalized", "finalization_outcome": "refunded",
        "cost": 0.0, "cost_microdollars": 0,
    }
    assert env.fleet.seen == [], "zero-reap settle must not ask the lease"
    _assert_zero_reap_records(env, money_before=money_before, expected_gateway_request_id=TRACE_ID)
    by_trace = env.store.get_gateway_authorization_by_gateway_request_id(TRACE_ID)
    assert by_trace is not None and by_trace.finalization_outcome == "refunded"
    assert by_trace.finalized_generation_id == generation_id_for_authorization(env.auth.id)


@pytest.mark.parametrize("mode", ["sync", "outbox_then_sync", "memory"])
def test_rollback_zero_reap_refund_then_delayed_async_v1_settle(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    env = _setup_env(monkeypatch, handoff_mode="memory" if mode == "memory" else "outbox")
    _mark_via_refund(env, monkeypatch)
    env.fleet.seen.clear()
    money_before = env.money_snapshot()

    if mode == "outbox_then_sync":
        first = call(env.pair, env.body, synchronous=False)
        first_data = json.loads(first.body)["data"]
        assert first.status_code == 200 and first_data["acceptance"]["status"] == "sync_required"
        assert first_data["reason"] == "reservation_not_open"
    if mode in ("sync", "outbox_then_sync"):
        resp = env.run_path("async_sync")
        view = json.loads(resp.body)["data"]["trusted_router_settlement"]
        assert resp.status_code == 200 and view["settlement_status"] == "refunded" and view["cost_microdollars"] == 0
    else:
        env.run_path("memory")

    assert env.fleet.seen == [], "zero-reap settle must not ask the lease"
    _assert_zero_reap_records(
        env, money_before=money_before, allow_reservation_terminal_at=(mode == "memory")
    )


@pytest.mark.parametrize("drain_mode", ["legacy_drain", "fast_worker"])
def test_rollback_zero_reap_refund_then_delayed_drained_settle(monkeypatch: pytest.MonkeyPatch, drain_mode: str) -> None:
    env = _setup_env(monkeypatch)
    if drain_mode == "legacy_drain":
        # Enqueue a genuine older-wire frozen intent (async_version=None) by
        # having the lease defer on the initial older-wire attempt.
        env.fleet.answers["/v1/settle"] = (200, {"Status": "recorded"})
        deferred = env.run_path("older")
        assert deferred["disposition"] == "intent_durable"
        assert env.db.settle_outbox[(env.auth.id, "settle")].get("async_version") is None
    else:
        assert call(env.pair, env.body, synchronous=False).status_code == 202
        assert env.db.settle_outbox[(env.auth.id, "settle")]["async_version"] == 1
    _mark_via_refund(env, monkeypatch)
    assert env.db.gateway_authorizations[env.auth.id]["terminal_at"] is None
    env.fleet.seen.clear()
    outbox_row = env.db.settle_outbox[(env.auth.id, "settle")]
    outbox_row["next_attempt_at"] = "2020-01-01T00:00:00Z"
    money_before = env.money_snapshot()

    if drain_mode == "legacy_drain":
        result = settle_outbox_drain.drain_settle_outbox(10)
        assert result["recovered_micro"] == 0 and result["outcomes"]["already_settled_with_charge"] == 1
    else:
        assert _drain_async(concurrency=1)["outcomes"]["already_settled_with_charge"] == 1

    assert env.fleet.seen == [], "drained zero-reap settle must not ask the lease"
    assert env.db.settle_outbox[(env.auth.id, "settle")]["status"] == "done"
    assert env.db.gateway_authorizations[env.auth.id]["terminal_at"] is not None
    _assert_zero_reap_records(env, money_before=money_before, allow_reservation_terminal_at=True)


def test_async_v1_transient_zero_reap_store_failure_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    original = storage_gcp.SpannerStore.typed_record_zero_reap_settle

    env = _setup_env(monkeypatch)
    env.mark_settled(mark=True)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(storage_gcp.SpannerStore, "typed_record_zero_reap_settle", lambda *_a, **_kw: (_ for _ in ()).throw(DeadlineExceeded("spanner")))
        with pytest.raises(HTTPException) as caught:
            env.run_path("async_sync")
        assert caught.value.status_code == 503
    assert _generations(env.db) == []

    env_m = _setup_env(monkeypatch, handoff_mode="memory")
    env_m.mark_settled(mark=True)
    clock = Clock()
    writer = async_memory.MemoryHandoff(clock=clock)
    writer.thread = ParkedThread()
    env_m.rt.memory = writer
    assert call(env_m.pair, env_m.body, synchronous=False).status_code == 202
    real_enqueue = storage_gcp_async_settle.enqueue
    enqueue_attempts = {"n": 0}

    def flaky_enqueue(*args: Any, **kwargs: Any) -> Any:
        enqueue_attempts["n"] += 1
        if enqueue_attempts["n"] == 1:
            raise DeadlineExceeded("spanner")
        return real_enqueue(*args, **kwargs)

    with pytest.MonkeyPatch.context() as patch, writer_clock(monkeypatch, clock):
        from trusted_router.services import async_settle_handler as async_handler

        patch.setattr(async_handler, "enqueue", flaky_enqueue)
        assert writer.write_once() and len(writer.index) == 1 and not env_m.db.settle_outbox
        clock.value += 0.2
        assert writer.write_once()
    assert not writer.index and (env_m.auth.id, "settle") in env_m.db.settle_outbox
    env_m.db.settle_outbox[(env_m.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
    attempts = {"n": 0}

    def flaky(self: Any, *args: Any, **kwargs: Any) -> Any:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise DeadlineExceeded("spanner")
        return original(self, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(storage_gcp.SpannerStore, "typed_record_zero_reap_settle", flaky)
        assert _drain_async(concurrency=1)["outcomes"]["park_typed_unavailable"] == 1
        assert _generations(env_m.db) == []
        env_m.db.settle_outbox[(env_m.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
        assert _drain_async(concurrency=1)["outcomes"]["already_settled_with_charge"] == 1
    assert len(_generations(env_m.db)) == 1


# -- Retries, cross-wire retries, and races -----------------------------------


@pytest.mark.parametrize(
    ("first_path", "second_path"),
    [
        ("older", "older"), ("async_sync", "async_sync"), ("drained", "drained"),
        ("older", "async_sync"), ("async_sync", "older"), ("older", "drained"),
        ("drained", "older"), ("memory", "older"),
    ],
)
def test_zero_reap_settle_retried_writes_one_generation_and_activity_row(
    monkeypatch: pytest.MonkeyPatch, first_path: str, second_path: str,
) -> None:
    env = _setup_env(monkeypatch, handoff_mode="memory" if "memory" in (first_path, second_path) else "outbox")
    if "drained" in (first_path, second_path):
        assert call(env.pair, env.body, synchronous=False).status_code == 202
    env.mark_settled(mark=True)
    env.fleet.seen.clear()

    def run_and_check(path: str) -> None:
        res = env.run_path(path)
        if path == "older":
            assert (res["finalization_outcome"], res["cost_microdollars"], res["settled"], res["already_settled"]) == ("refunded", 0, False, True)
        elif path == "async_sync":
            view = json.loads(res.body)["data"]["trusted_router_settlement"]
            assert res.status_code == 200 and view["settlement_status"] == "refunded" and view["cost_microdollars"] == 0

    run_and_check(first_path)
    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (1, 1, 1)

    updates_before = env.db.transaction_execute_update_calls
    run_and_check(second_path)
    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (1, 1, 1)
    if second_path in ("older", "async_sync"):
        assert env.db.transaction_execute_update_calls == updates_before
    assert env.fleet.seen == []


def test_zero_reap_settle_race_loser_writes_nothing_and_answers_same(monkeypatch: pytest.MonkeyPatch) -> None:
    env = _setup_env(monkeypatch, with_trace=True)
    env.mark_settled(mark=True)
    env.fleet.seen.clear()

    env.db._ready_barrier = threading.Barrier(2, action=lambda: setattr(env.db, "_ready_barrier", None))
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            answers = list(pool.map(lambda _: env.run_path("older"), range(2)))
    finally:
        env.db._ready_barrier = None

    expected = {
        "authorization_id": env.auth.id, "settled": False, "already_settled": True,
        "disposition": "already_finalized", "finalization_outcome": "refunded",
        "cost": 0.0, "cost_microdollars": 0,
    }
    assert answers == [expected, expected]
    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (1, 1, 1)


# -- No key usage booked ------------------------------------------------------


@pytest.mark.parametrize("path", ["older", "async_sync", "drained", "memory"])
def test_zero_reap_settle_books_no_key_usage(monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    env = _setup_env(monkeypatch, handoff_mode="memory" if path == "memory" else "outbox")
    for shard in range(4):
        env.db.typed[KEY_LIMIT_TABLE][(env.key.hash, shard)] = {
            "key_hash": env.key.hash, "shard": shard, "usage": 0, "byok_usage": 0, "reserved": 0,
            "day_usage": 0, "week_usage": 0, "month_usage": 0,
            "day_start": FIXED_NOW, "week_start": FIXED_NOW, "month_start": FIXED_NOW,
        }
    key_before = _key_usage_snapshot(env.db, env.key.hash)
    if path == "drained":
        assert call(env.pair, env.body, synchronous=False).status_code == 202
    env.mark_settled(mark=True)

    env.run_path(path)
    assert len(_generations(env.db)) == 1
    assert _key_usage_snapshot(env.db, env.key.hash) == key_before


# -- Replay after generation row deleted by retention -------------------------


@pytest.mark.parametrize("path", ["older", "async_sync", "memory", "drained", "storage"])
def test_zero_reap_settle_replayed_after_its_generation_is_deleted(monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    env = _setup_env(monkeypatch, handoff_mode="memory" if path == "memory" else "outbox")
    if path == "drained":
        assert call(env.pair, env.body, synchronous=False).status_code == 202
    env.mark_settled(mark=True, terminal_at=None)

    # A sibling pending refund intent exists before retention deletes tr_generation,
    # keeping the authorization row alive while the generation row expires.
    env.enqueue_intent(intent_kind="refund", due_now=False, delay_seconds=3600)
    env.run_path("older")
    expected_gid = generation_id_for_authorization(env.auth.id)
    assert expected_gid in env.db.generation_records

    del env.db.generation_records[expected_gid]
    stored = env.store.get_gateway_authorization(env.auth.id)
    assert stored is not None and stored.finalized_generation_id == expected_gid

    if path == "storage":
        assert env.store.typed_record_zero_reap_settle(env.auth.id, generation=env.sample_generation(), now=FIXED_NOW) is None
    else:
        res = env.run_path(path)
        if path == "older":
            assert res["finalization_outcome"] == "refunded" and res["cost_microdollars"] == 0
        elif path == "async_sync":
            assert json.loads(res.body)["data"]["trusted_router_settlement"]["settlement_status"] == "refunded"
        elif path == "drained":
            assert env.db.settle_outbox[(env.auth.id, "settle")]["status"] == "done"

    assert env.db.generation_records == {} and len(_activities(env.db, "ws-v1")) == 1 and len(_benchmarks(env.db)) == 1


@pytest.mark.parametrize("had_generation", [False, True], ids=["unrecorded", "recorded"])
@pytest.mark.parametrize("path", ["storage", "older", "async_sync"])
def test_zero_reap_mark_goes_with_deleted_authorization_row(
    monkeypatch: pytest.MonkeyPatch,
    had_generation: bool,
    path: str,
) -> None:
    """When Spanner deletes a zero-reaped authorization row past its 30-day
    retention, its zero-reap mark goes with it and later settle calls write and
    bill nothing."""
    env = _setup_env(monkeypatch)
    env.mark_settled(mark=True, terminal_at=FIXED_NOW)
    expected_gid = generation_id_for_authorization(env.auth.id)
    if had_generation:
        env.run_path("older")
        assert expected_gid in env.db.generation_records
    assert env.auth.credit_reservation_id is not None
    assert env.db.gateway_authorizations[env.auth.id]["terminal_at"] is not None

    # Simulate Spanner deleting the settled authorization, reservation, and generation rows.
    del env.db.gateway_authorizations[env.auth.id]
    del env.db.reservations[env.auth.credit_reservation_id]
    env.db.generation_records.pop(expected_gid, None)
    env.fleet.seen.clear()

    credit_before = copy.deepcopy(env.db.typed[CREDIT_BALANCE_TABLE][(env.auth.workspace_id, 0)])
    key_before = _key_usage_snapshot(env.db, env.key.hash)
    events = ("operational_analytics_outbox", "analytics_outbox", "settle_outbox")
    events_before = {name: copy.deepcopy(getattr(env.db, name)) for name in events}

    if path == "storage":
        assert (
            env.store.typed_record_zero_reap_settle(
                env.auth.id, generation=env.sample_generation(), now=FIXED_NOW,
            )
            is None
        )
    elif path == "older":
        with pytest.raises(HTTPException) as exc_info:
            gateway._settle_gateway_authorization(env.older_body, success=True, settings=env.cfg)
        assert exc_info.value.status_code == 404
    else:
        with pytest.raises(HTTPException) as exc_info:
            call(env.pair, env.body, synchronous=True)
        assert exc_info.value.status_code == 503

    assert env.db.gateway_authorizations == {}
    assert env.db.reservations == {}
    assert env.db.generation_records == {}
    assert {name: getattr(env.db, name) for name in events} == events_before
    assert env.db.typed[CREDIT_BALANCE_TABLE][(env.auth.workspace_id, 0)] == credit_before
    assert _key_usage_snapshot(env.db, env.key.hash) == key_before
    assert env.fleet.seen == []


# -- Settled rows WITHOUT the mark behave byte-for-byte as today --------------


def _expected_unmarked_trace_and_rpcs(
    env: _Env, path: str,
) -> tuple[list[tuple[str, str, tuple[Any, ...], dict[str, Any]]], dict[str, int], int, int]:
    aid = env.auth.id
    rid = env.auth.credit_reservation_id
    assert rid is not None
    pt = _ParamTypes
    auth_read = _parent_auth_read_entry(aid)
    outbox_get = _outbox_get_entry(aid, "settle")
    done_params = {"aid": aid, "kind": "settle", "lease_owner": None, "now": FIXED_ISO, "status": "done"}
    done_types = {"aid": pt.STRING, "kind": pt.STRING, "lease_owner": pt.STRING, "now": pt.TIMESTAMP, "status": pt.STRING}
    if path == "older":
        return (
            [auth_read, auth_read],
            {
                "snapshot_execute_sql_calls": 2, "transaction_execute_sql_calls": 0,
                "transaction_execute_update_calls": 0, "transaction_batch_update_calls": 0,
                "commits": 0, "rollback_calls": 0,
            },
            2,
            0,
        )
    if path == "async_sync":
        return (
            [
                outbox_get, outbox_get, outbox_get, auth_read, outbox_get,
                ("_FakeTransaction", "execute_sql", (_FROZEN_DONE_ROW_SQL,), {"params": done_params, "param_types": done_types}),
                ("_FakeTransaction", "execute_update", (_FROZEN_DONE_ROW_SQL,), {"params": done_params, "param_types": done_types}),
                ("_FakeTransaction", "execute_sql", (_FROZEN_DONE_MISS_SQL,), {"params": {"aid": aid, "kind": "settle"}, "param_types": {"aid": pt.STRING, "kind": pt.STRING}}),
                auth_read,
            ],
            {
                "snapshot_execute_sql_calls": 6, "transaction_execute_sql_calls": 2,
                "transaction_execute_update_calls": 0, "transaction_batch_update_calls": 0,
                "commits": 1, "rollback_calls": 0,
            },
            2,
            0,
        )
    if path == "memory":
        stmts = _frozen_async_enqueue_batch(aid, rid, env.body, now=FIXED_ISO)
        trace: list[tuple[str, str, tuple[Any, ...], dict[str, Any]]] = [
            ("_FakeTransaction", "batch_update", (stmts,), {}),
            *[
                ("_FakeTransaction", "execute_update", (sql,), {"params": params, "param_types": types})
                for sql, params, types in stmts
            ],
        ]
        return (
            trace,
            {
                "snapshot_execute_sql_calls": 0, "transaction_execute_sql_calls": 0,
                "transaction_execute_update_calls": 0, "transaction_batch_update_calls": 1,
                "commits": 0, "rollback_calls": 1,
            },
            0,
            2,
        )
    if path == "drained":
        shard_of = env.db.settle_outbox[(aid, "settle")]["queue_shard"]
        # drain_pass scans shards 0..shard_of, claims & resolves on shard_of
        # (resetting empty=0), then scans 16 more shards until empty == 16.
        def _shard_read(s: int) -> tuple[str, str, tuple[Any, ...], dict[str, Any]]:
            return (
                "_FakeSnapshot", "execute_sql", (_FROZEN_SHARD_DUE_SQL,),
                {
                    "params": {"shard": s, "now": FIXED_ISO, "limit": 2},
                    "param_types": {"shard": pt.INT64, "now": pt.TIMESTAMP, "limit": pt.INT64},
                    "timeout": 0.2, "retry": None, "request_options": {"priority": "PRIORITY_LOW"},
                },
            )

        before_claim = [_shard_read(s) for s in range(shard_of + 1)]
        after_claim = [_shard_read((shard_of + 1 + i) % 16) for i in range(16)]
        owner = "soworker_owner123"
        claim_sql = (
            "UPDATE tr_settle_outbox SET lease_owner=@owner, leased_until=@lease, "
            "updated_at=@now WHERE authorization_id=@aid AND intent_kind=@kind "
            "AND status='pending' AND (leased_until IS NULL OR leased_until < @now)"
        )
        claim_params = {
            "owner": owner, "lease": "2026-12-12T12:00:30Z", "now": FIXED_ISO, "aid": aid, "kind": "settle",
        }
        claim_types = {"owner": pt.STRING, "lease": pt.TIMESTAMP, "now": pt.TIMESTAMP, "aid": pt.STRING, "kind": pt.STRING}
        leased_done_params = {**done_params, "lease_owner": owner}
        retention_types = {"aid": pt.STRING, "kind": pt.STRING, "record_id": pt.STRING, "now": pt.TIMESTAMP}
        retention = [
            (_FROZEN_DONE_AUTH_RETENTION_SQL, {"aid": aid, "kind": "settle", "record_id": aid, "now": FIXED_ISO}, retention_types),
            (_FROZEN_DONE_RES_RETENTION_SQL, {"aid": aid, "kind": "settle", "record_id": rid, "now": FIXED_ISO}, retention_types),
        ]
        trace = [
            *before_claim,
            ("_FakeTransaction", "execute_update", (claim_sql,), {"params": claim_params, "param_types": claim_types}),
            auth_read,
            ("_FakeTransaction", "execute_sql", (_FROZEN_DONE_ROW_SQL,), {"params": leased_done_params, "param_types": done_types}),
            ("_FakeTransaction", "execute_update", (_FROZEN_DONE_ROW_SQL,), {"params": leased_done_params, "param_types": done_types}),
            ("_FakeTransaction", "batch_update", (retention,), {}),
            *[
                ("_FakeTransaction", "execute_update", (sql,), {"params": params, "param_types": types})
                for sql, params, types in retention
            ],
            *after_claim,
        ]
        return (
            trace,
            {
                "snapshot_execute_sql_calls": len(before_claim) + 1 + len(after_claim),
                "transaction_execute_sql_calls": 1,
                "transaction_execute_update_calls": 1,
                "transaction_batch_update_calls": 1,
                "commits": 2,
                "rollback_calls": 0,
            },
            1,
            0,
        )
    raise ValueError(f"unknown path: {path}")


@pytest.mark.parametrize(
    ("settled_kind", "outcome", "cost", "gen_id"),
    [
        ("ordinary_refund", "refunded", 0, None),
        ("release", "refunded", 0, None),
        ("snapshot_reap", "reaped_snapshot", 55, "gen-snapshot-1"),
        ("settled_charge", "settled", 306, "gen-settled-1"),
    ],
)
@pytest.mark.parametrize("path", ["older", "async_sync", "drained", "memory"])
def test_settled_row_without_mark_handled_byte_for_byte_as_today(
    monkeypatch: pytest.MonkeyPatch, settled_kind: str, outcome: str, cost: int, gen_id: str | None, path: str,
) -> None:
    env = _setup_env(monkeypatch, handoff_mode="memory" if path == "memory" else "outbox")
    if path == "drained":
        assert call(env.pair, env.body, synchronous=False).status_code == 202
        env.db.settle_outbox[(env.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
    env.mark_settled(mark=False, outcome=outcome, cost_micro=cost, generation_id=gen_id)
    monkeypatch.setattr(storage_gcp_settle_outbox, "_iso_now", lambda: FIXED_ISO)
    monkeypatch.setattr(
        storage_gcp_settle_outbox,
        "_iso_after_seconds",
        lambda s: (FIXED_NOW + dt.timedelta(seconds=s)).isoformat().replace("+00:00", "Z"),
    )
    monkeypatch.setattr(storage_gcp_settle_outbox.uuid, "uuid4", lambda: SimpleNamespace(hex="owner123"))
    monkeypatch.setattr(storage_gcp_async_settle, "_iso_now", lambda: FIXED_ISO)
    orig_worker_dt = settle_outbox_worker.dt

    class _WorkerDatetime(dt.datetime):
        @classmethod
        def now(cls, tz: dt.tzinfo | None = None) -> dt.datetime:
            return FIXED_NOW if tz is not None else FIXED_NOW.replace(tzinfo=None)

    monkeypatch.setattr(
        settle_outbox_worker,
        "dt",
        SimpleNamespace(datetime=_WorkerDatetime, timedelta=orig_worker_dt.timedelta, UTC=orig_worker_dt.UTC),
    )

    before = {
        k: copy.deepcopy(getattr(env.db, k))
        for k in ("gateway_authorizations", "reservations", "generation_records", "operational_analytics_outbox", "analytics_outbox", "typed", "settle_outbox")
    }
    rpc_before = [getattr(env.db, name) for name in _RPC_COUNTERS]
    trace = _record_full_trace(monkeypatch)

    if path == "older":
        res = env.run_path("older")
        assert (res["already_settled"], res["finalization_outcome"], res["cost_microdollars"], res["settled"]) == (True, outcome, cost, outcome in {"settled", "reaped_snapshot"})
    elif path == "async_sync":
        res = env.run_path("async_sync")
        view = json.loads(res.body)["data"]["trusted_router_settlement"]
        assert res.status_code == 200 and view["cost_microdollars"] == cost
        assert view["settlement_status"] == ("refunded" if outcome == "refunded" else "settled")
    elif path == "drained":
        from tests.drain_pass_clock import injected_pass_time

        cadence = settle_outbox_worker.WorkerCadence()
        cadence.next_health = float("inf")
        drain_cfg = async_settings(
            settle_outbox_enabled=True, settle_outbox_fast_drain_enabled=True,
            settle_outbox_pass_budget_seconds=2, settle_outbox_lease_seconds=30,
            settle_outbox_worker_concurrency=1, settle_outbox_claim_batch=4,
            settle_outbox_health_publish_interval_seconds=1,
        )
        with injected_pass_time(pytest.MonkeyPatch()):
            settle_outbox_worker.drain_pass(10, start_shard=0, settings=drain_cfg, cadence=cadence)
        assert env.db.settle_outbox[(env.auth.id, "settle")]["status"] == "done"
    else:
        env.run_path("memory")

    expected_trace, expected_rpcs, expected_read_norms, expected_mem_norms = _expected_unmarked_trace_and_rpcs(env, path)
    if path == "memory":
        # Normalize ONLY the memory-handoff settle admission predicate (0 extra RPCs).
        normalized_trace, mem_norms = normalize_zero_reap_memory_admission_trace(trace, parameter_types=_ParamTypes)
    else:
        normalized_trace, mem_norms = trace, 0
    normalized_trace, read_norms = normalize_zero_reap_read_trace(normalized_trace, parameter_types=_ParamTypes)
    assert read_norms == expected_read_norms
    assert mem_norms == expected_mem_norms
    assert normalized_trace == expected_trace
    if path != "drained":
        assert env.db.settle_outbox == before["settle_outbox"]
    assert _rpc_counts(env.db, rpc_before) == expected_rpcs

    for k in ("gateway_authorizations", "reservations", "generation_records", "operational_analytics_outbox", "analytics_outbox", "typed"):
        assert getattr(env.db, k) == before[k]


def test_unmarked_error_paths_preserve_parent_behavior(monkeypatch: pytest.MonkeyPatch) -> None:
    """Should-fixes 3, 4 and 6: complete frozen parent traces and RPC counts on
    unmarked error paths (transient read fault, closed reservation, dead
    duplicate, and ordinary unmarked refund lost races)."""
    from trusted_router.services import settle_outbox_apply

    monkeypatch.setattr(storage_models, "iso_now", lambda: FIXED_ISO)
    monkeypatch.setattr(storage_gcp_settle_outbox, "_iso_now", lambda: FIXED_ISO)
    monkeypatch.setattr(
        storage_gcp_settle_outbox,
        "_iso_after_seconds",
        lambda s: (FIXED_NOW + dt.timedelta(seconds=s)).isoformat().replace("+00:00", "Z"),
    )
    monkeypatch.setattr(storage_gcp_async_settle, "_iso_now", lambda: FIXED_ISO)
    orig_dt = storage_gcp.dt

    class _FixedDatetime(dt.datetime):
        @classmethod
        def now(cls, tz: dt.tzinfo | None = None) -> dt.datetime:
            return FIXED_NOW if tz is not None else FIXED_NOW.replace(tzinfo=None)

    monkeypatch.setattr(
        storage_gcp,
        "dt",
        SimpleNamespace(datetime=_FixedDatetime, timedelta=orig_dt.timedelta, UTC=orig_dt.UTC),
    )
    pt = _ParamTypes

    # 1. One transient auth read failure against an ordinary unmarked settled
    # refund in sync async-v1 still returns 200 refunded on finish's second read.
    env = _setup_env(monkeypatch)
    env.mark_settled(mark=False, outcome="refunded", cost_micro=0, generation_id=None)
    original_read = storage_gcp.SpannerStore.get_gateway_authorization
    reads = {"n": 0}

    def fail_first_read(self: Any, authorization_id: str) -> Any:
        reads["n"] += 1
        if reads["n"] == 1:
            raise DeadlineExceeded("transient read failure")
        return original_read(self, authorization_id)

    rpc_before_1 = [getattr(env.db, name) for name in _RPC_COUNTERS]
    with pytest.MonkeyPatch.context() as patch:
        trace_1 = _record_full_trace(patch)
        patch.setattr(storage_gcp.SpannerStore, "get_gateway_authorization", fail_first_read)
        resp = env.run_path("async_sync")
    assert resp.status_code == 200
    assert json.loads(resp.body) == {
        "data": {
            "acceptance": {
                "status": "duplicate",
                "payload_hash": _frozen_canonical_hash(env.body["terminal"]),
                "settlement_status": "refunded",
            },
            "trusted_router_settlement": {
                "v": 1,
                "settlement_id": f"{env.auth.id}.settle",
                "settlement_status": "refunded",
                "cost_microdollars": 0,
                "status_url": f"/v1/settlements/{env.auth.id}.settle",
                "poll_after_ms": None,
            },
        },
    }
    assert reads["n"] == 2
    norm_1, read_norms_1 = normalize_zero_reap_read_trace(trace_1, parameter_types=pt)
    assert read_norms_1 == 1
    outbox_get_1 = _outbox_get_entry(env.auth.id, "settle")
    park_read_sql = (
        "SELECT attempts, lease_owner, reservation_id FROM tr_settle_outbox "
        "WHERE authorization_id=@aid AND intent_kind=@kind AND status='pending'"
    )
    assert norm_1 == [
        outbox_get_1, outbox_get_1, outbox_get_1, outbox_get_1,
        (
            "_FakeTransaction",
            "execute_sql",
            (park_read_sql,),
            {"params": {"aid": env.auth.id, "kind": "settle"}, "param_types": {"aid": pt.STRING, "kind": pt.STRING}},
        ),
        _parent_auth_read_entry(env.auth.id),
    ]
    assert _rpc_counts(env.db, rpc_before_1) == {
        "snapshot_execute_sql_calls": 5,
        "transaction_execute_sql_calls": 1,
        "transaction_execute_update_calls": 0,
        "transaction_batch_update_calls": 0,
        "commits": 1,
        "rollback_calls": 0,
    }

    # 2. Closed unmarked reservation in memory handoff: zero auth reads, exact
    # frozen parent batch trace, drops immediately even when auth reads fail.
    env_m = _setup_env(monkeypatch, handoff_mode="memory")
    env_m.mark_settled(mark=False, outcome="refunded", cost_micro=0, generation_id=None)
    clock = Clock()
    writer = async_memory.MemoryHandoff(clock=clock)
    writer.thread = ParkedThread()
    env_m.rt.memory = writer
    assert call(env_m.pair, env_m.body, synchronous=False).status_code == 202
    auth_reads_called = {"n": 0}

    def forbid_read(self: Any, authorization_id: str) -> Any:
        auth_reads_called["n"] += 1
        raise DeadlineExceeded("must not read authorization on unmarked closed reservation")

    rpc_before_2 = [getattr(env_m.db, name) for name in _RPC_COUNTERS]
    with pytest.MonkeyPatch.context() as patch, writer_clock(monkeypatch, clock):
        trace_2 = _record_full_trace(patch)
        patch.setattr(storage_gcp.SpannerStore, "get_gateway_authorization", forbid_read)
        assert writer.write_once()
    assert auth_reads_called["n"] == 0
    assert not writer.index and writer.lost == 0
    assert not env_m.db.settle_outbox
    norm_2, mem_norms_2 = normalize_zero_reap_memory_admission_trace(trace_2, parameter_types=pt)
    norm_2, read_norms_2 = normalize_zero_reap_read_trace(norm_2, parameter_types=pt)
    assert mem_norms_2 == 2 and read_norms_2 == 0
    assert env_m.auth.credit_reservation_id is not None
    expected_batch_2 = _frozen_async_enqueue_batch(
        env_m.auth.id, env_m.auth.credit_reservation_id, env_m.body, now=FIXED_ISO,
    )
    assert norm_2 == [
        ("_FakeTransaction", "batch_update", (expected_batch_2,), {}),
        *[
            ("_FakeTransaction", "execute_update", (sql,), {"params": params, "param_types": types})
            for sql, params, types in expected_batch_2
        ],
    ]
    assert _rpc_counts(env_m.db, rpc_before_2) == {
        "snapshot_execute_sql_calls": 0,
        "transaction_execute_sql_calls": 0,
        "transaction_execute_update_calls": 0,
        "transaction_batch_update_calls": 1,
        "commits": 0,
        "rollback_calls": 1,
    }

    # 3. Unmarked dead duplicate in memory handoff: obtains mark and guard with
    # duplicate classification, zero auth reads, exact frozen parent trace after
    # normalizing ONLY the single duplicate-lookup LEFT JOIN back to parent SQL.
    env_dead = _setup_env(monkeypatch, handoff_mode="memory")
    dead_row = row_for(env_dead.pair, env_dead.body)
    SpannerSettleOutbox(env_dead.db, _ParamTypes).enqueue(dead_row, initial_delay_seconds=0)
    env_dead.db.settle_outbox[(env_dead.auth.id, "settle")].update(
        status="dead", attempts=8, last_error="exhausted",
        async_version=1, payload_hash=dead_row.payload_hash,
    )
    env_dead.mark_settled(mark=False, outcome="refunded", cost_micro=0, generation_id=None)
    clock_dead = Clock()
    writer_dead = async_memory.MemoryHandoff(clock=clock_dead)
    writer_dead.thread = ParkedThread()
    env_dead.rt.memory = writer_dead
    assert call(env_dead.pair, env_dead.body, synchronous=False).status_code == 202
    dead_auth_reads = {"n": 0}

    def forbid_dead_read(self: Any, authorization_id: str) -> Any:
        dead_auth_reads["n"] += 1
        raise DeadlineExceeded("must not read authorization on unmarked dead duplicate")

    rpc_before_3 = [getattr(env_dead.db, name) for name in _RPC_COUNTERS]
    with pytest.MonkeyPatch.context() as patch, writer_clock(monkeypatch, clock_dead):
        trace_3 = _record_full_trace(patch)
        patch.setattr(storage_gcp.SpannerStore, "get_gateway_authorization", forbid_dead_read)
        assert writer_dead.write_once()
    assert dead_auth_reads["n"] == 0
    assert not writer_dead.index and writer_dead.lost == 0
    assert (len(_generations(env_dead.db)), len(_activities(env_dead.db, "ws-v1")), len(_benchmarks(env_dead.db))) == (0, 0, 0)
    norm_3, mem_norms_3 = normalize_zero_reap_memory_admission_trace(trace_3, parameter_types=pt)
    norm_3, dup_norms_3 = normalize_zero_reap_memory_duplicate_trace(norm_3, parameter_types=pt)
    norm_3, read_norms_3 = normalize_zero_reap_read_trace(norm_3, parameter_types=pt)
    assert mem_norms_3 == 1 and dup_norms_3 == 1 and read_norms_3 == 0
    assert env_dead.auth.credit_reservation_id is not None
    expected_batch_3 = _frozen_async_enqueue_batch(
        env_dead.auth.id, env_dead.auth.credit_reservation_id, env_dead.body, now=FIXED_ISO,
    )
    ins_sql, ins_params, ins_types = expected_batch_3[0]
    assert norm_3 == [
        ("_FakeTransaction", "batch_update", (expected_batch_3,), {}),
        ("_FakeTransaction", "execute_update", (ins_sql,), {"params": ins_params, "param_types": ins_types}),
        _outbox_get_entry(env_dead.auth.id, "settle"),
    ]
    assert _rpc_counts(env_dead.db, rpc_before_3) == {
        "snapshot_execute_sql_calls": 1,
        "transaction_execute_sql_calls": 0,
        "transaction_execute_update_calls": 0,
        "transaction_batch_update_calls": 1,
        "commits": 0,
        "rollback_calls": 1,
    }

    # 4. Ordinary unmarked refund lost race on the older route: freeze complete
    # error response body, every batch statement SQL and binding, and RPC counts.
    env_race = _setup_env(monkeypatch)
    orig_finalize = storage_gcp.SpannerStore.typed_finalize_leased_result

    def unmarked_race(self: Any, *args: Any, **kwargs: Any) -> Any:
        env_race.mark_settled(mark=False, outcome="refunded", cost_micro=0)
        return orig_finalize(self, *args, **kwargs)

    rpc_before_4 = [getattr(env_race.db, name) for name in _RPC_COUNTERS]
    with pytest.MonkeyPatch.context() as patch:
        trace_4 = _record_full_trace(patch)
        patch.setattr(storage_gcp.SpannerStore, "typed_finalize_leased_result", unmarked_race)
        data_race = env_race.run_path("older")
    assert data_race == {
        "authorization_id": env_race.auth.id,
        "settled": False,
        "already_settled": False,
        "disposition": "intent_durable",
        "finalization_outcome": "pending",
        "cost": 0.000306,
        "cost_microdollars": 306,
        "model": MODEL,
        "usage_type": "Credits",
        "provider": "anthropic",
    }
    norm_4, read_norms_4 = normalize_zero_reap_read_trace(trace_4, parameter_types=pt)
    assert read_norms_4 == 3
    assert _rpc_counts(env_race.db, rpc_before_4) == {
        "snapshot_execute_sql_calls": 4,
        "transaction_execute_sql_calls": 0,
        "transaction_execute_update_calls": 0,
        "transaction_batch_update_calls": 2,
        "commits": 1,
        "rollback_calls": 1,
    }
    assert env_race.auth.credit_reservation_id is not None
    expected_enqueue_4 = _frozen_older_enqueue_batch(
        env_race.auth.id, env_race.auth.credit_reservation_id,
    )
    expected_finalize_4 = _frozen_leased_finalize_batch(
        env_race.auth.id,
        env_race.auth.credit_reservation_id,
        env_race.key.hash,
        request_id="req-zero-reap",
        elapsed_ms=1000,
        route_type=None,
        speed_tps=40.0,
    )
    api_key_read_4 = (
        "_FakeSnapshot",
        "execute_sql",
        (_FROZEN_API_KEY_READ_SQL,),
        {
            "params": {"kind": "api_key", "id": env_race.key.hash},
            "param_types": {"kind": pt.STRING, "id": pt.STRING},
            "timeout": 0.5,
            "retry": None,
            "request_options": {"priority": "PRIORITY_LOW"},
        },
    )
    assert norm_4 == [
        _parent_auth_read_entry(env_race.auth.id),
        ("_FakeTransaction", "batch_update", (expected_enqueue_4,), {}),
        *[
            ("_FakeTransaction", "execute_update", (sql,), {"params": params, "param_types": types})
            for sql, params, types in expected_enqueue_4
        ],
        _parent_auth_read_entry(env_race.auth.id),
        api_key_read_4,
        ("_FakeTransaction", "batch_update", (expected_finalize_4,), {}),
        *[
            ("_FakeTransaction", "execute_update", (sql,), {"params": params, "param_types": types})
            for sql, params, types in expected_finalize_4
        ],
        _parent_auth_read_entry(env_race.auth.id),
    ]

    # 5. Ordinary unmarked refund lost race in _apply_leased: the intent is
    # finished, with exact frozen batch SQL, bindings, and post-rollback read.
    env_apply = _setup_env(monkeypatch)

    def unmarked_race_apply(self: Any, *args: Any, **kwargs: Any) -> Any:
        env_apply.mark_settled(mark=False, outcome="refunded", cost_micro=0)
        return orig_finalize(self, *args, **kwargs)

    rpc_before_5 = [getattr(env_apply.db, name) for name in _RPC_COUNTERS]
    with pytest.MonkeyPatch.context() as patch:
        trace_5 = _record_full_trace(patch)
        patch.setattr(storage_gcp.SpannerStore, "typed_finalize_leased_result", unmarked_race_apply)
        assert settle_outbox_apply.apply_frozen_settle(
            row_for(env_apply.pair, env_apply.body),
        ) == settle_outbox_apply.ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE
    norm_5, read_norms_5 = normalize_zero_reap_read_trace(trace_5, parameter_types=pt)
    assert read_norms_5 == 2
    assert _rpc_counts(env_apply.db, rpc_before_5) == {
        "snapshot_execute_sql_calls": 3,
        "transaction_execute_sql_calls": 0,
        "transaction_execute_update_calls": 0,
        "transaction_batch_update_calls": 1,
        "commits": 0,
        "rollback_calls": 1,
    }
    assert env_apply.auth.credit_reservation_id is not None
    expected_finalize_5 = _frozen_leased_finalize_batch(
        env_apply.auth.id,
        env_apply.auth.credit_reservation_id,
        env_apply.key.hash,
        request_id="req-7f754b5f-4bb5-581a-983b-79477835f1e7",
        elapsed_ms=None,
        route_type="chat.completions",
        speed_tps=0.0,
    )
    api_key_read_5 = (
        "_FakeSnapshot",
        "execute_sql",
        (_FROZEN_API_KEY_READ_SQL,),
        {
            "params": {"kind": "api_key", "id": env_apply.key.hash},
            "param_types": {"kind": pt.STRING, "id": pt.STRING},
            "timeout": 0.5,
            "retry": None,
            "request_options": {"priority": "PRIORITY_LOW"},
        },
    )
    assert norm_5 == [
        _parent_auth_read_entry(env_apply.auth.id),
        api_key_read_5,
        ("_FakeTransaction", "batch_update", (expected_finalize_5,), {}),
        *[
            ("_FakeTransaction", "execute_update", (sql,), {"params": params, "param_types": types})
            for sql, params, types in expected_finalize_5
        ],
        _parent_auth_read_entry(env_apply.auth.id),
    ]


# -- Differential test vs today's zero-cost leased settle ---------------------


@pytest.mark.parametrize("wire", ["older", "async_sync"])
@pytest.mark.parametrize("case", [CATALOG_CASE, RICH_USAGE_CASE], ids=["plain", "cache_and_reasoning"])
def test_a_settle_before_and_after_the_zero_reaps_refund_writes_the_same_records(
    monkeypatch: pytest.MonkeyPatch, wire: str, case: dict[str, Any],
) -> None:
    """A settle that its lease answers with the zero reap, and one that arrives
    after the reap's marked refund: every field of the generation, the activity
    row and the benchmark sample is the same, but for the differences listed."""
    monkeypatch.setattr(storage_models, "iso_now", lambda: FIXED_ISO)
    monkeypatch.setattr(storage_gcp_settle_outbox, "_iso_now", lambda: FIXED_ISO)
    orig_dt = storage_gcp.dt

    class _FixedDatetime(dt.datetime):
        @classmethod
        def now(cls, tz: dt.tzinfo | None = None) -> dt.datetime:
            return FIXED_NOW if tz is not None else FIXED_NOW.replace(tzinfo=None)

    monkeypatch.setattr(storage_gcp, "dt", SimpleNamespace(datetime=_FixedDatetime, timedelta=orig_dt.timedelta, UTC=orig_dt.UTC))

    env_today = _setup_env(monkeypatch, with_trace=True, case=case)
    env_new = _setup_env(monkeypatch, with_trace=True, case=case)
    for attr, value in env_today.db.__dict__.items():
        if attr not in ("_commit_lock", "_ready_barrier"):
            setattr(env_new.db, attr, copy.deepcopy(value))

    # World A: settle-first zero reap (closed lease zero reap with SnapshotSeq 0 -> settle).
    configure_store(env_today.store)
    env_today.db.now = FIXED_NOW
    monkeypatch.setattr(
        gateway, "_fastpath_client",
        fd.FrontDoorClient(lambda _b: ("10.0.0.1:8080",), timeout_seconds=60.0, clock=lambda: 0.0, transport=env_today.fleet.transport()),
    )
    env_today.fleet.answers["/v1/settle"] = (
        200, {"Status": "settled", "Outcome": "reaped_snapshot", "Cost": 0, "CostKnown": True, "SnapshotSeq": 0},
    )
    res_today = env_today.run_path(wire)
    if wire == "async_sync":
        assert res_today.status_code == 200

    # World B: new zero-reap settle after a marked refund.
    configure_store(env_new.store)
    env_new.mark_settled(mark=True, terminal_at=None)
    res_new = env_new.run_path(wire)
    if wire == "async_sync":
        assert res_new.status_code == 200

    gid = generation_id_for_authorization(env_today.auth.id)
    assert env_new.db.generation_records[gid] == env_today.db.generation_records[gid]
    assert env_new.db.operational_analytics_outbox[0] == env_today.db.operational_analytics_outbox[0]
    assert env_new.db.analytics_outbox[0] == env_today.db.analytics_outbox[0]

    row_today = dict(env_today.db.gateway_authorizations[env_today.auth.id])
    row_new = dict(env_new.db.gateway_authorizations[env_new.auth.id])
    intended_diffs: dict[str, tuple[Any, Any]] = {
        # Older-wire settle-first arms terminal_at via its intent done-mark (ISO
        # string); unleased synchronous async-v1 with no intent arms it via
        # start_retention=True (datetime). Delayed zero-reap settle with no
        # intent leaves terminal_at as seeded (None).
        "terminal_at": (FIXED_ISO if wire == "older" else FIXED_NOW, None),
    }
    for col in sorted((set(row_today) | set(row_new)) - {"payload"}):
        if col in intended_diffs:
            assert (row_today.get(col), row_new.get(col)) == intended_diffs[col], col
        else:
            assert row_today.get(col) == row_new.get(col), col

    p_today, p_new = json.loads(row_today["payload"]), json.loads(row_new["payload"])
    assert p_new == p_today
    if case is RICH_USAGE_CASE:
        gen_payload = json.loads(env_new.db.generation_records[gid]["payload"])
        assert gen_payload["tokens_prompt"] == 440
        assert gen_payload["cached_input_tokens"] == 200
        assert gen_payload["reasoning_tokens"] == 30
        assert p_new["finalized_input_tokens"] == 440
        assert p_new["finalized_cached_input_tokens"] == 200
        assert p_new["finalized_reasoning_tokens"] == 30


# -- Guard tests --------------------------------------------------------------


@pytest.mark.parametrize("case", ["mark_absent", "generation_already_set", "row_unsettled"])
def test_zero_reap_storage_guard_writes_nothing(monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    env = _setup_env(monkeypatch)
    if case == "mark_absent":
        env.mark_settled(mark=False)
    elif case == "generation_already_set":
        env.mark_settled(mark=True, generation_id="gen-existing", typed_generation_id="gen-existing")
    env.enqueue_intent(intent_kind="settle", due_now=False, delay_seconds=60)
    row_before = copy.deepcopy(env.db.gateway_authorizations[env.auth.id])
    outbox_before = copy.deepcopy(env.db.settle_outbox[(env.auth.id, "settle")])

    result = env.store.typed_record_zero_reap_settle(
        env.auth.id, generation=env.sample_generation(), mark_intent="settle", now=FIXED_NOW,
    )
    assert result is None
    assert (len(env.db.generation_records), len(env.db.operational_analytics_outbox), len(env.db.analytics_outbox)) == (0, 0, 0)
    assert env.db.gateway_authorizations[env.auth.id] == row_before
    assert env.db.settle_outbox[(env.auth.id, "settle")] == outbox_before


# -- Pending intent done-mark in the same transaction + retried intent --------


def test_zero_reap_pending_intent_done_mark_in_same_transaction_and_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    env = _setup_env(monkeypatch, with_trace=True)
    env.mark_settled(mark=True, terminal_at=None)
    env.enqueue_intent(intent_kind="settle", due_now=False, delay_seconds=60)
    assert env.db.settle_outbox[(env.auth.id, "settle")]["status"] == "pending"
    assert env.db.gateway_authorizations[env.auth.id]["terminal_at"] is None

    gen = dataclasses.replace(env.sample_generation(), tokens_completion=9)
    txns_before = len(env.db.transaction_tags)
    res = env.store.typed_record_zero_reap_settle(env.auth.id, generation=gen, mark_intent="settle", now=FIXED_NOW)
    assert res is not None
    finalize_result, updated = res
    assert finalize_result.finalized and finalize_result.outbox_marked is True
    assert env.db.transaction_tags[txns_before:] == ["tr_settle_zero_reap"]
    assert env.db.settle_outbox[(env.auth.id, "settle")]["status"] == "done"
    assert env.db.settle_outbox[(env.auth.id, "settle")]["settle_body"] is None
    assert env.db.gateway_authorizations[env.auth.id]["terminal_at"] is not None
    assert updated.finalized_generation_id == generation_id_for_authorization(env.auth.id)
    assert updated.finalized_output_tokens == 40
    assert (len(env.db.generation_records), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (1, 1, 1)
    assert json.loads(env.db.generation_records[updated.finalized_generation_id]["payload"])["tokens_completion"] == 40

    # Retried intent (storage call and drain pass) sees finalized_generation_id set and writes nothing more.
    assert env.store.typed_record_zero_reap_settle(env.auth.id, generation=gen, mark_intent="settle", now=FIXED_NOW) is None
    env.db.settle_outbox[(env.auth.id, "settle")].update(
        status="pending", lease_owner=None, leased_until=None, async_version=None,
        next_attempt_at="2020-01-01T00:00:00Z", settle_body=env.older_body.model_dump_json(exclude_none=True),
    )
    assert settle_outbox_drain.drain_settle_outbox(10)["outcomes"]["already_settled_with_charge"] == 1
    assert env.db.settle_outbox[(env.auth.id, "settle")]["status"] == "done"
    assert (len(env.db.generation_records), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (1, 1, 1)

    # Route race: zero-reap refund lands before enqueue in _settle_leased_authorization.
    env2 = _setup_env(monkeypatch, with_trace=True)
    real_outbox = gateway.spanner_settle_outbox()

    class _ZeroReapBeforeEnqueue:
        def __getattr__(self, name: str) -> Any:
            return getattr(real_outbox, name)

        def enqueue(self, *args: Any, **kwargs: Any) -> Any:
            env2.mark_settled(mark=True, terminal_at=None)
            return real_outbox.enqueue(*args, **kwargs)

    env2.fleet.seen.clear()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(gateway, "spanner_settle_outbox", lambda: _ZeroReapBeforeEnqueue())
        data2 = env2.run_path("older")
    assert env2.fleet.seen == [] and data2["finalization_outcome"] == "refunded" and data2["cost_microdollars"] == 0
    assert env2.db.settle_outbox[(env2.auth.id, "settle")]["status"] == "done"
    assert env2.db.gateway_authorizations[env2.auth.id]["finalized_generation_id"] == generation_id_for_authorization(env2.auth.id)
    assert len(env2.db.generation_records) == 1

    # Missing pending intent when mark_intent is requested commits records with outbox_marked=False.
    env3 = _setup_env(monkeypatch)
    env3.mark_settled(mark=True, terminal_at=None)
    res3 = env3.store.typed_record_zero_reap_settle(
        env3.auth.id, generation=dataclasses.replace(env3.sample_generation(), total_cost_microdollars=100),
        mark_intent="settle", now=FIXED_NOW,
    )
    assert res3 is not None
    assert res3[0].finalized and res3[0].outbox_marked is False
    assert env3.db.gateway_authorizations[env3.auth.id]["finalized_generation_id"] == generation_id_for_authorization(env3.auth.id)
    assert (len(env3.db.generation_records), len(_activities(env3.db, "ws-v1")), len(_benchmarks(env3.db))) == (1, 1, 1)

    # Conflicting intent payload rolls back everything in the same transaction.
    from trusted_router.storage_errors import ZeroReapIntentConflict

    env4 = _setup_env(monkeypatch)
    env4.mark_settled(mark=True, terminal_at=None)
    env4.enqueue_intent(intent_kind="settle", due_now=False, delay_seconds=60)
    env4.db.settle_outbox[(env4.auth.id, "settle")].update(async_version=1, payload_hash="other-hash")
    with pytest.raises(ZeroReapIntentConflict):
        env4.store.typed_record_zero_reap_settle(
            env4.auth.id, generation=env4.sample_generation(),
            mark_intent="settle", intent_payload_hash="expected-hash", now=FIXED_NOW,
        )
    assert env4.db.gateway_authorizations[env4.auth.id].get("finalized_generation_id") is None
    assert (len(env4.db.generation_records), len(_activities(env4.db, "ws-v1")), len(_benchmarks(env4.db))) == (0, 0, 0)


# -- Reviewer-reproduced races, tools.fetch, dead intent, benchmarks ----------


def test_sync_async_v1_undecided_lease_after_competing_zero_reap_reconciles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Must-fix 1: fresh sync async-v1 reads open auth, competing refund writes
    the zero-reap mark, and the lease answers recorded (undecided). finish()
    reconciles and writes all records before answering 200 refunded, or returns
    503 on a transient write failure instead of 200 with zero records."""
    from trusted_router.services import fastpath_settle, settle_outbox_apply
    from trusted_router.services.settle_outbox_apply import LeaseRecordedOutcome

    env = _setup_env(monkeypatch)
    seen_1: list[str] = []
    orig_apply = settle_outbox_apply.apply_frozen_settle

    def race_and_undecided(*_args: Any, **_kwargs: Any) -> Any:
        env.mark_settled(mark=True, terminal_at=None)
        raise fastpath_settle.Undecided("recorded", frontdoor_recorded=True)

    def spy_apply_1(target: SettleOutboxRow) -> str:
        res = orig_apply(target)
        seen_1.append(res)
        return res

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(fastpath_settle, "forward_terminal", race_and_undecided)
        patch.setattr(settle_outbox_apply, "apply_frozen_settle", spy_apply_1)
        resp = env.run_path("async_sync")
    assert seen_1 and isinstance(seen_1[0], LeaseRecordedOutcome)
    view = json.loads(resp.body)["data"]["trusted_router_settlement"]
    assert resp.status_code == 200 and view["settlement_status"] == "refunded" and view["cost_microdollars"] == 0
    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (1, 1, 1)
    assert env.db.gateway_authorizations[env.auth.id]["finalized_generation_id"] == generation_id_for_authorization(env.auth.id)

    # A transient failure during reconciliation must answer 503, never 200 with zero records.
    env2 = _setup_env(monkeypatch)
    seen_2: list[str] = []

    def race_and_undecided_2(*_args: Any, **_kwargs: Any) -> Any:
        env2.mark_settled(mark=True, terminal_at=None)
        raise fastpath_settle.Undecided("recorded", frontdoor_recorded=True)

    def spy_apply_2(target: SettleOutboxRow) -> str:
        res = orig_apply(target)
        seen_2.append(res)
        return res

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(fastpath_settle, "forward_terminal", race_and_undecided_2)
        patch.setattr(settle_outbox_apply, "apply_frozen_settle", spy_apply_2)
        patch.setattr(
            storage_gcp.SpannerStore,
            "typed_record_zero_reap_settle",
            lambda *_a, **_kw: (_ for _ in ()).throw(DeadlineExceeded("transient")),
        )
        with pytest.raises(HTTPException) as caught:
            env2.run_path("async_sync")
        assert caught.value.status_code == 503
    assert seen_2 and isinstance(seen_2[0], LeaseRecordedOutcome)
    assert (len(_generations(env2.db)), len(_activities(env2.db, "ws-v1")), len(_benchmarks(env2.db))) == (0, 0, 0)


@pytest.mark.parametrize("path", ["older", "async_sync", "legacy_drain", "fast_worker"])
def test_leased_finalize_lost_race_failed_precondition_recovers_zero_reap(
    monkeypatch: pytest.MonkeyPatch, path: str,
) -> None:
    """Must-fix 2: competing zero-reap refund lands before typed_finalize_leased_result
    runs with an open authorization snapshot, causing batch DML FailedPrecondition."""
    env = _setup_env(monkeypatch)
    if path == "legacy_drain":
        env.fleet.answers["/v1/settle"] = (200, {"Status": "recorded"})
        assert env.run_path("older")["disposition"] == "intent_durable"
        env.fleet.answers["/v1/settle"] = (200, {"Status": "won", "Kind": "settle", "Charge": 306})
        env.db.settle_outbox[(env.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
    elif path == "fast_worker":
        assert call(env.pair, env.body, synchronous=False).status_code == 202
        env.db.settle_outbox[(env.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"

    from trusted_router.storage_errors import ZeroReapAuthorizationSettled

    money_after_refund: list[tuple[dict[str, Any], dict[str, Any], dict[int, dict[str, Any]]]] = []
    orig_finalize = storage_gcp.SpannerStore.typed_finalize_leased_result
    saw_race = {"n": 0}

    def race_before_finalize(self: Any, *args: Any, **kwargs: Any) -> Any:
        env.mark_settled(mark=True, terminal_at=None)
        money_after_refund.append(env.money_snapshot())
        try:
            return orig_finalize(self, *args, **kwargs)
        except ZeroReapAuthorizationSettled:
            saw_race["n"] += 1
            raise

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(storage_gcp.SpannerStore, "typed_finalize_leased_result", race_before_finalize)
        if path == "older":
            data = env.run_path("older")
            assert data["already_settled"] is True and data["finalization_outcome"] == "refunded"
            assert data["cost_microdollars"] == 0
            assert env.db.settle_outbox[(env.auth.id, "settle")]["status"] == "done"
        elif path == "async_sync":
            resp = env.run_path("async_sync")
            view = json.loads(resp.body)["data"]["trusted_router_settlement"]
            assert resp.status_code == 200 and view["settlement_status"] == "refunded" and view["cost_microdollars"] == 0
        elif path == "legacy_drain":
            result = settle_outbox_drain.drain_settle_outbox(10)
            assert result["outcomes"]["already_settled_with_charge"] == 1
            assert env.db.settle_outbox[(env.auth.id, "settle")]["status"] == "done"
        else:
            result = _drain_async(concurrency=1)
            assert result["outcomes"]["already_settled_with_charge"] == 1
            assert env.db.settle_outbox[(env.auth.id, "settle")]["status"] == "done"

    assert saw_race["n"] == 1 and len(money_after_refund) == 1
    _assert_zero_reap_records(
        env, money_before=money_after_refund[0], allow_reservation_terminal_at=(path != "async_sync"),
    )


def test_leased_finalize_lost_race_already_exists_and_unmarked_parity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When a competing zero-reap refund and zero-reap settle BOTH commit before
    typed_finalize_leased_result, batch DML sees row_counts[0] == 0 before
    AlreadyExists on tr_generation and answers refunded at 0; an unmarked lost
    race keeps parent errors and three snapshot calls on the older route, and
    is a finished intent where one is applied."""
    from trusted_router.services import settle_outbox_apply
    from trusted_router.storage_errors import ZeroReapAuthorizationSettled

    env = _setup_env(monkeypatch)
    orig_finalize = storage_gcp.SpannerStore.typed_finalize_leased_result
    saw_dup = {"n": 0}

    def competing_refund_and_settle(self: Any, *args: Any, **kwargs: Any) -> Any:
        env.mark_settled(mark=True, terminal_at=None)
        assert env.store.typed_record_zero_reap_settle(
            env.auth.id, generation=env.sample_generation(), mark_intent=None, now=FIXED_NOW,
        ) is not None
        try:
            return orig_finalize(self, *args, **kwargs)
        except ZeroReapAuthorizationSettled:
            saw_dup["n"] += 1
            raise

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(storage_gcp.SpannerStore, "typed_finalize_leased_result", competing_refund_and_settle)
        data = env.run_path("older")
    assert saw_dup["n"] == 1
    assert data["already_settled"] is True and data["finalization_outcome"] == "refunded"
    assert data["cost_microdollars"] == 0
    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (1, 1, 1)

    # Unmarked lost race preserves parent error handling and reads outside the failed txn.
    env_unmarked = _setup_env(monkeypatch)

    def unmarked_race(self: Any, *args: Any, **kwargs: Any) -> Any:
        env_unmarked.mark_settled(mark=False, outcome="refunded", cost_micro=0)
        return orig_finalize(self, *args, **kwargs)

    snaps_before = env_unmarked.db.snapshot_execute_sql_calls
    tx_reads_before = env_unmarked.db.transaction_execute_sql_calls
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(storage_gcp.SpannerStore, "typed_finalize_leased_result", unmarked_race)
        data_unmarked = env_unmarked.run_path("older")
    assert data_unmarked["disposition"] == "intent_durable"
    assert env_unmarked.db.snapshot_execute_sql_calls - snaps_before == 4
    assert env_unmarked.db.transaction_execute_sql_calls - tx_reads_before == 0

    env_apply = _setup_env(monkeypatch)

    def unmarked_race_apply(self: Any, *args: Any, **kwargs: Any) -> Any:
        env_apply.mark_settled(mark=False, outcome="refunded", cost_micro=0)
        return orig_finalize(self, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(storage_gcp.SpannerStore, "typed_finalize_leased_result", unmarked_race_apply)
        # The intent has nothing more to write: done, where the store's error
        # would park it for an hour.
        assert settle_outbox_apply.apply_frozen_settle(
            row_for(env_apply.pair, env_apply.body),
        ) == settle_outbox_apply.ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE


@pytest.mark.parametrize("path", ["older", "async_sync", "drain"])
def test_leased_finalize_lost_race_duplicate_generation_all_paths(
    monkeypatch: pytest.MonkeyPatch,
    path: str,
) -> None:
    """When a competing zero-reap refund and zero-reap settle both commit before
    typed_finalize_leased_result, the duplicate generation INSERT fails the batch;
    recovery reads outside the rolled-back transaction so older wire answers
    refunded at 0, async finish does not raise, and the drain completes without
    parking."""
    from trusted_router.storage_errors import ZeroReapAuthorizationSettled

    env = _setup_env(monkeypatch)
    if path == "drain":
        env.enqueue_intent(due_now=True)
    orig_finalize = storage_gcp.SpannerStore.typed_finalize_leased_result
    saw_dup = {"n": 0}

    def competing_refund_and_settle(self: Any, *args: Any, **kwargs: Any) -> Any:
        env.mark_settled(mark=True, terminal_at=None)
        assert env.store.typed_record_zero_reap_settle(
            env.auth.id, generation=env.sample_generation(), mark_intent=None, now=FIXED_NOW,
        ) is not None
        try:
            return orig_finalize(self, *args, **kwargs)
        except ZeroReapAuthorizationSettled:
            saw_dup["n"] += 1
            raise

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            storage_gcp.SpannerStore, "typed_finalize_leased_result", competing_refund_and_settle,
        )
        if path == "older":
            data = env.run_path("older")
            assert data["already_settled"] is True
            assert data["finalization_outcome"] == "refunded"
            assert data["cost_microdollars"] == 0
        elif path == "async_sync":
            resp = env.run_path("async_sync")
            view = json.loads(resp.body)["data"]["trusted_router_settlement"]
            assert resp.status_code == 200
            assert view["settlement_status"] == "refunded"
            assert view["cost_microdollars"] == 0
        else:
            result = settle_outbox_drain.drain_settle_outbox(10)
            assert result["outcomes"]["already_settled_with_charge"] == 1
            assert result["outcomes"].get("error", 0) == 0
            row_after = env.db.settle_outbox[(env.auth.id, "settle")]
            assert row_after["status"] == "done"
            assert row_after.get("last_error") is None

    assert saw_dup["n"] == 1
    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (1, 1, 1)


def test_fake_transaction_refuses_further_operations_after_batch_error() -> None:
    """After a batch DML statement fails in a transaction, any further read or
    statement in that same transaction raises the same error (matching native)."""
    from google.rpc import code_pb2

    from trusted_router.storage_gcp_counter_dml import entity_insert_statement

    _store, db = make_fake_store()
    insert_a = entity_insert_statement(_ParamTypes, "test", "dup", "{}")
    tx = _FakeTransaction(db)
    status, counts = tx.batch_update([insert_a, insert_a])
    assert status.code == code_pb2.ALREADY_EXISTS and counts == [1]
    with pytest.raises(FakeAlreadyExists):
        tx.execute_sql("SELECT body FROM tr_entities WHERE kind=@kind AND id=@id", params={"kind": "test", "id": "dup"})
    with pytest.raises(FakeAlreadyExists):
        tx.execute_update(insert_a[0], params=insert_a[1], param_types=insert_a[2])
    with pytest.raises(FakeAlreadyExists):
        tx.batch_update([insert_a])


def test_unrelated_failed_precondition_propagates_even_with_read_fault_or_mark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Should-fix 3: only a missed authorization guard (batch row_counts[0] == 0)
    is classified as a lost race. A real reservation-claim miss on an open
    authorization (row_counts == [1, 0, ...]) propagates FailedPrecondition even
    if a subsequent read would fail transiently, and an unrelated precondition
    alongside an independently committed mark propagates without suppressing the
    error or writing zero-reap records."""
    from google.rpc import code_pb2
    from google.rpc.status_pb2 import Status

    from trusted_router.services import settle_outbox_apply

    # 1. Real reservation-claim miss with open authorization: row_counts[0] == 1,
    # row_counts[1] == 0. Even if reads fail transiently afterwards, must
    # propagate FailedPrecondition (never PARK_TYPED_UNAVAILABLE).
    env1 = _setup_env(monkeypatch)
    assert env1.auth.credit_reservation_id is not None
    orig_finalize = storage_gcp.SpannerStore.typed_finalize_leased_result
    orig_get_auth = storage_gcp.SpannerStore.get_gateway_authorization
    auth_reads = {"n": 0}

    def close_reservation_only(self: Any, *args: Any, **kwargs: Any) -> Any:
        assert env1.auth.credit_reservation_id is not None
        env1.db.reservations[env1.auth.credit_reservation_id]["settled"] = True
        return orig_finalize(self, *args, **kwargs)

    def fail_after_first_auth_read(self: Any, authorization_id: str) -> Any:
        auth_reads["n"] += 1
        if auth_reads["n"] > 1:
            raise DeadlineExceeded("transient reread failure")
        return orig_get_auth(self, authorization_id)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(storage_gcp.SpannerStore, "typed_finalize_leased_result", close_reservation_only)
        patch.setattr(storage_gcp.SpannerStore, "get_gateway_authorization", fail_after_first_auth_read)
        with pytest.raises(FailedPrecondition):
            settle_outbox_apply.apply_frozen_settle(row_for(env1.pair, env1.body))
    assert auth_reads["n"] == 1
    assert (len(_generations(env1.db)), len(_activities(env1.db, "ws-v1")), len(_benchmarks(env1.db))) == (0, 0, 0)

    # 2. Schema/statement FAILED_PRECONDITION (empty row_counts prefix) alongside
    # an independently committed zero-reap mark must propagate and write nothing.
    env2 = _setup_env(monkeypatch)
    orig_batch = _FakeTransaction.batch_update

    def schema_precondition_with_mark(self: Any, statements: Any, *args: Any, **kwargs: Any) -> Any:
        if any("UPDATE tr_gateway_authorization SET settled=true" in s[0] for s in statements):
            env2.mark_settled(mark=True, terminal_at=None)
            return Status(code=code_pb2.FAILED_PRECONDITION, message="unrelated schema precondition"), []
        return orig_batch(self, statements, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(_FakeTransaction, "batch_update", schema_precondition_with_mark)
        with pytest.raises(FailedPrecondition, match="unrelated schema precondition"):
            settle_outbox_apply.apply_frozen_settle(row_for(env2.pair, env2.body))
    assert (len(_generations(env2.db)), len(_activities(env2.db, "ws-v1")), len(_benchmarks(env2.db))) == (0, 0, 0)

    # 3. Direct unrelated FailedPrecondition on older route alongside a committed
    # mark must not be swallowed into zero-reap recovery; defers to intent_durable.
    env3 = _setup_env(monkeypatch)

    def inject_unrelated_precondition(self: Any, *args: Any, **kwargs: Any) -> Any:
        env3.mark_settled(mark=True, terminal_at=None)
        raise FailedPrecondition("unrelated precondition")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(storage_gcp.SpannerStore, "typed_finalize_leased_result", inject_unrelated_precondition)
        data3 = env3.run_path("older")
    assert data3["disposition"] == "intent_durable"
    assert (len(_generations(env3.db)), len(_activities(env3.db, "ws-v1")), len(_benchmarks(env3.db))) == (0, 0, 0)


def test_leased_finalize_invalid_argument_after_zero_counts_propagates_without_recovery_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An InvalidArgument batch error after row counts [0, 0] on a marked row
    must propagate unchanged without opening a recovery snapshot read or
    turning into ZeroReapAuthorizationSettled."""
    from google.api_core.exceptions import InvalidArgument
    from google.rpc import code_pb2
    from google.rpc.status_pb2 import Status

    env = _setup_env(monkeypatch)
    open_auth = env.store.get_gateway_authorization(env.auth.id)
    assert open_auth is not None and not open_auth.settled
    orig_batch = _FakeTransaction.batch_update
    snap_state: list[tuple[int, int]] = []

    def invalid_argument_after_zero_counts(
        self: Any, statements: Any, *args: Any, **kwargs: Any,
    ) -> Any:
        if any("UPDATE tr_gateway_authorization SET settled=true" in s[0] for s in statements):
            env.mark_settled(mark=True, terminal_at=None)
            snap_state.append((env.db.snapshot_execute_sql_calls, len(env.db.snapshot_calls)))
            return (
                Status(code=code_pb2.INVALID_ARGUMENT, message="invalid batch argument after zero counts"),
                [0, 0],
            )
        return orig_batch(self, statements, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(_FakeTransaction, "batch_update", invalid_argument_after_zero_counts)
        with pytest.raises(InvalidArgument) as exc_info:
            env.store.typed_finalize_leased_result(
                env.auth.id,
                success=True,
                actual_microdollars=306,
                selected_usage_type=UsageType.CREDITS,
                generation=env.sample_generation(),
                authorization_snapshot=open_auth,
                mark_intent=None,
            )

    assert len(snap_state) == 1
    snaps_sql_at_batch, snaps_open_at_batch = snap_state[0]
    assert type(exc_info.value) is InvalidArgument
    assert exc_info.value.message == "invalid batch argument after zero counts"
    assert env.db.snapshot_execute_sql_calls == snaps_sql_at_batch
    assert len(env.db.snapshot_calls) == snaps_open_at_batch
    assert env.db.snapshot_sql[snaps_sql_at_batch:] == []
    assert env.db.gateway_authorizations[env.auth.id].get("finalized_generation_id") is None
    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (0, 0, 0)


def test_older_route_zero_reap_drain_claim_and_lost_commit_ack(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Must-fix 2 related failure: a drain claiming the intent or a lost commit
    acknowledgement must never turn an observed zero-reap refund into a
    positive-cost pending response."""
    # Case 1: drain claims intent lease before typed_record_zero_reap_settle runs.
    env1 = _setup_env(monkeypatch)
    real_outbox1 = gateway.spanner_settle_outbox()

    class _ZeroReapAndDrainClaim:
        def __getattr__(self, name: str) -> Any:
            return getattr(real_outbox1, name)

        def enqueue(self, *args: Any, **kwargs: Any) -> Any:
            result = real_outbox1.enqueue(*args, **kwargs)
            env1.mark_settled(mark=True, terminal_at=None)
            env1.db.settle_outbox[(env1.auth.id, "settle")].update(
                lease_owner="drain-worker-1",
                leased_until="2099-01-01T00:00:00Z",
            )
            return result

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(gateway, "spanner_settle_outbox", lambda: _ZeroReapAndDrainClaim())
        data1 = env1.run_path("older")
    assert data1["already_settled"] is True and data1["finalization_outcome"] == "refunded"
    assert data1["cost_microdollars"] == 0
    assert env1.db.settle_outbox[(env1.auth.id, "settle")]["lease_owner"] == "drain-worker-1"
    assert (len(_generations(env1.db)), len(_activities(env1.db, "ws-v1")), len(_benchmarks(env1.db))) == (1, 1, 1)

    # Case 2: lost commit acknowledgement after typed_record_zero_reap_settle commits.
    env2 = _setup_env(monkeypatch)
    real_outbox2 = gateway.spanner_settle_outbox()
    orig_record = storage_gcp.SpannerStore.typed_record_zero_reap_settle

    class _ZeroReapBeforeRead:
        def __getattr__(self, name: str) -> Any:
            return getattr(real_outbox2, name)

        def enqueue(self, *args: Any, **kwargs: Any) -> Any:
            result = real_outbox2.enqueue(*args, **kwargs)
            env2.mark_settled(mark=True, terminal_at=None)
            return result

    def commit_then_lose_ack(self: Any, *args: Any, **kwargs: Any) -> Any:
        committed = orig_record(self, *args, **kwargs)
        assert committed is not None
        raise DeadlineExceeded("lost commit ack")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(gateway, "spanner_settle_outbox", lambda: _ZeroReapBeforeRead())
        patch.setattr(storage_gcp.SpannerStore, "typed_record_zero_reap_settle", commit_then_lose_ack)
        data2 = env2.run_path("older")
    assert data2["already_settled"] is True and data2["finalization_outcome"] == "refunded"
    assert data2["cost_microdollars"] == 0
    assert (len(_generations(env2.db)), len(_activities(env2.db, "ws-v1")), len(_benchmarks(env2.db))) == (1, 1, 1)

    # Case 3: genuine transient failure before commit answers 503, never positive-cost pending.
    env3 = _setup_env(monkeypatch)
    real_outbox3 = gateway.spanner_settle_outbox()

    class _ZeroReapBeforeRead3:
        def __getattr__(self, name: str) -> Any:
            return getattr(real_outbox3, name)

        def enqueue(self, *args: Any, **kwargs: Any) -> Any:
            result = real_outbox3.enqueue(*args, **kwargs)
            env3.mark_settled(mark=True, terminal_at=None)
            return result

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(gateway, "spanner_settle_outbox", lambda: _ZeroReapBeforeRead3())
        patch.setattr(
            storage_gcp.SpannerStore,
            "typed_record_zero_reap_settle",
            lambda *_a, **_kw: (_ for _ in ()).throw(DeadlineExceeded("before commit")),
        )
        with pytest.raises(HTTPException) as caught:
            env3.run_path("older")
        assert caught.value.status_code == 503
    assert (len(_generations(env3.db)), len(_activities(env3.db, "ws-v1")), len(_benchmarks(env3.db))) == (0, 0, 0)


@pytest.mark.parametrize(
    "scenario",
    ["todays_zero_cost", "mark_at_first_read", "mark_before_enqueue", "drained"],
)
def test_zero_reap_tools_fetch_preserves_frozen_operator_cost(
    monkeypatch: pytest.MonkeyPatch, scenario: str,
) -> None:
    """Must-fix 3: leased tools.fetch preserves the frozen 750 microdollar
    operator cost while zeroing customer cost across every path, and keeps
    fetch settlement validation on marked rows."""
    from tests.test_fastpath_pilot_route import ADMIT, _request
    from trusted_router.schemas import GatewayAuthorizeRequest
    from trusted_router.storage_models import CreditAccount, Workspace
    from trusted_router.web_fetch import (
        FETCH_MODEL_ID,
        FETCH_ROUTE_TYPE,
        FETCH_UPSTREAM_COST_MICRODOLLARS,
    )

    env = _setup_env(monkeypatch)
    env.cfg.fastpath_pilot_enabled = True
    env.store._write_entity("workspace", "ws-v1", Workspace(id="ws-v1", name="ZeroReap", owner_user_id="user-zr"))
    env.store._write_entity("credit", "ws-v1", CreditAccount(workspace_id="ws-v1"))
    _, fetch_key = env.store.api_keys.create(
        workspace_id="ws-v1", name="fetch-key", creator_user_id="user-zr",
    )
    env.fleet.answers["/v1/authorize"] = (200, dict(ADMIT))
    auth_req = GatewayAuthorizeRequest(
        api_key_hash=fetch_key.hash,
        model=FETCH_MODEL_ID,
        route_type=FETCH_ROUTE_TYPE,
        estimated_input_tokens=0,
        max_output_tokens=1,
        idempotency_key=f"fetch-zr-{scenario}",
        request_fingerprint="f" * 64,
    )
    authorized = gateway._authorize_gateway_sync(_request(), auth_req, env.cfg)["data"]
    aid = authorized["authorization_id"]
    leased_auth = env.store.get_gateway_authorization(aid)
    assert leased_auth is not None and leased_auth.fastpath_envelope is not None
    fetch_body = GatewaySettleRequest(
        authorization_id=aid,
        request_id=f"req-fetch-{scenario}",
        actual_input_tokens=0,
        actual_output_tokens=0,
        elapsed_seconds=1.0,
        route_type=FETCH_ROUTE_TYPE,
        finish_reason="stop",
        status="success",
        streamed=False,
    )

    if scenario == "todays_zero_cost":
        env.fleet.answers["/v1/settle"] = (
            200, {"Status": "settled", "Outcome": "reaped_snapshot", "Cost": 0, "CostKnown": True, "SnapshotSeq": 0},
        )
        gateway._settle_gateway_authorization(fetch_body, success=True, settings=env.cfg)
    elif scenario == "mark_at_first_read":
        _mark_row(env.db, aid, mark=True, terminal_at=None)
        # Invalid fetch usage still fails validation on a marked row.
        bad_body = fetch_body.model_copy(update={"actual_input_tokens": 5})
        with pytest.raises(HTTPException) as caught:
            gateway._settle_gateway_authorization(bad_body, success=True, settings=env.cfg)
        assert caught.value.status_code == 400
        assert _generations(env.db) == []
        data = gateway._settle_gateway_authorization(fetch_body, success=True, settings=env.cfg)["data"]
        assert data["finalization_outcome"] == "refunded" and data["cost_microdollars"] == 0
    elif scenario == "mark_before_enqueue":
        real_outbox = gateway.spanner_settle_outbox()

        class _MarkOnEnqueue:
            def __getattr__(self, name: str) -> Any:
                return getattr(real_outbox, name)

            def enqueue(self, *args: Any, **kwargs: Any) -> Any:
                _mark_row(env.db, aid, mark=True, terminal_at=None)
                return real_outbox.enqueue(*args, **kwargs)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(gateway, "spanner_settle_outbox", lambda: _MarkOnEnqueue())
            data = gateway._settle_gateway_authorization(fetch_body, success=True, settings=env.cfg)["data"]
        assert data["finalization_outcome"] == "refunded" and data["cost_microdollars"] == 0
    else:
        env.fleet.answers["/v1/settle"] = (200, {"Status": "recorded"})
        assert gateway._settle_gateway_authorization(fetch_body, success=True, settings=env.cfg)["data"]["disposition"] == "intent_durable"
        _mark_row(env.db, aid, mark=True, terminal_at=None)
        env.db.settle_outbox[(aid, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
        assert settle_outbox_drain.drain_settle_outbox(10)["outcomes"]["already_settled_with_charge"] == 1

    gid = generation_id_for_authorization(aid)
    gen_payload = json.loads(env.db.generation_records[gid]["payload"])
    assert gen_payload["total_cost_microdollars"] == 0
    assert gen_payload["operator_cost_microdollars"] == FETCH_UPSTREAM_COST_MICRODOLLARS == 750


def test_sync_paths_complete_matching_unleased_pending_intent_atomically(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Must-fix 4: sync async-v1 and older-wire retries complete a matching
    unleased pending intent inside the same transaction while enforcing
    ownership and payload checks."""
    # 1. Sync async-v1 completes matching unleased pending intent in ONE transaction
    # without calling SpannerSettleOutbox.mark afterwards.
    env1 = _setup_env(monkeypatch)
    assert call(env1.pair, env1.body, synchronous=False).status_code == 202
    env1.mark_settled(mark=True, terminal_at=None)
    txns_before = len(env1.db.transaction_tags)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            SpannerSettleOutbox,
            "mark",
            lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("must not need second transaction")),
        )
        resp1 = env1.run_path("async_sync")
    view1 = json.loads(resp1.body)["data"]["trusted_router_settlement"]
    assert resp1.status_code == 200 and view1["settlement_status"] == "refunded" and view1["cost_microdollars"] == 0
    assert env1.db.transaction_tags[txns_before:] == ["tr_settle_zero_reap"]
    assert env1.db.settle_outbox[(env1.auth.id, "settle")]["status"] == "done"
    assert (len(_generations(env1.db)), len(_activities(env1.db, "ws-v1")), len(_benchmarks(env1.db))) == (1, 1, 1)

    # 2. Racing conflicting async-v1 intent injected at the transaction boundary
    # enters typed_record_zero_reap_settle, raises 409 Conflict and rolls back
    # all zero-reap writes completely.
    env2 = _setup_env(monkeypatch)
    env2.mark_settled(mark=True, terminal_at=None)
    orig_record_zero_reap = storage_gcp.SpannerStore.typed_record_zero_reap_settle
    entered = {"n": 0}
    conflict_row = dataclasses.replace(row_for(env2.pair, env2.body), payload_hash="conflict-hash")

    def insert_conflict_at_txn_boundary(self: Any, *args: Any, **kwargs: Any) -> Any:
        entered["n"] += 1
        env2.db.settle_outbox[(env2.auth.id, "settle")] = {
            "authorization_id": conflict_row.authorization_id,
            "intent_kind": "settle",
            "settle_origin": "typed",
            "reservation_id": conflict_row.reservation_id,
            "actual_cost_micro": conflict_row.actual_cost_micro,
            "selected_endpoint_id": conflict_row.selected_endpoint_id,
            "model_id": conflict_row.model_id,
            "selected_usage_type": conflict_row.selected_usage_type,
            "settle_body": conflict_row.settle_body,
            "status": "pending",
            "attempts": 0,
            "last_error": None,
            "next_attempt_at": "2099-01-01T00:00:00Z",
            "lease_owner": None,
            "leased_until": None,
            "created_at": FIXED_ISO,
            "updated_at": FIXED_ISO,
            "terminal_at": None,
            "async_version": 1,
            "workspace_id": conflict_row.workspace_id,
            "snapshot_hash": conflict_row.snapshot_hash,
            "payload_hash": "conflict-hash",
        }
        return orig_record_zero_reap(self, *args, **kwargs)

    rollbacks_before = env2.db.rollback_calls
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            storage_gcp.SpannerStore,
            "typed_record_zero_reap_settle",
            insert_conflict_at_txn_boundary,
        )
        with pytest.raises(HTTPException) as caught:
            env2.run_path("async_sync")
        assert caught.value.status_code == 409
    assert entered["n"] == 1
    assert env2.db.rollback_calls == rollbacks_before + 1
    assert env2.db.gateway_authorizations[env2.auth.id].get("finalized_generation_id") is None
    assert (len(_generations(env2.db)), len(_activities(env2.db, "ws-v1")), len(_benchmarks(env2.db))) == (0, 0, 0)

    # 3. Older-wire retry on an already-marked auth resolves an existing unleased
    # older-wire pending settle intent in the same transaction.
    env3 = _setup_env(monkeypatch)
    env3.fleet.answers["/v1/settle"] = (200, {"Status": "recorded"})
    assert env3.run_path("older")["disposition"] == "intent_durable"
    assert env3.db.settle_outbox[(env3.auth.id, "settle")]["status"] == "pending"
    env3.mark_settled(mark=True, terminal_at=None)
    txns_before_3 = len(env3.db.transaction_tags)
    data3 = env3.run_path("older")
    assert data3["finalization_outcome"] == "refunded" and data3["cost_microdollars"] == 0
    assert env3.db.transaction_tags[txns_before_3:] == ["tr_settle_zero_reap"]
    assert env3.db.settle_outbox[(env3.auth.id, "settle")]["status"] == "done"

    # 4. Older-wire retry (9 output tokens) on an already-marked auth with an
    # accepted async-v1 intent (40 output tokens) reconciles the frozen async
    # intent so the accepted 40-token facts survive, both unleased and actively
    # leased, while preserving drain lease ownership.
    env4 = _setup_env(monkeypatch)
    assert call(env4.pair, env4.body, synchronous=False).status_code == 202
    assert env4.db.settle_outbox[(env4.auth.id, "settle")]["async_version"] == 1
    env4.mark_settled(mark=True, terminal_at=None)
    older_nine = env4.older_body.model_copy(update={"actual_output_tokens": 9})
    data4 = gateway._settle_gateway_authorization(older_nine, success=True, settings=env4.cfg)["data"]
    assert data4["finalization_outcome"] == "refunded" and data4["cost_microdollars"] == 0
    assert env4.db.settle_outbox[(env4.auth.id, "settle")]["status"] == "done"
    assert (len(_generations(env4.db)), len(_activities(env4.db, "ws-v1")), len(_benchmarks(env4.db))) == (1, 1, 1)
    assert _generations(env4.db)[0]["tokens_completion"] == 40
    assert _activities(env4.db, "ws-v1")[0]["tokens_completion"] == 40
    assert _benchmarks(env4.db)[0]["output_tokens"] == 40
    stored4 = env4.store.get_gateway_authorization(env4.auth.id)
    assert stored4 is not None and stored4.finalized_output_tokens == 40

    # 5. Actively leased async-v1 intent (40 output tokens) vs older-wire (9
    # output tokens): 40-token facts win, active lease ownership is preserved,
    # and the async drain marks the intent done without altering the 40 tokens.
    env5 = _setup_env(monkeypatch)
    assert call(env5.pair, env5.body, synchronous=False).status_code == 202
    env5.db.settle_outbox[(env5.auth.id, "settle")].update(
        lease_owner="drain-worker-1",
        leased_until="2099-01-01T00:00:00Z",
    )
    env5.mark_settled(mark=True, terminal_at=None)
    older_nine_5 = env5.older_body.model_copy(update={"actual_output_tokens": 9})
    data5 = gateway._settle_gateway_authorization(older_nine_5, success=True, settings=env5.cfg)["data"]
    assert data5["finalization_outcome"] == "refunded" and data5["cost_microdollars"] == 0
    assert env5.db.settle_outbox[(env5.auth.id, "settle")]["status"] == "pending"
    assert env5.db.settle_outbox[(env5.auth.id, "settle")]["lease_owner"] == "drain-worker-1"
    assert (len(_generations(env5.db)), len(_activities(env5.db, "ws-v1")), len(_benchmarks(env5.db))) == (1, 1, 1)
    assert _generations(env5.db)[0]["tokens_completion"] == 40
    assert _benchmarks(env5.db)[0]["output_tokens"] == 40
    stored5 = env5.store.get_gateway_authorization(env5.auth.id)
    assert stored5 is not None and stored5.finalized_output_tokens == 40
    # Once the drain claims and finishes the leased intent, 40-token facts remain.
    env5.db.settle_outbox[(env5.auth.id, "settle")].update(
        leased_until="2020-01-01T00:00:00Z", next_attempt_at="2020-01-01T00:00:00Z",
    )
    assert _drain_async(concurrency=1)["outcomes"]["already_settled_with_charge"] == 1
    assert env5.db.settle_outbox[(env5.auth.id, "settle")]["status"] == "done"
    assert _generations(env5.db)[0]["tokens_completion"] == 40
    stored5_after = env5.store.get_gateway_authorization(env5.auth.id)
    assert stored5_after is not None and stored5_after.finalized_output_tokens == 40

    # 6. Existing release_approved async-v1 intent is rejected with 409 by the
    # older wire (matching the synchronous async handler) and writes nothing.
    env6 = _setup_env(monkeypatch)
    assert call(env6.pair, env6.body, synchronous=False).status_code == 202
    env6.db.settle_outbox[(env6.auth.id, "settle")]["status"] = "release_approved"
    env6.mark_settled(mark=True, terminal_at=None)
    older_nine_6 = env6.older_body.model_copy(update={"actual_output_tokens": 9})
    with pytest.raises(HTTPException) as caught6:
        gateway._settle_gateway_authorization(older_nine_6, success=True, settings=env6.cfg)
    assert caught6.value.status_code == 409
    assert "abandoned" in str(caught6.value.detail).lower()
    assert env6.db.gateway_authorizations[env6.auth.id].get("finalized_generation_id") is None
    assert (len(_generations(env6.db)), len(_activities(env6.db, "ws-v1")), len(_benchmarks(env6.db))) == (0, 0, 0)

    # 7. Existing release_approved async-v1 intent when the mark lands before
    # enqueue in _settle_leased_authorization (ENQ_EXISTS_TERMINAL) also rejects
    # with 409 and writes nothing.
    env7 = _setup_env(monkeypatch)
    assert call(env7.pair, env7.body, synchronous=False).status_code == 202
    env7.db.settle_outbox[(env7.auth.id, "settle")]["status"] = "release_approved"
    real_outbox7 = gateway.spanner_settle_outbox()

    class _MarkOnEnqueue7:
        def __getattr__(self, name: str) -> Any:
            return getattr(real_outbox7, name)

        def enqueue(self, *args: Any, **kwargs: Any) -> Any:
            env7.mark_settled(mark=True, terminal_at=None)
            return real_outbox7.enqueue(*args, **kwargs)

    older_nine_7 = env7.older_body.model_copy(update={"actual_output_tokens": 9})
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(gateway, "spanner_settle_outbox", lambda: _MarkOnEnqueue7())
        with pytest.raises(HTTPException) as caught7:
            gateway._settle_gateway_authorization(older_nine_7, success=True, settings=env7.cfg)
    assert caught7.value.status_code == 409
    assert env7.db.gateway_authorizations[env7.auth.id].get("finalized_generation_id") is None
    assert (len(_generations(env7.db)), len(_activities(env7.db, "ws-v1")), len(_benchmarks(env7.db))) == (0, 0, 0)

    # 8. Dead async-v1 intent (40 output tokens) vs older-wire (9 output tokens):
    # accepted 40-token facts survive.
    env8 = _setup_env(monkeypatch)
    assert call(env8.pair, env8.body, synchronous=False).status_code == 202
    env8.db.settle_outbox[(env8.auth.id, "settle")].update(
        status="dead", attempts=8, last_error="exhausted",
    )
    env8.mark_settled(mark=True, terminal_at=None)
    older_nine_8 = env8.older_body.model_copy(update={"actual_output_tokens": 9})
    data8 = gateway._settle_gateway_authorization(older_nine_8, success=True, settings=env8.cfg)["data"]
    assert data8["finalization_outcome"] == "refunded" and data8["cost_microdollars"] == 0
    assert _generations(env8.db)[0]["tokens_completion"] == 40
    stored8 = env8.store.get_gateway_authorization(env8.auth.id)
    assert stored8 is not None and stored8.finalized_output_tokens == 40


@pytest.mark.parametrize(
    "path",
    ["older_reconcile_async", "async_sync", "memory_dead_duplicate"],
)
def test_zero_reap_abandonment_guard_at_transaction_boundary(
    monkeypatch: pytest.MonkeyPatch,
    path: str,
) -> None:
    """Should-fix 3: changing a matching dead async-v1 intent to
    release_approved after the caller's last lookup and immediately before
    typed_record_zero_reap_settle must reject and commit zero records on all
    three zero-reap reconciliation paths."""
    handoff_mode = "memory" if path == "memory_dead_duplicate" else "outbox"
    env = _setup_env(monkeypatch, handoff_mode=handoff_mode)
    row = row_for(env.pair, env.body)
    SpannerSettleOutbox(env.db, _ParamTypes).enqueue(row, initial_delay_seconds=0)
    env.db.settle_outbox[(env.auth.id, "settle")].update(
        status="dead",
        attempts=8,
        last_error="exhausted",
        next_attempt_at=None,
        async_version=1,
        payload_hash=row.payload_hash,
    )
    env.mark_settled(mark=True, terminal_at=None)

    orig_record = storage_gcp.SpannerStore.typed_record_zero_reap_settle
    flipped = {"n": 0}

    def abandon_at_txn_boundary(self: Any, authorization_id: str, *args: Any, **kwargs: Any) -> Any:
        if authorization_id == env.auth.id and kwargs.get("intent_payload_hash") is not None:
            flipped["n"] += 1
            env.db.settle_outbox[(env.auth.id, "settle")]["status"] = "release_approved"
        return orig_record(self, authorization_id, *args, **kwargs)

    rollbacks_before = env.db.rollback_calls
    if path == "memory_dead_duplicate":
        clock = Clock()
        writer = async_memory.MemoryHandoff(clock=clock)
        writer.thread = ParkedThread()
        env.rt.memory = writer
        accepted = call(env.pair, env.body, synchronous=False)
        assert accepted.status_code == 202
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(
                storage_gcp.SpannerStore,
                "typed_record_zero_reap_settle",
                abandon_at_txn_boundary,
            )
            with writer_clock(monkeypatch, clock):
                assert writer.write_once() is True
        assert not writer.index and writer.lost == 0
    elif path == "older_reconcile_async":
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(
                storage_gcp.SpannerStore,
                "typed_record_zero_reap_settle",
                abandon_at_txn_boundary,
            )
            with pytest.raises(HTTPException) as caught:
                env.run_path("older")
        assert caught.value.status_code == 409
        assert "abandoned" in str(caught.value.detail).lower()
    else:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(
                storage_gcp.SpannerStore,
                "typed_record_zero_reap_settle",
                abandon_at_txn_boundary,
            )
            with pytest.raises(HTTPException) as caught:
                env.run_path("async_sync")
        assert caught.value.status_code == 409
        assert "abandoned" in str(caught.value.detail).lower()

    assert flipped["n"] == 1
    assert env.db.rollback_calls > rollbacks_before
    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (0, 0, 0)
    assert env.db.gateway_authorizations[env.auth.id].get("finalized_generation_id") is None
    assert env.db.settle_outbox[(env.auth.id, "settle")]["status"] == "release_approved"



def test_memory_handoff_dead_intent_duplicate_writes_zero_reap_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Should-fix 7 (second half): an existing matching dead async-v1 intent on
    a marked zero-reap row must not discard the memory entry without writing
    records; conflicting dead intents remain rejected."""
    env = _setup_env(monkeypatch, handoff_mode="memory")
    # Seed a matching dead async-v1 intent directly (outbox mode enqueue, then mark dead).
    row = row_for(env.pair, env.body)
    SpannerSettleOutbox(env.db, _ParamTypes).enqueue(row, initial_delay_seconds=0)
    env.db.settle_outbox[(env.auth.id, "settle")].update(
        status="dead", attempts=8, last_error="exhausted", async_version=1, payload_hash=row.payload_hash,
    )
    env.mark_settled(mark=True, terminal_at=None)

    clock = Clock()
    writer = async_memory.MemoryHandoff(clock=clock)
    writer.thread = ParkedThread()
    env.rt.memory = writer

    accepted = call(env.pair, env.body, synchronous=False)
    assert accepted.status_code == 202

    # First write attempt hits a transient error and retries; second succeeds.
    orig_record = storage_gcp.SpannerStore.typed_record_zero_reap_settle
    calls = {"n": 0}

    def flaky(self: Any, *args: Any, **kwargs: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            raise DeadlineExceeded("transient")
        return orig_record(self, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patch, writer_clock(monkeypatch, clock):
        patch.setattr(storage_gcp.SpannerStore, "typed_record_zero_reap_settle", flaky)
        assert writer.write_once()
        assert len(writer.index) == 1 and _generations(env.db) == []
        clock.value += 0.2
        assert writer.write_once()
    assert not writer.index and writer.lost == 0
    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (1, 1, 1)

    # Conflicting dead intent writes nothing and drops as conflict.
    env_c = _setup_env(monkeypatch, handoff_mode="memory")
    row_c = row_for(env_c.pair, env_c.body)
    SpannerSettleOutbox(env_c.db, _ParamTypes).enqueue(row_c, initial_delay_seconds=0)
    env_c.db.settle_outbox[(env_c.auth.id, "settle")].update(
        status="dead", attempts=8, last_error="exhausted", async_version=1, payload_hash="different-hash",
    )
    env_c.mark_settled(mark=True, terminal_at=None)
    clock_c = Clock()
    writer_c = async_memory.MemoryHandoff(clock=clock_c)
    writer_c.thread = ParkedThread()
    env_c.rt.memory = writer_c
    assert call(env_c.pair, env_c.body, synchronous=False).status_code == 202
    with writer_clock(monkeypatch, clock_c):
        assert writer_c.write_once()
    assert not writer_c.index and writer_c.lost == 0
    assert (len(_generations(env_c.db)), len(_activities(env_c.db, "ws-v1")), len(_benchmarks(env_c.db))) == (0, 0, 0)


@pytest.mark.parametrize("path", ["older", "async_sync", "drained"])
def test_zero_reap_settle_beside_existing_inline_refund_benchmark(
    monkeypatch: pytest.MonkeyPatch, path: str,
) -> None:
    """Should-fix 8/9: section 4.4 permits an actual inline refund's benchmark
    sample alongside the delayed settle's benchmark sample (2 distinct samples,
    no 3rd on replay)."""
    env = _setup_env(monkeypatch)
    if path == "drained":
        assert call(env.pair, env.body, synchronous=False).status_code == 202
    refund_body = env.older_body.model_copy(
        update={
            "status": "error",
            "error_status": 502,
            "error_type": "provider_error",
            "actual_output_tokens": 0,
        }
    )
    refund_data = gateway._settle_gateway_authorization(
        refund_body, success=False, settings=env.cfg,
    )["data"]
    assert refund_data["finalization_outcome"] == "refunded" and refund_data["cost_microdollars"] == 0
    assert len(env.db.analytics_outbox) == 1
    refund_event_id = env.db.analytics_outbox[0]["event_id"]
    assert _benchmarks(env.db)[0]["status"] == "error"

    # Seed the zero-reap mark onto the row finalized by the inline refund.
    env.db.gateway_authorizations[env.auth.id]["zero_reap_at"] = FIXED_NOW
    env.db._global_version += 1
    env.db.gateway_authorization_versions[env.auth.id] = env.db._global_version
    env.fleet.seen.clear()

    env.run_path(path)
    assert env.fleet.seen == []
    assert len(_generations(env.db)) == 1
    assert len(_activities(env.db, "ws-v1")) == 1
    assert len(env.db.analytics_outbox) == 2
    event_ids = [row["event_id"] for row in env.db.analytics_outbox]
    assert len(set(event_ids)) == 2 and refund_event_id in event_ids
    statuses = {sample["status"] for sample in _benchmarks(env.db)}
    assert statuses == {"error", "success"}

    # Replaying writes no third benchmark sample.
    env.run_path("older")
    assert len(env.db.analytics_outbox) == 2


def test_fake_duplicate_generation_unrelated_auth_still_raises_already_exists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Should-fix 10: mutating an unrelated gateway authorization must not
    turn a genuine duplicate generation INSERT into a retryable Aborted."""
    from trusted_router.storage_gcp_generation_records import generation_insert_statement

    env = _setup_env(monkeypatch)
    other = GatewayAuthorization(
        id="gwa-unrelated-auth", workspace_id="ws-v1", key_hash=env.key.hash,
        model_id=MODEL, provider="anthropic", usage_type=UsageType.CREDITS,
        estimated_microdollars=100, credit_reservation_id="res-unrelated",
    )
    sql, params, types = gateway_authorization_insert_statement(_ParamTypes, other, created_at=FIXED_NOW)
    env.db.run_in_transaction(lambda tx: tx.execute_update(sql, params=params, param_types=types))

    gen = env.sample_generation()
    gen_sql, gen_params, gen_types = generation_insert_statement(_ParamTypes, gen, terminal_at=FIXED_NOW)
    env.db.run_in_transaction(lambda tx: tx.execute_update(gen_sql, params=gen_params, param_types=gen_types))

    def txn(tx: Any) -> None:
        # Read an unrelated authorization, then bump its committed version outside tx.
        assert read_gateway_authorization(tx, _ParamTypes, other.id) is not None
        env.db.gateway_authorization_versions[other.id] = env.db.gateway_authorization_versions.get(other.id, 0) + 1
        tx.execute_update(gen_sql, params=gen_params, param_types=gen_types)

    with pytest.raises(FakeAlreadyExists):
        env.db.run_in_transaction(txn)


def test_authorization_serializers_omit_zero_reap_at_from_payload() -> None:
    """Nit 11: insert, settled and zero-reap serializers all strip zero_reap_at
    from JSON payload even when given an authorization carrying the mark."""
    marked = GatewayAuthorization(
        id="gwa-omit-mark", workspace_id="ws-omit", key_hash="kh-omit",
        model_id=MODEL, provider="anthropic", usage_type=UsageType.CREDITS,
        estimated_microdollars=100, credit_reservation_id="res-omit",
        settled=True, finalization_outcome="refunded", finalized_cost_microdollars=0,
        finalized_generation_id="gen-omit", zero_reap_at=FIXED_ISO,
    )
    _, insert_params, _ = gateway_authorization_insert_statement(_ParamTypes, marked, created_at=FIXED_NOW)
    _, settled_params, _ = gateway_authorization_settled_statement(_ParamTypes, marked)
    _, zero_reap_params, _ = gateway_authorization_zero_reap_settle_statement(_ParamTypes, marked)
    for params in (insert_params, settled_params, zero_reap_params):
        assert "zero_reap_at" not in json.loads(params["payload"])


def _altered_async_body(body: dict[str, Any], *, output_tokens: int = 9) -> dict[str, Any]:
    from trusted_router import billing_snapshot as billing

    changed = copy.deepcopy(body)
    changed["raw_usage"]["output_tokens"] = output_tokens
    snapshot = billing.parse_snapshot(json.dumps(changed["billing_snapshot"]))
    raw = billing.RawUsage.model_validate(changed["raw_usage"])
    observed = billing.parse_eligibility(json.dumps(changed["observed"]))
    evaluated = billing.evaluate(snapshot, changed["terminal"]["selected_endpoint"], raw, observed)
    changed["terminal"]["usage"] = evaluated.usage.model_dump(mode="json")
    changed["terminal"]["charge_micro"] = evaluated.charge_micro
    return changed


def test_durable_async_duplicate_with_marked_generation_reconciles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Must-fix 1 (interleaving 1): a durable async settle duplicate whose
    authorization has an outstanding zero-reap mark must reconcile and write
    its records before confirming 200 refunded, while keeping conflict and
    abandonment checks."""
    # 1a. Accepted async settle becomes dead, refund commits mark, identical
    # async redelivery hits AlreadyExists -> must write all 3 records.
    env = _setup_env(monkeypatch)
    assert call(env.pair, env.body, synchronous=False).status_code == 202
    env.db.settle_outbox[(env.auth.id, "settle")].update(
        status="dead", attempts=8, last_error="exhausted",
    )
    env.mark_settled(mark=True, terminal_at=None)
    env.fleet.seen.clear()
    money_before = env.money_snapshot()

    resp = call(env.pair, env.body, synchronous=False)
    view = json.loads(resp.body)["data"]["trusted_router_settlement"]
    assert resp.status_code == 200 and view["settlement_status"] == "refunded" and view["cost_microdollars"] == 0
    assert env.fleet.seen == []
    _assert_zero_reap_records(env, money_before=money_before)

    # 1b. Same dead intent with admission disabled (duplicate lookup path).
    env_dis = _setup_env(monkeypatch)
    assert call(env_dis.pair, env_dis.body, synchronous=False).status_code == 202
    env_dis.db.settle_outbox[(env_dis.auth.id, "settle")].update(
        status="dead", attempts=8, last_error="exhausted",
    )
    env_dis.mark_settled(mark=True, terminal_at=None)
    env_dis.cfg.async_settle_enabled = False
    money_dis = env_dis.money_snapshot()

    resp_dis = call(env_dis.pair, env_dis.body, synchronous=False)
    view_dis = json.loads(resp_dis.body)["data"]["trusted_router_settlement"]
    assert resp_dis.status_code == 200 and view_dis["settlement_status"] == "refunded" and view_dis["cost_microdollars"] == 0
    _assert_zero_reap_records(env_dis, money_before=money_dis)

    # 1c. Unleased pending intent redelivered asynchronously after mark writes
    # all 3 records and completes the intent atomically.
    env_pend = _setup_env(monkeypatch)
    assert call(env_pend.pair, env_pend.body, synchronous=False).status_code == 202
    env_pend.mark_settled(mark=True, terminal_at=None)
    money_pend = env_pend.money_snapshot()

    resp_pend = call(env_pend.pair, env_pend.body, synchronous=False)
    view_pend = json.loads(resp_pend.body)["data"]["trusted_router_settlement"]
    assert resp_pend.status_code == 200 and view_pend["settlement_status"] == "refunded" and view_pend["cost_microdollars"] == 0
    assert env_pend.db.settle_outbox[(env_pend.auth.id, "settle")]["status"] == "done"
    _assert_zero_reap_records(env_pend, money_before=money_pend, allow_reservation_terminal_at=True)

    # 1d. Conflicting payload on dead marked intent raises 409 and writes nothing.
    env_conf = _setup_env(monkeypatch)
    assert call(env_conf.pair, env_conf.body, synchronous=False).status_code == 202
    env_conf.db.settle_outbox[(env_conf.auth.id, "settle")].update(
        status="dead", attempts=8, last_error="exhausted",
    )
    env_conf.mark_settled(mark=True, terminal_at=None)
    with pytest.raises(HTTPException) as caught_conf:
        call(env_conf.pair, _altered_async_body(env_conf.body, output_tokens=9), synchronous=False)
    assert caught_conf.value.status_code == 409
    assert (len(_generations(env_conf.db)), len(_activities(env_conf.db, "ws-v1")), len(_benchmarks(env_conf.db))) == (0, 0, 0)

    # 1e. Abandoned release_approved marked intent raises 409 and writes nothing.
    env_ab = _setup_env(monkeypatch)
    assert call(env_ab.pair, env_ab.body, synchronous=False).status_code == 202
    env_ab.db.settle_outbox[(env_ab.auth.id, "settle")]["status"] = "release_approved"
    env_ab.mark_settled(mark=True, terminal_at=None)
    with pytest.raises(HTTPException) as caught_ab:
        call(env_ab.pair, env_ab.body, synchronous=False)
    assert caught_ab.value.status_code == 409
    assert (len(_generations(env_ab.db)), len(_activities(env_ab.db, "ws-v1")), len(_benchmarks(env_ab.db))) == (0, 0, 0)

    # 1f. Transient failure during duplicate reconciliation returns 503, never 200.
    env_err = _setup_env(monkeypatch)
    assert call(env_err.pair, env_err.body, synchronous=False).status_code == 202
    env_err.db.settle_outbox[(env_err.auth.id, "settle")].update(
        status="dead", attempts=8, last_error="exhausted",
    )
    env_err.mark_settled(mark=True, terminal_at=None)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            storage_gcp.SpannerStore,
            "typed_record_zero_reap_settle",
            lambda *_a, **_kw: (_ for _ in ()).throw(DeadlineExceeded("transient")),
        )
        with pytest.raises(HTTPException) as caught_err:
            call(env_err.pair, env_err.body, synchronous=False)
        assert caught_err.value.status_code == 503
    assert (len(_generations(env_err.db)), len(_activities(env_err.db, "ws-v1")), len(_benchmarks(env_err.db))) == (0, 0, 0)


@pytest.mark.parametrize("inserted_status", ["pending", "dead", "conflict", "release_approved"])
def test_sync_second_lookup_duplicate_after_mark_reconciles(
    monkeypatch: pytest.MonkeyPatch,
    inserted_status: str,
) -> None:
    """Must-fix 1 (interleaving 2): synchronous async-v1 misses its first intent
    lookup; another request inserts the intent and a zero-reap refund commits
    the mark before the second lookup. Matching pending/dead intents must
    reconcile before confirming 200 refunded; conflicting and release_approved
    intents must reject with 409 and write nothing."""
    env = _setup_env(monkeypatch)
    orig_get = SpannerSettleOutbox.get
    raced = {"done": False}
    base_row = row_for(env.pair, env.body)

    def race_between_lookups(self: Any, authorization_id: str, intent_kind: str) -> Any:
        result = orig_get(self, authorization_id, intent_kind)
        if not raced["done"] and authorization_id == env.auth.id and intent_kind == "settle":
            raced["done"] = True
            assert result is None
            seeded = (
                dataclasses.replace(base_row, payload_hash="conflict-hash")
                if inserted_status == "conflict"
                else base_row
            )
            env.db.settle_outbox[(env.auth.id, "settle")] = {
                "authorization_id": seeded.authorization_id,
                "intent_kind": "settle",
                "settle_origin": "typed",
                "reservation_id": seeded.reservation_id,
                "actual_cost_micro": seeded.actual_cost_micro,
                "selected_endpoint_id": seeded.selected_endpoint_id,
                "model_id": seeded.model_id,
                "selected_usage_type": seeded.selected_usage_type,
                "settle_body": seeded.settle_body,
                "status": "pending" if inserted_status == "conflict" else inserted_status,
                "attempts": 8 if inserted_status == "dead" else 0,
                "last_error": "exhausted" if inserted_status == "dead" else None,
                "next_attempt_at": "2099-01-01T00:00:00Z" if inserted_status in ("pending", "conflict") else None,
                "lease_owner": None,
                "leased_until": None,
                "created_at": FIXED_ISO,
                "updated_at": FIXED_ISO,
                "terminal_at": None,
                "async_version": 1,
                "workspace_id": seeded.workspace_id,
                "snapshot_hash": seeded.snapshot_hash,
                "payload_hash": seeded.payload_hash,
            }
            env.mark_settled(mark=True, terminal_at=None)
        return result

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(SpannerSettleOutbox, "get", race_between_lookups)
        if inserted_status in ("conflict", "release_approved"):
            with pytest.raises(HTTPException) as caught:
                env.run_path("async_sync")
            assert caught.value.status_code == 409
            assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (0, 0, 0)
            assert env.db.gateway_authorizations[env.auth.id].get("finalized_generation_id") is None
            return
        resp = env.run_path("async_sync")

    assert raced["done"] is True
    view = json.loads(resp.body)["data"]["trusted_router_settlement"]
    assert resp.status_code == 200 and view["settlement_status"] == "refunded" and view["cost_microdollars"] == 0
    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (1, 1, 1)
    assert env.db.gateway_authorizations[env.auth.id]["finalized_generation_id"] == generation_id_for_authorization(env.auth.id)
    if inserted_status == "pending":
        assert env.db.settle_outbox[(env.auth.id, "settle")]["status"] == "done"


@pytest.mark.parametrize(
    ("auth_state", "expected_status", "expected_cost"),
    [
        ("open", "failed", 306),
        ("ordinary_refund", "refunded", 0),
    ],
)
def test_sync_second_lookup_unmarked_release_approved_keeps_parent_response(
    monkeypatch: pytest.MonkeyPatch,
    auth_state: str,
    expected_status: str,
    expected_cost: int,
) -> None:
    """Synchronous async-v1 misses its first intent lookup; another request
    inserts a matching release_approved intent before the second lookup on an
    unmarked authorization (open or ordinary refund). Must answer with the
    parent 200 status and body without entering finish() or doing an extra
    outbox read."""
    env = _setup_env(monkeypatch)
    orig_get = SpannerSettleOutbox.get
    raced = {"done": False}
    outbox_gets = {"n": 0}
    base_row = row_for(env.pair, env.body)

    def race_between_lookups(self: Any, authorization_id: str, intent_kind: str) -> Any:
        outbox_gets["n"] += 1
        result = orig_get(self, authorization_id, intent_kind)
        if not raced["done"] and authorization_id == env.auth.id and intent_kind == "settle":
            raced["done"] = True
            assert result is None
            env.db.settle_outbox[(env.auth.id, "settle")] = {
                "authorization_id": base_row.authorization_id,
                "intent_kind": "settle",
                "settle_origin": "typed",
                "reservation_id": base_row.reservation_id,
                "actual_cost_micro": base_row.actual_cost_micro,
                "selected_endpoint_id": base_row.selected_endpoint_id,
                "model_id": base_row.model_id,
                "selected_usage_type": base_row.selected_usage_type,
                "settle_body": base_row.settle_body,
                "status": "release_approved",
                "attempts": 0,
                "last_error": None,
                "next_attempt_at": None,
                "lease_owner": None,
                "leased_until": None,
                "created_at": FIXED_ISO,
                "updated_at": FIXED_ISO,
                "terminal_at": None,
                "async_version": 1,
                "workspace_id": base_row.workspace_id,
                "snapshot_hash": base_row.snapshot_hash,
                "payload_hash": base_row.payload_hash,
            }
            if auth_state == "ordinary_refund":
                env.mark_settled(mark=False, outcome="refunded", cost_micro=0, generation_id=None)
        return result

    outbox_sql_before = sum(1 for sql in env.db.snapshot_sql if "FROM tr_settle_outbox" in sql)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(SpannerSettleOutbox, "get", race_between_lookups)
        resp = env.run_path("async_sync")

    assert raced["done"] is True
    assert outbox_gets["n"] == 2
    assert sum(1 for sql in env.db.snapshot_sql if "FROM tr_settle_outbox" in sql) - outbox_sql_before == 2
    sid = f"{env.auth.id}.settle"
    assert resp.status_code == 200
    assert json.loads(resp.body) == {
        "data": {
            "acceptance": {
                "status": "duplicate",
                "payload_hash": base_row.payload_hash,
                "settlement_status": expected_status,
            },
            "trusted_router_settlement": {
                "v": 1,
                "settlement_id": sid,
                "settlement_status": expected_status,
                "cost_microdollars": expected_cost,
                "status_url": f"/v1/settlements/{sid}",
                "poll_after_ms": None,
            },
        },
    }
    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (0, 0, 0)
    assert env.db.gateway_authorizations[env.auth.id].get("finalized_generation_id") is None


@pytest.mark.parametrize("disabled_writer", ["record_method", "activity", "generation", "benchmark"])
def test_zero_reap_missing_recording_capability_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    disabled_writer: str,
) -> None:
    """Should-fix 5: on a marked row, missing any recording capability must
    park in the drain or answer 503 on synchronous routes, writing zero records
    and leaving finalized_generation_id unset."""
    from trusted_router.storage_errors import StoreUnavailable

    # Older wire -> 503, zero records, finalized_generation_id stays NULL.
    env = _setup_env(monkeypatch)
    env.mark_settled(mark=True, terminal_at=None)
    with pytest.MonkeyPatch.context() as patch:
        if disabled_writer == "record_method":
            patch.setattr(storage_gcp.SpannerStore, "typed_record_zero_reap_settle", None)
        elif disabled_writer == "activity":
            env.store._operational_analytics_outbox = None
        elif disabled_writer == "generation":
            env.store._generation_records_enabled = False
        else:
            env.store.generation_store._analytics_outbox = None
            env.store.generation_store._analytics_outbox_enabled = False
        if disabled_writer != "record_method":
            with pytest.raises(StoreUnavailable):
                env.store.typed_record_zero_reap_settle(
                    env.auth.id, generation=env.sample_generation(), now=FIXED_NOW,
                )
        with pytest.raises(HTTPException) as caught:
            env.run_path("older")
        assert caught.value.status_code == 503
    assert env.db.gateway_authorizations[env.auth.id].get("finalized_generation_id") is None
    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (0, 0, 0)

    # Drain -> parks (PARK_TYPED_UNAVAILABLE), leaves intent pending, zero records.
    env_d = _setup_env(monkeypatch)
    assert call(env_d.pair, env_d.body, synchronous=False).status_code == 202
    env_d.mark_settled(mark=True, terminal_at=None)
    env_d.db.settle_outbox[(env_d.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
    with pytest.MonkeyPatch.context() as patch:
        if disabled_writer == "record_method":
            patch.setattr(storage_gcp.SpannerStore, "typed_record_zero_reap_settle", None)
        elif disabled_writer == "activity":
            env_d.store._operational_analytics_outbox = None
        elif disabled_writer == "generation":
            env_d.store._generation_records_enabled = False
        else:
            env_d.store.generation_store._analytics_outbox = None
            env_d.store.generation_store._analytics_outbox_enabled = False
        result = _drain_async(concurrency=1)
        assert result["outcomes"]["park_typed_unavailable"] == 1
    assert env_d.db.settle_outbox[(env_d.auth.id, "settle")]["status"] == "pending"
    assert env_d.db.gateway_authorizations[env_d.auth.id].get("finalized_generation_id") is None
    assert (len(_generations(env_d.db)), len(_activities(env_d.db, "ws-v1")), len(_benchmarks(env_d.db))) == (0, 0, 0)


@pytest.mark.parametrize("reread_mode", ["none", "transient_error"])
def test_zero_reap_missed_guard_with_unreadable_winner_stays_unconfirmed(
    monkeypatch: pytest.MonkeyPatch,
    reread_mode: str,
) -> None:
    """Should-fix 5: when typed_record_zero_reap_settle returns None (missed
    guard) and the winner read returns None or fails transiently, the older
    wire answers 503 and the drain parks instead of confirming completion."""
    orig_read = storage_gcp.SpannerStore.get_gateway_authorization

    # 1. Older wire: first read sees marked row, guard returns None, second read
    # fails or returns None -> must raise 503.
    env = _setup_env(monkeypatch)
    env.mark_settled(mark=True, terminal_at=None)
    reads = {"n": 0}

    def unreadable_second(self: Any, authorization_id: str) -> Any:
        reads["n"] += 1
        if reads["n"] == 1:
            return orig_read(self, authorization_id)
        if reread_mode == "transient_error":
            raise DeadlineExceeded("winner unreadable")
        return None

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(storage_gcp.SpannerStore, "typed_record_zero_reap_settle", lambda *_a, **_kw: None)
        patch.setattr(storage_gcp.SpannerStore, "get_gateway_authorization", unreadable_second)
        with pytest.raises(HTTPException) as caught:
            env.run_path("older")
        assert caught.value.status_code == 503

    # 2. Drain: first read sees marked row, guard returns None, second read fails
    # or returns None -> must park and keep intent pending.
    env_d = _setup_env(monkeypatch)
    assert call(env_d.pair, env_d.body, synchronous=False).status_code == 202
    env_d.mark_settled(mark=True, terminal_at=None)
    env_d.db.settle_outbox[(env_d.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
    reads_d = {"n": 0}

    def unreadable_second_drain(self: Any, authorization_id: str) -> Any:
        reads_d["n"] += 1
        if reads_d["n"] == 1:
            return orig_read(self, authorization_id)
        if reread_mode == "transient_error":
            raise DeadlineExceeded("winner unreadable")
        return None

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(storage_gcp.SpannerStore, "typed_record_zero_reap_settle", lambda *_a, **_kw: None)
        patch.setattr(storage_gcp.SpannerStore, "get_gateway_authorization", unreadable_second_drain)
        result = _drain_async(concurrency=1)
        assert result["outcomes"]["park_typed_unavailable"] == 1
    assert env_d.db.settle_outbox[(env_d.auth.id, "settle")]["status"] == "pending"


def test_fake_spanner_rejects_zero_reap_sql_mutations_like_native(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Should-fix 7: the fake rejects duplicate UPDATE assignments, 129-char
    generation IDs, unknown admission predicates, and trailing AND settled=false
    on marked admission with the same errors/row counts as the native emulator."""
    from google.api_core.exceptions import InvalidArgument

    env = _setup_env(monkeypatch)
    env.mark_settled(mark=True, terminal_at=None)
    marked_auth = env.store.get_gateway_authorization(env.auth.id)
    assert marked_auth is not None
    marked_auth.record_zero_reap_generation(env.sample_generation())
    zr_sql, zr_params, zr_types = gateway_authorization_zero_reap_settle_statement(_ParamTypes, marked_auth)

    # 1. Assign finalized_generation_id twice -> InvalidArgument.
    dup_assign_sql = zr_sql.replace(
        "finalized_generation_id=@finalized_generation_id",
        "finalized_generation_id=@finalized_generation_id, "
        "finalized_generation_id=@finalized_generation_id",
    )
    with pytest.raises(InvalidArgument):
        env.db.run_in_transaction(
            lambda tx: tx.execute_update(dup_assign_sql, params=zr_params, param_types=zr_types)
        )

    # 2. Supply a 129-character generation ID -> FailedPrecondition.
    long_params = {**zr_params, "finalized_generation_id": "g" * 129}
    with pytest.raises(FailedPrecondition):
        env.db.run_in_transaction(
            lambda tx: tx.execute_update(zr_sql, params=long_params, param_types=zr_types)
        )

    # 3. Append an unknown admission predicate -> InvalidArgument.
    row = row_for(env.pair, env.body)
    adm_sql, adm_params, adm_types = storage_gcp_async_settle.async_zero_reap_admission_statement(
        _ParamTypes, row
    )
    unknown_pred_sql = adm_sql + " AND unknown_column=1"
    with pytest.raises(InvalidArgument):
        env.db.run_in_transaction(
            lambda tx: tx.execute_update(unknown_pred_sql, params=adm_params, param_types=adm_types)
        )

    # 4. Append AND settled=false to marked admission -> 0 rows (matches native).
    contradictory_sql = adm_sql + " AND settled=false"
    rows_updated = env.db.run_in_transaction(
        lambda tx: tx.execute_update(contradictory_sql, params=adm_params, param_types=adm_types)
    )
    assert rows_updated == 0

    # 5. Removing outer authorization_id=@aid on a mismatched reservation returns
    # 1 row natively (while keeping it returns 0 rows).
    assert env.auth.credit_reservation_id is not None
    env.db.reservations[env.auth.credit_reservation_id]["authorization_id"] = "other-auth"
    assert env.db.run_in_transaction(
        lambda tx: tx.execute_update(adm_sql, params=adm_params, param_types=adm_types)
    ) == 0
    without_outer_auth_sql = adm_sql.replace(" AND authorization_id=@aid", "", 1)
    assert env.db.run_in_transaction(
        lambda tx: tx.execute_update(without_outer_auth_sql, params=adm_params, param_types=adm_types)
    ) == 1

    # 6. Adding AND a.settled=true to the outbox-authorization LEFT JOIN WHERE
    # clause for an orphan outbox row returns 0 rows natively (unmodified returns 1).
    outbox = SpannerSettleOutbox(env.db, _ParamTypes)
    outbox.enqueue(row, initial_delay_seconds=0)
    del env.db.gateway_authorizations[env.auth.id]
    join_sql = CURRENT_MEMORY_OUTBOX_GET_SQL
    join_params = {"aid": env.auth.id, "kind": "settle"}
    join_types = {"aid": _ParamTypes.STRING, "kind": _ParamTypes.STRING}
    with env.db.snapshot() as snap:
        assert len(list(snap.execute_sql(join_sql, params=join_params, param_types=join_types))) == 1
    with env.db.snapshot() as snap:
        assert len(list(snap.execute_sql(
            join_sql + " AND a.settled=true", params=join_params, param_types=join_types,
        ))) == 0

    # 7. Unknown predicate on the join raises InvalidArgument natively.
    with env.db.snapshot() as snap, pytest.raises(InvalidArgument):
        list(snap.execute_sql(
            join_sql + " AND a.unknown_column=1", params=join_params, param_types=join_types,
        ))
    bad_on_sql = join_sql.replace(
        "ON a.authorization_id=o.authorization_id",
        "ON a.authorization_id=o.authorization_id AND a.unknown_column=1",
    )
    with env.db.snapshot() as snap, pytest.raises(InvalidArgument):
        list(snap.execute_sql(bad_on_sql, params=join_params, param_types=join_types))


def test_pricing_error_duplicate_reconciles_marked_zero_reap_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An evaluator disagreement on a previously accepted async settle duplicate
    must still reconcile an outstanding zero-reap mark and write all three
    records before answering 200 refunded."""
    env = _setup_env(monkeypatch)
    assert call(env.pair, env.body, synchronous=False).status_code == 202
    env.db.settle_outbox[(env.auth.id, "settle")].update(
        status="dead", attempts=8, last_error="exhausted",
    )
    env.mark_settled(mark=True, terminal_at=None)
    env.fleet.seen.clear()
    money_before = env.money_snapshot()

    # Alter raw_usage while keeping terminal unchanged so price() raises HTTPException
    # while canonical_hash(terminal) matches the accepted intent's payload_hash.
    mismatched_raw_body = copy.deepcopy(env.body)
    mismatched_raw_body["raw_usage"]["output_tokens"] += 1

    resp = call(env.pair, mismatched_raw_body, synchronous=False)
    view = json.loads(resp.body)["data"]["trusted_router_settlement"]
    assert resp.status_code == 200
    assert view["settlement_status"] == "refunded"
    assert view["cost_microdollars"] == 0
    assert env.fleet.seen == []
    _assert_zero_reap_records(env, money_before=money_before)


@pytest.mark.parametrize("existing_status", ["pending", "dead"])
def test_excluded_cohort_duplicate_reconciles_marked_zero_reap_generation(
    monkeypatch: pytest.MonkeyPatch,
    existing_status: str,
) -> None:
    """An excluded-cohort retry on a previously accepted async settle duplicate
    must reconcile an outstanding zero-reap mark and write all three records
    before answering 200 refunded."""
    env = _setup_env(monkeypatch)
    assert call(env.pair, env.body, synchronous=False).status_code == 202
    if existing_status == "dead":
        env.db.settle_outbox[(env.auth.id, "settle")].update(
            status="dead", attempts=8, last_error="exhausted",
        )
    env.mark_settled(mark=True, terminal_at=None)
    env.fleet.seen.clear()
    money_before = env.money_snapshot()

    excluded_body = copy.deepcopy(env.body)
    excluded_body["observed"]["tool_cost"] = True

    resp = call(env.pair, excluded_body, synchronous=False)
    view = json.loads(resp.body)["data"]["trusted_router_settlement"]
    assert resp.status_code == 200
    assert view["settlement_status"] == "refunded"
    assert view["cost_microdollars"] == 0
    assert env.fleet.seen == []
    _assert_zero_reap_records(
        env,
        money_before=money_before,
        allow_reservation_terminal_at=(existing_status == "pending"),
    )
    if existing_status == "pending":
        assert env.db.settle_outbox[(env.auth.id, "settle")]["status"] == "done"


@pytest.mark.parametrize("rejection", ["region", "pilot_overlap", "admission"])
@pytest.mark.parametrize("existing_status", ["pending", "dead"])
def test_find_duplicate_rejection_reconciles_marked_zero_reap_generation(
    monkeypatch: pytest.MonkeyPatch,
    rejection: str,
    existing_status: str,
) -> None:
    """Region rejection, pilot overlap removal, and admission rejection must
    still reconcile a previously accepted async settle duplicate against a
    marked zero-reap authorization and write one generation, activity row,
    and benchmark before answering 200 refunded."""
    from trusted_router.services.async_settle import (
        Admission,
        AdmissionCache,
        DrainHealth,
        admission_cap,
    )

    env = _setup_env(monkeypatch)
    assert call(env.pair, env.body, synchronous=False).status_code == 202
    if existing_status == "dead":
        env.db.settle_outbox[(env.auth.id, "settle")].update(
            status="dead", attempts=8, last_error="exhausted",
        )
    env.mark_settled(mark=True, terminal_at=None)
    env.fleet.seen.clear()
    money_before = env.money_snapshot()

    if rejection == "region":
        env.cfg.serving_region = "europe-west4"
        env.cfg.async_settle_accept_regions = "us-central1"
        env.cfg.parse_accept_regions()
        assert not env.cfg.async_settle_accept_region_allowed()
    elif rejection == "pilot_overlap":
        env.cfg.async_settle_fastpath_overlap_workspaces = ""
        env.cfg.parse_fastpath_overlap_workspaces()
        assert env.cfg.async_settle_accept_region_allowed()
        assert not env.cfg.async_settle_pilot_allows(env.auth.workspace_id)
    elif rejection == "admission":
        assert env.cfg.async_settle_accept_region_allowed()
        assert env.cfg.async_settle_pilot_allows(env.auth.workspace_id)
        cap = admission_cap(2, env.cfg.async_settle_pilot_cap_micro)
        assert cap is not None
        cache = AdmissionCache(lambda _ws: Admission(cap + 1, 2), clock=lambda: 10.0)
        cache.health = DrainHealth(10.0, 0)
        env.rt.admission = cache
        assert not cache.eligible(env.auth.workspace_id, env.cfg.async_settle_pilot_cap_micro)
    else:
        raise AssertionError(f"unexpected rejection: {rejection}")

    resp = call(env.pair, env.body, synchronous=False)
    view = json.loads(resp.body)["data"]["trusted_router_settlement"]
    assert resp.status_code == 200
    assert view["settlement_status"] == "refunded"
    assert view["cost_microdollars"] == 0
    assert env.fleet.seen == []
    _assert_zero_reap_records(
        env,
        money_before=money_before,
        allow_reservation_terminal_at=(existing_status == "pending"),
    )
    if existing_status == "pending":
        assert env.db.settle_outbox[(env.auth.id, "settle")]["status"] == "done"


def test_marked_older_wire_settle_records_exactly_one_shape_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A marked older-wire zero-reap settle must increment the older-wire shape
    counter once on recording, once on a failed recording attempt, and once on
    replay."""
    from trusted_router.services import shape_counts

    fresh_settles = shape_counts.MinuteCounts("settle_shapes", names=shape_counts.SETTLES.names)
    monkeypatch.setattr(shape_counts, "SETTLES", fresh_settles)

    env = _setup_env(monkeypatch)
    env.mark_settled(mark=True, terminal_at=None)
    auth_before = env.store.get_gateway_authorization(env.auth.id)
    assert auth_before is not None
    expected_sig = shape_counts.older_settle_signature(env.older_body, auth_before, success=True)

    # Failed zero-reap recording still counts the older-wire request once.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            storage_gcp.SpannerStore,
            "typed_record_zero_reap_settle",
            lambda *_a, **_kw: (_ for _ in ()).throw(DeadlineExceeded("transient")),
        )
        with pytest.raises(HTTPException) as caught:
            env.run_path("older")
        assert caught.value.status_code == 503
    assert fresh_settles.pending() == {expected_sig: 1}

    # Successful retry records the generation and increments the count to 2.
    res = env.run_path("older")
    assert res["finalization_outcome"] == "refunded" and res["cost_microdollars"] == 0
    assert fresh_settles.pending() == {expected_sig: 2}

    # Replay after generation is recorded increments the count to 3.
    replay_res = env.run_path("older")
    assert replay_res["finalization_outcome"] == "refunded" and replay_res["cost_microdollars"] == 0
    assert fresh_settles.pending() == {expected_sig: 3}


def test_marked_older_wire_settle_guards_booking_capture_and_price_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A marked older-wire zero-reap settle must skip booking-side capture and
    price diagnostics before _settled_replay_response runs its single replay
    capture."""
    from trusted_router.services import async_settle_shadow

    env = _setup_env(monkeypatch)
    env.cfg._async_settle_shadow_workspace_ids = frozenset({env.auth.workspace_id})
    env.mark_settled(mark=True, terminal_at=None)

    v2_replays: list[bool] = []
    price_booking_flags: list[bool] = []

    def spy_v2_capture(
        settings: Any,
        authorization: Any,
        body: Any,
        endpoint: Any,
        snapshot: Any,
        *,
        replay: bool,
    ) -> None:
        v2_replays.append(replay)

    def spy_capture_prices(
        authorization: Any,
        endpoint: Any,
        snapshot: Any,
        endpoints: Any,
        *,
        prices_match_booking: bool = True,
    ) -> None:
        price_booking_flags.append(prices_match_booking)

    monkeypatch.setattr(gateway, "_v2_capture_hook", spy_v2_capture)
    monkeypatch.setattr(async_settle_shadow, "capture_prices", spy_capture_prices)

    res = env.run_path("older")
    assert res["finalization_outcome"] == "refunded" and res["cost_microdollars"] == 0
    assert v2_replays == [True]
    assert price_booking_flags == [False]

    replay_res = env.run_path("older")
    assert replay_res["finalization_outcome"] == "refunded" and replay_res["cost_microdollars"] == 0
    assert v2_replays == [True, True]
    assert price_booking_flags == [False, False]


def test_resolve_duplicate_reads_authorization_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Resolving a duplicate async settle without zero-reap reconciliation must
    read tr_gateway_authorization once and reuse that authorization in response()."""
    env = _setup_env(monkeypatch)
    assert call(env.pair, env.body, synchronous=False).status_code == 202
    env.mark_settled(mark=False, outcome="refunded", cost_micro=0, generation_id=None)

    orig_read = storage_gcp.SpannerStore.get_gateway_authorization
    auth_reads = {"n": 0}

    def count_auth_reads(self: Any, authorization_id: str) -> Any:
        auth_reads["n"] += 1
        return orig_read(self, authorization_id)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(storage_gcp.SpannerStore, "get_gateway_authorization", count_auth_reads)
        resp = call(env.pair, env.body, synchronous=False)

    view = json.loads(resp.body)["data"]["trusted_router_settlement"]
    assert resp.status_code == 200
    assert view["settlement_status"] == "refunded"
    assert view["cost_microdollars"] == 0
    assert auth_reads["n"] == 1


def test_memory_handoff_dead_duplicate_reconciles_accepted_facts_not_queued_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When memory handoff reconciles a dead duplicate on a marked zero-reap row,
    it must apply the accepted durable row's frozen facts rather than the queued
    retry's settle_body."""
    env = _setup_env(monkeypatch, handoff_mode="memory")
    accepted_row = row_for(env.pair, env.body)
    assert accepted_row.settle_body is not None
    accepted_body = json.loads(accepted_row.settle_body)
    accepted_body["request_id"] = "req-accepted-frozen-facts"
    accepted_body["gateway_request_id"] = TRACE_ID
    accepted_row = dataclasses.replace(
        accepted_row,
        settle_body=json.dumps(accepted_body, sort_keys=True, separators=(",", ":")),
    )
    SpannerSettleOutbox(env.db, _ParamTypes).enqueue(accepted_row, initial_delay_seconds=0)
    env.db.settle_outbox[(env.auth.id, "settle")].update(
        status="dead",
        attempts=8,
        last_error="exhausted",
        async_version=1,
        payload_hash=accepted_row.payload_hash,
    )
    env.mark_settled(mark=True, terminal_at=None)

    clock = Clock()
    writer = async_memory.MemoryHandoff(clock=clock)
    writer.thread = ParkedThread()
    env.rt.memory = writer
    queued_body = json.loads(row_for(env.pair, env.body).settle_body or "{}")
    queued_body["request_id"] = "req-queued-retry-body"
    queued_row = dataclasses.replace(
        row_for(env.pair, env.body),
        settle_body=json.dumps(queued_body, sort_keys=True, separators=(",", ":")),
    )
    assert writer.accept(queued_row).status_code == 202
    with writer_clock(monkeypatch, clock):
        assert writer.write_once()
    assert not writer.index and writer.lost == 0

    gens = _generations(env.db)
    acts = _activities(env.db, "ws-v1")
    assert len(gens) == 1 and len(acts) == 1
    assert gens[0]["request_id"] == "req-accepted-frozen-facts"
    assert gens[0]["gateway_request_id"] == TRACE_ID
    assert acts[0]["request_id"] == "req-accepted-frozen-facts"
    assert acts[0]["gateway_request_id"] == TRACE_ID


def test_get_with_zero_reap_state_decodes_orphan_and_all_auth_states(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """get_with_zero_reap_state preserves orphan outbox rows (missing authorization)
    as (original_row, False) and classifies missing, open, marked-without-generation,
    and marked-with-generation states."""
    env = _setup_env(monkeypatch, handoff_mode="memory")
    outbox = SpannerSettleOutbox(env.db, _ParamTypes)

    # 1. Missing outbox row -> (None, False).
    assert outbox.get_with_zero_reap_state(env.auth.id, "settle") == (None, False)

    # Seed an async-v1 outbox row and compare against get() across all auth states.
    seeded = row_for(env.pair, env.body)
    outbox.enqueue(seeded, initial_delay_seconds=0)
    env.db.settle_outbox[(env.auth.id, "settle")].update(
        async_version=1,
        workspace_id=seeded.workspace_id,
        snapshot_hash=seeded.snapshot_hash,
        payload_hash=seeded.payload_hash,
    )
    expected_row = outbox.get(env.auth.id, "settle")
    assert expected_row is not None

    # 2. Open authorization -> (original row, False).
    assert outbox.get_with_zero_reap_state(env.auth.id, "settle") == (expected_row, False)

    # 3. Marked, generation absent -> (original row, True).
    env.mark_settled(mark=True, terminal_at=None)
    assert outbox.get_with_zero_reap_state(env.auth.id, "settle") == (expected_row, True)

    # 4. Marked, generation recorded -> (original row, False).
    env.mark_settled(
        mark=True,
        terminal_at=None,
        generation_id=generation_id_for_authorization(env.auth.id),
        typed_generation_id=generation_id_for_authorization(env.auth.id),
    )
    assert outbox.get_with_zero_reap_state(env.auth.id, "settle") == (expected_row, False)

    # 5. Orphan outbox row (authorization missing) -> (original row, False).
    del env.db.gateway_authorizations[env.auth.id]
    assert outbox.get_with_zero_reap_state(env.auth.id, "settle") == (expected_row, False)

    # End-to-end memory handoff duplicate on the orphan row classifies duplicate
    # and drops the entry without treating it as unknown.
    clock = Clock()
    writer = async_memory.MemoryHandoff(clock=clock)
    writer.thread = ParkedThread()
    env.rt.memory = writer
    assert writer.accept(seeded).status_code == 202
    with writer_clock(monkeypatch, clock):
        assert writer.write_once()
    assert not writer.index and writer.lost == 0


@pytest.mark.parametrize("race_path", ["exception_race", "none_race", "pre_settled"])
def test_zero_reap_refund_reports_released_free_without_drain_warning(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    race_path: str,
) -> None:
    """A refund intent that meets a zero-reaped authorization (winner charged 0)
    must report ALREADY_RELEASED_FREE across pre-settled, ZeroReapAuthorizationSettled,
    and leased-race reconcile paths, marking the intent done without emitting the
    drain's kept-charge-beat-refund warning."""
    import logging

    from trusted_router.services import settle_outbox_apply
    from trusted_router.services.settle_outbox_apply import ApplyOutcome
    from trusted_router.storage_errors import ZeroReapAuthorizationSettled

    env = _setup_env(monkeypatch)
    env.enqueue_intent(intent_kind="refund", due_now=True)
    orig_finalize = storage_gcp.SpannerStore.typed_finalize_leased_result
    orig_reconcile = settle_outbox_apply._reconcile_zero_reap_after_leased_race
    counters = {"exc": 0, "none": 0, "reconcile": 0}
    money_after_mark: list[Any] = []

    if race_path == "pre_settled":
        env.mark_settled(mark=True, terminal_at=None)
        money_after_mark.append(env.money_snapshot())
        env.fleet.seen.clear()

    def race_finalize(self: Any, *args: Any, **kwargs: Any) -> Any:
        env.mark_settled(mark=True, terminal_at=None)
        money_after_mark.append(env.money_snapshot())
        if race_path == "none_race":
            counters["none"] += 1
            return None
        try:
            return orig_finalize(self, *args, **kwargs)
        except ZeroReapAuthorizationSettled:
            counters["exc"] += 1
            raise

    def spy_reconcile(*args: Any, **kwargs: Any) -> Any:
        counters["reconcile"] += 1
        return orig_reconcile(*args, **kwargs)

    caplog.clear()
    with (
        pytest.MonkeyPatch.context() as patch,
        caplog.at_level(logging.WARNING, logger=settle_outbox_drain.__name__),
    ):
        if race_path in ("exception_race", "none_race"):
            patch.setattr(storage_gcp.SpannerStore, "typed_finalize_leased_result", race_finalize)
        if race_path == "none_race":
            patch.setattr(
                settle_outbox_apply,
                "_reconcile_zero_reap_after_leased_race",
                spy_reconcile,
            )
        drained = settle_outbox_drain.drain_settle_outbox(10)

    assert drained["outcomes"] == {ApplyOutcome.ALREADY_RELEASED_FREE: 1}
    assert env.db.settle_outbox[(env.auth.id, "refund")]["status"] == "done"
    drain_warnings = [
        record.getMessage()
        for record in caplog.records
        if record.name == settle_outbox_drain.__name__ and record.levelno >= logging.WARNING
    ]
    assert not any("kept charge beat refund intent" in msg for msg in drain_warnings)
    assert drain_warnings == []
    assert len(money_after_mark) == 1
    res_before, credit_before, key_before = money_after_mark[0]
    res_after, credit_after, key_after = env.money_snapshot()
    assert {k: v for k, v in res_after.items() if k != "terminal_at"} == {
        k: v for k, v in res_before.items() if k != "terminal_at"
    }
    assert credit_after == credit_before
    assert key_after == key_before
    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (0, 0, 0)
    assert env.db.gateway_authorizations[env.auth.id].get("finalized_generation_id") is None
    if race_path == "exception_race":
        assert counters["exc"] == 1
    elif race_path == "none_race":
        assert counters["none"] == 1
        assert counters["reconcile"] == 1
    else:
        assert env.fleet.seen == []


@pytest.mark.parametrize(
    "case",
    ["refreshed_before_claim", "competing_retry_during_lease", "control_unchanged"],
)
def test_zero_reap_older_wire_frozen_facts_and_lease_interleavings(
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    """Must-fix 1: zero-reap recording validates the live outbox intent inside
    the recording transaction so a stale candidate refreshed before claim is
    retried against the current body, and an active drain lease's frozen facts
    win over a competing older-wire request."""
    env = _setup_env(monkeypatch, with_trace=True)
    outbox = SpannerSettleOutbox(env.db, _ParamTypes)
    body_nine = env.older_body.model_copy(update={"actual_output_tokens": 9})
    body_forty = env.older_body.model_copy(update={"actual_output_tokens": 40})

    def _older_row(body: GatewaySettleRequest, cost: int) -> SettleOutboxRow:
        return SettleOutboxRow(
            authorization_id=env.auth.id,
            intent_kind="settle",
            settle_origin="typed",
            actual_cost_micro=cost,
            reservation_id=env.auth.credit_reservation_id,
            selected_endpoint_id=ENDPOINT_ID,
            model_id=MODEL,
            selected_usage_type="Credits",
            settle_body=body.model_dump_json(exclude_none=True),
        )

    hook_fired = {"n": 0}

    if case == "refreshed_before_claim":
        assert outbox.enqueue(_older_row(body_nine, 142), initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_INSERTED
        env.db.settle_outbox[(env.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
        orig_claim_one = SpannerSettleOutbox._claim_one

        def refresh_and_zero_reap_before_claim(
            self: SpannerSettleOutbox,
            row: SettleOutboxRow,
            *,
            owner: str,
            lease_until: str,
        ) -> bool:
            if row.authorization_id == env.auth.id and hook_fired["n"] == 0:
                hook_fired["n"] += 1
                assert json.loads(row.settle_body or "{}")["actual_output_tokens"] == 9
                assert outbox.enqueue(_older_row(body_forty, 306), initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_REFRESHED
                env.mark_settled(mark=True, terminal_at=None)
            return orig_claim_one(self, row, owner=owner, lease_until=lease_until)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(SpannerSettleOutbox, "_claim_one", refresh_and_zero_reap_before_claim)
            drained = settle_outbox_drain.drain_settle_outbox(10, settings=env.cfg)
        assert hook_fired["n"] == 1
        assert drained["outcomes"].get("already_settled_with_charge", 0) == 1
        assert drained["outcomes"].get("error", 0) == 0
    elif case == "competing_retry_during_lease":
        assert outbox.enqueue(_older_row(body_forty, 306), initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_INSERTED
        env.db.settle_outbox[(env.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
        orig_apply = settle_outbox_drain.apply_frozen_settle

        def competing_older_retry_before_apply(row: SettleOutboxRow) -> str:
            if row.authorization_id == env.auth.id and hook_fired["n"] == 0:
                hook_fired["n"] += 1
                assert row.lease_owner is not None
                env.mark_settled(mark=True, terminal_at=None)
                retry_data = gateway._settle_gateway_authorization(
                    body_nine, success=True, settings=env.cfg,
                )["data"]
                assert retry_data["finalization_outcome"] == "refunded"
                assert retry_data["cost_microdollars"] == 0
                leased = outbox.get(env.auth.id, "settle")
                assert leased is not None and leased.status == "pending"
                assert leased.lease_owner == row.lease_owner
            return orig_apply(row)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(settle_outbox_drain, "apply_frozen_settle", competing_older_retry_before_apply)
            drained = settle_outbox_drain.drain_settle_outbox(10, settings=env.cfg)
        assert hook_fired["n"] == 1
        assert drained["outcomes"].get("already_settled_with_charge", 0) == 1
        assert drained["outcomes"].get("error", 0) == 0
    else:
        assert outbox.enqueue(_older_row(body_forty, 306), initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_INSERTED
        env.db.settle_outbox[(env.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
        env.mark_settled(mark=True, terminal_at=None)
        drained = settle_outbox_drain.drain_settle_outbox(10, settings=env.cfg)
        assert drained["outcomes"].get("already_settled_with_charge", 0) == 1
        assert drained["outcomes"].get("error", 0) == 0

    expected_gid = generation_id_for_authorization(env.auth.id)
    gens = _generations(env.db)
    acts = _activities(env.db, "ws-v1")
    benches = _benchmarks(env.db)
    assert (len(gens), len(acts), len(benches)) == (1, 1, 1)
    assert gens[0]["tokens_completion"] == 40
    assert gens[0]["total_cost_microdollars"] == 0
    assert acts[0]["tokens_completion"] == 40
    assert acts[0]["total_cost_microdollars"] == 0
    assert benches[0]["output_tokens"] == 40
    stored = env.store.get_gateway_authorization(env.auth.id)
    assert stored is not None
    assert stored.finalized_generation_id == expected_gid
    assert stored.finalized_output_tokens == 40
    assert stored.finalized_cost_microdollars == 0
    assert stored.finalization_outcome == "refunded"
    intent = outbox.get(env.auth.id, "settle")
    assert intent is not None and intent.status == "done" and intent.settle_body is None


def test_expired_drain_worker_does_not_record_abandoned_async_intent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Must-fix 2: an expired drain worker paused right before recording must
    validate the live intent inside the recording transaction and commit
    nothing when another worker dead-lettered and an operator abandoned it."""
    import time

    from trusted_router.services.settle_outbox_apply import ApplyOutcome

    env = _setup_env(monkeypatch, with_trace=True)
    assert call(env.pair, env.body, synchronous=False).status_code == 202
    env.db.settle_outbox[(env.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
    outbox = SpannerSettleOutbox(env.db, _ParamTypes, async_fence=True)

    # 1. Worker A claims the pending async settle through the real claim path.
    shard = next(
        s for s in range(16)
        if any(r.authorization_id == env.auth.id for r in outbox.due_shard(shard=s, async_only=True))
    )
    candidates_a = [
        r for r in outbox.due_shard(shard=shard, async_only=True)
        if r.authorization_id == env.auth.id
    ]
    claimed_a = outbox.claim_candidates(candidates_a, lease_seconds=300)
    assert len(claimed_a) == 1
    row_a = claimed_a[0]
    assert row_a.lease_owner is not None

    # 2. The authorization receives its zero-reap mark.
    env.mark_settled(mark=True, terminal_at=None)

    # 3. Worker A passes _apply_claimed's lease check and pauses right before recording.
    paused_before_record = threading.Event()
    resume_worker_a = threading.Event()
    orig_record = storage_gcp.SpannerStore.typed_record_zero_reap_settle

    def pause_before_record(self: Any, authorization_id: str, *args: Any, **kwargs: Any) -> Any:
        if authorization_id == env.auth.id and not paused_before_record.is_set():
            paused_before_record.set()
            assert resume_worker_a.wait(timeout=15)
        return orig_record(self, authorization_id, *args, **kwargs)

    def run_worker_a() -> tuple[int, str, int]:
        assert settle_outbox_worker._WORKSPACES.enter(row_a.workspace_id, 1)
        try:
            return settle_outbox_worker._apply_claimed(
                outbox,
                row_a,
                (None, None),
                time.monotonic() + 60.0,
                None,
                0.0,
                "combined",
            )
        finally:
            settle_outbox_worker._WORKSPACES.leave(row_a.workspace_id)

    rollbacks_before = env.db.rollback_calls
    with (
        pytest.MonkeyPatch.context() as patch,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        patch.setattr(storage_gcp.SpannerStore, "typed_record_zero_reap_settle", pause_before_record)
        future_a = pool.submit(run_worker_a)
        try:
            assert paused_before_record.wait(timeout=15)
            # 4. Worker A's lease expires; Worker B claims the row and marks it dead.
            env.db.settle_outbox[(env.auth.id, "settle")].update(
                leased_until="2020-01-01T00:00:00Z",
                next_attempt_at="2020-01-01T00:00:00Z",
            )
            candidates_b = [
                r for r in outbox.due_shard(shard=shard, async_only=True)
                if r.authorization_id == env.auth.id
            ]
            claimed_b = outbox.claim_candidates(candidates_b, lease_seconds=300)
            assert len(claimed_b) == 1
            row_b = claimed_b[0]
            assert row_b.lease_owner is not None and row_b.lease_owner != row_a.lease_owner
            assert outbox.mark(
                env.auth.id,
                "settle",
                done=False,
                error="exhausted",
                lease_owner=row_b.lease_owner,
                force_dead=True,
            ) == "dead"
            # 5. The operator approves release.
            env.db.settle_outbox[(env.auth.id, "settle")].update(
                status="release_approved",
                next_attempt_at=None,
            )
        finally:
            # 6. Worker A resumes.
            resume_worker_a.set()
        claimed_count, outcome, recovered = future_a.result(timeout=15)

    assert claimed_count == 1
    assert outcome == ApplyOutcome.ERROR
    assert recovered == 0
    assert env.db.rollback_calls > rollbacks_before
    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (0, 0, 0)
    stored = env.store.get_gateway_authorization(env.auth.id)
    assert stored is not None and stored.finalized_generation_id is None
    intent = outbox.get(env.auth.id, "settle")
    assert intent is not None and intent.status == "release_approved"


@pytest.mark.parametrize("exit_mode", ["normal", "exception"])
def test_admit_zero_reap_settle_restores_context_after_exit(
    monkeypatch: pytest.MonkeyPatch,
    exit_mode: str,
) -> None:
    """Nit 4: leaving admit_zero_reap_settle restores the context variable on
    both normal and exceptional exit so a subsequent direct enqueue against a
    marked closed reservation raises ReservationNotOpen."""
    import contextvars
    import time

    env_inside = _setup_env(monkeypatch)
    env_inside.mark_settled(mark=True, terminal_at=None)
    row_inside = row_for(env_inside.pair, env_inside.body)
    outbox_inside = SpannerSettleOutbox(env_inside.db, _ParamTypes, async_fence=True)

    env_after = _setup_env(monkeypatch)
    env_after.mark_settled(mark=True, terminal_at=None)
    row_after = row_for(env_after.pair, env_after.body)
    outbox_after = SpannerSettleOutbox(env_after.db, _ParamTypes, async_fence=True)

    def run_in_fresh_context() -> None:
        if exit_mode == "normal":
            with storage_gcp_async_settle.admit_zero_reap_settle(True):
                storage_gcp_async_settle.enqueue(outbox_inside, row_inside, time.monotonic() + 30)
        else:
            with pytest.raises(RuntimeError, match="forced context exit"):
                with storage_gcp_async_settle.admit_zero_reap_settle(True):
                    storage_gcp_async_settle.enqueue(outbox_inside, row_inside, time.monotonic() + 30)
                    raise RuntimeError("forced context exit")
        assert outbox_inside.get(env_inside.auth.id, "settle") is not None
        with pytest.raises(storage_gcp_async_settle.ReservationNotOpen):
            storage_gcp_async_settle.enqueue(outbox_after, row_after, time.monotonic() + 30)
        assert outbox_after.get(env_after.auth.id, "settle") is None

    contextvars.Context().run(run_in_fresh_context)


def _older_outbox_row(
    auth: GatewayAuthorization,
    body: GatewaySettleRequest,
    *,
    cost: int,
    endpoint_id: str = ENDPOINT_ID,
    model_id: str = MODEL,
) -> SettleOutboxRow:
    return SettleOutboxRow(
        authorization_id=auth.id,
        intent_kind="settle",
        settle_origin="typed",
        actual_cost_micro=cost,
        reservation_id=auth.credit_reservation_id,
        selected_endpoint_id=endpoint_id,
        model_id=model_id,
        selected_usage_type="Credits",
        settle_body=body.model_dump_json(exclude_none=True),
    )


def _assert_recorded_tokens(
    env: _Env,
    *,
    output_tokens: int,
    expect_done: bool = True,
) -> None:
    expected_gid = generation_id_for_authorization(env.auth.id)
    gens = _generations(env.db)
    acts = _activities(env.db, "ws-v1")
    benches = _benchmarks(env.db)
    assert (len(gens), len(acts), len(benches)) == (1, 1, 1)
    assert gens[0]["tokens_completion"] == output_tokens
    assert gens[0]["total_cost_microdollars"] == 0
    assert acts[0]["tokens_completion"] == output_tokens
    assert acts[0]["total_cost_microdollars"] == 0
    assert benches[0]["output_tokens"] == output_tokens
    stored = env.store.get_gateway_authorization(env.auth.id)
    assert stored is not None
    assert stored.finalized_generation_id == expected_gid
    assert stored.finalized_output_tokens == output_tokens
    assert stored.finalized_cost_microdollars == 0
    assert stored.finalization_outcome == "refunded"
    if expect_done:
        intent = SpannerSettleOutbox(env.db, _ParamTypes).get(env.auth.id, "settle")
        assert intent is not None and intent.status == "done" and intent.settle_body is None


def test_zero_reap_concurrent_older_wire_refresh_records_corrected_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Must-fix 1: two concurrent older-wire requests read the open
    authorization, zero-reap commits, A enqueues 9 tokens and pauses, B
    refreshes to 40 tokens and pauses, A resumes first, then B resumes.
    All records carry 40 tokens at zero cost and replaying B changes nothing."""
    env = _setup_env(monkeypatch, with_trace=True)
    body_nine = env.older_body.model_copy(update={"actual_output_tokens": 9})
    body_forty = env.older_body.model_copy(update={"actual_output_tokens": 40})
    outbox = SpannerSettleOutbox(env.db, _ParamTypes)

    both_read_open = threading.Event()
    mark_committed = threading.Event()
    a_enqueued = threading.Event()
    b_refreshed = threading.Event()
    resume_a = threading.Event()
    resume_b = threading.Event()
    initial_reads_lock = threading.Lock()
    initial_reads = {"n": 0}

    orig_get_auth = storage_gcp.SpannerStore.get_gateway_authorization
    orig_enqueue = SpannerSettleOutbox.enqueue

    def coordinated_get_auth(self: Any, authorization_id: str) -> Any:
        auth = orig_get_auth(self, authorization_id)
        if authorization_id == env.auth.id and auth is not None and not auth.settled:
            with initial_reads_lock:
                if initial_reads["n"] < 2:
                    initial_reads["n"] += 1
                    is_initial = True
                    if initial_reads["n"] == 2:
                        both_read_open.set()
                else:
                    is_initial = False
            if is_initial:
                assert mark_committed.wait(timeout=15)
        return auth

    def coordinated_enqueue(
        self: SpannerSettleOutbox,
        row: SettleOutboxRow,
        *args: Any,
        **kwargs: Any,
    ) -> str:
        tokens = json.loads(row.settle_body or "{}").get("actual_output_tokens")
        if row.authorization_id == env.auth.id and tokens == 9:
            outcome = orig_enqueue(self, row, *args, **kwargs)
            assert outcome == storage_gcp_settle_outbox.ENQ_INSERTED
            a_enqueued.set()
            assert resume_a.wait(timeout=15)
            return outcome
        if row.authorization_id == env.auth.id and tokens == 40:
            assert a_enqueued.wait(timeout=15)
            outcome = orig_enqueue(self, row, *args, **kwargs)
            assert outcome == storage_gcp_settle_outbox.ENQ_REFRESHED
            b_refreshed.set()
            assert resume_b.wait(timeout=15)
            return outcome
        return orig_enqueue(self, row, *args, **kwargs)

    with (
        pytest.MonkeyPatch.context() as patch,
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        patch.setattr(storage_gcp.SpannerStore, "get_gateway_authorization", coordinated_get_auth)
        patch.setattr(SpannerSettleOutbox, "enqueue", coordinated_enqueue)
        fut_a = pool.submit(
            gateway._settle_gateway_with_admission_sync, body_nine, settings=env.cfg,
        )
        fut_b = pool.submit(
            gateway._settle_gateway_with_admission_sync, body_forty, settings=env.cfg,
        )
        try:
            assert both_read_open.wait(timeout=15)
            env.mark_settled(mark=True, terminal_at=None)
            mark_committed.set()
            assert b_refreshed.wait(timeout=15)
            # Durable intent holds 40 tokens immediately before A records.
            durable = outbox.get(env.auth.id, "settle")
            assert durable is not None and durable.status == "pending"
            assert json.loads(durable.settle_body or "{}")["actual_output_tokens"] == 40
            resume_a.set()
            data_a = fut_a.result(timeout=15)["data"]
            resume_b.set()
            data_b = fut_b.result(timeout=15)["data"]
        finally:
            mark_committed.set()
            a_enqueued.set()
            b_refreshed.set()
            resume_a.set()
            resume_b.set()

    for data in (data_a, data_b):
        assert data["already_settled"] is True
        assert data["finalization_outcome"] == "refunded"
        assert data["cost_microdollars"] == 0
    _assert_recorded_tokens(env, output_tokens=40, expect_done=True)

    # Replaying the corrected request changes nothing.
    replay = gateway._settle_gateway_with_admission_sync(body_forty, settings=env.cfg)["data"]
    assert replay["already_settled"] is True
    assert replay["finalization_outcome"] == "refunded"
    assert replay["cost_microdollars"] == 0
    _assert_recorded_tokens(env, output_tokens=40, expect_done=True)


@pytest.mark.parametrize(
    "ordering",
    ["mark_on_initial_read", "mark_before_enqueue_leased", "open_control"],
)
def test_zero_reap_enq_leased_orderings_and_shape_count(
    monkeypatch: pytest.MonkeyPatch,
    ordering: str,
) -> None:
    """Should-fix 2 and should-fix 5 (shape count): both ENQ_LEASED orderings
    answer refunded at zero with 40 recorded tokens, skip refill(charge), and
    count the older-wire shape exactly once; an open authorization keeps the
    pending answer and notes refill."""
    from trusted_router.services import shape_counts

    fresh_settles = shape_counts.MinuteCounts("settle_shapes", names=shape_counts.SETTLES.names)
    monkeypatch.setattr(shape_counts, "SETTLES", fresh_settles)

    env = _setup_env(monkeypatch, with_trace=True)
    outbox = SpannerSettleOutbox(env.db, _ParamTypes)
    body_nine = env.older_body.model_copy(update={"actual_output_tokens": 9})
    body_forty = env.older_body.model_copy(update={"actual_output_tokens": 40})
    assert outbox.enqueue(_older_outbox_row(env.auth, body_forty, cost=306), initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_INSERTED
    env.db.settle_outbox[(env.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
    [claimed] = outbox.claim(limit=10, lease_seconds=300)
    assert claimed.lease_owner is not None

    refill_charges: list[int] = []
    monkeypatch.setattr(
        gateway,
        "_note_leased_refill",
        lambda _auth, charge, **_kw: refill_charges.append(int(charge)),
    )

    if ordering == "mark_on_initial_read":
        env.mark_settled(mark=True, terminal_at=None)
        auth_before = env.store.get_gateway_authorization(env.auth.id)
        assert auth_before is not None
        expected_sig = shape_counts.older_settle_signature(body_nine, auth_before, success=True)
        data = gateway._settle_gateway_authorization(body_nine, success=True, settings=env.cfg)["data"]
        assert data["already_settled"] is True
        assert data["finalization_outcome"] == "refunded"
        assert data["cost_microdollars"] == 0
        assert refill_charges == []
        assert fresh_settles.pending() == {expected_sig: 1}
        leased = outbox.get(env.auth.id, "settle")
        assert leased is not None and leased.status == "pending" and leased.lease_owner == claimed.lease_owner
        _assert_recorded_tokens(env, output_tokens=40, expect_done=False)
    elif ordering == "mark_before_enqueue_leased":
        auth_before = env.store.get_gateway_authorization(env.auth.id)
        assert auth_before is not None
        expected_sig = shape_counts.older_settle_signature(body_nine, auth_before, success=True)
        orig_enqueue = SpannerSettleOutbox.enqueue
        seen_enq: list[str] = []

        def mark_then_enq_leased(
            self: SpannerSettleOutbox, row: SettleOutboxRow, *args: Any, **kwargs: Any,
        ) -> str:
            if row.authorization_id == env.auth.id and not seen_enq:
                env.mark_settled(mark=True, terminal_at=None)
            outcome = orig_enqueue(self, row, *args, **kwargs)
            if row.authorization_id == env.auth.id:
                seen_enq.append(outcome)
            return outcome

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(SpannerSettleOutbox, "enqueue", mark_then_enq_leased)
            data = gateway._settle_gateway_authorization(body_nine, success=True, settings=env.cfg)["data"]
        assert seen_enq == [storage_gcp_settle_outbox.ENQ_LEASED]
        assert data["already_settled"] is True
        assert data["finalization_outcome"] == "refunded"
        assert data["cost_microdollars"] == 0
        assert refill_charges == []
        assert fresh_settles.pending() == {expected_sig: 1}
        leased = outbox.get(env.auth.id, "settle")
        assert leased is not None and leased.status == "pending" and leased.lease_owner == claimed.lease_owner
        _assert_recorded_tokens(env, output_tokens=40, expect_done=False)
    else:
        auth_before = env.store.get_gateway_authorization(env.auth.id)
        assert auth_before is not None
        expected_sig = shape_counts.older_settle_signature(body_nine, auth_before, success=True)
        data = gateway._settle_gateway_authorization(body_nine, success=True, settings=env.cfg)["data"]
        assert data["disposition"] == "intent_durable"
        assert len(refill_charges) == 1 and refill_charges[0] > 0
        assert fresh_settles.pending() == {expected_sig: 1}
        assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (0, 0, 0)


@pytest.mark.parametrize("router_offset", [-1, 0, 1])
def test_zero_reap_clock_skew_rows_always_record_intent_tokens(
    monkeypatch: pytest.MonkeyPatch,
    router_offset: int,
) -> None:
    """Should-fix 3: with a 40-token claim expiring at T and drain clock at T-1,
    router clocks at T-1, T, and T+1 all record 40 tokens while preserving the
    drain's lease so the drain subsequently marks the intent done."""
    from trusted_router.services.settle_outbox_apply import ApplyOutcome, apply_frozen_settle

    env = _setup_env(monkeypatch, with_trace=True)
    outbox = SpannerSettleOutbox(env.db, _ParamTypes)
    body_nine = env.older_body.model_copy(update={"actual_output_tokens": 9})
    body_forty = env.older_body.model_copy(update={"actual_output_tokens": 40})
    expiry = dt.datetime(2026, 12, 12, 12, 5, 0, tzinfo=dt.UTC)
    expiry_iso = expiry.isoformat().replace("+00:00", "Z")
    drain_clock_iso = (expiry - dt.timedelta(seconds=1)).isoformat().replace("+00:00", "Z")
    router_clock_iso = (expiry + dt.timedelta(seconds=router_offset)).isoformat().replace("+00:00", "Z")

    assert outbox.enqueue(_older_outbox_row(env.auth, body_forty, cost=306), initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_INSERTED
    env.db.settle_outbox[(env.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(storage_gcp_settle_outbox, "_iso_now", lambda: drain_clock_iso)
        [claimed] = outbox.claim(limit=10, lease_seconds=1)
    assert claimed.lease_owner is not None
    assert claimed.leased_until == expiry_iso
    env.mark_settled(mark=True, terminal_at=None)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(storage_gcp_settle_outbox, "_iso_now", lambda: router_clock_iso)
        data = gateway._settle_gateway_authorization(body_nine, success=True, settings=env.cfg)["data"]

    assert data["already_settled"] is True
    assert data["finalization_outcome"] == "refunded"
    assert data["cost_microdollars"] == 0
    leased = outbox.get(env.auth.id, "settle")
    assert leased is not None and leased.status == "pending" and leased.lease_owner == claimed.lease_owner
    _assert_recorded_tokens(env, output_tokens=40, expect_done=False)

    # Drain resumes under drain clock T-1, sees records present, and marks done.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(storage_gcp_settle_outbox, "_iso_now", lambda: drain_clock_iso)
        outcome = apply_frozen_settle(claimed)
        assert outcome == ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE
        settle_outbox_drain._resolve_row(outbox, claimed, outcome, error_note=None)
    _assert_recorded_tokens(env, output_tokens=40, expect_done=True)


@pytest.mark.parametrize("delegation", ["leased_older", "async_intent"])
@pytest.mark.parametrize("exc_kind", ["unknown", "deadline"])
@pytest.mark.parametrize("phase", ["after_commit", "before_commit"])
def test_zero_reap_delegated_uncertain_commit_reconciliation(
    monkeypatch: pytest.MonkeyPatch,
    delegation: str,
    exc_kind: str,
    phase: str,
) -> None:
    """Should-fix 4: Unknown and DeadlineExceeded after commit both reconcile
    and answer refunded at zero when records committed, and answer 503 when no
    winner can be confirmed, across both leased older-wire and delegated
    async-v1 paths."""
    from google.api_core.exceptions import Unknown

    env = _setup_env(monkeypatch, with_trace=True)
    outbox = SpannerSettleOutbox(env.db, _ParamTypes)
    body_nine = env.older_body.model_copy(update={"actual_output_tokens": 9})
    body_forty = env.older_body.model_copy(update={"actual_output_tokens": 40})

    if delegation == "leased_older":
        assert outbox.enqueue(_older_outbox_row(env.auth, body_forty, cost=306), initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_INSERTED
        env.db.settle_outbox[(env.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
        [claimed] = outbox.claim(limit=10, lease_seconds=300)
        assert claimed.lease_owner is not None
    else:
        assert call(env.pair, env.body, synchronous=False).status_code == 202
    env.mark_settled(mark=True, terminal_at=None)

    exc_cls = Unknown if exc_kind == "unknown" else DeadlineExceeded
    orig_record = storage_gcp.SpannerStore.typed_record_zero_reap_settle
    injected = {"n": 0}

    def inject_fault(self: Any, authorization_id: str, *args: Any, **kwargs: Any) -> Any:
        if authorization_id == env.auth.id and injected["n"] == 0:
            if phase == "before_commit":
                is_committing_call = (
                    kwargs.get("intent_payload_hash") is not None
                    if delegation == "async_intent"
                    else True
                )
                if is_committing_call:
                    injected["n"] += 1
                    raise exc_cls("injected before commit")
            else:
                committed = orig_record(self, authorization_id, *args, **kwargs)
                if committed is not None:
                    injected["n"] += 1
                    raise exc_cls("injected after commit")
                return committed
        return orig_record(self, authorization_id, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(storage_gcp.SpannerStore, "typed_record_zero_reap_settle", inject_fault)
        if phase == "after_commit":
            data = gateway._settle_gateway_authorization(body_nine, success=True, settings=env.cfg)["data"]
            assert data["already_settled"] is True
            assert data["finalization_outcome"] == "refunded"
            assert data["cost_microdollars"] == 0
            _assert_recorded_tokens(env, output_tokens=40, expect_done=(delegation == "async_intent"))
        else:
            with pytest.raises(HTTPException) as caught:
                gateway._settle_gateway_authorization(body_nine, success=True, settings=env.cfg)
            assert caught.value.status_code == 503
            assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (0, 0, 0)
            stored = env.store.get_gateway_authorization(env.auth.id)
            assert stored is not None and stored.finalized_generation_id is None
    assert injected["n"] == 1


@pytest.mark.parametrize("delegation", ["leased_older", "async_intent"])
def test_zero_reap_delegated_conflict_passes_through_unchanged(
    monkeypatch: pytest.MonkeyPatch,
    delegation: str,
) -> None:
    """Should-fix 4: intentional HTTP 409 conflicts pass through unchanged."""
    env = _setup_env(monkeypatch, with_trace=True)
    outbox = SpannerSettleOutbox(env.db, _ParamTypes)
    body_nine = env.older_body.model_copy(update={"actual_output_tokens": 9})
    body_forty = env.older_body.model_copy(update={"actual_output_tokens": 40})

    if delegation == "leased_older":
        assert outbox.enqueue(_older_outbox_row(env.auth, body_forty, cost=306), initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_INSERTED
        env.db.settle_outbox[(env.auth.id, "settle")]["status"] = "release_approved"
    else:
        assert call(env.pair, env.body, synchronous=False).status_code == 202
        env.db.settle_outbox[(env.auth.id, "settle")]["status"] = "release_approved"
    env.mark_settled(mark=True, terminal_at=None)

    with pytest.raises(HTTPException) as caught:
        gateway._settle_gateway_authorization(body_nine, success=True, settings=env.cfg)
    assert caught.value.status_code == 409
    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (0, 0, 0)


@pytest.mark.parametrize("malformed_kind", ["invalid_json", "missing_auth_id"])
@pytest.mark.parametrize("replaced", [True, False])
def test_zero_reap_invalid_advisory_candidate_superseded_vs_live_dead(
    monkeypatch: pytest.MonkeyPatch,
    malformed_kind: str,
    replaced: bool,
) -> None:
    """Should-fix 6: an advisory candidate with invalid JSON or missing
    authorization_id whose live row was refreshed with a valid 40-token body
    before claim is released as superseded and recorded on the next claim; a
    malformed body that is still live is marked dead as today."""
    from trusted_router.services.settle_outbox_apply import ApplyOutcome

    env = _setup_env(monkeypatch, with_trace=True)
    outbox = SpannerSettleOutbox(env.db, _ParamTypes)
    body_forty = env.older_body.model_copy(update={"actual_output_tokens": 40})
    bad_body = "{not-json" if malformed_kind == "invalid_json" else '{"actual_output_tokens":9}'
    bad_row = SettleOutboxRow(
        authorization_id=env.auth.id,
        intent_kind="settle",
        settle_origin="typed",
        actual_cost_micro=142,
        reservation_id=env.auth.credit_reservation_id,
        selected_endpoint_id=ENDPOINT_ID,
        model_id=MODEL,
        selected_usage_type="Credits",
        settle_body=bad_body,
    )
    assert outbox.enqueue(bad_row, initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_INSERTED
    env.db.settle_outbox[(env.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"

    if not replaced:
        env.mark_settled(mark=True, terminal_at=None)
        drained = settle_outbox_drain.drain_settle_outbox(10, settings=env.cfg)
        assert drained["outcomes"] == {ApplyOutcome.INVALID_ROW: 1}
        dead = outbox.get(env.auth.id, "settle")
        assert dead is not None and dead.status == "dead" and dead.last_error == "invalid_row"
        assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (0, 0, 0)
        return

    orig_claim_one = SpannerSettleOutbox._claim_one
    hook_fired = {"n": 0}

    def refresh_valid_before_claim(
        self: SpannerSettleOutbox,
        row: SettleOutboxRow,
        *,
        owner: str,
        lease_until: str,
    ) -> bool:
        if row.authorization_id == env.auth.id and hook_fired["n"] == 0:
            hook_fired["n"] += 1
            assert row.settle_body == bad_body
            assert outbox.enqueue(_older_outbox_row(env.auth, body_forty, cost=306), initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_REFRESHED
            env.mark_settled(mark=True, terminal_at=None)
        return orig_claim_one(self, row, owner=owner, lease_until=lease_until)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(SpannerSettleOutbox, "_claim_one", refresh_valid_before_claim)
        pass_one = settle_outbox_drain.drain_settle_outbox(10, settings=env.cfg)

    assert hook_fired["n"] == 1
    assert pass_one["outcomes"].get(ApplyOutcome.INVALID_ROW, 0) == 0
    released = outbox.get(env.auth.id, "settle")
    assert released is not None
    assert released.status == "pending"
    assert released.lease_owner is None
    assert released.leased_until is None
    assert released.attempts == 0
    assert json.loads(released.settle_body or "{}")["actual_output_tokens"] == 40
    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (0, 0, 0)
    assert pass_one["outcomes"] == {ApplyOutcome.CANDIDATE_SUPERSEDED: 1}

    # Next claim picks up the valid 40-token body and records it cleanly.
    pass_two = settle_outbox_drain.drain_settle_outbox(10, settings=env.cfg)
    assert pass_two["outcomes"] == {ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE: 1}
    _assert_recorded_tokens(env, output_tokens=40, expect_done=True)


def test_zero_reap_guard_isolated_owner_reclaimed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Should-fix 5 (mutation 1): B reclaims the still-pending row while A's
    clock still considers its lease valid (status pending, expiry future, not
    abandoned). Removing the owner check lets A write records."""
    from trusted_router.storage_errors import ZeroReapIntentLeaseLost
    from trusted_router.storage_gcp_settle_outbox import frozen_intent_inputs

    env = _setup_env(monkeypatch, with_trace=True)
    outbox = SpannerSettleOutbox(env.db, _ParamTypes)
    body_forty = env.older_body.model_copy(update={"actual_output_tokens": 40})
    assert outbox.enqueue(_older_outbox_row(env.auth, body_forty, cost=306), initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_INSERTED
    env.db.settle_outbox[(env.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
    [row_a] = outbox.claim(limit=10, lease_seconds=300)
    assert row_a.lease_owner is not None
    env.mark_settled(mark=True, terminal_at=None)

    # B reclaims while row stays pending with a future lease expiry.
    env.db.settle_outbox[(env.auth.id, "settle")]["leased_until"] = "2020-01-01T00:00:00Z"
    [row_b] = outbox.claim(limit=10, lease_seconds=300)
    assert row_b.lease_owner is not None and row_b.lease_owner != row_a.lease_owner
    live_before = outbox.get(env.auth.id, "settle")
    assert live_before is not None and live_before.status == "pending"

    with pytest.raises(ZeroReapIntentLeaseLost):
        env.store.typed_record_zero_reap_settle(
            env.auth.id,
            generation=env.sample_generation(),
            expected_lease_owner=row_a.lease_owner,
            expected_intent_inputs=frozen_intent_inputs(row_a),
            now=dt.datetime.now(dt.UTC),
        )
    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (0, 0, 0)
    stored = env.store.get_gateway_authorization(env.auth.id)
    assert stored is not None and stored.finalized_generation_id is None
    after = outbox.get(env.auth.id, "settle")
    assert after is not None and after.status == "pending" and after.lease_owner == row_b.lease_owner


def test_zero_reap_guard_isolated_expiry_without_reclaim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Should-fix 5 (mutation 2): A expires without another worker reclaiming
    (status still pending, owner still A, not abandoned). Removing the expiry
    check lets A write records."""
    from trusted_router.storage_errors import ZeroReapIntentLeaseLost
    from trusted_router.storage_gcp_settle_outbox import frozen_intent_inputs

    env = _setup_env(monkeypatch, with_trace=True)
    outbox = SpannerSettleOutbox(env.db, _ParamTypes)
    body_forty = env.older_body.model_copy(update={"actual_output_tokens": 40})
    assert outbox.enqueue(_older_outbox_row(env.auth, body_forty, cost=306), initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_INSERTED
    env.db.settle_outbox[(env.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
    [row_a] = outbox.claim(limit=10, lease_seconds=300)
    assert row_a.lease_owner is not None
    env.mark_settled(mark=True, terminal_at=None)

    # Expire only leased_until; keep status pending and lease_owner == A.
    env.db.settle_outbox[(env.auth.id, "settle")]["leased_until"] = "2020-01-01T00:00:00Z"

    with pytest.raises(ZeroReapIntentLeaseLost):
        env.store.typed_record_zero_reap_settle(
            env.auth.id,
            generation=env.sample_generation(),
            expected_lease_owner=row_a.lease_owner,
            expected_intent_inputs=frozen_intent_inputs(row_a),
            now=FIXED_NOW,
        )
    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (0, 0, 0)
    stored = env.store.get_gateway_authorization(env.auth.id)
    assert stored is not None and stored.finalized_generation_id is None


def test_zero_reap_guard_isolated_status_non_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Should-fix 5 (status in isolation): row status flips to dead while owner
    and future leased_until remain unchanged."""
    from trusted_router.storage_errors import ZeroReapIntentLeaseLost
    from trusted_router.storage_gcp_settle_outbox import frozen_intent_inputs

    env = _setup_env(monkeypatch, with_trace=True)
    outbox = SpannerSettleOutbox(env.db, _ParamTypes)
    body_forty = env.older_body.model_copy(update={"actual_output_tokens": 40})
    assert outbox.enqueue(_older_outbox_row(env.auth, body_forty, cost=306), initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_INSERTED
    env.db.settle_outbox[(env.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
    [row_a] = outbox.claim(limit=10, lease_seconds=300)
    assert row_a.lease_owner is not None
    env.mark_settled(mark=True, terminal_at=None)

    env.db.settle_outbox[(env.auth.id, "settle")].update(
        status="dead",
        leased_until="2099-01-01T00:00:00Z",
    )

    with pytest.raises(ZeroReapIntentLeaseLost):
        env.store.typed_record_zero_reap_settle(
            env.auth.id,
            generation=env.sample_generation(),
            expected_lease_owner=row_a.lease_owner,
            expected_intent_inputs=frozen_intent_inputs(row_a),
            now=FIXED_NOW,
        )
    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (0, 0, 0)
    stored = env.store.get_gateway_authorization(env.auth.id)
    assert stored is not None and stored.finalized_generation_id is None


def test_zero_reap_guard_isolated_abandonment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Should-fix 5 (abandonment in isolation): row flips to release_approved
    while owner and future leased_until remain unchanged."""
    from trusted_router.storage_errors import ZeroReapIntentConflict
    from trusted_router.storage_gcp_settle_outbox import frozen_intent_inputs

    env = _setup_env(monkeypatch, with_trace=True)
    outbox = SpannerSettleOutbox(env.db, _ParamTypes)
    body_forty = env.older_body.model_copy(update={"actual_output_tokens": 40})
    assert outbox.enqueue(_older_outbox_row(env.auth, body_forty, cost=306), initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_INSERTED
    env.db.settle_outbox[(env.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
    [row_a] = outbox.claim(limit=10, lease_seconds=300)
    assert row_a.lease_owner is not None
    env.mark_settled(mark=True, terminal_at=None)

    env.db.settle_outbox[(env.auth.id, "settle")].update(
        status="release_approved",
        leased_until="2099-01-01T00:00:00Z",
    )

    with pytest.raises(ZeroReapIntentConflict, match="abandoned"):
        env.store.typed_record_zero_reap_settle(
            env.auth.id,
            generation=env.sample_generation(),
            expected_lease_owner=row_a.lease_owner,
            expected_intent_inputs=frozen_intent_inputs(row_a),
            now=FIXED_NOW,
        )
    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (0, 0, 0)
    stored = env.store.get_gateway_authorization(env.auth.id)
    assert stored is not None and stored.finalized_generation_id is None


def test_zero_reap_guard_isolated_leased_payload_hash_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Should-fix 5 (mutation 3): claimed async-v1 row with a different
    payload_hash while retaining its owner, active lease, status, and body."""
    from trusted_router.services.settle_outbox_apply import apply_frozen_settle
    from trusted_router.storage_errors import ZeroReapIntentConflict

    env = _setup_env(monkeypatch, with_trace=True)
    assert call(env.pair, env.body, synchronous=False).status_code == 202
    env.db.settle_outbox[(env.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
    outbox = SpannerSettleOutbox(env.db, _ParamTypes, async_fence=True)
    shard = next(
        s for s in range(16)
        if any(r.authorization_id == env.auth.id for r in outbox.due_shard(shard=s, async_only=True))
    )
    candidates = [
        r for r in outbox.due_shard(shard=shard, async_only=True)
        if r.authorization_id == env.auth.id
    ]
    [claimed] = outbox.claim_candidates(candidates, lease_seconds=300)
    assert claimed.lease_owner is not None and claimed.payload_hash is not None
    env.mark_settled(mark=True, terminal_at=None)

    # Change ONLY payload_hash on the live row; keep owner, expiry, status, and body.
    env.db.settle_outbox[(env.auth.id, "settle")]["payload_hash"] = "0" * 64

    with pytest.raises(ZeroReapIntentConflict, match="different payload"):
        apply_frozen_settle(claimed)
    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (0, 0, 0)
    stored = env.store.get_gateway_authorization(env.auth.id)
    assert stored is not None and stored.finalized_generation_id is None


def test_zero_reap_same_cost_body_refresh_before_claim_records_new_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Should-fix 5 (mutation 4): refreshing 9 output tokens to 40 while keeping
    actual_cost_micro and every other frozen column identical must still trigger
    supersession and record 40 tokens."""
    env = _setup_env(monkeypatch, with_trace=True)
    outbox = SpannerSettleOutbox(env.db, _ParamTypes)
    body_nine = env.older_body.model_copy(update={"actual_output_tokens": 9})
    body_forty = env.older_body.model_copy(update={"actual_output_tokens": 40})
    assert outbox.enqueue(_older_outbox_row(env.auth, body_nine, cost=306), initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_INSERTED
    env.db.settle_outbox[(env.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"

    orig_claim_one = SpannerSettleOutbox._claim_one
    hook_fired = {"n": 0}

    def refresh_same_cost_before_claim(
        self: SpannerSettleOutbox,
        row: SettleOutboxRow,
        *,
        owner: str,
        lease_until: str,
    ) -> bool:
        if row.authorization_id == env.auth.id and hook_fired["n"] == 0:
            hook_fired["n"] += 1
            assert row.actual_cost_micro == 306
            assert outbox.enqueue(_older_outbox_row(env.auth, body_forty, cost=306), initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_REFRESHED
            env.mark_settled(mark=True, terminal_at=None)
        return orig_claim_one(self, row, owner=owner, lease_until=lease_until)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(SpannerSettleOutbox, "_claim_one", refresh_same_cost_before_claim)
        drained = settle_outbox_drain.drain_settle_outbox(10, settings=env.cfg)

    assert hook_fired["n"] == 1
    assert drained["outcomes"].get("already_settled_with_charge", 0) == 1
    _assert_recorded_tokens(env, output_tokens=40, expect_done=True)


def test_zero_reap_exact_expiry_boundary_matches_sql_refresh_and_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Should-fix 5 (mutation 5): at leased_until == now, SQL refresh returns
    ENQ_LEASED and SQL claim refuses takeover, so intent_lease_active (>=)
    must still consider the drain lease active."""
    from trusted_router.services.settle_outbox_apply import ApplyOutcome, apply_frozen_settle

    env = _setup_env(monkeypatch, with_trace=True)
    outbox = SpannerSettleOutbox(env.db, _ParamTypes)
    body_nine = env.older_body.model_copy(update={"actual_output_tokens": 9})
    body_forty = env.older_body.model_copy(update={"actual_output_tokens": 40})
    boundary = dt.datetime(2026, 12, 12, 12, 5, 0, tzinfo=dt.UTC)
    boundary_iso = boundary.isoformat().replace("+00:00", "Z")
    claim_iso = (boundary - dt.timedelta(seconds=1)).isoformat().replace("+00:00", "Z")

    assert outbox.enqueue(_older_outbox_row(env.auth, body_forty, cost=306), initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_INSERTED
    env.db.settle_outbox[(env.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(storage_gcp_settle_outbox, "_iso_now", lambda: claim_iso)
        [claimed] = outbox.claim(limit=10, lease_seconds=1)
    assert claimed.lease_owner is not None
    assert claimed.leased_until == boundary_iso
    env.mark_settled(mark=True, terminal_at=None)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(storage_gcp_settle_outbox, "_iso_now", lambda: boundary_iso)
        # SQL refresh and claim both refuse at leased_until == now.
        assert outbox.enqueue(_older_outbox_row(env.auth, body_nine, cost=142), initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_LEASED
        assert outbox.claim(limit=10, lease_seconds=60) == []
        # The lease holder still records cleanly at exact expiry boundary.
        outcome = apply_frozen_settle(claimed)
        assert outcome == ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE
        settle_outbox_drain._resolve_row(outbox, claimed, outcome, error_note=None)

    _assert_recorded_tokens(env, output_tokens=40, expect_done=True)


def test_zero_reap_drain_lease_loss_parks_without_marking_done(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Should-fix 5 (mutation 6): expiring A without reclaim must park the row
    with zero records written and keep the pending body intact, never mark the
    intent done."""
    from trusted_router.services.settle_outbox_apply import ApplyOutcome

    env = _setup_env(monkeypatch, with_trace=True)
    outbox = SpannerSettleOutbox(env.db, _ParamTypes)
    body_forty = env.older_body.model_copy(update={"actual_output_tokens": 40})
    assert outbox.enqueue(_older_outbox_row(env.auth, body_forty, cost=306), initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_INSERTED
    env.db.settle_outbox[(env.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
    env.mark_settled(mark=True, terminal_at=None)

    orig_record = storage_gcp.SpannerStore.typed_record_zero_reap_settle
    expired_once = {"done": False}

    def expire_before_record(self: Any, authorization_id: str, *args: Any, **kwargs: Any) -> Any:
        if authorization_id == env.auth.id and not expired_once["done"]:
            expired_once["done"] = True
            env.db.settle_outbox[(env.auth.id, "settle")]["leased_until"] = "2020-01-01T00:00:00Z"
        return orig_record(self, authorization_id, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(storage_gcp.SpannerStore, "typed_record_zero_reap_settle", expire_before_record)
        drained = settle_outbox_drain.drain_settle_outbox(10, settings=env.cfg)

    assert expired_once["done"] is True
    assert drained["outcomes"] == {ApplyOutcome.PARK_TYPED_UNAVAILABLE: 1}
    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (0, 0, 0)
    stored = env.store.get_gateway_authorization(env.auth.id)
    assert stored is not None and stored.finalized_generation_id is None
    intent = outbox.get(env.auth.id, "settle")
    assert intent is not None and intent.status == "pending" and intent.attempts == 0
    assert json.loads(intent.settle_body or "{}")["actual_output_tokens"] == 40


def test_zero_reap_drain_second_supersession_parks_and_recovers_latest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Should-fix 5 (mutation 7): refreshing twice across the two recording
    attempts (9 -> 40 -> 53) parks the intent with zero attempts consumed and
    retains the 53-token body; the next claim records 53 tokens."""
    from trusted_router.services.settle_outbox_apply import ApplyOutcome

    env = _setup_env(monkeypatch, with_trace=True)
    outbox = SpannerSettleOutbox(env.db, _ParamTypes)
    body_nine = env.older_body.model_copy(update={"actual_output_tokens": 9})
    body_forty = env.older_body.model_copy(update={"actual_output_tokens": 40})
    body_fifty_three = env.older_body.model_copy(update={"actual_output_tokens": 53})
    assert outbox.enqueue(_older_outbox_row(env.auth, body_nine, cost=142), initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_INSERTED
    env.db.settle_outbox[(env.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"

    orig_claim_one = SpannerSettleOutbox._claim_one
    orig_record = storage_gcp.SpannerStore.typed_record_zero_reap_settle
    state = {"claimed": 0, "record_calls": 0}

    def refresh_to_40_before_claim(
        self: SpannerSettleOutbox,
        row: SettleOutboxRow,
        *,
        owner: str,
        lease_until: str,
    ) -> bool:
        if row.authorization_id == env.auth.id and state["claimed"] == 0:
            state["claimed"] += 1
            assert outbox.enqueue(_older_outbox_row(env.auth, body_forty, cost=306), initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_REFRESHED
            env.mark_settled(mark=True, terminal_at=None)
        return orig_claim_one(self, row, owner=owner, lease_until=lease_until)

    def refresh_to_53_before_second_attempt(
        self: Any,
        authorization_id: str,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        if authorization_id == env.auth.id:
            state["record_calls"] += 1
            if state["record_calls"] == 2:
                # Simulate skewed-clock refresh before the second recording attempt.
                with pytest.MonkeyPatch.context() as clock_patch:
                    clock_patch.setattr(storage_gcp_settle_outbox, "_iso_now", lambda: "2099-01-01T00:00:00Z")
                    assert outbox.enqueue(
                        _older_outbox_row(env.auth, body_fifty_three, cost=375),
                        initial_delay_seconds=0,
                    ) == storage_gcp_settle_outbox.ENQ_REFRESHED
        return orig_record(self, authorization_id, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(SpannerSettleOutbox, "_claim_one", refresh_to_40_before_claim)
        patch.setattr(storage_gcp.SpannerStore, "typed_record_zero_reap_settle", refresh_to_53_before_second_attempt)
        pass_one = settle_outbox_drain.drain_settle_outbox(10, settings=env.cfg)

    assert state == {"claimed": 1, "record_calls": 2}
    assert pass_one["outcomes"] == {ApplyOutcome.PARK_TYPED_UNAVAILABLE: 1}
    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (0, 0, 0)
    stored = env.store.get_gateway_authorization(env.auth.id)
    assert stored is not None and stored.finalized_generation_id is None
    parked = outbox.get(env.auth.id, "settle")
    assert parked is not None
    assert parked.status == "pending"
    assert parked.lease_owner is None
    assert parked.attempts == 0
    assert json.loads(parked.settle_body or "{}")["actual_output_tokens"] == 53

    # Next claim records 53 tokens and marks the intent done.
    env.db.settle_outbox[(env.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
    pass_two = settle_outbox_drain.drain_settle_outbox(10, settings=env.cfg)
    assert pass_two["outcomes"] == {ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE: 1}
    _assert_recorded_tokens(env, output_tokens=53, expect_done=True)


# -- Round 8 fixes and planted-change regressions -----------------------------


def test_zero_reap_dead_letter_releases_when_refreshed_between_validation_and_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 8 must-fix 1: refresh arriving after validation returns INVALID_ROW
    and before _resolve_row runs must release the replacement without consuming
    an attempt instead of dead-lettering it."""
    from trusted_router.services.settle_outbox_apply import ApplyOutcome, apply_frozen_settle

    env = _setup_env(monkeypatch, with_trace=True)
    outbox = SpannerSettleOutbox(env.db, _ParamTypes)
    malformed = SettleOutboxRow(
        authorization_id=env.auth.id,
        intent_kind="settle",
        settle_origin="typed",
        actual_cost_micro=142,
        reservation_id=env.auth.credit_reservation_id,
        selected_endpoint_id=ENDPOINT_ID,
        model_id=MODEL,
        selected_usage_type="Credits",
        settle_body="not-json{",
    )
    assert outbox.enqueue(malformed, initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_INSERTED
    env.db.settle_outbox[(env.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"

    # 1. Worker A claims the malformed pending intent.
    [claimed] = outbox.claim(limit=10, lease_seconds=60)
    assert claimed.lease_owner is not None
    # 2. The authorization is zero-reaped.
    env.mark_settled(mark=True, terminal_at=None)
    # 3. A validates the candidate against the still-malformed live row.
    outcome = apply_frozen_settle(claimed)
    assert outcome == ApplyOutcome.INVALID_ROW
    # 4. A's lease expires before _resolve_row runs.
    env.db.settle_outbox[(env.auth.id, "settle")]["leased_until"] = "2020-01-01T00:00:00Z"
    # 5. A corrected 40-token delivery refreshes the pending row (retaining A's owner token).
    body_forty = env.older_body.model_copy(update={"actual_output_tokens": 40})
    assert (
        outbox.enqueue(_older_outbox_row(env.auth, body_forty, cost=306), initial_delay_seconds=0)
        == storage_gcp_settle_outbox.ENQ_REFRESHED
    )
    # 6. A resumes and runs resolution.
    settle_outbox_drain._resolve_row(outbox, claimed, outcome, error_note=None)

    released = outbox.get(env.auth.id, "settle")
    assert released is not None
    assert released.status == "pending"
    assert released.attempts == 0
    assert released.lease_owner is None
    assert released.leased_until is None
    assert json.loads(released.settle_body or "{}")["actual_output_tokens"] == 40
    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (0, 0, 0)

    # Next claim succeeds immediately and records 40 tokens.
    drained = settle_outbox_drain.drain_settle_outbox(10, settings=env.cfg)
    assert drained["outcomes"] == {ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE: 1}
    _assert_recorded_tokens(env, output_tokens=40, expect_done=True)


@pytest.mark.parametrize("path_kind", ["enq_leased", "adjacent_fallback"])
@pytest.mark.parametrize("reread_fault", ["deadline", "missing"])
def test_zero_reap_leased_uncertain_reread_returns_503_and_preserves_drop_safe_refill(
    monkeypatch: pytest.MonkeyPatch,
    path_kind: str,
    reread_fault: str,
) -> None:
    """Round 8 / Round 9 should-fix 2: on ENQ_LEASED and the adjacent
    post-enqueue read fallback, a failed or missing authorization reread
    answers retryable 503 with Retry-After: 1 and no front-door call, while
    recording an authorization-id refill follow-up whose evidence check drops
    the zero-reaped refunded authorization without charging."""
    from trusted_router.services import refill_followups
    from trusted_router.services.settle_outbox_apply import ApplyOutcome

    env = _setup_env(monkeypatch, with_trace=True)
    outbox = SpannerSettleOutbox(env.db, _ParamTypes)
    body_nine = env.older_body.model_copy(update={"actual_output_tokens": 9})
    body_forty = env.older_body.model_copy(update={"actual_output_tokens": 40})
    if path_kind == "enq_leased":
        assert outbox.enqueue(_older_outbox_row(env.auth, body_forty, cost=306), initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_INSERTED
        env.db.settle_outbox[(env.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
        [claimed] = outbox.claim(limit=10, lease_seconds=300)
        assert claimed.lease_owner is not None

    follow_ups = refill_followups.RefillFollowUps()
    follow_ups.enable()
    monkeypatch.setattr(refill_followups, "FOLLOW_UPS", follow_ups)
    orig_enqueue = SpannerSettleOutbox.enqueue
    orig_get_auth = storage_gcp.SpannerStore.get_gateway_authorization
    state = {"enqueued": 0, "faulted": 0}

    def mark_then_enqueue(
        self: SpannerSettleOutbox, row: SettleOutboxRow, *args: Any, **kwargs: Any,
    ) -> str:
        if row.authorization_id == env.auth.id and state["enqueued"] == 0:
            env.mark_settled(mark=True, terminal_at=None)
        result = orig_enqueue(self, row, *args, **kwargs)
        if row.authorization_id == env.auth.id:
            state["enqueued"] += 1
        return result

    def fault_post_enqueue_read(self: Any, authorization_id: str) -> Any:
        if authorization_id == env.auth.id and state["enqueued"] > 0 and state["faulted"] == 0:
            state["faulted"] += 1
            if reread_fault == "deadline":
                raise DeadlineExceeded("injected reread timeout")
            return None
        return orig_get_auth(self, authorization_id)

    env.fleet.seen.clear()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(SpannerSettleOutbox, "enqueue", mark_then_enqueue)
        patch.setattr(storage_gcp.SpannerStore, "get_gateway_authorization", fault_post_enqueue_read)
        with pytest.raises(HTTPException) as caught:
            gateway._settle_gateway_authorization(body_nine, success=True, settings=env.cfg)

    assert state == {"enqueued": 1, "faulted": 1}
    assert caught.value.status_code == 503
    assert (caught.value.headers or {}).get("Retry-After") == "1"
    assert list(follow_ups._work["ws-v1"].unbooked) == [env.auth.id]
    stored_zero_reap = env.store.get_gateway_authorization(env.auth.id)
    assert stored_zero_reap is not None
    assert refill_followups.booking_evidence(stored_zero_reap, env.cfg) == refill_followups.DROP
    assert env.fleet.seen == []
    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (0, 0, 0)
    if path_kind == "enq_leased":
        env.db.settle_outbox[(env.auth.id, "settle")]["leased_until"] = "2020-01-01T00:00:00Z"
        drained = settle_outbox_drain.drain_settle_outbox(10, settings=env.cfg)
        assert drained["outcomes"] == {ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE: 1}
        _assert_recorded_tokens(env, output_tokens=40, expect_done=True)


@pytest.mark.parametrize("caller", ["drain_worker", "async_finish"])
@pytest.mark.parametrize("exc_kind", ["unknown", "deadline"])
@pytest.mark.parametrize("phase", ["after_commit", "before_commit"])
def test_zero_reap_ambiguous_commit_in_shared_apply(
    monkeypatch: pytest.MonkeyPatch,
    caller: str,
    exc_kind: str,
    phase: str,
) -> None:
    """Round 8 should-fix 3: Unknown and DeadlineExceeded inside the shared
    zero-reap apply operation confirm a committed winner (done, no dead row, no
    exhausted-retries alert at 7 attempts) and park/503 without consuming
    attempts when unconfirmed."""
    from google.api_core.exceptions import Unknown

    from trusted_router.services import async_settle_handler
    from trusted_router.services.settle_outbox_apply import ApplyOutcome

    env = _setup_env(monkeypatch, with_trace=True)
    assert call(env.pair, env.body, synchronous=False).status_code == 202
    env.db.settle_outbox[(env.auth.id, "settle")].update(
        attempts=7,
        next_attempt_at="2020-01-01T00:00:00Z",
    )
    env.mark_settled(mark=True, terminal_at=None)

    alerts: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    monkeypatch.setattr(
        settle_outbox_drain,
        "ops_alert",
        lambda *args, **kwargs: alerts.append((args, kwargs)),
    )

    exc_cls = Unknown if exc_kind == "unknown" else DeadlineExceeded
    orig_record = storage_gcp.SpannerStore.typed_record_zero_reap_settle
    injected = {"n": 0}

    def inject_ambiguous(self: Any, authorization_id: str, *args: Any, **kwargs: Any) -> Any:
        if authorization_id == env.auth.id and injected["n"] == 0:
            injected["n"] += 1
            if phase == "before_commit":
                raise exc_cls("injected before commit")
            committed = orig_record(self, authorization_id, *args, **kwargs)
            assert committed is not None
            raise exc_cls("injected after commit")
        return orig_record(self, authorization_id, *args, **kwargs)

    outbox = SpannerSettleOutbox(env.db, _ParamTypes, async_fence=True)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(storage_gcp.SpannerStore, "typed_record_zero_reap_settle", inject_ambiguous)
        if caller == "drain_worker":
            result = _drain_async(concurrency=1)
        elif phase == "after_commit":
            resp = async_settle_handler.finish(row_for(env.pair, env.body), outbox, surface=env.cfg.service_surface)
        else:
            with pytest.raises(HTTPException) as caught:
                async_settle_handler.finish(row_for(env.pair, env.body), outbox, surface=env.cfg.service_surface)

    assert injected["n"] == 1
    assert alerts == []
    intent = outbox.get(env.auth.id, "settle")
    assert intent is not None
    if phase == "after_commit":
        if caller == "drain_worker":
            assert result["outcomes"] == {ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE: 1}
        else:
            assert resp.status_code == 200
            view = json.loads(resp.body)["data"]["trusted_router_settlement"]
            assert view["settlement_status"] == "refunded" and view["cost_microdollars"] == 0
        assert intent.status == "done"
        _assert_recorded_tokens(env, output_tokens=40, expect_done=True)
    else:
        if caller == "drain_worker":
            assert result["outcomes"] == {ApplyOutcome.PARK_TYPED_UNAVAILABLE: 1}
        else:
            assert caught.value.status_code == 503
        assert intent.status == "pending"
        assert intent.attempts == 7
        assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (0, 0, 0)
        stored = env.store.get_gateway_authorization(env.auth.id)
        assert stored is not None and stored.finalized_generation_id is None


def test_zero_reap_shared_apply_preserves_intentional_conflict_and_unconfirmed_reread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 8 should-fix 3: intentional conflicts still raise 409 on direct
    async-v1 finish, and an Unknown on both commit and confirmation reread
    parks at 7 attempts without dead-lettering or alerting."""
    from google.api_core.exceptions import Unknown

    from trusted_router.services import async_settle_handler
    from trusted_router.services.settle_outbox_apply import ApplyOutcome

    # 1. Intentional conflict passes through as 409.
    env_conflict = _setup_env(monkeypatch, with_trace=True)
    assert call(env_conflict.pair, env_conflict.body, synchronous=False).status_code == 202
    env_conflict.mark_settled(mark=True, terminal_at=None)
    env_conflict.db.settle_outbox[(env_conflict.auth.id, "settle")]["status"] = "release_approved"
    outbox_c = SpannerSettleOutbox(env_conflict.db, _ParamTypes, async_fence=True)
    with pytest.raises(HTTPException) as caught:
        async_settle_handler.finish(row_for(env_conflict.pair, env_conflict.body), outbox_c, surface=env_conflict.cfg.service_surface)
    assert caught.value.status_code == 409
    assert (len(_generations(env_conflict.db)), len(_activities(env_conflict.db, "ws-v1")), len(_benchmarks(env_conflict.db))) == (0, 0, 0)

    # 2. Unknown after commit + Unknown on confirmation reread parks at 7 attempts (no dead row, no alert).
    env_reread = _setup_env(monkeypatch, with_trace=True)
    assert call(env_reread.pair, env_reread.body, synchronous=False).status_code == 202
    env_reread.db.settle_outbox[(env_reread.auth.id, "settle")].update(
        attempts=7,
        next_attempt_at="2020-01-01T00:00:00Z",
    )
    env_reread.mark_settled(mark=True, terminal_at=None)
    alerts: list[Any] = []
    monkeypatch.setattr(settle_outbox_drain, "ops_alert", lambda *a, **kw: alerts.append((a, kw)))
    orig_record = storage_gcp.SpannerStore.typed_record_zero_reap_settle
    orig_get_auth = storage_gcp.SpannerStore.get_gateway_authorization
    state = {"rec": 0, "reread": 0}

    def commit_then_unknown(self: Any, authorization_id: str, *args: Any, **kwargs: Any) -> Any:
        if authorization_id == env_reread.auth.id and state["rec"] == 0:
            state["rec"] += 1
            committed = orig_record(self, authorization_id, *args, **kwargs)
            assert committed is not None
            raise Unknown("commit status unknown")
        return orig_record(self, authorization_id, *args, **kwargs)

    def fail_confirm_reread(self: Any, authorization_id: str) -> Any:
        if authorization_id == env_reread.auth.id and state["rec"] == 1 and state["reread"] == 0:
            state["reread"] += 1
            raise Unknown("reread status unknown")
        return orig_get_auth(self, authorization_id)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(storage_gcp.SpannerStore, "typed_record_zero_reap_settle", commit_then_unknown)
        patch.setattr(storage_gcp.SpannerStore, "get_gateway_authorization", fail_confirm_reread)
        result = _drain_async(concurrency=1)

    assert state == {"rec": 1, "reread": 1}
    assert result["outcomes"] == {ApplyOutcome.PARK_TYPED_UNAVAILABLE: 1}
    assert alerts == []
    outbox_r = SpannerSettleOutbox(env_reread.db, _ParamTypes, async_fence=True)
    parked = outbox_r.get(env_reread.auth.id, "settle")
    assert parked is not None and parked.status == "pending" and parked.attempts == 7
    assert (len(_generations(env_reread.db)), len(_activities(env_reread.db, "ws-v1")), len(_benchmarks(env_reread.db))) == (1, 1, 1)


@pytest.mark.parametrize("call_mode", ["unleased", "owned", "both_flags_omitted"])
def test_zero_reap_storage_boundary_always_records_pending_intent_facts(
    monkeypatch: pytest.MonkeyPatch,
    call_mode: str,
) -> None:
    """Round 8 should-fix 4: direct storage calls with a 9-token generation
    against a 40-token pending intent must always record 40 (unleased marks
    done; owned keeps its lease and body; omitting mark_intent still reads and
    reconstructs the pending intent without marking done)."""
    env = _setup_env(monkeypatch, with_trace=True)
    outbox = SpannerSettleOutbox(env.db, _ParamTypes)
    body_forty = env.older_body.model_copy(update={"actual_output_tokens": 40})
    assert outbox.enqueue(_older_outbox_row(env.auth, body_forty, cost=306), initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_INSERTED
    claimed_owner: str | None = None
    if call_mode == "owned":
        env.db.settle_outbox[(env.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
        [claimed] = outbox.claim(limit=10, lease_seconds=300)
        assert claimed.lease_owner is not None
        claimed_owner = claimed.lease_owner
    env.mark_settled(mark=True, terminal_at=None)

    nine_gen = dataclasses.replace(env.sample_generation(), tokens_completion=9)
    if call_mode == "both_flags_omitted":
        res = env.store.typed_record_zero_reap_settle(
            env.auth.id,
            generation=nine_gen,
            now=FIXED_NOW,
        )
    else:
        res = env.store.typed_record_zero_reap_settle(
            env.auth.id,
            generation=nine_gen,
            mark_intent="settle",
            now=FIXED_NOW,
        )
    assert res is not None
    finalize_result, updated = res
    assert finalize_result.finalized is True
    assert updated.finalized_output_tokens == 40
    if call_mode == "unleased":
        assert finalize_result.outbox_marked is True
        _assert_recorded_tokens(env, output_tokens=40, expect_done=True)
    elif call_mode == "owned":
        assert finalize_result.outbox_marked is False
        _assert_recorded_tokens(env, output_tokens=40, expect_done=False)
        intent = outbox.get(env.auth.id, "settle")
        assert intent is not None and intent.status == "pending" and intent.lease_owner == claimed_owner
        assert json.loads(intent.settle_body or "{}")["actual_output_tokens"] == 40
    else:
        assert finalize_result.outbox_marked is None
        _assert_recorded_tokens(env, output_tokens=40, expect_done=False)
        intent = outbox.get(env.auth.id, "settle")
        assert intent is not None and intent.status == "pending" and intent.lease_owner is None
        assert json.loads(intent.settle_body or "{}")["actual_output_tokens"] == 40


@pytest.mark.parametrize("direction", ["synthetic_intent_ordinary_caller", "ordinary_intent_synthetic_caller"])
def test_zero_reap_benchmark_capability_evaluated_on_effective_generation(
    monkeypatch: pytest.MonkeyPatch,
    direction: str,
) -> None:
    """Round 8 should-fix 5 (and planted change 1): benchmark availability is
    evaluated after choosing the effective generation. A synthetic pending
    intent with an ordinary competing caller and benchmark delivery disabled
    records without a benchmark; an ordinary pending intent with a synthetic
    caller fails closed with zero records."""
    from trusted_router.storage_models import SYNTHETIC_APP_NAME

    env = _setup_env(monkeypatch, with_trace=True)
    outbox = SpannerSettleOutbox(env.db, _ParamTypes)
    if direction == "synthetic_intent_ordinary_caller":
        intent_body = env.older_body.model_copy(
            update={"actual_output_tokens": 40, "app": SYNTHETIC_APP_NAME}
        )
        caller_body = env.older_body.model_copy(update={"actual_output_tokens": 9, "app": None})
    else:
        intent_body = env.older_body.model_copy(update={"actual_output_tokens": 40, "app": None})
        caller_body = env.older_body.model_copy(
            update={"actual_output_tokens": 9, "app": SYNTHETIC_APP_NAME}
        )
    assert outbox.enqueue(_older_outbox_row(env.auth, intent_body, cost=306), initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_INSERTED
    env.mark_settled(mark=True, terminal_at=None)
    env.store.generation_store._analytics_outbox = None
    env.store.generation_store._analytics_outbox_enabled = False

    if direction == "synthetic_intent_ordinary_caller":
        data = gateway._settle_gateway_authorization(caller_body, success=True, settings=env.cfg)["data"]
        assert data["already_settled"] is True
        assert data["finalization_outcome"] == "refunded"
        assert data["cost_microdollars"] == 0
        assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (1, 1, 0)
        stored = env.store.get_gateway_authorization(env.auth.id)
        assert stored is not None and stored.finalized_output_tokens == 40
        gid = generation_id_for_authorization(env.auth.id)
        assert json.loads(env.db.generation_records[gid]["payload"])["tokens_completion"] == 40
        assert json.loads(env.db.generation_records[gid]["payload"])["app"] == SYNTHETIC_APP_NAME
        intent = outbox.get(env.auth.id, "settle")
        assert intent is not None and intent.status == "done" and intent.settle_body is None
    else:
        with pytest.raises(HTTPException) as caught:
            gateway._settle_gateway_authorization(caller_body, success=True, settings=env.cfg)
        assert caught.value.status_code == 503
        assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (0, 0, 0)
        stored = env.store.get_gateway_authorization(env.auth.id)
        assert stored is not None and stored.finalized_generation_id is None
        intent = outbox.get(env.auth.id, "settle")
        assert intent is not None and intent.status == "pending"


def test_zero_reap_invalid_pending_body_does_not_fall_back_to_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 8 should-fix 6 (planted change 2): pending '{}' with a valid
    9-token caller must fail closed without recording 9 or clearing the intent."""
    from trusted_router.storage_errors import StoreUnavailable

    env = _setup_env(monkeypatch, with_trace=True)
    outbox = SpannerSettleOutbox(env.db, _ParamTypes)
    body_nine = env.older_body.model_copy(update={"actual_output_tokens": 9})
    bad_row = SettleOutboxRow(
        authorization_id=env.auth.id,
        intent_kind="settle",
        settle_origin="typed",
        actual_cost_micro=142,
        reservation_id=env.auth.credit_reservation_id,
        selected_endpoint_id=ENDPOINT_ID,
        model_id=MODEL,
        selected_usage_type="Credits",
        settle_body="{}",
    )
    assert outbox.enqueue(bad_row, initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_INSERTED
    env.mark_settled(mark=True, terminal_at=None)

    nine_gen = dataclasses.replace(env.sample_generation(), tokens_completion=9)
    with pytest.raises(StoreUnavailable):
        env.store.typed_record_zero_reap_settle(
            env.auth.id, generation=nine_gen, mark_intent="settle", now=FIXED_NOW,
        )
    with pytest.raises(HTTPException) as caught:
        gateway._settle_gateway_authorization(body_nine, success=True, settings=env.cfg)
    assert caught.value.status_code == 503
    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (0, 0, 0)
    stored = env.store.get_gateway_authorization(env.auth.id)
    assert stored is not None and stored.finalized_generation_id is None
    intent = outbox.get(env.auth.id, "settle")
    assert intent is not None and intent.status == "pending" and intent.settle_body == "{}"


def test_zero_reap_unleased_async_frozen_input_mismatch_raises_superseded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 8 should-fix 6 (planted change 3): a stale 9-token unleased async
    candidate with matching hash and a live 40-token body raises
    ZeroReapIntentSuperseded and writes nothing."""
    from trusted_router.storage_errors import ZeroReapIntentSuperseded
    from trusted_router.storage_gcp_settle_outbox import frozen_intent_inputs

    env = _setup_env(monkeypatch, with_trace=True)
    assert call(env.pair, env.body, synchronous=False).status_code == 202
    env.mark_settled(mark=True, terminal_at=None)
    outbox = SpannerSettleOutbox(env.db, _ParamTypes, async_fence=True)
    live = outbox.get(env.auth.id, "settle")
    assert live is not None and live.payload_hash is not None and live.lease_owner is None
    stale_body = env.older_body.model_copy(update={"actual_output_tokens": 9}).model_dump_json(exclude_none=True)
    stale_candidate = dataclasses.replace(live, settle_body=stale_body)
    nine_gen = dataclasses.replace(env.sample_generation(), tokens_completion=9)

    with pytest.raises(ZeroReapIntentSuperseded) as exc_info:
        env.store.typed_record_zero_reap_settle(
            env.auth.id,
            generation=nine_gen,
            mark_intent="settle",
            intent_payload_hash=live.payload_hash,
            expected_intent_inputs=frozen_intent_inputs(stale_candidate),
            now=FIXED_NOW,
        )
    assert json.loads(exc_info.value.intent.settle_body or "{}")["actual_output_tokens"] == 40
    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (0, 0, 0)
    stored = env.store.get_gateway_authorization(env.auth.id)
    assert stored is not None and stored.finalized_generation_id is None


def test_zero_reap_async_caller_rejects_older_wire_row_with_matching_hash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 8 should-fix 6 (planted change 4): an older-wire row
    (async_version=None) carrying an otherwise matching payload_hash raises
    ZeroReapIntentConflict for an async caller."""
    from trusted_router.storage_errors import ZeroReapIntentConflict

    env = _setup_env(monkeypatch, with_trace=True)
    outbox = SpannerSettleOutbox(env.db, _ParamTypes)
    body_forty = env.older_body.model_copy(update={"actual_output_tokens": 40})
    assert outbox.enqueue(_older_outbox_row(env.auth, body_forty, cost=306), initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_INSERTED
    matching_hash = "h" * 64
    env.db.settle_outbox[(env.auth.id, "settle")].update(async_version=None, payload_hash=matching_hash)
    env.mark_settled(mark=True, terminal_at=None)

    with pytest.raises(ZeroReapIntentConflict):
        env.store.typed_record_zero_reap_settle(
            env.auth.id,
            generation=env.sample_generation(),
            mark_intent="settle",
            intent_payload_hash=matching_hash,
            now=FIXED_NOW,
        )
    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (0, 0, 0)
    stored = env.store.get_gateway_authorization(env.auth.id)
    assert stored is not None and stored.finalized_generation_id is None


def test_zero_reap_expected_owner_rejects_missing_intent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 8 should-fix 6 (planted change 5): if a claimed intent disappears
    before recording, expected_lease_owner raises ZeroReapIntentLeaseLost."""
    from trusted_router.storage_errors import ZeroReapIntentLeaseLost
    from trusted_router.storage_gcp_settle_outbox import frozen_intent_inputs

    env = _setup_env(monkeypatch, with_trace=True)
    outbox = SpannerSettleOutbox(env.db, _ParamTypes)
    body_forty = env.older_body.model_copy(update={"actual_output_tokens": 40})
    assert outbox.enqueue(_older_outbox_row(env.auth, body_forty, cost=306), initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_INSERTED
    env.db.settle_outbox[(env.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
    [claimed] = outbox.claim(limit=10, lease_seconds=300)
    assert claimed.lease_owner is not None
    env.mark_settled(mark=True, terminal_at=None)
    del env.db.settle_outbox[(env.auth.id, "settle")]

    with pytest.raises(ZeroReapIntentLeaseLost):
        env.store.typed_record_zero_reap_settle(
            env.auth.id,
            generation=env.sample_generation(),
            expected_lease_owner=claimed.lease_owner,
            expected_intent_inputs=frozen_intent_inputs(claimed),
            now=FIXED_NOW,
        )
    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (0, 0, 0)
    stored = env.store.get_gateway_authorization(env.auth.id)
    assert stored is not None and stored.finalized_generation_id is None


def test_zero_reap_payout_validation_failure_checks_supersession(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 8 should-fix 6 (planted change 6): a candidate failing frozen
    payout/operator-cost validation whose live row was corrected before claim
    returns CANDIDATE_SUPERSEDED (not INVALID_ROW) and succeeds on next claim."""
    from trusted_router.partner_billing import PARTNER_OPERATOR_COST_SETTLE_FIELD
    from trusted_router.services.settle_outbox_apply import ApplyOutcome

    env = _setup_env(monkeypatch, with_trace=True)
    outbox = SpannerSettleOutbox(env.db, _ParamTypes)
    body_forty = env.older_body.model_copy(update={"actual_output_tokens": 40})
    bad_payload = body_forty.model_dump(exclude_none=True)
    bad_payload[PARTNER_OPERATOR_COST_SETTLE_FIELD] = -1
    bad_row = SettleOutboxRow(
        authorization_id=env.auth.id,
        intent_kind="settle",
        settle_origin="typed",
        actual_cost_micro=306,
        reservation_id=env.auth.credit_reservation_id,
        selected_endpoint_id=ENDPOINT_ID,
        model_id=MODEL,
        selected_usage_type="Credits",
        settle_body=json.dumps(bad_payload),
    )
    assert outbox.enqueue(bad_row, initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_INSERTED
    env.db.settle_outbox[(env.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"

    orig_claim_one = SpannerSettleOutbox._claim_one
    fired = {"n": 0}

    def correct_before_claim(
        self: SpannerSettleOutbox, row: SettleOutboxRow, *, owner: str, lease_until: str,
    ) -> bool:
        if row.authorization_id == env.auth.id and fired["n"] == 0:
            fired["n"] += 1
            assert outbox.enqueue(_older_outbox_row(env.auth, body_forty, cost=306), initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_REFRESHED
            env.mark_settled(mark=True, terminal_at=None)
        return orig_claim_one(self, row, owner=owner, lease_until=lease_until)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(SpannerSettleOutbox, "_claim_one", correct_before_claim)
        pass_one = settle_outbox_drain.drain_settle_outbox(10, settings=env.cfg)

    assert fired["n"] == 1
    assert pass_one["outcomes"] == {ApplyOutcome.CANDIDATE_SUPERSEDED: 1}
    released = outbox.get(env.auth.id, "settle")
    assert released is not None and released.status == "pending" and released.attempts == 0
    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (0, 0, 0)

    pass_two = settle_outbox_drain.drain_settle_outbox(10, settings=env.cfg)
    assert pass_two["outcomes"] == {ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE: 1}
    _assert_recorded_tokens(env, output_tokens=40, expect_done=True)


def test_zero_reap_valid_candidate_replaced_by_malformed_body_does_not_mark_done(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 8 should-fix 6 (planted change 7): when a valid claimed candidate
    is superseded by a malformed live body, apply returns INVALID_ROW (marking
    dead with zero records) rather than treating it as successful/done."""
    from trusted_router.services.settle_outbox_apply import ApplyOutcome

    env = _setup_env(monkeypatch, with_trace=True)
    outbox = SpannerSettleOutbox(env.db, _ParamTypes)
    body_nine = env.older_body.model_copy(update={"actual_output_tokens": 9})
    assert outbox.enqueue(_older_outbox_row(env.auth, body_nine, cost=142), initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_INSERTED
    env.db.settle_outbox[(env.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"

    malformed = SettleOutboxRow(
        authorization_id=env.auth.id,
        intent_kind="settle",
        settle_origin="typed",
        actual_cost_micro=142,
        reservation_id=env.auth.credit_reservation_id,
        selected_endpoint_id=ENDPOINT_ID,
        model_id=MODEL,
        selected_usage_type="Credits",
        settle_body="{}",
    )
    orig_claim_one = SpannerSettleOutbox._claim_one
    fired = {"n": 0}

    def replace_with_malformed(
        self: SpannerSettleOutbox, row: SettleOutboxRow, *, owner: str, lease_until: str,
    ) -> bool:
        if row.authorization_id == env.auth.id and fired["n"] == 0:
            fired["n"] += 1
            assert outbox.enqueue(malformed, initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_REFRESHED
            env.mark_settled(mark=True, terminal_at=None)
        return orig_claim_one(self, row, owner=owner, lease_until=lease_until)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(SpannerSettleOutbox, "_claim_one", replace_with_malformed)
        drained = settle_outbox_drain.drain_settle_outbox(10, settings=env.cfg)

    assert fired["n"] == 1
    assert drained["outcomes"] == {ApplyOutcome.INVALID_ROW: 1}
    dead = outbox.get(env.auth.id, "settle")
    assert dead is not None and dead.status == "dead" and dead.settle_body == "{}"
    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (0, 0, 0)
    stored = env.store.get_gateway_authorization(env.auth.id)
    assert stored is not None and stored.finalized_generation_id is None


def test_zero_reap_invalid_candidate_supersession_compares_body_at_unchanged_cost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 8 should-fix 6 (planted change 8): replacing a malformed body with
    a valid body at identical actual_cost_micro and metadata still triggers
    CANDIDATE_SUPERSEDED (not INVALID_ROW)."""
    from trusted_router.services.settle_outbox_apply import ApplyOutcome

    env = _setup_env(monkeypatch, with_trace=True)
    outbox = SpannerSettleOutbox(env.db, _ParamTypes)
    body_forty = env.older_body.model_copy(update={"actual_output_tokens": 40})
    bad_row = SettleOutboxRow(
        authorization_id=env.auth.id,
        intent_kind="settle",
        settle_origin="typed",
        actual_cost_micro=306,
        reservation_id=env.auth.credit_reservation_id,
        selected_endpoint_id=ENDPOINT_ID,
        model_id=MODEL,
        selected_usage_type="Credits",
        settle_body="{not-json",
    )
    assert outbox.enqueue(bad_row, initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_INSERTED
    env.db.settle_outbox[(env.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"

    orig_claim_one = SpannerSettleOutbox._claim_one
    fired = {"n": 0}

    def replace_body_only(
        self: SpannerSettleOutbox, row: SettleOutboxRow, *, owner: str, lease_until: str,
    ) -> bool:
        if row.authorization_id == env.auth.id and fired["n"] == 0:
            fired["n"] += 1
            assert outbox.enqueue(_older_outbox_row(env.auth, body_forty, cost=306), initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_REFRESHED
            env.mark_settled(mark=True, terminal_at=None)
        return orig_claim_one(self, row, owner=owner, lease_until=lease_until)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(SpannerSettleOutbox, "_claim_one", replace_body_only)
        pass_one = settle_outbox_drain.drain_settle_outbox(10, settings=env.cfg)

    assert fired["n"] == 1
    assert pass_one["outcomes"] == {ApplyOutcome.CANDIDATE_SUPERSEDED: 1}
    released = outbox.get(env.auth.id, "settle")
    assert released is not None and released.status == "pending" and released.attempts == 0
    pass_two = settle_outbox_drain.drain_settle_outbox(10, settings=env.cfg)
    assert pass_two["outcomes"] == {ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE: 1}
    _assert_recorded_tokens(env, output_tokens=40, expect_done=True)


def test_zero_reap_inline_async_retry_does_not_adopt_drain_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 8 should-fix 6 (planted change 9): an inline async retry after
    ZeroReapIntentSuperseded must not adopt a drain lease_owner from the
    refreshed row (which would fail with lease loss when expired)."""
    from trusted_router.services.settle_outbox_apply import ApplyOutcome, apply_frozen_settle

    env = _setup_env(monkeypatch, with_trace=True)
    assert call(env.pair, env.body, synchronous=False).status_code == 202
    env.mark_settled(mark=True, terminal_at=None)
    outbox = SpannerSettleOutbox(env.db, _ParamTypes, async_fence=True)
    live = outbox.get(env.auth.id, "settle")
    assert live is not None
    # Simulate the live row carrying a drain lease that appears expired before the inline retry.
    env.db.settle_outbox[(env.auth.id, "settle")].update(
        lease_owner="drain-worker-other",
        leased_until="2020-01-01T00:00:00Z",
    )
    stale_body = env.older_body.model_copy(update={"actual_output_tokens": 9}).model_dump_json(exclude_none=True)
    inline_stale_row = dataclasses.replace(
        live, lease_owner=None, leased_until=None, settle_body=stale_body,
    )

    outcome = apply_frozen_settle(inline_stale_row)
    assert outcome == ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE
    _assert_recorded_tokens(env, output_tokens=40, expect_done=False)
    after = outbox.get(env.auth.id, "settle")
    assert after is not None and after.status == "pending" and after.lease_owner == "drain-worker-other"


def test_zero_reap_delegated_async_5xx_after_commit_reconciles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 8 should-fix 6 (planted change 10): delegated async-v1 finish that
    commits and then raises HTTP 503 must reconcile to refunded at zero."""
    from trusted_router.services import async_settle_handler

    env = _setup_env(monkeypatch, with_trace=True)
    assert call(env.pair, env.body, synchronous=False).status_code == 202
    env.mark_settled(mark=True, terminal_at=None)
    body_nine = env.older_body.model_copy(update={"actual_output_tokens": 9})

    orig_finish = async_settle_handler.finish
    fired = {"n": 0}

    def commit_then_503(*args: Any, **kwargs: Any) -> Any:
        fired["n"] += 1
        orig_finish(*args, **kwargs)
        raise HTTPException(status_code=503, detail="post-commit delegated 503")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(async_settle_handler, "finish", commit_then_503)
        data = gateway._settle_gateway_authorization(body_nine, success=True, settings=env.cfg)["data"]

    assert fired["n"] == 1
    assert data["already_settled"] is True
    assert data["finalization_outcome"] == "refunded"
    assert data["cost_microdollars"] == 0
    _assert_recorded_tokens(env, output_tokens=40, expect_done=True)


def test_zero_reap_delegated_async_non_409_4xx_propagates_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 8 should-fix 6 (4xx mutation): delegated async-v1 finish raising
    HTTP 400 must propagate HTTP 400 unchanged rather than being swallowed into
    503 or reconciliation."""
    from trusted_router.services import async_settle_handler

    env = _setup_env(monkeypatch, with_trace=True)
    assert call(env.pair, env.body, synchronous=False).status_code == 202
    env.mark_settled(mark=True, terminal_at=None)
    body_nine = env.older_body.model_copy(update={"actual_output_tokens": 9})

    def raise_400(*_args: Any, **_kwargs: Any) -> Any:
        raise HTTPException(status_code=400, detail="bad delegated payload")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(async_settle_handler, "finish", raise_400)
        with pytest.raises(HTTPException) as caught:
            gateway._settle_gateway_authorization(body_nine, success=True, settings=env.cfg)

    assert caught.value.status_code == 400
    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (0, 0, 0)
    stored = env.store.get_gateway_authorization(env.auth.id)
    assert stored is not None and stored.finalized_generation_id is None


def test_zero_reap_mismatched_body_authorization_id_rejected_as_malformed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 8 nit 1: a syntactically valid settle_body naming a different
    authorization_id must be rejected as malformed by shared reconstruction,
    failing closed on inline recording and dead-lettering in the drain."""
    from trusted_router.services.settle_outbox_apply import (
        ApplyOutcome,
        frozen_generation_for_row,
    )
    from trusted_router.storage_errors import StoreUnavailable

    env = _setup_env(monkeypatch, with_trace=True)
    outbox = SpannerSettleOutbox(env.db, _ParamTypes)
    wrong_auth_body = env.older_body.model_copy(
        update={"authorization_id": "gwa-different-authorization", "actual_output_tokens": 40}
    )
    mismatched = _older_outbox_row(env.auth, wrong_auth_body, cost=306)
    assert outbox.enqueue(mismatched, initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_INSERTED
    env.db.settle_outbox[(env.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
    env.mark_settled(mark=True, terminal_at=None)

    live_auth = env.store.get_gateway_authorization(env.auth.id)
    assert live_auth is not None
    assert frozen_generation_for_row(live_auth, mismatched) is None

    with pytest.raises(StoreUnavailable):
        env.store.typed_record_zero_reap_settle(
            env.auth.id, generation=env.sample_generation(), mark_intent="settle", now=FIXED_NOW,
        )
    with pytest.raises(HTTPException) as caught:
        gateway._settle_gateway_authorization(env.older_body, success=True, settings=env.cfg)
    assert caught.value.status_code == 503
    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (0, 0, 0)

    drained = settle_outbox_drain.drain_settle_outbox(10, settings=env.cfg)
    assert drained["outcomes"] == {ApplyOutcome.INVALID_ROW: 1}
    dead = outbox.get(env.auth.id, "settle")
    assert dead is not None and dead.status == "dead" and dead.last_error == "invalid_row"
    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (0, 0, 0)


def test_memory_handoff_dead_malformed_async_intent_drops_as_duplicate_and_warns(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Round 8 note: when the memory handoff encounters a dead malformed
    async-v1 intent on a zero-reaped row, it drops the queued entry as a
    duplicate with zero records, zero lost-entry increment, and emits a warning
    log carrying the intent id."""
    import logging

    env = _setup_env(monkeypatch, handoff_mode="memory")
    accepted_row = row_for(env.pair, env.body)
    SpannerSettleOutbox(env.db, _ParamTypes).enqueue(
        dataclasses.replace(accepted_row, settle_body="{}"),
        initial_delay_seconds=0,
    )
    env.db.settle_outbox[(env.auth.id, "settle")].update(
        status="dead",
        attempts=1,
        last_error="invalid_row",
        async_version=1,
        payload_hash=accepted_row.payload_hash,
    )
    env.mark_settled(mark=True, terminal_at=None)

    clock = Clock()
    writer = async_memory.MemoryHandoff(clock=clock)
    writer.thread = ParkedThread()
    env.rt.memory = writer
    assert call(env.pair, env.body, synchronous=False).status_code == 202

    with (
        caplog.at_level(logging.INFO),
        writer_clock(monkeypatch, clock),
    ):
        assert writer.write_once()

    assert not writer.index
    assert writer.lost == 0
    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (0, 0, 0)
    stored = env.store.get_gateway_authorization(env.auth.id)
    assert stored is not None and stored.finalized_generation_id is None
    durable = SpannerSettleOutbox(env.db, _ParamTypes).get(env.auth.id, "settle")
    assert durable is not None and durable.status == "dead" and durable.settle_body == "{}"
    assert any(
        rec.name == async_memory.logger.name and "outcome=duplicate" in rec.message
        for rec in caplog.records
    )
    expected_intent_id = f"{env.auth.id}.settle"
    assert any(
        rec.levelno == logging.WARNING and expected_intent_id in rec.message
        for rec in caplog.records
    )


# -- Round 9 step 1: unified uncertain store errors and mark comparison ------


def test_zero_reap_uncertain_store_error_tuple_and_app_cancellation_semantics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 9 step 1: one uncertain store error tuple covers Unknown,
    DeadlineExceeded, SDK Cancelled, and transient store errors, while keeping
    genuine application cancellation and intentional conflicts outside it."""
    import asyncio
    import concurrent.futures

    from google.api_core.exceptions import AlreadyExists, Cancelled, Unknown

    from trusted_router.services import async_settle_handler
    from trusted_router.services.settle_outbox_apply import apply_frozen_settle
    from trusted_router.storage_errors import (
        ZeroReapIntentConflict,
        is_uncertain_store_error,
        transient_store_error_types,
        uncertain_store_error_types,
    )

    uncertain = uncertain_store_error_types()
    assert set(transient_store_error_types()) <= set(uncertain)
    assert Unknown in uncertain
    assert DeadlineExceeded in uncertain
    assert Cancelled in uncertain
    assert is_uncertain_store_error(Unknown("u"))
    assert is_uncertain_store_error(DeadlineExceeded("d"))
    assert is_uncertain_store_error(Cancelled("c"))
    assert not is_uncertain_store_error(asyncio.CancelledError())
    assert not is_uncertain_store_error(concurrent.futures.CancelledError())
    assert not is_uncertain_store_error(ZeroReapIntentConflict("conflict"))
    assert not is_uncertain_store_error(AlreadyExists("dup"))
    assert not is_uncertain_store_error(ValueError("bug"))

    # Genuine application cancellation still propagates out of apply and finish.
    env = _setup_env(monkeypatch, with_trace=True)
    assert call(env.pair, env.body, synchronous=False).status_code == 202
    env.mark_settled(mark=True, terminal_at=None)
    outbox = SpannerSettleOutbox(env.db, _ParamTypes, async_fence=True)
    row = row_for(env.pair, env.body)

    for cancel_exc in (asyncio.CancelledError, concurrent.futures.CancelledError):
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(
                storage_gcp.SpannerStore,
                "get_gateway_authorization",
                lambda _self, _aid, _cls=cancel_exc: (_ for _ in ()).throw(_cls()),
            )
            with pytest.raises(cancel_exc):
                apply_frozen_settle(row)
            with pytest.raises(cancel_exc):
                async_settle_handler.finish(row, outbox, surface=env.cfg.service_surface)


@pytest.mark.parametrize("exc_kind", ["unknown", "cancelled"])
def test_zero_reap_valid_to_valid_unknown_on_auth_read_parks_at_seven_attempts(
    monkeypatch: pytest.MonkeyPatch,
    exc_kind: str,
) -> None:
    """Valid 9-token intent at 7 attempts refreshed to 40 before claim, then
    SDK Unknown or Cancelled on the initial authorization read must park at 7
    attempts without dead-lettering or alerting, and the next pass records 40."""
    import time

    from google.api_core.exceptions import Cancelled, Unknown

    from trusted_router.services import settle_outbox_worker
    from trusted_router.services.settle_outbox_apply import ApplyOutcome

    env = _setup_env(monkeypatch, with_trace=True)
    outbox = SpannerSettleOutbox(env.db, _ParamTypes)
    body_nine = env.older_body.model_copy(update={"actual_output_tokens": 9})
    body_forty = env.older_body.model_copy(update={"actual_output_tokens": 40})
    assert outbox.enqueue(_older_outbox_row(env.auth, body_nine, cost=142), initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_INSERTED
    env.db.settle_outbox[(env.auth.id, "settle")].update(
        attempts=7,
        last_error="prior error",
        next_attempt_at="2020-01-01T00:00:00Z",
    )

    # 2. Worker reads advisory candidate (9 tokens).
    [candidate] = outbox.due(limit=10)
    # 3. Corrected 40-token delivery refreshes the row.
    assert outbox.enqueue(_older_outbox_row(env.auth, body_forty, cost=306), initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_REFRESHED
    # 4. Worker claims the stale 9-token candidate.
    [claimed] = outbox.claim_candidates([candidate], lease_seconds=300)
    assert claimed.lease_owner is not None
    # 5. Authorization is zero-reaped.
    env.mark_settled(mark=True, terminal_at=None)

    alerts: list[Any] = []
    monkeypatch.setattr(settle_outbox_drain, "ops_alert", lambda *a, **kw: alerts.append((a, kw)))
    orig_get_auth = storage_gcp.SpannerStore.get_gateway_authorization
    exc_cls = Unknown if exc_kind == "unknown" else Cancelled
    injected = {"n": 0}

    def fail_auth_uncertain(self: Any, authorization_id: str) -> Any:
        if authorization_id == env.auth.id and injected["n"] == 0:
            injected["n"] += 1
            raise exc_cls(f"transient rpc {exc_kind} on auth read")
        return orig_get_auth(self, authorization_id)

    # 6. Worker authorization read raises SDK Unknown or Cancelled.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(storage_gcp.SpannerStore, "get_gateway_authorization", fail_auth_uncertain)
        assert settle_outbox_worker._WORKSPACES.enter(claimed.workspace_id, 1)
        try:
            _count, worker_outcome, _amt = settle_outbox_worker._apply_claimed(
                outbox, claimed, (None, None), time.monotonic() + 60.0, None, 0.0, env.cfg.service_surface,
            )
        finally:
            settle_outbox_worker._WORKSPACES.leave(claimed.workspace_id)

    assert injected["n"] == 1
    assert worker_outcome == ApplyOutcome.PARK_TYPED_UNAVAILABLE
    assert alerts == []
    parked = outbox.get(env.auth.id, "settle")
    assert parked is not None
    assert parked.status == "pending"
    assert parked.attempts == 7
    assert parked.lease_owner is None
    assert json.loads(parked.settle_body or "{}")["actual_output_tokens"] == 40
    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (0, 0, 0)

    env.db.settle_outbox[(env.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
    drained = settle_outbox_drain.drain_settle_outbox(10, settings=env.cfg)
    assert drained["outcomes"] == {ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE: 1}
    _assert_recorded_tokens(env, output_tokens=40, expect_done=True)


def test_zero_reap_valid_to_valid_apply_error_releases_superseded_row_at_seven_attempts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 9 must-fix 1: a non-uncertain apply error on a stale 9-token
    candidate after a 40-token refresh must compare frozen inputs in mark and
    release with attempts and last_error unchanged instead of dead-lettering."""
    import time

    from trusted_router.services import settle_outbox_worker
    from trusted_router.services.settle_outbox_apply import ApplyOutcome

    env = _setup_env(monkeypatch, with_trace=True)
    outbox = SpannerSettleOutbox(env.db, _ParamTypes)
    body_nine = env.older_body.model_copy(update={"actual_output_tokens": 9})
    body_forty = env.older_body.model_copy(update={"actual_output_tokens": 40})
    assert outbox.enqueue(_older_outbox_row(env.auth, body_nine, cost=142), initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_INSERTED
    env.db.settle_outbox[(env.auth.id, "settle")].update(
        attempts=7,
        last_error="prior error",
        next_attempt_at="2020-01-01T00:00:00Z",
    )

    [candidate] = outbox.due(limit=10)
    assert outbox.enqueue(_older_outbox_row(env.auth, body_forty, cost=306), initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_REFRESHED
    [claimed] = outbox.claim_candidates([candidate], lease_seconds=300)
    env.mark_settled(mark=True, terminal_at=None)

    alerts: list[Any] = []
    monkeypatch.setattr(settle_outbox_drain, "ops_alert", lambda *a, **kw: alerts.append((a, kw)))
    orig_get_auth = storage_gcp.SpannerStore.get_gateway_authorization
    injected = {"n": 0}

    def fail_auth_runtime(self: Any, authorization_id: str) -> Any:
        if authorization_id == env.auth.id and injected["n"] == 0:
            injected["n"] += 1
            raise RuntimeError("unexpected validation error")
        return orig_get_auth(self, authorization_id)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(storage_gcp.SpannerStore, "get_gateway_authorization", fail_auth_runtime)
        assert settle_outbox_worker._WORKSPACES.enter(claimed.workspace_id, 1)
        try:
            _count, worker_outcome, _amt = settle_outbox_worker._apply_claimed(
                outbox, claimed, (None, None), time.monotonic() + 60.0, None, 0.0, env.cfg.service_surface,
            )
        finally:
            settle_outbox_worker._WORKSPACES.leave(claimed.workspace_id)

    assert injected["n"] == 1
    assert worker_outcome == ApplyOutcome.ERROR
    assert alerts == []
    released = outbox.get(env.auth.id, "settle")
    assert released is not None
    assert released.status == "pending"
    assert released.attempts == 7
    assert released.last_error == "prior error"
    assert released.lease_owner is None
    assert json.loads(released.settle_body or "{}")["actual_output_tokens"] == 40
    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (0, 0, 0)

    drained = settle_outbox_drain.drain_settle_outbox(10, settings=env.cfg)
    assert drained["outcomes"] == {ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE: 1}
    _assert_recorded_tokens(env, output_tokens=40, expect_done=True)


@pytest.mark.parametrize("exc_kind", ["unknown", "cancelled"])
def test_zero_reap_malformed_to_valid_unknown_on_invalid_check_read_parks_at_seven_attempts(
    monkeypatch: pytest.MonkeyPatch,
    exc_kind: str,
) -> None:
    """Malformed advisory candidate at 7 attempts refreshed to valid 40-token
    row, then SDK Unknown or Cancelled on _invalid_or_superseded's read parks
    at 7 attempts without dead-lettering or alerting."""
    import time

    from google.api_core.exceptions import Cancelled, Unknown

    from trusted_router.services import settle_outbox_worker
    from trusted_router.services.settle_outbox_apply import ApplyOutcome

    env = _setup_env(monkeypatch, with_trace=True)
    outbox = SpannerSettleOutbox(env.db, _ParamTypes)
    malformed = SettleOutboxRow(
        authorization_id=env.auth.id,
        intent_kind="settle",
        settle_origin="typed",
        actual_cost_micro=142,
        reservation_id=env.auth.credit_reservation_id,
        selected_endpoint_id=ENDPOINT_ID,
        model_id=MODEL,
        selected_usage_type="Credits",
        settle_body="not-json{",
    )
    assert outbox.enqueue(malformed, initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_INSERTED
    env.db.settle_outbox[(env.auth.id, "settle")].update(
        attempts=7,
        last_error="prior error",
        next_attempt_at="2020-01-01T00:00:00Z",
    )

    [candidate] = outbox.due(limit=10)
    body_forty = env.older_body.model_copy(update={"actual_output_tokens": 40})
    assert outbox.enqueue(_older_outbox_row(env.auth, body_forty, cost=306), initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_REFRESHED
    [claimed] = outbox.claim_candidates([candidate], lease_seconds=300)
    env.mark_settled(mark=True, terminal_at=None)

    alerts: list[Any] = []
    monkeypatch.setattr(settle_outbox_drain, "ops_alert", lambda *a, **kw: alerts.append((a, kw)))
    orig_get = SpannerSettleOutbox.get
    exc_cls = Unknown if exc_kind == "unknown" else Cancelled
    injected = {"n": 0}

    def fail_outbox_get(self: SpannerSettleOutbox, authorization_id: str, intent_kind: str) -> Any:
        if authorization_id == env.auth.id and intent_kind == "settle" and injected["n"] == 0:
            injected["n"] += 1
            raise exc_cls(f"{exc_kind} on _invalid_or_superseded read")
        return orig_get(self, authorization_id, intent_kind)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(SpannerSettleOutbox, "get", fail_outbox_get)
        assert settle_outbox_worker._WORKSPACES.enter(claimed.workspace_id, 1)
        try:
            _count, worker_outcome, _amt = settle_outbox_worker._apply_claimed(
                outbox, claimed, (None, None), time.monotonic() + 60.0, None, 0.0, env.cfg.service_surface,
            )
        finally:
            settle_outbox_worker._WORKSPACES.leave(claimed.workspace_id)

    assert injected["n"] == 1
    assert worker_outcome == ApplyOutcome.PARK_TYPED_UNAVAILABLE
    assert alerts == []
    parked = outbox.get(env.auth.id, "settle")
    assert parked is not None
    assert parked.status == "pending"
    assert parked.attempts == 7
    assert parked.lease_owner is None
    assert json.loads(parked.settle_body or "{}")["actual_output_tokens"] == 40
    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (0, 0, 0)

    env.db.settle_outbox[(env.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
    drained = settle_outbox_drain.drain_settle_outbox(10, settings=env.cfg)
    assert drained["outcomes"] == {ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE: 1}
    _assert_recorded_tokens(env, output_tokens=40, expect_done=True)


@pytest.mark.parametrize(
    "failure_resolution",
    [
        "activity_repair_expired",
        "already_released_free",
        "reservation_missing",
        "invalid_row",
        "error",
        "unknown_outcome",
    ],
)
def test_zero_reap_correction_after_failed_read_before_resolution_releases_without_dead_letter(
    monkeypatch: pytest.MonkeyPatch,
    failure_resolution: str,
) -> None:
    """When a payload-only replacement (9 -> 40 output tokens at constant cost
    306) arrives before any of the six failure-resolution mark calls on a
    7-attempt row, mark compares live frozen inputs and releases the claim as
    pending with attempts and last_error preserved and no alert."""
    from trusted_router.services.settle_outbox_apply import ApplyOutcome, apply_frozen_settle

    env = _setup_env(monkeypatch, with_trace=True)
    outbox = SpannerSettleOutbox(env.db, _ParamTypes)
    body_nine = env.older_body.model_copy(update={"actual_output_tokens": 9})
    body_forty = env.older_body.model_copy(update={"actual_output_tokens": 40})
    assert outbox.enqueue(_older_outbox_row(env.auth, body_nine, cost=306), initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_INSERTED
    if failure_resolution == "activity_repair_expired":
        expired_since = (
            dt.datetime.now(dt.UTC)
            - dt.timedelta(seconds=settle_outbox_drain._ACTIVITY_REPAIR_MAX_AGE_SECONDS + 60)
        ).isoformat().replace("+00:00", "Z")
        prior_error = f"{settle_outbox_drain._ACTIVITY_PARK_NOTE} since={expired_since}"
    else:
        prior_error = "prior error"
    env.db.settle_outbox[(env.auth.id, "settle")].update(
        attempts=7,
        last_error=prior_error,
        next_attempt_at="2020-01-01T00:00:00Z",
    )

    [claimed] = outbox.claim(limit=10, lease_seconds=60)
    env.mark_settled(mark=True, terminal_at=None)
    alerts: list[Any] = []
    monkeypatch.setattr(settle_outbox_drain, "ops_alert", lambda *a, **kw: alerts.append((a, kw)))

    error_note: str | None = None
    apply_error: Exception | None = None
    if failure_resolution == "activity_repair_expired":
        outcome = ApplyOutcome.ACTIVITY_PENDING
    elif failure_resolution == "already_released_free":
        outcome = ApplyOutcome.ALREADY_RELEASED_FREE
    elif failure_resolution == "reservation_missing":
        outcome = ApplyOutcome.RESERVATION_MISSING
    elif failure_resolution == "invalid_row":
        outcome = ApplyOutcome.INVALID_ROW
    elif failure_resolution == "error":
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(
                storage_gcp.SpannerStore,
                "get_gateway_authorization",
                lambda _self, _aid: (_ for _ in ()).throw(RuntimeError("read failure before correction")),
            )
            try:
                apply_frozen_settle(claimed)
                raise AssertionError("expected RuntimeError")
            except RuntimeError as exc:
                outcome = ApplyOutcome.ERROR
                apply_error = exc
                error_note = f"{type(exc).__name__}: {exc}"
    else:
        outcome = "unexpected_custom_outcome"

    # Lease expires and corrected 40-token delivery refreshes at constant cost 306 before resolution.
    env.db.settle_outbox[(env.auth.id, "settle")]["leased_until"] = "2020-01-01T00:00:00Z"
    assert outbox.enqueue(_older_outbox_row(env.auth, body_forty, cost=306), initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_REFRESHED

    settle_outbox_drain._resolve_row(
        outbox, claimed, outcome, error_note=error_note, apply_error=apply_error,
    )

    assert alerts == []
    released = outbox.get(env.auth.id, "settle")
    assert released is not None
    assert released.status == "pending"
    assert released.attempts == 7
    assert released.last_error == prior_error
    assert released.lease_owner is None
    assert json.loads(released.settle_body or "{}")["actual_output_tokens"] == 40
    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (0, 0, 0)

    drained = settle_outbox_drain.drain_settle_outbox(10, settings=env.cfg)
    assert drained["outcomes"] == {ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE: 1}
    _assert_recorded_tokens(env, output_tokens=40, expect_done=True)


@pytest.mark.parametrize("exc_kind", ["unknown", "cancelled"])
def test_zero_reap_seven_attempt_unknown_ack_then_confirm_then_next_pass_auth_read(
    monkeypatch: pytest.MonkeyPatch,
    exc_kind: str,
) -> None:
    """From 7 attempts, commit succeeds with SDK Unknown or Cancelled on
    acknowledgement, on confirmation reread, and on the next pass's initial
    authorization read; row stays pending at 7 attempts with records 1/1/1 and
    no exhausted-retries alert."""
    from google.api_core.exceptions import Cancelled, Unknown

    from trusted_router.services.settle_outbox_apply import ApplyOutcome

    env = _setup_env(monkeypatch, with_trace=True)
    assert call(env.pair, env.body, synchronous=False).status_code == 202
    env.db.settle_outbox[(env.auth.id, "settle")].update(
        attempts=7,
        next_attempt_at="2020-01-01T00:00:00Z",
    )
    env.mark_settled(mark=True, terminal_at=None)
    alerts: list[Any] = []
    monkeypatch.setattr(settle_outbox_drain, "ops_alert", lambda *a, **kw: alerts.append((a, kw)))

    orig_record = storage_gcp.SpannerStore.typed_record_zero_reap_settle
    orig_get_auth = storage_gcp.SpannerStore.get_gateway_authorization
    exc_cls = Unknown if exc_kind == "unknown" else Cancelled
    state = {"rec": 0, "confirm_err": 0, "next_pass_err": 0}

    def commit_then_uncertain(self: Any, authorization_id: str, *args: Any, **kwargs: Any) -> Any:
        if authorization_id == env.auth.id and state["rec"] == 0:
            state["rec"] += 1
            committed = orig_record(self, authorization_id, *args, **kwargs)
            assert committed is not None
            raise exc_cls(f"{exc_kind} on ack")
        return orig_record(self, authorization_id, *args, **kwargs)

    def fail_confirm_then_next_pass(self: Any, authorization_id: str) -> Any:
        if authorization_id == env.auth.id and state["rec"] == 1:
            if state["confirm_err"] == 0:
                state["confirm_err"] += 1
                raise exc_cls(f"{exc_kind} on confirmation reread")
            if state["next_pass_err"] == 0:
                state["next_pass_err"] += 1
                raise exc_cls(f"{exc_kind} on next pass initial auth read")
        return orig_get_auth(self, authorization_id)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(storage_gcp.SpannerStore, "typed_record_zero_reap_settle", commit_then_uncertain)
        patch.setattr(storage_gcp.SpannerStore, "get_gateway_authorization", fail_confirm_then_next_pass)
        first = _drain_async(concurrency=1)
        assert first["outcomes"] == {ApplyOutcome.PARK_TYPED_UNAVAILABLE: 1}
        env.db.settle_outbox[(env.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
        second = _drain_async(concurrency=1)
        assert second["outcomes"] == {ApplyOutcome.PARK_TYPED_UNAVAILABLE: 1}

    assert state == {"rec": 1, "confirm_err": 1, "next_pass_err": 1}
    assert alerts == []
    outbox = SpannerSettleOutbox(env.db, _ParamTypes, async_fence=True)
    parked = outbox.get(env.auth.id, "settle")
    assert parked is not None and parked.status == "pending" and parked.attempts == 7
    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (1, 1, 1)

    env.db.settle_outbox[(env.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
    third = _drain_async(concurrency=1)
    assert third["outcomes"] == {ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE: 1}
    _assert_recorded_tokens(env, output_tokens=40, expect_done=True)


@pytest.mark.parametrize("caller", ["drain_worker", "async_finish"])
@pytest.mark.parametrize("phase", ["after_commit", "before_commit"])
def test_zero_reap_seven_attempt_sdk_cancelled_in_shared_apply(
    monkeypatch: pytest.MonkeyPatch,
    caller: str,
    phase: str,
) -> None:
    """Round 9 should-fix 3 row 2: SDK Cancelled immediately after commit
    confirms the winner (done in drain, 200 refunded on direct async-v1 finish,
    no dead row, no alert); before commit it parks at 7 attempts or answers 503."""
    from google.api_core.exceptions import Cancelled

    from trusted_router.services import async_settle_handler
    from trusted_router.services.settle_outbox_apply import ApplyOutcome

    env = _setup_env(monkeypatch, with_trace=True)
    assert call(env.pair, env.body, synchronous=False).status_code == 202
    env.db.settle_outbox[(env.auth.id, "settle")].update(
        attempts=7,
        next_attempt_at="2020-01-01T00:00:00Z",
    )
    env.mark_settled(mark=True, terminal_at=None)
    alerts: list[Any] = []
    monkeypatch.setattr(settle_outbox_drain, "ops_alert", lambda *a, **kw: alerts.append((a, kw)))

    orig_record = storage_gcp.SpannerStore.typed_record_zero_reap_settle
    injected = {"n": 0}

    def inject_cancelled(self: Any, authorization_id: str, *args: Any, **kwargs: Any) -> Any:
        if authorization_id == env.auth.id and injected["n"] == 0:
            injected["n"] += 1
            if phase == "before_commit":
                raise Cancelled("rpc cancelled before commit")
            committed = orig_record(self, authorization_id, *args, **kwargs)
            assert committed is not None
            raise Cancelled("rpc cancelled right after commit")
        return orig_record(self, authorization_id, *args, **kwargs)

    outbox = SpannerSettleOutbox(env.db, _ParamTypes, async_fence=True)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(storage_gcp.SpannerStore, "typed_record_zero_reap_settle", inject_cancelled)
        if caller == "drain_worker":
            result = _drain_async(concurrency=1)
        elif phase == "after_commit":
            resp = async_settle_handler.finish(row_for(env.pair, env.body), outbox, surface=env.cfg.service_surface)
        else:
            with pytest.raises(HTTPException) as caught:
                async_settle_handler.finish(row_for(env.pair, env.body), outbox, surface=env.cfg.service_surface)

    assert injected["n"] == 1
    assert alerts == []
    intent = outbox.get(env.auth.id, "settle")
    assert intent is not None
    if phase == "after_commit":
        if caller == "drain_worker":
            assert result["outcomes"] == {ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE: 1}
        else:
            assert resp.status_code == 200
            view = json.loads(resp.body)["data"]["trusted_router_settlement"]
            assert view["settlement_status"] == "refunded" and view["cost_microdollars"] == 0
        assert intent.status == "done"
        _assert_recorded_tokens(env, output_tokens=40, expect_done=True)
    else:
        if caller == "drain_worker":
            assert result["outcomes"] == {ApplyOutcome.PARK_TYPED_UNAVAILABLE: 1}
        else:
            assert caught.value.status_code == 503
        assert intent.status == "pending"
        assert intent.attempts == 7
        assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (0, 0, 0)


@pytest.mark.parametrize("exc_kind", ["unknown", "cancelled"])
def test_zero_reap_direct_async_finish_maps_uncertain_reads_to_503(
    monkeypatch: pytest.MonkeyPatch,
    exc_kind: str,
) -> None:
    """Round 9 step 1: direct async_settle_handler.finish maps uncertain store
    errors on outbox reads to HTTP 503 instead of propagating raw SDK errors."""
    from google.api_core.exceptions import Cancelled, Unknown

    from trusted_router.services import async_settle_handler

    env = _setup_env(monkeypatch, with_trace=True)
    assert call(env.pair, env.body, synchronous=False).status_code == 202
    env.mark_settled(mark=True, terminal_at=None)
    outbox = SpannerSettleOutbox(env.db, _ParamTypes, async_fence=True)
    exc_cls = Unknown if exc_kind == "unknown" else Cancelled
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            SpannerSettleOutbox,
            "get",
            lambda _self, _aid, _kind: (_ for _ in ()).throw(exc_cls("outbox read failed")),
        )
        with pytest.raises(HTTPException) as caught:
            async_settle_handler.finish(row_for(env.pair, env.body), outbox, surface=env.cfg.service_surface)
    assert caught.value.status_code == 503


# -- Round 9 step 2: auto-refill preservation on faulted/reconciled leased ---


def test_zero_reap_three_faulted_leased_deliveries_then_dedicated_drain_preserves_refill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 9 should-fix 2 ordering 1: three faulted post-enqueue reads on a
    payment-owning combined gateway all answer 503 while preserving one
    authorization-id refill note; a separate paymentless dedicated drain then
    settles for 306 and the successful replay answers already_settled."""
    from trusted_router.services import refill_followups
    from trusted_router.services.settle_outbox_apply import ApplyOutcome

    env = _setup_env(monkeypatch, with_trace=True)
    owner_follow_ups = refill_followups.RefillFollowUps()
    owner_follow_ups.enable()
    monkeypatch.setattr(refill_followups, "FOLLOW_UPS", owner_follow_ups)

    orig_enqueue = SpannerSettleOutbox.enqueue
    orig_get_auth = storage_gcp.SpannerStore.get_gateway_authorization
    state = {"enqueued": 0, "faulted": 0}

    def track_enqueue(self: SpannerSettleOutbox, row: SettleOutboxRow, *args: Any, **kwargs: Any) -> str:
        res = orig_enqueue(self, row, *args, **kwargs)
        if row.authorization_id == env.auth.id:
            state["enqueued"] += 1
        return res

    def fault_after_enqueue(self: Any, authorization_id: str) -> Any:
        if authorization_id == env.auth.id and state["enqueued"] > state["faulted"]:
            state["faulted"] += 1
            raise DeadlineExceeded("post-enqueue read failed")
        return orig_get_auth(self, authorization_id)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(SpannerSettleOutbox, "enqueue", track_enqueue)
        patch.setattr(storage_gcp.SpannerStore, "get_gateway_authorization", fault_after_enqueue)
        for _ in range(3):
            with pytest.raises(HTTPException) as caught:
                gateway._settle_gateway_authorization(env.older_body, success=True, settings=env.cfg)
            assert caught.value.status_code == 503
            assert (caught.value.headers or {}).get("Retry-After") == "1"

    assert state == {"enqueued": 3, "faulted": 3}
    assert list(owner_follow_ups._work["ws-v1"].unbooked) == [env.auth.id]

    # Separate dedicated drain worker owns no payments (its FOLLOW_UPS is disabled).
    worker_follow_ups = refill_followups.RefillFollowUps()
    drain_cfg = env.cfg.model_copy(update={"service_surface": "settle-drain", "settle_outbox_fast_drain_enabled": False})
    env.db.settle_outbox[(env.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(refill_followups, "FOLLOW_UPS", worker_follow_ups)
        drained = settle_outbox_drain.drain_settle_outbox(10, settings=drain_cfg)
    assert drained["outcomes"] == {ApplyOutcome.SETTLED_NOW: 1}
    assert worker_follow_ups.pending() == 0

    # Successful replay on the combined gateway answers already_finalized at 306.
    replay = gateway._settle_gateway_authorization(env.older_body, success=True, settings=env.cfg)["data"]
    assert replay["already_settled"] is True
    assert replay["disposition"] == "already_finalized"
    assert replay["cost_microdollars"] == 306
    assert list(owner_follow_ups._work["ws-v1"].unbooked) == [env.auth.id]
    stored = env.store.get_gateway_authorization(env.auth.id)
    assert stored is not None and stored.settled and stored.finalized_cost_microdollars == 306
    assert stored.zero_reap_at is None
    env.fleet.answers["/v1/disposition"] = (
        200,
        {"Status": "settled", "Outcome": "settled", "Cost": 306, "CostKnown": True},
    )
    assert refill_followups.booking_evidence(stored, env.cfg) == refill_followups.BOOKED


def test_zero_reap_enq_leased_worker_completes_positive_settle_before_reread_preserves_refill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 9 should-fix 2 ordering 2: when an ENQ_LEASED worker completes an
    ordinary positive-cost settle before the gateway's post-enqueue reread
    succeeds, the payment-owning gateway still records the refill note."""
    from trusted_router.services import refill_followups
    from trusted_router.services.settle_outbox_apply import ApplyOutcome

    env = _setup_env(monkeypatch, with_trace=True)
    outbox = SpannerSettleOutbox(env.db, _ParamTypes)
    assert outbox.enqueue(_older_outbox_row(env.auth, env.older_body, cost=306), initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_INSERTED
    env.db.settle_outbox[(env.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
    [claimed] = outbox.claim(limit=10, lease_seconds=300)
    assert claimed.lease_owner is not None

    owner_follow_ups = refill_followups.RefillFollowUps()
    owner_follow_ups.enable()
    monkeypatch.setattr(refill_followups, "FOLLOW_UPS", owner_follow_ups)

    orig_enqueue = SpannerSettleOutbox.enqueue
    seen_enq: list[str] = []

    def settle_after_enq_leased(self: SpannerSettleOutbox, row: SettleOutboxRow, *args: Any, **kwargs: Any) -> str:
        res = orig_enqueue(self, row, *args, **kwargs)
        if row.authorization_id == env.auth.id:
            seen_enq.append(res)
            # Paymentless dedicated worker completes the ordinary positive-cost settle before reread.
            worker_follow_ups = refill_followups.RefillFollowUps()
            with pytest.MonkeyPatch.context() as inner:
                inner.setattr(refill_followups, "FOLLOW_UPS", worker_follow_ups)
                outcome = settle_outbox_drain.apply_frozen_settle(claimed)
                assert outcome == ApplyOutcome.SETTLED_NOW
                settle_outbox_drain._resolve_row(outbox, claimed, outcome, error_note=None)
            assert worker_follow_ups.pending() == 0
        return res

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(SpannerSettleOutbox, "enqueue", settle_after_enq_leased)
        data = gateway._settle_gateway_authorization(env.older_body, success=True, settings=env.cfg)["data"]

    assert seen_enq == [storage_gcp_settle_outbox.ENQ_LEASED]
    assert data["already_settled"] is True
    assert data["disposition"] == "already_finalized"
    assert data["cost_microdollars"] == 306
    assert list(owner_follow_ups._work["ws-v1"].unbooked) == [env.auth.id]


# -- Round 9 step 3: mark_intent always reads settle and rejects non-settle --


def test_zero_reap_mark_intent_refund_rejected_and_drain_records_40(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 9 should-fix 4: typed_record_zero_reap_settle rejects
    mark_intent='refund' instead of bypassing the pending 40-token settle
    intent, so nothing is written at 9 tokens and the drain records 40."""
    from trusted_router.services.settle_outbox_apply import ApplyOutcome

    env = _setup_env(monkeypatch, with_trace=True)
    outbox = SpannerSettleOutbox(env.db, _ParamTypes)
    body_forty = env.older_body.model_copy(update={"actual_output_tokens": 40})
    assert outbox.enqueue(_older_outbox_row(env.auth, body_forty, cost=306), initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_INSERTED
    env.db.settle_outbox[(env.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
    env.mark_settled(mark=True, terminal_at=None)

    gen_nine = dataclasses.replace(env.sample_generation(), tokens_completion=9)
    with pytest.raises(ValueError, match="settle"):
        env.store.typed_record_zero_reap_settle(
            env.auth.id,
            generation=gen_nine,
            mark_intent="refund",
            now=FIXED_NOW,
        )

    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (0, 0, 0)
    stored = env.store.get_gateway_authorization(env.auth.id)
    assert stored is not None and stored.finalized_generation_id is None
    intent = outbox.get(env.auth.id, "settle")
    assert intent is not None and intent.status == "pending"

    drained = settle_outbox_drain.drain_settle_outbox(10, settings=env.cfg)
    assert drained["outcomes"] == {ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE: 1}
    _assert_recorded_tokens(env, output_tokens=40, expect_done=True)


# -- Round 9 step 4: additional planted-change regressions (fake) ------------


def test_zero_reap_mark_transactional_comparison_detects_body_only_correction_at_same_cost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 9 should-fix 5 (additional planted change 1): correcting a
    malformed settle_body after validation without changing cost or other
    columns must still be detected inside mark's transaction and released."""
    from trusted_router.services.settle_outbox_apply import ApplyOutcome, apply_frozen_settle

    env = _setup_env(monkeypatch, with_trace=True)
    outbox = SpannerSettleOutbox(env.db, _ParamTypes)
    malformed = SettleOutboxRow(
        authorization_id=env.auth.id,
        intent_kind="settle",
        settle_origin="typed",
        actual_cost_micro=306,
        reservation_id=env.auth.credit_reservation_id,
        selected_endpoint_id=ENDPOINT_ID,
        model_id=MODEL,
        selected_usage_type="Credits",
        settle_body="not-json{",
    )
    assert outbox.enqueue(malformed, initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_INSERTED
    env.db.settle_outbox[(env.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"

    [claimed] = outbox.claim(limit=10, lease_seconds=60)
    env.mark_settled(mark=True, terminal_at=None)
    outcome = apply_frozen_settle(claimed)
    assert outcome == ApplyOutcome.INVALID_ROW

    # Expire lease and refresh ONLY settle_body (identical cost 306 and metadata).
    env.db.settle_outbox[(env.auth.id, "settle")]["leased_until"] = "2020-01-01T00:00:00Z"
    body_forty = env.older_body.model_copy(update={"actual_output_tokens": 40})
    assert (
        outbox.enqueue(_older_outbox_row(env.auth, body_forty, cost=306), initial_delay_seconds=0)
        == storage_gcp_settle_outbox.ENQ_REFRESHED
    )

    settle_outbox_drain._resolve_row(outbox, claimed, outcome, error_note=None)
    released = outbox.get(env.auth.id, "settle")
    assert released is not None
    assert released.status == "pending"
    assert released.lease_owner is None
    assert json.loads(released.settle_body or "{}")["actual_output_tokens"] == 40
    drained = settle_outbox_drain.drain_settle_outbox(10, settings=env.cfg)
    assert drained["outcomes"] == {ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE: 1}
    _assert_recorded_tokens(env, output_tokens=40, expect_done=True)


def test_zero_reap_mark_superseded_release_preserves_seven_attempts_and_last_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 9 should-fix 5 (additional planted change 2): releasing a
    superseded claim from 7 attempts with an existing last_error must preserve
    both attempts=7 and last_error unchanged rather than resetting to 0."""
    from trusted_router.services.settle_outbox_apply import ApplyOutcome, apply_frozen_settle

    env = _setup_env(monkeypatch, with_trace=True)
    outbox = SpannerSettleOutbox(env.db, _ParamTypes)
    malformed = SettleOutboxRow(
        authorization_id=env.auth.id,
        intent_kind="settle",
        settle_origin="typed",
        actual_cost_micro=142,
        reservation_id=env.auth.credit_reservation_id,
        selected_endpoint_id=ENDPOINT_ID,
        model_id=MODEL,
        selected_usage_type="Credits",
        settle_body="not-json{",
    )
    assert outbox.enqueue(malformed, initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_INSERTED
    env.db.settle_outbox[(env.auth.id, "settle")].update(
        attempts=7,
        last_error="existing error note",
        next_attempt_at="2020-01-01T00:00:00Z",
    )

    [claimed] = outbox.claim(limit=10, lease_seconds=60)
    env.mark_settled(mark=True, terminal_at=None)
    outcome = apply_frozen_settle(claimed)
    assert outcome == ApplyOutcome.INVALID_ROW

    env.db.settle_outbox[(env.auth.id, "settle")]["leased_until"] = "2020-01-01T00:00:00Z"
    body_forty = env.older_body.model_copy(update={"actual_output_tokens": 40})
    assert (
        outbox.enqueue(_older_outbox_row(env.auth, body_forty, cost=306), initial_delay_seconds=0)
        == storage_gcp_settle_outbox.ENQ_REFRESHED
    )

    settle_outbox_drain._resolve_row(outbox, claimed, outcome, error_note=None)
    released = outbox.get(env.auth.id, "settle")
    assert released is not None
    assert released.status == "pending"
    assert released.attempts == 7
    assert released.last_error == "existing error note"
    assert released.lease_owner is None


@pytest.mark.parametrize("exc_kind", ["unknown", "cancelled"])
def test_zero_reap_outer_handle_maps_unknown_on_sync_duplicate_lookup_to_503(
    monkeypatch: pytest.MonkeyPatch,
    exc_kind: str,
) -> None:
    """SDK Unknown or Cancelled raised on the synchronous duplicate lookup
    inside async_settle_handler.handle must answer HTTP 503 instead of
    escaping raw."""
    from google.api_core.exceptions import Cancelled, Unknown

    env = _setup_env(monkeypatch, with_trace=True)
    exc_cls = Unknown if exc_kind == "unknown" else Cancelled
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            SpannerSettleOutbox,
            "get",
            lambda _self, _aid, _kind: (_ for _ in ()).throw(exc_cls(f"sync dup lookup {exc_kind}")),
        )
        with pytest.raises(HTTPException) as caught:
            call(env.pair, env.body, synchronous=True)
    assert caught.value.status_code == 503


def test_zero_reap_enq_leased_unmarked_settled_winner_returns_already_finalized_not_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 9 should-fix 5 (additional planted change 4): when an ordinary
    unmarked positive-cost settlement completes between ENQ_LEASED enqueue and
    post-enqueue reread, the gateway returns already_finalized (not pending)."""
    from trusted_router.services.settle_outbox_apply import ApplyOutcome

    env = _setup_env(monkeypatch, with_trace=True)
    outbox = SpannerSettleOutbox(env.db, _ParamTypes)
    assert outbox.enqueue(_older_outbox_row(env.auth, env.older_body, cost=306), initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_INSERTED
    env.db.settle_outbox[(env.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
    [claimed] = outbox.claim(limit=10, lease_seconds=300)

    orig_enqueue = SpannerSettleOutbox.enqueue
    seen_enq: list[str] = []

    def complete_between_enqueue_and_reread(
        self: SpannerSettleOutbox, row: SettleOutboxRow, *args: Any, **kwargs: Any,
    ) -> str:
        res = orig_enqueue(self, row, *args, **kwargs)
        if row.authorization_id == env.auth.id:
            seen_enq.append(res)
            outcome = settle_outbox_drain.apply_frozen_settle(claimed)
            assert outcome == ApplyOutcome.SETTLED_NOW
            settle_outbox_drain._resolve_row(outbox, claimed, outcome, error_note=None)
        return res

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(SpannerSettleOutbox, "enqueue", complete_between_enqueue_and_reread)
        data = gateway._settle_gateway_authorization(env.older_body, success=True, settings=env.cfg)["data"]

    assert seen_enq == [storage_gcp_settle_outbox.ENQ_LEASED]
    assert data["already_settled"] is True
    assert data["disposition"] == "already_finalized"
    assert data["cost_microdollars"] == 306
    stored = env.store.get_gateway_authorization(env.auth.id)
    assert stored is not None and stored.settled and stored.zero_reap_at is None


@pytest.mark.parametrize("failure_mode", ["unknown", "cancelled", "missing_benchmark_capability"])
def test_zero_reap_persistent_typed_parking_writes_plain_note_without_per_row_alert_and_recovers(
    monkeypatch: pytest.MonkeyPatch,
    failure_mode: str,
) -> None:
    """Continued typed parking on an old row keeps the plain park note with no
    per-row marker or alert, leaves attempts unchanged, and records 1/1/1 on
    recovery."""
    from google.api_core.exceptions import Cancelled, Unknown

    from trusted_router.services.settle_outbox_apply import ApplyOutcome

    env = _setup_env(monkeypatch, with_trace=True)
    assert call(env.pair, env.body, synchronous=False).status_code == 202
    created_at = (
        dt.datetime.now(dt.UTC) - dt.timedelta(seconds=360)
    ).isoformat().replace("+00:00", "Z")
    env.db.settle_outbox[(env.auth.id, "settle")].update(
        attempts=7,
        created_at=created_at,
        next_attempt_at="2020-01-01T00:00:00Z",
    )
    env.mark_settled(mark=True, terminal_at=None)
    alerts: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    monkeypatch.setattr(settle_outbox_drain, "ops_alert", lambda *a, **kw: alerts.append((a, kw)))

    orig_get_auth = storage_gcp.SpannerStore.get_gateway_authorization
    orig_bench = env.store.generation_store._analytics_outbox
    fault_active = {"on": True}

    def fault_auth_read(self: Any, authorization_id: str) -> Any:
        if authorization_id == env.auth.id and fault_active["on"]:
            if failure_mode == "unknown":
                raise Unknown("persistent rpc unknown")
            if failure_mode == "cancelled":
                raise Cancelled("persistent rpc cancelled")
        return orig_get_auth(self, authorization_id)

    with pytest.MonkeyPatch.context() as patch:
        if failure_mode in {"unknown", "cancelled"}:
            patch.setattr(storage_gcp.SpannerStore, "get_gateway_authorization", fault_auth_read)
        else:
            env.store.generation_store._analytics_outbox = None
        for _ in range(5):
            env.db.settle_outbox[(env.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
            res = _drain_async(concurrency=1)
            assert res["outcomes"] == {ApplyOutcome.PARK_TYPED_UNAVAILABLE: 1}
        fault_active["on"] = False
        env.store.generation_store._analytics_outbox = orig_bench

    assert alerts == []
    outbox = SpannerSettleOutbox(env.db, _ParamTypes, async_fence=True)
    parked = outbox.get(env.auth.id, "settle")
    assert parked is not None and parked.status == "pending" and parked.attempts == 7
    assert parked.last_error == "typed store unavailable"
    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (0, 0, 0)

    env.db.settle_outbox[(env.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
    recovered = _drain_async(concurrency=1)
    assert recovered["outcomes"] == {ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE: 1}
    assert alerts == []
    _assert_recorded_tokens(env, output_tokens=40, expect_done=True)


def test_zero_reap_parked_row_emits_overdue_counter_and_stops_after_recovery(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A zero-reap row parked past 60 s emits the overdue counter line on
    winning health publications with a complete record and intended age, stops
    emitting once recovered, and emits again if a row becomes overdue."""
    import logging

    from google.api_core.exceptions import Unknown

    from trusted_router import storage_gcp_async_admission as admission
    from trusted_router.services.settle_outbox_apply import ApplyOutcome

    env = _setup_env(monkeypatch, with_trace=True)
    assert call(env.pair, env.body, synchronous=False).status_code == 202
    frozen_now = dt.datetime.fromtimestamp(ASYNC_NOW, dt.UTC)
    created_at = (frozen_now - dt.timedelta(seconds=125)).isoformat().replace("+00:00", "Z")
    env.db.settle_outbox[(env.auth.id, "settle")].update(
        attempts=7,
        created_at=created_at,
        next_attempt_at="2020-01-01T00:00:00Z",
    )
    env.mark_settled(mark=True, terminal_at=None)

    orig_get_auth = storage_gcp.SpannerStore.get_gateway_authorization
    fault_active = {"on": True}

    def fault_auth_read(self: Any, authorization_id: str) -> Any:
        if authorization_id == env.auth.id and fault_active["on"]:
            raise Unknown("persistent rpc unknown")
        return orig_get_auth(self, authorization_id)

    def overdue_messages() -> list[str]:
        return [
            record.getMessage()
            for record in caplog.records
            if record.name == "trusted_router.storage_gcp_async_admission"
            and getattr(record, "metric", None) == admission.UNRESOLVED_OVERDUE_METRIC
        ]

    with pytest.MonkeyPatch.context() as patch, caplog.at_level(logging.WARNING):
        patch.setattr(storage_gcp.SpannerStore, "get_gateway_authorization", fault_auth_read)
        seen_per_publish: list[list[str]] = []
        for _step in range(3):
            env.db.settle_outbox[(env.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
            assert _drain_async(concurrency=1)["outcomes"] == {ApplyOutcome.PARK_TYPED_UNAVAILABLE: 1}
            caplog.clear()
            published = admission.publish_health(env.db)
            assert published["complete"] is True
            assert published["oldest_unresolved_age_seconds"] == pytest.approx(125.0)
            seen_per_publish.append(overdue_messages())
        fault_active["on"] = False

    expected_line = f"metric={admission.UNRESOLVED_OVERDUE_METRIC} oldest_seconds=125 backlog=1"
    assert seen_per_publish == [[expected_line], [expected_line], [expected_line]]
    for batch in seen_per_publish:
        for msg in batch:
            assert env.auth.id not in msg
            assert env.auth.workspace_id not in msg

    caplog.clear()
    env.db.settle_outbox[(env.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
    assert _drain_async(concurrency=1)["outcomes"] == {ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE: 1}
    _assert_recorded_tokens(env, output_tokens=40, expect_done=True)
    with caplog.at_level(logging.WARNING):
        recovered = admission.publish_health(env.db)
    assert recovered["complete"] is True
    assert recovered["backlog_count"] == 0
    assert overdue_messages() == []

    # Re-introduce a parked row past 60 s: emits overdue line again.
    env.db.settle_outbox[(env.auth.id, "settle")].update(
        status="pending",
        created_at=created_at,
        last_error="typed store unavailable",
    )
    with caplog.at_level(logging.WARNING):
        reopened = admission.publish_health(env.db)
    assert reopened["complete"] is True
    assert reopened["oldest_unresolved_age_seconds"] == pytest.approx(125.0)
    assert overdue_messages() == [f"metric={admission.UNRESOLVED_OVERDUE_METRIC} oldest_seconds=125 backlog=1"]


@pytest.mark.parametrize("exc_kind", ["unknown", "cancelled"])
@pytest.mark.parametrize(
    "boundary",
    [
        "typed_finalize",
        "typed_reservation_lookup",
        "typed_outbox_lookup",
        "leased_finalize",
        "leased_race_reconcile",
    ],
)
def test_ordinary_typed_and_leased_boundaries_park_on_uncertain_sdk_errors(
    monkeypatch: pytest.MonkeyPatch,
    exc_kind: str,
    boundary: str,
) -> None:
    """SDK Unknown and Cancelled at every ordinary typed and leased store
    boundary return PARK_TYPED_UNAVAILABLE and keep a 7-attempt row pending
    through worker resolution with no alert."""
    import time

    from google.api_core.exceptions import Cancelled, Unknown

    from trusted_router.services.settle_outbox_apply import ApplyOutcome, apply_frozen_settle

    exc_cls = Unknown if exc_kind == "unknown" else Cancelled
    env = _setup_env(monkeypatch, with_trace=True)
    if boundary.startswith("typed_"):
        # Re-prepare an ordinary non-leased typed authorization with real credit and reservation rows.
        body, auth, _key = prepare(env.pair, case=CATALOG_CASE, authorize=None)
        assert auth.fastpath_envelope is None and auth.credit_reservation_id is not None
        assert call(env.pair, body, synchronous=False).status_code == 202
        target_auth = auth
        if boundary in {"typed_reservation_lookup", "typed_outbox_lookup"}:
            env.db.reservations[auth.credit_reservation_id].update(
                settled=True, actual_micro=306, settled_usage_type="Credits",
            )
    else:
        assert call(env.pair, env.body, synchronous=False).status_code == 202
        target_auth = env.auth

    outbox = SpannerSettleOutbox(env.db, _ParamTypes, async_fence=True)
    env.db.settle_outbox[(target_auth.id, "settle")].update(
        attempts=7,
        next_attempt_at="2020-01-01T00:00:00Z",
    )
    alerts: list[Any] = []
    monkeypatch.setattr(settle_outbox_drain, "ops_alert", lambda *a, **kw: alerts.append((a, kw)))
    cands = [r for r in outbox.due(limit=100) if r.authorization_id == target_auth.id]
    [claimed] = outbox.claim_candidates(cands, lease_seconds=300)

    orig_get_auth = storage_gcp.SpannerStore.get_gateway_authorization
    orig_get_outbox = SpannerSettleOutbox.get
    reread_calls = {"n": 0}

    def fail_on_race_reread(self: Any, authorization_id: str) -> Any:
        if authorization_id == target_auth.id:
            reread_calls["n"] += 1
            if reread_calls["n"] >= 2:
                raise exc_cls(f"{exc_kind} on leased race reconcile")
        return orig_get_auth(self, authorization_id)

    def fail_async_outbox_lookup(self: SpannerSettleOutbox, authorization_id: str, intent_kind: str) -> Any:
        if authorization_id == target_auth.id and intent_kind == "settle":
            raise exc_cls(f"{exc_kind} on typed outbox lookup")
        return orig_get_outbox(self, authorization_id, intent_kind)

    with pytest.MonkeyPatch.context() as patch:
        if boundary == "typed_finalize":
            patch.setattr(
                storage_gcp.SpannerStore,
                "typed_finalize_gateway",
                lambda _self, *a, **kw: (_ for _ in ()).throw(exc_cls(f"{exc_kind} on typed finalize")),
            )
        elif boundary == "typed_reservation_lookup":
            patch.setattr(
                storage_gcp.SpannerStore,
                "read_typed_reservation",
                lambda _self, _rid: (_ for _ in ()).throw(exc_cls(f"{exc_kind} on reservation lookup")),
            )
        elif boundary == "typed_outbox_lookup":
            patch.setattr(SpannerSettleOutbox, "get", fail_async_outbox_lookup)
        elif boundary == "leased_finalize":
            patch.setattr(
                storage_gcp.SpannerStore,
                "typed_finalize_leased_result",
                lambda _self, *a, **kw: (_ for _ in ()).throw(exc_cls(f"{exc_kind} on leased finalize")),
            )
        else:
            patch.setattr(
                storage_gcp.SpannerStore,
                "typed_finalize_leased_result",
                lambda _self, *a, **kw: None,
            )
            patch.setattr(storage_gcp.SpannerStore, "get_gateway_authorization", fail_on_race_reread)

        assert apply_frozen_settle(claimed) == ApplyOutcome.PARK_TYPED_UNAVAILABLE
        reread_calls["n"] = 0
        assert settle_outbox_worker._WORKSPACES.enter(claimed.workspace_id, 1)
        try:
            _count, worker_outcome, _amt = settle_outbox_worker._apply_claimed(
                outbox, claimed, (None, None), time.monotonic() + 60.0, None, 0.0, env.cfg.service_surface,
            )
        finally:
            settle_outbox_worker._WORKSPACES.leave(claimed.workspace_id)

    assert worker_outcome == ApplyOutcome.PARK_TYPED_UNAVAILABLE
    assert alerts == []
    parked = outbox.get(target_auth.id, "settle")
    assert parked is not None and parked.status == "pending" and parked.attempts == 7 and parked.lease_owner is None


@pytest.mark.parametrize("exc_kind", ["unknown", "cancelled"])
def test_legacy_apply_maps_uncertain_sdk_errors_to_error(
    monkeypatch: pytest.MonkeyPatch,
    exc_kind: str,
) -> None:
    """Legacy outbox rows return ApplyOutcome.ERROR directly on SDK Unknown and
    Cancelled rather than letting the raw SDK exception escape apply."""
    from google.api_core.exceptions import Cancelled, Unknown

    from trusted_router.services.settle_outbox_apply import ApplyOutcome, apply_frozen_settle

    exc_cls = Unknown if exc_kind == "unknown" else Cancelled
    env = _setup_env(monkeypatch, with_trace=True)
    legacy_row = dataclasses.replace(_older_outbox_row(env.auth, env.older_body, cost=306), settle_origin="legacy")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            storage_gcp.SpannerStore,
            "finalize_gateway_authorization",
            lambda _self, *a, **kw: (_ for _ in ()).throw(exc_cls(f"legacy {exc_kind}")),
        )
        assert apply_frozen_settle(legacy_row) == ApplyOutcome.ERROR


def test_zero_priced_delivery_on_enq_leased_uses_positive_winner_cost_for_refill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When a zero-priced delivery meets an already claimed 306-microdollar
    settle on ENQ_LEASED and the worker completes before the post-enqueue
    reread, the gateway records a refill note using the winner's 306 cost."""
    from trusted_router.services import refill_followups
    from trusted_router.services.settle_outbox_apply import ApplyOutcome

    env = _setup_env(monkeypatch, with_trace=True)
    outbox = SpannerSettleOutbox(env.db, _ParamTypes)
    assert outbox.enqueue(_older_outbox_row(env.auth, env.older_body, cost=306), initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_INSERTED
    env.db.settle_outbox[(env.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
    [claimed] = outbox.claim(limit=10, lease_seconds=300)

    owner_follow_ups = refill_followups.RefillFollowUps()
    owner_follow_ups.enable()
    monkeypatch.setattr(refill_followups, "FOLLOW_UPS", owner_follow_ups)

    zero_body = env.older_body.model_copy(
        update={
            "actual_input_tokens": 0,
            "actual_output_tokens": 0,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
            "reasoning_tokens": 0,
        }
    )
    orig_enqueue = SpannerSettleOutbox.enqueue
    seen_enq: list[str] = []
    seen_candidate_cost: list[int] = []

    def settle_after_enq_leased(self: SpannerSettleOutbox, row: SettleOutboxRow, *args: Any, **kwargs: Any) -> str:
        res = orig_enqueue(self, row, *args, **kwargs)
        if row.authorization_id == env.auth.id:
            seen_enq.append(res)
            seen_candidate_cost.append(int(row.actual_cost_micro))
            worker_follow_ups = refill_followups.RefillFollowUps()
            with pytest.MonkeyPatch.context() as inner:
                inner.setattr(refill_followups, "FOLLOW_UPS", worker_follow_ups)
                outcome = settle_outbox_drain.apply_frozen_settle(claimed)
                assert outcome == ApplyOutcome.SETTLED_NOW
                settle_outbox_drain._resolve_row(outbox, claimed, outcome, error_note=None)
            assert worker_follow_ups.pending() == 0
        return res

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(SpannerSettleOutbox, "enqueue", settle_after_enq_leased)
        data = gateway._settle_gateway_authorization(zero_body, success=True, settings=env.cfg)["data"]

    assert seen_enq == [storage_gcp_settle_outbox.ENQ_LEASED]
    assert seen_candidate_cost == [0]
    assert data["already_settled"] is True
    assert data["disposition"] == "already_finalized"
    assert data["cost_microdollars"] == 306
    assert list(owner_follow_ups._work["ws-v1"].unbooked) == [env.auth.id]


def test_worker_completes_before_enqueue_terminal_preserves_refill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When a paymentless worker completes an ordinary positive-cost settle
    before the gateway's enqueue executes (so enqueue returns
    ENQ_EXISTS_TERMINAL), the gateway still records the refill note."""
    from trusted_router.services import refill_followups
    from trusted_router.services.settle_outbox_apply import ApplyOutcome

    env = _setup_env(monkeypatch, with_trace=True)
    outbox = SpannerSettleOutbox(env.db, _ParamTypes)
    assert outbox.enqueue(_older_outbox_row(env.auth, env.older_body, cost=306), initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_INSERTED
    env.db.settle_outbox[(env.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
    [claimed] = outbox.claim(limit=10, lease_seconds=300)

    owner_follow_ups = refill_followups.RefillFollowUps()
    owner_follow_ups.enable()
    monkeypatch.setattr(refill_followups, "FOLLOW_UPS", owner_follow_ups)

    orig_enqueue = SpannerSettleOutbox.enqueue
    seen_enq: list[str] = []

    def complete_before_enqueue(self: SpannerSettleOutbox, row: SettleOutboxRow, *args: Any, **kwargs: Any) -> str:
        if row.authorization_id == env.auth.id:
            worker_follow_ups = refill_followups.RefillFollowUps()
            with pytest.MonkeyPatch.context() as inner:
                inner.setattr(refill_followups, "FOLLOW_UPS", worker_follow_ups)
                outcome = settle_outbox_drain.apply_frozen_settle(claimed)
                assert outcome == ApplyOutcome.SETTLED_NOW
                settle_outbox_drain._resolve_row(outbox, claimed, outcome, error_note=None)
            assert worker_follow_ups.pending() == 0
        res = orig_enqueue(self, row, *args, **kwargs)
        if row.authorization_id == env.auth.id:
            seen_enq.append(res)
        return res

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(SpannerSettleOutbox, "enqueue", complete_before_enqueue)
        data = gateway._settle_gateway_authorization(env.older_body, success=True, settings=env.cfg)["data"]

    assert seen_enq == [storage_gcp_settle_outbox.ENQ_EXISTS_TERMINAL]
    assert data["already_settled"] is True
    assert data["disposition"] == "already_finalized"
    assert data["cost_microdollars"] == 306
    assert list(owner_follow_ups._work["ws-v1"].unbooked) == [env.auth.id]


@pytest.mark.parametrize("missing_capability", ["generation_records", "activity_outbox"])
def test_zero_reap_invalid_mark_intent_raises_value_error_before_capability_check(
    monkeypatch: pytest.MonkeyPatch,
    missing_capability: str,
) -> None:
    """Invalid mark_intent raises ValueError unconditionally even when the store
    lacks zero-reap recording capability (rather than raising StoreUnavailable)."""
    env = _setup_env(monkeypatch, with_trace=True)
    if missing_capability == "generation_records":
        env.store._generation_records_enabled = False
    else:
        env.store._operational_analytics_outbox = None

    with pytest.raises(ValueError, match="settle"):
        env.store.typed_record_zero_reap_settle(
            env.auth.id,
            generation=env.sample_generation(),
            mark_intent="refund",
            now=FIXED_NOW,
        )


def _frozen_intent_input_ast_fields() -> tuple[str, ...]:
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(storage_gcp_settle_outbox.frozen_intent_inputs))
    fn = tree.body[0]
    assert isinstance(fn, ast.FunctionDef)
    ret = next(node for node in fn.body if isinstance(node, ast.Return))
    assert isinstance(ret.value, ast.Tuple)
    names: list[str] = []
    for elt in ret.value.elts:
        if isinstance(elt, ast.Call) and len(elt.args) == 1:
            elt = elt.args[0]
        assert isinstance(elt, ast.Attribute), ast.dump(elt)
        names.append(elt.attr)
    return tuple(names)


def test_frozen_intent_inputs_matches_parameterized_fields() -> None:
    import ast
    from pathlib import Path

    assert _frozen_intent_input_ast_fields() == FROZEN_INTENT_INPUT_FIELDS
    assert all(field in FROZEN_INTENT_INPUT_FIELDS for field, _bad in FROZEN_INTENT_INVALID_INPUTS)
    native_path = Path(__file__).parent / "conformance" / "test_zero_reap_settle_native.py"
    native_tree = ast.parse(native_path.read_text(encoding="utf-8"))
    imported = {
        alias.name
        for node in ast.walk(native_tree)
        if isinstance(node, ast.ImportFrom) and node.module == "tests.zero_reap_read_trace"
        for alias in node.names
    }
    assert {"FROZEN_INTENT_INPUT_FIELDS", "FROZEN_INTENT_INVALID_INPUTS"} <= imported
    assert "_NATIVE_FROZEN_INTENT_INPUT_FIELDS" not in native_path.read_text(encoding="utf-8")


@pytest.mark.parametrize("field_name", FROZEN_INTENT_INPUT_FIELDS)
def test_zero_reap_cost_only_correction_releases_instead_of_dead_before_failure_resolution(
    monkeypatch: pytest.MonkeyPatch,
    field_name: str,
) -> None:
    """When a corrected delivery refreshes exactly one field of
    frozen_intent_inputs before a 7-attempt failure resolution, the claimed row
    is released at 7 attempts with no alert rather than marked dead at 8."""
    from dataclasses import fields as dataclass_fields
    from dataclasses import replace

    from trusted_router.services.settle_outbox_apply import ApplyOutcome, apply_frozen_settle

    env = _setup_env(monkeypatch, with_trace=True)
    outbox = SpannerSettleOutbox(env.db, _ParamTypes)
    body_twenty = env.older_body.model_copy(update={"actual_output_tokens": 20})
    body_forty = env.older_body.model_copy(update={"actual_output_tokens": 40})
    valid_row = _older_outbox_row(env.auth, body_forty, cost=306)
    initial_overrides: dict[str, Any] = {
        "settle_origin": "legacy",
        "reservation_id": None,
        "actual_cost_micro": 142,
        "selected_endpoint_id": None,
        "model_id": None,
        "selected_usage_type": "BYOK",
        "settle_body": body_twenty.model_dump_json(exclude_none=True),
    }
    assert tuple(initial_overrides) == FROZEN_INTENT_INPUT_FIELDS
    initial_row = replace(valid_row, **{field_name: initial_overrides[field_name]})
    differing = [
        f.name
        for f in dataclass_fields(SettleOutboxRow)
        if getattr(initial_row, f.name) != getattr(valid_row, f.name)
    ]
    assert differing == [field_name]
    assert outbox.enqueue(initial_row, initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_INSERTED
    env.db.settle_outbox[(env.auth.id, "settle")].update(
        attempts=7,
        last_error="prior error",
        next_attempt_at="2020-01-01T00:00:00Z",
    )

    [claimed] = outbox.claim(limit=10, lease_seconds=60)
    assert getattr(claimed, field_name) == initial_overrides[field_name]
    env.mark_settled(mark=True, terminal_at=None)
    alerts: list[Any] = []
    monkeypatch.setattr(settle_outbox_drain, "ops_alert", lambda *a, **kw: alerts.append((a, kw)))

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            storage_gcp.SpannerStore,
            "get_gateway_authorization",
            lambda _self, _aid: (_ for _ in ()).throw(RuntimeError(f"read failure before {field_name} correction")),
        )
        try:
            apply_frozen_settle(claimed)
            raise AssertionError("expected RuntimeError")
        except RuntimeError as exc:
            apply_error = exc
            error_note = f"{type(exc).__name__}: {exc}"

    # Lease expires and the retry updates only the single tested frozen field.
    env.db.settle_outbox[(env.auth.id, "settle")]["leased_until"] = "2020-01-01T00:00:00Z"
    assert outbox.enqueue(valid_row, initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_REFRESHED

    settle_outbox_drain._resolve_row(
        outbox, claimed, ApplyOutcome.ERROR, error_note=error_note, apply_error=apply_error,
    )

    assert alerts == []
    released = outbox.get(env.auth.id, "settle")
    assert released is not None
    assert released.status == "pending"
    assert released.attempts == 7
    assert getattr(released, field_name) == getattr(valid_row, field_name)
    assert released.last_error == "prior error"
    assert released.lease_owner is None
    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (0, 0, 0)

    drained = settle_outbox_drain.drain_settle_outbox(10, settings=env.cfg)
    assert drained["outcomes"] == {ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE: 1}
    _assert_recorded_tokens(env, output_tokens=40, expect_done=True)


def test_zero_priced_delivery_reaching_enqueue_terminal_preserves_winner_refill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When a zero-priced delivery reaches ENQ_EXISTS_TERMINAL after a
    paymentless worker booked 306, the gateway records a refill note at the
    winner's 306 cost rather than the delivery's 0 cost."""
    from trusted_router.services import refill_followups
    from trusted_router.services.settle_outbox_apply import ApplyOutcome

    env = _setup_env(monkeypatch, with_trace=True)
    outbox = SpannerSettleOutbox(env.db, _ParamTypes)
    assert outbox.enqueue(_older_outbox_row(env.auth, env.older_body, cost=306), initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_INSERTED
    env.db.settle_outbox[(env.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
    [claimed] = outbox.claim(limit=10, lease_seconds=300)

    owner_follow_ups = refill_followups.RefillFollowUps()
    owner_follow_ups.enable()
    monkeypatch.setattr(refill_followups, "FOLLOW_UPS", owner_follow_ups)

    zero_body = env.older_body.model_copy(
        update={
            "actual_input_tokens": 0,
            "actual_output_tokens": 0,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
            "reasoning_tokens": 0,
        }
    )
    orig_enqueue = SpannerSettleOutbox.enqueue
    orig_note_refill = gateway._note_leased_refill
    seen_enq: list[str] = []
    seen_candidate_cost: list[int] = []
    seen_refill_charges: list[int] = []

    def complete_before_enqueue(self: SpannerSettleOutbox, row: SettleOutboxRow, *args: Any, **kwargs: Any) -> str:
        if row.authorization_id == env.auth.id:
            seen_candidate_cost.append(int(row.actual_cost_micro))
            worker_follow_ups = refill_followups.RefillFollowUps()
            with pytest.MonkeyPatch.context() as inner:
                inner.setattr(refill_followups, "FOLLOW_UPS", worker_follow_ups)
                outcome = settle_outbox_drain.apply_frozen_settle(claimed)
                assert outcome == ApplyOutcome.SETTLED_NOW
                settle_outbox_drain._resolve_row(outbox, claimed, outcome, error_note=None)
            assert worker_follow_ups.pending() == 0
        res = orig_enqueue(self, row, *args, **kwargs)
        if row.authorization_id == env.auth.id:
            seen_enq.append(res)
        return res

    def spy_note_refill(authorization: Any, charge: int, **kwargs: Any) -> None:
        if authorization.id == env.auth.id:
            seen_refill_charges.append(int(charge))
        orig_note_refill(authorization, charge, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(SpannerSettleOutbox, "enqueue", complete_before_enqueue)
        patch.setattr(gateway, "_note_leased_refill", spy_note_refill)
        data = gateway._settle_gateway_authorization(zero_body, success=True, settings=env.cfg)["data"]

    assert seen_enq == [storage_gcp_settle_outbox.ENQ_EXISTS_TERMINAL]
    assert seen_candidate_cost == [0]
    assert seen_refill_charges == [306]
    assert data["already_settled"] is True
    assert data["disposition"] == "already_finalized"
    assert data["cost_microdollars"] == 306
    assert list(owner_follow_ups._work["ws-v1"].unbooked) == [env.auth.id]


def test_zero_reap_replacement_owner_preserves_live_lease_and_attempts_on_stale_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Worker A claims at 7 attempts, its lease expires, worker B reclaims with
    unchanged frozen inputs, and A resolves an error: expect pending, 7 attempts,
    no alert, and B keeps its live lease."""
    from trusted_router.services.settle_outbox_apply import ApplyOutcome, apply_frozen_settle

    env = _setup_env(monkeypatch, with_trace=True)
    outbox = SpannerSettleOutbox(env.db, _ParamTypes)
    body_forty = env.older_body.model_copy(update={"actual_output_tokens": 40})
    assert outbox.enqueue(
        _older_outbox_row(env.auth, body_forty, cost=306), initial_delay_seconds=0
    ) == storage_gcp_settle_outbox.ENQ_INSERTED
    env.db.settle_outbox[(env.auth.id, "settle")].update(
        attempts=7,
        last_error="prior error",
        next_attempt_at="2020-01-01T00:00:00Z",
    )

    [claimed_a] = outbox.claim(limit=10, lease_seconds=60)
    assert claimed_a.lease_owner is not None
    env.mark_settled(mark=True, terminal_at=None)
    alerts: list[Any] = []
    monkeypatch.setattr(settle_outbox_drain, "ops_alert", lambda *a, **kw: alerts.append((a, kw)))

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            storage_gcp.SpannerStore,
            "get_gateway_authorization",
            lambda _self, _aid: (_ for _ in ()).throw(RuntimeError("read failure before reclaim")),
        )
        try:
            apply_frozen_settle(claimed_a)
            raise AssertionError("expected RuntimeError")
        except RuntimeError as exc:
            apply_error = exc
            error_note = f"{type(exc).__name__}: {exc}"

    # Worker A's lease expires and worker B reclaims with unchanged inputs.
    env.db.settle_outbox[(env.auth.id, "settle")]["leased_until"] = "2020-01-01T00:00:00Z"
    [claimed_b] = outbox.claim(limit=10, lease_seconds=300)
    assert claimed_b.lease_owner is not None
    assert claimed_b.lease_owner != claimed_a.lease_owner

    # Worker A resolves its stale error after B holds the live lease.
    settle_outbox_drain._resolve_row(
        outbox, claimed_a, ApplyOutcome.ERROR, error_note=error_note, apply_error=apply_error,
    )

    assert alerts == []
    live = outbox.get(env.auth.id, "settle")
    assert live is not None
    assert live.status == "pending"
    assert live.attempts == 7
    assert live.last_error == "prior error"
    assert live.lease_owner == claimed_b.lease_owner
    assert live.leased_until == claimed_b.leased_until


@pytest.mark.parametrize(("field_name", "bad_value"), FROZEN_INTENT_INVALID_INPUTS)
def test_zero_reap_usage_only_correction_releases_instead_of_dead_after_invalid_validation(
    monkeypatch: pytest.MonkeyPatch,
    field_name: str,
    bad_value: Any,
) -> None:
    """When a 7-attempt row fails parsing/validation on a single frozen field
    and a corrected delivery refreshes only that field before resolution, the
    row stays pending at 7 attempts and drains cleanly."""
    from dataclasses import replace

    from trusted_router.services.settle_outbox_apply import ApplyOutcome, apply_frozen_settle

    env = _setup_env(monkeypatch, with_trace=True)
    outbox = SpannerSettleOutbox(env.db, _ParamTypes)
    body_forty = env.older_body.model_copy(update={"actual_output_tokens": 40})
    valid_row = _older_outbox_row(env.auth, body_forty, cost=306)
    invalid_row = replace(valid_row, **{field_name: bad_value})
    assert outbox.enqueue(invalid_row, initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_INSERTED
    env.db.settle_outbox[(env.auth.id, "settle")].update(
        attempts=7,
        last_error="prior error",
        next_attempt_at="2020-01-01T00:00:00Z",
    )

    [claimed] = outbox.claim(limit=10, lease_seconds=60)
    assert getattr(claimed, field_name) == bad_value
    env.mark_settled(mark=True, terminal_at=None)
    alerts: list[Any] = []
    monkeypatch.setattr(settle_outbox_drain, "ops_alert", lambda *a, **kw: alerts.append((a, kw)))

    outcome = apply_frozen_settle(claimed)
    assert outcome == ApplyOutcome.INVALID_ROW

    # Lease expires and corrected delivery updates only the single invalid field.
    env.db.settle_outbox[(env.auth.id, "settle")]["leased_until"] = "2020-01-01T00:00:00Z"
    assert outbox.enqueue(valid_row, initial_delay_seconds=0) == storage_gcp_settle_outbox.ENQ_REFRESHED

    settle_outbox_drain._resolve_row(outbox, claimed, outcome, error_note=None)

    assert alerts == []
    released = outbox.get(env.auth.id, "settle")
    assert released is not None
    assert released.status == "pending"
    assert released.attempts == 7
    assert getattr(released, field_name) == getattr(valid_row, field_name)
    assert released.last_error == "prior error"
    assert released.lease_owner is None
    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (0, 0, 0)

    drained = settle_outbox_drain.drain_settle_outbox(10, settings=env.cfg)
    assert drained["outcomes"] == {ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE: 1}
    _assert_recorded_tokens(env, output_tokens=40, expect_done=True)


# -- Round 15: aged leased race, authoritative reconciliation, done-row guard -


def _install_racing_front_door(
    monkeypatch: pytest.MonkeyPatch,
    *,
    answer: str,
    on_request: Any = None,
) -> list[str]:
    """Install a real FrontDoorClient backed by httpx.MockTransport."""
    import httpx

    seen: list[str] = []
    fired = {"done": False}

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if on_request is not None and not fired["done"]:
            fired["done"] = True
            on_request()
        if answer == "recorded":
            return httpx.Response(200, json={"Status": "recorded"})
        if answer == "failed":
            return httpx.Response(200, json={"Status": "failed"})
        if answer == "timeout":
            raise httpx.ReadTimeout("slow", request=request)
        raise AssertionError(f"unexpected answer: {answer}")

    client = fd.FrontDoorClient(
        lambda _budget: ("10.0.0.1:8080",),
        timeout_seconds=60.0,
        clock=lambda: 0.0,
        transport=httpx.MockTransport(handle),
    )
    monkeypatch.setattr(gateway, "_fastpath_client", client)
    return seen


def _seed_aged_seventh_attempt(
    env: _Env,
    *,
    path: str,
    age_seconds: int = 11_000,
) -> SettleOutboxRow:
    """Create a pending settle intent aged past 3 h with seven prior attempts."""
    if path == "legacy_drain":
        env.enqueue_intent(intent_kind="settle", due_now=True)
    else:
        assert call(env.pair, env.body, synchronous=False).status_code == 202
    created = (
        dt.datetime.now(dt.UTC) - dt.timedelta(seconds=age_seconds)
    ).isoformat().replace("+00:00", "Z")
    env.db.settle_outbox[(env.auth.id, "settle")].update(
        status="pending",
        attempts=7,
        lease_owner=None,
        leased_until=None,
        created_at=created,
        next_attempt_at="2020-01-01T00:00:00Z",
    )
    stored = SpannerSettleOutbox(env.db, _ParamTypes, async_fence=True).get(env.auth.id, "settle")
    assert stored is not None
    return stored


def _commit_competing_zero_reap(env: _Env, row: SettleOutboxRow, *, with_generation: bool) -> None:
    env.mark_settled(mark=True, terminal_at=None)
    if with_generation:
        recorded = env.store.typed_record_zero_reap_settle(
            env.auth.id,
            generation=env.sample_generation(),
            mark_intent=None,
            intent_payload_hash=row.payload_hash if row.async_version == 1 else None,
            expected_lease_owner=None,
            now=FIXED_NOW,
        )
        assert recorded is not None


@pytest.mark.parametrize("path", ["legacy_drain", "legacy_recovery", "fast_worker", "async_sync"])
@pytest.mark.parametrize("answer", ["recorded", "timeout"])
@pytest.mark.parametrize("mode", ["race_unrecorded", "race_already_recorded", "control_before_apply"])
def test_aged_leased_settle_eighth_attempt_zero_reap_race_and_control(
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    answer: str,
    mode: str,
) -> None:
    """Must-fix 1: an 11,000 s pending leased settle on its eighth attempt must
    not die with zero records when a competing zero-reap refund commits while
    the front-door call is outstanding (recorded answer or ReadTimeout), when a
    competing writer already recorded the generation, or when the mark is
    visible before apply."""
    from trusted_router.services.settle_outbox_apply import ApplyOutcome

    env = _setup_env(monkeypatch)
    row = _seed_aged_seventh_attempt(env, path=path)
    alerts: list[Any] = []
    monkeypatch.setattr(settle_outbox_drain, "ops_alert", lambda *a, **kw: alerts.append((a, kw)))

    if mode == "control_before_apply":
        _commit_competing_zero_reap(env, row, with_generation=False)
        seen = _install_racing_front_door(monkeypatch, answer=answer)
    else:
        seen = _install_racing_front_door(
            monkeypatch,
            answer=answer,
            on_request=lambda: _commit_competing_zero_reap(
                env, row, with_generation=(mode == "race_already_recorded"),
            ),
        )

    if path in ("legacy_drain", "legacy_recovery"):
        result = settle_outbox_drain.drain_settle_outbox(10, settings=env.cfg)
        assert result["outcomes"] == {ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE: 1}
    elif path == "fast_worker":
        result = _drain_async(concurrency=1)
        assert result["outcomes"] == {ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE: 1}
    else:
        resp = call(env.pair, env.body, synchronous=True)
        assert resp.status_code == 200
        view = json.loads(resp.body)["data"]["trusted_router_settlement"]
        assert view["settlement_status"] == "refunded"
        assert view["cost_microdollars"] == 0

    assert alerts == []
    if mode == "control_before_apply":
        assert seen == []
    else:
        assert seen == ["/v1/settle"]
    stored_intent = SpannerSettleOutbox(env.db, _ParamTypes, async_fence=True).get(env.auth.id, "settle")
    assert stored_intent is not None
    assert stored_intent.status == "done"
    assert stored_intent.settle_body is None
    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (1, 1, 1)
    assert env.db.gateway_authorizations[env.auth.id]["finalized_generation_id"] == generation_id_for_authorization(
        env.auth.id
    )


@pytest.mark.parametrize("path", ["legacy_drain", "fast_worker", "async_sync"])
@pytest.mark.parametrize("with_generation", [False, True])
def test_aged_leased_settle_zero_reap_commits_under_mark_transaction_fence(
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    with_generation: bool,
) -> None:
    """Must-fix 1: if a competing zero-reap refund commits after the
    post-undecided authorization check (even inside mark()'s transaction before
    commit), the terminal failure decision must abort and retry rather than
    marking the eighth-attempt row dead."""
    from trusted_router import storage_gcp_async_admission as admission
    from trusted_router.services.settle_outbox_apply import ApplyOutcome

    env = _setup_env(monkeypatch)
    row = _seed_aged_seventh_attempt(env, path=path)
    alerts: list[Any] = []
    monkeypatch.setattr(settle_outbox_drain, "ops_alert", lambda *a, **kw: alerts.append((a, kw)))
    _install_racing_front_door(monkeypatch, answer="timeout")

    orig_mark = SpannerSettleOutbox.mark
    orig_try_commit = type(env.db)._try_commit
    in_mark = {"active": False}
    injected = {"done": False}
    aborts = {"n": 0}
    mark_after_state: tuple[Any, ...] | None = None

    def wrapped_mark(self: SpannerSettleOutbox, authorization_id: str, *args: Any, **kwargs: Any) -> str | None:
        nonlocal mark_after_state
        if authorization_id == env.auth.id and not kwargs.get("done", False):
            in_mark["active"] = True
            try:
                res = orig_mark(self, authorization_id, *args, **kwargs)
            finally:
                in_mark["active"] = False
            snap = env.db.settle_outbox.get((authorization_id, "settle"))
            if snap is not None and mark_after_state is None:
                mark_after_state = (
                    snap.get("status"),
                    snap.get("attempts"),
                    snap.get("lease_owner"),
                    snap.get("last_error"),
                    snap.get("settle_body") is not None,
                )
            return res
        return orig_mark(self, authorization_id, *args, **kwargs)

    def race_before_mark_commit(self: Any, txn: Any) -> bool:
        if self is env.db and in_mark["active"] and not injected["done"]:
            injected["done"] = True
            _commit_competing_zero_reap(env, row, with_generation=with_generation)
            ok = orig_try_commit(self, txn)
            if not ok:
                aborts["n"] += 1
            return ok
        return orig_try_commit(self, txn)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(SpannerSettleOutbox, "mark", wrapped_mark)
        patch.setattr(type(env.db), "_try_commit", race_before_mark_commit)
        if path == "legacy_drain":
            settle_outbox_drain.drain_settle_outbox(10, settings=env.cfg)
        elif path == "fast_worker":
            _drain_async(limit=1, concurrency=1)
        else:
            sync_resp = call(env.pair, env.body, synchronous=True)
            assert sync_resp.status_code == 200
            sync_view = json.loads(sync_resp.body)["data"]["trusted_router_settlement"]
            assert sync_view["settlement_status"] == "refunded"
            assert sync_view["cost_microdollars"] == 0

    assert injected["done"] is True
    assert aborts["n"] == 1
    assert alerts == []
    outbox = SpannerSettleOutbox(env.db, _ParamTypes, async_fence=True)
    after = outbox.get(env.auth.id, "settle")
    assert after is not None
    if with_generation:
        assert after.status == "done"
        assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (1, 1, 1)
    elif path == "async_sync":
        # Guarded mark released the row instead of dead-lettering it, and the
        # post-resolution read in _finish reconciled the outstanding zero-reap
        # generation before returning 200.
        assert mark_after_state == ("pending", 7, None, "zero-reap reconciliation pending", True)
        assert after.status == "done"
        assert after.settle_body is None
        assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (1, 1, 1)
        assert env.db.gateway_authorizations[env.auth.id]["finalized_generation_id"] == (
            generation_id_for_authorization(env.auth.id)
        )
    else:
        assert after.status == "pending"
        assert after.attempts == 7
        assert after.lease_owner is None
        assert after.last_error == "zero-reap reconciliation pending"
        assert after.settle_body is not None
        if path == "legacy_drain":
            second = settle_outbox_drain.drain_settle_outbox(10, settings=env.cfg)
            assert second["outcomes"] == {ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE: 1}
        else:
            second = _drain_async(concurrency=1)
            assert second["outcomes"] == {ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE: 1}
        final = outbox.get(env.auth.id, "settle")
        assert final is not None and final.status == "done"
        assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (1, 1, 1)
    assert admission.publish_health(env.db)["dead_count"] == 0


@pytest.mark.parametrize("with_generation", [False, True])
def test_aged_leased_settle_sync_zero_reap_commits_between_apply_and_resolve(
    monkeypatch: pytest.MonkeyPatch,
    with_generation: bool,
) -> None:
    """Must-fix 1: if a competing zero-reap refund commits after
    apply_frozen_settle returns the aged undecided outcome and before _finish
    reads auth to resolve, _finish reconciles or marks done and returns 200
    without marking the row dead."""
    from trusted_router.services import settle_outbox_apply

    env = _setup_env(monkeypatch)
    row = _seed_aged_seventh_attempt(env, path="async_sync")
    alerts: list[Any] = []
    monkeypatch.setattr(settle_outbox_drain, "ops_alert", lambda *a, **kw: alerts.append((a, kw)))
    _install_racing_front_door(monkeypatch, answer="recorded")

    orig_apply = settle_outbox_apply.apply_frozen_settle
    calls = {"n": 0}

    def race_after_first_apply(target: SettleOutboxRow) -> str:
        calls["n"] += 1
        outcome = orig_apply(target)
        if calls["n"] == 1 and target.authorization_id == env.auth.id:
            _commit_competing_zero_reap(env, row, with_generation=with_generation)
        return outcome

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(settle_outbox_apply, "apply_frozen_settle", race_after_first_apply)
        resp = call(env.pair, env.body, synchronous=True)

    assert resp.status_code == 200
    assert json.loads(resp.body)["data"]["trusted_router_settlement"]["settlement_status"] == "refunded"
    assert alerts == []
    stored = SpannerSettleOutbox(env.db, _ParamTypes, async_fence=True).get(env.auth.id, "settle")
    assert stored is not None and stored.status == "done"
    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (1, 1, 1)


@pytest.mark.parametrize("path", ["legacy_drain", "fast_worker", "async_sync"])
@pytest.mark.parametrize("answer", ["recorded", "timeout"])
def test_aged_leased_settle_genuinely_unresolved_preserves_three_hour_policy(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    path: str,
    answer: str,
) -> None:
    """Must-fix 1 control: an 11,000 s leased settle with no zero-reap mark
    stays pending at 7 attempts under the over-three-hours note, sends the
    undecided-lease alert once, and reports finish_unconfirmed on sync completion."""
    import logging

    env = _setup_env(monkeypatch)
    _seed_aged_seventh_attempt(env, path=path)
    alerts: list[Any] = []
    monkeypatch.setattr(settle_outbox_drain, "ops_alert", lambda *a, **kw: alerts.append((a, kw)))
    _install_racing_front_door(monkeypatch, answer=answer)

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="trusted_router.services.async_settle_handler"):
        if path == "legacy_drain":
            result = settle_outbox_drain.drain_settle_outbox(10, settings=env.cfg)
            assert result["outcomes"] == {"error": 1}
        elif path == "fast_worker":
            result = _drain_async(concurrency=1)
            assert result["outcomes"] == {"error": 1}
        else:
            with pytest.raises(HTTPException) as caught:
                call(env.pair, env.body, synchronous=True)
            assert caught.value.status_code == 503
            assert "async_settle.unavailable reason=finish_unconfirmed" in [
                r.getMessage() for r in caplog.records
            ]

    stored = SpannerSettleOutbox(env.db, _ParamTypes, async_fence=True).get(env.auth.id, "settle")
    assert stored is not None
    assert stored.status == "pending"
    assert stored.attempts == 7
    assert stored.lease_owner is None
    assert stored.last_error == "fast path undecided for over three hours"
    assert len(alerts) == 1
    assert alerts[0][1]["fingerprint"] == ["settle-outbox", "undecided-lease"]
    assert alerts[0][0][0].startswith(
        "ALERT settle outbox leased intent undecided for over three hours "
    )
    assert f"authorization_id={env.auth.id}" in alerts[0][0][0]
    assert "intent_kind=settle" in alerts[0][0][0]


@pytest.mark.parametrize("answer", ["recorded", "failed"])
@pytest.mark.parametrize("prior_note", [None, "fast path undecided"])
def test_finish_failed_zero_reap_reconciliation_resolves_storage_park(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    answer: str,
    prior_note: str | None,
) -> None:
    """Should-fix 1 (round 15): when a 600 s durable intent gets an undecided
    recorded or failed front-door answer after a competing zero-reap refund
    commits and reconciliation raises DeadlineExceeded, _finish resolves the
    authoritative PARK_TYPED_UNAVAILABLE outcome (note 'typed store unavailable',
    60 s retry delay) without writing a stale leased-wait park, keeping the 503
    finish_unconfirmed response so admission and the overdue metric see 600 s."""
    import logging

    from trusted_router import storage_gcp_async_admission as admission
    from trusted_router.services import async_settle, async_settle_handler, settle_outbox_apply
    from trusted_router.services.settle_outbox_apply import (
        ApplyOutcome,
        FrontDoorFailedOutcome,
        LeaseRecordedOutcome,
    )

    env = _setup_env(monkeypatch)
    base_dt = dt.datetime.fromtimestamp(ASYNC_NOW, dt.UTC)
    base_iso = base_dt.isoformat().replace("+00:00", "Z")

    class _FrozenDatetime(dt.datetime):
        @classmethod
        def now(cls, tz: dt.tzinfo | None = None) -> dt.datetime:
            return base_dt if tz is not None else base_dt.replace(tzinfo=None)

    monkeypatch.setattr(storage_gcp_settle_outbox, "_iso_now", lambda: base_iso)
    monkeypatch.setattr(
        storage_gcp_settle_outbox,
        "_iso_after_seconds",
        lambda s: (base_dt + dt.timedelta(seconds=s)).isoformat().replace("+00:00", "Z"),
    )
    for mod in (settle_outbox_apply, settle_outbox_drain):
        monkeypatch.setattr(
            mod,
            "dt",
            SimpleNamespace(datetime=_FrozenDatetime, timedelta=dt.timedelta, UTC=dt.UTC),
        )

    assert call(env.pair, env.body, synchronous=False).status_code == 202
    created_iso = (base_dt - dt.timedelta(seconds=600)).isoformat().replace("+00:00", "Z")
    due_iso = (
        (base_dt + dt.timedelta(seconds=200)).isoformat().replace("+00:00", "Z")
        if prior_note is not None
        else created_iso
    )
    env.db.settle_outbox[(env.auth.id, "settle")].update(
        status="pending",
        attempts=0,
        lease_owner=None,
        leased_until=None,
        created_at=created_iso,
        next_attempt_at=due_iso,
        last_error=prior_note,
    )

    _install_racing_front_door(
        monkeypatch,
        answer=answer,
        on_request=lambda: env.mark_settled(mark=True, terminal_at=None),
    )

    seen_outcomes: list[str] = []
    orig_apply = settle_outbox_apply.apply_frozen_settle

    def spy_apply(target: SettleOutboxRow) -> str:
        res = orig_apply(target)
        seen_outcomes.append(res)
        return res

    park_calls: list[tuple[str | None, int, str]] = []
    orig_park = SpannerSettleOutbox.park

    def spy_park(
        self: SpannerSettleOutbox,
        authorization_id: str,
        intent_kind: str,
        *,
        lease_owner: str | None,
        retry_after_seconds: int = 60,
        note: str = "typed store unavailable",
    ) -> bool:
        park_calls.append((lease_owner, retry_after_seconds, note))
        return orig_park(
            self,
            authorization_id,
            intent_kind,
            lease_owner=lease_owner,
            retry_after_seconds=retry_after_seconds,
            note=note,
        )

    caplog.clear()
    with (
        pytest.MonkeyPatch.context() as patch,
        caplog.at_level(logging.WARNING),
    ):
        patch.setattr(settle_outbox_apply, "apply_frozen_settle", spy_apply)
        patch.setattr(SpannerSettleOutbox, "park", spy_park)
        patch.setattr(
            storage_gcp.SpannerStore,
            "typed_record_zero_reap_settle",
            lambda *_a, **_kw: (_ for _ in ()).throw(DeadlineExceeded("transient")),
        )
        with pytest.raises(HTTPException) as caught:
            call(env.pair, env.body, synchronous=True)

    assert caught.value.status_code == 503
    assert caught.value.headers == {"Retry-After": "1"}
    assert not isinstance(caught.value, async_settle_handler.SettleFrontDoorFailed)
    handler_warnings = [
        r.getMessage()
        for r in caplog.records
        if r.name == "trusted_router.services.async_settle_handler" and r.levelno == logging.WARNING
    ]
    assert handler_warnings == ["async_settle.unavailable reason=finish_unconfirmed"]

    assert len(seen_outcomes) == 2
    expected_subtype = LeaseRecordedOutcome if answer == "recorded" else FrontDoorFailedOutcome
    assert isinstance(seen_outcomes[0], expected_subtype)
    assert seen_outcomes[1] == ApplyOutcome.PARK_TYPED_UNAVAILABLE
    assert park_calls == [(None, 60, "typed store unavailable")]

    stored = SpannerSettleOutbox(env.db, _ParamTypes, async_fence=True).get(env.auth.id, "settle")
    assert stored is not None
    assert stored.status == "pending"
    assert stored.attempts == 0
    assert stored.lease_owner is None
    assert stored.last_error == "typed store unavailable"
    assert stored.next_attempt_at == (base_dt + dt.timedelta(seconds=60)).isoformat().replace("+00:00", "Z")
    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (0, 0, 0)
    assert env.db.gateway_authorizations[env.auth.id].get("finalized_generation_id") is None

    caplog.clear()
    with caplog.at_level(logging.WARNING):
        health = admission.publish_health(env.db)
    assert health["p95_age_seconds"] == pytest.approx(600.0)
    assert health["backlog_count"] == 1
    assert health["dead_count"] == 0
    cache = async_settle.AdmissionCache(
        lambda _ws: async_settle.Admission(0, 2),
        clock=lambda: ASYNC_NOW,
        wall_clock=lambda: ASYNC_NOW,
        health_read=lambda: admission.read_health(env.db),
    )
    assert cache.eligible("ws-v1", 0) is False
    overdue = [r.getMessage() for r in caplog.records if admission.UNRESOLVED_OVERDUE_METRIC in r.getMessage()]
    inconclusive = [r.getMessage() for r in caplog.records if admission.UNRESOLVED_INCONCLUSIVE_METRIC in r.getMessage()]
    assert overdue == [f"metric={admission.UNRESOLVED_OVERDUE_METRIC} oldest_seconds=600 backlog=1"]
    assert inconclusive == []


@pytest.mark.parametrize("answer", ["recorded", "failed"])
def test_finish_failed_zero_reap_reconciliation_preserves_worker_lease_and_payload_fence(
    monkeypatch: pytest.MonkeyPatch,
    answer: str,
) -> None:
    """Should-fix 1 (round 15): resolving a failed reconciliation outcome keeps
    the unleased ownership fence (does not overwrite a worker-leased intent)
    and rejects a conflicting payload hash inserted before resolution with 409."""
    from trusted_router.services import async_settle_handler

    # 1. Actively leased row is left untouched.
    env = _setup_env(monkeypatch)
    real_now = dt.datetime.now(dt.UTC)
    assert call(env.pair, env.body, synchronous=False).status_code == 202
    env.db.settle_outbox[(env.auth.id, "settle")].update(
        status="pending",
        attempts=0,
        lease_owner="worker-active",
        leased_until=(real_now + dt.timedelta(seconds=300)).isoformat().replace("+00:00", "Z"),
        created_at=(real_now - dt.timedelta(seconds=600)).isoformat().replace("+00:00", "Z"),
        next_attempt_at="2020-01-01T00:00:00Z",
        last_error="worker-note",
    )
    _install_racing_front_door(
        monkeypatch,
        answer=answer,
        on_request=lambda: env.mark_settled(mark=True, terminal_at=None),
    )
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            storage_gcp.SpannerStore,
            "typed_record_zero_reap_settle",
            lambda *_a, **_kw: (_ for _ in ()).throw(DeadlineExceeded("transient")),
        )
        with pytest.raises(HTTPException) as caught:
            call(env.pair, env.body, synchronous=True)
    assert caught.value.status_code == 503
    assert not isinstance(caught.value, async_settle_handler.SettleFrontDoorFailed)
    leased = SpannerSettleOutbox(env.db, _ParamTypes, async_fence=True).get(env.auth.id, "settle")
    assert leased is not None
    assert leased.lease_owner == "worker-active"
    assert leased.last_error == "worker-note"
    assert leased.next_attempt_at == "2020-01-01T00:00:00Z"

    # 2. Direct sync fallback races an INSERT with a different payload before reconciliation resolves.
    env2 = _setup_env(monkeypatch)
    other_row = dataclasses.replace(row_for(env2.pair, env2.body), payload_hash="different-payload")
    outbox2 = SpannerSettleOutbox(env2.db, _ParamTypes, async_fence=True)
    _install_racing_front_door(
        monkeypatch,
        answer=answer,
        on_request=lambda: env2.mark_settled(mark=True, terminal_at=None),
    )

    def insert_conflict_and_fail(*_args: Any, **_kwargs: Any) -> Any:
        env2.db.settle_outbox[(env2.auth.id, "settle")] = {
            "authorization_id": other_row.authorization_id,
            "intent_kind": "settle",
            "settle_origin": "typed",
            "reservation_id": other_row.reservation_id,
            "actual_cost_micro": other_row.actual_cost_micro,
            "selected_endpoint_id": other_row.selected_endpoint_id,
            "model_id": other_row.model_id,
            "selected_usage_type": other_row.selected_usage_type,
            "settle_body": other_row.settle_body,
            "status": "pending",
            "attempts": 0,
            "last_error": "other-note",
            "next_attempt_at": "2020-01-01T00:00:00Z",
            "lease_owner": None,
            "leased_until": None,
            "created_at": FIXED_ISO,
            "updated_at": FIXED_ISO,
            "terminal_at": None,
            "async_version": 1,
            "workspace_id": other_row.workspace_id,
            "snapshot_hash": other_row.snapshot_hash,
            "payload_hash": other_row.payload_hash,
        }
        raise DeadlineExceeded("transient")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(storage_gcp.SpannerStore, "typed_record_zero_reap_settle", insert_conflict_and_fail)
        with pytest.raises(HTTPException) as conflict:
            async_settle_handler.finish(row_for(env2.pair, env2.body), outbox2, surface=env2.cfg.service_surface)
    assert conflict.value.status_code == 409
    assert env2.db.settle_outbox[(env2.auth.id, "settle")]["last_error"] == "other-note"


@pytest.mark.parametrize("synchronous", [True, False])
@pytest.mark.parametrize(
    "case",
    ["settle_marked_no_gen", "settle_marked_with_gen", "settle_unmarked_no_gen", "refund_marked_no_gen"],
)
def test_finish_done_settle_beside_zero_reap_without_generation_returns_unreadable(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    synchronous: bool,
    case: str,
) -> None:
    """Nit 5 (round 15): in _finish's done-row shortcut, a done settle beside a
    zero-reap marked authorization with no generation answers 503
    done_row_unreadable; marked settles with a generation, unmarked settled
    rows, and done refunds continue to answer 200 refunded."""
    import logging

    env = _setup_env(monkeypatch)
    if case == "refund_marked_no_gen":
        kind = "refund"
        req_body, target_auth, _ = prepare(
            env.pair,
            case=CATALOG_CASE,
            kind="refund",
            authorize={**LEASED_OVERLAP, "authorization_id": "gwa-zero-reap-async-000000000002"},
        )
    else:
        kind = "settle"
        req_body, target_auth = env.body, env.auth

    assert call(env.pair, req_body, synchronous=False).status_code == 202
    env.db.settle_outbox[(target_auth.id, kind)].update(
        status="done",
        settle_body=None,
        next_attempt_at=None,
        terminal_at=FIXED_ISO,
    )
    if case == "settle_marked_no_gen":
        _mark_row(env.db, target_auth.id, mark=True, terminal_at=None)
    elif case == "settle_marked_with_gen":
        gid = generation_id_for_authorization(target_auth.id)
        _mark_row(env.db, target_auth.id, mark=True, generation_id=gid, typed_generation_id=gid)
    elif case == "settle_unmarked_no_gen":
        _mark_row(env.db, target_auth.id, mark=False, outcome="refunded", cost_micro=0)
    else:
        _mark_row(env.db, target_auth.id, mark=True, terminal_at=None)

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="trusted_router.services.async_settle_handler"):
        if case == "settle_marked_no_gen":
            with pytest.raises(HTTPException) as caught:
                call(env.pair, req_body, synchronous=synchronous)
            assert caught.value.status_code == 503
            assert caught.value.headers == {"Retry-After": "1"}
            assert "async_settle.unavailable reason=done_row_unreadable" in [
                r.getMessage() for r in caplog.records
            ]
        else:
            resp = call(env.pair, req_body, synchronous=synchronous)
            assert resp.status_code == 200
            view = json.loads(resp.body)["data"]["trusted_router_settlement"]
            assert view["settlement_status"] == "refunded"
            assert view["cost_microdollars"] == 0
    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (0, 0, 0)


# -- Round 16: authoritative post-resolution read in _finish -----------------


def _load_pinned_main_apply() -> dict[str, Any]:
    import ast
    from pathlib import Path

    from tests.test_async_settle_drain_oracle import PINS
    from tests.test_authorize_hold_time import _ast_sha256
    from trusted_router.services import settle_outbox_apply

    name = "async_drain_settle_outbox_apply_main.txt"
    path = Path(__file__).parent / "fakes" / name
    source = path.read_text()
    assert _ast_sha256(ast.parse(source)) == PINS[name]
    ns = dict(vars(settle_outbox_apply))
    exec(compile(source, str(path), "exec"), ns)  # noqa: S102 - pinned fixture execution
    return ns


def _make_main_finish_reference(frozen_apply: dict[str, Any]) -> Any:
    from trusted_router.services import async_settle_handler

    def _main_finish(row: SettleOutboxRow, outbox: SpannerSettleOutbox | None, *, surface: str) -> Any:
        assert outbox is not None
        existing = outbox.get(row.authorization_id, row.intent_kind)
        if existing is not None:
            if existing.async_version != 1 or existing.payload_hash != row.payload_hash:
                raise async_settle_handler.api_error(
                    409, "Settlement intent already exists with a different payload", "conflict",
                )
            row = dataclasses.replace(existing, lease_owner=None, leased_until=None)
            if row.status == "release_approved":
                raise async_settle_handler.api_error(409, "Settlement intent has been abandoned", "conflict")
            if not settle_outbox_drain.attach_missing_refill(row, outbox, surface):
                raise async_settle_handler.unavailable("refill_unattached")
            if row.status == "done":
                result = async_settle_handler.response(row, duplicate=True)
                if result.status_code == 200:
                    return result
                raise async_settle_handler.unavailable("done_row_unreadable")
        outcome = frozen_apply["apply_frozen_settle"](row)
        settle_outbox_drain.note_refill_after_apply(row, outcome)
        current = outbox.get(row.authorization_id, row.intent_kind)
        if current is not None and current.payload_hash != row.payload_hash:
            raise async_settle_handler.api_error(
                409, "Settlement intent already exists with a different payload", "conflict",
            )
        settle_outbox_drain._resolve_row(outbox, row, outcome, error_note=None)
        result = async_settle_handler.response(row, duplicate=True)
        if result.status_code != 200:
            if isinstance(outcome, frozen_apply["LeaseRecordedOutcome"]):
                raise async_settle_handler.unavailable("lease_recorded")
            exc = async_settle_handler.unavailable("finish_unconfirmed")
            if row.intent_kind == "settle" and isinstance(outcome, frozen_apply["FrontDoorFailedOutcome"]):
                raise async_settle_handler.SettleFrontDoorFailed(exc, authorization_id=row.authorization_id)
            raise exc
        return result

    return _main_finish


def _freeze_round16_clock(
    monkeypatch: pytest.MonkeyPatch,
    base_dt: dt.datetime,
    *extra_namespaces: dict[str, Any],
) -> str:
    from trusted_router.services import settle_outbox_apply

    base_iso = base_dt.isoformat().replace("+00:00", "Z")

    class _FrozenDatetime(dt.datetime):
        @classmethod
        def now(cls, tz: dt.tzinfo | None = None) -> dt.datetime:
            return base_dt if tz is not None else base_dt.replace(tzinfo=None)

    frozen_dt = SimpleNamespace(datetime=_FrozenDatetime, timedelta=dt.timedelta, UTC=dt.UTC)
    monkeypatch.setattr(storage_gcp_settle_outbox, "_iso_now", lambda: base_iso)
    monkeypatch.setattr(storage_gcp_async_settle, "_iso_now", lambda: base_iso)
    monkeypatch.setattr(
        storage_gcp_settle_outbox,
        "_iso_after_seconds",
        lambda s: (base_dt + dt.timedelta(seconds=s)).isoformat().replace("+00:00", "Z"),
    )
    monkeypatch.setattr(storage_models, "iso_now", lambda: base_iso)
    monkeypatch.setattr(storage_models, "utcnow", lambda: base_dt)
    monkeypatch.setattr(storage_gcp, "dt", frozen_dt)
    monkeypatch.setattr(settle_outbox_apply, "dt", frozen_dt)
    monkeypatch.setattr(settle_outbox_drain, "dt", frozen_dt)
    monkeypatch.setattr(settle_outbox_worker, "dt", frozen_dt)
    monkeypatch.setattr(storage_gcp_settle_outbox.uuid, "uuid4", lambda: SimpleNamespace(hex="fixed-r16-owner"))
    for ns in extra_namespaces:
        ns["dt"] = frozen_dt
    return base_iso


def _install_competing_front_door(
    monkeypatch: pytest.MonkeyPatch,
    *,
    first_settle_answer: str,
) -> list[str]:
    import httpx

    seen: list[str] = []
    settle_calls = {"n": 0}

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path == "/v1/settle":
            settle_calls["n"] += 1
            if settle_calls["n"] == 1:
                if first_settle_answer == "recorded":
                    return httpx.Response(200, json={"Status": "recorded"})
                if first_settle_answer == "failed":
                    return httpx.Response(200, json={"Status": "failed"})
                if first_settle_answer == "timeout":
                    raise httpx.ReadTimeout("slow", request=request)
                raise AssertionError(f"unexpected answer: {first_settle_answer}")
            return httpx.Response(200, json={"Status": "won", "Kind": "settle", "Charge": 306})
        if request.url.path == "/v1/refund":
            return httpx.Response(200, json={"Status": "won", "Kind": "refund", "Charge": 0})
        raise AssertionError(f"unexpected path: {request.url.path}")

    client = fd.FrontDoorClient(
        lambda _budget: ("10.0.0.1:8080",),
        timeout_seconds=60.0,
        clock=lambda: 0.0,
        transport=httpx.MockTransport(handle),
    )
    monkeypatch.setattr(gateway, "_fastpath_client", client)
    return seen


def _sibling_refund_body(settle_body: dict[str, Any]) -> dict[str, Any]:
    refund_body = copy.deepcopy(settle_body)
    refund_body["terminal"]["terminal_kind"] = "refund"
    refund_body["terminal"]["charge_micro"] = 0
    return refund_body


@pytest.mark.parametrize("competitor", ["fast_worker", "sibling_refund"])
@pytest.mark.parametrize("answer", ["recorded", "failed", "timeout"])
@pytest.mark.parametrize("park_succeeds", [False, True])
def test_finish_competing_settlement_differential_against_main(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    competitor: str,
    answer: str,
    park_succeeds: bool,
) -> None:
    """Round 16 should-fix 1: when a competing fast worker or ordinary sibling
    refund settles the authorization while _finish resolves an undecided leased
    settle (recorded, failed, or ReadTimeout), _finish re-reads authorization
    state after resolution and matches main's 200 response whether park()
    succeeds or fails."""
    import logging

    from trusted_router.services import async_settle_handler

    base_dt = dt.datetime.fromtimestamp(ASYNC_NOW, dt.UTC)
    frozen_apply = _load_pinned_main_apply()
    main_finish = _make_main_finish_reference(frozen_apply)
    env = _setup_env(monkeypatch)
    env.cfg.service_surface = "internal"
    refund_body = _sibling_refund_body(env.body)
    saved_db = {
        k: copy.deepcopy(v)
        for k, v in env.db.__dict__.items()
        if k not in ("_commit_lock", "_ready_barrier")
    }

    def run_variant(use_main: bool) -> dict[str, Any]:
        for k, v in saved_db.items():
            setattr(env.db, k, copy.deepcopy(v))
        with pytest.MonkeyPatch.context() as clock_patch:
            _freeze_round16_clock(clock_patch, base_dt, frozen_apply)
            assert call(env.pair, env.body, synchronous=False).status_code == 202
            _install_competing_front_door(clock_patch, first_settle_answer=answer)

            orig_park = SpannerSettleOutbox.park
            fired = {"done": False}
            park_results: list[bool] = []

            def run_competitor() -> None:
                if competitor == "fast_worker":
                    drained = _drain_async(concurrency=1)
                    assert drained["outcomes"] == {"settled_now": 1}
                else:
                    refund_resp = call(env.pair, refund_body, synchronous=True)
                    assert refund_resp.status_code == 200
                    refund_view = json.loads(refund_resp.body)["data"]["trusted_router_settlement"]
                    assert refund_view["settlement_status"] == "refunded"
                    assert refund_view["cost_microdollars"] == 0

            def wrapped_park(
                self: SpannerSettleOutbox,
                authorization_id: str,
                intent_kind: str,
                *,
                lease_owner: str | None,
                retry_after_seconds: int = 60,
                note: str = "typed store unavailable",
            ) -> bool:
                if authorization_id == env.auth.id and intent_kind == "settle" and not fired["done"]:
                    fired["done"] = True
                    if competitor == "fast_worker" and not park_succeeds:
                        run_competitor()
                        ok = orig_park(
                            self,
                            authorization_id,
                            intent_kind,
                            lease_owner=lease_owner,
                            retry_after_seconds=retry_after_seconds,
                            note=note,
                        )
                    elif competitor == "fast_worker" and park_succeeds:
                        ok = orig_park(
                            self,
                            authorization_id,
                            intent_kind,
                            lease_owner=lease_owner,
                            retry_after_seconds=retry_after_seconds,
                            note=note,
                        )
                        # Make the parked row due so the competing worker completes
                        # before _finish reads post-resolution authorization state.
                        env.db.settle_outbox[(env.auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
                        run_competitor()
                    elif competitor == "sibling_refund" and park_succeeds:
                        run_competitor()
                        ok = orig_park(
                            self,
                            authorization_id,
                            intent_kind,
                            lease_owner=lease_owner,
                            retry_after_seconds=retry_after_seconds,
                            note=note,
                        )
                    else:
                        run_competitor()
                        outbox = SpannerSettleOutbox(env.db, _ParamTypes, async_fence=True)
                        pending = outbox.get(env.auth.id, "settle")
                        assert pending is not None
                        assert len(outbox.claim_candidates([pending], lease_seconds=60)) == 1
                        ok = orig_park(
                            self,
                            authorization_id,
                            intent_kind,
                            lease_owner=lease_owner,
                            retry_after_seconds=retry_after_seconds,
                            note=note,
                        )
                    park_results.append(ok)
                    return ok
                return orig_park(
                    self,
                    authorization_id,
                    intent_kind,
                    lease_owner=lease_owner,
                    retry_after_seconds=retry_after_seconds,
                    note=note,
                )

            caplog.clear()
            with (
                pytest.MonkeyPatch.context() as patch,
                caplog.at_level(logging.WARNING, logger="trusted_router.services.async_settle_handler"),
            ):
                patch.setattr(SpannerSettleOutbox, "park", wrapped_park)
                if use_main:
                    patch.setattr(async_settle_handler, "_finish", main_finish)
                resp = call(env.pair, env.body, synchronous=True)

        assert fired["done"] is True
        assert park_results == [park_succeeds]
        unavailable_logs = [
            r.getMessage() for r in caplog.records if "async_settle.unavailable" in r.getMessage()
        ]
        auth_row = env.db.gateway_authorizations[env.auth.id]
        intent_row = env.db.settle_outbox[(env.auth.id, "settle")]
        return {
            "status_code": resp.status_code,
            "body": json.loads(resp.body),
            "unavailable_logs": unavailable_logs,
            "auth_settled": auth_row["settled"],
            "auth_outcome": auth_row["finalization_outcome"],
            "auth_cost": auth_row["finalized_cost_microdollars"],
            "auth_zero_reap_at": auth_row.get("zero_reap_at"),
            "intent_status": intent_row["status"],
            "intent_last_error": intent_row["last_error"],
            "intent_next_attempt_at": intent_row["next_attempt_at"],
            "intent_lease_owner": intent_row["lease_owner"],
            "generation_count": len(_generations(env.db)),
            "money": env.money_snapshot(),
        }

    expected = run_variant(use_main=True)
    actual = run_variant(use_main=False)
    assert actual == expected
    assert actual["status_code"] == 200
    assert actual["unavailable_logs"] == []
    view = actual["body"]["data"]["trusted_router_settlement"]
    if competitor == "fast_worker":
        assert view["settlement_status"] == "settled"
        assert view["cost_microdollars"] == 306
        assert actual["generation_count"] == 1
        assert actual["intent_status"] == "done"
    else:
        assert view["settlement_status"] == "refunded"
        assert view["cost_microdollars"] == 0
        assert actual["generation_count"] == 0
        assert actual["intent_status"] == "pending"


@pytest.mark.parametrize(
    ("answer", "expected_reason", "expected_frontdoor_failed"),
    [
        ("recorded", "lease_recorded", False),
        ("failed", "finish_unconfirmed", True),
        ("timeout", "finish_unconfirmed", False),
    ],
)
def test_finish_uncontested_undecided_leased_matches_main_503(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    answer: str,
    expected_reason: str,
    expected_frontdoor_failed: bool,
) -> None:
    """Control for round 16 should-fix 1: without a competing writer, _finish
    keeps main's exact 503 reason, SettleFrontDoorFailed class, and parked row."""
    import logging

    from trusted_router.services import async_settle_handler

    base_dt = dt.datetime.fromtimestamp(ASYNC_NOW, dt.UTC)
    frozen_apply = _load_pinned_main_apply()
    main_finish = _make_main_finish_reference(frozen_apply)

    def run_variant(use_main: bool) -> dict[str, Any]:
        env = _setup_env(monkeypatch)
        env.cfg.service_surface = "internal"
        with pytest.MonkeyPatch.context() as patch:
            _freeze_round16_clock(patch, base_dt, frozen_apply)
            assert call(env.pair, env.body, synchronous=False).status_code == 202
            _install_racing_front_door(patch, answer=answer)
            caplog.clear()
            with caplog.at_level(logging.WARNING, logger="trusted_router.services.async_settle_handler"):
                if use_main:
                    patch.setattr(async_settle_handler, "_finish", main_finish)
                with pytest.raises(HTTPException) as caught:
                    call(env.pair, env.body, synchronous=True)
        intent_row = env.db.settle_outbox[(env.auth.id, "settle")]
        return {
            "status_code": caught.value.status_code,
            "is_frontdoor_failed": isinstance(caught.value, async_settle_handler.SettleFrontDoorFailed),
            "unavailable_logs": [
                r.getMessage() for r in caplog.records if "async_settle.unavailable" in r.getMessage()
            ],
            "intent_status": intent_row["status"],
            "intent_last_error": intent_row["last_error"],
            "intent_next_attempt_at": intent_row["next_attempt_at"],
        }

    expected = run_variant(use_main=True)
    actual = run_variant(use_main=False)
    assert actual == expected
    assert actual["status_code"] == 503
    assert actual["is_frontdoor_failed"] is expected_frontdoor_failed
    assert actual["unavailable_logs"] == [f"async_settle.unavailable reason={expected_reason}"]
    assert actual["intent_last_error"] == "fast path undecided"


@pytest.mark.parametrize("answer", ["recorded", "failed", "timeout"])
def test_finish_aged_competing_worker_before_guarded_mark_matches_main(
    monkeypatch: pytest.MonkeyPatch,
    answer: str,
) -> None:
    """Round 16 should-fix 1: an aged (11,000 s, 7-attempt) synchronous leased
    settle also returns 200 matching main when a competing worker completes
    settlement immediately before the guarded mark() runs."""
    from trusted_router.services import async_settle_handler

    base_dt = dt.datetime.fromtimestamp(ASYNC_NOW, dt.UTC)
    frozen_apply = _load_pinned_main_apply()
    main_finish = _make_main_finish_reference(frozen_apply)
    env = _setup_env(monkeypatch)
    saved_db = {
        k: copy.deepcopy(v)
        for k, v in env.db.__dict__.items()
        if k not in ("_commit_lock", "_ready_barrier")
    }

    def run_variant(use_main: bool) -> tuple[int, dict[str, Any], str, int]:
        for k, v in saved_db.items():
            setattr(env.db, k, copy.deepcopy(v))
        with pytest.MonkeyPatch.context() as patch:
            _freeze_round16_clock(patch, base_dt, frozen_apply)
            assert call(env.pair, env.body, synchronous=False).status_code == 202
            created_iso = (base_dt - dt.timedelta(seconds=11_000)).isoformat().replace("+00:00", "Z")
            env.db.settle_outbox[(env.auth.id, "settle")].update(
                status="pending",
                attempts=7,
                lease_owner=None,
                leased_until=None,
                created_at=created_iso,
                next_attempt_at="2020-01-01T00:00:00Z",
            )
            _install_competing_front_door(patch, first_settle_answer=answer)
            orig_mark = SpannerSettleOutbox.mark
            fired = {"done": False}
            mark_results: list[str | None] = []

            def wrapped_mark(self: SpannerSettleOutbox, authorization_id: str, *args: Any, **kwargs: Any) -> str | None:
                if authorization_id == env.auth.id and not kwargs.get("done", False) and not fired["done"]:
                    fired["done"] = True
                    assert _drain_async(concurrency=1)["outcomes"] == {"settled_now": 1}
                    res = orig_mark(self, authorization_id, *args, **kwargs)
                    mark_results.append(res)
                    return res
                return orig_mark(self, authorization_id, *args, **kwargs)

            patch.setattr(SpannerSettleOutbox, "mark", wrapped_mark)
            if use_main:
                patch.setattr(async_settle_handler, "_finish", main_finish)
            resp = call(env.pair, env.body, synchronous=True)

        assert fired["done"] is True
        assert mark_results == [None]
        return (
            resp.status_code,
            json.loads(resp.body),
            env.db.settle_outbox[(env.auth.id, "settle")]["status"],
            len(_generations(env.db)),
        )

    expected = run_variant(use_main=True)
    actual = run_variant(use_main=False)
    assert actual == expected
    assert actual[0] == 200
    assert actual[1]["data"]["trusted_router_settlement"]["settlement_status"] == "settled"
    assert actual[1]["data"]["trusted_router_settlement"]["cost_microdollars"] == 306
    assert actual[2] == "done"
    assert actual[3] == 1


@pytest.mark.parametrize("answer", ["recorded", "failed", "timeout"])
@pytest.mark.parametrize("park_succeeds", [False, True])
@pytest.mark.parametrize("record_mode", ["already_recorded", "reconcile_ok", "reconcile_fails"])
def test_finish_newly_visible_zero_reap_after_park_reconciles_before_200(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    answer: str,
    park_succeeds: bool,
    record_mode: str,
) -> None:
    """Round 16 should-fix 1: if a competing zero-reap refund commits after the
    pre-resolution read while park() executes, _finish reads the authoritative
    post-resolution authorization and reconciles any newly visible outstanding
    generation before returning 200; if recording fails transiently, it returns
    503 finish_unconfirmed (never 200, never SettleFrontDoorFailed) and writes
    the 60 s storage park when unleased."""
    import logging

    from trusted_router.services import async_settle_handler

    base_dt = dt.datetime.fromtimestamp(ASYNC_NOW, dt.UTC)
    env = _setup_env(monkeypatch)
    _freeze_round16_clock(monkeypatch, base_dt)
    assert call(env.pair, env.body, synchronous=False).status_code == 202
    row = SpannerSettleOutbox(env.db, _ParamTypes, async_fence=True).get(env.auth.id, "settle")
    assert row is not None
    _install_racing_front_door(monkeypatch, answer=answer)

    orig_park = SpannerSettleOutbox.park
    fired = {"done": False}
    park_results: list[bool] = []

    def wrapped_park(
        self: SpannerSettleOutbox,
        authorization_id: str,
        intent_kind: str,
        *,
        lease_owner: str | None,
        retry_after_seconds: int = 60,
        note: str = "typed store unavailable",
    ) -> bool:
        if authorization_id == env.auth.id and intent_kind == "settle" and not fired["done"]:
            fired["done"] = True
            _commit_competing_zero_reap(env, row, with_generation=(record_mode == "already_recorded"))
            if not park_succeeds:
                outbox = SpannerSettleOutbox(env.db, _ParamTypes, async_fence=True)
                pending = outbox.get(env.auth.id, "settle")
                assert pending is not None
                assert len(outbox.claim_candidates([pending], lease_seconds=60)) == 1
        ok = orig_park(
            self,
            authorization_id,
            intent_kind,
            lease_owner=lease_owner,
            retry_after_seconds=retry_after_seconds,
            note=note,
        )
        park_results.append(ok)
        return ok

    caplog.clear()
    record_attempts: list[str] = []

    def fail_record(_self: Any, authorization_id: str, *_a: Any, **_kw: Any) -> Any:
        record_attempts.append(authorization_id)
        raise DeadlineExceeded("transient")

    with (
        pytest.MonkeyPatch.context() as patch,
        caplog.at_level(logging.WARNING, logger="trusted_router.services.async_settle_handler"),
    ):
        patch.setattr(SpannerSettleOutbox, "park", wrapped_park)
        if record_mode == "reconcile_fails":
            patch.setattr(storage_gcp.SpannerStore, "typed_record_zero_reap_settle", fail_record)
            with pytest.raises(HTTPException) as caught:
                call(env.pair, env.body, synchronous=True)
            assert caught.value.status_code == 503
            assert not isinstance(caught.value, async_settle_handler.SettleFrontDoorFailed)
        else:
            resp = call(env.pair, env.body, synchronous=True)
            assert resp.status_code == 200
            view = json.loads(resp.body)["data"]["trusted_router_settlement"]
            assert view["settlement_status"] == "refunded"
            assert view["cost_microdollars"] == 0

    assert fired["done"] is True
    assert park_results[0] is park_succeeds
    stored = SpannerSettleOutbox(env.db, _ParamTypes, async_fence=True).get(env.auth.id, "settle")
    assert stored is not None
    if record_mode == "reconcile_fails":
        assert record_attempts == [env.auth.id]
        warnings = [r.getMessage() for r in caplog.records if "async_settle.unavailable" in r.getMessage()]
        assert warnings == ["async_settle.unavailable reason=finish_unconfirmed"]
        assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (0, 0, 0)
        assert stored.status == "pending"
        if park_succeeds:
            assert stored.last_error == "typed store unavailable"
            assert stored.next_attempt_at == (base_dt + dt.timedelta(seconds=60)).isoformat().replace("+00:00", "Z")
        else:
            assert stored.lease_owner is not None
    else:
        assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (1, 1, 1)
        assert env.db.gateway_authorizations[env.auth.id]["finalized_generation_id"] == (
            generation_id_for_authorization(env.auth.id)
        )
        if record_mode == "reconcile_ok" and park_succeeds:
            assert stored.status == "done"


@pytest.mark.parametrize("answer", ["recorded", "failed", "timeout"])
def test_finish_second_auth_read_failure_on_unmarked_600s_leased_settle(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    answer: str,
) -> None:
    """Round 16 storage-failure ordering case: on an unmarked 600 s old
    synchronous leased settle, failing the second authorization read with
    DeadlineExceeded raises 503 transient_store_error on both main and the
    branch. Main has already parked the row for 300 s (last_error='fast path
    undecided', p95=0.0, no overdue line). Because the branch performs its
    pre-resolution read before resolving, failing the second read leaves the
    row unparked and still due (status='pending', attempts=0, lease_owner=None,
    leased_until=None, last_error=None, next_attempt_at=created_at, p95=600.0,
    overdue oldest_seconds=600 backlog=1). Failing the branch's third
    (post-resolution) authorization read matches main's parked row state."""
    import logging

    from trusted_router import storage_gcp_async_admission as admission
    from trusted_router.services import async_settle_handler

    base_dt = dt.datetime.fromtimestamp(ASYNC_NOW, dt.UTC)
    created_iso = (base_dt - dt.timedelta(seconds=600)).isoformat().replace("+00:00", "Z")
    parked_iso = (base_dt + dt.timedelta(seconds=300)).isoformat().replace("+00:00", "Z")
    frozen_apply = _load_pinned_main_apply()
    main_finish = _make_main_finish_reference(frozen_apply)

    def run_case(*, use_main: bool, fail_on_read: int) -> dict[str, Any]:
        env = _setup_env(monkeypatch)
        with pytest.MonkeyPatch.context() as patch:
            _freeze_round16_clock(patch, base_dt, frozen_apply)
            assert call(env.pair, env.body, synchronous=False).status_code == 202
            env.db.settle_outbox[(env.auth.id, "settle")].update(
                status="pending",
                attempts=0,
                lease_owner=None,
                leased_until=None,
                created_at=created_iso,
                next_attempt_at=created_iso,
                last_error=None,
            )
            _install_racing_front_door(patch, answer=answer)
            orig_read = storage_gcp.SpannerStore.get_gateway_authorization
            orig_park = SpannerSettleOutbox.park
            reads = {"n": 0}
            park_calls: list[tuple[str | None, int, str]] = []

            def fault_read(self: Any, authorization_id: str) -> Any:
                if authorization_id == env.auth.id:
                    reads["n"] += 1
                    if reads["n"] == fail_on_read:
                        raise DeadlineExceeded(f"auth read {fail_on_read} failed")
                return orig_read(self, authorization_id)

            def spy_park(
                self: SpannerSettleOutbox,
                authorization_id: str,
                intent_kind: str,
                *,
                lease_owner: str | None,
                retry_after_seconds: int = 60,
                note: str = "typed store unavailable",
            ) -> bool:
                park_calls.append((lease_owner, retry_after_seconds, note))
                return orig_park(
                    self,
                    authorization_id,
                    intent_kind,
                    lease_owner=lease_owner,
                    retry_after_seconds=retry_after_seconds,
                    note=note,
                )

            caplog.clear()
            with caplog.at_level(logging.WARNING):
                patch.setattr(storage_gcp.SpannerStore, "get_gateway_authorization", fault_read)
                patch.setattr(SpannerSettleOutbox, "park", spy_park)
                if use_main:
                    patch.setattr(async_settle_handler, "_finish", main_finish)
                with pytest.raises(HTTPException) as caught:
                    call(env.pair, env.body, synchronous=True)

        assert caught.value.status_code == 503
        assert caught.value.headers == {"Retry-After": "1"}
        assert not isinstance(caught.value, async_settle_handler.SettleFrontDoorFailed)
        assert reads["n"] == fail_on_read
        handler_warnings = [
            r.getMessage()
            for r in caplog.records
            if r.name == "trusted_router.services.async_settle_handler" and r.levelno == logging.WARNING
        ]
        stored = SpannerSettleOutbox(env.db, _ParamTypes, async_fence=True).get(env.auth.id, "settle")
        assert stored is not None
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            health = admission.publish_health(env.db)
        overdue = [r.getMessage() for r in caplog.records if admission.UNRESOLVED_OVERDUE_METRIC in r.getMessage()]
        return {
            "handler_warnings": handler_warnings,
            "park_calls": park_calls,
            "row": (
                stored.status,
                stored.attempts,
                stored.lease_owner,
                stored.leased_until,
                stored.last_error,
                stored.next_attempt_at,
                stored.created_at,
                stored.settle_body is not None,
            ),
            "p95": health["p95_age_seconds"],
            "backlog_count": health["backlog_count"],
            "dead_count": health["dead_count"],
            "overdue": overdue,
        }

    main_second = run_case(use_main=True, fail_on_read=2)
    branch_second = run_case(use_main=False, fail_on_read=2)
    branch_third = run_case(use_main=False, fail_on_read=3)

    assert main_second["handler_warnings"] == ["async_settle.unavailable reason=transient_store_error"]
    assert main_second["park_calls"] == [(None, 300, "fast path undecided")]
    assert main_second["row"] == ("pending", 0, None, None, "fast path undecided", parked_iso, created_iso, True)
    assert main_second["p95"] == pytest.approx(0.0)
    assert (main_second["backlog_count"], main_second["dead_count"]) == (1, 0)
    assert main_second["overdue"] == []

    assert branch_second["handler_warnings"] == ["async_settle.unavailable reason=transient_store_error"]
    assert branch_second["park_calls"] == []
    assert branch_second["row"] == ("pending", 0, None, None, None, created_iso, created_iso, True)
    assert branch_second["p95"] == pytest.approx(600.0)
    assert (branch_second["backlog_count"], branch_second["dead_count"]) == (1, 0)
    assert branch_second["overdue"] == [f"metric={admission.UNRESOLVED_OVERDUE_METRIC} oldest_seconds=600 backlog=1"]

    assert branch_third == main_second


def test_aged_leased_settle_sync_mark_fence_unrecorded_requires_recording_for_200(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Round 16 nit 1: when an unrecorded zero-reap refund commits inside the
    guarded mark transaction on synchronous completion, _finish must not return
    200 while typed_record_zero_reap_settle is failing; it answers 503
    finish_unconfirmed, keeps the row pending at 7 attempts with the 60 s
    storage park, and returns 200 only once a later retry records the generation."""
    import logging

    from trusted_router import storage_gcp_async_admission as admission
    from trusted_router.services import async_settle_handler

    base_dt = dt.datetime.fromtimestamp(ASYNC_NOW, dt.UTC)
    env = _setup_env(monkeypatch)
    _freeze_round16_clock(monkeypatch, base_dt)
    assert call(env.pair, env.body, synchronous=False).status_code == 202
    created_iso = (base_dt - dt.timedelta(seconds=11_000)).isoformat().replace("+00:00", "Z")
    env.db.settle_outbox[(env.auth.id, "settle")].update(
        status="pending",
        attempts=7,
        lease_owner=None,
        leased_until=None,
        created_at=created_iso,
        next_attempt_at="2020-01-01T00:00:00Z",
    )
    outbox = SpannerSettleOutbox(env.db, _ParamTypes, async_fence=True)
    row = outbox.get(env.auth.id, "settle")
    assert row is not None
    alerts: list[Any] = []
    monkeypatch.setattr(settle_outbox_drain, "ops_alert", lambda *a, **kw: alerts.append((a, kw)))
    _install_racing_front_door(monkeypatch, answer="timeout")

    orig_mark = SpannerSettleOutbox.mark
    orig_try_commit = type(env.db)._try_commit
    in_mark = {"active": False}
    injected = {"done": False}
    aborts = {"n": 0}

    def wrapped_mark(self: SpannerSettleOutbox, authorization_id: str, *args: Any, **kwargs: Any) -> str | None:
        if authorization_id == env.auth.id and not kwargs.get("done", False):
            in_mark["active"] = True
            try:
                return orig_mark(self, authorization_id, *args, **kwargs)
            finally:
                in_mark["active"] = False
        return orig_mark(self, authorization_id, *args, **kwargs)

    def race_before_mark_commit(self: Any, txn: Any) -> bool:
        if self is env.db and in_mark["active"] and not injected["done"]:
            injected["done"] = True
            _commit_competing_zero_reap(env, row, with_generation=False)
            ok = orig_try_commit(self, txn)
            if not ok:
                aborts["n"] += 1
            return ok
        return orig_try_commit(self, txn)

    caplog.clear()
    with (
        pytest.MonkeyPatch.context() as patch,
        caplog.at_level(logging.WARNING, logger="trusted_router.services.async_settle_handler"),
    ):
        patch.setattr(SpannerSettleOutbox, "mark", wrapped_mark)
        patch.setattr(type(env.db), "_try_commit", race_before_mark_commit)
        patch.setattr(
            storage_gcp.SpannerStore,
            "typed_record_zero_reap_settle",
            lambda *_a, **_kw: (_ for _ in ()).throw(DeadlineExceeded("transient")),
        )
        with pytest.raises(HTTPException) as caught:
            call(env.pair, env.body, synchronous=True)

    assert injected["done"] is True
    assert aborts["n"] == 1
    assert alerts == []
    assert caught.value.status_code == 503
    assert not isinstance(caught.value, async_settle_handler.SettleFrontDoorFailed)
    assert [r.getMessage() for r in caplog.records if "async_settle.unavailable" in r.getMessage()] == [
        "async_settle.unavailable reason=finish_unconfirmed"
    ]
    after = outbox.get(env.auth.id, "settle")
    assert after is not None
    assert after.status == "pending"
    assert after.attempts == 7
    assert after.lease_owner is None
    assert after.last_error == "typed store unavailable"
    assert after.next_attempt_at == (base_dt + dt.timedelta(seconds=60)).isoformat().replace("+00:00", "Z")
    assert after.settle_body is not None
    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (0, 0, 0)
    assert env.db.gateway_authorizations[env.auth.id].get("finalized_generation_id") is None

    retry_resp = call(env.pair, env.body, synchronous=True)
    assert retry_resp.status_code == 200
    assert json.loads(retry_resp.body)["data"]["trusted_router_settlement"]["settlement_status"] == "refunded"
    final = outbox.get(env.auth.id, "settle")
    assert final is not None and final.status == "done"
    assert (len(_generations(env.db)), len(_activities(env.db, "ws-v1")), len(_benchmarks(env.db))) == (1, 1, 1)
    assert env.db.gateway_authorizations[env.auth.id]["finalized_generation_id"] == (
        generation_id_for_authorization(env.auth.id)
    )
    assert admission.publish_health(env.db)["dead_count"] == 0
