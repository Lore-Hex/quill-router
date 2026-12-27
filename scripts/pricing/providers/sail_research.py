"""Sail Research's authenticated model list, which has each service tier's prices."""

import json
import re
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from scripts.pricing.base import (
    MAX_PRICE_MICRO_PER_M,
    ModelPrice,
    ProviderPricingResult,
    fetch_json,
)
from scripts.pricing.manifest import refresh_refused
from scripts.pricing.model_ids import canonicalize_native_model_id
from scripts.pricing.openai_catalog import _supports_text_output
from scripts.pricing.providers._direct_openai import DirectOpenAIProvider, DirectOpenAIProviderSpec
from trusted_router import refreshed_data
from trusted_router.catalog_aliases import MODEL_LISTING_ALIASES
from trusted_router.model_aliases import canonical_router_model_id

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
# The same by any spelling of the publisher's name that we know.
_MODELS = {canonicalize_native_model_id(native_id): model_id for native_id, model_id in EXPLICIT_MODEL_MAP.items()}
# Sail's default service tier, and the slowest one, which some models have alone.
# In the others a request can wait for minutes or an hour before it starts, so an
# ordinary one is never billed at their discount.
TIER = "asap"
SLOWEST_TIER = "flex"
_NUMBER = re.compile(r"[0-9]+(\.[0-9]+)?([eE]-[0-9]+)?")
_KIND = re.compile(r"[A-Za-z][A-Za-z0-9_-]*")
# Of any other name our rule for names would leave something out, which may be
# what tells the model from another one.
_WORDS = "[A-Za-z0-9]+(?:[._-][A-Za-z0-9]+)*"
_NAME = re.compile(f"(?:{_WORDS}/)?{_WORDS}")


def _model_list(api_key: str) -> list[dict[str, Any]]:
    """Each of its models by a name, and the kinds that it says it takes and gives
    as names too. Another entry could be any model that we sell, and of two that
    differ by one name nobody can say which is right.

    Sail's list has no pages, and by its API's own description no field but these
    two. Another may speak of a further page, so a person looks first, unless it
    says nothing, or that there is no more. What is wrong is said by an entry's
    place, as the refresh's log is public and a name may be ours alone."""
    payload = fetch_json(URL, extra_headers={"Authorization": f"Bearer {api_key}"}, whole=True)
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or payload.get("object") != "list":
        raise RuntimeError("sail-research: malformed model list")
    more = {name: said for name, said in payload.items() if name not in ("object", "data") and said not in (None, "", [], {})}
    if more.pop("has_more", False) is not False or more:
        raise RuntimeError("sail-research: malformed model list (it has another field)")
    named: dict[str, str] = {}
    for place, row in enumerate(rows, 1):
        native_id = row.get("id") if isinstance(row, dict) else None
        if not isinstance(native_id, str) or not native_id.strip():
            raise RuntimeError(f"sail-research: malformed model list (entry {place} has no name)")
        for kinds in (row.get("input_modalities"), row.get("output_modalities")):
            if kinds is not None and not (isinstance(kinds, list) and kinds and all(
                    isinstance(kind, str) and _KIND.fullmatch(kind) for kind in kinds)):
                raise RuntimeError(f"sail-research: malformed model list (the kinds of entry {place})")
        said = json.dumps(row, sort_keys=True)  # In which true is not 1.
        if named.setdefault(native_id, said) != said:
            raise RuntimeError(f"sail-research: malformed model list (entry {place} is another's by its name)")
    return rows


def _price(rates: object) -> ModelPrice:
    micro = []
    for axis in ("input", "cached_input", "output"):
        value = str(rates.get(axis)) if isinstance(rates, dict) else ""  # a number, or one as text
        if _NUMBER.fullmatch(value) is None:
            raise ValueError(axis)
        micro.append(int((Decimal(value) * 1_000_000).to_integral_value(ROUND_HALF_UP)))
    prompt, cached, completion = micro
    if not (0 < prompt and 0 < completion and cached <= prompt):
        raise ValueError("a rate of nothing, or a cache that costs more than none")
    if max(prompt, completion) > MAX_PRICE_MICRO_PER_M:
        raise ValueError("a rate above any that we sell")
    return ModelPrice(prompt, completion, prompt_cached_micro_per_m=cached)


