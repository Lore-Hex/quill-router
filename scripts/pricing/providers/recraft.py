"""Recraft first-party image catalog and per-image pricing."""

from __future__ import annotations

import os
import re
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
from bs4 import BeautifulSoup

from scripts.pricing.base import ModelPrice, ProviderPricingResult, fetch_html, validate
from scripts.pricing.manifest import guard_fixed_output_prices, write_discovered_chat_manifest

SLUG = "recraft"
BASE_URL = "https://external.api.recraft.ai/v1"
URL = "https://www.recraft.ai/docs/api-reference/pricing"
MANIFEST_PATH = (
    Path(__file__).resolve().parents[3] / "src/trusted_router/data/provider_models/recraft.json"
)

MODELS = {
    "Recraft V4.1 Flash V2": ("recraft/recraft-v4.1-flash-v2", "recraftv4_1_flash_v2"),
    "Recraft V4.1 Utility Pro": ("recraft/recraftv4_1_utility_pro", "recraftv4_1_utility_pro"),
    "Recraft V4.1 Pro": ("recraft/recraftv4_1_pro", "recraftv4_1_pro"),
    "Recraft V4.1 Utility": ("recraft/recraftv4_1_utility", "recraftv4_1_utility"),
    "Recraft V4.1": ("recraft/recraftv4_1", "recraftv4_1"),
    "Recraft V4 Pro": ("recraft/recraftv4_pro", "recraftv4_pro"),
    "Recraft V4": ("recraft/recraftv4", "recraftv4"),
    "Recraft V3": ("recraft/recraftv3", "recraftv3"),
    "Recraft V2": ("recraft/recraftv2", "recraftv2"),
}
PRO_MODELS = {
    "recraft/recraftv4_1_utility_pro",
    "recraft/recraftv4_1_pro",
    "recraft/recraftv4_pro",
}
_DISCOVERED_ROWS: dict[str, dict[str, Any]] = {}
INCLUDE_IN_PRICE_INDEX = False
MANIFEST_STALE_FALLBACK = True


def _microdollars(raw: str) -> int:
    return int(Decimal(raw) * Decimal(1_000_000))


