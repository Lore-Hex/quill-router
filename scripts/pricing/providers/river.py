"""River AI authenticated inventory joined to its public inference price API."""

from __future__ import annotations

import json
import math
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from scripts.pricing.base import (
    PROVIDER_FETCH_TIMEOUT,
    ModelPrice,
    ProviderPricingResult,
    fetch_json,
)
from scripts.pricing.openai_catalog import ProviderCanaryRateLimited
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
BASE_NATIVE = "river/River-1-Base"
BASE_ID = MODELS[BASE_NATIVE]
# Operator-set basis, not a quote from River. Twice the highest published
# River input, output and cache rates as of 2027-01-01, before normal markup.
BASE_ESTIMATE = ModelPrice(4_000_000, 20_000_000, prompt_cached_micro_per_m=1_200_000)
BASE_ESTIMATE_SOURCE = "https://github.com/Lore-Hex/quill-router/blob/main/docs/providers/river.md#river-1-base"

_CANARY_PROMPT = "Reply with only PONG."
_INFERENCE_FIELDS = frozenset({"model", "input", "cached_input", "output"})
_UNIT_KEYS = frozenset({"unit", "units", "currency", "price_unit", "scale"})

# Per-model limits and modalities from River AI inference-models and models docs.
# GLM-5.3 is text-only (images return 400); the other ten accept text and images
# (for GLM-5.4 the docs do not say; its API named the colour of test pictures on
# 2026-12-27).
_MODEL_SPECS: dict[str, dict[str, Any]] = {
    BASE_NATIVE: {
        "display_name": "River-1-Base",
        "context_length": 1_048_576,
        "max_output_tokens": 131_072,
        "input_modalities": ["text"],
        "has_effort": False,
    },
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


def _metered_base(usage: Any) -> bool:
    if not isinstance(usage, dict) or usage.get("usage_estimated"):
        return False
    prompt, output, total = (usage.get(k) for k in ("prompt_tokens", "completion_tokens", "total_tokens"))
    details = usage.get("prompt_tokens_details", {})
    cached = details.get("cached_tokens", 0) if isinstance(details, dict) else None
    return (
        all(type(v) is int for v in (prompt, output, total, cached))
        and prompt > 0 and 0 < output <= 8 and total == prompt + output and 0 <= cached <= prompt
    )


def _base_response(response: httpx.Response, *, stream: bool) -> bool:
    if response.status_code == 429:
        raise ProviderCanaryRateLimited()
    if response.status_code != 200:
        return False
    lines = response.text.splitlines() if stream else [response.text]
    identifier = None
    finished = visible = metered = False
    for line in lines:
        if stream:
            if not line or line.startswith(":"):
                continue
            if not line.startswith("data:"):
                return False
            line = line[5:].strip()
            if line == "[DONE]":
                return finished and visible and metered
        event = json.loads(line)
        if (not isinstance(event, dict) or event.get("model") != BASE_NATIVE
                or event.get("object") != "text_completion" or event.get("error")
                or event.get("usage_estimated") or not isinstance(event.get("id"), str)
                or not event["id"] or (identifier is not None and identifier != event["id"])):
            return False
        identifier = event["id"]
        choices = event.get("choices")
        if finished:
            if metered or choices != [] or not _metered_base(event.get("usage")):
                return False
            metered = True
            continue
        if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
            return False
        choice = choices[0]
        text, reason = choice.get("text"), choice.get("finish_reason")
        if (type(choice.get("index")) is not int or choice["index"] != 0 or not isinstance(text, str)
                or reason not in (None, "stop", "length") or choice.get("delta") is not None):
            return False
        visible |= bool(text.strip())
        finished = reason is not None
        if not stream:
            return finished and visible and _metered_base(event.get("usage"))
        if event.get("usage") is not None:
            return False
    return False


def _probe_base(api_key: str) -> bool:
    # A pretrained model continues a prefix. It cannot be tested by asking
    # for a chat reply of PONG. Check exact identity, visible text and usage.
    for stream in (False, True):
        try:
            response = httpx.post(
                BASE_URL + "/completions", headers={"Authorization": f"Bearer {api_key}"},
                json={"model": BASE_NATIVE, "prompt": "def square(x):\n    return", "temperature": 0,
                      "max_tokens": 8, "stream": stream,
                      **({"stream_options": {"include_usage": True}} if stream else {})},
                timeout=PROVIDER_FETCH_TIMEOUT, follow_redirects=False,
            )
            if not _base_response(response, stream=stream):
                return False
        except (httpx.HTTPError, TypeError, ValueError):
            return False
    return True


class RiverCatalog(ReviewedCatalog):
    def __init__(self, spec: DirectOpenAIProviderSpec, *, manifest_path: Any) -> None:
        super().__init__(spec, manifest_path=manifest_path)
        self._priced_unknown: set[str] = set()
        self._pending_holds: dict[str, str] = {}
        self._reviewed_ids: set[str] = set()
        self._estimated = False

    def _probe_model(self, model_id: str, api_key: str) -> bool:
        if model_id == BASE_ID:
            return _probe_base(api_key)
        return super()._probe_model(model_id, api_key)

    def _operator_holds(self, prices: dict[str, ModelPrice]) -> dict[str, str]:
        return {**self._pending_holds, **super()._operator_holds(prices)}

    def _joined_prices(self) -> dict[str, ModelPrice]:
        prices, self._priced_unknown = parse_prices(fetch_json(PRICING_URL))
        self._estimated = BASE_ID in self._reviewed_ids and BASE_ID not in prices
        if self._estimated:
            # Do not fall back to the launch estimate after an official price
            # has been published and subsequently disappears.
            if self.manifest_path.exists():
                previous = json.loads(self.manifest_path.read_text())["models"]
                if any(row.get("id") == BASE_ID and row.get("input_token_price_per_m") is not None
                       and row.get("pricing_source") != BASE_ESTIMATE_SOURCE for row in previous):
                    raise ValueError("river: missing previously published River-1-Base price")
            prices[BASE_ID] = BASE_ESTIMATE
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
            if native == BASE_NATIVE:
                note = " Pricing uses a provisional TrustedRouter estimate, not a published River rate." if self._estimated else ""
                row_out.update(
                    endpoints=["chat/completions"], supports_reasoning=False, supported_features=[],
                    supported_parameters=["max_tokens", "max_completion_tokens", "temperature", "top_p",
                                          "top_k", "stop", "presence_penalty"],
                    pricing_source=BASE_ESTIMATE_SOURCE if self._estimated else PRICING_URL,
                    documentation={
                        "description": "Pretrained base model for raw text and code continuation, not instruction-tuned." + note,
                        "input_format": "Send one user text message as a prompt. No system message, chat history or tools.",
                        "output_format": "Text continuing the prompt. Streaming is supported.",
                        "example_input": "def square(x):\n    return",
                        "example_output": " x * x",
                    },
                )
                if self._estimated:
                    result.notes.append("River-1-Base uses the TrustedRouter provisional tariff")
                continue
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
