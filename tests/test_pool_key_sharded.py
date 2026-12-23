"""Pool key holds on a key whose usage is spread over counter shards.

The refund at an order's end comes back off the shards the order was booked
to, as an ordinary request's unused hold does, whatever happened to the
shards while the order was open: a limit cut, a reshard that added
shards, or the key's deletion. A reshard that would spread the order's usage
over the shards anew waits until the order has ended.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest

from tests.test_key_usage_row_sharding import _auth_body, _seed
from trusted_router.pool_budget import POOL_OPEN_KIND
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


@dataclass(frozen=True)
class _Case:
    """A key spread over ``shards`` counter shards whose lifetime limit is cut
    from ``limit`` to ``cut`` while a Pool order of ``order`` and ordinary
    requests (``requests``: shard, hold, charged at the end) are open."""

    shards: int
    limit: int
    cut: int
    order: int
    charged: int  # what the order ends up costing
    requests: tuple[tuple[int, int, int], ...] = ()
    spent: tuple[tuple[int, int], ...] = ()  # (shard, usage)
    byok: tuple[tuple[int, int], ...] = ()  # (shard, BYOK usage)


CASES = {
    # Review rounds 5-7 and round 3 each found a re-split of the limit after
    # the refund that opened more room than this; the refund now does what
    # an ordinary request's settle does, and nothing else.
    "open-request-beside-spent-usage": _Case(
        2, 1_000, 600, 120, 0, requests=((0, 400, 0),), spent=((1, 450),),
    ),
    "three-shards-byok-and-open-request": _Case(
        3, 1_500, 600, 300, 0, requests=((0, 500, 0),), byok=((1, 500),),
    ),
    "requests-charged-differently": _Case(
        2, 1_000, 500, 100, 0, requests=((0, 500, 0), (1, 350, 350)),
    ),
    "byok-over-its-share-order-partly-charged": _Case(2, 1_000, 700, 450, 300, byok=((0, 400),)),
    "spent-shard-beside-the-order": _Case(2, 1_000, 600, 300, 0, spent=((0, 500),)),
}


def _rows(rows: dict[Any, dict[str, Any]], key_hash: str, shards: int) -> list[tuple[int, int]]:
    """Each shard's share of the limit and what counts against it."""
    return [
        (row["limit_micro"], row["usage"] + row["byok_usage"] + row["reserved"])
        for row in (rows[(key_hash, s)] for s in range(shards))
    ]


def _run(case: _Case, *, pool: bool, twin: list[tuple[int, int, int]] | None = None) -> Any:
    """Run ``case`` with the Pool order, or (``pool`` false) with ordinary
    requests in its place: one per shard the order was booked to (``twin``:
    shard, hold, charged). Returns the final rows and, with the Pool order,
    the twin that mirrors it."""
    store, database, key = _ready(case.shards)
    store.api_keys.update(key.hash, {"limit_microdollars": case.limit})
    rows = database.typed[KEY_LIMIT_TABLE]
    for shard, used in case.spent:
        rows[(key.hash, shard)]["usage"] = used
    for shard, used in case.byok:
        rows[(key.hash, shard)]["byok_usage"] = used
    held = [
        (_reserve(store, key, hold, f"request-{i}", shard), charge)
        for i, (shard, hold, charge) in enumerate(case.requests)
    ]
    assert all(r["outcome"] == AuthorizeOutcome.ACCEPTED for r, _ in held)

    event = hold_event_id(BOOK, "ord-twin")
    ledger = StoreAuctionLedger(store)
    before = [rows[(key.hash, s)]["usage"] for s in range(case.shards)]
    if pool:
        assert ledger.hold(
            workspace_id=key.workspace_id, amount_microdollars=case.order, event_id=event,
            pool_key_hash=key.hash,
        ) is HoldOutcome.ACCEPTED
        parts = [rows[(key.hash, s)]["usage"] - before[s] for s in range(case.shards)]
        stand_ins = []
    else:
        assert twin is not None
        stand_ins = [
            (_reserve(store, key, hold, f"twin-{shard}", shard), charge) for shard, hold, charge in twin
        ]
    store.api_keys.update(key.hash, {"limit_microdollars": case.cut})
    after_cut = _rows(rows, key.hash, case.shards)
    mirrored = None
    if pool:
        booked = [rows[(key.hash, s)]["usage"] for s in range(case.shards)]
        ledger.settle_key(
            workspace_id=key.workspace_id, key_hash=key.hash, hold_event_id=event,
            hold_microdollars=case.order, actual_microdollars=case.charged,
        )
        refunded = [booked[s] - rows[(key.hash, s)]["usage"] for s in range(case.shards)]
        assert sum(refunded) == case.order - case.charged
        mirrored = [(s, parts[s], parts[s] - refunded[s]) for s in range(case.shards) if parts[s]]
    for reservation, charge in stand_ins + held:
        _settle(store, reservation, charge)
    return after_cut, _rows(rows, key.hash, case.shards), mirrored


@pytest.mark.parametrize("name", sorted(CASES))
def test_a_pool_order_leaves_the_key_as_ordinary_requests_on_its_shards_would(name: str) -> None:
    """A Pool order is booked to the key's shards as usage and its unused
    part comes back off them, as an ordinary request's unused hold does.
    Through a limit cut while everything is open, the key ends with the same
    shares and the same consumption on every shard, so the same room, as
    when ordinary requests of the same size on the same shards, charged the
    same, stand in for the order. (What a key spread over shards can still
    spend after a limit cut is the same for both: see the design doc.)"""
    case = CASES[name]
    pool_cut, pool_end, twin = _run(case, pool=True)
    assert twin
    ordinary_cut, ordinary_end, _ = _run(case, pool=False, twin=twin)
    assert pool_cut == ordinary_cut
    assert pool_end == ordinary_end
    assert sum(share for share, _ in pool_end) == case.cut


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
