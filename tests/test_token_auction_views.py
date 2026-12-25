"""Tests for the read-only token auction views (``views.py``).

Pure checks run without a database. Database tests follow
``test_token_auction_book.py``: they run when ``TR_CONFORMANCE_POSTGRES_DSN``
is set and skip otherwise. Each test gets its own scratch schema applied via
``AuctionBook.apply_schema()`` and dropped on exit.
"""

from __future__ import annotations

import dataclasses
import inspect
import os
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import psycopg
import pytest
from psycopg import errors, sql
from psycopg_pool import ConnectionPool, PoolClosed, PoolTimeout, TooManyRequests

import trusted_router.token_auction.views as views_mod
from tests.patience import HANG
from trusted_router.token_auction.book import (
    MAX_IDENTIFIER_BYTES,
    AuctionBook,
    AuctionError,
    NotFoundError,
    Offer,
    Order,
    OutboxKind,
    RuleError,
)
from trusted_router.token_auction.lifecycle import (
    BOOK_STATUSES,
    OFFER_PAUSED_FOR_ERRORS,
    OPEN_ORDER_STATUSES,
    GrantStatus,
    OfferStatus,
    OrderStatus,
)
from trusted_router.token_auction.pricing import split_fee, usage_cost_microdollars, weighted_tokens
from trusted_router.token_auction.views import (
    MAX_DAILY_DAYS,
    MAX_FILLS_LIMIT,
    MAX_OFFERS_LIMIT,
    MAX_ORDERS_LIMIT,
    MAX_ROUNDS_LIMIT,
    MAX_STATEMENT_TIMEOUT_MS,
    AuctionViews,
    BuyerFill,
    SellerDay,
    SellerFill,
    TapeDay,
    TapeGrade,
    TapeRound,
    ViewTimeout,
    ViewUnavailable,
)

# --- Pure (no-database) tests ------------------------------------------------


def test_view_timeout_and_view_unavailable_are_distinct_auction_errors() -> None:
    assert issubclass(ViewTimeout, AuctionError)
    assert issubclass(ViewUnavailable, AuctionError)
    assert issubclass(ViewTimeout, Exception)
    assert issubclass(ViewUnavailable, Exception)
    assert not issubclass(ViewUnavailable, ViewTimeout)
    assert not issubclass(ViewTimeout, ViewUnavailable)
    assert "ViewUnavailable" in views_mod.__all__


class _NoOpConn:
    @contextmanager
    def transaction(self) -> Iterator[None]:
        yield

    def execute(self, query: Any, params: Any = None) -> Any:
        return None


class _NoOpPool:
    @contextmanager
    def connection(self) -> Iterator[_NoOpConn]:
        yield _NoOpConn()


def test_read_tx_does_not_mistake_caller_pool_errors_for_view_unavailable() -> None:
    """PoolTimeout or PoolClosed raised inside a _read_tx block propagates unchanged."""
    views = AuctionViews(_NoOpPool())  # type: ignore[arg-type]

    with pytest.raises(PoolTimeout, match="caller timeout"):
        with views._read_tx():
            raise PoolTimeout("caller timeout")

    with pytest.raises(PoolClosed, match="caller closed"):
        with views._read_tx():
            raise PoolClosed("caller closed")


def test_result_dataclasses_are_frozen_and_enforce_audience_boundaries() -> None:
    """Every view result type is frozen and omits every field forbidden to its audience."""
    for cls in (SellerFill, SellerDay, BuyerFill, TapeGrade, TapeRound, TapeDay):
        assert cls.__dataclass_params__.frozen  # type: ignore[attr-defined]

    seller_fill_fields = {f.name for f in dataclasses.fields(SellerFill)}
    assert seller_fill_fields == {
        "grant_id",
        "clear_id",
        "grade",
        "offer_id",
        "model",
        "quantity",
        "price",
        "status",
        "delivered_quantity",
        "weighted_tokens",
        "charged_microdollars",
        "earned_microdollars",
        "fee_microdollars",
        "created_at",
        "updated_at",
    }
    assert seller_fill_fields.isdisjoint(
        {"buyer", "seller", "owner", "order_id", "batch_id", "claimed_by", "provider"}
    )

    seller_day_fields = {f.name for f in dataclasses.fields(SellerDay)}
    assert seller_day_fields == {
        "day",
        "fills",
        "delivered_requests",
        "weighted_tokens",
        "charged_microdollars",
        "earned_microdollars",
        "fee_microdollars",
    }
    assert seller_day_fields.isdisjoint(
        {"buyer", "seller", "owner", "order_id", "batch_id", "offer_id", "claimed_by", "provider"}
    )

    buyer_fill_fields = {f.name for f in dataclasses.fields(BuyerFill)}
    assert buyer_fill_fields == {
        "grant_id",
        "clear_id",
        "grade",
        "quantity",
        "price",
        "status",
        "delivered_quantity",
        "weighted_tokens",
        "charged_microdollars",
        "model",
        "provider",
        "created_at",
        "updated_at",
    }
    assert buyer_fill_fields.isdisjoint(
        {"buyer", "seller", "owner", "order_id", "batch_id", "offer_id", "claimed_by"}
    )

    tape_grade_fields = {f.name for f in dataclasses.fields(TapeGrade)}
    assert tape_grade_fields == {"grade", "halted", "last_cleared_at"}
    assert tape_grade_fields.isdisjoint(
        {
            "halted_reason",
            "buyer",
            "seller",
            "owner",
            "order_id",
            "batch_id",
            "offer_id",
            "claimed_by",
            "provider",
        }
    )

    tape_round_fields = {f.name for f in dataclasses.fields(TapeRound)}
    assert tape_round_fields == {
        "grade",
        "cleared_at",
        "index_level",
        "price",
        "volume",
        "demand_at_price",
        "supply_at_price",
    }
    assert tape_round_fields.isdisjoint(
        {"buyer", "seller", "owner", "order_id", "batch_id", "offer_id", "claimed_by", "provider"}
    )

    tape_day_fields = {f.name for f in dataclasses.fields(TapeDay)}
    assert tape_day_fields == {
        "grade",
        "day",
        "rounds",
        "rounds_traded",
        "volume",
        "vwap",
        "low",
        "high",
        "last_price",
        "last_index_level",
    }
    assert tape_day_fields.isdisjoint(
        {"buyer", "seller", "owner", "order_id", "batch_id", "offer_id", "claimed_by", "provider"}
    )


class _ForbidSqlPool:
    """Pool stand-in that fails the test if any SQL connection is requested."""

    def connection(self) -> Any:
        raise AssertionError("SQL must not run when input validation should fail")


def test_constructor_refuses_bad_statement_timeout() -> None:
    for bad in (0, -1, True, False, 10.0, "100", None, MAX_STATEMENT_TIMEOUT_MS + 1, 2**63):
        with pytest.raises(RuleError):
            AuctionViews(_ForbidSqlPool(), statement_timeout_ms=bad)  # type: ignore[arg-type]


_NO_SQL_VIEWS = AuctionViews(_ForbidSqlPool())  # type: ignore[arg-type]
_AWARE_TS = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
_NAIVE_TS = datetime(2026, 6, 1, 12, 0, 0)
_OVER_ID = "é" * 128  # 256 UTF-8 bytes == MAX_IDENTIFIER_BYTES + 1


@pytest.mark.parametrize(
    "call",
    [
        # Bad identifiers: empty, NUL, lone surrogate, >255 UTF-8 bytes, non-string.
        lambda v: v.list_offers(""),
        lambda v: v.list_offers("bad\x00owner"),
        lambda v: v.list_offers("bad\ud800owner"),
        lambda v: v.list_offers(_OVER_ID),
        lambda v: v.list_offers(123),  # type: ignore[arg-type]
        lambda v: v.seller_fills(""),
        lambda v: v.seller_fills("bad\x00seller"),
        lambda v: v.seller_fills("bad\ud800seller"),
        lambda v: v.seller_fills(_OVER_ID),
        lambda v: v.seller_fills("seller-1", offer_id=""),
        lambda v: v.seller_fills("seller-1", offer_id="bad\x00offer"),
        lambda v: v.seller_fills("seller-1", offer_id="bad\ud800offer"),
        lambda v: v.seller_fills("seller-1", offer_id=_OVER_ID),
        lambda v: v.seller_fills("seller-1", offer_id=123),  # type: ignore[arg-type]
        lambda v: v.seller_daily(""),
        lambda v: v.seller_daily("bad\x00seller"),
        lambda v: v.seller_daily("bad\ud800seller"),
        lambda v: v.seller_daily(_OVER_ID),
        # Bad limits, sequences, days.
        lambda v: v.list_offers("s", limit=0),
        lambda v: v.list_offers("s", limit=-1),
        lambda v: v.list_offers("s", limit=True),
        lambda v: v.list_offers("s", limit=10.0),  # type: ignore[arg-type]
        lambda v: v.list_offers("s", limit=MAX_OFFERS_LIMIT + 1),
        lambda v: v.list_offers("s", limit=2**63),
        lambda v: v.list_offers("s", after_sequence=-1),
        lambda v: v.list_offers("s", after_sequence=True),
        lambda v: v.list_offers("s", after_sequence=2**63),
        lambda v: v.seller_fills("s", limit=0),
        lambda v: v.seller_fills("s", limit=True),
        lambda v: v.seller_fills("s", limit=MAX_FILLS_LIMIT + 1),
        lambda v: v.seller_daily("s", days=0),
        lambda v: v.seller_daily("s", days=-1),
        lambda v: v.seller_daily("s", days=True),
        lambda v: v.seller_daily("s", days=MAX_DAILY_DAYS + 1),
        # Bad cursors.
        lambda v: v.seller_fills("s", before=(_NAIVE_TS, "g1")),
        lambda v: v.seller_fills("s", before=(_AWARE_TS, "")),
        lambda v: v.seller_fills("s", before=(_AWARE_TS, "bad\x00id")),
        lambda v: v.seller_fills("s", before=(_AWARE_TS, "bad\ud800id")),
        lambda v: v.seller_fills("s", before=(_AWARE_TS, _OVER_ID)),
        lambda v: v.seller_fills("s", before=(_AWARE_TS,)),  # type: ignore[arg-type]
        lambda v: v.seller_fills("s", before="ab"),  # type: ignore[arg-type]
        lambda v: v.seller_fills("s", before=[_AWARE_TS, "g1"]),  # type: ignore[arg-type]
        lambda v: v.seller_fills("s", before=(_AWARE_TS.date(), "g1")),  # type: ignore[arg-type]
    ],
)
def test_provider_bad_arguments_fail_before_sql(call: Callable[[AuctionViews], object]) -> None:
    assert len(_OVER_ID.encode("utf-8")) == MAX_IDENTIFIER_BYTES + 1
    with pytest.raises(RuleError):
        call(_NO_SQL_VIEWS)


@pytest.mark.parametrize(
    "call",
    [
        lambda v: v.list_orders(""),
        lambda v: v.list_orders("bad\x00owner"),
        lambda v: v.list_orders("bad\ud800owner"),
        lambda v: v.list_orders(_OVER_ID),
        lambda v: v.list_orders(123),  # type: ignore[arg-type]
        lambda v: v.list_orders("b", limit=0),
        lambda v: v.list_orders("b", limit=-1),
        lambda v: v.list_orders("b", limit=True),
        lambda v: v.list_orders("b", limit=MAX_ORDERS_LIMIT + 1),
        lambda v: v.list_orders("b", limit=2**63),
        lambda v: v.list_orders("b", status="new"),  # type: ignore[arg-type]
        lambda v: v.list_orders("b", status=123),  # type: ignore[arg-type]
        lambda v: v.list_orders("b", status=set()),
        lambda v: v.list_orders("b", status=frozenset()),
        lambda v: v.list_orders("b", status={OrderStatus.NEW, "filled"}),  # type: ignore[arg-type]
        lambda v: v.list_orders("b", status=[OrderStatus.NEW]),  # type: ignore[arg-type]
        lambda v: v.list_orders("b", status=(OrderStatus.NEW,)),  # type: ignore[arg-type]
        lambda v: v.list_orders("b", before=(_NAIVE_TS, "o1")),
        lambda v: v.list_orders("b", before=(_AWARE_TS, "")),
        lambda v: v.list_orders("b", before=(_AWARE_TS, "bad\x00id")),
        lambda v: v.list_orders("b", before=(_AWARE_TS, "bad\ud800id")),
        lambda v: v.list_orders("b", before=(_AWARE_TS, _OVER_ID)),
        lambda v: v.list_orders("b", before=(_AWARE_TS,)),  # type: ignore[arg-type]
        lambda v: v.list_orders("b", before="ab"),  # type: ignore[arg-type]
        lambda v: v.get_order_for("", "o1"),
        lambda v: v.get_order_for("bad\x00owner", "o1"),
        lambda v: v.get_order_for("bad\ud800owner", "o1"),
        lambda v: v.get_order_for(_OVER_ID, "o1"),
        lambda v: v.get_order_for("b", ""),
        lambda v: v.get_order_for("b", "bad\x00id"),
        lambda v: v.get_order_for("b", "bad\ud800id"),
        lambda v: v.get_order_for("b", _OVER_ID),
        lambda v: v.get_order_for("b", 123),  # type: ignore[arg-type]
        lambda v: v.get_order_for_batch("", "batch-1"),
        lambda v: v.get_order_for_batch("bad\x00owner", "batch-1"),
        lambda v: v.get_order_for_batch("bad\ud800owner", "batch-1"),
        lambda v: v.get_order_for_batch(_OVER_ID, "batch-1"),
        lambda v: v.get_order_for_batch("b", ""),
        lambda v: v.get_order_for_batch("b", "bad\x00batch"),
        lambda v: v.get_order_for_batch("b", "bad\ud800batch"),
        lambda v: v.get_order_for_batch("b", _OVER_ID),
        lambda v: v.order_fills("", "o1"),
        lambda v: v.order_fills("bad\x00owner", "o1"),
        lambda v: v.order_fills("bad\ud800owner", "o1"),
        lambda v: v.order_fills(_OVER_ID, "o1"),
        lambda v: v.order_fills("b", ""),
        lambda v: v.order_fills("b", "bad\x00id"),
        lambda v: v.order_fills("b", "bad\ud800id"),
        lambda v: v.order_fills("b", _OVER_ID),
    ],
)
def test_buyer_bad_arguments_fail_before_sql(call: Callable[[AuctionViews], object]) -> None:
    with pytest.raises(RuleError):
        call(_NO_SQL_VIEWS)


@pytest.mark.parametrize(
    "call",
    [
        lambda v: v.list_rounds(""),
        lambda v: v.list_rounds("bad\x00grade"),
        lambda v: v.list_rounds("bad\ud800grade"),
        lambda v: v.list_rounds(_OVER_ID),
        lambda v: v.list_rounds(123),  # type: ignore[arg-type]
        lambda v: v.list_rounds("pro", limit=0),
        lambda v: v.list_rounds("pro", limit=-1),
        lambda v: v.list_rounds("pro", limit=True),
        lambda v: v.list_rounds("pro", limit=10.0),  # type: ignore[arg-type]
        lambda v: v.list_rounds("pro", limit=MAX_ROUNDS_LIMIT + 1),
        lambda v: v.list_rounds("pro", limit=2**63),
        lambda v: v.list_rounds("pro", before=_NAIVE_TS),
        lambda v: v.list_rounds("pro", before=_AWARE_TS.date()),  # type: ignore[arg-type]
        lambda v: v.list_rounds("pro", before="2026-06-01T00:00:00Z"),  # type: ignore[arg-type]
        lambda v: v.list_rounds(
            "pro",
            before=datetime(9999, 12, 31, 23, 0, tzinfo=timezone(timedelta(hours=-5))),
        ),
        lambda v: v.daily_summary(""),
        lambda v: v.daily_summary("bad\x00grade"),
        lambda v: v.daily_summary("bad\ud800grade"),
        lambda v: v.daily_summary(_OVER_ID),
        lambda v: v.daily_summary(123),  # type: ignore[arg-type]
        lambda v: v.daily_summary("pro", days=0),
        lambda v: v.daily_summary("pro", days=-1),
        lambda v: v.daily_summary("pro", days=True),
        lambda v: v.daily_summary("pro", days=MAX_DAILY_DAYS + 1),
        lambda v: v.daily_summary("pro", days=2**63),
    ],
)
def test_public_bad_arguments_fail_before_sql(call: Callable[[AuctionViews], object]) -> None:
    with pytest.raises(RuleError):
        call(_NO_SQL_VIEWS)


def test_public_surface_docstrings_and_no_row_locks_in_module() -> None:
    """Every public method matches the contract, documents what it returns and never
    returns, and the module contains no row-locking clauses."""
    public_methods = {
        name
        for name, _ in inspect.getmembers(AuctionViews, predicate=inspect.isfunction)
        if not name.startswith("_")
    }
    assert public_methods == {
        "list_offers",
        "seller_fills",
        "seller_daily",
        "list_orders",
        "get_order_for",
        "get_order_for_batch",
        "order_fills",
        "list_grades",
        "latest_rounds",
        "minute_history",
        "list_rounds",
        "daily_summary",
    }
    for name in public_methods:
        doc = inspect.getdoc(getattr(AuctionViews, name)) or ""
        assert doc, f"{name} is missing a docstring"
        assert "never" in doc.lower(), f"{name} docstring must state what it never returns"

    code_body = inspect.getsource(views_mod).split('"""', 2)[-1]
    row_lock_re = re.compile(
        r"\bFOR\s+(?:NO\s+KEY\s+UPDATE|UPDATE|KEY\s+SHARE|SHARE)\b",
        re.IGNORECASE,
    )
    assert row_lock_re.search(code_body) is None, "views.py must not contain row-locking clauses"
    # Sanity-check the pattern catches all four clauses regardless of case or spacing.
    for sample in (
        "SELECT 1 for update",
        "SELECT 1 FOR\nSHARE",
        "SELECT 1 for no key update",
        "SELECT 1 For Key Share",
    ):
        assert row_lock_re.search(sample) is not None


# --- Scratch PostgreSQL fixtures ---------------------------------------------


@pytest.fixture(scope="module")
def pg_dsn() -> str:
    dsn = os.environ.get("TR_CONFORMANCE_POSTGRES_DSN")
    if not dsn:
        pytest.skip("set TR_CONFORMANCE_POSTGRES_DSN to test AuctionViews against PostgreSQL")
    return dsn


@pytest.fixture(scope="module")
def admin_conn(pg_dsn: str) -> Iterator[psycopg.Connection[Any]]:
    with psycopg.connect(pg_dsn, autocommit=True) as conn:
        yield conn


@dataclass(slots=True)
class ViewsEnv:
    book: AuctionBook
    views: AuctionViews
    pool: ConnectionPool[Any]
    admin: psycopg.Connection[Any]
    dsn: str
    schema: str

    def make_pool(
        self,
        *,
        max_size: int = 2,
        timezone: str | None = None,
        timeout: float | None = None,
    ) -> ConnectionPool[Any]:
        opts = f"-c search_path={self.schema}"
        if timezone is not None:
            opts += f" -c TimeZone={timezone}"
        extra: dict[str, Any] = {}
        if timeout is not None:
            extra["timeout"] = timeout
        return ConnectionPool(
            conninfo=self.dsn,
            kwargs={"options": opts},
            min_size=1,
            max_size=max_size,
            open=True,
            **extra,
        )

    def open_raw_connection(self, *, autocommit: bool = False) -> psycopg.Connection[Any]:
        return psycopg.connect(
            self.dsn,
            autocommit=autocommit,
            options=f"-c search_path={self.schema}",
        )

    def db_utc_today(self) -> datetime:
        """Midnight UTC of the database's current UTC date."""
        with self.pool.connection() as conn, conn.transaction():
            row = conn.execute("SELECT (now() AT TIME ZONE 'UTC')::date").fetchone()
            assert row is not None
            d = row[0]
            return datetime(d.year, d.month, d.day, tzinfo=UTC)

    def set_timestamps(
        self,
        *,
        table: str,
        row_id: str | int,
        created_at: datetime | None = None,
        updated_at: datetime | None = None,
        cleared_at: datetime | None = None,
    ) -> None:
        """Adjust timestamps on an existing row for boundary and tie-break tests.

        For a grant row, whatever its status, the trigger that keeps finished
        grants unchanged is switched off for the length of the update.
        """
        with self.pool.connection() as conn, conn.transaction():
            if table == "auction_grants":
                conn.execute(
                    "ALTER TABLE auction_grants DISABLE TRIGGER auction_grants_final_rows_do_not_change"
                )
            try:
                if table == "auction_orders":
                    assert created_at is not None
                    conn.execute(
                        """
                        UPDATE auction_orders
                        SET created_at = %s,
                            deadline = %s + (deadline - created_at),
                            updated_at = COALESCE(%s, updated_at)
                        WHERE order_id = %s
                        """,
                        [created_at, created_at, updated_at, row_id],
                    )
                elif table == "auction_grants":
                    conn.execute(
                        """
                        UPDATE auction_grants
                        SET created_at = COALESCE(%s, created_at),
                            updated_at = COALESCE(%s, updated_at)
                        WHERE grant_id = %s
                        """,
                        [created_at, updated_at, row_id],
                    )
                elif table == "auction_clears":
                    assert cleared_at is not None
                    conn.execute(
                        """
                        UPDATE auction_clears
                        SET cleared_at = %s
                        WHERE clear_id = %s
                        """,
                        [cleared_at, row_id],
                    )
                else:
                    raise ValueError(f"unsupported table for timestamp helper: {table}")
            finally:
                if table == "auction_grants":
                    conn.execute(
                        "ALTER TABLE auction_grants ENABLE TRIGGER auction_grants_final_rows_do_not_change"
                    )


def _run_on_stable_utc_day(
    env: Any,
    body: Callable[[datetime], None],
) -> None:
    """Run ``body(today_utc)``; retry once if the database's UTC date crosses
    midnight during the run."""
    for attempt in range(2):
        before = env.db_utc_today()
        try:
            body(before)
        except AssertionError:
            if attempt == 0 and env.db_utc_today() != before:
                continue
            raise
        if env.db_utc_today() == before:
            return
    raise AssertionError("database UTC date changed across both attempts")


