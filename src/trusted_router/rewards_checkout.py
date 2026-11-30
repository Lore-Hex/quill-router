"""Session-bound checkout evidence for optional rewards presentation."""
from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import time

from trusted_router.storage_models import AuthSession

COOKIE = "tr_rewards_checkout"
MAX_AGE = 7 * 24 * 60 * 60


def checkout_token(session: AuthSession, workspace_id: str, issued: int) -> str:
    signature = hmac.new(
        session.secret_hash.encode(),
        f"rewards-checkout:{session.hash}:{workspace_id}:{issued}".encode(), hashlib.sha256,
    ).hexdigest()
    return f"{issued}.{signature}"


def checkout_started_at(session: AuthSession, workspace_id: str, token: str) -> dt.datetime | None:
    if len(token) > 96:
        return None
    try:
        issued = int(token.split(".", 1)[0])
    except ValueError:
        return None
    if not 0 <= time.time() - issued <= MAX_AGE:
        return None
    if not hmac.compare_digest(token.encode(), checkout_token(session, workspace_id, issued).encode()):
        return None
    return dt.datetime.fromtimestamp(issued, dt.UTC)
