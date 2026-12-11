"""Doubleword's authenticated organization realtime catalog, never batch or flex."""

from __future__ import annotations

import math
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import httpx

from scripts.pricing.base import ModelPrice, ProviderPricingResult
from scripts.pricing.manifest import apply_canary_results, models_requiring_canary
from scripts.pricing.model_ids import canonicalize_native_model_id
from scripts.pricing.providers._direct_openai import DirectOpenAIProvider, DirectOpenAIProviderSpec
from trusted_router.doubleword import EMBEDDING_ID, REVIEWED_MODELS

SLUG = "doubleword"
MANIFEST_STALE_FALLBACK = True
BASE_URL = "https://api.doubleword.ai/v1"
URL = f"{BASE_URL}/models?include=pricing"
NATIVE_ID = "moonshotai/Kimi-K3.1-Pro"
MODEL_ID = "moonshotai/kimi-k3.1-pro"
MANIFEST_PATH = Path(__file__).resolve().parents[3] / "src/trusted_router/data/provider_models/doubleword.json"
DEDICATED_ONLY = frozenset({"RecursiveSI/flint"})


def _new_chat_id(native: str) -> str | None:
    if native in DEDICATED_ONLY or "embed" in native.casefold():
        return None
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}/[A-Za-z0-9][A-Za-z0-9_.-]{0,159}", native):
        return None
    return canonicalize_native_model_id(native)


def _realtime(row: dict[str, Any]) -> list[dict[str, Any]]:
    tariffs = row.get("tariffs", [])
    if not isinstance(tariffs, list) or not all(isinstance(t, dict) for t in tariffs):
        raise ValueError("doubleword: invalid tariffs")
    return [t for t in tariffs if t.get("is_active") is True and t.get("api_key_purpose") == "realtime"]


def eligible_inventory_row(row: dict[str, Any]) -> bool:
    native = row.get("id")
    return (isinstance(native, str) and native not in DEDICATED_ONLY
            and (native in REVIEWED_MODELS or bool(_realtime(row))))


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


def _rates(row: dict[str, Any]) -> dict[str, Decimal]:
    realtime = _realtime(row)
    if len(realtime) != 1:
        raise ValueError("doubleword: expected one active realtime tariff")
    tariff = realtime[0]
    if tariff.get("currency", "USD") != "USD" or tariff.get("completion_window") is not None:
        raise ValueError("doubleword: unsupported realtime tariff")
    prompt = _amount(tariff, "input_price_per_token")
    completion = _amount(tariff, "output_price_per_token")
    embedding = row["id"] == EMBEDDING_ID
    if not prompt or bool(completion) == embedding:
        raise ValueError("doubleword: unpriced realtime tariff")
    cache = row.get("cache_pricing")
    if not isinstance(cache, dict) or type(cache.get("enabled")) is not bool:
        raise ValueError("doubleword: missing cache pricing contract")
    rates = {"prompt": prompt, "completion": completion}
    if cache["enabled"]:
        if embedding:
            raise ValueError("doubleword: unsupported cached embedding tariff")
        # Explicit writes only. The gateway forbids cache_control, including
        # block markers. Implicit misses cost exactly the ordinary input rate.
        keys = ("write_multiplier_5m", "write_multiplier_1h", "write_multiplier_24h")
        writes = {k for k in cache if k.startswith("write_multiplier_")}
        if writes != set(keys) or tuple(_amount(cache, key) for key in keys) not in {
            (1, 1, 1), (Decimal("1.25"), 2, Decimal("2.5")),
        }:
            raise ValueError("doubleword: unsupported cache write charges")
        multiplier = _amount(cache, "read_multiplier")
        if multiplier > 1:
            raise ValueError("doubleword: invalid cache read multiplier")
        rates["input_cache_read"] = prompt * multiplier
    for rate in rates.values():
        if rate.scaleb(12) != rate.scaleb(12).to_integral_value():
            raise ValueError("doubleword: unsupported sub-microdollar-per-million precision")
    return rates


