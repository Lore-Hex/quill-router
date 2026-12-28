"""PostgreSQL tests for stopping the exchange book and checking freshness."""

from __future__ import annotations

import ast
import logging
import os
import re
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import psycopg
import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg_pool import ConnectionPool

import trusted_router.routes.internal.auction as auction_routes_mod
import trusted_router.token_auction.book as book_mod
import trusted_router.token_auction.overload as overload_mod
import trusted_router.token_auction.service as service_mod
from tests.test_token_auction_book import BookEnv, _create_env, _destroy_env
from trusted_router import pool_portal
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.routes.internal.auction import (
    ERROR_TYPE_POOL_UNAVAILABLE,
    _map_auction_errors,
    _reset_announce_sweep_for_tests,
    _reset_book_identity_cache_for_tests,
)
from trusted_router.storage import STORE, InMemoryStore
from trusted_router.token_auction.book import (
    AuctionBook,
    BookStopped,
    ConflictError,
    Grant,
    NotFoundError,
    Offer,
    Order,
    OutboxKind,
    RuleError,
)
from trusted_router.token_auction.gateway_desk import (
    GatewayDesk,
    OrderOutcomeUnknown,
)
from trusted_router.token_auction.ledger import (
    AuctionLedgerWorker,
    StoreAuctionLedger,
)
from trusted_router.token_auction.lifecycle import (
    GrantStatus,
    OfferStatus,
    OnDeadline,
    OrderStatus,
)
from trusted_router.token_auction.service import (
    get_auction_service,
    reset_auction_service_for_tests,
)
from trusted_router.typed_balance import live_credit_summary
from trusted_router.types import ErrorType

# Portal behaviour and money path, not grade data: see FROZEN_POOL_GRADES and
# pool_sells_any_model in tests/conftest.py.
pytestmark = pytest.mark.usefixtures(
    "frozen_pool_grades", "pool_sells_any_model", "pool_pause_emails_on"
)

_INTERNAL_TOKEN = "test-stopped-book-internal-secret"  # noqa: S105
_ORIGIN = {"Origin": "http://testserver"}

_EXPECTED_SCHEMA_TABLES: frozenset[str] = frozenset(
    {
        "auction_book_identity",
        "auction_clears",
        "auction_events",
        "auction_fence",
        "auction_grades",
        "auction_grant_usage",
        "auction_grants",
        "auction_ledger_outbox",
        "auction_offers",
        "auction_order_registrations",
        "auction_orders",
        "auction_overload_pause_emails",
        "auction_overload_pauses",
        "auction_overload_reports",
    }
)

_EXEMPT_BOOK_METHODS: frozenset[str] = frozenset(
    {
        "apply_schema",
        "book_id",
        "add_grade",
        "halt_grade",
        "resume_grade",
        "pause_offer",
        "suspend_offer",
        "withdraw_offer",
        "get_grade",
        "get_order",
        "get_offer",
        "get_round",
        "get_grant",
        # Read only: whether the exchange database has the key-hold trigger.
        # Placement asks again, after _require_running, in its transaction.
        "key_holds_ready",
        "list_order_grants",
        "list_order_outbox",
        "ready_orders",
        "resting_orders",
    }
)


@pytest.fixture(autouse=True)
def _reset_singletons() -> Iterator[None]:
    reset_auction_service_for_tests()
    _reset_announce_sweep_for_tests()
    _reset_book_identity_cache_for_tests()
    try:
        yield
    finally:
        reset_auction_service_for_tests()
        _reset_announce_sweep_for_tests()
        _reset_book_identity_cache_for_tests()


@pytest.fixture(scope="module")
def pg_dsn() -> str:
    dsn = os.environ.get("TR_CONFORMANCE_POSTGRES_DSN")
    if not dsn:
        pytest.skip("set TR_CONFORMANCE_POSTGRES_DSN to run PostgreSQL stopped-book tests")
    return dsn


@pytest.fixture(scope="module")
def admin_conn(pg_dsn: str) -> Iterator[psycopg.Connection[Any]]:
    with psycopg.connect(pg_dsn, autocommit=True) as conn:
        yield conn


@pytest.fixture()
def env(pg_dsn: str, admin_conn: psycopg.Connection[Any]) -> Iterator[BookEnv]:
    book_env = _create_env(pg_dsn, admin_conn)
    try:
        yield book_env
    finally:
        _destroy_env(book_env)


@pytest.fixture()
def scratch_schema(admin_conn: psycopg.Connection[Any]) -> Iterator[str]:
    schema = f"auction_stopped_{uuid.uuid4().hex[:16]}"
    try:
        yield schema
    finally:
        admin_conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))


def _stop_book(pool: ConnectionPool[Any]) -> None:
    """Mark the book stopped using plain SQL."""
    with pool.connection() as conn, conn.transaction():
        conn.execute(
            "UPDATE auction_fence SET stopped_at = now(), stop_reason = 'restored', stop_ledger_mark = 1"
        )


def _clear_stop(pool: ConnectionPool[Any]) -> None:
    """Clear the stop marker using plain SQL."""
    with pool.connection() as conn, conn.transaction():
        conn.execute(
            "UPDATE auction_fence SET stopped_at = NULL, stop_reason = '', stop_ledger_mark = NULL"
        )


def _snapshot_all_tables(
    pool: ConnectionPool[Any],
    *,
    expected_tables: frozenset[str] = _EXPECTED_SCHEMA_TABLES,
) -> dict[str, list[str]]:
    """Return every row of every base table in the current schema."""
    with pool.connection() as conn, conn.transaction():
        table_rows = conn.execute(
            """
            SELECT table_name
            FROM information_schema.tables
            WHERE table_schema = current_schema()
              AND table_type = 'BASE TABLE'
            ORDER BY table_name
            """
        ).fetchall()
        table_names = [str(row[0]) for row in table_rows]
        assert frozenset(table_names) == expected_tables
        snapshot: dict[str, list[str]] = {}
        for name in table_names:
            rows = conn.execute(
                sql.SQL("SELECT row_to_json(t)::text FROM {} AS t").format(sql.Identifier(name))
            ).fetchall()
            snapshot[name] = sorted(str(row[0]) for row in rows)
        return snapshot


def _headers() -> dict[str, str]:
    return {"x-trustedrouter-internal-token": _INTERNAL_TOKEN}


def _make_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "_env_file": None,
        "environment": "test",
        "service_surface": "combined",
        "sentry_dsn": None,
        "internal_gateway_token": _INTERNAL_TOKEN,
        "stripe_secret_key": None,
        "stripe_webhook_secret": None,
        "google_client_id": None,
        "google_client_secret": None,
        "google_oauth_redirect_url": None,
        "github_client_id": None,
        "github_client_secret": None,
        "github_oauth_redirect_url": None,
        "rate_limit_enabled": False,
    }
    values.update(overrides)
    return Settings(**values)


def _seed_workspace_and_key(
    *,
    prefix: str,
    credits: int = 0,
) -> tuple[str, Any]:
    suffix = uuid.uuid4().hex[:10]
    user = STORE.ensure_user(
        f"{prefix}-u-{suffix}",
        f"{prefix}-{suffix}@example.com",
        trial_credit_microdollars=0,
        email_verified=True,
    )
    ws = STORE.create_workspace(str(user.id), f"{prefix}-ws-{suffix}", trial_credit_microdollars=0)
    ws_id = str(ws.id)
    if credits > 0:
        assert STORE.credit_workspace_once(ws_id, credits, f"seed-{ws_id}") is True
    _, api_key = STORE.create_api_key(
        workspace_id=ws_id,
        name=f"key-{prefix}-{suffix}",
        creator_user_id=str(user.id),
    )
    return ws_id, api_key


def _seed_claimed_grant(
    env: BookEnv,
    *,
    order_id: str = "ord-g1",
    offer_id: str = "off-g1",
    gateway_id: str = "gw-1",
    quantity: int = 1,
    hold_microdollars: int = 1_000_000,
) -> Grant:
    book = env.book
    if book.get_grade("advanced") is None:
        book.add_grade("advanced")
    book.place_offer(
        offer_id=offer_id,
        grade="advanced",
        owner="seller-1",
        provider="prov-1",
        model=f"m/{offer_id}",
        max_concurrency=max(5, quantity),
        limit_price=40_000_000,
    )
    book.resume_offer(offer_id)
    book.place_order(
        order_id=order_id,
        grade="advanced",
        owner="buyer-1",
        batch_id=f"batch-{order_id}",
        limit_price=50_000_000,
        quantity=quantity,
        hold_microdollars=hold_microdollars,
        lifetime_seconds=3600,
    )
    book.record_hold_result(order_id, refused=False)
    res = book.run_round("advanced")
    assert len(res.grants) == 1
    claimed = book.claim_grants(gateway_id, limit=1, lease_seconds=300, order_id=order_id)
    assert len(claimed) == 1
    return claimed[0]


# --- Stopped book refuses every work or money method -------------------------


