from __future__ import annotations

import copy
import datetime as dt
import json
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from tests.fakes.spanner import make_fake_store
from trusted_router import spend_windows, storage_keys
from trusted_router.spend_windows import utcnow, window_floors
from trusted_router.storage import InMemoryStore
from trusted_router.storage_gcp_authorize import (
    AuthorizeOutcome,
    SettleOutcome,
    authorize_atomic,
    check_key_window_limits,
    settle_atomic,
)
from trusted_router.storage_gcp_counter_reconcile import (
    repair_typed_reserved,
)
from trusted_router.storage_gcp_counters import (
    CREDIT_BALANCE_TABLE,
    KEY_LIMIT_TABLE,
    key_usage_shard_count,
    partition_key_limit,
)
from trusted_router.storage_gcp_credit_shard_admin import reshard_credit_account
from trusted_router.storage_gcp_key_shard_admin import (
    inspect_key_usage_reshard,
    reshard_key_usage,
)
from trusted_router.storage_models import CreditAccount, Reservation, Workspace


def _seed(*, key_shards: int = 4) -> tuple[Any, Any, Any]:
    store, database = make_fake_store()
    workspace_id = "ws-key-shards"
    store._write_entity(
        "workspace",
        workspace_id,
        Workspace(
            id=workspace_id,
            name="Key shard test",
            owner_user_id="owner",
            billing_paused=True,
        ),
    )
    store._write_entity(
        "credit",
        workspace_id,
        CreditAccount(workspace_id=workspace_id),
    )
    database.typed.setdefault(CREDIT_BALANCE_TABLE, {})[(workspace_id, 0)] = {
        "workspace_id": workspace_id,
        "shard": 0,
        "total_credits": 1_000_000,
        "total_usage": 0,
        "reserved": 0,
        "source_updated_at": None,
        "updated_at": None,
    }
    _raw, key = store.api_keys.create(
        workspace_id=workspace_id,
        name="uncapped-sharded-key",
        creator_user_id=None,
        limit_microdollars=None,
    )
    key.usage_shard_count = key_shards
    store._write_entity("api_key", key.hash, key)
    rows = database.typed.setdefault(KEY_LIMIT_TABLE, {})
    for shard in range(key_shards):
        rows.setdefault(
            (key.hash, shard),
            {
                "key_hash": key.hash,
                "shard": shard,
                "limit_micro": None,
                "usage": 0,
                "byok_usage": 0,
                "reserved": 0,
                "include_byok": True,
                "day_limit_micro": None,
                "week_limit_micro": None,
                "month_limit_micro": None,
                "day_usage": 0,
                "day_start": None,
                "week_usage": 0,
                "week_start": None,
                "month_usage": 0,
                "month_start": None,
                "source_updated_at": None,
                "updated_at": None,
            },
        )
    return store, database, key


def _auth_body(authorization_id: str, reservation_id: str) -> str:
    return json.dumps(
        {"id": authorization_id, "credit_reservation_id": reservation_id}
    )


@st.composite
def _key_limit_partition_cases(
    draw: Any,
) -> tuple[int, list[int], list[int], list[int], bool]:
    shard_count = draw(st.integers(min_value=1, max_value=16))
    counters = st.lists(
        st.integers(min_value=0, max_value=1_000_000),
        min_size=shard_count,
        max_size=shard_count,
    )
    usage = draw(counters)
    byok_usage = draw(counters)
    reserved = draw(counters)
    include_byok = draw(st.booleans())
    consumed = sum(usage) + sum(reserved)
    if include_byok:
        consumed += sum(byok_usage)
    limit = draw(st.integers(min_value=0, max_value=consumed + 1_000_000))
    return limit, usage, byok_usage, reserved, include_byok


@given(case=_key_limit_partition_cases())
def test_key_limit_partition_preserves_global_cap_for_all_counter_shapes(
    case: tuple[int, list[int], list[int], list[int], bool],
) -> None:
    limit, usage, byok_usage, reserved, include_byok = case
    limits = partition_key_limit(
        limit,
        usage_parts=usage,
        byok_usage_parts=byok_usage,
        reserved_parts=reserved,
        include_byok=include_byok,
    )
    consumed = [
        current_usage
        + (current_byok if include_byok else 0)
        + current_reserved
        for current_usage, current_byok, current_reserved in zip(
            usage,
            byok_usage,
            reserved,
            strict=True,
        )
    ]

    assert len(limits) == len(usage)
    assert all(value is not None and value >= 0 for value in limits)
    assert sum(value for value in limits if value is not None) == limit
    if limit >= sum(consumed):
        assert all(
            value >= current
            for value, current in zip(limits, consumed, strict=True)
            if value is not None
        )
        assert sum(
            value - current
            for value, current in zip(limits, consumed, strict=True)
            if value is not None
        ) == limit - sum(consumed)
    else:
        assert all(
            value <= current
            for value, current in zip(limits, consumed, strict=True)
            if value is not None
        )