def test_run_on_stable_utc_day_retries_when_date_changes() -> None:
    """The midnight helper retries once if the database UTC date changes during
    a run (whether the body succeeded or failed with AssertionError), and never
    hides AssertionError when the date did not change."""
    day1 = datetime(2026, 6, 1, tzinfo=UTC)
    day2 = datetime(2026, 6, 2, tzinfo=UTC)

    class _FakeEnv:
        def __init__(self, dates: list[datetime]) -> None:
            self._dates = iter(dates)

        def db_utc_today(self) -> datetime:
            return next(self._dates)

    # Retries once if the date advanced between before and after a passing body.
    seen: list[datetime] = []
    _run_on_stable_utc_day(_FakeEnv([day1, day2, day2, day2]), lambda d: seen.append(d))
    assert seen == [day1, day2]

    # Retries once if an AssertionError occurred while the date crossed midnight.
    seen_after_fail: list[datetime] = []

    def _fail_first(d: datetime) -> None:
        seen_after_fail.append(d)
        if len(seen_after_fail) == 1:
            raise AssertionError("straddled midnight")

    _run_on_stable_utc_day(_FakeEnv([day1, day2, day2, day2]), _fail_first)
    assert seen_after_fail == [day1, day2]

    # Does not swallow AssertionError when the UTC date did not change.
    with pytest.raises(AssertionError, match="real failure"):
        _run_on_stable_utc_day(
            _FakeEnv([day1, day1]),
            lambda _d: (_ for _ in ()).throw(AssertionError("real failure")),
        )


@pytest.fixture()
def env(pg_dsn: str, admin_conn: psycopg.Connection[Any]) -> Iterator[ViewsEnv]:
    schema = f"auction_views_test_{uuid.uuid4().hex}"
    admin_conn.execute(f'CREATE SCHEMA "{schema}"')
    pool = ConnectionPool(
        conninfo=pg_dsn,
        kwargs={"options": f"-c search_path={schema}"},
        min_size=1,
        max_size=4,
        open=True,
    )
    book = AuctionBook(pool)
    views = AuctionViews(pool)
    try:
        book.apply_schema()
        yield ViewsEnv(
            book=book,
            views=views,
            pool=pool,
            admin=admin_conn,
            dsn=pg_dsn,
            schema=schema,
        )
    finally:
        pool.close()
        admin_conn.execute(f'DROP SCHEMA "{schema}" CASCADE')


@dataclass(frozen=True, slots=True)
class _ViewCallCase:
    label: str
    method: str
    call: Callable[[AuctionViews], object]
    expected_indexes: tuple[str, ...]
    has_cursor: bool = False
    reads_outbox: bool = False


def _all_view_call_cases(
    *,
    seller: str,
    offer_id: str,
    buyer: str,
    order_id: str,
    batch_id: str,
    grade: str,
    before_ts: datetime,
    limit: int = 10,
    days: int = 30,
) -> tuple[_ViewCallCase, ...]:
    """Every public AuctionViews method and every SQL branch of each."""
    return (
        _ViewCallCase(
            label="list_offers",
            method="list_offers",
            call=lambda v: v.list_offers(seller, limit=limit, after_sequence=0),
            expected_indexes=("auction_offers_by_owner",),
        ),
        _ViewCallCase(
            label="seller_fills",
            method="seller_fills",
            call=lambda v: v.seller_fills(seller, limit=limit),
            expected_indexes=("auction_grants_by_seller",),
            reads_outbox=True,
        ),
        _ViewCallCase(
            label="seller_fills(before)",
            method="seller_fills",
            call=lambda v: v.seller_fills(seller, limit=limit, before=(before_ts, "zzz")),
            expected_indexes=("auction_grants_by_seller",),
            has_cursor=True,
            reads_outbox=True,
        ),
        _ViewCallCase(
            label="seller_fills(offer_id)",
            method="seller_fills",
            call=lambda v: v.seller_fills(seller, limit=limit, offer_id=offer_id),
            expected_indexes=("auction_grants_by_seller_offer",),
            reads_outbox=True,
        ),
        _ViewCallCase(
            label="seller_fills(offer_id, before)",
            method="seller_fills",
            call=lambda v: v.seller_fills(
                seller, limit=limit, before=(before_ts, "zzz"), offer_id=offer_id
            ),
            expected_indexes=("auction_grants_by_seller_offer",),
            has_cursor=True,
            reads_outbox=True,
        ),
        _ViewCallCase(
            label="seller_daily",
            method="seller_daily",
            call=lambda v: v.seller_daily(seller, days=days),
            expected_indexes=("auction_grants_by_seller_settled",),
            reads_outbox=True,
        ),
        _ViewCallCase(
            label="list_orders",
            method="list_orders",
            call=lambda v: v.list_orders(buyer, limit=limit),
            expected_indexes=("auction_orders_by_owner",),
        ),
        _ViewCallCase(
            label="list_orders(before)",
            method="list_orders",
            call=lambda v: v.list_orders(buyer, limit=limit, before=(before_ts, "zzz")),
            expected_indexes=("auction_orders_by_owner",),
            has_cursor=True,
        ),
        _ViewCallCase(
            label="list_orders(status)",
            method="list_orders",
            call=lambda v: v.list_orders(buyer, limit=limit, status=OrderStatus.FILLED),
            expected_indexes=("auction_orders_by_owner",),
        ),
        _ViewCallCase(
            label="list_orders(status, before)",
            method="list_orders",
            call=lambda v: v.list_orders(
                buyer, limit=limit, before=(before_ts, "zzz"), status=OrderStatus.FILLED
            ),
            expected_indexes=("auction_orders_by_owner",),
            has_cursor=True,
        ),
        _ViewCallCase(
            label="list_orders(status_set)",
            method="list_orders",
            call=lambda v: v.list_orders(
                buyer, limit=limit, status=frozenset({OrderStatus.FILLED, OrderStatus.PARTIALLY_FILLED})
            ),
            expected_indexes=("auction_orders_by_owner",),
        ),
        _ViewCallCase(
            label="list_orders(status_set, before)",
            method="list_orders",
            call=lambda v: v.list_orders(
                buyer,
                limit=limit,
                before=(before_ts, "zzz"),
                status=frozenset({OrderStatus.FILLED, OrderStatus.PARTIALLY_FILLED}),
            ),
            expected_indexes=("auction_orders_by_owner",),
            has_cursor=True,
        ),
        _ViewCallCase(
            label="list_orders(open)",
            method="list_orders",
            call=lambda v: v.list_orders(buyer, limit=limit, status=OPEN_ORDER_STATUSES),
            expected_indexes=("auction_orders_open_by_owner",),
        ),
        _ViewCallCase(
            label="list_orders(open, before)",
            method="list_orders",
            call=lambda v: v.list_orders(
                buyer, limit=limit, before=(before_ts, "zzz"), status=OPEN_ORDER_STATUSES
            ),
            expected_indexes=("auction_orders_open_by_owner",),
            has_cursor=True,
        ),
        _ViewCallCase(
            label="get_order_for",
            method="get_order_for",
            call=lambda v: v.get_order_for(buyer, order_id),
            expected_indexes=("auction_orders_grade_and_owner", "auction_orders_pkey"),
        ),
        _ViewCallCase(
            label="get_order_for_batch",
            method="get_order_for_batch",
            call=lambda v: v.get_order_for_batch(buyer, batch_id),
            expected_indexes=("auction_orders_one_per_batch",),
        ),
        _ViewCallCase(
            label="order_fills",
            method="order_fills",
            call=lambda v: v.order_fills(buyer, order_id),
            expected_indexes=("auction_grants_by_order",),
        ),
        _ViewCallCase(
            label="list_grades",
            method="list_grades",
            call=lambda v: v.list_grades(),
            expected_indexes=("auction_grades",),
        ),
        _ViewCallCase(
            label="minute_history",
            method="minute_history",
            call=lambda v: v.minute_history(grade, end=before_ts),
            expected_indexes=("auction_events_minute_tape",),
        ),
        _ViewCallCase(
            label="latest_rounds",
            method="latest_rounds",
            call=lambda v: v.latest_rounds(),
            expected_indexes=("auction_clears_one_per_round",),
        ),
        _ViewCallCase(
            label="list_rounds",
            method="list_rounds",
            call=lambda v: v.list_rounds(grade, limit=limit),
            expected_indexes=("auction_clears_one_per_round",),
        ),
        _ViewCallCase(
            label="list_rounds(before)",
            method="list_rounds",
            call=lambda v: v.list_rounds(grade, limit=limit, before=before_ts),
            expected_indexes=("auction_clears_one_per_round",),
            has_cursor=True,
        ),
        _ViewCallCase(
            label="daily_summary",
            method="daily_summary",
            call=lambda v: v.daily_summary(grade, days=days),
            expected_indexes=("auction_clears_one_per_round",),
        ),
    )


@dataclass(slots=True)
class _TxTrace:
    conn_count: int = 0
    tx_count: int = 0
    statements: list[tuple[bool, str, Any]] = dataclasses.field(default_factory=list)


class _ExplainConn:
    """Connection wrapper that records transaction boundaries and SQL statements."""

    def __init__(
        self,
        conn: psycopg.Connection[Any],
        recorded: list[tuple[str, Any]],
        trace: _TxTrace,
    ) -> None:
        self._conn = conn
        self._recorded = recorded
        self._trace = trace
        self._in_tx = 0

    @contextmanager
    def transaction(self) -> Iterator[Any]:
        self._trace.tx_count += 1
        self._in_tx += 1
        try:
            with self._conn.transaction() as tx:
                yield tx
        finally:
            self._in_tx -= 1

    def execute(self, query: Any, params: Any = None) -> Any:
        if isinstance(query, str):
            self._trace.statements.append((self._in_tx > 0, query, params))
            stripped = query.lstrip()
            if stripped.startswith("SELECT") and "set_config(" not in stripped:
                self._recorded.append((query, params))
        return self._conn.execute(query, params)


class _ExplainPool:
    """Pool wrapper that records every connection, transaction, and SQL statement."""

    def __init__(self, pool: ConnectionPool[Any]) -> None:
        self._pool = pool
        self.recorded: list[tuple[str, Any]] = []
        self.trace = _TxTrace()

    @contextmanager
    def connection(self) -> Iterator[_ExplainConn]:
        self.trace.conn_count += 1
        with self._pool.connection() as conn:
            yield _ExplainConn(conn, self.recorded, self.trace)

    def reset_trace(self) -> None:
        self.recorded.clear()
        self.trace = _TxTrace()

    def explain_last(self, *, analyze: bool = False) -> list[str]:
        assert self.recorded, "no SELECT statement was recorded"
        prefix = "EXPLAIN (ANALYZE)" if analyze else "EXPLAIN"
        plans: list[str] = []
        with self._pool.connection() as conn, conn.transaction():
            conn.execute("SET TRANSACTION READ ONLY")
            for query, params in self.recorded:
                rows = conn.execute(f"{prefix} {query}", params).fetchall()
                plans.append("\n".join(row[0] for row in rows))
        self.recorded.clear()
        return plans

    def explain_analyze_last(self) -> list[tuple[str, dict[str, Any]]]:
        assert self.recorded, "no SELECT statement was recorded"
        results: list[tuple[str, dict[str, Any]]] = []
        with self._pool.connection() as conn, conn.transaction():
            conn.execute("SET TRANSACTION READ ONLY")
            for query, params in self.recorded:
                text_rows = conn.execute(f"EXPLAIN (ANALYZE) {query}", params).fetchall()
                text_plan = "\n".join(row[0] for row in text_rows)
                json_row = conn.execute(
                    f"EXPLAIN (ANALYZE, FORMAT JSON) {query}", params
                ).fetchone()
                assert json_row is not None
                plan_root = json_row[0][0]["Plan"]
                results.append((text_plan, plan_root))
        self.recorded.clear()
        return results


_READ_ONLY_RE = re.compile(r"^\s*SET\s+TRANSACTION\s+READ\s+ONLY\s*$", re.IGNORECASE)
_REPEATABLE_READ_RE = re.compile(
    r"^\s*SET\s+TRANSACTION\s+ISOLATION\s+LEVEL\s+REPEATABLE\s+READ\s*$",
    re.IGNORECASE,
)
_LOCAL_TIMEOUT_RE = re.compile(
    r"^\s*SELECT\s+set_config\(\s*'statement_timeout'\s*,\s*%s\s*,\s*true\s*\)\s*$",
    re.IGNORECASE,
)


def _public_view_callables() -> set[str]:
    return {
        name
        for name, _ in inspect.getmembers(AuctionViews, predicate=callable)
        if not name.startswith("_")
    }


def _assert_read_tx_trace(trace: _TxTrace, *, timeout_ms: int, label: str) -> None:
    assert trace.conn_count == 1, f"{label}: expected 1 connection checkout, got {trace.conn_count}"
    assert trace.tx_count == 1, f"{label}: expected 1 transaction, got {trace.tx_count}"
    assert trace.statements, f"{label}: executed no SQL statements"
    assert all(in_tx for in_tx, _, _ in trace.statements), (
        f"{label}: executed statement outside transaction"
    )

    first_data_idx = 0
    while first_data_idx < len(trace.statements):
        _, sql, _ = trace.statements[first_data_idx]
        if (
            _READ_ONLY_RE.match(sql)
            or _REPEATABLE_READ_RE.match(sql)
            or _LOCAL_TIMEOUT_RE.match(sql)
        ):
            first_data_idx += 1
        else:
            break

    setup = [(sql, params) for _, sql, params in trace.statements[:first_data_idx]]
    data = [(sql, params) for _, sql, params in trace.statements[first_data_idx:]]

    assert data, f"{label}: expected at least one data statement after transaction setup"
    assert any(_READ_ONLY_RE.match(sql) for sql, _ in setup), (
        f"{label}: SET TRANSACTION READ ONLY did not run before first data statement"
    )
    timeout_calls = [(sql, params) for sql, params in setup if _LOCAL_TIMEOUT_RE.match(sql)]
    assert len(timeout_calls) == 1, (
        f"{label}: transaction-local set_config('statement_timeout', %s, true) "
        f"did not run before first data statement"
    )
    assert list(timeout_calls[0][1]) == [f"{timeout_ms}ms"], (
        f"{label}: expected statement_timeout {timeout_ms}ms, got {timeout_calls[0][1]!r}"
    )
    if len(data) > 1:
        assert any(_REPEATABLE_READ_RE.match(sql) for sql, _ in setup), (
            f"{label}: multi-query view ({len(data)} queries) did not set REPEATABLE READ"
        )


def test_shared_view_call_table_covers_every_public_callable() -> None:
    """The shared call table includes every public callable on AuctionViews,
    and the transaction trace checker enforces REPEATABLE READ for multi-query views."""
    cases = _all_view_call_cases(
        seller="seller-1",
        offer_id="off-1",
        buyer="buyer-1",
        order_id="ord-1",
        batch_id="batch-1",
        grade="pro",
        before_ts=_AWARE_TS,
    )
    assert {c.method for c in cases} == _public_view_callables()
    assert len({c.label for c in cases}) == len(cases)

    bad_multi = _TxTrace(
        conn_count=1,
        tx_count=1,
        statements=[
            (True, "SET TRANSACTION READ ONLY", None),
            (True, "SELECT set_config('statement_timeout', %s, true)", ["4321ms"]),
            (True, "SELECT 1", None),
            (True, "SELECT 2", None),
        ],
    )
    with pytest.raises(AssertionError, match="REPEATABLE READ"):
        _assert_read_tx_trace(bad_multi, timeout_ms=4321, label="synthetic_multi")

    good_multi = _TxTrace(
        conn_count=1,
        tx_count=1,
        statements=[
            (True, "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ", None),
            (True, "SET TRANSACTION READ ONLY", None),
            (True, "SELECT set_config('statement_timeout', %s, true)", ["4321ms"]),
            (True, "SELECT 1", None),
            (True, "SELECT 2", None),
        ],
    )
    _assert_read_tx_trace(good_multi, timeout_ms=4321, label="synthetic_multi")


def test_every_public_method_and_branch_runs_inside_read_tx(env: ViewsEnv) -> None:
    """Every public method and SQL branch runs in one READ ONLY transaction with
    the configured transaction-local statement_timeout set before the first query."""
    env.book.add_grade("pro")
    env.book.place_offer(
        offer_id="obs-offer",
        grade="pro",
        owner="seller-obs",
        provider="prov-obs",
        model="m/obs",
        limit_price=10_000_000,
        max_concurrency=5,
        reveal_provider=True,
    )
    env.book.resume_offer("obs-offer")
    _place_funded_order(
        env.book,
        order_id="obs-order",
        grade="pro",
        owner="buyer-obs",
        limit_price=10_000_000,
        quantity=2,
    )
    rnd = env.book.run_round("pro", index_level=100_000_000)
    assert rnd.round is not None and len(rnd.grants) == 1
    env.book.claim_grants("gw-obs", limit=1, lease_seconds=60)
    env.book.settle_grant(
        rnd.grants[0].grant_id,
        "gw-obs",
        delivered_quantity=2,
        input_tokens=1_000,
        output_tokens=200,
        fee_bps=1000,
    )

    cases = _all_view_call_cases(
        seller="seller-obs",
        offer_id="obs-offer",
        buyer="buyer-obs",
        order_id="obs-order",
        batch_id="batch-obs-order",
        grade="pro",
        before_ts=datetime.now(UTC) + timedelta(minutes=1),
    )
    assert {c.method for c in cases} == _public_view_callables()

    obs_pool = _ExplainPool(env.pool)
    obs_views = AuctionViews(obs_pool, statement_timeout_ms=4321)  # type: ignore[arg-type]

    for case in cases:
        obs_pool.reset_trace()
        case.call(obs_views)
        _assert_read_tx_trace(obs_pool.trace, timeout_ms=4321, label=case.label)
        if case.method == "seller_fills":
            # Every branch filters the joined offer by the provider in the SQL itself;
            # the foreign key alone would hide a missing predicate.
            offer_sql = [sql for _, sql, _ in obs_pool.trace.statements if "auction_offers" in sql]
            assert len(offer_sql) == 1, case.label
            assert re.search(r"f\.owner\s*=\s*%s", offer_sql[0]), case.label


class _CancelingConn(_ExplainConn):
    """A connection whose data query is canceled as a statement timeout would cancel it."""

    def execute(self, query: Any, params: Any = None) -> Any:
        if isinstance(query, str):
            stripped = query.lstrip()
            if stripped.startswith("SELECT") and "set_config(" not in stripped:
                raise errors.QueryCanceled("canceling statement due to statement timeout")
        return super().execute(query, params)


class _CancelingPool(_ExplainPool):
    @contextmanager
    def connection(self) -> Iterator[_ExplainConn]:
        self.trace.conn_count += 1
        with self._pool.connection() as conn:
            yield _CancelingConn(conn, self.recorded, self.trace)


def test_a_canceled_statement_raises_view_timeout_from_every_public_method(env: ViewsEnv) -> None:
    """QueryCanceled on the data query of every public method and branch becomes
    ViewTimeout, and the pool underneath works afterwards."""
    env.book.add_grade("pro")
    cases = _all_view_call_cases(
        seller="seller-1",
        offer_id="off-1",
        buyer="buyer-1",
        order_id="ord-1",
        batch_id="batch-1",
        grade="pro",
        before_ts=datetime.now(UTC) + timedelta(minutes=1),
    )
    assert {c.method for c in cases} == _public_view_callables()
    canceling_views = AuctionViews(_CancelingPool(env.pool))  # type: ignore[arg-type]
    for case in cases:
        with pytest.raises(ViewTimeout) as exc_info:
            case.call(canceling_views)
        assert isinstance(exc_info.value.__cause__, errors.QueryCanceled), case.label
    assert [g.grade for g in env.views.list_grades()] == ["pro"]


def test_pool_exhausted_and_closed_raise_view_unavailable(env: ViewsEnv) -> None:
    """An exhausted or closed pool raises ViewUnavailable for every public method
    and recovers once the connection is returned."""
    env.book.add_grade("pro")
    cases = _all_view_call_cases(
        seller="seller-1",
        offer_id="off-1",
        buyer="buyer-1",
        order_id="ord-1",
        batch_id="batch-1",
        grade="pro",
        before_ts=datetime.now(UTC) + timedelta(minutes=1),
    )

    pool = env.make_pool(max_size=1, timeout=0.15)
    try:
        pool.wait(timeout=HANG)
        views = AuctionViews(pool)

        with pool.connection(timeout=10.0):
            for case in cases:
                with pytest.raises(ViewUnavailable) as exc_info:
                    case.call(views)
                assert isinstance(exc_info.value.__cause__, PoolTimeout), case.label

        # Once the connection is returned, the same pool works again.
        assert [g.grade for g in views.list_grades()] == ["pro"]
    finally:
        pool.close()

    # On a closed pool, every public method raises ViewUnavailable from PoolClosed.
    closed_views = AuctionViews(pool)
    for case in cases:
        with pytest.raises(ViewUnavailable) as exc_info:
            case.call(closed_views)
        assert isinstance(exc_info.value.__cause__, PoolClosed), case.label

    # A pool whose queue of waiting callers is full refuses the next caller at once
    # (TooManyRequests); that is ViewUnavailable too, and the pool works again after.
    queue_pool = ConnectionPool(
        conninfo=env.dsn,
        kwargs={"options": f"-c search_path={env.schema}"},
        min_size=1,
        max_size=1,
        max_waiting=1,
        timeout=60.0,
        open=True,
    )
    try:
        queue_pool.wait(timeout=HANG)
        queue_views = AuctionViews(queue_pool)
        waiter_got_a_connection = threading.Event()

        def wait_for_a_connection() -> None:
            with queue_pool.connection(timeout=60.0):
                waiter_got_a_connection.set()

        waiter = threading.Thread(target=wait_for_a_connection, daemon=True)
        with queue_pool.connection(timeout=10.0):
            waiter.start()
            deadline = time.monotonic() + 30.0
            while queue_pool.get_stats().get("requests_waiting", 0) < 1:
                assert waiter.is_alive(), "the waiter ended before it queued"
                assert time.monotonic() < deadline, "the waiter never queued"
                time.sleep(0.005)
            for case in cases:
                with pytest.raises(ViewUnavailable) as exc_info:
                    case.call(queue_views)
                assert isinstance(exc_info.value.__cause__, TooManyRequests), case.label
            assert not waiter_got_a_connection.is_set()
        waiter.join(timeout=HANG)
        assert waiter_got_a_connection.is_set()
        assert [g.grade for g in queue_views.list_grades()] == ["pro"]
    finally:
        queue_pool.close()


# --- Step 1: Transaction helper tests (read-only, timeout, repeatable read) --


