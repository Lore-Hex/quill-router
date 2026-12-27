"""Tests for Pool buyer usage records, token split log, and ledger charge hook."""

from __future__ import annotations

import hashlib
import logging
import os
import re
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, timezone
from fractions import Fraction
from typing import Any

import psycopg
import pytest
from psycopg import sql

from trusted_router.catalog_data import PROVIDERS
from trusted_router.config import Settings
from trusted_router.prepaid_usage import POOL_PROVIDER
from trusted_router.storage import InMemoryStore
from trusted_router.storage_errors import StoreUnavailable
from trusted_router.storage_models import Generation
from trusted_router.token_auction import pricing
from trusted_router.token_auction.book import (
    AuctionBook,
    Grant,
    LedgerInstruction,
    Offer,
    Order,
    OutboxKind,
)
from trusted_router.token_auction.fence import FenceOutcome, FenceReport
from trusted_router.token_auction.ledger import (
    AuctionLedgerWorker,
    HoldOutcome,
    LedgerError,
    ledger_event_id,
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
from trusted_router.token_auction.usage import (
    MAX_GENERATION_ID_CHARS,
    BuyerUsageRecorder,
    GrantUsageLog,
    TokenSplit,
    build_buyer_generation,
    grant_generation_id,
)
from trusted_router.typed_balance import live_credit_summary
from trusted_router.types import UsageType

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
        pytest.skip("set TR_CONFORMANCE_POSTGRES_DSN to test auction usage against PostgreSQL")
    return dsn


@pytest.fixture(scope="module")
def admin_conn(pg_dsn: str) -> Iterator[psycopg.Connection[Any]]:
    with psycopg.connect(pg_dsn, autocommit=True) as conn:
        yield conn


@pytest.fixture()
def scratch_schema(admin_conn: psycopg.Connection[Any]) -> Iterator[str]:
    schema = f"auction_usage_test_{uuid.uuid4().hex}"
    try:
        yield schema
    finally:
        admin_conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))


def _sample_order(*, api_key_hash: str = "key-hash-abc", grade: str = "advanced") -> Order:
    now = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    return Order(
        order_id="ord-1",
        grade=grade,
        owner="ws-buyer",
        batch_id="batch-1",
        api_key_hash=api_key_hash,
        state=OrderState(status=OrderStatus.FILLED, quantity=2, open=0, granted=0, done=2),
        limit_price=50_000_000,
        limit_bps=10_000,
        deadline=now + timedelta(hours=1),
        on_deadline=OnDeadline.SPOT,
        hold_microdollars=500_000,
        charged_microdollars=12_345,
        sequence=1,
        created_at=now,
        updated_at=now,
    )


def _sample_offer(*, provider: str = "tinfoil", reveal_provider: bool = False) -> Offer:
    now = datetime(2026, 12, 7, 11, 0, 0, tzinfo=UTC)
    return Offer(
        offer_id="off-1",
        grade="advanced",
        owner="ws-seller",
        provider=provider,
        model="acme/confidential-70b",
        status=OfferStatus.LIVE,
        paused_for="",
        limit_price=40_000_000,
        limit_bps=None,
        max_concurrency=10,
        in_flight=0,
        reveal_provider=reveal_provider,
        sequence=1,
        created_at=now,
        updated_at=now,
    )


def _sample_grant(
    *,
    grant_id: str = "grant-0000000000000000001-0000001",
    weighted_tokens: int = 24_400,
    charged_microdollars: int = 12_345,
    updated_at: datetime | None = None,
) -> Grant:
    created = datetime(2026, 12, 7, 12, 1, 0, tzinfo=UTC)
    settled_at = updated_at or datetime(2026, 12, 7, 12, 2, 3, 456_789, tzinfo=UTC)
    return Grant(
        grant_id=grant_id,
        clear_id=1,
        grade="advanced",
        order_id="ord-1",
        buyer="ws-buyer",
        offer_id="off-1",
        seller="ws-seller",
        quantity=2,
        price=40_000_000,
        status=GrantStatus.SETTLED,
        claimed_by="pool:batch-1",
        lease_expires_at=None,
        delivered_quantity=2,
        weighted_tokens=weighted_tokens,
        charged_microdollars=charged_microdollars,
        created_at=created,
        updated_at=settled_at,
    )


def _sample_charge_instruction(
    *,
    amount_microdollars: int = 12_345,
    provider_microdollars: int = 11_667,
    fee_microdollars: int = 678,
    grant_id: str = "grant-0000000000000000001-0000001",
) -> LedgerInstruction:
    return LedgerInstruction(
        outbox_id=2,
        kind=OutboxKind.CHARGE,
        order_id="ord-1",
        grant_id=grant_id,
        amount_microdollars=amount_microdollars,
        provider_microdollars=provider_microdollars,
        fee_microdollars=fee_microdollars,
        idempotency_key=f"charge:{grant_id}",
        created_at=datetime(2026, 12, 7, 12, 2, 3, tzinfo=UTC),
        applied_at=None,
        refused=False,
    )


class _FakeOfferBook:
    def __init__(self, offers: dict[str, Offer]) -> None:
        self._offers = dict(offers)
        self.calls: list[str] = []

    def get_offer(self, offer_id: str) -> Offer | None:
        self.calls.append(offer_id)
        return self._offers.get(offer_id)


class _FakeUsageLog:
    def __init__(self, splits: dict[tuple[str, int], TokenSplit]) -> None:
        self._splits = dict(splits)
        self.calls: list[tuple[str, int]] = []

    def find(self, grant_id: str, weighted_tokens: int) -> TokenSplit | None:
        self.calls.append((grant_id, weighted_tokens))
        return self._splits.get((grant_id, weighted_tokens))


# --- Pure unit tests (no database) -------------------------------------------