def test_key_usage_shards_default_and_accept_escrowed_lifetime_caps() -> None:
    assert key_usage_shard_count({}) == 1
    assert key_usage_shard_count({"usage_shard_count": 16}) == 16
    with pytest.raises(ValueError, match="positive integer"):
        key_usage_shard_count({"usage_shard_count": 0})
    with pytest.raises(ValueError, match="must not exceed"):
        key_usage_shard_count({"usage_shard_count": 65})
    assert (
        key_usage_shard_count(
            {"usage_shard_count": 2, "limit_microdollars": 1_000_000}
        )
        == 2
    )
    assert (
        key_usage_shard_count(
            {"usage_shard_count": 2, "limit_daily_microdollars": 1_000_000}
        )
        == 2
    )


def test_new_uncapped_key_inherits_workspace_credit_shards() -> None:
    store, database = make_fake_store()
    workspace_id = "ws-new-key-shards"
    store._write_entity(
        "credit",
        workspace_id,
        CreditAccount(workspace_id=workspace_id, shard_count=16),
    )

    _raw, key = store.create_api_key(
        workspace_id=workspace_id,
        name="inherits-workspace-scale",
        creator_user_id=None,
    )

    assert key.usage_shard_count == 16
    assert {
        shard
        for key_hash, shard in database.typed[KEY_LIMIT_TABLE]
        if key_hash == key.hash
    } == set(range(16))


def test_new_lifetime_capped_key_inherits_workspace_shards_with_exact_escrow() -> None:
    store, database = make_fake_store()
    workspace_id = "ws-new-capped-key"
    store._write_entity(
        "credit",
        workspace_id,
        CreditAccount(workspace_id=workspace_id, shard_count=16),
    )

    _raw, key = store.create_api_key(
        workspace_id=workspace_id,
        name="exact-cap",
        creator_user_id=None,
        limit_microdollars=1_000_000,
    )

    assert key.usage_shard_count == 16
    rows = [
        row
        for (key_hash, _shard), row in database.typed[KEY_LIMIT_TABLE].items()
        if key_hash == key.hash
    ]
    assert len(rows) == 16
    assert sum(row["limit_micro"] for row in rows) == 1_000_000
    assert {row["limit_micro"] for row in rows} == {62_500}


def test_key_limit_partition_preserves_only_real_remaining_headroom() -> None:
    limits = partition_key_limit(
        20_000,
        usage_parts=[10_000, 0, 0, 0],
        byok_usage_parts=[0, 0, 0, 0],
        reserved_parts=[2_000, 0, 0, 0],
        include_byok=True,
    )

    assert sum(limit for limit in limits if limit is not None) == 20_000
    assert limits == (14_000, 2_000, 2_000, 2_000)
    assert sum(
        limit - consumed
        for limit, consumed in zip(limits, (12_000, 0, 0, 0), strict=True)
        if limit is not None
    ) == 8_000


def test_key_limit_partition_below_current_spend_creates_no_headroom() -> None:
    limits = partition_key_limit(
        5_000,
        usage_parts=[4_000, 3_000],
        byok_usage_parts=[0, 0],
        reserved_parts=[1_000, 0],
        include_byok=True,
    )

    assert sum(limit for limit in limits if limit is not None) == 5_000
    assert all(
        limit <= consumed
        for limit, consumed in zip(limits, (5_000, 3_000), strict=True)
        if limit is not None
    )


def test_sharded_key_metadata_update_does_not_clobber_typed_counters() -> None:
    store, database, key = _seed(key_shards=4)
    rows = database.typed[KEY_LIMIT_TABLE]

    assert {(key.hash, shard) for shard in range(4)} <= set(rows)
    for shard in range(4):
        row = rows[(key.hash, shard)]
        assert row["limit_micro"] is None
        assert row["usage"] == 0
        assert row["byok_usage"] == 0
        assert row["reserved"] == 0

    rows[(key.hash, 2)]["usage"] = 123
    capped = store.api_keys.update(key.hash, {"limit_microdollars": 1_000_000})
    assert capped is not None
    escrow_before = [rows[(key.hash, shard)]["limit_micro"] for shard in range(4)]

    renamed = store.api_keys.update(key.hash, {"name": "renamed"})

    assert renamed is not None
    assert renamed.name == "renamed"
    assert rows[(key.hash, 2)]["usage"] == 123
    assert [rows[(key.hash, shard)]["limit_micro"] for shard in range(4)] == escrow_before


def test_authorize_records_key_shard_and_settle_spreads_exact_usage() -> None:
    store, database, key = _seed(key_shards=4)
    reservations: list[str] = []

    for index in range(40):
        first = index % 4
        candidates = tuple((first + offset) % 4 for offset in range(4))
        result = authorize_atomic(
            store._database,
            store._param_types,
            workspace_id="ws-key-shards",
            key_hash=key.hash,
            estimate=1_000,
            has_credit_candidate=True,
            reservation_usage_type="Credits",
            idempotency_scope=f"key-shard-{index}",
            idempotency_fingerprint="same-body",
            expires_at="2026-12-01T00:00:00Z",
            build_auth_body=_auth_body,
            key_shard_candidates=candidates,
        )
        assert result["outcome"] == AuthorizeOutcome.ACCEPTED
        assert result["key_shard"] == first
        reservations.append(result["reservation_id"])

    for reservation_id in reservations:
        settled = settle_atomic(
            store._database,
            store._param_types,
            reservation_id=reservation_id,
            actual_micro=900,
            settled_usage_type="Credits",
            success=True,
        )
        assert settled["outcome"] == SettleOutcome.SETTLED

    rows = database.typed[KEY_LIMIT_TABLE]
    assert [rows[(key.hash, shard)]["usage"] for shard in range(4)] == [9_000] * 4
    assert [rows[(key.hash, shard)]["reserved"] for shard in range(4)] == [0] * 4
    assert sum(row["total_usage"] for row in database.typed[CREDIT_BALANCE_TABLE].values()) == 36_000


