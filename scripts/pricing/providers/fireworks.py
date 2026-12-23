"""Fireworks AI catalog and first-party pricing integration.

Fireworks publishes a first-party serverless pricing table for its headline
models. We parse that table and the GLM 5.3 model page's separate Fast prices.
Prices become routable only when the authenticated operator model list also
contains the model. The supplemental manifest is rebuilt from that intersection
so newly published, priced chat models are added automatically.
"""

from __future__ import annotations

import os
import re
from decimal import Decimal
from pathlib import Path
from typing import Any

from bs4 import BeautifulSoup

from scripts.pricing.base import (
    ModelPrice,
    ProviderPricingResult,
    fetch_html,
    fetch_provider,
    validate,
)
from scripts.pricing.base import (
    fetch_catalog_json as fetch_json,
)
from scripts.pricing.manifest import write_discovered_chat_manifest
from scripts.pricing.model_ids import (
    canonicalize_unqualified_model_id,
    price_aliases_for_versioned_families,
)
from scripts.pricing.openai_catalog import discover_available_priced_chat_catalog
from trusted_router.provider_contracts import DEEPSEEK_FLASH_1214, FIREWORKS_NATIVE_PROTOCOLS
from trusted_router.provider_lifecycle import provider_model_retired

SLUG = "fireworks"
URL = "https://docs.fireworks.ai/serverless/pricing.md"
MODELS_URL = "https://api.fireworks.ai/inference/v1/models"
GLM53_PRICING_URL = "https://app.fireworks.ai/models/fireworks/glm-5p3"
GLM53_FLASH_URL = "https://app.fireworks.ai/models/fireworks/glm-5p3-flash"
M31_FLASH_PRICING_URL = "https://app.fireworks.ai/models/fireworks/minimax-m3p1-flash"
FLASH_1214_URL = "https://app.fireworks.ai/models/fireworks/deepseek-v4p1-flash-1214"
NATIVE_SEARCH_DOC = "https://docs.fireworks.ai/guides/querying-embeddings-models.md"
MANIFEST_PATH = (
    Path(__file__).resolve().parents[3]
    / "src"
    / "trusted_router"
    / "data"
    / "provider_models"
    / "fireworks.json"
)

EXPECTED_MODELS = [
    "moonshotai/kimi-k3",
    "moonshotai/kimi-k2.6",
    "moonshotai/kimi-k2.7-code",
    "deepseek/deepseek-v4-pro-0813",
    "deepseek/deepseek-v4-flash-0731",
    "z-ai/glm-5.2",
    "z-ai/glm-5.2-fast",
    "z-ai/glm-5.3",
    "z-ai/glm-5.3-fast",
    "z-ai/glm-5.3-flash",
    "openai/gpt-oss-120b",
    "meta-models/muse-glimmer-30b",
    "minimax/minimax-m3",
    "nvidia/nemotron-3.5-lightning",
    "nvidia/nemotron-3-ultra-550b-a55b",
    "qwen/qwen3.8-max",
]

_DISPLAY_NAMES = {
    "fireworks/ember-1": "Ember-1",
    "deepseek/deepseek-v4-1-flash-1017-ultrafast": "DeepSeek V4.1 Flash 1017 Ultra-fast",
    "deepseek/deepseek-v4-flash-0731": "DeepSeek V4 Flash 0731",
    "deepseek/deepseek-v4-pro": "DeepSeek V4 Pro",
    "deepseek/deepseek-v4-pro-0813": "DeepSeek V4 Pro 0813",
    "minimax/minimax-m2.7": "MiniMax M2.7",
    "minimax/minimax-m3": "MiniMax M3",
    "meta-models/muse-glimmer-30b": "Muse Glimmer 30B",
    "moonshotai/kimi-k2.6": "Kimi K2.6",
    "moonshotai/kimi-k2.6-fast": "Kimi K2.6 Fast",
    "moonshotai/kimi-k2.7-code": "Kimi K2.7 Code",
    "moonshotai/kimi-k2.7-code-fast": "Kimi K2.7 Code Fast",
    "moonshotai/kimi-k3": "Kimi K3",
    "moonshotai/kimi-k3-fast": "Kimi K3 Fast",
    "nvidia/nemotron-3.5-lightning": "NVIDIA Nemotron 3.5 Lightning",
    "nvidia/nemotron-3-ultra-550b-a55b": "NVIDIA Nemotron 3 Ultra",
    "openai/gpt-oss-20b": "OpenAI GPT OSS 20B",
    "openai/gpt-oss-120b": "OpenAI GPT OSS 120B",
    "qwen/qwen3.7-plus": "Qwen 3.7 Plus",
    "qwen/qwen3.8-max": "Qwen 3.8 Max",
    "z-ai/glm-5.2": "GLM 5.2",
    "z-ai/glm-5.2-fast": "GLM 5.2 Fast",
    "z-ai/glm-5.3": "GLM 5.3",
    "z-ai/glm-5.3-fast": "GLM 5.3 Fast",
    "z-ai/glm-5.3-flash": "GLM 5.3 Flash",
    "z-ai/glm-5.3-flash-ultrafast": "GLM 5.3 Flash Ultra-fast",
    "z-ai/glm-5.3-flash-flex": "GLM 5.3 Flash Flex",
    "z-ai/glm-5.3-flex": "GLM 5.3 Flex",
    "z-ai/glm-5.3-spot": "GLM 5.3 Spot",
}