def test_grant_generation_id_format_stability_and_bounds() -> None:
    book_id = "0123456789ab"
    # A grant id is opaque text whose length the exchange may change: only the
    # shape of the usage id and its bound are pinned here.
    real_grant_id = "grant-0000000000000000001-0000001-01234567"
    expected = f"pool-0123456789ab-{real_grant_id}"

    gen_id = grant_generation_id(book_id, real_grant_id)
    assert gen_id == expected
    assert len(gen_id) <= MAX_GENERATION_ID_CHARS
    # Stable across replays.
    assert grant_generation_id(book_id, real_grant_id) == gen_id
    # Differs by book id and by grant id.
    assert grant_generation_id("fedcba987654", real_grant_id) != gen_id
    assert grant_generation_id(book_id, "grant-0000000000000000001-0000002-01234567") != gen_id

    # All allowed ASCII characters (letters, digits, ., _, :, -) stay direct up to 128 chars.
    safe_punct = "grant.1_2:3-4"
    assert grant_generation_id(book_id, safe_punct) == f"pool-{book_id}-{safe_punct}"
    max_direct_grant = "g" * (MAX_GENERATION_ID_CHARS - len(f"pool-{book_id}-"))
    assert len(grant_generation_id(book_id, max_direct_grant)) == MAX_GENERATION_ID_CHARS
    assert grant_generation_id(book_id, max_direct_grant) == f"pool-{book_id}-{max_direct_grant}"

    # Over-long grant ids switch to the 82-character hashed form.
    just_over = max_direct_grant + "x"
    hashed_over = grant_generation_id(book_id, just_over)
    assert hashed_over == f"pool-{book_id}-{hashlib.sha256(just_over.encode('utf-8')).hexdigest()}"
    assert len(hashed_over) == 82

    long_a = "g" * 254 + "a"
    long_b = "g" * 254 + "b"
    assert len(long_a) == 255
    hashed_a = grant_generation_id(book_id, long_a)
    hashed_b = grant_generation_id(book_id, long_b)
    assert len(hashed_a) == 82
    assert len(hashed_b) == 82
    assert hashed_a.startswith(f"pool-{book_id}-")
    assert hashed_a == grant_generation_id(book_id, long_a)
    assert hashed_a != hashed_b

    # Disallowed characters (# or space, or non-ASCII) switch to the 82-character hashed form.
    for unsafe_grant_id in ("grant-1#2", "grant 1", "grant/1", "grant-é"):
        hashed = grant_generation_id(book_id, unsafe_grant_id)
        expected_hash = hashlib.sha256(unsafe_grant_id.encode("utf-8")).hexdigest()
        assert hashed == f"pool-{book_id}-{expected_hash}"
        assert len(hashed) == 82

    # Wrongly shaped book_id or empty grant_id is refused.
    for bad_book in (
        "",
        "0123456789a",
        "0123456789abc",
        "0123456789AB",
        "0123456789ag",
        "0123456789ab\n",
        "a" * 32,
    ):
        with pytest.raises(ValueError):
            grant_generation_id(bad_book, real_grant_id)

    with pytest.raises(ValueError):
        grant_generation_id(book_id, "")


def test_grant_generation_id_non_string_arguments_raise_value_error() -> None:
    with pytest.raises(ValueError):
        grant_generation_id(123, "g")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        grant_generation_id("0123456789ab", 5)  # type: ignore[arg-type]


def test_grant_usage_log_remember_in_default_cached_and_max_weighted_boundary() -> None:
    executed: list[tuple[str, list[Any]]] = []

    class _RecordingConn:
        def execute(self, sql_text: str, params: list[Any]) -> None:
            executed.append((sql_text, list(params)))

    usage_log = GrantUsageLog(None)  # type: ignore[arg-type]
    conn: Any = _RecordingConn()

    # Called without cached_tokens -> stores 0 cached tokens.
    usage_log.remember_in(conn, "grant-default-cached", input_tokens=12, output_tokens=3)
    assert len(executed) == 1
    assert executed[0][1] == ["grant-default-cached", 12 * 10 + 3 * 40, 12, 3, 0]

    # Exact MAX_WEIGHTED_TOKENS executes the insert.
    max_input = pricing.MAX_WEIGHTED_TOKENS // 10
    assert max_input * 10 == pricing.MAX_WEIGHTED_TOKENS
    usage_log.remember_in(conn, "grant-at-max", input_tokens=max_input, output_tokens=0, cached_tokens=0)
    assert len(executed) == 2
    assert executed[1][1] == ["grant-at-max", pricing.MAX_WEIGHTED_TOKENS, max_input, 0, 0]

    # One weighted token above MAX_WEIGHTED_TOKENS raises ValueError and executes nothing.
    with pytest.raises(ValueError):
        usage_log.remember_in(
            conn, "grant-over-max", input_tokens=max_input, output_tokens=0, cached_tokens=1
        )
    assert len(executed) == 2


def test_build_buyer_generation_hidden_provider_with_split() -> None:
    order = _sample_order(api_key_hash="k-hash-1", grade="professional")
    offer = _sample_offer(provider="tinfoil", reveal_provider=False)
    settled_at = datetime(2026, 12, 7, 14, 30, 15, 123_456, tzinfo=timezone(timedelta(hours=2)))
    grant = _sample_grant(
        grant_id="grant-0000000000000000001-0000001",
        weighted_tokens=1_000 * 10 + 250 * 40 + 400,
        charged_microdollars=9_876,
        updated_at=settled_at,
    )
    split = TokenSplit(input_tokens=1_000, output_tokens=250, cached_tokens=400)

    gen = build_buyer_generation(
        book_id="0123456789ab",
        order=order,
        grant=grant,
        offer=offer,
        split=split,
        charged_microdollars=9_876,
    )
    assert isinstance(gen, Generation)
    assert gen.id == "pool-0123456789ab-grant-0000000000000000001-0000001"
    assert gen.request_id == grant.grant_id
    assert gen.workspace_id == "ws-buyer"
    assert gen.key_hash == "k-hash-1"
    assert gen.model == "acme/confidential-70b"
    assert gen.requested_model == "trustedrouter/professional"
    assert gen.provider == POOL_PROVIDER
    assert gen.provider_name == "Pool"
    assert gen.app == ""
    assert gen.usage_type is UsageType.CREDITS
    assert gen.total_cost_microdollars == 9_876
    assert gen.tokens_prompt == 1_400  # input_tokens + cached_tokens
    assert gen.cached_input_tokens == 400
    assert gen.tokens_completion == 250
    assert gen.usage_estimated is False
    assert gen.speed_tokens_per_second == 0.0
    assert gen.finish_reason == "stop"
    assert gen.status == "success"
    assert gen.streamed is False
    assert gen.created_at == "2026-12-07T12:30:15Z"
    # Untouched fields remain at their defaults.
    assert gen.app_id == ""
    assert gen.reasoning_tokens == 0
    assert gen.synthetic is False
    assert gen.region is None


