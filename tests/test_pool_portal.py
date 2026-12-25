"""Unit tests for ``trusted_router.pool_portal`` helpers, parsers, and formatters."""

from __future__ import annotations

import hashlib
import hmac
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal

import psycopg
import psycopg_pool
import pytest
from fastapi import HTTPException

from tests.pool_fakes import FakeExchange
from trusted_router import pool_portal
from trusted_router.config import Settings
from trusted_router.pool_portal import (
    UNAVAILABLE_ERRORS,
    OfferChoice,
    PoolInputError,
    call_exchange,
    can_be_offered,
    format_count,
    format_dollar_rate,
    format_fee_percent,
    format_fixed_price_input,
    format_iso_utc,
    format_money,
    format_percent_bps,
    format_percent_bps_input,
    format_price_rates,
    format_utc_datetime,
    grade_title,
    offer_choices,
    parse_capacity,
    parse_cursor,
    parse_limit_percent_bps,
    parse_limit_price,
    parse_offer_limit,
    pool_offers_csrf_token,
    qualifying_models_by_grade,
    selling_allowed,
)
from trusted_router.storage import InMemoryStore
from trusted_router.storage_models import AuthSession
from trusted_router.token_auction import access, lifecycle, offerable, pricing
from trusted_router.token_auction.offerable import OfferablePair
from trusted_router.token_auction.service import AuctionUnavailable, build_auction_service
from trusted_router.token_auction.views import ViewTimeout, ViewUnavailable


def test_pool_portal_import_opens_no_connection_and_builds_no_service() -> None:
    fresh = (
        "import trusted_router.pool_portal as pp; "
        "import trusted_router.token_auction.service as svc; "
        "assert svc._SERVICE_INSTANCE is None; "
        "assert isinstance(pp.UNAVAILABLE_ERRORS, tuple)"
    )
    proc_fresh = subprocess.run(  # noqa: S603
        [sys.executable, "-c", fresh],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_fresh.returncode == 0, proc_fresh.stderr

    guarded = (
        "import psycopg, psycopg_pool, trusted_router.token_auction.service as svc\n"
        "def _fail(*a, **kw):\n"
        "    raise AssertionError('unexpected call at import')\n"
        "psycopg.connect = _fail\n"
        "psycopg_pool.ConnectionPool = _fail\n"
        "svc.get_auction_service = _fail\n"
        "svc.build_auction_service = _fail\n"
        "import trusted_router.pool_portal\n"
        "assert svc._SERVICE_INSTANCE is None\n"
    )
    proc_guarded = subprocess.run(  # noqa: S603
        [sys.executable, "-c", guarded],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_guarded.returncode == 0, proc_guarded.stderr


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("85", 8_500),
        ("85%", 8_500),
        (" 85.5 % ", 8_550),
        ("85.25", 8_525),
        ("0.01", 1),
        ("0.01%", 1),
        ("100", 10_000),
        ("10000", pricing.MAX_PERCENT_BPS),
        ("10000.00", pricing.MAX_PERCENT_BPS),
    ],
)
def test_parse_limit_percent_bps_valid(raw: str, expected: int) -> None:
    assert parse_limit_percent_bps(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "%",
        "0",
        "0.00",
        "-5",
        "+5",
        "85.125",
        "10000.01",
        "1e2",
        "1E2",
        "NaN",
        "inf",
        "Infinity",
        "85%%",
        "%85",
        ".5",
        "85.",
        "1,000",
        "1_000",
        "٨٥",
        "abc",
    ],
)
def test_parse_limit_percent_bps_invalid(raw: str) -> None:
    with pytest.raises(PoolInputError):
        parse_limit_percent_bps(raw)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0.10", 10_000_000),
        ("$0.10", 10_000_000),
        (" $ 0.35945945 ", 35_945_945),
        ("0.00000001", 1),
        ("1", 100_000_000),
        ("12.5", 1_250_000_000),
        ("10000", pricing.MAX_PRICE),
        ("10000.00000000", pricing.MAX_PRICE),
    ],
)
def test_parse_limit_price_valid(raw: str, expected: int) -> None:
    assert parse_limit_price(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "$",
        "0",
        "0.00",
        "-0.10",
        "+0.10",
        "0.000000001",
        "10000.00000001",
        "1e-2",
        "NaN",
        "inf",
        "$$1.00",
        "1.00$",
        ".5",
        "5.",
        "1,000",
        "١.٠",
        "free",
    ],
)
def test_parse_limit_price_invalid(raw: str) -> None:
    with pytest.raises(PoolInputError):
        parse_limit_price(raw)


