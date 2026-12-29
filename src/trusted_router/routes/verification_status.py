from __future__ import annotations

from typing import Any

from fastapi import APIRouter

from trusted_router.auth import ManagementPrincipal, SettingsDep
from trusted_router.creator_identity import validate_creator_username
from trusted_router.errors import api_error
from trusted_router.identity_guidance import guidance_for
from trusted_router.money import (
    VERIFF_ATTEMPT_FEE_MICRODOLLARS,
    VERIFICATION_MIN_LIFETIME_TOPUP_MICRODOLLARS,
    money_pair,
)
from trusted_router.schemas import CreatorUsernameRequest
from trusted_router.storage import STORE
from trusted_router.storage_models import User
from trusted_router.types import ErrorType
from trusted_router.verification_gates import (
    funding_minimum_waived,
    missing_identity_verification_requirements,
)


def register_verification_status_routes(router: APIRouter) -> None:
    @router.get("/auth/verification-status")
    def verification_status(
        principal: ManagementPrincipal,
        settings: SettingsDep,
    ) -> dict[str, dict[str, Any]]:
        user = _principal_user(principal)
        waived = funding_minimum_waived(user, principal.workspace)
        # Response progress only; `missing_identity_verification_requirements`
        # below evaluates the gate with the strong default.
        lifetime_topup = STORE.get_lifetime_topup_microdollars(
            user.id,
            allow_stale=True,
        )
        missing = missing_identity_verification_requirements(
            user, settings, workspace=principal.workspace
        )
        guidance = guidance_for(
            user.identity_status,
            reason_code=user.veriff_decision_reason_code,
        )
        return {
            "data": {
                "email": user.email,
                "username": user.username,
                "email_verified": bool(user.email_verified),
                **money_pair("lifetime_topup", lifetime_topup),
                "phone_verified": bool(user.phone_verified),
                "phone": user.phone,
                "identity_status": user.identity_status,
                "identity_verified_at": user.identity_verified_at,
                "veriff_attempt_count": user.veriff_attempt_count,
                # The same copy the console shows. Veriff's own decline reason
                # is never in here: see trusted_router.identity_guidance.
                "identity_message": (
                    None
                    if guidance is None
                    else {"headline": guidance.headline, "detail": guidance.detail}
                ),
                **money_pair("verification_fee", VERIFF_ATTEMPT_FEE_MICRODOLLARS),
                **money_pair(
                    "lifetime_topup_required",
                    0 if waived else VERIFICATION_MIN_LIFETIME_TOPUP_MICRODOLLARS,
                ),
                "missing_requirements": missing,
                "next_step": _next_step(
                    user,
                    lifetime_topup,
                    funding_missing="funding" in missing,
                    funding_waived=waived,
                ),
            }
        }

    @router.put("/auth/username")
    def claim_creator_username(
        body: CreatorUsernameRequest,
        principal: ManagementPrincipal,
    ) -> dict[str, dict[str, str]]:
        user = _principal_user(principal)
        if not user.identity_verified or not (user.identity_verified_name or "").strip():
            raise api_error(
                403,
                "Complete Veriff identity verification before choosing a creator username",
                ErrorType.VERIFICATION_REQUIRED,
            )
        try:
            username = validate_creator_username(body.username)
            updated = STORE.claim_user_username(user.id, username)
        except ValueError as exc:
            error = str(exc)
            if error in {"invalid_creator_username", "creator_username_reserved"}:
                raise api_error(
                    400,
                    "Username must be 3-32 lowercase letters, numbers, or hyphens and cannot be reserved",
                    ErrorType.BAD_REQUEST,
                ) from exc
            if error == "creator_username_taken":
                raise api_error(409, "Username is already in use", ErrorType.CONFLICT) from exc
            if error == "creator_username_immutable":
                raise api_error(
                    409,
                    "Creator usernames cannot be changed after they are claimed",
                    ErrorType.CONFLICT,
                ) from exc
            raise
        assert updated.username is not None
        return {"data": {"username": updated.username}}


def _principal_user(principal: Any) -> User:
    """The person this status is ABOUT — and only ever the caller.

    A key minted under another key has no creator, and it must not resolve to
    the workspace owner: that would hand any non-owner admin the owner's phone
    number and email. Same rule as custom_models._owner_user_id — a status
    endpoint that cannot identify a person answers 403, not someone else's PII.
    """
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


def _next_step(
    user: User, lifetime_topup: int, *, funding_missing: bool, funding_waived: bool
) -> str | None:
    if not user.email or not user.email_verified:
        return "email"
    if not user.identity_verified:
        return "funding" if funding_missing else "identity"
    if user.phone_verified:
        return None
    # Phone verification needs some top-up, however small, and a pause refuses one.
    return "phone" if lifetime_topup > 0 else None if funding_waived else "funding"
