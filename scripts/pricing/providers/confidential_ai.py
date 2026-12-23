"""Confidential.ai live catalog joined to its public token-price table."""

from __future__ import annotations

import re
from decimal import Decimal
from pathlib import Path

from bs4 import BeautifulSoup

from scripts.pricing.base import ModelPrice, fetch_html, fetch_json
from scripts.pricing.model_ids import canonicalize_unqualified_model_id
from scripts.pricing.providers._direct_openai import DirectOpenAIProvider, DirectOpenAIProviderSpec
from trusted_router.provider_contracts import CONFIDENTIAL_AI_RETIRED_MODEL_IDS

SLUG = "confidential-ai"
BASE_URL = "https://api.confidential.ai/v1"
URL = f"{BASE_URL}/models"
OFFERS_URL = f"{BASE_URL}/provider/models"
FLASH_1214 = "deepseek/deepseek-v4.1-flash-1214"
NATIVE_1214 = "deepseek-ai/DeepSeek-V4.1-Flash-1214"
PRICING_URL = "https://confidential.ai/pricing"
MANIFEST_PATH = (
    Path(__file__).resolve().parents[3]
    / "src/trusted_router/data/provider_models/confidential-ai.json"
)
MANIFEST_STALE_FALLBACK = True
EXPLICIT_MODEL_MAP = {
    "MiniMaxAI/MiniMax-M3-MXFP8": "minimax/minimax-m3",
    NATIVE_1214: FLASH_1214,
}


def _token_price(text: str) -> int:
    if re.fullmatch(r"\$[0-9]+(?:\.[0-9]{1,6})?", text) is None:
        raise RuntimeError(f"confidential-ai: invalid USD/M token price {text!r}")
    return int(Decimal(text[1:]) * 1_000_000)


def _published_prices(html: str) -> dict[str, ModelPrice]:
    headers_required = {
        "model",
        "input (per 1m tokens)",
        "input cached (per 1m tokens)",
        "output (per 1m tokens)",
    }
    prices: dict[str, ModelPrice] = {}
    for table in BeautifulSoup(html, "html.parser").find_all("table"):
        headers = [
            " ".join(c.get_text(" ", strip=True).casefold().split()) for c in table.find_all("th")
        ]
        if not headers_required.issubset(headers):
            continue
        if len(headers) != len(set(headers)):
            raise RuntimeError("confidential-ai: duplicate token-price column")
        for tr in table.find_all("tr"):
            cells = tr.find_all("td")
            if not cells:
                continue
            if len(cells) != len(headers):
                raise RuntimeError("confidential-ai: malformed token-price row")
            row = dict(zip(headers, (c.get_text(" ", strip=True) for c in cells), strict=True))
            model_id = canonicalize_unqualified_model_id("-".join(row["model"].split()))
            if model_id is None:
                raise RuntimeError(f"confidential-ai: unknown pricing model {row['model']!r}")
            cached = _token_price(row["input cached (per 1m tokens)"])
            price = ModelPrice(
                _token_price(row["input (per 1m tokens)"]),
                _token_price(row["output (per 1m tokens)"]),
                prompt_cached_micro_per_m=cached,
            )
            if (
                price.prompt_micro_per_m <= 0
                or price.completion_micro_per_m <= 0
                or cached > price.prompt_micro_per_m
            ):
                raise RuntimeError(f"confidential-ai: invalid token prices for {model_id}")
            if model_id in prices and prices[model_id] != price:
                raise RuntimeError(f"confidential-ai: conflicting token prices for {model_id}")
            prices[model_id] = price
    if not prices:
        raise RuntimeError("confidential-ai: token-price table missing or empty")
    # The API reference identifies this exact release under the public Flash
    # price. Do not silently apply its rate to future dated releases.
    source = prices.get("deepseek/deepseek-v4-flash")
    target = "deepseek/deepseek-v4-flash-0731"
    if source is not None:
        prices.setdefault(target, source)
    # The provider's SDK guide names this exact release for its V4.1 tariff.
    # Keep the dated identity; never apply this price to arbitrary future IDs.
    # https://confidential.ai/docs/inference-api/how-to/openai-sdk
    source = prices.get("deepseek/deepseek-v4.1-flash")
    if source is not None:
        prices.setdefault("deepseek/deepseek-v4.1-flash-1017", source)
    return prices