def test_parse_offer_limit_reads_only_selected_field() -> None:
    assert parse_offer_limit("percent", "85.5%", "not-a-price") == (None, 8_550)
    assert parse_offer_limit("price", "not-a-percent", "$0.35945945") == (35_945_945, None)
    with pytest.raises(PoolInputError):
        parse_offer_limit("other", "85", "0.10")
    with pytest.raises(PoolInputError):
        parse_offer_limit("", "85", "0.10")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0", 0),
        (" 0 ", 0),
        ("1", 1),
        ("64", 64),
        (str(lifecycle.MAX_OFFER_CONCURRENCY), lifecycle.MAX_OFFER_CONCURRENCY),
    ],
)
def test_parse_capacity_valid(raw: str, expected: int) -> None:
    assert parse_capacity(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "-1",
        "+1",
        "1.0",
        "1e2",
        str(lifecycle.MAX_OFFER_CONCURRENCY + 1),
        "1_000",
        "1,000",
        "١٠",
        "ten",
    ],
)
def test_parse_capacity_invalid(raw: str) -> None:
    with pytest.raises(PoolInputError):
        parse_capacity(raw)


def test_parse_cursor_handles_empty_valid_and_invalid() -> None:
    assert parse_cursor(None, None) is None
    assert parse_cursor("", "") is None

    ts = datetime(2026, 12, 6, 15, 30, 12, 345678, tzinfo=UTC)
    assert parse_cursor(format_iso_utc(ts), "grant-42") == (ts, "grant-42")

    # Non-UTC offset is normalized to UTC while preserving microseconds.
    minus_five = timezone(timedelta(hours=-5))
    local_ts = ts.astimezone(minus_five)
    assert parse_cursor(local_ts.isoformat(), "grant-42") == (ts, "grant-42")

    # Half cursors, naive timestamps, date-only strings, and invalid ids are refused.
    for bad_at, bad_id in [
        ("2026-12-06T15:30:00Z", None),
        ("2026-12-06T15:30:00Z", ""),
        (None, "grant-42"),
        ("", "grant-42"),
        ("2026-12-06T15:30:00", "grant-42"),
        ("2026-12-06", "grant-42"),
        ("not-a-timestamp", "grant-42"),
        ("2026-12-06T15:30:00Z", "bad\x00id"),
        ("2026-12-06T15:30:00Z", "a" * 256),
    ]:
        with pytest.raises(PoolInputError):
            parse_cursor(bad_at, bad_id)


