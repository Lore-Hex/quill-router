"""Nebius Token Factory pricing refresh from the verbose models API."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

from scripts.pricing.base import (
    PROVIDER_FETCH_TIMEOUT,
    PROVIDER_FETCH_TRANSPORT_RETRIES,
    PROVIDER_FETCH_UA,
    ModelPrice,
    ProviderPricingResult,
)
from scripts.pricing.catalog_pages import catalog_get
from scripts.pricing.manifest import apply_canary_results, models_requiring_canary
from scripts.pricing.model_ids import (
    mapped_or_canonical_model_id,
    remember_upstream_id,
)
from scripts.pricing.openai_catalog import probe_openai_chat
from trusted_router.provider_lifecycle import provider_model_retired

SLUG = "nebius"
BASE_URL = "https://api.tokenfactory.nebius.com/v1"
URL = f"{BASE_URL}/models?verbose=true"
MANIFEST_PATH = (
    Path(__file__).resolve().parents[3]
    / "src"
    / "trusted_router"
    / "data"
    / "provider_models"
    / "nebius.json"
)

EXPECTED_MODELS = [
    "openai/gpt-oss-120b",
    "deepseek-ai/DeepSeek-V4-Pro",
    "zai-org/GLM-5.1",
]

_DISCOVERED_ROWS: dict[str, dict[str, Any]] = {}


def _active_expected_models() -> list[str]:
    """Expected models Nebius has not retired; fetch() skips retired ones.

    Without this, the 2026-11-09 retirements (#2202) failed every refresh
    from that date: DeepSeek-V4-Pro and GLM-5.1 can never be discovered again.
    """
    return [model for model in EXPECTED_MODELS if not provider_model_retired(SLUG, model, model)]

_NATIVE_TO_CANONICAL = {
    # Nebius added this spelling after the same model was already published
    # under TrustedRouter's canonical cross-provider ID. Keep the native ID
    # only for upstream requests so refreshes cannot create a duplicate model.
    "nvidia/Nemotron-3-Ultra-550b-a55b": "nvidia/nemotron-3-ultra-550b-a55b",
    "nvidia/NVIDIA-Nemotron-3-Ultra-550B-A55B": "nvidia/nemotron-3-ultra-550b-a55b",
    "moonshotai/Kimi-K3": "moonshotai/kimi-k3",
}
UPSTREAM_ID_MAP: dict[str, str] = {}


def _existing_native_ids() -> dict[str, str]:
    """Preserve legacy public IDs while normalizing newly discovered models."""

    if not MANIFEST_PATH.exists():
        return {}
    raw = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    rows = raw.get("models") if isinstance(raw, dict) else None
    if not isinstance(rows, list):
        return {}
    mapped: dict[str, str] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        model_id = row.get("id")
        native_id = row.get("upstream_id") or model_id
        if not isinstance(model_id, str) or not isinstance(native_id, str):
            continue
        mapped[native_id] = model_id
    return mapped


def _dollars_per_token_to_micro_per_m(value: object) -> int | None:
    try:
        parsed = Decimal(str(value or "0"))
    except Exception:  # noqa: BLE001
        return None
    if parsed < 0:
        return None
    return int((parsed * Decimal(1_000_000_000_000)).to_integral_value())


def _positive_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        parsed = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _manifest_row(
    row: dict[str, Any],
    price: ModelPrice,
    *,
    model_id: str,
    upstream_id: str,
) -> dict[str, Any]:
    architecture = row.get("architecture")
    architecture = architecture if isinstance(architecture, dict) else {}
    modality = str(architecture.get("modality") or "")
    input_modalities = ["text", "image"] if modality.startswith("text+image") else ["text"]
    out: dict[str, Any] = {
        "id": model_id,
        "upstream_id": upstream_id,
        "display_name": str(row.get("name") or model_id.rsplit("/", 1)[-1]),
        "title": model_id,
        "created": _positive_int(row.get("created")) or int(
            datetime.now(UTC).timestamp()
        ),
        "context_length": _positive_int(row.get("context_length")) or 131072,
        "max_output_tokens": 65536,
        # Nebius's catalog states no output limit; catalog publication ignores this one.
        "limits_source": "placeholder",
        "input_token_price_per_m": price.prompt_micro_per_m,
        "output_token_price_per_m": price.completion_micro_per_m,
        "model_type": "chat",
        "features": ["serverless"],
        "input_modalities": input_modalities,
        "output_modalities": ["text"],
        "endpoints": ["chat/completions"],
        "status": 1,
    }
    features = row.get("supported_features")
    if isinstance(features, list):
        normalized = {str(feature) for feature in features}
        if "tools" in normalized:
            out["features"].append("function-calling")
    return out


def fetch() -> ProviderPricingResult:
    global _DISCOVERED_ROWS

    api_key = os.environ.get("NEBIUS_API_KEY") or os.environ.get(
        "NEBIUS_TOKEN_FACTORY_API_KEY"
    )
    headers = {"User-Agent": PROVIDER_FETCH_UA, "Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    transport = httpx.HTTPTransport(retries=PROVIDER_FETCH_TRANSPORT_RETRIES)
    with httpx.Client(
        timeout=PROVIDER_FETCH_TIMEOUT,
        follow_redirects=True,
        transport=transport,
    ) as client:
        response = catalog_get(client, URL, headers=headers)
        response.raise_for_status()
        payload = response.json()

    rows = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        rows = []
    canonical_by_native = _existing_native_ids()
    canonical_by_native.update(_NATIVE_TO_CANONICAL)
    prices: dict[str, ModelPrice] = {}
    discovered: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        upstream_id = row.get("id")
        if not isinstance(upstream_id, str):
            continue
        model_id = mapped_or_canonical_model_id(upstream_id, canonical_by_native)
        if model_id is None:
            continue
        if provider_model_retired(SLUG, model_id, upstream_id):
            continue
        remember_upstream_id(UPSTREAM_ID_MAP, model_id, upstream_id)
        architecture = row.get("architecture")
        architecture = architecture if isinstance(architecture, dict) else {}
        modality = str(architecture.get("modality") or "")
        if not modality.endswith("->text"):
            continue
        pricing = row.get("pricing")
        if not isinstance(pricing, dict):
            continue
        prompt = _dollars_per_token_to_micro_per_m(pricing.get("prompt"))
        completion = _dollars_per_token_to_micro_per_m(pricing.get("completion"))
        if prompt is None or completion is None:
            continue
        price = ModelPrice(prompt_micro_per_m=prompt, completion_micro_per_m=completion)
        prices[model_id] = price
        discovered[model_id] = _manifest_row(
            row,
            price,
            model_id=model_id,
            upstream_id=upstream_id,
        )

    _DISCOVERED_ROWS = discovered
    missing = sorted(set(_active_expected_models()) - set(prices))
    if missing:
        raise RuntimeError(f"nebius missing expected model(s): {missing}")
    held = _hold_models_nebius_does_not_serve(discovered, api_key)
    return ProviderPricingResult(
        slug=SLUG,
        prices=prices,
        source="api",
        fetched_url=URL,
        price_holds={
            model_id: f"{model_id}: nebius lists it but did not answer a test request; not on sale"
            for model_id in sorted(held)
        },
        price_index_model_ids=frozenset(prices.keys() - held),
    )


def _hold_models_nebius_does_not_serve(
    discovered: dict[str, dict[str, Any]], api_key: str | None,
) -> frozenset[str]:
    """Send each new model one short request; hold those that do not answer.

    Nebius listed MiniMax M3.1 Flash, with a price, and answered 404 "model not
    found" for it. The listing alone put it on sale and every customer request
    routed there failed (Sentry QUILL-ROUTER-PG). A held model is asked again
    on each refresh. Models already on sale are not asked.
    """
    new = models_requiring_canary(MANIFEST_PATH, discovered)
    healthy = {
        model_id
        for model_id in sorted(new)
        if probe_openai_chat(
            base_url=BASE_URL,
            api_key=api_key,
            model=discovered[model_id]["upstream_id"],
            max_tokens=16,
            require_usage=True,
        )
    }
    apply_canary_results(discovered, checked_model_ids=new, healthy_model_ids=healthy)
    return frozenset(new - healthy)


def write_provider_manifest(result: ProviderPricingResult) -> list[str]:
    raw = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    rows = raw.get("models")
    if not isinstance(rows, list):
        raise RuntimeError("nebius manifest has no models list")

    existing = {
        row["id"]: row
        for row in rows
        if isinstance(row, dict) and isinstance(row.get("id"), str)
    }
    existing_by_upstream = {
        row.get("upstream_id", row["id"]): row
        for row in rows
        if isinstance(row, dict) and isinstance(row.get("id"), str)
    }
    updated: list[str] = []
    appended: list[str] = []
    for model_id, price in sorted(result.prices.items()):
        row = existing.get(model_id)
        discovered = _DISCOVERED_ROWS.get(model_id)
        if row is None and discovered is not None:
            upstream_id = discovered.get("upstream_id")
            if isinstance(upstream_id, str):
                row = existing_by_upstream.get(upstream_id)
                if row is not None:
                    old_id = row["id"]
                    row["id"] = model_id
                    existing.pop(old_id, None)
                    existing[model_id] = row
        if row is None:
            if discovered is None:
                continue
            row = dict(discovered)
            rows.append(row)
            existing[model_id] = row
            appended.append(model_id)
        row["input_token_price_per_m"] = price.prompt_micro_per_m
        row["output_token_price_per_m"] = price.completion_micro_per_m
        if discovered is not None and "routable" in discovered:
            # Asked on this refresh: a pass also lifts an earlier failure.
            row["routable"] = discovered["routable"]
            row.pop("routable_reason", None)
            if "routable_reason" in discovered:
                row["routable_reason"] = discovered["routable_reason"]
        updated.append(model_id)

    missing = sorted(set(_active_expected_models()) - set(updated))
    if missing:
        raise RuntimeError(f"nebius manifest did not update expected model(s): {missing}")

    raw["source"] = URL
    raw["generated_at"] = datetime.now(UTC).replace(microsecond=0).isoformat().replace(
        "+00:00", "Z"
    )
    raw["model_count"] = len(rows)
    MANIFEST_PATH.write_text(
        json.dumps(raw, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    suffix = f", appended {len(appended)}" if appended else ""
    return [f"nebius: refreshed provider_models/nebius.json ({len(updated)} priced rows{suffix})"]
