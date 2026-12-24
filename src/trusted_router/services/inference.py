"""Inference service: chat/stream/messages runners.

The runners delegate financial bookkeeping to `inference_quota` (which owns
QuotaTicket / reserved_quota / apply_authorization_outcome) and HTTP-error
mapping to `inference_errors` (provider_http_error, default_provider_secret_ref,
rollover helpers). This file stays focused on transport: pulling responses
from the provider client, recording the generation row, and walking the
fallback candidate list.
"""

from __future__ import annotations

import copy
from collections.abc import AsyncIterator, Callable
from dataclasses import is_dataclass, replace
from typing import Any

from fastapi import HTTPException, Request

from trusted_router.adapter import resolve_max_output_tokens
from trusted_router.auth import Principal
from trusted_router.catalog import (
    MODELS,
    PROVIDERS,
    Model,
    auto_candidate_models,
    effective_endpoint,
    endpoint_for_id,
)
from trusted_router.config import Settings
from trusted_router.errors import api_error
from trusted_router.provider_contracts import provider_input_excludes_cache
from trusted_router.providers import (
    ProviderClient,
    ProviderError,
    estimate_tokens_from_messages,
    estimate_tokens_from_text,
)
from trusted_router.routes.helpers import cost_microdollars
from trusted_router.secrets import LocalKeyFile
from trusted_router.services.inference_errors import (
    all_candidates_failed,
    default_provider_secret_ref,
    http_error_message,
    is_rollover_http_error,
    provider_http_error,
)
from trusted_router.services.inference_quota import (
    QuotaTicket,
    apply_authorization_outcome,
    reserved_quota,
)
from trusted_router.stage_d import (
    endpoint_cost_microdollars_from_candidate,
    endpoint_pricing_candidate,
)
from trusted_router.storage import STORE, Generation
from trusted_router.types import UsageType


def _normalize_prompt_accounting(model: Model, result: Any) -> tuple[int, int, int, int, int]:
    """Normalize prompt counts using the same provider rule as gateway settle."""
    input_tokens = max(int(result.input_tokens), 0)
    cache_read = max(int(getattr(result, "cached_input_tokens", 0) or 0), 0)
    cache_creation = max(int(getattr(result, "cache_creation_input_tokens", 0) or 0), 0)
    cache_creation_1h = min(
        max(int(getattr(result, "cache_creation_1h_input_tokens", 0) or 0), 0),
        cache_creation,
    )
    if cache_read or cache_creation:
        if provider_input_excludes_cache(model.provider, model.id):
            uncached_input = input_tokens
            total_input = input_tokens + cache_read + cache_creation
        else:
            cache_read = min(input_tokens, cache_read)
            cache_creation = min(input_tokens - cache_read, cache_creation)
            cache_creation_1h = min(cache_creation_1h, cache_creation)
            uncached_input = max(input_tokens - cache_read - cache_creation, 0)
            total_input = input_tokens
    else:
        uncached_input = total_input = input_tokens
    return uncached_input, total_input, cache_read, cache_creation, cache_creation_1h


def _result_with_prompt_tokens(result: Any, total_input: int, cache_read: int) -> Any:
    updates = {}
    if total_input != result.input_tokens:
        updates["input_tokens"] = total_input
    if cache_read != (getattr(result, "cached_input_tokens", 0) or 0):
        updates["cached_input_tokens"] = cache_read
    if not updates:
        return result
    if is_dataclass(result) and not isinstance(result, type):
        return replace(result, **updates)
    copied = copy.copy(result)
    for field, count in updates.items():
        setattr(copied, field, count)
    return copied