def test_sharded_lifetime_cap_cannot_be_overspent_across_candidates() -> None:
    store, database, key = _seed(key_shards=4)
    updated = store.api_keys.update(key.hash, {"limit_microdollars": 12_000})
    assert updated is not None

    outcomes: list[str] = []
    for index in range(13):
        first = index % 4
        candidates = tuple((first + offset) % 4 for offset in range(4))
        result = authorize_atomic(
            store._database,
            store._param_types,
            workspace_id=key.workspace_id,
            key_hash=key.hash,
            estimate=1_000,
            has_credit_candidate=True,
            reservation_usage_type="Credits",
            idempotency_scope=f"exact-cap-{index}",
            idempotency_fingerprint="same-body",
            expires_at="2026-12-01T00:00:00Z",
            build_auth_body=_auth_body,
            key_shard_candidates=candidates,
        )
        outcomes.append(result["outcome"])

    assert outcomes == [AuthorizeOutcome.ACCEPTED] * 12 + [
        AuthorizeOutcome.KEY_LIMIT_EXCEEDED
    ]
    rows = database.typed[KEY_LIMIT_TABLE]
    assert sum(rows[(key.hash, shard)]["reserved"] for shard in range(4)) == 12_000
    assert sum(rows[(key.hash, shard)]["limit_micro"] for shard in range(4)) == 12_000


def test_large_affordable_hold_rebalances_fragmented_key_escrow_once() -> None:
    store, database, key = _seed(key_shards=4)
    updated = store.api_keys.update(key.hash, {"limit_microdollars": 20_000})
    assert updated is not None
    assert {
        database.typed[KEY_LIMIT_TABLE][(key.hash, shard)]["limit_micro"]
        for shard in range(4)
    } == {5_000}

    outcome, authorization = store.authorize_gateway_typed(
        workspace_id=key.workspace_id,
        key_hash=key.hash,
        estimate=10_000,
        has_credit_candidate=True,
        reservation_usage_type="Credits",
        model_id="test/model",
        provider="test",
        requested_model_id="test/model",
        candidate_model_ids=["test/model"],
        region="test",
        endpoint_id="test-endpoint",
        candidate_endpoint_ids=["test-endpoint"],
        idempotency_key="large-escrow-hold",
        idempotency_fingerprint="same-body",
        key_usage_shards=4,
    )

    assert outcome == AuthorizeOutcome.ACCEPTED
    assert authorization is not None
    rows = database.typed[KEY_LIMIT_TABLE]
    assert sum(rows[(key.hash, shard)]["limit_micro"] for shard in range(4)) == 20_000
    assert sum(rows[(key.hash, shard)]["reserved"] for shard in range(4)) == 10_000

    rejected, second_authorization = store.authorize_gateway_typed(
        workspace_id=key.workspace_id,
        key_hash=key.hash,
        estimate=10_001,
        has_credit_candidate=True,
        reservation_usage_type="Credits",
        model_id="test/model",
        provider="test",
        requested_model_id="test/model",
        candidate_model_ids=["test/model"],
        region="test",
        endpoint_id="test-endpoint",
        candidate_endpoint_ids=["test-endpoint"],
        idempotency_key="too-large-after-escrow-hold",
        idempotency_fingerprint="same-body",
        key_usage_shards=4,
    )

    assert rejected == AuthorizeOutcome.KEY_LIMIT_EXCEEDED
    assert second_authorization is None
    assert sum(rows[(key.hash, shard)]["limit_micro"] for shard in range(4)) == 20_000
    assert sum(rows[(key.hash, shard)]["reserved"] for shard in range(4)) == 10_000


def test_idempotent_replay_keeps_original_key_shard() -> None:
    store, database, key = _seed(key_shards=4)
    common = {
        "database": store._database,
        "param_types": store._param_types,
        "workspace_id": "ws-key-shards",
        "key_hash": key.hash,
        "estimate": 1_000,
        "has_credit_candidate": True,
        "reservation_usage_type": "Credits",
        "idempotency_scope": "same-key-shard-request",
        "idempotency_fingerprint": "same-body",
        "expires_at": "2026-12-01T00:00:00Z",
        "build_auth_body": _auth_body,
    }

    first = authorize_atomic(**common, key_shard_candidates=(3, 2, 1, 0))
    replay = authorize_atomic(**common, key_shard_candidates=(0, 1, 2, 3))

    assert first["outcome"] == AuthorizeOutcome.ACCEPTED
    assert replay["outcome"] == AuthorizeOutcome.REPLAY
    assert replay["key_shard"] == first["key_shard"] == 3
    assert database.reservations[first["reservation_id"]]["key_shard"] == 3


