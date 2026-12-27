"""LithosAI authenticated model inventory and discounted USD per-million rates."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from scripts.pricing.base import ModelPrice, ProviderPricingResult
from scripts.pricing.providers._direct_openai import DirectOpenAIProviderSpec
from scripts.pricing.providers._reviewed_catalog import ReviewedCatalog, chat_price
from trusted_router import refreshed_data
from trusted_router.provider_contracts import DEEPSEEK_FLASH_1214

SLUG = "lithosai"
MANIFEST_STALE_FALLBACK = True
BASE_URL = "https://api.lithosai.cloud/v1"
URL = BASE_URL + "/models"
PRICING_URL = "https://console.lithosai.cloud/models"
MANIFEST_PATH = refreshed_data.PROVIDER_MODELS / "lithosai.json"
# The console identifies the rolling Flash IDs as the December 14 release.
DEEPSEEK = "deepseek-ai/DeepSeek-V4.1-Flash"
GLM = "zai-org/GLM-5.3"
KIMI = "moonshotai/Kimi-K3.1-Pro"
MODELS = {
    DEEPSEEK: DEEPSEEK_FLASH_1214,
    DEEPSEEK + "-fast": DEEPSEEK_FLASH_1214 + "-fast",
    DEEPSEEK + "-ultra": DEEPSEEK_FLASH_1214 + "-ultra",
    DEEPSEEK + "-ultra-chat": DEEPSEEK_FLASH_1214 + "-ultra-chat",
    KIMI + "-ultra": "moonshotai/kimi-k3.1-pro-ultra",
    GLM: "z-ai/glm-5.3",
    GLM + "-Flash": "z-ai/glm-5.3-flash",
    GLM + "-Flash-ultra": "z-ai/glm-5.3-flash-ultra",
    GLM + "-Flash-ultra-chat": "z-ai/glm-5.3-flash-ultra-chat",
    GLM + "-ultra-chat": "z-ai/glm-5.3-ultra-chat",
}
# LithosAI states its rates in one place: the model cards of its signed-in
# console. The public page (www.lithosai.com/pricing) returned 404 from
# 2026-12-20, the docs send readers to the console, and /v1/models carries no
# rate. So these are typed in by hand from the console, all ten checked on
# 2026-12-26 (current rates, not the crossed-out list prices), and they stop
# being sold at _CONSOLE_REVIEW_BY unless somebody checks them again and moves
# the date. If /v1/models starts to state rates, ReviewedCatalog refuses the
# list ("unexpected API tariff"): read them from there then.
# USD per million tokens: input, output, cached input.
_CONSOLE_RATES = {
    DEEPSEEK: ("0.15", "0.60", "0.003"),
    DEEPSEEK + "-fast": ("0.25", "1.00", "0.005"),
    DEEPSEEK + "-ultra": ("0.35", "1.40", "0.007"),
    DEEPSEEK + "-ultra-chat": ("1.05", "4.20", "0.021"),
    KIMI + "-ultra": ("6.00", "30.00", "0.30"),
    GLM: ("1.05", "3.30", "0.195"),
    GLM + "-Flash": ("0.15", "0.50", "0.03"),
    GLM + "-Flash-ultra": ("0.30", "1.00", "0.06"),
    GLM + "-Flash-ultra-chat": ("0.90", "3.00", "0.18"),
    GLM + "-ultra-chat": ("3.15", "9.90", "0.585"),
}
_CONSOLE_REVIEW_BY = datetime(2027, 1, 9, tzinfo=UTC)


def console_prices(now: datetime) -> dict[str, ModelPrice]:
    if now >= _CONSOLE_REVIEW_BY:
        raise RuntimeError(f"lithosai: check the rates at {PRICING_URL} again and move _CONSOLE_REVIEW_BY")
    return {MODELS[native]: chat_price(*rates) for native, rates in _CONSOLE_RATES.items()}


def _normalize(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {"id": row["id"], "name": row["id"].split("/")[-1], "context_length": 1_048_576}
        for row in rows
    ]


class LithosCatalog(ReviewedCatalog):
    def _joined_prices(self) -> dict[str, ModelPrice]:
        return console_prices(datetime.now(UTC))

    def _price_reviewed_rows(
        self, api_key: str, catalog_url: str, rows: list[dict[str, Any]],
    ) -> ProviderPricingResult:
        result = super()._price_reviewed_rows(api_key, catalog_url, rows)
        for mid, row in self.discovered_rows.items():
            if mid in result.prices:
                row["pricing_valid_until"] = _CONSOLE_REVIEW_BY.isoformat()
                row["pricing_source"] = PRICING_URL
        return result


CATALOG = LithosCatalog(DirectOpenAIProviderSpec(
    slug=SLUG, base_url=BASE_URL, api_key_env="LITHOS_API_KEY", explicit_model_map=MODELS,
    pricing_source_url=PRICING_URL, normalize_rows=_normalize,
    canary_max_tokens=256, canary_expected_content="PONG", canary_require_message=True,
    canary_prompt="Reply with only PONG.", canary_require_usage=True, canary_require_model_match=True,
), manifest_path=MANIFEST_PATH)
UPSTREAM_ID_MAP = CATALOG.upstream_id_map
fetch = CATALOG.fetch
write_provider_manifest = CATALOG.write_provider_manifest