def test_price_rate_and_percent_formatting() -> None:
    # Contract examples: p = 35,945,945 -> '$0.3595' and '$1.438'; $0.10 -> '$0.10'; $12.5 -> '$12.50'.
    assert format_price_rates(35_945_945) == ("$0.3595", "$1.438")
    assert format_price_rates(10_000_000) == ("$0.10", "$0.40")
    assert format_price_rates(1_250_000_000) == ("$12.50", "$50.00")

    # Extremes never produce scientific notation.
    assert format_price_rates(1) == ("$0.00000001", "$0.00000004")
    assert format_price_rates(pricing.MAX_PRICE) == ("$10000.00", "$40000.00")

    # Rounding carry and sub-cent values.
    assert format_dollar_rate(Decimal("0")) == "$0.00"
    assert format_dollar_rate(Decimal("0.99999")) == "$1.00"
    assert format_dollar_rate(Decimal("0.0099999")) == "$0.01"
    assert format_dollar_rate(Decimal("0.00123456")) == "$0.001235"
    assert format_dollar_rate(Decimal("123.45")) == "$123.45"

    assert format_percent_bps(8_500) == "85%"
    assert format_percent_bps(8_550) == "85.5%"
    assert format_percent_bps(8_525) == "85.25%"
    assert format_percent_bps(1) == "0.01%"
    assert format_fee_percent(550) == "5.5%"
    assert format_fee_percent(0) == "0%"

    # Input round-trips without scientific notation.
    for price in (1, 10_000_000, 35_945_945, 100_000_000, pricing.MAX_PRICE):
        rendered = format_fixed_price_input(price)
        assert "e" not in rendered.lower()
        assert parse_limit_price(rendered) == price
    for bps in (1, 550, 8_500, 8_525, pricing.MAX_PERCENT_BPS):
        assert parse_limit_percent_bps(format_percent_bps_input(bps)) == bps

    assert grade_title("advanced") == "Advanced"
    assert grade_title("professional") == "Professional"
    assert grade_title("efficient") == "Efficient"
    assert grade_title("advanced-open") == "Advanced (open)"
    assert grade_title("professional-open") == "Professional (open)"
    assert grade_title("efficient-open") == "Efficient (open)"
    assert grade_title("custom") == "Custom"

    ts = datetime(2026, 12, 6, 9, 5, 0, tzinfo=UTC)
    assert format_utc_datetime(ts) == "2026-12-06 09:05 UTC"

    assert format_count(0) == "0"
    assert format_count(999) == "999"
    assert format_count(1_000) == "1,000"
    assert format_count(1_250_000) == "1,250,000"


@pytest.mark.parametrize(
    ("microdollars", "expected"),
    [
        (0, "$0.00"),
        (1, "$0.000001"),
        (2_062, "$0.002062"),
        (5_000, "$0.005"),
        (37_500, "$0.0375"),
        (45_000, "$0.045"),
        (100_000, "$0.10"),
        (200_000, "$0.20"),
        (500_000, "$0.50"),
        (12_000_000, "$12.00"),
        (-200_000, "-$0.20"),
        (-1, "-$0.000001"),
    ],
)
def test_format_money_two_decimals_and_sub_cent_precision(
    microdollars: int,
    expected: str,
) -> None:
    rendered = format_money(microdollars)
    assert rendered == expected
    if microdollars != 0:
        assert rendered != "$0.00"


