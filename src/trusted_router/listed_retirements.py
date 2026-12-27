"""Retirement dates that a provider lists for models it still serves.

These are the provider's own dates, as the price refresh read them. They end no
sale: provider_lifecycle holds the cutovers that do.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime
from functools import lru_cache

from trusted_router import refreshed_data
from trusted_router.provider_manifest_policy import (
    LISTED_RETIREMENT_ON,
    LISTED_RETIREMENT_REPLACEMENTS,
    RETIREMENT_PAGE_READ_AT,
)

PROVIDER = "google-vertex"


@dataclass(frozen=True)
class ListedRetirement:
    on: date
    replacements: tuple[str, ...]


@lru_cache(maxsize=1)
def _manifest() -> tuple[dict[str, ListedRetirement], datetime | None]:
    raw = json.loads((refreshed_data.PROVIDER_MODELS / f"{PROVIDER}.json").read_text(encoding="utf-8"))
    read_at = raw.get(RETIREMENT_PAGE_READ_AT)
    return {
        row["id"]: ListedRetirement(date.fromisoformat(row[LISTED_RETIREMENT_ON]), tuple(row.get(LISTED_RETIREMENT_REPLACEMENTS) or ()))
        for row in raw["models"] if row.get(LISTED_RETIREMENT_ON)
    }, datetime.fromisoformat(read_at) if read_at else None


def listed_retirements() -> dict[str, ListedRetirement]:
    """By model ID, for Google Vertex."""
    return _manifest()[0]


def page_read_at() -> datetime | None:
    return _manifest()[1]
