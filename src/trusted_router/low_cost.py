"""Low-cost model policy for agent starter API keys."""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException

from trusted_router.errors import api_error
from trusted_router.openai_service_tiers import openai_priority_pricing
from trusted_router.types import ErrorType, UsageType

if TYPE_CHECKING:
    from trusted_router.catalog import Model, ModelEndpoint

AGENT_KEY_DEFAULT_LIMIT_MICRODOLLARS = 30_000  # $0.03
AGENT_KEY_DEFAULT_LIMIT_TEXT = "0.03"
AGENT_KEY_DEFAULT_MODEL = "trustedrouter/cheap"

LOW_COST_MAX_INPUT_MICRODOLLARS_PER_MILLION = 500_000  # $0.50 / 1M input
LOW_COST_MAX_OUTPUT_MICRODOLLARS_PER_MILLION = 2_000_000  # $2.00 / 1M output
LOW_COST_ALLOWED_ROUTE_TYPES = frozenset(
    {
        "chat.completions",
        "messages",
        "responses",
        "embeddings",
    }
)


def low_cost_scope_error(
    model_id: str | None = None,
    *,
    control_origin: str | None = None,
) -> HTTPException:
    target = (model_id or "").strip()
    keys_url = f"{control_origin.rstrip('/')}/console/api-keys" if control_origin else "/console/api-keys"
    prefix = f"Model {target} is not allowed on this starter key. " if target else ""
    message = (
        f"{prefix}"
        "This starter key is limited to low-cost models "
        "(list price up to $0.50 per million tokens in and $2.00 out). "
        f"Use {AGENT_KEY_DEFAULT_MODEL} on /v1/chat/completions instead, or ask the user for a regular key from {keys_url}"
    )
    return api_error(403, message, ErrorType.INSUFFICIENT_SCOPE)


def _valid_rate(value: Any, *, ceiling: int) -> bool:
    return type(value) is int and 0 <= value <= ceiling


def endpoint_is_low_cost(
    model: Model,
    endpoint: ModelEndpoint,
    *,
    at: dt.datetime | None = None,
    service_tier: str | None = None,
) -> bool:
    """Return True iff the endpoint meets every low-cost starter-key constraint."""
    from trusted_router.catalog import effective_endpoint
    from trusted_router.polyphemus import MODEL_ID as POLYPHEMUS_MODEL_ID

    if UsageType.for_endpoint(endpoint).is_byok() or endpoint.is_byok:
        return False
    if (
        endpoint.model_id == POLYPHEMUS_MODEL_ID
        or model.supports_decide
        or model.supports_rerank
        or model.supports_video
    ):
        return False
    if not (model.supports_chat or model.supports_messages or model.supports_embeddings):
        return False

    ep = effective_endpoint(endpoint, at=at)

    # Reject any per-request fee, minimum charge, or non-token resolution pricing.
    if type(ep.request_price_microdollars) is not int or ep.request_price_microdollars != 0:
        return False
    if type(model.request_price_microdollars) is not int or model.request_price_microdollars != 0:
        return False
    if type(model.minimum_charge_microdollars) is not int or model.minimum_charge_microdollars != 0:
        return False
    if ep.output_token_price_per_m_by_resolution is not None:
        return False

    pub_prompt = ep.published_prompt_price_microdollars_per_million_tokens
    pub_completion = ep.published_completion_price_microdollars_per_million_tokens
    eff_prompt = ep.prompt_price_microdollars_per_million_tokens
    eff_completion = ep.completion_price_microdollars_per_million_tokens

    # Missing, negative, or non-integer rates fail closed.
    if not (
        _valid_rate(pub_prompt, ceiling=LOW_COST_MAX_INPUT_MICRODOLLARS_PER_MILLION)
        and _valid_rate(pub_completion, ceiling=LOW_COST_MAX_OUTPUT_MICRODOLLARS_PER_MILLION)
        and _valid_rate(eff_prompt, ceiling=LOW_COST_MAX_INPUT_MICRODOLLARS_PER_MILLION)
        and _valid_rate(eff_completion, ceiling=LOW_COST_MAX_OUTPUT_MICRODOLLARS_PER_MILLION)
    ):
        return False

    all_tiers = (*ep.published_price_tiers, *ep.price_tiers)
    # Default-zero rates with no declared tiers indicate an unknown/missing price.
    if (
        pub_prompt == 0
        and pub_completion == 0
        and eff_prompt == 0
        and eff_completion == 0
        and not all_tiers
    ):
        return False

    # Every tier must stay within the low-cost ceiling.
    for tier in all_tiers:
        if not (
            _valid_rate(
                tier.prompt_price_microdollars_per_million_tokens,
                ceiling=LOW_COST_MAX_INPUT_MICRODOLLARS_PER_MILLION,
            )
            and _valid_rate(
                tier.completion_price_microdollars_per_million_tokens,
                ceiling=LOW_COST_MAX_OUTPUT_MICRODOLLARS_PER_MILLION,
            )
        ):
            return False
        cached = tier.prompt_cached_price_microdollars_per_million_tokens
        if cached is not None and not _valid_rate(
            cached, ceiling=LOW_COST_MAX_INPUT_MICRODOLLARS_PER_MILLION
        ):
            return False

    # Check OpenAI priority tier pricing when priority processing can apply.
    if service_tier in {"priority", "auto"} and ep.provider == "openai":
        priority = openai_priority_pricing(ep.model_id, at=at)
        if priority is not None:
            if not (
                _valid_rate(
                    priority.prompt_microdollars_per_million_tokens,
                    ceiling=LOW_COST_MAX_INPUT_MICRODOLLARS_PER_MILLION,
                )
                and _valid_rate(
                    priority.completion_microdollars_per_million_tokens,
                    ceiling=LOW_COST_MAX_OUTPUT_MICRODOLLARS_PER_MILLION,
                )
            ):
                return False

    return True


def filter_low_cost_candidates(
    candidates: Sequence[tuple[Model, ModelEndpoint]],
    *,
    at: dt.datetime | None = None,
    service_tier: str | None = None,
) -> list[tuple[Model, ModelEndpoint]]:
    return [
        (model, endpoint)
        for model, endpoint in candidates
        if endpoint_is_low_cost(
            model,
            endpoint,
            at=at,
            service_tier=service_tier,
        )
    ]
