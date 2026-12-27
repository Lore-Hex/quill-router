"""River AI authenticated inventory joined to its public inference price API."""

from __future__ import annotations

import math
from decimal import Decimal, InvalidOperation
from typing import Any

from scripts.pricing.base import ModelPrice, ProviderPricingResult, fetch_json
from scripts.pricing.providers._direct_openai import DirectOpenAIProviderSpec
from scripts.pricing.providers._metered_chat import stream_check
from scripts.pricing.providers._reviewed_catalog import ReviewedCatalog
from trusted_router import refreshed_data
from trusted_router.provider_contracts import RIVER_MODELS

SLUG = "river"
MANIFEST_STALE_FALLBACK = True
BASE_URL = "https://api.river.ai/v1"
URL = BASE_URL + "/models"
PRICING_URL = "https://console.river.ai/api/public/pricing"
MANIFEST_PATH = refreshed_data.PROVIDER_MODELS / "river.json"
MODELS = dict(RIVER_MODELS)

_CANARY_PROMPT = "Reply with only PONG."
_INFERENCE_FIELDS = frozenset({"model", "input", "cached_input", "output"})
_UNIT_KEYS = frozenset({"unit", "units", "currency", "price_unit", "scale"})

# Per-model limits and modalities from River AI inference-models and models docs.
# GLM-5.3 is text-only (images return 400); the other ten accept text and images
# (for GLM-5.4 the docs do not say; its API named the colour of test pictures on
# 2026-12-27).
_MODEL_SPECS: dict[str, dict[str, Any]] = {
    "GLM-5.3": {
        "display_name": "GLM-5.3",
        "context_length": 1_048_576,
        "max_output_tokens": 131_072,
        "input_modalities": ["text"],
        "has_effort": True,
    },
    "zai-org/GLM-5.3-Flash": {
        "display_name": "GLM-5.3-Flash",
        "context_length": 1_048_576,
        "max_output_tokens": 131_072,
        "input_modalities": ["text", "image"],
        "has_effort": True,
    },
    "zai-org/GLM-5.4": {
        "display_name": "GLM-5.4",
        "context_length": 262_144,
        "max_output_tokens": 131_072,
        "input_modalities": ["text", "image"],
        "has_effort": True,
    },
    "Qwen/Qwen3.8-27B-FP8": {
        "display_name": "Qwen3.8-27B-FP8",
        "context_length": 262_144,
        "max_output_tokens": 262_143,
        "input_modalities": ["text", "image"],
        "has_effort": True,
    },
    "Qwen/Qwen4-35B-A3B-FP8": {
        "display_name": "Qwen4-35B-A3B-FP8",
        "context_length": 262_144,
        "max_output_tokens": None,
        "input_modalities": ["text", "image"],
        "has_effort": False,
    },
    "deepseek-ai/DeepSeek-V4.1-Flash": {
        "display_name": "DeepSeek-V4.1-Flash",
        "context_length": 1_048_576,
        "max_output_tokens": 393_216,
        "input_modalities": ["text", "image"],
        "has_effort": True,
    },
    "deepseek-ai/DeepSeek-V4.1-Flash-1017": {
        "display_name": "DeepSeek-V4.1-Flash-1017",
        "context_length": 1_048_576,
        "max_output_tokens": 393_216,
        "input_modalities": ["text", "image"],
        "has_effort": True,
    },
    "deepseek-ai/DeepSeek-V4.1-Flash-1214": {
        "display_name": "DeepSeek-V4.1-Flash-1214",
        "context_length": 1_048_576,
        "max_output_tokens": 393_216,
        "input_modalities": ["text", "image"],
        "has_effort": True,
    },
    "moonshotai/Kimi-K3": {
        "display_name": "Kimi-K3",
        "context_length": 1_048_576,
        "max_output_tokens": 1_048_575,
        "input_modalities": ["text", "image"],
        "has_effort": True,
    },
    "moonshotai/Kimi-K3.1-Pro": {
        "display_name": "Kimi-K3.1-Pro",
        "context_length": 1_048_576,
        "max_output_tokens": 1_048_575,
        "input_modalities": ["text", "image"],
        "has_effort": True,
    },
    "nvidia/NVIDIA-Nemotron-3.5-Super-VL-120B-A12B-NVFP4": {
        "display_name": "NVIDIA-Nemotron-3.5-Super-VL-120B-A12B-NVFP4",
        "context_length": 1_048_576,
        "max_output_tokens": 1_048_575,
        "input_modalities": ["text", "image"],
        "has_effort": True,
    },
}

_BASE_PARAMETERS = [
    "tools",
    "tool_choice",
    "max_tokens",
    "max_completion_tokens",
    "temperature",
    "top_p",
    "reasoning",
    "include_reasoning",
    "structured_outputs",
    "response_format",
]
_EFFORT_PARAMETERS = [
    "tools",
    "tool_choice",
    "max_tokens",
    "max_completion_tokens",
    "temperature",
    "top_p",
    "reasoning",
    "reasoning_effort",
    "include_reasoning",
    "structured_outputs",
    "response_format",
]


def _json_usd_per_million(value: object) -> int:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError("river: expected a finite numeric USD per million token rate")
    try:
        rate = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("river: malformed numeric token rate") from exc
    if not rate.is_finite() or rate <= 0 or rate >= Decimal("100000"):
        raise ValueError("river: token rate out of valid USD/M bounds")
    scaled = rate * Decimal(1_000_000)
    if scaled != scaled.to_integral_value():
        raise ValueError("river: unsupported sub-microdollar precision")
    return int(scaled)


