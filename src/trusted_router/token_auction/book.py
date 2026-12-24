"""The call-auction order book on PostgreSQL.

Every public method of ``AuctionBook`` runs in one database transaction
(``apply_schema`` in two: see its docstring), uses
the database clock for every stored timestamp (``clock_timestamp()`` for order
placement, rounds, claims, lease renewals, and lapse sweeps; ``now()``
elsewhere), and delegates every decision about clearing, order state, free
capacity, prices, charges, and fee splits to ``clearing``, ``lifecycle``, and
``pricing``.

Lock order
----------
To prevent deadlocks across concurrent transactions, every method acquires row
locks in one strict order, with two safe exceptions noted below:

1. ``auction_grades`` (rounds, halts, and resumes only), by ``grade``;
2. ``auction_grants``, by ``grant_id`` ascending;
3. ``auction_orders``, by ``order_id`` ascending;
4. ``auction_offers``, by ``offer_id`` ascending;
5. ``auction_ledger_outbox``, by ``outbox_id`` ascending.

Two departures from that order are safe because neither can form the waiting
edge of a deadlock cycle:

* ``claim_grants`` locks offered grants by ``(created_at, grant_id)``
  ascending instead of ``grant_id`` ascending. This is safe because
  ``claim_grants`` and ``lapse_grants`` both use ``FOR UPDATE SKIP LOCKED``
  (never waiting on a locked grant), and ``renew_lease`` / ``settle_grant``
  lock only a single grant, so no transaction ever waits on a grant while
  holding another grant or any lock later in the order.
* The final ``has_more`` probe in ``lapse_grants`` (two statements, the second
  only when the first finds nothing) locks at most one grant, after orders and
  offers. This is equally safe because it ends the transaction and uses
  ``FOR UPDATE SKIP LOCKED``, so it never waits.

Rounds lock their grade row ``FOR NO KEY UPDATE NOWAIT``, which refuses a
second concurrent matcher (or a round racing a halt or resume) without blocking
new orders or offers (whose foreign keys take ``FOR KEY SHARE``). Solo rounds
(``fill_instant``) do not lock ``auction_grades`` (inserting into
``auction_clears`` takes only ``FOR KEY SHARE``) and lock their order rows
(the caller's order and the other Instant orders open in its grade, in one
statement, by ``order_id`` ascending) then the grade's live offers in
``offer_id`` ascending order, matching the global lock order above.

Outbox cursor
-------------
``pending_ledger_instructions(after_outbox_id=...)`` pages through a single
pass only; ``after_outbox_id`` is not a durable watermark across passes.
Because ``outbox_id`` values are allotted when rows are inserted rather than
when transactions commit, a concurrent transaction can commit an instruction
with a smaller ``outbox_id`` after a reader has already moved past a larger
one. Every worker pass must therefore start again from ``after_outbox_id=0``
so instructions appearing behind the previous pass's cursor are never missed.
"""

from __future__ import annotations

import dataclasses
import logging
import secrets
from collections.abc import Callable, Collection, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any, overload

import psycopg
from psycopg import errors
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from trusted_router.token_auction import cooldown
from trusted_router.token_auction.alerts import report_offer_turned_off
from trusted_router.token_auction.clearing import Ask, Bid, Clearing, clear, clear_solo
from trusted_router.token_auction.lifecycle import (
    BOOK_STATUSES,
    MAX_OFFER_CONCURRENCY,
    MAX_ORDER_DEADLINE_SECONDS,
    MAX_ORDER_REQUESTS,
    OFFER_PAUSED_FOR_ERRORS,
    GrantStatus,
    LifecycleError,
    OfferStatus,
    OnDeadline,
    OrderState,
    OrderStatus,
    deadline_allowed,
    free_capacity,
    is_whole,
)
from trusted_router.token_auction.pricing import (
    MAX_HOLD_MICRODOLLARS,
    MAX_WEIGHTED_TOKENS,
    pegged_bid_limit,
    price_at,
    request_hold_microdollars,
    split_fee,
    usage_cost_microdollars,
    weighted_tokens,
)

logger = logging.getLogger(__name__)

# Largest signed 64-bit integer stored in auction_clears.{volume,demand_at_price,supply_at_price}
# and in bigint identity columns (clear_id, outbox_id).
MAX_ROUND_TOTAL = (1 << 63) - 1
_MAX_BIGINT = (1 << 63) - 1

# Leases are renewable via renew_lease, so one hour is ample while preventing a
# dead gateway from reserving work and offer capacity indefinitely (and avoiding
# PostgreSQL timestamp/interval overflow).
MAX_LEASE_SECONDS = 3600

# Bound how long fill_instant waits for row locks inside an order-registration
# call. Applied transaction-locally so run_round and other book calls keep the
# session's lock_timeout default.
INSTANT_LOCK_TIMEOUT_MS = 3_000

# The most Instant orders one solo step matches together: the caller's own and
# up to this many others open in its grade. Bounds the step's transaction.
INSTANT_GROUP_MAX = 256

_INSERT_ORDER_SQL = """
INSERT INTO auction_orders (
    order_id, grade, owner, batch_id, status, limit_price, limit_bps,
    deadline, on_deadline, quantity, open_quantity, granted_quantity,
    done_quantity, hold_microdollars, charged_microdollars,
    created_at, updated_at, api_key_hash
)
VALUES (
    %s, %s, %s, %s, %s, %s, %s,
    %s + (%s * interval '1 second'), %s, %s, %s, %s,
    %s, %s, 0,
    %s, %s, %s
)
ON CONFLICT DO NOTHING
RETURNING order_id, grade, owner, batch_id, status, limit_price, limit_bps,
          deadline, on_deadline, quantity, open_quantity, granted_quantity,
          done_quantity, hold_microdollars, charged_microdollars, sequence,
          created_at, updated_at, api_key_hash
"""

# The same, for a Pool Instant order once the book has the instant column.
_INSERT_INSTANT_ORDER_SQL = """
INSERT INTO auction_orders (
    order_id, grade, owner, batch_id, status, limit_price, limit_bps,
    deadline, on_deadline, quantity, open_quantity, granted_quantity,
    done_quantity, hold_microdollars, charged_microdollars,
    created_at, updated_at, api_key_hash, instant
)
VALUES (
    %s, %s, %s, %s, %s, %s, %s,
    %s + (%s * interval '1 second'), %s, %s, %s, %s,
    %s, %s, 0,
    %s, %s, %s, true
)
ON CONFLICT DO NOTHING
RETURNING order_id, grade, owner, batch_id, status, limit_price, limit_bps,
          deadline, on_deadline, quantity, open_quantity, granted_quantity,
          done_quantity, hold_microdollars, charged_microdollars, sequence,
          created_at, updated_at, api_key_hash
"""

# _lock_instant_group's statement. The inner read names the predicate of
# auction_orders_instant_open literally, so that a generic plan can use it.
_LOCK_INSTANT_GROUP_SQL = """
SELECT order_id, grade, owner, batch_id, status, limit_price, limit_bps,
       deadline, on_deadline, quantity, open_quantity, granted_quantity,
       done_quantity, hold_microdollars, charged_microdollars, sequence,
       created_at, updated_at, api_key_hash
FROM auction_orders
WHERE order_id = ANY(ARRAY[%s::text] || ARRAY(
    SELECT order_id
    FROM auction_orders
    WHERE grade = %s
      AND instant
      AND status IN ('new', 'partially_filled')
    ORDER BY order_id
    LIMIT %s
))
ORDER BY order_id
FOR NO KEY UPDATE
"""

_RELEASE_GUARD_SQL = """
SELECT EXISTS (
    SELECT 1 FROM pg_trigger
    WHERE tgrelid = to_regclass('auction_ledger_outbox')
      AND tgname = 'auction_ledger_outbox_release_names_its_hold'
      AND tgenabled IN ('O', 'A')
)
"""
_INSTANT_COLUMN_SQL = """
SELECT EXISTS (
    SELECT 1 FROM pg_attribute
    WHERE attrelid = to_regclass('auction_orders')
      AND attname = 'instant'
      AND NOT attisdropped
)
"""
# An auction_orders table made before the instant column, which it lacks.
_INSTANT_COLUMN_MISSING_SQL = f"""
SELECT to_regclass('auction_orders') IS NOT NULL AND NOT ({_INSTANT_COLUMN_SQL.strip()})
"""
_ADD_INSTANT_COLUMN_SQL = (
    "ALTER TABLE auction_orders ADD COLUMN IF NOT EXISTS instant boolean NOT NULL DEFAULT false"
)
# How long apply_schema waits for auction_orders' exclusive lock to add the
# column: it waits behind every transaction using the table, and each new one
# waits behind it.
INSTANT_COLUMN_LOCK_TIMEOUT = "2s"

# An offered grant cannot meaningfully sit unclaimed longer than the longest
# order lifetime allowed by lifecycle rules (31 days).
MAX_OFFERED_AGE_SECONDS = MAX_ORDER_DEADLINE_SECONDS

# Batch-size bounds keep every transaction short and well inside bigint limits.
MAX_CLAIM_LIMIT = 1_000
MAX_READY_LIMIT = 1_000
DEFAULT_LAPSE_LIMIT = 500
MAX_LAPSE_LIMIT = 1_000
MAX_OUTBOX_LIMIT = 10_000

# UTF-8 byte bounds keep identifiers well within PostgreSQL btree index entry
# limits (including multi-column keys and prefixed idempotency keys) and bound
# free-text reasons before any SQL runs.
MAX_IDENTIFIER_BYTES = 255
MAX_FREE_TEXT_BYTES = 1_000
# An order id is tighter than other identifiers: the ledger worker builds the
# event ids of an order's hold and release from it and from this database's
# identity (prefixes of 26 and 29 characters), and the narrowest ledger column
# that stores an event id holds 160 characters. A UTF-8 byte bound is also a
# character bound.
MAX_ORDER_ID_BYTES = 128
# The hash of the API key that placed an order (ApiKey.hash, the key's store
# id, not its lookup hash). No matching rule reads it; the ledger worker holds
# a key-hold order against that key's limits.
MAX_API_KEY_HASH_BYTES = 128


def key_hold_idempotency_key(order_id: str) -> str:
    """The hold instruction's name for an order held against its API key's
    spend limits as well as its workspace (``AuctionBook(key_budgets=True)``).

    The name is part of the immutable instruction, so the worker decides from
    it, not from live settings, whether the hold and release touch the key.
    A worker that predates key holds refuses the name and leaves it pending.
    """
    return f"key-hold:{order_id}"


def key_release_idempotency_key(order_id: str) -> str:
    """The release instruction's name for an order whose hold is a key hold.

    Like the hold's, the name keeps a worker that predates key holds from
    applying the release: it would return the money without closing the key
    side. The book names the release after the order's hold row
    (``_RELEASE_NAME_SQL``), never after live settings.
    """
    return f"key-release:{order_id}"


# The release's name, decided by the order's hold row: a key hold gets a key
# release. Reads the unique idempotency index; binds the order id twice.
_RELEASE_NAME_SQL = (
    "CASE WHEN EXISTS (SELECT 1 FROM auction_ledger_outbox h"
    " WHERE h.idempotency_key = 'key-hold:' || {oid})"
    " THEN 'key-release:' ELSE 'release:' END || {oid}"
)


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_SCHEMA_SQL = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
_BOOK_STATUS_VALUES = frozenset({OrderStatus.NEW, OrderStatus.PARTIALLY_FILLED})


def _verify_book_statuses(book_statuses: frozenset[OrderStatus] = BOOK_STATUSES) -> None:
    if book_statuses != _BOOK_STATUS_VALUES:
        raise RuntimeError(
            "BOOK_STATUSES diverged from auction_orders_book partial index predicate"
        )


_verify_book_statuses()


class AuctionError(Exception):
    """Base error for exchange book operations."""


class NotFoundError(AuctionError):
    """The named grade, order, offer, grant, round, or ledger instruction does not exist."""


class RuleError(AuctionError):
    """The request violates an exchange rule, bound, or lifecycle transition."""


class KeyHoldUnavailable(AuctionError):
    """An order that must be held against its key's limits (``place_order``
    with ``key_limits``) cannot be: key budgets are off, or the exchange
    database lacks the trigger key holds need. Nothing is placed."""


class ConflictError(AuctionError):
    """The request conflicts with existing or concurrent exchange state."""


class BookStopped(AuctionError):
    """Raised when the book refuses a change because of the fence. Nothing was changed.

    ``reason`` is ``"stopped"`` (the book is stopped until an operator clears
    it), ``"unverified"`` (no run of the round job has verified it recently) or
    ``"missing"`` (the database has no fence row or table yet).
    """

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"the exchange book is closed ({reason})")


class OutboxKind(StrEnum):
    """Kinds of ledger instructions written to ``auction_ledger_outbox``."""

    HOLD = "hold"
    CHARGE = "charge"
    RELEASE = "release"


@dataclass(frozen=True, slots=True)
class Grade:
    grade: str
    halted: bool
    halted_reason: str
    last_cleared_at: datetime | None


@dataclass(frozen=True, slots=True)
class Offer:
    offer_id: str
    grade: str
    owner: str
    provider: str
    model: str
    status: OfferStatus
    paused_for: str
    limit_price: int | None
    limit_bps: int | None
    max_concurrency: int
    in_flight: int
    reveal_provider: bool
    sequence: int
    created_at: datetime
    updated_at: datetime

    @property
    def free_capacity(self) -> int:
        return free_capacity(self.max_concurrency, self.in_flight)


@dataclass(frozen=True, slots=True)
class Order:
    order_id: str
    grade: str
    owner: str
    batch_id: str
    api_key_hash: str
    state: OrderState
    limit_price: int
    limit_bps: int | None
    deadline: datetime
    on_deadline: OnDeadline
    hold_microdollars: int
    charged_microdollars: int
    sequence: int
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class Round:
    clear_id: int
    grade: str
    cleared_at: datetime
    index_level: int | None
    price: int | None
    volume: int
    demand_at_price: int
    supply_at_price: int


@dataclass(frozen=True, slots=True)
class Grant:
    grant_id: str
    clear_id: int
    grade: str
    order_id: str
    buyer: str
    offer_id: str
    seller: str
    quantity: int
    price: int
    status: GrantStatus
    claimed_by: str | None
    lease_expires_at: datetime | None
    delivered_quantity: int
    weighted_tokens: int
    charged_microdollars: int
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class RoundResult:
    round: Round | None
    halted: bool
    expired_order_ids: tuple[str, ...]
    grants: tuple[Grant, ...]
    self_match_blocked: tuple[str, ...]
    refused_reason: str | None = None
    too_soon: bool = False

    @property
    def refused(self) -> bool:
        return self.refused_reason is not None


@dataclass(frozen=True, slots=True)
class InstantResult:
    """Outcome of ``AuctionBook.fill_instant``."""

    round: Round | None
    grants: tuple[Grant, ...]
    order: Order
    self_match_blocked: tuple[str, ...]
    ran: bool = True
    halted: bool = False
    refused_reason: str | None = None
    # The order was open when this call first read it and was expired by the
    # time this call held its lock: another transaction ended it meanwhile
    # (another call's solo step, or a round that expired it at its deadline).
    # This call then wrote nothing (``ran`` is false).
    ended_elsewhere: bool = False
    # The other Instant orders this call's solo step matched and ended, as it
    # left them.
    others: tuple[Order, ...] = ()

    @property
    def refused(self) -> bool:
        return self.refused_reason is not None


@dataclass(frozen=True, slots=True)
class ReadyOrder:
    order_id: str
    batch_id: str
    grade: str
    offered_grants: int
    offered_quantity: int
    oldest_offered_at: datetime


@dataclass(frozen=True, slots=True)
class RestingOrders:
    grade: str
    open_orders: int
    open_quantity: int
    pending_orders: int


@dataclass(frozen=True, slots=True)
class LapseResult:
    grants: tuple[Grant, ...]
    has_more: bool


@dataclass(frozen=True, slots=True)
class LedgerInstruction:
    outbox_id: int
    kind: OutboxKind
    order_id: str
    grant_id: str | None
    amount_microdollars: int
    provider_microdollars: int
    fee_microdollars: int
    idempotency_key: str
    created_at: datetime
    applied_at: datetime | None
    refused: bool


# --- Validators --------------------------------------------------------------


def _require_text(value: object, name: str, *, max_bytes: int) -> str:
    if not isinstance(value, str):
        raise RuleError(f"{name} must be a string")
    if "\x00" in value:
        raise RuleError(f"{name} cannot contain NUL characters")
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise RuleError(f"{name} must be valid UTF-8") from exc
    if len(encoded) > max_bytes:
        raise RuleError(f"{name} must be at most {max_bytes} UTF-8 bytes")
    return value


def _require_identifier(value: object, name: str) -> str:
    text = _require_text(value, name, max_bytes=MAX_IDENTIFIER_BYTES)
    if not text:
        raise RuleError(f"{name} must be a non-empty string")
    return text


def _require_new_order_id(value: object) -> str:
    text = _require_text(value, "order_id", max_bytes=MAX_ORDER_ID_BYTES)
    if not text:
        raise RuleError("order_id must be a non-empty string")
    return text


def _require_free_text(value: object, name: str) -> str:
    return _require_text(value, name, max_bytes=MAX_FREE_TEXT_BYTES)


def _require_bounded_int(value: object, name: str, *, minimum: int, maximum: int) -> int:
    if not is_whole(value) or not isinstance(value, int):
        raise RuleError(f"{name} must be a whole number")
    if not minimum <= value <= maximum:
        raise RuleError(f"{name} must be between {minimum} and {maximum}")
    return value


def _require_bool(value: object, name: str) -> bool:
    if not isinstance(value, bool):
        raise RuleError(f"{name} must be a boolean")
    return value


def _validate_price(price: int) -> None:
    try:
        request_hold_microdollars(price, input_tokens=0, max_output_tokens=0)
    except ValueError as exc:
        raise RuleError(str(exc)) from exc


