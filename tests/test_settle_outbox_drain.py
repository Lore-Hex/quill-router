from __future__ import annotations

import copy
import datetime as dt
import json
import logging
import re
from collections.abc import Iterator
from dataclasses import asdict, replace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from google.api_core.exceptions import DeadlineExceeded, FailedPrecondition, InvalidArgument

from tests.fakes.spanner import (
    FakeAborted,
    FakeAlreadyExists,
    FakeFailedPrecondition,
    FakeSpannerDatabase,
    _FakeSnapshot,
    _FakeTransaction,
    _ParamTypes,
    make_fake_store,
)
from trusted_router import refill_claim
from trusted_router.config import Settings
from trusted_router.custom_model_billing import user_model_payout_event_id
from trusted_router.main import create_app
from trusted_router.services import auto_refill_outbox_drain as auto_refill_drain_mod
from trusted_router.services import settle_outbox_apply as apply_mod
from trusted_router.services import settle_outbox_drain as drain_mod
from trusted_router.services.auto_refill import AutoRefillOutcome
from trusted_router.services.auto_refill_outbox_drain import AutoRefillDrainPass
from trusted_router.services.settle_outbox_apply import ApplyOutcome
from trusted_router.storage import InMemoryStore, configure_store
from trusted_router.storage_errors import LeasedAuthorizationSettled, StoreUnavailable
from trusted_router.storage_gcp_authorize import (
    AuthorizeOutcome,
    ReapPassResult,
    SettleOutcome,
    reap_expired_reservations,
    settle_atomic,
)
from trusted_router.storage_gcp_counters import CREDIT_BALANCE_TABLE, KEY_LIMIT_TABLE
from trusted_router.storage_gcp_settle_outbox import INSERT_COLUMNS, SpannerSettleOutbox
from trusted_router.storage_models import (
    CreditAccount,
    GatewayAuthorization,
    SettleOutboxRow,
    TypedFinalizeResult,
    Workspace,
)
from trusted_router.types import UsageType

MODEL_ID = "anthropic/claude-haiku-4.5"
PROVIDER = "anthropic"
ENDPOINT_ID = "anthropic/claude-haiku-4.5@anthropic/prepaid"
USER_MODEL_ID = "tr-user-model/owner-outbox-repair"
USER_MODEL_ENDPOINT_ID = f"{USER_MODEL_ID}@trustedrouter/credits"
ESTIMATE = 1_000_000
TOTAL_CREDIT = 5_000_000
NOW = "2026-07-04T12:00:00Z"
EXPIRED_AT = "2000-01-01T00:00:00Z"
GATEWAY_LOGGER = "trusted_router.routes.internal.gateway"
TIMING_FIELDS = ("total_ms", "auth_ms", "enqueue_ms", "finalize_ms", "mark_ms")


@pytest.fixture
def fake_store() -> Iterator[tuple[Any, Any]]:
    store, db = make_fake_store()
    configure_store(store)
    try:
        yield store, db
    finally:
        configure_store(InMemoryStore())


@pytest.fixture
def prod_shaped_store() -> Iterator[tuple[Any, Any]]:
    """The store as production runs it: the ClickHouse delivery intent is
    written INSIDE the finalize transaction (operational analytics outbox on,
    typed request records). That in-commit durability is what allows the
    settle-outbox done-mark to be folded into the same commit."""
    store, db = make_fake_store(
        operational_analytics_outbox_enabled=True,
        request_record_write_mode="typed",
        generation_records_enabled=True,
    )
    configure_store(store)
    try:
        yield store, db
    finally:
        configure_store(InMemoryStore())


