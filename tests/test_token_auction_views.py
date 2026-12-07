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
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import psycopg
import pytest
from psycopg import errors
from psycopg_pool import ConnectionPool

import trusted_router.token_auction.views as views_mod
from trusted_router.token_auction.book import (
    MAX_IDENTIFIER_BYTES,
    AuctionBook,
    AuctionError,
    NotFoundError,
    Offer,
    Order,
    RuleError,
)
from trusted_router.token_auction.lifecycle import (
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
)

# --- Pure (no-database) tests ------------------------------------------------


def test_view_timeout_inherits_from_auction_error() -> None:
    assert issubclass(ViewTimeout, AuctionError)
    assert issubclass(ViewTimeout, Exception)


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
        "list_rounds",
        "daily_summary",
    }
    for name in public_methods:
        doc = inspect.getdoc(getattr(AuctionViews, name)) or ""
        assert doc, f"{name} is missing a docstring"
        assert "never" in doc.lower(), f"{name} docstring must state what it never returns"

    source = inspect.getsource(views_mod)
    assert "FOR UPDATE" not in source.split('"""', 2)[-1]
    assert "FOR SHARE" not in source.split('"""', 2)[-1]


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
    ) -> ConnectionPool[Any]:
        opts = f"-c search_path={self.schema}"
        if timezone is not None:
            opts += f" -c TimeZone={timezone}"
        return ConnectionPool(
            conninfo=self.dsn,
            kwargs={"options": opts},
            min_size=1,
            max_size=max_size,
            open=True,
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
        id_column: str,
        row_id: str | int,
        created_at: datetime | None = None,
        updated_at: datetime | None = None,
        cleared_at: datetime | None = None,
    ) -> None:
        """Adjust timestamps on an existing row for boundary and tie-break tests.

        Temporarily disables the final-grant immutability trigger only when
        shifting timestamps on a settled or lapsed grant row.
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


# --- Step 1: Transaction helper tests (read-only, timeout, repeatable read) --


def test_read_tx_refuses_writes(env: ViewsEnv) -> None:
    """Every view transaction is READ ONLY: any write is refused by PostgreSQL."""
    with pytest.raises(errors.ReadOnlySqlTransaction), env.views._read_tx() as conn:
        conn.execute("INSERT INTO auction_grades (grade) VALUES ('sneaky')")

    assert env.book.get_grade("sneaky") is None


def test_read_tx_enforces_statement_timeout_and_leaves_pool_usable(env: ViewsEnv) -> None:
    """A slow query raises ViewTimeout and returns a clean, reusable connection."""
    short_views = AuctionViews(env.pool, statement_timeout_ms=50)
    with pytest.raises(ViewTimeout), short_views._read_tx() as conn:
        conn.execute("SELECT pg_sleep(1)")

    # The pool remains usable and the local statement_timeout did not leak.
    with env.pool.connection() as conn, conn.transaction():
        row = conn.execute("SHOW statement_timeout").fetchone()
        assert row == ("0",)
    with short_views._read_tx() as conn:
        row = conn.execute("SELECT 1").fetchone()
        assert row == (1,)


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

    # Round 2 on 'pro' after settling/freeing capacity later; first let's claim and act on r1 grants.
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
        id_column="grant_id",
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

    # Cursor paging: set deliberate created_at ties across 5 seller-1 fills and page 2, 2, 1.
    five = sorted(all_s1_fills, key=lambda f: f.grant_id)[:5]
    tie_newer = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    tie_older = datetime(2026, 6, 1, 11, 0, 0, tzinfo=UTC)
    for f in five[:3]:
        env.set_timestamps(
            table="auction_grants", id_column="grant_id", row_id=f.grant_id, created_at=tie_newer
        )
    for f in five[3:]:
        env.set_timestamps(
            table="auction_grants", id_column="grant_id", row_id=f.grant_id, created_at=tie_older
        )
    # Any remaining seller-1 fills (if > 5) get an even older timestamp so we can assert exact order.
    extra = [f for f in all_s1_fills if f.grant_id not in {x.grant_id for x in five}]
    for idx, f in enumerate(extra):
        env.set_timestamps(
            table="auction_grants",
            id_column="grant_id",
            row_id=f.grant_id,
            created_at=tie_older - timedelta(minutes=idx + 1),
        )

    # Put seller-2's fills at tie_older so cursor paging of seller-1 would leak them if seller filter broke.
    for f in all_s2_fills:
        env.set_timestamps(
            table="auction_grants", id_column="grant_id", row_id=f.grant_id, created_at=tie_older
        )

    expected_order = sorted(
        env.views.seller_fills("seller-1", limit=50),
        key=lambda f: (f.created_at, f.grant_id),
        reverse=True,
    )
    assert len(expected_order) >= 5
    # Verify ties on created_at are broken by grant_id descending.
    assert expected_order[0].created_at == expected_order[1].created_at == expected_order[2].created_at
    assert expected_order[0].grant_id > expected_order[1].grant_id > expected_order[2].grant_id

    # Walk 3 pages of size 2 (last page short when total is odd, or keep walking until empty).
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
    assert pages >= 3
    assert paged == expected_order
    # Verify last page is short when total is odd (5 fills on 's1-low' + 'pro').
    if len(expected_order) % 2 == 1:
        assert len(env.views.seller_fills("seller-1", limit=2, before=(expected_order[-2].created_at, expected_order[-2].grant_id))) == 1

    # Also test cursor paging combined with offer_id filter (3 fills on 's1-low' with identical timestamp).
    for f in low_fills:
        env.set_timestamps(
            table="auction_grants", id_column="grant_id", row_id=f.grant_id, created_at=tie_newer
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
        max_concurrency=20,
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

    # Create 5 settled grants for seller-1, 1 offered, 1 claimed, 1 lapsed, and 1 settled for seller-2.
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
    g_yest = _make_grant("ord-y1", "buyer-1", 4)
    g_old_in = _make_grant("ord-old-in", "buyer-2", 1)
    g_old_out = _make_grant("ord-old-out", "buyer-1", 1)
    g_claimed = _make_grant("ord-claimed", "buyer-1", 1)
    g_lapsed = _make_grant("ord-lapsed", "buyer-2", 1)
    g_offered = _make_grant("ord-offered", "buyer-1", 1)

    # Claim the first 6 (g_today_1..g_claimed) and leave g_lapsed/g_offered for lapse/offered.
    claimed_batch = env.book.claim_grants("gw-1", limit=6, lease_seconds=60)
    assert len(claimed_batch) == 6

    env.book.settle_grant(
        g_today_1, "gw-1", delivered_quantity=3, input_tokens=2_000, output_tokens=500, fee_bps=1200
    )
    env.book.settle_grant(
        g_today_2, "gw-1", delivered_quantity=2, input_tokens=1_000, output_tokens=200, fee_bps=1200
    )
    env.book.settle_grant(
        g_yest, "gw-1", delivered_quantity=4, input_tokens=3_000, output_tokens=600, fee_bps=1500
    )
    env.book.settle_grant(
        g_old_in, "gw-1", delivered_quantity=1, input_tokens=500, output_tokens=100, fee_bps=1000
    )
    env.book.settle_grant(
        g_old_out, "gw-1", delivered_quantity=1, input_tokens=400, output_tokens=100, fee_bps=1000
    )

    # Lapse g_lapsed by canceling its order and aging it so it closes without reopening.
    env.book.cancel_order("ord-lapsed")
    env.set_timestamps(
        table="auction_grants",
        id_column="grant_id",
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
    # Claim g_s2 (g_offered is still offered on s1-offer, so claim 2 and leave g_offered claimed -> wait,
    # claim_grants claims oldest first! Let's keep g_offered offered by making g_s2 older before claiming).
    env.set_timestamps(
        table="auction_grants",
        id_column="grant_id",
        row_id=g_s2,
        created_at=datetime.now(UTC) - timedelta(minutes=10),
    )
    claimed_s2 = env.book.claim_grants("gw-2", limit=1, lease_seconds=60)
    assert [g.grant_id for g in claimed_s2] == [g_s2]
    env.book.settle_grant(
        g_s2, "gw-2", delivered_quantity=5, input_tokens=5_000, output_tokens=1_000, fee_bps=2500
    )

    today_utc = env.db_utc_today()
    # Settle timestamps:
    # - g_today_1: 00:00:01 UTC today (still YESTERDAY in America/Los_Angeles!)
    # - g_today_2: 00:30:00 UTC today (still YESTERDAY in America/Los_Angeles!)
    # - g_yest:    23:59:59 UTC yesterday (1 second before UTC midnight)
    # - g_old_in:  4 days ago at 12:00 UTC
    # - g_old_out: 10 days ago at 12:00 UTC (outside days=5)
    env.set_timestamps(
        table="auction_grants",
        id_column="grant_id",
        row_id=g_today_1,
        updated_at=today_utc + timedelta(seconds=1),
    )
    env.set_timestamps(
        table="auction_grants",
        id_column="grant_id",
        row_id=g_today_2,
        updated_at=today_utc + timedelta(minutes=30),
    )
    env.set_timestamps(
        table="auction_grants",
        id_column="grant_id",
        row_id=g_yest,
        updated_at=today_utc - timedelta(seconds=1),
    )
    env.set_timestamps(
        table="auction_grants",
        id_column="grant_id",
        row_id=g_old_in,
        updated_at=today_utc - timedelta(days=4) + timedelta(hours=12),
    )
    env.set_timestamps(
        table="auction_grants",
        id_column="grant_id",
        row_id=g_old_out,
        updated_at=today_utc - timedelta(days=10) + timedelta(hours=12),
    )
    # Put non-settled grants' updated_at on today so dropping status='settled' would distort today!
    for non_settled in (g_claimed, g_lapsed, g_offered):
        env.set_timestamps(
            table="auction_grants",
            id_column="grant_id",
            row_id=non_settled,
            updated_at=today_utc + timedelta(hours=2),
        )
    env.set_timestamps(
        table="auction_grants",
        id_column="grant_id",
        row_id=g_s2,
        updated_at=today_utc + timedelta(seconds=5),
    )

    # Compare seller_daily against sum of settled seller_fills per UTC day.
    settled_s1 = [f for f in env.views.seller_fills("seller-1", limit=50) if f.status is GrantStatus.SETTLED]
    assert len(settled_s1) == 5

    daily_30 = env.views.seller_daily("seller-1", days=30)
    assert [d.day for d in daily_30] == [
        today_utc.date(),
        (today_utc - timedelta(days=1)).date(),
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
        assert row.earned_microdollars != row.fee_microdollars
        assert type(row.weighted_tokens) is int
        assert type(row.charged_microdollars) is int
        assert type(row.earned_microdollars) is int
        assert type(row.fee_microdollars) is int

    # Window edge cases: days=1 -> today only; days=2 -> today + yesterday; days=5 -> excludes 10d ago.
    assert [d.day for d in env.views.seller_daily("seller-1", days=1)] == [today_utc.date()]
    assert [d.day for d in env.views.seller_daily("seller-1", days=2)] == [
        today_utc.date(),
        (today_utc - timedelta(days=1)).date(),
    ]
    assert [d.day for d in env.views.seller_daily("seller-1", days=5)] == [
        today_utc.date(),
        (today_utc - timedelta(days=1)).date(),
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

    # Buyer 1 creates 5 orders covering pending_new, new, canceled, rejected, filled.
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

    # Buyer 2 places orders in the same statuses.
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
        env.set_timestamps(table="auction_orders", id_column="order_id", row_id=oid, created_at=t_hi)
    for oid in ("b1-ord-b", "b1-ord-d", "b2-ord-1"):
        env.set_timestamps(table="auction_orders", id_column="order_id", row_id=oid, created_at=t_lo)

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
        env.set_timestamps(table="auction_grants", id_column="grant_id", row_id=g.grant_id, created_at=t1)
    env.set_timestamps(
        table="auction_grants", id_column="grant_id", row_id=b1_r2_grants[0].grant_id, created_at=t2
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
    then settles the resulting grant so capacity returns for subsequent rounds."""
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
            id_column="clear_id",
            row_id=rnd.clear_id,
            cleared_at=base + timedelta(minutes=idx),
        )
    env.set_timestamps(
        table="auction_clears",
        id_column="clear_id",
        row_id=r_a1.clear_id,
        cleared_at=base + timedelta(minutes=1),
    )
    env.set_timestamps(
        table="auction_clears",
        id_column="clear_id",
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

    today_utc = env.db_utc_today()

    # Day 0 (today, 00:01..00:05 UTC -> STILL YESTERDAY in America/Los_Angeles!):
    # 2 traded rounds (price=10 vol=1, price=11 vol=1 -> exact 21/2 = 10.5 -> half-up 11)
    # + 3 untraded rounds, with last_index_level on an untraded round after the last trade.
    d0_t1 = _run_traded_round(env.book, grade="pro", tag="d0-t1", price=10, volume=1, index_level=1000)
    d0_u1 = env.book.run_round("pro", index_level=1100).round
    d0_t2 = _run_traded_round(env.book, grade="pro", tag="d0-t2", price=11, volume=1, index_level=None)
    d0_u2 = env.book.run_round("pro", index_level=1200).round
    d0_u3 = env.book.run_round("pro", index_level=None).round
    assert d0_u1 is not None and d0_u2 is not None and d0_u3 is not None

    for idx, rnd in enumerate((d0_t1, d0_u1, d0_t2, d0_u2, d0_u3), start=1):
        env.set_timestamps(
            table="auction_clears",
            id_column="clear_id",
            row_id=rnd.clear_id,
            cleared_at=today_utc + timedelta(minutes=idx),
        )

    # Day -1 (yesterday, 23:59:58..23:59:59 UTC): ONLY untraded rounds.
    d1_u1 = env.book.run_round("pro", index_level=900).round
    d1_u2 = env.book.run_round("pro", index_level=None).round
    assert d1_u1 is not None and d1_u2 is not None
    env.set_timestamps(
        table="auction_clears",
        id_column="clear_id",
        row_id=d1_u1.clear_id,
        cleared_at=today_utc - timedelta(seconds=2),
    )
    env.set_timestamps(
        table="auction_clears",
        id_column="clear_id",
        row_id=d1_u2.clear_id,
        cleared_at=today_utc - timedelta(seconds=1),
    )

    # Day -2 (2 days ago): 3 traded rounds where low < last_price < high (20, 50, 30)
    # and VWAP = (20*1 + 50*1 + 30*2) / 4 = 130 / 4 = 32.5 -> half-up 33.
    d2_t1 = _run_traded_round(env.book, grade="pro", tag="d2-t1", price=20, volume=1, index_level=800)
    d2_t2 = _run_traded_round(env.book, grade="pro", tag="d2-t2", price=50, volume=1, index_level=810)
    d2_t3 = _run_traded_round(env.book, grade="pro", tag="d2-t3", price=30, volume=2, index_level=820)
    d2_base = today_utc - timedelta(days=2) + timedelta(hours=12)
    for idx, rnd in enumerate((d2_t1, d2_t2, d2_t3)):
        env.set_timestamps(
            table="auction_clears",
            id_column="clear_id",
            row_id=rnd.clear_id,
            cleared_at=d2_base + timedelta(minutes=idx),
        )

    # Day -3 (3 days ago): below-half rounding check (10*2 + 11*1) / 3 = 31/3 = 10.333... -> 10.
    d3_t1 = _run_traded_round(env.book, grade="pro", tag="d3-t1", price=10, volume=2, index_level=None)
    d3_t2 = _run_traded_round(env.book, grade="pro", tag="d3-t2", price=11, volume=1, index_level=None)
    d3_base = today_utc - timedelta(days=3) + timedelta(hours=12)
    env.set_timestamps(
        table="auction_clears", id_column="clear_id", row_id=d3_t1.clear_id, cleared_at=d3_base
    )
    env.set_timestamps(
        table="auction_clears",
        id_column="clear_id",
        row_id=d3_t2.clear_id,
        cleared_at=d3_base + timedelta(minutes=1),
    )

    # Day -10 (10 days ago): outside days=5, inside days=30.
    d10_t1 = _run_traded_round(env.book, grade="pro", tag="d10-t1", price=77, volume=5, index_level=700)
    env.set_timestamps(
        table="auction_clears",
        id_column="clear_id",
        row_id=d10_t1.clear_id,
        cleared_at=today_utc - timedelta(days=10) + timedelta(hours=12),
    )

    # Another grade on today with wildly different price/volume must not affect 'pro'.
    other_t = _run_traded_round(
        env.book, grade="other", tag="other-t1", price=999_999, volume=100, index_level=999_999
    )
    env.set_timestamps(
        table="auction_clears",
        id_column="clear_id",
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


def test_all_views_return_without_waiting_under_for_update_locks(env: ViewsEnv) -> None:
    """While another connection holds FOR UPDATE locks on the order, offer, grant,
    grade, round, and outbox rows, every view method completes without waiting."""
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

    errors_seen: list[BaseException] = []

    def _run_all_views() -> None:
        try:
            assert len(env.views.list_offers("seller-1")) == 1
            assert len(env.views.seller_fills("seller-1")) == 1
            assert len(env.views.seller_daily("seller-1")) == 1
            assert len(env.views.list_orders("buyer-1")) == 1
            assert env.views.get_order_for("buyer-1", "lk-order").order_id == "lk-order"
            assert env.views.get_order_for_batch("buyer-1", "batch-lk-order").order_id == "lk-order"
            assert len(env.views.order_fills("buyer-1", "lk-order")) == 1
            assert len(env.views.list_grades()) == 1
            assert len(env.views.latest_rounds()) == 1
            assert len(env.views.list_rounds("pro")) == 1
            assert len(env.views.daily_summary("pro")) == 1
        except BaseException as exc:  # pragma: no cover
            errors_seen.append(exc)

    lock_conn = env.open_raw_connection(autocommit=False)
    try:
        with lock_conn.transaction():
            lock_conn.execute("SELECT 1 FROM auction_grades WHERE grade = 'pro' FOR UPDATE")
            lock_conn.execute("SELECT 1 FROM auction_grants WHERE grant_id = %s FOR UPDATE", [grant.grant_id])
            lock_conn.execute("SELECT 1 FROM auction_orders WHERE order_id = 'lk-order' FOR UPDATE")
            lock_conn.execute("SELECT 1 FROM auction_offers WHERE offer_id = 'lk-offer' FOR UPDATE")
            lock_conn.execute(
                "SELECT 1 FROM auction_clears WHERE clear_id = %s FOR UPDATE", [rnd.round.clear_id]
            )
            lock_conn.execute(
                "SELECT 1 FROM auction_ledger_outbox WHERE grant_id = %s FOR UPDATE", [grant.grant_id]
            )

            worker = threading.Thread(target=_run_all_views, daemon=True)
            worker.start()
            worker.join(timeout=5.0)
            assert not worker.is_alive(), "a view method blocked waiting on FOR UPDATE locks"
    finally:
        lock_conn.close()

    assert errors_seen == []


# --- Step 5: EXPLAIN plan verification ---------------------------------------


class _ExplainConn:
    """Connection wrapper that records SQL queries and parameters executed by views."""

    def __init__(self, conn: psycopg.Connection[Any], recorded: list[tuple[str, Any]]) -> None:
        self._conn = conn
        self._recorded = recorded

    def transaction(self) -> Any:
        return self._conn.transaction()

    def execute(self, query: Any, params: Any = None) -> Any:
        if isinstance(query, str):
            stripped = query.lstrip()
            if stripped.startswith("SELECT") and "set_config(" not in stripped:
                self._recorded.append((query, params))
        return self._conn.execute(query, params)


class _ExplainPool:
    """Pool wrapper that captures every view SELECT query and explains it."""

    def __init__(self, pool: ConnectionPool[Any]) -> None:
        self._pool = pool
        self.recorded: list[tuple[str, Any]] = []

    @contextmanager
    def connection(self) -> Iterator[_ExplainConn]:
        with self._pool.connection() as conn:
            yield _ExplainConn(conn, self.recorded)

    def explain_last(self) -> list[str]:
        assert self.recorded, "no SELECT statement was recorded"
        plans: list[str] = []
        with self._pool.connection() as conn, conn.transaction():
            conn.execute("SET TRANSACTION READ ONLY")
            for query, params in self.recorded:
                rows = conn.execute(f"EXPLAIN {query}", params).fetchall()
                plans.append("\n".join(row[0] for row in rows))
        self.recorded.clear()
        return plans


def test_explain_plans_use_indexes_for_every_public_method(env: ViewsEnv) -> None:
    """On tables loaded with many other accounts' and grades' rows, every public
    view method answers from an index with no Seq Scan on auction_grants,
    auction_orders, auction_offers, auction_clears, or auction_ledger_outbox."""
    grades = ("pro", "advanced", "efficient", "frontier")
    for g in grades:
        env.book.add_grade(g)

    # Load 750 background offers, 750 background orders, 750 background grants
    # (mix of settled across dates and offered/unsettled), and 750+ background rounds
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
            table="auction_grants", id_column="grant_id", row_id=gid, updated_at=old_ts
        )

    with env.pool.connection() as conn, conn.transaction():
        conn.execute(
            "ANALYZE auction_grades, auction_offers, auction_orders, "
            "auction_clears, auction_grants, auction_ledger_outbox"
        )

    rec_pool = _ExplainPool(env.pool)
    rec_views = AuctionViews(rec_pool)  # type: ignore[arg-type]

    # Exercise every public method (including cursor/filter variants) and inspect EXPLAIN plans.
    now_utc = datetime.now(UTC) + timedelta(minutes=1)
    cases: list[tuple[str, Callable[[], object], str]] = [
        ("list_offers", lambda: rec_views.list_offers("seller-target", limit=20, after_sequence=0), "auction_offers_by_owner"),
        ("seller_fills", lambda: rec_views.seller_fills("seller-target", limit=10, before=(now_utc, "zzz")), "auction_grants_by_seller"),
        ("seller_fills(offer_id)", lambda: rec_views.seller_fills("seller-target", limit=10, before=(now_utc, "zzz"), offer_id="target-off-0"), "auction_grants_by_seller_offer"),
        ("seller_daily", lambda: rec_views.seller_daily("seller-target", days=30), "auction_grants_by_seller_settled"),
        ("list_orders", lambda: rec_views.list_orders("buyer-target", limit=10, before=(now_utc, "zzz")), "auction_orders_by_owner"),
        ("list_orders(status)", lambda: rec_views.list_orders("buyer-target", limit=10, before=(now_utc, "zzz"), status=OrderStatus.FILLED), "auction_orders_by_owner"),
        ("get_order_for", lambda: rec_views.get_order_for("buyer-target", "target-ord-00"), "auction_orders_grade_and_owner"),
        ("get_order_for_batch", lambda: rec_views.get_order_for_batch("buyer-target", "batch-target-ord-00"), "auction_orders_one_per_batch"),
        ("order_fills", lambda: rec_views.order_fills("buyer-target", "target-ord-00"), "auction_grants_by_order"),
        ("list_grades", lambda: rec_views.list_grades(), "auction_grades"),
        ("latest_rounds", lambda: rec_views.latest_rounds(), "auction_clears_one_per_round"),
        ("list_rounds", lambda: rec_views.list_rounds("pro", limit=10, before=now_utc), "auction_clears_one_per_round"),
        ("daily_summary", lambda: rec_views.daily_summary("pro", days=30), "auction_clears_one_per_round"),
    ]

    forbidden_seq_scans = (
        "Seq Scan on auction_grants",
        "Seq Scan on auction_orders",
        "Seq Scan on auction_offers",
        "Seq Scan on auction_clears",
        "Seq Scan on auction_ledger_outbox",
    )

    failures: list[str] = []
    for label, fn, expected_index in cases:
        fn()
        plans = rec_pool.explain_last()
        full_plan = "\n---\n".join(plans)
        print(f"\n=== EXPLAIN {label} ===\n{full_plan}")
        for forbidden in forbidden_seq_scans:
            if forbidden in full_plan:
                failures.append(f"{label} fell back to {forbidden}:\n{full_plan}")
        if not re.search(rf"\b{re.escape(expected_index)}\b", full_plan):
            failures.append(f"{label} did not use expected index {expected_index}:\n{full_plan}")
    assert not failures, "\n\n".join(failures)




