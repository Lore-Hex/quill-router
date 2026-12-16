from __future__ import annotations

import hashlib
import logging
import math
import re
from collections.abc import Mapping

import httpx
from fastapi import APIRouter, Request, Response
from starlette.concurrency import run_in_threadpool

from trusted_router.auth import SettingsDep
from trusted_router.config import Settings
from trusted_router.money import MAX_MICRODOLLARS, MICRODOLLARS_PER_CENT
from trusted_router.routable_payouts import (
    ROUTABLE_KNOWN_STATUSES,
    ROUTABLE_RELEASE_STATUSES,
    normalize_routable_status,
)
from trusted_router.services.routable_payouts import (
    RoutableAPIError,
    RoutableClient,
    verify_routable_webhook,
)
from trusted_router.services.stripe_outcome_log import valid_currency, valid_entity_uuid
from trusted_router.storage import STORE
from trusted_router.storage_models import EarningsCashout

log = logging.getLogger(__name__)

_CASHOUT_ID_RE = re.compile(r"po_[0-9]{19}_[0-9a-f]{32}")
_EVENT_RESOURCE_RE = re.compile(r"[a-z][a-z0-9_]{0,31}")
_EVENT_TYPE_RE = re.compile(r"[a-z][a-z0-9_]*\.[a-z][a-z0-9_.]*")
_AMOUNT_RE = re.compile(r"[0-9]{1,6}(?:\.[0-9]{1,2})?")


def register(router: APIRouter) -> None:
    @router.post("/internal/routable/webhook")
    async def routable_webhook(
        request: Request,
        settings: SettingsDep,
    ) -> Response:
        raw_body = await request.body()
        payload = verify_routable_webhook(
            raw_body=raw_body,
            headers=request.headers,
            settings=settings,
        )
        if payload is None:
            return Response(status_code=401)
        _log_webhook_received(payload)
        try:
            await _process_event(payload, settings)
        except (RoutableAPIError, ValueError) as exc:
            # Routable explicitly permits 503 and retries it. Keeping this path
            # under a three-second upstream budget satisfies its five-second
            # webhook deadline without acknowledging an unprocessed event.
            _log_webhook_failed(payload, exc)
            return Response(status_code=503, headers={"Retry-After": "1"})
        event_id = hashlib.sha256(raw_body).hexdigest()
        await run_in_threadpool(
            STORE.record_webhook_event_once,
            "routable",
            event_id,
        )
        return Response(status_code=200)


async def _process_event(payload: dict[str, object], settings: Settings) -> None:
    event_resource = str(payload["event_resource"])
    if event_resource != "payable":
        return
    if not settings.routable_credentials_configured:
        raise ValueError("Routable API credentials are not configured")
    payable_id = str(payload["object_id"])
    client = RoutableClient(
        settings,
        timeout=httpx.Timeout(3.0, connect=1.0),
    )
    payable = await client.retrieve_payable(payable_id)
    cashout = await run_in_threadpool(
        STORE.get_earnings_cashout_by_routable_payable,
        payable_id,
    )
    raw_external_id = payable.get("external_id")
    external_id = str(raw_external_id) if raw_external_id else ""
    if cashout is None and external_id:
        cashout = await run_in_threadpool(
            STORE.get_earnings_cashout_by_external_id,
            external_id,
        )
    status = normalize_routable_status(payable.get("status"))
    _log_payable_status(
        payable_id=payable_id,
        payable=payable,
        status=status,
        external_id=external_id,
        cashout=cashout,
    )
    if cashout is None:
        return
    if status in ROUTABLE_RELEASE_STATUSES:
        await run_in_threadpool(
            STORE.release_earnings_cashout,
            cashout.user_id,
            cashout.id,
            state=str(status),
            routable_status=status,
            error_code="routable_terminal_failure",
        )
        return
    await run_in_threadpool(
        STORE.mark_earnings_cashout,
        cashout.user_id,
        cashout.id,
        state=status or "submitted",
        routable_payable_id=payable_id,
        routable_status=status,
        error_code=None,
    )