@pytest.mark.parametrize(
    "method_name",
    [
        "place_offer",
        "resume_offer",
        "lift_offer_suspension",
        "change_offer_limit",
        "change_offer_capacity",
        "place_order",
        "record_hold_result",
        "cancel_order",
        "run_round",
        "fill_instant",
        "claim_grants",
        "renew_lease",
        "settle_grant",
        "lapse_grants",
        "pending_ledger_instructions",
        "mark_ledger_instruction_applied",
    ],
)
def test_stopped_book_refuses_method(env: BookEnv, method_name: str) -> None:
    """Each refusing method raises BookStopped('stopped') with no writes, then succeeds once cleared."""
    book = env.book
    book.add_grade("advanced")

    if method_name == "place_offer":
        def call() -> Any:
            return book.place_offer(
                offer_id="off-new",
                grade="advanced",
                owner="seller-1",
                provider="prov-1",
                model="m/new",
                max_concurrency=4,
                limit_price=40_000_000,
            )

        def check_success(result: Any) -> None:
            assert isinstance(result, Offer)
            assert result.offer_id == "off-new"

    elif method_name == "resume_offer":
        book.place_offer(
            offer_id="off-1",
            grade="advanced",
            owner="seller-1",
            provider="prov-1",
            model="m/1",
            max_concurrency=4,
            limit_price=40_000_000,
        )

        def call() -> Any:
            return book.resume_offer("off-1")

        def check_success(result: Any) -> None:
            assert isinstance(result, Offer)
            assert result.status is OfferStatus.LIVE

    elif method_name == "lift_offer_suspension":
        book.place_offer(
            offer_id="off-1",
            grade="advanced",
            owner="seller-1",
            provider="prov-1",
            model="m/1",
            max_concurrency=4,
            limit_price=40_000_000,
        )
        book.suspend_offer("off-1")

        def call() -> Any:
            return book.lift_offer_suspension("off-1")

        def check_success(result: Any) -> None:
            assert isinstance(result, Offer)
            assert result.status is OfferStatus.PAUSED

    elif method_name == "change_offer_limit":
        book.place_offer(
            offer_id="off-1",
            grade="advanced",
            owner="seller-1",
            provider="prov-1",
            model="m/1",
            max_concurrency=4,
            limit_price=40_000_000,
        )

        def call() -> Any:
            return book.change_offer_limit("off-1", limit_price=45_000_000)

        def check_success(result: Any) -> None:
            assert isinstance(result, Offer)
            assert result.limit_price == 45_000_000

    elif method_name == "change_offer_capacity":
        book.place_offer(
            offer_id="off-1",
            grade="advanced",
            owner="seller-1",
            provider="prov-1",
            model="m/1",
            max_concurrency=4,
            limit_price=40_000_000,
        )

        def call() -> Any:
            return book.change_offer_capacity("off-1", 9)

        def check_success(result: Any) -> None:
            assert isinstance(result, Offer)
            assert result.max_concurrency == 9

    elif method_name == "place_order":
        def call() -> Any:
            return book.place_order(
                order_id="ord-new",
                grade="advanced",
                owner="buyer-1",
                batch_id="batch-new",
                limit_price=50_000_000,
                quantity=2,
                hold_microdollars=1_000_000,
                lifetime_seconds=3600,
            )

        def check_success(result: Any) -> None:
            assert isinstance(result, Order)
            assert result.order_id == "ord-new"

    elif method_name == "record_hold_result":
        book.place_order(
            order_id="ord-1",
            grade="advanced",
            owner="buyer-1",
            batch_id="batch-1",
            limit_price=50_000_000,
            quantity=2,
            hold_microdollars=1_000_000,
            lifetime_seconds=3600,
        )

        def call() -> Any:
            return book.record_hold_result("ord-1", refused=False)

        def check_success(result: Any) -> None:
            assert isinstance(result, Order)
            assert result.state.status is OrderStatus.NEW

    elif method_name == "cancel_order":
        book.place_order(
            order_id="ord-1",
            grade="advanced",
            owner="buyer-1",
            batch_id="batch-1",
            limit_price=50_000_000,
            quantity=2,
            hold_microdollars=1_000_000,
            lifetime_seconds=3600,
        )
        book.record_hold_result("ord-1", refused=False)

        def call() -> Any:
            return book.cancel_order("ord-1")

        def check_success(result: Any) -> None:
            assert isinstance(result, Order)
            assert result.state.status is OrderStatus.CANCELED

    elif method_name == "run_round":
        book.place_offer(
            offer_id="off-1",
            grade="advanced",
            owner="seller-1",
            provider="prov-1",
            model="m/1",
            max_concurrency=4,
            limit_price=40_000_000,
        )
        book.resume_offer("off-1")
        book.place_order(
            order_id="ord-1",
            grade="advanced",
            owner="buyer-1",
            batch_id="batch-1",
            limit_price=50_000_000,
            quantity=2,
            hold_microdollars=1_000_000,
            lifetime_seconds=3600,
        )
        book.record_hold_result("ord-1", refused=False)

        def call() -> Any:
            return book.run_round("advanced")

        def check_success(result: Any) -> None:
            assert len(result.grants) == 1

    elif method_name == "fill_instant":
        book.place_offer(
            offer_id="off-1",
            grade="advanced",
            owner="seller-1",
            provider="prov-1",
            model="m/1",
            max_concurrency=4,
            limit_price=40_000_000,
        )
        book.resume_offer("off-1")
        book.place_order(
            order_id="ord-1",
            grade="advanced",
            owner="buyer-1",
            batch_id="batch-1",
            limit_price=50_000_000,
            quantity=2,
            hold_microdollars=1_000_000,
            lifetime_seconds=60,
        )
        book.record_hold_result("ord-1", refused=False)

        def call() -> Any:
            return book.fill_instant("ord-1")

        def check_success(result: Any) -> None:
            assert result.ran is True
            assert len(result.grants) == 1

    elif method_name == "claim_grants":
        book.place_offer(
            offer_id="off-1",
            grade="advanced",
            owner="seller-1",
            provider="prov-1",
            model="m/1",
            max_concurrency=4,
            limit_price=40_000_000,
        )
        book.resume_offer("off-1")
        book.place_order(
            order_id="ord-1",
            grade="advanced",
            owner="buyer-1",
            batch_id="batch-1",
            limit_price=50_000_000,
            quantity=1,
            hold_microdollars=1_000_000,
            lifetime_seconds=3600,
        )
        book.record_hold_result("ord-1", refused=False)
        book.run_round("advanced")

        def call() -> Any:
            return book.claim_grants("gw-1", limit=1, lease_seconds=300)

        def check_success(result: Any) -> None:
            assert len(result) == 1
            assert result[0].status is GrantStatus.CLAIMED

    elif method_name == "renew_lease":
        grant = _seed_claimed_grant(env)

        def call() -> Any:
            return book.renew_lease(grant.grant_id, "gw-1", lease_seconds=600)

        def check_success(result: Any) -> None:
            assert isinstance(result, Grant)
            assert result.status is GrantStatus.CLAIMED
            assert result.lease_expires_at is not None

    elif method_name == "settle_grant":
        grant = _seed_claimed_grant(env)

        def call() -> Any:
            return book.settle_grant(
                grant.grant_id,
                "gw-1",
                delivered_quantity=1,
                input_tokens=100,
                output_tokens=50,
                fee_bps=550,
            )

        def check_success(result: Any) -> None:
            assert isinstance(result, Grant)
            assert result.status is GrantStatus.SETTLED

    elif method_name == "lapse_grants":
        grant = _seed_claimed_grant(env)
        env.expire_grant_lease(grant.grant_id, past_seconds=60)

        def call() -> Any:
            return book.lapse_grants(offered_max_age_seconds=3600)

        def check_success(result: Any) -> None:
            assert [item.grant_id for item in result.grants] == [grant.grant_id]

    elif method_name == "pending_ledger_instructions":
        book.place_order(
            order_id="ord-1",
            grade="advanced",
            owner="buyer-1",
            batch_id="batch-1",
            limit_price=50_000_000,
            quantity=1,
            hold_microdollars=1_000_000,
            lifetime_seconds=3600,
        )

        def call() -> Any:
            return book.pending_ledger_instructions(limit=10)

        def check_success(result: Any) -> None:
            assert len(result) == 1
            assert result[0].kind is OutboxKind.HOLD

    elif method_name == "mark_ledger_instruction_applied":
        grant = _seed_claimed_grant(env)
        book.settle_grant(
            grant.grant_id,
            "gw-1",
            delivered_quantity=1,
            input_tokens=100,
            output_tokens=50,
            fee_bps=550,
        )
        charge_rows = [
            row
            for row in book.list_order_outbox(grant.order_id)
            if row.kind is OutboxKind.CHARGE
        ]
        assert len(charge_rows) == 1
        charge_outbox_id = charge_rows[0].outbox_id

        def call() -> Any:
            return book.mark_ledger_instruction_applied(charge_outbox_id)

        def check_success(result: Any) -> None:
            assert result.outbox_id == charge_outbox_id
            assert result.applied_at is not None

    else:
        raise AssertionError(f"unhandled method: {method_name}")

    _stop_book(env.pool)
    before = _snapshot_all_tables(env.pool)
    with pytest.raises(BookStopped) as exc_info:
        call()
    assert exc_info.value.reason == "stopped"
    assert _snapshot_all_tables(env.pool) == before

    _clear_stop(env.pool)
    check_success(call())
    env.assert_invariants()


