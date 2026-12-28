"""Tests for GatewayDesk pure money sizing and PostgreSQL operations."""

from __future__ import annotations

import logging
import os
import random
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from typing import Any

import psycopg
import psycopg_pool
import pytest
from psycopg import sql

import trusted_router.token_auction.service as service_mod
from tests.patience import HANG
from trusted_router.config import Settings
from trusted_router.storage import InMemoryStore
from trusted_router.token_auction import pricing
from trusted_router.token_auction.book import (
    BookStopped,
    ConflictError,
    Grant,
    NotFoundError,
    Offer,
    Order,
    OutboxKind,
    RuleError,
)
from trusted_router.token_auction.fence import FenceOutcome, FenceReport
from trusted_router.token_auction.gateway_desk import (
    INSTANT_NEEDS_SPOT_MESSAGE,
    GatewayDesk,
    IndexUnavailable,
    OrderNotFound,
    OrderOutcomeUnknown,
    ceiling_price,
    desk_for,
    order_hold,
)
from trusted_router.token_auction.lifecycle import (
    GrantStatus,
    OfferStatus,
    OnDeadline,
    OrderState,
    OrderStatus,
)
from trusted_router.token_auction.service import (
    AuctionService,
    AuctionUnavailable,
    build_auction_service,
    reset_auction_service_for_tests,
)
from trusted_router.token_auction.usage import GrantUsageLog, TokenSplit, grant_generation_id
from trusted_router.typed_balance import live_credit_summary

# Pool's money path with made-up sellers: see pool_sells_any_model in tests/conftest.py.
pytestmark = pytest.mark.usefixtures("pool_sells_any_model")


