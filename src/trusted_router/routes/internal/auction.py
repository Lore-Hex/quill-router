"""Internal gateway routes for Pool (the token auction).

All eight routes sit under ``/internal/gateway/auction/`` behind the shared
internal gateway credential. Heavy exchange modules (``service``, ``book``,
``gateway_desk``, ``overload``, and ``psycopg``) are imported lazily after the
``auction_enabled`` off-switch check so disabled deployments never load the
exchange PostgreSQL driver. With ``auction_pause_emails`` on, the
``orders/ready`` route also retries pause emails that could not be sent, after
it has answered (a slow mail service must not slow the gateway's poll).
"""

from __future__ import annotations

import logging
import threading
import time
import weakref
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Annotated, Any, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from trusted_router import pool_budget
from trusted_router.auth import SettingsDep, is_api_key_expired
from trusted_router.catalog_registry import MODEL_ENDPOINTS
from trusted_router.config import Settings
from trusted_router.errors import api_error, assert_workspace_billing_active, expected_api_error
from trusted_router.low_cost import low_cost_scope_error
from trusted_router.money import format_money_display, format_money_precise
from trusted_router.routes.internal._shared import require_internal_gateway
from trusted_router.routes.internal.gateway import _assert_gateway_key_scope
from trusted_router.scopes import batch_marked, batch_only, low_cost_only
from trusted_router.spend_windows import spend_window_headers, spend_window_limit_error_message
from trusted_router.storage import STORE
from trusted_router.storage_key_patch import has_spend_limit
from trusted_router.storage_models import ApiKey
from trusted_router.token_auction import is_open_grade
from trusted_router.token_auction.access import workspace_allowed
from trusted_router.token_auction.lifecycle import OrderStatus
from trusted_router.types import ErrorType

if TYPE_CHECKING:
    from trusted_router.token_auction.book import Order
    from trusted_router.token_auction.gateway_desk import ClaimedGrant, GatewayDesk
    from trusted_router.token_auction.overload import Announce, OverloadWatch
    from trusted_router.token_auction.service import AuctionService

logger = logging.getLogger(__name__)

ERROR_TYPE_POOL_UNAVAILABLE = "pool_unavailable"
ERROR_TYPE_POOL_INDEX_UNAVAILABLE = "pool_index_unavailable"
ERROR_TYPE_POOL_RULE_REFUSED = "pool_rule_refused"
ERROR_TYPE_POOL_KEY_CAPPED = "pool_key_capped"
ERROR_TYPE_ORDER_NOT_FOUND = "order_not_found"

_POOL_UNAVAILABLE_MESSAGE = "Pool is not available"
_ORDER_OUTCOME_UNKNOWN_MESSAGE = (
    "The outcome of this registration is unknown. "
    "Replay it with the same order id and body, or ask the order's status."
)

_ANNOUNCE_SWEEP_SECONDS = 60.0
_ANNOUNCE_SWEEP_LOCK = threading.Lock()
_LAST_ANNOUNCE_SWEEP: float = float("-inf")

_BOOK_IDENTITY_LOCK = threading.Lock()
_BOOK_IDENTITY_CHECKED: weakref.WeakSet[Any] = weakref.WeakSet()

def _utf8_max_bytes(max_bytes: int) -> AfterValidator:
    def _validate(value: str) -> str:
        if "\x00" in value:
            raise ValueError("must not contain NUL characters")
        try:
            encoded = value.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("must be valid UTF-8") from exc
        if len(encoded) > max_bytes:
            raise ValueError(f"must be at most {max_bytes} UTF-8 bytes")
        return value

    return AfterValidator(_validate)


_Identifier = Annotated[str, Field(min_length=1, max_length=255), _utf8_max_bytes(255)]
_ApiKeyLookupHash = Annotated[str, Field(min_length=1, max_length=128), _utf8_max_bytes(128)]
_Grade = Annotated[str, Field(min_length=1, max_length=64), _utf8_max_bytes(255)]
_TokenCount = Annotated[int, Field(ge=0, le=10**15)]
_RequestPair = Annotated[list[_TokenCount], Field(min_length=2, max_length=2)]


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _RegisterOrderBody(_Input):
    order_id: _Identifier
    batch_id: _Identifier
    api_key_lookup_hash: _ApiKeyLookupHash
    grade: _Grade
    limit_bps: int = Field(ge=1, le=1_000_000)
    lifetime_seconds: int = Field(ge=60, le=2_678_400)
    on_deadline: Literal["spot", "cancel"]
    requests: list[_RequestPair] = Field(min_length=1, max_length=50_000)
    instant: bool = False