def test_stopped_book_validates_arguments_before_fence_and_fence_read_takes_no_row_lock(
    env: BookEnv,
) -> None:
    """Argument checks still run before the fence read, and the fence read takes no row lock."""
    book = env.book
    book.add_grade("advanced")
    _stop_book(env.pool)

    with pytest.raises(RuleError):
        book.place_order(
            order_id="",
            grade="advanced",
            owner="buyer-1",
            batch_id="batch-1",
            limit_price=50_000_000,
            quantity=1,
            hold_microdollars=1_000,
            lifetime_seconds=3600,
        )
    with pytest.raises(RuleError):
        book.claim_grants("")
    with pytest.raises(RuleError):
        book.pending_ledger_instructions(limit=0)

    _clear_stop(env.pool)
    short_timeout_pool = env.make_pool(max_size=1, lock_timeout_ms=300)
    try:
        short_book = AuctionBook(short_timeout_pool)
        with env.open_raw_connection() as locker, locker.transaction():
            locked = locker.execute(
                "SELECT mark FROM auction_fence WHERE singleton FOR UPDATE"
            ).fetchone()
            assert locked is not None
            placed = short_book.place_offer(
                offer_id="off-unlocked-fence",
                grade="advanced",
                owner="seller-1",
                provider="prov-1",
                model="m/unlocked",
                max_concurrency=2,
                limit_price=40_000_000,
            )
            assert placed.offer_id == "off-unlocked-fence"
    finally:
        short_timeout_pool.close()


# --- Exempt writers and readers work while stopped ---------------------------


def test_stopped_book_allows_exempt_writers_and_readers(env: BookEnv) -> None:
    """Schema setup, grade controls, capacity-reducing offer changes, and readers still work while stopped."""
    book = env.book
    book.add_grade("advanced")
    book.place_offer(
        offer_id="off-live",
        grade="advanced",
        owner="seller-1",
        provider="prov-1",
        model="m/live",
        max_concurrency=5,
        limit_price=40_000_000,
    )
    book.resume_offer("off-live")
    book.place_offer(
        offer_id="off-suspend",
        grade="advanced",
        owner="seller-1",
        provider="prov-1",
        model="m/suspend",
        max_concurrency=5,
        limit_price=40_000_000,
    )
    book.place_offer(
        offer_id="off-withdraw",
        grade="advanced",
        owner="seller-1",
        provider="prov-1",
        model="m/withdraw",
        max_concurrency=5,
        limit_price=40_000_000,
    )
    book.place_order(
        order_id="ord-1",
        grade="advanced",
        owner="buyer-1",
        batch_id="batch-1",
        limit_price=50_000_000,
        quantity=2,
        hold_microdollars=1_000_000,
        lifetime_seconds=3600,
    )
    book.record_hold_result("ord-1", refused=False)
    round_res = book.run_round("advanced")
    assert round_res.round is not None
    assert len(round_res.grants) == 1
    grant = round_res.grants[0]

    _stop_book(env.pool)

    book.apply_schema()
    with env.pool.connection() as conn, conn.transaction():
        stopped_row = conn.execute(
            "SELECT stopped_at FROM auction_fence WHERE singleton"
        ).fetchone()
        assert stopped_row is not None and stopped_row[0] is not None

    added = book.add_grade("efficient")
    assert added.grade == "efficient"
    halted = book.halt_grade("advanced", "operator check")
    assert halted.halted is True
    resumed = book.resume_grade("advanced")
    assert resumed.halted is False

    paused = book.pause_offer("off-live")
    assert paused.status is OfferStatus.PAUSED
    suspended = book.suspend_offer("off-suspend")
    assert suspended.status is OfferStatus.SUSPENDED
    withdrawn = book.withdraw_offer("off-withdraw")
    assert withdrawn.status is OfferStatus.WITHDRAWN

    assert len(book.book_id()) == 12
    assert book.get_grade("advanced") is not None
    assert book.get_order("ord-1") is not None
    assert book.get_offer("off-live") == paused
    assert book.get_round(round_res.round.clear_id) == round_res.round
    assert book.get_grant(grant.grant_id) == grant
    assert book.list_order_grants("ord-1") == (grant,)
    assert len(book.list_order_outbox("ord-1")) == 1
    ready = book.ready_orders(limit=10)
    assert [item.order_id for item in ready] == ["ord-1"]
    env.assert_invariants()


# --- Missing fence table and missing fence row -------------------------------


def test_missing_fence_table_raises_missing_logs_once_and_keeps_pool_usable(
    pg_dsn: str,
    admin_conn: psycopg.Connection[Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Dropping auction_fence raises BookStopped('missing'), logs once at ERROR, and keeps the pooled connection usable."""
    book_env = _create_env(pg_dsn, admin_conn, max_size=1)
    try:
        book = book_env.book
        book.add_grade("advanced")
        book.place_offer(
            offer_id="off-1",
            grade="advanced",
            owner="seller-1",
            provider="prov-1",
            model="m/1",
            max_concurrency=2,
            limit_price=40_000_000,
        )

        with book_env.pool.connection() as conn, conn.transaction():
            conn.execute("DROP TABLE auction_fence")

        remaining_tables = _EXPECTED_SCHEMA_TABLES - {"auction_fence"}
        before = _snapshot_all_tables(book_env.pool, expected_tables=remaining_tables)

        for action in (
            lambda: book.place_order(
                order_id="ord-missing",
                grade="advanced",
                owner="buyer-1",
                batch_id="batch-missing",
                limit_price=50_000_000,
                quantity=1,
                hold_microdollars=1_000,
                lifetime_seconds=3600,
            ),
            lambda: book.resume_offer("off-1"),
            lambda: book.pending_ledger_instructions(limit=10),
        ):
            caplog.clear()
            with caplog.at_level(logging.ERROR, logger="trusted_router.token_auction.book"):
                with pytest.raises(BookStopped) as exc_info:
                    action()
            assert exc_info.value.reason == "missing"
            assert exc_info.value.__cause__ is None
            assert exc_info.value.__context__ is None

            missing_records = [
                rec
                for rec in caplog.records
                if rec.levelno == logging.ERROR and "auction_fence.missing" in rec.getMessage()
            ]
            assert len(missing_records) == 1
            msg = missing_records[0].getMessage()
            assert "error_type=UndefinedTable" in msg
            assert "where=" in msg
            assert "does not exist" not in msg
            assert "relation" not in msg

            # The single connection in max_size=1 returns clean and usable.
            assert book.get_grade("advanced") is not None
            assert _snapshot_all_tables(book_env.pool, expected_tables=remaining_tables) == before

        # Non-refusing writes still work on the same single pooled connection.
        added = book.add_grade("efficient")
        assert added.grade == "efficient"
    finally:
        _destroy_env(book_env)


def test_missing_fence_row_raises_missing_and_logs_once(
    env: BookEnv,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An empty auction_fence table raises BookStopped('missing') and logs one ERROR line."""
    book = env.book
    book.add_grade("advanced")
    with env.pool.connection() as conn, conn.transaction():
        conn.execute("ALTER TABLE auction_fence DISABLE TRIGGER auction_fence_never_removed")
        conn.execute("DELETE FROM auction_fence")
        conn.execute("ALTER TABLE auction_fence ENABLE TRIGGER auction_fence_never_removed")

    before = _snapshot_all_tables(env.pool)
    caplog.clear()
    with caplog.at_level(logging.ERROR, logger="trusted_router.token_auction.book"):
        with pytest.raises(BookStopped) as exc_info:
            book.place_offer(
                offer_id="off-no-row",
                grade="advanced",
                owner="seller-1",
                provider="prov-1",
                model="m/no-row",
                max_concurrency=2,
                limit_price=40_000_000,
            )
    assert exc_info.value.reason == "missing"
    missing_records = [
        rec
        for rec in caplog.records
        if rec.levelno == logging.ERROR and "auction_fence.missing" in rec.getMessage()
    ]
    assert len(missing_records) == 1
    assert _snapshot_all_tables(env.pool) == before


# --- AST guard over AuctionBook ----------------------------------------------


def _is_pool_connection_call(expr: ast.expr) -> bool:
    return (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Attribute)
        and expr.func.attr == "connection"
        and isinstance(expr.func.value, ast.Attribute)
        and expr.func.value.attr == "_pool"
        and isinstance(expr.func.value.value, ast.Name)
        and expr.func.value.value.id == "self"
    )


def _is_transaction_call(expr: ast.expr, conn_name: str) -> bool:
    return (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Attribute)
        and expr.func.attr == "transaction"
        and isinstance(expr.func.value, ast.Name)
        and expr.func.value.id == conn_name
    )


def _calls_require_running(stmt: ast.stmt, conn_name: str) -> bool:
    return (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Call)
        and isinstance(stmt.value.func, ast.Name)
        and stmt.value.func.id == "_require_running"
        and len(stmt.value.args) == 1
        and not stmt.value.keywords
        and isinstance(stmt.value.args[0], ast.Name)
        and stmt.value.args[0].id == conn_name
    )