def test_build_buyer_generation_created_at_whole_seconds_utc() -> None:
    order = _sample_order()
    offer = _sample_offer()
    settled_at = datetime(2026, 12, 7, 23, 59, 59, 987_654, tzinfo=timezone(timedelta(hours=-5)))
    grant = _sample_grant(updated_at=settled_at)

    gen = build_buyer_generation(
        book_id="0123456789ab",
        order=order,
        grant=grant,
        offer=offer,
        split=None,
        charged_microdollars=12_345,
    )
    assert re.fullmatch(
        r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$",
        gen.created_at,
    )
    assert gen.created_at == "2026-12-08T04:59:59Z"
    assert datetime.fromisoformat(gen.created_at.replace("Z", "+00:00")) == settled_at.astimezone(
        UTC
    ).replace(microsecond=0)


def test_build_buyer_generation_revealed_catalog_and_unknown_providers_without_split() -> None:
    order = _sample_order(api_key_hash="", grade="efficient")
    grant = _sample_grant(weighted_tokens=1_001, charged_microdollars=777)

    # Revealed provider present in the catalog uses the catalog display name.
    catalog_offer = _sample_offer(provider="tinfoil", reveal_provider=True)
    gen_catalog = build_buyer_generation(
        book_id="0123456789ab",
        order=order,
        grant=grant,
        offer=catalog_offer,
        split=None,
        charged_microdollars=777,
    )
    assert gen_catalog.provider == POOL_PROVIDER
    assert gen_catalog.provider_name == f"{PROVIDERS['tinfoil'].name} via Pool"
    assert gen_catalog.key_hash == ""
    assert gen_catalog.requested_model == "trustedrouter/efficient"
    assert gen_catalog.tokens_prompt == 101  # ceil(1001 / 10)
    assert gen_catalog.cached_input_tokens == 0
    assert gen_catalog.tokens_completion == 0
    assert gen_catalog.usage_estimated is True

    # Exact multiple of 10 does not over-round.
    exact_grant = _sample_grant(weighted_tokens=1_000, charged_microdollars=777)
    gen_exact = build_buyer_generation(
        book_id="0123456789ab",
        order=order,
        grant=exact_grant,
        offer=catalog_offer,
        split=None,
        charged_microdollars=777,
    )
    assert gen_exact.tokens_prompt == 100

    # Revealed provider absent from the catalog falls back to the raw slug.
    unknown_offer = _sample_offer(provider="custom-enclave-host", reveal_provider=True)
    gen_unknown = build_buyer_generation(
        book_id="0123456789ab",
        order=order,
        grant=grant,
        offer=unknown_offer,
        split=TokenSplit(input_tokens=50, output_tokens=10, cached_tokens=20),
        charged_microdollars=777,
    )
    assert gen_unknown.provider == POOL_PROVIDER
    assert gen_unknown.provider_name == "custom-enclave-host via Pool"
    assert gen_unknown.tokens_prompt == 70
    assert gen_unknown.cached_input_tokens == 20
    assert gen_unknown.tokens_completion == 10
    assert gen_unknown.usage_estimated is False


@pytest.mark.parametrize(
    ("grade", "expected_requested_model"),
    [
        ("advanced", "trustedrouter/advanced"),
        ("professional", "trustedrouter/professional"),
        ("efficient", "trustedrouter/efficient"),
        ("advanced-open", "trustedrouter/advanced"),
        ("professional-open", "trustedrouter/professional"),
        ("efficient-open", "trustedrouter/efficient"),
    ],
)
def test_build_buyer_generation_requested_model_uses_plain_grade(
    grade: str,
    expected_requested_model: str,
) -> None:
    order = _sample_order(grade=grade)
    offer = _sample_offer(provider="deepinfra", reveal_provider=False)
    grant = _sample_grant()
    gen = build_buyer_generation(
        book_id="0123456789ab",
        order=order,
        grant=grant,
        offer=offer,
        split=TokenSplit(input_tokens=100, output_tokens=50, cached_tokens=0),
        charged_microdollars=500,
    )
    assert gen.requested_model == expected_requested_model