def _fingerprint(value: object) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def _valid_resource(value: object) -> str | None:
    return value if isinstance(value, str) and _EVENT_RESOURCE_RE.fullmatch(value) else None


def _valid_event_type(value: object) -> str | None:
    if isinstance(value, str) and len(value) <= 64 and _EVENT_TYPE_RE.fullmatch(value):
        return value
    return None


def _valid_cashout_id(value: object) -> str | None:
    return value if isinstance(value, str) and _CASHOUT_ID_RE.fullmatch(value) else None


def _valid_amount(value: object) -> str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, str | int | float):
        text = str(value).strip()
        if _AMOUNT_RE.fullmatch(text):
            return text
    return None


def _safe_log_failed(exc: Exception) -> None:
    try:
        log.warning("routable.webhook_log_failed", extra={"error_class": type(exc).__name__})
    except Exception:  # noqa: S110 - logging must never fail a webhook.
        pass


def _log_webhook_received(payload: Mapping[str, object]) -> None:
    try:
        extra: dict[str, object] = {}
        resource = _valid_resource(payload.get("event_resource"))
        if resource is not None:
            extra["routable_event_resource"] = resource
        event_type = _valid_event_type(payload.get("event_type") or payload.get("event_name"))
        if event_type is not None:
            extra["routable_event_type"] = event_type
        object_fp = _fingerprint(payload.get("object_id"))
        if object_fp is not None:
            extra["routable_object_id_fingerprint"] = object_fp
        log.info("routable.webhook_received", extra=extra)
    except Exception as exc:
        _safe_log_failed(exc)


def _log_webhook_failed(payload: Mapping[str, object], exc: Exception) -> None:
    try:
        extra: dict[str, object] = {"error_class": type(exc).__name__}
        resource = _valid_resource(payload.get("event_resource"))
        if resource is not None:
            extra["routable_event_resource"] = resource
        object_fp = _fingerprint(payload.get("object_id"))
        if object_fp is not None:
            extra["routable_object_id_fingerprint"] = object_fp
        log.warning("routable.webhook_failed", extra=extra)
    except Exception as log_exc:
        _safe_log_failed(log_exc)


def _log_payable_status(
    *,
    payable_id: str,
    payable: Mapping[str, object],
    status: str | None,
    external_id: str,
    cashout: EarningsCashout | None,
) -> None:
    try:
        extra: dict[str, object] = {}
        payable_fp = _fingerprint(payable_id)
        if payable_fp is not None:
            extra["routable_payable_id_fingerprint"] = payable_fp
        if status is not None and status in ROUTABLE_KNOWN_STATUSES:
            extra["routable_status"] = status
        amount_text = _valid_amount(payable.get("amount"))
        if amount_text is not None:
            extra["routable_amount"] = amount_text
        raw_currency = payable.get("currency_code") or payable.get("currency")
        currency = valid_currency(raw_currency.strip() if isinstance(raw_currency, str) else None)
        if currency is None and cashout is not None and isinstance(cashout.currency, str):
            currency = valid_currency(cashout.currency.strip())
        if currency is not None:
            extra["currency"] = currency
        resolved_external_id = external_id or (cashout.external_id if cashout is not None else "")
        external_fp = _fingerprint(resolved_external_id)
        if external_fp is not None:
            extra["routable_external_id_fingerprint"] = external_fp
        if cashout is not None:
            cashout_id = _valid_cashout_id(cashout.id)
            if cashout_id is not None:
                extra["cashout_id"] = cashout_id
            user_id = valid_entity_uuid(cashout.user_id)
            if user_id is not None:
                extra["user_id"] = user_id
            amount_micro = cashout.amount_microdollars
            if (
                isinstance(amount_micro, int)
                and not isinstance(amount_micro, bool)
                and 0 < amount_micro <= MAX_MICRODOLLARS
                and amount_micro % MICRODOLLARS_PER_CENT == 0
            ):
                extra["amount_microdollars"] = amount_micro
        log.info("routable.payable_status", extra=extra)
    except Exception as exc:
        _safe_log_failed(exc)
