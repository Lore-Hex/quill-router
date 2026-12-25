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
import re
import threading
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg_pool import ConnectionPool

import trusted_router.token_auction.ledger as ledger_mod
from tests.conformance.spanner_ddl import DDL as SPANNER_DDL
from tests.patience import HANG
from tests.test_token_auction_book import assert_book_invariants
from trusted_router.storage import InMemoryStore
from trusted_router.storage_errors import StoreConflict, StoreUnavailable
from trusted_router.token_auction.book import (
    MAX_ORDER_ID_BYTES,
    MAX_ROUND_TOTAL,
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
    MAX_LEDGER_EVENT_ID_CHARS,
    AuctionLedgerWorker,
    DrainReport,
    HoldOutcome,
    KindReport,
    LedgerError,
    StoreAuctionLedger,
    hold_event_id,
    ledger_event_id,
)
from trusted_router.token_auction.lifecycle import (
    MAX_ORDER_REQUESTS,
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


TEST_BOOK_ID = "0123456789ab"


def test_ledger_module_does_not_print_import_store_psycopg_or_touch_private_book_attrs() -> None:
    path = Path(ledger_mod.__file__)
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id != "print", "ledger.py must not call print()"
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                assert root not in ("psycopg", "psycopg_pool"), (
                    f"ledger.py must not import {alias.name!r}"
                )
        if isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            root = mod.split(".", 1)[0]
            assert root not in ("psycopg", "psycopg_pool"), (
                f"ledger.py must not import from {mod!r}"
            )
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
    assert hold_event_id(TEST_BOOK_ID, "ord-1") == f"auction_hold:{TEST_BOOK_ID}:ord-1"
    assert ledger_event_id(TEST_BOOK_ID, "charge:g-1") == f"auction:{TEST_BOOK_ID}:charge:g-1"
    assert ledger_event_id(TEST_BOOK_ID, "release:ord-1") == f"auction:{TEST_BOOK_ID}:release:ord-1"
    for bad_book in ("", "short", "0123456789AB", "0123456789ag", "0123456789ab\n", None, 123):
        with pytest.raises(RuleError):
            hold_event_id(bad_book, "ord-1")  # type: ignore[arg-type]
        with pytest.raises(RuleError):
            ledger_event_id(bad_book, "release:ord-1")  # type: ignore[arg-type]
    for bad in ("", None, 123):
        with pytest.raises(RuleError, match=r"\Aorder_id must be a non-empty string\Z"):
            hold_event_id(TEST_BOOK_ID, bad)  # type: ignore[arg-type]
        with pytest.raises(RuleError, match=r"\Aidempotency_key must be a non-empty string\Z"):
            ledger_event_id(TEST_BOOK_ID, bad)  # type: ignore[arg-type]


def test_drain_report_totals_and_by_kind() -> None:
    report = DrainReport(
        hold=KindReport(applied=2, refused=1, failed=4),
        charge=KindReport(applied=5, refused=0, failed=7),
        release=KindReport(applied=8, refused=0, failed=10),
        order_errors=3,
        next_after_outbox_id=42,
    )
    assert report.by_kind(OutboxKind.HOLD) == report.hold
    assert report.by_kind(OutboxKind.CHARGE) == report.charge
    assert report.by_kind(OutboxKind.RELEASE) == report.release
    assert report.applied == 15
    assert report.refused == 1
    assert report.order_errors == 3
    assert report.failed == 24
    assert report.next_after_outbox_id == 42
    assert report.more_remain is True
    assert DrainReport().next_after_outbox_id is None
    assert DrainReport().more_remain is False
    assert DrainReport().order_errors == 0
    assert DrainReport().failed == 0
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
            self.calls: list[tuple[Any, ...]] = []

        def debit_workspace_guarded(
            self,
            workspace_id: str,
            amount_microdollars: int,
            event_id: str,
            *,
            kind: str,
            remember_refusal: bool = False,
        ) -> str:
            self.calls.append(
                ("debit", workspace_id, amount_microdollars, event_id, kind, remember_refusal)
            )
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
        adapter.hold(
            workspace_id="ws-1",
            amount_microdollars=0,
            event_id=hold_event_id(TEST_BOOK_ID, "ord-0"),
        )
        is HoldOutcome.ACCEPTED
    )
    adapter.pay_provider(
        workspace_id="ws-seller",
        amount_microdollars=0,
        event_id=ledger_event_id(TEST_BOOK_ID, "charge:g-0"),
    )
    adapter.release(
        workspace_id="ws-1",
        amount_microdollars=0,
        event_id=ledger_event_id(TEST_BOOK_ID, "release:ord-0"),
    )
    assert spy.calls == []

    # Non-zero hold passes remember_refusal=True and kind=AUCTION_HOLD_KIND.
    assert (
        adapter.hold(
            workspace_id="ws-1",
            amount_microdollars=50,
            event_id=hold_event_id(TEST_BOOK_ID, "ord-1"),
        )
        is HoldOutcome.ACCEPTED
    )
    assert spy.calls == [
        ("debit", "ws-1", 50, hold_event_id(TEST_BOOK_ID, "ord-1"), AUCTION_HOLD_KIND, True)
    ]

    # Non-integer / negative amounts and empty ids are refused with RuleError naming the argument.
    for bad in (-1, True, 1.0):
        with pytest.raises(
            RuleError, match=r"\Aamount_microdollars must be a non-negative whole number\Z"
        ):
            adapter.hold(
                workspace_id="ws-1",
                amount_microdollars=bad,  # type: ignore[arg-type]
                event_id=hold_event_id(TEST_BOOK_ID, "bad"),
            )
        with pytest.raises(
            RuleError, match=r"\Aamount_microdollars must be a non-negative whole number\Z"
        ):
            adapter.pay_provider(
                workspace_id="ws-seller",
                amount_microdollars=bad,  # type: ignore[arg-type]
                event_id=ledger_event_id(TEST_BOOK_ID, "charge:bad"),
            )
        with pytest.raises(
            RuleError, match=r"\Aamount_microdollars must be a non-negative whole number\Z"
        ):
            adapter.release(
                workspace_id="ws-1",
                amount_microdollars=bad,  # type: ignore[arg-type]
                event_id=ledger_event_id(TEST_BOOK_ID, "release:bad"),
            )
    with pytest.raises(RuleError, match=r"\Aworkspace_id must be a non-empty string\Z"):
        adapter.hold(workspace_id="", amount_microdollars=10, event_id=hold_event_id(TEST_BOOK_ID, "e"))
    with pytest.raises(RuleError, match=r"\Aevent_id must be a non-empty string\Z"):
        adapter.hold(workspace_id="ws-1", amount_microdollars=10, event_id="")
    with pytest.raises(RuleError, match=r"\Aworkspace_id must be a non-empty string\Z"):
        adapter.pay_provider(
            workspace_id="",
            amount_microdollars=10,
            event_id=ledger_event_id(TEST_BOOK_ID, "charge:e"),
        )
    with pytest.raises(RuleError, match=r"\Aevent_id must be a non-empty string\Z"):
        adapter.pay_provider(workspace_id="ws-seller", amount_microdollars=10, event_id="")
    with pytest.raises(RuleError, match=r"\Aworkspace_id must be a non-empty string\Z"):
        adapter.release(
            workspace_id="",
            amount_microdollars=10,
            event_id=ledger_event_id(TEST_BOOK_ID, "release:e"),
        )
    with pytest.raises(RuleError, match=r"\Aevent_id must be a non-empty string\Z"):
        adapter.release(workspace_id="ws-1", amount_microdollars=10, event_id="")


def test_store_adapter_translates_foreseen_errors_and_propagates_unforeseen() -> None:
    class FaultyStore:
        def __init__(self, exc: Exception | None = None, debit_return: str = "accepted") -> None:
            self.exc = exc
            self.debit_return = debit_return
            self.last_remember_refusal: bool | None = None

        def debit_workspace_guarded(
            self,
            workspace_id: str,
            amount_microdollars: int,
            event_id: str,
            *,
            kind: str,
            remember_refusal: bool = False,
        ) -> str:
            self.last_remember_refusal = remember_refusal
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

    hold_ev = hold_event_id(TEST_BOOK_ID, "1")
    charge_ev = ledger_event_id(TEST_BOOK_ID, "charge:1")
    release_ev = ledger_event_id(TEST_BOOK_ID, "release:1")

    # Outcome mappings for all four debit_workspace_guarded return values.
    for store_result, expected in (
        ("accepted", HoldOutcome.ACCEPTED),
        ("duplicate", HoldOutcome.ACCEPTED),
        ("refused", HoldOutcome.REFUSED),
        ("insufficient", HoldOutcome.UNANSWERED),
    ):
        faulty = FaultyStore(debit_return=store_result)
        adapter = StoreAuctionLedger(faulty)
        assert adapter.hold(workspace_id="ws-1", amount_microdollars=100, event_id=hold_ev) is expected
        assert faulty.last_remember_refusal is True

    # Foreseen transient errors become LedgerError with fixed reason and cause_type only.
    marker = "https://u:super-marker-pw@db.example/marker"
    for exc in (
        TimeoutError(f"timed out {marker}"),
        ConnectionError(f"reset {marker}"),
        StoreUnavailable(f"backend down {marker}"),
        StoreConflict(f"aborted {marker}"),
    ):
        adapter = StoreAuctionLedger(FaultyStore(exc=exc))
        with pytest.raises(LedgerError) as hold_err:
            adapter.hold(workspace_id="ws-1", amount_microdollars=100, event_id=hold_ev)
        assert hold_err.value.reason == "store_error"
        assert hold_err.value.cause_type == type(exc).__name__
        assert marker not in str(hold_err.value)
        assert hold_err.value.__cause__ is None and hold_err.value.__context__ is None

        with pytest.raises(LedgerError) as pay_err:
            adapter.pay_provider(
                workspace_id="ws-seller", amount_microdollars=100, event_id=charge_ev
            )
        assert pay_err.value.reason == "store_error"
        assert pay_err.value.cause_type == type(exc).__name__
        assert marker not in str(pay_err.value)
        assert pay_err.value.__cause__ is None and pay_err.value.__context__ is None

        with pytest.raises(LedgerError) as rel_err:
            adapter.release(workspace_id="ws-1", amount_microdollars=100, event_id=release_ev)
        assert rel_err.value.reason == "store_error"
        assert rel_err.value.cause_type == type(exc).__name__
        assert marker not in str(rel_err.value)
        assert rel_err.value.__cause__ is None and rel_err.value.__context__ is None

    # Missing credit account on pay_provider and release becomes LedgerError (both backend spellings).
    for msg in ("credit_account_not_found", "credit account not found"):
        adapter = StoreAuctionLedger(FaultyStore(exc=ValueError(msg)))
        with pytest.raises(LedgerError) as pay_missing:
            adapter.pay_provider(
                workspace_id="ws-seller", amount_microdollars=100, event_id=charge_ev
            )
        assert pay_missing.value.reason == "missing_credit_account"
        assert pay_missing.value.cause_type == "ValueError"
        assert pay_missing.value.__cause__ is None and pay_missing.value.__context__ is None
        with pytest.raises(LedgerError) as rel_missing:
            adapter.release(workspace_id="ws-1", amount_microdollars=100, event_id=release_ev)
        assert rel_missing.value.reason == "missing_credit_account"
        assert rel_missing.value.cause_type == "ValueError"
        assert rel_missing.value.__cause__ is None and rel_missing.value.__context__ is None

    # LedgerError rejects arbitrary free-form reasons.
    with pytest.raises(ValueError, match="unsupported LedgerError reason"):
        LedgerError("some freeform error text")
    for bad_cause in ("", None, 123):
        with pytest.raises(ValueError, match="cause_type must be a non-empty string"):
            LedgerError("store_error", cause_type=bad_cause)  # type: ignore[arg-type]
    assert (LedgerError().reason, LedgerError().cause_type) == ("store_error", "LedgerError")

    # Pre-built LedgerError from the store propagates unchanged (not swallowed or re-wrapped).
    upstream_err = LedgerError("missing_credit_account", cause_type="UpstreamStore")
    adapter_ledger_err = StoreAuctionLedger(FaultyStore(exc=upstream_err))
    with pytest.raises(LedgerError) as hold_passthrough:
        adapter_ledger_err.hold(workspace_id="ws-1", amount_microdollars=100, event_id=hold_ev)
    assert hold_passthrough.value is upstream_err
    with pytest.raises(LedgerError) as pay_passthrough:
        adapter_ledger_err.pay_provider(
            workspace_id="ws-seller", amount_microdollars=100, event_id=charge_ev
        )
    assert pay_passthrough.value is upstream_err
    with pytest.raises(LedgerError) as rel_passthrough:
        adapter_ledger_err.release(workspace_id="ws-1", amount_microdollars=100, event_id=release_ev)
    assert rel_passthrough.value is upstream_err

    # Unforeseen exceptions and unknown debit results are NOT swallowed or translated.
    adapter_bad_val = StoreAuctionLedger(FaultyStore(exc=ValueError("some_bug")))
    with pytest.raises(ValueError, match="some_bug"):
        adapter_bad_val.pay_provider(
            workspace_id="ws-seller", amount_microdollars=100, event_id=charge_ev
        )
    with pytest.raises(ValueError, match="some_bug"):
        adapter_bad_val.release(workspace_id="ws-1", amount_microdollars=100, event_id=release_ev)

    adapter_bug = StoreAuctionLedger(FaultyStore(exc=KeyError("unexpected")))
    with pytest.raises(KeyError):
        adapter_bug.hold(workspace_id="ws-1", amount_microdollars=100, event_id=hold_ev)
    with pytest.raises(KeyError):
        adapter_bug.pay_provider(
            workspace_id="ws-seller", amount_microdollars=100, event_id=charge_ev
        )
    with pytest.raises(KeyError):
        adapter_bug.release(workspace_id="ws-1", amount_microdollars=100, event_id=release_ev)

    adapter_weird = StoreAuctionLedger(FaultyStore(debit_return="mystery"))
    with pytest.raises(RuntimeError, match="unexpected debit_workspace_guarded result"):
        adapter_weird.hold(workspace_id="ws-1", amount_microdollars=100, event_id=hold_ev)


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
    h1 = hold_event_id(TEST_BOOK_ID, "o1")
    h2 = hold_event_id(TEST_BOOK_ID, "o2")
    c1 = ledger_event_id(TEST_BOOK_ID, "charge:g1")
    r1 = ledger_event_id(TEST_BOOK_ID, "release:o1")

    assert adapter.hold(workspace_id=ws_id, amount_microdollars=600, event_id=h1) is HoldOutcome.ACCEPTED
    # Duplicate hold returns ACCEPTED and does not debit twice.
    assert adapter.hold(workspace_id=ws_id, amount_microdollars=600, event_id=h1) is HoldOutcome.ACCEPTED
    # Short hold returns REFUSED, is remembered, and stays REFUSED even after a top-up.
    assert adapter.hold(workspace_id=ws_id, amount_microdollars=500, event_id=h2) is HoldOutcome.REFUSED
    assert store.credit_workspace_once(ws_id, 1_000, "topup-pure") is True
    assert adapter.hold(workspace_id=ws_id, amount_microdollars=500, event_id=h2) is HoldOutcome.REFUSED

    adapter.pay_provider(workspace_id=seller_id, amount_microdollars=330, event_id=c1)
    # Duplicate provider payout is idempotent.
    adapter.pay_provider(workspace_id=seller_id, amount_microdollars=330, event_id=c1)
    adapter.release(workspace_id=ws_id, amount_microdollars=250, event_id=r1)
    # Duplicate release is idempotent.
    adapter.release(workspace_id=ws_id, amount_microdollars=250, event_id=r1)

    summary = live_credit_summary(ws_id, store=store)
    assert summary is not None
    assert summary["total_credits"] == 1_650
    assert summary["available"] == 1_650
    seller_summary = live_credit_summary(seller_id, store=store)
    assert seller_summary is not None
    assert seller_summary["total_credits"] == 330
    assert seller_summary["available"] == 330
    movements = store.list_credit_movements(ws_id)
    assert [(m.kind, m.amount_microdollars, m.movement_id) for m in movements] == [
        ("auction_hold", -600, h1)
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
    """In-memory fake implementing ``AuctionLedger`` with ``StoreAuctionLedger(InMemoryStore())`` semantics.

    * One once-only event namespace (``seen_events``) is shared by debits and credits.
    * Refused holds (short balance or missing credit account) are remembered under
      their ``event_id`` in ``refused_events`` and stay refused on every later call.
    * Credits to a workspace with no credit account raise ``LedgerError``.
    """

    balances: dict[str, int] = field(default_factory=dict)
    refuse_events: set[str] = field(default_factory=set)
    fail_hold_events: dict[str, Exception] = field(default_factory=dict)
    fail_charge_events: dict[str, Exception] = field(default_factory=dict)
    fail_release_events: dict[str, Exception] = field(default_factory=dict)
    on_hold: Callable[[str, int, str], HoldOutcome | None] | None = None
    on_charge: Callable[[str, int, str], None] | None = None
    on_release: Callable[[str, int, str], None] | None = None

    calls: list[LedgerCall] = field(default_factory=list)
    seen_events: set[str] = field(default_factory=set)
    refused_events: set[str] = field(default_factory=set)
    accepted_debits: dict[str, tuple[str, int]] = field(default_factory=dict)
    accepted_credits: dict[str, tuple[str, int]] = field(default_factory=dict)
    debits_by_order: dict[str, list[int]] = field(default_factory=dict)
    credits_by_order: dict[str, list[int]] = field(default_factory=dict)
    provider_credits_by_grant: dict[str, list[tuple[str, int]]] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    @staticmethod
    def _entity_id_from_event(event_id: str) -> str:
        if event_id.startswith(f"{AUCTION_HOLD_KIND}:"):
            parts = event_id.split(":", 2)
            return parts[2] if len(parts) == 3 else event_id
        parts = event_id.split(":", 3)
        return parts[3] if len(parts) == 4 else event_id

    def top_up(self, workspace_id: str, amount_microdollars: int) -> None:
        with self._lock:
            if workspace_id not in self.balances:
                raise ValueError("credit_account_not_found")
            self.balances[workspace_id] += amount_microdollars

    def balance(self, workspace_id: str) -> int:
        with self._lock:
            return self.balances[workspace_id]

    def hold(
        self,
        *,
        workspace_id: str,
        amount_microdollars: int,
        event_id: str,
    ) -> HoldOutcome:
        ledger_mod._require_non_empty_text(workspace_id, "workspace_id")
        ledger_mod._require_non_empty_text(event_id, "event_id")
        amount = ledger_mod._require_non_negative_int(amount_microdollars, "amount_microdollars")
        with self._lock:
            self.calls.append(LedgerCall("hold", workspace_id, amount, event_id))
        if amount == 0:
            return HoldOutcome.ACCEPTED
        prefix = f"{AUCTION_HOLD_KIND}:"
        if not event_id.startswith(prefix) or len(event_id) <= len(prefix):
            raise ValueError("event_id_must_start_with_kind")
        with self._lock:
            exc = self.fail_hold_events.get(event_id)
        if exc is not None:
            raise exc
        if self.on_hold is not None:
            override = self.on_hold(workspace_id, amount, event_id)
            if override is not None:
                if override is HoldOutcome.REFUSED:
                    with self._lock:
                        self.seen_events.add(event_id)
                        self.refused_events.add(event_id)
                return override
        with self._lock:
            if event_id in self.seen_events:
                if event_id in self.refused_events:
                    return HoldOutcome.REFUSED
                return HoldOutcome.ACCEPTED
            if (
                event_id in self.refuse_events
                or workspace_id not in self.balances
                or self.balances[workspace_id] < amount
            ):
                self.seen_events.add(event_id)
                self.refused_events.add(event_id)
                return HoldOutcome.REFUSED
            self.balances[workspace_id] -= amount
            self.seen_events.add(event_id)
            self.accepted_debits[event_id] = (workspace_id, amount)
            order_id = self._entity_id_from_event(event_id)
            self.debits_by_order.setdefault(order_id, []).append(amount)
            return HoldOutcome.ACCEPTED

    def pay_provider(
        self,
        *,
        workspace_id: str,
        amount_microdollars: int,
        event_id: str,
    ) -> None:
        ledger_mod._require_non_empty_text(workspace_id, "workspace_id")
        ledger_mod._require_non_empty_text(event_id, "event_id")
        amount = ledger_mod._require_non_negative_int(amount_microdollars, "amount_microdollars")
        with self._lock:
            self.calls.append(LedgerCall("charge", workspace_id, amount, event_id))
        if amount == 0:
            return
        with self._lock:
            exc = self.fail_charge_events.get(event_id)
        if exc is not None:
            raise exc
        if self.on_charge is not None:
            self.on_charge(workspace_id, amount, event_id)
        with self._lock:
            if event_id in self.seen_events:
                return
            if workspace_id not in self.balances:
                raise LedgerError("missing_credit_account", cause_type="ValueError")
            self.balances[workspace_id] += amount
            self.seen_events.add(event_id)
            self.accepted_credits[event_id] = (workspace_id, amount)
            grant_id = self._entity_id_from_event(event_id)
            self.provider_credits_by_grant.setdefault(grant_id, []).append((workspace_id, amount))

    def release(
        self,
        *,
        workspace_id: str,
        amount_microdollars: int,
        event_id: str,
    ) -> None:
        ledger_mod._require_non_empty_text(workspace_id, "workspace_id")
        ledger_mod._require_non_empty_text(event_id, "event_id")
        amount = ledger_mod._require_non_negative_int(amount_microdollars, "amount_microdollars")
        with self._lock:
            self.calls.append(LedgerCall("release", workspace_id, amount, event_id))
        if amount == 0:
            return
        with self._lock:
            exc = self.fail_release_events.get(event_id)
        if exc is not None:
            raise exc
        if self.on_release is not None:
            self.on_release(workspace_id, amount, event_id)
        with self._lock:
            if event_id in self.seen_events:
                return
            if workspace_id not in self.balances:
                raise LedgerError("missing_credit_account", cause_type="ValueError")
            self.balances[workspace_id] += amount
            self.seen_events.add(event_id)
            self.accepted_credits[event_id] = (workspace_id, amount)
            order_id = self._entity_id_from_event(event_id)
            self.credits_by_order.setdefault(order_id, []).append(amount)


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
    caplog: pytest.LogCaptureFixture,
) -> None:
    book = env.book
    bid = book.book_id()
    _setup_grade_and_offer(book, limit_price=30_000_000, max_concurrency=2)
    fake = FakeLedger(
        balances={
            "ws-b1": 100_000,
            "ws-b2": 10,
            "ws-b3": 100_000,
            "ws-b4": 100_000,
            "ws-seller": 0,
        }
    )
    worker = AuctionLedgerWorker(book, fake)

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
    assert fake.calls == [LedgerCall("hold", "ws-b1", 50_000, hold_event_id(bid, "ord-ok"))]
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
    assert fake.calls == [LedgerCall("hold", "ws-b2", 500, hold_event_id(bid, "ord-refused"))]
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
        LedgerCall("hold", "ws-b3", 2_000, hold_event_id(bid, "ord-cancel-early")),
        LedgerCall("release", "ws-b3", 2_000, ledger_event_id(bid, "release:ord-cancel-early")),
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
        LedgerCall("hold", "ws-b2", 500, hold_event_id(bid, "ord-cancel-early-refused"))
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
        LedgerCall("charge", "ws-seller", p1, ledger_event_id(bid, f"charge:{g1.grant_id}")),
        LedgerCall("charge", "ws-seller", p2, ledger_event_id(bid, f"charge:{g2.grant_id}")),
        LedgerCall("release", "ws-b1", expected_release, ledger_event_id(bid, "release:ord-ok")),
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
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=ledger_mod.__name__):
        rep = worker.drain()
    assert rep == DrainReport(
        charge=KindReport(applied=1),
        release=KindReport(applied=1),
    )
    p3, _f3 = split_fee(exact_cost, 500)
    # Charge paid the provider its net share; release was amount 0 so NO release call!
    assert fake.calls == [
        LedgerCall("charge", "ws-seller", p3, ledger_event_id(bid, f"charge:{g3.grant_id}"))
    ]
    zero_rel_logs = [
        r.getMessage()
        for r in caplog.records
        if "auction_ledger.applied" in r.getMessage()
        and "kind=release" in r.getMessage()
        and "order_id=ord-zero-rel" in r.getMessage()
    ]
    assert len(zero_rel_logs) == 1
    assert "ledger_called=False" in zero_rel_logs[0]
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
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=ledger_mod.__name__):
        rep = worker.apply("ord-zero-hold")
    assert rep == DrainReport(hold=KindReport(applied=1))
    assert fake.calls == []
    zero_hold_logs = [
        r.getMessage()
        for r in caplog.records
        if "auction_ledger.applied" in r.getMessage()
        and "kind=hold" in r.getMessage()
        and "order_id=ord-zero-hold" in r.getMessage()
    ]
    assert len(zero_hold_logs) == 1
    assert "ledger_called=False" in zero_hold_logs[0]
    book.cancel_order("ord-zero-hold")
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=ledger_mod.__name__):
        rep = worker.apply("ord-zero-hold")
    assert rep == DrainReport(release=KindReport(applied=1))
    assert fake.calls == []
    zero_hold_rel_logs = [
        r.getMessage()
        for r in caplog.records
        if "auction_ledger.applied" in r.getMessage()
        and "kind=release" in r.getMessage()
        and "order_id=ord-zero-hold" in r.getMessage()
    ]
    assert len(zero_hold_rel_logs) == 1
    assert "ledger_called=False" in zero_hold_rel_logs[0]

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
    worker = AuctionLedgerWorker(book, fake)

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

    def book_id(self) -> str:
        return self._inner.book_id()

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
    worker = AuctionLedgerWorker(crashy_hold_book, fake)
    rep_crash_hold = worker.drain()
    assert rep_crash_hold == DrainReport(hold=KindReport(failed=1))

    # The ledger debited once and the book still shows PENDING_NEW.
    assert fake.balance("ws-crash") == 4_000
    assert fake.debits_by_order == {"ord-crash": [1_000]}
    ord_mid = book.get_order("ord-crash")
    assert ord_mid is not None and ord_mid.state.status is OrderStatus.PENDING_NEW

    # Next drain from a different pool replays under the same event id, gets duplicate -> ACCEPTED, does NOT debit twice.
    pool2 = env.make_pool(max_size=3, lock_timeout_ms=5000)
    try:
        worker2 = AuctionLedgerWorker(AuctionBook(pool2), fake)
        rep = worker2.drain()
        assert rep == DrainReport(hold=KindReport(applied=1))
        assert fake.balance("ws-crash") == 4_000
        assert fake.debits_by_order == {"ord-crash": [1_000]}
        ord_funded = book.get_order("ord-crash")
        assert ord_funded is not None and ord_funded.state.status is OrderStatus.NEW

        # Cancel -> release succeeds at the ledger, then mark_ledger_instruction_applied crashes once.
        book.cancel_order("ord-crash")
        crashy_rel_book = _FailOnceBookWrapper(book, fail_mark_applied_once=True)
        worker_rel = AuctionLedgerWorker(crashy_rel_book, fake)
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
    bid = book.book_id()
    _setup_grade_and_offer(book, limit_price=30_000_000, max_concurrency=10)
    fake = FakeLedger(balances={"ws-a": 100_000, "ws-b": 100_000, "ws-seller": 0})
    worker = AuctionLedgerWorker(book, fake)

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
    charge_event = ledger_event_id(bid, f"charge:{g.grant_id}")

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


def test_unforeseen_exception_isolated_per_order(
    env: LedgerEnv,
    caplog: pytest.LogCaptureFixture,
) -> None:
    book = env.book
    bid = book.book_id()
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
    boom_event = hold_event_id(bid, "ord-boom")
    fake = FakeLedger(balances={"ws-1": 10_000})
    fake.fail_hold_events[boom_event] = RuntimeError("unexpected programming bug")
    worker = AuctionLedgerWorker(book, fake)

    with caplog.at_level(logging.ERROR, logger=ledger_mod.__name__):
        rep_drain = worker.drain()

    # Other order in the same drain was applied; failing order was isolated and counted failed.
    assert rep_drain == DrainReport(hold=KindReport(applied=1, failed=1))
    ord_after = book.get_order("ord-after")
    assert ord_after is not None and ord_after.state.status is OrderStatus.NEW
    ord_boom = book.get_order("ord-boom")
    assert ord_boom is not None and ord_boom.state.status is OrderStatus.PENDING_NEW

    # Logged at ERROR with IDs, error_type, and where — no exc_info and no exception text.
    err_records = [
        r
        for r in caplog.records
        if r.levelno == logging.ERROR and "auction_ledger.order_error" in r.message
    ]
    assert len(err_records) == 1
    assert err_records[0].exc_info is None
    assert "ord-boom" in err_records[0].message
    assert "error_type=RuntimeError" in err_records[0].message
    assert "where=" in err_records[0].message
    assert "unexpected programming bug" not in err_records[0].message

    # apply(order_id) also isolates Exception and returns its report.
    caplog.clear()
    with caplog.at_level(logging.ERROR, logger=ledger_mod.__name__):
        rep_apply = worker.apply("ord-boom")
    assert rep_apply == DrainReport(hold=KindReport(failed=1))
    assert any(
        r.levelno == logging.ERROR and "auction_ledger.order_error" in r.message
        for r in caplog.records
    )

    # Clear the bug -> drain from a different pool retries ord-boom cleanly.
    del fake.fail_hold_events[boom_event]
    pool2 = env.make_pool(max_size=3, lock_timeout_ms=5000)
    try:
        rep_retry = AuctionLedgerWorker(AuctionBook(pool2), fake).drain()
        assert rep_retry == DrainReport(hold=KindReport(applied=1))
    finally:
        pool2.close()
    assert fake.balance("ws-1") == 8_000
    env.assert_invariants()


def test_l2_base_exception_is_not_swallowed(env: LedgerEnv) -> None:
    class _FatalSignal(BaseException):
        pass

    book = env.book
    bid = book.book_id()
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

    target_ev = hold_event_id(bid, "ord-base-exc")

    def raise_base(workspace_id: str, amount: int, event_id: str) -> HoldOutcome | None:
        if event_id == target_ev:
            raise _FatalSignal("must not be caught")
        return None

    fake = FakeLedger(balances={"ws-1": 10_000}, on_hold=raise_base)
    worker = AuctionLedgerWorker(book, fake)
    with pytest.raises(_FatalSignal, match="must not be caught"):
        worker.drain()

    fake.on_hold = None
    pool2 = env.make_pool(max_size=3, lock_timeout_ms=5000)
    try:
        rep = AuctionLedgerWorker(AuctionBook(pool2), fake).drain()
        assert rep == DrainReport(hold=KindReport(applied=1))
    finally:
        pool2.close()
    env.assert_invariants()


# --- (d) Concurrent drain re-read without locks ------------------------------


