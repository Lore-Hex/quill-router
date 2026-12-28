"""An operator's block on one person's access, and its removal.

A pause covers a workspace. Its owner can still sign in and open another, so an
abusive person is blocked here too. ``User.disabled`` already refuses every
sign-in and every session; this sets it, beside a record of who did it and why.

A closed account is left alone: closing it disabled it for good.
"""
from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

from trusted_router.storage_models import User, iso_now

USER_ACCESS_EVENT = "user_access_event"


def apply_user_block(
    user: User | None,
    *,
    blocked: bool,
    operator_identity: str,
    reason: str,
    write: Callable[[str, str, Any], None],
) -> bool:
    """Set the block inside the caller's transaction. False if it was already so."""
    operator_identity, reason = operator_identity.strip(), reason.strip()
    if not operator_identity or not reason:
        raise ValueError("operator identity and reason are required")
    if user is None:
        raise ValueError("user_not_found")
    if user.account_closed_at:
        raise ValueError("account_closed")
    if user.disabled == blocked:
        return False
    user.disabled = blocked
    write("user", user.id, user)
    now = iso_now()
    write(
        USER_ACCESS_EVENT,
        f"{user.id}#{now}#{uuid.uuid4().hex}",
        {
            "user_id": user.id,
            "action": "block" if blocked else "restore",
            "operator_identity": operator_identity,
            "reason": reason,
            "recorded_at": now,
        },
    )
    return True