def test_typed_key_usage_sums_shards_and_current_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    """And says which windows those were."""
    store, database, key = _seed(key_shards=4)
    now = [dt.datetime(2026, 12, 19, 23, 59, 59, tzinfo=dt.UTC)]
    monkeypatch.setattr(spend_windows, "utcnow", lambda: now[0])
    floors = window_floors(now[0])
    rows = database.typed[KEY_LIMIT_TABLE]
    for shard in range(4):
        row = rows[(key.hash, shard)]
        row["usage"] = 10 + shard
        row["byok_usage"] = 2 + shard
        row["reserved"] = shard
        row["day_usage"] = 3 + shard
        row["day_start"] = floors["daily"]
        row["week_usage"] = 4 + shard
        row["week_start"] = floors["weekly"]
        row["month_usage"] = 5 + shard
        row["month_start"] = floors["monthly"]

    usage = store.typed_key_usage(key.hash)

    assert usage == {
        "usage": 46,
        "byok_usage": 14,
        "reserved": 6,
        "windows": {"daily": 18, "weekly": 22, "monthly": 26},
        "window_starts": floors,
    }
    now[0] += dt.timedelta(seconds=1)
    usage = store.typed_key_usage(key.hash)
    assert usage is not None and usage["windows"] == {"daily": 0, "weekly": 22, "monthly": 26}
    assert usage["window_starts"] == {**floors, "daily": now[0]}


@pytest.mark.parametrize("reader", ["before midnight", "after it"])
def test_a_total_is_never_of_two_days(monkeypatch: pytest.MonkeyPatch, reader: str) -> None:
    """A process whose clock is a moment ahead has turned one shard to the next
    day, and the others have this day's usage still."""
    store, database, key = _seed(key_shards=2)
    today, tomorrow = (dt.datetime(2026, 12, day, tzinfo=dt.UTC) for day in (19, 20))
    now = tomorrow - dt.timedelta(milliseconds=5) if reader == "before midnight" else tomorrow
    monkeypatch.setattr(spend_windows, "utcnow", lambda: now)
    floors = window_floors(today)
    for shard, (start, used) in enumerate([(tomorrow, 6), (today, 7)]):
        database.typed[KEY_LIMIT_TABLE][(key.hash, shard)].update(
            day_usage=used, day_start=start, week_usage=used, week_start=floors["weekly"],
            month_usage=used, month_start=floors["monthly"])
    usage = store.typed_key_usage(key.hash)
    assert usage is not None and usage["windows"] == {"daily": 6, "weekly": 13, "monthly": 13}
    assert usage["window_starts"] == {**floors, "daily": tomorrow}


@pytest.mark.parametrize(("ahead", "daily"), [(59, 6), (60, 13)])
def test_a_start_that_is_no_clocks_moves_no_window(monkeypatch: pytest.MonkeyPatch, ahead: int, daily: int) -> None:
    """One further ahead than clocks are apart is counted with this day's, as it is
    by the limits, and hides none of it."""
    store, database, key = _seed(key_shards=2)
    today, tomorrow = (dt.datetime(2026, 12, day, tzinfo=dt.UTC) for day in (19, 20))
    monkeypatch.setattr(spend_windows, "utcnow", lambda: tomorrow - dt.timedelta(seconds=ahead))
    for shard, (start, used) in enumerate([(tomorrow, 6), (today, 7)]):
        database.typed[KEY_LIMIT_TABLE][(key.hash, shard)].update(day_usage=used, day_start=start)
    usage = store.typed_key_usage(key.hash)
    assert usage is not None and usage["windows"]["daily"] == daily
    assert usage["window_starts"]["daily"] == (tomorrow if daily == 6 else today)


def test_a_memory_stores_usage_is_of_the_windows_that_it_says(monkeypatch: pytest.MonkeyPatch) -> None:
    """One reading of the clock tells both, also when a day ends between two."""
    store = InMemoryStore()
    workspace = store.create_workspace(owner_user_id="owner-usage", name="usage")
    _raw, key = store.create_api_key(workspace_id=workspace.id, name="usage", creator_user_id="owner-usage")
    last = dt.datetime(2026, 12, 19, 23, 59, 59, tzinfo=dt.UTC)
    monkeypatch.setattr(spend_windows, "utcnow", lambda: last)
    monkeypatch.setattr(storage_keys, "utcnow", lambda: last)
    store.api_keys.add_usage(key.hash, 5, is_byok=False)
    monkeypatch.setattr(storage_keys, "utcnow", lambda: last + dt.timedelta(seconds=1))
    usage = store.typed_key_usage(key.hash)
    assert usage is not None and usage["windows"] == {"daily": 5, "weekly": 5, "monthly": 5}
    assert usage["window_starts"] == window_floors(last)


