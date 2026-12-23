from __future__ import annotations

import logging
import threading
from typing import Any

from fastapi import Request

from trusted_router.catalog import Model, cache_token_prices_microdollars
from trusted_router.errors import api_error
from trusted_router.money import (
    dollars_to_microdollars,
    microdollars_to_float,
    token_cost_microdollars,
)
from trusted_router.pricing import CACHE_WRITE_1H_MULTIPLIER, resolve_request_rates
from trusted_router.storage_models import RateLimitHit
from trusted_router.storage_rate_limits import InMemoryRateLimits

log = logging.getLogger(__name__)

_CLIENT_EVENT_RATE_LIMITS = InMemoryRateLimits(lock=threading.RLock())


async def json_body(request: Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except ValueError as exc:
        raise api_error(400, "Malformed JSON", "bad_request") from exc
    if not isinstance(body, dict):
        raise api_error(400, "JSON body must be an object", "bad_request")
    return body


async def read_json_body_bounded(request: Request, max_bytes: int) -> bytes:
    """Read a request stream without ever buffering more than the allowed body."""
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > max_bytes:
            raise api_error(413, "Request body is too large", "payload_too_large")
        body.extend(chunk)
    return bytes(body)


def enforce_rate_limit(
    namespace: str,
    subject: str,
    limit: int,
    *,
    window_seconds: int,
) -> RateLimitHit | None:
    """Apply a bounded process-local rate limit, failing open on limiter errors."""
    if limit <= 0:
        return None
    try:
        return _CLIENT_EVENT_RATE_LIMITS.hit(
            namespace=namespace,
            subject=subject,
            limit=limit,
            window_seconds=window_seconds,
        )
    except Exception:  # noqa: BLE001 - telemetry must never depend on its limiter.
        log.exception(
            "client_events.rate_limit_unavailable",
            extra={"namespace": namespace},
        )
        return None


def cost_microdollars(
    model: Model,
    input_tokens: int,
    output_tokens: int,
    *,
    cached_input_tokens: int = 0,
    cache_creation_input_tokens: int = 0,
    cache_creation_1h_input_tokens: int = 0,
) -> int:
    """Compute the per-request cost in microdollars.

    Picks the price tier from total `input_tokens`. `cached_input_tokens`
    (cache reads) and `cache_creation_input_tokens` (cache writes) are subsets
    of total `input_tokens`, and `cache_creation_1h_input_tokens` is the
    clamped subset of `cache_creation_input_tokens` billed at the 1-hour rate.
    Cache-exclusive providers such as Anthropic must normalize `input_tokens`
    to the total prompt before calling this function.
    """
    total_input_tokens = max(input_tokens, 0)
    cached_read_tokens = max(0, min(cached_input_tokens, total_input_tokens))
    remaining_input_tokens = total_input_tokens - cached_read_tokens
    cache_creation_tokens = max(0, min(cache_creation_input_tokens, remaining_input_tokens))
    uncached_input_tokens = remaining_input_tokens - cache_creation_tokens
    cache_creation_1h_tokens = min(
        max(cache_creation_1h_input_tokens, 0),
        cache_creation_tokens,
    )
    cache_creation_5m_tokens = cache_creation_tokens - cache_creation_1h_tokens

    rates = resolve_request_rates(
        model.price_tiers,
        headline_prompt_micro_per_m=model.prompt_price_microdollars_per_million_tokens,
        headline_completion_micro_per_m=model.completion_price_microdollars_per_million_tokens,
        total_prompt_tokens=total_input_tokens,
    )
    prompt_rate = rates.prompt_price_microdollars_per_million_tokens
    completion_rate = rates.completion_price_microdollars_per_million_tokens
    default_cached_rate, cache_creation_rate = cache_token_prices_microdollars(
        model.provider,
        prompt_rate,
    )
    cached_rate = (
        rates.prompt_cached_price_microdollars_per_million_tokens
        if rates.prompt_cached_price_microdollars_per_million_tokens is not None
        else default_cached_rate
    )
    cache_creation_1h_rate = CACHE_WRITE_1H_MULTIPLIER * prompt_rate
    request_fee = model.request_price_microdollars
    cost = (
        request_fee
        + token_cost_microdollars(uncached_input_tokens, prompt_rate)
        + token_cost_microdollars(cached_read_tokens, cached_rate)
        + token_cost_microdollars(cache_creation_5m_tokens, cache_creation_rate)
        + token_cost_microdollars(cache_creation_1h_tokens, cache_creation_1h_rate)
        + token_cost_microdollars(output_tokens, completion_rate)
    )
    positive = (
        request_fee > 0
        or (uncached_input_tokens > 0 and prompt_rate > 0)
        or (output_tokens > 0 and completion_rate > 0)
        or (cached_read_tokens > 0 and cached_rate > 0)
        or (cache_creation_5m_tokens > 0 and cache_creation_rate > 0)
        or (cache_creation_1h_tokens > 0 and cache_creation_1h_rate > 0)
    )
    return max(cost, 1) if positive else 0


def integer_body_field(
    body: dict[str, Any],
    field: str,
    *,
    default: int,
    minimum: int,
) -> int:
    raw = body.get(field, default)
    if raw is None:
        raw = default
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise api_error(400, f"{field} must be an integer", "bad_request") from exc
    if value < minimum:
        raise api_error(400, f"{field} must be at least {minimum}", "bad_request")
    return value


def float_body_field(
    body: dict[str, Any],
    field: str,
    *,
    default: float,
    minimum: float,
) -> float:
    raw = body.get(field, default)
    if raw is None:
        raw = default
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise api_error(400, f"{field} must be a number", "bad_request") from exc
    if value < minimum:
        raise api_error(400, f"{field} must be at least {minimum}", "bad_request")
    return value


def money_body_field_microdollars(
    body: dict[str, Any],
    field: str,
    *,
    default: object,
    minimum_microdollars: int,
) -> int:
    raw = body.get(field, default)
    if raw is None:
        raw = default
    try:
        value = dollars_to_microdollars(raw)
    except ValueError as exc:
        raise api_error(400, f"{field} must be a dollar amount", "bad_request") from exc
    if value < minimum_microdollars:
        minimum = microdollars_to_float(minimum_microdollars)
        raise api_error(400, f"{field} must be at least {minimum:g}", "bad_request")
    return value
