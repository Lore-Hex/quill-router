"""Bounded, content-free observer of inbound provider selection, not effective policy."""
from __future__ import annotations

import json
import logging
from typing import Any

from trusted_router.catalog import MODELS, PROVIDERS
from trusted_router.catalog_data import PRIVACY_TIER_ALIASES
from trusted_router.routing import _PROVIDER_ALIASES, _PROVIDER_GROUP_ALIASES

logger = logging.getLogger(__name__)
_USAGE = frozenset({"credits", "credit", "prepaid", "byok", "bring-your-own-key"})
_SORT = frozenset({"price", "latency", "throughput"})
_PRESENCE_ONLY = (
    "country", "headquarters_country", "jurisdiction", "max_price", "preferred_max_latency",
    "preferred_min_throughput", "provider_country",
)


def _word(value: object) -> str:
    return value.strip().lower() if isinstance(value, str) and len(value) <= 64 else ""


def projection(raw: dict[str, Any] | None, top_fallbacks: object) -> dict[str, Any]:
    params: dict[str, Any] = {}
    raw = raw or {}
    for field in ("only", "order", "ignore"):
        value = raw.get(field)
        if value is None:
            continue
        if isinstance(value, str) and len(value) <= 2048:
            value = [v for v in value.split(",") if v.strip()]
        if not isinstance(value, list) or len(value) > 32:
            params[field] = "unrecorded"
            continue
        slugs = [_word(v).replace("_", "-").replace(" ", "-") for v in value]
        params[field] = slugs if all(
            s in PROVIDERS or s in _PROVIDER_ALIASES or s in _PROVIDER_GROUP_ALIASES for s in slugs
        ) else "unrecorded"
    for field in ("allow_fallbacks", "zdr", "require_parameters"):
        if isinstance(raw.get(field), bool):
            params[field] = raw[field]
    if isinstance(top_fallbacks, bool):
        params["top_level_allow_fallbacks"] = top_fallbacks
    for field, choices in (
        ("min_privacy", PRIVACY_TIER_ALIASES), ("data_collection", {"allow", "deny"}),
        ("billing", _USAGE), ("usage", _USAGE), ("usage_type", _USAGE),
    ):
        if raw.get(field) is not None:
            word = _word(raw[field])
            params[field] = word if word in choices else "unrecorded"
    sort = raw.get("sort")
    if isinstance(sort, dict):
        params["sort"] = {k: _word(sort[k]) if _word(sort[k]) in choices else "unrecorded"
                          for k, choices in (("by", _SORT), ("sort", _SORT), ("strategy", _SORT),
                                             ("partition", {"model", "none"})) if k in sort}
    elif sort is not None:
        params["sort"] = _word(sort) if _word(sort) in _SORT else "unrecorded"
    other = [k for k in _PRESENCE_ONLY if raw.get(k) is not None]
    if other:
        params["other_filters_present"] = other
    return params


def record(generation_id: str, raw: dict[str, Any] | None, top_fallbacks: object, models: list[str] | None,
           primary: str, eligible_providers: int) -> None:
    if not logger.isEnabledFor(logging.INFO):
        return
    try:
        params = projection(raw, top_fallbacks)
        if models is not None:
            params["models"] = models if len(models) <= 32 and all(
                len(m) <= 192 and m in MODELS for m in models
            ) else "unrecorded"
        event = {"v": 1, "source": "python", "generation_id": generation_id,
                 "primary": primary if primary in PROVIDERS else "unrecorded",
                 "eligible_providers": eligible_providers, "params": params}
        logger.info("gateway.provider_choice %s", json.dumps(event, separators=(",", ":")))
    except Exception:  # noqa: BLE001 - telemetry must not change a committed admission
        logger.debug("gateway.provider_choice unavailable")