_NATIVE_TO_CANONICAL = {
    "accounts/fireworks/models/inkling-2-small": "thinkingmachines/inkling-2-small",
    "accounts/fireworks/models/inkling-2-mini": "thinkingmachines/inkling-2-mini",
    "accounts/fireworks/models/muse-spark-open": "meta-models/muse-spark-open",
    "accounts/fireworks/models/hy4-flash": "tencent/hy4-flash",
    "accounts/fireworks/models/ember-1": "fireworks/ember-1",
    "accounts/fireworks/routers/deepseek-v4p1-flash-1017-ultrafast": "deepseek/deepseek-v4-1-flash-1017-ultrafast",
    "accounts/fireworks/models/deepseek-v4p1-flash-1214": DEEPSEEK_FLASH_1214,
    "accounts/fireworks/routers/deepseek-v4p1-flash-1214-ultrafast": DEEPSEEK_FLASH_1214 + "-ultrafast",
    "accounts/fireworks/routers/deepseek-v4p1-flash-1214-us": DEEPSEEK_FLASH_1214 + "-us",
    "accounts/fireworks/models/kimi-k3": "moonshotai/kimi-k3",
    "accounts/fireworks/models/kimi-k2p6": "moonshotai/kimi-k2.6",
    "accounts/fireworks/models/kimi-k2p7-code": "moonshotai/kimi-k2.7-code",
    "accounts/fireworks/routers/kimi-k3-fast": "moonshotai/kimi-k3-fast",
    "accounts/fireworks/routers/kimi-k2p6-turbo": "moonshotai/kimi-k2.6-fast",
    "accounts/fireworks/routers/kimi-k2p7-code-fast": "moonshotai/kimi-k2.7-code-fast",
    "accounts/fireworks/models/deepseek-v4-pro": "deepseek/deepseek-v4-pro",
    "accounts/fireworks/models/deepseek-v4-pro-0813": "deepseek/deepseek-v4-pro-0813",
    "accounts/fireworks/models/deepseek-v4-flash": "deepseek/deepseek-v4-flash",
    "accounts/fireworks/models/deepseek-v4-flash-0731": "deepseek/deepseek-v4-flash-0731",
    "accounts/fireworks/models/glm-5p2": "z-ai/glm-5.2",
    "accounts/fireworks/routers/glm-5p2-fast": "z-ai/glm-5.2-fast",
    "accounts/fireworks/models/glm-5p3": "z-ai/glm-5.3",
    "accounts/fireworks/routers/glm-5p3-fast": "z-ai/glm-5.3-fast",
    "accounts/fireworks/models/glm-5p3-flash": "z-ai/glm-5.3-flash",
    "accounts/fireworks/routers/glm-5p3-flash-ultrafast": "z-ai/glm-5.3-flash-ultrafast",
    # Flex (slower, half price) and Spot (best effort, half price) are chosen
    # by model id: docs.fireworks.ai/serverless/serverless-modes, checked
    # 2026-11-28. Spot has no availability guarantee and does not fall back to
    # Standard, so it is a model of its own and never a route of GLM 5.3.
    "accounts/fireworks/routers/glm-5p3-flex": "z-ai/glm-5.3-flex",
    "accounts/fireworks/routers/glm-5p3-flash-flex": "z-ai/glm-5.3-flash-flex",
    "accounts/fireworks/models/glm-5p3-spot": "z-ai/glm-5.3-spot",
    "accounts/fireworks/models/glm-5p1": "z-ai/glm-5.1",
    "accounts/fireworks/models/gpt-oss-120b": "openai/gpt-oss-120b",
    "accounts/fireworks/models/gpt-oss-20b": "openai/gpt-oss-20b",
    "accounts/fireworks/models/minimax-m3": "minimax/minimax-m3",
    "accounts/fireworks/models/minimax-m2p7": "minimax/minimax-m2.7",
    "accounts/fireworks/models/qwen3p7-plus": "qwen/qwen3.7-plus",
    "accounts/fireworks/models/qwen3p8-max": "qwen/qwen3.8-max",
    "accounts/fireworks/models/nemotron-lightning-3p5-30b-a3b": (
        "nvidia/nemotron-3.5-lightning"
    ),
    "accounts/fireworks/models/nemotron-3-ultra-nvfp4": (
        "nvidia/nemotron-3-ultra-550b-a55b"
    ),
    "accounts/fireworks/models/muse-glimmer-30b": "meta-models/muse-glimmer-30b",
}
UPSTREAM_ID_MAP = {canonical: native for native, canonical in _NATIVE_TO_CANONICAL.items()}


