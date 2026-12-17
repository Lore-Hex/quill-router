from __future__ import annotations

import copy
import dataclasses
import datetime as dt
import json
import threading
from types import SimpleNamespace
from typing import Any

import pytest

from tests.fakes.spanner import FakeAlreadyExists, _FakeTransaction, make_fake_store
from tests.fakes.spanner_order import record_statements
from tests.prepaid_records import (
    SPEEDS,
    assert_same_record,
    narrowest_prepaid_generation,
    widest_prepaid_generation,
    with_changed_copy_dict,
    with_renamed_model_key,
)
from tests.real_time_free import GUARD, ready_barrier
from trusted_router import storage_gcp_generations
from trusted_router.operational_analytics import _generation as _generation_from_row
from trusted_router.operational_analytics_direct import DirectOperationalAnalyticsSink
from trusted_router.prepaid_usage import POOL_PROVIDER, pool_provider_name
from trusted_router.storage import CreditAccount, create_store
from trusted_router.storage_gcp_authorize import AuthorizeOutcome
from trusted_router.storage_gcp_codec import generation_workspace_id
from trusted_router.storage_gcp_counters import CREDIT_BALANCE_TABLE
from trusted_router.storage_gcp_operational_analytics_outbox import (
    SpannerOperationalAnalyticsOutbox,
)
from trusted_router.storage_models import Generation
from trusted_router.storage_operational_analytics import activity_payload
from trusted_router.types import UsageType


def _seed_credit(store: Any, workspace_id: str, total: int = 5_000_000) -> None:
    store._write_entity(
        "credit",
        workspace_id,
        CreditAccount(workspace_id=workspace_id),
    )
    store._database.typed.setdefault(CREDIT_BALANCE_TABLE, {})[
        (workspace_id, 0)
    ] = {
        "workspace_id": workspace_id,
        "shard": 0,
        "total_credits": total,
        "total_usage": 0,
        "reserved": 0,
        "source_updated_at": None,
        "updated_at": None,
    }


def _authorize(store: Any, workspace_id: str) -> tuple[Any, Any]:
    _seed_credit(store, workspace_id)
    _raw, key = store.api_keys.create(
        workspace_id=workspace_id,
        name="migration-test",
        creator_user_id=None,
        limit_microdollars=5_000_000,
    )
    outcome, authorization = store.authorize_gateway_typed(
        workspace_id=workspace_id,
        key_hash=key.hash,
        estimate=1_000_000,
        has_credit_candidate=True,
        reservation_usage_type="Credits",
        model_id="anthropic/claude-haiku-4.5",
        provider="anthropic",
        requested_model_id=None,
        candidate_model_ids=["anthropic/claude-haiku-4.5"],
        region="us-central1",
        endpoint_id="anthropic/claude-haiku-4.5@anthropic",
        candidate_endpoint_ids=["anthropic/claude-haiku-4.5@anthropic"],
        idempotency_key=None,
        idempotency_fingerprint=None,
        expires_at="2026-08-01T12:00:00Z",
    )
    assert outcome == AuthorizeOutcome.ACCEPTED
    assert authorization is not None
    return authorization, key


def _generation(authorization: Any, key_hash: str) -> Generation:
    return Generation(
        id="gen-atomic-clickhouse",
        request_id="req-atomic-clickhouse",
        workspace_id=authorization.workspace_id,
        key_hash=key_hash,
        model="anthropic/claude-haiku-4.5",
        provider="anthropic",
        provider_name="Anthropic",
        app="retirement-test",
        tokens_prompt=10,
        tokens_completion=4,
        total_cost_microdollars=900_000,
        usage_type="Credits",
        speed_tokens_per_second=8.0,
        finish_reason="stop",
        status="success",
        streamed=False,
        tool_calls=[
            {
                "function": {
                    "name": "private_tool",
                    "arguments": "customer-secret-tool-output",
                }
            }
        ],
        created_at="2026-08-01T10:00:00Z",
    )


