"""Explicit router-brand and upstream catalog aliases; no fuzzy model matching."""

import json
from collections.abc import Iterable
from typing import Any

_OPENROUTER_MODEL_ID_ALIASES = {
    "amazon-fmr/ergo": "amazon/ergo",
    # Published from Mistral's native catalog before OpenRouter listed it.
    "mistralai/mistral-large-4-0": "mistralai/mistral-large-4",
}

# The four previously sold Global IDs now use EU credentials and prices.
# Never infer a match or substitute a rolling profile when a pin retires.
DECISION_EU_MIGRATION = {
    f"{prefix}/{native}": f"decisionmodelsio-eu/{native}"
    for prefix in ("decisionmodelsio", "system1models")
    for native in ("s1-fast", "s1-fast-2", "s1-pro", "s1-pro-3")
}

_ROUTER_MODEL_ID_ALIASES = {
    **DECISION_EU_MIGRATION,
    "stealth/red-dolphin": "stealth/eliza-quark",
    # Reviewed OpenRouter request slugs. Match checkpoint identity, never a
    # nearest name, a moving "~" alias, or the base of a billing/privacy variant.
    "amazon/ergo-1.0": "amazon/ergo",
    "deepseek/deepseek-chat": "deepseek/deepseek-v3",
    "deepseek/deepseek-chat-v3-0324": "deepseek/deepseek-v3-0324",
    "deepseek/deepseek-chat-v3.1": "deepseek/deepseek-v3.1",
    "meta-llama/llama-4-scout": "meta-llama/llama-4-scout-17b-16e-instruct",
    "meta/muse-glimmer-30b": "meta-models/muse-glimmer-30b",
    "mistralai/mistral-large-4-0": "mistralai/mistral-large-4",
    "mistralai/mistral-medium-3-5": "mistralai/mistral-medium-3.5-128b",
    "mistralai/mistral-nemo": "mistralai/mistral-nemo-instruct-2407",
    "mistralai/mistral-small-3.2-24b-instruct": "mistralai/mistral-small-3.2-24b-instruct-2506",
    "nousresearch/hermes-4-405b": "NousResearch/Hermes-4-405B",
    "qwen/qwen-2.5-72b-instruct": "qwen/qwen2.5-72b-instruct",
    "qwen/qwen-2.5-coder-32b-instruct": "qwen/qwen2.5-coder-32b-instruct",
    "qwen/qwen3-235b-a22b-2507": "qwen/qwen3-235b-a22b-instruct-2507",
    "qwen/qwen3-coder": "qwen/qwen3-coder-480b-a35b-instruct",
    "amazon-fmr/ergo": "amazon/ergo",
    "minimax/minimax-m3-1-flash": "minimax/minimax-m3.1-flash",
    "z-ai/glm-5.3-flash-uncensored": "z-ai/glm-5-3-flash-uncensored",
}


def canonical_openrouter_model_id(model_id: str) -> str:
    """Keep established public IDs when OpenRouter uses a different spelling.

    Apply only to catalog model IDs, never endpoint-native request IDs.
    """
    return _OPENROUTER_MODEL_ID_ALIASES.get(model_id, model_id)


def _openrouter_endpoints_with_native_ids(row: dict[str, Any]) -> list[dict[str, Any]]:
    # Pin the fallback before replacing the row ID, without modifying the feed.
    return [
        {**endpoint, "model_id": endpoint.get("model_id") or row["id"]}
        for endpoint in row.get("endpoints") or []
        if isinstance(endpoint, dict)
    ]


def merge_openrouter_model_rows(raw_models: Iterable[object]) -> list[dict[str, Any]]:
    """Canonicalize feed rows without losing native IDs or provider metadata.

    A canonical row supplies model metadata and wins endpoint conflicts with
    alias rows. Otherwise raw ID and JSON content break ties deterministically.
    Unrelated, non-colliding rows retain their existing endpoint order/content.
    """
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in raw_models:
        if isinstance(row, dict) and isinstance(model_id := row.get("id"), str):
            grouped.setdefault(canonical_openrouter_model_id(model_id), []).append(row)

    models: list[dict[str, Any]] = []
    for model_id, rows in sorted(grouped.items()):
        if len(rows) == 1:
            row = rows[0]
            models.append(row if row["id"] == model_id else {
                **row, "id": model_id, "endpoints": _openrouter_endpoints_with_native_ids(row),
            })
            continue
        rows = sorted(rows, key=lambda row: (
            row["id"] != model_id, row["id"], json.dumps(row, sort_keys=True),
        ))
        endpoints: dict[str, dict[str, Any]] = {}
        for row in rows:
            for endpoint in _openrouter_endpoints_with_native_ids(row):
                slug = endpoint.get("tr_provider_slug")
                if isinstance(slug, str):
                    endpoints.setdefault(slug, endpoint)
        models.append({
            **rows[0], "id": model_id,
            "endpoints": [endpoints[slug] for slug in sorted(endpoints)],
        })
    return models


# The router's own model namespace: its programs, meta-routers, tiers and
# private aliases, never a provider's model. Authorize's native Batch
# eligibility and async settlement's requested-model rule both read it here.
ROUTER_MODEL_NAMESPACE = "trustedrouter/"


def names_router_model(model_id: str) -> bool:
    """Whether a requested model id is in the router's own namespace."""
    return model_id.strip().lower().startswith(ROUTER_MODEL_NAMESPACE)


def canonical_router_model_id(model_id: str) -> str:
    model_id = _ROUTER_MODEL_ID_ALIASES.get(model_id, model_id)
    publisher, separator, native_id = model_id.partition("/")
    if publisher in {"system1models", "system1models-eu"} and separator:
        return publisher.replace("system1models", "decisionmodelsio") + "/" + native_id
    if model_id.startswith("nyte/"):
        model_id = "trustedrouter/" + model_id.removeprefix("nyte/")
    base, separator, variant = model_id.partition(":")
    if base == "trustedrouter/auto-routing":
        return "trustedrouter/auto" + separator + variant
    return model_id


def router_model_aliases(model_id: str) -> list[str]:
    if model_id in DECISION_EU_MIGRATION:
        return []
    explicit_aliases = [alias for alias, canonical in _ROUTER_MODEL_ID_ALIASES.items() if canonical == model_id]
    publisher, separator, native_id = model_id.partition("/")
    if publisher in {"decisionmodelsio", "decisionmodelsio-eu"} and separator:
        return [publisher.replace("decisionmodelsio", "system1models") + "/" + native_id, *explicit_aliases]
    if explicit_aliases:
        return explicit_aliases
    if not model_id.startswith("trustedrouter/"):
        return []
    aliases = ["nyte/" + model_id.removeprefix("trustedrouter/")]
    if model_id == "trustedrouter/auto":
        aliases.extend(("trustedrouter/auto-routing", "nyte/auto-routing"))
    return aliases
