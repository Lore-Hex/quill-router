"""Book-level tests for ``AuctionBook.pause_offer(..., only_if=...)``.

Signature and docstring checks run without a database. Database tests follow
``tests/test_token_auction_book.py``: they run when
``TR_CONFORMANCE_POSTGRES_DSN`` is set and skip otherwise.
"""

from __future__ import annotations

import inspect
import os
from collections.abc import Iterator
from typing import Any

import psycopg
import pytest

from tests.test_token_auction_book import BookEnv, _create_env, _destroy_env
from trusted_router.token_auction.book import AuctionBook, Offer, RuleError
from trusted_router.token_auction.lifecycle import OFFER_PAUSED_FOR_ERRORS, OfferStatus


def test_pause_offer_only_if_signature_and_docstring() -> None:
    sig = inspect.signature(AuctionBook.pause_offer)
    assert "only_if" in sig.parameters
    param = sig.parameters["only_if"]
    assert param.kind is inspect.Parameter.KEYWORD_ONLY
    assert param.default is None

    doc = " ".join((AuctionBook.pause_offer.__doc__ or "").split())
    assert "only_if" in doc
    assert "locked" in doc
    assert "returns false" in doc
    assert "withdrawn or suspended" in doc
    assert "returns true" in doc
    assert "rolls back" in doc
    assert "commits or rolls back" in doc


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


@pytest.fixture()
def env(pg_dsn: str, admin_conn: psycopg.Connection[Any]) -> Iterator[BookEnv]:
    book_env = _create_env(pg_dsn, admin_conn)
    try:
        yield book_env
    finally:
        _destroy_env(book_env)


def _place_live_offer(book: AuctionBook, offer_id: str, model: str) -> Offer:
    if book.get_grade("advanced") is None:
        book.add_grade("advanced")
    book.place_offer(
        offer_id=offer_id,
        grade="advanced",
        owner="acct-seller",
        provider="acme-gpu",
        model=model,
        max_concurrency=10,
        limit_price=30_000_000,
    )
    return book.resume_offer(offer_id)


def test_pg_pause_offer_only_if_false_leaves_live_offer_live_and_writes_no_event(
    env: BookEnv,
) -> None:
    live = _place_live_offer(env.book, "off-live", "acme/m-live")
    events_before = env.list_events()
    seen: list[tuple[psycopg.Connection[Any], Offer]] = []

    def refuse(conn: psycopg.Connection[Any], offer: Offer) -> bool:
        seen.append((conn, offer))
        return False

    returned = env.book.pause_offer(
        live.offer_id,
        paused_for=OFFER_PAUSED_FOR_ERRORS,
        only_if=refuse,
    )

    assert len(seen) == 1
    assert isinstance(seen[0][0], psycopg.Connection)
    assert seen[0][1] == live
    assert returned == live
    assert returned.status is OfferStatus.LIVE
    assert returned.paused_for == ""

    stored = env.book.get_offer(live.offer_id)
    assert stored == live
    assert env.list_events() == events_before
    env.assert_invariants()


def test_pg_pause_offer_only_if_false_on_withdrawn_and_suspended_raises_nothing(
    env: BookEnv,
) -> None:
    live_w = _place_live_offer(env.book, "off-w", "acme/m-w")
    withdrawn = env.book.withdraw_offer(live_w.offer_id)
    events_after_withdraw = env.list_events()

    seen_w: list[Offer] = []
    returned_w = env.book.pause_offer(
        withdrawn.offer_id,
        paused_for=OFFER_PAUSED_FOR_ERRORS,
        only_if=lambda _conn, offer: (seen_w.append(offer), False)[1],
    )
    assert seen_w == [withdrawn]
    assert returned_w == withdrawn
    assert env.list_events() == events_after_withdraw

    live_s = _place_live_offer(env.book, "off-s", "acme/m-s")
    suspended = env.book.suspend_offer(live_s.offer_id)
    events_after_suspend = env.list_events()

    seen_s: list[Offer] = []
    returned_s = env.book.pause_offer(
        suspended.offer_id,
        paused_for=OFFER_PAUSED_FOR_ERRORS,
        only_if=lambda _conn, offer: (seen_s.append(offer), False)[1],
    )
    assert seen_s == [suspended]
    assert returned_s == suspended
    assert env.list_events() == events_after_suspend
    env.assert_invariants()


