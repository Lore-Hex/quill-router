"""Price one explicitly requested Featherless chat model. Never populate the catalog."""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal
from functools import lru_cache
from threading import BoundedSemaphore
from typing import Any
from urllib.parse import quote

from trusted_router import refreshed_data
from trusted_router.catalog import FEATHERLESS_QUOTE, MODEL_ENDPOINTS, MODELS, effective_endpoint
from trusted_router.catalog_data import Model, ModelEndpoint
from trusted_router.featherless_listing import listing_rates, valid_native
from trusted_router.pricing import _customer_price, _flat_tier
from trusted_router.provider_contracts import provider_route_reviewed_hold
from trusted_router.provider_lifecycle import provider_model_retired

PREFIX = "featherless/"
SUFFIX = "@featherless/prepaid"
SNAPSHOT_REASON = "featherless_quote"
_LOOKUPS = BoundedSemaphore(8)
_DISCOVERY = BoundedSemaphore(2)


@lru_cache(maxsize=1)
def directory() -> tuple[str, dict[str, str]]:
    """Exact names from the weekly account inventory, indexed for display and eligibility."""
    path = refreshed_data.DIRECTORY / "featherless_directory.json"
    snapshot = json.loads(path.read_text(encoding="utf-8"))
    return snapshot["as_of"], {name: name.casefold() for name in snapshot["names"]}


@lru_cache(maxsize=1)
def _regular() -> dict[str, str]:
    path = refreshed_data.PROVIDER_MODELS / "featherless.json"
    return {row["upstream_id"]: row["id"] for row in json.loads(path.read_text())["models"]
            if row.get("upstream_id")}


def _fetch(native: str, *, discovery: bool) -> Any:
    # Catalog readers include the offline billing verifier. They must not
    # import HTTP, storage or application modules to read a catalog.
    import httpx

    from trusted_router.errors import api_error
    from trusted_router.types import ErrorType

    # An anonymous GET to one fixed host. Never forward user headers, the
    # inference key, prompt, or provider credentials. Bound work on a cold miss.
    capacity = _DISCOVERY if discovery else _LOOKUPS
    if not capacity.acquire(blocking=False):
        raise api_error(503, "Featherless price lookup busy", ErrorType.SERVICE_UNAVAILABLE)
    try:
        deadline = time.monotonic() + 3
        with httpx.stream(
            "GET", f"https://api.featherless.ai/v1/models/{quote(native, safe='')}",
            headers={"Accept": "application/json", "Accept-Encoding": "identity"},
            timeout=2.5, trust_env=False, follow_redirects=False,
        ) as response:
            if response.status_code == 404:
                return None
            response.raise_for_status()
            data = bytearray()
            for chunk in response.iter_raw():
                if time.monotonic() > deadline:
                    raise ValueError("model detail exceeded deadline")
                if len(data) + len(chunk) > 65536:
                    raise ValueError("oversized model detail")
                data.extend(chunk)
            return json.loads(data, parse_float=Decimal)
    except (httpx.HTTPError, ValueError, RecursionError) as exc:
        raise api_error(503, "Featherless price lookup unavailable", ErrorType.SERVICE_UNAVAILABLE) from exc
    finally:
        capacity.release()


def _endpoint(mid: str, prompt: int, completion: int, cached: int | None, *,
              context: int, limit: int | None, tools: bool) -> ModelEndpoint:
    tiers = _flat_tier(prompt, completion, cached)
    return ModelEndpoint(
        id=mid + SUFFIX, model_id=mid, provider="featherless", upstream_id=mid[len(PREFIX):],
        usage_type="Credits", context_length=context, max_completion_tokens=limit,
        input_modalities=("text",), supported_parameters=("max_tokens", "tools") if tools else ("max_tokens",),
        prompt_price_microdollars_per_million_tokens=prompt,
        completion_price_microdollars_per_million_tokens=completion,
        published_prompt_price_microdollars_per_million_tokens=prompt,
        published_completion_price_microdollars_per_million_tokens=completion,
        price_tiers=tiers, published_price_tiers=tiers,
    )


def _parse(native: str, row: Any) -> ModelEndpoint | None:
    if not isinstance(row, dict) or row.get("id") != native:
        return None
    # Public detail normally omits account eligibility. Never interpret an
    # omission as permission for a name outside the authenticated inventory.
    if "available_on_current_plan" in row:
        if row["available_on_current_plan"] is not True:
            return None
    elif native not in directory()[1]:
        return None
    tasks = row.get("tasks")
    if (row.get("status") != "active" or not isinstance(tasks, list)
            or not ("text-generation" in tasks or "image-text-to-text" in tasks)):
        return None
    rates = listing_rates(row)
    if rates is None:
        return None
    prompt, completion, cached = rates
    return _endpoint(
        PREFIX + native, _customer_price(prompt), _customer_price(completion),
        _customer_price(cached) if cached is not None else None,
        context=row["context_length"], limit=row.get("max_completion_tokens"),
        tools=row.get("features", {}).get("tool_use") is True,
    )


