"""Compact, endpoint-scoped data contract for the public model picker.

The full OpenRouter-compatible catalog intentionally contains rich endpoint
metadata and is too large for a marketing-page dependency. This module emits
only the facts the picker needs, while preserving the exact provider,
credential path, privacy tier, and integer microdollar price for every route.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from trusted_router.ai_iq import ai_iq_catalog_payload
from trusted_router.catalog import (
    ADVANCED_MODEL_ID,
    ADVISOR_MODEL_ID,
    AUTO_MODEL_ID,
    CHEAP_MODEL_ID,
    CONFIDENTIAL_MODEL_ID,
    E2E_MODEL_ID,
    EFFICIENT_MODEL_ID,
    EU_MODEL_ID,
    FAST_MODEL_ID,
    FRONTIER_MODEL_ID,
    META_MODEL_IDS,
    MODELS,
    ORCHESTRATION_PRIMITIVE_MODEL_IDS,
    PRIVACY_TIER_LABELS,
    PROFESSIONAL_MODEL_ID,
    PROVIDERS,
    ROUTING_MODEL_ALIAS_TARGETS,
    ROUTING_MODEL_MIN_PRIVACY_TIERS,
    SYNTH_MODEL_ID,
    TIER_MODEL_ORDERS,
    TRUSTED_MODEL_ID,
    VERIFIED_MODEL_ID,
    ZDR_MODEL_ID,
    Model,
    ModelEndpoint,
    endpoint_confidential_compute,
    endpoint_e2ee,
    endpoint_privacy_tier,
    endpoint_provider_policy_url,
    endpoint_stores_content,
    endpoint_zero_data_retention,
    endpoints_for_model,
    model_open_weights,
    model_to_openrouter_shape,
    offers_chat,
)
from trusted_router.homepage import public_catalog_claim
from trusted_router.measured import measured_snapshot
from trusted_router.seo_meta import provider_link_rel
from trusted_router.storage_models import utcnow

_ROUTE_IDS = (
    AUTO_MODEL_ID,
    FAST_MODEL_ID,
    CHEAP_MODEL_ID,
    *TIER_MODEL_ORDERS,
    EU_MODEL_ID,
    ZDR_MODEL_ID,
    E2E_MODEL_ID,
    VERIFIED_MODEL_ID,
    CONFIDENTIAL_MODEL_ID,
    SYNTH_MODEL_ID,
    ADVISOR_MODEL_ID,
    TRUSTED_MODEL_ID,
)

_ROUTE_DESCRIPTIONS = {
    AUTO_MODEL_ID: (
        "Ranks configured model candidates and rolls over across healthy providers. "
        "No upstream privacy floor is implied."
    ),
    FAST_MODEL_ID: (
        "Prefers healthy candidates with low measured time to first token and keeps fallback. "
        "No upstream privacy floor is implied."
    ),
    CHEAP_MODEL_ID: (
        "Chooses from the lowest-cost paid candidates. No upstream privacy floor is implied."
    ),
    FRONTIER_MODEL_ID: (
        "Fixed frontier model pool with ordered fallback. No upstream privacy floor is implied."
    ),
    ADVANCED_MODEL_ID: (
        "Fixed advanced model pool with ordered fallback. No upstream privacy floor is implied."
    ),
    PROFESSIONAL_MODEL_ID: (
        "Fixed professional model pool with ordered fallback. No upstream privacy floor is implied."
    ),
    EFFICIENT_MODEL_ID: (
        "Fixed efficient model pool with ordered fallback. No upstream privacy floor is implied."
    ),
    EU_MODEL_ID: (
        "Prefers EU-focused providers. Use the EU regional API hostname when gateway region "
        "also matters."
    ),
    ZDR_MODEL_ID: "Enforces a zero-retention or stronger provider endpoint for every attempt.",
    E2E_MODEL_ID: (
        "Requires verified provider confidential compute, end-to-end encryption and explicit zero data retention."
    ),
    VERIFIED_MODEL_ID: (
        "Preferred name for the same verified compute, provider-E2EE and explicit-ZDR route pool."
    ),
    CONFIDENTIAL_MODEL_ID: (
        "Readable alias for the same verified compute, provider-E2EE and explicit-ZDR route pool."
    ),
    TRUSTED_MODEL_ID: (
        "Verified inference only from operators selected by TrustedRouter "
        "for operator physical security and reliability history. Every fallback stays in this tier."
    ),
    SYNTH_MODEL_ID: (
        "Runs a model panel, judge, and synthesizer. Every inner inference call is billable."
    ),
    ADVISOR_MODEL_ID: (
        "Runs a worker with optional advisor calls. Every inner inference call is billable."
    ),
}

_DIMENSION_TAGS = {
    "abstract-reasoning": "reasoning",
    "mathematical-reasoning": "math",
    "scientific-reasoning": "science",
    "frontend-engineering": "coding",
    "backend-engineering": "coding",
    "computer-use": "agentic",
    "reliability": "reliable",
    "multimodal": "vision",
}

_AI_IQ_TASK_OUTPUT_TOKENS = 1_000
_AI_IQ_SPEED_URL = "https://aiiq.org/speed/"


def choose_catalog_payload(*, test_mode: bool = False) -> dict[str, Any]:
    catalog_models = _public_chat_models()
    quality = ai_iq_catalog_payload(
        (model.id for model in catalog_models),
        test_mode=test_mode,
    )
    measured = measured_snapshot(test_mode=test_mode)
    payload = build_choose_catalog_payload(
        catalog_models=catalog_models,
        quality_models=quality.get("models", {}),
        quality_updated_at=quality.get("updated_at", ""),
        measured=measured,
    )
    payload["catalog_breadth_label"] = public_catalog_claim()
    return payload


def build_choose_catalog_payload(
    *,
    catalog_models: list[Model],
    quality_models: Mapping[str, Mapping[str, Any]],
    quality_updated_at: str,
    measured: Mapping[str, Any],
) -> dict[str, Any]:
    measured_by_route = {
        (str(row.get("model", "")), str(row.get("provider", ""))): row
        for row in measured.get("models", [])
        if isinstance(row, Mapping)
    }
    models: list[dict[str, Any]] = []
    catalog_route_count = 0
    catalog_provider_slugs: set[str] = set()
    for model in catalog_models:
        endpoints = list(endpoints_for_model(model.id))
        catalog_route_count += len(endpoints)
        catalog_provider_slugs.update(endpoint.provider for endpoint in endpoints)
        quality = quality_models.get(model.id)
        if quality is None or not endpoints or _positive_quality_score(quality) is None:
            continue
        endpoint_rows = [
            _endpoint_row(
                model.id,
                endpoint,
                measured_by_route.get((model.id, endpoint.provider)),
            )
            for endpoint in endpoints
        ]
        endpoint_rows.sort(
            key=lambda row: (
                -int(row["privacy_tier"]),
                int(row["prompt_price_microdollars_per_million_tokens"])
                + int(row["completion_price_microdollars_per_million_tokens"]),
                str(row["provider"]),
                str(row["usage_type"]),
            )
        )
        models.append(
            {
                "id": model.id,
                "name": model.name,
                "context_length": model.context_length,
                "open_weights": model_open_weights(model),
                "quality": _quality_row(quality),
                "tags": _model_tags(model.id, quality),
                "endpoints": endpoint_rows,
            }
        )

    models.sort(
        key=lambda row: (
            -int(row["quality"]["score"]),
            str(row["name"]).lower(),
            str(row["id"]),
        )
    )
    return {
        "generated_at": utcnow().isoformat().replace("+00:00", "Z"),
        "quality_updated_at": quality_updated_at,
        "performance_updated_at": str(measured.get("generated_at", "")),
        "catalog_model_count": len(catalog_models),
        "catalog_provider_count": len(catalog_provider_slugs),
        "catalog_route_count": catalog_route_count,
        "evaluated_model_count": len(models),
        "models": models,
        "routes": [_meta_route_row(route_id) for route_id in _ROUTE_IDS if route_id in MODELS],
        "privacy_tiers": [
            {"tier": tier, "label": label} for tier, label in sorted(PRIVACY_TIER_LABELS.items())
        ],
    }


def _public_chat_models() -> list[Model]:
    return sorted(
        (
            model
            for model in MODELS.values()
            if model.id not in META_MODEL_IDS
            and offers_chat(model)
            and not model.hidden_public_metadata
            and endpoints_for_model(model.id)
        ),
        key=lambda model: model.id,
    )


def _endpoint_row(
    model_id: str,
    endpoint: ModelEndpoint,
    measured: Mapping[str, Any] | None,
) -> dict[str, Any]:
    provider = PROVIDERS[endpoint.provider]
    tier = endpoint_privacy_tier(endpoint)
    policy_url = endpoint_provider_policy_url(endpoint)
    performance = None
    if measured is not None:
        performance = {
            "sample_count": int(measured.get("sample_count") or 0),
            "uptime": measured.get("uptime"),
            "p50_ttft_ms": measured.get("p50_ttft_ms"),
            "last_seen": measured.get("last_seen"),
        }
    return {
        "provider": endpoint.provider,
        "provider_name": provider.name,
        "usage_type": endpoint.usage_type,
        "privacy_tier": tier,
        "privacy_tier_label": PRIVACY_TIER_LABELS[tier],
        "stores_content": endpoint_stores_content(endpoint),
        "zero_data_retention": endpoint_zero_data_retention(endpoint),
        "confidential_compute": endpoint_confidential_compute(endpoint),
        "e2ee": endpoint_e2ee(endpoint),
        "provider_policy_url": policy_url,
        "provider_policy_rel": provider_link_rel(policy_url),
        "prompt_price_microdollars_per_million_tokens": (
            endpoint.prompt_price_microdollars_per_million_tokens
        ),
        "completion_price_microdollars_per_million_tokens": (
            endpoint.completion_price_microdollars_per_million_tokens
        ),
        "performance": performance,
    }


def _quality_row(quality: Mapping[str, Any]) -> dict[str, Any]:
    dimensions = quality.get("dimensions")
    return {
        "score": int(quality.get("iq") or 0),
        "rank": int(quality["rank"]) if quality.get("rank") is not None else None,
        "url": str(quality.get("url") or ""),
        "source": "AI IQ",
        "dimensions": dict(dimensions) if isinstance(dimensions, Mapping) else {},
        "task_speed": _task_speed_row(quality),
    }


def _task_speed_row(quality: Mapping[str, Any]) -> dict[str, Any] | None:
    speed = quality.get("speed")
    if not isinstance(speed, Mapping):
        return None
    response_time = _positive_number(speed.get("response_time_seconds"))
    throughput = _positive_number(speed.get("median_tokens_per_second"))
    if response_time is None or throughput is None:
        return None
    completion_time = response_time + (_AI_IQ_TASK_OUTPUT_TOKENS / throughput)
    return {
        "response_time_seconds": round(response_time, 2),
        "median_tokens_per_second": round(throughput, 2),
        "task_output_tokens": _AI_IQ_TASK_OUTPUT_TOKENS,
        "completion_time_seconds": round(completion_time, 2),
        "source": "AI IQ",
        "url": _AI_IQ_SPEED_URL,
    }


def _positive_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float) or value <= 0:
        return None
    return float(value)


def _positive_quality_score(quality: Mapping[str, Any]) -> int | None:
    value = quality.get("iq")
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and value > 0:
        return int(value)
    return None


def _model_tags(model_id: str, quality: Mapping[str, Any]) -> list[str]:
    dimensions = quality.get("dimensions")
    ranked_dimensions: list[tuple[str, int]] = []
    if isinstance(dimensions, Mapping):
        for name, value in dimensions.items():
            if isinstance(value, int | float):
                ranked_dimensions.append((str(name), int(value)))
    ranked_dimensions.sort(key=lambda item: (-item[1], item[0]))
    tags: list[str] = []
    for name, _score in ranked_dimensions:
        tag = _DIMENSION_TAGS.get(name, name.replace("-", " "))
        if tag not in tags:
            tags.append(tag)
    lowered = model_id.lower()
    for needle, tag in (
        ("coder", "coding"),
        ("code", "coding"),
        ("vision", "vision"),
        ("-vl", "vision"),
        ("reason", "reasoning"),
        ("prover", "math"),
    ):
        if needle in lowered and tag not in tags:
            tags.insert(0, tag)
    return tags[:5]


def _meta_route_row(model_id: str) -> dict[str, Any]:
    shape = model_to_openrouter_shape(MODELS[model_id])
    trustedrouter = shape["trustedrouter"]
    assert isinstance(trustedrouter, dict)
    canonical_model_id = ROUTING_MODEL_ALIAS_TARGETS.get(model_id, model_id)
    floor = ROUTING_MODEL_MIN_PRIVACY_TIERS.get(canonical_model_id, 0)
    component_usage = model_id in ORCHESTRATION_PRIMITIVE_MODEL_IDS
    return {
        "id": model_id,
        "name": model_id.removeprefix("trustedrouter/"),
        "description": _ROUTE_DESCRIPTIONS[model_id],
        "min_privacy_tier": floor,
        "min_privacy_label": PRIVACY_TIER_LABELS[floor],
        "pricing_mode": "component_usage" if component_usage else "selected_route",
        "prompt_price_min_microdollars_per_million_tokens": (
            None
            if component_usage
            else trustedrouter["prompt_price_microdollars_per_million_tokens"]
        ),
        "prompt_price_max_microdollars_per_million_tokens": (
            None
            if component_usage
            else trustedrouter.get(
                "prompt_price_max_microdollars_per_million_tokens",
                trustedrouter["prompt_price_microdollars_per_million_tokens"],
            )
        ),
        "completion_price_min_microdollars_per_million_tokens": (
            None
            if component_usage
            else trustedrouter["completion_price_microdollars_per_million_tokens"]
        ),
        "completion_price_max_microdollars_per_million_tokens": (
            None
            if component_usage
            else trustedrouter.get(
                "completion_price_max_microdollars_per_million_tokens",
                trustedrouter["completion_price_microdollars_per_million_tokens"],
            )
        ),
        "candidate_count": len(trustedrouter.get("auto_candidates") or []),
    }
