"""Pool orders against an API key's spend limits.

A Pool order takes its money up front: the ledger worker debits the buyer's
workspace by the most the order could cost (its hold) and credits back what is
left when the order ends. When the key that placed the order has a spend limit,
the same guarded debit also holds the order against the key, in the same
transaction as the wallet marker, so the key side exists exactly when the
money moved.

An order is one purchase, not a new reservation for each grant:

* The lifetime limit is escrowed across the key's counter shards like any
  other hold. The marker remembers which shards own which part; neither a
  limit edit nor another order changes that.
* A strict-budget key counts every outstanding reservation against each UTC
  window, across rollovers, and books the order's actual cost into the
  windows current when it closes.
* An ordinary key's windows see only usage, so the order prepays them at
  entry (otherwise ordinary requests could spend the same window again) and
  returns the unused part to the *same* periods when it closes. A new period
  never gets credit for an earlier period's unused hold.

Nothing here may keep money from moving. A refusal refuses the order with no
debit; a damaged counter at close is logged and skipped, because the buyer's
unused hold is returned by the same release.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from trusted_router import spend_windows
from trusted_router.scopes import SCOPE_INFERENCE, batch_only
from trusted_router.spend_windows import (
    KeyWindowLimitDecision,
    decide_key_window_limits,
    enforced_window_limits,
    window_floors,
)
from trusted_router.storage_gcp_counters import key_usage_shard_count
from trusted_router.storage_models import ApiKey

logger = logging.getLogger(__name__)

WINDOWS = ("daily", "weekly", "monthly")
AUCTION_HOLD_KIND = "auction_hold"


@dataclass
class Counter:
    """A transaction-local copy of one ``tr_key_limit`` shard row."""

    shard: int
    cap: int | None
    usage: int
    byok: int
    reserved: int
    include_byok: bool
    windows: dict[str, tuple[datetime | None, int]]

    @classmethod
    def from_row(cls, row: Any) -> Counter:
        """``shard, limit, usage, byok_usage, reserved, include_byok`` then
        ``start, usage`` for the day, week and month windows."""
        return cls(
            int(row[0]),
            None if row[1] is None else int(row[1]),
            int(row[2] or 0),
            int(row[3] or 0),
            int(row[4] or 0),
            bool(row[5]),
            windows={
                name: (_utc(row[i]), int(row[i + 1] or 0))
                for name, i in zip(WINDOWS, (6, 8, 10), strict=True)
            },
        )

    def current(self, window: str, floor: datetime) -> int:
        start, usage = self.windows[window]
        return usage if start is not None and start >= floor else 0


def _utc(value: Any) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, datetime):
        raise TypeError("window start must be a datetime")
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def clock() -> datetime:
    """The clock every spend window is read by, so tests can move it."""
    return spend_windows.utcnow()


class KeyRefused(Exception):
    """The key cannot hold the order: roll back the debit, remember the refusal."""


def require_pool_hold(kind: str, remember_refusal: bool, key_hash: str) -> None:
    """A key hold rides only on a remembered Pool hold debit."""
    if kind != AUCTION_HOLD_KIND or not remember_refusal or not key_hash:
        raise ValueError("Pool key holds require a remembered auction debit")


def _usable(key: ApiKey | None, workspace_id: str, key_hash: str) -> bool:
    from trusted_router.auth import is_api_key_expired

    return not (
        key is None or key.hash != key_hash or key.workspace_id != workspace_id
        or key.disabled or is_api_key_expired(key.expires_at)
        or bool(key.app_id) or bool(key.federated_home) or batch_only(key)
        or bool(key.scopes and SCOPE_INFERENCE not in key.scopes)
    )


def has_limit(key: ApiKey) -> bool:
    """Whether a Pool order must be held against this key's counters."""
    return key.limit_microdollars is not None or bool(enforced_window_limits(key))


def counters_needed(key: ApiKey | None, workspace_id: str, key_hash: str) -> int:
    """How many counter rows ``reserve`` needs: 0 when it decides without them.

    A key without an enforced limit keeps today's behaviour: its counters are
    not read or written, so ordinary keys do not contend with Pool holds.
    """
    if not _usable(key, workspace_id, key_hash):
        return 0
    assert key is not None
    if not has_limit(key):
        return 0
    try:
        return key_usage_shard_count(key)
    except ValueError:
        return 0