def _chat_pricing(client: ProviderClient, model: Model, usage_type: UsageType) -> dict[str, Any]:
    """The prices of the endpoint that serves this chat, read before it is sent.

    A price that changes while the provider answers does not change this
    charge, as at the gateway, which prices at the time of its authorization.
    """
    if client.uses_live_provider(model):
        suffix = "byok" if usage_type.is_byok() else "prepaid"
        endpoint = endpoint_for_id(f"{model.id}@{model.provider}/{suffix}")
        if endpoint is not None:
            return endpoint_pricing_candidate(effective_endpoint(endpoint))
    return endpoint_pricing_candidate(model)


def provider_client(settings: Settings) -> ProviderClient:
    return ProviderClient(LocalKeyFile(settings.local_keys_file), live=settings.enable_live_providers)


async def run_chat_stream(
    body: dict[str, Any],
    model: Model,
    principal: Principal,
    settings: Settings,
    *,
    app_name: str,
    usage_type: UsageType | None = None,
    request: Request | None = None,
) -> AsyncIterator[bytes]:
    async for chunk in _run_stream(
        body,
        model,
        principal,
        settings,
        app_name=app_name,
        usage_type=usage_type,
        request=request,
        stream_provider=lambda client, stream_model, stream_body, state: client.stream_chat(
            stream_model, stream_body, state
        ),
    ):
        yield chunk


async def run_chat_auto_stream(
    body: dict[str, Any],
    principal: Principal,
    settings: Settings,
    *,
    app_name: str,
    request: Request | None = None,
) -> AsyncIterator[tuple[Model, bytes]]:
    async for item in run_chat_candidates_stream(
        body,
        auto_candidate_models(settings.auto_model_order),
        principal,
        settings,
        app_name=app_name,
        request=request,
    ):
        yield item


async def run_chat_candidates_stream(
    body: dict[str, Any],
    candidates: list[Model],
    principal: Principal,
    settings: Settings,
    *,
    app_name: str,
    usage_type: UsageType | None = None,
    request: Request | None = None,
) -> AsyncIterator[tuple[Model, bytes]]:
    errors: list[str] = []
    last_error: HTTPException | None = None
    for index, model in enumerate(candidates):
        candidate_body = {**body, "model": model.id}
        stream = run_chat_stream(
            candidate_body,
            model,
            principal,
            settings,
            app_name=app_name,
            usage_type=usage_type,
            request=request,
        )
        try:
            first = await anext(stream)
        except StopAsyncIteration:
            return
        except HTTPException as exc:
            last_error = exc
            if is_rollover_http_error(exc) and index < len(candidates) - 1:
                errors.append(http_error_message(exc))
                continue
            raise
        yield model, first
        async for chunk in stream:
            yield model, chunk
        return
    if last_error is not None and not errors:
        raise last_error
    raise all_candidates_failed(errors)


async def run_messages_stream(
    body: dict[str, Any],
    model: Model,
    principal: Principal,
    settings: Settings,
    *,
    app_name: str,
    usage_type: UsageType | None = None,
    request: Request | None = None,
) -> AsyncIterator[bytes]:
    async for chunk in _run_stream(
        body,
        model,
        principal,
        settings,
        app_name=app_name,
        usage_type=usage_type,
        request=request,
        stream_provider=lambda client, stream_model, stream_body, state: client.stream_messages(
            stream_model, stream_body, state
        ),
    ):
        yield chunk


