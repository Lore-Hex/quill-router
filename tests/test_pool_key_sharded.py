"""Pool key holds and counter shards.

A key with limits on several counter shards is not held, and no reshard
runs while a key's Pool orders are open, so an order's key keeps its one
shard until the order ends. The refund comes back off that shard, as an
ordinary request's unused hold does, through a limit cut or the key's
deletion.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest

from tests.test_key_usage_row_sharding import _auth_body, _seed
from trusted_router.pool_budget import POOL_OPEN_KIND
from trusted_router.storage_gcp_authorize import AuthorizeOutcome, authorize_atomic
from trusted_router.storage_gcp_counters import KEY_LIMIT_TABLE
from trusted_router.storage_gcp_key_shard_admin import reshard_key_usage
from trusted_router.token_auction.ledger import HoldOutcome, StoreAuctionLedger, hold_event_id

BOOK = "0123456789ab"


def _ready(key_shards: int):  # type: ignore[no-untyped-def]
    store, database, key = _seed(key_shards=key_shards)
    workspace = store.get_workspace(key.workspace_id)
    workspace.billing_paused = False
    store._write_entity("workspace", workspace.id, workspace)
    return store, database, key


def _reserve(store, key, estimate: int, scope: str, shard: int) -> dict[str, Any]:  # type: ignore[no-untyped-def]
    return authorize_atomic(
        store._database,
        store._param_types,
        workspace_id=key.workspace_id,
        key_hash=key.hash,
        estimate=estimate,
        has_credit_candidate=True,
        reservation_usage_type="Credits",
        idempotency_scope=scope,
        idempotency_fingerprint="same-body",
        expires_at="2026-12-01T00:00:00Z",
        build_auth_body=_auth_body,
        key_shard_candidates=(shard,),
    )


def _usage(database, key, shards: int) -> list[int]:  # type: ignore[no-untyped-def]
    return [database.typed[KEY_LIMIT_TABLE][(key.hash, s)]["usage"] for s in range(shards)]


def test_a_lifetime_limit_split_over_shards_is_not_held() -> None:
    """A limit set or cut while requests are open can leave one shard's
    share larger than the room the whole key has, so Pool holds a key with
    a lifetime limit only while it has one counter shard: the order is
    refused and nothing moves."""
    store, database, key = _ready(2)
    store.api_keys.update(key.hash, {"limit_microdollars": 1_000})
    before = _usage(database, key, 2)
    assert StoreAuctionLedger(store).hold(
        workspace_id=key.workspace_id, amount_microdollars=100,
        event_id=hold_event_id(BOOK, "ord-split"), pool_key_hash=key.hash,
    ) is HoldOutcome.REFUSED
    assert _usage(database, key, 2) == before
    assert _open_orders(store, key) is None


def test_window_limits_on_a_key_with_several_shards_are_not_held() -> None:
    """Round 10: a key with window limits only on two shards could get a
    lifetime limit while its order is open, and the shares that limit gets
    can leave one shard more room than the key has. So no key with limits on
    several shards is held."""
    store, database, key = _ready(2)
    store.api_keys.update(key.hash, {"limit_daily_microdollars": 5_000})
    before = _usage(database, key, 2)
    assert StoreAuctionLedger(store).hold(
        workspace_id=key.workspace_id, amount_microdollars=300,
        event_id=hold_event_id(BOOK, "ord-windows"), pool_key_hash=key.hash,
    ) is HoldOutcome.REFUSED
    assert _usage(database, key, 2) == before
    assert _open_orders(store, key) is None


def test_after_a_refund_an_ordinary_request_has_exactly_the_room_left() -> None:
    """Round 9's case on a key on one shard: 500 spent, a Pool order of 300
    open, a lifetime limit of 600 set, the order cancelled. The key has 100
    left, and an ordinary request gets that and not a microdollar more."""
    store, database, key = _ready(1)
    store.api_keys.update(key.hash, {"limit_daily_microdollars": 1_000_000})
    database.typed[KEY_LIMIT_TABLE][(key.hash, 0)]["usage"] = 500
    ledger = StoreAuctionLedger(store)
    event = hold_event_id(BOOK, "ord-room")
    assert ledger.hold(
        workspace_id=key.workspace_id, amount_microdollars=300, event_id=event,
        pool_key_hash=key.hash,
    ) is HoldOutcome.ACCEPTED
    store.api_keys.update(key.hash, {"limit_microdollars": 600})
    ledger.settle_key(
        workspace_id=key.workspace_id, key_hash=key.hash, hold_event_id=event,
        hold_microdollars=300, actual_microdollars=0,
    )
    assert _usage(database, key, 1) == [500]
    assert _reserve(store, key, 101, "past-the-limit", 0)["outcome"] != AuthorizeOutcome.ACCEPTED
    assert _reserve(store, key, 100, "the-room-left", 0)["outcome"] == AuthorizeOutcome.ACCEPTED


def _open_orders(store, key) -> Any:  # type: ignore[no-untyped-def]
    return store._read_entity(POOL_OPEN_KIND, key.hash, dict)


def test_no_reshard_runs_while_pool_orders_are_open() -> None:
    """An open order's usage is booked to the key's one shard and its close
    takes the refund back off it. Spreading usage over new shards would mix
    it with other usage, and even a split that keeps every row's usage where
    it is would give the key shares a limit cut can leave larger than its
    room (round 10: a 1_300 limit, 300 held, split, 500 spent on the new
    shard, cut to 600). So both wait until the key's Pool orders end."""
    store, database, key = _ready(1)
    store.api_keys.update(key.hash, {"limit_microdollars": 1_300})
    ledger = StoreAuctionLedger(store)
    event = hold_event_id(BOOK, "ord-reshard")
    assert ledger.hold(
        workspace_id=key.workspace_id, amount_microdollars=300, event_id=event,
        pool_key_hash=key.hash,
    ) is HoldOutcome.ACCEPTED
    assert _open_orders(store, key) == {"open": 1}

    for preserve in (False, True):
        waiting = reshard_key_usage(store, key.hash, 2, apply=True, preserve_open_holds=preserve)
        assert not waiting.ready and not waiting.applied
        assert "Pool orders booked to this key are still open; reshard after they end" in waiting.reasons
    assert store.api_keys.get_by_hash(key.hash).usage_shard_count == 1

    ledger.settle_key(
        workspace_id=key.workspace_id, key_hash=key.hash, hold_event_id=event,
        hold_microdollars=300, actual_microdollars=100,
    )
    assert _usage(database, key, 1) == [100]
    assert _open_orders(store, key) is None
    assert reshard_key_usage(store, key.hash, 2, apply=True, preserve_open_holds=True).applied


