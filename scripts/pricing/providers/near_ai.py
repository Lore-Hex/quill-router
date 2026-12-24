"""Intersect NEAR's catalog with the gateway's reviewed model identities."""

from __future__ import annotations

import json
import os
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import httpx

from scripts.pricing.base import (
    PROVIDER_FETCH_TIMEOUT,
    PROVIDER_FETCH_TRANSPORT_RETRIES,
    PROVIDER_FETCH_UA,
    ModelPrice,
    ProviderPricingResult,
    validate,
)
from scripts.pricing.catalog_pages import catalog_get
from scripts.pricing.manifest import write_discovered_chat_manifest
from scripts.pricing.model_ids import remember_upstream_id
from trusted_router.provider_contracts import NEAR_SAGE2, NEAR_SAGE2_REGIONS
from trusted_router.provider_lifecycle import provider_model_retired

SLUG = "near-ai"
CATALOG_URL = "https://cloud-api.near.ai/v1/models"
ENDPOINTS_URL = "https://completions.near.ai/endpoints"
GATEWAY_MODEL = "z-ai/glm-5.3-flash"
GATEWAY_DETAIL_URL = "https://cloud-api.near.ai/v1/model/z-ai%2Fglm-5.3-flash"
SAGE_DETAIL_URL = "https://cloud-api.near.ai/v1/model/levanto%2Fsage2"
MANIFEST_PATH = (
    Path(__file__).resolve().parents[3]
    / "src"
    / "trusted_router"
    / "data"
    / "provider_models"
    / "near-ai.json"
)
MANIFEST_STALE_FALLBACK = True
INCLUDE_IN_PRICE_INDEX = True

# Native ID -> (TR canonical ID, pinned direct TLS domain). This table mirrors
# the enclave's release policy intentionally: catalog discovery cannot make a
# new workload routable before its full TDX/GPU/deployment evidence is reviewed.
_VERIFIED_DIRECT_MODELS = {
    "deepseek-ai/DeepSeek-V4-Flash": (
        "deepseek/deepseek-v4-flash",
        "dsv4-flash.completions.near.ai",
    ),
    "google/gemma-4-31B-it": (
        "google/gemma-4-31b-it",
        "gemma-4-31b.completions.near.ai",
    ),
    "zai-org/GLM-5.1-FP8": ("z-ai/glm-5.1", "glm-5-1.completions.near.ai"),
    "z-ai/glm-5.2": ("z-ai/glm-5.2", "glm-5-2.completions.near.ai"),
    "openai/gpt-oss-120b": (
        "openai/gpt-oss-120b",
        "gpt-oss-120b.completions.near.ai",
    ),
    "Qwen/Qwen3.6-27B-FP8": (
        "qwen/qwen3.6-27b",
        "qwen3-6-27b.completions.near.ai",
    ),
    "Qwen/Qwen3.6-35B-A3B-FP8": (
        "qwen/qwen3.6-35b-a3b",
        "qwen3-6-35b.completions.near.ai",
    ),
    "Qwen/Qwen3.8-27B": (
        "qwen/qwen3.8-27b",
        "qwen3-8-27b.completions.near.ai",
    ),
    "Qwen/Qwen3-VL-30B-A3B-Instruct": (
        "qwen/qwen3-vl-30b-a3b-instruct",
        "qwen3-vl-30b.completions.near.ai",
    ),
    "Qwen/Qwen3.5-122B-A10B": (
        "qwen/qwen3.5-122b-a10b",
        "qwen35-122b.completions.near.ai",
    ),
}

_REVIEWED_MODELS: dict[str, tuple[str, str | None]] = {
    **_VERIFIED_DIRECT_MODELS,
    GATEWAY_MODEL: (GATEWAY_MODEL, None),
}

# A retired flagship must not prevent other release-pinned models refreshing.
EXPECTED_MODELS: list[str] = []
UPSTREAM_ID_MAP = {
    canonical: native for native, (canonical, _domain) in _REVIEWED_MODELS.items()
}
UPSTREAM_ID_MAP[NEAR_SAGE2] = NEAR_SAGE2
_DISCOVERED_MANIFEST_ROWS: dict[str, dict[str, Any]] = {}

