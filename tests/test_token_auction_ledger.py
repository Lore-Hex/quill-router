"""Tests for the token-auction credit-ledger worker (``ledger.py``).

Pure unit and static checks run without a database. Database-backed tests
follow ``test_token_auction_book.py``: they run when
``TR_CONFORMANCE_POSTGRES_DSN`` is set and skip otherwise. Each database test
creates its own scratch schema (``auction_ledger_test_<uuid>``), applies
``schema.sql`` via ``AuctionBook.apply_schema()``, and drops the schema on exit.
"""

from __future__ import annotations

import ast
import logging
import os
import random
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg_pool import ConnectionPool, PoolTimeout

import trusted_router.token_auction.ledger as ledger_mod
from tests.test_token_auction_book import assert_book_invariants
from trusted_router.storage import InMemoryStore
from trusted_router.storage_errors import StoreConflict, StoreUnavailable
from trusted_router.token_auction.book import (
    AuctionBook,
    ConflictError,
    Grant,
    LedgerInstruction,
    Order,
    OutboxKind,
    RuleError,
)
from trusted_router.token_auction.ledger import (
    AUCTION_HOLD_KIND,
    EVENT_ID_PREFIX,
    AuctionLedgerWorker,
    DrainReport,
    HoldOutcome,
    KindReport,
    LedgerError,
    StoreAuctionLedger,
    ledger_event_id,
)
from trusted_router.token_auction.lifecycle import (
    GrantStatus,
    OnDeadline,
    OrderState,
    OrderStatus,
)
from trusted_router.token_auction.pricing import (
    order_hold_microdollars,
    split_fee,
    usage_cost_microdollars,
)
from trusted_router.typed_balance import live_credit_summary

# --- Pure (no-database) tests ------------------------------------------------


def test_ledger_module_does_not_print_import_store_or_touch_private_book_attrs() -> None:
    path = Path(ledger_mod.__file__)
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id != "print", "ledger.py must not call print()"
        if isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert mod != "trusted_router.storage", "ledger.py must not import trusted_router.storage"
            names = {alias.name for alias in node.names}
            assert "STORE" not in names, "ledger.py must not import the global STORE proxy"
        if isinstance(node, ast.Attribute):
            is_book_attr = (
                isinstance(node.value, ast.Attribute) and node.value.attr == "_book"
            ) or (isinstance(node.value, ast.Name) and "book" in node.value.id)
            if is_book_attr:
                assert not node.attr.startswith("_"), (
                    f"ledger.py must not access private AuctionBook attribute {node.attr!r}"
                )


def test_ledger_event_id_prefix_and_validation() -> None:
    assert EVENT_ID_PREFIX == "auction:"
    assert AUCTION_HOLD_KIND == "auction_hold"
    assert ledger_event_id("hold:ord-1") == "auction:hold:ord-1"
    assert ledger_event_id("release:ord-1") == "auction:release:ord-1"
    for bad in ("", None, 123):
        with pytest.raises(RuleError):
            ledger_event_id(bad)  # type: ignore[arg-type]


def test_drain_report_totals_and_by_kind() -> None:
    report = DrainReport(
        hold=KindReport(applied=2, refused=1, skipped=3, failed=4),
        charge=KindReport(applied=5, refused=0, skipped=6, failed=7),
        release=KindReport(applied=8, refused=0, skipped=9, failed=10),
        holds_returned=2,
        next_after_outbox_id=42,
    )
    assert report.by_kind(OutboxKind.HOLD) == report.hold
    assert report.by_kind(OutboxKind.CHARGE) == report.charge
    assert report.by_kind(OutboxKind.RELEASE) == report.release
    assert report.applied == 15
    assert report.refused == 1
    assert report.skipped == 18
    assert report.failed == 21
    assert report.holds_returned == 2
    assert report.next_after_outbox_id == 42
    assert report.more_remain is True
    assert DrainReport().next_after_outbox_id is None
    assert DrainReport().more_remain is False
    assert isinstance(DrainReport.more_remain, property)
    assert DrainReport.more_remain.fset is None
    with pytest.raises((AttributeError, TypeError)):
        report.more_remain = False  # type: ignore[misc]
    with pytest.raises(AttributeError):
        report.next_after_outbox_id = None  # type: ignore[misc]
    with pytest.raises(AttributeError):
        report.hold.applied = 0  # type: ignore[misc]


def test_store_adapter_zero_amounts_make_no_store_calls() -> None:
    class SpyStore:
        def __init__(self) -> None:
            self.calls: list[tuple[str, Any]] = []

        def debit_workspace_guarded(
            self,
            workspace_id: str,
            amount_microdollars: int,
            event_id: str,
            *,
            kind: str,
        ) -> str:
            self.calls.append(("debit", workspace_id, amount_microdollars, event_id, kind))
            return "accepted"

        def credit_workspace_once(
            self,
            workspace_id: str,
            amount_microdollars: int,
            event_id: str,
        ) -> bool:
            self.calls.append(("credit", workspace_id, amount_microdollars, event_id))
            return True

    spy = SpyStore()
    adapter = StoreAuctionLedger(spy)
    assert (
        adapter.hold(workspace_id="ws-1", amount_microdollars=0, event_id="auction:hold:ord-0")
        is HoldOutcome.ACCEPTED
    )
    adapter.pay_provider(
        workspace_id="ws-seller", amount_microdollars=0, event_id="auction:charge:g-0"
    )
    adapter.release(workspace_id="ws-1", amount_microdollars=0, event_id="auction:release:ord-0")
    assert spy.calls == []

    # Non-integer / negative amounts and empty ids are refused with RuleError.
    for bad in (-1, True, 1.0):
        with pytest.raises(RuleError):
            adapter.hold(
                workspace_id="ws-1",
                amount_microdollars=bad,  # type: ignore[arg-type]
                event_id="auction:hold:bad",
            )
        with pytest.raises(RuleError):
            adapter.pay_provider(
                workspace_id="ws-seller",
                amount_microdollars=bad,  # type: ignore[arg-type]
                event_id="auction:charge:bad",
            )
        with pytest.raises(RuleError):
            adapter.release(
                workspace_id="ws-1",
                amount_microdollars=bad,  # type: ignore[arg-type]
                event_id="auction:release:bad",
            )
    with pytest.raises(RuleError):
        adapter.hold(workspace_id="", amount_microdollars=10, event_id="auction:hold:e")
    with pytest.raises(RuleError):
        adapter.release(workspace_id="ws-1", amount_microdollars=10, event_id="")


def test_store_adapter_translates_foreseen_errors_and_propagates_unforeseen() -> None:
    class FaultyStore:
        def __init__(self, exc: Exception | None = None, debit_return: str = "accepted") -> None:
            self.exc = exc
            self.debit_return = debit_return

        def debit_workspace_guarded(
            self,
            workspace_id: str,
            amount_microdollars: int,
            event_id: str,
            *,
            kind: str,
        ) -> str:
            if self.exc is not None:
                raise self.exc
            return self.debit_return

        def credit_workspace_once(
            self,
            workspace_id: str,
            amount_microdollars: int,
            event_id: str,
        ) -> bool:
            if self.exc is not None:
                raise self.exc
            return True

    # Foreseen transient errors become LedgerError.
    for exc in (
        TimeoutError("timed out"),
        ConnectionError("reset"),
        StoreUnavailable("backend down"),
        StoreConflict("aborted"),
    ):
        adapter = StoreAuctionLedger(FaultyStore(exc=exc))
        with pytest.raises(LedgerError):
            adapter.hold(workspace_id="ws-1", amount_microdollars=100, event_id="auction:hold:1")
        with pytest.raises(LedgerError):
            adapter.pay_provider(
                workspace_id="ws-seller", amount_microdollars=100, event_id="auction:charge:1"
            )
        with pytest.raises(LedgerError):
            adapter.release(
                workspace_id="ws-1", amount_microdollars=100, event_id="auction:release:1"
            )

    # Missing credit account on pay_provider and release becomes LedgerError (both backend spellings).
    for msg in ("credit_account_not_found", "credit account not found"):
        adapter = StoreAuctionLedger(FaultyStore(exc=ValueError(msg)))
        with pytest.raises(LedgerError, match="credit account not found"):
            adapter.pay_provider(
                workspace_id="ws-seller", amount_microdollars=100, event_id="auction:charge:1"
            )
        with pytest.raises(LedgerError, match="credit account not found"):
            adapter.release(
                workspace_id="ws-1", amount_microdollars=100, event_id="auction:release:1"
            )

    # Unforeseen exceptions and unknown debit results are NOT swallowed or translated.
    adapter_bad_val = StoreAuctionLedger(FaultyStore(exc=ValueError("some_bug")))
    with pytest.raises(ValueError, match="some_bug"):
        adapter_bad_val.pay_provider(
            workspace_id="ws-seller", amount_microdollars=100, event_id="auction:charge:1"
        )
    with pytest.raises(ValueError, match="some_bug"):
        adapter_bad_val.release(
            workspace_id="ws-1", amount_microdollars=100, event_id="auction:release:1"
        )

    adapter_bug = StoreAuctionLedger(FaultyStore(exc=KeyError("unexpected")))
    with pytest.raises(KeyError):
        adapter_bug.hold(workspace_id="ws-1", amount_microdollars=100, event_id="auction:hold:1")

    adapter_weird = StoreAuctionLedger(FaultyStore(debit_return="mystery"))
    with pytest.raises(RuntimeError, match="unexpected debit_workspace_guarded result"):
        adapter_weird.hold(workspace_id="ws-1", amount_microdollars=100, event_id="auction:hold:1")


def test_store_adapter_against_in_memory_store_without_db() -> None:
    store = InMemoryStore()
    user = store.ensure_user("u-pure", "pure@example.com")
    ws = store.create_workspace(str(user.id), "ws-pure", trial_credit_microdollars=0)
    ws_id = str(ws.id)
    assert store.credit_workspace_once(ws_id, 1_000, "seed-pure") is True
    seller_user = store.ensure_user("u-seller-pure", "seller-pure@example.com")
    ws_seller = store.create_workspace(str(seller_user.id), "ws-seller-pure", trial_credit_microdollars=0)
    seller_id = str(ws_seller.id)

    adapter = StoreAuctionLedger(store)
    assert (
        adapter.hold(workspace_id=ws_id, amount_microdollars=600, event_id="auction:hold:o1")
        is HoldOutcome.ACCEPTED
    )
    # Duplicate hold returns ACCEPTED and does not debit twice.
    assert (
        adapter.hold(workspace_id=ws_id, amount_microdollars=600, event_id="auction:hold:o1")
        is HoldOutcome.ACCEPTED
    )
    # Insufficient hold returns REFUSED and leaves balance untouched.
    assert (
        adapter.hold(workspace_id=ws_id, amount_microdollars=500, event_id="auction:hold:o2")
        is HoldOutcome.REFUSED
    )
    adapter.pay_provider(
        workspace_id=seller_id, amount_microdollars=330, event_id="auction:charge:g1"
    )
    # Duplicate provider payout is idempotent.
    adapter.pay_provider(
        workspace_id=seller_id, amount_microdollars=330, event_id="auction:charge:g1"
    )
    adapter.release(workspace_id=ws_id, amount_microdollars=250, event_id="auction:release:o1")
    # Duplicate release is idempotent.
    adapter.release(workspace_id=ws_id, amount_microdollars=250, event_id="auction:release:o1")

    summary = live_credit_summary(ws_id, store=store)
    assert summary is not None
    assert summary["total_credits"] == 650
    assert summary["available"] == 650
    seller_summary = live_credit_summary(seller_id, store=store)
    assert seller_summary is not None
    assert seller_summary["total_credits"] == 330
    assert seller_summary["available"] == 330
    movements = store.list_credit_movements(ws_id)
    assert [(m.kind, m.amount_microdollars, m.movement_id) for m in movements] == [
        ("auction_hold", -600, "auction:hold:o1")
    ]


# --- Scratch PostgreSQL fixtures (same skip/isolation pattern as book tests) -


@dataclass(slots=True)
class LedgerEnv:
    book: AuctionBook
    pool: ConnectionPool[Any]
    admin: psycopg.Connection[Any]
    dsn: str
    schema: str

    def make_pool(
        self, *, max_size: int = 3, lock_timeout_ms: int | None = None
    ) -> ConnectionPool[Any]:
        opts = f"-c search_path={self.schema}"
        if lock_timeout_ms is not None:
            opts += f" -c lock_timeout={lock_timeout_ms}ms"
        return ConnectionPool(
            conninfo=self.dsn,
            kwargs={"options": opts},
            min_size=1,
            max_size=max_size,
            open=True,
        )

    def open_raw_connection(
        self, *, autocommit: bool = False, lock_timeout_ms: int | None = None
    ) -> psycopg.Connection[Any]:
        opts = f"-c search_path={self.schema}"
        if lock_timeout_ms is not None:
            opts += f" -c lock_timeout={lock_timeout_ms}ms"
        return psycopg.connect(self.dsn, autocommit=autocommit, options=opts)

    def expire_order_deadline(self, order_id: str, *, past_seconds: int = 5) -> None:
        with self.pool.connection() as conn, conn.transaction():
            conn.execute(
                """
                UPDATE auction_orders
                SET created_at = created_at - (deadline - now()) - (%s * interval '1 second'),
                    deadline = now() - (%s * interval '1 second')
                WHERE order_id = %s
                """,
                [past_seconds, past_seconds, order_id],
            )

    def expire_grant_lease(self, grant_id: str, *, past_seconds: int = 5) -> None:
        with self.pool.connection() as conn, conn.transaction():
            conn.execute(
                """
                UPDATE auction_grants
                SET lease_expires_at = now() - (%s * interval '1 second')
                WHERE grant_id = %s
                """,
                [past_seconds, grant_id],
            )

    def age_offered_grant(self, grant_id: str, *, age_seconds: int) -> None:
        with self.pool.connection() as conn, conn.transaction():
            conn.execute(
                """
                UPDATE auction_grants
                SET created_at = now() - (%s * interval '1 second')
                WHERE grant_id = %s
                """,
                [age_seconds, grant_id],
            )

    def assert_invariants(self) -> None:
        assert_book_invariants(self.pool)


@pytest.fixture(scope="module")
def pg_dsn() -> str:
    dsn = os.environ.get("TR_CONFORMANCE_POSTGRES_DSN")
    if not dsn:
        pytest.skip("set TR_CONFORMANCE_POSTGRES_DSN to test AuctionLedgerWorker against PostgreSQL")
    return dsn


@pytest.fixture(scope="module")
def admin_conn(pg_dsn: str) -> Iterator[psycopg.Connection[Any]]:
    with psycopg.connect(pg_dsn, autocommit=True) as conn:
        yield conn


def _create_env(dsn: str, admin: psycopg.Connection[Any], *, max_size: int = 6) -> LedgerEnv:
    schema = f"auction_ledger_test_{uuid.uuid4().hex}"
    admin.execute(f'CREATE SCHEMA "{schema}"')
    pool = ConnectionPool(
        conninfo=dsn,
        kwargs={"options": f"-c search_path={schema}"},
        min_size=1,
        max_size=max_size,
        open=True,
    )
    book = AuctionBook(pool)
    try:
        book.apply_schema()
    except Exception:
        pool.close()
        admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        raise
    return LedgerEnv(book=book, pool=pool, admin=admin, dsn=dsn, schema=schema)


def _destroy_env(env: LedgerEnv) -> None:
    env.pool.close()
    env.admin.execute(f'DROP SCHEMA "{env.schema}" CASCADE')


@pytest.fixture()
def env(pg_dsn: str, admin_conn: psycopg.Connection[Any]) -> Iterator[LedgerEnv]:
    ledger_env = _create_env(pg_dsn, admin_conn)
    try:
        yield ledger_env
    finally:
        _destroy_env(ledger_env)


# --- Fake credit ledger (faithful idempotency + fault/hook injection) --------


@dataclass(frozen=True, slots=True)
class LedgerCall:
    kind: str  # "hold" | "charge" | "release"
    workspace_id: str
    amount_microdollars: int
    event_id: str


@dataclass
class FakeLedger:
    """In-memory fake implementing ``AuctionLedger`` with real store semantics.

    * Accepted holds, provider payouts, and releases are deduplicated by
      ``event_id`` (replays return success without moving money a second time).
    * Refused holds are NOT remembered by ``event_id``, matching the real
      credit stores.
    """

    balances: dict[str, int] | None = None
    refuse_events: set[str] = field(default_factory=set)
    fail_hold_events: dict[str, Exception] = field(default_factory=dict)
    fail_charge_events: dict[str, Exception] = field(default_factory=dict)
    fail_release_events: dict[str, Exception] = field(default_factory=dict)
    on_hold: Callable[[str, int, str], HoldOutcome | None] | None = None
    on_charge: Callable[[str, int, str], None] | None = None
    on_release: Callable[[str, int, str], None] | None = None

    calls: list[LedgerCall] = field(default_factory=list)
    accepted_debits: dict[str, tuple[str, int]] = field(default_factory=dict)
    accepted_credits: dict[str, tuple[str, int]] = field(default_factory=dict)
    debits_by_order: dict[str, list[int]] = field(default_factory=dict)
    credits_by_order: dict[str, list[int]] = field(default_factory=dict)
    provider_credits_by_grant: dict[str, list[tuple[str, int]]] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    @staticmethod
    def _order_id_from_event(event_id: str) -> str:
        # "auction:hold:<order_id>" or "auction:release:<order_id>"
        parts = event_id.split(":", 2)
        return parts[2] if len(parts) == 3 else event_id

    def top_up(self, workspace_id: str, amount_microdollars: int) -> None:
        with self._lock:
            assert self.balances is not None
            self.balances[workspace_id] = self.balances.get(workspace_id, 0) + amount_microdollars

    def balance(self, workspace_id: str) -> int:
        with self._lock:
            assert self.balances is not None
            return self.balances.get(workspace_id, 0)

    def hold(
        self,
        *,
        workspace_id: str,
        amount_microdollars: int,
        event_id: str,
    ) -> HoldOutcome:
        with self._lock:
            self.calls.append(LedgerCall("hold", workspace_id, amount_microdollars, event_id))
            exc = self.fail_hold_events.get(event_id)
        if exc is not None:
            raise exc
        if self.on_hold is not None:
            override = self.on_hold(workspace_id, amount_microdollars, event_id)
            if override is not None:
                return override
        with self._lock:
            if event_id in self.accepted_debits:
                return HoldOutcome.ACCEPTED
            if event_id in self.refuse_events:
                return HoldOutcome.REFUSED
            if self.balances is not None:
                avail = self.balances.get(workspace_id, 0)
                if avail < amount_microdollars:
                    return HoldOutcome.REFUSED
                self.balances[workspace_id] = avail - amount_microdollars
            self.accepted_debits[event_id] = (workspace_id, amount_microdollars)
            order_id = self._order_id_from_event(event_id)
            self.debits_by_order.setdefault(order_id, []).append(amount_microdollars)
            return HoldOutcome.ACCEPTED

    def pay_provider(
        self,
        *,
        workspace_id: str,
        amount_microdollars: int,
        event_id: str,
    ) -> None:
        with self._lock:
            self.calls.append(LedgerCall("charge", workspace_id, amount_microdollars, event_id))
            exc = self.fail_charge_events.get(event_id)
        if exc is not None:
            raise exc
        if self.on_charge is not None:
            self.on_charge(workspace_id, amount_microdollars, event_id)
        with self._lock:
            if event_id in self.accepted_credits:
                return
            if self.balances is not None:
                self.balances[workspace_id] = (
                    self.balances.get(workspace_id, 0) + amount_microdollars
                )
            self.accepted_credits[event_id] = (workspace_id, amount_microdollars)
            grant_id = self._order_id_from_event(event_id)
            self.provider_credits_by_grant.setdefault(grant_id, []).append(
                (workspace_id, amount_microdollars)
            )

    def release(
        self,
        *,
        workspace_id: str,
        amount_microdollars: int,
        event_id: str,
    ) -> None:
        with self._lock:
            self.calls.append(LedgerCall("release", workspace_id, amount_microdollars, event_id))
            exc = self.fail_release_events.get(event_id)
        if exc is not None:
            raise exc
        if self.on_release is not None:
            self.on_release(workspace_id, amount_microdollars, event_id)
        with self._lock:
            if event_id in self.accepted_credits:
                return
            if self.balances is not None:
                self.balances[workspace_id] = (
                    self.balances.get(workspace_id, 0) + amount_microdollars
                )
            self.accepted_credits[event_id] = (workspace_id, amount_microdollars)
            order_id = self._order_id_from_event(event_id)
            self.credits_by_order.setdefault(order_id, []).append(amount_microdollars)


