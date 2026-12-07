"""In-memory test doubles for the Pool exchange (book, portal views, index levels).

Helper module shared by the provider Pool route and page tests. Not a test file.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

from trusted_router.pool_portal import PoolExchange
from trusted_router.token_auction import lifecycle, pricing
from trusted_router.token_auction.book import (
    MAX_IDENTIFIER_BYTES,
    ConflictError,
    NotFoundError,
    Offer,
    RuleError,
)
from trusted_router.token_auction.lifecycle import (
    OFFER_PAUSED_FOR_ERRORS,
    GrantStatus,
    OfferStatus,
    is_whole,
)
from trusted_router.token_auction.views import (
    MAX_DAILY_DAYS,
    MAX_FILLS_LIMIT,
    MAX_OFFERS_LIMIT,
    SellerDay,
    SellerFill,
)


def _check_id(value: object, name: str) -> str:
    if not isinstance(value, str):
        raise RuleError(f"{name} must be a string")
    if "\x00" in value:
        raise RuleError(f"{name} cannot contain NUL characters")
    encoded = value.encode("utf-8")
    if not encoded:
        raise RuleError(f"{name} must be a non-empty string")
    if len(encoded) > MAX_IDENTIFIER_BYTES:
        raise RuleError(f"{name} must be at most {MAX_IDENTIFIER_BYTES} UTF-8 bytes")
    return value


def _check_limit(limit_price: int | None, limit_bps: int | None) -> None:
    if (limit_price is None) == (limit_bps is None):
        raise RuleError("an offer needs exactly one of limit_price or limit_bps")
    if limit_price is not None:
        if not is_whole(limit_price) or not 1 <= limit_price <= pricing.MAX_PRICE:
            raise RuleError("limit_price out of range")
    if limit_bps is not None:
        if not is_whole(limit_bps) or not 1 <= limit_bps <= pricing.MAX_PERCENT_BPS:
            raise RuleError("limit_bps out of range")


def _check_concurrency(max_concurrency: int) -> None:
    if not is_whole(max_concurrency) or not 0 <= max_concurrency <= lifecycle.MAX_OFFER_CONCURRENCY:
        raise RuleError("max_concurrency out of range")


class FakeBook:
    """In-memory offer book enforcing the same rules and errors as ``AuctionBook``."""

    def __init__(
        self,
        *,
        grades: set[str] | None = None,
        now: datetime | None = None,
    ) -> None:
        self.grades: set[str] = (
            set(grades)
            if grades is not None
            else {"advanced", "professional", "efficient"}
        )
        self.offers: dict[str, Offer] = {}
        self._sequence = 0
        self._now = now or datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
        self.errors: dict[str, Exception] = {}

    def _tick(self) -> datetime:
        self._now = self._now + timedelta(seconds=1)
        return self._now

    def _next_seq(self) -> int:
        self._sequence += 1
        return self._sequence

    def _maybe_raise(self, method: str) -> None:
        err = self.errors.get(method)
        if err is not None:
            raise err

    def get_offer(self, offer_id: str) -> Offer | None:
        self._maybe_raise("get_offer")
        _check_id(offer_id, "offer_id")
        return self.offers.get(offer_id)

    def place_offer(
        self,
        *,
        offer_id: str,
        grade: str,
        owner: str,
        provider: str,
        model: str,
        max_concurrency: int,
        limit_price: int | None = None,
        limit_bps: int | None = None,
        reveal_provider: bool = False,
    ) -> Offer:
        self._maybe_raise("place_offer")
        _check_id(offer_id, "offer_id")
        _check_id(grade, "grade")
        _check_id(owner, "owner")
        _check_id(provider, "provider")
        _check_id(model, "model")
        _check_limit(limit_price, limit_bps)
        _check_concurrency(max_concurrency)
        if not isinstance(reveal_provider, bool):
            raise RuleError("reveal_provider must be a bool")
        if grade not in self.grades:
            raise NotFoundError(f"grade {grade!r} does not exist")
        if offer_id in self.offers:
            raise ConflictError(f"offer {offer_id!r} already exists")
        for existing in self.offers.values():
            if (
                existing.status is not OfferStatus.WITHDRAWN
                and existing.provider == provider
                and existing.model == model
                and existing.grade == grade
            ):
                raise ConflictError(
                    f"provider {provider!r} already has an active offer for model "
                    f"{model!r} in grade {grade!r}"
                )
        ts = self._tick()
        offer = Offer(
            offer_id=offer_id,
            grade=grade,
            owner=owner,
            provider=provider,
            model=model,
            status=OfferStatus.PAUSED,
            paused_for="",
            limit_price=limit_price,
            limit_bps=limit_bps,
            max_concurrency=max_concurrency,
            in_flight=0,
            reveal_provider=reveal_provider,
            sequence=self._next_seq(),
            created_at=ts,
            updated_at=ts,
        )
        self.offers[offer_id] = offer
        return offer

    def _require_offer(self, offer_id: str) -> Offer:
        _check_id(offer_id, "offer_id")
        offer = self.offers.get(offer_id)
        if offer is None:
            raise NotFoundError(f"offer {offer_id!r} does not exist")
        return offer

    def resume_offer(self, offer_id: str) -> Offer:
        self._maybe_raise("resume_offer")
        offer = self._require_offer(offer_id)
        if offer.status is OfferStatus.WITHDRAWN:
            raise RuleError(f"withdrawn offer {offer_id!r} cannot be resumed")
        if offer.status is OfferStatus.SUSPENDED:
            raise RuleError(
                f"suspended offer {offer_id!r} cannot be resumed until its suspension is lifted"
            )
        if offer.status is OfferStatus.LIVE:
            return offer
        updated = replace(
            offer,
            status=OfferStatus.LIVE,
            paused_for="",
            updated_at=self._tick(),
        )
        self.offers[offer_id] = updated
        return updated

    def pause_offer(self, offer_id: str, *, paused_for: str = "") -> Offer:
        self._maybe_raise("pause_offer")
        if paused_for not in ("", OFFER_PAUSED_FOR_ERRORS):
            raise RuleError(f"invalid paused_for {paused_for!r}")
        offer = self._require_offer(offer_id)
        if offer.status is OfferStatus.WITHDRAWN:
            raise RuleError(f"withdrawn offer {offer_id!r} cannot be paused")
        if offer.status is OfferStatus.SUSPENDED:
            raise RuleError(f"suspended offer {offer_id!r} cannot be paused")
        if offer.status is OfferStatus.PAUSED:
            if paused_for == OFFER_PAUSED_FOR_ERRORS and offer.paused_for != OFFER_PAUSED_FOR_ERRORS:
                updated = replace(offer, paused_for=paused_for, updated_at=self._tick())
                self.offers[offer_id] = updated
                return updated
            return offer
        updated = replace(
            offer,
            status=OfferStatus.PAUSED,
            paused_for=paused_for,
            updated_at=self._tick(),
        )
        self.offers[offer_id] = updated
        return updated

    def suspend_offer(self, offer_id: str) -> Offer:
        offer = self._require_offer(offer_id)
        if offer.status is OfferStatus.WITHDRAWN:
            raise RuleError(f"withdrawn offer {offer_id!r} cannot be suspended")
        if offer.status is OfferStatus.SUSPENDED:
            return offer
        updated = replace(
            offer,
            status=OfferStatus.SUSPENDED,
            paused_for="",
            updated_at=self._tick(),
        )
        self.offers[offer_id] = updated
        return updated

    def withdraw_offer(self, offer_id: str) -> Offer:
        self._maybe_raise("withdraw_offer")
        offer = self._require_offer(offer_id)
        if offer.status is OfferStatus.WITHDRAWN:
            return offer
        updated = replace(
            offer,
            status=OfferStatus.WITHDRAWN,
            paused_for="",
            updated_at=self._tick(),
        )
        self.offers[offer_id] = updated
        return updated

    def change_offer_limit(
        self,
        offer_id: str,
        *,
        limit_price: int | None = None,
        limit_bps: int | None = None,
    ) -> Offer:
        self._maybe_raise("change_offer_limit")
        _check_limit(limit_price, limit_bps)
        offer = self._require_offer(offer_id)
        if offer.status is OfferStatus.WITHDRAWN:
            raise RuleError(f"withdrawn offer {offer_id!r} cannot change its limit")
        updated = replace(
            offer,
            limit_price=limit_price,
            limit_bps=limit_bps,
            sequence=self._next_seq(),
            updated_at=self._tick(),
        )
        self.offers[offer_id] = updated
        return updated

    def change_offer_capacity(self, offer_id: str, max_concurrency: int) -> Offer:
        self._maybe_raise("change_offer_capacity")
        _check_concurrency(max_concurrency)
        offer = self._require_offer(offer_id)
        if offer.status is OfferStatus.WITHDRAWN:
            raise RuleError(f"withdrawn offer {offer_id!r} cannot change its capacity")
        updated = replace(
            offer,
            max_concurrency=max_concurrency,
            updated_at=self._tick(),
        )
        self.offers[offer_id] = updated
        return updated

    def set_in_flight(self, offer_id: str, in_flight: int) -> Offer:
        offer = self._require_offer(offer_id)
        updated = replace(offer, in_flight=in_flight)
        self.offers[offer_id] = updated
        return updated


class FakeViews:
    """In-memory portal views backed by a ``FakeBook`` and canned fill/day rows."""

    def __init__(self, book: FakeBook) -> None:
        self.book = book
        self.fills: dict[tuple[str, str], list[SellerFill]] = {}
        self.daily: dict[tuple[str, str], list[SellerDay]] = {}
        self.offers_calls: list[tuple[str, int]] = []
        self.fills_calls: list[tuple[str, str, int, tuple[datetime, str] | None]] = []
        self.daily_calls: list[tuple[str, str, int]] = []
        self.errors: dict[str, Exception] = {}

    def _maybe_raise(self, method: str) -> None:
        err = self.errors.get(method)
        if err is not None:
            raise err

    def offers_for_provider(self, provider: str, *, limit: int = 200) -> tuple[Offer, ...]:
        self._maybe_raise("offers_for_provider")
        _check_id(provider, "provider")
        if not 1 <= limit <= MAX_OFFERS_LIMIT:
            raise RuleError("limit out of range")
        self.offers_calls.append((provider, limit))
        matching = [
            offer
            for offer in self.book.offers.values()
            if offer.provider == provider and offer.status is not OfferStatus.WITHDRAWN
        ]
        matching.sort(key=lambda offer: (offer.model, offer.grade))
        return tuple(matching[:limit])

    def provider_fills(
        self,
        seller: str,
        provider: str,
        *,
        limit: int = 50,
        before: tuple[datetime, str] | None = None,
    ) -> tuple[SellerFill, ...]:
        self._maybe_raise("provider_fills")
        _check_id(seller, "seller")
        _check_id(provider, "provider")
        if not 1 <= limit <= MAX_FILLS_LIMIT:
            raise RuleError("limit out of range")
        self.fills_calls.append((seller, provider, limit, before))
        rows = sorted(
            self.fills.get((seller, provider), ()),
            key=lambda fill: (fill.created_at.astimezone(UTC), fill.grant_id),
            reverse=True,
        )
        if before is not None:
            before_ts = before[0].astimezone(UTC)
            before_id = before[1]
            rows = [
                fill
                for fill in rows
                if (fill.created_at.astimezone(UTC), fill.grant_id) < (before_ts, before_id)
            ]
        return tuple(rows[:limit])

    def provider_daily(
        self,
        seller: str,
        provider: str,
        *,
        days: int = 30,
    ) -> tuple[SellerDay, ...]:
        self._maybe_raise("provider_daily")
        _check_id(seller, "seller")
        _check_id(provider, "provider")
        if not 1 <= days <= MAX_DAILY_DAYS:
            raise RuleError("days out of range")
        self.daily_calls.append((seller, provider, days))
        rows = sorted(
            self.daily.get((seller, provider), ()),
            key=lambda item: item.day,
            reverse=True,
        )
        return tuple(rows[:days])


class FakeExchange:
    """Bundle of ``FakeBook``, ``FakeViews``, and configurable grade index levels."""

    def __init__(
        self,
        *,
        grades: set[str] | None = None,
        index_levels: dict[str, int | None] | None = None,
    ) -> None:
        self.book = FakeBook(grades=grades)
        self.views = FakeViews(self.book)
        self.index_levels: dict[str, int | None] = (
            dict(index_levels)
            if index_levels is not None
            else {
                "advanced": 266_000_000,
                "professional": 133_000_000,
                "efficient": 40_000_000,
            }
        )
        self.index_error: Exception | None = None

    def index_level(self, grade: str) -> int | None:
        if self.index_error is not None:
            raise self.index_error
        return self.index_levels.get(grade)

    def as_exchange(self) -> PoolExchange:
        return PoolExchange(
            book=self.book,
            views=self.views,
            index_level=self.index_level,
        )


def make_seller_fill(
    *,
    grant_id: str = "grant-1",
    clear_id: int = 10,
    grade: str = "professional",
    offer_id: str = "offer-1",
    model: str = "deepseek/deepseek-v4.1-flash-1017",
    quantity: int = 4,
    price: int = 35_945_945,
    status: GrantStatus = GrantStatus.SETTLED,
    delivered_quantity: int = 4,
    weighted_tokens: int = 100_000,
    charged_microdollars: int = 3_595,
    earned_microdollars: int = 3_398,
    fee_microdollars: int = 197,
    created_at: datetime | None = None,
    updated_at: datetime | None = None,
) -> SellerFill:
    ts = created_at or datetime(2026, 12, 6, 15, 30, 0, tzinfo=UTC)
    upd = updated_at or ts + timedelta(seconds=30)
    return SellerFill(
        grant_id=grant_id,
        clear_id=clear_id,
        grade=grade,
        offer_id=offer_id,
        model=model,
        quantity=quantity,
        price=price,
        status=status,
        delivered_quantity=delivered_quantity,
        weighted_tokens=weighted_tokens,
        charged_microdollars=charged_microdollars,
        earned_microdollars=earned_microdollars,
        fee_microdollars=fee_microdollars,
        created_at=ts,
        updated_at=upd,
    )


def make_seller_day(**overrides: Any) -> SellerDay:
    from datetime import date

    defaults: dict[str, Any] = {
        "day": date(2026, 12, 6),
        "fills": 3,
        "delivered_requests": 12,
        "weighted_tokens": 300_000,
        "charged_microdollars": 10_785,
        "earned_microdollars": 10_192,
        "fee_microdollars": 593,
    }
    defaults.update(overrides)
    return SellerDay(**defaults)
