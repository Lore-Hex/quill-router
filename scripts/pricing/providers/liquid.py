"""Join authenticated generation inventory to Liquid's public USD/MTok text rates."""

import re
from decimal import Decimal

from bs4 import BeautifulSoup

from scripts.pricing.base import fetch_html
from scripts.pricing.providers._metered_chat import Row, catalog

RATE_CARD = "https://www.liquid.ai/pricing?view=api"
MODEL_DOC = "https://docs.liquid.ai/api/models.md"
_RATE = re.compile(
    r"\b(lfm[\w.-]+)\s+(?:Text\s+)?Input\s+\$([\d.]+)\s*/\s*MTok\s+"
    r"cached\s+\$([\d.]+)\s+Output\s+\$([\d.]+)\s*/\s*MTok\b", re.I,
)
_CONTEXT = re.compile(r"^\|\s*`(lfm[\w.-]+)`\s*\|\s*Text[^|]*\|\s*Text[^|]*\|\s*\[([0-9,K]+)\]", re.M)


def text_prices(rows: list[Row]) -> list[Row]:
    text = BeautifulSoup(fetch_html(RATE_CARD), "html.parser").get_text(" ", strip=True)
    rates: dict[str, dict[str, str]] = {}
    for model, fresh, cache, output in _RATE.findall(text):
        tariff = {k: str(Decimal(v).scaleb(-6)) for k, v in (
            ("prompt", fresh), ("input_cache_read", cache), ("completion", output),
        )}
        if rates.setdefault(model.casefold(), tariff) != tariff:
            raise ValueError("liquid: conflicting text prices")
    limits = {mid: int(size.rstrip("K").replace(",", "")) * (1024 if size.endswith("K") else 1)
              for mid, size in _CONTEXT.findall(fetch_html(MODEL_DOC))}
    result = []
    for row in rows:
        mid = row["id"]
        if mid not in limits or mid not in rates:
            continue
        # Generation API advertises context, not a separate output maximum.
        # Bound the TR text route to a conservative completion size.
        result.append({"id": mid, "context_length": limits[mid], "max_output_tokens": min(4096, limits[mid]),
                       "pricing": rates[mid]})
    return result


SLUG = "liquid"
MANIFEST_STALE_FALLBACK = True
CATALOG = catalog(SLUG, "https://api.liquid.ai/openai/v1", "LIQUID_API_KEY",
                  pricing_url=RATE_CARD, enrich=text_prices, prompt="Reply exactly PONG")
MANIFEST_PATH = CATALOG.manifest_path
UPSTREAM_ID_MAP = CATALOG.upstream_id_map
fetch = CATALOG.fetch
write_provider_manifest = CATALOG.write_provider_manifest
