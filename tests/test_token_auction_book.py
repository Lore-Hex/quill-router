"""Tests for the PostgreSQL call-auction order book (``book.py``).

File-level checks run without a database. Database tests follow
``test_token_auction_schema.py``: they run when ``TR_CONFORMANCE_POSTGRES_DSN``
is set and skip otherwise. Each test creates its own scratch schema, applies
``schema.sql`` via ``AuctionBook.apply_schema()``, and drops the schema on exit.
"""

from __future__ import annotations

import calendar
import inspect
import os
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, fields, is_dataclass
from datetime import UTC, datetime, timedelta, timezone
from typing import Any, get_args, get_type_hints

import psycopg
import pytest
from hypothesis import given, seed, settings
from hypothesis import strategies as st
from psycopg import sql as pg_sql
from psycopg_pool import ConnectionPool

import trusted_router.token_auction.book as book_mod
from tests.patience import HANG
from trusted_router.token_auction.book import (
    DEFAULT_LAPSE_LIMIT,
    MAX_API_KEY_HASH_BYTES,
    MAX_CLAIM_LIMIT,
    MAX_FREE_TEXT_BYTES,
    MAX_IDENTIFIER_BYTES,
    MAX_LAPSE_LIMIT,
    MAX_LEASE_SECONDS,
    MAX_OFFERED_AGE_SECONDS,
    MAX_ORDER_ID_BYTES,
    MAX_OUTBOX_LIMIT,
    MAX_READY_LIMIT,
    MAX_ROUND_TOTAL,
    AuctionBook,
    AuctionError,
    BookStopped,
    ConflictError,
    Grade,
    Grant,
    InstantResult,
    LapseResult,
    NotFoundError,
    Offer,
    Order,
    OutboxKind,
    ReadyOrder,
    RestingOrders,
    Round,
    RoundResult,
    RuleError,
    _deadline_us,
)
from trusted_router.token_auction.clearing import Ask, Bid, clear
from trusted_router.token_auction.lifecycle import (
    BOOK_STATUSES,
    MAX_OFFER_CONCURRENCY,
    MAX_ORDER_DEADLINE_SECONDS,
    MAX_ORDER_REQUESTS,
    MIN_ORDER_DEADLINE_SECONDS,
    OFFER_PAUSED_FOR_ERRORS,
    GrantStatus,
    OfferStatus,
    OnDeadline,
    OrderState,
    OrderStatus,
    free_capacity,
)
from trusted_router.token_auction.pricing import (
    BASIS_POINTS,
    MAX_HOLD_MICRODOLLARS,
    MAX_INDEX_LEVEL,
    MAX_PERCENT_BPS,
    MAX_PRICE,
    MAX_WEIGHTED_TOKENS,
    TOKENS_PER_BILLION,
    order_hold_microdollars,
    pegged_bid_limit,
    price_at,
    split_fee,
    usage_cost_microdollars,
    weighted_tokens,
)

# --- Pure (no-database) tests ------------------------------------------------


def test_module_docstring_documents_the_global_lock_order() -> None:
    doc = book_mod.__doc__ or ""
    assert "auction_grades" in doc
    assert "auction_grants" in doc
    assert "auction_orders" in doc
    assert "auction_offers" in doc
    assert doc.index("auction_grades") < doc.index("auction_grants")
    assert doc.index("auction_grants") < doc.index("auction_orders")
    assert doc.index("auction_orders") < doc.index("auction_offers")


def test_exception_hierarchy() -> None:
    for cls in (NotFoundError, RuleError, ConflictError):
        assert issubclass(cls, AuctionError)
        assert issubclass(cls, Exception)


def test_deadline_us_preserves_microsecond_ordering() -> None:
    t0 = datetime(2030, 1, 1, 0, 0, 0, 0, tzinfo=UTC)
    t1 = datetime(2030, 1, 1, 0, 0, 0, 1, tzinfo=UTC)
    t2 = datetime(2030, 1, 1, 0, 0, 1, 0, tzinfo=UTC)

    assert _deadline_us(t0) < _deadline_us(t1) < _deadline_us(t2)
    assert _deadline_us(t1) - _deadline_us(t0) == 1
    assert _deadline_us(t2) - _deadline_us(t0) == 1_000_000
    assert type(_deadline_us(t0)) is int


def test_constructor_refuses_bad_max_round_total() -> None:
    for bad in (0, -1, True, 10.0, MAX_ROUND_TOTAL + 1):
        with pytest.raises(RuleError):
            AuctionBook(None, max_round_total=bad)  # type: ignore[arg-type]


class _ForbidSqlPool:
    """Pool stand-in that fails the test if any SQL connection is requested."""

    def connection(self) -> Any:
        raise AssertionError("SQL must not run when input validation should fail")


_NO_SQL_BOOK = AuctionBook(_ForbidSqlPool())  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "call",
    [
        # NUL characters in every text argument across every public method.
        lambda b: b.add_grade("bad\x00grade"),
        lambda b: b.add_grade(""),
        lambda b: b.halt_grade("bad\x00grade"),
        lambda b: b.halt_grade("pro", "bad\x00reason"),
        lambda b: b.resume_grade("bad\x00grade"),
        lambda b: b.place_offer(
            offer_id="o\x001", grade="pro", owner="s", provider="p", model="m", limit_price=10, max_concurrency=1
        ),
        lambda b: b.place_offer(
            offer_id="o1", grade="p\x00ro", owner="s", provider="p", model="m", limit_price=10, max_concurrency=1
        ),
        lambda b: b.place_offer(
            offer_id="o1", grade="pro", owner="s\x001", provider="p", model="m", limit_price=10, max_concurrency=1
        ),
        lambda b: b.place_offer(
            offer_id="o1", grade="pro", owner="s", provider="p\x001", model="m", limit_price=10, max_concurrency=1
        ),
        lambda b: b.place_offer(
            offer_id="o1", grade="pro", owner="s", provider="p", model="m\x001", limit_price=10, max_concurrency=1
        ),
        lambda b: b.resume_offer("o\x001"),
        lambda b: b.pause_offer("o\x001"),
        lambda b: b.pause_offer("o1", paused_for="err\x00ors"),
        lambda b: b.suspend_offer("o\x001"),
        lambda b: b.lift_offer_suspension("o\x001"),
        lambda b: b.withdraw_offer("o\x001"),
        lambda b: b.change_offer_limit("o\x001", limit_price=10),
        lambda b: b.change_offer_capacity("o\x001", 1),
        lambda b: b.place_order(
            order_id="o\x001", grade="pro", owner="b", batch_id="ba", limit_price=10, quantity=1, hold_microdollars=10, lifetime_seconds=60
        ),
        lambda b: b.place_order(
            order_id="o1", grade="p\x00ro", owner="b", batch_id="ba", limit_price=10, quantity=1, hold_microdollars=10, lifetime_seconds=60
        ),
        lambda b: b.place_order(
            order_id="o1", grade="pro", owner="b\x001", batch_id="ba", limit_price=10, quantity=1, hold_microdollars=10, lifetime_seconds=60
        ),
        lambda b: b.place_order(
            order_id="o1", grade="pro", owner="b", batch_id="b\x00a", limit_price=10, quantity=1, hold_microdollars=10, lifetime_seconds=60
        ),
        lambda b: b.record_hold_result("o\x001"),
        lambda b: b.cancel_order("o\x001"),
        lambda b: b.run_round("g\x001"),
        lambda b: b.run_round("pro", once_per_minute=1),  # type: ignore[arg-type]
        lambda b: b.run_round("pro", once_per_minute=0),  # type: ignore[arg-type]
        lambda b: b.run_round("pro", once_per_minute="true"),  # type: ignore[arg-type]
        lambda b: b.run_round("pro", once_per_minute=None),  # type: ignore[arg-type]
        lambda b: b.run_round("pro", once_per_minute=1.0),  # type: ignore[arg-type]
        lambda b: b.claim_grants("gw\x001"),
        lambda b: b.claim_grants("gw-1", grade="g\x001"),
        lambda b: b.claim_grants("gw-1", order_id="o\x001"),
        lambda b: b.claim_grants("gw-1", grade="pro", order_id="ord-1"),
        lambda b: b.ready_orders(after_order_id="o\x001"),
        lambda b: b.ready_orders(limit=0),
        lambda b: b.ready_orders(limit=-1),
        lambda b: b.ready_orders(limit=True),
        lambda b: b.ready_orders(limit=1.0),  # type: ignore[arg-type]
        lambda b: b.ready_orders(limit=MAX_READY_LIMIT + 1),
        lambda b: b.ready_orders(limit=2**63),
        lambda b: b.renew_lease("gr\x001", "gw-1"),
        lambda b: b.renew_lease("gr-1", "gw\x001"),
        lambda b: b.settle_grant("gr\x001", "gw-1", delivered_quantity=0, input_tokens=0, output_tokens=0, fee_bps=0),
        lambda b: b.settle_grant("gr-1", "gw\x001", delivered_quantity=0, input_tokens=0, output_tokens=0, fee_bps=0),
        lambda b: b.lapse_grants(offered_max_age_seconds=60, grade="g\x001"),
        lambda b: b.pending_ledger_instructions(order_id="o\x001"),
        lambda b: b.get_grade("g\x001"),
        lambda b: b.get_order("o\x001"),
        lambda b: b.get_offer("f\x001"),
        lambda b: b.get_grant("gr\x001"),
        lambda b: b.list_order_grants("o\x001"),
        lambda b: b.list_order_outbox("o\x001"),
        # Limits out of bounds (including 2**63).
        lambda b: b.claim_grants("gw-1", limit=0),
        lambda b: b.claim_grants("gw-1", limit=-1),
        lambda b: b.claim_grants("gw-1", limit=True),
        lambda b: b.claim_grants("gw-1", limit=MAX_CLAIM_LIMIT + 1),
        lambda b: b.claim_grants("gw-1", limit=2**63),
        lambda b: b.lapse_grants(offered_max_age_seconds=60, limit=0),
        lambda b: b.lapse_grants(offered_max_age_seconds=60, limit=-1),
        lambda b: b.lapse_grants(offered_max_age_seconds=60, limit=True),
        lambda b: b.lapse_grants(offered_max_age_seconds=60, limit=MAX_LAPSE_LIMIT + 1),
        lambda b: b.lapse_grants(offered_max_age_seconds=60, limit=2**63),
        lambda b: b.pending_ledger_instructions(limit=0),
        lambda b: b.pending_ledger_instructions(limit=-1),
        lambda b: b.pending_ledger_instructions(limit=True),
        lambda b: b.pending_ledger_instructions(limit=MAX_OUTBOX_LIMIT + 1),
        lambda b: b.pending_ledger_instructions(limit=2**63),
        lambda b: b.pending_ledger_instructions(after_outbox_id=-1),
        lambda b: b.pending_ledger_instructions(after_outbox_id=True),
        lambda b: b.pending_ledger_instructions(after_outbox_id=1.0),  # type: ignore[arg-type]
        lambda b: b.pending_ledger_instructions(after_outbox_id=2**63),
        # Durations out of bounds (including 10**12 and 10**30).
        lambda b: b.claim_grants("gw-1", lease_seconds=0),
        lambda b: b.claim_grants("gw-1", lease_seconds=-1),
        lambda b: b.claim_grants("gw-1", lease_seconds=True),
        lambda b: b.claim_grants("gw-1", lease_seconds=MAX_LEASE_SECONDS + 1),
        lambda b: b.claim_grants("gw-1", lease_seconds=10**12),
        lambda b: b.renew_lease("gr-1", "gw-1", lease_seconds=0),
        lambda b: b.renew_lease("gr-1", "gw-1", lease_seconds=MAX_LEASE_SECONDS + 1),
        lambda b: b.renew_lease("gr-1", "gw-1", lease_seconds=10**12),
        lambda b: b.lapse_grants(offered_max_age_seconds=-1),
        lambda b: b.lapse_grants(offered_max_age_seconds=True),
        lambda b: b.lapse_grants(offered_max_age_seconds=MAX_OFFERED_AGE_SECONDS + 1),
        lambda b: b.lapse_grants(offered_max_age_seconds=10**30),
        # Bigint IDs and settlement quantities out of bounds.
        lambda b: b.get_round(0),
        lambda b: b.get_round(2**63),
        lambda b: b.mark_ledger_instruction_applied(0),
        lambda b: b.mark_ledger_instruction_applied(2**63),
        lambda b: b.settle_grant("gr-1", "gw-1", delivered_quantity=2**63, input_tokens=0, output_tokens=0, fee_bps=0),
        lambda b: b.settle_grant(
            "gr-1", "gw-1", delivered_quantity=1, input_tokens=0, output_tokens=0, cached_tokens=MAX_WEIGHTED_TOKENS + 1, fee_bps=0
        ),
        # A new order's id one byte over its own bound (a legal identifier elsewhere).
        lambda b: _place_order_with_id(b, "a" * (MAX_ORDER_ID_BYTES + 1)),
        # An API key hash one byte over its bound.
        lambda b: _place_order_with_id(b, "o1", api_key_hash="a" * (MAX_API_KEY_HASH_BYTES + 1)),
    ],
)
def test_bad_text_limit_and_duration_inputs_fail_before_sql(call: Callable[[AuctionBook], object]) -> None:
    with pytest.raises(RuleError):
        call(_NO_SQL_BOOK)


def _place_order_with_id(book: AuctionBook, order_id: str, *, api_key_hash: str = "") -> object:
    return book.place_order(
        order_id=order_id,
        grade="pro",
        owner="buyer",
        batch_id="batch-1",
        limit_price=50,
        quantity=1,
        hold_microdollars=100,
        lifetime_seconds=60,
        api_key_hash=api_key_hash,
    )


def test_an_order_id_at_its_bound_passes_validation_and_reaches_sql() -> None:
    """The control for the over-long order id above: the same call at exactly the
    bound is not refused by validation, so it goes on to ask for a connection."""
    with pytest.raises(AssertionError, match="SQL"):
        _place_order_with_id(_NO_SQL_BOOK, "a" * MAX_ORDER_ID_BYTES)
    with pytest.raises(AssertionError, match="SQL"):
        _place_order_with_id(_NO_SQL_BOOK, "o1", api_key_hash="a" * MAX_API_KEY_HASH_BYTES)


def test_every_text_argument_of_every_public_method_is_validated_before_sql() -> None:
    """Every text parameter of every public method refuses lone surrogates, NULs,
    non-strings, and values one UTF-8 byte over its bound before any SQL runs."""
    assert MAX_IDENTIFIER_BYTES == 255
    assert MAX_FREE_TEXT_BYTES == 1_000

    # Two-byte UTF-8 characters ("é" = 0xc3 0xa9) ensure a character-count bound fails.
    over_id = "é" * 128  # 128 chars, 256 UTF-8 bytes == MAX_IDENTIFIER_BYTES + 1
    over_free = "é" * 500 + "a"  # 501 chars, 1,001 UTF-8 bytes == MAX_FREE_TEXT_BYTES + 1
    assert len(over_id) < MAX_IDENTIFIER_BYTES and len(over_id.encode("utf-8")) == MAX_IDENTIFIER_BYTES + 1
    assert len(over_free) < MAX_FREE_TEXT_BYTES and len(over_free.encode("utf-8")) == MAX_FREE_TEXT_BYTES + 1

    # (method_name, param_name): (is_identifier, allows_none, allows_empty, invoker)
    table: dict[tuple[str, str], tuple[bool, bool, bool, Callable[[AuctionBook, Any], object]]] = {
        ("add_grade", "grade"): (True, False, False, lambda b, v: b.add_grade(v)),
        ("halt_grade", "grade"): (True, False, False, lambda b, v: b.halt_grade(v, "reason")),
        ("halt_grade", "reason"): (False, False, True, lambda b, v: b.halt_grade("pro", v)),
        ("resume_grade", "grade"): (True, False, False, lambda b, v: b.resume_grade(v)),
        ("place_offer", "offer_id"): (
            True,
            False,
            False,
            lambda b, v: b.place_offer(
                offer_id=v, grade="pro", owner="s", provider="p", model="m", limit_price=10, max_concurrency=1
            ),
        ),
        ("place_offer", "grade"): (
            True,
            False,
            False,
            lambda b, v: b.place_offer(
                offer_id="f1", grade=v, owner="s", provider="p", model="m", limit_price=10, max_concurrency=1
            ),
        ),
        ("place_offer", "owner"): (
            True,
            False,
            False,
            lambda b, v: b.place_offer(
                offer_id="f1", grade="pro", owner=v, provider="p", model="m", limit_price=10, max_concurrency=1
            ),
        ),
        ("place_offer", "provider"): (
            True,
            False,
            False,
            lambda b, v: b.place_offer(
                offer_id="f1", grade="pro", owner="s", provider=v, model="m", limit_price=10, max_concurrency=1
            ),
        ),
        ("place_offer", "model"): (
            True,
            False,
            False,
            lambda b, v: b.place_offer(
                offer_id="f1", grade="pro", owner="s", provider="p", model=v, limit_price=10, max_concurrency=1
            ),
        ),
        ("resume_offer", "offer_id"): (True, False, False, lambda b, v: b.resume_offer(v)),
        ("pause_offer", "offer_id"): (True, False, False, lambda b, v: b.pause_offer(v)),
        ("pause_offer", "paused_for"): (False, False, True, lambda b, v: b.pause_offer("f1", paused_for=v)),
        ("suspend_offer", "offer_id"): (True, False, False, lambda b, v: b.suspend_offer(v)),
        ("lift_offer_suspension", "offer_id"): (True, False, False, lambda b, v: b.lift_offer_suspension(v)),
        ("withdraw_offer", "offer_id"): (True, False, False, lambda b, v: b.withdraw_offer(v)),
        ("change_offer_limit", "offer_id"): (
            True,
            False,
            False,
            lambda b, v: b.change_offer_limit(v, limit_price=10),
        ),
        ("change_offer_capacity", "offer_id"): (
            True,
            False,
            False,
            lambda b, v: b.change_offer_capacity(v, 1),
        ),
        ("place_order", "order_id"): (
            True,
            False,
            False,
            lambda b, v: b.place_order(
                order_id=v,
                grade="pro",
                owner="b",
                batch_id="ba",
                limit_price=10,
                quantity=1,
                hold_microdollars=10,
                lifetime_seconds=60,
            ),
        ),
        ("place_order", "grade"): (
            True,
            False,
            False,
            lambda b, v: b.place_order(
                order_id="o1",
                grade=v,
                owner="b",
                batch_id="ba",
                limit_price=10,
                quantity=1,
                hold_microdollars=10,
                lifetime_seconds=60,
            ),
        ),
        ("place_order", "owner"): (
            True,
            False,
            False,
            lambda b, v: b.place_order(
                order_id="o1",
                grade="pro",
                owner=v,
                batch_id="ba",
                limit_price=10,
                quantity=1,
                hold_microdollars=10,
                lifetime_seconds=60,
            ),
        ),
        ("place_order", "batch_id"): (
            True,
            False,
            False,
            lambda b, v: b.place_order(
                order_id="o1",
                grade="pro",
                owner="b",
                batch_id=v,
                limit_price=10,
                quantity=1,
                hold_microdollars=10,
                lifetime_seconds=60,
            ),
        ),
        # Not an identifier (it may be empty), but its bound is below over_id's 256 bytes.
        ("place_order", "api_key_hash"): (
            True,
            False,
            True,
            lambda b, v: b.place_order(
                order_id="o1",
                grade="pro",
                owner="b",
                batch_id="ba",
                limit_price=10,
                quantity=1,
                hold_microdollars=10,
                lifetime_seconds=60,
                api_key_hash=v,
            ),
        ),
        ("record_hold_result", "order_id"): (True, False, False, lambda b, v: b.record_hold_result(v)),
        ("cancel_order", "order_id"): (True, False, False, lambda b, v: b.cancel_order(v)),
        ("run_round", "grade"): (True, False, False, lambda b, v: b.run_round(v)),
        ("fill_instant", "order_id"): (True, False, False, lambda b, v: b.fill_instant(v)),
        ("claim_grants", "gateway_id"): (True, False, False, lambda b, v: b.claim_grants(v)),
        ("claim_grants", "grade"): (True, True, False, lambda b, v: b.claim_grants("gw-1", grade=v)),
        ("claim_grants", "order_id"): (True, True, False, lambda b, v: b.claim_grants("gw-1", order_id=v)),
        ("ready_orders", "after_order_id"): (True, True, False, lambda b, v: b.ready_orders(after_order_id=v)),
        ("renew_lease", "grant_id"): (True, False, False, lambda b, v: b.renew_lease(v, "gw-1")),
        ("renew_lease", "gateway_id"): (True, False, False, lambda b, v: b.renew_lease("gr-1", v)),
        ("settle_grant", "grant_id"): (
            True,
            False,
            False,
            lambda b, v: b.settle_grant(
                v, "gw-1", delivered_quantity=0, input_tokens=0, output_tokens=0, fee_bps=0
            ),
        ),
        ("settle_grant", "gateway_id"): (
            True,
            False,
            False,
            lambda b, v: b.settle_grant(
                "gr-1", v, delivered_quantity=0, input_tokens=0, output_tokens=0, fee_bps=0
            ),
        ),
        ("lapse_grants", "grade"): (
            True,
            True,
            False,
            lambda b, v: b.lapse_grants(offered_max_age_seconds=60, grade=v),
        ),
        ("pending_ledger_instructions", "order_id"): (
            True,
            True,
            False,
            lambda b, v: b.pending_ledger_instructions(order_id=v),
        ),
        ("get_grade", "grade"): (True, False, False, lambda b, v: b.get_grade(v)),
        ("get_order", "order_id"): (True, False, False, lambda b, v: b.get_order(v)),
        ("get_offer", "offer_id"): (True, False, False, lambda b, v: b.get_offer(v)),
        ("get_grant", "grant_id"): (True, False, False, lambda b, v: b.get_grant(v)),
        ("list_order_grants", "order_id"): (True, False, False, lambda b, v: b.list_order_grants(v)),
        ("list_order_outbox", "order_id"): (True, False, False, lambda b, v: b.list_order_outbox(v)),
    }

    discovered: set[tuple[str, str]] = set()
    for method_name, fn in inspect.getmembers(AuctionBook, predicate=inspect.isfunction):
        if method_name.startswith("_"):
            continue
        hints = get_type_hints(fn)
        for param_name in inspect.signature(fn).parameters:
            if param_name == "self":
                continue
            hint = hints[param_name]
            if hint is str or str in get_args(hint):
                discovered.add((method_name, param_name))
    assert set(table) == discovered

    for (method_name, param_name), (is_id, allows_none, allows_empty, invoke) in sorted(table.items()):
        bad_values: list[object] = [
            "bad\ud800value",
            "bad\x00value",
            123,
            b"bytes",
            over_id if is_id else over_free,
            "x" * 6_000,
        ]
        if not allows_none:
            bad_values.append(None)
        if not allows_empty:
            bad_values.append("")
        for bad in bad_values:
            with pytest.raises(RuleError, match=".") as exc_info:
                invoke(_NO_SQL_BOOK, bad)
            assert exc_info.value, f"{method_name}({param_name}={bad!r}) did not raise RuleError"


def test_every_bool_argument_of_every_public_method_is_validated_before_sql() -> None:
    """H8: every bool parameter of every public method refuses non-bools before SQL."""
    table: dict[tuple[str, str], Callable[[AuctionBook, Any], object]] = {
        ("place_offer", "reveal_provider"): lambda b, v: b.place_offer(
            offer_id="f1",
            grade="pro",
            owner="s",
            provider="p",
            model="m",
            limit_price=10,
            max_concurrency=1,
            reveal_provider=v,
        ),
        ("place_offer", "activate_on_create"): lambda b, v: b.place_offer(
            offer_id="f1", grade="pro", owner="s", provider="p", model="m",
            limit_price=10, max_concurrency=1, activate_on_create=v,
        ),
        ("record_hold_result", "refused"): lambda b, v: b.record_hold_result("o1", refused=v),
        ("run_round", "once_per_minute"): lambda b, v: b.run_round("pro", once_per_minute=v),
        ("fill_instant", "expire_only"): lambda b, v: b.fill_instant("o1", expire_only=v),
        ("place_order", "instant"): lambda b, v: b.place_order(
            order_id="o1",
            grade="pro",
            owner="buyer",
            batch_id="b1",
            limit_price=1,
            quantity=1,
            hold_microdollars=1,
            lifetime_seconds=60,
            instant=v,
        ),
        ("place_order", "key_limits"): lambda b, v: b.place_order(
            order_id="o1",
            grade="pro",
            owner="buyer",
            batch_id="b1",
            limit_price=1,
            quantity=1,
            hold_microdollars=1,
            lifetime_seconds=60,
            key_limits=v,
        ),
    }

    discovered: set[tuple[str, str]] = set()
    for method_name, fn in inspect.getmembers(AuctionBook, predicate=inspect.isfunction):
        if method_name.startswith("_"):
            continue
        hints = get_type_hints(fn)
        for param_name in inspect.signature(fn).parameters:
            if param_name == "self":
                continue
            hint = hints[param_name]
            if hint is bool or bool in get_args(hint):
                discovered.add((method_name, param_name))
    assert set(table) == discovered

    for (method_name, param_name), invoke in sorted(table.items()):
        for bad in (1, 0, "yes", None):
            with pytest.raises(RuleError, match="boolean") as exc_info:
                invoke(_NO_SQL_BOOK, bad)
            assert exc_info.value, f"{method_name}({param_name}={bad!r}) did not raise RuleError"


def test_book_docstrings_document_clock_leases_lapse_and_outbox_rules() -> None:
    mod_doc = " ".join((book_mod.__doc__ or "").split())
    assert "order placement" in mod_doc
    assert "lapse sweeps" in mod_doc
    assert "two safe exceptions" in mod_doc
    assert "(created_at, grant_id)" in mod_doc
    assert "has_more" in mod_doc

    for method in (AuctionBook.renew_lease, AuctionBook.settle_grant):
        doc = " ".join((method.__doc__ or "").split())
        assert "lapse_grants" in doc
        assert "locks the grant first wins" in doc

    settle_doc = " ".join((AuctionBook.settle_grant.__doc__ or "").split())
    assert "canonical results" in settle_doc
    assert "weighted_tokens" in settle_doc
    assert "fee_bps" in settle_doc

    lapse_doc = " ".join((AuctionBook.lapse_grants.__doc__ or "").split())
    assert "has_more" in lapse_doc
    assert "locked by other transactions" in lapse_doc

    outbox_doc = " ".join((AuctionBook.pending_ledger_instructions.__doc__ or "").split())
    assert "record_hold_result" in outbox_doc
    assert "refused" in outbox_doc
    assert "after_outbox_id" in outbox_doc
    assert "watermark" in outbox_doc
    assert "behind the cursor" in outbox_doc
    assert "after_outbox_id=0" in mod_doc

    run_round_doc = " ".join((AuctionBook.run_round.__doc__ or "").split())
    assert "now <= last_cleared_at" in run_round_doc
    assert "ConflictError" in run_round_doc
    assert "once_per_minute=True" in run_round_doc
    assert "same UTC calendar minute" in run_round_doc
    assert "once_per_minute=False" in run_round_doc
    assert "min_interval_seconds" not in run_round_doc
    assert run_round_doc.index("now <= last_cleared_at") < run_round_doc.index("too_soon=True")

    halt_doc = " ".join((AuctionBook.halt_grade.__doc__ or "").split())
    assert "already-halted" in halt_doc
    assert "first halt's reason" in halt_doc
    assert "no second" in halt_doc and "grade_halted" in halt_doc

    resume_doc = " ".join((AuctionBook.resume_grade.__doc__ or "").split())
    assert "not halted" in resume_doc
    assert "does nothing" in resume_doc
    assert "no ``grade_resumed`` event" in resume_doc


def test_verify_book_statuses_refuses_divergent_status_set() -> None:
    """G7: import-time check fails if BOOK_STATUSES diverges from the partial index."""
    book_mod._verify_book_statuses()
    with pytest.raises(RuntimeError, match="BOOK_STATUSES"):
        book_mod._verify_book_statuses(frozenset({OrderStatus.NEW}))
    with pytest.raises(RuntimeError, match="BOOK_STATUSES"):
        book_mod._verify_book_statuses(
            frozenset({OrderStatus.NEW, OrderStatus.PARTIALLY_FILLED, OrderStatus.FILLED})
        )


# --- Scratch PostgreSQL fixtures and global invariant checker ----------------


@dataclass(slots=True)
class BookEnv:
    book: AuctionBook
    pool: ConnectionPool[Any]
    admin: psycopg.Connection[Any]
    dsn: str
    schema: str
    extra_options: str = ""

    def _options(self, *, lock_timeout_ms: int | None = None) -> str:
        opts = f"-c search_path={self.schema}"
        if self.extra_options:
            opts += f" {self.extra_options}"
        if lock_timeout_ms is not None:
            opts += f" -c lock_timeout={lock_timeout_ms}ms"
        return opts

    def make_pool(self, *, max_size: int = 2, lock_timeout_ms: int | None = None) -> ConnectionPool[Any]:
        return ConnectionPool(
            conninfo=self.dsn,
            kwargs={"options": self._options(lock_timeout_ms=lock_timeout_ms)},
            min_size=1,
            max_size=max_size,
            open=True,
        )

    def open_raw_connection(self, *, autocommit: bool = False, lock_timeout_ms: int | None = None) -> psycopg.Connection[Any]:
        return psycopg.connect(
            self.dsn, autocommit=autocommit, options=self._options(lock_timeout_ms=lock_timeout_ms)
        )

    def expire_order_deadline(
        self, order_id: str, *, past_seconds: int = 5, now: datetime | None = None
    ) -> datetime:
        """Shift an order's created_at and deadline equally into the past so
        deadline <= now while preserving (deadline - created_at)."""
        with self.pool.connection() as conn, conn.transaction():
            if now is None:
                row = conn.execute(
                    """
                    UPDATE auction_orders
                    SET created_at = created_at - (deadline - now()) - (%s * interval '1 second'),
                        deadline = now() - (%s * interval '1 second')
                    WHERE order_id = %s
                    RETURNING deadline
                    """,
                    [past_seconds, past_seconds, order_id],
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    UPDATE auction_orders
                    SET created_at = created_at - (deadline - %s::timestamptz) - (%s * interval '1 second'),
                        deadline = %s::timestamptz - (%s * interval '1 second')
                    WHERE order_id = %s
                    RETURNING deadline
                    """,
                    [now, past_seconds, now, past_seconds, order_id],
                ).fetchone()
            assert row is not None
            return row[0]

    def expire_grant_lease(
        self, grant_id: str, *, past_seconds: int = 5, now: datetime | None = None
    ) -> None:
        with self.pool.connection() as conn, conn.transaction():
            if now is None:
                conn.execute(
                    """
                    UPDATE auction_grants
                    SET lease_expires_at = now() - (%s * interval '1 second')
                    WHERE grant_id = %s
                    """,
                    [past_seconds, grant_id],
                )
            else:
                conn.execute(
                    """
                    UPDATE auction_grants
                    SET lease_expires_at = %s::timestamptz - (%s * interval '1 second')
                    WHERE grant_id = %s
                    """,
                    [now, past_seconds, grant_id],
                )

    def age_offered_grant(
        self, grant_id: str, *, age_seconds: int, now: datetime | None = None
    ) -> datetime:
        with self.pool.connection() as conn, conn.transaction():
            if now is None:
                row = conn.execute(
                    """
                    UPDATE auction_grants
                    SET created_at = now() - (%s * interval '1 second')
                    WHERE grant_id = %s
                    RETURNING created_at
                    """,
                    [age_seconds, grant_id],
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    UPDATE auction_grants
                    SET created_at = %s::timestamptz - (%s * interval '1 second')
                    WHERE grant_id = %s
                    RETURNING created_at
                    """,
                    [now, age_seconds, grant_id],
                ).fetchone()
            assert row is not None
            return row[0]

    def list_events(self, *, order_id: str | None = None) -> list[tuple[str, str, str | None, str | None, int | None, str | None, dict[str, Any]]]:
        with self.pool.connection() as conn, conn.transaction():
            if order_id is None:
                rows = conn.execute(
                    "SELECT kind, grade, order_id, offer_id, clear_id, grant_id, detail "
                    "FROM auction_events ORDER BY event_id ASC"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT kind, grade, order_id, offer_id, clear_id, grant_id, detail "
                    "FROM auction_events WHERE order_id = %s ORDER BY event_id ASC",
                    [order_id],
                ).fetchall()
            return [tuple(r) for r in rows]  # type: ignore[misc]

    def assert_invariants(self) -> None:
        assert_book_invariants(self.pool)


def assert_book_invariants(pool: ConnectionPool[Any]) -> None:
    """Check every cross-table invariant required by the design and schema."""
    with pool.connection() as conn, conn.transaction():
        orders = conn.execute(
            """
            SELECT order_id, status, quantity, open_quantity, granted_quantity,
                   done_quantity, hold_microdollars, charged_microdollars
            FROM auction_orders
            ORDER BY order_id
            """
        ).fetchall()
        offers = conn.execute(
            """
            SELECT offer_id, status, paused_for, max_concurrency, in_flight
            FROM auction_offers
            ORDER BY offer_id
            """
        ).fetchall()
        grants = conn.execute(
            """
            SELECT grant_id, clear_id, order_id, offer_id, quantity, price,
                   status, delivered_quantity, weighted_tokens, charged_microdollars
            FROM auction_grants
            ORDER BY grant_id
            """
        ).fetchall()
        outbox = conn.execute(
            """
            SELECT outbox_id, kind, order_id, grant_id, amount_microdollars,
                   provider_microdollars, fee_microdollars, applied_at, refused
            FROM auction_ledger_outbox
            ORDER BY outbox_id
            """
        ).fetchall()
        rounds = conn.execute(
            "SELECT clear_id, price, volume FROM auction_clears ORDER BY clear_id"
        ).fetchall()

    grants_by_order: dict[str, list[tuple[Any, ...]]] = {}
    grants_by_offer: dict[str, list[tuple[Any, ...]]] = {}
    grants_by_round: dict[int, list[tuple[Any, ...]]] = {}
    grants_by_id: dict[str, tuple[Any, ...]] = {}
    for g in grants:
        grants_by_id[g[0]] = g
        grants_by_round.setdefault(g[1], []).append(g)
        grants_by_order.setdefault(g[2], []).append(g)
        grants_by_offer.setdefault(g[3], []).append(g)

    outbox_by_order: dict[str, list[tuple[Any, ...]]] = {}
    charges_by_grant: dict[str, list[tuple[Any, ...]]] = {}
    for row in outbox:
        outbox_by_order.setdefault(row[2], []).append(row)
        if row[1] == "charge":
            # provider + fee = charge on every charge instruction.
            assert row[4] > 0
            assert row[5] + row[6] == row[4]
            charges_by_grant.setdefault(row[3], []).append(row)
        else:
            assert row[5] == 0 and row[6] == 0

    for g in grants:
        gid, _cid, _oid, _fid, _qty, _price, status, _deliv, _wt, charged = g
        c_rows = charges_by_grant.get(gid, [])
        if status == "settled" and charged > 0:
            assert len(c_rows) == 1
            assert c_rows[0][4] == charged
        else:
            assert c_rows == []

    for o in orders:
        oid, status, qty, open_q, granted_q, done_q, hold, charged = o
        # Every order row builds a valid OrderState.
        state = OrderState(
            status=OrderStatus(status),
            quantity=qty,
            open=open_q,
            granted=granted_q,
            done=done_q,
        )
        # Order's charged total equals the sum of its grants' charges.
        order_grants = grants_by_order.get(oid, [])
        assert charged == sum(g[9] for g in order_grants)
        # Active grants sum equals order.granted.
        active_granted = sum(g[4] for g in order_grants if g[6] in ("offered", "claimed"))
        assert granted_q == active_granted

        rows = outbox_by_order.get(oid, [])
        holds = [r for r in rows if r[1] == "hold"]
        releases = [r for r in rows if r[1] == "release"]
        assert len(holds) == 1
        assert holds[0][4] == hold
        if state.is_final:
            # For every final order: hold = charged + release amount and exactly one release.
            assert len(releases) == 1
            assert hold == charged + releases[0][4]
        else:
            # No release exists for an order that is not final.
            assert releases == []

    for f in offers:
        fid, _status, _paused_for, max_c, in_flight = f
        free_capacity(max_c, in_flight)
        # Offer's granted-work count equals the sum of its offered and claimed grants.
        offer_grants = grants_by_offer.get(fid, [])
        expected_in_flight = sum(g[4] for g in offer_grants if g[6] in ("offered", "claimed"))
        assert in_flight == expected_in_flight

    for cid, price, volume in rounds:
        r_grants = grants_by_round.get(cid, [])
        assert volume == sum(g[4] for g in r_grants)
        if price is None:
            assert r_grants == []
        else:
            assert all(g[5] == price for g in r_grants)


@pytest.fixture(scope="module")
def pg_dsn() -> str:
    dsn = os.environ.get("TR_CONFORMANCE_POSTGRES_DSN")
    if not dsn:
        pytest.skip("set TR_CONFORMANCE_POSTGRES_DSN to test AuctionBook against PostgreSQL")
    return dsn


@pytest.fixture(scope="module")
def admin_conn(pg_dsn: str) -> Iterator[psycopg.Connection[Any]]:
    with psycopg.connect(pg_dsn, autocommit=True) as conn:
        yield conn


class _ExistingConnPool:
    """Pool stand-in that yields one already-open raw PostgreSQL connection."""

    def __init__(self, conn: psycopg.Connection[Any]) -> None:
        self._conn = conn

    @contextmanager
    def connection(self) -> Iterator[psycopg.Connection[Any]]:
        yield self._conn


class _PreStartedPool:
    """Pool stand-in that opens a raw transaction, records ``now()``, runs
    ``before_yield(t0)`` while the outer transaction is stalled, then yields it."""

    def __init__(self, env: BookEnv, before_yield: Callable[[datetime], None]) -> None:
        self._env = env
        self._before_yield = before_yield
        self.txn_start: datetime | None = None

    @contextmanager
    def connection(self) -> Iterator[psycopg.Connection[Any]]:
        with self._env.open_raw_connection(autocommit=False) as raw, raw.transaction():
            row = raw.execute("SELECT now()").fetchone()
            assert row is not None
            self.txn_start = row[0]
            self._before_yield(row[0])
            yield raw


def _create_env(
    dsn: str,
    admin: psycopg.Connection[Any],
    *,
    max_size: int = 6,
    extra_options: str = "",
) -> BookEnv:
    schema = f"auction_book_test_{uuid.uuid4().hex}"
    admin.execute(f'CREATE SCHEMA "{schema}"')
    opts = f"-c search_path={schema}"
    if extra_options:
        opts += f" {extra_options}"
    pool = ConnectionPool(
        conninfo=dsn,
        kwargs={"options": opts},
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
    return BookEnv(
        book=book, pool=pool, admin=admin, dsn=dsn, schema=schema, extra_options=extra_options
    )


def _destroy_env(env: BookEnv) -> None:
    env.pool.close()
    env.admin.execute(f'DROP SCHEMA "{env.schema}" CASCADE')


@pytest.fixture()
def env(pg_dsn: str, admin_conn: psycopg.Connection[Any]) -> Iterator[BookEnv]:
    book_env = _create_env(pg_dsn, admin_conn)
    try:
        yield book_env
    finally:
        _destroy_env(book_env)


@pytest.fixture()
def ny_env(pg_dsn: str, admin_conn: psycopg.Connection[Any]) -> Iterator[BookEnv]:
    book_env = _create_env(pg_dsn, admin_conn, extra_options="-c TimeZone=America/New_York")
    try:
        yield book_env
    finally:
        _destroy_env(book_env)


@pytest.fixture()
def seqscan_env(pg_dsn: str, admin_conn: psycopg.Connection[Any]) -> Iterator[BookEnv]:
    book_env = _create_env(
        pg_dsn,
        admin_conn,
        extra_options="-c enable_indexscan=off -c enable_indexonlyscan=off -c enable_bitmapscan=off",
    )
    try:
        yield book_env
    finally:
        _destroy_env(book_env)


# --- (a) Worked scenarios ----------------------------------------------------


def test_full_lifecycle_place_fund_round_claim_renew_settle_release(env: BookEnv) -> None:
    book = env.book
    # apply_schema is idempotent.
    book.apply_schema()

    grade = book.add_grade("advanced")
    assert grade == Grade("advanced", False, "", None)
    assert book.get_grade("advanced") == grade
    assert book.get_grade("missing") is None

    offer = book.place_offer(
        offer_id="off-1",
        grade="advanced",
        owner="acct-seller",
        provider="prov-1",
        model="m/large",
        limit_price=30_000_000,
        max_concurrency=10,
        reveal_provider=True,
    )
    assert offer.status is OfferStatus.PAUSED
    assert offer.paused_for == ""
    assert offer.in_flight == 0
    assert offer.free_capacity == 10
    assert offer.reveal_provider is True

    offer = book.resume_offer("off-1")
    assert offer.status is OfferStatus.LIVE
    assert book.get_offer("off-1") == offer
    assert book.get_offer("missing") is None

    ceiling = 50_000_000
    requests = [(100_000, 10_000)] * 4
    hold = order_hold_microdollars(ceiling, requests)
    order = book.place_order(
        order_id="ord-1",
        grade="advanced",
        owner="acct-buyer",
        batch_id="batch-1",
        limit_price=ceiling,
        quantity=4,
        hold_microdollars=hold,
        lifetime_seconds=3600,
        on_deadline=OnDeadline.SPOT,
    )
    assert order.state == OrderState(OrderStatus.PENDING_NEW, 4, 4, 0, 0)
    assert order.deadline - order.created_at == timedelta(seconds=3600)
    assert order.hold_microdollars == hold
    assert order.charged_microdollars == 0

    # Pending order is not in the book yet: a round trades nothing.
    empty_round = book.run_round("advanced")
    assert not empty_round.halted
    assert empty_round.round is not None
    assert empty_round.round.price is None
    assert empty_round.round.volume == 0
    assert empty_round.grants == ()
    assert book.get_round(empty_round.round.clear_id) == empty_round.round
    assert book.get_round(999_999) is None

    # Hold instruction is pending.
    pending = book.pending_ledger_instructions()
    assert len(pending) == 1
    assert pending[0].kind is OutboxKind.HOLD
    assert pending[0].order_id == "ord-1"
    assert pending[0].amount_microdollars == hold
    assert pending[0].idempotency_key == "hold:ord-1"
    assert pending[0].applied_at is None
    assert pending[0].refused is False

    # Fund the order.
    funded = book.record_hold_result("ord-1", refused=False)
    assert funded.state == OrderState(OrderStatus.NEW, 4, 4, 0, 0)
    assert book.pending_ledger_instructions() == ()

    # Clear the round.
    result = book.run_round("advanced")
    assert not result.halted
    assert result.expired_order_ids == ()
    assert result.self_match_blocked == ()
    assert result.round is not None
    assert (result.round.price, result.round.volume, result.round.demand_at_price, result.round.supply_at_price) == (
        30_000_000,
        4,
        4,
        10,
    )
    assert len(result.grants) == 1
    grant = result.grants[0]
    assert grant.status is GrantStatus.OFFERED
    assert grant.quantity == 4
    assert grant.price == 30_000_000
    assert grant.buyer == "acct-buyer"
    assert grant.seller == "acct-seller"
    assert grant.claimed_by is None
    assert grant.lease_expires_at is None

    order_after_fill = book.get_order("ord-1")
    assert order_after_fill is not None
    assert order_after_fill.state == OrderState(OrderStatus.FILLED, 4, 0, 4, 0)
    offer_after_fill = book.get_offer("off-1")
    assert offer_after_fill is not None
    assert offer_after_fill.in_flight == 4
    assert offer_after_fill.free_capacity == 6
    assert book.list_order_grants("ord-1") == (grant,)

    # Claim and renew lease.
    claimed = book.claim_grants("gw-1", limit=5, lease_seconds=60)
    assert len(claimed) == 1
    assert claimed[0].grant_id == grant.grant_id
    assert claimed[0].status is GrantStatus.CLAIMED
    assert claimed[0].claimed_by == "gw-1"
    assert claimed[0].lease_expires_at is not None

    renewed = book.renew_lease(grant.grant_id, "gw-1", lease_seconds=600)
    assert renewed.lease_expires_at is not None
    assert renewed.lease_expires_at > claimed[0].lease_expires_at

    # Settle in full.
    usage = {"input_tokens": 200_000, "output_tokens": 30_000, "cached_tokens": 50_000}
    expected_wt = weighted_tokens(**usage)
    expected_charge = usage_cost_microdollars(30_000_000, **usage)
    expected_provider, expected_fee = split_fee(expected_charge, 1500)

    settled = book.settle_grant(
        grant.grant_id,
        "gw-1",
        delivered_quantity=4,
        fee_bps=1500,
        **usage,
    )
    assert settled.status is GrantStatus.SETTLED
    assert settled.claimed_by == "gw-1"
    assert settled.lease_expires_at is None
    assert settled.delivered_quantity == 4
    assert settled.weighted_tokens == expected_wt
    assert settled.charged_microdollars == expected_charge
    assert book.get_grant(grant.grant_id) == settled
    assert book.get_grant("missing") is None

    final_order = book.get_order("ord-1")
    assert final_order is not None
    assert final_order.state == OrderState(OrderStatus.FILLED, 4, 0, 0, 4)
    assert final_order.state.is_final
    assert final_order.charged_microdollars == expected_charge

    final_offer = book.get_offer("off-1")
    assert final_offer is not None
    assert final_offer.in_flight == 0

    outbox = book.list_order_outbox("ord-1")
    assert [row.kind for row in outbox] == [OutboxKind.HOLD, OutboxKind.CHARGE, OutboxKind.RELEASE]
    charge_row, release_row = outbox[1], outbox[2]
    assert (charge_row.grant_id, charge_row.amount_microdollars, charge_row.provider_microdollars, charge_row.fee_microdollars) == (
        grant.grant_id,
        expected_charge,
        expected_provider,
        expected_fee,
    )
    assert release_row.grant_id is None
    assert release_row.amount_microdollars == hold - expected_charge
    assert hold == expected_charge + release_row.amount_microdollars

    # Outbox ordering guard: cannot mark release applied before charge.
    with pytest.raises(RuleError, match="earlier instruction"):
        book.mark_ledger_instruction_applied(release_row.outbox_id)

    # Worker drains charge then release.
    pending_after = book.pending_ledger_instructions(order_id="ord-1")
    assert [row.outbox_id for row in pending_after] == [charge_row.outbox_id, release_row.outbox_id]
    applied_charge = book.mark_ledger_instruction_applied(charge_row.outbox_id)
    assert applied_charge.applied_at is not None
    applied_release = book.mark_ledger_instruction_applied(release_row.outbox_id)
    assert applied_release.applied_at is not None
    assert book.pending_ledger_instructions() == ()

    events = env.list_events()
    event_kinds = [e[0] for e in events]
    assert event_kinds == [
        "grade_added",
        "offer_placed",
        "offer_resumed",
        "order_placed",
        "round_cleared",
        "order_funded",
        "grant_created",
        "round_cleared",
        "grant_claimed",
        "grant_lease_renewed",
        "grant_settled",
    ]
    assert events[-1][6] == {
        "gateway_id": "gw-1",
        "delivered_quantity": 4,
        "undelivered_quantity": 0,
        "weighted_tokens": expected_wt,
        "charged_microdollars": expected_charge,
        "provider_microdollars": expected_provider,
        "fee_microdollars": expected_fee,
    }

    env.assert_invariants()


def test_partial_delivery_reopens_work_and_zero_delivery_reopens_all(env: BookEnv) -> None:
    book = env.book
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-1",
        grade="pro",
        owner="seller",
        provider="p1",
        model="m1",
        limit_price=100_000_000,
        max_concurrency=10,
    )
    book.resume_offer("off-1")

    hold = order_hold_microdollars(100_000_000, [(100_000, 10_000)] * 10)
    book.place_order(
        order_id="ord-1",
        grade="pro",
        owner="buyer",
        batch_id="b-1",
        limit_price=100_000_000,
        quantity=10,
        hold_microdollars=hold,
        lifetime_seconds=3600,
    )
    book.record_hold_result("ord-1", refused=False)

    # Round 1 grants all 10; settle delivers 0 -> reopens all 10 back to NEW, no charge.
    r1 = book.run_round("pro")
    g1 = book.claim_grants("gw-1", limit=1)[0]
    assert g1.grant_id == r1.grants[0].grant_id
    s1 = book.settle_grant(
        g1.grant_id, "gw-1", delivered_quantity=0, input_tokens=0, output_tokens=0, fee_bps=500
    )
    assert (s1.delivered_quantity, s1.weighted_tokens, s1.charged_microdollars) == (0, 0, 0)
    ord_after_zero = book.get_order("ord-1")
    assert ord_after_zero is not None
    assert ord_after_zero.state == OrderState(OrderStatus.NEW, 10, 10, 0, 0)
    assert [r.kind for r in book.list_order_outbox("ord-1")] == [OutboxKind.HOLD]

    # Round 2 grants all 10 again; settle delivers 4 -> PARTIALLY_FILLED (open=6, done=4).
    r2 = book.run_round("pro")
    g2 = book.claim_grants("gw-1", limit=1)[0]
    assert g2.grant_id == r2.grants[0].grant_id
    s2 = book.settle_grant(
        g2.grant_id, "gw-1", delivered_quantity=4, input_tokens=40_000, output_tokens=5_000, fee_bps=1000
    )
    charge2 = usage_cost_microdollars(100_000_000, input_tokens=40_000, output_tokens=5_000)
    assert s2.charged_microdollars == charge2
    ord_partial = book.get_order("ord-1")
    assert ord_partial is not None
    assert ord_partial.state == OrderState(OrderStatus.PARTIALLY_FILLED, 10, 6, 0, 4)
    assert not ord_partial.state.is_final
    assert [r.kind for r in book.list_order_outbox("ord-1")] == [OutboxKind.HOLD, OutboxKind.CHARGE]

    # Round 3 fills remaining 6; settle delivers 6 with tiny usage whose charge rounds to 0.
    r3 = book.run_round("pro")
    assert r3.round is not None and r3.round.volume == 6
    g3 = book.claim_grants("gw-1", limit=1)[0]
    s3 = book.settle_grant(
        g3.grant_id, "gw-1", delivered_quantity=6, input_tokens=0, output_tokens=0, cached_tokens=4, fee_bps=1000
    )
    assert s3.weighted_tokens == 4
    assert s3.charged_microdollars == 0  # 4 * 100_000_000 / 10^9 = 0.4 -> rounds to 0

    ord_final = book.get_order("ord-1")
    assert ord_final is not None
    assert ord_final.state == OrderState(OrderStatus.FILLED, 10, 0, 0, 10)
    assert ord_final.state.is_final
    assert ord_final.charged_microdollars == charge2
    outbox = book.list_order_outbox("ord-1")
    # Zero-charge grant gets no charge row, and final order gets one release.
    assert [r.kind for r in outbox] == [OutboxKind.HOLD, OutboxKind.CHARGE, OutboxKind.RELEASE]
    assert outbox[2].amount_microdollars == hold - charge2

    env.assert_invariants()


def test_cancel_before_hold_answered_landed_refused_and_plain_reject(env: BookEnv) -> None:
    book = env.book
    book.add_grade("pro")

    # Order A: canceled while pending_new, then hold lands.
    book.place_order(
        order_id="ord-a",
        grade="pro",
        owner="buyer",
        batch_id="b-a",
        limit_price=50,
        quantity=3,
        hold_microdollars=500,
        lifetime_seconds=300,
    )
    canceled_a = book.cancel_order("ord-a")
    assert canceled_a.state == OrderState(OrderStatus.CANCELED, 3, 0, 0, 0)
    assert canceled_a.state.is_final
    outbox_a = book.list_order_outbox("ord-a")
    assert [r.kind for r in outbox_a] == [OutboxKind.HOLD, OutboxKind.RELEASE]
    assert outbox_a[1].amount_microdollars == 500

    # Release cannot be applied before hold is answered.
    with pytest.raises(RuleError, match="earlier instruction"):
        book.mark_ledger_instruction_applied(outbox_a[1].outbox_id)

    after_land = book.record_hold_result("ord-a", refused=False)
    assert after_land.state == OrderState(OrderStatus.CANCELED, 3, 0, 0, 0)
    outbox_a2 = book.list_order_outbox("ord-a")
    assert len(outbox_a2) == 2
    assert outbox_a2[0].applied_at is not None and outbox_a2[0].refused is False
    assert outbox_a2[1].applied_at is None
    applied_rel = book.mark_ledger_instruction_applied(outbox_a2[1].outbox_id)
    assert applied_rel.applied_at is not None

    # Order B: canceled while pending_new, then hold is refused -> stays canceled (not rejected).
    book.place_order(
        order_id="ord-b",
        grade="pro",
        owner="buyer",
        batch_id="b-b",
        limit_price=50,
        quantity=3,
        hold_microdollars=700,
        lifetime_seconds=300,
    )
    book.cancel_order("ord-b")
    after_refuse = book.record_hold_result("ord-b", refused=True)
    assert after_refuse.state == OrderState(OrderStatus.CANCELED, 3, 0, 0, 0)
    outbox_b = book.list_order_outbox("ord-b")
    assert [r.kind for r in outbox_b] == [OutboxKind.HOLD, OutboxKind.RELEASE]
    assert outbox_b[0].applied_at is not None and outbox_b[0].refused is True
    assert outbox_b[1].amount_microdollars == 700

    # Order C: pending_new and hold is refused -> becomes rejected and gets release.
    book.place_order(
        order_id="ord-c",
        grade="pro",
        owner="buyer",
        batch_id="b-c",
        limit_price=50,
        quantity=3,
        hold_microdollars=900,
        lifetime_seconds=300,
    )
    rejected_c = book.record_hold_result("ord-c", refused=True)
    assert rejected_c.state == OrderState(OrderStatus.REJECTED, 3, 0, 0, 0)
    assert rejected_c.state.is_final
    outbox_c = book.list_order_outbox("ord-c")
    assert [r.kind for r in outbox_c] == [OutboxKind.HOLD, OutboxKind.RELEASE]
    assert outbox_c[0].applied_at is not None and outbox_c[0].refused is True
    assert outbox_c[1].amount_microdollars == 900

    env.assert_invariants()


def test_cancel_with_work_granted_settles_and_lapses_without_reopening(env: BookEnv) -> None:
    book = env.book
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-1",
        grade="pro",
        owner="seller",
        provider="p1",
        model="m1",
        limit_price=100_000_000,
        max_concurrency=4,
    )
    book.resume_offer("off-1")

    # Order 1: 10 requested, 4 granted, canceled -> partial settle of 3 closes the 1 undelivered.
    book.place_order(
        order_id="ord-1",
        grade="pro",
        owner="buyer",
        batch_id="b-1",
        limit_price=100_000_000,
        quantity=10,
        hold_microdollars=10_000_000,
        lifetime_seconds=3600,
    )
    book.record_hold_result("ord-1", refused=False)
    r1 = book.run_round("pro")
    assert len(r1.grants) == 1 and r1.grants[0].quantity == 4

    canceled = book.cancel_order("ord-1")
    assert canceled.state == OrderState(OrderStatus.CANCELED, 10, 0, 4, 0)
    assert not canceled.state.is_final
    assert [r.kind for r in book.list_order_outbox("ord-1")] == [OutboxKind.HOLD]

    g1 = book.claim_grants("gw-1", limit=1)[0]
    book.settle_grant(g1.grant_id, "gw-1", delivered_quantity=3, input_tokens=10_000, output_tokens=0, fee_bps=500)
    charge = usage_cost_microdollars(100_000_000, input_tokens=10_000, output_tokens=0)

    final_1 = book.get_order("ord-1")
    assert final_1 is not None
    assert final_1.state == OrderState(OrderStatus.CANCELED, 10, 0, 0, 3)
    assert final_1.state.closed == 7
    assert final_1.state.is_final
    outbox_1 = book.list_order_outbox("ord-1")
    assert [r.kind for r in outbox_1] == [OutboxKind.HOLD, OutboxKind.CHARGE, OutboxKind.RELEASE]
    assert outbox_1[2].amount_microdollars == 10_000_000 - charge

    # Order 2: 4 granted, canceled, then grant lapses -> final with full release.
    book.place_order(
        order_id="ord-2",
        grade="pro",
        owner="buyer",
        batch_id="b-2",
        limit_price=100_000_000,
        quantity=4,
        hold_microdollars=2_000_000,
        lifetime_seconds=3600,
    )
    book.record_hold_result("ord-2", refused=False)
    r2 = book.run_round("pro")
    g2_id = r2.grants[0].grant_id
    book.cancel_order("ord-2")
    env.age_offered_grant(g2_id, age_seconds=120)
    lapsed = book.lapse_grants(offered_max_age_seconds=60)
    assert lapsed.has_more is False
    assert [g.grant_id for g in lapsed.grants] == [g2_id]

    final_2 = book.get_order("ord-2")
    assert final_2 is not None
    assert final_2.state == OrderState(OrderStatus.CANCELED, 4, 0, 0, 0)
    assert final_2.state.is_final
    outbox_2 = book.list_order_outbox("ord-2")
    assert [r.kind for r in outbox_2] == [OutboxKind.HOLD, OutboxKind.RELEASE]
    assert outbox_2[1].amount_microdollars == 2_000_000

    env.assert_invariants()


def test_deadline_passing_with_work_open_and_with_all_work_granted(env: BookEnv) -> None:
    book = env.book
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-1",
        grade="pro",
        owner="seller",
        provider="p1",
        model="m1",
        limit_price=50_000_000,
        max_concurrency=10,
    )
    book.resume_offer("off-1")

    # ord-open: 5 open, never matched before deadline.
    book.place_order(
        order_id="ord-open",
        grade="pro",
        owner="buyer-1",
        batch_id="b-open",
        limit_price=40_000_000,  # below offer, stays open
        quantity=5,
        hold_microdollars=500_000,
        lifetime_seconds=60,
        on_deadline=OnDeadline.CANCEL,
    )
    book.record_hold_result("ord-open", refused=False)

    # ord-partial: 6 requested, 4 will be granted when capacity=4, 2 stay open.
    book.change_offer_capacity("off-1", 4)
    book.place_order(
        order_id="ord-partial",
        grade="pro",
        owner="buyer-2",
        batch_id="b-partial",
        limit_price=60_000_000,
        quantity=6,
        hold_microdollars=600_000,
        lifetime_seconds=120,
        on_deadline=OnDeadline.SPOT,
    )
    book.record_hold_result("ord-partial", refused=False)
    r1 = book.run_round("pro")
    assert r1.round is not None and r1.round.volume == 4
    g_partial = book.claim_grants("gw-1", limit=1)[0]

    # ord-filled-ok & ord-filled-reopen: all work granted before deadline.
    book.change_offer_capacity("off-1", 10)  # 6 free
    book.place_order(
        order_id="ord-filled-ok",
        grade="pro",
        owner="buyer-3",
        batch_id="b-fok",
        limit_price=70_000_000,
        quantity=3,
        hold_microdollars=300_000,
        lifetime_seconds=120,
    )
    book.place_order(
        order_id="ord-filled-reopen",
        grade="pro",
        owner="buyer-4",
        batch_id="b-freopen",
        limit_price=70_000_000,
        quantity=3,
        hold_microdollars=300_000,
        lifetime_seconds=120,
    )
    book.record_hold_result("ord-filled-ok", refused=False)
    book.record_hold_result("ord-filled-reopen", refused=False)
    # Pause ord-partial's open work? No, capacity is 6 free and ord-filled-* outrank ord-partial (70M > 60M)!
    r2 = book.run_round("pro")
    assert r2.round is not None and r2.round.volume == 6
    claimed_2 = book.claim_grants("gw-1", limit=2)
    grant_by_order = {g.order_id: g for g in claimed_2}
    assert set(grant_by_order) == {"ord-filled-ok", "ord-filled-reopen"}

    # Expire ALL four deadlines!
    for oid in ("ord-open", "ord-partial", "ord-filled-ok", "ord-filled-reopen"):
        env.expire_order_deadline(oid)

    # Round 3 expires ord-open and ord-partial, leaves both FILLED orders alone.
    r3 = book.run_round("pro")
    assert r3.expired_order_ids == ("ord-open", "ord-partial")
    assert r3.round is not None and r3.round.volume == 0

    o_open = book.get_order("ord-open")
    o_partial = book.get_order("ord-partial")
    o_fok = book.get_order("ord-filled-ok")
    o_freopen = book.get_order("ord-filled-reopen")
    assert o_open is not None and o_open.state == OrderState(OrderStatus.EXPIRED, 5, 0, 0, 0)
    assert o_open.state.is_final
    assert [r.kind for r in book.list_order_outbox("ord-open")] == [OutboxKind.HOLD, OutboxKind.RELEASE]

    assert o_partial is not None and o_partial.state == OrderState(OrderStatus.EXPIRED, 6, 0, 4, 0)
    assert not o_partial.state.is_final
    assert [r.kind for r in book.list_order_outbox("ord-partial")] == [OutboxKind.HOLD]

    # All-granted orders stay FILLED past their deadline.
    assert o_fok is not None and o_fok.state == OrderState(OrderStatus.FILLED, 3, 0, 3, 0)
    assert o_freopen is not None and o_freopen.state == OrderState(OrderStatus.FILLED, 3, 0, 3, 0)

    # Finish ord-partial's grant -> becomes final EXPIRED + release.
    book.settle_grant(g_partial.grant_id, "gw-1", delivered_quantity=4, input_tokens=1_000, output_tokens=0, fee_bps=0)
    o_partial_done = book.get_order("ord-partial")
    assert o_partial_done is not None and o_partial_done.state == OrderState(OrderStatus.EXPIRED, 6, 0, 0, 4)
    assert o_partial_done.state.is_final

    # Finish ord-filled-ok in full -> completes as FILLED (never expired).
    book.settle_grant(
        grant_by_order["ord-filled-ok"].grant_id,
        "gw-1",
        delivered_quantity=3,
        input_tokens=1_000,
        output_tokens=0,
        fee_bps=0,
    )
    o_fok_done = book.get_order("ord-filled-ok")
    assert o_fok_done is not None and o_fok_done.state == OrderState(OrderStatus.FILLED, 3, 0, 0, 3)
    assert o_fok_done.state.is_final

    # ord-filled-reopen delivers only 1 of 3 -> reopens 2 -> next round expires it before matching!
    book.settle_grant(
        grant_by_order["ord-filled-reopen"].grant_id,
        "gw-1",
        delivered_quantity=1,
        input_tokens=1_000,
        output_tokens=0,
        fee_bps=0,
    )
    o_reopened = book.get_order("ord-filled-reopen")
    assert o_reopened is not None and o_reopened.state == OrderState(OrderStatus.PARTIALLY_FILLED, 3, 2, 0, 1)

    r4 = book.run_round("pro")
    assert r4.expired_order_ids == ("ord-filled-reopen",)
    assert r4.round is not None and r4.round.volume == 0
    o_freopen_final = book.get_order("ord-filled-reopen")
    assert o_freopen_final is not None and o_freopen_final.state == OrderState(OrderStatus.EXPIRED, 3, 0, 0, 1)
    assert o_freopen_final.state.is_final

    env.assert_invariants()


def test_lapsed_lease_and_lapsed_offered_grant(env: BookEnv) -> None:
    book = env.book
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-1",
        grade="pro",
        owner="seller",
        provider="p1",
        model="m1",
        limit_price=30,
        max_concurrency=10,
    )
    book.resume_offer("off-1")
    for oid in ("ord-1", "ord-2", "ord-3"):
        book.place_order(
            order_id=oid,
            grade="pro",
            owner="buyer",
            batch_id=f"b-{oid}",
            limit_price=50,
            quantity=2,
            hold_microdollars=1_000,
            lifetime_seconds=3600,
        )
        book.record_hold_result(oid, refused=False)

    r1 = book.run_round("pro")
    assert len(r1.grants) == 3
    g_by_order = {g.order_id: g for g in r1.grants}

    # Claim ord-1's and ord-2's grants; leave ord-3's offered.
    claimed = book.claim_grants("gw-1", limit=2, lease_seconds=300)
    assert len(claimed) == 2

    # Expire only the first claimed grant's lease; leave the second active and ord-3 fresh.
    env.expire_grant_lease(claimed[0].grant_id)
    lapsed_1 = book.lapse_grants(offered_max_age_seconds=3600)
    assert lapsed_1.has_more is False
    assert len(lapsed_1.grants) == 1
    assert lapsed_1.grants[0].grant_id == claimed[0].grant_id
    assert lapsed_1.grants[0].status is GrantStatus.LAPSED
    assert lapsed_1.grants[0].claimed_by == "gw-1"
    assert lapsed_1.grants[0].lease_expires_at is None
    assert lapsed_1.grants[0].charged_microdollars == 0

    reopened = book.get_order(claimed[0].order_id)
    assert reopened is not None and reopened.state == OrderState(OrderStatus.NEW, 2, 2, 0, 0)
    offer = book.get_offer("off-1")
    assert offer is not None and offer.in_flight == 4  # 2 on claimed[1] + 2 on offered grant

    # Age the unclaimed offered grant past 60 seconds and lapse it.
    unclaimed_id = ({g.grant_id for g in r1.grants} - {g.grant_id for g in claimed}).pop()
    env.age_offered_grant(unclaimed_id, age_seconds=120)
    lapsed_2 = book.lapse_grants(offered_max_age_seconds=60, grade="pro")
    assert lapsed_2.has_more is False
    assert len(lapsed_2.grants) == 1
    assert lapsed_2.grants[0].grant_id == unclaimed_id
    assert lapsed_2.grants[0].status is GrantStatus.LAPSED
    assert lapsed_2.grants[0].claimed_by is None
    assert lapsed_2.grants[0].lease_expires_at is None

    offer_after = book.get_offer("off-1")
    assert offer_after is not None and offer_after.in_flight == 2  # only claimed[1] remains
    assert book.get_grant(claimed[1].grant_id) is not None
    assert book.get_grant(claimed[1].grant_id).status is GrantStatus.CLAIMED  # type: ignore[union-attr]
    assert g_by_order  # silence unused check

    env.assert_invariants()


def test_offer_paused_for_overload_keeps_granted_work_and_gets_no_more(env: BookEnv) -> None:
    book = env.book
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-1",
        grade="pro",
        owner="seller",
        provider="p1",
        model="m1",
        limit_price=30,
        max_concurrency=10,
    )
    book.resume_offer("off-1")
    book.place_order(
        order_id="ord-1",
        grade="pro",
        owner="buyer",
        batch_id="b-1",
        limit_price=50,
        quantity=4,
        hold_microdollars=1_000,
        lifetime_seconds=3600,
    )
    book.record_hold_result("ord-1", refused=False)

    r1 = book.run_round("pro")
    assert r1.round is not None and r1.round.volume == 4

    # Exchange switches offer off for overload errors.
    paused = book.pause_offer("off-1", paused_for=OFFER_PAUSED_FOR_ERRORS)
    assert paused.status is OfferStatus.PAUSED
    assert paused.paused_for == OFFER_PAUSED_FOR_ERRORS
    assert paused.in_flight == 4
    # Calling pause_offer without a cause does not erase the overload error cause.
    still_err = book.pause_offer("off-1")
    assert still_err.paused_for == OFFER_PAUSED_FOR_ERRORS

    # A normal pause can also be escalated to an overload error pause without affecting other offers.
    book.place_offer(
        offer_id="off-2",
        grade="pro",
        owner="seller-2",
        provider="p2",
        model="m2",
        limit_price=30,
        max_concurrency=2,
    )
    book.place_offer(
        offer_id="off-3",
        grade="pro",
        owner="seller-3",
        provider="p3",
        model="m3",
        limit_price=30,
        max_concurrency=2,
    )
    escalated = book.pause_offer("off-2", paused_for=OFFER_PAUSED_FOR_ERRORS)
    assert escalated.offer_id == "off-2"
    assert escalated.status is OfferStatus.PAUSED and escalated.paused_for == OFFER_PAUSED_FOR_ERRORS
    off2_db = book.get_offer("off-2")
    off3_db = book.get_offer("off-3")
    assert off2_db is not None and off2_db.paused_for == OFFER_PAUSED_FOR_ERRORS
    assert off3_db is not None and off3_db.paused_for == ""

    # Another order arrives: paused offer gets no more work.
    book.place_order(
        order_id="ord-2",
        grade="pro",
        owner="buyer",
        batch_id="b-2",
        limit_price=50,
        quantity=4,
        hold_microdollars=1_000,
        lifetime_seconds=3600,
    )
    book.record_hold_result("ord-2", refused=False)
    r2 = book.run_round("pro")
    assert r2.round is not None and r2.round.volume == 0

    # Existing granted work still settles and frees capacity while paused.
    g1 = book.claim_grants("gw-1", limit=1)[0]
    book.settle_grant(g1.grant_id, "gw-1", delivered_quantity=4, input_tokens=10, output_tokens=0, fee_bps=0)
    still_paused = book.get_offer("off-1")
    assert still_paused is not None
    assert still_paused.status is OfferStatus.PAUSED
    assert still_paused.paused_for == OFFER_PAUSED_FOR_ERRORS
    assert still_paused.in_flight == 0

    # Provider turns offer back on -> clears paused_for and matches ord-2.
    resumed = book.resume_offer("off-1")
    assert resumed.status is OfferStatus.LIVE
    assert resumed.paused_for == ""
    r3 = book.run_round("pro")
    assert r3.round is not None and r3.round.volume == 4

    env.assert_invariants()


def test_offer_suspension_withdrawal_limit_priority_and_capacity_lowering(env: BookEnv) -> None:
    book = env.book
    book.add_grade("pro")
    o1 = book.place_offer(
        offer_id="off-1",
        grade="pro",
        owner="seller-1",
        provider="p1",
        model="m1",
        limit_price=30,
        max_concurrency=5,
    )
    o2 = book.place_offer(
        offer_id="off-2",
        grade="pro",
        owner="seller-2",
        provider="p2",
        model="m2",
        limit_price=30,
        max_concurrency=5,
    )
    assert o1.sequence < o2.sequence
    book.resume_offer("off-1")
    book.resume_offer("off-2")

    # Changing off-1's limit assigns a new arrival sequence behind off-2.
    o1_repriced = book.change_offer_limit("off-1", limit_price=30)
    assert o1_repriced.sequence > o2.sequence

    # Changing off-2's capacity does NOT change its arrival sequence.
    o2_cap = book.change_offer_capacity("off-2", 4)
    assert o2_cap.sequence == o2.sequence

    book.place_order(
        order_id="ord-1",
        grade="pro",
        owner="buyer",
        batch_id="b-1",
        limit_price=50,
        quantity=3,
        hold_microdollars=1_000,
        lifetime_seconds=3600,
    )
    book.record_hold_result("ord-1", refused=False)
    r1 = book.run_round("pro")
    # off-2 had earlier sequence, so off-2 fills first!
    assert len(r1.grants) == 1 and r1.grants[0].offer_id == "off-2"

    # Lower off-2's ceiling below in_flight (3): free_capacity becomes 0, stays out of round.
    o2_low = book.change_offer_capacity("off-2", 1)
    assert o2_low.in_flight == 3
    assert o2_low.free_capacity == 0

    # Pause off-1 and post a bid: off-2 is live but has 0 free capacity so nothing trades.
    book.pause_offer("off-1")
    book.place_order(
        order_id="ord-wait",
        grade="pro",
        owner="buyer",
        batch_id="b-wait",
        limit_price=50,
        quantity=1,
        hold_microdollars=1_000,
        lifetime_seconds=3600,
    )
    book.record_hold_result("ord-wait", refused=False)
    r_zero_free = book.run_round("pro")
    assert r_zero_free.round is not None and r_zero_free.round.volume == 0
    book.cancel_order("ord-wait")
    book.resume_offer("off-1")

    # Suspend off-1: cannot resume or pause while suspended; lift returns to paused.
    suspended = book.suspend_offer("off-1")
    assert suspended.status is OfferStatus.SUSPENDED
    with pytest.raises(RuleError, match="suspended"):
        book.resume_offer("off-1")
    with pytest.raises(RuleError, match="suspended"):
        book.pause_offer("off-1")
    lifted = book.lift_offer_suspension("off-1")
    assert lifted.status is OfferStatus.PAUSED
    with pytest.raises(RuleError, match="not suspended"):
        book.lift_offer_suspension("off-1")
    book.resume_offer("off-1")

    # Withdraw off-2 while it still has in_flight=3: final and cannot be revived,
    # yet p2 can now place a new offer for (p2, m2, pro), and off-2's grant still settles.
    withdrawn = book.withdraw_offer("off-2")
    assert withdrawn.status is OfferStatus.WITHDRAWN
    assert book.withdraw_offer("off-2") == withdrawn  # idempotent on already withdrawn
    for action in (
        lambda: book.resume_offer("off-2"),
        lambda: book.pause_offer("off-2"),
        lambda: book.suspend_offer("off-2"),
        lambda: book.lift_offer_suspension("off-2"),
        lambda: book.change_offer_limit("off-2", limit_price=25),
        lambda: book.change_offer_capacity("off-2", 10),
    ):
        with pytest.raises(RuleError, match="withdrawn"):
            action()

    replacement = book.place_offer(
        offer_id="off-2-new",
        grade="pro",
        owner="seller-2",
        provider="p2",
        model="m2",
        limit_price=25,
        max_concurrency=5,
    )
    assert replacement.status is OfferStatus.PAUSED

    g = book.claim_grants("gw-1", limit=1)[0]
    book.settle_grant(g.grant_id, "gw-1", delivered_quantity=3, input_tokens=1, output_tokens=0, fee_bps=0)
    off2_final = book.get_offer("off-2")
    assert off2_final is not None and off2_final.in_flight == 0

    env.assert_invariants()


def test_halted_grade_skips_round_refuses_new_orders_and_still_expires(env: BookEnv) -> None:
    book = env.book
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-1",
        grade="pro",
        owner="seller",
        provider="p1",
        model="m1",
        limit_price=30,
        max_concurrency=10,
    )
    book.resume_offer("off-1")
    book.place_order(
        order_id="ord-live",
        grade="pro",
        owner="buyer",
        batch_id="b-live",
        limit_price=50,
        quantity=5,
        hold_microdollars=1_000,
        lifetime_seconds=3600,
    )
    book.place_order(
        order_id="ord-exp",
        grade="pro",
        owner="buyer",
        batch_id="b-exp",
        limit_price=50,
        quantity=5,
        hold_microdollars=1_000,
        lifetime_seconds=60,
    )
    book.record_hold_result("ord-live", refused=False)
    book.record_hold_result("ord-exp", refused=False)

    halted = book.halt_grade("pro", "incident")
    assert halted == Grade("pro", True, "incident", None)

    # New orders refused while halted.
    with pytest.raises(RuleError, match="halted"):
        book.place_order(
            order_id="ord-new",
            grade="pro",
            owner="buyer",
            batch_id="b-new",
            limit_price=50,
            quantity=1,
            hold_microdollars=100,
            lifetime_seconds=300,
        )

    env.expire_order_deadline("ord-exp")
    res = book.run_round("pro")
    assert res == RoundResult(
        round=None,
        halted=True,
        expired_order_ids=("ord-exp",),
        grants=(),
        self_match_blocked=(),
    )
    # No round recorded and ord-live remains untouched.
    with env.pool.connection() as conn:
        assert conn.execute("SELECT count(*) FROM auction_clears").fetchone() == (0,)
    assert book.get_grade("pro") == Grade("pro", True, "incident", None)
    assert book.get_order("ord-live").state == OrderState(OrderStatus.NEW, 5, 5, 0, 0)  # type: ignore[union-attr]
    assert book.get_order("ord-exp").state == OrderState(OrderStatus.EXPIRED, 5, 0, 0, 0)  # type: ignore[union-attr]

    # Resume clears halt and lets ord-live trade.
    resumed = book.resume_grade("pro")
    assert resumed == Grade("pro", False, "", None)
    r = book.run_round("pro")
    assert not r.halted and r.round is not None and r.round.volume == 5

    env.assert_invariants()


def test_pegged_bid_and_offer_with_and_without_index_level(env: BookEnv) -> None:
    book = env.book
    book.add_grade("pro")
    index_1 = 133_000_000
    peg_40 = price_at(index_1, 4_000)  # 14_378_378
    peg_30 = price_at(index_1, 3_000)  # 10_783_783

    # Pegged offer at 30% and fixed offer at 12M (below ord-peg's 14.37M ceiling, above peg_30).
    book.place_offer(
        offer_id="off-peg",
        grade="pro",
        owner="seller-peg",
        provider="p-peg",
        model="m1",
        limit_bps=3_000,
        max_concurrency=5,
    )
    book.place_offer(
        offer_id="off-fix",
        grade="pro",
        owner="seller-fix",
        provider="p-fix",
        model="m2",
        limit_price=12_000_000,
        max_concurrency=5,
    )
    book.resume_offer("off-peg")
    book.resume_offer("off-fix")

    # Pegged bid at 40% with ceiling at index_1's 40%, and fixed bid at 25M.
    book.place_order(
        order_id="ord-peg",
        grade="pro",
        owner="buyer-peg",
        batch_id="b-peg",
        limit_price=peg_40,
        limit_bps=4_000,
        quantity=3,
        hold_microdollars=1_000_000,
        lifetime_seconds=3600,
    )
    book.place_order(
        order_id="ord-fix",
        grade="pro",
        owner="buyer-fix",
        batch_id="b-fix",
        limit_price=25_000_000,
        quantity=2,
        hold_microdollars=1_000_000,
        lifetime_seconds=3600,
    )
    book.record_hold_result("ord-peg", refused=False)
    book.record_hold_result("ord-fix", refused=False)

    # Round without index_level: pegged bid sits out even though its ceiling beats off-fix;
    # pegged offer also sits out; only fixed sides trade.
    r_none = book.run_round("pro", index_level=None)
    assert r_none.round is not None
    assert r_none.round.index_level is None
    assert (r_none.round.price, r_none.round.volume) == (12_000_000, 2)
    assert len(r_none.grants) == 1
    assert (r_none.grants[0].order_id, r_none.grants[0].offer_id) == ("ord-fix", "off-fix")

    # Round with index_level: pegged offer (peg_30 < 12M) beats off-fix and fills ord-peg.
    r_idx = book.run_round("pro", index_level=index_1)
    assert r_idx.round is not None
    assert r_idx.round.index_level == index_1
    assert (r_idx.round.price, r_idx.round.volume) == (peg_30, 3)
    assert (r_idx.grants[0].order_id, r_idx.grants[0].offer_id) == ("ord-peg", "off-peg")

    # Rising index cannot lift a pegged bid past its ceiling.
    book.pause_offer("off-fix")
    book.place_order(
        order_id="ord-capped",
        grade="pro",
        owner="buyer-cap",
        batch_id="b-cap",
        limit_price=peg_40,
        limit_bps=4_000,
        quantity=2,
        hold_microdollars=1_000_000,
        lifetime_seconds=3600,
    )
    book.record_hold_result("ord-capped", refused=False)
    # At index = 300_000_000, 30% offer is ~24.3M > ceiling (14.37M), so no trade!
    r_high = book.run_round("pro", index_level=300_000_000)
    assert r_high.round is not None and r_high.round.volume == 0

    # A pegged offer resolving above MAX_PRICE sits cleanly in the round and matches no bid.
    book.place_offer(
        offer_id="off-sky",
        grade="pro",
        owner="seller-sky",
        provider="p-sky",
        model="m3",
        limit_bps=MAX_PERCENT_BPS,
        max_concurrency=2,
    )
    book.resume_offer("off-sky")
    r_sky = book.run_round("pro", index_level=MAX_INDEX_LEVEL)
    assert r_sky.round is not None and r_sky.round.volume == 0

    env.assert_invariants()


def test_bid_above_index_served_first_in_a_shortage(env: BookEnv) -> None:
    book = env.book
    book.add_grade("pro")
    index_level = 133_000_000
    at_index = price_at(index_level, BASIS_POINTS)
    bid_120 = price_at(index_level, 12_000)
    bid_110 = price_at(index_level, 11_000)
    bid_90 = price_at(index_level, 9_000)

    book.place_offer(
        offer_id="off-1",
        grade="pro",
        owner="seller",
        provider="p1",
        model="m1",
        limit_bps=8_000,
        max_concurrency=5,
    )
    book.resume_offer("off-1")

    for oid, owner, ceiling, bps in (
        ("ord-120", "w1", bid_120, 12_000),
        ("ord-110", "w2", bid_110, 11_000),
        ("ord-90", "w3", bid_90, 9_000),
    ):
        book.place_order(
            order_id=oid,
            grade="pro",
            owner=owner,
            batch_id=f"b-{oid}",
            limit_price=ceiling,
            limit_bps=bps,
            quantity=5,
            hold_microdollars=10_000_000,
            lifetime_seconds=3600,
        )
        book.record_hold_result(oid, refused=False)

    res = book.run_round("pro", index_level=index_level)
    assert res.round is not None
    assert res.round.price == bid_110
    assert res.round.price > at_index
    assert (res.round.volume, res.round.demand_at_price, res.round.supply_at_price) == (5, 10, 5)
    assert len(res.grants) == 1
    assert (res.grants[0].order_id, res.grants[0].offer_id, res.grants[0].quantity) == ("ord-120", "off-1", 5)

    env.assert_invariants()


def test_self_match_is_kept_out_unless_offer_has_no_free_capacity(env: BookEnv) -> None:
    book = env.book
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-p1",
        grade="pro",
        owner="acct-p1",
        provider="p1",
        model="m1",
        limit_price=30,
        max_concurrency=5,
    )
    book.place_offer(
        offer_id="off-p2",
        grade="pro",
        owner="acct-p2",
        provider="p2",
        model="m1",
        limit_price=35,
        max_concurrency=5,
    )
    book.resume_offer("off-p1")
    book.resume_offer("off-p2")

    book.place_order(
        order_id="ord-own",
        grade="pro",
        owner="acct-p1",
        batch_id="b-own",
        limit_price=90,
        quantity=5,
        hold_microdollars=1_000,
        lifetime_seconds=3600,
    )
    book.place_order(
        order_id="ord-other",
        grade="pro",
        owner="acct-buyer",
        batch_id="b-other",
        limit_price=40,
        quantity=5,
        hold_microdollars=1_000,
        lifetime_seconds=3600,
    )
    book.record_hold_result("ord-own", refused=False)
    book.record_hold_result("ord-other", refused=False)

    # Round 1: acct-p1 has free capacity on off-p1, so ord-own is self-match blocked.
    r1 = book.run_round("pro")
    assert r1.self_match_blocked == ("ord-own",)
    assert r1.round is not None and (r1.round.price, r1.round.volume) == (30, 5)
    assert len(r1.grants) == 1 and (r1.grants[0].order_id, r1.grants[0].offer_id) == ("ord-other", "off-p1")

    # Now off-p1 has in_flight == 5 == max_concurrency (free_capacity == 0), so it stays out of Round 2.
    # Therefore acct-p1 has no offer in Round 2 and ord-own CAN trade against off-p2!
    r2 = book.run_round("pro")
    assert r2.self_match_blocked == ()
    assert r2.round is not None and (r2.round.price, r2.round.volume) == (35, 5)
    assert len(r2.grants) == 1 and (r2.grants[0].order_id, r2.grants[0].offer_id) == ("ord-own", "off-p2")

    env.assert_invariants()


def test_idempotent_replays_and_conflict_refusals(env: BookEnv) -> None:
    book = env.book
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-1",
        grade="pro",
        owner="seller",
        provider="p1",
        model="m1",
        limit_price=100_000_000,
        max_concurrency=5,
    )
    book.resume_offer("off-1")

    params: dict[str, Any] = {
        "order_id": "ord-1",
        "grade": "pro",
        "owner": "buyer",
        "batch_id": "batch-1",
        "limit_price": 100_000_000,
        "limit_bps": None,
        "quantity": 2,
        "hold_microdollars": 1_000_000,
        "lifetime_seconds": 3600,
        "on_deadline": OnDeadline.SPOT,
    }
    first = book.place_order(**params)
    # Identical replay returns exact same order.
    assert book.place_order(**params) == first

    # Any differing field on same order_id raises ConflictError.
    book.add_grade("other-grade")
    for field, alt in (
        ("grade", "other-grade"),
        ("owner", "other-buyer"),
        ("batch_id", "batch-other"),
        ("limit_price", 200_000_000),
        ("limit_bps", 5_000),
        ("quantity", 3),
        ("hold_microdollars", 2_000_000),
        ("lifetime_seconds", 7200),
        ("on_deadline", OnDeadline.CANCEL),
        ("api_key_hash", "key-hash-other"),
    ):
        with pytest.raises(ConflictError):
            book.place_order(**(params | {field: alt}))

    # Different order_id with same batch_id raises ConflictError.
    with pytest.raises(ConflictError, match="batch"):
        book.place_order(**(params | {"order_id": "ord-2"}))

    # Hold answer replay is idempotent; opposite answer raises ConflictError.
    funded = book.record_hold_result("ord-1", refused=False)
    assert book.record_hold_result("ord-1", refused=False) == funded
    with pytest.raises(ConflictError):
        book.record_hold_result("ord-1", refused=True)
    # Identical place_order replay still succeeds after state moved to NEW.
    assert book.place_order(**params) == funded

    # Also test refused hold replay & conflict.
    book.place_order(**(params | {"order_id": "ord-ref", "batch_id": "batch-ref"}))
    rej = book.record_hold_result("ord-ref", refused=True)
    assert book.record_hold_result("ord-ref", refused=True) == rej
    with pytest.raises(ConflictError):
        book.record_hold_result("ord-ref", refused=False)

    # Settle replay is idempotent; any mismatch (gateway, delivered, tokens, split) raises ConflictError.
    book.run_round("pro")
    g = book.claim_grants("gw-1", limit=1)[0]
    settled = book.settle_grant(
        g.grant_id, "gw-1", delivered_quantity=2, input_tokens=10_000, output_tokens=500, fee_bps=1000
    )
    assert (
        book.settle_grant(
            g.grant_id, "gw-1", delivered_quantity=2, input_tokens=10_000, output_tokens=500, fee_bps=1000
        )
        == settled
    )
    with pytest.raises(ConflictError):
        book.settle_grant(
            g.grant_id, "gw-2", delivered_quantity=2, input_tokens=10_000, output_tokens=500, fee_bps=1000
        )
    with pytest.raises(ConflictError):
        book.settle_grant(
            g.grant_id, "gw-1", delivered_quantity=1, input_tokens=10_000, output_tokens=500, fee_bps=1000
        )
    with pytest.raises(ConflictError):
        book.settle_grant(
            g.grant_id, "gw-1", delivered_quantity=2, input_tokens=10_001, output_tokens=500, fee_bps=1000
        )
    with pytest.raises(ConflictError):
        book.settle_grant(
            g.grant_id, "gw-1", delivered_quantity=2, input_tokens=10_000, output_tokens=500, fee_bps=2000
        )

    # mark_ledger_instruction_applied: refuses hold rows, idempotent on charge/release.
    outbox = book.list_order_outbox("ord-1")
    with pytest.raises(RuleError, match="record_hold_result"):
        book.mark_ledger_instruction_applied(outbox[0].outbox_id)
    ch = book.mark_ledger_instruction_applied(outbox[1].outbox_id)
    assert book.mark_ledger_instruction_applied(outbox[1].outbox_id) == ch
    rel = book.mark_ledger_instruction_applied(outbox[2].outbox_id)
    assert book.mark_ledger_instruction_applied(outbox[2].outbox_id) == rel

    env.assert_invariants()


def test_oversized_book_commits_expirations_and_refuses_round(env: BookEnv) -> None:
    small_book = AuctionBook(env.pool, max_round_total=10)
    small_book.add_grade("pro")
    small_book.place_offer(
        offer_id="off-1",
        grade="pro",
        owner="seller",
        provider="p1",
        model="m1",
        limit_price=30,
        max_concurrency=10,
    )
    small_book.resume_offer("off-1")
    for oid, qty in (("o-exp", 2), ("o1", 6), ("o2", 5)):
        small_book.place_order(
            order_id=oid,
            grade="pro",
            owner="buyer",
            batch_id=f"b-{oid}",
            limit_price=50,
            quantity=qty,
            hold_microdollars=1_000,
            lifetime_seconds=3600,
        )
        small_book.record_hold_result(oid, refused=False)

    env.expire_order_deadline("o-exp")

    # Remaining demand = 11 > 10 -> o-exp expiry commits, round is refused, no round row written.
    r1 = small_book.run_round("pro")
    assert r1.round is None
    assert not r1.halted
    assert r1.refused
    assert r1.refused_reason is not None and "max_round_total" in r1.refused_reason
    assert r1.expired_order_ids == ("o-exp",)
    assert r1.grants == ()
    assert r1.self_match_blocked == ()

    expired = small_book.get_order("o-exp")
    assert expired is not None and expired.state == OrderState(OrderStatus.EXPIRED, 2, 0, 0, 0)
    assert expired.state.is_final
    exp_outbox = small_book.list_order_outbox("o-exp")
    assert [row.kind for row in exp_outbox] == [OutboxKind.HOLD, OutboxKind.RELEASE]
    assert exp_outbox[1].amount_microdollars == 1_000
    with env.pool.connection() as conn:
        assert conn.execute("SELECT count(*) FROM auction_clears").fetchone() == (0,)
    grade = small_book.get_grade("pro")
    assert grade is not None and grade.last_cleared_at is None
    refusal_events = [e for e in env.list_events() if e[0] == "round_refused"]
    assert len(refusal_events) == 1
    assert refusal_events[0][6]["demand"] == 11

    # A second call while still oversized does not expire o-exp again and still writes no round row.
    r2 = small_book.run_round("pro")
    assert r2.round is None
    assert r2.refused
    assert r2.expired_order_ids == ()
    with env.pool.connection() as conn:
        assert conn.execute("SELECT count(*) FROM auction_clears").fetchone() == (0,)

    # Oversized supply (11 > 10) with another expired order: expiry commits and round is refused.
    small_book.cancel_order("o2")
    small_book.change_offer_capacity("off-1", 11)
    small_book.place_order(
        order_id="o-exp2",
        grade="pro",
        owner="buyer",
        batch_id="b-o-exp2",
        limit_price=50,
        quantity=1,
        hold_microdollars=500,
        lifetime_seconds=3600,
    )
    small_book.record_hold_result("o-exp2", refused=False)
    env.expire_order_deadline("o-exp2")

    r3 = small_book.run_round("pro")
    assert r3.round is None
    assert r3.refused
    assert r3.refused_reason is not None and "max_round_total" in r3.refused_reason
    assert r3.expired_order_ids == ("o-exp2",)
    exp2 = small_book.get_order("o-exp2")
    assert exp2 is not None and exp2.state == OrderState(OrderStatus.EXPIRED, 1, 0, 0, 0)
    with env.pool.connection() as conn:
        assert conn.execute("SELECT count(*) FROM auction_clears").fetchone() == (0,)

    # Lower offer capacity to 10 -> demand=6, supply=10 -> clears cleanly.
    small_book.change_offer_capacity("off-1", 10)
    r4 = small_book.run_round("pro")
    assert r4.round is not None
    assert not r4.refused
    assert r4.refused_reason is None
    assert r4.expired_order_ids == ()
    assert r4.round.volume == 6

    env.assert_invariants()


def test_delayed_round_does_not_backdate_tape_grants_or_expiry_cutoff(
    env: BookEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reproduce a round whose transaction begins before an intervening round
    commits on the same grade, deterministically with real connections and no sleeps."""
    book = env.book
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-1",
        grade="pro",
        owner="seller",
        provider="p1",
        model="m1",
        limit_price=30,
        max_concurrency=10,
    )
    book.resume_offer("off-1")

    book.place_order(
        order_id="ord-b",
        grade="pro",
        owner="buyer",
        batch_id="b-b",
        limit_price=50,
        quantity=2,
        hold_microdollars=1_000,
        lifetime_seconds=3600,
    )
    book.record_hold_result("ord-b", refused=False)

    round_b_holder: list[RoundResult] = []
    grade_after_b_holder: list[Grade] = []
    t_mid_holder: list[datetime] = []

    def _interleave_round_b(t0: datetime) -> None:
        # Round B runs and commits after Round A's transaction has already started at t0.
        rb = book.run_round("pro")
        assert rb.round is not None and rb.round.cleared_at > t0
        round_b_holder.append(rb)
        gb = book.get_grade("pro")
        assert gb is not None
        grade_after_b_holder.append(gb)

        # Place a live order for Round A to fill, plus an order whose deadline is
        # strictly between t0 and Round A's lock time (at Round B's cleared_at).
        for oid in ("ord-a", "ord-exp-between"):
            book.place_order(
                order_id=oid,
                grade="pro",
                owner="buyer",
                batch_id=f"b-{oid}",
                limit_price=50,
                quantity=2,
                hold_microdollars=1_000,
                lifetime_seconds=3600,
            )
            book.record_hold_result(oid, refused=False)
        with env.pool.connection() as conn, conn.transaction():
            conn.execute(
                """
                UPDATE auction_orders
                SET created_at = %s - interval '60 seconds',
                    deadline = %s
                WHERE order_id = 'ord-exp-between'
                """,
                [rb.round.cleared_at, rb.round.cleared_at],
            )
            # Capture t_mid strictly after Round B's cleared_at and strictly BEFORE
            # Round A acquires the grade lock and creates grant A.
            row = conn.execute("SELECT clock_timestamp()").fetchone()
            assert row is not None and row[0] >= rb.round.cleared_at
            t_mid_holder.append(row[0])

    delayed_pool = _PreStartedPool(env, _interleave_round_b)
    delayed_book = AuctionBook(delayed_pool)  # type: ignore[arg-type]
    round_a_res = delayed_book.run_round("pro")

    assert len(round_b_holder) == 1
    round_b_res = round_b_holder[0]
    assert round_b_res.round is not None
    assert round_a_res.round is not None
    round_b = round_b_res.round
    round_a = round_a_res.round

    # 1. clear_id and cleared_at are strictly in the same order.
    assert round_b.clear_id < round_a.clear_id
    assert round_b.cleared_at < round_a.cleared_at

    # 2. last_cleared_at moved forward, never backward.
    grade_after_b = grade_after_b_holder[0]
    grade_after_a = book.get_grade("pro")
    assert grade_after_a is not None
    assert grade_after_b.last_cleared_at == round_b.cleared_at
    assert grade_after_a.last_cleared_at == round_a.cleared_at
    assert grade_after_a.last_cleared_at > grade_after_b.last_cleared_at

    # 3. Expiry cutoff was judged at lock time, not transaction start:
    # ord-exp-between (deadline == round_b.cleared_at > t0) expired instead of filling.
    assert round_a_res.expired_order_ids == ("ord-exp-between",)
    assert len(round_a_res.grants) == 1
    grant_b = round_b_res.grants[0]
    grant_a = round_a_res.grants[0]
    assert grant_a.order_id == "ord-a"

    # 3b. G7: the round's release row and events carry the round's clock_timestamp(), not txn now().
    assert delayed_pool.txn_start is not None
    assert round_a.cleared_at > delayed_pool.txn_start
    exp_outbox = book.list_order_outbox("ord-exp-between")
    assert [row.kind for row in exp_outbox] == [OutboxKind.HOLD, OutboxKind.RELEASE]
    assert exp_outbox[1].created_at == round_a.cleared_at
    with env.pool.connection() as conn:
        exp_ev = conn.execute(
            "SELECT at FROM auction_events WHERE kind = 'order_expired' AND order_id = 'ord-exp-between'"
        ).fetchone()
        grant_ev = conn.execute(
            "SELECT at FROM auction_events WHERE kind = 'grant_created' AND grant_id = %s",
            [grant_a.grant_id],
        ).fetchone()
        round_ev = conn.execute(
            "SELECT at FROM auction_events WHERE kind = 'round_cleared' AND clear_id = %s",
            [round_a.clear_id],
        ).fetchone()
        assert exp_ev == (round_a.cleared_at,)
        assert grant_ev == (round_a.cleared_at,)
        assert round_ev == (round_a.cleared_at,)

    # 4. Delayed round's grant is newer than round B's and carries round A's timestamp,
    # so claim order hands out grant_b before grant_a.
    assert grant_a.created_at == round_a.cleared_at
    assert grant_a.updated_at == round_a.cleared_at
    assert grant_a.created_at > grant_b.created_at
    first_claim = book.claim_grants("gw-1", limit=1, lease_seconds=300)
    assert [g.grant_id for g in first_claim] == [grant_b.grant_id]

    # 5. Grant A does not lapse under an age threshold longer than its true age:
    # at t_mid (t0 < t_mid < grant_a.created_at), threshold 0 would lapse a backdated
    # grant (created_at == t0 <= t_mid) immediately, while a properly stamped grant
    # (created_at > t_mid) survives.
    t_mid = t_mid_holder[0]
    assert grant_a.created_at > t_mid
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_mid)
        assert book.lapse_grants(offered_max_age_seconds=0) == LapseResult(grants=(), has_more=False)

    # At 1us short of a 1s age threshold, grant_a does not lapse (exact with patched clock).
    with monkeypatch.context() as mp:
        mp.setattr(
            book_mod,
            "_clock_timestamp",
            lambda _conn: grant_a.created_at + timedelta(seconds=1) - timedelta(microseconds=1),
        )
        assert book.lapse_grants(offered_max_age_seconds=1) == LapseResult(grants=(), has_more=False)
    still_a = book.get_grant(grant_a.grant_id)
    assert still_a is not None and still_a.status is GrantStatus.OFFERED

    # Delayed claim_grants and renew_lease also use clock_timestamp() after locking so a
    # transaction start delay does not shorten the gateway's lease.
    t_mid_claim: list[datetime] = []

    def _advance_clock_before_claim(t0: datetime) -> None:
        with env.pool.connection() as conn, conn.transaction():
            row = conn.execute("SELECT clock_timestamp()").fetchone()
            assert row is not None and row[0] > t0
            t_mid_claim.append(row[0])

    delayed_claim_book = AuctionBook(_PreStartedPool(env, _advance_clock_before_claim))  # type: ignore[arg-type]
    claimed_a = delayed_claim_book.claim_grants("gw-2", limit=1, lease_seconds=60)
    assert len(claimed_a) == 1 and claimed_a[0].grant_id == grant_a.grant_id
    assert claimed_a[0].lease_expires_at is not None
    assert claimed_a[0].lease_expires_at > t_mid_claim[0] + timedelta(seconds=60)

    t_mid_renew: list[datetime] = []

    def _advance_clock_before_renew(t0: datetime) -> None:
        with env.pool.connection() as conn, conn.transaction():
            row = conn.execute("SELECT clock_timestamp()").fetchone()
            assert row is not None and row[0] > t0
            t_mid_renew.append(row[0])

    delayed_renew_book = AuctionBook(_PreStartedPool(env, _advance_clock_before_renew))  # type: ignore[arg-type]
    renewed_a = delayed_renew_book.renew_lease(grant_a.grant_id, "gw-2", lease_seconds=60)
    assert renewed_a.lease_expires_at is not None
    assert renewed_a.lease_expires_at > t_mid_renew[0] + timedelta(seconds=60)

    # If the database clock does not advance past grade.last_cleared_at (equal or earlier),
    # run_round refuses with ConflictError without moving last_cleared_at or writing a round.
    with env.pool.connection() as conn:
        clears_before = conn.execute("SELECT count(*) FROM auction_clears WHERE grade = 'pro'").fetchone()

    for bad_now in (round_a.cleared_at, round_a.cleared_at - timedelta(microseconds=1)):
        with monkeypatch.context() as mp:
            mp.setattr(book_mod, "_clock_timestamp", lambda _conn, ts=bad_now: ts)
            with pytest.raises(ConflictError, match="last_cleared_at"):
                book.run_round("pro")

    grade_still = book.get_grade("pro")
    assert grade_still is not None and grade_still.last_cleared_at == round_a.cleared_at
    with env.pool.connection() as conn:
        assert conn.execute("SELECT count(*) FROM auction_clears WHERE grade = 'pro'").fetchone() == clears_before

    env.assert_invariants()


def test_lapse_grants_batches_eligible_grants_with_limit_and_has_more(env: BookEnv) -> None:
    book = env.book
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-1",
        grade="pro",
        owner="seller",
        provider="p1",
        model="m1",
        limit_price=30,
        max_concurrency=20,
    )
    book.resume_offer("off-1")

    t0 = datetime(2030, 6, 1, 12, 0, tzinfo=UTC)
    t_r1 = t0 + timedelta(seconds=10)
    t_claim = t_r1 + timedelta(seconds=5)
    t_sweep1 = t_r1 + timedelta(seconds=30)
    t_r2 = t_sweep1 + timedelta(seconds=5)
    t_sweep2 = t_r2 + timedelta(seconds=10)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t0)
        for i in range(6):
            book.place_order(
                order_id=f"ord-{i}",
                grade="pro",
                owner="buyer",
                batch_id=f"b-{i}",
                limit_price=50,
                quantity=1,
                hold_microdollars=100,
                lifetime_seconds=3600,
            )
            book.record_hold_result(f"ord-{i}", refused=False)

        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_r1)
        r1 = book.run_round("pro")
        assert len(r1.grants) == 6
        all_ids = [g.grant_id for g in r1.grants]

        # Claim the first 2 grants and expire their leases; age the next 3 offered grants;
        # keep the 6th grant fresh (30s old at t_sweep1, 45s old at t_sweep2) so it never lapses.
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_claim)
        claimed = book.claim_grants("gw-1", limit=2, lease_seconds=300)
        for g in claimed:
            env.expire_grant_lease(g.grant_id, now=t_sweep1)
        for gid in all_ids[2:5]:
            env.age_offered_grant(gid, age_seconds=120, now=t_sweep1)
        fresh_id = all_ids[5]

        # Sweep 5 eligible grants with limit=2 -> 3 calls: (2, True), (2, True), (1, False).
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_sweep1)
        seen: list[str] = []
        batches: list[tuple[int, bool]] = []
        for _ in range(10):
            res = book.lapse_grants(offered_max_age_seconds=60, limit=2)
            batches.append((len(res.grants), res.has_more))
            seen.extend(g.grant_id for g in res.grants)
            if not res.has_more:
                break
        else:
            pytest.fail(f"lapse sweep did not terminate: batches={batches}")

        assert batches == [(2, True), (2, True), (1, False)]
        assert seen == sorted(all_ids[:5])
        assert len(set(seen)) == 5
        fresh = book.get_grant(fresh_id)
        assert fresh is not None and fresh.status is GrantStatus.OFFERED

        # Exact multiple case: lapse 4 eligible grants with limit=2 -> 2 calls: (2, True), (2, False).
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_r2)
        r2 = book.run_round("pro")
        assert len(r2.grants) == 5
        four_ids = [g.grant_id for g in r2.grants[:4]]
        fresh_r2_id = r2.grants[4].grant_id
        for gid in four_ids:
            env.age_offered_grant(gid, age_seconds=120, now=t_sweep2)

        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_sweep2)
        seen_exact: list[str] = []
        exact_batches: list[tuple[int, bool]] = []
        for _ in range(10):
            res = book.lapse_grants(offered_max_age_seconds=60, limit=2)
            exact_batches.append((len(res.grants), res.has_more))
            seen_exact.extend(g.grant_id for g in res.grants)
            if not res.has_more:
                break
        else:
            pytest.fail(f"exact-multiple lapse sweep did not terminate: batches={exact_batches}")

        assert exact_batches == [(2, True), (2, False)]
        assert seen_exact == sorted(four_ids)
        fresh_after = book.get_grant(fresh_id)
        assert fresh_after is not None and fresh_after.status is GrantStatus.OFFERED
        fresh_r2 = book.get_grant(fresh_r2_id)
        assert fresh_r2 is not None and fresh_r2.status is GrantStatus.OFFERED
        assert DEFAULT_LAPSE_LIMIT <= MAX_LAPSE_LIMIT

    env.assert_invariants()


def _seed_grade_with_grants(env: BookEnv, grade: str, count: int) -> tuple[Grant, ...]:
    """Create a grade, one live offer, and ``count`` funded orders cleared into grants."""
    book = env.book
    book.add_grade(grade)
    book.place_offer(
        offer_id=f"off-{grade}",
        grade=grade,
        owner=f"seller-{grade}",
        provider=f"prov-{grade}",
        model=f"model-{grade}",
        limit_price=30,
        max_concurrency=max(count, 10),
    )
    book.resume_offer(f"off-{grade}")
    for i in range(count):
        oid = f"ord-{grade}-{i}"
        book.place_order(
            order_id=oid,
            grade=grade,
            owner=f"buyer-{grade}",
            batch_id=f"batch-{oid}",
            limit_price=50,
            quantity=1,
            hold_microdollars=100,
            lifetime_seconds=3600,
        )
        book.record_hold_result(oid, refused=False)
    res = book.run_round(grade)
    assert len(res.grants) == count
    return res.grants


def _seed_other_grade_eligible_grants(env: BookEnv, grade: str = "other") -> tuple[Grant, Grant]:
    """Create a second grade holding one expired claimed grant and one aged offered grant."""
    g_claimed, g_offered = _seed_grade_with_grants(env, grade, 2)
    claimed = env.book.claim_grants("gw-other", limit=1, lease_seconds=300, grade=grade)
    assert [g.grant_id for g in claimed] == [g_claimed.grant_id]
    env.expire_grant_lease(g_claimed.grant_id, past_seconds=10)
    env.age_offered_grant(g_offered.grant_id, age_seconds=120)
    return claimed[0], g_offered


@pytest.mark.parametrize("grade_filter", [None, "pro"], ids=["unfiltered", "grade_filtered"])
def test_lapse_grants_uses_clock_timestamp_not_transaction_start(
    env: BookEnv, grade_filter: str | None
) -> None:
    """G1(a): lapse_grants reads clock_timestamp(), not transaction-start now()."""
    g1 = _seed_grade_with_grants(env, "pro", 1)[0]
    if grade_filter is not None:
        other_claimed, other_offered = _seed_other_grade_eligible_grants(env)
    claimed = env.book.claim_grants("gw-1", limit=1, lease_seconds=300, grade="pro")[0]
    assert claimed.grant_id == g1.grant_id

    t_mid: list[datetime] = []

    def _expire_after_txn_start(t0: datetime) -> None:
        with env.pool.connection() as conn, conn.transaction():
            row = conn.execute(
                """
                UPDATE auction_grants
                SET lease_expires_at = clock_timestamp()
                WHERE grant_id = %s
                RETURNING lease_expires_at
                """,
                [g1.grant_id],
            ).fetchone()
            assert row is not None and row[0] > t0
            t_mid.append(row[0])

    delayed_pool = _PreStartedPool(env, _expire_after_txn_start)
    delayed_book = AuctionBook(delayed_pool)  # type: ignore[arg-type]
    res = delayed_book.lapse_grants(offered_max_age_seconds=3600, grade=grade_filter, limit=5)

    assert delayed_pool.txn_start is not None
    assert [g.grant_id for g in res.grants] == [g1.grant_id]
    assert res.has_more is False
    assert res.grants[0].updated_at >= t_mid[0]
    assert res.grants[0].updated_at > delayed_pool.txn_start

    ord_after = env.book.get_order(g1.order_id)
    off_after = env.book.get_offer(g1.offer_id)
    assert ord_after is not None and ord_after.updated_at == res.grants[0].updated_at
    assert off_after is not None and off_after.updated_at == res.grants[0].updated_at
    with env.pool.connection() as conn:
        ev = conn.execute(
            "SELECT at FROM auction_events WHERE kind = 'grant_lapsed' AND grant_id = %s",
            [g1.grant_id],
        ).fetchone()
        assert ev == (res.grants[0].updated_at,)

    if grade_filter is not None:
        assert env.book.get_grant(other_claimed.grant_id).status is GrantStatus.CLAIMED  # type: ignore[union-attr]
        assert env.book.get_grant(other_offered.grant_id).status is GrantStatus.OFFERED  # type: ignore[union-attr]

    env.assert_invariants()


@pytest.mark.parametrize("grade_filter", [None, "pro"], ids=["unfiltered", "grade_filtered"])
def test_lapse_grants_has_more_when_skipped_grant_unlocks_mid_sweep(
    env: BookEnv, grade_filter: str | None
) -> None:
    """G1(b): short batch that skipped a locked grant reports has_more=True once
    that grant is unlocked before the final probe, and the next call lapses it."""
    g1, g2 = _seed_grade_with_grants(env, "pro", 2)
    assert g1.grant_id < g2.grant_id
    env.age_offered_grant(g1.grant_id, age_seconds=120)
    env.age_offered_grant(g2.grant_id, age_seconds=120)
    if grade_filter is not None:
        other_claimed, other_offered = _seed_other_grade_eligible_grants(env)

    pool2 = env.make_pool(max_size=2, lock_timeout_ms=30_000)
    book2 = AuctionBook(pool2)
    result_holder: list[LapseResult] = []
    errors_holder: list[BaseException] = []
    try:
        with (
            env.open_raw_connection(autocommit=False, lock_timeout_ms=30_000) as blocker_g1,
            env.open_raw_connection(autocommit=False, lock_timeout_ms=30_000) as blocker_ord2,
        ):
            blocker_ord2_pid = int(blocker_ord2.execute("SELECT pg_backend_pid()").fetchone()[0])  # type: ignore[index]
            blocker_g1.execute("SELECT 1 FROM auction_grants WHERE grant_id = %s FOR UPDATE", [g1.grant_id])
            blocker_ord2.execute(
                "SELECT 1 FROM auction_orders WHERE order_id = %s FOR NO KEY UPDATE", [g2.order_id]
            )

            def _sweep() -> None:
                try:
                    result_holder.append(
                        book2.lapse_grants(offered_max_age_seconds=60, grade=grade_filter, limit=5)
                    )
                except BaseException as exc:
                    errors_holder.append(exc)

            t = threading.Thread(target=_sweep)
            t.start()
            try:
                with env.open_raw_connection(autocommit=True) as observer:
                    # Sweep skipped g1, selected g2, and is now waiting on g2's order.
                    _wait_until_blocked_by(observer, blocker_ord2_pid, worker=t, timeout_seconds=30.0)
                # Release g1 unchanged before letting the sweep finish g2 and run its probe.
                blocker_g1.rollback()
            finally:
                blocker_ord2.rollback()
                t.join(timeout=HANG)
                assert not t.is_alive()
    finally:
        pool2.close()

    assert not errors_holder
    assert len(result_holder) == 1
    assert [g.grant_id for g in result_holder[0].grants] == [g2.grant_id]
    assert result_holder[0].has_more is True

    # Next call lapses g1 and sees no more unlocked eligible grants in scope.
    follow_up = env.book.lapse_grants(offered_max_age_seconds=60, grade=grade_filter, limit=5)
    assert [g.grant_id for g in follow_up.grants] == [g1.grant_id]
    assert follow_up.has_more is False

    if grade_filter is not None:
        assert env.book.get_grant(other_claimed.grant_id).status is GrantStatus.CLAIMED  # type: ignore[union-attr]
        assert env.book.get_grant(other_offered.grant_id).status is GrantStatus.OFFERED  # type: ignore[union-attr]

    env.assert_invariants()


@pytest.mark.parametrize("grade_filter", [None, "pro"], ids=["unfiltered", "grade_filtered"])
def test_lapse_grants_locked_grant_gives_has_more_false_and_lapses_after_release(
    env: BookEnv, grade_filter: str | None
) -> None:
    """G1(b): a grant held locked throughout lapse_grants is neither lapsed nor
    counted in has_more (both nothing-selected and full-batch paths), and lapses
    once released."""
    g1, g2 = _seed_grade_with_grants(env, "pro", 2)
    env.age_offered_grant(g1.grant_id, age_seconds=120)
    env.age_offered_grant(g2.grant_id, age_seconds=120)
    if grade_filter is not None:
        other_claimed, other_offered = _seed_other_grade_eligible_grants(env)

    pool2 = env.make_pool(max_size=2, lock_timeout_ms=30_000)
    book2 = AuctionBook(pool2)
    try:
        # Hold g2 locked: full batch (limit=1) lapses g1, probe skips g2 -> has_more=False.
        with env.open_raw_connection(autocommit=False, lock_timeout_ms=30_000) as holder:
            holder.execute("SELECT 1 FROM auction_grants WHERE grant_id = %s FOR UPDATE", [g2.grant_id])
            res_full = book2.lapse_grants(offered_max_age_seconds=60, grade=grade_filter, limit=1)
            assert [g.grant_id for g in res_full.grants] == [g1.grant_id]
            assert res_full.has_more is False

            # Nothing-selected path while g2 stays locked -> empty, has_more=False.
            res_empty = book2.lapse_grants(offered_max_age_seconds=60, grade=grade_filter, limit=5)
            assert res_empty == LapseResult(grants=(), has_more=False)
            holder.rollback()

        # After release, g2 lapses cleanly.
        res_after = book2.lapse_grants(offered_max_age_seconds=60, grade=grade_filter, limit=5)
        assert [g.grant_id for g in res_after.grants] == [g2.grant_id]
        assert res_after.has_more is False
    finally:
        pool2.close()

    if grade_filter is not None:
        assert env.book.get_grant(other_claimed.grant_id).status is GrantStatus.CLAIMED  # type: ignore[union-attr]
        assert env.book.get_grant(other_offered.grant_id).status is GrantStatus.OFFERED  # type: ignore[union-attr]

    env.assert_invariants()


@pytest.mark.parametrize("grade_filter", [None, "pro"], ids=["unfiltered", "grade_filtered"])
def test_lapse_grants_nothing_selected_probe_sees_newly_eligible_grant(
    env: BookEnv, monkeypatch: pytest.MonkeyPatch, grade_filter: str | None
) -> None:
    """G1(b): on the nothing-selected path, the probe reads a fresh clock and
    reports has_more=True at the exact expiry/age cutoff and False 1us before it."""
    g_claimed, g_settled, g_offered, g_fresh = _seed_grade_with_grants(env, "pro", 4)
    if grade_filter is not None:
        other_claimed, other_offered = _seed_other_grade_eligible_grants(env)

    # Settle g_settled so settled rows sit in the table and must never trigger has_more.
    claimed_pair = env.book.claim_grants("gw-1", limit=2, lease_seconds=60, grade="pro")
    c_main, c_to_settle = claimed_pair[0], claimed_pair[1]
    assert c_main.grant_id == g_claimed.grant_id
    assert c_to_settle.grant_id == g_settled.grant_id
    env.book.settle_grant(
        c_to_settle.grant_id, "gw-1", delivered_quantity=1, input_tokens=0, output_tokens=0, fee_bps=0
    )
    assert c_main.lease_expires_at is not None

    # Push g_fresh and g_offered creation timestamps into the future so only g_claimed is near cutoff.
    base = c_main.lease_expires_at
    with env.pool.connection() as conn, conn.transaction():
        conn.execute(
            "UPDATE auction_grants SET created_at = %s WHERE grant_id = ANY(%s)",
            [base + timedelta(hours=2), [g_offered.grant_id, g_fresh.grant_id]],
        )

    def _run_with_clocks(t1: datetime, t2: datetime) -> LapseResult:
        ticks = iter([t1, t2])
        with monkeypatch.context() as mp:
            mp.setattr(book_mod, "_clock_timestamp", lambda _conn: next(ticks))
            return env.book.lapse_grants(offered_max_age_seconds=60, grade=grade_filter, limit=5)

    # 1. Claimed lease boundary on nothing-selected probe:
    # 1us before lease_expires_at -> False; exact lease_expires_at -> True.
    assert _run_with_clocks(base - timedelta(microseconds=2), base - timedelta(microseconds=1)) == LapseResult(
        grants=(), has_more=False
    )
    assert _run_with_clocks(base - timedelta(microseconds=1), base) == LapseResult(grants=(), has_more=True)
    assert _run_with_clocks(base - timedelta(microseconds=1), base + timedelta(seconds=1)) == LapseResult(
        grants=(), has_more=True
    )

    # Lapse g_claimed cleanly so only offered grants remain.
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: base)
        lapsed_c = env.book.lapse_grants(offered_max_age_seconds=60, grade=grade_filter, limit=5)
    assert [g.grant_id for g in lapsed_c.grants] == [g_claimed.grant_id]
    assert lapsed_c.has_more is False

    # 2. Offered grant age boundary on nothing-selected probe (offered_max_age_seconds=60):
    # g_offered created at T_off, g_fresh created 1 hour later.
    t_off = base + timedelta(hours=2)
    cutoff = t_off + timedelta(seconds=60)
    with env.pool.connection() as conn, conn.transaction():
        conn.execute(
            "UPDATE auction_grants SET created_at = %s WHERE grant_id = %s",
            [t_off + timedelta(hours=1), g_fresh.grant_id],
        )
    assert _run_with_clocks(cutoff - timedelta(microseconds=2), cutoff - timedelta(microseconds=1)) == LapseResult(
        grants=(), has_more=False
    )
    assert _run_with_clocks(cutoff - timedelta(microseconds=1), cutoff) == LapseResult(
        grants=(), has_more=True
    )

    if grade_filter is not None:
        assert env.book.get_grant(other_claimed.grant_id).status is GrantStatus.CLAIMED  # type: ignore[union-attr]
        assert env.book.get_grant(other_offered.grant_id).status is GrantStatus.OFFERED  # type: ignore[union-attr]

    env.assert_invariants()


def test_place_order_uses_clock_timestamp_after_transaction_stall(env: BookEnv) -> None:
    """G2: a stalled place_order transaction stamps created_at, updated_at, deadline,
    the hold outbox row, and the order_placed event from clock_timestamp(), not now()."""
    env.book.add_grade("pro")
    wait_seconds = 0.15
    lifetime = 120

    with env.open_raw_connection(autocommit=False) as raw:
        with raw.transaction():
            txn_start_row = raw.execute("SELECT now()").fetchone()
            assert txn_start_row is not None
            txn_start: datetime = txn_start_row[0]
            raw.execute("SELECT pg_sleep(%s)", [wait_seconds])
            stalled_book = AuctionBook(_ExistingConnPool(raw))  # type: ignore[arg-type]
            order = stalled_book.place_order(
                order_id="ord-stalled",
                grade="pro",
                owner="buyer",
                batch_id="batch-stalled",
                limit_price=50,
                quantity=2,
                hold_microdollars=500,
                lifetime_seconds=lifetime,
            )

    assert order.created_at - txn_start >= timedelta(seconds=wait_seconds)
    assert order.updated_at == order.created_at
    assert order.deadline - order.created_at == timedelta(seconds=lifetime)

    outbox = env.book.list_order_outbox("ord-stalled")
    assert len(outbox) == 1
    assert outbox[0].kind is OutboxKind.HOLD
    assert outbox[0].created_at == order.created_at

    with env.pool.connection() as conn:
        ev = conn.execute(
            "SELECT at FROM auction_events WHERE kind = 'order_placed' AND order_id = 'ord-stalled'"
        ).fetchone()
        assert ev == (order.created_at,)

    # Idempotent replay still works because deadline - created_at == lifetime.
    replayed = env.book.place_order(
        order_id="ord-stalled",
        grade="pro",
        owner="buyer",
        batch_id="batch-stalled",
        limit_price=50,
        quantity=2,
        hold_microdollars=500,
        lifetime_seconds=lifetime,
    )
    assert replayed == order

    env.assert_invariants()


def test_text_arguments_at_exact_utf8_byte_bounds_are_accepted_and_stored(env: BookEnv) -> None:
    """G3: exact UTF-8 byte bounds (255 for identifiers, 128 for a new order's id,
    1000 for free text) succeed against PostgreSQL; surrogates and oversized
    values fail as RuleError."""
    book = env.book
    exact_id = "é" * 127 + "a"  # 128 chars, 255 UTF-8 bytes
    exact_order_id = "é" * 64  # 64 chars, 128 UTF-8 bytes
    exact_reason = "é" * 500  # 500 chars, 1,000 UTF-8 bytes
    assert len(exact_id.encode("utf-8")) == MAX_IDENTIFIER_BYTES
    assert len(exact_order_id.encode("utf-8")) == MAX_ORDER_ID_BYTES
    assert len(exact_reason.encode("utf-8")) == MAX_FREE_TEXT_BYTES

    grade = book.add_grade(exact_id)
    assert grade.grade == exact_id

    order = book.place_order(
        order_id=exact_order_id,
        grade=exact_id,
        owner=exact_id,
        batch_id=exact_id,
        limit_price=50,
        quantity=1,
        hold_microdollars=100,
        lifetime_seconds=60,
    )
    assert order.order_id == exact_order_id
    assert book.get_order(exact_order_id) == order

    # One byte over the order-id bound is refused although it is a legal
    # identifier everywhere else, and nothing is written for it.
    over_order_id = exact_order_id + "a"
    assert len(over_order_id.encode("utf-8")) == MAX_ORDER_ID_BYTES + 1
    with pytest.raises(RuleError, match="order_id must be at most 128 UTF-8 bytes"):
        book.place_order(
            order_id=over_order_id,
            grade=exact_id,
            owner=exact_id,
            batch_id="batch-over",
            limit_price=50,
            quantity=1,
            hold_microdollars=100,
            lifetime_seconds=60,
        )
    assert book.get_order(over_order_id) is None
    # No order can have an id this long, so every other method treats it as
    # the id of an order that does not exist.
    with pytest.raises(NotFoundError):
        book.cancel_order(over_order_id)
    with pytest.raises(NotFoundError):
        book.record_hold_result(over_order_id)
    assert book.claim_grants("gw-over", order_id=over_order_id) == ()
    assert book.list_order_grants(over_order_id) == ()
    assert book.list_order_outbox(over_order_id) == ()
    assert book.pending_ledger_instructions(order_id=over_order_id) == ()
    # The longest ledger event ids built from an order id fit a 160-character
    # ledger column: the worker puts `auction_hold:<identity>:` (26 characters)
    # before it for a hold and `auction:<identity>:release:` (29) for a release.
    assert MAX_ORDER_ID_BYTES == 128
    identity = "0" * 12
    assert len(f"auction_hold:{identity}:") + MAX_ORDER_ID_BYTES == 154
    assert len(f"auction:{identity}:release:") + MAX_ORDER_ID_BYTES == 157

    halted = book.halt_grade(exact_id, exact_reason)
    assert halted.halted is True
    assert halted.halted_reason == exact_reason
    assert book.get_grade(exact_id) == halted

    with pytest.raises(RuleError):
        book.add_grade("bad\ud800grade")
    with pytest.raises(RuleError):
        book.add_grade("a" * 6_000)
    with pytest.raises(RuleError):
        book.add_grade("é" * 128)
    with pytest.raises(RuleError):
        book.halt_grade(exact_id, "é" * 500 + "a")

    env.assert_invariants()


def test_pending_ledger_instructions_cursor_paging_and_bounds(env: BookEnv) -> None:
    """G4: after_outbox_id pages through pending rows in ascending outbox_id order
    in both unfiltered and order-filtered forms, and validates its bigint bounds."""
    book = env.book
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-1",
        grade="pro",
        owner="seller",
        provider="p1",
        model="m1",
        limit_price=100_000_000,
        max_concurrency=1,
    )
    book.resume_offer("off-1")

    # ord-1 will accumulate 4 pending charges + 1 pending release (5 pending rows),
    # interleaved with ord-2's 2 pending charges + 1 pending release (3 pending rows).
    for oid, qty in (("ord-1", 4), ("ord-2", 2)):
        book.place_order(
            order_id=oid,
            grade="pro",
            owner="buyer",
            batch_id=f"b-{oid}",
            limit_price=100_000_000,
            quantity=qty,
            hold_microdollars=10_000_000,
            lifetime_seconds=3600,
        )
        book.record_hold_result(oid, refused=False)

    # Run 6 rounds of capacity 1: 4 grants for ord-1, 2 for ord-2 (and interleave another order's hold).
    for round_idx in range(6):
        r = book.run_round("pro")
        assert len(r.grants) == 1
        g = book.claim_grants("gw-1", limit=1)[0]
        book.settle_grant(
            g.grant_id, "gw-1", delivered_quantity=1, input_tokens=1_000, output_tokens=0, fee_bps=500
        )
        if round_idx == 2:
            # Also add an unanswered hold row in the middle of the outbox sequence.
            book.place_order(
                order_id="ord-3",
                grade="pro",
                owner="buyer",
                batch_id="b-ord-3",
                limit_price=100_000_000,
                quantity=1,
                hold_microdollars=10_000,
                lifetime_seconds=3600,
            )

    all_expected = book.pending_ledger_instructions(limit=100)
    assert len(all_expected) == 9  # 5 for ord-1 + 3 for ord-2 + 1 hold for ord-3
    all_expected_ids = [row.outbox_id for row in all_expected]
    assert all_expected_ids == sorted(all_expected_ids)

    # Page through unfiltered pending instructions with limit=2.
    paged_all: list[int] = []
    cursor = 0
    for _ in range(20):
        page = book.pending_ledger_instructions(limit=2, after_outbox_id=cursor)
        if not page:
            break
        paged_all.extend(row.outbox_id for row in page)
        cursor = page[-1].outbox_id
    else:
        pytest.fail("unfiltered cursor paging did not terminate")
    assert paged_all == all_expected_ids
    assert len(set(paged_all)) == len(all_expected_ids)

    # Page through ord-1's 5 pending instructions with limit=2.
    ord1_expected_ids = [row.outbox_id for row in all_expected if row.order_id == "ord-1"]
    assert len(ord1_expected_ids) == 5
    paged_ord1: list[int] = []
    cursor = 0
    for _ in range(20):
        page = book.pending_ledger_instructions(limit=2, order_id="ord-1", after_outbox_id=cursor)
        if not page:
            break
        assert all(row.order_id == "ord-1" for row in page)
        paged_ord1.extend(row.outbox_id for row in page)
        cursor = page[-1].outbox_id
    else:
        pytest.fail("order-filtered cursor paging did not terminate")
    assert paged_ord1 == ord1_expected_ids
    assert len(set(paged_ord1)) == len(ord1_expected_ids)

    # Upper and lower bounds of after_outbox_id.
    assert book.pending_ledger_instructions(after_outbox_id=2**63 - 1) == ()
    assert book.pending_ledger_instructions(order_id="ord-1", after_outbox_id=2**63 - 1) == ()
    for bad in (-1, 2**63, True):
        with pytest.raises(RuleError):
            book.pending_ledger_instructions(after_outbox_id=bad)

    env.assert_invariants()


def test_settle_grant_replay_refuses_different_weighted_tokens_with_same_zero_charge(
    env: BookEnv,
) -> None:
    """G8: settle_grant replay checks weighted_tokens even when both round to zero charge."""
    book = env.book
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-1",
        grade="pro",
        owner="seller",
        provider="p1",
        model="m1",
        limit_price=100_000_000,
        max_concurrency=2,
    )
    book.resume_offer("off-1")
    book.place_order(
        order_id="ord-1",
        grade="pro",
        owner="buyer",
        batch_id="b-1",
        limit_price=100_000_000,
        quantity=1,
        hold_microdollars=1_000,
        lifetime_seconds=3600,
    )
    book.record_hold_result("ord-1", refused=False)
    book.run_round("pro")
    g = book.claim_grants("gw-1", limit=1)[0]

    # At price 100_000_000, 1 cached token and 2 cached tokens both round to 0 microdollars.
    settled = book.settle_grant(
        g.grant_id, "gw-1", delivered_quantity=1, input_tokens=0, output_tokens=0, cached_tokens=1, fee_bps=0
    )
    assert (settled.weighted_tokens, settled.charged_microdollars) == (1, 0)
    assert (
        book.settle_grant(
            g.grant_id,
            "gw-1",
            delivered_quantity=1,
            input_tokens=0,
            output_tokens=0,
            cached_tokens=1,
            fee_bps=0,
        )
        == settled
    )
    with pytest.raises(ConflictError, match="different results"):
        book.settle_grant(
            g.grant_id,
            "gw-1",
            delivered_quantity=1,
            input_tokens=0,
            output_tokens=0,
            cached_tokens=2,
            fee_bps=0,
        )

    env.assert_invariants()


def test_place_order_stores_and_returns_the_api_key_hash(env: BookEnv) -> None:
    """The API key hash is stored with the order, returned by every reader of the
    order, empty when not given, and one of the parameters a replay must repeat."""
    book = env.book
    book.add_grade("pro")
    params: dict[str, Any] = {
        "grade": "pro",
        "owner": "buyer",
        "limit_price": 50,
        "quantity": 1,
        "hold_microdollars": 100,
        "lifetime_seconds": 60,
    }
    longest = "é" * 64  # 64 characters, 128 UTF-8 bytes
    assert len(longest.encode("utf-8")) == MAX_API_KEY_HASH_BYTES == 128

    keyed = book.place_order(order_id="ord-key", batch_id="batch-key", api_key_hash=longest, **params)
    assert keyed.api_key_hash == longest
    assert book.get_order("ord-key") == keyed
    with env.open_raw_connection(autocommit=True) as raw:
        stored = raw.execute("SELECT api_key_hash FROM auction_orders WHERE order_id = 'ord-key'").fetchone()
    assert stored == (longest,)
    # The same call again is the same order; the same order without the hash,
    # or with another, is a conflict.
    assert book.place_order(order_id="ord-key", batch_id="batch-key", api_key_hash=longest, **params) == keyed
    with pytest.raises(ConflictError, match="different parameters"):
        book.place_order(order_id="ord-key", batch_id="batch-key", **params)
    with pytest.raises(ConflictError, match="different parameters"):
        book.place_order(order_id="ord-key", batch_id="batch-key", api_key_hash="another", **params)

    plain = book.place_order(order_id="ord-plain", batch_id="batch-plain", **params)
    assert plain.api_key_hash == ""
    with env.open_raw_connection(autocommit=True) as raw:
        stored = raw.execute("SELECT api_key_hash FROM auction_orders WHERE order_id = 'ord-plain'").fetchone()
    assert stored == ("",)
    with pytest.raises(ConflictError, match="different parameters"):
        book.place_order(order_id="ord-plain", batch_id="batch-plain", api_key_hash="another", **params)

    # Every later reader of the order carries the hash: the hold's answer, a
    # cancel, and a plain read.
    assert book.record_hold_result("ord-key", refused=False).api_key_hash == longest
    assert book.cancel_order("ord-key").api_key_hash == longest
    assert book.get_order("ord-key").api_key_hash == longest  # type: ignore[union-attr]

    # So does an order that a round fills and whose grant then lapses: the round and
    # the sweep both rewrite the order's row.
    book.place_offer(
        offer_id="off-key",
        grade="pro",
        owner="seller",
        provider="p1",
        model="m1",
        limit_price=50,
        max_concurrency=1,
    )
    book.resume_offer("off-key")
    book.place_order(
        order_id="ord-round", batch_id="batch-round", api_key_hash="hash-round", **params
    )
    book.record_hold_result("ord-round", refused=False)
    cleared = book.run_round("pro")
    assert [grant.order_id for grant in cleared.grants] == ["ord-round"]
    filled = book.get_order("ord-round")
    assert filled is not None and filled.state.granted == 1
    assert filled.api_key_hash == "hash-round"
    (claimed,) = book.claim_grants("gw-1", limit=1)
    env.expire_grant_lease(claimed.grant_id)
    lapsed = book.lapse_grants(offered_max_age_seconds=3600)
    assert [grant.grant_id for grant in lapsed.grants] == [claimed.grant_id]
    reopened = book.get_order("ord-round")
    assert reopened is not None and reopened.state.granted == 0
    assert reopened.api_key_hash == "hash-round"

    one_over = longest + "a"
    with pytest.raises(RuleError, match="api_key_hash must be at most 128 UTF-8 bytes"):
        book.place_order(order_id="ord-over", batch_id="batch-over", api_key_hash=one_over, **params)
    assert book.get_order("ord-over") is None

    env.assert_invariants()


def test_place_order_concurrent_race_same_order_id_replays_or_conflicts(env: BookEnv) -> None:
    """G8: concurrent place_order with the same order_id exercises the post-ON CONFLICT
    re-read, returning the same order for identical args and a mismatch error for differing args."""
    env.book.add_grade("pro")
    pool2 = env.make_pool(max_size=2, lock_timeout_ms=30_000)
    book2 = AuctionBook(pool2)
    try:
        # Case 1: identical arguments -> loser returns the winner's exact Order.
        same_params: dict[str, Any] = {
            "order_id": "ord-race-same",
            "grade": "pro",
            "owner": "buyer",
            "batch_id": "batch-race-same",
            "limit_price": 50,
            "quantity": 2,
            "hold_microdollars": 500,
            "lifetime_seconds": 300,
        }
        res_same: list[Order] = []
        err_same: list[BaseException] = []
        with env.open_raw_connection(autocommit=False, lock_timeout_ms=30_000) as blocker:
            blocker_pid = int(blocker.execute("SELECT pg_backend_pid()").fetchone()[0])  # type: ignore[index]
            winner = AuctionBook(_ExistingConnPool(blocker)).place_order(**same_params)  # type: ignore[arg-type]

            def _place_same() -> None:
                try:
                    res_same.append(book2.place_order(**same_params))
                except BaseException as exc:
                    err_same.append(exc)

            t = threading.Thread(target=_place_same)
            t.start()
            try:
                with env.open_raw_connection(autocommit=True) as observer:
                    _wait_until_blocked_by(observer, blocker_pid, worker=t, timeout_seconds=30.0)
                blocker.commit()
            finally:
                if not blocker.closed and blocker.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
                    blocker.rollback()
                t.join(timeout=HANG)
                assert not t.is_alive()

        assert not err_same
        assert res_same == [winner]

        # Case 2: differing arguments -> loser gets replay-mismatch ConflictError, not batch conflict.
        diff_params_1: dict[str, Any] = {
            "order_id": "ord-race-diff",
            "grade": "pro",
            "owner": "buyer",
            "batch_id": "batch-race-diff-1",
            "limit_price": 50,
            "quantity": 2,
            "hold_microdollars": 500,
            "lifetime_seconds": 300,
        }
        diff_params_2 = diff_params_1 | {"batch_id": "batch-race-diff-2", "quantity": 3}
        err_diff: list[BaseException] = []
        with env.open_raw_connection(autocommit=False, lock_timeout_ms=30_000) as blocker:
            blocker_pid = int(blocker.execute("SELECT pg_backend_pid()").fetchone()[0])  # type: ignore[index]
            AuctionBook(_ExistingConnPool(blocker)).place_order(**diff_params_1)  # type: ignore[arg-type]

            def _place_diff() -> None:
                try:
                    book2.place_order(**diff_params_2)
                except BaseException as exc:
                    err_diff.append(exc)

            t = threading.Thread(target=_place_diff)
            t.start()
            try:
                with env.open_raw_connection(autocommit=True) as observer:
                    _wait_until_blocked_by(observer, blocker_pid, worker=t, timeout_seconds=30.0)
                blocker.commit()
            finally:
                if not blocker.closed and blocker.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
                    blocker.rollback()
                t.join(timeout=HANG)
                assert not t.is_alive()

        assert len(err_diff) == 1
        assert isinstance(err_diff[0], ConflictError)
        assert "different parameters" in str(err_diff[0])
        assert "already has an order" not in str(err_diff[0])
    finally:
        pool2.close()

    env.assert_invariants()


def test_place_order_concurrent_race_same_order_id_differs_only_in_api_key_hash(env: BookEnv) -> None:
    """Concurrent place_order with the same order_id differing ONLY in api_key_hash
    waits on the uncommitted winner, raises ConflictError after the winner commits,
    and stores nothing from the conflicting caller."""
    env.book.add_grade("pro")
    pool2 = env.make_pool(max_size=2, lock_timeout_ms=30_000)
    book2 = AuctionBook(pool2)
    try:
        cases = [
            ("ord-race-hash-1", "batch-race-hash-1", "hash-first", "hash-second"),
            ("ord-race-hash-2", "batch-race-hash-2", "", "hash-nonempty"),
        ]
        for idx, (order_id, batch_id, first_hash, second_hash) in enumerate(cases, start=1):
            params_1: dict[str, Any] = {
                "order_id": order_id,
                "grade": "pro",
                "owner": "buyer",
                "batch_id": batch_id,
                "limit_price": 50,
                "quantity": 2,
                "hold_microdollars": 500,
                "lifetime_seconds": 300,
                "api_key_hash": first_hash,
            }
            params_2 = params_1 | {"api_key_hash": second_hash}
            res_second: list[Order] = []
            err_second: list[BaseException] = []

            with env.open_raw_connection(autocommit=False, lock_timeout_ms=30_000) as blocker:
                blocker_pid = int(blocker.execute("SELECT pg_backend_pid()").fetchone()[0])  # type: ignore[index]
                winner = AuctionBook(_ExistingConnPool(blocker)).place_order(**params_1)  # type: ignore[arg-type]

                def _place_second(
                    p: dict[str, Any] = params_2,
                    r: list[Order] = res_second,
                    e: list[BaseException] = err_second,
                ) -> None:
                    try:
                        r.append(book2.place_order(**p))
                    except BaseException as exc:
                        e.append(exc)

                t = threading.Thread(target=_place_second)
                t.start()
                try:
                    with env.open_raw_connection(autocommit=True) as observer:
                        _wait_until_blocked_by(observer, blocker_pid, worker=t, timeout_seconds=30.0)
                    blocker.commit()
                finally:
                    if not blocker.closed and blocker.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
                        blocker.rollback()
                    t.join(timeout=HANG)
                    assert not t.is_alive()

            assert not res_second
            assert len(err_second) == 1
            assert isinstance(err_second[0], ConflictError)
            assert "different parameters" in str(err_second[0])
            assert "already has an order" not in str(err_second[0])

            stored = env.book.get_order(order_id)
            assert stored == winner
            assert stored is not None and stored.api_key_hash == first_hash

            with env.pool.connection() as conn, conn.transaction():
                order_rows = conn.execute(
                    "SELECT order_id, api_key_hash FROM auction_orders WHERE order_id = %s",
                    [order_id],
                ).fetchall()
                total_orders = conn.execute("SELECT count(*) FROM auction_orders").fetchone()
            assert order_rows == [(order_id, first_hash)]
            assert total_orders == (idx,)
            assert [row.kind for row in env.book.list_order_outbox(order_id)] == [OutboxKind.HOLD]
            assert [ev[0] for ev in env.list_events(order_id=order_id)] == ["order_placed"]
    finally:
        pool2.close()

    env.assert_invariants()


def test_round_deadline_boundaries_and_halted_partially_filled_expiry(
    env: BookEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """G7: halted rounds expire PARTIALLY_FILLED orders past deadline and leave unexpired
    orders alone; on both halted and live grades deadline == round_now expires and +1us does not."""
    book = env.book
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-1",
        grade="pro",
        owner="seller",
        provider="p1",
        model="m1",
        limit_price=30,
        max_concurrency=4,
    )
    book.resume_offer("off-1")

    # Insert ord-pf-exp and ord-pf-live first, partially fill both (2 of 4 granted each).
    for oid in ("ord-pf-exp", "ord-pf-live"):
        book.place_order(
            order_id=oid,
            grade="pro",
            owner="buyer",
            batch_id=f"b-{oid}",
            limit_price=50,
            quantity=4,
            hold_microdollars=1_000,
            lifetime_seconds=3600,
        )
        book.record_hold_result(oid, refused=False)
    # Give ord-pf-exp an offer cap of 2 by running two orders of 4 against cap 6? Simpler:
    # cap=2 fills 2 of ord-pf-exp, then cap=4 (2 free) fills 2 of ord-pf-live.
    book.change_offer_capacity("off-1", 2)
    r_pf1 = book.run_round("pro")
    assert len(r_pf1.grants) == 1 and r_pf1.grants[0].order_id == "ord-pf-exp"
    book.change_offer_capacity("off-1", 4)
    # Make ord-pf-live rank ahead of ord-pf-exp for the next 2 slots via earlier deadline.
    with env.pool.connection() as conn, conn.transaction():
        conn.execute(
            "UPDATE auction_orders SET deadline = deadline - interval '10 seconds' WHERE order_id = 'ord-pf-live'"
        )
    r_pf2 = book.run_round("pro")
    assert len(r_pf2.grants) == 1 and r_pf2.grants[0].order_id == "ord-pf-live"
    assert book.get_order("ord-pf-exp").state == OrderState(OrderStatus.PARTIALLY_FILLED, 4, 2, 2, 0)  # type: ignore[union-attr]
    assert book.get_order("ord-pf-live").state == OrderState(OrderStatus.PARTIALLY_FILLED, 4, 2, 2, 0)  # type: ignore[union-attr]

    # Now insert NEW orders (ord-new-exp sorts BEFORE ord-pf-exp, even though inserted later).
    for oid in ("ord-new-exp", "ord-new-live"):
        book.place_order(
            order_id=oid,
            grade="pro",
            owner="buyer",
            batch_id=f"b-{oid}",
            limit_price=50,
            quantity=2,
            hold_microdollars=1_000,
            lifetime_seconds=3600,
        )
        book.record_hold_result(oid, refused=False)

    assert r_pf2.round is not None
    t_halted = r_pf2.round.cleared_at + timedelta(minutes=5)
    t_live = t_halted + timedelta(minutes=5)
    with env.pool.connection() as conn, conn.transaction():
        for oid, dl in (
            ("ord-pf-exp", t_halted),
            ("ord-new-exp", t_halted),
            ("ord-pf-live", t_halted + timedelta(microseconds=1)),
            ("ord-new-live", t_live + timedelta(microseconds=1)),
        ):
            conn.execute(
                "UPDATE auction_orders SET created_at = %s - interval '60 seconds', deadline = %s WHERE order_id = %s",
                [dl, dl, oid],
            )

    # Halted grade round at exact t_halted: expires ord-new-exp and ord-pf-exp in ascending id order;
    # leaves ord-pf-live (+1us) and ord-new-live untouched.
    book.halt_grade("pro", "maintenance")
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_halted)
        res_halted = book.run_round("pro")
    assert res_halted.halted is True
    assert res_halted.round is None
    assert res_halted.expired_order_ids == ("ord-new-exp", "ord-pf-exp")
    assert book.get_order("ord-pf-exp").state == OrderState(OrderStatus.EXPIRED, 4, 0, 2, 0)  # type: ignore[union-attr]
    assert book.get_order("ord-new-exp").state == OrderState(OrderStatus.EXPIRED, 2, 0, 0, 0)  # type: ignore[union-attr]
    assert book.get_order("ord-pf-live").state == OrderState(OrderStatus.PARTIALLY_FILLED, 4, 2, 2, 0)  # type: ignore[union-attr]
    assert book.get_order("ord-new-live").state == OrderState(OrderStatus.NEW, 2, 2, 0, 0)  # type: ignore[union-attr]

    # Live grade round at exact t_live: set ord-pf-live.deadline == t_live, ord-new-live.deadline == t_live + 1us.
    book.resume_grade("pro")
    book.change_offer_capacity("off-1", 10)
    with env.pool.connection() as conn, conn.transaction():
        conn.execute(
            "UPDATE auction_orders SET created_at = %s - interval '60 seconds', deadline = %s WHERE order_id = 'ord-pf-live'",
            [t_live, t_live],
        )
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_live)
        res_live = book.run_round("pro")
    assert res_live.halted is False
    assert res_live.round is not None
    assert res_live.expired_order_ids == ("ord-pf-live",)
    assert [g.order_id for g in res_live.grants] == ["ord-new-live"]

    env.assert_invariants()


def test_claim_grants_orders_by_created_at_then_grant_id_both_forms(
    env: BookEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """G7: claim_grants orders by (created_at, grant_id) ascending in both unfiltered
    and grade-filtered forms, even when a later grant_id has an earlier created_at."""
    book = env.book
    for g in ("g1", "g2"):
        book.add_grade(g)
        book.place_offer(
            offer_id=f"off-{g}",
            grade=g,
            owner=f"seller-{g}",
            provider=f"p-{g}",
            model=f"m-{g}",
            limit_price=30,
            max_concurrency=10,
        )
        book.resume_offer(f"off-{g}")

    created_orders: list[Order] = []
    for oid, g in (("o-g1-1", "g1"), ("o-g2-1", "g2"), ("o-g1-2", "g1"), ("o-g1-3", "g1")):
        created_orders.append(
            book.place_order(
                order_id=oid,
                grade=g,
                owner="buyer",
                batch_id=f"b-{oid}",
                limit_price=50,
                quantity=1,
                hold_microdollars=100,
                lifetime_seconds=3600,
            )
        )
        book.record_hold_result(oid, refused=False)

    # Clear g1 first at T2, then g2 at an EARLIER instant T1 using patched clock
    # (both well before the 3600s order deadlines).
    t2 = created_orders[-1].created_at + timedelta(seconds=60)
    t1 = t2 - timedelta(seconds=10)
    # Pause o-g1-2 and o-g1-3? No, cap=1 so only o-g1-1 fills in round 1.
    book.change_offer_capacity("off-g1", 1)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t2)
        r_g1 = book.run_round("g1")
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t1)
        r_g2 = book.run_round("g2")

    g_g1 = r_g1.grants[0]
    g_g2 = r_g2.grants[0]
    assert g_g2.grant_id > g_g1.grant_id
    assert g_g2.created_at < g_g1.created_at

    # Unfiltered claim(limit=1) must return g_g2 first despite its higher grant_id.
    c1 = book.claim_grants("gw-1", limit=1)
    assert [g.grant_id for g in c1] == [g_g2.grant_id]
    c2 = book.claim_grants("gw-1", limit=1)
    assert [g.grant_id for g in c2] == [g_g1.grant_id]

    # Grade-filtered form on g1: create two grants (o-g1-2, o-g1-3) in separate rounds so
    # g_later_id has a higher grant_id and later heap tuple, then give it an earlier created_at.
    book.change_offer_capacity("off-g1", 2)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t2 + timedelta(seconds=10))
        r_g1_b = book.run_round("g1")
    book.change_offer_capacity("off-g1", 3)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t2 + timedelta(seconds=20))
        r_g1_c = book.run_round("g1")
    g_early_id = r_g1_b.grants[0]
    g_later_id = r_g1_c.grants[0]
    assert g_later_id.grant_id > g_early_id.grant_id
    with env.pool.connection() as conn, conn.transaction():
        conn.execute(
            "UPDATE auction_grants SET created_at = %s WHERE grant_id = %s",
            [t1, g_later_id.grant_id],
        )

    # Also put an even older offered grant in g2 so grade filtering is tested simultaneously.
    book.place_order(
        order_id="o-g2-2",
        grade="g2",
        owner="buyer",
        batch_id="b-o-g2-2",
        limit_price=50,
        quantity=1,
        hold_microdollars=100,
        lifetime_seconds=3600,
    )
    book.record_hold_result("o-g2-2", refused=False)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t1 + timedelta(seconds=1))
        r_g2_old = book.run_round("g2")
    assert len(r_g2_old.grants) == 1
    with env.pool.connection() as conn, conn.transaction():
        conn.execute(
            "UPDATE auction_grants SET created_at = %s WHERE grant_id = %s",
            [t1 - timedelta(seconds=10), r_g2_old.grants[0].grant_id],
        )

    # Grade-filtered claim(grade="g1", limit=1) picks g_later_id (earlier created_at, higher grant_id).
    cf1 = book.claim_grants("gw-1", grade="g1", limit=1)
    assert [g.grant_id for g in cf1] == [g_later_id.grant_id]
    cf2 = book.claim_grants("gw-1", grade="g1", limit=1)
    assert [g.grant_id for g in cf2] == [g_early_id.grant_id]
    assert book.get_grant(r_g2_old.grants[0].grant_id).status is GrantStatus.OFFERED  # type: ignore[union-attr]

    env.assert_invariants()


def test_claim_and_renew_lease_lengths_are_exact_seconds(
    env: BookEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """G7: claim_grants and renew_lease compute lease_expires_at in exact seconds."""
    g = _seed_grade_with_grants(env, "pro", 1)[0]
    t_claim = datetime(2030, 1, 1, 12, 0, 0, tzinfo=UTC)
    t_renew = t_claim + timedelta(seconds=10)

    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_claim)
        claimed = env.book.claim_grants("gw-1", limit=1, lease_seconds=75)
    assert len(claimed) == 1 and claimed[0].grant_id == g.grant_id
    assert claimed[0].updated_at == t_claim
    assert claimed[0].lease_expires_at == t_claim + timedelta(seconds=75)

    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_renew)
        renewed = env.book.renew_lease(g.grant_id, "gw-1", lease_seconds=45)
    assert renewed.updated_at == t_renew
    assert renewed.lease_expires_at == t_renew + timedelta(seconds=45)
    # A renewal replaces the lease: this one ends twenty seconds before the old one did.
    assert renewed.lease_expires_at == claimed[0].lease_expires_at - timedelta(seconds=20)
    assert "can be earlier" in (inspect.getdoc(AuctionBook.renew_lease) or "")

    env.assert_invariants()


def test_settle_grant_replay_checks_each_grants_own_charge_split(env: BookEnv) -> None:
    """G7: with two settled grants, replaying each checks its own charge row split."""
    book = env.book
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-1",
        grade="pro",
        owner="seller",
        provider="p1",
        model="m1",
        limit_price=100_000_000,
        max_concurrency=4,
    )
    book.resume_offer("off-1")
    for oid in ("ord-1", "ord-2"):
        book.place_order(
            order_id=oid,
            grade="pro",
            owner="buyer",
            batch_id=f"b-{oid}",
            limit_price=100_000_000,
            quantity=1,
            hold_microdollars=1_000_000,
            lifetime_seconds=3600,
        )
        book.record_hold_result(oid, refused=False)
    book.run_round("pro")
    g1, g2 = book.claim_grants("gw-1", limit=2)

    s1 = book.settle_grant(
        g1.grant_id, "gw-1", delivered_quantity=1, input_tokens=10_000, output_tokens=0, fee_bps=1000
    )
    s2 = book.settle_grant(
        g2.grant_id, "gw-1", delivered_quantity=1, input_tokens=20_000, output_tokens=0, fee_bps=2500
    )
    assert s1.charged_microdollars > 0 and s2.charged_microdollars > 0

    assert (
        book.settle_grant(
            g1.grant_id, "gw-1", delivered_quantity=1, input_tokens=10_000, output_tokens=0, fee_bps=1000
        )
        == s1
    )
    assert (
        book.settle_grant(
            g2.grant_id, "gw-1", delivered_quantity=1, input_tokens=20_000, output_tokens=0, fee_bps=2500
        )
        == s2
    )
    with pytest.raises(ConflictError):
        book.settle_grant(
            g2.grant_id, "gw-1", delivered_quantity=1, input_tokens=20_000, output_tokens=0, fee_bps=1000
        )

    env.assert_invariants()


@pytest.mark.parametrize("grade_filter", [None, "pro"], ids=["unfiltered", "grade_filtered"])
def test_lapse_grants_exact_boundaries_and_grant_id_order(
    env: BookEnv, monkeypatch: pytest.MonkeyPatch, grade_filter: str | None
) -> None:
    """G7: exact <= boundaries for claimed lease_expires_at and offered created_at,
    plus grant_id ascending order when limit < eligible count, in both forms."""
    g_c_exact, g_c_plus1, g_o_exact, g_o_plus1, g_low, g_high = _seed_grade_with_grants(env, "pro", 6)
    if grade_filter is not None:
        other_claimed, other_offered = _seed_other_grade_eligible_grants(env)

    # Claim the first two grants; leave the remaining four offered.
    claimed = env.book.claim_grants("gw-1", limit=2, lease_seconds=60, grade="pro")
    assert [g.grant_id for g in claimed] == [g_c_exact.grant_id, g_c_plus1.grant_id]

    t_sweep = datetime(2030, 6, 1, 12, 0, 0, tzinfo=UTC)
    with env.pool.connection() as conn, conn.transaction():
        conn.execute(
            "UPDATE auction_grants SET lease_expires_at = %s WHERE grant_id = %s",
            [t_sweep, g_c_exact.grant_id],
        )
        conn.execute(
            "UPDATE auction_grants SET lease_expires_at = %s WHERE grant_id = %s",
            [t_sweep + timedelta(microseconds=1), g_c_plus1.grant_id],
        )
        # Keep offered grants younger than cutoff during the claimed-boundary check.
        conn.execute(
            "UPDATE auction_grants SET created_at = %s WHERE grant_id = ANY(%s)",
            [
                t_sweep + timedelta(hours=1),
                [g_o_exact.grant_id, g_o_plus1.grant_id, g_low.grant_id, g_high.grant_id],
            ],
        )

    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_sweep)
        res_claimed = env.book.lapse_grants(offered_max_age_seconds=60, grade=grade_filter, limit=10)
    assert [g.grant_id for g in res_claimed.grants] == [g_c_exact.grant_id]
    assert res_claimed.has_more is False
    assert env.book.get_grant(g_c_plus1.grant_id).status is GrantStatus.CLAIMED  # type: ignore[union-attr]

    # Offered boundary: created_at == t_sweep - 60s lapses; +1us younger does not.
    with env.pool.connection() as conn, conn.transaction():
        conn.execute(
            "UPDATE auction_grants SET created_at = %s WHERE grant_id = %s",
            [t_sweep - timedelta(seconds=60), g_o_exact.grant_id],
        )
        conn.execute(
            "UPDATE auction_grants SET created_at = %s WHERE grant_id = %s",
            [t_sweep - timedelta(seconds=60) + timedelta(microseconds=1), g_o_plus1.grant_id],
        )
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_sweep)
        res_offered = env.book.lapse_grants(offered_max_age_seconds=60, grade=grade_filter, limit=10)
    assert [g.grant_id for g in res_offered.grants] == [g_o_exact.grant_id]
    assert res_offered.has_more is False
    assert env.book.get_grant(g_o_plus1.grant_id).status is GrantStatus.OFFERED  # type: ignore[union-attr]

    # Order check with limit=1: update g_high BEFORE g_low so g_low's physical heap tuple
    # sits after g_high's, ensuring a missing ORDER BY or DESC picks g_high instead of g_low.
    assert g_low.grant_id < g_high.grant_id
    with env.pool.connection() as conn, conn.transaction():
        conn.execute(
            "UPDATE auction_grants SET created_at = %s WHERE grant_id = %s",
            [t_sweep - timedelta(seconds=120), g_high.grant_id],
        )
    with env.pool.connection() as conn, conn.transaction():
        conn.execute(
            "UPDATE auction_grants SET created_at = %s WHERE grant_id = %s",
            [t_sweep - timedelta(seconds=120), g_low.grant_id],
        )

    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_sweep)
        res_order = env.book.lapse_grants(offered_max_age_seconds=60, grade=grade_filter, limit=1)
    assert [g.grant_id for g in res_order.grants] == [g_low.grant_id]
    assert res_order.has_more is True

    if grade_filter is not None:
        assert env.book.get_grant(other_claimed.grant_id).status is GrantStatus.CLAIMED  # type: ignore[union-attr]
        assert env.book.get_grant(other_offered.grant_id).status is GrantStatus.OFFERED  # type: ignore[union-attr]

    env.assert_invariants()


def test_mark_ledger_instruction_applied_names_earliest_pending_instruction(env: BookEnv) -> None:
    """G7: when two earlier instructions are pending, the error names the earliest one."""
    book = env.book
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-1",
        grade="pro",
        owner="seller",
        provider="p1",
        model="m1",
        limit_price=100_000_000,
        max_concurrency=1,
    )
    book.resume_offer("off-1")
    book.place_order(
        order_id="ord-1",
        grade="pro",
        owner="buyer",
        batch_id="b-1",
        limit_price=100_000_000,
        quantity=2,
        hold_microdollars=1_000_000,
        lifetime_seconds=3600,
    )
    book.record_hold_result("ord-1", refused=False)

    for _ in range(2):
        book.run_round("pro")
        g = book.claim_grants("gw-1", limit=1)[0]
        book.settle_grant(
            g.grant_id, "gw-1", delivered_quantity=1, input_tokens=10_000, output_tokens=0, fee_bps=500
        )

    outbox = book.list_order_outbox("ord-1")
    assert [row.kind for row in outbox] == [OutboxKind.HOLD, OutboxKind.CHARGE, OutboxKind.CHARGE, OutboxKind.RELEASE]
    charge_1, charge_2, release = outbox[1], outbox[2], outbox[3]
    assert charge_1.outbox_id < charge_2.outbox_id < release.outbox_id

    with pytest.raises(RuleError) as exc_info:
        book.mark_ledger_instruction_applied(release.outbox_id)
    msg = str(exc_info.value)
    assert f"earlier instruction {charge_1.outbox_id} is still pending" in msg
    assert str(charge_2.outbox_id) not in msg

    env.assert_invariants()


def test_list_order_grants_returns_created_at_then_grant_id_order(env: BookEnv) -> None:
    """G7: list_order_grants returns grants ordered by (created_at ASC, grant_id ASC),
    even when a grant's heap tuple moves after later grants."""
    book = env.book
    book.add_grade("pro")
    for idx in (1, 2):
        book.place_offer(
            offer_id=f"off-{idx}",
            grade="pro",
            owner=f"seller-{idx}",
            provider=f"p-{idx}",
            model=f"m-{idx}",
            limit_price=30,
            max_concurrency=1,
        )
        book.resume_offer(f"off-{idx}")
    book.place_order(
        order_id="ord-1",
        grade="pro",
        owner="buyer",
        batch_id="b-1",
        limit_price=50,
        quantity=3,
        hold_microdollars=1_000,
        lifetime_seconds=3600,
    )
    book.record_hold_result("ord-1", refused=False)

    # Round 1 creates two grants with identical created_at and ascending grant_ids.
    r1 = book.run_round("pro")
    assert len(r1.grants) == 2
    g1a, g1b = r1.grants[0], r1.grants[1]
    assert g1a.created_at == g1b.created_at
    assert g1a.grant_id < g1b.grant_id

    # Round 2 (after increasing capacity) creates a third grant with a strictly later created_at.
    book.change_offer_capacity("off-1", 2)
    r2 = book.run_round("pro")
    assert len(r2.grants) == 1
    g2 = r2.grants[0]
    assert g2.created_at > g1a.created_at

    # Claim g1a so PostgreSQL writes a new heap tuple for g1a AFTER g1b and g2.
    claimed = book.claim_grants("gw-1", limit=1)
    assert [g.grant_id for g in claimed] == [g1a.grant_id]

    listed = book.list_order_grants("ord-1")
    assert [g.grant_id for g in listed] == [g1a.grant_id, g1b.grant_id, g2.grant_id]

    env.assert_invariants()


def test_documented_bounds_exact_values_and_edges(env: BookEnv) -> None:
    """G7: pin the documented constants and test accepted-at-bound vs refused-one-past."""
    assert MAX_LEASE_SECONDS == 3600
    assert not hasattr(book_mod, "MAX_ROUND_MIN_INTERVAL_SECONDS")
    run_round_params = inspect.signature(AuctionBook.run_round).parameters
    assert "min_interval_seconds" not in run_round_params
    assert run_round_params["once_per_minute"].kind is inspect.Parameter.KEYWORD_ONLY
    assert run_round_params["once_per_minute"].default is False
    assert MAX_CLAIM_LIMIT == 1_000
    assert MAX_READY_LIMIT == 1_000
    assert DEFAULT_LAPSE_LIMIT == 500
    assert MAX_LAPSE_LIMIT == 1_000
    assert MAX_OUTBOX_LIMIT == 10_000
    assert MAX_ROUND_TOTAL == 2**63 - 1
    assert inspect.signature(AuctionBook.lapse_grants).parameters["limit"].default == 500
    assert inspect.signature(AuctionBook.ready_orders).parameters["limit"].default == 100

    # Constructor max_round_total edge.
    AuctionBook(env.pool, max_round_total=2**63 - 1)
    with pytest.raises(RuleError):
        AuctionBook(env.pool, max_round_total=2**63)

    g = _seed_grade_with_grants(env, "pro", 1)[0]
    book = env.book

    # MAX_CLAIM_LIMIT (1000) and MAX_LEASE_SECONDS (3600).
    claimed = book.claim_grants("gw-1", limit=1_000, lease_seconds=3600)
    assert [x.grant_id for x in claimed] == [g.grant_id]
    with pytest.raises(RuleError):
        book.claim_grants("gw-1", limit=1_001)
    with pytest.raises(RuleError):
        book.claim_grants("gw-1", lease_seconds=3601)

    # renew_lease at MAX_LEASE_SECONDS (3600) vs 3601.
    renewed = book.renew_lease(g.grant_id, "gw-1", lease_seconds=3600)
    assert renewed.lease_expires_at == renewed.updated_at + timedelta(seconds=3600)
    with pytest.raises(RuleError):
        book.renew_lease(g.grant_id, "gw-1", lease_seconds=3601)

    # MAX_LAPSE_LIMIT (1000) vs 1001.
    assert book.lapse_grants(offered_max_age_seconds=60, limit=1_000) == LapseResult(grants=(), has_more=False)
    with pytest.raises(RuleError):
        book.lapse_grants(offered_max_age_seconds=60, limit=1_001)

    # MAX_OUTBOX_LIMIT (10000) vs 10001.
    assert book.pending_ledger_instructions(limit=10_000) == ()
    with pytest.raises(RuleError):
        book.pending_ledger_instructions(limit=10_001)

    # Bigint IDs: 2**63 refused as RuleError, 2**63 - 1 not found / None.
    with pytest.raises(RuleError):
        book.mark_ledger_instruction_applied(2**63)
    with pytest.raises(NotFoundError):
        book.mark_ledger_instruction_applied(2**63 - 1)
    with pytest.raises(RuleError):
        book.get_round(2**63)
    assert book.get_round(2**63 - 1) is None

    env.assert_invariants()


def test_validation_and_error_translation_never_leak_raw_db_errors(env: BookEnv) -> None:
    book = env.book
    book.add_grade("pro")

    # Duplicate grade -> ConflictError.
    with pytest.raises(ConflictError):
        book.add_grade("pro")
    # F4 foreseeable bad inputs against real PostgreSQL -> RuleError, never raw psycopg errors.
    with pytest.raises(RuleError):
        book.add_grade("bad\0grade")
    with pytest.raises(RuleError):
        book.halt_grade("pro", "bad\0reason")
    with pytest.raises(RuleError):
        book.pending_ledger_instructions(limit=2**63)
    with pytest.raises(RuleError):
        book.claim_grants("gw-1", lease_seconds=10**12)
    with pytest.raises(RuleError):
        book.lapse_grants(offered_max_age_seconds=10**30)
    with pytest.raises(RuleError):
        book.lapse_grants(offered_max_age_seconds=60, limit=MAX_LAPSE_LIMIT + 1)
    # Exact upper bounds are accepted cleanly.
    assert book.pending_ledger_instructions(limit=MAX_OUTBOX_LIMIT) == ()
    assert book.claim_grants("gw-1", limit=MAX_CLAIM_LIMIT, lease_seconds=MAX_LEASE_SECONDS) == ()
    assert book.lapse_grants(offered_max_age_seconds=MAX_OFFERED_AGE_SECONDS, limit=MAX_LAPSE_LIMIT) == LapseResult(
        grants=(), has_more=False
    )
    # Missing grade -> NotFoundError.
    with pytest.raises(NotFoundError):
        book.halt_grade("missing", "why")
    with pytest.raises(NotFoundError):
        book.resume_grade("missing")
    with pytest.raises(NotFoundError):
        book.run_round("missing")
    with pytest.raises(NotFoundError):
        book.place_offer(
            offer_id="f0", grade="missing", owner="s", provider="p", model="m", limit_price=10, max_concurrency=1
        )
    with pytest.raises(NotFoundError):
        book.place_order(
            order_id="o0",
            grade="missing",
            owner="b",
            batch_id="b0",
            limit_price=10,
            quantity=1,
            hold_microdollars=10,
            lifetime_seconds=60,
        )
    # Missing entities -> NotFoundError.
    with pytest.raises(NotFoundError):
        book.resume_offer("no-offer")
    with pytest.raises(NotFoundError):
        book.record_hold_result("no-order")
    with pytest.raises(NotFoundError):
        book.cancel_order("no-order")
    with pytest.raises(NotFoundError):
        book.renew_lease("no-grant", "gw-1")
    with pytest.raises(NotFoundError):
        book.settle_grant("no-grant", "gw-1", delivered_quantity=0, input_tokens=0, output_tokens=0, fee_bps=0)
    with pytest.raises(NotFoundError):
        book.mark_ledger_instruction_applied(999_999)

    # Bad offer params -> RuleError.
    with pytest.raises(RuleError):
        book.place_offer(offer_id="f1", grade="pro", owner="s", provider="p1", model="m1", max_concurrency=1)
    with pytest.raises(RuleError):
        book.place_offer(
            offer_id="f1",
            grade="pro",
            owner="s",
            provider="p1",
            model="m1",
            limit_price=10,
            limit_bps=100,
            max_concurrency=1,
        )
    with pytest.raises(RuleError):
        book.place_offer(
            offer_id="f1", grade="pro", owner="s", provider="p1", model="m1", limit_price=MAX_PRICE + 1, max_concurrency=1
        )
    with pytest.raises(RuleError):
        book.place_offer(
            offer_id="f1",
            grade="pro",
            owner="s",
            provider="p1",
            model="m1",
            limit_bps=MAX_PERCENT_BPS + 1,
            max_concurrency=1,
        )
    with pytest.raises(RuleError):
        book.place_offer(
            offer_id="f1",
            grade="pro",
            owner="s",
            provider="p1",
            model="m1",
            limit_price=10,
            max_concurrency=MAX_OFFER_CONCURRENCY + 1,
        )

    book.place_offer(
        offer_id="f1",
        grade="pro",
        owner="s",
        provider="p1",
        model="m1",
        limit_price=TOKENS_PER_BILLION,
        max_concurrency=2,
    )
    # Duplicate offer_id and duplicate active (provider, model, grade) -> ConflictError.
    with pytest.raises(ConflictError):
        book.place_offer(
            offer_id="f1", grade="pro", owner="s", provider="p2", model="m2", limit_price=10, max_concurrency=1
        )
    with pytest.raises(ConflictError):
        book.place_offer(
            offer_id="f2", grade="pro", owner="s", provider="p1", model="m1", limit_price=10, max_concurrency=1
        )
    with pytest.raises(RuleError):
        book.pause_offer("f1", paused_for="bad-cause")

    # Bad order params -> RuleError.
    base_order: dict[str, Any] = {
        "order_id": "o-bad",
        "grade": "pro",
        "owner": "b",
        "batch_id": "b-bad",
        "limit_price": TOKENS_PER_BILLION,
        "quantity": 2,
        "hold_microdollars": 10,
        "lifetime_seconds": MIN_ORDER_DEADLINE_SECONDS,
        "on_deadline": OnDeadline.SPOT,
    }
    for overrides in (
        {"quantity": 0},
        {"quantity": MAX_ORDER_REQUESTS + 1},
        {"quantity": True},
        {"limit_price": 0},
        {"limit_price": MAX_PRICE + 1},
        {"limit_bps": 0},
        {"limit_bps": MAX_PERCENT_BPS + 1},
        {"hold_microdollars": -1},
        {"hold_microdollars": MAX_HOLD_MICRODOLLARS + 1},
        {"hold_microdollars": 1.0},
        {"lifetime_seconds": MIN_ORDER_DEADLINE_SECONDS - 1},
        {"lifetime_seconds": MAX_ORDER_DEADLINE_SECONDS + 1},
        {"lifetime_seconds": True},
        {"on_deadline": "spot"},
    ):
        with pytest.raises(RuleError):
            book.place_order(**(base_order | overrides))

    # Bad index_level -> RuleError.
    for bad_idx in (0, -1, MAX_INDEX_LEVEL + 1, True, 100.0):
        with pytest.raises(RuleError):
            book.run_round("pro", index_level=bad_idx)  # type: ignore[arg-type]

    # Boundary lifetime: exact 31 days accepted.
    o_max = book.place_order(
        **(base_order | {"order_id": "o-max", "batch_id": "b-max", "lifetime_seconds": MAX_ORDER_DEADLINE_SECONDS})
    )
    assert o_max.deadline - o_max.created_at == timedelta(seconds=MAX_ORDER_DEADLINE_SECONDS)

    # Settle errors: offered grant, delivered > quantity, zero delivered with tokens, charge > hold, bad fee_bps.
    book.resume_offer("f1")
    book.record_hold_result("o-max", refused=False)
    r = book.run_round("pro")
    gid = r.grants[0].grant_id

    with pytest.raises(ConflictError, match="not been claimed"):
        book.settle_grant(gid, "gw-1", delivered_quantity=1, input_tokens=1, output_tokens=0, fee_bps=0)
    with pytest.raises(ConflictError, match="offered"):
        book.renew_lease(gid, "gw-1")

    book.claim_grants("gw-1", limit=1)
    with pytest.raises(RuleError, match="exceeds grant quantity"):
        book.settle_grant(gid, "gw-1", delivered_quantity=3, input_tokens=1, output_tokens=0, fee_bps=0)
    with pytest.raises(RuleError, match="delivered_quantity is zero"):
        book.settle_grant(gid, "gw-1", delivered_quantity=0, input_tokens=1, output_tokens=0, fee_bps=0)
    with pytest.raises(RuleError, match="fee_bps"):
        book.settle_grant(gid, "gw-1", delivered_quantity=1, input_tokens=1, output_tokens=0, fee_bps=BASIS_POINTS + 1)
    with pytest.raises(RuleError, match="weighted tokens"):
        book.settle_grant(
            gid, "gw-1", delivered_quantity=1, input_tokens=0, output_tokens=0, cached_tokens=MAX_WEIGHTED_TOKENS + 1, fee_bps=0
        )
    # At price = TOKENS_PER_BILLION, 2 input tokens = 20 microdollars > hold (10).
    with pytest.raises(RuleError, match="remaining hold"):
        book.settle_grant(gid, "gw-1", delivered_quantity=1, input_tokens=2, output_tokens=0, fee_bps=0)

    # Valid settle succeeds, then cancel of completed order -> RuleError, renew of settled -> ConflictError.
    book.settle_grant(gid, "gw-1", delivered_quantity=2, input_tokens=1, output_tokens=0, fee_bps=0)
    with pytest.raises(RuleError):
        book.cancel_order("o-max")
    with pytest.raises(ConflictError):
        book.renew_lease(gid, "gw-1")

    env.assert_invariants()


# --- (b) Model-based property test -------------------------------------------


def _model_deadline_us(deadline: datetime) -> int:
    """Independent Unix-microsecond conversion so the model does not call book._deadline_us."""
    utc = deadline.astimezone(UTC)
    return calendar.timegm(utc.utctimetuple()) * 1_000_000 + utc.microsecond


@dataclass
class _ModelOffer:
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
    sequence: int


@dataclass
class _ModelOrder:
    order_id: str
    grade: str
    owner: str
    state: OrderState
    limit_price: int
    limit_bps: int | None
    deadline_us: int
    expired_clock: bool
    hold: int
    charged: int
    sequence: int


@dataclass
class _ModelGrant:
    grant_id: str
    grade: str
    order_id: str
    offer_id: str
    quantity: int
    price: int
    status: GrantStatus
    claimed_by: str | None
    created_at: datetime
    lease_expired: bool = False
    settled_args: tuple[int, int, int, int, int] | None = None
    delivered_quantity: int = 0
    weighted_tokens: int = 0
    charged_microdollars: int = 0


@dataclass
class _ModelOutboxRow:
    kind: OutboxKind
    order_id: str
    grant_id: str | None
    amount: int
    provider: int
    fee: int
    applied: bool = False
    refused: bool = False


class _ReferenceModel:
    """In-memory model built solely from clearing.clear, lifecycle.OrderState, and pricing.

    Predicts arrival sequences, round clearing results, claim ordering, and lapse
    batches from caller inputs instead of copying answers from ``AuctionBook``.
    """

    def __init__(self, grades: tuple[str, ...]) -> None:
        self.grades = grades
        self.halted: dict[str, bool] = {g: False for g in grades}
        self._next_seq = 1
        self.last_cleared_at: dict[str, datetime | None] = {g: None for g in grades}
        self.last_clear_id: int = 0
        self.offers: dict[str, _ModelOffer] = {}
        self.orders: dict[str, _ModelOrder] = {}
        self.grants: dict[str, _ModelGrant] = {}
        self.outbox: dict[str, list[_ModelOutboxRow]] = {}

    def _alloc_seq(self) -> int:
        seq = self._next_seq
        self._next_seq += 1
        return seq

    def add_offer(
        self,
        *,
        offer_id: str,
        grade: str,
        owner: str,
        provider: str,
        model_name: str,
        limit_price: int | None,
        limit_bps: int | None,
        max_concurrency: int,
        db_offer: Offer,
    ) -> None:
        seq = self._alloc_seq()
        assert db_offer.offer_id == offer_id
        assert db_offer.grade == grade
        assert db_offer.owner == owner
        assert db_offer.provider == provider
        assert db_offer.model == model_name
        assert db_offer.status is OfferStatus.PAUSED
        assert db_offer.paused_for == ""
        assert db_offer.limit_price == limit_price
        assert db_offer.limit_bps == limit_bps
        assert db_offer.max_concurrency == max_concurrency
        assert db_offer.in_flight == 0
        assert db_offer.sequence == seq
        self.offers[offer_id] = _ModelOffer(
            offer_id=offer_id,
            grade=grade,
            owner=owner,
            provider=provider,
            model=model_name,
            status=OfferStatus.PAUSED,
            paused_for="",
            limit_price=limit_price,
            limit_bps=limit_bps,
            max_concurrency=max_concurrency,
            in_flight=0,
            sequence=seq,
        )

    def resume_offer(self, offer_id: str) -> None:
        off = self.offers[offer_id]
        off.status = OfferStatus.LIVE
        off.paused_for = ""

    def pause_offer(self, offer_id: str, paused_for: str) -> None:
        off = self.offers[offer_id]
        if off.status is OfferStatus.LIVE:
            off.status = OfferStatus.PAUSED
            off.paused_for = paused_for
        elif off.status is OfferStatus.PAUSED and paused_for == OFFER_PAUSED_FOR_ERRORS:
            off.paused_for = OFFER_PAUSED_FOR_ERRORS

    def suspend_offer(self, offer_id: str) -> None:
        off = self.offers[offer_id]
        off.status = OfferStatus.SUSPENDED
        off.paused_for = ""

    def lift_suspension(self, offer_id: str) -> None:
        off = self.offers[offer_id]
        off.status = OfferStatus.PAUSED
        off.paused_for = ""

    def withdraw_offer(self, offer_id: str) -> None:
        off = self.offers[offer_id]
        off.status = OfferStatus.WITHDRAWN
        off.paused_for = ""

    def change_offer_limit(
        self,
        offer_id: str,
        limit_price: int | None,
        limit_bps: int | None,
        db_offer: Offer,
    ) -> None:
        new_seq = self._alloc_seq()
        assert db_offer.sequence == new_seq
        assert db_offer.limit_price == limit_price
        assert db_offer.limit_bps == limit_bps
        off = self.offers[offer_id]
        off.limit_price = limit_price
        off.limit_bps = limit_bps
        off.sequence = new_seq

    def change_offer_capacity(self, offer_id: str, max_concurrency: int, db_offer: Offer) -> None:
        off = self.offers[offer_id]
        assert db_offer.sequence == off.sequence
        assert db_offer.max_concurrency == max_concurrency
        off.max_concurrency = max_concurrency

    def add_order(
        self,
        *,
        order_id: str,
        grade: str,
        owner: str,
        batch_id: str,
        limit_price: int,
        limit_bps: int | None,
        quantity: int,
        hold: int,
        lifetime_seconds: int,
        on_deadline: OnDeadline,
        db_order: Order,
    ) -> None:
        seq = self._alloc_seq()
        state = OrderState.received(quantity)
        expected_deadline = db_order.created_at + timedelta(seconds=lifetime_seconds)
        assert db_order.order_id == order_id
        assert db_order.grade == grade
        assert db_order.owner == owner
        assert db_order.batch_id == batch_id
        assert db_order.state == state
        assert db_order.limit_price == limit_price
        assert db_order.limit_bps == limit_bps
        assert db_order.deadline == expected_deadline
        assert db_order.on_deadline is on_deadline
        assert db_order.hold_microdollars == hold
        assert db_order.charged_microdollars == 0
        assert db_order.sequence == seq
        self.orders[order_id] = _ModelOrder(
            order_id=order_id,
            grade=grade,
            owner=owner,
            state=state,
            limit_price=limit_price,
            limit_bps=limit_bps,
            deadline_us=_model_deadline_us(expected_deadline),
            expired_clock=False,
            hold=hold,
            charged=0,
            sequence=seq,
        )
        self.outbox[order_id] = [
            _ModelOutboxRow(OutboxKind.HOLD, order_id, None, hold, 0, 0)
        ]

    def _maybe_release(self, order: _ModelOrder) -> bool:
        if order.state.is_final:
            self.outbox[order.order_id].append(
                _ModelOutboxRow(OutboxKind.RELEASE, order.order_id, None, order.hold - order.charged, 0, 0)
            )
            return True
        return False

    def record_hold(self, order_id: str, refused: bool) -> bool:
        order = self.orders[order_id]
        hold_row = self.outbox[order_id][0]
        if hold_row.applied:
            return False
        hold_row.applied = True
        hold_row.refused = refused
        if order.state.status is OrderStatus.PENDING_NEW:
            order.state = order.state.rejected() if refused else order.state.funded()
            return self._maybe_release(order)
        return False

    def cancel_order(self, order_id: str) -> tuple[bool, bool]:
        order = self.orders[order_id]
        had_granted = order.state.granted > 0
        order.state = order.state.canceled()
        released = self._maybe_release(order)
        return had_granted, released

    def run_round(
        self,
        grade: str,
        index_level: int | None,
        res: RoundResult,
        stored_round: Round | None,
        db_grade: Grade,
    ) -> tuple[int, int, int]:
        """Verify the entire ``RoundResult`` and stored round row against ``clearing.clear``.

        Returns ``(expired_count, grants_created, releases_written)``.
        """
        expected_expired: list[str] = []
        releases_written = 0
        for oid in sorted(self.orders):
            order = self.orders[oid]
            if (
                order.grade == grade
                and order.state.status in (OrderStatus.NEW, OrderStatus.PARTIALLY_FILLED)
                and order.expired_clock
            ):
                order.state = order.state.expired()
                if self._maybe_release(order):
                    releases_written += 1
                expected_expired.append(oid)

        assert res.expired_order_ids == tuple(expected_expired)
        assert res.halted is self.halted[grade]
        assert res.refused_reason is None and not res.refused

        if self.halted[grade]:
            assert res.round is None
            assert stored_round is None
            assert res.grants == ()
            assert res.self_match_blocked == ()
            assert db_grade.last_cleared_at == self.last_cleared_at[grade]
            return len(expected_expired), 0, releases_written

        bids: list[Bid] = []
        for oid in sorted(self.orders):
            order = self.orders[oid]
            if order.grade != grade:
                continue
            if order.state.status not in (OrderStatus.NEW, OrderStatus.PARTIALLY_FILLED):
                continue
            if order.limit_bps is not None:
                if index_level is None:
                    continue
                lim = pegged_bid_limit(index_level, order.limit_bps, order.limit_price)
            else:
                lim = order.limit_price
            bids.append(Bid(oid, order.owner, lim, order.state.open, order.deadline_us, order.sequence))

        asks: list[Ask] = []
        for fid in sorted(self.offers):
            off = self.offers[fid]
            if off.grade != grade or off.status is not OfferStatus.LIVE:
                continue
            avail = free_capacity(off.max_concurrency, off.in_flight)
            if avail == 0:
                continue
            if off.limit_bps is not None:
                if index_level is None:
                    continue
                lim = price_at(index_level, off.limit_bps)
            else:
                assert off.limit_price is not None
                lim = off.limit_price
            asks.append(Ask(fid, off.owner, lim, avail, off.sequence))

        outcome = clear(bids, asks)
        assert res.round is not None
        assert stored_round == res.round
        assert res.round.clear_id > self.last_clear_id
        prev_cleared = self.last_cleared_at[grade]
        if prev_cleared is not None:
            assert res.round.cleared_at > prev_cleared
        self.last_clear_id = res.round.clear_id
        self.last_cleared_at[grade] = res.round.cleared_at
        assert db_grade.last_cleared_at == res.round.cleared_at

        assert res.round.index_level == index_level
        assert res.round.price == outcome.price
        assert res.round.volume == outcome.volume
        assert res.round.demand_at_price == outcome.demand_at_price
        assert res.round.supply_at_price == outcome.supply_at_price
        assert res.self_match_blocked == outcome.self_match_blocked

        assert len(res.grants) == len(outcome.fills)
        for fill, db_grant in zip(outcome.fills, res.grants, strict=True):
            assert (db_grant.grade, db_grant.order_id, db_grant.offer_id, db_grant.quantity, db_grant.price) == (
                grade,
                fill.order_id,
                fill.offer_id,
                fill.quantity,
                outcome.price,
            )
            assert db_grant.created_at == res.round.cleared_at
            assert db_grant.updated_at == res.round.cleared_at
            self.orders[fill.order_id].state = self.orders[fill.order_id].state.filled(fill.quantity)
            self.offers[fill.offer_id].in_flight += fill.quantity
            assert outcome.price is not None
            self.grants[db_grant.grant_id] = _ModelGrant(
                grant_id=db_grant.grant_id,
                grade=grade,
                order_id=fill.order_id,
                offer_id=fill.offer_id,
                quantity=fill.quantity,
                price=outcome.price,
                status=GrantStatus.OFFERED,
                claimed_by=None,
                created_at=res.round.cleared_at,
            )
        return len(expected_expired), len(res.grants), releases_written

    def claim_grants(
        self,
        gateway_id: str,
        limit: int,
        claimed: tuple[Grant, ...],
        *,
        grade: str | None = None,
    ) -> int:
        expected_ids = [
            mg.grant_id
            for mg in sorted(
                (
                    g
                    for g in self.grants.values()
                    if g.status is GrantStatus.OFFERED and (grade is None or g.grade == grade)
                ),
                key=lambda g: (g.created_at, g.grant_id),
            )[:limit]
        ]
        assert [g.grant_id for g in claimed] == expected_ids
        for g in claimed:
            assert g.status is GrantStatus.CLAIMED
            assert g.claimed_by == gateway_id
            assert g.lease_expires_at is not None
            mg = self.grants[g.grant_id]
            mg.status = GrantStatus.CLAIMED
            mg.claimed_by = gateway_id
        return len(claimed)

    def settle_grant(
        self,
        grant_id: str,
        delivered: int,
        input_tokens: int,
        output_tokens: int,
        cached_tokens: int,
        fee_bps: int,
    ) -> tuple[bool, bool]:
        """Returns ``(charge_written, release_written)``."""
        mg = self.grants[grant_id]
        if mg.status is GrantStatus.SETTLED:
            return False, False
        units = weighted_tokens(
            input_tokens=input_tokens, output_tokens=output_tokens, cached_tokens=cached_tokens
        )
        charge = usage_cost_microdollars(
            mg.price, input_tokens=input_tokens, output_tokens=output_tokens, cached_tokens=cached_tokens
        )
        prov, fee = split_fee(charge, fee_bps)
        order = self.orders[mg.order_id]
        offer = self.offers[mg.offer_id]

        mg.status = GrantStatus.SETTLED
        mg.settled_args = (delivered, input_tokens, output_tokens, cached_tokens, fee_bps)
        mg.delivered_quantity = delivered
        mg.weighted_tokens = units
        mg.charged_microdollars = charge
        undelivered = mg.quantity - delivered
        if delivered > 0:
            order.state = order.state.delivered(delivered)
        if undelivered > 0:
            order.state = order.state.handed_back(undelivered)
        order.charged += charge
        offer.in_flight -= mg.quantity
        charge_written = charge > 0
        if charge_written:
            self.outbox[order.order_id].append(
                _ModelOutboxRow(OutboxKind.CHARGE, order.order_id, grant_id, charge, prov, fee)
            )
        release_written = self._maybe_release(order)
        return charge_written, release_written

    def lapse_grants(
        self,
        result: LapseResult,
        *,
        offered_max_age_seconds: int,
        now: datetime,
        limit: int,
        grade: str | None = None,
    ) -> tuple[int, int, int]:
        """Verify batch ordering and ``has_more`` against eligible grants.

        Returns ``(lapsed_by_lease, lapsed_by_offered_age, releases_written)``.
        """
        cutoff = now - timedelta(seconds=offered_max_age_seconds)
        eligible = sorted(
            gid
            for gid, mg in self.grants.items()
            if (grade is None or mg.grade == grade)
            and (
                (mg.status is GrantStatus.CLAIMED and mg.lease_expired)
                or (mg.status is GrantStatus.OFFERED and mg.created_at <= cutoff)
            )
        )
        expected_batch = eligible[:limit]
        expected_has_more = len(eligible) > limit
        assert [g.grant_id for g in result.grants] == expected_batch
        assert result.has_more is expected_has_more

        by_lease = 0
        by_age = 0
        releases_written = 0
        for gid in expected_batch:
            mg = self.grants[gid]
            if mg.status is GrantStatus.CLAIMED:
                by_lease += 1
            else:
                by_age += 1
            mg.status = GrantStatus.LAPSED
            order = self.orders[mg.order_id]
            offer = self.offers[mg.offer_id]
            order.state = order.state.handed_back(mg.quantity)
            offer.in_flight -= mg.quantity
            if self._maybe_release(order):
                releases_written += 1
        return by_lease, by_age, releases_written

    def mark_outbox_applied(self, order_id: str, index_in_order: int) -> None:
        self.outbox[order_id][index_in_order].applied = True

    def assert_matches_db(self, book: AuctionBook) -> None:
        seen_grant_ids: set[str] = set()
        for oid, mo in self.orders.items():
            db_order = book.get_order(oid)
            assert db_order is not None
            assert db_order.grade == mo.grade
            assert db_order.state == mo.state
            assert db_order.charged_microdollars == mo.charged
            db_outbox = book.list_order_outbox(oid)
            assert [
                (
                    r.kind,
                    r.grant_id,
                    r.amount_microdollars,
                    r.provider_microdollars,
                    r.fee_microdollars,
                    r.applied_at is not None,
                    r.refused,
                )
                for r in db_outbox
            ] == [
                (r.kind, r.grant_id, r.amount, r.provider, r.fee, r.applied, r.refused)
                for r in self.outbox[oid]
            ]
            for db_grant in book.list_order_grants(oid):
                seen_grant_ids.add(db_grant.grant_id)
                mg = self.grants[db_grant.grant_id]
                assert db_grant.grade == mg.grade
                assert db_grant.order_id == mg.order_id
                assert db_grant.offer_id == mg.offer_id
                assert db_grant.quantity == mg.quantity
                assert db_grant.price == mg.price
                assert db_grant.status is mg.status
                assert db_grant.claimed_by == mg.claimed_by
                assert db_grant.created_at == mg.created_at
                assert db_grant.delivered_quantity == mg.delivered_quantity
                assert db_grant.weighted_tokens == mg.weighted_tokens
                assert db_grant.charged_microdollars == mg.charged_microdollars
                if mg.status is GrantStatus.CLAIMED:
                    assert db_grant.lease_expires_at is not None
                else:
                    assert db_grant.lease_expires_at is None
        assert seen_grant_ids == set(self.grants)
        for fid, mf in self.offers.items():
            db_offer = book.get_offer(fid)
            assert db_offer is not None
            assert db_offer.grade == mf.grade
            assert db_offer.status is mf.status
            assert db_offer.paused_for == mf.paused_for
            assert db_offer.max_concurrency == mf.max_concurrency
            assert db_offer.in_flight == mf.in_flight
            assert db_offer.limit_price == mf.limit_price
            assert db_offer.limit_bps == mf.limit_bps


def test_multi_grade_filters_and_subsecond_deadline_priority(env: BookEnv) -> None:
    book = env.book
    book.add_grade("g1")
    book.add_grade("g2")

    for g in ("g1", "g2"):
        book.place_offer(
            offer_id=f"off-{g}",
            grade=g,
            owner="seller",
            provider=f"p-{g}",
            model="m1",
            limit_price=30,
            max_concurrency=1,
        )
        book.resume_offer(f"off-{g}")

    # Two orders in g1 at the same price; ord-late arrives first (lower sequence) but has a deadline
    # 500ms LATER than ord-soon. Sub-second deadline priority must still serve ord-soon first.
    book.place_order(
        order_id="ord-late",
        grade="g1",
        owner="buyer-1",
        batch_id="b-late",
        limit_price=50,
        quantity=1,
        hold_microdollars=100,
        lifetime_seconds=3600,
    )
    book.place_order(
        order_id="ord-soon",
        grade="g1",
        owner="buyer-2",
        batch_id="b-soon",
        limit_price=50,
        quantity=1,
        hold_microdollars=100,
        lifetime_seconds=3600,
    )
    with env.pool.connection() as conn, conn.transaction():
        conn.execute(
            """
            UPDATE auction_orders
            SET deadline = (SELECT deadline FROM auction_orders WHERE order_id = 'ord-late') - interval '500 milliseconds'
            WHERE order_id = 'ord-soon'
            """
        )
    book.record_hold_result("ord-late", refused=False)
    book.record_hold_result("ord-soon", refused=False)

    book.place_order(
        order_id="ord-g2",
        grade="g2",
        owner="buyer-3",
        batch_id="b-g2",
        limit_price=50,
        quantity=1,
        hold_microdollars=100,
        lifetime_seconds=3600,
    )
    book.record_hold_result("ord-g2", refused=False)

    r1 = book.run_round("g1")
    r2 = book.run_round("g2")
    assert len(r1.grants) == 1 and r1.grants[0].order_id == "ord-soon"
    assert len(r2.grants) == 1 and r2.grants[0].order_id == "ord-g2"

    # claim_grants filtered by grade='g2' claims only g2's grant.
    claimed_g2 = book.claim_grants("gw-1", limit=10, grade="g2")
    assert [g.grant_id for g in claimed_g2] == [r2.grants[0].grant_id]

    # lapse_grants filtered by grade='g2' does not lapse g1's aged offered grant.
    env.age_offered_grant(r1.grants[0].grant_id, age_seconds=120)
    assert book.lapse_grants(offered_max_age_seconds=60, grade="g2") == LapseResult(grants=(), has_more=False)
    lapsed_g1 = book.lapse_grants(offered_max_age_seconds=60, grade="g1")
    assert lapsed_g1.has_more is False
    assert [g.grant_id for g in lapsed_g1.grants] == [r1.grants[0].grant_id]

    env.assert_invariants()


def test_reference_model_lapse_age_threshold_and_settled_grant_fields(env: BookEnv) -> None:
    """_ReferenceModel applies offered_max_age_seconds against grant age and
    compares settled grants' delivered_quantity, weighted_tokens, and charge."""
    book = env.book
    book.add_grade("G1")
    model = _ReferenceModel(("G1",))

    t0 = datetime(2030, 6, 1, 12, 0, tzinfo=UTC)
    clock = [t0]
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: clock[0])

        off = book.place_offer(
            offer_id="off-1",
            grade="G1",
            owner="seller",
            provider="p1",
            model="m1",
            limit_price=20_000_000,
            max_concurrency=4,
        )
        model.add_offer(
            offer_id="off-1",
            grade="G1",
            owner="seller",
            provider="p1",
            model_name="m1",
            limit_price=20_000_000,
            limit_bps=None,
            max_concurrency=4,
            db_offer=off,
        )
        book.resume_offer("off-1")
        model.resume_offer("off-1")

        for oid in ("ord-1", "ord-2"):
            hold = order_hold_microdollars(40_000_000, [(100_000, 10_000)] * 2)
            o = book.place_order(
                order_id=oid,
                grade="G1",
                owner="buyer",
                batch_id=f"batch-{oid}",
                limit_price=40_000_000,
                quantity=2,
                hold_microdollars=hold,
                lifetime_seconds=3600,
            )
            model.add_order(
                order_id=oid,
                grade="G1",
                owner="buyer",
                batch_id=f"batch-{oid}",
                limit_price=40_000_000,
                limit_bps=None,
                quantity=2,
                hold=hold,
                lifetime_seconds=3600,
                on_deadline=OnDeadline.SPOT,
                db_order=o,
            )
            book.record_hold_result(oid, refused=False)
            model.record_hold(oid, False)

        clock[0] = t0 + timedelta(seconds=10)
        r = book.run_round("G1")
        assert r.round is not None
        db_grade = book.get_grade("G1")
        assert db_grade is not None
        model.run_round("G1", None, r, book.get_round(r.round.clear_id), db_grade)
        g_settle, g_age = r.grants[0].grant_id, r.grants[1].grant_id

        # Claim and settle the first grant; assert_matches_db checks settled fields.
        clock[0] = t0 + timedelta(seconds=15)
        claimed = book.claim_grants("gw-1", limit=1, lease_seconds=300)
        model.claim_grants("gw-1", 1, claimed)
        assert claimed[0].grant_id == g_settle
        book.settle_grant(
            g_settle,
            "gw-1",
            delivered_quantity=1,
            input_tokens=20_000,
            output_tokens=2_000,
            cached_tokens=4_000,
            fee_bps=500,
        )
        model.settle_grant(g_settle, 1, 20_000, 2_000, 4_000, 500)
        model.assert_matches_db(book)

        # Mutating any settled field on the model must be caught by assert_matches_db.
        mg_s = model.grants[g_settle]
        assert mg_s.delivered_quantity == 1 and mg_s.weighted_tokens > 0 and mg_s.charged_microdollars > 0
        for attr in ("delivered_quantity", "weighted_tokens", "charged_microdollars"):
            orig = getattr(mg_s, attr)
            setattr(mg_s, attr, orig + 1)
            with pytest.raises(AssertionError):
                model.assert_matches_db(book)
            setattr(mg_s, attr, orig)

        # Age the second offered grant by 120s: ineligible at 3600s and 121s, eligible at 120s.
        clock[0] = t0 + timedelta(seconds=20)
        new_created = env.age_offered_grant(g_age, age_seconds=120, now=clock[0])
        model.grants[g_age].created_at = new_created.astimezone(UTC)

        for too_high in (3600, 121):
            res_none = book.lapse_grants(offered_max_age_seconds=too_high, limit=10)
            by_lease, by_age, _ = model.lapse_grants(
                res_none, offered_max_age_seconds=too_high, now=clock[0], limit=10
            )
            assert (by_lease, by_age) == (0, 0)
            model.assert_matches_db(book)

        res_exact = book.lapse_grants(offered_max_age_seconds=120, limit=10)
        by_lease, by_age, _ = model.lapse_grants(
            res_exact, offered_max_age_seconds=120, now=clock[0], limit=10
        )
        assert (by_lease, by_age) == (0, 1)
        model.assert_matches_db(book)

    env.assert_invariants()


# 30 seeded sequences of 18-26 random operations each (~650 transactional steps against PG),
# each seeded with a crossing live offer and funded order so every trading/money path runs.
_MODEL_SEQUENCES = 30


@pytest.mark.parametrize("model_seed", [20261205, 20261206, 20261209])
def test_random_operation_sequences_match_pure_model(
    pg_dsn: str, admin_conn: psycopg.Connection[Any], model_seed: int
) -> None:
    coverage: dict[str, int] = {
        "grants_created": 0,
        "grants_claimed": 0,
        "filtered_claims": 0,
        "settlements_full": 0,
        "settlements_partial": 0,
        "settlements_positive_zero_charge": 0,
        "lapses_lease": 0,
        "lapses_offered_age": 0,
        "filtered_lapses": 0,
        "cancels_with_granted": 0,
        "deadline_expiries": 0,
        "charge_instructions": 0,
        "releases": 0,
    }

    @seed(model_seed)
    @settings(max_examples=_MODEL_SEQUENCES, deadline=None, database=None)
    @given(st.data())
    def _run_sequence(data: st.DataObject) -> None:
        env = _create_env(pg_dsn, admin_conn, max_size=2)
        clock = [datetime(2030, 1, 1, 0, 0, tzinfo=UTC)]
        try:
            with pytest.MonkeyPatch.context() as mp:
                mp.setattr(book_mod, "_clock_timestamp", lambda _conn: clock[0])
                book = env.book
                grades = ("G1", "G2")
                for grade in grades:
                    book.add_grade(grade)
                model = _ReferenceModel(grades)

                buyers = ("acct-b1", "acct-b2", "acct-both")
                sellers = ("acct-s1", "acct-both")
                next_offer_num = 1
                next_order_num = 1

                # Seed live offers and funded orders across both grades so rounds clear
                # multiple grants (including multi-grant orders) and grade filters matter.
                for fid, grade, owner, price, cap in (
                    ("off-0a", "G1", "acct-s1", 15_000_000, 3),
                    ("off-0b", "G1", "acct-s1", 20_000_000, 4),
                    ("off-0c", "G2", "acct-s1", 18_000_000, 3),
                ):
                    seed_off = book.place_offer(
                        offer_id=fid,
                        grade=grade,
                        owner=owner,
                        provider=f"prov-{fid}",
                        model=f"m-{fid}",
                        limit_price=price,
                        max_concurrency=cap,
                    )
                    model.add_offer(
                        offer_id=fid,
                        grade=grade,
                        owner=owner,
                        provider=f"prov-{fid}",
                        model_name=f"m-{fid}",
                        limit_price=price,
                        limit_bps=None,
                        max_concurrency=cap,
                        db_offer=seed_off,
                    )
                    book.resume_offer(fid)
                    model.resume_offer(fid)

                for oid, grade, owner, ceiling, qty in (
                    ("ord-0a", "G1", "acct-b1", 40_000_000, 5),
                    ("ord-0b", "G1", "acct-b2", 35_000_000, 4),
                    ("ord-0c", "G2", "acct-b1", 40_000_000, 3),
                ):
                    seed_hold = order_hold_microdollars(ceiling, [(100_000, 10_000)] * qty)
                    seed_ord = book.place_order(
                        order_id=oid,
                        grade=grade,
                        owner=owner,
                        batch_id=f"batch-{oid}",
                        limit_price=ceiling,
                        limit_bps=None,
                        quantity=qty,
                        hold_microdollars=seed_hold,
                        lifetime_seconds=3600,
                        on_deadline=OnDeadline.SPOT,
                    )
                    model.add_order(
                        order_id=oid,
                        grade=grade,
                        owner=owner,
                        batch_id=f"batch-{oid}",
                        limit_price=ceiling,
                        limit_bps=None,
                        quantity=qty,
                        hold=seed_hold,
                        lifetime_seconds=3600,
                        on_deadline=OnDeadline.SPOT,
                        db_order=seed_ord,
                    )
                    book.record_hold_result(oid, refused=False)
                    if model.record_hold(oid, False):
                        coverage["releases"] += 1

                steps = data.draw(st.integers(18, 26))
                for _ in range(steps):
                    clock[0] += timedelta(milliseconds=10)
                    actions: list[str] = []

                    non_withdrawn = [fid for fid, f in model.offers.items() if f.status is not OfferStatus.WITHDRAWN]
                    paused_offers = [fid for fid, f in model.offers.items() if f.status is OfferStatus.PAUSED]
                    live_or_paused = [
                        fid for fid, f in model.offers.items() if f.status in (OfferStatus.LIVE, OfferStatus.PAUSED)
                    ]
                    suspended_offers = [fid for fid, f in model.offers.items() if f.status is OfferStatus.SUSPENDED]
                    ready_grades = [
                        g
                        for g in grades
                        if (
                            not model.halted[g]
                            and any(
                                f.grade == g
                                and f.status is OfferStatus.LIVE
                                and free_capacity(f.max_concurrency, f.in_flight) > 0
                                for f in model.offers.values()
                            )
                            and any(
                                o.grade == g and o.state.status in (OrderStatus.NEW, OrderStatus.PARTIALLY_FILLED)
                                for o in model.orders.values()
                            )
                        )
                        or any(
                            o.grade == g
                            and o.expired_clock
                            and o.state.status in (OrderStatus.NEW, OrderStatus.PARTIALLY_FILLED)
                            for o in model.orders.values()
                        )
                    ]
                    offered_grants = [gid for gid, g in model.grants.items() if g.status is GrantStatus.OFFERED]
                    claimed_grants = [gid for gid, g in model.grants.items() if g.status is GrantStatus.CLAIMED]
                    settled_grants = [gid for gid, g in model.grants.items() if g.status is GrantStatus.SETTLED]

                    # Bias the trading pipeline (clear -> claim -> settle/lapse) strongly so every
                    # money path is hit heavily across the seeded run.
                    if ready_grades:
                        actions.extend(["run_round"] * 8)
                    else:
                        actions.append("run_round")

                    if offered_grants:
                        actions.extend(["claim_grants"] * 8 + ["age_and_lapse"] * 4)
                    if claimed_grants:
                        actions.extend(
                            ["settle_grant"] * 10 + ["expire_lease_and_lapse"] * 5 + ["renew_lease"]
                        )
                    if settled_grants:
                        actions.append("replay_settle")

                    unanswered_holds = [oid for oid, rows in model.outbox.items() if not rows[0].applied]
                    answered_holds = [oid for oid, rows in model.outbox.items() if rows[0].applied]
                    if unanswered_holds:
                        actions.extend(["record_hold"] * 5)
                    if answered_holds:
                        actions.append("replay_hold")

                    actions.extend(["place_order"] * 3 + ["place_offer"] * 2)
                    if any(model.halted.values()):
                        actions.extend(["toggle_halt"] * 6)
                    else:
                        actions.append("toggle_halt")

                    if paused_offers:
                        actions.extend(["resume_offer"] * 3)
                    if len(live_or_paused) > 1:
                        actions.extend(["pause_offer", "suspend_offer"])
                    if suspended_offers:
                        actions.append("lift_suspension")
                    if len(non_withdrawn) > 1:
                        actions.append("withdraw_offer")
                    if non_withdrawn:
                        actions.extend(["change_limit", "change_capacity"])

                    cancelable = [
                        oid
                        for oid, o in model.orders.items()
                        if o.state.status in (OrderStatus.PENDING_NEW, OrderStatus.NEW, OrderStatus.PARTIALLY_FILLED)
                        or (o.state.status is OrderStatus.FILLED and not o.state.is_final)
                    ]
                    cancelable_with_granted = [oid for oid in cancelable if model.orders[oid].state.granted > 0]
                    if cancelable:
                        actions.append("cancel_order")
                    if cancelable_with_granted:
                        actions.extend(["cancel_granted_order"] * 4)

                    expirable = [oid for oid, o in model.orders.items() if not o.expired_clock and not o.state.is_final]
                    if expirable:
                        actions.extend(["expire_deadline"] * 3)

                    applicable_outbox = [
                        (oid, idx)
                        for oid, rows in model.outbox.items()
                        for idx, row in enumerate(rows)
                        if idx > 0 and not row.applied and all(r.applied for r in rows[:idx])
                    ]
                    if applicable_outbox:
                        actions.extend(["apply_outbox"] * 2)

                    action = data.draw(st.sampled_from(actions))

                    if action == "place_offer":
                        fid = f"off-{next_offer_num}"
                        next_offer_num += 1
                        grade = data.draw(st.sampled_from(grades))
                        owner = data.draw(st.sampled_from(sellers))
                        pegged = data.draw(st.sampled_from([False, False, True]))
                        cap = data.draw(st.integers(1, 6))
                        provider = f"prov-{fid}"
                        model_name = f"m-{fid}"
                        if pegged:
                            bps = data.draw(st.sampled_from([3_000, 5_000, 8_000]))
                            off = book.place_offer(
                                offer_id=fid,
                                grade=grade,
                                owner=owner,
                                provider=provider,
                                model=model_name,
                                limit_bps=bps,
                                max_concurrency=cap,
                            )
                            model.add_offer(
                                offer_id=fid,
                                grade=grade,
                                owner=owner,
                                provider=provider,
                                model_name=model_name,
                                limit_price=None,
                                limit_bps=bps,
                                max_concurrency=cap,
                                db_offer=off,
                            )
                        else:
                            lp = data.draw(st.sampled_from([10_000_000, 20_000_000, 25_000_000]))
                            off = book.place_offer(
                                offer_id=fid,
                                grade=grade,
                                owner=owner,
                                provider=provider,
                                model=model_name,
                                limit_price=lp,
                                max_concurrency=cap,
                            )
                            model.add_offer(
                                offer_id=fid,
                                grade=grade,
                                owner=owner,
                                provider=provider,
                                model_name=model_name,
                                limit_price=lp,
                                limit_bps=None,
                                max_concurrency=cap,
                                db_offer=off,
                            )
                        if data.draw(st.sampled_from([True, True, True, False])):
                            book.resume_offer(fid)
                            model.resume_offer(fid)

                    elif action == "resume_offer":
                        fid = data.draw(st.sampled_from(paused_offers))
                        book.resume_offer(fid)
                        model.resume_offer(fid)

                    elif action == "pause_offer":
                        fid = data.draw(st.sampled_from(live_or_paused))
                        cause = data.draw(st.sampled_from(["", OFFER_PAUSED_FOR_ERRORS]))
                        book.pause_offer(fid, paused_for=cause)
                        model.pause_offer(fid, cause)

                    elif action == "suspend_offer":
                        fid = data.draw(st.sampled_from(live_or_paused))
                        book.suspend_offer(fid)
                        model.suspend_offer(fid)

                    elif action == "lift_suspension":
                        fid = data.draw(st.sampled_from(suspended_offers))
                        book.lift_offer_suspension(fid)
                        model.lift_suspension(fid)

                    elif action == "withdraw_offer":
                        fid = data.draw(st.sampled_from(non_withdrawn))
                        book.withdraw_offer(fid)
                        model.withdraw_offer(fid)

                    elif action == "change_limit":
                        fid = data.draw(st.sampled_from(non_withdrawn))
                        if data.draw(st.sampled_from([False, False, True])):
                            bps = data.draw(st.sampled_from([3_000, 6_000, 9_000]))
                            updated = book.change_offer_limit(fid, limit_bps=bps)
                            model.change_offer_limit(fid, None, bps, updated)
                        else:
                            lp = data.draw(st.sampled_from([10_000_000, 20_000_000, 30_000_000]))
                            updated = book.change_offer_limit(fid, limit_price=lp)
                            model.change_offer_limit(fid, lp, None, updated)

                    elif action == "change_capacity":
                        fid = data.draw(st.sampled_from(non_withdrawn))
                        cap = data.draw(st.integers(0, 8))
                        updated = book.change_offer_capacity(fid, cap)
                        model.change_offer_capacity(fid, cap, updated)

                    elif action == "place_order":
                        grade = data.draw(st.sampled_from(grades))
                        if model.halted[grade]:
                            with pytest.raises(RuleError, match="halted"):
                                book.place_order(
                                    order_id=f"halted-{next_order_num}",
                                    grade=grade,
                                    owner="acct-b1",
                                    batch_id=f"bh-{next_order_num}",
                                    limit_price=20_000_000,
                                    quantity=1,
                                    hold_microdollars=10_000,
                                    lifetime_seconds=300,
                                )
                        else:
                            oid = f"ord-{next_order_num}"
                            next_order_num += 1
                            owner = data.draw(st.sampled_from(buyers))
                            qty = data.draw(st.integers(2, 5))
                            ceiling = data.draw(st.sampled_from([30_000_000, 40_000_000, 50_000_000]))
                            order_bps = data.draw(st.sampled_from([None, None, 8_000, 12_000]))
                            lifetime = data.draw(st.sampled_from([60, 300, 3600]))
                            on_dl = data.draw(st.sampled_from([OnDeadline.SPOT, OnDeadline.CANCEL]))
                            batch_id = f"batch-{oid}"
                            # Size hold generously for max 100k input + 10k output per request.
                            hold = order_hold_microdollars(ceiling, [(100_000, 10_000)] * qty)
                            ord_obj = book.place_order(
                                order_id=oid,
                                grade=grade,
                                owner=owner,
                                batch_id=batch_id,
                                limit_price=ceiling,
                                limit_bps=order_bps,
                                quantity=qty,
                                hold_microdollars=hold,
                                lifetime_seconds=lifetime,
                                on_deadline=on_dl,
                            )
                            model.add_order(
                                order_id=oid,
                                grade=grade,
                                owner=owner,
                                batch_id=batch_id,
                                limit_price=ceiling,
                                limit_bps=order_bps,
                                quantity=qty,
                                hold=hold,
                                lifetime_seconds=lifetime,
                                on_deadline=on_dl,
                                db_order=ord_obj,
                            )

                    elif action == "record_hold":
                        oid = data.draw(st.sampled_from(unanswered_holds))
                        refused = data.draw(st.sampled_from([False, False, False, False, False, True]))
                        book.record_hold_result(oid, refused=refused)
                        if model.record_hold(oid, refused):
                            coverage["releases"] += 1

                    elif action == "replay_hold":
                        oid = data.draw(st.sampled_from(answered_holds))
                        prev_refused = model.outbox[oid][0].refused
                        book.record_hold_result(oid, refused=prev_refused)

                    elif action in ("cancel_order", "cancel_granted_order"):
                        pool_oids = cancelable_with_granted if action == "cancel_granted_order" else cancelable
                        oid = data.draw(st.sampled_from(pool_oids))
                        book.cancel_order(oid)
                        had_granted, released = model.cancel_order(oid)
                        if had_granted:
                            coverage["cancels_with_granted"] += 1
                        if released:
                            coverage["releases"] += 1

                    elif action == "toggle_halt":
                        halted_grades = [g for g in grades if model.halted[g]]
                        grade = data.draw(st.sampled_from(halted_grades if halted_grades else grades))
                        if model.halted[grade]:
                            book.resume_grade(grade)
                            model.halted[grade] = False
                        else:
                            book.halt_grade(grade, "test-halt")
                            model.halted[grade] = True

                    elif action == "expire_deadline":
                        oid = data.draw(st.sampled_from(expirable))
                        new_dl = env.expire_order_deadline(oid, now=clock[0])
                        model.orders[oid].deadline_us = _model_deadline_us(new_dl)
                        model.orders[oid].expired_clock = True

                    elif action == "run_round":
                        grade = data.draw(st.sampled_from(ready_grades if ready_grades else grades))
                        idx = data.draw(st.sampled_from([100_000_000, 133_000_000, 200_000_000, None]))
                        res = book.run_round(grade, index_level=idx)
                        stored_round = book.get_round(res.round.clear_id) if res.round is not None else None
                        db_grade = book.get_grade(grade)
                        assert db_grade is not None
                        exp_count, created_count, rel_count = model.run_round(grade, idx, res, stored_round, db_grade)
                        coverage["deadline_expiries"] += exp_count
                        coverage["grants_created"] += created_count
                        coverage["releases"] += rel_count

                    elif action == "claim_grants":
                        gw = data.draw(st.sampled_from(["gw-1", "gw-2"]))
                        lim = data.draw(st.integers(1, 3))
                        claim_grade = data.draw(st.sampled_from([None, "G1", "G2"]))
                        claimed = book.claim_grants(gw, limit=lim, lease_seconds=300, grade=claim_grade)
                        n_claimed = model.claim_grants(gw, lim, claimed, grade=claim_grade)
                        coverage["grants_claimed"] += n_claimed
                        if claim_grade is not None and n_claimed > 0:
                            coverage["filtered_claims"] += 1

                    elif action == "renew_lease":
                        gid = data.draw(st.sampled_from(claimed_grants))
                        renew_gw = model.grants[gid].claimed_by
                        assert renew_gw is not None
                        book.renew_lease(gid, renew_gw, lease_seconds=600)
                        model.grants[gid].lease_expired = False

                    elif action == "settle_grant":
                        gid = data.draw(st.sampled_from(claimed_grants))
                        mg = model.grants[gid]
                        assert mg.claimed_by is not None
                        if mg.quantity > 1:
                            mode = data.draw(st.sampled_from(["partial", "full", "full", "partial", "zero"]))
                        else:
                            mode = data.draw(st.sampled_from(["full", "full", "full", "zero"]))
                        if mode == "zero":
                            delivered = 0
                            inp = out = cached = 0
                        else:
                            delivered = (
                                mg.quantity
                                if mode == "full"
                                else data.draw(st.integers(1, mg.quantity - 1))
                            )
                            if data.draw(st.sampled_from([False, True, False, False])):
                                # Positive delivery whose token cost rounds to zero microdollars.
                                inp = 0
                                out = 0
                                cached = data.draw(st.integers(0, 5))
                            else:
                                inp = data.draw(st.integers(10_000, 50_000 * delivered))
                                out = data.draw(st.integers(1_000, 5_000 * delivered))
                                cached = data.draw(st.integers(0, 10_000 * delivered))
                        fee_bps = data.draw(st.sampled_from([0, 500, 1234, 10_000]))
                        book.settle_grant(
                            gid,
                            mg.claimed_by,
                            delivered_quantity=delivered,
                            input_tokens=inp,
                            output_tokens=out,
                            cached_tokens=cached,
                            fee_bps=fee_bps,
                        )
                        charge_written, release_written = model.settle_grant(
                            gid, delivered, inp, out, cached, fee_bps
                        )
                        if delivered == mg.quantity:
                            coverage["settlements_full"] += 1
                        elif delivered > 0:
                            coverage["settlements_partial"] += 1
                        if delivered > 0 and not charge_written:
                            coverage["settlements_positive_zero_charge"] += 1
                        if charge_written:
                            coverage["charge_instructions"] += 1
                        if release_written:
                            coverage["releases"] += 1

                    elif action == "replay_settle":
                        gid = data.draw(st.sampled_from(settled_grants))
                        mg = model.grants[gid]
                        assert mg.claimed_by is not None and mg.settled_args is not None
                        deliv, inp, out, cached, fee_bps = mg.settled_args
                        book.settle_grant(
                            gid,
                            mg.claimed_by,
                            delivered_quantity=deliv,
                            input_tokens=inp,
                            output_tokens=out,
                            cached_tokens=cached,
                            fee_bps=fee_bps,
                        )

                    elif action == "expire_lease_and_lapse":
                        gid = data.draw(st.sampled_from(claimed_grants))
                        mg = model.grants[gid]
                        env.expire_grant_lease(gid, now=clock[0])
                        mg.lease_expired = True
                        lapse_lim = data.draw(st.sampled_from([1, 2, 10]))
                        lapse_grade = data.draw(st.sampled_from([None, mg.grade, "G1", "G2"]))
                        lapsed = book.lapse_grants(offered_max_age_seconds=3600, grade=lapse_grade, limit=lapse_lim)
                        by_lease, by_age, rel_count = model.lapse_grants(
                            lapsed,
                            offered_max_age_seconds=3600,
                            now=clock[0],
                            limit=lapse_lim,
                            grade=lapse_grade,
                        )
                        coverage["lapses_lease"] += by_lease
                        coverage["lapses_offered_age"] += by_age
                        if lapse_grade is not None and (by_lease + by_age) > 0:
                            coverage["filtered_lapses"] += 1
                        coverage["releases"] += rel_count

                    elif action == "age_and_lapse":
                        gid = data.draw(st.sampled_from(offered_grants))
                        mg = model.grants[gid]
                        new_created = env.age_offered_grant(gid, age_seconds=120, now=clock[0])
                        mg.created_at = new_created.astimezone(UTC)
                        lapse_lim = data.draw(st.sampled_from([1, 2, 10]))
                        lapse_grade = data.draw(st.sampled_from([None, mg.grade, "G1", "G2"]))
                        lapsed = book.lapse_grants(offered_max_age_seconds=60, grade=lapse_grade, limit=lapse_lim)
                        by_lease, by_age, rel_count = model.lapse_grants(
                            lapsed,
                            offered_max_age_seconds=60,
                            now=clock[0],
                            limit=lapse_lim,
                            grade=lapse_grade,
                        )
                        coverage["lapses_lease"] += by_lease
                        coverage["lapses_offered_age"] += by_age
                        if lapse_grade is not None and (by_lease + by_age) > 0:
                            coverage["filtered_lapses"] += 1
                        coverage["releases"] += rel_count

                    elif action == "apply_outbox":
                        oid, idx = data.draw(st.sampled_from(applicable_outbox))
                        db_rows = book.list_order_outbox(oid)
                        book.mark_ledger_instruction_applied(db_rows[idx].outbox_id)
                        model.mark_outbox_applied(oid, idx)

                    model.assert_matches_db(book)
                    env.assert_invariants()
        finally:
            _destroy_env(env)

    _run_sequence()

    # Coverage floor over the whole seeded run: a model test that stops trading must FAIL.
    floors = {
        "grants_created": 60,
        "grants_claimed": 40,
        "filtered_claims": 10,
        "settlements_full": 10,
        "settlements_partial": 10,
        "settlements_positive_zero_charge": 5,
        "lapses_lease": 5,
        "lapses_offered_age": 10,
        "filtered_lapses": 5,
        "cancels_with_granted": 12,
        "deadline_expiries": 12,
        "charge_instructions": 20,
        "releases": 20,
    }
    shortfalls = {k: (coverage[k], floor) for k, floor in floors.items() if coverage[k] < floor}
    assert not shortfalls, f"model test coverage below floor: shortfalls={shortfalls}, counts={coverage}"


# --- (d) Concurrency tests (two real connections, lock timeouts) ---

_BLOCK_POLL_SLEEP_SECONDS = 0.005


def _wait_until_blocked_by(
    observer: psycopg.Connection[Any],
    blocker_pid: int,
    *,
    worker: threading.Thread | tuple[threading.Thread, ...] | None = None,
    timeout_seconds: float = HANG,
) -> int:
    """Wait until PostgreSQL reports another backend blocked on ``blocker_pid`` and return its pid.

    When ``worker`` is supplied, fail immediately if any worker thread exits
    before a backend becomes blocked instead of waiting out the timeout.
    """
    threads: tuple[threading.Thread, ...] = (
        () if worker is None else ((worker,) if isinstance(worker, threading.Thread) else worker)
    )
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        row = observer.execute(
            "SELECT pid FROM pg_stat_activity WHERE %s = ANY(pg_blocking_pids(pid))",
            [blocker_pid],
        ).fetchone()
        if row is not None:
            return int(row[0])
        for th in threads:
            if not th.is_alive():
                raise AssertionError(
                    f"worker thread {th.name!r} exited before blocking on pid {blocker_pid}"
                )
        time.sleep(_BLOCK_POLL_SLEEP_SECONDS)
    raise AssertionError(f"no backend became blocked on pid {blocker_pid} within {timeout_seconds}s")


def test_wait_until_blocked_by_fails_fast_on_dead_worker_and_sleeps_between_polls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_wait_until_blocked_by checks worker liveness on each poll and sleeps ~5 ms between polls."""

    class _FakeCursor:
        def __init__(self, row: tuple[int] | None) -> None:
            self._row = row

        def fetchone(self) -> tuple[int] | None:
            return self._row

    class _FakeObserver:
        def __init__(self, rows: list[tuple[int] | None]) -> None:
            self._rows = list(rows)
            self.calls = 0

        def execute(self, _sql: str, _params: list[int]) -> _FakeCursor:
            self.calls += 1
            row = self._rows.pop(0) if self._rows else None
            return _FakeCursor(row)

    dead = threading.Thread(target=lambda: None, name="dead-worker")
    dead.start()
    dead.join(timeout=HANG)
    assert not dead.is_alive()

    sleeps: list[float] = []
    with monkeypatch.context() as mp:
        mp.setattr(time, "sleep", sleeps.append)
        obs_dead = _FakeObserver([None])
        with pytest.raises(AssertionError, match="exited before blocking"):
            _wait_until_blocked_by(obs_dead, 1234, worker=dead, timeout_seconds=30.0)  # type: ignore[arg-type]
        assert obs_dead.calls == 1
        assert sleeps == []

        release = threading.Event()
        alive = threading.Thread(target=release.wait, name="alive-worker")
        alive.start()
        try:
            obs_alive = _FakeObserver([None, None, (4242,)])
            pid = _wait_until_blocked_by(obs_alive, 1234, worker=alive, timeout_seconds=30.0)  # type: ignore[arg-type]
            assert pid == 4242
            assert obs_alive.calls == 3
            assert sleeps == [_BLOCK_POLL_SLEEP_SECONDS, _BLOCK_POLL_SLEEP_SECONDS]
        finally:
            release.set()
            alive.join(timeout=HANG)


def test_concurrent_rounds_clear_once_and_do_not_block_new_orders_or_offers(env: BookEnv) -> None:
    book = env.book
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-1",
        grade="pro",
        owner="seller",
        provider="p1",
        model="m1",
        limit_price=30,
        max_concurrency=5,
    )
    book.resume_offer("off-1")
    book.place_order(
        order_id="ord-1",
        grade="pro",
        owner="buyer",
        batch_id="b-1",
        limit_price=50,
        quantity=5,
        hold_microdollars=1_000,
        lifetime_seconds=3600,
    )
    book.record_hold_result("ord-1", refused=False)

    # Hold a row lock on ord-1 so Round 1 acquires the grade lock FOR NO KEY UPDATE NOWAIT
    # and then deterministically pauses inside run_round while holding the grade lock.
    pool2 = env.make_pool(max_size=2, lock_timeout_ms=30_000)
    book2 = AuctionBook(pool2)
    round1_result: list[RoundResult] = []
    round1_error: list[BaseException] = []

    try:
        with env.open_raw_connection(autocommit=False, lock_timeout_ms=30_000) as blocker:
            blocker_pid_row = blocker.execute("SELECT pg_backend_pid()").fetchone()
            assert blocker_pid_row is not None
            blocker_pid = int(blocker_pid_row[0])
            blocker.execute("SELECT 1 FROM auction_orders WHERE order_id = 'ord-1' FOR NO KEY UPDATE")

            def _run_first() -> None:
                try:
                    round1_result.append(book.run_round("pro"))
                except BaseException as exc:
                    round1_error.append(exc)

            t1 = threading.Thread(target=_run_first)
            t1.start()

            try:
                with env.open_raw_connection(autocommit=True) as observer:
                    _wait_until_blocked_by(observer, blocker_pid, worker=t1)

                # While Thread 1 genuinely holds the grade lock:
                # 1. A second concurrent matcher for the same grade is refused immediately.
                with pytest.raises(ConflictError, match="is busy"):
                    book2.run_round("pro")

                # 2. A new order is NOT blocked.
                new_order = book2.place_order(
                    order_id="ord-concurrent",
                    grade="pro",
                    owner="buyer-2",
                    batch_id="b-concurrent",
                    limit_price=45,
                    quantity=2,
                    hold_microdollars=500,
                    lifetime_seconds=3600,
                )
                assert new_order.state == OrderState(OrderStatus.PENDING_NEW, 2, 2, 0, 0)

                # 3. A new offer is NOT blocked.
                new_offer = book2.place_offer(
                    offer_id="off-concurrent",
                    grade="pro",
                    owner="seller-2",
                    provider="p2",
                    model="m2",
                    limit_price=35,
                    max_concurrency=3,
                )
                assert new_offer.status is OfferStatus.PAUSED
            finally:
                blocker.rollback()
                t1.join(timeout=HANG)
                assert not t1.is_alive()
    finally:
        pool2.close()

    assert not round1_error
    assert len(round1_result) == 1
    assert round1_result[0].round is not None
    assert (round1_result[0].round.price, round1_result[0].round.volume) == (30, 5)
    with env.pool.connection() as conn:
        assert conn.execute("SELECT count(*) FROM auction_clears WHERE grade = 'pro'").fetchone() == (1,)

    env.assert_invariants()


def test_two_gateways_claiming_concurrently_get_disjoint_grants(env: BookEnv) -> None:
    book = env.book
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-1",
        grade="pro",
        owner="seller",
        provider="p1",
        model="m1",
        limit_price=30,
        max_concurrency=20,
    )
    book.resume_offer("off-1")
    for i in range(6):
        book.place_order(
            order_id=f"ord-{i}",
            grade="pro",
            owner="buyer",
            batch_id=f"b-{i}",
            limit_price=50,
            quantity=1,
            hold_microdollars=100,
            lifetime_seconds=3600,
        )
        book.record_hold_result(f"ord-{i}", refused=False)

    r = book.run_round("pro")
    assert len(r.grants) == 6
    first_grant_id = r.grants[0].grant_id
    second_grant_id = r.grants[1].grant_id

    # Deterministic SKIP LOCKED test: conn1 locks first grant; conn2 skips it without blocking and claims second.
    pool2 = env.make_pool(max_size=2, lock_timeout_ms=30_000)
    book2 = AuctionBook(pool2)
    try:
        with env.open_raw_connection(autocommit=False, lock_timeout_ms=30_000) as holder:
            holder.execute("SELECT 1 FROM auction_grants WHERE grant_id = %s FOR UPDATE", [first_grant_id])
            claimed_by_gw2 = book2.claim_grants("gw-2", limit=1, lease_seconds=300)
            assert [g.grant_id for g in claimed_by_gw2] == [second_grant_id]
            holder.rollback()

        # Real two-connection race for the remaining 5 grants.
        barrier = threading.Barrier(2)
        got: dict[str, list[str]] = {"gw-a": [], "gw-b": []}
        errs: list[BaseException] = []

        def _claim_all(gw: str, b: AuctionBook) -> None:
            try:
                barrier.wait(timeout=HANG)
                while True:
                    batch = b.claim_grants(gw, limit=1, lease_seconds=300)
                    if not batch:
                        break
                    got[gw].extend(g.grant_id for g in batch)
            except BaseException as exc:
                errs.append(exc)

        ta = threading.Thread(target=_claim_all, args=("gw-a", book))
        tb = threading.Thread(target=_claim_all, args=("gw-b", book2))
        ta.start()
        tb.start()
        ta.join(timeout=HANG)
        tb.join(timeout=HANG)
        assert not ta.is_alive() and not tb.is_alive()
        assert not errs
    finally:
        pool2.close()

    set_a, set_b = set(got["gw-a"]), set(got["gw-b"])
    assert set_a.isdisjoint(set_b)
    assert second_grant_id not in set_a and second_grant_id not in set_b
    assert set_a | set_b | {second_grant_id} == {g.grant_id for g in r.grants}

    env.assert_invariants()


def test_settle_and_renew_by_wrong_gateway_are_refused(env: BookEnv) -> None:
    book = env.book
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-1",
        grade="pro",
        owner="seller",
        provider="p1",
        model="m1",
        limit_price=100_000_000,
        max_concurrency=5,
    )
    book.resume_offer("off-1")
    book.place_order(
        order_id="ord-1",
        grade="pro",
        owner="buyer",
        batch_id="b-1",
        limit_price=100_000_000,
        quantity=2,
        hold_microdollars=1_000_000,
        lifetime_seconds=3600,
    )
    book.record_hold_result("ord-1", refused=False)
    book.run_round("pro")

    pool2 = env.make_pool(max_size=2, lock_timeout_ms=30_000)
    book2 = AuctionBook(pool2)
    try:
        grant = book.claim_grants("gw-1", limit=1, lease_seconds=300)[0]

        with pytest.raises(ConflictError, match="another gateway"):
            book2.settle_grant(
                grant.grant_id, "gw-2", delivered_quantity=2, input_tokens=1_000, output_tokens=0, fee_bps=500
            )
        with pytest.raises(ConflictError, match="another gateway"):
            book2.renew_lease(grant.grant_id, "gw-2", lease_seconds=600)

        # Grant is untouched and gw-1 can still settle it.
        still = book.get_grant(grant.grant_id)
        assert still is not None and still.status is GrantStatus.CLAIMED and still.claimed_by == "gw-1"
        settled = book.settle_grant(
            grant.grant_id, "gw-1", delivered_quantity=2, input_tokens=1_000, output_tokens=0, fee_bps=500
        )
        assert settled.status is GrantStatus.SETTLED
    finally:
        pool2.close()

    env.assert_invariants()


def test_concurrent_settlements_of_same_order_serialize_and_sum_totals(env: BookEnv) -> None:
    """Two concurrent settlements of two grants of one order must serialize on the
    order row lock so charged_microdollars and quantities add up without lost updates."""
    book = env.book
    book.add_grade("pro")
    for idx in (1, 2):
        book.place_offer(
            offer_id=f"off-{idx}",
            grade="pro",
            owner=f"seller-{idx}",
            provider=f"p-{idx}",
            model=f"m-{idx}",
            limit_price=100_000_000,
            max_concurrency=2,
        )
        book.resume_offer(f"off-{idx}")

    hold = 10_000_000
    book.place_order(
        order_id="ord-1",
        grade="pro",
        owner="buyer",
        batch_id="b-1",
        limit_price=100_000_000,
        quantity=4,
        hold_microdollars=hold,
        lifetime_seconds=3600,
    )
    book.record_hold_result("ord-1", refused=False)
    r = book.run_round("pro")
    assert len(r.grants) == 2
    claimed = book.claim_grants("gw-1", limit=2, lease_seconds=300)
    by_offer = {g.offer_id: g for g in claimed}
    g1, g2 = by_offer["off-1"], by_offer["off-2"]

    c1 = usage_cost_microdollars(100_000_000, input_tokens=10_000, output_tokens=0)
    c2 = usage_cost_microdollars(100_000_000, input_tokens=25_000, output_tokens=0)
    assert c1 > 0 and c2 > 0 and c1 != c2

    pool2 = env.make_pool(max_size=2, lock_timeout_ms=30_000)
    book2 = AuctionBook(pool2)
    errs: list[BaseException] = []
    try:
        # Hold a row lock on off-1 so Thread 1 (settling g1) executes _lock_order('ord-1')
        # and then deterministically pauses on _lock_offer('off-1') before updating ord-1.
        with env.open_raw_connection(autocommit=False, lock_timeout_ms=30_000) as blocker:
            blocker_pid_row = blocker.execute("SELECT pg_backend_pid()").fetchone()
            assert blocker_pid_row is not None
            blocker_pid = int(blocker_pid_row[0])
            blocker.execute("SELECT 1 FROM auction_offers WHERE offer_id = 'off-1' FOR NO KEY UPDATE")

            def _settle_1() -> None:
                try:
                    book.settle_grant(
                        g1.grant_id, "gw-1", delivered_quantity=2, input_tokens=10_000, output_tokens=0, fee_bps=500
                    )
                except BaseException as exc:
                    errs.append(exc)

            def _settle_2() -> None:
                try:
                    book2.settle_grant(
                        g2.grant_id, "gw-1", delivered_quantity=2, input_tokens=25_000, output_tokens=0, fee_bps=500
                    )
                except BaseException as exc:
                    errs.append(exc)

            t1 = threading.Thread(target=_settle_1)
            t2 = threading.Thread(target=_settle_2)
            t1.start()
            try:
                with env.open_raw_connection(autocommit=True) as observer:
                    t1_pid = _wait_until_blocked_by(observer, blocker_pid, worker=t1)

                    # Start Thread 2 (settling g2 on off-2, NOT off-1). Wait until either
                    # Thread 2 blocks on Thread 1's lock on ord-1 (expected with FOR NO KEY UPDATE)
                    # OR Thread 2 runs straight past its read and finishes (if the lock is missing).
                    t2.start()
                    wait_deadline = time.monotonic() + HANG
                    while time.monotonic() < wait_deadline:
                        if not t2.is_alive():
                            break
                        if not t1.is_alive():
                            raise AssertionError("Thread 1 exited before Thread 2 blocked on it")
                        blocked = observer.execute(
                            "SELECT pid FROM pg_stat_activity WHERE %s = ANY(pg_blocking_pids(pid))",
                            [t1_pid],
                        ).fetchone()
                        if blocked is not None:
                            break
                        time.sleep(_BLOCK_POLL_SLEEP_SECONDS)
                    else:
                        raise AssertionError("Thread 2 neither blocked on Thread 1 nor completed")
            finally:
                blocker.rollback()
                t1.join(timeout=HANG)
                t2.join(timeout=HANG)
                assert not t1.is_alive() and not t2.is_alive()
    finally:
        pool2.close()

    assert not errs
    final = book.get_order("ord-1")
    assert final is not None
    assert final.state == OrderState(OrderStatus.FILLED, 4, 0, 0, 4)
    assert final.state.is_final
    assert final.charged_microdollars == c1 + c2

    outbox = book.list_order_outbox("ord-1")
    assert [row.kind for row in outbox] == [OutboxKind.HOLD, OutboxKind.CHARGE, OutboxKind.CHARGE, OutboxKind.RELEASE]
    assert outbox[-1].amount_microdollars == hold - (c1 + c2)

    env.assert_invariants()


def test_cancel_racing_settlement_of_same_order(env: BookEnv) -> None:
    """Both interleavings of cancel_order racing settle_grant on one order preserve
    quantities, charges, and exactly one release instruction."""
    book = env.book
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-1",
        grade="pro",
        owner="seller",
        provider="p1",
        model="m1",
        limit_price=100_000_000,
        max_concurrency=2,
    )
    book.resume_offer("off-1")

    pool2 = env.make_pool(max_size=2, lock_timeout_ms=30_000)
    book2 = AuctionBook(pool2)
    try:
        # Interleaving 1: settle holds ord-1 while cancel waits on ord-1.
        book.place_order(
            order_id="ord-1",
            grade="pro",
            owner="buyer",
            batch_id="b-1",
            limit_price=100_000_000,
            quantity=5,
            hold_microdollars=1_000_000,
            lifetime_seconds=3600,
        )
        book.record_hold_result("ord-1", refused=False)
        book.run_round("pro")
        g1 = book.claim_grants("gw-1", limit=1, lease_seconds=300)[0]
        c1 = usage_cost_microdollars(100_000_000, input_tokens=10_000, output_tokens=0)

        errs1: list[BaseException] = []
        with env.open_raw_connection(autocommit=False, lock_timeout_ms=30_000) as blocker:
            blocker_pid = int(blocker.execute("SELECT pg_backend_pid()").fetchone()[0])  # type: ignore[index]
            blocker.execute("SELECT 1 FROM auction_offers WHERE offer_id = 'off-1' FOR NO KEY UPDATE")

            def _settle_first() -> None:
                try:
                    book.settle_grant(
                        g1.grant_id, "gw-1", delivered_quantity=1, input_tokens=10_000, output_tokens=0, fee_bps=500
                    )
                except BaseException as exc:
                    errs1.append(exc)

            def _cancel_second() -> None:
                try:
                    book2.cancel_order("ord-1")
                except BaseException as exc:
                    errs1.append(exc)

            t_settle = threading.Thread(target=_settle_first)
            t_cancel = threading.Thread(target=_cancel_second)
            t_settle.start()
            try:
                with env.open_raw_connection(autocommit=True) as observer:
                    t_settle_pid = _wait_until_blocked_by(observer, blocker_pid, worker=t_settle)
                    t_cancel.start()
                    _wait_until_blocked_by(observer, t_settle_pid, worker=(t_settle, t_cancel))
            finally:
                blocker.rollback()
                t_settle.join(timeout=HANG)
                t_cancel.join(timeout=HANG)
                assert not t_settle.is_alive() and not t_cancel.is_alive()

        assert not errs1
        o1 = book.get_order("ord-1")
        assert o1 is not None and o1.state == OrderState(OrderStatus.CANCELED, 5, 0, 0, 1)
        assert o1.charged_microdollars == c1
        out1 = book.list_order_outbox("ord-1")
        assert [row.kind for row in out1] == [OutboxKind.HOLD, OutboxKind.CHARGE, OutboxKind.RELEASE]
        assert out1[2].amount_microdollars == 1_000_000 - c1

        # Interleaving 2: cancel commits while settle is blocked on g2's lock, so settle
        # sees CANCELED, closes the undelivered unit instead of reopening, and writes release.
        book.place_order(
            order_id="ord-2",
            grade="pro",
            owner="buyer",
            batch_id="b-2",
            limit_price=100_000_000,
            quantity=5,
            hold_microdollars=1_000_000,
            lifetime_seconds=3600,
        )
        book.record_hold_result("ord-2", refused=False)
        book.run_round("pro")
        g2 = book.claim_grants("gw-1", limit=1, lease_seconds=300)[0]
        c2 = usage_cost_microdollars(100_000_000, input_tokens=20_000, output_tokens=0)

        errs2: list[BaseException] = []
        with env.open_raw_connection(autocommit=False, lock_timeout_ms=30_000) as blocker:
            blocker_pid = int(blocker.execute("SELECT pg_backend_pid()").fetchone()[0])  # type: ignore[index]
            blocker.execute("SELECT 1 FROM auction_grants WHERE grant_id = %s FOR UPDATE", [g2.grant_id])

            def _settle_after_cancel() -> None:
                try:
                    book.settle_grant(
                        g2.grant_id, "gw-1", delivered_quantity=1, input_tokens=20_000, output_tokens=0, fee_bps=500
                    )
                except BaseException as exc:
                    errs2.append(exc)

            t_settle2 = threading.Thread(target=_settle_after_cancel)
            t_settle2.start()
            try:
                with env.open_raw_connection(autocommit=True) as observer:
                    _wait_until_blocked_by(observer, blocker_pid, worker=t_settle2)
                canceled = book2.cancel_order("ord-2")
                assert canceled.state == OrderState(OrderStatus.CANCELED, 5, 0, 2, 0)
            finally:
                blocker.rollback()
                t_settle2.join(timeout=HANG)
                assert not t_settle2.is_alive()

        assert not errs2
        o2 = book.get_order("ord-2")
        assert o2 is not None and o2.state == OrderState(OrderStatus.CANCELED, 5, 0, 0, 1)
        assert o2.charged_microdollars == c2
        out2 = book.list_order_outbox("ord-2")
        assert [row.kind for row in out2] == [OutboxKind.HOLD, OutboxKind.CHARGE, OutboxKind.RELEASE]
        assert out2[2].amount_microdollars == 1_000_000 - c2
    finally:
        pool2.close()

    env.assert_invariants()


def test_lapse_racing_settlement_of_same_grant_exactly_one_wins(env: BookEnv) -> None:
    """In both lock orderings between lapse_grants and settle_grant on one grant,
    exactly one wins and capacity and order quantities stay consistent."""
    book = env.book
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-1",
        grade="pro",
        owner="seller",
        provider="p1",
        model="m1",
        limit_price=100_000_000,
        max_concurrency=4,
    )
    book.resume_offer("off-1")
    for oid in ("ord-1", "ord-2"):
        book.place_order(
            order_id=oid,
            grade="pro",
            owner="buyer",
            batch_id=f"b-{oid}",
            limit_price=100_000_000,
            quantity=2,
            hold_microdollars=1_000_000,
            lifetime_seconds=3600,
        )
        book.record_hold_result(oid, refused=False)

    book.run_round("pro")
    claimed = book.claim_grants("gw-1", limit=2, lease_seconds=300)
    by_order = {g.order_id: g for g in claimed}
    g1, g2 = by_order["ord-1"], by_order["ord-2"]
    env.expire_grant_lease(g1.grant_id)

    pool2 = env.make_pool(max_size=2, lock_timeout_ms=30_000)
    book2 = AuctionBook(pool2)
    try:
        # Direction 1: settle holds g1's lock -> lapse skips g1 via SKIP LOCKED -> settle wins.
        errs1: list[BaseException] = []
        with env.open_raw_connection(autocommit=False, lock_timeout_ms=30_000) as blocker:
            blocker_pid = int(blocker.execute("SELECT pg_backend_pid()").fetchone()[0])  # type: ignore[index]
            blocker.execute("SELECT 1 FROM auction_offers WHERE offer_id = 'off-1' FOR NO KEY UPDATE")

            def _settle_g1() -> None:
                try:
                    book.settle_grant(
                        g1.grant_id, "gw-1", delivered_quantity=2, input_tokens=10_000, output_tokens=0, fee_bps=500
                    )
                except BaseException as exc:
                    errs1.append(exc)

            t1 = threading.Thread(target=_settle_g1)
            t1.start()
            try:
                with env.open_raw_connection(autocommit=True) as observer:
                    _wait_until_blocked_by(observer, blocker_pid, worker=t1)
                # g1 is locked by settle and g2's lease is not expired, so lapse skips g1 and returns empty.
                assert book2.lapse_grants(offered_max_age_seconds=3600) == LapseResult(grants=(), has_more=False)
            finally:
                blocker.rollback()
                t1.join(timeout=HANG)
                assert not t1.is_alive()

        assert not errs1
        g1_after = book.get_grant(g1.grant_id)
        assert g1_after is not None and g1_after.status is GrantStatus.SETTLED
        o1_after = book.get_order("ord-1")
        assert o1_after is not None and o1_after.state == OrderState(OrderStatus.FILLED, 2, 0, 0, 2)

        # Direction 2: lapse holds g2's lock (blocked on ord-2) -> settle waits on g2 -> lapse wins, settle raises ConflictError.
        env.expire_grant_lease(g2.grant_id)
        lapse_res: list[LapseResult] = []
        lapse_errs: list[BaseException] = []
        settle_errs: list[BaseException] = []
        with env.open_raw_connection(autocommit=False, lock_timeout_ms=30_000) as blocker:
            blocker_pid = int(blocker.execute("SELECT pg_backend_pid()").fetchone()[0])  # type: ignore[index]
            blocker.execute("SELECT 1 FROM auction_orders WHERE order_id = 'ord-2' FOR NO KEY UPDATE")

            def _lapse_g2() -> None:
                try:
                    lapse_res.append(book.lapse_grants(offered_max_age_seconds=3600))
                except BaseException as exc:
                    lapse_errs.append(exc)

            def _settle_g2() -> None:
                try:
                    book2.settle_grant(
                        g2.grant_id, "gw-1", delivered_quantity=2, input_tokens=10_000, output_tokens=0, fee_bps=500
                    )
                except BaseException as exc:
                    settle_errs.append(exc)

            t_lapse = threading.Thread(target=_lapse_g2)
            t_settle = threading.Thread(target=_settle_g2)
            t_lapse.start()
            try:
                with env.open_raw_connection(autocommit=True) as observer:
                    t_lapse_pid = _wait_until_blocked_by(observer, blocker_pid, worker=t_lapse)
                    t_settle.start()
                    _wait_until_blocked_by(observer, t_lapse_pid, worker=(t_lapse, t_settle))
            finally:
                blocker.rollback()
                t_lapse.join(timeout=HANG)
                t_settle.join(timeout=HANG)
                assert not t_lapse.is_alive() and not t_settle.is_alive()

        assert not lapse_errs
        assert len(lapse_res) == 1 and [g.grant_id for g in lapse_res[0].grants] == [g2.grant_id]
        assert len(settle_errs) == 1 and isinstance(settle_errs[0], ConflictError)
        g2_after = book.get_grant(g2.grant_id)
        assert g2_after is not None and g2_after.status is GrantStatus.LAPSED
        o2_after = book.get_order("ord-2")
        assert o2_after is not None and o2_after.state == OrderState(OrderStatus.NEW, 2, 2, 0, 0)
    finally:
        pool2.close()

    env.assert_invariants()


def test_equal_price_and_equal_deadline_served_in_arrival_order(env: BookEnv) -> None:
    """Two bids tied on both price and deadline must be served in arrival sequence order,
    even when the earlier arrival's order_id sorts lexicographically after the later arrival."""
    book = env.book
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-1",
        grade="pro",
        owner="seller",
        provider="p1",
        model="m1",
        limit_price=30,
        max_concurrency=1,
    )
    book.resume_offer("off-1")

    first = book.place_order(
        order_id="ord-z-first",
        grade="pro",
        owner="buyer-1",
        batch_id="b-first",
        limit_price=50,
        quantity=1,
        hold_microdollars=100,
        lifetime_seconds=3600,
    )
    second = book.place_order(
        order_id="ord-a-second",
        grade="pro",
        owner="buyer-2",
        batch_id="b-second",
        limit_price=50,
        quantity=1,
        hold_microdollars=100,
        lifetime_seconds=3600,
    )
    assert first.sequence < second.sequence
    assert first.order_id > second.order_id  # ID tie-break would pick the wrong order.

    # No trigger prevents aligning deadline; CHECK (deadline > created_at AND <= 31 days) holds.
    with env.pool.connection() as conn, conn.transaction():
        conn.execute(
            "UPDATE auction_orders SET deadline = %s WHERE order_id = 'ord-a-second'",
            [first.deadline],
        )

    book.record_hold_result("ord-z-first", refused=False)
    book.record_hold_result("ord-a-second", refused=False)
    o_first = book.get_order("ord-z-first")
    o_second = book.get_order("ord-a-second")
    assert o_first is not None and o_second is not None
    assert o_first.deadline == o_second.deadline
    assert o_first.sequence < o_second.sequence

    r1 = book.run_round("pro")
    assert len(r1.grants) == 1
    assert r1.grants[0].order_id == "ord-z-first"

    # Free capacity and clear again: the second arrival now fills.
    g1 = book.claim_grants("gw-1", limit=1)[0]
    book.settle_grant(g1.grant_id, "gw-1", delivered_quantity=1, input_tokens=0, output_tokens=0, fee_bps=0)
    r2 = book.run_round("pro")
    assert len(r2.grants) == 1
    assert r2.grants[0].order_id == "ord-a-second"

    env.assert_invariants()


# --- (e) G6 lock and lock-order tests ----------------------------------------


def _run_blocked_race(
    env: BookEnv,
    *,
    blocker_setup: Callable[[psycopg.Connection[Any]], Any],
    thread_fn: Callable[[AuctionBook], Any],
    commit_blocker: bool = True,
) -> tuple[Any, list[Any], list[BaseException]]:
    """Run ``blocker_setup`` in an uncommitted transaction, start ``thread_fn``
    in another thread, wait until PG reports it blocked on the blocker, then
    commit or roll back the blocker and join the thread."""
    pool2 = env.make_pool(max_size=2, lock_timeout_ms=30_000)
    book2 = AuctionBook(pool2)
    results: list[Any] = []
    errors_list: list[BaseException] = []
    was_blocked = False
    try:
        with env.open_raw_connection(autocommit=False, lock_timeout_ms=30_000) as blocker:
            blocker_pid = int(blocker.execute("SELECT pg_backend_pid()").fetchone()[0])  # type: ignore[index]
            setup_val = blocker_setup(blocker)

            def _worker() -> None:
                try:
                    results.append(thread_fn(book2))
                except BaseException as exc:
                    errors_list.append(exc)

            t = threading.Thread(target=_worker)
            t.start()
            try:
                with env.open_raw_connection(autocommit=True) as observer:
                    deadline = time.monotonic() + HANG
                    while time.monotonic() < deadline:
                        if not t.is_alive():
                            break
                        row = observer.execute(
                            "SELECT pid FROM pg_stat_activity WHERE %s = ANY(pg_blocking_pids(pid))",
                            [blocker_pid],
                        ).fetchone()
                        if row is not None:
                            was_blocked = True
                            break
                        time.sleep(_BLOCK_POLL_SLEEP_SECONDS)
                    else:
                        raise AssertionError(
                            f"worker neither blocked on pid {blocker_pid} nor finished"
                        )
                if commit_blocker:
                    blocker.commit()
                else:
                    blocker.rollback()
            finally:
                if not blocker.closed and blocker.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
                    blocker.rollback()
                t.join(timeout=HANG)
                assert not t.is_alive()
    finally:
        pool2.close()
    assert was_blocked or errors_list, "worker finished without waiting on the held lock"
    return setup_val, results, errors_list


def _run_nonblocking_while_held(
    env: BookEnv,
    *,
    blocker_setup: Callable[[psycopg.Connection[Any]], Any],
    thread_fn: Callable[[AuctionBook], Any],
    commit_blocker: bool = False,
) -> tuple[Any, list[Any], list[BaseException]]:
    """Run ``blocker_setup`` in an uncommitted transaction, then run ``thread_fn``
    on a pool with NO lock_timeout; fail immediately if PG reports it waiting on
    the blocker or if it does not finish within 30s."""
    pool2 = env.make_pool(max_size=2)
    book2 = AuctionBook(pool2)
    results: list[Any] = []
    errors_list: list[BaseException] = []
    waited_on_blocker = False
    timed_out = False
    try:
        with env.open_raw_connection(autocommit=False, lock_timeout_ms=30_000) as blocker:
            blocker_pid = int(blocker.execute("SELECT pg_backend_pid()").fetchone()[0])  # type: ignore[index]
            setup_val = blocker_setup(blocker)

            def _worker() -> None:
                try:
                    results.append(thread_fn(book2))
                except BaseException as exc:
                    errors_list.append(exc)

            t = threading.Thread(target=_worker)
            t.start()
            try:
                with env.open_raw_connection(autocommit=True) as observer:
                    deadline = time.monotonic() + HANG
                    while time.monotonic() < deadline:
                        if not t.is_alive():
                            break
                        blocked = observer.execute(
                            "SELECT pid FROM pg_stat_activity WHERE %s = ANY(pg_blocking_pids(pid))",
                            [blocker_pid],
                        ).fetchone()
                        if blocked is not None:
                            waited_on_blocker = True
                            break
                        time.sleep(_BLOCK_POLL_SLEEP_SECONDS)
                    else:
                        timed_out = t.is_alive()
                if commit_blocker and not waited_on_blocker and not timed_out:
                    blocker.commit()
                else:
                    blocker.rollback()
            finally:
                if not blocker.closed and blocker.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
                    blocker.rollback()
                t.join(timeout=HANG)
                assert not t.is_alive()
    finally:
        pool2.close()
    assert not waited_on_blocker, "operation blocked on the held lock instead of using NOWAIT / SKIP LOCKED"
    assert not timed_out, "operation timed out instead of completing immediately"
    return setup_val, results, errors_list


def _assert_lock_order_does_not_deadlock(
    env: BookEnv,
    *,
    lock_first_sql: str,
    lock_second_sql: str,
    thread_fn: Callable[[AuctionBook], Any],
) -> None:
    """Blocker locks row A, waits until ``thread_fn`` is blocked on row A, then
    locks row B. If ``thread_fn`` had locked B before A, PG raises DeadlockDetected."""
    pool2 = env.make_pool(max_size=2, lock_timeout_ms=30_000)
    book2 = AuctionBook(pool2)
    errors_list: list[BaseException] = []
    try:
        with env.open_raw_connection(autocommit=False, lock_timeout_ms=30_000) as blocker:
            blocker_pid = int(blocker.execute("SELECT pg_backend_pid()").fetchone()[0])  # type: ignore[index]
            blocker.execute(lock_first_sql)  # type: ignore[arg-type]

            def _worker() -> None:
                try:
                    thread_fn(book2)
                except BaseException as exc:
                    errors_list.append(exc)

            t = threading.Thread(target=_worker)
            t.start()
            try:
                with env.open_raw_connection(autocommit=True) as observer:
                    _wait_until_blocked_by(observer, blocker_pid, worker=t, timeout_seconds=30.0)
                # Lock row B while still holding row A; deadlocks if worker already holds B.
                blocker.execute(lock_second_sql)  # type: ignore[arg-type]
                blocker.rollback()
            finally:
                if not blocker.closed and blocker.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
                    blocker.rollback()
                t.join(timeout=HANG)
                assert not t.is_alive()
    finally:
        pool2.close()
    assert not errors_list


def test_lock_offer_serializes_concurrent_settlements_of_same_offer(env: BookEnv) -> None:
    """G6 (line 496 _lock_offer): two settlements for different orders on the same
    offer serialize on the offer row lock so in_flight stays accurate."""
    book = env.book
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-1",
        grade="pro",
        owner="seller",
        provider="p1",
        model="m1",
        limit_price=100_000_000,
        max_concurrency=4,
    )
    book.resume_offer("off-1")
    for oid in ("ord-1", "ord-2"):
        book.place_order(
            order_id=oid,
            grade="pro",
            owner="buyer",
            batch_id=f"b-{oid}",
            limit_price=100_000_000,
            quantity=2,
            hold_microdollars=1_000_000,
            lifetime_seconds=3600,
        )
        book.record_hold_result(oid, refused=False)
    book.run_round("pro")
    g1, g2 = book.claim_grants("gw-1", limit=2, lease_seconds=300)
    assert g1.order_id != g2.order_id and g1.offer_id == g2.offer_id == "off-1"

    _, _, errs = _run_blocked_race(
        env,
        blocker_setup=lambda c: AuctionBook(_ExistingConnPool(c)).settle_grant(  # type: ignore[arg-type]
            g1.grant_id, "gw-1", delivered_quantity=2, input_tokens=1_000, output_tokens=0, fee_bps=500
        ),
        thread_fn=lambda b: b.settle_grant(
            g2.grant_id, "gw-1", delivered_quantity=2, input_tokens=2_000, output_tokens=0, fee_bps=500
        ),
    )
    assert not errs
    off = book.get_offer("off-1")
    assert off is not None and off.in_flight == 0
    env.assert_invariants()


def test_lock_halt_grade_serializes_and_keeps_first_reason(env: BookEnv) -> None:
    """G6 (line 631 halt_grade): two concurrent halts with different reasons
    serialize; the second sees the grade already halted and the first reason stands."""
    env.book.add_grade("pro")

    first, results, errs = _run_blocked_race(
        env,
        blocker_setup=lambda c: AuctionBook(_ExistingConnPool(c)).halt_grade("pro", "first-reason"),  # type: ignore[arg-type]
        thread_fn=lambda b: b.halt_grade("pro", "second-reason"),
    )
    assert not errs
    assert first == Grade("pro", True, "first-reason", None)
    assert results == [Grade("pro", True, "first-reason", None)]
    assert env.book.get_grade("pro") == Grade("pro", True, "first-reason", None)
    halt_events = [e for e in env.list_events() if e[0] == "grade_halted"]
    assert len(halt_events) == 1
    assert halt_events[0][6] == {"reason": "first-reason"}
    env.assert_invariants()


def test_lock_resume_grade_serializes_and_records_one_event(env: BookEnv) -> None:
    """G6 (line 659 resume_grade): two concurrent resumes serialize; the second
    sees the grade already unhalted and records no second event."""
    env.book.add_grade("pro")
    env.book.halt_grade("pro", "incident")

    first, results, errs = _run_blocked_race(
        env,
        blocker_setup=lambda c: AuctionBook(_ExistingConnPool(c)).resume_grade("pro"),  # type: ignore[arg-type]
        thread_fn=lambda b: b.resume_grade("pro"),
    )
    assert not errs
    assert first == Grade("pro", False, "", None)
    assert results == [Grade("pro", False, "", None)]
    assert env.book.get_grade("pro") == Grade("pro", False, "", None)
    resume_events = [e for e in env.list_events() if e[0] == "grade_resumed"]
    assert len(resume_events) == 1
    env.assert_invariants()


def test_lock_record_hold_result_order_lock_racing_cancel(env: BookEnv) -> None:
    """G6 (line ~1164 record_hold_result order lock): racing cancel_order leaves
    the order canceled with exactly one release, never reverted to new."""
    book = env.book
    book.add_grade("pro")
    book.place_order(
        order_id="ord-1",
        grade="pro",
        owner="buyer",
        batch_id="b-1",
        limit_price=50,
        quantity=3,
        hold_microdollars=500,
        lifetime_seconds=300,
    )

    _, results, errs = _run_blocked_race(
        env,
        blocker_setup=lambda c: AuctionBook(_ExistingConnPool(c)).cancel_order("ord-1"),  # type: ignore[arg-type]
        thread_fn=lambda b: b.record_hold_result("ord-1", refused=False),
    )
    assert not errs
    assert len(results) == 1 and results[0].state == OrderState(OrderStatus.CANCELED, 3, 0, 0, 0)
    ord_final = book.get_order("ord-1")
    assert ord_final is not None and ord_final.state == OrderState(OrderStatus.CANCELED, 3, 0, 0, 0)
    outbox = book.list_order_outbox("ord-1")
    assert [row.kind for row in outbox] == [OutboxKind.HOLD, OutboxKind.RELEASE]
    assert outbox[0].applied_at is not None and outbox[0].refused is False
    env.assert_invariants()


def test_lock_record_hold_result_hold_row_for_update(env: BookEnv) -> None:
    """G6 (line 1166 record_hold_result hold row FOR UPDATE): when another transaction
    updates the hold row without locking auction_orders, record_hold_result waits on
    the hold row and returns/conflicts cleanly instead of hitting the outbox trigger."""
    book = env.book
    book.add_grade("pro")
    for oid in ("ord-conflict", "ord-replay"):
        book.place_order(
            order_id=oid,
            grade="pro",
            owner="buyer",
            batch_id=f"b-{oid}",
            limit_price=50,
            quantity=2,
            hold_microdollars=500,
            lifetime_seconds=300,
        )
        # Cancel first so updating the hold row alone leaves DB invariants fully consistent.
        book.cancel_order(oid)

    # Opposite answer -> ConflictError (without FOR UPDATE, UPDATE hits RestrictViolation trigger).
    _, _, errs_conflict = _run_blocked_race(
        env,
        blocker_setup=lambda c: c.execute(
            "UPDATE auction_ledger_outbox SET applied_at = now(), refused = true "
            "WHERE order_id = 'ord-conflict' AND kind = 'hold'"
        ),
        thread_fn=lambda b: b.record_hold_result("ord-conflict", refused=False),
    )
    assert len(errs_conflict) == 1 and isinstance(errs_conflict[0], ConflictError)

    # Matching answer -> clean idempotent return (without FOR UPDATE, hits RestrictViolation).
    _, res_replay, errs_replay = _run_blocked_race(
        env,
        blocker_setup=lambda c: c.execute(
            "UPDATE auction_ledger_outbox SET applied_at = now(), refused = true "
            "WHERE order_id = 'ord-replay' AND kind = 'hold'"
        ),
        thread_fn=lambda b: b.record_hold_result("ord-replay", refused=True),
    )
    assert not errs_replay
    assert len(res_replay) == 1 and res_replay[0].state == OrderState(OrderStatus.CANCELED, 2, 0, 0, 0)
    env.assert_invariants()


def test_lock_run_round_nowait_fails_fast_without_waiting(env: BookEnv) -> None:
    """G6 (line 1318 NOWAIT): while another transaction holds the grade lock (e.g.
    halt_grade), run_round raises ConflictError at once without blocking."""
    env.book.add_grade("pro")

    _, results, errs = _run_nonblocking_while_held(
        env,
        blocker_setup=lambda c: AuctionBook(_ExistingConnPool(c)).halt_grade("pro", "maintenance"),  # type: ignore[arg-type]
        thread_fn=lambda b: b.run_round("pro"),
        commit_blocker=False,
    )
    assert not results
    assert len(errs) == 1 and isinstance(errs[0], ConflictError)
    assert "is busy" in str(errs[0])
    env.assert_invariants()


@pytest.mark.parametrize("halted", [True, False], ids=["halted_1351", "live_1367"])
def test_lock_run_round_orders_racing_cancel_writes_no_second_release(
    env: BookEnv, halted: bool
) -> None:
    """G6 (lines 1351 and 1367): a round racing cancel_order of an order past its
    deadline waits for the order lock and writes no second release."""
    book = env.book
    book.add_grade("pro")
    book.place_order(
        order_id="ord-1",
        grade="pro",
        owner="buyer",
        batch_id="b-1",
        limit_price=50,
        quantity=2,
        hold_microdollars=500,
        lifetime_seconds=300,
    )
    book.record_hold_result("ord-1", refused=False)
    env.expire_order_deadline("ord-1")
    if halted:
        book.halt_grade("pro", "incident")

    _, results, errs = _run_blocked_race(
        env,
        blocker_setup=lambda c: AuctionBook(_ExistingConnPool(c)).cancel_order("ord-1"),  # type: ignore[arg-type]
        thread_fn=lambda b: b.run_round("pro"),
    )
    assert not errs
    assert len(results) == 1
    assert results[0].expired_order_ids == ()
    assert results[0].halted is halted
    ord_after = book.get_order("ord-1")
    assert ord_after is not None and ord_after.state == OrderState(OrderStatus.CANCELED, 2, 0, 0, 0)
    assert [r.kind for r in book.list_order_outbox("ord-1")] == [OutboxKind.HOLD, OutboxKind.RELEASE]
    env.assert_invariants()


@pytest.mark.parametrize("halted", [True, False], ids=["halted_1351", "live_1367"])
def test_lock_order_run_round_orders(env: BookEnv, halted: bool) -> None:
    """G6 lock-order test (lines 1351 and 1367): orders inserted and deadlined in
    reverse order_id order are still locked in order_id ASC order without deadlock."""
    book = env.book
    book.add_grade("pro")
    # Insert and fund ord-b BEFORE ord-a so both physical heap order and
    # auction_orders_book(grade, deadline) index order visit ord-b before ord-a.
    for oid, lifetime in (("ord-b", 60), ("ord-a", 120)):
        book.place_order(
            order_id=oid,
            grade="pro",
            owner="buyer",
            batch_id=f"b-{oid}",
            limit_price=50,
            quantity=1,
            hold_microdollars=100,
            lifetime_seconds=lifetime,
        )
        book.record_hold_result(oid, refused=False)
    if halted:
        env.expire_order_deadline("ord-b", past_seconds=20)
        env.expire_order_deadline("ord-a", past_seconds=10)
        book.halt_grade("pro", "incident")

    _assert_lock_order_does_not_deadlock(
        env,
        lock_first_sql="SELECT 1 FROM auction_orders WHERE order_id = 'ord-a' FOR NO KEY UPDATE",
        lock_second_sql="SELECT 1 FROM auction_orders WHERE order_id = 'ord-b' FOR NO KEY UPDATE",
        thread_fn=lambda b: b.run_round("pro"),
    )
    env.assert_invariants()


def test_lock_run_round_live_offers_racing_pause_and_settle(env: BookEnv) -> None:
    """G6 (line 1442): run_round waits for concurrent pause_offer (paused offer gets
    no grant) and concurrent settle_grant (in_flight is never lost or over-allocated)."""
    book = env.book
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-1",
        grade="pro",
        owner="seller",
        provider="p1",
        model="m1",
        limit_price=30,
        max_concurrency=4,
    )
    book.resume_offer("off-1")
    book.place_order(
        order_id="ord-1",
        grade="pro",
        owner="buyer",
        batch_id="b-1",
        limit_price=50,
        quantity=2,
        hold_microdollars=1_000,
        lifetime_seconds=3600,
    )
    book.record_hold_result("ord-1", refused=False)

    # Race 1: run_round vs pause_offer -> paused offer receives no grant.
    _, r_pause, err_pause = _run_blocked_race(
        env,
        blocker_setup=lambda c: AuctionBook(_ExistingConnPool(c)).pause_offer("off-1"),  # type: ignore[arg-type]
        thread_fn=lambda b: b.run_round("pro"),
    )
    assert not err_pause
    assert len(r_pause) == 1 and r_pause[0].grants == ()
    assert book.get_offer("off-1").in_flight == 0  # type: ignore[union-attr]

    # Race 2: run_round vs settle_grant -> capacity freed by settle is seen, no lost update.
    book.resume_offer("off-1")
    r_seed = book.run_round("pro")
    g1 = book.claim_grants("gw-1", limit=1, lease_seconds=300)[0]
    assert g1.grant_id == r_seed.grants[0].grant_id
    book.place_order(
        order_id="ord-2",
        grade="pro",
        owner="buyer",
        batch_id="b-2",
        limit_price=50,
        quantity=4,
        hold_microdollars=1_000,
        lifetime_seconds=3600,
    )
    book.record_hold_result("ord-2", refused=False)

    _, r_settle, err_settle = _run_blocked_race(
        env,
        blocker_setup=lambda c: AuctionBook(_ExistingConnPool(c)).settle_grant(  # type: ignore[arg-type]
            g1.grant_id, "gw-1", delivered_quantity=2, input_tokens=0, output_tokens=0, fee_bps=0
        ),
        thread_fn=lambda b: b.run_round("pro"),
    )
    assert not err_settle
    assert len(r_settle) == 1 and r_settle[0].round is not None and r_settle[0].round.volume == 4
    off_after = book.get_offer("off-1")
    assert off_after is not None and off_after.in_flight == 4
    env.assert_invariants()


def test_lock_order_run_round_live_offers(env: BookEnv) -> None:
    """G6 lock-order test (line 1442): live offers inserted in reverse offer_id order
    are still locked in offer_id ASC order without deadlock."""
    book = env.book
    book.add_grade("pro")
    for fid, idx in (("off-b", 1), ("off-a", 2)):
        book.place_offer(
            offer_id=fid,
            grade="pro",
            owner=f"seller-{idx}",
            provider=f"p-{idx}",
            model=f"m-{idx}",
            limit_price=30,
            max_concurrency=2,
        )
        book.resume_offer(fid)

    _assert_lock_order_does_not_deadlock(
        env,
        lock_first_sql="SELECT 1 FROM auction_offers WHERE offer_id = 'off-a' FOR NO KEY UPDATE",
        lock_second_sql="SELECT 1 FROM auction_offers WHERE offer_id = 'off-b' FOR NO KEY UPDATE",
        thread_fn=lambda b: b.run_round("pro"),
    )
    env.assert_invariants()


def test_lock_claim_grants_grade_filtered_skip_locked_and_race(env: BookEnv) -> None:
    """G6 (line 1709): grade-filtered claim_grants skips locked grants without
    waiting and never returns the same grant to two racing gateways."""
    grants = _seed_grade_with_grants(env, "pro", 6)
    other_grant = _seed_grade_with_grants(env, "other", 1)[0]
    g1, g2 = grants[0], grants[1]

    # Deterministic SKIP LOCKED + lock check: blocker claims g1 uncommitted;
    # grade-filtered claim on second connection skips g1 immediately and claims g2.
    claimed_1, results_2, errs_2 = _run_nonblocking_while_held(
        env,
        blocker_setup=lambda c: AuctionBook(_ExistingConnPool(c)).claim_grants(  # type: ignore[arg-type]
            "gw-1", grade="pro", limit=1, lease_seconds=300
        ),
        thread_fn=lambda b: b.claim_grants("gw-2", grade="pro", limit=1, lease_seconds=300),
        commit_blocker=True,
    )
    assert not errs_2
    assert [g.grant_id for g in claimed_1] == [g1.grant_id]
    assert len(results_2) == 1 and [g.grant_id for g in results_2[0]] == [g2.grant_id]

    # Two racing gateways claim the remaining 4 grants on grade="pro" disjointly.
    pool2 = env.make_pool(max_size=2, lock_timeout_ms=30_000)
    book2 = AuctionBook(pool2)
    barrier = threading.Barrier(2)
    got: dict[str, list[str]] = {"gw-a": [], "gw-b": []}
    race_errs: list[BaseException] = []
    try:
        def _claim_all(gw: str, b: AuctionBook) -> None:
            try:
                barrier.wait(timeout=HANG)
                while True:
                    batch = b.claim_grants(gw, grade="pro", limit=1, lease_seconds=300)
                    if not batch:
                        break
                    got[gw].extend(g.grant_id for g in batch)
            except BaseException as exc:
                race_errs.append(exc)

        ta = threading.Thread(target=_claim_all, args=("gw-a", env.book))
        tb = threading.Thread(target=_claim_all, args=("gw-b", book2))
        ta.start()
        tb.start()
        ta.join(timeout=HANG)
        tb.join(timeout=HANG)
        assert not ta.is_alive() and not tb.is_alive()
    finally:
        pool2.close()

    assert not race_errs
    set_a, set_b = set(got["gw-a"]), set(got["gw-b"])
    assert set_a.isdisjoint(set_b)
    assert set_a | set_b == {g.grant_id for g in grants[2:]}
    assert env.book.get_grant(other_grant.grant_id).status is GrantStatus.OFFERED  # type: ignore[union-attr]
    env.assert_invariants()


def test_lock_renew_lease_racing_lapse_raises_conflict(env: BookEnv) -> None:
    """G6 (line 1769 renew_lease): racing lapse_grants on the same grant makes
    renew_lease wait and raise ConflictError, not the schema trigger's error."""
    g = _seed_grade_with_grants(env, "pro", 1)[0]
    env.book.claim_grants("gw-1", limit=1, lease_seconds=300)
    env.expire_grant_lease(g.grant_id)

    lapsed, results, errs = _run_blocked_race(
        env,
        blocker_setup=lambda c: AuctionBook(_ExistingConnPool(c)).lapse_grants(  # type: ignore[arg-type]
            offered_max_age_seconds=3600
        ),
        thread_fn=lambda b: b.renew_lease(g.grant_id, "gw-1", lease_seconds=600),
    )
    assert [x.grant_id for x in lapsed.grants] == [g.grant_id]
    assert not results
    assert len(errs) == 1 and isinstance(errs[0], ConflictError)
    assert env.book.get_grant(g.grant_id).status is GrantStatus.LAPSED  # type: ignore[union-attr]
    env.assert_invariants()


def test_lock_lapse_grants_grade_filtered_skip_locked_and_lock(env: BookEnv) -> None:
    """G6 (line 2079): grade-filtered lapse_grants skips a grant locked by another
    transaction without waiting and does not double-lapse or hit the final-grant trigger."""
    book = env.book
    book.add_grade("pro")
    # Put g1 and g2 on disjoint offers and orders so lapsing g2 never waits on g1's offer/order.
    for idx in (1, 2):
        book.place_offer(
            offer_id=f"off-{idx}",
            grade="pro",
            owner=f"seller-{idx}",
            provider=f"p-{idx}",
            model=f"m-{idx}",
            limit_price=100_000_000,
            max_concurrency=1,
        )
        book.resume_offer(f"off-{idx}")
        book.place_order(
            order_id=f"ord-{idx}",
            grade="pro",
            owner="buyer",
            batch_id=f"b-{idx}",
            limit_price=100_000_000,
            quantity=1,
            hold_microdollars=100_000,
            lifetime_seconds=3600,
        )
        book.record_hold_result(f"ord-{idx}", refused=False)
    r = book.run_round("pro")
    assert len(r.grants) == 2
    g1, g2 = r.grants[0], r.grants[1]
    assert g1.order_id != g2.order_id and g1.offer_id != g2.offer_id
    other_claimed, other_offered = _seed_other_grade_eligible_grants(env)

    # Claim g1 and expire its lease; age g2 as an offered grant.
    claimed_1 = book.claim_grants("gw-1", grade="pro", limit=1, lease_seconds=300)
    assert [g.grant_id for g in claimed_1] == [g1.grant_id]
    env.expire_grant_lease(g1.grant_id)
    env.age_offered_grant(g2.grant_id, age_seconds=120)

    # Blocker settles g1 uncommitted (locks g1, ord-1, off-1); grade-filtered lapse skips g1
    # immediately via SKIP LOCKED and lapses g2 without waiting.
    settled_1, results_2, errs_2 = _run_nonblocking_while_held(
        env,
        blocker_setup=lambda c: AuctionBook(_ExistingConnPool(c)).settle_grant(  # type: ignore[arg-type]
            g1.grant_id, "gw-1", delivered_quantity=1, input_tokens=0, output_tokens=0, fee_bps=0
        ),
        thread_fn=lambda b: b.lapse_grants(offered_max_age_seconds=60, grade="pro", limit=1),
        commit_blocker=True,
    )
    assert not errs_2
    assert settled_1.grant_id == g1.grant_id and settled_1.status is GrantStatus.SETTLED
    assert len(results_2) == 1 and [g.grant_id for g in results_2[0].grants] == [g2.grant_id]
    assert results_2[0].has_more is False
    assert env.book.get_grant(g1.grant_id).status is GrantStatus.SETTLED  # type: ignore[union-attr]
    assert env.book.get_grant(g2.grant_id).status is GrantStatus.LAPSED  # type: ignore[union-attr]
    assert env.book.get_grant(other_claimed.grant_id).status is GrantStatus.CLAIMED  # type: ignore[union-attr]
    assert env.book.get_grant(other_offered.grant_id).status is GrantStatus.OFFERED  # type: ignore[union-attr]
    env.assert_invariants()


def test_lock_lapse_grants_orders_racing_settle(env: BookEnv) -> None:
    """G6 (line 2105): lapse_grants racing settle_grant on another grant of the same
    order serializes on the order lock so granted_quantity and done_quantity stay exact."""
    book = env.book
    book.add_grade("pro")
    for idx in (1, 2):
        book.place_offer(
            offer_id=f"off-{idx}",
            grade="pro",
            owner=f"seller-{idx}",
            provider=f"p-{idx}",
            model=f"m-{idx}",
            limit_price=100_000_000,
            max_concurrency=2,
        )
        book.resume_offer(f"off-{idx}")
    book.place_order(
        order_id="ord-1",
        grade="pro",
        owner="buyer",
        batch_id="b-1",
        limit_price=100_000_000,
        quantity=4,
        hold_microdollars=1_000_000,
        lifetime_seconds=3600,
    )
    book.record_hold_result("ord-1", refused=False)
    book.run_round("pro")
    g1, g2 = book.claim_grants("gw-1", limit=2, lease_seconds=300)
    assert g1.order_id == g2.order_id == "ord-1" and g1.offer_id != g2.offer_id
    # Expire only g2 so lapse_grants locks g2 and then waits on ord-1 held by settle(g1).
    env.expire_grant_lease(g2.grant_id)

    _, lapse_res, errs = _run_blocked_race(
        env,
        blocker_setup=lambda c: AuctionBook(_ExistingConnPool(c)).settle_grant(  # type: ignore[arg-type]
            g1.grant_id, "gw-1", delivered_quantity=2, input_tokens=1_000, output_tokens=0, fee_bps=500
        ),
        thread_fn=lambda b: b.lapse_grants(offered_max_age_seconds=3600),
    )
    assert not errs
    assert len(lapse_res) == 1 and [g.grant_id for g in lapse_res[0].grants] == [g2.grant_id]
    ord_after = book.get_order("ord-1")
    assert ord_after is not None and ord_after.state == OrderState(OrderStatus.PARTIALLY_FILLED, 4, 2, 0, 2)
    env.assert_invariants()


def test_lock_order_lapse_grants_orders(env: BookEnv) -> None:
    """G6 lock-order test (line 2105): orders whose live heap tuples sit in reverse
    order_id order are still locked by lapse_grants in order_id ASC order."""
    book = env.book
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-1",
        grade="pro",
        owner="seller",
        provider="p1",
        model="m1",
        limit_price=30,
        max_concurrency=4,
    )
    book.resume_offer("off-1")
    # Fill ord-b in Round 1 and ord-a in Round 2 so ord-b's updated heap tuple precedes ord-a's.
    grants: list[Grant] = []
    for oid in ("ord-b", "ord-a"):
        book.place_order(
            order_id=oid,
            grade="pro",
            owner="buyer",
            batch_id=f"b-{oid}",
            limit_price=50,
            quantity=1,
            hold_microdollars=100,
            lifetime_seconds=3600,
        )
        book.record_hold_result(oid, refused=False)
        r = book.run_round("pro")
        assert len(r.grants) == 1
        grants.append(r.grants[0])
    for g in grants:
        env.age_offered_grant(g.grant_id, age_seconds=120)

    _assert_lock_order_does_not_deadlock(
        env,
        lock_first_sql="SELECT 1 FROM auction_orders WHERE order_id = 'ord-a' FOR NO KEY UPDATE",
        lock_second_sql="SELECT 1 FROM auction_orders WHERE order_id = 'ord-b' FOR NO KEY UPDATE",
        thread_fn=lambda b: b.lapse_grants(offered_max_age_seconds=60),
    )
    env.assert_invariants()


def test_lock_lapse_grants_offers_racing_settle(env: BookEnv) -> None:
    """G6 (line 2121): lapse_grants racing settle_grant on the same offer serializes
    on the offer lock so in_flight stays accurate."""
    book = env.book
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-1",
        grade="pro",
        owner="seller",
        provider="p1",
        model="m1",
        limit_price=100_000_000,
        max_concurrency=4,
    )
    book.resume_offer("off-1")
    for oid in ("ord-1", "ord-2"):
        book.place_order(
            order_id=oid,
            grade="pro",
            owner="buyer",
            batch_id=f"b-{oid}",
            limit_price=100_000_000,
            quantity=2,
            hold_microdollars=1_000_000,
            lifetime_seconds=3600,
        )
        book.record_hold_result(oid, refused=False)
    book.run_round("pro")
    g1, g2 = book.claim_grants("gw-1", limit=2, lease_seconds=300)
    assert g1.order_id != g2.order_id and g1.offer_id == g2.offer_id == "off-1"
    env.expire_grant_lease(g2.grant_id)

    _, lapse_res, errs = _run_blocked_race(
        env,
        blocker_setup=lambda c: AuctionBook(_ExistingConnPool(c)).settle_grant(  # type: ignore[arg-type]
            g1.grant_id, "gw-1", delivered_quantity=2, input_tokens=1_000, output_tokens=0, fee_bps=500
        ),
        thread_fn=lambda b: b.lapse_grants(offered_max_age_seconds=3600),
    )
    assert not errs
    assert len(lapse_res) == 1 and [g.grant_id for g in lapse_res[0].grants] == [g2.grant_id]
    off_after = book.get_offer("off-1")
    assert off_after is not None and off_after.in_flight == 0
    env.assert_invariants()


def test_lock_order_lapse_grants_offers(env: BookEnv) -> None:
    """G6 lock-order test (line 2121): offers whose live heap tuples sit in reverse
    offer_id order are still locked by lapse_grants in offer_id ASC order."""
    book = env.book
    book.add_grade("pro")
    grants: list[Grant] = []
    # Fill off-b in Round 1 and off-a in Round 2 so off-b's updated heap tuple precedes off-a's.
    for fid, oid, idx in (("off-b", "ord-1", 1), ("off-a", "ord-2", 2)):
        book.place_offer(
            offer_id=fid,
            grade="pro",
            owner=f"seller-{idx}",
            provider=f"p-{idx}",
            model=f"m-{idx}",
            limit_price=30,
            max_concurrency=1,
        )
        book.resume_offer(fid)
        book.place_order(
            order_id=oid,
            grade="pro",
            owner="buyer",
            batch_id=f"b-{oid}",
            limit_price=50,
            quantity=1,
            hold_microdollars=100,
            lifetime_seconds=3600,
        )
        book.record_hold_result(oid, refused=False)
        r = book.run_round("pro")
        assert len(r.grants) == 1
        grants.append(r.grants[0])
    for g in grants:
        env.age_offered_grant(g.grant_id, age_seconds=120)

    _assert_lock_order_does_not_deadlock(
        env,
        lock_first_sql="SELECT 1 FROM auction_offers WHERE offer_id = 'off-a' FOR NO KEY UPDATE",
        lock_second_sql="SELECT 1 FROM auction_offers WHERE offer_id = 'off-b' FOR NO KEY UPDATE",
        thread_fn=lambda b: b.lapse_grants(offered_max_age_seconds=60),
    )
    env.assert_invariants()


def test_lock_mark_ledger_instruction_order_lock_racing_hold_result(env: BookEnv) -> None:
    """G6 (line ~2312 mark_ledger_instruction_applied order lock): racing record_hold_result
    waits on the order lock and sees the hold applied instead of failing out-of-order."""
    book = env.book
    book.add_grade("pro")
    book.place_order(
        order_id="ord-1",
        grade="pro",
        owner="buyer",
        batch_id="b-1",
        limit_price=50,
        quantity=2,
        hold_microdollars=500,
        lifetime_seconds=300,
    )
    book.cancel_order("ord-1")
    outbox = book.list_order_outbox("ord-1")
    assert [row.kind for row in outbox] == [OutboxKind.HOLD, OutboxKind.RELEASE]
    release_id = outbox[1].outbox_id

    _, results, errs = _run_blocked_race(
        env,
        blocker_setup=lambda c: AuctionBook(_ExistingConnPool(c)).record_hold_result("ord-1", refused=False),  # type: ignore[arg-type]
        thread_fn=lambda b: b.mark_ledger_instruction_applied(release_id),
    )
    assert not errs
    assert len(results) == 1 and results[0].applied_at is not None
    assert book.pending_ledger_instructions() == ()
    env.assert_invariants()


def test_lock_mark_ledger_instruction_outbox_row_for_update(env: BookEnv) -> None:
    """G6 (line 2314 mark_ledger_instruction_applied outbox FOR UPDATE): two racing
    marks return one applied_at, and locking the outbox row directly without the
    order lock still serializes cleanly without hitting the outbox trigger."""
    book = env.book
    book.add_grade("pro")
    for oid in ("ord-two-marks", "ord-row-lock"):
        book.place_order(
            order_id=oid,
            grade="pro",
            owner="buyer",
            batch_id=f"b-{oid}",
            limit_price=50,
            quantity=2,
            hold_microdollars=500,
            lifetime_seconds=300,
        )
        book.record_hold_result(oid, refused=False)
        book.cancel_order(oid)

    # 1. Two racing mark_ledger_instruction_applied calls: both return the same applied_at.
    rel_1 = book.list_order_outbox("ord-two-marks")[1].outbox_id
    first_1, results_1, errs_1 = _run_blocked_race(
        env,
        blocker_setup=lambda c: AuctionBook(_ExistingConnPool(c)).mark_ledger_instruction_applied(rel_1),  # type: ignore[arg-type]
        thread_fn=lambda b: b.mark_ledger_instruction_applied(rel_1),
    )
    assert not errs_1
    assert first_1.applied_at is not None
    assert len(results_1) == 1 and results_1[0].applied_at == first_1.applied_at

    # 2. Direct update of outbox row without holding auction_orders isolates line 2314 FOR UPDATE.
    rel_2 = book.list_order_outbox("ord-row-lock")[1].outbox_id

    def _mark_raw(c: psycopg.Connection[Any]) -> datetime:
        row = c.execute(
            "UPDATE auction_ledger_outbox SET applied_at = now() WHERE outbox_id = %s RETURNING applied_at",
            [rel_2],
        ).fetchone()
        assert row is not None
        return row[0]

    first_ts, results_2, errs_2 = _run_blocked_race(
        env,
        blocker_setup=_mark_raw,
        thread_fn=lambda b: b.mark_ledger_instruction_applied(rel_2),
    )
    assert not errs_2
    assert len(results_2) == 1 and results_2[0].applied_at == first_ts
    env.assert_invariants()


# --- (f) Round 4: H1 UTC timestamps across DST transitions -------------------


def _session_clock(instant: datetime) -> Callable[[psycopg.Connection[Any]], datetime]:
    """Read ``instant`` back through PostgreSQL in the session's time zone and
    pass it through ``book._to_utc``, reproducing real ``_clock_timestamp``."""

    def _clock(conn: psycopg.Connection[Any]) -> datetime:
        row = conn.execute("SELECT %s::timestamptz", [instant]).fetchone()
        assert row is not None
        ts: datetime = book_mod._to_utc(row[0])
        return ts

    return _clock


def _assert_all_datetimes_utc(value: object, *, path: str = "root") -> int:
    """Recursively walk dataclasses and containers; assert every datetime has
    ``tzinfo is UTC`` and zero UTC offset. Returns the count of datetimes checked."""
    if isinstance(value, datetime):
        assert value.tzinfo is UTC, f"{path}: expected tzinfo is UTC, got {value.tzinfo!r}"
        assert value.utcoffset() == timedelta(0), (
            f"{path}: expected zero UTC offset, got {value.utcoffset()!r}"
        )
        return 1
    if is_dataclass(value) and not isinstance(value, type):
        return sum(
            _assert_all_datetimes_utc(getattr(value, f.name), path=f"{path}.{f.name}")
            for f in fields(value)
        )
    if isinstance(value, (tuple, list)):
        return sum(
            _assert_all_datetimes_utc(item, path=f"{path}[{idx}]")
            for idx, item in enumerate(value)
        )
    if isinstance(value, dict):
        return sum(
            _assert_all_datetimes_utc(v, path=f"{path}[{k!r}]")
            for k, v in value.items()
        )
    return 0


def test_dst_spring_place_order_replay_in_ny_timezone(
    ny_env: BookEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """H1: a 31-day order crossing America/New_York spring-forward replays cleanly."""
    with ny_env.pool.connection() as conn:
        tz_row = conn.execute("SHOW TimeZone").fetchone()
        assert tz_row == ("America/New_York",)
        probe = conn.execute("SELECT '2026-03-01T12:00:00Z'::timestamptz").fetchone()
        assert probe is not None and probe[0].tzinfo is not UTC

    book = ny_env.book
    book.add_grade("pro")
    # 2026-03-01 12:00Z is 07:00 EST (-05:00); +31 days is 2026-04-01 12:00Z = 08:00 EDT (-04:00).
    t_before_spring = datetime(2026, 3, 1, 12, 0, 0, tzinfo=UTC)
    params: dict[str, Any] = {
        "order_id": "ord-spring",
        "grade": "pro",
        "owner": "buyer",
        "batch_id": "batch-spring",
        "limit_price": 50,
        "quantity": 2,
        "hold_microdollars": 1_000,
        "lifetime_seconds": MAX_ORDER_DEADLINE_SECONDS,
    }
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", _session_clock(t_before_spring))
        placed = book.place_order(**params)

    replayed = book.place_order(**params)
    assert replayed == placed
    assert placed.created_at == t_before_spring
    assert placed.deadline == t_before_spring + timedelta(seconds=MAX_ORDER_DEADLINE_SECONDS)
    assert placed.deadline - placed.created_at == timedelta(seconds=MAX_ORDER_DEADLINE_SECONDS)
    ny_env.assert_invariants()


def test_dst_autumn_run_round_last_cleared_at_in_ny_timezone(
    ny_env: BookEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """H1: run_round across America/New_York fall-back (01:59-04 -> 01:00-05) advances cleanly."""
    book = ny_env.book
    book.add_grade("pro")

    # 2026-11-01 05:59Z = 01:59 EDT (-04:00); 2026-11-01 06:00Z = 01:00 EST (-05:00), 1 min later.
    t_edt = datetime(2026, 11, 1, 5, 59, 0, tzinfo=UTC)
    t_est = datetime(2026, 11, 1, 6, 0, 0, tzinfo=UTC)

    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", _session_clock(t_edt))
        r1 = book.run_round("pro")
    assert r1.round is not None

    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", _session_clock(t_est))
        r2 = book.run_round("pro")
    assert r2.round is not None
    assert r1.round.cleared_at == t_edt
    assert r2.round.cleared_at == t_est
    assert r2.round.cleared_at > r1.round.cleared_at

    grade = book.get_grade("pro")
    assert grade is not None and grade.last_cleared_at == t_est
    ny_env.assert_invariants()


def test_dst_autumn_claim_grants_sort_order_in_ny_timezone(
    ny_env: BookEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """H1: claim_grants' final sort preserves real UTC creation order across autumn fall-back."""
    book = ny_env.book
    t_place = datetime(2026, 11, 1, 5, 0, 0, tzinfo=UTC)
    t_edt = datetime(2026, 11, 1, 5, 59, 0, tzinfo=UTC)
    t_est = datetime(2026, 11, 1, 6, 0, 0, tzinfo=UTC)
    t_claim = datetime(2026, 11, 1, 6, 1, 0, tzinfo=UTC)

    for g in ("g1", "g2"):
        book.add_grade(g)
        book.place_offer(
            offer_id=f"off-{g}",
            grade=g,
            owner=f"seller-{g}",
            provider=f"p-{g}",
            model=f"m-{g}",
            limit_price=30,
            max_concurrency=5,
        )
        book.resume_offer(f"off-{g}")
        with monkeypatch.context() as mp:
            mp.setattr(book_mod, "_clock_timestamp", _session_clock(t_place))
            book.place_order(
                order_id=f"ord-{g}",
                grade=g,
                owner="buyer",
                batch_id=f"b-{g}",
                limit_price=50,
                quantity=1,
                hold_microdollars=1_000,
                lifetime_seconds=86_400,
            )
        book.record_hold_result(f"ord-{g}", refused=False)

    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", _session_clock(t_edt))
        r1 = book.run_round("g1")
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", _session_clock(t_est))
        r2 = book.run_round("g2")

    g_first = r1.grants[0]
    g_second = r2.grants[0]

    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", _session_clock(t_claim))
        claimed = book.claim_grants("gw-1", limit=2, lease_seconds=300)
    assert [g.grant_id for g in claimed] == [g_first.grant_id, g_second.grant_id]
    assert g_first.created_at == t_edt and g_second.created_at == t_est
    ny_env.assert_invariants()


def test_all_returned_datetimes_are_utc_in_ny_timezone_lifecycle(
    ny_env: BookEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """H1: every datetime field of every dataclass returned during a full lifecycle
    in America/New_York has tzinfo is UTC and zero UTC offset."""
    book = ny_env.book
    returned: list[tuple[str, object]] = []

    g_added = book.add_grade("pro")
    returned.append(("add_grade", g_added))

    off = book.place_offer(
        offer_id="off-1",
        grade="pro",
        owner="seller",
        provider="p1",
        model="m1",
        limit_price=100_000_000,
        max_concurrency=10,
    )
    returned.append(("place_offer", off))
    off_live = book.resume_offer("off-1")
    returned.append(("resume_offer", off_live))
    returned.append(("get_offer", book.get_offer("off-1")))

    t0 = datetime(2026, 11, 1, 5, 30, 0, tzinfo=UTC)
    for oid in ("ord-1", "ord-2"):
        with monkeypatch.context() as mp:
            mp.setattr(book_mod, "_clock_timestamp", _session_clock(t0))
            placed = book.place_order(
                order_id=oid,
                grade="pro",
                owner="buyer",
                batch_id=f"b-{oid}",
                limit_price=100_000_000,
                quantity=1,
                hold_microdollars=1_000_000,
                lifetime_seconds=86_400,
            )
        returned.append((f"place_order({oid})", placed))
        funded = book.record_hold_result(oid, refused=False)
        returned.append((f"record_hold_result({oid})", funded))

    t_round = datetime(2026, 11, 1, 5, 59, 0, tzinfo=UTC)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", _session_clock(t_round))
        round_res = book.run_round("pro")
    returned.append(("run_round", round_res))
    assert round_res.round is not None and len(round_res.grants) == 2

    grade_after = book.get_grade("pro")
    assert grade_after is not None and grade_after.last_cleared_at is not None
    returned.append(("get_grade", grade_after))
    returned.append(("get_round", book.get_round(round_res.round.clear_id)))
    returned.append(("get_order", book.get_order("ord-1")))
    returned.append(("list_order_grants", book.list_order_grants("ord-1")))
    ready = book.ready_orders()
    assert len(ready) == 2
    returned.append(("ready_orders", ready))

    t_claim = datetime(2026, 11, 1, 6, 0, 0, tzinfo=UTC)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", _session_clock(t_claim))
        claimed = book.claim_grants("gw-1", limit=1, lease_seconds=300)
    assert len(claimed) == 1 and claimed[0].lease_expires_at is not None
    returned.append(("claim_grants", claimed))

    t_renew = datetime(2026, 11, 1, 6, 1, 0, tzinfo=UTC)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", _session_clock(t_renew))
        renewed = book.renew_lease(claimed[0].grant_id, "gw-1", lease_seconds=600)
    assert renewed.lease_expires_at is not None
    returned.append(("renew_lease", renewed))
    returned.append(("get_grant(claimed)", book.get_grant(renewed.grant_id)))

    settled = book.settle_grant(
        renewed.grant_id, "gw-1", delivered_quantity=1, input_tokens=10_000, output_tokens=0, fee_bps=500
    )
    returned.append(("settle_grant", settled))

    t_lapse = datetime(2026, 11, 1, 6, 10, 0, tzinfo=UTC)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", _session_clock(t_lapse))
        lapsed = book.lapse_grants(offered_max_age_seconds=60)
    assert len(lapsed.grants) == 1
    returned.append(("lapse_grants", lapsed))

    pending = book.pending_ledger_instructions()
    assert len(pending) >= 2
    returned.append(("pending_ledger_instructions", pending))
    applied = book.mark_ledger_instruction_applied(pending[0].outbox_id)
    assert applied.applied_at is not None
    returned.append(("mark_ledger_instruction_applied", applied))
    returned.append(("list_order_outbox", book.list_order_outbox(settled.order_id)))

    total_checked = 0
    for label, obj in returned:
        count = _assert_all_datetimes_utc(obj, path=label)
        total_checked += count
    # Every dataclass type contributed datetimes (including optional fields when non-None).
    assert total_checked >= 37
    ny_env.assert_invariants()


# --- (g) Round 4: H5 once_per_minute, H6 claim by order_id, H7 ready_orders ---


def _table_row_counts(pool: ConnectionPool[Any]) -> dict[str, int]:
    tables = (
        "auction_grades",
        "auction_offers",
        "auction_orders",
        "auction_clears",
        "auction_grants",
        "auction_ledger_outbox",
        "auction_events",
    )
    counts: dict[str, int] = {}
    with pool.connection() as conn:
        for table in tables:
            row = conn.execute(f"SELECT count(*) FROM {table}").fetchone()  # noqa: S608
            assert row is not None
            counts[table] = int(row[0])
    return counts


def test_run_round_once_per_minute_boundaries_no_writes_and_exemptions(
    env: BookEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One round per UTC calendar minute: exact boundaries, zero writes on refusal,
    halted and never-cleared exemptions, once_per_minute=False, and bad-value refusals."""
    book = env.book
    for grade_name in ("pro", "pro-adj", "pro-edge"):
        book.add_grade(grade_name)
        book.place_offer(
            offer_id=f"off-{grade_name}",
            grade=grade_name,
            owner="seller",
            provider=f"p-{grade_name}",
            model="m1",
            limit_price=30,
            max_concurrency=10,
        )
        book.resume_offer(f"off-{grade_name}")

    # 1. 12:00:00 then 12:00:46 clears once; second is refused with too_soon=True and writes nothing
    #    (even though an order is already past its deadline at 12:00:46).
    t_place = datetime(2030, 5, 1, 11, 59, 30, tzinfo=UTC)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_place)
        book.place_order(
            order_id="ord-1",
            grade="pro",
            owner="buyer",
            batch_id="b-1",
            limit_price=50,
            quantity=1,
            hold_microdollars=1_000,
            lifetime_seconds=3600,
        )
        # Deadline is 12:00:30: alive at 12:00:00, past deadline by 12:00:46.
        book.place_order(
            order_id="ord-exp",
            grade="pro",
            owner="buyer",
            batch_id="b-exp",
            limit_price=20,  # below offer so it can only expire
            quantity=1,
            hold_microdollars=100,
            lifetime_seconds=60,
        )
    book.record_hold_result("ord-1", refused=False)
    book.record_hold_result("ord-exp", refused=False)

    # Never-cleared grade clears at 12:00:00 even with once_per_minute=True.
    t_120000 = datetime(2030, 5, 1, 12, 0, 0, tzinfo=UTC)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_120000)
        r1 = book.run_round("pro", once_per_minute=True)
    assert r1.round is not None and r1.round.cleared_at == t_120000
    assert r1.round.volume == 1
    assert r1.too_soon is False and r1.refused is False

    # Place another funded order before 12:00:46 so a wrongly-allowed round would fill it.
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_120000)
        book.place_order(
            order_id="ord-2",
            grade="pro",
            owner="buyer",
            batch_id="b-2",
            limit_price=50,
            quantity=1,
            hold_microdollars=1_000,
            lifetime_seconds=3600,
        )
    book.record_hold_result("ord-2", refused=False)

    counts_before = _table_row_counts(env.pool)
    grade_before = book.get_grade("pro")

    # 12:00:46 (and 12:00:59.999999) lie in the same UTC calendar minute: refused, zero writes.
    for t_same_min in (
        datetime(2030, 5, 1, 12, 0, 46, tzinfo=UTC),
        datetime(2030, 5, 1, 12, 0, 59, 999_999, tzinfo=UTC),
    ):
        with monkeypatch.context() as mp:
            mp.setattr(book_mod, "_clock_timestamp", lambda _conn, ts=t_same_min: ts)
            r_soon = book.run_round("pro", once_per_minute=True)
        assert r_soon.round is None
        assert r_soon.halted is False
        assert r_soon.expired_order_ids == ()
        assert r_soon.grants == ()
        assert r_soon.self_match_blocked == ()
        assert r_soon.too_soon is True
        assert r_soon.refused is True
        assert r_soon.refused_reason is not None
        assert _table_row_counts(env.pool) == counts_before
        assert book.get_grade("pro") == grade_before
        ord_exp_still = book.get_order("ord-exp")
        assert ord_exp_still is not None and ord_exp_still.state.status is OrderStatus.NEW
        ord_2_still = book.get_order("ord-2")
        assert ord_2_still is not None and ord_2_still.state.status is OrderStatus.NEW

    # Next minute (12:01:00) clears ord-2 AND expires ord-exp.
    t_120100 = datetime(2030, 5, 1, 12, 1, 0, tzinfo=UTC)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_120100)
        r2 = book.run_round("pro", once_per_minute=True)
    assert r2.round is not None and r2.round.cleared_at == t_120100
    assert r2.round.volume == 1
    assert r2.too_soon is False and r2.refused is False
    assert r2.expired_order_ids == ("ord-exp",)

    # 2. 12:00:58 then 12:01:02 clears twice.
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_place)
        book.place_order(
            order_id="ord-adj-1",
            grade="pro-adj",
            owner="buyer",
            batch_id="b-adj-1",
            limit_price=50,
            quantity=1,
            hold_microdollars=1_000,
            lifetime_seconds=3600,
        )
    book.record_hold_result("ord-adj-1", refused=False)
    t_120058 = datetime(2030, 5, 1, 12, 0, 58, tzinfo=UTC)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_120058)
        r_adj1 = book.run_round("pro-adj", once_per_minute=True)
    assert r_adj1.round is not None and r_adj1.round.volume == 1 and r_adj1.too_soon is False

    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_120058)
        book.place_order(
            order_id="ord-adj-2",
            grade="pro-adj",
            owner="buyer",
            batch_id="b-adj-2",
            limit_price=50,
            quantity=1,
            hold_microdollars=1_000,
            lifetime_seconds=3600,
        )
    book.record_hold_result("ord-adj-2", refused=False)
    t_120102 = datetime(2030, 5, 1, 12, 1, 2, tzinfo=UTC)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_120102)
        r_adj2 = book.run_round("pro-adj", once_per_minute=True)
    assert r_adj2.round is not None and r_adj2.round.volume == 1 and r_adj2.too_soon is False

    # 3. 12:00:59.999999 then 12:01:00.000000 clears twice.
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_place)
        book.place_order(
            order_id="ord-edge-1",
            grade="pro-edge",
            owner="buyer",
            batch_id="b-edge-1",
            limit_price=50,
            quantity=1,
            hold_microdollars=1_000,
            lifetime_seconds=3600,
        )
    book.record_hold_result("ord-edge-1", refused=False)
    t_edge1 = datetime(2030, 5, 1, 12, 0, 59, 999_999, tzinfo=UTC)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_edge1)
        r_edge1 = book.run_round("pro-edge", once_per_minute=True)
    assert r_edge1.round is not None and r_edge1.round.volume == 1 and r_edge1.too_soon is False

    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_edge1)
        book.place_order(
            order_id="ord-edge-2",
            grade="pro-edge",
            owner="buyer",
            batch_id="b-edge-2",
            limit_price=50,
            quantity=1,
            hold_microdollars=1_000,
            lifetime_seconds=3600,
        )
    book.record_hold_result("ord-edge-2", refused=False)
    t_edge2 = datetime(2030, 5, 1, 12, 1, 0, 0, tzinfo=UTC)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_edge2)
        r_edge2 = book.run_round("pro-edge", once_per_minute=True)
    assert r_edge2.round is not None and r_edge2.round.volume == 1 and r_edge2.too_soon is False

    # 4. once_per_minute=False (default) applies no per-minute rule (1us later clears).
    t_next_us = t_120100 + timedelta(microseconds=1)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_next_us)
        r_free = book.run_round("pro", once_per_minute=False)
    assert r_free.round is not None and r_free.round.cleared_at == t_next_us
    assert r_free.too_soon is False

    # 5. Halted grade ignores once_per_minute=True and still expires past-deadline orders.
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_120000)
        book.place_order(
            order_id="ord-halted-exp",
            grade="pro",
            owner="buyer",
            batch_id="b-halted-exp",
            limit_price=50,
            quantity=1,
            hold_microdollars=100,
            lifetime_seconds=60,
        )
    book.record_hold_result("ord-halted-exp", refused=False)
    book.halt_grade("pro", "incident")
    t_halted_same_min = t_next_us + timedelta(seconds=10)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_halted_same_min)
        r_halted = book.run_round("pro", once_per_minute=True)
    assert r_halted.halted is True
    assert r_halted.too_soon is False
    assert r_halted.refused is False
    assert r_halted.round is None
    assert r_halted.expired_order_ids == ("ord-halted-exp",)

    # 5b. Halting and resuming inside a minute that already cleared does not
    # reset the rule: the resumed grade is too soon until the next minute.
    book.resume_grade("pro")
    t_resumed_same_min = t_next_us + timedelta(seconds=20)
    assert t_resumed_same_min.replace(second=0, microsecond=0) == t_next_us.replace(second=0, microsecond=0)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_resumed_same_min)
        r_resumed = book.run_round("pro", once_per_minute=True)
    assert r_resumed.halted is False
    assert r_resumed.too_soon is True
    assert r_resumed.round is None
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_next_us + timedelta(minutes=1))
        r_after_resume = book.run_round("pro", once_per_minute=True)
    assert r_after_resume.too_soon is False
    assert r_after_resume.round is not None

    # 6. Non-bool values raise RuleError; removed min_interval_seconds raises TypeError.
    for bad in (1, 0, "true", None, 1.0):
        with pytest.raises(RuleError, match="boolean"):
            book.run_round("pro", once_per_minute=bad)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        book.run_round("pro", min_interval_seconds=45)  # type: ignore[call-arg]

    env.assert_invariants()


def test_run_round_once_per_minute_independent_of_session_timezone(
    env: BookEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A session with a non-whole-hour offset (Asia/Kolkata, +05:30) or non-UTC
    aware timestamps produces the exact same UTC calendar-minute decisions."""

    def _configure_kolkata(conn: psycopg.Connection[Any]) -> None:
        with conn.transaction():
            conn.execute("SET TIME ZONE 'Asia/Kolkata'")
            conn.execute(f'SET search_path = "{env.schema}"')

    kolkata_pool = ConnectionPool(
        conninfo=env.dsn,
        min_size=1,
        max_size=2,
        open=True,
        configure=_configure_kolkata,
    )
    try:
        with kolkata_pool.connection() as conn:
            tz_row = conn.execute("SHOW TimeZone").fetchone()
            assert tz_row == ("Asia/Kolkata",)
            probe = conn.execute("SELECT '2030-05-01T12:00:00Z'::timestamptz").fetchone()
            assert probe is not None
            assert probe[0].utcoffset() == timedelta(hours=5, minutes=30)

        book = AuctionBook(kolkata_pool)
        for grade_name in ("kolkata-same", "kolkata-adj", "kolkata-edge", "kolkata-submin"):
            book.add_grade(grade_name)

        # 12:00:00Z -> 12:00:46Z clears once (second refused, zero writes).
        with monkeypatch.context() as mp:
            mp.setattr(
                book_mod,
                "_clock_timestamp",
                _session_clock(datetime(2030, 5, 1, 12, 0, 0, tzinfo=UTC)),
            )
            r1 = book.run_round("kolkata-same", once_per_minute=True)
        assert r1.round is not None and r1.too_soon is False

        counts_before = _table_row_counts(kolkata_pool)
        with monkeypatch.context() as mp:
            mp.setattr(
                book_mod,
                "_clock_timestamp",
                _session_clock(datetime(2030, 5, 1, 12, 0, 46, tzinfo=UTC)),
            )
            r2 = book.run_round("kolkata-same", once_per_minute=True)
        assert r2.round is None and r2.too_soon is True and r2.refused is True
        assert _table_row_counts(kolkata_pool) == counts_before

        # 12:00:58Z -> 12:01:02Z clears twice.
        with monkeypatch.context() as mp:
            mp.setattr(
                book_mod,
                "_clock_timestamp",
                _session_clock(datetime(2030, 5, 1, 12, 0, 58, tzinfo=UTC)),
            )
            r_adj1 = book.run_round("kolkata-adj", once_per_minute=True)
        with monkeypatch.context() as mp:
            mp.setattr(
                book_mod,
                "_clock_timestamp",
                _session_clock(datetime(2030, 5, 1, 12, 1, 2, tzinfo=UTC)),
            )
            r_adj2 = book.run_round("kolkata-adj", once_per_minute=True)
        assert r_adj1.round is not None and r_adj1.too_soon is False
        assert r_adj2.round is not None and r_adj2.too_soon is False

        # 12:00:59.999999Z -> 12:01:00.000000Z clears twice.
        with monkeypatch.context() as mp:
            mp.setattr(
                book_mod,
                "_clock_timestamp",
                _session_clock(datetime(2030, 5, 1, 12, 0, 59, 999_999, tzinfo=UTC)),
            )
            r_edge1 = book.run_round("kolkata-edge", once_per_minute=True)
        with monkeypatch.context() as mp:
            mp.setattr(
                book_mod,
                "_clock_timestamp",
                _session_clock(datetime(2030, 5, 1, 12, 1, 0, 0, tzinfo=UTC)),
            )
            r_edge2 = book.run_round("kolkata-edge", once_per_minute=True)
        assert r_edge1.round is not None and r_edge1.too_soon is False
        assert r_edge2.round is not None and r_edge2.too_soon is False

        # Non-UTC aware datetime with a sub-minute offset (+05:30:30): 12:00:00Z and 12:00:46Z
        # have different local minute numbers (17:30 vs 17:31), yet lie in the same UTC minute
        # (12:00Z), proving Python converts to UTC before truncating to the minute.
        submin_tz = timezone(timedelta(hours=5, minutes=30, seconds=30))
        with monkeypatch.context() as mp:
            mp.setattr(
                book_mod,
                "_clock_timestamp",
                lambda _conn: datetime(2030, 5, 1, 12, 0, 0, tzinfo=UTC).astimezone(submin_tz),
            )
            r_sm1 = book.run_round("kolkata-submin", once_per_minute=True)
        assert r_sm1.round is not None and r_sm1.too_soon is False

        counts_sm = _table_row_counts(kolkata_pool)
        with monkeypatch.context() as mp:
            mp.setattr(
                book_mod,
                "_clock_timestamp",
                lambda _conn: datetime(2030, 5, 1, 12, 0, 46, tzinfo=UTC).astimezone(submin_tz),
            )
            r_sm2 = book.run_round("kolkata-submin", once_per_minute=True)
        assert r_sm2.round is None and r_sm2.too_soon is True
        assert _table_row_counts(kolkata_pool) == counts_sm
    finally:
        kolkata_pool.close()

    env.assert_invariants()


def test_run_round_once_per_minute_two_threads_clear_once(
    env: BookEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two threads calling run_round(..., once_per_minute=True) in one UTC calendar minute
    produce exactly one cleared round whether they overlap on the grade lock or hand off."""
    book = env.book
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-1",
        grade="pro",
        owner="seller",
        provider="p1",
        model="m1",
        limit_price=30,
        max_concurrency=10,
    )
    book.resume_offer("off-1")
    t_place = datetime(2030, 5, 2, 12, 0, 0, tzinfo=UTC)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_place)
        book.place_order(
            order_id="ord-1",
            grade="pro",
            owner="buyer",
            batch_id="b-1",
            limit_price=50,
            quantity=2,
            hold_microdollars=1_000,
            lifetime_seconds=3600,
        )
    book.record_hold_result("ord-1", refused=False)

    t1 = datetime(2030, 5, 2, 12, 0, 10, tzinfo=UTC)
    t2 = datetime(2030, 5, 2, 12, 0, 46, tzinfo=UTC)  # same UTC minute
    clock_lock = threading.Lock()
    ticks = iter([t1, t2])

    def _next_tick(_conn: psycopg.Connection[Any]) -> datetime:
        with clock_lock:
            return next(ticks)

    pool2 = env.make_pool(max_size=2, lock_timeout_ms=30_000)
    book2 = AuctionBook(pool2)
    t1_results: list[RoundResult] = []
    t1_errors: list[BaseException] = []
    t2_overlap_errors: list[BaseException] = []
    t2_after_results: list[RoundResult] = []
    t2_after_errors: list[BaseException] = []
    t1_done = threading.Event()
    try:
        with monkeypatch.context() as mp:
            mp.setattr(book_mod, "_clock_timestamp", _next_tick)
            with env.open_raw_connection(autocommit=False, lock_timeout_ms=30_000) as blocker:
                blocker_pid = int(blocker.execute("SELECT pg_backend_pid()").fetchone()[0])  # type: ignore[index]
                blocker.execute("SELECT 1 FROM auction_orders WHERE order_id = 'ord-1' FOR NO KEY UPDATE")

                def _thread_one() -> None:
                    try:
                        t1_results.append(book.run_round("pro", once_per_minute=True))
                    except BaseException as exc:
                        t1_errors.append(exc)
                    finally:
                        t1_done.set()

                def _thread_two_after() -> None:
                    assert t1_done.wait(timeout=HANG)
                    try:
                        t2_after_results.append(book2.run_round("pro", once_per_minute=True))
                    except BaseException as exc:
                        t2_after_errors.append(exc)

                th1 = threading.Thread(target=_thread_one)
                th2 = threading.Thread(target=_thread_two_after)
                th1.start()
                th2.start()
                try:
                    with env.open_raw_connection(autocommit=True) as observer:
                        _wait_until_blocked_by(observer, blocker_pid, worker=th1, timeout_seconds=30.0)
                    # While thread 1 holds the grade lock: another caller gets ConflictError busy.
                    try:
                        book2.run_round("pro", once_per_minute=True)
                    except BaseException as exc:
                        t2_overlap_errors.append(exc)
                finally:
                    blocker.rollback()
                    th1.join(timeout=HANG)
                    th2.join(timeout=HANG)
                    assert not th1.is_alive() and not th2.is_alive()

        assert not t1_errors and len(t1_results) == 1
        assert t1_results[0].round is not None and t1_results[0].too_soon is False
        assert len(t2_overlap_errors) == 1 and isinstance(t2_overlap_errors[0], ConflictError)
        assert "is busy" in str(t2_overlap_errors[0])
        assert not t2_after_errors and len(t2_after_results) == 1
        assert t2_after_results[0].round is None and t2_after_results[0].too_soon is True

        with env.pool.connection() as conn:
            assert conn.execute("SELECT count(*) FROM auction_clears WHERE grade = 'pro'").fetchone() == (1,)

        # Simultaneous race of two threads starting together on a fresh grade in the same UTC minute.
        book.add_grade("pro-race")
        barrier = threading.Barrier(2)
        race_results: list[RoundResult] = []
        race_errors: list[BaseException] = []
        race_lock = threading.Lock()
        race_clock_lock = threading.Lock()
        race_ticks = iter([t1, t2])

        def _next_race_tick(_conn: psycopg.Connection[Any]) -> datetime:
            with race_clock_lock:
                return next(race_ticks)

        def _race_worker(b: AuctionBook) -> None:
            try:
                barrier.wait(timeout=HANG)
                res = b.run_round("pro-race", once_per_minute=True)
                with race_lock:
                    race_results.append(res)
            except BaseException as exc:
                with race_lock:
                    race_errors.append(exc)

        with monkeypatch.context() as mp:
            mp.setattr(book_mod, "_clock_timestamp", _next_race_tick)
            ta = threading.Thread(target=_race_worker, args=(book,))
            tb = threading.Thread(target=_race_worker, args=(book2,))
            ta.start()
            tb.start()
            ta.join(timeout=HANG)
            tb.join(timeout=HANG)
            assert not ta.is_alive() and not tb.is_alive()

        cleared = [r for r in race_results if r.round is not None]
        too_soons = [r for r in race_results if r.too_soon]
        busy_errs = [e for e in race_errors if isinstance(e, ConflictError) and "is busy" in str(e)]
        assert len(cleared) == 1
        assert len(too_soons) + len(busy_errs) == 1
        assert len(race_errors) == len(busy_errs)
        with env.pool.connection() as conn:
            assert conn.execute("SELECT count(*) FROM auction_clears WHERE grade = 'pro-race'").fetchone() == (1,)
    finally:
        pool2.close()

    env.assert_invariants()


def test_claim_grants_filtered_by_order_id_skip_locked_and_validation(
    env: BookEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """H6: claim_grants(order_id=...) claims only that order's offered grants in
    (created_at, grant_id) order up to limit, skips locked grants, returns () for
    unknown or empty orders, and rejects grade+order_id together."""
    book = env.book
    book.add_grade("pro")
    for idx in (1, 2):
        book.place_offer(
            offer_id=f"off-{idx}",
            grade="pro",
            owner=f"seller-{idx}",
            provider=f"p-{idx}",
            model=f"m-{idx}",
            limit_price=30,
            max_concurrency=2,
        )
        book.resume_offer(f"off-{idx}")

    t_base = datetime(2030, 6, 1, 12, 0, 0, tzinfo=UTC)
    for oid, qty in (("ord-other", 1), ("ord-target", 5)):
        with monkeypatch.context() as mp:
            mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_base)
            book.place_order(
                order_id=oid,
                grade="pro",
                owner="buyer",
                batch_id=f"b-{oid}",
                limit_price=50,
                quantity=qty,
                hold_microdollars=1_000,
                lifetime_seconds=3600,
            )
        book.record_hold_result(oid, refused=False)

    # Round 1 (at t_r1): fills ord-other (1) + ord-target (2 grants: on off-1 and off-2).
    t_r1 = t_base + timedelta(seconds=10)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_r1)
        r1 = book.run_round("pro")
    other_grants = [g for g in r1.grants if g.order_id == "ord-other"]
    target_r1 = [g for g in r1.grants if g.order_id == "ord-target"]
    assert len(other_grants) == 1
    assert len(target_r1) == 2 and target_r1[0].grant_id < target_r1[1].grant_id

    # Round 2 (at t_r2 > t_r1): expand off-1 so ord-target gets a 3rd grant at a later time.
    book.change_offer_capacity("off-1", 4)
    t_r2 = t_r1 + timedelta(seconds=10)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_r2)
        r2 = book.run_round("pro")
    assert len(r2.grants) == 1 and r2.grants[0].order_id == "ord-target"
    g_target_1, g_target_2, g_target_3 = target_r1[0], target_r1[1], r2.grants[0]

    # Make ord-other's grant strictly OLDER than ord-target's so an unfiltered claim would pick it first.
    with env.pool.connection() as conn, conn.transaction():
        conn.execute(
            "UPDATE auction_grants SET created_at = %s WHERE grant_id = %s",
            [t_r1 - timedelta(seconds=5), other_grants[0].grant_id],
        )

    # Both filters together raise RuleError naming both options.
    with pytest.raises(RuleError, match=r"grade.*order_id"):
        book.claim_grants("gw-1", grade="pro", order_id="ord-target")

    # Unknown order returns ().
    assert book.claim_grants("gw-1", order_id="no-such-order") == ()

    # Locked grant of ord-target is skipped without blocking; the next offered grant of ord-target is claimed.
    _, results, errs = _run_nonblocking_while_held(
        env,
        blocker_setup=lambda c: c.execute(
            "SELECT 1 FROM auction_grants WHERE grant_id = %s FOR UPDATE", [g_target_1.grant_id]
        ),
        thread_fn=lambda b: b.claim_grants("gw-skip", order_id="ord-target", limit=1, lease_seconds=120),
        commit_blocker=False,
    )
    assert not errs
    assert len(results) == 1 and [g.grant_id for g in results[0]] == [g_target_2.grant_id]
    assert results[0][0].lease_expires_at == results[0][0].updated_at + timedelta(seconds=120)

    # Now g_target_1 is unlocked: claim_grants(order_id="ord-target", limit=2) returns (g_target_1, g_target_3)
    # in (created_at, grant_id) order, leaving ord-other untouched.
    t_claim = t_r2 + timedelta(seconds=5)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_claim)
        claimed_rest = book.claim_grants("gw-1", order_id="ord-target", limit=2, lease_seconds=90)
    assert [g.grant_id for g in claimed_rest] == [g_target_1.grant_id, g_target_3.grant_id]
    assert all(g.lease_expires_at == t_claim + timedelta(seconds=90) for g in claimed_rest)
    # Events recorded for each claimed grant.
    claimed_events = [e for e in env.list_events(order_id="ord-target") if e[0] == "grant_claimed"]
    assert {e[5] for e in claimed_events} == {g_target_1.grant_id, g_target_2.grant_id, g_target_3.grant_id}

    # Order with nothing offered left returns ().
    assert book.claim_grants("gw-1", order_id="ord-target", limit=5) == ()

    # Other order's grant stayed OFFERED throughout.
    other_still = book.get_grant(other_grants[0].grant_id)
    assert other_still is not None and other_still.status is GrantStatus.OFFERED

    env.assert_invariants()


def test_ready_orders_aggregates_filters_pages_and_validates(
    env: BookEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """H7: ready_orders aggregates counts, sums, and earliest UTC offered timestamp across
    grades, excludes orders with no offered grants, pages by after_order_id, and validates args."""
    book = env.book
    assert book.ready_orders() == ()

    for g in ("g1", "g2"):
        book.add_grade(g)
        for idx in (1, 2):
            book.place_offer(
                offer_id=f"off-{g}-{idx}",
                grade=g,
                owner=f"seller-{g}-{idx}",
                provider=f"p-{g}-{idx}",
                model=f"m-{g}-{idx}",
                limit_price=30,
                max_concurrency=2,
            )
            book.resume_offer(f"off-{g}-{idx}")

    t0 = datetime(2030, 7, 1, 10, 0, 0, tzinfo=UTC)
    order_specs = (
        ("ord-a", "g1", "batch-a", 6),  # will get multiple offered + one claimed + one settled
        ("ord-b", "g2", "batch-b", 3),  # will have 2 offered grants in g2
        ("ord-claimed", "g1", "batch-claimed", 1),  # all grants claimed -> absent
        ("ord-settled", "g1", "batch-settled", 1),  # all grants settled -> absent
        ("ord-lapsed", "g2", "batch-lapsed", 1),  # all grants lapsed -> absent
        ("ord-none", "g1", "batch-none", 1),  # no grants -> absent
    )
    for oid, g, bid, qty in order_specs:
        with monkeypatch.context() as mp:
            mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t0)
            book.place_order(
                order_id=oid,
                grade=g,
                owner="buyer",
                batch_id=bid,
                limit_price=50 if oid != "ord-none" else 10,  # ord-none won't cross
                quantity=qty,
                hold_microdollars=1_000,
                lifetime_seconds=3600,
            )
        book.record_hold_result(oid, refused=False)

    # Clear g1 in Round 1 at t1: off-g1-1 (cap 2) + off-g1-2 (cap 2) = 4 slots -> fills 4 of ord-a (2 grants of 2).
    t1 = t0 + timedelta(seconds=10)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t1)
        r_g1_1 = book.run_round("g1")
    assert len(r_g1_1.grants) == 2 and all(g.order_id == "ord-a" for g in r_g1_1.grants)

    # Expand g1 capacity and run Round 2 at t2: fills remaining 2 of ord-a + ord-claimed (1) + ord-settled (1).
    book.change_offer_capacity("off-g1-1", 4)
    book.change_offer_capacity("off-g1-2", 4)
    t2 = t1 + timedelta(seconds=15)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t2)
        r_g1_2 = book.run_round("g1")
    assert len(r_g1_2.grants) >= 3

    # Clear g2 at t3: off-g2-1 (cap 2) + off-g2-2 (cap 2) = 4 slots -> fills ord-b (3: two grants of 2 and 1) + ord-lapsed (1).
    t3 = t2 + timedelta(seconds=20)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t3)
        r_g2 = book.run_round("g2")
    assert any(g.order_id == "ord-b" for g in r_g2.grants)
    assert any(g.order_id == "ord-lapsed" for g in r_g2.grants)

    # Also add a third ready order ord-c in g2 at a later instant t4 so we have multiple ready orders to page.
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t3)
        book.place_order(
            order_id="ord-c",
            grade="g2",
            owner="buyer",
            batch_id="batch-c",
            limit_price=50,
            quantity=2,
            hold_microdollars=1_000,
            lifetime_seconds=3600,
        )
    book.record_hold_result("ord-c", refused=False)
    book.change_offer_capacity("off-g2-1", 6)
    t4 = t3 + timedelta(seconds=10)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t4)
        book.run_round("g2")

    # Add ord-0 (lexicographically BEFORE ord-a) whose earliest grant (at t5) is settled and
    # whose two remaining offered grants tie at a later timestamp t6 with quantities 1 and 2.
    # This pins: order_id ASC overrides oldest_offered_at, ties in created_at aggregate cleanly,
    # and an earlier settled grant does not pull oldest_offered_at backwards.
    t5 = t4 + timedelta(seconds=10)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t5)
        book.place_order(
            order_id="ord-0",
            grade="g2",
            owner="buyer",
            batch_id="batch-0",
            limit_price=50,
            quantity=4,
            hold_microdollars=1_000,
            lifetime_seconds=3600,
        )
    book.record_hold_result("ord-0", refused=False)
    # Give off-g2-1 exactly 1 free slot (current in_flight=4 -> max_concurrency=5) for Round at t5.
    book.change_offer_capacity("off-g2-1", 5)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t5)
        r_g2_t5 = book.run_round("g2")
    assert len(r_g2_t5.grants) == 1 and r_g2_t5.grants[0].order_id == "ord-0"
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t5)
        ord0_early = book.claim_grants("gw-1", order_id="ord-0", limit=1)[0]
        book.settle_grant(
            ord0_early.grant_id, "gw-1", delivered_quantity=1, input_tokens=0, output_tokens=0, fee_bps=0
        )
    # Now off-g2-1 has 1 free slot and off-g2-2 (in_flight=2) gets max_concurrency=4 (2 free slots),
    # so Round at t6 gives ord-0 two tied offered grants of quantities 1 and 2.
    book.change_offer_capacity("off-g2-2", 4)
    t6 = t5 + timedelta(seconds=10)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t6)
        r_g2_t6 = book.run_round("g2")
    assert sorted(g.quantity for g in r_g2_t6.grants) == [1, 2]
    assert all(g.order_id == "ord-0" and g.created_at == t6 for g in r_g2_t6.grants)

    # Claim one of ord-a's Round 1 grants (and settle it), claim ord-claimed, claim+settle ord-settled,
    # and lapse ord-lapsed (by aging only ord-lapsed's grant before t6+1s).
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t6)
        a_claimed = book.claim_grants("gw-1", order_id="ord-a", limit=1)[0]
        book.settle_grant(a_claimed.grant_id, "gw-1", delivered_quantity=2, input_tokens=0, output_tokens=0, fee_bps=0)
        book.claim_grants("gw-1", order_id="ord-claimed", limit=5)
        s_grant = book.claim_grants("gw-1", order_id="ord-settled", limit=5)[0]
        book.settle_grant(s_grant.grant_id, "gw-1", delivered_quantity=1, input_tokens=0, output_tokens=0, fee_bps=0)
    lapsed_target = [g for g in r_g2.grants if g.order_id == "ord-lapsed"][0]
    with env.pool.connection() as conn, conn.transaction():
        conn.execute(
            "UPDATE auction_grants SET created_at = %s WHERE grant_id = %s",
            [t0 - timedelta(hours=2), lapsed_target.grant_id],
        )
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t6 + timedelta(seconds=1))
        lapsed = book.lapse_grants(offered_max_age_seconds=3600)
    assert [g.grant_id for g in lapsed.grants] == [lapsed_target.grant_id]

    # Compute exact expected ReadyOrder list from list_order_grants.
    zero_offered = [g for g in book.list_order_grants("ord-0") if g.status is GrantStatus.OFFERED]
    a_offered = [g for g in book.list_order_grants("ord-a") if g.status is GrantStatus.OFFERED]
    b_offered = [g for g in book.list_order_grants("ord-b") if g.status is GrantStatus.OFFERED]
    c_offered = [g for g in book.list_order_grants("ord-c") if g.status is GrantStatus.OFFERED]
    assert len(zero_offered) == 2 and len(a_offered) >= 2 and len(b_offered) >= 2 and len(c_offered) == 1

    expected = (
        ReadyOrder(
            order_id="ord-0",
            batch_id="batch-0",
            grade="g2",
            offered_grants=2,
            offered_quantity=3,
            oldest_offered_at=t6,
        ),
        ReadyOrder(
            order_id="ord-a",
            batch_id="batch-a",
            grade="g1",
            offered_grants=len(a_offered),
            offered_quantity=sum(g.quantity for g in a_offered),
            oldest_offered_at=t1,
        ),
        ReadyOrder(
            order_id="ord-b",
            batch_id="batch-b",
            grade="g2",
            offered_grants=len(b_offered),
            offered_quantity=sum(g.quantity for g in b_offered),
            oldest_offered_at=t3,
        ),
        ReadyOrder(
            order_id="ord-c",
            batch_id="batch-c",
            grade="g2",
            offered_grants=len(c_offered),
            offered_quantity=sum(g.quantity for g in c_offered),
            oldest_offered_at=t4,
        ),
    )

    got = book.ready_orders()
    assert got == expected
    for item in got:
        assert item.oldest_offered_at.tzinfo is UTC

    # Paging with limit=1 and limit=2 walks every ready order exactly once in ascending order_id order.
    for page_size in (1, 2):
        paged: list[ReadyOrder] = []
        cursor: str | None = None
        for _ in range(10):
            page = book.ready_orders(limit=page_size, after_order_id=cursor)
            if not page:
                break
            assert len(page) <= page_size
            paged.extend(page)
            cursor = page[-1].order_id
        else:
            pytest.fail("ready_orders paging did not terminate")
        assert tuple(paged) == expected
    # Cursor between existing order_ids returns only strictly greater order_ids.
    assert book.ready_orders(after_order_id="ord-a0") == expected[2:]
    assert book.ready_orders(after_order_id="ord-z") == ()

    # Exact upper limit accepted; bad arguments raise RuleError.
    assert book.ready_orders(limit=MAX_READY_LIMIT) == expected
    for bad_lim in (0, -1, True, 1.0, MAX_READY_LIMIT + 1):
        with pytest.raises(RuleError):
            book.ready_orders(limit=bad_lim)  # type: ignore[arg-type]
    for bad_cur in ("", "bad\x00id", "x" * 256, 123):
        with pytest.raises(RuleError):
            book.ready_orders(after_order_id=bad_cur)  # type: ignore[arg-type]

    env.assert_invariants()


class _ExplainConn:
    """Connection wrapper that records SQL queries and parameters executed by AuctionBook."""

    def __init__(self, conn: psycopg.Connection[Any], recorded: list[tuple[str, Any]]) -> None:
        self._conn = conn
        self._recorded = recorded

    def transaction(self) -> Any:
        return self._conn.transaction()

    def execute(self, query: Any, params: Any = None) -> Any:
        if isinstance(query, str) and query.lstrip().startswith("SELECT"):
            self._recorded.append((query, params))
        return self._conn.execute(query, params)


class _ExplainPool:
    """Pool wrapper that captures every book SELECT query and explains it."""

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
            for query, params in self.recorded:
                rows = conn.execute(f"EXPLAIN {query}", params).fetchall()
                plans.append("\n".join(row[0] for row in rows))
        self.recorded.clear()
        return plans


def _walk_plan_nodes(node: dict[str, Any]) -> Iterator[dict[str, Any]]:
    yield node
    for child in node.get("Plans", ()):
        yield from _walk_plan_nodes(child)


def _rows_removed_by_filter(plan_root: dict[str, Any]) -> int:
    return sum(int(node.get("Rows Removed by Filter", 0)) for node in _walk_plan_nodes(plan_root))


def _pg_param_type(value: Any) -> str:
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return "text[]"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "bigint"
    if isinstance(value, str):
        return "text"
    if isinstance(value, datetime):
        return "timestamptz"
    raise TypeError(f"unsupported plan parameter type: {type(value)!r}")


def _to_dollar_placeholders(query: str, param_count: int) -> str:
    assert "%%" not in query, f"unexpected escaped percent in query:\n{query}"
    parts = query.split("%s")
    assert len(parts) - 1 == param_count, (
        f"placeholder count {len(parts) - 1} != param count {param_count}"
    )
    out = parts[0]
    for idx, piece in enumerate(parts[1:], start=1):
        out += f"${idx}" + piece
    return out


def _explain_custom_and_generic(
    pool: ConnectionPool[Any],
    query: str,
    params: Sequence[Any],
) -> dict[str, tuple[str, dict[str, Any]]]:
    """Run EXPLAIN (ANALYZE) on ``query`` as a custom plan and as a forced
    generic prepared plan, each inside a rolled-back transaction."""
    param_list = list(params)
    dollar_sql = _to_dollar_placeholders(query, len(param_list))
    type_clause = (
        f"({', '.join(_pg_param_type(value) for value in param_list)})"
        if param_list
        else ""
    )
    stmt_name = f"plan_{uuid.uuid4().hex[:12]}"
    if param_list:
        arg_sql = pg_sql.SQL(" ({})").format(
            pg_sql.SQL(", ").join(pg_sql.Literal(value) for value in param_list)
        )
    else:
        arg_sql = pg_sql.SQL("")
    explain_text = pg_sql.SQL("EXPLAIN (ANALYZE) EXECUTE {}{}").format(
        pg_sql.Identifier(stmt_name),
        arg_sql,
    )
    explain_json = pg_sql.SQL("EXPLAIN (ANALYZE, FORMAT JSON) EXECUTE {}{}").format(
        pg_sql.Identifier(stmt_name),
        arg_sql,
    )

    results: dict[str, tuple[str, dict[str, Any]]] = {}
    with pool.connection() as conn:
        with conn.transaction():
            conn.execute(f"PREPARE {stmt_name} {type_clause} AS {dollar_sql}")  # type: ignore[arg-type]
        try:
            for plan_kind, mode in (
                ("custom", "force_custom_plan"),
                ("generic", "force_generic_plan"),
            ):
                with conn.transaction(force_rollback=True):
                    conn.execute(f"SET LOCAL plan_cache_mode = {mode}")  # type: ignore[arg-type]
                    text_rows = conn.execute(explain_text).fetchall()
                    json_row = conn.execute(explain_json).fetchone()
                    assert json_row is not None
                    results[plan_kind] = (
                        "\n".join(row[0] for row in text_rows),
                        json_row[0][0]["Plan"],
                    )
        finally:
            with conn.transaction():
                conn.execute(f"DEALLOCATE {stmt_name}")  # type: ignore[arg-type]
    return results


def test_ready_orders_plan_uses_offered_index_and_avoids_orders_seq_scan(env: BookEnv) -> None:
    """With 30,000 orders and 300 offered grants, both forms of ready_orders aggregate
    and limit via auction_grants_offered_by_order and join auction_orders by primary key
    without a sequential scan of auction_orders or auction_grants."""
    book = env.book
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-1",
        grade="pro",
        owner="seller",
        provider="p1",
        model="m1",
        limit_price=30,
        max_concurrency=MAX_OFFER_CONCURRENCY,
    )
    book.resume_offer("off-1")

    base_ts = datetime(2030, 7, 2, 12, 0, 0, tzinfo=UTC)
    with env.pool.connection() as conn, conn.transaction():
        clear_row = conn.execute(
            """
            INSERT INTO auction_clears (
                grade, cleared_at, index_level, price, volume, demand_at_price, supply_at_price
            )
            VALUES ('pro', %s, NULL, 30, 30000, 30000, 30000)
            RETURNING clear_id
            """,
            [base_ts],
        ).fetchone()
        assert clear_row is not None
        clear_id = int(clear_row[0])

        # 30,000 compact orders + 22,700 settled + 7,000 claimed + 300 offered (chronological, scrambled order_ids).
        conn.execute(
            """
            INSERT INTO auction_orders (
                order_id, grade, owner, batch_id, status, limit_price, deadline, on_deadline,
                quantity, open_quantity, granted_quantity, done_quantity,
                hold_microdollars, charged_microdollars, created_at, updated_at
            )
            SELECT
                'o-' || lpad(n::text, 5, '0'),
                'pro',
                'b',
                'b-' || lpad(n::text, 5, '0'),
                'filled',
                50,
                %s + interval '1 hour',
                'spot',
                1,
                0,
                CASE WHEN i > 22700 THEN 1 ELSE 0 END,
                CASE WHEN i <= 22700 THEN 1 ELSE 0 END,
                100,
                0,
                %s,
                %s
            FROM (
                SELECT i, ((i * 7919) %% 30000) + 1 AS n
                FROM generate_series(1, 30000) AS s(i)
            ) t
            """,
            [base_ts, base_ts, base_ts],
        )
        conn.execute(
            """
            INSERT INTO auction_grants (
                grant_id, clear_id, grade, order_id, buyer, offer_id, seller,
                quantity, price, status, claimed_by, lease_expires_at,
                delivered_quantity, weighted_tokens, charged_microdollars,
                created_at, updated_at
            )
            SELECT
                'g-' || lpad(i::text, 5, '0'),
                %s,
                'pro',
                'o-' || lpad(n::text, 5, '0'),
                'b',
                'off-1',
                'seller',
                1,
                30,
                CASE
                    WHEN i > 29700 THEN 'offered'
                    WHEN i > 22700 THEN 'claimed'
                    ELSE 'settled'
                END,
                CASE WHEN i > 29700 THEN NULL ELSE 'gw' END,
                CASE WHEN i > 22700 AND i <= 29700 THEN %s + interval '5 minutes' ELSE NULL END,
                CASE WHEN i <= 22700 THEN 1 ELSE 0 END,
                0,
                0,
                %s + (i * interval '1 millisecond'),
                %s
            FROM (
                SELECT i, ((i * 7919) %% 30000) + 1 AS n
                FROM generate_series(1, 30000) AS s(i)
            ) t
            """,
            [clear_id, base_ts, base_ts, base_ts],
        )
        conn.execute("UPDATE auction_offers SET in_flight = 7300 WHERE offer_id = 'off-1'")
        conn.execute("ANALYZE auction_orders, auction_grants")

    # Compute the exact 300 offered orders and their creation timestamps from the same permutation.
    offered_by_order_id: dict[str, datetime] = {
        f"o-{((i * 7919) % 30000) + 1:05d}": base_ts + timedelta(milliseconds=i)
        for i in range(29701, 30001)
    }
    sorted_offered_ids = sorted(offered_by_order_id)
    after_cursor = "o-15000"
    sorted_after_ids = [oid for oid in sorted_offered_ids if oid > after_cursor][:100]
    assert len(sorted_after_ids) == 100

    rec_pool = _ExplainPool(env.pool)
    rec_book = AuctionBook(rec_pool)  # type: ignore[arg-type]

    cases: list[tuple[str, Callable[[], tuple[ReadyOrder, ...]], list[str]]] = [
        (
            "ready_orders(default)",
            lambda: rec_book.ready_orders(limit=100),
            sorted_offered_ids[:100],
        ),
        (
            "ready_orders(after_order_id)",
            lambda: rec_book.ready_orders(limit=100, after_order_id=after_cursor),
            sorted_after_ids,
        ),
    ]

    for label, fn, expected_ids in cases:
        got = fn()
        assert [row.order_id for row in got] == expected_ids
        for row in got:
            idx = int(row.order_id.split("-")[1])
            assert row.batch_id == f"b-{idx:05d}"
            assert row.grade == "pro"
            assert row.offered_grants == 1
            assert row.offered_quantity == 1
            assert row.oldest_offered_at == offered_by_order_id[row.order_id]

        plans = rec_pool.explain_last()
        full_plan = "\n---\n".join(plans)
        print(f"\n=== EXPLAIN {label} ===\n{full_plan}")
        assert "Seq Scan on auction_orders" not in full_plan, f"{label} seq-scanned auction_orders:\n{full_plan}"
        assert "Seq Scan on auction_grants" not in full_plan, f"{label} seq-scanned auction_grants:\n{full_plan}"
        assert re.search(r"\bauction_grants_offered_by_order\b", full_plan), (
            f"{label} did not use auction_grants_offered_by_order:\n{full_plan}"
        )
        assert re.search(r"\bIndex Scan using auction_orders_(?:pkey|grade_and_owner)\b", full_plan), (
            f"{label} did not join auction_orders by unique key:\n{full_plan}"
        )
        assert "Group Key: auction_grants.order_id" in full_plan, (
            f"{label} did not aggregate auction_grants by order_id before joining:\n{full_plan}"
        )
        assert full_plan.index("Nested Loop") < full_plan.index("Limit") < full_plan.index("GroupAggregate"), (
            f"{label} did not aggregate and limit before joining auction_orders:\n{full_plan}"
        )


# --- (h) Round 4: H2 outbox cursor rule & H3 planner-independent ordering ---


def test_outbox_cursor_is_one_pass_not_watermark(
    env: BookEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """H2: outbox IDs are allotted at INSERT time, not commit time. A late-committing
    transaction can publish an instruction behind a cursor already advanced by a reader;
    later cursor reads miss it while a fresh pass from 0 finds it."""
    book = env.book
    book.add_grade("pro")

    inserted_a = threading.Event()
    release_a = threading.Event()
    real_append_event = book_mod._append_event

    def _pause_order_a_after_outbox_insert(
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
        if kind == "order_placed" and order_id == "ord-a":
            inserted_a.set()
            assert release_a.wait(timeout=HANG), "timed out waiting to release placement A"
        real_append_event(
            conn,
            kind=kind,
            grade=grade,
            order_id=order_id,
            offer_id=offer_id,
            clear_id=clear_id,
            grant_id=grant_id,
            detail=detail,
            at=at,
        )

    pool2 = env.make_pool(max_size=2, lock_timeout_ms=30_000)
    book2 = AuctionBook(pool2)
    a_errors: list[BaseException] = []

    def _place_a() -> None:
        try:
            book.place_order(
                order_id="ord-a",
                grade="pro",
                owner="buyer-a",
                batch_id="batch-a",
                limit_price=50,
                quantity=1,
                hold_microdollars=100,
                lifetime_seconds=300,
            )
        except BaseException as exc:
            a_errors.append(exc)

    try:
        with monkeypatch.context() as mp:
            mp.setattr(book_mod, "_append_event", _pause_order_a_after_outbox_insert)
            ta = threading.Thread(target=_place_a)
            ta.start()
            try:
                assert inserted_a.wait(timeout=HANG), "placement A did not reach post-outbox hook"

                # Placement B inserts and commits instruction 2 while A's instruction 1 is uncommitted.
                book2.place_order(
                    order_id="ord-b",
                    grade="pro",
                    owner="buyer-b",
                    batch_id="batch-b",
                    limit_price=50,
                    quantity=1,
                    hold_microdollars=100,
                    lifetime_seconds=300,
                )

                # Reader sees only B's instruction and advances its cursor to B's outbox_id.
                first_pass = book2.pending_ledger_instructions(after_outbox_id=0)
                assert [row.order_id for row in first_pass] == ["ord-b"]
                cursor = first_pass[-1].outbox_id
            finally:
                release_a.set()
                ta.join(timeout=HANG)
                assert not ta.is_alive()

        assert not a_errors

        # A has now committed with an outbox_id strictly behind the cursor.
        a_outbox = book2.list_order_outbox("ord-a")
        assert len(a_outbox) == 1
        assert a_outbox[0].outbox_id < cursor

        # Continuing from the old cursor misses A's instruction completely.
        assert book2.pending_ledger_instructions(after_outbox_id=cursor) == ()

        # Starting a fresh pass from 0 finds A's instruction followed by B's.
        fresh_pass = book2.pending_ledger_instructions(after_outbox_id=0)
        assert [(row.outbox_id, row.order_id) for row in fresh_pass] == [
            (a_outbox[0].outbox_id, "ord-a"),
            (cursor, "ord-b"),
        ]
    finally:
        pool2.close()

    env.assert_invariants()


def _reverse_table_order(
    env: BookEnv,
    table: str,
    key_columns: tuple[str, ...],
    *,
    where: str = "",
    params: list[Any] | None = None,
) -> None:
    """Physically rewrite ``table`` in descending ``key_columns`` order using CLUSTER on
    a temporary index, drop the index, and assert that a plain unordered SELECT returns
    the rows in strictly reversed order (failing setup loudly if it does not)."""
    idx_name = f"_tmp_rev_{uuid.uuid4().hex[:12]}"
    order_expr = ", ".join(f"{col} DESC" for col in key_columns)
    select_cols = ", ".join(key_columns)
    where_clause = f" WHERE {where}" if where else ""
    with env.pool.connection() as conn:
        with conn.transaction():
            for setting in ("enable_indexscan", "enable_indexonlyscan", "enable_bitmapscan"):
                val = conn.execute(f"SHOW {setting}").fetchone()
                assert val == ("off",), f"expected {setting}=off, got {val!r}"
            conn.execute(f"CREATE INDEX {idx_name} ON {table} ({order_expr})")  # noqa: S608
            conn.execute(f"CLUSTER {table} USING {idx_name}")  # noqa: S608
            conn.execute(f"DROP INDEX {idx_name}")  # noqa: S608
        with conn.transaction():
            rows = conn.execute(
                f"SELECT {select_cols} FROM {table}{where_clause}",  # noqa: S608
                params or [],
            ).fetchall()
    assert len(rows) >= 2, f"setup needs >= 2 rows in {table} to verify reversed order, got {len(rows)}"
    expected_desc = sorted(rows, reverse=True)
    expected_asc = sorted(rows)
    assert rows == expected_desc, (
        f"heap order of {table} on {key_columns} is not reversed: got {rows!r}, expected {expected_desc!r}"
    )
    assert rows != expected_asc, (
        f"keys in {table} on {key_columns} are identical; cannot distinguish ordering: {rows!r}"
    )


@pytest.mark.parametrize("mode", ["unfiltered", "grade", "order"])
def test_order_claim_grants_all_forms_without_indexes(
    seqscan_env: BookEnv, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """H3: all three claim_grants forms return (created_at, grant_id) ascending even
    with index/bitmap scans disabled and auction_grants physically reversed."""
    book = seqscan_env.book
    book.add_grade("g1")
    book.add_grade("g2")
    for g in ("g1", "g2"):
        for idx in (1, 2):
            book.place_offer(
                offer_id=f"off-{g}-{idx}",
                grade=g,
                owner=f"seller-{g}-{idx}",
                provider=f"p-{g}-{idx}",
                model=f"m-{g}-{idx}",
                limit_price=30,
                max_concurrency=2,
            )
            book.resume_offer(f"off-{g}-{idx}")

    t0 = datetime(2030, 8, 1, 10, 0, 0, tzinfo=UTC)
    for oid, g, qty in (("ord-1", "g1", 5), ("ord-2", "g2", 1)):
        with monkeypatch.context() as mp:
            mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t0)
            book.place_order(
                order_id=oid,
                grade=g,
                owner="buyer",
                batch_id=f"b-{oid}",
                limit_price=50,
                quantity=qty,
                hold_microdollars=1_000,
                lifetime_seconds=3600,
            )
        book.record_hold_result(oid, refused=False)

    # Round 1 on g1 at t1 creates 2 grants for ord-1 with identical created_at and distinct grant_ids.
    t1 = t0 + timedelta(seconds=10)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t1)
        r1 = book.run_round("g1")
    assert len(r1.grants) == 2

    # Round 2 on g1 at t2 > t1 creates a 3rd grant for ord-1 at a later timestamp.
    book.change_offer_capacity("off-g1-1", 4)
    t2 = t1 + timedelta(seconds=10)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t2)
        r2 = book.run_round("g1")
    assert len(r2.grants) == 1

    # Round on g2 at t3 > t2 creates a grant in g2 so grade and order filters also exclude it.
    t3 = t2 + timedelta(seconds=10)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t3)
        r_g2 = book.run_round("g2")
    assert len(r_g2.grants) == 1

    g_a, g_b, g_c, g_other = r1.grants[0], r1.grants[1], r2.grants[0], r_g2.grants[0]
    assert g_a.created_at == g_b.created_at < g_c.created_at < g_other.created_at
    assert g_a.grant_id < g_b.grant_id < g_c.grant_id < g_other.grant_id

    _reverse_table_order(seqscan_env, "auction_grants", ("created_at", "grant_id"))

    if mode == "unfiltered":
        expected = [g_a.grant_id, g_b.grant_id, g_c.grant_id, g_other.grant_id]
        got = [book.claim_grants("gw-1", limit=1)[0].grant_id for _ in expected]
    elif mode == "grade":
        expected = [g_a.grant_id, g_b.grant_id, g_c.grant_id]
        got = [book.claim_grants("gw-1", grade="g1", limit=1)[0].grant_id for _ in expected]
    else:
        expected = [g_a.grant_id, g_b.grant_id, g_c.grant_id]
        got = [book.claim_grants("gw-1", order_id="ord-1", limit=1)[0].grant_id for _ in expected]

    assert got == expected
    seqscan_env.assert_invariants()


@pytest.mark.parametrize("order_filter", [None, "ord-1"], ids=["unfiltered", "order_filtered"])
def test_order_pending_ledger_instructions_both_forms_without_indexes(
    seqscan_env: BookEnv, order_filter: str | None
) -> None:
    """H3: both forms of pending_ledger_instructions return rows in outbox_id ASC order
    with index/bitmap scans disabled and auction_ledger_outbox physically reversed."""
    book = seqscan_env.book
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-1",
        grade="pro",
        owner="seller",
        provider="p1",
        model="m1",
        limit_price=100_000_000,
        max_concurrency=1,
    )
    book.resume_offer("off-1")

    for oid, qty in (("ord-1", 3), ("ord-2", 1)):
        book.place_order(
            order_id=oid,
            grade="pro",
            owner="buyer",
            batch_id=f"b-{oid}",
            limit_price=100_000_000,
            quantity=qty,
            hold_microdollars=10_000_000,
            lifetime_seconds=3600,
        )
        book.record_hold_result(oid, refused=False)

    for _ in range(4):
        book.run_round("pro")
        g = book.claim_grants("gw-1", limit=1)[0]
        book.settle_grant(
            g.grant_id, "gw-1", delivered_quantity=1, input_tokens=10_000, output_tokens=0, fee_bps=500
        )

    _reverse_table_order(
        seqscan_env,
        "auction_ledger_outbox",
        ("outbox_id",),
        where="applied_at IS NULL",
    )

    all_rows = book.pending_ledger_instructions(limit=20, order_id=order_filter)
    if order_filter is not None:
        assert all(row.order_id == order_filter for row in all_rows)
    expected_ids = sorted(row.outbox_id for row in all_rows)
    assert len(expected_ids) >= 4
    assert [row.outbox_id for row in all_rows] == expected_ids

    # Paging with limit=1 must also walk every pending instruction in ascending order.
    paged_ids: list[int] = []
    cursor = 0
    for _ in range(20):
        page = book.pending_ledger_instructions(limit=1, order_id=order_filter, after_outbox_id=cursor)
        if not page:
            break
        paged_ids.append(page[0].outbox_id)
        cursor = page[0].outbox_id
    else:
        pytest.fail("pending_ledger_instructions paging did not terminate")
    assert paged_ids == expected_ids
    seqscan_env.assert_invariants()


def test_order_mark_ledger_instruction_applied_earliest_pending_without_indexes(
    seqscan_env: BookEnv,
) -> None:
    """H3: mark_ledger_instruction_applied names the EARLIEST pending earlier instruction
    even when index/bitmap scans are off and auction_ledger_outbox is physically reversed."""
    book = seqscan_env.book
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-1",
        grade="pro",
        owner="seller",
        provider="p1",
        model="m1",
        limit_price=100_000_000,
        max_concurrency=1,
    )
    book.resume_offer("off-1")
    book.place_order(
        order_id="ord-1",
        grade="pro",
        owner="buyer",
        batch_id="b-1",
        limit_price=100_000_000,
        quantity=2,
        hold_microdollars=1_000_000,
        lifetime_seconds=3600,
    )
    book.record_hold_result("ord-1", refused=False)
    for _ in range(2):
        book.run_round("pro")
        g = book.claim_grants("gw-1", limit=1)[0]
        book.settle_grant(
            g.grant_id, "gw-1", delivered_quantity=1, input_tokens=10_000, output_tokens=0, fee_bps=500
        )

    outbox = book.list_order_outbox("ord-1")
    charge_1, charge_2, release = outbox[1], outbox[2], outbox[3]
    assert charge_1.outbox_id < charge_2.outbox_id < release.outbox_id

    _reverse_table_order(
        seqscan_env,
        "auction_ledger_outbox",
        ("outbox_id",),
        where="order_id = 'ord-1' AND applied_at IS NULL",
    )

    with pytest.raises(RuleError) as exc_info:
        book.mark_ledger_instruction_applied(release.outbox_id)
    msg = str(exc_info.value)
    assert f"earlier instruction {charge_1.outbox_id} is still pending" in msg
    assert str(charge_2.outbox_id) not in msg
    seqscan_env.assert_invariants()


def test_order_list_order_grants_and_outbox_without_indexes(
    seqscan_env: BookEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """H3: list_order_grants and list_order_outbox preserve their documented order
    with index/bitmap scans disabled and physical table order reversed."""
    book = seqscan_env.book
    book.add_grade("pro")
    for idx in (1, 2):
        book.place_offer(
            offer_id=f"off-{idx}",
            grade="pro",
            owner=f"seller-{idx}",
            provider=f"p-{idx}",
            model=f"m-{idx}",
            limit_price=100_000_000,
            max_concurrency=1,
        )
        book.resume_offer(f"off-{idx}")

    t0 = datetime(2030, 8, 2, 10, 0, 0, tzinfo=UTC)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t0)
        book.place_order(
            order_id="ord-1",
            grade="pro",
            owner="buyer",
            batch_id="b-1",
            limit_price=100_000_000,
            quantity=3,
            hold_microdollars=10_000_000,
            lifetime_seconds=3600,
        )
    book.record_hold_result("ord-1", refused=False)

    t1 = t0 + timedelta(seconds=10)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t1)
        r1 = book.run_round("pro")
    assert len(r1.grants) == 2

    book.change_offer_capacity("off-1", 2)
    t2 = t1 + timedelta(seconds=10)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t2)
        r2 = book.run_round("pro")
    assert len(r2.grants) == 1

    expected_grants = [r1.grants[0].grant_id, r1.grants[1].grant_id, r2.grants[0].grant_id]
    for g in book.claim_grants("gw-1", limit=3):
        book.settle_grant(
            g.grant_id, "gw-1", delivered_quantity=1, input_tokens=10_000, output_tokens=0, fee_bps=500
        )

    _reverse_table_order(seqscan_env, "auction_grants", ("created_at", "grant_id"))
    listed_grants = book.list_order_grants("ord-1")
    assert [g.grant_id for g in listed_grants] == expected_grants

    _reverse_table_order(seqscan_env, "auction_ledger_outbox", ("outbox_id",))
    listed_outbox = book.list_order_outbox("ord-1")
    outbox_ids = [row.outbox_id for row in listed_outbox]
    assert len(outbox_ids) == 5  # hold + 3 charges + release
    assert outbox_ids == sorted(outbox_ids)
    seqscan_env.assert_invariants()


@pytest.mark.parametrize("grade_filter", [None, "pro"], ids=["unfiltered", "grade_filtered"])
def test_order_lapse_grants_candidates_both_forms_without_indexes(
    seqscan_env: BookEnv, monkeypatch: pytest.MonkeyPatch, grade_filter: str | None
) -> None:
    """H3: both candidate queries of lapse_grants pick grant_id ASC even with
    index/bitmap scans disabled and auction_grants physically reversed."""
    grants = _seed_grade_with_grants(seqscan_env, "pro", 3)
    if grade_filter is not None:
        _seed_other_grade_eligible_grants(seqscan_env, grade="other")

    t_sweep = grants[-1].created_at + timedelta(seconds=120)
    _reverse_table_order(
        seqscan_env,
        "auction_grants",
        ("grant_id",),
        where="grade = 'pro'",
    )

    expected = sorted(g.grant_id for g in grants)
    got: list[str] = []
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_sweep)
        for _ in expected:
            res = seqscan_env.book.lapse_grants(offered_max_age_seconds=60, grade=grade_filter, limit=1)
            assert len(res.grants) == 1
            got.append(res.grants[0].grant_id)

    assert got == expected
    seqscan_env.assert_invariants()


@pytest.mark.parametrize("halted", [True, False], ids=["halted", "live"])
def test_order_run_round_expired_orders_both_forms_without_indexes(
    seqscan_env: BookEnv, monkeypatch: pytest.MonkeyPatch, halted: bool
) -> None:
    """H3: both order queries of run_round expire orders in order_id ASC order even
    with index/bitmap scans disabled and auction_orders physically reversed."""
    book = seqscan_env.book
    book.add_grade("pro")
    t0 = datetime(2030, 8, 3, 10, 0, 0, tzinfo=UTC)
    for oid in ("ord-a", "ord-b", "ord-c"):
        with monkeypatch.context() as mp:
            mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t0)
            book.place_order(
                order_id=oid,
                grade="pro",
                owner="buyer",
                batch_id=f"b-{oid}",
                limit_price=50,
                quantity=1,
                hold_microdollars=100,
                lifetime_seconds=60,
            )
        book.record_hold_result(oid, refused=False)

    if halted:
        book.halt_grade("pro", "incident")

    _reverse_table_order(seqscan_env, "auction_orders", ("order_id",))

    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t0 + timedelta(seconds=60))
        res = book.run_round("pro")

    assert res.expired_order_ids == ("ord-a", "ord-b", "ord-c")
    seqscan_env.assert_invariants()


@pytest.mark.parametrize("use_cursor", [False, True], ids=["no_cursor", "with_cursor"])
def test_order_ready_orders_both_forms_without_indexes(
    seqscan_env: BookEnv, use_cursor: bool
) -> None:
    """H3: both forms of ready_orders return order_id ASC even with index/bitmap
    scans disabled and auction_grants/auction_orders physically reversed."""
    book = seqscan_env.book
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-1",
        grade="pro",
        owner="seller",
        provider="p1",
        model="m1",
        limit_price=30,
        max_concurrency=20,
    )
    book.resume_offer("off-1")
    for oid in ("ord-1", "ord-2", "ord-3", "ord-4", "ord-5"):
        book.place_order(
            order_id=oid,
            grade="pro",
            owner="buyer",
            batch_id=f"b-{oid}",
            limit_price=50,
            quantity=1,
            hold_microdollars=100,
            lifetime_seconds=3600,
        )
        book.record_hold_result(oid, refused=False)
    r = book.run_round("pro")
    assert len(r.grants) == 5

    _reverse_table_order(seqscan_env, "auction_grants", ("order_id", "grant_id"))
    _reverse_table_order(seqscan_env, "auction_orders", ("order_id",))
    with seqscan_env.pool.connection() as conn, conn.transaction():
        # Refresh planner stats so an unordered GROUP BY chooses HashAggregate
        # instead of Sort+GroupAggregate (which would accidentally sort rows).
        conn.execute("ANALYZE auction_grants, auction_orders")
        if use_cursor:
            unordered = [
                row[0]
                for row in conn.execute(
                    """
                    SELECT g.order_id, o.batch_id, o.grade, COUNT(*), SUM(g.quantity), MIN(g.created_at)
                    FROM auction_grants g
                    JOIN auction_orders o ON o.order_id = g.order_id
                    WHERE g.status = 'offered' AND g.order_id > 'ord-1'
                    GROUP BY g.order_id, o.batch_id, o.grade
                    """
                ).fetchall()
            ]
        else:
            unordered = [
                row[0]
                for row in conn.execute(
                    """
                    SELECT g.order_id, o.batch_id, o.grade, COUNT(*), SUM(g.quantity), MIN(g.created_at)
                    FROM auction_grants g
                    JOIN auction_orders o ON o.order_id = g.order_id
                    WHERE g.status = 'offered'
                    GROUP BY g.order_id, o.batch_id, o.grade
                    """
                ).fetchall()
            ]
    assert unordered != sorted(unordered), (
        f"unordered grouped query unexpectedly returned sorted order: {unordered!r}"
    )

    if use_cursor:
        first = book.ready_orders(limit=1, after_order_id="ord-1")
        assert [row.order_id for row in first] == ["ord-2"]
        rest = book.ready_orders(limit=10, after_order_id="ord-1")
        assert [row.order_id for row in rest] == ["ord-2", "ord-3", "ord-4", "ord-5"]
    else:
        first = book.ready_orders(limit=1)
        assert [row.order_id for row in first] == ["ord-1"]
        all_ready = book.ready_orders(limit=10)
        assert [row.order_id for row in all_ready] == ["ord-1", "ord-2", "ord-3", "ord-4", "ord-5"]

    seqscan_env.assert_invariants()


# --- (i) Round 4: H8 survivors & H9 canonical settlement replay --------------


def test_settle_grant_one_microdollar_replay_split_and_canonical_match(env: BookEnv) -> None:
    """H8 & H9: a 1-microdollar settlement checks the split on replay (0 vs 10000
    fee_bps raises ConflictError), while replays matching canonical results
    (same weighted_tokens with different mix, or same split with different fee_bps)
    are accepted."""
    book = env.book
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-1",
        grade="pro",
        owner="seller",
        provider="p1",
        model="m1",
        limit_price=TOKENS_PER_BILLION,
        max_concurrency=4,
    )
    book.resume_offer("off-1")
    for oid in ("ord-1", "ord-2"):
        book.place_order(
            order_id=oid,
            grade="pro",
            owner="buyer",
            batch_id=f"b-{oid}",
            limit_price=TOKENS_PER_BILLION,
            quantity=1,
            hold_microdollars=1_000,
            lifetime_seconds=3600,
        )
        book.record_hold_result(oid, refused=False)

    book.run_round("pro")
    g1, g2 = book.claim_grants("gw-1", limit=2)

    # 1 cached token at price = TOKENS_PER_BILLION costs exactly 1 microdollar.
    s1 = book.settle_grant(
        g1.grant_id, "gw-1", delivered_quantity=1, input_tokens=0, output_tokens=0, cached_tokens=1, fee_bps=0
    )
    assert s1.charged_microdollars == 1
    assert split_fee(1, 0) == (1, 0) and split_fee(1, 10_000) == (0, 1)

    # Replaying 1-microdollar charge with fee_bps=10000 gives split (0, 1) != (1, 0) -> ConflictError.
    with pytest.raises(ConflictError, match="different results"):
        book.settle_grant(
            g1.grant_id,
            "gw-1",
            delivered_quantity=1,
            input_tokens=0,
            output_tokens=0,
            cached_tokens=1,
            fee_bps=10_000,
        )

    # Different fee_bps (5000) that rounds to the same split (1, 0) is accepted as a replay (H9).
    assert split_fee(1, 5_000) == (1, 0)
    assert (
        book.settle_grant(
            g1.grant_id,
            "gw-1",
            delivered_quantity=1,
            input_tokens=0,
            output_tokens=0,
            cached_tokens=1,
            fee_bps=5_000,
        )
        == s1
    )

    # Different token mix with the same weighted_tokens total (1 input == 10 cached == 10) is accepted (H9).
    s2 = book.settle_grant(
        g2.grant_id, "gw-1", delivered_quantity=1, input_tokens=1, output_tokens=0, cached_tokens=0, fee_bps=0
    )
    assert s2.weighted_tokens == 10
    assert (
        book.settle_grant(
            g2.grant_id,
            "gw-1",
            delivered_quantity=1,
            input_tokens=0,
            output_tokens=0,
            cached_tokens=10,
            fee_bps=0,
        )
        == s2
    )
    env.assert_invariants()


def test_validation_boundaries_peg_concurrency_hold_and_max_weighted_tokens(env: BookEnv) -> None:
    """H8: exact accepted/refused boundaries for _validate_peg, _validate_offer_concurrency,
    _validate_hold, and settle_grant's MAX_WEIGHTED_TOKENS check."""
    book = env.book
    book.add_grade("pro")

    # _validate_peg: 1 and MAX_PERCENT_BPS accepted; 0 and MAX_PERCENT_BPS + 1 refused.
    off_peg = book.place_offer(
        offer_id="off-peg",
        grade="pro",
        owner="seller-1",
        provider="p1",
        model="m1",
        limit_bps=MAX_PERCENT_BPS,
        max_concurrency=0,  # _validate_offer_concurrency: 0 accepted
    )
    assert off_peg.limit_bps == MAX_PERCENT_BPS
    assert off_peg.max_concurrency == 0

    off_peg = book.change_offer_limit("off-peg", limit_bps=1)
    assert off_peg.limit_bps == 1
    off_peg = book.change_offer_limit("off-peg", limit_bps=MAX_PERCENT_BPS)
    assert off_peg.limit_bps == MAX_PERCENT_BPS
    for bad_bps in (0, -1, MAX_PERCENT_BPS + 1):
        with pytest.raises(RuleError):
            book.change_offer_limit("off-peg", limit_bps=bad_bps)
        with pytest.raises(RuleError):
            book.place_offer(
                offer_id="off-bad-bps",
                grade="pro",
                owner="s",
                provider="p-bad",
                model="m-bad",
                limit_bps=bad_bps,
                max_concurrency=1,
            )

    # _validate_offer_concurrency: 0 and MAX_OFFER_CONCURRENCY accepted; -1 and +1 refused.
    off_peg = book.change_offer_capacity("off-peg", MAX_OFFER_CONCURRENCY)
    assert off_peg.max_concurrency == MAX_OFFER_CONCURRENCY
    off_peg = book.change_offer_capacity("off-peg", 0)
    assert off_peg.max_concurrency == 0
    for bad_cap in (-1, MAX_OFFER_CONCURRENCY + 1):
        with pytest.raises(RuleError):
            book.change_offer_capacity("off-peg", bad_cap)
        with pytest.raises(RuleError):
            book.place_offer(
                offer_id="off-bad-cap",
                grade="pro",
                owner="s",
                provider="p-bad",
                model="m-bad",
                limit_price=10,
                max_concurrency=bad_cap,
            )

    # _validate_hold: 0 and MAX_HOLD_MICRODOLLARS accepted; -1 and MAX_HOLD_MICRODOLLARS + 1 refused.
    o_zero = book.place_order(
        order_id="ord-hold-0",
        grade="pro",
        owner="buyer",
        batch_id="b-hold-0",
        limit_price=10,
        quantity=1,
        hold_microdollars=0,
        lifetime_seconds=60,
    )
    assert o_zero.hold_microdollars == 0
    o_max = book.place_order(
        order_id="ord-hold-max",
        grade="pro",
        owner="buyer",
        batch_id="b-hold-max",
        limit_price=10,
        quantity=1,
        hold_microdollars=MAX_HOLD_MICRODOLLARS,
        lifetime_seconds=60,
    )
    assert o_max.hold_microdollars == MAX_HOLD_MICRODOLLARS
    for bad_hold in (-1, MAX_HOLD_MICRODOLLARS + 1):
        with pytest.raises(RuleError):
            book.place_order(
                order_id="ord-hold-bad",
                grade="pro",
                owner="buyer",
                batch_id="b-hold-bad",
                limit_price=10,
                quantity=1,
                hold_microdollars=bad_hold,
                lifetime_seconds=60,
            )

    # settle_grant: exactly MAX_WEIGHTED_TOKENS accepted; MAX_WEIGHTED_TOKENS + 1 refused.
    book.place_offer(
        offer_id="off-wt",
        grade="pro",
        owner="seller-wt",
        provider="p-wt",
        model="m-wt",
        limit_price=1,
        max_concurrency=1,
    )
    book.resume_offer("off-wt")
    book.place_order(
        order_id="ord-wt",
        grade="pro",
        owner="buyer-wt",
        batch_id="b-wt",
        limit_price=1,
        quantity=1,
        hold_microdollars=1_000_000,
        lifetime_seconds=3600,
    )
    book.record_hold_result("ord-wt", refused=False)
    book.run_round("pro")
    g = book.claim_grants("gw-1", order_id="ord-wt", limit=1)[0]

    with pytest.raises(RuleError, match="weighted tokens"):
        book.settle_grant(
            g.grant_id,
            "gw-1",
            delivered_quantity=1,
            input_tokens=0,
            output_tokens=0,
            cached_tokens=MAX_WEIGHTED_TOKENS + 1,
            fee_bps=0,
        )
    settled = book.settle_grant(
        g.grant_id,
        "gw-1",
        delivered_quantity=1,
        input_tokens=0,
        output_tokens=0,
        cached_tokens=MAX_WEIGHTED_TOKENS,
        fee_bps=0,
    )
    assert settled.weighted_tokens == MAX_WEIGHTED_TOKENS
    assert settled.charged_microdollars == 1_000_000
    env.assert_invariants()


def test_offer_resume_and_suspend_replays_write_no_event_and_keep_updated_at(env: BookEnv) -> None:
    """H8: replaying resume_offer on a LIVE offer or suspend_offer on a SUSPENDED
    offer returns early without writing an event or changing updated_at."""
    book = env.book
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-1",
        grade="pro",
        owner="seller",
        provider="p1",
        model="m1",
        limit_price=30,
        max_concurrency=5,
    )

    live = book.resume_offer("off-1")
    events_after_resume = len(env.list_events())
    replayed_live = book.resume_offer("off-1")
    assert replayed_live == live
    assert replayed_live.updated_at == live.updated_at
    assert len(env.list_events()) == events_after_resume

    suspended = book.suspend_offer("off-1")
    events_after_suspend = len(env.list_events())
    replayed_suspended = book.suspend_offer("off-1")
    assert replayed_suspended == suspended
    assert replayed_suspended.updated_at == suspended.updated_at
    assert len(env.list_events()) == events_after_suspend
    env.assert_invariants()


def test_place_order_replay_succeeds_after_grade_is_halted(env: BookEnv) -> None:
    """H8: replaying an existing order after its grade is halted returns the existing
    order (or raises ConflictError on mismatch) rather than 'grade is halted'."""
    book = env.book
    book.add_grade("pro")
    params: dict[str, Any] = {
        "order_id": "ord-1",
        "grade": "pro",
        "owner": "buyer",
        "batch_id": "b-1",
        "limit_price": 50,
        "quantity": 2,
        "hold_microdollars": 500,
        "lifetime_seconds": 300,
    }
    placed = book.place_order(**params)
    book.halt_grade("pro", "incident")

    assert book.place_order(**params) == placed
    with pytest.raises(ConflictError, match="different parameters"):
        book.place_order(**(params | {"quantity": 3}))
    env.assert_invariants()


def test_halted_run_round_does_not_lock_unexpired_orders(
    env: BookEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """H8: on a halted grade, run_round uses the halted-only order query so it locks
    only expired orders and does not block on a lock held on an unexpired order."""
    book = env.book
    book.add_grade("pro")
    t0 = datetime(2030, 9, 1, 10, 0, 0, tzinfo=UTC)
    for oid, lifetime in (("ord-live", 3600), ("ord-exp", 60)):
        with monkeypatch.context() as mp:
            mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t0)
            book.place_order(
                order_id=oid,
                grade="pro",
                owner="buyer",
                batch_id=f"b-{oid}",
                limit_price=50,
                quantity=1,
                hold_microdollars=100,
                lifetime_seconds=lifetime,
            )
        book.record_hold_result(oid, refused=False)

    book.halt_grade("pro", "incident")

    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t0 + timedelta(seconds=60))
        _, results, errs = _run_nonblocking_while_held(
            env,
            blocker_setup=lambda c: c.execute(
                "SELECT 1 FROM auction_orders WHERE order_id = 'ord-live' FOR NO KEY UPDATE"
            ),
            thread_fn=lambda b: b.run_round("pro"),
            commit_blocker=False,
        )

    assert not errs
    assert len(results) == 1
    assert results[0].halted is True
    assert results[0].expired_order_ids == ("ord-exp",)
    env.assert_invariants()


def test_method_defaults_claim_renew_and_pending_outbox(
    env: BookEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """H8: pin default arguments of claim_grants(limit=1, lease_seconds=300),
    renew_lease(lease_seconds=300), and pending_ledger_instructions(limit=100)."""
    assert inspect.signature(AuctionBook.claim_grants).parameters["limit"].default == 1
    assert inspect.signature(AuctionBook.claim_grants).parameters["lease_seconds"].default == 300
    assert inspect.signature(AuctionBook.renew_lease).parameters["lease_seconds"].default == 300
    assert inspect.signature(AuctionBook.pending_ledger_instructions).parameters["limit"].default == 100

    grants = _seed_grade_with_grants(env, "pro", 2)
    book = env.book

    t_claim = datetime(2030, 9, 2, 10, 0, 0, tzinfo=UTC)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_claim)
        claimed = book.claim_grants("gw-1")
    assert len(claimed) == 1
    assert claimed[0].grant_id == grants[0].grant_id
    assert claimed[0].lease_expires_at == t_claim + timedelta(seconds=300)

    t_renew = t_claim + timedelta(seconds=10)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_renew)
        renewed = book.renew_lease(claimed[0].grant_id, "gw-1")
    assert renewed.lease_expires_at == t_renew + timedelta(seconds=300)

    # Insert 101 pending hold instructions so default limit=100 is distinguishable from 99 or 101.
    for i in range(101):
        book.place_order(
            order_id=f"ord-def-{i:03d}",
            grade="pro",
            owner="buyer",
            batch_id=f"b-def-{i:03d}",
            limit_price=50,
            quantity=1,
            hold_microdollars=100,
            lifetime_seconds=3600,
        )
    pending_default = book.pending_ledger_instructions()
    assert len(pending_default) == 100
    assert len(book.pending_ledger_instructions(limit=200)) == 101
    env.assert_invariants()


# --- (j) Mutation and edge-case pins -----------------------------------------


def test_claim_grants_by_order_id_ignores_older_settled_and_lapsed_grants(
    env: BookEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Per-order claim_grants selects only OFFERED grants even when the same order has
    strictly older SETTLED and LAPSED grants, both when offered work remains and when none is left."""
    book = env.book
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-1",
        grade="pro",
        owner="seller",
        provider="p1",
        model="m1",
        limit_price=30,
        max_concurrency=1,
    )
    book.resume_offer("off-1")

    t0 = datetime(2030, 10, 1, 10, 0, 0, tzinfo=UTC)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t0)
        book.place_order(
            order_id="ord-1",
            grade="pro",
            owner="buyer",
            batch_id="b-1",
            limit_price=50,
            quantity=3,
            hold_microdollars=1_000,
            lifetime_seconds=3600,
        )
    book.record_hold_result("ord-1", refused=False)

    # Round 1 at t1 -> g_settled (SETTLED).
    t1 = t0 + timedelta(seconds=10)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t1)
        g_settled = book.run_round("pro").grants[0]
        book.claim_grants("gw-1", order_id="ord-1", limit=1)
    book.settle_grant(g_settled.grant_id, "gw-1", delivered_quantity=1, input_tokens=0, output_tokens=0, fee_bps=0)

    # Round 2 at t2 -> g_lapsed (LAPSED).
    t2 = t1 + timedelta(seconds=10)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t2)
        g_lapsed = book.run_round("pro").grants[0]
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t2 + timedelta(seconds=120))
        lapsed = book.lapse_grants(offered_max_age_seconds=60)
    assert [g.grant_id for g in lapsed.grants] == [g_lapsed.grant_id]

    # Round 3 at t3 -> g_offered (OFFERED, newer than both SETTLED and LAPSED grants).
    t3 = t2 + timedelta(seconds=130)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t3)
        g_offered = book.run_round("pro").grants[0]
    assert g_settled.created_at < g_lapsed.created_at < g_offered.created_at

    # With offered work present: claims only g_offered and leaves SETTLED/LAPSED untouched.
    claimed = book.claim_grants("gw-1", order_id="ord-1", limit=5)
    assert [g.grant_id for g in claimed] == [g_offered.grant_id]
    assert claimed[0].status is GrantStatus.CLAIMED
    assert book.get_grant(g_settled.grant_id).status is GrantStatus.SETTLED  # type: ignore[union-attr]
    assert book.get_grant(g_lapsed.grant_id).status is GrantStatus.LAPSED  # type: ignore[union-attr]

    # With no offered work left (only SETTLED, LAPSED, and CLAIMED): returns ().
    assert book.claim_grants("gw-1", order_id="ord-1", limit=5) == ()

    # After settling g_offered as well (only SETTLED and LAPSED rows remain): still returns ().
    book.settle_grant(g_offered.grant_id, "gw-1", delivered_quantity=1, input_tokens=0, output_tokens=0, fee_bps=0)
    assert book.claim_grants("gw-1", order_id="ord-1", limit=5) == ()

    env.assert_invariants()


def test_lapse_grants_final_release_subtracts_prior_settled_charge(
    env: BookEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When lapse_grants closes the last active grant of a canceled order that already
    has a positive settled charge, the release row equals hold minus charged_microdollars."""
    book = env.book
    book.add_grade("pro")
    for idx in (1, 2):
        book.place_offer(
            offer_id=f"off-{idx}",
            grade="pro",
            owner=f"seller-{idx}",
            provider=f"p-{idx}",
            model=f"m-{idx}",
            limit_price=TOKENS_PER_BILLION,
            max_concurrency=1,
        )
        book.resume_offer(f"off-{idx}")

    t0 = datetime(2030, 10, 2, 10, 0, 0, tzinfo=UTC)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t0)
        book.place_order(
            order_id="ord-1",
            grade="pro",
            owner="buyer",
            batch_id="b-1",
            limit_price=TOKENS_PER_BILLION,
            quantity=2,
            hold_microdollars=1_000,
            lifetime_seconds=3600,
        )
    book.record_hold_result("ord-1", refused=False)

    t1 = t0 + timedelta(seconds=10)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t1)
        rnd = book.run_round("pro")
    assert len(rnd.grants) == 2
    g1, g2 = rnd.grants

    # Claim and settle g1 with a positive charge of 250 microdollars.
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t1 + timedelta(seconds=5))
        claimed_1 = book.claim_grants("gw-1", order_id="ord-1", limit=1)[0]
    assert claimed_1.grant_id == g1.grant_id
    settled_1 = book.settle_grant(
        g1.grant_id, "gw-1", delivered_quantity=1, input_tokens=0, output_tokens=0, cached_tokens=250, fee_bps=1000
    )
    assert settled_1.charged_microdollars == 250

    # Cancel ord-1 while g2 is still offered (not final yet, no release yet).
    canceled = book.cancel_order("ord-1")
    assert canceled.state == OrderState(OrderStatus.CANCELED, 2, 0, 1, 1)
    assert not canceled.state.is_final
    assert [row.kind for row in book.list_order_outbox("ord-1")] == [OutboxKind.HOLD, OutboxKind.CHARGE]

    # Lapse g2 -> ord-1 becomes final and its release equals hold - 250.
    t_lapse = t1 + timedelta(seconds=120)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_lapse)
        lapsed = book.lapse_grants(offered_max_age_seconds=60)
    assert [g.grant_id for g in lapsed.grants] == [g2.grant_id]
    assert lapsed.has_more is False

    final_ord = book.get_order("ord-1")
    assert final_ord is not None
    assert final_ord.state == OrderState(OrderStatus.CANCELED, 2, 0, 0, 1)
    assert final_ord.state.is_final
    assert final_ord.charged_microdollars == 250

    outbox = book.list_order_outbox("ord-1")
    assert [row.kind for row in outbox] == [OutboxKind.HOLD, OutboxKind.CHARGE, OutboxKind.RELEASE]
    assert outbox[2].amount_microdollars == 1_000 - 250
    env.assert_invariants()


@pytest.mark.parametrize("mode", ["unfiltered", "grade", "order"])
def test_claim_grants_multi_row_returns_created_at_then_grant_id_order_after_reverse(
    seqscan_env: BookEnv, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """A single claim_grants call taking several grants returns them in (created_at, grant_id)
    ascending order even when index scans are disabled and physical heap order is reversed."""
    book = seqscan_env.book
    book.add_grade("g1")
    book.add_grade("g2")
    for g in ("g1", "g2"):
        for idx in (1, 2):
            book.place_offer(
                offer_id=f"off-{g}-{idx}",
                grade=g,
                owner=f"seller-{g}-{idx}",
                provider=f"p-{g}-{idx}",
                model=f"m-{g}-{idx}",
                limit_price=30,
                max_concurrency=2,
            )
            book.resume_offer(f"off-{g}-{idx}")

    t0 = datetime(2030, 10, 3, 10, 0, 0, tzinfo=UTC)
    for oid, g, qty in (("ord-1", "g1", 5), ("ord-2", "g2", 1)):
        with monkeypatch.context() as mp:
            mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t0)
            book.place_order(
                order_id=oid,
                grade=g,
                owner="buyer",
                batch_id=f"b-{oid}",
                limit_price=50,
                quantity=qty,
                hold_microdollars=1_000,
                lifetime_seconds=3600,
            )
        book.record_hold_result(oid, refused=False)

    t1 = t0 + timedelta(seconds=10)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t1)
        r1 = book.run_round("g1")
    assert len(r1.grants) == 2

    book.change_offer_capacity("off-g1-1", 4)
    t2 = t1 + timedelta(seconds=10)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t2)
        r2 = book.run_round("g1")
    assert len(r2.grants) == 1

    t3 = t2 + timedelta(seconds=10)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t3)
        r_g2 = book.run_round("g2")
    assert len(r_g2.grants) == 1

    g_a, g_b, g_c, g_other = r1.grants[0], r1.grants[1], r2.grants[0], r_g2.grants[0]
    assert g_a.created_at == g_b.created_at < g_c.created_at < g_other.created_at
    assert g_a.grant_id < g_b.grant_id < g_c.grant_id < g_other.grant_id

    _reverse_table_order(seqscan_env, "auction_grants", ("created_at", "grant_id"))

    if mode == "unfiltered":
        expected = [g_a.grant_id, g_b.grant_id, g_c.grant_id, g_other.grant_id]
        claimed = book.claim_grants("gw-1", limit=10)
    elif mode == "grade":
        expected = [g_a.grant_id, g_b.grant_id, g_c.grant_id]
        claimed = book.claim_grants("gw-1", grade="g1", limit=10)
    else:
        expected = [g_a.grant_id, g_b.grant_id, g_c.grant_id]
        claimed = book.claim_grants("gw-1", order_id="ord-1", limit=10)

    assert [g.grant_id for g in claimed] == expected
    claimed_events = [e[5] for e in seqscan_env.list_events() if e[0] == "grant_claimed"]
    assert claimed_events == expected
    seqscan_env.assert_invariants()


def test_settle_grant_refuses_cumulative_charge_exceeding_hold(env: BookEnv) -> None:
    """Two grants whose individual charges each fit inside the order's hold but whose sum
    exceeds it: the second settle raises RuleError and leaves that grant CLAIMED."""
    book = env.book
    book.add_grade("pro")
    for idx in (1, 2):
        book.place_offer(
            offer_id=f"off-{idx}",
            grade="pro",
            owner=f"seller-{idx}",
            provider=f"p-{idx}",
            model=f"m-{idx}",
            limit_price=TOKENS_PER_BILLION,
            max_concurrency=1,
        )
        book.resume_offer(f"off-{idx}")

    book.place_order(
        order_id="ord-1",
        grade="pro",
        owner="buyer",
        batch_id="b-1",
        limit_price=TOKENS_PER_BILLION,
        quantity=2,
        hold_microdollars=150,
        lifetime_seconds=3600,
    )
    book.record_hold_result("ord-1", refused=False)
    rnd = book.run_round("pro")
    assert len(rnd.grants) == 2

    g1, g2 = book.claim_grants("gw-1", limit=2)
    s1 = book.settle_grant(
        g1.grant_id, "gw-1", delivered_quantity=1, input_tokens=0, output_tokens=0, cached_tokens=100, fee_bps=0
    )
    assert s1.charged_microdollars == 100

    # Second charge is 100 (<= 150 alone), but cumulative 200 > 150 hold.
    with pytest.raises(RuleError, match="remaining hold"):
        book.settle_grant(
            g2.grant_id, "gw-1", delivered_quantity=1, input_tokens=0, output_tokens=0, cached_tokens=100, fee_bps=0
        )

    g2_after = book.get_grant(g2.grant_id)
    assert g2_after is not None
    assert g2_after.status is GrantStatus.CLAIMED
    assert g2_after.delivered_quantity == 0
    assert g2_after.charged_microdollars == 0

    ord_after = book.get_order("ord-1")
    assert ord_after is not None
    assert ord_after.charged_microdollars == 100
    assert ord_after.state == OrderState(OrderStatus.FILLED, 2, 0, 1, 1)
    env.assert_invariants()


def test_run_round_clears_when_demand_equals_max_round_total(env: BookEnv) -> None:
    """Total demand exactly equal to max_round_total clears rather than being refused."""
    small_book = AuctionBook(env.pool, max_round_total=10)
    small_book.add_grade("pro")
    small_book.place_offer(
        offer_id="off-1",
        grade="pro",
        owner="seller",
        provider="p1",
        model="m1",
        limit_price=30,
        max_concurrency=8,
    )
    small_book.resume_offer("off-1")

    for oid, qty in (("ord-1", 6), ("ord-2", 4)):
        small_book.place_order(
            order_id=oid,
            grade="pro",
            owner="buyer",
            batch_id=f"b-{oid}",
            limit_price=50,
            quantity=qty,
            hold_microdollars=1_000,
            lifetime_seconds=3600,
        )
        small_book.record_hold_result(oid, refused=False)

    res = small_book.run_round("pro")
    assert res.round is not None
    assert not res.refused
    assert res.refused_reason is None
    assert res.round.volume == 8
    assert res.round.demand_at_price == 10
    assert res.round.supply_at_price == 8
    assert sum(g.quantity for g in res.grants) == 8
    env.assert_invariants()


def test_lift_offer_suspension_refuses_withdrawn_offer_as_non_revivable(env: BookEnv) -> None:
    """lift_offer_suspension rejects a WITHDRAWN offer via its withdrawn guard (cannot be revived),
    whether withdrawn from paused or after a suspension."""
    book = env.book
    book.add_grade("pro")
    for idx in (1, 2):
        book.place_offer(
            offer_id=f"off-{idx}",
            grade="pro",
            owner=f"seller-{idx}",
            provider=f"p-{idx}",
            model=f"m-{idx}",
            limit_price=30,
            max_concurrency=2,
        )
    book.withdraw_offer("off-1")
    book.suspend_offer("off-2")
    book.withdraw_offer("off-2")

    for oid in ("off-1", "off-2"):
        with pytest.raises(RuleError, match=rf"withdrawn offer '{oid}' cannot be revived"):
            book.lift_offer_suspension(oid)
        off = book.get_offer(oid)
        assert off is not None and off.status is OfferStatus.WITHDRAWN
    env.assert_invariants()


def test_run_round_backward_clock_and_once_per_minute_precedence(
    env: BookEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pin precedence between backward-clock ConflictError, once_per_minute too_soon
    refusal, expiry, and the halted exemption in run_round."""
    book = env.book
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-1",
        grade="pro",
        owner="seller",
        provider="p1",
        model="m1",
        limit_price=30,
        max_concurrency=5,
    )
    book.resume_offer("off-1")

    # Place an order at 11:59:30 expiring at 12:00:30 (alive at 12:00:10, expired by 12:00:46).
    t_place = datetime(2030, 10, 4, 11, 59, 30, tzinfo=UTC)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_place)
        book.place_order(
            order_id="ord-exp",
            grade="pro",
            owner="buyer",
            batch_id="b-exp",
            limit_price=20,
            quantity=1,
            hold_microdollars=100,
            lifetime_seconds=60,
        )
    book.record_hold_result("ord-exp", refused=False)

    t_clear1 = datetime(2030, 10, 4, 12, 0, 10, tzinfo=UTC)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_clear1)
        r1 = book.run_round("pro", once_per_minute=True)
    assert r1.round is not None and r1.round.cleared_at == t_clear1
    assert r1.expired_order_ids == ()

    counts_before = _table_row_counts(env.pool)

    # 1. Clock strictly behind or equal to last_cleared_at raises ConflictError BEFORE too_soon.
    for t_back in (t_clear1 - timedelta(seconds=10), t_clear1 - timedelta(microseconds=1), t_clear1):
        with monkeypatch.context() as mp:
            mp.setattr(book_mod, "_clock_timestamp", lambda _conn, t=t_back: t)
            with pytest.raises(ConflictError, match="last_cleared_at"):
                book.run_round("pro", once_per_minute=True)
    assert _table_row_counts(env.pool) == counts_before

    # 2. Clock later in the same UTC minute returns too_soon=True at both edges and writes/expires nothing.
    for t_inside in (
        t_clear1 + timedelta(microseconds=1),
        datetime(2030, 10, 4, 12, 0, 46, tzinfo=UTC),
        datetime(2030, 10, 4, 12, 0, 59, 999_999, tzinfo=UTC),
    ):
        with monkeypatch.context() as mp:
            mp.setattr(book_mod, "_clock_timestamp", lambda _conn, t=t_inside: t)
            res = book.run_round("pro", once_per_minute=True)
        assert res.round is None
        assert res.too_soon is True
        assert res.refused is True
        assert res.expired_order_ids == ()
    assert _table_row_counts(env.pool) == counts_before

    # 3. Clock at start of next UTC minute clears and expires ord-exp.
    t_clear2 = datetime(2030, 10, 4, 12, 1, 0, 0, tzinfo=UTC)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_clear2)
        r2 = book.run_round("pro", once_per_minute=True)
    assert r2.round is not None and r2.round.cleared_at == t_clear2
    assert r2.too_soon is False
    assert r2.expired_order_ids == ("ord-exp",)

    # 4. Halted grade bypasses BOTH backward-clock ConflictError and once_per_minute, and still expires.
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_place)
        book.place_order(
            order_id="ord-halted",
            grade="pro",
            owner="buyer",
            batch_id="b-halted",
            limit_price=20,
            quantity=1,
            hold_microdollars=100,
            lifetime_seconds=60,
        )
    book.record_hold_result("ord-halted", refused=False)
    book.halt_grade("pro", "incident")
    # t_halted_back is strictly behind last_cleared_at (t_clear2 = 12:01:00), yet >= ord-halted's deadline (12:00:30).
    t_halted_back = datetime(2030, 10, 4, 12, 0, 45, tzinfo=UTC)
    assert t_halted_back < t_clear2
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_halted_back)
        r_halted = book.run_round("pro", once_per_minute=True)
    assert r_halted.halted is True
    assert r_halted.too_soon is False
    assert r_halted.refused is False
    assert r_halted.round is None
    assert r_halted.expired_order_ids == ("ord-halted",)
    env.assert_invariants()


@pytest.mark.parametrize("grade_filter", [None, "pro"], ids=["unfiltered", "grade_filtered"])
def test_lapse_grants_has_more_probe_has_no_order_by_or_sort(
    env: BookEnv, monkeypatch: pytest.MonkeyPatch, grade_filter: str | None
) -> None:
    """The has_more existence probe in lapse_grants splits into claimed-then-offered
    index-ordered existence queries (never ORDER BY grant_id or a single OR), short-
    circuits when an expired claimed grant exists, and does not sort."""
    grants = _seed_grade_with_grants(env, "pro", 3)
    if grade_filter is not None:
        _seed_other_grade_eligible_grants(env, grade="other")

    rec_pool = _ExplainPool(env.pool)
    rec_book = AuctionBook(rec_pool)  # type: ignore[arg-type]

    t_sweep = grants[-1].created_at + timedelta(seconds=120)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_sweep)
        res = rec_book.lapse_grants(offered_max_age_seconds=60, grade=grade_filter, limit=1)
    assert len(res.grants) == 1
    assert res.has_more is True

    probe_queries = [(q, p) for q, p in rec_pool.recorded if q.lstrip().startswith("SELECT 1")]
    assert len(probe_queries) == 2, f"expected claimed then offered probes, got {len(probe_queries)}"
    claimed_sql, claimed_params = probe_queries[0]
    offered_sql, offered_params = probe_queries[1]
    claimed_norm = " ".join(claimed_sql.split()).upper()
    offered_norm = " ".join(offered_sql.split()).upper()

    for label, norm_sql in (("claimed", claimed_norm), ("offered", offered_norm)):
        assert " OR " not in norm_sql, f"{label} probe combines conditions with OR:\n{norm_sql}"
        assert "ORDER BY GRANT_ID" not in norm_sql, f"{label} probe orders by grant_id:\n{norm_sql}"
        assert "FOR UPDATE SKIP LOCKED LIMIT 1" in norm_sql, f"{label} probe missing SKIP LOCKED LIMIT 1:\n{norm_sql}"

    assert "STATUS = 'CLAIMED'" in claimed_norm
    assert "STATUS = 'OFFERED'" in offered_norm
    if grade_filter is None:
        assert "ORDER BY LEASE_EXPIRES_AT ASC" in claimed_norm
        assert "ORDER BY CREATED_AT ASC" in offered_norm
    else:
        assert "GRADE >= %S AND GRADE <= %S" in claimed_norm
        assert "ORDER BY GRADE, LEASE_EXPIRES_AT ASC" in claimed_norm
        assert "GRADE >= %S AND GRADE <= %S" in offered_norm
        assert "ORDER BY GRADE, CREATED_AT ASC" in offered_norm

    with env.pool.connection() as conn, conn.transaction():
        offered_plan = "\n".join(
            row[0] for row in conn.execute(f"EXPLAIN {offered_sql}", offered_params).fetchall()
        )
    assert "Sort" not in offered_plan, f"offered existence probe added a Sort:\n{offered_plan}"

    # Short-circuit check: claim the last remaining grant and expire its lease so the
    # first (claimed) probe finds it and the second (offered) probe never runs.
    remaining_pro = sorted(g.grant_id for g in grants if g.grant_id != res.grants[0].grant_id)
    assert len(remaining_pro) == 2
    claimed_last = env.book.claim_grants("gw-probe", order_id=grants[2].order_id, limit=1, lease_seconds=60)
    assert [g.grant_id for g in claimed_last] == [remaining_pro[1]]
    env.expire_grant_lease(remaining_pro[1], now=t_sweep)

    rec_pool.recorded.clear()
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_sweep)
        res2 = rec_book.lapse_grants(offered_max_age_seconds=60, grade=grade_filter, limit=1)
    assert [g.grant_id for g in res2.grants] == [remaining_pro[0]]
    assert res2.has_more is True

    short_probes = [(q, p) for q, p in rec_pool.recorded if q.lstrip().startswith("SELECT 1")]
    assert len(short_probes) == 1, f"claimed probe did not short-circuit: {len(short_probes)} probes ran"
    short_sql, short_params = short_probes[0]
    assert "STATUS = 'CLAIMED'" in " ".join(short_sql.split()).upper()
    with env.pool.connection() as conn, conn.transaction():
        claimed_plan = "\n".join(
            row[0] for row in conn.execute(f"EXPLAIN {short_sql}", short_params).fetchall()
        )
    assert "Sort" not in claimed_plan, f"claimed existence probe added a Sort:\n{claimed_plan}"
    env.assert_invariants()


def test_halt_grade_is_idempotent_keeps_first_reason_and_writes_no_second_event(env: BookEnv) -> None:
    """Calling halt_grade on an already-halted grade keeps the first halt's reason
    and writes no second grade_halted event (even when the first reason was empty)."""
    book = env.book
    book.add_grade("pro")
    first = book.halt_grade("pro", "first-reason")
    second = book.halt_grade("pro", "second-reason")
    assert first == Grade("pro", True, "first-reason", None)
    assert second == first
    assert book.get_grade("pro") == first
    pro_halt_events = [e for e in env.list_events() if e[0] == "grade_halted" and e[1] == "pro"]
    assert len(pro_halt_events) == 1
    assert pro_halt_events[0][6] == {"reason": "first-reason"}

    book.add_grade("empty-first")
    first_empty = book.halt_grade("empty-first", "")
    second_non_empty = book.halt_grade("empty-first", "later-reason")
    assert first_empty == Grade("empty-first", True, "", None)
    assert second_non_empty == first_empty
    assert book.get_grade("empty-first") == first_empty
    empty_halt_events = [e for e in env.list_events() if e[0] == "grade_halted" and e[1] == "empty-first"]
    assert len(empty_halt_events) == 1
    assert empty_halt_events[0][6] == {"reason": ""}
    env.assert_invariants()


def test_resume_grade_on_unhalted_grade_does_nothing(env: BookEnv) -> None:
    """Calling resume_grade on a grade that is not halted (never halted or already
    resumed) returns it unchanged and writes no grade_resumed event."""
    book = env.book
    book.add_grade("pro")

    # Never halted: resume_grade is a no-op and writes no event.
    before_events = env.list_events()
    assert book.resume_grade("pro") == Grade("pro", False, "", None)
    assert env.list_events() == before_events

    # Halt then resume twice: only one grade_resumed event is written.
    book.halt_grade("pro", "incident")
    resumed_once = book.resume_grade("pro")
    assert resumed_once == Grade("pro", False, "", None)
    events_after_first = env.list_events()
    assert len([e for e in events_after_first if e[0] == "grade_resumed"]) == 1

    resumed_twice = book.resume_grade("pro")
    assert resumed_twice == resumed_once
    assert env.list_events() == events_after_first
    env.assert_invariants()


def test_max_offered_age_seconds_constant_and_settle_delivered_quantity_upper_bound() -> None:
    """MAX_OFFERED_AGE_SECONDS equals 31 days and settle_grant refuses delivered_quantity
    above min(MAX_ORDER_REQUESTS, MAX_OFFER_CONCURRENCY) before touching SQL."""
    assert MAX_OFFERED_AGE_SECONDS == 31 * 24 * 3600

    max_delivered = min(MAX_ORDER_REQUESTS, MAX_OFFER_CONCURRENCY)
    assert max_delivered == 1_000_000
    with pytest.raises(RuleError):
        _NO_SQL_BOOK.settle_grant(
            "gr-1",
            "gw-1",
            delivered_quantity=max_delivered + 1,
            input_tokens=0,
            output_tokens=0,
            fee_bps=0,
        )
    # Control: exact upper bound passes validation and reaches SQL.
    with pytest.raises(AssertionError, match="SQL"):
        _NO_SQL_BOOK.settle_grant(
            "gr-1",
            "gw-1",
            delivered_quantity=max_delivered,
            input_tokens=0,
            output_tokens=0,
            fee_bps=0,
        )


def test_lapse_grants_release_row_created_at_matches_lapse_clock(
    env: BookEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A release row written by lapse_grants is stamped with the sweep's clock_timestamp."""
    book = env.book
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-1",
        grade="pro",
        owner="seller",
        provider="p1",
        model="m1",
        limit_price=30,
        max_concurrency=2,
    )
    book.resume_offer("off-1")
    book.place_order(
        order_id="ord-1",
        grade="pro",
        owner="buyer",
        batch_id="b-1",
        limit_price=50,
        quantity=1,
        hold_microdollars=500,
        lifetime_seconds=3600,
    )
    book.record_hold_result("ord-1", refused=False)
    r = book.run_round("pro")
    assert len(r.grants) == 1
    grant_id = r.grants[0].grant_id

    # Cancel while the grant is still offered so the order waits for lapse to become final.
    book.cancel_order("ord-1")
    assert [row.kind for row in book.list_order_outbox("ord-1")] == [OutboxKind.HOLD]

    t_lapse = datetime(2035, 3, 15, 9, 30, 0, tzinfo=UTC)
    env.age_offered_grant(grant_id, age_seconds=120, now=t_lapse)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_lapse)
        res = book.lapse_grants(offered_max_age_seconds=60)
    assert [g.grant_id for g in res.grants] == [grant_id]

    outbox = book.list_order_outbox("ord-1")
    assert [row.kind for row in outbox] == [OutboxKind.HOLD, OutboxKind.RELEASE]
    assert outbox[1].created_at == t_lapse
    env.assert_invariants()


# --- Settlements with delivered requests and no tokens ------------------------


def _one_claimed_grant(book: AuctionBook, *, quantity: int, hold_microdollars: int = 1_000) -> Grant:
    """One live offer, one funded order of ``quantity`` requests, one claimed grant for all of it."""
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-1",
        grade="pro",
        owner="seller",
        provider="p1",
        model="m1",
        limit_price=100_000_000,
        max_concurrency=quantity,
    )
    book.resume_offer("off-1")
    book.place_order(
        order_id="ord-1",
        grade="pro",
        owner="buyer",
        batch_id="b-1",
        limit_price=100_000_000,
        quantity=quantity,
        hold_microdollars=hold_microdollars,
        lifetime_seconds=3600,
    )
    book.record_hold_result("ord-1", refused=False)
    book.run_round("pro")
    (grant,) = book.claim_grants("gw-1", limit=10)
    assert grant.quantity == quantity
    return grant


def test_settling_delivered_requests_with_no_tokens_charges_nothing_and_releases_the_whole_hold(
    env: BookEnv,
) -> None:
    """Requests a provider refused as invalid are delivered work with no tokens.

    The settlement is accepted, the delivered requests are done, the charge is
    zero and no charge row is written; the order, now final, releases its whole
    hold; a replay returns the same grant and writes nothing.
    """
    book = env.book
    grant = _one_claimed_grant(book, quantity=3)

    settled = book.settle_grant(
        grant.grant_id, "gw-1", delivered_quantity=3, input_tokens=0, output_tokens=0, cached_tokens=0, fee_bps=550
    )

    assert settled.status is GrantStatus.SETTLED
    assert (settled.delivered_quantity, settled.weighted_tokens, settled.charged_microdollars) == (3, 0, 0)
    order = book.get_order("ord-1")
    assert order is not None
    assert order.state.status is OrderStatus.FILLED
    assert (order.state.open, order.state.granted, order.state.done) == (0, 0, 3)
    assert order.charged_microdollars == 0
    outbox = book.list_order_outbox("ord-1")
    assert [(row.kind, row.amount_microdollars, row.idempotency_key) for row in outbox] == [
        (OutboxKind.HOLD, 1_000, "hold:ord-1"),
        (OutboxKind.RELEASE, 1_000, "release:ord-1"),
    ]

    replay = book.settle_grant(
        grant.grant_id, "gw-1", delivered_quantity=3, input_tokens=0, output_tokens=0, cached_tokens=0, fee_bps=550
    )
    assert replay == settled
    # A zero charge has no split to compare, so another fee is the same settlement.
    assert (
        book.settle_grant(grant.grant_id, "gw-1", delivered_quantity=3, input_tokens=0, output_tokens=0, fee_bps=0)
        == settled
    )
    assert book.list_order_outbox("ord-1") == outbox
    with pytest.raises(ConflictError, match="different results"):
        book.settle_grant(grant.grant_id, "gw-1", delivered_quantity=2, input_tokens=0, output_tokens=0, fee_bps=550)
    with pytest.raises(ConflictError, match="different results"):
        book.settle_grant(grant.grant_id, "gw-1", delivered_quantity=3, input_tokens=1, output_tokens=0, fee_bps=550)
    env.assert_invariants()


def test_settling_part_of_a_grant_with_no_tokens_hands_the_rest_back_and_charges_nothing(env: BookEnv) -> None:
    """Two of three requests delivered with no tokens: two are done, one is open again, nothing is owed."""
    book = env.book
    grant = _one_claimed_grant(book, quantity=3)

    settled = book.settle_grant(
        grant.grant_id, "gw-1", delivered_quantity=2, input_tokens=0, output_tokens=0, fee_bps=550
    )

    assert (settled.delivered_quantity, settled.weighted_tokens, settled.charged_microdollars) == (2, 0, 0)
    order = book.get_order("ord-1")
    assert order is not None
    assert order.state.status is OrderStatus.PARTIALLY_FILLED
    assert (order.state.open, order.state.granted, order.state.done) == (1, 0, 2)
    assert order.charged_microdollars == 0
    # The order is not final, so the hold is still its only instruction.
    assert [row.kind for row in book.list_order_outbox("ord-1")] == [OutboxKind.HOLD]
    offer = book.get_offer("off-1")
    assert offer is not None
    assert offer.in_flight == 0
    env.assert_invariants()


# --- A grant's id --------------------------------------------------------------


def test_a_grant_id_is_its_round_number_its_fill_number_and_a_random_part(
    env: BookEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The two numbers repeat if the database is restored to an earlier moment; the last part does not.

    The credit ledger remembers a grant's payment by the grant's id for ever,
    so the last part comes from the system's strong random source, sixteen bytes
    for each grant.
    """
    asked: list[int] = []
    parts = iter(["0123456789abcdef" * 2, "fedcba9876543210" * 2])

    def known_token_hex(nbytes: int) -> str:
        asked.append(nbytes)
        return next(parts)

    monkeypatch.setattr(book_mod.secrets, "token_hex", known_token_hex)
    book = env.book
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-1",
        grade="pro",
        owner="seller",
        provider="p1",
        model="m1",
        limit_price=100_000_000,
        max_concurrency=4,
    )
    book.resume_offer("off-1")
    for n in (1, 2):
        book.place_order(
            order_id=f"ord-{n}",
            grade="pro",
            owner="buyer",
            batch_id=f"b-{n}",
            limit_price=100_000_000,
            quantity=1,
            hold_microdollars=1_000,
            lifetime_seconds=3600,
        )
        book.record_hold_result(f"ord-{n}", refused=False)

    result = book.run_round("pro")

    assert result.round is not None
    numbered = f"grant-{result.round.clear_id:019d}-"
    ids = sorted(grant.grant_id for grant in result.grants)
    # Each fill's id carries the random value asked for it, in fill order.
    assert ids == [
        numbered + "0000000-" + "0123456789abcdef" * 2,
        numbered + "0000001-" + "fedcba9876543210" * 2,
    ]
    for grant_id in ids:
        assert re.fullmatch(r"grant-\d{19}-\d{7}-[0-9a-f]{32}", grant_id)
        assert len(grant_id) == 66
    assert asked == [16, 16]
    # The ids the round returned are the ones the book stored.
    assert sorted(grant.grant_id for grant in book.claim_grants("gw-1", limit=10)) == ids
    env.assert_invariants()


# --- Grade-filtered claim index and behaviour ----------------------------------


def test_claim_grants_plans_use_claim_indexes_without_seq_scan(env: BookEnv) -> None:
    """With several thousand offered grants in one grade and none in another,
    grade-filtered claims (empty and busy grades), unfiltered claims, and
    per-order claims each use their dedicated partial index without a
    sequential scan of auction_grants."""
    book = env.book
    book.add_grade("busy")
    book.add_grade("quiet")
    book.place_offer(
        offer_id="off-busy",
        grade="busy",
        owner="seller",
        provider="p1",
        model="m1",
        limit_price=30,
        max_concurrency=MAX_OFFER_CONCURRENCY,
    )
    book.resume_offer("off-busy")

    n_grants = 4_000
    base_ts = datetime(2030, 7, 3, 12, 0, 0, tzinfo=UTC)
    with env.pool.connection() as conn, conn.transaction():
        clear_row = conn.execute(
            """
            INSERT INTO auction_clears (
                grade, cleared_at, index_level, price, volume, demand_at_price, supply_at_price
            )
            VALUES ('busy', %s, NULL, 30, %s, %s, %s)
            RETURNING clear_id
            """,
            [base_ts, n_grants, n_grants, n_grants],
        ).fetchone()
        assert clear_row is not None
        clear_id = int(clear_row[0])

        conn.execute(
            """
            INSERT INTO auction_orders (
                order_id, grade, owner, batch_id, status, limit_price, deadline, on_deadline,
                quantity, open_quantity, granted_quantity, done_quantity,
                hold_microdollars, charged_microdollars, created_at, updated_at
            )
            SELECT
                'o-' || lpad(i::text, 5, '0'),
                'busy',
                'buyer',
                'b-' || lpad(i::text, 5, '0'),
                'filled',
                50,
                %s + interval '1 hour',
                'spot',
                1,
                0,
                1,
                0,
                100,
                0,
                %s,
                %s
            FROM generate_series(1, %s) AS s(i)
            """,
            [base_ts, base_ts, base_ts, n_grants],
        )
        conn.execute(
            """
            INSERT INTO auction_grants (
                grant_id, clear_id, grade, order_id, buyer, offer_id, seller,
                quantity, price, status, claimed_by, lease_expires_at,
                delivered_quantity, weighted_tokens, charged_microdollars,
                created_at, updated_at
            )
            SELECT
                'g-' || lpad(i::text, 5, '0'),
                %s,
                'busy',
                'o-' || lpad(i::text, 5, '0'),
                'buyer',
                'off-busy',
                'seller',
                1,
                30,
                'offered',
                NULL,
                NULL,
                0,
                0,
                0,
                %s + (i * interval '1 millisecond'),
                %s
            FROM generate_series(1, %s) AS s(i)
            """,
            [clear_id, base_ts, base_ts, n_grants],
        )
        conn.execute("UPDATE auction_offers SET in_flight = %s WHERE offer_id = 'off-busy'", [n_grants])
        conn.execute("ANALYZE auction_orders, auction_grants")

    rec_pool = _ExplainPool(env.pool)
    rec_book = AuctionBook(rec_pool)  # type: ignore[arg-type]

    cases: list[tuple[str, Callable[[], tuple[Grant, ...]], list[str], str]] = [
        (
            "claim_grants(grade='quiet', limit=5)",
            lambda: rec_book.claim_grants("gw-1", grade="quiet", limit=5),
            [],
            "auction_grants_to_claim_by_grade",
        ),
        (
            "claim_grants(grade='busy', limit=5)",
            lambda: rec_book.claim_grants("gw-1", grade="busy", limit=5),
            [f"g-{i:05d}" for i in range(1, 6)],
            "auction_grants_to_claim_by_grade",
        ),
        (
            "claim_grants(unfiltered, limit=5)",
            lambda: rec_book.claim_grants("gw-1", limit=5),
            [f"g-{i:05d}" for i in range(6, 11)],
            "auction_grants_to_claim",
        ),
        (
            "claim_grants(order_id='o-02000', limit=5)",
            lambda: rec_book.claim_grants("gw-1", order_id="o-02000", limit=5),
            ["g-02000"],
            "auction_grants_offered_by_order",
        ),
    ]

    for label, fn, expected_ids, expected_index in cases:
        got = fn()
        assert [g.grant_id for g in got] == expected_ids

        grant_selects = [(q, p) for q, p in rec_pool.recorded if "FROM auction_grants" in q]
        assert len(grant_selects) == 1, f"{label} recorded {len(grant_selects)} auction_grants SELECTs"
        sql_text, sql_params = grant_selects[0]
        rec_pool.recorded.clear()

        plans = _explain_custom_and_generic(env.pool, sql_text, sql_params)
        for plan_kind, (plan, plan_root) in plans.items():
            print(f"\n=== EXPLAIN ({plan_kind}) {label} ===\n{plan}")
            assert "Seq Scan on auction_grants" not in plan, (
                f"{label} ({plan_kind}) seq-scanned auction_grants:\n{plan}"
            )
            assert "Sort" not in plan, f"{label} ({plan_kind}) added a Sort:\n{plan}"
            assert re.search(rf"\b{expected_index}\b", plan), (
                f"{label} ({plan_kind}) did not use {expected_index}:\n{plan}"
            )
            assert _rows_removed_by_filter(plan_root) == 0, (
                f"{label} ({plan_kind}) removed rows by filter:\n{plan}"
            )
            assert "Rows Removed by Filter" not in plan, (
                f"{label} ({plan_kind}) removed rows by filter:\n{plan}"
            )
            if "quiet" in label:
                grant_nodes = [
                    n for n in _walk_plan_nodes(plan_root) if n.get("Relation Name") == "auction_grants"
                ]
                assert grant_nodes, f"{label} ({plan_kind}) missing auction_grants scan:\n{plan}"
                assert all(int(n.get("Actual Rows", 0)) == 0 for n in grant_nodes), (
                    f"{label} ({plan_kind}) read another grade's rows:\n{plan}"
                )


def test_claim_grants_by_order_interleaved_plan_uses_offered_by_order(env: BookEnv) -> None:
    """With five orders of 800 offered grants each interleaved in creation time,
    per-order claim_grants (both for one of the orders with limit=1 and for an
    order with no grants) uses auction_grants_offered_by_order and removes no
    rows by filter under both custom and generic plans."""
    book = env.book
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-pro",
        grade="pro",
        owner="seller",
        provider="p1",
        model="m1",
        limit_price=30,
        max_concurrency=MAX_OFFER_CONCURRENCY,
    )
    book.resume_offer("off-pro")

    n_orders = 5
    grants_per_order = 800
    n_grants = n_orders * grants_per_order
    base_ts = datetime(2030, 7, 3, 12, 0, 0, tzinfo=UTC)
    with env.pool.connection() as conn, conn.transaction():
        clear_row = conn.execute(
            """
            INSERT INTO auction_clears (
                grade, cleared_at, index_level, price, volume, demand_at_price, supply_at_price
            )
            VALUES ('pro', %s, NULL, 30, %s, %s, %s)
            RETURNING clear_id
            """,
            [base_ts, n_grants, n_grants, n_grants],
        ).fetchone()
        assert clear_row is not None
        clear_id = int(clear_row[0])

        conn.execute(
            """
            INSERT INTO auction_orders (
                order_id, grade, owner, batch_id, status, limit_price, deadline, on_deadline,
                quantity, open_quantity, granted_quantity, done_quantity,
                hold_microdollars, charged_microdollars, created_at, updated_at
            )
            SELECT
                'big-o-' || i::text,
                'pro',
                'buyer',
                'big-b-' || i::text,
                'filled',
                50,
                %s + interval '1 hour',
                'spot',
                %s,
                0,
                %s,
                0,
                100000,
                0,
                %s,
                %s
            FROM generate_series(1, %s) AS s(i)
            """,
            [base_ts, grants_per_order, grants_per_order, base_ts, base_ts, n_orders],
        )
        conn.execute(
            """
            INSERT INTO auction_grants (
                grant_id, clear_id, grade, order_id, buyer, offer_id, seller,
                quantity, price, status, claimed_by, lease_expires_at,
                delivered_quantity, weighted_tokens, charged_microdollars,
                created_at, updated_at
            )
            SELECT
                'g-' || lpad(i::text, 5, '0'),
                %s,
                'pro',
                'big-o-' || (((i - 1) %% %s) + 1)::text,
                'buyer',
                'off-pro',
                'seller',
                1,
                30,
                'offered',
                NULL,
                NULL,
                0,
                0,
                0,
                %s + (i * interval '1 millisecond'),
                %s
            FROM generate_series(1, %s) AS s(i)
            """,
            [clear_id, n_orders, base_ts, base_ts, n_grants],
        )
        conn.execute("UPDATE auction_offers SET in_flight = %s WHERE offer_id = 'off-pro'", [n_grants])
        conn.execute("ANALYZE auction_orders, auction_grants")

    rec_pool = _ExplainPool(env.pool)
    rec_book = AuctionBook(rec_pool)  # type: ignore[arg-type]

    cases: list[tuple[str, Callable[[], tuple[Grant, ...]], list[str], int]] = [
        (
            "claim_grants(order_id='big-o-5', limit=1)",
            lambda: rec_book.claim_grants("gw-1", order_id="big-o-5", limit=1),
            ["g-00005"],
            1,
        ),
        (
            "claim_grants(order_id='no-such-order', limit=1)",
            lambda: rec_book.claim_grants("gw-1", order_id="no-such-order", limit=1),
            [],
            0,
        ),
    ]

    for label, fn, expected_ids, expected_actual_rows in cases:
        got = fn()
        assert [g.grant_id for g in got] == expected_ids

        grant_selects = [(q, p) for q, p in rec_pool.recorded if "FROM auction_grants" in q]
        assert len(grant_selects) == 1, f"{label} recorded {len(grant_selects)} auction_grants SELECTs"
        sql_text, sql_params = grant_selects[0]
        rec_pool.recorded.clear()

        plans = _explain_custom_and_generic(env.pool, sql_text, sql_params)
        for plan_kind, (plan, plan_root) in plans.items():
            print(f"\n=== EXPLAIN ({plan_kind}) {label} ===\n{plan}")
            assert "Seq Scan on auction_grants" not in plan, (
                f"{label} ({plan_kind}) seq-scanned auction_grants:\n{plan}"
            )
            assert "Sort" not in plan, f"{label} ({plan_kind}) added a Sort:\n{plan}"
            assert re.search(r"\bauction_grants_offered_by_order\b", plan), (
                f"{label} ({plan_kind}) did not use auction_grants_offered_by_order:\n{plan}"
            )
            assert _rows_removed_by_filter(plan_root) == 0, (
                f"{label} ({plan_kind}) removed rows by filter:\n{plan}"
            )
            assert "Rows Removed by Filter" not in plan, (
                f"{label} ({plan_kind}) removed rows by filter:\n{plan}"
            )
            assert int(plan_root["Actual Rows"]) == expected_actual_rows, (
                f"{label} ({plan_kind}) expected {expected_actual_rows} rows, got {plan_root['Actual Rows']}:\n{plan}"
            )


def test_claim_grants_by_grade_returns_only_that_grade_oldest_first(
    env: BookEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With offered grants in two grades, claim_grants(gateway, grade=<one>) returns
    only that grade's grants, oldest first, and leaves the other grade's grants offered."""
    book = env.book
    for grade in ("alpha", "beta"):
        book.add_grade(grade)
        book.place_offer(
            offer_id=f"off-{grade}",
            grade=grade,
            owner=f"seller-{grade}",
            provider=f"p-{grade}",
            model=f"m-{grade}",
            limit_price=30,
            max_concurrency=10,
        )
        book.resume_offer(f"off-{grade}")

    t_base = datetime(2030, 7, 4, 12, 0, 0, tzinfo=UTC)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_base)
        for oid, grade in (
            ("ord-beta-1", "beta"),
            ("ord-alpha-1", "alpha"),
            ("ord-alpha-2", "alpha"),
        ):
            book.place_order(
                order_id=oid,
                grade=grade,
                owner="buyer",
                batch_id=f"b-{oid}",
                limit_price=50,
                quantity=1,
                hold_microdollars=100,
                lifetime_seconds=3600,
            )
            book.record_hold_result(oid, refused=False)

    # Round 1 in beta is strictly older than any grant in alpha.
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_base + timedelta(seconds=10))
        r_beta_1 = book.run_round("beta")
    assert len(r_beta_1.grants) == 1

    # Round 2 in alpha creates two grants at the same timestamp (ordered by grant_id).
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_base + timedelta(seconds=20))
        r_alpha_1 = book.run_round("alpha")
    assert len(r_alpha_1.grants) == 2
    alpha_first_pair = sorted(r_alpha_1.grants, key=lambda g: (g.created_at, g.grant_id))

    # Place a third alpha order and a second beta order, then clear them in later rounds.
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_base + timedelta(seconds=25))
        for oid, grade in (("ord-alpha-3", "alpha"), ("ord-beta-2", "beta")):
            book.place_order(
                order_id=oid,
                grade=grade,
                owner="buyer",
                batch_id=f"b-{oid}",
                limit_price=50,
                quantity=1,
                hold_microdollars=100,
                lifetime_seconds=3600,
            )
            book.record_hold_result(oid, refused=False)

    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_base + timedelta(seconds=30))
        r_alpha_2 = book.run_round("alpha")
    assert len(r_alpha_2.grants) == 1

    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_base + timedelta(seconds=40))
        r_beta_2 = book.run_round("beta")
    assert len(r_beta_2.grants) == 1

    # Re-date the newest alpha grant by hand so that it is the oldest. Its id
    # still sorts last (an id carries its round number), so the order asserted
    # below is by creation time first and by id only among equal times.
    newest_alpha_id = r_alpha_2.grants[0].grant_id
    assert newest_alpha_id > alpha_first_pair[1].grant_id
    with env.pool.connection() as conn, conn.transaction():
        conn.execute(
            "UPDATE auction_grants SET created_at = %s WHERE grant_id = %s",
            [t_base + timedelta(seconds=5), newest_alpha_id],
        )
    expected_alpha_ids = [newest_alpha_id, alpha_first_pair[0].grant_id, alpha_first_pair[1].grant_id]
    beta_ids = [r_beta_1.grants[0].grant_id, r_beta_2.grants[0].grant_id]

    # Claim alpha grants oldest first across two calls, then confirm alpha is drained.
    first_batch = book.claim_grants("gw-alpha", grade="alpha", limit=2)
    assert [g.grant_id for g in first_batch] == expected_alpha_ids[:2]
    assert all(g.grade == "alpha" and g.status is GrantStatus.CLAIMED and g.claimed_by == "gw-alpha" for g in first_batch)

    second_batch = book.claim_grants("gw-alpha", grade="alpha", limit=5)
    assert [g.grant_id for g in second_batch] == expected_alpha_ids[2:]
    assert second_batch[0].grade == "alpha"
    assert second_batch[0].status is GrantStatus.CLAIMED
    assert second_batch[0].claimed_by == "gw-alpha"

    assert book.claim_grants("gw-alpha", grade="alpha", limit=5) == ()

    # Every grant in beta remained offered and unclaimed.
    for grant_id in beta_ids:
        stored = book.get_grant(grant_id)
        assert stored is not None
        assert stored.grade == "beta"
        assert stored.status is GrantStatus.OFFERED
        assert stored.claimed_by is None
        assert stored.lease_expires_at is None

    env.assert_invariants()


# --- Lapse-sweep query plans and has_more behaviour ---------------------------


_LAPSE_ACTIVE_INDEXES = frozenset({
    "auction_grants_leases",
    "auction_grants_leases_by_grade",
    "auction_grants_to_claim",
    "auction_grants_to_claim_by_grade",
    "auction_grants_offered_by_order",
    "auction_grants_unfinished",
})


def test_lapse_grants_grade_filtered_plan_reads_no_other_grade_rows(
    env: BookEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With 2,000 expired claimed grants in grade 'busy' and none in 'quiet',
    lapse_grants(grade='quiet')'s picking statement and both has_more probes
    use grade-keyed partial indexes and read zero rows of 'busy' under both
    custom and generic plans."""
    book = env.book
    book.add_grade("busy")
    book.add_grade("quiet")
    book.place_offer(
        offer_id="off-busy",
        grade="busy",
        owner="seller",
        provider="p1",
        model="m1",
        limit_price=30,
        max_concurrency=MAX_OFFER_CONCURRENCY,
    )
    book.resume_offer("off-busy")

    n_grants = 2_000
    base_ts = datetime(2030, 7, 5, 12, 0, 0, tzinfo=UTC)
    sweep_ts = base_ts + timedelta(seconds=2)
    with env.pool.connection() as conn, conn.transaction():
        clear_row = conn.execute(
            """
            INSERT INTO auction_clears (
                grade, cleared_at, index_level, price, volume, demand_at_price, supply_at_price
            )
            VALUES ('busy', %s, NULL, 30, %s, %s, %s)
            RETURNING clear_id
            """,
            [base_ts, n_grants, n_grants, n_grants],
        ).fetchone()
        assert clear_row is not None
        clear_id = int(clear_row[0])

        conn.execute(
            """
            INSERT INTO auction_orders (
                order_id, grade, owner, batch_id, status, limit_price, deadline, on_deadline,
                quantity, open_quantity, granted_quantity, done_quantity,
                hold_microdollars, charged_microdollars, created_at, updated_at
            )
            SELECT
                'o-' || lpad(i::text, 5, '0'),
                'busy',
                'buyer',
                'b-' || lpad(i::text, 5, '0'),
                'filled',
                50,
                %s + interval '1 hour',
                'spot',
                1,
                0,
                1,
                0,
                100,
                0,
                %s,
                %s
            FROM generate_series(1, %s) AS s(i)
            """,
            [base_ts, base_ts, base_ts, n_grants],
        )
        conn.execute(
            """
            INSERT INTO auction_grants (
                grant_id, clear_id, grade, order_id, buyer, offer_id, seller,
                quantity, price, status, claimed_by, lease_expires_at,
                delivered_quantity, weighted_tokens, charged_microdollars,
                created_at, updated_at
            )
            SELECT
                'g-' || lpad(i::text, 5, '0'),
                %s,
                'busy',
                'o-' || lpad(i::text, 5, '0'),
                'buyer',
                'off-busy',
                'seller',
                1,
                30,
                'claimed',
                'gw-busy',
                %s + interval '1 second',
                0,
                0,
                0,
                %s,
                %s
            FROM generate_series(1, %s) AS s(i)
            """,
            [clear_id, base_ts, base_ts, base_ts, n_grants],
        )
        conn.execute("UPDATE auction_offers SET in_flight = %s WHERE offer_id = 'off-busy'", [n_grants])
        conn.execute("ANALYZE auction_orders, auction_grants")

    rec_pool = _ExplainPool(env.pool)
    rec_book = AuctionBook(rec_pool)  # type: ignore[arg-type]

    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: sweep_ts)
        res = rec_book.lapse_grants(offered_max_age_seconds=60, grade="quiet", limit=5)
    assert res == LapseResult(grants=(), has_more=False)

    grant_selects = [(q, p) for q, p in rec_pool.recorded if "FROM auction_grants" in q]
    assert len(grant_selects) == 3, (
        f"expected pick + claimed probe + offered probe, got {len(grant_selects)}"
    )
    stmt_specs = [
        ("lapse_grants(grade='quiet') pick", grant_selects[0], "auction_grants_leases_by_grade", False),
        ("lapse_grants(grade='quiet') probe claimed", grant_selects[1], "auction_grants_leases_by_grade", True),
        ("lapse_grants(grade='quiet') probe offered", grant_selects[2], "auction_grants_to_claim_by_grade", True),
    ]

    for label, (sql_text, sql_params), expected_index, forbid_sort in stmt_specs:
        plans = _explain_custom_and_generic(env.pool, sql_text, sql_params)
        for plan_kind, (plan, plan_root) in plans.items():
            print(f"\n=== EXPLAIN ({plan_kind}) {label} ===\n{plan}")
            assert "Seq Scan on auction_grants" not in plan, (
                f"{label} ({plan_kind}) seq-scanned auction_grants:\n{plan}"
            )
            if forbid_sort:
                assert "Sort" not in plan, f"{label} ({plan_kind}) added a Sort:\n{plan}"
            assert re.search(rf"\b{expected_index}\b", plan), (
                f"{label} ({plan_kind}) did not use {expected_index}:\n{plan}"
            )
            assert _rows_removed_by_filter(plan_root) == 0, (
                f"{label} ({plan_kind}) removed rows of busy by filter:\n{plan}"
            )
            assert "Rows Removed by Filter" not in plan, (
                f"{label} ({plan_kind}) removed rows of busy by filter:\n{plan}"
            )
            grant_nodes = [
                n for n in _walk_plan_nodes(plan_root) if n.get("Relation Name") == "auction_grants"
            ]
            assert grant_nodes, f"{label} ({plan_kind}) missing auction_grants scan:\n{plan}"
            assert all(int(n.get("Actual Rows", 0)) == 0 for n in grant_nodes), (
                f"{label} ({plan_kind}) read rows of busy:\n{plan}"
            )


def test_lapse_grants_plan_reads_no_settled_history_and_no_seq_scan(
    env: BookEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With 5,000 settled grants and 4,000 fresh offered grants (none old enough
    to lapse), lapse_grants probes (with and without a grade) and picking
    statements never seq-scan auction_grants and read no settled row under both
    custom and generic plans."""
    book = env.book
    book.add_grade("busy")
    book.add_grade("quiet")
    book.place_offer(
        offer_id="off-busy",
        grade="busy",
        owner="seller",
        provider="p1",
        model="m1",
        limit_price=30,
        max_concurrency=MAX_OFFER_CONCURRENCY,
    )
    book.resume_offer("off-busy")

    n_settled = 5_000
    n_offered = 4_000
    n_total = n_settled + n_offered
    base_ts = datetime(2030, 7, 6, 12, 0, 0, tzinfo=UTC)
    sweep_ts = base_ts + timedelta(seconds=20)
    with env.pool.connection() as conn, conn.transaction():
        clear_row = conn.execute(
            """
            INSERT INTO auction_clears (
                grade, cleared_at, index_level, price, volume, demand_at_price, supply_at_price
            )
            VALUES ('busy', %s, NULL, 30, %s, %s, %s)
            RETURNING clear_id
            """,
            [base_ts, n_total, n_total, n_total],
        ).fetchone()
        assert clear_row is not None
        clear_id = int(clear_row[0])

        conn.execute(
            """
            INSERT INTO auction_orders (
                order_id, grade, owner, batch_id, status, limit_price, deadline, on_deadline,
                quantity, open_quantity, granted_quantity, done_quantity,
                hold_microdollars, charged_microdollars, created_at, updated_at
            )
            SELECT
                'o-' || lpad(i::text, 5, '0'),
                'busy',
                'buyer',
                'b-' || lpad(i::text, 5, '0'),
                'filled',
                50,
                %s + interval '2 hours',
                'spot',
                1,
                0,
                CASE WHEN i > %s THEN 1 ELSE 0 END,
                CASE WHEN i <= %s THEN 1 ELSE 0 END,
                100,
                0,
                %s,
                %s
            FROM generate_series(1, %s) AS s(i)
            """,
            [base_ts, n_settled, n_settled, base_ts, base_ts, n_total],
        )
        conn.execute(
            """
            INSERT INTO auction_grants (
                grant_id, clear_id, grade, order_id, buyer, offer_id, seller,
                quantity, price, status, claimed_by, lease_expires_at,
                delivered_quantity, weighted_tokens, charged_microdollars,
                created_at, updated_at
            )
            SELECT
                'g-' || lpad(i::text, 5, '0'),
                %s,
                'busy',
                'o-' || lpad(i::text, 5, '0'),
                'buyer',
                'off-busy',
                'seller',
                1,
                30,
                CASE WHEN i <= %s THEN 'settled' ELSE 'offered' END,
                CASE WHEN i <= %s THEN 'gw-busy' ELSE NULL END,
                NULL,
                CASE WHEN i <= %s THEN 1 ELSE 0 END,
                0,
                0,
                %s + (i * interval '1 millisecond'),
                %s
            FROM generate_series(1, %s) AS s(i)
            """,
            [clear_id, n_settled, n_settled, n_settled, base_ts, base_ts, n_total],
        )
        conn.execute("UPDATE auction_offers SET in_flight = %s WHERE offer_id = 'off-busy'", [n_offered])
        conn.execute("ANALYZE auction_orders, auction_grants")

    def _assert_no_settled_scan(
        label: str,
        sql_text: str,
        sql_params: Sequence[Any],
        *,
        expected_indexes: tuple[str, ...] | None = None,
        forbid_sort: bool = False,
        forbid_filter_removals: bool = True,
    ) -> None:
        plans = _explain_custom_and_generic(env.pool, sql_text, sql_params)
        for plan_kind, (plan, plan_root) in plans.items():
            print(f"\n=== EXPLAIN ({plan_kind}) {label} ===\n{plan}")
            assert "Seq Scan on auction_grants" not in plan, (
                f"{label} ({plan_kind}) seq-scanned auction_grants:\n{plan}"
            )
            if forbid_sort:
                assert "Sort" not in plan, f"{label} ({plan_kind}) added a Sort:\n{plan}"
            if forbid_filter_removals:
                assert _rows_removed_by_filter(plan_root) == 0, (
                    f"{label} ({plan_kind}) removed rows by filter:\n{plan}"
                )
                assert "Rows Removed by Filter" not in plan, (
                    f"{label} ({plan_kind}) removed rows by filter:\n{plan}"
                )
            # Every index scan on auction_grants must use a partial index that excludes
            # settled/lapsed history, proving zero settled rows are ever read.
            index_nodes = [n for n in _walk_plan_nodes(plan_root) if "Index Name" in n]
            assert index_nodes, f"{label} ({plan_kind}) used no index:\n{plan}"
            used_indexes = {str(n["Index Name"]) for n in index_nodes}
            assert used_indexes <= _LAPSE_ACTIVE_INDEXES, (
                f"{label} ({plan_kind}) scanned index covering settled history {used_indexes}:\n{plan}"
            )
            if expected_indexes is not None:
                assert any(idx in used_indexes for idx in expected_indexes), (
                    f"{label} ({plan_kind}) did not use any of {expected_indexes} "
                    f"(used {used_indexes}):\n{plan}"
                )

    rec_pool = _ExplainPool(env.pool)
    rec_book = AuctionBook(rec_pool)  # type: ignore[arg-type]

    for grade_filter in (None, "quiet", "busy"):
        rec_pool.recorded.clear()
        with monkeypatch.context() as mp:
            mp.setattr(book_mod, "_clock_timestamp", lambda _conn: sweep_ts)
            res = rec_book.lapse_grants(offered_max_age_seconds=3600, grade=grade_filter, limit=500)
        assert res == LapseResult(grants=(), has_more=False)

        grant_selects = [(q, p) for q, p in rec_pool.recorded if "FROM auction_grants" in q]
        assert grant_selects, f"grade={grade_filter!r} recorded no auction_grants SELECTs"
        pick_q = grant_selects[0]
        probe_qs = grant_selects[1:]
        assert probe_qs, f"grade={grade_filter!r} recorded no has_more probe"

        _assert_no_settled_scan(
            f"neon lapse(grade={grade_filter!r}) pick",
            pick_q[0],
            pick_q[1],
            forbid_filter_removals=(grade_filter is not None),
        )
        # Check every probe statement's custom & generic plan before checking probe count,
        # so an old single-statement OR probe fails directly on its generic Seq Scan.
        for idx, probe_q in enumerate(probe_qs):
            _assert_no_settled_scan(
                f"neon lapse(grade={grade_filter!r}) probe[{idx}]",
                probe_q[0],
                probe_q[1],
            )
        assert len(probe_qs) == 2, (
            f"grade={grade_filter!r} expected claimed + offered probes, got {len(probe_qs)}"
        )
        claimed_probe_q, offered_probe_q = probe_qs
        if grade_filter is None:
            _assert_no_settled_scan(
                "neon lapse(grade=None) probe claimed (0 claimed)",
                claimed_probe_q[0],
                claimed_probe_q[1],
                expected_indexes=("auction_grants_leases", "auction_grants_leases_by_grade"),
            )
            _assert_no_settled_scan(
                "neon lapse(grade=None) probe offered",
                offered_probe_q[0],
                offered_probe_q[1],
                expected_indexes=("auction_grants_to_claim",),
                forbid_sort=True,
            )
        else:
            _assert_no_settled_scan(
                f"neon lapse(grade={grade_filter!r}) probe claimed",
                claimed_probe_q[0],
                claimed_probe_q[1],
                expected_indexes=("auction_grants_leases_by_grade",),
                forbid_sort=True,
            )
            # For the empty grade 'quiet' both custom and generic plans use
            # auction_grants_to_claim_by_grade without a Sort; for 'busy' (the
            # only grade holding rows, all fresher than cutoff), custom planning
            # may pick the narrower auction_grants_to_claim partial index (still
            # 0 rows read, 0 settled rows) while generic planning uses
            # auction_grants_to_claim_by_grade.
            _assert_no_settled_scan(
                f"neon lapse(grade={grade_filter!r}) probe offered",
                offered_probe_q[0],
                offered_probe_q[1],
                expected_indexes=(
                    ("auction_grants_to_claim_by_grade",)
                    if grade_filter == "quiet"
                    else ("auction_grants_to_claim_by_grade", "auction_grants_to_claim")
                ),
                forbid_sort=(grade_filter == "quiet"),
            )

    # Also verify with 100 active (unexpired) claimed grants alongside the 5,000 settled
    # and 3,900 fresh offered grants: unfiltered claimed probe must use auction_grants_leases
    # with no Sort and no Seq Scan under both custom and generic plans.
    with env.pool.connection() as conn, conn.transaction():
        conn.execute(
            """
            UPDATE auction_grants
            SET status = 'claimed',
                claimed_by = 'gw-busy',
                lease_expires_at = %s + interval '10 minutes'
            WHERE status = 'offered' AND grant_id <= 'g-05100'
            """,
            [sweep_ts],
        )
        conn.execute("ANALYZE auction_grants")

    for grade_filter in (None, "quiet"):
        rec_pool.recorded.clear()
        with monkeypatch.context() as mp:
            mp.setattr(book_mod, "_clock_timestamp", lambda _conn: sweep_ts)
            res = rec_book.lapse_grants(offered_max_age_seconds=3600, grade=grade_filter, limit=500)
        assert res == LapseResult(grants=(), has_more=False)
        grant_selects = [(q, p) for q, p in rec_pool.recorded if "FROM auction_grants" in q]
        assert len(grant_selects) == 3
        _, claimed_probe_q, offered_probe_q = grant_selects
        _assert_no_settled_scan(
            f"neon+claimed lapse(grade={grade_filter!r}) probe claimed",
            claimed_probe_q[0],
            claimed_probe_q[1],
            expected_indexes=(
                ("auction_grants_leases",) if grade_filter is None else ("auction_grants_leases_by_grade",)
            ),
            forbid_sort=True,
        )
        _assert_no_settled_scan(
            f"neon+claimed lapse(grade={grade_filter!r}) probe offered",
            offered_probe_q[0],
            offered_probe_q[1],
            expected_indexes=(
                ("auction_grants_to_claim",)
                if grade_filter is None
                else ("auction_grants_to_claim_by_grade",)
            ),
            forbid_sort=True,
        )


@pytest.mark.parametrize("grade_filter", [None, "pro"], ids=["unfiltered", "grade_filtered"])
@pytest.mark.parametrize("remaining_kind", ["claimed", "offered"])
def test_lapse_grants_has_more_for_remaining_claimed_or_offered_and_other_grade(
    env: BookEnv,
    monkeypatch: pytest.MonkeyPatch,
    grade_filter: str | None,
    remaining_kind: str,
) -> None:
    """has_more is True when one more lapsable grant remains beyond the limit
    (whether an expired claimed grant or an old offered grant, with or without a
    grade filter) and False once only another grade's lapsable grants remain."""
    g1, g2 = _seed_grade_with_grants(env, "pro", 2)
    assert g1.grant_id < g2.grant_id
    if grade_filter is not None:
        other_claimed, other_offered = _seed_other_grade_eligible_grants(env, grade="other")

    t_sweep = max(g1.created_at, g2.created_at) + timedelta(seconds=120)
    # g1 is always lapsed first (limit=1); configure g2 as the sole remaining lapsable grant
    # of the requested kind.
    env.age_offered_grant(g1.grant_id, age_seconds=120, now=t_sweep)
    if remaining_kind == "claimed":
        claimed = env.book.claim_grants("gw-1", order_id=g2.order_id, limit=1, lease_seconds=60)
        assert [g.grant_id for g in claimed] == [g2.grant_id]
        env.expire_grant_lease(g2.grant_id, now=t_sweep)
    else:
        env.age_offered_grant(g2.grant_id, age_seconds=120, now=t_sweep)

    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_sweep)
        first = env.book.lapse_grants(offered_max_age_seconds=60, grade=grade_filter, limit=1)
        assert [g.grant_id for g in first.grants] == [g1.grant_id]
        assert first.has_more is True

        second = env.book.lapse_grants(offered_max_age_seconds=60, grade=grade_filter, limit=1)
        assert [g.grant_id for g in second.grants] == [g2.grant_id]
        # When grade='pro', grade 'other' still holds both an expired claimed grant and
        # an old offered grant, yet has_more must be False.
        assert second.has_more is False

    if grade_filter is not None:
        assert env.book.get_grant(other_claimed.grant_id).status is GrantStatus.CLAIMED  # type: ignore[union-attr]
        assert env.book.get_grant(other_offered.grant_id).status is GrantStatus.OFFERED  # type: ignore[union-attr]

    env.assert_invariants()


@pytest.mark.parametrize("grade_filter", [None, "pro"], ids=["unfiltered", "grade_filtered"])
@pytest.mark.parametrize("remaining_kind", ["claimed", "offered"])
def test_lapse_grants_has_more_false_when_only_remaining_grant_is_locked(
    env: BookEnv,
    grade_filter: str | None,
    remaining_kind: str,
) -> None:
    """has_more is False when the only remaining lapsable grant (whether an
    expired claimed grant or an old offered grant, with or without a grade
    filter) is locked by another transaction, and lapses once unlocked."""
    g1, g2 = _seed_grade_with_grants(env, "pro", 2)
    assert g1.grant_id < g2.grant_id
    if grade_filter is not None:
        other_claimed, other_offered = _seed_other_grade_eligible_grants(env, grade="other")

    env.age_offered_grant(g1.grant_id, age_seconds=120)
    if remaining_kind == "claimed":
        claimed = env.book.claim_grants("gw-1", order_id=g2.order_id, limit=1, lease_seconds=60)
        assert [g.grant_id for g in claimed] == [g2.grant_id]
        env.expire_grant_lease(g2.grant_id, past_seconds=10)
    else:
        env.age_offered_grant(g2.grant_id, age_seconds=120)

    pool2 = env.make_pool(max_size=2, lock_timeout_ms=30_000)
    book2 = AuctionBook(pool2)
    try:
        with env.open_raw_connection(autocommit=False, lock_timeout_ms=30_000) as holder:
            holder.execute("SELECT 1 FROM auction_grants WHERE grant_id = %s FOR UPDATE", [g2.grant_id])

            res_first = book2.lapse_grants(offered_max_age_seconds=60, grade=grade_filter, limit=1)
            assert [g.grant_id for g in res_first.grants] == [g1.grant_id]
            assert res_first.has_more is False

            res_empty = book2.lapse_grants(offered_max_age_seconds=60, grade=grade_filter, limit=5)
            assert res_empty == LapseResult(grants=(), has_more=False)

            holder.rollback()

        res_after = book2.lapse_grants(offered_max_age_seconds=60, grade=grade_filter, limit=5)
        assert [g.grant_id for g in res_after.grants] == [g2.grant_id]
        assert res_after.has_more is False
    finally:
        pool2.close()

    if grade_filter is not None:
        assert env.book.get_grant(other_claimed.grant_id).status is GrantStatus.CLAIMED  # type: ignore[union-attr]
        assert env.book.get_grant(other_offered.grant_id).status is GrantStatus.OFFERED  # type: ignore[union-attr]

    env.assert_invariants()


# --- Ready-orders plan under settled history and generic prepared plans -------


def test_ready_orders_plan_reads_no_settled_grants_and_no_orders_seq_scan(env: BookEnv) -> None:
    """With 5,000 settled grants on older orders and 4,000 offered grants on
    newer orders, ready_orders(limit=10) (with and without after_order_id) uses
    auction_grants_offered_by_order, reads no settled grant, and avoids both
    Seq Scan on auction_grants and Hash Join / Seq Scan on auction_orders under
    both custom and generic plans."""
    book = env.book
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-1",
        grade="pro",
        owner="seller",
        provider="p1",
        model="m1",
        limit_price=30,
        max_concurrency=MAX_OFFER_CONCURRENCY,
    )
    book.resume_offer("off-1")

    n_settled = 5_000
    n_offered = 4_000
    n_total = n_settled + n_offered
    base_ts = datetime(2030, 7, 7, 12, 0, 0, tzinfo=UTC)
    with env.pool.connection() as conn, conn.transaction():
        clear_row = conn.execute(
            """
            INSERT INTO auction_clears (
                grade, cleared_at, index_level, price, volume, demand_at_price, supply_at_price
            )
            VALUES ('pro', %s, NULL, 30, %s, %s, %s)
            RETURNING clear_id
            """,
            [base_ts, n_total, n_total, n_total],
        ).fetchone()
        assert clear_row is not None
        clear_id = int(clear_row[0])

        conn.execute(
            """
            INSERT INTO auction_orders (
                order_id, grade, owner, batch_id, status, limit_price, deadline, on_deadline,
                quantity, open_quantity, granted_quantity, done_quantity,
                hold_microdollars, charged_microdollars, created_at, updated_at
            )
            SELECT
                'o-' || lpad(i::text, 5, '0'),
                'pro',
                'buyer',
                'b-' || lpad(i::text, 5, '0'),
                'filled',
                50,
                %s + interval '2 hours',
                'spot',
                1,
                0,
                CASE WHEN i > %s THEN 1 ELSE 0 END,
                CASE WHEN i <= %s THEN 1 ELSE 0 END,
                100,
                0,
                %s,
                %s
            FROM generate_series(1, %s) AS s(i)
            """,
            [base_ts, n_settled, n_settled, base_ts, base_ts, n_total],
        )
        conn.execute(
            """
            INSERT INTO auction_grants (
                grant_id, clear_id, grade, order_id, buyer, offer_id, seller,
                quantity, price, status, claimed_by, lease_expires_at,
                delivered_quantity, weighted_tokens, charged_microdollars,
                created_at, updated_at
            )
            SELECT
                'g-' || lpad(i::text, 5, '0'),
                %s,
                'pro',
                'o-' || lpad(i::text, 5, '0'),
                'buyer',
                'off-1',
                'seller',
                1,
                30,
                CASE WHEN i <= %s THEN 'settled' ELSE 'offered' END,
                CASE WHEN i <= %s THEN 'gw-1' ELSE NULL END,
                NULL,
                CASE WHEN i <= %s THEN 1 ELSE 0 END,
                0,
                0,
                %s + (i * interval '1 millisecond'),
                %s
            FROM generate_series(1, %s) AS s(i)
            """,
            [clear_id, n_settled, n_settled, n_settled, base_ts, base_ts, n_total],
        )
        conn.execute("UPDATE auction_offers SET in_flight = %s WHERE offer_id = 'off-1'", [n_offered])
        conn.execute("ANALYZE auction_orders, auction_grants")

    rec_pool = _ExplainPool(env.pool)
    rec_book = AuctionBook(rec_pool)  # type: ignore[arg-type]

    cases: list[tuple[str, Callable[[], tuple[ReadyOrder, ...]], list[str]]] = [
        (
            "ready_orders(limit=10)",
            lambda: rec_book.ready_orders(limit=10),
            [f"o-{i:05d}" for i in range(5_001, 5_011)],
        ),
        (
            "ready_orders(limit=10, after_order_id='o-06000')",
            lambda: rec_book.ready_orders(limit=10, after_order_id="o-06000"),
            [f"o-{i:05d}" for i in range(6_001, 6_011)],
        ),
    ]

    for label, fn, expected_ids in cases:
        rec_pool.recorded.clear()
        got = fn()
        assert [row.order_id for row in got] == expected_ids
        for row in got:
            idx = int(row.order_id.split("-")[1])
            assert row.batch_id == f"b-{idx:05d}"
            assert row.grade == "pro"
            assert row.offered_grants == 1
            assert row.offered_quantity == 1
            assert row.oldest_offered_at == base_ts + timedelta(milliseconds=idx)

        assert len(rec_pool.recorded) == 1, f"{label} recorded {len(rec_pool.recorded)} SELECTs"
        sql_text, sql_params = rec_pool.recorded[0]

        plans = _explain_custom_and_generic(env.pool, sql_text, sql_params)
        for plan_kind, (plan, plan_root) in plans.items():
            print(f"\n=== EXPLAIN ({plan_kind}) {label} ===\n{plan}")
            assert "Seq Scan on auction_grants" not in plan, (
                f"{label} ({plan_kind}) seq-scanned auction_grants:\n{plan}"
            )
            assert "Seq Scan on auction_orders" not in plan, (
                f"{label} ({plan_kind}) seq-scanned auction_orders:\n{plan}"
            )
            assert "Hash Join" not in plan, f"{label} ({plan_kind}) used Hash Join:\n{plan}"
            assert "auction_grants_by_order" not in plan, (
                f"{label} ({plan_kind}) scanned auction_grants_by_order over settled history:\n{plan}"
            )
            assert re.search(r"\bauction_grants_offered_by_order\b", plan), (
                f"{label} ({plan_kind}) did not use auction_grants_offered_by_order:\n{plan}"
            )
            assert re.search(r"\bIndex Scan using auction_orders_(?:pkey|grade_and_owner)\b", plan), (
                f"{label} ({plan_kind}) did not probe auction_orders by unique index:\n{plan}"
            )
            assert _rows_removed_by_filter(plan_root) == 0, (
                f"{label} ({plan_kind}) removed rows by filter (read settled grants):\n{plan}"
            )
            assert "Rows Removed by Filter" not in plan, (
                f"{label} ({plan_kind}) removed rows by filter:\n{plan}"
            )
            order_nodes = [
                n for n in _walk_plan_nodes(plan_root) if n.get("Relation Name") == "auction_orders"
            ]
            assert order_nodes, f"{label} ({plan_kind}) missing auction_orders scan:\n{plan}"
            assert all(int(n.get("Actual Loops", 0)) == 10 for n in order_nodes), (
                f"{label} ({plan_kind}) probed auction_orders != 10 times:\n{plan}"
            )


# --- Resting orders summary --------------------------------------------------


def test_resting_orders_counts_against_brute_force_across_grades_and_statuses(
    env: BookEnv,
) -> None:
    """Resting order counts match a brute-force scan across all order statuses,
    including empty books, empty grades, halted grades, and grades with only
    pending, only funded, or only finished orders."""
    assert is_dataclass(RestingOrders)
    assert RestingOrders.__dataclass_params__.frozen is True
    assert hasattr(RestingOrders, "__slots__")
    assert tuple(f.name for f in fields(RestingOrders)) == (
        "grade",
        "open_orders",
        "open_quantity",
        "pending_orders",
    )

    book = env.book
    assert book.resting_orders() == ()

    # Add grades out of alphabetical order so the test checks ordering too.
    for grade in ("gamma", "alpha", "epsilon", "delta", "beta"):
        book.add_grade(grade)

    assert book.resting_orders() == (
        RestingOrders(grade="alpha", open_orders=0, open_quantity=0, pending_orders=0),
        RestingOrders(grade="beta", open_orders=0, open_quantity=0, pending_orders=0),
        RestingOrders(grade="delta", open_orders=0, open_quantity=0, pending_orders=0),
        RestingOrders(grade="epsilon", open_orders=0, open_quantity=0, pending_orders=0),
        RestingOrders(grade="gamma", open_orders=0, open_quantity=0, pending_orders=0),
    )

    def _place(order_id: str, grade: str, quantity: int, *, limit_price: int = 50) -> Order:
        return book.place_order(
            order_id=order_id,
            grade=grade,
            owner="buyer",
            batch_id=f"batch-{order_id}",
            limit_price=limit_price,
            quantity=quantity,
            hold_microdollars=1_000 * quantity,
            lifetime_seconds=3600,
        )

    # Grade alpha covers every order status through book methods.
    # Place two pending_new orders.
    _place("a-pend-1", "alpha", 3)
    _place("a-pend-2", "alpha", 7)

    # Reject one pending order.
    _place("a-rej", "alpha", 4)
    book.record_hold_result("a-rej", refused=True)

    # Cancel one order from pending_new and one from new.
    _place("a-can-pend", "alpha", 2)
    book.cancel_order("a-can-pend")
    _place("a-can-new", "alpha", 5)
    book.record_hold_result("a-can-new", refused=False)
    book.cancel_order("a-can-new")

    # Expire one funded order.
    _place("a-exp-new", "alpha", 6)
    book.record_hold_result("a-exp-new", refused=False)
    env.expire_order_deadline("a-exp-new")

    # Place orders to fill and partially fill in alpha.
    _place("a-fill-done", "alpha", 2, limit_price=80)
    book.record_hold_result("a-fill-done", refused=False)
    _place("a-fill-grant", "alpha", 3, limit_price=75)
    book.record_hold_result("a-fill-grant", refused=False)
    _place("a-part-can", "alpha", 4, limit_price=70)
    book.record_hold_result("a-part-can", refused=False)
    _place("a-part-open", "alpha", 10, limit_price=65)
    book.record_hold_result("a-part-open", refused=False)

    # Eight units of capacity fill a-fill-done (2) and a-fill-grant (3), and grant 3 of 4 to a-part-can.
    book.place_offer(
        offer_id="off-alpha",
        grade="alpha",
        owner="seller",
        provider="p1",
        model="m1",
        limit_price=30,
        max_concurrency=8,
    )
    book.resume_offer("off-alpha")
    r_alpha_1 = book.run_round("alpha")
    assert "a-exp-new" in r_alpha_1.expired_order_ids
    a_fill_done = book.get_order("a-fill-done")
    a_fill_grant = book.get_order("a-fill-grant")
    a_part_can = book.get_order("a-part-can")
    assert a_fill_done is not None and a_fill_done.state.status is OrderStatus.FILLED
    assert a_fill_grant is not None and a_fill_grant.state.status is OrderStatus.FILLED
    assert a_part_can is not None and a_part_can.state.status is OrderStatus.PARTIALLY_FILLED

    # Settle a-fill-done completely so it is final, and cancel a-part-can while work is still granted.
    fill_done_grants = book.claim_grants("gw-1", order_id="a-fill-done", limit=5)
    assert len(fill_done_grants) == 1
    book.settle_grant(
        fill_done_grants[0].grant_id,
        "gw-1",
        delivered_quantity=2,
        input_tokens=0,
        output_tokens=0,
        fee_bps=0,
    )
    book.cancel_order("a-part-can")

    # Raise capacity to 9 so off-alpha has 3 free slots to partially fill a-part-open (3 of 10).
    book.change_offer_capacity("off-alpha", 9)
    book.run_round("alpha")
    a_part_open = book.get_order("a-part-open")
    assert a_part_open is not None
    assert a_part_open.state.status is OrderStatus.PARTIALLY_FILLED
    assert a_part_open.state.open == 7

    # Leave two funded new orders untouched in alpha.
    _place("a-new-1", "alpha", 4)
    book.record_hold_result("a-new-1", refused=False)
    _place("a-new-2", "alpha", 6)
    book.record_hold_result("a-new-2", refused=False)

    # Grade beta has only pending_new resting orders plus finished orders, and is halted.
    _place("b-pend-1", "beta", 5)
    _place("b-pend-2", "beta", 11)
    _place("b-rej", "beta", 3)
    book.record_hold_result("b-rej", refused=True)
    _place("b-can", "beta", 2)
    book.cancel_order("b-can")
    book.halt_grade("beta", "scheduled pause")

    # Grade gamma has funded book orders with no pending_new orders, plus finished orders.
    _place("g-part", "gamma", 6, limit_price=80)
    book.record_hold_result("g-part", refused=False)
    _place("g-exp", "gamma", 4, limit_price=60)
    book.record_hold_result("g-exp", refused=False)
    env.expire_order_deadline("g-exp")
    book.place_offer(
        offer_id="off-gamma",
        grade="gamma",
        owner="seller",
        provider="p1",
        model="m1",
        limit_price=30,
        max_concurrency=2,
    )
    book.resume_offer("off-gamma")
    book.run_round("gamma")
    _place("g-new", "gamma", 9)
    book.record_hold_result("g-new", refused=False)

    # Grade epsilon has finished orders only and nothing resting.
    _place("e-rej", "epsilon", 2)
    book.record_hold_result("e-rej", refused=True)
    _place("e-can", "epsilon", 3)
    book.record_hold_result("e-can", refused=False)
    book.cancel_order("e-can")
    _place("e-exp", "epsilon", 4)
    book.record_hold_result("e-exp", refused=False)
    env.expire_order_deadline("e-exp")
    _place("e-fill", "epsilon", 2)
    book.record_hold_result("e-fill", refused=False)
    book.place_offer(
        offer_id="off-eps",
        grade="epsilon",
        owner="seller",
        provider="p1",
        model="m1",
        limit_price=30,
        max_concurrency=2,
    )
    book.resume_offer("off-eps")
    book.run_round("epsilon")

    # Grade delta has no orders at all.

    with env.pool.connection() as conn, conn.transaction():
        grade_rows = conn.execute("SELECT grade FROM auction_grades").fetchall()
        order_rows = conn.execute(
            "SELECT grade, status, open_quantity FROM auction_orders"
        ).fetchall()

    grades = [row[0] for row in grade_rows]
    statuses_present = {OrderStatus(status) for _, status, _ in order_rows}
    assert statuses_present == set(OrderStatus)

    resting_statuses = BOOK_STATUSES | {OrderStatus.PENDING_NEW}
    expected = tuple(
        RestingOrders(
            grade=grade,
            open_orders=sum(
                1 for g, s, _ in order_rows if g == grade and OrderStatus(s) in resting_statuses
            ),
            open_quantity=sum(
                oq for g, s, oq in order_rows if g == grade and OrderStatus(s) in resting_statuses
            ),
            pending_orders=sum(
                1
                for g, s, _ in order_rows
                if g == grade and OrderStatus(s) is OrderStatus.PENDING_NEW
            ),
        )
        for grade in sorted(grades)
    )

    got = book.resting_orders()
    assert got == expected
    assert got == (
        RestingOrders(grade="alpha", open_orders=5, open_quantity=27, pending_orders=2),
        RestingOrders(grade="beta", open_orders=2, open_quantity=16, pending_orders=2),
        RestingOrders(grade="delta", open_orders=0, open_quantity=0, pending_orders=0),
        RestingOrders(grade="epsilon", open_orders=0, open_quantity=0, pending_orders=0),
        RestingOrders(grade="gamma", open_orders=2, open_quantity=13, pending_orders=0),
    )
    for item in got:
        assert type(item.open_orders) is int
        assert type(item.open_quantity) is int
        assert type(item.pending_orders) is int

    env.assert_invariants()


def test_resting_orders_tracks_order_lifecycle_transitions(env: BookEnv) -> None:
    """An order moving from pending_new to new to partially_filled to filled to
    canceled updates the resting counts at each step without affecting other grades."""
    book = env.book
    book.add_grade("other")
    book.add_grade("pro")

    book.place_order(
        order_id="ord-other",
        grade="other",
        owner="buyer",
        batch_id="batch-other",
        limit_price=50,
        quantity=4,
        hold_microdollars=4_000,
        lifetime_seconds=3600,
    )
    book.record_hold_result("ord-other", refused=False)
    other_expected = RestingOrders(grade="other", open_orders=1, open_quantity=4, pending_orders=0)

    assert book.resting_orders() == (
        other_expected,
        RestingOrders(grade="pro", open_orders=0, open_quantity=0, pending_orders=0),
    )

    # Start in pending_new with all five units open.
    placed = book.place_order(
        order_id="ord-life",
        grade="pro",
        owner="buyer",
        batch_id="batch-life",
        limit_price=50,
        quantity=5,
        hold_microdollars=5_000,
        lifetime_seconds=3600,
    )
    assert placed.state.status is OrderStatus.PENDING_NEW
    assert book.resting_orders() == (
        other_expected,
        RestingOrders(grade="pro", open_orders=1, open_quantity=5, pending_orders=1),
    )

    # Funding the hold moves the order to new, dropping pending_orders to zero.
    funded = book.record_hold_result("ord-life", refused=False)
    assert funded.state.status is OrderStatus.NEW
    assert book.resting_orders() == (
        other_expected,
        RestingOrders(grade="pro", open_orders=1, open_quantity=5, pending_orders=0),
    )

    # Matching two units leaves the order partially_filled with three units open.
    book.place_offer(
        offer_id="off-pro",
        grade="pro",
        owner="seller",
        provider="p1",
        model="m1",
        limit_price=30,
        max_concurrency=2,
    )
    book.resume_offer("off-pro")
    book.run_round("pro")
    partial = book.get_order("ord-life")
    assert partial is not None and partial.state.status is OrderStatus.PARTIALLY_FILLED
    assert partial.state.open == 3
    assert book.resting_orders() == (
        other_expected,
        RestingOrders(grade="pro", open_orders=1, open_quantity=3, pending_orders=0),
    )

    # Matching the remaining three units fills the order and leaves nothing resting.
    book.change_offer_capacity("off-pro", 5)
    book.run_round("pro")
    filled = book.get_order("ord-life")
    assert filled is not None and filled.state.status is OrderStatus.FILLED
    assert filled.state.open == 0 and filled.state.granted == 5
    assert book.resting_orders() == (
        other_expected,
        RestingOrders(grade="pro", open_orders=0, open_quantity=0, pending_orders=0),
    )

    # Canceling the filled order while its grants remain active keeps resting counts at zero.
    canceled = book.cancel_order("ord-life")
    assert canceled.state.status is OrderStatus.CANCELED
    assert book.resting_orders() == (
        other_expected,
        RestingOrders(grade="pro", open_orders=0, open_quantity=0, pending_orders=0),
    )

    # A filled order whose grant lapses reopens into resting_orders, then leaves when canceled.
    book.place_order(
        order_id="ord-reopen",
        grade="pro",
        owner="buyer",
        batch_id="batch-reopen",
        limit_price=50,
        quantity=3,
        hold_microdollars=3_000,
        lifetime_seconds=3600,
    )
    book.record_hold_result("ord-reopen", refused=False)
    book.change_offer_capacity("off-pro", 8)
    r_reopen = book.run_round("pro")
    assert len(r_reopen.grants) == 1
    assert book.resting_orders() == (
        other_expected,
        RestingOrders(grade="pro", open_orders=0, open_quantity=0, pending_orders=0),
    )
    env.age_offered_grant(r_reopen.grants[0].grant_id, age_seconds=120)
    book.lapse_grants(offered_max_age_seconds=60, grade="pro")
    assert book.resting_orders() == (
        other_expected,
        RestingOrders(grade="pro", open_orders=1, open_quantity=3, pending_orders=0),
    )
    book.cancel_order("ord-reopen")
    assert book.resting_orders() == (
        other_expected,
        RestingOrders(grade="pro", open_orders=0, open_quantity=0, pending_orders=0),
    )

    env.assert_invariants()


def test_order_resting_orders_without_indexes(seqscan_env: BookEnv) -> None:
    """Resting orders are returned in ascending grade order even when PostgreSQL
    cannot rely on an index scan."""
    book = seqscan_env.book
    for grade in ("zeta", "alpha", "mu", "beta"):
        book.add_grade(grade)

    book.place_order(
        order_id="ord-z",
        grade="zeta",
        owner="buyer",
        batch_id="batch-z",
        limit_price=50,
        quantity=2,
        hold_microdollars=2_000,
        lifetime_seconds=3600,
    )
    book.place_order(
        order_id="ord-b",
        grade="beta",
        owner="buyer",
        batch_id="batch-b",
        limit_price=50,
        quantity=5,
        hold_microdollars=5_000,
        lifetime_seconds=3600,
    )
    book.record_hold_result("ord-b", refused=False)

    assert book.resting_orders() == (
        RestingOrders(grade="alpha", open_orders=0, open_quantity=0, pending_orders=0),
        RestingOrders(grade="beta", open_orders=1, open_quantity=5, pending_orders=0),
        RestingOrders(grade="mu", open_orders=0, open_quantity=0, pending_orders=0),
        RestingOrders(grade="zeta", open_orders=1, open_quantity=2, pending_orders=1),
    )


def test_resting_orders_plan_uses_partial_indexes_without_seq_scan(env: BookEnv) -> None:
    """With thousands of canceled and filled orders across two grades and a handful
    resting, resting_orders sends one statement whose custom and generic plans use
    auction_orders_book and auction_orders_pending with no sequential scan of
    auction_orders and read only the resting rows."""
    book = env.book
    book.add_grade("alpha")
    book.add_grade("beta")

    n_finished_per_grade = 2_500
    base_ts = datetime(2030, 8, 1, 12, 0, 0, tzinfo=UTC)
    with env.pool.connection() as conn, conn.transaction():
        for grade in ("alpha", "beta"):
            conn.execute(
                """
                INSERT INTO auction_orders (
                    order_id, grade, owner, batch_id, status, limit_price, deadline, on_deadline,
                    quantity, open_quantity, granted_quantity, done_quantity,
                    hold_microdollars, charged_microdollars, created_at, updated_at
                )
                SELECT
                    %s || '-fin-' || lpad(i::text, 5, '0'),
                    %s,
                    'buyer',
                    %s || '-batch-fin-' || lpad(i::text, 5, '0'),
                    CASE WHEN i %% 2 = 0 THEN 'filled' ELSE 'canceled' END,
                    50,
                    %s + interval '2 hours',
                    'spot',
                    3,
                    0,
                    0,
                    CASE WHEN i %% 2 = 0 THEN 3 ELSE 0 END,
                    300,
                    0,
                    %s,
                    %s
                FROM generate_series(1, %s) AS s(i)
                """,
                [grade, grade, grade, base_ts, base_ts, base_ts, n_finished_per_grade],
            )

        # Insert a handful of resting orders across both grades.
        resting_rows = [
            ("alpha-p1", "alpha", "pending_new", 3, 3, 0),
            ("alpha-p2", "alpha", "pending_new", 4, 4, 0),
            ("alpha-n1", "alpha", "new", 5, 5, 0),
            ("alpha-n2", "alpha", "new", 6, 6, 0),
            ("alpha-pf1", "alpha", "partially_filled", 10, 4, 6),
            ("beta-p1", "beta", "pending_new", 8, 8, 0),
            ("beta-n1", "beta", "new", 9, 9, 0),
            ("beta-pf1", "beta", "partially_filled", 7, 2, 5),
        ]
        conn.execute(
            """
            INSERT INTO auction_orders (
                order_id, grade, owner, batch_id, status, limit_price, deadline, on_deadline,
                quantity, open_quantity, granted_quantity, done_quantity,
                hold_microdollars, charged_microdollars, created_at, updated_at
            )
            SELECT
                v.oid, v.grade, 'buyer', 'batch-' || v.oid, v.status, 50,
                %s + interval '2 hours', 'spot',
                v.qty, v.open_q, 0, v.done_q, 1000, 0, %s, %s
            FROM unnest(
                %s::text[], %s::text[], %s::text[], %s::integer[], %s::integer[], %s::integer[]
            ) AS v(oid, grade, status, qty, open_q, done_q)
            """,
            [
                base_ts,
                base_ts,
                base_ts,
                [r[0] for r in resting_rows],
                [r[1] for r in resting_rows],
                [r[2] for r in resting_rows],
                [r[3] for r in resting_rows],
                [r[4] for r in resting_rows],
                [r[5] for r in resting_rows],
            ],
        )
        conn.execute("ANALYZE auction_grades, auction_orders")

    rec_pool = _ExplainPool(env.pool)
    rec_book = AuctionBook(rec_pool)  # type: ignore[arg-type]

    got = rec_book.resting_orders()
    assert got == (
        RestingOrders(grade="alpha", open_orders=5, open_quantity=22, pending_orders=2),
        RestingOrders(grade="beta", open_orders=3, open_quantity=19, pending_orders=1),
    )
    assert len(rec_pool.recorded) == 1, (
        f"resting_orders recorded {len(rec_pool.recorded)} SELECTs, expected 1"
    )
    sql_text, sql_params = rec_pool.recorded[0]

    plans = _explain_custom_and_generic(env.pool, sql_text, sql_params or ())
    for plan_kind, (plan, plan_root) in plans.items():
        print(f"\n=== EXPLAIN ({plan_kind}) resting_orders ===\n{plan}")
        assert "Seq Scan on auction_orders" not in plan, (
            f"resting_orders ({plan_kind}) seq-scanned auction_orders:\n{plan}"
        )
        assert re.search(r"\bauction_orders_book\b", plan), (
            f"resting_orders ({plan_kind}) did not use auction_orders_book:\n{plan}"
        )
        assert re.search(r"\bauction_orders_pending\b", plan), (
            f"resting_orders ({plan_kind}) did not use auction_orders_pending:\n{plan}"
        )
        assert _rows_removed_by_filter(plan_root) == 0, (
            f"resting_orders ({plan_kind}) removed rows by filter:\n{plan}"
        )
        assert "Rows Removed by Filter" not in plan, (
            f"resting_orders ({plan_kind}) removed rows by filter:\n{plan}"
        )

        order_nodes = [
            n for n in _walk_plan_nodes(plan_root) if n.get("Relation Name") == "auction_orders"
        ]
        assert order_nodes, f"resting_orders ({plan_kind}) missing auction_orders scan:\n{plan}"
        assert all(n.get("Node Type") != "Seq Scan" for n in order_nodes), (
            f"resting_orders ({plan_kind}) used Seq Scan on auction_orders:\n{plan}"
        )

        order_indexes: set[str] = set()
        for node in order_nodes:
            if "Index Name" in node:
                order_indexes.add(str(node["Index Name"]))
            for child in _walk_plan_nodes(node):
                if "Index Name" in child:
                    order_indexes.add(str(child["Index Name"]))
        assert order_indexes == {"auction_orders_book", "auction_orders_pending"}, (
            f"resting_orders ({plan_kind}) used unexpected auction_orders indexes "
            f"{order_indexes}:\n{plan}"
        )

        rows_read = sum(
            int(n.get("Actual Rows", 0)) * int(n.get("Actual Loops", 1)) for n in order_nodes
        )
        assert rows_read == len(resting_rows), (
            f"resting_orders ({plan_kind}) read {rows_read} auction_orders rows, "
            f"expected {len(resting_rows)}:\n{plan}"
        )


def test_resting_orders_writes_nothing(env: BookEnv) -> None:
    """Calling resting_orders runs cleanly inside a READ ONLY transaction, leaves
    no transaction id assigned, and writes no events or table changes."""
    book = env.book
    book.add_grade("alpha")
    book.add_grade("beta")
    book.place_order(
        order_id="ro-pend",
        grade="alpha",
        owner="buyer",
        batch_id="batch-ro-pend",
        limit_price=50,
        quantity=3,
        hold_microdollars=3_000,
        lifetime_seconds=3600,
    )
    book.place_order(
        order_id="ro-new",
        grade="alpha",
        owner="buyer",
        batch_id="batch-ro-new",
        limit_price=50,
        quantity=4,
        hold_microdollars=4_000,
        lifetime_seconds=3600,
    )
    book.record_hold_result("ro-new", refused=False)

    events_before = env.list_events()
    expected = (
        RestingOrders(grade="alpha", open_orders=2, open_quantity=7, pending_orders=1),
        RestingOrders(grade="beta", open_orders=0, open_quantity=0, pending_orders=0),
    )

    with env.open_raw_connection(autocommit=False) as raw, raw.transaction():
        raw.execute("SET TRANSACTION READ ONLY")
        got = AuctionBook(_ExistingConnPool(raw)).resting_orders()  # type: ignore[arg-type]
        assert got == expected
        xid_row = raw.execute("SELECT pg_current_xact_id_if_assigned()").fetchone()
        assert xid_row == (None,)

    assert env.list_events() == events_before
    env.assert_invariants()


def test_resting_orders_takes_no_row_locks(env: BookEnv) -> None:
    """Calling resting_orders succeeds while another transaction holds FOR UPDATE
    locks on every grade and order row, and takes no lock stronger than AccessShareLock."""
    book = env.book
    book.add_grade("alpha")
    book.add_grade("beta")
    book.place_order(
        order_id="lk-pend",
        grade="alpha",
        owner="buyer",
        batch_id="batch-lk-pend",
        limit_price=50,
        quantity=2,
        hold_microdollars=2_000,
        lifetime_seconds=3600,
    )
    book.place_order(
        order_id="lk-new",
        grade="alpha",
        owner="buyer",
        batch_id="batch-lk-new",
        limit_price=50,
        quantity=5,
        hold_microdollars=5_000,
        lifetime_seconds=3600,
    )
    book.record_hold_result("lk-new", refused=False)

    expected = (
        RestingOrders(grade="alpha", open_orders=2, open_quantity=7, pending_orders=1),
        RestingOrders(grade="beta", open_orders=0, open_quantity=0, pending_orders=0),
    )

    # Inspect pg_locks inside an open transaction right after resting_orders runs.
    with env.open_raw_connection(autocommit=False) as raw, raw.transaction():
        got = AuctionBook(_ExistingConnPool(raw)).resting_orders()  # type: ignore[arg-type]
        assert got == expected
        strong_locks = raw.execute(
            """
            SELECT c.relname, l.mode
            FROM pg_locks l
            JOIN pg_class c ON c.oid = l.relation
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE l.pid = pg_backend_pid()
              AND l.granted
              AND c.relkind = 'r'
              AND n.nspname = current_schema()
              AND l.mode <> 'AccessShareLock'
            """
        ).fetchall()
        assert strong_locks == [], f"unexpected table/row locks held: {strong_locks}"

    # Run resting_orders under a short lock_timeout while another transaction holds
    # FOR UPDATE locks on every grade and order row.
    reader_pool = env.make_pool(max_size=2, lock_timeout_ms=250)
    try:
        with env.open_raw_connection(autocommit=False) as lock_conn, lock_conn.transaction():
            lock_conn.execute("SELECT 1 FROM auction_grades FOR UPDATE")
            lock_conn.execute("SELECT 1 FROM auction_orders FOR UPDATE")

            held_tables = {
                row[0]
                for row in lock_conn.execute(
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
            }
            assert held_tables == {"auction_grades", "auction_orders"}

            got = AuctionBook(reader_pool).resting_orders()
            assert got == expected
    finally:
        reader_pool.close()

    env.assert_invariants()


def test_plain_and_open_grades_never_cross_match_and_open_trades(env: BookEnv) -> None:
    book = env.book
    book.add_grade("professional")
    book.add_grade("professional-open")

    # 1. Plain order with only an open offer: never matches.
    book.place_order(
        order_id="ord-plain-1",
        grade="professional",
        owner="buyer-1",
        batch_id="batch-plain-1",
        limit_price=50_000_000,
        quantity=3,
        hold_microdollars=30_000,
        lifetime_seconds=3600,
    )
    book.record_hold_result("ord-plain-1", refused=False)
    book.place_offer(
        offer_id="off-open-1",
        grade="professional-open",
        owner="seller-1",
        provider="deepinfra",
        model="deepseek/deepseek-v4.1-flash-1017",
        limit_price=20_000_000,
        max_concurrency=5,
    )
    book.resume_offer("off-open-1")

    plain_r1 = book.run_round("professional")
    open_r1 = book.run_round("professional-open")
    assert plain_r1.round is not None and plain_r1.round.price is None
    assert plain_r1.grants == ()
    assert open_r1.round is not None and open_r1.round.price is None
    assert open_r1.grants == ()

    # Withdraw the open offer and cancel the plain order to test the reverse direction cleanly.
    book.withdraw_offer("off-open-1")
    book.cancel_order("ord-plain-1")

    # 2. Open order with only a plain offer: never matches.
    book.place_order(
        order_id="ord-open-2",
        grade="professional-open",
        owner="buyer-2",
        batch_id="batch-open-2",
        limit_price=50_000_000,
        quantity=4,
        hold_microdollars=40_000,
        lifetime_seconds=3600,
    )
    book.record_hold_result("ord-open-2", refused=False)
    book.place_offer(
        offer_id="off-plain-2",
        grade="professional",
        owner="seller-2",
        provider="tinfoil",
        model="deepseek/deepseek-v4.1-flash-1017",
        limit_price=20_000_000,
        max_concurrency=5,
    )
    book.resume_offer("off-plain-2")

    plain_r2 = book.run_round("professional")
    open_r2 = book.run_round("professional-open")
    assert plain_r2.round is not None and plain_r2.round.price is None
    assert plain_r2.grants == ()
    assert open_r2.round is not None and open_r2.round.price is None
    assert open_r2.grants == ()

    # 3. Adding an open offer trades with the open order, leaving the plain offer untouched.
    book.place_offer(
        offer_id="off-open-2",
        grade="professional-open",
        owner="seller-3",
        provider="deepinfra",
        model="deepseek/deepseek-v4.1-flash-1017",
        limit_price=25_000_000,
        max_concurrency=5,
    )
    book.resume_offer("off-open-2")

    open_r3 = book.run_round("professional-open")
    assert open_r3.round is not None
    assert open_r3.round.price is not None
    assert open_r3.round.volume == 4
    assert len(open_r3.grants) == 1
    grant = open_r3.grants[0]
    assert grant.grade == "professional-open"
    assert grant.order_id == "ord-open-2"
    assert grant.offer_id == "off-open-2"
    assert grant.quantity == 4
    plain_offer = book.get_offer("off-plain-2")
    assert plain_offer is not None and plain_offer.in_flight == 0

    env.assert_invariants()


# --- Pool Instant (solo rounds) ----------------------------------------------


def test_fill_instant_validates_inputs_before_sql_and_not_found(env: BookEnv) -> None:
    for bad_index in (0, -1, True, 10.0, MAX_INDEX_LEVEL + 1):
        with pytest.raises(RuleError):
            _NO_SQL_BOOK.fill_instant("ord-1", index_level=bad_index)  # type: ignore[arg-type]

    with pytest.raises(NotFoundError, match="does not exist"):
        env.book.fill_instant("no-such-order")


def test_fill_instant_two_offers_full_and_partial_fill_and_expiry_matches_run_round(
    env: BookEnv,
) -> None:
    """(a) Two offers cheapest-first at buyer's limit, full/partial fill, pegged limits,
    and expiry outbox rows matching run_round's deadline expiry."""
    book = env.book
    book.add_grade("pro")

    # Place expensive first, cheap second, so arrival order opposes price order.
    book.place_offer(
        offer_id="off-dear",
        grade="pro",
        owner="seller-2",
        provider="p2",
        model="m2",
        limit_price=40_000_000,
        max_concurrency=10,
    )
    book.place_offer(
        offer_id="off-cheap",
        grade="pro",
        owner="seller-1",
        provider="p1",
        model="m1",
        limit_price=30_000_000,
        max_concurrency=3,
    )
    book.place_offer(
        offer_id="off-above",
        grade="pro",
        owner="seller-3",
        provider="p3",
        model="m3",
        limit_price=60_000_000,
        max_concurrency=5,
    )
    for fid in ("off-dear", "off-cheap", "off-above"):
        book.resume_offer(fid)

    # 1. Full fill across two offers: cheaper first, every grant at buyer's limit (50M, not 40M).
    book.place_order(
        order_id="ord-full",
        grade="pro",
        owner="buyer-1",
        batch_id="batch-full",
        limit_price=50_000_000,
        quantity=5,
        hold_microdollars=5_000,
        lifetime_seconds=60,
    )
    book.record_hold_result("ord-full", refused=False)

    res_full = book.fill_instant("ord-full")
    assert res_full.ran is True
    assert res_full.halted is False
    assert res_full.self_match_blocked == ()
    assert res_full.round is not None
    assert (
        res_full.round.price,
        res_full.round.volume,
        res_full.round.demand_at_price,
        res_full.round.supply_at_price,
    ) == (50_000_000, 5, 5, 13)
    assert [(g.offer_id, g.quantity, g.price) for g in res_full.grants] == [
        ("off-cheap", 3, 50_000_000),
        ("off-dear", 2, 50_000_000),
    ]
    assert res_full.order.state == OrderState(OrderStatus.EXPIRED, 5, 0, 5, 0)
    assert res_full.order.state.closed == 0
    assert book.get_order("ord-full") == res_full.order
    full_exp_events = [e for e in env.list_events(order_id="ord-full") if e[0] == "order_expired"]
    assert len(full_exp_events) == 1
    assert full_exp_events[0][6] == {
        "on_deadline": "spot",
        "closed_open": 0,
        "granted_remaining": 5,
    }
    off_cheap = book.get_offer("off-cheap")
    off_dear = book.get_offer("off-dear")
    off_above = book.get_offer("off-above")
    assert off_cheap is not None and off_cheap.in_flight == 3
    assert off_dear is not None and off_dear.in_flight == 2
    assert off_above is not None and off_above.in_flight == 0
    assert [row.kind for row in book.list_order_outbox("ord-full")] == [OutboxKind.HOLD]

    # 2. Partial fill: off-cheap is full, off-dear has 8 free, order wants 12 -> 8 granted, 4 expired.
    book.place_order(
        order_id="ord-partial",
        grade="pro",
        owner="buyer-2",
        batch_id="batch-partial",
        limit_price=50_000_000,
        quantity=12,
        hold_microdollars=12_000,
        lifetime_seconds=60,
    )
    book.record_hold_result("ord-partial", refused=False)

    res_part = book.fill_instant("ord-partial")
    assert res_part.ran is True
    assert res_part.round is not None
    assert (
        res_part.round.price,
        res_part.round.volume,
        res_part.round.demand_at_price,
        res_part.round.supply_at_price,
    ) == (50_000_000, 8, 12, 8)
    assert [(g.offer_id, g.quantity, g.price) for g in res_part.grants] == [
        ("off-dear", 8, 50_000_000),
    ]
    assert res_part.order.state == OrderState(OrderStatus.EXPIRED, 12, 0, 8, 0)
    assert book.get_order("ord-partial") == res_part.order
    off_dear_after = book.get_offer("off-dear")
    assert off_dear_after is not None and off_dear_after.in_flight == 10
    # Granted work is still outstanding, so no release outbox row yet.
    assert [row.kind for row in book.list_order_outbox("ord-partial")] == [OutboxKind.HOLD]
    part_exp_events = [e for e in env.list_events(order_id="ord-partial") if e[0] == "order_expired"]
    assert len(part_exp_events) == 1
    assert part_exp_events[0][6] == {
        "on_deadline": "spot",
        "closed_open": 4,
        "granted_remaining": 8,
    }

    # 3. Compare unfilled instant expiry outbox + events against deadline expiry in run_round.
    book.place_order(
        order_id="ord-exp-instant",
        grade="pro",
        owner="buyer-3",
        batch_id="batch-exp-instant",
        limit_price=20_000_000,
        quantity=4,
        hold_microdollars=4_000,
        lifetime_seconds=60,
        on_deadline=OnDeadline.SPOT,
    )
    book.record_hold_result("ord-exp-instant", refused=False)
    res_zero = book.fill_instant("ord-exp-instant")
    assert res_zero.ran is True
    assert res_zero.round is None
    assert res_zero.grants == ()
    assert res_zero.order.state == OrderState(OrderStatus.EXPIRED, 4, 0, 0, 0)

    book.place_order(
        order_id="ord-exp-round",
        grade="pro",
        owner="buyer-4",
        batch_id="batch-exp-round",
        limit_price=20_000_000,
        quantity=4,
        hold_microdollars=4_000,
        lifetime_seconds=60,
        on_deadline=OnDeadline.SPOT,
    )
    book.record_hold_result("ord-exp-round", refused=False)
    env.expire_order_deadline("ord-exp-round")
    r_exp = book.run_round("pro")
    assert "ord-exp-round" in r_exp.expired_order_ids

    inst_outbox = book.list_order_outbox("ord-exp-instant")
    round_outbox = book.list_order_outbox("ord-exp-round")
    assert [
        (r.kind, r.grant_id, r.amount_microdollars, r.provider_microdollars, r.fee_microdollars, r.refused)
        for r in inst_outbox
    ] == [
        (r.kind, r.grant_id, r.amount_microdollars, r.provider_microdollars, r.fee_microdollars, r.refused)
        for r in round_outbox
    ]
    assert inst_outbox[1].kind is OutboxKind.RELEASE
    assert inst_outbox[1].idempotency_key == "release:ord-exp-instant"
    assert round_outbox[1].idempotency_key == "release:ord-exp-round"

    inst_ev = [e for e in env.list_events(order_id="ord-exp-instant") if e[0] == "order_expired"]
    round_ev = [e for e in env.list_events(order_id="ord-exp-round") if e[0] == "order_expired"]
    assert len(inst_ev) == 1 and len(round_ev) == 1
    assert inst_ev[0][6] == round_ev[0][6] == {
        "on_deadline": "spot",
        "closed_open": 4,
        "granted_remaining": 0,
    }

    # 4. Pegged order and pegged offer resolve limits the same way as run_round.
    book.add_grade("peg-grade")
    index_level = 133_000_000
    offer_peg_bps = 5_000
    bid_peg_bps = 8_000
    expected_bid_price = price_at(index_level, bid_peg_bps)
    higher_ceiling = expected_bid_price + 1_000_000

    book.place_offer(
        offer_id="off-peg",
        grade="peg-grade",
        owner="seller-peg",
        provider="p-peg",
        model="m-peg",
        limit_bps=offer_peg_bps,
        max_concurrency=5,
    )
    book.resume_offer("off-peg")
    book.place_order(
        order_id="ord-peg",
        grade="peg-grade",
        owner="buyer-peg",
        batch_id="batch-peg",
        limit_price=higher_ceiling,
        limit_bps=bid_peg_bps,
        quantity=3,
        hold_microdollars=10_000,
        lifetime_seconds=60,
    )
    book.record_hold_result("ord-peg", refused=False)

    res_peg = book.fill_instant("ord-peg", index_level=index_level)
    assert res_peg.ran is True
    assert res_peg.round is not None
    assert res_peg.round.index_level == index_level
    assert res_peg.round.price == pegged_bid_limit(index_level, bid_peg_bps, higher_ceiling)
    assert res_peg.round.price == expected_bid_price
    assert res_peg.grants[0].price == expected_bid_price

    env.assert_invariants()


def test_fill_instant_does_not_touch_other_buyers_resting_order(env: BookEnv) -> None:
    """(b) A solo round never touches another buyer's resting order. Against a
    resting limit of 90, an Instant order at 50 trades nothing (the floor is 99,
    10% over the waiting bid); one at 99 trades, and the resting order is
    unchanged either way."""
    book = env.book
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-1",
        grade="pro",
        owner="seller-1",
        provider="p1",
        model="m1",
        limit_price=30_000_000,
        max_concurrency=4,
    )
    book.resume_offer("off-1")

    book.place_order(
        order_id="ord-resting",
        grade="pro",
        owner="buyer-resting",
        batch_id="batch-resting",
        limit_price=90_000_000,
        quantity=5,
        hold_microdollars=50_000,
        lifetime_seconds=3600,
    )
    book.record_hold_result("ord-resting", refused=False)
    resting_before = book.get_order("ord-resting")
    resting_events_before = env.list_events(order_id="ord-resting")

    book.place_order(
        order_id="ord-instant",
        grade="pro",
        owner="buyer-instant",
        batch_id="batch-instant",
        limit_price=50_000_000,
        quantity=3,
        hold_microdollars=30_000,
        lifetime_seconds=60,
    )
    book.record_hold_result("ord-instant", refused=False)

    below = book.fill_instant("ord-instant")
    assert below.ran is True and below.round is None and below.grants == ()
    assert below.order.state == OrderState(OrderStatus.EXPIRED, 3, 0, 0, 0)
    assert book.get_order("ord-resting") == resting_before

    book.place_order(
        order_id="ord-instant-99",
        grade="pro",
        owner="buyer-instant",
        batch_id="batch-instant-99",
        limit_price=99_000_000,
        quantity=3,
        hold_microdollars=60_000,
        lifetime_seconds=60,
    )
    book.record_hold_result("ord-instant-99", refused=False)

    res = book.fill_instant("ord-instant-99")
    assert res.ran is True
    assert res.round is not None and res.round.price == 99_000_000 and res.round.volume == 3
    assert res.order.state == OrderState(OrderStatus.EXPIRED, 3, 0, 3, 0)
    assert res.order.state.closed == 0

    assert book.get_order("ord-resting") == resting_before
    assert book.list_order_grants("ord-resting") == ()
    assert env.list_events(order_id="ord-resting") == resting_events_before

    env.assert_invariants()


def test_fill_instant_leaves_last_cleared_at_unchanged_and_scheduled_round_still_clears(
    env: BookEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """(c) last_cleared_at is untouched by solo rounds, and once_per_minute scheduled rounds
    still clear before and after solo rounds in the same minute."""
    book = env.book
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-1",
        grade="pro",
        owner="seller-1",
        provider="p1",
        model="m1",
        limit_price=30_000_000,
        max_concurrency=20,
    )
    book.resume_offer("off-1")

    t_place = datetime(2030, 6, 1, 11, 59, 50, tzinfo=UTC)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_place)
        # Each Instant order bids more than 10% over every order waiting
        # beside it, so it clears the Instant floor (clearing.instant_floor).
        for oid, limit in (("ord-inst-before", 60_000_000), ("ord-sched-1", 50_000_000)):
            book.place_order(
                order_id=oid,
                grade="pro",
                owner=f"buyer-{oid}",
                batch_id=f"batch-{oid}",
                limit_price=limit,
                quantity=2,
                hold_microdollars=10_000,
                lifetime_seconds=3600,
            )
            book.record_hold_result(oid, refused=False)

    # 1. Solo round at 12:00:05 before any scheduled round: last_cleared_at stays None.
    t_120005 = datetime(2030, 6, 1, 12, 0, 5, tzinfo=UTC)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_120005)
        solo1 = book.fill_instant("ord-inst-before")
    assert solo1.ran is True and solo1.round is not None
    assert solo1.round.cleared_at == t_120005
    grade_after_solo1 = book.get_grade("pro")
    assert grade_after_solo1 is not None and grade_after_solo1.last_cleared_at is None

    # 2. Scheduled round in the SAME minute (12:00:20) still clears with once_per_minute=True.
    t_120020 = datetime(2030, 6, 1, 12, 0, 20, tzinfo=UTC)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_120020)
        sched1 = book.run_round("pro", once_per_minute=True)
    assert sched1.too_soon is False and sched1.round is not None
    assert sched1.round.cleared_at == t_120020
    assert sched1.round.price == 30_000_000
    grade_after_sched1 = book.get_grade("pro")
    assert grade_after_sched1 is not None and grade_after_sched1.last_cleared_at == t_120020

    # Place fresh orders after sched1 for the subsequent solo rounds.
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_120020)
        for oid, limit in (("ord-inst-after", 70_000_000), ("ord-inst-same-ts", 60_000_000)):
            book.place_order(
                order_id=oid,
                grade="pro",
                owner=f"buyer-{oid}",
                batch_id=f"batch-{oid}",
                limit_price=limit,
                quantity=2,
                hold_microdollars=10_000,
                lifetime_seconds=3600,
            )
            book.record_hold_result(oid, refused=False)

    # 3. Solo round in the SAME minute (12:00:35) is NOT refused and leaves last_cleared_at at 12:00:20.
    t_120035 = datetime(2030, 6, 1, 12, 0, 35, tzinfo=UTC)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_120035)
        solo2 = book.fill_instant("ord-inst-after")
    assert solo2.ran is True and solo2.round is not None
    assert solo2.round.cleared_at == t_120035
    grade_after_solo2 = book.get_grade("pro")
    assert grade_after_solo2 is not None and grade_after_solo2.last_cleared_at == t_120020

    # 4. Solo round at the EXACT same microsecond as sched1 bumps cleared_at by 1us without failing.
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_120020)
        solo_same = book.fill_instant("ord-inst-same-ts")
    assert solo_same.ran is True and solo_same.round is not None
    assert solo_same.round.cleared_at == t_120020 + timedelta(microseconds=1)
    grade_after_same = book.get_grade("pro")
    assert grade_after_same is not None and grade_after_same.last_cleared_at == t_120020

    # 5. A second scheduled round in 12:00 is still refused as too_soon, and 12:01 clears normally.
    t_120045 = datetime(2030, 6, 1, 12, 0, 45, tzinfo=UTC)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_120045)
        sched_soon = book.run_round("pro", once_per_minute=True)
    assert sched_soon.too_soon is True and sched_soon.round is None

    t_120105 = datetime(2030, 6, 1, 12, 1, 5, tzinfo=UTC)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_120105)
        sched2 = book.run_round("pro", once_per_minute=True)
    assert sched2.too_soon is False and sched2.round is not None
    grade_after_sched2 = book.get_grade("pro")
    assert grade_after_sched2 is not None and grade_after_sched2.last_cleared_at == t_120105

    env.assert_invariants()


def test_fill_instant_halted_grade_and_stopped_fence(env: BookEnv) -> None:
    """(d) Halted grade expires the order without trading; stopped book refuses with BookStopped."""
    book = env.book
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-1",
        grade="pro",
        owner="seller-1",
        provider="p1",
        model="m1",
        limit_price=30_000_000,
        max_concurrency=5,
    )
    book.resume_offer("off-1")

    book.place_order(
        order_id="ord-halted",
        grade="pro",
        owner="buyer-1",
        batch_id="batch-halted",
        limit_price=50_000_000,
        quantity=3,
        hold_microdollars=3_000,
        lifetime_seconds=60,
    )
    book.record_hold_result("ord-halted", refused=False)

    book.halt_grade("pro", "incident")
    res = book.fill_instant("ord-halted")
    assert res.ran is True
    assert res.halted is True
    assert res.round is None
    assert res.grants == ()
    assert res.order.state == OrderState(OrderStatus.EXPIRED, 3, 0, 0, 0)
    with env.pool.connection() as conn:
        assert conn.execute("SELECT count(*) FROM auction_clears").fetchone() == (0,)
    assert [row.kind for row in book.list_order_outbox("ord-halted")] == [
        OutboxKind.HOLD,
        OutboxKind.RELEASE,
    ]
    off = book.get_offer("off-1")
    assert off is not None and off.in_flight == 0

    book.resume_grade("pro")
    # expire_only=True on an unhalted grade shares the halted branch: ends unfilled, no clear row,
    # same release and order_expired event, and refuses with BookStopped when the book is stopped.
    book.place_order(
        order_id="ord-expire-only",
        grade="pro",
        owner="buyer-exp-only",
        batch_id="batch-expire-only",
        limit_price=50_000_000,
        quantity=3,
        hold_microdollars=3_000,
        lifetime_seconds=60,
    )
    book.record_hold_result("ord-expire-only", refused=False)
    res_eo = book.fill_instant("ord-expire-only", expire_only=True)
    assert res_eo.ran is True
    assert res_eo.halted is False
    assert res_eo.round is None
    assert res_eo.grants == ()
    assert res_eo.order.state == OrderState(OrderStatus.EXPIRED, 3, 0, 0, 0)
    with env.pool.connection() as conn:
        assert conn.execute("SELECT count(*) FROM auction_clears").fetchone() == (0,)
    assert [row.kind for row in book.list_order_outbox("ord-expire-only")] == [
        OutboxKind.HOLD,
        OutboxKind.RELEASE,
    ]
    halted_ev = [e for e in env.list_events(order_id="ord-halted") if e[0] == "order_expired"]
    eo_ev = [e for e in env.list_events(order_id="ord-expire-only") if e[0] == "order_expired"]
    assert len(halted_ev) == 1 and len(eo_ev) == 1
    assert eo_ev[0][6] == halted_ev[0][6]
    off_after_eo = book.get_offer("off-1")
    assert off_after_eo is not None and off_after_eo.in_flight == 0

    book.place_order(
        order_id="ord-fenced",
        grade="pro",
        owner="buyer-2",
        batch_id="batch-fenced",
        limit_price=50_000_000,
        quantity=2,
        hold_microdollars=2_000,
        lifetime_seconds=60,
    )
    book.record_hold_result("ord-fenced", refused=False)

    with env.pool.connection() as conn, conn.transaction():
        conn.execute(
            "UPDATE auction_fence SET stopped_at = now(), stop_reason = 'restored', stop_ledger_mark = 1"
        )
    with pytest.raises(BookStopped) as exc_info:
        book.fill_instant("ord-fenced")
    assert exc_info.value.reason == "stopped"
    with pytest.raises(BookStopped) as exc_info_eo:
        book.fill_instant("ord-fenced", expire_only=True)
    assert exc_info_eo.value.reason == "stopped"
    still_new = book.get_order("ord-fenced")
    assert still_new is not None and still_new.state.status is OrderStatus.NEW

    with env.pool.connection() as conn, conn.transaction():
        conn.execute(
            "UPDATE auction_fence SET stopped_at = NULL, stop_reason = '', stop_ledger_mark = NULL"
        )
    env.assert_invariants()


def test_fill_instant_no_usable_offer_writes_no_clear_row_and_expires(env: BookEnv) -> None:
    """(e) Above limit, full, paused, only buyer's own, and buyer's own alongside another:
    none writes a clear row, and each order ends expired with hold released."""
    book = env.book
    book.add_grade("pro")

    def _place_funded(oid: str, owner: str, limit_price: int, *, limit_bps: int | None = None) -> None:
        book.place_order(
            order_id=oid,
            grade="pro",
            owner=owner,
            batch_id=f"batch-{oid}",
            limit_price=limit_price,
            limit_bps=limit_bps,
            quantity=2,
            hold_microdollars=2_000,
            lifetime_seconds=60,
        )
        book.record_hold_result(oid, refused=False)

    def _clear_count() -> int:
        with env.pool.connection() as conn:
            row = conn.execute("SELECT count(*) FROM auction_clears WHERE grade = 'pro'").fetchone()
            assert row is not None
            return int(row[0])

    # 1. Paused offer only.
    book.place_offer(
        offer_id="off-paused",
        grade="pro",
        owner="seller-1",
        provider="p1",
        model="m1",
        limit_price=20_000_000,
        max_concurrency=5,
    )
    _place_funded("ord-paused", "buyer-1", 50_000_000)
    r_paused = book.fill_instant("ord-paused")
    assert r_paused.ran is True and r_paused.round is None and r_paused.grants == ()
    assert r_paused.order.state == OrderState(OrderStatus.EXPIRED, 2, 0, 0, 0)
    assert _clear_count() == 0

    # 2. Live offer above buyer's limit.
    book.place_offer(
        offer_id="off-expensive",
        grade="pro",
        owner="seller-2",
        provider="p2",
        model="m2",
        limit_price=80_000_000,
        max_concurrency=5,
    )
    book.resume_offer("off-expensive")
    _place_funded("ord-above", "buyer-2", 50_000_000)
    r_above = book.fill_instant("ord-above")
    assert r_above.ran is True and r_above.round is None and r_above.grants == ()
    assert r_above.order.state == OrderState(OrderStatus.EXPIRED, 2, 0, 0, 0)
    assert _clear_count() == 0

    # 3. Live offer with zero free capacity (max_concurrency=0).
    book.place_offer(
        offer_id="off-full",
        grade="pro",
        owner="seller-3",
        provider="p3",
        model="m3",
        limit_price=20_000_000,
        max_concurrency=0,
    )
    book.resume_offer("off-full")
    _place_funded("ord-full-offer", "buyer-3", 50_000_000)
    r_full = book.fill_instant("ord-full-offer")
    assert r_full.ran is True and r_full.round is None and r_full.grants == ()
    assert r_full.order.state == OrderState(OrderStatus.EXPIRED, 2, 0, 0, 0)
    assert _clear_count() == 0

    # 4. Only the buyer's own offer is usable (plus paused/expensive/full ones).
    book.place_offer(
        offer_id="off-own",
        grade="pro",
        owner="self-acct",
        provider="p-self",
        model="m-self",
        limit_price=20_000_000,
        max_concurrency=5,
    )
    book.resume_offer("off-own")
    _place_funded("ord-own-only", "self-acct", 50_000_000)
    r_own = book.fill_instant("ord-own-only")
    assert r_own.ran is True and r_own.round is None and r_own.grants == ()
    assert r_own.self_match_blocked == ("ord-own-only",)
    assert r_own.order.state == OrderState(OrderStatus.EXPIRED, 2, 0, 0, 0)
    assert _clear_count() == 0

    # 5. Pegged order when index_level is None sits out and expires without a clear row.
    book.resume_offer("off-paused")  # now live at 20M
    _place_funded("ord-peg-no-idx", "buyer-5", 50_000_000, limit_bps=8_000)
    r_peg_none = book.fill_instant("ord-peg-no-idx", index_level=None)
    assert r_peg_none.ran is True and r_peg_none.round is None and r_peg_none.grants == ()
    assert r_peg_none.order.state == OrderState(OrderStatus.EXPIRED, 2, 0, 0, 0)
    assert _clear_count() == 0

    # 6. Buyer's own offer alongside another seller's usable offer: same self-match rule as clear().
    _place_funded("ord-own-with-other", "self-acct", 50_000_000)
    r_own_other = book.fill_instant("ord-own-with-other")
    assert r_own_other.ran is True and r_own_other.round is None and r_own_other.grants == ()
    assert r_own_other.self_match_blocked == ("ord-own-with-other",)
    assert r_own_other.order.state == OrderState(OrderStatus.EXPIRED, 2, 0, 0, 0)
    assert _clear_count() == 0

    env.assert_invariants()


def test_fill_instant_second_call_and_pending_new_do_nothing(env: BookEnv) -> None:
    """(f) A pending_new order or a second call on an already-ended/filled order writes nothing."""
    book = env.book
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-1",
        grade="pro",
        owner="seller-1",
        provider="p1",
        model="m1",
        limit_price=30_000_000,
        max_concurrency=5,
    )
    book.resume_offer("off-1")

    # 1. pending_new -> does nothing.
    book.place_order(
        order_id="ord-1",
        grade="pro",
        owner="buyer-1",
        batch_id="batch-1",
        limit_price=50_000_000,
        quantity=2,
        hold_microdollars=2_000,
        lifetime_seconds=60,
    )
    counts_before_pending = _table_row_counts(env.pool)
    r_pending = book.fill_instant("ord-1")
    assert r_pending.ran is False
    assert r_pending.round is None
    assert r_pending.grants == ()
    assert r_pending.self_match_blocked == ()
    assert r_pending.order.state == OrderState(OrderStatus.PENDING_NEW, 2, 2, 0, 0)
    assert _table_row_counts(env.pool) == counts_before_pending

    # 2. Fund, run once (matches whole and ends expired), then second call does nothing.
    book.record_hold_result("ord-1", refused=False)
    r_first = book.fill_instant("ord-1")
    assert r_first.ran is True and r_first.order.state == OrderState(OrderStatus.EXPIRED, 2, 0, 2, 0)
    counts_after_first = _table_row_counts(env.pool)
    r_second = book.fill_instant("ord-1")
    assert r_second.ran is False
    assert r_second.round is None
    assert r_second.grants == ()
    assert r_second.order == r_first.order
    assert _table_row_counts(env.pool) == counts_after_first

    # 3. Expired order -> second call does nothing.
    book.place_order(
        order_id="ord-2",
        grade="pro",
        owner="buyer-2",
        batch_id="batch-2",
        limit_price=10_000_000,
        quantity=2,
        hold_microdollars=2_000,
        lifetime_seconds=60,
    )
    book.record_hold_result("ord-2", refused=False)
    r_exp = book.fill_instant("ord-2")
    assert r_exp.ran is True and r_exp.order.state.status is OrderStatus.EXPIRED
    counts_after_exp = _table_row_counts(env.pool)
    r_exp2 = book.fill_instant("ord-2")
    assert r_exp2.ran is False and r_exp2.order == r_exp.order
    assert _table_row_counts(env.pool) == counts_after_exp

    env.assert_invariants()


def test_fill_instant_concurrency_with_run_round_and_competing_solo_rounds(
    env: BookEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """(g) Solo round + scheduled round started together both finish without double-granting,
    and two competing solo rounds against a 1-slot offer produce exactly one grant."""
    # A solo round here waits behind another round on purpose. On a slow runner
    # that wait must not run into the 3 second lock wait limit, which has its
    # own tests below.
    monkeypatch.setattr(book_mod, "INSTANT_LOCK_TIMEOUT_MS", 120_000)
    book = env.book
    book.add_grade("pro")
    book.add_grade("pro-two")

    # Part 1: Solo round and scheduled round started together across 8 trials, each on a 1-slot offer.
    pool2 = env.make_pool(max_size=4, lock_timeout_ms=30_000)
    book2 = AuctionBook(pool2)
    try:
        for i in range(8):
            grade = f"race-{i}"
            book.add_grade(grade)
            book.place_offer(
                offer_id=f"off-{grade}",
                grade=grade,
                owner="seller-1",
                provider="p1",
                model="m1",
                limit_price=30_000_000,
                max_concurrency=1,
            )
            book.resume_offer(f"off-{grade}")
            book.place_order(
                order_id=f"ord-sched-{i}",
                grade=grade,
                owner="buyer-sched",
                batch_id=f"batch-sched-{i}",
                limit_price=50_000_000,
                quantity=1,
                hold_microdollars=1_000,
                lifetime_seconds=3600,
            )
            book.place_order(
                order_id=f"ord-solo-{i}",
                grade=grade,
                owner="buyer-solo",
                batch_id=f"batch-solo-{i}",
                limit_price=60_000_000,
                quantity=1,
                hold_microdollars=1_000,
                lifetime_seconds=60,
            )
            book.record_hold_result(f"ord-sched-{i}", refused=False)
            book.record_hold_result(f"ord-solo-{i}", refused=False)

            barrier = threading.Barrier(2)
            round_out: list[RoundResult] = []
            solo_out: list[InstantResult] = []
            errors_seen: list[BaseException] = []

            def _run_scheduled(
                g: str = grade,
                b: threading.Barrier = barrier,
                out: list[RoundResult] = round_out,
                errs: list[BaseException] = errors_seen,
            ) -> None:
                try:
                    b.wait(timeout=HANG)
                    out.append(book.run_round(g))
                except BaseException as exc:
                    errs.append(exc)

            def _run_solo(
                oid: str = f"ord-solo-{i}",
                b: threading.Barrier = barrier,
                out: list[InstantResult] = solo_out,
                errs: list[BaseException] = errors_seen,
            ) -> None:
                try:
                    b.wait(timeout=HANG)
                    out.append(book2.fill_instant(oid))
                except BaseException as exc:
                    errs.append(exc)

            t_sched = threading.Thread(target=_run_scheduled)
            t_solo = threading.Thread(target=_run_solo)
            t_sched.start()
            t_solo.start()
            t_sched.join(timeout=HANG)
            t_solo.join(timeout=HANG)
            assert not t_sched.is_alive() and not t_solo.is_alive()
            assert errors_seen == [], errors_seen
            assert len(round_out) == 1 and len(solo_out) == 1

            offer = book.get_offer(f"off-{grade}")
            assert offer is not None
            assert offer.in_flight == 1
            assert offer.in_flight <= offer.max_concurrency
            total_grants = len(round_out[0].grants) + len(solo_out[0].grants)
            assert total_grants == 1

        # Part 1b: Deterministic overlap while run_round holds the grade lock FOR NO KEY UPDATE NOWAIT
        # (paused on a separate order row), a solo round completes on its own order without conflicting.
        book.place_offer(
            offer_id="off-overlap",
            grade="pro",
            owner="seller-1",
            provider="p1",
            model="m1",
            limit_price=30_000_000,
            max_concurrency=1,
        )
        book.resume_offer("off-overlap")
        book.place_order(
            order_id="ord-a-sched",
            grade="pro",
            owner="buyer-1",
            batch_id="batch-a-sched",
            limit_price=50_000_000,
            quantity=1,
            hold_microdollars=1_000,
            lifetime_seconds=3600,
        )
        book.place_order(
            order_id="ord-z-solo",
            grade="pro",
            owner="buyer-2",
            batch_id="batch-z-solo",
            limit_price=60_000_000,
            quantity=1,
            hold_microdollars=1_000,
            lifetime_seconds=60,
        )
        book.record_hold_result("ord-a-sched", refused=False)
        book.record_hold_result("ord-z-solo", refused=False)

        overlap_round: list[RoundResult] = []
        overlap_err: list[BaseException] = []
        with env.open_raw_connection(autocommit=False, lock_timeout_ms=30_000) as blocker:
            pid_row = blocker.execute("SELECT pg_backend_pid()").fetchone()
            assert pid_row is not None
            blocker_pid = int(pid_row[0])
            blocker.execute(
                "SELECT 1 FROM auction_orders WHERE order_id = 'ord-a-sched' FOR NO KEY UPDATE"
            )

            def _held_round() -> None:
                try:
                    overlap_round.append(book.run_round("pro"))
                except BaseException as exc:
                    overlap_err.append(exc)

            t_held = threading.Thread(target=_held_round)
            t_held.start()
            try:
                with env.open_raw_connection(autocommit=True) as observer:
                    _wait_until_blocked_by(observer, blocker_pid, worker=t_held)
                # run_round now holds auction_grades FOR NO KEY UPDATE NOWAIT and waits on ord-a-sched.
                # fill_instant on ord-z-solo must NOT conflict with the grade lock and completes now!
                solo_res = book2.fill_instant("ord-z-solo")
                assert solo_res.ran is True
                assert len(solo_res.grants) == 1
                assert solo_res.grants[0].price == 60_000_000
            finally:
                blocker.rollback()
                t_held.join(timeout=HANG)
                assert not t_held.is_alive()

        assert overlap_err == [], overlap_err
        assert len(overlap_round) == 1
        assert overlap_round[0].grants == ()
        overlap_offer = book.get_offer("off-overlap")
        assert overlap_offer is not None and overlap_offer.in_flight == 1

        # Part 2: Two solo rounds for two orders against one offer with one free slot,
        # deterministic via events + pg_blocking_pids (no sleep-based race).
        book.place_offer(
            offer_id="off-one-slot",
            grade="pro-two",
            owner="seller-1",
            provider="p1",
            model="m1",
            limit_price=30_000_000,
            max_concurrency=1,
        )
        book.resume_offer("off-one-slot")
        # ord-two-1 bids more than 10% over ord-two-2, which is still waiting
        # when ord-two-1's solo round reads the book, so it clears the Instant
        # floor. ord-two-2's solo round reads the book after ord-two-1's has
        # ended it, so only the one slot stops ord-two-2.
        for oid, limit in (("ord-two-1", 60_000_000), ("ord-two-2", 50_000_000)):
            book.place_order(
                order_id=oid,
                grade="pro-two",
                owner=f"buyer-{oid}",
                batch_id=f"batch-{oid}",
                limit_price=limit,
                quantity=1,
                hold_microdollars=1_000,
                lifetime_seconds=60,
            )
            book.record_hold_result(oid, refused=False)

        solo1_holding_offer = threading.Event()
        release_solo1 = threading.Event()
        solo1_pid: list[int] = []
        solo1_out: list[InstantResult] = []
        solo2_out: list[InstantResult] = []
        solo_errors: list[BaseException] = []

        orig_clock_timestamp = book_mod._clock_timestamp
        orig_clear_solo = book_mod.clear_solo

        def _hook_clock_two(conn: psycopg.Connection[Any]) -> datetime:
            if threading.current_thread().name == "solo-two-1":
                row = conn.execute("SELECT pg_backend_pid()").fetchone()
                assert row is not None
                solo1_pid.append(int(row[0]))
            return orig_clock_timestamp(conn)

        def _hook_clear_two(bid: Any, asks: Any, **kwargs: Any) -> Any:
            if threading.current_thread().name == "solo-two-1":
                solo1_holding_offer.set()
                assert release_solo1.wait(timeout=HANG), "timed out releasing solo-two-1"
            return orig_clear_solo(bid, asks, **kwargs)

        def _solo_worker_1() -> None:
            try:
                solo1_out.append(book.fill_instant("ord-two-1"))
            except BaseException as exc:
                solo_errors.append(exc)
            finally:
                solo1_holding_offer.set()

        def _solo_worker_2() -> None:
            try:
                solo2_out.append(book2.fill_instant("ord-two-2"))
            except BaseException as exc:
                solo_errors.append(exc)

        solo2_blocked = False
        with monkeypatch.context() as mp:
            mp.setattr(book_mod, "_clock_timestamp", _hook_clock_two)
            mp.setattr(book_mod, "clear_solo", _hook_clear_two)

            ta = threading.Thread(target=_solo_worker_1, name="solo-two-1")
            tb = threading.Thread(target=_solo_worker_2, name="solo-two-2")
            ta.start()
            try:
                assert solo1_holding_offer.wait(timeout=HANG)
                assert solo_errors == [], solo_errors
                assert len(solo1_pid) == 1

                # solo-two-1 now holds FOR NO KEY UPDATE on off-one-slot (in_flight=0).
                # Start solo-two-2; it must block in PostgreSQL on solo-two-1's offer lock.
                tb.start()
                with env.open_raw_connection(autocommit=True) as observer:
                    solo2_blocked = _wait_until_blocked_or_exited(observer, solo1_pid[0], tb)
            finally:
                release_solo1.set()
                ta.join(timeout=HANG)
                if tb.ident is not None:
                    tb.join(timeout=HANG)

        assert not ta.is_alive() and not tb.is_alive()
        assert solo_errors == [], solo_errors
        assert len(solo1_out) == 1 and len(solo2_out) == 1
        res1, res2 = solo1_out[0], solo2_out[0]

        assert len(res1.grants) + len(res2.grants) == 1
        assert len(res1.grants) == 1
        assert res1.grants[0].price == 60_000_000
        assert res1.order.state == OrderState(OrderStatus.EXPIRED, 1, 0, 1, 0)
        assert res1.order.state.closed == 0

        assert res2.grants == ()
        assert res2.round is None
        assert res2.order.state == OrderState(OrderStatus.EXPIRED, 1, 0, 0, 0)
        assert res2.order.state.closed == 1
        assert [row.kind for row in book.list_order_outbox("ord-two-2")] == [
            OutboxKind.HOLD,
            OutboxKind.RELEASE,
        ]
        off_one = book.get_offer("off-one-slot")
        assert off_one is not None and off_one.in_flight == 1
        assert off_one.in_flight <= off_one.max_concurrency
        assert solo2_blocked is True
    finally:
        pool2.close()

    env.assert_invariants()


def test_fill_instant_grants_claim_settle_and_charge_at_buyers_limit(env: BookEnv) -> None:
    """(i) Solo round grants claim, settle, and charge via existing paths at the buyer's limit."""
    book = env.book
    book.add_grade("pro")
    offer_price = 30_000_000
    buyer_limit = 50_000_000
    book.place_offer(
        offer_id="off-1",
        grade="pro",
        owner="seller-1",
        provider="p1",
        model="m1",
        limit_price=offer_price,
        max_concurrency=5,
    )
    book.resume_offer("off-1")

    requests = [(10_000, 2_000), (10_000, 2_000)]
    hold = order_hold_microdollars(buyer_limit, requests)
    book.place_order(
        order_id="ord-e2e",
        grade="pro",
        owner="buyer-1",
        batch_id="batch-e2e",
        limit_price=buyer_limit,
        quantity=2,
        hold_microdollars=hold,
        lifetime_seconds=60,
    )
    book.record_hold_result("ord-e2e", refused=False)

    instant_res = book.fill_instant("ord-e2e")
    assert instant_res.ran is True
    assert len(instant_res.grants) == 1
    grant = instant_res.grants[0]
    assert grant.price == buyer_limit

    claimed = book.claim_grants("gw-1", limit=5, lease_seconds=300, order_id="ord-e2e")
    assert len(claimed) == 1 and claimed[0].grant_id == grant.grant_id

    settled = book.settle_grant(
        grant.grant_id,
        "gw-1",
        delivered_quantity=2,
        input_tokens=8_000,
        output_tokens=1_500,
        cached_tokens=2_000,
        fee_bps=550,
    )
    expected_charge = usage_cost_microdollars(
        buyer_limit,
        input_tokens=8_000,
        output_tokens=1_500,
        cached_tokens=2_000,
    )
    offer_charge = usage_cost_microdollars(
        offer_price,
        input_tokens=8_000,
        output_tokens=1_500,
        cached_tokens=2_000,
    )
    assert expected_charge > offer_charge
    assert settled.charged_microdollars == expected_charge
    expected_provider, expected_fee = split_fee(expected_charge, 550)

    outbox = book.list_order_outbox("ord-e2e")
    assert [row.kind for row in outbox] == [OutboxKind.HOLD, OutboxKind.CHARGE, OutboxKind.RELEASE]
    assert outbox[1].amount_microdollars == expected_charge
    assert outbox[1].provider_microdollars == expected_provider
    assert outbox[1].fee_microdollars == expected_fee
    assert outbox[2].amount_microdollars == hold - expected_charge

    final_order = book.get_order("ord-e2e")
    assert final_order is not None
    assert final_order.state == OrderState(OrderStatus.EXPIRED, 2, 0, 0, 2)
    assert final_order.state.closed == 0
    assert final_order.charged_microdollars == expected_charge
    final_offer = book.get_offer("off-1")
    assert final_offer is not None and final_offer.in_flight == 0

    env.assert_invariants()


def test_fill_instant_matched_whole_zero_delivery_lapse_full_partial_and_views(
    env: BookEnv,
) -> None:
    """(A1) A solo-matched Instant order always ends expired; zero delivery and lease lapse
    never reopen it or let a later scheduled round match it; full, partial, and multi-grant
    outcomes write the release exactly once with the right amount; views and ledger worker agree;
    and a scheduled round never produces expired with closed == 0."""
    from trusted_router.storage import InMemoryStore
    from trusted_router.token_auction.ledger import AuctionLedgerWorker, StoreAuctionLedger
    from trusted_router.token_auction.lifecycle import OPEN_ORDER_STATUSES
    from trusted_router.token_auction.views import AuctionViews

    book = env.book
    views = AuctionViews(env.pool)
    book.add_grade("pro")

    book.place_offer(
        offer_id="off-a",
        grade="pro",
        owner="seller-a",
        provider="p-a",
        model="m-a",
        limit_price=30_000_000,
        max_concurrency=2,
        reveal_provider=True,
    )
    book.place_offer(
        offer_id="off-b",
        grade="pro",
        owner="seller-b",
        provider="p-b",
        model="m-b",
        limit_price=35_000_000,
        max_concurrency=3,
    )
    book.resume_offer("off-a")
    book.resume_offer("off-b")

    buyer_limit = 50_000_000

    # 1. Solo-filled order whose provider delivers nothing (settle with zero):
    # stays expired, nothing open, release written once returning whole hold,
    # no later scheduled round sees it.
    hold_zero = order_hold_microdollars(buyer_limit, [(1_000, 200)] * 2)
    book.place_order(
        order_id="ord-solo-zero",
        grade="pro",
        owner="buyer-1",
        batch_id="batch-solo-zero",
        limit_price=buyer_limit,
        quantity=2,
        hold_microdollars=hold_zero,
        lifetime_seconds=3600,
    )
    book.record_hold_result("ord-solo-zero", refused=False)
    res_zero = book.fill_instant("ord-solo-zero")
    assert res_zero.ran is True
    assert res_zero.order.state == OrderState(OrderStatus.EXPIRED, 2, 0, 2, 0)
    assert res_zero.order.state.closed == 0
    assert [row.kind for row in book.list_order_outbox("ord-solo-zero")] == [OutboxKind.HOLD]

    # Ready orders, claim, and renew work on an expired Instant order with closed == 0.
    ready = book.ready_orders(limit=10)
    assert any(r.order_id == "ord-solo-zero" for r in ready)
    claimed_zero = book.claim_grants("gw-1", limit=5, lease_seconds=300, order_id="ord-solo-zero")
    assert len(claimed_zero) == 1
    renewed_zero = book.renew_lease(claimed_zero[0].grant_id, "gw-1", lease_seconds=600)
    assert renewed_zero.status is GrantStatus.CLAIMED

    # Settle with zero delivery.
    settled_zero = book.settle_grant(
        claimed_zero[0].grant_id,
        "gw-1",
        delivered_quantity=0,
        input_tokens=0,
        output_tokens=0,
        fee_bps=550,
    )
    assert settled_zero.status is GrantStatus.SETTLED
    assert settled_zero.charged_microdollars == 0

    ord_zero_after = book.get_order("ord-solo-zero")
    assert ord_zero_after is not None
    assert ord_zero_after.state == OrderState(OrderStatus.EXPIRED, 2, 0, 0, 0)
    assert ord_zero_after.state.open == 0
    assert ord_zero_after.state.closed == 2
    outbox_zero = book.list_order_outbox("ord-solo-zero")
    assert [row.kind for row in outbox_zero] == [OutboxKind.HOLD, OutboxKind.RELEASE]
    assert outbox_zero[1].amount_microdollars == hold_zero

    # Run a later scheduled round with live capacity available: must not match or alter ord-solo-zero.
    events_zero_before = env.list_events(order_id="ord-solo-zero")
    rnd_after_zero = book.run_round("pro")
    assert rnd_after_zero.grants == ()
    assert book.get_order("ord-solo-zero") == ord_zero_after
    assert book.list_order_grants("ord-solo-zero") == (settled_zero,)
    assert book.list_order_outbox("ord-solo-zero") == outbox_zero
    assert env.list_events(order_id="ord-solo-zero") == events_zero_before

    # 2. Solo-filled order whose lease lapses: stays expired, nothing open,
    # release written once returning whole hold, no later scheduled round sees it.
    hold_lapse = order_hold_microdollars(buyer_limit, [(1_000, 200)] * 2)
    book.place_order(
        order_id="ord-solo-lapse",
        grade="pro",
        owner="buyer-1",
        batch_id="batch-solo-lapse",
        limit_price=buyer_limit,
        quantity=2,
        hold_microdollars=hold_lapse,
        lifetime_seconds=3600,
    )
    book.record_hold_result("ord-solo-lapse", refused=False)
    res_lapse = book.fill_instant("ord-solo-lapse")
    assert res_lapse.order.state == OrderState(OrderStatus.EXPIRED, 2, 0, 2, 0)
    assert res_lapse.order.state.closed == 0
    claimed_lapse = book.claim_grants("gw-1", limit=5, lease_seconds=300, order_id="ord-solo-lapse")
    assert len(claimed_lapse) == 1
    env.expire_grant_lease(claimed_lapse[0].grant_id)
    lapsed_res = book.lapse_grants(offered_max_age_seconds=180, grade="pro")
    assert [g.grant_id for g in lapsed_res.grants] == [claimed_lapse[0].grant_id]

    ord_lapse_after = book.get_order("ord-solo-lapse")
    assert ord_lapse_after is not None
    assert ord_lapse_after.state == OrderState(OrderStatus.EXPIRED, 2, 0, 0, 0)
    assert ord_lapse_after.state.open == 0
    assert ord_lapse_after.state.closed == 2
    outbox_lapse = book.list_order_outbox("ord-solo-lapse")
    assert [row.kind for row in outbox_lapse] == [OutboxKind.HOLD, OutboxKind.RELEASE]
    assert outbox_lapse[1].amount_microdollars == hold_lapse

    events_lapse_before = env.list_events(order_id="ord-solo-lapse")
    rnd_after_lapse = book.run_round("pro")
    assert rnd_after_lapse.grants == ()
    assert book.get_order("ord-solo-lapse") == ord_lapse_after
    assert book.list_order_outbox("ord-solo-lapse") == outbox_lapse
    assert env.list_events(order_id="ord-solo-lapse") == events_lapse_before

    # 3. Solo-filled order delivered in full + views + ledger worker check.
    store = InMemoryStore()
    b_user = store.ensure_user("u-a1-buyer", "a1-buyer@example.com")
    b_ws = store.create_workspace(str(b_user.id), "a1-buyer-ws", trial_credit_microdollars=0)
    buyer_ws_id = str(b_ws.id)
    assert store.credit_workspace_once(buyer_ws_id, 50_000_000, "seed-a1-buyer") is True
    s_user = store.ensure_user("u-a1-seller", "a1-seller@example.com")
    s_ws = store.create_workspace(str(s_user.id), "a1-seller-ws", trial_credit_microdollars=0)
    seller_ws_id = str(s_ws.id)
    book.place_offer(
        offer_id="off-ledger",
        grade="pro",
        owner=seller_ws_id,
        provider="p-ledger",
        model="m-ledger",
        limit_price=20_000_000,
        max_concurrency=2,
        reveal_provider=True,
    )
    book.resume_offer("off-ledger")
    worker = AuctionLedgerWorker(book, StoreAuctionLedger(store))

    hold_full = order_hold_microdollars(buyer_limit, [(10_000, 2_000)] * 2)
    book.place_order(
        order_id="ord-solo-full",
        grade="pro",
        owner=buyer_ws_id,
        batch_id="batch-solo-full",
        limit_price=buyer_limit,
        quantity=2,
        hold_microdollars=hold_full,
        lifetime_seconds=3600,
    )
    assert worker.apply("ord-solo-full").hold.applied == 1
    res_full = book.fill_instant("ord-solo-full")
    assert res_full.order.state == OrderState(OrderStatus.EXPIRED, 2, 0, 2, 0)
    assert res_full.order.state.closed == 0

    # Views while granted: omitted from open list and resting_orders, visible in all/get_order_for/order_fills.
    assert views.list_orders(buyer_ws_id, status=OPEN_ORDER_STATUSES) == ()
    all_orders = views.list_orders(buyer_ws_id)
    assert [o.order_id for o in all_orders] == ["ord-solo-full"]
    assert views.get_order_for(buyer_ws_id, "ord-solo-full").state == res_full.order.state
    fills_before = views.order_fills(buyer_ws_id, "ord-solo-full")
    assert len(fills_before) == 1 and fills_before[0].status is GrantStatus.OFFERED
    resting = {r.grade: r for r in book.resting_orders()}
    assert resting["pro"].open_orders == 0 and resting["pro"].open_quantity == 0

    claimed_full = book.claim_grants("gw-1", limit=5, lease_seconds=300, order_id="ord-solo-full")
    assert len(claimed_full) == 1
    settled_full = book.settle_grant(
        claimed_full[0].grant_id,
        "gw-1",
        delivered_quantity=2,
        input_tokens=5_000,
        output_tokens=1_000,
        cached_tokens=500,
        fee_bps=550,
    )
    expected_charge = usage_cost_microdollars(
        buyer_limit, input_tokens=5_000, output_tokens=1_000, cached_tokens=500
    )
    assert settled_full.charged_microdollars == expected_charge
    ord_full_after = book.get_order("ord-solo-full")
    assert ord_full_after is not None
    assert ord_full_after.state == OrderState(OrderStatus.EXPIRED, 2, 0, 0, 2)
    assert ord_full_after.state.done == ord_full_after.state.quantity
    assert ord_full_after.state.closed == 0
    outbox_full = book.list_order_outbox("ord-solo-full")
    assert [row.kind for row in outbox_full] == [
        OutboxKind.HOLD,
        OutboxKind.CHARGE,
        OutboxKind.RELEASE,
    ]
    assert outbox_full[1].amount_microdollars == expected_charge
    assert outbox_full[2].amount_microdollars == hold_full - expected_charge
    drain_full = worker.apply("ord-solo-full")
    assert drain_full.charge.applied == 1
    assert drain_full.release.applied == 1
    assert drain_full.failed == 0
    fills_after = views.order_fills(buyer_ws_id, "ord-solo-full")
    assert len(fills_after) == 1 and fills_after[0].status is GrantStatus.SETTLED
    assert fills_after[0].delivered_quantity == 2

    # 4. Solo-filled order with partial delivery on a single grant: undelivered closes, never reopens.
    hold_part_deliv = order_hold_microdollars(buyer_limit, [(10_000, 2_000)] * 2)
    book.place_order(
        order_id="ord-solo-partial-deliv",
        grade="pro",
        owner="buyer-1",
        batch_id="batch-solo-partial-deliv",
        limit_price=buyer_limit,
        quantity=2,
        hold_microdollars=hold_part_deliv,
        lifetime_seconds=3600,
    )
    book.record_hold_result("ord-solo-partial-deliv", refused=False)
    book.fill_instant("ord-solo-partial-deliv")
    cl_pd = book.claim_grants("gw-1", limit=5, lease_seconds=300, order_id="ord-solo-partial-deliv")
    assert len(cl_pd) == 1
    s_pd = book.settle_grant(
        cl_pd[0].grant_id,
        "gw-1",
        delivered_quantity=1,
        input_tokens=2_000,
        output_tokens=500,
        fee_bps=550,
    )
    ord_pd = book.get_order("ord-solo-partial-deliv")
    assert ord_pd is not None
    assert ord_pd.state == OrderState(OrderStatus.EXPIRED, 2, 0, 0, 1)
    assert ord_pd.state.open == 0 and ord_pd.state.closed == 1
    ob_pd = book.list_order_outbox("ord-solo-partial-deliv")
    assert [row.kind for row in ob_pd] == [OutboxKind.HOLD, OutboxKind.CHARGE, OutboxKind.RELEASE]
    assert ob_pd[2].amount_microdollars == hold_part_deliv - s_pd.charged_microdollars
    assert book.run_round("pro").grants == ()

    # 5. Partly filled Instant order across two grants (2+2+3=7 capacity vs qty 9 -> 7 granted in 3 grants,
    # 2 closed immediately; pause off-ledger so exactly 2 offers: off-a=2, off-b=3 -> qty 7 gets 5 in 2 grants,
    # 2 closed): deliver first grant in full, hand back second grant -> release written ONCE on last grant.
    book.pause_offer("off-ledger")
    hold_mix = order_hold_microdollars(buyer_limit, [(10_000, 2_000)] * 7)
    book.place_order(
        order_id="ord-part-mix",
        grade="pro",
        owner="buyer-1",
        batch_id="batch-part-mix",
        limit_price=buyer_limit,
        quantity=7,
        hold_microdollars=hold_mix,
        lifetime_seconds=3600,
    )
    book.record_hold_result("ord-part-mix", refused=False)
    res_mix = book.fill_instant("ord-part-mix")
    assert res_mix.order.state == OrderState(OrderStatus.EXPIRED, 7, 0, 5, 0)
    assert len(res_mix.grants) == 2
    assert [row.kind for row in book.list_order_outbox("ord-part-mix")] == [OutboxKind.HOLD]

    cl_mix = book.claim_grants("gw-1", limit=10, lease_seconds=300, order_id="ord-part-mix")
    assert len(cl_mix) == 2
    g_first, g_second = cl_mix[0], cl_mix[1]
    settled_first = book.settle_grant(
        g_first.grant_id,
        "gw-1",
        delivered_quantity=g_first.quantity,
        input_tokens=4_000,
        output_tokens=800,
        fee_bps=550,
    )
    # After first grant settles, second is still granted -> NO release yet.
    mid_mix = book.get_order("ord-part-mix")
    assert mid_mix is not None
    assert mid_mix.state == OrderState(
        OrderStatus.EXPIRED, 7, 0, g_second.quantity, g_first.quantity
    )
    assert [row.kind for row in book.list_order_outbox("ord-part-mix")] == [
        OutboxKind.HOLD,
        OutboxKind.CHARGE,
    ]

    # Hand back second grant via zero delivery (or lapse): now final -> release written ONCE.
    book.settle_grant(
        g_second.grant_id,
        "gw-1",
        delivered_quantity=0,
        input_tokens=0,
        output_tokens=0,
        fee_bps=550,
    )
    end_mix = book.get_order("ord-part-mix")
    assert end_mix is not None
    assert end_mix.state == OrderState(OrderStatus.EXPIRED, 7, 0, 0, g_first.quantity)
    assert end_mix.state.open == 0
    assert end_mix.state.closed == 7 - g_first.quantity
    ob_mix = book.list_order_outbox("ord-part-mix")
    assert [row.kind for row in ob_mix] == [OutboxKind.HOLD, OutboxKind.CHARGE, OutboxKind.RELEASE]
    assert ob_mix[2].amount_microdollars == hold_mix - settled_first.charged_microdollars
    assert book.run_round("pro").grants == ()

    # 6. Scheduled-round invariant: a scheduled round never produces EXPIRED with closed == 0.
    # A whole-filled order past its deadline stays FILLED; only when a grant is handed back does it
    # reopen (open > 0) and then a scheduled round expires it with closed > 0.
    book.place_order(
        order_id="ord-sched-filled",
        grade="pro",
        owner="buyer-1",
        batch_id="batch-sched-filled",
        limit_price=buyer_limit,
        quantity=2,
        hold_microdollars=hold_zero,
        lifetime_seconds=60,
    )
    book.record_hold_result("ord-sched-filled", refused=False)
    rnd_fill = book.run_round("pro")
    assert len(rnd_fill.grants) == 1
    sched_ord = book.get_order("ord-sched-filled")
    assert sched_ord is not None and sched_ord.state == OrderState(OrderStatus.FILLED, 2, 0, 2, 0)

    env.expire_order_deadline("ord-sched-filled")
    rnd_past = book.run_round("pro")
    assert "ord-sched-filled" not in rnd_past.expired_order_ids
    still_filled = book.get_order("ord-sched-filled")
    assert still_filled is not None and still_filled.state.status is OrderStatus.FILLED

    # Hand back the grant -> reopens to NEW (open=2), then scheduled round expires it with closed=2 > 0.
    cl_sched = book.claim_grants("gw-1", limit=5, lease_seconds=300, order_id="ord-sched-filled")
    assert len(cl_sched) == 1
    book.settle_grant(
        cl_sched[0].grant_id,
        "gw-1",
        delivered_quantity=0,
        input_tokens=0,
        output_tokens=0,
        fee_bps=550,
    )
    reopened = book.get_order("ord-sched-filled")
    assert reopened is not None and reopened.state == OrderState(OrderStatus.NEW, 2, 2, 0, 0)
    rnd_exp = book.run_round("pro")
    assert "ord-sched-filled" in rnd_exp.expired_order_ids
    exp_sched = book.get_order("ord-sched-filled")
    assert exp_sched is not None and exp_sched.state == OrderState(OrderStatus.EXPIRED, 2, 0, 0, 0)
    assert exp_sched.state.closed == 2 and exp_sched.state.closed > 0

    env.assert_invariants()


def test_round_cleared_event_marks_solo_only_and_leaves_scheduled_unchanged(env: BookEnv) -> None:
    """(A3) Solo round's round_cleared detail includes 'solo': True; scheduled round's has no 'solo' key."""
    book = env.book
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-1",
        grade="pro",
        owner="seller-1",
        provider="p1",
        model="m1",
        limit_price=30_000_000,
        max_concurrency=10,
    )
    book.resume_offer("off-1")

    # ord-solo bids more than 10% over ord-sched, waiting beside it, so it
    # clears the Instant floor.
    for oid, limit in (("ord-solo", 60_000_000), ("ord-sched", 50_000_000)):
        book.place_order(
            order_id=oid,
            grade="pro",
            owner=f"buyer-{oid}",
            batch_id=f"batch-{oid}",
            limit_price=limit,
            quantity=2,
            hold_microdollars=10_000,
            lifetime_seconds=3600,
        )
        book.record_hold_result(oid, refused=False)

    solo_res = book.fill_instant("ord-solo")
    assert solo_res.round is not None
    sched_res = book.run_round("pro")
    assert sched_res.round is not None

    round_events = {
        e[4]: e[6]
        for e in env.list_events()
        if e[0] == "round_cleared"
    }
    solo_detail = round_events[solo_res.round.clear_id]
    sched_detail = round_events[sched_res.round.clear_id]

    assert solo_detail == {
        "index_level": None,
        "price": 60_000_000,
        "volume": 2,
        "demand_at_price": 2,
        "supply_at_price": 10,
        "grants": 1,
        "expired_orders": 1,
        "self_match_blocked": [],
        "solo": True,
    }
    assert solo_detail["solo"] is True

    assert "solo" not in sched_detail
    assert sched_detail == {
        "index_level": None,
        "price": 30_000_000,
        "volume": 2,
        "demand_at_price": 2,
        "supply_at_price": 8,
        "grants": 1,
        "expired_orders": 0,
        "self_match_blocked": [],
    }
    env.assert_invariants()


@pytest.mark.parametrize(
    "case",
    ["no_live_offer", "no_offer_at_or_below_limit", "only_buyers_own_offers"],
)
def test_fill_instant_no_trade_cases_expire_release_once_and_write_no_clear_or_round_event(
    env: BookEnv,
    case: str,
) -> None:
    """(A0) All three no-trade solo cases return before order.state.filled(0):
    order ends expired with nothing granted, hold is released in full exactly once,
    and neither an auction_clears row nor a round_cleared event is written."""
    from trusted_router.storage import InMemoryStore
    from trusted_router.token_auction.ledger import AuctionLedgerWorker, StoreAuctionLedger
    from trusted_router.typed_balance import live_credit_summary

    book = env.book
    book.add_grade("pro")

    store = InMemoryStore()
    b_user = store.ensure_user(f"u-a0-{case}", f"a0-{case}@example.com")
    b_ws = store.create_workspace(str(b_user.id), f"a0-{case}-ws", trial_credit_microdollars=0)
    buyer_ws_id = str(b_ws.id)
    starting_balance = 50_000_000
    assert store.credit_workspace_once(buyer_ws_id, starting_balance, f"seed-a0-{case}") is True

    buyer_limit = 50_000_000
    if case == "no_live_offer":
        # No offers at all on this grade.
        pass
    elif case == "no_offer_at_or_below_limit":
        book.place_offer(
            offer_id="off-above",
            grade="pro",
            owner="seller-other",
            provider="p1",
            model="m1",
            limit_price=buyer_limit + 10_000_000,
            max_concurrency=5,
        )
        book.resume_offer("off-above")
    elif case == "only_buyers_own_offers":
        book.place_offer(
            offer_id="off-own",
            grade="pro",
            owner=buyer_ws_id,
            provider="p-own",
            model="m-own",
            limit_price=buyer_limit - 20_000_000,
            max_concurrency=5,
        )
        book.resume_offer("off-own")
    else:
        raise AssertionError(f"unexpected case {case!r}")

    worker = AuctionLedgerWorker(book, StoreAuctionLedger(store))
    oid = f"ord-a0-{case}"
    hold = order_hold_microdollars(buyer_limit, [(10_000, 2_000)] * 3)
    book.place_order(
        order_id=oid,
        grade="pro",
        owner=buyer_ws_id,
        batch_id=f"batch-a0-{case}",
        limit_price=buyer_limit,
        quantity=3,
        hold_microdollars=hold,
        lifetime_seconds=60,
        on_deadline=OnDeadline.SPOT,
    )
    assert worker.apply(oid).hold.applied == 1
    bal_held = live_credit_summary(buyer_ws_id, store=store)
    assert bal_held is not None and bal_held["available"] == starting_balance - hold

    res = book.fill_instant(oid)
    assert res.ran is True
    assert res.halted is False
    assert res.refused is False
    assert res.round is None
    assert res.grants == ()
    assert res.self_match_blocked == ((oid,) if case == "only_buyers_own_offers" else ())
    assert res.order.state == OrderState(OrderStatus.EXPIRED, 3, 0, 0, 0)
    assert res.order.state.closed == 3
    assert book.get_order(oid) == res.order
    assert book.list_order_grants(oid) == ()

    # Hold is released in full exactly once.
    outbox = book.list_order_outbox(oid)
    assert [row.kind for row in outbox] == [OutboxKind.HOLD, OutboxKind.RELEASE]
    assert outbox[1].amount_microdollars == hold
    assert outbox[1].idempotency_key == f"release:{oid}"

    drain = worker.apply(oid)
    assert drain.release.applied == 1
    assert drain.charge.applied == 0
    assert drain.failed == 0
    bal_after = live_credit_summary(buyer_ws_id, store=store)
    assert bal_after is not None and bal_after["available"] == starting_balance

    # A second call does nothing and does not write a second release.
    outbox_applied = book.list_order_outbox(oid)
    assert [row.kind for row in outbox_applied] == [OutboxKind.HOLD, OutboxKind.RELEASE]
    assert all(row.applied_at is not None for row in outbox_applied)
    res_again = book.fill_instant(oid)
    assert res_again.ran is False
    assert book.list_order_outbox(oid) == outbox_applied
    assert worker.apply(oid).release.applied == 0

    # No clear row and no round_cleared event are written for a no-trade solo round.
    with env.pool.connection() as conn:
        assert conn.execute("SELECT count(*) FROM auction_clears WHERE grade = 'pro'").fetchone() == (
            0,
        )
    events = env.list_events()
    assert [e for e in events if e[0] == "round_cleared"] == []
    expired_events = [e for e in env.list_events(order_id=oid) if e[0] == "order_expired"]
    assert len(expired_events) == 1
    assert expired_events[0][6] == {
        "on_deadline": "spot",
        "closed_open": 3,
        "granted_remaining": 0,
    }

    env.assert_invariants()


def test_fill_instant_lock_timeout_raises_conflict_leaves_order_untouched_and_is_transaction_local(
    env: BookEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """(A4) fill_instant bounds lock waits with a transaction-local lock_timeout (3s default),
    raises ConflictError leaving the order untouched when a live offer row lock is held,
    and restores the connection's default lock_timeout in later transactions and run_round."""
    assert book_mod.INSTANT_LOCK_TIMEOUT_MS == 3_000

    book = env.book
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-locked",
        grade="pro",
        owner="seller-1",
        provider="p1",
        model="m1",
        limit_price=30_000_000,
        max_concurrency=10,
    )
    book.resume_offer("off-locked")

    # Each Instant order here bids more than 10% over ord-sched, waiting
    # beside it, so it clears the Instant floor.
    for oid, limit in (("ord-normal", 60_000_000), ("ord-sched", 50_000_000)):
        book.place_order(
            order_id=oid,
            grade="pro",
            owner=f"buyer-{oid}",
            batch_id=f"batch-{oid}",
            limit_price=limit,
            quantity=2,
            hold_microdollars=2_000,
            lifetime_seconds=3600,
        )
        book.record_hold_result(oid, refused=False)

    # 1. Prove transaction-local lock_timeout on one raw connection (same backend pid):
    #    default before -> 3s inside fill_instant -> default again in the next transaction
    #    and inside run_round on that exact same connection.
    observed_timeouts: list[tuple[str, str]] = []
    orig_lock_live_offers = book_mod._lock_live_offers

    def _spy_lock_live_offers(
        conn: psycopg.Connection[Any],
        grade: str,
    ) -> dict[str, Offer]:
        row = conn.execute("SHOW lock_timeout").fetchone()
        assert row is not None
        observed_timeouts.append((grade, str(row[0])))
        return orig_lock_live_offers(conn, grade)

    with env.open_raw_connection(autocommit=False) as raw:
        with raw.transaction():
            pid_row = raw.execute("SELECT pg_backend_pid()").fetchone()
            default_row = raw.execute("SHOW lock_timeout").fetchone()
        assert pid_row is not None and default_row is not None
        conn_pid = int(pid_row[0])
        default_timeout = str(default_row[0])
        assert default_timeout == "0"

        same_conn_book = AuctionBook(_ExistingConnPool(raw))  # type: ignore[arg-type]

        with monkeypatch.context() as mp:
            mp.setattr(book_mod, "_lock_live_offers", _spy_lock_live_offers)
            res_ok = same_conn_book.fill_instant("ord-normal")
        assert res_ok.ran is True and len(res_ok.grants) == 1
        assert observed_timeouts == [("pro", "3s")]

        # Next transaction on the exact same connection has the default again.
        with raw.transaction():
            pid_after_row = raw.execute("SELECT pg_backend_pid()").fetchone()
            after_row = raw.execute("SHOW lock_timeout").fetchone()
        assert pid_after_row is not None and int(pid_after_row[0]) == conn_pid
        assert after_row is not None and str(after_row[0]) == default_timeout

        # run_round on that same connection also sees the default, not 3s.
        observed_timeouts.clear()
        with monkeypatch.context() as mp:
            mp.setattr(book_mod, "_lock_live_offers", _spy_lock_live_offers)
            sched_res = same_conn_book.run_round("pro")
        assert sched_res.round is not None
        assert observed_timeouts == [("pro", default_timeout)]

        # 2. Hold the live offer's row lock in another connection; patch the constant
        #    to a small value and expect ConflictError and an untouched order.
        book.place_order(
            order_id="ord-blocked",
            grade="pro",
            owner="buyer-blocked",
            batch_id="batch-blocked",
            limit_price=60_000_000,
            quantity=2,
            hold_microdollars=2_000,
            lifetime_seconds=3600,
        )
        book.record_hold_result("ord-blocked", refused=False)
        order_before = book.get_order("ord-blocked")
        offer_before = book.get_offer("off-locked")
        outbox_before = book.list_order_outbox("ord-blocked")
        events_before = env.list_events(order_id="ord-blocked")
        with env.pool.connection() as check_conn:
            clears_row = check_conn.execute("SELECT count(*) FROM auction_clears").fetchone()
            assert clears_row is not None
            clears_before = int(clears_row[0])

        with env.open_raw_connection(autocommit=False) as holder:
            holder.execute(
                "SELECT 1 FROM auction_offers WHERE offer_id = 'off-locked' FOR NO KEY UPDATE"
            )
            try:
                observed_timeouts.clear()
                with monkeypatch.context() as mp:
                    mp.setattr(book_mod, "INSTANT_LOCK_TIMEOUT_MS", 100)
                    mp.setattr(book_mod, "_lock_live_offers", _spy_lock_live_offers)
                    # The lock is held until this returns, so the timeout ended it.
                    with pytest.raises(ConflictError, match="timed out waiting for locks"):
                        same_conn_book.fill_instant("ord-blocked")
                assert observed_timeouts == [("pro", "100ms")]
            finally:
                holder.rollback()

        # After the rolled-back timeout, the same connection still has the default lock_timeout.
        with raw.transaction():
            pid_after_err = raw.execute("SELECT pg_backend_pid()").fetchone()
            after_err_row = raw.execute("SHOW lock_timeout").fetchone()
        assert pid_after_err is not None and int(pid_after_err[0]) == conn_pid
        assert after_err_row is not None and str(after_err_row[0]) == default_timeout

    # Order, offer, grants, outbox, events, and clear count are completely untouched.
    assert book.get_order("ord-blocked") == order_before
    assert order_before is not None and order_before.state == OrderState(OrderStatus.NEW, 2, 2, 0, 0)
    assert book.get_offer("off-locked") == offer_before
    assert book.list_order_grants("ord-blocked") == ()
    assert book.list_order_outbox("ord-blocked") == outbox_before
    assert env.list_events(order_id="ord-blocked") == events_before
    with env.pool.connection() as check_conn:
        clears_after = check_conn.execute("SELECT count(*) FROM auction_clears").fetchone()
        assert clears_after == (clears_before,)

    # Once the lock is gone, fill_instant succeeds on the untouched order.
    res_unblocked = book.fill_instant("ord-blocked")
    assert res_unblocked.ran is True
    assert len(res_unblocked.grants) == 1
    assert res_unblocked.order.state == OrderState(OrderStatus.EXPIRED, 2, 0, 2, 0)

    env.assert_invariants()


def test_fill_instant_lock_wait_limit_also_covers_the_order_row(
    env: BookEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The lock wait limit is set before the first row lock, so a wait for the
    order's own row is bounded as well as a wait for an offer row."""
    book = env.book
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-free",
        grade="pro",
        owner="seller-1",
        provider="p1",
        model="m1",
        limit_price=30_000_000,
        max_concurrency=2,
    )
    book.resume_offer("off-free")
    book.place_order(
        order_id="ord-row-held",
        grade="pro",
        owner="buyer-1",
        batch_id="batch-row-held",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=1_000,
        lifetime_seconds=3600,
    )
    book.record_hold_result("ord-row-held", refused=False)
    before = book.get_order("ord-row-held")

    outcome: dict[str, BaseException | None] = {}

    def _solo_round() -> None:
        try:
            book.fill_instant("ord-row-held")
        except BaseException as exc:  # noqa: BLE001 - the test inspects what was raised
            outcome["error"] = exc
        else:
            outcome["error"] = None

    with env.open_raw_connection(autocommit=False) as holder:
        holder.execute(
            "SELECT 1 FROM auction_orders WHERE order_id = 'ord-row-held' FOR NO KEY UPDATE"
        )
        try:
            with monkeypatch.context() as mp:
                mp.setattr(book_mod, "INSTANT_LOCK_TIMEOUT_MS", 100)
                worker = threading.Thread(target=_solo_round, daemon=True)
                worker.start()
                # Without the limit the call would wait for the holder for ever;
                # the test then lets the holder go below and fails here.
                worker.join(timeout=HANG)
                gave_up_in_time = not worker.is_alive()
        finally:
            holder.rollback()
    worker.join(timeout=HANG)
    assert not worker.is_alive()
    assert gave_up_in_time, "fill_instant waited for the order row without a limit"
    error = outcome["error"]
    assert isinstance(error, ConflictError)
    assert "timed out waiting for locks" in str(error)

    assert book.get_order("ord-row-held") == before
    assert book.list_order_grants("ord-row-held") == ()

    # Once the row is free the solo round runs.
    unblocked = book.fill_instant("ord-row-held")
    assert unblocked.ran is True
    assert len(unblocked.grants) == 1

    env.assert_invariants()


def _wait_until_blocked_or_exited(
    observer: psycopg.Connection[Any],
    blocker_pid: int,
    worker: threading.Thread,
    *,
    timeout_seconds: float = HANG,
) -> bool:
    """Return True once PostgreSQL reports a backend blocked on ``blocker_pid``,
    or False if ``worker`` exits without ever blocking."""
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        row = observer.execute(
            "SELECT pid FROM pg_stat_activity WHERE %s = ANY(pg_blocking_pids(pid))",
            [blocker_pid],
        ).fetchone()
        if row is not None:
            return True
        if not worker.is_alive():
            return False
        time.sleep(_BLOCK_POLL_SLEEP_SECONDS)
    raise AssertionError(
        f"worker {worker.name!r} neither blocked on pid {blocker_pid} nor exited "
        f"within {timeout_seconds}s"
    )


def test_fill_instant_and_run_round_contend_on_offers_only_deterministic(
    env: BookEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """(A5) Scheduled round and solo round contend strictly on auction_offers (never on
    auction_orders): run_round pauses after locking its orders and before locking offers;
    ord-solo is placed and funded in that gap; fill_instant locks the 1-slot offer first;
    run_round blocks on fill_instant's offer lock and sees in_flight=1 after commit."""
    book = env.book
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-contend",
        grade="pro",
        owner="seller-1",
        provider="p1",
        model="m1",
        limit_price=30_000_000,
        max_concurrency=1,
    )
    book.resume_offer("off-contend")
    book.place_order(
        order_id="ord-sched-only",
        grade="pro",
        owner="buyer-sched",
        batch_id="batch-sched-only",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=1_000,
        lifetime_seconds=3600,
    )
    book.record_hold_result("ord-sched-only", refused=False)

    sched_before_offers = threading.Event()
    release_sched = threading.Event()
    solo_after_offers = threading.Event()
    release_solo = threading.Event()
    solo_pid: list[int] = []
    sched_out: list[RoundResult] = []
    solo_out: list[InstantResult] = []
    errors_seen: list[BaseException] = []

    orig_lock_live_offers = book_mod._lock_live_offers
    orig_clock_timestamp = book_mod._clock_timestamp
    orig_clear_solo = book_mod.clear_solo

    def _hook_lock_live_offers(conn: psycopg.Connection[Any], grade: str) -> dict[str, Offer]:
        if threading.current_thread().name == "sched-round":
            sched_before_offers.set()
            assert release_sched.wait(timeout=HANG), "timed out releasing scheduled round"
        return orig_lock_live_offers(conn, grade)

    def _hook_clock_timestamp(conn: psycopg.Connection[Any]) -> datetime:
        if threading.current_thread().name == "solo-round":
            row = conn.execute("SELECT pg_backend_pid()").fetchone()
            assert row is not None
            solo_pid.append(int(row[0]))
        return orig_clock_timestamp(conn)

    def _hook_clear_solo(bid: Any, asks: Any, **kwargs: Any) -> Any:
        if threading.current_thread().name == "solo-round":
            solo_after_offers.set()
            assert release_solo.wait(timeout=HANG), "timed out releasing solo round"
        return orig_clear_solo(bid, asks, **kwargs)

    pool2 = env.make_pool(max_size=2, lock_timeout_ms=30_000)
    book2 = AuctionBook(pool2)
    sched_blocked = False
    try:
        with monkeypatch.context() as mp:
            mp.setattr(book_mod, "_lock_live_offers", _hook_lock_live_offers)
            mp.setattr(book_mod, "_clock_timestamp", _hook_clock_timestamp)
            mp.setattr(book_mod, "clear_solo", _hook_clear_solo)

            def _run_sched() -> None:
                try:
                    sched_out.append(book.run_round("pro"))
                except BaseException as exc:
                    errors_seen.append(exc)
                finally:
                    sched_before_offers.set()

            def _run_solo() -> None:
                try:
                    solo_out.append(book2.fill_instant("ord-solo-gap"))
                except BaseException as exc:
                    errors_seen.append(exc)
                finally:
                    solo_after_offers.set()

            t_sched = threading.Thread(target=_run_sched, name="sched-round")
            t_solo = threading.Thread(target=_run_solo, name="solo-round")
            t_sched.start()
            try:
                assert sched_before_offers.wait(timeout=HANG)
                assert errors_seen == [], errors_seen

                # run_round has already locked ord-sched-only and is paused before locking offers.
                # Place and fund ord-solo-gap in this gap so run_round never sees or locks it.
                book.place_order(
                    order_id="ord-solo-gap",
                    grade="pro",
                    owner="buyer-solo",
                    batch_id="batch-solo-gap",
                    limit_price=60_000_000,
                    quantity=1,
                    hold_microdollars=1_000,
                    lifetime_seconds=60,
                )
                book.record_hold_result("ord-solo-gap", refused=False)

                t_solo.start()
                assert solo_after_offers.wait(timeout=HANG)
                assert errors_seen == [], errors_seen
                assert len(solo_pid) == 1

                # fill_instant now holds the offer lock (paused in clear_solo). Release run_round;
                # it blocks on fill_instant's offer row lock until fill_instant commits.
                release_sched.set()
                with env.open_raw_connection(autocommit=True) as observer:
                    sched_blocked = _wait_until_blocked_or_exited(observer, solo_pid[0], t_sched)
            finally:
                release_sched.set()
                release_solo.set()
                t_sched.join(timeout=HANG)
                if t_solo.ident is not None:
                    t_solo.join(timeout=HANG)
    finally:
        pool2.close()

    assert not t_sched.is_alive() and not t_solo.is_alive()
    assert errors_seen == [], errors_seen
    assert len(sched_out) == 1 and len(solo_out) == 1
    sched_res, solo_res = sched_out[0], solo_out[0]

    assert len(sched_res.grants) + len(solo_res.grants) == 1
    assert len(solo_res.grants) == 1
    assert solo_res.grants[0].price == 60_000_000
    assert solo_res.order.state == OrderState(OrderStatus.EXPIRED, 1, 0, 1, 0)
    assert sched_res.grants == ()
    sched_order = book.get_order("ord-sched-only")
    assert sched_order is not None and sched_order.state == OrderState(OrderStatus.NEW, 1, 1, 0, 0)

    offer = book.get_offer("off-contend")
    assert offer is not None
    assert offer.in_flight == 1
    assert offer.in_flight <= offer.max_concurrency
    assert sched_blocked is True

    env.assert_invariants()


def test_fill_instant_past_deadline_expires_without_trading(
    env: BookEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """(A5) When order.deadline <= solo_now when fill_instant reads the clock, the order
    expires unfilled without consuming live capacity or writing a clear row."""
    book = env.book
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-1",
        grade="pro",
        owner="seller-1",
        provider="p1",
        model="m1",
        limit_price=20_000_000,
        max_concurrency=5,
    )
    book.resume_offer("off-1")

    # 1. Strictly past deadline (order.deadline < solo_now).
    book.place_order(
        order_id="ord-past",
        grade="pro",
        owner="buyer-1",
        batch_id="batch-past",
        limit_price=50_000_000,
        quantity=3,
        hold_microdollars=3_000,
        lifetime_seconds=60,
        on_deadline=OnDeadline.SPOT,
    )
    book.record_hold_result("ord-past", refused=False)
    env.expire_order_deadline("ord-past", past_seconds=10)

    res_past = book.fill_instant("ord-past")
    assert res_past.ran is True
    assert res_past.halted is False
    assert res_past.refused is False
    assert res_past.round is None
    assert res_past.grants == ()
    assert res_past.self_match_blocked == ()
    assert res_past.order.state == OrderState(OrderStatus.EXPIRED, 3, 0, 0, 0)
    assert [row.kind for row in book.list_order_outbox("ord-past")] == [
        OutboxKind.HOLD,
        OutboxKind.RELEASE,
    ]
    assert book.list_order_outbox("ord-past")[1].amount_microdollars == 3_000

    # 2. Exact boundary (order.deadline == solo_now).
    placed_exact = book.place_order(
        order_id="ord-exact-dl",
        grade="pro",
        owner="buyer-2",
        batch_id="batch-exact-dl",
        limit_price=50_000_000,
        quantity=2,
        hold_microdollars=2_000,
        lifetime_seconds=60,
        on_deadline=OnDeadline.CANCEL,
    )
    book.record_hold_result("ord-exact-dl", refused=False)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: placed_exact.deadline)
        res_exact = book.fill_instant("ord-exact-dl")
    assert res_exact.ran is True
    assert res_exact.round is None
    assert res_exact.grants == ()
    assert res_exact.order.state == OrderState(OrderStatus.EXPIRED, 2, 0, 0, 0)
    assert [row.kind for row in book.list_order_outbox("ord-exact-dl")] == [
        OutboxKind.HOLD,
        OutboxKind.RELEASE,
    ]
    assert book.list_order_outbox("ord-exact-dl")[1].amount_microdollars == 2_000

    # Live offer was untouched and no clear row or round_cleared event was written.
    offer = book.get_offer("off-1")
    assert offer is not None and offer.in_flight == 0
    with env.pool.connection() as conn:
        assert conn.execute("SELECT count(*) FROM auction_clears WHERE grade = 'pro'").fetchone() == (
            0,
        )
    assert [e for e in env.list_events() if e[0] == "round_cleared"] == []

    env.assert_invariants()


def test_fill_instant_trades_when_demand_and_supply_equal_max_round_total(env: BookEnv) -> None:
    """The limit refuses totals above it. Demand and supply exactly at the limit trade."""
    small_book = AuctionBook(env.pool, max_round_total=5)
    small_book.add_grade("pro-at-limit")
    small_book.place_offer(
        offer_id="off-at-limit",
        grade="pro-at-limit",
        owner="seller-at-limit",
        provider="p-at-limit",
        model="m-at-limit",
        limit_price=20_000_000,
        max_concurrency=5,
    )
    small_book.resume_offer("off-at-limit")
    small_book.place_order(
        order_id="ord-at-limit",
        grade="pro-at-limit",
        owner="buyer-at-limit",
        batch_id="batch-at-limit",
        limit_price=50_000_000,
        quantity=5,
        hold_microdollars=5_000,
        lifetime_seconds=60,
    )
    small_book.record_hold_result("ord-at-limit", refused=False)

    res = small_book.fill_instant("ord-at-limit")
    assert res.ran is True
    assert res.refused is False
    assert res.round is not None
    assert (res.round.price, res.round.volume) == (50_000_000, 5)
    assert [(g.offer_id, g.quantity, g.price) for g in res.grants] == [
        ("off-at-limit", 5, 50_000_000),
    ]
    assert res.order.state == OrderState(OrderStatus.EXPIRED, 5, 0, 5, 0)

    env.assert_invariants()


def test_fill_instant_max_round_total_refuses_and_expires(env: BookEnv) -> None:
    """(A5) Exceeding max_round_total (via supply or demand) appends round_refused,
    expires the order unfilled with full release, and writes no clear row or grants."""
    small_book = AuctionBook(env.pool, max_round_total=5)
    small_book.add_grade("pro-supply")
    small_book.add_grade("pro-demand")

    # 1. Supply exceeds max_round_total (3 + 3 = 6 > 5), demand is 2 <= 5.
    for fid in ("off-s1", "off-s2"):
        small_book.place_offer(
            offer_id=fid,
            grade="pro-supply",
            owner=f"seller-{fid}",
            provider=f"p-{fid}",
            model=f"m-{fid}",
            limit_price=20_000_000,
            max_concurrency=3,
        )
        small_book.resume_offer(fid)
    small_book.place_order(
        order_id="ord-over-supply",
        grade="pro-supply",
        owner="buyer-s",
        batch_id="batch-over-supply",
        limit_price=50_000_000,
        quantity=2,
        hold_microdollars=2_000,
        lifetime_seconds=60,
    )
    small_book.record_hold_result("ord-over-supply", refused=False)

    res_supply = small_book.fill_instant("ord-over-supply")
    assert res_supply.ran is True
    assert res_supply.refused is True
    assert res_supply.refused_reason is not None
    assert "max_round_total (5)" in res_supply.refused_reason
    assert "demand=2, supply=6" in res_supply.refused_reason
    assert res_supply.round is None
    assert res_supply.grants == ()
    assert res_supply.halted is False
    assert res_supply.self_match_blocked == ()
    assert res_supply.order.state == OrderState(OrderStatus.EXPIRED, 2, 0, 0, 0)
    assert [row.kind for row in small_book.list_order_outbox("ord-over-supply")] == [
        OutboxKind.HOLD,
        OutboxKind.RELEASE,
    ]
    assert small_book.list_order_outbox("ord-over-supply")[1].amount_microdollars == 2_000
    for fid in ("off-s1", "off-s2"):
        off = small_book.get_offer(fid)
        assert off is not None and off.in_flight == 0

    refused_supply_events = [
        e for e in env.list_events() if e[0] == "round_refused" and e[1] == "pro-supply"
    ]
    assert len(refused_supply_events) == 1
    assert refused_supply_events[0][6] == {
        "reason": res_supply.refused_reason,
        "max_round_total": 5,
        "demand": 2,
        "supply": 6,
        "expired_orders": 1,
    }

    # 2. Demand exceeds max_round_total (6 > 5), supply is 3 <= 5.
    small_book.place_offer(
        offer_id="off-d1",
        grade="pro-demand",
        owner="seller-d",
        provider="p1",
        model="m1",
        limit_price=20_000_000,
        max_concurrency=3,
    )
    small_book.resume_offer("off-d1")
    small_book.place_order(
        order_id="ord-over-demand",
        grade="pro-demand",
        owner="buyer-d",
        batch_id="batch-over-demand",
        limit_price=50_000_000,
        quantity=6,
        hold_microdollars=6_000,
        lifetime_seconds=60,
    )
    small_book.record_hold_result("ord-over-demand", refused=False)

    res_demand = small_book.fill_instant("ord-over-demand")
    assert res_demand.ran is True
    assert res_demand.refused is True
    assert res_demand.refused_reason is not None
    assert "demand=6, supply=3" in res_demand.refused_reason
    assert res_demand.round is None
    assert res_demand.grants == ()
    assert res_demand.order.state == OrderState(OrderStatus.EXPIRED, 6, 0, 0, 0)
    assert [row.kind for row in small_book.list_order_outbox("ord-over-demand")] == [
        OutboxKind.HOLD,
        OutboxKind.RELEASE,
    ]
    assert small_book.list_order_outbox("ord-over-demand")[1].amount_microdollars == 6_000
    off_d1 = small_book.get_offer("off-d1")
    assert off_d1 is not None and off_d1.in_flight == 0

    refused_demand_events = [
        e for e in env.list_events() if e[0] == "round_refused" and e[1] == "pro-demand"
    ]
    assert len(refused_demand_events) == 1
    assert refused_demand_events[0][6] == {
        "reason": res_demand.refused_reason,
        "max_round_total": 5,
        "demand": 6,
        "supply": 3,
        "expired_orders": 1,
    }

    with env.pool.connection() as conn:
        assert conn.execute("SELECT count(*) FROM auction_clears").fetchone() == (0,)
    assert [e for e in env.list_events() if e[0] == "round_cleared"] == []

    env.assert_invariants()


def test_fill_instant_on_partially_filled_order_matches_remainder_only(env: BookEnv) -> None:
    """(A5) A solo round on an order already filled in part by a scheduled round works on
    the remaining open quantity only, both when filling the whole remainder and part of it."""
    book = env.book
    book.add_grade("pro")

    # Case 1: Scheduled round fills 2 of 5 at offer price (30M); solo round matches only the
    # remaining 3 at buyer's limit (50M) even though the new offer has 10 free slots.
    book.place_offer(
        offer_id="off-sched-1",
        grade="pro",
        owner="seller-1",
        provider="p1",
        model="m1",
        limit_price=30_000_000,
        max_concurrency=2,
    )
    book.resume_offer("off-sched-1")
    book.place_order(
        order_id="ord-rem-whole",
        grade="pro",
        owner="buyer-1",
        batch_id="batch-rem-whole",
        limit_price=50_000_000,
        quantity=5,
        hold_microdollars=5_000,
        lifetime_seconds=3600,
    )
    book.record_hold_result("ord-rem-whole", refused=False)

    sched = book.run_round("pro")
    assert len(sched.grants) == 1
    assert (sched.grants[0].offer_id, sched.grants[0].quantity, sched.grants[0].price) == (
        "off-sched-1",
        2,
        30_000_000,
    )
    mid_order = book.get_order("ord-rem-whole")
    assert mid_order is not None
    assert mid_order.state == OrderState(OrderStatus.PARTIALLY_FILLED, 5, 3, 2, 0)

    book.place_offer(
        offer_id="off-solo-10",
        grade="pro",
        owner="seller-2",
        provider="p2",
        model="m2",
        limit_price=35_000_000,
        max_concurrency=10,
    )
    book.resume_offer("off-solo-10")

    solo = book.fill_instant("ord-rem-whole")
    assert solo.ran is True
    assert solo.round is not None
    assert (solo.round.price, solo.round.volume, solo.round.demand_at_price) == (50_000_000, 3, 3)
    assert [(g.offer_id, g.quantity, g.price) for g in solo.grants] == [
        ("off-solo-10", 3, 50_000_000),
    ]
    assert solo.order.state == OrderState(OrderStatus.EXPIRED, 5, 0, 5, 0)
    assert solo.order.state.closed == 0
    off_solo_10 = book.get_offer("off-solo-10")
    assert off_solo_10 is not None and off_solo_10.in_flight == 3
    all_grants = book.list_order_grants("ord-rem-whole")
    assert [(g.offer_id, g.quantity, g.price) for g in all_grants] == [
        ("off-sched-1", 2, 30_000_000),
        ("off-solo-10", 3, 50_000_000),
    ]
    assert [row.kind for row in book.list_order_outbox("ord-rem-whole")] == [OutboxKind.HOLD]

    # Case 2: Scheduled round fills 2 of 5, those 2 are delivered (done=2, open=3, granted=0);
    # then solo round with 1 free slot matches 1 of the 3 open and closes the other 2.
    book.add_grade("pro-part")
    book.place_offer(
        offer_id="off-p-sched",
        grade="pro-part",
        owner="seller-1",
        provider="p1",
        model="m1",
        limit_price=30_000_000,
        max_concurrency=2,
    )
    book.resume_offer("off-p-sched")
    hold2 = order_hold_microdollars(50_000_000, [(10_000, 2_000)] * 5)
    book.place_order(
        order_id="ord-rem-part",
        grade="pro-part",
        owner="buyer-2",
        batch_id="batch-rem-part",
        limit_price=50_000_000,
        quantity=5,
        hold_microdollars=hold2,
        lifetime_seconds=3600,
    )
    book.record_hold_result("ord-rem-part", refused=False)

    sched2 = book.run_round("pro-part")
    assert len(sched2.grants) == 1 and sched2.grants[0].quantity == 2
    claimed2 = book.claim_grants("gw-1", limit=5, lease_seconds=300, order_id="ord-rem-part")
    assert len(claimed2) == 1
    book.settle_grant(
        claimed2[0].grant_id,
        "gw-1",
        delivered_quantity=2,
        input_tokens=4_000,
        output_tokens=800,
        fee_bps=550,
    )
    book.pause_offer("off-p-sched")
    book.place_offer(
        offer_id="off-p-solo-1",
        grade="pro-part",
        owner="seller-2",
        provider="p2",
        model="m2",
        limit_price=35_000_000,
        max_concurrency=1,
    )
    book.resume_offer("off-p-solo-1")

    after_done = book.get_order("ord-rem-part")
    assert after_done is not None
    assert after_done.state == OrderState(OrderStatus.PARTIALLY_FILLED, 5, 3, 0, 2)

    solo2 = book.fill_instant("ord-rem-part")
    assert solo2.ran is True
    assert solo2.round is not None
    assert (solo2.round.price, solo2.round.volume, solo2.round.demand_at_price) == (
        50_000_000,
        1,
        3,
    )
    assert [(g.offer_id, g.quantity, g.price) for g in solo2.grants] == [
        ("off-p-solo-1", 1, 50_000_000),
    ]
    assert solo2.order.state == OrderState(OrderStatus.EXPIRED, 5, 0, 1, 2)
    assert solo2.order.state.closed == 2
    exp_ev = [e for e in env.list_events(order_id="ord-rem-part") if e[0] == "order_expired"]
    assert len(exp_ev) == 1
    assert exp_ev[0][6] == {
        "on_deadline": "spot",
        "closed_open": 2,
        "granted_remaining": 1,
    }
    assert [row.kind for row in book.list_order_outbox("ord-rem-part")] == [
        OutboxKind.HOLD,
        OutboxKind.CHARGE,
    ]

    env.assert_invariants()


def test_fill_instant_ends_an_order_that_a_round_already_filled_whole(env: BookEnv) -> None:
    """The minute's round can match an Instant order whole between its hold and
    the solo step. The solo step then has nothing to match, but it still ends
    the order: work that comes back undelivered is closed and never rests."""
    book = env.book
    book.add_grade("pro")
    book.place_offer(
        offer_id="off-whole",
        grade="pro",
        owner="seller-1",
        provider="p1",
        model="m1",
        limit_price=30_000_000,
        max_concurrency=5,
    )
    book.resume_offer("off-whole")
    buyer_limit = 50_000_000
    hold = order_hold_microdollars(buyer_limit, [(1_000, 200)] * 3)
    book.place_order(
        order_id="ord-whole",
        grade="pro",
        owner="buyer-1",
        batch_id="batch-whole",
        limit_price=buyer_limit,
        quantity=3,
        hold_microdollars=hold,
        lifetime_seconds=3600,
    )
    book.record_hold_result("ord-whole", refused=False)

    sched = book.run_round("pro")
    assert [(g.offer_id, g.quantity) for g in sched.grants] == [("off-whole", 3)]
    filled = book.get_order("ord-whole")
    assert filled is not None
    assert filled.state == OrderState(OrderStatus.FILLED, 3, 0, 3, 0)
    with env.pool.connection() as conn:
        clears_before = conn.execute("SELECT count(*) FROM auction_clears").fetchone()

    solo = book.fill_instant("ord-whole")
    assert solo.ran is True
    assert solo.round is None
    assert solo.grants == ()
    assert solo.order.state == OrderState(OrderStatus.EXPIRED, 3, 0, 3, 0)
    assert solo.order.state.closed == 0
    expired_events = [e for e in env.list_events(order_id="ord-whole") if e[0] == "order_expired"]
    assert len(expired_events) == 1
    assert expired_events[0][6] == {
        "on_deadline": "spot",
        "closed_open": 0,
        "granted_remaining": 3,
    }
    # Nothing was matched: no clear row, the round's grant is the only grant,
    # and the release waits for that grant.
    with env.pool.connection() as conn:
        assert conn.execute("SELECT count(*) FROM auction_clears").fetchone() == clears_before
    assert [(g.offer_id, g.quantity) for g in book.list_order_grants("ord-whole")] == [
        ("off-whole", 3)
    ]
    assert [row.kind for row in book.list_order_outbox("ord-whole")] == [OutboxKind.HOLD]

    # A second call finds the order ended and writes nothing.
    again = book.fill_instant("ord-whole")
    assert again.ran is False
    assert again.order.state == solo.order.state

    # The provider delivers nothing. The work is closed, not put back in the book.
    claimed = book.claim_grants("gw-1", limit=5, lease_seconds=300, order_id="ord-whole")
    assert len(claimed) == 1
    settled = book.settle_grant(
        claimed[0].grant_id,
        "gw-1",
        delivered_quantity=0,
        input_tokens=0,
        output_tokens=0,
        fee_bps=550,
    )
    ended = book.get_order("ord-whole")
    assert ended is not None
    assert ended.state == OrderState(OrderStatus.EXPIRED, 3, 0, 0, 0)
    assert ended.state.closed == 3
    outbox = book.list_order_outbox("ord-whole")
    assert [row.kind for row in outbox] == [OutboxKind.HOLD, OutboxKind.RELEASE]
    assert outbox[1].amount_microdollars == hold

    # The offer has free capacity again, and the next round gives this order nothing.
    offer = book.get_offer("off-whole")
    assert offer is not None and offer.in_flight == 0
    later = book.run_round("pro")
    assert later.grants == ()
    assert book.get_order("ord-whole") == ended
    assert book.list_order_grants("ord-whole") == (settled,)
    assert book.list_order_outbox("ord-whole") == outbox

    env.assert_invariants()


# --- Pool Instant price floor ---------------------------------------------------


def _funded_order(
    book: AuctionBook,
    order_id: str,
    *,
    limit_price: int,
    quantity: int = 1,
    owner: str | None = None,
    limit_bps: int | None = None,
    lifetime_seconds: int = 60,
) -> None:
    book.place_order(
        order_id=order_id,
        grade="pro",
        owner=owner or f"buyer-{order_id}",
        batch_id=f"batch-{order_id}",
        limit_price=limit_price,
        limit_bps=limit_bps,
        quantity=quantity,
        hold_microdollars=order_hold_microdollars(limit_price, [(10_000, 2_000)] * quantity),
        lifetime_seconds=lifetime_seconds,
    )
    book.record_hold_result(order_id, refused=False)


def _live_offer(book: AuctionBook, offer_id: str, *, limit_price: int, capacity: int = 5) -> None:
    book.place_offer(
        offer_id=offer_id,
        grade="pro",
        owner=f"seller-{offer_id}",
        provider=f"provider-{offer_id}",
        model="m1",
        limit_price=limit_price,
        max_concurrency=capacity,
    )
    book.resume_offer(offer_id)


def test_fill_instant_floor_counts_the_best_bid_other_buyers_have_waiting(env: BookEnv) -> None:
    """One slot offered at 30 and two buyers waiting at 100 and 90: the round
    would give the slot to the 100 bid. An Instant order must bid 10% over
    100 to take it; at 33 (10% over the offer alone) it does not."""
    book = env.book
    book.add_grade("pro")
    _live_offer(book, "off-1", limit_price=30_000_000, capacity=1)
    _funded_order(book, "waits-100", limit_price=100_000_000)
    _funded_order(book, "waits-90", limit_price=90_000_000)

    _funded_order(book, "instant-33", limit_price=33_000_000)
    low = book.fill_instant("instant-33")
    assert (low.ran, low.round, low.grants) == (True, None, ())
    assert low.order.state.status is OrderStatus.EXPIRED

    _funded_order(book, "instant-109", limit_price=109_999_999)
    assert book.fill_instant("instant-109").round is None

    _funded_order(book, "instant-110", limit_price=110_000_000)
    high = book.fill_instant("instant-110")
    assert high.round is not None and high.round.price == 110_000_000
    assert [g.offer_id for g in high.grants] == ["off-1"]
    waiting = (book.get_order("waits-100"), book.get_order("waits-90"))
    assert [o.state.status for o in waiting if o is not None] == [OrderStatus.NEW, OrderStatus.NEW]


def test_fill_instant_floor_leaves_out_orders_that_are_not_waiting(env: BookEnv) -> None:
    """Only other accounts' funded orders whose deadline is ahead count: not
    the buyer's own, not one still waiting for its hold, not a cancelled one,
    not one past its deadline. A pegged order counts at its ceiling."""
    book = env.book
    book.add_grade("pro")
    _live_offer(book, "off-1", limit_price=30_000_000)

    _funded_order(book, "own-resting", limit_price=200_000_000, owner="buyer-x")
    book.place_order(
        order_id="unfunded",
        grade="pro",
        owner="buyer-unfunded",
        batch_id="batch-unfunded",
        limit_price=200_000_000,
        quantity=1,
        hold_microdollars=order_hold_microdollars(200_000_000, [(10_000, 2_000)]),
        lifetime_seconds=60,
    )
    _funded_order(book, "cancelled", limit_price=200_000_000)
    book.cancel_order("cancelled")
    _funded_order(book, "past-deadline", limit_price=200_000_000)
    with env.pool.connection() as conn:
        conn.execute(
            "UPDATE auction_orders SET created_at = created_at - interval '1 hour', "
            "deadline = clock_timestamp() - interval '1 second' WHERE order_id = 'past-deadline'"
        )

    _funded_order(book, "instant-own", limit_price=33_000_000, owner="buyer-x")
    own = book.fill_instant("instant-own")
    assert own.round is not None and own.round.price == 33_000_000
    book.cancel_order("own-resting")

    _funded_order(book, "pegged", limit_price=60_000_000, limit_bps=5_000)
    _funded_order(book, "instant-under-ceiling", limit_price=65_999_999)
    assert book.fill_instant("instant-under-ceiling").round is None
    _funded_order(book, "instant-over-ceiling", limit_price=66_000_000)
    over = book.fill_instant("instant-over-ceiling")
    assert over.round is not None and over.round.price == 66_000_000


def test_fill_instant_floor_counts_a_partly_filled_order_and_no_other_grade(env: BookEnv) -> None:
    """A waiting order that a round filled in part still counts at its whole
    limit while it has open work. A higher bid in another grade does not count."""
    book = env.book
    book.add_grade("pro")
    book.add_grade("other")
    _live_offer(book, "off-1", limit_price=30_000_000, capacity=1)
    _funded_order(book, "waits-100", limit_price=100_000_000, quantity=2)
    first = book.run_round("pro")
    assert first.round is not None and first.round.volume == 1
    partly = book.get_order("waits-100")
    assert partly is not None and partly.state.status is OrderStatus.PARTIALLY_FILLED
    _live_offer(book, "off-2", limit_price=30_000_000, capacity=1)

    _funded_order(book, "instant-109", limit_price=109_999_999)
    assert book.fill_instant("instant-109").round is None
    _funded_order(book, "instant-110", limit_price=110_000_000)
    took = book.fill_instant("instant-110")
    assert took.round is not None and [g.offer_id for g in took.grants] == ["off-2"]

    book.cancel_order("waits-100")
    book.place_offer(
        offer_id="off-other",
        grade="other",
        owner="seller-other",
        provider="provider-other",
        model="m1",
        limit_price=30_000_000,
        max_concurrency=5,
    )
    book.resume_offer("off-other")
    book.place_order(
        order_id="waits-other",
        grade="other",
        owner="buyer-other",
        batch_id="batch-waits-other",
        limit_price=500_000_000,
        quantity=1,
        hold_microdollars=order_hold_microdollars(500_000_000, [(10_000, 2_000)]),
        lifetime_seconds=60,
    )
    book.record_hold_result("waits-other", refused=False)
    _live_offer(book, "off-3", limit_price=30_000_000, capacity=1)
    _funded_order(book, "instant-33", limit_price=33_000_000)
    cheap = book.fill_instant("instant-33")
    assert cheap.round is not None and cheap.round.price == 33_000_000


def test_fill_instant_floor_counts_a_waiting_order_until_its_deadline(
    env: BookEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A waiting order counts while its deadline is after the solo round's
    clock, and not at its deadline, when a round would expire it."""
    book = env.book
    book.add_grade("pro")
    _live_offer(book, "off-1", limit_price=30_000_000)
    _funded_order(book, "waits-100", limit_price=100_000_000, lifetime_seconds=3600)
    deadline = datetime.now(UTC).replace(microsecond=0) + timedelta(minutes=10)
    with env.pool.connection() as conn:
        conn.execute(
            "UPDATE auction_orders SET deadline = %s WHERE order_id = 'waits-100'", [deadline]
        )
    # Each Instant order is placed only when its turn comes, so the one
    # waiting order is the only bid the floor can count.
    _funded_order(book, "instant-before", limit_price=33_000_000, lifetime_seconds=3600)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: deadline - timedelta(microseconds=1))
        assert book.fill_instant("instant-before").round is None
    _funded_order(book, "instant-at", limit_price=33_000_000, lifetime_seconds=3600)
    with monkeypatch.context() as mp:
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: deadline)
        at = book.fill_instant("instant-at")
    assert at.round is not None and at.round.price == 33_000_000


def test_fill_instant_floor_applies_to_a_pegged_orders_resolved_limit(env: BookEnv) -> None:
    """A pegged Instant order is held to the floor at the limit its peg
    resolves to, not at its ceiling: pegged at 30% of an index that makes that
    a price of 30, its limit is under the floor of 33, though its ceiling is 50."""
    index_level = 370_000_000
    assert price_at(index_level, 3_000) == 30_000_000
    assert price_at(index_level, 3_300) == 33_000_000
    book = env.book
    book.add_grade("pro")
    _live_offer(book, "off-1", limit_price=30_000_000)
    _funded_order(book, "pegged-30", limit_price=50_000_000, limit_bps=3_000)
    assert book.fill_instant("pegged-30", index_level=index_level).round is None
    _funded_order(book, "pegged-33", limit_price=50_000_000, limit_bps=3_300)
    took = book.fill_instant("pegged-33", index_level=index_level)
    assert took.round is not None and took.round.price == 33_000_000


def test_fill_instant_floor_reads_the_book_after_waiting_for_the_offers(
    env: BookEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two Instant orders from different accounts at 50 race for one grade.
    The first locks the offers and reads the second as waiting, so its floor is
    55 and it misses. The second waits for the offer locks and must read the
    book after the first has ended, so its floor is 33 and it fills at 50. A
    read taken before the offer locks would still see the first order open."""
    monkeypatch.setattr(book_mod, "INSTANT_LOCK_TIMEOUT_MS", 120_000)
    book = env.book
    book.add_grade("pro")
    _live_offer(book, "off-1", limit_price=30_000_000)
    _funded_order(book, "first", limit_price=50_000_000)
    _funded_order(book, "second", limit_price=50_000_000)

    pool2 = env.make_pool(max_size=2, lock_timeout_ms=30_000)
    book2 = AuctionBook(pool2)
    first_holding = threading.Event()
    release_first = threading.Event()
    first_pid: list[int] = []
    out: dict[str, InstantResult] = {}
    errors: list[BaseException] = []
    orig_clock = book_mod._clock_timestamp
    orig_clear_solo = book_mod.clear_solo

    def _clock(conn: psycopg.Connection[Any]) -> datetime:
        if threading.current_thread().name == "solo-first" and not first_pid:
            row = conn.execute("SELECT pg_backend_pid()").fetchone()
            assert row is not None
            first_pid.append(int(row[0]))
        return orig_clock(conn)

    def _clear(bid: Any, asks: Any, **kwargs: Any) -> Any:
        if threading.current_thread().name == "solo-first":
            first_holding.set()
            assert release_first.wait(timeout=HANG), "timed out releasing the first solo round"
        return orig_clear_solo(bid, asks, **kwargs)

    def _run(name: str, target_book: AuctionBook, order_id: str) -> None:
        try:
            out[order_id] = target_book.fill_instant(order_id)
        except BaseException as exc:
            errors.append(exc)
        finally:
            if name == "solo-first":
                first_holding.set()

    blocked = False
    try:
        with monkeypatch.context() as mp:
            mp.setattr(book_mod, "_clock_timestamp", _clock)
            mp.setattr(book_mod, "clear_solo", _clear)
            ta = threading.Thread(target=_run, args=("solo-first", book, "first"), name="solo-first")
            tb = threading.Thread(target=_run, args=("solo-second", book2, "second"), name="solo-second")
            ta.start()
            try:
                assert first_holding.wait(timeout=HANG)
                assert errors == [], errors
                assert len(first_pid) == 1
                tb.start()
                with env.open_raw_connection(autocommit=True) as observer:
                    blocked = _wait_until_blocked_or_exited(observer, first_pid[0], tb)
            finally:
                release_first.set()
                ta.join(timeout=HANG)
                if tb.ident is not None:
                    tb.join(timeout=HANG)
    finally:
        pool2.close()

    assert not ta.is_alive() and not tb.is_alive()
    assert errors == [], errors
    assert blocked, "the second solo round did not wait for the first one's offer locks"
    assert out["first"].round is None and out["first"].grants == ()
    assert out["second"].round is not None and out["second"].round.price == 50_000_000
    assert [g.offer_id for g in out["second"].grants] == ["off-1"]


def _generic_plan(env: BookEnv, query: str, args: str) -> str:
    """EXPLAIN ``query`` as psycopg runs it once prepared: a generic plan, with
    sequential scans off so that only a usable index can win."""
    numbered = iter(range(1, query.count("%s") + 1))
    prepared = re.sub(r"%s", lambda _m: f"${next(numbered)}", query)
    pool = env.make_pool(max_size=1)
    try:
        with pool.connection() as conn:
            conn.prepare_threshold = None
            conn.execute(f"PREPARE generic_plan_probe AS {prepared}")
            conn.execute("SET LOCAL plan_cache_mode = force_generic_plan")
            conn.execute("SET LOCAL enable_seqscan = off")
            rows = conn.execute(f"EXPLAIN EXECUTE generic_plan_probe({args})").fetchall()
            conn.execute("DEALLOCATE generic_plan_probe")
    finally:
        pool.close()
    return "\n".join(str(row[0]) for row in rows)


@pytest.mark.parametrize("instant_column", [False, True])
def test_waiting_bid_reads_use_their_partial_index_under_a_generic_plan(
    env: BookEnv, instant_column: bool
) -> None:
    """psycopg prepares a statement after five runs, and a generic plan cannot
    match a partial index through a bound status list. Both parts of the read
    name their statuses literally; with sequential scans off, the generic plan
    must use auction_orders_open_by_grade_price for each."""
    query = book_mod._WAITING_BID_SQL[instant_column]
    part = "'pro', clock_timestamp(), ARRAY['ord-x']"
    plan = _generic_plan(env, query, f"ARRAY['buyer-x'], {part}, {part}")
    assert plan.count("auction_orders_open_by_grade_price") == 2, plan


def test_waiting_bid_read_runs_its_second_part_only_for_an_account_of_the_step(
    env: BookEnv,
) -> None:
    """The best bid of the other accounts is sought only when the best bid's
    account placed one of the step's orders; both answers come from one
    statement."""
    book = env.book
    book.add_grade("pro")
    _funded_order(book, "w-40", limit_price=40_000_000, owner="alice")
    _funded_order(book, "w-30", limit_price=30_000_000, owner="bob")
    query = book_mod._WAITING_BID_SQL[True]
    with env.pool.connection() as conn:
        now = book_mod._clock_timestamp(conn)

        def plan(owners: list[str]) -> str:
            rows = conn.execute(
                "EXPLAIN (ANALYZE, COSTS OFF, TIMING OFF, SUMMARY OFF) " + query,
                [owners, "pro", now, [], "pro", now, []],
            ).fetchall()
            return "\n".join(str(row[0]) for row in rows)

        def read(owners: list[str]) -> Any:
            return book_mod._read_waiting_bids(
                conn, grade="pro", at=now, leave_out=[], owners=owners, instant_column=True
            )

        assert "never executed" in plan(["carol"])
        assert "never executed" not in plan(["alice"])
        assert read(["carol"]) == book_mod._WaitingBids(40_000_000, "alice", None)
        assert read(["alice", "carol"]) == book_mod._WaitingBids(40_000_000, "alice", 30_000_000)


def test_instant_group_lock_seeks_its_orders_under_a_generic_plan(env: BookEnv) -> None:
    """The group lock finds the open Instant orders through
    auction_orders_instant_open and fetches them by an index on order_id, under
    a generic plan too: neither step reads the whole table."""
    plan = _generic_plan(env, book_mod._LOCK_INSTANT_GROUP_SQL, "'ord-x', 'pro', 256")
    assert "auction_orders_instant_open" in plan, plan
    assert "Index Cond: (order_id = ANY" in plan, plan
    assert "Seq Scan" not in plan, plan


def _funded_instant(
    book: AuctionBook,
    order_id: str,
    *,
    limit_price: int,
    quantity: int = 1,
    owner: str | None = None,
    limit_bps: int | None = None,
) -> None:
    book.place_order(
        order_id=order_id,
        grade="pro",
        owner=owner or f"buyer-{order_id}",
        batch_id=f"batch-{order_id}",
        limit_price=limit_price,
        limit_bps=limit_bps,
        quantity=quantity,
        hold_microdollars=order_hold_microdollars(limit_price, [(10_000, 2_000)] * quantity),
        lifetime_seconds=60,
        instant=True,
    )
    book.record_hold_result(order_id, refused=False)


def _instant_mark(env: BookEnv, order_id: str) -> bool:
    with env.pool.connection() as conn:
        row = conn.execute(
            "SELECT instant FROM auction_orders WHERE order_id = %s", [order_id]
        ).fetchone()
    assert row is not None
    return bool(row[0])


def test_place_order_marks_an_instant_order_and_a_replay_does_not_compare_the_mark(
    env: BookEnv,
) -> None:
    book = env.book
    book.add_grade("pro")
    _funded_instant(book, "inst", limit_price=50_000_000)
    _funded_order(book, "plain", limit_price=50_000_000)
    assert (_instant_mark(env, "inst"), _instant_mark(env, "plain")) == (True, False)

    counts = _table_row_counts(env.pool)
    replay = book.place_order(
        order_id="inst",
        grade="pro",
        owner="buyer-inst",
        batch_id="batch-inst",
        limit_price=50_000_000,
        quantity=1,
        hold_microdollars=order_hold_microdollars(50_000_000, [(10_000, 2_000)]),
        lifetime_seconds=60,
    )
    assert replay == book.get_order("inst")
    assert _instant_mark(env, "inst") is True
    assert _table_row_counts(env.pool) == counts


def test_fill_instant_matches_the_instant_orders_open_in_its_grade_highest_limit_first(
    env: BookEnv,
) -> None:
    """Three Instant orders from three accounts are open at 50, 70 and 60, two
    slots are offered at 30 and 40, and an ordinary order waits at 40. The step
    of the order at 50 matches all three, highest first, each at its own limit
    and over the floor of 44 (10% over the waiting 40): 70 takes the slot at 30,
    60 the slot at 40, and 50 finds none. It ends all three, each traded order
    in a round of its own; the ordinary order still waits."""
    book = env.book
    book.add_grade("pro")
    _live_offer(book, "off-30", limit_price=30_000_000, capacity=1)
    _live_offer(book, "off-40", limit_price=40_000_000, capacity=1)
    _funded_order(book, "waits-40", limit_price=40_000_000)
    _funded_instant(book, "i-50", limit_price=50_000_000)
    _funded_instant(book, "i-70", limit_price=70_000_000)
    _funded_instant(book, "i-60", limit_price=60_000_000)

    res = book.fill_instant("i-50")
    assert (res.ran, res.round, res.grants, res.ended_elsewhere) == (True, None, (), False)
    assert res.order.state == OrderState(OrderStatus.EXPIRED, 1, 0, 0, 0)
    others = {order.order_id: order for order in res.others}
    assert set(others) == {"i-70", "i-60"}
    for order_id in ("i-70", "i-60"):
        assert others[order_id].state == OrderState(OrderStatus.EXPIRED, 1, 0, 1, 0)
        assert book.get_order(order_id) == others[order_id]
    assert [(g.offer_id, g.price) for g in book.list_order_grants("i-70")] == [
        ("off-30", 70_000_000)
    ]
    assert [(g.offer_id, g.price) for g in book.list_order_grants("i-60")] == [
        ("off-40", 60_000_000)
    ]
    with env.pool.connection() as conn:
        clears = conn.execute(
            "SELECT price, volume, cleared_at FROM auction_clears ORDER BY clear_id"
        ).fetchall()
        released = conn.execute(
            "SELECT order_id FROM auction_ledger_outbox WHERE kind = 'release' ORDER BY outbox_id"
        ).fetchall()
    assert [(row[0], row[1]) for row in clears] == [(70_000_000, 1), (60_000_000, 1)]
    assert clears[0][2] < clears[1][2]
    assert released == [("i-50",)]
    # Each grant is stamped with its own round's time.
    for order_id, clear_at in (("i-70", clears[0][2]), ("i-60", clears[1][2])):
        (grant,) = book.list_order_grants(order_id)
        assert grant.created_at == clear_at
    with env.pool.connection() as conn:
        events = conn.execute(
            "SELECT kind, order_id, detail FROM auction_events "
            "WHERE kind IN ('round_cleared', 'order_expired') ORDER BY event_id"
        ).fetchall()
    assert [(kind, order_id) for kind, order_id, _detail in events] == [
        ("round_cleared", None),
        ("round_cleared", None),
        ("order_expired", "i-70"),
        ("order_expired", "i-60"),
        ("order_expired", "i-50"),
    ]
    assert [
        (d["price"], d["volume"], d["grants"], d["expired_orders"], d["solo"])
        for _kind, _order_id, d in events[:2]
    ] == [(70_000_000, 1, 1, 1, True), (60_000_000, 1, 1, 1, True)]
    waits = book.get_order("waits-40")
    assert waits is not None and waits.state.status is OrderStatus.NEW

    # Each ended order's own call finds it ended and writes nothing.
    counts = _table_row_counts(env.pool)
    again = book.fill_instant("i-70")
    assert (again.ran, again.ended_elsewhere, again.order) == (False, False, others["i-70"])
    assert _table_row_counts(env.pool) == counts
    env.assert_invariants()


def test_fill_instant_matches_at_most_the_group_limit_of_other_orders(
    env: BookEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With room for one other order, the step takes the open Instant order with
    the lowest id besides its own, and leaves the rest for their own calls."""
    monkeypatch.setattr(book_mod, "INSTANT_GROUP_MAX", 1)
    book = env.book
    book.add_grade("pro")
    _live_offer(book, "off-1", limit_price=30_000_000, capacity=5)
    for order_id in ("c-3", "a-1", "b-2", "z-own"):
        _funded_instant(book, order_id, limit_price=50_000_000)

    res = book.fill_instant("z-own")
    assert res.round is not None
    assert [order.order_id for order in res.others] == ["a-1"]
    for order_id in ("b-2", "c-3"):
        left = book.get_order(order_id)
        assert left is not None and left.state.status is OrderStatus.NEW, order_id


def test_fill_instant_ranks_a_pegged_order_by_its_resolved_limit(env: BookEnv) -> None:
    """A pegged Instant order is held to the limit its peg resolves to, not its
    ceiling: with a ceiling of 90 and a peg resolving near 45, it ranks after
    orders at 60 and 50, and the two slots go to those."""
    level = 100_000_000
    pegged_limit = book_mod.pegged_bid_limit(level, 16_650, 90_000_000)
    assert 40_000_000 < pegged_limit < 50_000_000
    book = env.book
    book.add_grade("pro")
    _live_offer(book, "off-30", limit_price=30_000_000, capacity=1)
    _live_offer(book, "off-31", limit_price=31_000_000, capacity=1)
    _funded_instant(book, "i-60", limit_price=60_000_000)
    _funded_instant(book, "i-50", limit_price=50_000_000)
    _funded_instant(book, "i-pegged", limit_price=90_000_000, limit_bps=16_650)

    res = book.fill_instant("i-pegged", index_level=level)
    assert res.grants == ()
    assert res.order.state == OrderState(OrderStatus.EXPIRED, 1, 0, 0, 0)
    assert [(g.offer_id, g.price) for g in book.list_order_grants("i-60")] == [
        ("off-30", 60_000_000)
    ]
    assert [(g.offer_id, g.price) for g in book.list_order_grants("i-50")] == [
        ("off-31", 50_000_000)
    ]


def test_fill_instant_floor_follows_the_cheapest_slot_left(env: BookEnv) -> None:
    """With nothing waiting, each order's floor is 10% over the cheapest slot
    still free when its turn comes. The order at 60 takes the slot at 30; the
    slot left is at 50, so the floor is 55, and the order at 54 is not matched,
    though it would have cleared the floor of 33 the first slot set."""
    book = env.book
    book.add_grade("pro")
    _live_offer(book, "off-30", limit_price=30_000_000, capacity=1)
    _live_offer(book, "off-50", limit_price=50_000_000, capacity=1)
    _funded_instant(book, "i-60", limit_price=60_000_000)
    _funded_instant(book, "i-54", limit_price=54_000_000)

    res = book.fill_instant("i-54")
    assert res.grants == ()
    assert res.order.state == OrderState(OrderStatus.EXPIRED, 1, 0, 0, 0)
    assert [(g.offer_id, g.price) for g in book.list_order_grants("i-60")] == [
        ("off-30", 60_000_000)
    ]
    off_50 = book.get_offer("off-50")
    assert off_50 is not None and off_50.in_flight == 0


def _probe_row_locks(probe: psycopg.Connection[Any], order_ids: Sequence[str]) -> dict[str, bool]:
    """Which of ``order_ids`` another transaction holds now: each is tried
    FOR NO KEY UPDATE NOWAIT and let go at once."""
    held: dict[str, bool] = {}
    for order_id in order_ids:
        try:
            probe.execute(
                "SELECT 1 FROM auction_orders WHERE order_id = %s FOR NO KEY UPDATE NOWAIT",
                [order_id],
            )
            held[order_id] = False
        except psycopg.errors.LockNotAvailable:
            held[order_id] = True
        probe.rollback()
    return held


def _step_blocked_by_a_holder(
    env: BookEnv,
    book: AuctionBook,
    order_id: str,
    *,
    held: str,
    while_blocked: Callable[[psycopg.Connection[Any], psycopg.Connection[Any]], None],
) -> InstantResult:
    """Run ``fill_instant(order_id)`` while another transaction holds the row
    of ``held``: once the step waits on it, call ``while_blocked(holder,
    probe)``, then end the holder's transaction (``while_blocked`` may commit
    it first)."""
    out: dict[str, InstantResult] = {}
    errors: list[BaseException] = []

    def _run() -> None:
        try:
            out["res"] = book.fill_instant(order_id)
        except BaseException as exc:
            errors.append(exc)

    with (
        env.open_raw_connection() as holder,
        env.open_raw_connection() as probe,
        env.open_raw_connection(autocommit=True) as observer,
    ):
        holder.execute(
            "SELECT 1 FROM auction_orders WHERE order_id = %s FOR NO KEY UPDATE", [held]
        )
        pid_row = holder.execute("SELECT pg_backend_pid()").fetchone()
        assert pid_row is not None
        worker = threading.Thread(target=_run, name="solo-blocked")
        worker.start()
        try:
            assert _wait_until_blocked_or_exited(observer, int(pid_row[0]), worker)
            while_blocked(holder, probe)
        finally:
            holder.rollback()
            worker.join(timeout=HANG)
    assert not worker.is_alive()
    assert errors == [], errors
    return out["res"]


def test_fill_instant_locks_its_group_in_order_id_order_and_leaves_out_a_peer_ended_meanwhile(
    env: BookEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With "m-2" held elsewhere, the step of "k-own" has locked "a-1" and its
    own order, the ids before "m-2", and not "z-3", the one after: it locks in
    order_id order. "m-2" is cancelled while the step waits for it; the step
    then finds it no longer open and matches the others without it."""
    monkeypatch.setattr(book_mod, "INSTANT_LOCK_TIMEOUT_MS", 60_000)
    book = env.book
    book.add_grade("pro")
    _live_offer(book, "off-1", limit_price=30_000_000, capacity=5)
    for order_id in ("a-1", "m-2", "z-3", "k-own"):
        _funded_instant(book, order_id, limit_price=50_000_000)
    seen_locks: list[dict[str, bool]] = []

    def _while_blocked(holder: psycopg.Connection[Any], probe: psycopg.Connection[Any]) -> None:
        seen_locks.append(_probe_row_locks(probe, ["a-1", "k-own", "z-3"]))
        holder.execute(
            "UPDATE auction_orders SET status = 'canceled', open_quantity = 0 "
            "WHERE order_id = 'm-2'"
        )
        holder.commit()

    res = _step_blocked_by_a_holder(env, book, "k-own", held="m-2", while_blocked=_while_blocked)
    assert seen_locks == [{"a-1": True, "k-own": True, "z-3": False}]
    assert res.ran is True
    assert res.order.state == OrderState(OrderStatus.EXPIRED, 1, 0, 1, 0)
    assert sorted(order.order_id for order in res.others) == ["a-1", "z-3"]
    peer = book.get_order("m-2")
    assert peer is not None and peer.state.status is OrderStatus.CANCELED
    assert book.list_order_grants("m-2") == ()


def test_fill_instant_finds_its_order_expired_by_another_transaction_while_it_waited(
    env: BookEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The order was open when the call first read it; another transaction (a
    round at the order's deadline, say) expires it while the call waits for its
    lock. The call writes nothing, matches no other order, and says the order
    was ended elsewhere."""
    monkeypatch.setattr(book_mod, "INSTANT_LOCK_TIMEOUT_MS", 60_000)
    book = env.book
    book.add_grade("pro")
    _live_offer(book, "off-1", limit_price=30_000_000, capacity=5)
    _funded_instant(book, "k-own", limit_price=50_000_000)
    _funded_instant(book, "peer", limit_price=50_000_000)
    counts: list[dict[str, int]] = []

    def _while_blocked(holder: psycopg.Connection[Any], _probe: psycopg.Connection[Any]) -> None:
        holder.execute(
            "UPDATE auction_orders SET status = 'expired', open_quantity = 0 "
            "WHERE order_id = 'k-own'"
        )
        holder.commit()
        counts.append(_table_row_counts(env.pool))

    res = _step_blocked_by_a_holder(env, book, "k-own", held="k-own", while_blocked=_while_blocked)
    assert (res.ran, res.ended_elsewhere, res.round, res.grants, res.others) == (
        False,
        True,
        None,
        (),
        (),
    )
    assert res.order.state == OrderState(OrderStatus.EXPIRED, 1, 0, 0, 0)
    assert _table_row_counts(env.pool) == counts[0]
    peer = book.get_order("peer")
    assert peer is not None and peer.state.status is OrderStatus.NEW


def test_fill_instant_for_an_order_already_ended_waits_for_no_other_orders_lock(
    env: BookEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An order already ended at the call's first read has nothing to match:
    the call locks its own row alone, so an open Instant order that another
    transaction holds does not hold it up: a wait for that lock would end in a
    ConflictError, as the holder keeps it until the call has returned."""
    monkeypatch.setattr(book_mod, "INSTANT_LOCK_TIMEOUT_MS", 5_000)
    book = env.book
    book.add_grade("pro")
    _live_offer(book, "off-1", limit_price=30_000_000, capacity=5)
    _funded_instant(book, "done", limit_price=50_000_000)
    assert book.fill_instant("done").order.state.status is OrderStatus.EXPIRED
    _funded_instant(book, "busy", limit_price=50_000_000)

    with env.open_raw_connection() as holder:
        holder.execute("SELECT 1 FROM auction_orders WHERE order_id = 'busy' FOR NO KEY UPDATE")
        res = book.fill_instant("done")
        holder.rollback()
    assert (res.ran, res.ended_elsewhere) == (False, False)


@contextmanager
def _statements_run(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """The text of every statement run through ``psycopg.Connection.execute``
    inside the block."""
    seen: list[str] = []
    real_execute = psycopg.Connection.execute

    def _spy(self: psycopg.Connection[Any], query: Any, params: Any = None, **kwargs: Any) -> Any:
        seen.append(query if isinstance(query, str) else repr(query))
        return real_execute(self, query, params, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(psycopg.Connection, "execute", _spy)
        yield seen


def test_round_and_instant_step_statements_do_not_grow_with_their_orders(
    env: BookEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A round that grants six orders and expires six others runs as many
    statements as one that grants two and expires two; a solo step that
    matches five orders runs as many as one that matches two, and so does one
    that ends five orders unmatched, releasing their holds, against one that
    ends two: each kind of row is written with one statement. The floor's read
    is one statement."""
    book = env.book
    book.add_grade("pro")

    def _round(n: int, tag: str) -> list[str]:
        for i in range(n):
            _live_offer(book, f"off-{tag}-{i}", limit_price=30_000_000, capacity=1)
            _funded_order(book, f"ord-{tag}-{i}", limit_price=50_000_000)
            _funded_order(book, f"late-{tag}-{i}", limit_price=50_000_000)
            env.expire_order_deadline(f"late-{tag}-{i}")
        with _statements_run(monkeypatch) as seen:
            result = book.run_round("pro")
        assert len(result.grants) == n
        assert sorted(result.expired_order_ids) == sorted(f"late-{tag}-{i}" for i in range(n))
        # One event per grant, in the order the grants were made.
        with env.pool.connection() as conn:
            events = conn.execute(
                "SELECT grant_id FROM auction_events WHERE kind = 'grant_created' "
                "AND grant_id = ANY(%s) ORDER BY event_id",
                [[grant.grant_id for grant in result.grants]],
            ).fetchall()
        assert [row[0] for row in events] == [grant.grant_id for grant in result.grants]
        return seen

    small, large = _round(2, "a"), _round(6, "b")
    assert len(small) == len(large), (small, large)
    assert sum(q.lstrip().startswith("INSERT INTO auction_grants") for q in large) == 1

    def _step(n: int, tag: str) -> list[str]:
        _live_offer(book, f"off-{tag}", limit_price=30_000_000, capacity=n)
        for i in range(n):
            _funded_instant(book, f"i-{tag}-{i}", limit_price=50_000_000)
        with _statements_run(monkeypatch) as seen:
            result = book.fill_instant(f"i-{tag}-0")
        assert len(result.others) == n - 1
        assert all(order.state.granted == 1 for order in (result.order, *result.others))
        return seen

    small, large = _step(2, "c"), _step(5, "d")
    assert len(small) == len(large), (small, large)

    def _unmatched_step(n: int, tag: str) -> list[str]:
        # Every offer is in use: nothing can be matched.
        for i in range(n):
            _funded_instant(book, f"u-{tag}-{i}", limit_price=50_000_000)
        with _statements_run(monkeypatch) as seen:
            result = book.fill_instant(f"u-{tag}-0")
        ended = (result.order, *result.others)
        assert len(ended) == n
        assert all(order.state == OrderState(OrderStatus.EXPIRED, 1, 0, 0, 0) for order in ended)
        return seen

    small, large = _unmatched_step(2, "e"), _unmatched_step(5, "f")
    assert len(small) == len(large), (small, large)
    for order_id in ("u-f-0", "u-f-4"):
        assert [row.kind for row in book.list_order_outbox(order_id)] == [
            OutboxKind.HOLD,
            OutboxKind.RELEASE,
        ]

    # Two bids wait, from two accounts; the best is the step's own account's,
    # so the read also finds the other account's best, in the same statement.
    _funded_order(book, "w-45", limit_price=45_000_000, owner="buyer-a")
    _funded_order(book, "w-41", limit_price=41_000_000, owner="buyer-b")
    with env.pool.connection() as conn:
        now = book_mod._clock_timestamp(conn)
        with _statements_run(monkeypatch) as seen:
            waiting = book_mod._read_waiting_bids(
                conn,
                grade="pro",
                at=now,
                leave_out=[],
                owners=["buyer-a", "buyer-c"],
                instant_column=True,
            )
    assert waiting == book_mod._WaitingBids(45_000_000, "buyer-a", 41_000_000)
    assert seen == [book_mod._WAITING_BID_SQL[True]]


def test_has_instant_column_stops_asking_the_catalog_once_it_has_seen_the_column(
    env: BookEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    book = AuctionBook(env.pool)
    book.add_grade("pro")
    _live_offer(book, "off-1", limit_price=30_000_000, capacity=5)
    with _statements_run(monkeypatch) as seen:
        _funded_instant(book, "i-1", limit_price=50_000_000)
        _funded_instant(book, "i-2", limit_price=50_000_000)
        book.fill_instant("i-1")
    assert seen.count(book_mod._INSTANT_COLUMN_SQL) == 1


def test_fill_instant_ties_go_to_the_earlier_order_and_ordinary_orders_never_join(
    env: BookEnv,
) -> None:
    """Two Instant orders at the same limit and one slot: the one placed first
    takes it, whichever call runs the step. An ordinary order at a higher
    limit is not matched by the step, and it counts toward the floor."""
    book = env.book
    book.add_grade("pro")
    _live_offer(book, "off-1", limit_price=30_000_000, capacity=1)
    _funded_order(book, "plain-55", limit_price=55_000_000)
    _funded_instant(book, "z-first", limit_price=61_000_000)
    _funded_instant(book, "a-second", limit_price=61_000_000)

    res = book.fill_instant("a-second")
    assert res.round is None
    assert [order.order_id for order in res.others] == ["z-first"]
    assert [g.price for g in book.list_order_grants("z-first")] == [61_000_000]
    plain = book.get_order("plain-55")
    assert plain is not None and plain.state.status is OrderStatus.NEW

    # The floor counted the ordinary order: 10% over 55 is 60.5, which 61 clears
    # and 60 would not.
    _live_offer(book, "off-2", limit_price=30_000_000, capacity=1)
    _funded_instant(book, "i-60", limit_price=60_000_000)
    assert book.fill_instant("i-60").round is None
    env.assert_invariants()


def test_fill_instant_leaves_out_instant_orders_it_cannot_match_now(env: BookEnv) -> None:
    """Another Instant order joins only if it is open, before its deadline, can
    be priced, and fits the round size; the others are left as they are, for
    their own calls, and are not counted as waiting either."""
    book = AuctionBook(env.pool, max_round_total=3)
    book.add_grade("pro")
    _live_offer(book, "off-1", limit_price=30_000_000, capacity=3)
    _funded_instant(book, "own", limit_price=50_000_000)
    _funded_instant(book, "too-big", limit_price=60_000_000, quantity=4)
    _funded_instant(book, "pegged", limit_price=60_000_000, limit_bps=3_000)
    _funded_instant(book, "overdue", limit_price=70_000_000)
    _funded_instant(book, "not-funded", limit_price=80_000_000)
    with env.pool.connection() as conn:
        conn.execute(
            "UPDATE auction_orders SET created_at = clock_timestamp() - interval '2 minutes', "
            "deadline = clock_timestamp() - interval '1 minute' WHERE order_id = 'overdue'"
        )
        conn.execute(
            "UPDATE auction_orders SET status = 'pending_new' WHERE order_id = 'not-funded'"
        )

    res = book.fill_instant("own")
    assert res.round is not None and res.round.price == 50_000_000
    assert res.others == ()
    for order_id in ("too-big", "pegged", "overdue"):
        left = book.get_order(order_id)
        assert left is not None and left.state.status is OrderStatus.NEW, order_id
        assert book.list_order_grants(order_id) == ()
    pending = book.get_order("not-funded")
    assert pending is not None and pending.state.status is OrderStatus.PENDING_NEW


def test_read_waiting_bids_leaves_out_instant_orders_and_gives_each_account_the_best_of_the_others(
    env: BookEnv,
) -> None:
    book = env.book
    book.add_grade("pro")
    _funded_order(book, "a-90", limit_price=90_000_000, owner="acct-a")
    _funded_order(book, "a-80", limit_price=80_000_000, owner="acct-a")
    _funded_order(book, "b-70", limit_price=70_000_000, owner="acct-b")
    _funded_instant(book, "c-95", limit_price=95_000_000, owner="acct-c")
    _funded_order(book, "d-99", limit_price=99_000_000, owner="acct-d")
    read = book_mod._read_waiting_bids
    with env.pool.connection() as conn:
        now = book_mod._clock_timestamp(conn)
        both = read(
            conn, grade="pro", at=now, leave_out=["d-99"], owners=["acct-a", "acct-z"],
            instant_column=True,
        )
        assert (both.best, both.best_owner, both.best_of_other_owners) == (
            90_000_000, "acct-a", 70_000_000,
        )
        assert (both.for_owner("acct-a"), both.for_owner("acct-z")) == (70_000_000, 90_000_000)

        # The second read runs only when the best bid's owner is asked about.
        one = read(
            conn, grade="pro", at=now, leave_out=["d-99"], owners=["acct-z"],
            instant_column=True,
        )
        assert (one.best, one.best_of_other_owners) == (90_000_000, None)

        # Without the column, an Instant order counts like any other.
        without = read(
            conn, grade="pro", at=now, leave_out=["d-99"], owners=["acct-c"],
            instant_column=False,
        )
        assert (without.best, without.best_owner, without.best_of_other_owners) == (
            95_000_000, "acct-c", 90_000_000,
        )

        empty = read(
            conn, grade="other", at=now, leave_out=[], owners=["acct-a"], instant_column=True
        )
        assert (empty.best, empty.for_owner("acct-a")) == (None, None)


def test_without_the_instant_column_each_step_matches_its_own_order_alone(env: BookEnv) -> None:
    """Until the schema job adds the column, orders are placed without the mark,
    each solo step matches only its own order, and the floor counts every open
    order. The same book uses the column from its first call after it appears."""
    with env.pool.connection() as conn:
        conn.execute("ALTER TABLE auction_orders DROP COLUMN instant")
    book = AuctionBook(env.pool)
    book.add_grade("pro")
    _live_offer(book, "off-1", limit_price=30_000_000, capacity=5)
    _funded_instant(book, "other-70", limit_price=70_000_000)
    _funded_instant(book, "own-60", limit_price=60_000_000)

    res = book.fill_instant("own-60")
    # The other Instant order counts as waiting: the floor is 77, so 60 misses.
    assert (res.round, res.others) == (None, ())
    other = book.get_order("other-70")
    assert other is not None and other.state.status is OrderStatus.NEW

    book.apply_schema()
    _funded_instant(book, "own-80", limit_price=80_000_000)
    assert _instant_mark(env, "own-80") is True
    assert _instant_mark(env, "other-70") is False
    res2 = book.fill_instant("own-80")
    # other-70 was placed without the mark: it does not join, and still counts.
    assert res2.round is not None and res2.round.price == 80_000_000
    assert res2.others == ()
    env.assert_invariants()


def test_fill_instant_call_that_waits_finds_its_order_ended_by_the_step_it_waited_for(
    env: BookEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first call's step locks both open Instant orders, then the offers,
    and matches both. The second call read its order open, then waited for the
    first's locks: it returns its order as the first left it, writes nothing
    (ran is false), and says the order was ended elsewhere."""
    monkeypatch.setattr(book_mod, "INSTANT_LOCK_TIMEOUT_MS", 120_000)
    book = env.book
    book.add_grade("pro")
    _live_offer(book, "off-1", limit_price=30_000_000, capacity=2)
    _funded_instant(book, "first", limit_price=50_000_000)
    _funded_instant(book, "second", limit_price=60_000_000)

    pool2 = env.make_pool(max_size=2, lock_timeout_ms=30_000)
    book2 = AuctionBook(pool2)
    first_holding = threading.Event()
    release_first = threading.Event()
    first_pid: list[int] = []
    out: dict[str, InstantResult] = {}
    errors: list[BaseException] = []
    orig_clock = book_mod._clock_timestamp
    orig_clear_solo = book_mod.clear_solo

    def _clock(conn: psycopg.Connection[Any]) -> datetime:
        if threading.current_thread().name == "solo-first" and not first_pid:
            row = conn.execute("SELECT pg_backend_pid()").fetchone()
            assert row is not None
            first_pid.append(int(row[0]))
        return orig_clock(conn)

    def _clear(bid: Any, asks: Any, **kwargs: Any) -> Any:
        if threading.current_thread().name == "solo-first":
            first_holding.set()
            assert release_first.wait(timeout=HANG), "timed out releasing the first step"
        return orig_clear_solo(bid, asks, **kwargs)

    def _run(name: str, target_book: AuctionBook, order_id: str) -> None:
        try:
            out[order_id] = target_book.fill_instant(order_id)
        except BaseException as exc:
            errors.append(exc)
        finally:
            if name == "solo-first":
                first_holding.set()

    blocked = False
    try:
        with monkeypatch.context() as mp:
            mp.setattr(book_mod, "_clock_timestamp", _clock)
            mp.setattr(book_mod, "clear_solo", _clear)
            ta = threading.Thread(target=_run, args=("solo-first", book, "first"), name="solo-first")
            tb = threading.Thread(
                target=_run, args=("solo-second", book2, "second"), name="solo-second"
            )
            ta.start()
            try:
                assert first_holding.wait(timeout=HANG)
                assert errors == [], errors
                assert len(first_pid) == 1
                tb.start()
                with env.open_raw_connection(autocommit=True) as observer:
                    blocked = _wait_until_blocked_or_exited(observer, first_pid[0], tb)
            finally:
                release_first.set()
                ta.join(timeout=HANG)
                if tb.ident is not None:
                    tb.join(timeout=HANG)
    finally:
        pool2.close()

    assert not ta.is_alive() and not tb.is_alive()
    assert errors == [], errors
    assert blocked, "the second call did not wait for the first call's locks"
    first, second = out["first"], out["second"]
    assert [order.order_id for order in first.others] == ["second"]
    assert first.round is not None and first.round.price == 50_000_000
    assert (second.ran, second.ended_elsewhere) == (False, True)
    assert (second.round, second.grants, second.others) == (None, (), ())
    assert second.order == first.others[0]
    assert second.order.state == OrderState(OrderStatus.EXPIRED, 1, 0, 1, 0)
    assert [g.price for g in book.list_order_grants("second")] == [60_000_000]
    env.assert_invariants()


def test_insert_solo_clears_steps_past_a_taken_timestamp(env: BookEnv) -> None:
    """Three solo rounds at t take t, t+1us and t+2us, but a round already holds
    t+1us: the second moves on past every timestamp tried, to t+3us."""
    book = env.book
    book.add_grade("pro")
    t = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    with env.pool.connection() as conn:
        conn.execute(
            "INSERT INTO auction_clears (grade, cleared_at) VALUES ('pro', %s)",
            [t + timedelta(microseconds=1)],
        )
        clearing = book_mod.clear_solo(
            Bid(order_id="o", owner="b", limit_price=50, quantity=1, deadline=1, sequence=1),
            [Ask(offer_id="f", owner="s", limit_price=30, quantity=1, sequence=1)],
        )
        rounds = book_mod._insert_solo_clears(
            conn, grade="pro", cleared_at=t, index_level=None, clearings=[clearing] * 3
        )
    assert [r.cleared_at - t for r in rounds] == [
        timedelta(microseconds=0),
        timedelta(microseconds=3),
        timedelta(microseconds=2),
    ]
    assert [r.price for r in rounds] == [50, 50, 50]


def test_live_offer_outside_todays_grade_is_left_out_of_matching(env: BookEnv) -> None:
    # The grade lists follow the index every day: a model can leave a grade while its
    # offer is live. Such an offer must not sell in that grade, and must match again,
    # untouched, once the model is back.
    allowed = {("pro", "p1", "m1")}
    book = AuctionBook(env.pool, offerable_now=lambda: allowed)
    book.add_grade("pro")
    for offer_id, model, price in (("off-out", "m2", 10), ("off-in", "m1", 30)):
        book.place_offer(
            offer_id=offer_id,
            grade="pro",
            owner="seller",
            provider="p1",
            model=model,
            limit_price=price,
            max_concurrency=5,
        )
        book.resume_offer(offer_id)
    for oid in ("o1", "o2"):
        book.place_order(
            order_id=oid,
            grade="pro",
            owner="buyer",
            batch_id=f"b-{oid}",
            limit_price=50,
            quantity=2,
            hold_microdollars=1_000,
            lifetime_seconds=3600,
        )
        book.record_hold_result(oid, refused=False)

    first = book.run_round("pro")
    assert first.grants, "the in-grade offer should fill"
    assert {g.offer_id for g in first.grants} == {"off-in"}  # the cheaper off-out is left out
    assert book.get_offer("off-out").status is OfferStatus.LIVE

    allowed.add(("pro", "p1", "m2"))
    book.place_order(
        order_id="o3",
        grade="pro",
        owner="buyer",
        batch_id="b-o3",
        limit_price=50,
        quantity=1,
        hold_microdollars=1_000,
        lifetime_seconds=3600,
    )
    book.record_hold_result("o3", refused=False)
    second = book.run_round("pro")
    assert "off-out" in {g.offer_id for g in second.grants}
    env.assert_invariants()



def test_instant_steps_and_their_floor_leave_out_offers_outside_todays_grade(
    env: BookEnv,
) -> None:
    """A grouped Instant step and its floor see only the offers that may sell
    today. A cheap offer whose model left the grade neither fills an Instant
    order nor lowers the floor: at 42 an order is under 10% over the 40 offer
    that may sell, though far over 10% above the 10 one that may not."""
    book = AuctionBook(env.pool, offerable_now=lambda: {("pro", "provider-off-in", "m1")})
    book.add_grade("pro")
    _live_offer(book, "off-out", limit_price=10_000_000, capacity=3)
    _live_offer(book, "off-in", limit_price=40_000_000, capacity=1)

    _funded_instant(book, "i-42", limit_price=42_000_000)
    res = book.fill_instant("i-42")
    assert res.ran and res.grants == ()
    assert book.list_order_grants("i-42") == ()

    _funded_instant(book, "i-50", limit_price=50_000_000)
    _funded_instant(book, "i-60", limit_price=60_000_000)
    res = book.fill_instant("i-50")
    assert res.ran
    granted = {
        order_id: [g.offer_id for g in book.list_order_grants(order_id)]
        for order_id in ("i-50", "i-60")
    }
    assert granted == {"i-50": [], "i-60": ["off-in"]}
    assert book.get_offer("off-out").status is OfferStatus.LIVE
    env.assert_invariants()


def test_the_service_book_leaves_out_offers_the_catalog_does_not_allow(
    env: BookEnv,
) -> None:
    """The service builds its book with today's grade lists (no test override):
    a made-up model is left out of matching while a real offerable pair sells."""
    from trusted_router.config import Settings
    from trusted_router.storage import InMemoryStore
    from trusted_router.token_auction import service as service_mod
    from trusted_router.token_auction.offerable import offerable_pairs

    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url="host=127.0.0.1 port=1 dbname=auction user=u password=pw",
    )
    service = service_mod.build_auction_service(cfg, store=InMemoryStore())
    try:
        allowed = service._book._offerable_now()
    finally:
        service.close()
    real = next(iter(offerable_pairs()))
    assert (real.grade, real.provider, real.model) in allowed
    assert ("pro", "provider-off-x", "m1") not in allowed

    book = AuctionBook(env.pool, offerable_now=service._book._offerable_now)
    book.add_grade(real.grade)
    for offer_id, provider, model, price in (
        ("off-fake", "made-up", "made-up/model", 10_000_000),
        ("off-real", real.provider, real.model, 30_000_000),
    ):
        book.place_offer(
            offer_id=offer_id,
            grade=real.grade,
            owner=f"seller-{offer_id}",
            provider=provider,
            model=model,
            limit_price=price,
            max_concurrency=1,
        )
        book.resume_offer(offer_id)
    book.place_order(
        order_id="o1",
        grade=real.grade,
        owner="buyer",
        batch_id="b-o1",
        limit_price=50_000_000,
        quantity=2,
        hold_microdollars=1_000,
        lifetime_seconds=3600,
    )
    book.record_hold_result("o1", refused=False)
    result = book.run_round(real.grade)
    assert {g.offer_id for g in result.grants} == {"off-real"}
    env.assert_invariants()