def test_typed_key_usage_fails_closed_on_missing_configured_shard() -> None:
    store, database, key = _seed(key_shards=4)

    database.typed[KEY_LIMIT_TABLE].pop((key.hash, 3))

    with pytest.raises(RuntimeError, match="usage shard set is incomplete"):
        store.typed_key_usage(key.hash)


def test_deleting_sharded_key_leaves_typed_usage_rows() -> None:
    store, database, key = _seed(key_shards=4)

    assert store.api_keys.delete(key.hash)

    assert ("api_key", key.hash) not in database.rows
    assert {(key.hash, shard) for shard in range(4)} <= set(database.typed[KEY_LIMIT_TABLE])


def test_adding_a_limit_to_sharded_key_partitions_exact_headroom_atomically() -> None:
    store, database, key = _seed(key_shards=4)
    rows = database.typed[KEY_LIMIT_TABLE]
    rows[(key.hash, 0)]["usage"] = 100_000
    rows[(key.hash, 1)]["reserved"] = 20_000

    updated = store.api_keys.update(key.hash, {"limit_microdollars": 1_000_000})

    persisted = store.api_keys.get_by_hash(key.hash)
    assert persisted is not None
    assert updated is not None
    assert persisted.limit_microdollars == 1_000_000
    assert persisted.usage_shard_count == 4
    limits = [rows[(key.hash, shard)]["limit_micro"] for shard in range(4)]
    assert sum(limits) == 1_000_000
    assert sum(
        limits[shard]
        - rows[(key.hash, shard)]["usage"]
        - rows[(key.hash, shard)]["reserved"]
        for shard in range(4)
    ) == 880_000


def test_adding_window_limits_to_sharded_key_preserves_usage_rows() -> None:
    store, database, key = _seed(key_shards=4)
    rows = database.typed[KEY_LIMIT_TABLE]
    rows[(key.hash, 2)]["usage"] = 123
    rows[(key.hash, 2)]["day_usage"] = 45
    rows[(key.hash, 2)]["day_start"] = window_floors(utcnow())["daily"]

    updated = store.api_keys.update(
        key.hash,
        {
            "limit_daily_microdollars": 1_000_000,
            "limit_weekly_microdollars": 4_000_000,
        },
    )

    assert updated is not None
    assert updated.usage_shard_count == 4
    for shard in range(4):
        assert rows[(key.hash, shard)]["day_limit_micro"] == 1_000_000
        assert rows[(key.hash, shard)]["week_limit_micro"] == 4_000_000
    assert rows[(key.hash, 2)]["usage"] == 123
    assert rows[(key.hash, 2)]["day_usage"] == 45


def test_window_limit_check_sums_all_usage_shards_and_fails_closed() -> None:
    store, database, key = _seed(key_shards=4)
    floors = window_floors(utcnow())
    rows = database.typed[KEY_LIMIT_TABLE]
    for shard, usage in enumerate((200, 250, 300, 150)):
        rows[(key.hash, shard)]["day_usage"] = usage
        rows[(key.hash, shard)]["day_start"] = floors["daily"]

    assert (
        check_key_window_limits(
            store._database,
            store._param_types,
            key_hash=key.hash,
            estimate=101,
            window_limits={"daily": 1_000},
            shard_count=4,
        )
        == "daily"
    )
    assert (
        check_key_window_limits(
            store._database,
            store._param_types,
            key_hash=key.hash,
            estimate=100,
            window_limits={"daily": 1_000},
            shard_count=4,
        )
        is None
    )

    rows.pop((key.hash, 3))
    with pytest.raises(RuntimeError, match="usage shard set is incomplete"):
        check_key_window_limits(
            store._database,
            store._param_types,
            key_hash=key.hash,
            estimate=1,
            window_limits={"daily": 1_000},
            shard_count=4,
        )
    with pytest.raises(ValueError, match="shard_count must be positive"):
        check_key_window_limits(
            store._database,
            store._param_types,
            key_hash=key.hash,
            estimate=1,
            window_limits={"daily": 1_000},
            shard_count=0,
        )


def test_typed_gateway_authorize_applies_window_limit_across_shards() -> None:
    store, database, key = _seed(key_shards=4)
    floors = window_floors(utcnow())
    rows = database.typed[KEY_LIMIT_TABLE]
    for shard in range(4):
        rows[(key.hash, shard)]["day_usage"] = 250
        rows[(key.hash, shard)]["day_start"] = floors["daily"]

    outcome, authorization = store.authorize_gateway_typed(
        workspace_id=key.workspace_id,
        key_hash=key.hash,
        estimate=1,
        has_credit_candidate=True,
        reservation_usage_type="Credits",
        model_id="test/model",
        provider="test",
        requested_model_id="test/model",
        candidate_model_ids=["test/model"],
        region="test",
        endpoint_id="test-endpoint",
        candidate_endpoint_ids=["test-endpoint"],
        idempotency_key="window-shard-limit",
        idempotency_fingerprint="same-body",
        key_usage_shards=4,
        window_limits={"daily": 1_000},
    )

    assert outcome == f"{AuthorizeOutcome.KEY_WINDOW_LIMIT_EXCEEDED}:daily"
    decision = getattr(outcome, "rate_limit", None)
    assert decision is not None
    assert decision.window == "daily"
    assert decision.limit == 1_000
    assert decision.remaining == 0
    assert decision.allowed is False
    assert authorization is None


