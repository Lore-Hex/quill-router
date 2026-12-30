"""Shared parsing for provider-owned OpenAI-compatible model catalogs."""

from __future__ import annotations

from collections.abc import Callable, Collection
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

import httpx

from scripts.pricing.base import PROVIDER_FETCH_TIMEOUT, PROVIDER_FETCH_UA, ModelPrice
from scripts.pricing.model_ids import mapped_or_canonical_model_id, remember_upstream_id


def dollars_per_token_to_micro_per_m(value: object) -> int | None:
    """Convert provider dollars/token strings to integer microdollars/M."""

    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not parsed.is_finite() or parsed < 0:
        return None
    return int((parsed * Decimal("1000000000000")).to_integral_value(ROUND_HALF_UP))


def positive_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        parsed = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if parsed > 0 else None


def openai_model_price(row: dict[str, Any]) -> ModelPrice | None:
    pricing = row.get("pricing")
    if not isinstance(pricing, dict):
        return None
    prompt = dollars_per_token_to_micro_per_m(pricing.get("prompt") or pricing.get("input"))
    completion = dollars_per_token_to_micro_per_m(
        pricing.get("completion") or pricing.get("output")
    )
    if prompt is None or completion is None:
        return None
    cached = dollars_per_token_to_micro_per_m(
        pricing.get("input_cache_read")
        or pricing.get("input_cache_reads")
        or pricing.get("cache_read")
    )
    return ModelPrice(
        prompt_micro_per_m=prompt,
        completion_micro_per_m=completion,
        prompt_cached_micro_per_m=cached,
    )


def _supports_text_output(row: dict[str, Any]) -> bool:
    output_modalities = row.get("output_modalities")
    if not isinstance(output_modalities, list) or not output_modalities:
        return True
    return "text" in {str(item).casefold() for item in output_modalities}


def discover_openai_chat_catalog(
    rows: list[dict[str, Any]],
    *,
    explicit_map: dict[str, str],
    upstream_id_map: dict[str, str],
    include: Callable[[dict[str, Any]], bool] | None = None,
    price_of: Callable[[dict[str, Any]], ModelPrice | None] | None = None,
) -> tuple[dict[str, ModelPrice], dict[str, dict[str, Any]]]:
    """Normalize text-chat rows while preserving exact upstream IDs.

    All-zero prices remain in ``discovered`` so manifest writers can disable
    an existing route immediately, but never enter ``prices`` as billable.
    ``price_of`` lets a provider whose feed carries more than the flat
    OpenAI-style rates (for example context tiers) parse its own rows; the
    default is ``openai_model_price``.
    """
    price_of = price_of or openai_model_price

    prices: dict[str, ModelPrice] = {}
    discovered: dict[str, dict[str, Any]] = {}
    for source in rows:
        native_id = source.get("id")
        if not isinstance(native_id, str) or not native_id.strip():
            continue
        if include is not None and not include(source):
            continue
        if not _supports_text_output(source):
            continue
        model_id = mapped_or_canonical_model_id(native_id, explicit_map)
        if model_id is None:
            continue
        price = price_of(source)
        if price is None:
            continue

        remember_upstream_id(upstream_id_map, model_id, native_id)
        row: dict[str, Any] = {
            "id": model_id,
            "upstream_id": native_id,
            "display_name": str(source.get("name") or source.get("description") or native_id),
            "endpoints": ["chat/completions"],
        }
        context_length = positive_int(source.get("context_length"))
        if context_length is not None:
            row["context_length"] = context_length
        max_output = positive_int(
            source.get("max_output_length")
            or source.get("max_output_tokens")
            or source.get("max_completion_tokens")
        )
        if max_output is not None:
            row["max_output_tokens"] = max_output
        for field in (
            "input_modalities",
            "output_modalities",
            "supported_features",
            "supported_sampling_parameters",
        ):
            value = source.get(field)
            if isinstance(value, list):
                row[field] = [str(item) for item in value]
        discovered[model_id] = row
        if price.prompt_micro_per_m > 0 or price.completion_micro_per_m > 0:
            prices[model_id] = price
    return prices, discovered