def _validate_peg(limit_bps: int) -> None:
    try:
        price_at(1, limit_bps)
    except ValueError as exc:
        raise RuleError(str(exc)) from exc


def _validate_index_level(index_level: int) -> None:
    try:
        price_at(index_level, 1)
    except ValueError as exc:
        raise RuleError(str(exc)) from exc


def _validate_offer_limit(limit_price: int | None, limit_bps: int | None) -> None:
    if (limit_price is None) == (limit_bps is None):
        raise RuleError("an offer must specify exactly one of limit_price or limit_bps")
    if limit_price is not None:
        _validate_price(limit_price)
    if limit_bps is not None:
        _validate_peg(limit_bps)


def _validate_offer_concurrency(max_concurrency: int) -> None:
    try:
        free_capacity(max_concurrency, 0)
    except ValueError as exc:
        raise RuleError(str(exc)) from exc


def _validate_hold(hold_microdollars: int) -> None:
    if not is_whole(hold_microdollars):
        raise RuleError("hold_microdollars must be a whole number")
    if not 0 <= hold_microdollars <= MAX_HOLD_MICRODOLLARS:
        raise RuleError("hold_microdollars must be between 0 and MAX_HOLD_MICRODOLLARS")


def _deadline_us(deadline: datetime) -> int:
    delta = deadline - _EPOCH
    return (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds


# --- Row hydration -----------------------------------------------------------


@overload
def _to_utc(value: datetime) -> datetime: ...


@overload
def _to_utc(value: None) -> None: ...


def _to_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.astimezone(UTC)


def _utc_minute(value: datetime) -> datetime:
    """Return ``value`` converted to UTC and truncated to its calendar minute."""
    return value.astimezone(UTC).replace(second=0, microsecond=0)


def _grade_from_row(row: tuple[Any, ...]) -> Grade:
    return Grade(
        grade=row[0],
        halted=row[1],
        halted_reason=row[2],
        last_cleared_at=_to_utc(row[3]),
    )


def _offer_from_row(row: tuple[Any, ...]) -> Offer:
    return Offer(
        offer_id=row[0],
        grade=row[1],
        owner=row[2],
        provider=row[3],
        model=row[4],
        status=OfferStatus(row[5]),
        paused_for=row[6],
        limit_price=row[7],
        limit_bps=row[8],
        max_concurrency=row[9],
        in_flight=row[10],
        reveal_provider=row[11],
        sequence=row[12],
        created_at=_to_utc(row[13]),
        updated_at=_to_utc(row[14]),
    )


def _order_from_row(row: tuple[Any, ...]) -> Order:
    state = OrderState(
        status=OrderStatus(row[4]),
        quantity=row[9],
        open=row[10],
        granted=row[11],
        done=row[12],
    )
    return Order(
        order_id=row[0],
        grade=row[1],
        owner=row[2],
        batch_id=row[3],
        api_key_hash=row[18],
        state=state,
        limit_price=row[5],
        limit_bps=row[6],
        deadline=_to_utc(row[7]),
        on_deadline=OnDeadline(row[8]),
        hold_microdollars=row[13],
        charged_microdollars=row[14],
        sequence=row[15],
        created_at=_to_utc(row[16]),
        updated_at=_to_utc(row[17]),
    )


def _waiting_bid_sql(*, instant_column: bool) -> str:
    """The read behind ``_read_waiting_bids``, one statement: the best bid
    waiting in a grade with its owner, and, only when that owner is among the
    accounts given (the CASE runs its subquery for that branch alone), the best
    bid of every other account. Parameters: the accounts, then grade, time and
    orders left out for the subquery, then the same three for the outer read.
    The status and price conditions are written literally, as
    ``auction_orders_open_by_grade_price`` states them, so that a generic plan
    can use that partial index for both reads; the other conditions filter
    what the index returns."""

    # Every fragment joined here is a literal; values go in as parameters.
    return (
        "SELECT best.limit_price, best.owner,\n"  # noqa: S608
        "       CASE WHEN best.owner = ANY(%s::text[]) THEN (\n"
        "           SELECT other.limit_price\n"
        "           FROM auction_orders AS other\n"
        "           WHERE other.grade = %s\n"
        "             AND other.status IN ('new', 'partially_filled')\n"
        "             AND other.limit_price > 0\n"
        "             AND other.deadline > %s\n"
        "             AND other.order_id <> ALL(%s::text[])\n"
        + ("             AND NOT other.instant\n" if instant_column else "")
        + "             AND other.owner <> best.owner\n"
        "           ORDER BY other.limit_price DESC\n"
        "           LIMIT 1)\n"
        "       END\n"
        "FROM (\n"
        "    SELECT top_bid.limit_price, top_bid.owner\n"
        "    FROM auction_orders AS top_bid\n"
        "    WHERE top_bid.grade = %s\n"
        "      AND top_bid.status IN ('new', 'partially_filled')\n"
        "      AND top_bid.limit_price > 0\n"
        "      AND top_bid.deadline > %s\n"
        "      AND top_bid.order_id <> ALL(%s::text[])\n"
        + ("      AND NOT top_bid.instant\n" if instant_column else "")
        + "    ORDER BY top_bid.limit_price DESC\n"
        "    LIMIT 1) AS best"
    )


_WAITING_BID_SQL = {
    instant_column: _waiting_bid_sql(instant_column=instant_column)
    for instant_column in (False, True)
}


@dataclass(frozen=True, slots=True)
class _WaitingBids:
    """The best bid waiting in a grade and its owner, and the best bid of every
    other account: together, the best bid of the accounts other than any one."""

    best: int | None = None
    best_owner: str | None = None
    best_of_other_owners: int | None = None

    def for_owner(self, owner: str) -> int | None:
        """The highest limit among the waiting orders of accounts other than ``owner``."""
        if owner != self.best_owner:
            return self.best
        return self.best_of_other_owners


def _read_waiting_bids(
    conn: psycopg.Connection[Any],
    *,
    grade: str,
    at: datetime,
    leave_out: Sequence[str],
    owners: Iterable[str],
    instant_column: bool,
) -> _WaitingBids:
    """The bids now waiting in ``grade``, for the Pool Instant floor.

    Waiting means open (``new`` or ``partially_filled``) with its deadline after
    ``at``; a pegged order counts at its ceiling, the most it can pay. The
    orders in ``leave_out`` are not counted, nor, once the book has the column,
    any Instant order: the next solo step in the grade matches those, so they
    do not wait for the minute's round. One statement, without row locks, and
    so one snapshot, finds the best bid and, only if that bid's owner is among
    ``owners``, the best bid of the other accounts. Each part reads
    ``auction_orders_open_by_grade_price`` from the top, past the rows its
    other conditions leave out."""
    leave_out_ids = list(leave_out)
    row = conn.execute(
        _WAITING_BID_SQL[instant_column],
        [sorted(set(owners)), grade, at, leave_out_ids, grade, at, leave_out_ids],
    ).fetchone()
    if row is None:
        return _WaitingBids()
    return _WaitingBids(
        best=int(row[0]),
        best_owner=str(row[1]),
        best_of_other_owners=None if row[2] is None else int(row[2]),
    )


def _round_from_row(row: tuple[Any, ...]) -> Round:
    return Round(
        clear_id=row[0],
        grade=row[1],
        cleared_at=_to_utc(row[2]),
        index_level=row[3],
        price=row[4],
        volume=row[5],
        demand_at_price=row[6],
        supply_at_price=row[7],
    )


def _grant_from_row(row: tuple[Any, ...]) -> Grant:
    return Grant(
        grant_id=row[0],
        clear_id=row[1],
        grade=row[2],
        order_id=row[3],
        buyer=row[4],
        offer_id=row[5],
        seller=row[6],
        quantity=row[7],
        price=row[8],
        status=GrantStatus(row[9]),
        claimed_by=row[10],
        lease_expires_at=_to_utc(row[11]),
        delivered_quantity=row[12],
        weighted_tokens=row[13],
        charged_microdollars=row[14],
        created_at=_to_utc(row[15]),
        updated_at=_to_utc(row[16]),
    )


def _outbox_from_row(row: tuple[Any, ...]) -> LedgerInstruction:
    return LedgerInstruction(
        outbox_id=row[0],
        kind=OutboxKind(row[1]),
        order_id=row[2],
        grant_id=row[3],
        amount_microdollars=row[4],
        provider_microdollars=row[5],
        fee_microdollars=row[6],
        idempotency_key=row[7],
        created_at=_to_utc(row[8]),
        applied_at=_to_utc(row[9]),
        refused=row[10],
    )


def _ready_order_from_row(row: tuple[Any, ...]) -> ReadyOrder:
    return ReadyOrder(
        order_id=row[0],
        batch_id=row[1],
        grade=row[2],
        offered_grants=int(row[3]),
        offered_quantity=int(row[4]),
        oldest_offered_at=_to_utc(row[5]),
    )


def _resting_orders_from_row(row: tuple[Any, ...]) -> RestingOrders:
    return RestingOrders(
        grade=row[0],
        open_orders=int(row[1]),
        open_quantity=int(row[2]),
        pending_orders=int(row[3]),
    )


# --- Internal transaction helpers -------------------------------------------


def _innermost_frame_location(exc: BaseException) -> str:
    tb = exc.__traceback__
    if tb is None:
        return "<unknown>:<unknown>:0"
    while tb.tb_next is not None:
        tb = tb.tb_next
    frame = tb.tb_frame
    filename = Path(frame.f_code.co_filename).name
    return f"{filename}:{frame.f_code.co_name}:{tb.tb_lineno}"


def _require_running(conn: psycopg.Connection[Any]) -> None:
    """Read the fence row without locking and refuse when stopped or missing."""
    row: tuple[Any, ...] | None = None
    missing_table = False
    try:
        row = conn.execute(
            "SELECT stopped_at FROM auction_fence WHERE singleton"
        ).fetchone()
    except errors.UndefinedTable as exc:
        logger.error(
            "auction_fence.missing reason=missing_table error_type=%s where=%s",
            type(exc).__name__,
            _innermost_frame_location(exc),
        )
        missing_table = True
    if missing_table:
        raise BookStopped("missing")
    if row is None:
        logger.error("auction_fence.missing reason=missing_row")
        raise BookStopped("missing")
    if row[0] is not None:
        raise BookStopped("stopped")


def _clock_timestamp(conn: psycopg.Connection[Any]) -> datetime:
    row = conn.execute("SELECT clock_timestamp()").fetchone()
    assert row is not None
    ts: datetime = _to_utc(row[0])
    return ts


def _append_event(
    conn: psycopg.Connection[Any],
    *,
    kind: str,
    grade: str,
    order_id: str | None = None,
    offer_id: str | None = None,
    clear_id: int | None = None,
    grant_id: str | None = None,
    detail: dict[str, Any] | None = None,
    at: datetime | None = None,
) -> None:
    if at is None:
        conn.execute(
            """
            INSERT INTO auction_events (kind, grade, order_id, offer_id, clear_id, grant_id, detail)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            """,
            [kind, grade, order_id, offer_id, clear_id, grant_id, Jsonb(detail or {})],
        )
    else:
        conn.execute(
            """
            INSERT INTO auction_events (at, kind, grade, order_id, offer_id, clear_id, grant_id, detail)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """,
            [at, kind, grade, order_id, offer_id, clear_id, grant_id, Jsonb(detail or {})],
        )


def _insert_release(
    conn: psycopg.Connection[Any],
    *,
    order_id: str,
    hold_microdollars: int,
    charged_microdollars: int,
    created_at: datetime | None = None,
) -> None:
    release_amount = hold_microdollars - charged_microdollars
    name = _RELEASE_NAME_SQL.format(oid="%(order_id)s")
    params = {"order_id": order_id, "amount": release_amount, "at": created_at}
    if created_at is None:
        conn.execute(
            "INSERT INTO auction_ledger_outbox (kind, order_id, amount_microdollars, idempotency_key) "  # noqa: S608
            f"SELECT 'release', %(order_id)s, %(amount)s, {name}",
            params,
        )
    else:
        conn.execute(
            "INSERT INTO auction_ledger_outbox "  # noqa: S608
            "(kind, order_id, amount_microdollars, idempotency_key, created_at) "
            f"SELECT 'release', %(order_id)s, %(amount)s, {name}, %(at)s",
            params,
        )


def _lock_offer(conn: psycopg.Connection[Any], offer_id: str) -> Offer:
    row = conn.execute(
        """
        SELECT offer_id, grade, owner, provider, model, status, paused_for,
               limit_price, limit_bps, max_concurrency, in_flight, reveal_provider,
               sequence, created_at, updated_at
        FROM auction_offers
        WHERE offer_id = %s
        FOR NO KEY UPDATE
        """,
        [offer_id],
    ).fetchone()
    if row is None:
        raise NotFoundError(f"offer {offer_id!r} does not exist")
    return _offer_from_row(row)


def _lock_order(conn: psycopg.Connection[Any], order_id: str) -> Order:
    row = conn.execute(
        """
        SELECT order_id, grade, owner, batch_id, status, limit_price, limit_bps,
               deadline, on_deadline, quantity, open_quantity, granted_quantity,
               done_quantity, hold_microdollars, charged_microdollars, sequence,
               created_at, updated_at, api_key_hash
        FROM auction_orders
        WHERE order_id = %s
        FOR NO KEY UPDATE
        """,
        [order_id],
    ).fetchone()
    if row is None:
        raise NotFoundError(f"order {order_id!r} does not exist")
    return _order_from_row(row)


def _lock_instant_group(
    conn: psycopg.Connection[Any],
    order: Order,
    *,
    instant_column: bool,
    limit: int,
) -> dict[str, Order]:
    """Lock ``order`` and up to ``limit`` other Instant orders open in its grade.

    One statement locks them all ``FOR NO KEY UPDATE`` in ``order_id``
    ascending order, as ``run_round`` locks a grade's open orders, and before
    any offer, so the two never wait on each other in a cycle. The others are
    the open Instant orders with the lowest ids, which
    ``auction_orders_instant_open`` lists. A row another transaction holds is
    returned as that transaction left it, which may no longer be open; the
    caller checks. Without the ``instant`` column, locks ``order`` alone."""
    if not instant_column:
        return {order.order_id: _lock_order(conn, order.order_id)}
    rows = conn.execute(
        _LOCK_INSTANT_GROUP_SQL, [order.order_id, order.grade, limit]
    ).fetchall()
    locked = {str(row[0]): _order_from_row(row) for row in rows}
    if order.order_id not in locked:
        raise NotFoundError(f"order {order.order_id!r} does not exist")
    return locked


def _select_order(conn: psycopg.Connection[Any], order_id: str) -> Order | None:
    row = conn.execute(
        """
        SELECT order_id, grade, owner, batch_id, status, limit_price, limit_bps,
               deadline, on_deadline, quantity, open_quantity, granted_quantity,
               done_quantity, hold_microdollars, charged_microdollars, sequence,
               created_at, updated_at, api_key_hash
        FROM auction_orders
        WHERE order_id = %s
        """,
        [order_id],
    ).fetchone()
    return _order_from_row(row) if row is not None else None


def _lock_live_offers(conn: psycopg.Connection[Any], grade: str) -> dict[str, Offer]:
    """Lock all live offers for ``grade`` in ``offer_id`` ascending order."""
    blocked: list[str] = []
    if cooldown.ready(conn):
        # Only the automatic pause from the *current* live period can expire.
        # A manual pause, withdrawal, suspension or newer pause wins.
        due = conn.execute(
            """SELECT o.offer_id, p.pause_id FROM auction_offers o
               JOIN auction_overload_pauses p ON p.offer_id = o.offer_id
               WHERE o.grade = %s AND o.status = 'paused' AND o.paused_for = 'errors'
                 AND p.cooldown_until <= statement_timestamp()
                 AND p.resume_event_id = (SELECT COALESCE(max(event_id), 0) FROM auction_events
                                          WHERE kind = 'offer_resumed' AND offer_id = o.offer_id)
               ORDER BY o.offer_id FOR NO KEY UPDATE OF o SKIP LOCKED""", [grade]
        ).fetchall()
        for offer_id, pause_id in due:
            changed = conn.execute(
                """UPDATE auction_offers o SET status = 'live', paused_for = '', updated_at = clock_timestamp()
                   WHERE o.offer_id = %s AND o.status = 'paused' AND o.paused_for = 'errors'
                     AND EXISTS (SELECT 1 FROM auction_overload_pauses p WHERE p.pause_id = %s
                       AND p.resume_event_id = (SELECT COALESCE(max(event_id), 0) FROM auction_events
                                                WHERE kind = 'offer_resumed' AND offer_id = o.offer_id))""",
                [offer_id, pause_id],
            )
            if changed.rowcount:
                _append_event(conn, kind="offer_resumed", grade=grade, offer_id=offer_id,
                              detail={"reason": "cooldown_expired", "pause_id": pause_id})
        blocked = cooldown.held_providers(conn)
    offer_rows = conn.execute(
        """
        SELECT offer_id, grade, owner, provider, model, status, paused_for,
               limit_price, limit_bps, max_concurrency, in_flight, reveal_provider,
               sequence, created_at, updated_at
        FROM auction_offers
        WHERE grade = %s AND status = 'live' AND provider <> ALL(%s::text[])
        ORDER BY offer_id ASC
        FOR NO KEY UPDATE
        """,
        [grade, blocked],
    ).fetchall()
    return {row[0]: _offer_from_row(row) for row in offer_rows}


def _order_to_bid(order: Order, *, index_level: int | None) -> Bid | None:
    """Convert an open order into a clearing ``Bid``, or None if pegged with no index."""
    if order.limit_bps is not None:
        if index_level is None:
            return None
        bid_limit = pegged_bid_limit(index_level, order.limit_bps, order.limit_price)
    else:
        bid_limit = order.limit_price
    return Bid(
        order_id=order.order_id,
        owner=order.owner,
        limit_price=bid_limit,
        quantity=order.state.open,
        deadline=_deadline_us(order.deadline),
        sequence=order.sequence,
    )


def _offers_to_asks(offers: Iterable[Offer], *, index_level: int | None) -> list[Ask]:
    """Convert live offers with free capacity into clearing ``Ask``s."""
    asks: list[Ask] = []
    for offer in offers:
        available = free_capacity(offer.max_concurrency, offer.in_flight)
        if available == 0:
            continue
        if offer.limit_bps is not None:
            if index_level is None:
                continue
            ask_limit = price_at(index_level, offer.limit_bps)
        else:
            assert offer.limit_price is not None
            ask_limit = offer.limit_price
        asks.append(
            Ask(
                offer_id=offer.offer_id,
                owner=offer.owner,
                limit_price=ask_limit,
                quantity=available,
                sequence=offer.sequence,
            )
        )
    return asks


def _expire_order(
    conn: psycopg.Connection[Any],
    order: Order,
    *,
    at: datetime,
) -> Order:
    """Expire an order's open work, write its release if final, and append ``order_expired``."""
    return _expire_orders(conn, [(order, at)])[0]


def _expire_orders(
    conn: psycopg.Connection[Any],
    orders: Sequence[tuple[Order, datetime]],
) -> list[Order]:
    """Expire each order's open work at its own time, write the releases of
    those now final, and append an ``order_expired`` event for each, in the
    given order. One statement for each kind of row, whatever the number of
    orders."""
    if not orders:
        return []
    ended: list[Order] = []
    for order, at in orders:
        ended.append(
            dataclasses.replace(order, state=order.state.expired(), updated_at=_to_utc(at))
        )
    ats = [at for _order, at in orders]
    ids = [order.order_id for order in ended]
    conn.execute(
        """
        UPDATE auction_orders AS o
        SET status = v.status,
            open_quantity = v.open_quantity,
            granted_quantity = v.granted_quantity,
            done_quantity = v.done_quantity,
            updated_at = v.at
        FROM unnest(%s::text[], %s::text[], %s::integer[], %s::integer[], %s::integer[],
                    %s::timestamptz[])
            AS v(order_id, status, open_quantity, granted_quantity, done_quantity, at)
        WHERE o.order_id = v.order_id
        """,
        [
            ids,
            [order.state.status.value for order in ended],
            [order.state.open for order in ended],
            [order.state.granted for order in ended],
            [order.state.done for order in ended],
            ats,
        ],
    )
    finals = [
        (order, at) for order, at in zip(ended, ats, strict=True) if order.state.is_final
    ]
    if finals:
        conn.execute(
            """
            INSERT INTO auction_ledger_outbox (kind, order_id, amount_microdollars, idempotency_key, created_at)
            SELECT 'release', v.order_id, v.amount, """  # noqa: S608
            + _RELEASE_NAME_SQL.format(oid="v.order_id")
            + """, v.at
            FROM unnest(%s::text[], %s::bigint[], %s::timestamptz[]) WITH ORDINALITY
                AS v(order_id, amount, at, ord)
            ORDER BY v.ord
            """,
            [
                [order.order_id for order, _at in finals],
                [order.hold_microdollars - order.charged_microdollars for order, _at in finals],
                [at for _order, at in finals],
            ],
        )
    conn.execute(
        """
        INSERT INTO auction_events (at, kind, grade, order_id, detail)
        SELECT v.at, 'order_expired', v.grade, v.order_id,
               jsonb_build_object(
                   'on_deadline', v.on_deadline,
                   'closed_open', v.closed_open,
                   'granted_remaining', v.granted_remaining)
        FROM unnest(%s::timestamptz[], %s::text[], %s::text[], %s::text[], %s::integer[],
                    %s::integer[]) WITH ORDINALITY
            AS v(at, grade, order_id, on_deadline, closed_open, granted_remaining, ord)
        ORDER BY v.ord
        """,
        [
            ats,
            [order.grade for order, _at in orders],
            ids,
            [order.on_deadline.value for order, _at in orders],
            [order.state.open for order, _at in orders],
            [order.state.granted for order in ended],
        ],
    )
    return ended


@dataclass(frozen=True, slots=True)
class _ClearingToWrite:
    """One clearing of a round to persist: its ``auction_clears`` row, the
    clearing itself, the time to stamp its rows with, and its event's detail."""

    round_info: Round
    clearing: Clearing
    at: datetime
    expired_orders: int
    solo: bool = False


def _write_clearing_fills(
    conn: psycopg.Connection[Any],
    *,
    grade: str,
    round_info: Round,
    clearing: Clearing,
    active_orders: dict[str, Order],
    live_offers: dict[str, Offer],
    index_level: int | None,
    expired_orders: int,
    at: datetime,
    solo: bool = False,
) -> tuple[list[Grant], dict[str, OrderState]]:
    """Persist grants, order states, offer in-flight counts, and events for a cleared round."""
    grants_by_clear, order_states = _write_clearings(
        conn,
        grade=grade,
        clearings=[
            _ClearingToWrite(
                round_info=round_info,
                clearing=clearing,
                at=at,
                expired_orders=expired_orders,
                solo=solo,
            )
        ],
        active_orders=active_orders,
        live_offers=live_offers,
        index_level=index_level,
    )
    return grants_by_clear[0], order_states


def _write_clearings(
    conn: psycopg.Connection[Any],
    *,
    grade: str,
    clearings: Sequence[_ClearingToWrite],
    active_orders: dict[str, Order],
    live_offers: dict[str, Offer],
    index_level: int | None,
) -> tuple[list[list[Grant]], dict[str, OrderState]]:
    """Persist the grants, order states, offer in-flight counts and events of
    one or more clearings of ``grade``, each with its own ``auction_clears`` row.

    Writes each kind of row with one statement, whatever the number of
    clearings and fills: the grants, their ``grant_created`` events (in fill
    order), the orders' new states, the offers' new in-flight counts and one
    ``round_cleared`` event per clearing, so the cost does not grow by a round
    trip per fill. Capacity is counted across all the clearings: an offer's
    in-flight count starts from ``live_offers`` and adds every fill. Returns the
    grants of each clearing, in the order given, and every order's new state."""
    order_states: dict[str, OrderState] = {}
    offer_in_flight: dict[str, int] = {}
    grant_ids: list[str] = []
    fill_orders: list[Order] = []
    fill_offers: list[Offer] = []
    fill_quantities: list[int] = []
    fill_clear_ids: list[int] = []
    fill_prices: list[int] = []
    fill_ats: list[datetime] = []
    fill_counts: list[int] = []
    for item in clearings:
        clearing = item.clearing
        assert clearing.price is not None or not clearing.fills
        fill_counts.append(len(clearing.fills))
        for idx, fill in enumerate(clearing.fills):
            assert clearing.price is not None
            order = active_orders[fill.order_id]
            offer = live_offers[fill.offer_id]
            current_state = order_states.get(fill.order_id, order.state)
            order_states[fill.order_id] = current_state.filled(fill.quantity)
            offer_in_flight[fill.offer_id] = (
                offer_in_flight.get(fill.offer_id, offer.in_flight) + fill.quantity
            )
            # The id ends in a random part of sixteen bytes. The credit
            # ledger remembers a grant's payment by this id for ever, and
            # the round number and the fill number alone would repeat if
            # this database were restored to an earlier moment: its round
            # counter goes back.
            grant_ids.append(
                f"grant-{item.round_info.clear_id:019d}-{idx:07d}-{secrets.token_hex(16)}"
            )
            fill_orders.append(order)
            fill_offers.append(offer)
            fill_quantities.append(fill.quantity)
            fill_clear_ids.append(item.round_info.clear_id)
            fill_prices.append(clearing.price)
            fill_ats.append(item.at)

    grants: list[Grant] = []
    if grant_ids:
        order_ids = [order.order_id for order in fill_orders]
        offer_ids = [offer.offer_id for offer in fill_offers]
        grant_rows = conn.execute(
            """
            INSERT INTO auction_grants (
                grant_id, clear_id, grade, order_id, buyer, offer_id, seller,
                quantity, price, status, created_at, updated_at
            )
            SELECT v.grant_id, v.clear_id, %s, v.order_id, v.buyer, v.offer_id, v.seller,
                   v.quantity, v.price, 'offered', v.at, v.at
            FROM unnest(%s::text[], %s::bigint[], %s::text[], %s::text[], %s::text[], %s::text[],
                        %s::integer[], %s::bigint[], %s::timestamptz[]) WITH ORDINALITY
                AS v(grant_id, clear_id, order_id, buyer, offer_id, seller, quantity, price, at, ord)
            ORDER BY v.ord
            RETURNING grant_id, clear_id, grade, order_id, buyer, offer_id, seller,
                      quantity, price, status, claimed_by, lease_expires_at,
                      delivered_quantity, weighted_tokens, charged_microdollars,
                      created_at, updated_at
            """,
            [
                grade,
                grant_ids,
                fill_clear_ids,
                order_ids,
                [order.owner for order in fill_orders],
                offer_ids,
                [offer.owner for offer in fill_offers],
                fill_quantities,
                fill_prices,
                fill_ats,
            ],
        ).fetchall()
        by_id = {str(row[0]): _grant_from_row(row) for row in grant_rows}
        assert len(by_id) == len(grant_ids)
        grants = [by_id[grant_id] for grant_id in grant_ids]
        conn.execute(
            """
            INSERT INTO auction_events (at, kind, grade, order_id, offer_id, clear_id, grant_id, detail)
            SELECT v.at, 'grant_created', %s, v.order_id, v.offer_id, v.clear_id, v.grant_id,
                   jsonb_build_object('quantity', v.quantity, 'price', v.price)
            FROM unnest(%s::timestamptz[], %s::text[], %s::text[], %s::bigint[], %s::text[],
                        %s::integer[], %s::bigint[]) WITH ORDINALITY
                AS v(at, order_id, offer_id, clear_id, grant_id, quantity, price, ord)
            ORDER BY v.ord
            """,
            [
                grade,
                fill_ats,
                order_ids,
                offer_ids,
                fill_clear_ids,
                grant_ids,
                fill_quantities,
                fill_prices,
            ],
        )

    last_at = max(item.at for item in clearings)
    if order_states:
        ids = sorted(order_states)
        order_at = {
            fill.order_id: item.at for item in clearings for fill in item.clearing.fills
        }
        conn.execute(
            """
            UPDATE auction_orders AS o
            SET status = v.status,
                open_quantity = v.open_quantity,
                granted_quantity = v.granted_quantity,
                done_quantity = v.done_quantity,
                updated_at = v.at
            FROM unnest(%s::text[], %s::text[], %s::integer[], %s::integer[], %s::integer[],
                        %s::timestamptz[])
                AS v(order_id, status, open_quantity, granted_quantity, done_quantity, at)
            WHERE o.order_id = v.order_id
            """,
            [
                ids,
                [order_states[i].status.value for i in ids],
                [order_states[i].open for i in ids],
                [order_states[i].granted for i in ids],
                [order_states[i].done for i in ids],
                [order_at[i] for i in ids],
            ],
        )

    if offer_in_flight:
        ids = sorted(offer_in_flight)
        for offer_id in ids:
            free_capacity(live_offers[offer_id].max_concurrency, offer_in_flight[offer_id])
        conn.execute(
            """
            UPDATE auction_offers AS f
            SET in_flight = v.in_flight, updated_at = %s
            FROM unnest(%s::text[], %s::integer[]) AS v(offer_id, in_flight)
            WHERE f.offer_id = v.offer_id
            """,
            [last_at, ids, [offer_in_flight[i] for i in ids]],
        )

    grants_by_clear: list[list[Grant]] = []
    start = 0
    details: list[Jsonb] = []
    for item, count in zip(clearings, fill_counts, strict=True):
        grants_by_clear.append(grants[start : start + count])
        start += count
        clearing = item.clearing
        round_detail: dict[str, Any] = {
            "index_level": index_level,
            "price": clearing.price,
            "volume": clearing.volume,
            "demand_at_price": clearing.demand_at_price,
            "supply_at_price": clearing.supply_at_price,
            "grants": count,
            "expired_orders": item.expired_orders,
            "self_match_blocked": list(clearing.self_match_blocked),
        }
        if item.solo:
            round_detail["solo"] = True
        details.append(Jsonb(round_detail))
    conn.execute(
        """
        INSERT INTO auction_events (at, kind, grade, clear_id, detail)
        SELECT v.at, 'round_cleared', %s, v.clear_id, v.detail
        FROM unnest(%s::timestamptz[], %s::bigint[], %s::jsonb[]) WITH ORDINALITY
            AS v(at, clear_id, detail, ord)
        ORDER BY v.ord
        """,
        [
            grade,
            [item.at for item in clearings],
            [item.round_info.clear_id for item in clearings],
            details,
        ],
    )
    return grants_by_clear, order_states


def _insert_solo_clears(
    conn: psycopg.Connection[Any],
    *,
    grade: str,
    cleared_at: datetime,
    index_level: int | None,
    clearings: Sequence[Clearing],
    max_attempts: int = 1_000,
) -> list[Round]:
    """Insert one ``auction_clears`` row for each solo clearing, in the order given.

    A grade's rounds need distinct timestamps: the clearings take
    ``cleared_at``, ``cleared_at`` + 1us, and so on, and any that collides with
    an existing round moves on past the timestamps tried so far. One statement
    per attempt, whatever the number of clearings."""
    rounds: list[Round | None] = [None] * len(clearings)
    pending = list(range(len(clearings)))
    offset = 0
    for _ in range(max_attempts):
        if not pending:
            break
        candidates = [
            cleared_at + timedelta(microseconds=offset + step) for step in range(len(pending))
        ]
        chosen = [clearings[i] for i in pending]
        rows = conn.execute(
            """
            INSERT INTO auction_clears (
                grade, cleared_at, index_level, price, volume,
                demand_at_price, supply_at_price
            )
            SELECT %s, v.cleared_at, %s, v.price, v.volume, v.demand_at_price, v.supply_at_price
            FROM unnest(%s::timestamptz[], %s::bigint[], %s::bigint[], %s::bigint[],
                        %s::bigint[]) WITH ORDINALITY
                AS v(cleared_at, price, volume, demand_at_price, supply_at_price, ord)
            ORDER BY v.ord
            ON CONFLICT (grade, cleared_at) DO NOTHING
            RETURNING clear_id, grade, cleared_at, index_level, price, volume,
                      demand_at_price, supply_at_price
            """,
            [
                grade,
                index_level,
                candidates,
                [clearing.price for clearing in chosen],
                [clearing.volume for clearing in chosen],
                [clearing.demand_at_price for clearing in chosen],
                [clearing.supply_at_price for clearing in chosen],
            ],
        ).fetchall()
        inserted = {round_info.cleared_at: round_info for round_info in map(_round_from_row, rows)}
        still: list[int] = []
        for candidate, index in zip(candidates, pending, strict=True):
            round_info = inserted.get(_to_utc(candidate))
            if round_info is None:
                still.append(index)
            else:
                rounds[index] = round_info
        offset += len(pending)
        pending = still
    if pending:
        raise ConflictError(f"grade {grade!r} could not allocate a unique clear timestamp")
    return [round_info for round_info in rounds if round_info is not None]


@contextmanager
def _translate_instant_lock_timeout(order_id: str) -> Iterator[None]:
    """Translate PostgreSQL ``LockNotAvailable`` from ``fill_instant`` into ``ConflictError``."""
    try:
        yield
    except errors.LockNotAvailable as exc:
        raise ConflictError(
            f"solo round for order {order_id!r} timed out waiting for locks"
        ) from exc


def _check_idempotent_order(
    existing: Order,
    *,
    grade: str,
    owner: str,
    batch_id: str,
    limit_price: int,
    limit_bps: int | None,
    lifetime_seconds: int,
    on_deadline: OnDeadline,
    quantity: int,
    hold_microdollars: int,
    api_key_hash: str,
) -> Order:
    expected = (
        grade,
        owner,
        batch_id,
        api_key_hash,
        limit_price,
        limit_bps,
        timedelta(seconds=lifetime_seconds),
        on_deadline,
        quantity,
        hold_microdollars,
    )
    actual = (
        existing.grade,
        existing.owner,
        existing.batch_id,
        existing.api_key_hash,
        existing.limit_price,
        existing.limit_bps,
        existing.deadline - existing.created_at,
        existing.on_deadline,
        existing.state.quantity,
        existing.hold_microdollars,
    )
    if actual != expected:
        raise ConflictError(f"order {existing.order_id!r} already exists with different parameters")
    return existing


# --- AuctionBook -------------------------------------------------------------


class AuctionBook:
    """Transactional order book for the token auction on PostgreSQL.

    When ``auction_fence`` marks the book stopped, or when the fence table or
    row is missing, every method that could move work or money refuses with
    ``BookStopped`` at the start of its transaction: placing, resuming, lifting
    suspension on, or changing offers; placing, answering holds for, or
    canceling orders; running rounds or solo Instant fills; claiming, renewing,
    settling, or lapsing
    grants; and reading or marking pending ledger instructions. Refusing
    pending ledger reads keeps the ledger worker from moving money while the
    book may have lost history. Schema setup, grade changes, actions that only
    take capacity away (pausing, suspending, or withdrawing an offer), and all
    other readers still run while the book is stopped.
    """

    def __init__(
        self,
        pool: ConnectionPool[Any],
        *,
        max_round_total: int = MAX_ROUND_TOTAL,
        offerable_now: Callable[[], Collection[tuple[str, str, str]]] | None = None,
        key_budgets: bool = False,
    ) -> None:
        """``offerable_now``, when given, returns the ``(grade, provider, model)``
        triples that may be sold right now (``token_auction.offerable``). A live
        offer outside it is left out of matching, untouched: the grade lists
        follow the index every day, so a model can leave a grade while its offer
        is live, and it matches again if the model returns."""
        _require_bounded_int(max_round_total, "max_round_total", minimum=1, maximum=MAX_ROUND_TOTAL)
        self._pool = pool
        self._max_round_total = max_round_total
        self._offerable_now = offerable_now
        self._key_budgets = key_budgets
        self._instant_column_seen = False

    def _matchable(self, live_offers: dict[str, Offer]) -> dict[str, Offer]:
        """The live offers that may sell today (see ``offerable_now``)."""
        if self._offerable_now is None:
            return live_offers
        allowed = self._offerable_now()
        kept = {
            offer_id: offer
            for offer_id, offer in live_offers.items()
            if (offer.grade, offer.provider, offer.model) in allowed
        }
        if len(kept) != len(live_offers):
            logger.info(
                "auction_book.offers_outside_grade left_out=%d",
                len(live_offers) - len(kept),
            )
        return kept

    def _has_instant_column(self, conn: psycopg.Connection[Any]) -> bool:
        """Whether ``auction_orders`` has its ``instant`` column yet.

        The schema job adds it; releases do not run that job, so code that
        uses the column can be serving before it exists. Until then the book
        does without it: orders are placed without the flag, the Instant floor
        counts every open order, and each solo step matches only its own
        order. Asks the catalog on each call until the column is seen, then
        never again: a column, once added, stays."""
        if self._instant_column_seen:
            return True
        row = conn.execute(_INSTANT_COLUMN_SQL).fetchone()
        if row is not None and bool(row[0]):
            self._instant_column_seen = True
        return self._instant_column_seen

    def key_holds_ready(self) -> bool:
        """Whether orders are held against their keys: ``key_budgets`` is on
        and the exchange database has the guard that keeps a book predating
        key holds from releasing such an order (``_has_release_guard``)."""
        if not self._key_budgets:
            return False
        with self._pool.connection() as conn:
            return self._has_release_guard(conn)

    def _has_release_guard(self, conn: psycopg.Connection[Any], *, hold_lock: bool = False) -> bool:
        """Whether the outbox has its ``auction_ledger_outbox_release_names_its_hold``
        trigger, firing for ordinary sessions (enabled, or enabled always; not
        disabled, nor kept for replication sessions only).

        The schema job installs it; releases do not run that job. Without it
        an older book could write a plain release for a keyed order, which an
        older worker would apply without closing the key side, so without it
        the book holds every order against the workspace only (and the control
        plane refuses keys with limits, as with the setting off). Asked on
        every keyed order, in its transaction: a trigger disabled later stops
        new key holds at once. It must stay enabled while keyed orders are
        open, since it guards their releases.

        With ``hold_lock`` (placement) the outbox's ROW EXCLUSIVE lock, which
        the hold's insert takes anyway, is taken first: changing a trigger
        needs a lock that conflicts with it, so no trigger change can commit
        between this check and the insert; one already waiting goes first."""
        if hold_lock:
            conn.execute("LOCK TABLE auction_ledger_outbox IN ROW EXCLUSIVE MODE")
        row = conn.execute(_RELEASE_GUARD_SQL).fetchone()
        if row is not None and bool(row[0]):
            return True
        logger.error("auction_book.key_holds_waiting_for_schema")
        return False

    # 1. Schema and grades ----------------------------------------------------

    def apply_schema(self) -> None:
        """Apply ``schema.sql`` idempotently, the file in one transaction.

        A book made before ``auction_orders.instant`` first gains the column,
        in a transaction of its own that commits before the file runs: adding
        a column takes an ``ACCESS EXCLUSIVE`` lock on the table, which stops
        its readers too, so it waits at most ``INSTANT_COLUMN_LOCK_TIMEOUT`` for that lock
        (raising ``psycopg.errors.LockNotAvailable`` and changing nothing),
        and does not hold it while the file builds the column's index. A book
        that has the column, or has no ``auction_orders`` yet, skips the step
        after one catalog read, without taking any lock on the table."""
        with self._pool.connection() as conn:
            with conn.transaction():
                missing = conn.execute(_INSTANT_COLUMN_MISSING_SQL).fetchone()
                if missing is not None and bool(missing[0]):
                    conn.execute(
                        "SELECT set_config('lock_timeout', %s, true)",
                        [INSTANT_COLUMN_LOCK_TIMEOUT],
                    )
                    conn.execute(_ADD_INSTANT_COLUMN_SQL)
            with conn.transaction():
                conn.execute(_SCHEMA_SQL)

    def book_id(self) -> str:
        """Return this exchange database's 12-hex-character identity."""
        with self._pool.connection() as conn, conn.transaction():
            row = conn.execute(
                "SELECT book_id FROM auction_book_identity WHERE singleton"
            ).fetchone()
            if row is None:
                raise NotFoundError("auction_book_identity row is missing")
            return str(row[0])

    def add_grade(self, grade: str) -> Grade:
        """Register a tradable capability grade."""
        _require_identifier(grade, "grade")
        with self._pool.connection() as conn, conn.transaction():
            row = conn.execute(
                """
                INSERT INTO auction_grades (grade)
                VALUES (%s)
                ON CONFLICT (grade) DO NOTHING
                RETURNING grade, halted, halted_reason, last_cleared_at
                """,
                [grade],
            ).fetchone()
            if row is None:
                raise ConflictError(f"grade {grade!r} already exists")
            _append_event(conn, kind="grade_added", grade=grade)
            return _grade_from_row(row)

    def halt_grade(self, grade: str, reason: str = "") -> Grade:
        """Halt a grade: refuses new orders and skips clearing (expiry still runs).

        Idempotent on an already-halted grade: returns the existing grade
        unchanged, keeping the first halt's reason and writing no second
        ``grade_halted`` event.
        """
        _require_identifier(grade, "grade")
        _require_free_text(reason, "reason")
        with self._pool.connection() as conn, conn.transaction():
            existing = conn.execute(
                """
                SELECT grade, halted, halted_reason, last_cleared_at
                FROM auction_grades
                WHERE grade = %s
                FOR NO KEY UPDATE
                """,
                [grade],
            ).fetchone()
            if existing is None:
                raise NotFoundError(f"grade {grade!r} does not exist")
            grade_info = _grade_from_row(existing)
            if grade_info.halted:
                return grade_info
            row = conn.execute(
                """
                UPDATE auction_grades
                SET halted = true, halted_reason = %s
                WHERE grade = %s
                RETURNING grade, halted, halted_reason, last_cleared_at
                """,
                [reason, grade],
            ).fetchone()
            assert row is not None
            _append_event(conn, kind="grade_halted", grade=grade, detail={"reason": reason})
            return _grade_from_row(row)

    def resume_grade(self, grade: str) -> Grade:
        """Lift a halt on a grade and clear its halt reason.

        Idempotent on a grade that is not halted: does nothing, returns the
        existing grade unchanged, and writes no ``grade_resumed`` event.
        """
        _require_identifier(grade, "grade")
        with self._pool.connection() as conn, conn.transaction():
            existing = conn.execute(
                """
                SELECT grade, halted, halted_reason, last_cleared_at
                FROM auction_grades
                WHERE grade = %s
                FOR NO KEY UPDATE
                """,
                [grade],
            ).fetchone()
            if existing is None:
                raise NotFoundError(f"grade {grade!r} does not exist")
            grade_info = _grade_from_row(existing)
            if not grade_info.halted:
                return grade_info
            row = conn.execute(
                """
                UPDATE auction_grades
                SET halted = false, halted_reason = ''
                WHERE grade = %s
                RETURNING grade, halted, halted_reason, last_cleared_at
                """,
                [grade],
            ).fetchone()
            assert row is not None
            _append_event(conn, kind="grade_resumed", grade=grade)
            return _grade_from_row(row)

    # 2. Offers ---------------------------------------------------------------

    def place_offer(
        self,
        *,
        offer_id: str,
        grade: str,
        owner: str,
        provider: str,
        model: str,
        max_concurrency: int,
        limit_price: int | None = None,
        limit_bps: int | None = None,
        reveal_provider: bool = False,
        activate_on_create: bool = False,
    ) -> Offer:
        """Place a paused offer, optionally activating only the row just inserted."""
        _require_identifier(offer_id, "offer_id")
        _require_identifier(grade, "grade")
        _require_identifier(owner, "owner")
        _require_identifier(provider, "provider")
        _require_identifier(model, "model")
        _validate_offer_limit(limit_price, limit_bps)
        _validate_offer_concurrency(max_concurrency)
        _require_bool(reveal_provider, "reveal_provider")
        _require_bool(activate_on_create, "activate_on_create")

        with self._pool.connection() as conn, conn.transaction():
            _require_running(conn)
            grade_row = conn.execute(
                "SELECT halted FROM auction_grades WHERE grade = %s",
                [grade],
            ).fetchone()
            if grade_row is None:
                raise NotFoundError(f"grade {grade!r} does not exist")
            if activate_on_create:
                if grade_row[0]:
                    raise RuleError("cannot activate an offer for a halted grade")
                if conn.execute(
                    """SELECT 1 FROM auction_offers WHERE provider = %s
                       AND status IN ('suspended', 'paused') LIMIT 1""",
                    [provider],
                ).fetchone():
                    raise RuleError("review existing provider holds before activation")
            try:
                row = conn.execute(
                    """
                    INSERT INTO auction_offers (
                        offer_id, grade, owner, provider, model,
                        limit_price, limit_bps, max_concurrency, reveal_provider,
                        created_at, updated_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, now(), now())
                    RETURNING offer_id, grade, owner, provider, model, status, paused_for,
                              limit_price, limit_bps, max_concurrency, in_flight, reveal_provider,
                              sequence, created_at, updated_at
                    """,
                    [
                        offer_id,
                        grade,
                        owner,
                        provider,
                        model,
                        limit_price,
                        limit_bps,
                        max_concurrency,
                        reveal_provider,
                    ],
                ).fetchone()
            except errors.UniqueViolation as exc:
                constraint = exc.diag.constraint_name
                if constraint == "auction_offers_pkey":
                    raise ConflictError(f"offer {offer_id!r} already exists") from exc
                if constraint == "auction_offers_one_per_model":
                    raise ConflictError(
                        f"provider {provider!r} already has an active offer for model "
                        f"{model!r} in grade {grade!r}"
                    ) from exc
                raise
            assert row is not None
            offer = _offer_from_row(row)
            _append_event(
                conn,
                kind="offer_placed",
                grade=grade,
                offer_id=offer_id,
                detail={
                    "provider": provider,
                    "model": model,
                    "limit_price": limit_price,
                    "limit_bps": limit_bps,
                    "max_concurrency": max_concurrency,
                },
            )
            return self._activate(conn, offer) if activate_on_create else offer

    def resume_offer(self, offer_id: str) -> Offer:
        """Make a paused offer live, clearing any pause cause."""
        _require_identifier(offer_id, "offer_id")
        with self._pool.connection() as conn, conn.transaction():
            _require_running(conn)
            offer = _lock_offer(conn, offer_id)
            if offer.status is OfferStatus.WITHDRAWN:
                raise RuleError(f"withdrawn offer {offer_id!r} cannot be resumed")
            if offer.status is OfferStatus.SUSPENDED:
                raise RuleError(
                    f"suspended offer {offer_id!r} cannot be resumed until its suspension is lifted"
                )
            if offer.status is OfferStatus.LIVE:
                return offer
            return self._activate(conn, offer)

    @staticmethod
    def _activate(conn: psycopg.Connection[Any], offer: Offer) -> Offer:
        row = conn.execute(
            """
            UPDATE auction_offers
            SET status = 'live', paused_for = '', updated_at = now()
            WHERE offer_id = %s AND status = 'paused'
            RETURNING offer_id, grade, owner, provider, model, status, paused_for,
                      limit_price, limit_bps, max_concurrency, in_flight, reveal_provider,
                      sequence, created_at, updated_at
            """,
            [offer.offer_id],
        ).fetchone()
        if row is None:
            raise ConflictError("expected a paused offer")
        _append_event(conn, kind="offer_resumed", grade=offer.grade, offer_id=offer.offer_id)
        return _offer_from_row(row)

    def pause_offer(
        self,
        offer_id: str,
        *,
        paused_for: str = "",
        only_if: Callable[[psycopg.Connection[Any], Offer], bool] | None = None,
    ) -> Offer:
        """Pause an offer (by provider with ``paused_for=''`` or exchange for overload errors).

        When ``only_if`` is given, it is called once inside the transaction right
        after the offer row is locked and before any status check or change, with
        the transaction's connection and the locked ``Offer``. If it returns
        false, the method returns the offer as it is and writes nothing (no error,
        including for a withdrawn or suspended offer). If it returns true, pausing
        proceeds as usual. If it raises, the transaction rolls back and the
        exception propagates. Whatever the callback writes through the connection
        commits or rolls back with the pause.

        When a live offer becomes paused, one Sentry error is sent after the
        pause commits (``alerts.report_offer_turned_off``). It calls an error
        pause a cooldown only when, inside this transaction, the offer has a
        dated pause for its current live period (``cooldown.has_timed_pause``,
        written by the overload watch's ``only_if``), and names the HTTP
        statuses that pause row records (``cooldown.pause_cause``).
        """
        _require_identifier(offer_id, "offer_id")
        _require_free_text(paused_for, "paused_for")
        if paused_for not in ("", OFFER_PAUSED_FOR_ERRORS):
            raise RuleError(
                f"paused_for must be '' or {OFFER_PAUSED_FOR_ERRORS!r}, got {paused_for!r}"
            )
        with self._pool.connection() as conn, conn.transaction():
            offer = _lock_offer(conn, offer_id)
            if only_if is not None and not only_if(conn, offer):
                return offer
            if offer.status is OfferStatus.WITHDRAWN:
                raise RuleError(f"withdrawn offer {offer_id!r} cannot be paused")
            if offer.status is OfferStatus.SUSPENDED:
                raise RuleError(f"suspended offer {offer_id!r} cannot be paused")
            if offer.status is OfferStatus.PAUSED:
                if paused_for != offer.paused_for and (
                    paused_for == OFFER_PAUSED_FOR_ERRORS or cooldown.has_timed_pause(conn, offer_id)
                ):
                    row = conn.execute(
                        """
                        UPDATE auction_offers
                        SET paused_for = %s, updated_at = now()
                        WHERE offer_id = %s
                        RETURNING offer_id, grade, owner, provider, model, status, paused_for,
                                  limit_price, limit_bps, max_concurrency, in_flight, reveal_provider,
                                  sequence, created_at, updated_at
                        """,
                        [paused_for, offer_id],
                    ).fetchone()
                    assert row is not None
                    _append_event(
                        conn,
                        kind="offer_paused",
                        grade=offer.grade,
                        offer_id=offer_id,
                        detail={"paused_for": paused_for},
                    )
                    return _offer_from_row(row)
                return offer
            row = conn.execute(
                """
                UPDATE auction_offers
                SET status = 'paused', paused_for = %s, updated_at = now()
                WHERE offer_id = %s
                RETURNING offer_id, grade, owner, provider, model, status, paused_for,
                          limit_price, limit_bps, max_concurrency, in_flight, reveal_provider,
                          sequence, created_at, updated_at
                """,
                [paused_for, offer_id],
            ).fetchone()
            assert row is not None
            _append_event(
                conn,
                kind="offer_paused",
                grade=offer.grade,
                offer_id=offer_id,
                detail={"paused_for": paused_for},
            )
            paused = _offer_from_row(row)
            timed_cooldown = paused_for == OFFER_PAUSED_FOR_ERRORS and cooldown.has_timed_pause(
                conn, offer_id
            )
            cause = (
                cooldown.pause_cause(conn, offer_id)
                if paused_for == OFFER_PAUSED_FOR_ERRORS
                else None
            )
        report_offer_turned_off(offer, paused, timed_cooldown=timed_cooldown, cause=cause)
        return paused

    def suspend_offer(self, offer_id: str) -> Offer:
        """Suspend an offer by exchange decision.

        When a live offer is suspended, one Sentry error is sent after the
        suspension commits (``alerts.report_offer_turned_off``).
        """
        _require_identifier(offer_id, "offer_id")
        with self._pool.connection() as conn, conn.transaction():
            offer = _lock_offer(conn, offer_id)
            if offer.status is OfferStatus.WITHDRAWN:
                raise RuleError(f"withdrawn offer {offer_id!r} cannot be suspended")
            if offer.status is OfferStatus.SUSPENDED:
                return offer
            row = conn.execute(
                """
                UPDATE auction_offers
                SET status = 'suspended', paused_for = '', updated_at = now()
                WHERE offer_id = %s
                RETURNING offer_id, grade, owner, provider, model, status, paused_for,
                          limit_price, limit_bps, max_concurrency, in_flight, reveal_provider,
                          sequence, created_at, updated_at
                """,
                [offer_id],
            ).fetchone()
            assert row is not None
            _append_event(conn, kind="offer_suspended", grade=offer.grade, offer_id=offer_id)
            suspended = _offer_from_row(row)
        report_offer_turned_off(offer, suspended)
        return suspended

    def lift_offer_suspension(self, offer_id: str) -> Offer:
        """Lift an exchange suspension, returning the offer to paused."""
        _require_identifier(offer_id, "offer_id")
        with self._pool.connection() as conn, conn.transaction():
            _require_running(conn)
            offer = _lock_offer(conn, offer_id)
            if offer.status is OfferStatus.WITHDRAWN:
                raise RuleError(f"withdrawn offer {offer_id!r} cannot be revived")
            if offer.status is not OfferStatus.SUSPENDED:
                raise RuleError(
                    f"offer {offer_id!r} is not suspended (status is {offer.status.value})"
                )
            row = conn.execute(
                """
                UPDATE auction_offers
                SET status = 'paused', paused_for = '', updated_at = now()
                WHERE offer_id = %s
                RETURNING offer_id, grade, owner, provider, model, status, paused_for,
                          limit_price, limit_bps, max_concurrency, in_flight, reveal_provider,
                          sequence, created_at, updated_at
                """,
                [offer_id],
            ).fetchone()
            assert row is not None
            _append_event(
                conn, kind="offer_suspension_lifted", grade=offer.grade, offer_id=offer_id
            )
            return _offer_from_row(row)

    def withdraw_offer(self, offer_id: str) -> Offer:
        """Permanently withdraw an offer; its row stays for existing grants.

        When a live offer is withdrawn, one Sentry error is sent after the
        withdrawal commits (``alerts.report_offer_turned_off``).
        """
        _require_identifier(offer_id, "offer_id")
        with self._pool.connection() as conn, conn.transaction():
            offer = _lock_offer(conn, offer_id)
            if offer.status is OfferStatus.WITHDRAWN:
                return offer
            row = conn.execute(
                """
                UPDATE auction_offers
                SET status = 'withdrawn', paused_for = '', updated_at = now()
                WHERE offer_id = %s
                RETURNING offer_id, grade, owner, provider, model, status, paused_for,
                          limit_price, limit_bps, max_concurrency, in_flight, reveal_provider,
                          sequence, created_at, updated_at
                """,
                [offer_id],
            ).fetchone()
            assert row is not None
            _append_event(conn, kind="offer_withdrawn", grade=offer.grade, offer_id=offer_id)
            withdrawn = _offer_from_row(row)
        report_offer_turned_off(offer, withdrawn)
        return withdrawn

    def change_offer_limit(
        self,
        offer_id: str,
        *,
        limit_price: int | None = None,
        limit_bps: int | None = None,
    ) -> Offer:
        """Change an offer's limit price or peg, assigning a new arrival sequence."""
        _require_identifier(offer_id, "offer_id")
        _validate_offer_limit(limit_price, limit_bps)
        with self._pool.connection() as conn, conn.transaction():
            _require_running(conn)
            offer = _lock_offer(conn, offer_id)
            if offer.status is OfferStatus.WITHDRAWN:
                raise RuleError(f"withdrawn offer {offer_id!r} cannot change its limit")
            row = conn.execute(
                """
                UPDATE auction_offers
                SET limit_price = %s,
                    limit_bps = %s,
                    sequence = nextval('auction_arrival_seq'),
                    updated_at = now()
                WHERE offer_id = %s
                RETURNING offer_id, grade, owner, provider, model, status, paused_for,
                          limit_price, limit_bps, max_concurrency, in_flight, reveal_provider,
                          sequence, created_at, updated_at
                """,
                [limit_price, limit_bps, offer_id],
            ).fetchone()
            assert row is not None
            _append_event(
                conn,
                kind="offer_limit_changed",
                grade=offer.grade,
                offer_id=offer_id,
                detail={"limit_price": limit_price, "limit_bps": limit_bps},
            )
            return _offer_from_row(row)

    def change_offer_capacity(self, offer_id: str, max_concurrency: int) -> Offer:
        """Change an offer's concurrency ceiling without changing arrival priority."""
        _require_identifier(offer_id, "offer_id")
        _validate_offer_concurrency(max_concurrency)
        with self._pool.connection() as conn, conn.transaction():
            _require_running(conn)
            offer = _lock_offer(conn, offer_id)
            if offer.status is OfferStatus.WITHDRAWN:
                raise RuleError(f"withdrawn offer {offer_id!r} cannot change its capacity")
            row = conn.execute(
                """
                UPDATE auction_offers
                SET max_concurrency = %s, updated_at = now()
                WHERE offer_id = %s
                RETURNING offer_id, grade, owner, provider, model, status, paused_for,
                          limit_price, limit_bps, max_concurrency, in_flight, reveal_provider,
                          sequence, created_at, updated_at
                """,
                [max_concurrency, offer_id],
            ).fetchone()
            assert row is not None
            _append_event(
                conn,
                kind="offer_capacity_changed",
                grade=offer.grade,
                offer_id=offer_id,
                detail={"max_concurrency": max_concurrency},
            )
            return _offer_from_row(row)

    # 3. Orders ---------------------------------------------------------------

    def place_order(
        self,
        *,
        order_id: str,
        grade: str,
        owner: str,
        batch_id: str,
        limit_price: int,
        quantity: int,
        hold_microdollars: int,
        lifetime_seconds: int,
        limit_bps: int | None = None,
        on_deadline: OnDeadline = OnDeadline.SPOT,
        api_key_hash: str = "",
        instant: bool = False,
        key_limits: bool = False,
    ) -> Order:
        """Place a new order in ``pending_new`` and enqueue its hold instruction.

        Idempotent on identical replays of ``order_id``; refuses different values
        for an existing ``order_id`` or a second order for the same ``batch_id``.
        ``order_id`` is at most ``MAX_ORDER_ID_BYTES`` UTF-8 bytes, so that the
        ledger event ids built from it fit the ledger's id columns.

        ``api_key_hash`` is the hash of the API key that placed the order
        (``ApiKey.hash``, not its lookup hash; ``""`` when there is none): text of at most
        ``MAX_API_KEY_HASH_BYTES`` UTF-8 bytes, stored on the order and returned
        with it. No rule of the auction reads it, but it is one of the order's
        parameters: a replay with a different value is a conflict.

        ``key_limits`` says the key has spend limits, so the hold must count
        against them (``key-hold:``). If it cannot, because key budgets are off
        or the trigger key holds need is not firing in this transaction, the
        placement is rolled back with ``KeyHoldUnavailable``; without
        ``key_limits`` such an order is held against the workspace only. A
        replay of an order already placed is not checked again.

        ``instant`` marks a Pool Instant order, which does not wait in the book:
        the Instant floor does not count it as a waiting bid, and any solo step
        in its grade may match it (``fill_instant``). It is stored only once
        the book has the ``instant`` column, and a replay does not compare it.

        Caller obligation: ``settle_grant`` refuses any charge that would exceed
        what is left of the order's hold (clamping the charge would break the
        schema's exact weighted-tokens-times-price constraint). The caller must
        therefore size ``hold_microdollars`` with ``pricing.order_hold_microdollars``
        over the actual requests at ``limit_price``, enforce those requests' input
        and output token ceilings (reasoning output included) when running them,
        and report only delivered usage; otherwise delivered work cannot be
        charged, the grant lapses, and the work is run again unpaid.
        """
        _require_new_order_id(order_id)
        _require_identifier(grade, "grade")
        _require_identifier(owner, "owner")
        _require_identifier(batch_id, "batch_id")
        _require_text(api_key_hash, "api_key_hash", max_bytes=MAX_API_KEY_HASH_BYTES)
        try:
            state = OrderState.received(quantity)
        except LifecycleError as exc:
            raise RuleError(str(exc)) from exc
        if limit_bps is not None:
            try:
                pegged_bid_limit(1, limit_bps, limit_price)
            except ValueError as exc:
                raise RuleError(str(exc)) from exc
        else:
            _validate_price(limit_price)
        _validate_hold(hold_microdollars)
        try:
            if not deadline_allowed(lifetime_seconds):
                raise RuleError(
                    "order lifetime must be between MIN_ORDER_DEADLINE_SECONDS and MAX_ORDER_DEADLINE_SECONDS"
                )
        except ValueError as exc:
            raise RuleError(str(exc)) from exc
        if not isinstance(on_deadline, OnDeadline):
            raise RuleError("on_deadline must be an OnDeadline member")
        _require_bool(instant, "instant")
        _require_bool(key_limits, "key_limits")

        with self._pool.connection() as conn, conn.transaction():
            _require_running(conn)
            existing = _select_order(conn, order_id)
            if existing is not None:
                return _check_idempotent_order(
                    existing,
                    grade=grade,
                    owner=owner,
                    batch_id=batch_id,
                    limit_price=limit_price,
                    limit_bps=limit_bps,
                    lifetime_seconds=lifetime_seconds,
                    on_deadline=on_deadline,
                    quantity=quantity,
                    hold_microdollars=hold_microdollars,
                    api_key_hash=api_key_hash,
                )

            grade_row = conn.execute(
                "SELECT halted, halted_reason FROM auction_grades WHERE grade = %s",
                [grade],
            ).fetchone()
            if grade_row is None:
                raise NotFoundError(f"grade {grade!r} does not exist")
            if grade_row[0]:
                reason = f": {grade_row[1]}" if grade_row[1] else ""
                raise RuleError(f"grade {grade!r} is halted{reason}")

            store_instant = instant and self._has_instant_column(conn)
            order_now = _clock_timestamp(conn)
            row = conn.execute(
                _INSERT_INSTANT_ORDER_SQL if store_instant else _INSERT_ORDER_SQL,
                [
                    order_id,
                    grade,
                    owner,
                    batch_id,
                    state.status.value,
                    limit_price,
                    limit_bps,
                    order_now,
                    lifetime_seconds,
                    on_deadline.value,
                    state.quantity,
                    state.open,
                    state.granted,
                    state.done,
                    hold_microdollars,
                    order_now,
                    order_now,
                    api_key_hash,
                ],
            ).fetchone()
            if row is None:
                concurrent = _select_order(conn, order_id)
                if concurrent is not None:
                    return _check_idempotent_order(
                        concurrent,
                        grade=grade,
                        owner=owner,
                        batch_id=batch_id,
                        limit_price=limit_price,
                        limit_bps=limit_bps,
                        lifetime_seconds=lifetime_seconds,
                        on_deadline=on_deadline,
                        quantity=quantity,
                        hold_microdollars=hold_microdollars,
                        api_key_hash=api_key_hash,
                    )
                raise ConflictError(f"batch {batch_id!r} already has an order")

            order = _order_from_row(row)
            keyed = bool(
                self._key_budgets and api_key_hash and self._has_release_guard(conn, hold_lock=True)
            )
            if key_limits and not keyed:
                # Raised inside the transaction: the order row goes with it.
                raise KeyHoldUnavailable("this order cannot be held against its key's limits")
            conn.execute(
                """
                INSERT INTO auction_ledger_outbox (kind, order_id, amount_microdollars, idempotency_key, created_at)
                VALUES ('hold', %s, %s, %s, %s)
                """,
                # The name belongs to the immutable instruction, not live key
                # settings (key_hold_idempotency_key).
                [
                    order_id,
                    hold_microdollars,
                    key_hold_idempotency_key(order_id) if keyed else f"hold:{order_id}",
                    order_now,
                ],
            )
            _append_event(
                conn,
                kind="order_placed",
                grade=grade,
                order_id=order_id,
                detail={
                    "batch_id": batch_id,
                    "quantity": quantity,
                    "limit_price": limit_price,
                    "limit_bps": limit_bps,
                    "hold_microdollars": hold_microdollars,
                    "on_deadline": on_deadline.value,
                },
                at=order_now,
            )
            return order

    # 4. Hold answer ----------------------------------------------------------

    def record_hold_result(self, order_id: str, *, refused: bool = False) -> Order:
        """Record the ledger's final answer to an order's hold instruction.

        Idempotent on matching replays; refuses a conflicting replay.
        """
        _require_identifier(order_id, "order_id")
        _require_bool(refused, "refused")

        with self._pool.connection() as conn, conn.transaction():
            _require_running(conn)
            order = _lock_order(conn, order_id)
            hold_row = conn.execute(
                """
                SELECT outbox_id, kind, order_id, grant_id, amount_microdollars,
                       provider_microdollars, fee_microdollars, idempotency_key,
                       created_at, applied_at, refused
                FROM auction_ledger_outbox
                WHERE order_id = %s AND kind = 'hold'
                FOR UPDATE
                """,
                [order_id],
            ).fetchone()
            # Every order is inserted in the same transaction as its hold outbox
            # row (which is append-only), so _lock_order succeeding guarantees
            # the hold row exists.
            assert hold_row is not None
            hold = _outbox_from_row(hold_row)

            if hold.applied_at is not None:
                if hold.refused != refused:
                    previous = "refused" if hold.refused else "accepted"
                    raise ConflictError(
                        f"hold for order {order_id!r} was already recorded as {previous}"
                    )
                return order

            conn.execute(
                """
                UPDATE auction_ledger_outbox
                SET applied_at = now(), refused = %s
                WHERE outbox_id = %s
                """,
                [refused, hold.outbox_id],
            )

            if order.state.status is OrderStatus.PENDING_NEW:
                new_state = order.state.rejected() if refused else order.state.funded()
                updated = conn.execute(
                    """
                    UPDATE auction_orders
                    SET status = %s,
                        open_quantity = %s,
                        granted_quantity = %s,
                        done_quantity = %s,
                        updated_at = now()
                    WHERE order_id = %s
                    RETURNING order_id, grade, owner, batch_id, status, limit_price, limit_bps,
                              deadline, on_deadline, quantity, open_quantity, granted_quantity,
                              done_quantity, hold_microdollars, charged_microdollars, sequence,
                              created_at, updated_at, api_key_hash
                    """,
                    [
                        new_state.status.value,
                        new_state.open,
                        new_state.granted,
                        new_state.done,
                        order_id,
                    ],
                ).fetchone()
                assert updated is not None
                order = _order_from_row(updated)
                if new_state.is_final:
                    _insert_release(
                        conn,
                        order_id=order_id,
                        hold_microdollars=order.hold_microdollars,
                        charged_microdollars=order.charged_microdollars,
                    )
                _append_event(
                    conn,
                    kind="order_rejected" if refused else "order_funded",
                    grade=order.grade,
                    order_id=order_id,
                    detail={"refused": refused},
                )
                return order

            # An order canceled before its hold was answered stays canceled;
            # its release instruction was already written when it was canceled.
            _append_event(
                conn,
                kind="hold_answered_after_cancel",
                grade=order.grade,
                order_id=order_id,
                detail={"refused": refused, "status": order.state.status.value},
            )
            return order

    # 5. Cancel order ---------------------------------------------------------

    def cancel_order(self, order_id: str) -> Order:
        """Cancel an order: closes open work immediately and leaves granted work to settle or lapse."""
        _require_identifier(order_id, "order_id")
        with self._pool.connection() as conn, conn.transaction():
            _require_running(conn)
            order = _lock_order(conn, order_id)
            try:
                new_state = order.state.canceled()
            except LifecycleError as exc:
                raise RuleError(str(exc)) from exc
            closed_open = order.state.open
            updated = conn.execute(
                """
                UPDATE auction_orders
                SET status = %s,
                    open_quantity = %s,
                    granted_quantity = %s,
                    done_quantity = %s,
                    updated_at = now()
                WHERE order_id = %s
                RETURNING order_id, grade, owner, batch_id, status, limit_price, limit_bps,
                          deadline, on_deadline, quantity, open_quantity, granted_quantity,
                          done_quantity, hold_microdollars, charged_microdollars, sequence,
                          created_at, updated_at, api_key_hash
                """,
                [
                    new_state.status.value,
                    new_state.open,
                    new_state.granted,
                    new_state.done,
                    order_id,
                ],
            ).fetchone()
            assert updated is not None
            result = _order_from_row(updated)
            if new_state.is_final:
                _insert_release(
                    conn,
                    order_id=order_id,
                    hold_microdollars=result.hold_microdollars,
                    charged_microdollars=result.charged_microdollars,
                )
            _append_event(
                conn,
                kind="order_canceled",
                grade=result.grade,
                order_id=order_id,
                detail={"closed_open": closed_open, "granted_remaining": new_state.granted},
            )
            return result

    # 6. Run a round ----------------------------------------------------------

    def run_round(
        self,
        grade: str,
        *,
        index_level: int | None = None,
        once_per_minute: bool = False,
    ) -> RoundResult:
        """Expire past-deadline open orders for ``grade`` and clear one round if not halted.

        Locks the grade row ``FOR NO KEY UPDATE NOWAIT`` so a second concurrent
        matcher fails fast with ``ConflictError`` while new orders and offers
        remain unblocked.

        On an unhalted grade that has cleared before, if the post-lock database
        clock reading ``now`` is at or behind ``last_cleared_at``
        (``now <= last_cleared_at``), raises ``ConflictError`` before
        ``once_per_minute`` is considered. Otherwise, when
        ``once_per_minute=True`` and ``now`` lies in the same UTC calendar
        minute as ``last_cleared_at`` (both aware timestamps converted to UTC
        and truncated to the minute, independent of the session time zone),
        writes nothing, expires no orders, emits no outbox rows, and returns a
        refused ``RoundResult`` with ``too_soon=True``. Because this check runs
        under the grade lock using the post-lock clock reading, two callers
        cannot both clear the same grade in the same UTC calendar minute. A
        grade that has never cleared is not refused. Halted grades ignore both
        checks because their rounds only expire orders. With
        ``once_per_minute=False`` (the default, for tests and hand-driven
        rounds), no per-minute time rule applies.
        """
        _require_identifier(grade, "grade")
        if index_level is not None:
            _validate_index_level(index_level)
        _require_bool(once_per_minute, "once_per_minute")

        with self._pool.connection() as conn, conn.transaction():
            _require_running(conn)
            try:
                grade_row = conn.execute(
                    """
                    SELECT grade, halted, halted_reason, last_cleared_at
                    FROM auction_grades
                    WHERE grade = %s
                    FOR NO KEY UPDATE NOWAIT
                    """,
                    [grade],
                ).fetchone()
            except errors.LockNotAvailable as exc:
                raise ConflictError(
                    f"grade {grade!r} is busy (another round, halt, or resume is in progress)"
                ) from exc
            if grade_row is None:
                raise NotFoundError(f"grade {grade!r} does not exist")
            grade_info = _grade_from_row(grade_row)

            # Read the round timestamp once AFTER holding the grade lock so a
            # delayed transaction cannot backdate cleared_at, last_cleared_at,
            # new grants, or the deadline expiry cutoff.
            round_now = _clock_timestamp(conn)
            if (
                not grade_info.halted
                and grade_info.last_cleared_at is not None
                and round_now <= grade_info.last_cleared_at
            ):
                raise ConflictError(
                    f"database clock ({round_now.isoformat()}) is not later than "
                    f"grade {grade!r}'s last_cleared_at ({grade_info.last_cleared_at.isoformat()})"
                )
            if (
                once_per_minute
                and not grade_info.halted
                and grade_info.last_cleared_at is not None
                and _utc_minute(round_now) == _utc_minute(grade_info.last_cleared_at)
            ):
                minute_label = _utc_minute(grade_info.last_cleared_at).strftime("%Y-%m-%dT%H:%MZ")
                reason = (
                    f"grade {grade!r} already cleared in UTC minute {minute_label} "
                    f"(last_cleared_at={grade_info.last_cleared_at.isoformat()}, "
                    f"clock={round_now.isoformat()})"
                )
                return RoundResult(
                    round=None,
                    halted=False,
                    expired_order_ids=(),
                    grants=(),
                    self_match_blocked=(),
                    refused_reason=reason,
                    too_soon=True,
                )

            # Lock open-book orders in order_id order. On a halted grade only
            # past-deadline rows are needed; otherwise lock all open-book rows
            # so expiry and clearing operate on one consistent locked snapshot.
            if grade_info.halted:
                order_rows = conn.execute(
                    """
                    SELECT order_id, grade, owner, batch_id, status, limit_price, limit_bps,
                           deadline, on_deadline, quantity, open_quantity, granted_quantity,
                           done_quantity, hold_microdollars, charged_microdollars, sequence,
                           created_at, updated_at, api_key_hash, true AS is_expired
                    FROM auction_orders
                    WHERE grade = %s
                      AND status IN ('new', 'partially_filled')
                      AND deadline <= %s
                    ORDER BY order_id ASC
                    FOR NO KEY UPDATE
                    """,
                    [grade, round_now],
                ).fetchall()
            else:
                order_rows = conn.execute(
                    """
                    SELECT order_id, grade, owner, batch_id, status, limit_price, limit_bps,
                           deadline, on_deadline, quantity, open_quantity, granted_quantity,
                           done_quantity, hold_microdollars, charged_microdollars, sequence,
                           created_at, updated_at, api_key_hash, (deadline <= %s) AS is_expired
                    FROM auction_orders
                    WHERE grade = %s
                      AND status IN ('new', 'partially_filled')
                    ORDER BY order_id ASC
                    FOR NO KEY UPDATE
                    """,
                    [round_now, grade],
                ).fetchall()

            to_expire: list[tuple[Order, datetime]] = []
            active_orders: dict[str, Order] = {}
            for raw in order_rows:
                order = _order_from_row(raw[:-1])
                is_expired = bool(raw[-1])
                if is_expired:
                    to_expire.append((order, round_now))
                else:
                    active_orders[order.order_id] = order
            _expire_orders(conn, to_expire)
            expired_ids = [order.order_id for order, _at in to_expire]

            if grade_info.halted:
                return RoundResult(
                    round=None,
                    halted=True,
                    expired_order_ids=tuple(expired_ids),
                    grants=(),
                    self_match_blocked=(),
                )

            # Lock live offers in offer_id order.
            live_offers = self._matchable(_lock_live_offers(conn, grade))

            bids: list[Bid] = []
            for order in active_orders.values():
                bid = _order_to_bid(order, index_level=index_level)
                if bid is not None:
                    bids.append(bid)

            asks = _offers_to_asks(live_offers.values(), index_level=index_level)

            total_demand = sum(bid.quantity for bid in bids)
            total_supply = sum(ask.quantity for ask in asks)
            if total_demand > self._max_round_total or total_supply > self._max_round_total:
                reason = (
                    f"book total exceeds max_round_total ({self._max_round_total}): "
                    f"demand={total_demand}, supply={total_supply}"
                )
                _append_event(
                    conn,
                    kind="round_refused",
                    grade=grade,
                    detail={
                        "reason": reason,
                        "max_round_total": self._max_round_total,
                        "demand": total_demand,
                        "supply": total_supply,
                        "expired_orders": len(expired_ids),
                    },
                    at=round_now,
                )
                return RoundResult(
                    round=None,
                    halted=False,
                    expired_order_ids=tuple(expired_ids),
                    grants=(),
                    self_match_blocked=(),
                    refused_reason=reason,
                )

            clearing = clear(bids, asks)

            try:
                round_row = conn.execute(
                    """
                    INSERT INTO auction_clears (
                        grade, cleared_at, index_level, price, volume,
                        demand_at_price, supply_at_price
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    RETURNING clear_id, grade, cleared_at, index_level, price, volume,
                              demand_at_price, supply_at_price
                    """,
                    [
                        grade,
                        round_now,
                        index_level,
                        clearing.price,
                        clearing.volume,
                        clearing.demand_at_price,
                        clearing.supply_at_price,
                    ],
                ).fetchone()
            except errors.UniqueViolation as exc:
                if exc.diag.constraint_name == "auction_clears_one_per_round":
                    raise ConflictError(
                        f"grade {grade!r} already cleared at this timestamp"
                    ) from exc
                raise
            assert round_row is not None
            round_info = _round_from_row(round_row)

            conn.execute(
                "UPDATE auction_grades SET last_cleared_at = %s WHERE grade = %s",
                [round_now, grade],
            )

            grants, _order_states = _write_clearing_fills(
                conn,
                grade=grade,
                round_info=round_info,
                clearing=clearing,
                active_orders=active_orders,
                live_offers=live_offers,
                index_level=index_level,
                expired_orders=len(expired_ids),
                at=round_now,
            )
            return RoundResult(
                round=round_info,
                halted=False,
                expired_order_ids=tuple(expired_ids),
                grants=tuple(grants),
                self_match_blocked=clearing.self_match_blocked,
            )

    def fill_instant(
        self,
        order_id: str,
        *,
        index_level: int | None = None,
        expire_only: bool = False,
    ) -> InstantResult:
        """Match one open order in a solo round, with the other Instant orders
        open in its grade, and end each in the same transaction.

        Runs in one transaction without touching ``auction_grades.last_cleared_at``
        or taking a conflicting lock on ``auction_grades``. Locks the order and up
        to ``INSTANT_GROUP_MAX`` other Instant orders open in its grade
        ``FOR NO KEY UPDATE`` in ``order_id`` order (``_lock_instant_group``), then
        the grade's live offers in ``offer_id`` order (the same lock order as
        ``run_round``). Each order is matched in a solo round of its own at its
        own limit, highest limit first (earliest arrival breaks a tie), against
        the capacity the orders before it left, and only at or above the Instant
        floor (``clearing.instant_floor``). The floor counts the bids waiting in
        the grade (``_read_waiting_bids``): not this step's orders, not other
        Instant orders, and not the order's own account's. Every order the step
        matches is ended as ``expired`` whenever it is not already final after
        fills, whether or not anything remains open, so nothing of an Instant
        order rests or reopens if a grant later fails or lapses. One statement
        writes each kind of row for the whole step.

        Another Instant order joins only if it is open, before its deadline, and
        can be priced (a pegged order needs ``index_level``); others are left for
        their own calls. When ``expire_only`` is true (for example while rounds
        are paused), or the grade is halted, skips matching and ends this order
        alone, unfilled. An order that a scheduled round already matched whole
        (``filled`` with work still granted) is ended without matching. An
        order that is not open (not ``new`` or ``partially_filled``, or with no
        open quantity) is left alone: nothing is written and the result is
        ``InstantResult(..., ran=False)``, with ``ended_elsewhere`` when this
        call first read it open and another transaction expired it while this
        call waited for its lock (another call's step, which matched it, or a
        round at its deadline). An order not open at the first read is locked
        alone. Until the book has its ``instant``
        column (``_has_instant_column``), matches this order alone. Sets a
        transaction-local ``lock_timeout`` of ``INSTANT_LOCK_TIMEOUT_MS`` and
        raises ``ConflictError`` if it fires.
        """
        _require_identifier(order_id, "order_id")
        if index_level is not None:
            _validate_index_level(index_level)
        _require_bool(expire_only, "expire_only")

        with (
            _translate_instant_lock_timeout(order_id),
            self._pool.connection() as conn,
            conn.transaction(),
        ):
            _require_running(conn)
            conn.execute(
                "SELECT set_config('lock_timeout', %s, true)",
                [f"{INSTANT_LOCK_TIMEOUT_MS}ms"],
            )
            instant_column = self._has_instant_column(conn)
            seen = _select_order(conn, order_id)
            if seen is None:
                raise NotFoundError(f"order {order_id!r} does not exist")
            was_open = seen.state.status in BOOK_STATUSES and seen.state.open > 0
            # An order this call did not find open has nothing to match, so
            # it waits for no other order's lock.
            locked = _lock_instant_group(
                conn,
                seen,
                instant_column=instant_column and was_open,
                limit=INSTANT_GROUP_MAX,
            )
            order = locked[order_id]
            if order.state.status is OrderStatus.FILLED and not order.state.is_final:
                # The minute's round matched the whole order between its hold
                # and this step. Nothing is left to match. The order is ended
                # all the same, so that work which comes back undelivered is
                # closed and cannot rest in the book.
                solo_now = _clock_timestamp(conn)
                expired = _expire_order(conn, order, at=solo_now)
                return InstantResult(
                    round=None,
                    grants=(),
                    order=expired,
                    self_match_blocked=(),
                    ran=True,
                )
            if order.state.status not in BOOK_STATUSES or order.state.open <= 0:
                # Open when this call first read it and expired now: another
                # transaction ended it while this call waited for its lock.
                return InstantResult(
                    round=None,
                    grants=(),
                    order=order,
                    self_match_blocked=(),
                    ran=False,
                    ended_elsewhere=was_open and order.state.status is OrderStatus.EXPIRED,
                )

            grade_row = conn.execute(
                "SELECT halted FROM auction_grades WHERE grade = %s",
                [order.grade],
            ).fetchone()
            assert grade_row is not None
            halted = bool(grade_row[0])

            if halted or expire_only:
                solo_now = _clock_timestamp(conn)
                expired = _expire_order(conn, order, at=solo_now)
                return InstantResult(
                    round=None,
                    grants=(),
                    order=expired,
                    self_match_blocked=(),
                    ran=True,
                    halted=halted,
                )

            bid = _order_to_bid(order, index_level=index_level)
            if bid is None:
                solo_now = _clock_timestamp(conn)
                expired = _expire_order(conn, order, at=solo_now)
                return InstantResult(
                    round=None,
                    grants=(),
                    order=expired,
                    self_match_blocked=(),
                    ran=True,
                )

            live_offers = self._matchable(_lock_live_offers(conn, order.grade))
            solo_now = _clock_timestamp(conn)
            if order.deadline <= solo_now:
                expired = _expire_order(conn, order, at=solo_now)
                return InstantResult(
                    round=None,
                    grants=(),
                    order=expired,
                    self_match_blocked=(),
                    ran=True,
                )

            asks = _offers_to_asks(live_offers.values(), index_level=index_level)
            total_demand = bid.quantity
            total_supply = sum(ask.quantity for ask in asks)
            if total_demand > self._max_round_total or total_supply > self._max_round_total:
                reason = (
                    f"book total exceeds max_round_total ({self._max_round_total}): "
                    f"demand={total_demand}, supply={total_supply}"
                )
                _append_event(
                    conn,
                    kind="round_refused",
                    grade=order.grade,
                    detail={
                        "reason": reason,
                        "max_round_total": self._max_round_total,
                        "demand": total_demand,
                        "supply": total_supply,
                        "expired_orders": 1,
                    },
                    at=solo_now,
                )
                expired = _expire_order(conn, order, at=solo_now)
                return InstantResult(
                    round=None,
                    grants=(),
                    order=expired,
                    self_match_blocked=(),
                    ran=True,
                    refused_reason=reason,
                )

            members: list[tuple[Order, Bid]] = [(order, bid)]
            for other in locked.values():
                if other.order_id == order_id:
                    continue
                if other.state.status not in BOOK_STATUSES or other.state.open <= 0:
                    continue
                if other.deadline <= solo_now:
                    continue
                other_bid = _order_to_bid(other, index_level=index_level)
                if other_bid is None or other_bid.quantity > self._max_round_total:
                    continue
                members.append((other, other_bid))
            members.sort(key=lambda m: (-m[1].limit_price, m[0].sequence, m[0].order_id))

            waiting = _read_waiting_bids(
                conn,
                grade=order.grade,
                at=solo_now,
                leave_out=[member.order_id for member, _bid in members],
                owners=[member.owner for member, _bid in members],
                instant_column=instant_column,
            )
            offers_now = dict(live_offers)
            outcomes: list[tuple[Order, Clearing]] = []
            for member, member_bid in members:
                clearing = clear_solo(
                    member_bid,
                    _offers_to_asks(offers_now.values(), index_level=index_level),
                    waiting_bid=waiting.for_owner(member.owner),
                )
                for fill in clearing.fills:
                    offer = offers_now[fill.offer_id]
                    offers_now[fill.offer_id] = dataclasses.replace(
                        offer, in_flight=offer.in_flight + fill.quantity
                    )
                outcomes.append((member, clearing))

            traded = [(member, clearing) for member, clearing in outcomes if clearing.volume > 0]
            rounds = _insert_solo_clears(
                conn,
                grade=order.grade,
                cleared_at=solo_now,
                index_level=index_level,
                clearings=[clearing for _member, clearing in traded],
            )
            round_of = {
                member.order_id: round_info
                for (member, _clearing), round_info in zip(traded, rounds, strict=True)
            }
            grants_of: dict[str, list[Grant]] = {}
            order_states: dict[str, OrderState] = {}
            if traded:
                grants_by_clear, order_states = _write_clearings(
                    conn,
                    grade=order.grade,
                    clearings=[
                        _ClearingToWrite(
                            round_info=round_info,
                            clearing=clearing,
                            at=round_info.cleared_at,
                            expired_orders=(
                                0 if member.state.filled(clearing.volume).is_final else 1
                            ),
                            solo=True,
                        )
                        for (member, clearing), round_info in zip(traded, rounds, strict=True)
                    ],
                    active_orders={member.order_id: member for member, _bid in members},
                    live_offers=live_offers,
                    index_level=index_level,
                )
                grants_of = {
                    member.order_id: grants
                    for (member, _clearing), grants in zip(traded, grants_by_clear, strict=True)
                }

            ended: dict[str, Order] = {}
            to_expire: list[tuple[Order, datetime]] = []
            for member, _bid in members:
                current = member
                at = solo_now
                if member.order_id in round_of:
                    at = round_of[member.order_id].cleared_at
                    current = dataclasses.replace(
                        member, state=order_states[member.order_id], updated_at=_to_utc(at)
                    )
                if current.state.is_final:
                    ended[member.order_id] = current
                else:
                    to_expire.append((current, at))
            for expired in _expire_orders(conn, to_expire):
                ended[expired.order_id] = expired

            own_clearing = next(c for m, c in outcomes if m.order_id == order_id)
            return InstantResult(
                round=round_of.get(order_id),
                grants=tuple(grants_of.get(order_id, ())),
                order=ended[order_id],
                self_match_blocked=own_clearing.self_match_blocked,
                ran=True,
                others=tuple(
                    ended[member.order_id]
                    for member, _bid in members
                    if member.order_id != order_id
                ),
            )

    # 7. Claim, renew lease, settle grants ------------------------------------

    def claim_grants(
        self,
        gateway_id: str,
        *,
        limit: int = 1,
        lease_seconds: int = 300,
        grade: str | None = None,
        order_id: str | None = None,
        admit: Callable[[psycopg.Connection[Any]], int] | None = None,
    ) -> tuple[Grant, ...]:
        """Claim up to ``limit`` offered grants for ``gateway_id`` under a lease.

        May filter by ``grade`` or by ``order_id``, but not both. An unknown
        order or one with nothing offered returns ``()``.

        When ``admit`` is given, it is called once inside the claim's
        transaction, before any grant is picked, with the transaction's
        connection, and returns the most grants this call may claim: the book
        claims at most the smaller of that number and ``limit``; zero or less
        claims nothing and returns ``()``. If ``admit`` raises, nothing is
        claimed and the exception propagates.
        """
        _require_identifier(gateway_id, "gateway_id")
        _require_bounded_int(limit, "limit", minimum=1, maximum=MAX_CLAIM_LIMIT)
        _require_bounded_int(lease_seconds, "lease_seconds", minimum=1, maximum=MAX_LEASE_SECONDS)
        if grade is not None:
            _require_identifier(grade, "grade")
        if order_id is not None:
            _require_identifier(order_id, "order_id")
        if grade is not None and order_id is not None:
            raise RuleError(
                "cannot filter claim_grants by both grade and order_id; pass one or neither"
            )

        with self._pool.connection() as conn, conn.transaction():
            _require_running(conn)
            effective_limit = limit
            if admit is not None:
                admitted = admit(conn)
                if not is_whole(admitted) or not isinstance(admitted, int):
                    raise RuleError("admit must return a whole number")
                effective_limit = min(limit, admitted)
                if effective_limit <= 0:
                    return ()

            # A pre-existing, unclaimed grant must not bypass the provider
            # cooldown. Already claimed work is allowed to settle normally.
            blocked = cooldown.held_providers(conn) if cooldown.ready(conn) else []
            if grade is None and order_id is None:
                picked = conn.execute(
                    """
                    SELECT grant_id
                    FROM auction_grants
                    WHERE status = 'offered'
                      AND (NOT %s OR offer_id NOT IN (
                          SELECT o.offer_id FROM auction_offers o WHERE o.provider = ANY(%s::text[])
                      ))
                    ORDER BY created_at, grant_id
                    FOR UPDATE SKIP LOCKED
                    LIMIT %s
                    """,
                    [bool(blocked), blocked, effective_limit],
                ).fetchall()
            elif grade is not None:
                # `grade >= x AND grade <= x` selects exactly the rows that
                # `grade = x` selects. It is written this way, with grade kept
                # in ORDER BY, so that the planner reads
                # auction_grants_to_claim_by_grade. Given `grade = x` it drops
                # grade from the sort order and can choose
                # auction_grants_to_claim instead, which reads the other
                # grades' offered grants on the way.
                picked = conn.execute(
                    """
                    SELECT grant_id
                    FROM auction_grants
                    WHERE status = 'offered' AND grade >= %s AND grade <= %s
                      AND (NOT %s OR offer_id NOT IN (
                          SELECT o.offer_id FROM auction_offers o WHERE o.provider = ANY(%s::text[])
                      ))
                    ORDER BY grade, created_at, grant_id
                    FOR UPDATE SKIP LOCKED
                    LIMIT %s
                    """,
                    [grade, grade, bool(blocked), blocked, effective_limit],
                ).fetchall()
            else:
                assert order_id is not None
                # `order_id >= x AND order_id <= x` selects exactly the rows
                # that `order_id = x` selects. It is written this way, with
                # order_id kept in ORDER BY, so that the planner reads
                # auction_grants_offered_by_order. Given `order_id = x` it
                # drops order_id from the sort order and can choose
                # auction_grants_to_claim instead, which reads other orders'
                # offered grants on the way.
                picked = conn.execute(
                    """
                    SELECT grant_id
                    FROM auction_grants
                    WHERE status = 'offered' AND order_id >= %s AND order_id <= %s
                      AND (NOT %s OR offer_id NOT IN (
                          SELECT o.offer_id FROM auction_offers o WHERE o.provider = ANY(%s::text[])
                      ))
                    ORDER BY order_id, created_at, grant_id
                    FOR UPDATE SKIP LOCKED
                    LIMIT %s
                    """,
                    [order_id, order_id, bool(blocked), blocked, effective_limit],
                ).fetchall()
            if not picked:
                return ()

            picked_ids = [row[0] for row in picked]
            claim_now = _clock_timestamp(conn)
            rows = conn.execute(
                """
                UPDATE auction_grants
                SET status = 'claimed',
                    claimed_by = %s,
                    lease_expires_at = %s + (%s * interval '1 second'),
                    updated_at = %s
                WHERE grant_id = ANY(%s)
                RETURNING grant_id, clear_id, grade, order_id, buyer, offer_id, seller,
                          quantity, price, status, claimed_by, lease_expires_at,
                          delivered_quantity, weighted_tokens, charged_microdollars,
                          created_at, updated_at
                """,
                [gateway_id, claim_now, lease_seconds, claim_now, picked_ids],
            ).fetchall()

            claimed = sorted((_grant_from_row(row) for row in rows), key=lambda g: (g.created_at, g.grant_id))
            for grant in claimed:
                _append_event(
                    conn,
                    kind="grant_claimed",
                    grade=grant.grade,
                    order_id=grant.order_id,
                    offer_id=grant.offer_id,
                    clear_id=grant.clear_id,
                    grant_id=grant.grant_id,
                    detail={"gateway_id": gateway_id, "lease_seconds": lease_seconds},
                    at=claim_now,
                )
            return tuple(claimed)

    def renew_lease(
        self,
        grant_id: str,
        gateway_id: str,
        *,
        lease_seconds: int = 300,
    ) -> Grant:
        """Reset the lease on a grant currently claimed by ``gateway_id``.

        The lease now ends ``lease_seconds`` after the database clock's present
        moment. That replaces the old end and can be earlier than it: a
        renewal does not add to what was left.

        An expired lease makes the grant eligible for ``lapse_grants``; it does
        not by itself refuse a renewal from the gateway that holds the grant.
        Whichever of the lapse sweep and the gateway locks the grant first wins.
        """
        _require_identifier(grant_id, "grant_id")
        _require_identifier(gateway_id, "gateway_id")
        _require_bounded_int(lease_seconds, "lease_seconds", minimum=1, maximum=MAX_LEASE_SECONDS)

        with self._pool.connection() as conn, conn.transaction():
            _require_running(conn)
            row = conn.execute(
                """
                SELECT grant_id, clear_id, grade, order_id, buyer, offer_id, seller,
                       quantity, price, status, claimed_by, lease_expires_at,
                       delivered_quantity, weighted_tokens, charged_microdollars,
                       created_at, updated_at
                FROM auction_grants
                WHERE grant_id = %s
                FOR UPDATE
                """,
                [grant_id],
            ).fetchone()
            if row is None:
                raise NotFoundError(f"grant {grant_id!r} does not exist")
            grant = _grant_from_row(row)
            if grant.status is not GrantStatus.CLAIMED:
                raise ConflictError(
                    f"grant {grant_id!r} cannot renew lease while {grant.status.value}"
                )
            if grant.claimed_by != gateway_id:
                raise ConflictError(f"grant {grant_id!r} is leased to another gateway")

            renew_now = _clock_timestamp(conn)
            updated = conn.execute(
                """
                UPDATE auction_grants
                SET lease_expires_at = %s + (%s * interval '1 second'),
                    updated_at = %s
                WHERE grant_id = %s
                RETURNING grant_id, clear_id, grade, order_id, buyer, offer_id, seller,
                          quantity, price, status, claimed_by, lease_expires_at,
                          delivered_quantity, weighted_tokens, charged_microdollars,
                          created_at, updated_at
                """,
                [renew_now, lease_seconds, renew_now, grant_id],
            ).fetchone()
            assert updated is not None
            renewed = _grant_from_row(updated)
            _append_event(
                conn,
                kind="grant_lease_renewed",
                grade=renewed.grade,
                order_id=renewed.order_id,
                offer_id=renewed.offer_id,
                clear_id=renewed.clear_id,
                grant_id=grant_id,
                detail={"gateway_id": gateway_id, "lease_seconds": lease_seconds},
                at=renew_now,
            )
            return renewed

    def settle_grant(
        self,
        grant_id: str,
        gateway_id: str,
        *,
        delivered_quantity: int,
        input_tokens: int,
        output_tokens: int,
        cached_tokens: int = 0,
        fee_bps: int,
        on_settled: Callable[[psycopg.Connection[Any], Grant], None] | None = None,
    ) -> Grant:
        """Settle a claimed grant with delivered counts and token usage.

        Idempotent on matching replays by the same gateway; refuses mismatched
        replays, non-claimed grants, and gateways that do not hold the lease.

        Replay matching compares canonical results (``gateway_id``,
        ``delivered_quantity``, total ``weighted_tokens``, charge, and when the
        charge is positive the ``(provider_microdollars, fee_microdollars)``
        split), not the raw inputs: a different token mix with the same
        ``weighted_tokens`` total, or a different ``fee_bps`` that rounds to the
        same money split, is accepted as the same settlement.

        An expired lease makes the grant eligible for ``lapse_grants``; it does
        not by itself refuse a settlement from the gateway that holds the grant.
        Whichever of the lapse sweep and the gateway locks the grant first wins.

        When ``on_settled`` is given, it is called once inside the settlement's
        transaction, after everything the settlement writes (grant, order,
        offer, outbox rows, and the ``grant_settled`` event) and before the
        commit, with the transaction's connection and the settled ``Grant``. It
        is not called when the call is a matching replay of an already settled
        grant, nor when the settlement is refused. If ``on_settled`` raises,
        the whole settlement rolls back and the exception propagates.
        """
        _require_identifier(grant_id, "grant_id")
        _require_identifier(gateway_id, "gateway_id")
        _require_bounded_int(
            delivered_quantity,
            "delivered_quantity",
            minimum=0,
            maximum=min(MAX_ORDER_REQUESTS, MAX_OFFER_CONCURRENCY),
        )
        try:
            units = weighted_tokens(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cached_tokens=cached_tokens,
            )
            split_fee(0, fee_bps)
        except ValueError as exc:
            raise RuleError(str(exc)) from exc
        if units > MAX_WEIGHTED_TOKENS:
            raise RuleError("more weighted tokens than one grant can carry")
        if delivered_quantity == 0 and units > 0:
            raise RuleError("cannot report token usage when delivered_quantity is zero")

        with self._pool.connection() as conn, conn.transaction():
            _require_running(conn)
            # Lock order: grant -> order -> offer -> outbox.
            grant_row = conn.execute(
                """
                SELECT grant_id, clear_id, grade, order_id, buyer, offer_id, seller,
                       quantity, price, status, claimed_by, lease_expires_at,
                       delivered_quantity, weighted_tokens, charged_microdollars,
                       created_at, updated_at
                FROM auction_grants
                WHERE grant_id = %s
                FOR UPDATE
                """,
                [grant_id],
            ).fetchone()
            if grant_row is None:
                raise NotFoundError(f"grant {grant_id!r} does not exist")
            grant = _grant_from_row(grant_row)

            if delivered_quantity > grant.quantity:
                raise RuleError(
                    f"delivered_quantity ({delivered_quantity}) exceeds grant quantity ({grant.quantity})"
                )
            try:
                charge = usage_cost_microdollars(
                    grant.price,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    cached_tokens=cached_tokens,
                )
                provider_amount, fee_amount = split_fee(charge, fee_bps)
            except ValueError as exc:
                raise RuleError(str(exc)) from exc

            if grant.status is GrantStatus.SETTLED:
                same_grant = (
                    grant.claimed_by == gateway_id
                    and grant.delivered_quantity == delivered_quantity
                    and grant.weighted_tokens == units
                    and grant.charged_microdollars == charge
                )
                if same_grant and charge > 0:
                    charge_row = conn.execute(
                        """
                        SELECT provider_microdollars, fee_microdollars
                        FROM auction_ledger_outbox
                        WHERE grant_id = %s AND kind = 'charge'
                        """,
                        [grant_id],
                    ).fetchone()
                    same_grant = charge_row == (provider_amount, fee_amount)
                if same_grant:
                    return grant
                raise ConflictError(
                    f"grant {grant_id!r} was already settled with different results"
                )
            if grant.status is GrantStatus.LAPSED:
                raise ConflictError(f"grant {grant_id!r} has already lapsed")
            if grant.status is GrantStatus.OFFERED:
                raise ConflictError(f"grant {grant_id!r} has not been claimed")
            if grant.claimed_by != gateway_id:
                raise ConflictError(f"grant {grant_id!r} is leased to another gateway")

            order = _lock_order(conn, grant.order_id)
            offer = _lock_offer(conn, grant.offer_id)

            undelivered = grant.quantity - delivered_quantity
            new_state = order.state
            if delivered_quantity > 0:
                new_state = new_state.delivered(delivered_quantity)
            if undelivered > 0:
                new_state = new_state.handed_back(undelivered)

            new_charged = order.charged_microdollars + charge
            if new_charged > order.hold_microdollars:
                raise RuleError(
                    f"charge {charge} would exceed remaining hold on order {order.order_id!r}"
                )

            new_in_flight = offer.in_flight - grant.quantity
            free_capacity(offer.max_concurrency, new_in_flight)

            updated_grant_row = conn.execute(
                """
                UPDATE auction_grants
                SET status = 'settled',
                    lease_expires_at = NULL,
                    delivered_quantity = %s,
                    weighted_tokens = %s,
                    charged_microdollars = %s,
                    updated_at = now()
                WHERE grant_id = %s
                RETURNING grant_id, clear_id, grade, order_id, buyer, offer_id, seller,
                          quantity, price, status, claimed_by, lease_expires_at,
                          delivered_quantity, weighted_tokens, charged_microdollars,
                          created_at, updated_at
                """,
                [delivered_quantity, units, charge, grant_id],
            ).fetchone()
            assert updated_grant_row is not None
            settled = _grant_from_row(updated_grant_row)

            conn.execute(
                """
                UPDATE auction_orders
                SET status = %s,
                    open_quantity = %s,
                    granted_quantity = %s,
                    done_quantity = %s,
                    charged_microdollars = %s,
                    updated_at = now()
                WHERE order_id = %s
                """,
                [
                    new_state.status.value,
                    new_state.open,
                    new_state.granted,
                    new_state.done,
                    new_charged,
                    order.order_id,
                ],
            )

            conn.execute(
                """
                UPDATE auction_offers
                SET in_flight = %s, updated_at = now()
                WHERE offer_id = %s
                """,
                [new_in_flight, offer.offer_id],
            )

            if charge > 0:
                conn.execute(
                    """
                    INSERT INTO auction_ledger_outbox (
                        kind, order_id, grant_id, amount_microdollars,
                        provider_microdollars, fee_microdollars, idempotency_key
                    )
                    VALUES ('charge', %s, %s, %s, %s, %s, %s)
                    """,
                    [
                        order.order_id,
                        grant_id,
                        charge,
                        provider_amount,
                        fee_amount,
                        f"charge:{grant_id}",
                    ],
                )

            if new_state.is_final:
                _insert_release(
                    conn,
                    order_id=order.order_id,
                    hold_microdollars=order.hold_microdollars,
                    charged_microdollars=new_charged,
                )

            _append_event(
                conn,
                kind="grant_settled",
                grade=settled.grade,
                order_id=order.order_id,
                offer_id=offer.offer_id,
                clear_id=settled.clear_id,
                grant_id=grant_id,
                detail={
                    "gateway_id": gateway_id,
                    "delivered_quantity": delivered_quantity,
                    "undelivered_quantity": undelivered,
                    "weighted_tokens": units,
                    "charged_microdollars": charge,
                    "provider_microdollars": provider_amount,
                    "fee_microdollars": fee_amount,
                },
            )
            if on_settled is not None:
                on_settled(conn, settled)
            return settled

    # 8. Lapse grants ---------------------------------------------------------

    def lapse_grants(
        self,
        *,
        offered_max_age_seconds: int,
        grade: str | None = None,
        limit: int = DEFAULT_LAPSE_LIMIT,
    ) -> LapseResult:
        """Lapse up to ``limit`` expired-lease or aged-offered grants in one transaction.

        Returns a ``LapseResult`` whose ``has_more`` flag is true when at least
        one eligible grant that no other transaction had locked remained after
        this call's work; false does not promise that nothing is eligible,
        because grants locked by other transactions at that moment are not
        counted.
        """
        _require_bounded_int(
            offered_max_age_seconds,
            "offered_max_age_seconds",
            minimum=0,
            maximum=MAX_OFFERED_AGE_SECONDS,
        )
        _require_bounded_int(limit, "limit", minimum=1, maximum=MAX_LAPSE_LIMIT)
        if grade is not None:
            _require_identifier(grade, "grade")

        with self._pool.connection() as conn, conn.transaction():
            _require_running(conn)
            # Lock order: grants (grant_id ASC, SKIP LOCKED) -> orders (order_id ASC) -> offers (offer_id ASC).
            lapse_now = _clock_timestamp(conn)
            if grade is None:
                rows = conn.execute(
                    """
                    SELECT grant_id, clear_id, grade, order_id, buyer, offer_id, seller,
                           quantity, price, status, claimed_by, lease_expires_at,
                           delivered_quantity, weighted_tokens, charged_microdollars,
                           created_at, updated_at
                    FROM auction_grants
                    WHERE (status = 'claimed' AND lease_expires_at <= %s)
                       OR (status = 'offered' AND created_at <= %s - (%s * interval '1 second'))
                    ORDER BY grant_id ASC
                    FOR UPDATE SKIP LOCKED
                    LIMIT %s
                    """,
                    [lapse_now, lapse_now, offered_max_age_seconds, limit],
                ).fetchall()
            else:
                # `grade >= x AND grade <= x` selects exactly the rows that
                # `grade = x` selects. Writing it as a range keeps the planner
                # from treating `grade = $1` as high-selectivity under a
                # generic plan (when one grade dominates the table) and falling
                # back to auction_grants_unfinished, which would walk other
                # grades' grants.
                rows = conn.execute(
                    """
                    SELECT grant_id, clear_id, grade, order_id, buyer, offer_id, seller,
                           quantity, price, status, claimed_by, lease_expires_at,
                           delivered_quantity, weighted_tokens, charged_microdollars,
                           created_at, updated_at
                    FROM auction_grants
                    WHERE grade >= %s AND grade <= %s
                      AND ((status = 'claimed' AND lease_expires_at <= %s)
                           OR (status = 'offered' AND created_at <= %s - (%s * interval '1 second')))
                    ORDER BY grant_id ASC
                    FOR UPDATE SKIP LOCKED
                    LIMIT %s
                    """,
                    [grade, grade, lapse_now, lapse_now, offered_max_age_seconds, limit],
                ).fetchall()

            lapsed: list[Grant] = []
            if rows:
                candidates = [_grant_from_row(row) for row in rows]
                order_ids = sorted({grant.order_id for grant in candidates})
                offer_ids = sorted({grant.offer_id for grant in candidates})

                locked_orders = {
                    row[0]: _order_from_row(row)
                    for row in conn.execute(
                        """
                        SELECT order_id, grade, owner, batch_id, status, limit_price, limit_bps,
                               deadline, on_deadline, quantity, open_quantity, granted_quantity,
                               done_quantity, hold_microdollars, charged_microdollars, sequence,
                               created_at, updated_at, api_key_hash
                        FROM auction_orders
                        WHERE order_id = ANY(%s)
                        ORDER BY order_id ASC
                        FOR NO KEY UPDATE
                        """,
                        [order_ids],
                    ).fetchall()
                }
                locked_offers = {
                    row[0]: _offer_from_row(row)
                    for row in conn.execute(
                        """
                        SELECT offer_id, grade, owner, provider, model, status, paused_for,
                               limit_price, limit_bps, max_concurrency, in_flight, reveal_provider,
                               sequence, created_at, updated_at
                        FROM auction_offers
                        WHERE offer_id = ANY(%s)
                        ORDER BY offer_id ASC
                        FOR NO KEY UPDATE
                        """,
                        [offer_ids],
                    ).fetchall()
                }

                order_states = {oid: locked_orders[oid].state for oid in order_ids}
                offer_in_flight = {fid: locked_offers[fid].in_flight for fid in offer_ids}

                for grant in candidates:
                    updated_row = conn.execute(
                        """
                        UPDATE auction_grants
                        SET status = 'lapsed',
                            lease_expires_at = NULL,
                            updated_at = %s
                        WHERE grant_id = %s
                        RETURNING grant_id, clear_id, grade, order_id, buyer, offer_id, seller,
                                  quantity, price, status, claimed_by, lease_expires_at,
                                  delivered_quantity, weighted_tokens, charged_microdollars,
                                  created_at, updated_at
                        """,
                        [lapse_now, grant.grant_id],
                    ).fetchone()
                    assert updated_row is not None
                    lapsed_grant = _grant_from_row(updated_row)
                    lapsed.append(lapsed_grant)

                    order_states[grant.order_id] = order_states[grant.order_id].handed_back(grant.quantity)
                    offer_in_flight[grant.offer_id] -= grant.quantity
                    _append_event(
                        conn,
                        kind="grant_lapsed",
                        grade=lapsed_grant.grade,
                        order_id=grant.order_id,
                        offer_id=grant.offer_id,
                        clear_id=grant.clear_id,
                        grant_id=grant.grant_id,
                        detail={
                            "was_claimed": grant.status is GrantStatus.CLAIMED,
                            "claimed_by": grant.claimed_by,
                            "quantity": grant.quantity,
                        },
                        at=lapse_now,
                    )

                for order_id in order_ids:
                    order = locked_orders[order_id]
                    new_state = order_states[order_id]
                    conn.execute(
                        """
                        UPDATE auction_orders
                        SET status = %s,
                            open_quantity = %s,
                            granted_quantity = %s,
                            done_quantity = %s,
                            updated_at = %s
                        WHERE order_id = %s
                        """,
                        [
                            new_state.status.value,
                            new_state.open,
                            new_state.granted,
                            new_state.done,
                            lapse_now,
                            order_id,
                        ],
                    )
                    if new_state.is_final:
                        _insert_release(
                            conn,
                            order_id=order_id,
                            hold_microdollars=order.hold_microdollars,
                            charged_microdollars=order.charged_microdollars,
                            created_at=lapse_now,
                        )

                for offer_id in offer_ids:
                    offer = locked_offers[offer_id]
                    new_in_flight = offer_in_flight[offer_id]
                    free_capacity(offer.max_concurrency, new_in_flight)
                    conn.execute(
                        """
                        UPDATE auction_offers
                        SET in_flight = %s, updated_at = %s
                        WHERE offer_id = %s
                        """,
                        [new_in_flight, lapse_now, offer_id],
                    )

            # Final remaining-work probe: takes at most one grant lock after
            # orders and offers, outside the documented lock order. Safe
            # because it runs at the end of the transaction and uses
            # SKIP LOCKED, so it never waits and cannot form the waiting edge
            # of a deadlock cycle. Split into two short existence queries
            # (claimed first, then offered only if claimed found nothing), each
            # ordered by its partial index's key (with grade spelled as a range
            # when filtered) so PostgreSQL never falls back to a Seq Scan or
            # cross-grade scan under a prepared generic plan.
            probe_now = _clock_timestamp(conn)
            if grade is None:
                more_row = conn.execute(
                    """
                    SELECT 1
                    FROM auction_grants
                    WHERE status = 'claimed' AND lease_expires_at <= %s
                    ORDER BY lease_expires_at ASC
                    FOR UPDATE SKIP LOCKED
                    LIMIT 1
                    """,
                    [probe_now],
                ).fetchone()
                if more_row is None:
                    more_row = conn.execute(
                        """
                        SELECT 1
                        FROM auction_grants
                        WHERE status = 'offered'
                          AND created_at <= %s - (%s * interval '1 second')
                        ORDER BY created_at ASC
                        FOR UPDATE SKIP LOCKED
                        LIMIT 1
                        """,
                        [probe_now, offered_max_age_seconds],
                    ).fetchone()
            else:
                more_row = conn.execute(
                    """
                    SELECT 1
                    FROM auction_grants
                    WHERE status = 'claimed'
                      AND grade >= %s AND grade <= %s
                      AND lease_expires_at <= %s
                    ORDER BY grade, lease_expires_at ASC
                    FOR UPDATE SKIP LOCKED
                    LIMIT 1
                    """,
                    [grade, grade, probe_now],
                ).fetchone()
                if more_row is None:
                    more_row = conn.execute(
                        """
                        SELECT 1
                        FROM auction_grants
                        WHERE status = 'offered'
                          AND grade >= %s AND grade <= %s
                          AND created_at <= %s - (%s * interval '1 second')
                        ORDER BY grade, created_at ASC
                        FOR UPDATE SKIP LOCKED
                        LIMIT 1
                        """,
                        [grade, grade, probe_now, offered_max_age_seconds],
                    ).fetchone()

            return LapseResult(grants=tuple(lapsed), has_more=more_row is not None)

    # 9. Outbox for worker ----------------------------------------------------

    def pending_ledger_instructions(
        self,
        *,
        limit: int = 100,
        order_id: str | None = None,
        after_outbox_id: int = 0,
    ) -> tuple[LedgerInstruction, ...]:
        """Read unapplied ledger instructions with ``outbox_id > after_outbox_id``
        in write order (``outbox_id`` ascending).

        ``after_outbox_id`` only pages through one pass and is not a watermark
        across passes: ``outbox_id`` is allotted at ``INSERT`` time rather than
        commit time, so a concurrent transaction can commit an instruction that
        appears behind the cursor. Every worker pass must start again from
        ``after_outbox_id=0``.

        This reader claims no rows and may return several unapplied instructions
        for the same order. A worker must apply one order's instructions in the
        order returned and one at a time; ``mark_ledger_instruction_applied``
        refuses to mark an instruction applied out of order, but that check
        cannot undo a ledger call already made.

        ``mark_ledger_instruction_applied`` refuses ``hold`` rows: the worker
        must answer holds via ``record_hold_result``. A ``release`` written
        after a refused hold still carries the order's whole hold as its
        ``amount_microdollars`` (with the refusal recorded on the hold row's
        ``refused`` flag), so the worker must not send the ledger a release for
        an order whose hold was refused.
        """
        _require_bounded_int(limit, "limit", minimum=1, maximum=MAX_OUTBOX_LIMIT)
        _require_bounded_int(after_outbox_id, "after_outbox_id", minimum=0, maximum=_MAX_BIGINT)
        if order_id is not None:
            _require_identifier(order_id, "order_id")

        with self._pool.connection() as conn, conn.transaction():
            _require_running(conn)
            if order_id is None:
                rows = conn.execute(
                    """
                    SELECT outbox_id, kind, order_id, grant_id, amount_microdollars,
                           provider_microdollars, fee_microdollars, idempotency_key,
                           created_at, applied_at, refused
                    FROM auction_ledger_outbox
                    WHERE applied_at IS NULL AND outbox_id > %s
                    ORDER BY outbox_id ASC
                    LIMIT %s
                    """,
                    [after_outbox_id, limit],
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT outbox_id, kind, order_id, grant_id, amount_microdollars,
                           provider_microdollars, fee_microdollars, idempotency_key,
                           created_at, applied_at, refused
                    FROM auction_ledger_outbox
                    WHERE applied_at IS NULL AND order_id = %s AND outbox_id > %s
                    ORDER BY outbox_id ASC
                    LIMIT %s
                    """,
                    [order_id, after_outbox_id, limit],
                ).fetchall()
            return tuple(_outbox_from_row(row) for row in rows)

    def mark_ledger_instruction_applied(self, outbox_id: int) -> LedgerInstruction:
        """Mark a ``charge`` or ``release`` outbox instruction applied once.

        Enforces per-order write order and is idempotent on already-applied
        rows. Hold instructions must be answered via ``record_hold_result``.
        """
        _require_bounded_int(outbox_id, "outbox_id", minimum=1, maximum=_MAX_BIGINT)

        with self._pool.connection() as conn, conn.transaction():
            _require_running(conn)
            owner_row = conn.execute(
                "SELECT order_id FROM auction_ledger_outbox WHERE outbox_id = %s",
                [outbox_id],
            ).fetchone()
            if owner_row is None:
                raise NotFoundError(f"ledger instruction {outbox_id} does not exist")
            order_id: str = owner_row[0]

            # Lock order before outbox row to keep global lock order.
            _lock_order(conn, order_id)
            row = conn.execute(
                """
                SELECT outbox_id, kind, order_id, grant_id, amount_microdollars,
                       provider_microdollars, fee_microdollars, idempotency_key,
                       created_at, applied_at, refused
                FROM auction_ledger_outbox
                WHERE outbox_id = %s
                FOR UPDATE
                """,
                [outbox_id],
            ).fetchone()
            assert row is not None
            instruction = _outbox_from_row(row)

            if instruction.kind is OutboxKind.HOLD:
                raise RuleError("hold instructions must be answered via record_hold_result")
            if instruction.applied_at is not None:
                return instruction

            earlier = conn.execute(
                """
                SELECT outbox_id
                FROM auction_ledger_outbox
                WHERE order_id = %s AND applied_at IS NULL AND outbox_id < %s
                ORDER BY outbox_id ASC
                LIMIT 1
                """,
                [order_id, outbox_id],
            ).fetchone()
            if earlier is not None:
                raise RuleError(
                    f"cannot mark ledger instruction {outbox_id} applied for order {order_id!r} "
                    f"while earlier instruction {earlier[0]} is still pending"
                )

            updated = conn.execute(
                """
                UPDATE auction_ledger_outbox
                SET applied_at = now()
                WHERE outbox_id = %s
                RETURNING outbox_id, kind, order_id, grant_id, amount_microdollars,
                          provider_microdollars, fee_microdollars, idempotency_key,
                          created_at, applied_at, refused
                """,
                [outbox_id],
            ).fetchone()
            assert updated is not None
            return _outbox_from_row(updated)

    # 10. Readers -------------------------------------------------------------

    def get_grade(self, grade: str) -> Grade | None:
        """Read one grade row, or None if it does not exist."""
        _require_identifier(grade, "grade")
        with self._pool.connection() as conn, conn.transaction():
            row = conn.execute(
                """
                SELECT grade, halted, halted_reason, last_cleared_at
                FROM auction_grades
                WHERE grade = %s
                """,
                [grade],
            ).fetchone()
            return _grade_from_row(row) if row is not None else None

    def get_order(self, order_id: str) -> Order | None:
        """Read one order with its validated ``OrderState``, or None if absent."""
        _require_identifier(order_id, "order_id")
        with self._pool.connection() as conn, conn.transaction():
            return _select_order(conn, order_id)

    def get_offer(self, offer_id: str) -> Offer | None:
        """Read one offer, or None if absent."""
        _require_identifier(offer_id, "offer_id")
        with self._pool.connection() as conn, conn.transaction():
            row = conn.execute(
                """
                SELECT offer_id, grade, owner, provider, model, status, paused_for,
                       limit_price, limit_bps, max_concurrency, in_flight, reveal_provider,
                       sequence, created_at, updated_at
                FROM auction_offers
                WHERE offer_id = %s
                """,
                [offer_id],
            ).fetchone()
            return _offer_from_row(row) if row is not None else None

    def get_round(self, clear_id: int) -> Round | None:
        """Read one round from ``auction_clears``, or None if absent."""
        _require_bounded_int(clear_id, "clear_id", minimum=1, maximum=_MAX_BIGINT)
        with self._pool.connection() as conn, conn.transaction():
            row = conn.execute(
                """
                SELECT clear_id, grade, cleared_at, index_level, price, volume,
                       demand_at_price, supply_at_price
                FROM auction_clears
                WHERE clear_id = %s
                """,
                [clear_id],
            ).fetchone()
            return _round_from_row(row) if row is not None else None

    def get_grant(self, grant_id: str) -> Grant | None:
        """Read one grant, or None if absent."""
        _require_identifier(grant_id, "grant_id")
        with self._pool.connection() as conn, conn.transaction():
            row = conn.execute(
                """
                SELECT grant_id, clear_id, grade, order_id, buyer, offer_id, seller,
                       quantity, price, status, claimed_by, lease_expires_at,
                       delivered_quantity, weighted_tokens, charged_microdollars,
                       created_at, updated_at
                FROM auction_grants
                WHERE grant_id = %s
                """,
                [grant_id],
            ).fetchone()
            return _grant_from_row(row) if row is not None else None

    def list_order_grants(self, order_id: str) -> tuple[Grant, ...]:
        """Read all grants for ``order_id`` in creation order."""
        _require_identifier(order_id, "order_id")
        with self._pool.connection() as conn, conn.transaction():
            rows = conn.execute(
                """
                SELECT grant_id, clear_id, grade, order_id, buyer, offer_id, seller,
                       quantity, price, status, claimed_by, lease_expires_at,
                       delivered_quantity, weighted_tokens, charged_microdollars,
                       created_at, updated_at
                FROM auction_grants
                WHERE order_id = %s
                ORDER BY created_at ASC, grant_id ASC
                """,
                [order_id],
            ).fetchall()
            return tuple(_grant_from_row(row) for row in rows)

    def list_order_outbox(self, order_id: str) -> tuple[LedgerInstruction, ...]:
        """Read all ledger outbox instructions for ``order_id`` in write order."""
        _require_identifier(order_id, "order_id")
        with self._pool.connection() as conn, conn.transaction():
            rows = conn.execute(
                """
                SELECT outbox_id, kind, order_id, grant_id, amount_microdollars,
                       provider_microdollars, fee_microdollars, idempotency_key,
                       created_at, applied_at, refused
                FROM auction_ledger_outbox
                WHERE order_id = %s
                ORDER BY outbox_id ASC
                """,
                [order_id],
            ).fetchall()
            return tuple(_outbox_from_row(row) for row in rows)

    def ready_orders(
        self,
        *,
        limit: int = 100,
        after_order_id: str | None = None,
    ) -> tuple[ReadyOrder, ...]:
        """Read orders that have at least one grant in status ``offered``, ordered
        by ``order_id`` ascending.

        Takes no locks. Like every reader here it returns a snapshot: an entry's
        grants may be claimed or lapsed by another caller before the caller acts.
        ``after_order_id`` is a keyset cursor returning entries with
        ``order_id > after_order_id``.
        """
        _require_bounded_int(limit, "limit", minimum=1, maximum=MAX_READY_LIMIT)
        if after_order_id is not None:
            _require_identifier(after_order_id, "after_order_id")

        with self._pool.connection() as conn, conn.transaction():
            # `auction_orders.order_id` is the primary key (and referenced by FK
            # from `auction_grants`), so `JOIN LATERAL (... LIMIT 1) o ON true`
            # matches the exact same unique order row as a plain join while
            # keeping PostgreSQL from flattening the join into a Hash Join with
            # a Seq Scan on `auction_orders` under a prepared generic plan.
            if after_order_id is None:
                rows = conn.execute(
                    """
                    SELECT r.order_id,
                           o.batch_id,
                           o.grade,
                           r.offered_grants,
                           r.offered_quantity,
                           r.oldest_offered_at
                    FROM (
                        SELECT order_id,
                               COUNT(*) AS offered_grants,
                               SUM(quantity) AS offered_quantity,
                               MIN(created_at) AS oldest_offered_at
                        FROM auction_grants
                        WHERE status = 'offered'
                        GROUP BY order_id
                        ORDER BY order_id ASC
                        LIMIT %s
                    ) r
                    JOIN LATERAL (
                        SELECT o.batch_id, o.grade
                        FROM auction_orders o
                        WHERE o.order_id = r.order_id
                        LIMIT 1
                    ) o ON true
                    ORDER BY r.order_id ASC
                    """,
                    [limit],
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT r.order_id,
                           o.batch_id,
                           o.grade,
                           r.offered_grants,
                           r.offered_quantity,
                           r.oldest_offered_at
                    FROM (
                        SELECT order_id,
                               COUNT(*) AS offered_grants,
                               SUM(quantity) AS offered_quantity,
                               MIN(created_at) AS oldest_offered_at
                        FROM auction_grants
                        WHERE status = 'offered'
                          AND order_id > %s
                        GROUP BY order_id
                        ORDER BY order_id ASC
                        LIMIT %s
                    ) r
                    JOIN LATERAL (
                        SELECT o.batch_id, o.grade
                        FROM auction_orders o
                        WHERE o.order_id = r.order_id
                        LIMIT 1
                    ) o ON true
                    ORDER BY r.order_id ASC
                    """,
                    [after_order_id, limit],
                ).fetchall()
            return tuple(_ready_order_from_row(row) for row in rows)

    def resting_orders(self) -> tuple[RestingOrders, ...]:
        """Count resting orders and open quantity for every grade, ordered by grade.

        Returns one entry for every grade in ``auction_grades``, including grades
        with no resting orders. ``open_orders`` counts orders in status
        ``pending_new``, ``new``, or ``partially_filled``; ``open_quantity`` sums
        their open quantities; ``pending_orders`` counts those still in
        ``pending_new`` waiting for their hold answer.

        Reads in one statement so all grades come from a single snapshot, writes
        nothing, and takes no row locks.
        """
        with self._pool.connection() as conn, conn.transaction():
            rows = conn.execute(
                """
                SELECT g.grade,
                       COALESCE(b.open_orders, 0) + COALESCE(p.pending_orders, 0) AS open_orders,
                       COALESCE(b.open_quantity, 0) + COALESCE(p.open_quantity, 0) AS open_quantity,
                       COALESCE(p.pending_orders, 0) AS pending_orders
                FROM auction_grades g
                LEFT JOIN (
                    SELECT grade,
                           COUNT(*) AS open_orders,
                           SUM(open_quantity) AS open_quantity
                    FROM auction_orders
                    WHERE status IN ('new', 'partially_filled')
                    GROUP BY grade
                ) b ON b.grade = g.grade
                LEFT JOIN (
                    SELECT grade,
                           COUNT(*) AS pending_orders,
                           SUM(open_quantity) AS open_quantity
                    FROM auction_orders
                    WHERE status = 'pending_new'
                    GROUP BY grade
                ) p ON p.grade = g.grade
                ORDER BY g.grade ASC
                """
            ).fetchall()
            return tuple(_resting_orders_from_row(row) for row in rows)
