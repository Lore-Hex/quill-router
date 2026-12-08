"""Management API route for listing a workspace's Pool batch orders.

The handler is a plain synchronous ``def`` because it reads from the blocking
Store (via ``ManagementPrincipal``) and the PostgreSQL exchange driver
(see ``tests/test_route_event_loop_isolation.py``).
"""

from __future__ import annotations

import base64
import json
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from trusted_router import pool_portal
from trusted_router.auth import ManagementPrincipal, SettingsDep
from trusted_router.errors import api_error
from trusted_router.token_auction import is_open_grade, plain_grade
from trusted_router.token_auction.book import Order
from trusted_router.token_auction.lifecycle import OPEN_ORDER_STATUSES
from trusted_router.types import ErrorType

_DEFAULT_LIMIT = 50
_MAX_LIMIT = 100
_MAX_CURSOR_CHARS = 512

_HEADERS = {"Cache-Control": "private, no-store"}
_UNAVAILABLE_HEADERS = {**_HEADERS, "Retry-After": "30"}


class PoolOrderItem(BaseModel):
    order_id: str
    batch_id: str
    grade: str
    min_privacy: Literal["open", "confidential"]
    status: Literal[
        "pending_new",
        "new",
        "partially_filled",
        "filled",
        "canceled",
        "expired",
        "rejected",
    ]
    max_price_bps: int | None
    ceiling_price: int
    on_deadline: Literal["cancel", "spot"]
    deadline: str
    requests: int
    requests_done: int
    requests_running: int
    requests_open: int
    held_microdollars: int
    charged_microdollars: int
    created_at: str


class PoolOrdersResponse(BaseModel):
    data: list[PoolOrderItem]
    next_before: str | None


def _encode_cursor(created_at: datetime, order_id: str) -> str:
    raw = json.dumps(
        [pool_portal.format_iso_utc(created_at), order_id],
        separators=(",", ":"),
    ).encode("utf-8")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _decode_cursor(value: str) -> tuple[datetime, str]:
    if (
        not value
        or len(value) > _MAX_CURSOR_CHARS
        or not value.isascii()
        or any(ch.isspace() for ch in value)
    ):
        raise api_error(400, "Invalid before cursor", ErrorType.BAD_REQUEST, headers=_HEADERS)
    padded = value if "=" in value else value + "=" * (-len(value) % 4)
    try:
        raw = base64.b64decode(padded, altchars=b"-_", validate=True)
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise api_error(
            400,
            "Invalid before cursor",
            ErrorType.BAD_REQUEST,
            headers=_HEADERS,
        ) from None
    if (
        not isinstance(payload, list)
        or len(payload) != 2
        or type(payload[0]) is not str
        or type(payload[1]) is not str
        or not payload[0]
        or not payload[1]
    ):
        raise api_error(400, "Invalid before cursor", ErrorType.BAD_REQUEST, headers=_HEADERS)
    try:
        cursor = pool_portal.parse_cursor(payload[0], payload[1])
    except pool_portal.PoolInputError:
        raise api_error(
            400,
            "Invalid before cursor",
            ErrorType.BAD_REQUEST,
            headers=_HEADERS,
        ) from None
    assert cursor is not None
    return cursor


def _order_payload(order: Order) -> dict[str, Any]:
    st = order.state
    return {
        "order_id": order.order_id,
        "batch_id": order.batch_id,
        "grade": plain_grade(order.grade),
        "min_privacy": "open" if is_open_grade(order.grade) else "confidential",
        "status": st.status.value,
        "max_price_bps": order.limit_bps,
        "ceiling_price": order.limit_price,
        "on_deadline": order.on_deadline.value,
        "deadline": pool_portal.format_iso_utc(order.deadline),
        "requests": st.quantity,
        "requests_done": st.done,
        "requests_running": st.granted,
        "requests_open": st.open,
        "held_microdollars": order.hold_microdollars,
        "charged_microdollars": order.charged_microdollars,
        "created_at": pool_portal.format_iso_utc(order.created_at),
    }


def register_pool_orders_routes(router: APIRouter) -> None:
    @router.get("/pool/orders", response_model=PoolOrdersResponse)
    def list_pool_orders(
        principal: ManagementPrincipal,
        settings: SettingsDep,
        status: Literal["open", "all"] = Query(
            default="open",
            description="Filter orders: 'open' (pending_new, new, partially_filled) or 'all'.",
        ),
        limit: int = Query(
            default=_DEFAULT_LIMIT,
            ge=1,
            le=_MAX_LIMIT,
            description="Maximum number of orders to return (1-100).",
        ),
        before: str | None = Query(
            default=None,
            description="Opaque cursor from the previous page's next_before.",
        ),
    ) -> JSONResponse:
        """List Pool batch orders for the caller's workspace, newest first."""
        cursor = _decode_cursor(before) if before is not None else None
        owner_id = principal.workspace.id
        status_filter = OPEN_ORDER_STATUSES if status == "open" else None

        def _load_orders() -> tuple[Order, ...]:
            exchange = pool_portal.pool_exchange(settings)
            return exchange.views.list_orders(
                owner_id,
                limit=limit + 1,
                before=cursor,
                status=status_filter,
            )

        try:
            rows = pool_portal.call_exchange(_load_orders)
        except pool_portal.PoolUnavailableError:
            raise api_error(
                503,
                "Pool is temporarily unavailable",
                ErrorType.SERVICE_UNAVAILABLE,
                headers=_UNAVAILABLE_HEADERS,
            ) from None

        has_more = len(rows) > limit
        page = rows[:limit]
        next_before = (
            _encode_cursor(page[-1].created_at, page[-1].order_id)
            if has_more and page
            else None
        )
        return JSONResponse(
            {
                "data": [_order_payload(order) for order in page],
                "next_before": next_before,
            },
            headers=_HEADERS,
        )
