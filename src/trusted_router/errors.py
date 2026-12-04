from __future__ import annotations

from typing import Any

from fastapi import HTTPException
from fastapi.responses import JSONResponse

from trusted_router.storage_models import workspace_billing_paused

PROVIDER_ERROR_TYPES = frozenset(
    {
        "provider_auth_error",
        "provider_error",
        "provider_rate_limited",
    }
)


def default_error_source(type_: str) -> str:
    return "provider" if str(type_) in PROVIDER_ERROR_TYPES else "router"


def error_body(
    code: int,
    message: str,
    type_: str,
    *,
    source: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "error": {
            "code": code,
            "message": message,
            "type": type_,
            "source": source or default_error_source(type_),
            **(extra or {}),
        }
    }


def api_error(
    code: int,
    message: str,
    type_: str,
    *,
    source: str | None = None,
    headers: dict[str, str] | None = None,
    extra: dict[str, Any] | None = None,
) -> HTTPException:
    return HTTPException(
        status_code=code,
        detail=error_body(code, message, type_, source=source, extra=extra),
        headers=headers,
    )


class ExpectedHTTPException(HTTPException):
    """A retryable answer to a dependency outage the caller already handles.

    The raise site logs the cause (or counts it), and the caller retries or
    starts over by design. The response is identical to `api_error`'s; only
    Sentry treats it differently: `sentry_config.before_send` drops it, so a
    designed backpressure answer is not an error event. Use it only where a
    log line or metric at the raise site keeps the outage visible.
    """


def expected_api_error(
    code: int,
    message: str,
    type_: str,
    *,
    source: str | None = None,
    headers: dict[str, str] | None = None,
    extra: dict[str, Any] | None = None,
) -> ExpectedHTTPException:
    return ExpectedHTTPException(
        status_code=code,
        detail=error_body(code, message, type_, source=source, extra=extra),
        headers=headers,
    )


def assert_workspace_billing_active(workspace: Any) -> None:
    """Quiesce guard for the typed-billing migration (and a general billing kill
    switch): raise 503 + Retry-After if the workspace is billing-paused. Call at
    EVERY entry point that starts new billable work or mints an API key — gateway
    authorize/validate, and every key-creation path (/v1/keys, console keys, OAuth
    code exchange, chat-browser key issuance) — so a paused workspace truly drains
    to zero holds before a flip. Settle is intentionally NOT guarded (it routes by
    reservation origin and must still finalize in-flight work).

    An abuse pause lasts until an operator clears it, so it answers the
    non-retryable 403 `billing_paused` that the authorize fold already returns,
    with no Retry-After. Migration and principal-recovery pauses are transient
    and keep 503 + Retry-After.

    The identity-verification gate (an owner on a disposable email domain who
    has not completed identity verification) also answers a non-retryable 403,
    naming the console page that lifts it."""
    if workspace_billing_paused(workspace):
        from trusted_router.types import ErrorType

        if "abuse" in (getattr(workspace, "billing_pause_causes", None) or ()):
            raise api_error(403, "billing_paused", ErrorType.FORBIDDEN)
        from trusted_router.identity_gate import identity_paused, identity_required_error

        if identity_paused(workspace):
            raise identity_required_error()
        raise api_error(
            503,
            "Workspace billing is paused",
            ErrorType.SERVICE_UNAVAILABLE,
            headers={"Retry-After": "30"},
        )


def error_response(
    code: int,
    message: str,
    type_: str,
    *,
    source: str | None = None,
    data: dict[str, Any] | None = None,
) -> JSONResponse:
    body = error_body(code, message, type_, source=source)
    if data is not None:
        body["data"] = data
    return JSONResponse(body, status_code=code)


def not_supported() -> JSONResponse:
    return error_response(501, "Endpoint is not supported by TrustedRouter", "endpoint_not_supported")


def deprecated() -> JSONResponse:
    return error_response(410, "Endpoint is deprecated and not supported", "deprecated")