def test_read_tx_refuses_writes(env: ViewsEnv) -> None:
    """Every view transaction is READ ONLY: any write is refused by PostgreSQL."""
    with pytest.raises(errors.ReadOnlySqlTransaction), env.views._read_tx() as conn:
        conn.execute("INSERT INTO auction_grades (grade) VALUES ('sneaky')")

    assert env.book.get_grade("sneaky") is None


def test_read_tx_enforces_statement_timeout_and_leaves_pool_usable(env: ViewsEnv) -> None:
    """A slow query raises ViewTimeout, and transaction-local statement_timeout
    never leaks onto the pooled connection after commit, NotFoundError, or timeout."""
    env.book.add_grade("pro")
    pool = env.make_pool(max_size=1)
    try:
        pool.wait(timeout=HANG)
        with pool.connection() as conn, conn.transaction():
            conn.execute("SET statement_timeout = '12345ms'")
            pid_row = conn.execute("SELECT pg_backend_pid()").fetchone()
            assert pid_row is not None
            backend_pid = pid_row[0]
            assert conn.execute("SHOW statement_timeout").fetchone() == ("12345ms",)

        def _assert_same_backend_and_session_timeout() -> None:
            with pool.connection() as conn, conn.transaction():
                pid_row = conn.execute("SELECT pg_backend_pid()").fetchone()
                timeout_row = conn.execute("SHOW statement_timeout").fetchone()
            assert pid_row == (backend_pid,)
            assert timeout_row == ("12345ms",)

        normal_views = AuctionViews(pool, statement_timeout_ms=5_000)
        short_views = AuctionViews(pool, statement_timeout_ms=50)

        # (a) After a public method that returns normally (committed transaction).
        assert [g.grade for g in normal_views.list_grades()] == ["pro"]
        _assert_same_backend_and_session_timeout()

        # (b) After a public method that raises NotFoundError.
        with pytest.raises(NotFoundError):
            normal_views.get_order_for("buyer-1", "no-such-order")
        _assert_same_backend_and_session_timeout()

        # (c) After a ViewTimeout.
        with pytest.raises(ViewTimeout), short_views._read_tx() as conn:
            conn.execute("SELECT pg_sleep(1)")
        _assert_same_backend_and_session_timeout()

        # Recovery query runs under a normal timeout, not 50 ms.
        with normal_views._read_tx() as conn:
            row = conn.execute("SELECT 1").fetchone()
        assert row == (1,)
        _assert_same_backend_and_session_timeout()
    finally:
        pool.close()


def test_read_tx_repeatable_read_sets_isolation_level(env: ViewsEnv) -> None:
    with env.views._read_tx(repeatable_read=True) as conn:
        iso = conn.execute("SHOW transaction_isolation").fetchone()
        ro = conn.execute("SHOW transaction_read_only").fetchone()
    assert iso == ("repeatable read",)
    assert ro == ("on",)


# --- Step 2: Provider side tests ---------------------------------------------


def _place_funded_order(
    book: AuctionBook,
    *,
    order_id: str,
    grade: str,
    owner: str,
    limit_price: int,
    quantity: int,
    hold_microdollars: int = 10_000_000,
    lifetime_seconds: int = 3600,
) -> None:
    book.place_order(
        order_id=order_id,
        grade=grade,
        owner=owner,
        batch_id=f"batch-{order_id}",
        limit_price=limit_price,
        quantity=quantity,
        hold_microdollars=hold_microdollars,
        lifetime_seconds=lifetime_seconds,
    )
    book.record_hold_result(order_id)


def test_list_offers_visibility_all_statuses_and_paging(env: ViewsEnv) -> None:
    """Each provider sees all its own offers (every status) in ascending sequence order,
    never another provider's offers, and paginates without repeats or gaps."""
    env.book.add_grade("pro")

    # Provider 1: 5 offers covering live, paused, suspended, withdrawn, plus a second live offer.
    f1 = env.book.place_offer(
        offer_id="p1-live-1",
        grade="pro",
        owner="seller-1",
        provider="prov-alpha",
        model="m/a",
        limit_price=10_000_000,
        max_concurrency=10,
        reveal_provider=True,
    )
    f1 = env.book.resume_offer(f1.offer_id)

    # Interleave provider 2 offers so sequence numbers mix between owners.
    env.book.place_offer(
        offer_id="p2-live",
        grade="pro",
        owner="seller-2",
        provider="prov-beta",
        model="m/b",
        limit_price=10_000_000,
        max_concurrency=10,
    )
    env.book.resume_offer("p2-live")

    f2 = env.book.place_offer(
        offer_id="p1-paused",
        grade="pro",
        owner="seller-1",
        provider="prov-alpha",
        model="m/b",
        limit_price=12_000_000,
        max_concurrency=5,
    )
    f3 = env.book.place_offer(
        offer_id="p1-suspended",
        grade="pro",
        owner="seller-1",
        provider="prov-alpha",
        model="m/c",
        limit_price=15_000_000,
        max_concurrency=8,
    )
    f3 = env.book.suspend_offer(f3.offer_id)

    env.book.place_offer(
        offer_id="p2-paused",
        grade="pro",
        owner="seller-2",
        provider="prov-beta",
        model="m/c",
        limit_price=11_000_000,
        max_concurrency=4,
    )

    f4 = env.book.place_offer(
        offer_id="p1-withdrawn",
        grade="pro",
        owner="seller-1",
        provider="prov-alpha",
        model="m/d",
        limit_price=20_000_000,
        max_concurrency=3,
    )
    f4 = env.book.withdraw_offer(f4.offer_id)

    f5 = env.book.place_offer(
        offer_id="p1-live-2",
        grade="pro",
        owner="seller-1",
        provider="prov-alpha",
        model="m/e",
        limit_price=25_000_000,
        max_concurrency=6,
    )
    f5 = env.book.resume_offer(f5.offer_id)

    expected_s1 = (f1, f2, f3, f4, f5)
    got_s1 = env.views.list_offers("seller-1")
    assert got_s1 == expected_s1
    assert {o.status for o in got_s1} == {
        OfferStatus.LIVE,
        OfferStatus.PAUSED,
        OfferStatus.SUSPENDED,
        OfferStatus.WITHDRAWN,
    }
    assert [o.sequence for o in got_s1] == sorted(o.sequence for o in got_s1)
    assert all(o.owner == "seller-1" for o in got_s1)
    assert all(o.created_at.tzinfo == UTC and o.updated_at.tzinfo == UTC for o in got_s1)

    got_s2 = env.views.list_offers("seller-2")
    assert [o.offer_id for o in got_s2] == ["p2-live", "p2-paused"]
    assert env.views.list_offers("unknown-seller") == ()

    # Three pages of size 2, 2, 1 (short last page) + empty 4th page.
    page1 = env.views.list_offers("seller-1", limit=2)
    assert len(page1) == 2
    page2 = env.views.list_offers("seller-1", limit=2, after_sequence=page1[-1].sequence)
    assert len(page2) == 2
    page3 = env.views.list_offers("seller-1", limit=2, after_sequence=page2[-1].sequence)
    assert len(page3) == 1
    page4 = env.views.list_offers("seller-1", limit=2, after_sequence=page3[-1].sequence)
    assert page4 == ()
    assert page1 + page2 + page3 == expected_s1

    # Full Offer equality with AuctionBook.get_offer.
    for offer in got_s1:
        assert isinstance(offer, Offer)
        assert offer == env.book.get_offer(offer.offer_id)


def test_seller_fills_visibility_money_offer_filter_and_paging_with_ties(env: ViewsEnv) -> None:
    """Two providers and two buyers: verifies SellerFill fields, earned/fee split,
    zero-charge settled fill, non-settled fills, offer_id filtering (including
    another seller's offer_id), and 3-page cursor paging with created_at ties."""
    env.book.add_grade("pro")
    env.book.add_grade("low")

    # Seller 1 has two offers in 'pro' and one in 'low' (for zero-charge rounding).
    env.book.place_offer(
        offer_id="s1-o1",
        grade="pro",
        owner="seller-1",
        provider="prov-1",
        model="model/s1-a",
        limit_price=10_000_000,
        max_concurrency=10,
    )
    env.book.resume_offer("s1-o1")

    env.book.place_offer(
        offer_id="s1-o2",
        grade="pro",
        owner="seller-1",
        provider="prov-1",
        model="model/s1-b",
        limit_price=10_000_000,
        max_concurrency=10,
    )
    env.book.resume_offer("s1-o2")

    env.book.place_offer(
        offer_id="s1-low",
        grade="low",
        owner="seller-1",
        provider="prov-1",
        model="model/s1-low",
        limit_price=100,
        max_concurrency=10,
    )
    env.book.resume_offer("s1-low")

    # Seller 2 has one offer in 'pro'.
    env.book.place_offer(
        offer_id="s2-o1",
        grade="pro",
        owner="seller-2",
        provider="prov-2",
        model="model/s2-a",
        limit_price=10_000_000,
        max_concurrency=10,
    )
    env.book.resume_offer("s2-o1")

    # Round 1 on 'pro': two buyers fill all three 'pro' offers (30 requests total).
    _place_funded_order(
        env.book, order_id="b1-ord1", grade="pro", owner="buyer-1", limit_price=10_000_000, quantity=15
    )
    _place_funded_order(
        env.book, order_id="b2-ord1", grade="pro", owner="buyer-2", limit_price=10_000_000, quantity=15
    )
    r1 = env.book.run_round("pro")
    assert r1.round is not None
    assert len(r1.grants) >= 3

    # Partition the round's grants by seller, then claim and act on them.
    s1_r1_grants = [g for g in r1.grants if g.seller == "seller-1"]
    s2_r1_grants = [g for g in r1.grants if g.seller == "seller-2"]
    assert len(s1_r1_grants) >= 2
    assert len(s2_r1_grants) >= 1

    # Claim all grants from r1.
    claimed = env.book.claim_grants("gw-1", limit=20, lease_seconds=60)
    claimed_by_id = {g.grant_id: g for g in claimed}
    assert len(claimed_by_id) == len(r1.grants)

    # Settle seller-1's first grant with a 15% fee (earned != fee, both > 0).
    g_settled_paid = s1_r1_grants[0]
    wt_paid = weighted_tokens(input_tokens=1_000, output_tokens=250, cached_tokens=500)
    expected_charged = usage_cost_microdollars(
        g_settled_paid.price, input_tokens=1_000, output_tokens=250, cached_tokens=500
    )
    expected_earned, expected_fee = split_fee(expected_charged, 1500)
    assert expected_charged > 0 and expected_earned > 0 and expected_fee > 0
    assert expected_earned != expected_fee
    settled_paid = env.book.settle_grant(
        g_settled_paid.grant_id,
        "gw-1",
        delivered_quantity=g_settled_paid.quantity,
        input_tokens=1_000,
        output_tokens=250,
        cached_tokens=500,
        fee_bps=1500,
    )

    # Leave seller-1's second grant claimed, and settle seller-2's first grant.
    g_claimed = s1_r1_grants[1]
    env.book.settle_grant(
        s2_r1_grants[0].grant_id,
        "gw-1",
        delivered_quantity=1,
        input_tokens=500,
        output_tokens=100,
        fee_bps=2000,
    )

    # Create a zero-charge settled grant for seller-1 on grade 'low' (10 weighted tokens @ price 100 -> 0).
    _place_funded_order(
        env.book, order_id="b1-low", grade="low", owner="buyer-1", limit_price=100, quantity=1
    )
    r_low = env.book.run_round("low")
    assert len(r_low.grants) == 1
    g_zero_charge = r_low.grants[0]
    env.book.claim_grants("gw-1", limit=1, grade="low", lease_seconds=60)
    env.book.settle_grant(
        g_zero_charge.grant_id,
        "gw-1",
        delivered_quantity=1,
        input_tokens=1,
        output_tokens=0,
        fee_bps=1500,
    )

    # Create a lapsed grant and an offered (unclaimed) grant for seller-1 on 'low'.
    _place_funded_order(
        env.book, order_id="b2-low-lapse", grade="low", owner="buyer-2", limit_price=100, quantity=2
    )
    r_low2 = env.book.run_round("low")
    assert len(r_low2.grants) == 1
    g_lapsed = r_low2.grants[0]
    # Cancel the order first so lapsing closes the grant instead of reopening open work.
    env.book.cancel_order("b2-low-lapse")
    # Age offered grant so lapse_grants lapses it.
    env.set_timestamps(
        table="auction_grants",
        row_id=g_lapsed.grant_id,
        created_at=datetime.now(UTC) - timedelta(hours=2),
    )
    lapsed_res = env.book.lapse_grants(offered_max_age_seconds=60, grade="low")
    assert [g.grant_id for g in lapsed_res.grants] == [g_lapsed.grant_id]

    _place_funded_order(
        env.book, order_id="b1-low-offered", grade="low", owner="buyer-1", limit_price=100, quantity=2
    )
    r_low3 = env.book.run_round("low")
    assert len(r_low3.grants) == 1
    g_offered = r_low3.grants[0]

    # Collect all seller-1 grants (expect at least 5: paid, claimed, zero_charge, lapsed, offered).
    all_s1_fills = env.views.seller_fills("seller-1", limit=50)
    all_s2_fills = env.views.seller_fills("seller-2", limit=50)
    s1_ids = {f.grant_id for f in all_s1_fills}
    s2_ids = {f.grant_id for f in all_s2_fills}
    assert s1_ids.isdisjoint(s2_ids)
    assert s2_ids == {g.grant_id for g in s2_r1_grants}
    assert {
        g_settled_paid.grant_id,
        g_claimed.grant_id,
        g_zero_charge.grant_id,
        g_lapsed.grant_id,
        g_offered.grant_id,
    }.issubset(s1_ids)

    by_id = {f.grant_id: f for f in all_s1_fills}

    # Field-by-field verification of the paid settled fill.
    paid_fill = by_id[g_settled_paid.grant_id]
    expected_model = "model/s1-a" if g_settled_paid.offer_id == "s1-o1" else "model/s1-b"
    assert paid_fill == SellerFill(
        grant_id=settled_paid.grant_id,
        clear_id=settled_paid.clear_id,
        grade="pro",
        offer_id=settled_paid.offer_id,
        model=expected_model,
        quantity=settled_paid.quantity,
        price=settled_paid.price,
        status=GrantStatus.SETTLED,
        delivered_quantity=settled_paid.delivered_quantity,
        weighted_tokens=wt_paid,
        charged_microdollars=expected_charged,
        earned_microdollars=expected_earned,
        fee_microdollars=expected_fee,
        created_at=settled_paid.created_at.astimezone(UTC),
        updated_at=settled_paid.updated_at.astimezone(UTC),
    )
    assert paid_fill.earned_microdollars + paid_fill.fee_microdollars == paid_fill.charged_microdollars
    assert type(paid_fill.earned_microdollars) is int
    assert type(paid_fill.fee_microdollars) is int
    # The offer-filtered branches return the same paid fill, money included, with and
    # without a cursor.
    assert paid_fill in env.views.seller_fills("seller-1", offer_id=g_settled_paid.offer_id)
    assert paid_fill in env.views.seller_fills(
        "seller-1",
        offer_id=g_settled_paid.offer_id,
        before=(paid_fill.created_at + timedelta(microseconds=1), "a"),
    )

    # Zero-charge settled fill has 0 for charged, earned, and fee.
    zero_fill = by_id[g_zero_charge.grant_id]
    assert zero_fill.status is GrantStatus.SETTLED
    assert zero_fill.delivered_quantity == 1
    assert zero_fill.weighted_tokens == 10
    assert zero_fill.charged_microdollars == 0
    assert zero_fill.earned_microdollars == 0
    assert zero_fill.fee_microdollars == 0
    assert zero_fill.model == "model/s1-low"

    # Non-settled fills (claimed, lapsed, offered) have 0 earned and 0 fee.
    for gid, expected_status in (
        (g_claimed.grant_id, GrantStatus.CLAIMED),
        (g_lapsed.grant_id, GrantStatus.LAPSED),
        (g_offered.grant_id, GrantStatus.OFFERED),
    ):
        fill = by_id[gid]
        assert fill.status is expected_status
        assert fill.charged_microdollars == 0
        assert fill.earned_microdollars == 0
        assert fill.fee_microdollars == 0

    # offer_id filter: own offer returns only that offer's fills; another seller's offer_id == missing.
    low_fills = env.views.seller_fills("seller-1", offer_id="s1-low")
    assert {f.grant_id for f in low_fills} == {
        g_zero_charge.grant_id,
        g_lapsed.grant_id,
        g_offered.grant_id,
    }
    assert all(f.offer_id == "s1-low" for f in low_fills)
    assert env.views.seller_fills("seller-1", offer_id="s2-o1") == ()
    assert env.views.seller_fills("seller-1", offer_id="no-such-offer") == ()
    assert env.views.seller_fills("seller-2", offer_id="s1-low") == ()

    # Cursor paging: set deliberate created_at ties across seller-1's 6 fills
    # (3 at tie_newer, 2 at tie_older, 1 earlier).
    assert len(all_s1_fills) == 6
    five = sorted(all_s1_fills, key=lambda f: f.grant_id)[:5]
    tie_newer = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    tie_older = datetime(2026, 6, 1, 11, 0, 0, tzinfo=UTC)
    for f in five[:3]:
        env.set_timestamps(
            table="auction_grants", row_id=f.grant_id, created_at=tie_newer
        )
    for f in five[3:]:
        env.set_timestamps(
            table="auction_grants", row_id=f.grant_id, created_at=tie_older
        )
    extra = [f for f in all_s1_fills if f.grant_id not in {x.grant_id for x in five}]
    assert len(extra) == 1
    for idx, f in enumerate(extra):
        env.set_timestamps(
            table="auction_grants",
            row_id=f.grant_id,
            created_at=tie_older - timedelta(minutes=idx + 1),
        )

    # Put seller-2's fills at tie_older so cursor paging of seller-1 would leak them if seller filter broke.
    for f in all_s2_fills:
        env.set_timestamps(
            table="auction_grants", row_id=f.grant_id, created_at=tie_older
        )

    expected_order = sorted(
        env.views.seller_fills("seller-1", limit=50),
        key=lambda f: (f.created_at, f.grant_id),
        reverse=True,
    )
    assert len(expected_order) == 6
    # Verify ties on created_at are broken by grant_id descending.
    assert expected_order[0].created_at == expected_order[1].created_at == expected_order[2].created_at
    assert expected_order[0].grant_id > expected_order[1].grant_id > expected_order[2].grant_id

    # Walk 3 pages of size 2 until empty.
    paged: list[SellerFill] = []
    cursor: tuple[datetime, str] | None = None
    pages = 0
    while True:
        page = env.views.seller_fills("seller-1", limit=2, before=cursor)
        if not page:
            break
        pages += 1
        assert pages <= len(expected_order) + 1, "cursor pagination did not advance"
        paged.extend(page)
        # Exercise a non-UTC aware cursor on page 2 to confirm offset invariance.
        last = page[-1]
        ts = last.created_at.astimezone(timezone(timedelta(hours=-8))) if pages == 1 else last.created_at
        cursor = (ts, last.grant_id)
    assert pages == 3
    assert paged == expected_order

    # Verify a short last page unconditionally: page size 4 yields pages of 4 and 2, then empty.
    sp1 = env.views.seller_fills("seller-1", limit=4)
    assert len(sp1) == 4
    sp2 = env.views.seller_fills(
        "seller-1", limit=4, before=(sp1[-1].created_at, sp1[-1].grant_id)
    )
    assert len(sp2) == 2
    sp3 = env.views.seller_fills(
        "seller-1", limit=4, before=(sp2[-1].created_at, sp2[-1].grant_id)
    )
    assert sp3 == ()
    assert list(sp1 + sp2) == expected_order

    # Also test cursor paging combined with offer_id filter (3 fills on 's1-low' with identical timestamp).
    for f in low_fills:
        env.set_timestamps(
            table="auction_grants", row_id=f.grant_id, created_at=tie_newer
        )
    # Foreign offer_id with a cursor still returns empty.
    assert (
        env.views.seller_fills(
            "seller-2",
            offer_id="s1-low",
            limit=10,
            before=(tie_newer + timedelta(minutes=1), "zzz"),
        )
        == ()
    )
    low_all = env.views.seller_fills("seller-1", offer_id="s1-low", limit=10)
    assert len(low_all) == 3
    assert low_all[0].grant_id > low_all[1].grant_id > low_all[2].grant_id
    lp1 = env.views.seller_fills("seller-1", offer_id="s1-low", limit=1)
    lp2 = env.views.seller_fills(
        "seller-1", offer_id="s1-low", limit=1, before=(lp1[-1].created_at, lp1[-1].grant_id)
    )
    lp3 = env.views.seller_fills(
        "seller-1", offer_id="s1-low", limit=1, before=(lp2[-1].created_at, lp2[-1].grant_id)
    )
    lp4 = env.views.seller_fills(
        "seller-1", offer_id="s1-low", limit=1, before=(lp3[-1].created_at, lp3[-1].grant_id)
    )
    assert lp1 + lp2 + lp3 == low_all
    assert lp4 == ()


def test_seller_earnings_stay_after_the_charge_is_applied_to_the_ledger(env: ViewsEnv) -> None:
    """A fill's earnings and fee, and the daily totals, come from the charge
    instruction whether or not the ledger worker has applied it yet."""
    env.book.add_grade("pro")
    env.book.place_offer(
        offer_id="ap-offer",
        grade="pro",
        owner="seller-ap",
        provider="prov-ap",
        model="m/ap",
        limit_price=10_000_000,
        max_concurrency=5,
    )
    env.book.resume_offer("ap-offer")
    _place_funded_order(
        env.book,
        order_id="ap-ord",
        grade="pro",
        owner="buyer-ap",
        limit_price=10_000_000,
        quantity=2,
    )
    result = env.book.run_round("pro")
    assert result.grants
    grant_id = result.grants[0].grant_id
    assert len(env.book.claim_grants("gw-ap", limit=1, lease_seconds=60)) == 1
    settled = env.book.settle_grant(
        grant_id, "gw-ap", delivered_quantity=2, input_tokens=2_000, output_tokens=500, fee_bps=1200
    )
    assert settled.charged_microdollars > 0

    fills_before = env.views.seller_fills("seller-ap")
    # Two days, so that a run across UTC midnight still finds the fill.
    daily_before = env.views.seller_daily("seller-ap", days=2)
    assert len(fills_before) == 1
    assert len(daily_before) == 1
    fill = fills_before[0]
    assert fill.earned_microdollars > 0
    assert fill.fee_microdollars > 0
    assert fill.earned_microdollars + fill.fee_microdollars == settled.charged_microdollars
    assert daily_before[0].earned_microdollars == fill.earned_microdollars
    assert daily_before[0].fee_microdollars == fill.fee_microdollars

    charges = [
        instruction
        for instruction in env.book.pending_ledger_instructions(limit=100)
        if instruction.kind is OutboxKind.CHARGE
    ]
    assert [instruction.grant_id for instruction in charges] == [grant_id]
    applied = env.book.mark_ledger_instruction_applied(charges[0].outbox_id)
    assert applied.applied_at is not None

    assert env.views.seller_fills("seller-ap") == fills_before
    assert env.views.seller_fills("seller-ap", offer_id="ap-offer") == fills_before
    assert env.views.seller_daily("seller-ap", days=2) == daily_before