@pytest.fixture(autouse=True)
def _plain_holds(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests follow the book's money with made-up API key ids, which a
    key hold would refuse as unknown keys. They run with key holds off
    (TR_AUCTION_KEY_BUDGETS=false, the setting's way back). Key holds are
    covered in tests/test_pool_key_budget_worker.py,
    tests/conformance/test_pool_key_budgets.py and the routes tests."""
    monkeypatch.setenv("TR_AUCTION_KEY_BUDGETS", "false")


@pytest.fixture(autouse=True)
def _reset_auction_singleton() -> Iterator[None]:
    reset_auction_service_for_tests()
    try:
        yield
    finally:
        reset_auction_service_for_tests()


@pytest.fixture(scope="module")
def pg_dsn() -> str:
    dsn = os.environ.get("TR_CONFORMANCE_POSTGRES_DSN")
    if not dsn:
        pytest.skip("set TR_CONFORMANCE_POSTGRES_DSN to test GatewayDesk against PostgreSQL")
    return dsn


@pytest.fixture(scope="module")
def admin_conn(pg_dsn: str) -> Iterator[psycopg.Connection[Any]]:
    with psycopg.connect(pg_dsn, autocommit=True) as conn:
        yield conn


@pytest.fixture()
def scratch_schema(admin_conn: psycopg.Connection[Any]) -> Iterator[str]:
    schema = f"auction_desk_test_{uuid.uuid4().hex}"
    try:
        yield schema
    finally:
        admin_conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))


# --- Independent exact arithmetic reference helpers --------------------------


def _ref_ceiling_price(index_level: int, limit_bps: int) -> int:
    # Mix: 80 cached (x1) + 17 input (x10) + 3 output (x40) = 370 per 100 tokens.
    exact = Fraction(index_level * limit_bps * 100, 370 * 10_000)
    return max(1, exact.numerator // exact.denominator)


def _ref_order_hold(ceiling: int, requests: list[tuple[int, int]]) -> int:
    total = 0
    for inp, out in requests:
        weighted = inp * 10 + out * 40
        exact = Fraction(weighted * ceiling, 1_000_000_000)
        total += -(-exact.numerator // exact.denominator)
    return total


# --- Pure unit tests (no database) -------------------------------------------


def test_ceiling_price_matches_independent_arithmetic_over_generated_cases() -> None:
    rng = random.Random(20261207)  # noqa: S311
    samples = [
        (1, 1),
        (1, 10_000),
        (133_000_000, 10_000),
        (133_000_000, 4_000),
        (981_500_000, 12_000),
        (pricing.MAX_INDEX_LEVEL, 37_000),  # resolves exactly to MAX_PRICE
    ]
    for _ in range(150):
        idx = rng.randint(1, pricing.MAX_INDEX_LEVEL)
        # Pick limit_bps that keeps the resolved ceiling <= MAX_PRICE.
        max_bps = min(pricing.MAX_PERCENT_BPS, (pricing.MAX_PRICE * 37_000) // idx)
        if max_bps < 1:
            continue
        bps = rng.randint(1, max_bps)
        samples.append((idx, bps))

    for index_level, limit_bps in samples:
        expected = _ref_ceiling_price(index_level, limit_bps)
        assert expected <= pricing.MAX_PRICE
        got = ceiling_price(index_level, limit_bps)
        assert type(got) is int
        assert got == expected


def test_ceiling_price_bounds_and_errors() -> None:
    # Invalid or out-of-range index level -> IndexUnavailable (never buyer's fault).
    for bad_index in (
        None,
        0,
        -1,
        pricing.MAX_INDEX_LEVEL + 1,
        True,
        False,
        133_000_000.0,
        "133000000",
    ):
        with pytest.raises(IndexUnavailable):
            ceiling_price(bad_index, 10_000)

    # Invalid limit_bps -> RuleError.
    for bad_bps in (0, -100, pricing.MAX_PERCENT_BPS + 1, True, 10_000.0):
        with pytest.raises(RuleError):
            ceiling_price(133_000_000, bad_bps)  # type: ignore[arg-type]

    # Valid index and valid peg that resolves above MAX_PRICE -> RuleError.
    # At MAX_INDEX_LEVEL (10**12), 37_000 bps gives 10**12 == MAX_PRICE; 37_001 exceeds it.
    assert ceiling_price(pricing.MAX_INDEX_LEVEL, 37_000) == pricing.MAX_PRICE
    with pytest.raises(RuleError):
        ceiling_price(pricing.MAX_INDEX_LEVEL, 37_001)
    with pytest.raises(RuleError):
        ceiling_price(pricing.MAX_INDEX_LEVEL, pricing.MAX_PERCENT_BPS)


def test_order_hold_matches_independent_arithmetic_over_generated_cases() -> None:
    rng = random.Random(20261208)  # noqa: S311
    for _ in range(120):
        ceiling = rng.randint(1, 500_000_000)
        count = rng.randint(1, 25)
        reqs = [(rng.randint(0, 50_000), rng.randint(0, 10_000)) for _ in range(count)]
        expected = _ref_order_hold(ceiling, reqs)
        got = order_hold(ceiling, reqs)
        assert type(got) is int
        assert got == expected

    # Single zero-token request has hold 0.
    assert order_hold(100_000_000, [(0, 0)]) == 0


def test_order_hold_bounds_and_errors() -> None:
    # Empty request list -> RuleError.
    with pytest.raises(RuleError):
        order_hold(100_000_000, [])

    # Bad ceiling -> RuleError.
    for bad_ceiling in (0, -1, pricing.MAX_PRICE + 1):
        with pytest.raises(RuleError):
            order_hold(bad_ceiling, [(100, 10)])

    # Negative token counts -> RuleError.
    with pytest.raises(RuleError):
        order_hold(100_000_000, [(-1, 10)])
    with pytest.raises(RuleError):
        order_hold(100_000_000, [(10, -1)])

    # Hold above MAX_HOLD_MICRODOLLARS -> RuleError.
    # 10**14 weighted tokens (2.5 * 10**12 output tokens) at MAX_PRICE (10**12) costs 10**17 > 10**15.
    with pytest.raises(RuleError):
        order_hold(pricing.MAX_PRICE, [(0, 25_000_000_000_000)])

    # Total weighted tokens above MAX_WEIGHTED_TOKENS -> RuleError.
    with pytest.raises(RuleError):
        order_hold(1, [(10**14 + 1, 0)])


def test_desk_for_requires_apply_and_open_service_with_pool() -> None:
    class _OpenFence:
        def check(self) -> FenceReport:
            return FenceReport(outcome=FenceOutcome.OPEN)

        def require_verified(self) -> None:
            return None

        def paused(self) -> bool:
            return False

    class _DrainOnlyWorker:
        def drain(self, *, limit: int = 100, after_outbox_id: int = 0) -> Any:
            _ = (limit, after_outbox_id)
            return None

    svc_no_apply = AuctionService(
        book=None,  # type: ignore[arg-type]
        worker=_DrainOnlyWorker(),
        fence=_OpenFence(),
        fee_bps=550,
        grades=("advanced",),
    )
    with pytest.raises(AuctionUnavailable):
        desk_for(svc_no_apply)

    class _ApplyWorker:
        def drain(self, *, limit: int = 100, after_outbox_id: int = 0) -> Any:
            _ = (limit, after_outbox_id)
            return None

        def apply(self, order_id: str) -> object:
            return order_id

    svc_no_pool = AuctionService(
        book=None,  # type: ignore[arg-type]
        worker=_ApplyWorker(),
        fence=_OpenFence(),
        fee_bps=550,
        grades=("advanced",),
        book_pool=None,
    )
    with pytest.raises(AuctionUnavailable):
        desk_for(svc_no_pool)

    svc_no_pool.close()
    with pytest.raises(AuctionUnavailable):
        desk_for(svc_no_pool)

    # A service with an unopened pool reaches service.open() and returns a wired GatewayDesk.
    class _FakeLazyPool:
        def __init__(self) -> None:
            self.closed = True
            self.open_calls = 0

        def open(self) -> None:
            self.open_calls += 1
            self.closed = False

        def close(self) -> None:
            self.closed = True

    lazy_pool = _FakeLazyPool()
    fake_book = object()
    svc_unopened = AuctionService(
        book=fake_book,  # type: ignore[arg-type]
        worker=_ApplyWorker(),
        fence=_OpenFence(),
        fee_bps=550,
        grades=("advanced",),
        book_pool=lazy_pool,  # type: ignore[arg-type]
    )
    try:
        desk = desk_for(svc_unopened)
        assert lazy_pool.open_calls == 1
        assert lazy_pool.closed is False
        assert isinstance(desk, GatewayDesk)
        assert desk.fee_bps == 550
        assert desk.grades == ("advanced",)
        assert desk._rounds_paused == svc_unopened.fence.paused
        assert desk._require_verified == svc_unopened.fence.require_verified
        # Second call is idempotent on an already-open pool.
        desk_for(svc_unopened)
        assert lazy_pool.open_calls == 1
    finally:
        svc_unopened.close()


def test_renew_grant_conflict_branches_with_fake_book() -> None:
    now = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)

    def _mk_grant(
        status: GrantStatus,
        claimed_by: str | None = None,
        lease_seconds: int = 300,
    ) -> Grant:
        return Grant(
            grant_id="grant-rn",
            clear_id=1,
            grade="advanced",
            order_id="ord-rn",
            buyer="ws-b",
            offer_id="off-rn",
            seller="ws-s",
            quantity=1,
            price=40_000_000,
            status=status,
            claimed_by=claimed_by,
            lease_expires_at=(
                now + timedelta(seconds=lease_seconds) if status is GrantStatus.CLAIMED else None
            ),
            delivered_quantity=0,
            weighted_tokens=0,
            charged_microdollars=0,
            created_at=now,
            updated_at=now,
        )

    class _FakeRenewBook:
        def __init__(self, responses: list[Grant | Exception], reread: Grant | None) -> None:
            self._responses = list(responses)
            self._reread = reread
            self.renew_calls = 0

        def renew_lease(self, grant_id: str, gateway_id: str, *, lease_seconds: int = 300) -> Grant:
            _ = (grant_id, gateway_id, lease_seconds)
            self.renew_calls += 1
            item = self._responses.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        def get_grant(self, grant_id: str) -> Grant | None:
            _ = grant_id
            return self._reread

    def _desk(book: _FakeRenewBook) -> GatewayDesk:
        return GatewayDesk(
            book=book,  # type: ignore[arg-type]
            pool=None,  # type: ignore[arg-type]
            apply_ledger=lambda _oid: None,
            index_level=lambda _g: 500_000_000,
            grades=("advanced",),
            fee_bps=550,
        )

    # Branch 1: re-read sees claimed by ANOTHER gateway -> re-raises ConflictError (409).
    other_book = _FakeRenewBook(
        [ConflictError("leased to another gateway")],
        reread=_mk_grant(GrantStatus.CLAIMED, claimed_by="pool:other"),
    )
    with pytest.raises(ConflictError, match="leased to another gateway"):
        _desk(other_book).renew_grant(grant_id="grant-rn", gateway_id="pool:self", lease_seconds=60)
    assert other_book.renew_calls == 1

    # Branch 2: re-read sees claimed by the CALLER itself -> retries renew_lease once and returns it.
    renewed_grant = _mk_grant(GrantStatus.CLAIMED, claimed_by="pool:self", lease_seconds=600)
    self_book = _FakeRenewBook(
        [ConflictError("transient race"), renewed_grant],
        reread=_mk_grant(GrantStatus.CLAIMED, claimed_by="pool:self", lease_seconds=60),
    )
    got = _desk(self_book).renew_grant(grant_id="grant-rn", gateway_id="pool:self", lease_seconds=600)
    assert got == renewed_grant
    assert self_book.renew_calls == 2

    # Branch 3: re-read sees any non-claimed status (offered, settled, lapsed) -> RuleError (422).
    for non_claimed in (GrantStatus.OFFERED, GrantStatus.SETTLED, GrantStatus.LAPSED):
        nc_book = _FakeRenewBook(
            [ConflictError(f"cannot renew while {non_claimed.value}")],
            reread=_mk_grant(non_claimed, claimed_by=None),
        )
        with pytest.raises(RuleError, match=non_claimed.value):
            _desk(nc_book).renew_grant(grant_id="grant-rn", gateway_id="pool:self", lease_seconds=60)
        assert nc_book.renew_calls == 1

    # Branch 4: re-read returns None -> RuleError (422).
    missing_book = _FakeRenewBook([ConflictError("gone")], reread=None)
    with pytest.raises(RuleError, match="not claimed"):
        _desk(missing_book).renew_grant(grant_id="grant-rn", gateway_id="pool:self", lease_seconds=60)
    assert missing_book.renew_calls == 1


def test_renew_grant_second_attempt_conflict_classification_with_fake_book() -> None:
    now = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)

    def _mk_grant(
        status: GrantStatus,
        claimed_by: str | None = None,
    ) -> Grant:
        return Grant(
            grant_id="grant-rn2",
            clear_id=1,
            grade="advanced",
            order_id="ord-rn2",
            buyer="ws-b",
            offer_id="off-rn2",
            seller="ws-s",
            quantity=1,
            price=40_000_000,
            status=status,
            claimed_by=claimed_by,
            lease_expires_at=(now + timedelta(seconds=300) if status is GrantStatus.CLAIMED else None),
            delivered_quantity=0,
            weighted_tokens=0,
            charged_microdollars=0,
            created_at=now,
            updated_at=now,
        )

    class _SequenceRenewBook:
        def __init__(
            self,
            renew_responses: list[Grant | Exception],
            rereads: list[Grant | None],
        ) -> None:
            self._renew_responses = list(renew_responses)
            self._rereads = list(rereads)
            self.renew_calls = 0
            self.get_calls = 0

        def renew_lease(self, grant_id: str, gateway_id: str, *, lease_seconds: int = 300) -> Grant:
            _ = (grant_id, gateway_id, lease_seconds)
            self.renew_calls += 1
            item = self._renew_responses.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        def get_grant(self, grant_id: str) -> Grant | None:
            _ = grant_id
            self.get_calls += 1
            return self._rereads.pop(0)

    def _desk(book: _SequenceRenewBook) -> GatewayDesk:
        return GatewayDesk(
            book=book,  # type: ignore[arg-type]
            pool=None,  # type: ignore[arg-type]
            apply_ledger=lambda _oid: None,
            index_level=lambda _g: 500_000_000,
            grades=("advanced",),
            fee_bps=550,
        )

    # (a) conflict, claimed by caller, conflict again, then settled -> RuleError.
    settled_book = _SequenceRenewBook(
        [ConflictError("first conflict"), ConflictError("second conflict")],
        rereads=[
            _mk_grant(GrantStatus.CLAIMED, claimed_by="pool:self"),
            _mk_grant(GrantStatus.SETTLED, claimed_by="pool:self"),
        ],
    )
    with pytest.raises(RuleError, match=r"is not claimed \(status is settled\)"):
        _desk(settled_book).renew_grant(grant_id="grant-rn2", gateway_id="pool:self", lease_seconds=60)
    assert settled_book.renew_calls == 2
    assert settled_book.get_calls == 2

    # (b) conflict, claimed by caller, conflict again, then claimed by another gateway -> ConflictError.
    other_book = _SequenceRenewBook(
        [ConflictError("first conflict"), ConflictError("second: leased to another gateway")],
        rereads=[
            _mk_grant(GrantStatus.CLAIMED, claimed_by="pool:self"),
            _mk_grant(GrantStatus.CLAIMED, claimed_by="pool:other"),
        ],
    )
    with pytest.raises(ConflictError, match="second: leased to another gateway"):
        _desk(other_book).renew_grant(grant_id="grant-rn2", gateway_id="pool:self", lease_seconds=60)
    assert other_book.renew_calls == 2
    assert other_book.get_calls == 2

    # (c) conflict, claimed by caller, conflict again, then still claimed by caller -> second ConflictError, no 3rd try.
    still_self_book = _SequenceRenewBook(
        [ConflictError("first conflict"), ConflictError("second: still conflicting")],
        rereads=[
            _mk_grant(GrantStatus.CLAIMED, claimed_by="pool:self"),
            _mk_grant(GrantStatus.CLAIMED, claimed_by="pool:self"),
        ],
    )
    with pytest.raises(ConflictError, match="second: still conflicting"):
        _desk(still_self_book).renew_grant(
            grant_id="grant-rn2", gateway_id="pool:self", lease_seconds=60
        )
    assert still_self_book.renew_calls == 2
    assert still_self_book.get_calls == 2


def test_register_order_hides_other_workspace_order_on_read_and_race_and_overflow_replay_is_conflict() -> None:
    now = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    high_ceiling = ceiling_price(10_000_000_000, 10_000)
    a_order = Order(
        order_id="ord-a",
        grade="advanced",
        owner="ws-a",
        batch_id="batch-a",
        api_key_hash="key-a",
        state=OrderState(status=OrderStatus.NEW, quantity=1, open=1, granted=0, done=0),
        limit_price=high_ceiling,
        limit_bps=10_000,
        deadline=now + timedelta(hours=1),
        on_deadline=OnDeadline.SPOT,
        hold_microdollars=order_hold(high_ceiling, [(1_000, 100)]),
        charged_microdollars=0,
        sequence=1,
        created_at=now,
        updated_at=now,
    )
    overflow_requests = [(0, 20_000_000_000_000)]
    # Confirm this request list overflows hold at A's ceiling.
    with pytest.raises(RuleError):
        order_hold(high_ceiling, overflow_requests)

    # First read finds A's order: B gets identical NotFoundError regardless of body,
    # and place_order is never called.
    class _ExistingOrderBook:
        def __init__(self) -> None:
            self.place_calls = 0

        def get_order(self, order_id: str) -> Order | None:
            return a_order if order_id == "ord-a" else None

        def place_order(self, **_kwargs: Any) -> Order:
            self.place_calls += 1
            raise AssertionError("place_order must not be called")

    book_first = _ExistingOrderBook()
    desk_first = GatewayDesk(
        book=book_first,  # type: ignore[arg-type]
        pool=None,  # type: ignore[arg-type]
        apply_ledger=lambda _oid: None,
        index_level=lambda _g: 10_000_000_000,
        grades=("advanced",),
        fee_bps=550,
    )
    for reqs, batch in (
        ([(1_000, 100)], "batch-a"),
        ([(2_000, 200)], "batch-b-diff"),
        (overflow_requests, "batch-b-over"),
    ):
        with pytest.raises(NotFoundError) as exc:
            desk_first.register_order(
                order_id="ord-a",
                batch_id=batch,
                owner="ws-b",
                api_key_hash="key-b",
                grade="advanced",
                limit_bps=10_000,
                lifetime_seconds=3600,
                on_deadline=OnDeadline.SPOT,
                requests=reqs,
            )
        assert str(exc.value) == "order 'ord-a' does not exist"
    assert book_first.place_calls == 0

    # A's own replay with an overflowing request list raises ConflictError, not RuleError.
    with pytest.raises(ConflictError) as own_overflow:
        desk_first.register_order(
            order_id="ord-a",
            batch_id="batch-a",
            owner="ws-a",
            api_key_hash="key-a",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
            requests=overflow_requests,
        )
    assert str(own_overflow.value) == "order 'ord-a' already exists with different parameters"
    assert book_first.place_calls == 0

    # Race path: first get_order sees None, place_order raises ConflictError, re-read sees A's order.
    class _RacedOrderBook:
        def __init__(self) -> None:
            self.reads = 0

        def get_order(self, order_id: str) -> Order | None:
            self.reads += 1
            if self.reads == 1:
                return None
            return a_order if order_id == "ord-a" else None

        def place_order(self, **_kwargs: Any) -> Order:
            raise ConflictError("order 'ord-a' already exists with different parameters")

    desk_raced = GatewayDesk(
        book=_RacedOrderBook(),  # type: ignore[arg-type]
        pool=None,  # type: ignore[arg-type]
        apply_ledger=lambda _oid: None,
        index_level=lambda _g: 10_000_000_000,
        grades=("advanced",),
        fee_bps=550,
    )
    with pytest.raises(NotFoundError) as raced_exc:
        desk_raced.register_order(
            order_id="ord-a",
            batch_id="batch-b-race",
            owner="ws-b",
            api_key_hash="key-b",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
            requests=[(1_000, 100)],
        )
    assert str(raced_exc.value) == "order 'ord-a' does not exist"


def test_register_order_records_registration_before_hold_apply_and_uses_returning_row() -> None:
    events: list[str] = []
    registered: set[str] = set()
    now = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    stored: dict[str, Order] = {}

    class _FakeCursor:
        def __init__(self, row: tuple[str] | None) -> None:
            self._row = row

        def fetchone(self) -> tuple[str] | None:
            return self._row

    class _FakeConn:
        @contextmanager
        def transaction(self) -> Iterator[None]:
            yield

        def execute(self, sql_text: str, params: list[Any]) -> _FakeCursor:
            assert "auction_order_registrations" in sql_text
            oid = str(params[0])
            events.append(f"register_row:{oid}")
            if oid in registered:
                return _FakeCursor(None)
            registered.add(oid)
            return _FakeCursor((oid,))

    class _FakePool:
        @contextmanager
        def connection(self) -> Iterator[_FakeConn]:
            yield _FakeConn()

    class _Book:
        def get_order(self, order_id: str) -> Order | None:
            return stored.get(order_id)

        def place_order(self, **kwargs: Any) -> Order:
            oid = kwargs["order_id"]
            if oid in stored:
                return stored[oid]
            order = Order(
                order_id=oid,
                grade=kwargs["grade"],
                owner=kwargs["owner"],
                batch_id=kwargs["batch_id"],
                api_key_hash=kwargs["api_key_hash"],
                state=OrderState(OrderStatus.PENDING_NEW, kwargs["quantity"], kwargs["quantity"], 0, 0),
                limit_price=kwargs["limit_price"],
                limit_bps=kwargs["limit_bps"],
                deadline=now + timedelta(seconds=kwargs["lifetime_seconds"]),
                on_deadline=kwargs["on_deadline"],
                hold_microdollars=kwargs["hold_microdollars"],
                charged_microdollars=0,
                sequence=1,
                created_at=now,
                updated_at=now,
            )
            stored[oid] = order
            return order

    def _apply_ledger(order_id: str) -> None:
        events.append(f"apply_ledger:{order_id}")

    desk = GatewayDesk(
        book=_Book(),  # type: ignore[arg-type]
        pool=_FakePool(),  # type: ignore[arg-type]
        apply_ledger=_apply_ledger,
        index_level=lambda _g: 500_000_000,
        grades=("advanced",),
        fee_bps=550,
    )
    first = desk.register_order(
        order_id="ord-unit-reg",
        batch_id="batch-unit-reg",
        owner="ws-u",
        api_key_hash="k-u",
        grade="advanced",
        limit_bps=10_000,
        lifetime_seconds=3600,
        on_deadline=OnDeadline.SPOT,
        requests=[(1_000, 100)],
    )
    assert first.created is True
    assert events == ["register_row:ord-unit-reg", "apply_ledger:ord-unit-reg"]

    second = desk.register_order(
        order_id="ord-unit-reg",
        batch_id="batch-unit-reg",
        owner="ws-u",
        api_key_hash="k-u",
        grade="advanced",
        limit_bps=10_000,
        lifetime_seconds=3600,
        on_deadline=OnDeadline.SPOT,
        requests=[(1_000, 100)],
    )
    assert second.created is False
    assert events == [
        "register_row:ord-unit-reg",
        "apply_ledger:ord-unit-reg",
        "register_row:ord-unit-reg",
        "apply_ledger:ord-unit-reg",
    ]


def test_register_order_refresh_failure_leaves_pending_new_then_replay_returns_new(
    caplog: pytest.LogCaptureFixture,
) -> None:
    registered: set[str] = set()
    now = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    stored: dict[str, Order] = {}
    marker = "refresh-marker-secret-host-10.0.0.99"

    class _FakeCursor:
        def __init__(self, row: tuple[str] | None) -> None:
            self._row = row

        def fetchone(self) -> tuple[str] | None:
            return self._row

    class _FakeConn:
        @contextmanager
        def transaction(self) -> Iterator[None]:
            yield

        def execute(self, sql_text: str, params: list[Any]) -> _FakeCursor:
            assert "auction_order_registrations" in sql_text
            oid = str(params[0])
            if oid in registered:
                return _FakeCursor(None)
            registered.add(oid)
            return _FakeCursor((oid,))

    class _FakePool:
        @contextmanager
        def connection(self) -> Iterator[_FakeConn]:
            yield _FakeConn()

    class _Book:
        def __init__(self) -> None:
            self.armed = False
            self.refresh_errors = 0

        def get_order(self, order_id: str) -> Order | None:
            if self.armed:
                self.refresh_errors += 1
                raise psycopg.OperationalError(marker)
            return stored.get(order_id)

        def place_order(self, **kwargs: Any) -> Order:
            oid = kwargs["order_id"]
            if oid in stored:
                return stored[oid]
            order = Order(
                order_id=oid,
                grade=kwargs["grade"],
                owner=kwargs["owner"],
                batch_id=kwargs["batch_id"],
                api_key_hash=kwargs["api_key_hash"],
                state=OrderState(
                    OrderStatus.PENDING_NEW, kwargs["quantity"], kwargs["quantity"], 0, 0
                ),
                limit_price=kwargs["limit_price"],
                limit_bps=kwargs["limit_bps"],
                deadline=now + timedelta(seconds=kwargs["lifetime_seconds"]),
                on_deadline=kwargs["on_deadline"],
                hold_microdollars=kwargs["hold_microdollars"],
                charged_microdollars=0,
                sequence=1,
                created_at=now,
                updated_at=now,
            )
            stored[oid] = order
            return order

    book = _Book()
    apply_calls: list[str] = []

    def _apply_then_arm(order_id: str) -> None:
        apply_calls.append(order_id)
        existing = stored[order_id]
        stored[order_id] = Order(
            order_id=existing.order_id,
            grade=existing.grade,
            owner=existing.owner,
            batch_id=existing.batch_id,
            api_key_hash=existing.api_key_hash,
            state=OrderState(
                OrderStatus.NEW, existing.state.quantity, existing.state.open, 0, 0
            ),
            limit_price=existing.limit_price,
            limit_bps=existing.limit_bps,
            deadline=existing.deadline,
            on_deadline=existing.on_deadline,
            hold_microdollars=existing.hold_microdollars,
            charged_microdollars=existing.charged_microdollars,
            sequence=existing.sequence,
            created_at=existing.created_at,
            updated_at=existing.updated_at,
        )
        book.armed = True

    desk = GatewayDesk(
        book=book,  # type: ignore[arg-type]
        pool=_FakePool(),  # type: ignore[arg-type]
        apply_ledger=_apply_then_arm,
        index_level=lambda _g: 500_000_000,
        grades=("advanced",),
        fee_bps=550,
    )
    reqs = [(10_000, 2_000)]

    with caplog.at_level(logging.DEBUG):
        first = desk.register_order(
            order_id="ord-unit-refresh",
            batch_id="batch-unit-refresh",
            owner="ws-u",
            api_key_hash="k-u",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
            requests=reqs,
        )

    assert first.created is True
    assert first.order.state.status is OrderStatus.PENDING_NEW
    assert book.refresh_errors == 1
    assert apply_calls == ["ord-unit-refresh"]

    refresh_records = [
        r for r in caplog.records if "auction_desk.refresh_failed" in r.getMessage()
    ]
    assert len(refresh_records) == 1
    assert refresh_records[0].levelno == logging.ERROR
    assert refresh_records[0].exc_info is None
    assert (
        refresh_records[0].getMessage()
        == "auction_desk.refresh_failed order_id=ord-unit-refresh error_type=OperationalError"
    )
    formatter = logging.Formatter()
    for record in caplog.records:
        assert marker not in formatter.format(record)

    book.armed = False
    replay = desk.register_order(
        order_id="ord-unit-refresh",
        batch_id="batch-unit-refresh",
        owner="ws-u",
        api_key_hash="k-u",
        grade="advanced",
        limit_bps=10_000,
        lifetime_seconds=3600,
        on_deadline=OnDeadline.SPOT,
        requests=reqs,
    )
    assert replay.created is False
    assert replay.order.state.status is OrderStatus.NEW
    assert apply_calls == ["ord-unit-refresh"]


@pytest.mark.parametrize(
    ("step", "exc_cls"),
    [
        ("place", psycopg.OperationalError),
        ("place", RuntimeError),
        ("raced_read", psycopg.OperationalError),
        ("raced_read", psycopg_pool.PoolTimeout),
        ("raced_read", RuntimeError),
        ("replay", psycopg_pool.PoolTimeout),
        ("replay", psycopg_pool.PoolClosed),
        ("replay", psycopg_pool.TooManyRequests),
        ("replay", psycopg.OperationalError),
        ("replay", RuntimeError),
        ("registration", psycopg.OperationalError),
        ("registration", psycopg_pool.PoolTimeout),
        ("registration", RuntimeError),
    ],
)
def test_register_order_outcome_unknown_steps_message_cause_and_logging(
    step: str,
    exc_cls: type[Exception],
    caplog: pytest.LogCaptureFixture,
) -> None:
    now = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    order_id = f"ord-unk-{step}-{exc_cls.__name__}"
    marker = f"secret-cause-detail-{step}-{exc_cls.__name__}"
    ceiling = ceiling_price(500_000_000, 10_000)
    reqs = [(10_000, 1_000)]
    hold = order_hold(ceiling, reqs)
    placed_order = Order(
        order_id=order_id,
        grade="advanced",
        owner="ws-u",
        batch_id=f"batch-{order_id}",
        api_key_hash="k-u",
        state=OrderState(OrderStatus.PENDING_NEW, 1, 1, 0, 0),
        limit_price=ceiling,
        limit_bps=10_000,
        deadline=now + timedelta(hours=1),
        on_deadline=OnDeadline.SPOT,
        hold_microdollars=hold,
        charged_microdollars=0,
        sequence=1,
        created_at=now,
        updated_at=now,
    )

    class _StepBook:
        def __init__(self) -> None:
            self.reads = 0

        def get_order(self, oid: str) -> Order | None:
            assert oid == order_id
            self.reads += 1
            if step == "replay":
                return placed_order
            if step == "raced_read" and self.reads == 2:
                raise exc_cls(marker)
            return None

        def place_order(self, **_kwargs: Any) -> Order:
            if step == "place":
                raise exc_cls(marker)
            if step == "raced_read":
                raise ConflictError("raced placement")
            if step == "replay":
                raise exc_cls(marker)
            return placed_order

    class _FailingPool:
        @contextmanager
        def connection(self) -> Iterator[Any]:
            raise exc_cls(marker)
            yield  # pragma: no cover

    desk = GatewayDesk(
        book=_StepBook(),  # type: ignore[arg-type]
        pool=_FailingPool(),  # type: ignore[arg-type]
        apply_ledger=lambda _oid: None,
        index_level=lambda _g: 500_000_000,
        grades=("advanced",),
        fee_bps=550,
    )

    with caplog.at_level(logging.DEBUG), pytest.raises(OrderOutcomeUnknown) as exc_info:
        desk.register_order(
            order_id=order_id,
            batch_id=f"batch-{order_id}",
            owner="ws-u",
            api_key_hash="k-u",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
            requests=reqs,
        )

    caught = exc_info.value
    assert caught.__cause__ is None
    assert caught.__suppress_context__ is True
    assert order_id in str(caught)
    assert marker not in str(caught)
    assert marker not in repr(caught)
    assert all(marker not in str(arg) for arg in caught.args)

    unknown_records = [
        r for r in caplog.records if "auction_desk.register_outcome_unknown" in r.getMessage()
    ]
    assert len(unknown_records) == 1
    assert unknown_records[0].levelno == logging.ERROR
    assert unknown_records[0].exc_info is None
    assert unknown_records[0].getMessage() == (
        f"auction_desk.register_outcome_unknown order_id={order_id} "
        f"step={step} error_type={exc_cls.__name__}"
    )
    formatter = logging.Formatter()
    for record in caplog.records:
        assert marker not in formatter.format(record)


def test_register_order_pre_placement_pool_and_book_refusals_pass_through(
    caplog: pytest.LogCaptureFixture,
) -> None:
    now = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    ceiling = ceiling_price(500_000_000, 10_000)
    reqs = [(10_000, 1_000)]
    hold = order_hold(ceiling, reqs)
    existing_order = Order(
        order_id="ord-pt",
        grade="advanced",
        owner="ws-u",
        batch_id="batch-pt",
        api_key_hash="k-u",
        state=OrderState(OrderStatus.NEW, 1, 1, 0, 0),
        limit_price=ceiling,
        limit_bps=10_000,
        deadline=now + timedelta(hours=1),
        on_deadline=OnDeadline.SPOT,
        hold_microdollars=hold,
        charged_microdollars=0,
        sequence=1,
        created_at=now,
        updated_at=now,
    )

    def _call(desk: GatewayDesk) -> Any:
        return desk.register_order(
            order_id="ord-pt",
            batch_id="batch-pt",
            owner="ws-u",
            api_key_hash="k-u",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
            requests=reqs,
        )

    # First place_order pool checkout errors pass through unchanged.
    for pool_err_cls in (
        psycopg_pool.PoolTimeout,
        psycopg_pool.PoolClosed,
        psycopg_pool.TooManyRequests,
    ):

        class _PoolCheckoutBook:
            def __init__(self, err_cls: type[Exception]) -> None:
                self._err_cls = err_cls

            def get_order(self, _oid: str) -> Order | None:
                return None

            def place_order(self, **_kwargs: Any) -> Order:
                raise self._err_cls("pool busy")

        desk = GatewayDesk(
            book=_PoolCheckoutBook(pool_err_cls),  # type: ignore[arg-type]
            pool=None,  # type: ignore[arg-type]
            apply_ledger=lambda _oid: None,
            index_level=lambda _g: 500_000_000,
            grades=("advanced",),
            fee_bps=550,
        )
        with caplog.at_level(logging.DEBUG), pytest.raises(pool_err_cls):
            _call(desk)

    # First place_order book refusals (NotFoundError->RuleError, RuleError, batch ConflictError).
    class _FirstRefusalBook:
        def __init__(self, exc: Exception) -> None:
            self._exc = exc

        def get_order(self, _oid: str) -> Order | None:
            return None

        def place_order(self, **_kwargs: Any) -> Order:
            raise self._exc

    for raised, expected in (
        (NotFoundError("missing grade"), RuleError),
        (RuleError("halted"), RuleError),
        (ConflictError("batch already has an order"), ConflictError),
    ):
        desk = GatewayDesk(
            book=_FirstRefusalBook(raised),  # type: ignore[arg-type]
            pool=None,  # type: ignore[arg-type]
            apply_ledger=lambda _oid: None,
            index_level=lambda _g: 500_000_000,
            grades=("advanced",),
            fee_bps=550,
        )
        with caplog.at_level(logging.DEBUG), pytest.raises(expected):
            _call(desk)

    # Replay book refusals pass through unchanged.
    class _ReplayRefusalBook:
        def __init__(self, exc: Exception) -> None:
            self._exc = exc

        def get_order(self, _oid: str) -> Order | None:
            return existing_order

        def place_order(self, **_kwargs: Any) -> Order:
            raise self._exc

    for exc in (
        ConflictError("differs"),
        RuleError("bad replay"),
        NotFoundError("missing"),
    ):
        desk = GatewayDesk(
            book=_ReplayRefusalBook(exc),  # type: ignore[arg-type]
            pool=None,  # type: ignore[arg-type]
            apply_ledger=lambda _oid: None,
            index_level=lambda _g: 500_000_000,
            grades=("advanced",),
            fee_bps=550,
        )
        with caplog.at_level(logging.DEBUG), pytest.raises(type(exc)):
            _call(desk)

    assert not [
        r for r in caplog.records if "auction_desk.register_outcome_unknown" in r.getMessage()
    ]


def test_settle_grant_writes_split_only_inside_on_settled_callback() -> None:
    now = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    claimed_grant = Grant(
        grant_id="grant-u1",
        clear_id=1,
        grade="advanced",
        order_id="ord-u1",
        buyer="ws-b",
        offer_id="off-u1",
        seller="ws-s",
        quantity=1,
        price=50_000_000,
        status=GrantStatus.CLAIMED,
        claimed_by="pool:u1",
        lease_expires_at=now + timedelta(minutes=5),
        delivered_quantity=0,
        weighted_tokens=0,
        charged_microdollars=0,
        created_at=now,
        updated_at=now,
    )
    remembered: list[tuple[Any, str, int, int, int]] = []
    fake_conn = object()

    class _FakeUsageWriter:
        def remember_in(
            self,
            conn: Any,
            grant_id: str,
            *,
            input_tokens: int,
            output_tokens: int,
            cached_tokens: int = 0,
        ) -> None:
            remembered.append((conn, grant_id, input_tokens, output_tokens, cached_tokens))

    class _FakeSettleBook:
        def __init__(self) -> None:
            self.fail = True

        def get_grant(self, grant_id: str) -> Grant | None:
            return claimed_grant if grant_id == "grant-u1" else None

        def settle_grant(
            self,
            grant_id: str,
            gateway_id: str,
            *,
            delivered_quantity: int,
            input_tokens: int,
            output_tokens: int,
            cached_tokens: int = 0,
            fee_bps: int,
            on_settled: Any = None,
        ) -> Grant:
            _ = (gateway_id, fee_bps)
            if self.fail:
                raise RuleError("refused")
            wt = pricing.weighted_tokens(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cached_tokens=cached_tokens,
            )
            settled = Grant(
                grant_id=grant_id,
                clear_id=1,
                grade="advanced",
                order_id="ord-u1",
                buyer="ws-b",
                offer_id="off-u1",
                seller="ws-s",
                quantity=1,
                price=50_000_000,
                status=GrantStatus.SETTLED,
                claimed_by="pool:u1",
                lease_expires_at=None,
                delivered_quantity=delivered_quantity,
                weighted_tokens=wt,
                charged_microdollars=pricing.usage_cost_microdollars(
                    50_000_000,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    cached_tokens=cached_tokens,
                ),
                created_at=now,
                updated_at=now,
            )
            if on_settled is not None:
                on_settled(fake_conn, settled)
            return settled

    book = _FakeSettleBook()
    desk = GatewayDesk(
        book=book,  # type: ignore[arg-type]
        pool=None,  # type: ignore[arg-type]
        apply_ledger=lambda _oid: None,
        index_level=lambda _g: 500_000_000,
        grades=("advanced",),
        fee_bps=550,
        usage_log=_FakeUsageWriter(),
    )

    with pytest.raises(RuleError, match="refused"):
        desk.settle_grant(
            grant_id="grant-u1",
            gateway_id="pool:u1",
            delivered_quantity=2,
            input_tokens=0,
            output_tokens=10,
            cached_tokens=0,
        )
    assert remembered == []

    book.fail = False
    desk.settle_grant(
        grant_id="grant-u1",
        gateway_id="pool:u1",
        delivered_quantity=1,
        input_tokens=40,
        output_tokens=0,
        cached_tokens=0,
    )
    assert remembered == [(fake_conn, "grant-u1", 40, 0, 0)]


def test_settle_grant_missing_grant_raises_not_found() -> None:
    class _MissingGrantBook:
        def get_grant(self, grant_id: str) -> Grant | None:
            _ = grant_id
            return None

        def settle_grant(self, *_args: Any, **_kwargs: Any) -> Grant:
            raise AssertionError("settle_grant must not be called when grant is missing")

    desk = GatewayDesk(
        book=_MissingGrantBook(),  # type: ignore[arg-type]
        pool=None,  # type: ignore[arg-type]
        apply_ledger=lambda _oid: None,
        index_level=lambda _g: 500_000_000,
        grades=("advanced",),
        fee_bps=550,
    )
    with pytest.raises(NotFoundError, match="grant 'grant-absent' does not exist"):
        desk.settle_grant(
            grant_id="grant-absent",
            gateway_id="pool:gw",
            delivered_quantity=1,
            input_tokens=10,
            output_tokens=0,
            cached_tokens=0,
        )


def test_claim_grants_passes_admit_and_answers_oldest_held_up_to_limit() -> None:
    now = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    order = Order(
        order_id="ord-cl",
        grade="advanced",
        owner="ws-b",
        batch_id="batch-cl",
        api_key_hash="k-cl",
        state=OrderState(OrderStatus.FILLED, 3, 0, 3, 0),
        limit_price=50_000_000,
        limit_bps=10_000,
        deadline=now + timedelta(hours=1),
        on_deadline=OnDeadline.SPOT,
        hold_microdollars=100_000,
        charged_microdollars=0,
        sequence=1,
        created_at=now,
        updated_at=now,
    )
    offer = Offer(
        offer_id="off-cl",
        grade="advanced",
        owner="ws-s",
        provider="tinfoil",
        model="m/cl",
        status=OfferStatus.LIVE,
        paused_for="",
        limit_price=40_000_000,
        limit_bps=None,
        max_concurrency=5,
        in_flight=3,
        reveal_provider=True,
        sequence=1,
        created_at=now,
        updated_at=now,
    )

    def _mk_grant(gid: str, offset_sec: int, status: GrantStatus = GrantStatus.CLAIMED) -> Grant:
        return Grant(
            grant_id=gid,
            clear_id=1,
            grade="advanced",
            order_id="ord-cl",
            buyer="ws-b",
            offer_id="off-cl",
            seller="ws-s",
            quantity=1,
            price=40_000_000,
            status=status,
            claimed_by="pool:cl" if status is GrantStatus.CLAIMED else None,
            lease_expires_at=(now + timedelta(minutes=5)) if status is GrantStatus.CLAIMED else None,
            delivered_quantity=0,
            weighted_tokens=0,
            charged_microdollars=0,
            created_at=now + timedelta(seconds=offset_sec),
            updated_at=now + timedelta(seconds=offset_sec),
        )

    # Deliberately out of order to verify desk sorts by (created_at, grant_id).
    g_late = _mk_grant("grant-b", 10)
    g_early_2 = _mk_grant("grant-2", 0)
    g_early_1 = _mk_grant("grant-1", 0)
    g_offered = _mk_grant("grant-0", 0, status=GrantStatus.OFFERED)
    seen_admit: list[Any] = []

    class _FakeClaimBook:
        def get_order(self, order_id: str) -> Order | None:
            return order if order_id == "ord-cl" else None

        def claim_grants(
            self,
            gateway_id: str,
            *,
            limit: int = 1,
            lease_seconds: int = 300,
            grade: str | None = None,
            order_id: str | None = None,
            admit: Any = None,
        ) -> tuple[Grant, ...]:
            _ = (gateway_id, limit, lease_seconds, grade, order_id)
            seen_admit.append(admit)
            return ()

        def list_order_grants(self, order_id: str) -> tuple[Grant, ...]:
            _ = order_id
            return (g_late, g_early_2, g_offered, g_early_1)

        def get_offer(self, offer_id: str) -> Offer | None:
            return offer if offer_id == "off-cl" else None

    desk = GatewayDesk(
        book=_FakeClaimBook(),  # type: ignore[arg-type]
        pool=None,  # type: ignore[arg-type]
        apply_ledger=lambda _oid: None,
        index_level=lambda _g: 500_000_000,
        grades=("advanced",),
        fee_bps=550,
    )
    claimed = desk.claim_grants(order_id="ord-cl", gateway_id="pool:cl", limit=2, lease_seconds=300)
    assert len(seen_admit) == 1 and callable(seen_admit[0])
    assert [c.grant.grant_id for c in claimed] == ["grant-1", "grant-2"]


def test_apply_ledger_now_logs_error_type_without_exception_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    now = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    active = Order(
        order_id="ord-log-1",
        grade="advanced",
        owner="ws-b",
        batch_id="batch-log-1",
        api_key_hash="k-log",
        state=OrderState(OrderStatus.NEW, 1, 1, 0, 0),
        limit_price=50_000_000,
        limit_bps=10_000,
        deadline=now + timedelta(hours=1),
        on_deadline=OnDeadline.SPOT,
        hold_microdollars=10_000,
        charged_microdollars=0,
        sequence=1,
        created_at=now,
        updated_at=now,
    )
    canceled = Order(
        order_id="ord-log-1",
        grade="advanced",
        owner="ws-b",
        batch_id="batch-log-1",
        api_key_hash="k-log",
        state=OrderState(OrderStatus.CANCELED, 1, 0, 0, 0),
        limit_price=50_000_000,
        limit_bps=10_000,
        deadline=now + timedelta(hours=1),
        on_deadline=OnDeadline.SPOT,
        hold_microdollars=10_000,
        charged_microdollars=0,
        sequence=1,
        created_at=now,
        updated_at=now,
    )

    class _CancelBook:
        def get_order(self, order_id: str) -> Order | None:
            return active if order_id == "ord-log-1" else None

        def cancel_order(self, order_id: str) -> Order:
            assert order_id == "ord-log-1"
            return canceled

    def _failing_apply(order_id: str) -> object:
        _ = order_id
        raise RuntimeError("store failed for person@example.com with sk-secret")

    desk = GatewayDesk(
        book=_CancelBook(),  # type: ignore[arg-type]
        pool=None,  # type: ignore[arg-type]
        apply_ledger=_failing_apply,
        index_level=lambda _g: 500_000_000,
        grades=("advanced",),
        fee_bps=550,
    )

    with caplog.at_level(logging.DEBUG):
        result = desk.cancel_order(order_id="ord-log-1", owner="ws-b", api_key_hash="k-log")

    assert result == canceled
    error_records = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(error_records) == 1
    assert error_records[0].exc_info is None
    assert (
        error_records[0].getMessage()
        == "auction_desk.apply_ledger_failed order_id=ord-log-1 error_type=RuntimeError"
    )
    formatter = logging.Formatter()
    for record in caplog.records:
        formatted = formatter.format(record)
        assert "person@example.com" not in formatted
        assert "sk-secret" not in formatted


def test_order_status_and_cancel_order_raise_order_not_found_and_propagate_book_errors() -> None:
    now = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    owned = Order(
        order_id="ord-owned",
        grade="advanced",
        owner="ws-owner",
        batch_id="batch-owned",
        api_key_hash="key-owner",
        state=OrderState(OrderStatus.NEW, quantity=2, open=2, granted=0, done=0),
        limit_price=50_000_000,
        limit_bps=10_000,
        deadline=now + timedelta(hours=1),
        on_deadline=OnDeadline.SPOT,
        hold_microdollars=100_000,
        charged_microdollars=0,
        sequence=1,
        created_at=now,
        updated_at=now,
    )

    ended = replace(
        owned,
        order_id="ord-ended",
        state=OrderState(OrderStatus.CANCELED, quantity=2, open=0, granted=0, done=0),
    )

    class _OwnedBook:
        def __init__(self) -> None:
            self.cancel_calls: list[str] = []

        def get_order(self, order_id: str) -> Order | None:
            return {"ord-owned": owned, "ord-ended": ended}.get(order_id)

        def cancel_order(self, order_id: str) -> Order:
            self.cancel_calls.append(order_id)
            raise AssertionError("cancel_order must not be called for absent or unowned order")

    book = _OwnedBook()
    desk = GatewayDesk(
        book=book,  # type: ignore[arg-type]
        pool=None,  # type: ignore[arg-type]
        apply_ledger=lambda _oid: None,
        index_level=lambda _g: 500_000_000,
        grades=("advanced",),
        fee_bps=550,
    )

    def cancel_order(*, order_id: str, owner: str) -> Order:
        return desk.cancel_order(order_id=order_id, owner=owner, api_key_hash="key-owner")

    for method in (desk.order_status, cancel_order):
        with pytest.raises(OrderNotFound) as missing_exc:
            method(order_id="ord-missing", owner="ws-owner")
        assert isinstance(missing_exc.value, NotFoundError)
        assert str(missing_exc.value) == "order 'ord-missing' does not exist"

        with pytest.raises(OrderNotFound) as other_exc:
            method(order_id="ord-owned", owner="ws-other")
        assert isinstance(other_exc.value, NotFoundError)
        assert str(other_exc.value) == "order 'ord-owned' does not exist"

        assert str(missing_exc.value).replace("ord-missing", "<ID>") == str(
            other_exc.value
        ).replace("ord-owned", "<ID>")

    # A cancellation is for the key that placed the order. For another key of
    # the same workspace, or for none, the order looks like one that is not
    # there, whether it is open or has ended.
    for order_id in ("ord-owned", "ord-ended"):
        for other_key in ("key-other", "", "key-owner "):
            with pytest.raises(OrderNotFound) as other_key_exc:
                desk.cancel_order(order_id=order_id, owner="ws-owner", api_key_hash=other_key)
            assert str(other_key_exc.value) == f"order {order_id!r} does not exist"
    assert cancel_order(order_id="ord-ended", owner="ws-owner") is ended

    assert book.cancel_calls == []

    # register_order for another owner's order still raises plain NotFoundError, not OrderNotFound.
    with pytest.raises(NotFoundError) as reg_other_exc:
        desk.register_order(
            order_id="ord-owned",
            batch_id="batch-other",
            owner="ws-other",
            api_key_hash="key-other",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
            requests=[(1_000, 100)],
        )
    assert not isinstance(reg_other_exc.value, OrderNotFound)

    # Any exception raised by book.get_order propagates unchanged (never wrapped as OrderNotFound).
    raised_cases: tuple[Exception, ...] = (
        psycopg.OperationalError("connection lost"),
        psycopg_pool.PoolTimeout("pool exhausted"),
        RuntimeError("unexpected book failure"),
        NotFoundError("not from _require_owned_order"),
    )
    for raised in raised_cases:

        class _RaisingBook:
            def __init__(self, exc: Exception) -> None:
                self._exc = exc

            def get_order(self, order_id: str) -> Order | None:
                _ = order_id
                raise self._exc

        raising_desk = GatewayDesk(
            book=_RaisingBook(raised),  # type: ignore[arg-type]
            pool=None,  # type: ignore[arg-type]
            apply_ledger=lambda _oid: None,
            index_level=lambda _g: 500_000_000,
            grades=("advanced",),
            fee_bps=550,
        )
        for ask in (
            lambda d=raising_desk: d.order_status(order_id="ord-owned", owner="ws-owner"),
            lambda d=raising_desk: d.cancel_order(
                order_id="ord-owned", owner="ws-owner", api_key_hash="key-owner"
            ),
        ):
            with pytest.raises(type(raised)) as exc_info:
                ask()
            assert exc_info.value is raised
            assert not isinstance(exc_info.value, OrderNotFound)


# --- PostgreSQL tests (skipped when TR_CONFORMANCE_POSTGRES_DSN is unset) ----


def _seed_store_and_service(
    pg_dsn: str,
    scratch_schema: str,
    *,
    buyer_credits: int = 50_000_000,
    grades: str = "advanced,professional",
    fee_bps: int = 550,
) -> tuple[AuctionService, GatewayDesk, InMemoryStore, str, str]:
    store = InMemoryStore()
    buyer_user = store.ensure_user("u-desk-buyer", "desk-buyer@example.com")
    buyer_ws = store.create_workspace(str(buyer_user.id), "desk-buyer-ws", trial_credit_microdollars=0)
    buyer_id = str(buyer_ws.id)
    if buyer_credits > 0:
        assert store.credit_workspace_once(buyer_id, buyer_credits, "seed-desk-buyer") is True

    seller_user = store.ensure_user("u-desk-seller", "desk-seller@example.com")
    seller_ws = store.create_workspace(
        str(seller_user.id), "desk-seller-ws", trial_credit_microdollars=0
    )
    seller_id = str(seller_ws.id)

    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url=pg_dsn,
        auction_database_schema=scratch_schema,
        auction_grades=grades,
        auction_fee_bps=fee_bps,
    )
    service = build_auction_service(cfg, store=store)
    service.apply_schema()
    with service.book_pool.connection() as conn, conn.transaction():
        conn.execute("UPDATE auction_fence SET verified_at = clock_timestamp()")
    desk = desk_for(service)
    return service, desk, store, buyer_id, seller_id


def _patch_index(monkeypatch: pytest.MonkeyPatch, quotes: dict[str, dict[str, Any]]) -> None:
    from types import SimpleNamespace

    monkeypatch.setattr(
        service_mod,
        "token_index",
        SimpleNamespace(
            AS_OF_ISO=datetime.now(UTC).date().isoformat(),
            QUOTES=quotes,
        ),
    )


def test_pg_register_order_replay_after_index_move_conflict_and_rules(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    quotes: dict[str, dict[str, Any]] = {
        "A": {"value": 1000},
        "B": {"value": 133},
        "C": {"value": 30},
    }
    _patch_index(monkeypatch, quotes)

    service, desk, store, buyer_id, _ = _seed_store_and_service(
        pg_dsn,
        scratch_schema,
        buyer_credits=50_000_000,
    )
    try:
        requests = [(10_000, 1_000), (20_000, 2_000)]

        # Untradable grade -> RuleError.
        with pytest.raises(RuleError):
            desk.register_order(
                order_id="ord-bad-grade",
                batch_id="batch-bad-grade",
                owner=buyer_id,
                api_key_hash="k-1",
                grade="frontier",
                limit_bps=10_000,
                lifetime_seconds=3600,
                on_deadline=OnDeadline.SPOT,
                requests=requests,
            )

        # Grade missing row in auction_grades -> NotFoundError converted to RuleError.
        desk_with_unseeded_grade = GatewayDesk(
            book=service.book,
            pool=service.book_pool,
            apply_ledger=desk._apply_ledger,
            index_level=service.index_level,
            grades=("advanced", "efficient"),
            fee_bps=service.fee_bps,
        )
        with pytest.raises(RuleError):
            desk_with_unseeded_grade.register_order(
                order_id="ord-missing-grade-row",
                batch_id="batch-missing-grade-row",
                owner=buyer_id,
                api_key_hash="k-1",
                grade="efficient",
                limit_bps=10_000,
                lifetime_seconds=3600,
                on_deadline=OnDeadline.SPOT,
                requests=requests,
            )

        # Missing index quote -> IndexUnavailable.
        quotes["A"]["value"] = None
        with pytest.raises(IndexUnavailable):
            desk.register_order(
                order_id="ord-no-idx",
                batch_id="batch-no-idx",
                owner=buyer_id,
                api_key_hash="k-1",
                grade="advanced",
                limit_bps=10_000,
                lifetime_seconds=3600,
                on_deadline=OnDeadline.SPOT,
                requests=requests,
            )
        quotes["A"]["value"] = 1000

        # Place new order: funded immediately to NEW.
        expected_ceiling = _ref_ceiling_price(1_000_000_000, 5_000)
        expected_hold = _ref_order_hold(expected_ceiling, requests)
        first = desk.register_order(
            order_id="ord-reg-1",
            batch_id="batch-reg-1",
            owner=buyer_id,
            api_key_hash="k-1",
            grade="advanced",
            limit_bps=5_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
            requests=requests,
        )
        assert first.created is True
        assert first.order.state.status is OrderStatus.NEW
        assert first.order.limit_price == expected_ceiling
        assert first.order.hold_microdollars == expected_hold

        # Move index sharply; replay with same body keeps placed ceiling and hold.
        quotes["A"]["value"] = 2000
        replay = desk.register_order(
            order_id="ord-reg-1",
            batch_id="batch-reg-1",
            owner=buyer_id,
            api_key_hash="k-1",
            grade="advanced",
            limit_bps=5_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
            requests=requests,
        )
        assert replay.created is False
        assert replay.order.state.status is OrderStatus.NEW
        assert replay.order.limit_price == expected_ceiling
        assert replay.order.hold_microdollars == expected_hold

        # Replay with one request changed -> ConflictError.
        with pytest.raises(ConflictError):
            desk.register_order(
                order_id="ord-reg-1",
                batch_id="batch-reg-1",
                owner=buyer_id,
                api_key_hash="k-1",
                grade="advanced",
                limit_bps=5_000,
                lifetime_seconds=3600,
                on_deadline=OnDeadline.SPOT,
                requests=[(10_000, 1_000), (20_000, 9_000)],
            )

        # Second order for the same batch -> ConflictError.
        with pytest.raises(ConflictError):
            desk.register_order(
                order_id="ord-reg-2",
                batch_id="batch-reg-1",
                owner=buyer_id,
                api_key_hash="k-1",
                grade="advanced",
                limit_bps=5_000,
                lifetime_seconds=3600,
                on_deadline=OnDeadline.SPOT,
                requests=requests,
            )

        # Empty-balance workspace -> REJECTED.
        broke_user = store.ensure_user("u-broke", "broke@example.com")
        broke_ws = store.create_workspace(str(broke_user.id), "broke-ws", trial_credit_microdollars=0)
        rejected = desk.register_order(
            order_id="ord-broke",
            batch_id="batch-broke",
            owner=str(broke_ws.id),
            api_key_hash="k-broke",
            grade="advanced",
            limit_bps=5_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.CANCEL,
            requests=requests,
        )
        assert rejected.created is True
        assert rejected.order.state.status is OrderStatus.REJECTED
    finally:
        service.close()


def test_pg_register_order_other_workspace_gets_not_found_and_overflow_replay_is_conflict(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_index(monkeypatch, {"A": {"value": 10_000}})
    service, desk, store, buyer_a, buyer_b = _seed_store_and_service(
        pg_dsn,
        scratch_schema,
        buyer_credits=50_000_000,
    )
    try:
        b_initial = 25_000_000
        assert store.credit_workspace_once(buyer_b, b_initial, "seed-buyer-b") is True

        placed = desk.register_order(
            order_id="ord-owned-by-a",
            batch_id="batch-owned-by-a",
            owner=buyer_a,
            api_key_hash="key-a",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
            requests=[(1_000, 100)],
        )
        assert placed.created is True
        assert placed.order.state.status is OrderStatus.NEW
        overflow_requests = [(0, 20_000_000_000_000)]
        with pytest.raises(RuleError):
            order_hold(placed.order.limit_price, overflow_requests)

        # Workspace B tries (a) same body, (b) small different body, (c) overflowing request list.
        messages: list[str] = []
        for batch_id, reqs in (
            ("batch-owned-by-a", [(1_000, 100)]),
            ("batch-b-small", [(2_000, 200)]),
            ("batch-b-overflow", overflow_requests),
        ):
            with pytest.raises(NotFoundError) as exc:
                desk.register_order(
                    order_id="ord-owned-by-a",
                    batch_id=batch_id,
                    owner=buyer_b,
                    api_key_hash="key-b",
                    grade="advanced",
                    limit_bps=10_000,
                    lifetime_seconds=3600,
                    on_deadline=OnDeadline.SPOT,
                    requests=reqs,
                )
            messages.append(str(exc.value))

        assert messages == ["order 'ord-owned-by-a' does not exist"] * 3
        assert service.book.get_order("ord-owned-by-a") == placed.order
        b_bal = live_credit_summary(buyer_b, store=store)
        assert b_bal is not None and b_bal["available"] == b_initial

        # Workspace A's own replay with an overflowing request list is ConflictError (409).
        with pytest.raises(ConflictError) as own_exc:
            desk.register_order(
                order_id="ord-owned-by-a",
                batch_id="batch-owned-by-a",
                owner=buyer_a,
                api_key_hash="key-a",
                grade="advanced",
                limit_bps=10_000,
                lifetime_seconds=3600,
                on_deadline=OnDeadline.SPOT,
                requests=overflow_requests,
            )
        assert str(own_exc.value) == "order 'ord-owned-by-a' already exists with different parameters"
        assert service.book.get_order("ord-owned-by-a") == placed.order
    finally:
        service.close()


def test_pg_register_order_created_flag_sequential_concurrent_and_direct_book(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_index(monkeypatch, {"A": {"value": 500}})
    service, desk, _, buyer_id, _ = _seed_store_and_service(
        pg_dsn,
        scratch_schema,
        buyer_credits=50_000_000,
    )
    try:
        # 1. Sequential register then replay -> created True then False.
        seq_first = desk.register_order(
            order_id="ord-created-seq",
            batch_id="batch-created-seq",
            owner=buyer_id,
            api_key_hash="k-seq",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
            requests=[(10_000, 1_000)],
        )
        seq_second = desk.register_order(
            order_id="ord-created-seq",
            batch_id="batch-created-seq",
            owner=buyer_id,
            api_key_hash="k-seq",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
            requests=[(10_000, 1_000)],
        )
        assert seq_first.created is True
        assert seq_second.created is False

        # 2. Two threads released together inside get_order (both see no order) ->
        # exactly one True and one False, one order, one hold instruction.
        race_order_id = "ord-created-race"
        barrier = threading.Barrier(2)

        class _BarrierGetOrderBook:
            def __init__(self, inner: Any) -> None:
                self._inner = inner

            def __getattr__(self, name: str) -> Any:
                return getattr(self._inner, name)

            def get_order(self, order_id: str) -> Order | None:
                found = self._inner.get_order(order_id)
                if order_id == race_order_id and found is None:
                    barrier.wait(timeout=HANG)
                return found

        raced_desk = GatewayDesk(
            book=_BarrierGetOrderBook(service.book),
            pool=service.book_pool,
            apply_ledger=desk._apply_ledger,
            index_level=service.index_level,
            grades=service.grades,
            fee_bps=service.fee_bps,
        )
        results: list[Any] = []
        errors: list[BaseException] = []
        lock = threading.Lock()

        def _worker() -> None:
            try:
                res = raced_desk.register_order(
                    order_id=race_order_id,
                    batch_id="batch-created-race",
                    owner=buyer_id,
                    api_key_hash="k-race",
                    grade="advanced",
                    limit_bps=10_000,
                    lifetime_seconds=3600,
                    on_deadline=OnDeadline.SPOT,
                    requests=[(10_000, 1_000)],
                )
                with lock:
                    results.append(res)
            except BaseException as exc:  # pragma: no cover - surfaced by assertion below
                with lock:
                    errors.append(exc)

        t1 = threading.Thread(target=_worker)
        t2 = threading.Thread(target=_worker)
        t1.start()
        t2.start()
        t1.join(timeout=HANG)
        t2.join(timeout=HANG)
        assert not t1.is_alive() and not t2.is_alive()
        assert errors == []
        assert len(results) == 2
        assert sorted(r.created for r in results) == [False, True]
        assert results[0].order.order_id == race_order_id
        assert results[1].order.order_id == race_order_id
        assert results[0].order.state.status is OrderStatus.NEW
        assert results[1].order.state.status is OrderStatus.NEW
        outbox = service.book.list_order_outbox(race_order_id)
        assert [row.kind for row in outbox] == [OutboxKind.HOLD]

        # 3. Order placed directly through the book (no registration row) ->
        # first registration through the desk answers created=True, next created=False.
        direct_ceiling = ceiling_price(500_000_000, 10_000)
        direct_reqs = [(10_000, 1_000)]
        direct_hold = order_hold(direct_ceiling, direct_reqs)
        service.book.place_order(
            order_id="ord-direct-book",
            grade="advanced",
            owner=buyer_id,
            batch_id="batch-direct-book",
            limit_price=direct_ceiling,
            limit_bps=10_000,
            quantity=1,
            hold_microdollars=direct_hold,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
            api_key_hash="k-direct",
        )
        direct_first = desk.register_order(
            order_id="ord-direct-book",
            batch_id="batch-direct-book",
            owner=buyer_id,
            api_key_hash="k-direct",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
            requests=direct_reqs,
        )
        direct_second = desk.register_order(
            order_id="ord-direct-book",
            batch_id="batch-direct-book",
            owner=buyer_id,
            api_key_hash="k-direct",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
            requests=direct_reqs,
        )
        assert direct_first.created is True
        assert direct_first.order.state.status is OrderStatus.NEW
        assert direct_second.created is False
        assert direct_second.order.state.status is OrderStatus.NEW
    finally:
        service.close()


def test_pg_register_order_ledger_apply_failure_leaves_pending_new_then_replay_activates(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_index(monkeypatch, {"A": {"value": 500}})
    service, real_desk, _, buyer_id, _ = _seed_store_and_service(pg_dsn, scratch_schema)
    try:
        calls = [0]

        def flaky_apply(order_id: str) -> object:
            calls[0] += 1
            if calls[0] == 1:
                raise RuntimeError("transient ledger failure")
            return real_desk._apply_ledger(order_id)

        desk = GatewayDesk(
            book=service.book,
            pool=service.book_pool,
            apply_ledger=flaky_apply,
            index_level=service.index_level,
            grades=service.grades,
            fee_bps=service.fee_bps,
        )
        reqs = [(10_000, 2_000)]

        first = desk.register_order(
            order_id="ord-flaky",
            batch_id="batch-flaky",
            owner=buyer_id,
            api_key_hash="k-flaky",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
            requests=reqs,
        )
        assert first.created is True
        assert first.order.state.status is OrderStatus.PENDING_NEW

        replay = desk.register_order(
            order_id="ord-flaky",
            batch_id="batch-flaky",
            owner=buyer_id,
            api_key_hash="k-flaky",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
            requests=reqs,
        )
        assert replay.created is False
        assert replay.order.state.status is OrderStatus.NEW
        assert calls[0] == 2
    finally:
        service.close()


def test_pg_register_order_refresh_failure_leaves_pending_new_then_replay_returns_new(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _patch_index(monkeypatch, {"A": {"value": 500}})
    service, real_desk, _, buyer_id, _ = _seed_store_and_service(pg_dsn, scratch_schema)
    try:
        marker = "refresh-marker-secret-host-10.0.0.99"

        class _FailRefreshGetBook:
            def __init__(self, inner: Any) -> None:
                self._inner = inner
                self.armed = False
                self.refresh_errors = 0

            def __getattr__(self, name: str) -> Any:
                return getattr(self._inner, name)

            def get_order(self, order_id: str) -> Order | None:
                if self.armed:
                    self.refresh_errors += 1
                    raise psycopg.OperationalError(marker)
                result: Order | None = self._inner.get_order(order_id)
                return result

        wrapped_book = _FailRefreshGetBook(service.book)
        apply_calls: list[str] = []

        def apply_then_arm(order_id: str) -> object:
            apply_calls.append(order_id)
            result = real_desk._apply_ledger(order_id)
            wrapped_book.armed = True
            return result

        desk = GatewayDesk(
            book=wrapped_book,
            pool=service.book_pool,
            apply_ledger=apply_then_arm,
            index_level=service.index_level,
            grades=service.grades,
            fee_bps=service.fee_bps,
        )
        reqs = [(10_000, 2_000)]

        with caplog.at_level(logging.DEBUG):
            first = desk.register_order(
                order_id="ord-refresh-fail",
                batch_id="batch-refresh-fail",
                owner=buyer_id,
                api_key_hash="k-refresh",
                grade="advanced",
                limit_bps=10_000,
                lifetime_seconds=3600,
                on_deadline=OnDeadline.SPOT,
                requests=reqs,
            )
        assert first.created is True
        assert first.order.state.status is OrderStatus.PENDING_NEW
        assert wrapped_book.refresh_errors == 1
        assert apply_calls == ["ord-refresh-fail"]

        refresh_records = [
            r for r in caplog.records if "auction_desk.refresh_failed" in r.getMessage()
        ]
        assert len(refresh_records) == 1
        assert refresh_records[0].levelno == logging.ERROR
        assert refresh_records[0].exc_info is None
        assert (
            refresh_records[0].getMessage()
            == "auction_desk.refresh_failed order_id=ord-refresh-fail error_type=OperationalError"
        )
        formatter = logging.Formatter()
        for record in caplog.records:
            assert marker not in formatter.format(record)

        wrapped_book.armed = False
        replay = desk.register_order(
            order_id="ord-refresh-fail",
            batch_id="batch-refresh-fail",
            owner=buyer_id,
            api_key_hash="k-refresh",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
            requests=reqs,
        )
        assert replay.created is False
        assert replay.order.state.status is OrderStatus.NEW
        assert apply_calls == ["ord-refresh-fail"]
    finally:
        service.close()


def test_pg_cancel_order_ownership_idempotency_and_status(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_index(monkeypatch, {"A": {"value": 500}})
    initial_credits = 20_000_000
    service, desk, store, buyer_id, seller_id = _seed_store_and_service(
        pg_dsn, scratch_schema, buyer_credits=initial_credits
    )
    try:
        reg = desk.register_order(
            order_id="ord-cancel-1",
            batch_id="batch-cancel-1",
            owner=buyer_id,
            api_key_hash="k-c",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.CANCEL,
            requests=[(50_000, 10_000)],
        )
        assert reg.order.state.status is OrderStatus.NEW
        assert reg.order.hold_microdollars > 0

        # Ownership rule: wrong owner looks identical to missing order for status and cancel,
        # and both raise OrderNotFound (a subclass of NotFoundError).
        with pytest.raises(OrderNotFound) as missing_status_exc:
            desk.order_status(order_id="ord-cancel-1", owner=seller_id)
        with pytest.raises(OrderNotFound) as truly_missing_exc:
            desk.order_status(order_id="ord-absent", owner=buyer_id)
        assert isinstance(missing_status_exc.value, NotFoundError)
        assert isinstance(truly_missing_exc.value, NotFoundError)
        assert str(missing_status_exc.value) == "order 'ord-cancel-1' does not exist"
        assert str(truly_missing_exc.value) == "order 'ord-absent' does not exist"

        with pytest.raises(OrderNotFound) as wrong_owner_cancel:
            desk.cancel_order(order_id="ord-cancel-1", owner=seller_id, api_key_hash="k-c")
        with pytest.raises(OrderNotFound) as missing_cancel_exc:
            desk.cancel_order(order_id="ord-absent", owner=buyer_id, api_key_hash="k-c")
        with pytest.raises(OrderNotFound) as wrong_key_cancel:
            desk.cancel_order(order_id="ord-cancel-1", owner=buyer_id, api_key_hash="k-other")
        assert isinstance(wrong_owner_cancel.value, NotFoundError)
        assert isinstance(missing_cancel_exc.value, NotFoundError)
        assert str(wrong_owner_cancel.value) == "order 'ord-cancel-1' does not exist"
        assert str(missing_cancel_exc.value) == "order 'ord-absent' does not exist"
        assert str(wrong_key_cancel.value) == "order 'ord-cancel-1' does not exist"

        # None of the refused cancellations changed the order or gave anything back.
        status = desk.order_status(order_id="ord-cancel-1", owner=buyer_id)
        assert status.state == reg.order.state
        assert status.hold_microdollars == reg.order.hold_microdollars
        assert status.api_key_hash == "k-c"
        buyer_before = live_credit_summary(buyer_id, store=store)
        assert buyer_before is not None
        assert buyer_before["available"] == initial_credits - reg.order.hold_microdollars

        # First cancel releases the hold immediately; second cancel is idempotent.
        canceled_once = desk.cancel_order(
            order_id="ord-cancel-1", owner=buyer_id, api_key_hash="k-c"
        )
        assert canceled_once.state.status is OrderStatus.CANCELED
        assert service.book.pending_ledger_instructions(order_id="ord-cancel-1") == ()
        buyer_after = live_credit_summary(buyer_id, store=store)
        assert buyer_after is not None and buyer_after["available"] == initial_credits

        canceled_twice = desk.cancel_order(
            order_id="ord-cancel-1", owner=buyer_id, api_key_hash="k-c"
        )
        assert canceled_twice.state.status is OrderStatus.CANCELED

        # The answer to another key's cancel does not say that the order has ended.
        with pytest.raises(OrderNotFound):
            desk.cancel_order(order_id="ord-cancel-1", owner=buyer_id, api_key_hash="k-other")
    finally:
        service.close()


def test_pg_ready_claim_replay_limit_expansion_and_holder_isolation(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_index(monkeypatch, {"A": {"value": 500}})
    service, desk, _, buyer_id, seller_id = _seed_store_and_service(pg_dsn, scratch_schema)
    try:
        for i in range(3):
            offer_id = f"off-claim-{i}"
            service.book.place_offer(
                offer_id=offer_id,
                grade="advanced",
                owner=seller_id,
                provider=f"prov-{i}",
                model=f"m/model-{i}",
                limit_price=50_000_000,
                max_concurrency=2,
                reveal_provider=(i == 1),
            )
            service.book.resume_offer(offer_id)

        desk.register_order(
            order_id="ord-claim-1",
            batch_id="batch-claim-1",
            owner=buyer_id,
            api_key_hash="k-1",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
            requests=[(10_000, 2_000)] * 6,
        )
        round_res = service.book.run_round("advanced", index_level=500_000_000)
        assert len(round_res.grants) == 3

        ready = desk.ready_orders(limit=10)
        assert len(ready) == 1
        assert ready[0].order_id == "ord-claim-1"
        assert ready[0].offered_grants == 3
        assert ready[0].offered_quantity == 6
        assert desk.ready_orders(limit=10, after_order_id="ord-claim-1") == ()

        # Missing order looks like NotFoundError.
        with pytest.raises(NotFoundError) as missing_claim_exc:
            desk.claim_grants(order_id="ord-missing", gateway_id="pool:b1", limit=1, lease_seconds=300)
        assert str(missing_claim_exc.value) == "order 'ord-missing' does not exist"

        # Claim 1 grant.
        first_claim = desk.claim_grants(
            order_id="ord-claim-1", gateway_id="pool:b1", limit=1, lease_seconds=300
        )
        assert len(first_claim) == 1
        g0 = first_claim[0]
        assert g0.model.startswith("m/model-")
        assert g0.provider.startswith("prov-")

        # Replay with same limit returns the exact same grant without renewing its lease.
        replay_claim = desk.claim_grants(
            order_id="ord-claim-1", gateway_id="pool:b1", limit=1, lease_seconds=900
        )
        assert len(replay_claim) == 1
        assert replay_claim[0].grant.grant_id == g0.grant.grant_id
        assert replay_claim[0].grant.lease_expires_at == g0.grant.lease_expires_at

        # Higher limit returns held grant first (unchanged lease) plus newly claimed grants.
        expanded = desk.claim_grants(
            order_id="ord-claim-1", gateway_id="pool:b1", limit=3, lease_seconds=300
        )
        assert len(expanded) == 3
        assert expanded[0].grant.grant_id == g0.grant.grant_id
        assert expanded[0].grant.lease_expires_at == g0.grant.lease_expires_at
        assert len({item.grant.grant_id for item in expanded}) == 3

        # Another gateway's claim and settle look identical to missing.
        with pytest.raises(NotFoundError) as other_claim_exc:
            desk.claim_grants(
                order_id="ord-claim-1", gateway_id="pool:other", limit=1, lease_seconds=300
            )
        assert str(other_claim_exc.value) == "order 'ord-claim-1' does not exist"

        with pytest.raises(NotFoundError) as other_settle_exc:
            desk.settle_grant(
                grant_id=g0.grant.grant_id,
                gateway_id="pool:other",
                delivered_quantity=1,
                input_tokens=100,
                output_tokens=10,
                cached_tokens=0,
            )
        assert str(other_settle_exc.value) == f"grant {g0.grant.grant_id!r} does not exist"
    finally:
        service.close()


def test_pg_claim_grants_concurrent_same_gateway_respects_limit_and_different_gateways_exclusive(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_index(monkeypatch, {"A": {"value": 500}})
    service, desk, _, buyer_id, seller_id = _seed_store_and_service(pg_dsn, scratch_schema)
    try:
        for i in range(4):
            offer_id = f"off-race-claim-{i}"
            service.book.place_offer(
                offer_id=offer_id,
                grade="advanced",
                owner=seller_id,
                provider=f"prov-rc-{i}",
                model=f"m/rc-{i}",
                limit_price=50_000_000,
                max_concurrency=1,
            )
            service.book.resume_offer(offer_id)

        # Case 1: two threads, same gateway, limit=1, order with two offered grants.
        # Both enter claim_grants' transaction before either takes the advisory lock or commits.
        desk.register_order(
            order_id="ord-race-same",
            batch_id="batch-race-same",
            owner=buyer_id,
            api_key_hash="k-rc",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
            requests=[(10_000, 1_000)] * 2,
        )
        r1 = service.book.run_round("advanced", index_level=500_000_000)
        assert len(r1.grants) == 2

        barrier_same = threading.Barrier(2)

        class _BarrierClaimBook:
            def __init__(self, inner: Any, barrier: threading.Barrier) -> None:
                self._inner = inner
                self._barrier = barrier

            def __getattr__(self, name: str) -> Any:
                return getattr(self._inner, name)

            def claim_grants(self, *args: Any, admit: Any = None, **kwargs: Any) -> Any:
                def _synced_admit(conn: psycopg.Connection[Any]) -> int:
                    self._barrier.wait(timeout=HANG)
                    assert admit is not None
                    return int(admit(conn))

                return self._inner.claim_grants(*args, admit=_synced_admit, **kwargs)

        same_desk = GatewayDesk(
            book=_BarrierClaimBook(service.book, barrier_same),
            pool=service.book_pool,
            apply_ledger=desk._apply_ledger,
            index_level=service.index_level,
            grades=service.grades,
            fee_bps=service.fee_bps,
        )
        same_results: list[Any] = []
        same_errors: list[BaseException] = []
        lock = threading.Lock()

        def _claim_same() -> None:
            try:
                res = same_desk.claim_grants(
                    order_id="ord-race-same",
                    gateway_id="pool:same",
                    limit=1,
                    lease_seconds=300,
                )
                with lock:
                    same_results.append(res)
            except BaseException as exc:  # pragma: no cover - surfaced by assertion below
                with lock:
                    same_errors.append(exc)

        t1 = threading.Thread(target=_claim_same)
        t2 = threading.Thread(target=_claim_same)
        t1.start()
        t2.start()
        t1.join(timeout=HANG)
        t2.join(timeout=HANG)
        assert not t1.is_alive() and not t2.is_alive()
        assert same_errors == []
        assert len(same_results) == 2
        assert len(same_results[0]) == 1 and len(same_results[1]) == 1
        assert same_results[0][0].grant.grant_id == same_results[1][0].grant.grant_id
        same_grants = service.book.list_order_grants("ord-race-same")
        assert sum(1 for g in same_grants if g.status is GrantStatus.CLAIMED) == 1
        assert sum(1 for g in same_grants if g.status is GrantStatus.OFFERED) == 1

        # Case 2: two different gateways racing on an order with two offered grants ->
        # exactly one holds grants and the other gets NotFoundError (404).
        desk.register_order(
            order_id="ord-race-diff",
            batch_id="batch-race-diff",
            owner=buyer_id,
            api_key_hash="k-rc",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
            requests=[(10_000, 1_000)] * 2,
        )
        r2 = service.book.run_round("advanced", index_level=500_000_000)
        assert len(r2.grants) == 2

        barrier_diff = threading.Barrier(2)
        diff_desk = GatewayDesk(
            book=_BarrierClaimBook(service.book, barrier_diff),
            pool=service.book_pool,
            apply_ledger=desk._apply_ledger,
            index_level=service.index_level,
            grades=service.grades,
            fee_bps=service.fee_bps,
        )
        diff_wins: list[tuple[str, tuple[Any, ...]]] = []
        diff_refusals: list[tuple[str, BaseException]] = []

        def _claim_diff(gw_id: str) -> None:
            try:
                res = diff_desk.claim_grants(
                    order_id="ord-race-diff",
                    gateway_id=gw_id,
                    limit=1,
                    lease_seconds=300,
                )
                with lock:
                    diff_wins.append((gw_id, res))
            except BaseException as exc:
                with lock:
                    diff_refusals.append((gw_id, exc))

        t3 = threading.Thread(target=_claim_diff, args=("pool:gw-a",))
        t4 = threading.Thread(target=_claim_diff, args=("pool:gw-b",))
        t3.start()
        t4.start()
        t3.join(timeout=HANG)
        t4.join(timeout=HANG)
        assert not t3.is_alive() and not t4.is_alive()
        assert len(diff_wins) == 1
        assert len(diff_refusals) == 1
        winner_gw, winner_grants = diff_wins[0]
        loser_gw, loser_exc = diff_refusals[0]
        assert winner_gw != loser_gw
        assert len(winner_grants) == 1
        assert isinstance(loser_exc, NotFoundError)
        assert str(loser_exc) == "order 'ord-race-diff' does not exist"
        diff_grants = service.book.list_order_grants("ord-race-diff")
        claimed_holders = {g.claimed_by for g in diff_grants if g.status is GrantStatus.CLAIMED}
        assert claimed_holders == {winner_gw}
    finally:
        service.close()


def test_pg_claim_grants_lower_limit_returns_oldest_without_releasing_and_retry_keeps_lease(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_index(monkeypatch, {"A": {"value": 500}})
    service, desk, _, buyer_id, seller_id = _seed_store_and_service(pg_dsn, scratch_schema)
    try:
        for i in range(3):
            offer_id = f"off-shrink-{i}"
            service.book.place_offer(
                offer_id=offer_id,
                grade="advanced",
                owner=seller_id,
                provider=f"prov-sh-{i}",
                model=f"m/sh-{i}",
                limit_price=50_000_000,
                max_concurrency=1,
            )
            service.book.resume_offer(offer_id)

        desk.register_order(
            order_id="ord-shrink",
            batch_id="batch-shrink",
            owner=buyer_id,
            api_key_hash="k-sh",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
            requests=[(10_000, 1_000)] * 3,
        )
        round_res = service.book.run_round("advanced", index_level=500_000_000)
        assert len(round_res.grants) == 3

        # Claim limit=2 -> gets the 2 oldest grants.
        two = desk.claim_grants(order_id="ord-shrink", gateway_id="pool:sh", limit=2, lease_seconds=300)
        assert len(two) == 2
        assert (two[0].grant.created_at, two[0].grant.grant_id) < (
            two[1].grant.created_at,
            two[1].grant.grant_id,
        )

        # Retry with limit=2 -> exact same grant ids and exact same lease_expires_at.
        retry = desk.claim_grants(
            order_id="ord-shrink", gateway_id="pool:sh", limit=2, lease_seconds=900
        )
        assert [(c.grant.grant_id, c.grant.lease_expires_at) for c in retry] == [
            (c.grant.grant_id, c.grant.lease_expires_at) for c in two
        ]

        # Call with limit=1 (below held count) -> answers oldest held grant, claims nothing new, releases nothing.
        one = desk.claim_grants(order_id="ord-shrink", gateway_id="pool:sh", limit=1, lease_seconds=900)
        assert len(one) == 1
        assert one[0].grant.grant_id == two[0].grant.grant_id
        assert one[0].grant.lease_expires_at == two[0].grant.lease_expires_at

        all_grants = service.book.list_order_grants("ord-shrink")
        claimed_ids = [g.grant_id for g in all_grants if g.status is GrantStatus.CLAIMED]
        offered_ids = [g.grant_id for g in all_grants if g.status is GrantStatus.OFFERED]
        assert claimed_ids == [two[0].grant.grant_id, two[1].grant.grant_id]
        assert len(offered_ids) == 1
    finally:
        service.close()


def test_pg_renew_grant_conflict_vs_rule_error(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_index(monkeypatch, {"A": {"value": 500}})
    service, desk, _, buyer_id, seller_id = _seed_store_and_service(pg_dsn, scratch_schema)
    try:
        service.book.place_offer(
            offer_id="off-renew",
            grade="advanced",
            owner=seller_id,
            provider="tinfoil",
            model="m/renew",
            limit_price=50_000_000,
            max_concurrency=5,
        )
        service.book.resume_offer("off-renew")
        desk.register_order(
            order_id="ord-renew",
            batch_id="batch-renew",
            owner=buyer_id,
            api_key_hash="k-r",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
            requests=[(10_000, 1_000)],
        )
        grant = service.book.run_round("advanced", index_level=500_000_000).grants[0]

        # Missing grant -> NotFoundError.
        with pytest.raises(NotFoundError):
            desk.renew_grant(grant_id="grant-missing", gateway_id="pool:b", lease_seconds=60)

        # Offered (not claimed) -> RuleError (422).
        with pytest.raises(RuleError):
            desk.renew_grant(grant_id=grant.grant_id, gateway_id="pool:b", lease_seconds=60)

        # Claim by pool:b -> renew by pool:b succeeds, renew by pool:other -> ConflictError (409).
        claimed = desk.claim_grants(
            order_id="ord-renew", gateway_id="pool:b", limit=1, lease_seconds=60
        )[0].grant
        renewed = desk.renew_grant(grant_id=claimed.grant_id, gateway_id="pool:b", lease_seconds=600)
        assert renewed.lease_expires_at is not None
        assert claimed.lease_expires_at is not None
        assert renewed.lease_expires_at > claimed.lease_expires_at

        with pytest.raises(ConflictError):
            desk.renew_grant(grant_id=claimed.grant_id, gateway_id="pool:other", lease_seconds=60)

        # Settled (not claimed) -> RuleError (422).
        desk.settle_grant(
            grant_id=claimed.grant_id,
            gateway_id="pool:b",
            delivered_quantity=1,
            input_tokens=1_000,
            output_tokens=100,
            cached_tokens=0,
        )
        with pytest.raises(RuleError):
            desk.renew_grant(grant_id=claimed.grant_id, gateway_id="pool:b", lease_seconds=60)
    finally:
        service.close()


def test_pg_settle_exceeds_hold_and_failed_settle_store_no_split(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_index(monkeypatch, {"A": {"value": 1000}})
    service, desk, _, buyer_id, seller_id = _seed_store_and_service(pg_dsn, scratch_schema)
    try:
        service.book.place_offer(
            offer_id="off-hold-check",
            grade="advanced",
            owner=seller_id,
            provider="tinfoil",
            model="m/hold",
            limit_price=200_000_000,
            max_concurrency=5,
        )
        service.book.resume_offer("off-hold-check")

        # Small worst-case request so the hold is small.
        desk.register_order(
            order_id="ord-hold-check",
            batch_id="batch-hold-check",
            owner=buyer_id,
            api_key_hash="k-h",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
            requests=[(1_000, 100)],
        )
        service.book.run_round("advanced", index_level=1_000_000_000)
        grant = desk.claim_grants(
            order_id="ord-hold-check", gateway_id="pool:h", limit=1, lease_seconds=300
        )[0].grant

        # Settlement whose charge exceeds remaining hold -> RuleError, grant stays CLAIMED, no split row.
        with pytest.raises(RuleError):
            desk.settle_grant(
                grant_id=grant.grant_id,
                gateway_id="pool:h",
                delivered_quantity=1,
                input_tokens=10_000_000,
                output_tokens=1_000_000,
                cached_tokens=0,
            )
        after_over = service.book.get_grant(grant.grant_id)
        assert after_over is not None and after_over.status is GrantStatus.CLAIMED
        over_weighted = 10_000_000 * 10 + 1_000_000 * 40
        assert GrantUsageLog(service.book_pool).find(grant.grant_id, over_weighted) is None

        # A book settlement that fails leaves NO row in auction_grant_usage.
        class _ExplodingSettleBook:
            def __init__(self, inner: Any) -> None:
                self._inner = inner

            def __getattr__(self, name: str) -> Any:
                return getattr(self._inner, name)

            def settle_grant(self, *args: Any, **kwargs: Any) -> Any:
                _ = (args, kwargs)
                raise RuntimeError("injected settle failure")

        failing_desk = GatewayDesk(
            book=_ExplodingSettleBook(service.book),
            pool=service.book_pool,
            apply_ledger=desk._apply_ledger,
            index_level=service.index_level,
            grades=service.grades,
            fee_bps=service.fee_bps,
        )
        with pytest.raises(RuntimeError, match="injected settle failure"):
            failing_desk.settle_grant(
                grant_id=grant.grant_id,
                gateway_id="pool:h",
                delivered_quantity=1,
                input_tokens=500,
                output_tokens=50,
                cached_tokens=25,
            )
        weighted = 500 * 10 + 50 * 40 + 25
        assert GrantUsageLog(service.book_pool).find(grant.grant_id, weighted) is None
        still_claimed = service.book.get_grant(grant.grant_id)
        assert still_claimed is not None and still_claimed.status is GrantStatus.CLAIMED
    finally:
        service.close()


def test_pg_settle_grant_split_belongs_to_accepted_settlement_and_flows_to_usage_record(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_index(monkeypatch, {"A": {"value": 500}})
    service, desk, store, buyer_id, seller_id = _seed_store_and_service(pg_dsn, scratch_schema)
    try:
        offer_price = 50_000_000
        service.book.place_offer(
            offer_id="off-split-owner",
            grade="advanced",
            owner=seller_id,
            provider="tinfoil",
            model="m/split",
            limit_price=offer_price,
            max_concurrency=5,
        )
        service.book.resume_offer("off-split-owner")

        desk.register_order(
            order_id="ord-split-owner",
            batch_id="batch-split-owner",
            owner=buyer_id,
            api_key_hash="k-split",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
            requests=[(10_000, 1_000)],
        )
        service.book.run_round("advanced", index_level=500_000_000)
        grant = desk.claim_grants(
            order_id="ord-split-owner", gateway_id="pool:sp", limit=1, lease_seconds=300
        )[0].grant
        assert grant.quantity == 1

        usage_log = GrantUsageLog(service.book_pool)

        # Reviewer's case: refused call (delivered_quantity=2 > 1) with (0, 10, 0) (weighted=400)
        # raises RuleError (422) and leaves NO row in auction_grant_usage.
        with pytest.raises(RuleError):
            desk.settle_grant(
                grant_id=grant.grant_id,
                gateway_id="pool:sp",
                delivered_quantity=2,
                input_tokens=0,
                output_tokens=10,
                cached_tokens=0,
            )
        assert usage_log.find(grant.grant_id, 400) is None
        with service.book_pool.connection() as conn, conn.transaction():
            count_row = conn.execute(
                "SELECT count(*) FROM auction_grant_usage WHERE grant_id = %s",
                [grant.grant_id],
            ).fetchone()
            assert count_row == (0,)

        # Valid settlement with (40, 0, 0) (same weighted total 400) stores (40, 0, 0)
        # and charges 400 * 50_000_000 / 1_000_000_000 = 20 microdollars.
        settled = desk.settle_grant(
            grant_id=grant.grant_id,
            gateway_id="pool:sp",
            delivered_quantity=1,
            input_tokens=40,
            output_tokens=0,
            cached_tokens=0,
        )
        assert settled.grant.status is GrantStatus.SETTLED
        assert settled.grant.charged_microdollars == 20
        assert usage_log.find(grant.grant_id, 400) == TokenSplit(40, 0, 0)

        # Second refused call after settlement with other counts changes nothing.
        with pytest.raises(RuleError):
            desk.settle_grant(
                grant_id=grant.grant_id,
                gateway_id="pool:sp",
                delivered_quantity=2,
                input_tokens=0,
                output_tokens=10,
                cached_tokens=0,
            )
        with pytest.raises(ConflictError):
            desk.settle_grant(
                grant_id=grant.grant_id,
                gateway_id="pool:sp",
                delivered_quantity=1,
                input_tokens=10,
                output_tokens=10,
                cached_tokens=0,
            )
        assert usage_log.find(grant.grant_id, 400) == TokenSplit(40, 0, 0)

        # Matching replay (same weighted total 400, even with different raw mix) stores nothing new.
        replayed = desk.settle_grant(
            grant_id=grant.grant_id,
            gateway_id="pool:sp",
            delivered_quantity=1,
            input_tokens=0,
            output_tokens=10,
            cached_tokens=0,
        )
        assert replayed == settled
        assert usage_log.find(grant.grant_id, 400) == TokenSplit(40, 0, 0)

        # Whole path through the real usage hook: usage record carries the accepted call's counts (40, 0, 0).
        book_id = service.book.book_id()
        expected_gen_id = grant_generation_id(book_id, grant.grant_id)
        assert expected_gen_id.startswith(f"pool-{book_id}-")
        assert list(store.generation_store.generations) == [expected_gen_id]
        gen = store.generation_store.generations[expected_gen_id]
        assert gen.tokens_prompt == 40
        assert gen.tokens_completion == 0
        assert gen.cached_input_tokens == 0
        assert gen.usage_estimated is False
        assert gen.total_cost_microdollars == 20
    finally:
        service.close()


def test_pg_zero_token_settlement_positive_and_zero_delivered_through_real_book_and_worker(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_index(monkeypatch, {"A": {"value": 500}})
    initial_credits = 10_000_000
    service, desk, store, buyer_id, seller_id = _seed_store_and_service(
        pg_dsn, scratch_schema, buyer_credits=initial_credits
    )
    try:
        service.book.place_offer(
            offer_id="off-zero",
            grade="advanced",
            owner=seller_id,
            provider="tinfoil",
            model="m/zero",
            limit_price=40_000_000,
            max_concurrency=2,
        )
        service.book.resume_offer("off-zero")

        # Case A: delivered_quantity > 0 with all three token sums 0.
        desk.register_order(
            order_id="ord-zero-pos",
            batch_id="batch-zero-pos",
            owner=buyer_id,
            api_key_hash="k-z",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
            requests=[(20_000, 4_000)] * 5,
        )
        service.book.run_round("advanced", index_level=500_000_000)
        g1 = desk.claim_grants(
            order_id="ord-zero-pos", gateway_id="pool:zp", limit=1, lease_seconds=300
        )[0].grant
        assert g1.quantity == 2

        settled1 = desk.settle_grant(
            grant_id=g1.grant_id,
            gateway_id="pool:zp",
            delivered_quantity=2,
            input_tokens=0,
            output_tokens=0,
            cached_tokens=0,
        )
        assert settled1.grant.status is GrantStatus.SETTLED
        assert settled1.grant.charged_microdollars == 0
        assert settled1.provider_microdollars == 0
        assert settled1.fee_microdollars == 0

        ord_mid = service.book.get_order("ord-zero-pos")
        assert ord_mid is not None
        assert ord_mid.state.done == 2
        assert ord_mid.state.open == 5 - 2
        assert ord_mid.charged_microdollars == 0
        assert all(
            row.kind is not OutboxKind.CHARGE
            for row in service.book.list_order_outbox("ord-zero-pos")
        )
        assert GrantUsageLog(service.book_pool).find(g1.grant_id, 0) is None

        # Replay identical zero-token settlement returns the same answer.
        replay1 = desk.settle_grant(
            grant_id=g1.grant_id,
            gateway_id="pool:zp",
            delivered_quantity=2,
            input_tokens=0,
            output_tokens=0,
            cached_tokens=0,
        )
        assert replay1 == settled1

        # Replay with a different delivered_quantity is a conflict.
        with pytest.raises(ConflictError):
            desk.settle_grant(
                grant_id=g1.grant_id,
                gateway_id="pool:zp",
                delivered_quantity=1,
                input_tokens=0,
                output_tokens=0,
                cached_tokens=0,
            )

        # Deliver the remaining 3 requests with zero tokens so the order becomes final.
        service.book.change_offer_capacity("off-zero", 10)
        service.book.run_round("advanced", index_level=500_000_000)
        g2 = desk.claim_grants(
            order_id="ord-zero-pos", gateway_id="pool:zp", limit=1, lease_seconds=300
        )[0].grant
        assert g2.quantity == 3
        settled2 = desk.settle_grant(
            grant_id=g2.grant_id,
            gateway_id="pool:zp",
            delivered_quantity=3,
            input_tokens=0,
            output_tokens=0,
            cached_tokens=0,
        )
        assert settled2.grant.charged_microdollars == 0
        assert settled2.provider_microdollars == 0
        assert settled2.fee_microdollars == 0

        ord_final = service.book.get_order("ord-zero-pos")
        assert ord_final is not None and ord_final.state.is_final
        assert ord_final.state.done == 5 and ord_final.state.open == 0
        assert all(
            row.kind is not OutboxKind.CHARGE
            for row in service.book.list_order_outbox("ord-zero-pos")
        )
        assert service.book.pending_ledger_instructions(order_id="ord-zero-pos") == ()
        assert store.generation_store.generations == {}
        buyer_bal = live_credit_summary(buyer_id, store=store)
        seller_bal = live_credit_summary(seller_id, store=store)
        assert buyer_bal is not None and buyer_bal["available"] == initial_credits
        assert seller_bal is not None and seller_bal["available"] == 0

        # Case B: grant handed back with delivered_quantity == 0 and all tokens 0.
        desk.register_order(
            order_id="ord-zero-hb",
            batch_id="batch-zero-hb",
            owner=buyer_id,
            api_key_hash="k-z",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.CANCEL,
            requests=[(20_000, 4_000)] * 2,
        )
        service.book.run_round("advanced", index_level=500_000_000)
        g_hb = desk.claim_grants(
            order_id="ord-zero-hb", gateway_id="pool:hb", limit=1, lease_seconds=300
        )[0].grant
        # Cancel while granted so handing back the grant makes the order final.
        desk.cancel_order(order_id="ord-zero-hb", owner=buyer_id, api_key_hash="k-z")

        settled_hb = desk.settle_grant(
            grant_id=g_hb.grant_id,
            gateway_id="pool:hb",
            delivered_quantity=0,
            input_tokens=0,
            output_tokens=0,
            cached_tokens=0,
        )
        assert settled_hb.grant.status is GrantStatus.SETTLED
        assert settled_hb.grant.charged_microdollars == 0
        assert settled_hb.provider_microdollars == 0
        assert settled_hb.fee_microdollars == 0
        assert all(
            row.kind is not OutboxKind.CHARGE
            for row in service.book.list_order_outbox("ord-zero-hb")
        )
        assert GrantUsageLog(service.book_pool).find(g_hb.grant_id, 0) is None
        assert (
            desk.settle_grant(
                grant_id=g_hb.grant_id,
                gateway_id="pool:hb",
                delivered_quantity=0,
                input_tokens=0,
                output_tokens=0,
                cached_tokens=0,
            )
            == settled_hb
        )
        with pytest.raises(ConflictError):
            desk.settle_grant(
                grant_id=g_hb.grant_id,
                gateway_id="pool:hb",
                delivered_quantity=1,
                input_tokens=0,
                output_tokens=0,
                cached_tokens=0,
            )
        ord_hb_final = service.book.get_order("ord-zero-hb")
        assert ord_hb_final is not None and ord_hb_final.state.is_final
        assert ord_hb_final.state.done == 0 and ord_hb_final.state.open == 0
        assert service.book.pending_ledger_instructions(order_id="ord-zero-hb") == ()
        assert store.generation_store.generations == {}
        buyer_bal_hb = live_credit_summary(buyer_id, store=store)
        seller_bal_hb = live_credit_summary(seller_id, store=store)
        assert buyer_bal_hb is not None and buyer_bal_hb["available"] == initial_credits
        assert seller_bal_hb is not None and seller_bal_hb["available"] == 0
    finally:
        service.close()


def test_pg_register_order_raced_conflict_same_vs_other_workspace(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_index(monkeypatch, {"A": {"value": 500}})
    service, desk, store, buyer_a, buyer_b = _seed_store_and_service(pg_dsn, scratch_schema)
    try:
        assert store.credit_workspace_once(buyer_b, 50_000_000, "seed-race-b") is True

        placed = desk.register_order(
            order_id="ord-race-conflict",
            batch_id="batch-race-conflict",
            owner=buyer_a,
            api_key_hash="k-a",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
            requests=[(10_000, 1_000)],
        )
        assert placed.created is True

        hide_first_get = [True]

        class _HideOnceBook:
            def __init__(self, inner: Any) -> None:
                self._inner = inner

            def __getattr__(self, name: str) -> Any:
                return getattr(self._inner, name)

            def get_order(self, order_id: str) -> Order | None:
                if order_id == "ord-race-conflict" and hide_first_get[0]:
                    hide_first_get[0] = False
                    return None
                return self._inner.get_order(order_id)  # type: ignore[no-any-return]

        raced_desk = GatewayDesk(
            book=_HideOnceBook(service.book),
            pool=service.book_pool,
            apply_ledger=desk._apply_ledger,
            index_level=service.index_level,
            grades=service.grades,
            fee_bps=service.fee_bps,
        )

        # Same workspace with a different request list raises ConflictError, not NotFoundError.
        with pytest.raises(ConflictError):
            raced_desk.register_order(
                order_id="ord-race-conflict",
                batch_id="batch-race-conflict",
                owner=buyer_a,
                api_key_hash="k-a",
                grade="advanced",
                limit_bps=10_000,
                lifetime_seconds=3600,
                on_deadline=OnDeadline.SPOT,
                requests=[(10_000, 9_000)],
            )
        assert hide_first_get[0] is False

        # Another workspace raises NotFoundError.
        hide_first_get[0] = True
        with pytest.raises(NotFoundError, match="order 'ord-race-conflict' does not exist"):
            raced_desk.register_order(
                order_id="ord-race-conflict",
                batch_id="batch-race-conflict",
                owner=buyer_b,
                api_key_hash="k-b",
                grade="advanced",
                limit_bps=10_000,
                lifetime_seconds=3600,
                on_deadline=OnDeadline.SPOT,
                requests=[(10_000, 9_000)],
            )
        assert hide_first_get[0] is False
    finally:
        service.close()


def test_pg_settle_grant_stores_split_for_one_weighted_token_and_none_for_zero(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_index(monkeypatch, {"A": {"value": 500}})
    service, desk, _, buyer_id, seller_id = _seed_store_and_service(pg_dsn, scratch_schema)
    try:
        for idx in (1, 2):
            offer_id = f"off-one-wt-{idx}"
            service.book.place_offer(
                offer_id=offer_id,
                grade="advanced",
                owner=seller_id,
                provider=f"prov-wt-{idx}",
                model=f"m/wt-{idx}",
                limit_price=50_000_000,
                max_concurrency=1,
            )
            service.book.resume_offer(offer_id)

        desk.register_order(
            order_id="ord-one-wt",
            batch_id="batch-one-wt",
            owner=buyer_id,
            api_key_hash="k-wt",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
            requests=[(1_000, 100), (1_000, 100)],
        )
        service.book.run_round("advanced", index_level=500_000_000)
        claimed = desk.claim_grants(
            order_id="ord-one-wt", gateway_id="pool:wt", limit=2, lease_seconds=300
        )
        assert len(claimed) == 2
        g_one, g_zero = claimed[0].grant, claimed[1].grant
        usage_log = GrantUsageLog(service.book_pool)

        # 1 delivered request and exactly 1 weighted token (cached_tokens=1) stores its split.
        settled_one = desk.settle_grant(
            grant_id=g_one.grant_id,
            gateway_id="pool:wt",
            delivered_quantity=1,
            input_tokens=0,
            output_tokens=0,
            cached_tokens=1,
        )
        assert settled_one.grant.weighted_tokens == 1
        assert usage_log.find(g_one.grant_id, 1) == TokenSplit(0, 0, 1)

        # Delivered request with 0 tokens stores no row in auction_grant_usage.
        settled_zero = desk.settle_grant(
            grant_id=g_zero.grant_id,
            gateway_id="pool:wt",
            delivered_quantity=1,
            input_tokens=0,
            output_tokens=0,
            cached_tokens=0,
        )
        assert settled_zero.grant.weighted_tokens == 0
        assert usage_log.find(g_zero.grant_id, 0) is None
        with service.book_pool.connection() as conn, conn.transaction():
            count_row = conn.execute(
                "SELECT count(*) FROM auction_grant_usage WHERE grant_id = %s",
                [g_zero.grant_id],
            ).fetchone()
            assert count_row == (0,)
    finally:
        service.close()


def test_pg_register_order_replay_of_new_order_skips_immediate_ledger_apply(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_index(monkeypatch, {"A": {"value": 500}})
    service, real_desk, _, buyer_id, _ = _seed_store_and_service(pg_dsn, scratch_schema)
    try:
        apply_calls: list[str] = []

        def spy_apply(order_id: str) -> object:
            apply_calls.append(order_id)
            return real_desk._apply_ledger(order_id)

        desk = GatewayDesk(
            book=service.book,
            pool=service.book_pool,
            apply_ledger=spy_apply,
            index_level=service.index_level,
            grades=service.grades,
            fee_bps=service.fee_bps,
        )
        reqs = [(10_000, 1_000)]

        first = desk.register_order(
            order_id="ord-replay-skip-apply",
            batch_id="batch-replay-skip-apply",
            owner=buyer_id,
            api_key_hash="k-skip",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
            requests=reqs,
        )
        assert first.created is True
        assert first.order.state.status is OrderStatus.NEW
        assert apply_calls == ["ord-replay-skip-apply"]

        apply_calls.clear()
        replay = desk.register_order(
            order_id="ord-replay-skip-apply",
            batch_id="batch-replay-skip-apply",
            owner=buyer_id,
            api_key_hash="k-skip",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
            requests=reqs,
        )
        assert apply_calls == []
        assert replay.created is False
        assert replay.order == first.order
    finally:
        service.close()


def test_pg_order_status_and_cancel_order_propagate_book_read_errors(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_index(monkeypatch, {"A": {"value": 500}})
    service, desk, _, buyer_id, _ = _seed_store_and_service(pg_dsn, scratch_schema)
    try:
        reg = desk.register_order(
            order_id="ord-book-err",
            batch_id="batch-book-err",
            owner=buyer_id,
            api_key_hash="k-err",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
            requests=[(10_000, 1_000)],
        )
        assert reg.order.state.status is OrderStatus.NEW

        for raised in (
            psycopg.OperationalError("connection dropped"),
            psycopg_pool.PoolTimeout("pool exhausted"),
        ):
            with monkeypatch.context() as mp:

                def _fail_read(_oid: str, _exc: Exception = raised) -> Order | None:
                    raise _exc

                mp.setattr(service.book, "get_order", _fail_read)
                for ask in (
                    lambda: desk.order_status(order_id="ord-book-err", owner=buyer_id),
                    lambda: desk.cancel_order(
                        order_id="ord-book-err", owner=buyer_id, api_key_hash="k-err"
                    ),
                ):
                    with pytest.raises(type(raised)) as exc_info:
                        ask()
                    assert exc_info.value is raised
                    assert not isinstance(exc_info.value, OrderNotFound)

        after = desk.order_status(order_id="ord-book-err", owner=buyer_id)
        assert after.state.status is OrderStatus.NEW
    finally:
        service.close()


def test_pg_desk_for_refuses_unverified_book_until_service_tick(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A desk built with desk_for refuses registration and claims until a tick verifies the book."""
    _patch_index(monkeypatch, {"A": {"value": 500}})
    store = InMemoryStore()
    buyer_user = store.ensure_user("u-unv-buyer", "unv-buyer@example.com")
    buyer_ws = store.create_workspace(
        str(buyer_user.id), "unv-buyer-ws", trial_credit_microdollars=0
    )
    buyer_id = str(buyer_ws.id)
    assert store.credit_workspace_once(buyer_id, 50_000_000, "seed-unv-buyer") is True

    seller_user = store.ensure_user("u-unv-seller", "unv-seller@example.com")
    seller_ws = store.create_workspace(
        str(seller_user.id), "unv-seller-ws", trial_credit_microdollars=0
    )
    seller_id = str(seller_ws.id)

    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url=pg_dsn,
        auction_database_schema=scratch_schema,
        auction_grades="advanced",
        auction_fee_bps=550,
    )
    service = build_auction_service(cfg, store=store)
    try:
        service.apply_schema()
        service.book.place_offer(
            offer_id="off-unv",
            grade="advanced",
            owner=seller_id,
            provider="tinfoil",
            model="m/unv",
            limit_price=40_000_000,
            max_concurrency=5,
        )
        service.book.resume_offer("off-unv")
        service.book.place_order(
            order_id="ord-unv-seeded",
            grade="advanced",
            owner=buyer_id,
            batch_id="batch-unv-seeded",
            limit_price=50_000_000,
            quantity=1,
            hold_microdollars=1_000_000,
            lifetime_seconds=3600,
        )
        service.book.record_hold_result("ord-unv-seeded", refused=False)
        seeded_round = service.book.run_round("advanced")
        assert len(seeded_round.grants) == 1
        seeded_grant = seeded_round.grants[0]

        desk = desk_for(service)
        with pytest.raises(BookStopped) as reg_exc:
            desk.register_order(
                order_id="ord-unv-new",
                batch_id="batch-unv-new",
                owner=buyer_id,
                api_key_hash="k-unv",
                grade="advanced",
                limit_bps=10_000,
                lifetime_seconds=3600,
                on_deadline=OnDeadline.SPOT,
                requests=[(1_000, 100)],
            )
        assert reg_exc.value.reason == "unverified"
        assert service.book.get_order("ord-unv-new") is None

        with pytest.raises(BookStopped) as claim_exc:
            desk.claim_grants(
                order_id="ord-unv-seeded",
                gateway_id="gw-unv",
                limit=1,
                lease_seconds=300,
            )
        assert claim_exc.value.reason == "unverified"
        grant_still_offered = service.book.get_grant(seeded_grant.grant_id)
        assert grant_still_offered is not None
        assert grant_still_offered.status is GrantStatus.OFFERED

        report = service.tick(budget_seconds=40.0)
        assert report.error_count == 0
        assert report.fence is not None and report.fence.outcome is FenceOutcome.OPEN

        registered = desk.register_order(
            order_id="ord-unv-new",
            batch_id="batch-unv-new",
            owner=buyer_id,
            api_key_hash="k-unv",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
            requests=[(1_000, 100)],
        )
        assert registered.created is True
        assert registered.order.state.status is OrderStatus.NEW

        claimed = desk.claim_grants(
            order_id="ord-unv-seeded",
            gateway_id="gw-unv",
            limit=1,
            lease_seconds=300,
        )
        assert len(claimed) == 1
        assert claimed[0].grant.grant_id == seeded_grant.grant_id
        assert claimed[0].grant.status is GrantStatus.CLAIMED
    finally:
        service.close()


# --- Pool Instant (GatewayDesk) ----------------------------------------------


def test_pg_desk_register_order_instant_fill_partial_zero_and_replay(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """(h) instant=True fills/expires immediately, instant=False keeps resting, replay never double-trades."""
    index_level = 133_000_000
    monkeypatch.setattr(service_mod.AuctionService, "index_level", lambda _self, _g: index_level)

    store = InMemoryStore()
    buyer_user = store.ensure_user("u-inst-buyer", "inst-buyer@example.com")
    buyer_ws = store.create_workspace(
        str(buyer_user.id), "inst-buyer-ws", trial_credit_microdollars=0
    )
    buyer_id = str(buyer_ws.id)
    initial_credits = 50_000_000
    assert store.credit_workspace_once(buyer_id, initial_credits, "seed-inst-buyer") is True

    seller_user = store.ensure_user("u-inst-seller", "inst-seller@example.com")
    seller_ws = store.create_workspace(
        str(seller_user.id), "inst-seller-ws", trial_credit_microdollars=0
    )
    seller_id = str(seller_ws.id)

    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url=pg_dsn,
        auction_database_schema=scratch_schema,
        auction_grades="advanced",
        auction_fee_bps=550,
    )
    service = build_auction_service(cfg, store=store)
    try:
        service.apply_schema()
        assert service.tick(budget_seconds=40.0).error_count == 0

        offer_price = pricing.price_at(index_level, 5_000)
        buyer_limit = ceiling_price(index_level, 10_000)
        assert buyer_limit > offer_price

        service.book.place_offer(
            offer_id="off-inst-1",
            grade="advanced",
            owner=seller_id,
            provider="tinfoil",
            model="m/inst",
            limit_price=offer_price,
            max_concurrency=3,
        )
        service.book.resume_offer("off-inst-1")

        desk = desk_for(service)

        # 1. instant=False (default): order stays NEW, no solo round runs.
        reg_normal = desk.register_order(
            order_id="ord-normal",
            batch_id="batch-normal",
            owner=buyer_id,
            api_key_hash="k-inst",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=60,
            on_deadline=OnDeadline.SPOT,
            requests=[(1_000, 100)],
            instant=False,
        )
        assert reg_normal.created is True
        assert reg_normal.order.state == OrderState(OrderStatus.NEW, 1, 1, 0, 0)
        assert service.book.list_order_grants("ord-normal") == ()
        off_after_normal = service.book.get_offer("off-inst-1")
        assert off_after_normal is not None and off_after_normal.in_flight == 0

        # 2. instant=True: fills 2 of 3 slots at buyer's limit (not offer_price), resting order untouched.
        reg_full = desk.register_order(
            order_id="ord-inst-full",
            batch_id="batch-inst-full",
            owner=buyer_id,
            api_key_hash="k-inst",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=60,
            on_deadline=OnDeadline.SPOT,
            requests=[(1_000, 100), (1_000, 100)],
            instant=True,
        )
        assert reg_full.created is True
        assert reg_full.order.state == OrderState(OrderStatus.EXPIRED, 2, 0, 2, 0)
        assert reg_full.order.state.closed == 0
        full_grants = service.book.list_order_grants("ord-inst-full")
        assert len(full_grants) == 1
        assert full_grants[0].quantity == 2
        assert full_grants[0].price == buyer_limit
        off_after_full = service.book.get_offer("off-inst-1")
        assert off_after_full is not None and off_after_full.in_flight == 2

        # 3. Replay of the same instant=True registration does NOT trade twice.
        reg_replay = desk.register_order(
            order_id="ord-inst-full",
            batch_id="batch-inst-full",
            owner=buyer_id,
            api_key_hash="k-inst",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=60,
            on_deadline=OnDeadline.SPOT,
            requests=[(1_000, 100), (1_000, 100)],
            instant=True,
        )
        assert reg_replay.created is False
        assert reg_replay.order == reg_full.order
        assert service.book.list_order_grants("ord-inst-full") == full_grants
        off_after_replay = service.book.get_offer("off-inst-1")
        assert off_after_replay is not None and off_after_replay.in_flight == 2

        # 4. Partial fill (1 slot left, order asks for 2): 1 granted at buyer_limit, 1 expired.
        reg_partial = desk.register_order(
            order_id="ord-inst-part",
            batch_id="batch-inst-part",
            owner=buyer_id,
            api_key_hash="k-inst",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=60,
            on_deadline=OnDeadline.SPOT,
            requests=[(1_000, 100), (1_000, 100)],
            instant=True,
        )
        assert reg_partial.created is True
        assert reg_partial.order.state == OrderState(OrderStatus.EXPIRED, 2, 0, 1, 0)
        part_grants = service.book.list_order_grants("ord-inst-part")
        assert len(part_grants) == 1
        assert part_grants[0].quantity == 1
        assert part_grants[0].price == buyer_limit

        # 5. Zero slots left: expires immediately and releases hold back to buyer balance at once.
        bal_before = live_credit_summary(buyer_id, store=store)
        assert bal_before is not None
        reg_zero = desk.register_order(
            order_id="ord-inst-zero",
            batch_id="batch-inst-zero",
            owner=buyer_id,
            api_key_hash="k-inst",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=60,
            on_deadline=OnDeadline.SPOT,
            requests=[(1_000, 100)],
            instant=True,
        )
        assert reg_zero.created is True
        assert reg_zero.order.state == OrderState(OrderStatus.EXPIRED, 1, 0, 0, 0)
        assert service.book.list_order_grants("ord-inst-zero") == ()
        bal_after = live_credit_summary(buyer_id, store=store)
        assert bal_after is not None and bal_after["available"] == bal_before["available"]

        # The non-instant resting order from step 1 was never touched.
        still_normal = service.book.get_order("ord-normal")
        assert still_normal is not None and still_normal.state == OrderState(OrderStatus.NEW, 1, 1, 0, 0)
    finally:
        service.close()


def test_pg_desk_register_order_instant_failure_logged_and_pending_new_skips(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """(h) Solo failure logs one sanitized line and returns the open order; pending_new skips solo."""
    index_level = 133_000_000
    monkeypatch.setattr(service_mod.AuctionService, "index_level", lambda _self, _g: index_level)

    store = InMemoryStore()
    buyer_user = store.ensure_user("u-inst-f", "inst-f@example.com")
    buyer_ws = store.create_workspace(
        str(buyer_user.id), "inst-f-ws", trial_credit_microdollars=0
    )
    buyer_id = str(buyer_ws.id)
    assert store.credit_workspace_once(buyer_id, 50_000_000, "seed-inst-f") is True

    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url=pg_dsn,
        auction_database_schema=scratch_schema,
        auction_grades="advanced",
        auction_fee_bps=550,
    )
    service = build_auction_service(cfg, store=store)
    try:
        service.apply_schema()
        assert service.tick(budget_seconds=40.0).error_count == 0
        pool = service.book_pool
        assert pool is not None

        # 1. Solo failure is caught, logged without error text, and order remains NEW.
        sentinel_msg = "solo-db-message-never-log"

        class _ExplodingInstantBook:
            def __getattr__(self, name: str) -> Any:
                return getattr(service.book, name)

            def fill_instant(
                self,
                order_id: str,
                *,
                index_level: int | None = None,
                expire_only: bool = False,
            ) -> Any:
                _ = (order_id, index_level, expire_only)
                raise RuntimeError(sentinel_msg)

        desk_fail = GatewayDesk(
            book=_ExplodingInstantBook(),  # type: ignore[arg-type]
            pool=pool,
            apply_ledger=service.worker.apply,  # type: ignore[attr-defined]
            index_level=service.index_level,
            grades=service.grades,
            fee_bps=service.fee_bps,
            require_verified=service.fence.require_verified,
            rounds_paused=service.fence.paused,
        )
        with caplog.at_level(logging.ERROR, logger="trusted_router.token_auction.gateway_desk"):
            reg_fail = desk_fail.register_order(
                order_id="ord-inst-fail",
                batch_id="batch-inst-fail",
                owner=buyer_id,
                api_key_hash="k-fail",
                grade="advanced",
                limit_bps=10_000,
                lifetime_seconds=60,
                on_deadline=OnDeadline.SPOT,
                requests=[(1_000, 100)],
                instant=True,
            )
        assert reg_fail.created is True
        assert reg_fail.order.state == OrderState(OrderStatus.NEW, 1, 1, 0, 0)
        instant_logs = [
            rec.getMessage()
            for rec in caplog.records
            if "auction_desk.instant_failed" in rec.getMessage()
        ]
        assert instant_logs == [
            "auction_desk.instant_failed order_id=ord-inst-fail error_type=RuntimeError"
        ]
        assert all(sentinel_msg not in rec.getMessage() for rec in caplog.records)

        # 2. Order still pending_new (hold did not land yet): fill_instant is not called at all.
        instant_calls: list[str] = []

        class _SpyInstantBook:
            def __getattr__(self, name: str) -> Any:
                return getattr(service.book, name)

            def fill_instant(
                self,
                order_id: str,
                *,
                index_level: int | None = None,
                expire_only: bool = False,
            ) -> Any:
                instant_calls.append(order_id)
                return service.book.fill_instant(
                    order_id, index_level=index_level, expire_only=expire_only
                )

        desk_pending = GatewayDesk(
            book=_SpyInstantBook(),  # type: ignore[arg-type]
            pool=pool,
            apply_ledger=lambda _oid: None,
            index_level=service.index_level,
            grades=service.grades,
            fee_bps=service.fee_bps,
            require_verified=service.fence.require_verified,
            rounds_paused=service.fence.paused,
        )
        reg_pending = desk_pending.register_order(
            order_id="ord-inst-pending",
            batch_id="batch-inst-pending",
            owner=buyer_id,
            api_key_hash="k-pending",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=60,
            on_deadline=OnDeadline.SPOT,
            requests=[(1_000, 100)],
            instant=True,
        )
        assert reg_pending.created is True
        assert reg_pending.order.state.status is OrderStatus.PENDING_NEW
        assert instant_calls == []

        # 3. Non-bool instant argument is rejected.
        with pytest.raises(RuleError, match="boolean"):
            desk_pending.register_order(
                order_id="ord-inst-bad",
                batch_id="batch-inst-bad",
                owner=buyer_id,
                api_key_hash="k-bad",
                grade="advanced",
                limit_bps=10_000,
                lifetime_seconds=60,
                on_deadline=OnDeadline.SPOT,
                requests=[(1_000, 100)],
                instant=1,  # type: ignore[arg-type]
            )
    finally:
        service.close()


def test_pg_desk_instant_respects_pause_switch_and_require_verified_on_replay(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """(A2) Paused rounds and unreadable pause switch end Instant orders unfilled with exact log
    lines; replay with instant=True checks require_verified and skips when unverified/stopped/missing;
    not paused runs the solo round as before."""
    index_level = 133_000_000
    monkeypatch.setattr(service_mod.AuctionService, "index_level", lambda _self, _g: index_level)

    store = InMemoryStore()
    buyer_user = store.ensure_user("u-a2-buyer", "a2-buyer@example.com")
    buyer_ws = store.create_workspace(
        str(buyer_user.id), "a2-buyer-ws", trial_credit_microdollars=0
    )
    buyer_id = str(buyer_ws.id)
    assert store.credit_workspace_once(buyer_id, 50_000_000, "seed-a2-buyer") is True

    seller_user = store.ensure_user("u-a2-seller", "a2-seller@example.com")
    seller_ws = store.create_workspace(
        str(seller_user.id), "a2-seller-ws", trial_credit_microdollars=0
    )
    seller_id = str(seller_ws.id)

    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url=pg_dsn,
        auction_database_schema=scratch_schema,
        auction_grades="advanced",
        auction_fee_bps=550,
    )
    service = build_auction_service(cfg, store=store)
    try:
        service.apply_schema()
        assert service.tick(budget_seconds=40.0).error_count == 0

        offer_price = pricing.price_at(index_level, 5_000)
        buyer_limit = ceiling_price(index_level, 10_000)
        assert buyer_limit > offer_price
        service.book.place_offer(
            offer_id="off-a2",
            grade="advanced",
            owner=seller_id,
            provider="tinfoil",
            model="m/a2",
            limit_price=offer_price,
            max_concurrency=5,
        )
        service.book.resume_offer("off-a2")

        def _clear_count() -> int:
            with service.book_pool.connection() as conn:
                row = conn.execute("SELECT count(*) FROM auction_clears").fetchone()
                assert row is not None
                return int(row[0])

        def _desk_logs() -> list[str]:
            return [
                rec.getMessage()
                for rec in caplog.records
                if rec.name == "trusted_router.token_auction.gateway_desk"
            ]

        # Record the clear count after the initial tick (1 scheduled clear).
        clears_base = _clear_count()
        desk = desk_for(service)

        # 1. Paused, first call: no clear row, no grant, order "expired", release written and applied,
        # exact log line `auction_desk.instant_skipped order_id=... reason=paused`.
        store.put_pool_rounds_paused(True)
        bal_before_paused = live_credit_summary(buyer_id, store=store)
        assert bal_before_paused is not None
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="trusted_router.token_auction.gateway_desk"):
            reg_paused = desk.register_order(
                order_id="ord-a2-paused",
                batch_id="batch-a2-paused",
                owner=buyer_id,
                api_key_hash="k-a2",
                grade="advanced",
                limit_bps=10_000,
                lifetime_seconds=60,
                on_deadline=OnDeadline.SPOT,
                requests=[(1_000, 100)],
                instant=True,
            )
        assert reg_paused.created is True
        assert reg_paused.order.state == OrderState(OrderStatus.EXPIRED, 1, 0, 0, 0)
        assert _clear_count() == clears_base
        assert service.book.list_order_grants("ord-a2-paused") == ()
        assert [r.kind for r in service.book.list_order_outbox("ord-a2-paused")] == [
            OutboxKind.HOLD,
            OutboxKind.RELEASE,
        ]
        bal_after_paused = live_credit_summary(buyer_id, store=store)
        assert bal_after_paused is not None
        assert bal_after_paused["available"] == bal_before_paused["available"]
        assert _desk_logs() == [
            "auction_desk.instant_skipped order_id=ord-a2-paused reason=paused"
        ]
        off_after_paused = service.book.get_offer("off-a2")
        assert off_after_paused is not None and off_after_paused.in_flight == 0

        # 2. Pause unreadable (credit store raises): no clear row, no grant, order "expired",
        # release written and applied, exact log line with error_type and no secret text.
        sentinel_err = "pause-store-detail-never-log"

        def _fail_pause_read() -> bool:
            raise ConnectionError(sentinel_err)

        bal_before_unreadable = live_credit_summary(buyer_id, store=store)
        assert bal_before_unreadable is not None
        caplog.clear()
        with monkeypatch.context() as mp:
            mp.setattr(store, "get_pool_rounds_paused", _fail_pause_read)
            with caplog.at_level(logging.WARNING, logger="trusted_router.token_auction.gateway_desk"):
                reg_unreadable = desk.register_order(
                    order_id="ord-a2-unreadable",
                    batch_id="batch-a2-unreadable",
                    owner=buyer_id,
                    api_key_hash="k-a2",
                    grade="advanced",
                    limit_bps=10_000,
                    lifetime_seconds=60,
                    on_deadline=OnDeadline.SPOT,
                    requests=[(1_000, 100)],
                    instant=True,
                )
        assert reg_unreadable.created is True
        assert reg_unreadable.order.state == OrderState(OrderStatus.EXPIRED, 1, 0, 0, 0)
        assert _clear_count() == clears_base
        assert service.book.list_order_grants("ord-a2-unreadable") == ()
        assert [r.kind for r in service.book.list_order_outbox("ord-a2-unreadable")] == [
            OutboxKind.HOLD,
            OutboxKind.RELEASE,
        ]
        bal_after_unreadable = live_credit_summary(buyer_id, store=store)
        assert bal_after_unreadable is not None
        assert bal_after_unreadable["available"] == bal_before_unreadable["available"]
        assert _desk_logs() == [
            "auction_desk.instant_skipped order_id=ord-a2-unreadable "
            "reason=pause_unreadable error_type=ConnectionError"
        ]
        assert all(sentinel_err not in rec.getMessage() for rec in caplog.records)

        # 3. Replay with instant=True while require_verified raises BookStopped:
        # no solo round runs, order stays untouched (NEW), exact log line for each reason.
        store.put_pool_rounds_paused(False)
        reg_open = desk.register_order(
            order_id="ord-a2-replay",
            batch_id="batch-a2-replay",
            owner=buyer_id,
            api_key_hash="k-a2",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=60,
            on_deadline=OnDeadline.SPOT,
            requests=[(1_000, 100)],
            instant=False,
        )
        assert reg_open.order.state == OrderState(OrderStatus.NEW, 1, 1, 0, 0)

        # First test real unverified database state (verified_at expired > 10 minutes ago).
        with service.book_pool.connection() as conn, conn.transaction():
            conn.execute(
                "UPDATE auction_fence SET verified_at = clock_timestamp() - interval '15 minutes'"
            )
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="trusted_router.token_auction.gateway_desk"):
            replay_unverified = desk.register_order(
                order_id="ord-a2-replay",
                batch_id="batch-a2-replay",
                owner=buyer_id,
                api_key_hash="k-a2",
                grade="advanced",
                limit_bps=10_000,
                lifetime_seconds=60,
                on_deadline=OnDeadline.SPOT,
                requests=[(1_000, 100)],
                instant=True,
            )
        assert replay_unverified.created is False
        assert replay_unverified.order == reg_open.order
        assert _clear_count() == clears_base
        assert service.book.list_order_grants("ord-a2-replay") == ()
        assert _desk_logs() == [
            "auction_desk.instant_skipped order_id=ord-a2-replay reason=unverified"
        ]

        # Also test stopped and missing reasons carried by BookStopped from require_verified.
        for reason in ("stopped", "missing"):
            def _raise_reason(r: str = reason) -> None:
                raise BookStopped(r)

            desk_reason = GatewayDesk(
                book=service.book,
                pool=service.book_pool,
                apply_ledger=service.worker.apply,  # type: ignore[attr-defined]
                index_level=service.index_level,
                grades=service.grades,
                fee_bps=service.fee_bps,
                require_verified=_raise_reason,
                rounds_paused=service.fence.paused,
            )
            caplog.clear()
            with caplog.at_level(logging.WARNING, logger="trusted_router.token_auction.gateway_desk"):
                replay_res = desk_reason.register_order(
                    order_id="ord-a2-replay",
                    batch_id="batch-a2-replay",
                    owner=buyer_id,
                    api_key_hash="k-a2",
                    grade="advanced",
                    limit_bps=10_000,
                    lifetime_seconds=60,
                    on_deadline=OnDeadline.SPOT,
                    requests=[(1_000, 100)],
                    instant=True,
                )
            assert replay_res.order == reg_open.order
            assert _desk_logs() == [
                f"auction_desk.instant_skipped order_id=ord-a2-replay reason={reason}"
            ]

        # 4. Not paused and verified: solo round runs as before and matches.
        with service.book_pool.connection() as conn, conn.transaction():
            conn.execute("UPDATE auction_fence SET verified_at = clock_timestamp()")
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="trusted_router.token_auction.gateway_desk"):
            reg_ok = desk.register_order(
                order_id="ord-a2-ok",
                batch_id="batch-a2-ok",
                owner=buyer_id,
                api_key_hash="k-a2",
                grade="advanced",
                limit_bps=10_000,
                lifetime_seconds=60,
                on_deadline=OnDeadline.SPOT,
                requests=[(1_000, 100)],
                instant=True,
            )
        assert reg_ok.created is True
        assert reg_ok.order.state == OrderState(OrderStatus.EXPIRED, 1, 0, 1, 0)
        assert reg_ok.order.state.closed == 0
        assert _clear_count() == clears_base + 1
        grants_ok = service.book.list_order_grants("ord-a2-ok")
        assert len(grants_ok) == 1 and grants_ok[0].price == buyer_limit
        assert _desk_logs() == []
    finally:
        service.close()


