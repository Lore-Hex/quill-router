"""SiliconFlow — human-only provider config.

SiliconFlow's model library (https://www.siliconflow.com/models) is a Framer
site whose server-rendered CMS cards carry the authoritative serverless prices
for every model. The /pricing page shows only a curated subset of those cards:
reading it alone left every live chat model it omits unpriced
("awaiting-price") from the day discovery first listed them, 2026-08-13.

OpenAI-compatible chat completions at api.siliconflow.com/v1.
"""
from __future__ import annotations

import os
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from bs4 import BeautifulSoup

from scripts.pricing.base import (
    ModelPrice,
    ProviderPricingResult,
    fetch_html,
    fetch_provider,
    runtime_required_models,
)
from scripts.pricing.base import fetch_catalog_json as fetch_json
from scripts.pricing.manifest import write_discovered_chat_manifest
from scripts.pricing.model_ids import (
    canonicalize_native_model_id,
    price_aliases_for_versioned_families,
    remember_upstream_id,
)
from trusted_router.provider_contracts import KEV_DECISION, KEV_NATIVE

SLUG = "siliconflow"
URL = "https://www.siliconflow.com/models"
MODELS_URL = "https://api.siliconflow.com/v1/models"
KEV_CARD = f"{URL}/kev-4b"
KEV_METER = "https://docs.siliconflow.com/en/api-reference/systemone/create-systemone.md"
MANIFEST_PATH = (
    Path(__file__).resolve().parents[3]
    / "src"
    / "trusted_router"
    / "data"
    / "provider_models"
    / "siliconflow.json"
)

EXPECTED_MODELS: list[str] = []  # parser tolerant of upstream renames
UPSTREAM_ID_MAP: dict[str, str] = {}
_DISCOVERED_MANIFEST_ROWS: dict[str, dict[str, Any]] = {}

# SiliconFlow's public pricing card remains unversioned while its authenticated
# model catalog exposes dated DeepSeek Flash snapshots. The family relationship
# is human-approved here; only IDs actually present in /v1/models can inherit it.
_VERSIONED_PRICE_FAMILIES = {
    "deepseek/deepseek-v4-flash-": "deepseek/deepseek-v4-flash",
}


# Human-approved Kev-4B input tariff (USD micro-dollars per million tokens).
# The hourly refresh only RENEWS this price; it never adopts a different one.
# Card text is too loosely structured to trust a changed number on its own
# (cached/uncached footnotes, abbreviated units), so a change fails closed,
# alerts, and needs a reviewed commit updating this constant.
KEV_APPROVED_INPUT_PRICE_PER_M = 42_000


