"""Pool key holds on a key whose usage is spread over counter shards.

The refund at an order's end must leave no shard more headroom than the key
as a whole has, whatever happened to the shards while the order was open: a
limit cut, or a reshard that moved the order's usage.
"""

from __future__ import annotations

from typing import Any

import pytest

from tests.test_key_usage_row_sharding import _auth_body, _seed
from trusted_router.storage_gcp_authorize import AuthorizeOutcome, authorize_atomic, settle_atomic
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


def _authorize(store, key, estimate: int, scope: str) -> str:  # type: ignore[no-untyped-def]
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
        key_shard_candidates=(0, 1),
    )["outcome"]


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


def _settle(store, reservation: dict[str, Any], actual: int) -> None:  # type: ignore[no-untyped-def]
    assert reservation["outcome"] == AuthorizeOutcome.ACCEPTED
    settled = settle_atomic(
        store._database, store._param_types, reservation_id=reservation["reservation_id"],
        actual_micro=actual, settled_usage_type="Credits", success=True,
    )
    assert settled["outcome"] == "settled"


def _open_room(rows: dict[Any, dict[str, Any]], key_hash: str, shards: int = 2) -> int:
    return sum(
        max(0, row["limit_micro"] - row["usage"] - row["byok_usage"] - row["reserved"])
        for row in (rows[(key_hash, s)] for s in range(shards))
    )


@pytest.mark.parametrize("middle", ["pool", "ordinary"])
def test_an_open_request_refunded_after_a_cut_opens_only_the_keys_room(middle: str) -> None:
    """A Pool order and ordinary requests of the same size, through the same
    limit cut, leave the same room once everything has ended: the excess the
    cut left on the shard of an open request stays there, so its refund
    opens no more than the key has."""
    store, database, key = _ready(2)
    store.api_keys.update(key.hash, {"limit_microdollars": 1_000})
    rows = database.typed[KEY_LIMIT_TABLE]
    rows[(key.hash, 1)]["usage"] = 450
    big = _reserve(store, key, 400, "big", 0)
    assert big["outcome"] == AuthorizeOutcome.ACCEPTED

    event = hold_event_id(BOOK, "ord-cut-open")
    ledger = StoreAuctionLedger(store)
    if middle == "pool":
        assert ledger.hold(
            workspace_id=key.workspace_id, amount_microdollars=120, event_id=event,
            pool_key_hash=key.hash,
        ) is HoldOutcome.ACCEPTED
        small = []
    else:
        small = [_reserve(store, key, 100, "small-0", 0), _reserve(store, key, 20, "small-1", 1)]
    assert sum(rows[(key.hash, s)]["usage"] + rows[(key.hash, s)]["reserved"] for s in (0, 1)) == 970

    store.api_keys.update(key.hash, {"limit_microdollars": 600})
    if middle == "pool":
        ledger.settle_key(
            workspace_id=key.workspace_id, key_hash=key.hash, hold_event_id=event,
            hold_microdollars=120, actual_microdollars=0,
        )
    for reservation in small:
        _settle(store, reservation, 0)
    _settle(store, big, 0)

    # 450 is spent against 600: 150 is all the key may still spend.
    assert sum(rows[(key.hash, s)]["usage"] for s in (0, 1)) == 450
    assert sum(rows[(key.hash, s)]["limit_micro"] for s in (0, 1)) == 600
    assert _open_room(rows, key.hash) == 150
    for shard in (0, 1):
        assert _reserve(store, key, 151, f"after-{shard}", shard)["outcome"] == (
            AuthorizeOutcome.KEY_LIMIT_EXCEEDED
        )