def test_pg_desk_instant_lock_timeout_logs_conflict_and_leaves_order_resting(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """(A4) When fill_instant hits its lock_timeout against a held offer lock, the desk logs
    auction_desk.instant_failed ... error_type=ConflictError and returns the resting NEW order."""
    from trusted_router.token_auction import book as book_mod

    index_level = 133_000_000
    monkeypatch.setattr(service_mod.AuctionService, "index_level", lambda _self, _g: index_level)

    store = InMemoryStore()
    buyer_user = store.ensure_user("u-a4-buyer", "a4-buyer@example.com")
    buyer_ws = store.create_workspace(
        str(buyer_user.id), "a4-buyer-ws", trial_credit_microdollars=0
    )
    buyer_id = str(buyer_ws.id)
    assert store.credit_workspace_once(buyer_id, 50_000_000, "seed-a4-buyer") is True

    seller_user = store.ensure_user("u-a4-seller", "a4-seller@example.com")
    seller_ws = store.create_workspace(
        str(seller_user.id), "a4-seller-ws", trial_credit_microdollars=0
    )
    seller_id = str(seller_ws.id)

    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url=pg_dsn,
        auction_database_schema=scratch_schema,
        auction_grades="advanced",
        auction_fee_bps=550,
    )
    service = build_auction_service(cfg, store=store)
    try:
        service.apply_schema()
        assert service.tick(budget_seconds=40.0).error_count == 0
        service.book.place_offer(
            offer_id="off-a4-held",
            grade="advanced",
            owner=seller_id,
            provider="tinfoil",
            model="m/a4",
            limit_price=pricing.price_at(index_level, 5_000),
            max_concurrency=5,
        )
        service.book.resume_offer("off-a4-held")
        desk = desk_for(service)

        with psycopg.connect(
            pg_dsn,
            autocommit=False,
            options=f"-c search_path={scratch_schema}",
        ) as holder:
            holder.execute(
                "SELECT 1 FROM auction_offers WHERE offer_id = 'off-a4-held' FOR NO KEY UPDATE"
            )
            try:
                caplog.clear()
                with monkeypatch.context() as mp:
                    mp.setattr(book_mod, "INSTANT_LOCK_TIMEOUT_MS", 100)
                    with caplog.at_level(
                        logging.ERROR, logger="trusted_router.token_auction.gateway_desk"
                    ):
                        reg = desk.register_order(
                            order_id="ord-a4-busy",
                            batch_id="batch-a4-busy",
                            owner=buyer_id,
                            api_key_hash="k-a4",
                            grade="advanced",
                            limit_bps=10_000,
                            lifetime_seconds=60,
                            on_deadline=OnDeadline.SPOT,
                            requests=[(1_000, 100)],
                            instant=True,
                        )
            finally:
                holder.rollback()

        assert reg.created is True
        assert reg.order.state == OrderState(OrderStatus.NEW, 1, 1, 0, 0)
        assert service.book.list_order_grants("ord-a4-busy") == ()
        instant_logs = [
            rec.getMessage()
            for rec in caplog.records
            if "auction_desk.instant_failed" in rec.getMessage()
        ]
        assert instant_logs == [
            "auction_desk.instant_failed order_id=ord-a4-busy error_type=ConflictError"
        ]
    finally:
        service.close()