def _canonical_chat_id(native_id: str) -> str | None:
    if canonical := _NATIVE_TO_CANONICAL.get(native_id):
        return canonical
    if native_id.startswith("accounts/fireworks/routers/"):
        slug = native_id.rsplit("/", 1)[-1]
        for suffix in ("-us-spot", "-flex-spot", "-spot"):
            if slug.endswith(suffix):
                base_id = slug.removesuffix(suffix)
                canonical = _NATIVE_TO_CANONICAL.get("accounts/fireworks/models/" + base_id)
                if canonical:
                    return canonical + suffix
    return canonicalize_unqualified_model_id(native_id)
# Fireworks can publish and serve a launch model before its authenticated
# /v1/models response catches up. Keep only explicitly verified exceptions,
# and only while the first-party pricing page still contains the model.
VERIFIED_PRICED_LAUNCH_MODELS = frozenset({"moonshotai/kimi-k3"})
_VISION_MODEL_IDS = frozenset(
    {
        "fireworks/ember-1",
        "deepseek/deepseek-v4-1-flash-1017-ultrafast",
        "moonshotai/kimi-k3",
        "moonshotai/kimi-k3-fast",
        "qwen/qwen3.8-max",
    }
)
_DISCOVERED_MANIFEST_ROWS: dict[str, dict[str, Any]] = {}
_VERSIONED_PRICE_FAMILIES = {
    "deepseek/deepseek-v4-flash-": "deepseek/deepseek-v4-flash",
    "deepseek/deepseek-v4-pro-": "deepseek/deepseek-v4-pro",
}
_PRESERVE_UNPRICED_MODEL_IDS = frozenset({"z-ai/glm-5.3-fast", "z-ai/glm-5.3-flash"})


def _parse_glm53_fast_price(html: str) -> ModelPrice:
    return _parse_mode_price(html, UPSTREAM_ID_MAP["z-ai/glm-5.3-fast"], "Fast")


def _price_card(url: str) -> str:
    # A listed model sometimes gets the app's HTTP-200 negative cache
    # page. Revalidate once, then require the same native ID and mode.
    html = fetch_html(url)
    if "<title>Model not found - Fireworks AI</title>" in html:
        html = fetch_html(url, extra_headers={"Cache-Control": "no-cache"})
    return html


def _parse_mode_price(html: str, native: str, mode: str) -> ModelPrice:
    if not re.search(rf"(?<![\w./-]){re.escape(native)}(?![\w.-])", html):
        raise RuntimeError(f"fireworks: pricing page does not identify {native}")
    pattern = re.compile(
        rf"^{re.escape(mode)}\b.*?Uncached Input\s+\$([0-9]+(?:\.[0-9]+)?)\s*/M\s+"
        r"Cached Input\s+\$([0-9]+(?:\.[0-9]+)?)\s*/M\s+"
        r"Output\s+\$([0-9]+(?:\.[0-9]+)?)\s*/M$"
    )
    matches = [
        match
        for button in BeautifulSoup(html, "html.parser").find_all("button")
        if (match := pattern.fullmatch(button.get_text(" ", strip=True))) is not None
    ]
    if len(matches) != 1:
        raise RuntimeError(f"fireworks: expected one {mode} per-million price card for {native}")
    prompt, cached, completion = (
        int(Decimal(value) * 1_000_000) for value in matches[0].groups()
    )
    return ModelPrice(prompt, completion, prompt_cached_micro_per_m=cached)


def _live_model_rows() -> list[dict[str, Any]]:
    api_key = os.environ.get("FIREWORKS_API_KEY") or os.environ.get("FIREWORKS_AI_API_KEY")
    if not api_key:
        raise RuntimeError("fireworks: FIREWORKS_API_KEY is required")
    payload = fetch_json(
        MODELS_URL,
        extra_headers={"Authorization": f"Bearer {api_key}"},
    )
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise RuntimeError("fireworks: /v1/models response has no data list")
    return [row for row in rows if isinstance(row, dict)]


