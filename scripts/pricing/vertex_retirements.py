"""Read the retirement dates that Google lists for its models on Vertex AI.

Google mails a notice for some retirements only, so the dates of Gemini 2.5
(October 20, 2026) passed unseen. The hourly refresh keeps each listed date on
the model's Vertex row. It takes nothing off sale: Google may extend a date
without a notice, and a person enters a cutover in provider_lifecycle.
"""

from __future__ import annotations

import html
import re
from datetime import UTC, datetime
from typing import Any

from trusted_router.provider_manifest_policy import (
    LISTED_RETIREMENT_ON,
    LISTED_RETIREMENT_REPLACEMENTS,
)

URL = "https://docs.cloud.google.com/gemini/platform/models/model-versions"
_CELL = re.compile(r"<t[hd]\b[^>]*>(.*?)</t[hd]>", re.S | re.I)
_CODE = re.compile(r"<code\b[^>]*>(.*?)</code>", re.S | re.I)
_NATIVE_ID = re.compile(r"[a-z0-9][a-z0-9.@-]*")
_DATE = re.compile(r"[A-Z][a-z]+ \d{1,2}, \d{4}")
# The ways the page says that no end is scheduled.
_NO_FIRM_DATE = re.compile(
    rf"|No retirement date announced|{_DATE.pattern} or later|No sooner than {_DATE.pattern}"
)
_FOOTNOTE = re.compile(r"<sup\b.*?</sup>", re.S | re.I)
_HEADINGS = ["Model ID", "Release date", "Retirement date"]


def _text(cell: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", _FOOTNOTE.sub("", cell))).split())


def parse(page: str) -> dict[str, tuple[str | None, tuple[str, ...]]]:
    """Native model ID -> (ISO date, native replacement IDs).

    The date is None where Google has set none, or only an earliest one
    ("October 13, 2027 or later"): such a model is not scheduled to end.
    Anything else is an error. The table of long-retired models always reads, so
    a change to only the current tables must not pass for a page without dates.
    """
    found: dict[str, tuple[str | None, tuple[str, ...]]] = {}
    for table in re.findall(r"<table\b.*?</table>", page, re.S | re.I):
        rows = [_CELL.findall(row) for row in re.findall(r"<tr\b.*?</tr>", table, re.S | re.I)]
        headings = [_text(cell) for cell in rows[0][:3]] if rows else []
        if headings[:1] != _HEADINGS[:1]:
            continue
        if headings != _HEADINGS:
            raise ValueError(f"google-vertex: retirement table has headings {headings}")
        for cells in rows[1:]:
            if len(cells) != 4:
                raise ValueError("google-vertex: retirement table changed shape")
            native = _text(cells[0])
            listed = _text(cells[2]).rstrip("*").rstrip()
            native = native.rstrip("*").rstrip()
            if not _NATIVE_ID.fullmatch(native) or not (_DATE.fullmatch(listed) or _NO_FIRM_DATE.fullmatch(listed)):
                raise ValueError(f"google-vertex: unread retirement row {native!r}: {listed!r}")
            date = (
                datetime.strptime(listed, "%B %d, %Y").replace(tzinfo=UTC).date().isoformat()
                if _DATE.fullmatch(listed) else None
            )
            entry = (date, tuple(_text(code) for code in _CODE.findall(cells[3])))
            if found.setdefault(native, entry) != entry:
                raise ValueError(f"google-vertex: two retirement dates for {native}")
    gemini = [date for native, (date, _) in found.items() if native.startswith("gemini-")]
    if None not in gemini or not any(gemini):
        raise ValueError("google-vertex: the retirement page lacks its current or its dated Gemini models")
    return found


def annotate(
    rows: dict[str, dict[str, Any]],
    existing: dict[str, dict[str, Any]],
    listed: dict[str, tuple[str | None, tuple[str, ...]]],
) -> None:
    """Put each listed date on its row; clear one that Google took back."""
    for model_id, row in rows.items():
        date, replacements = listed.get(row["upstream_id"], (None, ()))
        if date:
            row[LISTED_RETIREMENT_ON] = date
            row[LISTED_RETIREMENT_REPLACEMENTS] = [f"google/{native}" for native in replacements]
        elif row["upstream_id"] in listed and LISTED_RETIREMENT_ON in existing.get(model_id, {}):
            row[LISTED_RETIREMENT_ON] = None
            row[LISTED_RETIREMENT_REPLACEMENTS] = []
