"""Retirement dates that a provider lists for models it still serves.

These are the provider's own dates, as the price refresh read them. They end no
sale: provider_lifecycle holds the cutovers that do.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime
from functools import lru_cache
from pathlib import Path

from trusted_router import refreshed_data
from trusted_router.provider_manifest_policy import RETIREMENT_PAGE

log = logging.getLogger(__name__)

PROVIDER = "google-vertex"


@dataclass(frozen=True)
class ListedRetirement:
    on: date | None  # None: on the page, without a firm date.
    replacements: tuple[str, ...]


@lru_cache(maxsize=2)
def _read(path: Path) -> tuple[dict[str, ListedRetirement], datetime | None]:
    """What the refresh last read; nothing, as if never read, if that is damaged.
    Every model page asks, so this must not raise."""
    try:
        page = json.loads(path.read_text(encoding="utf-8")).get(RETIREMENT_PAGE)
        if page is None:
            return {}, None
        read_at = datetime.fromisoformat(page["read_at"])
        if read_at.tzinfo is None:
            raise ValueError("no time zone")
        read_at = read_at.astimezone(UTC)
        if not page["models"] or not all(
            isinstance(row["replacements"], list) and all(isinstance(name, str) for name in row["replacements"])
            for row in page["models"].values()
        ):
            raise ValueError("no models, or replacements that are no list of names")
        return {
            native: ListedRetirement(
                date.fromisoformat(row["on"]) if row["on"] is not None else None, tuple(row["replacements"]),
            )
            for native, row in page["models"].items()
        }, read_at
    except Exception as exc:
        log.warning("listed_retirements.unread path=%s err=%s", path.name, type(exc).__name__)
        return {}, None


def listed_retirements() -> dict[str, ListedRetirement]:
    """By Google's own model ID (a Vertex endpoint's upstream_id)."""
    return _read(refreshed_data.PROVIDER_MODELS / f"{PROVIDER}.json")[0]


def page_read_at() -> datetime | None:
    return _read(refreshed_data.PROVIDER_MODELS / f"{PROVIDER}.json")[1]