def _assert_auction_book_fence_guard(
    source: str,
    *,
    exempt: frozenset[str] = _EXEMPT_BOOK_METHODS,
) -> None:
    """Verify every public AuctionBook method either calls _require_running first in its transaction or is exempt."""
    tree = ast.parse(source)
    book_cls = next(
        (node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "AuctionBook"),
        None,
    )
    assert book_cls is not None, "AuctionBook class not found"

    public_methods: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {
        node.name: node
        for node in book_cls.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and not node.name.startswith("_")
    }
    stale = exempt - public_methods.keys()
    assert not stale, f"stale exempt methods not on AuctionBook: {sorted(stale)}"

    for name, fn in sorted(public_methods.items()):
        if name in exempt:
            calls_guard = any(
                isinstance(n, ast.Call)
                and isinstance(n.func, ast.Name)
                and n.func.id == "_require_running"
                for n in ast.walk(fn)
            )
            assert not calls_guard, f"exempt method {name!r} calls _require_running"
            continue

        tx_blocks: list[tuple[ast.With, str]] = []
        for node in ast.walk(fn):
            if not isinstance(node, ast.With):
                continue
            conn_name: str | None = None
            has_tx = False
            for item in node.items:
                if _is_pool_connection_call(item.context_expr):
                    assert isinstance(item.optional_vars, ast.Name), (
                        f"method {name!r} does not bind pool connection to a variable"
                    )
                    conn_name = item.optional_vars.id
                elif conn_name is not None and _is_transaction_call(item.context_expr, conn_name):
                    has_tx = True
            if conn_name is not None:
                assert has_tx, f"method {name!r} opens a connection without conn.transaction()"
                tx_blocks.append((node, conn_name))

        assert tx_blocks, f"non-exempt method {name!r} has no guarded transaction block"
        for with_node, conn_name in tx_blocks:
            assert with_node.body and _calls_require_running(with_node.body[0], conn_name), (
                f"non-exempt method {name!r} does not call _require_running({conn_name}) "
                "as the first statement of its transaction"
            )


def test_auction_book_ast_guard_covers_every_public_method_and_catches_unguarded_writers() -> None:
    """Every public AuctionBook method is guarded or exempt, and unguarded mutations fail the guard."""
    source = Path(book_mod.__file__).read_text(encoding="utf-8")
    _assert_auction_book_fence_guard(source)

    # A new public writing method that is neither guarded nor exempt fails the guard.
    new_writer_snippet = (
        "\n    def unguarded_write(self) -> None:\n"
        "        with self._pool.connection() as conn, conn.transaction():\n"
        '            conn.execute("UPDATE auction_orders SET updated_at = now()")\n'
    )
    with_new_writer = source + new_writer_snippet
    with pytest.raises(AssertionError, match="unguarded_write"):
        _assert_auction_book_fence_guard(with_new_writer)

    # A method that calls _require_running second instead of first fails the guard.
    late_guard_snippet = (
        "\n    def late_guarded_write(self) -> None:\n"
        "        with self._pool.connection() as conn, conn.transaction():\n"
        '            conn.execute("SELECT 1")\n'
        "            _require_running(conn)\n"
    )
    with_late_guard = source + late_guard_snippet
    with pytest.raises(AssertionError, match="late_guarded_write"):
        _assert_auction_book_fence_guard(with_late_guard)

    # Removing _require_running from an existing refusing method fails the guard.
    broken_existing = source.replace(
        "        with self._pool.connection() as conn, conn.transaction():\n"
        "            _require_running(conn)\n"
        "            existing = _select_order(conn, order_id)",
        "        with self._pool.connection() as conn, conn.transaction():\n"
        "            existing = _select_order(conn, order_id)",
        1,
    )
    assert broken_existing != source
    with pytest.raises(AssertionError, match="place_order"):
        _assert_auction_book_fence_guard(broken_existing)

    # A stale entry in the exempt list fails the guard.
    with pytest.raises(AssertionError, match="stale"):
        _assert_auction_book_fence_guard(source, exempt=_EXEMPT_BOOK_METHODS | {"removed_method"})


# --- Ledger worker over stopped book -----------------------------------------


class _SpyCreditStore:
    """Credit store wrapper that records every debit and credit call."""

    def __init__(self, inner: InMemoryStore) -> None:
        self._inner = inner
        self.debits: list[tuple[str, int, str, str, bool]] = []
        self.credits: list[tuple[str, int, str]] = []

    def debit_workspace_guarded(
        self,
        workspace_id: str,
        amount_microdollars: int,
        event_id: str,
        *,
        kind: str,
        remember_refusal: bool = False,
    ) -> str:
        self.debits.append((workspace_id, amount_microdollars, event_id, kind, remember_refusal))
        return self._inner.debit_workspace_guarded(
            workspace_id,
            amount_microdollars,
            event_id,
            kind=kind,
            remember_refusal=remember_refusal,
        )

    def credit_workspace_once(
        self,
        workspace_id: str,
        amount_microdollars: int,
        event_id: str,
    ) -> bool:
        self.credits.append((workspace_id, amount_microdollars, event_id))
        return self._inner.credit_workspace_once(workspace_id, amount_microdollars, event_id)

    @property
    def call_count(self) -> int:
        return len(self.debits) + len(self.credits)


def test_ledger_worker_does_not_call_credit_store_while_stopped_and_applies_once_after_clear(
    env: BookEnv,
) -> None:
    """While stopped, apply and drain never touch the credit store; once cleared, everything applies once."""
    store = InMemoryStore()
    buyer_user = store.ensure_user("u-buyer", "buyer@example.com", trial_credit_microdollars=0)
    buyer_ws = str(store.create_workspace(str(buyer_user.id), "ws-buyer", trial_credit_microdollars=0).id)
    assert store.credit_workspace_once(buyer_ws, 50_000_000, "seed-buyer") is True

    seller_user = store.ensure_user("u-seller", "seller@example.com", trial_credit_microdollars=0)
    seller_ws = str(store.create_workspace(str(seller_user.id), "ws-seller", trial_credit_microdollars=0).id)

    spy = _SpyCreditStore(store)
    book = env.book
    worker = AuctionLedgerWorker(book, StoreAuctionLedger(spy))

    book.add_grade("advanced")
    book.place_offer(
        offer_id="off-ledger",
        grade="advanced",
        owner=seller_ws,
        provider="prov-1",
        model="m/ledger",
        max_concurrency=10,
        limit_price=40_000_000,
    )
    book.resume_offer("off-ledger")

    # Order 1: settled in full so both a pending charge and a pending release wait in the outbox.
    book.place_order(
        order_id="ord-charge-release",
        grade="advanced",
        owner=buyer_ws,
        batch_id="batch-cr",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=5_000_000,
        lifetime_seconds=3600,
    )
    assert worker.apply("ord-charge-release").hold.applied == 1
    round_res = book.run_round("advanced")
    assert len(round_res.grants) == 1
    claimed = book.claim_grants("gw-1", limit=1, lease_seconds=300, order_id="ord-charge-release")
    assert len(claimed) == 1
    settled = book.settle_grant(
        claimed[0].grant_id,
        "gw-1",
        delivered_quantity=1,
        input_tokens=100_000,
        output_tokens=20_000,
        fee_bps=550,
    )
    assert settled.charged_microdollars > 0

    # Order 2: canceled after hold applied, leaving a pending release.
    book.place_order(
        order_id="ord-release",
        grade="advanced",
        owner=buyer_ws,
        batch_id="batch-rel",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=2_000_000,
        lifetime_seconds=3600,
    )
    assert worker.apply("ord-release").hold.applied == 1
    book.cancel_order("ord-release")

    # Order 3: newly placed, leaving a pending hold.
    book.place_order(
        order_id="ord-hold",
        grade="advanced",
        owner=buyer_ws,
        batch_id="batch-hold",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=3_000_000,
        lifetime_seconds=3600,
    )

    # Confirm all three kinds are pending before stopping.
    pending_before = book.pending_ledger_instructions(limit=50)
    assert {row.kind for row in pending_before} == {
        OutboxKind.HOLD,
        OutboxKind.CHARGE,
        OutboxKind.RELEASE,
    }

    spy.debits.clear()
    spy.credits.clear()
    _stop_book(env.pool)

    # While stopped, neither apply nor drain calls the credit store.
    for oid in ("ord-hold", "ord-charge-release", "ord-release"):
        with pytest.raises(BookStopped) as exc_info:
            worker.apply(oid)
        assert exc_info.value.reason == "stopped"
    with pytest.raises(BookStopped) as exc_info:
        worker.drain()
    assert exc_info.value.reason == "stopped"
    assert spy.call_count == 0

    # Clear the stop and apply everything once.
    _clear_stop(env.pool)
    first_apply = worker.apply("ord-hold")
    assert first_apply.hold.applied == 1
    assert first_apply.failed == 0

    drained = worker.drain()
    assert drained.charge.applied == 1
    assert drained.release.applied == 2
    assert drained.failed == 0

    assert len(spy.debits) == 1
    assert spy.debits[0][0] == buyer_ws
    assert spy.debits[0][1] == 3_000_000
    assert len(spy.credits) == 3

    # A second pass moves nothing and calls the credit store zero additional times.
    calls_after_first_pass = spy.call_count
    second_drain = worker.drain()
    assert second_drain.applied == 0
    assert second_drain.failed == 0
    for oid in ("ord-hold", "ord-charge-release", "ord-release"):
        assert worker.apply(oid).applied == 0
    assert spy.call_count == calls_after_first_pass
    assert book.pending_ledger_instructions(limit=50) == ()

    # Balances reflect the hold, charge, and releases accurately.
    charge_row = next(
        row for row in book.list_order_outbox("ord-charge-release") if row.kind is OutboxKind.CHARGE
    )
    assert live_credit_summary(seller_ws, store=store)["available"] == charge_row.provider_microdollars
    expected_buyer = 50_000_000 - 3_000_000 - settled.charged_microdollars
    assert live_credit_summary(buyer_ws, store=store)["available"] == expected_buyer
    env.assert_invariants()


