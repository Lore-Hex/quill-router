"""End-to-end PostgreSQL tests for the exchange restore fence."""

from __future__ import annotations

import logging
import os
import threading
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import psycopg
import pytest
from psycopg import sql
from psycopg_pool import ConnectionPool

import trusted_router.token_auction.book as book_mod
import trusted_router.token_auction.fence_cli as fence_cli
import trusted_router.token_auction.service as service_mod
from tests.patience import HANG
from trusted_router.config import Settings
from trusted_router.storage import InMemoryStore
from trusted_router.token_auction.book import BookStopped
from trusted_router.token_auction.fence import FenceOutcome, FenceReport
from trusted_router.token_auction.gateway_desk import OrderOutcomeUnknown, desk_for
from trusted_router.token_auction.lifecycle import GrantStatus, OnDeadline, OrderStatus
from trusted_router.token_auction.service import AuctionService, build_auction_service
from trusted_router.typed_balance import live_credit_summary

# Pool's money path with made-up sellers: see pool_sells_any_model in tests/conftest.py.
pytestmark = pytest.mark.usefixtures("pool_sells_any_model")

_TABLES_PARENT_FIRST: tuple[str, ...] = (
    "auction_book_identity",
    "auction_fence",
    "auction_grades",
    "auction_offers",
    "auction_orders",
    "auction_order_registrations",
    "auction_clears",
    "auction_grants",
    "auction_grant_usage",
    "auction_ledger_outbox",
    "auction_events",
    "auction_overload_reports",
    "auction_overload_pauses",
    "auction_overload_pause_emails",
)

_IDENTITY_COLUMNS: dict[str, str] = {
    "auction_clears": "clear_id",
    "auction_ledger_outbox": "outbox_id",
    "auction_events": "event_id",
    "auction_overload_reports": "report_id",
    "auction_overload_pauses": "pause_id",
}