def test_seller_daily_totals_boundaries_non_settled_exclusion_and_session_timezone(
    env: ViewsEnv,
) -> None:
    """seller_daily sums only settled fills of that seller by UTC day of updated_at,
    matches seller_fills sums, honors UTC midnight regardless of session TimeZone,
    and respects the days window."""
    env.book.add_grade("pro")
    env.book.place_offer(
        offer_id="s1-offer",
        grade="pro",
        owner="seller-1",
        provider="prov-1",
        model="m/1",
        limit_price=10_000_000,
        max_concurrency=30,
    )
    env.book.resume_offer("s1-offer")

    env.book.place_offer(
        offer_id="s2-offer",
        grade="pro",
        owner="seller-2",
        provider="prov-2",
        model="m/2",
        limit_price=10_000_000,
        max_concurrency=20,
    )
    env.book.resume_offer("s2-offer")

    # Create 7 settled grants for seller-1 (5 paid + 2 zero-charge), 1 offered, 1 claimed, 1 lapsed,
    # and 1 settled grant for seller-2.
    def _make_grant(order_id: str, buyer: str, qty: int) -> str:
        _place_funded_order(
            env.book,
            order_id=order_id,
            grade="pro",
            owner=buyer,
            limit_price=10_000_000,
            quantity=qty,
        )
        res = env.book.run_round("pro")
        assert res.grants
        return res.grants[0].grant_id

    # Temporarily pause seller-2 while creating seller-1 grants so seller-1 receives them cleanly.
    env.book.pause_offer("s2-offer")

    g_today_1 = _make_grant("ord-t1", "buyer-1", 3)
    g_today_2 = _make_grant("ord-t2", "buyer-2", 2)
    g_today_zero = _make_grant("ord-t-zero", "buyer-1", 2)
    g_yest = _make_grant("ord-y1", "buyer-1", 4)
    g_zero_only_day = _make_grant("ord-zero-day", "buyer-2", 3)
    g_old_in = _make_grant("ord-old-in", "buyer-2", 1)
    g_old_out = _make_grant("ord-old-out", "buyer-1", 1)
    g_claimed = _make_grant("ord-claimed", "buyer-1", 1)
    g_lapsed = _make_grant("ord-lapsed", "buyer-2", 1)
    g_offered = _make_grant("ord-offered", "buyer-1", 1)

    # Claim the first 8 (g_today_1..g_claimed) and leave g_lapsed/g_offered for lapse/offered.
    claimed_batch = env.book.claim_grants("gw-1", limit=8, lease_seconds=60)
    assert len(claimed_batch) == 8

    env.book.settle_grant(
        g_today_1, "gw-1", delivered_quantity=3, input_tokens=2_000, output_tokens=500, fee_bps=1200
    )
    env.book.settle_grant(
        g_today_2, "gw-1", delivered_quantity=2, input_tokens=1_000, output_tokens=200, fee_bps=1200
    )
    # Settled with delivered requests whose charge rounds to zero -> no outbox charge row.
    settled_today_zero = env.book.settle_grant(
        g_today_zero, "gw-1", delivered_quantity=2, input_tokens=1, output_tokens=0, fee_bps=1200
    )
    assert settled_today_zero.charged_microdollars == 0
    assert settled_today_zero.weighted_tokens == 10
    env.book.settle_grant(
        g_yest, "gw-1", delivered_quantity=4, input_tokens=3_000, output_tokens=600, fee_bps=1500
    )
    # Sole settled grant on its day, delivered with small cached usage -> zero charge, no outbox row.
    settled_zero_only = env.book.settle_grant(
        g_zero_only_day,
        "gw-1",
        delivered_quantity=3,
        input_tokens=0,
        output_tokens=0,
        cached_tokens=4,
        fee_bps=1200,
    )
    assert settled_zero_only.charged_microdollars == 0
    assert settled_zero_only.weighted_tokens == 4
    env.book.settle_grant(
        g_old_in, "gw-1", delivered_quantity=1, input_tokens=500, output_tokens=100, fee_bps=1000
    )
    env.book.settle_grant(
        g_old_out, "gw-1", delivered_quantity=1, input_tokens=400, output_tokens=100, fee_bps=1000
    )

    with env.pool.connection() as conn, conn.transaction():
        charge_count = conn.execute(
            "SELECT COUNT(*) FROM auction_ledger_outbox "
            "WHERE grant_id = ANY(%s) AND kind = 'charge'",
            [[g_today_zero, g_zero_only_day]],
        ).fetchone()
    assert charge_count == (0,)

    # Lapse g_lapsed by canceling its order and aging it so it closes without reopening.
    env.book.cancel_order("ord-lapsed")
    env.set_timestamps(
        table="auction_grants",
        row_id=g_lapsed,
        created_at=datetime.now(UTC) - timedelta(hours=2),
    )
    lapsed = env.book.lapse_grants(offered_max_age_seconds=60, grade="pro")
    assert [g.grant_id for g in lapsed.grants] == [g_lapsed]
    # Keep g_offered offered and g_claimed claimed.
    assert env.book.get_grant(g_offered) is not None
    assert env.book.get_grant(g_claimed) is not None

    # Now create and settle one grant for seller-2 on today.
    env.book.pause_offer("s1-offer")
    env.book.resume_offer("s2-offer")
    g_s2 = _make_grant("ord-s2", "buyer-1", 5)
    # Claim g_s2 (g_offered is still offered on s1-offer, so make g_s2 older before claiming).
    env.set_timestamps(
        table="auction_grants",
        row_id=g_s2,
        created_at=datetime.now(UTC) - timedelta(minutes=10),
    )
    claimed_s2 = env.book.claim_grants("gw-2", limit=1, lease_seconds=60)
    assert [g.grant_id for g in claimed_s2] == [g_s2]
    env.book.settle_grant(
        g_s2, "gw-2", delivered_quantity=5, input_tokens=5_000, output_tokens=1_000, fee_bps=2500
    )

    def _check(today_utc: datetime) -> None:
        # Settle timestamps:
        # - g_today_1:       00:00:01 UTC today
        # - g_today_2:       00:30:00 UTC today
        # - g_today_zero:    00:45:00 UTC today (zero-charge fill on a day with paid fills)
        # - g_yest:          23:59:59 UTC yesterday (1 second before UTC midnight)
        # - g_zero_only_day: 2 days ago at 12:00 UTC (sole settled grant of that day, zero charge)
        # - g_old_in:        4 days ago at 12:00 UTC
        # - g_old_out:       10 days ago at 12:00 UTC (outside days=5)
        env.set_timestamps(
            table="auction_grants",
            row_id=g_today_1,
            updated_at=today_utc + timedelta(seconds=1),
        )
        env.set_timestamps(
            table="auction_grants",
            row_id=g_today_2,
            updated_at=today_utc + timedelta(minutes=30),
        )
        env.set_timestamps(
            table="auction_grants",
            row_id=g_today_zero,
            updated_at=today_utc + timedelta(minutes=45),
        )
        env.set_timestamps(
            table="auction_grants",
            row_id=g_yest,
            updated_at=today_utc - timedelta(seconds=1),
        )
        env.set_timestamps(
            table="auction_grants",
            row_id=g_zero_only_day,
            updated_at=today_utc - timedelta(days=2) + timedelta(hours=12),
        )
        env.set_timestamps(
            table="auction_grants",
            row_id=g_old_in,
            updated_at=today_utc - timedelta(days=4) + timedelta(hours=12),
        )
        env.set_timestamps(
            table="auction_grants",
            row_id=g_old_out,
            updated_at=today_utc - timedelta(days=10) + timedelta(hours=12),
        )
        # Put non-settled grants' updated_at on today so dropping status='settled' would distort today!
        for non_settled in (g_claimed, g_lapsed, g_offered):
            env.set_timestamps(
                table="auction_grants",
                row_id=non_settled,
                updated_at=today_utc + timedelta(hours=2),
            )
        env.set_timestamps(
            table="auction_grants",
            row_id=g_s2,
            updated_at=today_utc + timedelta(seconds=5),
        )

        # Compare seller_daily against sum of settled seller_fills per UTC day.
        settled_s1 = [
            f for f in env.views.seller_fills("seller-1", limit=50) if f.status is GrantStatus.SETTLED
        ]
        assert len(settled_s1) == 7

        daily_30 = env.views.seller_daily("seller-1", days=30)
        assert [d.day for d in daily_30] == [
            today_utc.date(),
            (today_utc - timedelta(days=1)).date(),
            (today_utc - timedelta(days=2)).date(),
            (today_utc - timedelta(days=4)).date(),
            (today_utc - timedelta(days=10)).date(),
        ]
        for row in daily_30:
            day_fills = [f for f in settled_s1 if f.updated_at.date() == row.day]
            assert row == SellerDay(
                day=row.day,
                fills=len(day_fills),
                delivered_requests=sum(f.delivered_quantity for f in day_fills),
                weighted_tokens=sum(f.weighted_tokens for f in day_fills),
                charged_microdollars=sum(f.charged_microdollars for f in day_fills),
                earned_microdollars=sum(f.earned_microdollars for f in day_fills),
                fee_microdollars=sum(f.fee_microdollars for f in day_fills),
            )
            assert row.earned_microdollars + row.fee_microdollars == row.charged_microdollars
            if row.charged_microdollars > 0:
                assert row.earned_microdollars != row.fee_microdollars
            assert type(row.weighted_tokens) is int
            assert type(row.charged_microdollars) is int
            assert type(row.earned_microdollars) is int
            assert type(row.fee_microdollars) is int

        # Explicitly assert zero-charge fills are counted on both their mixed day and solo day.
        assert daily_30[0].fills == 3
        assert daily_30[0].delivered_requests == 7
        assert daily_30[2] == SellerDay(
            day=(today_utc - timedelta(days=2)).date(),
            fills=1,
            delivered_requests=3,
            weighted_tokens=4,
            charged_microdollars=0,
            earned_microdollars=0,
            fee_microdollars=0,
        )

        # Window edge cases: days=1 -> today only; days=2 -> today + yesterday; days=5 -> excludes 10d ago.
        assert [d.day for d in env.views.seller_daily("seller-1", days=1)] == [today_utc.date()]
        assert [d.day for d in env.views.seller_daily("seller-1", days=2)] == [
            today_utc.date(),
            (today_utc - timedelta(days=1)).date(),
        ]
        assert [d.day for d in env.views.seller_daily("seller-1", days=5)] == [
            today_utc.date(),
            (today_utc - timedelta(days=1)).date(),
            (today_utc - timedelta(days=2)).date(),
            (today_utc - timedelta(days=4)).date(),
        ]

        # Seller 2 sees only its own single day and never seller-1's fills.
        s2_daily = env.views.seller_daily("seller-2", days=30)
        assert len(s2_daily) == 1
        assert s2_daily[0].day == today_utc.date()
        assert s2_daily[0].fills == 1
        assert s2_daily[0].delivered_requests == 5

        # Unknown seller gets empty tuple.
        assert env.views.seller_daily("unknown-seller", days=30) == ()

        # Session timezone invariance (D5): America/Los_Angeles pool returns identical UTC days and UTC times.
        la_pool = env.make_pool(timezone="America/Los_Angeles")
        try:
            la_views = AuctionViews(la_pool)
            assert la_views.seller_daily("seller-1", days=30) == daily_30
            la_fills = la_views.seller_fills("seller-1", limit=50)
            assert la_fills == env.views.seller_fills("seller-1", limit=50)
            assert all(f.created_at.tzinfo == UTC and f.updated_at.tzinfo == UTC for f in la_fills)
            la_offers = la_views.list_offers("seller-1")
            assert la_offers == env.views.list_offers("seller-1")
            assert all(o.created_at.tzinfo == UTC and o.updated_at.tzinfo == UTC for o in la_offers)
        finally:
            la_pool.close()

    _run_on_stable_utc_day(env, _check)


# --- Step 3: Buyer side tests ------------------------------------------------


def test_list_orders_visibility_status_filter_and_paging_with_ties(env: ViewsEnv) -> None:
    """Two buyers: each sees only its own orders in full, filtered by status,
    newest first by (created_at, order_id), with 3-page cursor paging across ties."""
    env.book.add_grade("pro")
    env.book.place_offer(
        offer_id="s1-o1",
        grade="pro",
        owner="seller-1",
        provider="prov-1",
        model="m/1",
        limit_price=10_000_000,
        max_concurrency=5,
    )
    env.book.resume_offer("s1-o1")

    # Buyer 1 creates 5 orders: pending_new, filled, new, canceled and a second new
    # (none rejected).
    o_pending = env.book.place_order(
        order_id="b1-ord-a",
        grade="pro",
        owner="buyer-1",
        batch_id="batch-b1-a",
        limit_price=10_000_000,
        quantity=2,
        hold_microdollars=1_000_000,
        lifetime_seconds=3600,
    )
    env.book.place_order(
        order_id="b1-ord-b",
        grade="pro",
        owner="buyer-1",
        batch_id="batch-b1-b",
        limit_price=10_000_000,
        quantity=5,
        hold_microdollars=1_000_000,
        lifetime_seconds=3600,
    )
    env.book.record_hold_result("b1-ord-b")
    r1 = env.book.run_round("pro")
    assert len(r1.grants) == 1
    o_filled = env.book.get_order("b1-ord-b")
    assert o_filled is not None and o_filled.state.status is OrderStatus.FILLED

    _place_funded_order(
        env.book, order_id="b1-ord-c", grade="pro", owner="buyer-1", limit_price=10_000_000, quantity=3
    )
    o_new_1 = env.book.get_order("b1-ord-c")
    assert o_new_1 is not None and o_new_1.state.status is OrderStatus.NEW

    _place_funded_order(
        env.book, order_id="b1-ord-d", grade="pro", owner="buyer-1", limit_price=10_000_000, quantity=3
    )
    o_canceled = env.book.cancel_order("b1-ord-d")
    assert o_canceled.state.status is OrderStatus.CANCELED

    _place_funded_order(
        env.book, order_id="b1-ord-e", grade="pro", owner="buyer-1", limit_price=10_000_000, quantity=3
    )
    o_new_2 = env.book.get_order("b1-ord-e")
    assert o_new_2 is not None and o_new_2.state.status is OrderStatus.NEW

    # Buyer 2 places orders of its own; one of them is rejected.
    _place_funded_order(
        env.book, order_id="b2-ord-1", grade="pro", owner="buyer-2", limit_price=10_000_000, quantity=2
    )
    env.book.place_order(
        order_id="b2-ord-2",
        grade="pro",
        owner="buyer-2",
        batch_id="batch-b2-2",
        limit_price=10_000_000,
        quantity=2,
        hold_microdollars=1_000_000,
        lifetime_seconds=3600,
    )
    env.book.record_hold_result("b2-ord-2", refused=True)

    # Set deliberate created_at ties on buyer-1's orders: 3 at t_hi, 2 at t_lo.
    # Also place buyer-2's NEW order at t_lo so cursor paging would leak it if owner filter broke.
    t_hi = datetime(2026, 6, 1, 14, 0, 0, tzinfo=UTC)
    t_lo = datetime(2026, 6, 1, 13, 0, 0, tzinfo=UTC)
    for oid in ("b1-ord-a", "b1-ord-c", "b1-ord-e"):
        env.set_timestamps(table="auction_orders", row_id=oid, created_at=t_hi)
    for oid in ("b1-ord-b", "b1-ord-d", "b2-ord-1"):
        env.set_timestamps(table="auction_orders", row_id=oid, created_at=t_lo)

    all_b1 = env.views.list_orders("buyer-1")
    assert [o.order_id for o in all_b1] == [
        "b1-ord-e",
        "b1-ord-c",
        "b1-ord-a",
        "b1-ord-d",
        "b1-ord-b",
    ]
    assert all(o.owner == "buyer-1" for o in all_b1)
    assert all(
        o.created_at.tzinfo == UTC and o.updated_at.tzinfo == UTC and o.deadline.tzinfo == UTC
        for o in all_b1
    )
    for order in all_b1:
        assert isinstance(order, Order)
        assert order == env.book.get_order(order.order_id)

    # Buyer 2 sees only buyer 2's orders.
    all_b2 = env.views.list_orders("buyer-2")
    assert {o.order_id for o in all_b2} == {"b2-ord-1", "b2-ord-2"}
    assert env.views.list_orders("unknown-buyer") == ()

    # Status filter returns exact matching status for this owner only.
    b1_new = env.views.list_orders("buyer-1", status=OrderStatus.NEW)
    assert [o.order_id for o in b1_new] == ["b1-ord-e", "b1-ord-c"]
    assert env.views.list_orders("buyer-1", status=OrderStatus.REJECTED) == ()
    assert [o.order_id for o in env.views.list_orders("buyer-2", status=OrderStatus.REJECTED)] == [
        "b2-ord-2"
    ]
    assert [o.order_id for o in env.views.list_orders("buyer-1", status=OrderStatus.PENDING_NEW)] == [
        o_pending.order_id
    ]
    assert [o.order_id for o in env.views.list_orders("buyer-1", status=OrderStatus.CANCELED)] == [
        o_canceled.order_id
    ]
    assert [o.order_id for o in env.views.list_orders("buyer-1", status=OrderStatus.FILLED)] == [
        o_filled.order_id
    ]

    # Three pages of size 2, 2, 1 (short last page) + empty 4th page across ties.
    p1 = env.views.list_orders("buyer-1", limit=2)
    assert [o.order_id for o in p1] == ["b1-ord-e", "b1-ord-c"]
    p2 = env.views.list_orders(
        "buyer-1",
        limit=2,
        before=(p1[-1].created_at.astimezone(timezone(timedelta(hours=5))), p1[-1].order_id),
    )
    assert [o.order_id for o in p2] == ["b1-ord-a", "b1-ord-d"]
    p3 = env.views.list_orders("buyer-1", limit=2, before=(p2[-1].created_at, p2[-1].order_id))
    assert [o.order_id for o in p3] == ["b1-ord-b"]
    p4 = env.views.list_orders("buyer-1", limit=2, before=(p3[-1].created_at, p3[-1].order_id))
    assert p4 == ()
    assert p1 + p2 + p3 == all_b1

    # Status filter + cursor paging across tied timestamps.
    np1 = env.views.list_orders("buyer-1", status=OrderStatus.NEW, limit=1)
    assert [o.order_id for o in np1] == ["b1-ord-e"]
    np2 = env.views.list_orders(
        "buyer-1", status=OrderStatus.NEW, limit=1, before=(np1[-1].created_at, np1[-1].order_id)
    )
    assert [o.order_id for o in np2] == ["b1-ord-c"]
    np3 = env.views.list_orders(
        "buyer-1", status=OrderStatus.NEW, limit=1, before=(np2[-1].created_at, np2[-1].order_id)
    )
    assert np3 == ()


def test_list_orders_status_and_cursor_branch_returns_at_most_limit(env: ViewsEnv) -> None:
    """With a status filter and a cursor, a page holds at most ``limit`` orders
    even when more of them remain."""
    env.book.add_grade("pro")
    placed = [f"lim-ord-{n}" for n in range(4)]
    for order_id in placed:
        _place_funded_order(
            env.book, order_id=order_id, grade="pro", owner="buyer-lim", limit_price=10_000_000, quantity=1
        )
    # Distinct, increasing creation times, so that the newest-first order is known.
    base = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    for minute, order_id in enumerate(placed):
        env.set_timestamps(
            table="auction_orders", row_id=order_id, created_at=base + timedelta(minutes=minute)
        )
    newest_first = list(reversed(placed))

    everything = env.views.list_orders("buyer-lim", status=OrderStatus.NEW)
    assert [o.order_id for o in everything] == newest_first

    page_1 = env.views.list_orders("buyer-lim", status=OrderStatus.NEW, limit=1)
    assert [o.order_id for o in page_1] == newest_first[:1]
    # Three orders remain after the cursor; a page of one returns one.
    page_2 = env.views.list_orders(
        "buyer-lim",
        status=OrderStatus.NEW,
        limit=1,
        before=(page_1[-1].created_at, page_1[-1].order_id),
    )
    assert [o.order_id for o in page_2] == newest_first[1:2]
    page_3 = env.views.list_orders(
        "buyer-lim",
        status=OrderStatus.NEW,
        limit=2,
        before=(page_2[-1].created_at, page_2[-1].order_id),
    )
    assert [o.order_id for o in page_3] == newest_first[2:4]
    page_4 = env.views.list_orders(
        "buyer-lim",
        status=OrderStatus.NEW,
        limit=2,
        before=(page_3[-1].created_at, page_3[-1].order_id),
    )
    assert page_4 == ()
    # The same cursor without the status filter (the other cursor branch).
    plain_2 = env.views.list_orders(
        "buyer-lim", limit=1, before=(page_1[-1].created_at, page_1[-1].order_id)
    )
    assert [o.order_id for o in plain_2] == newest_first[1:2]


