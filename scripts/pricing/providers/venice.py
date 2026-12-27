"""Venice authenticated text catalog with provider-native pricing."""

from __future__ import annotations

import json
import os
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from scripts.pricing.base import (
    ModelPrice,
    ProviderPricingResult,
    emit_workflow_warning,
    safe_exception_summary,
    validate,
)
from scripts.pricing.base import fetch_catalog_json as fetch_json
from scripts.pricing.manifest import write_discovered_chat_manifest
from scripts.pricing.model_ids import canonicalize_unqualified_model_id
from scripts.pricing.openai_catalog import positive_int
from trusted_router import refreshed_data
from trusted_router.closed_weight_routes import closed_weight_route_disallowed
from trusted_router.provider_lifecycle import provider_model_retired
from trusted_router.venice_videos import MANIFEST_KEY, UNLISTED_ROUNDS, VIDEO_UPSTREAM_IDS

SLUG = "venice"
BASE_URL = "https://api.venice.ai/api/v1"
URL = f"{BASE_URL}/models?type=text"
VIDEO_URL = f"{BASE_URL}/models?type=video"  # Public: no key.
MANIFEST_PATH = refreshed_data.PROVIDER_MODELS / "venice.json"
EXPECTED_MODELS = ["z-ai/glm-5.2"]

UPSTREAM_ID_MAP = {
    "olafangensan/glm-4.7-flash-heretic": "olafangensan-glm-4.7-flash-heretic",
    "dphnai/24b-3.2-rp-k2-final": "venice-uncensored-role-play",
    "obliteratus/kimi-k3.1-pro-obliterated": "obliteratus-kimi-k3-1-pro",
    "qwen/qwen4-35b-a3b": "qwen-4-35b-a3b",
    "minimax/minimax-m3.1-flash": "minimax-m3-1-flash",
    "z-ai/glm-5.2": "zai-org-glm-5-2",
    "z-ai/glm-5.1": "zai-org-glm-5-1",
    "z-ai/glm-5": "zai-org-glm-5",
    "z-ai/glm-5-turbo": "z-ai-glm-5-turbo",
    "z-ai/glm-5v-turbo": "z-ai-glm-5v-turbo",
    "z-ai/glm-4.7-flash": "zai-org-glm-4.7-flash",
    "z-ai/glm-4.7": "zai-org-glm-4.7",
    "z-ai/glm-4.6": "zai-org-glm-4.6",
    "qwen/qwen3.6-27b": "qwen3-6-27b",
    "qwen/qwen3.5-9b": "qwen3-5-9b",
    "qwen/qwen3.5-397b-a17b": "qwen3-5-397b-a17b",
    "qwen/qwen3-235b-a22b-thinking-2507": "qwen3-235b-a22b-thinking-2507",
    "qwen/qwen3-235b-a22b-instruct-2507": "qwen3-235b-a22b-instruct-2507",
    "qwen/qwen3-next-80b": "qwen3-next-80b",
    "qwen/qwen3-vl-235b-a22b": "qwen3-vl-235b-a22b",
    "qwen/qwen3-coder-480b-a35b-instruct-turbo": (
        "qwen3-coder-480b-a35b-instruct-turbo"
    ),
    "nvidia/nemotron-3.5-lightning": "nvidia-nemotron-3-5-lightning-30b-a3b",
}
_NATIVE_TO_MODEL_ID = {native: model_id for model_id, native in UPSTREAM_ID_MAP.items()}
_DISCOVERED_MANIFEST_ROWS: dict[str, dict[str, Any]] = {}


def _model_id(native_id: str) -> str | None:
    return _NATIVE_TO_MODEL_ID.get(native_id) or canonicalize_unqualified_model_id(
        native_id
    )


def _usd_per_million(value: object) -> int | None:
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not parsed.is_finite() or parsed <= 0:
        return None
    return int((parsed * Decimal(1_000_000)).to_integral_value(ROUND_HALF_UP))


