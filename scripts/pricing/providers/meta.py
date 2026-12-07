"""Direct Meta Standard-tier discovery and first-party pricing.

Contributor models allow training on customer content and are never admitted.
Non-chat model families require their own meters and adapters.
"""

from __future__ import annotations

import re
from decimal import Decimal
from pathlib import Path
from typing import Any

from bs4 import BeautifulSoup, Tag

from scripts.pricing.base import ModelPrice, PriceTier, fetch_html
from scripts.pricing.providers._direct_openai import DirectOpenAIProvider, DirectOpenAIProviderSpec

SLUG = "meta"
BASE_URL = "https://api.meta.ai/v1"
URL = f"{BASE_URL}/models"
PRICING_URL = "https://dev.meta.ai/docs/pricing-rate-limits"
MANIFEST_PATH = Path(__file__).resolve().parents[3] / "src/trusted_router/data/provider_models/meta.json"
MANIFEST_STALE_FALLBACK = True
MODEL_ID = "meta/muse-spark-1.1"
EXPLICIT_MODEL_MAP = {f"muse-spark-{version}": f"meta/muse-spark-{version}" for version in ("1.1", "1.2", "1.3")}
EXPECTED_MODELS = list(EXPLICIT_MODEL_MAP.values())
SPARK_NATIVE_IDS = frozenset(EXPLICIT_MODEL_MAP)
EXPLICIT_MODEL_MAP.update({"muse-wonder-1.0": "meta/muse-wonder", "muse-ember-1.0": "meta/muse-ember"})


def _price_section(heading: Tag) -> tuple[str, Tag]:
    section: list[Tag] = []
    for node in heading.next_siblings:
        if isinstance(node, Tag):
            if node.name in {"h2", "h3"}:
                break
            section.append(node)
    text = " ".join(node.get_text(" ", strip=True) for node in section)
    tables = [table for node in section for table in ([node] if node.name == "table" else node.find_all("table"))]
    if len(tables) != 1:
        raise RuntimeError("meta: ambiguous Standard-tier price table")
    return text, tables[0]


def _tier(table: Tag, columns: set[str], price_heading: str, ceiling: int | None = None) -> PriceTier:
    headers = [cell.get_text(" ", strip=True) for cell in table.find_all("th")]
    expected_headers = {"Usage", *columns}
    if len(headers) != len(expected_headers) or set(headers) != expected_headers:
        raise RuntimeError("meta: missing or ambiguous per-million Standard pricing column")
    price_column = headers.index(price_heading)
    usage_column = headers.index("Usage")
    amounts: dict[str, int] = {}
    for row in table.find_all("tr"):
        cells = row.find_all("td")
        if not cells:
            continue
        if len(cells) != len(headers):
            raise RuntimeError("meta: unexpected price row")
        label = cells[usage_column].get_text(" ", strip=True)
        raw = cells[price_column].get_text(" ", strip=True)
        if label not in {"Cached input", "Input", "Output"} or label in amounts or not re.fullmatch(r"\$\d+(?:\.\d+)?", raw):
            raise RuntimeError("meta: malformed Standard-tier price")
        amount = Decimal(raw[1:]) * 1_000_000
        if amount <= 0 or amount != amount.to_integral_value():
            raise RuntimeError("meta: invalid price precision or amount")
        amounts[label] = int(amount)
    if set(amounts) != {"Cached input", "Input", "Output"} or amounts["Cached input"] > amounts["Input"]:
        raise RuntimeError("meta: incomplete or invalid Standard-tier rates")
    return PriceTier(ceiling, amounts["Input"], amounts["Output"], amounts["Cached input"])


def _parse_prices(html: str) -> dict[str, ModelPrice]:
    soup = BeautifulSoup(html, "html.parser")
    headings = soup.find_all(["h2", "h3"])
    sparks = [h for h in headings if h.get_text(" ", strip=True) in {"Standard tier", "Muse Spark"}]
    if len(sparks) != 1:
        raise RuntimeError("meta: ambiguous Standard-tier pricing section")
    text, table = _price_section(sparks[0])
    ids = set(re.findall(r"\bmuse-spark-\d+\.\d+(?:-[a-z]+)?\b", text))
    legacy = sparks[0].get_text(" ", strip=True) == "Standard tier"
    if not SPARK_NATIVE_IDS <= ids or (legacy and any("contributor" in name for name in ids)):
        raise RuntimeError("meta: unexpected Standard-tier model list")
    standard = "Standard mode (per 1M tokens)"
    standard_columns = {standard, "Contributor mode (per 1M tokens)"}
    flat = "Price per 1M tokens"
    spark = _tier(table, {flat} if legacy else standard_columns, flat if legacy else standard)
    prices = {EXPLICIT_MODEL_MAP[native]: ModelPrice(tiers=[spark]) for native in SPARK_NATIVE_IDS}
    for title, native in (("Muse Wonder", "muse-wonder-1.0"), ("Muse Ember", "muse-ember-1.0")):
        sections = [h for h in headings if h.get_text(" ", strip=True) == title]
        if not sections:
            continue  # Never fill a missing model price with its sibling's rate.
        if len(sections) != 1:
            raise RuntimeError("meta: ambiguous model pricing section")
        text, table = _price_section(sections[0])
        if not re.search(r"(?<![\w.-])"+re.escape(native)+r"(?![\w.-])", text):
            raise RuntimeError("meta: missing reviewed model ID")
        if title == "Muse Wonder":
            tiers = [_tier(table, standard_columns, standard)]
        else:
            short = "Up to 200K input tokens (per 1M tokens)"
            long = "Over 200K input tokens (per 1M tokens)"
            tiers = [_tier(table, {short, long}, short, 200_000), _tier(table, {short, long}, long)]
        prices[EXPLICIT_MODEL_MAP[native]] = ModelPrice(tiers=tiers)
    return prices


def _normalize_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    # /models only returns IDs. Context/modalities are documented in /docs/models.
    # Advertise only the text/image input supported by our chat adapter.
    return [{**row, "context_length": 1_048_576, "input_modalities": ["text", "image"], "output_modalities": ["text"]} for row in rows if row.get("id") in EXPLICIT_MODEL_MAP]


CATALOG = DirectOpenAIProvider(
    DirectOpenAIProviderSpec(
        slug=SLUG, base_url=BASE_URL, api_key_env="META_API_KEY",
        explicit_model_map=EXPLICIT_MODEL_MAP,
        model_id_resolver=EXPLICIT_MODEL_MAP.get,
        expected_models=tuple(EXPECTED_MODELS),
        price_loader=lambda: _parse_prices(fetch_html(PRICING_URL)),
        pricing_source_url=PRICING_URL, normalize_rows=_normalize_rows,
        canary_max_tokens=512, canary_expected_content="PONG",
        canary_require_usage=True, canary_require_message=True,
        canary_require_model_match=True, canary_require_visible_content=True,
        canary_extra_body={"reasoning_effort": "minimal"},
    ), manifest_path=MANIFEST_PATH,
)
UPSTREAM_ID_MAP = CATALOG.upstream_id_map
fetch = CATALOG.fetch
write_provider_manifest = CATALOG.write_provider_manifest