def _native_protocol_rows(
    rows: list[dict[str, Any]], rune_price: ModelPrice | None,
) -> tuple[dict[str, dict[str, Any]], dict[str, ModelPrice]]:
    by_native = {r.get("id"): r for r in rows if isinstance(r.get("id"), str)}
    metadata: dict[str, dict[str, Any]] = {}
    prices: dict[str, ModelPrice] = {}
    guide: str | None = None
    for mid, (native, endpoint) in FIREWORKS_NATIVE_PROTOCOLS.items():
        source = by_native.get(native)
        if source is None or type(source.get("context_length")) is not int or source["context_length"] <= 0:
            continue
        slug = native.rsplit("/", 1)[1]
        if endpoint == "decide":
            if source.get("supports_chat") is not False or rune_price is None or len(rune_price.tiers) != 1:
                continue
            tier = rune_price.tiers[0]
            if tier.completion_micro_per_m != 0 or not (0 < (tier.prompt_cached_micro_per_m or 0) < tier.prompt_micro_per_m):
                continue
            price = rune_price
        else:
            if source.get("kind") != "EMBEDDING_MODEL":
                continue
            if guide is None:
                guide = fetch_html(NATIVE_SEARCH_DOC).replace("\\$", "$")
            rates = re.findall(rf"Serverless usage of `{re.escape(slug)}` is billed at \$([0-9]+(?:\.[0-9]+)?) per million tokens\.", guide)
            if len(rates) != 1 or Decimal(rates[0]) <= 0:
                continue
            price = ModelPrice(int(Decimal(rates[0]) * 1_000_000), 0)
        prices[mid] = price
        metadata[mid] = {
            "id": mid, "upstream_id": native, "display_name": slug.replace("-", " ").title()+" on Fireworks",
            "model_type": {"embeddings": "embedding", "decide": "decision", "rerank": "rerank"}[endpoint],
            "input_modalities": ["text"],
            "output_modalities": [{"embeddings": "embeddings", "decide": "decision", "rerank": "scores"}[endpoint]],
            "endpoints": [endpoint], "context_length": source.get("context_length"),
            "pricing_source": URL if endpoint == "decide" else NATIVE_SEARCH_DOC,
            "supported_features": [],
        }
    return metadata, prices


