"""Shared helpers for the Pool provider portal: choices, parsing, formatting, and exchange doorway.

This module performs no I/O and opens no database connection on import.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, TypeVar

import psycopg
import psycopg_pool
from fastapi import HTTPException

from trusted_router.catalog_aliases import model_display_name
from trusted_router.catalog_registry import MODELS
from trusted_router.config import Settings
from trusted_router.storage_models import AuthSession
from trusted_router.token_auction import lifecycle, offerable, plain_grade, pricing
from trusted_router.token_auction.access import selling_allowed as selling_allowed
from trusted_router.token_auction.book import BookStopped
from trusted_router.token_auction.service import AuctionUnavailable
from trusted_router.token_auction.views import ViewTimeout, ViewUnavailable

log = logging.getLogger("trusted_router.pool_portal")

_T = TypeVar("_T")

UNAVAILABLE_ERRORS: tuple[type[BaseException], ...] = (
    AuctionUnavailable,
    BookStopped,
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

_MAX_IDENTIFIER_BYTES = 255
_MAX_NUMERIC_INPUT_CHARS = 64
_PRICE_UNITS_PER_INPUT_DOLLAR = Decimal(100_000_000)

_PERCENT_RE = re.compile(r"^[0-9]+(?:\.[0-9]{1,2})?$", re.ASCII)
_PRICE_RE = re.compile(r"^[0-9]+(?:\.[0-9]{1,8})?$", re.ASCII)
_CAPACITY_RE = re.compile(r"^[0-9]+$", re.ASCII)

_GRADE_TITLES: dict[str, str] = {
    "frontier": "SOTA",
    "advanced": "Advanced",
    "professional": "Professional",
    "efficient": "Efficient",
    "advanced-open": "Advanced (open)",
    "professional-open": "Professional (open)",
    "efficient-open": "Efficient (open)",
}


class PoolInputError(ValueError):
    """Raised when user-supplied Pool form or query input is invalid."""


class PoolUnavailableError(HTTPException):
    """HTTP 503 raised when the Pool exchange cannot be reached."""

    def __init__(self) -> None:
        super().__init__(
            status_code=503,
            detail="Pool is temporarily unavailable",
            headers={"Retry-After": "30"},
        )


@dataclass(frozen=True, slots=True)
class OfferChoice:
    """One model a provider may offer in Pool, bound to its fixed grade."""

    grade: str
    provider: str
    model: str
    display_name: str

    @property
    def value(self) -> str:
        return f"{self.grade}|{self.model}"


@dataclass(frozen=True, slots=True)
class PoolExchange:
    """Exchange doorway used by the Pool portal routes."""

    book: Any
    views: Any
    index_level: Callable[[str], int | None]


def pool_exchange(settings: Settings) -> PoolExchange:
    """Return the live Pool exchange book, portal views, and index reader."""
    from trusted_router.token_auction.portal_views import PortalViews
    from trusted_router.token_auction.service import get_auction_service

    service = get_auction_service(settings)
    return PoolExchange(
        book=service.book,
        views=PortalViews(service.book_pool),
        index_level=service.index_level,
    )


def can_be_offered(settings: Settings, grade: str, provider: str, model: str) -> bool:
    """Return True iff ``grade`` is configured for Pool and ``(grade, provider, model)`` is offerable."""
    return grade in settings.auction_grade_list and offerable.is_offerable(grade, provider, model)


def grade_title(grade: str) -> str:
    """Human-readable label for a capability grade."""
    return _GRADE_TITLES.get(grade, grade.capitalize())


def offer_choices(provider: str, grades: Sequence[str]) -> tuple[OfferChoice, ...]:
    """Return the models ``provider`` may offer across the configured ``grades``."""
    grade_rank = {grade: idx for idx, grade in enumerate(grades)}
    pairs = [
        pair
        for pair in offerable.offerable_for_provider(provider)
        if pair.grade in grade_rank
    ]
    pairs.sort(key=lambda pair: grade_rank[pair.grade])
    choices: list[OfferChoice] = []
    for pair in pairs:
        model_info = MODELS.get(pair.model)
        display_name = model_display_name(model_info) if model_info is not None else pair.model
        choices.append(
            OfferChoice(
                grade=pair.grade,
                provider=pair.provider,
                model=pair.model,
                display_name=display_name,
            )
        )
    return tuple(choices)


def qualifying_models_by_grade(
    grades: Sequence[str],
) -> tuple[tuple[str, str, tuple[str, ...]], ...]:
    """Return ``(grade, title, model_ids)`` for configured grades with qualifying models.

    Plain and open grades share one model list, so when both are configured
    they are shown once under the plain grade instead of repeating the list.
    """
    pairs = offerable.offerable_pairs()
    grade_set = set(grades)
    grouped: list[tuple[str, list[str]]] = []
    group_index: dict[str, int] = {}
    for grade in grades:
        base = plain_grade(grade)
        key = base if base in grade_set else grade
        idx = group_index.get(key)
        if idx is None:
            group_index[key] = len(grouped)
            grouped.append((key, [grade]))
        else:
            grouped[idx][1].append(grade)

    result: list[tuple[str, str, tuple[str, ...]]] = []
    for display_grade, member_grades in grouped:
        seen: set[str] = set()
        models: list[str] = []
        for member in member_grades:
            for pair in pairs:
                if pair.grade == member and pair.model not in seen:
                    seen.add(pair.model)
                    models.append(pair.model)
        if models:
            result.append((display_grade, grade_title(display_grade), tuple(models)))
    return tuple(result)


def parse_limit_percent_bps(raw: str) -> int:
    """Parse a positive percentage of the grade index into basis points (1..MAX_PERCENT_BPS)."""
    if not isinstance(raw, str):
        raise PoolInputError("Percent of index must be text.")
    if len(raw) > _MAX_NUMERIC_INPUT_CHARS:
        raise PoolInputError("Percent of index is too long.")
    text = raw.strip()
    if text.endswith("%"):
        text = text[:-1].strip()
    if not _PERCENT_RE.fullmatch(text):
        raise PoolInputError("Enter a positive percentage with at most two decimal places.")
    bps = int(Decimal(text) * Decimal(100))
    if not 1 <= bps <= pricing.MAX_PERCENT_BPS:
        raise PoolInputError("Percentage is out of range.")
    return bps


def parse_limit_price(raw: str) -> int:
    """Parse dollars per million input tokens into microdollars per billion weighted tokens."""
    if not isinstance(raw, str):
        raise PoolInputError("Fixed price must be text.")
    if len(raw) > _MAX_NUMERIC_INPUT_CHARS:
        raise PoolInputError("Fixed price is too long.")
    text = raw.strip()
    if text.startswith("$"):
        text = text[1:].strip()
    if not _PRICE_RE.fullmatch(text):
        raise PoolInputError(
            "Enter a positive dollar rate per million input tokens with at most eight decimals."
        )
    price = int(Decimal(text) * _PRICE_UNITS_PER_INPUT_DOLLAR)
    if not 1 <= price <= pricing.MAX_PRICE:
        raise PoolInputError("Fixed price is out of range.")
    return price


def parse_offer_limit(
    limit_kind: str,
    limit_percent: str,
    limit_price: str,
) -> tuple[int | None, int | None]:
    """Parse ``(limit_price, limit_bps)`` reading only the field named by ``limit_kind``."""
    kind = limit_kind.strip() if isinstance(limit_kind, str) else ""
    if kind == "percent":
        return (None, parse_limit_percent_bps(limit_percent))
    if kind == "price":
        return (parse_limit_price(limit_price), None)
    raise PoolInputError("Choose percentage of index or fixed price.")


def parse_capacity(raw: str) -> int:
    """Parse a non-negative whole concurrency ceiling (0..MAX_OFFER_CONCURRENCY)."""
    if not isinstance(raw, str):
        raise PoolInputError("Concurrency must be text.")
    if len(raw) > _MAX_NUMERIC_INPUT_CHARS:
        raise PoolInputError("Concurrency is too long.")
    text = raw.strip()
    if not _CAPACITY_RE.fullmatch(text):
        raise PoolInputError("Enter a whole number for concurrency.")
    value = int(text)
    if not 0 <= value <= lifecycle.MAX_OFFER_CONCURRENCY:
        raise PoolInputError("Concurrency is out of range.")
    return value


def parse_cursor(
    before_at: str | None,
    before_id: str | None,
) -> tuple[datetime, str] | None:
    """Parse a ``(before_at, before_id)`` keyset cursor, or return None if neither is given."""
    has_at = before_at is not None and before_at != ""
    has_id = before_id is not None and before_id != ""
    if not has_at and not has_id:
        return None
    if not has_at or not has_id:
        raise PoolInputError("Both before_at and before_id are required.")
    assert before_at is not None and before_id is not None
    if any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in before_at):
        raise PoolInputError("Invalid cursor timestamp.")
    raw_at = before_at.strip()
    if not raw_at or len(raw_at) > 64:
        raise PoolInputError("Invalid cursor timestamp.")
    try:
        parsed = datetime.fromisoformat(raw_at)
    except ValueError as exc:
        raise PoolInputError("Invalid cursor timestamp.") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise PoolInputError("Cursor timestamp must include a timezone offset.")
    try:
        utc_ts = parsed.astimezone(UTC)
    except OverflowError as exc:
        raise PoolInputError("Cursor timestamp is out of range.") from exc
    if "\x00" in before_id:
        raise PoolInputError("Invalid cursor identifier.")
    try:
        encoded_id = before_id.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise PoolInputError("Invalid cursor identifier.") from exc
    if not encoded_id or len(encoded_id) > _MAX_IDENTIFIER_BYTES:
        raise PoolInputError("Invalid cursor identifier.")
    return (utc_ts, before_id)


def format_percent_bps(bps: int) -> str:
    """Render basis points as a human-readable percentage, e.g. ``85%`` or ``5.5%``."""
    return f"{format_percent_bps_input(bps)}%"


def format_percent_bps_input(bps: int) -> str:
    """Render basis points as a plain decimal percentage without ``%``."""
    sign = "-" if bps < 0 else ""
    whole, frac = divmod(abs(int(bps)), 100)
    if frac == 0:
        return f"{sign}{whole}"
    return f"{sign}{whole}.{frac:02d}".rstrip("0")


def format_fee_percent(fee_bps: int) -> str:
    """Render the exchange fee in basis points as a percentage (e.g. ``5.5%``)."""
    return format_percent_bps(fee_bps)


def format_dollar_rate(dollars: Decimal) -> str:
    """Format a dollar rate with four significant figures and at least two decimal places, no exponent."""
    if dollars == 0:
        return "$0.00"
    sign = "-" if dollars < 0 else ""
    magnitude = abs(dollars)
    places = max(2, 3 - magnitude.adjusted())
    quantum = Decimal(1).scaleb(-places)
    rounded = magnitude.quantize(quantum, rounding=ROUND_HALF_UP)
    rendered = f"{rounded:.{places}f}"
    whole, frac = rendered.split(".")
    frac = frac.rstrip("0")
    if len(frac) < 2:
        frac = frac.ljust(2, "0")
    return f"{sign}${whole}.{frac}"


def format_price_rates(price: int) -> tuple[str, str]:
    """Return ``(input_dollars_per_m, output_dollars_per_m)`` for a Pool price."""
    input_dollars = Decimal(price) / _PRICE_UNITS_PER_INPUT_DOLLAR
    output_dollars = Decimal(price * 4) / _PRICE_UNITS_PER_INPUT_DOLLAR
    return (format_dollar_rate(input_dollars), format_dollar_rate(output_dollars))


def format_fixed_price_input(price: int) -> str:
    """Render a Pool price as dollars per million input tokens for form inputs (no exponent)."""
    whole, frac = divmod(int(price), 100_000_000)
    frac_text = f"{frac:08d}".rstrip("0")
    if len(frac_text) < 2:
        frac_text = frac_text.ljust(2, "0")
    return f"{whole}.{frac_text}"


def format_money(microdollars: int) -> str:
    """Format an integer microdollar amount with at least two decimal places and exact sub-cent digits."""
    amount = int(microdollars)
    sign = "-" if amount < 0 else ""
    whole, frac = divmod(abs(amount), 1_000_000)
    frac_text = f"{frac:06d}".rstrip("0")
    if len(frac_text) < 2:
        frac_text = frac_text.ljust(2, "0")
    return f"{sign}${whole}.{frac_text}"


def format_count(value: int) -> str:
    """Format an integer count with thousands separators for HTML display."""
    return f"{int(value):,}"


def utc_today() -> date:
    """Return today's UTC calendar date."""
    return datetime.now(UTC).date()


def format_utc_datetime(value: datetime) -> str:
    """Format a timezone-aware datetime as a compact UTC timestamp."""
    return value.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")


def format_iso_utc(value: datetime) -> str:
    """Format a timezone-aware datetime as RFC 3339 UTC with full microsecond precision."""
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def pool_offers_csrf_token(session: AuthSession, user_id: str, provider: str) -> str:
    """Compute the per-(session, user, provider) HMAC confirmation token for Pool POST forms."""
    return hmac.new(
        session.secret_hash.encode("utf-8"),
        f"pool-offers:{session.hash}:{user_id}:{provider}".encode(),
        hashlib.sha256,
    ).hexdigest()


def call_exchange(fn: Callable[[], _T]) -> _T:
    """Run an exchange call, turning Pool unavailability into HTTP 503."""
    try:
        return fn()
    except UNAVAILABLE_ERRORS:
        log.exception("pool_portal.exchange_unavailable")
        raise PoolUnavailableError() from None