def test_list_orders_status_set_filter_paging_and_owner_isolation(env: ViewsEnv) -> None:
    """Status-set filtering returns exactly the owner's orders in those statuses,
    newest first across ties, pages without gaps or repeats, and never leaks
    another owner's orders."""
    assert OPEN_ORDER_STATUSES == BOOK_STATUSES | {OrderStatus.PENDING_NEW}
    env.book.add_grade("pro")

    # 1. Create a filled order and a partially_filled order via real rounds.
    env.book.place_offer(
        offer_id="set-off-1",
        grade="pro",
        owner="seller-set",
        provider="prov-set",
        model="m/set",
        limit_price=10_000_000,
        max_concurrency=2,
    )
    env.book.resume_offer("set-off-1")

    _place_funded_order(
        env.book, order_id="b1-filled", grade="pro", owner="buyer-1", limit_price=10_000_000, quantity=2
    )
    r_fill = env.book.run_round("pro")
    assert len(r_fill.grants) == 1
    env.book.claim_grants("gw-set", limit=10)
    env.book.settle_grant(
        r_fill.grants[0].grant_id,
        "gw-set",
        delivered_quantity=2,
        input_tokens=100,
        output_tokens=20,
        fee_bps=550,
    )
    filled = env.book.get_order("b1-filled")
    assert filled is not None and filled.state.status is OrderStatus.FILLED

    # Now offer capacity is free (2 slots): a quantity-5 order becomes partially_filled.
    _place_funded_order(
        env.book, order_id="b1-partial", grade="pro", owner="buyer-1", limit_price=10_000_000, quantity=5
    )
    r_part = env.book.run_round("pro")
    assert len(r_part.grants) == 1
    partial = env.book.get_order("b1-partial")
    assert partial is not None and partial.state.status is OrderStatus.PARTIALLY_FILLED

    # Pause the offer so subsequent rounds only expire orders and do not fill new ones.
    env.book.pause_offer("set-off-1")

    # 2. Expired order: push its created_at/deadline into the past, then run a round.
    _place_funded_order(
        env.book, order_id="b1-expired", grade="pro", owner="buyer-1", limit_price=10_000_000, quantity=2
    )
    env.set_timestamps(
        table="auction_orders",
        row_id="b1-expired",
        created_at=datetime(2020, 1, 1, 0, 0, 0, tzinfo=UTC),
    )
    r_exp = env.book.run_round("pro")
    assert "b1-expired" in r_exp.expired_order_ids
    expired = env.book.get_order("b1-expired")
    assert expired is not None and expired.state.status is OrderStatus.EXPIRED

    # 3. Canceled, rejected, pending_new, and three new orders for buyer-1.
    _place_funded_order(
        env.book, order_id="b1-canceled", grade="pro", owner="buyer-1", limit_price=10_000_000, quantity=2
    )
    canceled = env.book.cancel_order("b1-canceled")
    assert canceled.state.status is OrderStatus.CANCELED

    env.book.place_order(
        order_id="b1-rejected",
        grade="pro",
        owner="buyer-1",
        batch_id="batch-b1-rejected",
        limit_price=10_000_000,
        quantity=2,
        hold_microdollars=1_000_000,
        lifetime_seconds=3600,
    )
    env.book.record_hold_result("b1-rejected", refused=True)
    rejected = env.book.get_order("b1-rejected")
    assert rejected is not None and rejected.state.status is OrderStatus.REJECTED

    env.book.place_order(
        order_id="b1-pending",
        grade="pro",
        owner="buyer-1",
        batch_id="batch-b1-pending",
        limit_price=10_000_000,
        quantity=2,
        hold_microdollars=1_000_000,
        lifetime_seconds=3600,
    )
    _place_funded_order(
        env.book, order_id="b1-new-1", grade="pro", owner="buyer-1", limit_price=10_000_000, quantity=2
    )
    _place_funded_order(
        env.book, order_id="b1-new-2", grade="pro", owner="buyer-1", limit_price=10_000_000, quantity=2
    )
    _place_funded_order(
        env.book, order_id="b1-new-3", grade="pro", owner="buyer-1", limit_price=10_000_000, quantity=2
    )

    # 4. Open orders belonging to buyer-2 at interleaved and tied timestamps.
    env.book.place_order(
        order_id="b2-pending",
        grade="pro",
        owner="buyer-2",
        batch_id="batch-b2-pending",
        limit_price=10_000_000,
        quantity=2,
        hold_microdollars=1_000_000,
        lifetime_seconds=3600,
    )
    _place_funded_order(
        env.book, order_id="b2-new", grade="pro", owner="buyer-2", limit_price=10_000_000, quantity=2
    )

    # Deliberate timestamps with ties:
    # t3: b1-new-3, b1-new-1, b2-new (buyer-2 tied at top)
    # t2: b1-pending, b1-expired, b1-filled
    # t1: b1-partial, b1-new-2, b2-pending (buyer-2 tied at bottom)
    # t0: b1-canceled, b1-rejected
    t3 = datetime(2026, 6, 1, 15, 0, 0, tzinfo=UTC)
    t2 = datetime(2026, 6, 1, 14, 0, 0, tzinfo=UTC)
    t1 = datetime(2026, 6, 1, 13, 0, 0, tzinfo=UTC)
    t0 = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    for oid, ts in (
        ("b1-new-3", t3),
        ("b1-new-1", t3),
        ("b2-new", t3),
        ("b1-pending", t2),
        ("b1-expired", t2),
        ("b1-filled", t2),
        ("b1-partial", t1),
        ("b1-new-2", t1),
        ("b2-pending", t1),
        ("b1-canceled", t0),
        ("b1-rejected", t0),
    ):
        env.set_timestamps(table="auction_orders", row_id=oid, created_at=ts)

    expected_open_ids = [
        "b1-new-3",
        "b1-new-1",
        "b1-pending",
        "b1-partial",
        "b1-new-2",
    ]
    open_orders = env.views.list_orders("buyer-1", status=OPEN_ORDER_STATUSES)
    assert [o.order_id for o in open_orders] == expected_open_ids
    assert all(o.owner == "buyer-1" for o in open_orders)
    assert all(o.state.status in OPEN_ORDER_STATUSES for o in open_orders)

    # Mutable set and single-element set work identically.
    assert env.views.list_orders("buyer-1", status=set(OPEN_ORDER_STATUSES)) == open_orders
    assert [o.order_id for o in env.views.list_orders("buyer-1", status={OrderStatus.EXPIRED})] == [
        "b1-expired"
    ]
    assert [o.order_id for o in env.views.list_orders("buyer-2", status=OPEN_ORDER_STATUSES)] == [
        "b2-new",
        "b2-pending",
    ]

    # Page through all 5 open orders (2 + 2 + 1 + empty) across tied timestamps.
    p1 = env.views.list_orders("buyer-1", status=OPEN_ORDER_STATUSES, limit=2)
    assert [o.order_id for o in p1] == ["b1-new-3", "b1-new-1"]
    p2 = env.views.list_orders(
        "buyer-1",
        status=OPEN_ORDER_STATUSES,
        limit=2,
        before=(p1[-1].created_at, p1[-1].order_id),
    )
    assert [o.order_id for o in p2] == ["b1-pending", "b1-partial"]
    p3 = env.views.list_orders(
        "buyer-1",
        status=OPEN_ORDER_STATUSES,
        limit=2,
        before=(p2[-1].created_at, p2[-1].order_id),
    )
    assert [o.order_id for o in p3] == ["b1-new-2"]
    p4 = env.views.list_orders(
        "buyer-1",
        status=OPEN_ORDER_STATUSES,
        limit=2,
        before=(p3[-1].created_at, p3[-1].order_id),
    )
    assert p4 == ()
    assert p1 + p2 + p3 == open_orders


def test_get_order_for_and_get_order_for_batch_indistinguishable_for_foreign_ids(
    env: ViewsEnv,
) -> None:
    """Asking for another account's order_id or batch_id raises the exact same
    NotFoundError and message as when that id does not exist at all."""
    env.book.add_grade("pro")

    probe_order_id = "probe-order-42"
    probe_batch_id = "batch-probe-order-42"

    # Capture errors BEFORE the order exists.
    with pytest.raises(NotFoundError) as missing_order_exc:
        env.views.get_order_for("buyer-2", probe_order_id)
    with pytest.raises(NotFoundError) as missing_batch_exc:
        env.views.get_order_for_batch("buyer-2", probe_batch_id)
    with pytest.raises(NotFoundError) as missing_fills_exc:
        env.views.order_fills("buyer-2", probe_order_id)

    # Buyer 1 now creates that exact order_id and batch_id.
    _place_funded_order(
        env.book,
        order_id=probe_order_id,
        grade="pro",
        owner="buyer-1",
        limit_price=10_000_000,
        quantity=3,
    )
    expected = env.book.get_order(probe_order_id)
    assert expected is not None

    # Buyer 1 retrieves it via both methods and sees empty fills.
    got_by_id = env.views.get_order_for("buyer-1", probe_order_id)
    got_by_batch = env.views.get_order_for_batch("buyer-1", probe_batch_id)
    assert got_by_id == expected
    assert got_by_batch == expected
    assert got_by_id.created_at.tzinfo == UTC
    assert got_by_batch.created_at.tzinfo == UTC
    assert env.views.order_fills("buyer-1", probe_order_id) == ()

    # Buyer 2 gets the EXACT same NotFoundError and message as before it existed.
    with pytest.raises(NotFoundError) as foreign_order_exc:
        env.views.get_order_for("buyer-2", probe_order_id)
    with pytest.raises(NotFoundError) as foreign_batch_exc:
        env.views.get_order_for_batch("buyer-2", probe_batch_id)
    with pytest.raises(NotFoundError) as foreign_fills_exc:
        env.views.order_fills("buyer-2", probe_order_id)

    assert str(foreign_order_exc.value) == str(missing_order_exc.value)
    assert str(foreign_batch_exc.value) == str(missing_batch_exc.value)
    assert str(foreign_fills_exc.value) == str(missing_fills_exc.value)
    assert str(foreign_fills_exc.value) == str(foreign_order_exc.value)


def test_buyer_order_readers_return_the_api_key_hash_the_book_stored(env: ViewsEnv) -> None:
    """Each reader of a buyer's order returns the order the book stored, with
    the API key hash it was placed with (and an empty one when none was given)."""
    env.book.add_grade("pro")
    keyed = env.book.place_order(
        order_id="ord-keyed",
        grade="pro",
        owner="buyer-1",
        batch_id="batch-keyed",
        limit_price=10_000_000,
        quantity=1,
        hold_microdollars=1_000,
        lifetime_seconds=600,
        api_key_hash="hash-of-key-1",
    )
    plain = env.book.place_order(
        order_id="ord-plain",
        grade="pro",
        owner="buyer-1",
        batch_id="batch-plain",
        limit_price=10_000_000,
        quantity=1,
        hold_microdollars=1_000,
        lifetime_seconds=600,
    )
    assert keyed.api_key_hash == "hash-of-key-1"
    assert plain.api_key_hash == ""

    assert env.views.get_order_for("buyer-1", "ord-keyed") == keyed
    assert env.views.get_order_for_batch("buyer-1", "batch-keyed") == keyed
    assert env.views.get_order_for("buyer-1", "ord-plain") == plain
    listed = {order.order_id: order for order in env.views.list_orders("buyer-1")}
    assert listed == {"ord-keyed": keyed, "ord-plain": plain}
    by_status = env.views.list_orders("buyer-1", status=OrderStatus.PENDING_NEW)
    assert {order.order_id: order.api_key_hash for order in by_status} == {
        "ord-keyed": "hash-of-key-1",
        "ord-plain": "",
    }


def test_order_fills_reveal_provider_mixed_offers_ordering_and_live_toggle(env: ViewsEnv) -> None:
    """Two providers (one revealing, one hidden) and two buyers: an order filled
    by both offers reveals only the opted-in provider, orders oldest first by
    (created_at, grant_id), and reflects reveal_provider at read time."""
    env.book.add_grade("pro")

    # Provider 1 opts in to reveal_provider=True; Provider 2 keeps reveal_provider=False.
    env.book.place_offer(
        offer_id="off-reveal",
        grade="pro",
        owner="seller-1",
        provider="visible-cloud",
        model="model/alpha",
        limit_price=10_000_000,
        max_concurrency=4,
        reveal_provider=True,
    )
    env.book.resume_offer("off-reveal")

    env.book.place_offer(
        offer_id="off-hidden",
        grade="pro",
        owner="seller-2",
        provider="secret-cloud",
        model="model/beta",
        limit_price=10_000_000,
        max_concurrency=4,
        reveal_provider=False,
    )
    env.book.resume_offer("off-hidden")

    # Buyer 1 places an order of 10 requests; round 1 fills 4 from seller-1 + 4 from seller-2 (same created_at!).
    _place_funded_order(
        env.book,
        order_id="b1-mixed",
        grade="pro",
        owner="buyer-1",
        limit_price=10_000_000,
        quantity=10,
    )
    r1 = env.book.run_round("pro")
    assert len(r1.grants) == 2
    assert r1.grants[0].created_at == r1.grants[1].created_at

    # Claim and settle both r1 grants so capacity returns for round 2.
    claimed_r1 = env.book.claim_grants("gw-1", limit=10, lease_seconds=60)
    assert len(claimed_r1) == 2
    settled_r1: dict[str, Any] = {}
    for g in claimed_r1:
        settled_r1[g.grant_id] = env.book.settle_grant(
            g.grant_id,
            "gw-1",
            delivered_quantity=g.quantity,
            input_tokens=1_000,
            output_tokens=200,
            fee_bps=1000,
        )

    # Buyer 2 also gets a fill in round 2, and buyer 1 gets its remaining 2 requests in round 2.
    _place_funded_order(
        env.book,
        order_id="b2-other",
        grade="pro",
        owner="buyer-2",
        limit_price=10_000_000,
        quantity=3,
    )
    r2 = env.book.run_round("pro")
    b1_r2_grants = [g for g in r2.grants if g.order_id == "b1-mixed"]
    b2_r2_grants = [g for g in r2.grants if g.order_id == "b2-other"]
    assert len(b1_r2_grants) == 1
    assert len(b2_r2_grants) >= 1

    # Give r1 grants an earlier timestamp and r2 grant a strictly later timestamp.
    t1 = datetime(2026, 6, 1, 10, 0, 0, tzinfo=UTC)
    t2 = datetime(2026, 6, 1, 10, 1, 0, tzinfo=UTC)
    for g in r1.grants:
        env.set_timestamps(table="auction_grants", row_id=g.grant_id, created_at=t1)
    env.set_timestamps(
        table="auction_grants", row_id=b1_r2_grants[0].grant_id, created_at=t2
    )

    fills = env.views.order_fills("buyer-1", "b1-mixed")
    assert len(fills) == 3

    # Oldest first by (created_at ASC, grant_id ASC): r1's two tied grants first, then r2's grant.
    assert fills[0].created_at == fills[1].created_at == t1
    assert fills[0].grant_id < fills[1].grant_id
    assert fills[2].created_at == t2
    assert all(f.created_at.tzinfo == UTC and f.updated_at.tzinfo == UTC for f in fills)

    # Verify field by field for r1 grants: revealing offer shows provider, hidden offer shows None.
    r1_by_id = {g.grant_id: settled_r1[g.grant_id] for g in r1.grants}
    for fill in fills[:2]:
        g = r1_by_id[fill.grant_id]
        expected_model = "model/alpha" if g.offer_id == "off-reveal" else "model/beta"
        expected_provider = "visible-cloud" if g.offer_id == "off-reveal" else None
        assert fill == BuyerFill(
            grant_id=g.grant_id,
            clear_id=g.clear_id,
            grade="pro",
            quantity=g.quantity,
            price=g.price,
            status=GrantStatus.SETTLED,
            delivered_quantity=g.delivered_quantity,
            weighted_tokens=g.weighted_tokens,
            charged_microdollars=g.charged_microdollars,
            model=expected_model,
            provider=expected_provider,
            created_at=t1,
            updated_at=g.updated_at.astimezone(UTC),
        )

    assert {fills[0].provider, fills[1].provider} == {"visible-cloud", None}
    assert {fills[0].model, fills[1].model} == {"model/alpha", "model/beta"}

    # Buyer 2 cannot read buyer 1's order fills, and buyer 1 cannot read buyer 2's.
    with pytest.raises(NotFoundError):
        env.views.order_fills("buyer-2", "b1-mixed")
    with pytest.raises(NotFoundError):
        env.views.order_fills("buyer-1", "b2-other")

    # reveal_provider is evaluated at read time: flip both offers and re-read.
    with env.pool.connection() as conn, conn.transaction():
        conn.execute("UPDATE auction_offers SET reveal_provider = NOT reveal_provider")
    flipped = env.views.order_fills("buyer-1", "b1-mixed")
    assert {flipped[0].provider, flipped[1].provider} == {"secret-cloud", None}
    for fill in flipped[:2]:
        if fill.model == "model/alpha":
            assert fill.provider is None
        else:
            assert fill.provider == "secret-cloud"


# --- Step 4: Public tape and no-locks tests ----------------------------------


def _run_traded_round(
    book: AuctionBook,
    *,
    grade: str,
    tag: str,
    price: int,
    volume: int,
    index_level: int | None = None,
) -> Any:
    """Run one clearing round in ``grade`` that trades ``volume`` at ``price``,
    then withdraw the offer so later rounds in this grade do not match it again."""
    offer_id = f"off-{tag}"
    order_id = f"ord-{tag}"
    book.place_offer(
        offer_id=offer_id,
        grade=grade,
        owner=f"seller-{tag}",
        provider=f"prov-{tag}",
        model=f"model/{tag}",
        limit_price=price,
        max_concurrency=volume,
    )
    book.resume_offer(offer_id)
    _place_funded_order(
        book,
        order_id=order_id,
        grade=grade,
        owner=f"buyer-{tag}",
        limit_price=price,
        quantity=volume,
        hold_microdollars=1_000_000_000,
    )
    res = book.run_round(grade, index_level=index_level)
    assert res.round is not None
    assert res.round.price == price
    assert res.round.volume == volume
    # Withdraw offer so future rounds in this grade do not match it again.
    book.withdraw_offer(offer_id)
    return res.round


def test_minute_history_excludes_solo_other_books_and_outside_window(env: ViewsEnv) -> None:
    from psycopg.types.json import Jsonb

    from trusted_router.token_auction import schema_cli

    end = datetime(2026, 12, 10, 12, tzinfo=UTC)
    with env.pool.connection() as conn, conn.transaction():
        for grade in ("advanced", "advanced-open"):
            conn.execute("INSERT INTO auction_grades (grade) VALUES (%s)", [grade])
        for grade, age_minutes, price, solo in (
            ("advanced", 10_000, 9, False), ("advanced", 9000, 11, False),
            ("advanced", 2000, None, False), ("advanced", 1442, 99, True),
            ("advanced-open", 1441, 31, False), ("advanced", 1440, 12, False),
            ("advanced", 4, None, False), ("advanced", 2, 6, True),
            ("advanced", 1, 20, False), ("advanced", 0, 15, False),
            ("advanced-open", 1, 1, False),
        ):
            at = end - timedelta(minutes=age_minutes)
            vol = int(price is not None)
            conn.execute(
                """
                WITH c AS (
                  INSERT INTO auction_clears
                    (grade, cleared_at, price, index_level, volume, demand_at_price, supply_at_price)
                  VALUES (%s, %s, %s, 15, %s, %s, %s) RETURNING clear_id
                )
                INSERT INTO auction_events (kind, grade, at, clear_id, detail)
                SELECT 'round_cleared', %s, %s, clear_id, %s::jsonb FROM c
                """,
                [grade, at, price, vol, vol, vol, grade, at, Jsonb({"volume": vol, **({"solo": True} if solo else {})})],
            )
    tape = env.views.minute_history("advanced", end=end)
    assert [(r.price, r.volume, r.index_level) for r in tape.rounds] == [(20, 1, 15), (None, 0, 15), (12, 1, 15)]
    assert tape.prior_lookup_ready and tape.prior_trade
    assert (tape.prior_trade.price, tape.prior_trade.cleared_at) == (11, end - timedelta(minutes=9000))
    quiet = env.views.minute_history("advanced", end=end + timedelta(days=10))
    assert not quiet.rounds and quiet.prior_trade and quiet.prior_trade.cleared_at == end
    empty = env.views.minute_history("efficient", end=end)
    assert empty.prior_lookup_ready and empty.prior_trade is None and not empty.rounds
    with env.pool.connection() as conn:
        prior_def = conn.execute("SELECT pg_get_indexdef('auction_events_matched_minute'::regclass)").fetchone()
        conn.execute("DROP INDEX auction_events_matched_minute")
    installing = env.views.minute_history("advanced", end=end)
    assert not installing.prior_lookup_ready and installing.prior_trade is None and installing.rounds == tape.rounds
    with env.pool.connection() as conn:
        definition = conn.execute("SELECT pg_get_indexdef('auction_events_minute_tape'::regclass)").fetchone()
        conn.execute("DROP INDEX auction_events_minute_tape")
    with pytest.raises(ViewUnavailable):
        env.views.minute_history("advanced", end=end)
    for _ in range(2):
        schema_cli._build_minute_tape_index(SimpleNamespace(book_pool=env.pool))
    with env.pool.connection() as conn:
        assert conn.execute("SELECT pg_get_indexdef('auction_events_minute_tape'::regclass)").fetchone() == definition
        assert conn.execute("SELECT pg_get_indexdef('auction_events_matched_minute'::regclass)").fetchone() == prior_def
    assert env.views.minute_history("advanced", end=end) == tape


