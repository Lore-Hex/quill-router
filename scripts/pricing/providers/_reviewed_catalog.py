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

    def _is_ignored_native(self, native_id: str) -> bool:
        return native_id in self.aliases

    def model_id(self, native_id: str) -> str | None:
        value = native_id.strip()
        if not value:
            return None
        if value not in self.aliases and self._is_ignored_native(value):
            return None
        return super().model_id(self.aliases.get(value, value))

    def _price_reviewed_rows(
        self, api_key: str, catalog_url: str, rows: list[dict[str, Any]],
    ) -> ProviderPricingResult:
        return super()._price_rows(api_key, catalog_url, rows)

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
        unknown = {
            name for name in inventory
            if name not in known and not self._is_ignored_native(name)
        }
        reviewed = [row for name, row in inventory.items() if name in known]
        # Neither /models currently specifies billing units. A new tariff
        # contract needs validation before a separate table can be used.
        if any({"pricing", "tariffs", "price", "prices"} & row.keys() for row in reviewed):
            raise ValueError(f"{self.spec.slug}: unexpected API tariff; review price source")
        # Persist discovery, but never infer modality, price or gateway support
        # from a new name. The manifest writer preserves this non-routable hold.
        pattern = (
            r"(?:[A-Za-z0-9][A-Za-z0-9_.-]{0,95}/)?[A-Za-z0-9][A-Za-z0-9_.-]{0,159}"
            if self.spec.namespace_unqualified
            else r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}/[A-Za-z0-9][A-Za-z0-9_.-]{0,159}"
        )
        pending: dict[str, dict[str, Any]] = {}
        for name in sorted(unknown):
            if not re.fullmatch(pattern, name):
                continue
            mid = self.model_id(name)
            if not mid or mid in known.values() or mid in pending:
                raise ValueError(f"{self.spec.slug}: ambiguous new native model ID")
            pending[mid] = {
                "id": mid, "upstream_id": name, "routable": False,
                "routable_reason": "awaiting-price", "endpoints": [],
                "input_modalities": [], "output_modalities": [],
            }
        result = self._price_reviewed_rows(api_key, catalog_url, reviewed)
        self.discovered_rows.update(pending)
        if unknown:
            result.notes.append(f"{len(unknown)} new native model ID(s) need review")
        return result