def test_offer_choices_and_qualifying_models_honor_configured_grades(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    synthetic = (
        OfferablePair("advanced", "chutes", "moonshotai/kimi-k3"),
        OfferablePair("professional", "tinfoil", "deepseek/deepseek-v4.1-flash-1017"),
        OfferablePair("professional", "chutes", "z-ai/glm-5.2"),
        OfferablePair("efficient", "chutes", "deepseek/deepseek-v4-flash-0731"),
    )
    monkeypatch.setattr(offerable, "offerable_pairs", lambda: synthetic)

    chutes_reversed = offer_choices("chutes", ("efficient", "advanced"))
    assert [(c.grade, c.model) for c in chutes_reversed] == [
        ("efficient", "deepseek/deepseek-v4-flash-0731"),
        ("advanced", "moonshotai/kimi-k3"),
    ]
    assert chutes_reversed[0].value == "efficient|deepseek/deepseek-v4-flash-0731"
    assert isinstance(chutes_reversed[0], OfferChoice)

    assert offer_choices("neurometric", ("advanced", "professional", "efficient")) == ()

    by_grade = qualifying_models_by_grade(("professional", "advanced"))
    assert by_grade == (
        ("professional", "Professional", ("deepseek/deepseek-v4.1-flash-1017", "z-ai/glm-5.2")),
        ("advanced", "Advanced", ("moonshotai/kimi-k3",)),
    )

    synthetic_six = (
        *synthetic,
        OfferablePair("advanced-open", "chutes", "moonshotai/kimi-k3"),
        OfferablePair("advanced-open", "deepinfra", "openai/gpt-6-sol"),
        OfferablePair("professional-open", "tinfoil", "deepseek/deepseek-v4.1-flash-1017"),
        OfferablePair("professional-open", "deepinfra", "google/gemini-3.8-flash"),
        OfferablePair("efficient-open", "openai", "openai/gpt-6-luna"),
    )
    monkeypatch.setattr(offerable, "offerable_pairs", lambda: synthetic_six)

    collapsed = qualifying_models_by_grade(
        (
            "advanced",
            "professional",
            "efficient",
            "advanced-open",
            "professional-open",
            "efficient-open",
        )
    )
    assert collapsed == (
        ("advanced", "Advanced", ("moonshotai/kimi-k3", "openai/gpt-6-sol")),
        (
            "professional",
            "Professional",
            (
                "deepseek/deepseek-v4.1-flash-1017",
                "z-ai/glm-5.2",
                "google/gemini-3.8-flash",
            ),
        ),
        (
            "efficient",
            "Efficient",
            ("deepseek/deepseek-v4-flash-0731", "openai/gpt-6-luna"),
        ),
    )

    open_only = qualifying_models_by_grade(("advanced-open",))
    assert open_only == (
        ("advanced-open", "Advanced (open)", ("moonshotai/kimi-k3", "openai/gpt-6-sol")),
    )


def test_csrf_token_is_bound_to_session_user_and_provider() -> None:
    session_a = AuthSession(
        hash="sess-hash-a",
        salt="salt-a",
        secret_hash="secret-key-a",  # noqa: S106 - test fixture key
        lookup_hash="lookup-a",
        user_id="user-1",
        workspace_id="ws-1",
        provider="email",
        label="a@example.com",
    )
    session_b = AuthSession(
        hash="sess-hash-b",
        salt="salt-b",
        secret_hash="secret-key-b",  # noqa: S106 - test fixture key
        lookup_hash="lookup-b",
        user_id="user-1",
        workspace_id="ws-1",
        provider="email",
        label="a@example.com",
    )
    expected = hmac.new(
        b"secret-key-a",
        b"pool-offers:sess-hash-a:user-1:chutes",
        hashlib.sha256,
    ).hexdigest()
    tok = pool_offers_csrf_token(session_a, "user-1", "chutes")
    assert tok == expected
    assert tok != pool_offers_csrf_token(session_a, "user-1", "tinfoil")
    assert tok != pool_offers_csrf_token(session_a, "user-2", "chutes")
    assert tok != pool_offers_csrf_token(session_b, "user-1", "chutes")


def test_selling_allowed_is_the_shared_check() -> None:
    """The pages ask the same check as the gateway's routes (tests/test_token_auction_access.py)."""
    assert selling_allowed is access.selling_allowed


def test_can_be_offered_requires_configured_grade_and_offerable_pair(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        offerable,
        "offerable_pairs",
        lambda: (
            OfferablePair("advanced", "chutes", "moonshotai/kimi-k3"),
            OfferablePair("efficient", "chutes", "deepseek/deepseek-v4-flash-0731"),
        ),
    )
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_grades="advanced,professional",
    )
    assert can_be_offered(cfg, "advanced", "chutes", "moonshotai/kimi-k3") is True
    assert can_be_offered(cfg, "efficient", "chutes", "deepseek/deepseek-v4-flash-0731") is False
    assert can_be_offered(cfg, "professional", "chutes", "z-ai/glm-5.2") is False


def test_numeric_parsers_enforce_64_char_limit_before_stripping() -> None:
    # 64 characters (including leading whitespace) is accepted when otherwise valid.
    percent_64 = (" " * 62) + "85"
    price_64 = (" " * 60) + "0.36"
    capacity_64 = (" " * 62) + "10"
    assert len(percent_64) == 64
    assert len(price_64) == 64
    assert len(capacity_64) == 64
    assert parse_limit_percent_bps(percent_64) == 8_500
    assert parse_limit_price(price_64) == 36_000_000
    assert parse_capacity(capacity_64) == 10

    # 65 characters is refused immediately, even if stripping would leave valid text.
    percent_65 = (" " * 63) + "85"
    price_65 = (" " * 61) + "0.36"
    capacity_65 = (" " * 63) + "10"
    assert len(percent_65) == 65
    assert len(price_65) == 65
    assert len(capacity_65) == 65
    with pytest.raises(PoolInputError):
        parse_limit_percent_bps(percent_65)
    with pytest.raises(PoolInputError):
        parse_limit_price(price_65)
    with pytest.raises(PoolInputError):
        parse_capacity(capacity_65)