@pytest.fixture(autouse=True)
def _plain_holds(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests follow the book's money with made-up API key ids, which a
    key hold would refuse as unknown keys. They run with key holds off
    (TR_AUCTION_KEY_BUDGETS=false, the setting's way back). Key holds are
    covered in tests/test_pool_key_budget_worker.py,
    tests/conformance/test_pool_key_budgets.py and the routes tests."""
    monkeypatch.setenv("TR_AUCTION_KEY_BUDGETS", "false")


@pytest.fixture(scope="module")
def pg_dsn() -> str:
    dsn = os.environ.get("TR_CONFORMANCE_POSTGRES_DSN")
    if not dsn:
        pytest.skip("set TR_CONFORMANCE_POSTGRES_DSN to run PostgreSQL end-to-end fence tests")
    return dsn


@pytest.fixture(scope="module")
def admin_conn(pg_dsn: str) -> Iterator[psycopg.Connection[Any]]:
    with psycopg.connect(pg_dsn, autocommit=True) as conn:
        yield conn


@pytest.fixture()
def scratch_schema(admin_conn: psycopg.Connection[Any]) -> Iterator[str]:
    schema = f"auction_fence_e2e_{uuid.uuid4().hex[:16]}"
    try:
        yield schema
    finally:
        admin_conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))


@pytest.fixture()
def backup_schema(admin_conn: psycopg.Connection[Any]) -> Iterator[str]:
    schema = f"auction_fence_bak_{uuid.uuid4().hex[:16]}"
    try:
        yield schema
    finally:
        admin_conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))


def _patch_fresh_index(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        service_mod,
        "token_index",
        SimpleNamespace(
            AS_OF_ISO=datetime.now(UTC).date().isoformat(),
            QUOTES={"A": {"value": 500}, "B": {"value": 133}, "C": {"value": 30}},
        ),
    )


def _seed_workspaces(store: InMemoryStore, *, buyer_credits: int = 50_000_000) -> tuple[str, str]:
    buyer_user = store.ensure_user("u-e2e-buyer", "e2e-buyer@example.com")
    buyer_ws = store.create_workspace(
        str(buyer_user.id), "e2e-buyer-ws", trial_credit_microdollars=0
    )
    buyer_id = str(buyer_ws.id)
    assert store.credit_workspace_once(buyer_id, buyer_credits, "seed-e2e-buyer") is True

    seller_user = store.ensure_user("u-e2e-seller", "e2e-seller@example.com")
    seller_ws = store.create_workspace(
        str(seller_user.id), "e2e-seller-ws", trial_credit_microdollars=0
    )
    return buyer_id, str(seller_ws.id)


def _make_cfg(pg_dsn: str, schema: str, *, grades: str = "advanced") -> Settings:
    return Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url=pg_dsn,
        auction_database_schema=schema,
        auction_grades=grades,
        auction_fee_bps=550,
    )


def _snapshot_all_tables(pool: ConnectionPool[Any]) -> dict[str, list[str]]:
    """Read every row of every base table in the current schema."""
    with pool.connection() as conn, conn.transaction():
        rows = conn.execute(
            """
            SELECT table_name
            FROM information_schema.tables
            WHERE table_schema = current_schema()
              AND table_type = 'BASE TABLE'
            ORDER BY table_name
            """
        ).fetchall()
        table_names = [str(row[0]) for row in rows]
        assert frozenset(table_names) == frozenset(_TABLES_PARENT_FIRST)
        snapshot: dict[str, list[str]] = {}
        for name in table_names:
            table_rows = conn.execute(
                sql.SQL("SELECT row_to_json(t)::text FROM {} AS t").format(sql.Identifier(name))
            ).fetchall()
            snapshot[name] = sorted(str(row[0]) for row in table_rows)
        return snapshot


def _copy_book_aside(
    admin_conn: psycopg.Connection[Any],
    *,
    source_schema: str,
    backup_schema: str,
) -> None:
    """Copy every book table into ``backup_schema`` using ``CREATE TABLE ... AS``."""
    admin_conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(backup_schema)))
    rows = admin_conn.execute(
        """
        SELECT table_name
        FROM information_schema.tables
        WHERE table_schema = %s AND table_type = 'BASE TABLE'
        ORDER BY table_name
        """,
        [source_schema],
    ).fetchall()
    assert frozenset(str(r[0]) for r in rows) == frozenset(_TABLES_PARENT_FIRST)
    for table in _TABLES_PARENT_FIRST:
        admin_conn.execute(
            sql.SQL("CREATE TABLE {}.{} AS TABLE {}.{}").format(
                sql.Identifier(backup_schema),
                sql.Identifier(table),
                sql.Identifier(source_schema),
                sql.Identifier(table),
            )
        )


def _restore_book_from_copy(
    pool: ConnectionPool[Any],
    *,
    target_schema: str,
    backup_schema: str,
    include_fence: bool,
) -> None:
    """Write copied tables back with triggers disabled and restore identity sequences."""
    tables = (
        _TABLES_PARENT_FIRST
        if include_fence
        else tuple(t for t in _TABLES_PARENT_FIRST if t != "auction_fence")
    )
    with pool.connection() as conn, conn.transaction():
        for table in tables:
            conn.execute(
                sql.SQL("ALTER TABLE {}.{} DISABLE TRIGGER USER").format(
                    sql.Identifier(target_schema),
                    sql.Identifier(table),
                )
            )
        for table in reversed(tables):
            conn.execute(
                sql.SQL("DELETE FROM {}.{}").format(
                    sql.Identifier(target_schema),
                    sql.Identifier(table),
                )
            )
        for table in tables:
            if table in _IDENTITY_COLUMNS:
                conn.execute(
                    sql.SQL("INSERT INTO {}.{} OVERRIDING SYSTEM VALUE SELECT * FROM {}.{}").format(
                        sql.Identifier(target_schema),
                        sql.Identifier(table),
                        sql.Identifier(backup_schema),
                        sql.Identifier(table),
                    )
                )
            else:
                conn.execute(
                    sql.SQL("INSERT INTO {}.{} SELECT * FROM {}.{}").format(
                        sql.Identifier(target_schema),
                        sql.Identifier(table),
                        sql.Identifier(backup_schema),
                        sql.Identifier(table),
                    )
                )
        for table in tables:
            conn.execute(
                sql.SQL("ALTER TABLE {}.{} ENABLE TRIGGER USER").format(
                    sql.Identifier(target_schema),
                    sql.Identifier(table),
                )
            )
        for table, column in _IDENTITY_COLUMNS.items():
            qualified = f'"{target_schema}"."{table}"'
            max_row = conn.execute(
                sql.SQL("SELECT MAX({}) FROM {}.{}").format(
                    sql.Identifier(column),
                    sql.Identifier(target_schema),
                    sql.Identifier(table),
                )
            ).fetchone()
            assert max_row is not None
            max_val = max_row[0]
            if max_val is None:
                conn.execute(
                    "SELECT setval(pg_get_serial_sequence(%s, %s), 1, false)",
                    [qualified, column],
                )
            else:
                conn.execute(
                    "SELECT setval(pg_get_serial_sequence(%s, %s), %s, true)",
                    [qualified, column, int(max_val)],
                )


def _balances(store: InMemoryStore, buyer_id: str, seller_id: str) -> dict[str, int]:
    buyer_summary = live_credit_summary(buyer_id, store=store)
    seller_summary = live_credit_summary(seller_id, store=store)
    assert buyer_summary is not None and seller_summary is not None
    return {
        "buyer": int(buyer_summary["available"]),
        "seller": int(seller_summary["available"]),
    }


def _run_market_through_settlement_then_restore(
    *,
    pg_dsn: str,
    admin_conn: psycopg.Connection[Any],
    scratch_schema: str,
    backup_schema: str,
    monkeypatch: pytest.MonkeyPatch,
    include_fence: bool,
) -> tuple[
    Settings,
    AuctionService,
    InMemoryStore,
    str,
    str,
    list[datetime],
    str,
    int,
]:
    """Run an order through hold, clear, claim, settle and payment, then restore the earlier book."""
    _patch_fresh_index(monkeypatch)
    db_now = [datetime(2030, 6, 1, 12, 0, 0, tzinfo=UTC)]
    monkeypatch.setattr(book_mod, "_clock_timestamp", lambda _conn: db_now[0])

    store = InMemoryStore()
    buyer_id, seller_id = _seed_workspaces(store)
    cfg = _make_cfg(pg_dsn, scratch_schema)
    service = build_auction_service(cfg, store=store)
    service.apply_schema()

    # First tick verifies the book so desk operations are allowed.
    first_tick = service.tick(budget_seconds=40.0)
    assert first_tick.error_count == 0
    assert first_tick.fence == FenceReport(outcome=FenceOutcome.OPEN, book_mark=1, ledger_mark=1)

    service.book.place_offer(
        offer_id="off-e2e",
        grade="advanced",
        owner=seller_id,
        provider="tinfoil",
        model="m/e2e",
        limit_price=40_000_000,
        max_concurrency=10,
    )
    service.book.resume_offer("off-e2e")

    desk = desk_for(service)
    # Seed one order that will stay offered and one that will stay claimed in the backup snapshot.
    for oid, bid in (("ord-offered", "batch-offered"), ("ord-claimed", "batch-claimed")):
        reg = desk.register_order(
            order_id=oid,
            batch_id=bid,
            owner=buyer_id,
            api_key_hash="k-buyer",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=7200,
            on_deadline=OnDeadline.SPOT,
            requests=[(200_000, 40_000)],
        )
        assert reg.order.state.status is OrderStatus.NEW

    db_now[0] = datetime(2030, 6, 1, 12, 1, 0, tzinfo=UTC)
    second_tick = service.tick(budget_seconds=40.0)
    assert second_tick.error_count == 0
    assert second_tick.fence == FenceReport(outcome=FenceOutcome.OPEN, book_mark=2, ledger_mark=2)

    claimed_seed = desk.claim_grants(
        order_id="ord-claimed",
        gateway_id="gw-claimed",
        limit=1,
        lease_seconds=3600,
    )
    assert len(claimed_seed) == 1
    claimed_grant_id = claimed_seed[0].grant.grant_id

    # Register the main order so its hold is debited and it waits open in the book.
    reg_main = desk.register_order(
        order_id="ord-main",
        batch_id="batch-main",
        owner=buyer_id,
        api_key_hash="k-buyer",
        grade="advanced",
        limit_bps=10_000,
        lifetime_seconds=7200,
        on_deadline=OnDeadline.SPOT,
        requests=[(200_000, 40_000)],
    )
    assert reg_main.created is True
    assert reg_main.order.state.status is OrderStatus.NEW
    assert _balances(store, buyer_id, seller_id)["seller"] == 0

    # Copy every book table aside before clearing and settling ord-main.
    _copy_book_aside(admin_conn, source_schema=scratch_schema, backup_schema=backup_schema)
    expected_restored_tables = _snapshot_all_tables(service.book_pool)

    # Clear, claim, and settle ord-main; the provider is paid in the credit store.
    db_now[0] = datetime(2030, 6, 1, 12, 2, 0, tzinfo=UTC)
    clear_tick = service.tick(budget_seconds=40.0)
    assert clear_tick.error_count == 0
    assert clear_tick.fence == FenceReport(outcome=FenceOutcome.OPEN, book_mark=3, ledger_mark=3)
    assert clear_tick.rounds[0].grants == 1

    claimed_main = desk.claim_grants(
        order_id="ord-main",
        gateway_id="gw-main",
        limit=1,
        lease_seconds=3600,
    )
    assert len(claimed_main) == 1
    first_grant_id = claimed_main[0].grant.grant_id

    settled_main = desk.settle_grant(
        grant_id=first_grant_id,
        gateway_id="gw-main",
        delivered_quantity=1,
        input_tokens=100_000,
        output_tokens=20_000,
        cached_tokens=0,
    )
    provider_paid = settled_main.provider_microdollars
    assert provider_paid > 0
    assert _balances(store, buyer_id, seller_id)["seller"] == provider_paid
    filled_main = service.book.get_order("ord-main")
    assert filled_main is not None and filled_main.state.status is OrderStatus.FILLED

    # Put the exchange database back to the earlier copy (the credit store does not go back).
    _restore_book_from_copy(
        service.book_pool,
        target_schema=scratch_schema,
        backup_schema=backup_schema,
        include_fence=include_fence,
    )

    # Confirm the database really holds the earlier book.
    restored_main = service.book.get_order("ord-main")
    assert restored_main is not None
    assert restored_main.state.status is OrderStatus.NEW
    assert restored_main.state.open == 1
    assert service.book.list_order_grants("ord-main") == ()
    assert service.book.get_grant(first_grant_id) is None
    restored_tables = _snapshot_all_tables(service.book_pool)
    for table_name in _TABLES_PARENT_FIRST:
        if table_name == "auction_fence" and not include_fence:
            continue
        assert restored_tables[table_name] == expected_restored_tables[table_name]

    return cfg, service, store, buyer_id, seller_id, db_now, claimed_grant_id, provider_paid


def test_e2e_restore_stops_book_prevents_double_payment_and_recovers_after_clear(
    pg_dsn: str,
    admin_conn: psycopg.Connection[Any],
    scratch_schema: str,
    backup_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Restoring the exchange database stops the book, freezes balances and rows, and recovers after clear."""
    cfg, service, store, buyer_id, seller_id, db_now, claimed_grant_id, provider_paid = (
        _run_market_through_settlement_then_restore(
            pg_dsn=pg_dsn,
            admin_conn=admin_conn,
            scratch_schema=scratch_schema,
            backup_schema=backup_schema,
            monkeypatch=monkeypatch,
            include_fence=True,
        )
    )
    try:
        balances_before = _balances(store, buyer_id, seller_id)
        assert balances_before["seller"] == provider_paid
        tables_before_first_tick = _snapshot_all_tables(service.book_pool)

        # First tick after restore notices the credit store is ahead (3 > 2) and stops the book.
        db_now[0] = datetime(2030, 6, 1, 12, 3, 0, tzinfo=UTC)
        stop_tick = service.tick(budget_seconds=40.0)
        assert stop_tick.all_failed is True
        assert stop_tick.error_count == 3
        assert stop_tick.fence == FenceReport(
            outcome=FenceOutcome.STOPPED,
            book_mark=2,
            ledger_mark=3,
            stop_reason="restored",
        )
        assert stop_tick.resting is not None
        assert _balances(store, buyer_id, seller_id) == balances_before

        # Only auction_fence and auction_events changed when recording the stop.
        tables_after_stop = _snapshot_all_tables(service.book_pool)
        for table_name in _TABLES_PARENT_FIRST:
            if table_name in {"auction_fence", "auction_events"}:
                continue
            assert tables_after_stop[table_name] == tables_before_first_tick[table_name]

        # Several further ticks and every desk mutation leave every balance and table row intact.
        desk = desk_for(service)
        for minute_offset in (4, 5, 6):
            db_now[0] = datetime(2030, 6, 1, 12, minute_offset, 0, tzinfo=UTC)
            tick_rep = service.tick(budget_seconds=40.0)
            assert tick_rep.all_failed is True
            assert tick_rep.fence == FenceReport(
                outcome=FenceOutcome.STOPPED,
                book_mark=2,
                ledger_mark=3,
                stop_reason="restored",
            )

        with pytest.raises(BookStopped) as reg_err:
            desk.register_order(
                order_id="ord-blocked-while-stopped",
                batch_id="batch-blocked-while-stopped",
                owner=buyer_id,
                api_key_hash="k-buyer",
                grade="advanced",
                limit_bps=10_000,
                lifetime_seconds=3600,
                on_deadline=OnDeadline.SPOT,
                requests=[(10_000, 1_000)],
            )
        assert reg_err.value.reason == "stopped"

        with pytest.raises(OrderOutcomeUnknown):
            desk.register_order(
                order_id="ord-main",
                batch_id="batch-main",
                owner=buyer_id,
                api_key_hash="k-buyer",
                grade="advanced",
                limit_bps=10_000,
                lifetime_seconds=7200,
                on_deadline=OnDeadline.SPOT,
                requests=[(200_000, 40_000)],
            )

        with pytest.raises(BookStopped) as cancel_err:
            desk.cancel_order(order_id="ord-main", owner=buyer_id, api_key_hash="k-buyer")
        assert cancel_err.value.reason == "stopped"

        with pytest.raises(BookStopped) as claim_err:
            desk.claim_grants(
                order_id="ord-offered",
                gateway_id="gw-offered",
                limit=1,
                lease_seconds=300,
            )
        assert claim_err.value.reason == "stopped"

        with pytest.raises(BookStopped) as renew_err:
            desk.renew_grant(
                grant_id=claimed_grant_id,
                gateway_id="gw-claimed",
                lease_seconds=600,
            )
        assert renew_err.value.reason == "stopped"

        with pytest.raises(BookStopped) as settle_err:
            desk.settle_grant(
                grant_id=claimed_grant_id,
                gateway_id="gw-claimed",
                delivered_quantity=1,
                input_tokens=10_000,
                output_tokens=2_000,
                cached_tokens=0,
            )
        assert settle_err.value.reason == "stopped"

        assert _balances(store, buyer_id, seller_id) == balances_before
        assert _snapshot_all_tables(service.book_pool) == tables_after_stop

        # Clear with the wrong mark is refused; clear with 3 succeeds; one tick re-opens the market.
        assert fence_cli.main(["clear", "--ledger-mark", "2"], settings=cfg, store=store) == 1
        assert fence_cli.main(["clear", "--ledger-mark", "3"], settings=cfg, store=store) == 0

        db_now[0] = datetime(2030, 6, 1, 12, 7, 0, tzinfo=UTC)
        reopen_tick = service.tick(budget_seconds=40.0)
        assert reopen_tick.error_count == 0
        assert reopen_tick.fence == FenceReport(
            outcome=FenceOutcome.OPEN,
            book_mark=5,
            ledger_mark=5,
        )

        # Register, clear, claim, and settle a new order on the recovered market.
        reg_after = desk.register_order(
            order_id="ord-after-clear",
            batch_id="batch-after-clear",
            owner=buyer_id,
            api_key_hash="k-buyer",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
            requests=[(200_000, 40_000)],
        )
        assert reg_after.created is True
        assert reg_after.order.state.status is OrderStatus.NEW

        db_now[0] = datetime(2030, 6, 1, 12, 8, 0, tzinfo=UTC)
        after_tick = service.tick(budget_seconds=40.0)
        assert after_tick.error_count == 0
        # ord-after-clear clears alongside ord-offered, whose earlier offered grant lapsed during reopen_tick.
        assert after_tick.rounds[0].volume == 2
        assert len(service.book.list_order_grants("ord-after-clear")) == 1

        claimed_after = desk.claim_grants(
            order_id="ord-after-clear",
            gateway_id="gw-after",
            limit=1,
            lease_seconds=300,
        )
        assert len(claimed_after) == 1
        seller_before_new = _balances(store, buyer_id, seller_id)["seller"]
        settled_after = desk.settle_grant(
            grant_id=claimed_after[0].grant.grant_id,
            gateway_id="gw-after",
            delivered_quantity=1,
            input_tokens=50_000,
            output_tokens=10_000,
            cached_tokens=0,
        )
        assert settled_after.grant.status is GrantStatus.SETTLED
        assert settled_after.provider_microdollars > 0
        assert (
            _balances(store, buyer_id, seller_id)["seller"]
            == seller_before_new + settled_after.provider_microdollars
        )
    finally:
        service.close()


def test_e2e_same_restore_without_fence_row_restored_pays_provider_twice(
    pg_dsn: str,
    admin_conn: psycopg.Connection[Any],
    scratch_schema: str,
    backup_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Control test: the same restore with auction_fence left un-restored pays the provider twice."""
    _cfg, service, store, buyer_id, seller_id, db_now, _claimed_id, provider_paid = (
        _run_market_through_settlement_then_restore(
            pg_dsn=pg_dsn,
            admin_conn=admin_conn,
            scratch_schema=scratch_schema,
            backup_schema=backup_schema,
            monkeypatch=monkeypatch,
            include_fence=False,
        )
    )
    try:
        assert _balances(store, buyer_id, seller_id)["seller"] == provider_paid

        # Because auction_fence was not put back, the tick opens and clears ord-main a second time.
        db_now[0] = datetime(2030, 6, 1, 12, 3, 0, tzinfo=UTC)
        second_clear = service.tick(budget_seconds=40.0)
        assert second_clear.error_count == 0
        assert second_clear.fence == FenceReport(
            outcome=FenceOutcome.OPEN,
            book_mark=4,
            ledger_mark=4,
        )
        assert second_clear.rounds[0].grants == 1

        desk = desk_for(service)
        claimed_again = desk.claim_grants(
            order_id="ord-main",
            gateway_id="gw-main-2",
            limit=1,
            lease_seconds=3600,
        )
        assert len(claimed_again) == 1
        settled_again = desk.settle_grant(
            grant_id=claimed_again[0].grant.grant_id,
            gateway_id="gw-main-2",
            delivered_quantity=1,
            input_tokens=100_000,
            output_tokens=20_000,
            cached_tokens=0,
        )
        assert settled_again.provider_microdollars == provider_paid
        assert _balances(store, buyer_id, seller_id)["seller"] == 2 * provider_paid
    finally:
        service.close()


def test_e2e_first_tick_of_new_book(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A new book starts unverified at mark 0 and opens cleanly on its first tick."""
    _patch_fresh_index(monkeypatch)
    store = InMemoryStore()
    buyer_id, _ = _seed_workspaces(store)
    cfg = _make_cfg(pg_dsn, scratch_schema, grades="advanced,efficient")
    service = build_auction_service(cfg, store=store)
    try:
        applied = service.apply_schema()
        assert store.get_pool_book_mark(applied.book_id) is None

        desk = desk_for(service)
        with pytest.raises(BookStopped) as before_tick:
            desk.register_order(
                order_id="ord-before-first-tick",
                batch_id="batch-before-first-tick",
                owner=buyer_id,
                api_key_hash="k-new",
                grade="advanced",
                limit_bps=10_000,
                lifetime_seconds=3600,
                on_deadline=OnDeadline.SPOT,
                requests=[(10_000, 1_000)],
            )
        assert before_tick.value.reason == "unverified"

        report = service.tick(budget_seconds=40.0)
        assert report.error_count == 0
        assert report.all_failed is False
        assert report.book_id == applied.book_id
        assert report.fence == FenceReport(outcome=FenceOutcome.OPEN, book_mark=1, ledger_mark=1)
        assert store.get_pool_book_mark(applied.book_id) == 1
        assert report.resting is not None
        assert [entry.grade for entry in report.resting] == ["advanced", "efficient"]
        assert all(
            entry.open_orders == 0 and entry.open_quantity == 0 and entry.pending_orders == 0
            for entry in report.resting
        )

        registered = desk.register_order(
            order_id="ord-after-first-tick",
            batch_id="batch-after-first-tick",
            owner=buyer_id,
            api_key_hash="k-new",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
            requests=[(10_000, 1_000)],
        )
        assert registered.created is True
        assert registered.order.state.status is OrderStatus.NEW
    finally:
        service.close()


def test_e2e_credit_store_mark_write_fails_three_ticks_then_recovers(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Three failed mark writes halt trading for those ticks, and the fourth tick recovers cleanly."""
    _patch_fresh_index(monkeypatch)
    db_now = [datetime(2030, 6, 2, 12, 0, 0, tzinfo=UTC)]
    monkeypatch.setattr(book_mod, "_clock_timestamp", lambda _conn: db_now[0])

    raw_store = InMemoryStore()
    buyer_id, seller_id = _seed_workspaces(raw_store)
    remaining_write_failures = [0]

    class _FlakyMarkStore:
        def debit_workspace_guarded(self, *args: Any, **kwargs: Any) -> str:
            return raw_store.debit_workspace_guarded(*args, **kwargs)

        def credit_workspace_once(self, *args: Any, **kwargs: Any) -> bool:
            return raw_store.credit_workspace_once(*args, **kwargs)

        def record_prepaid_generation(self, *args: Any, **kwargs: Any) -> bool:
            return raw_store.record_prepaid_generation(*args, **kwargs)

        def get_pool_book_mark(self, book_id: str) -> int | None:
            return raw_store.get_pool_book_mark(book_id)

        def put_pool_book_mark(self, book_id: str, mark: int) -> None:
            if remaining_write_failures[0] > 0:
                remaining_write_failures[0] -= 1
                raise ConnectionError("transient credit store write outage")
            raw_store.put_pool_book_mark(book_id, mark)

        def get_pool_rounds_paused(self) -> bool:
            return raw_store.get_pool_rounds_paused()

        def put_pool_rounds_paused(self, paused: bool) -> None:
            raw_store.put_pool_rounds_paused(paused)

    cfg = _make_cfg(pg_dsn, scratch_schema)
    service = build_auction_service(cfg, store=_FlakyMarkStore())  # type: ignore[arg-type]
    try:
        applied = service.apply_schema()
        assert service.tick(budget_seconds=40.0).fence == FenceReport(
            outcome=FenceOutcome.OPEN,
            book_mark=1,
            ledger_mark=1,
        )

        service.book.place_offer(
            offer_id="off-flaky",
            grade="advanced",
            owner=seller_id,
            provider="tinfoil",
            model="m/flaky",
            limit_price=40_000_000,
            max_concurrency=5,
        )
        service.book.resume_offer("off-flaky")
        desk = desk_for(service)
        reg = desk.register_order(
            order_id="ord-flaky",
            batch_id="batch-flaky",
            owner=buyer_id,
            api_key_hash="k-flaky",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
            requests=[(100_000, 10_000)],
        )
        assert reg.order.state.status is OrderStatus.NEW

        remaining_write_failures[0] = 3
        for idx, expected_book_mark in enumerate((2, 3, 4), start=1):
            db_now[0] = datetime(2030, 6, 2, 12, idx, 0, tzinfo=UTC)
            failed_tick = service.tick(budget_seconds=40.0)
            assert failed_tick.all_failed is True
            assert failed_tick.error_count == 3
            assert failed_tick.fence == FenceReport(
                outcome=FenceOutcome.UNVERIFIED,
                book_mark=expected_book_mark,
                ledger_mark=1,
                error_type="ConnectionError",
            )
            assert failed_tick.resting is not None
            assert failed_tick.resting[0].open_orders == 1
            order_waiting = service.book.get_order("ord-flaky")
            assert order_waiting is not None and order_waiting.state.open == 1

        # Fourth tick succeeds, syncs the mark to 5, and clears the waiting order.
        db_now[0] = datetime(2030, 6, 2, 12, 4, 0, tzinfo=UTC)
        recovered = service.tick(budget_seconds=40.0)
        assert recovered.error_count == 0
        assert recovered.all_failed is False
        assert recovered.fence == FenceReport(outcome=FenceOutcome.OPEN, book_mark=5, ledger_mark=5)
        assert recovered.rounds[0].volume == 1
        assert recovered.resting is not None
        assert recovered.resting[0].open_orders == 0
        assert raw_store.get_pool_book_mark(applied.book_id) == 5
    finally:
        service.close()


def test_e2e_two_services_ticking_concurrently_from_two_threads_never_stop(
    pg_dsn: str,
    scratch_schema: str,
) -> None:
    """Two separate AuctionService instances ticking the same book concurrently never stop it."""
    store = InMemoryStore()
    cfg = _make_cfg(pg_dsn, scratch_schema)
    service_one = build_auction_service(cfg, store=store)
    service_two = build_auction_service(cfg, store=store)
    try:
        service_one.apply_schema()
        ticks_per_thread = 15
        barrier = threading.Barrier(2)
        reports: list[Any] = []
        errors: list[BaseException] = []
        lock = threading.Lock()

        def _worker(svc: AuctionService) -> None:
            try:
                barrier.wait(timeout=HANG)
                for _ in range(ticks_per_thread):
                    rep = svc.tick(budget_seconds=40.0)
                    with lock:
                        reports.append(rep)
            except BaseException as exc:  # pragma: no cover - defensive
                with lock:
                    errors.append(exc)

        t1 = threading.Thread(target=_worker, args=(service_one,), daemon=True)
        t2 = threading.Thread(target=_worker, args=(service_two,), daemon=True)
        t1.start()
        t2.start()
        t1.join(timeout=60.0)
        t2.join(timeout=60.0)
        assert not t1.is_alive() and not t2.is_alive()

        assert errors == []
        assert len(reports) == 2 * ticks_per_thread
        for rep in reports:
            assert rep.fence is not None
            assert rep.fence.outcome is FenceOutcome.OPEN
            assert rep.error_count == 0

        with service_one.book_pool.connection() as conn, conn.transaction():
            row = conn.execute(
                "SELECT mark, stopped_at, verified_at FROM auction_fence WHERE singleton"
            ).fetchone()
        assert row is not None
        assert int(row[0]) == 2 * ticks_per_thread
        assert row[1] is None
        assert row[2] is not None
        copy = store.get_pool_book_mark(service_one.book.book_id())
        assert copy is not None and 1 <= copy <= 2 * ticks_per_thread
    finally:
        service_one.close()
        service_two.close()


def test_e2e_missing_fence_table_tick_all_failed_logs_missing_once_and_register_stopped(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Dropping auction_fence fails tick with one auction_fence.missing line and refuses registration."""
    _patch_fresh_index(monkeypatch)
    store = InMemoryStore()
    buyer_id, _ = _seed_workspaces(store)
    cfg = _make_cfg(pg_dsn, scratch_schema, grades="advanced,efficient")
    service = build_auction_service(cfg, store=store)
    try:
        service.apply_schema()
        with service.book_pool.connection() as conn, conn.transaction():
            conn.execute("DROP TABLE auction_fence")

        caplog.clear()
        with caplog.at_level(logging.INFO):
            report = service.tick(budget_seconds=40.0)

        assert report.all_failed is True
        assert report.error_count == 4
        assert report.fence == FenceReport(
            outcome=FenceOutcome.UNVERIFIED,
            error_type="UndefinedTable",
        )
        missing_lines = [
            r
            for r in caplog.records
            if r.levelno == logging.ERROR and r.getMessage().startswith("auction_fence.missing")
        ]
        assert len(missing_lines) == 1

        desk = desk_for(service)
        with pytest.raises(BookStopped) as reg_err:
            desk.register_order(
                order_id="ord-missing-fence",
                batch_id="batch-missing-fence",
                owner=buyer_id,
                api_key_hash="k-missing",
                grade="advanced",
                limit_bps=10_000,
                lifetime_seconds=3600,
                on_deadline=OnDeadline.SPOT,
                requests=[(10_000, 1_000)],
            )
        assert reg_err.value.reason == "missing"
        assert service.book.get_order("ord-missing-fence") is None
    finally:
        service.close()
