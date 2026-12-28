"""Read-only audience-scoped views for the call-auction order book on PostgreSQL.

Every public method of ``AuctionViews`` runs in a single read-only PostgreSQL
transaction (``SET TRANSACTION READ ONLY``) with a transaction-local
``statement_timeout`` (``set_config('statement_timeout', ..., true)``) and
takes no row locks (no ``FOR UPDATE`` or ``FOR SHARE``). Methods that run more
than one query use ``REPEATABLE READ`` so all reads observe one snapshot.

Audience boundaries
-------------------
* **Providers** see their own offers in full and their own fills without buyer
  identity (no ``buyer``, ``order_id``, ``batch_id``, or ``claimed_by``).
* **Buyers** see their own orders in full and their own fills with the model
  that ran and the provider's name only when the offer currently has
  ``reveal_provider = true`` (never ``seller``, ``offer_id``, or
  ``claimed_by``).
* **The public** sees only grades (without operator halt reasons), clearing
  rounds, and daily tape summaries (no owners, orders, offers, grants, or
  providers).

Every owner-scoped query filters by the caller's account in SQL so another
account's identifiers behave identically to missing identifiers. All returned
timestamps are timezone-aware UTC ``datetime``s, and all day boundaries and
"today" cutoffs are computed in UTC from the database clock independent of the
session's ``TimeZone`` setting.
"""

from __future__ import annotations

from collections.abc import Iterator
from collections.abc import Set as AbstractSet
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

import psycopg
from psycopg import errors
from psycopg_pool import ConnectionPool, PoolClosed, PoolTimeout, TooManyRequests

from trusted_router.token_auction.book import (
    MAX_IDENTIFIER_BYTES,
    AuctionError,
    NotFoundError,
    Offer,
    Order,
    RuleError,
)
from trusted_router.token_auction.lifecycle import (
    OPEN_ORDER_STATUSES,
    GrantStatus,
    OfferStatus,
    OnDeadline,
    OrderState,
    OrderStatus,
    is_whole,
)

DEFAULT_STATEMENT_TIMEOUT_MS = 2_000
MAX_STATEMENT_TIMEOUT_MS = 300_000

MAX_OFFERS_LIMIT = 500
MAX_FILLS_LIMIT = 200
MAX_ORDERS_LIMIT = 200
MAX_ROUNDS_LIMIT = 1_500
MAX_DAILY_DAYS = 92

_MAX_BIGINT = (1 << 63) - 1


class ViewTimeout(AuctionError):
    """A read-only view query exceeded PostgreSQL's ``statement_timeout``.

    Raised when PostgreSQL cancels a view query (``QueryCanceled``) because
    execution ran longer than ``statement_timeout_ms``. Distinct from
    ``ViewUnavailable``, which reports that no pooled connection could be
    acquired.
    """


class ViewUnavailable(AuctionError):
    """No database connection could be obtained from the pool for a view query.

    Raised when acquiring a connection fails because the pool is closed
    (``PoolClosed``), because no connection became free within the timeout
    the pool was built with (``PoolTimeout``), or because the pool's queue
    of waiting callers is full (``TooManyRequests``). ``AuctionViews`` adds
    no connection-wait bound of its own.
    """


# --- Audience-scoped result types --------------------------------------------


@dataclass(frozen=True, slots=True)
class SellerFill:
    """One fill of a provider's offer, with no buyer or gateway fields."""

    grant_id: str
    clear_id: int
    grade: str
    offer_id: str
    model: str
    quantity: int
    price: int
    status: GrantStatus
    delivered_quantity: int
    weighted_tokens: int
    charged_microdollars: int
    earned_microdollars: int
    fee_microdollars: int
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class SellerDay:
    """One UTC day's settled totals for a provider."""

    day: date
    fills: int
    delivered_requests: int
    weighted_tokens: int
    charged_microdollars: int
    earned_microdollars: int
    fee_microdollars: int


@dataclass(frozen=True, slots=True)
class BuyerFill:
    """One fill of a buyer's order, with no seller, offer, or gateway fields."""

    grant_id: str
    clear_id: int
    grade: str
    quantity: int
    price: int
    status: GrantStatus
    delivered_quantity: int
    weighted_tokens: int
    charged_microdollars: int
    model: str
    provider: str | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class TapeGrade:
    """Public grade status without the operator's halt note."""

    grade: str
    halted: bool
    last_cleared_at: datetime | None


@dataclass(frozen=True, slots=True)
class TapeRound:
    """Public record of one clearing round."""

    grade: str
    cleared_at: datetime
    index_level: int | None
    price: int | None
    volume: int
    demand_at_price: int
    supply_at_price: int


@dataclass(frozen=True, slots=True)
class MinuteHistory:
    rounds: tuple[TapeRound, ...]
    prior_trade: TapeRound | None
    prior_lookup_ready: bool


@dataclass(frozen=True, slots=True)
class TapeDay:
    """Public UTC-day summary of one grade's rounds."""

    grade: str
    day: date
    rounds: int
    rounds_traded: int
    volume: int
    vwap: int | None
    low: int | None
    high: int | None
    last_price: int | None
    last_index_level: int | None


# --- Input validators --------------------------------------------------------