@pytest.mark.parametrize("pool_order", [True, False])
def test_room_given_after_a_cut_goes_to_the_open_request_not_to_spent_usage(pool_order: bool) -> None:
    """Three shards, a limit cut below what is spent and held: BYOK usage on
    one, an open request on another, a Pool order on the third. Once the
    order and the request have ended unfilled, the key has just the room its
    limit leaves beyond the BYOK usage, as it has with no Pool order at all."""
    store, database, key = _ready(3)
    store.api_keys.update(key.hash, {"limit_microdollars": 1_500})
    rows = database.typed[KEY_LIMIT_TABLE]
    rows[(key.hash, 1)]["byok_usage"] = 500
    request = _reserve(store, key, 500, "request", 0)
    assert request["outcome"] == AuthorizeOutcome.ACCEPTED
    event = hold_event_id(BOOK, "ord-three")
    ledger = StoreAuctionLedger(store)
    if pool_order:
        assert ledger.hold(
            workspace_id=key.workspace_id, amount_microdollars=300, event_id=event,
            pool_key_hash=key.hash,
        ) is HoldOutcome.ACCEPTED
        assert rows[(key.hash, 2)]["usage"] == 300

    store.api_keys.update(key.hash, {"limit_microdollars": 600})
    if pool_order:
        ledger.settle_key(
            workspace_id=key.workspace_id, key_hash=key.hash, hold_event_id=event,
            hold_microdollars=300, actual_microdollars=0,
        )
        assert _open_room(rows, key.hash, 3) == 0  # 1,000 consumed against 600
    _settle(store, request, 0)

    # 500 of BYOK usage against 600: 100 is all the key may still spend.
    assert sum(rows[(key.hash, s)]["limit_micro"] for s in range(3)) == 600
    assert _open_room(rows, key.hash, 3) == 100
    for shard in range(3):
        assert _reserve(store, key, 101, f"after-{shard}", shard)["outcome"] == (
            AuthorizeOutcome.KEY_LIMIT_EXCEEDED
        )


def test_a_refund_after_a_limit_cut_gives_no_shard_extra_room() -> None:
    store, database, key = _ready(2)
    store.api_keys.update(key.hash, {"limit_microdollars": 1_000})
    rows = database.typed[KEY_LIMIT_TABLE]
    assert [rows[(key.hash, s)]["limit_micro"] for s in (0, 1)] == [500, 500]
    rows[(key.hash, 0)]["usage"] = 500  # shard 0 spent its share

    ledger = StoreAuctionLedger(store)
    event = hold_event_id(BOOK, "ord-cut")
    assert ledger.hold(
        workspace_id=key.workspace_id, amount_microdollars=300, event_id=event,
        pool_key_hash=key.hash,
    ) is HoldOutcome.ACCEPTED
    assert [rows[(key.hash, s)]["usage"] for s in (0, 1)] == [500, 300]

    # The owner cuts the limit to 600 while the order is open, then the order
    # ends unfilled: 500 is spent, so 100 is all the key may still spend.
    store.api_keys.update(key.hash, {"limit_microdollars": 600})
    ledger.settle_key(
        workspace_id=key.workspace_id, key_hash=key.hash, hold_event_id=event,
        hold_microdollars=300, actual_microdollars=0,
    )
    assert sum(rows[(key.hash, s)]["usage"] for s in (0, 1)) == 500
    assert all(rows[(key.hash, s)]["reserved"] == 0 for s in (0, 1))
    assert _authorize(store, key, 101, "after-cut-over") == AuthorizeOutcome.KEY_LIMIT_EXCEEDED
    assert _authorize(store, key, 100, "after-cut-fits") == AuthorizeOutcome.ACCEPTED


def test_a_refund_after_a_reshard_comes_back_off_every_shard() -> None:
    store, database, key = _ready(1)
    store.api_keys.update(key.hash, {"limit_microdollars": 1_000})
    ledger = StoreAuctionLedger(store)
    event = hold_event_id(BOOK, "ord-reshard")
    assert ledger.hold(
        workspace_id=key.workspace_id, amount_microdollars=800, event_id=event,
        pool_key_hash=key.hash,
    ) is HoldOutcome.ACCEPTED

    split = reshard_key_usage(store, key.hash, 4, apply=True)
    assert split.ready and split.applied
    rows = [database.typed[KEY_LIMIT_TABLE][(key.hash, s)] for s in range(4)]
    assert sum(row["usage"] for row in rows) == 800

    ledger.settle_key(
        workspace_id=key.workspace_id, key_hash=key.hash, hold_event_id=event,
        hold_microdollars=800, actual_microdollars=100,
    )
    rows = [database.typed[KEY_LIMIT_TABLE][(key.hash, s)] for s in range(4)]
    assert sum(row["usage"] for row in rows) == 100
    assert sum(row["day_usage"] for row in rows) == 100
    assert sum(row["month_usage"] for row in rows) == 100
    headroom = sum(max(0, row["limit_micro"] - row["usage"] - row["reserved"]) for row in rows)
    assert headroom == 900