def test_typed_settlement_atomically_persists_generation_and_activity_outbox() -> None:
    store, database = make_fake_store(
        request_record_write_mode="typed",
        operational_analytics_outbox_enabled=True,
        generation_records_enabled=True,
    )
    authorization, key = _authorize(store, "ws-atomic-clickhouse")
    generation = _generation(authorization, key.hash)

    result = store.typed_finalize_gateway_authorization_result(
        authorization.id,
        success=True,
        actual_microdollars=900_000,
        selected_usage_type="Credits",
        generation=generation,
    )

    assert result.finalized is True
    assert result.activity_indexed is True
    assert generation.id in database.generation_records
    assert len(database.operational_analytics_outbox) == 1
    event = database.operational_analytics_outbox[0]
    assert event["event_kind"] == "activity"
    assert event["event_id"] == generation.id
    restored = store.get_generation(generation.id)
    assert restored is not None
    assert restored.id == generation.id
    assert restored.tool_calls is None
    generation_record = database.generation_records[generation.id]
    assert "customer-secret-tool-output" not in str(generation_record["payload"])
    assert "tool_calls" not in json.loads(str(generation_record["payload"]))

    payload = json.loads(str(event["payload"]))
    serialized = json.dumps(payload).lower()
    assert set(payload).isdisjoint({"prompt", "input", "output", "messages"})
    assert "authorization" not in serialized


def test_outbox_failure_rolls_back_charge_and_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, database = make_fake_store(
        request_record_write_mode="typed",
        operational_analytics_outbox_enabled=True,
        generation_records_enabled=True,
    )
    authorization, key = _authorize(store, "ws-outbox-rollback")
    generation = _generation(authorization, key.hash)

    original_update = _FakeTransaction.execute_update

    def fail_activity_insert(transaction: Any, sql: str, **kwargs: Any) -> int:
        # Fail the actual write, whether issued individually or inside a batch.
        # The generation INSERT has already been staged in this transaction.
        if sql.startswith("INSERT INTO tr_operational_analytics_outbox"):
            assert any(op[0] == "insert_generation" for op in transaction.pending_writes)
            raise RuntimeError("Spanner outbox unavailable")
        return original_update(transaction, sql, **kwargs)

    monkeypatch.setattr(_FakeTransaction, "execute_update", fail_activity_insert)

    with pytest.raises(RuntimeError, match="outbox unavailable"):
        store.typed_finalize_gateway_authorization_result(
            authorization.id,
            success=True,
            actual_microdollars=900_000,
            selected_usage_type="Credits",
            generation=generation,
        )

    reservation = database.reservations[authorization.credit_reservation_id]
    credit = database.typed[CREDIT_BALANCE_TABLE][
        (authorization.workspace_id, 0)
    ]
    assert reservation["settled"] is False
    assert credit["total_usage"] == 0
    assert credit["reserved"] == 1_000_000
    assert generation.id not in database.generation_records
    assert database.operational_analytics_outbox == []


def test_settlement_without_durable_outbox_leaves_no_activity_pending() -> None:
    store, database = make_fake_store(
        request_record_write_mode="typed",
        generation_records_enabled=True,
    )
    authorization, key = _authorize(store, "ws-no-outbox")
    generation = _generation(authorization, key.hash)

    result = store.typed_finalize_gateway_authorization_result(
        authorization.id,
        success=True,
        actual_microdollars=900_000,
        selected_usage_type="Credits",
        generation=generation,
    )

    assert result.finalized is True
    # No durable delivery is configured, so nothing waits for a repair replay.
    assert result.activity_indexed is True
    assert database.operational_analytics_outbox == []


def test_spanner_clickhouse_factory_passes_no_bigtable_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def fake_store(**kwargs: Any) -> Any:
        captured.update(kwargs)
        return SimpleNamespace()

    monkeypatch.setattr(
        "trusted_router.storage_gcp.SpannerStore",
        fake_store,
    )
    settings = SimpleNamespace(
        storage_backend="spanner-clickhouse",
        gcp_project_id="project",
        spanner_instance_id="instance",
        spanner_database_id="database",
        generation_records_enabled=True,
        operational_analytics_outbox_enabled=True,
        operational_analytics_clickhouse_url="http://clickhouse",
        operational_analytics_clickhouse_password="sec" + "ret",
    )

    create_store(settings)

    assert captured["generation_records_enabled"] is True
    # Nothing names a Bigtable instance, table, app profile, mirror flag, read
    # mode or ledger any more: the analytics backend and both ledger pilots are gone.
    assert not {
        name
        for name in captured
        if name.startswith(("bigtable_", "analytics_read", "regional_quota_", "spend_lease_"))
    }


def test_create_store_rejects_the_retired_backend() -> None:
    settings = SimpleNamespace(storage_backend="spanner-bigtable")

    with pytest.raises(ValueError, match="unsupported storage backend: spanner-bigtable"):
        create_store(settings)


# --------------------------------------------------------------------------
# Prepaid generation recording on Spanner (typed tr_generation + legacy)
# --------------------------------------------------------------------------