def test_key_usage_operator_split_and_unshard_preserve_all_usage() -> None:
    store, database, key = _seed(key_shards=1)
    key.limit_daily_microdollars = 1_000_000
    key.limit_weekly_microdollars = 4_000_000
    key.limit_monthly_microdollars = 10_000_000
    store._write_entity("api_key", key.hash, key)
    floors = window_floors(utcnow())
    row = database.typed[KEY_LIMIT_TABLE][(key.hash, 0)]
    row.update(
        usage=101,
        byok_usage=37,
        day_usage=19,
        day_start=floors["daily"],
        week_usage=23,
        week_start=floors["weekly"],
        month_usage=29,
        month_start=floors["monthly"],
    )

    split = reshard_key_usage(store, key.hash, 16, apply=True)

    assert split.ready and split.applied
    assert split.current_shard_count == 16
    assert split.usage_micro == 101
    assert split.byok_usage_micro == 37
    rows = [database.typed[KEY_LIMIT_TABLE][(key.hash, shard)] for shard in range(16)]
    assert sum(row["usage"] for row in rows) == 101
    assert sum(row["byok_usage"] for row in rows) == 37
    assert sum(row["day_usage"] for row in rows) == 19
    assert sum(row["week_usage"] for row in rows) == 23
    assert sum(row["month_usage"] for row in rows) == 29
    assert all(row["reserved"] == 0 for row in rows)
    assert all(row["day_limit_micro"] == 1_000_000 for row in rows)
    assert all(row["week_limit_micro"] == 4_000_000 for row in rows)
    assert all(row["month_limit_micro"] == 10_000_000 for row in rows)

    unshard = reshard_key_usage(store, key.hash, 1, apply=True)

    assert unshard.ready and unshard.applied
    [single] = [
        row
        for (row_key, _shard), row in database.typed[KEY_LIMIT_TABLE].items()
        if row_key == key.hash
    ]
    assert single["usage"] == 101
    assert single["byok_usage"] == 37
    assert single["day_usage"] == 19
    assert single["week_usage"] == 23
    assert single["month_usage"] == 29
    persisted = store.api_keys.get_by_hash(key.hash)
    assert persisted.usage_shard_count == 1
    assert persisted.usage_microdollars == 101
    assert persisted.byok_usage_microdollars == 37


def test_online_credit_and_key_split_preserve_then_settle_live_request() -> None:
    store, database, key = _seed(key_shards=1)
    authorized = authorize_atomic(
        store._database,
        store._param_types,
        workspace_id=key.workspace_id,
        key_hash=key.hash,
        estimate=1_000,
        has_credit_candidate=True,
        reservation_usage_type="Credits",
        idempotency_scope="online-reshard-live",
        idempotency_fingerprint="same-body",
        expires_at="2026-12-01T00:00:00Z",
        build_auth_body=_auth_body,
        credit_shard_candidates=(0,),
        key_shard_candidates=(0,),
    )
    assert authorized["outcome"] == AuthorizeOutcome.ACCEPTED
    reservation_id = authorized["reservation_id"]

    credit_split = reshard_credit_account(
        store,
        key.workspace_id,
        4,
        apply=True,
        preserve_open_holds=True,
    )
    key_split = reshard_key_usage(
        store,
        key.hash,
        4,
        apply=True,
        preserve_open_holds=True,
    )

    assert credit_split.ready and credit_split.applied
    assert key_split.ready and key_split.applied
    credit_rows = database.typed[CREDIT_BALANCE_TABLE]
    key_rows = database.typed[KEY_LIMIT_TABLE]
    assert [credit_rows[(key.workspace_id, shard)]["reserved"] for shard in range(4)] == [
        1_000,
        0,
        0,
        0,
    ]
    assert [key_rows[(key.hash, shard)]["reserved"] for shard in range(4)] == [
        0,
        0,
        0,
        0,
    ]

    settled = settle_atomic(
        store._database,
        store._param_types,
        reservation_id=reservation_id,
        actual_micro=900,
        settled_usage_type="Credits",
        success=True,
    )

    assert settled["outcome"] == SettleOutcome.SETTLED
    assert sum(row["reserved"] for row in credit_rows.values()) == 0
    assert sum(row["total_usage"] for row in credit_rows.values()) == 900
    assert sum(row["usage"] for row in key_rows.values()) == 900
    assert database.reservations[reservation_id]["settled"] is True