class _OrderKeyBody(_Input):
    order_id: _Identifier
    api_key_lookup_hash: _ApiKeyLookupHash


class _ReadyOrdersBody(_Input):
    limit: int = Field(ge=1, le=500)
    after_order_id: _Identifier | None = None


class _ClaimGrantsBody(_Input):
    order_id: _Identifier
    gateway_id: _Identifier
    limit: int = Field(ge=1, le=100)
    lease_seconds: int = Field(ge=1, le=3600)


class _RenewGrantBody(_Input):
    grant_id: _Identifier
    gateway_id: _Identifier
    lease_seconds: int = Field(ge=1, le=3600)


class _SettleGrantBody(_Input):
    grant_id: _Identifier
    gateway_id: _Identifier
    delivered_quantity: int = Field(ge=0, le=1_000_000)
    input_tokens: _TokenCount
    output_tokens: _TokenCount
    cached_tokens: _TokenCount


class _OverloadGrantBody(_Input):
    grant_id: _Identifier
    gateway_id: _Identifier
    status_code: int = Field(ge=100, le=599)
    detail: str | None = Field(default=None, max_length=200)


def _rfc3339_utc(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _require_pool_enabled(settings: Settings) -> None:
    if not settings.auction_enabled:
        raise expected_api_error(503, _POOL_UNAVAILABLE_MESSAGE, ERROR_TYPE_POOL_UNAVAILABLE)


def _pool_gate(request: Request, settings: SettingsDep) -> None:
    require_internal_gateway(request, settings)
    _require_pool_enabled(settings)


def _lookup_buyer_key(lookup_hash: str) -> ApiKey:
    key = STORE.get_key_by_lookup_hash(lookup_hash)
    if key is None or key.lookup_hash != lookup_hash or batch_only(key):
        raise api_error(404, "Invalid API key", ErrorType.INVALID_API_KEY)
    return key


def _ordinary_buyer(lookup_hash: str) -> ApiKey:
    key = _lookup_buyer_key(lookup_hash)
    workspace = STORE.get_workspace_for_owner_check(key.workspace_id)
    if workspace is None or workspace.id != key.workspace_id or batch_marked(workspace):
        raise api_error(404, "Invalid API key", ErrorType.INVALID_API_KEY)
    return key


_POOL_KEY_CAPPED_MESSAGE = "API keys with a spend limit cannot place Pool orders"
_POOL_KEY_SHARDED_MESSAGE = (
    "This API key's usage is tracked across several counters, "
    "which Pool orders cannot use with spend limits yet"
)


def _authorize_register_key(settings: Settings, lookup_hash: str) -> ApiKey:
    key = _lookup_buyer_key(lookup_hash)
    if not workspace_allowed(settings, key.workspace_id):
        raise expected_api_error(503, _POOL_UNAVAILABLE_MESSAGE, ERROR_TYPE_POOL_UNAVAILABLE)
    if key.disabled or is_api_key_expired(key.expires_at):
        raise api_error(404, "Invalid API key", ErrorType.INVALID_API_KEY)
    _assert_gateway_key_scope(key)
    if low_cost_only(key):
        raise low_cost_scope_error(control_origin=f"https://{settings.trusted_domain}")
    if key.federated_home:
        raise api_error(
            403,
            "Federated API keys cannot place Pool orders on this plane",
            ErrorType.FORBIDDEN,
        )
    if key.app_id:
        raise api_error(
            403,
            "Registered app API keys cannot place Pool orders",
            ErrorType.FORBIDDEN,
        )
    if has_spend_limit(key) and not (
        settings.auction_key_budgets and _auction_desk(settings).key_holds_ready()
    ):
        raise api_error(403, _POOL_KEY_CAPPED_MESSAGE, ERROR_TYPE_POOL_KEY_CAPPED)
    if has_spend_limit(key) and not pool_budget.holdable(key):
        # The hold would refuse it (pool_budget.holdable); say why here.
        raise api_error(403, _POOL_KEY_SHARDED_MESSAGE, ERROR_TYPE_POOL_KEY_CAPPED)
    workspace = STORE.get_workspace(key.workspace_id)
    if workspace is None or workspace.id != key.workspace_id:
        raise api_error(403, "Workspace is unavailable", ErrorType.FORBIDDEN)
    if workspace.federated_home:
        raise api_error(
            403,
            "Federated workspaces cannot place Pool orders on this plane",
            ErrorType.FORBIDDEN,
        )
    assert_workspace_billing_active(workspace)
    return key


@contextmanager
def _map_auction_errors() -> Iterator[None]:
    import psycopg
    import psycopg_pool

    from trusted_router.storage_errors import (
        conflict_store_error_types,
        transient_store_error_types,
    )
    from trusted_router.token_auction.book import (
        BookStopped,
        ConflictError,
        KeyHoldUnavailable,
        NotFoundError,
        RuleError,
    )
    from trusted_router.token_auction.gateway_desk import (
        IndexUnavailable,
        OrderNotFound,
        OrderOutcomeUnknown,
    )
    from trusted_router.token_auction.service import (
        AuctionPoolConnectionError,
        AuctionUnavailable,
    )
    from trusted_router.token_auction.views import ViewUnavailable

    unavailable_errors: tuple[type[Exception], ...] = (
        AuctionUnavailable,
        AuctionPoolConnectionError,
        BookStopped,
        ViewUnavailable,
        psycopg.OperationalError,
        psycopg.InterfaceError,
        psycopg_pool.PoolTimeout,
        psycopg_pool.PoolClosed,
        psycopg_pool.TooManyRequests,
        *transient_store_error_types(),
        *conflict_store_error_types(),
    )
    try:
        yield
    except HTTPException:
        raise
    except OrderOutcomeUnknown as exc:
        raise expected_api_error(
            503,
            _ORDER_OUTCOME_UNKNOWN_MESSAGE,
            ErrorType.SERVICE_UNAVAILABLE,
        ) from exc
    except OrderNotFound as exc:
        raise api_error(404, str(exc), ERROR_TYPE_ORDER_NOT_FOUND) from exc
    except KeyHoldUnavailable as exc:
        # The book could not hold the order against the key's limits after
        # the readiness check passed (the trigger changed in between): as
        # with the setting off. Nothing was placed.
        raise api_error(403, _POOL_KEY_CAPPED_MESSAGE, ERROR_TYPE_POOL_KEY_CAPPED) from exc
    except NotFoundError as exc:
        raise api_error(404, str(exc), ErrorType.NOT_FOUND) from exc
    except ConflictError as exc:
        raise api_error(409, str(exc), ErrorType.CONFLICT) from exc
    except RuleError as exc:
        raise api_error(422, str(exc), ERROR_TYPE_POOL_RULE_REFUSED) from exc
    except IndexUnavailable as exc:
        raise expected_api_error(503, str(exc), ERROR_TYPE_POOL_INDEX_UNAVAILABLE) from exc
    except unavailable_errors as exc:
        logger.warning("auction.unavailable error_type=%s", type(exc).__name__)
        raise expected_api_error(
            503,
            _POOL_UNAVAILABLE_MESSAGE,
            ERROR_TYPE_POOL_UNAVAILABLE,
        ) from exc


def _reset_book_identity_cache_for_tests() -> None:
    with _BOOK_IDENTITY_LOCK:
        _BOOK_IDENTITY_CHECKED.clear()


def _ensure_book_identity(service: AuctionService) -> None:
    with _BOOK_IDENTITY_LOCK:
        if service in _BOOK_IDENTITY_CHECKED:
            return
    from trusted_router.token_auction.book import NotFoundError
    from trusted_router.token_auction.service import AuctionUnavailable

    try:
        service.book.book_id()
    except NotFoundError as exc:
        raise AuctionUnavailable("the exchange database has no identity row") from exc
    with _BOOK_IDENTITY_LOCK:
        _BOOK_IDENTITY_CHECKED.add(service)


def _auction_service(settings: Settings) -> AuctionService:
    from trusted_router.token_auction.service import get_auction_service

    service = get_auction_service(settings)
    service.open()
    _ensure_book_identity(service)
    return service


def _auction_desk(settings: Settings) -> GatewayDesk:
    from trusted_router.token_auction.gateway_desk import desk_for

    return desk_for(_auction_service(settings))


def _overload_watch(settings: Settings, service: AuctionService) -> OverloadWatch:
    from trusted_router.token_auction.overload import watch_for

    return watch_for(settings, service)


def _overload_announce(settings: Settings) -> Announce:
    from trusted_router.token_auction.overload import announce_for

    return announce_for(settings, store=STORE)


def _reset_announce_sweep_for_tests() -> None:
    global _LAST_ANNOUNCE_SWEEP
    with _ANNOUNCE_SWEEP_LOCK:
        _LAST_ANNOUNCE_SWEEP = float("-inf")


def _book_is_verified(service: AuctionService) -> bool:
    """Whether a pause email may be sent: a book put back may have lost the record of one it sent."""
    from trusted_router.token_auction.book import BookStopped

    try:
        service.fence.require_verified()
    except BookStopped:
        return False
    return True


def _announce_pause(settings: Settings, service: AuctionService, offer_id: str) -> None:
    try:
        from trusted_router.token_auction.overload import email_delivery_available

        if not email_delivery_available(settings) or not _book_is_verified(service):
            return
        watch = _overload_watch(settings, service)
        watch.announce_offer(offer_id, _overload_announce(settings))
    except Exception as exc:
        logger.error(
            "auction.announce_failed error_type=%s",
            type(exc).__name__,
        )


def _log_announce_sweep_error(exc: Exception) -> None:
    import psycopg

    if isinstance(exc, psycopg.errors.AdminShutdown):
        logger.warning(
            "auction.announce_sweep_retry error_type=%s",
            type(exc).__name__,
        )
        return
    logger.error(
        "auction.announce_sweep_failed error_type=%s",
        type(exc).__name__,
    )


def _announce_unsent_pauses(settings: Settings, service: AuctionService) -> None:
    global _LAST_ANNOUNCE_SWEEP
    try:
        from trusted_router.token_auction.overload import email_delivery_available

        if not email_delivery_available(settings):
            return
    except Exception as exc:
        _log_announce_sweep_error(exc)
        return
    with _ANNOUNCE_SWEEP_LOCK:
        now = time.monotonic()
        if now - _LAST_ANNOUNCE_SWEEP < _ANNOUNCE_SWEEP_SECONDS:
            return
        _LAST_ANNOUNCE_SWEEP = now
    try:
        if not _book_is_verified(service):
            return
        watch = _overload_watch(settings, service)
        watch.announce_unsent(_overload_announce(settings))
    except Exception as exc:
        _log_announce_sweep_error(exc)


def _require_lease_expires_at(value: datetime | None) -> str:
    if value is None:
        raise RuntimeError("claimed grant is missing lease_expires_at")
    return _rfc3339_utc(value)


def _open_grant_upstream_model(model: str, provider: str) -> str | None:
    endpoint = MODEL_ENDPOINTS.get(f"{model}@{provider}/prepaid")
    if endpoint is None or endpoint.usage_type != "Credits":
        return None
    return endpoint.upstream_id or endpoint.model_id


def _claimed_grant_payload(item: ClaimedGrant) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "grant_id": item.grant.grant_id,
        "order_id": item.grant.order_id,
        "quantity": item.grant.quantity,
        "price": item.grant.price,
        "model": item.model,
        "provider": item.provider,
        "reveal_provider": item.reveal_provider,
        "lease_expires_at": _require_lease_expires_at(item.grant.lease_expires_at),
    }
    if is_open_grade(item.grant.grade):
        upstream_model = _open_grant_upstream_model(item.model, item.provider)
        if upstream_model is not None:
            payload["upstream_model"] = upstream_model
    return payload