# September 11 direct Intel PCS verification: these hosts report an OutOfDate
# TDX module. Catalog/pricing success cannot clear an attestation safety hold.
_OPERATOR_HOLD_REASONS = dict.fromkeys(
    ("qwen/qwen3.6-35b-a3b", "qwen/qwen3.8-27b", "qwen/qwen3-vl-30b-a3b-instruct"),
    "attestation-tcb-out-of-date",
)
# The direct TLS endpoint stopped handshaking during the same incident.
_OPERATOR_HOLD_REASONS["deepseek/deepseek-v4-flash"] = "direct-endpoint-unavailable"
# Direct support ended December 18. An old domain remaining in the registry
# must never restore a model that has not migrated to verified Gateway.
for _canonical, _domain in _VERIFIED_DIRECT_MODELS.values():
    _OPERATOR_HOLD_REASONS.setdefault(_canonical, "direct-endpoint-retired")


def canonical_model_id(native_id: str) -> str | None:
    """Map only reviewed chat workloads and the exact external decision ID."""

    native_id = native_id.strip()
    if native_id == NEAR_SAGE2:
        return NEAR_SAGE2
    entry = _REVIEWED_MODELS.get(native_id)
    if entry is None or provider_model_retired(SLUG, entry[0], native_id):
        return None
    return entry[0]


def _microdollars_per_million_from_per_token(value: object) -> int | None:
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not parsed.is_finite() or parsed < 0:
        return None
    return int((parsed * Decimal("1000000000000")).to_integral_value(ROUND_HALF_UP))


def _positive_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        parsed = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _direct_domains(payload: object) -> dict[str, str]:
    rows = payload.get("endpoints") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise RuntimeError("near-ai: direct endpoint registry returned an unexpected shape")
    domains: dict[str, str] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        domain = row.get("domain")
        models = row.get("models")
        if (
            not isinstance(domain, str)
            or domain != domain.lower()
            or not domain.endswith(".completions.near.ai")
            or any(char in domain for char in "/:@")
            or not isinstance(models, list)
        ):
            continue
        for native_id in models:
            if isinstance(native_id, str):
                domains[native_id] = domain
    return domains


def _modalities(source: dict[str, Any], key: str, fallback: list[str]) -> list[str]:
    value = source.get(key)
    if not isinstance(value, list):
        architecture = source.get("architecture")
        camel = "inputModalities" if key == "input_modalities" else "outputModalities"
        value = architecture.get(camel) if isinstance(architecture, dict) else None
    if not isinstance(value, list):
        return fallback
    normalized = [str(item).lower() for item in value if str(item).strip()]
    return normalized or fallback


def _gateway_ready(detail: object) -> bool:
    if not isinstance(detail, dict) or detail.get("modelId") != GATEWAY_MODEL:
        return False
    meta = detail.get("metadata")
    return (
        isinstance(meta, dict)
        and meta.get("ownedBy") == "nearai"
        and meta.get("providerType") == "vllm"
        and meta.get("attestationSupported") is True
        and meta.get("verifiable") is True
        and meta.get("isReady") is True
    )


def _sage_offer(rows: list[Any], client: httpx.Client) -> bool:
    """Sage is external System One, not a verified NEAR chat workload."""
    matches = [r for r in rows if isinstance(r, dict) and r.get("id") == NEAR_SAGE2]
    if len(matches) != 1:
        return False
    row = matches[0]
    price = row.get("pricing")
    if (
        row.get("owned_by") != "levanto" or row.get("is_ready") is not True
        or row.get("deprecation_date") or row.get("successor_model_id")
        or row.get("input_modalities") != ["text"] or row.get("output_modalities") != ["decisions"]
        or row.get("context_length") != 32768 or not isinstance(price, dict)
        or price.get("prompt") != "0.0000001" or price.get("completion") != "0.000001"
        or price.get("request") != "0" or price.get("image") != "0"
    ):
        return False
    try:
        response = client.get(SAGE_DETAIL_URL)
        response.raise_for_status()
        detail = response.json()
    except (httpx.HTTPError, ValueError):
        return False
    if not isinstance(detail, dict) or detail.get("modelId") != NEAR_SAGE2:
        return False
    meta = detail.get("metadata")
    return (
        isinstance(meta, dict) and meta.get("ownedBy") == "levanto"
        and meta.get("providerType") == "external" and meta.get("isReady") is True
        and meta.get("contextLength") == 32768
        and detail.get("inputCostPerToken") == {"amount": 100, "scale": 9, "currency": "USD"}
        and detail.get("outputCostPerToken") == {"amount": 1000, "scale": 9, "currency": "USD"}
    )


