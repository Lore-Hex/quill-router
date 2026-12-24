"""Pool orders booked to the placing key's spend limits, on every backend.

The guarded hold debit books the whole hold as the key's usage in the same
transaction as the money; ``settle_pool_key`` takes the unused part back off
at the order's end. ``reserved`` is never touched: it must keep equalling the
open request holds the typed-counter auditor sums.
"""

from __future__ import annotations

import concurrent.futures
import datetime as dt
import threading
import types
from typing import Any

import pytest

from trusted_router import spend_windows
from trusted_router.pool_budget import POOL_OPEN_KIND
from trusted_router.spend_windows import KeyLimitExceeded, KeyWindowLimitExceeded
from trusted_router.storage_models import ApiKey
from trusted_router.store_protocol import Store
from trusted_router.token_auction.ledger import (
    HoldOutcome,
    LedgerError,
    StoreAuctionLedger,
    hold_event_id,
)
from trusted_router.typed_balance import live_credit_summary


def _available(store: Store, workspace_id: str) -> int:
    summary = live_credit_summary(workspace_id, store=store)
    assert summary is not None
    return int(summary["available"])


def _counters(store: Store, workspace_id: str, key: ApiKey) -> dict[str, Any]:
    row = next(
        row for row in store.list_api_keys_with_usage(workspace_id) if row.api_key.hash == key.hash
    )
    return {
        "usage": row.usage_microdollars,
        "reserved": row.reserved_microdollars,
        "daily": row.windows.get("daily", 0),
        "weekly": row.windows.get("weekly", 0),
        "monthly": row.windows.get("monthly", 0),
    }


def _key(store: Store, workspace_id: str, **limits: Any) -> ApiKey:
    _, key = store.create_api_key(
        workspace_id=workspace_id, creator_user_id=None, name="pool", **limits
    )
    return key


def _funded(store: Store, workspace_id: str, unique: str, amount: int = 10_000) -> None:
    assert store.credit_workspace_once(workspace_id, amount, f"seed-pool-key-{unique}") is True


def _hold(
    store: Store, workspace_id: str, key: ApiKey | str, amount: int, ev: str
) -> HoldOutcome:
    key_hash = key if isinstance(key, str) else key.hash
    return StoreAuctionLedger(store).hold(
        workspace_id=workspace_id, amount_microdollars=amount, event_id=ev, pool_key_hash=key_hash
    )


def _settle(store: Store, workspace_id: str, key: ApiKey, ev: str, hold: int, actual: int) -> None:
    StoreAuctionLedger(store).settle_key(
        workspace_id=workspace_id,
        key_hash=key.hash,
        hold_event_id=ev,
        hold_microdollars=hold,
        actual_microdollars=actual,
    )


