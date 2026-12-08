"""In-memory test doubles for the Pool exchange (book, portal views, index levels).

Helper module shared by the provider Pool route and page tests. Not a test file.
"""

from __future__ import annotations

from collections.abc import Set as AbstractSet
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any

from trusted_router.pool_portal import PoolExchange
from trusted_router.token_auction import lifecycle, plain_grade, pricing
from trusted_router.token_auction.book import (
    MAX_IDENTIFIER_BYTES,
    ConflictError,
    NotFoundError,
    Offer,
    Order,
    RuleError,
)
from trusted_router.token_auction.lifecycle import (
    OFFER_PAUSED_FOR_ERRORS,
    GrantStatus,
    OfferStatus,
    OnDeadline,
    OrderState,
    OrderStatus,
    is_whole,
)
from trusted_router.token_auction.views import (
    MAX_DAILY_DAYS,
    MAX_FILLS_LIMIT,
    MAX_OFFERS_LIMIT,
    MAX_ORDERS_LIMIT,
    BuyerFill,
    SellerDay,
    SellerFill,
)


def _check_id(value: object, name: str) -> str:
    if not isinstance(value, str):
        raise RuleError(f"{name} must be a string")
    if "\x00" in value:
        raise RuleError(f"{name} cannot contain NUL characters")
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise RuleError(f"{name} must be valid UTF-8") from exc
    if not encoded:
        raise RuleError(f"{name} must be a non-empty string")
    if len(encoded) > MAX_IDENTIFIER_BYTES:
        raise RuleError(f"{name} must be at most {MAX_IDENTIFIER_BYTES} UTF-8 bytes")
    return value


def _check_cursor(value: object, name: str, id_name: str) -> tuple[datetime, str]:
    if not isinstance(value, tuple) or len(value) != 2:
        raise RuleError(f"{name} must be a (datetime, {id_name}) pair")
    ts_raw, id_raw = value
    if not isinstance(ts_raw, datetime):
        raise RuleError(f"{name}[0] must be a timezone-aware datetime")
    if ts_raw.tzinfo is None or ts_raw.utcoffset() is None:
        raise RuleError(f"{name}[0] must be timezone-aware")
    try:
        ts = ts_raw.astimezone(UTC)
    except OverflowError as exc:
        raise RuleError(f"{name}[0] is out of range for UTC conversion") from exc
    item_id = _check_id(id_raw, id_name)
    return ts, item_id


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


def _check_plain_date(value: object, name: str) -> date:
    if not isinstance(value, date) or type(value) is not date:
        raise RuleError(f"{name} must be a date")
    return value