def reserve(
    key: ApiKey | None, rows: list[Counter], workspace_id: str, key_hash: str,
    amount: int, now: datetime,
) -> dict[str, Any] | None:
    """Plan the key side of a hold on transaction-local copies of its rows.

    ``rows`` are the first ``counters_needed`` shards. Returns the budget to
    remember with the debit, or None to refuse the order. The caller writes
    the changed rows only if the wallet debit also wins. A budget with no
    parts means the key had no enforced limit: nothing was held against it.
    """
    if not _usable(key, workspace_id, key_hash):
        return None
    assert key is not None
    if not has_limit(key):
        return {"key": key_hash, "parts": [], "strict": False, "at": now.isoformat()}
    shard_count = counters_needed(key, workspace_id, key_hash)
    limit = key.limit_microdollars
    if (
        not shard_count
        or [r.shard for r in rows] != list(range(shard_count))
        or any(r.include_byok != key.include_byok_in_limit for r in rows)
        or any((r.cap is None) != (limit is None) for r in rows)
        or (limit is not None and sum(r.cap or 0 for r in rows) != limit)
    ):
        # Refusing moves no money; holding against counters that do not
        # match the key's limits could let it overspend.
        logger.error(
            "pool_budget.counters_mismatch key_hash=%s shards=%d rows=%d",
            key_hash, shard_count, len(rows),
        )
        return None
    floors = window_floors(now)
    outstanding = sum(r.reserved for r in rows) if key.budget_strict else 0
    for window, cap in enforced_window_limits(key).items():
        used = sum(r.current(window, floors[window]) for r in rows)
        if used + outstanding + amount > cap:
            return None
    # Lifetime headroom is escrowed across shards. Remember which counters
    # own this hold; neither cap edits nor another order may change that.
    remaining = amount
    parts = []
    for row in rows:
        available = remaining
        if row.cap is not None:
            available = row.cap - row.usage - row.reserved - (row.byok if row.include_byok else 0)
        part = min(remaining, max(0, available))
        parts.append(part)
        remaining -= part
    if remaining:
        return None
    for row, part in zip(rows, parts, strict=True):
        row.reserved += part
        if part and not key.budget_strict:
            for name, floor in floors.items():
                row.windows[name] = (floor, row.current(name, floor) + part)
    return {"key": key_hash, "parts": parts, "strict": bool(key.budget_strict), "at": now.isoformat()}


def pending(
    marker: dict[str, Any] | None, workspace_id: str, key_hash: str, amount: int, actual: int,
) -> dict[str, Any] | None:
    """The remembered budget still to close, or None when it already closed.

    Raises ValueError when the marker does not record an accepted key hold
    for this order: the worker asks only for orders whose hold carried one.
    """
    if not marker or marker.get("workspace_id") != workspace_id or marker.get("outcome") == "refused":
        raise ValueError("no matching accepted Pool hold")
    budget = marker.get("pool_budget")
    if (
        not isinstance(budget, dict) or budget.get("key") != key_hash
        or not isinstance(budget.get("parts"), list)
        or not 0 <= actual <= amount
        or (budget["parts"] and sum(budget["parts"]) != amount)
        or any(not isinstance(part, int) or part < 0 for part in budget["parts"])
    ):
        raise ValueError("Pool key hold mismatch")
    if "actual" in budget:
        if budget["actual"] != actual:
            raise ValueError("conflicting Pool key settlement")
        return None
    return budget


def settle(rows: list[Counter], budget: dict[str, Any], actual: int, now: datetime) -> set[int]:
    """Turn the remembered hold into spend once, a zero refund included.

    Returns the shards it changed. A shard whose row is gone or holds less
    than its part is logged and skipped: the order's money still has to move.
    """
    opened = window_floors(datetime.fromisoformat(budget["at"]).astimezone(UTC))
    floors = window_floors(now)
    by_shard = {row.shard: row for row in rows}
    changed: set[int] = set()
    remaining = actual
    for shard, part in enumerate(budget["parts"]):
        if not part:
            continue
        cost = min(remaining, part)
        remaining -= cost
        row = by_shard.get(shard)
        if row is None or row.reserved < part:
            logger.error(
                "pool_budget.reservation_missing key_hash=%s shard=%d part=%d",
                budget.get("key"), shard, part,
            )
            continue
        row.reserved -= part
        row.usage += cost
        for name, floor in floors.items():
            if budget["strict"]:
                row.windows[name] = (floor, row.current(name, floor) + cost)
            elif opened[name] == floor:
                row.windows[name] = (floor, max(0, row.current(name, floor) - (part - cost)))
        changed.add(shard)
    return changed


def room_refusal(
    key: ApiKey, usage: dict[str, Any] | None, amount: int, now: datetime,
) -> tuple[str, int, KeyWindowLimitDecision | None] | None:
    """Why ``amount`` would not fit the key's limits now, for a clear answer.

    Returns ``("lifetime", room, None)`` or ``(window, room, decision)``, or
    None when it fits (or the counters cannot be read: the hold decides).
    The guarded debit is authoritative; this only explains a refusal before
    the order is placed.
    """
    if usage is None:
        return None
    reserved = int(usage.get("reserved") or 0)
    windows = enforced_window_limits(key)
    if windows:
        outstanding = reserved if key.budget_strict else 0
        used = {w: int(usage["windows"].get(w) or 0) + outstanding for w in windows}
        decision = decide_key_window_limits(windows, used, amount, now=now)
        if decision is not None and not decision.allowed:
            return decision.window, max(0, windows[decision.window] - used[decision.window]), decision
    if key.limit_microdollars is not None:
        spent = int(usage.get("usage") or 0)
        if key.include_byok_in_limit:
            spent += int(usage.get("byok_usage") or 0)
        room = key.limit_microdollars - spent - reserved
        if amount > room:
            return "lifetime", max(0, room), None
    return None
