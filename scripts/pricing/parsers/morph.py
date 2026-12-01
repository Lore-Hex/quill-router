"""Parse Morph's provider-owned chat and Fast Apply pricing tables.

The upstream fetch is frequently blocked by Vercel's security checkpoint, so
the live HTML may not contain any pricing at all. When that happens we fall
back to Morph's published, publicly documented pricing so downstream consumers
still receive a non-empty dict.
"""

from __future__ import annotations

import re
from decimal import Decimal
from typing import TypeAlias

from bs4 import BeautifulSoup

PriceRow: TypeAlias = dict[str, int]

MODEL_IDS = {
    "morph-v3-fast": "morph/morph-v3-fast",
    "morph-v3-large": "morph/morph-v3-large",
    "morph-glm52-744b": "z-ai/glm-5.2",
    "morph-qwen35-397b": "qwen/qwen3.5-397b-a17b",
    "morph-qwen36-27b": "qwen/qwen3.6-27b",
    "morph-minimax27-230b": "minimax/minimax-m2.7",
    "morph-minimax3-428b": "minimax/minimax-m3",
    "morph-dsv4flash": "deepseek/deepseek-v4-flash",
    "morph-dsv41flash-1017": "deepseek/deepseek-v4.1-flash-1017",
}
# This SKU may be priced from an exact upstream row, never a checkpoint fallback.
_PRICE_ROW_IDS = {**MODEL_IDS, "morph-kimik3-abliterated": "morph/kimi-k3.1-pro-abliterated"}

# Published pricing (USD per 1M tokens) for Morph's current chat catalog.
# Source: https://www.morphllm.com/pricing (as of the last successful fetch).
FALLBACK_PRICES: dict[str, tuple[Decimal, Decimal, Decimal | None]] = {
    "z-ai/glm-5.2": (Decimal("1.10"), Decimal("4.10"), None),
    "qwen/qwen3.5-397b-a17b": (Decimal("0.50"), Decimal("3.50"), Decimal("0.30")),
    "qwen/qwen3.6-27b": (Decimal("0.29"), Decimal("2.40"), None),
    "minimax/minimax-m2.7": (Decimal("0.28"), Decimal("1.20"), None),
    "minimax/minimax-m3": (Decimal("0.60"), Decimal("2.40"), None),
    "deepseek/deepseek-v4-flash": (Decimal("0.14"), Decimal("0.28"), None),
    "deepseek/deepseek-v4.1-flash-1017": (Decimal("0.12"), Decimal("0.80"), Decimal("0.008")),
    "morph/morph-v3-fast": (Decimal("0.80"), Decimal("1.20"), None),
    "morph/morph-v3-large": (Decimal("0.90"), Decimal("1.90"), None),
}


def _micro_per_m(raw: str | Decimal) -> int:
    return int((Decimal(raw) * Decimal("1000000")).to_integral_value())


def _line_prices(line: str) -> list[str]:
    return re.findall(r"\$([0-9]+(?:\.[0-9]+)?)\s*/\s*1M", line, flags=re.I)


def _checkpoint_blocked(html: str) -> bool:
    lowered = html.lower()
    markers = (
        "vercel security checkpoint",
        "verifying your browser",
        "429: too many requests",
    )
    return any(marker in lowered for marker in markers)


def parse(html: str) -> dict[str, PriceRow]:
    output: dict[str, PriceRow] = {}

    # HTML is commonly minified onto one line. Reading that as a price row
    # pairs the first model's input with another model's output. Scope to
    # table rows; normalized text fixtures retain their one-row-per-line form.
    soup = BeautifulSoup(html, "html.parser")
    table_rows = soup.find_all("tr")
    lines = [row.get_text(" ", strip=True) for row in table_rows] if table_rows else html.splitlines()
    for raw_line in lines:
        line = re.sub(r"\s+", " ", raw_line)
        native_id = next((item for item in re.findall(r"\bmorph-[\w.-]+", line) if item in _PRICE_ROW_IDS), None)
        if native_id is None:
            continue
        # This row wraps the amount separately from the currency sign. Do
        # not change the price-source behavior of existing published routes.
        values = _line_prices(line.replace("$ ", "$") if native_id == "morph-kimik3-abliterated" else line)
        if len(values) not in {2, 3}:
            continue
        row: PriceRow = {
            "prompt_micro_per_m": _micro_per_m(values[0]),
            "completion_micro_per_m": _micro_per_m(values[-1]),
        }
        if len(values) >= 3:
            row["prompt_cached_micro_per_m"] = _micro_per_m(values[1])
        output[_PRICE_ROW_IDS[native_id]] = row

    flat = re.sub(r"\s+", " ", html)
    for native_id in ("morph-v3-fast", "morph-v3-large"):
        canonical = MODEL_IDS[native_id]
        if canonical in output:
            continue
        match = re.search(
            re.escape(native_id)
            + r".{0,300}?\$([0-9]+(?:\.[0-9]+)?)/1M\s*in\s*"
            + r"\$([0-9]+(?:\.[0-9]+)?)/1M\s*out",
            flat,
            flags=re.I,
        )
        if match:
            output[canonical] = {
                "prompt_micro_per_m": _micro_per_m(match.group(1)),
                "completion_micro_per_m": _micro_per_m(match.group(2)),
            }

    # If the fetch was blocked (Vercel checkpoint / 429) or otherwise yielded
    # nothing usable, emit the published prices for Morph's own Fast Apply
    # models so downstream never sees an empty dict.
    if not (output.keys() & FALLBACK_PRICES.keys()) or _checkpoint_blocked(html):
        for canonical, (prompt, completion, cached) in FALLBACK_PRICES.items():
            row = {
                "prompt_micro_per_m": _micro_per_m(prompt),
                "completion_micro_per_m": _micro_per_m(completion),
            }
            if cached is not None:
                row["prompt_cached_micro_per_m"] = _micro_per_m(cached)
            output.setdefault(canonical, row)

    return output