def test_pg_desk_replay_resting_order_with_instant_true_runs_solo_round_and_ends_order(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """(A5) Replaying an ordinary resting order (registered without instant) with instant=True
    runs a solo round and ends the order, because instant is not stored on the order row."""
    index_level = 133_000_000
    monkeypatch.setattr(service_mod.AuctionService, "index_level", lambda _self, _g: index_level)

    store = InMemoryStore()
    buyer_user = store.ensure_user("u-a5-buyer", "a5-buyer@example.com")
    buyer_ws = store.create_workspace(
        str(buyer_user.id), "a5-buyer-ws", trial_credit_microdollars=0
    )
    buyer_id = str(buyer_ws.id)
    assert store.credit_workspace_once(buyer_id, 50_000_000, "seed-a5-buyer") is True

    seller_user = store.ensure_user("u-a5-seller", "a5-seller@example.com")
    seller_ws = store.create_workspace(
        str(seller_user.id), "a5-seller-ws", trial_credit_microdollars=0
    )
    seller_id = str(seller_ws.id)

    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url=pg_dsn,
        auction_database_schema=scratch_schema,
        auction_grades="advanced",
        auction_fee_bps=550,
    )
    service = build_auction_service(cfg, store=store)
    try:
        service.apply_schema()
        assert service.tick(budget_seconds=40.0).error_count == 0

        offer_price = pricing.price_at(index_level, 5_000)
        buyer_limit = ceiling_price(index_level, 10_000)
        service.book.place_offer(
            offer_id="off-a5",
            grade="advanced",
            owner=seller_id,
            provider="tinfoil",
            model="m/a5",
            limit_price=offer_price,
            max_concurrency=2,
        )
        service.book.resume_offer("off-a5")
        desk = desk_for(service)

        # 1. Register an ordinary resting order (instant=False): stays NEW with no grants.
        reg_rest = desk.register_order(
            order_id="ord-a5-rest",
            batch_id="batch-a5-rest",
            owner=buyer_id,
            api_key_hash="k-a5",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
            requests=[(1_000, 100), (1_000, 100)],
            instant=False,
        )
        assert reg_rest.created is True
        assert reg_rest.order.state == OrderState(OrderStatus.NEW, 2, 2, 0, 0)
        assert service.book.list_order_grants("ord-a5-rest") == ()
        off_before = service.book.get_offer("off-a5")
        assert off_before is not None and off_before.in_flight == 0

        # 2. Replay the exact same order with instant=True: runs a solo round and ends the order.
        reg_replay_instant = desk.register_order(
            order_id="ord-a5-rest",
            batch_id="batch-a5-rest",
            owner=buyer_id,
            api_key_hash="k-a5",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
            requests=[(1_000, 100), (1_000, 100)],
            instant=True,
        )
        assert reg_replay_instant.created is False
        assert reg_replay_instant.order.state == OrderState(OrderStatus.EXPIRED, 2, 0, 2, 0)
        assert reg_replay_instant.order.state.closed == 0
        grants = service.book.list_order_grants("ord-a5-rest")
        assert len(grants) == 1
        assert grants[0].quantity == 2
        assert grants[0].price == buyer_limit
        off_after = service.book.get_offer("off-a5")
        assert off_after is not None and off_after.in_flight == 2

        with service.book_pool.connection() as conn:
            solo_ev = conn.execute(
                "SELECT detail FROM auction_events WHERE kind = 'round_cleared' AND clear_id = %s",
                [grants[0].clear_id],
            ).fetchone()
        assert solo_ev is not None and solo_ev[0]["solo"] is True

        # 3. Same replay when no capacity is left: ends expired and releases hold immediately.
        bal_before = live_credit_summary(buyer_id, store=store)
        assert bal_before is not None
        reg_rest_2 = desk.register_order(
            order_id="ord-a5-rest-empty",
            batch_id="batch-a5-rest-empty",
            owner=buyer_id,
            api_key_hash="k-a5",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
            requests=[(1_000, 100)],
            instant=False,
        )
        assert reg_rest_2.created is True
        assert reg_rest_2.order.state == OrderState(OrderStatus.NEW, 1, 1, 0, 0)
        bal_held = live_credit_summary(buyer_id, store=store)
        assert bal_held is not None and bal_held["available"] < bal_before["available"]

        reg_replay_empty = desk.register_order(
            order_id="ord-a5-rest-empty",
            batch_id="batch-a5-rest-empty",
            owner=buyer_id,
            api_key_hash="k-a5",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
            requests=[(1_000, 100)],
            instant=True,
        )
        assert reg_replay_empty.created is False
        assert reg_replay_empty.order.state == OrderState(OrderStatus.EXPIRED, 1, 0, 0, 0)
        assert service.book.list_order_grants("ord-a5-rest-empty") == ()
        bal_after = live_credit_summary(buyer_id, store=store)
        assert bal_after is not None and bal_after["available"] == bal_before["available"]
    finally:
        service.close()


