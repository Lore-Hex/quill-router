"""Book-level tests for ``AuctionBook.settle_grant(on_settled=...)`` and ``claim_grants(admit=...)``."""

from __future__ import annotations

import os
from collections.abc import Iterator
from typing import Any

import psycopg
import pytest

from tests.test_token_auction_book import BookEnv, _create_env, _destroy_env
from trusted_router.token_auction.book import (
    AuctionBook,
    ConflictError,
    Grant,
    OutboxKind,
    RuleError,
)
from trusted_router.token_auction.lifecycle import GrantStatus, OnDeadline


@pytest.fixture(scope="module")
def pg_dsn() -> str:
    dsn = os.environ.get("TR_CONFORMANCE_POSTGRES_DSN")
    if not dsn:
        pytest.skip("set TR_CONFORMANCE_POSTGRES_DSN to test AuctionBook hooks against PostgreSQL")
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


def _seed_claimed_grant(
    env: BookEnv,
    *,
    order_id: str = "ord-hook-1",
    offer_id: str = "off-hook-1",
    quantity: int = 1,
    hold_microdollars: int = 1_000_000,
    price: int = 50_000_000,
) -> Grant:
    book = env.book
    if book.get_grade("advanced") is None:
        book.add_grade("advanced")
    book.place_offer(
        offer_id=offer_id,
        grade="advanced",
        owner="acct-seller",
        provider="prov-1",
        model="m/hook",
        limit_price=price,
        max_concurrency=max(5, quantity),
    )
    book.resume_offer(offer_id)
    book.place_order(
        order_id=order_id,
        grade="advanced",
        owner="acct-buyer",
        batch_id=f"batch-{order_id}",
        limit_price=price,
        quantity=quantity,
        hold_microdollars=hold_microdollars,
        lifetime_seconds=3600,
        on_deadline=OnDeadline.SPOT,
    )
    book.record_hold_result(order_id, refused=False)
    res = book.run_round("advanced")
    assert len(res.grants) == 1
    claimed = book.claim_grants("gw-1", limit=1, lease_seconds=300, order_id=order_id)
    assert len(claimed) == 1
    return claimed[0]


def test_settle_grant_docstring_documents_on_settled_hook() -> None:
    doc = " ".join((AuctionBook.settle_grant.__doc__ or "").split())
    assert "on_settled" in doc
    assert "grant_settled" in doc
    assert "matching replay" in doc
    assert "rolls back" in doc


def test_pg_settle_grant_on_settled_runs_once_inside_tx_and_skips_refusals_and_replays(
    env: BookEnv,
) -> None:
    book = env.book
    grant = _seed_claimed_grant(env, quantity=1, hold_microdollars=1_000, price=50_000_000)

    calls: list[Grant] = []
    seen_inside_tx: dict[str, Any] = {}

    def _on_settled(conn: psycopg.Connection[Any], settled: Grant) -> None:
        calls.append(settled)
        # All settlement writes (grant, order, offer, outbox, grant_settled event) are visible on conn.
        g_row = conn.execute(
            "SELECT status, delivered_quantity, weighted_tokens, charged_microdollars "
            "FROM auction_grants WHERE grant_id = %s",
            [settled.grant_id],
        ).fetchone()
        o_row = conn.execute(
            "SELECT done_quantity, charged_microdollars FROM auction_orders WHERE order_id = %s",
            [settled.order_id],
        ).fetchone()
        f_row = conn.execute(
            "SELECT in_flight FROM auction_offers WHERE offer_id = %s",
            [settled.offer_id],
        ).fetchone()
        outbox_kinds = [
            row[0]
            for row in conn.execute(
                "SELECT kind FROM auction_ledger_outbox WHERE order_id = %s ORDER BY outbox_id ASC",
                [settled.order_id],
            ).fetchall()
        ]
        event_row = conn.execute(
            "SELECT 1 FROM auction_events WHERE grant_id = %s AND kind = 'grant_settled'",
            [settled.grant_id],
        ).fetchone()
        seen_inside_tx.update(
            {
                "grant": g_row,
                "order": o_row,
                "offer": f_row,
                "outbox_kinds": outbox_kinds,
                "has_event": event_row is not None,
            }
        )
        conn.execute(
            """
            INSERT INTO auction_grant_usage (
                grant_id, weighted_tokens, input_tokens, output_tokens, cached_tokens
            )
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (grant_id) DO NOTHING
            """,
            [settled.grant_id, settled.weighted_tokens, 40, 0, 0],
        )

    # Refused settlements (too many delivered, wrong gateway, charge > hold) never invoke on_settled.
    with pytest.raises(RuleError):
        book.settle_grant(
            grant.grant_id,
            "gw-1",
            delivered_quantity=2,
            input_tokens=0,
            output_tokens=10,
            fee_bps=550,
            on_settled=_on_settled,
        )
    with pytest.raises(ConflictError):
        book.settle_grant(
            grant.grant_id,
            "gw-other",
            delivered_quantity=1,
            input_tokens=40,
            output_tokens=0,
            fee_bps=550,
            on_settled=_on_settled,
        )
    with pytest.raises(RuleError):
        book.settle_grant(
            grant.grant_id,
            "gw-1",
            delivered_quantity=1,
            input_tokens=100_000,
            output_tokens=0,
            fee_bps=550,
            on_settled=_on_settled,
        )
    assert calls == []

    # Valid settlement invokes on_settled once after all writes and before commit.
    settled = book.settle_grant(
        grant.grant_id,
        "gw-1",
        delivered_quantity=1,
        input_tokens=40,
        output_tokens=0,
        cached_tokens=0,
        fee_bps=550,
        on_settled=_on_settled,
    )
    assert calls == [settled]
    assert seen_inside_tx == {
        "grant": ("settled", 1, 400, 20),
        "order": (1, 20),
        "offer": (0,),
        "outbox_kinds": ["hold", "charge", "release"],
        "has_event": True,
    }

    # Matching replay (including different raw counts with same weighted total 400) does NOT call on_settled.
    replayed = book.settle_grant(
        grant.grant_id,
        "gw-1",
        delivered_quantity=1,
        input_tokens=0,
        output_tokens=10,
        cached_tokens=0,
        fee_bps=550,
        on_settled=_on_settled,
    )
    assert replayed == settled
    assert len(calls) == 1

    # Mismatched replay raises ConflictError and does NOT call on_settled.
    with pytest.raises(ConflictError):
        book.settle_grant(
            grant.grant_id,
            "gw-1",
            delivered_quantity=1,
            input_tokens=50,
            output_tokens=0,
            fee_bps=550,
            on_settled=_on_settled,
        )
    assert len(calls) == 1

    # The row written by on_settled committed atomically with the settlement.
    with env.pool.connection() as conn, conn.transaction():
        usage_row = conn.execute(
            "SELECT input_tokens, output_tokens, cached_tokens FROM auction_grant_usage WHERE grant_id = %s",
            [grant.grant_id],
        ).fetchone()
    assert usage_row == (40, 0, 0)
    env.assert_invariants()