def _prepaid_pool_generation(
    generation_id: str = "gen-spanner-prepaid-1",
    *,
    workspace_id: str = "ws-spanner-prepaid",
    key_hash: str = "key-spanner-prepaid",
    cost: int = 24_000,
    provider_name: str | None = None,
) -> Generation:
    return Generation(
        id=generation_id,
        request_id=f"req-{generation_id}",
        workspace_id=workspace_id,
        key_hash=key_hash,
        model="anthropic/claude-haiku-4.5",
        requested_model="nyte/fast",
        provider=POOL_PROVIDER,
        provider_name=pool_provider_name(provider_name),
        app="TrustedRouter Pool",
        tokens_prompt=80,
        tokens_completion=30,
        total_cost_microdollars=cost,
        usage_type=UsageType.CREDITS,
        speed_tokens_per_second=30.0,
        finish_reason="stop",
        status="success",
        streamed=False,
        usage_estimated=False,
        created_at="2026-08-01T12:00:00Z",
    )


def test_spanner_prepaid_generation_records_once_with_pool_outbox_and_no_billing_sql(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, database = make_fake_store(
        operational_analytics_outbox_enabled=True,
        generation_records_enabled=True,
    )
    gen = _prepaid_pool_generation()
    calls = record_statements(monkeypatch)

    before = dt.datetime.now(dt.UTC)
    assert store.record_prepaid_generation(gen) is True
    after = dt.datetime.now(dt.UTC)
    first_tx_statements = [sql for _, sql in calls]
    assert len({id(tx) for tx, _ in calls}) == 1
    assert database.transaction_tags[-1] == "auto:SpannerGenerations.record_prepaid.txn"
    assert len(first_tx_statements) == 4
    assert first_tx_statements[0].startswith("select payload from tr_generation ")
    assert first_tx_statements[1].startswith("select body from tr_entities ")
    assert first_tx_statements[2].startswith("insert into tr_generation ")
    assert first_tx_statements[3].startswith("insert into tr_operational_analytics_outbox ")
    forbidden = (
        "tr_credit_balance",
        "tr_credit_movement",
        "tr_trust_event",
        "tr_reservation",
        "tr_key_limit",
        "tr_earnings_balance",
        "api_key",
    )
    for sql in first_tx_statements:
        assert not any(table in sql for table in forbidden), sql
    assert database.snapshot_sql == []

    # The row carries the columns the table keys and expires on. terminal_at
    # is when the record was written: the row deletion policy counts from it.
    record = dict(database.generation_records[gen.id])
    assert record["generation_id"] == gen.id
    assert record["workspace_id"] == gen.workspace_id
    assert record["key_hash"] == gen.key_hash
    assert record["created_at"] == dt.datetime(2026, 8, 1, 12, tzinfo=dt.UTC)
    assert before <= record["terminal_at"] <= after
    assert json.loads(record["payload"])["total_cost_microdollars"] == 24_000

    # A replay, with other content or the same, answers False after one read
    # by primary key: it writes nothing, so the record and the one outbox row
    # stay as first written.
    statements_before_replays = len(calls)
    different = _prepaid_pool_generation(gen.id, cost=99_000, provider_name="Acme AI")
    assert store.record_prepaid_generation(different) is False
    assert store.record_prepaid_generation(gen) is False
    replay_statements = [sql for _, sql in calls[statements_before_replays:]]
    assert len(replay_statements) == 2
    assert all(sql.startswith("select payload from tr_generation ") for sql in replay_statements)
    assert database.generation_records[gen.id] == record

    assert list(database.generation_records) == [gen.id]
    assert len(database.operational_analytics_outbox) == 1
    event = database.operational_analytics_outbox[0]
    assert event["event_kind"] == "activity"
    assert event["event_id"] == gen.id
    payload = json.loads(str(event["payload"]))
    assert payload["provider"] == "pool"
    assert payload["provider_name"] == "Pool"
    assert payload["model"] == "anthropic/claude-haiku-4.5"
    assert payload["requested_model"] == "nyte/fast"
    assert payload["total_cost_microdollars"] == 24_000
    # the whole row is the Activity payload of the generation first given
    assert payload == activity_payload(gen)
    assert database.analytics_outbox == []


def test_spanner_prepaid_generation_outbox_failure_rolls_back_record_and_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, database = make_fake_store(
        operational_analytics_outbox_enabled=True,
        generation_records_enabled=True,
    )
    gen = _prepaid_pool_generation("gen-spanner-prepaid-atomic")
    original_update = _FakeTransaction.execute_update
    failed_once = False

    def fail_outbox_once(transaction: Any, sql: str, **kwargs: Any) -> int:
        nonlocal failed_once
        if sql.startswith("INSERT INTO tr_operational_analytics_outbox") and not failed_once:
            failed_once = True
            assert any(op[0] == "insert_generation" for op in transaction.pending_writes)
            raise RuntimeError("injected outbox failure")
        return original_update(transaction, sql, **kwargs)

    monkeypatch.setattr(_FakeTransaction, "execute_update", fail_outbox_once)

    with pytest.raises(RuntimeError, match="injected outbox failure"):
        store.record_prepaid_generation(gen)

    assert gen.id not in database.generation_records
    assert database.operational_analytics_outbox == []
    assert store.get_generation(gen.id) is None

    assert store.record_prepaid_generation(gen) is True
    assert list(database.generation_records) == [gen.id]
    assert len(database.operational_analytics_outbox) == 1


def test_spanner_prepaid_generation_duplicate_key_error_returns_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, database = make_fake_store(
        operational_analytics_outbox_enabled=True,
        generation_records_enabled=True,
    )
    gen = _prepaid_pool_generation("gen-spanner-prepaid-dup")
    original_update = _FakeTransaction.execute_update

    def raise_already_exists(transaction: Any, sql: str, **kwargs: Any) -> int:
        if sql.startswith("INSERT INTO tr_generation"):
            raise FakeAlreadyExists(gen.id)
        return original_update(transaction, sql, **kwargs)

    monkeypatch.setattr(_FakeTransaction, "execute_update", raise_already_exists)

    assert store.record_prepaid_generation(gen) is False
    assert database.operational_analytics_outbox == []


@pytest.mark.parametrize("generation_records_enabled", [True, False])
def test_spanner_prepaid_generation_concurrent_first_calls_queue_one_row(
    generation_records_enabled: bool,
) -> None:
    store, database = make_fake_store(
        operational_analytics_outbox_enabled=True,
        generation_records_enabled=generation_records_enabled,
    )
    generation_id = f"gen-spanner-race-{int(generation_records_enabled)}"
    results: list[tuple[int, bool]] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def worker(cost: int) -> None:
        try:
            recorded = store.record_prepaid_generation(
                _prepaid_pool_generation(generation_id, cost=cost)
            )
            with lock:
                results.append((cost, recorded))
        except BaseException as exc:  # pragma: no cover - surfaced by assertion below
            with lock:
                errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=(10_000,)),
        threading.Thread(target=worker, args=(20_000,)),
    ]
    with ready_barrier(database, 2) as tripped:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=GUARD)
            assert not thread.is_alive()
    assert tripped.is_set()

    assert errors == []
    assert sorted(recorded for _cost, recorded in results) == [False, True]
    assert database.aborts >= 1
    # The stored record and the one queued Activity row are those of the
    # call that answered True, not of the one that lost.
    [winning_cost] = [cost for cost, recorded in results if recorded]
    loaded = store.get_generation(generation_id)
    assert loaded is not None
    assert loaded.total_cost_microdollars == winning_cost
    assert len(database.operational_analytics_outbox) == 1
    queued = json.loads(str(database.operational_analytics_outbox[0]["payload"]))
    assert queued["total_cost_microdollars"] == winning_cost
    if generation_records_enabled:
        assert list(database.generation_records) == [generation_id]
    else:
        assert ("generation", generation_id) in database.rows


