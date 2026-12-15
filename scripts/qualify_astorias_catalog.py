"""Read the dedicated Astorias catalog without publishing rates or qualifying privacy."""

from __future__ import annotations

import os

from scripts.pricing.base import fetch_json
from scripts.pricing.provider_contract_catalog import discover_provider_contract_catalog

CATALOG_URL = "https://api.astorias.ai/trustedrouter/v1/models"
EXPECTED_MODELS = frozenset({
    "z-ai/glm-5.3-flash",
    "z-ai/glm-5.3-flash-abliterated",
    "moonshotai/kimi-k3.1-pro-abliterated",
})


def qualify_catalog(payload: object) -> list[str]:
    if not isinstance(payload, dict) or payload.get("contract_version") not in {"2.0", "2.1"}:
        raise ValueError("Astorias Contract v2 catalog required")
    provider = payload.get("provider")
    if not isinstance(provider, dict) or provider.get("id") != "astorias":
        raise ValueError("Unexpected catalog provider")
    prices, rows = discover_provider_contract_catalog(payload, upstream_id_map={})
    if set(rows) != EXPECTED_MODELS:
        raise ValueError("Active partner model set changed; review before onboarding")
    for model_id, row in rows.items():
        price = prices[model_id]
        cached = price.tiers[0].prompt_cached_micro_per_m
        if (
            row["lifecycle_status"] != "active" or price.prompt_micro_per_m <= 0
            or price.completion_micro_per_m <= 0 or cached is None
            or not 0 <= cached <= price.prompt_micro_per_m
        ):
            raise ValueError("Inactive model or unsupported partner rate")
    return sorted(rows)


def main() -> None:
    key = os.environ.get("ASTORIAS_API_KEY")
    if not key:
        raise SystemExit("Missing ASTORIAS_API_KEY")
    payload = fetch_json(CATALOG_URL, extra_headers={"Authorization": f"Bearer {key}"}, follow_redirects=False)
    models = qualify_catalog(payload)
    print(f"Dedicated catalog validated: {', '.join(models)}. No serving or attestation claim.")


if __name__ == "__main__":
    main()