@pytest.fixture
def two_commit_settle(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the durable two-commit settle (enqueue commit, then finalize commit).

    It is the fallback for every deviation from the one-commit happy path, so
    its windows (between enqueue and finalize) stay load-bearing. The one-commit
    attempt declines here exactly as it does on any deviation: before writing.
    Patch the backend class, never the STORE proxy (AGENTS.md, issue #333).
    """
    from trusted_router.storage_gcp import SpannerStore

    def declined(self: Any, *_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(SpannerStore, "typed_settle_one_commit_result", declined)


def _client(settings: Settings, *, raise_server_exceptions: bool = True) -> TestClient:
    return TestClient(
        create_app(settings, configure_store_arg=False, init_observability=False),
        raise_server_exceptions=raise_server_exceptions,
    )


def _outbox(store: Any) -> SpannerSettleOutbox:
    return SpannerSettleOutbox(store._database, store._param_types)


def _seed_credit(store: Any, workspace_id: str, total: int = TOTAL_CREDIT) -> None:
    store._write_entity(
        "credit",
        workspace_id,
        CreditAccount(workspace_id=workspace_id),
    )
    store._database.typed.setdefault(CREDIT_BALANCE_TABLE, {})[(workspace_id, 0)] = {
        "workspace_id": workspace_id,
        "shard": 0,
        "total_credits": total,
        "total_usage": 0,
        "reserved": 0,
        "source_updated_at": None,
        "updated_at": None,
    }


def _make_key(store: Any, workspace_id: str, *, limit: int | None = TOTAL_CREDIT) -> Any:
    _raw, key = store.api_keys.create(
        workspace_id=workspace_id,
        name="primary",
        creator_user_id=None,
        limit_microdollars=limit,
    )
    return key


def _typed_credit(db: Any, workspace_id: str) -> dict[str, Any]:
    return db.typed[CREDIT_BALANCE_TABLE][(workspace_id, 0)]


def _typed_key(db: Any, key_hash: str) -> dict[str, Any]:
    return db.typed[KEY_LIMIT_TABLE][(key_hash, 0)]


def _generation_count(db: Any) -> int:
    return sum(1 for (kind, _entity_id) in db.rows if kind == "generation")


def _typed_authorization(
    store: Any,
    *,
    workspace_id: str,
    key_hash: str,
    estimate: int = ESTIMATE,
    expires_at: str = "2026-01-01T00:00:00Z",
    app_id: str = "",
    app_markup_basis_points: int = 0,
    app_owner_user_id: str = "",
) -> GatewayAuthorization:
    outcome, auth = store.authorize_gateway_typed(
        workspace_id=workspace_id,
        key_hash=key_hash,
        estimate=estimate,
        has_credit_candidate=True,
        reservation_usage_type="Credits",
        model_id=MODEL_ID,
        provider=PROVIDER,
        requested_model_id=MODEL_ID,
        candidate_model_ids=[MODEL_ID],
        region="us",
        endpoint_id=ENDPOINT_ID,
        candidate_endpoint_ids=[ENDPOINT_ID],
        idempotency_key=None,
        idempotency_fingerprint=None,
        app_id=app_id,
        app_markup_basis_points=app_markup_basis_points,
        app_owner_user_id=app_owner_user_id,
        expires_at=expires_at,
    )
    assert outcome == AuthorizeOutcome.ACCEPTED
    assert auth is not None
    return auth


def _typed_user_model_authorization(
    store: Any,
    *,
    workspace_id: str,
    key_hash: str,
) -> GatewayAuthorization:
    outcome, auth = store.authorize_gateway_typed(
        workspace_id=workspace_id,
        key_hash=key_hash,
        estimate=ESTIMATE,
        has_credit_candidate=True,
        reservation_usage_type="Credits",
        model_id=USER_MODEL_ID,
        provider="trustedrouter",
        requested_model_id=USER_MODEL_ID,
        candidate_model_ids=[USER_MODEL_ID],
        region="us",
        endpoint_id=USER_MODEL_ENDPOINT_ID,
        candidate_endpoint_ids=[USER_MODEL_ENDPOINT_ID],
        idempotency_key="typed-user-model-outbox-repair",
        idempotency_fingerprint="typed-user-model-outbox-repair-fingerprint",
        user_provided_model_id=USER_MODEL_ID,
        user_provided_model_revision=4,
        user_model_prompt_price_microdollars_per_m=2_000_000,
        user_model_completion_price_microdollars_per_m=3_000_000,
        user_model_owner_user_id="owner-outbox-repair",
        expires_at="2026-01-01T00:00:00Z",
    )
    assert outcome == AuthorizeOutcome.ACCEPTED
    assert auth is not None
    return auth


def _expired_authorization(
    store: Any,
    *,
    workspace_id: str,
    key_hash: str,
    estimate: int = ESTIMATE,
) -> GatewayAuthorization:
    return _typed_authorization(
        store,
        workspace_id=workspace_id,
        key_hash=key_hash,
        estimate=estimate,
        expires_at=EXPIRED_AT,
    )


def _legacy_authorization(
    store: Any,
    *,
    workspace_id: str,
    key_hash: str,
    estimate: int = ESTIMATE,
) -> GatewayAuthorization:
    reservation_id = f"legacy-res-{workspace_id}-{key_hash}"
    credit = store._read_entity("credit", workspace_id, dict)
    if credit is not None:
        credit["reserved_microdollars"] = int(credit.get("reserved_microdollars", 0)) + estimate
        store._write_entity("credit", workspace_id, credit)
    key_reservation = store.reserve_key_limit(key_hash, estimate, usage_type="Credits")
    return store.create_gateway_authorization(
        workspace_id=workspace_id,
        key_hash=key_hash,
        model_id=MODEL_ID,
        provider=PROVIDER,
        usage_type="Credits",
        estimated_microdollars=estimate,
        credit_reservation_id=reservation_id,
        key_reserved_microdollars=key_reservation.reserved_microdollars,
        requested_model_id=MODEL_ID,
        candidate_model_ids=[MODEL_ID],
        region="us",
        endpoint_id=ENDPOINT_ID,
        candidate_endpoint_ids=[ENDPOINT_ID],
    )


def _bare_authorization(auth_id: str) -> GatewayAuthorization:
    return GatewayAuthorization(
        id=auth_id,
        workspace_id=f"ws-{auth_id}",
        key_hash=f"key-{auth_id}",
        model_id=MODEL_ID,
        provider=PROVIDER,
        usage_type="Credits",
        estimated_microdollars=ESTIMATE,
        credit_reservation_id=f"res-{auth_id}",
    )


def _settle_json(auth_id: str, *, request_id: str = "req-settle") -> dict[str, Any]:
    return {
        "authorization_id": auth_id,
        "actual_input_tokens": 14,
        "actual_output_tokens": 7,
        "cache_read_input_tokens": 6_081,
        "cache_creation_input_tokens": 2,
        "request_id": request_id,
        "finish_reason": "stop",
        "status": "success",
        "streamed": True,
        "elapsed_seconds": 2.0,
        "selected_model": MODEL_ID,
        "selected_endpoint": ENDPOINT_ID,
    }


def _zero_cost_settle_json(auth_id: str) -> dict[str, Any]:
    body = _settle_json(auth_id)
    body.update(
        actual_input_tokens=0,
        actual_output_tokens=0,
        cache_read_input_tokens=0,
        cache_creation_input_tokens=0,
    )
    return body


def _row(
    auth: GatewayAuthorization,
    *,
    intent: str = "settle",
    origin: str = "typed",
    cost: int = 777_777,
    selected_usage_type: str | None = "Credits",
    settle_body: str | None = None,
) -> SettleOutboxRow:
    return SettleOutboxRow(
        authorization_id=auth.id,
        intent_kind=intent,
        settle_origin=origin,
        actual_cost_micro=cost,
        reservation_id=auth.credit_reservation_id,
        selected_endpoint_id=ENDPOINT_ID,
        model_id=MODEL_ID,
        selected_usage_type=selected_usage_type,
        settle_body=settle_body if settle_body is not None else json.dumps(_settle_json(auth.id)),
    )


def _settle_timing_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if record.name == GATEWAY_LOGGER and record.getMessage().startswith("settle timing ")
    ]


def _stamp_retired_settlement(db: Any, auth: GatewayAuthorization, settlement: str) -> None:
    """Rewrite a stored authorization the way the retired regional-quota and
    spend-lease pilots left their rows: the settlement kind plus payload keys
    the current reader no longer knows and must ignore."""
    record = db.gateway_authorizations[auth.id]
    payload = json.loads(record["payload"])
    binding = {
        "settlement": settlement,
        "spend_lease_id": "lease-settle-clamp",
        "spend_lease_gen": 7,
        "spend_lease_allocated_micro": 500,
    }
    payload.update(binding)
    record.update(binding)
    record["payload"] = json.dumps(payload, separators=(",", ":"))


# Unit (storage)


def test_park_leaves_attempts_unchanged_and_respects_lease(
    fake_store: tuple[Any, Any],
) -> None:
    store, _db = fake_store
    ob = _outbox(store)
    row = _row(
        GatewayAuthorization(
            id="gwa-park",
            workspace_id="ws-park",
            key_hash="key-park",
            model_id=MODEL_ID,
            provider=PROVIDER,
            usage_type="Credits",
            estimated_microdollars=ESTIMATE,
            credit_reservation_id="res-park",
        )
    )
    ob.enqueue(row)
    [job] = ob.claim(lease_seconds=300)
    assert ob.park(row.authorization_id, "settle", lease_owner="soworker_intruder") is False
    before = ob.get(row.authorization_id, "settle")
    assert before is not None and before.attempts == 0 and before.lease_owner == job.lease_owner

    assert ob.park(
        row.authorization_id,
        "settle",
        lease_owner=job.lease_owner,
        retry_after_seconds=120,
        note="typed store unavailable",
    )
    after = ob.get(row.authorization_id, "settle")
    assert after is not None
    assert after.status == "pending"
    assert after.attempts == 0
    assert after.lease_owner is None and after.leased_until is None
    assert after.last_error == "typed store unavailable"
    assert after.next_attempt_at != before.next_attempt_at


def test_mark_force_dead_goes_dead_immediately(fake_store: tuple[Any, Any]) -> None:
    store, _db = fake_store
    ob = _outbox(store)
    auth = GatewayAuthorization(
        id="gwa-force-dead",
        workspace_id="ws-force-dead",
        key_hash="key-force-dead",
        model_id=MODEL_ID,
        provider=PROVIDER,
        usage_type="Credits",
        estimated_microdollars=ESTIMATE,
        credit_reservation_id="res-force-dead",
    )
    ob.enqueue(_row(auth))

    assert ob.mark(auth.id, "settle", done=False, force_dead=True, error="invalid") == "dead"
    got = ob.get(auth.id, "settle")
    assert got is not None
    assert got.status == "dead"
    assert got.attempts == 1
    assert got.last_error == "invalid"


def test_fake_requires_park_and_typed_dml_predicates(fake_store: tuple[Any, Any]) -> None:
    store, _db = fake_store
    auth = GatewayAuthorization(
        id="gwa-mf6",
        workspace_id="ws-mf6",
        key_hash="key-mf6",
        model_id=MODEL_ID,
        provider=PROVIDER,
        usage_type="Credits",
        estimated_microdollars=ESTIMATE,
        credit_reservation_id="res-mf6",
    )
    _outbox(store).enqueue(_row(auth))
    with pytest.raises(AssertionError, match="park"):
        _FakeTransaction(store._database).execute_update(
            "UPDATE tr_settle_outbox SET status='pending', last_error=@err, "
            "next_attempt_at=@next_at, lease_owner=NULL, leased_until=NULL, "
            "updated_at=@now WHERE authorization_id=@aid AND intent_kind=@kind "
            "AND status='pending'",
            params={
                "attempts": 0,
                "err": "typed store unavailable",
                "next_at": NOW,
                "now": NOW,
                "aid": auth.id,
                "kind": "settle",
            },
        )
    with pytest.raises(AssertionError, match="reservation-claim"):
        _FakeTransaction(store._database).execute_update(
            "UPDATE tr_reservation SET settled=true, actual_micro=@actual, "
            "settled_usage_type=@sut WHERE reservation_id=@rid",
            params={"rid": "missing", "actual": 0, "sut": "Credits"},
        )
    with pytest.raises(AssertionError, match="credit-release"):
        _FakeTransaction(store._database).execute_update(
            "UPDATE tr_credit_balance SET reserved = reserved - @hold, "
            "total_usage = total_usage + @actual WHERE workspace_id=@ws AND shard=@shard",
            params={"hold": 1, "actual": 1, "ws": "ws", "shard": 0},
        )
    with pytest.raises(AssertionError, match="key-release"):
        _FakeTransaction(store._database).execute_update(
            "UPDATE tr_key_limit SET reserved = reserved - @hold, usage = usage + @actual "
            "WHERE key_hash=@kh AND shard=@shard",
            params={
                "hold": 1,
                "actual": 1,
                "kh": "key",
                "shard": 0,
                "day_floor": NOW,
                "week_floor": NOW,
                "month_floor": NOW,
            },
        )


# Functional (settle route)


def test_flag_on_successful_typed_settle_enqueues_frozen_done_row(
    fake_store: tuple[Any, Any],
) -> None:
    store, _db = fake_store
    ws = "ws-route-settle"
    _seed_credit(store, ws)
    key = _make_key(store, ws)
    auth = _typed_authorization(store, workspace_id=ws, key_hash=key.hash)
    settings = Settings(environment="test", settle_outbox_enabled=True)
    client = _client(settings)
    body = _settle_json(auth.id)

    resp = client.post("/v1/internal/gateway/settle", json=body)

    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    row = _outbox(store).get(auth.id, "settle")
    assert row is not None
    assert row.status == "done"
    assert row.actual_cost_micro == data["cost_microdollars"]
    assert row.settle_origin == "typed"
    assert row.intent_kind == "settle"
    assert row.selected_endpoint_id == ENDPOINT_ID
    assert row.model_id == MODEL_ID
    assert row.selected_usage_type == "Credits"
    assert row.settle_body is None
    assert row.terminal_at is not None


def test_internal_settle_enqueues_auto_refill_without_charging_in_process(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, _db = fake_store
    ws = "ws-internal-auto-refill"
    _seed_credit(store, ws)
    key = _make_key(store, ws)
    auth = _typed_authorization(store, workspace_id=ws, key_hash=key.hash)
    charged: list[str] = []
    monkeypatch.setattr(
        "trusted_router.services.auto_refill.maybe_charge_after_settle",
        lambda workspace_id, **_kwargs: charged.append(workspace_id),
    )
    client = _client(
        Settings(
            environment="test",
            service_surface="internal",
            settle_outbox_enabled=True,
        )
    )

    response = client.post("/v1/internal/gateway/settle", json=_settle_json(auth.id))

    assert response.status_code == 200, response.text
    queued = _outbox(store).get_auto_refill(auth.id)
    assert queued is not None
    assert queued.workspace_id == ws
    assert queued.status == "pending"
    assert charged == []



@pytest.fixture
def settle_operations(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, str, dict[str, Any]]]:
    """Record actual SQL/parameters and successful commits, including snapshots."""
    calls: list[tuple[Any, str, dict[str, Any]]] = []

    def spy(cls: Any, method: str) -> None:
        original = getattr(cls, method)

        def execute(reader: Any, sql: str, **kwargs: Any) -> Any:
            if getattr(reader, "_in_batch", False) or getattr(reader, "_in_returning", False):
                return original(reader, sql, **kwargs)
            calls.append((reader, " ".join(sql.split()), dict(kwargs.get("params", {}))))
            return original(reader, sql, **kwargs)

        monkeypatch.setattr(cls, method, execute)

    spy(_FakeSnapshot, "execute_sql")
    spy(_FakeTransaction, "execute_sql")
    spy(_FakeTransaction, "execute_update")
    original_batch = _FakeTransaction.batch_update

    def batched(reader: Any, statements: Any, **kwargs: Any) -> Any:
        calls.append((reader, "BATCH", {"statements": statements}))
        return original_batch(reader, statements, **kwargs)

    monkeypatch.setattr(_FakeTransaction, "batch_update", batched)
    original_commit = FakeSpannerDatabase._try_commit

    def commit(database: Any, transaction: Any) -> bool:
        committed = original_commit(database, transaction)
        if committed:
            calls.append((transaction, "COMMIT", {}))
        return committed

    monkeypatch.setattr(FakeSpannerDatabase, "_try_commit", commit)
    return calls


def _internal_settle(auth: GatewayAuthorization, **body_updates: Any) -> dict[str, Any]:
    from fastapi import BackgroundTasks

    from trusted_router.routes.internal.gateway import _settle_gateway_with_admission_sync
    from trusted_router.schemas import GatewaySettleRequest

    return _settle_gateway_with_admission_sync(
        GatewaySettleRequest(**{**_settle_json(auth.id), **body_updates}),
        settings=Settings(environment="test", service_surface="internal", settle_outbox_enabled=True),
        background_tasks=BackgroundTasks(),
    )["data"]


def _expand_batches(
    settle_operations: list[tuple[Any, str, dict[str, Any]]],
) -> list[tuple[Any, str, dict[str, Any]]]:
    return [
        (reader, " ".join(statement.split()), values)
        for reader, sql, params in settle_operations
        for statement, values in (
            [(statement, values) for statement, values, _ in params["statements"]]
            if sql == "BATCH" else [(sql, params)]
        )
    ]


def _phases(settle_operations: list[tuple[Any, str, dict[str, Any]]]) -> list[tuple[str, str, str]]:
    transactions: dict[Any, str] = {}
    observed = []
    for reader, sql, _params in settle_operations:
        phase = "ro"
        if isinstance(reader, _FakeTransaction):
            if reader not in transactions:
                transactions[reader] = ["t1", "t3", "t4"][len(transactions)]
            phase = transactions[reader]
        table = re.search(r"(?:FROM|INTO|UPDATE) (tr_\w+)", sql)
        observed.append((phase, _verb(sql), table[1] if table else ""))
    return observed


_EXCLUSIVE = "@{LOCK_SCANNED_RANGES=EXCLUSIVE} "


def _verb(sql: str) -> str:
    """The statement's verb; "UPDATE exclusive" when it carries the exclusive-scan hint."""
    if sql.startswith(_EXCLUSIVE):
        return sql.removeprefix(_EXCLUSIVE).split()[0] + " exclusive"
    return sql.split()[0]


def test_fresh_settle_round_trip_order(
    prod_shaped_store: tuple[Any, Any],
    settle_operations: list[tuple[Any, str, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fresh settle is ONE read-write transaction: the intent is inserted
    already resolved beside the claim, the request records and the activity
    intent, with the hot counter releases last (credit, then key)."""
    from trusted_router import storage_gcp_authorize

    store, db = prod_shaped_store
    ws = "ws-fresh-rtt"
    _seed_credit(store, ws)
    key = _make_key(store, ws)
    auth = _typed_authorization(store, workspace_id=ws, key_hash=key.hash)
    now = dt.datetime.now(dt.UTC)
    _typed_key(db, key.hash).update(day_start=now, week_start=now, month_start=now)
    # Pin the cold schema probe so test ordering cannot change this count.
    monkeypatch.setattr(storage_gcp_authorize, "_OUTBOX_AVAILABILITY_CACHE", {})
    settle_operations.clear()
    data = _internal_settle(auth)
    assert data["disposition"] == "finalized", data
    assert db.gateway_authorizations[auth.id]["settled"] is True
    # The authorization and intent reads, the reservation read, ONE batch that
    # carries every write including the counter releases, the commit, and the
    # post-commit broadcast read.
    assert len(settle_operations) == 6
    batches = [params["statements"] for _, sql, params in settle_operations if sql == "BATCH"]
    assert [len(group) for group in batches] == [13]
    assert all(set(params) == set(types) for _, params, types in batches[0])
    assert batches[0][2][0] == (
        f"INSERT INTO tr_settle_outbox ({', '.join(INSERT_COLUMNS)}) "  # noqa: S608
        f"VALUES ({', '.join('@' + c for c in INSERT_COLUMNS)})"  # noqa: S608
    )
    settle_operations = _expand_batches(settle_operations)
    assert _phases(settle_operations) == [
        ("ro", "SELECT", "tr_gateway_authorization"),
        ("ro", "SELECT", "tr_settle_outbox"),
        ("t1", "SELECT", "tr_reservation"),
        ("t1", "UPDATE", "tr_reservation"),
        ("t1", "UPDATE", "tr_gateway_authorization"),
        ("t1", "INSERT", "tr_settle_outbox"),
        ("t1", "UPDATE", "tr_gateway_authorization"),
        ("t1", "UPDATE", "tr_reservation"),
        ("t1", "UPDATE", "tr_gateway_authorization"),
        ("t1", "UPDATE", "tr_reservation"),
        ("t1", "INSERT", "tr_generation"),
        ("t1", "INSERT", "tr_operational_analytics_outbox"),
        ("t1", "UPDATE exclusive", "tr_credit_balance"),  # the row's lock; moves nothing
        ("t1", "UPDATE", "tr_credit_balance"),  # the no-debt check is inside it
        ("t1", "UPDATE exclusive", "tr_key_limit"),  # current windows
        ("t1", "UPDATE exclusive", "tr_key_limit"),  # a window to roll forward
        ("t1", "COMMIT", ""),
        ("ro", "SELECT", "tr_entities"),
    ]
    params = [params for _, _, params in settle_operations]
    statements = [sql for _, sql, _ in settle_operations]
    cost = data["cost_microdollars"]
    assert params[0] == {"authorization_id": auth.id}
    assert params[2] == {"rid": auth.credit_reservation_id}
    assert statements[3].endswith("WHERE reservation_id=@rid AND settled=false")
    assert params[3] == {
        "rid": auth.credit_reservation_id, "actual": cost, "sut": "Credits", "terminal_at": None,
    }
    assert statements[4].endswith("WHERE authorization_id=@authorization_id AND settled=false")
    payload = json.loads(params[4]["payload"])
    assert payload["credit_reservation_id"] == auth.credit_reservation_id
    assert payload["finalized_cost_microdollars"] == cost
    inserted = params[5]
    assert {name: inserted[name] for name in (
        "authorization_id", "intent_kind", "reservation_id", "actual_cost_micro",
        "selected_endpoint_id", "status", "attempts", "settle_body", "next_attempt_at",
        "lease_owner", "leased_until", "last_error",
    )} == {
        "authorization_id": auth.id, "intent_kind": "settle",
        "reservation_id": auth.credit_reservation_id, "actual_cost_micro": cost,
        "selected_endpoint_id": ENDPOINT_ID, "status": "done", "attempts": 1,
        "settle_body": None, "next_attempt_at": None, "lease_owner": None,
        "leased_until": None, "last_error": None,
    }
    assert inserted["created_at"] == inserted["updated_at"] == inserted["terminal_at"]
    assert {name: value for name, value in inserted.items() if name.startswith("auto_refill_")} == {
        "auto_refill_workspace_id": ws, "auto_refill_status": "pending",
        "auto_refill_attempts": 0, "auto_refill_last_error": None,
        "auto_refill_next_attempt_at": inserted["auto_refill_next_attempt_at"],
        "auto_refill_lease_owner": None, "auto_refill_leased_until": None,
        "auto_refill_enqueued_at": inserted["created_at"],
        "auto_refill_updated_at": inserted["created_at"], "auto_refill_terminal_at": None,
    }
    assert inserted["auto_refill_next_attempt_at"] > inserted["created_at"]
    assert "SET terminal_at=NULL" in statements[6] and params[6] == {"authorization_id": auth.id}
    assert "SET terminal_at=NULL" in statements[7] and params[7] == {"rid": auth.credit_reservation_id}
    for index, record_id in ((8, auth.id), (9, auth.credit_reservation_id)):
        assert statements[index].startswith("UPDATE tr_") and "SET terminal_at=IF(" in statements[index]
        assert params[index] == {
            "aid": auth.id, "kind": "settle", "record_id": record_id, "now": inserted["created_at"],
        }
    assert params[12] == {"hold": ESTIMATE, "ws": ws, "shard": 0}
    assert "SET reserved = reserved, total_usage = total_usage " in statements[12]
    assert params[13] == {"hold": ESTIMATE, "actual": cost, "ws": ws, "shard": 0}
    assert "NOT EXISTS" in statements[13]
    assert params[14]["kh"] == key.hash and params[14]["hold"] == ESTIMATE
    assert params[14]["actual"] == cost and params[15] == params[14]
    assert "day_start =" not in statements[14] and " AND NOT (" in statements[15]
    assert params[17] == {"kind": "broadcast_destination_by_workspace", "prefix": ws + "#"}
    assert _typed_credit(db, ws)["total_usage"] == cost
    row = db.settle_outbox[(auth.id, "settle")]
    assert row["status"] == "done" and row["auto_refill_status"] == "pending"
    assert db.gateway_authorizations[auth.id]["terminal_at"] is not None
    assert db.reservations[auth.credit_reservation_id]["terminal_at"] is not None


@pytest.mark.usefixtures("two_commit_settle")
def test_two_commit_settle_round_trip_order(
    prod_shaped_store: tuple[Any, Any],
    settle_operations: list[tuple[Any, str, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The durable fallback keeps its exact order: enqueue commit, then the
    finalize commit with the done-mark folded in (#1027)."""
    from trusted_router import spend_windows, storage_gcp_authorize

    store, db = prod_shaped_store
    ws = "ws-fresh-rtt"
    _seed_credit(store, ws)
    key = _make_key(store, ws)
    auth = _typed_authorization(store, workspace_id=ws, key_hash=key.hash)
    now = spend_windows.utcnow()
    _typed_key(db, key.hash).update(day_start=now, week_start=now, month_start=now)
    # Pin the cold schema probe so test ordering cannot change this count.
    monkeypatch.setattr(storage_gcp_authorize, "_OUTBOX_AVAILABILITY_CACHE", {})
    settle_operations.clear()
    data = _internal_settle(auth)
    assert data["disposition"] != "intent_durable", data
    assert db.gateway_authorizations[auth.id]["settled"] is True
    assert len(settle_operations) == 8
    reader, label, batch_params = settle_operations[1]
    assert label == "BATCH"
    batch = batch_params["statements"]
    assert len(batch) == 3
    assert batch[0][0] == (
        f"INSERT INTO tr_settle_outbox ({', '.join(INSERT_COLUMNS)}) "  # noqa: S608
        f"VALUES ({', '.join('@' + c for c in INSERT_COLUMNS)})"  # noqa: S608
    )
    assert batch[1][0] == (
        "UPDATE tr_gateway_authorization SET terminal_at=NULL "
        "WHERE authorization_id=@authorization_id AND terminal_at IS NOT NULL"
    )
    assert batch[2][0] == (
        "UPDATE tr_reservation SET terminal_at=NULL "
        "WHERE reservation_id=@rid AND terminal_at IS NOT NULL"
    )
    inserted = batch[0][1]
    assert {name: value for name, value in inserted.items() if name.startswith("auto_refill_")} == {
        "auto_refill_workspace_id": ws, "auto_refill_status": "pending",
        "auto_refill_attempts": 0, "auto_refill_last_error": None,
        "auto_refill_next_attempt_at": inserted["next_attempt_at"],
        "auto_refill_lease_owner": None, "auto_refill_leased_until": None,
        "auto_refill_enqueued_at": inserted["created_at"],
        "auto_refill_updated_at": inserted["created_at"], "auto_refill_terminal_at": None,
    }
    assert all(set(params) == set(types) for _, params, types in batch)
    assert batch[1][1] == {"authorization_id": auth.id}
    assert batch[2][1] == {"rid": auth.credit_reservation_id}
    # The done UPDATE returns the stored reservation; its dependent retention
    # and evidence writes share the next RPC. Expand batches to pin SQL order.
    final_batches = [params["statements"] for _, sql, params in settle_operations if sql == "BATCH"]
    assert [len(group) for group in final_batches] == [3, 11]
    settle_operations = [
        (reader, " ".join(statement.split()), values)
        for reader, sql, params in settle_operations
        for statement, values in (
            [(statement, values) for statement, values, _ in params["statements"]]
            if sql == "BATCH" else [(sql, params)]
        )
    ]
    expected = [
        ("ro", "SELECT", "tr_gateway_authorization"),
        ("t1", "INSERT", "tr_settle_outbox"),
        ("t1", "UPDATE", "tr_gateway_authorization"),
        ("t1", "UPDATE", "tr_reservation"),
        ("t1", "COMMIT", ""),
        ("ro", "SELECT", "tr_settle_outbox"),
        ("t3", "SELECT", "tr_reservation"),
        ("t3", "UPDATE", "tr_reservation"),
        ("t3", "UPDATE", "tr_gateway_authorization"),
        ("t3", "UPDATE", "tr_settle_outbox"),
        ("t3", "UPDATE", "tr_gateway_authorization"),
        ("t3", "UPDATE", "tr_reservation"),
        ("t3", "INSERT", "tr_generation"),
        ("t3", "INSERT", "tr_operational_analytics_outbox"),
        ("t3", "UPDATE exclusive", "tr_credit_balance"),
        ("t3", "UPDATE", "tr_credit_balance"),
        ("t3", "UPDATE exclusive", "tr_key_limit"),
        ("t3", "UPDATE exclusive", "tr_key_limit"),
        ("t3", "COMMIT", ""),
        ("ro", "SELECT", "tr_entities"),
    ]
    transactions: dict[Any, str] = {}
    observed = []
    for reader, sql, _params in settle_operations:
        phase = "ro"
        if isinstance(reader, _FakeTransaction):
            if reader not in transactions:
                transactions[reader] = ["t1", "t3", "t4"][len(transactions)]
            phase = transactions[reader]
        table = re.search(r"(?:FROM|INTO|UPDATE) (tr_\w+)", sql)
        observed.append((phase, _verb(sql), table[1] if table else ""))
    assert len(settle_operations) == 20
    assert observed == expected
    params = [params for _, _, params in settle_operations]
    statements = [sql for _, sql, _ in settle_operations]
    cost = data["cost_microdollars"]
    assert params[0] == {"authorization_id": auth.id}
    assert {name: params[1][name] for name in (
        "authorization_id", "intent_kind", "reservation_id", "actual_cost_micro",
        "auto_refill_workspace_id", "auto_refill_status", "selected_endpoint_id",
    )} == {
        "authorization_id": auth.id, "intent_kind": "settle",
        "reservation_id": auth.credit_reservation_id, "actual_cost_micro": cost,
        "auto_refill_workspace_id": ws, "auto_refill_status": "pending",
        "selected_endpoint_id": ENDPOINT_ID,
    }
    assert json.loads(params[1]["settle_body"])["actual_output_tokens"] == 7
    assert "SET terminal_at=NULL" in statements[2] and "SET terminal_at=NULL" in statements[3]
    assert params[6] == {"rid": auth.credit_reservation_id}
    assert statements[7].endswith("WHERE reservation_id=@rid AND settled=false")
    assert params[7] == {
        "rid": auth.credit_reservation_id, "actual": cost, "sut": "Credits", "terminal_at": None,
    }
    assert statements[8].endswith("WHERE authorization_id=@authorization_id AND settled=false")
    assert params[8]["authorization_id"] == auth.id
    payload = json.loads(params[8]["payload"])
    assert payload["workspace_id"] == ws and payload["key_hash"] == key.hash
    assert payload["credit_reservation_id"] == auth.credit_reservation_id
    assert payload["finalized_cost_microdollars"] == cost
    assert params[9]["aid"] == auth.id and params[9]["kind"] == "settle"
    assert params[9]["lease_owner"] is None and params[9]["status"] == "done"
    assert "lease_owner IS NULL" in statements[9]
    from trusted_router.spend_windows import window_floors
    from trusted_router.storage_gcp_counter_dml import (
        lock_credit_release_statement,
        release_credit_no_debt_statement,
        release_key_statement,
    )

    assert final_batches[-1][-4] == lock_credit_release_statement(
        store._param_types, ws, ESTIMATE, shard=0,
    )
    assert final_batches[-1][-3] == release_credit_no_debt_statement(
        store._param_types, ws, ESTIMATE, cost, shard=0,
    )
    assert final_batches[-1][-2:] == [
        release_key_statement(
            store._param_types, key.hash, ESTIMATE, cost, shard=0,
            book_to_byok=False, window_floors=window_floors(now), windows=windows,
        )
        for windows in ("current", "stale")
    ]
    assert params[14] == {"hold": ESTIMATE, "ws": ws, "shard": 0}
    assert params[15] == {"hold": ESTIMATE, "actual": cost, "ws": ws, "shard": 0}
    assert params[16]["kh"] == key.hash and params[16]["hold"] == ESTIMATE
    assert params[16]["actual"] == cost and params[17] == params[16]
    assert params[19] == {"kind": "broadcast_destination_by_workspace", "prefix": ws + "#"}
    assert _typed_credit(db, ws)["total_usage"] == cost


def _assert_refill_repair(
    calls: list[tuple[Any, str, dict[str, Any]]], auth: GatewayAuthorization, *, reread: bool,
) -> None:
    [index] = [i for i, (_, sql, _) in enumerate(calls)
               if sql.startswith("UPDATE tr_settle_outbox SET auto_refill_workspace_id=")]
    transaction, sql, params = calls[index]
    assert "AND intent_kind='settle' AND auto_refill_status IS NULL" in sql
    assert params["workspace_id"] == auth.workspace_id and params["aid"] == auth.id
    assert params["next_at"] >= params["now"]
    assert calls[index + 1] == (transaction, "COMMIT", {})
    reads = [(sql, params) for reader, sql, params in calls[index + 2:]
             if isinstance(reader, _FakeSnapshot) and "auto_refill_workspace_id" in sql]
    assert len(reads) == int(reread)
    confirmation_index = index + 2 if reread else index + 1
    claims = [i for i, (_, statement, _) in enumerate(calls)
              if statement.startswith("UPDATE tr_reservation SET settled=true")]
    if claims:
        assert confirmation_index < claims[0], "refill confirmation must precede reservation claim"
    if reread:
        assert calls[index + 2][1] == reads[0][0]
        assert reads[0][1] == {"aid": auth.id}
        assert "intent_kind='settle'" in reads[0][0]


@pytest.mark.parametrize("case", ["existing", "different_workspace", "historical", "leased", "corrected", "inserted_other_workspace"])
def test_nonfresh_settle_keeps_refill_repair(
    prod_shaped_store: tuple[Any, Any],
    settle_operations: list[tuple[Any, str, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    case: str,
) -> None:
    store, db = prod_shaped_store
    ws = "ws-refill-repair"
    _seed_credit(store, ws)
    key = _make_key(store, ws)
    auth = _typed_authorization(store, workspace_id=ws, key_hash=key.hash)
    outbox = _outbox(store)
    if case == "inserted_other_workspace":
        # The injected INSERT is the two-commit enqueue; a fresh one-commit
        # settle never calls it. Every other case already has an intent row,
        # so its one-commit attempt declines (ALREADY_EXISTS) on its own.
        request.getfixturevalue("two_commit_settle")
        enqueue = SpannerSettleOutbox.enqueue

        def wrong_workspace(self: Any, row: SettleOutboxRow, **kwargs: Any) -> str:
            row.auto_refill_workspace_id = "ws-other"
            return enqueue(self, row, **kwargs)

        monkeypatch.setattr(SpannerSettleOutbox, "enqueue", wrong_workspace)
    else:
        row = _row(auth, origin="typed", cost=123)
        if case not in {"historical", "leased"}:
            row.auto_refill_workspace_id = "ws-other" if case == "different_workspace" else ws
        outbox.enqueue(row)
        if case == "historical":
            db.settle_outbox[(auth.id, "settle")].update(status="dead", next_attempt_at=None)
        elif case == "leased":
            [claimed] = outbox.claim(lease_seconds=300)
            assert claimed.lease_owner is not None
    settle_operations.clear()
    data = _internal_settle(auth, actual_output_tokens=70 if case == "corrected" else 7)
    _assert_refill_repair(settle_operations, auth, reread=case not in {"historical", "leased"})
    row_after = db.settle_outbox[(auth.id, "settle")]
    if case in {"different_workspace", "inserted_other_workspace"}:
        assert data["disposition"] == "intent_durable"
        assert row_after["auto_refill_workspace_id"] == "ws-other"
        assert _typed_credit(db, ws)["reserved"] == ESTIMATE
        assert not any(sql.startswith("UPDATE tr_reservation SET settled=true")
                       for _, sql, _ in settle_operations)
    else:
        assert row_after["auto_refill_workspace_id"] == ws
        assert row_after["auto_refill_status"] == "pending"
        assert db.gateway_authorizations[auth.id]["settled"] is True
        if case == "corrected":
            assert row_after["actual_cost_micro"] == data["cost_microdollars"] != 123
            [refresh] = [params for _, sql, params in settle_operations
                         if sql.startswith("UPDATE tr_settle_outbox SET settle_origin=")]
            assert json.loads(refresh["settle_body"])["actual_output_tokens"] == 70
        if case == "leased":
            assert row_after["lease_owner"] == claimed.lease_owner
            assert row_after["actual_cost_micro"] == 123


@pytest.mark.parametrize("existing", [False, True])
def test_request_snapshot_loses_to_refund_after_s1(
    prod_shaped_store: tuple[Any, Any],
    settle_operations: list[tuple[Any, str, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    existing: bool,
) -> None:
    if not existing:
        # The race window between the enqueue and finalize commits exists only
        # in the two-commit flow (an existing intent declines one-commit itself).
        # tests/test_settle_one_commit.py covers the one-commit counterpart.
        request.getfixturevalue("two_commit_settle")
    store, db = prod_shaped_store
    ws = "ws-refund-race-rtt"
    _seed_credit(store, ws)
    key = _make_key(store, ws)
    auth = _typed_authorization(store, workspace_id=ws, key_hash=key.hash)
    if existing:
        _outbox(store).enqueue(replace(_row(auth), auto_refill_workspace_id=ws))
    original = type(store).typed_finalize_gateway_authorization_result
    before_claim: list[int] = []

    def refund_first(self: Any, authorization_id: str, **kwargs: Any) -> TypedFinalizeResult:
        # This refund commits after S1/T1/T2 and before the stale request's T3.
        snapshot = kwargs["authorization_snapshot"]
        assert isinstance(snapshot, GatewayAuthorization) and snapshot.settled is False
        assert original(self, authorization_id, success=False, actual_microdollars=0,
                        selected_usage_type="Credits").finalized
        before_claim.append(len(settle_operations))
        return original(self, authorization_id, **kwargs)

    monkeypatch.setattr(type(store), "typed_finalize_gateway_authorization_result", refund_first)
    settle_operations.clear()
    data = _internal_settle(auth)
    if existing:
        _assert_refill_repair(settle_operations, auth, reread=True)
    stale = settle_operations[before_claim[0]:]
    [claim] = [(sql, params) for _, sql, params in stale
               if sql.startswith("UPDATE tr_reservation SET settled=true")]
    assert claim[0].endswith("WHERE reservation_id=@rid AND settled=false")
    assert claim[1]["rid"] == auth.credit_reservation_id and claim[1]["actual"] > 0
    # The counter statements carry the exclusive-scan hint; look behind it.
    assert not any(sql.removeprefix(_EXCLUSIVE).startswith((
        "UPDATE tr_credit_balance", "UPDATE tr_key_limit",
        "UPDATE tr_gateway_authorization SET settled=true",
    )) for _, sql, _ in stale)
    assert db.reservations[auth.credit_reservation_id]["actual_micro"] == 0
    assert db.gateway_authorizations[auth.id]["finalization_outcome"] == "refunded"
    assert _typed_credit(db, ws)["total_usage"] == 0
    assert _typed_credit(db, ws)["reserved"] == 0
    assert _typed_key(db, key.hash)["usage"] == 0
    assert data["already_settled"] is True
    # A replay uses its own S1 and does no enqueue/attachment/finalize.
    settle_operations.clear()
    assert _internal_settle(auth)["already_settled"] is True
    assert len(settle_operations) == 2  # S1 plus the existing terminal refresh.
    assert all(isinstance(reader, _FakeSnapshot) and
               "FROM tr_gateway_authorization" in sql and
               params == {"authorization_id": auth.id}
               for reader, sql, params in settle_operations)


@pytest.mark.parametrize(
    "method", ["typed_settle_one_commit_result", "typed_finalize_gateway_authorization_result"],
)
def test_route_finalize_snapshot_preserves_types_and_is_detached(
    prod_shaped_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    method: str,
) -> None:
    from fastapi import BackgroundTasks

    from trusted_router.routes.internal.gateway import _settle_gateway_authorization
    from trusted_router.schemas import GatewaySettleRequest

    if method == "typed_finalize_gateway_authorization_result":
        request.getfixturevalue("two_commit_settle")
    store, _db = prod_shaped_store
    ws = "ws-route-snapshot-copy"
    _seed_credit(store, ws)
    key = _make_key(store, ws)
    auth = _typed_authorization(store, workspace_id=ws, key_hash=key.hash)
    auth.usage_type = UsageType.CREDITS
    auth.tags = {"frozen": "original"}
    expected = copy.deepcopy(auth)
    original = getattr(type(store), method)
    received: list[GatewayAuthorization] = []

    def finalize(self: Any, authorization_id: str, **kwargs: Any) -> TypedFinalizeResult:
        snapshot = kwargs["authorization_snapshot"]
        assert isinstance(snapshot, GatewayAuthorization)
        assert isinstance(snapshot.usage_type, UsageType)
        assert snapshot.usage_type.is_byok() is False
        assert asdict(snapshot) == asdict(expected)
        assert snapshot is not auth
        received.append(snapshot)
        snapshot.tags["frozen"] = "changed inside finalize"
        snapshot.candidate_model_ids.append("snapshot-only-model")
        assert asdict(auth) == asdict(expected)
        return original(self, authorization_id, **kwargs)

    monkeypatch.setattr(type(store), method, finalize)
    data = _settle_gateway_authorization(
        GatewaySettleRequest(**_settle_json(auth.id)),
        success=True,
        settings=Settings(environment="test", service_surface="internal", settle_outbox_enabled=True),
        background_tasks=BackgroundTasks(),
        _authorization=auth,
    )["data"]
    assert data["disposition"] == "finalized"
    assert len(received) == 1
    assert asdict(auth) == asdict(expected)


def test_finalize_request_snapshot_is_detached_and_identity_checked(
    prod_shaped_store: tuple[Any, Any],
) -> None:
    store, db = prod_shaped_store
    ws = "ws-snapshot-copy"
    _seed_credit(store, ws)
    key = _make_key(store, ws)
    auth = _typed_authorization(store, workspace_id=ws, key_hash=key.hash)
    auth.tags = {"frozen": "original"}
    snapshot = copy.deepcopy(auth)
    auth.tags["frozen"] = "changed"
    kwargs = dict(authorization_snapshot=snapshot, success=True,
                  actual_microdollars=70, selected_usage_type="Credits")
    with pytest.raises(ValueError, match="do not match"):
        store.typed_finalize_gateway_authorization_result("another-id", **kwargs)
    assert store.typed_finalize_gateway_authorization_result(auth.id, **kwargs).finalized
    assert auth.settled is False
    assert snapshot.tags == {"frozen": "original"}
    assert snapshot.settled is False
    assert json.loads(db.gateway_authorizations[auth.id]["payload"])["tags"] == {"frozen": "original"}
    assert not store.typed_finalize_gateway_authorization_result(auth.id, **kwargs).finalized
    assert _typed_credit(db, ws)["total_usage"] == 70

def test_combined_settle_preserves_in_process_auto_refill(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, _db = fake_store
    ws = "ws-combined-auto-refill"
    _seed_credit(store, ws)
    key = _make_key(store, ws)
    auth = _typed_authorization(store, workspace_id=ws, key_hash=key.hash)
    charged: list[str] = []
    monkeypatch.setattr(
        "trusted_router.services.auto_refill.maybe_charge_after_settle",
        lambda workspace_id, **_kwargs: charged.append(workspace_id),
    )
    client = _client(
        Settings(
            environment="test",
            service_surface="combined",
            settle_outbox_enabled=True,
        )
    )

    response = client.post("/v1/internal/gateway/settle", json=_settle_json(auth.id))

    assert response.status_code == 200, response.text
    assert charged == [ws]
    assert _outbox(store).get_auto_refill(auth.id) is None


def test_inline_failure_after_stripe_then_cross_minute_drain_creates_one_payment_intent(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One settlement has one Stripe identity across combined and control paths."""
    store, db = fake_store
    ws = "ws-auto-refill-cross-surface"
    _seed_credit(store, ws, total=1_000_000)
    # Auto refill requires an active workspace as well as credit metadata.
    store._write_entity("workspace", ws, Workspace(ws, "Refill test", "owner-refill-test"))
    store.update_auto_refill_settings(
        ws,
        enabled=True,
        threshold_microdollars=5_000_000,
        amount_microdollars=20_000_000,
    )
    store.set_stripe_customer(
        ws,
        customer_id="cus_cross_surface",
        payment_method_id="pm_cross_surface",
    )
    key = _make_key(store, ws, limit=None)
    auth = _typed_authorization(store, workspace_id=ws, key_hash=key.hash)
    row = _row(auth)
    row.auto_refill_workspace_id = ws
    outbox = _outbox(store)
    assert outbox.enqueue(row) == "inserted"

    class CrossingMinute(dt.datetime):
        current = dt.datetime(2030, 1, 1, 12, 0, 59, tzinfo=dt.UTC)

        @classmethod
        def now(cls, tz: dt.tzinfo | None = None) -> dt.datetime:
            return cls.current if tz is not None else cls.current.replace(tzinfo=None)

    monkeypatch.setattr(refill_claim, "datetime", CrossingMinute)
    submitted_keys: list[str] = []
    created_by_key: dict[str, Any] = {}

    def create_payment_intent(**kwargs: Any) -> Any:
        idem = str(kwargs["idempotency_key"])
        submitted_keys.append(idem)
        intent = created_by_key.setdefault(idem, type("Intent", (), {"id": "pi_once"})())
        if len(submitted_keys) == 1:
            raise RuntimeError("response lost after Stripe accepted the PaymentIntent")
        return intent

    monkeypatch.setattr("stripe.PaymentIntent.create", create_payment_intent)
    combined = _client(
        Settings(
            environment="test",
            service_surface="combined",
            settle_outbox_enabled=True,
            stripe_secret_key="sk_test_combined",  # noqa: S106 - fixture credential.
        )
    )

    response = combined.post("/v1/internal/gateway/settle", json=_settle_json(auth.id))

    assert response.status_code == 200, response.text
    CrossingMinute.current = dt.datetime(2030, 1, 1, 12, 6, tzinfo=dt.UTC)
    db.settle_outbox[(auth.id, "settle")]["auto_refill_next_attempt_at"] = EXPIRED_AT
    drained = auto_refill_drain_mod.drain_auto_refill_outbox(
        Settings(
            environment="test",
            service_surface="control",
            stripe_secret_key="sk_test_control",  # noqa: S106 - fixture credential.
        ),
        limit=10,
    )

    assert drained["claimed"] == 1
    assert submitted_keys == [
        f"auto-refill-settlement:{auth.id}",
        f"auto-refill-settlement:{auth.id}",
    ]
    assert len(created_by_key) == 1


@pytest.mark.parametrize("existing_status", ("leased", "dead"))
def test_internal_settle_attaches_refill_to_pre_cutover_row_before_finalize(
    fake_store: tuple[Any, Any],
    existing_status: str,
) -> None:
    """A pre-cutover settlement row cannot silently lose its refill sub-work."""
    store, db = fake_store
    ws = f"ws-pre-cutover-{existing_status}"
    _seed_credit(store, ws)
    key = _make_key(store, ws)
    auth = _typed_authorization(store, workspace_id=ws, key_hash=key.hash)
    outbox = _outbox(store)
    assert outbox.enqueue(_row(auth, origin="typed")) == "inserted"
    if existing_status == "leased":
        [claimed] = outbox.claim(lease_seconds=300)
        assert claimed.authorization_id == auth.id
    else:
        db.settle_outbox[(auth.id, "settle")].update(
            status="dead",
            next_attempt_at=None,
        )
    client = _client(
        Settings(
            environment="test",
            service_surface="internal",
            settle_outbox_enabled=True,
        )
    )

    response = client.post("/v1/internal/gateway/settle", json=_settle_json(auth.id))

    assert response.status_code == 200, response.text
    settled = store.get_gateway_authorization(auth.id)
    assert settled is not None and settled.settled is True
    refill = outbox.get_auto_refill(auth.id)
    assert refill is not None
    assert refill.workspace_id == ws
    assert refill.status == "pending"


def test_auto_refill_drain_is_idempotent_after_duplicate_enqueue(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, db = fake_store
    ws = "ws-auto-refill-duplicate"
    _seed_credit(store, ws)
    key = _make_key(store, ws)
    auth = _typed_authorization(store, workspace_id=ws, key_hash=key.hash)
    row = _row(auth)
    outbox = _outbox(store)
    assert outbox.enqueue(row) == "inserted"
    row.auto_refill_workspace_id = ws
    assert outbox.enqueue(row) == "refreshed"
    db.settle_outbox[(auth.id, "settle")]["auto_refill_next_attempt_at"] = EXPIRED_AT
    # Settled with its charge, as the finalize records it: the refill drain
    # checks only once a settle's charge is booked
    # (refill_followups.booking_evidence).
    settled_auth = GatewayAuthorization(**{
        **auth.__dict__,
        "settled": True,
        "finalization_outcome": "settled",
        "finalized_cost_microdollars": row.actual_cost_micro,
    })
    monkeypatch.setattr(
        type(store),
        "get_gateway_authorization",
        lambda _self, _authorization_id: settled_auth,
    )
    calls: list[tuple[str, str | None]] = []

    def charge(
        workspace_id: str,
        *,
        settings: Settings,
        idempotency_key: str | None = None,
    ) -> AutoRefillOutcome:
        _ = settings
        calls.append((workspace_id, idempotency_key))
        return AutoRefillOutcome(fired=True, reason="charged", payment_intent_id="pi_once")

    monkeypatch.setattr(auto_refill_drain_mod, "maybe_charge_after_settle", charge)
    settings = Settings(
        environment="test",
        service_surface="control",
        stripe_secret_key="sk_test_control",  # noqa: S106 - fixture credential.
    )

    first = auto_refill_drain_mod.drain_auto_refill_outbox(settings, limit=10)
    second = auto_refill_drain_mod.drain_auto_refill_outbox(settings, limit=10)

    assert first["claimed"] == 1
    assert second["claimed"] == 0
    assert calls == [(ws, f"auto-refill-settlement:{auth.id}")]
    queued = outbox.get_auto_refill(auth.id)
    assert queued is not None and queued.status == "done"


def _iso_seconds_from_now(seconds: int) -> str:
    moment = dt.datetime.now(dt.UTC).replace(microsecond=0) + dt.timedelta(seconds=seconds)
    return moment.isoformat().replace("+00:00", "Z")


def _drain_refill_row_with(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
    *,
    enqueued_at: str,
    next_attempt_at: str,
) -> tuple[dict[str, Any], list[str]]:
    """Queue one refill check with the given queue and due times, run one
    drain pass, and return its result and the alerts it raised."""
    store, db = fake_store
    auth = _bare_authorization("gwa-refill-freshness")
    row = _row(auth)
    row.auto_refill_workspace_id = auth.workspace_id
    _outbox(store).enqueue(row)
    queued = db.settle_outbox[(auth.id, "settle")]
    queued["auto_refill_enqueued_at"] = enqueued_at
    queued["auto_refill_next_attempt_at"] = next_attempt_at
    alerts: list[str] = []
    monkeypatch.setattr(
        auto_refill_drain_mod,
        "ops_alert",
        lambda message, **_kwargs: alerts.append(message),
    )
    result = auto_refill_drain_mod.drain_auto_refill_outbox(
        Settings(environment="test", service_surface="control"),
        limit=10,
    )
    return result, alerts


def test_refill_check_the_drain_has_not_taken_for_five_minutes_is_stale(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, alerts = _drain_refill_row_with(
        fake_store,
        monkeypatch,
        enqueued_at=_iso_seconds_from_now(-7 * 60),
        next_attempt_at=_iso_seconds_from_now(-6 * 60),
    )

    assert result["overdue_seconds"] >= auto_refill_drain_mod.STALE_AFTER_SECONDS
    assert [m.split(" overdue_seconds=")[0] for m in alerts] == ["ALERT auto-refill outbox stale"]


def test_refill_check_waiting_on_its_retry_is_not_stale(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A check that met another check's charge in flight (pending) waits
    # RETRY_AFTER_SECONDS by design. Six minutes after it was queued it
    # is older than five minutes but not yet due, and the drain is not behind.
    result, alerts = _drain_refill_row_with(
        fake_store,
        monkeypatch,
        enqueued_at=_iso_seconds_from_now(-6 * 60),
        next_attempt_at=_iso_seconds_from_now(4 * 60),
    )

    assert result["oldest_age_seconds"] >= auto_refill_drain_mod.STALE_AFTER_SECONDS
    assert result["overdue_seconds"] == 0
    assert result["claimed"] == 0
    assert alerts == []


def test_refill_check_held_half_an_hour_raises_the_held_alert(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, alerts = _drain_refill_row_with(
        fake_store,
        monkeypatch,
        enqueued_at=_iso_seconds_from_now(-auto_refill_drain_mod.HELD_AFTER_SECONDS - 60),
        next_attempt_at=_iso_seconds_from_now(60),
    )

    assert result["oldest_age_seconds"] >= auto_refill_drain_mod.HELD_AFTER_SECONDS
    assert result["overdue_seconds"] == 0
    assert [m.split(" oldest_age_seconds=")[0] for m in alerts] == ["ALERT auto-refill outbox held"]


def test_refill_retry_a_few_seconds_overdue_is_not_stale(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The production case: the retry after a lost claim comes due and the
    # next pass takes it a few seconds late, 374 s after it was queued.
    result, alerts = _drain_refill_row_with(
        fake_store,
        monkeypatch,
        enqueued_at=_iso_seconds_from_now(-374),
        next_attempt_at=_iso_seconds_from_now(-14),
    )

    assert result["oldest_age_seconds"] >= auto_refill_drain_mod.STALE_AFTER_SECONDS
    assert result["overdue_seconds"] < auto_refill_drain_mod.STALE_AFTER_SECONDS
    assert alerts == []


class _RefillClock:
    """One stopped clock for the refill outbox and its drain."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from trusted_router import storage_gcp_settle_outbox

        self.now = dt.datetime(2026, 12, 15, 20, 35, tzinfo=dt.UTC)
        monkeypatch.setattr(storage_gcp_settle_outbox, "_iso_now", lambda: self.iso(0))
        monkeypatch.setattr(auto_refill_drain_mod, "_now", lambda: self.now)

    def iso(self, seconds: int) -> str:
        return (self.now + dt.timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")

    def until_due(self, queued: dict[str, Any]) -> float:
        due = str(queued["auto_refill_next_attempt_at"]).replace("Z", "+00:00")
        return (dt.datetime.fromisoformat(due) - self.now).total_seconds()

    def advance(self, seconds: int) -> None:
        self.now += dt.timedelta(seconds=seconds)


def _drain_settled_refill_check_with_outcome(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
    outcome: AutoRefillOutcome,
    *,
    clock: _RefillClock | None = None,
    attempts: int = 0,
) -> tuple[Any, list[str], dict[str, Any]]:
    """Run one pass over a due check whose settle is booked and whose charge
    check returns `outcome`; return the outbox, the alerts and the row."""
    store, db = fake_store
    ws = "ws-auto-refill-outcome"
    _seed_credit(store, ws)
    key = _make_key(store, ws)
    auth = _typed_authorization(store, workspace_id=ws, key_hash=key.hash)
    row = _row(auth)
    row.auto_refill_workspace_id = ws
    outbox = _outbox(store)
    assert outbox.enqueue(row) == "inserted"
    queued = db.settle_outbox[(auth.id, "settle")]
    queued["auto_refill_attempts"] = attempts
    clock = clock or _RefillClock(monkeypatch)
    queued["auto_refill_enqueued_at"] = clock.iso(-61)
    queued["auto_refill_next_attempt_at"] = clock.iso(-1)
    settled_auth = GatewayAuthorization(**{
        **auth.__dict__,
        "settled": True,
        "finalization_outcome": "settled",
        "finalized_cost_microdollars": row.actual_cost_micro,
    })
    monkeypatch.setattr(
        type(store),
        "get_gateway_authorization",
        lambda _self, _authorization_id: settled_auth,
    )
    monkeypatch.setattr(
        auto_refill_drain_mod,
        "maybe_charge_after_settle",
        lambda _workspace_id, **_kwargs: outcome,
    )
    alerts: list[str] = []
    monkeypatch.setattr(
        auto_refill_drain_mod,
        "ops_alert",
        lambda message, **_kwargs: alerts.append(message),
    )
    result = auto_refill_drain_mod.drain_auto_refill_outbox(
        Settings(environment="test", service_surface="control"),
        limit=10,
    )
    assert result["claimed"] == 1
    return outbox, alerts, db.settle_outbox[(auth.id, "settle")]


def test_lost_refill_claim_looks_again_in_a_minute_and_spends_no_attempt(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Nothing was charged, and an owner's edit loses the claim just as another
    # check's charge does: a customer below the threshold must not wait five
    # minutes for that, and the early look must not use up an attempt.
    clock = _RefillClock(monkeypatch)
    _outbox_, alerts, queued = _drain_settled_refill_check_with_outcome(
        fake_store,
        monkeypatch,
        AutoRefillOutcome(False, "account_changed", retryable=True),
        clock=clock,
    )

    assert alerts == []
    assert queued["auto_refill_status"] == "pending"
    assert clock.until_due(queued) == 60
    assert int(queued["auto_refill_attempts"]) == 0
    # Six minutes after it was queued the check is older than the stale
    # threshold but not due, and a pass raises nothing.
    queued["auto_refill_enqueued_at"] = clock.iso(-6 * 60)
    second = auto_refill_drain_mod.drain_auto_refill_outbox(
        Settings(environment="test", service_surface="control"),
        limit=10,
    )
    assert second["claimed"] == 0
    assert second["overdue_seconds"] == 0
    assert alerts == []


@pytest.mark.parametrize("reason", ["pending", "rate_limited", "stripe_error:APIConnectionError"])
def test_other_retryable_refill_outcomes_wait_five_minutes_and_spend_an_attempt(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
    reason: str,
) -> None:
    # A charge may be in flight or have just failed: only a lost claim, where
    # nothing was sent to Stripe, looks again sooner.
    clock = _RefillClock(monkeypatch)
    _outbox_, _alerts, queued = _drain_settled_refill_check_with_outcome(
        fake_store, monkeypatch, AutoRefillOutcome(False, reason, retryable=True), clock=clock,
    )

    assert clock.until_due(queued) == 300
    assert int(queued["auto_refill_attempts"]) == 1


def test_a_lost_claim_near_the_attempt_limit_outlasts_the_failed_charges_cooldown(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Ten attempts spent, then another check's charge takes the claim and is
    # declined. The early look meets that charge's cooldown; the check must
    # still be alive to charge once the cooldown has passed.
    outcomes = iter([
        AutoRefillOutcome(False, "account_changed", retryable=True),
        AutoRefillOutcome(False, "rate_limited", retryable=True),
        AutoRefillOutcome(True, "charged", payment_intent_id="pi_after_cooldown"),
    ])
    clock = _RefillClock(monkeypatch)
    _outbox_, alerts, _queued = _drain_settled_refill_check_with_outcome(
        fake_store, monkeypatch, next(outcomes), clock=clock, attempts=10,
    )
    _store, db = fake_store
    key = next(iter(db.settle_outbox))
    monkeypatch.setattr(
        auto_refill_drain_mod, "maybe_charge_after_settle", lambda _ws, **_kw: next(outcomes),
    )
    for wait, expected in ((60, "pending"), (300, "done")):
        assert clock.until_due(db.settle_outbox[key]) == wait
        clock.advance(wait)
        auto_refill_drain_mod.drain_auto_refill_outbox(
            Settings(environment="test", service_surface="control"), limit=10,
        )
        assert db.settle_outbox[key]["auto_refill_status"] == expected

    assert alerts == []


def test_a_rescheduled_refill_check_is_not_taken_from_an_older_list(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Two workers list the same due row. The first takes it and reschedules
    # it; the second must not then take it ahead of its retry time.
    clock = _RefillClock(monkeypatch)
    store, db = fake_store
    auth = _bare_authorization("gwa-refill-race")
    row = _row(auth)
    row.auto_refill_workspace_id = auth.workspace_id
    outbox = _outbox(store)
    outbox.enqueue(row)
    queued = db.settle_outbox[(auth.id, "settle")]
    queued["auto_refill_next_attempt_at"] = clock.iso(-1)
    second_workers_list = outbox.due_auto_refills(limit=10)
    [taken] = outbox.claim_auto_refills(limit=10)
    assert outbox.resolve_auto_refill(
        auth.id, lease_owner=str(taken.lease_owner), done=False, retry_after_seconds=300,
    ) == "pending"

    assert [r.authorization_id for r in second_workers_list] == [auth.id]
    assert not outbox._claim_auto_refill_one(
        auth.id, owner="second-worker", lease_until=clock.iso(60),
    )


def test_refill_drain_pass_logs_what_it_did(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO", logger=auto_refill_drain_mod.logger.name)
    _drain_settled_refill_check_with_outcome(
        fake_store, monkeypatch, AutoRefillOutcome(False, "account_changed", retryable=True),
    )
    # A pass that takes nothing stays quiet.
    auto_refill_drain_mod.drain_auto_refill_outbox(
        Settings(environment="test", service_surface="control"), limit=10,
    )

    lines = [r.getMessage() for r in caplog.records if "auto_refill.outbox_pass" in r.getMessage()]
    assert len(lines) == 1
    assert lines[0].startswith(
        "auto_refill.outbox_pass claimed=1 outcomes=account_changed:1 depth=1 "
    )


def _late_refill_queue(
    fake_store: tuple[Any, Any], monkeypatch: pytest.MonkeyPatch,
) -> tuple[Any, list[str], list[str]]:
    """A queue both overdue and held whose row no pass can take (leased
    elsewhere); returns a pass, what reached Sentry, and the hour in force."""
    import sentry_sdk

    store, db = fake_store
    auth = _bare_authorization("gwa-refill-fleet")
    row = _row(auth)
    row.auto_refill_workspace_id = auth.workspace_id
    _outbox(store).enqueue(row)
    queued = db.settle_outbox[(auth.id, "settle")]
    clock = _RefillClock(monkeypatch)
    queued["auto_refill_enqueued_at"] = clock.iso(-40 * 60)
    queued["auto_refill_next_attempt_at"] = clock.iso(-10 * 60)
    queued["auto_refill_lease_owner"] = "another-instance"
    queued["auto_refill_leased_until"] = clock.iso(3600)
    sent: list[str] = []
    hour = ["2026-12-15T20"]
    monkeypatch.setattr(
        sentry_sdk, "capture_message", lambda message, **_kwargs: sent.append(message)
    )
    monkeypatch.setattr(auto_refill_drain_mod, "_alert_hour", lambda: hour[0])

    def one_pass() -> None:
        result = auto_refill_drain_mod.drain_auto_refill_outbox(
            Settings(environment="test", service_surface="control"), limit=10,
        )
        assert result["claimed"] == 0

    return one_pass, sent, hour


def test_a_late_refill_queue_alerts_once_per_hour_across_the_fleet(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 2026-12-15: every control instance saw the same late row, and one
    # condition became 59 events in 62 seconds. The claims must be in the
    # store the instances share, not in one process.
    store, _db = fake_store
    one_pass, sent, hour = _late_refill_queue(fake_store, monkeypatch)

    for _instance in range(20):
        one_pass()
    first_hour = [m.split("=")[0].rsplit(" ", 1)[0] for m in sent]
    assert first_hour == ["ALERT auto-refill outbox stale", "ALERT auto-refill outbox held"]
    for name in ("stale", "held"):
        claim = f"auto-refill-outbox|{name}@2026-12-15T20"
        assert store._read_entity(
            "webhook_event", f"auto-refill-outbox-alert#{claim}", dict
        ) is not None

    # Another instance already raised both for the next hour: silent here.
    hour[0] = "2026-12-15T21"
    for name in ("stale", "held"):
        assert store.record_webhook_event_once(
            "auto-refill-outbox-alert", f"auto-refill-outbox|{name}@2026-12-15T21"
        )
    one_pass()
    assert len(sent) == 2

    # Still late an hour on, with nobody else claiming: it says so again.
    hour[0] = "2026-12-15T22"
    one_pass()
    assert len(sent) == 4


def test_a_late_refill_queue_alerts_when_the_claim_cannot_be_recorded(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, _db = fake_store
    one_pass, sent, _hour = _late_refill_queue(fake_store, monkeypatch)
    tried: list[tuple[str, str]] = []

    def unavailable(_self: Any, source: str, event_id: str) -> bool:
        tried.append((source, event_id))
        raise RuntimeError("store unavailable")

    monkeypatch.setattr(type(store), "record_webhook_event_once", unavailable)
    one_pass()

    assert tried == [
        ("auto-refill-outbox-alert", "auto-refill-outbox|stale@2026-12-15T20"),
        ("auto-refill-outbox-alert", "auto-refill-outbox|held@2026-12-15T20"),
    ]
    assert len(sent) == 2


def test_reconcile_required_keeps_the_check_without_a_second_alert(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The charge check raises the reconcile alert itself, for every caller
    # (tests/test_auto_refill.py); the drain keeps the check and adds none.
    _outbox_, alerts, queued = _drain_settled_refill_check_with_outcome(
        fake_store,
        monkeypatch,
        AutoRefillOutcome(False, "reconcile_required", retryable=True),
    )

    assert alerts == []
    assert queued["auto_refill_status"] == "pending"
    assert int(queued["auto_refill_attempts"]) == 1


def test_one_workspaces_reconcile_alerts_do_not_hide_another(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import trusted_router.services.auto_refill as auto_refill_mod
    from trusted_router.sentry_config import SentryFloodgateConfig, _SentryFloodgate

    # Sentry's per-process cap admits a few events per fingerprint an hour.
    # One workspace's alert repeats on every retry; another workspace's first
    # alert must still be admitted.
    gate = _SentryFloodgate(SentryFloodgateConfig(), clock=lambda: 0.0)
    admitted: list[tuple[str, bool]] = []

    def capture(message: str, **kwargs: Any) -> None:
        workspace = message.split("workspace_id=")[1].split(" ")[0]
        admitted.append((workspace, gate.allow({"fingerprint": kwargs["fingerprint"]})))

    from collections import OrderedDict

    monkeypatch.setattr(auto_refill_mod, "ops_alert", capture)
    monkeypatch.setattr(auto_refill_mod, "_reconcile_alerted", OrderedDict())
    # Each repeat a throttle interval apart, so every one is sent.
    now = [0.0]

    def later() -> float:
        now[0] += auto_refill_mod.RECONCILE_ALERT_INTERVAL_SECONDS
        return now[0]

    for _retry in range(SentryFloodgateConfig().max_events_per_fingerprint + 1):
        auto_refill_mod.alert_reconcile_required(
            "ws-reconcile-a", idempotency_key="auto-refill-settlement:a", clock=later,
        )
    auto_refill_mod.alert_reconcile_required("ws-reconcile-b", idempotency_key=None, clock=later)

    assert admitted[-1] == ("ws-reconcile-b", True)
    assert [ok for workspace, ok in admitted if workspace == "ws-reconcile-a"][-1] is False


def test_auto_refill_freshness_minima_are_chronological_across_formats(
    fake_store: tuple[Any, Any],
) -> None:
    store, db = fake_store
    outbox = _outbox(store)
    now = dt.datetime.now(dt.UTC).replace(microsecond=0)
    # Different rows hold the oldest queue time and the earliest due time,
    # in mixed representations, plus a row with no queue time (SQL MIN skips it).
    shapes = [
        ("gwa-fresh-a", (now - dt.timedelta(minutes=9)).isoformat(), now + dt.timedelta(minutes=2)),
        ("gwa-fresh-b", now - dt.timedelta(minutes=3), (now - dt.timedelta(minutes=1)).isoformat().replace("+00:00", "Z")),
        ("gwa-fresh-c", (now - dt.timedelta(minutes=10, seconds=-1)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), now + dt.timedelta(minutes=4)),
        ("gwa-fresh-d", None, now + dt.timedelta(minutes=1)),
    ]
    for auth_id, enqueued_at, next_attempt_at in shapes:
        auth = _bare_authorization(auth_id)
        row = _row(auth)
        row.auto_refill_workspace_id = auth.workspace_id
        outbox.enqueue(row)
        queued = db.settle_outbox[(auth.id, "settle")]
        queued["auto_refill_enqueued_at"] = enqueued_at
        queued["auto_refill_next_attempt_at"] = next_attempt_at

    oldest, earliest_due, depth = outbox.auto_refill_pending_freshness()

    assert depth == 4
    assert dt.datetime.fromisoformat(str(oldest).replace("Z", "+00:00")) == now - dt.timedelta(minutes=9, seconds=59)
    assert dt.datetime.fromisoformat(str(earliest_due).replace("Z", "+00:00")) == now - dt.timedelta(minutes=1)


def test_auto_refill_freshness_reads_only_the_sparse_pending_index(
    fake_store: tuple[Any, Any],
) -> None:
    store, _db = fake_store

    assert _outbox(store).auto_refill_pending_freshness() == (None, None, 0)


def test_auto_refill_pass_debounces_transient_store_errors_until_sustained(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    attempts = 0

    def transient_then_recover(
        _settings: Settings,
        *,
        limit: int,
    ) -> dict[str, Any]:
        nonlocal attempts
        assert limit == 10
        attempts += 1
        if attempts <= 4:
            raise DeadlineExceeded("temporary Spanner deadline")
        return {"claimed": 0}

    monkeypatch.setattr(
        auto_refill_drain_mod,
        "drain_auto_refill_outbox",
        transient_then_recover,
    )
    drain_pass = AutoRefillDrainPass()
    settings = Settings(environment="test", service_surface="control")

    with caplog.at_level(logging.INFO, logger=auto_refill_drain_mod.__name__):
        assert drain_pass.run(settings, limit=10) is None
        assert drain_pass.run(settings, limit=10) is None
        assert not [record for record in caplog.records if record.levelno >= logging.ERROR]

        assert drain_pass.run(settings, limit=10) is None
        alerts = [record for record in caplog.records if record.levelno >= logging.ERROR]
        assert len(alerts) == 1
        assert "consecutive_failures=3" in alerts[0].getMessage()

        assert drain_pass.run(settings, limit=10) is None
        assert len([record for record in caplog.records if record.levelno >= logging.ERROR]) == 1

        assert drain_pass.run(settings, limit=10) == {"claimed": 0}

    assert drain_pass.consecutive_transient_failures == 0
    assert any(
        "recovered after 4 transient failures" in record.getMessage() for record in caplog.records
    )


def test_auto_refill_pass_does_not_hide_application_bugs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(_settings: Settings, *, limit: int) -> dict[str, Any]:
        _ = limit
        raise ValueError("invalid queue row")

    monkeypatch.setattr(auto_refill_drain_mod, "drain_auto_refill_outbox", broken)

    with pytest.raises(ValueError, match="invalid queue row"):
        AutoRefillDrainPass().run(
            Settings(environment="test", service_surface="control"),
            limit=10,
        )


def test_settle_emits_timing_line(
    fake_store: tuple[Any, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    store, _db = fake_store
    ws = "ws-route-timing"
    _seed_credit(store, ws)
    key = _make_key(store, ws)
    auth = _typed_authorization(store, workspace_id=ws, key_hash=key.hash)
    client = _client(Settings(environment="test", settle_outbox_enabled=True))

    with caplog.at_level(logging.INFO, logger=GATEWAY_LOGGER):
        resp = client.post("/v1/internal/gateway/settle", json=_settle_json(auth.id))

    assert resp.status_code == 200, resp.text
    [record] = _settle_timing_records(caplog)
    message = record.getMessage()
    for field in TIMING_FIELDS:
        assert re.search(rf"\b{field}=\d+\.\d\b", message)
    assert isinstance(record.args, tuple)
    assert record.args[0] == auth.id
    assert record.args[2] == "typed"
    total_ms_arg = record.args[3]
    assert isinstance(total_ms_arg, float)
    assert total_ms_arg > 0


def test_settle_replay_emits_no_timing_line(
    fake_store: tuple[Any, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    store, _db = fake_store
    ws = "ws-route-timing-replay"
    _seed_credit(store, ws)
    key = _make_key(store, ws)
    auth = _typed_authorization(store, workspace_id=ws, key_hash=key.hash)
    client = _client(Settings(environment="test", settle_outbox_enabled=True))
    first = client.post("/v1/internal/gateway/settle", json=_settle_json(auth.id))
    assert first.status_code == 200, first.text
    caplog.clear()

    with caplog.at_level(logging.INFO, logger=GATEWAY_LOGGER):
        replay = client.post("/v1/internal/gateway/settle", json=_settle_json(auth.id))

    assert replay.status_code == 200, replay.text
    assert replay.json()["data"]["already_settled"] is True
    assert replay.json()["data"]["disposition"] == "already_finalized"
    assert _settle_timing_records(caplog) == []


def test_flag_on_refund_enqueues_refund_done_row(fake_store: tuple[Any, Any]) -> None:
    store, _db = fake_store
    ws = "ws-route-refund"
    _seed_credit(store, ws)
    key = _make_key(store, ws)
    auth = _typed_authorization(store, workspace_id=ws, key_hash=key.hash)
    client = _client(Settings(environment="test", settle_outbox_enabled=True))

    resp = client.post("/v1/internal/gateway/refund", json=_settle_json(auth.id))

    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["disposition"] == "finalized"
    row = _outbox(store).get(auth.id, "refund")
    assert row is not None
    assert row.status == "done"
    assert row.intent_kind == "refund"
    assert row.settle_origin == "typed"


def test_flag_off_settle_creates_no_outbox_row(fake_store: tuple[Any, Any]) -> None:
    store, _db = fake_store
    ws = "ws-route-off"
    _seed_credit(store, ws)
    key = _make_key(store, ws)
    auth = _typed_authorization(store, workspace_id=ws, key_hash=key.hash)
    client = _client(Settings(environment="test", settle_outbox_enabled=False))

    resp = client.post("/v1/internal/gateway/settle", json=_settle_json(auth.id))

    assert resp.status_code == 200, resp.text
    assert _outbox(store).get(auth.id, "settle") is None


def test_inline_finalize_false_leaves_outbox_pending(fake_store: tuple[Any, Any]) -> None:
    store, db = fake_store
    ws = "ws-route-free-first"
    _seed_credit(store, ws)
    key = _make_key(store, ws)
    auth = _typed_authorization(store, workspace_id=ws, key_hash=key.hash)
    freed = settle_atomic(
        store._database,
        store._param_types,
        reservation_id=auth.credit_reservation_id,
        actual_micro=0,
        settled_usage_type="Credits",
        success=False,
    )
    assert freed["outcome"] == SettleOutcome.SETTLED
    client = _client(
        Settings(environment="test", settle_outbox_enabled=True),
        raise_server_exceptions=False,
    )

    resp = client.post("/v1/internal/gateway/settle", json=_settle_json(auth.id))

    assert resp.status_code == 200, resp.text
    assert resp.json()["data"] == {
        "timing": resp.json()["data"]["timing"],
        "authorization_id": auth.id,
        "settled": False,
        "already_settled": False,
        "disposition": "intent_durable",
        "finalization_outcome": "pending",
        "cost_microdollars": 697,
        "cost": 0.000697,
        "model": MODEL_ID,
        "provider": "anthropic",
        "usage_type": "Credits",
    }
    row = _outbox(store).get(auth.id, "settle")
    assert row is not None and row.status == "pending"
    assert db.reservations[auth.credit_reservation_id]["actual_micro"] == 0


def test_enqueue_failure_does_not_fail_settle(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, db = fake_store
    ws = "ws-route-enqueue-fails"
    _seed_credit(store, ws)
    key = _make_key(store, ws)
    auth = _typed_authorization(store, workspace_id=ws, key_hash=key.hash)

    def fail_enqueue(
        self: SpannerSettleOutbox,
        row: SettleOutboxRow,
        *,
        initial_delay_seconds: int = 0,
    ) -> str:
        raise RuntimeError("insert unavailable")

    monkeypatch.setattr(SpannerSettleOutbox, "enqueue", fail_enqueue)
    client = _client(Settings(environment="test", settle_outbox_enabled=True))

    resp = client.post("/v1/internal/gateway/settle", json=_settle_json(auth.id))

    assert resp.status_code == 200, resp.text
    assert _typed_credit(db, ws)["total_usage"] == resp.json()["data"]["cost_microdollars"]
    assert db.reservations[auth.credit_reservation_id]["settled"] is True


def test_broadcast_enqueue_failure_after_commit_does_not_fail_or_double_charge(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    store, db = fake_store
    ws = "ws-route-broadcast-enqueue-fails"
    _seed_credit(store, ws)
    key = _make_key(store, ws)
    auth = _typed_authorization(store, workspace_id=ws, key_hash=key.hash)

    def fail_list_destinations(_workspace_id: str) -> list[Any]:
        raise DeadlineExceeded("broadcast store deadline exhausted")

    monkeypatch.setattr(store, "list_broadcast_destinations", fail_list_destinations)
    client = _client(Settings(environment="test", settle_outbox_enabled=True))

    with caplog.at_level(logging.ERROR, logger=GATEWAY_LOGGER):
        first = client.post("/v1/internal/gateway/settle", json=_settle_json(auth.id))

    assert first.status_code == 200, first.text
    charged = first.json()["data"]["cost_microdollars"]
    assert _typed_credit(db, ws)["total_usage"] == charged
    assert db.reservations[auth.credit_reservation_id]["settled"] is True
    assert any(
        "broadcast_metadata_enqueue_failed" in record.getMessage()
        and auth.workspace_id in record.getMessage()
        for record in caplog.records
    )

    replay = client.post("/v1/internal/gateway/settle", json=_settle_json(auth.id))

    assert replay.status_code == 200, replay.text
    assert replay.json()["data"]["already_settled"] is True
    assert _typed_credit(db, ws)["total_usage"] == charged


# Integration (drain + reaper)


def test_activity_pending_first_observation_parks_and_stamps_note(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, _db = fake_store
    auth = _bare_authorization("gwa-activity-fresh")
    ob = _outbox(store)
    ob.enqueue(_row(auth))
    monkeypatch.setattr(
        drain_mod,
        "apply_frozen_settle",
        lambda row: ApplyOutcome.ACTIVITY_PENDING,
    )

    result = drain_mod.drain_settle_outbox(10)

    assert result["claimed"] == 1
    assert result["outcomes"] == {ApplyOutcome.ACTIVITY_PENDING: 1}
    pending = ob.get(auth.id, "settle")
    assert pending is not None
    assert pending.status == "pending"
    assert pending.attempts == 0
    assert pending.lease_owner is None
    assert pending.last_error is not None
    note_prefix = f"{drain_mod._ACTIVITY_PARK_NOTE} since="
    assert pending.last_error.startswith(note_prefix)
    since = dt.datetime.fromisoformat(
        pending.last_error.removeprefix(note_prefix).replace("Z", "+00:00")
    )
    assert since.tzinfo is not None and since.utcoffset() is not None


def test_activity_pending_second_cycle_preserves_original_since(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, db = fake_store
    auth = _bare_authorization("gwa-activity-two-cycles")
    ob = _outbox(store)
    ob.enqueue(_row(auth))
    monkeypatch.setattr(
        drain_mod,
        "apply_frozen_settle",
        lambda row: ApplyOutcome.ACTIVITY_PENDING,
    )

    first = drain_mod.drain_settle_outbox(10)
    first_row = ob.get(auth.id, "settle")
    assert first["claimed"] == 1
    assert first_row is not None and first_row.last_error is not None
    first_since = first_row.last_error.removeprefix(f"{drain_mod._ACTIVITY_PARK_NOTE} since=")
    db.settle_outbox[(auth.id, "settle")]["next_attempt_at"] = "2000-01-01T00:00:00Z"

    second = drain_mod.drain_settle_outbox(10)

    second_row = ob.get(auth.id, "settle")
    assert second["claimed"] == 1
    assert second_row is not None and second_row.last_error is not None
    second_since = second_row.last_error.removeprefix(f"{drain_mod._ACTIVITY_PARK_NOTE} since=")
    assert second_since == first_since
    assert second_row.attempts == 0


def test_typed_park_preserves_expired_activity_window(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, db = fake_store
    auth = _bare_authorization("gwa-activity-typed-outage")
    ob = _outbox(store)
    ob.enqueue(_row(auth))
    since = dt.datetime.now(dt.UTC) - dt.timedelta(
        seconds=drain_mod._ACTIVITY_REPAIR_MAX_AGE_SECONDS + 1
    )
    activity_note = (
        f"{drain_mod._ACTIVITY_PARK_NOTE} since={since.isoformat().replace('+00:00', 'Z')}"
    )
    db.settle_outbox[(auth.id, "settle")]["last_error"] = activity_note
    outcomes = iter(
        [
            ApplyOutcome.PARK_TYPED_UNAVAILABLE,
            ApplyOutcome.ACTIVITY_PENDING,
        ]
    )
    monkeypatch.setattr(
        drain_mod,
        "apply_frozen_settle",
        lambda row: next(outcomes),
    )

    first = drain_mod.drain_settle_outbox(10)

    assert first["outcomes"] == {ApplyOutcome.PARK_TYPED_UNAVAILABLE: 1}
    pending = ob.get(auth.id, "settle")
    assert pending is not None and pending.status == "pending"
    assert pending.attempts == 0
    assert pending.last_error == activity_note
    db.settle_outbox[(auth.id, "settle")]["next_attempt_at"] = "2000-01-01T00:00:00Z"

    second = drain_mod.drain_settle_outbox(10)

    assert second["outcomes"] == {ApplyOutcome.ACTIVITY_PENDING: 1}
    dead = ob.get(auth.id, "settle")
    assert dead is not None and dead.status == "dead"
    assert dead.last_error == "activity_repair_expired"
    assert dead.settle_body is not None


def test_typed_park_without_activity_stamp_uses_plain_note(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, _db = fake_store
    auth = _bare_authorization("gwa-typed-outage-plain-note")
    ob = _outbox(store)
    ob.enqueue(_row(auth))
    monkeypatch.setattr(
        drain_mod,
        "apply_frozen_settle",
        lambda row: ApplyOutcome.PARK_TYPED_UNAVAILABLE,
    )

    result = drain_mod.drain_settle_outbox(10)

    assert result["outcomes"] == {ApplyOutcome.PARK_TYPED_UNAVAILABLE: 1}
    pending = ob.get(auth.id, "settle")
    assert pending is not None and pending.status == "pending"
    assert pending.attempts == 0
    assert pending.last_error == "typed store unavailable"
    assert "since=" not in pending.last_error


def test_inline_zero_cost_activity_failure_keeps_payload_without_park_note(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, db = fake_store
    ws = "ws-activity-inline-zero-fails"
    _seed_credit(store, ws)
    key = _make_key(store, ws)
    auth = _typed_authorization(store, workspace_id=ws, key_hash=key.hash)
    monkeypatch.setattr(
        store.generation_store,
        "index_after_commit",
        lambda generation: False,
    )
    client = _client(Settings(environment="test", settle_outbox_enabled=True))

    response = client.post(
        "/v1/internal/gateway/settle",
        json=_zero_cost_settle_json(auth.id),
    )

    assert response.status_code == 200, response.text
    assert response.json()["data"]["cost_microdollars"] == 0
    ob = _outbox(store)
    pending = ob.get(auth.id, "settle")
    assert pending is not None and pending.status == "pending"
    assert pending.last_error is None
    assert pending.settle_body is not None
    db.settle_outbox[(auth.id, "settle")]["next_attempt_at"] = "2000-01-01T00:00:00Z"

    result = drain_mod.drain_settle_outbox(10)

    assert result["outcomes"] == {ApplyOutcome.ACTIVITY_PENDING: 1}
    pending = ob.get(auth.id, "settle")
    assert pending is not None and pending.status == "pending"
    assert pending.settle_body is not None


def test_inline_zero_cost_without_park_note_resolves_after_index_succeeds(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, db = fake_store
    ws = "ws-activity-inline-zero-repaired"
    _seed_credit(store, ws)
    key = _make_key(store, ws)
    auth = _typed_authorization(store, workspace_id=ws, key_hash=key.hash)
    original_index = store.generation_store.index_after_commit
    index_attempts: list[str] = []

    def fail_inline_only(generation: Any) -> bool:
        index_attempts.append(generation.id)
        if len(index_attempts) == 1:
            return False
        return original_index(generation)

    monkeypatch.setattr(
        store.generation_store,
        "index_after_commit",
        fail_inline_only,
    )
    client = _client(Settings(environment="test", settle_outbox_enabled=True))

    response = client.post(
        "/v1/internal/gateway/settle",
        json=_zero_cost_settle_json(auth.id),
    )

    assert response.status_code == 200, response.text
    assert response.json()["data"]["cost_microdollars"] == 0
    ob = _outbox(store)
    pending = ob.get(auth.id, "settle")
    assert pending is not None and pending.status == "pending"
    assert pending.last_error is None
    db.settle_outbox[(auth.id, "settle")]["next_attempt_at"] = "2000-01-01T00:00:00Z"

    result = drain_mod.drain_settle_outbox(10)

    assert result["outcomes"] == {ApplyOutcome.RESOLVED_ZERO_COST_ELSEWHERE: 1}
    completed = ob.get(auth.id, "settle")
    assert completed is not None and completed.status == "done"
    assert len(index_attempts) == 2


def test_zero_cost_activity_pending_keeps_retrying_and_preserves_payload(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, db = fake_store
    ws = "ws-activity-zero-retry"
    _seed_credit(store, ws)
    key = _make_key(store, ws)
    auth = _typed_authorization(store, workspace_id=ws, key_hash=key.hash)
    ob = _outbox(store)
    ob.enqueue(_row(auth, cost=0))
    monkeypatch.setattr(
        apply_mod,
        "_index_generation_after_commit",
        lambda typed_store, generation: False,
    )

    first = drain_mod.drain_settle_outbox(10)
    first_row = ob.get(auth.id, "settle")
    assert first["outcomes"] == {ApplyOutcome.ACTIVITY_PENDING: 1}
    assert first_row is not None and first_row.status == "pending"
    assert first_row.settle_body is not None
    db.settle_outbox[(auth.id, "settle")]["next_attempt_at"] = "2000-01-01T00:00:00Z"

    second = drain_mod.drain_settle_outbox(10)

    second_row = ob.get(auth.id, "settle")
    assert second["outcomes"] == {ApplyOutcome.ACTIVITY_PENDING: 1}
    assert second_row is not None and second_row.status == "pending"
    assert second_row.settle_body is not None


def test_zero_cost_activity_pending_resolves_after_index_succeeds(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, db = fake_store
    ws = "ws-activity-zero-repaired"
    _seed_credit(store, ws)
    key = _make_key(store, ws)
    auth = _typed_authorization(store, workspace_id=ws, key_hash=key.hash)
    ob = _outbox(store)
    ob.enqueue(_row(auth, cost=0))
    original_index = store.generation_store.index_after_commit
    index_attempts: list[str] = []

    def fail_once(generation: Any) -> bool:
        index_attempts.append(generation.id)
        if len(index_attempts) == 1:
            return False
        return original_index(generation)

    monkeypatch.setattr(store.generation_store, "index_after_commit", fail_once)

    first = drain_mod.drain_settle_outbox(10)
    assert first["outcomes"] == {ApplyOutcome.ACTIVITY_PENDING: 1}
    db.settle_outbox[(auth.id, "settle")]["next_attempt_at"] = "2000-01-01T00:00:00Z"

    second = drain_mod.drain_settle_outbox(10)

    completed = ob.get(auth.id, "settle")
    assert second["outcomes"] == {ApplyOutcome.RESOLVED_ZERO_COST_ELSEWHERE: 1}
    assert completed is not None and completed.status == "done"
    assert len(index_attempts) == 2


def test_activity_pending_old_row_with_new_window_still_parks(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, db = fake_store
    auth = _bare_authorization("gwa-activity-old-row-new-window")
    ob = _outbox(store)
    ob.enqueue(_row(auth))
    created_at = dt.datetime.now(dt.UTC) - dt.timedelta(
        seconds=drain_mod._ACTIVITY_REPAIR_MAX_AGE_SECONDS * 2
    )
    db.settle_outbox[(auth.id, "settle")]["created_at"] = created_at.isoformat().replace(
        "+00:00", "Z"
    )
    db.settle_outbox[(auth.id, "settle")]["last_error"] = "unrelated failure"
    monkeypatch.setattr(
        drain_mod,
        "apply_frozen_settle",
        lambda row: ApplyOutcome.ACTIVITY_PENDING,
    )

    result = drain_mod.drain_settle_outbox(10)

    assert result["claimed"] == 1
    pending = ob.get(auth.id, "settle")
    assert pending is not None and pending.status == "pending"
    assert pending.attempts == 0
    assert pending.last_error is not None
    assert pending.last_error.startswith(f"{drain_mod._ACTIVITY_PARK_NOTE} since=")


def test_activity_pending_over_window_marks_dead_preserves_payload_and_alerts(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    store, db = fake_store
    auth = _bare_authorization("gwa-activity-expired")
    ob = _outbox(store)
    ob.enqueue(
        _row(
            auth,
            settle_body=json.dumps(_settle_json(auth.id, request_id="req-activity-expired")),
        )
    )
    since = dt.datetime.now(dt.UTC) - dt.timedelta(
        seconds=drain_mod._ACTIVITY_REPAIR_MAX_AGE_SECONDS + 1
    )
    db.settle_outbox[(auth.id, "settle")]["last_error"] = (
        f"{drain_mod._ACTIVITY_PARK_NOTE} since={since.isoformat().replace('+00:00', 'Z')}"
    )
    monkeypatch.setattr(
        drain_mod,
        "apply_frozen_settle",
        lambda row: ApplyOutcome.ACTIVITY_PENDING,
    )

    with caplog.at_level(logging.ERROR, logger=drain_mod.__name__):
        result = drain_mod.drain_settle_outbox(10)

    assert result["claimed"] == 1
    assert result["outcomes"] == {ApplyOutcome.ACTIVITY_PENDING: 1}
    completed = ob.get(auth.id, "settle")
    assert completed is not None and completed.status == "dead"
    assert completed.settle_body is not None
    assert completed.last_error == "activity_repair_expired"
    alerts = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.ERROR and "ALERT" in record.getMessage()
    ]
    assert len(alerts) == 1
    assert f"authorization_id={auth.id}" in alerts[0]
    assert f"generation_id={drain_mod.generation_id_for_authorization(auth.id)}" in alerts[0]
    assert "request_id=req-activity-expired" in alerts[0]
    assert f"reservation_id={auth.credit_reservation_id}" in alerts[0]
    assert "CHARGE IS ALREADY APPLIED" in alerts[0]
    assert "Spanner is correct" in alerts[0]
    assert "only the per-request ClickHouse activity row is missing" in alerts[0]
    assert "row is now dead" in alerts[0]
    assert "settle_body PRESERVED" in alerts[0]
    assert "set the row back to pending to let the drain retry" in alerts[0]
    assert "reconcile/generation-activity" not in alerts[0]


def test_activity_pending_lost_lease_skips_false_alert(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    store, db = fake_store
    auth = _bare_authorization("gwa-activity-lost-lease")
    ob = _outbox(store)
    ob.enqueue(_row(auth))
    since = dt.datetime.now(dt.UTC) - dt.timedelta(
        seconds=drain_mod._ACTIVITY_REPAIR_MAX_AGE_SECONDS + 1
    )
    db.settle_outbox[(auth.id, "settle")]["last_error"] = (
        f"{drain_mod._ACTIVITY_PARK_NOTE} since={since.isoformat().replace('+00:00', 'Z')}"
    )
    monkeypatch.setattr(
        drain_mod,
        "apply_frozen_settle",
        lambda row: ApplyOutcome.ACTIVITY_PENDING,
    )
    monkeypatch.setattr(SpannerSettleOutbox, "mark", lambda *args, **kwargs: None)

    with caplog.at_level(logging.WARNING, logger=drain_mod.__name__):
        result = drain_mod.drain_settle_outbox(10)

    assert result["outcomes"] == {ApplyOutcome.ACTIVITY_PENDING: 1}
    assert not [
        record
        for record in caplog.records
        if record.levelno == logging.ERROR and "ALERT" in record.getMessage()
    ]
    assert any(
        record.levelno == logging.WARNING
        and "escalation skipped" in record.getMessage()
        and f"authorization_id={auth.id}" in record.getMessage()
        and "intent_kind=settle" in record.getMessage()
        for record in caplog.records
    )


def test_lost_lease_dead_letter_alerts_only_when_fence_wins(
    fake_store: tuple[Any, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    store, db = fake_store
    ob = _outbox(store)
    stale_auth = _bare_authorization("gwa-missing-stale-owner")
    winner_auth = _bare_authorization("gwa-missing-winning-owner")
    ob.enqueue(_row(stale_auth))
    ob.enqueue(_row(winner_auth))
    claimed = {row.authorization_id: row for row in ob.claim(limit=2, lease_seconds=300)}
    stale = claimed[stale_auth.id]
    winner = claimed[winner_auth.id]
    stale_record = db.settle_outbox[(stale_auth.id, "settle")]
    stale_record["lease_owner"] = None
    stale_record["leased_until"] = None

    with caplog.at_level(logging.WARNING, logger=drain_mod.__name__):
        drain_mod._resolve_row(
            ob,
            stale,
            ApplyOutcome.RESERVATION_MISSING,
            error_note=None,
        )
        drain_mod._resolve_row(
            ob,
            winner,
            ApplyOutcome.RESERVATION_MISSING,
            error_note=None,
        )

    stale_row = ob.get(stale_auth.id, "settle")
    winner_row = ob.get(winner_auth.id, "settle")
    assert stale_row is not None and stale_row.status == "pending"
    assert stale_row.last_error is None
    assert winner_row is not None and winner_row.status == "dead"
    alerts = [
        record
        for record in caplog.records
        if record.levelno == logging.ERROR and "ALERT" in record.getMessage()
    ]
    assert len(alerts) == 1
    assert f"authorization_id={winner_auth.id}" in alerts[0].getMessage()
    assert not any(
        record.levelno == logging.ERROR
        and f"authorization_id={stale_auth.id}" in record.getMessage()
        for record in caplog.records
    )
    assert any(
        record.levelno == logging.WARNING
        and "resolution skipped" in record.getMessage()
        and f"authorization_id={stale_auth.id}" in record.getMessage()
        and "intent_kind=settle" in record.getMessage()
        for record in caplog.records
    )


def test_activity_pending_escalation_keeps_retention_pinned(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, db = fake_store
    store.request_record_write_mode = "typed"
    ws = "ws-activity-retention"
    _seed_credit(store, ws)
    key = _make_key(store, ws)
    auth = _typed_authorization(store, workspace_id=ws, key_hash=key.hash)
    row = _row(auth)
    ob = _outbox(store)
    ob.enqueue(row)
    monkeypatch.setattr(
        apply_mod,
        "_index_generation_after_commit",
        lambda typed_store, generation: False,
    )
    assert apply_mod.apply_frozen_settle(row) == ApplyOutcome.ACTIVITY_PENDING
    assert db.reservations[auth.credit_reservation_id]["settled"] is True
    assert db.gateway_authorizations[auth.id]["settled"] is True
    assert db.reservations[auth.credit_reservation_id]["terminal_at"] is None
    assert db.gateway_authorizations[auth.id]["terminal_at"] is None
    since = dt.datetime.now(dt.UTC) - dt.timedelta(
        seconds=drain_mod._ACTIVITY_REPAIR_MAX_AGE_SECONDS + 1
    )
    db.settle_outbox[(auth.id, "settle")]["last_error"] = (
        f"{drain_mod._ACTIVITY_PARK_NOTE} since={since.isoformat().replace('+00:00', 'Z')}"
    )

    result = drain_mod.drain_settle_outbox(10)

    assert result["outcomes"] == {ApplyOutcome.ACTIVITY_PENDING: 1}
    assert ob.get(auth.id, "settle").status == "dead"
    # Deliberate: these records are the evidence needed to repair the activity.
    assert db.reservations[auth.credit_reservation_id]["terminal_at"] is None
    assert db.gateway_authorizations[auth.id]["terminal_at"] is None


def test_activity_pending_dead_row_reset_to_pending_is_reclaimed(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, db = fake_store
    auth = _bare_authorization("gwa-activity-retry-dead")
    ob = _outbox(store)
    ob.enqueue(_row(auth))
    ob.mark(
        auth.id,
        "settle",
        done=False,
        error="activity_repair_expired",
        force_dead=True,
    )
    db.settle_outbox[(auth.id, "settle")]["status"] = "pending"
    db.settle_outbox[(auth.id, "settle")]["next_attempt_at"] = "2000-01-01T00:00:00Z"
    applied: list[str] = []

    def apply_repaired(row: SettleOutboxRow) -> str:
        applied.append(row.authorization_id)
        return ApplyOutcome.SETTLED_NOW

    monkeypatch.setattr(drain_mod, "apply_frozen_settle", apply_repaired)

    result = drain_mod.drain_settle_outbox(10)

    assert result["claimed"] == 1
    assert result["outcomes"] == {ApplyOutcome.SETTLED_NOW: 1}
    assert applied == [auth.id]
    assert ob.get(auth.id, "settle").status == "done"


def test_drain_resolves_late_intent_after_reaped_snapshot_and_logs_loss(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    store, _db = fake_store
    auth = _bare_authorization("gwa-late-reaped-snapshot")
    ob = _outbox(store)
    ob.enqueue(_row(auth, cost=777_777))
    monkeypatch.setattr(
        drain_mod,
        "apply_frozen_settle",
        lambda _row: ApplyOutcome.REAPED_SNAPSHOT,
    )

    with caplog.at_level(logging.WARNING, logger=drain_mod.__name__):
        result = drain_mod.drain_settle_outbox(10)

    assert result["outcomes"] == {ApplyOutcome.REAPED_SNAPSHOT: 1}
    settled = ob.get(auth.id, "settle")
    assert settled is not None and settled.status == "done"
    assert "gateway.settle_lost" in caplog.text
    assert "disposition=reaped_snapshot" in caplog.text


def test_reaper_pass_emits_metrics_and_burst_alert(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    store, _db = fake_store
    alerts: list[tuple[str, list[str], dict[str, str]]] = []
    monkeypatch.setattr(
        type(store),
        "reap_expired_reservations_result",
        lambda _self, **_kwargs: ReapPassResult(
            count=20,
            released_hold_micro=4_000,
            started_markers=5,
            snapshot_bookings=3,
            out_of_cohort=2,
            not_eligible=4,
            guarded=5,
            guard_lost=1,
            errors=2,
            refunded=17,
            orphans_closed=3,
        ),
    )
    monkeypatch.setattr(
        drain_mod,
        "ops_alert",
        lambda message, *, fingerprint, tags: alerts.append(
            (message, fingerprint, tags)
        ),
    )

    with caplog.at_level(logging.INFO, logger=drain_mod.__name__):
        result = drain_mod.drain_settle_outbox(
            10,
            reap_snapshot_booking_enabled=True,
        )

    assert result["reaped"] == 20
    assert (
        "gateway.reaped count=20 released_hold_micro=4000 "
        "started_marker_share=0.250000 snapshot_bookings=3 "
        "out_of_cohort_share=0.100000 not_eligible=4 guarded=5 "
        "guard_lost=1 errors=2 refunded=17 orphans_closed=3"
    ) in caplog.text
    assert len(alerts) == 1
    assert alerts[0][1] == ["gateway", "reaped-burst"]


@pytest.mark.parametrize(
    "since",
    [
        "not-an-iso-timestamp",
        (
            dt.datetime.now(dt.UTC)
            - dt.timedelta(seconds=drain_mod._ACTIVITY_REPAIR_MAX_AGE_SECONDS + 1)
        )
        .replace(tzinfo=None)
        .isoformat(),
    ],
    ids=["malformed", "naive"],
)
def test_activity_pending_malformed_or_naive_since_still_parks(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    since: str,
) -> None:
    store, db = fake_store
    auth = _bare_authorization("gwa-activity-malformed")
    ob = _outbox(store)
    ob.enqueue(_row(auth))
    db.settle_outbox[(auth.id, "settle")]["last_error"] = (
        f"{drain_mod._ACTIVITY_PARK_NOTE} since={since}"
    )
    monkeypatch.setattr(
        drain_mod,
        "apply_frozen_settle",
        lambda row: ApplyOutcome.ACTIVITY_PENDING,
    )

    with caplog.at_level(logging.WARNING, logger=drain_mod.__name__):
        result = drain_mod.drain_settle_outbox(10)

    assert result["outcomes"] == {ApplyOutcome.ACTIVITY_PENDING: 1}
    pending = ob.get(auth.id, "settle")
    assert pending is not None
    assert pending.status == "pending"
    assert pending.attempts == 0
    assert pending.last_error is not None
    stamped_since = dt.datetime.fromisoformat(
        pending.last_error.removeprefix(f"{drain_mod._ACTIVITY_PARK_NOTE} since=").replace(
            "Z", "+00:00"
        )
    )
    assert stamped_since.tzinfo is not None
    assert any(
        f"authorization_id={auth.id}" in record.getMessage()
        and "malformed since" in record.getMessage()
        for record in caplog.records
    )
    assert not [record for record in caplog.records if record.levelno == logging.ERROR]


def test_activity_pending_sync_retry_naive_since_restamps_and_parks(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A synchronous handler retry whose stored activity-repair since drops its timezone restamps and parks."""
    from tests.terminal_corpus import _async_v1_test_helpers, async_v1, async_v1_answers
    from trusted_router.services import async_settle_handler as handler
    from trusted_router.storage_errors import StoreUnavailable
    from trusted_router.storage_gcp_operational_analytics_outbox import (
        SpannerOperationalAnalyticsOutbox,
    )

    case = async_v1.build_case(
        raw_usage={"input_tokens": 100, "output_tokens": 50},
        observed={},
        fixture="outbox",
        tag="focused:naive_activity_since",
    )
    raw = case.wire_bytes()
    rt, stg = case.handler_runtime(), case.handler_settings()
    store, db, _ = _async_v1_test_helpers.seed_open_reservation_for_case(case, runtime=rt, settings=stg)

    with async_v1_answers._swap_store(store):
        r_acc, e_acc = async_v1_answers._setup_invoke(raw, runtime=rt, settings=stg, now=async_v1.NOW)
    assert e_acc is None and r_acc is not None and r_acc.status_code == 202

    with (
        async_v1_answers._swap_store(store),
        async_v1_answers._pinned_wall_time(async_v1.NOW),
        async_v1_answers._observe_followups(),
    ):
        ob = handler.spanner_settle_outbox()
        persisted = ob.get(async_v1.AUTH_ID, "settle")
        assert persisted is not None and persisted.status == "pending"
        assert drain_mod.apply_frozen_settle(persisted) == ApplyOutcome.SETTLED_NOW

    def _unavailable(*_args: Any, **_kwargs: Any) -> Any:
        raise StoreUnavailable("activity repair unavailable")

    monkeypatch.setattr(SpannerOperationalAnalyticsOutbox, "enqueue_activity_tx", _unavailable)
    with async_v1_answers._swap_store(store):
        r_first, e_first = async_v1_answers._setup_invoke(
            raw, runtime=rt, settings=stg, synchronous=True, now=async_v1.NOW,
        )
    assert e_first is None and r_first is not None and r_first.status_code == 200
    row = db.settle_outbox[(async_v1.AUTH_ID, "settle")]
    assert row["last_error"] == f"{drain_mod._ACTIVITY_PARK_NOTE} since=2026-10-06T00:00:01Z"
    assert row["next_attempt_at"] == "2026-10-06T00:01:01Z"
    row["last_error"] = f"{drain_mod._ACTIVITY_PARK_NOTE} since=2026-10-06T00:00:01"

    target_now = async_v1.NOW + 6 * 60 * 60
    with (
        async_v1_answers._swap_store(store),
        async_v1_answers._pinned_wall_time(target_now),
        async_v1_answers._observe_followups(),
        caplog.at_level(logging.WARNING, logger=drain_mod.__name__),
    ):
        resp = handler.handle(
            raw, kind="settle", runtime=rt, settings=stg,
            started=handler.time.monotonic(), synchronous=True,
        )

    assert resp.status_code == 200
    after = db.settle_outbox[(async_v1.AUTH_ID, "settle")]
    assert after["status"] == "pending"
    assert after["attempts"] == 0
    assert after["last_error"] == f"{drain_mod._ACTIVITY_PARK_NOTE} since=2026-10-06T06:00:01Z"
    assert after["next_attempt_at"] == "2026-10-06T06:01:01Z"
    assert any(
        f"authorization_id={async_v1.AUTH_ID}" in record.getMessage()
        and "malformed since" in record.getMessage()
        for record in caplog.records
    )


def test_activity_pending_equal_instant_plus_offset_since_is_preserved(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from tests.terminal_corpus import async_v1_answers
    from trusted_router import storage_gcp_settle_outbox

    store, db = fake_store
    auth = _bare_authorization("gwa-activity-equal-offset")
    ob = _outbox(store)
    ob.enqueue(_row(auth))
    pinned_now = dt.datetime(2026, 10, 6, 0, 0, 1, tzinfo=dt.UTC)
    row = db.settle_outbox[(auth.id, "settle")]
    row["created_at"] = "2026-10-06T00:00:01Z"
    row["next_attempt_at"] = "2026-10-06T00:00:01Z"
    row["last_error"] = f"{drain_mod._ACTIVITY_PARK_NOTE} since=2026-10-06T00:00:01+00:00"
    monkeypatch.setattr(drain_mod, "dt", async_v1_answers._pinned_dt_module(pinned_now))
    monkeypatch.setattr(storage_gcp_settle_outbox, "_iso_now", lambda: "2026-10-06T00:00:01Z")
    monkeypatch.setattr(drain_mod, "apply_frozen_settle", lambda _r: ApplyOutcome.ACTIVITY_PENDING)

    with caplog.at_level(logging.WARNING, logger=drain_mod.__name__):
        result = drain_mod.drain_settle_outbox(10)

    assert result["outcomes"] == {ApplyOutcome.ACTIVITY_PENDING: 1}
    pending = ob.get(auth.id, "settle")
    assert pending is not None and pending.status == "pending"
    assert pending.last_error == f"{drain_mod._ACTIVITY_PARK_NOTE} since=2026-10-06T00:00:01+00:00"
    assert not any("future since" in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize("raw_body", ["[1,2]", "123", '"abc"', "true", "null"])
def test_request_id_returns_none_for_non_object_json_body(raw_body: str) -> None:
    auth = _bare_authorization("gwa-reqid-non-object")
    row = _row(auth, settle_body=raw_body)
    assert drain_mod._request_id(row) is None


def test_activity_pending_future_since_is_clamped(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    store, db = fake_store
    auth = _bare_authorization("gwa-activity-future")
    ob = _outbox(store)
    ob.enqueue(_row(auth))
    created_at = dt.datetime.now(dt.UTC) - dt.timedelta(
        seconds=drain_mod._ACTIVITY_REPAIR_MAX_AGE_SECONDS + 1
    )
    future_since = dt.datetime.now(dt.UTC) + dt.timedelta(hours=1)
    db.settle_outbox[(auth.id, "settle")]["created_at"] = created_at.isoformat().replace(
        "+00:00", "Z"
    )
    db.settle_outbox[(auth.id, "settle")]["last_error"] = (
        f"{drain_mod._ACTIVITY_PARK_NOTE} since={future_since.isoformat().replace('+00:00', 'Z')}"
    )
    monkeypatch.setattr(
        drain_mod,
        "apply_frozen_settle",
        lambda row: ApplyOutcome.ACTIVITY_PENDING,
    )

    with caplog.at_level(logging.WARNING, logger=drain_mod.__name__):
        result = drain_mod.drain_settle_outbox(10)

    assert result["outcomes"] == {ApplyOutcome.ACTIVITY_PENDING: 1}
    pending = ob.get(auth.id, "settle")
    assert pending is not None and pending.status == "pending"
    assert pending.last_error is not None
    stamped_since = dt.datetime.fromisoformat(
        pending.last_error.removeprefix(f"{drain_mod._ACTIVITY_PARK_NOTE} since=").replace(
            "Z", "+00:00"
        )
    )
    assert stamped_since < future_since
    assert any(
        record.levelno == logging.WARNING
        and "future since" in record.getMessage()
        and f"authorization_id={auth.id}" in record.getMessage()
        and "intent_kind=settle" in record.getMessage()
        for record in caplog.records
    )


def test_drain_reaps_expired_unguarded_holds(fake_store: tuple[Any, Any]) -> None:
    store, db = fake_store
    ws = "ws-drain-reap-unguarded"
    _seed_credit(store, ws)
    key = _make_key(store, ws)
    auth = _expired_authorization(store, workspace_id=ws, key_hash=key.hash)
    assert _typed_credit(db, ws)["reserved"] == ESTIMATE

    result = drain_mod.drain_settle_outbox(10)

    assert result["claimed"] == 0
    assert result["reaped"] == 1
    assert _typed_credit(db, ws)["reserved"] == 0
    reservation = db.reservations[auth.credit_reservation_id]
    assert reservation["settled"] is True
    assert reservation["actual_micro"] == 0


def test_drain_reap_respects_outbox_guard(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, db = fake_store
    ws = "ws-drain-reap-guard"
    _seed_credit(store, ws)
    key = _make_key(store, ws)
    auth = _expired_authorization(store, workspace_id=ws, key_hash=key.hash)
    row = _row(auth)
    ob = _outbox(store)
    ob.enqueue(row)
    original_typed_store = apply_mod.typed_billing_store
    monkeypatch.setattr(apply_mod, "typed_billing_store", lambda: None)

    parked = drain_mod.drain_settle_outbox(10)

    assert parked["claimed"] == 1
    assert parked["outcomes"] == {ApplyOutcome.PARK_TYPED_UNAVAILABLE: 1}
    assert parked["reaped"] == 0
    parked_row = ob.get(auth.id, "settle")
    assert parked_row is not None
    assert parked_row.status == "pending"
    assert parked_row.attempts == 0
    assert _typed_credit(db, ws)["reserved"] == ESTIMATE
    assert db.reservations[auth.credit_reservation_id]["settled"] is False

    monkeypatch.setattr(apply_mod, "typed_billing_store", original_typed_store)
    db.settle_outbox[(auth.id, "settle")]["next_attempt_at"] = "2000-01-01T00:00:00Z"
    recovered = drain_mod.drain_settle_outbox(10)

    assert recovered["claimed"] == 1
    assert recovered["outcomes"] == {ApplyOutcome.SETTLED_NOW: 1}
    assert recovered["reaped"] == 0
    assert ob.get(auth.id, "settle").status == "done"
    assert db.reservations[auth.credit_reservation_id]["actual_micro"] == row.actual_cost_micro
    assert _typed_credit(db, ws)["reserved"] == 0
    assert _typed_credit(db, ws)["total_usage"] == row.actual_cost_micro

    again = drain_mod.drain_settle_outbox(10)
    assert again["claimed"] == 0
    assert again["reaped"] == 0
    assert db.reservations[auth.credit_reservation_id]["actual_micro"] == row.actual_cost_micro


def test_drain_reap_limit_respected(fake_store: tuple[Any, Any]) -> None:
    store, db = fake_store
    ws = "ws-drain-reap-limit"
    _seed_credit(store, ws)
    key = _make_key(store, ws)
    auths = [_expired_authorization(store, workspace_id=ws, key_hash=key.hash) for _ in range(3)]
    assert _typed_credit(db, ws)["reserved"] == ESTIMATE * 3

    result = drain_mod.drain_settle_outbox(10)

    assert result["reaped"] == 3
    assert _typed_credit(db, ws)["reserved"] == 0
    for auth in auths:
        reservation = db.reservations[auth.credit_reservation_id]
        assert reservation["settled"] is True
        assert reservation["actual_micro"] == 0

    again = drain_mod.drain_settle_outbox(10)
    assert again["reaped"] == 0


def test_zero_cost_settle_reaper_race_indexes_activity_and_resolves_done(
    fake_store: tuple[Any, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    store, db = fake_store
    ws = "ws-drain-zero-reaper-race"
    _seed_credit(store, ws)
    key = _make_key(store, ws)
    auth = _typed_authorization(store, workspace_id=ws, key_hash=key.hash)
    freed = settle_atomic(
        store._database,
        store._param_types,
        reservation_id=auth.credit_reservation_id,
        actual_micro=0,
        settled_usage_type="Credits",
        success=False,
    )
    assert freed["outcome"] == SettleOutcome.SETTLED
    ob = _outbox(store)
    ob.enqueue(_row(auth, cost=0))
    credit_before = dict(_typed_credit(db, ws))
    key_before = dict(_typed_key(db, key.hash))
    assert _generation_count(db) == 0
    caplog.set_level(logging.WARNING)

    result = drain_mod.drain_settle_outbox(10)

    assert result["claimed"] == 1
    assert result["outcomes"] == {ApplyOutcome.RESOLVED_ZERO_COST_ELSEWHERE: 1}
    assert result["recovered_micro"] == 0
    assert result["reaped"] == 0
    assert ob.get(auth.id, "settle").status == "done"
    assert _typed_credit(db, ws) == credit_before
    assert _typed_key(db, key.hash) == key_before
    assert _generation_count(db) == 0
    messages = [rec.message for rec in caplog.records]
    assert any(
        "settle intent found reservation already zero-resolved" in msg
        and f"authorization_id={auth.id}" in msg
        and f"reservation_id={auth.credit_reservation_id}" in msg
        and "likely reaper race" in msg
        and "activity index verified without a Spanner billing write" in msg
        for msg in messages
    )
    assert not any("ALERT" in msg for msg in messages)


def test_nonzero_settle_reaper_race_still_alerts_lost_charge(
    fake_store: tuple[Any, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    store, db = fake_store
    ws = "ws-drain-nonzero-reaper-race"
    _seed_credit(store, ws)
    key = _make_key(store, ws)
    auth = _typed_authorization(store, workspace_id=ws, key_hash=key.hash)
    freed = settle_atomic(
        store._database,
        store._param_types,
        reservation_id=auth.credit_reservation_id,
        actual_micro=0,
        settled_usage_type="Credits",
        success=False,
    )
    assert freed["outcome"] == SettleOutcome.SETTLED
    ob = _outbox(store)
    ob.enqueue(_row(auth, cost=777_777))
    credit_before = dict(_typed_credit(db, ws))
    key_before = dict(_typed_key(db, key.hash))
    caplog.set_level(logging.WARNING)

    result = drain_mod.drain_settle_outbox(10)

    assert result["claimed"] == 1
    assert result["outcomes"] == {ApplyOutcome.ALREADY_RELEASED_FREE: 1}
    assert result["recovered_micro"] == 0
    assert result["reaped"] == 0
    lost = ob.get(auth.id, "settle")
    assert lost is not None
    assert lost.status == "dead"
    assert lost.last_error == "already_released_free: settle charge was lost"
    assert _typed_credit(db, ws) == credit_before
    assert _typed_key(db, key.hash) == key_before
    assert any("ALERT settle outbox lost charge" in rec.message for rec in caplog.records)


def test_duplicate_zero_cost_settle_replay_resolves_done_with_warning(
    fake_store: tuple[Any, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    store, db = fake_store
    ws = "ws-drain-zero-replay"
    _seed_credit(store, ws)
    key = _make_key(store, ws)
    auth = _typed_authorization(store, workspace_id=ws, key_hash=key.hash)
    row = _row(auth, cost=0)
    ob = _outbox(store)
    ob.enqueue(row)
    assert apply_mod.apply_frozen_settle(row) == ApplyOutcome.SETTLED_NOW
    credit_before = dict(_typed_credit(db, ws))
    key_before = dict(_typed_key(db, key.hash))
    generation_count_before = _generation_count(db)
    assert generation_count_before == 1
    caplog.set_level(logging.WARNING)

    result = drain_mod.drain_settle_outbox(10)

    assert result["claimed"] == 1
    assert result["outcomes"] == {ApplyOutcome.RESOLVED_ZERO_COST_ELSEWHERE: 1}
    assert result["recovered_micro"] == 0
    assert result["reaped"] == 0
    assert ob.get(auth.id, "settle").status == "done"
    assert _typed_credit(db, ws) == credit_before
    assert _typed_key(db, key.hash) == key_before
    assert _generation_count(db) == generation_count_before
    messages = [rec.message for rec in caplog.records]
    assert any(
        "settle intent found reservation already zero-resolved" in msg
        and f"authorization_id={auth.id}" in msg
        and f"reservation_id={auth.credit_reservation_id}" in msg
        and "activity index verified without a Spanner billing write" in msg
        for msg in messages
    )
    assert not any("ALERT" in msg for msg in messages)


def test_lost_charge_recovery_end_to_end(
    fake_store: tuple[Any, Any],
) -> None:
    store, db = fake_store
    ws = "ws-drain-recover"
    _seed_credit(store, ws)
    key = _make_key(store, ws)
    auth = _typed_authorization(store, workspace_id=ws, key_hash=key.hash)
    original = store.typed_finalize_gateway_authorization_result
    state = {"crash": True}

    def crash_once(*args: Any, **kwargs: Any) -> Any:
        if state["crash"]:
            state["crash"] = False
            raise RuntimeError("crash after enqueue")
        return original(*args, **kwargs)

    store.typed_finalize_gateway_authorization_result = crash_once
    client = _client(
        Settings(environment="test", settle_outbox_enabled=True),
        raise_server_exceptions=False,
    )
    first = client.post("/v1/internal/gateway/settle", json=_settle_json(auth.id))
    assert first.status_code == 200, first.text
    assert first.json()["data"]["disposition"] == "intent_durable"
    row = _outbox(store).get(auth.id, "settle")
    assert row is not None and row.status == "pending"
    assert db.reservations[auth.credit_reservation_id]["settled"] is False
    db.settle_outbox[(auth.id, "settle")]["next_attempt_at"] = "2000-01-01T00:00:00Z"

    assert reap_expired_reservations(store._database, store._param_types, now=NOW) == 0
    assert db.reservations[auth.credit_reservation_id]["settled"] is False

    drained = client.post("/v1/internal/gateway/settle-outbox/drain?limit=10")

    assert drained.status_code == 200, drained.text
    payload = drained.json()
    assert payload["claimed"] == 1
    assert payload["outcomes"] == {ApplyOutcome.SETTLED_NOW: 1}
    assert payload["recovered_micro"] == row.actual_cost_micro
    assert payload["reaped"] == 0
    assert _outbox(store).get(auth.id, "settle").status == "done"
    assert db.reservations[auth.credit_reservation_id]["actual_micro"] == row.actual_cost_micro
    assert _typed_credit(db, ws)["total_usage"] == row.actual_cost_micro
    assert reap_expired_reservations(store._database, store._param_types, now=NOW) == 0


def test_user_model_inline_finalize_loss_repairs_one_payout_from_frozen_outbox(
    fake_store: tuple[Any, Any],
) -> None:
    store, _db = fake_store
    ws = "ws-user-model-outbox-repair"
    _seed_credit(store, ws)
    key = _make_key(store, ws)
    auth = _typed_user_model_authorization(store, workspace_id=ws, key_hash=key.hash)
    original = store.typed_finalize_gateway_authorization_result

    def lose_inline_finalize(*_args: Any, **_kwargs: Any) -> TypedFinalizeResult:
        return TypedFinalizeResult(finalized=False, activity_indexed=False)

    store.typed_finalize_gateway_authorization_result = lose_inline_finalize
    client = _client(Settings(environment="test", settle_outbox_enabled=True))
    response = client.post(
        "/v1/internal/gateway/settle",
        json={
            "authorization_id": auth.id,
            "actual_input_tokens": 1_000,
            "actual_output_tokens": 2_000,
            "request_id": "req-user-model-outbox-repair",
            "finish_reason": "stop",
            "status": "success",
            "elapsed_seconds": 0.2,
            "selected_model": USER_MODEL_ID,
            "selected_endpoint": USER_MODEL_ENDPOINT_ID,
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["disposition"] == "intent_durable"
    assert response.json()["data"]["already_settled"] is False
    row = _outbox(store).get(auth.id, "settle")
    assert row is not None
    assert row.status == "pending"
    assert row.settle_body is not None

    store.typed_finalize_gateway_authorization_result = original
    assert apply_mod.apply_frozen_settle(row) == ApplyOutcome.SETTLED_NOW
    assert apply_mod.apply_frozen_settle(row) == ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE
    payout = 5_600
    assert store.earnings_summary("owner-outbox-repair")["total_earned"] == payout
    movements = store.list_credit_movements("user:owner-outbox-repair")
    assert len(movements) == 1
    assert movements[0].movement_id == user_model_payout_event_id(auth.id)
    assert movements[0].amount_microdollars == payout
    assert movements[0].custom_model_id == USER_MODEL_ID
    assert movements[0].counterparty_account_id == ws


def test_charged_settle_then_sibling_refund_resolves_and_arms_retention(
    fake_store: tuple[Any, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    store, db = fake_store
    store.request_record_write_mode = "typed"
    ws = "ws-drain-sibling-refund"
    _seed_credit(store, ws)
    key = _make_key(store, ws)
    auth = _typed_authorization(store, workspace_id=ws, key_hash=key.hash)
    ob = _outbox(store)
    settle_row = _row(auth, cost=777_777)
    refund_row = _row(auth, intent="refund", cost=777_777)
    ob.enqueue(settle_row)
    ob.enqueue(refund_row, initial_delay_seconds=60)

    settled = drain_mod.drain_settle_outbox(10)

    assert settled["outcomes"] == {ApplyOutcome.SETTLED_NOW: 1}
    assert ob.get(auth.id, "settle").status == "done"
    assert ob.get(auth.id, "refund").status == "pending"
    assert db.reservations[auth.credit_reservation_id]["terminal_at"] is None
    assert db.gateway_authorizations[auth.id]["terminal_at"] is None
    db.settle_outbox[(auth.id, "refund")]["next_attempt_at"] = "2000-01-01T00:00:00Z"

    with caplog.at_level(logging.WARNING, logger=drain_mod.__name__):
        refunded = drain_mod.drain_settle_outbox(10)

    assert refunded["outcomes"] == {ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE: 1}
    completed_refund = ob.get(auth.id, "refund")
    assert completed_refund is not None and completed_refund.status == "done"
    assert any(
        "kept charge beat refund intent" in record.getMessage()
        and f"authorization_id={auth.id}" in record.getMessage()
        for record in caplog.records
    )
    assert db.reservations[auth.credit_reservation_id]["terminal_at"] is not None
    assert db.gateway_authorizations[auth.id]["terminal_at"] is not None
    # Money: the settle's charge stands, the refund replay moved no counters.
    credit = _typed_credit(db, ws)
    assert credit["reserved"] == 0
    assert credit["total_usage"] == 777_777
    key_row = _typed_key(db, key.hash)
    assert key_row["reserved"] == 0
    assert key_row["usage"] == 777_777


@pytest.mark.parametrize(
    ("winner_intent", "winner_cost", "expected_outcome", "expect_warning"),
    [
        ("settle", 7_026, ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE, True),
        ("settle", 0, ApplyOutcome.RESOLVED_ZERO_COST_ELSEWHERE, False),
        ("refund", 0, ApplyOutcome.RESOLVED_ZERO_COST_ELSEWHERE, False),
    ],
    ids=["charged_settle_won", "zero_settle_won", "refund_won_replay"],
)
def test_zero_cost_refund_intent_warns_only_when_winner_charged(
    fake_store: tuple[Any, Any],
    caplog: pytest.LogCaptureFixture,
    winner_intent: str,
    winner_cost: int,
    expected_outcome: str,
    expect_warning: bool,
) -> None:
    store, db = fake_store
    store.request_record_write_mode = "typed"
    ws = f"ws-drain-zero-refund-{winner_intent}-{winner_cost}"
    _seed_credit(store, ws)
    key = _make_key(store, ws)
    auth = _typed_authorization(store, workspace_id=ws, key_hash=key.hash)
    ob = _outbox(store)
    refund_row = _row(auth, intent="refund", cost=0)
    winner_row = (
        refund_row
        if winner_intent == "refund"
        else _row(auth, intent="settle", cost=winner_cost)
    )
    assert apply_mod.apply_frozen_settle(winner_row) == ApplyOutcome.SETTLED_NOW
    assert db.reservations[auth.credit_reservation_id]["actual_micro"] == winner_cost
    ob.enqueue(refund_row)

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=drain_mod.__name__):
        drained = drain_mod.drain_settle_outbox(10)

    assert drained["outcomes"] == {expected_outcome: 1}
    completed = ob.get(auth.id, "refund")
    assert completed is not None and completed.status == "done"
    messages = [record.getMessage() for record in caplog.records]
    if expect_warning:
        assert any(
            "kept charge beat refund intent" in msg
            and f"authorization_id={auth.id}" in msg
            for msg in messages
        )
    else:
        assert messages == []
    assert _typed_credit(db, ws)["total_usage"] == winner_cost


@pytest.mark.parametrize(("winner_cost", "expected"), [
    (0, ApplyOutcome.ALREADY_RELEASED_FREE),
    (7_026, ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE),
])
@pytest.mark.parametrize("found", ["settled_row", "finalized_by_another"])
def test_leased_refund_intent_reports_a_charge_only_when_the_winner_charged(
    monkeypatch: pytest.MonkeyPatch, found: str, winner_cost: int, expected: str,
) -> None:
    """The drain's review warning reads this outcome; a refund intent's own
    cost is zero, so the leased path answers by what the winner booked."""
    from types import SimpleNamespace

    from trusted_router.services import fastpath_settle

    auth = SimpleNamespace(id="auth-leased-refund", settled=found == "settled_row",
                           finalized_cost_microdollars=winner_cost,
                           finalization_outcome="success" if winner_cost else "refunded", lease_mark=None)
    decision = fastpath_settle.Decision(
        success=winner_cost > 0, charge=winner_cost, generation=None,
        outcome=fastpath_settle.REAPED_SNAPSHOT if winner_cost else None,
    )
    monkeypatch.setattr(fastpath_settle, "forward_terminal", lambda *_args, **_kwargs: decision)
    typed_store = SimpleNamespace(typed_finalize_leased_result=lambda *_args, **_kwargs: None)
    row = SimpleNamespace(
        authorization_id=auth.id, actual_cost_micro=0, async_version=1, created_at=None, lease_owner=None,
    )

    outcome = apply_mod._apply_leased(
        row, auth, typed_store, success=False, usage_type=UsageType.CREDITS, generation=None,  # type: ignore[arg-type]
    )
    assert outcome == expected


def test_leased_apply_after_a_concurrent_finalizer_is_done(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On the installed SpannerStore, a losing leased finalizer carrying a stale
    unsettled authorization snapshot is refused by the settled=false one-row
    update, and the store says the row is ended. The intent is done: the
    store's own error would park it for an hour."""
    from trusted_router.services import fastpath_settle

    store, db = fake_store
    store.request_record_write_mode = "typed"
    ws = "ws-drain-leased-race"
    _seed_credit(store, ws)
    key = _make_key(store, ws)
    outcome, auth = store.authorize_gateway_typed(
        workspace_id=ws,
        key_hash=key.hash,
        authorization_id="auth-leased-race",
        estimate=ESTIMATE,
        has_credit_candidate=True,
        reservation_usage_type="Credits",
        model_id=MODEL_ID,
        provider=PROVIDER,
        requested_model_id=MODEL_ID,
        candidate_model_ids=[MODEL_ID],
        region="us",
        endpoint_id=ENDPOINT_ID,
        candidate_endpoint_ids=[ENDPOINT_ID],
        idempotency_key=None,
        idempotency_fingerprint=None,
        expires_at="2099-01-01T00:00:00Z",
        fastpath_envelope="sealed-race",
        fastpath_end_of_life="2099-01-01T00:00:00Z",
    )
    assert outcome == AuthorizeOutcome.ACCEPTED and auth is not None
    stale_snapshot = store.get_gateway_authorization(auth.id)
    assert stale_snapshot is not None and stale_snapshot.settled is False

    winner = store.typed_finalize_leased_result(
        auth.id,
        success=False,
        actual_microdollars=0,
        selected_usage_type=UsageType.CREDITS,
        authorization_snapshot=stale_snapshot,
        mark_intent=None,
    )
    assert winner is not None and winner[0].finalized is True
    assert stale_snapshot.settled is False
    stored = store.get_gateway_authorization(auth.id)
    assert stored is not None and stored.settled is True

    decision = fastpath_settle.Decision(success=False, charge=0, generation=None, closed=True)
    monkeypatch.setattr(fastpath_settle, "forward_terminal", lambda *_args, **_kwargs: decision)
    row = SettleOutboxRow(
        authorization_id=auth.id,
        intent_kind="refund",
        settle_origin="typed",
        actual_cost_micro=0,
        selected_usage_type="Credits",
        async_version=1,
    )
    with pytest.raises(LeasedAuthorizationSettled) as refused:
        store.typed_finalize_leased_result(
            auth.id, success=False, actual_microdollars=0, selected_usage_type=UsageType.CREDITS,
            authorization_snapshot=stale_snapshot, mark_intent=None,
        )
    assert refused.value.authorization == stored
    assert isinstance(refused.value.__cause__, FailedPrecondition)
    assert "Unexpected batch DML row counts" in str(refused.value.__cause__)
    assert apply_mod._apply_leased(
        row, stale_snapshot, store, success=False, usage_type=UsageType.CREDITS, generation=None,
    ) == apply_mod.ApplyOutcome.ALREADY_RELEASED_FREE
    assert auth.credit_reservation_id is not None
    assert db.reservations[auth.credit_reservation_id]["settled"] is True


def test_charged_settle_with_no_generation_dead_letters_as_invalid_row(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, db = fake_store
    store.request_record_write_mode = "typed"
    ws = "ws-drain-malformed-settle"
    _seed_credit(store, ws)
    key = _make_key(store, ws)
    auth = _typed_authorization(store, workspace_id=ws, key_hash=key.hash)
    assert apply_mod.apply_frozen_settle(_row(auth, cost=777_777)) == ApplyOutcome.SETTLED_NOW
    ob = _outbox(store)
    ob.enqueue(_row(auth, cost=777_777))

    def fail_to_build_generation(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(
        apply_mod,
        "_frozen_generation",
        fail_to_build_generation,
    )

    drained = drain_mod.drain_settle_outbox(10)

    assert drained["outcomes"] == {ApplyOutcome.INVALID_ROW: 1}
    malformed = ob.get(auth.id, "settle")
    assert malformed is not None and malformed.status == "dead"
    assert malformed.last_error == "invalid_row"
    assert db.reservations[auth.credit_reservation_id]["terminal_at"] is None
    assert db.gateway_authorizations[auth.id]["terminal_at"] is None


def test_drain_leaves_terminal_rows_for_spanner_ttl(
    fake_store: tuple[Any, Any],
) -> None:
    store, db = fake_store
    ob = _outbox(store)
    for aid in (
        "gwa-old-done-a",
        "gwa-old-done-b",
        "gwa-fresh-done",
        "gwa-pending",
        "gwa-dead",
        "gwa-release-approved",
    ):
        ob.enqueue(_row(_bare_authorization(aid)))

    old = "2000-01-01T00:00:00Z"
    ob.mark("gwa-old-done-a", "settle", done=True)
    ob.mark("gwa-old-done-b", "settle", done=True)
    ob.mark("gwa-fresh-done", "settle", done=True)
    ob.mark("gwa-dead", "settle", done=False, force_dead=True, error="manual review")
    db.settle_outbox[("gwa-release-approved", "settle")]["status"] = "release_approved"
    for aid in (
        "gwa-old-done-a",
        "gwa-old-done-b",
        "gwa-pending",
        "gwa-dead",
        "gwa-release-approved",
    ):
        db.settle_outbox[(aid, "settle")]["updated_at"] = old
    db.settle_outbox[("gwa-pending", "settle")]["next_attempt_at"] = "2999-01-01T00:00:00Z"

    result = drain_mod.drain_settle_outbox(10)

    assert result == {
        "claimed": 0,
        "outcomes": {},
        "recovered_micro": 0,
        "purged": 0,
        "reaped": 0,
        "deferred": 0,
    }
    assert ob.get("gwa-old-done-a", "settle").status == "done"
    assert ob.get("gwa-old-done-b", "settle").status == "done"
    assert ob.get("gwa-fresh-done", "settle").status == "done"
    assert ob.get("gwa-pending", "settle").status == "pending"
    assert ob.get("gwa-dead", "settle").status == "dead"
    assert ob.get("gwa-release-approved", "settle").status == "release_approved"


def test_drain_switch_coverage(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    store, _db = fake_store
    ob = _outbox(store)
    ws = "ws-drain-switch"
    _seed_credit(store, ws)
    key = _make_key(store, ws)
    parked = _typed_authorization(store, workspace_id=ws, key_hash=key.hash)
    error_auth = _legacy_authorization(store, workspace_id=ws, key_hash=key.hash)
    lost_auth = _legacy_authorization(store, workspace_id=ws, key_hash=key.hash)
    invalid_auth = _legacy_authorization(store, workspace_id=ws, key_hash=key.hash)
    ob.enqueue(_row(parked))
    ob.enqueue(_row(error_auth, origin="legacy"))
    ob.enqueue(_row(lost_auth, origin="legacy"))
    ob.enqueue(_row(invalid_auth, origin="legacy", selected_usage_type=None))
    monkeypatch.setattr(apply_mod, "typed_billing_store", lambda: None)
    sequence = iter(
        [
            ApplyOutcome.ERROR,
            ApplyOutcome.ALREADY_RELEASED_FREE,
            ApplyOutcome.INVALID_ROW,
        ]
    )
    real_apply = drain_mod.apply_frozen_settle

    def mixed_apply(row: SettleOutboxRow) -> str:
        if row.authorization_id == parked.id:
            return real_apply(row)
        return next(sequence)

    monkeypatch.setattr(drain_mod, "apply_frozen_settle", mixed_apply)
    caplog.set_level("WARNING")

    result = drain_mod.drain_settle_outbox(10)

    assert result["claimed"] == 4
    assert result["outcomes"] == {
        ApplyOutcome.PARK_TYPED_UNAVAILABLE: 1,
        ApplyOutcome.ERROR: 1,
        ApplyOutcome.ALREADY_RELEASED_FREE: 1,
        ApplyOutcome.INVALID_ROW: 1,
    }
    parked_row = ob.get(parked.id, "settle")
    assert parked_row is not None and parked_row.status == "pending"
    assert parked_row.attempts == 0
    assert parked_row.lease_owner is None
    error_row = ob.get(error_auth.id, "settle")
    assert error_row is not None and error_row.status == "pending" and error_row.attempts == 1
    lost_row = ob.get(lost_auth.id, "settle")
    assert lost_row is not None and lost_row.status == "dead"
    invalid_row = ob.get(invalid_auth.id, "settle")
    assert invalid_row is not None and invalid_row.status == "dead"
    assert any("ALERT settle outbox lost charge" in rec.message for rec in caplog.records)


def test_drain_resolves_recovery_outcomes_and_warning_gates(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    store, _db = fake_store
    ob = _outbox(store)
    cases = {
        "gwa-refund-kept-charge": ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE,
        "gwa-refund-zero": ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE,
        "gwa-legacy-settle": ApplyOutcome.ALREADY_SETTLED_LEGACY,
        "gwa-legacy-refund-self": ApplyOutcome.ALREADY_SETTLED_LEGACY,
        "gwa-refund-already-free": ApplyOutcome.ALREADY_RELEASED_FREE,
        "gwa-missing": ApplyOutcome.RESERVATION_MISSING,
        "gwa-unknown": "mystery_outcome",
    }
    ob.enqueue(_row(_bare_authorization("gwa-refund-kept-charge"), intent="refund", cost=50))
    ob.enqueue(_row(_bare_authorization("gwa-refund-zero"), intent="refund", cost=0))
    ob.enqueue(_row(_bare_authorization("gwa-legacy-settle"), origin="legacy"))
    ob.enqueue(
        _row(_bare_authorization("gwa-legacy-settle"), intent="refund", origin="legacy"),
        initial_delay_seconds=60,
    )
    ob.enqueue(
        _row(_bare_authorization("gwa-legacy-refund-self"), intent="refund", origin="legacy")
    )
    ob.enqueue(_row(_bare_authorization("gwa-refund-already-free"), intent="refund"))
    ob.enqueue(_row(_bare_authorization("gwa-missing")))
    ob.enqueue(_row(_bare_authorization("gwa-unknown")))

    def fake_apply(row: SettleOutboxRow) -> str:
        return cases[row.authorization_id]

    monkeypatch.setattr(drain_mod, "apply_frozen_settle", fake_apply)
    caplog.set_level("WARNING")

    result = drain_mod.drain_settle_outbox(20)

    assert result["claimed"] == 7
    assert result["outcomes"] == {
        ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE: 2,
        ApplyOutcome.ALREADY_SETTLED_LEGACY: 2,
        ApplyOutcome.ALREADY_RELEASED_FREE: 1,
        ApplyOutcome.RESERVATION_MISSING: 1,
        "mystery_outcome": 1,
    }
    assert result["purged"] == 0
    assert ob.get("gwa-refund-kept-charge", "refund").status == "done"
    assert ob.get("gwa-refund-zero", "refund").status == "done"
    assert ob.get("gwa-legacy-settle", "settle").status == "done"
    assert ob.get("gwa-legacy-settle", "refund").status == "pending"
    assert ob.get("gwa-legacy-refund-self", "refund").status == "done"
    assert ob.get("gwa-refund-already-free", "refund").status == "done"
    assert ob.get("gwa-missing", "settle").status == "dead"
    unknown = ob.get("gwa-unknown", "settle")
    assert unknown is not None
    assert unknown.status == "pending"
    assert unknown.attempts == 1
    assert unknown.last_error == "unknown outcome: mystery_outcome"
    messages = [rec.message for rec in caplog.records]
    assert any(
        "kept charge beat refund intent authorization_id=gwa-refund-kept-charge" in msg
        for msg in messages
    )
    assert any(
        "kept charge beat refund intent authorization_id=gwa-refund-zero" in msg
        for msg in messages
    )
    assert not any("gwa-refund-already-free" in msg for msg in messages)
    assert any(
        "legacy settled with sibling refund intent authorization_id=gwa-legacy-settle" in msg
        for msg in messages
    )
    assert not any("gwa-legacy-refund-self" in msg for msg in messages)
    assert any(
        "ALERT settle outbox reservation missing authorization_id=gwa-missing" in msg
        for msg in messages
    )


def test_legacy_resolve_marks_done_before_failing_sibling_lookup(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, _db = fake_store
    ob = _outbox(store)
    auth = _bare_authorization("gwa-legacy-order")
    ob.enqueue(_row(auth, origin="legacy"))
    persisted = ob.get(auth.id, "settle")
    assert persisted is not None and persisted.status == "pending"
    assert ob._claim_one(persisted, owner="drain-worker", lease_until="2099-01-01T00:00:00Z") is True
    claimed = replace(persisted, lease_owner="drain-worker", leased_until="2099-01-01T00:00:00Z")

    events: list[str] = []
    orig_mark = SpannerSettleOutbox.mark
    orig_get = SpannerSettleOutbox.get

    def tracking_mark(
        self: SpannerSettleOutbox, authorization_id: str, intent_kind: str, **kwargs: Any,
    ) -> str | None:
        events.append(f"mark:{intent_kind}:done={kwargs.get('done')}")
        return orig_mark(self, authorization_id, intent_kind, **kwargs)

    def failing_refund_get(
        self: SpannerSettleOutbox, authorization_id: str, intent_kind: str,
    ) -> SettleOutboxRow | None:
        if authorization_id == auth.id and intent_kind == "refund":
            events.append("get:refund")
            raise StoreUnavailable("sibling lookup unavailable")
        return orig_get(self, authorization_id, intent_kind)

    monkeypatch.setattr(SpannerSettleOutbox, "mark", tracking_mark)
    monkeypatch.setattr(SpannerSettleOutbox, "get", failing_refund_get)

    with pytest.raises(StoreUnavailable, match="sibling lookup unavailable"):
        drain_mod._resolve_row(ob, claimed, ApplyOutcome.ALREADY_SETTLED_LEGACY, error_note=None)

    assert events == ["mark:settle:done=True", "get:refund"]
    after = orig_get(ob, auth.id, "settle")
    assert after is not None and after.status == "done" and after.settle_body is None


def test_drain_resolve_errors_do_not_abort_later_rows(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, _db = fake_store
    ob = _outbox(store)
    first = _bare_authorization("gwa-resolve-error")
    second = _bare_authorization("gwa-resolve-ok")
    ob.enqueue(_row(first, cost=111))
    ob.enqueue(_row(second, cost=222))
    monkeypatch.setattr(
        drain_mod,
        "apply_frozen_settle",
        lambda row: ApplyOutcome.SETTLED_NOW,
    )
    original_mark = SpannerSettleOutbox.mark

    def flaky_mark(
        self: SpannerSettleOutbox,
        authorization_id: str,
        intent_kind: str,
        **kwargs: Any,
    ) -> str | None:
        if authorization_id == first.id:
            raise RuntimeError("mark unavailable")
        return original_mark(self, authorization_id, intent_kind, **kwargs)

    monkeypatch.setattr(SpannerSettleOutbox, "mark", flaky_mark)

    result = drain_mod.drain_settle_outbox(10)

    assert result["claimed"] == 2
    assert result["outcomes"] == {ApplyOutcome.SETTLED_NOW: 2, "resolve_error": 1}
    failed = ob.get(first.id, "settle")
    assert failed is not None
    assert failed.status == "pending"
    assert failed.lease_owner is not None
    assert ob.get(second.id, "settle").status == "done"


def test_drain_clamps_limit_to_500(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert fake_store is not None

    class SpyOutbox(SpannerSettleOutbox):
        seen_limit: int | None = None

        def claim(self, *, limit: int, lease_seconds: int = 60) -> list[SettleOutboxRow]:
            self.seen_limit = limit
            self.seen_lease_seconds = lease_seconds
            return []

        def purge_done(self) -> int:
            return 0

    spy = SpyOutbox(fake_store[1], fake_store[0]._param_types)
    monkeypatch.setattr(drain_mod, "spanner_settle_outbox", lambda: spy)

    result = drain_mod.drain_settle_outbox(99_999)

    assert spy.seen_limit == 500
    # F2(b): a claimed row must keep its lease for the whole row-loop budget.
    assert spy.seen_lease_seconds >= drain_mod._DRAIN_BUDGET_SECONDS
    assert result == {
        "claimed": 0,
        "outcomes": {},
        "recovered_micro": 0,
        "purged": 0,
        "reaped": 0,
        "deferred": 0,
    }


def _parse_iso(text: str | None) -> dt.datetime:
    assert text is not None
    return dt.datetime.fromisoformat(text.replace("Z", "+00:00"))


# --- Drain hygiene (2026-09-05 shared-trace settlement convoy, F2) ----------
#
# A deterministic Spanner rejection (the #1067 UNIQUE-index AlreadyExists) was
# replayed by the drain 8 ticks per row, each replay re-taking and orphaning the
# same hot-row locks for ~16s, until the 300s request deadline killed the pass.


@pytest.mark.parametrize(
    "error",
    [
        FakeAlreadyExists("tr_gateway_authorization_by_gateway_request_id"),
        FakeFailedPrecondition("column does not allow commit timestamp"),
        InvalidArgument("malformed statement"),
    ],
    ids=["already_exists", "failed_precondition", "invalid_argument"],
)
def test_deterministic_apply_error_parks_without_burning_attempts(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
) -> None:
    store, _db = fake_store
    ob = _outbox(store)
    auth = _bare_authorization("gwa-deterministic-error")
    ob.enqueue(_row(auth))

    def rejected_apply(row: SettleOutboxRow) -> str:
        raise error

    monkeypatch.setattr(drain_mod, "apply_frozen_settle", rejected_apply)
    before = dt.datetime.now(dt.UTC).replace(microsecond=0)

    result = drain_mod.drain_settle_outbox(10)

    assert result["claimed"] == 1
    assert result["outcomes"] == {ApplyOutcome.ERROR: 1}
    row = ob.get(auth.id, "settle")
    assert row is not None
    # Parked, not failed: still pending (GUARD_STATUSES, so the reaper keeps
    # the reservation frozen), attempts untouched, lease released, retry in 1h.
    assert row.status == "pending"
    assert row.attempts == 0
    assert row.lease_owner is None and row.leased_until is None
    assert row.last_error is not None
    assert row.last_error.startswith(f"{type(error).__name__}: ")
    assert _parse_iso(row.next_attempt_at) >= before + dt.timedelta(seconds=3600)
    assert ob.has_intent(auth.id)


_PARK_RESOLUTIONS = [
    (ApplyOutcome.PARK_LEASED_UNDECIDED, None, "undecided leased intent",
     "settle outbox parked undecided leased intent "),
    (ApplyOutcome.PARK_TYPED_UNAVAILABLE, None, "typed row", "settle outbox parked typed row "),
    (ApplyOutcome.ERROR, InvalidArgument("rejected"), "deterministic apply error",
     "settle outbox parked deterministic apply error "),
]


@pytest.mark.parametrize("outcome,apply_error,what,parked_prefix", _PARK_RESOLUTIONS)
def test_park_resolution_without_a_row_says_nothing_was_parked(
    fake_store: tuple[Any, Any],
    caplog: pytest.LogCaptureFixture,
    outcome: str,
    apply_error: Exception | None,
    what: str,
    parked_prefix: str,
) -> None:
    # A synchronous settle resolves a frozen intent it never wrote (the sync
    # path enqueues no row): the park finds nothing, so the line must not
    # claim a durable intent the drain will pick up.
    store, _db = fake_store
    ob = _outbox(store)
    auth = _bare_authorization(f"gwa-unparked-{what.replace(' ', '-')}")
    caplog.set_level(logging.WARNING, logger=drain_mod.logger.name)

    drain_mod._resolve_row(ob, _row(auth), outcome, error_note=None, apply_error=apply_error)

    assert ob.get(auth.id, "settle") is None
    messages = [r.getMessage() for r in caplog.records]
    assert not any(m.startswith(parked_prefix) for m in messages)
    assert messages == [
        f"settle outbox did not park {what}: no pending row held by this caller "
        f"authorization_id={auth.id} intent_kind=settle"
    ]


@pytest.mark.parametrize("outcome,apply_error,what,parked_prefix", _PARK_RESOLUTIONS)
def test_park_resolution_with_a_lost_lease_says_nothing_was_parked(
    fake_store: tuple[Any, Any],
    caplog: pytest.LogCaptureFixture,
    outcome: str,
    apply_error: Exception | None,
    what: str,
    parked_prefix: str,
) -> None:
    store, _db = fake_store
    ob = _outbox(store)
    auth = _bare_authorization(f"gwa-lost-lease-{what.replace(' ', '-')}")
    ob.enqueue(_row(auth), initial_delay_seconds=0)
    claimed = ob.claim_shard(shard=_db.settle_outbox[(auth.id, "settle")]["queue_shard"], lease_seconds=30)[0]
    caplog.set_level(logging.WARNING, logger=drain_mod.logger.name)

    stale = replace(claimed, lease_owner="stale-owner")
    drain_mod._resolve_row(ob, stale, outcome, error_note=None, apply_error=apply_error)

    row = ob.get(auth.id, "settle")
    assert row is not None and row.lease_owner == claimed.lease_owner and row.status == "pending"
    messages = [r.getMessage() for r in caplog.records]
    assert not any(m.startswith(parked_prefix) for m in messages)
    assert any(m.startswith(f"settle outbox did not park {what}: ") for m in messages)


@pytest.mark.parametrize("outcome,apply_error,what,parked_prefix", _PARK_RESOLUTIONS)
def test_park_resolution_with_a_held_row_parks_and_says_so(
    fake_store: tuple[Any, Any],
    caplog: pytest.LogCaptureFixture,
    outcome: str,
    apply_error: Exception | None,
    what: str,
    parked_prefix: str,
) -> None:
    store, _db = fake_store
    ob = _outbox(store)
    auth = _bare_authorization(f"gwa-parked-{what.replace(' ', '-')}")
    ob.enqueue(_row(auth))
    row = ob.get(auth.id, "settle")
    assert row is not None
    caplog.set_level(logging.WARNING, logger=drain_mod.logger.name)

    drain_mod._resolve_row(ob, row, outcome, error_note=None, apply_error=apply_error)

    parked = ob.get(auth.id, "settle")
    assert parked is not None and parked.status == "pending" and parked.attempts == 0
    assert parked.last_error
    messages = [r.getMessage() for r in caplog.records]
    assert any(m.startswith(parked_prefix) for m in messages)
    assert not any("did not park" in m for m in messages)


def test_transient_apply_error_keeps_the_attempt_counted_backoff(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, _db = fake_store
    ob = _outbox(store)
    auth = _bare_authorization("gwa-transient-error")
    ob.enqueue(_row(auth))

    def aborted_apply(row: SettleOutboxRow) -> str:
        raise FakeAborted("commit aborted")

    monkeypatch.setattr(drain_mod, "apply_frozen_settle", aborted_apply)
    before = dt.datetime.now(dt.UTC).replace(microsecond=0)

    result = drain_mod.drain_settle_outbox(10)

    assert result["outcomes"] == {ApplyOutcome.ERROR: 1}
    row = ob.get(auth.id, "settle")
    assert row is not None
    assert row.status == "pending"
    assert row.attempts == 1
    assert row.lease_owner is None
    assert row.last_error is not None and row.last_error.startswith("FakeAborted: ")
    # 2^(attempts-1) = 1s backoff, not the deterministic-error park.
    next_at = _parse_iso(row.next_attempt_at)
    assert before + dt.timedelta(seconds=1) <= next_at <= before + dt.timedelta(seconds=5)


def test_drain_stops_at_its_wall_clock_budget_and_reports_deferred(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, _db = fake_store
    ob = _outbox(store)
    auths = [_bare_authorization(f"gwa-budget-{index:02d}") for index in range(10)]
    for auth in auths:
        ob.enqueue(_row(auth))
    clock = {"now": 1_000.0}
    monkeypatch.setattr(drain_mod, "_monotonic", lambda: clock["now"])
    monkeypatch.setattr(drain_mod, "_DRAIN_BUDGET_SECONDS", 240.0)
    applied: list[str] = []

    def slow_apply(row: SettleOutboxRow) -> str:
        clock["now"] += 100.0
        applied.append(row.authorization_id)
        return ApplyOutcome.SETTLED_NOW

    monkeypatch.setattr(drain_mod, "apply_frozen_settle", slow_apply)
    claimed_at = dt.datetime.now(dt.UTC)

    result = drain_mod.drain_settle_outbox(10)

    assert result["claimed"] == 10
    assert result["deferred"] == 7
    assert result["outcomes"] == {ApplyOutcome.SETTLED_NOW: 3}
    assert len(applied) == 3
    for auth in auths:
        row = ob.get(auth.id, "settle")
        assert row is not None
        if auth.id in applied:
            assert row.status == "done"
            continue
        # Untouched: still pending, still leased, lease still valid for the
        # rest of the budget so no second worker can claim it mid-run.
        assert row.status == "pending"
        assert row.attempts == 0
        assert row.lease_owner is not None
        assert _parse_iso(row.leased_until) >= claimed_at + dt.timedelta(
            seconds=drain_mod._DRAIN_BUDGET_SECONDS - 1
        )
    assert result["recovered_micro"] == 3 * 777_777


def test_drain_endpoint_requires_internal_token(fake_store: tuple[Any, Any]) -> None:
    _store, _db = fake_store
    token = "internal-test-token"  # noqa: S105 - test token.
    client = _client(Settings(environment="test", internal_gateway_token=token))

    missing = client.post("/v1/internal/gateway/settle-outbox/drain")
    wrong = client.post(
        "/v1/internal/gateway/settle-outbox/drain",
        headers={"x-trustedrouter-internal-token": "wrong"},
    )
    ok = client.post(
        "/v1/internal/gateway/settle-outbox/drain",
        headers={"x-trustedrouter-internal-token": token},
    )

    assert missing.status_code == 401
    assert wrong.status_code == 401
    assert ok.status_code == 200
    assert ok.json() == {
        "claimed": 0,
        "outcomes": {},
        "recovered_micro": 0,
        "purged": 0,
        "reaped": 0,
        "deferred": 0,
    }


# --- Review-round regressions: the primary prod payout path -----------------


def _typed_settle_body(auth: GatewayAuthorization, **overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "authorization_id": auth.id,
        "actual_input_tokens": 1_000,
        "actual_output_tokens": 2_000,
        "request_id": "req-user-model-inline",
        "finish_reason": "stop",
        "status": "success",
        "elapsed_seconds": 0.2,
        "selected_model": USER_MODEL_ID,
        "selected_endpoint": USER_MODEL_ENDPOINT_ID,
    }
    body.update(overrides)
    return body


def test_user_model_inline_typed_finalize_pays_owner_once_and_replay_is_a_noop(
    fake_store: tuple[Any, Any],
) -> None:
    """The path prod actually takes: inline typed finalize WINS on Spanner.

    The earlier test only covered the inline-LOSS → outbox repair path; a
    mutant dropping `user_model_payout` from the inline finalize passed the
    whole suite. Here the inline settle must pay exactly once, and both a
    duplicate HTTP settle and the outbox repair replay must leave the payout
    at one movement / one increment.
    """
    store, _db = fake_store
    ws = "ws-user-model-inline-win"
    _seed_credit(store, ws)
    key = _make_key(store, ws)
    auth = _typed_user_model_authorization(store, workspace_id=ws, key_hash=key.hash)
    client = _client(Settings(environment="test", settle_outbox_enabled=True))

    response = client.post("/v1/internal/gateway/settle", json=_typed_settle_body(auth))
    assert response.status_code == 200, response.text
    assert response.json()["data"].get("already_settled") is not True
    payout = 5_600  # 70% of 8_000 µ$ (1k×2µ$ + 2k×3µ$)
    assert store.earnings_summary("owner-outbox-repair")["total_earned"] == payout
    movements = store.list_credit_movements("user:owner-outbox-repair")
    assert [m.movement_id for m in movements] == [user_model_payout_event_id(auth.id)]
    assert movements[0].created_at  # client timestamp landed (not a commit-ts write)
    # Payer ledger: exactly the owner-priced charge booked, hold fully released.
    payer = store._database.typed[CREDIT_BALANCE_TABLE][(ws, 0)]
    assert payer["total_usage"] == 8_000
    assert payer["reserved"] == 0

    replay = client.post("/v1/internal/gateway/settle", json=_typed_settle_body(auth))
    assert replay.status_code == 200, replay.text
    assert replay.json()["data"]["already_settled"] is True
    # The inline win marks the outbox row done (terminal; frozen body dropped),
    # so the drain never re-applies it — the replay surface is the HTTP one.
    row = _outbox(store).get(auth.id, "settle")
    assert row is not None and row.status == "done"
    assert store.earnings_summary("owner-outbox-repair")["total_earned"] == payout
    assert len(store.list_credit_movements("user:owner-outbox-repair")) == 1


def test_user_model_payout_movement_pk_is_a_real_second_guard(
    fake_store: tuple[Any, Any],
) -> None:
    """If the movement row already exists (a prior path paid this
    authorization), the finalize must NOT bump earnings again — the PK is
    the guard behind the claim, and it has to be load-bearing on its own."""
    store, _db = fake_store
    ws = "ws-user-model-second-guard"
    _seed_credit(store, ws)
    key = _make_key(store, ws)
    auth = _typed_user_model_authorization(store, workspace_id=ws, key_hash=key.hash)
    # Pre-pay through the other writer of the same movement id.
    assert store.credit_user_earnings(
        "owner-outbox-repair",
        5_600,
        user_model_payout_event_id(auth.id),
        custom_model_id=USER_MODEL_ID,
        payer_workspace_id=ws,
    )
    client = _client(Settings(environment="test", settle_outbox_enabled=False))
    response = client.post("/v1/internal/gateway/settle", json=_typed_settle_body(auth))
    assert response.status_code == 200, response.text
    assert store.earnings_summary("owner-outbox-repair")["total_earned"] == 5_600
    assert len(store.list_credit_movements("user:owner-outbox-repair")) == 1


def test_user_model_settle_does_not_double_bill_cached_prompt_tokens(
    fake_store: tuple[Any, Any],
) -> None:
    """Owner endpoints speak the OpenAI dialect: prompt_tokens already
    includes the cached subset. Billing input + cache_read double-charged the
    prompt and let an owner reporting cached==prompt double their revenue."""
    store, _db = fake_store
    ws = "ws-user-model-cache"
    _seed_credit(store, ws)
    key = _make_key(store, ws)
    auth = _typed_user_model_authorization(store, workspace_id=ws, key_hash=key.hash)
    client = _client(Settings(environment="test", settle_outbox_enabled=False))
    response = client.post(
        "/v1/internal/gateway/settle",
        json=_typed_settle_body(
            auth,
            actual_input_tokens=1_000,
            actual_output_tokens=10,
            cache_read_input_tokens=800,
        ),
    )
    assert response.status_code == 200, response.text
    # 1_000 prompt tokens at 2 µ$ + 10 completion at 3 µ$ = 2_030, not 3_630.
    assert response.json()["data"]["cost_microdollars"] == 2_030


def test_user_model_settle_is_capped_at_the_authorized_hold(
    fake_store: tuple[Any, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The token counts are the payee's own meter; the caller's hold is the
    ceiling on both the charge and the 70% payout."""
    store, _db = fake_store
    ws = "ws-user-model-cap"
    _seed_credit(store, ws)
    key = _make_key(store, ws)
    auth = _typed_user_model_authorization(store, workspace_id=ws, key_hash=key.hash)
    client = _client(Settings(environment="test", settle_outbox_enabled=False))
    with caplog.at_level(logging.WARNING):
        response = client.post(
            "/v1/internal/gateway/settle",
            json=_typed_settle_body(
                auth, actual_input_tokens=10_000_000, actual_output_tokens=10_000_000
            ),
        )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["cost_microdollars"] == ESTIMATE
    assert store.earnings_summary("owner-outbox-repair")["total_earned"] == ESTIMATE * 7 // 10
    assert any("user_model_settle_capped_to_hold" in r.getMessage() for r in caplog.records)


def test_user_model_settle_accepts_the_callers_raw_model_spelling(
    fake_store: tuple[Any, Any],
) -> None:
    """The enclave may echo the caller's spelling as selected_model; a refused
    settle here strands the hold, so it must compare normalized."""
    store, _db = fake_store
    ws = "ws-user-model-raw-spelling"
    _seed_credit(store, ws)
    key = _make_key(store, ws)
    auth = _typed_user_model_authorization(store, workspace_id=ws, key_hash=key.hash)
    client = _client(Settings(environment="test", settle_outbox_enabled=False))
    response = client.post(
        "/v1/internal/gateway/settle",
        json=_typed_settle_body(auth, selected_model="TR-USER-MODEL/OWNER-OUTBOX-REPAIR"),
    )
    assert response.status_code == 200, response.text


def test_user_model_settle_refuses_a_different_model_id(
    fake_store: tuple[Any, Any],
) -> None:
    store, _db = fake_store
    ws = "ws-user-model-wrong-model"
    _seed_credit(store, ws)
    key = _make_key(store, ws)
    auth = _typed_user_model_authorization(store, workspace_id=ws, key_hash=key.hash)
    client = _client(Settings(environment="test", settle_outbox_enabled=False))
    other = client.post(
        "/v1/internal/gateway/settle",
        json=_typed_settle_body(auth, selected_model="tr-user-model/owner-someone-else"),
    )
    assert other.status_code == 400, other.text


# ── Done-mark folded into the finalize commit ─────────────────────────────────
#
# Settle p90 was ~3.1s: three SERIAL multi-region Spanner commits (enqueue,
# finalize, mark) at 500-1000ms p90 each, attempts=1 always. The design doc's
# own §7 said to write status='done' in the finalize transaction once the
# outbox shared the instance. These pin that: one commit fewer, same lease
# fence, and the leased-row case still defers to the drain.


def _settle_with_sql_spy(
    store: Any, monkeypatch: pytest.MonkeyPatch, *, ws: str
) -> tuple[Any, list[tuple[int, str]], Any]:
    _seed_credit(store, ws)
    key = _make_key(store, ws)
    auth = _typed_authorization(store, workspace_id=ws, key_hash=key.hash)
    calls: list[tuple[int, str]] = []
    original_update = _FakeTransaction.execute_update
    # A monotonic per-transaction number, NOT id(): CPython reuses the id of a
    # freed transaction object, so a later standalone-mark transaction could
    # alias the finalize one and pass a same-transaction check vacuously.
    next_txn = 0

    def spy(self: Any, sql: str, **kwargs: Any) -> int:
        nonlocal next_txn
        if "_spy_txn" not in self.__dict__:
            self.__dict__["_spy_txn"] = next_txn
            next_txn += 1
        calls.append((self.__dict__["_spy_txn"], sql))
        return original_update(self, sql, **kwargs)

    monkeypatch.setattr(_FakeTransaction, "execute_update", spy)
    return auth, calls, _client(Settings(environment="test", settle_outbox_enabled=True))


@pytest.mark.parametrize("path", ["one_commit", "two_commit"])
def test_inline_settle_resolves_the_outbox_row_inside_the_finalize_commit(
    prod_shaped_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    request: pytest.FixtureRequest,
    path: str,
) -> None:
    if path == "two_commit":
        request.getfixturevalue("two_commit_settle")
    store, db = prod_shaped_store
    auth, calls, client = _settle_with_sql_spy(store, monkeypatch, ws="ws-fold-done")
    now = dt.datetime.now(dt.UTC)
    _typed_key(db, auth.key_hash).update(day_start=now, week_start=now, month_start=now)

    with caplog.at_level(logging.INFO, logger=GATEWAY_LOGGER):
        resp = client.post("/v1/internal/gateway/settle", json=_settle_json(auth.id))

    assert resp.status_code == 200, resp.text
    row = db.settle_outbox[(auth.id, "settle")]
    assert row["status"] == "done"
    assert row["lease_owner"] is None
    assert row["terminal_at"] is not None
    # The retention contract rode along: no outstanding sibling intent, so the
    # shared records are armed for the 30-day policy in the SAME commit.
    assert db.gateway_authorizations[auth.id]["terminal_at"] is not None
    assert db.reservations[auth.credit_reservation_id]["terminal_at"] is not None

    finalize_tables = {
        txn for txn, sql in calls if "tr_reservation" in sql or "tr_credit_balance" in sql
    }
    marks = [
        txn for txn, sql in calls if sql.startswith("UPDATE tr_settle_outbox SET status=@status")
    ]
    if path == "one_commit":
        # The intent is born resolved: no done-mark UPDATE exists at all, and
        # its INSERT shares the finalize transaction (the only one).
        assert marks == []
        inserts = [txn for txn, sql in calls if sql.startswith("INSERT INTO tr_settle_outbox")]
        assert len(inserts) == 1 and inserts[0] in finalize_tables
        assert len({txn for txn, _sql in calls}) == 1
    else:
        assert len(marks) == 1, "the done-mark must run exactly once"
        [mark_txn] = marks
        assert mark_txn in finalize_tables, (
            "the done-mark ran in its own transaction, not the finalize's"
        )

    [record] = _settle_timing_records(caplog)
    assert isinstance(record.args, tuple)
    assert record.args[7] == 0.0  # mark_ms: no standalone mark commit
    # commit_path: a declined one-commit attempt is reported as the fallback.
    assert record.args[8] == ("one_commit" if path == "one_commit" else "fallback")
    if path == "one_commit":
        assert record.args[5] == 0.0  # enqueue_ms: no separate enqueue commit


@pytest.mark.parametrize("settlement", ["spend_lease", "regional_lease"])
def test_inline_settle_of_retired_settlement_kind_is_refused_before_intent_or_charge(
    prod_shaped_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    settlement: str,
) -> None:
    """Rows the retired regional-quota and spend-lease pilots left behind
    cannot be settled: the ledger that held their escrow is gone. The route
    refuses with 409 before it freezes an intent or touches money."""
    store, db = prod_shaped_store
    enqueued: list[SettleOutboxRow] = []
    real_enqueue = SpannerSettleOutbox.enqueue

    def capture(self: SpannerSettleOutbox, row: SettleOutboxRow, **kwargs: Any) -> str:
        enqueued.append(replace(row))
        return real_enqueue(self, row, **kwargs)

    monkeypatch.setattr(SpannerSettleOutbox, "enqueue", capture)
    ws = f"ws-retired-{settlement}"
    _seed_credit(store, ws)
    key = _make_key(store, ws)
    auth = _typed_authorization(store, workspace_id=ws, key_hash=key.hash)
    _stamp_retired_settlement(db, auth, settlement)
    settings = Settings(
        environment="test",
        settle_outbox_enabled=True,
        operational_analytics_outbox_enabled=True,
    )

    with caplog.at_level(logging.ERROR):
        response = _client(settings).post(
            "/v1/internal/gateway/settle",
            json=_settle_json(auth.id),
        )

    assert response.status_code == 409, response.text
    assert response.json()["error"]["type"] == "conflict"
    assert enqueued == []
    assert (auth.id, "settle") not in db.settle_outbox
    assert db.reservations[auth.credit_reservation_id]["settled"] is False
    assert _typed_credit(db, ws)["total_usage"] == 0
    assert db.generation_records == {}
    assert db.operational_analytics_outbox == []
    assert (
        f"billing.settle_retired_settlement authorization_id={auth.id} settlement={settlement}"
        in caplog.text
    )


def test_flag_off_settle_body_outbox_and_charge_ignore_lease_named_extras(
    prod_shaped_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, _db = prod_shaped_store
    captured: list[SettleOutboxRow] = []
    real_enqueue = SpannerSettleOutbox.enqueue
    real_one_commit = type(store).typed_settle_one_commit_result

    def capture(self: SpannerSettleOutbox, row: SettleOutboxRow, **kwargs: Any) -> str:
        captured.append(row)
        return real_enqueue(self, row, **kwargs)

    def capture_one_commit(self: Any, authorization_id: str, **kwargs: Any) -> Any:
        # The fresh path persists the same frozen intent inside its commit.
        captured.append(kwargs["settle_intent"])
        return real_one_commit(self, authorization_id, **kwargs)

    monkeypatch.setattr(SpannerSettleOutbox, "enqueue", capture)
    monkeypatch.setattr(type(store), "typed_settle_one_commit_result", capture_one_commit)
    client = _client(Settings(environment="test", settle_outbox_enabled=True))
    responses = []
    for suffix, extras in (
        ("plain", {}),
        (
            "lease-extras",
            {
                "spend_lease_id": "caller-forged",
                "spend_lease_gen": 99,
                "spend_lease_allocated_micro": 1,
                "settlement": "spend_lease",
            },
        ),
    ):
        ws = f"ws-flag-off-{suffix}"
        _seed_credit(store, ws)
        key = _make_key(store, ws)
        auth = _typed_authorization(store, workspace_id=ws, key_hash=key.hash)
        body = _settle_json(auth.id, request_id="same-request")
        body.update(extras)
        responses.append(client.post("/v1/internal/gateway/settle", json=body))

    assert [response.status_code for response in responses] == [200, 200]
    assert responses[0].json()["data"]["cost_microdollars"] == responses[1].json()["data"][
        "cost_microdollars"
    ]
    normalized_rows = []
    for row in captured:
        frozen = asdict(row)
        frozen["authorization_id"] = "normalized"
        frozen["reservation_id"] = "normalized"
        frozen["next_attempt_at"] = "normalized"
        frozen["created_at"] = "normalized"
        frozen["settle_body"] = (row.settle_body or "").replace(
            row.authorization_id, "normalized"
        )
        normalized_rows.append(frozen)
    assert len(normalized_rows) == 2
    assert normalized_rows[0] == normalized_rows[1]


@pytest.mark.usefixtures("two_commit_settle")
def test_inline_settle_leaves_a_leased_outbox_row_to_its_drain_worker(
    prod_shaped_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A drain worker that claimed the row between enqueue and finalize keeps it."""
    store, db = prod_shaped_store
    auth, calls, client = _settle_with_sql_spy(store, monkeypatch, ws="ws-fold-leased")
    original_enqueue = SpannerSettleOutbox.enqueue

    def enqueue_then_lease(self: Any, row: Any, **kwargs: Any) -> Any:
        result = original_enqueue(self, row, **kwargs)
        db.settle_outbox[(row.authorization_id, row.intent_kind)]["lease_owner"] = "drain-w1"
        return result

    monkeypatch.setattr(SpannerSettleOutbox, "enqueue", enqueue_then_lease)

    with caplog.at_level(logging.INFO, logger=GATEWAY_LOGGER):
        resp = client.post("/v1/internal/gateway/settle", json=_settle_json(auth.id))

    assert resp.status_code == 200, resp.text
    row = db.settle_outbox[(auth.id, "settle")]
    assert row["status"] == "pending"
    assert row["lease_owner"] == "drain-w1"
    guarded = [sql for _txn, sql in calls
               if sql.startswith("UPDATE tr_settle_outbox SET status=@status")]
    assert len(guarded) == 2
    assert all("lease_owner IS NULL" in sql for sql in guarded)
    assert "AND reservation_id=@rid" in guarded[0]
    assert "THEN RETURN" in guarded[1]
    assert row["attempts"] == 0 and row["settle_body"] is not None
    assert "settle outbox done mark skipped" in caplog.text


def test_without_in_commit_activity_durability_the_standalone_mark_still_runs(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """No operational-analytics outbox in the commit: durability is only
    established by the post-commit index write, so the finalize transaction
    must NOT mark the intent done; the standalone mark after the index does."""
    store, db = fake_store
    auth, calls, client = _settle_with_sql_spy(store, monkeypatch, ws="ws-fold-fallback")

    with caplog.at_level(logging.INFO, logger=GATEWAY_LOGGER):
        resp = client.post("/v1/internal/gateway/settle", json=_settle_json(auth.id))

    assert resp.status_code == 200, resp.text
    assert db.settle_outbox[(auth.id, "settle")]["status"] == "done"
    marks = [
        txn for txn, sql in calls if sql.startswith("UPDATE tr_settle_outbox SET status=@status")
    ]
    # The finalize commit is the one that releases the hold. In this
    # configuration a later retention commit also touches the reservation,
    # so "any transaction touching tr_reservation" is NOT the finalize.
    release_txn = min(txn for txn, sql in calls if "tr_credit_balance" in sql)
    assert len(marks) == 1
    assert marks[0] != release_txn, "mark must stay post-commit when durability is post-commit"
    [record] = _settle_timing_records(caplog)
    assert isinstance(record.args, tuple)
    assert record.args[7] > 0.0  # a real standalone mark commit was timed


def test_folded_mark_defers_retention_while_a_sibling_intent_is_outstanding(
    prod_shaped_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Settle and refund intents share the authorization; while the refund is
    still pending, the folded settle mark must leave the shared records
    TTL-ineligible exactly as the standalone mark did."""
    store, db = prod_shaped_store
    auth, _calls, client = _settle_with_sql_spy(store, monkeypatch, ws="ws-fold-sibling")
    _outbox(store).enqueue(_row(auth, intent="refund"), initial_delay_seconds=60)

    resp = client.post("/v1/internal/gateway/settle", json=_settle_json(auth.id))

    assert resp.status_code == 200, resp.text
    assert db.settle_outbox[(auth.id, "settle")]["status"] == "done"
    assert db.settle_outbox[(auth.id, "refund")]["status"] == "pending"
    assert db.gateway_authorizations[auth.id]["terminal_at"] is None
    assert db.reservations[auth.credit_reservation_id].get("terminal_at") is None


@pytest.mark.parametrize("sibling", ["pending", "dead", "done", "missing", "release_approved"])
@pytest.mark.parametrize("ttl", [None, "2026-09-01T00:00:00+00:00"])
@pytest.mark.parametrize("row_state", ["pending", "dead", "done", "missing", "other_fence", "this_fence"])
@pytest.mark.parametrize("worker", [False, True])
@pytest.mark.parametrize("settled", [False, True])
def test_guarded_done_matches_sequential_retention(
    monkeypatch: pytest.MonkeyPatch, sibling: str, ttl: str | None,
    row_state: str, worker: bool, settled: bool,
) -> None:
    from tests.fakes import settle_done_sequential as reference
    from trusted_router import storage_gcp_settle_outbox as current

    now = "2026-09-26T12:00:00+00:00"
    monkeypatch.setattr(current, "_iso_now", lambda: now)
    monkeypatch.setattr(reference, "_iso_now", lambda: now)
    results = []
    for sequential in (True, False):
        db = FakeSpannerDatabase()
        pt = _ParamTypes
        db.gateway_authorizations["auth"] = {
            "authorization_id": "auth", "settled": settled, "terminal_at": ttl,
        }
        db.reservations["reservation"] = {
            "authorization_id": "auth", "settled": settled, "terminal_at": ttl,
        }
        intent = dict(
            authorization_id="auth", intent_kind="settle", reservation_id="reservation",
            status=row_state if row_state in {"pending", "dead", "done"} else "pending",
            attempts=None, lease_owner=("worker" if row_state == "this_fence" else
                                        "other" if row_state == "other_fence" else None),
            leased_until=now, settle_body="frozen evidence", last_error="old error",
            next_attempt_at=now, terminal_at=ttl, updated_at=ttl,
        )
        if row_state != "missing":
            db.settle_outbox[("auth", "settle")] = intent
        if sibling != "missing":
            db.settle_outbox[("auth", "refund")] = dict(
                intent, intent_kind="refund", status=sibling, lease_owner=None,
            )
        if worker:
            cls = reference.SequentialSpannerSettleOutbox if sequential else current.SpannerSettleOutbox
            result = cls(db, pt).mark("auth", "settle", lease_owner="worker", done=True)
        else:
            mark = reference.mark_done_unleased_tx if sequential else current.mark_done_unleased_tx
            result = db.run_in_transaction(lambda tx, mark=mark, pt=pt: mark(
                tx, pt, authorization_id="auth", intent_kind="settle",
            ))
        results.append((result, copy.deepcopy(db.settle_outbox),
                        copy.deepcopy(db.gateway_authorizations), copy.deepcopy(db.reservations)))
        if not sequential:
            eligible = row_state == ("this_fence" if worker else "pending")
            assert result == (("done" if worker else True) if eligible else (None if worker else False))
            # UPDATE THEN RETURN is one RPC. Only a zero-row result gets a read.
            assert db.transaction_execute_sql_calls == (1 if eligible else 2)
            assert db.transaction_batch_update_calls == int(eligible)
    assert results[0] == results[1]


@pytest.mark.parametrize("mode", ["typed", "legacy"])
@pytest.mark.parametrize("scenario", ["fresh", "replay", "refund", "concurrent"])
def test_finalize_guarded_sql_matches_sequential_money(
    monkeypatch: pytest.MonkeyPatch, mode: str, scenario: str,
) -> None:
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from tests.fakes import settle_done_sequential as reference
    from tests.fakes import settle_finalize_sequential as frozen_finalize
    from tests.test_spanner_batch_dml import NOW, _authorize, _database, _state
    from trusted_router import storage_gcp_authorize as finalize
    from trusted_router import storage_gcp_settle_outbox as outbox
    from trusted_router.storage_gcp_codec import json_body
    from trusted_router.storage_gcp_generation_records import generation_record_body
    from trusted_router.storage_gcp_operational_analytics_outbox import (
        SpannerOperationalAnalyticsOutbox,
    )
    from trusted_router.storage_gcp_request_records import read_gateway_authorization
    from trusted_router.storage_models import Generation

    initial = _database()
    accepted = _authorize(initial, mode)
    aid, rid = accepted["authorization_id"], accepted["reservation_id"]
    states = []
    monkeypatch.setattr(outbox, "_iso_now", lambda: NOW.isoformat())
    monkeypatch.setattr(reference, "_iso_now", lambda: NOW.isoformat())
    for sequential in (True, False):
        db = _database()
        db.now = NOW
        for name in ("typed", "rows", "reservations", "gateway_authorizations"):
            setattr(db, name, copy.deepcopy(getattr(initial, name)))
        pt = _ParamTypes
        if mode == "typed":
            auth = read_gateway_authorization(db.snapshot(), pt, aid)
        else:
            auth = GatewayAuthorization(**json.loads(db.rows[("gateway_authorization", aid)].body))
        assert auth is not None
        gen = Generation.from_settle_body(
            authorization=auth, provider_name="provider", model_id="model",
            usage_type="Credits", provider="provider", body={}, input_tokens=5,
            output_tokens=7, actual_cost_microdollars=70,
        )
        gen.id = "generation"
        gen.created_at = NOW.isoformat()
        frozen = copy.deepcopy(auth)
        frozen.record_finalization(success=True, actual_microdollars=70,
                                   selected_usage_type="Credits", generation=gen)
        outbox.SpannerSettleOutbox(db, pt).enqueue(SettleOutboxRow(
            authorization_id=aid, reservation_id=rid, intent_kind="settle",
            settle_origin=mode, actual_cost_micro=70,
        ))

        def settle(
            success: bool = True, *, db: Any = db, pt: Any = pt,
            frozen: Any = frozen, gen: Any = gen,
        ) -> dict[str, Any]:
            terminal = copy.deepcopy(frozen)
            if not success:
                terminal.record_finalization(
                    success=False, actual_microdollars=0, selected_usage_type="Credits", generation=None,
                )
            return finalize.typed_finalize_atomic(
                db, pt, reservation_id=rid, authorization_id=aid, success=success,
                actual_micro=70 if success else 0, settled_usage_type="Credits", now=NOW,
                outbox_available=True, authorization=terminal if mode == "typed" else None,
                auth_body_settled=json_body(terminal), generation=gen if success else None,
                generation_writes=[("generation", gen.id, generation_record_body(gen))],
                persist_generation_record=True,
                operational_analytics_outbox=SpannerOperationalAnalyticsOutbox(db, pt),
                settle_outbox_done=(aid, "settle"),
            )

        with monkeypatch.context() as patch:
            if sequential:
                patch.setattr(finalize, "typed_finalize_atomic", frozen_finalize.typed_finalize_atomic)
                def old_mark(tx: Any, pt: Any, **kw: Any) -> bool:
                    kw.pop("retention_statements", None)
                    return reference.mark_done_unleased_tx(tx, pt, **kw)
                patch.setattr(frozen_finalize, "mark_done_unleased_tx", old_mark)
                def old_batch(tx: Any, statements: Any, counts: Any) -> None:
                    for (sql, params, types), allowed in zip(statements, counts, strict=True):
                        assert tx.execute_update(sql, params=params, param_types=types) in allowed
                patch.setattr(frozen_finalize, "execute_batch_dml", old_batch)
            if scenario == "refund":
                assert settle(False)["outcome"] == "settled"
            if scenario == "concurrent":
                db._ready_barrier = threading.Barrier(2)
                with ThreadPoolExecutor(max_workers=2) as pool:
                    outcomes = sorted(pool.map(lambda _: settle()["outcome"], range(2)))
                db._ready_barrier = None
                assert db.aborts > 0
            else:
                outcomes = [settle()["outcome"]]
            if scenario == "replay":
                assert settle()["outcome"] == "already_settled"
        expected_cost = 0 if scenario == "refund" else 70
        assert db.reservations[rid]["actual_micro"] == expected_cost
        assert db.typed[CREDIT_BALANCE_TABLE][("workspace", 0)]["total_usage"] == expected_cost
        assert len(db.generation_records) == int(scenario != "refund")
        # Commit timestamps are deliberately assigned by the fake clock.
        states.append((outcomes, _state(db), copy.deepcopy(db.generation_records),
                       copy.deepcopy(db.operational_analytics_outbox)))
    assert states[0] == states[1]


@pytest.mark.parametrize("reservation", [None, "", "absent", "foreign"])
@pytest.mark.parametrize("sibling", [False, True])
def test_done_uses_stored_reservation_and_preserves_foreign_authorization_guard(
    monkeypatch: pytest.MonkeyPatch, reservation: str | None, sibling: bool,
) -> None:
    from tests.fakes import settle_done_sequential as reference
    from trusted_router import storage_gcp_settle_outbox as current

    now = "2026-09-26T12:00:00+00:00"
    monkeypatch.setattr(reference, "_iso_now", lambda: now)
    monkeypatch.setattr(current, "_iso_now", lambda: now)
    outcomes = []
    for mark in (reference.mark_done_unleased_tx, current.mark_done_unleased_tx):
        db = FakeSpannerDatabase()
        db.gateway_authorizations["auth"] = dict(authorization_id="auth", settled=True, terminal_at=None)
        db.reservations["foreign"] = dict(authorization_id="other", settled=True, terminal_at=None)
        intent = dict(authorization_id="auth", intent_kind="settle", status="pending",
                      attempts=7, lease_owner=None, reservation_id=reservation)
        db.settle_outbox[("auth", "settle")] = intent
        db.settle_outbox[("other", "settle")] = dict(intent, authorization_id="other")
        if sibling:
            db.settle_outbox[("auth", "refund")] = dict(intent, intent_kind="refund")
        assert db.run_in_transaction(lambda tx, mark=mark: mark(
            tx, _ParamTypes, authorization_id="auth", intent_kind="settle",
        ))
        assert db.reservations["foreign"]["terminal_at"] is None
        assert db.gateway_authorizations["auth"]["terminal_at"] == (None if sibling else now)
        assert db.settle_outbox[("auth", "settle")]["attempts"] == 8
        outcomes.append((db.gateway_authorizations, db.reservations, db.settle_outbox))
    assert outcomes[0] == outcomes[1]


def test_outbox_delayed_stamps_read_the_same_clock_as_now(monkeypatch):
    """One clock: pinning _iso_now pins every delayed timestamp too."""
    from trusted_router import storage_gcp_settle_outbox as outbox_module

    monkeypatch.setattr(outbox_module, "_iso_now", lambda: "2026-10-03T14:15:05Z")
    assert outbox_module._iso_after_seconds(0) == "2026-10-03T14:15:05Z"
    assert outbox_module._iso_after_seconds(60) == "2026-10-03T14:16:05Z"


def test_typed_park_old_row_keeps_plain_note_without_per_row_alert(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, db = fake_store
    auth = _bare_authorization("gwa-park-plain-note")
    ob = _outbox(store)
    ob.enqueue(_row(auth))
    created_at = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=360)
    db.settle_outbox[(auth.id, "settle")].update(
        created_at=created_at.isoformat().replace("+00:00", "Z"),
        attempts=7,
    )
    alerts: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    monkeypatch.setattr(drain_mod, "ops_alert", lambda *a, **kw: alerts.append((a, kw)))
    monkeypatch.setattr(drain_mod, "apply_frozen_settle", lambda row: ApplyOutcome.PARK_TYPED_UNAVAILABLE)

    for _ in range(4):
        db.settle_outbox[(auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
        result = drain_mod.drain_settle_outbox(10)
        assert result["outcomes"] == {ApplyOutcome.PARK_TYPED_UNAVAILABLE: 1}

    assert alerts == []
    pending = ob.get(auth.id, "settle")
    assert pending is not None and pending.status == "pending" and pending.attempts == 7
    assert pending.last_error == "typed store unavailable"

    monkeypatch.setattr(drain_mod, "apply_frozen_settle", lambda row: ApplyOutcome.SETTLED_NOW)
    db.settle_outbox[(auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
    recovered = drain_mod.drain_settle_outbox(10)
    assert recovered["outcomes"] == {ApplyOutcome.SETTLED_NOW: 1}
    assert alerts == []
    done = ob.get(auth.id, "settle")
    assert done is not None and done.status == "done" and done.last_error is None


def test_typed_park_old_row_preserves_plain_activity_since_note_without_marker(
    fake_store: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, db = fake_store
    auth = _bare_authorization("gwa-park-plain-activity")
    ob = _outbox(store)
    ob.enqueue(_row(auth))
    since = dt.datetime.now(dt.UTC) - dt.timedelta(
        seconds=drain_mod._ACTIVITY_REPAIR_MAX_AGE_SECONDS + 1
    )
    created_at = since - dt.timedelta(hours=1)
    since_text = since.isoformat().replace("+00:00", "Z")
    expected_note = f"{drain_mod._ACTIVITY_PARK_NOTE} since={since_text}"
    db.settle_outbox[(auth.id, "settle")].update(
        created_at=created_at.isoformat().replace("+00:00", "Z"),
        last_error=expected_note,
    )
    alerts: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    monkeypatch.setattr(drain_mod, "ops_alert", lambda *a, **kw: alerts.append((a, kw)))
    outcomes = iter(
        [
            ApplyOutcome.PARK_TYPED_UNAVAILABLE,
            ApplyOutcome.PARK_TYPED_UNAVAILABLE,
            ApplyOutcome.ACTIVITY_PENDING,
        ]
    )
    monkeypatch.setattr(drain_mod, "apply_frozen_settle", lambda row: next(outcomes))

    for _ in range(2):
        db.settle_outbox[(auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
        assert drain_mod.drain_settle_outbox(10)["outcomes"] == {ApplyOutcome.PARK_TYPED_UNAVAILABLE: 1}
        pending = ob.get(auth.id, "settle")
        assert pending is not None and pending.last_error == expected_note
    assert alerts == []

    db.settle_outbox[(auth.id, "settle")]["next_attempt_at"] = "2020-01-01T00:00:00Z"
    assert drain_mod.drain_settle_outbox(10)["outcomes"] == {ApplyOutcome.ACTIVITY_PENDING: 1}
    dead = ob.get(auth.id, "settle")
    assert dead is not None and dead.status == "dead" and dead.last_error == "activity_repair_expired"
    assert [kw["fingerprint"] for _, kw in alerts] == [["settle-outbox", "activity-repair-expired"]]