def discover_available_priced_chat_catalog(
    rows: list[dict[str, Any]],
    *,
    prices: dict[str, ModelPrice],
    explicit_map: dict[str, str],
    upstream_id_map: dict[str, str],
    include: Callable[[dict[str, Any]], bool] | None = None,
    preserve_unpriced_model_ids: Collection[str] = (),
) -> dict[str, dict[str, Any]]:
    """Intersect an authenticated model list with independently sourced prices.

    Some first-party catalogs expose availability and capabilities but keep
    prices on a separate official page. Only the intersection is eligible for
    routing. Callers may explicitly preserve reviewed unmatched model IDs as
    metadata so the shared manifest writer can classify them
    ``awaiting-price``; availability alone can never create a priced route.
    """

    discovered: dict[str, dict[str, Any]] = {}
    for source in rows:
        native_id = source.get("id")
        if not isinstance(native_id, str) or not native_id.strip():
            continue
        if include is not None and not include(source):
            continue
        if not _supports_text_output(source):
            continue
        model_id = mapped_or_canonical_model_id(native_id, explicit_map)
        if model_id is None or (
            model_id not in prices and model_id not in preserve_unpriced_model_ids
        ):
            continue
        remember_upstream_id(upstream_id_map, model_id, native_id)
        row: dict[str, Any] = {
            "id": model_id,
            "upstream_id": native_id,
            "display_name": str(source.get("name") or native_id),
            "endpoints": ["chat/completions"],
        }
        context_length = positive_int(
            source.get("context_length") or source.get("max_context_length")
            or source.get("context_window")
        )
        if context_length is not None:
            row["context_length"] = context_length
        max_output = positive_int(
            source.get("max_output_tokens") or source.get("max_output_length")
            or source.get("max_completion_tokens")
        )
        if max_output is not None:
            row["max_output_tokens"] = max_output
        created = positive_int(source.get("created"))
        if created is not None:
            row["created"] = created
        for field in ("input_modalities", "output_modalities"):
            value = source.get(field)
            if isinstance(value, list):
                row[field] = [str(item) for item in value]
        discovered[model_id] = row
    return discovered


class ProviderCanaryRateLimited(Exception):
    """An account throttle unless the provider identifies a model-only limit."""

    def __init__(self, code: str | None = None) -> None:
        super().__init__()
        self.code = code


def probe_openai_chat(
    *,
    base_url: str,
    api_key: str | None,
    model: str,
    extra_headers: dict[str, str] | None = None,
    expected_content: str | None = None,
    require_message: bool = False,
    require_model_match: bool = False,
    stop_on_rate_limit: bool = False,
    require_visible_content: bool = False,
    require_usage: bool = False,
    max_tokens: int = 4,
    max_tokens_field: str = "max_tokens",
    endpoint_path: str = "/chat/completions",
    extra_body: dict[str, Any] | None = None,
    prompt: str = "Reply PONG",
    receipt_check: Callable[[httpx.Response, dict[str, Any]], bool] | None = None,
    expected_model: str | None = None,
) -> bool:
    """Run a minimal paid-path canary without logging response content."""

    if not api_key:
        return False
    if not endpoint_path.startswith("/") or "://" in endpoint_path:
        return False
    try:
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": PROVIDER_FETCH_UA,
        }
        headers.update(extra_headers or {})
        payload = dict(extra_body or {})
        payload.update(
            {
                "model": model,
                "messages": [{"role": "user", "content": prompt}],
                max_tokens_field: max_tokens,
                "stream": False,
            }
        )
        response = httpx.post(
            f"{base_url.rstrip('/')}{endpoint_path}",
            headers=headers,
            json=payload,
            timeout=PROVIDER_FETCH_TIMEOUT,
        )
    except httpx.HTTPError:
        return False
    if stop_on_rate_limit and response.status_code == 429:
        try:
            payload = response.json()
        except ValueError:
            payload = None
        error = payload.get("error") if isinstance(payload, dict) else None
        code = error.get("code") if isinstance(error, dict) else None
        raise ProviderCanaryRateLimited(code if isinstance(code, str) else None)
    if response.status_code != 200:
        return False
    if not any((receipt_check, expected_content is not None, require_message, require_usage,
                require_model_match, require_visible_content)):
        return True
    try:
        payload = response.json()
    except (TypeError, ValueError):
        return False
    if not isinstance(payload, dict):
        return False
    if require_model_match and payload.get("model") != (expected_model or model):
        return False
    if receipt_check is not None and not receipt_check(response, payload):
        return False
    if require_usage:
        usage = payload.get("usage")
        if not isinstance(usage, dict):
            return False
        counts = [usage.get(field) for field in ("prompt_tokens", "completion_tokens", "total_tokens")]
        if any(type(value) is not int or value < 0 for value in counts):
            return False
        if counts[0] <= 0 or counts[1] <= 0 or counts[2] != counts[0] + counts[1]:
            return False
        if expected_content is None and not require_message and not require_visible_content:
            return True
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return False
    message = choices[0].get("message")
    if not isinstance(message, dict):
        return False
    content = message.get("content")
    if expected_content is not None:
        return isinstance(content, str) and content.strip() == expected_content
    if require_visible_content:
        return isinstance(content, str) and bool(content.strip())
    for field in ("content", "reasoning_content", "reasoning"):
        value = message.get(field)
        if isinstance(value, str) and value.strip():
            return True
        if isinstance(value, list) and value:
            return True
    tool_calls = message.get("tool_calls")
    return isinstance(tool_calls, list) and bool(tool_calls)