def test_spanner_prepaid_generation_legacy_entities_writes_both_and_one_outbox_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, database = make_fake_store(
        operational_analytics_outbox_enabled=True,
        generation_records_enabled=False,
    )
    gen = _prepaid_pool_generation("gen-spanner-legacy-1")
    calls = record_statements(monkeypatch)

    assert store.record_prepaid_generation(gen) is True
    first_tx_statements = [sql for _, sql in calls]
    assert len({id(tx) for tx, _ in calls}) == 1
    assert len(first_tx_statements) == 4
    assert first_tx_statements[0].startswith("select body from tr_entities ")
    assert first_tx_statements[1].startswith("insert into tr_entities ")
    assert first_tx_statements[2].startswith("insert into tr_entities ")
    assert first_tx_statements[3].startswith("insert into tr_operational_analytics_outbox ")

    # A replay answers False after one read of the entity and writes nothing.
    stored_body = database.rows[("generation", gen.id)].body
    statements_before_replays = len(calls)
    different = _prepaid_pool_generation(gen.id, cost=99_000, provider_name="Acme AI")
    assert store.record_prepaid_generation(different) is False
    assert store.record_prepaid_generation(gen) is False
    replay_statements = [sql for _, sql in calls[statements_before_replays:]]
    assert len(replay_statements) == 2
    assert all(sql.startswith("select body from tr_entities ") for sql in replay_statements)
    assert database.rows[("generation", gen.id)].body == stored_body
    assert json.loads(stored_body)["total_cost_microdollars"] == 24_000

    index_id = generation_workspace_id(gen)
    assert ("generation", gen.id) in database.rows
    assert ("generation_by_workspace", index_id) in database.rows
    assert json.loads(database.rows[("generation_by_workspace", index_id)].body) == {
        "generation_id": gen.id
    }
    assert database.generation_records == {}
    assert len(database.operational_analytics_outbox) == 1
    payload = json.loads(str(database.operational_analytics_outbox[0]["payload"]))
    assert payload["provider"] == "pool"
    assert payload["provider_name"] == "Pool"
    assert payload == activity_payload(gen)


