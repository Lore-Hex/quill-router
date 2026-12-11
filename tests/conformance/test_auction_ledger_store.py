"""Conformance contract for ``StoreAuctionLedger`` against every ``Store`` backend."""

from __future__ import annotations

import pytest

from trusted_router.store_protocol import Store
from trusted_router.token_auction.book import MAX_ORDER_ID_BYTES
from trusted_router.token_auction.ledger import (
    HoldOutcome,
    LedgerError,
    StoreAuctionLedger,
    hold_event_id,
    ledger_event_id,
)
from trusted_router.typed_balance import live_credit_summary


def _available(store: Store, workspace_id: str) -> int:
    summary = live_credit_summary(workspace_id, store=store)
    assert summary is not None
    return int(summary["available"])


def test_store_auction_ledger_hold_accepted_then_repeated_debits_once(
    store: Store,
    workspace_id: str,
    unique: str,
) -> None:
    assert store.credit_workspace_once(workspace_id, 1_000, f"seed-hold-{unique}") is True
    ledger = StoreAuctionLedger(store)
    ev = hold_event_id(unique, f"ord-accept-{unique}")

    first = ledger.hold(workspace_id=workspace_id, amount_microdollars=400, event_id=ev)
    second = ledger.hold(workspace_id=workspace_id, amount_microdollars=400, event_id=ev)

    assert first is HoldOutcome.ACCEPTED
    assert second is HoldOutcome.ACCEPTED
    assert _available(store, workspace_id) == 600
    hold_moves = [m for m in store.list_credit_movements(workspace_id) if m.movement_id == ev]
    assert [(m.movement_id, m.amount_microdollars) for m in hold_moves] == [(ev, -400)]


def test_store_auction_ledger_hold_refused_is_remembered_after_topup(
    store: Store,
    workspace_id: str,
    unique: str,
) -> None:
    assert store.credit_workspace_once(workspace_id, 100, f"seed-short-{unique}") is True
    ledger = StoreAuctionLedger(store)
    ev = hold_event_id(unique, f"ord-refuse-{unique}")

    first = ledger.hold(workspace_id=workspace_id, amount_microdollars=400, event_id=ev)
    assert first is HoldOutcome.REFUSED
    assert _available(store, workspace_id) == 100

    assert store.credit_workspace_once(workspace_id, 1_000, f"topup-{unique}") is True
    assert _available(store, workspace_id) == 1_100

    second = ledger.hold(workspace_id=workspace_id, amount_microdollars=400, event_id=ev)
    assert second is HoldOutcome.REFUSED
    assert _available(store, workspace_id) == 1_100
    assert all(m.movement_id != ev for m in store.list_credit_movements(workspace_id))


def test_store_auction_ledger_hold_for_missing_account_is_refused(
    store: Store,
    unique: str,
) -> None:
    ledger = StoreAuctionLedger(store)
    missing_ws = f"ws-missing-hold-{unique}"
    ev = hold_event_id(unique, f"ord-missing-{unique}")

    assert (
        ledger.hold(workspace_id=missing_ws, amount_microdollars=250, event_id=ev)
        is HoldOutcome.REFUSED
    )
    assert (
        ledger.hold(workspace_id=missing_ws, amount_microdollars=250, event_id=ev)
        is HoldOutcome.REFUSED
    )


def test_store_auction_ledger_pay_provider_twice_credits_once(
    store: Store,
    workspace_id: str,
    unique: str,
) -> None:
    ledger = StoreAuctionLedger(store)
    ev = ledger_event_id(unique, f"charge:g-{unique}")

    ledger.pay_provider(workspace_id=workspace_id, amount_microdollars=350, event_id=ev)
    ledger.pay_provider(workspace_id=workspace_id, amount_microdollars=350, event_id=ev)

    assert _available(store, workspace_id) == 350


def test_store_auction_ledger_release_twice_credits_once(
    store: Store,
    workspace_id: str,
    unique: str,
) -> None:
    ledger = StoreAuctionLedger(store)
    ev = ledger_event_id(unique, f"release:ord-{unique}")

    ledger.release(workspace_id=workspace_id, amount_microdollars=275, event_id=ev)
    ledger.release(workspace_id=workspace_id, amount_microdollars=275, event_id=ev)

    assert _available(store, workspace_id) == 275


def test_store_auction_ledger_credits_to_missing_account_raise_ledger_error(
    store: Store,
    unique: str,
) -> None:
    ledger = StoreAuctionLedger(store)
    missing_ws = f"ws-missing-credit-{unique}"

    with pytest.raises(LedgerError) as charge_err:
        ledger.pay_provider(
            workspace_id=missing_ws,
            amount_microdollars=100,
            event_id=ledger_event_id(unique, f"charge:g-missing-{unique}"),
        )
    assert charge_err.value.reason == "missing_credit_account"

    with pytest.raises(LedgerError) as rel_err:
        ledger.release(
            workspace_id=missing_ws,
            amount_microdollars=100,
            event_id=ledger_event_id(unique, f"release:ord-missing-{unique}"),
        )
    assert rel_err.value.reason == "missing_credit_account"