def fetch() -> ProviderPricingResult:
    global _DISCOVERED_MANIFEST_ROWS

    source_rows = _live_model_rows()
    live_model_ids: set[str] = set()
    live_rows: list[dict[str, Any]] = []
    resolved_native_map = dict(_NATIVE_TO_CANONICAL)
    for row in source_rows:
        native_id = row.get("id")
        # Several priced serverless chat routers, including the verified
        # Ultrafast endpoint, incorrectly report supports_chat=false.
        if (not isinstance(native_id, str) or row.get("kind") == "EMBEDDING_MODEL"
                or native_id in {"accounts/fireworks/models/rune", "accounts/fireworks/routers/rune"}):
            continue
        canonical = _canonical_chat_id(native_id)
        if canonical is None or provider_model_retired(SLUG, canonical, native_id):
            continue
        resolved_native_map[native_id] = canonical
        live_model_ids.add(canonical)
        live_rows.append(row)

    price_aliases = price_aliases_for_versioned_families(
        live_model_ids,
        _VERSIONED_PRICE_FAMILIES,
    )
    fast_model_id = "z-ai/glm-5.3-fast"
    result = fetch_provider(
        slug=SLUG,
        url=URL,
        expected_models=[model_id for model_id in EXPECTED_MODELS if model_id != fast_model_id],
        required_models=frozenset(price_aliases),
        required_model_price_aliases=price_aliases,
    )
    used_fast_price_card = fast_model_id in live_model_ids and fast_model_id not in result.prices
    if used_fast_price_card:
        result.prices[fast_model_id] = _parse_glm53_fast_price(_price_card(GLM53_PRICING_URL))
        result.notes.append(f"GLM 5.3 Fast prices read from {GLM53_PRICING_URL}")
    flash_id = "minimax/minimax-m3.1-flash"
    used_flash_card = flash_id in live_model_ids and flash_id not in result.prices
    if used_flash_card:
        result.prices[flash_id] = _parse_mode_price(
            _price_card(M31_FLASH_PRICING_URL), "accounts/fireworks/models/minimax-m3p1-flash", "Standard",
        )
    # The operator catalog and per-mode cards can lead the serverless table.
    # The US tier needs its own published row, not the global Standard card.
    card_sources = {}
    for url, modes in (
        (FLASH_1214_URL, {DEEPSEEK_FLASH_1214: "Standard", DEEPSEEK_FLASH_1214 + "-ultrafast": "Ultra-fast"}),
        (GLM53_FLASH_URL, {"z-ai/glm-5.3-flash-ultrafast": "Ultra-fast"}),
    ):
        missing = (modes.keys() & live_model_ids) - result.prices.keys()
        if missing:
            html = _price_card(url)
            for mid in sorted(missing):
                result.prices[mid] = _parse_mode_price(html, UPSTREAM_ID_MAP[mid], modes[mid])
                card_sources[mid] = url
    verified_launch_ids = VERIFIED_PRICED_LAUNCH_MODELS.intersection(result.prices)
    native_rows, native_prices = _native_protocol_rows(source_rows, result.prices.pop("fireworks/rune", None))
    routable_model_ids = live_model_ids | verified_launch_ids
    docs_only = sorted(set(result.prices) - routable_model_ids)
    result.prices = {
        model_id: price
        for model_id, price in result.prices.items()
        if model_id in routable_model_ids
    }
    discovered = discover_available_priced_chat_catalog(
        live_rows,
        prices=result.prices,
        explicit_map=resolved_native_map,
        upstream_id_map=UPSTREAM_ID_MAP,
        preserve_unpriced_model_ids=_PRESERVE_UNPRICED_MODEL_IDS,
    )
    for source in live_rows:
        row = discovered.get(resolved_native_map[source["id"]])
        if row is not None:
            row["supported_features"] = ["tools"] if source.get("supports_tools") is True else []
            if source.get("supports_image_input") is True:
                row["input_modalities"] = ["text", "image"]
            # A serverless variant can move from /models/ to /routers/.
            UPSTREAM_ID_MAP[row["id"]] = row["upstream_id"]
    if fast_model_id in discovered:
        discovered[fast_model_id]["pricing_source"] = GLM53_PRICING_URL if used_fast_price_card else URL
    if flash_id in discovered:
        discovered[flash_id]["pricing_source"] = M31_FLASH_PRICING_URL if used_flash_card else URL
    for mid in card_sources.keys() & discovered.keys():
        discovered[mid]["pricing_source"] = card_sources[mid]
    # A verified launch exception is allowed to precede the account model-list
    # feed, but only while the first-party pricing page still publishes it.
    for model_id in verified_launch_ids - set(discovered):
        upstream_id = UPSTREAM_ID_MAP.get(model_id)
        if upstream_id is None:
            continue
        discovered[model_id] = {
            "id": model_id,
            "upstream_id": upstream_id,
            "display_name": model_id,
            "endpoints": ["chat/completions"],
        }
    for model_id in _VISION_MODEL_IDS:
        if model_id in discovered:
            discovered[model_id]["input_modalities"] = ["text", "image"]
    for model_id, row in discovered.items():
        fallback_name = model_id.rsplit("/", 1)[-1].replace("-", " ").title()
        row["display_name"] = f"{_DISPLAY_NAMES.get(model_id, fallback_name)} on Fireworks"
    _DISCOVERED_MANIFEST_ROWS = {**discovered, **native_rows}
    if native_rows:
        result.price_index_model_ids = frozenset(result.prices)
    result.prices.update(native_prices)
    UPSTREAM_ID_MAP.update({mid: row["upstream_id"] for mid, row in native_rows.items()})
    errors = validate(result.prices, EXPECTED_MODELS)
    if errors:
        raise RuntimeError("; ".join(errors))
    if docs_only:
        result.notes.append(
            "official pricing rows not enabled for this Fireworks account: " + ", ".join(docs_only)
        )
    launch_ids_missing_from_catalog = sorted(verified_launch_ids - live_model_ids)
    if launch_ids_missing_from_catalog:
        result.notes.append(
            "verified launch models served before /v1/models catalog update: "
            + ", ".join(launch_ids_missing_from_catalog)
        )
    # Availability was freshly authenticated even when prices came from the
    # deterministic docs parser. The writer needs this signal to recover
    # awaiting-price rows and reconcile real catalog misses.
    result.source = "api"
    return result


def write_provider_manifest(result: ProviderPricingResult) -> list[str]:
    """Publish the fresh intersection of Fireworks availability and prices."""

    return write_discovered_chat_manifest(
        result,
        manifest_path=MANIFEST_PATH,
        discovered_rows=_DISCOVERED_MANIFEST_ROWS,
        source_url=MODELS_URL,
        pricing_source_url=URL,
    )
