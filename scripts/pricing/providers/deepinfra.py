"""DeepInfra — human-only provider config.

DeepInfra hosts a large open-weight catalog (Llama, Gemma 4, Qwen,
DeepSeek, etc.). The OpenAI-compatible endpoint is at
`api.deepinfra.com/v1/openai`. Pricing is exposed per-model inside the
/v1/openai/models response under `metadata.pricing.input_tokens` and
`metadata.pricing.output_tokens` (USD per million tokens — DeepInfra
is the only provider in this batch that's already in
dollars-per-million rather than USD/token).

API-direct, no HTML scraping, no LLM self-heal. Auth: Bearer token in
`DEEPINFRA_API_KEY`. Without it the fetch 401s and DeepInfra keeps its
committed state while other providers still refresh.

Cached-input rate: DeepInfra exposes `cache_read_tokens` alongside
`input_tokens` and `output_tokens`. Ingest it when present so repeated
prompts are billed at DeepInfra's published cache-read rate. Missing or
invalid cache prices remain unset, which the gateway conservatively treats
as full-rate input.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import httpx

from scripts.pricing.base import (
    PROVIDER_FETCH_TIMEOUT,
    PROVIDER_FETCH_TRANSPORT_RETRIES,
    PROVIDER_FETCH_UA,
    ModelPrice,
    ProviderPricingResult,
    validate,
)
from scripts.pricing.catalog_pages import catalog_get
from scripts.pricing.deepinfra_native import EMBED_NATIVE, RERANK_NATIVE, decision_row, tariff
from scripts.pricing.manifest import write_discovered_chat_manifest
from scripts.pricing.model_ids import mapped_or_canonical_model_id, remember_upstream_id
from scripts.pricing.openai_catalog import positive_int
from trusted_router.provider_contracts import DEEPINFRA_DECISIONS
from trusted_router.provider_lifecycle import provider_model_retired
from trusted_router.transcription import DEEPINFRA_AUDIO, TRANSCRIPTION_MODELS

SLUG = "deepinfra"
URL = "https://api.deepinfra.com/v1/openai/models"
MODELS_LIST_URL = "https://api.deepinfra.com/models/list"
logger = logging.getLogger(__name__)
MANIFEST_PATH = (
    Path(__file__).resolve().parents[3]
    / "src"
    / "trusted_router"
    / "data"
    / "provider_models"
    / "deepinfra.json"
)

EXPECTED_MODELS = [
    "google/gemma-4-31b-it",
    "z-ai/glm-5.2",
    "z-ai/glm-5.3",
    "z-ai/glm-5.3-flash",
]

_MAX_OUTPUT_OVERRIDES = {
    # DeepInfra currently repeats the context window in metadata.max_tokens.
    # Both GLM-5.3 variants have a 131,072-token generation limit.
    "z-ai/glm-5.3": 131_072,
    "z-ai/glm-5.3-flash": 131_072,
}


# DeepInfra native ids → OR-canonical. DeepInfra mostly uses upstream
# author/model paths (e.g. `google/gemma-4-31B-it`) so this map is
# mostly normalize-the-case + drop-vendor-bumps. Extend as we add
# new DeepInfra-keyed models to the catalog.
_NATIVE_TO_OR_ID = {
    "google/gemma-4-31B-it": "google/gemma-4-31b-it",
    "google/gemma-4-26B-A4B-it": "google/gemma-4-26b-a4b-it",
    "google/gemma-3-27b-it": "google/gemma-3-27b-it",
    "google/gemma-3-12b-it": "google/gemma-3-12b-it",
    "google/gemma-3-4b-it": "google/gemma-3-4b-it",
    # DeepInfra deprecates the base id on 2026-06-11 and redirects it to
    # the Turbo id. Keep both native names mapped so the price refresh stays
    # stable before and after their upstream cutover.
    "meta-llama/Meta-Llama-3.1-70B-Instruct": "meta-llama/llama-3.1-70b-instruct",
    "meta-llama/Meta-Llama-3.1-70B-Instruct-Turbo": "meta-llama/llama-3.1-70b-instruct",
    "meta-llama/Llama-3.3-70B-Instruct": "meta-llama/llama-3.3-70b-instruct",
    "deepseek-ai/DeepSeek-V3.1": "deepseek/deepseek-v3.1",
    "Qwen/Qwen3.5-27B": "qwen/qwen3.5-27b",
}
UPSTREAM_ID_MAP = {or_id: native_id for native_id, or_id in _NATIVE_TO_OR_ID.items()}
_DISCOVERED_MANIFEST_ROWS: dict[str, dict[str, Any]] = {}
_MICRODOLLARS_PER_DOLLAR = Decimal(1_000_000)


def _native_rows(client: httpx.Client) -> dict[str, dict[str, Any]] | None:
    """The public list declares capabilities absent from the priced API feed."""
    try:
        response = catalog_get(client,
            MODELS_LIST_URL,
            headers={"User-Agent": PROVIDER_FETCH_UA, "Accept": "application/json"},
        )
        response.raise_for_status()
        rows = response.json()
        if not isinstance(rows, list):
            raise ValueError("expected a model list")
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("DeepInfra %s capability fetch failed: %s", MODELS_LIST_URL, exc)
        return None
    indexed: dict[str, dict[str, Any]] = {}
    for row in rows:
        if isinstance(row, dict) and isinstance(name := row.get("model_name"), str):
            if name in indexed:
                raise ValueError("Duplicate DeepInfra model in native feed")
            indexed[name] = row
    return indexed


def _features(row: dict[str, Any]) -> list[str]:
    labels = {
        "tools": "tools",
        "structured-output": "structured-outputs",
        "json": "json-mode",
        "reasoning": "reasoning",
    }
    return [label for tag, label in labels.items() if isinstance(row.get("tags"), list) and tag in row["tags"]]


def _price_micro_per_m(value: Any) -> int | None:
    try:
        price = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not price.is_finite() or price <= 0:
        return None
    return int(
        (price * _MICRODOLLARS_PER_DOLLAR).to_integral_value(
            rounding=ROUND_HALF_UP
        )
    )


def fetch() -> ProviderPricingResult:
    global _DISCOVERED_MANIFEST_ROWS  # noqa: PLW0603

    _DISCOVERED_MANIFEST_ROWS = {}
    api_key = os.environ.get("DEEPINFRA_API_KEY")
    headers = {"User-Agent": PROVIDER_FETCH_UA, "Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    transport = httpx.HTTPTransport(retries=PROVIDER_FETCH_TRANSPORT_RETRIES)
    with httpx.Client(
        timeout=PROVIDER_FETCH_TIMEOUT,
        follow_redirects=True,
        transport=transport,
    ) as client:
        response = catalog_get(client, URL, headers=headers)
        response.raise_for_status()
        payload = response.json()
        native_rows = _native_rows(client)
    rows = payload.get("data") or []
    prices: dict[str, ModelPrice] = {}
    discovered: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        native_id = row.get("id")
        if not isinstance(native_id, str) or native_id in EMBED_NATIVE:
            continue
        or_id = mapped_or_canonical_model_id(native_id, _NATIVE_TO_OR_ID)
        if or_id is None or or_id in DEEPINFRA_DECISIONS or native_id in DEEPINFRA_DECISIONS.values():
            continue
        if provider_model_retired(SLUG, or_id, native_id):
            continue
        remember_upstream_id(UPSTREAM_ID_MAP, or_id, native_id)
        meta = row.get("metadata") or {}
        pricing = meta.get("pricing") if isinstance(meta, dict) else None
        if not isinstance(pricing, dict):
            continue
        # DeepInfra encodes prices as USD per million tokens directly
        # (e.g. 0.13 for $0.13/M). Convert to microdollars per million
        # by multiplying by 1_000_000.
        prompt = _price_micro_per_m(pricing.get("input_tokens"))
        completion = _price_micro_per_m(pricing.get("output_tokens"))
        cached_prompt = _price_micro_per_m(pricing.get("cache_read_tokens"))
        if prompt is None or completion is None:
            continue
        prices[or_id] = ModelPrice(
            prompt_micro_per_m=prompt,
            completion_micro_per_m=completion,
            prompt_cached_micro_per_m=cached_prompt,
        )
        discovered_row: dict[str, Any] = {
            "id": or_id,
            "upstream_id": native_id,
            "display_name": str(row.get("name") or native_id),
            "endpoints": ["chat/completions"],
        }
        if native_rows is not None:
            discovered_row["supported_features"] = _features(native_rows.get(native_id, {}))
        tags = meta.get("tags")
        if isinstance(tags, list) and any(tag in {"vision", "vlm", "multimodal"} for tag in tags if isinstance(tag, str)):
            discovered_row["input_modalities"] = ["text", "image"]
        context_length = positive_int(
            meta.get("context_length") or row.get("context_length")
        )
        if context_length is not None:
            discovered_row["context_length"] = context_length
        max_output = _MAX_OUTPUT_OVERRIDES.get(or_id) or positive_int(
            meta.get("max_output_tokens")
            or row.get("max_output_tokens")
        )
        # metadata.max_tokens also names the TOTAL context window. It does not
        # establish a million-token generation limit for a new checkpoint.
        legacy_max = positive_int(meta.get("max_tokens"))
        if max_output is None and legacy_max != context_length:
            max_output = legacy_max
        if max_output is not None:
            discovered_row["max_output_tokens"] = max_output
        # Explicit either way: the manifest writer merges onto the saved row,
        # whose older max_output_tokens may restate the window. Without a
        # verified cap here, a saved one is not a stated cap.
        discovered_row["limits_source"] = "api" if max_output is not None else "placeholder"
        discovered[or_id] = discovered_row

    chat_ids = frozenset(prices)
    observed = datetime.now(UTC)
    for mid, native in sorted(DEEPINFRA_DECISIONS.items()):
        native_row = (native_rows or {}).get(native)
        if native_row is None or provider_model_retired(SLUG, mid, native):
            continue
        decision = decision_row(mid, native_row, observed)
        if decision is None:
            logger.warning("DeepInfra %s tariff changed; not renewing decision route", mid)
            continue
        remember_upstream_id(UPSTREAM_ID_MAP, mid, native)
        prices[mid] = ModelPrice(decision["input_token_price_per_m"], 0)
        discovered[mid] = decision
    for native in sorted(EMBED_NATIVE):
        row = (native_rows or {}).get(native)
        mid = native.lower()
        if not row or provider_model_retired(SLUG, mid, native):
            continue
        ctx = positive_int(row.get("max_tokens"))
        if ctx is None:
            raise ValueError("Missing DeepInfra embedding limit")
        prices[mid] = ModelPrice(tariff(row, audio=False, embedding=True), 0)
        discovered[mid] = {
            "id": mid, "upstream_id": native, "display_name": native.split("/")[1],
            "model_type": "embedding", "endpoints": ["embeddings"],
            "input_modalities": ["text"], "output_modalities": ["embeddings"],
            "context_length": ctx, "pricing_source": MODELS_LIST_URL,
        }
    for mid, native in {**DEEPINFRA_AUDIO, **{n.lower(): n for n in RERANK_NATIVE}}.items():
        row = (native_rows or {}).get(native)
        if row is None or provider_model_retired(SLUG, mid, native):
            continue
        audio = mid in DEEPINFRA_AUDIO
        rate = tariff(row, audio=audio)
        typed: dict[str, Any] = {
            "id": mid, "upstream_id": native, "display_name": native.split("/")[1],
            "model_type": "audio" if audio else "rerank",
            "endpoints": ["audio/transcriptions" if audio else "rerank"],
            "input_modalities": ["audio" if audio else "text"],
            "output_modalities": ["transcription" if audio else "scores"],
            "pricing_source": MODELS_LIST_URL,
        }
        if audio:
            typed.update(billing_unit="audio_minute",
                         audio_minute_price_microdollars=TRANSCRIPTION_MODELS[mid].minute_cost_microdollars)
        else:
            prices[mid] = ModelPrice(rate, 0)
            if (ctx := positive_int(row.get("max_tokens"))) is not None:
                typed["context_length"] = ctx
        discovered[mid] = typed
    _DISCOVERED_MANIFEST_ROWS = discovered

    notes: list[str] = []
    errors = validate(prices, EXPECTED_MODELS)
    if errors:
        notes.append(f"validation notes: {errors}")

    return ProviderPricingResult(
        slug=SLUG,
        prices=prices,
        source="api",
        fetched_url=URL,
        price_index_model_ids=chat_ids,
        notes=notes,
    )


def write_provider_manifest(result: ProviderPricingResult) -> list[str]:
    if (MANIFEST_PATH.exists()
            and any(r.get("model_type") in ("rerank", "audio") for r in json.loads(MANIFEST_PATH.read_text())["models"])
            and not any(r.get("model_type") in ("rerank", "audio") for r in _DISCOVERED_MANIFEST_ROWS.values())):
        raise ValueError("DeepInfra native inventory missing; preserving committed tariffs")
    return write_discovered_chat_manifest(
        result,
        manifest_path=MANIFEST_PATH,
        discovered_rows=_DISCOVERED_MANIFEST_ROWS,
        source_url=URL,
    )
