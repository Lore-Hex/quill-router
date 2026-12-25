"""Pool orders against an API key's spend limits.

A Pool order takes its money up front: the ledger worker debits the buyer's
workspace by the most the order could cost (its hold) and credits back what is
left when the order ends. When the key that placed the order has a spend limit,
the same guarded debit charges the key the same way, in the same transaction as
the wallet marker, so the key side exists exactly when the money moved:

* The whole hold is booked as the key's usage at once, into its lifetime
  counter and into the daily, weekly and monthly windows current then, on
  the key's one counter shard (``holdable``: a key on several is not held),
  and the order is refused, with no debit, when the key's lifetime limit or
  an enforced window cannot take it.
* When the order ends, the unused part is taken back off: off the lifetime
  counter, and off each window only while that window is still the period it
  was booked to. A new period never gets credit for an earlier period's
  unused hold, and no window start ever moves back.

Booking usage, not ``reserved``, keeps the typed-counter invariant (``reserved``
equals the open request holds in ``tr_reservation``) that the auditor, its
repair and the reshard check rely on. A key's usage therefore shows an open
order at its full hold until the order ends.

Nothing here may keep money from moving. A refusal refuses the order with no
debit; a counter that cannot take its refund at close is logged and skipped,
because the buyer's unused money is returned by the same release.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from trusted_router import spend_windows
from trusted_router.scopes import SCOPE_INFERENCE, batch_only, low_cost_only
from trusted_router.spend_windows import (
    KeyWindowLimitDecision,
    decide_key_window_limits,
    enforced_window_limits,
    window_floors,
)
from trusted_router.storage_gcp_counters import (
    MAX_KEY_USAGE_SHARDS,
)
from trusted_router.storage_key_patch import has_spend_limit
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

    def consumed(self) -> int:
        """What counts against the shard's share of the lifetime limit."""
        return self.usage + self.reserved + (self.byok if self.include_byok else 0)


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
    """The key cannot take the order: roll back the debit, remember the refusal."""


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
        or low_cost_only(key)
        or bool(key.scopes and SCOPE_INFERENCE not in key.scopes)
    )


def has_limit(key: ApiKey) -> bool:
    """Whether a Pool order is booked to this key's counters: any lifetime or
    window limit, alert-only windows included, so their alerts and a later
    switch to enforcement see the order."""
    return has_spend_limit(key)


def enforces_limit(key: ApiKey) -> bool:
    """Whether some limit of the key can refuse a Pool order."""
    return key.limit_microdollars is not None or bool(enforced_window_limits(key))


def holdable(key: ApiKey) -> bool:
    """Whether a Pool order can be held against the key's limits: only while
    the key has one counter shard.

    On a key with several, a lifetime limit set or cut while requests are
    open can leave one shard's share larger than the room the whole key has,
    for ordinary requests too, and a Pool order, open far longer than a
    request, would widen that gap: even a key with window limits only may
    get a lifetime limit while its order is open. While a key's Pool orders
    are open no reshard runs (``POOL_OPEN_KIND``), so the key keeps its one
    shard, whose share is the whole limit, until they have ended. Until
    ordinary requests check the whole key in that case, Pool holds only keys
    on one shard, the default. A shard count that is not a plain integer is
    refused too.
    """
    count = getattr(key, "usage_shard_count", 1)
    return type(count) is int and count == 1


def counters_needed(key: ApiKey | None, workspace_id: str, key_hash: str) -> int:
    """How many counter rows ``reserve`` needs: 0 when it decides without them.

    A key without any limit keeps today's behaviour: its counters are not read
    or written, so ordinary keys do not contend with Pool holds.
    """
    if not _usable(key, workspace_id, key_hash):
        return 0
    assert key is not None
    if not has_limit(key) or not holdable(key):
        return 0
    return 1


#: How far ahead of this server's clock another's may have started a window
#: period that an order is booked to (``reserve`` never moves a start back).
START_AHEAD = timedelta(hours=1)