def _settled_period_bounds(today: date, days: int) -> tuple[datetime, datetime]:
    today_start = datetime(today.year, today.month, today.day, tzinfo=UTC)
    return today_start - timedelta(days=days - 1), today_start + timedelta(days=1)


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
            else {
                "advanced",
                "professional",
                "efficient",
                "advanced-open",
                "professional-open",
                "efficient-open",
            }
        )
        self.offers: dict[str, Offer] = {}
        self._sequence = 0
        self._now = now or datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
        self.errors: dict[str, Exception] = {}
        self.calls: list[tuple[str, str]] = []
        self.mutating_calls: list[tuple[str, str]] = []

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
        self.calls.append(("get_offer", offer_id))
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
        self.calls.append(("place_offer", offer_id))
        self.mutating_calls.append(("place_offer", offer_id))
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
        self.calls.append(("resume_offer", offer_id))
        self.mutating_calls.append(("resume_offer", offer_id))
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
        self.calls.append(("pause_offer", offer_id))
        self.mutating_calls.append(("pause_offer", offer_id))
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
        self.calls.append(("suspend_offer", offer_id))
        self.mutating_calls.append(("suspend_offer", offer_id))
        self._maybe_raise("suspend_offer")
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
        self.calls.append(("withdraw_offer", offer_id))
        self.mutating_calls.append(("withdraw_offer", offer_id))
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
        self.calls.append(("change_offer_limit", offer_id))
        self.mutating_calls.append(("change_offer_limit", offer_id))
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
        self.calls.append(("change_offer_capacity", offer_id))
        self.mutating_calls.append(("change_offer_capacity", offer_id))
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
        self.fills_calls: list[
            tuple[str, str, int, tuple[datetime, str] | None, int | None, date | None]
        ] = []
        self.daily_calls: list[tuple[str, str, int, date]] = []
        self.orders: list[Order] = []
        self.buyer_fills: dict[str, list[BuyerFill]] = {}
        self.list_orders_calls: list[
            tuple[
                str,
                int,
                tuple[datetime, str] | None,
                OrderStatus | AbstractSet[OrderStatus] | None,
            ]
        ] = []
        self.get_order_for_calls: list[tuple[str, str]] = []
        self.order_fills_calls: list[tuple[str, str]] = []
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
        days: int | None = None,
        today: date | None = None,
    ) -> tuple[SellerFill, ...]:
        self._maybe_raise("provider_fills")
        _check_id(seller, "seller")
        _check_id(provider, "provider")
        if not is_whole(limit) or not 1 <= limit <= MAX_FILLS_LIMIT:
            raise RuleError("limit out of range")
        if (days is None) != (today is None):
            raise RuleError("days and today must be given together")
        if days is not None:
            if not is_whole(days) or not 1 <= days <= MAX_DAILY_DAYS:
                raise RuleError("days out of range")
            today = _check_plain_date(today, "today")
        cursor = _check_cursor(before, "before", "grant_id") if before is not None else None
        self.fills_calls.append((seller, provider, limit, before, days, today))
        rows = list(self.fills.get((seller, provider), ()))
        if days is not None:
            assert today is not None
            start, end = _settled_period_bounds(today, days)
            rows = [
                fill
                for fill in rows
                if fill.status is GrantStatus.SETTLED
                and start <= fill.updated_at.astimezone(UTC) < end
            ]
        rows.sort(
            key=lambda fill: (fill.created_at.astimezone(UTC), fill.grant_id),
            reverse=True,
        )
        if cursor is not None:
            before_ts, before_id = cursor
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
        today: date,
    ) -> tuple[SellerDay, ...]:
        self._maybe_raise("provider_daily")
        _check_id(seller, "seller")
        _check_id(provider, "provider")
        if not is_whole(days) or not 1 <= days <= MAX_DAILY_DAYS:
            raise RuleError("days out of range")
        today = _check_plain_date(today, "today")
        self.daily_calls.append((seller, provider, days, today))
        start, end = _settled_period_bounds(today, days)
        start_day = start.date()
        if (seller, provider) in self.daily:
            rows = [
                item
                for item in self.daily[(seller, provider)]
                if start_day <= item.day <= today
            ]
            rows.sort(key=lambda item: item.day, reverse=True)
            return tuple(rows)
        grouped: dict[date, list[SellerFill]] = {}
        for fill in self.fills.get((seller, provider), ()):
            if fill.status is not GrantStatus.SETTLED:
                continue
            settled_at = fill.updated_at.astimezone(UTC)
            if start <= settled_at < end:
                grouped.setdefault(settled_at.date(), []).append(fill)
        return tuple(
            SellerDay(
                day=day,
                fills=len(day_fills),
                delivered_requests=sum(f.delivered_quantity for f in day_fills),
                weighted_tokens=sum(f.weighted_tokens for f in day_fills),
                charged_microdollars=sum(f.charged_microdollars for f in day_fills),
                earned_microdollars=sum(f.earned_microdollars for f in day_fills),
                fee_microdollars=sum(f.fee_microdollars for f in day_fills),
            )
            for day, day_fills in sorted(grouped.items(), reverse=True)
        )

    def list_orders(
        self,
        owner: str,
        *,
        limit: int = 50,
        before: tuple[datetime, str] | None = None,
        status: OrderStatus | AbstractSet[OrderStatus] | None = None,
    ) -> tuple[Order, ...]:
        self._maybe_raise("list_orders")
        _check_id(owner, "owner")
        if not is_whole(limit) or not 1 <= limit <= MAX_ORDERS_LIMIT:
            raise RuleError(f"limit must be between 1 and {MAX_ORDERS_LIMIT}")
        cursor = _check_cursor(before, "before", "order_id") if before is not None else None
        allowed_statuses: frozenset[OrderStatus] | None = None
        if status is not None:
            if isinstance(status, OrderStatus):
                allowed_statuses = frozenset({status})
            elif isinstance(status, AbstractSet):
                if not status or not all(isinstance(item, OrderStatus) for item in status):
                    raise RuleError(
                        "status must be an OrderStatus member or a set of OrderStatus members"
                    )
                allowed_statuses = frozenset(status)
            else:
                raise RuleError(
                    "status must be an OrderStatus member or a set of OrderStatus members"
                )
        self.list_orders_calls.append((owner, limit, before, status))
        rows = [
            order
            for order in self.orders
            if order.owner == owner
            and (allowed_statuses is None or order.state.status in allowed_statuses)
        ]
        rows.sort(
            key=lambda order: (order.created_at.astimezone(UTC), order.order_id),
            reverse=True,
        )
        if cursor is not None:
            before_ts, before_order_id = cursor
            rows = [
                order
                for order in rows
                if (order.created_at.astimezone(UTC), order.order_id) < (before_ts, before_order_id)
            ]
        return tuple(rows[:limit])

    def get_order_for(self, owner: str, order_id: str) -> Order:
        self._maybe_raise("get_order_for")
        _check_id(owner, "owner")
        _check_id(order_id, "order_id")
        self.get_order_for_calls.append((owner, order_id))
        for order in self.orders:
            if order.order_id == order_id and order.owner == owner:
                return order
        raise NotFoundError(f"order {order_id!r} does not exist")

    def order_fills(self, owner: str, order_id: str) -> tuple[BuyerFill, ...]:
        self._maybe_raise("order_fills")
        _check_id(owner, "owner")
        _check_id(order_id, "order_id")
        self.order_fills_calls.append((owner, order_id))
        if not any(order.order_id == order_id and order.owner == owner for order in self.orders):
            raise NotFoundError(f"order {order_id!r} does not exist")
        rows = sorted(
            self.buyer_fills.get(order_id, ()),
            key=lambda fill: (fill.created_at.astimezone(UTC), fill.grant_id),
        )
        return tuple(rows)


