"""xAI language-model discovery and pricing from its authenticated API."""

from __future__ import annotations

import json
import os
from typing import Any

import httpx

from scripts.pricing.base import ModelPrice, PriceTier, ProviderPricingResult, validate
from scripts.pricing.base import fetch_catalog_json as fetch_json
from scripts.pricing.manifest import (
    apply_canary_results,
    models_requiring_canary,
    write_discovered_chat_manifest,
)
from scripts.pricing.openai_catalog import positive_int, probe_openai_chat
from trusted_router import refreshed_data
from trusted_router.image_generation import XAI_IMAGE_PRICES, XAI_IMAGINE_2

SLUG = "grok"
BASE_URL = "https://api.x.ai/v1"
URL = f"{BASE_URL}/language-models"
IMAGE_URL = f"{BASE_URL}/image-generation-models"
MANIFEST_PATH = refreshed_data.PROVIDER_MODELS / "grok.json"
EXPECTED_MODELS = ["x-ai/grok-4.6", "x-ai/grok-4.5"]

# /language-models currently omits these fields for Grok 4.7.
# https://docs.x.ai/developers/grok-4-7
_DOCUMENTED_METADATA: dict[str, dict[str, Any]] = {
    "grok-4.7": {
        "context_length": 500_000,
        "features": ["function-calling", "tool-choice", "reasoning-effort"],
        "supported_parameters": [
            "temperature", "top_p", "seed", "response_format", "structured_outputs",
        ],
    },
}

_NATIVE_TO_MODEL_ID = {
    "grok-4.20-multi-agent-0309": "x-ai/grok-4.20-multi-agent",
    "grok-4.20-0309-reasoning": "x-ai/grok-4.20-reasoning",
    "grok-4.20-0309-non-reasoning": "x-ai/grok-4.20",
    "grok-4-1-fast-reasoning": "x-ai/grok-4-1-fast-reasoning",
    "grok-4-1-fast-non-reasoning": "x-ai/grok-4-1-fast",
}
UPSTREAM_ID_MAP: dict[str, str] = {
    model_id: native_id for native_id, model_id in _NATIVE_TO_MODEL_ID.items()
}
_DISCOVERED_MANIFEST_ROWS: dict[str, dict[str, Any]] = {}


def _model_id(native_id: str) -> str | None:
    value = native_id.strip().casefold()
    if not value.startswith("grok-"):
        return None
    return _NATIVE_TO_MODEL_ID.get(value) or f"x-ai/{value}"


def _microdollars_per_million(raw: object) -> int | None:
    value = positive_int(raw)
    return value * 100 if value is not None else None


def _price(row: dict[str, Any]) -> ModelPrice | None:
    prompt = _microdollars_per_million(row.get("prompt_text_token_price"))
    completion = _microdollars_per_million(row.get("completion_text_token_price"))
    if prompt is None or completion is None:
        return None
    cached = _microdollars_per_million(row.get("cached_prompt_text_token_price"))
    threshold = positive_int(row.get("long_context_threshold"))
    long_prompt = _microdollars_per_million(
        row.get("prompt_text_token_price_long_context")
    )
    long_completion = _microdollars_per_million(
        row.get("completion_text_token_price_long_context")
    )
    long_cached = _microdollars_per_million(
        row.get("cached_prompt_text_token_price_long_context")
    )
    long_context = (threshold, long_prompt, long_completion)
    complete = all(long_context) and (cached is None or long_cached is not None)
    if any((*long_context, long_cached)) and not complete:
        # Selling long prompts at the short price would charge half of what xAI
        # does. Failing keeps every xAI price as published.
        raise RuntimeError(f"xAI states only part of the long-context tariff of {row.get('id')}")
    if threshold is None or long_prompt is None or long_completion is None:
        return ModelPrice(
            prompt,
            completion,
            prompt_cached_micro_per_m=cached,
        )
    return ModelPrice(
        tiers=[
            # xAI's threshold is the first long-context token count; our
            # max_prompt_tokens bounds are inclusive.
            PriceTier(threshold - 1, prompt, completion, cached),
            PriceTier(None, long_prompt, long_completion, long_cached),
        ]
    )


