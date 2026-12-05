"""Identity verification before use, for accounts on a disposable email domain.

An account whose email is at a disposable domain
(``signup_gate.is_disposable_email``) and whose identity is not approved may
not use the service: gateway authorize and validate refuse its workspaces, and
no API key can be created for them. Approval lifts the gate with no operator
action.

The gateway hot path reads no user. The decision is carried on the workspace
document as the document-only pause cause ``IDENTITY_PAUSE_CAUSE``, which
every path that admits new work already reads with the document it loads:
Python authorize and validate (``assert_workspace_billing_active``) and the Go
edge's key context (any pause cause hands the request back to Python). The
leased fast path needs trust tier 3, which an owner without approved identity
cannot reach (``trust_tiers.compute_trust_tier`` caps them at tier 1).

The cause follows the owner, written here off the hot path:

* when an identity decision is applied (the Veriff webhook, the decision
  reconciler and the development fallback), and when a verified email is
  attached;
* at every key creation, which also checks the creating user directly, so a
  workspace whose cause was never written cannot get a first key;
* when the user opens the console verification page.

Workspaces that already had keys when the gate shipped, and owners whose
domain is added to the list later, need ``scripts/sync_identity_gate.py``.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import HTTPException

from trusted_router.errors import api_error
from trusted_router.signup_gate import is_disposable_email
from trusted_router.storage_models import IDENTITY_PAUSE_CAUSE, User, Workspace
from trusted_router.types import ErrorType

logger = logging.getLogger("trusted_router.identity_gate")

IDENTITY_VERIFICATION_PATH = "/console/account/verification"
IDENTITY_REQUIRED_MESSAGE = (
    "Accounts with a disposable email address must complete identity "
    "verification before using TrustedRouter. Verify your identity in the "
    f"console at {IDENTITY_VERIFICATION_PATH}; access resumes automatically "
    "once it is approved."
)


def identity_verification_required(user: User | None) -> bool:
    """Whether this user must verify identity before using the service."""
    return (
        user is not None
        and is_disposable_email(user.email)
        and not user.identity_verified
    )


def identity_paused(workspace: Any) -> bool:
    """Whether the workspace document carries the identity gate."""
    return IDENTITY_PAUSE_CAUSE in (getattr(workspace, "billing_pause_causes", None) or ())


def identity_required_error() -> HTTPException:
    return api_error(
        403,
        IDENTITY_REQUIRED_MESSAGE,
        ErrorType.VERIFICATION_REQUIRED,
        extra={
            "missing_requirements": ["identity"],
            "verification_url": IDENTITY_VERIFICATION_PATH,
        },
    )


def sync_workspace_identity_gate(
    store: Any, workspace: Workspace, owner: User | None
) -> Workspace:
    """Write or lift the workspace's identity gate to match its owner.

    Returns the workspace as stored afterwards (the argument when nothing
    changed). A federated shadow is skipped: its home plane decides, and its
    pause reaches this plane through the shadow's imported causes."""
    if workspace.federated_home or workspace.deleted:
        return workspace
    required = identity_verification_required(owner)
    if required == identity_paused(workspace):
        return workspace
    updated = store.update_workspace(workspace.id, identity_paused=required)
    logger.warning(
        "identity_gate.%s workspace_id=%s",
        "applied" if required else "lifted",
        workspace.id,
    )
    return updated if updated is not None else workspace


def sync_owner_identity_gate(store: Any, user_id: str) -> list[str]:
    """Bring every workspace the user owns in line with their state.

    Reads the user by id and their workspaces from the membership index;
    returns the ids of the workspaces whose gate changed."""
    user = store.get_user(user_id)
    if user is None:
        return []
    changed: list[str] = []
    for workspace in store.list_workspaces_for_user(user_id):
        if workspace.owner_user_id != user_id:
            continue
        # Captured first: the memory store updates the same object in place.
        before = identity_paused(workspace)
        if identity_paused(sync_workspace_identity_gate(store, workspace, user)) != before:
            changed.append(workspace.id)
    return changed


def sync_owner_identity_gate_best_effort(store: Any, user_id: str) -> None:
    """``sync_owner_identity_gate`` for callers whose own work already
    committed: a failure is logged, and the next sync (key creation, the
    verification page, the operator script) repairs it."""
    try:
        sync_owner_identity_gate(store, user_id)
    except Exception:  # noqa: BLE001 - the caller's write already committed
        logger.exception("identity_gate.sync_failed user_id=%s", user_id)


def require_identity_for_key_creation(
    store: Any,
    workspace: Workspace | None,
    *,
    acting_user: User | None = None,
    acting_user_id: str | None = None,
) -> Workspace | None:
    """Refuse an API key for a gated owner's workspace or a gated creator.

    The creating user is the session user, or for an API-key principal the
    key's creator (as billing resolves the account email). The owner's state
    also brings the workspace's stored gate up to date, so the returned
    workspace is the one to pass to ``assert_workspace_billing_active``: an
    owner approved since the gate was written gets the key, not a stale 403.
    """
    if acting_user is None and acting_user_id:
        acting_user = store.get_user(acting_user_id)
    owner: User | None = None
    if workspace is not None and workspace.owner_user_id:
        owner = (
            acting_user
            if acting_user is not None and acting_user.id == workspace.owner_user_id
            else store.get_user(workspace.owner_user_id)
        )
        try:
            workspace = sync_workspace_identity_gate(store, workspace, owner)
        except Exception:  # noqa: BLE001 - the refusal below does not depend on it
            logger.exception("identity_gate.sync_failed workspace_id=%s", workspace.id)
    if identity_verification_required(owner) or identity_verification_required(acting_user):
        raise identity_required_error()
    return workspace