def test_online_capped_key_split_preserves_hold_without_minting_headroom() -> None:
    store, database, key = _seed(key_shards=1)
    key.limit_microdollars = 20_000
    store._write_entity("api_key", key.hash, key)
    row = database.typed[KEY_LIMIT_TABLE][(key.hash, 0)]
    row["limit_micro"] = 20_000
    row["usage"] = 8_000
    authorized = authorize_atomic(
        store._database,
        store._param_types,
        workspace_id=key.workspace_id,
        key_hash=key.hash,
        estimate=2_000,
        has_credit_candidate=True,
        reservation_usage_type="Credits",
        idempotency_scope="online-capped-split",
        idempotency_fingerprint="same-body",
        expires_at="2026-12-01T00:00:00Z",
        build_auth_body=_auth_body,
        key_shard_candidates=(0,),
    )
    assert authorized["outcome"] == AuthorizeOutcome.ACCEPTED

    split = reshard_key_usage(
        store,
        key.hash,
        4,
        apply=True,
        preserve_open_holds=True,
    )

    assert split.ready and split.applied
    rows = [database.typed[KEY_LIMIT_TABLE][(key.hash, shard)] for shard in range(4)]
    assert [current["usage"] for current in rows] == [8_000, 0, 0, 0]
    assert [current["reserved"] for current in rows] == [2_000, 0, 0, 0]
    assert sum(current["limit_micro"] for current in rows) == 20_000
    assert sum(
        current["limit_micro"] - current["usage"] - current["reserved"]
        for current in rows
    ) == 10_000

    settled = settle_atomic(
        store._database,
        store._param_types,
        reservation_id=authorized["reservation_id"],
        actual_micro=1_500,
        settled_usage_type="Credits",
        success=True,
    )
    assert settled["outcome"] == SettleOutcome.SETTLED
    rows = [database.typed[KEY_LIMIT_TABLE][(key.hash, shard)] for shard in range(4)]
    assert sum(current["reserved"] for current in rows) == 0
    assert sum(current["usage"] for current in rows) == 9_500
    assert sum(
        current["limit_micro"] - current["usage"] - current["reserved"]
        for current in rows
    ) == 10_500


def test_online_key_split_keeps_history_and_windows_on_existing_shard() -> None:
    store, database, key = _seed(key_shards=1)
    floors = window_floors(utcnow())
    row = database.typed[KEY_LIMIT_TABLE][(key.hash, 0)]
    row.update(
        usage=101,
        byok_usage=37,
        day_usage=19,
        day_start=floors["daily"],
        week_usage=23,
        week_start=floors["weekly"],
        month_usage=29,
        month_start=floors["monthly"],
    )

    split = reshard_key_usage(
        store,
        key.hash,
        4,
        apply=True,
        preserve_open_holds=True,
    )

    assert split.ready and split.applied
    rows = [database.typed[KEY_LIMIT_TABLE][(key.hash, shard)] for shard in range(4)]
    assert [row["usage"] for row in rows] == [101, 0, 0, 0]
    assert [row["byok_usage"] for row in rows] == [37, 0, 0, 0]
    assert [row["day_usage"] for row in rows] == [19, 0, 0, 0]
    assert [row["week_usage"] for row in rows] == [23, 0, 0, 0]
    assert [row["month_usage"] for row in rows] == [29, 0, 0, 0]


@pytest.mark.parametrize("preserve_open_holds", [True, False])
def test_key_reshard_keeps_a_window_that_turned_after_its_clock_was_read(
    monkeypatch: pytest.MonkeyPatch, preserve_open_holds: bool
) -> None:
    store, database, key = _seed(key_shards=2)
    # A Monday, the first of its month: all three windows turn.
    before = dt.datetime(2026, 5, 31, 23, 59, 59, tzinfo=dt.UTC)
    after = dt.datetime(2026, 6, 1, tzinfo=dt.UTC)
    for shard, start, used in ((0, after, 110), (1, before, 7)):
        floors = window_floors(start)
        database.typed[KEY_LIMIT_TABLE][(key.hash, shard)].update(
            usage=1_000, day_usage=used, day_start=floors["daily"], week_usage=used,
            week_start=floors["weekly"], month_usage=used, month_start=floors["monthly"],
        )
    monkeypatch.setattr("trusted_router.storage_gcp_key_shard_admin.utcnow", lambda: before)

    split = reshard_key_usage(store, key.hash, 4, apply=True, preserve_open_holds=preserve_open_holds)

    assert split.ready and split.applied
    rows = [database.typed[KEY_LIMIT_TABLE][(key.hash, shard)] for shard in range(4)]
    assert sum(row["usage"] for row in rows) == 2_000
    for window in ("day", "week", "month"):
        assert {row[f"{window}_start"] for row in rows} == {after}
        assert sum(row[f"{window}_usage"] for row in rows) == 110


@pytest.mark.parametrize("window", ["day", "week", "month"])
@pytest.mark.parametrize(("ahead", "refused"), [(59, False), (60, True)])
def test_key_reshard_follows_no_window_of_the_future(
    monkeypatch: pytest.MonkeyPatch, window: str, ahead: int, refused: bool
) -> None:
    store, database, key = _seed(key_shards=2)
    now = dt.datetime(2026, 6, 10, 12, tzinfo=dt.UTC)
    floors = dict(zip(("day", "week", "month"), window_floors(now).values(), strict=True))
    for shard in range(2):
        database.typed[KEY_LIMIT_TABLE][(key.hash, shard)].update(
            {f"{name}_{what}": value for name, floor in floors.items()
             for what, value in (("usage", 50), ("start", floor))})
    database.typed[KEY_LIMIT_TABLE][(key.hash, 1)][f"{window}_start"] = now + dt.timedelta(seconds=ahead)
    before = copy.deepcopy(database.typed[KEY_LIMIT_TABLE])
    monkeypatch.setattr("trusted_router.storage_gcp_key_shard_admin.utcnow", lambda: now)

    split = reshard_key_usage(store, key.hash, 4, apply=True, preserve_open_holds=True)

    assert split.applied is not refused
    if refused:
        assert split.reasons == ["a usage window of the key starts in the future; mend its row first"]
        assert database.typed[KEY_LIMIT_TABLE] == before


