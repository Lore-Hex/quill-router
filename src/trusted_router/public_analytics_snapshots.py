"""Validation shared by public consumers of precomputed analytics snapshots."""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from typing import Any

PUBLIC_ANALYTICS_SNAPSHOT_MAX_AGE_SECONDS = 600


def snapshot_time_utc(generated_at: object) -> dt.datetime | None:
    if not isinstance(generated_at, str):
        return None
    try:
        generated = dt.datetime.fromisoformat(generated_at.replace("Z", "+00:00"))
        if generated.tzinfo is None:
            return generated.replace(tzinfo=dt.UTC)
        return generated.astimezone(dt.UTC)
    except (ValueError, OverflowError):
        return None


def current_public_analytics_snapshot(
    name: str,
    *,
    reader: Callable[[str], dict[str, Any] | None],
    now: dt.datetime | None = None,
    max_age_seconds: int = PUBLIC_ANALYTICS_SNAPSHOT_MAX_AGE_SECONDS,
) -> dict[str, Any] | None:
    payload = reader(name)
    if not isinstance(payload, dict):
        return None
    generated = snapshot_time_utc(payload.get("generated_at"))
    if generated is None:
        return None
    current = now or dt.datetime.now(dt.UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=dt.UTC)
    age = (current.astimezone(dt.UTC) - generated).total_seconds()
    if age < 0 or age > max_age_seconds:
        return None
    return payload
