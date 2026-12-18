"""DeepSeek authenticated availability plus official token pricing."""

from __future__ import annotations

import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from bs4 import BeautifulSoup

from scripts.pricing.base import (
    ModelPrice,
    ProviderPricingResult,
    fetch_provider,
    runtime_required_models,
)
from scripts.pricing.base import (
    fetch_catalog_json as fetch_json,
)
from scripts.pricing.manifest import write_discovered_chat_manifest
from scripts.pricing.model_ids import price_aliases_for_versioned_families, remember_upstream_id
from scripts.pricing.openai_catalog import discover_available_priced_chat_catalog
from trusted_router.provider_contracts import DEEPSEEK_FLASH_1214
from trusted_router.provider_lifecycle import deepseek_off_peak_price, provider_model_retired

SLUG = "deepseek"
URL = "https://api-docs.deepseek.com/quick_start/pricing/"
MODELS_URL = "https://api.deepseek.com/models"
MANIFEST_PATH = (
    Path(__file__).resolve().parents[3]
    / "src"
    / "trusted_router"
    / "data"
    / "provider_models"
    / "deepseek.json"
)
EXPECTED_MODELS = ["deepseek/deepseek-v4-flash"]
_NATIVE_TO_MODEL_ID = {
    "deepseek-flash": "deepseek/deepseek-flash",
    "deepseek-v4-flash": "deepseek/deepseek-v4-flash",
    "deepseek-v4-pro": "deepseek/deepseek-v4-pro",
    "deepseek-chat": "deepseek/deepseek-chat",
    "deepseek-reasoner": "deepseek/deepseek-reasoner",
}
UPSTREAM_ID_MAP: dict[str, str] = {}
_VERSIONED_PRICE_FAMILIES = {
    "deepseek/deepseek-v4-flash-": "deepseek/deepseek-v4-flash",
}
_PERSISTED_VERSIONED_MODELS = frozenset({"deepseek/deepseek-v4-flash-0731"})
_DISCOVERED_MANIFEST_ROWS: dict[str, dict[str, Any]] = {}


def _confirms_flash_1214(document: str) -> bool:
    """Require one unambiguous model/version column, not a changelog mention."""
    versions = []
    for table in BeautifulSoup(document, "html.parser").find_all("table"):
        headers: list[str] = []
        for row in table.find_all("tr"):
            cells = [cell.get_text(" ", strip=True).lower() for cell in row.find_all(["th", "td"])]
            if not cells:
                continue
            if cells[0] == "model":
                headers = [re.sub(r"\s*\(\d+\)$", "", name) for name in cells[1:]]
            elif cells[0] == "model version" and "deepseek-flash" in headers:
                if len(cells) != len(headers) + 1 or headers.count("deepseek-flash") != 1:
                    return False
                versions.append(cells[1 + headers.index("deepseek-flash")])
    return versions == ["deepseek-v4.1-flash-1214"]


