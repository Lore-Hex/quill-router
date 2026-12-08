"""Tests for the Pool provider-portal read views (``token_auction/portal_views.py``).

Pure validator and contract tests run without a database. Database tests run
when ``TR_CONFORMANCE_POSTGRES_DSN`` is set and skip otherwise, following
``test_token_auction_views.py`` (one scratch schema per test, dropped on exit).
"""

from __future__ import annotations

import inspect
import os
import re
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

import psycopg
import pytest
from psycopg import errors
from psycopg_pool import ConnectionPool

import trusted_router.token_auction.portal_views as portal_views_mod
from trusted_router.token_auction.book import (
    MAX_IDENTIFIER_BYTES,
    AuctionBook,
    Offer,
    RuleError,
)
from trusted_router.token_auction.lifecycle import GrantStatus, OfferStatus
from trusted_router.token_auction.portal_views import PortalViews
from trusted_router.token_auction.pricing import split_fee, usage_cost_microdollars, weighted_tokens
from trusted_router.token_auction.views import (
    MAX_DAILY_DAYS,
    MAX_FILLS_LIMIT,
    MAX_OFFERS_LIMIT,
    AuctionViews,
    SellerDay,
    SellerFill,
    ViewTimeout,
)


class _UnusedPool:
    """Pool double that fails if any validator test tries to acquire a connection."""

    def connection(self) -> Any:
        raise AssertionError("validator should fail before acquiring a database connection")


# --- Pure (no-database) tests ------------------------------------------------


def test_portal_views_subclasses_auction_views_and_takes_no_row_locks() -> None:
    assert issubclass(PortalViews, AuctionViews)
    source = inspect.getsource(portal_views_mod)
    assert not re.search(r"\bFOR\s+(NO\s+KEY\s+)?(UPDATE|SHARE)\b", source, re.IGNORECASE)
    assert "now()" not in source
    for method_name in ("offers_for_provider", "provider_fills", "provider_daily"):
        method_source = inspect.getsource(getattr(PortalViews, method_name))
        assert "self._read_tx(" in method_source


def test_offers_for_provider_validators() -> None:
    views = PortalViews(_UnusedPool())  # type: ignore[arg-type]

    for bad_provider in ("", "bad\x00id", "p" * (MAX_IDENTIFIER_BYTES + 1), 123, None):
        with pytest.raises(RuleError):
            views.offers_for_provider(bad_provider)  # type: ignore[arg-type]

    for bad_limit in (0, -1, MAX_OFFERS_LIMIT + 1, True, 1.5, "10"):
        with pytest.raises(RuleError):
            views.offers_for_provider("chutes", limit=bad_limit)  # type: ignore[arg-type]


def test_provider_fills_validators() -> None:
    views = PortalViews(_UnusedPool())  # type: ignore[arg-type]

    for bad_id in ("", "bad\x00id", "x" * (MAX_IDENTIFIER_BYTES + 1), 42, None):
        with pytest.raises(RuleError):
            views.provider_fills(bad_id, "chutes")  # type: ignore[arg-type]
        with pytest.raises(RuleError):
            views.provider_fills("seller-1", bad_id)  # type: ignore[arg-type]

    for bad_limit in (0, -5, MAX_FILLS_LIMIT + 1, True, 2.0):
        with pytest.raises(RuleError):
            views.provider_fills("seller-1", "chutes", limit=bad_limit)  # type: ignore[arg-type]

    naive = datetime(2026, 12, 6, 12, 0, 0)
    aware = datetime(2026, 12, 6, 12, 0, 0, tzinfo=UTC)
    for bad_before in (
        (naive, "g1"),
        (aware, ""),
        (aware, "bad\x00id"),
        (aware,),
        "not-a-tuple",
    ):
        with pytest.raises(RuleError):
            views.provider_fills("seller-1", "chutes", before=bad_before)  # type: ignore[arg-type]

    valid_today = date(2026, 12, 7)

    for bad_days in (0, -1, MAX_DAILY_DAYS + 1, True, 7.0, "30"):
        with pytest.raises(RuleError):
            views.provider_fills(
                "seller-1",
                "chutes",
                days=bad_days,  # type: ignore[arg-type]
                today=valid_today,
            )

    # days and today must be passed together (both or neither).
    with pytest.raises(RuleError):
        views.provider_fills("seller-1", "chutes", days=7)
    with pytest.raises(RuleError):
        views.provider_fills("seller-1", "chutes", today=valid_today)

    class _DateSubclass(date):
        pass

    for bad_today in (
        datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC),
        datetime(2026, 12, 7, 12, 0, 0),
        _DateSubclass(2026, 12, 7),
        "2026-12-07",
        123,
    ):
        with pytest.raises(RuleError):
            views.provider_fills(
                "seller-1",
                "chutes",
                days=7,
                today=bad_today,  # type: ignore[arg-type]
            )