def reserve(
    key: ApiKey | None, rows: list[Counter], workspace_id: str, key_hash: str,
    amount: int, now: datetime,
) -> dict[str, Any] | None:
    """Plan the key side of a hold on transaction-local copies of its rows.

    ``rows`` are all ``counters_needed`` shards. Returns the budget to
    remember with the debit, or None to refuse the order; the shards in its
    parts are the rows changed. The caller writes them only if the wallet
    debit also wins. A budget with no parts means the key has no limit:
    nothing was booked to it.
    """
    if not _usable(key, workspace_id, key_hash):
        return None
    assert key is not None
    if not has_limit(key):
        return {"key": key_hash, "parts": [], "booked": 0, "at": now.isoformat()}
    if not holdable(key):
        logger.info("pool_budget.key_limit_sharded key_hash=%s", key_hash)
        return None
    shard_count = counters_needed(key, workspace_id, key_hash)
    limit = key.limit_microdollars
    if (
        not shard_count
        or [r.shard for r in rows] != list(range(shard_count))
        or any(r.include_byok != key.include_byok_in_limit for r in rows)
        or any((r.cap is None) != (limit is None) for r in rows)
        or (limit is not None and sum(r.cap or 0 for r in rows) != limit)
    ):
        # Refusing moves no money; booking to counters that do not match the
        # key's limits could let it overspend.
        logger.error(
            "pool_budget.counters_mismatch key_hash=%s shards=%d rows=%d",
            key_hash, shard_count, len(rows),
        )
        return None
    floors = window_floors(now)
    latest = window_floors(now + START_AHEAD)
    for row in rows:
        for name, (start, _used) in row.windows.items():
            # Booked only into a period the release can recognise (_parts).
            if start is not None and (
                window_floors(start)[name] != start
                or getattr(start, "nanosecond", 0) % 1000  # which no comparison sees
                or start > latest[name]
            ):
                logger.error(
                    "pool_budget.window_start_unexpected key_hash=%s shard=%d window=%s",
                    key_hash, row.shard, name,
                )
                return None
    outstanding = sum(r.reserved for r in rows) if key.budget_strict else 0
    for window, cap in enforced_window_limits(key).items():
        used = sum(r.current(window, floors[window]) for r in rows)
        if used + outstanding + amount > cap:
            return None
    amounts = [0] * len(rows)
    if limit is None:
        amounts[0] = amount  # windows sum over every shard
    else:
        # The whole key first (a shard over its share after a limit cut must
        # not hide behind another's headroom), then each shard's share.
        if sum(r.consumed() for r in rows) + amount > limit:
            return None
        remaining = amount
        for index, row in enumerate(rows):
            amounts[index] = min(remaining, max(0, (row.cap or 0) - row.consumed()))
            remaining -= amounts[index]
        if remaining:
            return None
    parts = []
    for row, part in zip(rows, amounts, strict=True):
        if not part:
            continue
        row.usage += part
        starts = {}
        for name, floor in floors.items():
            start, used = row.windows[name]
            # As a settle books usage: a stale window rolls to its floor; a
            # current one (a faster clock's included) keeps its start.
            row.windows[name] = (
                (floor, part) if start is None or start < floor else (start, used + part)
            )
            starts[name] = row.windows[name][0].isoformat()  # type: ignore[union-attr]
        parts.append({"shard": row.shard, "amount": part, "starts": starts})
    return {
        "key": key_hash, "parts": parts, "booked": amount, "shards": shard_count,
        "at": now.isoformat(),
    }


