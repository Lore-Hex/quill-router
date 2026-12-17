"""Onton's dedicated Ontology inference catalog, not its storefront search API."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from scripts.pricing.base import ModelPrice, ProviderPricingResult, fetch_catalog_json, validate
from scripts.pricing.manifest import write_discovered_chat_manifest
from scripts.pricing.provider_contract_catalog import discover_provider_contract_catalog
from trusted_router.provider_contracts import ONTON_INTRO_MODELS, ONTON_NEURAL

SLUG = "onton"
BASE_URL = "https://2csff3s6ypgymlqa.ontology.onton.com/v1"
URL = f"{BASE_URL}/models"
MANIFEST_PATH = Path(__file__).resolve().parents[3] / "src/trusted_router/data/provider_models/onton.json"
MANIFEST_STALE_FALLBACK = True
UPSTREAM_ID_MAP: dict[str, str] = {}
_DISCOVERED_ROWS: dict[str, dict[str, Any]] = {}
# Onton's launch catalog used the exported checker revision (router
# 10ec3cb84), not the schema version. Only this revision gets v2.0 parsing.
_LAUNCH_CHECKER = "6ff045974749f13d2425f0bbfa004978b0eb4192e5f82c9a56c653533ef4ff1a"


def canonical_model_id(native_id: str) -> str:
    return native_id


def discover(payload: object) -> tuple[dict[str, ModelPrice], dict[str, dict[str, Any]]]:
    if isinstance(payload, dict) and payload.get("contract_version") == _LAUNCH_CHECKER:
        payload = {**payload, "contract_version": "2.0"}
    if not isinstance(payload, dict) or payload.get("contract_version") not in ("2.0", "2.1"):
        raise RuntimeError("onton: expected catalog contract_version 2.0 or 2.1")
    provider = payload.get("provider")
    if not isinstance(provider, dict) or provider.get("id") != SLUG:
        raise RuntimeError("onton: unexpected catalog provider")
    prices, rows = discover_provider_contract_catalog(payload, upstream_id_map={})
    native = {item["id"]: item for item in payload["data"]}
    # Only the two reviewed introductory IDs can establish a genuine free
    # upstream feed. Discovery never grants a new model the introductory rate.
    errors = validate(prices, [], allow_all_zero=bool(prices.keys() & ONTON_INTRO_MODELS))
    if errors:
        raise RuntimeError("; ".join(errors))
    for model_id, row in rows.items():
        if not model_id.startswith("onton/"):
            raise RuntimeError("onton: unexpected model namespace")
        if model_id in ONTON_INTRO_MODELS:
            if "text" not in row["input_modalities"] or not native[model_id]["capabilities"]["streaming"]:
                raise RuntimeError(f"onton: {model_id} requires text input and upstream streaming")
            # The gateway always uses streaming Chat, even for non-streaming
            # clients. Do not copy unverified modalities or JSON support.
            row.update(
                input_modalities=["text"], output_modalities=["text"],
                endpoints=["chat/completions"], supported_features=["chat", "completion"],
            )
            row.pop("documentation", None)
        reliability = row["provider_reliability"]
        reliability.pop("support_contact", None)
        reliability.pop("incident_contact", None)
        tier = prices[model_id].tiers[0]
        if model_id in ONTON_INTRO_MODELS and (
            tier.prompt_micro_per_m or tier.completion_micro_per_m or tier.prompt_cached_micro_per_m
        ):
            raise RuntimeError(f"onton: {model_id} introductory rate changed; review required")
        # Base currently answers as Neural. A successful price fetch cannot
        # establish identity or override provider admission.
        if model_id != ONTON_NEURAL or row["lifecycle_status"] != "active":
            row["routable"] = False
            row["routable_reason"] = "provider-route-unavailable" if model_id == "onton/ontology" else "review-pending"
    return prices, rows


def fetch() -> ProviderPricingResult:
    _DISCOVERED_ROWS.clear()
    UPSTREAM_ID_MAP.clear()
    key = os.environ.get("ONTON_API_KEY")
    if not key:
        raise RuntimeError("ONTON_API_KEY is required for discovery")
    payload = fetch_catalog_json(URL, extra_headers={"Authorization": f"Bearer {key}"}, follow_redirects=False)
    prices, rows = discover(payload)
    _DISCOVERED_ROWS.update(rows)
    UPSTREAM_ID_MAP.update({model_id: row["upstream_id"] for model_id, row in rows.items()})
    return ProviderPricingResult(
        slug=SLUG, prices=prices, source="api", fetched_url=URL, include_in_price_index=False,
    )


def write_provider_manifest(result: ProviderPricingResult) -> list[str]:
    if not _DISCOVERED_ROWS:
        raise RuntimeError("onton: fetch must succeed before writing the manifest")
    return write_discovered_chat_manifest(
        result, manifest_path=MANIFEST_PATH, discovered_rows=_DISCOVERED_ROWS, source_url=URL,
        operator_hold_reasons={key: row["routable_reason"] for key, row in _DISCOVERED_ROWS.items() if not row["routable"]},
    )