def test_provider_daily_validators() -> None:
    views = PortalViews(_UnusedPool())  # type: ignore[arg-type]
    valid_today = date(2026, 12, 7)

    for bad_id in ("", "bad\x00id", "x" * (MAX_IDENTIFIER_BYTES + 1), 42, None):
        with pytest.raises(RuleError):
            views.provider_daily(bad_id, "chutes", today=valid_today)  # type: ignore[arg-type]
        with pytest.raises(RuleError):
            views.provider_daily("seller-1", bad_id, today=valid_today)  # type: ignore[arg-type]

    for bad_days in (0, -1, MAX_DAILY_DAYS + 1, True, 7.0, "30"):
        with pytest.raises(RuleError):
            views.provider_daily("seller-1", "chutes", days=bad_days, today=valid_today)  # type: ignore[arg-type]

    with pytest.raises(TypeError):
        views.provider_daily("seller-1", "chutes", days=7)  # type: ignore[call-arg]

    class _DateSubclass(date):
        pass

    for bad_today in (
        None,
        datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC),
        datetime(2026, 12, 7, 12, 0, 0),
        _DateSubclass(2026, 12, 7),
        "2026-12-07",
        123,
    ):
        with pytest.raises(RuleError):
            views.provider_daily("seller-1", "chutes", days=7, today=bad_today)  # type: ignore[arg-type]


# --- PostgreSQL fixtures & live tests ----------------------------------------


@pytest.fixture(scope="module")
def pg_dsn() -> str:
    dsn = os.environ.get("TR_CONFORMANCE_POSTGRES_DSN")
    if not dsn:
        pytest.skip("set TR_CONFORMANCE_POSTGRES_DSN to run PostgreSQL portal view tests")
    return dsn


@pytest.fixture(scope="module")
def admin_conn(pg_dsn: str) -> Iterator[psycopg.Connection[Any]]:
    conn = psycopg.connect(pg_dsn, autocommit=True)
    try:
        yield conn
    finally:
        conn.close()


@dataclass
class PortalViewsEnv:
    book: AuctionBook
    views: PortalViews
    pool: ConnectionPool[Any]
    admin: psycopg.Connection[Any]
    dsn: str
    schema: str

    def db_now(self) -> datetime:
        with self.pool.connection() as conn:
            row = conn.execute("SELECT now()").fetchone()
            assert row is not None
            ts: datetime = row[0]
            return ts.astimezone(UTC)

    def set_grant_timestamps(
        self,
        grant_id: str,
        *,
        created_at: datetime | None = None,
        updated_at: datetime | None = None,
    ) -> None:
        with self.pool.connection() as conn, conn.transaction():
            conn.execute(
                "ALTER TABLE auction_grants DISABLE TRIGGER auction_grants_final_rows_do_not_change"
            )
            try:
                conn.execute(
                    """
                    UPDATE auction_grants
                    SET created_at = COALESCE(%s, created_at),
                        updated_at = COALESCE(%s, updated_at)
                    WHERE grant_id = %s
                    """,
                    [created_at, updated_at, grant_id],
                )
            finally:
                conn.execute(
                    "ALTER TABLE auction_grants ENABLE TRIGGER auction_grants_final_rows_do_not_change"
                )


