"""Authenticated Lyber chat catalog: versioned micro-USDC per million tokens."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

from scripts.pricing.providers._direct_openai import DirectOpenAIProvider, DirectOpenAIProviderSpec

URL = "https://api.lyber.ai/v1/models"
SLUG = "lyber"
MANIFEST_STALE_FALLBACK = True
MANIFEST_PATH = Path(__file__).resolve().parents[3] / "src/trusted_router/data/provider_models/lyber.json"
# Do not expose Kimi on a new identity without the organization/verification gate.
# New models must be qualified independently, not inferred from a similar name.
_POLICIES = {
    "deepseek-v4.1-flash-1017-abliterated": "inference-net-usage-v1",
    "hy4-abliterated": "inference-net-usage-v1",
    "inkling-2-mini-abliterated": "self-hosted-cache-v1",
    "ling-3.1-flash-abliterated": "inference-net-usage-v1",
}
_RATES = {
    "input_micro_usdc_per_million_tokens": "prompt",
    "output_micro_usdc_per_million_tokens": "completion",
    "cached_input_micro_usdc_per_million_tokens": "input_cache_read",
}


def canonical_model_id(native_id: str) -> str | None:
    return f"lyber/{native_id}" if native_id in _POLICIES else None


def normalize_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows:
        model = row.get("id")
        if not isinstance(model, str) or model not in _POLICIES:
            continue
        if model in seen or row.get("owned_by") != "lyber":
            raise ValueError("lyber: ambiguous model identity")
        seen.add(model)
        meta = row.get("lyber")
        if not isinstance(meta, dict) or type(meta.get("ready")) is not bool:
            raise ValueError("lyber: missing readiness")
        if not meta["ready"]:
            continue
        billing = row.get("billing")
        if (not isinstance(billing, dict) or billing.get("currency") != "USDC"
                or billing.get("billing_policy") != _POLICIES[model]
                or not isinstance(billing.get("price_version"), str) or not billing["price_version"].strip()
                or billing.keys() - (_RATES.keys() | {"currency", "billing_policy", "price_version", "reservation_preview_url"})):
            raise ValueError("lyber: unrecognized billing contract")
        prices: dict[str, str] = {}
        for field, target in _RATES.items():
            amount = billing.get(field)
            if target == "input_cache_read" and field not in billing:
                continue
            if type(amount) is not int or amount < 0 or (target != "input_cache_read" and amount == 0):
                raise ValueError(f"lyber: invalid rate for {field}")
            if target == "input_cache_read" and amount > billing["input_micro_usdc_per_million_tokens"]:
                raise ValueError("lyber: cache rate exceeds fresh input rate")
            prices[target] = str(Decimal(amount).scaleb(-12))
        ctx, out = row.get("context_length"), meta.get("max_output_tokens")
        if type(ctx) is not int or type(out) is not int or not 0 < out <= ctx:
            raise ValueError("lyber: invalid model limits")
        result.append({"id": model, "name": row.get("name") or model, "pricing": prices,
                       "context_length": ctx, "max_output_tokens": out,
                       "input_modalities": ["text"], "output_modalities": ["text"],
                       "supported_sampling_parameters": ["max_tokens"]})
    return result


CATALOG = DirectOpenAIProvider(DirectOpenAIProviderSpec(
    slug="lyber", base_url="https://api.lyber.ai/v1", api_key_env="LYBER_API_KEY",
    explicit_model_map={}, model_id_resolver=canonical_model_id, normalize_rows=normalize_rows,
    reviewed_unpriced_model_ids=frozenset(f"lyber/{model}" for model in _POLICIES),
    canary_max_tokens=96, canary_expected_content="PONG", canary_require_usage=True,
    canary_require_message=True,
), manifest_path=MANIFEST_PATH)
UPSTREAM_ID_MAP = CATALOG.upstream_id_map
fetch = CATALOG.fetch
write_provider_manifest = CATALOG.write_provider_manifest
