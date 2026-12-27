"""Buyer Pool screens in the console: list workspace orders and inspect order fills.

All route handlers in this module are plain synchronous ``def`` functions because
they read from the blocking Store (via ``ConsoleDep``) and the PostgreSQL exchange
driver (see ``tests/test_route_event_loop_isolation.py`` and
``tests/test_console_event_loop_isolation.py``).
"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import quote, urlencode

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse

from trusted_router import pool_portal
from trusted_router.auth import SettingsDep
from trusted_router.catalog_aliases import model_display_name
from trusted_router.catalog_registry import MODELS
from trusted_router.config import Settings
from trusted_router.routes.console._shared import ConsoleContext, ConsoleDep, render
from trusted_router.token_auction import plain_grade
from trusted_router.token_auction.book import NotFoundError, Order, RuleError
from trusted_router.token_auction.lifecycle import (
    OPEN_ORDER_STATUSES,
    GrantStatus,
    OnDeadline,
    OrderStatus,
)
from trusted_router.token_auction.views import BuyerFill

_ORDERS_PAGE_SIZE = 20
_MAX_VISIBLE_FILLS = 200

_HEADERS = {
    "Cache-Control": "private, no-store",
    "Referrer-Policy": "same-origin",
    "X-Robots-Tag": "noindex, nofollow",
}
_UNAVAILABLE_HEADERS = {**_HEADERS, "Retry-After": "30"}

_ORDER_STATUS_LABELS: dict[OrderStatus, str] = {
    OrderStatus.PENDING_NEW: "Being placed",
    OrderStatus.NEW: "Waiting for a round",
    OrderStatus.PARTIALLY_FILLED: "Partly filled",
    OrderStatus.FILLED: "Filled",
    OrderStatus.CANCELED: "Canceled",
    OrderStatus.EXPIRED: "Deadline passed",
    OrderStatus.REJECTED: "Refused: your credits did not cover the hold",
}

_ORDER_STATUS_TONES: dict[OrderStatus, str] = {
    OrderStatus.FILLED: "good",
    OrderStatus.CANCELED: "warn",
    OrderStatus.EXPIRED: "warn",
    OrderStatus.REJECTED: "warn",
}

_ON_DEADLINE_TEXT: dict[OnDeadline, str] = {
    OnDeadline.SPOT: "At the deadline, requests still open run at the ordinary price",
    OnDeadline.CANCEL: "At the deadline, requests still open are canceled",
}

_GRANT_STATUS_LABELS: dict[GrantStatus, str] = {
    GrantStatus.OFFERED: "Waiting for the gateway",
    GrantStatus.CLAIMED: "Running",
    GrantStatus.SETTLED: "Settled",
    GrantStatus.LAPSED: "Handed back, not charged",
}

_GRANT_STATUS_TONES: dict[GrantStatus, str] = {
    GrantStatus.SETTLED: "good",
    GrantStatus.LAPSED: "warn",
}


@dataclass(frozen=True, slots=True)
class _OrderView:
    """Display-only record for one buyer order; omits api_key_hash, owner, and sequence."""

    detail_href: str
    placed_at: str
    placed_at_iso: str
    batch_id: str
    grade_label: str
    limit_primary: str
    limit_secondary: str | None
    deadline: str
    deadline_iso: str
    on_deadline_text: str
    status_label: str
    status_tone: str
    requests_summary: str
    requests_note: str | None
    show_money: bool
    held_display: str | None
    charged_display: str | None
    released_display: str | None


@dataclass(frozen=True, slots=True)
class _FillView:
    """Display-only record for one buyer fill; omits grant_id and clear_id."""

    created_at: str
    created_at_iso: str
    model_name: str | None
    model_id: str
    provider_display: str
    delivered_text: str
    price_display: str
    status_label: str
    status_tone: str
    charged_display: str


def _order_view(order: Order) -> _OrderView:
    grade_label = pool_portal.grade_title(order.grade)
    index_grade_label = pool_portal.grade_title(plain_grade(order.grade))
    inp, out = pool_portal.format_price_rates(order.limit_price)
    if order.limit_bps is not None:
        pct = pool_portal.format_percent_bps(order.limit_bps)
        limit_primary = f"{pct} of the {index_grade_label} index"
        limit_secondary: str | None = (
            f"at most {inp} per million input tokens and {out} per million output tokens"
        )
    else:
        limit_primary = (
            f"At most {inp} per million input tokens and {out} per million output tokens"
        )
        limit_secondary = None

    st = order.state
    fmt = pool_portal.format_count
    requests_note: str | None = None
    if st.status is OrderStatus.REJECTED:
        requests_summary = "Nothing was held or run."
    elif st.status in {OrderStatus.CANCELED, OrderStatus.EXPIRED}:
        left = st.quantity - st.done - st.granted
        requests_summary = (
            f"{fmt(st.done)} finished, {fmt(st.granted)} running, {fmt(left)} not filled"
        )
        if left > 0:
            if st.status is OrderStatus.EXPIRED and order.on_deadline is OnDeadline.SPOT:
                requests_note = (
                    f"The {fmt(left)} requests not filled were sent to run at the ordinary price; "
                    "they are billed as ordinary requests and show under Observability, not here."
                )
            else:
                requests_note = (
                    f"The {fmt(left)} requests not filled were not run and not charged."
                )
    else:
        requests_summary = (
            f"{fmt(st.quantity)} requests: {fmt(st.done)} finished, "
            f"{fmt(st.granted)} running, {fmt(st.open)} waiting"
        )

    if st.status is OrderStatus.REJECTED:
        show_money = False
        held_display: str | None = None
        charged_display: str | None = None
        released_display: str | None = None
    else:
        show_money = True
        held_display = pool_portal.format_money(order.hold_microdollars)
        charged_display = pool_portal.format_money(order.charged_microdollars)
        if (
            st.status in {OrderStatus.CANCELED, OrderStatus.EXPIRED, OrderStatus.FILLED}
            and st.granted == 0
        ):
            released_display = pool_portal.format_money(
                order.hold_microdollars - order.charged_microdollars
            )
        else:
            released_display = None

    # Only an Instant order can be expired with nothing closed (st.closed == 0):
    # a scheduled round expires an order only when it has open work, which is
    # then closed (st.closed > 0), and later settlement or lapse never lowers
    # closed. Such an order was matched whole and is not past any deadline, so
    # label it "Filled" in the console while keeping the stored status and API
    # "status" field "expired".
    if st.status is OrderStatus.EXPIRED and st.closed == 0:
        status_label = _ORDER_STATUS_LABELS[OrderStatus.FILLED]
        status_tone = _ORDER_STATUS_TONES[OrderStatus.FILLED]
    else:
        status_label = _ORDER_STATUS_LABELS.get(st.status, st.status.value)
        status_tone = _ORDER_STATUS_TONES.get(st.status, "")

    return _OrderView(
        detail_href=f"/console/pool/orders/{quote(order.order_id, safe='')}",
        placed_at=pool_portal.format_utc_datetime(order.created_at),
        placed_at_iso=pool_portal.format_iso_utc(order.created_at),
        batch_id=order.batch_id,
        grade_label=grade_label,
        limit_primary=limit_primary,
        limit_secondary=limit_secondary,
        deadline=pool_portal.format_utc_datetime(order.deadline),
        deadline_iso=pool_portal.format_iso_utc(order.deadline),
        on_deadline_text=_ON_DEADLINE_TEXT.get(order.on_deadline, order.on_deadline.value),
        status_label=status_label,
        status_tone=status_tone,
        requests_summary=requests_summary,
        requests_note=requests_note,
        show_money=show_money,
        held_display=held_display,
        charged_display=charged_display,
        released_display=released_display,
    )


def _fill_view(fill: BuyerFill) -> _FillView:
    model_info = MODELS.get(fill.model)
    display_name = model_display_name(model_info) if model_info is not None else None
    model_name = display_name if display_name != fill.model else None
    inp, out = pool_portal.format_price_rates(fill.price)
    return _FillView(
        created_at=pool_portal.format_utc_datetime(fill.created_at),
        created_at_iso=pool_portal.format_iso_utc(fill.created_at),
        model_name=model_name,
        model_id=fill.model,
        provider_display=fill.provider if fill.provider else "Not named",
        delivered_text=(
            f"{pool_portal.format_count(fill.delivered_quantity)} of "
            f"{pool_portal.format_count(fill.quantity)} requests delivered"
        ),
        price_display=f"{inp} / 1M in · {out} / 1M out",
        status_label=_GRANT_STATUS_LABELS.get(fill.status, fill.status.value),
        status_tone=_GRANT_STATUS_TONES.get(fill.status, ""),
        charged_display=pool_portal.format_money(fill.charged_microdollars),
    )


def _render_unavailable(
    *,
    settings: Settings,
    ctx: ConsoleContext,
    page_title: str,
    page_subtitle: str,
) -> HTMLResponse:
    html = render(
        "console/_pool_unavailable.html",
        settings=settings,
        ctx=ctx,
        active="pool",
        page_title=page_title,
        page_subtitle=page_subtitle,
    )
    return HTMLResponse(html, status_code=503, headers=_UNAVAILABLE_HEADERS)


def register(app: FastAPI) -> None:
    """Register the buyer Pool order list and detail console routes."""

    @app.get(
        "/console/pool",
        response_class=HTMLResponse,
        include_in_schema=False,
    )
    def console_pool_orders(
        ctx: ConsoleDep,
        settings: SettingsDep,
        show: str | None = Query(default=None),
        before_at: str | None = Query(default=None),
        before_id: str | None = Query(default=None),
    ) -> HTMLResponse:
        try:
            cursor = pool_portal.parse_cursor(before_at, before_id)
        except pool_portal.PoolInputError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

        show_open = show == "open"
        owner_id = ctx.workspace.id

        def _load_orders() -> tuple[Order, ...]:
            exchange = pool_portal.pool_exchange(settings)
            return exchange.views.list_orders(
                owner_id,
                limit=_ORDERS_PAGE_SIZE,
                before=cursor,
                status=OPEN_ORDER_STATUSES if show_open else None,
            )

        try:
            orders = pool_portal.call_exchange(_load_orders)
        except pool_portal.PoolUnavailableError:
            return _render_unavailable(
                settings=settings,
                ctx=ctx,
                page_title="Pool orders",
                page_subtitle=(
                    "Batch inference orders placed in the once-a-minute Pool auction for this workspace."
                ),
            )
        order_views = [_order_view(order) for order in orders]

        base_href = "/console/pool?show=open" if show_open else "/console/pool"
        newest_href: str | None = base_href if cursor is not None else None
        older_href: str | None = None
        if len(orders) == _ORDERS_PAGE_SIZE:
            last_order = orders[-1]
            older_params: dict[str, str] = {}
            if show_open:
                older_params["show"] = "open"
            older_params["before_at"] = pool_portal.format_iso_utc(last_order.created_at)
            older_params["before_id"] = last_order.order_id
            older_href = f"/console/pool?{urlencode(older_params)}"

        html = render(
            "console/pool_orders.html",
            settings=settings,
            ctx=ctx,
            active="pool",
            page_title="Pool orders",
            page_subtitle=(
                "Batch inference orders placed in the once-a-minute Pool auction for this workspace."
            ),
            orders=order_views,
            show_open=show_open,
            newest_href=newest_href,
            older_href=older_href,
        )
        return HTMLResponse(html, headers=_HEADERS)

    # Order ids are opaque text, but a URL path cannot carry ".", "..", or ids
    # with line feeds or other control characters; those links do not open.
    # No code creates such ids (the gateway derives order ids from batch ids).
    @app.get(
        "/console/pool/orders/{order_id:path}",
        response_class=HTMLResponse,
        include_in_schema=False,
    )
    def console_pool_order(
        order_id: str,
        ctx: ConsoleDep,
        settings: SettingsDep,
    ) -> HTMLResponse:
        owner_id = ctx.workspace.id

        def _load_order_and_fills() -> tuple[Order, tuple[BuyerFill, ...]]:
            exchange = pool_portal.pool_exchange(settings)
            loaded_order = exchange.views.get_order_for(owner_id, order_id)
            loaded_fills = exchange.views.order_fills(owner_id, order_id)
            return loaded_order, loaded_fills

        try:
            order, raw_fills = pool_portal.call_exchange(_load_order_and_fills)
        except pool_portal.PoolUnavailableError:
            return _render_unavailable(
                settings=settings,
                ctx=ctx,
                page_title="Pool order",
                page_subtitle="Order details and fills from the Pool auction.",
            )
        except (NotFoundError, RuleError):
            raise HTTPException(status_code=404) from None

        newest_first = list(reversed(raw_fills))
        total_fills = len(newest_first)
        visible_fills = newest_first[:_MAX_VISIBLE_FILLS]
        fills_truncation_notice = (
            f"Showing the newest {pool_portal.format_count(_MAX_VISIBLE_FILLS)} of "
            f"{pool_portal.format_count(total_fills)} fills."
            if total_fills > _MAX_VISIBLE_FILLS
            else None
        )

        html = render(
            "console/pool_order.html",
            settings=settings,
            ctx=ctx,
            active="pool",
            page_title="Pool order",
            page_subtitle="Order details and fills from the Pool auction.",
            order=_order_view(order),
            fills=[_fill_view(fill) for fill in visible_fills],
            total_fills=total_fills,
            total_fills_display=pool_portal.format_count(total_fills),
            fills_truncation_notice=fills_truncation_notice,
        )
        return HTMLResponse(html, headers=_HEADERS)