def test_buyer_usage_recorder_estimated_fallback_vs_stored_split() -> None:
    store = InMemoryStore()
    order = _sample_order()
    offer = _sample_offer(provider="tinfoil", reveal_provider=False)
    book_id = "0123456789ab"

    # Missing split: usage_estimated is True, prompt = ceil(weighted / 10), completion = cached = 0.
    missing_grant = _sample_grant(
        grant_id="grant-no-split",
        weighted_tokens=1_001,
        charged_microdollars=4_321,
    )
    missing_instr = _sample_charge_instruction(
        grant_id="grant-no-split",
        amount_microdollars=4_321,
        provider_microdollars=4_084,
        fee_microdollars=237,
    )
    missing_recorder = BuyerUsageRecorder(_FakeOfferBook({"off-1": offer}), _FakeUsageLog({}), store)
    missing_recorder(missing_instr, missing_grant, order, book_id)
    est_gen = store.generation_store.generations[grant_generation_id(book_id, "grant-no-split")]
    assert est_gen.total_cost_microdollars == 4_321
    assert est_gen.tokens_prompt == 101
    assert est_gen.tokens_completion == 0
    assert est_gen.cached_input_tokens == 0
    assert est_gen.usage_estimated is True

    # Stored split: usage_estimated is False and exact counts are preserved.
    split_grant = _sample_grant(
        grant_id="grant-with-split",
        weighted_tokens=100 * 10 + 25 * 40 + 40,
        charged_microdollars=4_321,
    )
    split_instr = _sample_charge_instruction(
        grant_id="grant-with-split",
        amount_microdollars=4_321,
        provider_microdollars=4_084,
        fee_microdollars=237,
    )
    split_recorder = BuyerUsageRecorder(
        _FakeOfferBook({"off-1": offer}),
        _FakeUsageLog({("grant-with-split", split_grant.weighted_tokens): TokenSplit(100, 25, 40)}),
        store,
    )
    split_recorder(split_instr, split_grant, order, book_id)
    exact_gen = store.generation_store.generations[grant_generation_id(book_id, "grant-with-split")]
    assert exact_gen.total_cost_microdollars == 4_321
    assert exact_gen.tokens_prompt == 140
    assert exact_gen.tokens_completion == 25
    assert exact_gen.cached_input_tokens == 40
    assert exact_gen.usage_estimated is False