async def _run_stream(
    body: dict[str, Any],
    model: Model,
    principal: Principal,
    settings: Settings,
    *,
    app_name: str,
    usage_type: UsageType | None,
    request: Request | None,
    stream_provider: Callable[
        [ProviderClient, Model, dict[str, Any], Any],
        AsyncIterator[bytes],
    ],
) -> AsyncIterator[bytes]:
    assert principal.api_key is not None
    client = provider_client(settings)
    input_estimate = estimate_tokens_from_messages(body.get("messages", []))
    reserve_amount = _estimate_reserve(body, model, input_estimate=input_estimate)
    async with reserved_quota(
        principal,
        model,
        reserve_amount=reserve_amount,
        input_tokens=input_estimate,
        streamed=True,
        region=settings.primary_region,
        usage_type_override=usage_type,
        request=request,
    ) as ticket:
        pricing = _chat_pricing(client, model, ticket.usage_type)
        state = client.new_stream_state(model, body)
        saw_chunk = False
        async for chunk in stream_provider(client, model, body, state):
            saw_chunk = True
            yield chunk
        if not saw_chunk:
            raise ProviderError(model.provider, 502, "empty provider stream")
        result = state.to_result()
        uncached_input, total_input, cache_read, cache_creation, cache_creation_1h = (
            _normalize_prompt_accounting(model, result)
        )
        actual_cost = endpoint_cost_microdollars_from_candidate(
            pricing,
            uncached_input,
            max(int(result.output_tokens), 0),
            cache_read_tokens=cache_read,
            cache_creation_tokens=cache_creation,
            cache_creation_1h_tokens=cache_creation_1h,
        )
        ticket.settle(actual_cost)
        STORE.add_generation(
            Generation.from_chat_result(
                result=_result_with_prompt_tokens(result, total_input, cache_read),
                workspace_id=principal.workspace.id,
                key_hash=principal.api_key.hash,
                model_id=model.id,
                app_name=app_name,
                actual_cost_microdollars=actual_cost,
                usage_type=ticket.usage_type,
                streamed=True,
                provider=model.provider,
                region=settings.primary_region,
            )
        )


async def run_chat(
    body: dict[str, Any],
    model: Model,
    principal: Principal,
    settings: Settings,
    *,
    app_name: str,
    usage_type: UsageType | None = None,
    request: Request | None = None,
) -> tuple[Any, Generation]:
    assert principal.api_key is not None
    client = provider_client(settings)
    input_estimate = estimate_tokens_from_messages(body.get("messages", []))
    reserve_amount = _estimate_reserve(body, model, input_estimate=input_estimate)
    async with reserved_quota(
        principal,
        model,
        reserve_amount=reserve_amount,
        input_tokens=input_estimate,
        streamed=bool(body.get("stream")),
        region=settings.primary_region,
        usage_type_override=usage_type,
        request=request,
    ) as ticket:
        pricing = _chat_pricing(client, model, ticket.usage_type)
        result = await client.chat(model, body)
        uncached_input, total_input, cache_read, cache_creation, cache_creation_1h = (
            _normalize_prompt_accounting(model, result)
        )
        actual_cost = endpoint_cost_microdollars_from_candidate(
            pricing,
            uncached_input,
            max(int(result.output_tokens), 0),
            cache_read_tokens=cache_read,
            cache_creation_tokens=cache_creation,
            cache_creation_1h_tokens=cache_creation_1h,
        )
        ticket.settle(actual_cost)
        generation = Generation.from_chat_result(
            result=_result_with_prompt_tokens(result, total_input, cache_read),
            workspace_id=principal.workspace.id,
            key_hash=principal.api_key.hash,
            model_id=model.id,
            app_name=app_name,
            actual_cost_microdollars=actual_cost,
            usage_type=ticket.usage_type,
            streamed=bool(body.get("stream")),
            provider=model.provider,
            region=settings.primary_region,
        )
        STORE.add_generation(generation)
        return result, generation


def _embedding_input_tokens(body: dict[str, Any]) -> int:
    value = body.get("input", "")
    inputs = value if isinstance(value, list) else [value]
    return sum(estimate_tokens_from_text(str(item)) for item in inputs)