@pytest.fixture()
def env(pg_dsn: str, admin_conn: psycopg.Connection[Any]) -> Iterator[PortalViewsEnv]:
    schema = f"auction_portal_views_test_{uuid.uuid4().hex}"
    admin_conn.execute(f'CREATE SCHEMA "{schema}"')
    pool = ConnectionPool(
        conninfo=pg_dsn,
        kwargs={"options": f"-c search_path={schema}"},
        min_size=1,
        max_size=4,
        open=True,
    )
    book = AuctionBook(pool)
    views = PortalViews(pool)
    try:
        book.apply_schema()
        yield PortalViewsEnv(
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


def _place_funded_order(
    book: AuctionBook,
    *,
    order_id: str,
    grade: str,
    owner: str,
    limit_price: int,
    quantity: int,
    hold_microdollars: int = 10_000_000,
) -> None:
    book.place_order(
        order_id=order_id,
        grade=grade,
        owner=owner,
        batch_id=f"batch-{order_id}",
        limit_price=limit_price,
        quantity=quantity,
        hold_microdollars=hold_microdollars,
        lifetime_seconds=3600,
    )
    book.record_hold_result(order_id)


def test_offers_for_provider_filters_orders_limits_and_uses_partial_index(
    env: PortalViewsEnv,
) -> None:
    env.book.add_grade("advanced")
    env.book.add_grade("professional")

    # Provider A across two owners and all 4 statuses.
    o_live = env.book.place_offer(
        offer_id="a-live",
        grade="professional",
        owner="seller-1",
        provider="prov-a",
        model="m/z",
        limit_price=10_000_000,
        max_concurrency=10,
        reveal_provider=True,
    )
    o_live = env.book.resume_offer(o_live.offer_id)

    o_paused = env.book.place_offer(
        offer_id="a-paused",
        grade="advanced",
        owner="seller-2",
        provider="prov-a",
        model="m/a",
        limit_bps=8_500,
        max_concurrency=8,
    )

    o_susp = env.book.place_offer(
        offer_id="a-susp",
        grade="professional",
        owner="seller-1",
        provider="prov-a",
        model="m/a",
        limit_price=12_000_000,
        max_concurrency=5,
    )
    o_susp = env.book.suspend_offer(o_susp.offer_id)

    o_wd = env.book.place_offer(
        offer_id="a-withdrawn",
        grade="advanced",
        owner="seller-1",
        provider="prov-a",
        model="m/b",
        limit_price=11_000_000,
        max_concurrency=4,
    )
    env.book.withdraw_offer(o_wd.offer_id)

    # Provider B should never appear for Provider A.
    env.book.place_offer(
        offer_id="b-live",
        grade="advanced",
        owner="seller-1",
        provider="prov-b",
        model="m/a",
        limit_price=10_000_000,
        max_concurrency=10,
    )
    env.book.resume_offer("b-live")

    got = env.views.offers_for_provider("prov-a")
    assert got == (o_paused, o_susp, o_live)
    assert all(isinstance(item, Offer) for item in got)
    assert all(item.status is not OfferStatus.WITHDRAWN for item in got)
    assert env.views.offers_for_provider("prov-a", limit=2) == (o_paused, o_susp)
    assert env.views.offers_for_provider("prov-unknown") == ()

    # Verify PostgreSQL uses the partial unique index auction_offers_one_per_model.
    with env.pool.connection() as conn, conn.transaction():
        conn.execute("SET LOCAL enable_seqscan = off")
        plan = conn.execute(
            """
            EXPLAIN (COSTS OFF)
            SELECT offer_id, grade, owner, provider, model, status, paused_for,
                   limit_price, limit_bps, max_concurrency, in_flight, reveal_provider,
                   sequence, created_at, updated_at
            FROM auction_offers
            WHERE provider = %s
              AND status <> 'withdrawn'
            ORDER BY model, grade
            LIMIT %s
            """,
            ["prov-a", 200],
        ).fetchall()
    plan_text = "\n".join(row[0] for row in plan)
    assert "auction_offers_one_per_model" in plan_text, plan_text


def test_provider_fills_scopes_by_seller_and_provider_and_paginates(
    env: PortalViewsEnv,
) -> None:
    env.book.add_grade("pro")

    # One seller owns offers on BOTH prov-a and prov-b; another seller also owns an offer on prov-a.
    env.book.place_offer(
        offer_id="s1-a",
        grade="pro",
        owner="seller-1",
        provider="prov-a",
        model="m/a",
        limit_price=10_000_000,
        max_concurrency=10,
    )
    env.book.resume_offer("s1-a")

    env.book.place_offer(
        offer_id="s1-b",
        grade="pro",
        owner="seller-1",
        provider="prov-b",
        model="m/b",
        limit_price=12_000_000,
        max_concurrency=10,
    )
    env.book.resume_offer("s1-b")

    env.book.place_offer(
        offer_id="s2-a",
        grade="pro",
        owner="seller-2",
        provider="prov-a",
        model="m/a-other",
        limit_price=15_000_000,
        max_concurrency=10,
    )
    env.book.resume_offer("s2-a")

    # Round 1 fills s1-a (cheapest), s1-b, and s2-a in one clearing round (all share created_at!).
    _place_funded_order(
        env.book,
        order_id="ord-1",
        grade="pro",
        owner="buyer-1",
        limit_price=20_000_000,
        quantity=25,
    )
    r1 = env.book.run_round("pro")
    assert len(r1.grants) == 3

    # Claim and settle seller-1's prov-a grant from round 1.
    g_s1_a_1 = next(g for g in r1.grants if g.offer_id == "s1-a")
    env.book.claim_grants("gw-1", limit=10)
    env.book.settle_grant(
        g_s1_a_1.grant_id,
        "gw-1",
        delivered_quantity=g_s1_a_1.quantity,
        input_tokens=10_000,
        output_tokens=2_500,
        cached_tokens=0,
        fee_bps=550,
    )

    # Round 2 creates a second grant on s1-a and s1-b (stayed offered).
    _place_funded_order(
        env.book,
        order_id="ord-2",
        grade="pro",
        owner="buyer-2",
        limit_price=20_000_000,
        quantity=10,
    )
    r2 = env.book.run_round("pro")
    g_s1_a_2 = next(g for g in r2.grants if g.offer_id == "s1-a")

    # Round 3 creates a third grant on s1-a, with identical created_at to g_s1_a_2 to test tiebreak!
    env.book.change_offer_capacity("s1-a", 30)
    _place_funded_order(
        env.book,
        order_id="ord-3",
        grade="pro",
        owner="buyer-2",
        limit_price=20_000_000,
        quantity=5,
    )
    r3 = env.book.run_round("pro")
    g_s1_a_3 = next(g for g in r3.grants if g.offer_id == "s1-a")

    t_old = env.db_now() - timedelta(minutes=10)
    t_tied = env.db_now() - timedelta(minutes=2)
    env.set_grant_timestamps(g_s1_a_1.grant_id, created_at=t_old, updated_at=t_old)
    env.set_grant_timestamps(g_s1_a_2.grant_id, created_at=t_tied)
    env.set_grant_timestamps(g_s1_a_3.grant_id, created_at=t_tied)

    # Scoped to (seller-1, prov-a): never sees prov-b or seller-2.
    all_a = env.views.provider_fills("seller-1", "prov-a", limit=50)
    assert len(all_a) == 3
    assert all(isinstance(f, SellerFill) for f in all_a)
    assert all(f.offer_id == "s1-a" and f.model == "m/a" for f in all_a)

    # Verify settled grant's charge/earned/fee split matches pricing.py.
    settled = next(f for f in all_a if f.grant_id == g_s1_a_1.grant_id)
    expected_wt = weighted_tokens(input_tokens=10_000, output_tokens=2_500)
    expected_charge = usage_cost_microdollars(
        g_s1_a_1.price,
        input_tokens=10_000,
        output_tokens=2_500,
    )
    expected_earned, expected_fee = split_fee(expected_charge, 550)
    assert settled.status is GrantStatus.SETTLED
    assert settled.weighted_tokens == expected_wt
    assert settled.charged_microdollars == expected_charge
    assert settled.earned_microdollars == expected_earned
    assert settled.fee_microdollars == expected_fee

    # Unsettled grants carry zero earnings/fees.
    offered = [f for f in all_a if f.grant_id != g_s1_a_1.grant_id]
    assert all(f.earned_microdollars == 0 and f.fee_microdollars == 0 for f in offered)

    # Keyset pagination of page size 1 walks all 3 rows across tied timestamps without gaps/dups.
    p1 = env.views.provider_fills("seller-1", "prov-a", limit=1)
    p2 = env.views.provider_fills(
        "seller-1", "prov-a", limit=1, before=(p1[-1].created_at, p1[-1].grant_id)
    )
    p3 = env.views.provider_fills(
        "seller-1", "prov-a", limit=1, before=(p2[-1].created_at, p2[-1].grant_id)
    )
    p4 = env.views.provider_fills(
        "seller-1", "prov-a", limit=1, before=(p3[-1].created_at, p3[-1].grant_id)
    )
    assert p1 + p2 + p3 == all_a
    assert p4 == ()

    # Seller-1 on prov-b only sees prov-b grants.
    only_b = env.views.provider_fills("seller-1", "prov-b", limit=50)
    assert len(only_b) >= 1
    assert all(f.offer_id == "s1-b" and f.model == "m/b" for f in only_b)

    # Seller-2 on prov-a only sees seller-2 grants.
    s2_a = env.views.provider_fills("seller-2", "prov-a", limit=50)
    assert len(s2_a) == 1
    assert s2_a[0].offer_id == "s2-a"


def test_provider_daily_scopes_by_seller_provider_and_utc_window(
    env: PortalViewsEnv,
) -> None:
    env.book.add_grade("pro")

    env.book.place_offer(
        offer_id="s1-a",
        grade="pro",
        owner="seller-1",
        provider="prov-a",
        model="m/a",
        limit_price=10_000_000,
        max_concurrency=10,
    )
    env.book.resume_offer("s1-a")

    env.book.place_offer(
        offer_id="s1-b",
        grade="pro",
        owner="seller-1",
        provider="prov-b",
        model="m/b",
        limit_price=11_000_000,
        max_concurrency=10,
    )
    env.book.resume_offer("s1-b")

    _place_funded_order(
        env.book,
        order_id="ord-daily",
        grade="pro",
        owner="buyer-1",
        limit_price=20_000_000,
        quantity=20,
    )
    res = env.book.run_round("pro")
    assert len(res.grants) == 2

    env.book.claim_grants("gw-1", limit=10)
    g_a = next(g for g in res.grants if g.offer_id == "s1-a")
    g_b = next(g for g in res.grants if g.offer_id == "s1-b")
    for grant in (g_a, g_b):
        env.book.settle_grant(
            grant.grant_id,
            "gw-1",
            delivered_quantity=grant.quantity,
            input_tokens=5_000,
            output_tokens=1_000,
            fee_bps=550,
        )

    today = env.db_now().astimezone(UTC).date()
    daily_a = env.views.provider_daily("seller-1", "prov-a", days=7, today=today)
    assert len(daily_a) == 1
    assert isinstance(daily_a[0], SellerDay)
    assert daily_a[0].fills == 1
    assert daily_a[0].delivered_requests == g_a.quantity

    # Move g_a outside a 2-day window -> disappears from days=2, still present in days=10.
    five_days_ago = env.db_now() - timedelta(days=5)
    env.set_grant_timestamps(g_a.grant_id, updated_at=five_days_ago)
    assert env.views.provider_daily("seller-1", "prov-a", days=2, today=today) == ()
    in_ten = env.views.provider_daily("seller-1", "prov-a", days=10, today=today)
    assert len(in_ten) == 1
    assert in_ten[0].day == five_days_ago.astimezone(UTC).date()

    # prov-b remained today and unaffected.
    assert len(env.views.provider_daily("seller-1", "prov-b", days=1, today=today)) == 1
    # Unknown seller or provider returns empty.
    assert env.views.provider_daily("other-seller", "prov-a", days=30, today=today) == ()


def test_portal_views_read_only_and_timeout(env: PortalViewsEnv) -> None:
    with pytest.raises(errors.ReadOnlySqlTransaction), env.views._read_tx() as conn:
        conn.execute("INSERT INTO auction_grades (grade) VALUES ('forbidden')")

    short = PortalViews(env.pool, statement_timeout_ms=50)
    with pytest.raises(ViewTimeout), short._read_tx() as conn:
        conn.execute("SELECT pg_sleep(1)")


def test_provider_fills_days_matches_provider_daily_utc_window(
    env: PortalViewsEnv,
) -> None:
    env.book.add_grade("pro")
    env.book.place_offer(
        offer_id="s1-a",
        grade="pro",
        owner="seller-1",
        provider="prov-a",
        model="m/a",
        limit_price=10_000_000,
        max_concurrency=20,
    )
    env.book.resume_offer("s1-a")

    for oid in ("ord-before", "ord-at-start", "ord-inside", "ord-unsettled"):
        _place_funded_order(
            env.book,
            order_id=oid,
            grade="pro",
            owner="buyer-1",
            limit_price=20_000_000,
            quantity=5,
        )
    res = env.book.run_round("pro")
    assert len(res.grants) == 4
    grants_by_order = {g.order_id: g for g in res.grants}

    g_before = grants_by_order["ord-before"]
    g_at_start = grants_by_order["ord-at-start"]
    g_inside = grants_by_order["ord-inside"]
    g_unsettled = grants_by_order["ord-unsettled"]

    for oid, delivered, in_tok, out_tok in (
        ("ord-before", 5, 90_000, 10_000),
        ("ord-at-start", 4, 10_000, 2_500),
        ("ord-inside", 5, 20_000, 5_000),
    ):
        claimed = env.book.claim_grants("gw-1", order_id=oid, limit=1)
        assert len(claimed) == 1
        env.book.settle_grant(
            claimed[0].grant_id,
            "gw-1",
            delivered_quantity=delivered,
            input_tokens=in_tok,
            output_tokens=out_tok,
            fee_bps=550,
        )
    # Claim the 4th grant and leave it unsettled.
    claimed_unsettled = env.book.claim_grants("gw-1", order_id="ord-unsettled", limit=1)
    assert len(claimed_unsettled) == 1

    days = 7
    today = env.db_now().astimezone(UTC).date()
    today_start = datetime(today.year, today.month, today.day, tzinfo=UTC)
    period_start = today_start - timedelta(days=days - 1)
    inside_ts = period_start + timedelta(days=2, hours=10)
    unsettled_ts = period_start + timedelta(days=3, hours=10)

    # 1. Settled just before the first UTC instant of the period.
    env.set_grant_timestamps(
        g_before.grant_id,
        created_at=period_start - timedelta(minutes=2),
        updated_at=period_start - timedelta(microseconds=1),
    )
    # 2. Created before the period, settled at the exact first UTC instant of the period.
    env.set_grant_timestamps(
        g_at_start.grant_id,
        created_at=period_start - timedelta(minutes=10),
        updated_at=period_start,
    )
    # 3. Settled inside the period.
    env.set_grant_timestamps(
        g_inside.grant_id,
        created_at=inside_ts,
        updated_at=inside_ts + timedelta(minutes=5),
    )
    # 4. Unsettled (claimed) inside the period.
    env.set_grant_timestamps(
        g_unsettled.grant_id,
        created_at=unsettled_ts,
        updated_at=unsettled_ts + timedelta(minutes=1),
    )

    fills = env.views.provider_fills("seller-1", "prov-a", limit=50, days=days, today=today)
    daily = env.views.provider_daily("seller-1", "prov-a", days=days, today=today)

    assert [f.grant_id for f in fills] == [g_inside.grant_id, g_at_start.grant_id]
    assert all(f.status is GrantStatus.SETTLED for f in fills)
    assert [d.day for d in daily] == [inside_ts.date(), period_start.date()]
    assert sum(d.fills for d in daily) == len(fills) == 2
    assert sum(d.delivered_requests for d in daily) == sum(f.delivered_quantity for f in fills)
    assert sum(d.weighted_tokens for d in daily) == sum(f.weighted_tokens for f in fills)
    assert sum(d.charged_microdollars for d in daily) == sum(f.charged_microdollars for f in fills)
    assert sum(d.earned_microdollars for d in daily) == sum(f.earned_microdollars for f in fills)
    assert sum(d.fee_microdollars for d in daily) == sum(f.fee_microdollars for f in fills)

    # Without days, provider_fills still returns all four grants.
    assert len(env.views.provider_fills("seller-1", "prov-a", limit=50)) == 4


def test_provider_fills_second_page_interleaved_providers_keeps_provider_scope(
    env: PortalViewsEnv,
) -> None:
    env.book.add_grade("pro")
    env.book.place_offer(
        offer_id="s1-a",
        grade="pro",
        owner="seller-1",
        provider="prov-a",
        model="m/a",
        limit_price=10_000_000,
        max_concurrency=2,
    )
    env.book.resume_offer("s1-a")
    env.book.place_offer(
        offer_id="s1-b",
        grade="pro",
        owner="seller-1",
        provider="prov-b",
        model="m/b",
        limit_price=10_000_000,
        max_concurrency=2,
    )
    env.book.resume_offer("s1-b")

    grants_a: list[str] = []
    grants_b: list[str] = []
    for round_idx in range(3):
        order_id = f"ord-interleave-{round_idx}"
        _place_funded_order(
            env.book,
            order_id=order_id,
            grade="pro",
            owner="buyer-1",
            limit_price=20_000_000,
            quantity=4,
        )
        res = env.book.run_round("pro")
        assert len(res.grants) == 2
        g_a = next(g for g in res.grants if g.offer_id == "s1-a")
        g_b = next(g for g in res.grants if g.offer_id == "s1-b")
        claimed = env.book.claim_grants("gw-1", order_id=order_id, limit=10)
        assert len(claimed) == 2
        for grant in (g_a, g_b):
            env.book.settle_grant(
                grant.grant_id,
                "gw-1",
                delivered_quantity=grant.quantity,
                input_tokens=5_000,
                output_tokens=1_000,
                fee_bps=550,
            )
        grants_a.append(g_a.grant_id)
        grants_b.append(g_b.grant_id)

    # Interleave timestamps strictly: a0 < b0 < a1 < b1 < a2 < b2.
    base = env.db_now() - timedelta(minutes=30)
    interleaved = [
        grants_a[0],
        grants_b[0],
        grants_a[1],
        grants_b[1],
        grants_a[2],
        grants_b[2],
    ]
    for step, gid in enumerate(interleaved):
        ts = base + timedelta(minutes=step)
        env.set_grant_timestamps(gid, created_at=ts, updated_at=ts)

    today = env.db_now().astimezone(UTC).date()

    def _walk_pages(provider: str, *, days: int | None) -> list[SellerFill]:
        collected: list[SellerFill] = []
        cursor: tuple[datetime, str] | None = None
        for _ in range(10):
            page = env.views.provider_fills(
                "seller-1",
                provider,
                limit=1,
                before=cursor,
                days=days,
                today=today if days is not None else None,
            )
            if not page:
                break
            assert len(page) == 1
            collected.append(page[0])
            cursor = (page[-1].created_at, page[-1].grant_id)
        return collected

    for days_arg in (None, 7):
        rows_a = _walk_pages("prov-a", days=days_arg)
        assert [row.grant_id for row in rows_a] == list(reversed(grants_a))
        assert all(row.offer_id == "s1-a" and row.model == "m/a" for row in rows_a)

        rows_b = _walk_pages("prov-b", days=days_arg)
        assert [row.grant_id for row in rows_b] == list(reversed(grants_b))
        assert all(row.offer_id == "s1-b" and row.model == "m/b" for row in rows_b)


def test_provider_daily_ignores_unsettled_grants_on_same_day(
    env: PortalViewsEnv,
) -> None:
    env.book.add_grade("pro")
    env.book.place_offer(
        offer_id="s1-a",
        grade="pro",
        owner="seller-1",
        provider="prov-a",
        model="m/a",
        limit_price=10_000_000,
        max_concurrency=30,
    )
    env.book.resume_offer("s1-a")

    for oid in ("ord-settled", "ord-claimed", "ord-offered", "ord-lapsed"):
        _place_funded_order(
            env.book,
            order_id=oid,
            grade="pro",
            owner="buyer-1",
            limit_price=20_000_000,
            quantity=5,
        )
    res = env.book.run_round("pro")
    assert len(res.grants) == 4
    by_order = {g.order_id: g for g in res.grants}

    g_settled = by_order["ord-settled"]
    g_claimed = by_order["ord-claimed"]
    g_offered = by_order["ord-offered"]
    g_lapsed = by_order["ord-lapsed"]

    claimed_settled = env.book.claim_grants("gw-1", order_id="ord-settled", limit=1)
    assert len(claimed_settled) == 1
    env.book.settle_grant(
        g_settled.grant_id,
        "gw-1",
        delivered_quantity=4,
        input_tokens=12_000,
        output_tokens=3_000,
        fee_bps=550,
    )
    claimed_open = env.book.claim_grants("gw-1", order_id="ord-claimed", limit=1)
    assert len(claimed_open) == 1

    # Cancel ord-lapsed and age only its offered grant so lapse_grants lapses it alone.
    env.book.cancel_order("ord-lapsed")
    env.set_grant_timestamps(
        g_lapsed.grant_id,
        created_at=env.db_now() - timedelta(hours=2),
    )
    lapsed = env.book.lapse_grants(offered_max_age_seconds=60, grade="pro")
    assert [g.grant_id for g in lapsed.grants] == [g_lapsed.grant_id]

    today = env.db_now().astimezone(UTC).date()
    same_day = datetime(today.year, today.month, today.day, tzinfo=UTC)
    for grant in (g_settled, g_claimed, g_offered, g_lapsed):
        env.set_grant_timestamps(grant.grant_id, created_at=same_day, updated_at=same_day)

    all_fills = env.views.provider_fills("seller-1", "prov-a", limit=50)
    assert {f.status for f in all_fills} == set(GrantStatus)

    daily = env.views.provider_daily("seller-1", "prov-a", days=7, today=today)
    expected_wt = weighted_tokens(input_tokens=12_000, output_tokens=3_000)
    expected_charge = usage_cost_microdollars(
        g_settled.price,
        input_tokens=12_000,
        output_tokens=3_000,
    )
    expected_earned, expected_fee = split_fee(expected_charge, 550)
    assert daily == (
        SellerDay(
            day=today,
            fills=1,
            delivered_requests=4,
            weighted_tokens=expected_wt,
            charged_microdollars=expected_charge,
            earned_microdollars=expected_earned,
            fee_microdollars=expected_fee,
        ),
    )


def test_provider_period_uses_passed_today_not_db_clock(
    env: PortalViewsEnv,
) -> None:
    env.book.add_grade("pro")
    env.book.place_offer(
        offer_id="s1-a",
        grade="pro",
        owner="seller-1",
        provider="prov-a",
        model="m/a",
        limit_price=10_000_000,
        max_concurrency=10,
    )
    env.book.resume_offer("s1-a")
    _place_funded_order(
        env.book,
        order_id="ord-today",
        grade="pro",
        owner="buyer-1",
        limit_price=20_000_000,
        quantity=5,
    )
    res = env.book.run_round("pro")
    assert len(res.grants) == 1
    grant = res.grants[0]
    claimed = env.book.claim_grants("gw-1", limit=1)
    assert [g.grant_id for g in claimed] == [grant.grant_id]
    settled = env.book.settle_grant(
        grant.grant_id,
        "gw-1",
        delivered_quantity=5,
        input_tokens=10_000,
        output_tokens=2_500,
        fee_bps=550,
    )
    settled_today = settled.updated_at.astimezone(UTC).date()
    tomorrow = settled_today + timedelta(days=1)

    assert env.views.provider_daily("seller-1", "prov-a", days=1, today=tomorrow) == ()
    assert env.views.provider_fills("seller-1", "prov-a", limit=50, days=1, today=tomorrow) == ()

    daily_today = env.views.provider_daily("seller-1", "prov-a", days=1, today=settled_today)
    fills_today = env.views.provider_fills("seller-1", "prov-a", limit=50, days=1, today=settled_today)
    assert len(daily_today) == 1
    assert daily_today[0].day == settled_today
    assert daily_today[0].fills == 1
    assert [f.grant_id for f in fills_today] == [grant.grant_id]