def _default_price(tiers: object) -> ModelPrice | None:
    """A row's price of the default tier, or None if it has no price, or the
    slowest tier's alone. Anything else is not as we know Sail's list."""
    if not isinstance(tiers, dict):
        raise ValueError("tiers")
    offered = {tier: _price(rates) for tier, rates in tiers.items() if rates is not None and tier in (TIER, SLOWEST_TIER)}
    if TIER not in offered and any(tiers[tier] is not None for tier in tiers.keys() - offered.keys()):
        raise ValueError(TIER)
    return offered.get(TIER)


class SailCatalog(DirectOpenAIProvider):
    _prices: dict[str, ModelPrice]
    # On sale until now, and in the list without text or a price of the default tier.
    _ended: frozenset[str] = frozenset()

    def model_id(self, native_id: str) -> str | None:
        """One name of Sail's is one model of ours, in whatever case it is written,
        and so are two that were reviewed to be of one model, or that a customer's
        request may have for one."""
        model_id = super().model_id(native_id) if _NAME.fullmatch(native_id) else None
        model_id = _MODELS.get(model_id, model_id)
        return canonical_router_model_id(MODEL_LISTING_ALIASES.get(model_id, model_id)) if model_id else None

    def _price_rows(
        self, api_key: str, catalog_url: str, rows: list[dict[str, Any]],
    ) -> ProviderPricingResult:
        """One row a model goes on, with a price of the default tier, so that a
        route has the price, the name, the limits and the canary of one offer
        of text: the published one, else the list's first. A row that cannot be
        read, or whose model cannot, holds the whole list at what was published."""
        manifest = json.loads(self.manifest_path.read_text(encoding="utf-8")) if self.manifest_path.exists() else {"models": []}
        published = {row["id"]: row.get("upstream_id") for row in manifest["models"]}
        offers: dict[str, tuple[ModelPrice, dict[str, Any]]] = {}
        without = set()
        for place, row in enumerate(rows, 1):
            native_id, tiers = row["id"], row.get("pricing_usd_per_million_tokens")
            model_id = self.model_id(native_id)
            if not _supports_text_output(row):
                without.add(model_id)
                continue
            if tiers is None:
                continue
            try:
                price = _default_price(tiers)
            except ValueError as exc:
                raise RuntimeError(f"sail-research: malformed prices of entry {place} ({exc})") from exc
            if price is None:
                without.add(model_id)
                continue
            if model_id is None:
                raise RuntimeError(f"sail-research: prices for no model that we can name (entry {place})")
            if model_id in offers and offers[model_id][0] != price:
                raise RuntimeError(f"sail-research: conflicting prices for one model (entry {place})")
            if model_id not in offers or native_id == published.get(model_id):
                offers[model_id] = price, row
        if not offers:
            raise RuntimeError(f"sail-research: the model list has no {TIER} price")
        self._ended = frozenset(row["id"] for row in manifest["models"]
                                if row["id"] in without - offers.keys() and row.get("routable") is not False)
        self._prices = {model_id: price for model_id, (price, _) in offers.items()}
        self.upstream_id_map.update({model_id: row["id"] for model_id, (_, row) in offers.items()})
        return super()._price_rows(api_key, catalog_url, [row for _, row in offers.values()])

    def _joined_prices(self) -> dict[str, ModelPrice]:
        return self._prices

    def _operator_holds(self, prices: dict[str, ModelPrice]) -> dict[str, str]:
        """A model that the list has without our tier, or without text, leaves sale at
        once. One that the list has without a price, or does not have, does at the
        second such list, as anywhere."""
        return {**dict.fromkeys(self._ended, "delisted-upstream"), **super()._operator_holds(prices)}

    def write_provider_manifest(self, result: ProviderPricingResult, **kwargs: Any) -> list[str]:
        """A manifest kept as it was has none of what this refresh's tests
        showed, so its prices do not go out either."""
        notes = super().write_provider_manifest(result, **kwargs)
        if refresh_refused(notes):
            raise RuntimeError("sail-research: the manifest was kept, and its prices with it")
        return notes


CATALOG = SailCatalog(
    DirectOpenAIProviderSpec(
        slug=SLUG,
        base_url=BASE_URL,
        api_key_env="SAIL_RESEARCH_API_KEY",
        catalog_loader=_model_list,
        explicit_model_map=EXPLICIT_MODEL_MAP,
        expected_models=("z-ai/glm-5.2", "deepseek/deepseek-v4-flash-0731"),
        pricing_source_url=URL,
        canary_max_tokens=64,
        canary_renamed=True,
    ),
    manifest_path=MANIFEST_PATH,
)
UPSTREAM_ID_MAP = CATALOG.upstream_id_map
fetch = CATALOG.fetch
write_provider_manifest = CATALOG.write_provider_manifest