def _parse_pricing(html: str) -> dict[str, int]:
    soup = BeautifulSoup(html, "html.parser")
    sections = soup.select("h2#text-to-image-models")
    if sections:
        section = sections[0]
        unit = section.find_next_sibling()
        if (
            len(sections) != 1 or section.get_text(" ", strip=True) != "Text-to-image models"
            or unit is None or unit.get_text(" ", strip=True) != "Price per image."
            or not any(li.get_text(" ", strip=True).startswith("$1 = 1,000 units.") for li in soup.select("li"))
        ):
            raise RuntimeError("recraft: unverified per-image unit or API unit conversion")

        # December's section has one table per family. Only the exact approved
        # raster labels are interchangeable with our existing endpoint prices.
        prices: dict[str, int] = {}
        family = ""
        for tag in section.find_all_next(["h2", "h3", "table"]):
            if tag.name == "h2":
                break
            if tag.name == "h3":
                family = tag.get_text(" ", strip=True)
                continue
            if family not in {"Recraft V4.1", "Recraft V4", "Recraft V3", "Recraft V2"}:
                continue
            headers = [c.get_text(" ", strip=True) for c in tag.select("thead th")]
            if headers != ["Model", "Price", "API units"]:
                raise RuntimeError("recraft: unexpected family price columns")
            for row in tag.select("tbody tr"):
                cells = [c.get_text(" ", strip=True) for c in row.find_all("td", recursive=False)]
                if len(cells) != 3:
                    raise RuntimeError("recraft: malformed family price row")
                label, dollars, units = cells
                name = f"Recraft {label}"
                if name not in MODELS:
                    continue
                model_id, _ = MODELS[name]
                if family != f"Recraft {label.split()[0]}" or model_id in prices:
                    raise RuntimeError("recraft: ambiguous model in generation pricing")
                match = re.fullmatch(r"\$([0-9]+(?:\.[0-9]{1,6})?)", dollars)
                if not match or not re.fullmatch(r"[1-9][0-9]*", units):
                    raise RuntimeError("recraft: missing exact USD or unit price")
                amount = _microdollars(match[1])
                if amount != int(units) * 1000:
                    raise RuntimeError("recraft: USD and API units disagree")
                prices[model_id] = amount
        if set(prices) != {model_id for model_id, _ in MODELS.values()}:
            raise RuntimeError("recraft: incomplete reviewed raster price tables")
        return prices

    prices = {}
    # October's table splits raster/vector and Pro pricing into named columns.
    # Match only known model identities; editing/tool prices are different fees.
    families = {
        "V4.1 and V4.1 Utility": ("Recraft V4.1", "Recraft V4.1 Utility"),
        "V4": ("Recraft V4",), "V3": ("Recraft V3",), "V2": ("Recraft V2",),
    }
    for table in soup.select("table"):
        headers = [cell.get_text(" ", strip=True) for cell in table.select("thead th")]
        if not {"Model", "Raster", "Pro raster (2K)"}.issubset(headers):
            continue
        if len(set(headers)) != len(headers):
            raise RuntimeError("recraft: duplicate pricing columns")
        for row in table.select("tbody tr"):
            cells = [cell.get_text(" ", strip=True) for cell in row.find_all("td")]
            if len(cells) != len(headers):
                raise RuntimeError("recraft: malformed generation price row")
            fields = dict(zip(headers, cells, strict=True))
            for name in families.get(fields["Model"], ()):
                for variant, column in ((name, "Raster"), (name + " Pro", "Pro raster (2K)")):
                    if variant not in MODELS:
                        continue
                    match = re.fullmatch(r"\$([0-9]+(?:\.[0-9]+)?)", fields[column])
                    if match is None:
                        raise RuntimeError("recraft: missing exact USD raster price")
                    model_id, _ = MODELS[variant]
                    price = _microdollars(match[1])
                    if price <= 0 or (model_id in prices and prices[model_id] != price):
                        raise RuntimeError("recraft: invalid or conflicting raster price")
                    prices[model_id] = price
    for row in soup.select("tr"):
        cells = row.find_all(["td", "th"])
        if len(cells) < 2:
            continue
        description = cells[0].get_text("\n", strip=True)
        if "Raster image generation" not in description:
            continue
        match = re.search(r"\$([0-9]+(?:\.[0-9]+)?)", cells[1].get_text(" ", strip=True))
        if match is None:
            continue
        price = _microdollars(match.group(1))
        for name in MODELS:
            # Recraft groups multiple models into shared rows. Requiring a
            # line/end boundary captures every model in the row without
            # treating "Recraft V4.1" as a prefix match for its Pro/Utility
            # siblings.
            if re.search(rf"{re.escape(name)}(?=$|\n)", description):
                model_id, _ = MODELS[name]
                if model_id in prices and prices[model_id] != price:
                    raise RuntimeError("recraft: conflicting raster price")
                prices[model_id] = price
    return prices


def fetch() -> ProviderPricingResult:
    global _DISCOVERED_ROWS  # noqa: PLW0603
    key = os.environ.get("RECRAFT_API_KEY", "").strip()
    if not key:
        raise RuntimeError("recraft: RECRAFT_API_KEY is required")
    html = fetch_html(URL)
    fixed_prices = _parse_pricing(html)
    with httpx.Client(timeout=20, follow_redirects=False) as client:
        response = client.get(f"{BASE_URL}/users/me", headers={"Authorization": f"Bearer {key}"})
        response.raise_for_status()
    rows: dict[str, dict[str, Any]] = {}
    for name, (model_id, upstream_id) in MODELS.items():
        fixed = fixed_prices.get(model_id)
        if fixed is None:
            continue
        rows[model_id] = {
            "id": model_id,
            "upstream_id": upstream_id,
            "display_name": name,
            "model_type": "image",
            "input_modalities": ["text"],
            "output_modalities": ["image"],
            "endpoints": ["images"],
            "supported_features": ["image-generation"],
            "fixed_output_price_microdollars": {"2k" if model_id in PRO_MODELS else "1k": fixed},
            "routable": True,
            "status": 1,
        }
    guard_fixed_output_prices(MANIFEST_PATH, rows)
    prices = {model_id: ModelPrice(0, 0) for model_id in rows}
    errors = validate(prices, [model_id for model_id, _ in MODELS.values()], allow_all_zero=True)
    if errors:
        raise RuntimeError("; ".join(errors))
    _DISCOVERED_ROWS = rows
    return ProviderPricingResult(
        slug=SLUG,
        prices=prices,
        source="api",
        fetched_url=URL,
        include_in_price_index=INCLUDE_IN_PRICE_INDEX,
    )


def write_provider_manifest(result: ProviderPricingResult) -> list[str]:
    return write_discovered_chat_manifest(
        result,
        manifest_path=MANIFEST_PATH,
        discovered_rows=_DISCOVERED_ROWS,
        source_url=URL,
        pricing_source_url=URL,
    )
