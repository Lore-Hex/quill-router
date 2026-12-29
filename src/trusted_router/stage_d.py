"""Stage D pricing snapshots and document-driven endpoint billing.

The snapshot deliberately contains only integer money inputs consumed by the
standard endpoint pricing path.  Once an authorization is admitted to the
Stage D cohort, heartbeat pricing never consults the mutable live catalog.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any

from trusted_router.catalog import cache_token_prices_microdollars
from trusted_router.money import token_cost_microdollars
from trusted_router.pricing import CACHE_WRITE_1H_MULTIPLIER
from trusted_router.provider_contracts import GEMINI_PREVIEW_SPEECH

if TYPE_CHECKING:
    from trusted_router.storage_models import GatewayAuthorization

PRICING_DOCUMENT_VERSION = 1
PRICE_HISTORY_VERSION = 1
PRICING_ROUNDING = "half_up_per_million"
ESTIMATED_USAGE_SNAPSHOT_REASON = "abliterate_estimated_usage"
SPEECH_SNAPSHOT_REASON = "speech_token_usage"
TRANSCRIPTION_SNAPSHOT_REASON = "transcription_token_usage"
FETCH_SNAPSHOT_REASON = "fetch_request_fee"
NOT_STREAMING_SNAPSHOT_REASON = "leased_not_streaming"
MESSAGES_SNAPSHOT_REASON = "leased_messages"
LEASED_SNAPSHOT_REASONS = frozenset({NOT_STREAMING_SNAPSHOT_REASON, MESSAGES_SNAPSHOT_REASON})
TRANSCRIPTION_SNAPSHOT_ROUTES = frozenset({
    ("tinfoil", "mistralai/voxtral-small-24b"),
    ("google-ai-studio", "google/gemini-3.5-transcribe"),
})
SPEECH_SNAPSHOT_MODELS = frozenset({
    *GEMINI_PREVIEW_SPEECH,
    "google/gemini-3.8-flash-tts", "google/gemini-3.8-flash-lite-tts",
})
ESTIMATED_USAGE_SNAPSHOT_MODELS = frozenset({
    "abliterate/abliterate-0.3-fast", "abliterate/abliterate-0.3-balanced",
    "abliterate/abliterate-0.3-clever",
})


def billing_pricing_snapshot(authorization: GatewayAuthorization) -> dict[str, Any] | None:
    """The single eligibility predicate for snapshot billing and its wire promise.

    Frozen admission verdicts exclude nonstandard routes (partner,
    orchestration, search, video, Batch, BYOK and priority). Fee-bearing and
    custom authorizations retain their existing billing contracts. Require a
    supported price for every authorized endpoint, so fallback selection cannot
    invalidate the promise. Reviewed Abliterate routes can freeze prices without
    joining the heartbeat cohort. Never consult the mutable catalog for eligibility.
    """
    if (
        authorization.stage_d_reason not in {
            "ok",
            *LEASED_SNAPSHOT_REASONS,
            ESTIMATED_USAGE_SNAPSHOT_REASON,
            SPEECH_SNAPSHOT_REASON,
            TRANSCRIPTION_SNAPSHOT_REASON,
            FETCH_SNAPSHOT_REASON,
        }
        or authorization.pricing_snapshot is None
        or authorization.usage_type != "Credits"
        or authorization.custom_model_id is not None
        or authorization.user_provided_model_id is not None
        or authorization.native_batch_eligible
        or authorization.video_pricing_snapshot is not None
        or authorization.additional_cost_reservation_microdollars != 0
        or authorization.receipt_fee_basis_points != 0
        or (authorization.app_markup_basis_points != 0 and authorization.stage_d_reason != FETCH_SNAPSHOT_REASON)
        or authorization.custom_model_markup_basis_points != 0
    ):
        return None
    if authorization.stage_d_reason == FETCH_SNAPSHOT_REASON and (
        authorization.provider != "deepseek"
        or authorization.model_id != "deepseek/fetch"
        or any(model != "deepseek/fetch" for model in authorization.candidate_model_ids)
    ):
        return None
    if authorization.stage_d_reason == TRANSCRIPTION_SNAPSHOT_REASON and (
        (authorization.provider, authorization.model_id) not in TRANSCRIPTION_SNAPSHOT_ROUTES
        or any(model != authorization.model_id for model in authorization.candidate_model_ids)
        or any(endpoint != f"{authorization.model_id}@{authorization.provider}/prepaid"
               for endpoint in authorization.candidate_endpoint_ids)
    ):
        return None
    if authorization.stage_d_reason == SPEECH_SNAPSHOT_REASON and (
        authorization.provider != "google-ai-studio"
        or authorization.model_id not in SPEECH_SNAPSHOT_MODELS
        or any(model not in SPEECH_SNAPSHOT_MODELS for model in authorization.candidate_model_ids)
    ):
        return None
    if authorization.stage_d_reason == ESTIMATED_USAGE_SNAPSHOT_REASON and (
        authorization.provider != "abliterate"
        or authorization.model_id not in ESTIMATED_USAGE_SNAPSHOT_MODELS
        or any(model not in ESTIMATED_USAGE_SNAPSHOT_MODELS for model in authorization.candidate_model_ids)
    ):
        return None
    try:
        document = parse_pricing_snapshot(authorization.pricing_snapshot)
        endpoints = set(authorization.candidate_endpoint_ids)
        if authorization.endpoint_id:
            endpoints.add(authorization.endpoint_id)
        candidates = document["candidates"]
        if not endpoints or {c["endpoint_id"] for c in candidates} != endpoints:
            return None
        if len(candidates) != len(endpoints):
            return None
        for candidate in candidates:
            if (
                candidate["price_history_version"] != PRICE_HISTORY_VERSION
                or candidate["rounding"] != PRICING_ROUNDING
            ):
                return None
            values = [candidate["request_fee_micro"]]
            rates = [candidate["rates"]]
            for tier in candidate["tiers"]:
                maximum = tier["max_prompt_tokens"]
                if maximum is not None:
                    values.append(maximum)
                rates.append(tier["rates"])
            for rate in rates:
                values.extend(rate[key] for key in _RATES)
            if any(type(value) is not int or not 0 <= value <= 2**63 - 1 for value in values):
                return None
    except (ValueError, TypeError, KeyError, AttributeError):
        return None
    return document


def endpoint_pricing_candidate(endpoint: Any) -> dict[str, Any]:
    """Freeze every standard-pricing input for one effective endpoint."""

    def rates(
        prompt_micro: int,
        output_micro: int,
        cached_micro: int | None,
    ) -> dict[str, int]:
        default_cached, cache_creation = cache_token_prices_microdollars(
            str(endpoint.provider), int(prompt_micro), model_id=getattr(endpoint, "model_id", None),
        )
        return {
            "input_micro_per_million": int(prompt_micro),
            "output_micro_per_million": int(output_micro),
            "cached_input_micro_per_million": int(
                default_cached if cached_micro is None else cached_micro
            ),
            "cache_creation_micro_per_million": int(cache_creation),
        }

    return {
        "endpoint_id": str(endpoint.id),
        "price_history_version": PRICE_HISTORY_VERSION,
        "rates": rates(
            endpoint.prompt_price_microdollars_per_million_tokens,
            endpoint.completion_price_microdollars_per_million_tokens,
            None,
        ),
        "tiers": [
            {
                "max_prompt_tokens": tier.max_prompt_tokens,
                "rates": rates(
                    tier.prompt_price_microdollars_per_million_tokens,
                    tier.completion_price_microdollars_per_million_tokens,
                    tier.prompt_cached_price_microdollars_per_million_tokens,
                ),
            }
            for tier in (getattr(endpoint, "price_tiers", ()) or ())
        ],
        "request_fee_micro": int(endpoint.request_price_microdollars),
        "rounding": PRICING_ROUNDING,
    }


def endpoint_pricing_document(endpoints: Iterable[Any]) -> dict[str, Any]:
    return {
        "v": PRICING_DOCUMENT_VERSION,
        "kind": "endpoint",
        "candidates": [endpoint_pricing_candidate(endpoint) for endpoint in endpoints],
    }


def canonical_pricing_snapshot(document: Mapping[str, Any]) -> str:
    return json.dumps(document, sort_keys=True, separators=(",", ":"))


TARIFF_DIGITS = 12


def _tariff(candidate: Mapping[str, Any]) -> str:
    return hashlib.sha256(canonical_pricing_snapshot(candidate).encode()).hexdigest()[:TARIFF_DIGITS]


def tariffs(endpoints: Iterable[Any]) -> str:
    """A fingerprint of each effective endpoint's prices, one after the other:
    all that a frozen candidate holds, in a fraction of its length."""
    return "".join(_tariff(endpoint_pricing_candidate(endpoint)) for endpoint in endpoints)


def was_sold_at(authorization: GatewayAuthorization, endpoint: Any) -> bool:
    """Whether the request was sold ``endpoint``, given as it was effective at
    the authorization's time, at exactly the prices that it has here. A frozen
    price tells it as well as a fingerprint; a row with neither cannot."""
    if authorization.pricing_snapshot is not None:
        try:
            sold = [_tariff(candidate) for candidate in parse_pricing_snapshot(authorization.pricing_snapshot)["candidates"]
                    if candidate["endpoint_id"] == endpoint.id]
        except (ValueError, TypeError, KeyError, AttributeError):
            return False
    else:
        ids, texts = authorization.candidate_endpoint_ids, authorization.candidate_tariffs
        if not isinstance(texts, str) or len(texts) != TARIFF_DIGITS * len(ids):
            return False
        sold = [texts[TARIFF_DIGITS * at:][:TARIFF_DIGITS] for at, each in enumerate(ids) if each == endpoint.id]
    return bool(sold) and set(sold) == {tariffs([endpoint])}


_RATES = ("input_micro_per_million", "output_micro_per_million", "cached_input_micro_per_million",
          "cache_creation_micro_per_million")


def frozen_pricing_text(document: Mapping[str, Any]) -> str:
    """The text of the prices in a document that billing_pricing_snapshot takes,
    as an authorize writes it: what it has beside them is left out
    (gwauth.FrozenEndpoints)."""

    def rates(of: Mapping[str, Any]) -> dict[str, Any]:
        return {name: of["rates"][name] for name in _RATES}

    return canonical_pricing_snapshot({
        "v": PRICING_DOCUMENT_VERSION, "kind": "endpoint", "candidates": [{
            "endpoint_id": candidate["endpoint_id"], "price_history_version": PRICE_HISTORY_VERSION,
            "request_fee_micro": candidate["request_fee_micro"], "rounding": PRICING_ROUNDING,
            "rates": rates(candidate),
            "tiers": [{"max_prompt_tokens": tier["max_prompt_tokens"], "rates": rates(tier)} for tier in candidate["tiers"]],
        } for candidate in document["candidates"]],
    })


def parse_pricing_snapshot(snapshot: str) -> dict[str, Any]:
    document = json.loads(snapshot)
    if document.get("v") != PRICING_DOCUMENT_VERSION or document.get("kind") != "endpoint":
        raise ValueError("unsupported Stage D pricing document")
    candidates = document.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        raise ValueError("Stage D pricing document has no candidates")
    return document


def pricing_candidate_for_endpoint(
    document: Mapping[str, Any], endpoint_id: str
) -> Mapping[str, Any]:
    candidates = document.get("candidates")
    if not isinstance(candidates, list):
        raise ValueError("Stage D pricing document has malformed candidates")
    for candidate in candidates:
        if isinstance(candidate, Mapping) and candidate.get("endpoint_id") == endpoint_id:
            return candidate
    raise ValueError("selected endpoint is absent from the Stage D pricing document")


def endpoint_cost_microdollars_from_candidate(
    candidate: Mapping[str, Any],
    input_tokens: int,
    output_tokens: int,
    *,
    cache_read_tokens: int = 0,
    cache_creation_tokens: int = 0,
    cache_creation_1h_tokens: int = 0,
    price_tier_input_tokens: int | None = None,
) -> int:
    """Price usage using a frozen candidate as the only pricing input."""

    if candidate.get("rounding") != PRICING_ROUNDING:
        raise ValueError("unsupported Stage D pricing rounding")
    total_prompt = int(input_tokens) + int(cache_read_tokens) + int(cache_creation_tokens)
    tier_prompt = total_prompt
    if (
        price_tier_input_tokens is not None
        and int(price_tier_input_tokens) > 0
        and int(price_tier_input_tokens) <= total_prompt
    ):
        tier_prompt = int(price_tier_input_tokens)

    selected_rates = candidate.get("rates")
    tiers = candidate.get("tiers")
    if isinstance(tiers, list) and tiers:
        selected_rates = None
        for tier in tiers:
            if not isinstance(tier, Mapping):
                raise ValueError("malformed Stage D pricing tier")
            maximum = tier.get("max_prompt_tokens")
            if maximum is None or tier_prompt <= int(maximum):
                selected_rates = tier.get("rates")
                break
        if selected_rates is None:
            selected_rates = tiers[-1].get("rates")
    if not isinstance(selected_rates, Mapping):
        raise ValueError("malformed Stage D pricing rates")

    request_fee = int(candidate.get("request_fee_micro") or 0)
    input_rate = int(selected_rates["input_micro_per_million"])
    output_rate = int(selected_rates["output_micro_per_million"])
    cached_rate = int(selected_rates["cached_input_micro_per_million"])
    creation_rate = int(selected_rates["cache_creation_micro_per_million"])
    creation_1h = min(max(cache_creation_1h_tokens, 0), max(cache_creation_tokens, 0))
    creation_5m = cache_creation_tokens - creation_1h
    creation_1h_rate = CACHE_WRITE_1H_MULTIPLIER * input_rate
    cost = (
        request_fee
        + token_cost_microdollars(input_tokens, input_rate)
        + token_cost_microdollars(output_tokens, output_rate)
        + token_cost_microdollars(cache_read_tokens, cached_rate)
        + token_cost_microdollars(creation_5m, creation_rate)
        + token_cost_microdollars(creation_1h, creation_1h_rate)
    )
    positive = (
        request_fee > 0
        or (input_tokens > 0 and input_rate > 0)
        or (output_tokens > 0 and output_rate > 0)
        or (cache_read_tokens > 0 and cached_rate > 0)
        or (creation_5m > 0 and creation_rate > 0)
        or (creation_1h > 0 and creation_1h_rate > 0)
    )
    return max(cost, 1) if positive else 0


def endpoint_cost_microdollars_from_document(
    document: Mapping[str, Any],
    endpoint_id: str,
    input_tokens: int,
    output_tokens: int,
    *,
    cache_read_tokens: int = 0,
    cache_creation_tokens: int = 0,
    cache_creation_1h_tokens: int = 0,
    price_tier_input_tokens: int | None = None,
) -> int:
    return endpoint_cost_microdollars_from_candidate(
        pricing_candidate_for_endpoint(document, endpoint_id),
        input_tokens,
        output_tokens,
        cache_read_tokens=cache_read_tokens,
        cache_creation_tokens=cache_creation_tokens,
        cache_creation_1h_tokens=cache_creation_1h_tokens,
        price_tier_input_tokens=price_tier_input_tokens,
    )