def test_store_auction_ledger_zero_amount_makes_no_store_call(
    store: Store,
    workspace_id: str,
    unique: str,
) -> None:
    calls: list[str] = []

    class SpyStore:
        def debit_workspace_guarded(
            self,
            ws_id: str,
            amount_microdollars: int,
            event_id: str,
            *,
            kind: str,
            remember_refusal: bool = False,
        ) -> str:
            calls.append(f"debit:{ws_id}:{event_id}")
            return store.debit_workspace_guarded(
                ws_id,
                amount_microdollars,
                event_id,
                kind=kind,
                remember_refusal=remember_refusal,
            )

        def credit_workspace_once(
            self,
            ws_id: str,
            amount_microdollars: int,
            event_id: str,
        ) -> bool:
            calls.append(f"credit:{ws_id}:{event_id}")
            return store.credit_workspace_once(ws_id, amount_microdollars, event_id)

    spy_ledger = StoreAuctionLedger(SpyStore())
    direct_ledger = StoreAuctionLedger(store)
    missing_ws = f"ws-missing-zero-{unique}"
    hold_ev = hold_event_id(unique, f"ord-zero-{unique}")
    charge_ev = ledger_event_id(unique, f"charge:g-zero-{unique}")
    rel_ev = ledger_event_id(unique, f"release:ord-zero-{unique}")

    for ledger in (spy_ledger, direct_ledger):
        for target_ws in (workspace_id, missing_ws):
            assert (
                ledger.hold(workspace_id=target_ws, amount_microdollars=0, event_id=hold_ev)
                is HoldOutcome.ACCEPTED
            )
            ledger.pay_provider(workspace_id=target_ws, amount_microdollars=0, event_id=charge_ev)
            ledger.release(workspace_id=target_ws, amount_microdollars=0, event_id=rel_ev)

    assert calls == []
    assert _available(store, workspace_id) == 0
    assert store.list_credit_movements(workspace_id) == []


def test_store_auction_ledger_soft_deleted_workspace_still_receives_credit(
    store: Store,
    workspace_id: str,
    unique: str,
) -> None:
    store.update_workspace(workspace_id, deleted=True)
    assert store.get_workspace(workspace_id) is None
    ledger = StoreAuctionLedger(store)
    ev = ledger_event_id(unique, f"charge:g-del-{unique}")

    ledger.pay_provider(workspace_id=workspace_id, amount_microdollars=225, event_id=ev)
    ledger.pay_provider(workspace_id=workspace_id, amount_microdollars=225, event_id=ev)

    assert _available(store, workspace_id) == 225


def test_store_auction_ledger_max_length_event_ids_round_trip(
    store: Store,
    workspace_id: str,
    unique: str,
) -> None:
    assert store.credit_workspace_once(workspace_id, 1_000, f"seed-maxlen-{unique}") is True
    ledger = StoreAuctionLedger(store)
    max_order_id = f"{unique}-{'o' * (MAX_ORDER_ID_BYTES - len(unique) - 1)}"
    max_grant_id = f"grant-{'9' * 19}-{'9' * 7}-{unique}{'f' * 20}"
    hold_ev = hold_event_id(unique, max_order_id)
    charge_ev = ledger_event_id(unique, f"charge:{max_grant_id}")
    release_ev = ledger_event_id(unique, f"release:{max_order_id}")
    assert (len(hold_ev), len(charge_ev), len(release_ev)) == (154, 94, 157)

    assert (
        ledger.hold(workspace_id=workspace_id, amount_microdollars=400, event_id=hold_ev)
        is HoldOutcome.ACCEPTED
    )
    assert (
        ledger.hold(workspace_id=workspace_id, amount_microdollars=400, event_id=hold_ev)
        is HoldOutcome.ACCEPTED
    )
    ledger.pay_provider(workspace_id=workspace_id, amount_microdollars=150, event_id=charge_ev)
    ledger.pay_provider(workspace_id=workspace_id, amount_microdollars=150, event_id=charge_ev)
    ledger.release(workspace_id=workspace_id, amount_microdollars=250, event_id=release_ev)
    ledger.release(workspace_id=workspace_id, amount_microdollars=250, event_id=release_ev)

    assert _available(store, workspace_id) == 1_000 - 400 + 150 + 250
    hold_moves = [m for m in store.list_credit_movements(workspace_id) if m.movement_id == hold_ev]
    assert [(m.movement_id, m.amount_microdollars) for m in hold_moves] == [(hold_ev, -400)]