def _setup_grade_and_offer(
    book: AuctionBook,
    *,
    grade: str = "pro",
    offer_id: str = "off-1",
    seller: str = "ws-seller",
    limit_price: int = 30_000_000,
    max_concurrency: int = 10,
) -> None:
    book.add_grade(grade)
    book.place_offer(
        offer_id=offer_id,
        grade=grade,
        owner=seller,
        provider=f"prov-{offer_id}",
        model=f"model-{offer_id}",
        limit_price=limit_price,
        max_concurrency=max_concurrency,
    )
    book.resume_offer(offer_id)


# --- (a) Fake-ledger scenarios -----------------------------------------------


def test_fake_ledger_hold_accept_refuse_cancel_two_grants_zero_release_and_replay(
    env: LedgerEnv,
) -> None:
    book = env.book
    _setup_grade_and_offer(book, limit_price=30_000_000, max_concurrency=2)
    fake = FakeLedger(balances={"ws-b1": 100_000, "ws-b2": 10, "ws-b3": 100_000, "ws-b4": 100_000})
    worker = AuctionLedgerWorker(book, env.pool, fake)

    # 1. Hold lands -> order becomes NEW.
    book.place_order(
        order_id="ord-ok",
        grade="pro",
        owner="ws-b1",
        batch_id="b-ok",
        limit_price=50_000_000,
        quantity=4,
        hold_microdollars=50_000,
        lifetime_seconds=3600,
    )
    rep = worker.drain()
    assert rep == DrainReport(hold=KindReport(applied=1))
    order_ok = book.get_order("ord-ok")
    assert order_ok is not None and order_ok.state.status is OrderStatus.NEW
    assert fake.calls == [LedgerCall("hold", "ws-b1", 50_000, "auction:hold:ord-ok")]
    assert fake.balance("ws-b1") == 50_000

    # 2. Hold refused -> order is REJECTED, its release is marked applied with NO release call.
    book.place_order(
        order_id="ord-refused",
        grade="pro",
        owner="ws-b2",
        batch_id="b-refused",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=500,
        lifetime_seconds=3600,
    )
    fake.calls.clear()
    rep = worker.drain()
    assert rep == DrainReport(
        hold=KindReport(refused=1),
        release=KindReport(applied=1),
    )
    order_ref = book.get_order("ord-refused")
    assert order_ref is not None and order_ref.state.status is OrderStatus.REJECTED
    outbox_ref = book.list_order_outbox("ord-refused")
    assert [r.kind for r in outbox_ref] == [OutboxKind.HOLD, OutboxKind.RELEASE]
    assert outbox_ref[0].applied_at is not None and outbox_ref[0].refused is True
    assert outbox_ref[1].applied_at is not None
    # Only the hold was called; release made NO ledger call.
    assert fake.calls == [LedgerCall("hold", "ws-b2", 500, "auction:hold:ord-refused")]
    assert fake.balance("ws-b2") == 10

    # 3. Cancel before hold is answered -> hold lands, then release returns the whole hold.
    book.place_order(
        order_id="ord-cancel-early",
        grade="pro",
        owner="ws-b3",
        batch_id="b-cancel-early",
        limit_price=50_000_000,
        quantity=2,
        hold_microdollars=2_000,
        lifetime_seconds=3600,
    )
    book.cancel_order("ord-cancel-early")
    fake.calls.clear()
    rep = worker.apply("ord-cancel-early")
    assert rep == DrainReport(
        hold=KindReport(applied=1),
        release=KindReport(applied=1),
    )
    order_ce = book.get_order("ord-cancel-early")
    assert order_ce is not None and order_ce.state.status is OrderStatus.CANCELED
    assert fake.calls == [
        LedgerCall("hold", "ws-b3", 2_000, "auction:hold:ord-cancel-early"),
        LedgerCall("release", "ws-b3", 2_000, "auction:release:ord-cancel-early"),
    ]
    assert fake.balance("ws-b3") == 100_000

    # 3b. Cancel before hold is answered + hold refused -> stays CANCELED, release makes NO ledger call.
    book.place_order(
        order_id="ord-cancel-early-refused",
        grade="pro",
        owner="ws-b2",
        batch_id="b-cancel-early-refused",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=500,
        lifetime_seconds=3600,
    )
    book.cancel_order("ord-cancel-early-refused")
    fake.calls.clear()
    rep = worker.apply("ord-cancel-early-refused")
    assert rep == DrainReport(
        hold=KindReport(refused=1),
        release=KindReport(applied=1),
    )
    order_cer = book.get_order("ord-cancel-early-refused")
    assert order_cer is not None and order_cer.state.status is OrderStatus.CANCELED
    assert fake.calls == [
        LedgerCall("hold", "ws-b2", 500, "auction:hold:ord-cancel-early-refused")
    ]
    assert fake.balance("ws-b2") == 10

    # 4. Two grants settled (one in full, one partly), then final -> charges in order, release = hold - charges.
    # Offer has max_concurrency=2, ord-ok has quantity=4, so round 1 grants 2.
    r1 = book.run_round("pro")
    assert len(r1.grants) == 1
    g1 = book.claim_grants("gw-1", limit=1)[0]
    book.settle_grant(
        g1.grant_id,
        "gw-1",
        delivered_quantity=2,
        input_tokens=10_000,
        output_tokens=1_000,
        fee_bps=1000,
    )
    c1 = usage_cost_microdollars(30_000_000, input_tokens=10_000, output_tokens=1_000)

    # Round 2 grants the remaining 2; settle partly (1 delivered, 1 handed back), then cancel -> final.
    r2 = book.run_round("pro")
    assert len(r2.grants) == 1
    g2 = book.claim_grants("gw-1", limit=1)[0]
    book.settle_grant(
        g2.grant_id,
        "gw-1",
        delivered_quantity=1,
        input_tokens=5_000,
        output_tokens=500,
        fee_bps=1000,
    )
    c2 = usage_cost_microdollars(30_000_000, input_tokens=5_000, output_tokens=500)
    book.cancel_order("ord-ok")
    assert c1 > 0 and c2 > 0

    fake.calls.clear()
    rep = worker.drain()
    assert rep == DrainReport(
        charge=KindReport(applied=2),
        release=KindReport(applied=1),
    )
    p1, _f1 = split_fee(c1, 1000)
    p2, _f2 = split_fee(c2, 1000)
    expected_release = 50_000 - (c1 + c2)
    assert fake.calls == [
        LedgerCall("charge", "ws-seller", p1, f"auction:charge:{g1.grant_id}"),
        LedgerCall("charge", "ws-seller", p2, f"auction:charge:{g2.grant_id}"),
        LedgerCall("release", "ws-b1", expected_release, "auction:release:ord-ok"),
    ]
    assert fake.balance("ws-b1") == 100_000 - (c1 + c2)
    assert fake.balance("ws-seller") == p1 + p2

    # 5. Zero release makes NO release call (entire hold consumed by the charge).
    exact_cost = usage_cost_microdollars(30_000_000, input_tokens=10_000, output_tokens=1_000)
    book.place_order(
        order_id="ord-zero-rel",
        grade="pro",
        owner="ws-b4",
        batch_id="b-zero-rel",
        limit_price=30_000_000,
        quantity=1,
        hold_microdollars=exact_cost,
        lifetime_seconds=3600,
    )
    assert worker.drain().hold.applied == 1
    book.run_round("pro")
    g3 = book.claim_grants("gw-1", limit=1)[0]
    book.settle_grant(
        g3.grant_id,
        "gw-1",
        delivered_quantity=1,
        input_tokens=10_000,
        output_tokens=1_000,
        fee_bps=500,
    )
    fake.calls.clear()
    rep = worker.drain()
    assert rep == DrainReport(
        charge=KindReport(applied=1),
        release=KindReport(applied=1),
    )
    p3, _f3 = split_fee(exact_cost, 500)
    # Charge paid the provider its net share; release was amount 0 so NO release call!
    assert fake.calls == [
        LedgerCall("charge", "ws-seller", p3, f"auction:charge:{g3.grant_id}")
    ]
    assert fake.balance("ws-b4") == 100_000 - exact_cost
    assert fake.balance("ws-seller") == p1 + p2 + p3

    # 6. Zero hold lands without a ledger call and zero release also makes no call.
    book.place_order(
        order_id="ord-zero-hold",
        grade="pro",
        owner="ws-b4",
        batch_id="b-zero-hold",
        limit_price=30_000_000,
        quantity=1,
        hold_microdollars=0,
        lifetime_seconds=3600,
    )
    fake.calls.clear()
    rep = worker.apply("ord-zero-hold")
    assert rep == DrainReport(hold=KindReport(applied=1))
    assert fake.calls == []
    book.cancel_order("ord-zero-hold")
    rep = worker.apply("ord-zero-hold")
    assert rep == DrainReport(release=KindReport(applied=1))
    assert fake.calls == []

    # 7. Replaying a drain after everything is applied makes NO call.
    fake.calls.clear()
    rep = worker.drain()
    assert rep == DrainReport()
    assert fake.calls == []
    env.assert_invariants()


def test_drain_pagination_limit_and_more_remain(env: LedgerEnv) -> None:
    book = env.book
    book.add_grade("pro")
    for i in range(5):
        book.place_order(
            order_id=f"ord-{i}",
            grade="pro",
            owner="ws-1",
            batch_id=f"b-{i}",
            limit_price=50_000_000,
            quantity=1,
            hold_microdollars=100,
            lifetime_seconds=3600,
        )
    fake = FakeLedger(balances={"ws-1": 10_000})
    worker = AuctionLedgerWorker(book, env.pool, fake)

    pending_before = book.pending_ledger_instructions(limit=10)
    assert len(pending_before) == 5

    r1 = worker.drain(limit=2)
    assert r1 == DrainReport(
        hold=KindReport(applied=2),
        next_after_outbox_id=pending_before[1].outbox_id,
    )
    assert r1.more_remain is True
    assert r1.next_after_outbox_id is not None

    r2 = worker.drain(limit=2, after_outbox_id=r1.next_after_outbox_id)
    assert r2 == DrainReport(
        hold=KindReport(applied=2),
        next_after_outbox_id=pending_before[3].outbox_id,
    )
    assert r2.more_remain is True
    assert r2.next_after_outbox_id is not None

    r3 = worker.drain(limit=2, after_outbox_id=r2.next_after_outbox_id)
    assert r3 == DrainReport(hold=KindReport(applied=1), next_after_outbox_id=None)
    assert r3.more_remain is False
    assert fake.balance("ws-1") == 9_500
    env.assert_invariants()


# --- (b) Crash safety --------------------------------------------------------


class _FailOnceBookWrapper:
    """Forwards public ``AuctionBook`` calls, raising once on selected methods."""

    def __init__(
        self,
        inner: AuctionBook,
        *,
        fail_record_hold_once: bool = False,
        fail_mark_applied_once: bool = False,
    ) -> None:
        self._inner = inner
        self._fail_record_hold = fail_record_hold_once
        self._fail_mark_applied = fail_mark_applied_once

    def pending_ledger_instructions(
        self, *, limit: int = 100, order_id: str | None = None, after_outbox_id: int = 0
    ) -> tuple[LedgerInstruction, ...]:
        return self._inner.pending_ledger_instructions(
            limit=limit, order_id=order_id, after_outbox_id=after_outbox_id
        )

    def get_order(self, order_id: str) -> Order | None:
        return self._inner.get_order(order_id)

    def get_grant(self, grant_id: str) -> Grant | None:
        return self._inner.get_grant(grant_id)

    def list_order_outbox(self, order_id: str) -> tuple[LedgerInstruction, ...]:
        return self._inner.list_order_outbox(order_id)

    def record_hold_result(self, order_id: str, *, refused: bool = False) -> Order:
        if self._fail_record_hold:
            self._fail_record_hold = False
            raise RuntimeError("simulated crash before recording hold result")
        return self._inner.record_hold_result(order_id, refused=refused)

    def mark_ledger_instruction_applied(self, outbox_id: int) -> LedgerInstruction:
        if self._fail_mark_applied:
            self._fail_mark_applied = False
            raise RuntimeError("simulated crash before marking applied")
        return self._inner.mark_ledger_instruction_applied(outbox_id)


def test_crash_between_ledger_and_book_report_is_replay_safe_for_hold_and_release(
    env: LedgerEnv,
) -> None:
    book = env.book
    book.add_grade("pro")
    book.place_order(
        order_id="ord-crash",
        grade="pro",
        owner="ws-crash",
        batch_id="b-crash",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=1_000,
        lifetime_seconds=3600,
    )
    fake = FakeLedger(balances={"ws-crash": 5_000})

    # Hold succeeds at the ledger, then reporting to the book crashes once.
    crashy_hold_book = _FailOnceBookWrapper(book, fail_record_hold_once=True)
    worker = AuctionLedgerWorker(crashy_hold_book, env.pool, fake)
    rep_crash_hold = worker.drain()
    assert rep_crash_hold == DrainReport(hold=KindReport(failed=1))

    # The ledger debited once, the book still shows PENDING_NEW, and the lock was released.
    assert fake.balance("ws-crash") == 4_000
    assert fake.debits_by_order == {"ord-crash": [1_000]}
    ord_mid = book.get_order("ord-crash")
    assert ord_mid is not None and ord_mid.state.status is OrderStatus.PENDING_NEW

    # Next drain from a DIFFERENT pool replays under the same event id (proving the
    # advisory lock was released on crash), gets duplicate -> ACCEPTED, does NOT debit twice.
    pool2 = env.make_pool(max_size=3, lock_timeout_ms=500)
    try:
        worker2 = AuctionLedgerWorker(AuctionBook(pool2), pool2, fake)
        rep = worker2.drain()
        assert rep == DrainReport(hold=KindReport(applied=1))
        assert fake.balance("ws-crash") == 4_000
        assert fake.debits_by_order == {"ord-crash": [1_000]}
        ord_funded = book.get_order("ord-crash")
        assert ord_funded is not None and ord_funded.state.status is OrderStatus.NEW

        # Cancel -> release succeeds at the ledger, then mark_ledger_instruction_applied crashes once.
        book.cancel_order("ord-crash")
        crashy_rel_book = _FailOnceBookWrapper(book, fail_mark_applied_once=True)
        worker_rel = AuctionLedgerWorker(crashy_rel_book, env.pool, fake)
        rep_crash_rel = worker_rel.drain()
        assert rep_crash_rel == DrainReport(release=KindReport(failed=1))

        assert fake.balance("ws-crash") == 5_000
        assert fake.credits_by_order == {"ord-crash": [1_000]}
        assert len(book.pending_ledger_instructions(order_id="ord-crash")) == 1

        # Replay release from a different pool under the same event id -> idempotent, not credited twice.
        rep2 = worker2.drain()
        assert rep2 == DrainReport(release=KindReport(applied=1))
        assert fake.balance("ws-crash") == 5_000
        assert fake.credits_by_order == {"ord-crash": [1_000]}
        assert book.pending_ledger_instructions(order_id="ord-crash") == ()
    finally:
        pool2.close()
    env.assert_invariants()


# --- (c) Strict ordering within an order & failure isolation -----------------


