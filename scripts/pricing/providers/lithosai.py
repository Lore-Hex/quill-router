"""LithosAI authenticated model inventory and discounted USD per-million rates."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bs4 import BeautifulSoup

from scripts.pricing.base import ModelPrice, ProviderPricingResult, fetch_html
from scripts.pricing.providers._direct_openai import DirectOpenAIProviderSpec
from scripts.pricing.providers._reviewed_catalog import ReviewedCatalog, chat_price
from trusted_router.provider_contracts import DEEPSEEK_FLASH_1214

SLUG = "lithosai"
MANIFEST_STALE_FALLBACK = True
BASE_URL = "https://api.lithosai.cloud/v1"
URL = BASE_URL + "/models"
PRICING_URL = "https://www.lithosai.com/pricing"
MANIFEST_PATH = Path(__file__).resolve().parents[3] / "src/trusted_router/data/provider_models/lithosai.json"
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
_FAMILIES = {
    "DeepSeek V4.1 Flash": DEEPSEEK,
    "GLM-5.3": GLM,
    "GLM-5.3-Flash": GLM + "-Flash",
    "Kimi K3.1 Pro": KIMI,
}
# https://console.lithosai.cloud/models, checked 2026-12-16 and 2026-12-21. Neither /models
# nor the public pricing table lists Ultra Chat rates. Never derive from Ultra.
_CONSOLE_RATES = {
    DEEPSEEK + "-ultra-chat": ("1.05", "4.20", "0.021"),
    GLM + "-Flash-ultra-chat": ("0.90", "3.00", "0.18"),
    GLM + "-ultra-chat": ("3.15", "9.90", "0.585"),
}
_CONSOLE_REVIEW_BY = datetime(2026, 12, 30, tzinfo=UTC)


def parse_prices(html: str, now: datetime) -> tuple[dict[str, ModelPrice], set[str]]:
    page = BeautifulSoup(html, "html.parser")
    for old in page.select("s, del"):
        old.decompose()
    prices: dict[str, ModelPrice] = {}
    for panel in page.select('[role="tabpanel"]'):
        title = panel.find("h2")
        if title is None:
            continue
        heading = title.get_text(" ", strip=True)
        suffix = " pricing per 1M tokens"
        family = _FAMILIES.get(heading.removesuffix(suffix))
        if not family or not heading.endswith(suffix):
            continue
        text = " ".join(panel.stripped_strings)
        tiers = list(re.finditer(r"\b(Ultra Chat|Ultra|Fast|Base)\b", text))
        for i, match in enumerate(tiers):
            tier = match[1]
            key = family + ("" if tier == "Base" else "-" + tier.lower().replace(" ", "-"))
            if key not in MODELS:
                continue
            card = text[match.end():tiers[i + 1].start() if i + 1 < len(tiers) else None]
            rates = re.findall(r"\$\s*([0-9.]+)\s*/\s*1M\s+(output|input|cached)\b", card)
            by_kind = {kind: value for value, kind in rates}
            if len(rates) != 3 or len(by_kind) != 3 or MODELS[key] in prices:
                raise ValueError(f"lithosai: ambiguous pricing for {key}")
            prices[MODELS[key]] = chat_price(by_kind["input"], by_kind["output"], by_kind["cached"])
    if set(MODELS.values()) - {MODELS[k] for k in _CONSOLE_RATES} - prices.keys():
        raise ValueError("lithosai: incomplete public price table")
    console_only: set[str] = set()
    if now < _CONSOLE_REVIEW_BY:
        for native, rates_from_console in _CONSOLE_RATES.items():
            if MODELS[native] not in prices:
                console_only.add(MODELS[native])
                prices[MODELS[native]] = chat_price(*rates_from_console)
    return prices, console_only


def _normalize(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {"id": row["id"], "name": row["id"].split("/")[-1], "context_length": 1_048_576}
        for row in rows
    ]


class LithosCatalog(ReviewedCatalog):
    def _joined_prices(self) -> dict[str, ModelPrice]:
        prices, self.console_only = parse_prices(fetch_html(PRICING_URL), datetime.now(UTC))
        return prices

    def _price_reviewed_rows(
        self, api_key: str, catalog_url: str, rows: list[dict[str, Any]],
    ) -> ProviderPricingResult:
        result = super()._price_reviewed_rows(api_key, catalog_url, rows)
        for mid, row in self.discovered_rows.items():
            if mid in self.console_only:
                row["pricing_valid_until"] = _CONSOLE_REVIEW_BY.isoformat()
                row["pricing_source"] = "https://console.lithosai.cloud/models"
            elif mid in result.prices:
                row["pricing_valid_until"] = None
                row["pricing_source"] = PRICING_URL
        return result


CATALOG = LithosCatalog(DirectOpenAIProviderSpec(
    slug=SLUG, base_url=BASE_URL, api_key_env="LITHOS_API_KEY", explicit_model_map=MODELS,
    pricing_source_url=PRICING_URL, normalize_rows=_normalize,
    reviewed_unpriced_model_ids=frozenset(MODELS[k] for k in _CONSOLE_RATES),
    canary_max_tokens=256, canary_expected_content="PONG", canary_require_message=True,
    canary_prompt="Reply with only PONG.", canary_require_usage=True, canary_require_model_match=True,
), manifest_path=MANIFEST_PATH)
UPSTREAM_ID_MAP = CATALOG.upstream_id_map
fetch = CATALOG.fetch
write_provider_manifest = CATALOG.write_provider_manifest