def fetch() -> ProviderPricingResult:
    global _DISCOVERED_MANIFEST_ROWS  # noqa: PLW0603

    _DISCOVERED_MANIFEST_ROWS = {}
    api_key = os.environ.get("NEAR_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("near-ai: NEAR_API_KEY is required for catalog discovery")
    transport = httpx.HTTPTransport(retries=PROVIDER_FETCH_TRANSPORT_RETRIES)
    with httpx.Client(
        timeout=PROVIDER_FETCH_TIMEOUT,
        # The authenticated catalog has one pinned authority. A redirect is
        # provider drift, not something the refresh job should follow while
        # carrying a production bearer credential.
        follow_redirects=False,
        transport=transport,
        headers={"Accept": "application/json", "User-Agent": PROVIDER_FETCH_UA},
    ) as client:
        catalog_response = catalog_get(client,
            CATALOG_URL,
            headers={"Authorization": f"Bearer {api_key}"},
        )
        catalog_response.raise_for_status()
        payload = catalog_response.json()
        rows = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            raise RuntimeError("near-ai: authenticated model catalog returned an unexpected shape")
        sage_ready = _sage_offer(rows, client)
        gateway_rows = [row for row in rows if isinstance(row, dict) and row.get("id") == GATEWAY_MODEL]
        gateway_ready = False
        if len(gateway_rows) == 1 and gateway_rows[0].get("is_ready") is True:
            response = client.get(GATEWAY_DETAIL_URL)
            response.raise_for_status()
            gateway_ready = _gateway_ready(response.json())

        # A retired Direct registry cannot qualify or block Cloud Gateway.
        domains: dict[str, str] = {}
        if any(
            isinstance(row, dict) and isinstance(row.get("id"), str) and row["id"] in _VERIFIED_DIRECT_MODELS
            for row in rows
        ):
            try:
                endpoints_response = client.get(ENDPOINTS_URL)
                endpoints_response.raise_for_status()
                domains = _direct_domains(endpoints_response.json())
            except (httpx.HTTPError, ValueError, RuntimeError):
                if not gateway_ready and not sage_ready:
                    raise

    active_models = {
        native_id: entry
        for native_id, entry in _REVIEWED_MODELS.items()
        if not provider_model_retired(SLUG, entry[0], native_id)
    }

    prices: dict[str, ModelPrice] = {}
    discovered: dict[str, dict[str, Any]] = {}
    notes: list[str] = []
    if sage_ready:
        # Hosted decisions accept only zero output usage. Record the upstream
        # output tariff independently; never bill a nonzero output as free.
        prices[NEAR_SAGE2] = ModelPrice(100_000, 0)
        discovered[NEAR_SAGE2] = {
            "id": NEAR_SAGE2, "upstream_id": NEAR_SAGE2, "display_name": "Levanto Sage 2",
            "model_type": "decision", "endpoints": ["decide"], "context_length": 32768,
            "input_modalities": ["text"], "output_modalities": ["decision"],
            "confidential_compute": False, "provider_output_price_per_m": 1_000_000,
            "pricing_source": SAGE_DETAIL_URL, "status": 1, "routable": True,
        }
        if not NEAR_SAGE2_REGIONS:
            discovered[NEAR_SAGE2].update(routable=False, routable_reason="provider-route-unavailable")
    for source in rows:
        if not isinstance(source, dict) or source.get("owned_by") != "nearai":
            continue
        native_id = source.get("id")
        if not isinstance(native_id, str) or native_id not in active_models:
            continue
        model_id, pinned_domain = active_models[native_id]
        if native_id == GATEWAY_MODEL:
            if not gateway_ready:
                notes.append(f"Gateway metadata mismatch for {native_id}")
                continue
        elif domains.get(native_id) != pinned_domain:
            notes.append(f"direct endpoint mismatch for {native_id}")
            continue
        pricing = source.get("pricing")
        if not isinstance(pricing, dict):
            continue
        prompt = _microdollars_per_million_from_per_token(pricing.get("prompt"))
        completion = _microdollars_per_million_from_per_token(pricing.get("completion"))
        if prompt is None or completion is None:
            continue
        cached = _microdollars_per_million_from_per_token(pricing.get("input_cache_read"))
        if native_id == GATEWAY_MODEL and cached is None:
            continue
        prices[model_id] = ModelPrice(
            prompt_micro_per_m=prompt,
            completion_micro_per_m=completion,
            prompt_cached_micro_per_m=cached,
        )
        remember_upstream_id(UPSTREAM_ID_MAP, model_id, native_id)
        row: dict[str, Any] = {
            "id": model_id,
            "upstream_id": native_id,
            "display_name": native_id,
            "confidential_compute": True,
            "input_modalities": _modalities(source, "input_modalities", ["text"]),
            "output_modalities": _modalities(source, "output_modalities", ["text"]),
            "endpoints": ["chat/completions"],
            "status": 1,
        }
        context_length = _positive_int(source.get("context_length"))
        if context_length is not None:
            row["context_length"] = context_length
        discovered[model_id] = row

    # Explicitly hold missing/invalid rows. Omitting them would leave stale
    # prices routable during the shared writer's tombstone grace period.
    for native_id, (model_id, pinned_domain) in active_models.items():
        if model_id in prices:
            continue
        if native_id == GATEWAY_MODEL:
            reason = "price-unavailable" if gateway_ready else "gateway-model-unavailable"
        else:
            reason = "price-unavailable" if domains.get(native_id) == pinned_domain else "direct-endpoint-mismatch"
        discovered[model_id] = {
            "id": model_id, "upstream_id": native_id,
            "routable": False, "routable_reason": reason,
        }
        notes.append(f"held {native_id}: {reason}")

    errors = validate(prices, EXPECTED_MODELS)
    if errors:
        raise RuntimeError("; ".join(errors))
    _DISCOVERED_MANIFEST_ROWS = discovered
    return ProviderPricingResult(
        slug=SLUG,
        prices=prices,
        source="api",
        fetched_url=CATALOG_URL,
        notes=[f"priced {len(prices)} reviewed models", *notes],
    )


def confirmed_manifest_quarantines(
    result: ProviderPricingResult, before_rows: list[Any], after_rows: list[Any],
) -> frozenset[str]:
    """Only a retained, disabled Sage row qualifies, never a lost chat route."""
    if (
        result.slug != SLUG or result.source != "api" or result.fetched_url != CATALOG_URL
        or GATEWAY_MODEL not in result.prices or GATEWAY_MODEL not in _DISCOVERED_MANIFEST_ROWS
        or NEAR_SAGE2 in result.prices or NEAR_SAGE2 in _DISCOVERED_MANIFEST_ROWS
    ):
        return frozenset()

    def sage(rows: list[Any]) -> list[dict[str, Any]]:
        return [r for r in rows if isinstance(r, dict) and r.get("id") == NEAR_SAGE2]

    previous, held = sage(before_rows), sage(after_rows)
    if (
        len(previous) == len(held) == 1
        and previous[0].get("upstream_id") == held[0].get("upstream_id") == NEAR_SAGE2
        and previous[0].get("model_type") == "decision"
        and held[0].get("routable") is False
        and held[0].get("routable_reason") == "price-unavailable"
    ):
        return frozenset({NEAR_SAGE2})
    return frozenset()


def write_provider_manifest(result: ProviderPricingResult) -> list[str]:
    discovered = {key: dict(row) for key, row in _DISCOVERED_MANIFEST_ROWS.items()}
    previous: list[Any] = []
    if MANIFEST_PATH.exists():
        previous = json.loads(MANIFEST_PATH.read_text())["models"]
        for old in previous:
            model_id = old.get("id")
            if model_id == NEAR_SAGE2 and model_id not in result.prices:
                discovered[NEAR_SAGE2] = {
                    "id": NEAR_SAGE2, "upstream_id": NEAR_SAGE2,
                    "routable": False, "routable_reason": "price-unavailable",
                }
            if model_id in result.prices and old.get("routable_reason") in {
                "direct-endpoint-mismatch", "gateway-model-unavailable",
            }:
                discovered[model_id]["routable"] = True
    holds = {
        model_id: row["routable_reason"] for model_id, row in discovered.items()
        if row.get("routable") is False
        # A missing Sage price is discovery state, not an operator decision.
        and not (model_id == NEAR_SAGE2 and row["routable_reason"] == "price-unavailable")
    }
    holds.update(_OPERATOR_HOLD_REASONS)
    holds.update({
        model_id: "retired-upstream"
        for native_id, (model_id, _domain) in _REVIEWED_MODELS.items()
        if provider_model_retired(SLUG, model_id, native_id)
    })
    return write_discovered_chat_manifest(
        result,
        manifest_path=MANIFEST_PATH,
        discovered_rows=discovered,
        operator_hold_reasons=holds,
        confirmed_disabled_ids=confirmed_manifest_quarantines(result, previous, list(discovered.values())),
        source_url=CATALOG_URL,
        pricing_source_url=CATALOG_URL,
    )