def _require_identifier(value: object, name: str) -> str:
    if not isinstance(value, str):
        raise RuleError(f"{name} must be a string")
    if "\x00" in value:
        raise RuleError(f"{name} cannot contain NUL characters")
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise RuleError(f"{name} must be valid UTF-8") from exc
    if not encoded:
        raise RuleError(f"{name} must be a non-empty string")
    if len(encoded) > MAX_IDENTIFIER_BYTES:
        raise RuleError(f"{name} must be at most {MAX_IDENTIFIER_BYTES} UTF-8 bytes")
    return value


def _require_bounded_int(value: object, name: str, *, minimum: int, maximum: int) -> int:
    if not is_whole(value) or not isinstance(value, int):
        raise RuleError(f"{name} must be a whole number")
    if not minimum <= value <= maximum:
        raise RuleError(f"{name} must be between {minimum} and {maximum}")
    return value


def _require_aware_datetime(value: object, name: str) -> datetime:
    if not isinstance(value, datetime):
        raise RuleError(f"{name} must be a timezone-aware datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise RuleError(f"{name} must be timezone-aware")
    try:
        return value.astimezone(UTC)
    except OverflowError as exc:
        raise RuleError(f"{name} is out of range for UTC conversion") from exc


def _require_cursor(value: object, name: str, id_name: str) -> tuple[datetime, str]:
    if not isinstance(value, tuple) or len(value) != 2:
        raise RuleError(f"{name} must be a (datetime, {id_name}) pair")
    ts = _require_aware_datetime(value[0], f"{name}[0]")
    item_id = _require_identifier(value[1], id_name)
    return ts, item_id


def _require_order_status(value: object, name: str) -> OrderStatus:
    if not isinstance(value, OrderStatus):
        raise RuleError(f"{name} must be an OrderStatus member")
    return value


def _require_order_statuses(value: object, name: str) -> tuple[OrderStatus, ...]:
    if isinstance(value, OrderStatus):
        return (value,)
    if isinstance(value, AbstractSet):
        if not value:
            raise RuleError(f"{name} must not be empty")
        statuses = [_require_order_status(item, name) for item in value]
        return tuple(sorted(statuses, key=lambda item: item.value))
    raise RuleError(f"{name} must be an OrderStatus member or a set of OrderStatus members")


# --- Row hydration -----------------------------------------------------------


def _as_utc(value: datetime) -> datetime:
    return value.astimezone(UTC)


def _as_utc_or_none(value: datetime | None) -> datetime | None:
    return value.astimezone(UTC) if value is not None else None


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
        created_at=_as_utc(row[13]),
        updated_at=_as_utc(row[14]),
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
        deadline=_as_utc(row[7]),
        on_deadline=OnDeadline(row[8]),
        hold_microdollars=row[13],
        charged_microdollars=row[14],
        sequence=row[15],
        created_at=_as_utc(row[16]),
        updated_at=_as_utc(row[17]),
    )


def _seller_fill_from_row(row: tuple[Any, ...]) -> SellerFill:
    return SellerFill(
        grant_id=row[0],
        clear_id=int(row[1]),
        grade=row[2],
        offer_id=row[3],
        model=row[4],
        quantity=int(row[5]),
        price=int(row[6]),
        status=GrantStatus(row[7]),
        delivered_quantity=int(row[8]),
        weighted_tokens=int(row[9]),
        charged_microdollars=int(row[10]),
        earned_microdollars=int(row[11]),
        fee_microdollars=int(row[12]),
        created_at=_as_utc(row[13]),
        updated_at=_as_utc(row[14]),
    )


def _seller_day_from_row(row: tuple[Any, ...]) -> SellerDay:
    return SellerDay(
        day=row[0],
        fills=int(row[1]),
        delivered_requests=int(row[2]),
        weighted_tokens=int(row[3]),
        charged_microdollars=int(row[4]),
        earned_microdollars=int(row[5]),
        fee_microdollars=int(row[6]),
    )


def _buyer_fill_from_row(row: tuple[Any, ...]) -> BuyerFill:
    return BuyerFill(
        grant_id=row[0],
        clear_id=int(row[1]),
        grade=row[2],
        quantity=int(row[3]),
        price=int(row[4]),
        status=GrantStatus(row[5]),
        delivered_quantity=int(row[6]),
        weighted_tokens=int(row[7]),
        charged_microdollars=int(row[8]),
        model=row[9],
        provider=row[10],
        created_at=_as_utc(row[11]),
        updated_at=_as_utc(row[12]),
    )


def _tape_grade_from_row(row: tuple[Any, ...]) -> TapeGrade:
    return TapeGrade(
        grade=row[0],
        halted=bool(row[1]),
        last_cleared_at=_as_utc_or_none(row[2]),
    )


def _tape_round_from_row(row: tuple[Any, ...]) -> TapeRound:
    return TapeRound(
        grade=row[0],
        cleared_at=_as_utc(row[1]),
        index_level=int(row[2]) if row[2] is not None else None,
        price=int(row[3]) if row[3] is not None else None,
        volume=int(row[4]),
        demand_at_price=int(row[5]),
        supply_at_price=int(row[6]),
    )