def test_buyer_usage_recorder_split_missing_warning_logging(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = InMemoryStore()
    order = _sample_order()
    offer = _sample_offer(provider="tinfoil", reveal_provider=False)
    book_id = "0123456789ab"
    weighted = 100 * 10 + 20 * 40 + 50
    grant_with = _sample_grant(grant_id="grant-log-with", weighted_tokens=weighted, charged_microdollars=500)
    instr_with = _sample_charge_instruction(
        grant_id="grant-log-with",
        amount_microdollars=500,
        provider_microdollars=473,
        fee_microdollars=27,
    )
    recorder_with = BuyerUsageRecorder(
        _FakeOfferBook({"off-1": offer}),
        _FakeUsageLog({("grant-log-with", weighted): TokenSplit(100, 20, 50)}),
        store,
    )
    with caplog.at_level(logging.WARNING, logger="trusted_router.token_auction.usage"):
        recorder_with(instr_with, grant_with, order, book_id)
    assert [
        r for r in caplog.records if "auction_usage.split_missing" in r.getMessage()
    ] == []

    caplog.clear()
    grant_without = _sample_grant(
        grant_id="grant-log-without", weighted_tokens=weighted, charged_microdollars=500
    )
    instr_without = _sample_charge_instruction(
        grant_id="grant-log-without",
        amount_microdollars=500,
        provider_microdollars=473,
        fee_microdollars=27,
    )
    recorder_without = BuyerUsageRecorder(
        _FakeOfferBook({"off-1": offer}),
        _FakeUsageLog({}),
        store,
    )
    with caplog.at_level(logging.WARNING, logger="trusted_router.token_auction.usage"):
        recorder_without(instr_without, grant_without, order, book_id)
    missing_warnings = [
        r
        for r in caplog.records
        if r.levelno == logging.WARNING and "auction_usage.split_missing" in r.getMessage()
    ]
    assert len(missing_warnings) == 1
    assert "grant-log-without" in missing_warnings[0].getMessage()


def test_buyer_usage_recorder_zero_charge_skips_store() -> None:
    store = InMemoryStore()
    book = _FakeOfferBook({})
    usage_log = _FakeUsageLog({})
    recorder = BuyerUsageRecorder(book, usage_log, store)

    instr = _sample_charge_instruction(
        amount_microdollars=0,
        provider_microdollars=0,
        fee_microdollars=0,
    )
    assert recorder(instr, _sample_grant(charged_microdollars=0), _sample_order(), "0123456789ab") is None
    assert book.calls == []
    assert usage_log.calls == []
    assert store.generation_store.generations == {}


def test_buyer_usage_recorder_idempotent_warning_missing_offer_and_propagates_errors(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = InMemoryStore()
    order = _sample_order()
    offer = _sample_offer(provider="tinfoil", reveal_provider=True)
    grant = _sample_grant(weighted_tokens=20_000, charged_microdollars=5_000)
    instr = _sample_charge_instruction(
        amount_microdollars=5_000,
        provider_microdollars=4_725,
        fee_microdollars=275,
    )

    book_id = "0123456789ab"
    # Missing split logs one warning naming the grant, and calling twice records once.
    recorder = BuyerUsageRecorder(_FakeOfferBook({"off-1": offer}), _FakeUsageLog({}), store)
    with caplog.at_level(logging.WARNING):
        assert recorder(instr, grant, order, book_id) is None
        assert recorder(instr, grant, order, book_id) is None
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 2
    assert grant.grant_id in warnings[0].getMessage()
    expected_id = grant_generation_id(book_id, grant.grant_id)
    assert list(store.generation_store.generations) == [expected_id]
    recorded = store.generation_store.generations[expected_id]
    assert recorded.total_cost_microdollars == 5_000
    assert recorded.usage_estimated is True
    assert recorded.tokens_prompt == 2_000

    # Missing offer raises LedgerError with fixed reason and cause_type.
    missing_offer_recorder = BuyerUsageRecorder(_FakeOfferBook({}), _FakeUsageLog({}), store)
    with pytest.raises(LedgerError) as missing_exc:
        missing_offer_recorder(instr, grant, order, book_id)
    assert missing_exc.value.reason == "store_error"
    assert missing_exc.value.cause_type == "AuctionOfferMissing"

    # Store exceptions propagate untouched.
    class _FailingStore:
        def record_prepaid_generation(self, generation: Generation) -> bool:
            _ = generation
            raise StoreUnavailable("temporary outage")

    failing_recorder = BuyerUsageRecorder(
        _FakeOfferBook({"off-1": offer}),
        _FakeUsageLog({(grant.grant_id, grant.weighted_tokens): TokenSplit(1_000, 200, 2_000)}),
        _FailingStore(),
    )
    with pytest.raises(StoreUnavailable, match="temporary outage"):
        failing_recorder(instr, grant, order, book_id)


def test_ledger_worker_passes_book_id_to_on_charge_hook() -> None:
    store = InMemoryStore()
    book_id = "0123456789ab"
    order = _sample_order()
    offer = _sample_offer(provider="tinfoil", reveal_provider=False)
    grant = _sample_grant(
        grant_id="grant-0000000000000000001-0000001-01234567",
        weighted_tokens=1_000 * 10 + 100 * 40,
        charged_microdollars=5_000,
    )
    instr = _sample_charge_instruction(
        grant_id=grant.grant_id,
        amount_microdollars=5_000,
        provider_microdollars=4_725,
        fee_microdollars=275,
    )

    class _Book:
        def __init__(self) -> None:
            self.applied = False

        def book_id(self) -> str:
            return book_id

        def pending_ledger_instructions(
            self,
            *,
            limit: int = 100,
            order_id: str | None = None,
            after_outbox_id: int = 0,
        ) -> tuple[LedgerInstruction, ...]:
            _ = (limit, order_id, after_outbox_id)
            return () if self.applied else (instr,)

        def get_order(self, order_id: str) -> Order | None:
            return order if order_id == order.order_id else None

        def get_grant(self, grant_id: str) -> Grant | None:
            return grant if grant_id == grant.grant_id else None

        def get_offer(self, offer_id: str) -> Offer | None:
            return offer if offer_id == offer.offer_id else None

        def list_order_outbox(self, order_id: str) -> tuple[LedgerInstruction, ...]:
            _ = order_id
            return (instr,)

        def record_hold_result(self, order_id: str, *, refused: bool = False) -> Order:
            _ = (order_id, refused)
            return order

        def mark_ledger_instruction_applied(self, outbox_id: int) -> LedgerInstruction:
            assert outbox_id == instr.outbox_id
            self.applied = True
            return instr

    paid_events: list[str] = []

    class _Ledger:
        def hold(
            self, *, workspace_id: str, amount_microdollars: int, event_id: str
        ) -> HoldOutcome:
            _ = (workspace_id, amount_microdollars, event_id)
            return HoldOutcome.ACCEPTED

        def pay_provider(
            self, *, workspace_id: str, amount_microdollars: int, event_id: str
        ) -> None:
            _ = (workspace_id, amount_microdollars)
            paid_events.append(event_id)

        def release(
            self, *, workspace_id: str, amount_microdollars: int, event_id: str
        ) -> None:
            _ = (workspace_id, amount_microdollars, event_id)

    book = _Book()
    recorder = BuyerUsageRecorder(
        book,
        _FakeUsageLog({(grant.grant_id, grant.weighted_tokens): TokenSplit(1_000, 100, 0)}),
        store,
    )
    worker = AuctionLedgerWorker(book, _Ledger(), on_charge=recorder)
    report = worker.apply(order.order_id)

    assert report.charge.applied == 1
    assert paid_events == [ledger_event_id(book_id, f"charge:{grant.grant_id}")]
    expected_gen_id = grant_generation_id(book_id, grant.grant_id)
    assert expected_gen_id == f"pool-{book_id}-{grant.grant_id}"
    assert list(store.generation_store.generations) == [expected_gen_id]


def test_service_book_pool_property_raises_when_missing_or_closed() -> None:
    class _OpenFence:
        def check(self) -> FenceReport:
            return FenceReport(outcome=FenceOutcome.OPEN)

        def require_verified(self) -> None:
            return None

    no_pool_service = AuctionService(
        book=None,  # type: ignore[arg-type]
        worker=None,  # type: ignore[arg-type]
        fence=_OpenFence(),
        fee_bps=550,
        grades=("advanced",),
    )
    with pytest.raises(AuctionUnavailable):
        _ = no_pool_service.book_pool

    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url="host=127.0.0.1 port=1 dbname=auction user=u password=pw",
    )
    service = build_auction_service(cfg, store=InMemoryStore())
    try:
        assert service.book_pool is service._book_pool
    finally:
        service.close()
    with pytest.raises(AuctionUnavailable):
        _ = service.book_pool


# --- PostgreSQL tests (skipped when TR_CONFORMANCE_POSTGRES_DSN is unset) ----


def test_grant_usage_log_remember_in_and_find_in_postgres(
    pg_dsn: str,
    scratch_schema: str,
) -> None:
    store = InMemoryStore()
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
        service.open()
        usage_log = GrantUsageLog(service.book_pool)

        assert usage_log.find("grant-missing", 10 * 10 + 2 * 40 + 5) is None

        service.book.place_offer(
            offer_id="off-log",
            grade="advanced",
            owner="ws-seller-log",
            provider="tinfoil",
            model="m/log",
            limit_price=20_000_000,
            max_concurrency=5,
        )
        service.book.resume_offer("off-log")
        service.book.place_order(
            order_id="ord-log",
            grade="advanced",
            owner="ws-buyer-log",
            batch_id="batch-log",
            limit_price=30_000_000,
            quantity=1,
            hold_microdollars=1_000_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
        )
        service.book.record_hold_result("ord-log", refused=False)
        round_result = service.book.run_round("advanced")
        grant = round_result.grants[0]
        service.book.claim_grants("gw-log", limit=1, lease_seconds=300, order_id="ord-log")

        # Rolled-back transaction leaves no row.
        total_units = 100 * 10 + 10 * 40 + 50  # 1450
        with service.book_pool.connection() as conn:
            with conn.transaction(force_rollback=True):
                usage_log.remember_in(
                    conn, grant.grant_id, input_tokens=100, output_tokens=10, cached_tokens=50
                )
        assert usage_log.find(grant.grant_id, total_units) is None

        # Committed inside settle_grant writes once; a second remember_in does nothing (ON CONFLICT DO NOTHING).
        service.book.settle_grant(
            grant.grant_id,
            "gw-log",
            delivered_quantity=1,
            input_tokens=100,
            output_tokens=10,
            cached_tokens=50,
            fee_bps=service.fee_bps,
            on_settled=lambda conn, g: usage_log.remember_in(
                conn, g.grant_id, input_tokens=100, output_tokens=10, cached_tokens=50
            ),
        )
        assert usage_log.find(grant.grant_id, total_units) == TokenSplit(100, 10, 50)
        assert usage_log.find(grant.grant_id, total_units + 1) is None

        with service.book_pool.connection() as conn, conn.transaction():
            usage_log.remember_in(
                conn, grant.grant_id, input_tokens=105, output_tokens=10, cached_tokens=0
            )
        assert usage_log.find(grant.grant_id, total_units) == TokenSplit(100, 10, 50)
    finally:
        service.close()


def test_ledger_charge_applied_only_after_provider_credit_and_usage_record_succeed(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = InMemoryStore()
    buyer_user = store.ensure_user("u-usage-buyer", "usage-buyer@example.com")
    buyer_ws = store.create_workspace(str(buyer_user.id), "usage-buyer-ws", trial_credit_microdollars=0)
    buyer_id = str(buyer_ws.id)
    initial_buyer_credits = 2_000_000
    assert store.credit_workspace_once(buyer_id, initial_buyer_credits, "seed-usage-buyer") is True

    seller_user = store.ensure_user("u-usage-seller", "usage-seller@example.com")
    seller_ws = store.create_workspace(
        str(seller_user.id), "usage-seller-ws", trial_credit_microdollars=0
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
        service.open()
        apply_fn: Any = service.worker.apply  # type: ignore[attr-defined]

        offer_price = 40_000_000
        service.book.place_offer(
            offer_id="off-hook",
            grade="advanced",
            owner=seller_id,
            provider="tinfoil",
            model="m/hook",
            limit_price=offer_price,
            max_concurrency=10,
            reveal_provider=True,
        )
        service.book.resume_offer("off-hook")

        service.book.place_order(
            order_id="ord-hook",
            grade="advanced",
            owner=buyer_id,
            batch_id="batch-hook",
            limit_price=60_000_000,
            quantity=2,
            hold_microdollars=1_000_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
            api_key_hash="buyer-key-hash",
        )
        apply_fn("ord-hook")

        order_funded = service.book.get_order("ord-hook")
        assert order_funded is not None and order_funded.state.status is OrderStatus.NEW

        round_res = service.book.run_round("advanced")
        assert len(round_res.grants) == 1
        grant = service.book.claim_grants("gw-hook", limit=1, lease_seconds=300, order_id="ord-hook")[0]

        in_tok, out_tok, cached_tok = 50_000, 6_000, 12_000
        usage_log = GrantUsageLog(service.book_pool)
        service.book.settle_grant(
            grant.grant_id,
            "gw-hook",
            delivered_quantity=2,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cached_tokens=cached_tok,
            fee_bps=service.fee_bps,
            on_settled=lambda conn, g: usage_log.remember_in(
                conn,
                g.grant_id,
                input_tokens=in_tok,
                output_tokens=out_tok,
                cached_tokens=cached_tok,
            ),
        )

        # Independent exact arithmetic for expected charge and fee split.
        weighted = cached_tok * 1 + in_tok * 10 + out_tok * 40
        exact_charge = Fraction(weighted * offer_price, 1_000_000_000)
        expected_charge = int((exact_charge.numerator * 2 + exact_charge.denominator) // (2 * exact_charge.denominator))
        expected_fee = (expected_charge * 550) // 10_000
        expected_provider = expected_charge - expected_fee

        # Fail the first usage write with a transient store error.
        original_record = InMemoryStore.record_prepaid_generation
        attempts = [0]

        def fail_once(self: InMemoryStore, generation: Generation) -> bool:
            attempts[0] += 1
            if attempts[0] == 1:
                raise StoreUnavailable("simulated usage store failure")
            return original_record(self, generation)

        monkeypatch.setattr(InMemoryStore, "record_prepaid_generation", fail_once)

        # First attempt credits the provider, fails usage write, and leaves charge pending.
        apply_fn("ord-hook")
        assert attempts[0] == 1
        pending_after_fail = service.book.pending_ledger_instructions(order_id="ord-hook")
        assert [row.kind for row in pending_after_fail] == [OutboxKind.CHARGE, OutboxKind.RELEASE]
        assert store.generation_store.generations == {}
        seller_mid = live_credit_summary(seller_id, store=store)
        assert seller_mid is not None and seller_mid["available"] == expected_provider

        # Retry: provider is NOT credited twice, usage record lands once, outbox empties.
        apply_fn("ord-hook")
        assert attempts[0] == 2
        assert service.book.pending_ledger_instructions(order_id="ord-hook") == ()
        seller_after = live_credit_summary(seller_id, store=store)
        buyer_after = live_credit_summary(buyer_id, store=store)
        assert seller_after is not None and buyer_after is not None
        assert seller_after["available"] == expected_provider
        assert buyer_after["available"] == initial_buyer_credits - expected_charge

        book_id = service.book.book_id()
        expected_gen_id = grant_generation_id(book_id, grant.grant_id)
        assert expected_gen_id.startswith(f"pool-{book_id}-")
        assert list(store.generation_store.generations) == [expected_gen_id]
        gen = store.generation_store.generations[expected_gen_id]
        assert gen.workspace_id == buyer_id
        assert gen.key_hash == "buyer-key-hash"
        assert gen.total_cost_microdollars == expected_charge
        assert gen.tokens_prompt == in_tok + cached_tok
        assert gen.cached_input_tokens == cached_tok
        assert gen.tokens_completion == out_tok
        assert gen.usage_estimated is False
        assert gen.provider == POOL_PROVIDER
        assert gen.provider_name == f"{PROVIDERS['tinfoil'].name} via Pool"
    finally:
        service.close()


def _seed_settled_order_for_usage_tests(
    pg_dsn: str,
    scratch_schema: str,
    *,
    fee_bps: int = 550,
    offer_price: int = 40_000_000,
    in_tok: int = 50_000,
    out_tok: int = 6_000,
    cached_tok: int = 12_000,
) -> tuple[AuctionService, InMemoryStore, str, str, Grant, int, int, int]:
    store = InMemoryStore()
    buyer_user = store.ensure_user("u-u7-buyer", "u7-buyer@example.com")
    buyer_ws = store.create_workspace(str(buyer_user.id), "u7-buyer-ws", trial_credit_microdollars=0)
    buyer_id = str(buyer_ws.id)
    initial_buyer_credits = 2_000_000
    assert store.credit_workspace_once(buyer_id, initial_buyer_credits, "seed-u7-buyer") is True

    seller_user = store.ensure_user("u-u7-seller", "u7-seller@example.com")
    seller_ws = store.create_workspace(
        str(seller_user.id), "u7-seller-ws", trial_credit_microdollars=0
    )
    seller_id = str(seller_ws.id)

    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url=pg_dsn,
        auction_database_schema=scratch_schema,
        auction_grades="advanced",
        auction_fee_bps=fee_bps,
    )
    service = build_auction_service(cfg, store=store)
    service.apply_schema()
    service.open()
    apply_fn: Any = service.worker.apply  # type: ignore[attr-defined]

    service.book.place_offer(
        offer_id="off-u7",
        grade="advanced",
        owner=seller_id,
        provider="tinfoil",
        model="m/u7",
        limit_price=offer_price,
        max_concurrency=10,
        reveal_provider=False,
    )
    service.book.resume_offer("off-u7")
    service.book.place_order(
        order_id="ord-u7",
        grade="advanced",
        owner=buyer_id,
        batch_id="batch-u7",
        limit_price=60_000_000,
        quantity=2,
        hold_microdollars=1_000_000,
        lifetime_seconds=3600,
        on_deadline=OnDeadline.SPOT,
        api_key_hash="u7-key-hash",
    )
    apply_fn("ord-u7")
    round_res = service.book.run_round("advanced")
    assert len(round_res.grants) == 1
    grant = service.book.claim_grants("gw-u7", limit=1, lease_seconds=300, order_id="ord-u7")[0]
    usage_log = GrantUsageLog(service.book_pool)
    settled = service.book.settle_grant(
        grant.grant_id,
        "gw-u7",
        delivered_quantity=2,
        input_tokens=in_tok,
        output_tokens=out_tok,
        cached_tokens=cached_tok,
        fee_bps=fee_bps,
        on_settled=lambda conn, g: usage_log.remember_in(
            conn, g.grant_id, input_tokens=in_tok, output_tokens=out_tok, cached_tokens=cached_tok
        ),
    )

    weighted = cached_tok * 1 + in_tok * 10 + out_tok * 40
    exact_charge = Fraction(weighted * offer_price, 1_000_000_000)
    expected_charge = int(
        (exact_charge.numerator * 2 + exact_charge.denominator) // (2 * exact_charge.denominator)
    )
    expected_fee = (expected_charge * fee_bps) // 10_000
    expected_provider = expected_charge - expected_fee
    return (
        service,
        store,
        buyer_id,
        seller_id,
        settled,
        expected_charge,
        expected_provider,
        initial_buyer_credits,
    )


def test_pg_provider_credit_foreseen_error_skips_usage_hook_then_next_pass_succeeds_once(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (
        service,
        store,
        buyer_id,
        seller_id,
        grant,
        expected_charge,
        expected_provider,
        initial_buyer_credits,
    ) = _seed_settled_order_for_usage_tests(pg_dsn, scratch_schema)
    try:
        apply_fn: Any = service.worker.apply  # type: ignore[attr-defined]
        book_id = service.book.book_id()
        charge_event = ledger_event_id(book_id, f"charge:{grant.grant_id}")

        orig_credit = InMemoryStore.credit_workspace_once
        orig_hook = BuyerUsageRecorder.__call__
        credit_attempts = [0]
        hook_calls = [0]

        def fail_charge_credit_once(
            self: InMemoryStore, workspace_id: str, amount_microdollars: int, event_id: str
        ) -> bool:
            if event_id == charge_event:
                credit_attempts[0] += 1
                if credit_attempts[0] == 1:
                    raise StoreUnavailable("simulated provider credit outage")
            return orig_credit(self, workspace_id, amount_microdollars, event_id)

        def spy_hook(
            self: BuyerUsageRecorder,
            instruction: LedgerInstruction,
            g: Grant,
            o: Order,
            bid: str,
        ) -> None:
            hook_calls[0] += 1
            return orig_hook(self, instruction, g, o, bid)

        monkeypatch.setattr(InMemoryStore, "credit_workspace_once", fail_charge_credit_once)
        monkeypatch.setattr(BuyerUsageRecorder, "__call__", spy_hook)

        # First pass: provider credit fails -> charge stays pending, hook NOT called.
        apply_fn("ord-u7")
        assert credit_attempts[0] == 1
        assert hook_calls[0] == 0
        pending = service.book.pending_ledger_instructions(order_id="ord-u7")
        assert [row.kind for row in pending] == [OutboxKind.CHARGE, OutboxKind.RELEASE]
        assert store.generation_store.generations == {}
        seller_mid = live_credit_summary(seller_id, store=store)
        assert seller_mid is not None and seller_mid["available"] == 0

        # Second pass: credits provider once, calls hook once, drains outbox.
        apply_fn("ord-u7")
        assert credit_attempts[0] == 2
        assert hook_calls[0] == 1
        assert service.book.pending_ledger_instructions(order_id="ord-u7") == ()
        seller_after = live_credit_summary(seller_id, store=store)
        buyer_after = live_credit_summary(buyer_id, store=store)
        assert seller_after is not None and buyer_after is not None
        assert seller_after["available"] == expected_provider
        assert buyer_after["available"] == initial_buyer_credits - expected_charge
        expected_gen_id = grant_generation_id(book_id, grant.grant_id)
        assert expected_gen_id.startswith(f"pool-{book_id}-")
        assert list(store.generation_store.generations) == [expected_gen_id]
    finally:
        service.close()


def test_pg_mark_applied_failure_after_usage_hook_retries_without_duplicate_credit_or_usage(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (
        service,
        store,
        buyer_id,
        seller_id,
        grant,
        expected_charge,
        expected_provider,
        initial_buyer_credits,
    ) = _seed_settled_order_for_usage_tests(pg_dsn, scratch_schema)
    try:
        apply_fn: Any = service.worker.apply  # type: ignore[attr-defined]
        book_id = service.book.book_id()
        charge_event = ledger_event_id(book_id, f"charge:{grant.grant_id}")
        pending_before = service.book.pending_ledger_instructions(order_id="ord-u7")
        charge_outbox_id = pending_before[0].outbox_id

        orig_mark = AuctionBook.mark_ledger_instruction_applied
        orig_credit = InMemoryStore.credit_workspace_once
        orig_record = InMemoryStore.record_prepaid_generation

        mark_attempts = [0]
        charge_credit_results: list[bool] = []
        usage_record_results: list[bool] = []

        def fail_mark_once(self: AuctionBook, outbox_id: int) -> LedgerInstruction:
            if outbox_id == charge_outbox_id:
                mark_attempts[0] += 1
                if mark_attempts[0] == 1:
                    raise psycopg.OperationalError("simulated mark applied failure")
            return orig_mark(self, outbox_id)

        def spy_credit(
            self: InMemoryStore, workspace_id: str, amount_microdollars: int, event_id: str
        ) -> bool:
            created = orig_credit(self, workspace_id, amount_microdollars, event_id)
            if event_id == charge_event:
                charge_credit_results.append(created)
            return created

        def spy_record(self: InMemoryStore, generation: Generation) -> bool:
            created = orig_record(self, generation)
            usage_record_results.append(created)
            return created

        monkeypatch.setattr(AuctionBook, "mark_ledger_instruction_applied", fail_mark_once)
        monkeypatch.setattr(InMemoryStore, "credit_workspace_once", spy_credit)
        monkeypatch.setattr(InMemoryStore, "record_prepaid_generation", spy_record)

        # First pass: credit and usage succeed, marking applied fails once.
        apply_fn("ord-u7")
        assert mark_attempts[0] == 1
        assert charge_credit_results == [True]
        assert usage_record_results == [True]
        pending_mid = service.book.pending_ledger_instructions(order_id="ord-u7")
        assert [row.kind for row in pending_mid] == [OutboxKind.CHARGE, OutboxKind.RELEASE]

        # Second pass: credit and usage are idempotent no-ops (False), instruction marks applied.
        apply_fn("ord-u7")
        assert mark_attempts[0] == 2
        assert charge_credit_results == [True, False]
        assert usage_record_results == [True, False]
        assert service.book.pending_ledger_instructions(order_id="ord-u7") == ()

        seller_after = live_credit_summary(seller_id, store=store)
        buyer_after = live_credit_summary(buyer_id, store=store)
        assert seller_after is not None and buyer_after is not None
        assert seller_after["available"] == expected_provider
        assert buyer_after["available"] == initial_buyer_credits - expected_charge
        expected_gen_id = grant_generation_id(book_id, grant.grant_id)
        assert expected_gen_id.startswith(f"pool-{book_id}-")
        assert list(store.generation_store.generations) == [expected_gen_id]
    finally:
        service.close()


def test_pg_zero_provider_share_charge_still_records_buyer_usage(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (
        service,
        store,
        buyer_id,
        seller_id,
        grant,
        expected_charge,
        expected_provider,
        initial_buyer_credits,
    ) = _seed_settled_order_for_usage_tests(pg_dsn, scratch_schema, fee_bps=10_000)
    try:
        assert expected_charge > 0
        assert expected_provider == 0
        apply_fn: Any = service.worker.apply  # type: ignore[attr-defined]
        book_id = service.book.book_id()
        charge_event = ledger_event_id(book_id, f"charge:{grant.grant_id}")

        orig_credit = InMemoryStore.credit_workspace_once
        charge_credits: list[tuple[str, int, str]] = []

        def spy_credit(
            self: InMemoryStore, workspace_id: str, amount_microdollars: int, event_id: str
        ) -> bool:
            if event_id == charge_event:
                charge_credits.append((workspace_id, amount_microdollars, event_id))
            return orig_credit(self, workspace_id, amount_microdollars, event_id)

        monkeypatch.setattr(InMemoryStore, "credit_workspace_once", spy_credit)

        apply_fn("ord-u7")
        assert service.book.pending_ledger_instructions(order_id="ord-u7") == ()
        assert charge_credits == []
        seller_after = live_credit_summary(seller_id, store=store)
        buyer_after = live_credit_summary(buyer_id, store=store)
        assert seller_after is not None and buyer_after is not None
        assert seller_after["available"] == 0
        assert buyer_after["available"] == initial_buyer_credits - expected_charge

        expected_gen_id = grant_generation_id(book_id, grant.grant_id)
        assert expected_gen_id.startswith(f"pool-{book_id}-")
        assert list(store.generation_store.generations) == [expected_gen_id]
        gen = store.generation_store.generations[expected_gen_id]
        assert gen.total_cost_microdollars == expected_charge
        assert gen.tokens_prompt == 50_000 + 12_000
        assert gen.cached_input_tokens == 12_000
        assert gen.tokens_completion == 6_000
        assert gen.usage_estimated is False
    finally:
        service.close()