def test_auction_service_book_pool_property_rejects_closed_or_missing_pool() -> None:
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url="postgresql://auction:pw@127.0.0.1:1/auction",
    )
    service = build_auction_service(cfg, store=InMemoryStore())
    try:
        # Without opening a real socket, simulate missing book pool -> AuctionUnavailable.
        service._book_pool = None
        with pytest.raises(AuctionUnavailable):
            _ = service.book_pool
    finally:
        service.close()

    with pytest.raises(AuctionUnavailable):
        _ = service.book_pool


def test_a1_unavailable_errors_include_new_pool_and_interface_errors() -> None:
    expected = (
        AuctionUnavailable,
        ViewTimeout,
        ViewUnavailable,
        psycopg.OperationalError,
        psycopg.InterfaceError,
        psycopg_pool.PoolTimeout,
        psycopg_pool.PoolClosed,
        psycopg.errors.UndefinedTable,
        psycopg.errors.UndefinedColumn,
        psycopg.errors.InsufficientPrivilege,
    )
    for err_cls in expected:
        assert err_cls in UNAVAILABLE_ERRORS, err_cls

    instances: tuple[Exception, ...] = (
        AuctionUnavailable("disabled"),
        ViewTimeout("timed out"),
        ViewUnavailable("pool unavailable"),
        psycopg.OperationalError("connection refused"),
        psycopg.InterfaceError("connection closed"),
        psycopg_pool.PoolTimeout("pool exhausted"),
        psycopg_pool.PoolClosed("pool closed"),
        psycopg.errors.UndefinedTable("missing table"),
        psycopg.errors.UndefinedColumn("missing column"),
        psycopg.errors.InsufficientPrivilege("permission denied"),
    )
    for exc in instances:
        with pytest.raises(HTTPException) as exc_info:
            call_exchange(lambda err=exc: (_ for _ in ()).throw(err))  # type: ignore[misc]
        assert exc_info.value.status_code == 503
        assert exc_info.value.headers == {"Retry-After": "30"}
        assert isinstance(exc_info.value, pool_portal.PoolUnavailableError)

        # FakeBook, FakeViews, and FakeExchange doorway can each raise every error.
        fake = FakeExchange()
        fake.book.errors["get_offer"] = exc
        with pytest.raises(type(exc)):
            fake.book.get_offer("off-1")

        fake.views.errors["offers_for_provider"] = exc
        with pytest.raises(type(exc)):
            fake.views.offers_for_provider("chutes")

        fake.doorway_error = exc
        with pytest.raises(type(exc)):
            fake.as_exchange()


@pytest.mark.parametrize(
    "bad_at",
    [
        "2026-12-06T15:30:00Z\x00",
        "2026-12-06T15:30:00Z\x00trailing",
        "\x002026-12-06T15:30:00Z",
        "2026-12-06T15:30:00Z\n",
        "2026-12-06T15:30:00Z\r",
        "2026-12-06T15:30:00Z\t",
        "\t2026-12-06T15:30:00Z",
        "2026-12-06T15:30:00\x1fZ",
        "2026-12-06T15:30:00Z\x7f",
        "2026-12-06T15:30:00Z\x85",
    ],
)
def test_b1_parse_cursor_refuses_nul_and_control_characters_in_timestamp(bad_at: str) -> None:
    with pytest.raises(PoolInputError, match="Invalid cursor timestamp."):
        parse_cursor(bad_at, "grant-42")
    # Plain surrounding ASCII spaces still parse cleanly.
    ts = datetime(2026, 12, 6, 15, 30, 0, tzinfo=UTC)
    assert parse_cursor(" 2026-12-06T15:30:00Z ", "grant-42") == (ts, "grant-42")


def test_utc_today_returns_plain_utc_date() -> None:
    before = datetime.now(UTC).date()
    got = pool_portal.utc_today()
    after = datetime.now(UTC).date()
    assert type(got) is date
    assert before <= got <= after


def test_top_grade_is_shown_as_sota() -> None:
    from trusted_router.pool_portal import grade_title

    assert [grade_title(g) for g in ("frontier", "advanced")] == ["SOTA", "Advanced"]