def test_a_refund_that_leaves_one_shard_over_its_share_splits_the_limit_again() -> None:
    """Shard 0's excess after the cut is BYOK usage, which no refund takes
    back; the refund that lands on shard 1 must not leave it room the key
    does not have."""
    store, database, key = _ready(2)
    store.api_keys.update(key.hash, {"limit_microdollars": 1_000})
    rows = database.typed[KEY_LIMIT_TABLE]
    rows[(key.hash, 0)]["byok_usage"] = 400
    ledger = StoreAuctionLedger(store)
    event = hold_event_id(BOOK, "ord-byok")
    assert ledger.hold(
        workspace_id=key.workspace_id, amount_microdollars=450, event_id=event,
        pool_key_hash=key.hash,
    ) is HoldOutcome.ACCEPTED

    store.api_keys.update(key.hash, {"limit_microdollars": 700})
    ledger.settle_key(
        workspace_id=key.workspace_id, key_hash=key.hash, hold_event_id=event,
        hold_microdollars=450, actual_microdollars=300,
    )
    shares = [rows[(key.hash, s)]["limit_micro"] for s in (0, 1)]
    consumed = [
        rows[(key.hash, s)]["usage"] + rows[(key.hash, s)]["byok_usage"] + rows[(key.hash, s)]["reserved"]
        for s in (0, 1)
    ]
    assert sum(shares) == 700 and sum(consumed) == 700
    assert all(share - used <= 0 for share, used in zip(shares, consumed, strict=True))
    assert _authorize(store, key, 50, "after-byok") == AuthorizeOutcome.KEY_LIMIT_EXCEEDED

    # The limit is still the key's: raising it gives the room back (split
    # over both shards, as a limit edit does).
    store.api_keys.update(key.hash, {"limit_microdollars": 800})
    assert _authorize(store, key, 50, "after-raise") == AuthorizeOutcome.ACCEPTED


def test_a_deleted_keys_kept_rows_still_get_the_refund() -> None:
    store, database, key = _ready(2)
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
    rows = [database.typed[KEY_LIMIT_TABLE][(key.hash, s)] for s in (0, 1)]
    assert sum(row["usage"] for row in rows) == 100
    assert sum(row["day_usage"] for row in rows) == 100


def test_a_key_resharded_then_deleted_still_gets_its_whole_refund() -> None:
    store, database, key = _ready(1)
    store.api_keys.update(key.hash, {"limit_microdollars": 1_000})
    ledger = StoreAuctionLedger(store)
    event = hold_event_id(BOOK, "ord-reshard-deleted")
    assert ledger.hold(
        workspace_id=key.workspace_id, amount_microdollars=800, event_id=event,
        pool_key_hash=key.hash,
    ) is HoldOutcome.ACCEPTED
    split = reshard_key_usage(store, key.hash, 4, apply=True)
    assert split.ready and split.applied
    assert store.api_keys.delete(key.hash)
    ledger.settle_key(
        workspace_id=key.workspace_id, key_hash=key.hash, hold_event_id=event,
        hold_microdollars=800, actual_microdollars=100,
    )
    rows = [database.typed[KEY_LIMIT_TABLE][(key.hash, s)] for s in range(4)]
    assert sum(row["usage"] for row in rows) == 100
    assert sum(row["month_usage"] for row in rows) == 100
