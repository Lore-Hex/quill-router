"""Perceptron Inc's paid Mk1.5 API, distinct from perceptron.cloud."""

from __future__ import annotations

import re
from decimal import Decimal
from pathlib import Path
from typing import Any

from scripts.pricing.base import ModelPrice, fetch_html
from scripts.pricing.providers._direct_openai import DirectOpenAIProvider, DirectOpenAIProviderSpec

SLUG = "perceptron-inc"
BASE_URL = "https://api.perceptron.inc/v1"
URL = f"{BASE_URL}/models"
PRICING_URL = "https://docs.perceptron.inc/perceptron-mk1.5/models/perceptron-mk1.5.md"
NATIVE = "perceptron-mk1.5"
MODEL = f"perceptron/{NATIVE}"
MANIFEST_PATH = Path(__file__).resolve().parents[3] / f"src/trusted_router/data/provider_models/{SLUG}.json"
MANIFEST_STALE_FALLBACK = True


def _price(markdown: str) -> ModelPrice:
    if f"| Model ID | `{NATIVE}` |" not in markdown:
        raise ValueError("perceptron-inc: Mk1.5 specification missing")
    sections = markdown.split("\n## Pricing\n")
    if len(sections) != 2:
        raise ValueError("perceptron-inc: ambiguous pricing section")
    rows = [line.strip() for line in sections[1].split("\n## ", 1)[0].splitlines() if line.startswith("|")]
    if rows[:2] != ["| Token category | Price per million tokens |", "| - | - |"]:
        raise ValueError("perceptron-inc: unexpected pricing unit")
    prices = {}
    for row in rows[2:]:
        match = re.fullmatch(r"\| (Input|Output|Cached input) \| \$([0-9]+(?:\.[0-9]{1,6})?) \|", row.replace(r"\$", "$"))
        if not match or match[1] in prices:
            raise ValueError("perceptron-inc: unrecognized or duplicate price")
        prices[match[1]] = int(Decimal(match[2]) * 1_000_000)
    if prices.keys() != {"Input", "Output", "Cached input"} or min(prices.values()) <= 0:
        raise ValueError("perceptron-inc: incomplete or zero price")
    return ModelPrice(prices["Input"], prices["Output"], prompt_cached_micro_per_m=prices["Cached input"])


def _qualified_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    # Only text chat has been qualified on TrustedRouter. Do not inherit native media claims.
    return [dict(row, name="Perceptron Mk1.5", context_length=36864, max_output_tokens=8192,
                 input_modalities=["text"], output_modalities=["text"]) for row in rows if row.get("id") == NATIVE]


class PerceptronIncCatalog(DirectOpenAIProvider):
    def _api_key(self) -> str | None:
        key = super()._api_key()
        if key and key.startswith("pct-"):
            raise RuntimeError("perceptron-inc: wrong credential issuer")
        return key


CATALOG = PerceptronIncCatalog(
    DirectOpenAIProviderSpec(
        slug=SLUG, base_url=BASE_URL, api_key_env="PERCEPTRON_INC_API_KEY",
        explicit_model_map={NATIVE: MODEL}, expected_models=(MODEL,), normalize_rows=_qualified_rows,
        price_loader=lambda: {MODEL: _price(fetch_html(PRICING_URL))}, pricing_source_url=PRICING_URL,
        canary_max_tokens=64, canary_require_model_match=True, canary_require_message=True,
        canary_require_visible_content=True, canary_require_usage=True,
    ),
    manifest_path=MANIFEST_PATH,
)
UPSTREAM_ID_MAP = CATALOG.upstream_id_map
fetch = CATALOG.fetch
write_provider_manifest = CATALOG.write_provider_manifest