def test_pg_desk_marks_instant_orders_and_releases_one_another_calls_step_ended(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The desk places an Instant order with its mark and an ordinary one
    without. Instant order "first" rests because its own step failed. Instant
    order "second" is read open by its call, but before that call's step runs,
    the step of "first" runs (a retry, say) and matches both: "first" outbids it
    for the one slot, and "second" is ended unmatched. The step of "second" then
    finds it ended (ran is false); the desk applies its release all the same."""
    index_level = 133_000_000
    monkeypatch.setattr(service_mod.AuctionService, "index_level", lambda _self, _g: index_level)
    store = InMemoryStore()
    buyer_user = store.ensure_user("u-mark-buyer", "mark-buyer@example.com")
    buyer_ws = store.create_workspace(str(buyer_user.id), "mark-buyer-ws", trial_credit_microdollars=0)
    buyer_id = str(buyer_ws.id)
    assert store.credit_workspace_once(buyer_id, 50_000_000, "seed-mark-buyer") is True
    seller_user = store.ensure_user("u-mark-seller", "mark-seller@example.com")
    seller_ws = store.create_workspace(str(seller_user.id), "mark-seller-ws", trial_credit_microdollars=0)
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url=pg_dsn,
        auction_database_schema=scratch_schema,
        auction_grades="advanced",
        auction_fee_bps=550,
    )
    service = build_auction_service(cfg, store=store)
    try:
        service.apply_schema()
        assert service.tick(budget_seconds=40.0).error_count == 0
        service.book.place_offer(
            offer_id="off-mark",
            grade="advanced",
            owner=str(seller_ws.id),
            provider="tinfoil",
            model="m/mark",
            limit_price=pricing.price_at(index_level, 5_000),
            max_concurrency=1,
        )
        service.book.resume_offer("off-mark")
        desk = desk_for(service)
        real_fill_instant = service.book.fill_instant

        def _register(order_id: str, *, instant: bool, limit_bps: int) -> Order:
            return desk.register_order(
                order_id=order_id,
                batch_id=f"batch-{order_id}",
                owner=buyer_id,
                api_key_hash="k-mark",
                grade="advanced",
                limit_bps=limit_bps,
                lifetime_seconds=60,
                on_deadline=OnDeadline.SPOT,
                requests=[(1_000, 100)],
                instant=instant,
            ).order

        plain = _register("plain", instant=False, limit_bps=6_000)
        assert plain.state.status is OrderStatus.NEW

        def _fail(order_id: str, **_kwargs: Any) -> Any:
            raise ConflictError(f"order {order_id!r} timed out waiting for a lock")

        monkeypatch.setattr(service.book, "fill_instant", _fail)
        first = _register("first", instant=True, limit_bps=10_000)
        assert first.state.status is OrderStatus.NEW

        def _first_step_runs_before(order_id: str, **kwargs: Any) -> Any:
            assert order_id == "second"
            retried = real_fill_instant("first", **kwargs)
            assert [o.order_id for o in retried.others] == ["second"]
            return real_fill_instant(order_id, **kwargs)

        monkeypatch.setattr(service.book, "fill_instant", _first_step_runs_before)
        second = _register("second", instant=True, limit_bps=9_000)
        assert second.state == OrderState(OrderStatus.EXPIRED, 1, 0, 0, 0)
        outbox = service.book.list_order_outbox("second")
        assert [row.kind for row in outbox] == [OutboxKind.HOLD, OutboxKind.RELEASE]
        assert all(row.applied_at is not None for row in outbox)

        with psycopg.connect(pg_dsn, options=f"-c search_path={scratch_schema}") as conn:
            marks = dict(
                conn.execute("SELECT order_id, instant FROM auction_orders").fetchall()
            )
        assert marks == {"plain": False, "first": True, "second": True}
        ended_first = service.book.get_order("first")
        assert ended_first is not None and ended_first.state.status is OrderStatus.EXPIRED
        assert [g.offer_id for g in service.book.list_order_grants("first")] == ["off-mark"]
    finally:
        service.close()


def test_pg_desk_releases_an_instant_order_another_step_ended_right_after_its_hold(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Instant order "first" rests because its own step failed. Right after the
    desk applies the hold of Instant order "second", and before it reads the
    order again, the step of "first" runs and matches both: "first" takes the
    one slot, and "second" is ended unmatched. The desk's read finds "second"
    ended, so it runs no step for it, but applies its release at once."""
    index_level = 133_000_000
    monkeypatch.setattr(service_mod.AuctionService, "index_level", lambda _self, _g: index_level)
    store = InMemoryStore()
    buyer_user = store.ensure_user("u-gap-buyer", "gap-buyer@example.com")
    buyer_ws = store.create_workspace(str(buyer_user.id), "gap-buyer-ws", trial_credit_microdollars=0)
    buyer_id = str(buyer_ws.id)
    assert store.credit_workspace_once(buyer_id, 50_000_000, "seed-gap-buyer") is True
    seller_user = store.ensure_user("u-gap-seller", "gap-seller@example.com")
    seller_ws = store.create_workspace(str(seller_user.id), "gap-seller-ws", trial_credit_microdollars=0)
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url=pg_dsn,
        auction_database_schema=scratch_schema,
        auction_grades="advanced",
        auction_fee_bps=550,
    )
    service = build_auction_service(cfg, store=store)
    try:
        service.apply_schema()
        assert service.tick(budget_seconds=40.0).error_count == 0
        service.book.place_offer(
            offer_id="off-gap",
            grade="advanced",
            owner=str(seller_ws.id),
            provider="tinfoil",
            model="m/gap",
            limit_price=pricing.price_at(index_level, 5_000),
            max_concurrency=1,
        )
        service.book.resume_offer("off-gap")
        real_desk = desk_for(service)
        real_fill_instant = service.book.fill_instant
        applied: list[str] = []

        def _apply(order_id: str) -> object:
            applied.append(order_id)
            result = real_desk._apply_ledger(order_id)
            if applied == ["first", "second"]:
                retried = real_fill_instant("first", index_level=index_level)
                assert [o.order_id for o in retried.others] == ["second"]
            return result

        desk = GatewayDesk(
            book=service.book,
            pool=service.book_pool,
            apply_ledger=_apply,
            index_level=service.index_level,
            grades=service.grades,
            fee_bps=service.fee_bps,
        )

        def _register(order_id: str, *, limit_bps: int) -> Order:
            return desk.register_order(
                order_id=order_id,
                batch_id=f"batch-{order_id}",
                owner=buyer_id,
                api_key_hash="k-gap",
                grade="advanced",
                limit_bps=limit_bps,
                lifetime_seconds=60,
                on_deadline=OnDeadline.SPOT,
                requests=[(1_000, 100)],
                instant=True,
            ).order

        def _fail(order_id: str, **_kwargs: Any) -> Any:
            raise ConflictError(f"order {order_id!r} timed out waiting for a lock")

        monkeypatch.setattr(service.book, "fill_instant", _fail)
        first = _register("first", limit_bps=10_000)
        assert first.state.status is OrderStatus.NEW

        steps: list[str] = []

        def _no_step_for_second(order_id: str, **_kwargs: Any) -> Any:
            steps.append(order_id)
            raise AssertionError("the desk ran a step for an order already ended")

        monkeypatch.setattr(service.book, "fill_instant", _no_step_for_second)
        second = _register("second", limit_bps=9_000)
        assert steps == []
        assert second.state == OrderState(OrderStatus.EXPIRED, 1, 0, 0, 0)
        assert applied == ["first", "second", "second"]
        outbox = service.book.list_order_outbox("second")
        assert [row.kind for row in outbox] == [OutboxKind.HOLD, OutboxKind.RELEASE]
        assert all(row.applied_at is not None for row in outbox)
        assert [g.offer_id for g in service.book.list_order_grants("first")] == ["off-gap"]
    finally:
        service.close()