def _key_limit_refusal(settings: Settings, key: ApiKey, order: Order) -> HTTPException | None:
    """The key-limit answer for an order whose hold the key's limits refused.

    Registration applies the hold at once, and the hold decides: a refused
    hold leaves the order rejected with nothing moved, and every call for
    the order (a replay included) finds it so. When the key's limits explain
    the refusal now, the buyer gets the answer the ordinary request path
    gives instead of a short balance; otherwise the rejected order goes back
    as it is. 402 is not passed through by the gateway, so the lifetime limit
    answers 403. The key's limits are read again, beside its usage: they may
    have changed since the key was read for registration.
    """
    if not settings.auction_key_budgets or order.state.status is not OrderStatus.REJECTED:
        return None
    hold = order.hold_microdollars
    try:
        current = STORE.get_key_by_hash(key.hash)
        if current is None or not pool_budget.enforces_limit(current):
            return None
        key = current
        usage = STORE.typed_key_usage(key.hash)
        refusal = pool_budget.room_refusal(key, usage, hold, pool_budget.clock())
    except NotImplementedError:
        return None  # Postgres does not read typed counters yet
    except Exception as exc:
        # Only an explanation: the order is rejected and nothing moved, and
        # the rejected order is still the answer.
        logger.warning(
            "auction.key_refusal_unexplained order_id=%s error_class=%s",
            order.order_id, type(exc).__name__,
        )
        return None
    if refusal is None:
        return None
    window, room, decision = refusal
    need, left = _money(hold), _money(room)
    if decision is None:
        return api_error(
            403,
            f"API key spend limit exceeded: this Pool order can cost up to {need} "
            f"and the key has {left} of its limit left. Nothing was charged.",
            ErrorType.KEY_LIMIT_EXCEEDED,
        )
    return api_error(
        429,
        f"{spend_window_limit_error_message(decision)}: this Pool order can cost "
        f"up to {need} and the key has {left} of its {window} limit left. "
        "Nothing was charged.",
        ErrorType.KEY_WINDOW_LIMIT_EXCEEDED,
        headers=spend_window_headers(decision, retry_after=True),
    )