def test_pg_settle_grant_on_settled_exception_rolls_back_settlement(env: BookEnv) -> None:
    book = env.book
    grant = _seed_claimed_grant(
        env,
        order_id="ord-hook-rb",
        offer_id="off-hook-rb",
        quantity=1,
        hold_microdollars=1_000_000,
        price=50_000_000,
    )

    class _CallbackBoomError(RuntimeError):
        pass

    def _exploding(conn: psycopg.Connection[Any], settled: Grant) -> None:
        conn.execute(
            """
            INSERT INTO auction_grant_usage (
                grant_id, weighted_tokens, input_tokens, output_tokens, cached_tokens
            )
            VALUES (%s, %s, %s, %s, %s)
            """,
            [settled.grant_id, settled.weighted_tokens, 40, 0, 0],
        )
        raise _CallbackBoomError("hook failed before commit")

    with pytest.raises(_CallbackBoomError, match="hook failed before commit"):
        book.settle_grant(
            grant.grant_id,
            "gw-1",
            delivered_quantity=1,
            input_tokens=40,
            output_tokens=0,
            cached_tokens=0,
            fee_bps=550,
            on_settled=_exploding,
        )

    # Grant is still claimed; order, offer, outbox, events, and usage table are untouched.
    after_grant = book.get_grant(grant.grant_id)
    assert after_grant is not None
    assert after_grant.status is GrantStatus.CLAIMED
    assert after_grant.delivered_quantity == 0
    assert after_grant.weighted_tokens == 0
    assert after_grant.charged_microdollars == 0

    after_order = book.get_order("ord-hook-rb")
    assert after_order is not None
    assert after_order.state.granted == 1
    assert after_order.state.done == 0
    assert after_order.charged_microdollars == 0

    after_offer = book.get_offer("off-hook-rb")
    assert after_offer is not None
    assert after_offer.in_flight == 1

    outbox = book.list_order_outbox("ord-hook-rb")
    assert [row.kind for row in outbox] == [OutboxKind.HOLD]

    events = env.list_events(order_id="ord-hook-rb")
    assert all(ev[0] != "grant_settled" for ev in events)

    with env.pool.connection() as conn, conn.transaction():
        usage_row = conn.execute(
            "SELECT count(*) FROM auction_grant_usage WHERE grant_id = %s",
            [grant.grant_id],
        ).fetchone()
    assert usage_row == (0,)
    env.assert_invariants()