def test_pg_desk_instant_needs_spot_new_order_refused_and_cancel_replay_gets_no_solo_round(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A new Instant order choosing "cancel" is refused before anything is
    placed or held: a missed solo round would then cost nothing, so it could
    probe the book's prices for free. A replay with instant=True of an order
    already placed with "cancel" leaves it resting with no solo round. An
    Instant order choosing "spot" trades, as a control."""
    index_level = 133_000_000
    monkeypatch.setattr(service_mod.AuctionService, "index_level", lambda _self, _g: index_level)

    store = InMemoryStore()
    buyer_user = store.ensure_user("u-spot-buyer", "spot-buyer@example.com")
    buyer_ws = store.create_workspace(str(buyer_user.id), "spot-buyer-ws", trial_credit_microdollars=0)
    buyer_id = str(buyer_ws.id)
    assert store.credit_workspace_once(buyer_id, 50_000_000, "seed-spot-buyer") is True
    seller_user = store.ensure_user("u-spot-seller", "spot-seller@example.com")
    seller_ws = store.create_workspace(str(seller_user.id), "spot-seller-ws", trial_credit_microdollars=0)

    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url=pg_dsn,
        auction_database_schema=scratch_schema,
        auction_grades="advanced",
        auction_fee_bps=550,
    )
    service = build_auction_service(cfg, store=store)
    try:
        service.apply_schema()
        assert service.tick(budget_seconds=40.0).error_count == 0
        service.book.place_offer(
            offer_id="off-spot",
            grade="advanced",
            owner=str(seller_ws.id),
            provider="tinfoil",
            model="m/spot",
            limit_price=pricing.price_at(index_level, 5_000),
            max_concurrency=4,
        )
        service.book.resume_offer("off-spot")
        desk = desk_for(service)
        balance_before = live_credit_summary(buyer_id, store=store)
        assert balance_before is not None

        def register(order_id: str, on_deadline: OnDeadline, *, instant: bool) -> Any:
            return desk.register_order(
                order_id=order_id,
                batch_id=f"batch-{order_id}",
                owner=buyer_id,
                api_key_hash="k-spot",
                grade="advanced",
                limit_bps=10_000,
                lifetime_seconds=3600,
                on_deadline=on_deadline,
                requests=[(1_000, 100)],
                instant=instant,
            )

        with pytest.raises(RuleError) as refused:
            register("ord-instant-cancel", OnDeadline.CANCEL, instant=True)
        assert str(refused.value) == INSTANT_NEEDS_SPOT_MESSAGE
        assert service.book.get_order("ord-instant-cancel") is None
        assert service.book.list_order_outbox("ord-instant-cancel") == ()
        assert live_credit_summary(buyer_id, store=store) == balance_before

        resting = register("ord-cancel", OnDeadline.CANCEL, instant=False)
        assert resting.created is True
        assert resting.order.state == OrderState(OrderStatus.NEW, 1, 1, 0, 0)
        replay = register("ord-cancel", OnDeadline.CANCEL, instant=True)
        assert replay.created is False
        assert replay.order.state == OrderState(OrderStatus.NEW, 1, 1, 0, 0)
        assert service.book.list_order_grants("ord-cancel") == ()

        spot = register("ord-instant-spot", OnDeadline.SPOT, instant=True)
        assert spot.order.state == OrderState(OrderStatus.EXPIRED, 1, 0, 1, 0)
        assert len(service.book.list_order_grants("ord-instant-spot")) == 1
    finally:
        service.close()


def test_pg_desk_instant_ends_an_order_the_round_filled_whole_before_the_solo_step(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The minute's round can match an Instant order whole between its hold and the solo step.
    The registering call then ends the order all the same, so that returned work cannot rest."""
    index_level = 133_000_000
    monkeypatch.setattr(service_mod.AuctionService, "index_level", lambda _self, _g: index_level)

    store = InMemoryStore()
    buyer_user = store.ensure_user("u-whole-buyer", "whole-buyer@example.com")
    buyer_ws = store.create_workspace(
        str(buyer_user.id), "whole-buyer-ws", trial_credit_microdollars=0
    )
    buyer_id = str(buyer_ws.id)
    assert store.credit_workspace_once(buyer_id, 50_000_000, "seed-whole-buyer") is True

    seller_user = store.ensure_user("u-whole-seller", "whole-seller@example.com")
    seller_ws = store.create_workspace(
        str(seller_user.id), "whole-seller-ws", trial_credit_microdollars=0
    )
    seller_id = str(seller_ws.id)

    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url=pg_dsn,
        auction_database_schema=scratch_schema,
        auction_grades="advanced",
        auction_fee_bps=550,
    )
    service = build_auction_service(cfg, store=store)
    try:
        service.apply_schema()
        assert service.tick(budget_seconds=40.0).error_count == 0

        offer_price = pricing.price_at(index_level, 5_000)
        buyer_limit = ceiling_price(index_level, 10_000)
        service.book.place_offer(
            offer_id="off-whole",
            grade="advanced",
            owner=seller_id,
            provider="tinfoil",
            model="m/whole",
            limit_price=offer_price,
            max_concurrency=2,
        )
        service.book.resume_offer("off-whole")
        desk = desk_for(service)

        # The order is placed and held, and rests (this stands for the registering call up to
        # its hold; the flag is not stored, so the call below is the same call's solo step).
        placed = desk.register_order(
            order_id="ord-whole",
            batch_id="batch-whole",
            owner=buyer_id,
            api_key_hash="k-whole",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=60,
            on_deadline=OnDeadline.SPOT,
            requests=[(1_000, 100), (1_000, 100)],
            instant=False,
        )
        assert placed.order.state == OrderState(OrderStatus.NEW, 2, 2, 0, 0)

        # The minute's round lands first and matches the whole order at the round's price.
        scheduled = service.book.run_round("advanced", index_level=index_level)
        assert [(g.offer_id, g.quantity) for g in scheduled.grants] == [("off-whole", 2)]
        assert offer_price <= scheduled.grants[0].price <= buyer_limit
        filled = service.book.get_order("ord-whole")
        assert filled is not None
        assert filled.state == OrderState(OrderStatus.FILLED, 2, 0, 2, 0)

        # The solo step finds nothing open. It still ends the order.
        registered = desk.register_order(
            order_id="ord-whole",
            batch_id="batch-whole",
            owner=buyer_id,
            api_key_hash="k-whole",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=60,
            on_deadline=OnDeadline.SPOT,
            requests=[(1_000, 100), (1_000, 100)],
            instant=True,
        )
        assert registered.created is False
        assert registered.order.state == OrderState(OrderStatus.EXPIRED, 2, 0, 2, 0)
        assert registered.order.state.closed == 0
        grants = service.book.list_order_grants("ord-whole")
        assert [(g.offer_id, g.quantity, g.price) for g in grants] == [
            ("off-whole", 2, scheduled.grants[0].price)
        ]

        # The provider delivers nothing: the work is closed and the whole hold comes back.
        bal_held = live_credit_summary(buyer_id, store=store)
        claimed = service.book.claim_grants("gw-1", limit=5, lease_seconds=300, order_id="ord-whole")
        assert len(claimed) == 1
        service.book.settle_grant(
            claimed[0].grant_id,
            "gw-1",
            delivered_quantity=0,
            input_tokens=0,
            output_tokens=0,
            fee_bps=550,
        )
        ended = service.book.get_order("ord-whole")
        assert ended is not None
        assert ended.state == OrderState(OrderStatus.EXPIRED, 2, 0, 0, 0)
        assert service.tick(budget_seconds=40.0).error_count == 0
        bal_after = live_credit_summary(buyer_id, store=store)
        assert bal_held is not None and bal_after is not None
        assert bal_after["available"] > bal_held["available"]
        still_ended = service.book.get_order("ord-whole")
        assert still_ended is not None
        assert still_ended.state == OrderState(OrderStatus.EXPIRED, 2, 0, 0, 0)
        assert len(service.book.list_order_grants("ord-whole")) == 1
    finally:
        service.close()