def test_charge_failure_blocks_release_of_same_order_but_other_orders_still_drain(
    env: LedgerEnv,
    caplog: pytest.LogCaptureFixture,
) -> None:
    book = env.book
    _setup_grade_and_offer(book, limit_price=30_000_000, max_concurrency=10)
    fake = FakeLedger(balances={"ws-a": 100_000, "ws-b": 100_000})
    worker = AuctionLedgerWorker(book, env.pool, fake)

    # Order A: funded, matched, settled in full -> pending [charge, release].
    book.place_order(
        order_id="ord-a",
        grade="pro",
        owner="ws-a",
        batch_id="b-a",
        limit_price=50_000_000,
        quantity=2,
        hold_microdollars=10_000,
        lifetime_seconds=3600,
    )
    assert worker.apply("ord-a").hold.applied == 1
    book.run_round("pro")
    g = book.claim_grants("gw-1", limit=1)[0]
    book.settle_grant(
        g.grant_id,
        "gw-1",
        delivered_quantity=2,
        input_tokens=10_000,
        output_tokens=1_000,
        fee_bps=1000,
    )
    charge_event = f"auction:charge:{g.grant_id}"

    # Order B: waiting for its hold.
    book.place_order(
        order_id="ord-b",
        grade="pro",
        owner="ws-b",
        batch_id="b-b",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=2_000,
        lifetime_seconds=3600,
    )

    # Make ord-a's charge fail with a foreseen ledger timeout.
    fake.fail_charge_events[charge_event] = TimeoutError("ledger timeout")
    fake.calls.clear()
    with caplog.at_level(logging.INFO, logger=ledger_mod.__name__):
        rep1 = worker.drain()

    assert rep1 == DrainReport(
        hold=KindReport(applied=1),
        charge=KindReport(failed=1),
    )
    # ord-a's charge and release are BOTH still pending; release was NOT called.
    pending_a = book.pending_ledger_instructions(order_id="ord-a")
    assert [r.kind for r in pending_a] == [OutboxKind.CHARGE, OutboxKind.RELEASE]
    assert not any(c.kind == "release" for c in fake.calls)
    # ord-b STILL succeeded in the same pass.
    ord_b = book.get_order("ord-b")
    assert ord_b is not None and ord_b.state.status is OrderStatus.NEW

    # Logging check: structured lines emitted for failure and applied, IDs only.
    assert any("auction_ledger.failed" in r.message and "ord-a" in r.message for r in caplog.records)
    assert any("auction_ledger.applied" in r.message and "ord-b" in r.message for r in caplog.records)

    # A second pass while the charge still fails MUST STILL NOT apply the release.
    fake.calls.clear()
    rep2 = worker.drain()
    assert rep2 == DrainReport(charge=KindReport(failed=1))
    assert [r.kind for r in book.pending_ledger_instructions(order_id="ord-a")] == [
        OutboxKind.CHARGE,
        OutboxKind.RELEASE,
    ]
    assert not any(c.kind == "release" for c in fake.calls)

    # Once the charge stops failing, both charge and release apply in order.
    del fake.fail_charge_events[charge_event]
    fake.calls.clear()
    rep3 = worker.drain()
    assert rep3 == DrainReport(
        charge=KindReport(applied=1),
        release=KindReport(applied=1),
    )
    assert [c.kind for c in fake.calls] == ["charge", "release"]
    assert book.pending_ledger_instructions() == ()
    env.assert_invariants()


def test_unforeseen_exception_isolated_per_order_logged_with_traceback_and_releases_lock(
    env: LedgerEnv,
    caplog: pytest.LogCaptureFixture,
) -> None:
    book = env.book
    book.add_grade("pro")
    book.place_order(
        order_id="ord-boom",
        grade="pro",
        owner="ws-1",
        batch_id="b-boom",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=1_000,
        lifetime_seconds=3600,
    )
    book.place_order(
        order_id="ord-after",
        grade="pro",
        owner="ws-1",
        batch_id="b-after",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=1_000,
        lifetime_seconds=3600,
    )
    fake = FakeLedger(balances={"ws-1": 10_000})
    fake.fail_hold_events["auction:hold:ord-boom"] = RuntimeError("unexpected programming bug")
    worker = AuctionLedgerWorker(book, env.pool, fake)

    with caplog.at_level(logging.ERROR, logger=ledger_mod.__name__):
        rep_drain = worker.drain()

    # Other order in the same drain was applied; failing order was isolated and counted failed.
    assert rep_drain == DrainReport(hold=KindReport(applied=1, failed=1))
    ord_after = book.get_order("ord-after")
    assert ord_after is not None and ord_after.state.status is OrderStatus.NEW
    ord_boom = book.get_order("ord-boom")
    assert ord_boom is not None and ord_boom.state.status is OrderStatus.PENDING_NEW

    # Logged at ERROR with traceback and IDs only in the message.
    err_records = [
        r
        for r in caplog.records
        if r.levelno == logging.ERROR and "auction_ledger.order_error" in r.message
    ]
    assert len(err_records) == 1
    assert "ord-boom" in err_records[0].message
    assert "unexpected programming bug" not in err_records[0].message
    assert err_records[0].exc_info is not None
    assert isinstance(err_records[0].exc_info[1], RuntimeError)

    # apply(order_id) also isolates Exception and returns its report.
    caplog.clear()
    with caplog.at_level(logging.ERROR, logger=ledger_mod.__name__):
        rep_apply = worker.apply("ord-boom")
    assert rep_apply == DrainReport(hold=KindReport(failed=1))
    assert any(
        r.levelno == logging.ERROR
        and "auction_ledger.order_error" in r.message
        and r.exc_info is not None
        for r in caplog.records
    )

    # Clear the bug -> drain from a DIFFERENT pool proves the lock is free and retries ord-boom.
    del fake.fail_hold_events["auction:hold:ord-boom"]
    pool2 = env.make_pool(max_size=3, lock_timeout_ms=500)
    try:
        rep_retry = AuctionLedgerWorker(AuctionBook(pool2), pool2, fake).drain()
        assert rep_retry == DrainReport(hold=KindReport(applied=1))
    finally:
        pool2.close()
    assert fake.balance("ws-1") == 8_000
    env.assert_invariants()


def test_l2_base_exception_is_not_swallowed_and_releases_lock(env: LedgerEnv) -> None:
    class _FatalSignal(BaseException):
        pass

    book = env.book
    book.add_grade("pro")
    book.place_order(
        order_id="ord-base-exc",
        grade="pro",
        owner="ws-1",
        batch_id="b-base-exc",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=1_000,
        lifetime_seconds=3600,
    )

    def raise_base(workspace_id: str, amount: int, event_id: str) -> HoldOutcome | None:
        if event_id == "auction:hold:ord-base-exc":
            raise _FatalSignal("must not be caught")
        return None

    fake = FakeLedger(balances={"ws-1": 10_000}, on_hold=raise_base)
    worker = AuctionLedgerWorker(book, env.pool, fake)
    with pytest.raises(_FatalSignal, match="must not be caught"):
        worker.drain()

    # Advisory lock was released despite BaseException.
    fake.on_hold = None
    pool2 = env.make_pool(max_size=3, lock_timeout_ms=500)
    try:
        rep = AuctionLedgerWorker(AuctionBook(pool2), pool2, fake).drain()
        assert rep == DrainReport(hold=KindReport(applied=1))
    finally:
        pool2.close()
    env.assert_invariants()


# --- (d) Per-order exclusion with real connections and no sleeps -------------


def test_concurrent_drain_skips_locked_order_does_not_block_book_and_applies_others(
    env: LedgerEnv,
) -> None:
    book = env.book
    book.add_grade("pro")
    book.place_order(
        order_id="ord-locked",
        grade="pro",
        owner="ws-1",
        batch_id="b-locked",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=1_000,
        lifetime_seconds=3600,
    )
    book.place_order(
        order_id="ord-free",
        grade="pro",
        owner="ws-2",
        batch_id="b-free",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=1_000,
        lifetime_seconds=3600,
    )

    entered_hold = threading.Event()
    allow_hold_finish = threading.Event()

    def hold_hook(workspace_id: str, amount: int, event_id: str) -> HoldOutcome | None:
        if event_id == "auction:hold:ord-locked":
            entered_hold.set()
            assert allow_hold_finish.wait(timeout=5.0), "timed out waiting for release signal"
        return None

    fake = FakeLedger(balances={"ws-1": 10_000, "ws-2": 10_000}, on_hold=hold_hook)
    pool2 = env.make_pool(max_size=3, lock_timeout_ms=500)
    book2 = AuctionBook(pool2)
    worker_a = AuctionLedgerWorker(book, env.pool, fake)
    worker_b = AuctionLedgerWorker(book2, pool2, fake)

    result_a: list[DrainReport] = []
    errors_a: list[BaseException] = []

    def run_a() -> None:
        try:
            result_a.append(worker_a.apply("ord-locked"))
        except BaseException as exc:
            errors_a.append(exc)

    thread_a = threading.Thread(target=run_a)
    thread_a.start()
    try:
        assert entered_hold.wait(timeout=5.0), "worker A never entered ledger.hold"

        # 1. While worker A is paused inside ledger.hold, the advisory lock connection
        #    must NOT be idle in transaction.
        with env.open_raw_connection(autocommit=True) as obs:
            idle_in_tx = obs.execute(
                """
                SELECT count(*)
                FROM pg_stat_activity
                WHERE datname = current_database()
                  AND state = 'idle in transaction'
                  AND query LIKE '%pg_try_advisory_lock%'
                """
            ).fetchone()
            assert idle_in_tx == (0,)

        # 2. Book mutations on the SAME order (cancel) and new orders must NOT block.
        book2.place_order(
            order_id="ord-new-during-hold",
            grade="pro",
            owner="ws-3",
            batch_id="b-new-during-hold",
            limit_price=50_000_000,
            quantity=1,
            hold_microdollars=500,
            lifetime_seconds=3600,
        )
        book2.cancel_order("ord-locked")

        # 3. Worker B's drain must skip ord-locked, make NO ledger call for it,
        #    and still apply ord-free and ord-new-during-hold.
        fake.balances["ws-3"] = 5_000  # type: ignore[index]
        report_b = worker_b.drain()
        assert report_b.hold.skipped == 1
        assert report_b.release.skipped == 1  # ord-locked now also has a pending release
        assert report_b.hold.applied == 2
        assert sum(1 for c in fake.calls if c.event_id == "auction:hold:ord-locked") == 1
    finally:
        allow_hold_finish.set()
        thread_a.join(timeout=5.0)
        pool2.close()

    assert not thread_a.is_alive()
    assert not errors_a
    assert len(result_a) == 1
    # Worker A applied ord-locked's hold AND then saw the cancel-created release and returned it!
    assert result_a[0] == DrainReport(
        hold=KindReport(applied=1),
        release=KindReport(applied=1),
    )
    assert fake.balance("ws-1") == 10_000
    assert fake.balance("ws-2") == 9_000
    assert fake.balance("ws-3") == 4_500
    assert book.pending_ledger_instructions() == ()
    env.assert_invariants()


def test_refused_hold_topup_race_never_debits_rejected_order(env: LedgerEnv) -> None:
    """The core exclusion race from the specification.

    Worker A receives ``insufficient`` from the ledger and is paused before
    calling ``record_hold_result(..., refused=True)``. Meanwhile the buyer tops
    up and Worker B runs a drain. Worker B must skip the order and never get
    the hold accepted. After Worker A records the refusal and releases the
    lock, a subsequent drain must still never retry the refused hold.
    """
    book = env.book
    book.add_grade("pro")
    book.place_order(
        order_id="ord-race",
        grade="pro",
        owner="ws-race",
        batch_id="b-race",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=1_000,
        lifetime_seconds=3600,
    )

    refusal_decided = threading.Event()
    allow_a_return = threading.Event()
    first_call = True

    def hold_hook(workspace_id: str, amount: int, event_id: str) -> HoldOutcome | None:
        nonlocal first_call
        if event_id == "auction:hold:ord-race" and first_call:
            first_call = False
            # Confirm balance is genuinely insufficient right now, just like the real store.
            assert fake.balance(workspace_id) < amount
            refusal_decided.set()
            assert allow_a_return.wait(timeout=5.0), "timed out waiting to finish worker A"
            return HoldOutcome.REFUSED
        return None

    fake = FakeLedger(balances={"ws-race": 100}, on_hold=hold_hook)
    pool2 = env.make_pool(max_size=3, lock_timeout_ms=500)
    book2 = AuctionBook(pool2)
    worker_a = AuctionLedgerWorker(book, env.pool, fake)
    worker_b = AuctionLedgerWorker(book2, pool2, fake)

    result_a: list[DrainReport] = []
    errors_a: list[BaseException] = []

    def run_a() -> None:
        try:
            result_a.append(worker_a.drain())
        except BaseException as exc:
            errors_a.append(exc)

    thread_a = threading.Thread(target=run_a)
    thread_a.start()
    try:
        assert refusal_decided.wait(timeout=5.0)
        # Buyer tops up AFTER Worker A was told insufficient, BEFORE A writes refusal.
        fake.top_up("ws-race", 5_000)
        assert fake.balance("ws-race") == 5_100

        # Worker B drains concurrently: MUST skip ord-race and NOT call ledger.hold.
        rep_b = worker_b.drain()
        assert rep_b == DrainReport(hold=KindReport(skipped=1))
        assert fake.accepted_debits == {}
        assert fake.balance("ws-race") == 5_100
    finally:
        allow_a_return.set()
        thread_a.join(timeout=5.0)

    try:
        assert not thread_a.is_alive()
        assert not errors_a
        assert result_a == [
            DrainReport(
                hold=KindReport(refused=1),
                release=KindReport(applied=1),
            )
        ]

        # Even after Worker A finishes and releases the lock, another drain must NEVER retry the hold.
        rep_b_after = worker_b.drain()
        assert rep_b_after == DrainReport()
    finally:
        pool2.close()

    order = book.get_order("ord-race")
    assert order is not None and order.state.status is OrderStatus.REJECTED
    assert fake.accepted_debits == {}
    assert fake.accepted_credits == {}
    assert fake.balance("ws-race") == 5_100
    assert len(fake.calls) == 1
    env.assert_invariants()


def test_post_lock_reread_skips_instruction_applied_before_lock_acquired(env: LedgerEnv) -> None:
    """If Worker B fetched a pending hold before Worker A applied it, B must
    re-read after acquiring the lock and make no ledger call."""
    book = env.book
    book.add_grade("pro")
    book.place_order(
        order_id="ord-stale",
        grade="pro",
        owner="ws-stale",
        batch_id="b-stale",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=1_000,
        lifetime_seconds=3600,
    )

    fetched_pending = threading.Event()
    allow_continue = threading.Event()

    class PausingReaderBook:
        def __init__(self, inner: AuctionBook) -> None:
            self._inner = inner

        def pending_ledger_instructions(
            self, *, limit: int = 100, order_id: str | None = None, after_outbox_id: int = 0
        ) -> tuple[LedgerInstruction, ...]:
            rows = self._inner.pending_ledger_instructions(
                limit=limit, order_id=order_id, after_outbox_id=after_outbox_id
            )
            fetched_pending.set()
            assert allow_continue.wait(timeout=5.0)
            return rows

        def get_order(self, order_id: str) -> Order | None:
            return self._inner.get_order(order_id)

        def get_grant(self, grant_id: str) -> Grant | None:
            return self._inner.get_grant(grant_id)

        def list_order_outbox(self, order_id: str) -> tuple[LedgerInstruction, ...]:
            return self._inner.list_order_outbox(order_id)

        def record_hold_result(self, order_id: str, *, refused: bool = False) -> Order:
            return self._inner.record_hold_result(order_id, refused=refused)

        def mark_ledger_instruction_applied(self, outbox_id: int) -> LedgerInstruction:
            return self._inner.mark_ledger_instruction_applied(outbox_id)

    fake = FakeLedger(balances={"ws-stale": 100})  # insufficient initially
    pool2 = env.make_pool(max_size=3, lock_timeout_ms=500)
    worker_a = AuctionLedgerWorker(book, env.pool, fake)
    worker_b = AuctionLedgerWorker(PausingReaderBook(AuctionBook(pool2)), pool2, fake)

    result_b: list[DrainReport] = []
    errors_b: list[BaseException] = []

    def run_b() -> None:
        try:
            result_b.append(worker_b.drain())
        except BaseException as exc:
            errors_b.append(exc)

    thread_b = threading.Thread(target=run_b)
    thread_b.start()
    try:
        assert fetched_pending.wait(timeout=5.0)
        # Worker A refuses the hold and finishes its release while B holds the stale pending list.
        rep_a = worker_a.drain()
        assert rep_a == DrainReport(
            hold=KindReport(refused=1),
            release=KindReport(applied=1),
        )
        # Top up so a stray retry by B would wrongly debit the workspace.
        fake.top_up("ws-stale", 5_000)
        fake.calls.clear()
    finally:
        allow_continue.set()
        thread_b.join(timeout=5.0)
        pool2.close()

    assert not thread_b.is_alive()
    assert not errors_b
    assert result_b == [DrainReport()]
    assert fake.calls == []
    assert fake.accepted_debits == {}
    assert fake.balance("ws-stale") == 5_100
    env.assert_invariants()


# --- (e) Real InMemoryStore integration --------------------------------------


