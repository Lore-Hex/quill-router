"""Sail Research's authenticated model list, which has each service tier's prices."""

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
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
# Sail's default service tier. In the others a request can wait for minutes or an
# hour before it starts, so an ordinary one is never billed at their discount.
TIER = "asap"


def _micro_per_m(prices: dict[str, Any], axis: str, *, native_id: str) -> int:
    value = prices.get(axis)
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        amount = Decimal("NaN")
    if not amount.is_finite() or amount < 0:
        raise RuntimeError(f"sail-research: malformed {axis} price for {native_id}")
    return int((amount * 1_000_000).to_integral_value(ROUND_HALF_UP))


def row_prices(rows: list[dict[str, Any]]) -> dict[str, ModelPrice]:
    """Each model's price of the default tier. One without that tier has none here."""
    prices: dict[str, ModelPrice] = {}
    for row in rows:
        native_id = str(row.get("id") or "")
        tiers = row.get("pricing_usd_per_million_tokens")
        if tiers is None:
            continue
        price = tiers.get(TIER) if isinstance(tiers, dict) else tiers
        if price is None:
            continue
        if not isinstance(price, dict):
            raise RuntimeError(f"sail-research: malformed prices for {native_id}")
        model_id = CATALOG.model_id(native_id)
        if model_id is None:
            continue
        read = ModelPrice(
            _micro_per_m(price, "input", native_id=native_id),
            _micro_per_m(price, "output", native_id=native_id),
            prompt_cached_micro_per_m=_micro_per_m(price, "cached_input", native_id=native_id),
        )
        if prices.setdefault(model_id, read) != read:
            raise RuntimeError(f"sail-research: conflicting prices for {model_id}")
    return prices


class SailCatalog(DirectOpenAIProvider):
    _prices: dict[str, ModelPrice]

    def _price_rows(
        self, api_key: str, catalog_url: str, rows: list[dict[str, Any]],
    ) -> ProviderPricingResult:
        self._prices = row_prices(rows)
        if not self._prices:
            raise RuntimeError(f"sail-research: the model list has no {TIER} price")
        return super()._price_rows(api_key, catalog_url, rows)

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