def _kev_row(card: str, spec: str, now: datetime) -> dict[str, Any]:
    # The blank output cell is NOT evidence of free output. Check the
    # System One usage schema independently on every renewal.
    page = BeautifulSoup(card, "html.parser")
    # Collapse every Unicode space (NBSP included) so labels compare exactly.
    body = " ".join(" ".join(page.stripped_strings).split())
    meter = " ".join(spec.split())
    if (not page.title or not page.title.get_text(strip=True).startswith(f"{KEV_NATIVE} - ")
            or "Call **Kev-4B** with `POST /systemone`" not in meter
            or "Token usage for this request. Input tokens are billed; output tokens are currently free." not in meter):
        raise ValueError("siliconflow: cannot confirm Kev-4B input-only meter")
    # Whitelist the card's exact tariff block, as served since 2026-12-23:
    # "Max output: Input: $ 0.042 / M Tokens Output: $ / M Tokens". Any other
    # layout fails closed (the hourly refresh then alerts and keeps the
    # committed price until it expires), so a redesign needs a human look.
    tariff = re.compile(
        r"Max output: Input: \$ (?P<rate>[0-9]+(?:\.[0-9]{1,6})?) / M Tokens"
        r" Output: \$ (?:0(?:\.0+)? )?/ M Tokens"
    )
    matches = tariff.findall(body)
    # The block must be the card's only price: exactly its two "$" fields and
    # two per-token units; any other priced field anywhere fails closed:
    # any currency symbol or code, and any "/ <unit> tokens" or
    # "per <unit> tokens" rate, however the unit is written.
    if (len(matches) != 1
            or len(re.findall(r"[$\u00a2-\u00a5\u20a0-\u20cf]", body)) != 2
            or re.search(r"(?i)\b(?:usd|cny|rmb|eur|gbp|cents?|dollars?)\b", body)
            or len(re.findall(r"(?i)(?:/|\bper\b)\s*(?:\S+\s*){0,2}?tokens?\b", body)) != 2):
        raise ValueError("siliconflow: missing or ambiguous Kev-4B tariff")
    rate = int(Decimal(matches[0]) * 1_000_000)
    if rate != KEV_APPROVED_INPUT_PRICE_PER_M:
        raise ValueError(
            f"siliconflow: Kev-4B card shows {rate} per M, approved price is "
            f"{KEV_APPROVED_INPUT_PRICE_PER_M}; needs price review"
        )
    if rate <= 0:
        raise ValueError("siliconflow: invalid Kev-4B input price")
    # Same 12-24 hour bound as Drex, without aging out unrelated chat models.
    deadline = now.replace(hour=now.hour // 12 * 12, minute=0, second=0, microsecond=0) + timedelta(days=1)
    return {
        "id": KEV_DECISION, "upstream_id": KEV_NATIVE, "display_name": KEV_NATIVE,
        "model_type": "decision", "input_modalities": ["text"], "output_modalities": ["decision"],
        "endpoints": ["decide"], "context_length": 8192, "routable": True,
        "supported_features": [], "supported_sampling_parameters": [],
        "pricing_source": KEV_CARD, "pricing_valid_until": deadline.isoformat(),
        "input_token_price_per_m": rate, "output_token_price_per_m": 0,
    }


def _tokens(label: str) -> int | None:
    """A card's rounded size in tokens: "1049K" is 1,048,576 and "262K" is
    262,144. Windows are multiples of 8,192 as a rule; one that is not is taken
    at the figure on the card."""
    match = re.fullmatch(r"([1-9]\d{0,4})[Kk]", label.strip())
    if match is None:
        return None
    stated = int(match[1]) * 1000
    exact = round(stated / 8192) * 8192
    return exact if stated - 500 <= exact < stated + 500 else stated


def stated_windows(html: str) -> dict[str, int]:
    """The window of each model as its card in the model library states it, by
    the model's name in lower case. /v1/models gives none, and without one the
    catalog takes the model's own, whatever SiliconFlow serves."""
    windows: dict[str, int] = {}
    for card in BeautifulSoup(html, "html.parser").find_all("a"):
        names = card.select('[data-framer-name="model_name"]')
        sizes = card.select('[data-framer-name="context_length"]')
        if len(names) != 1 or len(sizes) != 1:
            continue
        tokens = _tokens(sizes[0].get_text(" ", strip=True))
        if tokens is not None:
            name = names[0].get_text(" ", strip=True).rsplit("/", 1)[-1].casefold()
            windows[name] = min(tokens, windows.get(name, tokens))
    return windows


def canonical_model_id(native_id: str) -> str | None:
    if native_id == KEV_NATIVE:
        return KEV_DECISION
    mid = canonicalize_native_model_id(native_id)
    return None if mid == KEV_DECISION else mid


def _live_model_rows() -> dict[str, dict[str, Any]]:
    api_key = os.environ.get("SILICON_FLOW_API_KEY") or os.environ.get(
        "SILICONFLOW_API_KEY"
    )
    if not api_key:
        return {}
    payload = fetch_json(
        MODELS_URL,
        extra_headers={"Authorization": f"Bearer {api_key}"},
    )
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise RuntimeError("siliconflow: /v1/models response has no data list")
    discovered: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        native_id = row.get("id")
        if not isinstance(native_id, str):
            continue
        canonical_id = canonical_model_id(native_id)
        if canonical_id == KEV_DECISION:
            discovered[KEV_DECISION] = _kev_row(fetch_html(KEV_CARD), fetch_html(KEV_METER), datetime.now(UTC))
            remember_upstream_id(UPSTREAM_ID_MAP, KEV_DECISION, native_id)
            continue
        if canonical_id is None:
            continue
        discovered[canonical_id] = {
            "id": canonical_id,
            "upstream_id": native_id,
            "display_name": str(row.get("name") or native_id),
            "endpoints": ["chat/completions"],
        }
        remember_upstream_id(UPSTREAM_ID_MAP, canonical_id, native_id)
    return discovered


def fetch() -> ProviderPricingResult:
    global _DISCOVERED_MANIFEST_ROWS  # noqa: PLW0603

    _DISCOVERED_MANIFEST_ROWS = {}
    live_rows = _live_model_rows()
    live_model_ids = set(live_rows)
    price_aliases = price_aliases_for_versioned_families(
        live_model_ids,
        _VERSIONED_PRICE_FAMILIES,
    )
    windows: dict[str, int] = {}

    def capture(page: str) -> str:
        windows.update(stated_windows(page))
        return page

    result = fetch_provider(
        slug=SLUG,
        url=URL,
        source_transform=capture,
        expected_models=EXPECTED_MODELS,
        # Kev is priced independently; never send it to the chat parser.
        required_models=(runtime_required_models(SLUG) | frozenset(price_aliases)) - {KEV_DECISION},
        require_runtime_models=False,
        required_model_price_aliases=price_aliases,
    )
    result.prices.pop(KEV_DECISION, None)
    if KEV_DECISION in live_rows:
        result.prices[KEV_DECISION] = ModelPrice(live_rows[KEV_DECISION]["input_token_price_per_m"], 0)
    if live_model_ids:
        result.notes.append(
            f"matched pricing against {len(live_model_ids)} authenticated live models"
        )
    if live_rows:
        for row in live_rows.values():
            window = windows.get(row["upstream_id"].rsplit("/", 1)[-1].casefold())
            if window:
                row.setdefault("context_length", window)
        if not windows:
            result.notes.append("read no context window in the model library; kept the last ones")
    _DISCOVERED_MANIFEST_ROWS = live_rows
    return result


def write_provider_manifest(result: ProviderPricingResult) -> list[str]:
    return write_discovered_chat_manifest(
        replace(result, source="api"),
        manifest_path=MANIFEST_PATH,
        discovered_rows=_DISCOVERED_MANIFEST_ROWS,
        source_url=MODELS_URL,
    )
