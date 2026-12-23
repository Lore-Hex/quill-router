"""Pool key holds and counter shards.

A key whose lifetime limit is split over several shards is not held. The
refund at an order's end comes back off the shards the order was booked to,
as an ordinary request's unused hold does, whatever happened to the shards
while the order was open: a limit cut, a reshard that added shards, or the
key's deletion. A reshard that would spread the order's usage over the
shards anew waits until the order has ended.
"""

from __future__ import annotations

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


def test_window_limits_alone_are_held_on_a_key_with_several_shards() -> None:
    """Window limits are checked over every shard, so a key with only those
    is held whatever its shard count: on its first shard, refunded there."""
    store, database, key = _ready(2)
    store.api_keys.update(key.hash, {"limit_daily_microdollars": 5_000})
    before = _usage(database, key, 2)
    ledger = StoreAuctionLedger(store)
    event = hold_event_id(BOOK, "ord-windows")
    assert ledger.hold(
        workspace_id=key.workspace_id, amount_microdollars=1_000, event_id=event,
        pool_key_hash=key.hash,
    ) is HoldOutcome.ACCEPTED
    assert _usage(database, key, 2) == [before[0] + 1_000, before[1]]
    ledger.settle_key(
        workspace_id=key.workspace_id, key_hash=key.hash, hold_event_id=event,
        hold_microdollars=1_000, actual_microdollars=200,
    )
    assert _usage(database, key, 2) == [before[0] + 200, before[1]]
    assert database.typed[KEY_LIMIT_TABLE][(key.hash, 0)]["day_usage"] == 200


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


def test_a_reshard_that_spreads_usage_waits_for_open_pool_orders() -> None:
    """An open order's usage is booked to particular shards and its close
    takes the refund back off them. A reshard that spreads usage over the
    shards anew would mix it with other usage, so it waits until the key's
    Pool orders have ended; one that only adds shards may run."""
    store, database, key = _ready(1)
    store.api_keys.update(key.hash, {"limit_microdollars": 1_000})
    ledger = StoreAuctionLedger(store)
    event = hold_event_id(BOOK, "ord-reshard")
    assert ledger.hold(
        workspace_id=key.workspace_id, amount_microdollars=800, event_id=event,
        pool_key_hash=key.hash,
    ) is HoldOutcome.ACCEPTED
    assert _open_orders(store, key) == {"open": 1}

    spread = reshard_key_usage(store, key.hash, 4, apply=True)
    assert not spread.ready and not spread.applied
    assert any("Pool orders booked to this key are still open" in r for r in spread.reasons)
    added = reshard_key_usage(store, key.hash, 4, apply=True, preserve_open_holds=True)
    assert added.ready and added.applied
    rows = [database.typed[KEY_LIMIT_TABLE][(key.hash, s)] for s in range(4)]
    assert [row["usage"] for row in rows] == [800, 0, 0, 0]  # kept where it was booked

    ledger.settle_key(
        workspace_id=key.workspace_id, key_hash=key.hash, hold_event_id=event,
        hold_microdollars=800, actual_microdollars=100,
    )
    rows = [database.typed[KEY_LIMIT_TABLE][(key.hash, s)] for s in range(4)]
    assert [row["usage"] for row in rows] == [100, 0, 0, 0]
    assert rows[0]["day_usage"] == 100 and rows[0]["month_usage"] == 100
    headroom = sum(max(0, row["limit_micro"] - row["usage"] - row["reserved"]) for row in rows)
    assert headroom == 900
    assert _open_orders(store, key) is None
    assert reshard_key_usage(store, key.hash, 2, apply=True).applied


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
    checked = admin.inspect_key_usage_reshard(store, key.hash, 2)
    assert checked.ready
    monkeypatch.setattr(admin, "inspect_key_usage_reshard", lambda *_a, **_k: checked)
    assert StoreAuctionLedger(store).hold(
        workspace_id=key.workspace_id, amount_microdollars=600,
        event_id=hold_event_id(BOOK, "ord-late"), pool_key_hash=key.hash,
    ) is HoldOutcome.ACCEPTED
    late = admin.reshard_key_usage(store, key.hash, 2, apply=True)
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


def test_a_key_resharded_then_deleted_still_gets_its_whole_refund() -> None:
    store, database, key = _ready(1)
    store.api_keys.update(key.hash, {"limit_microdollars": 1_000})
    ledger = StoreAuctionLedger(store)
    event = hold_event_id(BOOK, "ord-reshard-deleted")
    assert ledger.hold(
        workspace_id=key.workspace_id, amount_microdollars=800, event_id=event,
        pool_key_hash=key.hash,
    ) is HoldOutcome.ACCEPTED
    split = reshard_key_usage(store, key.hash, 4, apply=True, preserve_open_holds=True)
    assert split.ready and split.applied
    assert store.api_keys.delete(key.hash)
    ledger.settle_key(
        workspace_id=key.workspace_id, key_hash=key.hash, hold_event_id=event,
        hold_microdollars=800, actual_microdollars=100,
    )
    rows = [database.typed[KEY_LIMIT_TABLE][(key.hash, s)] for s in range(4)]
    assert sum(row["usage"] for row in rows) == 100
    assert sum(row["month_usage"] for row in rows) == 100