def test_key_reshard_derives_window_floors_inside_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, database, key = _seed(key_shards=1)
    before_boundary = dt.datetime(2026, 7, 28, 23, 59, tzinfo=dt.UTC)
    after_boundary = dt.datetime(2026, 7, 29, 0, 0, tzinfo=dt.UTC)
    current_floors = window_floors(after_boundary)
    key.limit_daily_microdollars = 19
    store._write_entity("api_key", key.hash, key)
    row = database.typed[KEY_LIMIT_TABLE][(key.hash, 0)]
    row.update(
        day_usage=19,
        day_start=current_floors["daily"],
    )
    transaction_started = False

    def boundary_now() -> dt.datetime:
        return after_boundary if transaction_started else before_boundary

    original_run_in_transaction = store._run_in_transaction

    def run_after_boundary(func: Any, *, attempts: int = 8) -> Any:
        nonlocal transaction_started
        transaction_started = True
        return original_run_in_transaction(func, attempts=attempts)

    monkeypatch.setattr(
        "trusted_router.storage_gcp_key_shard_admin.utcnow",
        boundary_now,
    )
    monkeypatch.setattr(
        "trusted_router.storage_gcp_authorize.utcnow",
        lambda: after_boundary,
    )
    monkeypatch.setattr(store, "_run_in_transaction", run_after_boundary)

    split = reshard_key_usage(store, key.hash, 4, apply=True)

    assert split.ready and split.applied
    rows = [
        database.typed[KEY_LIMIT_TABLE][(key.hash, shard)]
        for shard in range(4)
    ]
    assert sum(current["day_usage"] for current in rows) == 19
    assert all(
        current["day_start"] == current_floors["daily"] for current in rows
    )
    assert (
        check_key_window_limits(
            store._database,
            store._param_types,
            key_hash=key.hash,
            estimate=1,
            window_limits={"daily": 19},
            shard_count=4,
        )
        == "daily"
    )


def test_key_usage_operator_escrows_lifetime_cap_and_refuses_undrained_key() -> None:
    store, database, key = _seed(key_shards=1)
    key.limit_microdollars = 1_000_000
    store._write_entity("api_key", key.hash, key)

    row = database.typed[KEY_LIMIT_TABLE][(key.hash, 0)]
    row["limit_micro"] = 1_000_000
    row["usage"] = 100_000
    capped = reshard_key_usage(store, key.hash, 4, apply=True)
    assert capped.ready and capped.applied
    rows = [database.typed[KEY_LIMIT_TABLE][(key.hash, shard)] for shard in range(4)]
    assert sum(current["limit_micro"] for current in rows) == 1_000_000
    assert sum(
        current["limit_micro"] - current["usage"] - current["reserved"]
        for current in rows
    ) == 900_000

    database.reservations["open-key-request"] = {
        "reservation_id": "open-key-request",
        "workspace_id": key.workspace_id,
        "key_hash": key.hash,
        "settled": False,
    }
    undrained = reshard_key_usage(store, key.hash, 8, apply=True)
    assert not undrained.ready
    assert any("open typed reservations" in reason for reason in undrained.reasons)


def test_key_reshard_ignores_but_reports_retained_stale_legacy_hold() -> None:
    store, _database, key = _seed(key_shards=1)
    store._write_entity(
        "reservation",
        "legacy-stale-key",
        Reservation(
            id="legacy-stale-key",
            workspace_id=key.workspace_id,
            key_hash=key.hash,
            amount_microdollars=1,
            created_at=(
                dt.datetime.now(dt.UTC) - dt.timedelta(days=2)
            ).isoformat(),
        ),
    )

    result = reshard_key_usage(store, key.hash, 4, apply=True)

    assert result.ready and result.applied
    assert result.legacy_open_reservations == 0
    assert result.stale_legacy_reservations_ignored == 1


def test_key_usage_operator_status_is_idempotent_after_split() -> None:
    store, _database, key = _seed(key_shards=1)
    assert reshard_key_usage(store, key.hash, 8, apply=True).applied

    status = inspect_key_usage_reshard(store, key.hash, 8)
    noop = reshard_key_usage(store, key.hash, 8, apply=True)

    assert status.ready
    assert status.current_shard_count == 8
    assert noop.ready
    assert not noop.applied


def test_shard_zero_repair_refuses_sharded_key_usage() -> None:
    store, _database, key = _seed(key_shards=4)

    repair = repair_typed_reserved(store, key.workspace_id, apply=True)

    assert not repair.ready
    assert any("API-key usage is sharded" in reason for reason in repair.reasons)
