"""Authoritative workspace balance reads.

Production money lives only in ``tr_credit_balance``. The JSON ``credit`` row is
metadata-only and must never be used as a monetary fallback. The in-memory test
store has its own single balance book, exposed through ``credit_money_snapshot``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, TypedDict

from trusted_router.money import microdollars_to_decimal
from trusted_router.storage import STORE, typed_billing_store


class LiveCreditSummary(TypedDict):
    total_credits: int
    total_usage: int
    reserved: int
    available: int


class RemainingCreditSummary(TypedDict):
    remaining_microdollars: int
    remaining: str


def live_credit_summary(
    workspace_id: str,
    *,
    store: Any | None = None,
) -> LiveCreditSummary | None:
    """Return the live money counters for display/API reads.

    Production reads only the typed counter table. The in-memory single-book
    store reads its CreditMoney snapshot. Non-money JSON metadata remains the
    caller's responsibility.
    """
    active_store = STORE if store is None else store
    typed_store = typed_billing_store(active_store)
    # Postgres owns the same typed balance table but does not implement the
    # Spanner-only TypedBillingStore authorization capability. Accept its
    # narrow snapshot reader without treating it as that broader capability.
    typed_snapshot = (
        typed_store.typed_credit_snapshot
        if typed_store is not None
        else getattr(active_store, "typed_credit_snapshot", None)
    )
    if typed_snapshot is not None:
        typed = typed_snapshot(workspace_id)
        if typed is None:
            return None
        return _summary(int(typed[0]), int(typed[1]), int(typed[2]))

    # InMemoryStore is the deterministic single-book test twin. Production
    # Spanner stores deliberately do not implement this method.
    snapshot_fn = getattr(active_store, "credit_money_snapshot", None)
    if snapshot_fn is not None:
        money = snapshot_fn(workspace_id)
        if money is None:
            return None
        return _summary(int(money[0]), int(money[1]), int(money[2]))
    return None


@dataclass(frozen=True)
class UnbookedSettle:
    """A settle that was answered and may not be booked yet: its reservation
    and the charge its booking will spend."""

    reservation_id: str
    charge: int


def refill_available(
    workspace_id: str,
    *,
    store: Any | None = None,
    unbooked: UnbookedSettle | None = None,
) -> int | None:
    """The balance an auto-refill compares with its threshold.

    Unclamped credits less usage less what is reserved, except that what the
    workspace's open and draining fast-path leases still hold counts as
    unspent, and an ``unbooked`` settle whose reservation is still open
    counts as booked (SpannerStore.typed_refill_available, one snapshot).
    Stores with no leases, the in-memory twin and PostgreSQL, answer the
    plain balance. None when the workspace has no account.
    """
    active_store = STORE if store is None else store
    typed_store = typed_billing_store(active_store)
    reader = getattr(typed_store, "typed_refill_available", None) if typed_store is not None else None
    if reader is not None:
        if unbooked is None:
            value = reader(workspace_id)
        else:
            value = reader(
                workspace_id,
                unbooked_reservation_id=unbooked.reservation_id,
                unbooked_charge=unbooked.charge,
            )
        return None if value is None else int(value)
    summary = live_credit_summary(workspace_id, store=active_store)
    if summary is None:
        return None
    return summary["total_credits"] - summary["total_usage"] - summary["reserved"]


def remaining_credit_summary(
    workspace_id: str,
    *,
    store: Any | None = None,
) -> RemainingCreditSummary | None:
    """Return only the spendable balance fields safe for delegated apps."""
    summary = live_credit_summary(workspace_id, store=store)
    if summary is None:
        return None
    remaining = max(
        0,
        summary["total_credits"] - summary["total_usage"] - summary["reserved"],
    )
    return {
        "remaining_microdollars": remaining,
        "remaining": microdollars_to_decimal(remaining),
    }


def _summary(total_credits: int, total_usage: int, reserved: int) -> LiveCreditSummary:
    return {
        "total_credits": total_credits,
        "total_usage": total_usage,
        "reserved": reserved,
        "available": max(0, total_credits - total_usage - reserved),
    }


# NOTE: the key-usage/remaining display overlay (typed_aware_key over tr_key_limit)
# is the immediate follow-up — it threads Settings into the /v1/keys + console key
# routes, so it lands as its own focused change.
