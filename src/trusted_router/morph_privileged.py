"""Account eligibility is necessary but does not authorize a shared Morph credential."""

from __future__ import annotations

from trusted_router.company_affiliations import normalize_company_domain
from trusted_router.config import MorphCustomerApproval
from trusted_router.money import VERIFICATION_MIN_LIFETIME_TOPUP_MICRODOLLARS
from trusted_router.storage_models import ApiKey, Workspace
from trusted_router.store_protocol import Store


def verified_morph_customer(
    store: Store, key: ApiKey, workspace: Workspace, approval: MorphCustomerApproval | None,
) -> bool:
    if (
        approval is None or key.workspace_id != workspace.id or workspace.id != approval.workspace_id
        or not key.creator_user_id or key.creator_user_id != approval.user_id
        or key.management or key.disabled or key.app_id or key.scopes
        or key.federated_home or workspace.federated_home or workspace.deleted
    ):
        return False
    user = store.get_user(key.creator_user_id)
    if (
        user is None or user.id != approval.user_id or user.disabled or user.suspended
        or user.account_closed_at or not user.email_verified or not user.phone_verified
        or not user.identity_verified or not user.email or user.email.count("@") != 1
        or any(c.isspace() or ord(c) < 32 for c in user.email)
    ):
        return False
    local, domain = user.email.split("@")
    # Match a reviewed DNS name, not a suffix, an MX service or a request claim.
    if not local or not domain.isascii() or not approval.domain.isascii():
        return False
    try:
        if normalize_company_domain(domain) != normalize_company_domain(approval.domain):
            return False
    except ValueError:
        return False
    return (
        store.user_is_member(user.id, workspace.id)
        and store.get_lifetime_topup_microdollars(user.id, allow_stale=False)
        >= VERIFICATION_MIN_LIFETIME_TOPUP_MICRODOLLARS
    )