def _seed_offered_grants(
    env: BookEnv,
    *,
    order_id: str,
    count: int = 3,
) -> tuple[Grant, ...]:
    book = env.book
    if book.get_grade("advanced") is None:
        book.add_grade("advanced")
    for idx in range(count):
        offer_id = f"off-{order_id}-{idx}"
        book.place_offer(
            offer_id=offer_id,
            grade="advanced",
            owner="acct-seller",
            provider=f"prov-{order_id}-{idx}",
            model=f"m/{idx}",
            limit_price=40_000_000,
            max_concurrency=1,
        )
        book.resume_offer(offer_id)
    book.place_order(
        order_id=order_id,
        grade="advanced",
        owner="acct-buyer",
        batch_id=f"batch-{order_id}",
        limit_price=50_000_000,
        quantity=count,
        hold_microdollars=1_000_000,
        lifetime_seconds=3600,
        on_deadline=OnDeadline.SPOT,
    )
    book.record_hold_result(order_id, refused=False)
    res = book.run_round("advanced")
    assert len(res.grants) == count
    return res.grants


def test_claim_grants_docstring_documents_admit_hook() -> None:
    doc = " ".join((AuctionBook.claim_grants.__doc__ or "").split())
    assert "admit" in doc
    assert "smaller of that number" in doc
    assert "zero or less" in doc
    assert "nothing is claimed" in doc


def test_pg_claim_grants_admit_limits_below_and_above_limit(env: BookEnv) -> None:
    book = env.book
    _seed_offered_grants(env, order_id="ord-admit-cap", count=3)

    admit_calls = [0]

    def _admit_one(conn: psycopg.Connection[Any]) -> int:
        admit_calls[0] += 1
        # Runs inside the claim transaction before any grant is picked.
        offered = conn.execute(
            "SELECT count(*) FROM auction_grants WHERE order_id = %s AND status = 'offered'",
            ["ord-admit-cap"],
        ).fetchone()
        assert offered == (3,)
        return 1

    first = book.claim_grants("gw-1", limit=3, order_id="ord-admit-cap", admit=_admit_one)
    assert admit_calls[0] == 1
    assert len(first) == 1

    # When admit returns more than limit, limit still caps the claim.
    second = book.claim_grants("gw-1", limit=1, order_id="ord-admit-cap", admit=lambda _c: 5)
    assert len(second) == 1
    assert second[0].grant_id != first[0].grant_id

    grants = book.list_order_grants("ord-admit-cap")
    assert sum(1 for g in grants if g.status is GrantStatus.CLAIMED) == 2
    assert sum(1 for g in grants if g.status is GrantStatus.OFFERED) == 1
    env.assert_invariants()


def test_pg_claim_grants_admit_zero_or_negative_claims_nothing(env: BookEnv) -> None:
    book = env.book
    _seed_offered_grants(env, order_id="ord-admit-zero", count=2)

    assert book.claim_grants("gw-1", limit=2, order_id="ord-admit-zero", admit=lambda _c: 0) == ()
    assert book.claim_grants("gw-1", limit=2, order_id="ord-admit-zero", admit=lambda _c: -4) == ()

    grants = book.list_order_grants("ord-admit-zero")
    assert all(g.status is GrantStatus.OFFERED for g in grants)
    events = env.list_events(order_id="ord-admit-zero")
    assert all(ev[0] != "grant_claimed" for ev in events)
    env.assert_invariants()


def test_pg_claim_grants_admit_raising_claims_nothing_and_propagates(env: BookEnv) -> None:
    book = env.book
    _seed_offered_grants(env, order_id="ord-admit-raise", count=2)

    class _RefusedAdmitError(RuntimeError):
        pass

    def _refuse(_conn: psycopg.Connection[Any]) -> int:
        raise _RefusedAdmitError("another holder owns this order")

    with pytest.raises(_RefusedAdmitError, match="another holder owns this order"):
        book.claim_grants("gw-1", limit=2, order_id="ord-admit-raise", admit=_refuse)

    grants = book.list_order_grants("ord-admit-raise")
    assert all(g.status is GrantStatus.OFFERED for g in grants)
    events = env.list_events(order_id="ord-admit-raise")
    assert all(ev[0] != "grant_claimed" for ev in events)
    env.assert_invariants()


def test_pg_claim_grants_admit_non_whole_raises_rule_error(env: BookEnv) -> None:
    book = env.book
    _seed_offered_grants(env, order_id="ord-admit-bad", count=1)

    for bad_return in (True, 1.5, "1", None):
        with pytest.raises(RuleError, match="whole number"):
            book.claim_grants(
                "gw-1",
                limit=1,
                order_id="ord-admit-bad",
                admit=lambda _c, value=bad_return: value,  # type: ignore[misc,return-value]
            )
    grants = book.list_order_grants("ord-admit-bad")
    assert all(g.status is GrantStatus.OFFERED for g in grants)
    env.assert_invariants()