def _tape_day_from_row(grade: str, row: tuple[Any, ...]) -> TapeDay:
    return TapeDay(
        grade=grade,
        day=row[0],
        rounds=int(row[1]),
        rounds_traded=int(row[2]),
        volume=int(row[3]),
        vwap=int(row[4]) if row[4] is not None else None,
        low=int(row[5]) if row[5] is not None else None,
        high=int(row[6]) if row[6] is not None else None,
        last_price=int(row[7]) if row[7] is not None else None,
        last_index_level=int(row[8]) if row[8] is not None else None,
    )


# --- AuctionViews ------------------------------------------------------------


class AuctionViews:
    """Read-only, audience-scoped query views over the token auction database.

    Query execution is bounded by ``statement_timeout_ms`` (raising
    ``ViewTimeout`` when exceeded). Waiting for a free connection from
    ``pool`` is bounded solely by the timeout the pool was built with (this
    class adds no wait bound of its own); a pool that is exhausted, closed, or
    has a full queue of waiting callers raises ``ViewUnavailable``.
    """

    def __init__(
        self,
        pool: ConnectionPool[Any],
        *,
        statement_timeout_ms: int = DEFAULT_STATEMENT_TIMEOUT_MS,
    ) -> None:
        _require_bounded_int(
            statement_timeout_ms,
            "statement_timeout_ms",
            minimum=1,
            maximum=MAX_STATEMENT_TIMEOUT_MS,
        )
        self._pool = pool
        self._statement_timeout_ms = statement_timeout_ms

    @contextmanager
    def _read_tx(self, *, repeatable_read: bool = False) -> Iterator[psycopg.Connection[Any]]:
        """Open one read-only transaction with a transaction-local statement timeout.

        Sets ``REPEATABLE READ`` when ``repeatable_read`` is true so multi-query
        views observe a single snapshot. Waiting for a connection is bounded
        only by the timeout the pool was built with; ``PoolTimeout``,
        ``PoolClosed`` and ``TooManyRequests`` during acquisition raise
        ``ViewUnavailable``. PostgreSQL
        ``QueryCanceled`` during the transaction raises ``ViewTimeout`` and
        leaves the pooled connection clean.
        """
        with ExitStack() as stack:
            try:
                conn = stack.enter_context(self._pool.connection())
            except (PoolTimeout, PoolClosed, TooManyRequests) as exc:
                raise ViewUnavailable(
                    "could not obtain a database connection from the pool"
                ) from exc
            try:
                with conn.transaction():
                    if repeatable_read:
                        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                    conn.execute("SET TRANSACTION READ ONLY")
                    conn.execute(
                        "SELECT set_config('statement_timeout', %s, true)",
                        [f"{self._statement_timeout_ms}ms"],
                    )
                    yield conn
            except errors.QueryCanceled as exc:
                raise ViewTimeout(
                    f"view query exceeded statement_timeout of {self._statement_timeout_ms}ms"
                ) from exc

    # --- Provider side -------------------------------------------------------

    def list_offers(
        self,
        owner: str,
        *,
        limit: int = 100,
        after_sequence: int = 0,
    ) -> tuple[Offer, ...]:
        """Return up to ``limit`` offers belonging to ``owner`` across every status.

        Rows are ordered by ascending ``sequence`` strictly greater than
        ``after_sequence`` (limit 1..500). Never returns offers belonging to
        any other owner.
        """
        _require_identifier(owner, "owner")
        _require_bounded_int(limit, "limit", minimum=1, maximum=MAX_OFFERS_LIMIT)
        _require_bounded_int(after_sequence, "after_sequence", minimum=0, maximum=_MAX_BIGINT)

        with self._read_tx() as conn:
            rows = conn.execute(
                """
                SELECT offer_id, grade, owner, provider, model, status, paused_for,
                       limit_price, limit_bps, max_concurrency, in_flight, reveal_provider,
                       sequence, created_at, updated_at
                FROM auction_offers
                WHERE owner = %s AND sequence > %s
                ORDER BY sequence ASC
                LIMIT %s
                """,
                [owner, after_sequence, limit],
            ).fetchall()
            return tuple(_offer_from_row(row) for row in rows)

    def seller_fills(
        self,
        seller: str,
        *,
        limit: int = 50,
        before: tuple[datetime, str] | None = None,
        offer_id: str | None = None,
    ) -> tuple[SellerFill, ...]:
        """Return up to ``limit`` fills for ``seller``, newest first by ``(created_at, grant_id)``.

        Pass the ``(created_at, grant_id)`` of the last row from the previous
        page as ``before`` to paginate (limit 1..200). When ``offer_id`` is
        given, filters to grants on that offer owned by ``seller`` (another
        account's ``offer_id`` yields an empty tuple). Earnings and fees come
        from the grant's ``charge`` row in ``auction_ledger_outbox`` and are
        zero when no charge row exists.

        Never returns grants belonging to another seller, and never exposes
        ``buyer``, ``order_id``, ``batch_id``, or ``claimed_by``.
        """
        _require_identifier(seller, "seller")
        _require_bounded_int(limit, "limit", minimum=1, maximum=MAX_FILLS_LIMIT)
        cursor = _require_cursor(before, "before", "grant_id") if before is not None else None
        if offer_id is not None:
            _require_identifier(offer_id, "offer_id")

        with self._read_tx() as conn:
            if offer_id is None and cursor is None:
                rows = conn.execute(
                    """
                    SELECT g.grant_id, g.clear_id, g.grade, g.offer_id, f.model,
                           g.quantity, g.price, g.status, g.delivered_quantity,
                           g.weighted_tokens, g.charged_microdollars,
                           COALESCE(o.provider_microdollars, 0) AS earned_microdollars,
                           COALESCE(o.fee_microdollars, 0) AS fee_microdollars,
                           g.created_at, g.updated_at
                    FROM (
                        SELECT grant_id, clear_id, grade, offer_id, quantity, price,
                               status, delivered_quantity, weighted_tokens,
                               charged_microdollars, created_at, updated_at
                        FROM auction_grants
                        WHERE seller = %s
                        ORDER BY created_at DESC, grant_id DESC
                        LIMIT %s
                    ) g
                    JOIN auction_offers f ON f.offer_id = g.offer_id AND f.owner = %s
                    LEFT JOIN LATERAL (
                        SELECT provider_microdollars, fee_microdollars
                        FROM auction_ledger_outbox
                        WHERE grant_id = g.grant_id AND kind = 'charge'
                        LIMIT 1
                    ) o ON true
                    ORDER BY g.created_at DESC, g.grant_id DESC
                    """,
                    [seller, limit, seller],
                ).fetchall()
            elif offer_id is None:
                assert cursor is not None
                before_ts, before_grant_id = cursor
                rows = conn.execute(
                    """
                    SELECT g.grant_id, g.clear_id, g.grade, g.offer_id, f.model,
                           g.quantity, g.price, g.status, g.delivered_quantity,
                           g.weighted_tokens, g.charged_microdollars,
                           COALESCE(o.provider_microdollars, 0) AS earned_microdollars,
                           COALESCE(o.fee_microdollars, 0) AS fee_microdollars,
                           g.created_at, g.updated_at
                    FROM (
                        SELECT grant_id, clear_id, grade, offer_id, quantity, price,
                               status, delivered_quantity, weighted_tokens,
                               charged_microdollars, created_at, updated_at
                        FROM auction_grants
                        WHERE seller = %s
                          AND (created_at, grant_id) < (%s, %s)
                        ORDER BY created_at DESC, grant_id DESC
                        LIMIT %s
                    ) g
                    JOIN auction_offers f ON f.offer_id = g.offer_id AND f.owner = %s
                    LEFT JOIN LATERAL (
                        SELECT provider_microdollars, fee_microdollars
                        FROM auction_ledger_outbox
                        WHERE grant_id = g.grant_id AND kind = 'charge'
                        LIMIT 1
                    ) o ON true
                    ORDER BY g.created_at DESC, g.grant_id DESC
                    """,
                    [seller, before_ts, before_grant_id, limit, seller],
                ).fetchall()
            elif cursor is None:
                rows = conn.execute(
                    """
                    SELECT g.grant_id, g.clear_id, g.grade, g.offer_id, f.model,
                           g.quantity, g.price, g.status, g.delivered_quantity,
                           g.weighted_tokens, g.charged_microdollars,
                           COALESCE(o.provider_microdollars, 0) AS earned_microdollars,
                           COALESCE(o.fee_microdollars, 0) AS fee_microdollars,
                           g.created_at, g.updated_at
                    FROM (
                        SELECT grant_id, clear_id, grade, offer_id, quantity, price,
                               status, delivered_quantity, weighted_tokens,
                               charged_microdollars, created_at, updated_at
                        FROM auction_grants
                        WHERE seller = %s
                          AND offer_id = %s
                        ORDER BY created_at DESC, grant_id DESC
                        LIMIT %s
                    ) g
                    JOIN auction_offers f ON f.offer_id = g.offer_id AND f.owner = %s
                    LEFT JOIN LATERAL (
                        SELECT provider_microdollars, fee_microdollars
                        FROM auction_ledger_outbox
                        WHERE grant_id = g.grant_id AND kind = 'charge'
                        LIMIT 1
                    ) o ON true
                    ORDER BY g.created_at DESC, g.grant_id DESC
                    """,
                    [seller, offer_id, limit, seller],
                ).fetchall()
            else:
                before_ts, before_grant_id = cursor
                rows = conn.execute(
                    """
                    SELECT g.grant_id, g.clear_id, g.grade, g.offer_id, f.model,
                           g.quantity, g.price, g.status, g.delivered_quantity,
                           g.weighted_tokens, g.charged_microdollars,
                           COALESCE(o.provider_microdollars, 0) AS earned_microdollars,
                           COALESCE(o.fee_microdollars, 0) AS fee_microdollars,
                           g.created_at, g.updated_at
                    FROM (
                        SELECT grant_id, clear_id, grade, offer_id, quantity, price,
                               status, delivered_quantity, weighted_tokens,
                               charged_microdollars, created_at, updated_at
                        FROM auction_grants
                        WHERE seller = %s
                          AND offer_id = %s
                          AND (created_at, grant_id) < (%s, %s)
                        ORDER BY created_at DESC, grant_id DESC
                        LIMIT %s
                    ) g
                    JOIN auction_offers f ON f.offer_id = g.offer_id AND f.owner = %s
                    LEFT JOIN LATERAL (
                        SELECT provider_microdollars, fee_microdollars
                        FROM auction_ledger_outbox
                        WHERE grant_id = g.grant_id AND kind = 'charge'
                        LIMIT 1
                    ) o ON true
                    ORDER BY g.created_at DESC, g.grant_id DESC
                    """,
                    [seller, offer_id, before_ts, before_grant_id, limit, seller],
                ).fetchall()
            return tuple(_seller_fill_from_row(row) for row in rows)

    def seller_daily(self, seller: str, *, days: int = 30) -> tuple[SellerDay, ...]:
        """Return one UTC-day rollup per day with settled fills for ``seller``, newest first.

        Covers the last ``days`` whole UTC days including today (1..92) by the
        database clock, assigning each settled grant to the UTC date of its
        ``updated_at``. Never includes other sellers' grants, non-settled
        grants (offered, claimed, or lapsed), days with zero settled grants,
        or any buyer/order/gateway identity.
        """
        _require_identifier(seller, "seller")
        _require_bounded_int(days, "days", minimum=1, maximum=MAX_DAILY_DAYS)

        with self._read_tx() as conn:
            rows = conn.execute(
                """
                SELECT (g.updated_at AT TIME ZONE 'UTC')::date AS day,
                       COUNT(*) AS fills,
                       SUM(g.delivered_quantity) AS delivered_requests,
                       SUM(g.weighted_tokens) AS weighted_tokens,
                       SUM(g.charged_microdollars) AS charged_microdollars,
                       SUM(COALESCE(o.provider_microdollars, 0)) AS earned_microdollars,
                       SUM(COALESCE(o.fee_microdollars, 0)) AS fee_microdollars
                FROM auction_grants g
                LEFT JOIN LATERAL (
                    SELECT provider_microdollars, fee_microdollars
                    FROM auction_ledger_outbox
                    WHERE grant_id = g.grant_id AND kind = 'charge'
                    LIMIT 1
                ) o ON true
                WHERE g.seller = %s
                  AND g.status = 'settled'
                  AND g.updated_at >= (((now() AT TIME ZONE 'UTC')::date - %s)::timestamp AT TIME ZONE 'UTC')
                  AND g.updated_at < (((now() AT TIME ZONE 'UTC')::date + 1)::timestamp AT TIME ZONE 'UTC')
                GROUP BY 1
                ORDER BY 1 DESC
                """,
                [seller, days - 1],
            ).fetchall()
            return tuple(_seller_day_from_row(row) for row in rows)

    # --- Buyer side ----------------------------------------------------------

    def list_orders(
        self,
        owner: str,
        *,
        limit: int = 50,
        before: tuple[datetime, str] | None = None,
        status: OrderStatus | AbstractSet[OrderStatus] | None = None,
    ) -> tuple[Order, ...]:
        """Return up to ``limit`` orders belonging to ``owner``, newest first by ``(created_at, order_id)``.

        Pass the ``(created_at, order_id)`` of the last row from the previous
        page as ``before`` to paginate (limit 1..200). When ``status`` is given
        as a single ``OrderStatus`` or a non-empty set of ``OrderStatus``
        members, returns only orders in those statuses. Never returns orders
        belonging to any other owner.
        """
        _require_identifier(owner, "owner")
        _require_bounded_int(limit, "limit", minimum=1, maximum=MAX_ORDERS_LIMIT)
        cursor = _require_cursor(before, "before", "order_id") if before is not None else None
        statuses = _require_order_statuses(status, "status") if status is not None else None

        with self._read_tx() as conn:
            if statuses is None and cursor is None:
                rows = conn.execute(
                    """
                    SELECT order_id, grade, owner, batch_id, status, limit_price, limit_bps,
                           deadline, on_deadline, quantity, open_quantity, granted_quantity,
                           done_quantity, hold_microdollars, charged_microdollars, sequence,
                           created_at, updated_at, api_key_hash
                    FROM auction_orders
                    WHERE owner = %s
                    ORDER BY created_at DESC, order_id DESC
                    LIMIT %s
                    """,
                    [owner, limit],
                ).fetchall()
            elif statuses is None:
                assert cursor is not None
                before_ts, before_order_id = cursor
                rows = conn.execute(
                    """
                    SELECT order_id, grade, owner, batch_id, status, limit_price, limit_bps,
                           deadline, on_deadline, quantity, open_quantity, granted_quantity,
                           done_quantity, hold_microdollars, charged_microdollars, sequence,
                           created_at, updated_at, api_key_hash
                    FROM auction_orders
                    WHERE owner = %s
                      AND (created_at, order_id) < (%s, %s)
                    ORDER BY created_at DESC, order_id DESC
                    LIMIT %s
                    """,
                    [owner, before_ts, before_order_id, limit],
                ).fetchall()
            elif len(statuses) == 1 and cursor is None:
                rows = conn.execute(
                    """
                    SELECT order_id, grade, owner, batch_id, status, limit_price, limit_bps,
                           deadline, on_deadline, quantity, open_quantity, granted_quantity,
                           done_quantity, hold_microdollars, charged_microdollars, sequence,
                           created_at, updated_at, api_key_hash
                    FROM auction_orders
                    WHERE owner = %s
                      AND status = %s
                    ORDER BY created_at DESC, order_id DESC
                    LIMIT %s
                    """,
                    [owner, statuses[0].value, limit],
                ).fetchall()
            elif len(statuses) == 1:
                assert cursor is not None
                before_ts, before_order_id = cursor
                rows = conn.execute(
                    """
                    SELECT order_id, grade, owner, batch_id, status, limit_price, limit_bps,
                           deadline, on_deadline, quantity, open_quantity, granted_quantity,
                           done_quantity, hold_microdollars, charged_microdollars, sequence,
                           created_at, updated_at, api_key_hash
                    FROM auction_orders
                    WHERE owner = %s
                      AND status = %s
                      AND (created_at, order_id) < (%s, %s)
                    ORDER BY created_at DESC, order_id DESC
                    LIMIT %s
                    """,
                    [owner, statuses[0].value, before_ts, before_order_id, limit],
                ).fetchall()
            elif frozenset(statuses) == OPEN_ORDER_STATUSES and cursor is None:
                # The open set is written out, not bound: a generic plan
                # cannot see a bound array, and auction_orders_open_by_owner
                # is partial on exactly this set. The test of this branch
                # checks the list against OPEN_ORDER_STATUSES and the index.
                rows = conn.execute(
                    """
                    SELECT order_id, grade, owner, batch_id, status, limit_price, limit_bps,
                           deadline, on_deadline, quantity, open_quantity, granted_quantity,
                           done_quantity, hold_microdollars, charged_microdollars, sequence,
                           created_at, updated_at, api_key_hash
                    FROM auction_orders
                    WHERE owner = %s
                      AND status IN ('new', 'partially_filled', 'pending_new')
                    ORDER BY created_at DESC, order_id DESC
                    LIMIT %s
                    """,
                    [owner, limit],
                ).fetchall()
            elif frozenset(statuses) == OPEN_ORDER_STATUSES:
                assert cursor is not None
                before_ts, before_order_id = cursor
                rows = conn.execute(
                    """
                    SELECT order_id, grade, owner, batch_id, status, limit_price, limit_bps,
                           deadline, on_deadline, quantity, open_quantity, granted_quantity,
                           done_quantity, hold_microdollars, charged_microdollars, sequence,
                           created_at, updated_at, api_key_hash
                    FROM auction_orders
                    WHERE owner = %s
                      AND status IN ('new', 'partially_filled', 'pending_new')
                      AND (created_at, order_id) < (%s, %s)
                    ORDER BY created_at DESC, order_id DESC
                    LIMIT %s
                    """,
                    [owner, before_ts, before_order_id, limit],
                ).fetchall()
            elif cursor is None:
                status_values = [item.value for item in statuses]
                rows = conn.execute(
                    """
                    SELECT order_id, grade, owner, batch_id, status, limit_price, limit_bps,
                           deadline, on_deadline, quantity, open_quantity, granted_quantity,
                           done_quantity, hold_microdollars, charged_microdollars, sequence,
                           created_at, updated_at, api_key_hash
                    FROM auction_orders
                    WHERE owner = %s
                      AND status = ANY(%s)
                    ORDER BY created_at DESC, order_id DESC
                    LIMIT %s
                    """,
                    [owner, status_values, limit],
                ).fetchall()
            else:
                before_ts, before_order_id = cursor
                status_values = [item.value for item in statuses]
                rows = conn.execute(
                    """
                    SELECT order_id, grade, owner, batch_id, status, limit_price, limit_bps,
                           deadline, on_deadline, quantity, open_quantity, granted_quantity,
                           done_quantity, hold_microdollars, charged_microdollars, sequence,
                           created_at, updated_at, api_key_hash
                    FROM auction_orders
                    WHERE owner = %s
                      AND status = ANY(%s)
                      AND (created_at, order_id) < (%s, %s)
                    ORDER BY created_at DESC, order_id DESC
                    LIMIT %s
                    """,
                    [owner, status_values, before_ts, before_order_id, limit],
                ).fetchall()
            return tuple(_order_from_row(row) for row in rows)

    def get_order_for(self, owner: str, order_id: str) -> Order:
        """Return ``order_id`` when it belongs to ``owner``; otherwise raise ``NotFoundError``.

        Another account's ``order_id`` raises the exact same ``NotFoundError``
        and message as a missing ``order_id``. Never returns another account's
        order or confirms whether a foreign ``order_id`` exists.
        """
        _require_identifier(owner, "owner")
        _require_identifier(order_id, "order_id")

        with self._read_tx() as conn:
            row = conn.execute(
                """
                SELECT order_id, grade, owner, batch_id, status, limit_price, limit_bps,
                       deadline, on_deadline, quantity, open_quantity, granted_quantity,
                       done_quantity, hold_microdollars, charged_microdollars, sequence,
                       created_at, updated_at, api_key_hash
                FROM auction_orders
                WHERE order_id = %s AND owner = %s
                """,
                [order_id, owner],
            ).fetchone()
            if row is None:
                raise NotFoundError(f"order {order_id!r} does not exist")
            return _order_from_row(row)

    def get_order_for_batch(self, owner: str, batch_id: str) -> Order:
        """Return the order for ``batch_id`` when it belongs to ``owner``; otherwise raise ``NotFoundError``.

        Another account's ``batch_id`` raises the exact same ``NotFoundError``
        and message as a missing ``batch_id``. Never returns another account's
        order or confirms whether a foreign ``batch_id`` exists.
        """
        _require_identifier(owner, "owner")
        _require_identifier(batch_id, "batch_id")

        with self._read_tx() as conn:
            row = conn.execute(
                """
                SELECT order_id, grade, owner, batch_id, status, limit_price, limit_bps,
                       deadline, on_deadline, quantity, open_quantity, granted_quantity,
                       done_quantity, hold_microdollars, charged_microdollars, sequence,
                       created_at, updated_at, api_key_hash
                FROM auction_orders
                WHERE batch_id = %s AND owner = %s
                """,
                [batch_id, owner],
            ).fetchone()
            if row is None:
                raise NotFoundError(f"order for batch {batch_id!r} does not exist")
            return _order_from_row(row)

    def order_fills(self, owner: str, order_id: str) -> tuple[BuyerFill, ...]:
        """Return all fills for ``owner``'s ``order_id``, oldest first by ``(created_at, grant_id)``.

        Raises ``NotFoundError`` with the same message as ``get_order_for`` when
        ``order_id`` does not exist or belongs to another account. Includes the
        offer's ``provider`` name only when ``reveal_provider`` is true at read
        time (otherwise ``None``). Never exposes ``seller``, ``offer_id``,
        ``claimed_by``, or an unrevealed provider's name.
        """
        _require_identifier(owner, "owner")
        _require_identifier(order_id, "order_id")

        with self._read_tx() as conn:
            rows = conn.execute(
                """
                SELECT o.order_id,
                       g.grant_id, g.clear_id, g.grade, g.quantity, g.price, g.status,
                       g.delivered_quantity, g.weighted_tokens, g.charged_microdollars,
                       f.model,
                       CASE WHEN f.reveal_provider THEN f.provider ELSE NULL END AS provider,
                       g.created_at, g.updated_at
                FROM auction_orders o
                LEFT JOIN auction_grants g
                    ON g.order_id = o.order_id AND g.buyer = o.owner
                LEFT JOIN auction_offers f
                    ON f.offer_id = g.offer_id
                WHERE o.order_id = %s AND o.owner = %s
                ORDER BY g.created_at ASC, g.grant_id ASC
                """,
                [order_id, owner],
            ).fetchall()
            if not rows:
                raise NotFoundError(f"order {order_id!r} does not exist")
            if len(rows) == 1 and rows[0][1] is None:
                return ()
            return tuple(_buyer_fill_from_row(row[1:]) for row in rows)

    # --- Public tape ---------------------------------------------------------

    def minute_history(self, grade: str, *, end: datetime) -> MinuteHistory:
        """Scheduled rounds in a 24h window, plus the preceding match if available.

        Never includes Instant pay-as-bid fills or identities of either party.
        """
        _require_identifier(grade, "grade")
        end = _require_aware_datetime(end, "end").replace(second=0, microsecond=0)
        start = end - timedelta(days=1)
        with self._read_tx(repeatable_read=True) as conn:
            # During a rolling schema update never fall back to scanning the audit log.
            ready = conn.execute(
                """SELECT EXISTS(SELECT FROM pg_index WHERE indisvalid AND indrelid = to_regclass('auction_events')
                                 AND indexrelid = to_regclass('auction_events_minute_tape')),
                          EXISTS(SELECT FROM pg_index WHERE indisvalid AND indrelid = to_regclass('auction_events')
                                 AND indexrelid = to_regclass('auction_events_matched_minute'))"""
            ).fetchone()
            if not ready or not ready[0]:
                raise ViewUnavailable("minute tape index is not available")
            rows = conn.execute(
                """
                SELECT c.grade, c.cleared_at, c.index_level, c.price, c.volume,
                       c.demand_at_price, c.supply_at_price
                FROM auction_events e JOIN auction_clears c ON c.clear_id = e.clear_id AND c.grade = e.grade
                WHERE e.grade = %s AND e.at >= %s AND e.at < %s
                  AND e.kind = 'round_cleared' AND NOT (e.detail ? 'solo')
                ORDER BY e.at DESC LIMIT 1440
                """,
                [grade, start, end],
            ).fetchall()
            prior = None
            if ready[1]:
                prior = conn.execute(
                    """
                    SELECT c.grade, c.cleared_at, c.index_level, c.price, c.volume,
                           c.demand_at_price, c.supply_at_price
                    FROM auction_events e JOIN auction_clears c ON c.clear_id = e.clear_id AND c.grade = e.grade
                    WHERE e.grade = %s AND e.at < %s AND c.volume > 0 AND c.price IS NOT NULL
                      AND e.kind = 'round_cleared' AND NOT (e.detail ? 'solo') AND NOT (e.detail @> '{"volume":0}')
                    ORDER BY e.at DESC LIMIT 1
                    """,
                    [grade, start],
                ).fetchone()
            return MinuteHistory(tuple(_tape_round_from_row(row) for row in rows),
                                 _tape_round_from_row(prior) if prior else None, ready[1])

    def list_grades(self) -> tuple[TapeGrade, ...]:
        """Return every registered grade ordered by grade name ascending.

        Never returns ``halted_reason`` (an operator note) or any account,
        order, offer, grant, or provider information.
        """
        with self._read_tx() as conn:
            rows = conn.execute(
                """
                SELECT grade, halted, last_cleared_at
                FROM auction_grades
                ORDER BY grade ASC
                """
            ).fetchall()
            return tuple(_tape_grade_from_row(row) for row in rows)

    def latest_rounds(self) -> tuple[TapeRound, ...]:
        """Return the most recent clearing round of each grade that has one, ordered by grade.

        Grades that have never cleared are omitted. Never returns any account,
        order, offer, grant, provider, or operator halt note.
        """
        with self._read_tx() as conn:
            rows = conn.execute(
                """
                SELECT c.grade, c.cleared_at, c.index_level, c.price, c.volume,
                       c.demand_at_price, c.supply_at_price
                FROM auction_grades g
                CROSS JOIN LATERAL (
                    SELECT grade, cleared_at, index_level, price, volume,
                           demand_at_price, supply_at_price
                    FROM auction_clears
                    WHERE grade = g.grade
                    ORDER BY cleared_at DESC
                    LIMIT 1
                ) c
                ORDER BY g.grade ASC
                """
            ).fetchall()
            return tuple(_tape_round_from_row(row) for row in rows)

    def list_rounds(
        self,
        grade: str,
        *,
        limit: int = 120,
        before: datetime | None = None,
    ) -> tuple[TapeRound, ...]:
        """Return up to ``limit`` clearing rounds for ``grade``, newest first by ``cleared_at``.

        When ``before`` is given, returns rounds with ``cleared_at < before``
        (limit 1..1500). An unknown grade returns an empty tuple. Never returns
        rounds of other grades or any account, order, offer, grant, or provider
        information.
        """
        _require_identifier(grade, "grade")
        _require_bounded_int(limit, "limit", minimum=1, maximum=MAX_ROUNDS_LIMIT)
        before_ts = _require_aware_datetime(before, "before") if before is not None else None

        with self._read_tx() as conn:
            if before_ts is None:
                rows = conn.execute(
                    """
                    SELECT grade, cleared_at, index_level, price, volume,
                           demand_at_price, supply_at_price
                    FROM auction_clears
                    WHERE grade = %s
                    ORDER BY cleared_at DESC
                    LIMIT %s
                    """,
                    [grade, limit],
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT grade, cleared_at, index_level, price, volume,
                           demand_at_price, supply_at_price
                    FROM auction_clears
                    WHERE grade = %s AND cleared_at < %s
                    ORDER BY cleared_at DESC
                    LIMIT %s
                    """,
                    [grade, before_ts, limit],
                ).fetchall()
            return tuple(_tape_round_from_row(row) for row in rows)

    def daily_summary(self, grade: str, *, days: int = 30) -> tuple[TapeDay, ...]:
        """Return one UTC-day tape summary per day ``grade`` ran at least one round, newest first.

        Covers the last ``days`` whole UTC days including today (1..92) by the
        database clock. ``vwap`` is the exact volume-weighted average price
        rounded half up to a whole price unit (``None`` when nothing traded),
        ``low``/``high``/``last_price`` consider only traded rounds, and
        ``last_index_level`` is the day's last non-null index level. An unknown
        grade returns an empty tuple. Never includes other grades or any
        account, order, offer, grant, or provider information.
        """
        _require_identifier(grade, "grade")
        _require_bounded_int(days, "days", minimum=1, maximum=MAX_DAILY_DAYS)

        with self._read_tx() as conn:
            rows = conn.execute(
                """
                SELECT (cleared_at AT TIME ZONE 'UTC')::date AS day,
                       COUNT(*) AS rounds,
                       COUNT(*) FILTER (WHERE volume > 0) AS rounds_traded,
                       SUM(volume) AS volume,
                       CASE
                           WHEN SUM(volume) > 0 THEN
                               div(
                                   2 * SUM(price::numeric * volume::numeric) FILTER (WHERE volume > 0)
                                   + SUM(volume::numeric) FILTER (WHERE volume > 0),
                                   2 * SUM(volume::numeric) FILTER (WHERE volume > 0)
                               )
                           ELSE NULL
                       END AS vwap,
                       MIN(price) FILTER (WHERE volume > 0) AS low,
                       MAX(price) FILTER (WHERE volume > 0) AS high,
                       (ARRAY_AGG(price ORDER BY cleared_at DESC) FILTER (WHERE volume > 0))[1] AS last_price,
                       (ARRAY_AGG(index_level ORDER BY cleared_at DESC) FILTER (WHERE index_level IS NOT NULL))[1] AS last_index_level
                FROM auction_clears
                WHERE grade = %s
                  AND cleared_at >= (((now() AT TIME ZONE 'UTC')::date - %s)::timestamp AT TIME ZONE 'UTC')
                  AND cleared_at < (((now() AT TIME ZONE 'UTC')::date + 1)::timestamp AT TIME ZONE 'UTC')
                GROUP BY 1
                ORDER BY 1 DESC
                """,
                [grade, days - 1],
            ).fetchall()
            return tuple(_tape_day_from_row(grade, row) for row in rows)


__all__ = [
    "AuctionViews",
    "BuyerFill",
    "DEFAULT_STATEMENT_TIMEOUT_MS",
    "MAX_DAILY_DAYS",
    "MAX_FILLS_LIMIT",
    "MAX_OFFERS_LIMIT",
    "MAX_ORDERS_LIMIT",
    "MAX_ROUNDS_LIMIT",
    "MAX_STATEMENT_TIMEOUT_MS",
    "NotFoundError",
    "Offer",
    "Order",
    "RuleError",
    "SellerDay",
    "SellerFill",
    "TapeDay",
    "TapeGrade",
    "TapeRound",
    "ViewTimeout",
    "ViewUnavailable",
]
