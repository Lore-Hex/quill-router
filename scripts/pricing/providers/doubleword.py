"""Doubleword's authenticated, organization-managed realtime Kimi tariff."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from scripts.pricing.providers._direct_openai import DirectOpenAIProvider, DirectOpenAIProviderSpec

SLUG = "doubleword"
MANIFEST_STALE_FALLBACK = True
BASE_URL = "https://api.doubleword.ai/v1"
URL = f"{BASE_URL}/models?include=pricing"
NATIVE_ID = "moonshotai/Kimi-K3.1-Pro"
MODEL_ID = "moonshotai/kimi-k3.1-pro"
MANIFEST_PATH = Path(__file__).resolve().parents[3] / "src/trusted_router/data/provider_models/doubleword.json"


def _amount(record: dict[str, Any], field: str) -> Decimal:
    raw = record.get(field)
    if not isinstance(raw, str):
        raise ValueError(f"doubleword: missing decimal {field}")
    try:
        value = Decimal(raw)
    except InvalidOperation as exc:
        raise ValueError(f"doubleword: invalid {field}") from exc
    if not value.is_finite() or value < 0:
        raise ValueError(f"doubleword: invalid {field}")
    return value


def normalize_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    matches = [row for row in rows if row.get("id") == NATIVE_ID]
    if len(matches) != 1:
        raise ValueError("doubleword: expected one exact Kimi K3.1 Pro row")
    tariffs = matches[0].get("tariffs")
    if not isinstance(tariffs, list):
        raise ValueError("doubleword: missing tariffs")
    realtime = [t for t in tariffs if isinstance(t, dict) and t.get("is_active") is True
                and t.get("api_key_purpose") == "realtime"]
    if len(realtime) != 1:
        raise ValueError("doubleword: expected one active realtime tariff")
    tariff = realtime[0]
    if tariff.get("currency", "USD") != "USD" or tariff.get("completion_window") is not None:
        raise ValueError("doubleword: unsupported realtime tariff")
    prompt = _amount(tariff, "input_price_per_token")
    completion = _amount(tariff, "output_price_per_token")
    if not prompt or not completion:
        raise ValueError("doubleword: unpriced realtime tariff")
    cache = matches[0].get("cache_pricing")
    if not isinstance(cache, dict) or type(cache.get("enabled")) is not bool:
        raise ValueError("doubleword: missing cache pricing contract")
    rates = {"prompt": prompt, "completion": completion}
    if cache["enabled"]:
        writes = {k for k in cache if k.startswith("write_multiplier_")}
        if not {"write_multiplier_5m", "write_multiplier_1h", "write_multiplier_24h"} <= writes or any(
            _amount(cache, key) != 1 for key in writes
        ):
            raise ValueError("doubleword: unsupported cache write charges")
        multiplier = _amount(cache, "read_multiplier")
        if multiplier > 1:
            raise ValueError("doubleword: invalid cache read multiplier")
        rates["input_cache_read"] = prompt * multiplier
    for rate in rates.values():
        if rate.scaleb(12) != rate.scaleb(12).to_integral_value():
            raise ValueError("doubleword: unsupported sub-microdollar-per-million precision")
    return [{"id": NATIVE_ID, "name": "Kimi K3.1 Pro", "input_modalities": ["text"],
             "supported_sampling_parameters": ["max_tokens", "reasoning_effort"],
             "output_modalities": ["text"], "pricing": {k: str(v) for k, v in rates.items()}}]


CATALOG = DirectOpenAIProvider(DirectOpenAIProviderSpec(
    slug=SLUG, base_url=BASE_URL, catalog_url=URL, api_key_env="DOUBLEWORD_API_KEY",
    explicit_model_map={NATIVE_ID: MODEL_ID}, model_id_resolver=lambda _: None, normalize_rows=normalize_rows,
    canary_prompt="Reply with only PONG.", canary_max_tokens=48, canary_expected_content="PONG",
    canary_require_usage=True, canary_require_message=True, canary_require_model_match=True,
    canary_extra_body={"reasoning_effort": "none", "service_tier": "priority"},
), manifest_path=MANIFEST_PATH)

UPSTREAM_ID_MAP = CATALOG.upstream_id_map
fetch = CATALOG.fetch
write_provider_manifest = CATALOG.write_provider_manifest