def fetch() -> ProviderPricingResult:
    global _DISCOVERED_MANIFEST_ROWS  # noqa: PLW0603

    _DISCOVERED_MANIFEST_ROWS = {}
    api_key = os.environ.get("VENICE_API_KEY")
    if not api_key:
        raise RuntimeError("VENICE_API_KEY is required for model discovery")
    payload = fetch_json(
        URL,
        extra_headers={"Authorization": f"Bearer {api_key}"},
    )
    raw_rows = payload.get("data") if isinstance(payload, dict) else None
    rows = [row for row in raw_rows if isinstance(row, dict)] if isinstance(raw_rows, list) else []
    prices: dict[str, ModelPrice] = {}
    discovered: dict[str, dict[str, Any]] = {}
    for source in rows:
        native_id = source.get("id")
        spec = source.get("model_spec")
        if not isinstance(native_id, str) or not isinstance(spec, dict):
            continue
        if spec.get("offline") is True:
            continue
        model_id = _model_id(native_id)
        pricing = spec.get("pricing")
        if (
            model_id is None
            or provider_model_retired(SLUG, model_id, native_id)
            or not isinstance(pricing, dict)
        ):
            continue
        input_rate = pricing.get("input")
        output_rate = pricing.get("output")
        cache_rate = pricing.get("cache_input")
        prompt = _usd_per_million(
            input_rate.get("usd") if isinstance(input_rate, dict) else None
        )
        completion = _usd_per_million(
            output_rate.get("usd") if isinstance(output_rate, dict) else None
        )
        cached = _usd_per_million(
            cache_rate.get("usd") if isinstance(cache_rate, dict) else None
        )
        if prompt is None or completion is None:
            continue
        prices[model_id] = ModelPrice(
            prompt,
            completion,
            prompt_cached_micro_per_m=cached,
        )
        UPSTREAM_ID_MAP[model_id] = native_id
        capabilities = spec.get("capabilities")
        capability_map = capabilities if isinstance(capabilities, dict) else {}
        features = [
            feature
            for field, feature in (
                ("supportsFunctionCalling", "function-calling"),
                ("supportsReasoning", "reasoning"),
                ("supportsResponseSchema", "structured-outputs"),
            )
            if capability_map.get(field) is True
        ]
        discovered_row: dict[str, Any] = {
            "id": model_id,
            "upstream_id": native_id,
            "display_name": str(spec.get("name") or native_id),
            "endpoints": ["chat/completions"],
            "input_modalities": (
                ["text", "image"]
                if capability_map.get("supportsVision") is True
                else ["text"]
            ),
            "output_modalities": ["text"],
        }
        if features:
            discovered_row["features"] = features
        context_length = positive_int(
            spec.get("availableContextTokens") or source.get("context_length")
        )
        if context_length is not None:
            discovered_row["context_length"] = context_length
        max_output = positive_int(spec.get("maxCompletionTokens"))
        if max_output is not None:
            discovered_row["max_output_tokens"] = max_output
        discovered[model_id] = discovered_row
        if native_id == "qwen-4-35b-a3b":
            # Existing Venice clients use the hyphenated public spelling.
            legacy = "qwen/qwen-4-35b-a3b"
            discovered[legacy] = {**discovered_row, "id": legacy}
            prices[legacy] = prices[model_id]
            UPSTREAM_ID_MAP[legacy] = native_id

    errors = validate(prices, EXPECTED_MODELS)
    if errors:
        raise RuntimeError("; ".join(errors))
    _DISCOVERED_MANIFEST_ROWS = discovered
    return ProviderPricingResult(
        slug=SLUG,
        prices=prices,
        source="api",
        fetched_url=URL,
        notes=[f"discovered {len(discovered)} online, priced text models"],
    )


def _listed_videos() -> set[str]:
    rows = fetch_json(VIDEO_URL)["data"]
    return {row["id"] for row in rows if row["model_spec"].get("offline") is not True}


def _count_unlisted_videos() -> list[str]:
    """Count the rounds in a row that a video we sell is not on Venice's list."""
    sold = {
        upstream_id for model_id, upstream_id in VIDEO_UPSTREAM_IDS.items()
        if not closed_weight_route_disallowed(SLUG, model_id)
        and not provider_model_retired(SLUG, model_id, upstream_id)
    }
    try:
        missing = sold - _listed_videos()
        if missing == sold:
            raise ValueError("the list has none of the videos we sell")
    except Exception as exc:  # noqa: BLE001 - says nothing about any video, nor about the text prices
        emit_workflow_warning(f"venice: video list not read, nothing changed ({safe_exception_summary(exc)})")
        return []
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    before = manifest.get(MANIFEST_KEY, {})
    rounds = {video: min(before.get(video, 0) + 1, UNLISTED_ROUNDS) for video in sorted(missing)}
    for video, count in rounds.items():
        emit_workflow_warning(f"venice: {video} is not on the video list, round {count} of {UNLISTED_ROUNDS}"
                              + (": off sale" if count == UNLISTED_ROUNDS else ""))
    if rounds == before:
        return []
    manifest[MANIFEST_KEY] = rounds
    MANIFEST_PATH.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return [f"venice videos not listed: {', '.join(rounds) or 'none'}"]


def write_provider_manifest(result: ProviderPricingResult) -> list[str]:
    changes = write_discovered_chat_manifest(
        result,
        manifest_path=MANIFEST_PATH,
        discovered_rows=_DISCOVERED_MANIFEST_ROWS,
        source_url=URL,
    )
    return changes + _count_unlisted_videos()