def test_the_open_order_count_follows_each_order_once() -> None:
    """Two orders open: closing one, even twice, leaves the other counted
    and the spreading reshard waiting; closing the other at its full cost
    (nothing to refund) ends the count."""
    store, _database, key = _ready(1)
    store.api_keys.update(key.hash, {"limit_microdollars": 10_000})
    ledger = StoreAuctionLedger(store)
    first, second = hold_event_id(BOOK, "ord-a"), hold_event_id(BOOK, "ord-b")
    for event, amount in ((first, 800), (second, 500)):
        assert ledger.hold(
            workspace_id=key.workspace_id, amount_microdollars=amount, event_id=event,
            pool_key_hash=key.hash,
        ) is HoldOutcome.ACCEPTED
    assert _open_orders(store, key) == {"open": 2}
    for _ in range(2):
        ledger.settle_key(
            workspace_id=key.workspace_id, key_hash=key.hash, hold_event_id=first,
            hold_microdollars=800, actual_microdollars=100,
        )
    assert _open_orders(store, key) == {"open": 1}
    waiting = reshard_key_usage(store, key.hash, 2, apply=True)
    assert not waiting.applied
    assert any("Pool orders booked to this key are still open" in r for r in waiting.reasons)
    ledger.settle_key(
        workspace_id=key.workspace_id, key_hash=key.hash, hold_event_id=second,
        hold_microdollars=500, actual_microdollars=500,
    )
    assert _open_orders(store, key) is None
    assert reshard_key_usage(store, key.hash, 2, apply=True).applied


def test_a_pool_order_booked_after_the_reshard_check_stops_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """The reshard reads the open orders again in its own transaction: an
    order booked after the first check (round 8's two-order case starts so)
    stops it."""
    from trusted_router import storage_gcp_key_shard_admin as admin

    store, _database, key = _ready(1)
    store.api_keys.update(key.hash, {"limit_microdollars": 1_000})
    checked = admin.inspect_key_usage_reshard(store, key.hash, 2, preserve_open_holds=True)
    assert checked.ready
    # A fresh copy each time: a refusal appends its reason to the result.
    monkeypatch.setattr(admin, "inspect_key_usage_reshard", lambda *_a, **_k: copy.deepcopy(checked))
    assert StoreAuctionLedger(store).hold(
        workspace_id=key.workspace_id, amount_microdollars=600,
        event_id=hold_event_id(BOOK, "ord-late"), pool_key_hash=key.hash,
    ) is HoldOutcome.ACCEPTED
    for preserve in (False, True):
        late = admin.reshard_key_usage(store, key.hash, 2, apply=True, preserve_open_holds=preserve)
        assert not late.applied
        assert late.reasons[-1].startswith("Pool orders booked to this key are still open")
    assert store.api_keys.get_by_hash(key.hash).usage_shard_count == 1


def test_a_deleted_keys_kept_rows_still_get_the_refund() -> None:
    store, database, key = _ready(1)
    store.api_keys.update(key.hash, {"limit_microdollars": 1_000})
    ledger = StoreAuctionLedger(store)
    event = hold_event_id(BOOK, "ord-deleted")
    assert ledger.hold(
        workspace_id=key.workspace_id, amount_microdollars=500, event_id=event,
        pool_key_hash=key.hash,
    ) is HoldOutcome.ACCEPTED
    assert store.api_keys.delete(key.hash)
    ledger.settle_key(
        workspace_id=key.workspace_id, key_hash=key.hash, hold_event_id=event,
        hold_microdollars=500, actual_microdollars=100,
    )
    row = database.typed[KEY_LIMIT_TABLE][(key.hash, 0)]
    assert row["usage"] == 100 and row["day_usage"] == 100