def test_list_grades_and_latest_rounds_and_list_rounds(env: ViewsEnv) -> None:
    """Public tape lists grades without halt_reason, returns latest round per
    cleared grade only, and paginates list_rounds newest-first with before."""
    # Register out of alphabetical order.
    env.book.add_grade("pro")
    env.book.add_grade("advanced")
    env.book.add_grade("efficient")

    # Halt 'efficient' with a secret operator note (never cleared).
    env.book.halt_grade("efficient", "operator-secret-incident-123")

    # Run 5 rounds on 'pro' (mix of traded and untraded, with and without index_level).
    r_p1 = _run_traded_round(env.book, grade="pro", tag="p1", price=100, volume=2, index_level=500)
    r_p2 = env.book.run_round("pro", index_level=510).round
    assert r_p2 is not None and r_p2.price is None and r_p2.volume == 0
    r_p3 = _run_traded_round(env.book, grade="pro", tag="p3", price=120, volume=3, index_level=None)
    r_p4 = env.book.run_round("pro", index_level=None).round
    assert r_p4 is not None and r_p4.price is None and r_p4.index_level is None
    r_p5 = _run_traded_round(env.book, grade="pro", tag="p5", price=110, volume=4, index_level=520)

    # Run 2 rounds on 'advanced', ending with an untraded round.
    r_a1 = _run_traded_round(env.book, grade="advanced", tag="a1", price=200, volume=1, index_level=900)
    r_a2 = env.book.run_round("advanced", index_level=910).round
    assert r_a2 is not None

    # Assign explicit strictly increasing timestamps to verify exact ordering.
    base = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    for idx, rnd in enumerate((r_p1, r_p2, r_p3, r_p4, r_p5)):
        env.set_timestamps(
            table="auction_clears",
            row_id=rnd.clear_id,
            cleared_at=base + timedelta(minutes=idx),
        )
    env.set_timestamps(
        table="auction_clears",
        row_id=r_a1.clear_id,
        cleared_at=base + timedelta(minutes=1),
    )
    env.set_timestamps(
        table="auction_clears",
        row_id=r_a2.clear_id,
        cleared_at=base + timedelta(minutes=2),
    )

    # list_grades: ascending by grade, halted flag accurate, no halt_reason exposed.
    grades = env.views.list_grades()
    assert [g.grade for g in grades] == ["advanced", "efficient", "pro"]
    assert grades[0].halted is False and grades[0].last_cleared_at is not None
    assert grades[0].last_cleared_at.tzinfo == UTC
    assert grades[1] == TapeGrade(grade="efficient", halted=True, last_cleared_at=None)
    assert grades[2].halted is False and grades[2].last_cleared_at is not None
    assert grades[2].last_cleared_at.tzinfo == UTC
    # The value is the grade row's own (the round rows above were re-dated by
    # hand; the grade rows were not).
    for tape_grade in (grades[0], grades[2]):
        book_grade = env.book.get_grade(tape_grade.grade)
        assert book_grade is not None and book_grade.last_cleared_at is not None
        assert tape_grade.last_cleared_at == book_grade.last_cleared_at
    assert grades[0].last_cleared_at != grades[2].last_cleared_at
    assert "operator-secret-incident-123" not in repr(grades)

    # latest_rounds: only grades that have cleared ('advanced', 'pro'), ordered by grade ASC.
    latest = env.views.latest_rounds()
    assert latest == (
        TapeRound(
            grade="advanced",
            cleared_at=base + timedelta(minutes=2),
            index_level=910,
            price=None,
            volume=0,
            demand_at_price=0,
            supply_at_price=0,
        ),
        TapeRound(
            grade="pro",
            cleared_at=base + timedelta(minutes=4),
            index_level=520,
            price=110,
            volume=4,
            demand_at_price=4,
            supply_at_price=4,
        ),
    )

    # list_rounds: newest first, 3 pages (2, 2, 1 short) + empty 4th page; unknown grade -> ().
    all_pro = env.views.list_rounds("pro", limit=20)
    assert len(all_pro) == 5
    assert [r.cleared_at for r in all_pro] == [
        base + timedelta(minutes=4),
        base + timedelta(minutes=3),
        base + timedelta(minutes=2),
        base + timedelta(minutes=1),
        base,
    ]
    assert [r.price for r in all_pro] == [110, None, 120, None, 100]
    assert [r.index_level for r in all_pro] == [520, None, None, 510, 500]
    assert all(r.grade == "pro" and r.cleared_at.tzinfo == UTC for r in all_pro)

    rp1 = env.views.list_rounds("pro", limit=2)
    assert len(rp1) == 2
    rp2 = env.views.list_rounds(
        "pro",
        limit=2,
        before=rp1[-1].cleared_at.astimezone(timezone(timedelta(hours=-7))),
    )
    assert len(rp2) == 2
    rp3 = env.views.list_rounds("pro", limit=2, before=rp2[-1].cleared_at)
    assert len(rp3) == 1
    rp4 = env.views.list_rounds("pro", limit=2, before=rp3[-1].cleared_at)
    assert rp4 == ()
    assert rp1 + rp2 + rp3 == all_pro

    assert env.views.list_rounds("unknown-grade") == ()
    assert env.views.list_rounds("efficient") == ()


def test_daily_summary_vwap_half_up_untraded_days_boundaries_and_session_timezone(
    env: ViewsEnv,
) -> None:
    """daily_summary computes exact half-up VWAP over traded rounds only, counts
    all rounds vs traded rounds, handles untraded-only days, selects last_price
    over traded rounds and last_index_level over indexed rounds, and uses UTC
    boundaries regardless of session TimeZone."""
    env.book.add_grade("pro")
    env.book.add_grade("other")

    # Day 0 (today):
    # 2 traded rounds (price=10 vol=1, price=11 vol=1 -> exact 21/2 = 10.5 -> half-up 11)
    # + 3 untraded rounds, with last_index_level on an untraded round after the last trade.
    d0_t1 = _run_traded_round(env.book, grade="pro", tag="d0-t1", price=10, volume=1, index_level=1000)
    d0_u1 = env.book.run_round("pro", index_level=1100).round
    d0_t2 = _run_traded_round(env.book, grade="pro", tag="d0-t2", price=11, volume=1, index_level=None)
    d0_u2 = env.book.run_round("pro", index_level=1200).round
    d0_u3 = env.book.run_round("pro", index_level=None).round
    assert d0_u1 is not None and d0_u2 is not None and d0_u3 is not None

    # Day -1 (yesterday): ONLY untraded rounds.
    d1_u1 = env.book.run_round("pro", index_level=900).round
    d1_u2 = env.book.run_round("pro", index_level=None).round
    assert d1_u1 is not None and d1_u2 is not None

    # Day -2 (2 days ago): 3 traded rounds where low < last_price < high (20, 50, 30)
    # and VWAP = (20*1 + 50*1 + 30*2) / 4 = 130 / 4 = 32.5 -> half-up 33.
    d2_t1 = _run_traded_round(env.book, grade="pro", tag="d2-t1", price=20, volume=1, index_level=800)
    d2_t2 = _run_traded_round(env.book, grade="pro", tag="d2-t2", price=50, volume=1, index_level=810)
    d2_t3 = _run_traded_round(env.book, grade="pro", tag="d2-t3", price=30, volume=2, index_level=820)

    # Day -3 (3 days ago): below-half rounding check (10*2 + 11*1) / 3 = 31/3 = 10.333... -> 10.
    d3_t1 = _run_traded_round(env.book, grade="pro", tag="d3-t1", price=10, volume=2, index_level=None)
    d3_t2 = _run_traded_round(env.book, grade="pro", tag="d3-t2", price=11, volume=1, index_level=None)

    # Day -10 (10 days ago): outside days=5, inside days=30.
    d10_t1 = _run_traded_round(env.book, grade="pro", tag="d10-t1", price=77, volume=5, index_level=700)

    # Another grade on today with wildly different price/volume must not affect 'pro'.
    other_t = _run_traded_round(
        env.book, grade="other", tag="other-t1", price=999_999, volume=100, index_level=999_999
    )

    def _check(today_utc: datetime) -> None:
        # Update timestamps in descending day order so a retry across UTC midnight never collides.
        for idx, rnd in enumerate((d0_t1, d0_u1, d0_t2, d0_u2, d0_u3), start=1):
            env.set_timestamps(
                table="auction_clears",
                row_id=rnd.clear_id,
                cleared_at=today_utc + timedelta(minutes=idx),
            )
        env.set_timestamps(
            table="auction_clears",
            row_id=d1_u1.clear_id,
            cleared_at=today_utc - timedelta(seconds=2),
        )
        env.set_timestamps(
            table="auction_clears",
            row_id=d1_u2.clear_id,
            cleared_at=today_utc - timedelta(seconds=1),
        )
        d2_base = today_utc - timedelta(days=2) + timedelta(hours=12)
        for idx, rnd in enumerate((d2_t1, d2_t2, d2_t3)):
            env.set_timestamps(
                table="auction_clears",
                row_id=rnd.clear_id,
                cleared_at=d2_base + timedelta(minutes=idx),
            )
        d3_base = today_utc - timedelta(days=3) + timedelta(hours=12)
        env.set_timestamps(
            table="auction_clears", row_id=d3_t1.clear_id, cleared_at=d3_base
        )
        env.set_timestamps(
            table="auction_clears",
            row_id=d3_t2.clear_id,
            cleared_at=d3_base + timedelta(minutes=1),
        )
        env.set_timestamps(
            table="auction_clears",
            row_id=d10_t1.clear_id,
            cleared_at=today_utc - timedelta(days=10) + timedelta(hours=12),
        )
        env.set_timestamps(
            table="auction_clears",
            row_id=other_t.clear_id,
            cleared_at=today_utc + timedelta(minutes=1),
        )

        expected_30 = (
            TapeDay(
                grade="pro",
                day=today_utc.date(),
                rounds=5,
                rounds_traded=2,
                volume=2,
                vwap=11,
                low=10,
                high=11,
                last_price=11,
                last_index_level=1200,
            ),
            TapeDay(
                grade="pro",
                day=(today_utc - timedelta(days=1)).date(),
                rounds=2,
                rounds_traded=0,
                volume=0,
                vwap=None,
                low=None,
                high=None,
                last_price=None,
                last_index_level=900,
            ),
            TapeDay(
                grade="pro",
                day=(today_utc - timedelta(days=2)).date(),
                rounds=3,
                rounds_traded=3,
                volume=4,
                vwap=33,
                low=20,
                high=50,
                last_price=30,
                last_index_level=820,
            ),
            TapeDay(
                grade="pro",
                day=(today_utc - timedelta(days=3)).date(),
                rounds=2,
                rounds_traded=2,
                volume=3,
                vwap=10,
                low=10,
                high=11,
                last_price=11,
                last_index_level=None,
            ),
            TapeDay(
                grade="pro",
                day=(today_utc - timedelta(days=10)).date(),
                rounds=1,
                rounds_traded=1,
                volume=5,
                vwap=77,
                low=77,
                high=77,
                last_price=77,
                last_index_level=700,
            ),
        )

        got_30 = env.views.daily_summary("pro", days=30)
        assert got_30 == expected_30
        for row in got_30:
            assert type(row.rounds) is int
            assert type(row.rounds_traded) is int
            assert type(row.volume) is int
            if row.vwap is not None:
                assert type(row.vwap) is int

        # Window cutoffs: days=1, days=2, days=5.
        assert env.views.daily_summary("pro", days=1) == expected_30[:1]
        assert env.views.daily_summary("pro", days=2) == expected_30[:2]
        assert env.views.daily_summary("pro", days=5) == expected_30[:4]

        # Unknown grade -> ().
        assert env.views.daily_summary("unknown-grade", days=30) == ()

        # Session timezone invariance (D5): America/Los_Angeles pool gets identical UTC days & times.
        la_pool = env.make_pool(timezone="America/Los_Angeles")
        try:
            la_views = AuctionViews(la_pool)
            assert la_views.daily_summary("pro", days=30) == expected_30
            la_rounds = la_views.list_rounds("pro", limit=20)
            assert la_rounds == env.views.list_rounds("pro", limit=20)
            assert all(r.cleared_at.tzinfo == UTC for r in la_rounds)
            assert la_views.latest_rounds() == env.views.latest_rounds()
            assert la_views.list_grades() == env.views.list_grades()
        finally:
            la_pool.close()

    _run_on_stable_utc_day(env, _check)


def test_seller_daily_utc_boundaries_across_extreme_session_timezones(env: ViewsEnv) -> None:
    """seller_daily computes UTC day boundaries and 'today' independent of session
    TimeZone across Pacific/Pago_Pago (UTC-11) and Pacific/Kiritimati (UTC+14)."""
    env.book.add_grade("pro")
    env.book.place_offer(
        offer_id="tz-offer",
        grade="pro",
        owner="seller-tz",
        provider="prov-tz",
        model="m/tz",
        limit_price=10_000_000,
        max_concurrency=30,
    )
    env.book.resume_offer("tz-offer")

    # The book stamps settlements with now(), so timestamps 91 days in the past or
    # at exact UTC midnights (including tomorrow 00:00 UTC) are placed with set_timestamps.
    specs = (
        ("tomorrow", 5, 5_000, timedelta(days=1)),
        ("today", 1, 1_000, timedelta(0)),
        ("yesterday", 2, 2_000, -timedelta(microseconds=1)),
        ("day92_in", 3, 3_000, -timedelta(days=91)),
        ("day92_out", 4, 4_000, -timedelta(days=91, microseconds=1)),
    )
    settled_rows: list[tuple[str, str, int, Any, timedelta]] = []
    for name, qty, in_toks, offset in specs:
        order_id = f"ord-tz-{name}"
        _place_funded_order(
            env.book,
            order_id=order_id,
            grade="pro",
            owner="buyer-tz",
            limit_price=10_000_000,
            quantity=qty,
        )
        res = env.book.run_round("pro")
        assert len(res.grants) == 1
        gid = res.grants[0].grant_id
        claimed = env.book.claim_grants("gw-tz", limit=1, lease_seconds=60)
        assert [g.grant_id for g in claimed] == [gid]
        settled = env.book.settle_grant(
            gid,
            "gw-tz",
            delivered_quantity=qty,
            input_tokens=in_toks,
            output_tokens=0,
            fee_bps=1500,
        )
        settled_rows.append((name, gid, qty, settled, offset))

    def _check(today_utc: datetime) -> None:
        expected_by_name: dict[str, SellerDay] = {}
        for name, gid, qty, settled, offset in settled_rows:
            ts = today_utc + offset
            env.set_timestamps(
                table="auction_grants", row_id=gid, updated_at=ts
            )
            earned, fee = split_fee(settled.charged_microdollars, 1500)
            expected_by_name[name] = SellerDay(
                day=ts.date(),
                fills=1,
                delivered_requests=qty,
                weighted_tokens=settled.weighted_tokens,
                charged_microdollars=settled.charged_microdollars,
                earned_microdollars=earned,
                fee_microdollars=fee,
            )

        for tz_name in ("Pacific/Pago_Pago", "Pacific/Kiritimati"):
            tz_pool = env.make_pool(timezone=tz_name)
            try:
                tz_views = AuctionViews(tz_pool)
                assert tz_views.seller_daily("seller-tz", days=1) == (expected_by_name["today"],)
                assert tz_views.seller_daily("seller-tz", days=2) == (
                    expected_by_name["today"],
                    expected_by_name["yesterday"],
                )
                assert tz_views.seller_daily("seller-tz", days=MAX_DAILY_DAYS) == (
                    expected_by_name["today"],
                    expected_by_name["yesterday"],
                    expected_by_name["day92_in"],
                )
            finally:
                tz_pool.close()

    _run_on_stable_utc_day(env, _check)


def test_daily_summary_utc_boundaries_across_extreme_session_timezones(env: ViewsEnv) -> None:
    """daily_summary computes UTC day boundaries and 'today' independent of session
    TimeZone across Pacific/Pago_Pago (UTC-11) and Pacific/Kiritimati (UTC+14)."""
    env.book.add_grade("pro")

    # The book stamps rounds with clock_timestamp(), so rounds at exact UTC midnights
    # 91 days ago or tomorrow 00:00 UTC are placed with set_timestamps.
    # Ordered newest-first so a retry across UTC midnight never hits UNIQUE (grade, cleared_at).
    specs = (
        ("tomorrow", 500, 5, timedelta(days=1)),
        ("today", 100, 1, timedelta(0)),
        ("yesterday", 200, 2, -timedelta(microseconds=1)),
        ("day92_in", 300, 3, -timedelta(days=91)),
        ("day92_out", 400, 4, -timedelta(days=91, microseconds=1)),
    )
    rounds: list[tuple[str, int, int, int, timedelta]] = []
    for name, price, volume, offset in specs:
        rnd = _run_traded_round(
            env.book,
            grade="pro",
            tag=f"tz-{name}",
            price=price,
            volume=volume,
            index_level=price * 10,
        )
        rounds.append((name, rnd.clear_id, price, volume, offset))

    def _check(today_utc: datetime) -> None:
        expected_by_name: dict[str, TapeDay] = {}
        for name, clear_id, price, volume, offset in rounds:
            ts = today_utc + offset
            env.set_timestamps(
                table="auction_clears", row_id=clear_id, cleared_at=ts
            )
            expected_by_name[name] = TapeDay(
                grade="pro",
                day=ts.date(),
                rounds=1,
                rounds_traded=1,
                volume=volume,
                vwap=price,
                low=price,
                high=price,
                last_price=price,
                last_index_level=price * 10,
            )

        for tz_name in ("Pacific/Pago_Pago", "Pacific/Kiritimati"):
            tz_pool = env.make_pool(timezone=tz_name)
            try:
                tz_views = AuctionViews(tz_pool)
                assert tz_views.daily_summary("pro", days=1) == (expected_by_name["today"],)
                assert tz_views.daily_summary("pro", days=2) == (
                    expected_by_name["today"],
                    expected_by_name["yesterday"],
                )
                assert tz_views.daily_summary("pro", days=MAX_DAILY_DAYS) == (
                    expected_by_name["today"],
                    expected_by_name["yesterday"],
                    expected_by_name["day92_in"],
                )
            finally:
                tz_pool.close()

    _run_on_stable_utc_day(env, _check)


def _run_large_traded_round(
    book: AuctionBook,
    *,
    grade: str,
    tag: str,
    price: int,
    volume: int,
) -> Any:
    """Run one clearing round in ``grade`` with total ``volume`` (split across
    as many 1_000_000-unit offers and orders as needed) at ``price``, then
    withdraw the offers so later rounds do not match them again."""
    remaining = volume
    chunk_idx = 0
    offer_ids: list[str] = []
    while remaining > 0:
        qty = min(remaining, 1_000_000)
        offer_id = f"off-{tag}-{chunk_idx}"
        order_id = f"ord-{tag}-{chunk_idx}"
        book.place_offer(
            offer_id=offer_id,
            grade=grade,
            owner=f"seller-{tag}-{chunk_idx}",
            provider=f"prov-{tag}-{chunk_idx}",
            model=f"model/{tag}-{chunk_idx}",
            limit_price=price,
            max_concurrency=qty,
        )
        book.resume_offer(offer_id)
        _place_funded_order(
            book,
            order_id=order_id,
            grade=grade,
            owner=f"buyer-{tag}-{chunk_idx}",
            limit_price=price,
            quantity=qty,
            hold_microdollars=1_000,
        )
        offer_ids.append(offer_id)
        remaining -= qty
        chunk_idx += 1

    res = book.run_round(grade)
    assert res.round is not None
    assert res.round.price == price
    assert res.round.volume == volume
    for offer_id in offer_ids:
        book.withdraw_offer(offer_id)
    return res.round


def test_daily_summary_large_vwap_avoids_bigint_overflow_and_float_loss(env: ViewsEnv) -> None:
    """daily_summary computes exact half-up VWAP in numeric arithmetic when
    price * volume exceeds 2**63 and exceeds IEEE-754 double precision."""
    env.book.add_grade("pro")

    # Day 0 (exact half -> rounds UP):
    #   999_999_999_000 * 9_999_999 + 999_994_999_000 * 1 = 9_999_999_989_995_000_000
    #   divided by 10_000_000 = 999_999_998_999.5 -> half-up 999_999_999_000.
    #   (price * volume = 9.999999e18 > 2**63; double precision underestimates sum by 192 -> 999_999_998_999.)
    p_up_hi, v_up_hi = 999_999_999_000, 9_999_999
    p_up_lo, v_up_lo = 999_994_999_000, 1
    assert p_up_hi * v_up_hi > (1 << 63)
    d0_r1 = _run_large_traded_round(
        env.book, grade="pro", tag="big-up-1", price=p_up_hi, volume=v_up_hi
    )
    d0_r2 = _run_large_traded_round(
        env.book, grade="pro", tag="big-up-2", price=p_up_lo, volume=v_up_lo
    )

    # Day -1 (just below half -> rounds DOWN):
    #   999_999_999_900 * 9_999_999 + 999_994_999_899 * 1 = 9_999_999_998_994_999_999
    #   divided by 10_000_000 = 999_999_999_899.4999999 -> rounds down to 999_999_999_899.
    #   (price * volume > 2**63; double precision overestimates sum by 1345 -> 999_999_999_900.)
    p_dn_hi, v_dn_hi = 999_999_999_900, 9_999_999
    p_dn_lo, v_dn_lo = 999_994_999_899, 1
    assert p_dn_hi * v_dn_hi > (1 << 63)
    d1_r1 = _run_large_traded_round(
        env.book, grade="pro", tag="big-dn-1", price=p_dn_hi, volume=v_dn_hi
    )
    d1_r2 = _run_large_traded_round(
        env.book, grade="pro", tag="big-dn-2", price=p_dn_lo, volume=v_dn_lo
    )

    def _check(today_utc: datetime) -> None:
        env.set_timestamps(
            table="auction_clears",
            row_id=d0_r1.clear_id,
            cleared_at=today_utc + timedelta(minutes=1),
        )
        env.set_timestamps(
            table="auction_clears",
            row_id=d0_r2.clear_id,
            cleared_at=today_utc + timedelta(minutes=2),
        )
        env.set_timestamps(
            table="auction_clears",
            row_id=d1_r1.clear_id,
            cleared_at=today_utc - timedelta(hours=12),
        )
        env.set_timestamps(
            table="auction_clears",
            row_id=d1_r2.clear_id,
            cleared_at=today_utc - timedelta(hours=11),
        )

        got = env.views.daily_summary("pro", days=2)
        assert got == (
            TapeDay(
                grade="pro",
                day=today_utc.date(),
                rounds=2,
                rounds_traded=2,
                volume=10_000_000,
                vwap=999_999_999_000,
                low=p_up_lo,
                high=p_up_hi,
                last_price=p_up_lo,
                last_index_level=None,
            ),
            TapeDay(
                grade="pro",
                day=(today_utc - timedelta(days=1)).date(),
                rounds=2,
                rounds_traded=2,
                volume=10_000_000,
                vwap=999_999_999_899,
                low=p_dn_lo,
                high=p_dn_hi,
                last_price=p_dn_lo,
                last_index_level=None,
            ),
        )

    _run_on_stable_utc_day(env, _check)


