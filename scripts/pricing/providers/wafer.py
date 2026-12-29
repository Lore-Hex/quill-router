"""Wafer — provider-native model catalog and pricing.

Wafer exposes an OpenAI-compatible API at https://pass.wafer.ai/v1. Its
`/models` response is the source of truth for model availability, ZDR support,
capabilities, and prices. Prices are published as cents per million tokens,
so this module converts directly to integer microdollars per million tokens.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

import httpx

from scripts.pricing.base import (
    PROVIDER_FETCH_TIMEOUT,
    PROVIDER_FETCH_TRANSPORT_RETRIES,
    PROVIDER_FETCH_UA,
    ModelPrice,
    ProviderPricingResult,
    guard_manifest_prune,
    reconcile_manifest_tombstones,
    validate,
)
from scripts.pricing.catalog_pages import catalog_get
from scripts.pricing.model_ids import (
    canonicalize_unqualified_model_id,
    mapped_or_canonical_model_id,
    remember_upstream_id,
)
from trusted_router import provider_lifecycle, refreshed_data
from trusted_router.provider_lifecycle import provider_model_retired

SLUG = "wafer"
URL = "https://pass.wafer.ai/v1/models"
MANIFEST_PATH = refreshed_data.PROVIDER_MODELS / "wafer.json"

EXPECTED_MODELS = [
    "z-ai/glm-5.2",
    # Pinning a model Wafer might delist deadlocks manifest rebuilds
    # (validate raises -> stale fallback -> prune skipped); kimi-k2.6 already
    # flipped non-ZDR once. Retiring models must not be pinned here either.
    "minimax/minimax-m3",
]

_NATIVE_TO_OR_ID = {
    "Ergo": "amazon/ergo",
    "GLM-5.1": "z-ai/glm-5.1",
    "GLM-5.2": "z-ai/glm-5.2",
    "GLM-5.2-Fast": "z-ai/glm-5.2-fast",
    "glm5.2-fast": "z-ai/glm-5.2-fast",
    "Kimi-K2.6": "moonshotai/kimi-k2.6",
    "Kimi-K2.7-Code": "moonshotai/kimi-k2.7-code",
    "Qwen3.5-397B-A17B": "qwen/qwen3.5-397b-a17b",
    "Qwen3.6-35B-A3B": "qwen/qwen3.6-35b-a3b",
    "qwen3.6-max-preview": "qwen/qwen3.6-max-preview",
    "qwen3.7-max": "qwen/qwen3.7-max",
    "deepseek-v4-flash": "deepseek/deepseek-v4-flash",
    "deepseek-v4-pro": "deepseek/deepseek-v4-pro",
    "MiniMax-M3": "minimax/minimax-m3",
}

UPSTREAM_ID_MAP = {or_id: native_id for native_id, or_id in _NATIVE_TO_OR_ID.items()}
_DISCOVERED_MANIFEST_ROWS: dict[str, dict[str, Any]] = {}


def _cents_to_micro_per_m(value: object, *, microcents: bool = False) -> int | None:
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not parsed.is_finite() or parsed < 0:
        return None
    # One cent is 10,000 microdollars or 1,000,000 microcents. Round only
    # after converting the provider's most precise published unit.
    scale = Decimal("0.01") if microcents else Decimal("10000")
    return int((parsed * scale).to_integral_value(ROUND_HALF_UP))


def _positive_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        parsed = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _wafer_capabilities(row: dict[str, Any]) -> dict[str, Any]:
    wafer = row.get("wafer")
    if not isinstance(wafer, dict):
        return {}
    capabilities = wafer.get("capabilities")
    return capabilities if isinstance(capabilities, dict) else {}


def _wafer_pricing(row: dict[str, Any]) -> dict[str, Any] | None:
    wafer = row.get("wafer")
    if not isinstance(wafer, dict):
        return None
    pricing = wafer.get("pricing")
    return pricing if isinstance(pricing, dict) else None


def _manifest_row(
    *,
    model_id: str,
    native_id: str,
    source_row: dict[str, Any],
) -> dict[str, Any]:
    wafer = source_row.get("wafer")
    wafer = wafer if isinstance(wafer, dict) else {}
    capabilities = _wafer_capabilities(source_row)
    chat_capabilities = capabilities.get("chat_completions")
    chat_capabilities = chat_capabilities if isinstance(chat_capabilities, dict) else {}
    message_capabilities = capabilities.get("messages")
    message_capabilities = (
        message_capabilities if isinstance(message_capabilities, dict) else {}
    )
    zdr_capabilities = capabilities.get("zdr")
    zdr_capabilities = zdr_capabilities if isinstance(zdr_capabilities, dict) else {}
    supports_vision = bool(
        source_row.get("supports_vision")
        or capabilities.get("vision")
        or chat_capabilities.get("vision")
        or message_capabilities.get("vision")
    )
    top_level_zdr = source_row.get("zdr_supported")
    zdr_supported = (
        top_level_zdr
        if isinstance(top_level_zdr, bool)
        else bool(zdr_capabilities.get("supported"))
    )

    row: dict[str, Any] = {
        "id": model_id,
        "upstream_id": native_id,
        "display_name": str(wafer.get("display_name") or native_id),
        "endpoints": ["chat/completions"],
        "zdr_supported": zdr_supported,
        "supported_features": [
            label for field, label in (
                ("tools", "tools"),
                ("json_object", "json-mode"),
                ("json_schema", "structured-outputs"),
            ) if chat_capabilities.get(field) is True
        ],
    }
    if capabilities.get("reasoning") is True:
        row["supported_features"].append("reasoning")
    context_length = _positive_int(source_row.get("max_model_len")) or _positive_int(
        wafer.get("context_length")
    )
    if context_length is not None:
        row["context_length"] = context_length
    if supports_vision:
        row["input_modalities"] = ["text", "image"]
        row["output_modalities"] = ["text"]
    return row


def fetch() -> ProviderPricingResult:
    global _DISCOVERED_MANIFEST_ROWS  # noqa: PLW0603

    _DISCOVERED_MANIFEST_ROWS = {}
    api_key = os.environ.get("WAFER_API_KEY")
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
    prices: dict[str, ModelPrice] = {}
    manifest_rows: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        native_id = row.get("id")
        if not isinstance(native_id, str):
            continue
        or_id = mapped_or_canonical_model_id(
            native_id, _NATIVE_TO_OR_ID
        ) or canonicalize_unqualified_model_id(native_id)
        if or_id is None:
            continue
        remember_upstream_id(UPSTREAM_ID_MAP, or_id, native_id)
        if provider_model_retired(SLUG, or_id, native_id):
            continue
        # Feed presence is authoritative even when Wafer renames a pricing
        # key. Record it before parsing so a schema drift cannot look like a
        # delisting and destroy the route's committed price.
        manifest_rows[or_id] = _manifest_row(
            model_id=or_id,
            native_id=native_id,
            source_row=row,
        )
        pricing = _wafer_pricing(row)
        if not isinstance(pricing, dict):
            continue
        prompt = _cents_to_micro_per_m(pricing.get("input_cents_per_million"))
        completion = _cents_to_micro_per_m(pricing.get("output_cents_per_million"))
        if prompt is None or completion is None:
            continue
        cache_read = _cents_to_micro_per_m(
            pricing.get("cache_read_microcents_per_million"), microcents=True
        )
        if cache_read is None:
            cache_read = _cents_to_micro_per_m(pricing.get("cache_read_cents_per_million"))
        price = ModelPrice(
            prompt_micro_per_m=prompt,
            completion_micro_per_m=completion,
            prompt_cached_micro_per_m=cache_read,
        )
        prices[or_id] = price

    _DISCOVERED_MANIFEST_ROWS = manifest_rows

    notes: list[str] = []
    errors = validate(prices, EXPECTED_MODELS)
    if errors:
        notes.append(f"validation notes: {errors}")
        raise RuntimeError("; ".join(errors))

    return ProviderPricingResult(
        slug=SLUG,
        prices=prices,
        source="api",
        fetched_url=URL,
        notes=notes,
    )


def write_provider_manifest(result: ProviderPricingResult) -> list[str]:
    """Update Wafer's provider-native runtime manifest from `/v1/models`.

    Wafer models are supplemental provider routes, so hourly price refreshes
    must update `provider_models/wafer.json`, not only the OR-shaped snapshot.
    This also lets newly launched Wafer-native IDs become routable as soon as
    the Wafer API publishes the model + pricing.
    """

    raw = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    rows = raw.get("models")
    if not isinstance(rows, list):
        raise RuntimeError("wafer manifest has no models list")

    if not _DISCOVERED_MANIFEST_ROWS:
        guarded = guard_manifest_prune(rows, [], provider_slug=SLUG)
        if guarded is rows:
            return ["wafer: kept old manifest (mass-prune guard)"]
        raise RuntimeError("wafer discovery returned no supported model rows")

    existing_by_id: dict[str, dict[str, Any]] = {
        row["id"]: row
        for row in rows
        if isinstance(row, dict) and isinstance(row.get("id"), str)
    }
    updated: list[str] = []
    present_rows: dict[str, dict[str, Any]] = {}
    for model_id, discovered in sorted(_DISCOVERED_MANIFEST_ROWS.items()):
        existing = existing_by_id.get(model_id)
        # Preserve human annotations and routable:false for rows that persist.
        row = dict(existing) if existing is not None else {}
        row.update(discovered)
        # A model past its recorded end date has returned to sale, unless our
        # own retirement took effect between fetch() and this write.
        now = provider_lifecycle._utc_now()
        ended = row.get("retirement_at")
        if (
            isinstance(ended, str)
            and datetime.fromisoformat(ended) <= now
            and not provider_model_retired(SLUG, model_id, row.get("upstream_id"), at=now)
        ):
            del row["retirement_at"]

        price = result.prices.get(model_id)
        if price is not None:
            tier = price.tiers[0]
            row["input_token_price_per_m"] = tier.prompt_micro_per_m
            row["output_token_price_per_m"] = tier.completion_micro_per_m
            if tier.prompt_cached_micro_per_m is not None:
                row["cached_input_token_price_per_m"] = tier.prompt_cached_micro_per_m
            else:
                row.pop("cached_input_token_price_per_m", None)
            updated.append(model_id)
        present_rows[model_id] = row

    refreshed_rows = reconcile_manifest_tombstones(
        rows,
        present_rows,
        priced_ids=set(result.prices),
        source=result.source,
    )
    guarded = guard_manifest_prune(rows, refreshed_rows, provider_slug=SLUG)
    if guarded is rows:
        return ["wafer: kept old manifest (mass-prune guard)"]

    # Wafer's authenticated /v1/models feed is both the availability and
    # pricing source. Rebuild the provider supplement from that feed so
    # retired models become reversible tombstones without losing metadata.
    rows[:] = refreshed_rows
    previous_ids = set(existing_by_id)
    current_ids = {
        row["id"]
        for row in refreshed_rows
        if isinstance(row.get("id"), str)
    }
    appended = sorted(current_ids - previous_ids)
    refreshed_by_id = {
        row["id"]: row
        for row in refreshed_rows
        if isinstance(row, dict) and isinstance(row.get("id"), str)
    }
    tombstoned = sorted(
        model_id
        for model_id, old_row in existing_by_id.items()
        if old_row.get("routable") is not False
        and refreshed_by_id.get(model_id, {}).get("routable") is False
    )

    raw["_about"] = (
        "Provider-native supplement for Wafer serverless API. Refreshed "
        "hourly from Wafer's OpenAI-compatible /v1/models feed."
    )
    raw["source"] = URL
    raw["generated_at"] = (
        datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    )
    raw["model_count"] = len(rows)
    MANIFEST_PATH.write_text(
        json.dumps(raw, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    changes: list[str] = []
    if appended:
        changes.append(f"appended {len(appended)}")
    if tombstoned:
        changes.append(f"tombstoned {len(tombstoned)} unavailable")
    suffix = f", {', '.join(changes)}" if changes else ""
    return [f"wafer: refreshed provider_models/wafer.json ({len(updated)} priced rows{suffix})"]
