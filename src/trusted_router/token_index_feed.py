"""The published NYTE Token Index as data: latest levels and daily closes.

Reads only what /index already publishes (content/token_index.py and the chart series), so the
feed, the MCP and the page cannot disagree. No constituents, weights, volumes or customer data.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from trusted_router.content import token_index

Series = Literal["ALL", "AAA", "A", "B", "C"]

SERIES_PATH = Path(__file__).resolve().parent / "static/token-index/series.json"
INDEX_URL = "https://nytokenexchange.com/index"
UNIT = "USD per billion tokens"
NOTICE = "Provisional. Not for trading. Index levels are a reference, not executable quotes. Past values can be revised."
# The index is refreshed once a day through the last complete UTC day. Older than this, say so.
STALE_AFTER_DAYS = 3


def _today() -> date:
    return datetime.now(UTC).date()


@lru_cache(maxsize=1)
def _published() -> dict[str, Any]:
    data: dict[str, Any] = json.loads(SERIES_PATH.read_text())
    return data


def _envelope() -> dict[str, Any]:
    as_of = date.fromisoformat(token_index.AS_OF_ISO)
    return {
        "name": "NYTE Token Index",
        "as_of": token_index.AS_OF_ISO,
        "stale": (_today() - as_of).days > STALE_AFTER_DAYS,
        "unit": UNIT,
        "notice": NOTICE,
        "attribution": {"text": "Source: NYTE Token Index", "url": INDEX_URL},
    }


def latest() -> dict[str, Any]:
    grades = {str(grade["code"]): grade for grade in token_index.GRADES}
    rows = []
    for code, quote in token_index.QUOTES.items():
        row: dict[str, Any] = {
            "series": code,
            "label": quote["label"],
            "value": quote["value"],
            "change_7d_percent": quote["change_7d"],
        }
        if code in grades:
            row["description"] = grades[code]["use"]
            row["example_models"] = grades[code]["examples"]
        rows.append(row)
    return {**_envelope(), "series": rows}


def history(series: Series, start: date | None = None, end: date | None = None) -> dict[str, Any]:
    """Daily closes for one series, oldest first, both ends included, days without a value left out. Raises ValueError on a reversed range."""
    if start is not None and end is not None and start > end:
        raise ValueError("start must not be after end")
    data = _published()
    first = date.fromisoformat(data["start"])
    closes = []
    first_available = None
    for offset, value in enumerate(data["series"][series]):
        if value is None:
            continue
        day = first + timedelta(days=offset)
        first_available = first_available or day.isoformat()
        if (start is not None and day < start) or (end is not None and day > end):
            continue
        closes.append({"date": day.isoformat(), "value": value})
    return {
        **_envelope(),
        "series": series,
        "label": token_index.QUOTES[series]["label"],
        "first_available": first_available,
        "closes": closes,
    }