@pytest.mark.parametrize("generation_records_enabled", [True, False])
def test_spanner_prepaid_generation_stores_a_named_provider_as_given(
    generation_records_enabled: bool,
) -> None:
    # The method does not require the Pool label: what the caller names is
    # what the record and the Activity row carry.
    store, database = make_fake_store(
        operational_analytics_outbox_enabled=True,
        generation_records_enabled=generation_records_enabled,
    )
    gen = dataclasses.replace(
        _prepaid_pool_generation("gen-spanner-named-1"),
        provider="anthropic",
        provider_name="Anthropic",
    )
    as_given = dataclasses.replace(gen)

    assert store.record_prepaid_generation(gen) is True
    assert store.record_prepaid_generation(gen) is False

    loaded = store.get_generation(gen.id)
    assert loaded == as_given
    assert loaded is not None
    assert loaded.provider == "anthropic"
    assert loaded.provider_name == "Anthropic"
    assert len(database.operational_analytics_outbox) == 1
    event = database.operational_analytics_outbox[0]
    assert event["event_kind"] == "activity"
    assert event["event_id"] == gen.id
    payload = json.loads(str(event["payload"]))
    assert payload["provider"] == "anthropic"
    assert payload["provider_name"] == "Anthropic"
    assert payload == activity_payload(as_given)


@pytest.mark.parametrize("generation_records_enabled", [True, False])
def test_spanner_prepaid_generation_answers_back_the_widest_and_the_narrowest_record(
    generation_records_enabled: bool,
) -> None:
    # With generation records and with the older entities: the record read
    # back is the one given, value and type, and the Activity row queued
    # is the projection of it.
    store, database = make_fake_store(
        operational_analytics_outbox_enabled=True,
        generation_records_enabled=generation_records_enabled,
    )
    edges = [
        widest_prepaid_generation("g" * 128, "w" * 64),
        narrowest_prepaid_generation("g", "w"),
    ]
    for number, speed in enumerate(SPEEDS):
        with_speed = dataclasses.replace(
            _prepaid_pool_generation(f"gen-spanner-speed-{number}"), tokens_completion=0,
        )
        with_speed.speed_tokens_per_second = speed
        edges.append(with_speed)
    for queued, given in enumerate(edges, start=1):
        as_given = copy.deepcopy(given)
        assert store.record_prepaid_generation(given) is True
        assert_same_record(store.get_generation(given.id), as_given)
        assert store.record_prepaid_generation(given) is False
        assert_same_record(store.get_generation(given.id), as_given)
        assert len(database.operational_analytics_outbox) == queued
        event = database.operational_analytics_outbox[-1]
        assert event["event_id"] == given.id
        assert json.loads(str(event["payload"])) == activity_payload(as_given)