def _parts(budget: dict[str, Any], amount: int) -> list[tuple[int, int, dict[str, datetime]]]:
    """The remembered parts, checked whole before any arithmetic.

    ``booked`` is what the hold put on the key: the whole hold, or 0 for a
    key without limits, whose budget has no parts and no shard count.
    """
    try:
        booked, raw = budget["booked"], budget["parts"]
        if type(booked) is not int or booked not in (0, amount) or not isinstance(raw, list):
            raise ValueError("bad budget")
        if booked:
            shard_count = budget["shards"]
            if type(shard_count) is not int or not 1 <= shard_count <= MAX_KEY_USAGE_SHARDS:
                raise ValueError("bad shard count")
        elif raw or "shards" in budget:
            raise ValueError("parts without a booking")
        parsed = []
        if raw:
            at = datetime.fromisoformat(budget["at"])
            if at.tzinfo is None:
                raise ValueError("naive booking time")
            earliest, latest = window_floors(at), window_floors(at + START_AHEAD)
        for part in raw:
            shard, held, starts = part["shard"], part["amount"], part["starts"]
            if (
                type(shard) is not int or not 0 <= shard < shard_count
                or type(held) is not int or held <= 0
                or not isinstance(starts, dict) or set(starts) != set(WINDOWS)
            ):
                raise ValueError("bad part")
            when = {name: datetime.fromisoformat(starts[name]) for name in WINDOWS}
            for name, start in when.items():
                # A period the order could have been booked to: the one
                # current when it was booked, or one a server whose clock
                # ran ahead had already started.
                if (
                    start.tzinfo is None
                    or window_floors(start)[name] != start
                    or not earliest[name] <= start <= latest[name]
                ):
                    raise ValueError("bad window start")
            parsed.append((shard, held, {name: start.astimezone(UTC) for name, start in when.items()}))
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise ValueError("Pool key hold mismatch") from exc
    shards = [shard for shard, _held, _starts in parsed]
    if sum(held for _shard, held, _starts in parsed) != booked or len(set(shards)) != len(shards):
        raise ValueError("Pool key hold mismatch")
    return parsed


def pending(
    marker: dict[str, Any] | None, workspace_id: str, key_hash: str, amount: int, actual: int,
) -> dict[str, Any] | None:
    """The remembered budget still to close, or None when it already closed.

    Raises ValueError when the marker does not record an accepted key hold
    for this order: the worker asks only for orders whose hold carried one.
    """
    if not isinstance(marker, dict):
        # A damaged row decodes to whatever JSON it holds.
        raise ValueError("Pool key hold mismatch" if marker else "no matching accepted Pool hold")
    if marker.get("workspace_id") != workspace_id or marker.get("outcome") == "refused":
        raise ValueError("no matching accepted Pool hold")
    budget = marker.get("pool_budget")
    if (
        not isinstance(budget, dict) or budget.get("key") != key_hash
        or not isinstance(budget.get("parts"), list)
        or type(amount) is not int or type(actual) is not int
        or not 0 <= actual <= amount
    ):
        raise ValueError("Pool key hold mismatch")
    _parts(budget, amount)
    if "actual" in budget:
        if type(budget["actual"]) is not int or budget["actual"] != actual:
            raise ValueError("conflicting Pool key settlement")
        return None
    return budget


# The tr_entities kind, keyed by the key's hash, that counts the Pool orders
# booked to a key and not yet closed (``{"open": n}``; absent at zero).
# Spanner keeps it, in the hold's and the close's own transactions, because
# only Spanner can reshard a key: a reshard that spreads usage over the
# shards anew is refused while it exists, so booked usage stays where the
# order's close looks for it.
POOL_OPEN_KIND = "pool_key_open"


def settle_shards(
    key: ApiKey | None, budget: dict[str, Any], amount: int, actual: int,
    *, rows_outlive_key: bool = False,
) -> list[int]:
    """The counter shards ``settle`` needs now: the ones the order was booked
    to, or none when there is nothing to refund.

    Booked usage stays on those shards while the order is open: a reshard
    that would spread it over others is refused until the order has ended
    (``POOL_OPEN_KIND``). A deleted key's rows are gone with it, unless the
    backend keeps them (``rows_outlive_key``, Spanner).
    """
    if not budget["parts"] or actual == amount:
        return []
    if key is None and not rows_outlive_key:
        logger.info("pool_budget.key_gone key_hash=%s", budget.get("key"))
        return []
    return part_shards(budget)