def test_pg_pause_offer_only_if_true_pauses_offer(env: BookEnv) -> None:
    live = _place_live_offer(env.book, "off-yes", "acme/m-yes")
    seen: list[Offer] = []

    paused = env.book.pause_offer(
        live.offer_id,
        paused_for=OFFER_PAUSED_FOR_ERRORS,
        only_if=lambda _conn, offer: (seen.append(offer), True)[1],
    )

    assert seen == [live]
    assert paused.status is OfferStatus.PAUSED
    assert paused.paused_for == OFFER_PAUSED_FOR_ERRORS
    assert env.book.get_offer(live.offer_id) == paused
    events = env.list_events()
    assert events[-1] == (
        "offer_paused",
        "advanced",
        None,
        live.offer_id,
        None,
        None,
        {"paused_for": OFFER_PAUSED_FOR_ERRORS},
    )
    env.assert_invariants()


def test_pg_pause_offer_only_if_writes_commit_with_pause_and_rollback_when_callback_raises(
    env: BookEnv,
) -> None:
    def _insert_pause_marker(conn: psycopg.Connection[Any], offer_id: str) -> None:
        conn.execute(
            """
            INSERT INTO auction_overload_pauses (
                offer_id, resume_event_id, report_count, window_seconds,
                status_codes, last_status_code
            )
            VALUES (%s, 1, 3, 300, '503', 503)
            """,
            [offer_id],
        )

    def _pause_row_count(offer_id: str) -> int:
        with env.pool.connection() as conn, conn.transaction():
            row = conn.execute(
                "SELECT COUNT(*) FROM auction_overload_pauses WHERE offer_id = %s",
                [offer_id],
            ).fetchone()
            assert row is not None
            return int(row[0])

    # Callback inserts a row and returns True -> pause and inserted row both commit.
    live_ok = _place_live_offer(env.book, "off-commit", "acme/m-commit")

    def insert_and_allow(conn: psycopg.Connection[Any], offer: Offer) -> bool:
        _insert_pause_marker(conn, offer.offer_id)
        return True

    paused = env.book.pause_offer(
        live_ok.offer_id,
        paused_for=OFFER_PAUSED_FOR_ERRORS,
        only_if=insert_and_allow,
    )
    assert paused.status is OfferStatus.PAUSED
    assert paused.paused_for == OFFER_PAUSED_FOR_ERRORS
    assert _pause_row_count(live_ok.offer_id) == 1

    # Callback inserts a row and then raises -> transaction rolls back and exception propagates.
    live_boom = _place_live_offer(env.book, "off-rollback", "acme/m-rollback")
    events_before = env.list_events()

    def insert_and_raise(conn: psycopg.Connection[Any], offer: Offer) -> bool:
        _insert_pause_marker(conn, offer.offer_id)
        raise RuntimeError("abort pause callback")

    with pytest.raises(RuntimeError, match="abort pause callback"):
        env.book.pause_offer(
            live_boom.offer_id,
            paused_for=OFFER_PAUSED_FOR_ERRORS,
            only_if=insert_and_raise,
        )

    still_live = env.book.get_offer(live_boom.offer_id)
    assert still_live == live_boom
    assert env.list_events() == events_before
    assert _pause_row_count(live_boom.offer_id) == 0

    # Callback inserts a row and returns True on a withdrawn offer -> RuleError rolls back write.
    live_w = _place_live_offer(env.book, "off-w-rollback", "acme/m-w-rollback")
    env.book.withdraw_offer(live_w.offer_id)
    with pytest.raises(RuleError):
        env.book.pause_offer(
            live_w.offer_id,
            paused_for=OFFER_PAUSED_FOR_ERRORS,
            only_if=insert_and_allow,
        )
    assert _pause_row_count(live_w.offer_id) == 0
    env.assert_invariants()