def _flash_offer(payload: object) -> ModelPrice | None:
    """The provider publishes priced offers before they can serve requests."""
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise RuntimeError("confidential-ai: missing provider offers")
    offers = [
        row for row in payload["data"]
        if isinstance(row, dict) and row.get("id") == NATIVE_1214
        and row.get("service_tier") is None
    ]
    if not offers:
        return None
    if len(offers) != 1 or offers[0].get("hugging_face_id") != NATIVE_1214:
        raise RuntimeError("confidential-ai: ambiguous Flash 1214 offer")
    offer = offers[0]
    if offer.get("is_ready") is not True:
        return None
    rates: dict[str, int] = {}
    for field, expected in (
        ("input_modalities", {"prompt", "cached_prompt"}),
        ("output_modalities", {"completion"}),
    ):
        text = [m for m in offer[field] if m["type"] == "text"]
        if len(text) != 1 or (field == "output_modalities" and text[0].get("streaming") is not True):
            raise RuntimeError("confidential-ai: expected streaming text offer")
        for item in text[0]["pricing"]:
            kind, cost = item["type"], item["cost_usd"]
            if (
                kind not in expected or kind in rates or item.get("unit") != "token"
                or not isinstance(cost, str) or not re.fullmatch(r"[0-9]+(?:\.[0-9]{1,12})?", cost)
            ):
                raise RuntimeError("confidential-ai: invalid Flash 1214 tariff")
            rates[kind] = int(Decimal(cost).scaleb(12))
        if not expected.issubset(rates):
            raise RuntimeError("confidential-ai: incomplete Flash 1214 tariff")
    if rates["completion"] <= 0 or rates["prompt"] <= 0 or rates["cached_prompt"] > rates["prompt"]:
        raise RuntimeError("confidential-ai: invalid Flash 1214 rates")
    return ModelPrice(
        rates["prompt"], rates["completion"], prompt_cached_micro_per_m=rates["cached_prompt"],
    )


def _load_prices() -> dict[str, ModelPrice]:
    prices = _published_prices(fetch_html(PRICING_URL))
    # Neither the family tariff nor a dated HTML row establishes readiness.
    prices.pop(FLASH_1214, None)
    offer = _flash_offer(fetch_json(OFFERS_URL))
    if offer is not None:
        prices[FLASH_1214] = offer
    return prices


CATALOG = DirectOpenAIProvider(
    DirectOpenAIProviderSpec(
        slug=SLUG,
        base_url=BASE_URL,
        api_key_env="CONFIDENTIAL_AI_API_KEY",
        explicit_model_map=EXPLICIT_MODEL_MAP,
        price_loader=_load_prices,
        pricing_source_url=PRICING_URL,
        reviewed_unpriced_model_ids=frozenset({"minimax/minimax-m3"}),
        operator_hold_reasons={
            **dict.fromkeys(CONFIDENTIAL_AI_RETIRED_MODEL_IDS, "provider-model-retired"),
            # Lift only after attested gateway deployment and exact-model probes.
            FLASH_1214: "provider-route-unavailable",
        },
        confirmed_disabled_model_ids=CONFIDENTIAL_AI_RETIRED_MODEL_IDS,
        canary_max_tokens=512,
        canary_expected_content="PONG",
        canary_extra_body={"temperature": 0},
    ),
    manifest_path=MANIFEST_PATH,
)
UPSTREAM_ID_MAP = CATALOG.upstream_id_map
fetch = CATALOG.fetch
write_provider_manifest = CATALOG.write_provider_manifest