def test_all_views_return_without_waiting_under_for_update_locks(env: ViewsEnv) -> None:
    """While another connection holds FOR UPDATE locks on the order, offer, grant,
    grade, round, and outbox rows, every view method returns its expected rows
    without waiting on those locks."""
    env.book.add_grade("pro")
    env.book.place_offer(
        offer_id="lk-offer",
        grade="pro",
        owner="seller-1",
        provider="prov-1",
        model="m/1",
        limit_price=10_000_000,
        max_concurrency=5,
        reveal_provider=True,
    )
    env.book.resume_offer("lk-offer")
    _place_funded_order(
        env.book,
        order_id="lk-order",
        grade="pro",
        owner="buyer-1",
        limit_price=10_000_000,
        quantity=3,
    )
    rnd = env.book.run_round("pro", index_level=100_000_000)
    assert rnd.round is not None and len(rnd.grants) == 1
    grant = rnd.grants[0]
    env.book.claim_grants("gw-1", limit=1, lease_seconds=60)
    env.book.settle_grant(
        grant.grant_id, "gw-1", delivered_quantity=3, input_tokens=1_000, output_tokens=200, fee_bps=1000
    )

    # Set a short lock_timeout on the views' sole pooled connection so any row-lock
    # wait fails immediately with LockNotAvailable regardless of machine load.
    views_pool = env.make_pool(max_size=1)
    try:
        views_pool.wait(timeout=HANG)
        with views_pool.connection() as conn, conn.transaction():
            conn.execute("SET lock_timeout = '50ms'")
            assert conn.execute("SHOW lock_timeout").fetchone() == ("50ms",)
        locked_views = AuctionViews(views_pool)

        results: dict[str, Any] = {}
        errors_seen: list[BaseException] = []

        def _run_all_views() -> None:
            try:
                results["list_offers"] = locked_views.list_offers("seller-1")
                results["seller_fills"] = locked_views.seller_fills("seller-1")
                results["seller_daily"] = locked_views.seller_daily("seller-1")
                results["list_orders"] = locked_views.list_orders("buyer-1")
                results["get_order_for"] = locked_views.get_order_for("buyer-1", "lk-order")
                results["get_order_for_batch"] = locked_views.get_order_for_batch(
                    "buyer-1", "batch-lk-order"
                )
                results["order_fills"] = locked_views.order_fills("buyer-1", "lk-order")
                results["list_grades"] = locked_views.list_grades()
                results["latest_rounds"] = locked_views.latest_rounds()
                results["list_rounds"] = locked_views.list_rounds("pro")
                results["daily_summary"] = locked_views.daily_summary("pro")
            except BaseException as exc:  # pragma: no cover
                errors_seen.append(exc)

        lock_conn = env.open_raw_connection(autocommit=False)
        try:
            with lock_conn.transaction():
                lock_conn.execute("SELECT 1 FROM auction_grades WHERE grade = 'pro' FOR UPDATE")
                lock_conn.execute(
                    "SELECT 1 FROM auction_grants WHERE grant_id = %s FOR UPDATE", [grant.grant_id]
                )
                lock_conn.execute("SELECT 1 FROM auction_orders WHERE order_id = 'lk-order' FOR UPDATE")
                lock_conn.execute("SELECT 1 FROM auction_offers WHERE offer_id = 'lk-offer' FOR UPDATE")
                lock_conn.execute(
                    "SELECT 1 FROM auction_clears WHERE clear_id = %s FOR UPDATE", [rnd.round.clear_id]
                )
                lock_conn.execute(
                    "SELECT 1 FROM auction_ledger_outbox WHERE grant_id = %s FOR UPDATE",
                    [grant.grant_id],
                )

                worker = threading.Thread(target=_run_all_views, daemon=True)
                worker.start()
                worker.join(timeout=60.0)
                assert not worker.is_alive(), (
                    "worker running the 11 view calls did not finish within 60 s "
                    "while FOR UPDATE locks were held"
                )

                # Confirm the locking transaction still holds RowShareLock on all six tables.
                held_rows = lock_conn.execute(
                    """
                    SELECT c.relname
                    FROM pg_locks l
                    JOIN pg_class c ON c.oid = l.relation
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE l.pid = pg_backend_pid()
                      AND l.granted
                      AND l.mode = 'RowShareLock'
                      AND c.relkind = 'r'
                      AND n.nspname = current_schema()
                    """
                ).fetchall()
                assert {row[0] for row in held_rows} == {
                    "auction_grades",
                    "auction_grants",
                    "auction_orders",
                    "auction_offers",
                    "auction_clears",
                    "auction_ledger_outbox",
                }
        finally:
            lock_conn.close()
    finally:
        views_pool.close()

    assert errors_seen == []
    assert [o.offer_id for o in results["list_offers"]] == ["lk-offer"]
    assert [f.grant_id for f in results["seller_fills"]] == [grant.grant_id]
    assert len(results["seller_daily"]) == 1 and results["seller_daily"][0].fills == 1
    assert [o.order_id for o in results["list_orders"]] == ["lk-order"]
    assert results["get_order_for"].order_id == "lk-order"
    assert results["get_order_for_batch"].order_id == "lk-order"
    assert [f.grant_id for f in results["order_fills"]] == [grant.grant_id]
    assert [g.grade for g in results["list_grades"]] == ["pro"]
    assert [r.grade for r in results["latest_rounds"]] == ["pro"]
    assert len(results["list_rounds"]) == 1 and results["list_rounds"][0].price == 10_000_000
    assert len(results["daily_summary"]) == 1 and results["daily_summary"][0].rounds == 1


# --- Step 5: EXPLAIN plan verification ---------------------------------------


def _walk_plan_nodes(node: dict[str, Any]) -> Iterator[dict[str, Any]]:
    yield node
    for child in node.get("Plans", ()):
        yield from _walk_plan_nodes(child)


def test_explain_plans_use_indexes_for_every_public_method(env: ViewsEnv) -> None:
    """On tables loaded with many other accounts' and grades' rows, every public
    view method and SQL branch uses bounded index lookups with no Seq Scan on
    large tables, per-grant outbox probes, and index-backed order keyset paging."""
    grades = ("pro", "advanced", "efficient", "frontier")
    for g in grades:
        env.book.add_grade(g)

    # Load 750 background offers, 750 background orders, 750 background grants
    # (600 settled and 150 offered, all created at the time of the run), and 750+ background rounds
    # across other grades BEFORE adding the target account so statistics mirror real history.
    bg_grades = ("advanced", "efficient", "frontier")
    for i in range(250):
        seller = f"seller-bg-{i:03d}"
        buyer = f"buyer-bg-{i:03d}"
        for j, gname in enumerate(bg_grades):
            oid_offer = f"bg-off-{i:03d}-{j}"
            env.book.place_offer(
                offer_id=oid_offer,
                grade=gname,
                owner=seller,
                provider=f"prov-bg-{i:03d}",
                model=f"model/bg-{i:03d}-{j}",
                limit_price=10_000_000,
                max_concurrency=10,
            )
            env.book.resume_offer(oid_offer)
            _place_funded_order(
                env.book,
                order_id=f"bg-ord-{i:03d}-{j}",
                grade=gname,
                owner=buyer,
                limit_price=10_000_000,
                quantity=2,
            )

    # Clear background grades: settle 200 per grade (leave 50 offered so status has real selectivity).
    for gname in bg_grades:
        rnd = env.book.run_round(gname, index_level=100_000_000)
        assert rnd.grants
        claimed = env.book.claim_grants("gw-bg", limit=200, grade=gname, lease_seconds=60)
        for grant in claimed:
            env.book.settle_grant(
                grant.grant_id,
                "gw-bg",
                delivered_quantity=grant.quantity,
                input_tokens=500,
                output_tokens=100,
                fee_bps=1000,
            )

    # Add empty rounds on background grades so auction_clears spans many pages across grades.
    for gname in bg_grades:
        for _ in range(250):
            env.book.run_round(gname, index_level=100_000_000)

    # Now add the target provider and target buyer on 'pro' with > limit grants across dates
    # (including older settled fills and non-settled fills) so planner sees realistic selectivity.
    for idx in range(3):
        env.book.place_offer(
            offer_id=f"target-off-{idx}",
            grade="pro",
            owner="seller-target",
            provider="prov-target",
            model=f"model/target-{idx}",
            limit_price=10_000_000,
            max_concurrency=20,
            reveal_provider=(idx == 0),
        )
        env.book.resume_offer(f"target-off-{idx}")

    target_settled_ids: list[str] = []
    for idx in range(25):
        _place_funded_order(
            env.book,
            order_id=f"target-ord-{idx:02d}",
            grade="pro",
            owner="buyer-target",
            limit_price=10_000_000,
            quantity=3,
        )
        rnd = env.book.run_round("pro", index_level=100_000_000)
        assert rnd.grants
        if idx < 20:
            for g in env.book.claim_grants("gw-target", limit=10, grade="pro", lease_seconds=60):
                env.book.settle_grant(
                    g.grant_id,
                    "gw-target",
                    delivered_quantity=g.quantity,
                    input_tokens=1_000,
                    output_tokens=200,
                    fee_bps=1500,
                )
                target_settled_ids.append(g.grant_id)

    # Age half of target's settled grants past 60 days so seller_daily has real date selectivity.
    old_ts = env.db_utc_today() - timedelta(days=60)
    for gid in target_settled_ids[:10]:
        env.set_timestamps(
            table="auction_grants", row_id=gid, updated_at=old_ts
        )
    recent_target_settled_count = len(target_settled_ids) - 10
    assert recent_target_settled_count == 10

    with env.pool.connection() as conn, conn.transaction():
        conn.execute(
            "ANALYZE auction_grades, auction_offers, auction_orders, "
            "auction_clears, auction_grants, auction_ledger_outbox"
        )

    rec_pool = _ExplainPool(env.pool)
    rec_views = AuctionViews(rec_pool)  # type: ignore[arg-type]

    # Exercise every public method and SQL branch from the shared call table.
    now_utc = datetime.now(UTC) + timedelta(minutes=1)
    page_limit = 10
    cases = _all_view_call_cases(
        seller="seller-target",
        offer_id="target-off-0",
        buyer="buyer-target",
        order_id="target-ord-00",
        batch_id="batch-target-ord-00",
        grade="pro",
        before_ts=now_utc,
        limit=page_limit,
        days=30,
    )
    assert {c.method for c in cases} == _public_view_callables()

    forbidden_seq_scan_tables = {
        "auction_grants",
        "auction_orders",
        "auction_offers",
        "auction_clears",
        "auction_ledger_outbox",
    }

    failures: list[str] = []
    for case in cases:
        rec_pool.reset_trace()
        case.call(rec_views)
        explained = rec_pool.explain_analyze_last()
        text_plans = [text for text, _ in explained]
        plan_roots = [root for _, root in explained]
        full_plan = "\n---\n".join(text_plans)
        print(f"\n=== EXPLAIN (ANALYZE) {case.label} ===\n{full_plan}")

        nodes = [n for root in plan_roots for n in _walk_plan_nodes(root)]

        for node in nodes:
            if (
                node.get("Node Type") == "Seq Scan"
                and node.get("Relation Name") in forbidden_seq_scan_tables
            ):
                failures.append(
                    f"{case.label} fell back to Seq Scan on {node['Relation Name']}:\n{full_plan}"
                )

        if not any(
            re.search(rf"\b{re.escape(idx)}\b", full_plan) for idx in case.expected_indexes
        ):
            failures.append(
                f"{case.label} did not use any expected index {case.expected_indexes}:\n{full_plan}"
            )

        if case.reads_outbox:
            max_grants_needed = (
                recent_target_settled_count if case.method == "seller_daily" else page_limit
            )
            outbox_nodes = [
                n for n in nodes if n.get("Relation Name") == "auction_ledger_outbox"
            ]
            if not outbox_nodes:
                failures.append(f"{case.label} did not scan auction_ledger_outbox:\n{full_plan}")
            for node in outbox_nodes:
                index_cond = str(node.get("Index Cond") or "")
                if not re.search(r"\bgrant_id\s*=\s*[\w.]*grant_id\b", index_cond):
                    failures.append(
                        f"{case.label} outbox scan lacks per-grant Index Cond "
                        f"(Index Cond={index_cond!r}):\n{full_plan}"
                    )
                loops = int(node.get("Actual Loops", 1))
                actual_rows = float(node.get("Actual Rows", 0))
                removed_rows = float(node.get("Rows Removed by Filter", 0))
                rows_read = int(round((actual_rows + removed_rows) * loops))
                if rows_read > max_grants_needed or loops > max_grants_needed:
                    failures.append(
                        f"{case.label} outbox scan read {rows_read} rows across {loops} loops "
                        f"(max allowed {max_grants_needed}):\n{full_plan}"
                    )

        if case.method == "list_orders":
            # Neither the first page nor a later one may sort: the index gives the order.
            for node in nodes:
                if node.get("Node Type") in ("Sort", "Incremental Sort"):
                    failures.append(
                        f"{case.label} sorted ({node.get('Node Type')}):\n{full_plan}"
                    )
        if case.method == "list_orders" and case.has_cursor:
            order_nodes = [n for n in nodes if n.get("Relation Name") == "auction_orders"]
            if not order_nodes:
                failures.append(f"{case.label} did not scan auction_orders:\n{full_plan}")
            for node in order_nodes:
                index_cond = str(node.get("Index Cond") or "")
                filter_cond = str(node.get("Filter") or "")
                if not re.search(
                    r"ROW\(\s*created_at\s*,\s*order_id\s*\)\s*<", index_cond
                ):
                    failures.append(
                        f"{case.label} did not push full row comparison into Index Cond "
                        f"(Index Cond={index_cond!r}):\n{full_plan}"
                    )
                if "created_at" in filter_cond or "order_id" in filter_cond:
                    failures.append(
                        f"{case.label} kept created_at/order_id in Filter "
                        f"(Filter={filter_cond!r}):\n{full_plan}"
                    )
        if case.method == "seller_fills":
            # No page of a provider's fills may sort: the index gives the order.
            for node in nodes:
                if node.get("Node Type") in ("Sort", "Incremental Sort"):
                    failures.append(
                        f"{case.label} sorted ({node.get('Node Type')}):\n{full_plan}"
                    )
        if case.method in ("seller_daily", "daily_summary"):
            # The day window is a range on the index, not a filter over all history.
            column = "updated_at" if case.method == "seller_daily" else "cleared_at"
            range_nodes = [n for n in nodes if n.get("Index Name") in case.expected_indexes]
            if not range_nodes:
                failures.append(f"{case.label} has no scan of {case.expected_indexes}:\n{full_plan}")
            for node in range_nodes:
                index_cond = str(node.get("Index Cond") or "")
                if f"{column} >= " not in index_cond or f"{column} < " not in index_cond:
                    failures.append(
                        f"{case.label} did not push the day window into Index Cond "
                        f"(Index Cond={index_cond!r}):\n{full_plan}"
                    )
        if case.method == "seller_fills" and case.has_cursor:
            # A later page seeks to the cursor: the whole row comparison belongs
            # in the Index Cond. In a Filter, every earlier fill is read first.
            grant_nodes = [n for n in nodes if n.get("Relation Name") == "auction_grants"]
            if not grant_nodes:
                failures.append(f"{case.label} did not scan auction_grants:\n{full_plan}")
            for node in grant_nodes:
                index_cond = str(node.get("Index Cond") or "")
                filter_cond = str(node.get("Filter") or "")
                if not re.search(
                    r"ROW\(\s*created_at\s*,\s*grant_id\s*\)\s*<", index_cond
                ):
                    failures.append(
                        f"{case.label} did not push full row comparison into Index Cond "
                        f"(Index Cond={index_cond!r}):\n{full_plan}"
                    )
                if "created_at" in filter_cond or "grant_id" in filter_cond:
                    failures.append(
                        f"{case.label} kept created_at/grant_id in Filter "
                        f"(Filter={filter_cond!r}):\n{full_plan}"
                    )

    assert not failures, "\n\n".join(failures)


# --- The open-orders list and its partial index ------------------------------

_OPEN_LIST_LITERAL = re.compile(r"status IN \(([^)]*)\)")


def _seed_order_rows(
    env: ViewsEnv,
    *,
    grade: str,
    owner: str,
    finished: int,
    open_ages_minutes: tuple[float, ...],
    other_owners: int = 0,
) -> set[str]:
    """Insert ``finished`` ended orders for ``owner``, one a minute going back,
    and one open order (pending_new, new, partially_filled in turn) at each
    age in ``open_ages_minutes``, so the open ones sit among the history.
    ``other_owners`` owners get five orders each, one of them open. Rows are
    written directly: a buyer with thousands of orders through the book's
    calls would take minutes. Returns the open orders' ids."""
    with env.pool.connection() as conn, conn.transaction():
        conn.execute(
            """
            INSERT INTO auction_orders (order_id, grade, owner, batch_id, status, limit_price,
                deadline, quantity, open_quantity, done_quantity, hold_microdollars, created_at)
            SELECT 'hist-' || g, %s, %s, 'batch-hist-' || g, pick.s, 1000,
                   now() - g * interval '1 minute' + interval '1 day', 2, 0,
                   CASE WHEN pick.s = 'filled' THEN 2 ELSE 0 END, 1000,
                   now() - g * interval '1 minute'
            FROM generate_series(1, %s) AS g,
                 LATERAL (SELECT (ARRAY['filled', 'canceled', 'expired', 'rejected'])[1 + mod(g, 4)]
                          AS s) AS pick
            """,
            [grade, owner, finished],
        )
        open_ids: set[str] = set()
        kinds = (("pending_new", 2, 2, 0), ("new", 2, 2, 0), ("partially_filled", 3, 1, 2))
        for index, age in enumerate(open_ages_minutes):
            status, quantity, open_quantity, granted = kinds[index % len(kinds)]
            order_id = f"open-{index}"
            conn.execute(
                """
                INSERT INTO auction_orders (order_id, grade, owner, batch_id, status, limit_price,
                    deadline, quantity, open_quantity, granted_quantity, hold_microdollars,
                    created_at)
                VALUES (%s, %s, %s, %s, %s, 1000, now() + interval '1 day', %s, %s, %s, 1000,
                        now() - %s * interval '1 minute')
                """,
                [order_id, grade, owner, f"batch-{order_id}", status, quantity, open_quantity,
                 granted, age],
            )
            open_ids.add(order_id)
        if other_owners:
            conn.execute(
                """
                INSERT INTO auction_orders (order_id, grade, owner, batch_id, status, limit_price,
                    deadline, quantity, open_quantity, hold_microdollars, created_at)
                SELECT 'other-' || g, %s, 'other-owner-' || mod(g, %s), 'batch-other-' || g,
                       CASE WHEN g <= %s THEN 'new' ELSE 'canceled' END, 1000,
                       now() + interval '1 day', 2,
                       CASE WHEN g <= %s THEN 2 ELSE 0 END, 1000,
                       now() - g * interval '1 second'
                FROM generate_series(1, %s) AS g
                """,
                [grade, other_owners, other_owners, other_owners, other_owners * 5],
            )
        conn.execute("ANALYZE auction_orders")
    return open_ids


def _order_scan_nodes(plan_root: dict[str, Any]) -> list[dict[str, Any]]:
    return [n for n in _walk_plan_nodes(plan_root) if n.get("Relation Name") == "auction_orders"]


def _generic_plan(env: ViewsEnv, query: str, params: Any) -> str:
    """The plan PostgreSQL keeps for a prepared statement once it stops
    planning per call: psycopg prepares a statement after a few runs on one
    connection, and the server may then reuse a plan made without the
    values. The recorded statement is prepared under its own name and
    explained with plan_cache_mode = force_generic_plan (PostgreSQL 12 and
    later; EXPLAIN (GENERIC_PLAN) would need 16). It is done on a
    connection of its own, closed at the end, which drops the statement
    however the explain ends; psycopg prepares nothing on it, so no rollback
    of psycopg's deallocates statements under it."""
    numbered = iter(range(1, query.count("%s") + 1))
    prepared = re.sub(r"%s", lambda _match: f"${next(numbered)}", query)
    values = sql.SQL(", ").join(sql.Literal(value) for value in params)
    with env.open_raw_connection(autocommit=True) as conn:
        conn.prepare_threshold = None
        conn.execute(f"PREPARE open_list_plan_check AS {prepared}")
        with conn.transaction():
            conn.execute("SET LOCAL plan_cache_mode = force_generic_plan")
            rows = conn.execute(
                sql.SQL("EXPLAIN EXECUTE open_list_plan_check({})").format(values)
            ).fetchall()
    return "\n".join(row[0] for row in rows)


def test_open_orders_list_reads_only_open_orders_with_every_plan(env: ViewsEnv) -> None:
    """A buyer with thousands of ended orders and three open ones: the open
    list reads the three through auction_orders_open_by_owner, on the first
    page and on a later one, planned with the values or without them. The
    unfiltered list keeps auction_orders_by_owner. A bound array of statuses
    would lose the index in the plan made without values, and the list would
    read the whole history to fill a page."""
    env.book.add_grade("pro")
    open_ids = _seed_order_rows(
        env,
        grade="pro",
        owner="buyer-long-history",
        finished=4000,
        open_ages_minutes=(900.5, 2100.5, 3300.5),
        other_owners=200,
    )
    rec_pool = _ExplainPool(env.pool)
    rec_views = AuctionViews(rec_pool)  # type: ignore[arg-type]
    later = (datetime.now(UTC) - timedelta(minutes=1500), "zzz")

    calls: list[tuple[str, Callable[[], tuple[Order, ...]], str, int]] = [
        (
            "open, first page",
            lambda: rec_views.list_orders("buyer-long-history", limit=20, status=OPEN_ORDER_STATUSES),
            "auction_orders_open_by_owner",
            3,
        ),
        (
            "open, later page",
            lambda: rec_views.list_orders(
                "buyer-long-history", limit=20, before=later, status=OPEN_ORDER_STATUSES
            ),
            "auction_orders_open_by_owner",
            2,
        ),
        (
            "all, first page",
            lambda: rec_views.list_orders("buyer-long-history", limit=20),
            "auction_orders_by_owner",
            20,
        ),
    ]
    for label, call, index_name, expected_rows in calls:
        rec_pool.reset_trace()
        rows = call()
        assert len(rows) == expected_rows, label
        if index_name == "auction_orders_open_by_owner":
            assert {row.order_id for row in rows} <= open_ids, label
        assert len(rec_pool.recorded) == 1, label
        query, params = rec_pool.recorded[0]

        generic = _generic_plan(env, query, params)
        assert re.search(rf"\b{index_name}\b", generic), f"{label}, generic plan:\n{generic}"
        assert "Sort" not in generic, f"{label}, generic plan:\n{generic}"

        [(text_plan, plan_root)] = rec_pool.explain_analyze_last()
        nodes = _order_scan_nodes(plan_root)
        assert [n.get("Index Name") for n in nodes] == [index_name], f"{label}:\n{text_plan}"
        read = sum(
            (float(n.get("Actual Rows", 0)) + float(n.get("Rows Removed by Filter", 0)))
            * int(n.get("Actual Loops", 1))
            for n in nodes
        )
        assert read <= expected_rows, f"{label} read {read} rows:\n{text_plan}"