def test_pg_desk_instant_verification_error_leaves_the_order_and_no_pause_switch_means_not_paused(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Two branches of the Instant step. When the verification check raises something other
    than a closed book, the solo step is skipped, the pause switch is not asked, and the order
    is left as it is. A desk built without a pause switch treats rounds as not paused."""
    index_level = 133_000_000
    monkeypatch.setattr(service_mod.AuctionService, "index_level", lambda _self, _g: index_level)

    store = InMemoryStore()
    buyer_user = store.ensure_user("u-verr-buyer", "verr-buyer@example.com")
    buyer_ws = store.create_workspace(
        str(buyer_user.id), "verr-buyer-ws", trial_credit_microdollars=0
    )
    buyer_id = str(buyer_ws.id)
    assert store.credit_workspace_once(buyer_id, 50_000_000, "seed-verr-buyer") is True

    seller_user = store.ensure_user("u-verr-seller", "verr-seller@example.com")
    seller_ws = store.create_workspace(
        str(seller_user.id), "verr-seller-ws", trial_credit_microdollars=0
    )
    seller_id = str(seller_ws.id)

    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url=pg_dsn,
        auction_database_schema=scratch_schema,
        auction_grades="advanced",
        auction_fee_bps=550,
    )
    service = build_auction_service(cfg, store=store)
    try:
        service.apply_schema()
        assert service.tick(budget_seconds=40.0).error_count == 0

        offer_price = pricing.price_at(index_level, 5_000)
        buyer_limit = ceiling_price(index_level, 10_000)
        service.book.place_offer(
            offer_id="off-verr",
            grade="advanced",
            owner=seller_id,
            provider="tinfoil",
            model="m/verr",
            limit_price=offer_price,
            max_concurrency=2,
        )
        service.book.resume_offer("off-verr")
        assert buyer_limit > offer_price

        # 1. The verification check passes while the order is placed and funded,
        #    and raises an unexpected error when the Instant step asks: by then
        #    the order is funded and reads "new".
        verified_calls = {"n": 0, "raised": 0}

        def _verified_then_error() -> None:
            verified_calls["n"] += 1
            placed = service.book.get_order("ord-verr")
            if placed is not None and placed.state.status is OrderStatus.NEW:
                verified_calls["raised"] += 1
                raise RuntimeError("verification backend unavailable")
            service.fence.require_verified()

        paused_calls = {"n": 0}

        def _paused() -> bool:
            paused_calls["n"] += 1
            return True

        desk_err = GatewayDesk(
            book=service.book,
            pool=service.book_pool,
            apply_ledger=service.worker.apply,  # type: ignore[attr-defined]
            index_level=service.index_level,
            grades=service.grades,
            fee_bps=service.fee_bps,
            require_verified=_verified_then_error,
            rounds_paused=_paused,
        )
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="trusted_router.token_auction.gateway_desk"):
            left = desk_err.register_order(
                order_id="ord-verr",
                batch_id="batch-verr",
                owner=buyer_id,
                api_key_hash="k-verr",
                grade="advanced",
                limit_bps=10_000,
                lifetime_seconds=60,
                on_deadline=OnDeadline.SPOT,
                requests=[(1_000, 100)],
                instant=True,
            )
        assert verified_calls["raised"] == 1
        assert verified_calls["n"] > verified_calls["raised"]
        # Skipped means skipped: the pause switch is not asked, nothing is matched
        # and the order is not ended. It rests like an ordinary order.
        assert paused_calls["n"] == 0
        assert left.created is True
        assert left.order.state == OrderState(OrderStatus.NEW, 1, 1, 0, 0)
        assert service.book.list_order_grants("ord-verr") == ()
        assert [r.kind for r in service.book.list_order_outbox("ord-verr")] == [OutboxKind.HOLD]
        desk_lines = [
            rec.getMessage()
            for rec in caplog.records
            if rec.name == "trusted_router.token_auction.gateway_desk"
        ]
        assert desk_lines == [
            "auction_desk.instant_failed order_id=ord-verr error_type=RuntimeError"
        ]

        # 2. A desk with no pause switch: rounds count as not paused and the solo round runs.
        desk_no_switch = GatewayDesk(
            book=service.book,
            pool=service.book_pool,
            apply_ledger=service.worker.apply,  # type: ignore[attr-defined]
            index_level=service.index_level,
            grades=service.grades,
            fee_bps=service.fee_bps,
            require_verified=service.fence.require_verified,
        )
        matched = desk_no_switch.register_order(
            order_id="ord-no-switch",
            batch_id="batch-no-switch",
            owner=buyer_id,
            api_key_hash="k-verr",
            grade="advanced",
            limit_bps=10_000,
            lifetime_seconds=60,
            on_deadline=OnDeadline.SPOT,
            requests=[(1_000, 100)],
            instant=True,
        )
        assert matched.order.state == OrderState(OrderStatus.EXPIRED, 1, 0, 1, 0)
        grants = service.book.list_order_grants("ord-no-switch")
        assert [(g.offer_id, g.quantity, g.price) for g in grants] == [("off-verr", 1, buyer_limit)]
    finally:
        service.close()
