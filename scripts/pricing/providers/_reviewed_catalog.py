"""Join authenticated OpenAI inventories with separately published USD/M rates."""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Any

from scripts.pricing.base import ModelPrice, ProviderPricingResult
from scripts.pricing.providers._direct_openai import DirectOpenAIProvider


def usd_per_million(value: object) -> int:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,5}(?:\.[0-9]{1,6})?", value):
        raise ValueError("expected an exact USD per million token rate")
    micro = int(Decimal(value) * 1_000_000)
    if micro <= 0:
        raise ValueError("expected a positive token rate")
    return micro


def chat_price(prompt: str, completion: str, cached: str) -> ModelPrice:
    price = usd_per_million(prompt)
    read = usd_per_million(cached)
    if read > price:
        raise ValueError("cache read exceeds regular prompt price")
    return ModelPrice(price, usd_per_million(completion), prompt_cached_micro_per_m=read)


class ReviewedCatalog(DirectOpenAIProvider):
    """Do not let unreviewed names or aliases inherit a known model's price."""

    aliases: dict[str, str] = {}

    def model_id(self, native_id: str) -> str | None:
        return super().model_id(self.aliases.get(native_id, native_id))

    def _price_rows(
        self, api_key: str, catalog_url: str, rows: list[dict[str, Any]],
    ) -> ProviderPricingResult:
        inventory: dict[str, dict[str, Any]] = {}
        for row in rows:
            name = row.get("id")
            if not isinstance(name, str) or not name or name in inventory:
                raise ValueError(f"{self.spec.slug}: invalid or duplicate model ID")
            inventory[name] = row
        known = self.spec.explicit_model_map
        unknown = inventory.keys() - known.keys() - self.aliases.keys()
        result = super()._price_rows(
            api_key, catalog_url, [row for name, row in inventory.items() if name in known],
        )
        # Alert on drift without sending inference to an unreviewed new endpoint.
        if unknown:
            result.notes.append(f"{len(unknown)} new native model ID(s) need review")
        return result