def _money(microdollars: int) -> str:
    """Whole cents as "$0.10"; a sub-cent amount keeps its digits."""
    if microdollars % 10_000 == 0:
        return format_money_display(microdollars)
    return format_money_precise(microdollars)


def register(router: APIRouter) -> None:
    @router.post(
        "/internal/gateway/auction/orders/register",
        dependencies=[Depends(_pool_gate)],
    )
    def register_order(
        body: _RegisterOrderBody,
        settings: SettingsDep,
    ) -> dict[str, Any]:
        request_pairs = [(pair[0], pair[1]) for pair in body.requests]
        with _map_auction_errors():
            key = _authorize_register_key(settings, body.api_key_lookup_hash)
            desk = _auction_desk(settings)
            result = desk.register_order(
                order_id=body.order_id,
                batch_id=body.batch_id,
                owner=key.workspace_id,
                api_key_hash=key.hash,
                grade=body.grade,
                limit_bps=body.limit_bps,
                lifetime_seconds=body.lifetime_seconds,
                on_deadline=body.on_deadline,
                requests=request_pairs,
                instant=body.instant,
                key_limits=has_spend_limit(key),
            )
        order = result.order
        refusal = _key_limit_refusal(settings, key, order)
        if refusal is not None:
            raise refusal
        return {
            "data": {
                "order_id": order.order_id,
                "workspace_id": order.owner,
                "status": order.state.status.value,
                "ceiling_price": order.limit_price,
                "hold_microdollars": order.hold_microdollars,
                "expires_at": _rfc3339_utc(order.deadline),
                "created": result.created,
            }
        }

    @router.post(
        "/internal/gateway/auction/orders/cancel",
        dependencies=[Depends(_pool_gate)],
    )
    def cancel_order(
        body: _OrderKeyBody,
        settings: SettingsDep,
    ) -> dict[str, Any]:
        with _map_auction_errors():
            key = _ordinary_buyer(body.api_key_lookup_hash)
            desk = _auction_desk(settings)
            order = desk.cancel_order(
                order_id=body.order_id,
                owner=key.workspace_id,
                api_key_hash=key.hash,
            )
        return {
            "data": {
                "order_id": order.order_id,
                "status": order.state.status.value,
            }
        }

    @router.post(
        "/internal/gateway/auction/orders/status",
        dependencies=[Depends(_pool_gate)],
    )
    def order_status(
        body: _OrderKeyBody,
        settings: SettingsDep,
    ) -> dict[str, Any]:
        with _map_auction_errors():
            key = _ordinary_buyer(body.api_key_lookup_hash)
            desk = _auction_desk(settings)
            order = desk.order_status(order_id=body.order_id, owner=key.workspace_id)
        return {
            "data": {
                "order_id": order.order_id,
                "workspace_id": order.owner,
                "status": order.state.status.value,
                "quantity": order.state.quantity,
                "filled_quantity": order.state.done,
                "open_quantity": order.state.quantity - order.state.done - order.state.granted,
                "hold_microdollars": order.hold_microdollars,
                "charged_microdollars": order.charged_microdollars,
                "expires_at": _rfc3339_utc(order.deadline),
                "on_deadline": order.on_deadline.value,
            }
        }

    @router.post(
        "/internal/gateway/auction/orders/ready",
        dependencies=[Depends(_pool_gate)],
    )
    def ready_orders(
        body: _ReadyOrdersBody,
        settings: SettingsDep,
        background_tasks: BackgroundTasks,
    ) -> dict[str, Any]:
        with _map_auction_errors():
            from trusted_router.token_auction.gateway_desk import desk_for

            service = _auction_service(settings)
            orders = desk_for(service).ready_orders(
                limit=body.limit, after_order_id=body.after_order_id
            )
        if settings.auction_pause_emails:
            background_tasks.add_task(_announce_unsent_pauses, settings, service)
        return {
            "data": {
                "orders": [
                    {
                        "order_id": item.order_id,
                        "batch_id": item.batch_id,
                        "grade": item.grade,
                        "offered_grants": item.offered_grants,
                        "offered_quantity": item.offered_quantity,
                    }
                    for item in orders
                ]
            }
        }

    @router.post(
        "/internal/gateway/auction/grants/claim",
        dependencies=[Depends(_pool_gate)],
    )
    def claim_grants(
        body: _ClaimGrantsBody,
        settings: SettingsDep,
    ) -> dict[str, Any]:
        with _map_auction_errors():
            desk = _auction_desk(settings)
            claimed = desk.claim_grants(
                order_id=body.order_id,
                gateway_id=body.gateway_id,
                limit=body.limit,
                lease_seconds=body.lease_seconds,
            )
        return {
            "data": {
                "grants": [_claimed_grant_payload(item) for item in claimed]
            }
        }

    @router.post(
        "/internal/gateway/auction/grants/renew",
        dependencies=[Depends(_pool_gate)],
    )
    def renew_grant(
        body: _RenewGrantBody,
        settings: SettingsDep,
    ) -> dict[str, Any]:
        with _map_auction_errors():
            desk = _auction_desk(settings)
            grant = desk.renew_grant(
                grant_id=body.grant_id,
                gateway_id=body.gateway_id,
                lease_seconds=body.lease_seconds,
            )
        return {
            "data": {
                "lease_expires_at": _require_lease_expires_at(grant.lease_expires_at),
            }
        }

    @router.post(
        "/internal/gateway/auction/grants/settle",
        dependencies=[Depends(_pool_gate)],
    )
    def settle_grant(
        body: _SettleGrantBody,
        settings: SettingsDep,
    ) -> dict[str, Any]:
        with _map_auction_errors():
            desk = _auction_desk(settings)
            settled = desk.settle_grant(
                grant_id=body.grant_id,
                gateway_id=body.gateway_id,
                delivered_quantity=body.delivered_quantity,
                input_tokens=body.input_tokens,
                output_tokens=body.output_tokens,
                cached_tokens=body.cached_tokens,
            )
        return {
            "data": {
                "grant_id": settled.grant.grant_id,
                "status": settled.grant.status.value,
                "charged_microdollars": settled.grant.charged_microdollars,
                "provider_microdollars": settled.provider_microdollars,
                "fee_microdollars": settled.fee_microdollars,
            }
        }

    @router.post(
        "/internal/gateway/auction/grants/overload",
        dependencies=[Depends(_pool_gate)],
    )
    def overload_grant(
        body: _OverloadGrantBody,
        settings: SettingsDep,
        background_tasks: BackgroundTasks,
    ) -> dict[str, Any]:
        with _map_auction_errors():
            service = _auction_service(settings)
            watch = _overload_watch(settings, service)
            outcome = watch.report(
                grant_id=body.grant_id,
                gateway_id=body.gateway_id,
                status_code=body.status_code,
                detail=body.detail or "",
            )
        offer_paused = bool(outcome.offer_paused)
        answer = {"data": {"offer_paused": offer_paused}}
        if offer_paused and settings.auction_pause_emails:
            background_tasks.add_task(_announce_pause, settings, service, outcome.offer_id)
        return answer