def normalize_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if sum(row.get("id") == NATIVE_ID for row in rows) != 1:
        raise ValueError("doubleword: expected one exact Kimi K3.1 Pro row")
    normalized = []
    seen: set[str] = set()
    for row in rows:
        native = row.get("id")
        if not eligible_inventory_row(row) or not isinstance(native, str) or native == EMBEDDING_ID:
            continue
        model = REVIEWED_MODELS.get(native) or _new_chat_id(native)
        if not model:
            continue
        if model in seen or (model in REVIEWED_MODELS.values() and native not in REVIEWED_MODELS):
            raise ValueError("doubleword: ambiguous canonical model id")
        seen.add(model)
        rates = _rates(row)
        normalized.append({
            "id": native, "name": "Kimi K3.1 Pro" if native == NATIVE_ID else native.split("/")[-1],
            "input_modalities": ["text"], "output_modalities": ["text"],
            "supported_sampling_parameters": ["max_tokens", "reasoning_effort"] if native == NATIVE_ID else ["max_tokens"],
            "pricing": {k: str(v) for k, v in rates.items()},
        })
    return normalized


def _probe_embedding(key: str) -> bool:
    try:
        response = httpx.post(
            BASE_URL + "/embeddings", headers={"Authorization": "Bearer " + key},
            json={"model": EMBEDDING_ID, "input": ["PONG"], "service_tier": "priority", "encoding_format": "float"},
            timeout=20, follow_redirects=False,
        )
        if response.status_code != 200:
            return False
        body = response.json()
        row, = body["data"]
        vector = row["embedding"]
        count = body["usage"]["prompt_tokens"]
        return (body["model"] == EMBEDDING_ID and row["index"] == 0 and type(count) is int and count > 0
                and body["usage"]["total_tokens"] == count and isinstance(vector, list) and len(vector) == 4096
                and all(type(v) in (float, int) and math.isfinite(v) for v in vector))
    except (httpx.HTTPError, KeyError, TypeError, ValueError, OverflowError):
        return False


class DoublewordCatalog(DirectOpenAIProvider):
    def _price_rows(
        self, api_key: str, catalog_url: str, rows: list[dict[str, Any]],
    ) -> ProviderPricingResult:
        embeddings = [r for r in rows if r.get("id") == EMBEDDING_ID]
        if len(embeddings) > 1:
            raise ValueError("doubleword: duplicate embedding model")
        embedding_price = _rates(embeddings[0])["prompt"] if embeddings else None
        result = super()._price_rows(api_key, catalog_url, rows)
        if embedding_price is not None:
            model = REVIEWED_MODELS[EMBEDDING_ID]
            result.price_index_model_ids = frozenset(result.prices)
            result.prices[model] = ModelPrice(int(embedding_price.scaleb(12)), 0)
            self.discovered_rows[model] = {
                "id": model, "upstream_id": EMBEDDING_ID, "display_name": "Qwen3 Embedding 8B",
                "model_type": "embedding", "endpoints": ["embeddings"], "input_modalities": ["text"],
                "output_modalities": ["embeddings"], "status": 1,
            }
            if models_requiring_canary(self.manifest_path, {model}):
                apply_canary_results(self.discovered_rows, checked_model_ids={model},
                                     healthy_model_ids={model} if _probe_embedding(api_key) else set())
        return result


CATALOG = DoublewordCatalog(DirectOpenAIProviderSpec(
    slug=SLUG, base_url=BASE_URL, catalog_url=URL, api_key_env="DOUBLEWORD_API_KEY",
    explicit_model_map=REVIEWED_MODELS, model_id_resolver=_new_chat_id, normalize_rows=normalize_rows,
    canary_prompt="Reply with only PONG.", canary_max_tokens=256, canary_expected_content="PONG",
    canary_batch_limit=24,
    canary_require_usage=True, canary_require_message=True, canary_require_model_match=True,
    canary_extra_body={"reasoning_effort": "none", "service_tier": "priority"},
), manifest_path=MANIFEST_PATH)

UPSTREAM_ID_MAP = CATALOG.upstream_id_map
fetch = CATALOG.fetch
write_provider_manifest = CATALOG.write_provider_manifest
