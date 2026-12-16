"""Hetzner Inference API: distinct native IDs and first-party unbatched USD prices."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import httpx

from scripts.pricing.base import ModelPrice, ProviderPricingResult, fetch_json
from scripts.pricing.manifest import apply_canary_results, models_requiring_canary
from scripts.pricing.providers._direct_openai import DirectOpenAIProviderSpec
from scripts.pricing.providers._reviewed_catalog import ReviewedCatalog, chat_price, usd_per_million

SLUG = "hetzner"
MANIFEST_STALE_FALLBACK = True
BASE_URL = "https://inference.hetzner.com/v1"
URL = BASE_URL + "/models"
PRICING_URL = "https://www.hetzner.com/_resources/app/data/app/live_data_inference.json"
MANIFEST_PATH = Path(__file__).resolve().parents[3] / "src/trusted_router/data/provider_models/hetzner.json"
EMBEDDING = "BAAI/bge-m3"
MODELS = {
    "Aleph-Alpha/Bienenelfe-1": "aleph-alpha/bienenelfe-1",
    "Qwen/Qwen4-35B-A3B": "qwen/qwen4-35b-a3b",
    "zai-org/GLM-5.3": "z-ai/glm-5.3",
    "zai-org/GLM-5.3-Flash": "z-ai/glm-5.3-flash",
    EMBEDDING: "baai/bge-m3",
}
ALIASES = {
    "Aleph-Alpha/Kolibri-1": "Aleph-Alpha/Bienenelfe-1",
    "qwen/qwen4-35b-a3b": "Qwen/Qwen4-35B-A3B",
    "z-ai/glm-5.3": "zai-org/GLM-5.3",
    "z-ai/glm-5.3-flash": "zai-org/GLM-5.3-Flash",
    "baai/bge-m3": EMBEDDING,
}


def _prices() -> dict[str, ModelPrice]:
    products = fetch_json(PRICING_URL)
    if not isinstance(products, list):
        raise ValueError("hetzner: expected inference price list")
    prices: dict[str, ModelPrice] = {}
    for product in products:
        native = product["apiName"]
        if native not in MODELS or product.get("deprecation"):
            continue
        model = MODELS[native]
        rates = product["prices"]["unbatched"]
        if model in prices or rates.get("hours") is not None:
            raise ValueError("hetzner: duplicate or time-based tariff")
        prompt = rates["input"]["USD"]
        if native == EMBEDDING:
            if rates["cached"] is not None or rates["output"] is not None:
                raise ValueError("hetzner: unsupported BGE-M3 tariff")
            prices[model] = ModelPrice(usd_per_million(prompt), 0)
        else:
            prices[model] = chat_price(prompt, rates["output"]["USD"], rates["cached"]["USD"])
    return prices


def _probe_embedding(key: str) -> bool:
    try:
        response = httpx.post(
            BASE_URL + "/embeddings", headers={"Authorization": "Bearer " + key},
            json={"model": EMBEDDING, "input": ["PONG"], "encoding_format": "float"},
            timeout=20, follow_redirects=False,
        )
        if response.status_code != 200:
            return False
        body = response.json()
        row, = body["data"]
        vector = row["embedding"]
        usage = body["usage"]
        count = usage["prompt_tokens"]
        return (
            body["model"] == EMBEDDING and row["index"] == 0
            and type(count) is int and count > 0 and usage["total_tokens"] == count
            and usage.get("completion_tokens", 0) == 0
            and isinstance(vector, list) and len(vector) == 1024
            and all(type(value) in (int, float) and math.isfinite(value) for value in vector)
        )
    except (httpx.HTTPError, ValueError, TypeError, KeyError, OverflowError):
        return False


class HetznerCatalog(ReviewedCatalog):
    aliases = ALIASES
    _embedding_price: ModelPrice | None = None

    def _joined_prices(self) -> dict[str, ModelPrice]:
        prices = _prices()
        self._embedding_price = prices.pop(MODELS[EMBEDDING], None)
        return prices

    def _price_rows(
        self, api_key: str, catalog_url: str, rows: list[dict[str, Any]],
    ) -> ProviderPricingResult:
        chat = []
        embedding_context = None
        for item in rows:
            native = item["id"]
            if native not in MODELS:
                chat.append(item)
                continue
            context = item.get("max_model_len")
            if type(context) is not int or context <= 0:
                raise ValueError("hetzner: missing model context")
            if native == EMBEDDING:
                if embedding_context is not None:
                    raise ValueError("hetzner: duplicate embedding model")
                embedding_context = context
                continue
            chat.append({"id": native, "name": native.split("/")[-1], "context_length": context})
        result = super()._price_rows(api_key, catalog_url, chat)
        mid = MODELS[EMBEDDING]
        if embedding_context is not None and self._embedding_price is not None:
            result.price_index_model_ids = frozenset(result.prices)
            result.prices[mid] = self._embedding_price
            self.discovered_rows[mid] = {
                "id": mid, "upstream_id": EMBEDDING, "display_name": "BGE M3",
                "model_type": "embedding", "endpoints": ["embeddings"],
                "input_modalities": ["text"], "output_modalities": ["embeddings"],
                "context_length": embedding_context,
            }
            if mid not in self.spec.operator_hold_reasons and models_requiring_canary(self.manifest_path, {mid}):
                apply_canary_results(self.discovered_rows, checked_model_ids={mid},
                                     healthy_model_ids={mid} if _probe_embedding(api_key) else set())
        return result


CATALOG = HetznerCatalog(DirectOpenAIProviderSpec(
    slug=SLUG, base_url=BASE_URL, api_key_env="HETZNER_API_KEY", explicit_model_map=MODELS,
    pricing_source_url=PRICING_URL, canary_max_tokens=256, canary_expected_content="PONG",
    canary_prompt="Reply with only PONG.", canary_require_usage=True,
    canary_require_message=True, canary_require_model_match=True,
), manifest_path=MANIFEST_PATH)
UPSTREAM_ID_MAP = CATALOG.upstream_id_map
fetch = CATALOG.fetch
write_provider_manifest = CATALOG.write_provider_manifest
