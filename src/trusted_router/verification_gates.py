"""Account-level prerequisites for phone and identity verification."""

from __future__ import annotations

import datetime as dt

from trusted_router.config import Settings
from trusted_router.money import VERIFICATION_MIN_LIFETIME_TOPUP_MICRODOLLARS
from trusted_router.services.paused_topup import abuse_paused
from trusted_router.storage import STORE
from trusted_router.storage_models import User, Workspace, utcnow


def missing_phone_verification_requirements(user: User, settings: Settings) -> list[str]:
    missing: list[str] = []
    if not user.email:
        missing.append("email")
    if (
        settings.phone_verification_funding_enforced
        and STORE.get_lifetime_topup_microdollars(user.id) <= 0
    ):
        missing.append("funding")
    return missing


def funding_minimum_waived(user: User, workspace: Workspace | None) -> bool:
    """An abuse-paused workspace cannot add credits, and its owner needs identity
    verification to have it reviewed, so the funding minimum would lock them out.

    Only for the owner: a member of somebody's paused workspace still needs it.
    The fee for each attempt is charged as usual.
    """
    return workspace is not None and workspace.owner_user_id == user.id and abuse_paused(workspace)


def reusable_identity_session(user: User, settings: Settings) -> bool:
    """Whether the last session the user paid for can still be finished."""
    if user.identity_status not in {"pending", "resubmission_requested"}:
        return False
    if not user.veriff_session_url or not user.veriff_session_created_at:
        return False
    try:
        created = dt.datetime.fromisoformat(
            user.veriff_session_created_at.replace("Z", "+00:00")
        )
    except ValueError:
        return False
    if created.tzinfo is None:
        created = created.replace(tzinfo=dt.UTC)
    return utcnow() - created < dt.timedelta(
        days=settings.identity_session_stale_after_days
    )


def identity_funding_remaining(
    user: User | None, workspace: Workspace | None, settings: Settings, lifetime_topup: int
) -> int:
    """Microdollars this user must still top up before identity verification.

    Nothing once they are verified or have paid for a session that is still open:
    what was passed or paid under the waiver outlives the pause.
    """
    if user is not None and (
        user.identity_verified
        or reusable_identity_session(user, settings)
        or funding_minimum_waived(user, workspace)
    ):
        return 0
    return max(0, VERIFICATION_MIN_LIFETIME_TOPUP_MICRODOLLARS - lifetime_topup)


def missing_identity_verification_requirements(
    user: User,
    settings: Settings,
    *,
    workspace: Workspace | None,
    lifetime_topup_microdollars: int | None = None,
) -> list[str]:
    missing: list[str] = []
    if not user.email:
        missing.append("email")
    if identity_funding_remaining(user, workspace, settings, 0) == 0:
        return missing
    lifetime_topup = (
        STORE.get_lifetime_topup_microdollars(user.id)
        if lifetime_topup_microdollars is None
        else lifetime_topup_microdollars
    )
    if identity_funding_remaining(user, workspace, settings, lifetime_topup) > 0:
        missing.append("funding")
    return missing