def test_reread_skips_instruction_applied_by_other_worker(env: LedgerEnv) -> None:
    """If Worker B fetched a pending hold before Worker A applied it, B's
    per-order re-read sees no pending rows and makes no ledger call."""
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

        def book_id(self) -> str:
            return self._inner.book_id()

        def pending_ledger_instructions(
            self, *, limit: int = 100, order_id: str | None = None, after_outbox_id: int = 0
        ) -> tuple[LedgerInstruction, ...]:
            rows = self._inner.pending_ledger_instructions(
                limit=limit, order_id=order_id, after_outbox_id=after_outbox_id
            )
            fetched_pending.set()
            assert allow_continue.wait(timeout=HANG)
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
    pool2 = env.make_pool(max_size=3, lock_timeout_ms=5000)
    worker_a = AuctionLedgerWorker(book, fake)
    worker_b = AuctionLedgerWorker(PausingReaderBook(AuctionBook(pool2)), fake)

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
        assert fetched_pending.wait(timeout=HANG)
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
        thread_b.join(timeout=HANG)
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
    bid = book.book_id()
    _setup_grade_and_offer(book, seller=ws_seller_id, limit_price=30_000_000, max_concurrency=10)
    ledger = StoreAuctionLedger(store)
    worker = AuctionLedgerWorker(book, ledger)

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
        ("auction_hold", -40_000, hold_event_id(bid, "ord-store-1"))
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
        if event_id in fake.seen_events:
            return None
        roll = rng.random()
        if roll < 0.18:
            state["errors_injected"] += 1
            raise (
                TimeoutError("injected hold timeout")
                if rng.random() < 0.5
                else LedgerError("store_error", cause_type="TimeoutError")
            )
        if roll < 0.42:
            return HoldOutcome.REFUSED
        return None

    def fault_charge(workspace_id: str, amount: int, event_id: str) -> None:
        if state["allow_faults"] and event_id not in fake.seen_events and rng.random() < 0.25:
            state["errors_injected"] += 1
            raise StoreUnavailable("injected charge unavailable")

    def fault_release(workspace_id: str, amount: int, event_id: str) -> None:
        if state["allow_faults"] and event_id not in fake.seen_events and rng.random() < 0.25:
            state["errors_injected"] += 1
            raise LedgerError("store_error", cause_type="LedgerError")

    fake = FakeLedger(
        balances={
            "ws-buyer-1": 10**12,
            "ws-buyer-2": 10**12,
            "ws-buyer-3": 10**12,
            "ws-seller-1": 0,
            "ws-seller-2": 0,
        },
        on_hold=fault_or_refuse_hold,
        on_charge=fault_charge,
        on_release=fault_release,
    )
    worker = AuctionLedgerWorker(book, fake)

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
                rep_crash = AuctionLedgerWorker(crashy, fake).drain(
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
    fake = FakeLedger(balances={"ws-victim": 100_000, "ws-good": 100_000, "ws-seller": 0})
    worker = AuctionLedgerWorker(book, fake)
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
    assert fake.calls == [
        LedgerCall("hold", "ws-good", 500, hold_event_id(book.book_id(), "ord-healthy"))
    ]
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

        def book_id(self) -> str:
            return TEST_BOOK_ID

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
    # charged_microdollars matches the 300 charge so only charge_after_or_unapplied_before_release fires.
    final_charged_order = replace(final_order, charged_microdollars=300)
    rows_bad_order = (
        LedgerInstruction(1, OutboxKind.HOLD, "ord-corrupt-seq", None, 1_000, 0, 0, "hold:ord-corrupt-seq", now, now, False),
        LedgerInstruction(2, OutboxKind.RELEASE, "ord-corrupt-seq", None, 700, 0, 0, "release:ord-corrupt-seq", now, None, False),
        LedgerInstruction(3, OutboxKind.CHARGE, "ord-corrupt-seq", "g-1", 300, 270, 30, "charge:g-1", now, None, False),
    )
    w1 = AuctionLedgerWorker(CorruptReaderBook(rows_bad_order, final_charged_order), fake)
    with caplog.at_level(logging.ERROR, logger=ledger_mod.__name__):
        rep1 = w1.apply("ord-corrupt-seq")
    assert rep1 == DrainReport(release=KindReport(failed=1))
    assert fake.calls == []
    assert any(
        "charge_after_or_unapplied_before_release" in r.getMessage() for r in caplog.records
    )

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
    w2 = AuctionLedgerWorker(CorruptReaderBook(rows_non_final, non_final_order), fake)
    rep2 = w2.apply("ord-corrupt-seq")
    assert rep2 == DrainReport(release=KindReport(failed=1))
    assert fake.calls == []

    # Case 3: release row when hold was never applied (hold has outbox_id > release).
    rows_unapplied_hold = (
        LedgerInstruction(1, OutboxKind.RELEASE, "ord-corrupt-seq", None, 1_000, 0, 0, "release:ord-corrupt-seq", now, None, False),
        LedgerInstruction(2, OutboxKind.HOLD, "ord-corrupt-seq", None, 1_000, 0, 0, "hold:ord-corrupt-seq", now, None, False),
    )
    w3 = AuctionLedgerWorker(CorruptReaderBook(rows_unapplied_hold, final_order), fake)
    rep3 = w3.apply("ord-corrupt-seq")
    assert rep3 == DrainReport(release=KindReport(failed=1))
    assert fake.calls == []


# --- (h) L6: Provider payout on charge ---------------------------------------


class _GrantOverrideBook:
    """Forwards ``AuctionBook`` calls while substituting ``get_grant``."""

    def __init__(self, inner: AuctionBook, override: Callable[[str], Grant | None]) -> None:
        self._inner = inner
        self._override = override

    def book_id(self) -> str:
        return self._inner.book_id()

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
    assert AuctionLedgerWorker(book, fake_init).apply(order_id).hold.applied == 1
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
    bid = book.book_id()
    grant, charge, provider_share, fee = _setup_pending_charge(
        env, order_id="ord-l6-idemp", buyer="ws-buyer", seller="ws-seller", fee_bps=550
    )
    assert provider_share > 0 and fee > 0 and provider_share + fee == charge
    charge_event = ledger_event_id(bid, f"charge:{grant.grant_id}")

    fake = FakeLedger(balances={"ws-buyer": 50_000, "ws-seller": 1_000})
    # Crash once between pay_provider and mark_ledger_instruction_applied.
    crashy = _FailOnceBookWrapper(book, fail_mark_applied_once=True)
    rep_crash = AuctionLedgerWorker(crashy, fake).apply("ord-l6-idemp")
    assert rep_crash == DrainReport(charge=KindReport(failed=1))

    # Provider was credited once; charge row is still pending.
    assert fake.balance("ws-seller") == 1_000 + provider_share
    assert fake.provider_credits_by_grant == {grant.grant_id: [("ws-seller", provider_share)]}
    assert [r.kind for r in book.pending_ledger_instructions(order_id="ord-l6-idemp")] == [
        OutboxKind.CHARGE,
        OutboxKind.RELEASE,
    ]

    # A second worker on a separate pool replays: credits once, marks charge and release applied.
    pool2 = env.make_pool(max_size=3, lock_timeout_ms=5000)
    try:
        worker2 = AuctionLedgerWorker(AuctionBook(pool2), fake)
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


def test_charge_zero_provider_share_skips_ledger_call_and_marks_applied(
    env: LedgerEnv,
    caplog: pytest.LogCaptureFixture,
) -> None:
    book = env.book
    bid = book.book_id()
    grant, charge, provider_share, fee = _setup_pending_charge(
        env, order_id="ord-l6-zero-prov", buyer="ws-buyer", seller="ws-seller", fee_bps=10_000
    )
    assert charge > 0 and provider_share == 0 and fee == charge

    fake = FakeLedger(balances={"ws-buyer": 50_000, "ws-seller": 0})
    with caplog.at_level(logging.INFO, logger=ledger_mod.__name__):
        rep = AuctionLedgerWorker(book, fake).apply("ord-l6-zero-prov")
    assert rep == DrainReport(
        charge=KindReport(applied=1),
        release=KindReport(applied=1),
    )
    # No charge call was made; only the release call was made.
    assert fake.calls == [
        LedgerCall(
            "release",
            "ws-buyer",
            50_000 - charge,
            ledger_event_id(bid, "release:ord-l6-zero-prov"),
        )
    ]
    charge_logs = [
        r.getMessage()
        for r in caplog.records
        if "auction_ledger.applied" in r.getMessage()
        and "kind=charge" in r.getMessage()
        and "order_id=ord-l6-zero-prov" in r.getMessage()
    ]
    assert len(charge_logs) == 1
    assert "ledger_called=False" in charge_logs[0]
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
    worker = AuctionLedgerWorker(book, ledger)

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
    charge_event = ledger_event_id(book.book_id(), f"charge:{grant.grant_id}")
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
        rep = AuctionLedgerWorker(wrapped, fake).apply("ord-inv-missing-g")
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
        rep = AuctionLedgerWorker(wrapped, fake).apply("ord-inv-order-g")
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
        rep = AuctionLedgerWorker(wrapped, fake).apply("ord-inv-amt-g")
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
        rep = AuctionLedgerWorker(wrapped, fake).apply("ord-inv-seller-g")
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
    worker = AuctionLedgerWorker(book, StoreAuctionLedger(store))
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
    rep_self = AuctionLedgerWorker(wrapped, StoreAuctionLedger(store)).apply("ord-self-same")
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
    worker = AuctionLedgerWorker(book, StoreAuctionLedger(store))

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


# --- (i) Hold answer conflict (K2) -------------------------------------------


@pytest.mark.parametrize(
    ("hold_amount", "initial_balance", "expected_outcome"),
    [
        (0, 0, "accepted"),
        (1_000, 10_000, "accepted"),
        (1_000, 100, "refused"),
    ],
    ids=["zero-hold", "accepted-conflict", "refused-conflict"],
)
def test_hold_answer_conflict_logs_error_counts_failed_and_makes_no_undo_call(
    env: LedgerEnv,
    caplog: pytest.LogCaptureFixture,
    hold_amount: int,
    initial_balance: int,
    expected_outcome: str,
) -> None:
    book = env.book
    bid = book.book_id()
    book.add_grade("pro")
    book.place_order(
        order_id="ord-conflict",
        grade="pro",
        owner="ws-conflict",
        batch_id="b-conflict",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=hold_amount,
        lifetime_seconds=3600,
    )

    class ConflictOnHoldBook:
        def __init__(self, inner: AuctionBook) -> None:
            self._inner = inner

        def book_id(self) -> str:
            return self._inner.book_id()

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
            raise ConflictError(f"hold for order {order_id!r} was already recorded differently")

        def mark_ledger_instruction_applied(self, outbox_id: int) -> LedgerInstruction:
            return self._inner.mark_ledger_instruction_applied(outbox_id)

    fake = FakeLedger(balances={"ws-conflict": initial_balance})
    with caplog.at_level(logging.ERROR, logger=ledger_mod.__name__):
        rep = AuctionLedgerWorker(ConflictOnHoldBook(book), fake).apply("ord-conflict")
    assert rep == DrainReport(hold=KindReport(failed=1))
    # Never makes any release/undo call on conflict.
    assert not any(c.kind == "release" for c in fake.calls)
    assert fake.accepted_credits == {}
    if hold_amount == 0:
        assert fake.calls == []
    conflict_msgs = [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.ERROR and "auction_ledger.hold_answer_conflict" in r.getMessage()
    ]
    assert len(conflict_msgs) == 1
    msg = conflict_msgs[0]
    assert "kind=hold" in msg
    assert "order_id=ord-conflict" in msg
    assert "workspace_id=ws-conflict" in msg
    assert f"amount_microdollars={hold_amount}" in msg
    assert f"event_id={hold_event_id(bid, 'ord-conflict')}" in msg
    assert f"outcome={expected_outcome}" in msg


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
    bid = book.book_id()
    base_worker = AuctionLedgerWorker(book, StoreAuctionLedger(store))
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

    worker = AuctionLedgerWorker(book, CountingStoreLedger(store))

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
    assert set(all_cycle1_bad) == {ledger_event_id(bid, f"release:{oid}") for oid in bad_ids}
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
    assert set(all_cycle2_bad) == {ledger_event_id(bid, f"release:{oid}") for oid in bad_ids}
    env.assert_invariants()


def test_l2_order_straddling_two_pages_applied_once_never_twice(env: LedgerEnv) -> None:
    book = env.book
    bid = book.book_id()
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
        balances={"ws-buyer": 100_000, "ws-seller": 0, "ws-after": 100_000, "ws-stuck": 10_000},
        fail_hold_events={
            hold_event_id(bid, "ord-stuck-1"): TimeoutError("stuck"),
            hold_event_id(bid, "ord-stuck-2"): TimeoutError("stuck"),
            hold_event_id(bid, "ord-stuck-3"): TimeoutError("stuck"),
        },
    )
    worker = AuctionLedgerWorker(book, fake)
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
    ch1_ev = ledger_event_id(bid, f"charge:{g1.grant_id}")
    ch2_ev = ledger_event_id(bid, f"charge:{g2.grant_id}")
    rel_ev = ledger_event_id(bid, "release:ord-straddle")
    straddle_calls = [
        c for c in fake.calls if c.event_id in {ch1_ev, ch2_ev, rel_ev}
    ]
    assert straddle_calls == [
        LedgerCall("charge", "ws-seller", p1, ch1_ev),
        LedgerCall("charge", "ws-seller", p2, ch2_ev),
        LedgerCall(
            "release",
            "ws-buyer",
            50_000 - (s1.charged_microdollars + s2.charged_microdollars),
            rel_ev,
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
    fake = FakeLedger(
        balances={"ws-buyer-40": 1_000_000, **{f"ws-seller-{i:02d}": 0 for i in range(40)}}
    )
    assert AuctionLedgerWorker(book, fake).apply("ord-40").hold.applied == 1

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

        def book_id(self) -> str:
            return self._inner.book_id()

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
    rep = AuctionLedgerWorker(spy_book, fake).apply("ord-40")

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

        def book_id(self) -> str:
            return TEST_BOOK_ID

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
            ledger=fake,
        ).apply("ord-l3-def")
    assert rep4 == DrainReport(charge=KindReport(failed=1))
    assert fake.calls == []
    assert any("invalid_charge_split" in r.message for r in caplog.records)


# --- (l) K9 book identity in event ids & worker book_id checks ---------------


def test_worker_rejects_invalid_book_id_and_reads_fresh_id_every_call() -> None:
    now = datetime.now(UTC)
    ids = ["aaaaaaaaaaaa", "bbbbbbbbbbbb"]

    class RotatingBookIdStub:
        def __init__(self, book_ids: list[Any], pending: tuple[LedgerInstruction, ...] = ()) -> None:
            self._ids = list(book_ids)
            self._pending = list(pending)
            self.book_id_calls = 0

        def book_id(self) -> str:
            self.book_id_calls += 1
            return self._ids.pop(0)

        def pending_ledger_instructions(
            self, *, limit: int = 100, order_id: str | None = None, after_outbox_id: int = 0
        ) -> tuple[LedgerInstruction, ...]:
            rows = [
                r
                for r in self._pending
                if r.applied_at is None
                and r.outbox_id > after_outbox_id
                and (order_id is None or r.order_id == order_id)
            ]
            return tuple(rows[:limit])

        def get_order(self, order_id: str) -> Order | None:
            return Order(
                order_id=order_id,
                grade="pro",
                owner="ws-rot",
                batch_id=f"b-{order_id}",
                api_key_hash="",
                state=OrderState(OrderStatus.PENDING_NEW, 1, 1, 0, 0),
                limit_price=50_000_000,
                limit_bps=None,
                deadline=now,
                on_deadline=OnDeadline.SPOT,
                hold_microdollars=100,
                charged_microdollars=0,
                sequence=1,
                created_at=now,
                updated_at=now,
            )

        def get_grant(self, grant_id: str) -> Grant | None:
            return None

        def list_order_outbox(self, order_id: str) -> tuple[LedgerInstruction, ...]:
            return tuple(r for r in self._pending if r.order_id == order_id)

        def record_hold_result(self, order_id: str, *, refused: bool = False) -> Order:
            self._pending = [r for r in self._pending if r.order_id != order_id]
            order = self.get_order(order_id)
            assert order is not None
            return order

        def mark_ledger_instruction_applied(self, outbox_id: int) -> LedgerInstruction:
            raise AssertionError("not expected")

    # Invalid book_ids raise RuntimeError on both apply() and drain().
    for bad in ("", "short", "0123456789AB", "0123456789ag", "0123456789ab\n", None, 42):
        fake = FakeLedger(balances={"ws-rot": 1_000})
        with pytest.raises(RuntimeError, match="book_id"):
            AuctionLedgerWorker(RotatingBookIdStub([bad]), fake).apply("ord-1")
        with pytest.raises(RuntimeError, match="book_id"):
            AuctionLedgerWorker(RotatingBookIdStub([bad]), fake).drain()

    # Worker reads book_id() once per call and never caches it across calls.
    h1 = LedgerInstruction(1, OutboxKind.HOLD, "ord-rot-1", None, 100, 0, 0, "hold:ord-rot-1", now, None, False)
    h2 = LedgerInstruction(2, OutboxKind.HOLD, "ord-rot-2", None, 100, 0, 0, "hold:ord-rot-2", now, None, False)
    stub = RotatingBookIdStub(ids, pending=(h1, h2))
    fake = FakeLedger(balances={"ws-rot": 1_000})
    worker = AuctionLedgerWorker(stub, fake)

    assert worker.apply("ord-rot-1") == DrainReport(hold=KindReport(applied=1))
    assert stub.book_id_calls == 1
    assert worker.drain() == DrainReport(hold=KindReport(applied=1))
    assert stub.book_id_calls == 2
    assert [c.event_id for c in fake.calls] == [
        hold_event_id("aaaaaaaaaaaa", "ord-rot-1"),
        hold_event_id("bbbbbbbbbbbb", "ord-rot-2"),
    ]


def test_k9_two_schemas_same_order_id_and_grant_numbers_debit_and_pay_separately(
    pg_dsn: str,
    admin_conn: psycopg.Connection[Any],
) -> None:
    """Two independent exchange schemas sharing one credit ledger must debit and
    pay separately even when both hold the same order id and their first grants
    carry the same round number and fill number."""
    store = InMemoryStore()
    u_buyer = store.ensure_user("k9-buyer", "k9-buyer@example.com")
    ws_buyer = str(
        store.create_workspace(str(u_buyer.id), "ws-k9-buyer", trial_credit_microdollars=0).id
    )
    assert store.credit_workspace_once(ws_buyer, 200_000, "seed-k9-buyer") is True

    u_seller = store.ensure_user("k9-seller", "k9-seller@example.com")
    ws_seller = str(
        store.create_workspace(str(u_seller.id), "ws-k9-seller", trial_credit_microdollars=0).id
    )

    env1 = _create_env(pg_dsn, admin_conn)
    env2 = _create_env(pg_dsn, admin_conn)
    try:
        assert env1.book.book_id() != env2.book.book_id()
        ledger = StoreAuctionLedger(store)
        grant_ids: list[str] = []
        expected_charge = 0
        expected_provider = 0

        for idx, cur_env in enumerate((env1, env2), start=1):
            book = cur_env.book
            _setup_grade_and_offer(book, seller=ws_seller, limit_price=30_000_000, max_concurrency=4)
            book.place_order(
                order_id="ord-shared-id",
                grade="pro",
                owner=ws_buyer,
                batch_id="batch-shared-id",
                limit_price=50_000_000,
                quantity=1,
                hold_microdollars=20_000,
                lifetime_seconds=3600,
            )
            worker = AuctionLedgerWorker(book, ledger)
            assert worker.drain() == DrainReport(hold=KindReport(applied=1))

            # Confirm a fresh debit happened in each schema (not deduplicated as duplicate).
            mid_summary = live_credit_summary(ws_buyer, store=store)
            assert mid_summary is not None
            assert mid_summary["available"] == 200_000 - idx * 20_000 + (idx - 1) * (20_000 - expected_charge)

            book.run_round("pro")
            grant = book.claim_grants("gw-k9", limit=1)[0]
            grant_ids.append(grant.grant_id)
            settled = book.settle_grant(
                grant.grant_id,
                "gw-k9",
                delivered_quantity=1,
                input_tokens=10_001,
                output_tokens=1_001,
                fee_bps=550,
            )
            expected_charge = settled.charged_microdollars
            expected_provider, _fee = split_fee(expected_charge, 550)
            assert worker.drain() == DrainReport(
                charge=KindReport(applied=1),
                release=KindReport(applied=1),
            )
            cur_env.assert_invariants()

        # Both fresh schemas numbered their first grant alike; only the random part differs.
        assert grant_ids[0][:33] == grant_ids[1][:33] == "grant-0000000000000000001-0000000"
        assert grant_ids[0] != grant_ids[1]
        # Two distinct hold movements recorded on the shared store.
        movements = store.list_credit_movements(ws_buyer)
        assert len(movements) == 2
        assert {m.movement_id for m in movements} == {
            hold_event_id(env1.book.book_id(), "ord-shared-id"),
            hold_event_id(env2.book.book_id(), "ord-shared-id"),
        }
        # Buyer charged twice; provider paid twice.
        buyer_end = live_credit_summary(ws_buyer, store=store)
        seller_end = live_credit_summary(ws_seller, store=store)
        assert buyer_end is not None and seller_end is not None
        assert buyer_end["available"] == 200_000 - 2 * expected_charge
        assert seller_end["available"] == 2 * expected_provider
    finally:
        _destroy_env(env1)
        _destroy_env(env2)


# --- (m) Two-worker concurrency & crash tests against real InMemoryStore -----


def _make_store_workspaces(
    store: InMemoryStore,
    specs: list[tuple[str, int]],
) -> dict[str, str]:
    out: dict[str, str] = {}
    for name, initial in specs:
        u = store.ensure_user(f"u-{name}", f"{name}@example.com")
        ws = store.create_workspace(str(u.id), f"ws-{name}", trial_credit_microdollars=0)
        ws_id = str(ws.id)
        if initial > 0:
            assert store.credit_workspace_once(ws_id, initial, f"seed-{name}") is True
        out[name] = ws_id
    return out


def test_t1_concurrent_hold_refused_then_topup_late_worker_also_refused(env: LedgerEnv) -> None:
    """T1: Worker A's debit is held before reaching the store; Worker B asks, is
    refused (short balance), records refusal and applies release; buyer tops up;
    Worker A proceeds and is refused too; order is rejected and balance equals
    starting balance plus top-up."""
    store = InMemoryStore()
    ws = _make_store_workspaces(store, [("buyer", 100)])
    ws_buyer = ws["buyer"]

    book = env.book
    book.add_grade("pro")
    book.place_order(
        order_id="ord-t1",
        grade="pro",
        owner=ws_buyer,
        batch_id="b-t1",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=1_000,
        lifetime_seconds=3600,
    )

    entered_a = threading.Event()
    allow_a = threading.Event()

    class HoldingBeforeDebitStore:
        def __init__(self, inner: InMemoryStore) -> None:
            self._inner = inner

        def debit_workspace_guarded(
            self,
            workspace_id: str,
            amount_microdollars: int,
            event_id: str,
            *,
            kind: str,
            remember_refusal: bool = False,
        ) -> str:
            entered_a.set()
            assert allow_a.wait(timeout=HANG), "timed out waiting to release worker A"
            return self._inner.debit_workspace_guarded(
                workspace_id,
                amount_microdollars,
                event_id,
                kind=kind,
                remember_refusal=remember_refusal,
            )

        def credit_workspace_once(
            self, workspace_id: str, amount_microdollars: int, event_id: str
        ) -> bool:
            return self._inner.credit_workspace_once(workspace_id, amount_microdollars, event_id)

    pool_a = env.make_pool(max_size=3)
    pool_b = env.make_pool(max_size=3)
    worker_a = AuctionLedgerWorker(
        AuctionBook(pool_a), StoreAuctionLedger(HoldingBeforeDebitStore(store))
    )
    worker_b = AuctionLedgerWorker(AuctionBook(pool_b), StoreAuctionLedger(store))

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
        assert entered_a.wait(timeout=HANG), "worker A never entered debit_workspace_guarded"

        rep_b = worker_b.drain()
        assert rep_b == DrainReport(hold=KindReport(refused=1), release=KindReport(applied=1))
        ord_after_b = book.get_order("ord-t1")
        assert ord_after_b is not None and ord_after_b.state.status is OrderStatus.REJECTED

        # Buyer tops up while A's call is still held before reaching the store.
        assert store.credit_workspace_once(ws_buyer, 5_000, "topup-t1") is True
    finally:
        allow_a.set()
        thread_a.join(timeout=HANG)
        pool_a.close()
        pool_b.close()

    assert not thread_a.is_alive()
    assert not err_a
    assert res_a == [DrainReport(hold=KindReport(refused=1))]
    order = book.get_order("ord-t1")
    assert order is not None and order.state.status is OrderStatus.REJECTED
    assert book.pending_ledger_instructions(order_id="ord-t1") == ()
    summary = live_credit_summary(ws_buyer, store=store)
    assert summary is not None and summary["available"] == 5_100 and summary["total_credits"] == 5_100
    assert store.list_credit_movements(ws_buyer) == []
    env.assert_invariants()


def test_t2_concurrent_hold_accepted_then_replay_duplicate_no_conflict(env: LedgerEnv) -> None:
    """T2: Worker A's debit is accepted in the real store, then pauses before
    recording it in the book; Worker B replays, receives duplicate -> ACCEPTED,
    and records it; Worker A resumes and records accepted idempotently with one
    debit and no conflict."""
    store = InMemoryStore()
    ws = _make_store_workspaces(store, [("buyer", 5_000)])
    ws_buyer = ws["buyer"]

    book = env.book
    book.add_grade("pro")
    book.place_order(
        order_id="ord-t2",
        grade="pro",
        owner=ws_buyer,
        batch_id="b-t2",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=1_000,
        lifetime_seconds=3600,
    )

    debited_a = threading.Event()
    allow_a_record = threading.Event()
    seen_results: list[str] = []

    class ObservingStore:
        def __init__(self, inner: InMemoryStore, *, pause_after_debit: bool) -> None:
            self._inner = inner
            self._pause = pause_after_debit

        def debit_workspace_guarded(
            self,
            workspace_id: str,
            amount_microdollars: int,
            event_id: str,
            *,
            kind: str,
            remember_refusal: bool = False,
        ) -> str:
            res = self._inner.debit_workspace_guarded(
                workspace_id,
                amount_microdollars,
                event_id,
                kind=kind,
                remember_refusal=remember_refusal,
            )
            seen_results.append(res)
            if self._pause:
                debited_a.set()
                assert allow_a_record.wait(timeout=HANG), "timed out waiting to resume worker A"
            return res

        def credit_workspace_once(
            self, workspace_id: str, amount_microdollars: int, event_id: str
        ) -> bool:
            return self._inner.credit_workspace_once(workspace_id, amount_microdollars, event_id)

    pool_a = env.make_pool(max_size=3)
    pool_b = env.make_pool(max_size=3)
    worker_a = AuctionLedgerWorker(
        AuctionBook(pool_a), StoreAuctionLedger(ObservingStore(store, pause_after_debit=True))
    )
    worker_b = AuctionLedgerWorker(
        AuctionBook(pool_b), StoreAuctionLedger(ObservingStore(store, pause_after_debit=False))
    )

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
        assert debited_a.wait(timeout=HANG), "worker A never completed debit"
        rep_b = worker_b.drain()
        assert rep_b == DrainReport(hold=KindReport(applied=1))
    finally:
        allow_a_record.set()
        thread_a.join(timeout=HANG)
        pool_a.close()
        pool_b.close()

    assert not thread_a.is_alive()
    assert not err_a
    assert res_a == [DrainReport(hold=KindReport(applied=1))]
    assert seen_results == ["accepted", "duplicate"]
    order = book.get_order("ord-t2")
    assert order is not None and order.state.status is OrderStatus.NEW
    summary = live_credit_summary(ws_buyer, store=store)
    assert summary is not None and summary["available"] == 4_000 and summary["total_credits"] == 4_000
    assert len(store.list_credit_movements(ws_buyer)) == 1
    env.assert_invariants()


def test_t4_crash_after_each_ledger_call_converges_with_exact_balances(env: LedgerEnv) -> None:
    """T4: Crash right after the store call and before the book call for hold
    (accepted and refused + top-up), charge, and release against real InMemoryStore."""
    store = InMemoryStore()
    ws = _make_store_workspaces(store, [("buyer", 100_000), ("poor", 100), ("seller", 0)])
    ws_buyer, ws_poor, ws_seller = ws["buyer"], ws["poor"], ws["seller"]

    book = env.book
    _setup_grade_and_offer(book, seller=ws_seller, limit_price=30_000_000, max_concurrency=4)
    ledger = StoreAuctionLedger(store)
    healthy = AuctionLedgerWorker(book, ledger)

    # 1. Accepted hold: crash before record_hold_result -> next pass converges, one debit.
    book.place_order(
        order_id="ord-t4-ok",
        grade="pro",
        owner=ws_buyer,
        batch_id="b-t4-ok",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=40_000,
        lifetime_seconds=3600,
    )
    rep = AuctionLedgerWorker(_FailOnceBookWrapper(book, fail_record_hold_once=True), ledger).apply(
        "ord-t4-ok"
    )
    assert rep == DrainReport(hold=KindReport(failed=1))
    s_mid = live_credit_summary(ws_buyer, store=store)
    assert s_mid is not None and s_mid["available"] == 60_000
    ord_mid = book.get_order("ord-t4-ok")
    assert ord_mid is not None and ord_mid.state.status is OrderStatus.PENDING_NEW

    assert healthy.apply("ord-t4-ok") == DrainReport(hold=KindReport(applied=1))
    s_after_hold = live_credit_summary(ws_buyer, store=store)
    assert s_after_hold is not None and s_after_hold["available"] == 60_000
    assert len(store.list_credit_movements(ws_buyer)) == 1

    # 2. Charge: settle grant, crash before mark_ledger_instruction_applied -> next pass converges, one payout.
    book.run_round("pro")
    grant = book.claim_grants("gw-t4", limit=1)[0]
    settled = book.settle_grant(
        grant.grant_id,
        "gw-t4",
        delivered_quantity=1,
        input_tokens=10_001,
        output_tokens=1_001,
        fee_bps=550,
    )
    charge = settled.charged_microdollars
    provider_share, _fee = split_fee(charge, 550)
    assert 0 < charge < 40_000 and provider_share > 0

    rep_ch = AuctionLedgerWorker(
        _FailOnceBookWrapper(book, fail_mark_applied_once=True), ledger
    ).apply("ord-t4-ok")
    assert rep_ch == DrainReport(charge=KindReport(failed=1))
    s_seller_mid = live_credit_summary(ws_seller, store=store)
    assert s_seller_mid is not None and s_seller_mid["available"] == provider_share
    assert [r.kind for r in book.pending_ledger_instructions(order_id="ord-t4-ok")] == [
        OutboxKind.CHARGE,
        OutboxKind.RELEASE,
    ]

    # 3. Release: apply charge cleanly, then crash on release mark_applied -> next pass converges, one release.
    class FailOnSecondMarkBook(_FailOnceBookWrapper):
        def __init__(self, inner: AuctionBook) -> None:
            super().__init__(inner)
            self._marks = 0

        def mark_ledger_instruction_applied(self, outbox_id: int) -> LedgerInstruction:
            self._marks += 1
            if self._marks == 2:
                raise RuntimeError("simulated crash after release credit")
            return self._inner.mark_ledger_instruction_applied(outbox_id)

    rep_rel_crash = AuctionLedgerWorker(FailOnSecondMarkBook(book), ledger).apply("ord-t4-ok")
    assert rep_rel_crash == DrainReport(charge=KindReport(applied=1), release=KindReport(failed=1))
    s_buyer_mid = live_credit_summary(ws_buyer, store=store)
    assert s_buyer_mid is not None and s_buyer_mid["available"] == 100_000 - charge
    assert [r.kind for r in book.pending_ledger_instructions(order_id="ord-t4-ok")] == [
        OutboxKind.RELEASE
    ]

    assert healthy.apply("ord-t4-ok") == DrainReport(release=KindReport(applied=1))
    s_buyer_end = live_credit_summary(ws_buyer, store=store)
    s_seller_end = live_credit_summary(ws_seller, store=store)
    assert s_buyer_end is not None and s_buyer_end["available"] == 100_000 - charge
    assert s_seller_end is not None and s_seller_end["available"] == provider_share
    assert book.pending_ledger_instructions(order_id="ord-t4-ok") == ()

    # 4. Refused hold: crash before record_hold_result, buyer tops up -> next pass still refused, no debit.
    book.place_order(
        order_id="ord-t4-ref",
        grade="pro",
        owner=ws_poor,
        batch_id="b-t4-ref",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=1_000,
        lifetime_seconds=3600,
    )
    rep_ref_crash = AuctionLedgerWorker(
        _FailOnceBookWrapper(book, fail_record_hold_once=True), ledger
    ).apply("ord-t4-ref")
    assert rep_ref_crash == DrainReport(hold=KindReport(failed=1))
    ord_ref_mid = book.get_order("ord-t4-ref")
    assert ord_ref_mid is not None and ord_ref_mid.state.status is OrderStatus.PENDING_NEW

    assert store.credit_workspace_once(ws_poor, 5_000, "topup-t4-ref") is True
    assert healthy.apply("ord-t4-ref") == DrainReport(
        hold=KindReport(refused=1),
        release=KindReport(applied=1),
    )
    ord_ref_end = book.get_order("ord-t4-ref")
    assert ord_ref_end is not None and ord_ref_end.state.status is OrderStatus.REJECTED
    s_poor_end = live_credit_summary(ws_poor, store=store)
    assert s_poor_end is not None and s_poor_end["available"] == 5_100
    assert store.list_credit_movements(ws_poor) == []
    env.assert_invariants()


def test_t5_unanswered_hold_stays_pending_and_next_pass_answers_it(
    env: LedgerEnv,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """T5: Store returns 'insufficient' (unanswered) once -> worker does NOT call
    record_hold_result, logs WARNING auction_ledger.hold_unanswered, counts hold
    failed, leaves row pending and order PENDING_NEW; next pass answers it."""
    store = InMemoryStore()
    ws = _make_store_workspaces(store, [("buyer", 5_000)])
    ws_buyer = ws["buyer"]

    book = env.book
    bid = book.book_id()
    book.add_grade("pro")
    book.place_order(
        order_id="ord-t5",
        grade="pro",
        owner=ws_buyer,
        batch_id="b-t5",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=1_000,
        lifetime_seconds=3600,
    )

    class InsufficientOnceStore:
        def __init__(self, inner: InMemoryStore) -> None:
            self._inner = inner
            self._unanswered_left = 1

        def debit_workspace_guarded(
            self,
            workspace_id: str,
            amount_microdollars: int,
            event_id: str,
            *,
            kind: str,
            remember_refusal: bool = False,
        ) -> str:
            if self._unanswered_left > 0:
                self._unanswered_left -= 1
                return "insufficient"
            return self._inner.debit_workspace_guarded(
                workspace_id,
                amount_microdollars,
                event_id,
                kind=kind,
                remember_refusal=remember_refusal,
            )

        def credit_workspace_once(
            self, workspace_id: str, amount_microdollars: int, event_id: str
        ) -> bool:
            return self._inner.credit_workspace_once(workspace_id, amount_microdollars, event_id)

    record_hold_calls = 0

    class SpyRecordHoldBook:
        def __init__(self, inner: AuctionBook) -> None:
            self._inner = inner

        def book_id(self) -> str:
            return self._inner.book_id()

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
            nonlocal record_hold_calls
            record_hold_calls += 1
            return self._inner.record_hold_result(order_id, refused=refused)

        def mark_ledger_instruction_applied(self, outbox_id: int) -> LedgerInstruction:
            return self._inner.mark_ledger_instruction_applied(outbox_id)

    unanswered_store = InsufficientOnceStore(store)
    worker = AuctionLedgerWorker(SpyRecordHoldBook(book), StoreAuctionLedger(unanswered_store))

    with caplog.at_level(logging.WARNING, logger=ledger_mod.__name__):
        rep1 = worker.drain()

    assert rep1 == DrainReport(hold=KindReport(failed=1))
    assert record_hold_calls == 0
    order_mid = book.get_order("ord-t5")
    assert order_mid is not None and order_mid.state.status is OrderStatus.PENDING_NEW
    assert [r.kind for r in book.pending_ledger_instructions(order_id="ord-t5")] == [
        OutboxKind.HOLD
    ]
    s_mid = live_credit_summary(ws_buyer, store=store)
    assert s_mid is not None and s_mid["available"] == 5_000
    assert store.list_credit_movements(ws_buyer) == []
    warn_msgs = [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING and "auction_ledger.hold_unanswered" in r.getMessage()
    ]
    assert len(warn_msgs) == 1
    assert "kind=hold" in warn_msgs[0]
    assert "order_id=ord-t5" in warn_msgs[0]
    assert f"workspace_id={ws_buyer}" in warn_msgs[0]
    assert "amount_microdollars=1000" in warn_msgs[0]
    assert f"event_id={hold_event_id(bid, 'ord-t5')}" in warn_msgs[0]

    # Next pass answers the hold with the same event id.
    rep2 = worker.drain()
    assert rep2 == DrainReport(hold=KindReport(applied=1))
    assert record_hold_calls == 1
    order_end = book.get_order("ord-t5")
    assert order_end is not None and order_end.state.status is OrderStatus.NEW
    assert book.pending_ledger_instructions(order_id="ord-t5") == ()
    s_end = live_credit_summary(ws_buyer, store=store)
    assert s_end is not None and s_end["available"] == 4_000
    env.assert_invariants()


# --- (n) K3: order_errors & disjoint counts; K4: event-id length bound -------


def test_k3_order_error_without_instruction_in_hand_not_charged_to_any_kind(
    env: LedgerEnv,
    caplog: pytest.LogCaptureFixture,
) -> None:
    book = env.book
    book.add_grade("pro")
    book.place_order(
        order_id="ord-k3-err",
        grade="pro",
        owner="ws-k3",
        batch_id="b-k3-err",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=500,
        lifetime_seconds=3600,
    )
    book.place_order(
        order_id="ord-k3-ok",
        grade="pro",
        owner="ws-k3",
        batch_id="b-k3-ok",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=500,
        lifetime_seconds=3600,
    )

    class FailOrderPendingReadBook:
        def __init__(self, inner: AuctionBook) -> None:
            self._inner = inner
            self._second_read_calls = 0

        def book_id(self) -> str:
            return self._inner.book_id()

        def pending_ledger_instructions(
            self, *, limit: int = 100, order_id: str | None = None, after_outbox_id: int = 0
        ) -> tuple[LedgerInstruction, ...]:
            if order_id == "ord-k3-err":
                raise RuntimeError("per-order pending read exploded")
            if order_id == "ord-k3-second-read":
                self._second_read_calls += 1
                if self._second_read_calls >= 2:
                    raise RuntimeError("second per-order pending read exploded")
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
            return self._inner.record_hold_result(order_id, refused=refused)

        def mark_ledger_instruction_applied(self, outbox_id: int) -> LedgerInstruction:
            return self._inner.mark_ledger_instruction_applied(outbox_id)

    fake = FakeLedger(balances={"ws-k3": 10_000})
    worker = AuctionLedgerWorker(FailOrderPendingReadBook(book), fake)

    # In drain(): ord-k3-err fails before any instruction is in hand -> order_errors=1,
    # NOT charged to hold/charge/release; ord-k3-ok still applies cleanly.
    rep_drain = worker.drain()
    assert rep_drain == DrainReport(hold=KindReport(applied=1), order_errors=1)
    assert rep_drain.hold.failed == 0
    assert rep_drain.charge.failed == 0
    assert rep_drain.release.failed == 0
    assert rep_drain.order_errors == 1
    assert rep_drain.failed == 1

    # In apply(): same — order_errors=1, failed=1, no kind charged.
    rep_apply = worker.apply("ord-k3-err")
    assert rep_apply == DrainReport(order_errors=1)
    assert rep_apply.hold.failed == 0
    assert rep_apply.charge.failed == 0
    assert rep_apply.release.failed == 0
    assert rep_apply.failed == 1

    # After applying a hold on iteration 1, a failure on the second pending read
    # must NOT inherit the stale current_instr from iteration 1.
    book.place_order(
        order_id="ord-k3-second-read",
        grade="pro",
        owner="ws-k3",
        batch_id="b-k3-second-read",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=500,
        lifetime_seconds=3600,
    )
    caplog.clear()
    with caplog.at_level(logging.ERROR, logger=ledger_mod.__name__):
        rep_second = worker.apply("ord-k3-second-read")
    assert rep_second == DrainReport(hold=KindReport(applied=1), order_errors=1)
    assert rep_second.hold.failed == 0
    assert rep_second.charge.failed == 0
    assert rep_second.release.failed == 0
    assert rep_second.order_errors == 1
    assert rep_second.failed == 1
    err_msgs = [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.ERROR and "auction_ledger.order_error" in r.getMessage()
    ]
    assert len(err_msgs) == 1
    assert "order_id=ord-k3-second-read" in err_msgs[0]
    assert "error_type=RuntimeError" in err_msgs[0]
    assert "kind=" not in err_msgs[0]


def test_k4_event_ids_fit_limit_at_order_id_bound() -> None:
    """Pure constant check: every event-id form fits within MAX_LEDGER_EVENT_ID_CHARS
    at MAX_ORDER_ID_BYTES and maximum generated grant_id length."""
    assert MAX_LEDGER_EVENT_ID_CHARS == 160
    assert MAX_ORDER_ID_BYTES == 128
    max_order_id = "o" * MAX_ORDER_ID_BYTES
    hold_id = hold_event_id(TEST_BOOK_ID, max_order_id)
    release_id = ledger_event_id(TEST_BOOK_ID, f"release:{max_order_id}")
    max_grant_id = f"grant-{MAX_ROUND_TOTAL:019d}-{MAX_ORDER_REQUESTS:07d}-{'f' * 32}"
    charge_id = ledger_event_id(TEST_BOOK_ID, f"charge:{max_grant_id}")

    assert len(hold_id) == 154
    assert len(release_id) == 157
    assert len(charge_id) == 94
    assert len(hold_id) <= MAX_LEDGER_EVENT_ID_CHARS
    assert len(release_id) <= MAX_LEDGER_EVENT_ID_CHARS
    assert len(charge_id) <= MAX_LEDGER_EVENT_ID_CHARS


def test_k4_oversized_event_id_refused_without_ledger_call(
    caplog: pytest.LogCaptureFixture,
) -> None:
    now = datetime.now(UTC)

    class SingleInstructionStubBook:
        def __init__(
            self,
            *,
            order_obj: Order,
            outbox_rows: tuple[LedgerInstruction, ...],
            grant_obj: Grant | None = None,
        ) -> None:
            self._order = order_obj
            self._outbox = outbox_rows
            self._grant = grant_obj
            self.applied_ids: set[int] = set()

        def book_id(self) -> str:
            return TEST_BOOK_ID

        def pending_ledger_instructions(
            self, *, limit: int = 100, order_id: str | None = None, after_outbox_id: int = 0
        ) -> tuple[LedgerInstruction, ...]:
            rows = [
                r
                for r in self._outbox
                if r.applied_at is None
                and r.outbox_id not in self.applied_ids
                and r.outbox_id > after_outbox_id
                and (order_id is None or r.order_id == order_id)
            ]
            return tuple(rows[:limit])

        def get_order(self, order_id: str) -> Order | None:
            return self._order

        def get_grant(self, grant_id: str) -> Grant | None:
            return self._grant

        def list_order_outbox(self, order_id: str) -> tuple[LedgerInstruction, ...]:
            return self._outbox

        def record_hold_result(self, order_id: str, *, refused: bool = False) -> Order:
            for r in self._outbox:
                if r.kind is OutboxKind.HOLD:
                    self.applied_ids.add(r.outbox_id)
            return self._order

        def mark_ledger_instruction_applied(self, outbox_id: int) -> LedgerInstruction:
            self.applied_ids.add(outbox_id)
            for r in self._outbox:
                if r.outbox_id == outbox_id:
                    return r
            raise AssertionError("missing outbox_id")

    def make_order(order_id: str, state: OrderState, *, charged: int = 0) -> Order:
        return Order(
            order_id=order_id,
            grade="pro",
            owner="ws-buyer",
            batch_id=f"b-{order_id}",
            api_key_hash="",
            state=state,
            limit_price=50_000_000,
            limit_bps=None,
            deadline=now,
            on_deadline=OnDeadline.SPOT,
            hold_microdollars=1_000,
            charged_microdollars=charged,
            sequence=1,
            created_at=now,
            updated_at=now,
        )

    # 1. Hold: the order's release id is the longer of the two (a prefix of 29 characters
    # against 26), so it sets the bound. An order whose release id is 160 characters is
    # held; with one more character the hold fails with event_id_too_long and no ledger
    # call, although the hold's own id (158 characters) would fit: a hold whose release
    # could never be applied would leave the buyer debited.
    release_prefix_len = len(f"{EVENT_ID_PREFIX}{TEST_BOOK_ID}:release:")  # 29
    ok_hold_oid = "h" * (MAX_LEDGER_EVENT_ID_CHARS - release_prefix_len)
    long_hold_oid = "h" * (MAX_LEDGER_EVENT_ID_CHARS - release_prefix_len + 1)
    assert len(ledger_event_id(TEST_BOOK_ID, f"release:{ok_hold_oid}")) == MAX_LEDGER_EVENT_ID_CHARS
    assert len(ledger_event_id(TEST_BOOK_ID, f"release:{long_hold_oid}")) == MAX_LEDGER_EVENT_ID_CHARS + 1
    assert len(hold_event_id(TEST_BOOK_ID, long_hold_oid)) == MAX_LEDGER_EVENT_ID_CHARS - 2

    fake = FakeLedger(balances={"ws-buyer": 10_000, "ws-seller": 0})
    ok_hold_row = LedgerInstruction(1, OutboxKind.HOLD, ok_hold_oid, None, 1_000, 0, 0, f"hold:{ok_hold_oid}", now, None, False)
    assert AuctionLedgerWorker(
        SingleInstructionStubBook(
            order_obj=make_order(ok_hold_oid, OrderState(OrderStatus.PENDING_NEW, 1, 1, 0, 0)),
            outbox_rows=(ok_hold_row,),
        ),
        fake,
    ).apply(ok_hold_oid) == DrainReport(hold=KindReport(applied=1))
    assert len(fake.calls) == 1

    fake.calls.clear()
    long_hold_row = LedgerInstruction(1, OutboxKind.HOLD, long_hold_oid, None, 1_000, 0, 0, f"hold:{long_hold_oid}", now, None, False)
    with caplog.at_level(logging.ERROR, logger=ledger_mod.__name__):
        rep_long_hold = AuctionLedgerWorker(
            SingleInstructionStubBook(
                order_obj=make_order(long_hold_oid, OrderState(OrderStatus.PENDING_NEW, 1, 1, 0, 0)),
                outbox_rows=(long_hold_row,),
            ),
            fake,
        ).apply(long_hold_oid)
    assert rep_long_hold == DrainReport(hold=KindReport(failed=1))
    assert fake.calls == []
    assert any(
        r.getMessage().endswith(" reason=event_id_too_long") for r in caplog.records
    )

    # 2. Charge: 160-char event_id is accepted; 161-char fails with event_id_too_long and no ledger call.
    caplog.clear()
    fake.calls.clear()
    charge_prefix_len = len(f"{EVENT_ID_PREFIX}{TEST_BOOK_ID}:charge:")  # 28
    ok_gid = "g" * (MAX_LEDGER_EVENT_ID_CHARS - charge_prefix_len)
    long_gid = "g" * (MAX_LEDGER_EVENT_ID_CHARS - charge_prefix_len + 1)
    assert len(ledger_event_id(TEST_BOOK_ID, f"charge:{ok_gid}")) == MAX_LEDGER_EVENT_ID_CHARS
    assert len(ledger_event_id(TEST_BOOK_ID, f"charge:{long_gid}")) == MAX_LEDGER_EVENT_ID_CHARS + 1
    charge_order = make_order("ord-long-ch", OrderState(OrderStatus.FILLED, 1, 0, 0, 1), charged=300)
    ok_charge_grant = Grant(
        grant_id=ok_gid,
        clear_id=1,
        grade="pro",
        order_id="ord-long-ch",
        buyer="ws-buyer",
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
    ok_charge_row = LedgerInstruction(
        2, OutboxKind.CHARGE, "ord-long-ch", ok_gid, 300, 270, 30, f"charge:{ok_gid}", now, None, False
    )
    assert AuctionLedgerWorker(
        SingleInstructionStubBook(
            order_obj=charge_order,
            outbox_rows=(ok_charge_row,),
            grant_obj=ok_charge_grant,
        ),
        fake,
    ).apply("ord-long-ch") == DrainReport(charge=KindReport(applied=1))
    assert len(fake.calls) == 1

    fake.calls.clear()
    charge_grant = replace(ok_charge_grant, grant_id=long_gid)
    long_charge_row = LedgerInstruction(
        2, OutboxKind.CHARGE, "ord-long-ch", long_gid, 300, 270, 30, f"charge:{long_gid}", now, None, False
    )
    with caplog.at_level(logging.ERROR, logger=ledger_mod.__name__):
        rep_long_ch = AuctionLedgerWorker(
            SingleInstructionStubBook(
                order_obj=charge_order,
                outbox_rows=(long_charge_row,),
                grant_obj=charge_grant,
            ),
            fake,
        ).apply("ord-long-ch")
    assert rep_long_ch == DrainReport(charge=KindReport(failed=1))
    assert fake.calls == []
    assert any(
        r.getMessage().endswith(" reason=event_id_too_long") for r in caplog.records
    )

    # 3. Release: 160-char event_id is accepted; 161-char fails with event_id_too_long and no ledger call.
    caplog.clear()
    fake.calls.clear()
    rel_prefix_len = len(f"{EVENT_ID_PREFIX}{TEST_BOOK_ID}:release:")  # 29
    ok_rel_oid = "r" * (MAX_LEDGER_EVENT_ID_CHARS - rel_prefix_len)
    long_rel_oid = "r" * (MAX_LEDGER_EVENT_ID_CHARS - rel_prefix_len + 1)
    assert len(ledger_event_id(TEST_BOOK_ID, f"release:{ok_rel_oid}")) == MAX_LEDGER_EVENT_ID_CHARS
    assert len(ledger_event_id(TEST_BOOK_ID, f"release:{long_rel_oid}")) == MAX_LEDGER_EVENT_ID_CHARS + 1
    ok_rel_order = make_order(ok_rel_oid, OrderState(OrderStatus.CANCELED, 1, 0, 0, 0), charged=0)
    ok_rel_outbox = (
        LedgerInstruction(1, OutboxKind.HOLD, ok_rel_oid, None, 1_000, 0, 0, f"hold:{ok_rel_oid}", now, now, False),
        LedgerInstruction(2, OutboxKind.RELEASE, ok_rel_oid, None, 1_000, 0, 0, f"release:{ok_rel_oid}", now, None, False),
    )
    assert AuctionLedgerWorker(
        SingleInstructionStubBook(order_obj=ok_rel_order, outbox_rows=ok_rel_outbox),
        fake,
    ).apply(ok_rel_oid) == DrainReport(release=KindReport(applied=1))
    assert len(fake.calls) == 1

    fake.calls.clear()
    rel_order = make_order(long_rel_oid, OrderState(OrderStatus.CANCELED, 1, 0, 0, 0), charged=0)
    rel_outbox = (
        LedgerInstruction(1, OutboxKind.HOLD, long_rel_oid, None, 1_000, 0, 0, f"hold:{long_rel_oid}", now, now, False),
        LedgerInstruction(2, OutboxKind.RELEASE, long_rel_oid, None, 1_000, 0, 0, f"release:{long_rel_oid}", now, None, False),
    )
    with caplog.at_level(logging.ERROR, logger=ledger_mod.__name__):
        rep_long_rel = AuctionLedgerWorker(
            SingleInstructionStubBook(order_obj=rel_order, outbox_rows=rel_outbox),
            fake,
        ).apply(long_rel_oid)
    assert rep_long_rel == DrainReport(release=KindReport(failed=1))
    assert fake.calls == []
    assert any(
        r.getMessage().endswith(" reason=event_id_too_long") for r in caplog.records
    )


# --- (o) K5: Validators table-driven pure tests, hold race, & new checks -----


def _pure_order(
    *,
    order_id: str = "ord-v",
    owner: Any = "ws-buyer",
    state: OrderState | None = None,
    hold_microdollars: Any = 1_000,
    charged_microdollars: Any = 0,
) -> Order:
    now = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
    return Order(
        order_id=order_id,
        grade="pro",
        owner=owner,
        batch_id=f"b-{order_id}",
        api_key_hash="",
        state=state or OrderState(OrderStatus.PENDING_NEW, 2, 2, 0, 0),
        limit_price=50_000_000,
        limit_bps=None,
        deadline=now,
        on_deadline=OnDeadline.SPOT,
        hold_microdollars=hold_microdollars,
        charged_microdollars=charged_microdollars,
        sequence=1,
        created_at=now,
        updated_at=now,
    )


def _pure_grant(
    *,
    grant_id: str = "g-v1",
    order_id: str = "ord-v",
    buyer: str = "ws-buyer",
    seller: Any = "ws-seller",
    status: GrantStatus = GrantStatus.SETTLED,
    charged_microdollars: Any = 300,
) -> Grant:
    now = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
    return Grant(
        grant_id=grant_id,
        clear_id=1,
        grade="pro",
        order_id=order_id,
        buyer=buyer,
        offer_id="off-1",
        seller=seller,
        quantity=1,
        price=30_000_000,
        status=status,
        claimed_by="gw-1",
        lease_expires_at=None,
        delivered_quantity=1,
        weighted_tokens=10_000,
        charged_microdollars=charged_microdollars,
        created_at=now,
        updated_at=now,
    )


def _pure_instr(
    outbox_id: int,
    kind: OutboxKind,
    *,
    order_id: str = "ord-v",
    grant_id: Any = None,
    amount_microdollars: Any = 1_000,
    provider_microdollars: Any = 0,
    fee_microdollars: Any = 0,
    idempotency_key: str | None = None,
    applied_at: datetime | None = None,
    refused: bool = False,
) -> LedgerInstruction:
    now = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
    if idempotency_key is None:
        if kind is OutboxKind.HOLD:
            idempotency_key = f"hold:{order_id}"
        elif kind is OutboxKind.CHARGE:
            idempotency_key = f"charge:{grant_id}"
        else:
            idempotency_key = f"release:{order_id}"
    return LedgerInstruction(
        outbox_id=outbox_id,
        kind=kind,
        order_id=order_id,
        grant_id=grant_id,
        amount_microdollars=amount_microdollars,
        provider_microdollars=provider_microdollars,
        fee_microdollars=fee_microdollars,
        idempotency_key=idempotency_key,
        created_at=now,
        applied_at=applied_at,
        refused=refused,
    )


def test_k5_validators_accept_valid_inputs() -> None:
    now = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)

    # Valid holds: PENDING_NEW (positive and zero) and CANCELED.
    h_row = _pure_instr(1, OutboxKind.HOLD, amount_microdollars=1_000)
    assert ledger_mod._validate_hold("ord-v", h_row, (h_row,), _pure_order()) is None
    h_zero = _pure_instr(1, OutboxKind.HOLD, amount_microdollars=0)
    assert ledger_mod._validate_hold("ord-v", h_zero, (h_zero,), _pure_order(hold_microdollars=0)) is None
    canceled_order = _pure_order(state=OrderState(OrderStatus.CANCELED, 2, 0, 0, 0))
    rel_row = _pure_instr(2, OutboxKind.RELEASE, amount_microdollars=1_000)
    assert ledger_mod._validate_hold("ord-v", h_row, (h_row, rel_row), canceled_order) is None

    # Valid charge + charge grant.
    ch_row = _pure_instr(
        2,
        OutboxKind.CHARGE,
        grant_id="g-v1",
        amount_microdollars=300,
        provider_microdollars=284,
        fee_microdollars=16,
    )
    ch_order = _pure_order(
        state=OrderState(OrderStatus.PARTIALLY_FILLED, 2, 1, 0, 1),
        charged_microdollars=300,
    )
    assert ledger_mod._validate_charge("ord-v", ch_row, (ch_row,), ch_order) is None
    assert ledger_mod._validate_charge_grant(ch_row, _pure_grant(), ch_order) is None
    # Minimum positive charge (1 microdollar) and an earlier already-applied row in pending.
    ch_one = _pure_instr(
        2,
        OutboxKind.CHARGE,
        grant_id="g-v1",
        amount_microdollars=1,
        provider_microdollars=1,
        fee_microdollars=0,
    )
    ch_one_order = _pure_order(
        state=OrderState(OrderStatus.PARTIALLY_FILLED, 2, 1, 0, 1),
        charged_microdollars=1,
    )
    assert ledger_mod._validate_charge("ord-v", ch_one, (ch_one,), ch_one_order) is None
    h_earlier_applied = _pure_instr(1, OutboxKind.HOLD, amount_microdollars=1_000, applied_at=now)
    assert (
        ledger_mod._validate_charge("ord-v", ch_row, (ch_row, h_earlier_applied), ch_order)
        is None
    )

    # Valid release (accepted hold with applied charge).
    h_applied = _pure_instr(1, OutboxKind.HOLD, amount_microdollars=1_000, applied_at=now)
    ch_applied = _pure_instr(
        2,
        OutboxKind.CHARGE,
        grant_id="g-v1",
        amount_microdollars=300,
        provider_microdollars=284,
        fee_microdollars=16,
        applied_at=now,
    )
    rel_700 = _pure_instr(3, OutboxKind.RELEASE, amount_microdollars=700)
    final_order = _pure_order(
        state=OrderState(OrderStatus.CANCELED, 2, 0, 0, 1),
        charged_microdollars=300,
    )
    hold_out, reason = ledger_mod._validate_release(
        "ord-v", rel_700, (h_applied, ch_applied, rel_700), final_order
    )
    assert hold_out == h_applied and reason is None

    # Valid release with a 1-microdollar applied charge (minimum positive charge amount).
    ch_one_applied = _pure_instr(
        2,
        OutboxKind.CHARGE,
        grant_id="g-v1",
        amount_microdollars=1,
        provider_microdollars=1,
        fee_microdollars=0,
        applied_at=now,
    )
    rel_999 = _pure_instr(3, OutboxKind.RELEASE, amount_microdollars=999)
    final_one_order = _pure_order(
        state=OrderState(OrderStatus.CANCELED, 2, 0, 0, 1),
        charged_microdollars=1,
    )
    hold_out_one, reason_one = ledger_mod._validate_release(
        "ord-v", rel_999, (h_applied, ch_one_applied, rel_999), final_one_order
    )
    assert hold_out_one == h_applied and reason_one is None

    # Valid release (refused hold, no charges).
    h_ref = _pure_instr(1, OutboxKind.HOLD, amount_microdollars=1_000, applied_at=now, refused=True)
    rel_full = _pure_instr(2, OutboxKind.RELEASE, amount_microdollars=1_000)
    rej_order = _pure_order(state=OrderState(OrderStatus.REJECTED, 2, 0, 0, 0), charged_microdollars=0)
    hold_out2, reason2 = ledger_mod._validate_release(
        "ord-v", rel_full, (h_ref, rel_full), rej_order
    )
    assert hold_out2 == h_ref and reason2 is None


@pytest.mark.parametrize(
    ("case_id", "make_args", "expected_reason"),
    [
        (
            "instruction_already_applied",
            lambda now: (
                "ord-v",
                _pure_instr(1, OutboxKind.HOLD, applied_at=now),
                (_pure_instr(1, OutboxKind.HOLD, applied_at=now),),
                _pure_order(),
            ),
            "instruction_already_applied",
        ),
        (
            "order_not_found",
            lambda _now: ("ord-v", _pure_instr(1, OutboxKind.HOLD), (_pure_instr(1, OutboxKind.HOLD),), None),
            "order_not_found",
        ),
        (
            "order_id_mismatch",
            lambda _now: (
                "ord-v",
                _pure_instr(1, OutboxKind.HOLD, order_id="ord-other"),
                (_pure_instr(1, OutboxKind.HOLD, order_id="ord-other"),),
                _pure_order(),
            ),
            "order_id_mismatch",
        ),
        (
            "order_id_mismatch_on_order",
            lambda _now: (
                "ord-v",
                _pure_instr(1, OutboxKind.HOLD),
                (_pure_instr(1, OutboxKind.HOLD),),
                _pure_order(order_id="ord-other"),
            ),
            "order_id_mismatch",
        ),
        (
            "order_missing_owner",
            lambda _now: (
                "ord-v",
                _pure_instr(1, OutboxKind.HOLD),
                (_pure_instr(1, OutboxKind.HOLD),),
                _pure_order(owner=""),
            ),
            "order_missing_owner",
        ),
        (
            "order_missing_owner_non_string",
            lambda _now: (
                "ord-v",
                _pure_instr(1, OutboxKind.HOLD),
                (_pure_instr(1, OutboxKind.HOLD),),
                _pure_order(owner=123),
            ),
            "order_missing_owner",
        ),
        (
            "idempotency_key_mismatch",
            lambda _now: (
                "ord-v",
                _pure_instr(1, OutboxKind.HOLD, idempotency_key="wrong:ord-v"),
                (_pure_instr(1, OutboxKind.HOLD, idempotency_key="wrong:ord-v"),),
                _pure_order(),
            ),
            "idempotency_key_mismatch",
        ),
        (
            "non_integer_amount",
            lambda _now: (
                "ord-v",
                _pure_instr(1, OutboxKind.HOLD, amount_microdollars=1.5),
                (_pure_instr(1, OutboxKind.HOLD, amount_microdollars=1.5),),
                _pure_order(),
            ),
            "non_integer_amount",
        ),
        (
            "non_integer_order_hold",
            lambda _now: (
                "ord-v",
                _pure_instr(1, OutboxKind.HOLD),
                (_pure_instr(1, OutboxKind.HOLD),),
                _pure_order(hold_microdollars=1000.0),
            ),
            "non_integer_amount",
        ),
        (
            "negative_amount",
            lambda _now: (
                "ord-v",
                _pure_instr(1, OutboxKind.HOLD, amount_microdollars=-1),
                (_pure_instr(1, OutboxKind.HOLD, amount_microdollars=-1),),
                _pure_order(),
            ),
            "negative_amount",
        ),
        (
            "negative_amount_on_order",
            lambda _now: (
                "ord-v",
                _pure_instr(1, OutboxKind.HOLD, amount_microdollars=1_000),
                (_pure_instr(1, OutboxKind.HOLD, amount_microdollars=1_000),),
                _pure_order(hold_microdollars=-1),
            ),
            "negative_amount",
        ),
        (
            "unexpected_hold_row_count",
            lambda _now: ("ord-v", _pure_instr(1, OutboxKind.HOLD), (), _pure_order()),
            "unexpected_hold_row_count",
        ),
        (
            "unexpected_hold_row_id_mismatch",
            lambda _now: (
                "ord-v",
                _pure_instr(1, OutboxKind.HOLD),
                (_pure_instr(2, OutboxKind.HOLD),),
                _pure_order(),
            ),
            "unexpected_hold_row_count",
        ),
        (
            "instruction_precedes_hold",
            lambda _now: (
                "ord-v",
                _pure_instr(2, OutboxKind.HOLD),
                (_pure_instr(1, OutboxKind.RELEASE), _pure_instr(2, OutboxKind.HOLD)),
                _pure_order(),
            ),
            "instruction_precedes_hold",
        ),
        (
            "hold_order_status",
            lambda _now: (
                "ord-v",
                _pure_instr(1, OutboxKind.HOLD),
                (_pure_instr(1, OutboxKind.HOLD),),
                _pure_order(state=OrderState(OrderStatus.NEW, 2, 2, 0, 0)),
            ),
            "hold_order_status:status=new",
        ),
        (
            "hold_amount_mismatch",
            lambda _now: (
                "ord-v",
                _pure_instr(1, OutboxKind.HOLD, amount_microdollars=999),
                (_pure_instr(1, OutboxKind.HOLD, amount_microdollars=999),),
                _pure_order(hold_microdollars=1_000),
            ),
            "hold_amount_mismatch:outbox=999:order=1000",
        ),
    ],
    ids=lambda x: x if isinstance(x, str) else "",
)
def test_k5_validate_hold_every_refusal_reason(
    case_id: str,
    make_args: Callable[[datetime], tuple[str, LedgerInstruction, tuple[LedgerInstruction, ...], Order | None]],
    expected_reason: str,
) -> None:
    _ = case_id
    now = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
    assert ledger_mod._validate_hold(*make_args(now)) == expected_reason


@pytest.mark.parametrize(
    ("case_id", "make_args", "expected_reason"),
    [
        (
            "instruction_already_applied",
            lambda now: (
                "ord-v",
                _pure_instr(2, OutboxKind.CHARGE, grant_id="g-v1", amount_microdollars=300, provider_microdollars=284, fee_microdollars=16, applied_at=now),
                (_pure_instr(2, OutboxKind.CHARGE, grant_id="g-v1", amount_microdollars=300, provider_microdollars=284, fee_microdollars=16, applied_at=now),),
                _pure_order(state=OrderState(OrderStatus.PARTIALLY_FILLED, 2, 1, 0, 1), charged_microdollars=300),
            ),
            "instruction_already_applied",
        ),
        (
            "order_not_found",
            lambda _now: (
                "ord-v",
                _pure_instr(2, OutboxKind.CHARGE, grant_id="g-v1", amount_microdollars=300, provider_microdollars=284, fee_microdollars=16),
                (_pure_instr(2, OutboxKind.CHARGE, grant_id="g-v1", amount_microdollars=300, provider_microdollars=284, fee_microdollars=16),),
                None,
            ),
            "order_not_found",
        ),
        (
            "order_id_mismatch",
            lambda _now: (
                "ord-v",
                _pure_instr(2, OutboxKind.CHARGE, order_id="ord-other", grant_id="g-v1", amount_microdollars=300, provider_microdollars=284, fee_microdollars=16),
                (_pure_instr(2, OutboxKind.CHARGE, order_id="ord-other", grant_id="g-v1", amount_microdollars=300, provider_microdollars=284, fee_microdollars=16),),
                _pure_order(state=OrderState(OrderStatus.PARTIALLY_FILLED, 2, 1, 0, 1), charged_microdollars=300),
            ),
            "order_id_mismatch",
        ),
        (
            "order_id_mismatch_on_order",
            lambda _now: (
                "ord-v",
                _pure_instr(2, OutboxKind.CHARGE, grant_id="g-v1", amount_microdollars=300, provider_microdollars=284, fee_microdollars=16),
                (_pure_instr(2, OutboxKind.CHARGE, grant_id="g-v1", amount_microdollars=300, provider_microdollars=284, fee_microdollars=16),),
                _pure_order(order_id="ord-other", state=OrderState(OrderStatus.PARTIALLY_FILLED, 2, 1, 0, 1), charged_microdollars=300),
            ),
            "order_id_mismatch",
        ),
        (
            "order_missing_owner",
            lambda _now: (
                "ord-v",
                _pure_instr(2, OutboxKind.CHARGE, grant_id="g-v1", amount_microdollars=300, provider_microdollars=284, fee_microdollars=16),
                (_pure_instr(2, OutboxKind.CHARGE, grant_id="g-v1", amount_microdollars=300, provider_microdollars=284, fee_microdollars=16),),
                _pure_order(owner="", state=OrderState(OrderStatus.PARTIALLY_FILLED, 2, 1, 0, 1), charged_microdollars=300),
            ),
            "order_missing_owner",
        ),
        (
            "order_missing_owner_non_string",
            lambda _now: (
                "ord-v",
                _pure_instr(2, OutboxKind.CHARGE, grant_id="g-v1", amount_microdollars=300, provider_microdollars=284, fee_microdollars=16),
                (_pure_instr(2, OutboxKind.CHARGE, grant_id="g-v1", amount_microdollars=300, provider_microdollars=284, fee_microdollars=16),),
                _pure_order(owner=123, state=OrderState(OrderStatus.PARTIALLY_FILLED, 2, 1, 0, 1), charged_microdollars=300),
            ),
            "order_missing_owner",
        ),
        (
            "charge_not_first_pending",
            lambda _now: (
                "ord-v",
                _pure_instr(2, OutboxKind.CHARGE, grant_id="g-v1", amount_microdollars=300, provider_microdollars=284, fee_microdollars=16),
                (
                    _pure_instr(2, OutboxKind.CHARGE, grant_id="g-v1", amount_microdollars=300, provider_microdollars=284, fee_microdollars=16),
                    _pure_instr(1, OutboxKind.HOLD),
                ),
                _pure_order(state=OrderState(OrderStatus.PARTIALLY_FILLED, 2, 1, 0, 1), charged_microdollars=300),
            ),
            "charge_not_first_pending",
        ),
        (
            "charge_not_first_pending_empty",
            lambda _now: (
                "ord-v",
                _pure_instr(2, OutboxKind.CHARGE, grant_id="g-v1", amount_microdollars=300, provider_microdollars=284, fee_microdollars=16),
                (),
                _pure_order(state=OrderState(OrderStatus.PARTIALLY_FILLED, 2, 1, 0, 1), charged_microdollars=300),
            ),
            "charge_not_first_pending",
        ),
        (
            "charge_not_first_pending_head_mismatch",
            lambda _now: (
                "ord-v",
                _pure_instr(2, OutboxKind.CHARGE, grant_id="g-v1", amount_microdollars=300, provider_microdollars=284, fee_microdollars=16),
                (_pure_instr(3, OutboxKind.RELEASE),),
                _pure_order(state=OrderState(OrderStatus.PARTIALLY_FILLED, 2, 1, 0, 1), charged_microdollars=300),
            ),
            "charge_not_first_pending",
        ),
        (
            "charge_order_status_unfunded",
            lambda _now: (
                "ord-v",
                _pure_instr(2, OutboxKind.CHARGE, grant_id="g-v1", amount_microdollars=300, provider_microdollars=284, fee_microdollars=16),
                (_pure_instr(2, OutboxKind.CHARGE, grant_id="g-v1", amount_microdollars=300, provider_microdollars=284, fee_microdollars=16),),
                _pure_order(state=OrderState(OrderStatus.REJECTED, 2, 0, 0, 0), charged_microdollars=300),
            ),
            "charge_order_status_unfunded:status=rejected",
        ),
        (
            "charge_missing_grant_id",
            lambda _now: (
                "ord-v",
                _pure_instr(2, OutboxKind.CHARGE, grant_id=None, amount_microdollars=300, provider_microdollars=284, fee_microdollars=16, idempotency_key="charge:g-v1"),
                (_pure_instr(2, OutboxKind.CHARGE, grant_id=None, amount_microdollars=300, provider_microdollars=284, fee_microdollars=16, idempotency_key="charge:g-v1"),),
                _pure_order(state=OrderState(OrderStatus.PARTIALLY_FILLED, 2, 1, 0, 1), charged_microdollars=300),
            ),
            "charge_missing_grant_id",
        ),
        (
            "charge_missing_grant_id_empty",
            lambda _now: (
                "ord-v",
                _pure_instr(2, OutboxKind.CHARGE, grant_id="", amount_microdollars=300, provider_microdollars=284, fee_microdollars=16, idempotency_key="charge:"),
                (_pure_instr(2, OutboxKind.CHARGE, grant_id="", amount_microdollars=300, provider_microdollars=284, fee_microdollars=16, idempotency_key="charge:"),),
                _pure_order(state=OrderState(OrderStatus.PARTIALLY_FILLED, 2, 1, 0, 1), charged_microdollars=300),
            ),
            "charge_missing_grant_id",
        ),
        (
            "charge_missing_grant_id_non_string",
            lambda _now: (
                "ord-v",
                _pure_instr(2, OutboxKind.CHARGE, grant_id=123, amount_microdollars=300, provider_microdollars=284, fee_microdollars=16, idempotency_key="charge:123"),
                (_pure_instr(2, OutboxKind.CHARGE, grant_id=123, amount_microdollars=300, provider_microdollars=284, fee_microdollars=16, idempotency_key="charge:123"),),
                _pure_order(state=OrderState(OrderStatus.PARTIALLY_FILLED, 2, 1, 0, 1), charged_microdollars=300),
            ),
            "charge_missing_grant_id",
        ),
        (
            "idempotency_key_mismatch",
            lambda _now: (
                "ord-v",
                _pure_instr(2, OutboxKind.CHARGE, grant_id="g-v1", amount_microdollars=300, provider_microdollars=284, fee_microdollars=16, idempotency_key="charge:other"),
                (_pure_instr(2, OutboxKind.CHARGE, grant_id="g-v1", amount_microdollars=300, provider_microdollars=284, fee_microdollars=16, idempotency_key="charge:other"),),
                _pure_order(state=OrderState(OrderStatus.PARTIALLY_FILLED, 2, 1, 0, 1), charged_microdollars=300),
            ),
            "idempotency_key_mismatch",
        ),
        (
            "non_integer_amount",
            lambda _now: (
                "ord-v",
                _pure_instr(2, OutboxKind.CHARGE, grant_id="g-v1", amount_microdollars=300.0, provider_microdollars=284, fee_microdollars=16),
                (_pure_instr(2, OutboxKind.CHARGE, grant_id="g-v1", amount_microdollars=300.0, provider_microdollars=284, fee_microdollars=16),),
                _pure_order(state=OrderState(OrderStatus.PARTIALLY_FILLED, 2, 1, 0, 1), charged_microdollars=300),
            ),
            "non_integer_amount",
        ),
        (
            "non_integer_provider",
            lambda _now: (
                "ord-v",
                _pure_instr(2, OutboxKind.CHARGE, grant_id="g-v1", amount_microdollars=300, provider_microdollars=284.0, fee_microdollars=16),
                (_pure_instr(2, OutboxKind.CHARGE, grant_id="g-v1", amount_microdollars=300, provider_microdollars=284.0, fee_microdollars=16),),
                _pure_order(state=OrderState(OrderStatus.PARTIALLY_FILLED, 2, 1, 0, 1), charged_microdollars=300),
            ),
            "non_integer_amount",
        ),
        (
            "non_integer_fee",
            lambda _now: (
                "ord-v",
                _pure_instr(2, OutboxKind.CHARGE, grant_id="g-v1", amount_microdollars=300, provider_microdollars=284, fee_microdollars=16.0),
                (_pure_instr(2, OutboxKind.CHARGE, grant_id="g-v1", amount_microdollars=300, provider_microdollars=284, fee_microdollars=16.0),),
                _pure_order(state=OrderState(OrderStatus.PARTIALLY_FILLED, 2, 1, 0, 1), charged_microdollars=300),
            ),
            "non_integer_amount",
        ),
        (
            "non_integer_order_charged",
            lambda _now: (
                "ord-v",
                _pure_instr(2, OutboxKind.CHARGE, grant_id="g-v1", amount_microdollars=300, provider_microdollars=284, fee_microdollars=16),
                (_pure_instr(2, OutboxKind.CHARGE, grant_id="g-v1", amount_microdollars=300, provider_microdollars=284, fee_microdollars=16),),
                _pure_order(state=OrderState(OrderStatus.PARTIALLY_FILLED, 2, 1, 0, 1), charged_microdollars=300.0),
            ),
            "non_integer_amount",
        ),
        (
            "invalid_charge_split",
            lambda _now: (
                "ord-v",
                _pure_instr(2, OutboxKind.CHARGE, grant_id="g-v1", amount_microdollars=300, provider_microdollars=200, fee_microdollars=50),
                (_pure_instr(2, OutboxKind.CHARGE, grant_id="g-v1", amount_microdollars=300, provider_microdollars=200, fee_microdollars=50),),
                _pure_order(state=OrderState(OrderStatus.PARTIALLY_FILLED, 2, 1, 0, 1), charged_microdollars=300),
            ),
            "invalid_charge_split",
        ),
        (
            "invalid_charge_split_zero_amount",
            lambda _now: (
                "ord-v",
                _pure_instr(2, OutboxKind.CHARGE, grant_id="g-v1", amount_microdollars=0, provider_microdollars=0, fee_microdollars=0),
                (_pure_instr(2, OutboxKind.CHARGE, grant_id="g-v1", amount_microdollars=0, provider_microdollars=0, fee_microdollars=0),),
                _pure_order(state=OrderState(OrderStatus.PARTIALLY_FILLED, 2, 1, 0, 1), charged_microdollars=300),
            ),
            "invalid_charge_split",
        ),
        (
            "invalid_charge_split_negative_provider",
            lambda _now: (
                "ord-v",
                _pure_instr(2, OutboxKind.CHARGE, grant_id="g-v1", amount_microdollars=300, provider_microdollars=-100, fee_microdollars=400),
                (_pure_instr(2, OutboxKind.CHARGE, grant_id="g-v1", amount_microdollars=300, provider_microdollars=-100, fee_microdollars=400),),
                _pure_order(state=OrderState(OrderStatus.PARTIALLY_FILLED, 2, 1, 0, 1), charged_microdollars=300),
            ),
            "invalid_charge_split",
        ),
        (
            "invalid_charge_split_negative_provider_minus_one",
            lambda _now: (
                "ord-v",
                _pure_instr(2, OutboxKind.CHARGE, grant_id="g-v1", amount_microdollars=300, provider_microdollars=-1, fee_microdollars=301),
                (_pure_instr(2, OutboxKind.CHARGE, grant_id="g-v1", amount_microdollars=300, provider_microdollars=-1, fee_microdollars=301),),
                _pure_order(state=OrderState(OrderStatus.PARTIALLY_FILLED, 2, 1, 0, 1), charged_microdollars=300),
            ),
            "invalid_charge_split",
        ),
        (
            "invalid_charge_split_negative_fee",
            lambda _now: (
                "ord-v",
                _pure_instr(2, OutboxKind.CHARGE, grant_id="g-v1", amount_microdollars=300, provider_microdollars=400, fee_microdollars=-100),
                (_pure_instr(2, OutboxKind.CHARGE, grant_id="g-v1", amount_microdollars=300, provider_microdollars=400, fee_microdollars=-100),),
                _pure_order(state=OrderState(OrderStatus.PARTIALLY_FILLED, 2, 1, 0, 1), charged_microdollars=300),
            ),
            "invalid_charge_split",
        ),
        (
            "invalid_charge_split_negative_fee_minus_one",
            lambda _now: (
                "ord-v",
                _pure_instr(2, OutboxKind.CHARGE, grant_id="g-v1", amount_microdollars=300, provider_microdollars=301, fee_microdollars=-1),
                (_pure_instr(2, OutboxKind.CHARGE, grant_id="g-v1", amount_microdollars=300, provider_microdollars=301, fee_microdollars=-1),),
                _pure_order(state=OrderState(OrderStatus.PARTIALLY_FILLED, 2, 1, 0, 1), charged_microdollars=300),
            ),
            "invalid_charge_split",
        ),
        (
            "charge_exceeds_order_charged",
            lambda _now: (
                "ord-v",
                _pure_instr(2, OutboxKind.CHARGE, grant_id="g-v1", amount_microdollars=300, provider_microdollars=284, fee_microdollars=16),
                (_pure_instr(2, OutboxKind.CHARGE, grant_id="g-v1", amount_microdollars=300, provider_microdollars=284, fee_microdollars=16),),
                _pure_order(state=OrderState(OrderStatus.PARTIALLY_FILLED, 2, 1, 0, 1), charged_microdollars=200),
            ),
            "charge_exceeds_order_charged:charge=300:order_charged=200",
        ),
    ],
    ids=lambda x: x if isinstance(x, str) else "",
)
def test_k5_validate_charge_every_refusal_reason(
    case_id: str,
    make_args: Callable[[datetime], tuple[str, LedgerInstruction, tuple[LedgerInstruction, ...], Order | None]],
    expected_reason: str,
) -> None:
    _ = case_id
    now = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
    assert ledger_mod._validate_charge(*make_args(now)) == expected_reason


@pytest.mark.parametrize(
    ("case_id", "grant_obj", "expected_reason"),
    [
        ("grant_not_found", None, "grant_not_found"),
        ("grant_id_mismatch", _pure_grant(grant_id="g-wrong"), "grant_id_mismatch"),
        ("grant_order_id_mismatch", _pure_grant(order_id="ord-other"), "grant_order_id_mismatch"),
        ("grant_not_settled", _pure_grant(status=GrantStatus.CLAIMED), "grant_not_settled:status=claimed"),
        ("grant_buyer_mismatch", _pure_grant(buyer="ws-other-buyer"), "grant_buyer_mismatch"),
        ("grant_charge_mismatch", _pure_grant(charged_microdollars=301), "grant_charge_mismatch:grant=301:outbox=300"),
        # Equal in value to the instruction's amount but not a whole number.
        (
            "grant_charge_not_whole",
            _pure_grant(charged_microdollars=300.0),
            "grant_charge_mismatch:grant=300.0:outbox=300",
        ),
        ("grant_missing_seller", _pure_grant(seller=""), "grant_missing_seller"),
        ("grant_missing_seller_non_string", _pure_grant(seller=123), "grant_missing_seller"),
    ],
    ids=lambda x: x if isinstance(x, str) else "",
)
def test_k5_validate_charge_grant_every_refusal_reason(
    case_id: str,
    grant_obj: Grant | None,
    expected_reason: str,
) -> None:
    _ = case_id
    ch_row = _pure_instr(
        2, OutboxKind.CHARGE, grant_id="g-v1", amount_microdollars=300, provider_microdollars=284, fee_microdollars=16
    )
    order = _pure_order(state=OrderState(OrderStatus.PARTIALLY_FILLED, 2, 1, 0, 1), charged_microdollars=300)
    assert ledger_mod._validate_charge_grant(ch_row, grant_obj, order) == expected_reason


@pytest.mark.parametrize(
    ("case_id", "make_args", "expected_reason"),
    [
        (
            "instruction_already_applied",
            lambda now: (
                "ord-v",
                _pure_instr(2, OutboxKind.RELEASE, applied_at=now),
                (_pure_instr(1, OutboxKind.HOLD, applied_at=now), _pure_instr(2, OutboxKind.RELEASE, applied_at=now)),
                _pure_order(state=OrderState(OrderStatus.CANCELED, 2, 0, 0, 0)),
            ),
            "instruction_already_applied",
        ),
        (
            "order_not_found",
            lambda now: (
                "ord-v",
                _pure_instr(2, OutboxKind.RELEASE),
                (_pure_instr(1, OutboxKind.HOLD, applied_at=now), _pure_instr(2, OutboxKind.RELEASE)),
                None,
            ),
            "order_not_found",
        ),
        (
            "order_id_mismatch",
            lambda now: (
                "ord-v",
                _pure_instr(2, OutboxKind.RELEASE, order_id="ord-other"),
                (_pure_instr(1, OutboxKind.HOLD, applied_at=now), _pure_instr(2, OutboxKind.RELEASE, order_id="ord-other")),
                _pure_order(state=OrderState(OrderStatus.CANCELED, 2, 0, 0, 0)),
            ),
            "order_id_mismatch",
        ),
        (
            "order_id_mismatch_on_order",
            lambda now: (
                "ord-v",
                _pure_instr(2, OutboxKind.RELEASE),
                (_pure_instr(1, OutboxKind.HOLD, applied_at=now), _pure_instr(2, OutboxKind.RELEASE)),
                _pure_order(order_id="ord-other", state=OrderState(OrderStatus.CANCELED, 2, 0, 0, 0)),
            ),
            "order_id_mismatch",
        ),
        (
            "order_missing_owner",
            lambda now: (
                "ord-v",
                _pure_instr(2, OutboxKind.RELEASE),
                (_pure_instr(1, OutboxKind.HOLD, applied_at=now), _pure_instr(2, OutboxKind.RELEASE)),
                _pure_order(owner="", state=OrderState(OrderStatus.CANCELED, 2, 0, 0, 0)),
            ),
            "order_missing_owner",
        ),
        (
            "order_missing_owner_non_string",
            lambda now: (
                "ord-v",
                _pure_instr(2, OutboxKind.RELEASE),
                (_pure_instr(1, OutboxKind.HOLD, applied_at=now), _pure_instr(2, OutboxKind.RELEASE)),
                _pure_order(owner=123, state=OrderState(OrderStatus.CANCELED, 2, 0, 0, 0)),
            ),
            "order_missing_owner",
        ),
        (
            "idempotency_key_mismatch",
            lambda now: (
                "ord-v",
                _pure_instr(2, OutboxKind.RELEASE, idempotency_key="wrong:ord-v"),
                (_pure_instr(1, OutboxKind.HOLD, applied_at=now), _pure_instr(2, OutboxKind.RELEASE, idempotency_key="wrong:ord-v")),
                _pure_order(state=OrderState(OrderStatus.CANCELED, 2, 0, 0, 0)),
            ),
            "idempotency_key_mismatch",
        ),
        (
            "earlier_instruction_pending",
            lambda _now: (
                "ord-v",
                _pure_instr(2, OutboxKind.RELEASE),
                (_pure_instr(1, OutboxKind.HOLD, applied_at=None), _pure_instr(2, OutboxKind.RELEASE)),
                _pure_order(state=OrderState(OrderStatus.CANCELED, 2, 0, 0, 0)),
            ),
            "earlier_instruction_pending",
        ),
        (
            "missing_or_duplicate_hold",
            lambda _now: (
                "ord-v",
                _pure_instr(2, OutboxKind.RELEASE),
                (_pure_instr(2, OutboxKind.RELEASE),),
                _pure_order(state=OrderState(OrderStatus.CANCELED, 2, 0, 0, 0)),
            ),
            "missing_or_duplicate_hold",
        ),
        (
            "two_holds",
            lambda now: (
                "ord-v",
                _pure_instr(3, OutboxKind.RELEASE),
                (
                    _pure_instr(1, OutboxKind.HOLD, applied_at=now),
                    _pure_instr(2, OutboxKind.HOLD, applied_at=now),
                    _pure_instr(3, OutboxKind.RELEASE),
                ),
                _pure_order(state=OrderState(OrderStatus.CANCELED, 2, 0, 0, 0)),
            ),
            "missing_or_duplicate_hold",
        ),
        (
            "no_release_row",
            lambda now: (
                "ord-v",
                _pure_instr(2, OutboxKind.RELEASE),
                (_pure_instr(1, OutboxKind.HOLD, applied_at=now),),
                _pure_order(state=OrderState(OrderStatus.CANCELED, 2, 0, 0, 0)),
            ),
            "unexpected_release_row_count",
        ),
        (
            "hold_not_applied",
            lambda now: (
                "ord-v",
                _pure_instr(1, OutboxKind.RELEASE),
                (_pure_instr(1, OutboxKind.RELEASE), _pure_instr(2, OutboxKind.HOLD, applied_at=now)),
                _pure_order(state=OrderState(OrderStatus.CANCELED, 2, 0, 0, 0)),
            ),
            "hold_not_applied",
        ),
        (
            "hold_not_applied_same_outbox_id",
            lambda now: (
                "ord-v",
                _pure_instr(1, OutboxKind.RELEASE),
                (_pure_instr(1, OutboxKind.HOLD, applied_at=now), _pure_instr(1, OutboxKind.RELEASE)),
                _pure_order(state=OrderState(OrderStatus.CANCELED, 2, 0, 0, 0)),
            ),
            "hold_not_applied",
        ),
        (
            "unexpected_release_row_count",
            lambda now: (
                "ord-v",
                _pure_instr(2, OutboxKind.RELEASE),
                (
                    _pure_instr(1, OutboxKind.HOLD, applied_at=now),
                    _pure_instr(2, OutboxKind.RELEASE),
                    _pure_instr(3, OutboxKind.RELEASE),
                ),
                _pure_order(state=OrderState(OrderStatus.CANCELED, 2, 0, 0, 0)),
            ),
            "unexpected_release_row_count",
        ),
        (
            "unexpected_release_row_id_mismatch",
            lambda now: (
                "ord-v",
                _pure_instr(2, OutboxKind.RELEASE),
                (
                    _pure_instr(1, OutboxKind.HOLD, applied_at=now),
                    _pure_instr(3, OutboxKind.RELEASE),
                ),
                _pure_order(state=OrderState(OrderStatus.CANCELED, 2, 0, 0, 0)),
            ),
            "unexpected_release_row_count",
        ),
        (
            "charge_after_or_unapplied_before_release",
            lambda now: (
                "ord-v",
                _pure_instr(2, OutboxKind.RELEASE, amount_microdollars=700),
                (
                    _pure_instr(1, OutboxKind.HOLD, applied_at=now),
                    _pure_instr(2, OutboxKind.RELEASE, amount_microdollars=700),
                    _pure_instr(3, OutboxKind.CHARGE, grant_id="g-v1", amount_microdollars=300, provider_microdollars=284, fee_microdollars=16, applied_at=now),
                ),
                _pure_order(state=OrderState(OrderStatus.CANCELED, 2, 0, 0, 1), charged_microdollars=300),
            ),
            "charge_after_or_unapplied_before_release",
        ),
        (
            "charge_unapplied_same_outbox_id_as_release",
            lambda now: (
                "ord-v",
                _pure_instr(2, OutboxKind.RELEASE, amount_microdollars=700),
                (
                    _pure_instr(1, OutboxKind.HOLD, applied_at=now),
                    _pure_instr(2, OutboxKind.CHARGE, grant_id="g-v1", amount_microdollars=300, provider_microdollars=284, fee_microdollars=16, applied_at=None),
                    _pure_instr(2, OutboxKind.RELEASE, amount_microdollars=700),
                ),
                _pure_order(state=OrderState(OrderStatus.CANCELED, 2, 0, 0, 1), charged_microdollars=300),
            ),
            "charge_after_or_unapplied_before_release",
        ),
        (
            # Outbox ids are unique, so the book cannot produce this. The validator
            # still requires every charge to be strictly earlier than the release,
            # as it does for the hold, so an applied charge with the release's own
            # id is refused.
            "charge_applied_same_outbox_id_as_release",
            lambda now: (
                "ord-v",
                _pure_instr(2, OutboxKind.RELEASE, amount_microdollars=700),
                (
                    _pure_instr(1, OutboxKind.HOLD, applied_at=now),
                    _pure_instr(2, OutboxKind.CHARGE, grant_id="g-v1", amount_microdollars=300, provider_microdollars=284, fee_microdollars=16, applied_at=now),
                    _pure_instr(2, OutboxKind.RELEASE, amount_microdollars=700),
                ),
                _pure_order(state=OrderState(OrderStatus.CANCELED, 2, 0, 0, 1), charged_microdollars=300),
            ),
            "charge_after_or_unapplied_before_release",
        ),
        (
            "charges_present_on_refused_hold",
            lambda now: (
                "ord-v",
                _pure_instr(3, OutboxKind.RELEASE, amount_microdollars=700),
                (
                    _pure_instr(1, OutboxKind.HOLD, applied_at=now, refused=True),
                    _pure_instr(2, OutboxKind.CHARGE, grant_id="g-v1", amount_microdollars=300, provider_microdollars=284, fee_microdollars=16, applied_at=now),
                    _pure_instr(3, OutboxKind.RELEASE, amount_microdollars=700),
                ),
                _pure_order(state=OrderState(OrderStatus.CANCELED, 2, 0, 0, 1), charged_microdollars=300),
            ),
            "charges_present_on_refused_hold",
        ),
        (
            "non_integer_amount",
            lambda now: (
                "ord-v",
                _pure_instr(2, OutboxKind.RELEASE, amount_microdollars=1000.0),
                (_pure_instr(1, OutboxKind.HOLD, applied_at=now), _pure_instr(2, OutboxKind.RELEASE, amount_microdollars=1000.0)),
                _pure_order(state=OrderState(OrderStatus.CANCELED, 2, 0, 0, 0)),
            ),
            "non_integer_amount",
        ),
        (
            "non_integer_hold_row",
            lambda now: (
                "ord-v",
                _pure_instr(2, OutboxKind.RELEASE),
                (_pure_instr(1, OutboxKind.HOLD, applied_at=now, amount_microdollars=1000.0), _pure_instr(2, OutboxKind.RELEASE)),
                _pure_order(state=OrderState(OrderStatus.CANCELED, 2, 0, 0, 0)),
            ),
            "non_integer_amount",
        ),
        (
            "non_integer_order_hold",
            lambda now: (
                "ord-v",
                _pure_instr(2, OutboxKind.RELEASE),
                (_pure_instr(1, OutboxKind.HOLD, applied_at=now), _pure_instr(2, OutboxKind.RELEASE)),
                _pure_order(state=OrderState(OrderStatus.CANCELED, 2, 0, 0, 0), hold_microdollars=1000.0),
            ),
            "non_integer_amount",
        ),
        (
            "non_integer_order_charged",
            lambda now: (
                "ord-v",
                _pure_instr(2, OutboxKind.RELEASE),
                (_pure_instr(1, OutboxKind.HOLD, applied_at=now), _pure_instr(2, OutboxKind.RELEASE)),
                _pure_order(state=OrderState(OrderStatus.CANCELED, 2, 0, 0, 0), charged_microdollars=0.0),
            ),
            "non_integer_amount",
        ),
        (
            "invalid_charge_amount",
            lambda now: (
                "ord-v",
                _pure_instr(3, OutboxKind.RELEASE, amount_microdollars=1_000),
                (
                    _pure_instr(1, OutboxKind.HOLD, applied_at=now),
                    _pure_instr(2, OutboxKind.CHARGE, grant_id="g-v1", amount_microdollars=0, provider_microdollars=0, fee_microdollars=0, applied_at=now),
                    _pure_instr(3, OutboxKind.RELEASE, amount_microdollars=1_000),
                ),
                _pure_order(state=OrderState(OrderStatus.CANCELED, 2, 0, 0, 1), charged_microdollars=0),
            ),
            "invalid_charge_amount",
        ),
        (
            "invalid_charge_amount_non_integer",
            lambda now: (
                "ord-v",
                _pure_instr(3, OutboxKind.RELEASE, amount_microdollars=700),
                (
                    _pure_instr(1, OutboxKind.HOLD, applied_at=now),
                    _pure_instr(2, OutboxKind.CHARGE, grant_id="g-v1", amount_microdollars=300.0, provider_microdollars=284, fee_microdollars=16, applied_at=now),
                    _pure_instr(3, OutboxKind.RELEASE, amount_microdollars=700),
                ),
                _pure_order(state=OrderState(OrderStatus.CANCELED, 2, 0, 0, 1), charged_microdollars=300),
            ),
            "invalid_charge_amount",
        ),
        (
            "negative_amount",
            lambda now: (
                "ord-v",
                _pure_instr(2, OutboxKind.RELEASE, amount_microdollars=-1),
                (_pure_instr(1, OutboxKind.HOLD, applied_at=now), _pure_instr(2, OutboxKind.RELEASE, amount_microdollars=-1)),
                _pure_order(state=OrderState(OrderStatus.CANCELED, 2, 0, 0, 0)),
            ),
            "negative_amount",
        ),
        (
            "negative_amount_on_hold",
            lambda now: (
                "ord-v",
                _pure_instr(2, OutboxKind.RELEASE, amount_microdollars=0),
                (_pure_instr(1, OutboxKind.HOLD, amount_microdollars=-1, applied_at=now), _pure_instr(2, OutboxKind.RELEASE, amount_microdollars=0)),
                _pure_order(state=OrderState(OrderStatus.CANCELED, 2, 0, 0, 0), hold_microdollars=-1),
            ),
            "negative_amount",
        ),
        (
            "hold_order_mismatch",
            lambda now: (
                "ord-v",
                _pure_instr(2, OutboxKind.RELEASE, amount_microdollars=900),
                (_pure_instr(1, OutboxKind.HOLD, amount_microdollars=900, applied_at=now), _pure_instr(2, OutboxKind.RELEASE, amount_microdollars=900)),
                _pure_order(state=OrderState(OrderStatus.CANCELED, 2, 0, 0, 0), hold_microdollars=1_000),
            ),
            "hold_order_mismatch:hold=900:order=1000",
        ),
        (
            "order_not_final",
            lambda now: (
                "ord-v",
                _pure_instr(2, OutboxKind.RELEASE, amount_microdollars=1_000),
                (_pure_instr(1, OutboxKind.HOLD, applied_at=now), _pure_instr(2, OutboxKind.RELEASE, amount_microdollars=1_000)),
                _pure_order(state=OrderState(OrderStatus.NEW, 2, 2, 0, 0)),
            ),
            "order_not_final:status=new",
        ),
        (
            "charges_order_charged_mismatch",
            lambda now: (
                "ord-v",
                _pure_instr(3, OutboxKind.RELEASE, amount_microdollars=700),
                (
                    _pure_instr(1, OutboxKind.HOLD, applied_at=now),
                    _pure_instr(2, OutboxKind.CHARGE, grant_id="g-v1", amount_microdollars=300, provider_microdollars=284, fee_microdollars=16, applied_at=now),
                    _pure_instr(3, OutboxKind.RELEASE, amount_microdollars=700),
                ),
                _pure_order(state=OrderState(OrderStatus.CANCELED, 2, 0, 0, 1), charged_microdollars=200),
            ),
            "charges_order_charged_mismatch:rows=300:order=200",
        ),
        (
            "release_amount_mismatch",
            lambda now: (
                "ord-v",
                _pure_instr(3, OutboxKind.RELEASE, amount_microdollars=800),
                (
                    _pure_instr(1, OutboxKind.HOLD, applied_at=now),
                    _pure_instr(2, OutboxKind.CHARGE, grant_id="g-v1", amount_microdollars=300, provider_microdollars=284, fee_microdollars=16, applied_at=now),
                    _pure_instr(3, OutboxKind.RELEASE, amount_microdollars=800),
                ),
                _pure_order(state=OrderState(OrderStatus.CANCELED, 2, 0, 0, 1), charged_microdollars=300),
            ),
            "release_amount_mismatch:outbox=800:expected=700",
        ),
    ],
    ids=lambda x: x if isinstance(x, str) else "",
)
def test_k5_validate_release_every_refusal_reason(
    case_id: str,
    make_args: Callable[[datetime], tuple[str, LedgerInstruction, tuple[LedgerInstruction, ...], Order | None]],
    expected_reason: str,
) -> None:
    _ = case_id
    now = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
    hold_out, reason = ledger_mod._validate_release(*make_args(now))
    assert hold_out is None
    assert reason == expected_reason


@pytest.mark.parametrize("starting_balance", [5_000, 100], ids=["accepted-race", "refused-race"])
def test_k5_hold_race_answered_between_reads_counts_nothing_and_logs_no_error(
    env: LedgerEnv,
    caplog: pytest.LogCaptureFixture,
    starting_balance: int,
) -> None:
    """When Worker 2 answers the hold between Worker 1's two reads (order first,
    outbox second), Worker 1 sees the hold already applied in the second read,
    counts nothing for the hold, logs nothing above DEBUG, and final state and
    balances are exact. Swapping the two reads causes a false hold_order_status
    failure here."""
    store = InMemoryStore()
    ws = _make_store_workspaces(store, [("buyer", starting_balance)])
    ws_buyer = ws["buyer"]

    book = env.book
    book.add_grade("pro")
    book.place_order(
        order_id="ord-hold-race",
        grade="pro",
        owner=ws_buyer,
        batch_id="b-hold-race",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=1_000,
        lifetime_seconds=3600,
    )
    ledger = StoreAuctionLedger(store)
    worker2 = AuctionLedgerWorker(book, ledger)
    worker2_reports: list[DrainReport] = []

    class InterleavingHoldReadsBook:
        """Runs Worker 2 right between Worker 1's first and second read for the hold."""

        def __init__(self, inner: AuctionBook) -> None:
            self._inner = inner
            self._read_count = 0
            self._triggered = False

        def _maybe_run_worker2(self) -> None:
            self._read_count += 1
            if self._read_count == 2 and not self._triggered:
                self._triggered = True
                worker2_reports.append(worker2.apply("ord-hold-race"))
                # Drop Worker 2's INFO logs so caplog holds only Worker 1's own records.
                caplog.clear()

        def book_id(self) -> str:
            return self._inner.book_id()

        def pending_ledger_instructions(
            self, *, limit: int = 100, order_id: str | None = None, after_outbox_id: int = 0
        ) -> tuple[LedgerInstruction, ...]:
            return self._inner.pending_ledger_instructions(
                limit=limit, order_id=order_id, after_outbox_id=after_outbox_id
            )

        def get_order(self, order_id: str) -> Order | None:
            self._maybe_run_worker2()
            return self._inner.get_order(order_id)

        def get_grant(self, grant_id: str) -> Grant | None:
            return self._inner.get_grant(grant_id)

        def list_order_outbox(self, order_id: str) -> tuple[LedgerInstruction, ...]:
            self._maybe_run_worker2()
            return self._inner.list_order_outbox(order_id)

        def record_hold_result(self, order_id: str, *, refused: bool = False) -> Order:
            return self._inner.record_hold_result(order_id, refused=refused)

        def mark_ledger_instruction_applied(self, outbox_id: int) -> LedgerInstruction:
            return self._inner.mark_ledger_instruction_applied(outbox_id)

    worker1 = AuctionLedgerWorker(InterleavingHoldReadsBook(book), ledger)
    with caplog.at_level(logging.DEBUG, logger=ledger_mod.__name__):
        rep1 = worker1.apply("ord-hold-race")

    assert len(worker2_reports) == 1
    assert rep1 == DrainReport()
    # Worker 1 saw the hold already applied in its second read and emitted only DEBUG logs.
    assert not any(r.levelno > logging.DEBUG for r in caplog.records)
    assert any("auction_ledger.hold_already_applied" in r.getMessage() for r in caplog.records)

    order = book.get_order("ord-hold-race")
    assert order is not None
    summary = live_credit_summary(ws_buyer, store=store)
    assert summary is not None
    if starting_balance >= 1_000:
        assert worker2_reports[0] == DrainReport(hold=KindReport(applied=1))
        assert order.state.status is OrderStatus.NEW
        assert summary["available"] == starting_balance - 1_000
    else:
        assert worker2_reports[0] == DrainReport(
            hold=KindReport(refused=1),
            release=KindReport(applied=1),
        )
        assert order.state.status is OrderStatus.REJECTED
        assert summary["available"] == starting_balance
    assert book.pending_ledger_instructions(order_id="ord-hold-race") == ()
    env.assert_invariants()


def test_k5_hold_race_worker1_logs_nothing_above_debug_and_continues_to_release(
    env: LedgerEnv,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """When Worker 2 only records a refusal (leaving the release pending), Worker 1
    logs nothing above DEBUG for the already-answered hold, counts 0 for hold,
    and continues to apply the release row."""
    store = InMemoryStore()
    ws = _make_store_workspaces(store, [("buyer", 100)])
    ws_buyer = ws["buyer"]

    book = env.book
    book.add_grade("pro")
    book.place_order(
        order_id="ord-race-cont",
        grade="pro",
        owner=ws_buyer,
        batch_id="b-race-cont",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=1_000,
        lifetime_seconds=3600,
    )

    class RecordRefusalBetweenHoldReadsBook:
        def __init__(self, inner: AuctionBook) -> None:
            self._inner = inner
            self._reads = 0

        def _maybe_refuse(self) -> None:
            self._reads += 1
            if self._reads == 2:
                self._inner.record_hold_result("ord-race-cont", refused=True)

        def book_id(self) -> str:
            return self._inner.book_id()

        def pending_ledger_instructions(
            self, *, limit: int = 100, order_id: str | None = None, after_outbox_id: int = 0
        ) -> tuple[LedgerInstruction, ...]:
            return self._inner.pending_ledger_instructions(
                limit=limit, order_id=order_id, after_outbox_id=after_outbox_id
            )

        def get_order(self, order_id: str) -> Order | None:
            self._maybe_refuse()
            return self._inner.get_order(order_id)

        def get_grant(self, grant_id: str) -> Grant | None:
            return self._inner.get_grant(grant_id)

        def list_order_outbox(self, order_id: str) -> tuple[LedgerInstruction, ...]:
            self._maybe_refuse()
            return self._inner.list_order_outbox(order_id)

        def record_hold_result(self, order_id: str, *, refused: bool = False) -> Order:
            return self._inner.record_hold_result(order_id, refused=refused)

        def mark_ledger_instruction_applied(self, outbox_id: int) -> LedgerInstruction:
            return self._inner.mark_ledger_instruction_applied(outbox_id)

    worker = AuctionLedgerWorker(RecordRefusalBetweenHoldReadsBook(book), StoreAuctionLedger(store))
    with caplog.at_level(logging.DEBUG, logger=ledger_mod.__name__):
        rep = worker.apply("ord-race-cont")

    assert rep == DrainReport(release=KindReport(applied=1))
    hold_records = [r for r in caplog.records if "hold" in r.getMessage() and "kind=release" not in r.getMessage()]
    assert all(r.levelno <= logging.DEBUG for r in hold_records)
    assert not any(r.levelno >= logging.WARNING for r in caplog.records)
    assert book.pending_ledger_instructions(order_id="ord-race-cont") == ()
    env.assert_invariants()


def test_k5_corrupted_rows_for_every_new_hold_check_make_no_ledger_call(
    env: LedgerEnv,
    caplog: pytest.LogCaptureFixture,
) -> None:
    book = env.book
    book.add_grade("pro")
    fake = FakeLedger(balances={"ws-k5": 100_000})
    worker = AuctionLedgerWorker(book, fake)

    # 1. order_missing_owner (corrupted DB row with empty owner).
    with env.pool.connection() as conn, conn.transaction():
        conn.execute(
            """
            INSERT INTO auction_orders (
                order_id, grade, owner, batch_id, status, limit_price,
                deadline, on_deadline, quantity, open_quantity, granted_quantity,
                done_quantity, hold_microdollars, charged_microdollars
            )
            VALUES (
                'ord-k5-h-owner', 'pro', '', 'b-k5-h-owner', 'pending_new', 50000000,
                now() + interval '1 hour', 'spot', 1, 1, 0, 0, 1000, 0
            )
            """
        )
        conn.execute(
            """
            INSERT INTO auction_ledger_outbox (kind, order_id, amount_microdollars, idempotency_key)
            VALUES ('hold', 'ord-k5-h-owner', 1000, 'hold:ord-k5-h-owner')
            """
        )
    with caplog.at_level(logging.ERROR, logger=ledger_mod.__name__):
        assert worker.apply("ord-k5-h-owner") == DrainReport(hold=KindReport(failed=1))
    assert fake.calls == []
    assert any("order_missing_owner" in r.getMessage() for r in caplog.records)

    # 2. idempotency_key_mismatch (corrupted DB hold row).
    caplog.clear()
    with env.pool.connection() as conn, conn.transaction():
        conn.execute(
            """
            INSERT INTO auction_orders (
                order_id, grade, owner, batch_id, status, limit_price,
                deadline, on_deadline, quantity, open_quantity, granted_quantity,
                done_quantity, hold_microdollars, charged_microdollars
            )
            VALUES (
                'ord-k5-h-key', 'pro', 'ws-k5', 'b-k5-h-key', 'pending_new', 50000000,
                now() + interval '1 hour', 'spot', 1, 1, 0, 0, 1000, 0
            )
            """
        )
        conn.execute(
            """
            INSERT INTO auction_ledger_outbox (kind, order_id, amount_microdollars, idempotency_key)
            VALUES ('hold', 'ord-k5-h-key', 1000, 'bad-key:ord-k5-h-key')
            """
        )
    with caplog.at_level(logging.ERROR, logger=ledger_mod.__name__):
        assert worker.apply("ord-k5-h-key") == DrainReport(hold=KindReport(failed=1))
    assert fake.calls == []
    assert any("idempotency_key_mismatch" in r.getMessage() for r in caplog.records)

    # 3. hold_order_status (corrupted DB order in 'new' with pending hold).
    caplog.clear()
    with env.pool.connection() as conn, conn.transaction():
        conn.execute(
            """
            INSERT INTO auction_orders (
                order_id, grade, owner, batch_id, status, limit_price,
                deadline, on_deadline, quantity, open_quantity, granted_quantity,
                done_quantity, hold_microdollars, charged_microdollars
            )
            VALUES (
                'ord-k5-h-status', 'pro', 'ws-k5', 'b-k5-h-status', 'new', 50000000,
                now() + interval '1 hour', 'spot', 1, 1, 0, 0, 1000, 0
            )
            """
        )
        conn.execute(
            """
            INSERT INTO auction_ledger_outbox (kind, order_id, amount_microdollars, idempotency_key)
            VALUES ('hold', 'ord-k5-h-status', 1000, 'hold:ord-k5-h-status')
            """
        )
    with caplog.at_level(logging.ERROR, logger=ledger_mod.__name__):
        assert worker.apply("ord-k5-h-status") == DrainReport(hold=KindReport(failed=1))
    assert fake.calls == []
    assert any("hold_order_status:status=new" in r.getMessage() for r in caplog.records)

    # 4. instruction_already_applied (pending reader returns an already-applied hold).
    caplog.clear()
    book.place_order(
        order_id="ord-k5-h-applied",
        grade="pro",
        owner="ws-k5",
        batch_id="b-k5-h-applied",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=1_000,
        lifetime_seconds=3600,
    )
    book.record_hold_result("ord-k5-h-applied", refused=False)
    applied_hold = book.list_order_outbox("ord-k5-h-applied")

    class AlreadyAppliedPendingBook:
        def __init__(self, inner: AuctionBook, rows: tuple[LedgerInstruction, ...]) -> None:
            self._inner = inner
            self._rows = rows

        def book_id(self) -> str:
            return self._inner.book_id()

        def pending_ledger_instructions(
            self, *, limit: int = 100, order_id: str | None = None, after_outbox_id: int = 0
        ) -> tuple[LedgerInstruction, ...]:
            return self._rows[:limit]

        def get_order(self, order_id: str) -> Order | None:
            return self._inner.get_order(order_id)

        def get_grant(self, grant_id: str) -> Grant | None:
            return self._inner.get_grant(grant_id)

        def list_order_outbox(self, order_id: str) -> tuple[LedgerInstruction, ...]:
            return self._inner.list_order_outbox(order_id)

        def record_hold_result(self, order_id: str, *, refused: bool = False) -> Order:
            raise AssertionError("must not call record_hold_result")

        def mark_ledger_instruction_applied(self, outbox_id: int) -> LedgerInstruction:
            raise AssertionError("must not call mark_ledger_instruction_applied")

    with caplog.at_level(logging.ERROR, logger=ledger_mod.__name__):
        assert AuctionLedgerWorker(
            AlreadyAppliedPendingBook(book, applied_hold), fake
        ).apply("ord-k5-h-applied") == DrainReport(hold=KindReport(failed=1))
    assert fake.calls == []
    assert any("instruction_already_applied" in r.getMessage() for r in caplog.records)


def test_k5_corrupted_rows_for_every_new_charge_check_make_no_ledger_call(
    env: LedgerEnv,
    caplog: pytest.LogCaptureFixture,
) -> None:
    book = env.book
    grant, charge, _prov, _fee = _setup_pending_charge(
        env, order_id="ord-k5-ch", buyer="ws-buyer", seller="ws-seller", fee_bps=550
    )
    fake = FakeLedger(balances={"ws-buyer": 50_000, "ws-seller": 0})
    now = datetime.now(UTC)

    # 1. grant_id_mismatch.
    bad_gid = Grant(
        grant_id="g-wrong-id",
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
        charged_microdollars=grant.charged_microdollars,
        created_at=grant.created_at,
        updated_at=grant.updated_at,
    )
    with caplog.at_level(logging.ERROR, logger=ledger_mod.__name__):
        assert AuctionLedgerWorker(_GrantOverrideBook(book, lambda _gid: bad_gid), fake).apply(
            "ord-k5-ch"
        ) == DrainReport(charge=KindReport(failed=1))
    assert fake.calls == []
    assert any("grant_id_mismatch" in r.getMessage() for r in caplog.records)

    # 2. grant_not_settled.
    caplog.clear()
    bad_status = Grant(
        grant_id=grant.grant_id,
        clear_id=grant.clear_id,
        grade=grant.grade,
        order_id=grant.order_id,
        buyer=grant.buyer,
        offer_id=grant.offer_id,
        seller=grant.seller,
        quantity=grant.quantity,
        price=grant.price,
        status=GrantStatus.CLAIMED,
        claimed_by=grant.claimed_by,
        lease_expires_at=now,
        delivered_quantity=grant.delivered_quantity,
        weighted_tokens=grant.weighted_tokens,
        charged_microdollars=grant.charged_microdollars,
        created_at=grant.created_at,
        updated_at=grant.updated_at,
    )
    with caplog.at_level(logging.ERROR, logger=ledger_mod.__name__):
        assert AuctionLedgerWorker(_GrantOverrideBook(book, lambda _gid: bad_status), fake).apply(
            "ord-k5-ch"
        ) == DrainReport(charge=KindReport(failed=1))
    assert fake.calls == []
    assert any("grant_not_settled:status=claimed" in r.getMessage() for r in caplog.records)

    # 3. grant_buyer_mismatch.
    caplog.clear()
    bad_buyer = Grant(
        grant_id=grant.grant_id,
        clear_id=grant.clear_id,
        grade=grant.grade,
        order_id=grant.order_id,
        buyer="ws-other-buyer",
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
    with caplog.at_level(logging.ERROR, logger=ledger_mod.__name__):
        assert AuctionLedgerWorker(_GrantOverrideBook(book, lambda _gid: bad_buyer), fake).apply(
            "ord-k5-ch"
        ) == DrainReport(charge=KindReport(failed=1))
    assert fake.calls == []
    assert any("grant_buyer_mismatch" in r.getMessage() for r in caplog.records)

    # 4. instruction_already_applied, order_missing_owner, idempotency_key_mismatch on charge.
    real_charge = [
        r for r in book.pending_ledger_instructions(order_id="ord-k5-ch") if r.kind is OutboxKind.CHARGE
    ][0]
    real_order = book.get_order("ord-k5-ch")
    assert real_order is not None

    class OverrideChargeBook:
        def __init__(self, pending_row: LedgerInstruction, order_obj: Order) -> None:
            self._row = pending_row
            self._order = order_obj

        def book_id(self) -> str:
            return book.book_id()

        def pending_ledger_instructions(
            self, *, limit: int = 100, order_id: str | None = None, after_outbox_id: int = 0
        ) -> tuple[LedgerInstruction, ...]:
            return (self._row,)

        def get_order(self, order_id: str) -> Order | None:
            return self._order

        def get_grant(self, grant_id: str) -> Grant | None:
            return grant

        def list_order_outbox(self, order_id: str) -> tuple[LedgerInstruction, ...]:
            raise AssertionError("not called for charge")

        def record_hold_result(self, order_id: str, *, refused: bool = False) -> Order:
            raise AssertionError("not called for charge")

        def mark_ledger_instruction_applied(self, outbox_id: int) -> LedgerInstruction:
            raise AssertionError("must not mark corrupted charge applied")

    # 4a. instruction_already_applied
    caplog.clear()
    applied_charge = LedgerInstruction(
        real_charge.outbox_id,
        OutboxKind.CHARGE,
        real_charge.order_id,
        real_charge.grant_id,
        charge,
        real_charge.provider_microdollars,
        real_charge.fee_microdollars,
        real_charge.idempotency_key,
        real_charge.created_at,
        now,
        False,
    )
    with caplog.at_level(logging.ERROR, logger=ledger_mod.__name__):
        assert AuctionLedgerWorker(OverrideChargeBook(applied_charge, real_order), fake).apply(
            "ord-k5-ch"
        ) == DrainReport(charge=KindReport(failed=1))
    assert fake.calls == []
    assert any("instruction_already_applied" in r.getMessage() for r in caplog.records)

    # 4b. order_missing_owner
    caplog.clear()
    ownerless_order = Order(
        order_id=real_order.order_id,
        grade=real_order.grade,
        owner="",
        batch_id=real_order.batch_id,
        api_key_hash=real_order.api_key_hash,
        state=real_order.state,
        limit_price=real_order.limit_price,
        limit_bps=real_order.limit_bps,
        deadline=real_order.deadline,
        on_deadline=real_order.on_deadline,
        hold_microdollars=real_order.hold_microdollars,
        charged_microdollars=real_order.charged_microdollars,
        sequence=real_order.sequence,
        created_at=real_order.created_at,
        updated_at=real_order.updated_at,
    )
    with caplog.at_level(logging.ERROR, logger=ledger_mod.__name__):
        assert AuctionLedgerWorker(OverrideChargeBook(real_charge, ownerless_order), fake).apply(
            "ord-k5-ch"
        ) == DrainReport(charge=KindReport(failed=1))
    assert fake.calls == []
    assert any("order_missing_owner" in r.getMessage() for r in caplog.records)

    # 4c. idempotency_key_mismatch
    caplog.clear()
    bad_key_charge = LedgerInstruction(
        real_charge.outbox_id,
        OutboxKind.CHARGE,
        real_charge.order_id,
        real_charge.grant_id,
        charge,
        real_charge.provider_microdollars,
        real_charge.fee_microdollars,
        "charge:wrong-grant",
        real_charge.created_at,
        None,
        False,
    )
    with caplog.at_level(logging.ERROR, logger=ledger_mod.__name__):
        assert AuctionLedgerWorker(OverrideChargeBook(bad_key_charge, real_order), fake).apply(
            "ord-k5-ch"
        ) == DrainReport(charge=KindReport(failed=1))
    assert fake.calls == []
    assert any("idempotency_key_mismatch" in r.getMessage() for r in caplog.records)


def test_k5_corrupted_rows_for_every_new_release_check_make_no_ledger_call(
    env: LedgerEnv,
    caplog: pytest.LogCaptureFixture,
) -> None:
    book = env.book
    _setup_grade_and_offer(book, seller="ws-seller", limit_price=30_000_000, max_concurrency=4)
    fake = FakeLedger(balances={"ws-k5-r": 100_000, "ws-seller": 0})
    worker = AuctionLedgerWorker(book, fake)

    # 1. charges_order_charged_mismatch in real PostgreSQL:
    #    Order has 1 applied charge of c, release amount = hold - c, but order.charged_microdollars = 0!
    book.place_order(
        order_id="ord-k5-r-chg",
        grade="pro",
        owner="ws-k5-r",
        batch_id="b-k5-r-chg",
        limit_price=50_000_000,
        quantity=2,
        hold_microdollars=20_000,
        lifetime_seconds=3600,
    )
    assert worker.apply("ord-k5-r-chg").hold.applied == 1
    book.run_round("pro")
    g = book.claim_grants("gw-1", limit=1)[0]
    settled = book.settle_grant(
        g.grant_id,
        "gw-1",
        delivered_quantity=1,
        input_tokens=10_000,
        output_tokens=1_000,
        fee_bps=550,
    )
    assert worker.apply("ord-k5-r-chg").charge.applied == 1
    c = settled.charged_microdollars
    with env.pool.connection() as conn, conn.transaction():
        conn.execute(
            """
            UPDATE auction_orders
            SET status = 'canceled', open_quantity = 0, charged_microdollars = 0
            WHERE order_id = 'ord-k5-r-chg'
            """
        )
        conn.execute(
            """
            INSERT INTO auction_ledger_outbox (kind, order_id, amount_microdollars, idempotency_key)
            VALUES ('release', 'ord-k5-r-chg', %s, 'release:ord-k5-r-chg')
            """,
            [20_000 - c],
        )
    fake.calls.clear()
    with caplog.at_level(logging.ERROR, logger=ledger_mod.__name__):
        assert worker.apply("ord-k5-r-chg") == DrainReport(release=KindReport(failed=1))
    assert fake.calls == []
    assert any(
        f"charges_order_charged_mismatch:rows={c}:order=0" in r.getMessage()
        for r in caplog.records
    )

    # 2. idempotency_key_mismatch on release in real PostgreSQL.
    caplog.clear()
    book.place_order(
        order_id="ord-k5-r-key",
        grade="pro",
        owner="ws-k5-r",
        batch_id="b-k5-r-key",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=1_000,
        lifetime_seconds=3600,
    )
    assert worker.apply("ord-k5-r-key").hold.applied == 1
    with env.pool.connection() as conn, conn.transaction():
        conn.execute(
            "UPDATE auction_orders SET status = 'canceled', open_quantity = 0 WHERE order_id = 'ord-k5-r-key'"
        )
        conn.execute(
            """
            INSERT INTO auction_ledger_outbox (kind, order_id, amount_microdollars, idempotency_key)
            VALUES ('release', 'ord-k5-r-key', 1000, 'wrong-rel:ord-k5-r-key')
            """
        )
    fake.calls.clear()
    with caplog.at_level(logging.ERROR, logger=ledger_mod.__name__):
        assert worker.apply("ord-k5-r-key") == DrainReport(release=KindReport(failed=1))
    assert fake.calls == []
    assert any("idempotency_key_mismatch" in r.getMessage() for r in caplog.records)

    # 3. order_missing_owner on release in real PostgreSQL.
    caplog.clear()
    with env.pool.connection() as conn, conn.transaction():
        conn.execute(
            """
            INSERT INTO auction_orders (
                order_id, grade, owner, batch_id, status, limit_price,
                deadline, on_deadline, quantity, open_quantity, granted_quantity,
                done_quantity, hold_microdollars, charged_microdollars
            )
            VALUES (
                'ord-k5-r-owner', 'pro', '', 'b-k5-r-owner', 'canceled', 50000000,
                now() + interval '1 hour', 'spot', 1, 0, 0, 0, 1000, 0
            )
            """
        )
        conn.execute(
            """
            INSERT INTO auction_ledger_outbox (kind, order_id, amount_microdollars, idempotency_key, applied_at)
            VALUES ('hold', 'ord-k5-r-owner', 1000, 'hold:ord-k5-r-owner', now())
            """
        )
        conn.execute(
            """
            INSERT INTO auction_ledger_outbox (kind, order_id, amount_microdollars, idempotency_key)
            VALUES ('release', 'ord-k5-r-owner', 1000, 'release:ord-k5-r-owner')
            """
        )
    fake.calls.clear()
    with caplog.at_level(logging.ERROR, logger=ledger_mod.__name__):
        assert worker.apply("ord-k5-r-owner") == DrainReport(release=KindReport(failed=1))
    assert fake.calls == []
    assert any("order_missing_owner" in r.getMessage() for r in caplog.records)

    # 4. instruction_already_applied on release.
    caplog.clear()
    book.place_order(
        order_id="ord-k5-r-applied",
        grade="pro",
        owner="ws-k5-r",
        batch_id="b-k5-r-applied",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=1_000,
        lifetime_seconds=3600,
    )
    assert worker.apply("ord-k5-r-applied").hold.applied == 1
    book.cancel_order("ord-k5-r-applied")
    assert worker.apply("ord-k5-r-applied").release.applied == 1
    applied_rel = [
        r for r in book.list_order_outbox("ord-k5-r-applied") if r.kind is OutboxKind.RELEASE
    ]

    class AppliedReleasePendingBook:
        def book_id(self) -> str:
            return book.book_id()

        def pending_ledger_instructions(
            self, *, limit: int = 100, order_id: str | None = None, after_outbox_id: int = 0
        ) -> tuple[LedgerInstruction, ...]:
            return tuple(applied_rel)

        def get_order(self, order_id: str) -> Order | None:
            return book.get_order(order_id)

        def get_grant(self, grant_id: str) -> Grant | None:
            return book.get_grant(grant_id)

        def list_order_outbox(self, order_id: str) -> tuple[LedgerInstruction, ...]:
            return book.list_order_outbox(order_id)

        def record_hold_result(self, order_id: str, *, refused: bool = False) -> Order:
            raise AssertionError("not expected")

        def mark_ledger_instruction_applied(self, outbox_id: int) -> LedgerInstruction:
            raise AssertionError("must not mark already-applied release")

    fake.calls.clear()
    with caplog.at_level(logging.ERROR, logger=ledger_mod.__name__):
        assert AuctionLedgerWorker(AppliedReleasePendingBook(), fake).apply(
            "ord-k5-r-applied"
        ) == DrainReport(release=KindReport(failed=1))
    assert fake.calls == []
    assert any("instruction_already_applied" in r.getMessage() for r in caplog.records)


def test_k6_failure_logs_never_leak_exception_text_or_traceback_and_use_expected_levels(
    env: LedgerEnv,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Every failure path logs operator identifiers without exception text or tracebacks."""
    now = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
    book = env.book
    bid = book.book_id()
    marker = "https://u:super-marker-pw@db.example/marker-999"
    _setup_grade_and_offer(
        book, offer_id="off-k6", seller="ws-k6-seller", limit_price=10_000_000, max_concurrency=1
    )

    def _assert_no_marker_or_traceback(records: list[logging.LogRecord]) -> None:
        assert records, "expected at least one log record"
        for rec in records:
            assert rec.exc_info is None, f"unexpected exc_info on {rec.getMessage()}"
            msg = rec.getMessage()
            assert marker not in msg, f"marker leaked into log message: {msg}"

    class FailingStore:
        def __init__(self, exc: Exception | None = None, debit_return: str = "accepted") -> None:
            self._exc = exc
            self._debit_return = debit_return

        def debit_workspace_guarded(
            self,
            workspace_id: str,
            amount_microdollars: int,
            event_id: str,
            *,
            kind: str,
            remember_refusal: bool = False,
        ) -> str:
            if self._exc is not None:
                raise self._exc
            return self._debit_return

        def credit_workspace_once(
            self,
            workspace_id: str,
            amount_microdollars: int,
            event_id: str,
        ) -> bool:
            if self._exc is not None:
                raise self._exc
            return True

    # 1. Hold foreseen transient error via StoreAuctionLedger AND raw TimeoutError -> WARNING.
    book.place_order(
        order_id="ord-k6-hold",
        grade="pro",
        owner="ws-k6-buyer",
        batch_id="b-k6-hold",
        limit_price=50_000_000,
        quantity=2,
        hold_microdollars=2_000,
        lifetime_seconds=3600,
    )
    hold_ev = hold_event_id(bid, "ord-k6-hold")
    for ledger_impl in (
        StoreAuctionLedger(FailingStore(exc=TimeoutError(f"hold boom {marker}"))),
        FakeLedger(
            balances={"ws-k6-buyer": 10_000},
            fail_hold_events={hold_ev: TimeoutError(f"raw hold boom {marker}")},
        ),
    ):
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger=ledger_mod.__name__):
            rep = AuctionLedgerWorker(book, ledger_impl).apply("ord-k6-hold")
        assert rep == DrainReport(hold=KindReport(failed=1))
        recs = [r for r in caplog.records if "auction_ledger.failed" in r.getMessage()]
        _assert_no_marker_or_traceback(recs)
        assert len(recs) == 1 and recs[0].levelno == logging.WARNING
        msg = recs[0].getMessage()
        for token in (
            "kind=hold",
            "outbox_id=",
            "order_id=ord-k6-hold",
            "workspace_id=ws-k6-buyer",
            "amount_microdollars=2000",
            f"event_id={hold_ev}",
            "error_type=TimeoutError",
            "reason=store_error",
        ):
            assert token in msg

    # 2. Hold unanswered -> WARNING with all operator identifiers.
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=ledger_mod.__name__):
        rep = AuctionLedgerWorker(
            book, StoreAuctionLedger(FailingStore(debit_return="insufficient"))
        ).apply("ord-k6-hold")
    assert rep == DrainReport(hold=KindReport(failed=1))
    recs = [r for r in caplog.records if "auction_ledger.hold_unanswered" in r.getMessage()]
    _assert_no_marker_or_traceback(recs)
    assert len(recs) == 1 and recs[0].levelno == logging.WARNING
    for token in (
        "kind=hold",
        "outbox_id=",
        "order_id=ord-k6-hold",
        "workspace_id=ws-k6-buyer",
        "amount_microdollars=2000",
        f"event_id={hold_ev}",
    ):
        assert token in recs[0].getMessage()

    # 3. Hold answer conflict -> ERROR without ConflictError text.
    class ConflictHoldBook:
        def book_id(self) -> str:
            return book.book_id()

        def pending_ledger_instructions(
            self, *, limit: int = 100, order_id: str | None = None, after_outbox_id: int = 0
        ) -> tuple[LedgerInstruction, ...]:
            return book.pending_ledger_instructions(
                limit=limit, order_id=order_id, after_outbox_id=after_outbox_id
            )

        def get_order(self, order_id: str) -> Order | None:
            return book.get_order(order_id)

        def get_grant(self, grant_id: str) -> Grant | None:
            return book.get_grant(grant_id)

        def list_order_outbox(self, order_id: str) -> tuple[LedgerInstruction, ...]:
            return book.list_order_outbox(order_id)

        def record_hold_result(self, order_id: str, *, refused: bool = False) -> Order:
            raise ConflictError(f"conflict marker {marker}")

        def mark_ledger_instruction_applied(self, outbox_id: int) -> LedgerInstruction:
            return book.mark_ledger_instruction_applied(outbox_id)

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=ledger_mod.__name__):
        rep = AuctionLedgerWorker(
            ConflictHoldBook(), FakeLedger(balances={"ws-k6-buyer": 10_000})
        ).apply("ord-k6-hold")
    assert rep == DrainReport(hold=KindReport(failed=1))
    recs = [r for r in caplog.records if "auction_ledger.hold_answer_conflict" in r.getMessage()]
    _assert_no_marker_or_traceback(recs)
    assert len(recs) == 1 and recs[0].levelno == logging.ERROR
    for token in (
        "kind=hold",
        "outbox_id=",
        "order_id=ord-k6-hold",
        "workspace_id=ws-k6-buyer",
        "amount_microdollars=2000",
        f"event_id={hold_ev}",
        "outcome=accepted",
    ):
        assert token in recs[0].getMessage()

    # 4 & 5. Charge foreseen transient error AND missing provider credit account -> ERROR.
    fake_ok = FakeLedger(balances={"ws-k6-buyer": 10_000, "ws-k6-seller": 0})
    assert AuctionLedgerWorker(book, fake_ok).apply("ord-k6-hold").hold.applied == 1
    book.run_round("pro")
    grant = book.claim_grants("gw-1", limit=1)[0]
    book.settle_grant(
        grant.grant_id,
        "gw-1",
        delivered_quantity=1,
        input_tokens=10_000,
        output_tokens=0,
        fee_bps=1000,
    )
    charge_ev = ledger_event_id(bid, f"charge:{grant.grant_id}")

    for exc, expected_type, expected_reason in (
        (StoreUnavailable(f"charge down {marker}"), "StoreUnavailable", "store_error"),
        (ValueError("credit_account_not_found"), "ValueError", "missing_credit_account"),
    ):
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger=ledger_mod.__name__):
            rep = AuctionLedgerWorker(book, StoreAuctionLedger(FailingStore(exc=exc))).apply(
                "ord-k6-hold"
            )
        assert rep == DrainReport(charge=KindReport(failed=1))
        recs = [r for r in caplog.records if "auction_ledger.failed" in r.getMessage()]
        _assert_no_marker_or_traceback(recs)
        assert len(recs) == 1 and recs[0].levelno == logging.ERROR
        msg = recs[0].getMessage()
        for token in (
            "kind=charge",
            "outbox_id=",
            "order_id=ord-k6-hold",
            f"grant_id={grant.grant_id}",
            "provider_workspace_id=ws-k6-seller",
            "amount_microdollars=",
            "provider_microdollars=",
            f"event_id={charge_ev}",
            f"error_type={expected_type}",
            f"reason={expected_reason}",
        ):
            assert token in msg

    # Raw foreseen ConnectionError directly from AuctionLedger on charge -> ERROR without text.
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=ledger_mod.__name__):
        rep = AuctionLedgerWorker(
            book,
            FakeLedger(
                balances={"ws-k6-buyer": 10_000, "ws-k6-seller": 0},
                fail_charge_events={charge_ev: ConnectionError(f"raw conn {marker}")},
            ),
        ).apply("ord-k6-hold")
    assert rep == DrainReport(charge=KindReport(failed=1))
    recs = [r for r in caplog.records if "auction_ledger.failed" in r.getMessage()]
    _assert_no_marker_or_traceback(recs)
    assert len(recs) == 1 and recs[0].levelno == logging.ERROR
    assert "error_type=ConnectionError" in recs[0].getMessage()
    assert "reason=store_error" in recs[0].getMessage()

    # Apply the charge, then cancel the remaining open quantity so release becomes pending.
    assert AuctionLedgerWorker(book, fake_ok).apply("ord-k6-hold") == DrainReport(
        charge=KindReport(applied=1)
    )
    book.cancel_order("ord-k6-hold")
    rel_ev = ledger_event_id(bid, "release:ord-k6-hold")

    # 6. Release foreseen transient error -> WARNING without marker text.
    for ledger_impl in (
        StoreAuctionLedger(FailingStore(exc=TimeoutError(f"rel down {marker}"))),
        FakeLedger(
            balances={"ws-k6-buyer": 10_000},
            fail_release_events={rel_ev: TimeoutError(f"raw rel down {marker}")},
        ),
    ):
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger=ledger_mod.__name__):
            rep = AuctionLedgerWorker(book, ledger_impl).apply("ord-k6-hold")
        assert rep == DrainReport(release=KindReport(failed=1))
        recs = [r for r in caplog.records if "auction_ledger.failed" in r.getMessage()]
        _assert_no_marker_or_traceback(recs)
        assert len(recs) == 1 and recs[0].levelno == logging.WARNING
        msg = recs[0].getMessage()
        for token in (
            "kind=release",
            "outbox_id=",
            "order_id=ord-k6-hold",
            "workspace_id=ws-k6-buyer",
            "amount_microdollars=",
            f"event_id={rel_ev}",
            "error_type=TimeoutError",
            "reason=store_error",
        ):
            assert token in msg

    # 7. Release missing buyer credit account -> ERROR (never WARNING).
    for ledger_impl in (
        StoreAuctionLedger(FailingStore(exc=ValueError("credit_account_not_found"))),
        FakeLedger(balances={}),
    ):
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger=ledger_mod.__name__):
            rep = AuctionLedgerWorker(book, ledger_impl).apply("ord-k6-hold")
        assert rep == DrainReport(release=KindReport(failed=1))
        recs = [r for r in caplog.records if "auction_ledger.failed" in r.getMessage()]
        _assert_no_marker_or_traceback(recs)
        assert len(recs) == 1 and recs[0].levelno == logging.ERROR
        msg = recs[0].getMessage()
        for token in (
            "kind=release",
            "outbox_id=",
            "order_id=ord-k6-hold",
            "workspace_id=ws-k6-buyer",
            "amount_microdollars=",
            f"event_id={rel_ev}",
            "error_type=ValueError",
            "reason=missing_credit_account",
        ):
            assert token in msg

    # 8. invariant_failed formats non-integer amount with %r and includes grant_id without raising.
    bad_charge = LedgerInstruction(
        outbox_id=77,
        order_id="ord-k6-corrupt",
        kind=OutboxKind.CHARGE,
        grant_id="g-k6-corrupt",
        amount_microdollars="not-an-int",  # type: ignore[arg-type]
        provider_microdollars=100,
        fee_microdollars=0,
        idempotency_key="charge:g-k6-corrupt",
        created_at=now,
        applied_at=None,
        refused=False,
    )
    corrupt_order = _pure_order(
        order_id="ord-k6-corrupt",
        owner="ws-k6-buyer",
        state=OrderState(OrderStatus.NEW, 1, 1, 0, 0),
        hold_microdollars=1_000,
        charged_microdollars=100,
    )

    class CorruptChargeBook:
        def book_id(self) -> str:
            return "abcdef012345"

        def pending_ledger_instructions(
            self, *, limit: int = 100, order_id: str | None = None, after_outbox_id: int = 0
        ) -> tuple[LedgerInstruction, ...]:
            return (bad_charge,)

        def get_order(self, order_id: str) -> Order | None:
            return corrupt_order

        def get_grant(self, grant_id: str) -> Grant | None:
            return None

        def list_order_outbox(self, order_id: str) -> tuple[LedgerInstruction, ...]:
            return (bad_charge,)

        def record_hold_result(self, order_id: str, *, refused: bool = False) -> Order:
            raise AssertionError("not expected")

        def mark_ledger_instruction_applied(self, outbox_id: int) -> LedgerInstruction:
            raise AssertionError("not expected")

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=ledger_mod.__name__):
        rep = AuctionLedgerWorker(CorruptChargeBook(), FakeLedger(balances={})).apply(
            "ord-k6-corrupt"
        )
    assert rep == DrainReport(charge=KindReport(failed=1))
    recs = [r for r in caplog.records if "auction_ledger.invariant_failed" in r.getMessage()]
    _assert_no_marker_or_traceback(recs)
    assert len(recs) == 1 and recs[0].levelno == logging.ERROR
    msg = recs[0].getMessage()
    for token in (
        "kind=charge",
        "outbox_id=77",
        "order_id=ord-k6-corrupt",
        "grant_id=g-k6-corrupt",
        "amount_microdollars='not-an-int'",
        "reason=non_integer_amount",
    ):
        assert token in msg

    # 9. order_error WITH instruction in hand: ERROR, no exc_info, no marker, has where=.
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=ledger_mod.__name__):
        rep = AuctionLedgerWorker(
            book,
            FakeLedger(
                balances={"ws-k6-buyer": 10_000},
                fail_release_events={rel_ev: RuntimeError(f"boom in hand {marker}")},
            ),
        ).apply("ord-k6-hold")
    assert rep == DrainReport(release=KindReport(failed=1))
    recs = [r for r in caplog.records if "auction_ledger.order_error" in r.getMessage()]
    _assert_no_marker_or_traceback(recs)
    assert len(recs) == 1 and recs[0].levelno == logging.ERROR
    msg = recs[0].getMessage()
    assert "order_id=ord-k6-hold" in msg
    assert "kind=release" in msg
    assert "outbox_id=" in msg
    assert "error_type=RuntimeError" in msg
    # The innermost frame: the fake ledger's method that raised, not the worker's.
    assert re.search(r"where=test_token_auction_ledger\.py:release:[1-9]\d*$", msg) is not None, msg

    # 10. order_error with NO instruction in hand: ERROR, order_errors=1, no kind, has where=.
    class BoomReadBook:
        def book_id(self) -> str:
            return "abcdef012345"

        def pending_ledger_instructions(
            self, *, limit: int = 100, order_id: str | None = None, after_outbox_id: int = 0
        ) -> tuple[LedgerInstruction, ...]:
            raise RuntimeError(f"read failed {marker}")

        def get_order(self, order_id: str) -> Order | None:
            return None

        def get_grant(self, grant_id: str) -> Grant | None:
            return None

        def list_order_outbox(self, order_id: str) -> tuple[LedgerInstruction, ...]:
            return ()

        def record_hold_result(self, order_id: str, *, refused: bool = False) -> Order:
            raise AssertionError("not expected")

        def mark_ledger_instruction_applied(self, outbox_id: int) -> LedgerInstruction:
            raise AssertionError("not expected")

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=ledger_mod.__name__):
        rep = AuctionLedgerWorker(BoomReadBook(), FakeLedger(balances={})).apply("ord-k6-readboom")
    assert rep == DrainReport(order_errors=1)
    assert rep.failed == 1
    recs = [r for r in caplog.records if "auction_ledger.order_error" in r.getMessage()]
    _assert_no_marker_or_traceback(recs)
    assert len(recs) == 1 and recs[0].levelno == logging.ERROR
    msg = recs[0].getMessage()
    assert "order_id=ord-k6-readboom" in msg
    assert "kind=" not in msg
    assert "error_type=RuntimeError" in msg
    assert (
        re.search(r"where=test_token_auction_ledger\.py:pending_ledger_instructions:[1-9]\d*$", msg)
        is not None
    ), msg
    # An exception that was never raised has no frame.
    assert ledger_mod._innermost_frame_location(RuntimeError("x")) == "<unknown>:<unknown>:0"


def test_k7_drain_cursor_skips_lower_id_committed_late_until_fresh_pass_from_zero() -> None:
    """A lower outbox_id that becomes visible after a cursor passes it is seen on a new pass from 0."""
    now = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
    row1 = _pure_instr(1, OutboxKind.HOLD, order_id="ord-k7-1", amount_microdollars=500)
    row2 = _pure_instr(2, OutboxKind.HOLD, order_id="ord-k7-2", amount_microdollars=500)
    orders: dict[str, Order] = {
        "ord-k7-1": _pure_order(
            order_id="ord-k7-1",
            owner="ws-k7",
            state=OrderState(OrderStatus.PENDING_NEW, 1, 1, 0, 0),
            hold_microdollars=500,
        ),
        "ord-k7-2": _pure_order(
            order_id="ord-k7-2",
            owner="ws-k7",
            state=OrderState(OrderStatus.PENDING_NEW, 1, 1, 0, 0),
            hold_microdollars=500,
        ),
    }

    class LateCommitBook:
        def __init__(self) -> None:
            self.rows: dict[int, LedgerInstruction] = {2: row2}

        def book_id(self) -> str:
            return "abcdef012345"

        def pending_ledger_instructions(
            self, *, limit: int = 100, order_id: str | None = None, after_outbox_id: int = 0
        ) -> tuple[LedgerInstruction, ...]:
            items = [
                r
                for r in sorted(self.rows.values(), key=lambda x: x.outbox_id)
                if r.applied_at is None and r.outbox_id > after_outbox_id
            ]
            if order_id is not None:
                items = [r for r in items if r.order_id == order_id]
            return tuple(items[:limit])

        def get_order(self, order_id: str) -> Order | None:
            return orders.get(order_id)

        def get_grant(self, grant_id: str) -> Grant | None:
            return None

        def list_order_outbox(self, order_id: str) -> tuple[LedgerInstruction, ...]:
            return tuple(
                r
                for r in sorted(self.rows.values(), key=lambda x: x.outbox_id)
                if r.order_id == order_id
            )

        def record_hold_result(self, order_id: str, *, refused: bool = False) -> Order:
            for oid, r in list(self.rows.items()):
                if r.order_id == order_id and r.kind is OutboxKind.HOLD:
                    self.rows[oid] = LedgerInstruction(
                        outbox_id=r.outbox_id,
                        order_id=r.order_id,
                        kind=r.kind,
                        grant_id=r.grant_id,
                        amount_microdollars=r.amount_microdollars,
                        provider_microdollars=r.provider_microdollars,
                        fee_microdollars=r.fee_microdollars,
                        idempotency_key=r.idempotency_key,
                        created_at=r.created_at,
                        applied_at=now,
                        refused=refused,
                    )
            return orders[order_id]

        def mark_ledger_instruction_applied(self, outbox_id: int) -> LedgerInstruction:
            raise AssertionError("not expected")

    stub_book = LateCommitBook()
    fake = FakeLedger(balances={"ws-k7": 2_000})
    worker = AuctionLedgerWorker(stub_book, fake)

    # First page sees row 2 (only visible row), applies it, returns cursor 2.
    rep1 = worker.drain(limit=1)
    assert rep1 == DrainReport(hold=KindReport(applied=1), next_after_outbox_id=2)
    assert rep1.more_remain is True

    # Row 1 (inserted earlier, committed late) now becomes visible.
    stub_book.rows[1] = row1

    # Continuing with the old cursor skips row 1.
    assert rep1.next_after_outbox_id is not None
    rep2 = worker.drain(limit=1, after_outbox_id=rep1.next_after_outbox_id)
    assert rep2 == DrainReport(next_after_outbox_id=None)
    assert stub_book.rows[1].applied_at is None

    # Starting a fresh pass from 0 finds and applies row 1.
    rep3 = worker.drain(limit=1, after_outbox_id=0)
    assert rep3 == DrainReport(hold=KindReport(applied=1), next_after_outbox_id=1)
    assert stub_book.rows[1].applied_at is not None
    assert fake.balances["ws-k7"] == 1_000


@pytest.mark.parametrize("seed", [1, 2, 3, 4, 5])
def test_k8_fake_ledger_matches_store_auction_ledger_over_random_sequences(seed: int) -> None:
    """FakeLedger and StoreAuctionLedger(InMemoryStore()) agree on every step and balance."""
    rng = random.Random(seed)  # noqa: S311
    store = InMemoryStore()
    existing_names = ["ws-a", "ws-b", "ws-c"]
    starting = {"ws-a": 0, "ws-b": 500, "ws-c": 1_200}
    ws_ids = _make_store_workspaces(store, [(name, starting[name]) for name in existing_names])
    missing_ws = "ws-no-account"

    fake = FakeLedger(balances={ws_ids[name]: starting[name] for name in existing_names})
    real = StoreAuctionLedger(store)
    book_id = "0123456789ab"

    workspaces = [ws_ids[name] for name in existing_names] + [missing_ws]
    hold_events = [hold_event_id(book_id, f"ord-{i}") for i in range(12)]
    credit_events = [ledger_event_id(book_id, f"charge:g-{i}") for i in range(8)] + [
        ledger_event_id(book_id, f"release:ord-{i}") for i in range(8)
    ]
    all_events = hold_events + credit_events

    def _run_op(
        target: ledger_mod.AuctionLedger,
        op: str,
        ws_id: str,
        amount: int,
        event_id: str,
    ) -> tuple[str, Any]:
        try:
            if op == "hold":
                res = target.hold(
                    workspace_id=ws_id, amount_microdollars=amount, event_id=event_id
                )
                return ("ok", res)
            if op == "pay_provider":
                target.pay_provider(
                    workspace_id=ws_id, amount_microdollars=amount, event_id=event_id
                )
                return ("ok", None)
            target.release(workspace_id=ws_id, amount_microdollars=amount, event_id=event_id)
            return ("ok", None)
        except LedgerError as exc:
            return ("ledger_error", (exc.reason, exc.cause_type))
        except Exception as exc:
            return ("exc", (type(exc).__name__, str(exc)))

    for step in range(250):
        op = rng.choice(["hold", "hold", "pay_provider", "release", "top_up"])
        ws_id = rng.choice(workspaces)
        amount = rng.choice([0, 1, 50, 200, 500, 1_500])

        if op == "top_up":
            if amount == 0:
                amount = 100
            fake_err: tuple[str, str] | None = None
            real_err: tuple[str, str] | None = None
            try:
                fake.top_up(ws_id, amount)
            except Exception as exc:
                fake_err = (type(exc).__name__, str(exc))
            try:
                store.credit_workspace_once(ws_id, amount, f"topup-{seed}-{step}")
            except Exception as exc:
                real_err = (type(exc).__name__, str(exc))
            assert fake_err == real_err, f"step {step} top_up mismatch"
        else:
            # Mostly namespace-appropriate ids, plus occasional cross-operation reuse.
            if op == "hold":
                ev = rng.choice(hold_events) if rng.random() < 0.85 else rng.choice(all_events)
            else:
                ev = rng.choice(credit_events) if rng.random() < 0.85 else rng.choice(all_events)
            fake_out = _run_op(fake, op, ws_id, amount, ev)
            real_out = _run_op(real, op, ws_id, amount, ev)
            assert fake_out == real_out, (
                f"seed={seed} step={step} op={op} ws={ws_id} amt={amount} ev={ev}: "
                f"fake={fake_out!r} != real={real_out!r}"
            )

        for name in existing_names:
            real_ws = ws_ids[name]
            summary = live_credit_summary(real_ws, store=store)
            assert summary is not None
            assert fake.balance(real_ws) == summary["available"], (
                f"seed={seed} step={step} ws={name} balance mismatch"
            )


def test_t3_two_workers_drain_whole_order_lives_concurrently(env: LedgerEnv) -> None:
    """T3: Two workers race across holds, multi-provider charges (fee_bps=550), and releases."""
    store = InMemoryStore()
    start_balances = {
        "buyer-1": 100_000,
        "buyer-2": 100_000,
        "buyer-3": 100_000,
        "provider-1": 0,
        "provider-2": 0,
    }
    ws = _make_store_workspaces(store, list(start_balances.items()))

    book = env.book
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-t3-p1",
        grade="pro",
        owner=ws["provider-1"],
        provider="prov-t3-1",
        model="model-t3-1",
        limit_price=20_000_000,
        max_concurrency=2,
    )
    book.resume_offer("off-t3-p1")
    book.place_offer(
        offer_id="off-t3-p2",
        grade="pro",
        owner=ws["provider-2"],
        provider="prov-t3-2",
        model="model-t3-2",
        limit_price=30_000_000,
        max_concurrency=2,
    )
    book.resume_offer("off-t3-p2")

    order_specs = [
        ("ord-t3-1", ws["buyer-1"], 3, 50_000),
        ("ord-t3-2", ws["buyer-2"], 2, 50_000),
        ("ord-t3-3", ws["buyer-3"], 2, 50_000),
        ("ord-t3-4", ws["buyer-1"], 1, 25_000),
    ]
    for order_id, buyer_ws, qty, hold_amt in order_specs:
        book.place_order(
            order_id=order_id,
            grade="pro",
            owner=buyer_ws,
            batch_id=f"b-{order_id}",
            limit_price=50_000_000,
            quantity=qty,
            hold_microdollars=hold_amt,
            lifetime_seconds=3600,
        )

    pool_a = env.make_pool(max_size=4)
    pool_b = env.make_pool(max_size=4)
    all_reports: list[DrainReport] = []

    def drain_pair() -> None:
        barrier = threading.Barrier(2, timeout=HANG)
        results: list[DrainReport] = []
        errors: list[BaseException] = []
        lock = threading.Lock()

        def run_worker(pool: ConnectionPool[Any]) -> None:
            worker = AuctionLedgerWorker(AuctionBook(pool), StoreAuctionLedger(store))
            try:
                barrier.wait()
                rep = worker.drain(limit=100)
                with lock:
                    results.append(rep)
            except BaseException as exc:
                with lock:
                    errors.append(exc)

        t1 = threading.Thread(target=run_worker, args=(pool_a,))
        t2 = threading.Thread(target=run_worker, args=(pool_b,))
        t1.start()
        t2.start()
        t1.join(timeout=HANG)
        t2.join(timeout=HANG)
        assert not t1.is_alive() and not t2.is_alive()
        assert not errors, f"concurrent drain raised: {errors!r}"
        assert len(results) == 2
        for rep in results:
            assert rep.failed == 0
            assert rep.order_errors == 0
        all_reports.extend(results)

    # Non-round token counts with fee_bps=550 so fee rounding down is exercised.
    token_pairs = [
        (1_237, 419),
        (3_333, 777),
        (2_501, 613),
        (1_999, 503),
        (4_111, 229),
        (1_777, 311),
    ]
    token_idx = 0

    try:
        # Phase 1: race both workers on all holds.
        drain_pair()
        for order_id, _, _, _ in order_specs:
            o = book.get_order(order_id)
            assert o is not None and o.state.status is OrderStatus.NEW

        # Phase 2: Round 1 grants across both providers, settle with fee_bps=550, race drain.
        r1 = book.run_round("pro")
        assert len(r1.grants) >= 2
        claimed1 = book.claim_grants("gw-t3", limit=20)
        assert len(claimed1) == len(r1.grants)
        for grant in claimed1:
            in_tok, out_tok = token_pairs[token_idx % len(token_pairs)]
            token_idx += 1
            book.settle_grant(
                grant.grant_id,
                "gw-t3",
                delivered_quantity=grant.quantity,
                input_tokens=in_tok,
                output_tokens=out_tok,
                fee_bps=550,
            )
        drain_pair()

        # Phase 3: Round 2 grants, settle with fee_bps=550, cancel remaining open qty, race drain.
        r2 = book.run_round("pro")
        claimed2 = book.claim_grants("gw-t3", limit=20)
        assert len(claimed2) == len(r2.grants)
        for idx, grant in enumerate(claimed2):
            in_tok, out_tok = token_pairs[token_idx % len(token_pairs)]
            token_idx += 1
            delivered = max(1, grant.quantity - 1) if idx == 0 and grant.quantity > 1 else grant.quantity
            book.settle_grant(
                grant.grant_id,
                "gw-t3",
                delivered_quantity=delivered,
                input_tokens=in_tok,
                output_tokens=out_tok,
                fee_bps=550,
            )
        for order_id, _, _, _ in order_specs:
            o = book.get_order(order_id)
            if o is not None and not o.state.is_final:
                book.cancel_order(order_id)

        while book.pending_ledger_instructions():
            drain_pair()
    finally:
        pool_a.close()
        pool_b.close()

    assert book.pending_ledger_instructions() == ()
    assert all(r.failed == 0 and r.order_errors == 0 for r in all_reports)

    charges_by_buyer: dict[str, int] = {ws["buyer-1"]: 0, ws["buyer-2"]: 0, ws["buyer-3"]: 0}
    shares_by_provider: dict[str, int] = {ws["provider-1"]: 0, ws["provider-2"]: 0}
    total_fees = 0
    saw_fee_rounding = False

    for order_id, buyer_ws, _, _ in order_specs:
        order = book.get_order(order_id)
        assert order is not None and order.state.is_final
        rows = book.list_order_outbox(order_id)
        assert rows and all(row.applied_at is not None for row in rows)
        for row in rows:
            if row.kind is OutboxKind.CHARGE:
                assert row.grant_id is not None
                grant = book.get_grant(row.grant_id)
                assert grant is not None
                charges_by_buyer[buyer_ws] += row.amount_microdollars
                shares_by_provider[grant.seller] += row.provider_microdollars
                total_fees += row.fee_microdollars
                if (row.amount_microdollars * 550) % 10_000 != 0:
                    saw_fee_rounding = True

    assert total_fees > 0
    assert saw_fee_rounding, "expected at least one charge where fee_bps=550 rounded down"
    assert shares_by_provider[ws["provider-1"]] > 0
    assert shares_by_provider[ws["provider-2"]] > 0

    total_buyer_drop = 0
    for buyer_key in ("buyer-1", "buyer-2", "buyer-3"):
        b_ws = ws[buyer_key]
        summary = live_credit_summary(b_ws, store=store)
        assert summary is not None
        drop = start_balances[buyer_key] - int(summary["available"])
        assert drop == charges_by_buyer[b_ws]
        total_buyer_drop += drop

    total_provider_gain = 0
    for provider_key in ("provider-1", "provider-2"):
        p_ws = ws[provider_key]
        summary = live_credit_summary(p_ws, store=store)
        assert summary is not None
        gain = int(summary["available"]) - start_balances[provider_key]
        assert gain == shares_by_provider[p_ws]
        total_provider_gain += gain

    assert total_buyer_drop - total_provider_gain == total_fees
    env.assert_invariants()


class _OverlapGateStore:
    """CreditStore proxy that blocks a worker inside a chosen store call until released."""

    def __init__(
        self,
        inner: InMemoryStore,
        *,
        worker_name: str,
        gate_op: str,
        arrived: threading.Event,
        release: threading.Event,
        reached_gate: list[str],
        calls: list[tuple[str, str, int, str, Any]],
        lock: threading.Lock,
        timeout_seconds: float = 30.0,
    ) -> None:
        self._inner = inner
        self._worker_name = worker_name
        self._gate_op = gate_op
        self._arrived = arrived
        self._release = release
        self._reached_gate = reached_gate
        self._calls = calls
        self._lock = lock
        self._timeout = timeout_seconds

    def debit_workspace_guarded(
        self,
        workspace_id: str,
        amount_microdollars: int,
        event_id: str,
        *,
        kind: str,
        remember_refusal: bool = False,
    ) -> str:
        if self._gate_op == "debit":
            with self._lock:
                self._reached_gate.append(self._worker_name)
            self._arrived.set()
            assert self._release.wait(timeout=self._timeout), (
                f"worker {self._worker_name} timed out waiting inside debit_workspace_guarded"
            )
        result = self._inner.debit_workspace_guarded(
            workspace_id,
            amount_microdollars,
            event_id,
            kind=kind,
            remember_refusal=remember_refusal,
        )
        with self._lock:
            self._calls.append(("debit", workspace_id, amount_microdollars, event_id, result))
        return result

    def credit_workspace_once(
        self,
        workspace_id: str,
        amount_microdollars: int,
        event_id: str,
    ) -> bool:
        if self._gate_op == "credit":
            with self._lock:
                self._reached_gate.append(self._worker_name)
            self._arrived.set()
            assert self._release.wait(timeout=self._timeout), (
                f"worker {self._worker_name} timed out waiting inside credit_workspace_once"
            )
        result = self._inner.credit_workspace_once(workspace_id, amount_microdollars, event_id)
        with self._lock:
            self._calls.append(("credit", workspace_id, amount_microdollars, event_id, result))
        return result


def _run_forced_overlap_pair(
    env: LedgerEnv,
    store: InMemoryStore,
    *,
    order_id: str,
    target_outbox_id: int,
    gate_op: str,
) -> tuple[dict[str, DrainReport], list[tuple[str, str, int, str, Any]]]:
    """Run two workers on separate pools, forcing both inside ``gate_op`` simultaneously."""
    arrived_a = threading.Event()
    arrived_b = threading.Event()
    release_both = threading.Event()
    reached_gate: list[str] = []
    store_calls: list[tuple[str, str, int, str, Any]] = []
    reports: dict[str, DrainReport] = {}
    errors: list[tuple[str, BaseException]] = []
    lock = threading.Lock()

    pool_a = env.make_pool(max_size=3)
    pool_b = env.make_pool(max_size=3)
    store_a = _OverlapGateStore(
        store,
        worker_name="A",
        gate_op=gate_op,
        arrived=arrived_a,
        release=release_both,
        reached_gate=reached_gate,
        calls=store_calls,
        lock=lock,
    )
    store_b = _OverlapGateStore(
        store,
        worker_name="B",
        gate_op=gate_op,
        arrived=arrived_b,
        release=release_both,
        reached_gate=reached_gate,
        calls=store_calls,
        lock=lock,
    )

    def run_worker(
        name: str,
        pool: ConnectionPool[Any],
        gated_store: _OverlapGateStore,
        arrived: threading.Event,
    ) -> None:
        try:
            worker = AuctionLedgerWorker(AuctionBook(pool), StoreAuctionLedger(gated_store))
            rep = worker.drain()
            with lock:
                reports[name] = rep
        except BaseException as exc:
            with lock:
                errors.append((name, exc))
        finally:
            arrived.set()

    t_a = threading.Thread(target=run_worker, args=("A", pool_a, store_a, arrived_a))
    t_b = threading.Thread(target=run_worker, args=("B", pool_b, store_b, arrived_b))
    t_a.start()
    t_b.start()
    try:
        assert arrived_a.wait(timeout=HANG), "worker A never reached the ledger gate"
        assert arrived_b.wait(timeout=HANG), "worker B never reached the ledger gate"
        with lock:
            arrived_workers = sorted(reached_gate)
            early_errors = list(errors)
        assert not early_errors, f"worker raised before gate release: {early_errors!r}"
        assert arrived_workers == ["A", "B"], (
            f"expected both workers inside {gate_op} simultaneously, got {arrived_workers!r}"
        )
        # Neither worker may mark the outbox row applied before the ledger call returns.
        mid_row = next(
            row
            for row in env.book.list_order_outbox(order_id)
            if row.outbox_id == target_outbox_id
        )
        assert mid_row.applied_at is None
    finally:
        release_both.set()
        t_a.join(timeout=HANG)
        t_b.join(timeout=HANG)
        pool_a.close()
        pool_b.close()

    assert not t_a.is_alive() and not t_b.is_alive()
    assert not errors, f"concurrent workers raised: {errors!r}"
    return reports, store_calls


def test_forced_overlap_two_workers_on_same_hold(env: LedgerEnv) -> None:
    """Two workers enter StoreAuctionLedger.hold for the same order simultaneously."""
    store = InMemoryStore()
    ws = _make_store_workspaces(store, [("buyer", 5_000)])
    ws_buyer = ws["buyer"]

    book = env.book
    bid = book.book_id()
    book.add_grade("pro")
    book.place_order(
        order_id="ord-overlap-hold",
        grade="pro",
        owner=ws_buyer,
        batch_id="b-overlap-hold",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=1_000,
        lifetime_seconds=3600,
    )
    pending = book.pending_ledger_instructions(order_id="ord-overlap-hold")
    assert len(pending) == 1 and pending[0].kind is OutboxKind.HOLD
    hold_row = pending[0]
    hold_ev = hold_event_id(bid, "ord-overlap-hold")

    reports, store_calls = _run_forced_overlap_pair(
        env,
        store,
        order_id="ord-overlap-hold",
        target_outbox_id=hold_row.outbox_id,
        gate_op="debit",
    )

    assert reports == {
        "A": DrainReport(hold=KindReport(applied=1)),
        "B": DrainReport(hold=KindReport(applied=1)),
    }
    assert [(op, ws_id, amt, ev) for op, ws_id, amt, ev, _ in store_calls] == [
        ("debit", ws_buyer, 1_000, hold_ev),
        ("debit", ws_buyer, 1_000, hold_ev),
    ]
    assert sorted(result for *_, result in store_calls) == ["accepted", "duplicate"]

    summary = live_credit_summary(ws_buyer, store=store)
    assert summary is not None and summary["available"] == 4_000 and summary["total_credits"] == 4_000
    assert [(m.kind, m.amount_microdollars, m.movement_id) for m in store.list_credit_movements(ws_buyer)] == [
        (AUCTION_HOLD_KIND, -1_000, hold_ev)
    ]
    outbox = book.list_order_outbox("ord-overlap-hold")
    assert len(outbox) == 1
    assert outbox[0].outbox_id == hold_row.outbox_id
    assert outbox[0].applied_at is not None and outbox[0].refused is False
    assert book.pending_ledger_instructions(order_id="ord-overlap-hold") == ()
    order = book.get_order("ord-overlap-hold")
    assert order is not None and order.state.status is OrderStatus.NEW
    env.assert_invariants()


def test_forced_overlap_two_workers_on_same_charge(env: LedgerEnv) -> None:
    """Two workers enter StoreAuctionLedger.pay_provider for the same grant simultaneously."""
    store = InMemoryStore()
    ws = _make_store_workspaces(store, [("buyer", 50_000), ("seller", 0)])
    ws_buyer, ws_seller = ws["buyer"], ws["seller"]

    book = env.book
    bid = book.book_id()
    _setup_grade_and_offer(book, seller=ws_seller, limit_price=30_000_000, max_concurrency=1)
    book.place_order(
        order_id="ord-overlap-charge",
        grade="pro",
        owner=ws_buyer,
        batch_id="b-overlap-charge",
        limit_price=50_000_000,
        quantity=2,
        hold_microdollars=50_000,
        lifetime_seconds=3600,
    )
    setup_worker = AuctionLedgerWorker(book, StoreAuctionLedger(store))
    assert setup_worker.apply("ord-overlap-charge") == DrainReport(hold=KindReport(applied=1))

    book.run_round("pro")
    grant = book.claim_grants("gw-overlap", limit=1)[0]
    settled = book.settle_grant(
        grant.grant_id,
        "gw-overlap",
        delivered_quantity=1,
        input_tokens=10_000,
        output_tokens=1_000,
        fee_bps=550,
    )
    provider_share, _fee = split_fee(settled.charged_microdollars, 550)
    assert provider_share > 0

    pending = book.pending_ledger_instructions(order_id="ord-overlap-charge")
    assert len(pending) == 1 and pending[0].kind is OutboxKind.CHARGE
    charge_row = pending[0]
    assert charge_row.provider_microdollars == provider_share
    charge_ev = ledger_event_id(bid, f"charge:{grant.grant_id}")

    reports, store_calls = _run_forced_overlap_pair(
        env,
        store,
        order_id="ord-overlap-charge",
        target_outbox_id=charge_row.outbox_id,
        gate_op="credit",
    )

    assert reports == {
        "A": DrainReport(charge=KindReport(applied=1)),
        "B": DrainReport(charge=KindReport(applied=1)),
    }
    assert [(op, ws_id, amt, ev) for op, ws_id, amt, ev, _ in store_calls] == [
        ("credit", ws_seller, provider_share, charge_ev),
        ("credit", ws_seller, provider_share, charge_ev),
    ]
    assert sorted(result for *_, result in store_calls) == [False, True]

    seller_summary = live_credit_summary(ws_seller, store=store)
    buyer_summary = live_credit_summary(ws_buyer, store=store)
    assert seller_summary is not None and seller_summary["available"] == provider_share
    assert buyer_summary is not None and buyer_summary["available"] == 0
    outbox = book.list_order_outbox("ord-overlap-charge")
    final_charge = next(row for row in outbox if row.outbox_id == charge_row.outbox_id)
    assert final_charge.applied_at is not None
    assert book.pending_ledger_instructions(order_id="ord-overlap-charge") == ()
    env.assert_invariants()


def test_forced_overlap_two_workers_on_same_release(env: LedgerEnv) -> None:
    """Two workers enter StoreAuctionLedger.release for the same order simultaneously."""
    store = InMemoryStore()
    ws = _make_store_workspaces(store, [("buyer", 50_000), ("seller", 0)])
    ws_buyer, ws_seller = ws["buyer"], ws["seller"]

    book = env.book
    bid = book.book_id()
    _setup_grade_and_offer(book, seller=ws_seller, limit_price=30_000_000, max_concurrency=1)
    book.place_order(
        order_id="ord-overlap-release",
        grade="pro",
        owner=ws_buyer,
        batch_id="b-overlap-release",
        limit_price=50_000_000,
        quantity=2,
        hold_microdollars=50_000,
        lifetime_seconds=3600,
    )
    setup_worker = AuctionLedgerWorker(book, StoreAuctionLedger(store))
    assert setup_worker.apply("ord-overlap-release") == DrainReport(hold=KindReport(applied=1))

    book.run_round("pro")
    grant = book.claim_grants("gw-overlap", limit=1)[0]
    settled = book.settle_grant(
        grant.grant_id,
        "gw-overlap",
        delivered_quantity=1,
        input_tokens=10_000,
        output_tokens=1_000,
        fee_bps=550,
    )
    assert setup_worker.apply("ord-overlap-release") == DrainReport(charge=KindReport(applied=1))
    provider_share, _fee = split_fee(settled.charged_microdollars, 550)

    book.cancel_order("ord-overlap-release")
    pending = book.pending_ledger_instructions(order_id="ord-overlap-release")
    assert len(pending) == 1 and pending[0].kind is OutboxKind.RELEASE
    release_row = pending[0]
    release_amount = 50_000 - settled.charged_microdollars
    assert release_row.amount_microdollars == release_amount and release_amount > 0
    release_ev = ledger_event_id(bid, "release:ord-overlap-release")

    reports, store_calls = _run_forced_overlap_pair(
        env,
        store,
        order_id="ord-overlap-release",
        target_outbox_id=release_row.outbox_id,
        gate_op="credit",
    )

    assert reports == {
        "A": DrainReport(release=KindReport(applied=1)),
        "B": DrainReport(release=KindReport(applied=1)),
    }
    assert [(op, ws_id, amt, ev) for op, ws_id, amt, ev, _ in store_calls] == [
        ("credit", ws_buyer, release_amount, release_ev),
        ("credit", ws_buyer, release_amount, release_ev),
    ]
    assert sorted(result for *_, result in store_calls) == [False, True]

    buyer_summary = live_credit_summary(ws_buyer, store=store)
    seller_summary = live_credit_summary(ws_seller, store=store)
    assert buyer_summary is not None and buyer_summary["available"] == release_amount
    assert seller_summary is not None and seller_summary["available"] == provider_share
    outbox = book.list_order_outbox("ord-overlap-release")
    final_release = next(row for row in outbox if row.outbox_id == release_row.outbox_id)
    assert final_release.applied_at is not None
    assert book.pending_ledger_instructions(order_id="ord-overlap-release") == ()
    env.assert_invariants()


# --- Settlements that charge nothing, and how long an event id can get -------


class _RecordingStore:
    """The in-memory credit store, recording every call the worker makes on it."""

    def __init__(self, inner: InMemoryStore) -> None:
        self._inner = inner
        self.calls: list[tuple[str, str, int, str]] = []

    def debit_workspace_guarded(
        self,
        workspace_id: str,
        amount_microdollars: int,
        event_id: str,
        *,
        kind: str,
        remember_refusal: bool = False,
    ) -> str:
        self.calls.append(("debit", workspace_id, amount_microdollars, event_id))
        return self._inner.debit_workspace_guarded(
            workspace_id,
            amount_microdollars,
            event_id,
            kind=kind,
            remember_refusal=remember_refusal,
        )

    def credit_workspace_once(
        self, workspace_id: str, amount_microdollars: int, event_id: str
    ) -> bool:
        self.calls.append(("credit", workspace_id, amount_microdollars, event_id))
        return self._inner.credit_workspace_once(workspace_id, amount_microdollars, event_id)


def _available(store: InMemoryStore, workspace_id: str) -> int:
    summary = live_credit_summary(workspace_id, store=store)
    assert summary is not None
    return int(summary["available"])


def _funded_order_with_one_claimed_grant(
    env: LedgerEnv,
    worker: AuctionLedgerWorker,
    *,
    order_id: str,
    buyer: str,
    seller: str,
    quantity: int,
    hold_microdollars: int,
) -> Grant:
    """One live offer, one order whose hold the worker takes, one claimed grant for all of it."""
    book = env.book
    _setup_grade_and_offer(book, seller=seller, limit_price=30_000_000, max_concurrency=quantity)
    book.place_order(
        order_id=order_id,
        grade="pro",
        owner=buyer,
        batch_id=f"b-{order_id}",
        limit_price=50_000_000,
        quantity=quantity,
        hold_microdollars=hold_microdollars,
        lifetime_seconds=3600,
    )
    assert worker.apply(order_id) == DrainReport(hold=KindReport(applied=1))
    book.run_round("pro")
    (grant,) = book.claim_grants("gw-1", limit=10)
    assert grant.quantity == quantity
    return grant


def test_a_grant_settled_with_no_tokens_pays_nobody_and_the_whole_hold_goes_back(
    env: LedgerEnv,
) -> None:
    """Requests the provider refused as invalid are delivered work with no tokens.

    The book writes no charge row for them, so the worker has no charge to
    apply and never calls the store with a zero amount: the only two calls are
    the hold and the release of the whole hold. A second pass does nothing.
    """
    store = InMemoryStore()
    ws = _make_store_workspaces(store, [("buyer", 5_000), ("seller", 0)])
    recording = _RecordingStore(store)
    book = env.book
    book_id = book.book_id()
    worker = AuctionLedgerWorker(book, StoreAuctionLedger(recording))
    grant = _funded_order_with_one_claimed_grant(
        env,
        worker,
        order_id="ord-zero",
        buyer=ws["buyer"],
        seller=ws["seller"],
        quantity=3,
        hold_microdollars=1_000,
    )
    assert _available(store, ws["buyer"]) == 4_000

    settled = book.settle_grant(
        grant.grant_id, "gw-1", delivered_quantity=3, input_tokens=0, output_tokens=0, fee_bps=550
    )

    assert settled.charged_microdollars == 0
    order = book.get_order("ord-zero")
    assert order is not None
    assert order.state.status is OrderStatus.FILLED
    assert order.charged_microdollars == 0
    assert [row.kind for row in book.list_order_outbox("ord-zero")] == [
        OutboxKind.HOLD,
        OutboxKind.RELEASE,
    ]

    assert worker.apply("ord-zero") == DrainReport(release=KindReport(applied=1))

    assert recording.calls == [
        ("debit", ws["buyer"], 1_000, hold_event_id(book_id, "ord-zero")),
        ("credit", ws["buyer"], 1_000, ledger_event_id(book_id, "release:ord-zero")),
    ]
    assert _available(store, ws["buyer"]) == 5_000
    assert _available(store, ws["seller"]) == 0
    assert book.pending_ledger_instructions(order_id="ord-zero") == ()

    assert worker.apply("ord-zero") == DrainReport()
    assert worker.drain() == DrainReport()
    assert len(recording.calls) == 2
    assert _available(store, ws["buyer"]) == 5_000
    env.assert_invariants()


def test_an_order_that_ends_with_nothing_charged_gets_its_whole_hold_back(
    env: LedgerEnv,
) -> None:
    """Part of a grant delivered with no tokens, the rest handed back, then the order canceled.

    Nothing is owed while the order is still open; once it is canceled the
    release is the whole hold, and the provider is never paid.
    """
    store = InMemoryStore()
    ws = _make_store_workspaces(store, [("buyer", 5_000), ("seller", 0)])
    recording = _RecordingStore(store)
    book = env.book
    book_id = book.book_id()
    worker = AuctionLedgerWorker(book, StoreAuctionLedger(recording))
    grant = _funded_order_with_one_claimed_grant(
        env,
        worker,
        order_id="ord-part",
        buyer=ws["buyer"],
        seller=ws["seller"],
        quantity=3,
        hold_microdollars=1_000,
    )

    book.settle_grant(
        grant.grant_id, "gw-1", delivered_quantity=2, input_tokens=0, output_tokens=0, fee_bps=550
    )

    order = book.get_order("ord-part")
    assert order is not None
    assert order.state.status is OrderStatus.PARTIALLY_FILLED
    assert (order.state.open, order.state.granted, order.state.done) == (1, 0, 2)
    assert worker.apply("ord-part") == DrainReport()
    assert len(recording.calls) == 1

    canceled = book.cancel_order("ord-part")
    assert canceled.state.is_final
    assert canceled.charged_microdollars == 0

    assert worker.apply("ord-part") == DrainReport(release=KindReport(applied=1))
    assert recording.calls == [
        ("debit", ws["buyer"], 1_000, hold_event_id(book_id, "ord-part")),
        ("credit", ws["buyer"], 1_000, ledger_event_id(book_id, "release:ord-part")),
    ]
    assert _available(store, ws["buyer"]) == 5_000
    assert _available(store, ws["seller"]) == 0
    assert worker.drain() == DrainReport()
    assert len(recording.calls) == 2
    env.assert_invariants()


# The columns an auction event id is written to, by backend. The hold's debit
# writes a credit movement and a once-only marker under the event id; a credit
# (the provider's pay, the release) writes a once-only marker and a trust event.
_HOLD_ID_COLUMNS = (("tr_credit_movement", "movement_id"), ("tr_entities", "id"))
_CREDIT_ID_COLUMNS = (("tr_trust_event", "event_id"), ("tr_entities", "id"))


def _spanner_string_width(table: str, column: str) -> int:
    """The declared width of a STRING column in the Spanner schema the service is deployed with."""
    creates = [s for s in SPANNER_DDL if re.match(rf"CREATE TABLE {table}\s*\(", s)]
    assert len(creates) == 1, f"expected one CREATE TABLE {table}, found {len(creates)}"
    altered = [
        s for s in SPANNER_DDL if re.match(rf"ALTER TABLE {table}\s+ALTER COLUMN\s+{column}\b", s)
    ]
    assert altered == [], f"{table}.{column} is altered later; read the width from there too"
    widths = re.findall(rf"[(,]\s*{column} STRING\((\d+)\)", creates[0])
    assert len(widths) == 1, f"expected one {table}.{column} STRING(n), found {widths}"
    return int(widths[0])


def _postgres_column_type(table: str, column: str) -> str:
    """The declared type of a column in the PostgreSQL store's schema file."""
    schema = (
        Path(__file__).resolve().parents[1] / "src" / "trusted_router" / "storage_postgres_schema.sql"
    ).read_text(encoding="utf-8")
    bodies = re.findall(rf"CREATE TABLE IF NOT EXISTS {table} \((.*?)\n\);", schema, re.S)
    assert len(bodies) == 1, f"expected one CREATE TABLE {table}, found {len(bodies)}"
    types = re.findall(rf"^\s+{column}\s+(\w+(?:\(\d+\))?)", bodies[0], re.M)
    assert len(types) == 1, f"expected one {table}.{column}, found {types}"
    return types[0]


def test_the_event_id_bound_is_the_narrowest_ledger_column_of_any_backend() -> None:
    """Spanner declares widths; PostgreSQL uses unbounded text; the in-memory store has no limit."""
    columns = sorted(set(_HOLD_ID_COLUMNS) | set(_CREDIT_ID_COLUMNS))
    spanner = {(t, c): _spanner_string_width(t, c) for t, c in columns}
    assert spanner == {
        ("tr_credit_movement", "movement_id"): 160,
        ("tr_entities", "id"): 512,
        ("tr_trust_event", "event_id"): 255,
    }
    assert {(t, c): _postgres_column_type(t, c) for t, c in columns} == dict.fromkeys(
        columns, "TEXT"
    )
    assert min(spanner.values()) == MAX_LEDGER_EVENT_ID_CHARS


def test_the_longest_event_id_of_every_kind_fits_every_backends_column(env: LedgerEnv) -> None:
    """An order id at its bound gives the longest hold, charge and release ids the worker can send.

    The ids are the ones the worker really passes to the store, not ones built
    here, and each is measured against the columns it is written to.
    """
    store = InMemoryStore()
    ws = _make_store_workspaces(store, [("buyer", 100_000), ("seller", 0)])
    recording = _RecordingStore(store)
    book = env.book
    book_id = book.book_id()
    worker = AuctionLedgerWorker(book, StoreAuctionLedger(recording))
    order_id = "o" * MAX_ORDER_ID_BYTES
    grant = _funded_order_with_one_claimed_grant(
        env,
        worker,
        order_id=order_id,
        buyer=ws["buyer"],
        seller=ws["seller"],
        quantity=1,
        hold_microdollars=50_000,
    )
    # A grant id has a fixed width: the round number and the fill number are zero
    # padded and the random part is thirty-two hexadecimal characters.
    assert re.fullmatch(r"grant-\d{19}-\d{7}-[0-9a-f]{32}", grant.grant_id)
    settled = book.settle_grant(
        grant.grant_id,
        "gw-1",
        delivered_quantity=1,
        input_tokens=10_001,
        output_tokens=1_001,
        fee_bps=550,
    )
    assert 0 < settled.charged_microdollars < 50_000
    assert worker.apply(order_id) == DrainReport(
        charge=KindReport(applied=1), release=KindReport(applied=1)
    )

    (hold_call, charge_call, release_call) = recording.calls
    assert (hold_call[0], charge_call[0], release_call[0]) == ("debit", "credit", "credit")
    hold_id, charge_id, release_id = hold_call[3], charge_call[3], release_call[3]
    assert hold_id == f"auction_hold:{book_id}:{order_id}"
    assert charge_id == f"auction:{book_id}:charge:{grant.grant_id}"
    assert release_id == f"auction:{book_id}:release:{order_id}"
    assert (len(hold_id), len(charge_id), len(release_id)) == (154, 94, 157)

    for event_id, columns in (
        (hold_id, _HOLD_ID_COLUMNS),
        (charge_id, _CREDIT_ID_COLUMNS),
        (release_id, _CREDIT_ID_COLUMNS),
    ):
        assert len(event_id) <= MAX_LEDGER_EVENT_ID_CHARS
        for table, column in columns:
            assert len(event_id) <= _spanner_string_width(table, column), (event_id, table, column)
            assert _postgres_column_type(table, column) == "TEXT"


def test_a_restored_database_whose_round_counter_went_back_still_pays_its_new_grants(
    pg_dsn: str,
    admin_conn: psycopg.Connection[Any],
) -> None:
    """A database restored to an earlier moment keeps its identity and numbers its rounds again.

    The second schema stands for the first one restored to a moment before its
    first round. It is made to carry the first schema's identity (the trigger
    that forbids that is switched off for one statement, which only a test
    does), so its first grant gets the round number and the fill number of a
    grant the ledger has already paid. Its order is a new one, as a caller's
    order id always must be. The new grant's provider is paid all the same: the
    random part of the grant's id keeps its payment's event id apart from the
    lost grant's.
    """
    store = InMemoryStore()
    ws = _make_store_workspaces(store, [("buyer", 200_000), ("seller", 0)])
    recording = _RecordingStore(store)
    ledger = StoreAuctionLedger(recording)

    before = _create_env(pg_dsn, admin_conn)
    after = _create_env(pg_dsn, admin_conn)
    try:
        book_id = before.book.book_id()
        assert after.book.book_id() != book_id
        with after.pool.connection() as conn, conn.transaction():
            conn.execute(
                "ALTER TABLE auction_book_identity DISABLE TRIGGER auction_book_identity_immutable"
            )
            conn.execute("UPDATE auction_book_identity SET book_id = %s", [book_id])
            conn.execute(
                "ALTER TABLE auction_book_identity ENABLE TRIGGER auction_book_identity_immutable"
            )
        assert after.book.book_id() == book_id

        grant_ids: list[str] = []
        charges: list[int] = []
        for cur_env, order_id in ((before, "ord-before"), (after, "ord-after")):
            worker = AuctionLedgerWorker(cur_env.book, ledger)
            grant = _funded_order_with_one_claimed_grant(
                cur_env,
                worker,
                order_id=order_id,
                buyer=ws["buyer"],
                seller=ws["seller"],
                quantity=1,
                hold_microdollars=20_000,
            )
            grant_ids.append(grant.grant_id)
            settled = cur_env.book.settle_grant(
                grant.grant_id,
                "gw-1",
                delivered_quantity=1,
                input_tokens=10_001,
                output_tokens=1_001,
                fee_bps=550,
            )
            assert 0 < settled.charged_microdollars < 20_000
            charges.append(settled.charged_microdollars)
            assert worker.apply(order_id) == DrainReport(
                charge=KindReport(applied=1), release=KindReport(applied=1)
            )
            cur_env.assert_invariants()

        # The same round number and fill number in both, under one identity.
        assert grant_ids[0][:33] == grant_ids[1][:33] == "grant-0000000000000000001-0000000"
        assert grant_ids[0] != grant_ids[1]
        assert charges[0] == charges[1]
        provider_share, _fee = split_fee(charges[0], 550)
        assert provider_share > 0
        payments = [call for call in recording.calls if call[1] == ws["seller"]]
        assert payments == [
            ("credit", ws["seller"], provider_share, f"auction:{book_id}:charge:{grant_ids[0]}"),
            ("credit", ws["seller"], provider_share, f"auction:{book_id}:charge:{grant_ids[1]}"),
        ]
        # Both providers' payments reached the balance; neither was taken for the other.
        assert _available(store, ws["seller"]) == 2 * provider_share
        assert _available(store, ws["buyer"]) == 200_000 - charges[0] - charges[1]
    finally:
        _destroy_env(before)
        _destroy_env(after)


def test_an_order_that_existed_at_the_restored_moment_is_charged_again_and_released_once(
    pg_dsn: str,
    admin_conn: psycopg.Connection[Any],
) -> None:
    """What a restored book does if it carries on without being reconciled, which it must not.

    The second schema stands for the first one restored to the moment after an
    order's hold was taken and before its first round: the same identity and
    the same order. In the lost history the order was charged and the rest of
    its hold returned. The restored order clears again. Its hold is answered
    from the ledger's memory, so the buyer is not debited twice. Its new grant
    has a new id, so that provider is paid as well. Its release has the event
    id of the release the ledger already applied, so nothing moves, and the
    row is marked applied all the same. The buyer is debited the hold once and
    gets one release; both grants' providers are paid; the platform bears the
    second charge; nothing is left pending. This is why the operating rule in
    the design document exists: a restored book is reconciled with the ledger
    by hand before the market is switched on again.
    """
    hold = 20_000
    store = InMemoryStore()
    ws = _make_store_workspaces(store, [("buyer", 200_000), ("seller", 0)])
    recording = _RecordingStore(store)
    ledger = StoreAuctionLedger(recording)

    lost = _create_env(pg_dsn, admin_conn)
    restored = _create_env(pg_dsn, admin_conn)
    try:
        book_id = lost.book.book_id()
        with restored.pool.connection() as conn, conn.transaction():
            conn.execute(
                "ALTER TABLE auction_book_identity DISABLE TRIGGER auction_book_identity_immutable"
            )
            conn.execute("UPDATE auction_book_identity SET book_id = %s", [book_id])
            conn.execute(
                "ALTER TABLE auction_book_identity ENABLE TRIGGER auction_book_identity_immutable"
            )
        assert restored.book.book_id() == book_id

        charges: list[int] = []
        for cur_env, tokens in ((lost, (10_001, 1_001)), (restored, (20_001, 2_001))):
            worker = AuctionLedgerWorker(cur_env.book, ledger)
            # In the restored book this is the order's hold again: the ledger answers that
            # it is already made, and the worker records it as accepted.
            grant = _funded_order_with_one_claimed_grant(
                cur_env,
                worker,
                order_id="ord-kept",
                buyer=ws["buyer"],
                seller=ws["seller"],
                quantity=1,
                hold_microdollars=hold,
            )
            settled = cur_env.book.settle_grant(
                grant.grant_id,
                "gw-1",
                delivered_quantity=1,
                input_tokens=tokens[0],
                output_tokens=tokens[1],
                fee_bps=550,
            )
            charges.append(settled.charged_microdollars)
            assert worker.apply("ord-kept") == DrainReport(
                charge=KindReport(applied=1), release=KindReport(applied=1)
            )
            assert cur_env.book.pending_ledger_instructions(order_id="ord-kept") == ()
            cur_env.assert_invariants()

        first_charge, second_charge = charges
        assert 0 < first_charge < second_charge < hold
        first_share, _ = split_fee(first_charge, 550)
        second_share, _ = split_fee(second_charge, 550)
        hold_id = f"auction_hold:{book_id}:ord-kept"
        release_id = f"auction:{book_id}:release:ord-kept"
        buyer_calls = [call for call in recording.calls if call[1] == ws["buyer"]]
        assert buyer_calls == [
            ("debit", ws["buyer"], hold, hold_id),
            ("credit", ws["buyer"], hold - first_charge, release_id),
            ("debit", ws["buyer"], hold, hold_id),
            ("credit", ws["buyer"], hold - second_charge, release_id),
        ]
        # One debit and one release reached the buyer's balance: the first of each.
        assert _available(store, ws["buyer"]) == 200_000 - first_charge
        assert len(store.list_credit_movements(ws["buyer"])) == 1
        # Both providers' proceeds were paid.
        assert _available(store, ws["seller"]) == first_share + second_share
        # So both charges and the first release left a hold that held less than their sum
        # by the second charge: that is the platform's loss.
    finally:
        _destroy_env(lost)
        _destroy_env(restored)


def test_apply_order_stops_if_book_repeats_same_outbox_id() -> None:
    """The handled_outbox_ids guard prevents an infinite loop if a book repeats an outbox_id."""
    hold_row = _pure_instr(1, OutboxKind.HOLD, order_id="ord-loop", amount_microdollars=500)
    order = _pure_order(order_id="ord-loop", hold_microdollars=500)

    class RepeatingPendingBook:
        def __init__(self) -> None:
            self.pending_reads = 0
            self.record_calls = 0

        def book_id(self) -> str:
            return TEST_BOOK_ID

        def pending_ledger_instructions(
            self, *, limit: int = 100, order_id: str | None = None, after_outbox_id: int = 0
        ) -> tuple[LedgerInstruction, ...]:
            self.pending_reads += 1
            if self.pending_reads > 2:
                raise AssertionError("worker looped instead of stopping on repeated outbox_id")
            return (hold_row,)

        def get_order(self, order_id: str) -> Order | None:
            return order

        def get_grant(self, grant_id: str) -> Grant | None:
            return None

        def list_order_outbox(self, order_id: str) -> tuple[LedgerInstruction, ...]:
            return (hold_row,)

        def record_hold_result(self, order_id: str, *, refused: bool = False) -> Order:
            self.record_calls += 1
            return order

        def mark_ledger_instruction_applied(self, outbox_id: int) -> LedgerInstruction:
            raise AssertionError("not expected")

    stub = RepeatingPendingBook()
    fake = FakeLedger(balances={"ws-buyer": 1_000})
    rep = AuctionLedgerWorker(stub, fake).apply("ord-loop")
    assert rep == DrainReport(hold=KindReport(applied=1))
    assert stub.pending_reads == 2
    assert stub.record_calls == 1
    assert fake.balance("ws-buyer") == 500


@pytest.mark.parametrize("bad_order_id", ["", None, 123], ids=["empty", "none", "int"])
def test_worker_apply_rejects_invalid_order_id_before_reading_book(bad_order_id: Any) -> None:
    class NeverCalledBook:
        def book_id(self) -> str:
            raise AssertionError("book_id must not be called for invalid order_id")

        def pending_ledger_instructions(
            self, *, limit: int = 100, order_id: str | None = None, after_outbox_id: int = 0
        ) -> tuple[LedgerInstruction, ...]:
            raise AssertionError("pending_ledger_instructions must not be called")

        def get_order(self, order_id: str) -> Order | None:
            raise AssertionError("get_order must not be called")

        def get_grant(self, grant_id: str) -> Grant | None:
            raise AssertionError("get_grant must not be called")

        def list_order_outbox(self, order_id: str) -> tuple[LedgerInstruction, ...]:
            raise AssertionError("list_order_outbox must not be called")

        def record_hold_result(self, order_id: str, *, refused: bool = False) -> Order:
            raise AssertionError("record_hold_result must not be called")

        def mark_ledger_instruction_applied(self, outbox_id: int) -> LedgerInstruction:
            raise AssertionError("mark_ledger_instruction_applied must not be called")

    fake = FakeLedger()
    worker = AuctionLedgerWorker(NeverCalledBook(), fake)
    with pytest.raises(RuleError, match=r"\Aorder_id must be a non-empty string\Z"):
        worker.apply(bad_order_id)
    assert fake.calls == []


def test_worker_drain_default_limit_is_100() -> None:
    now = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
    rows = {
        i: _pure_instr(i, OutboxKind.HOLD, order_id=f"ord-def-{i}", amount_microdollars=10)
        for i in range(1, 102)
    }
    orders = {
        f"ord-def-{i}": _pure_order(order_id=f"ord-def-{i}", hold_microdollars=10)
        for i in range(1, 102)
    }

    class DefaultLimitStubBook:
        def __init__(self) -> None:
            self.rows = dict(rows)
            self.top_level_reads: list[tuple[int, int]] = []

        def book_id(self) -> str:
            return TEST_BOOK_ID

        def pending_ledger_instructions(
            self, *, limit: int = 100, order_id: str | None = None, after_outbox_id: int = 0
        ) -> tuple[LedgerInstruction, ...]:
            if order_id is None:
                self.top_level_reads.append((limit, after_outbox_id))
            items = [
                r
                for r in sorted(self.rows.values(), key=lambda x: x.outbox_id)
                if r.applied_at is None
                and r.outbox_id > after_outbox_id
                and (order_id is None or r.order_id == order_id)
            ]
            return tuple(items[:limit])

        def get_order(self, order_id: str) -> Order | None:
            return orders.get(order_id)

        def get_grant(self, grant_id: str) -> Grant | None:
            return None

        def list_order_outbox(self, order_id: str) -> tuple[LedgerInstruction, ...]:
            return tuple(r for r in self.rows.values() if r.order_id == order_id)

        def record_hold_result(self, order_id: str, *, refused: bool = False) -> Order:
            for oid, r in list(self.rows.items()):
                if r.order_id == order_id and r.kind is OutboxKind.HOLD:
                    self.rows[oid] = replace(r, applied_at=now, refused=refused)
            return orders[order_id]

        def mark_ledger_instruction_applied(self, outbox_id: int) -> LedgerInstruction:
            raise AssertionError("not expected")

    stub = DefaultLimitStubBook()
    fake = FakeLedger(balances={"ws-buyer": 10_000})
    rep = AuctionLedgerWorker(stub, fake).drain()
    assert stub.top_level_reads == [(100, 0)]
    assert rep == DrainReport(hold=KindReport(applied=100), next_after_outbox_id=100)
    assert rep.more_remain is True
    assert stub.rows[101].applied_at is None


@pytest.mark.parametrize(
    ("kwargs", "expected_pattern"),
    [
        ({"limit": 0}, r"\Alimit must be a positive whole number\Z"),
        ({"limit": -1}, r"\Alimit must be a positive whole number\Z"),
        ({"limit": True}, r"\Alimit must be a positive whole number\Z"),
        ({"limit": 1.0}, r"\Alimit must be a positive whole number\Z"),
        ({"after_outbox_id": -1}, r"\Aafter_outbox_id must be a non-negative whole number\Z"),
        ({"after_outbox_id": True}, r"\Aafter_outbox_id must be a non-negative whole number\Z"),
        ({"after_outbox_id": 1.0}, r"\Aafter_outbox_id must be a non-negative whole number\Z"),
    ],
    ids=[
        "limit-zero",
        "limit-neg",
        "limit-bool",
        "limit-float",
        "cursor-neg",
        "cursor-bool",
        "cursor-float",
    ],
)
def test_worker_drain_rejects_invalid_limit_and_cursor_before_reading_book(
    kwargs: dict[str, Any],
    expected_pattern: str,
) -> None:
    class NeverCalledBook:
        def book_id(self) -> str:
            raise AssertionError("book_id must not be called for invalid drain arguments")

        def pending_ledger_instructions(
            self, *, limit: int = 100, order_id: str | None = None, after_outbox_id: int = 0
        ) -> tuple[LedgerInstruction, ...]:
            raise AssertionError("pending_ledger_instructions must not be called")

        def get_order(self, order_id: str) -> Order | None:
            raise AssertionError("get_order must not be called")

        def get_grant(self, grant_id: str) -> Grant | None:
            raise AssertionError("get_grant must not be called")

        def list_order_outbox(self, order_id: str) -> tuple[LedgerInstruction, ...]:
            raise AssertionError("list_order_outbox must not be called")

        def record_hold_result(self, order_id: str, *, refused: bool = False) -> Order:
            raise AssertionError("record_hold_result must not be called")

        def mark_ledger_instruction_applied(self, outbox_id: int) -> LedgerInstruction:
            raise AssertionError("mark_ledger_instruction_applied must not be called")

    fake = FakeLedger()
    worker = AuctionLedgerWorker(NeverCalledBook(), fake)
    with pytest.raises(RuleError, match=expected_pattern):
        worker.drain(**kwargs)
    assert fake.calls == []


def test_apply_order_rejects_unsupported_instruction_kind_as_order_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    now = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
    bogus_row = LedgerInstruction(
        outbox_id=1,
        kind="bogus",  # type: ignore[arg-type]
        order_id="ord-bogus",
        grant_id=None,
        amount_microdollars=100,
        provider_microdollars=0,
        fee_microdollars=0,
        idempotency_key="bogus:ord-bogus",
        created_at=now,
        applied_at=None,
        refused=False,
    )

    class BogusKindBook:
        def __init__(self) -> None:
            self.pending_reads = 0

        def book_id(self) -> str:
            return TEST_BOOK_ID

        def pending_ledger_instructions(
            self, *, limit: int = 100, order_id: str | None = None, after_outbox_id: int = 0
        ) -> tuple[LedgerInstruction, ...]:
            self.pending_reads += 1
            return (bogus_row,)

        def get_order(self, order_id: str) -> Order | None:
            raise AssertionError("get_order must not be called for unsupported kind")

        def get_grant(self, grant_id: str) -> Grant | None:
            raise AssertionError("get_grant must not be called for unsupported kind")

        def list_order_outbox(self, order_id: str) -> tuple[LedgerInstruction, ...]:
            raise AssertionError("list_order_outbox must not be called for unsupported kind")

        def record_hold_result(self, order_id: str, *, refused: bool = False) -> Order:
            raise AssertionError("record_hold_result must not be called for unsupported kind")

        def mark_ledger_instruction_applied(self, outbox_id: int) -> LedgerInstruction:
            raise AssertionError("mark_ledger_instruction_applied must not be called")

    stub = BogusKindBook()
    fake = FakeLedger(balances={"ws-buyer": 1_000})
    with caplog.at_level(logging.ERROR, logger=ledger_mod.__name__):
        rep = AuctionLedgerWorker(stub, fake).apply("ord-bogus")
    assert rep == DrainReport(order_errors=1)
    assert stub.pending_reads == 1
    assert fake.calls == []
    err_recs = [
        r for r in caplog.records if r.levelno == logging.ERROR and "auction_ledger.order_error" in r.getMessage()
    ]
    assert len(err_recs) == 1
    msg = err_recs[0].getMessage()
    assert "order_id=ord-bogus" in msg
    assert "error_type=RuntimeError" in msg
    assert "kind=" not in msg
    assert "where=" in msg


def test_apply_order_stops_without_rereading_on_failed_instruction(
    caplog: pytest.LogCaptureFixture,
) -> None:
    hold_row = _pure_instr(1, OutboxKind.HOLD, order_id="ord-stop", amount_microdollars=500)

    class MissingOrderBook:
        def __init__(self) -> None:
            self.pending_reads = 0

        def book_id(self) -> str:
            return TEST_BOOK_ID

        def pending_ledger_instructions(
            self, *, limit: int = 100, order_id: str | None = None, after_outbox_id: int = 0
        ) -> tuple[LedgerInstruction, ...]:
            self.pending_reads += 1
            return (hold_row,)

        def get_order(self, order_id: str) -> Order | None:
            return None

        def get_grant(self, grant_id: str) -> Grant | None:
            return None

        def list_order_outbox(self, order_id: str) -> tuple[LedgerInstruction, ...]:
            return (hold_row,)

        def record_hold_result(self, order_id: str, *, refused: bool = False) -> Order:
            raise AssertionError("not expected")

        def mark_ledger_instruction_applied(self, outbox_id: int) -> LedgerInstruction:
            raise AssertionError("not expected")

    stub = MissingOrderBook()
    fake = FakeLedger(balances={"ws-buyer": 1_000})
    with caplog.at_level(logging.ERROR, logger=ledger_mod.__name__):
        rep = AuctionLedgerWorker(stub, fake).apply("ord-stop")
    assert rep == DrainReport(hold=KindReport(failed=1))
    assert stub.pending_reads == 1
    assert fake.calls == []
    inv_msgs = [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.ERROR and "auction_ledger.invariant_failed" in r.getMessage()
    ]
    assert len(inv_msgs) == 1
    assert inv_msgs[0].endswith(" reason=order_not_found")


def test_record_ledger_failure_hold_missing_account_warns_and_stops_order(
    caplog: pytest.LogCaptureFixture,
) -> None:
    hold_row = _pure_instr(1, OutboxKind.HOLD, order_id="ord-hlf", amount_microdollars=500)
    order = _pure_order(order_id="ord-hlf", hold_microdollars=500)
    ev = hold_event_id(TEST_BOOK_ID, "ord-hlf")

    class SingleHoldBook:
        def __init__(self) -> None:
            self.pending_reads = 0

        def book_id(self) -> str:
            return TEST_BOOK_ID

        def pending_ledger_instructions(
            self, *, limit: int = 100, order_id: str | None = None, after_outbox_id: int = 0
        ) -> tuple[LedgerInstruction, ...]:
            self.pending_reads += 1
            return (hold_row,)

        def get_order(self, order_id: str) -> Order | None:
            return order

        def get_grant(self, grant_id: str) -> Grant | None:
            return None

        def list_order_outbox(self, order_id: str) -> tuple[LedgerInstruction, ...]:
            return (hold_row,)

        def record_hold_result(self, order_id: str, *, refused: bool = False) -> Order:
            raise AssertionError("must not record hold result on ledger failure")

        def mark_ledger_instruction_applied(self, outbox_id: int) -> LedgerInstruction:
            raise AssertionError("not expected")

    stub = SingleHoldBook()
    fake = FakeLedger(
        balances={"ws-buyer": 1_000},
        fail_hold_events={ev: LedgerError("missing_credit_account", cause_type="UpstreamStore")},
    )
    with caplog.at_level(logging.WARNING, logger=ledger_mod.__name__):
        rep = AuctionLedgerWorker(stub, fake).apply("ord-hlf")
    assert rep == DrainReport(hold=KindReport(failed=1))
    assert stub.pending_reads == 1
    assert len(fake.calls) == 1
    recs = [r for r in caplog.records if "auction_ledger.failed" in r.getMessage()]
    assert len(recs) == 1
    assert recs[0].levelno == logging.WARNING
    msg = recs[0].getMessage()
    assert "kind=hold" in msg
    assert "order_id=ord-hlf" in msg
    assert f"event_id={ev}" in msg
    assert "error_type=UpstreamStore" in msg
    assert msg.endswith(" reason=missing_credit_account")


def test_record_charge_ledger_failure_stops_without_rereading_order(
    caplog: pytest.LogCaptureFixture,
) -> None:
    charge_row = _pure_instr(
        2,
        OutboxKind.CHARGE,
        order_id="ord-clf",
        grant_id="g-clf",
        amount_microdollars=300,
        provider_microdollars=284,
        fee_microdollars=16,
    )
    order = _pure_order(
        order_id="ord-clf",
        state=OrderState(OrderStatus.PARTIALLY_FILLED, 2, 1, 0, 1),
        charged_microdollars=300,
    )
    grant = _pure_grant(grant_id="g-clf", order_id="ord-clf", charged_microdollars=300)
    ev = ledger_event_id(TEST_BOOK_ID, "charge:g-clf")

    class SingleChargeBook:
        def __init__(self) -> None:
            self.pending_reads = 0

        def book_id(self) -> str:
            return TEST_BOOK_ID

        def pending_ledger_instructions(
            self, *, limit: int = 100, order_id: str | None = None, after_outbox_id: int = 0
        ) -> tuple[LedgerInstruction, ...]:
            self.pending_reads += 1
            return (charge_row,)

        def get_order(self, order_id: str) -> Order | None:
            return order

        def get_grant(self, grant_id: str) -> Grant | None:
            return grant

        def list_order_outbox(self, order_id: str) -> tuple[LedgerInstruction, ...]:
            raise AssertionError("list_order_outbox not expected for charge")

        def record_hold_result(self, order_id: str, *, refused: bool = False) -> Order:
            raise AssertionError("not expected")

        def mark_ledger_instruction_applied(self, outbox_id: int) -> LedgerInstruction:
            raise AssertionError("must not mark failed charge applied")

    stub = SingleChargeBook()
    fake = FakeLedger(
        balances={"ws-buyer": 1_000, "ws-seller": 0},
        fail_charge_events={ev: TimeoutError("charge timeout")},
    )
    with caplog.at_level(logging.ERROR, logger=ledger_mod.__name__):
        rep = AuctionLedgerWorker(stub, fake).apply("ord-clf")
    assert rep == DrainReport(charge=KindReport(failed=1))
    assert stub.pending_reads == 1
    assert len(fake.calls) == 1
    recs = [r for r in caplog.records if "auction_ledger.failed" in r.getMessage()]
    assert len(recs) == 1 and recs[0].levelno == logging.ERROR
    msg = recs[0].getMessage()
    assert "kind=charge" in msg
    assert "grant_id=g-clf" in msg
    assert "provider_workspace_id=ws-seller" in msg
    assert "error_type=TimeoutError" in msg
    assert msg.endswith(" reason=store_error")


@pytest.mark.parametrize(
    ("case_id", "make_outbox"),
    [
        (
            "duplicate_hold_first_applied",
            lambda now: (
                _pure_instr(1, OutboxKind.HOLD, order_id="ord-hfp", amount_microdollars=500, applied_at=now),
                _pure_instr(2, OutboxKind.HOLD, order_id="ord-hfp", amount_microdollars=500, applied_at=None),
            ),
        ),
        (
            "single_applied_hold_different_outbox_id",
            lambda now: (
                _pure_instr(2, OutboxKind.HOLD, order_id="ord-hfp", amount_microdollars=500, applied_at=now),
            ),
        ),
    ],
    ids=lambda x: x if isinstance(x, str) else "",
)
def test_apply_hold_already_applied_fast_path_requires_exact_single_matching_hold(
    case_id: str,
    make_outbox: Callable[[datetime], tuple[LedgerInstruction, ...]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    _ = case_id
    now = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
    pending_hold = _pure_instr(1, OutboxKind.HOLD, order_id="ord-hfp", amount_microdollars=500)
    outbox = make_outbox(now)
    order = _pure_order(order_id="ord-hfp", hold_microdollars=500)

    class CorruptedHoldOutboxBook:
        def __init__(self) -> None:
            self.pending_reads = 0

        def book_id(self) -> str:
            return TEST_BOOK_ID

        def pending_ledger_instructions(
            self, *, limit: int = 100, order_id: str | None = None, after_outbox_id: int = 0
        ) -> tuple[LedgerInstruction, ...]:
            self.pending_reads += 1
            return (pending_hold,)

        def get_order(self, order_id: str) -> Order | None:
            return order

        def get_grant(self, grant_id: str) -> Grant | None:
            return None

        def list_order_outbox(self, order_id: str) -> tuple[LedgerInstruction, ...]:
            return outbox

        def record_hold_result(self, order_id: str, *, refused: bool = False) -> Order:
            raise AssertionError("must not record hold result on corrupted outbox")

        def mark_ledger_instruction_applied(self, outbox_id: int) -> LedgerInstruction:
            raise AssertionError("not expected")

    stub = CorruptedHoldOutboxBook()
    fake = FakeLedger(balances={"ws-buyer": 1_000})
    with caplog.at_level(logging.ERROR, logger=ledger_mod.__name__):
        rep = AuctionLedgerWorker(stub, fake).apply("ord-hfp")
    assert rep == DrainReport(hold=KindReport(failed=1))
    assert stub.pending_reads == 1
    assert fake.calls == []
    inv_msgs = [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.ERROR and "auction_ledger.invariant_failed" in r.getMessage()
    ]
    assert len(inv_msgs) == 1
    assert inv_msgs[0].endswith(" reason=unexpected_hold_row_count")


def test_apply_hold_logs_ledger_called_true_for_nonzero_hold(
    caplog: pytest.LogCaptureFixture,
) -> None:
    now = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
    hold_row = _pure_instr(1, OutboxKind.HOLD, order_id="ord-hlc", amount_microdollars=500)
    order = _pure_order(order_id="ord-hlc", hold_microdollars=500)

    class SingleApplyHoldBook:
        def __init__(self) -> None:
            self.applied = False

        def book_id(self) -> str:
            return TEST_BOOK_ID

        def pending_ledger_instructions(
            self, *, limit: int = 100, order_id: str | None = None, after_outbox_id: int = 0
        ) -> tuple[LedgerInstruction, ...]:
            return () if self.applied else (hold_row,)

        def get_order(self, order_id: str) -> Order | None:
            return order

        def get_grant(self, grant_id: str) -> Grant | None:
            return None

        def list_order_outbox(self, order_id: str) -> tuple[LedgerInstruction, ...]:
            return (replace(hold_row, applied_at=now),) if self.applied else (hold_row,)

        def record_hold_result(self, order_id: str, *, refused: bool = False) -> Order:
            self.applied = True
            return order

        def mark_ledger_instruction_applied(self, outbox_id: int) -> LedgerInstruction:
            raise AssertionError("not expected")

    fake = FakeLedger(balances={"ws-buyer": 1_000})
    with caplog.at_level(logging.INFO, logger=ledger_mod.__name__):
        rep = AuctionLedgerWorker(SingleApplyHoldBook(), fake).apply("ord-hlc")
    assert rep == DrainReport(hold=KindReport(applied=1))
    assert fake.calls == [
        LedgerCall("hold", "ws-buyer", 500, hold_event_id(TEST_BOOK_ID, "ord-hlc"))
    ]
    applied_msgs = [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.INFO and "auction_ledger.applied" in r.getMessage()
    ]
    assert len(applied_msgs) == 1
    assert "kind=hold" in applied_msgs[0]
    assert "outcome=accepted" in applied_msgs[0]
    assert "ledger_called=True" in applied_msgs[0]


def test_apply_hold_unexpected_outcome_fails_as_order_error_without_recording(
    caplog: pytest.LogCaptureFixture,
) -> None:
    hold_row = _pure_instr(1, OutboxKind.HOLD, order_id="ord-hodd", amount_microdollars=500)
    order = _pure_order(order_id="ord-hodd", hold_microdollars=500)

    class SingleHoldNoRecordBook:
        def __init__(self) -> None:
            self.pending_reads = 0

        def book_id(self) -> str:
            return TEST_BOOK_ID

        def pending_ledger_instructions(
            self, *, limit: int = 100, order_id: str | None = None, after_outbox_id: int = 0
        ) -> tuple[LedgerInstruction, ...]:
            self.pending_reads += 1
            return (hold_row,)

        def get_order(self, order_id: str) -> Order | None:
            return order

        def get_grant(self, grant_id: str) -> Grant | None:
            return None

        def list_order_outbox(self, order_id: str) -> tuple[LedgerInstruction, ...]:
            return (hold_row,)

        def record_hold_result(self, order_id: str, *, refused: bool = False) -> Order:
            raise AssertionError("must not record unexpected hold outcome")

        def mark_ledger_instruction_applied(self, outbox_id: int) -> LedgerInstruction:
            raise AssertionError("not expected")

    class WeirdOutcomeLedger:
        def hold(
            self, *, workspace_id: str, amount_microdollars: int, event_id: str
        ) -> HoldOutcome:
            return "mystery"  # type: ignore[return-value]

        def pay_provider(
            self, *, workspace_id: str, amount_microdollars: int, event_id: str
        ) -> None:
            raise AssertionError("not expected")

        def release(
            self, *, workspace_id: str, amount_microdollars: int, event_id: str
        ) -> None:
            raise AssertionError("not expected")

    stub = SingleHoldNoRecordBook()
    with caplog.at_level(logging.ERROR, logger=ledger_mod.__name__):
        rep = AuctionLedgerWorker(stub, WeirdOutcomeLedger()).apply("ord-hodd")
    assert rep == DrainReport(hold=KindReport(failed=1))
    assert stub.pending_reads == 1
    err_msgs = [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.ERROR and "auction_ledger.order_error" in r.getMessage()
    ]
    assert len(err_msgs) == 1
    assert "order_id=ord-hodd" in err_msgs[0]
    assert "kind=hold" in err_msgs[0]
    assert "error_type=RuntimeError" in err_msgs[0]
    assert "where=" in err_msgs[0]


@pytest.mark.parametrize("case_id", ["unanswered", "conflict"])
def test_apply_hold_unanswered_and_conflict_stop_without_rereading_order(
    case_id: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    hold_row = _pure_instr(1, OutboxKind.HOLD, order_id="ord-hstop", amount_microdollars=500)
    order = _pure_order(order_id="ord-hstop", hold_microdollars=500)

    class HoldStopBook:
        def __init__(self) -> None:
            self.pending_reads = 0

        def book_id(self) -> str:
            return TEST_BOOK_ID

        def pending_ledger_instructions(
            self, *, limit: int = 100, order_id: str | None = None, after_outbox_id: int = 0
        ) -> tuple[LedgerInstruction, ...]:
            self.pending_reads += 1
            return (hold_row,)

        def get_order(self, order_id: str) -> Order | None:
            return order

        def get_grant(self, grant_id: str) -> Grant | None:
            return None

        def list_order_outbox(self, order_id: str) -> tuple[LedgerInstruction, ...]:
            return (hold_row,)

        def record_hold_result(self, order_id: str, *, refused: bool = False) -> Order:
            if case_id == "conflict":
                raise ConflictError("hold already recorded differently")
            raise AssertionError("must not call record_hold_result for unanswered hold")

        def mark_ledger_instruction_applied(self, outbox_id: int) -> LedgerInstruction:
            raise AssertionError("not expected")

    fake = FakeLedger(
        balances={"ws-buyer": 1_000},
        on_hold=(
            (lambda _ws, _amt, _ev: HoldOutcome.UNANSWERED) if case_id == "unanswered" else None
        ),
    )
    stub = HoldStopBook()
    with caplog.at_level(logging.WARNING, logger=ledger_mod.__name__):
        rep = AuctionLedgerWorker(stub, fake).apply("ord-hstop")
    assert rep == DrainReport(hold=KindReport(failed=1))
    assert stub.pending_reads == 1
    assert len(fake.calls) == 1
    if case_id == "unanswered":
        assert any(
            r.levelno == logging.WARNING and "auction_ledger.hold_unanswered" in r.getMessage()
            for r in caplog.records
        )
    else:
        assert any(
            r.levelno == logging.ERROR and "auction_ledger.hold_answer_conflict" in r.getMessage()
            for r in caplog.records
        )


def test_apply_charge_logs_ledger_called_true_for_nonzero_provider_share(
    caplog: pytest.LogCaptureFixture,
) -> None:
    charge_row = _pure_instr(
        2,
        OutboxKind.CHARGE,
        order_id="ord-chlc",
        grant_id="g-chlc",
        amount_microdollars=300,
        provider_microdollars=284,
        fee_microdollars=16,
    )
    order = _pure_order(
        order_id="ord-chlc",
        state=OrderState(OrderStatus.PARTIALLY_FILLED, 2, 1, 0, 1),
        charged_microdollars=300,
    )
    grant = _pure_grant(grant_id="g-chlc", order_id="ord-chlc", charged_microdollars=300)
    ev = ledger_event_id(TEST_BOOK_ID, "charge:g-chlc")

    class SingleApplyChargeBook:
        def __init__(self) -> None:
            self.applied = False

        def book_id(self) -> str:
            return TEST_BOOK_ID

        def pending_ledger_instructions(
            self, *, limit: int = 100, order_id: str | None = None, after_outbox_id: int = 0
        ) -> tuple[LedgerInstruction, ...]:
            return () if self.applied else (charge_row,)

        def get_order(self, order_id: str) -> Order | None:
            return order

        def get_grant(self, grant_id: str) -> Grant | None:
            return grant

        def list_order_outbox(self, order_id: str) -> tuple[LedgerInstruction, ...]:
            raise AssertionError("not expected for charge")

        def record_hold_result(self, order_id: str, *, refused: bool = False) -> Order:
            raise AssertionError("not expected")

        def mark_ledger_instruction_applied(self, outbox_id: int) -> LedgerInstruction:
            self.applied = True
            return charge_row

    fake = FakeLedger(balances={"ws-buyer": 1_000, "ws-seller": 0})
    with caplog.at_level(logging.INFO, logger=ledger_mod.__name__):
        rep = AuctionLedgerWorker(SingleApplyChargeBook(), fake).apply("ord-chlc")
    assert rep == DrainReport(charge=KindReport(applied=1))
    assert fake.calls == [LedgerCall("charge", "ws-seller", 284, ev)]
    applied_msgs = [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.INFO and "auction_ledger.applied" in r.getMessage()
    ]
    assert len(applied_msgs) == 1
    assert "kind=charge" in applied_msgs[0]
    assert "grant_id=g-chlc" in applied_msgs[0]
    assert "provider_workspace_id=ws-seller" in applied_msgs[0]
    assert "ledger_called=True" in applied_msgs[0]


def test_apply_charge_unforeseen_error_logs_order_error_without_marking_applied(
    caplog: pytest.LogCaptureFixture,
) -> None:
    charge_row = _pure_instr(
        2,
        OutboxKind.CHARGE,
        order_id="ord-chu",
        grant_id="g-chu",
        amount_microdollars=300,
        provider_microdollars=284,
        fee_microdollars=16,
    )
    order = _pure_order(
        order_id="ord-chu",
        state=OrderState(OrderStatus.PARTIALLY_FILLED, 2, 1, 0, 1),
        charged_microdollars=300,
    )
    grant = _pure_grant(grant_id="g-chu", order_id="ord-chu", charged_microdollars=300)
    ev = ledger_event_id(TEST_BOOK_ID, "charge:g-chu")

    class ChargeNoMarkBook:
        def __init__(self) -> None:
            self.pending_reads = 0

        def book_id(self) -> str:
            return TEST_BOOK_ID

        def pending_ledger_instructions(
            self, *, limit: int = 100, order_id: str | None = None, after_outbox_id: int = 0
        ) -> tuple[LedgerInstruction, ...]:
            self.pending_reads += 1
            return (charge_row,)

        def get_order(self, order_id: str) -> Order | None:
            return order

        def get_grant(self, grant_id: str) -> Grant | None:
            return grant

        def list_order_outbox(self, order_id: str) -> tuple[LedgerInstruction, ...]:
            raise AssertionError("not expected for charge")

        def record_hold_result(self, order_id: str, *, refused: bool = False) -> Order:
            raise AssertionError("not expected")

        def mark_ledger_instruction_applied(self, outbox_id: int) -> LedgerInstruction:
            raise AssertionError("must not mark charge applied after unforeseen error")

    stub = ChargeNoMarkBook()
    fake = FakeLedger(
        balances={"ws-buyer": 1_000, "ws-seller": 0},
        fail_charge_events={ev: RuntimeError("unexpected charge bug")},
    )
    with caplog.at_level(logging.INFO, logger=ledger_mod.__name__):
        rep = AuctionLedgerWorker(stub, fake).apply("ord-chu")
    assert rep == DrainReport(charge=KindReport(failed=1))
    assert stub.pending_reads == 1
    assert len(fake.calls) == 1
    assert not any("auction_ledger.failed" in r.getMessage() for r in caplog.records)
    assert not any("auction_ledger.applied" in r.getMessage() for r in caplog.records)
    err_msgs = [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.ERROR and "auction_ledger.order_error" in r.getMessage()
    ]
    assert len(err_msgs) == 1
    assert "order_id=ord-chu" in err_msgs[0]
    assert "kind=charge" in err_msgs[0]
    assert "error_type=RuntimeError" in err_msgs[0]
    assert "where=" in err_msgs[0]


def test_apply_release_logs_ledger_called_true_and_rechecks_pending_queue(
    caplog: pytest.LogCaptureFixture,
) -> None:
    now = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
    hold_row = _pure_instr(
        1, OutboxKind.HOLD, order_id="ord-rllc", amount_microdollars=1_000, applied_at=now
    )
    rel_row = _pure_instr(2, OutboxKind.RELEASE, order_id="ord-rllc", amount_microdollars=1_000)
    order = _pure_order(
        order_id="ord-rllc",
        state=OrderState(OrderStatus.CANCELED, 1, 0, 0, 0),
        hold_microdollars=1_000,
        charged_microdollars=0,
    )
    ev = ledger_event_id(TEST_BOOK_ID, "release:ord-rllc")

    class SingleApplyReleaseBook:
        def __init__(self) -> None:
            self.applied = False
            self.pending_reads = 0

        def book_id(self) -> str:
            return TEST_BOOK_ID

        def pending_ledger_instructions(
            self, *, limit: int = 100, order_id: str | None = None, after_outbox_id: int = 0
        ) -> tuple[LedgerInstruction, ...]:
            self.pending_reads += 1
            return () if self.applied else (rel_row,)

        def get_order(self, order_id: str) -> Order | None:
            return order

        def get_grant(self, grant_id: str) -> Grant | None:
            return None

        def list_order_outbox(self, order_id: str) -> tuple[LedgerInstruction, ...]:
            return (hold_row, replace(rel_row, applied_at=now) if self.applied else rel_row)

        def record_hold_result(self, order_id: str, *, refused: bool = False) -> Order:
            raise AssertionError("not expected")

        def mark_ledger_instruction_applied(self, outbox_id: int) -> LedgerInstruction:
            self.applied = True
            return rel_row

    stub = SingleApplyReleaseBook()
    fake = FakeLedger(balances={"ws-buyer": 1_000})
    with caplog.at_level(logging.INFO, logger=ledger_mod.__name__):
        rep = AuctionLedgerWorker(stub, fake).apply("ord-rllc")
    assert rep == DrainReport(release=KindReport(applied=1))
    assert stub.pending_reads == 2
    assert fake.calls == [LedgerCall("release", "ws-buyer", 1_000, ev)]
    applied_msgs = [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.INFO and "auction_ledger.applied" in r.getMessage()
    ]
    assert len(applied_msgs) == 1
    assert "kind=release" in applied_msgs[0]
    assert "order_id=ord-rllc" in applied_msgs[0]
    assert "hold_refused=False" in applied_msgs[0]
    assert "ledger_called=True" in applied_msgs[0]


@pytest.mark.parametrize("starting_balance", [5_000, 100], ids=["accepted", "refused"])
def test_order_canceled_between_reads_and_hold_call(
    env: LedgerEnv,
    starting_balance: int,
) -> None:
    """Canceling an order after the worker's reads and right before the hold call converges cleanly."""
    book = env.book
    bid = book.book_id()
    book.add_grade("pro")
    book.place_order(
        order_id="ord-cancel-mid",
        grade="pro",
        owner="ws-buyer",
        batch_id="b-cancel-mid",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=1_000,
        lifetime_seconds=3600,
    )

    canceled = False

    def cancel_inside_hold(workspace_id: str, amount: int, event_id: str) -> HoldOutcome | None:
        nonlocal canceled
        if not canceled:
            canceled = True
            book.cancel_order("ord-cancel-mid")
        return None

    fake = FakeLedger(balances={"ws-buyer": starting_balance}, on_hold=cancel_inside_hold)
    rep = AuctionLedgerWorker(book, fake).apply("ord-cancel-mid")
    assert canceled is True
    order = book.get_order("ord-cancel-mid")
    assert order is not None and order.state.status is OrderStatus.CANCELED
    assert book.pending_ledger_instructions(order_id="ord-cancel-mid") == ()
    assert fake.balance("ws-buyer") == starting_balance
    if starting_balance >= 1_000:
        assert rep == DrainReport(hold=KindReport(applied=1), release=KindReport(applied=1))
        assert fake.calls == [
            LedgerCall("hold", "ws-buyer", 1_000, hold_event_id(bid, "ord-cancel-mid")),
            LedgerCall("release", "ws-buyer", 1_000, ledger_event_id(bid, "release:ord-cancel-mid")),
        ]
    else:
        assert rep == DrainReport(hold=KindReport(refused=1), release=KindReport(applied=1))
        assert fake.calls == [
            LedgerCall("hold", "ws-buyer", 1_000, hold_event_id(bid, "ord-cancel-mid")),
        ]
    env.assert_invariants()