def parse_prices(payload: object) -> tuple[dict[str, ModelPrice], set[str]]:
    """Parse only the public ``inference`` list; fail closed on schema or rate drift."""
    if not isinstance(payload, dict):
        raise ValueError("river: expected pricing object")
    if _UNIT_KEYS & payload.keys():
        raise ValueError("river: unexpected pricing unit metadata; review required")
    entries = payload.get("inference")
    if not isinstance(entries, list) or not entries:
        raise ValueError("river: missing inference price list")
    prices: dict[str, ModelPrice] = {}
    priced_unknown: set[str] = set()
    seen_natives: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != _INFERENCE_FIELDS:
            raise ValueError("river: unexpected inference pricing schema or unit")
        native = entry["model"]
        if not isinstance(native, str) or not native or native in seen_natives:
            raise ValueError("river: missing or duplicate inference model ID")
        seen_natives.add(native)
        prompt = _json_usd_per_million(entry["input"])
        cached = _json_usd_per_million(entry["cached_input"])
        output = _json_usd_per_million(entry["output"])
        if cached > prompt:
            raise ValueError(f"river: cached rate exceeds input rate for {native}")
        model_id = MODELS.get(native)
        if model_id is None:
            priced_unknown.add(native)
            continue
        prices[model_id] = ModelPrice(prompt, output, prompt_cached_micro_per_m=cached)
    return prices, priced_unknown


class RiverCatalog(ReviewedCatalog):
    def __init__(self, spec: DirectOpenAIProviderSpec, *, manifest_path: Any) -> None:
        super().__init__(spec, manifest_path=manifest_path)
        self._priced_unknown: set[str] = set()
        self._pending_holds: dict[str, str] = {}
        self._reviewed_ids: set[str] = set()

    def _operator_holds(self, prices: dict[str, ModelPrice]) -> dict[str, str]:
        return {**self._pending_holds, **super()._operator_holds(prices)}

    def _joined_prices(self) -> dict[str, ModelPrice]:
        prices, self._priced_unknown = parse_prices(fetch_json(PRICING_URL))
        missing = sorted(self._reviewed_ids - prices.keys())
        if missing:
            raise ValueError(f"river: missing inference price for {', '.join(missing)}")
        return prices

    def _price_rows(
        self, api_key: str, catalog_url: str, rows: list[dict[str, Any]],
    ) -> ProviderPricingResult:
        self._priced_unknown = set()
        self._pending_holds = {}
        result = super()._price_rows(api_key, catalog_url, rows)
        for mid, row in self.discovered_rows.items():
            if mid not in MODELS.values():
                reason = (
                    "awaiting-gateway-support"
                    if row.get("upstream_id") in self._priced_unknown
                    else "awaiting-price"
                )
                row["routable"] = False
                row["routable_reason"] = reason
                self._pending_holds[mid] = reason
        return result

    def _price_reviewed_rows(
        self, api_key: str, catalog_url: str, rows: list[dict[str, Any]],
    ) -> ProviderPricingResult:
        normalized: list[dict[str, Any]] = []
        self._reviewed_ids = set()
        for item in rows:
            native = item["id"]
            spec = _MODEL_SPECS[native]
            self._reviewed_ids.add(MODELS[native])
            row: dict[str, Any] = {
                "id": native,
                "name": spec["display_name"],
                "context_length": spec["context_length"],
                "input_modalities": list(spec["input_modalities"]),
                "output_modalities": ["text"],
            }
            if spec["max_output_tokens"] is not None:
                row["max_output_tokens"] = spec["max_output_tokens"]
            normalized.append(row)
        result = super()._price_reviewed_rows(api_key, catalog_url, normalized)
        for native, model_id in MODELS.items():
            row_out = self.discovered_rows.get(model_id)
            if row_out is None:
                continue
            spec = _MODEL_SPECS[native]
            row_out["supported_parameters"] = list(
                _EFFORT_PARAMETERS if spec["has_effort"] else _BASE_PARAMETERS
            )
            row_out["supported_features"] = (
                ["function-calling", "reasoning", "reasoning-effort", "structured-outputs", "response-format"]
                if spec["has_effort"]
                else ["function-calling", "reasoning", "structured-outputs", "response-format"]
            )
            row_out["supports_reasoning"] = True
        return result


CATALOG = RiverCatalog(
    DirectOpenAIProviderSpec(
        slug=SLUG,
        base_url=BASE_URL,
        api_key_env="RIVER_API_KEY",
        explicit_model_map=MODELS,
        namespace_unqualified=SLUG,
        pricing_source_url=PRICING_URL,
        canary_max_tokens=512,
        canary_expected_content="PONG",
        canary_prompt=_CANARY_PROMPT,
        canary_require_usage=True,
        canary_require_message=True,
        canary_require_model_match=True,
        canary_batch_limit=8,
        stream_check=lambda url, token, mid, limit: stream_check(
            url, token, mid, limit, prompt=_CANARY_PROMPT,
        ),
    ),
    manifest_path=MANIFEST_PATH,
)
UPSTREAM_ID_MAP = CATALOG.upstream_id_map
fetch = CATALOG.fetch
write_provider_manifest = CATALOG.write_provider_manifest
