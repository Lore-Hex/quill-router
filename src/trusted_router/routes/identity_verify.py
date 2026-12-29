from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse

from trusted_router.auth import ManagementPrincipal, SettingsDep
from trusted_router.config import Settings
from trusted_router.errors import api_error
from trusted_router.money import VERIFF_ATTEMPT_FEE_MICRODOLLARS
from trusted_router.services.veriff import (
    VeriffError,
    VeriffSession,
    create_veriff_session,
)
from trusted_router.storage import STORE
from trusted_router.storage_models import User
from trusted_router.typed_balance import live_credit_summary
from trusted_router.types import ErrorType
from trusted_router.verification_gates import (
    funding_minimum_waived,
    missing_identity_verification_requirements,
    reusable_identity_session,
)


def register_identity_verify_routes(router: APIRouter) -> None:
    @router.post("/auth/identity/session")
    def create_identity_session(
        principal: ManagementPrincipal,
        settings: SettingsDep,
    ) -> JSONResponse:
        user = _principal_user(principal)
        result = start_identity_session(
            user=user,
            workspace_id=principal.workspace.id,
            settings=settings,
        )
        return JSONResponse(
            {"data": {"url": result.url, "status": result.status}},
            status_code=201,
        )


@dataclass(frozen=True)
class IdentitySessionResult:
    url: str
    status: str


def start_identity_session(
    *,
    user: User,
    workspace_id: str,
    settings: Settings,
) -> IdentitySessionResult:
    dev_fallback = _dev_fallback_enabled(settings)
    if not settings.veriff_enabled and not dev_fallback:
        raise api_error(
            503,
            "Identity verification is unavailable",
            ErrorType.SERVICE_UNAVAILABLE,
        )

    workspace = STORE.get_workspace(workspace_id)
    missing_requirements = missing_identity_verification_requirements(
        user, settings, workspace=workspace
    )
    if missing_requirements:
        raise api_error(
            403,
            "Identity verification requirements are not met",
            ErrorType.VERIFICATION_REQUIRED,
            extra={
                "missing_requirements": missing_requirements,
                "verification_url": "/console/account/verification",
            },
        )
    if user.identity_verified:
        raise api_error(
            409,
            "Identity is already verified",
            ErrorType.CONFLICT,
        )
    if reusable_identity_session(user, settings):
        return IdentitySessionResult(
            url=user.veriff_session_url or "",
            status=user.identity_status,
        )

    if funding_minimum_waived(user, workspace):
        # No top-up stands behind this owner, so look before asking the provider
        # for a session that the debit below would only throw away.
        balance = live_credit_summary(workspace_id)
        if balance is None or balance["available"] < VERIFF_ATTEMPT_FEE_MICRODOLLARS:
            raise _insufficient_for_fee()

    if dev_fallback:
        session = VeriffSession(
            id=f"dev-{uuid.uuid4()}",
            url="/console/account/verification?dev=1",
        )
    else:
        try:
            session = create_veriff_session(user=user, settings=settings)
        except VeriffError as exc:
            raise api_error(
                502,
                "Identity verification provider is unavailable",
                ErrorType.SERVICE_UNAVAILABLE,
            ) from exc

    event_id = f"veriff_fee:{user.id}:{session.id}"
    debit = STORE.debit_workspace_guarded(
        workspace_id,
        VERIFF_ATTEMPT_FEE_MICRODOLLARS,
        event_id=event_id,
        kind="verification_fee",
    )
    if debit == "insufficient":
        raise _insufficient_for_fee()

    updated = STORE.set_user_identity_status(
        user.id,
        status="pending",
        session_id=session.id,
        session_url=session.url,
        increment_attempts=True,
    )
    if updated is None:
        raise api_error(404, "User not found", ErrorType.NOT_FOUND)
    if dev_fallback:
        updated = STORE.set_user_identity_status(
            user.id,
            status="approved",
            verified_name="Dev User",
        )
        if updated is None:
            raise api_error(404, "User not found", ErrorType.NOT_FOUND)
    return IdentitySessionResult(url=session.url, status=updated.identity_status)


def _insufficient_for_fee() -> HTTPException:
    return api_error(
        402,
        "Insufficient credits for identity verification",
        ErrorType.INSUFFICIENT_CREDITS,
    )


def _principal_user(principal: Any) -> User:
    if principal.user is not None:
        return principal.user
    if principal.api_key is not None and principal.api_key.creator_user_id:
        user = STORE.get_user(principal.api_key.creator_user_id)
        if user is not None:
            return user
    raise api_error(
        403,
        "A user-owned management session or key is required",
        ErrorType.FORBIDDEN,
    )


def _dev_fallback_enabled(settings: Settings) -> bool:
    return (
        settings.environment.lower() in {"local", "test"}
        and not settings.veriff_configured
    )