@pytest.mark.parametrize("generation_records_enabled", [True, False])
def test_spanner_prepaid_generation_with_the_direct_sink_publishes_one_pool_row(
    generation_records_enabled: bool,
) -> None:
    posted: list[tuple[str, bytes]] = []
    sink = DirectOperationalAnalyticsSink(
        url="http://clickhouse.internal:8123",
        database="tr",
        user="tr",
        password="pw",  # noqa: S106
        post=lambda url, body, _headers: posted.append((url, body)),
        start_thread=False,
    )
    store, database = make_fake_store(
        operational_analytics_outbox_enabled=False,
        generation_records_enabled=generation_records_enabled,
    )
    # where SpannerStore puts the sink when the sink setting is "direct"
    store.generation_store._operational_analytics_outbox = sink
    gen = _prepaid_pool_generation(f"gen-spanner-direct-{int(generation_records_enabled)}")

    assert store.record_prepaid_generation(gen) is True
    assert sink.stats.published == 1
    assert sink.stats.quarantined == 0
    assert sink.flush() == 1
    [(url, body)] = posted
    assert "INSERT%20INTO%20tr.activity_generations%20" in url
    [row] = [json.loads(line) for line in body.decode().splitlines()]
    assert row["generation_id"] == gen.id
    assert (row["provider"], row["provider_name"]) == ("pool", "Pool")
    assert row["model"] == "anthropic/claude-haiku-4.5"
    assert row["total_cost_microdollars"] == 24_000
    # and what the Activity reader restores from that row is still the Pool fill
    restored = _generation_from_row(row, tenant_id=row["tenant_id"])
    assert (restored.id, restored.provider, restored.provider_name) == (gen.id, "pool", "Pool")
    assert (restored.model, restored.requested_model) == (gen.model, gen.requested_model)
    assert restored.total_cost_microdollars == 24_000
    assert restored.usage_type == UsageType.CREDITS
    assert restored.created_at == gen.created_at
    # the record itself is in Spanner, and nothing went to the durable outbox
    assert store.get_generation(gen.id) is not None
    assert database.operational_analytics_outbox == []

    # A replay finds the record before anything is published.
    different = _prepaid_pool_generation(gen.id, cost=99_000, provider_name="Acme AI")
    assert store.record_prepaid_generation(different) is False
    assert store.record_prepaid_generation(gen) is False
    assert sink.stats.published == 1
    assert sink.flush() == 0
    assert posted == [(url, body)]