async def run_embeddings(
    body: dict[str, Any],
    model: Model,
    principal: Principal,
    settings: Settings,
    *,
    app_name: str,
    usage_type: UsageType | None = None,
    request: Request | None = None,
) -> tuple[dict[str, Any], Generation]:
    """Embeddings runner — parallels `run_chat` but bills INPUT tokens only
    (no completion phase). Reserves on the estimated input cost, settles on
    the provider-reported `usage.prompt_tokens`, and records a Generation
    with tokens_completion=0."""
    assert principal.api_key is not None
    client = provider_client(settings)
    input_estimate = _embedding_input_tokens(body)
    reserve_amount = cost_microdollars(model, input_estimate, 0)
    async with reserved_quota(
        principal,
        model,
        reserve_amount=reserve_amount,
        input_tokens=input_estimate,
        streamed=False,
        region=settings.primary_region,
        usage_type_override=usage_type,
        request=request,
    ) as ticket:
        result = await client.embeddings(model, body)
        usage = result.get("usage") or {}
        actual_input_tokens = int(usage.get("prompt_tokens") or input_estimate)
        actual_cost = cost_microdollars(model, actual_input_tokens, 0)
        ticket.settle(actual_cost)
        generation = Generation.from_embeddings_result(
            result=result,
            workspace_id=principal.workspace.id,
            key_hash=principal.api_key.hash,
            model_id=model.id,
            app_name=app_name,
            actual_cost_microdollars=actual_cost,
            usage_type=ticket.usage_type,
            input_tokens=actual_input_tokens,
            provider=model.provider,
            provider_name=PROVIDERS[model.provider].name,
            region=settings.primary_region,
        )
        STORE.add_generation(generation)
        return result, generation


async def run_chat_auto(
    body: dict[str, Any],
    principal: Principal,
    settings: Settings,
    *,
    app_name: str,
    request: Request | None = None,
) -> tuple[Any, Generation, Model, list[str]]:
    return await run_chat_candidates(
        body,
        auto_candidate_models(settings.auto_model_order),
        principal,
        settings,
        app_name=app_name,
        request=request,
    )


async def run_chat_candidates(
    body: dict[str, Any],
    candidates: list[Model],
    principal: Principal,
    settings: Settings,
    *,
    app_name: str,
    usage_type: UsageType | None = None,
    request: Request | None = None,
) -> tuple[Any, Generation, Model, list[str]]:
    errors: list[str] = []
    last_error: HTTPException | None = None
    for index, model in enumerate(candidates):
        candidate_body = {**body, "model": model.id}
        try:
            result, generation = await run_chat(
                candidate_body,
                model,
                principal,
                settings,
                app_name=app_name,
                usage_type=usage_type,
                request=request,
            )
            return result, generation, model, errors
        except HTTPException as exc:
            last_error = exc
            if is_rollover_http_error(exc) and index < len(candidates) - 1:
                errors.append(http_error_message(exc))
                continue
            raise
    if last_error is not None and not errors:
        raise last_error
    raise all_candidates_failed(errors)


def _estimate_reserve(body: dict[str, Any], model: Model, *, input_estimate: int | None = None) -> int:
    input_estimate = input_estimate or estimate_tokens_from_messages(body.get("messages", []))
    output_token_field = next(
        (
            field
            for field in ("max_tokens", "max_completion_tokens", "max_output_tokens")
            if body.get(field) is not None
        ),
        "max_tokens",
    )
    try:
        max_tokens = resolve_max_output_tokens(body)
    except (TypeError, ValueError) as exc:
        raise api_error(400, f"{output_token_field} must be an integer", "bad_request") from exc
    if max_tokens is None:
        max_tokens = 512
    if max_tokens < 1:
        raise api_error(400, f"{output_token_field} must be at least 1", "bad_request")
    return cost_microdollars(model, input_estimate, max_tokens)


# Re-exports used by routes/internal.py to avoid duplicating provider→name lookup.
__all__ = [
    "MODELS",
    "PROVIDERS",
    "QuotaTicket",
    "apply_authorization_outcome",
    "default_provider_secret_ref",
    "provider_client",
    "provider_http_error",
    "reserved_quota",
    "run_chat",
    "run_chat_auto",
    "run_chat_auto_stream",
    "run_chat_candidates",
    "run_chat_candidates_stream",
    "run_chat_stream",
    "run_embeddings",
    "run_messages_stream",
]