class FakeExchange:
    """Bundle of ``FakeBook``, ``FakeViews``, and configurable grade index levels."""

    def __init__(
        self,
        *,
        grades: set[str] | None = None,
        index_levels: dict[str, int | None] | None = None,
        now: datetime | None = None,
    ) -> None:
        self.book = FakeBook(grades=grades, now=now)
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
        self.doorway_error: Exception | None = None

    def index_level(self, grade: str) -> int | None:
        if self.index_error is not None:
            raise self.index_error
        if grade in self.index_levels:
            return self.index_levels[grade]
        return self.index_levels.get(plain_grade(grade))

    def as_exchange(self) -> PoolExchange:
        if self.doorway_error is not None:
            raise self.doorway_error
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


def make_order(
    *,
    order_id: str = "order-1",
    grade: str = "professional",
    owner: str = "ws-buyer-1",
    batch_id: str = "batch-1",
    api_key_hash: str = "keyhash-default",
    status: OrderStatus = OrderStatus.NEW,
    quantity: int = 10,
    open_quantity: int | None = None,
    granted_quantity: int | None = None,
    done_quantity: int | None = None,
    state: OrderState | None = None,
    limit_price: int = 35_945_945,
    limit_bps: int | None = 8_500,
    deadline: datetime | None = None,
    on_deadline: OnDeadline = OnDeadline.SPOT,
    hold_microdollars: int = 500_000,
    charged_microdollars: int = 0,
    sequence: int = 1,
    created_at: datetime | None = None,
    updated_at: datetime | None = None,
) -> Order:
    ts = created_at or datetime(2026, 12, 6, 15, 30, 0, tzinfo=UTC)
    upd = updated_at or ts + timedelta(seconds=10)
    dl = deadline or ts + timedelta(hours=2)
    if state is None:
        if status in (OrderStatus.PENDING_NEW, OrderStatus.NEW):
            default_open, default_granted, default_done = quantity, 0, 0
        elif status is OrderStatus.PARTIALLY_FILLED:
            default_open = max(1, quantity // 2)
            default_granted = 0
            default_done = quantity - default_open
        elif status is OrderStatus.FILLED:
            default_open, default_granted, default_done = 0, 0, quantity
        else:
            default_open, default_granted, default_done = 0, 0, 0
        state = OrderState(
            status=status,
            quantity=quantity,
            open=default_open if open_quantity is None else open_quantity,
            granted=default_granted if granted_quantity is None else granted_quantity,
            done=default_done if done_quantity is None else done_quantity,
        )
    return Order(
        order_id=order_id,
        grade=grade,
        owner=owner,
        batch_id=batch_id,
        api_key_hash=api_key_hash,
        state=state,
        limit_price=limit_price,
        limit_bps=limit_bps,
        deadline=dl,
        on_deadline=on_deadline,
        hold_microdollars=hold_microdollars,
        charged_microdollars=charged_microdollars,
        sequence=sequence,
        created_at=ts,
        updated_at=upd,
    )


def make_buyer_fill(
    *,
    grant_id: str = "grant-buyer-1",
    clear_id: int = 42,
    grade: str = "professional",
    quantity: int = 4,
    price: int = 35_945_945,
    status: GrantStatus = GrantStatus.SETTLED,
    delivered_quantity: int = 4,
    weighted_tokens: int = 100_000,
    charged_microdollars: int = 3_595,
    model: str = "deepseek/deepseek-v4.1-flash-1017",
    provider: str | None = "chutes",
    created_at: datetime | None = None,
    updated_at: datetime | None = None,
) -> BuyerFill:
    ts = created_at or datetime(2026, 12, 6, 15, 31, 0, tzinfo=UTC)
    upd = updated_at or ts + timedelta(seconds=20)
    return BuyerFill(
        grant_id=grant_id,
        clear_id=clear_id,
        grade=grade,
        quantity=quantity,
        price=price,
        status=status,
        delivered_quantity=delivered_quantity,
        weighted_tokens=weighted_tokens,
        charged_microdollars=charged_microdollars,
        model=model,
        provider=provider,
        created_at=ts,
        updated_at=upd,
    )