def test_open_orders_list_answers_as_a_filter_of_the_full_list(env: ViewsEnv) -> None:
    """Paged two at a time, the open list returns exactly the open orders of
    the full list, in the same order, with no repeat and no gap, and none of
    another owner's."""
    env.book.add_grade("pro")
    open_ids = _seed_order_rows(
        env,
        grade="pro",
        owner="buyer-mixed",
        finished=40,
        open_ages_minutes=(0.5, 3.5, 3.75, 17.5, 39.5, 41.5, 70.0),
        other_owners=10,
    )
    full: list[Order] = []
    cursor: tuple[datetime, str] | None = None
    while True:
        page = env.views.list_orders("buyer-mixed", limit=7, before=cursor)
        full.extend(page)
        if len(page) < 7:
            break
        cursor = (page[-1].created_at, page[-1].order_id)
    assert len(full) == 40 + len(open_ids)

    open_pages: list[Order] = []
    cursor = None
    while True:
        page = env.views.list_orders("buyer-mixed", limit=2, before=cursor, status=OPEN_ORDER_STATUSES)
        open_pages.extend(page)
        if len(page) < 2:
            break
        cursor = (page[-1].created_at, page[-1].order_id)

    expected = [order for order in full if order.state.status in OPEN_ORDER_STATUSES]
    assert [order.order_id for order in open_pages] == [order.order_id for order in expected]
    assert {order.order_id for order in open_pages} == open_ids
    assert all(order.owner == "buyer-mixed" for order in open_pages)


def test_the_open_list_the_open_index_and_the_lifecycle_name_one_set(env: ViewsEnv) -> None:
    """The open list writes its statuses into the query; the index is partial
    on a written list too; lifecycle.OPEN_ORDER_STATUSES is the rule. If any of
    the three changes alone, the list either stops using the index or shows
    the wrong orders."""
    env.book.add_grade("pro")
    rec_pool = _ExplainPool(env.pool)
    rec_views = AuctionViews(rec_pool)  # type: ignore[arg-type]
    rec_views.list_orders("buyer", limit=5, status=OPEN_ORDER_STATUSES)
    rec_views.list_orders(
        "buyer", limit=5, before=(datetime.now(UTC), "zzz"), status=set(OPEN_ORDER_STATUSES)
    )
    assert len(rec_pool.recorded) == 2

    rule = {status.value for status in OPEN_ORDER_STATUSES}
    for query, _params in rec_pool.recorded:
        [listed] = _OPEN_LIST_LITERAL.findall(query)
        assert {item.strip().strip("'") for item in listed.split(",")} == rule

    with env.pool.connection() as conn, conn.transaction():
        row = conn.execute(
            "SELECT pg_get_expr(i.indpred, i.indrelid) FROM pg_index i "
            "JOIN pg_class c ON c.oid = i.indexrelid "
            "WHERE c.relname = 'auction_orders_open_by_owner' "
            "AND c.relnamespace = current_schema()::regnamespace"
        ).fetchone()
    assert row is not None
    assert set(re.findall(r"'([a-z_]+)'::text", row[0])) == rule


# --- Step 6: Additional behavioral and boundary coverage ---------------------


def test_fills_after_offer_withdrawn_remain_visible_with_current_reveal_provider(
    env: ViewsEnv,
) -> None:
    """Withdrawing an offer keeps its existing fills visible to both buyer and
    seller, preserves the model, and still evaluates reveal_provider live."""
    env.book.add_grade("pro")
    env.book.place_offer(
        offer_id="off-wd-reveal",
        grade="pro",
        owner="seller-1",
        provider="prov-visible",
        model="model/wd-a",
        limit_price=10_000_000,
        max_concurrency=2,
        reveal_provider=True,
    )
    env.book.resume_offer("off-wd-reveal")
    env.book.place_offer(
        offer_id="off-wd-hidden",
        grade="pro",
        owner="seller-1",
        provider="prov-hidden",
        model="model/wd-b",
        limit_price=10_000_000,
        max_concurrency=2,
        reveal_provider=False,
    )
    env.book.resume_offer("off-wd-hidden")

    _place_funded_order(
        env.book,
        order_id="ord-wd",
        grade="pro",
        owner="buyer-1",
        limit_price=10_000_000,
        quantity=4,
    )
    rnd = env.book.run_round("pro")
    assert len(rnd.grants) == 2
    claimed = env.book.claim_grants("gw-wd", limit=2, lease_seconds=60)
    assert len(claimed) == 2
    for g in claimed:
        env.book.settle_grant(
            g.grant_id,
            "gw-wd",
            delivered_quantity=g.quantity,
            input_tokens=1_000,
            output_tokens=200,
            fee_bps=1000,
        )

    w1 = env.book.withdraw_offer("off-wd-reveal")
    w2 = env.book.withdraw_offer("off-wd-hidden")
    assert w1.status is OfferStatus.WITHDRAWN
    assert w2.status is OfferStatus.WITHDRAWN

    buyer_fills = env.views.order_fills("buyer-1", "ord-wd")
    assert len(buyer_fills) == 2
    assert {(f.model, f.provider) for f in buyer_fills} == {
        ("model/wd-a", "prov-visible"),
        ("model/wd-b", None),
    }

    seller_all = env.views.seller_fills("seller-1", limit=10)
    assert len(seller_all) == 2
    assert {(f.offer_id, f.model) for f in seller_all} == {
        ("off-wd-reveal", "model/wd-a"),
        ("off-wd-hidden", "model/wd-b"),
    }
    seller_one = env.views.seller_fills("seller-1", offer_id="off-wd-reveal")
    assert len(seller_one) == 1 and seller_one[0].model == "model/wd-a"

    # AuctionBook has no setter to toggle reveal_provider on a withdrawn offer, so flip
    # the flag directly to verify order_fills evaluates reveal_provider at read time.
    with env.pool.connection() as conn, conn.transaction():
        conn.execute(
            "UPDATE auction_offers SET reveal_provider = NOT reveal_provider "
            "WHERE offer_id IN ('off-wd-reveal', 'off-wd-hidden')"
        )
    flipped = env.views.order_fills("buyer-1", "ord-wd")
    assert {(f.model, f.provider) for f in flipped} == {
        ("model/wd-a", None),
        ("model/wd-b", "prov-hidden"),
    }


def test_foreign_row_before_cursor_scopes_to_caller_and_matches_synthetic_cursor(
    env: ViewsEnv,
) -> None:
    """Passing a before cursor built from another account's row to list_orders
    or seller_fills returns only the caller's own rows, matching a cursor with
    those same values that names no row."""
    env.book.add_grade("pro")
    t1 = datetime(2026, 6, 1, 10, 0, 0, tzinfo=UTC)
    t2 = datetime(2026, 6, 1, 11, 0, 0, tzinfo=UTC)
    t3 = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)

    # Buyer 1 places four NEW orders spanning t1, t2 (two ties), and t3.
    for oid, ts in (("ord-hi", t3), ("ord-z", t2), ("ord-a", t2), ("ord-lo", t1)):
        _place_funded_order(
            env.book, order_id=oid, grade="pro", owner="buyer-1", limit_price=10_000_000, quantity=1
        )
        env.set_timestamps(table="auction_orders", row_id=oid, created_at=ts)

    # Before buyer-2 creates "ord-m", cursor (t2, "ord-m") names no row at all.
    cursor_no_row = (t2, "ord-m")
    expected_unfiltered = env.views.list_orders("buyer-1", limit=10, before=cursor_no_row)
    expected_filtered = env.views.list_orders(
        "buyer-1", limit=10, status=OrderStatus.NEW, before=cursor_no_row
    )
    assert [o.order_id for o in expected_unfiltered] == ["ord-a", "ord-lo"]
    assert [o.order_id for o in expected_filtered] == ["ord-a", "ord-lo"]

    # Now buyer-2 creates "ord-m" at t2 and "ord-b2-lo" at t1.
    _place_funded_order(
        env.book, order_id="ord-m", grade="pro", owner="buyer-2", limit_price=10_000_000, quantity=1
    )
    env.set_timestamps(table="auction_orders", row_id="ord-m", created_at=t2)
    _place_funded_order(
        env.book,
        order_id="ord-b2-lo",
        grade="pro",
        owner="buyer-2",
        limit_price=10_000_000,
        quantity=1,
    )
    env.set_timestamps(table="auction_orders", row_id="ord-b2-lo", created_at=t1)
    foreign_order = env.book.get_order("ord-m")
    assert foreign_order is not None and foreign_order.owner == "buyer-2"
    foreign_order_cursor = (foreign_order.created_at, foreign_order.order_id)
    assert foreign_order_cursor == cursor_no_row

    got_unfiltered = env.views.list_orders("buyer-1", limit=10, before=foreign_order_cursor)
    got_filtered = env.views.list_orders(
        "buyer-1", limit=10, status=OrderStatus.NEW, before=foreign_order_cursor
    )
    assert got_unfiltered == expected_unfiltered
    assert got_filtered == expected_filtered
    assert all(o.owner == "buyer-1" for o in got_unfiltered)

    # Now test seller_fills with a foreign grant cursor across two sellers.
    env.book.place_offer(
        offer_id="cur-s1-off",
        grade="pro",
        owner="seller-1",
        provider="prov-1",
        model="m/cur-1",
        limit_price=10_000_000,
        max_concurrency=10,
    )
    env.book.place_offer(
        offer_id="cur-s2-off",
        grade="pro",
        owner="seller-2",
        provider="prov-2",
        model="m/cur-2",
        limit_price=10_000_000,
        max_concurrency=10,
    )
    # Clear seller-1's 3 grants (one each at t3, t2, t1).
    env.book.resume_offer("cur-s1-off")
    for idx in range(3):
        _place_funded_order(
            env.book,
            order_id=f"cur-s1-ord-{idx}",
            grade="pro",
            owner="buyer-1",
            limit_price=10_000_000,
            quantity=1,
        )
    r_s1 = env.book.run_round("pro")
    s1_grants = [g for g in r_s1.grants if g.seller == "seller-1"]
    assert len(s1_grants) == 3
    env.book.pause_offer("cur-s1-off")

    # Clear seller-2's 2 grants (one at t2 as foreign cursor anchor, one at t1).
    env.book.resume_offer("cur-s2-off")
    for idx in range(2):
        _place_funded_order(
            env.book,
            order_id=f"cur-s2-ord-{idx}",
            grade="pro",
            owner="buyer-1",
            limit_price=10_000_000,
            quantity=1,
        )
    r_s2 = env.book.run_round("pro")
    s2_grants = [g for g in r_s2.grants if g.seller == "seller-2"]
    assert len(s2_grants) == 2

    s1_sorted = sorted(s1_grants, key=lambda g: g.grant_id)
    env.set_timestamps(table="auction_grants", row_id=s1_sorted[0].grant_id, created_at=t1)
    env.set_timestamps(table="auction_grants", row_id=s1_sorted[1].grant_id, created_at=t2)
    for g in s1_sorted[2:]:
        env.set_timestamps(table="auction_grants", row_id=g.grant_id, created_at=t3)

    anchor_s2 = s2_grants[0]
    older_s2 = s2_grants[1]
    env.set_timestamps(table="auction_grants", row_id=anchor_s2.grant_id, created_at=t2)
    env.set_timestamps(table="auction_grants", row_id=older_s2.grant_id, created_at=t1)

    foreign_fill_cursor = (t2, anchor_s2.grant_id)
    # Appending "0" to anchor_s2's equal-length grant_id names no row while preserving
    # the exact strict ordering against every distinct equal-length grant_id of seller-1.
    synthetic_fill_cursor = (t2, f"{anchor_s2.grant_id}0")

    all_s1 = env.views.seller_fills("seller-1", limit=50)
    expected_s1 = tuple(f for f in all_s1 if (f.created_at, f.grant_id) < foreign_fill_cursor)
    assert len(expected_s1) >= 1

    got_s1 = env.views.seller_fills("seller-1", limit=50, before=foreign_fill_cursor)
    got_s1_synthetic = env.views.seller_fills("seller-1", limit=50, before=synthetic_fill_cursor)
    assert got_s1 == expected_s1
    assert got_s1 == got_s1_synthetic
    assert {f.grant_id for f in got_s1}.isdisjoint({g.grant_id for g in s2_grants})

    got_s1_offer = env.views.seller_fills(
        "seller-1", limit=50, offer_id="cur-s1-off", before=foreign_fill_cursor
    )
    got_s1_offer_synthetic = env.views.seller_fills(
        "seller-1", limit=50, offer_id="cur-s1-off", before=synthetic_fill_cursor
    )
    assert got_s1_offer == expected_s1
    assert got_s1_offer == got_s1_offer_synthetic


def test_no_provider_or_public_result_type_carries_api_key_hash() -> None:
    """No provider-side, buyer-fill, or public result dataclass has an api_key_hash field."""
    for cls in (Offer, SellerFill, SellerDay, BuyerFill, TapeGrade, TapeRound, TapeDay):
        field_names = {f.name for f in dataclasses.fields(cls)}
        assert "api_key_hash" not in field_names
        assert all("api_key" not in name and "key_hash" not in name for name in field_names)


def test_api_key_hash_scoping_across_two_buyers(env: ViewsEnv) -> None:
    """Two buyers with different non-empty api_key_hash values each see only
    their own hash across every order reader; foreign ids and cursors never leak it."""
    env.book.add_grade("pro")
    t1 = datetime(2026, 6, 1, 10, 0, 0, tzinfo=UTC)
    t2 = datetime(2026, 6, 1, 11, 0, 0, tzinfo=UTC)

    b1_hash = "sha256-buyer-1-key"
    b2_hash = "sha256-buyer-2-key"

    b1_o1 = env.book.place_order(
        order_id="kh-b1-1",
        grade="pro",
        owner="buyer-1",
        batch_id="batch-kh-b1-1",
        limit_price=10_000_000,
        quantity=1,
        hold_microdollars=1_000,
        lifetime_seconds=600,
        api_key_hash=b1_hash,
    )
    env.book.place_order(
        order_id="kh-b1-2",
        grade="pro",
        owner="buyer-1",
        batch_id="batch-kh-b1-2",
        limit_price=10_000_000,
        quantity=1,
        hold_microdollars=1_000,
        lifetime_seconds=600,
        api_key_hash=b1_hash,
    )
    b1_o2 = env.book.record_hold_result("kh-b1-2")

    b2_o1 = env.book.place_order(
        order_id="kh-b2-1",
        grade="pro",
        owner="buyer-2",
        batch_id="batch-kh-b2-1",
        limit_price=10_000_000,
        quantity=1,
        hold_microdollars=1_000,
        lifetime_seconds=600,
        api_key_hash=b2_hash,
    )
    env.book.place_order(
        order_id="kh-b2-2",
        grade="pro",
        owner="buyer-2",
        batch_id="batch-kh-b2-2",
        limit_price=10_000_000,
        quantity=1,
        hold_microdollars=1_000,
        lifetime_seconds=600,
        api_key_hash=b2_hash,
    )
    b2_o2 = env.book.record_hold_result("kh-b2-2")

    env.set_timestamps(table="auction_orders", row_id="kh-b1-1", created_at=t1)
    env.set_timestamps(table="auction_orders", row_id="kh-b1-2", created_at=t2)
    env.set_timestamps(table="auction_orders", row_id="kh-b2-1", created_at=t1)
    env.set_timestamps(table="auction_orders", row_id="kh-b2-2", created_at=t2)

    for owner, expected_hash, own_pending, own_new, other_pending, other_new in (
        ("buyer-1", b1_hash, b1_o1, b1_o2, b2_o1, b2_o2),
        ("buyer-2", b2_hash, b2_o1, b2_o2, b1_o1, b1_o2),
    ):
        assert env.views.get_order_for(owner, own_pending.order_id).api_key_hash == expected_hash
        assert env.views.get_order_for(owner, own_new.order_id).api_key_hash == expected_hash
        assert (
            env.views.get_order_for_batch(owner, own_pending.batch_id).api_key_hash == expected_hash
        )
        assert env.views.get_order_for_batch(owner, own_new.batch_id).api_key_hash == expected_hash

        all_own = env.views.list_orders(owner)
        assert {o.order_id for o in all_own} == {own_pending.order_id, own_new.order_id}
        assert all(o.api_key_hash == expected_hash for o in all_own)

        by_status = env.views.list_orders(owner, status=OrderStatus.NEW)
        assert [o.order_id for o in by_status] == [own_new.order_id]
        assert by_status[0].api_key_hash == expected_hash

        # Foreign order_id and batch_id raise NotFoundError (never showing the other buyer's hash).
        with pytest.raises(NotFoundError):
            env.views.get_order_for(owner, other_new.order_id)
        with pytest.raises(NotFoundError):
            env.views.get_order_for_batch(owner, other_new.batch_id)

        # Foreign cursor returns only the caller's own orders with the caller's hash.
        after_foreign_cursor = env.views.list_orders(
            owner, before=(t2, other_new.order_id)
        )
        assert all(o.owner == owner and o.api_key_hash == expected_hash for o in after_foreign_cursor)
        assert {o.order_id for o in after_foreign_cursor}.isdisjoint(
            {other_pending.order_id, other_new.order_id}
        )
        assert after_foreign_cursor
        after_foreign_status_cursor = env.views.list_orders(
            owner, status=OrderStatus.PENDING_NEW, before=(t2, other_new.order_id)
        )
        assert [o.order_id for o in after_foreign_status_cursor] == [own_pending.order_id]
        assert after_foreign_status_cursor[0].api_key_hash == expected_hash


def test_upper_bound_arguments_are_accepted(env: ViewsEnv) -> None:
    """Every public method accepts identifiers of exactly MAX_IDENTIFIER_BYTES
    UTF-8 bytes and every limit, days, after_sequence, and statement_timeout_ms
    at its documented upper bound."""
    max_id = "é" * 127 + "a"
    assert len(max_id.encode("utf-8")) == MAX_IDENTIFIER_BYTES
    max_bigint = (1 << 63) - 1

    max_views = AuctionViews(env.pool, statement_timeout_ms=MAX_STATEMENT_TIMEOUT_MS)

    assert max_views.list_offers(max_id, limit=MAX_OFFERS_LIMIT, after_sequence=max_bigint) == ()
    assert (
        max_views.seller_fills(
            max_id,
            limit=MAX_FILLS_LIMIT,
            before=(_AWARE_TS, max_id),
            offer_id=max_id,
        )
        == ()
    )
    assert max_views.seller_daily(max_id, days=MAX_DAILY_DAYS) == ()
    assert (
        max_views.list_orders(
            max_id,
            limit=MAX_ORDERS_LIMIT,
            before=(_AWARE_TS, max_id),
            status=OrderStatus.NEW,
        )
        == ()
    )
    with pytest.raises(NotFoundError):
        max_views.get_order_for(max_id, max_id)
    with pytest.raises(NotFoundError):
        max_views.get_order_for_batch(max_id, max_id)
    with pytest.raises(NotFoundError):
        max_views.order_fills(max_id, max_id)
    assert max_views.list_grades() == ()
    assert max_views.latest_rounds() == ()
    assert max_views.list_rounds(max_id, limit=MAX_ROUNDS_LIMIT, before=_AWARE_TS) == ()
    assert max_views.daily_summary(max_id, days=MAX_DAILY_DAYS) == ()


def test_read_tx_repeatable_read_hides_concurrent_committed_write(env: ViewsEnv) -> None:
    """A write committed on another connection between two reads inside
    _read_tx(repeatable_read=True) is not visible to the second read."""
    env.book.add_grade("initial")

    with env.views._read_tx(repeatable_read=True) as conn:
        first = conn.execute("SELECT grade FROM auction_grades ORDER BY grade").fetchall()
        assert first == [("initial",)]

        writer = env.open_raw_connection(autocommit=False)
        try:
            with writer.transaction():
                writer.execute("INSERT INTO auction_grades (grade) VALUES ('concurrent')")
        finally:
            writer.close()

        second = conn.execute("SELECT grade FROM auction_grades ORDER BY grade").fetchall()
        assert second == [("initial",)]

    assert [g.grade for g in env.views.list_grades()] == ["concurrent", "initial"]


def test_list_offers_pegged_paused_for_errors_and_reordered_after_limit_change(
    env: ViewsEnv,
) -> None:
    """list_offers returns pegged offers (limit_bps with limit_price=None),
    preserves paused_for='errors', and reflects the new sequence order after
    change_offer_limit."""
    env.book.add_grade("pro")

    f1 = env.book.place_offer(
        offer_id="lo-fixed",
        grade="pro",
        owner="seller-1",
        provider="prov-1",
        model="m/fixed",
        limit_price=10_000_000,
        max_concurrency=5,
    )
    f1 = env.book.resume_offer(f1.offer_id)

    f2 = env.book.place_offer(
        offer_id="lo-pegged",
        grade="pro",
        owner="seller-1",
        provider="prov-1",
        model="m/pegged",
        limit_bps=4_000,
        max_concurrency=8,
    )
    f2 = env.book.resume_offer(f2.offer_id)
    f2 = env.book.pause_offer(f2.offer_id, paused_for=OFFER_PAUSED_FOR_ERRORS)

    f3 = env.book.place_offer(
        offer_id="lo-third",
        grade="pro",
        owner="seller-1",
        provider="prov-1",
        model="m/third",
        limit_price=15_000_000,
        max_concurrency=3,
    )

    before_change = env.views.list_offers("seller-1")
    assert before_change == (f1, f2, f3)
    assert [o.offer_id for o in before_change] == ["lo-fixed", "lo-pegged", "lo-third"]
    assert before_change[1].limit_price is None
    assert before_change[1].limit_bps == 4_000
    assert before_change[1].status is OfferStatus.PAUSED
    assert before_change[1].paused_for == OFFER_PAUSED_FOR_ERRORS

    # Changing lo-fixed's limit assigns a higher sequence, moving it to the end.
    f1_moved = env.book.change_offer_limit("lo-fixed", limit_bps=3_500)
    assert f1_moved.sequence > f3.sequence > f2.sequence

    after_change = env.views.list_offers("seller-1")
    assert after_change == (f2, f3, f1_moved)
    assert [o.offer_id for o in after_change] == ["lo-pegged", "lo-third", "lo-fixed"]
    assert after_change[2].limit_price is None
    assert after_change[2].limit_bps == 3_500
    assert env.views.list_offers("seller-1", after_sequence=f2.sequence) == (f3, f1_moved)

    # Resuming clears paused_for in list_offers.
    f2_resumed = env.book.resume_offer("lo-pegged")
    resumed_list = env.views.list_offers("seller-1")
    assert resumed_list[0] == f2_resumed
    assert resumed_list[0].status is OfferStatus.LIVE
    assert resumed_list[0].paused_for == ""
