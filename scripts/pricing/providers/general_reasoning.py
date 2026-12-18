"""General Reasoning's public OpenAI inventory and model-specific release tariff."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from bs4 import BeautifulSoup

from scripts.pricing.base import ModelPrice, ProviderPricingResult, fetch_catalog_json, fetch_html
from scripts.pricing.manifest import write_discovered_chat_manifest
from scripts.pricing.providers._reviewed_catalog import usd_per_million
from trusted_router.provider_contracts import RELIC_MODEL, RELIC_NATIVE

SLUG = "general-reasoning"
URL = "https://api.gr.inc/v1/models"
PRICING_URL = "https://www.gr.inc/releases/relic"
MANIFEST_PATH = Path(__file__).resolve().parents[3] / "src/trusted_router/data/provider_models/general-reasoning.json"
MANIFEST_STALE_FALLBACK = True
UPSTREAM_ID_MAP: dict[str, str] = {}
_DISCOVERED_ROWS: dict[str, dict[str, Any]] = {}


def canonical_model_id(native_id: str) -> str:
    return f"{SLUG}/{native_id}"


def _release_price(html: str) -> ModelPrice:
    paragraphs = BeautifulSoup(html, "html.parser").find_all("p")
    rates = [
        match.groups()
        for paragraph in paragraphs
        if RELIC_NATIVE in paragraph.get_text().lower()
        for match in re.finditer(
            r"GR API for \$([\d.]+) per million input tokens and \$([\d.]+) per million output tokens",
            " ".join(paragraph.stripped_strings),
        )
    ]
    if len(rates) != 1:
        raise ValueError("general-reasoning: missing or ambiguous Relic rates")
    prompt, output = map(usd_per_million, rates[0])
    if (prompt, output) != (100_000, 300_000):
        raise ValueError("general-reasoning: Relic tariff changed; review required")
    return ModelPrice(prompt, output)


def fetch() -> ProviderPricingResult:
    _DISCOVERED_ROWS.clear()
    UPSTREAM_ID_MAP.clear()
    inventory = fetch_catalog_json(URL, follow_redirects=False)
    if not isinstance(inventory, dict) or not isinstance(inventory.get("data"), list):
        raise ValueError("general-reasoning: invalid inventory")
    rows: dict[str, dict[str, Any]] = {}
    for item in inventory["data"]:
        native = item.get("id") if isinstance(item, dict) else None
        if not isinstance(native, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,159}", native):
            raise ValueError("general-reasoning: invalid model ID")
        mid = canonical_model_id(native)
        if mid in rows:
            raise ValueError("general-reasoning: duplicate model ID")
        if native != RELIC_NATIVE:
            rows[mid] = {
                "id": mid, "upstream_id": native, "routable": False, "routable_reason": "review-pending",
                "endpoints": [], "input_modalities": [], "output_modalities": [],
            }
            continue
        # No billing fields exist in this inventory. Never override a future
        # API tariff, cache policy or changed owner with the launch article.
        if item.get("object") != "model" or item.get("owned_by") != "chaty2k" or set(item) - {
            "id", "object", "created", "owned_by",
        }:
            raise ValueError("general-reasoning: unreviewed Relic inventory contract")
        rows[mid] = {
            "id": mid, "upstream_id": native, "display_name": "Relic Y2K 20B Chat",
            "model_type": "chat", "input_modalities": ["text"], "output_modalities": ["text"],
            "endpoints": ["chat/completions"], "supported_features": ["chat", "completion"],
            "context_length": 131072, "routable": True,
        }
    if RELIC_MODEL not in rows:
        raise ValueError("general-reasoning: Relic missing from upstream inventory")
    price = _release_price(fetch_html(PRICING_URL))
    _DISCOVERED_ROWS.update(rows)
    UPSTREAM_ID_MAP.update({mid: row["upstream_id"] for mid, row in rows.items()})
    return ProviderPricingResult(
        slug=SLUG, prices={RELIC_MODEL: price}, source="deterministic", fetched_url=PRICING_URL,
        notes=[f"{mid} needs capability and price review" for mid in rows if mid != RELIC_MODEL],
    )


def write_provider_manifest(result: ProviderPricingResult) -> list[str]:
    if RELIC_MODEL not in _DISCOVERED_ROWS:
        raise RuntimeError("general-reasoning: fetch must succeed before publication")
    return write_discovered_chat_manifest(
        result, manifest_path=MANIFEST_PATH, discovered_rows=_DISCOVERED_ROWS,
        source_url=URL, pricing_source_url=PRICING_URL, hold_tier_removal=True,
        operator_hold_reasons={mid: "review-pending" for mid in _DISCOVERED_ROWS if mid != RELIC_MODEL},
    )