def _qualified_image(api_key: str) -> dict[str, Any] | None:
    # Never promote a newly discovered image, alias, or held route just because its name matches.
    if not MANIFEST_PATH.exists():
        return None
    previous = next((r for r in json.loads(MANIFEST_PATH.read_text())["models"]
                     if r.get("id") == XAI_IMAGINE_2), None)
    if previous is None:
        return None
    row = dict(previous)
    # Reactivation after any hold requires another paid image canary and review.
    if row.get("routable") is False:
        return row
    row.update(routable=False, routable_reason="image-price-unverified")
    native = XAI_IMAGINE_2.split("/", 1)[1]
    if row.get("upstream_id") != native or row.get("model_type") != "image":
        return row
    try:
        data = fetch_json(IMAGE_URL, extra_headers={"Authorization": f"Bearer {api_key}"})
    except (httpx.HTTPError, OSError, RuntimeError, ValueError):
        return row
    sources = data.get("models") if isinstance(data, dict) else None
    if not isinstance(sources, list):
        return row
    matches = [s for s in sources if isinstance(s, dict) and s.get("id") == native]
    if len(matches) != 1 or matches[0].get("output_modalities") != ["image"]:
        return row
    rates = matches[0].get("pricing")
    if not isinstance(rates, list):
        return row
    seen = set()
    for rate in rates:
        if not isinstance(rate, dict):
            return row
        key = f"{rate.get('quality')}_{rate.get('resolution')}"
        if key not in XAI_IMAGE_PRICES:
            continue
        ticks = rate.get("price_per_image")
        if key in seen or type(ticks) is not int or ticks != XAI_IMAGE_PRICES[key] * 10_000:
            return row
        seen.add(key)
    if seen == XAI_IMAGE_PRICES.keys() and row.get("fixed_output_price_microdollars") == XAI_IMAGE_PRICES:
        row["routable"] = True
        row.pop("routable_reason", None)
    return row


def fetch() -> ProviderPricingResult:
    global _DISCOVERED_MANIFEST_ROWS  # noqa: PLW0603

    _DISCOVERED_MANIFEST_ROWS = {}
    api_key = os.environ.get("GROK_API_KEY") or os.environ.get("XAI_API_KEY")
    if not api_key:
        raise RuntimeError("GROK_API_KEY is required for model discovery")
    payload = fetch_json(
        URL,
        extra_headers={"Authorization": f"Bearer {api_key}"},
    )
    raw_rows = payload.get("models") if isinstance(payload, dict) else None
    rows = [row for row in raw_rows if isinstance(row, dict)] if isinstance(raw_rows, list) else []
    prices: dict[str, ModelPrice] = {}
    discovered: dict[str, dict[str, Any]] = {}
    for source in rows:
        native_id = source.get("id")
        if not isinstance(native_id, str):
            continue
        output_modalities = {
            str(value).casefold() for value in (source.get("output_modalities") or [])
        }
        if output_modalities and "text" not in output_modalities:
            continue
        model_id = _model_id(native_id)
        price = _price(source)
        if model_id is None or price is None:
            continue
        UPSTREAM_ID_MAP[model_id] = native_id
        prices[model_id] = price
        row: dict[str, Any] = {
            **_DOCUMENTED_METADATA.get(native_id, {}),
            "id": model_id,
            "upstream_id": native_id,
            "display_name": native_id,
            "endpoints": ["chat/completions"],
            "input_modalities": [
                str(value) for value in (source.get("input_modalities") or ["text"])
            ],
            "output_modalities": [
                str(value) for value in (source.get("output_modalities") or ["text"])
            ],
        }
        context_length = positive_int(source.get("context_length"))
        if context_length is not None:
            row["context_length"] = context_length
        for field in ("features", "supported_parameters", "supported_sampling_parameters"):
            values = source.get(field)
            if isinstance(values, list) and all(isinstance(value, str) for value in values):
                row[field] = values
        created = positive_int(source.get("created"))
        if created is not None:
            row["created"] = created
        discovered[model_id] = row

    errors = validate(prices, EXPECTED_MODELS)
    if errors:
        raise RuntimeError("; ".join(errors))
    checked = models_requiring_canary(MANIFEST_PATH, discovered)
    healthy = {
        model_id
        for model_id in checked
        if probe_openai_chat(
            base_url=BASE_URL,
            api_key=api_key,
            model=UPSTREAM_ID_MAP[model_id],
        )
    }
    apply_canary_results(
        discovered,
        checked_model_ids=checked,
        healthy_model_ids=healthy,
    )
    if image := _qualified_image(api_key):
        discovered[XAI_IMAGINE_2] = image
    _DISCOVERED_MANIFEST_ROWS = discovered
    return ProviderPricingResult(
        slug=SLUG,
        prices=prices,
        source="api",
        fetched_url=URL,
        notes=[
            f"discovered {len(discovered)} priced language models",
            f"canaried {len(checked)} new/held routes ({len(healthy)} healthy)",
        ],
    )


def write_provider_manifest(result: ProviderPricingResult) -> list[str]:
    return write_discovered_chat_manifest(
        result,
        manifest_path=MANIFEST_PATH,
        discovered_rows=_DISCOVERED_MANIFEST_ROWS,
        source_url=URL,
        qualified_fixed_image_prices={XAI_IMAGINE_2: XAI_IMAGE_PRICES},
    )