def test_spanner_prepaid_generation_legacy_outbox_failure_rolls_back_entities(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, database = make_fake_store(
        operational_analytics_outbox_enabled=True,
        generation_records_enabled=False,
    )
    gen = _prepaid_pool_generation("gen-spanner-legacy-atomic")
    original_update = _FakeTransaction.execute_update
    failed_once = False

    def fail_outbox_once(transaction: Any, sql: str, **kwargs: Any) -> int:
        nonlocal failed_once
        if sql.startswith("INSERT INTO tr_operational_analytics_outbox") and not failed_once:
            failed_once = True
            raise RuntimeError("injected legacy outbox failure")
        return original_update(transaction, sql, **kwargs)

    monkeypatch.setattr(_FakeTransaction, "execute_update", fail_outbox_once)

    with pytest.raises(RuntimeError, match="injected legacy outbox failure"):
        store.record_prepaid_generation(gen)

    assert ("generation", gen.id) not in database.rows
    assert ("generation_by_workspace", generation_workspace_id(gen)) not in database.rows
    assert database.operational_analytics_outbox == []

    assert store.record_prepaid_generation(gen) is True
    assert ("generation", gen.id) in database.rows
    assert ("generation_by_workspace", generation_workspace_id(gen)) in database.rows
    assert len(database.operational_analytics_outbox) == 1


@pytest.mark.parametrize("generation_records_enabled", [True, False])
def test_spanner_prepaid_generation_refusal_opens_no_transaction(
    generation_records_enabled: bool,
) -> None:
    store, database = make_fake_store(
        operational_analytics_outbox_enabled=True,
        generation_records_enabled=generation_records_enabled,
    )
    refused = _prepaid_pool_generation("gen-spanner-refused", cost=-1)
    tags_before = list(database.transaction_tags)

    with pytest.raises(ValueError, match="^prepaid_generation_cost_out_of_range$"):
        store.record_prepaid_generation(refused)

    assert database.transaction_tags == tags_before
    assert database.generation_records == {}
    assert ("generation", refused.id) not in database.rows
    assert database.operational_analytics_outbox == []

    # and the id is still free
    accepted = _prepaid_pool_generation("gen-spanner-refused")
    assert store.record_prepaid_generation(accepted) is True
    assert len(database.operational_analytics_outbox) == 1


@pytest.mark.parametrize("generation_records_enabled", [True, False])
def test_spanner_prepaid_generation_without_param_types_opens_no_transaction(
    generation_records_enabled: bool,
) -> None:
    store, database = make_fake_store(
        operational_analytics_outbox_enabled=True,
        generation_records_enabled=generation_records_enabled,
    )
    store.generation_store._param_types = None
    gen = _prepaid_pool_generation("gen-spanner-no-types")
    tags_before = list(database.transaction_tags)

    with pytest.raises(RuntimeError, match="^Spanner param types are not configured$"):
        store.record_prepaid_generation(gen)

    assert database.transaction_tags == tags_before
    assert database.generation_records == {}
    assert ("generation", gen.id) not in database.rows
    assert database.operational_analytics_outbox == []


@pytest.mark.parametrize("generation_records_enabled", [True, False])
def test_spanner_prepaid_generation_without_outbox_records_and_queues_nothing(
    generation_records_enabled: bool,
) -> None:
    store, database = make_fake_store(
        operational_analytics_outbox_enabled=False,
        generation_records_enabled=generation_records_enabled,
    )
    gen = _prepaid_pool_generation(f"gen-spanner-no-outbox-{int(generation_records_enabled)}")

    assert store.record_prepaid_generation(gen) is True
    assert store.record_prepaid_generation(gen) is False

    loaded = store.get_generation(gen.id)
    assert loaded is not None
    assert loaded.id == gen.id
    assert loaded.provider == "pool"
    assert loaded.provider_name == "Pool"
    assert database.operational_analytics_outbox == []


def _use_generation_records(store: Any, enabled: bool) -> None:
    store._generation_records_enabled = enabled
    store.generation_store._generation_records_enabled = enabled


def test_spanner_prepaid_generation_replayed_after_typed_cutover_sees_legacy_entity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, database = make_fake_store(
        operational_analytics_outbox_enabled=True,
        generation_records_enabled=False,
    )
    first = _prepaid_pool_generation("gen-spanner-cutover-1")
    assert store.record_prepaid_generation(first) is True
    stored_body = database.rows[("generation", first.id)].body

    _use_generation_records(store, True)
    calls = record_statements(monkeypatch)

    different = _prepaid_pool_generation(first.id, cost=99_000, provider_name="Acme AI")
    assert store.record_prepaid_generation(different) is False

    replay_statements = [sql for _, sql in calls]
    assert len({id(tx) for tx, _ in calls}) == 1
    assert len(replay_statements) == 2
    assert replay_statements[0].startswith("select payload from tr_generation ")
    assert replay_statements[1].startswith("select body from tr_entities ")
    assert not any(sql.startswith("insert ") for sql in replay_statements)

    assert store.get_generation(first.id) == first
    assert first.id not in database.generation_records
    assert database.generation_records == {}
    assert database.rows[("generation", first.id)].body == stored_body
    assert len(database.operational_analytics_outbox) == 1
    assert json.loads(str(database.operational_analytics_outbox[0]["payload"])) == (
        activity_payload(first)
    )

    # A new id on the same switched store is still recorded as a typed row.
    second = _prepaid_pool_generation(
        "gen-spanner-cutover-2", cost=31_000, provider_name="Acme AI"
    )
    assert store.record_prepaid_generation(second) is True
    assert list(database.generation_records) == [second.id]
    assert ("generation", second.id) not in database.rows
    assert store.get_generation(second.id) == second
    assert len(database.operational_analytics_outbox) == 2
    assert json.loads(str(database.operational_analytics_outbox[1]["payload"])) == (
        activity_payload(second)
    )


def test_spanner_prepaid_generation_respects_legacy_entity_written_by_add_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, database = make_fake_store(
        operational_analytics_outbox_enabled=True,
        generation_records_enabled=False,
    )
    legacy = dataclasses.replace(
        _prepaid_pool_generation("gen-spanner-legacy-add-1", cost=12_345),
        provider="anthropic",
        provider_name="Anthropic",
    )
    store.add_generation(legacy)

    assert database.generation_records == {}
    assert database.typed == {}
    assert database.reservations == {}
    stored_body = database.rows[("generation", legacy.id)].body
    outbox_before = list(database.operational_analytics_outbox)
    assert len(outbox_before) == 1
    assert json.loads(str(outbox_before[0]["payload"])) == activity_payload(legacy)

    _use_generation_records(store, True)
    calls = record_statements(monkeypatch)

    replay = _prepaid_pool_generation(legacy.id, cost=99_000, provider_name="Acme AI")
    assert store.record_prepaid_generation(replay) is False

    replay_statements = [sql for _, sql in calls]
    assert len({id(tx) for tx, _ in calls}) == 1
    assert len(replay_statements) == 2
    assert replay_statements[0].startswith("select payload from tr_generation ")
    assert replay_statements[1].startswith("select body from tr_entities ")
    assert not any(sql.startswith("insert ") for sql in replay_statements)

    assert store.get_generation(legacy.id) == legacy
    assert database.generation_records == {}
    assert database.rows[("generation", legacy.id)].body == stored_body
    assert database.operational_analytics_outbox == outbox_before


@pytest.mark.parametrize("generation_records_enabled", [True, False])
def test_spanner_prepaid_generation_writers_receive_fresh_record_and_match_activity_payload(
    generation_records_enabled: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, database = make_fake_store(
        operational_analytics_outbox_enabled=True,
        generation_records_enabled=generation_records_enabled,
    )
    seen_insert: list[Generation] = []
    seen_json_body: list[Generation] = []
    seen_outbox: list[Generation] = []

    orig_insert = storage_gcp_generations.insert_generation_record
    orig_json_body = storage_gcp_generations.json_body
    orig_enqueue = SpannerOperationalAnalyticsOutbox.enqueue_activity_tx

    def rec_insert(
        transaction: Any, param_types: Any, generation: Generation, *, terminal_at: Any,
    ) -> None:
        seen_insert.append(generation)
        orig_insert(transaction, param_types, generation, terminal_at=terminal_at)

    def rec_json_body(value: Any) -> str:
        if isinstance(value, Generation):
            seen_json_body.append(value)
        return orig_json_body(value)

    def rec_enqueue(self_outbox: Any, transaction: Any, generation: Generation) -> None:
        seen_outbox.append(generation)
        orig_enqueue(self_outbox, transaction, generation)

    monkeypatch.setattr(storage_gcp_generations, "insert_generation_record", rec_insert)
    monkeypatch.setattr(storage_gcp_generations, "json_body", rec_json_body)
    monkeypatch.setattr(SpannerOperationalAnalyticsOutbox, "enqueue_activity_tx", rec_enqueue)

    def assert_writers_saw_fresh(caller_obj: Generation) -> None:
        if generation_records_enabled:
            assert len(seen_insert) >= 1
            assert seen_json_body == []
        else:
            assert len(seen_json_body) >= 1
            assert seen_insert == []
        assert len(seen_outbox) >= 1
        received = seen_insert + seen_json_body + seen_outbox
        assert len(received) >= 2
        for rec in received:
            assert rec is not caller_obj
            assert rec.app_categories is not caller_obj.app_categories
            assert rec.tags is not caller_obj.tags
            assert type(rec.app_categories) is list
            assert type(rec.tags) is dict

    def queued_payload(generation_id: str) -> dict[str, Any]:
        matching = [
            row for row in database.operational_analytics_outbox if row["event_id"] == generation_id
        ]
        assert len(matching) == 1
        return dict(json.loads(str(matching[0]["payload"])))

    mode = int(generation_records_enabled)

    # 1. Plain record + caller mutation after the call (T8(ii)) + writer identity.
    given = _prepaid_pool_generation(f"gen-spanner-fresh-{mode}")
    given.app_categories = ["coding"]
    given.tags = {"env": "prod"}
    pristine = copy.deepcopy(given)
    seen_insert.clear()
    seen_json_body.clear()
    seen_outbox.clear()
    assert store.record_prepaid_generation(given) is True
    assert_writers_saw_fresh(given)
    given.app_categories.append("mutated")
    given.tags["added"] = "yes"
    given.tags["env"] = "mutated"
    given.model = "mutated/model"
    given.total_cost_microdollars = 999_999
    assert_same_record(store.get_generation(pristine.id), pristine)
    assert queued_payload(pristine.id) == activity_payload(pristine)

    # 2. Reproduction (a): changed copy dict.
    given_a = _prepaid_pool_generation(f"gen-spanner-changed-copy-{mode}")
    given_a.app_categories = ["coding"]
    given_a.tags = {"env": "prod"}
    pristine_a = copy.deepcopy(given_a)
    with_changed_copy_dict(given_a)
    seen_insert.clear()
    seen_json_body.clear()
    seen_outbox.clear()
    assert store.record_prepaid_generation(given_a) is True
    assert_writers_saw_fresh(given_a)
    assert_same_record(store.get_generation(pristine_a.id), pristine_a)
    assert queued_payload(pristine_a.id) == activity_payload(pristine_a)

    # 3. Reproduction (c): renamed model key.
    given_c = _prepaid_pool_generation(f"gen-spanner-renamed-key-{mode}")
    given_c.app_categories = ["coding"]
    given_c.tags = {"env": "prod"}
    pristine_c = copy.deepcopy(given_c)
    with_renamed_model_key(given_c)
    seen_insert.clear()
    seen_json_body.clear()
    seen_outbox.clear()
    assert store.record_prepaid_generation(given_c) is True
    assert_writers_saw_fresh(given_c)
    assert_same_record(store.get_generation(pristine_c.id), pristine_c)
    assert queued_payload(pristine_c.id) == activity_payload(pristine_c)
