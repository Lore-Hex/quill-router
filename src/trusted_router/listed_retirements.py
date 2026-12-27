"""Retirement dates that a provider lists for models it still serves.

These are the provider's own dates, as the price refresh read them. They end no
sale: provider_lifecycle holds the cutovers that do.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path

from trusted_router import refreshed_data
from trusted_router.provider_manifest_policy import (
    LISTED_RETIREMENT_ON,
    LISTED_RETIREMENT_REPLACEMENTS,
    RETIREMENT_PAGE_READ_AT,
)

log = logging.getLogger(__name__)

PROVIDER = "google-vertex"


@dataclass(frozen=True)
class ListedRetirement:
    on: date
    replacements: tuple[str, ...]


@lru_cache(maxsize=2)
def _read(path: Path) -> tuple[dict[str, ListedRetirement], datetime | None]:
    """What the refresh last read; nothing, as if never read, if the file is damaged.
    Every model page asks, so this must not raise."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        read_at = datetime.fromisoformat(raw[RETIREMENT_PAGE_READ_AT])
        if read_at.tzinfo is None:
            raise ValueError("no time zone")
        return {
            row["id"]: ListedRetirement(
                date.fromisoformat(row[LISTED_RETIREMENT_ON]),
                tuple(row.get(LISTED_RETIREMENT_REPLACEMENTS) or ()),
            )
            for row in raw["models"] if row.get(LISTED_RETIREMENT_ON)
        }, read_at
    except (OSError, ValueError, KeyError, TypeError) as exc:
        log.warning("listed_retirements.unread path=%s err=%s", path.name, type(exc).__name__)
        return {}, None


def listed_retirements() -> dict[str, ListedRetirement]:
    """By model ID, for Google Vertex."""
    return _read(refreshed_data.PROVIDER_MODELS / f"{PROVIDER}.json")[0]


def page_read_at() -> datetime | None:
    return _read(refreshed_data.PROVIDER_MODELS / f"{PROVIDER}.json")[1]