def part_shards(budget: dict[str, Any]) -> list[int]:
    """The shards a budget booked to, in ascending order."""
    return sorted(part["shard"] for part in budget["parts"])


def settle(rows: list[Counter], budget: dict[str, Any], amount: int, actual: int) -> set[int]:
    """Take the unused part of a ``pending`` budget back off the key, once.

    ``rows`` are the shards the order was booked to (``settle_shards``).
    Each part of the refund comes off the shard that part was booked to and
    no other, as an ordinary request's unused hold comes off its shard when
    it settles: the order's shards that are furthest over their share of the
    lifetime limit get theirs first (a limit cut while the order was open),
    then the rest in shard order, and each shard's portion comes off its
    windows as well as its lifetime counter. A window's portion comes back
    only while its shard is still in the period the order was booked to;
    once that period has ended there, its usage went with it. Returns the shards it
    changed. A row that is gone, or that counts less than the order booked
    to it (a repair changed it), gives nothing back and is logged: the key
    keeps that much extra usage, never less, and the order's money still
    moves.
    """
    parts = _parts(budget, amount)
    if not parts or actual == amount:
        return set()
    by_shard = {row.shard: row for row in rows}
    changed: set[int] = set()

    def take(shard: int, held: int, want: int, field: str, start: datetime | None = None) -> int:
        """Take ``want`` off ``field`` (usage, or a window by name) of the
        shard's row, which the order booked ``held`` to; return what was not
        taken. A row counting less than the order booked to it was changed
        by something else (a repair): nothing comes off it, since what is
        left there may be what the order did spend, and it is logged."""
        row = by_shard.get(shard)
        if row is None or not want:
            return want
        if field == "usage":
            used = row.usage
        else:
            row_start, used = row.windows[field]
            if row_start != start:
                return 0  # a later period: the order's usage went with the last
        if used < held:
            logger.error(
                "pool_budget.counter_below_booking key_hash=%s shard=%d field=%s",
                budget.get("key"), shard, field,
            )
            return want
        if field == "usage":
            row.usage -= want
        else:
            row.windows[field] = (row_start, used - want)
        changed.add(row.shard)
        return 0

    def over_first(part: tuple[int, int, Any]) -> tuple[int, int]:
        row = by_shard.get(part[0])
        room = 0 if row is None or row.cap is None else row.cap - row.consumed()
        return min(room, 0), part[0]

    # Which part keeps what the order cost is decided once (parts on shards
    # over their share of the lifetime limit give theirs back first), and
    # each part's portion comes off its own shard's lifetime counter and its
    # windows alike, so both agree on where the charge stays.
    portions: dict[int, int] = {}
    left = amount - actual
    for shard, held, _starts in sorted(parts, key=over_first):
        portions[shard] = min(left, held)
        left -= portions[shard]
    for shard, held, starts in parts:
        for name in WINDOWS:
            take(shard, held, portions[shard], name, starts[name])
    short = sum(take(shard, held, portions[shard], "usage") for shard, held, _starts in parts)
    refund = amount - actual
    if short:
        logger.error(
            "pool_budget.refund_short key_hash=%s refund=%d left=%d",
            budget.get("key"), refund, short,
        )
    return changed


def room_refusal(
    key: ApiKey, usage: dict[str, Any] | None, amount: int, now: datetime,
) -> tuple[str, int, KeyWindowLimitDecision | None] | None:
    """Why ``amount`` would not fit the key's limits now, for a clear answer.

    Returns ``("lifetime", room, None)`` or ``(window, room, decision)``, or
    None when it fits (or the counters cannot be read). The guarded debit
    decides; registration uses this only after the hold was refused, to tell
    the buyer the key's limits were the reason.
    """
    if usage is None:
        return None
    reserved = int(usage.get("reserved") or 0)
    windows = enforced_window_limits(key)
    starts = usage.get("window_starts")
    if windows and isinstance(starts, dict):
        floors = window_floors(now)
        if any(starts.get(w) != floors[w] for w in windows):
            return None  # read in another period than ``now``: no explanation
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