class _StoppingCreditStore(_SpyCreditStore):
    """Credit store that stops the book right after its first debit."""

    def __init__(self, inner: InMemoryStore, pool: ConnectionPool[Any]) -> None:
        super().__init__(inner)
        self._pool = pool

    def debit_workspace_guarded(
        self,
        workspace_id: str,
        amount_microdollars: int,
        event_id: str,
        *,
        kind: str,
        remember_refusal: bool = False,
    ) -> str:
        answer = super().debit_workspace_guarded(
            workspace_id,
            amount_microdollars,
            event_id,
            kind=kind,
            remember_refusal=remember_refusal,
        )
        if len(self.debits) == 1:
            _stop_book(self._pool)
        return answer


def test_stop_during_a_drain_ends_it_at_once_and_debits_each_order_once_after_the_clear(
    env: BookEnv,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A stop during a drain is not the order's error, reaches no other order, and repeats no debit."""
    store = InMemoryStore()
    buyer_user = store.ensure_user("u-buyer", "buyer@example.com", trial_credit_microdollars=0)
    buyer_ws = str(store.create_workspace(str(buyer_user.id), "ws-buyer", trial_credit_microdollars=0).id)
    assert store.credit_workspace_once(buyer_ws, 50_000_000, "seed-buyer") is True
    spy = _StoppingCreditStore(store, env.pool)
    worker = AuctionLedgerWorker(env.book, StoreAuctionLedger(spy))
    env.book.add_grade("advanced")
    order_ids = ("ord-first", "ord-second", "ord-third")
    for order_id in order_ids:
        env.book.place_order(
            order_id=order_id,
            grade="advanced",
            owner=buyer_ws,
            batch_id=f"batch-{order_id}",
            limit_price=50_000_000,
            quantity=1,
            hold_microdollars=3_000_000,
            lifetime_seconds=3600,
        )

    with caplog.at_level("INFO"), pytest.raises(BookStopped) as exc_info:
        worker.drain()
    assert exc_info.value.reason == "stopped"
    assert spy.call_count == 1
    assert "auction_ledger." not in caplog.text

    _clear_stop(env.pool)
    assert len(env.book.pending_ledger_instructions(limit=50)) == len(order_ids)
    drained = worker.drain()
    assert drained.hold.applied == len(order_ids)
    assert drained.failed == 0
    assert live_credit_summary(buyer_ws, store=store)["available"] == 50_000_000 - 3 * 3_000_000
    env.assert_invariants()


# --- GatewayDesk freshness callback and BookStopped handling -----------------


def test_desk_register_order_freshness_callback_order_and_skip_on_existing(
    env: BookEnv,
) -> None:
    """A new order needs a verified book, checked after get_order/owner and before grade/index; a replay does not."""
    book = env.book
    book.add_grade("advanced")
    trace: list[str] = []

    class _TracingBook:
        def __init__(self, inner: AuctionBook) -> None:
            self._inner = inner

        def get_order(self, order_id: str) -> Order | None:
            trace.append("get_order")
            return self._inner.get_order(order_id)

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

    verify_error: list[Exception | None] = [BookStopped("unverified")]

    def _require_verified() -> None:
        trace.append("require_verified")
        if verify_error[0] is not None:
            raise verify_error[0]

    def _index_level(grade: str) -> int | None:
        trace.append(f"index:{grade}")
        return 500_000_000

    desk = GatewayDesk(
        book=_TracingBook(book),  # type: ignore[arg-type]
        pool=env.pool,
        apply_ledger=lambda oid: trace.append(f"ledger:{oid}"),
        index_level=_index_level,
        grades=("advanced",),
        fee_bps=550,
        require_verified=_require_verified,
    )

    # New order with an unknown grade still hits require_verified BEFORE grade and index checks.
    with pytest.raises(BookStopped) as exc_info:
        desk.register_order(
            order_id="ord-unverified",
            batch_id="batch-unverified",
            owner="ws-buyer",
            api_key_hash="k-1",
            grade="unknown-grade",
            limit_bps=10_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
            requests=[(100, 50)],
        )
    assert exc_info.value.reason == "unverified"
    assert trace == ["get_order", "require_verified", "get_order"]
    assert book.get_order("ord-unverified") is None

    # Any exception raised by require_verified propagates directly.
    trace.clear()
    verify_error[0] = RuntimeError("custom fence check failure")
    with pytest.raises(RuntimeError, match="custom fence check failure"):
        desk.register_order(
            order_id="ord-custom-err",
            batch_id="batch-custom-err",
            owner="ws-buyer",
            api_key_hash="k-1",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
            requests=[(100, 50)],
        )
    assert trace == ["get_order", "require_verified"]

    # When require_verified succeeds, it runs before index_level and places the order.
    trace.clear()
    verify_error[0] = None
    reg = desk.register_order(
        order_id="ord-ok",
        batch_id="batch-ok",
        owner="ws-buyer",
        api_key_hash="k-1",
        grade="advanced",
        limit_bps=10_000,
        lifetime_seconds=3600,
        on_deadline=OnDeadline.SPOT,
        requests=[(100, 50)],
    )
    assert reg.created is True
    assert trace[:3] == ["get_order", "require_verified", "index:advanced"]
    assert "ledger:ord-ok" in trace

    # A replay of the existing order is answered by an unverified book too; only
    # the ledger call it would have made for the waiting hold is left to a run.
    trace.clear()
    verify_error[0] = BookStopped("unverified")
    replayed = desk.register_order(
        order_id="ord-ok",
        batch_id="batch-ok",
        owner="ws-buyer",
        api_key_hash="k-1",
        grade="advanced",
        limit_bps=10_000,
        lifetime_seconds=3600,
        on_deadline=OnDeadline.SPOT,
        requests=[(100, 50)],
    )
    assert replayed.created is False
    assert replayed.order.state.status is OrderStatus.PENDING_NEW
    assert trace.count("require_verified") == 1
    assert "ledger:ord-ok" not in trace

    # Existing order owned by another workspace raises NotFoundError without calling require_verified.
    trace.clear()
    with pytest.raises(NotFoundError):
        desk.register_order(
            order_id="ord-ok",
            batch_id="batch-ok",
            owner="ws-other",
            api_key_hash="k-2",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
            requests=[(100, 50)],
        )
    assert trace == ["get_order"]


def test_desk_claim_grants_freshness_callback_and_other_methods_go_on_without_the_ledger(
    env: BookEnv,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """claim_grants needs a verified book; the other calls go on, and an unverified book moves no money."""
    book = env.book
    book.add_grade("advanced")
    book.place_offer(
        offer_id="off-1",
        grade="advanced",
        owner="ws-seller",
        provider="prov-1",
        model="m/1",
        max_concurrency=5,
        limit_price=40_000_000,
    )
    book.resume_offer("off-1")
    book.place_order(
        order_id="ord-claim",
        grade="advanced",
        owner="ws-buyer",
        batch_id="batch-claim",
        limit_price=50_000_000,
        quantity=2,
        hold_microdollars=1_000_000,
        lifetime_seconds=3600,
    )
    book.record_hold_result("ord-claim", refused=False)
    round_res = book.run_round("advanced")
    assert len(round_res.grants) == 1

    trace: list[str] = []

    class _TracingBook:
        def __init__(self, inner: AuctionBook) -> None:
            self._inner = inner

        def get_order(self, order_id: str) -> Order | None:
            trace.append("get_order")
            return self._inner.get_order(order_id)

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

    verify_error: list[Exception | None] = [BookStopped("unverified")]

    def _require_verified() -> None:
        trace.append("require_verified")
        if verify_error[0] is not None:
            raise verify_error[0]

    desk = GatewayDesk(
        book=_TracingBook(book),  # type: ignore[arg-type]
        pool=env.pool,
        apply_ledger=lambda oid: trace.append(f"ledger:{oid}"),
        index_level=lambda _g: 500_000_000,
        grades=("advanced",),
        fee_bps=550,
        require_verified=_require_verified,
    )

    # Invalid arguments fail with RuleError BEFORE require_verified runs.
    for kwargs in (
        {"order_id": "ord-claim", "gateway_id": "", "limit": 1, "lease_seconds": 60},
        {"order_id": "ord-claim", "gateway_id": "gw-1", "limit": 0, "lease_seconds": 60},
        {"order_id": "ord-claim", "gateway_id": "gw-1", "limit": 1, "lease_seconds": 0},
    ):
        trace.clear()
        with pytest.raises(RuleError):
            desk.claim_grants(**kwargs)  # type: ignore[arg-type]
        assert trace == []

    # Valid arguments for even a missing order hit require_verified BEFORE any read.
    trace.clear()
    with pytest.raises(BookStopped) as exc_info:
        desk.claim_grants(order_id="missing-order", gateway_id="gw-1", limit=1, lease_seconds=60)
    assert exc_info.value.reason == "unverified"
    assert trace == ["require_verified"]

    # When require_verified passes, claim_grants runs and claims the grant.
    trace.clear()
    verify_error[0] = None
    claimed = desk.claim_grants(order_id="ord-claim", gateway_id="gw-1", limit=1, lease_seconds=300)
    assert len(claimed) == 1
    assert trace[:2] == ["require_verified", "get_order"]
    grant = claimed[0].grant

    # Reading and renewing never ask whether the book is verified.
    verify_error[0] = BookStopped("unverified")
    trace.clear()
    assert desk.order_status(order_id="ord-claim", owner="ws-buyer").order_id == "ord-claim"
    assert desk.ready_orders(limit=10) == ()
    renewed = desk.renew_grant(grant_id=grant.grant_id, gateway_id="gw-1", lease_seconds=600)
    assert renewed.grant_id == grant.grant_id
    assert "require_verified" not in trace

    # Settling and canceling work on an unverified book, and their ledger
    # instructions wait in it: nothing is paid or given back until a run.
    caplog.set_level(logging.WARNING, logger="trusted_router.token_auction.gateway_desk")
    settled = desk.settle_grant(
        grant_id=grant.grant_id,
        gateway_id="gw-1",
        delivered_quantity=1,
        input_tokens=100,
        output_tokens=20,
        cached_tokens=0,
    )
    assert settled.grant.status is GrantStatus.SETTLED
    canceled = desk.cancel_order(order_id="ord-claim", owner="ws-buyer", api_key_hash="")
    assert canceled.state.status is OrderStatus.CANCELED
    assert trace.count("require_verified") == 2
    assert not [step for step in trace if step.startswith("ledger:")]
    assert [rec.getMessage() for rec in caplog.records] == [
        "auction_desk.ledger_waits order_id=ord-claim reason=unverified"
    ] * 2
    waiting = {row.kind for row in book.list_order_outbox("ord-claim") if row.applied_at is None}
    assert {OutboxKind.CHARGE, OutboxKind.RELEASE} <= waiting

    # A settlement reported again on a verified book applies them at once.
    verify_error[0] = None
    desk.settle_grant(
        grant_id=grant.grant_id,
        gateway_id="gw-1",
        delivered_quantity=1,
        input_tokens=100,
        output_tokens=20,
        cached_tokens=0,
    )
    assert "ledger:ord-claim" in trace


def test_desk_register_order_book_stopped_new_vs_replay_and_conflict_race(
    env: BookEnv,
) -> None:
    """register_order raises BookStopped for a new order and OrderOutcomeUnknown on replay or race."""
    book = env.book
    book.add_grade("advanced")

    desk = GatewayDesk(
        book=book,
        pool=env.pool,
        apply_ledger=lambda _oid: None,
        index_level=lambda _g: 500_000_000,
        grades=("advanced",),
        fee_bps=550,
    )

    # Case 1: first place_order hits a stopped book -> BookStopped, not OrderOutcomeUnknown.
    _stop_book(env.pool)
    with pytest.raises(BookStopped) as exc_info:
        desk.register_order(
            order_id="ord-new-stopped",
            batch_id="batch-new-stopped",
            owner="ws-buyer",
            api_key_hash="k-1",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
            requests=[(1_000, 100)],
        )
    assert exc_info.value.reason == "stopped"
    assert book.get_order("ord-new-stopped") is None

    # Case 2: replay of an existing order on a stopped book -> OrderOutcomeUnknown.
    _clear_stop(env.pool)
    placed = desk.register_order(
        order_id="ord-existing",
        batch_id="batch-existing",
        owner="ws-buyer",
        api_key_hash="k-1",
        grade="advanced",
        limit_bps=10_000,
        lifetime_seconds=3600,
        on_deadline=OnDeadline.SPOT,
        requests=[(1_000, 100)],
    )
    assert placed.created is True

    _stop_book(env.pool)
    with pytest.raises(OrderOutcomeUnknown) as replay_exc:
        desk.register_order(
            order_id="ord-existing",
            batch_id="batch-existing",
            owner="ws-buyer",
            api_key_hash="k-1",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
            requests=[(1_000, 100)],
        )
    assert replay_exc.value.order_id == "ord-existing"

    # Case 3: race where initial get_order saw None, first place_order raised ConflictError,
    # get_order then finds the order, and the replay place_order hits the stopped real book.
    _clear_stop(env.pool)

    class _RacingBook:
        def __init__(self, inner: AuctionBook) -> None:
            self._inner = inner
            self.get_calls = 0
            self.place_calls = 0

        def get_order(self, order_id: str) -> Order | None:
            self.get_calls += 1
            if self.get_calls == 1:
                return None
            return self._inner.get_order(order_id)

        def place_order(self, **kwargs: Any) -> Order:
            self.place_calls += 1
            if self.place_calls == 1:
                _stop_book(env.pool)
                raise ConflictError("concurrent registration")
            return self._inner.place_order(**kwargs)

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

    racing_book = _RacingBook(book)
    racing_desk = GatewayDesk(
        book=racing_book,  # type: ignore[arg-type]
        pool=env.pool,
        apply_ledger=lambda _oid: None,
        index_level=lambda _g: 500_000_000,
        grades=("advanced",),
        fee_bps=550,
    )
    with pytest.raises(OrderOutcomeUnknown) as race_exc:
        racing_desk.register_order(
            order_id="ord-existing",
            batch_id="batch-existing",
            owner="ws-buyer",
            api_key_hash="k-1",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
            requests=[(1_000, 100)],
        )
    assert race_exc.value.order_id == "ord-existing"
    assert racing_book.get_calls == 2
    assert racing_book.place_calls == 2


@pytest.mark.parametrize("refusal", ["unverified", "stopped"])
@pytest.mark.parametrize(
    "placed_by", ["the same workspace", "another workspace", "nobody", "unreadable"]
)
def test_desk_register_order_refused_while_another_call_places_the_order(
    env: BookEnv,
    refusal: str,
    placed_by: str,
) -> None:
    """A refusal reads as final, so it is only passed on when the order does not rest in the book."""
    book = env.book
    book.add_grade("advanced")

    def another_call() -> None:
        if placed_by == "nobody":
            return
        book.place_order(
            order_id="ord-raced",
            grade="advanced",
            owner="ws-other" if placed_by == "another workspace" else "ws-buyer",
            batch_id="batch-raced",
            limit_price=50_000_000,
            quantity=1,
            hold_microdollars=1_000_000,
            lifetime_seconds=3600,
        )

    class _RacingBook:
        def __init__(self) -> None:
            self.get_calls = 0

        def get_order(self, order_id: str) -> Order | None:
            self.get_calls += 1
            if self.get_calls > 1 and placed_by == "unreadable":
                raise RuntimeError("the book cannot be read")
            return book.get_order(order_id)

        def place_order(self, **kwargs: Any) -> Order:
            assert refusal == "stopped"
            another_call()
            _stop_book(env.pool)
            return book.place_order(**kwargs)

    def require_verified() -> None:
        if refusal == "unverified":
            another_call()
            raise BookStopped("unverified")

    racing = _RacingBook()
    desk = GatewayDesk(
        book=racing,  # type: ignore[arg-type]
        pool=env.pool,
        apply_ledger=lambda _oid: None,
        index_level=lambda _g: 500_000_000,
        grades=("advanced",),
        fee_bps=550,
        require_verified=require_verified,
    )
    may_rest = placed_by in {"the same workspace", "unreadable"}
    with pytest.raises(OrderOutcomeUnknown if may_rest else BookStopped) as raised:
        desk.register_order(
            order_id="ord-raced",
            batch_id="batch-raced",
            owner="ws-buyer",
            api_key_hash="k-1",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
            requests=[(1_000, 100)],
        )
    if isinstance(raised.value, BookStopped):
        assert raised.value.reason == refusal
    assert racing.get_calls == 2


# --- Internal routes and provider/console pages ------------------------------


def _pg_route_app(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[TestClient, Settings]:
    monkeypatch.setattr(
        service_mod,
        "token_index",
        SimpleNamespace(
            AS_OF_ISO=datetime.now(UTC).date().isoformat(),
            QUOTES={"A": {"value": 500}, "B": {"value": 133}},
        ),
    )
    settings = _make_settings(
        auction_enabled=True,
        auction_database_url=pg_dsn,
        auction_database_schema=scratch_schema,
        auction_grades="advanced,professional",
        auction_fee_bps=550,
        auction_overload_reports=2,
    )
    app = create_app(settings, configure_store_arg=False, init_observability=False)
    client = TestClient(app, raise_server_exceptions=False)
    service = get_auction_service(settings)
    service.apply_schema()
    with service.book_pool.connection() as conn, conn.transaction():
        conn.execute("UPDATE auction_fence SET verified_at = clock_timestamp()")
    return client, settings


def _assert_error(resp: Any, status_code: int, error_type: str) -> None:
    assert resp.status_code == status_code, resp.text
    payload = resp.json()
    assert payload["error"]["type"] == error_type, payload


def test_internal_routes_all_eight_against_stopped_real_book(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every internal auction route answers cleanly against a stopped real book."""
    client, settings = _pg_route_app(pg_dsn, scratch_schema, monkeypatch)
    service = get_auction_service(settings)

    buyer_ws, buyer_key = _seed_workspace_and_key(prefix="r8-buyer", credits=50_000_000)
    seller_ws, _ = _seed_workspace_and_key(prefix="r8-seller", credits=0)

    service.book.place_offer(
        offer_id="off-r8",
        grade="advanced",
        owner=seller_ws,
        provider="tinfoil",
        model="acme/r8-model",
        max_concurrency=10,
        limit_price=40_000_000,
    )
    service.book.resume_offer("off-r8")

    # Seed one claimed grant (ord-claimed), one offered grant (ord-ready), and one open order (ord-working).
    for oid, bid in (("ord-claimed", "batch-claimed"), ("ord-ready", "batch-ready")):
        r = client.post(
            "/internal/gateway/auction/orders/register",
            headers=_headers(),
            json={
                "order_id": oid,
                "batch_id": bid,
                "api_key_lookup_hash": buyer_key.lookup_hash,
                "grade": "advanced",
                "limit_bps": 10_000,
                "lifetime_seconds": 3600,
                "on_deadline": "spot",
                "requests": [[1_000, 100]],
            },
        )
        assert r.status_code == 200, r.text
    service.book.run_round("advanced", index_level=500_000_000)

    claim_resp = client.post(
        "/internal/gateway/auction/grants/claim",
        headers=_headers(),
        json={
            "order_id": "ord-claimed",
            "gateway_id": "pool:batch-claimed",
            "limit": 1,
            "lease_seconds": 300,
        },
    )
    assert claim_resp.status_code == 200, claim_resp.text
    claimed_grant_id = claim_resp.json()["data"]["grants"][0]["grant_id"]
    lease_before = service.book.get_grant(claimed_grant_id)
    assert lease_before is not None

    # Place one working order that has not cleared yet.
    r_work = client.post(
        "/internal/gateway/auction/orders/register",
        headers=_headers(),
        json={
            "order_id": "ord-working",
            "batch_id": "batch-working",
            "api_key_lookup_hash": buyer_key.lookup_hash,
            "grade": "advanced",
            "limit_bps": 10_000,
            "lifetime_seconds": 3600,
            "on_deadline": "spot",
            "requests": [[1_000, 100]],
        },
    )
    assert r_work.status_code == 200, r_work.text

    balance_before = live_credit_summary(buyer_ws, store=STORE)["available"]
    _stop_book(service.book_pool)

    # 1. orders/register (new order) -> 503 pool_unavailable.
    resp_reg = client.post(
        "/internal/gateway/auction/orders/register",
        headers=_headers(),
        json={
            "order_id": "ord-stopped-new",
            "batch_id": "batch-stopped-new",
            "api_key_lookup_hash": buyer_key.lookup_hash,
            "grade": "advanced",
            "limit_bps": 10_000,
            "lifetime_seconds": 3600,
            "on_deadline": "spot",
            "requests": [[1_000, 100]],
        },
    )
    _assert_error(resp_reg, 503, ERROR_TYPE_POOL_UNAVAILABLE)
    assert service.book.get_order("ord-stopped-new") is None
    assert live_credit_summary(buyer_ws, store=STORE)["available"] == balance_before

    # 2. orders/cancel (working order) -> 503 pool_unavailable.
    resp_cancel = client.post(
        "/internal/gateway/auction/orders/cancel",
        headers=_headers(),
        json={"order_id": "ord-working", "api_key_lookup_hash": buyer_key.lookup_hash},
    )
    _assert_error(resp_cancel, 503, ERROR_TYPE_POOL_UNAVAILABLE)
    working_after = service.book.get_order("ord-working")
    assert working_after is not None and working_after.state.status is OrderStatus.NEW

    # 3. orders/status -> 200 (reader works while stopped).
    resp_status = client.post(
        "/internal/gateway/auction/orders/status",
        headers=_headers(),
        json={"order_id": "ord-working", "api_key_lookup_hash": buyer_key.lookup_hash},
    )
    assert resp_status.status_code == 200, resp_status.text
    assert resp_status.json()["data"]["status"] == "new"

    # 4. orders/ready -> 200 (reader works while stopped).
    resp_ready = client.post(
        "/internal/gateway/auction/orders/ready",
        headers=_headers(),
        json={"limit": 10},
    )
    assert resp_ready.status_code == 200, resp_ready.text
    assert [row["order_id"] for row in resp_ready.json()["data"]["orders"]] == ["ord-ready"]

    # 5. grants/claim -> 503 pool_unavailable.
    resp_claim = client.post(
        "/internal/gateway/auction/grants/claim",
        headers=_headers(),
        json={
            "order_id": "ord-ready",
            "gateway_id": "pool:batch-ready",
            "limit": 1,
            "lease_seconds": 300,
        },
    )
    _assert_error(resp_claim, 503, ERROR_TYPE_POOL_UNAVAILABLE)
    ready_grants = service.book.list_order_grants("ord-ready")
    assert len(ready_grants) == 1 and ready_grants[0].status is GrantStatus.OFFERED

    # 6. grants/renew -> 503 pool_unavailable.
    resp_renew = client.post(
        "/internal/gateway/auction/grants/renew",
        headers=_headers(),
        json={
            "grant_id": claimed_grant_id,
            "gateway_id": "pool:batch-claimed",
            "lease_seconds": 600,
        },
    )
    _assert_error(resp_renew, 503, ERROR_TYPE_POOL_UNAVAILABLE)
    lease_after = service.book.get_grant(claimed_grant_id)
    assert lease_after is not None and lease_after.lease_expires_at == lease_before.lease_expires_at

    # 7. grants/settle -> 503 pool_unavailable.
    resp_settle = client.post(
        "/internal/gateway/auction/grants/settle",
        headers=_headers(),
        json={
            "grant_id": claimed_grant_id,
            "gateway_id": "pool:batch-claimed",
            "delivered_quantity": 1,
            "input_tokens": 100,
            "output_tokens": 50,
            "cached_tokens": 0,
        },
    )
    _assert_error(resp_settle, 503, ERROR_TYPE_POOL_UNAVAILABLE)
    settled_after = service.book.get_grant(claimed_grant_id)
    assert settled_after is not None and settled_after.status is GrantStatus.CLAIMED

    # 8. grants/overload -> 200 (recording failure reports and pausing an offer still work while stopped).
    for _ in range(2):
        resp_overload = client.post(
            "/internal/gateway/auction/grants/overload",
            headers=_headers(),
            json={
                "grant_id": claimed_grant_id,
                "gateway_id": "pool:batch-claimed",
                "status_code": 503,
                "detail": "overloaded",
            },
        )
        assert resp_overload.status_code == 200, resp_overload.text
        assert resp_overload.json()["data"]["offer_paused"] is True
    offer_after = service.book.get_offer("off-r8")
    assert offer_after is not None and offer_after.status is OfferStatus.PAUSED

    # All three BookStopped reasons map to 503 pool_unavailable just like AuctionUnavailable.
    for reason in ("stopped", "unverified", "missing"):
        with pytest.raises(Exception) as exc_info:
            with _map_auction_errors():
                raise BookStopped(reason)
        http_exc = exc_info.value
        assert getattr(http_exc, "status_code", None) == 503
        assert getattr(http_exc, "detail", None)["error"]["type"] == ERROR_TYPE_POOL_UNAVAILABLE


def test_internal_routes_unverified_book_refuses_register_and_claim_without_side_effects(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A book that no run has verified refuses new registrations and claims with 503 pool_unavailable and zero side effects."""
    client, settings = _pg_route_app(pg_dsn, scratch_schema, monkeypatch)
    service = get_auction_service(settings)

    buyer_ws, buyer_key = _seed_workspace_and_key(prefix="unv-buyer", credits=20_000_000)
    seller_ws, _ = _seed_workspace_and_key(prefix="unv-seller", credits=0)

    service.book.place_offer(
        offer_id="off-unv",
        grade="advanced",
        owner=seller_ws,
        provider="tinfoil",
        model="acme/unv-model",
        max_concurrency=5,
        limit_price=40_000_000,
    )
    service.book.resume_offer("off-unv")
    service.book.place_order(
        order_id="ord-has-grant",
        grade="advanced",
        owner=buyer_ws,
        batch_id="batch-has-grant",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=1_000_000,
        lifetime_seconds=3600,
    )
    service.book.record_hold_result("ord-has-grant", refused=False)
    round_res = service.book.run_round("advanced")
    assert len(round_res.grants) == 1
    grant_before = round_res.grants[0]

    with service.book_pool.connection() as conn, conn.transaction():
        conn.execute("UPDATE auction_fence SET verified_at = NULL")

    balance_before = live_credit_summary(buyer_ws, store=STORE)["available"]
    resp_reg = client.post(
        "/internal/gateway/auction/orders/register",
        headers=_headers(),
        json={
            "order_id": "ord-unv-new",
            "batch_id": "batch-unv-new",
            "api_key_lookup_hash": buyer_key.lookup_hash,
            "grade": "advanced",
            "limit_bps": 10_000,
            "lifetime_seconds": 3600,
            "on_deadline": "spot",
            "requests": [[1_000, 100]],
        },
    )
    _assert_error(resp_reg, 503, ERROR_TYPE_POOL_UNAVAILABLE)
    assert service.book.get_order("ord-unv-new") is None
    assert service.book.list_order_outbox("ord-unv-new") == ()
    assert live_credit_summary(buyer_ws, store=STORE)["available"] == balance_before

    resp_claim = client.post(
        "/internal/gateway/auction/grants/claim",
        headers=_headers(),
        json={
            "order_id": "ord-has-grant",
            "gateway_id": "pool:batch-has-grant",
            "limit": 1,
            "lease_seconds": 300,
        },
    )
    _assert_error(resp_claim, 503, ERROR_TYPE_POOL_UNAVAILABLE)
    assert service.book.get_grant(grant_before.grant_id) == grant_before

    # The missing verification was the only reason: with one, the same claim is answered.
    with service.book_pool.connection() as conn, conn.transaction():
        conn.execute("UPDATE auction_fence SET verified_at = clock_timestamp()")
    verified_claim = client.post(
        "/internal/gateway/auction/grants/claim",
        headers=_headers(),
        json={
            "order_id": "ord-has-grant",
            "gateway_id": "pool:batch-has-grant",
            "limit": 1,
            "lease_seconds": 300,
        },
    )
    assert verified_claim.status_code == 200, verified_claim.text
    assert service.book.get_grant(grant_before.grant_id) != grant_before


@pytest.mark.parametrize(
    ("fence_sql", "sends"),
    [
        ("UPDATE auction_fence SET verified_at = clock_timestamp()", True),
        ("UPDATE auction_fence SET verified_at = NULL", False),
        ("UPDATE auction_fence SET verified_at = clock_timestamp() - interval '11 minutes'", False),
        (
            "UPDATE auction_fence SET verified_at = clock_timestamp(),"
            " stopped_at = clock_timestamp(), stop_reason = 'operator', stop_ledger_mark = 1",
            False,
        ),
        ("DROP TABLE auction_fence", False),
    ],
)
def test_the_service_sends_pause_emails_only_for_a_verified_book(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    fence_sql: str,
    sends: bool,
) -> None:
    """A book that was put back may have lost the record of an email it has sent."""
    _client, settings = _pg_route_app(pg_dsn, scratch_schema, monkeypatch)
    service = get_auction_service(settings)
    announced: list[str] = []

    class _Watch:
        def announce_offer(self, offer_id: str, _announce: Any) -> bool:
            announced.append(offer_id)
            return True

        def announce_unsent(self, _announce: Any) -> int:
            announced.append("unsent")
            return 1

    monkeypatch.setattr(overload_mod, "email_delivery_available", lambda _settings: True)
    monkeypatch.setattr(auction_routes_mod, "_overload_watch", lambda _settings, _service: _Watch())
    with service.book_pool.connection() as conn, conn.transaction():
        conn.execute(fence_sql)

    auction_routes_mod._reset_announce_sweep_for_tests()
    with caplog.at_level("INFO"):
        auction_routes_mod._announce_pause(settings, service, "off-paused")
        auction_routes_mod._announce_unsent_pauses(settings, service)
    auction_routes_mod._reset_announce_sweep_for_tests()
    assert announced == (["off-paused", "unsent"] if sends else [])
    assert "auction.announce" not in caplog.text


def test_internal_routes_replayed_register_on_stopped_book_answers_service_unavailable(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Replaying an existing order registration while the book is stopped answers 503 service_unavailable."""
    client, settings = _pg_route_app(pg_dsn, scratch_schema, monkeypatch)
    service = get_auction_service(settings)
    _, buyer_key = _seed_workspace_and_key(prefix="rep-buyer", credits=20_000_000)

    body = {
        "order_id": "ord-replay-stopped",
        "batch_id": "batch-replay-stopped",
        "api_key_lookup_hash": buyer_key.lookup_hash,
        "grade": "advanced",
        "limit_bps": 10_000,
        "lifetime_seconds": 3600,
        "on_deadline": "spot",
        "requests": [[1_000, 100]],
    }
    first = client.post(
        "/internal/gateway/auction/orders/register",
        headers=_headers(),
        json=body,
    )
    assert first.status_code == 200, first.text
    assert first.json()["data"]["created"] is True

    _stop_book(service.book_pool)
    replayed = client.post(
        "/internal/gateway/auction/orders/register",
        headers=_headers(),
        json=body,
    )
    _assert_error(replayed, 503, ErrorType.SERVICE_UNAVAILABLE)


def test_provider_and_console_portal_handle_stopped_book(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Provider turning an offer on while stopped gets 503 unavailable, pausing works, and portal treats BookStopped as unavailable."""
    settings = _make_settings(
        auction_enabled=True,
        auction_selling_providers="chutes",
        auction_database_url=pg_dsn,
        auction_database_schema=scratch_schema,
        auction_grades="advanced,professional,efficient",
        auction_index_max_age_days=365,
    )
    app = create_app(settings, configure_store_arg=False, init_observability=False)
    client = TestClient(app, raise_server_exceptions=False)
    service = get_auction_service(settings)
    service.apply_schema()

    suffix = uuid.uuid4().hex[:10]
    user = STORE.ensure_user(
        f"ops-{suffix}@chutes.example",
        email=f"ops-{suffix}@chutes.example",
        trial_credit_microdollars=0,
    )
    raw_session, _ = STORE.create_auth_session(
        user_id=user.id,
        provider="email",
        label=f"ops-{suffix}@chutes.example",
        ttl_seconds=3600,
    )
    client.cookies.set("tr_session", raw_session)
    STORE.grant_provider_access(user.id, "chutes", role="admin")
    ws = STORE.list_workspaces_for_user(user.id)[0]

    # Fetch real CSRF token from the offers page.
    r_offers = client.get("/provider/chutes/offers")
    assert r_offers.status_code == 200
    soup = BeautifulSoup(r_offers.text, "html.parser")
    create_form = soup.find("form", attrs={"action": "/provider/chutes/offers"})
    assert create_form is not None
    tok_el = create_form.find("input", attrs={"name": "csrf_token"})
    assert tok_el is not None
    csrf_token = str(tok_el["value"])

    # Create two offers while running: one stays paused, one becomes live.
    r_create = client.post(
        "/provider/chutes/offers",
        data={
            "csrf_token": csrf_token,
            "choice": "advanced|moonshotai/kimi-k3",
            "limit_kind": "percent",
            "limit_percent": "85",
            "max_concurrency": "10",
            "workspace_id": ws.id,
        },
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert r_create.status_code == 303
    r_after = client.get("/provider/chutes/offers")
    match = re.search(r'/provider/chutes/offers/([^/"]+)/turn-on', r_after.text)
    assert match is not None
    paused_offer_id = match.group(1)

    service.book.place_offer(
        offer_id=f"offer_live_{suffix}",
        grade="advanced",
        owner=ws.id,
        provider="chutes",
        model="z-ai/glm-5.2",
        max_concurrency=5,
        limit_price=40_000_000,
    )
    service.book.resume_offer(f"offer_live_{suffix}")
    live_offer_id = f"offer_live_{suffix}"

    _stop_book(service.book_pool)

    # Turning a paused offer on while stopped returns the page's usual 503 unavailable answer.
    r_turn_on = client.post(
        f"/provider/chutes/offers/{paused_offer_id}/turn-on",
        data={"csrf_token": csrf_token},
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert r_turn_on.status_code == 503, r_turn_on.text
    assert r_turn_on.headers.get("retry-after") == "30"
    assert "Pool is temporarily unavailable" in r_turn_on.text
    still_paused = service.book.get_offer(paused_offer_id)
    assert still_paused is not None and still_paused.status is OfferStatus.PAUSED

    # Pausing a live offer while stopped still works.
    r_pause = client.post(
        f"/provider/chutes/offers/{live_offer_id}/pause",
        data={"csrf_token": csrf_token},
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert r_pause.status_code == 303, r_pause.text
    assert r_pause.headers["location"] == "/provider/chutes/offers?saved=paused"
    now_paused = service.book.get_offer(live_offer_id)
    assert now_paused is not None and now_paused.status is OfferStatus.PAUSED

    # Console orders page still loads while stopped (read-only), and renders the 503 page if BookStopped is raised.
    assert client.get("/console/pool").status_code == 200
    monkeypatch.setattr(
        pool_portal,
        "pool_exchange",
        lambda _cfg: (_ for _ in ()).throw(BookStopped("stopped")),
    )
    r_console_stopped = client.get("/console/pool")
    assert r_console_stopped.status_code == 503
    assert r_console_stopped.headers.get("retry-after") == "30"
    r_provider_stopped = client.get("/provider/chutes/offers")
    assert r_provider_stopped.status_code == 503
    assert r_provider_stopped.headers.get("retry-after") == "30"

    assert BookStopped in pool_portal.UNAVAILABLE_ERRORS
    for reason in ("stopped", "unverified", "missing"):
        with pytest.raises(pool_portal.PoolUnavailableError) as exc_info:
            pool_portal.call_exchange(
                lambda r=reason: (_ for _ in ()).throw(BookStopped(r))  # type: ignore[misc]
            )
        assert exc_info.value.status_code == 503
        assert exc_info.value.headers == {"Retry-After": "30"}
