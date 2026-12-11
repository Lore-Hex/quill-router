"""Makora provider-native model and pricing refresh.

Makora's authenticated OpenAI-compatible `/v1/models` feed exposes model IDs,
capabilities, context windows, and the account's billable per-token prices.
Using that single structured source means newly launched priced chat models can
be published without adding a homepage label to a parser first.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from scripts.pricing.base import (
    ModelPrice,
    ProviderPricingResult,
    validate,
)
from scripts.pricing.base import (
    fetch_catalog_json as fetch_json,
)
from scripts.pricing.manifest import write_discovered_chat_manifest
from scripts.pricing.model_ids import canonicalize_native_model_id
from scripts.pricing.openai_catalog import dollars_per_token_to_micro_per_m
from trusted_router.provider_contracts import (
    MAKORA_MUSE_SPARK_OPEN_816B_HOLD_REASON,
    MAKORA_MUSE_SPARK_OPEN_816B_MODEL_ID,
    MAKORA_NON_CHAT_MODEL_IDS,
)

SLUG = "makora"
URL = "https://www.makora.com/"
MODELS_URL = "https://inference.makora.com/v1/models"
MANIFEST_PATH = (
    Path(__file__).resolve().parents[3]
    / "src"
    / "trusted_router"
    / "data"
    / "provider_models"
    / "makora.json"
)

EXPECTED_MODELS = [
    "deepseek/deepseek-v4-flash",
    "z-ai/glm-5.2",
    "z-ai/glm-5.2-nvfp4",
    "moonshotai/kimi-k2.7-code",
    "moonshotai/kimi-k3",
    "meta-llama/llama-3.3-70b-instruct",
    "qwen/qwen3.6-27b",
    "qwen/qwen3.6-35b-a3b",
]

# Makora ended serverless DeepSeek V4 Pro service on 2026-08-04. Keep the
# route disabled even if its catalog briefly serves a stale row after EOL.
RETIRED_MODELS = frozenset({"deepseek/deepseek-v4-pro"})
_DISCOVERED_MANIFEST_ROWS: dict[str, dict[str, Any]] = {}


def _positive_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        parsed = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _existing_native_ids() -> tuple[dict[str, str], set[str]]:
    if not MANIFEST_PATH.exists():
        return {}, set()
    try:
        raw = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}, set()
    rows = raw.get("models") if isinstance(raw, dict) else None
    if not isinstance(rows, list):
        return {}, set()
    native_to_canonical: dict[str, str] = {}
    canonical_ids: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        model_id = row.get("id")
        native_id = row.get("upstream_id")
        if not isinstance(model_id, str):
            continue
        canonical_ids.add(model_id)
        if isinstance(native_id, str):
            native_to_canonical[native_id] = model_id
            native_to_canonical[native_id.casefold()] = model_id
    return native_to_canonical, canonical_ids


def _string_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str) and item]


def _live_catalog() -> tuple[dict[str, dict[str, Any]], dict[str, ModelPrice]]:
    api_key = os.environ.get("MAKORA_API_KEY") or os.environ.get("MAKORA_OPTIMIZE_TOKEN")
    if not api_key:
        raise RuntimeError("makora: MAKORA_API_KEY is required")
    payload = fetch_json(
        MODELS_URL,
        extra_headers={"Authorization": f"Bearer {api_key}"},
    )
    source_rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(source_rows, list):
        raise RuntimeError("makora: /v1/models response has no data list")

    existing_ids, _known = _existing_native_ids()
    discovered: dict[str, dict[str, Any]] = {}
    prices: dict[str, ModelPrice] = {}
    for source in source_rows:
        if not isinstance(source, dict):
            continue
        native_id = source.get("id")
        if not isinstance(native_id, str) or not native_id:
            continue
        model_id = (
            existing_ids.get(native_id)
            or existing_ids.get(native_id.casefold())
            or canonicalize_native_model_id(native_id)
        )
        if model_id is None or model_id in RETIRED_MODELS:
            continue
        row: dict[str, Any] = {
            "id": model_id,
            "upstream_id": native_id,
            "display_name": str(source.get("name") or native_id),
            "title": str(source.get("name") or native_id),
            "model_type": "chat",
            "input_modalities": _string_list(source.get("input_modalities")) or ["text"],
            "output_modalities": _string_list(source.get("output_modalities")) or ["text"],
            "endpoints": ["chat/completions"],
            "status": 1,
        }
        # A generic /models entry is not evidence of a chat-compatible API.
        if (model_id.casefold() in MAKORA_NON_CHAT_MODEL_IDS
                or native_id.casefold() in MAKORA_NON_CHAT_MODEL_IDS):
            row.update({
                "model_type": "discovery",
                "output_modalities": [],
                "endpoints": [],
                "routable": False,
                "routable_reason": "unsupported-chat-endpoint",
            })
        context_length = _positive_int(source.get("max_model_len") or source.get("context_length"))
        if context_length is not None:
            row["context_length"] = context_length
        max_output_tokens = _positive_int(source.get("max_output_length"))
        if max_output_tokens is not None:
            row["max_output_tokens"] = max_output_tokens
        features = _string_list(source.get("supported_features"))
        if features:
            row["features"] = features
        supported_parameters = _string_list(source.get("supported_sampling_parameters"))
        if supported_parameters:
            row["supported_parameters"] = supported_parameters
        discovered[model_id] = row

        pricing = source.get("pricing")
        if not isinstance(pricing, dict):
            continue
        prompt = dollars_per_token_to_micro_per_m(pricing.get("prompt"))
        completion = dollars_per_token_to_micro_per_m(pricing.get("completion"))
        if prompt is None or completion is None:
            continue
        cached = dollars_per_token_to_micro_per_m(pricing.get("input_cache_read"))
        prices[model_id] = ModelPrice(
            prompt_micro_per_m=prompt,
            completion_micro_per_m=completion,
            prompt_cached_micro_per_m=cached,
        )
    if not discovered:
        raise RuntimeError("makora: /v1/models returned no supported model ids")
    return discovered, prices


def fetch() -> ProviderPricingResult:
    global _DISCOVERED_MANIFEST_ROWS  # noqa: PLW0603

    discovered, prices = _live_catalog()
    errors = validate(prices, EXPECTED_MODELS)
    if errors:
        raise RuntimeError("; ".join(errors))
    _DISCOVERED_MANIFEST_ROWS = discovered
    return ProviderPricingResult(
        slug=SLUG,
        prices=prices,
        source="api",
        fetched_url=MODELS_URL,
        notes=[f"discovered {len(discovered)} live models with {len(prices)} prices"],
    )


def write_provider_manifest(result: ProviderPricingResult) -> list[str]:
    """Use the shared writer so discovery cannot clear account-access holds."""
    return write_discovered_chat_manifest(
        result,
        manifest_path=MANIFEST_PATH,
        discovered_rows=_DISCOVERED_MANIFEST_ROWS,
        source_url=MODELS_URL,
        pricing_source_url=MODELS_URL,
        operator_hold_reasons={
            "deepseek/deepseek-v4-flash": "provider-billing-unavailable",
            "google/gemma-4-26b-a4b-it": "provider-billing-unavailable",
            # Listed but answers 404 "Model not available."; see
            # provider_contracts.OPERATOR_HELD_PROVIDER_MODELS.
            MAKORA_MUSE_SPARK_OPEN_816B_MODEL_ID: MAKORA_MUSE_SPARK_OPEN_816B_HOLD_REASON,
        },
    )
