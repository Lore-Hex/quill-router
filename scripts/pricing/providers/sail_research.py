"""Sail Research's authenticated model list, which has each service tier's prices."""

import re
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from scripts.pricing.base import ModelPrice, ProviderPricingResult
from scripts.pricing.providers._direct_openai import DirectOpenAIProvider, DirectOpenAIProviderSpec
from trusted_router import refreshed_data

SLUG = "sail-research"
BASE_URL = "https://api.sailresearch.com/v1"
URL = f"{BASE_URL}/models"
MANIFEST_PATH = refreshed_data.PROVIDER_MODELS / "sail-research.json"
MANIFEST_STALE_FALLBACK = True
EXPLICIT_MODEL_MAP = {
    "zai-org/GLM-5.2-FP8": "z-ai/glm-5.2",
    "deepseek/deepseek-v4-flash-0731": "deepseek/deepseek-v4-flash-0731",
    "moonshotai/Kimi-K2.6": "moonshotai/kimi-k2.6",
    "openai/gpt-oss-120b": "openai/gpt-oss-120b",
    "google/gemma-4-31B-it": "google/gemma-4-31b-it",
    "nvidia/Gemma-4-31B-IT-NVFP4": "google/gemma-4-31b-it-nvfp4",
}
# Sail's default service tier, and the slowest one, which some models have alone.
# In the others a request can wait for minutes or an hour before it starts, so an
# ordinary one is never billed at their discount.
TIER = "asap"
SLOWEST_TIER = "flex"
_NUMBER = re.compile(r"[0-9]+(\.[0-9]+)?([eE]-[0-9]+)?")


def _micro_per_m(price: dict[str, Any], axis: str) -> int:
    value = str(price.get(axis))  # a number, or one as text
    if _NUMBER.fullmatch(value) is None:
        raise ValueError(axis)
    return int((Decimal(value) * 1_000_000).to_integral_value(ROUND_HALF_UP))


def _default_price(tiers: object) -> ModelPrice | None:
    """A row's price of the default tier, or None if it has no price, or the
    slowest tier's alone. Anything else is not as we know Sail's list."""
    if tiers is None:
        return None
    if not isinstance(tiers, dict):
        raise ValueError("tiers")
    offered = {tier for tier, price in tiers.items() if price is not None}
    if offered <= {SLOWEST_TIER} and all(isinstance(tiers[tier], dict) for tier in offered):
        return None
    price = tiers.get(TIER)
    if not isinstance(price, dict):
        raise ValueError(TIER)
    prompt, cached, completion = (_micro_per_m(price, axis) for axis in ("input", "cached_input", "output"))
    if not (0 < prompt and 0 < completion and cached <= prompt):
        raise ValueError("a rate of nothing, or a cache that costs more than none")
    return ModelPrice(prompt, completion, prompt_cached_micro_per_m=cached)


class SailCatalog(DirectOpenAIProvider):
    _prices: dict[str, ModelPrice]

    def _price_rows(
        self, api_key: str, catalog_url: str, rows: list[dict[str, Any]],
    ) -> ProviderPricingResult:
        """Only the rows with a price of the default tier go on, so a route has the
        price, the upstream ID and the limits of one row. A row that cannot be
        read holds the whole list at what was published."""
        prices: dict[str, ModelPrice] = {}
        offered = []
        for row in rows:
            native_id = str(row.get("id") or "")
            model_id = self.model_id(native_id)
            if model_id is None:
                continue
            try:
                price = _default_price(row.get("pricing_usd_per_million_tokens"))
            except ValueError as exc:
                raise RuntimeError(f"sail-research: malformed prices for {native_id} ({exc})") from exc
            if price is None:
                continue
            if prices.setdefault(model_id, price) != price:
                raise RuntimeError(f"sail-research: conflicting prices for {model_id}")
            offered.append(row)
        if not prices:
            raise RuntimeError(f"sail-research: the model list has no {TIER} price")
        self._prices = prices
        return super()._price_rows(api_key, catalog_url, offered)

    def _joined_prices(self) -> dict[str, ModelPrice]:
        return self._prices


CATALOG = SailCatalog(
    DirectOpenAIProviderSpec(
        slug=SLUG,
        base_url=BASE_URL,
        api_key_env="SAIL_RESEARCH_API_KEY",
        explicit_model_map=EXPLICIT_MODEL_MAP,
        expected_models=("z-ai/glm-5.2", "deepseek/deepseek-v4-flash-0731"),
        pricing_source_url=URL,
        canary_max_tokens=64,
    ),
    manifest_path=MANIFEST_PATH,
)
UPSTREAM_ID_MAP = CATALOG.upstream_id_map
fetch = CATALOG.fetch
write_provider_manifest = CATALOG.write_provider_manifest