@lru_cache(maxsize=256)
def _preview(native: str, bucket: int) -> ModelEndpoint | None:
    # Public previews only. A paid authorization must never reuse this result.
    return _parse(native, _fetch(native, discovery=True))


def _quote(mid: str, *, discovery: bool, at: datetime | None = None) -> ModelEndpoint | None:
    native = mid[len(PREFIX):]
    if not valid_native(native):
        return None
    canonical = _regular().get(native)
    if (provider_route_reviewed_hold("featherless", canonical or mid, native)
            or provider_model_retired("featherless", canonical or mid, native)):
        return None
    if canonical:
        # Prefixing an already curated name must never bypass a hold or
        # change its qualified price, including negotiated cache discounts.
        model = MODELS.get(canonical)
        regular = MODEL_ENDPOINTS.get(canonical + SUFFIX)
        if (model is None or not model.supports_chat or model.supports_rerank
                or regular is None or regular.upstream_id != native or not regular.catalog_is_current(at=at)
                or "text" not in (regular.input_modalities or model.input_modalities)):
            return None
        regular = effective_endpoint(regular, at=at)
        if (len(regular.price_tiers) != 1 or regular.request_price_microdollars
                or regular.output_token_price_per_m_by_resolution):
            return None
        tier, = regular.price_tiers
        if tier.max_prompt_tokens is not None:
            return None
        # Offer only what the frozen, single-tier chat route can reproduce.
        return _endpoint(
            mid, tier.prompt_price_microdollars_per_million_tokens,
            tier.completion_price_microdollars_per_million_tokens,
            tier.prompt_cached_price_microdollars_per_million_tokens,
            context=regular.effective_context_length(model), limit=regular.max_completion_tokens,
            tools="tools" in regular.supported_parameters,
        )
    if discovery:
        return _preview(native, int(time.monotonic() // 15))
    return _parse(native, _fetch(native, discovery=False))


@contextmanager
def quoted(mid: str, *, discovery: bool = False, at: datetime | None = None) -> Iterator[ModelEndpoint | None]:
    """Scope exactly one price to the synchronous request, never to another user."""
    if not mid or not mid.startswith(PREFIX):
        yield None
        return
    endpoint = _quote(mid, discovery=discovery, at=at)
    token = FEATHERLESS_QUOTE.set((as_model(endpoint), endpoint) if endpoint else None)
    try:
        yield endpoint
    finally:
        FEATHERLESS_QUOTE.reset(token)


def frozen(authorization: Any, endpoint_id: str) -> ModelEndpoint | None:
    """Rebuild a route from server-stored terms without consulting Featherless."""
    from trusted_router.stage_d import parse_pricing_snapshot, pricing_candidate_for_endpoint

    mid = authorization.model_id
    if (authorization.stage_d_reason != SNAPSHOT_REASON or not authorization.pricing_snapshot
            or authorization.provider != "featherless" or authorization.usage_type != "Credits"
            or endpoint_id != mid + SUFFIX or authorization.endpoint_id != endpoint_id):
        return None
    document = parse_pricing_snapshot(authorization.pricing_snapshot)
    candidate = pricing_candidate_for_endpoint(document, endpoint_id)
    tier, = candidate["tiers"]
    rates = tier["rates"]
    return _endpoint(
        mid, rates["input_micro_per_million"], rates["output_micro_per_million"],
        rates["cached_input_micro_per_million"], **document["featherless"],
    )


def as_model(endpoint: ModelEndpoint) -> Model:
    return Model(
        id=endpoint.model_id, name=endpoint.upstream_id or endpoint.model_id,
        provider=endpoint.provider, upstream_id=endpoint.upstream_id,
        prepaid_available=True, byok_available=False,
        context_length=endpoint.context_length, max_completion_tokens=endpoint.max_completion_tokens,
        input_modalities=endpoint.input_modalities or ("text",),
        supported_parameters=endpoint.supported_parameters,
        prompt_price_microdollars_per_million_tokens=endpoint.prompt_price_microdollars_per_million_tokens,
        completion_price_microdollars_per_million_tokens=endpoint.completion_price_microdollars_per_million_tokens,
        published_prompt_price_microdollars_per_million_tokens=endpoint.published_prompt_price_microdollars_per_million_tokens,
        published_completion_price_microdollars_per_million_tokens=endpoint.published_completion_price_microdollars_per_million_tokens,
        price_tiers=endpoint.price_tiers, published_price_tiers=endpoint.published_price_tiers,
    )