def fetch() -> ProviderPricingResult:
    global _DISCOVERED_MANIFEST_ROWS  # noqa: PLW0603

    _DISCOVERED_MANIFEST_ROWS = {}
    UPSTREAM_ID_MAP.clear()
    required_models = frozenset(
        model for model in (
            _PERSISTED_VERSIONED_MODELS | (
                runtime_required_models(SLUG)
                & (set(_NATIVE_TO_MODEL_ID.values()) | {"deepseek/deepseek-v4-pro-0813"})
            )
            | frozenset(EXPECTED_MODELS) | {"deepseek/deepseek-flash"}
        )
        if not provider_model_retired(SLUG, model)
    )
    # Aggregator endpoint listings are discovery hints, not evidence that a
    # dated checkpoint is a callable direct API ID. Requiring them here made
    # the 1017 launch rewrite this parser and fail every publication gate.
    # Native availability below remains authoritative; do not invent aliases
    # from a version label attached to the provider's rolling Flash endpoint.
    price_aliases = price_aliases_for_versioned_families(
        required_models,
        _VERSIONED_PRICE_FAMILIES,
    )
    for model_id in price_aliases:
        remember_upstream_id(UPSTREAM_ID_MAP, model_id, "deepseek-v4-flash")
    price_aliases.update({
        "deepseek/deepseek-flash": "deepseek/deepseek-v4-flash",
        "deepseek/deepseek-v4-flash": "deepseek/deepseek-flash",
        "deepseek/deepseek-v4-pro-0813": "deepseek/deepseek-v4-pro",
    })
    flash_1214 = False

    def check_version(document: str) -> str:
        nonlocal flash_1214
        flash_1214 = _confirms_flash_1214(document)
        return document

    result = fetch_provider(
        slug=SLUG,
        url=URL,
        expected_models=EXPECTED_MODELS,
        required_models=required_models,
        required_model_price_aliases=price_aliases,
        require_runtime_models=False,
        source_transform=check_version,
    )
    # The live API renamed Flash before the pricing page. A tiny direct probe
    # verified that deepseek-v4-flash returns model=deepseek-flash (2026-09-10).
    # This is a rolling route, not evidence of any immutable release's weights.
    for model_id in {*result.prices, "deepseek/deepseek-flash"}:
        if provider_model_retired(SLUG, model_id):
            result.prices.pop(model_id, None)
            continue
        price = deepseek_off_peak_price(model_id)
        if price is not None:
            result.prices[model_id] = ModelPrice(
                price.prompt_microdollars_per_million_tokens,
                price.completion_microdollars_per_million_tokens,
                prompt_cached_micro_per_m=price.prompt_cached_microdollars_per_million_tokens,
            )
    api_key = os.environ.get("DEEPSEEK_API_KEY")
    if not api_key:
        _DISCOVERED_MANIFEST_ROWS = {}
        result.notes.append("DEEPSEEK_API_KEY unavailable; skipped model discovery")
        return result
    payload = fetch_json(
        MODELS_URL,
        extra_headers={"Authorization": f"Bearer {api_key}"},
    )
    raw_rows = payload.get("data") if isinstance(payload, dict) else None
    rows = [row for row in raw_rows if isinstance(row, dict)] if isinstance(raw_rows, list) else []
    if any(row.get("id") == "deepseek-flash" for row in rows) and not any(
        row.get("id") == "deepseek-v4-flash" for row in rows
    ):
        # Retain the separately verified backwards-compatible rolling API ID.
        rows.append({"id": "deepseek-v4-flash"})
    discovered = discover_available_priced_chat_catalog(
        rows,
        prices=result.prices,
        explicit_map=_NATIVE_TO_MODEL_ID,
        upstream_id_map=UPSTREAM_ID_MAP,
    )
    if not discovered:
        raise RuntimeError("deepseek: no priced chat models found in authenticated catalog")
    # The official model-details table documents these shared chat capabilities
    # and 1M context; /models currently returns only id/object/owned_by. Without
    # this metadata the renamed Flash row would lose tools and advertise 0 context.
    for row in discovered.values():
        if row["id"] not in {
            "deepseek/deepseek-flash", "deepseek/deepseek-v4-flash", "deepseek/deepseek-v4-pro",
        }:
            continue
        row.setdefault("context_length", 1_048_576)
        row["supported_features"] = ["function-calling", "json-mode", "reasoning-effort"]
        if row["id"] == "deepseek/deepseek-flash":
            row["display_name"] = "DeepSeek V4.1 Flash (rolling)"
    # This is a TR release ID, not a second native API name. Refresh only
    # while both the documented version and authenticated route agree.
    rolling = discovered.get("deepseek/deepseek-flash")
    if flash_1214 and rolling and rolling["upstream_id"] == "deepseek-flash":
        discovered[DEEPSEEK_FLASH_1214] = {
            **rolling,
            "id": DEEPSEEK_FLASH_1214,
            "display_name": "DeepSeek V4.1 Flash 1214",
            "pricing_source": URL,
            "pricing_valid_until": (datetime.now(UTC) + timedelta(days=1)).replace(microsecond=0).isoformat(),
        }
        result.prices[DEEPSEEK_FLASH_1214] = result.prices[rolling["id"]]
        remember_upstream_id(UPSTREAM_ID_MAP, DEEPSEEK_FLASH_1214, rolling["upstream_id"])
    _DISCOVERED_MANIFEST_ROWS = discovered
    result.source = "api"
    result.fetched_url = MODELS_URL
    result.notes.append(
        f"intersected official pricing with {len(discovered)} authenticated chat models"
    )
    return result


def write_provider_manifest(result: ProviderPricingResult) -> list[str]:
    def hold_unconfirmed_release(rows: list[Any]) -> None:
        # Do not wait for the ordinary multi-miss delisting grace period
        # when the same API name could already serve different weights.
        if DEEPSEEK_FLASH_1214 not in _DISCOVERED_MANIFEST_ROWS:
            for row in rows:
                if isinstance(row, dict) and row.get("id") == DEEPSEEK_FLASH_1214 and row.get("routable") is not False:
                    row.update(routable=False, routable_reason="delisted-upstream")

    return write_discovered_chat_manifest(
        result,
        manifest_path=MANIFEST_PATH,
        discovered_rows=_DISCOVERED_MANIFEST_ROWS,
        source_url=MODELS_URL,
        prepare_rows=hold_unconfirmed_release,
        confirmed_disabled_ids={DEEPSEEK_FLASH_1214},
    )
