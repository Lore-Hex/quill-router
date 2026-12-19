"""Morph's authenticated inventory, priced only from its public JSON feed."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import httpx

from scripts.pricing.base import (
    PROVIDER_FETCH_TIMEOUT,
    PROVIDER_FETCH_TRANSPORT_RETRIES,
    PROVIDER_FETCH_UA,
    ModelPrice,
    ProviderPricingResult,
    fetch_json,
    validate,
)
from scripts.pricing.catalog_pages import catalog_get
from scripts.pricing.manifest import (
    apply_canary_results,
    models_requiring_canary,
    write_discovered_chat_manifest,
)
from scripts.pricing.model_ids import remember_upstream_id
from scripts.pricing.openai_catalog import openai_model_price, probe_openai_chat
from trusted_router.provider_contracts import DEEPSEEK_FLASH_1214

SLUG = "morph"
MODELS_URL = "https://api.morphllm.com/v1/models"
RATES_URL = "https://www.morphllm.com/api/models/json"
_FLASH_NATIVE = "morph-dsv41flash-1214"
MANIFEST_PATH = (
    Path(__file__).resolve().parents[3]
    / "src"
    / "trusted_router"
    / "data"
    / "provider_models"
    / "morph.json"
)
_NATIVE_TO_MODEL_ID = {
    "morph-qwen4-35b-a3b": "qwen/qwen4-35b-a3b",
    "morph-ergo": "amazon/ergo",
    "morph-glm52-744b": "z-ai/glm-5.2",
    "morph-qwen35-397b": "qwen/qwen3.5-397b-a17b",
    "morph-qwen36-27b": "qwen/qwen3.6-27b",
    "morph-minimax27-230b": "minimax/minimax-m2.7",
    "morph-minimax3-428b": "minimax/minimax-m3",
    "morph-dsv4flash": "deepseek/deepseek-v4-flash",
    "morph-dsv41flash-1017": "deepseek/deepseek-v4.1-flash-1017",
    _FLASH_NATIVE: DEEPSEEK_FLASH_1214,
    "morph-v3-fast": "morph/morph-v3-fast",
    "morph-v3-large": "morph/morph-v3-large",
}
EXPECTED_MODELS = list(_NATIVE_TO_MODEL_ID.values())
UPSTREAM_ID_MAP = {
    model_id: native_id for native_id, model_id in _NATIVE_TO_MODEL_ID.items()
}
_CONTEXT_LENGTHS = {
    "morph-qwen4-35b-a3b": 1_048_576,
    "morph-ergo": 1_048_576,
    "morph-glm52-744b": 1_048_576,
    "morph-qwen35-397b": 262_144,
    "morph-qwen36-27b": 131_072,
    "morph-minimax27-230b": 196_608,
    "morph-minimax3-428b": 262_144,
    "morph-dsv4flash": 1_048_576,
    "morph-dsv41flash-1017": 1_048_576,
    _FLASH_NATIVE: 1_048_576,
    "morph-v3-fast": 262_144,
    "morph-v3-large": 262_144,
}
_DISCOVERED_MANIFEST_ROWS: dict[str, dict[str, Any]] = {}


def _interactive_price(row: dict[str, Any]) -> ModelPrice:
    if row["id"] == _FLASH_NATIVE and row.get("hugging_face_id") != "deepseek-ai/DeepSeek-V4.1-Flash-1214":
        raise ValueError("morph: wrong checkpoint for Flash 1214")
    rates = {}
    for field, expected in (("input_modalities", {"prompt", "cached_prompt"}), ("output_modalities", {"completion"})):
        text, = [item for item in row[field] if item["type"] == "text"]
        for sku in text["pricing"]:
            kind = sku["type"]
            if kind == "cache_write" and sku.get("cost_usd") == "0":
                continue
            if kind not in expected or kind in rates or sku.get("unit") != "token":
                raise ValueError("morph: unrecognized token pricing")
            rates[kind] = sku["cost_usd"]
    price = openai_model_price({"pricing": {**rates, "input_cache_read": rates.get("cached_prompt")}})
    if price is None or not price.prompt_micro_per_m or not price.completion_micro_per_m:
        raise ValueError("morph: incomplete token pricing")
    cached = price.tiers[0].prompt_cached_micro_per_m
    if cached is None and ("cached_prompt" in rates or row["id"] == _FLASH_NATIVE):
        raise ValueError("morph: missing or invalid cache rate")
    if cached is not None and cached > price.prompt_micro_per_m:
        raise ValueError("morph: cache exceeds fresh input rate")
    return price


def _has_id(row: object) -> bool:
    return isinstance(row, dict) and isinstance(row.get("id"), str) and bool(row["id"].strip())


def _offered_models() -> set[str]:
    """Models on sale, or delisted by an earlier miss. Forgetting the delisted ones
    would let a feed that shrinks a little each hour delist everything."""
    if not MANIFEST_PATH.exists():
        return set()
    rows = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))["models"]
    return {row["id"] for row in rows
            if row.get("routable") is not False or row.get("routable_reason") == "delisted-upstream"}


def _live_prices(natives: set[str]) -> tuple[dict[str, ModelPrice], set[str]]:
    """Rates and not-ready models. A listed model with no rate gets neither, so
    the manifest writer counts it as missing and delists it on the second miss."""
    prices: dict[str, ModelPrice] = {}
    unavailable: set[str] = set()
    feed = fetch_json(RATES_URL, single_page=True)
    # Morph sends one complete list. Anything else, such as page markers, may
    # be part of it, and a missing model would be delisted.
    if not isinstance(feed, dict) or feed.keys() - {"object"} != {"data"}:
        raise ValueError("morph: JSON price feed is not one plain list")
    rows = feed["data"]
    if not isinstance(rows, list) or not rows:
        raise ValueError("morph: empty JSON price feed")
    if not all(_has_id(row) for row in rows):
        raise ValueError("morph: JSON price feed has a row without a model ID")
    for row in rows:
        native = row["id"]
        # The batch rows reuse the interactive IDs.
        if native not in natives or row.get("variant"):
            continue
        mid = _NATIVE_TO_MODEL_ID[native]
        if mid in prices:
            raise ValueError(f"morph: duplicate interactive price for {native}")
        prices[mid] = _interactive_price(row)
        if row.get("is_ready", native in {"morph-v3-fast", "morph-v3-large"}) is not True:
            unavailable.add(mid)
    # Morph still lists these, so half our offers without a rate is a broken
    # feed, not a retirement. Fail and keep published prices.
    offered = {_NATIVE_TO_MODEL_ID[native] for native in natives} & _offered_models()
    unpriced = offered - prices.keys()
    if len(unpriced) > 1 and len(unpriced) * 2 >= len(offered):
        raise ValueError(f"morph: JSON price feed lacks {len(unpriced)} of {len(offered)} offered models")
    return prices, unavailable


def fetch() -> ProviderPricingResult:
    global _DISCOVERED_MANIFEST_ROWS  # noqa: PLW0603

    api_key = os.environ.get("MORPH_API_KEY")
    if not api_key:
        raise RuntimeError("MORPH_API_KEY is required for model discovery")
    transport = httpx.HTTPTransport(retries=PROVIDER_FETCH_TRANSPORT_RETRIES)
    with httpx.Client(
        timeout=PROVIDER_FETCH_TIMEOUT,
        follow_redirects=False,
        transport=transport,
    ) as client:
        response = catalog_get(client,
            MODELS_URL,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Accept": "application/json",
                "User-Agent": PROVIDER_FETCH_UA,
            },
        )
        response.raise_for_status()
        payload = response.json()

    rows = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(rows, list) or not all(_has_id(row) for row in rows):
        raise ValueError("morph: model list has a row without a model ID")
    live_rows = {row["id"]: row for row in rows}
    discovered: dict[str, dict[str, Any]] = {}
    prices, unavailable = _live_prices(live_rows.keys() & _NATIVE_TO_MODEL_ID.keys())
    for native_id, model_id in _NATIVE_TO_MODEL_ID.items():
        if model_id not in prices:
            continue
        remember_upstream_id(UPSTREAM_ID_MAP, model_id, native_id)
        discovered[model_id] = {
            "id": model_id,
            "upstream_id": native_id,
            "display_name": native_id,
            "context_length": _CONTEXT_LENGTHS[native_id],
            "pricing_source": RATES_URL,
            "endpoints": ["chat/completions"],
        }
        if native_id == "morph-ergo":
            discovered[model_id].update(display_name="Amazon Ergo", max_output_tokens=131_072)
            parameters = live_rows[native_id].get("supported_parameters")
            if isinstance(parameters, list):
                discovered[model_id]["supported_parameters"] = [p for p in parameters if isinstance(p, str)]
        if native_id == "morph-qwen4-35b-a3b":
            discovered[model_id].update(display_name="Qwen4 35B A3B", max_output_tokens=131_072)
        if native_id == _FLASH_NATIVE:
            discovered[model_id]["display_name"] = "DeepSeek V4.1 Flash 1214"

    checked = models_requiring_canary(MANIFEST_PATH, discovered.keys() - unavailable)
    healthy = {model_id for model_id in checked if probe_openai_chat(
        base_url=MODELS_URL.removesuffix("/models"), api_key=api_key,
        model=UPSTREAM_ID_MAP[model_id], require_model_match=True, require_usage=True,
        require_message=True, max_tokens=64,
    )}
    apply_canary_results(discovered, checked_model_ids=checked, healthy_model_ids=healthy)
    for mid in unavailable:
        discovered[mid].update(routable=False, routable_reason="awaiting-canary")
    _DISCOVERED_MANIFEST_ROWS = discovered
    errors = validate(prices, EXPECTED_MODELS)
    if errors:
        raise RuntimeError("; ".join(errors))
    return ProviderPricingResult(
        slug=SLUG,
        prices=prices,
        source="api",
        price_holds={mid: discovered[mid]["routable_reason"] for mid in (checked - healthy) | unavailable},
        fetched_url=RATES_URL,
        notes=[f"{len(prices)} JSON rates; {len(unavailable)} not ready"],
    )


def write_provider_manifest(result: ProviderPricingResult) -> list[str]:
    return write_discovered_chat_manifest(
        result,
        manifest_path=MANIFEST_PATH,
        discovered_rows=_DISCOVERED_MANIFEST_ROWS,
        source_url=MODELS_URL,
    )