def _ordinary(store: Store, workspace_id: str, key: ApiKey, amount: int) -> bool:
    """An ordinary request's key reservation, as the gateway makes it: the
    typed authorization where the store has one, with the key-derived
    arguments the gateway passes (routes/internal/gateway.py), else the
    key-limit reservation. True when admitted, False when the key's limits
    refuse it."""
    if hasattr(store, "authorize_gateway_typed"):
        outcome, auth = store.authorize_gateway_typed(  # type: ignore[attr-defined]
            workspace_id=workspace_id,
            key_hash=key.hash,
            skip_key_limit=key.limit_microdollars is None and not key.budget_strict,
            strict_budget=key.budget_strict,
            strict_budget_alert_only=key.budget_alert_only,
            speculate_key_limit=key.limit_microdollars is not None,
            window_limits=spend_windows.enforced_window_limits(key) or None,
            estimate=amount,
            has_credit_candidate=True,
            reservation_usage_type="Credits",
            model_id="test/model",
            provider="test",
            requested_model_id="test/model",
            candidate_model_ids=["test/model"],
            region="us",
            endpoint_id="test/model@test",
            candidate_endpoint_ids=["test/model@test"],
            idempotency_key=None,
            idempotency_fingerprint=None,
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        outcome = getattr(outcome, "value", outcome)
        if outcome == "accepted":
            assert auth is not None
            return True
        assert outcome in ("key_limit_exceeded", "key_window_limit_exceeded"), outcome
        return False
    try:
        store.reserve_key_limit(key.hash, amount, usage_type="Credits")
    except (KeyLimitExceeded, KeyWindowLimitExceeded):
        return False
    return True


def _open_orders(store: Store, key: ApiKey) -> Any:
    """Spanner's count of the key's open Pool orders (reshards wait on it)."""
    return store._read_entity(POOL_OPEN_KIND, key.hash, dict)  # type: ignore[attr-defined]


class _Clock:
    at = dt.datetime(2030, 3, 5, 23, 0, tzinfo=dt.UTC)  # a Tuesday


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> type[_Clock]:
    """The clock every spend window is read by, set by the test. Every test
    here gets it, so none can see a period end between booking and settling
    (a real UTC midnight would reset the daily window between assertions)."""

    class Fixed(dt.datetime):
        @classmethod
        def now(cls, tz: dt.tzinfo | None = None) -> dt.datetime:  # type: ignore[override]
            return _Clock.at.astimezone(tz)

    _Clock.at = dt.datetime(2030, 3, 5, 23, 0, tzinfo=dt.UTC)
    monkeypatch.setattr(
        spend_windows, "dt", types.SimpleNamespace(**{**vars(dt), "datetime": Fixed})
    )
    return _Clock


def test_lifetime_limit_books_refuses_and_returns_the_unused_part(
    store: Store, workspace_id: str, unique: str
) -> None:
    _funded(store, workspace_id, unique)
    key = _key(store, workspace_id, limit_microdollars=1_000)
    first = hold_event_id(unique, "ord-a")
    second = hold_event_id(unique, "ord-b")

    assert _hold(store, workspace_id, key, 600, first) is HoldOutcome.ACCEPTED
    assert _counters(store, workspace_id, key) == {
        "usage": 600, "reserved": 0, "daily": 600, "weekly": 600, "monthly": 600,
    }
    assert _available(store, workspace_id) == 9_400

    # 600 booked + 600 more would pass the 1,000 limit: refused, no money moves.
    assert _hold(store, workspace_id, key, 600, second) is HoldOutcome.REFUSED
    assert _available(store, workspace_id) == 9_400
    assert _counters(store, workspace_id, key)["usage"] == 600

    _settle(store, workspace_id, key, first, 600, 250)
    after = _counters(store, workspace_id, key)
    assert (after["usage"], after["reserved"], after["daily"]) == (250, 0, 250)

    # The refusal is remembered like a short balance, even now that it fits.
    # (The workspace's money comes back with the order's release, not here.)
    assert _hold(store, workspace_id, key, 600, second) is HoldOutcome.REFUSED
    assert _available(store, workspace_id) == 9_400
    assert _hold(store, workspace_id, key, 751, hold_event_id(unique, "ord-c")) is HoldOutcome.REFUSED
    assert _hold(store, workspace_id, key, 750, hold_event_id(unique, "ord-d")) is HoldOutcome.ACCEPTED
    assert _counters(store, workspace_id, key)["usage"] == 1_000


def test_settle_is_once_and_refuses_a_different_cost(
    store: Store, workspace_id: str, unique: str
) -> None:
    _funded(store, workspace_id, unique)
    key = _key(store, workspace_id, limit_microdollars=1_000)
    ev = hold_event_id(unique, "ord-once")
    assert _hold(store, workspace_id, key, 500, ev) is HoldOutcome.ACCEPTED

    _settle(store, workspace_id, key, ev, 500, 300)
    _settle(store, workspace_id, key, ev, 500, 300)
    after = _counters(store, workspace_id, key)
    assert (after["usage"], after["reserved"]) == (300, 0)

    with pytest.raises(LedgerError) as err:
        _settle(store, workspace_id, key, ev, 500, 100)
    assert err.value.reason == "pool_key_hold_mismatch"
    with pytest.raises(LedgerError) as err:
        _settle(store, workspace_id, key, ev, 400, 300)
    assert err.value.reason == "pool_key_hold_mismatch"
    assert _counters(store, workspace_id, key)["usage"] == 300


def test_settle_without_an_accepted_key_hold_is_refused(
    store: Store, workspace_id: str, unique: str
) -> None:
    _funded(store, workspace_id, unique)
    key = _key(store, workspace_id, limit_microdollars=1_000)
    plain = hold_event_id(unique, "ord-plain")
    assert (
        StoreAuctionLedger(store).hold(
            workspace_id=workspace_id, amount_microdollars=300, event_id=plain
        )
        is HoldOutcome.ACCEPTED
    )
    refused = hold_event_id(unique, "ord-refused")
    assert _hold(store, workspace_id, key, 5_000, refused) is HoldOutcome.REFUSED

    for ev, hold in ((plain, 300), (refused, 5_000), (hold_event_id(unique, "never"), 10)):
        with pytest.raises(LedgerError) as err:
            _settle(store, workspace_id, key, ev, hold, 0)
        assert err.value.reason == "pool_key_hold_mismatch"
    assert _counters(store, workspace_id, key) == {
        "usage": 0, "reserved": 0, "daily": 0, "weekly": 0, "monthly": 0,
    }


def test_window_refund_goes_only_to_the_period_the_order_was_booked_to(
    store: Store, workspace_id: str, unique: str, clock: type[_Clock]
) -> None:
    _funded(store, workspace_id, unique)
    key = _key(store, workspace_id, limit_daily_microdollars=1_000)
    ev = hold_event_id(unique, "ord-day")

    assert _hold(store, workspace_id, key, 800, ev) is HoldOutcome.ACCEPTED
    held = _counters(store, workspace_id, key)
    assert (held["daily"], held["weekly"], held["monthly"]) == (800, 800, 800)
    assert _hold(store, workspace_id, key, 300, hold_event_id(unique, "o2")) is HoldOutcome.REFUSED

    # The next day another order books to the new day before the first one
    # closes. The first order's unused part comes back to its week and month,
    # never to the new day, which keeps exactly its own order.
    clock.at = dt.datetime(2030, 3, 6, 1, 0, tzinfo=dt.UTC)
    new_day = hold_event_id(unique, "ord-new-day")
    assert _hold(store, workspace_id, key, 300, new_day) is HoldOutcome.ACCEPTED
    _settle(store, workspace_id, key, ev, 800, 200)
    assert _counters(store, workspace_id, key) == {
        "usage": 500, "reserved": 0, "daily": 300, "weekly": 500, "monthly": 500,
    }
    _settle(store, workspace_id, key, new_day, 300, 0)
    assert _counters(store, workspace_id, key) == {
        "usage": 200, "reserved": 0, "daily": 0, "weekly": 200, "monthly": 200,
    }


def test_same_day_refund_frees_the_window(
    store: Store, workspace_id: str, unique: str, clock: type[_Clock]
) -> None:
    _funded(store, workspace_id, unique)
    key = _key(store, workspace_id, limit_daily_microdollars=1_000)
    ev = hold_event_id(unique, "ord-same")
    assert _hold(store, workspace_id, key, 800, ev) is HoldOutcome.ACCEPTED
    _settle(store, workspace_id, key, ev, 800, 200)
    assert _counters(store, workspace_id, key) == {
        "usage": 200, "reserved": 0, "daily": 200, "weekly": 200, "monthly": 200,
    }
    assert _hold(store, workspace_id, key, 800, hold_event_id(unique, "o2")) is HoldOutcome.ACCEPTED


def test_an_order_across_a_month_end_keeps_its_cost_in_the_old_periods(
    store: Store, workspace_id: str, unique: str, clock: type[_Clock]
) -> None:
    _funded(store, workspace_id, unique)
    key = _key(
        store, workspace_id, limit_microdollars=5_000, limit_daily_microdollars=1_000,
        limit_weekly_microdollars=1_000, limit_monthly_microdollars=1_000,
    )
    clock.at = dt.datetime(2030, 3, 31, 23, 0, tzinfo=dt.UTC)  # a Sunday, the month's last day
    ev = hold_event_id(unique, "ord-month-end")
    assert _hold(store, workspace_id, key, 900, ev) is HoldOutcome.ACCEPTED

    # Monday the first: every window has turned. The lifetime counter gets
    # the unused part back; the new day, week and month owe nothing.
    clock.at = dt.datetime(2030, 4, 1, 1, 0, tzinfo=dt.UTC)
    _settle(store, workspace_id, key, ev, 900, 100)
    assert _counters(store, workspace_id, key) == {
        "usage": 100, "reserved": 0, "daily": 0, "weekly": 0, "monthly": 0,
    }
    assert _hold(store, workspace_id, key, 1_000, hold_event_id(unique, "o2")) is HoldOutcome.ACCEPTED


def test_strict_key_books_like_any_other(
    store: Store, workspace_id: str, unique: str, clock: type[_Clock]
) -> None:
    _funded(store, workspace_id, unique)
    key = _key(store, workspace_id, limit_daily_microdollars=1_000, budget_strict=True)
    ev = hold_event_id(unique, "ord-strict")

    assert _hold(store, workspace_id, key, 800, ev) is HoldOutcome.ACCEPTED
    assert _counters(store, workspace_id, key) == {
        "usage": 800, "reserved": 0, "daily": 800, "weekly": 800, "monthly": 800,
    }
    assert _hold(store, workspace_id, key, 300, hold_event_id(unique, "o2")) is HoldOutcome.REFUSED

    clock.at = dt.datetime(2030, 3, 6, 1, 0, tzinfo=dt.UTC)
    _settle(store, workspace_id, key, ev, 800, 200)
    assert _counters(store, workspace_id, key) == {
        "usage": 200, "reserved": 0, "daily": 0, "weekly": 200, "monthly": 200,
    }


def test_alert_only_windows_count_the_order_without_refusing_it(
    store: Store, workspace_id: str, unique: str, clock: type[_Clock]
) -> None:
    _funded(store, workspace_id, unique)
    key = _key(store, workspace_id, limit_daily_microdollars=100, budget_alert_only=True)
    ev = hold_event_id(unique, "ord-alert")
    assert _hold(store, workspace_id, key, 5_000, ev) is HoldOutcome.ACCEPTED
    _settle(store, workspace_id, key, ev, 5_000, 4_000)
    assert _counters(store, workspace_id, key) == {
        "usage": 4_000, "reserved": 0, "daily": 4_000, "weekly": 4_000, "monthly": 4_000,
    }

    # Switched to enforcing, the window already holds the order's cost.
    store.update_key(key.hash, {"budget_alert_only": False})
    assert _hold(store, workspace_id, key, 1, hold_event_id(unique, "o2")) is HoldOutcome.REFUSED


def test_key_without_limits_is_untouched(store: Store, workspace_id: str, unique: str) -> None:
    _funded(store, workspace_id, unique)
    key = _key(store, workspace_id)
    ev = hold_event_id(unique, "ord-free")
    assert _hold(store, workspace_id, key, 4_000, ev) is HoldOutcome.ACCEPTED
    assert _available(store, workspace_id) == 6_000
    _settle(store, workspace_id, key, ev, 4_000, 1_000)
    _settle(store, workspace_id, key, ev, 4_000, 1_000)
    assert _counters(store, workspace_id, key) == {
        "usage": 0, "reserved": 0, "daily": 0, "weekly": 0, "monthly": 0,
    }


def test_short_balance_leaves_the_key_untouched(
    store: Store, workspace_id: str, unique: str
) -> None:
    _funded(store, workspace_id, unique, amount=100)
    key = _key(store, workspace_id, limit_microdollars=1_000)
    assert _hold(store, workspace_id, key, 500, hold_event_id(unique, "o")) is HoldOutcome.REFUSED
    assert _counters(store, workspace_id, key) == {
        "usage": 0, "reserved": 0, "daily": 0, "weekly": 0, "monthly": 0,
    }
    assert _available(store, workspace_id) == 100


def test_unusable_keys_are_refused_without_a_debit(
    store: Store, workspace_id: str, user_id: str, unique: str
) -> None:
    _funded(store, workspace_id, unique)
    disabled = _key(store, workspace_id)
    store.update_key(disabled.hash, {"disabled": True})
    other = store.create_workspace(user_id, f"pool-other-{unique}", trial_credit_microdollars=0)
    elsewhere = _key(store, str(other.id))

    for n, key in enumerate((disabled.hash, elsewhere.hash, f"missing-{unique}")):
        ev = hold_event_id(unique, f"ord-bad-{n}")
        assert _hold(store, workspace_id, key, 100, ev) is HoldOutcome.REFUSED
    assert _available(store, workspace_id) == 10_000


def test_settle_after_the_key_is_deleted_still_closes(
    store: Store, workspace_id: str, unique: str
) -> None:
    _funded(store, workspace_id, unique)
    key = _key(store, workspace_id, limit_microdollars=1_000)
    ev = hold_event_id(unique, "ord-deleted")
    assert _hold(store, workspace_id, key, 500, ev) is HoldOutcome.ACCEPTED
    assert store.delete_key(key.hash) is True
    _settle(store, workspace_id, key, ev, 500, 100)
    _settle(store, workspace_id, key, ev, 500, 100)


def test_racing_orders_share_the_key_exactly(store: Store, workspace_id: str, unique: str) -> None:
    """Orders placed at once against one key's room: the key and the wallet
    take exactly the ones that fit, and each order id answers once."""
    _funded(store, workspace_id, unique)
    key = _key(store, workspace_id, limit_microdollars=1_000)
    events = [hold_event_id(unique, f"ord-race-{n}") for n in range(4)]
    calls = events + events  # every order twice, as a retrying worker would
    barrier = threading.Barrier(len(calls))

    def place(ev: str) -> HoldOutcome:
        barrier.wait()
        return _hold(store, workspace_id, key, 400, ev)

    with concurrent.futures.ThreadPoolExecutor(len(calls)) as pool:
        outcomes = list(pool.map(place, calls))
    by_event = {ev: {o for e, o in zip(calls, outcomes, strict=True) if e == ev} for ev in events}
    assert all(len(answers) == 1 for answers in by_event.values())
    accepted = sum(answers == {HoldOutcome.ACCEPTED} for answers in by_event.values())
    assert accepted == 2
    assert _counters(store, workspace_id, key)["usage"] == 800
    assert _available(store, workspace_id) == 10_000 - 800


def test_ordinary_requests_and_pool_orders_racing_share_the_key_exactly(
    store: Store, workspace_id: str, unique: str
) -> None:
    """Ordinary requests and Pool orders admitted at once against one key's
    lifetime room: exactly the ones that fit get in, whichever path they
    take. The requests hold ``reserved``; the orders book usage."""
    _funded(store, workspace_id, unique)
    key = _key(store, workspace_id, limit_microdollars=1_000)
    jobs = [("pool", hold_event_id(unique, f"ord-mix-{n}")) for n in range(3)]
    jobs += [("ordinary", f"req-{n}") for n in range(3)]
    barrier = threading.Barrier(len(jobs))

    def admit(job: tuple[str, str]) -> bool:
        kind, name = job
        barrier.wait()
        if kind == "pool":
            outcome = _hold(store, workspace_id, key, 400, name)
            # Every hold is answered: an UNANSWERED hold (the balance could
            # not be read whole) would make this race prove nothing.
            assert outcome in (HoldOutcome.ACCEPTED, HoldOutcome.REFUSED), outcome
            return outcome is HoldOutcome.ACCEPTED
        return _ordinary(store, workspace_id, key, 400)

    with concurrent.futures.ThreadPoolExecutor(len(jobs)) as pool:
        admitted = list(pool.map(admit, jobs))
    pool_in = sum(ok for (kind, _), ok in zip(jobs, admitted, strict=True) if kind == "pool")
    ordinary_in = sum(ok for (kind, _), ok in zip(jobs, admitted, strict=True) if kind == "ordinary")
    assert pool_in + ordinary_in == 2
    after = _counters(store, workspace_id, key)
    assert (after["usage"], after["reserved"]) == (400 * pool_in, 400 * ordinary_in)
    assert _available(store, workspace_id) == 10_000 - 400 * pool_in - (
        400 * ordinary_in if hasattr(store, "authorize_gateway_typed") else 0
    )


@pytest.mark.parametrize("first", ["ordinary", "pool"])
def test_an_ordinary_request_and_a_pool_order_see_each_other(
    store: Store, workspace_id: str, unique: str, first: str
) -> None:
    """Either order of arrival: an open ordinary request leaves the Pool
    order only the room it has left, and a booked Pool order does the same
    for an ordinary request. 600 and 500 cannot both fit a 1,000 limit;
    600 and 400 can."""
    _funded(store, workspace_id, unique)
    key = _key(store, workspace_id, limit_microdollars=1_000)
    if first == "ordinary":
        assert _ordinary(store, workspace_id, key, 600)
        assert _hold(store, workspace_id, key, 500, hold_event_id(unique, "ord-late")) is HoldOutcome.REFUSED
        assert _hold(store, workspace_id, key, 400, hold_event_id(unique, "ord-fits")) is HoldOutcome.ACCEPTED
    else:
        assert _hold(store, workspace_id, key, 600, hold_event_id(unique, "ord-first")) is HoldOutcome.ACCEPTED
        assert not _ordinary(store, workspace_id, key, 500)
        assert _ordinary(store, workspace_id, key, 400)
    after = _counters(store, workspace_id, key)
    assert after["usage"] + after["reserved"] == 1_000
    assert after["usage"] == (400 if first == "ordinary" else 600)


def test_two_closes_of_one_order_at_once_close_it_once(
    store: Store, workspace_id: str, unique: str
) -> None:
    """Two workers closing the same partly sold order at once: the key keeps
    exactly what it spent, an open request's reservation is untouched, and
    (Spanner) the key's open-order count drops by one."""
    _funded(store, workspace_id, unique)
    key = _key(store, workspace_id, limit_microdollars=10_000)
    assert _ordinary(store, workspace_id, key, 100)
    closing = hold_event_id(unique, "ord-close")
    staying = hold_event_id(unique, "ord-stay")
    assert _hold(store, workspace_id, key, 500, closing) is HoldOutcome.ACCEPTED
    assert _hold(store, workspace_id, key, 200, staying) is HoldOutcome.ACCEPTED
    spanner = hasattr(store, "authorize_gateway_typed")
    if spanner:
        assert _open_orders(store, key) == {"open": 2}
    barrier = threading.Barrier(2)

    def close(_: int) -> None:
        barrier.wait()
        _settle(store, workspace_id, key, closing, 500, 300)

    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        list(pool.map(close, range(2)))
    after = _counters(store, workspace_id, key)
    assert (after["usage"], after["reserved"], after["daily"]) == (300 + 200, 100, 300 + 200)
    if spanner:
        assert _open_orders(store, key) == {"open": 1}


def test_a_relaxed_window_counts_open_requests_only_once_booked(
    store: Store, workspace_id: str, unique: str
) -> None:
    """Pool orders follow the key's window mode, as ordinary requests do. A
    relaxed (default) window counts only booked usage, so an ordinary
    request still open for 700 and a Pool order of 400 both fit a 1,000
    daily limit, and the day can end over it (approximate admission). A
    strict window counts the open request too, and refuses the order."""
    _funded(store, workspace_id, unique)
    # A lifetime limit too, so the ordinary request holds its 700 on the key
    # (a relaxed window alone reserves nothing) and the order must see it.
    relaxed = _key(
        store, workspace_id, limit_microdollars=100_000, limit_daily_microdollars=1_000
    )
    assert _ordinary(store, workspace_id, relaxed, 700)
    assert _counters(store, workspace_id, relaxed)["reserved"] == 700
    assert _hold(store, workspace_id, relaxed, 400, hold_event_id(unique, "ord-relaxed")) is HoldOutcome.ACCEPTED
    after = _counters(store, workspace_id, relaxed)
    assert (after["daily"], after["reserved"]) == (400, 700)
    # The daily limit still holds against what is booked: 600 of it is left.
    assert _hold(store, workspace_id, relaxed, 601, hold_event_id(unique, "ord-over-day")) is HoldOutcome.REFUSED
    assert _hold(store, workspace_id, relaxed, 600, hold_event_id(unique, "ord-day-full")) is HoldOutcome.ACCEPTED

    strict = _key(store, workspace_id, limit_daily_microdollars=1_000, budget_strict=True)
    assert _ordinary(store, workspace_id, strict, 700)
    assert _counters(store, workspace_id, strict)["reserved"] == 700
    assert _hold(store, workspace_id, strict, 400, hold_event_id(unique, "ord-strict")) is HoldOutcome.REFUSED
    assert _hold(store, workspace_id, strict, 300, hold_event_id(unique, "ord-strict-fits")) is HoldOutcome.ACCEPTED
    assert _counters(store, workspace_id, strict)["daily"] == 300


def test_a_refusal_that_loses_to_an_acceptance_answers_accepted(
    store: Store, workspace_id: str, unique: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refused key hold rolls its debit back, then records the refusal in a
    second transaction unless the order has an answer by then. If another
    worker accepted the same order in between, both callers see it accepted,
    and the order is debited and booked once. A store that refuses and
    records in one step (memory) keeps the remembered refusal instead."""
    _funded(store, workspace_id, unique)
    key = _key(store, workspace_id, limit_microdollars=1_000)
    blocker = hold_event_id(unique, "ord-blocker")
    assert _hold(store, workspace_id, key, 800, blocker) is HoldOutcome.ACCEPTED
    event = hold_event_id(unique, "ord-raced")
    remember = getattr(store, "_remember_refusal_tx", None)
    raced: list[HoldOutcome] = []

    def other_worker() -> None:
        _settle(store, workspace_id, key, blocker, 800, 0)
        raced.append(_hold(store, workspace_id, key, 400, event))

    def racing(*args: Any, **kwargs: Any) -> Any:
        if not raced:
            # After the refused debit rolled back, before its refusal is
            # recorded (its transaction has read nothing yet): room comes
            # back and another worker takes the order. On a thread of its
            # own, as another worker is: a Spanner client refuses to start a
            # transaction inside another on the same thread.
            with concurrent.futures.ThreadPoolExecutor(1) as pool:
                pool.submit(other_worker).result()
        return remember(*args, **kwargs)  # type: ignore[misc]

    if remember is not None:
        monkeypatch.setattr(store, "_remember_refusal_tx", racing)
    first = _hold(store, workspace_id, key, 400, event)
    if remember is None:
        assert first is HoldOutcome.REFUSED
        _settle(store, workspace_id, key, blocker, 800, 0)
        assert _hold(store, workspace_id, key, 400, event) is HoldOutcome.REFUSED
        assert _counters(store, workspace_id, key)["usage"] == 0
        assert _available(store, workspace_id) == 10_000 - 800
        return
    assert raced == [HoldOutcome.ACCEPTED] and first is HoldOutcome.ACCEPTED
    assert _hold(store, workspace_id, key, 400, event) is HoldOutcome.ACCEPTED
    assert _counters(store, workspace_id, key)["usage"] == 400
    assert _available(store, workspace_id) == 10_000 - 800 - 400


def _stored_marker(store: Store, event_id: str) -> dict[str, Any]:
    """The hold's marker as the store keeps it."""
    import json

    from trusted_router.storage import InMemoryStore
    from trusted_router.storage_gcp import SpannerStore
    from trusted_router.storage_postgres import PostgresStore

    if isinstance(store, InMemoryStore):
        marker = store._pool_holds[event_id]
    elif isinstance(store, SpannerStore):
        marker = store._read_entity("stripe_event", event_id, dict)
    else:
        assert isinstance(store, PostgresStore)
        with store._pool.connection() as conn:
            row = conn.execute(
                "SELECT body::text FROM tr_entities WHERE kind = %s AND id = %s",
                ("stripe_event", event_id),
            ).fetchone()
        marker = json.loads(row[0])
    assert isinstance(marker, dict) and marker["pool_budget"]["booked"] > 0
    return dict(marker)


def _damage_marker(store: Store, event_id: str, body: Any) -> None:
    """Overwrite the hold's stored marker with ``body``, as each backend stores it."""
    import json

    from trusted_router.storage import InMemoryStore
    from trusted_router.storage_gcp import SpannerStore
    from trusted_router.storage_postgres import PostgresStore

    if isinstance(store, InMemoryStore):
        store._pool_holds[event_id] = body
    elif isinstance(store, SpannerStore):
        store._write_entity("stripe_event", event_id, body)
    else:
        assert isinstance(store, PostgresStore)
        with store._pool.connection() as conn:
            assert conn.execute(
                "UPDATE tr_entities SET body = %s::jsonb WHERE kind = %s AND id = %s",
                (json.dumps(body), "stripe_event", event_id),
            ).rowcount == 1


@pytest.mark.parametrize("damage", ["number", "boolean", "pairs", "json-string"])
def test_a_damaged_marker_is_named_never_coerced(
    store: Store, workspace_id: str, unique: str, damage: str,
) -> None:
    """A stored marker that is not an object fails the close as a mismatch,
    and leaves the key as it was: a number, or the hold's own marker kept as
    a list of its pairs or as a JSON string, either of which a coercion could
    turn back into a marker that passes."""
    import json

    _funded(store, workspace_id, unique)
    key = _key(store, workspace_id, limit_microdollars=1_000)
    event = hold_event_id(unique, "ord-damaged")
    assert _hold(store, workspace_id, key, 400, event) is HoldOutcome.ACCEPTED
    marker = _stored_marker(store, event)
    body = {
        "number": 7,
        "boolean": True,
        "pairs": [[name, value] for name, value in marker.items()],
        "json-string": json.dumps(marker),
    }[damage]
    _damage_marker(store, event, body)
    with pytest.raises(LedgerError) as failed:
        _settle(store, workspace_id, key, event, 400, 0)
    # The worker logs the hold's event id with this reason (key_settle_mismatch).
    assert failed.value.reason == "pool_key_hold_mismatch"
    assert _counters(store, workspace_id, key)["usage"] == 400