def test_real_in_memory_store_end_to_end_balances_movements_and_rejection(
    env: LedgerEnv,
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = InMemoryStore()
    u1 = store.ensure_user("buyer-1", "buyer1@example.com")
    ws1 = store.create_workspace(str(u1.id), "ws-1", trial_credit_microdollars=0)
    ws1_id = str(ws1.id)
    assert store.credit_workspace_once(ws1_id, 100_000, "evt-seed-ws1") is True

    u2 = store.ensure_user("buyer-2", "buyer2@example.com")
    ws2 = store.create_workspace(str(u2.id), "ws-2", trial_credit_microdollars=0)
    ws2_id = str(ws2.id)
    assert store.credit_workspace_once(ws2_id, 500, "evt-seed-ws2") is True

    u_seller = store.ensure_user("seller-1", "seller1@example.com")
    ws_seller = store.create_workspace(str(u_seller.id), "ws-seller", trial_credit_microdollars=0)
    ws_seller_id = str(ws_seller.id)

    book = env.book
    _setup_grade_and_offer(book, seller=ws_seller_id, limit_price=30_000_000, max_concurrency=10)
    ledger = StoreAuctionLedger(store)
    worker = AuctionLedgerWorker(book, env.pool, ledger)

    caplog.set_level(logging.INFO, logger=ledger_mod.__name__)

    # Place affordable order for ws1.
    book.place_order(
        order_id="ord-store-1",
        grade="pro",
        owner=ws1_id,
        batch_id="b-store-1",
        limit_price=50_000_000,
        quantity=2,
        hold_microdollars=40_000,
        lifetime_seconds=3600,
    )
    # Before drain: balance untouched.
    s0 = live_credit_summary(ws1_id, store=store)
    assert s0 is not None and s0["available"] == 100_000

    # Drain hold -> available drops by the full hold and movement of kind auction_hold is recorded.
    rep_hold = worker.drain()
    assert rep_hold == DrainReport(hold=KindReport(applied=1))
    s1 = live_credit_summary(ws1_id, store=store)
    assert s1 is not None and s1["available"] == 60_000 and s1["total_credits"] == 60_000
    movements = store.list_credit_movements(ws1_id)
    assert [(m.kind, m.amount_microdollars, m.movement_id) for m in movements] == [
        ("auction_hold", -40_000, "auction:hold:ord-store-1")
    ]

    # Match and settle 1 of 2 requests -> only charge is pending (no release yet),
    # verifying charge moves nothing on buyer's balance while crediting the seller.
    book.run_round("pro")
    grant = book.claim_grants("gw-1", limit=1)[0]
    book.settle_grant(
        grant.grant_id,
        "gw-1",
        delivered_quantity=1,
        input_tokens=50_000,
        output_tokens=2_000,
        fee_bps=1500,
    )
    charge = usage_cost_microdollars(30_000_000, input_tokens=50_000, output_tokens=2_000)
    assert 0 < charge < 40_000

    rep_charge = worker.drain()
    assert rep_charge == DrainReport(charge=KindReport(applied=1))
    s2 = live_credit_summary(ws1_id, store=store)
    assert s2 is not None and s2["available"] == 60_000
    expected_provider, _expected_fee = split_fee(charge, 1500)
    s_seller = live_credit_summary(ws_seller_id, store=store)
    assert s_seller is not None and s_seller["available"] == expected_provider
    assert s_seller["total_credits"] == expected_provider

    # Cancel remaining open unit -> order is final and release returns unused hold.
    book.cancel_order("ord-store-1")
    rep_rel = worker.drain()
    assert rep_rel == DrainReport(release=KindReport(applied=1))
    s3 = live_credit_summary(ws1_id, store=store)
    assert s3 is not None
    assert s3["available"] == 100_000 - charge
    assert s3["total_credits"] == 100_000 - charge

    # Unaffordable order for ws2 -> rejected, balance untouched, no movements.
    book.place_order(
        order_id="ord-store-unaffordable",
        grade="pro",
        owner=ws2_id,
        batch_id="b-store-unaffordable",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=1_000,
        lifetime_seconds=3600,
    )
    rep_ref = worker.drain()
    assert rep_ref == DrainReport(
        hold=KindReport(refused=1),
        release=KindReport(applied=1),
    )
    ord2 = book.get_order("ord-store-unaffordable")
    assert ord2 is not None and ord2.state.status is OrderStatus.REJECTED
    s_ws2 = live_credit_summary(ws2_id, store=store)
    assert s_ws2 is not None and s_ws2["available"] == 500 and s_ws2["total_credits"] == 500
    assert store.list_credit_movements(ws2_id) == []

    # Replaying a drain changes nothing.
    rep_again = worker.drain()
    assert rep_again == DrainReport()
    s_ws1_after = live_credit_summary(ws1_id, store=store)
    assert s_ws1_after == s3
    s_ws2_after = live_credit_summary(ws2_id, store=store)
    assert s_ws2_after == s_ws2

    # Missing credit account on release leaves the release pending and lets other orders drain.
    book.place_order(
        order_id="ord-missing-acct",
        grade="pro",
        owner=ws1_id,
        batch_id="b-missing-acct",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=1_000,
        lifetime_seconds=3600,
    )
    assert worker.apply("ord-missing-acct").hold.applied == 1
    book.cancel_order("ord-missing-acct")
    # Simulate missing credit account on release while another order waits.
    del store.credit_money[ws1_id]
    book.place_order(
        order_id="ord-ws2-ok",
        grade="pro",
        owner=ws2_id,
        batch_id="b-ws2-ok",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=200,
        lifetime_seconds=3600,
    )
    rep_missing = worker.drain()
    assert rep_missing == DrainReport(
        hold=KindReport(applied=1),
        release=KindReport(failed=1),
    )
    assert len(book.pending_ledger_instructions(order_id="ord-missing-acct")) == 1
    ord_ws2_ok = book.get_order("ord-ws2-ok")
    assert ord_ws2_ok is not None and ord_ws2_ok.state.status is OrderStatus.NEW
    # Logs contain IDs only, never owner email or user details.
    all_log_text = "\n".join(r.message for r in caplog.records)
    assert "buyer1@example.com" not in all_log_text
    assert "buyer2@example.com" not in all_log_text
    assert "seller1@example.com" not in all_log_text
    assert "auction_ledger.applied" in all_log_text
    assert "auction_ledger.failed" in all_log_text
    assert f"provider_workspace_id={ws_seller_id}" in all_log_text
    assert f"fee_microdollars={_expected_fee}" in all_log_text
    env.assert_invariants()


# --- (f) Model-based randomized test -----------------------------------------


def test_model_based_interleaved_book_operations_and_faulty_drains(env: LedgerEnv) -> None:
    rng = random.Random(20261205)  # noqa: S311 - deterministic test seed
    book = env.book
    book.add_grade("pro")
    for idx, (seller, price, cap) in enumerate(
        [("ws-seller-1", 20_000_000, 4), ("ws-seller-2", 35_000_000, 4)], start=1
    ):
        book.place_offer(
            offer_id=f"off-{idx}",
            grade="pro",
            owner=seller,
            provider=f"p-{idx}",
            model=f"m-{idx}",
            limit_price=price,
            max_concurrency=cap,
        )
        book.resume_offer(f"off-{idx}")

    buyers = ["ws-buyer-1", "ws-buyer-2", "ws-buyer-3"]
    state = {"allow_faults": True, "errors_injected": 0}

    def fault_or_refuse_hold(workspace_id: str, amount: int, event_id: str) -> HoldOutcome | None:
        if not state["allow_faults"]:
            return None
        if event_id in fake.accepted_debits:
            return None
        roll = rng.random()
        if roll < 0.18:
            state["errors_injected"] += 1
            raise (TimeoutError("injected hold timeout") if rng.random() < 0.5 else LedgerError("injected hold err"))
        if roll < 0.42:
            return HoldOutcome.REFUSED
        return None

    def fault_charge(workspace_id: str, amount: int, event_id: str) -> None:
        if state["allow_faults"] and event_id not in fake.accepted_credits and rng.random() < 0.25:
            state["errors_injected"] += 1
            raise StoreUnavailable("injected charge unavailable")

    def fault_release(workspace_id: str, amount: int, event_id: str) -> None:
        if state["allow_faults"] and event_id not in fake.accepted_credits and rng.random() < 0.25:
            state["errors_injected"] += 1
            raise LedgerError("injected release error")

    fake = FakeLedger(
        on_hold=fault_or_refuse_hold,
        on_charge=fault_charge,
        on_release=fault_release,
    )
    worker = AuctionLedgerWorker(book, env.pool, fake)

    all_orders: list[str] = []
    order_req_caps: dict[str, tuple[int, int]] = {}
    counts = {
        "placed": 0,
        "canceled": 0,
        "cancel_before_hold": 0,
        "rounds": 0,
        "claimed": 0,
        "settled": 0,
        "lapsed": 0,
        "expired": 0,
        "drains": 0,
        "crash_replays": 0,
    }

    def check_live_ledger_invariants() -> None:
        for oid, debits in fake.debits_by_order.items():
            assert len(debits) <= 1, f"order {oid} debited more than once: {debits}"
        for oid, credits in fake.credits_by_order.items():
            assert len(credits) <= 1, f"order {oid} credited more than once: {credits}"
            debits = fake.debits_by_order.get(oid, [])
            assert len(debits) == 1, f"order {oid} credited without landed debit: {credits}"
            assert sum(credits) <= sum(debits), f"order {oid} credit {credits} > debit {debits}"

    # Seed initial orders so early rounds have liquidity.
    def place_one(*, allow_zero_hold: bool = True) -> None:
        idx = counts["placed"]
        oid = f"ord-mb-{idx:03d}"
        buyer = rng.choice(buyers)
        qty = rng.randint(1, 4)
        limit_price = rng.choice([25_000_000, 40_000_000, 55_000_000])
        if allow_zero_hold and idx > 0 and idx % 17 == 0:
            in_cap, out_cap = 0, 0
            hold = 0
        else:
            in_cap = rng.randint(20_000, 60_000)
            out_cap = rng.randint(2_000, 10_000)
            hold = order_hold_microdollars(limit_price, [(in_cap, out_cap)] * qty)
        book.place_order(
            order_id=oid,
            grade="pro",
            owner=buyer,
            batch_id=f"batch-mb-{idx:03d}",
            limit_price=limit_price,
            quantity=qty,
            hold_microdollars=hold,
            lifetime_seconds=3600,
            on_deadline=rng.choice([OnDeadline.SPOT, OnDeadline.CANCEL]),
        )
        all_orders.append(oid)
        order_req_caps[oid] = (in_cap, out_cap)
        counts["placed"] += 1

    for _ in range(8):
        place_one(allow_zero_hold=False)

    for _step in range(180):
        orders_now = {oid: o for oid in all_orders if (o := book.get_order(oid)) is not None}
        all_grants = [g for oid in all_orders for g in book.list_order_grants(oid)]
        offered_grants = [g for g in all_grants if g.status is GrantStatus.OFFERED]
        claimed_grants = [g for g in all_grants if g.status is GrantStatus.CLAIMED]
        cancelable = [
            o
            for o in orders_now.values()
            if o.state.status
            in (OrderStatus.PENDING_NEW, OrderStatus.NEW, OrderStatus.PARTIALLY_FILLED)
            or (o.state.status is OrderStatus.FILLED and o.state.granted > 0)
        ]
        expirable = [
            o
            for o in orders_now.values()
            if o.state.status in (OrderStatus.NEW, OrderStatus.PARTIALLY_FILLED)
        ]

        choices: list[str] = ["place", "drain", "drain", "round", "round"]
        if all_orders:
            choices.append("apply_one")
        if cancelable:
            choices.append("cancel")
        if offered_grants:
            choices.extend(["claim", "claim", "claim"])
        if claimed_grants:
            choices.extend(["settle", "settle", "settle", "settle"])
        if offered_grants or claimed_grants:
            choices.append("lapse")
        if expirable:
            choices.append("expire")
        if counts["placed"] >= 32:
            choices = [c for c in choices if c != "place"]

        action = rng.choice(choices)

        if action == "place":
            place_one()
        elif action == "drain":
            if rng.random() < 0.08:
                # Occasional single-shot book crash between ledger and book report.
                crashy = _FailOnceBookWrapper(
                    book,
                    fail_record_hold_once=rng.random() < 0.5,
                    fail_mark_applied_once=True,
                )
                rep_crash = AuctionLedgerWorker(crashy, env.pool, fake).drain(
                    limit=rng.choice([1, 3, 10])
                )
                if rep_crash.failed > 0:
                    counts["crash_replays"] += 1
            else:
                worker.drain(limit=rng.choice([1, 2, 5, 20]))
            counts["drains"] += 1
        elif action == "apply_one":
            worker.apply(rng.choice(all_orders))
            counts["drains"] += 1
        elif action == "cancel":
            target = rng.choice(cancelable)
            if target.state.status is OrderStatus.PENDING_NEW:
                counts["cancel_before_hold"] += 1
            book.cancel_order(target.order_id)
            counts["canceled"] += 1
        elif action == "round":
            book.run_round("pro")
            counts["rounds"] += 1
        elif action == "claim":
            claimed = book.claim_grants("gw-mb", limit=rng.randint(1, 3), lease_seconds=300)
            counts["claimed"] += len(claimed)
        elif action == "settle":
            g = rng.choice(claimed_grants)
            in_cap, out_cap = order_req_caps[g.order_id]
            delivered = 0 if rng.random() < 0.15 else rng.randint(1, g.quantity)
            if delivered == 0 or (in_cap == 0 and out_cap == 0):
                in_tok = out_tok = cached_tok = 0
            else:
                in_tok = rng.randint(1_000, max(1_000, in_cap * delivered))
                out_tok = rng.randint(100, max(100, out_cap * delivered))
                cached_tok = 0
            book.settle_grant(
                g.grant_id,
                "gw-mb",
                delivered_quantity=delivered,
                input_tokens=in_tok,
                output_tokens=out_tok,
                cached_tokens=cached_tok,
                fee_bps=rng.choice([0, 500, 1500, 2500]),
            )
            counts["settled"] += 1
        elif action == "lapse":
            if claimed_grants and (not offered_grants or rng.random() < 0.5):
                env.expire_grant_lease(rng.choice(claimed_grants).grant_id)
            else:
                env.age_offered_grant(rng.choice(offered_grants).grant_id, age_seconds=120)
            lapsed = book.lapse_grants(offered_max_age_seconds=60)
            counts["lapsed"] += len(lapsed.grants)
        elif action == "expire":
            target = rng.choice(expirable)
            env.expire_order_deadline(target.order_id)
            res = book.run_round("pro")
            counts["expired"] += len(res.expired_order_ids)

        check_live_ledger_invariants()

    # Place one final live order right before quiescence so non-final landed orders
    # are also verified alongside final orders.
    place_one(allow_zero_hold=False)

    # Quiescence: disable faults/refusals and drain until nothing is pending.
    state["allow_faults"] = False
    for _ in range(100):
        rep = worker.drain(limit=10)
        if not rep.more_remain and not book.pending_ledger_instructions(limit=1):
            break
    else:
        pytest.fail("outbox did not reach quiescence")

    assert book.pending_ledger_instructions() == ()
    check_live_ledger_invariants()
    env.assert_invariants()

    holds_accepted = 0
    holds_refused = 0
    charges_applied = 0
    releases_positive = 0
    releases_zero = 0
    releases_on_refused = 0
    non_final_landed = 0

    for oid in all_orders:
        order = book.get_order(oid)
        assert order is not None
        outbox = book.list_order_outbox(oid)
        holds = [r for r in outbox if r.kind is OutboxKind.HOLD]
        charges = [r for r in outbox if r.kind is OutboxKind.CHARGE]
        releases = [r for r in outbox if r.kind is OutboxKind.RELEASE]
        assert len(holds) == 1 and holds[0].applied_at is not None
        hold_row = holds[0]
        assert all(r.applied_at is not None for r in outbox)
        charges_applied += len(charges)
        for ch in charges:
            assert ch.grant_id is not None
            grant_row = book.get_grant(ch.grant_id)
            assert grant_row is not None
            if ch.provider_microdollars > 0:
                assert fake.provider_credits_by_grant.get(ch.grant_id) == [
                    (grant_row.seller, ch.provider_microdollars)
                ]
            else:
                assert fake.provider_credits_by_grant.get(ch.grant_id) is None

        debits = fake.debits_by_order.get(oid, [])
        credits = fake.credits_by_order.get(oid, [])
        assert len(debits) <= 1
        assert len(credits) <= 1

        if hold_row.refused:
            holds_refused += 1
            assert debits == [] and credits == []
            assert charges == []
            assert len(releases) == 1
            releases_on_refused += 1
        else:
            holds_accepted += 1
            if order.hold_microdollars == 0:
                assert debits == [] and credits == []
            else:
                assert debits == [order.hold_microdollars]
            if order.state.is_final:
                assert len(releases) == 1
                expected_rel = order.hold_microdollars - order.charged_microdollars
                assert releases[0].amount_microdollars == expected_rel
                assert sum(debits) - sum(credits) == order.charged_microdollars
                if expected_rel > 0:
                    assert credits == [expected_rel]
                    releases_positive += 1
                else:
                    assert credits == []
                    releases_zero += 1
            else:
                assert releases == []
                assert credits == []
                assert sum(debits) - sum(credits) == order.hold_microdollars
                non_final_landed += 1

    print(
        f"model_based_counts: placed={counts['placed']} holds_accepted={holds_accepted} "
        f"holds_refused={holds_refused} charges_applied={charges_applied} "
        f"releases_positive={releases_positive} releases_zero={releases_zero} "
        f"releases_on_refused={releases_on_refused} non_final_landed={non_final_landed} "
        f"settled={counts['settled']} canceled={counts['canceled']} "
        f"expired={counts['expired']} lapsed={counts['lapsed']} "
        f"errors_injected={state['errors_injected']} crash_replays={counts['crash_replays']}"
    )

    # Coverage floors so the test fails if it stops exercising critical paths.
    assert holds_accepted >= 10
    assert holds_refused >= 3
    assert charges_applied >= 5
    assert releases_positive >= 5
    assert releases_on_refused >= 3
    assert non_final_landed >= 1
    assert state["errors_injected"] >= 3
    assert counts["canceled"] >= 2
    assert counts["expired"] >= 1
    assert counts["lapsed"] >= 1


# --- (g) Defence-in-depth checks ---------------------------------------------


def test_defence_refuses_corrupted_hold_and_release_amounts_in_db(
    env: LedgerEnv,
    caplog: pytest.LogCaptureFixture,
) -> None:
    book = env.book
    book.add_grade("pro")

    # 1. Corrupt a hold row directly in PostgreSQL: order.hold_microdollars=1_000, outbox hold=9_999.
    with env.pool.connection() as conn, conn.transaction():
        conn.execute(
            """
            INSERT INTO auction_orders (
                order_id, grade, owner, batch_id, status, limit_price,
                deadline, on_deadline, quantity, open_quantity, granted_quantity,
                done_quantity, hold_microdollars, charged_microdollars
            )
            VALUES (
                'ord-bad-hold', 'pro', 'ws-victim', 'b-bad-hold', 'pending_new', 50000000,
                now() + interval '1 hour', 'spot', 1, 1, 0, 0, 1000, 0
            )
            """
        )
        conn.execute(
            """
            INSERT INTO auction_ledger_outbox (kind, order_id, amount_microdollars, idempotency_key)
            VALUES ('hold', 'ord-bad-hold', 9999, 'hold:ord-bad-hold')
            """
        )

    # 2. Corrupt a release row directly in PostgreSQL: hold=2_000, no charges, release=2_500 (too high!).
    book.place_order(
        order_id="ord-bad-rel",
        grade="pro",
        owner="ws-victim",
        batch_id="b-bad-rel",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=2_000,
        lifetime_seconds=3600,
    )
    fake = FakeLedger(balances={"ws-victim": 100_000, "ws-good": 100_000})
    worker = AuctionLedgerWorker(book, env.pool, fake)
    assert worker.apply("ord-bad-rel").hold.applied == 1

    with env.pool.connection() as conn, conn.transaction():
        conn.execute(
            """
            UPDATE auction_orders
            SET status = 'canceled', open_quantity = 0
            WHERE order_id = 'ord-bad-rel'
            """
        )
        conn.execute(
            """
            INSERT INTO auction_ledger_outbox (kind, order_id, amount_microdollars, idempotency_key)
            VALUES ('release', 'ord-bad-rel', 2500, 'release:ord-bad-rel')
            """
        )

    # 2b. Corrupt a release row WITH an applied charge: release ignores the charge (equals full hold).
    book.place_offer(
        offer_id="off-def",
        grade="pro",
        owner="ws-seller",
        provider="p-def",
        model="m-def",
        limit_price=30_000_000,
        max_concurrency=5,
    )
    book.resume_offer("off-def")
    book.place_order(
        order_id="ord-bad-rel-charged",
        grade="pro",
        owner="ws-victim",
        batch_id="b-bad-rel-charged",
        limit_price=50_000_000,
        quantity=2,
        hold_microdollars=20_000,
        lifetime_seconds=3600,
    )
    assert worker.apply("ord-bad-rel-charged").hold.applied == 1
    book.run_round("pro")
    g_def = book.claim_grants("gw-1", limit=1)[0]
    # Settle 1 of 2 delivered (so order stays PARTIALLY_FILLED, no release written yet).
    book.settle_grant(
        g_def.grant_id,
        "gw-1",
        delivered_quantity=1,
        input_tokens=10_000,
        output_tokens=1_000,
        fee_bps=1000,
    )
    assert worker.apply("ord-bad-rel-charged").charge.applied == 1
    with env.pool.connection() as conn, conn.transaction():
        conn.execute(
            """
            UPDATE auction_orders
            SET status = 'canceled', open_quantity = 0
            WHERE order_id = 'ord-bad-rel-charged'
            """
        )
        # Wrong release: full hold 20_000 instead of 20_000 - charge!
        conn.execute(
            """
            INSERT INTO auction_ledger_outbox (kind, order_id, amount_microdollars, idempotency_key)
            VALUES ('release', 'ord-bad-rel-charged', 20000, 'release:ord-bad-rel-charged')
            """
        )

    # 3. Also add a healthy order in the same batch to verify isolation.
    book.place_order(
        order_id="ord-healthy",
        grade="pro",
        owner="ws-good",
        batch_id="b-healthy",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=500,
        lifetime_seconds=3600,
    )

    fake.calls.clear()
    with caplog.at_level(logging.ERROR, logger=ledger_mod.__name__):
        rep = worker.drain()

    assert rep == DrainReport(
        hold=KindReport(applied=1, failed=1),
        release=KindReport(failed=2),
    )
    # NO ledger call made for any corrupted order; only ord-healthy called the ledger.
    assert fake.calls == [LedgerCall("hold", "ws-good", 500, "auction:hold:ord-healthy")]
    assert len(book.pending_ledger_instructions(order_id="ord-bad-hold")) == 1
    assert len(book.pending_ledger_instructions(order_id="ord-bad-rel")) == 1
    assert len(book.pending_ledger_instructions(order_id="ord-bad-rel-charged")) == 1

    error_msgs = [r.message for r in caplog.records if r.levelno == logging.ERROR]
    assert any("hold_amount_mismatch" in m and "ord-bad-hold" in m for m in error_msgs)
    assert any("release_amount_mismatch" in m and "ord-bad-rel" in m for m in error_msgs)
    assert any("release_amount_mismatch" in m and "ord-bad-rel-charged" in m for m in error_msgs)


def test_defence_refuses_release_with_unapplied_earlier_charge_or_non_final_order(
    env: LedgerEnv,
    caplog: pytest.LogCaptureFixture,
) -> None:
    book = env.book
    book.add_grade("pro")
    book.place_order(
        order_id="ord-corrupt-seq",
        grade="pro",
        owner="ws-1",
        batch_id="b-corrupt-seq",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=1_000,
        lifetime_seconds=3600,
    )
    fake = FakeLedger(balances={"ws-1": 10_000})
    now = datetime.now(UTC)

    # Wrapped reader simulating a release returned with an unapplied charge whose outbox_id > release
    # (or earlier row unapplied), AND a non-final order with a release row.
    class CorruptReaderBook:
        def __init__(self, outbox_rows: tuple[LedgerInstruction, ...], order_obj: Order) -> None:
            self._rows = outbox_rows
            self._order = order_obj

        def pending_ledger_instructions(
            self, *, limit: int = 100, order_id: str | None = None, after_outbox_id: int = 0
        ) -> tuple[LedgerInstruction, ...]:
            return tuple(
                r for r in self._rows if r.applied_at is None and r.outbox_id > after_outbox_id
            )[:limit]

        def get_order(self, order_id: str) -> Order | None:
            return self._order

        def get_grant(self, grant_id: str) -> Grant | None:
            return None

        def list_order_outbox(self, order_id: str) -> tuple[LedgerInstruction, ...]:
            return self._rows

        def record_hold_result(self, order_id: str, *, refused: bool = False) -> Order:
            raise AssertionError("must not report corrupted row")

        def mark_ledger_instruction_applied(self, outbox_id: int) -> LedgerInstruction:
            raise AssertionError("must not mark corrupted row applied")

    base_order = book.get_order("ord-corrupt-seq")
    assert base_order is not None
    final_order = Order(
        order_id=base_order.order_id,
        grade=base_order.grade,
        owner=base_order.owner,
        batch_id=base_order.batch_id,
        api_key_hash=base_order.api_key_hash,
        state=OrderState(OrderStatus.CANCELED, 1, 0, 0, 0),
        limit_price=base_order.limit_price,
        limit_bps=base_order.limit_bps,
        deadline=base_order.deadline,
        on_deadline=base_order.on_deadline,
        hold_microdollars=1_000,
        charged_microdollars=0,
        sequence=base_order.sequence,
        created_at=base_order.created_at,
        updated_at=base_order.updated_at,
    )

    # Case 1: release row has lower outbox_id than an unapplied charge row.
    rows_bad_order = (
        LedgerInstruction(1, OutboxKind.HOLD, "ord-corrupt-seq", None, 1_000, 0, 0, "hold:ord-corrupt-seq", now, now, False),
        LedgerInstruction(2, OutboxKind.RELEASE, "ord-corrupt-seq", None, 700, 0, 0, "release:ord-corrupt-seq", now, None, False),
        LedgerInstruction(3, OutboxKind.CHARGE, "ord-corrupt-seq", "g-1", 300, 270, 30, "charge:g-1", now, None, False),
    )
    w1 = AuctionLedgerWorker(CorruptReaderBook(rows_bad_order, final_order), env.pool, fake)
    with caplog.at_level(logging.ERROR, logger=ledger_mod.__name__):
        rep1 = w1.apply("ord-corrupt-seq")
    assert rep1 == DrainReport(release=KindReport(failed=1))
    assert fake.calls == []

    # Case 2: release row on a non-final order.
    non_final_order = Order(
        order_id=base_order.order_id,
        grade=base_order.grade,
        owner=base_order.owner,
        batch_id=base_order.batch_id,
        api_key_hash=base_order.api_key_hash,
        state=OrderState(OrderStatus.NEW, 1, 1, 0, 0),
        limit_price=base_order.limit_price,
        limit_bps=base_order.limit_bps,
        deadline=base_order.deadline,
        on_deadline=base_order.on_deadline,
        hold_microdollars=1_000,
        charged_microdollars=0,
        sequence=base_order.sequence,
        created_at=base_order.created_at,
        updated_at=base_order.updated_at,
    )
    rows_non_final = (
        LedgerInstruction(1, OutboxKind.HOLD, "ord-corrupt-seq", None, 1_000, 0, 0, "hold:ord-corrupt-seq", now, now, False),
        LedgerInstruction(2, OutboxKind.RELEASE, "ord-corrupt-seq", None, 1_000, 0, 0, "release:ord-corrupt-seq", now, None, False),
    )
    w2 = AuctionLedgerWorker(CorruptReaderBook(rows_non_final, non_final_order), env.pool, fake)
    rep2 = w2.apply("ord-corrupt-seq")
    assert rep2 == DrainReport(release=KindReport(failed=1))
    assert fake.calls == []

    # Case 3: release row when hold was never applied (hold has outbox_id > release).
    rows_unapplied_hold = (
        LedgerInstruction(1, OutboxKind.RELEASE, "ord-corrupt-seq", None, 1_000, 0, 0, "release:ord-corrupt-seq", now, None, False),
        LedgerInstruction(2, OutboxKind.HOLD, "ord-corrupt-seq", None, 1_000, 0, 0, "hold:ord-corrupt-seq", now, None, False),
    )
    w3 = AuctionLedgerWorker(CorruptReaderBook(rows_unapplied_hold, final_order), env.pool, fake)
    rep3 = w3.apply("ord-corrupt-seq")
    assert rep3 == DrainReport(release=KindReport(failed=1))
    assert fake.calls == []


# --- (h) L6: Provider payout on charge ---------------------------------------


class _GrantOverrideBook:
    """Forwards ``AuctionBook`` calls while substituting ``get_grant``."""

    def __init__(self, inner: AuctionBook, override: Callable[[str], Grant | None]) -> None:
        self._inner = inner
        self._override = override

    def pending_ledger_instructions(
        self, *, limit: int = 100, order_id: str | None = None, after_outbox_id: int = 0
    ) -> tuple[LedgerInstruction, ...]:
        return self._inner.pending_ledger_instructions(
            limit=limit, order_id=order_id, after_outbox_id=after_outbox_id
        )

    def get_order(self, order_id: str) -> Order | None:
        return self._inner.get_order(order_id)

    def get_grant(self, grant_id: str) -> Grant | None:
        return self._override(grant_id)

    def list_order_outbox(self, order_id: str) -> tuple[LedgerInstruction, ...]:
        return self._inner.list_order_outbox(order_id)

    def record_hold_result(self, order_id: str, *, refused: bool = False) -> Order:
        return self._inner.record_hold_result(order_id, refused=refused)

    def mark_ledger_instruction_applied(self, outbox_id: int) -> LedgerInstruction:
        return self._inner.mark_ledger_instruction_applied(outbox_id)


def _setup_pending_charge(
    env: LedgerEnv,
    *,
    order_id: str = "ord-ch",
    buyer: str = "ws-buyer",
    seller: str = "ws-seller",
    fee_bps: int = 550,
) -> tuple[Grant, int, int, int]:
    book = env.book
    _setup_grade_and_offer(book, seller=seller, limit_price=30_000_000, max_concurrency=4)
    fake_init = FakeLedger(balances={buyer: 100_000})
    book.place_order(
        order_id=order_id,
        grade="pro",
        owner=buyer,
        batch_id=f"b-{order_id}",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=50_000,
        lifetime_seconds=3600,
    )
    assert AuctionLedgerWorker(book, env.pool, fake_init).apply(order_id).hold.applied == 1
    book.run_round("pro")
    grant = book.claim_grants("gw-1", limit=1)[0]
    settled = book.settle_grant(
        grant.grant_id,
        "gw-1",
        delivered_quantity=1,
        input_tokens=10_001,
        output_tokens=1_001,
        fee_bps=fee_bps,
    )
    charge = settled.charged_microdollars
    provider_share, fee = split_fee(charge, fee_bps)
    return settled, charge, provider_share, fee


def test_charge_pays_provider_exact_share_idempotently_and_keeps_fee(
    env: LedgerEnv,
    caplog: pytest.LogCaptureFixture,
) -> None:
    book = env.book
    grant, charge, provider_share, fee = _setup_pending_charge(
        env, order_id="ord-l6-idemp", buyer="ws-buyer", seller="ws-seller", fee_bps=550
    )
    assert provider_share > 0 and fee > 0 and provider_share + fee == charge
    charge_event = f"auction:charge:{grant.grant_id}"

    fake = FakeLedger(balances={"ws-buyer": 50_000, "ws-seller": 1_000})
    # Crash once between pay_provider and mark_ledger_instruction_applied.
    crashy = _FailOnceBookWrapper(book, fail_mark_applied_once=True)
    rep_crash = AuctionLedgerWorker(crashy, env.pool, fake).apply("ord-l6-idemp")
    assert rep_crash == DrainReport(charge=KindReport(failed=1))

    # Provider was credited once; charge row is still pending.
    assert fake.balance("ws-seller") == 1_000 + provider_share
    assert fake.provider_credits_by_grant == {grant.grant_id: [("ws-seller", provider_share)]}
    assert [r.kind for r in book.pending_ledger_instructions(order_id="ord-l6-idemp")] == [
        OutboxKind.CHARGE,
        OutboxKind.RELEASE,
    ]

    # A second worker on a separate pool replays: credits once, marks charge and release applied.
    pool2 = env.make_pool(max_size=3, lock_timeout_ms=500)
    try:
        worker2 = AuctionLedgerWorker(AuctionBook(pool2), pool2, fake)
        with caplog.at_level(logging.INFO, logger=ledger_mod.__name__):
            rep = worker2.drain()
    finally:
        pool2.close()

    assert rep == DrainReport(
        charge=KindReport(applied=1),
        release=KindReport(applied=1),
    )
    # Exactly provider_share credited to seller under charge_event; nobody credited with fee.
    assert fake.balance("ws-seller") == 1_000 + provider_share
    assert fake.provider_credits_by_grant == {grant.grant_id: [("ws-seller", provider_share)]}
    assert fake.accepted_credits[charge_event] == ("ws-seller", provider_share)
    assert set(fake.balances or {}) == {"ws-buyer", "ws-seller"}
    assert fake.balance("ws-buyer") == 50_000 + (50_000 - charge)
    # Applied log includes provider_workspace_id and fee_microdollars.
    applied_msgs = [r.message for r in caplog.records if "auction_ledger.applied" in r.message and "kind=charge" in r.message]
    assert len(applied_msgs) == 1
    assert "provider_workspace_id=ws-seller" in applied_msgs[0]
    assert f"fee_microdollars={fee}" in applied_msgs[0]
    env.assert_invariants()


def test_charge_zero_provider_share_skips_ledger_call_and_marks_applied(env: LedgerEnv) -> None:
    book = env.book
    grant, charge, provider_share, fee = _setup_pending_charge(
        env, order_id="ord-l6-zero-prov", buyer="ws-buyer", seller="ws-seller", fee_bps=10_000
    )
    assert charge > 0 and provider_share == 0 and fee == charge

    fake = FakeLedger(balances={"ws-buyer": 50_000, "ws-seller": 0})
    rep = AuctionLedgerWorker(book, env.pool, fake).apply("ord-l6-zero-prov")
    assert rep == DrainReport(
        charge=KindReport(applied=1),
        release=KindReport(applied=1),
    )
    # No charge call was made; only the release call was made.
    assert fake.calls == [
        LedgerCall("release", "ws-buyer", 50_000 - charge, "auction:release:ord-l6-zero-prov")
    ]
    assert fake.balance("ws-seller") == 0
    assert fake.provider_credits_by_grant == {}
    assert book.pending_ledger_instructions(order_id="ord-l6-zero-prov") == ()
    env.assert_invariants()


def test_charge_missing_provider_account_logs_error_blocks_release_and_isolates_others(
    env: LedgerEnv,
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = InMemoryStore()
    u_b1 = store.ensure_user("b1", "b1@example.com")
    ws_b1 = str(store.create_workspace(str(u_b1.id), "ws-b1", trial_credit_microdollars=0).id)
    assert store.credit_workspace_once(ws_b1, 100_000, "seed-b1") is True

    u_b2 = store.ensure_user("b2", "b2@example.com")
    ws_b2 = str(store.create_workspace(str(u_b2.id), "ws-b2", trial_credit_microdollars=0).id)
    assert store.credit_workspace_once(ws_b2, 100_000, "seed-b2") is True

    missing_provider = "ws-missing-provider"
    book = env.book
    _setup_grade_and_offer(book, seller=missing_provider, limit_price=30_000_000, max_concurrency=4)
    ledger = StoreAuctionLedger(store)
    worker = AuctionLedgerWorker(book, env.pool, ledger)

    # Order 1: buyer exists, seller account does NOT exist in store.
    book.place_order(
        order_id="ord-missing-prov",
        grade="pro",
        owner=ws_b1,
        batch_id="b-missing-prov",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=50_000,
        lifetime_seconds=3600,
    )
    assert worker.apply("ord-missing-prov").hold.applied == 1
    book.run_round("pro")
    grant = book.claim_grants("gw-1", limit=1)[0]
    settled = book.settle_grant(
        grant.grant_id,
        "gw-1",
        delivered_quantity=1,
        input_tokens=10_001,
        output_tokens=1_001,
        fee_bps=550,
    )
    provider_share, _fee = split_fee(settled.charged_microdollars, 550)
    assert provider_share > 0

    # Order 2: healthy order waiting in the same drain.
    book.place_order(
        order_id="ord-other-ok",
        grade="pro",
        owner=ws_b2,
        batch_id="b-other-ok",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=5_000,
        lifetime_seconds=3600,
    )

    with caplog.at_level(logging.ERROR, logger=ledger_mod.__name__):
        rep = worker.drain()

    assert rep == DrainReport(
        hold=KindReport(applied=1),
        charge=KindReport(failed=1),
    )
    # Charge and release of ord-missing-prov both stay pending.
    assert [r.kind for r in book.pending_ledger_instructions(order_id="ord-missing-prov")] == [
        OutboxKind.CHARGE,
        OutboxKind.RELEASE,
    ]
    # Other order in the same drain still succeeded.
    ord_other = book.get_order("ord-other-ok")
    assert ord_other is not None and ord_other.state.status is OrderStatus.NEW
    # ERROR log line carries provider workspace id, grant id, amount, and event id.
    charge_event = f"auction:charge:{grant.grant_id}"
    error_msgs = [r.message for r in caplog.records if r.levelno == logging.ERROR]
    assert any(
        missing_provider in m
        and grant.grant_id in m
        and str(provider_share) in m
        and charge_event in m
        for m in error_msgs
    ), f"expected ERROR with 4 identifiers, got: {error_msgs!r}"
    env.assert_invariants()


def test_charge_invariant_missing_grant_fails_without_paying(
    env: LedgerEnv,
    caplog: pytest.LogCaptureFixture,
) -> None:
    book = env.book
    _setup_pending_charge(env, order_id="ord-inv-missing-g")
    wrapped = _GrantOverrideBook(book, lambda _gid: None)
    fake = FakeLedger(balances={"ws-buyer": 50_000, "ws-seller": 0})
    with caplog.at_level(logging.ERROR, logger=ledger_mod.__name__):
        rep = AuctionLedgerWorker(wrapped, env.pool, fake).apply("ord-inv-missing-g")
    assert rep == DrainReport(charge=KindReport(failed=1))
    assert fake.calls == []
    assert [r.kind for r in book.pending_ledger_instructions(order_id="ord-inv-missing-g")] == [
        OutboxKind.CHARGE,
        OutboxKind.RELEASE,
    ]
    assert any(
        r.levelno == logging.ERROR and "grant_not_found" in r.message for r in caplog.records
    )


def test_charge_invariant_grant_order_mismatch_fails_without_paying(
    env: LedgerEnv,
    caplog: pytest.LogCaptureFixture,
) -> None:
    book = env.book
    grant, _charge, _prov, _fee = _setup_pending_charge(env, order_id="ord-inv-order-g")
    bad_grant = Grant(
        grant_id=grant.grant_id,
        clear_id=grant.clear_id,
        grade=grant.grade,
        order_id="ord-some-other-order",
        buyer=grant.buyer,
        offer_id=grant.offer_id,
        seller=grant.seller,
        quantity=grant.quantity,
        price=grant.price,
        status=grant.status,
        claimed_by=grant.claimed_by,
        lease_expires_at=grant.lease_expires_at,
        delivered_quantity=grant.delivered_quantity,
        weighted_tokens=grant.weighted_tokens,
        charged_microdollars=grant.charged_microdollars,
        created_at=grant.created_at,
        updated_at=grant.updated_at,
    )
    wrapped = _GrantOverrideBook(book, lambda _gid: bad_grant)
    fake = FakeLedger(balances={"ws-buyer": 50_000, "ws-seller": 0})
    with caplog.at_level(logging.ERROR, logger=ledger_mod.__name__):
        rep = AuctionLedgerWorker(wrapped, env.pool, fake).apply("ord-inv-order-g")
    assert rep == DrainReport(charge=KindReport(failed=1))
    assert fake.calls == []
    assert any(
        r.levelno == logging.ERROR and "grant_order_id_mismatch" in r.message
        for r in caplog.records
    )


def test_charge_invariant_grant_amount_mismatch_fails_without_paying(
    env: LedgerEnv,
    caplog: pytest.LogCaptureFixture,
) -> None:
    book = env.book
    grant, charge, _prov, _fee = _setup_pending_charge(env, order_id="ord-inv-amt-g")
    bad_grant = Grant(
        grant_id=grant.grant_id,
        clear_id=grant.clear_id,
        grade=grant.grade,
        order_id=grant.order_id,
        buyer=grant.buyer,
        offer_id=grant.offer_id,
        seller=grant.seller,
        quantity=grant.quantity,
        price=grant.price,
        status=grant.status,
        claimed_by=grant.claimed_by,
        lease_expires_at=grant.lease_expires_at,
        delivered_quantity=grant.delivered_quantity,
        weighted_tokens=grant.weighted_tokens,
        charged_microdollars=charge + 1,
        created_at=grant.created_at,
        updated_at=grant.updated_at,
    )
    wrapped = _GrantOverrideBook(book, lambda _gid: bad_grant)
    fake = FakeLedger(balances={"ws-buyer": 50_000, "ws-seller": 0})
    with caplog.at_level(logging.ERROR, logger=ledger_mod.__name__):
        rep = AuctionLedgerWorker(wrapped, env.pool, fake).apply("ord-inv-amt-g")
    assert rep == DrainReport(charge=KindReport(failed=1))
    assert fake.calls == []
    assert any(
        r.levelno == logging.ERROR and "grant_charge_mismatch" in r.message for r in caplog.records
    )


def test_charge_invariant_grant_empty_seller_fails_without_paying(
    env: LedgerEnv,
    caplog: pytest.LogCaptureFixture,
) -> None:
    book = env.book
    grant, _charge, _prov, _fee = _setup_pending_charge(env, order_id="ord-inv-seller-g")
    bad_grant = Grant(
        grant_id=grant.grant_id,
        clear_id=grant.clear_id,
        grade=grant.grade,
        order_id=grant.order_id,
        buyer=grant.buyer,
        offer_id=grant.offer_id,
        seller="",
        quantity=grant.quantity,
        price=grant.price,
        status=grant.status,
        claimed_by=grant.claimed_by,
        lease_expires_at=grant.lease_expires_at,
        delivered_quantity=grant.delivered_quantity,
        weighted_tokens=grant.weighted_tokens,
        charged_microdollars=grant.charged_microdollars,
        created_at=grant.created_at,
        updated_at=grant.updated_at,
    )
    wrapped = _GrantOverrideBook(book, lambda _gid: bad_grant)
    fake = FakeLedger(balances={"ws-buyer": 50_000, "ws-seller": 0})
    with caplog.at_level(logging.ERROR, logger=ledger_mod.__name__):
        rep = AuctionLedgerWorker(wrapped, env.pool, fake).apply("ord-inv-seller-g")
    assert rep == DrainReport(charge=KindReport(failed=1))
    assert fake.calls == []
    assert any(
        r.levelno == logging.ERROR and "grant_missing_seller" in r.message for r in caplog.records
    )


def test_same_workspace_as_buyer_and_provider(env: LedgerEnv) -> None:
    store = InMemoryStore()
    u_both = store.ensure_user("both", "both@example.com")
    ws_both = str(store.create_workspace(str(u_both.id), "ws-both", trial_credit_microdollars=0).id)
    assert store.credit_workspace_once(ws_both, 100_000, "seed-both") is True

    u_other = store.ensure_user("other", "other@example.com")
    ws_other = str(
        store.create_workspace(str(u_other.id), "ws-other", trial_credit_microdollars=0).id
    )
    assert store.credit_workspace_once(ws_other, 100_000, "seed-other") is True

    book = env.book
    book.add_grade("pro")
    # Part 1: real AuctionBook where ws_both is buyer on ord-buy and seller on ord-sell.
    book.place_offer(
        offer_id="off-other",
        grade="pro",
        owner=ws_other,
        provider="p-other",
        model="m-other",
        limit_price=30_000_000,
        max_concurrency=2,
    )
    book.resume_offer("off-other")
    book.place_order(
        order_id="ord-buy",
        grade="pro",
        owner=ws_both,
        batch_id="b-buy",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=20_000,
        lifetime_seconds=3600,
    )
    worker = AuctionLedgerWorker(book, env.pool, StoreAuctionLedger(store))
    assert worker.drain().hold.applied == 1
    book.run_round("pro")
    g_buy = book.claim_grants("gw-1", limit=1)[0]
    s_buy = book.settle_grant(
        g_buy.grant_id,
        "gw-1",
        delivered_quantity=1,
        input_tokens=10_001,
        output_tokens=1_001,
        fee_bps=550,
    )
    book.pause_offer("off-other")

    book.place_offer(
        offer_id="off-both",
        grade="pro",
        owner=ws_both,
        provider="p-both",
        model="m-both",
        limit_price=30_000_000,
        max_concurrency=2,
    )
    book.resume_offer("off-both")
    book.place_order(
        order_id="ord-sell",
        grade="pro",
        owner=ws_other,
        batch_id="b-sell",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=20_000,
        lifetime_seconds=3600,
    )
    assert worker.drain() == DrainReport(
        hold=KindReport(applied=1),
        charge=KindReport(applied=1),
        release=KindReport(applied=1),
    )
    book.run_round("pro")
    g_sell = book.claim_grants("gw-1", limit=1)[0]
    s_sell = book.settle_grant(
        g_sell.grant_id,
        "gw-1",
        delivered_quantity=1,
        input_tokens=7_777,
        output_tokens=333,
        fee_bps=550,
    )
    assert worker.drain() == DrainReport(
        charge=KindReport(applied=1),
        release=KindReport(applied=1),
    )
    prov_sell, _fee_sell = split_fee(s_sell.charged_microdollars, 550)
    sum_both = live_credit_summary(ws_both, store=store)
    assert sum_both is not None
    assert sum_both["available"] == 100_000 - s_buy.charged_microdollars + prov_sell

    # Part 2: same workspace as BOTH buyer and seller on the SAME order (proves
    # ledger.py does not special-case grant.seller == order.owner; schema.sql's
    # CHECK (buyer <> seller) prevents creating such a row directly in PostgreSQL).
    book.pause_offer("off-both")
    book.resume_offer("off-other")
    book.place_order(
        order_id="ord-self-same",
        grade="pro",
        owner=ws_both,
        batch_id="b-self-same",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=20_000,
        lifetime_seconds=3600,
    )
    before_self = live_credit_summary(ws_both, store=store)
    assert before_self is not None
    assert worker.apply("ord-self-same").hold.applied == 1
    book.run_round("pro")
    g_self = book.claim_grants("gw-1", limit=1)[0]
    s_self = book.settle_grant(
        g_self.grant_id,
        "gw-1",
        delivered_quantity=1,
        input_tokens=10_001,
        output_tokens=1_001,
        fee_bps=550,
    )
    prov_self, fee_self = split_fee(s_self.charged_microdollars, 550)

    def same_seller(grant_id: str) -> Grant | None:
        g = book.get_grant(grant_id)
        if g is None:
            return None
        return Grant(
            grant_id=g.grant_id,
            clear_id=g.clear_id,
            grade=g.grade,
            order_id=g.order_id,
            buyer=ws_both,
            offer_id=g.offer_id,
            seller=ws_both,
            quantity=g.quantity,
            price=g.price,
            status=g.status,
            claimed_by=g.claimed_by,
            lease_expires_at=g.lease_expires_at,
            delivered_quantity=g.delivered_quantity,
            weighted_tokens=g.weighted_tokens,
            charged_microdollars=g.charged_microdollars,
            created_at=g.created_at,
            updated_at=g.updated_at,
        )

    wrapped = _GrantOverrideBook(book, same_seller)
    rep_self = AuctionLedgerWorker(wrapped, env.pool, StoreAuctionLedger(store)).apply(
        "ord-self-same"
    )
    assert rep_self == DrainReport(
        charge=KindReport(applied=1),
        release=KindReport(applied=1),
    )
    after_self = live_credit_summary(ws_both, store=store)
    assert after_self is not None
    # Net change on ws_both = -hold + provider_share + (hold - charge) = -fee_self.
    assert before_self["available"] - after_self["available"] == fee_self
    assert prov_self + fee_self == s_self.charged_microdollars
    env.assert_invariants()


def test_whole_order_in_memory_store_550bps_fee_rounds_down(env: LedgerEnv) -> None:
    store = InMemoryStore()
    u_buyer = store.ensure_user("buyer-550", "buyer550@example.com")
    ws_buyer = str(
        store.create_workspace(str(u_buyer.id), "ws-buyer-550", trial_credit_microdollars=0).id
    )
    buyer_start = 100_000
    assert store.credit_workspace_once(ws_buyer, buyer_start, "seed-buyer-550") is True

    u_seller = store.ensure_user("seller-550", "seller550@example.com")
    ws_seller = str(
        store.create_workspace(str(u_seller.id), "ws-seller-550", trial_credit_microdollars=0).id
    )
    seller_start = 5_000
    assert store.credit_workspace_once(ws_seller, seller_start, "seed-seller-550") is True

    book = env.book
    _setup_grade_and_offer(book, seller=ws_seller, limit_price=30_000_000, max_concurrency=2)
    worker = AuctionLedgerWorker(book, env.pool, StoreAuctionLedger(store))

    book.place_order(
        order_id="ord-550",
        grade="pro",
        owner=ws_buyer,
        batch_id="b-550",
        limit_price=50_000_000,
        quantity=4,
        hold_microdollars=50_000,
        lifetime_seconds=3600,
    )
    assert worker.drain() == DrainReport(hold=KindReport(applied=1))

    # Round 1 -> grant 1 of 2 requests.
    book.run_round("pro")
    g1 = book.claim_grants("gw-1", limit=1)[0]
    s1 = book.settle_grant(
        g1.grant_id,
        "gw-1",
        delivered_quantity=2,
        input_tokens=10_001,
        output_tokens=1_001,
        fee_bps=550,
    )
    # Round 2 -> grant 2 of remaining 2 requests -> order is final.
    book.run_round("pro")
    g2 = book.claim_grants("gw-1", limit=1)[0]
    s2 = book.settle_grant(
        g2.grant_id,
        "gw-1",
        delivered_quantity=2,
        input_tokens=7_777,
        output_tokens=333,
        fee_bps=550,
    )

    c1, c2 = s1.charged_microdollars, s2.charged_microdollars
    # Confirm the 5.5% fee genuinely rounds down on both grants.
    assert (c1 * 550) % 10_000 != 0
    assert (c2 * 550) % 10_000 != 0
    p1, f1 = split_fee(c1, 550)
    p2, f2 = split_fee(c2, 550)

    rep = worker.drain()
    assert rep == DrainReport(
        charge=KindReport(applied=2),
        release=KindReport(applied=1),
    )

    buyer_end = live_credit_summary(ws_buyer, store=store)
    seller_end = live_credit_summary(ws_seller, store=store)
    assert buyer_end is not None and seller_end is not None
    buyer_drop = buyer_start - buyer_end["available"]
    seller_gain = seller_end["available"] - seller_start
    assert buyer_drop == c1 + c2
    assert seller_gain == p1 + p2
    assert buyer_drop - seller_gain == f1 + f2
    # Replay is a no-op.
    assert worker.drain() == DrainReport()
    assert live_credit_summary(ws_buyer, store=store) == buyer_end
    assert live_credit_summary(ws_seller, store=store) == seller_end
    env.assert_invariants()


# --- (i) L1: Late hold return on conflict after lost advisory lock -----------


def _find_order_advisory_lock_pids(env: LedgerEnv, order_id: str) -> list[int]:
    with env.open_raw_connection(autocommit=True) as obs:
        key_row = obs.execute(
            """
            SELECT hashtextextended(
                %s || ':' || 'auction_orders'::regclass::oid::text || ':' || %s,
                0
            )
            """,
            [ledger_mod._ADVISORY_LOCK_NAMESPACE, order_id],
        ).fetchone()
        assert key_row is not None
        lock_key = int(key_row[0])
        classid = (lock_key >> 32) & 0xFFFFFFFF
        objid = lock_key & 0xFFFFFFFF
        rows = obs.execute(
            """
            SELECT pid
            FROM pg_locks
            WHERE locktype = 'advisory'
              AND objsubid = 1
              AND granted
              AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
              AND classid::bigint = %s
              AND objid::bigint = %s
            """,
            [classid, objid],
        ).fetchall()
        return [int(r[0]) for r in rows]


def _terminate_order_advisory_lock(env: LedgerEnv, order_id: str) -> int:
    pids = _find_order_advisory_lock_pids(env, order_id)
    assert len(pids) == 1, f"expected 1 advisory lock holder for {order_id!r}, got {pids!r}"
    pid = pids[0]
    row = env.admin.execute("SELECT pg_terminate_backend(%s)", [pid]).fetchone()
    assert row is not None and row[0] is True
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if not _find_order_advisory_lock_pids(env, order_id):
            return pid
    pytest.fail(f"advisory lock for {order_id!r} (pid={pid}) did not clear after termination")


def test_l1_lost_lock_late_hold_returned_and_pool_recovers(
    env: LedgerEnv,
    caplog: pytest.LogCaptureFixture,
) -> None:
    book = env.book
    book.add_grade("pro")
    book.place_order(
        order_id="ord-l1-lost",
        grade="pro",
        owner="ws-l1",
        batch_id="b-l1-lost",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=1_000,
        lifetime_seconds=3600,
    )

    entered_hold = threading.Event()
    allow_a_proceed = threading.Event()
    a_paused = False

    def hold_hook(workspace_id: str, amount: int, event_id: str) -> HoldOutcome | None:
        nonlocal a_paused
        if event_id == "auction:hold:ord-l1-lost" and not a_paused:
            a_paused = True
            entered_hold.set()
            assert allow_a_proceed.wait(timeout=10.0), "timed out waiting to release worker A"
        return None

    fake = FakeLedger(balances={"ws-l1": 100}, on_hold=hold_hook)
    pool_a = env.make_pool(max_size=2, lock_timeout_ms=500)
    pool_b = env.make_pool(max_size=3, lock_timeout_ms=500)
    worker_a = AuctionLedgerWorker(AuctionBook(pool_a), pool_a, fake)
    worker_b = AuctionLedgerWorker(AuctionBook(pool_b), pool_b, fake)

    result_a: list[DrainReport] = []
    errors_a: list[BaseException] = []

    def run_a() -> None:
        try:
            with caplog.at_level(logging.ERROR, logger=ledger_mod.__name__):
                result_a.append(worker_a.drain())
        except BaseException as exc:
            errors_a.append(exc)

    thread_a = threading.Thread(target=run_a)
    thread_a.start()
    try:
        assert entered_hold.wait(timeout=10.0), "worker A never entered ledger.hold"
        # End A's lock session from the admin connection and confirm lock is gone in pg_locks.
        _terminate_order_advisory_lock(env, "ord-l1-lost")

        # Worker B takes the lock, sees insufficient funds, refuses hold and marks release applied.
        rep_b = worker_b.drain()
        assert rep_b == DrainReport(
            hold=KindReport(refused=1),
            release=KindReport(applied=1),
        )
        ord_after_b = book.get_order("ord-l1-lost")
        assert ord_after_b is not None and ord_after_b.state.status is OrderStatus.REJECTED

        # Buyer tops up while A's hold call is still in flight.
        fake.top_up("ws-l1", 5_000)
        assert fake.balance("ws-l1") == 5_100
    finally:
        allow_a_proceed.set()
        thread_a.join(timeout=10.0)
        pool_b.close()

    try:
        assert not thread_a.is_alive()
        assert not errors_a, f"worker A raised unexpectedly: {errors_a!r}"
        assert result_a == [DrainReport(holds_returned=1)]

        # Fake shows exactly one debit and exactly one credit of the whole hold under hold-undo.
        assert fake.debits_by_order == {"ord-l1-lost": [1_000]}
        assert fake.credits_by_order == {"ord-l1-lost": [1_000]}
        assert fake.accepted_credits == {"auction:hold-undo:ord-l1-lost": ("ws-l1", 1_000)}
        assert fake.balance("ws-l1") == 5_100
        ord_final = book.get_order("ord-l1-lost")
        assert ord_final is not None and ord_final.state.status is OrderStatus.REJECTED
        assert any(
            r.levelno == logging.ERROR
            and "auction_ledger.hold_returned" in r.message
            and "ord-l1-lost" in r.message
            and "ws-l1" in r.message
            and "1000" in r.message
            for r in caplog.records
        )

        # The dead lock connection was discarded; the SAME pool_a serves subsequent drains cleanly.
        for idx in range(2):
            oid = f"ord-l1-after-{idx}"
            book.place_order(
                order_id=oid,
                grade="pro",
                owner="ws-l1",
                batch_id=f"b-l1-after-{idx}",
                limit_price=50_000_000,
                quantity=1,
                hold_microdollars=500,
                lifetime_seconds=3600,
            )
            rep_next = worker_a.drain()
            assert rep_next == DrainReport(hold=KindReport(applied=1))
        assert fake.balance("ws-l1") == 4_100
    finally:
        pool_a.close()
    env.assert_invariants()


def test_l1_late_hold_return_is_exactly_once_across_two_lost_lock_workers(env: LedgerEnv) -> None:
    book = env.book
    book.add_grade("pro")
    book.place_order(
        order_id="ord-l1-once",
        grade="pro",
        owner="ws-l1-once",
        batch_id="b-l1-once",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=1_000,
        lifetime_seconds=3600,
    )

    entered_a = threading.Event()
    allow_a = threading.Event()
    entered_c = threading.Event()
    allow_c = threading.Event()
    hold_seq = 0
    seq_lock = threading.Lock()

    def hold_hook(workspace_id: str, amount: int, event_id: str) -> HoldOutcome | None:
        nonlocal hold_seq
        if event_id == "auction:hold:ord-l1-once":
            with seq_lock:
                hold_seq += 1
                mine = hold_seq
            if mine == 1:
                entered_a.set()
                assert allow_a.wait(timeout=10.0)
            elif mine == 2:
                entered_c.set()
                assert allow_c.wait(timeout=10.0)
        return None

    fake = FakeLedger(balances={"ws-l1-once": 100}, on_hold=hold_hook)
    pool_a = env.make_pool(max_size=2, lock_timeout_ms=500)
    pool_b = env.make_pool(max_size=3, lock_timeout_ms=500)
    pool_c = env.make_pool(max_size=2, lock_timeout_ms=500)
    worker_a = AuctionLedgerWorker(AuctionBook(pool_a), pool_a, fake)
    worker_b = AuctionLedgerWorker(AuctionBook(pool_b), pool_b, fake)
    worker_c = AuctionLedgerWorker(AuctionBook(pool_c), pool_c, fake)

    res_a: list[DrainReport] = []
    err_a: list[BaseException] = []
    res_c: list[DrainReport] = []
    err_c: list[BaseException] = []

    def run_worker(
        w: AuctionLedgerWorker, out: list[DrainReport], errs: list[BaseException]
    ) -> None:
        try:
            out.append(w.drain())
        except BaseException as exc:
            errs.append(exc)

    thread_a = threading.Thread(target=run_worker, args=(worker_a, res_a, err_a))
    thread_c = threading.Thread(target=run_worker, args=(worker_c, res_c, err_c))
    thread_a.start()
    try:
        assert entered_a.wait(timeout=10.0)
        _terminate_order_advisory_lock(env, "ord-l1-once")

        thread_c.start()
        assert entered_c.wait(timeout=10.0)
        _terminate_order_advisory_lock(env, "ord-l1-once")

        # Worker B refuses the hold and rejects the order.
        rep_b = worker_b.drain()
        assert rep_b == DrainReport(
            hold=KindReport(refused=1),
            release=KindReport(applied=1),
        )

        # Buyer tops up; release A (accepted -> undo credit), then C (duplicate -> idempotent undo).
        fake.top_up("ws-l1-once", 5_000)
        allow_a.set()
        thread_a.join(timeout=10.0)
        allow_c.set()
        thread_c.join(timeout=10.0)
    finally:
        allow_a.set()
        allow_c.set()
        if thread_a.is_alive():
            thread_a.join(timeout=10.0)
        if thread_c.is_alive():
            thread_c.join(timeout=10.0)
        pool_a.close()
        pool_b.close()
        pool_c.close()

    assert not err_a and not err_c
    assert res_a == [DrainReport(holds_returned=1)]
    assert res_c == [DrainReport(holds_returned=1)]
    # Exactly ONE debit and ONE credit despite two workers hitting the undo path.
    assert fake.debits_by_order == {"ord-l1-once": [1_000]}
    assert fake.credits_by_order == {"ord-l1-once": [1_000]}
    assert fake.balance("ws-l1-once") == 5_100
    env.assert_invariants()


def test_l1_mirrored_conflict_refused_after_accepted_skips_without_credit(
    env: LedgerEnv,
    caplog: pytest.LogCaptureFixture,
) -> None:
    book = env.book
    book.add_grade("pro")
    book.place_order(
        order_id="ord-l1-mirror",
        grade="pro",
        owner="ws-l1-mirror",
        batch_id="b-l1-mirror",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=1_000,
        lifetime_seconds=3600,
    )

    entered_a = threading.Event()
    allow_a = threading.Event()
    first = True

    def hold_hook(workspace_id: str, amount: int, event_id: str) -> HoldOutcome | None:
        nonlocal first
        if event_id == "auction:hold:ord-l1-mirror" and first:
            first = False
            assert fake.balance(workspace_id) < amount
            entered_a.set()
            assert allow_a.wait(timeout=10.0)
            return HoldOutcome.REFUSED
        return None

    fake = FakeLedger(balances={"ws-l1-mirror": 100}, on_hold=hold_hook)
    pool_a = env.make_pool(max_size=2, lock_timeout_ms=500)
    pool_b = env.make_pool(max_size=3, lock_timeout_ms=500)
    worker_a = AuctionLedgerWorker(AuctionBook(pool_a), pool_a, fake)
    worker_b = AuctionLedgerWorker(AuctionBook(pool_b), pool_b, fake)

    res_a: list[DrainReport] = []
    err_a: list[BaseException] = []

    def run_a() -> None:
        try:
            with caplog.at_level(logging.WARNING, logger=ledger_mod.__name__):
                res_a.append(worker_a.drain())
        except BaseException as exc:
            err_a.append(exc)

    thread_a = threading.Thread(target=run_a)
    thread_a.start()
    try:
        assert entered_a.wait(timeout=10.0)
        _terminate_order_advisory_lock(env, "ord-l1-mirror")

        # Buyer tops up and Worker B accepts the hold first.
        fake.top_up("ws-l1-mirror", 5_000)
        rep_b = worker_b.drain()
        assert rep_b == DrainReport(hold=KindReport(applied=1))
    finally:
        allow_a.set()
        thread_a.join(timeout=10.0)
        pool_a.close()
        pool_b.close()

    assert not err_a
    assert res_a == [DrainReport(hold=KindReport(skipped=1), holds_returned=0)]
    assert fake.accepted_credits == {}
    assert fake.debits_by_order == {"ord-l1-mirror": [1_000]}
    assert fake.balance("ws-l1-mirror") == 4_100
    order = book.get_order("ord-l1-mirror")
    assert order is not None and order.state.status is OrderStatus.NEW
    assert any(
        r.levelno == logging.WARNING
        and "auction_ledger.hold_answer_conflict" in r.message
        and "ord-l1-mirror" in r.message
        for r in caplog.records
    )
    env.assert_invariants()


def test_l1_undo_credit_fails_three_times_logs_operator_error_and_drains_others(
    env: LedgerEnv,
    caplog: pytest.LogCaptureFixture,
) -> None:
    book = env.book
    book.add_grade("pro")
    book.place_order(
        order_id="ord-l1-undo-fail",
        grade="pro",
        owner="ws-undo-fail",
        batch_id="b-l1-undo-fail",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=1_234,
        lifetime_seconds=3600,
    )
    book.place_order(
        order_id="ord-l1-other-ok",
        grade="pro",
        owner="ws-other-ok",
        batch_id="b-l1-other-ok",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=500,
        lifetime_seconds=3600,
    )

    entered_a = threading.Event()
    allow_a = threading.Event()
    a_paused = False

    def hold_hook(workspace_id: str, amount: int, event_id: str) -> HoldOutcome | None:
        nonlocal a_paused
        if event_id == "auction:hold:ord-l1-undo-fail" and not a_paused:
            a_paused = True
            entered_a.set()
            assert allow_a.wait(timeout=10.0)
        return None

    undo_event = "auction:hold-undo:ord-l1-undo-fail"
    fake = FakeLedger(
        balances={"ws-undo-fail": 100, "ws-other-ok": 5_000},
        fail_release_events={undo_event: TimeoutError("undo ledger down")},
        on_hold=hold_hook,
    )
    pool_a = env.make_pool(max_size=2, lock_timeout_ms=500)
    pool_b = env.make_pool(max_size=3, lock_timeout_ms=500)
    worker_a = AuctionLedgerWorker(AuctionBook(pool_a), pool_a, fake)
    worker_b = AuctionLedgerWorker(AuctionBook(pool_b), pool_b, fake)

    res_a: list[DrainReport] = []
    err_a: list[BaseException] = []

    def run_a() -> None:
        try:
            with caplog.at_level(logging.ERROR, logger=ledger_mod.__name__):
                res_a.append(worker_a.drain())
        except BaseException as exc:
            err_a.append(exc)

    thread_a = threading.Thread(target=run_a)
    thread_a.start()
    try:
        assert entered_a.wait(timeout=10.0)
        _terminate_order_advisory_lock(env, "ord-l1-undo-fail")

        # B rejects only ord-l1-undo-fail, leaving ord-l1-other-ok for A's same drain.
        rep_b = worker_b.apply("ord-l1-undo-fail")
        assert rep_b == DrainReport(
            hold=KindReport(refused=1),
            release=KindReport(applied=1),
        )
        fake.top_up("ws-undo-fail", 5_000)
    finally:
        allow_a.set()
        thread_a.join(timeout=10.0)
        pool_a.close()
        pool_b.close()

    assert not err_a
    assert res_a == [
        DrainReport(
            hold=KindReport(applied=1, failed=1),
            holds_returned=0,
        )
    ]
    # Tried 3 times total (1 initial + 2 retries).
    undo_calls = [c for c in fake.calls if c.kind == "release" and c.event_id == undo_event]
    assert len(undo_calls) == 3
    # Exactly one ERROR line with all four operator identifiers.
    return_fail_msgs = [
        r.message
        for r in caplog.records
        if r.levelno == logging.ERROR and "auction_ledger.hold_return_failed" in r.message
    ]
    assert len(return_fail_msgs) == 1
    msg = return_fail_msgs[0]
    assert "ws-undo-fail" in msg
    assert "ord-l1-undo-fail" in msg
    assert "1234" in msg
    assert undo_event in msg
    # Other order in the same drain was still applied.
    other = book.get_order("ord-l1-other-ok")
    assert other is not None and other.state.status is OrderStatus.NEW
    assert fake.balance("ws-other-ok") == 4_500
    env.assert_invariants()


def test_l1_lost_lock_late_hold_returned_against_real_in_memory_store(env: LedgerEnv) -> None:
    store = InMemoryStore()
    u = store.ensure_user("l1-mem-buyer", "l1mem@example.com")
    ws_id = str(store.create_workspace(str(u.id), "ws-l1-mem", trial_credit_microdollars=0).id)
    assert store.credit_workspace_once(ws_id, 100, "seed-l1-mem") is True

    book = env.book
    book.add_grade("pro")
    book.place_order(
        order_id="ord-l1-mem",
        grade="pro",
        owner=ws_id,
        batch_id="b-l1-mem",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=1_000,
        lifetime_seconds=3600,
    )

    entered_hold = threading.Event()
    allow_a = threading.Event()

    class PausingStoreLedger(StoreAuctionLedger):
        def hold(
            self,
            *,
            workspace_id: str,
            amount_microdollars: int,
            event_id: str,
        ) -> HoldOutcome:
            if event_id == "auction:hold:ord-l1-mem":
                entered_hold.set()
                assert allow_a.wait(timeout=10.0)
            return super().hold(
                workspace_id=workspace_id,
                amount_microdollars=amount_microdollars,
                event_id=event_id,
            )

    pool_a = env.make_pool(max_size=2, lock_timeout_ms=500)
    pool_b = env.make_pool(max_size=3, lock_timeout_ms=500)
    worker_a = AuctionLedgerWorker(AuctionBook(pool_a), pool_a, PausingStoreLedger(store))
    worker_b = AuctionLedgerWorker(AuctionBook(pool_b), pool_b, StoreAuctionLedger(store))

    res_a: list[DrainReport] = []
    err_a: list[BaseException] = []

    def run_a() -> None:
        try:
            res_a.append(worker_a.drain())
        except BaseException as exc:
            err_a.append(exc)

    thread_a = threading.Thread(target=run_a)
    thread_a.start()
    try:
        assert entered_hold.wait(timeout=10.0)
        _terminate_order_advisory_lock(env, "ord-l1-mem")

        rep_b = worker_b.drain()
        assert rep_b == DrainReport(
            hold=KindReport(refused=1),
            release=KindReport(applied=1),
        )
        # Buyer tops up in the real InMemoryStore while A is still in flight.
        assert store.credit_workspace_once(ws_id, 5_000, "topup-l1-mem") is True
    finally:
        allow_a.set()
        thread_a.join(timeout=10.0)
        pool_a.close()
        pool_b.close()

    assert not err_a
    assert res_a == [DrainReport(holds_returned=1)]
    summary = live_credit_summary(ws_id, store=store)
    assert summary is not None
    assert summary["available"] == 5_100
    assert summary["total_credits"] == 5_100
    movements = store.list_credit_movements(ws_id)
    assert [(m.kind, m.amount_microdollars, m.movement_id) for m in movements] == [
        ("auction_hold", -1_000, "auction:hold:ord-l1-mem")
    ]
    assert "auction:hold-undo:ord-l1-mem" in store.stripe_events
    assert store.trust_events[(ws_id, "auction:hold-undo:ord-l1-mem")].amount_micro == 1_000
    order = book.get_order("ord-l1-mem")
    assert order is not None and order.state.status is OrderStatus.REJECTED
    env.assert_invariants()


def test_l1_zero_hold_conflict_logs_error_and_returns_nothing(
    env: LedgerEnv,
    caplog: pytest.LogCaptureFixture,
) -> None:
    book = env.book
    book.add_grade("pro")
    book.place_order(
        order_id="ord-l1-zero",
        grade="pro",
        owner="ws-zero",
        batch_id="b-l1-zero",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=0,
        lifetime_seconds=3600,
    )

    class ConflictOnHoldBook:
        def __init__(self, inner: AuctionBook) -> None:
            self._inner = inner

        def pending_ledger_instructions(
            self, *, limit: int = 100, order_id: str | None = None, after_outbox_id: int = 0
        ) -> tuple[LedgerInstruction, ...]:
            return self._inner.pending_ledger_instructions(
                limit=limit, order_id=order_id, after_outbox_id=after_outbox_id
            )

        def get_order(self, order_id: str) -> Order | None:
            return self._inner.get_order(order_id)

        def get_grant(self, grant_id: str) -> Grant | None:
            return self._inner.get_grant(grant_id)

        def list_order_outbox(self, order_id: str) -> tuple[LedgerInstruction, ...]:
            return self._inner.list_order_outbox(order_id)

        def record_hold_result(self, order_id: str, *, refused: bool = False) -> Order:
            raise ConflictError(f"hold for order {order_id!r} was already recorded as refused")

        def mark_ledger_instruction_applied(self, outbox_id: int) -> LedgerInstruction:
            return self._inner.mark_ledger_instruction_applied(outbox_id)

    fake = FakeLedger(balances={"ws-zero": 0})
    with caplog.at_level(logging.ERROR, logger=ledger_mod.__name__):
        rep = AuctionLedgerWorker(ConflictOnHoldBook(book), env.pool, fake).apply("ord-l1-zero")
    assert rep == DrainReport(hold=KindReport(failed=1), holds_returned=0)
    assert fake.calls == []
    assert any(
        r.levelno == logging.ERROR and "ord-l1-zero" in r.message for r in caplog.records
    )


# --- (j) L2: Cursor pagination & straddling orders ---------------------------


def test_l2_cursor_pagination_150_stuck_orders_and_5_good_orders(env: LedgerEnv) -> None:
    store = InMemoryStore()
    u_bad = store.ensure_user("l2-bad", "l2bad@example.com")
    ws_bad = str(store.create_workspace(str(u_bad.id), "ws-l2-bad", trial_credit_microdollars=0).id)
    assert store.credit_workspace_once(ws_bad, 1_000_000, "seed-l2-bad") is True

    u_good = store.ensure_user("l2-good", "l2good@example.com")
    ws_good = str(
        store.create_workspace(str(u_good.id), "ws-l2-good", trial_credit_microdollars=0).id
    )
    assert store.credit_workspace_once(ws_good, 100_000, "seed-l2-good") is True

    book = env.book
    book.add_grade("pro")

    bad_ids = [f"ord-bad-{i:03d}" for i in range(150)]
    for oid in bad_ids:
        book.place_order(
            order_id=oid,
            grade="pro",
            owner=ws_bad,
            batch_id=f"b-{oid}",
            limit_price=50_000_000,
            quantity=1,
            hold_microdollars=100,
            lifetime_seconds=3600,
        )

    # Fund all 150 bad orders, then cancel them so 150 release rows sit at the head.
    base_worker = AuctionLedgerWorker(book, env.pool, StoreAuctionLedger(store))
    assert base_worker.drain(limit=200).hold.applied == 150
    for oid in bad_ids:
        book.cancel_order(oid)

    # Remove ws_bad's credit account so all 150 releases fail with LedgerError and stay pending.
    del store.credit_money[ws_bad]

    # Place 5 good orders behind the 150 stuck releases.
    good_ids = [f"ord-good-{i}" for i in range(5)]
    for oid in good_ids:
        book.place_order(
            order_id=oid,
            grade="pro",
            owner=ws_good,
            batch_id=f"b-{oid}",
            limit_price=50_000_000,
            quantity=1,
            hold_microdollars=500,
            lifetime_seconds=3600,
        )

    per_call_release_attempts: list[list[str]] = []
    current_call_attempts: list[str] = []

    class CountingStoreLedger(StoreAuctionLedger):
        def release(
            self, *, workspace_id: str, amount_microdollars: int, event_id: str
        ) -> None:
            current_call_attempts.append(event_id)
            super().release(
                workspace_id=workspace_id,
                amount_microdollars=amount_microdollars,
                event_id=event_id,
            )

    worker = AuctionLedgerWorker(book, env.pool, CountingStoreLedger(store))

    # Validation check on after_outbox_id.
    with pytest.raises(RuleError):
        worker.drain(after_outbox_id=-1)
    with pytest.raises(RuleError):
        worker.drain(after_outbox_id=True)  # type: ignore[arg-type]

    # Cycle 1: loop drain(limit=50, after_outbox_id=cursor) until None.
    cursor = 0
    cycle1_good_applied = 0
    cycle1_failed = 0
    cycle1_pages = 0
    while True:
        current_call_attempts = []
        rep = worker.drain(limit=50, after_outbox_id=cursor)
        per_call_release_attempts.append(current_call_attempts)
        # Each bad order is attempted at most once per drain call.
        assert len(current_call_attempts) == len(set(current_call_attempts))
        cycle1_good_applied += rep.hold.applied
        cycle1_failed += rep.release.failed
        cycle1_pages += 1
        if rep.next_after_outbox_id is None:
            assert rep.more_remain is False
            break
        assert rep.more_remain is True
        assert rep.next_after_outbox_id > cursor
        cursor = rep.next_after_outbox_id

    assert cycle1_pages == 4
    assert cycle1_failed == 150
    assert cycle1_good_applied == 5
    all_cycle1_bad = [ev for call in per_call_release_attempts for ev in call]
    assert len(all_cycle1_bad) == 150
    assert set(all_cycle1_bad) == {f"auction:release:{oid}" for oid in bad_ids}
    for oid in good_ids:
        o = book.get_order(oid)
        assert o is not None and o.state.status is OrderStatus.NEW
    good_summary = live_credit_summary(ws_good, store=store)
    assert good_summary is not None and good_summary["available"] == 100_000 - 2_500

    # Cycle 2: starting again from 0 attempts all 150 bad orders again, once each.
    cursor = 0
    cycle2_attempts: list[list[str]] = []
    cycle2_failed = 0
    while True:
        current_call_attempts = []
        rep = worker.drain(limit=50, after_outbox_id=cursor)
        cycle2_attempts.append(current_call_attempts)
        assert len(current_call_attempts) == len(set(current_call_attempts))
        cycle2_failed += rep.release.failed
        if rep.next_after_outbox_id is None:
            break
        assert rep.next_after_outbox_id > cursor
        cursor = rep.next_after_outbox_id

    assert cycle2_failed == 150
    all_cycle2_bad = [ev for call in cycle2_attempts for ev in call]
    assert len(all_cycle2_bad) == 150
    assert set(all_cycle2_bad) == {f"auction:release:{oid}" for oid in bad_ids}
    env.assert_invariants()


def test_l2_order_straddling_two_pages_applied_once_never_twice(env: LedgerEnv) -> None:
    book = env.book
    _setup_grade_and_offer(book, seller="ws-seller", limit_price=30_000_000, max_concurrency=1)

    # First place and fund the straddling order (quantity=2 so it gets 2 grants -> 2 charges + 1 release).
    book.place_order(
        order_id="ord-straddle",
        grade="pro",
        owner="ws-buyer",
        batch_id="b-straddle",
        limit_price=50_000_000,
        quantity=2,
        hold_microdollars=50_000,
        lifetime_seconds=3600,
    )
    fake = FakeLedger(
        balances={"ws-buyer": 100_000, "ws-seller": 0, "ws-after": 100_000},
        fail_hold_events={
            "auction:hold:ord-stuck-1": TimeoutError("stuck"),
            "auction:hold:ord-stuck-2": TimeoutError("stuck"),
            "auction:hold:ord-stuck-3": TimeoutError("stuck"),
        },
    )
    worker = AuctionLedgerWorker(book, env.pool, fake)
    assert worker.apply("ord-straddle").hold.applied == 1

    # Put 3 stuck holds at the front of the pending queue (rows 1, 2, 3 of page 1).
    for idx in (1, 2, 3):
        book.place_order(
            order_id=f"ord-stuck-{idx}",
            grade="pro",
            owner="ws-stuck",
            batch_id=f"b-stuck-{idx}",
            limit_price=50_000_000,
            quantity=1,
            hold_microdollars=100,
            lifetime_seconds=3600,
        )

    # Settle grant 1 (row 4 -> last row on page 1 with limit=4) and grant 2 (rows 5 & 6 -> page 2!).
    book.run_round("pro")
    g1 = book.claim_grants("gw-1", limit=1)[0]
    s1 = book.settle_grant(
        g1.grant_id,
        "gw-1",
        delivered_quantity=1,
        input_tokens=10_000,
        output_tokens=1_000,
        fee_bps=550,
    )
    book.run_round("pro")
    g2 = book.claim_grants("gw-1", limit=1)[0]
    s2 = book.settle_grant(
        g2.grant_id,
        "gw-1",
        delivered_quantity=1,
        input_tokens=8_000,
        output_tokens=500,
        fee_bps=550,
    )

    # Place 2 good orders behind ord-straddle's release (rows 7 and 8).
    for idx in (1, 2):
        book.place_order(
            order_id=f"ord-tail-{idx}",
            grade="pro",
            owner="ws-after",
            batch_id=f"b-tail-{idx}",
            limit_price=50_000_000,
            quantity=1,
            hold_microdollars=500,
            lifetime_seconds=3600,
        )

    fake.calls.clear()
    cursor = 0
    pages: list[DrainReport] = []
    while True:
        rep = worker.drain(limit=4, after_outbox_id=cursor)
        pages.append(rep)
        if rep.next_after_outbox_id is None:
            break
        cursor = rep.next_after_outbox_id

    # Page 1 saw 3 stuck + straddle's charge 1, and applied ALL of ord-straddle (2 charges + 1 release).
    # Page 2 saw the 2 tail orders (straddle's charge 2 and release were already applied).
    assert len(pages) == 2
    assert pages[0].hold.failed == 3
    assert pages[0].charge.applied == 2
    assert pages[0].release.applied == 1
    assert pages[0].more_remain is True
    assert pages[1] == DrainReport(hold=KindReport(applied=2), next_after_outbox_id=None)

    # Verify ord-straddle's instructions were each called ONCE, never twice.
    p1, _ = split_fee(s1.charged_microdollars, 550)
    p2, _ = split_fee(s2.charged_microdollars, 550)
    straddle_calls = [
        c
        for c in fake.calls
        if c.event_id
        in {
            f"auction:charge:{g1.grant_id}",
            f"auction:charge:{g2.grant_id}",
            "auction:release:ord-straddle",
        }
    ]
    assert straddle_calls == [
        LedgerCall("charge", "ws-seller", p1, f"auction:charge:{g1.grant_id}"),
        LedgerCall("charge", "ws-seller", p2, f"auction:charge:{g2.grant_id}"),
        LedgerCall(
            "release",
            "ws-buyer",
            50_000 - (s1.charged_microdollars + s2.charged_microdollars),
            "auction:release:ord-straddle",
        ),
    ]
    assert fake.balance("ws-after") == 99_000
    env.assert_invariants()


# --- (k) L3: O(1) charge reads & cheap charge invariants ---------------------


def test_l3_applying_40_charges_does_not_call_list_order_outbox_until_release(
    env: LedgerEnv,
) -> None:
    book = env.book
    book.add_grade("pro")
    # 40 offers of max_concurrency=1 match one order of quantity=40 into 40 grants in one round.
    for i in range(40):
        book.place_offer(
            offer_id=f"off-40-{i:02d}",
            grade="pro",
            owner=f"ws-seller-{i:02d}",
            provider=f"p-40-{i:02d}",
            model=f"m-40-{i:02d}",
            limit_price=30_000_000,
            max_concurrency=1,
        )
        book.resume_offer(f"off-40-{i:02d}")

    book.place_order(
        order_id="ord-40",
        grade="pro",
        owner="ws-buyer-40",
        batch_id="b-40",
        limit_price=50_000_000,
        quantity=40,
        hold_microdollars=500_000,
        lifetime_seconds=3600,
    )
    fake = FakeLedger(balances={"ws-buyer-40": 1_000_000})
    assert AuctionLedgerWorker(book, lock_pool=env.pool, ledger=fake).apply("ord-40").hold.applied == 1

    r = book.run_round("pro")
    assert len(r.grants) == 40
    claimed = book.claim_grants("gw-40", limit=40)
    assert len(claimed) == 40
    for g in claimed:
        book.settle_grant(
            g.grant_id,
            "gw-40",
            delivered_quantity=1,
            input_tokens=10_000,
            output_tokens=1_000,
            fee_bps=550,
        )

    class CountingBook:
        def __init__(self, inner: AuctionBook) -> None:
            self._inner = inner
            self.list_order_outbox_calls = 0
            self.pending_calls = 0

        def pending_ledger_instructions(
            self, *, limit: int = 100, order_id: str | None = None, after_outbox_id: int = 0
        ) -> tuple[LedgerInstruction, ...]:
            self.pending_calls += 1
            return self._inner.pending_ledger_instructions(
                limit=limit, order_id=order_id, after_outbox_id=after_outbox_id
            )

        def get_order(self, order_id: str) -> Order | None:
            return self._inner.get_order(order_id)

        def get_grant(self, grant_id: str) -> Grant | None:
            return self._inner.get_grant(grant_id)

        def list_order_outbox(self, order_id: str) -> tuple[LedgerInstruction, ...]:
            self.list_order_outbox_calls += 1
            return self._inner.list_order_outbox(order_id)

        def record_hold_result(self, order_id: str, *, refused: bool = False) -> Order:
            return self._inner.record_hold_result(order_id, refused=refused)

        def mark_ledger_instruction_applied(self, outbox_id: int) -> LedgerInstruction:
            return self._inner.mark_ledger_instruction_applied(outbox_id)

    spy_book = CountingBook(book)
    list_calls_during_charges: list[int] = []

    def observe_charge(workspace_id: str, amount: int, event_id: str) -> None:
        list_calls_during_charges.append(spy_book.list_order_outbox_calls)

    fake.on_charge = observe_charge
    rep = AuctionLedgerWorker(spy_book, lock_pool=env.pool, ledger=fake).apply("ord-40")

    assert rep == DrainReport(charge=KindReport(applied=40), release=KindReport(applied=1))
    # ZERO list_order_outbox calls during all 40 charges; EXACTLY ONE for the release.
    assert len(list_calls_during_charges) == 40
    assert all(count == 0 for count in list_calls_during_charges)
    assert spy_book.list_order_outbox_calls == 1
    assert book.pending_ledger_instructions(order_id="ord-40") == ()
    env.assert_invariants()


def test_l3_charge_cheap_checks_reject_not_first_unfunded_status_and_excess_amount(
    env: LedgerEnv,
    caplog: pytest.LogCaptureFixture,
) -> None:
    book = env.book
    book.add_grade("pro")
    book.place_order(
        order_id="ord-l3-def",
        grade="pro",
        owner="ws-l3",
        batch_id="b-l3-def",
        limit_price=50_000_000,
        quantity=2,
        hold_microdollars=10_000,
        lifetime_seconds=3600,
    )
    base_order = book.get_order("ord-l3-def")
    assert base_order is not None
    now = datetime.now(UTC)

    valid_grant = Grant(
        grant_id="g-l3-1",
        clear_id=1,
        grade="pro",
        order_id="ord-l3-def",
        buyer="ws-l3",
        offer_id="off-1",
        seller="ws-seller",
        quantity=1,
        price=30_000_000,
        status=GrantStatus.SETTLED,
        claimed_by="gw-1",
        lease_expires_at=None,
        delivered_quantity=1,
        weighted_tokens=10_000,
        charged_microdollars=300,
        created_at=now,
        updated_at=now,
    )

    class StubChargeBook:
        def __init__(
            self,
            pending_rows: tuple[LedgerInstruction, ...],
            order_obj: Order,
            grant_obj: Grant | None = valid_grant,
        ) -> None:
            self._pending = pending_rows
            self._order = order_obj
            self._grant = grant_obj

        def pending_ledger_instructions(
            self, *, limit: int = 100, order_id: str | None = None, after_outbox_id: int = 0
        ) -> tuple[LedgerInstruction, ...]:
            return tuple(r for r in self._pending if r.outbox_id > after_outbox_id)[:limit]

        def get_order(self, order_id: str) -> Order | None:
            return self._order

        def get_grant(self, grant_id: str) -> Grant | None:
            return self._grant

        def list_order_outbox(self, order_id: str) -> tuple[LedgerInstruction, ...]:
            raise AssertionError("charge validation must not call list_order_outbox")

        def record_hold_result(self, order_id: str, *, refused: bool = False) -> Order:
            raise AssertionError("must not report corrupted row")

        def mark_ledger_instruction_applied(self, outbox_id: int) -> LedgerInstruction:
            raise AssertionError("must not mark corrupted row applied")

    def make_order(state: OrderState, *, charged: int) -> Order:
        return Order(
            order_id=base_order.order_id,
            grade=base_order.grade,
            owner=base_order.owner,
            batch_id=base_order.batch_id,
            api_key_hash=base_order.api_key_hash,
            state=state,
            limit_price=base_order.limit_price,
            limit_bps=base_order.limit_bps,
            deadline=base_order.deadline,
            on_deadline=base_order.on_deadline,
            hold_microdollars=10_000,
            charged_microdollars=charged,
            sequence=base_order.sequence,
            created_at=base_order.created_at,
            updated_at=base_order.updated_at,
        )

    funded_order = make_order(OrderState(OrderStatus.PARTIALLY_FILLED, 2, 1, 0, 1), charged=300)
    charge_row = LedgerInstruction(
        3, OutboxKind.CHARGE, "ord-l3-def", "g-l3-1", 300, 284, 16, "charge:g-l3-1", now, None, False
    )
    earlier_hold = LedgerInstruction(
        1, OutboxKind.HOLD, "ord-l3-def", None, 10_000, 0, 0, "hold:ord-l3-def", now, None, False
    )

    fake = FakeLedger(balances={"ws-l3": 10_000, "ws-seller": 0})

    # Case 1: charge is not the first pending instruction (an earlier pending row exists).
    with caplog.at_level(logging.ERROR, logger=ledger_mod.__name__):
        rep1 = AuctionLedgerWorker(
            StubChargeBook((charge_row, earlier_hold), funded_order),
            lock_pool=env.pool,
            ledger=fake,
        ).apply("ord-l3-def")
    assert rep1 == DrainReport(charge=KindReport(failed=1))
    assert fake.calls == []
    assert any("charge_not_first_pending" in r.message for r in caplog.records)

    # Case 2a: order status is PENDING_NEW (even if charged_microdollars were corrupted to 300).
    caplog.clear()
    pending_new_order = make_order(OrderState(OrderStatus.PENDING_NEW, 2, 2, 0, 0), charged=300)
    with caplog.at_level(logging.ERROR, logger=ledger_mod.__name__):
        rep2a = AuctionLedgerWorker(
            StubChargeBook((charge_row,), pending_new_order),
            lock_pool=env.pool,
            ledger=fake,
        ).apply("ord-l3-def")
    assert rep2a == DrainReport(charge=KindReport(failed=1))
    assert fake.calls == []
    assert any("charge_order_status_unfunded" in r.message for r in caplog.records)

    # Case 2b: order status is REJECTED (even if charged_microdollars were corrupted to 300).
    caplog.clear()
    rejected_order = make_order(OrderState(OrderStatus.REJECTED, 2, 0, 0, 0), charged=300)
    with caplog.at_level(logging.ERROR, logger=ledger_mod.__name__):
        rep2b = AuctionLedgerWorker(
            StubChargeBook((charge_row,), rejected_order),
            lock_pool=env.pool,
            ledger=fake,
        ).apply("ord-l3-def")
    assert rep2b == DrainReport(charge=KindReport(failed=1))
    assert fake.calls == []
    assert any("charge_order_status_unfunded" in r.message for r in caplog.records)

    # Case 3: charge amount exceeds order.charged_microdollars.
    caplog.clear()
    under_charged_order = make_order(
        OrderState(OrderStatus.PARTIALLY_FILLED, 2, 1, 0, 1), charged=200
    )
    with caplog.at_level(logging.ERROR, logger=ledger_mod.__name__):
        rep3 = AuctionLedgerWorker(
            StubChargeBook((charge_row,), under_charged_order),
            lock_pool=env.pool,
            ledger=fake,
        ).apply("ord-l3-def")
    assert rep3 == DrainReport(charge=KindReport(failed=1))
    assert fake.calls == []
    assert any("charge_exceeds_order_charged" in r.message for r in caplog.records)

    # Case 4: invalid split (provider + fee != amount).
    caplog.clear()
    bad_split_row = LedgerInstruction(
        3, OutboxKind.CHARGE, "ord-l3-def", "g-l3-1", 300, 200, 50, "charge:g-l3-1", now, None, False
    )
    with caplog.at_level(logging.ERROR, logger=ledger_mod.__name__):
        rep4 = AuctionLedgerWorker(
            StubChargeBook((bad_split_row,), funded_order),
            lock_pool=env.pool,
            ledger=fake,
        ).apply("ord-l3-def")
    assert rep4 == DrainReport(charge=KindReport(failed=1))
    assert fake.calls == []
    assert any("invalid_charge_split" in r.message for r in caplog.records)


# --- (l) L4: lock_pool starvation fails cleanly without hanging --------------


def test_l4_shared_single_connection_lock_pool_fails_cleanly_and_releases_lock(
    env: LedgerEnv,
    caplog: pytest.LogCaptureFixture,
) -> None:
    book = env.book
    book.add_grade("pro")
    book.place_order(
        order_id="ord-l4-starve",
        grade="pro",
        owner="ws-l4",
        batch_id="b-l4-starve",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=1_000,
        lifetime_seconds=3600,
    )

    tiny_pool = ConnectionPool(
        conninfo=env.dsn,
        kwargs={"options": f"-c search_path={env.schema}"},
        min_size=1,
        max_size=1,
        timeout=0.3,
        open=True,
    )
    fake = FakeLedger(balances={"ws-l4": 10_000})
    try:
        tiny_book = AuctionBook(tiny_pool)
        starved_worker = AuctionLedgerWorker(tiny_book, lock_pool=tiny_pool, ledger=fake)
        with caplog.at_level(logging.ERROR, logger=ledger_mod.__name__):
            rep_starved = starved_worker.drain()
    finally:
        tiny_pool.close()

    # Pool timeout surfaced cleanly as a failed instruction; did not hang; no ledger call.
    assert rep_starved == DrainReport(hold=KindReport(failed=1))
    assert fake.calls == []
    assert any(
        r.levelno == logging.ERROR
        and "auction_ledger.order_error" in r.message
        and r.exc_info is not None
        and isinstance(r.exc_info[1], PoolTimeout)
        for r in caplog.records
    )

    # Advisory lock was released; a healthy worker applies the order once and never twice.
    rep_ok = AuctionLedgerWorker(book, lock_pool=env.pool, ledger=fake).drain()
    assert rep_ok == DrainReport(hold=KindReport(applied=1))
    assert fake.debits_by_order == {"ord-l4-starve": [1_000]}
    assert fake.balance("ws-l4") == 9_000
    env.assert_invariants()
