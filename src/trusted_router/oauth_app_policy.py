"""Fail-closed eligibility policy for monetized delegated-auth apps."""

from __future__ import annotations

from trusted_router.storage_models import OAuthApp, User


def user_can_receive_creator_payouts(user: User | None) -> bool:
    return bool(
        user is not None
        and user.identity_verified
        and (user.identity_verified_name or "").strip()
    )


def oauth_app_is_effectively_suspended(
    app: OAuthApp,
    owner: User | None,
) -> bool:
    if app.suspended:
        return True
    return app.markup_basis_points > 0 and not user_can_receive_creator_payouts(owner)


def oauth_app_owner_is_blocked(owner: User | None) -> bool:
    """Whether an operator blocked the owner. Closing one's own account is not that."""
    return owner is not None and owner.disabled and not owner.account_closed_at


def oauth_app_can_authorize(app: OAuthApp, owner: User | None) -> bool:
    """Whether people may sign in to the app now.

    A blocked owner stops that. Keys the app already has are its users', and go
    on working.
    """
    return not oauth_app_owner_is_blocked(owner) and not oauth_app_is_effectively_suspended(
        app, owner
    )
