from __future__ import annotations

import dataclasses
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from functools import cache
from typing import Any, TypeVar

from fastapi import HTTPException

from trusted_router.catalog import (
    AUTO_MODEL_ID,
    E2E_MODEL_ID,
    EU_FOCUSED_PROVIDER_ORDER,
    EU_MODEL_ID,
    FUSION_CODE_MODEL_ID,
    FUSION_MODEL_ID,
    MAPREDUCE_MODEL_ID,
    META_MODEL_IDS,
    MODEL_ENDPOINTS,
    MODELS,
    PRIVACY_TIER_ALIASES,
    PRIVACY_TIER_CONFIDENTIAL,
    PRIVACY_TIER_TRUSTED,
    PRIVACY_TIER_ZERO_RETENTION,
    PRIVATE_PROXY_MODEL_TARGETS,
    PROVIDER_JURISDICTION_US,
    PROVIDERS,
    ROUTING_MODEL_ALIAS_TARGETS,
    ROUTING_MODEL_MIN_PRIVACY_TIERS,
    SELECTOR_MODEL_ID,
    SYNTH_CODE_MODEL_ID,
    SYNTH_MODEL_ID,
    TRUSTED_MODEL_ID,
    TRUSTED_PROVIDER_ORDER,
    US_PROVIDER_ONLY_MODEL_IDS,
    Model,
    ModelEndpoint,
    auto_candidate_models,
    endpoint_meets_privacy_requirement,
    endpoint_stores_content,
    endpoints_for_model,
    is_publicly_listed,
    meta_candidate_models,
    request_model,
)
from trusted_router.catalog_aliases import is_listing_alias
from trusted_router.catalog_capabilities import union_supported_parameters
from trusted_router.catalog_data import (
    DECIDE_MODEL_ALIASES,
    PROVIDER_JURISDICTION_CN,
)
from trusted_router.catalog_energy import GREEN_MODEL_ID, renewable_provider_slugs
from trusted_router.config import Settings, get_settings
from trusted_router.errors import api_error
from trusted_router.featherless_listing import valid_native
from trusted_router.featherless_on_demand import PREFIX as FEATHERLESS_PREFIX
from trusted_router.gateway_confidential_routes import listing_provider
from trusted_router.image_generation import IMAGE_MODEL_ID_SET
from trusted_router.model_aliases import canonical_router_model_id, names_router_model
from trusted_router.model_ranking import workload_ranks
from trusted_router.provider_contracts import LOCAL_GATEWAY_MODELS
from trusted_router.provider_ranking import measured_provider_rank
from trusted_router.routing_state import Thresholds, parse_thresholds
from trusted_router.speech import SPEECH_MODELS
from trusted_router.standard_models import is_standard_model, is_standard_route
from trusted_router.transcription import TRANSCRIPTION_MODELS
from trusted_router.types import ErrorType
from trusted_router.video_billing import video_endpoint_for_resolution


@dataclass(frozen=True)
class RoutePreferences:
    order: tuple[str, ...] = ()
    only: frozenset[str] = frozenset()
    ignore: frozenset[str] = frozenset()
    allow_fallbacks: bool = True
    data_collection: str | None = None
    sort: str | None = None
    sort_partition: str = "model"
    usage_type: str | None = None
    provider_jurisdiction: str | None = None
    # Requested upstream privacy posture (see catalog.PRIVACY_TIER_*). These
    # are stable API values, not an implication ladder. 0 = no filter.
    min_privacy_rank: int = 0
    # Multiple aliases in a fallback list can require orthogonal guarantees,
    # such as both ZDR and confidential compute. The legacy rank remains for
    # API/debug compatibility; routing enforces every value in this set.
    privacy_requirements: frozenset[int] = frozenset()
    require_parameters: bool = False
    requested_parameters: frozenset[str] = frozenset()
    # The requested parameters every route must take whatever
    # require_parameters says (CAPABILITY_REQUIRED_PARAMETERS).
    capability_parameters: frozenset[str] = frozenset()
    # Models in the candidate list only because a routing pool the request
    # names contains them: routing, not the caller, chose them.
    pool_model_ids: frozenset[str] = frozenset()
    input_modalities: frozenset[str] = frozenset()
    max_prompt_price_microdollars_per_million_tokens: int | None = None
    max_completion_price_microdollars_per_million_tokens: int | None = None
    preferred_max_latency: Thresholds = ()
    preferred_min_throughput: Thresholds = ()
    # Gateway estimates, never accepted as provider options from a caller.
    estimated_input_tokens: int | None = None
    estimated_output_tokens: int = 512
    # Set by pool expansion, never by a caller's provider.min_privacy.
    measured_privacy_pool: bool = False
    # The aligned-only API path. Set by the attested gateway, never by a
    # provider option, and hard: no soft preference relaxes it.
    aligned_only: bool = False


@dataclass(frozen=True, slots=True)
class NormalizedRoutingInputs:
    """The sole normalized input consumed by route selection."""

    model_ids: tuple[str, ...]
    preferences: RoutePreferences
    route_type: str | None
    region: str | None
    service_tier: str | None
    usage_type: str | None
    fallback_policy: bool

_PROVIDER_ALIASES = {
    "coreweave": "wandb",
    "system1models": "decisionmodelsio",
    "system1models-eu": "decisionmodelsio-eu",
    "google-ai": "google-ai-studio",
    "ai-studio": "google-ai-studio",
    "google-vertex-ai": "google-vertex",
    "vertex": "google-vertex",
    "vertex-ai": "google-vertex",
    "chatgpt": "openai",
    "chat-gpt": "openai",
    "mistralai": "mistral",
    "mistral-ai": "mistral",
    "moonshot": "kimi",
    "moonshot-ai": "kimi",
    "kimi": "kimi",
    "z-ai": "zai",
    "zhipu": "zai",
    "zhipuai": "zai",
    "together-ai": "together",
    "togetherai": "together",
}
_PROVIDER_GROUP_ALIASES: dict[str, tuple[str, ...]] = {
    # Before the provider split, both products were exposed as `gemini`.
    # Expand legacy filters to both real failure domains rather than silently
    # changing existing callers to just one of them.
    "gemini": ("google-vertex", "google-ai-studio"),
    "google": ("google-vertex", "google-ai-studio"),
}
_ROUTER_PROVIDER_SLUGS = frozenset(
    {
        "openrouter",
        "open-router",
        "trustedrouter",
        "trusted-router",
        "quillrouter",
        "quill-router",
    }
)

_PROVIDER_ROUTING_FIELDS = frozenset(
    {
        "preferred_max_latency",
        "preferred_min_throughput",
        "allow_fallbacks",
        "billing",
        "country",
        "data_collection",
        "headquarters_country",
        "ignore",
        "jurisdiction",
        "max_price",
        "min_privacy",
        "only",
        "order",
        "provider_country",
        "require_parameters",
        "sort",
        "usage",
        "usage_type",
        "zdr",
    }
)

_PARAMETER_CAPABILITY_ALIASES: dict[str, frozenset[str]] = {
    "max_tokens": frozenset({"max_tokens", "max_completion_tokens"}),
    "reasoning": frozenset({"reasoning", "reasoning_effort"}),
    "response_format": frozenset({"response_format", "structured_outputs"}),
}

# Parameters that decide what KIND of response comes back. A route that does
# not take one still answers, without an error, but with something else: prose
# instead of a tool call, free text instead of the requested JSON. So routing
# never sends one to a route the catalog says lacks it, whatever
# provider.require_parameters says (_takes_capability_parameters). Each maps
# to the declarations of the capability it needs; tool_choice is part of tool
# calling, which a route declares as `tools`. Sampling and effort controls
# (temperature, seed, reasoning, ...) change how an answer is produced, not
# its kind, so only require_parameters filters them.
_TOOL_CALLING = frozenset({"tools"})
_STRUCTURED_OUTPUT = frozenset({"response_format", "structured_outputs"})
CAPABILITY_REQUIRED_PARAMETERS: dict[str, frozenset[str]] = {
    "tools": _TOOL_CALLING,
    "tool_choice": _TOOL_CALLING,
    "response_format": _STRUCTURED_OUTPUT,
    "structured_outputs": _STRUCTURED_OUTPUT,
}

# Capabilities whose route declarations are complete enough that a route
# not declaring one, while another route of its model does, is taken to lack
# it. Tool calling's were filled per host from provider model APIs (#1578)
# and reviewed provider docs (data/request_capabilities.json, #1579).
# Structured output's were not: the makers' own routes (Google AI Studio and
# Vertex, Z.AI, Moonshot, Alibaba, MiniMax) declare it on none of 50 routes
# while a third-party host of the same model does. For it only the model's
# declaration counts.
_ROUTE_DECLARED_CAPABILITIES = frozenset({_TOOL_CALLING})

# Route types whose requested_parameters the gateway derives from the very
# request being routed (or a body that names no route type). Orchestration
# sub-calls (fusion.*, advisor.*, subagent.*, *.web_search*) carry their
# parent's list while dropping or replacing its tools and response_format, so
# there the list does not describe the call and filters nothing.
_ROUTE_TYPES_DESCRIBED_BY_REQUESTED_PARAMETERS = frozenset({None, "chat.completions", "responses"})

# OpenRouter-style model-id suffixes. Append `:nitro` to a model id to
# re-sort the upstream provider list by throughput-first (equivalent to
# setting `provider.sort = "throughput"` in the request body — see
# https://openrouter.ai/docs/guides/routing/model-variants/nitro). The
# table is intentionally extensible: adding `:floor` (price-first),
# `:thinking`, etc is a one-line edit. Each value pair is the
# RoutePreferences field name + the value to force.
_VARIANT_SUFFIXES: dict[str, tuple[str, str]] = {
    ":nitro": ("sort", "throughput"),
    ":floor": ("sort", "price"),
}


# First-party platforms of mainland Chinese provider groups whose international
# API entity is separate or unclassified. This is a commercial preference, not
# a jurisdiction override. See docs/provider-routing-evidence.md.
_CN_GROUP_PLATFORMS = frozenset({
    "baidu", "byteplus", "kimi", "minimax", "siliconflow", "streamlake", "tencent", "zai",
})
_LAST_RESORT_RANK = 4_000

# Default prepaid floors, shared with Go through the signed routing snapshot.
# These never promote degraded routes or change BYOK, explicit order/sort,
# model fallback order or privacy eligibility.
_PREPAID_PROVIDER_MIN_RANK = {
    # Unified billing is not covered by startup credits.
    "cloudflare-workers-ai": 1_500,
    # Operator policy: prefer other eligible hosts; retain Venice as fallback.
    "venice": 1_600,
    # Last resort, after degraded (2_000+) and incident (3_000) ranks.
    # Match the serving provider, never the requested model or inference location.
    **{
        slug: _LAST_RESORT_RANK
        for slug, provider in PROVIDERS.items()
        if provider.provider_headquarters_country == PROVIDER_JURISDICTION_CN or slug in _CN_GROUP_PLATFORMS
    },
}

# Narrow, evidence-backed exceptions to the global provider preference. These
# affect only default routing; caller-supplied provider.order/sort still wins.
_MODEL_PROVIDER_PREFERENCE: dict[str, dict[str, int]] = {
    "z-ai/glm-5.2": {"parasail": -1},
    # Direct probes on 2026-10-05: NVIDIA accepted the model but returned no
    # headers within 95s; all three Chutes instances lacked evidence support.
    # Keep both routes observable and explicitly selectable while preferring
    # other backends for these exact models. Remove after verified recovery.
    "deepseek/deepseek-v4.1-flash": {"nvidia-nim": 3_000},
    "qwen/qwen3-235b-a22b-thinking-2507": {"chutes": 3_000},
}

_CandidateT = TypeVar("_CandidateT")


class RoutingCandidates(list[_CandidateT]):
    """List-compatible resolver result carrying the policy actually applied."""

    def __init__(self, candidates: list[_CandidateT], preferences: RoutePreferences) -> None:
        super().__init__(candidates)
        self.effective_preferences = preferences


def _coerce_routing_inputs(
    value: NormalizedRoutingInputs | dict[str, Any],
    settings: Settings | None,
) -> NormalizedRoutingInputs:
    if isinstance(value, NormalizedRoutingInputs):
        return value
    if settings is None:
        raise TypeError("raw routing bodies require Settings")
    return normalize_routing_inputs(value, settings)


def chat_route_candidates(
    inputs: NormalizedRoutingInputs | dict[str, Any],
    settings: Settings | None = None,
) -> list[Model]:
    inputs = _coerce_routing_inputs(inputs, settings)
    raw_ids, prefs = list(inputs.model_ids), inputs.preferences
    candidates: list[Model] = []
    seen: set[str] = set()
    for model_id in raw_ids:
        model = request_model(model_id)
        if model is None or not _supports_chat(model):
            raise _unsupported_model_error(model_id, model, decide=False)
        if model.id not in seen:
            candidates.append(model)
            seen.add(model.id)

    candidates = _filter_candidates_soft_data_collection(candidates, prefs, _apply_provider_filters)
    if not candidates:
        raise api_error(
            400,
            "No route candidates match the requested provider filters",
            ErrorType.MODEL_NOT_SUPPORTED,
        )
    candidates = _sort_candidates(candidates, prefs)
    if not prefs.allow_fallbacks:
        return candidates[:1]
    return candidates


_SEPARATORS = str.maketrans("", "", "._-")


def _loose_spelling(model_id: str) -> str:
    """The ID without case and without the separators people mix up (v4.1, v4-1)."""
    return model_id.lower().translate(_SEPARATORS)


def _has_own_route(model: Model) -> bool:
    """Whether GET /v1/models lists this ID and it is served by its own routes.

    A pool, or a name served through another model, has none: what it can serve
    depends on other models, so the hint leaves those to the list.
    """
    return (
        is_publicly_listed(model)
        and not is_listing_alias(model.id, MODELS)
        and model.id not in PRIVATE_PROXY_MODEL_TARGETS
        and model.id not in META_MODEL_IDS
        and bool(endpoints_for_model(model.id))
    )


def _unknown_model_error(model_id: str) -> HTTPException:
    """Refuse an ID that is no model, and name the one it was probably meant to be.

    The hint is about the name alone: the one ID with a route of its own that
    differs only in case and separators. Whether that model fits the request is for the next
    request to find out, which gets its own answer. Two such IDs are not
    chosen between. Every model ID is ASCII, so no other spelling is near one.
    A renamed publisher (system1models/) has its new name here, which is the
    name the hint should give.
    """
    spelling = _loose_spelling(model_id) if model_id.isascii() else None
    meant = [model.id for model in MODELS.values() if _loose_spelling(model.id) == spelling and _has_own_route(model)]
    hint = f"Did you mean {meant[0]}?" if len(meant) == 1 else "GET /v1/models lists the exact IDs"
    return api_error(400, f"Unknown model: {model_id}. {hint}", ErrorType.MODEL_NOT_SUPPORTED)


def _supports_chat(model: Model) -> bool:
    return model.supports_chat and not model.supports_rerank


def _unsupported_model_error(model_id: str, model: Model | None, *, decide: bool) -> HTTPException:
    if not decide:
        # An on-demand Featherless ID can be right and only lack a price now.
        on_demand = model_id.startswith(FEATHERLESS_PREFIX) and valid_native(model_id.removeprefix(FEATHERLESS_PREFIX))
        if model is None and not on_demand:
            return _unknown_model_error(model_id)
        return api_error(
            400,
            f"Model does not support chat completions: {model_id}",
            ErrorType.MODEL_NOT_SUPPORTED,
        )
    # A decision runs on a hosted decision model or on any chat model; "chat
    # completions" would send the caller looking for the wrong problem.
    if model is not None and model.supports_decide:
        # A hosted decision model reaches this arm only through a spelling
        # its own path does not take: a variant suffix or a fallback list.
        message = f"Decision model {model_id} takes no variant suffix or fallback models"
    elif model is not None:
        message = f"Model does not support decisions: {model_id}"
    elif model_id in DECIDE_MODEL_ALIASES:
        message = f"Unknown model: {model_id}. Send \"model\": \"{DECIDE_MODEL_ALIASES[model_id]}\""
    else:
        message = (
            f"Unknown model: {model_id}. A decision takes a decision model or a chat model "
            "from GET /v1/models"
        )
    return api_error(400, message, ErrorType.MODEL_NOT_SUPPORTED)


def chat_route_endpoint_candidates(
    inputs: NormalizedRoutingInputs | dict[str, Any],
    settings: Settings | None = None,
    *,
    defer_no_fallback_selection: bool = False,
    decide: bool = False,
) -> RoutingCandidates[tuple[Model, ModelEndpoint]]:
    inputs = _coerce_routing_inputs(inputs, settings)
    raw_ids, prefs = list(inputs.model_ids), inputs.preferences
    candidates: list[tuple[Model, ModelEndpoint]] = []
    seen: set[str] = set()
    for model_id in raw_ids:
        model = request_model(model_id)
        if model is None or not _supports_chat(model):
            raise _unsupported_model_error(model_id, model, decide=decide)
        for endpoint in endpoints_for_model(model.id):
            if endpoint.id in seen:
                continue
            candidates.append((model, endpoint))
            seen.add(endpoint.id)

    filtered = _filter_candidates_soft_data_collection(
        candidates, prefs, _apply_endpoint_provider_filters
    )
    if not filtered:
        raise _no_route_error(candidates, prefs)
    candidates = _sort_endpoint_candidates(filtered, prefs)
    if not prefs.allow_fallbacks and not defer_no_fallback_selection:
        candidates = candidates[:1]
    return RoutingCandidates(candidates, filtered.effective_preferences)


def image_route_endpoint_candidates(
    inputs: NormalizedRoutingInputs | dict[str, Any],
    settings: Settings | None = None,
    *,
    defer_no_fallback_selection: bool = False,
) -> list[tuple[Model, ModelEndpoint]]:
    """Resolve only models whose normalized image contract is implemented."""

    inputs = _coerce_routing_inputs(inputs, settings)
    raw_ids, prefs = list(inputs.model_ids), inputs.preferences
    candidates: list[tuple[Model, ModelEndpoint]] = []
    seen: set[str] = set()
    for model_id in raw_ids:
        model = MODELS.get(model_id)
        if model is None or model.id not in IMAGE_MODEL_ID_SET:
            raise api_error(
                400,
                f"Model does not support image generation: {model_id}",
                ErrorType.MODEL_NOT_SUPPORTED,
            )
        for endpoint in endpoints_for_model(model.id):
            if endpoint.id in seen:
                continue
            candidates.append((model, endpoint))
            seen.add(endpoint.id)

    candidates = _filter_candidates_soft_data_collection(
        candidates, prefs, _apply_endpoint_provider_filters
    )
    if not candidates:
        raise api_error(
            400,
            "No image route candidates match the requested provider filters",
            ErrorType.MODEL_NOT_SUPPORTED,
        )
    candidates = _sort_endpoint_candidates(candidates, prefs)
    if not prefs.allow_fallbacks and not defer_no_fallback_selection:
        return candidates[:1]
    return candidates


def catalog_endpoint_candidates(
    model: Model,
    prefs: RoutePreferences,
) -> list[tuple[Model, ModelEndpoint]]:
    """Endpoint candidates for the public model-endpoints catalog route.

    Unlike inference routing, this intentionally does not require
    `supports_chat`; the OpenRouter-compatible endpoint catalog should be able
    to describe any served model while still honoring provider filters.
    """
    if not is_publicly_listed(model):
        return []
    candidates = [(model, endpoint) for endpoint in endpoints_for_model(model.id)]
    candidates = _filter_candidates_soft_data_collection(
        candidates, prefs, _apply_endpoint_provider_filters
    )
    candidates = _sort_endpoint_candidates(candidates, prefs)
    if not prefs.allow_fallbacks:
        return candidates[:1]
    return candidates


def routing_pool_routes(
    model_id: str,
    settings: Settings | None = None,
) -> list[tuple[Model, ModelEndpoint]]:
    """Every (model, route) a chat request naming `model_id` can reach when the
    caller sets no preferences of its own.

    For a routing pool (trustedrouter/auto, cheap, eu, zdr, ...) this is the
    pool itself: its models, each on the routes the pool's own filters keep
    (Credits only, a privacy floor, an EU or renewable host list). A caller's
    filters, the gateway region and live availability only remove routes.
    An empty pool has no routes.
    """
    try:
        return list(chat_route_endpoint_candidates({"model": model_id}, settings or _app_settings()))
    except HTTPException:
        return []


@cache
def _app_settings() -> Settings:
    # The app builds its Settings once at startup from this environment, and
    # routing reads the auto ladder from them.
    return get_settings()


def routing_pool_discovery(
    model_id: str,
    settings: Settings | None = None,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The supported_parameters and input_modalities /v1/models may publish
    for a routing pool: what a request naming the pool is sure to get.

    Each field follows what routing does with it.

    - A parameter is published when every model the pool can route to has at
      least one pool route that accepts it, by the same test
      provider.require_parameters applies. So the pool never claims more than
      its weakest model, and a model's routes follow the same contract as
      naming that model directly.
      With provider.require_parameters: true, a request sending a published
      parameter keeps every model in the pool.
    - A capability-required parameter (tools, tool_choice, response_format,
      structured_outputs) is published when any pool route can serve it both
      with and without require_parameters, by the tests routing applies to the
      pool's models (_takes_capability_parameters and the require_parameters
      filter).
      Routing never sends one to a route the catalog says lacks it, whatever
      require_parameters says (CAPABILITY_REQUIRED_PARAMETERS), so a tools
      request reaches only the pool's tool-calling routes, as an image
      request reaches only routes that take images.
    - An input modality is published when any of the pool's routes accepts it.
      Routing always keeps only routes whose own input_modalities cover the
      request's (endpoint_supports_input_modalities), so an image request
      reaches only routes that take images.
    """
    routes_by_model: dict[str, list[ModelEndpoint]] = {}
    named: set[str] = set()
    modalities: dict[str, None] = {}
    pool_routes = routing_pool_routes(model_id, settings)
    # As _requested_model_ids sets it: the models routing chose, not the one named.
    pool_models = frozenset(model.id for model, _endpoint in pool_routes) - {model_id}
    declared_by_model: dict[str, frozenset[str]] = {}

    def serves_capability(parameter: str) -> bool:
        prefs = RoutePreferences(
            requested_parameters=frozenset({parameter}),
            capability_parameters=frozenset({parameter}),
            pool_model_ids=pool_models,
        )
        # Both tests, so a listed parameter is served with or without
        # provider.require_parameters (which also requires the route to name
        # it: a `tools` declaration does not cover tool_choice there).
        return any(
            _endpoint_supports_requested_parameters(endpoint, frozenset({parameter}))
            and _takes_capability_parameters(model, endpoint, prefs, declared_by_model)
            for model, endpoint in pool_routes
        )

    for model, endpoint in pool_routes:
        routes_by_model.setdefault(model.id, []).append(endpoint)
        named.update(endpoint.supported_parameters)
        # Missing route metadata means text only, as in the routing filter.
        modalities.update(dict.fromkeys(endpoint.input_modalities or ("text",)))
    published = [
        parameter
        # A capability can be served on the model's own declaration though no
        # route names it, so each is tested whether or not a route does.
        for parameter in (*named, *(name for name in CAPABILITY_REQUIRED_PARAMETERS if name not in named))
        if (
            serves_capability(parameter)
            if parameter in CAPABILITY_REQUIRED_PARAMETERS
            else all(
                any(
                    _endpoint_supports_requested_parameters(route, frozenset({parameter}))
                    for route in routes
                )
                for routes in routes_by_model.values()
            )
        )
    ]
    return union_supported_parameters(published), tuple(modalities)


def transcription_route_endpoint_candidates(
    inputs: NormalizedRoutingInputs,
) -> list[tuple[Model, ModelEndpoint]]:
    if (
        len(inputs.model_ids) != 1
        or inputs.model_ids[0] not in TRANSCRIPTION_MODELS
        or inputs.model_ids[0] not in MODELS
    ):
        raise api_error(400, "Model does not support transcription", ErrorType.MODEL_NOT_SUPPORTED)
    if not TRANSCRIPTION_MODELS[inputs.model_ids[0]].token_billed and (
        inputs.preferences.max_prompt_price_microdollars_per_million_tokens is not None
        or inputs.preferences.max_completion_price_microdollars_per_million_tokens is not None
    ):
        raise api_error(400, "Token-price limits do not apply to non-token-billed transcription", ErrorType.BAD_REQUEST)
    spec = TRANSCRIPTION_MODELS[inputs.model_ids[0]]
    candidates = [
        (m, e) for m, e in catalog_endpoint_candidates(MODELS[spec.id], inputs.preferences)
        if not e.is_byok and e.provider == spec.provider and e.upstream_id == spec.upstream_id
    ]
    if not candidates:
        raise api_error(400, "No transcription route meets the requested provider and privacy filters", ErrorType.MODEL_NOT_SUPPORTED)
    return candidates


def fetch_route_endpoint_candidates(
    inputs: NormalizedRoutingInputs,
) -> list[tuple[Model, ModelEndpoint]]:
    from trusted_router.web_fetch import FETCH_MODEL_ID

    if inputs.model_ids != (FETCH_MODEL_ID,):
        raise api_error(400, "Model does not support Fetch", ErrorType.MODEL_NOT_SUPPORTED)
    if (
        inputs.preferences.max_prompt_price_microdollars_per_million_tokens is not None
        or inputs.preferences.max_completion_price_microdollars_per_million_tokens is not None
    ):
        raise api_error(400, "Token-price limits do not apply to Fetch", ErrorType.BAD_REQUEST)
    candidates = [
        (model, endpoint)
        for model, endpoint in catalog_endpoint_candidates(MODELS[FETCH_MODEL_ID], inputs.preferences)
        if not endpoint.is_byok and endpoint.provider == "deepseek" and endpoint.upstream_id == "fetch"
    ]
    if not candidates:
        raise api_error(400, "No Fetch route meets the requested provider and privacy filters", ErrorType.MODEL_NOT_SUPPORTED)
    return candidates


def routing_pool_context_length(model_id: str, settings: Settings | None = None) -> int:
    """The context window /v1/models may publish for a routing pool: the
    largest effective window among the routes in the pool, or 0 when it routes
    to none. Routing sends a request only to hosts whose window holds it
    (candidates_fitting_context), so a request up to this size has a model in
    the pool and a larger one has none."""
    return max(
        (endpoint.effective_context_length(model) for model, endpoint in routing_pool_routes(model_id, settings)),
        default=0,
    )


def candidates_fitting_context(
    candidates: list[tuple[Model, ModelEndpoint]],
    *,
    prompt_tokens: int,
    completion_tokens: int,
) -> list[tuple[Model, ModelEndpoint]]:
    """The candidates whose model and host context windows hold the request.

    `prompt_tokens` is the estimate the hold is reserved on (the gateway's
    chars/4 count of the messages, plus a custom model's hidden prompt), and
    `completion_tokens` is the max_tokens the caller set, or 0 when it set
    none: without one a provider answers in whatever room the window leaves.
    A route with neither window known (0) is kept. When no
    candidate fits, the request is a 400 in OpenAI's context-length wording.
    """
    needed = prompt_tokens + completion_tokens
    fitting = [
        (model, endpoint)
        for model, endpoint in candidates
        if not (window := endpoint.effective_context_length(model)) or needed <= window
    ]
    if candidates and not fitting:
        raise context_length_error(
            max(endpoint.effective_context_length(model) for model, endpoint in candidates),
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        )
    return fitting


def context_length_error(window: int, *, prompt_tokens: int, completion_tokens: int) -> HTTPException:
    """OpenAI's context_length_exceeded error, in this API's error envelope."""
    if completion_tokens:
        message = (
            f"This model's maximum context length is {window} tokens. However, you "
            f"requested {prompt_tokens + completion_tokens} tokens ({prompt_tokens} in the "
            f"messages, {completion_tokens} in the completion). Please reduce the length "
            "of the messages or completion."
        )
    else:
        message = (
            f"This model's maximum context length is {window} tokens. However, your "
            f"messages resulted in {prompt_tokens} tokens. Please reduce the length of "
            "the messages."
        )
    return api_error(
        400, message, ErrorType.CONTEXT_LENGTH_EXCEEDED, extra={"param": "messages"},
    )


def speech_route_endpoint_candidates(
    inputs: NormalizedRoutingInputs,
) -> list[tuple[Model, ModelEndpoint]]:
    """Speech uses the same hard privacy, key, and provider policy as text."""
    if len(inputs.model_ids) != 1 or inputs.model_ids[0] not in SPEECH_MODELS:
        raise api_error(400, "Model does not support speech", ErrorType.MODEL_NOT_SUPPORTED)
    if not SPEECH_MODELS[inputs.model_ids[0]].token_billed and (
        inputs.preferences.max_prompt_price_microdollars_per_million_tokens is not None
        or inputs.preferences.max_completion_price_microdollars_per_million_tokens is not None
    ):
        raise api_error(400, "Token-price limits do not apply to non-token-billed speech", ErrorType.BAD_REQUEST)
    model = MODELS[inputs.model_ids[0]]
    candidates = catalog_endpoint_candidates(model, inputs.preferences)
    candidates = [(m, e) for m, e in candidates if not e.is_byok]
    if not candidates:
        raise api_error(400, "No speech routes match the requested provider filters", ErrorType.MODEL_NOT_SUPPORTED)
    return candidates


def decide_route_endpoint_candidates(
    inputs: NormalizedRoutingInputs | dict[str, Any],
    settings: Settings | None = None,
    *,
    defer_no_fallback_selection: bool = False,
) -> RoutingCandidates[tuple[Model, ModelEndpoint]]:
    """Endpoint candidates for a HOSTED decision model on POST /v1/decide.

    Only `supports_decide` models resolve here. A native decision request (an
    ordinary chat model the gateway drives with strict structured output)
    authorizes through `chat_route_endpoint_candidates` instead, because it
    really is a chat completion and bills as one. Cost here falls out of the
    per-endpoint prompt price: completion price is 0 on decision endpoints."""
    inputs = _coerce_routing_inputs(inputs, settings)
    raw_ids, prefs = list(inputs.model_ids), inputs.preferences
    candidates: list[tuple[Model, ModelEndpoint]] = []
    seen: set[str] = set()
    for model_id in raw_ids:
        model = MODELS.get(model_id)
        if model is None or not model.supports_decide:
            raise api_error(
                400,
                f"Model is not a decision model: {model_id}",
                ErrorType.MODEL_NOT_SUPPORTED,
            )
        for endpoint in endpoints_for_model(model.id):
            if endpoint.id in seen:
                continue
            candidates.append((model, endpoint))
            seen.add(endpoint.id)
    filtered = _filter_candidates_soft_data_collection(
        candidates, prefs, _apply_endpoint_provider_filters
    )
    if not filtered:
        raise api_error(
            400,
            "No route candidates match the requested provider filters",
            ErrorType.MODEL_NOT_SUPPORTED,
        )
    candidates = _sort_endpoint_candidates(filtered, prefs)
    if not prefs.allow_fallbacks and not defer_no_fallback_selection:
        candidates = candidates[:1]
    return RoutingCandidates(candidates, filtered.effective_preferences)


def embeddings_route_endpoint_candidates(
    inputs: NormalizedRoutingInputs | dict[str, Any],
    settings: Settings | None = None,
    *,
    defer_no_fallback_selection: bool = False,
) -> list[tuple[Model, ModelEndpoint]]:
    """Endpoint candidates for an embeddings request — the gateway-authorize
    analogue of `chat_route_endpoint_candidates`, accepting only
    `supports_embeddings` models. Cost falls out of the per-endpoint prompt
    price (completion price is 0 on embedding endpoints), so the enclave can
    authorize + bill an embeddings route exactly like a chat one."""
    inputs = _coerce_routing_inputs(inputs, settings)
    raw_ids, prefs = list(inputs.model_ids), inputs.preferences
    candidates: list[tuple[Model, ModelEndpoint]] = []
    seen: set[str] = set()
    for model_id in raw_ids:
        model = MODELS.get(model_id)
        if model is None:
            raise _unknown_model_error(model_id)
        if not model.supports_embeddings or model.supports_rerank:
            raise api_error(
                400,
                f"Model does not support embeddings: {model_id}",
                ErrorType.MODEL_NOT_SUPPORTED,
            )
        for endpoint in endpoints_for_model(model.id):
            if endpoint.id in seen:
                continue
            candidates.append((model, endpoint))
            seen.add(endpoint.id)

    candidates = _filter_candidates_soft_data_collection(
        candidates, prefs, _apply_endpoint_provider_filters
    )
    if not candidates:
        raise api_error(
            400,
            "No route candidates match the requested provider filters",
            ErrorType.MODEL_NOT_SUPPORTED,
        )
    candidates = _sort_endpoint_candidates(candidates, prefs)
    if not prefs.allow_fallbacks and not defer_no_fallback_selection:
        return candidates[:1]
    return candidates


def rerank_route_endpoint_candidates(
    inputs: NormalizedRoutingInputs | dict[str, Any],
    settings: Settings | None = None,
    *,
    defer_no_fallback_selection: bool = False,
) -> list[tuple[Model, ModelEndpoint]]:
    """Prepaid input-token routes for enabled rerank providers."""
    inputs = _coerce_routing_inputs(inputs, settings)
    raw_ids, prefs = list(inputs.model_ids), inputs.preferences
    candidates: list[tuple[Model, ModelEndpoint]] = []
    seen: set[str] = set()
    for model_id in raw_ids:
        model = MODELS.get(model_id)
        if model is None:
            raise _unknown_model_error(model_id)
        if not model.supports_rerank:
            raise api_error(
                400,
                f"Model does not support rerank: {model_id}",
                ErrorType.MODEL_NOT_SUPPORTED,
            )
        provider = PROVIDERS.get(model.provider)
        if provider is None or not provider.supports_rerank:
            raise api_error(
                400, f"Model does not support rerank: {model_id}", ErrorType.MODEL_NOT_SUPPORTED,
            )
        for endpoint in endpoints_for_model(model.id):
            if endpoint.provider != model.provider or endpoint.usage_type != "Credits":
                continue
            if endpoint.id in seen:
                continue
            candidates.append((model, endpoint))
            seen.add(endpoint.id)

    candidates = _filter_candidates_soft_data_collection(
        candidates, prefs, _apply_endpoint_provider_filters
    )
    if not candidates:
        raise api_error(
            400,
            "No route candidates match the requested provider filters",
            ErrorType.MODEL_NOT_SUPPORTED,
        )
    candidates = _sort_endpoint_candidates(candidates, prefs)
    if not prefs.allow_fallbacks and not defer_no_fallback_selection:
        return candidates[:1]
    return candidates


def video_route_endpoint_candidates(
    inputs: NormalizedRoutingInputs | dict[str, Any],
    settings: Settings | None = None,
    *,
    defer_no_fallback_selection: bool = False,
    video_resolution: str | None = None,
    pricing_effective_at: datetime | None = None,
    allowed_providers: frozenset[str] | None = None,
) -> list[tuple[Model, ModelEndpoint]]:
    """Resolve only provider endpoints backed by the attested video worker."""
    inputs = _coerce_routing_inputs(inputs, settings)
    raw_ids, prefs = list(inputs.model_ids), inputs.preferences
    candidates: list[tuple[Model, ModelEndpoint]] = []
    seen: set[str] = set()
    for model_id in raw_ids:
        model = MODELS.get(model_id)
        if model is None or not model.supports_video:
            raise api_error(
                400,
                f"Model does not support video generation: {model_id}",
                ErrorType.MODEL_NOT_SUPPORTED,
            )
        for endpoint in endpoints_for_model(model.id, at=pricing_effective_at):
            if endpoint.id in seen:
                continue
            # Intersect with the normalized caller policy below, before sorting
            # or selecting a single route. Soft-filter relaxation must never
            # restore a provider excluded by the enclave's capability set.
            if allowed_providers is not None and endpoint.provider not in allowed_providers:
                continue
            if video_resolution is not None:
                # All provider preferences must see the tariff that authorize
                # will freeze, including price caps, sorting and no-fallbacks.
                priced_endpoint = video_endpoint_for_resolution(endpoint, video_resolution)
                if priced_endpoint is None:
                    continue
                endpoint = priced_endpoint
            candidates.append((model, endpoint))
            seen.add(endpoint.id)

    candidates = _filter_candidates_soft_data_collection(
        candidates, prefs, _apply_endpoint_provider_filters
    )
    if not candidates:
        raise api_error(
            400,
            "No video route candidates match the requested provider filters",
            ErrorType.PROVIDER_NOT_SUPPORTED if video_resolution is not None else ErrorType.MODEL_NOT_SUPPORTED,
        )
    candidates = _sort_endpoint_candidates(candidates, prefs)
    if not prefs.allow_fallbacks and not defer_no_fallback_selection:
        return candidates[:1]
    return candidates


def provider_route_preferences(body: dict[str, Any]) -> RoutePreferences:
    raw_provider = body.get("provider")
    raw = raw_provider if isinstance(raw_provider, dict) else {}
    unknown = sorted(set(raw) - _PROVIDER_ROUTING_FIELDS)
    if unknown:
        raise api_error(
            400,
            f"Unknown provider routing option: {unknown[0]}",
            ErrorType.BAD_REQUEST,
        )

    order = tuple(_provider_filter_list("order", raw.get("order")))
    only = frozenset(_provider_filter_list("only", raw.get("only")))
    ignore = frozenset(_provider_filter_list("ignore", raw.get("ignore")))
    # A provider exclusion survives a preview rename. Never expand an allowlist.
    if "onton" in ignore:
        ignore = ignore | {"stealth"}
    top_level_allow_fallbacks = body.get("allow_fallbacks")
    nested_allow_fallbacks = raw.get("allow_fallbacks")
    if top_level_allow_fallbacks is not None and not isinstance(
        top_level_allow_fallbacks, bool
    ):
        raise api_error(400, "allow_fallbacks must be a boolean", ErrorType.BAD_REQUEST)
    if nested_allow_fallbacks is not None and not isinstance(nested_allow_fallbacks, bool):
        raise api_error(400, "provider.allow_fallbacks must be a boolean", ErrorType.BAD_REQUEST)
    if (
        top_level_allow_fallbacks is not None
        and nested_allow_fallbacks is not None
        and top_level_allow_fallbacks != nested_allow_fallbacks
    ):
        raise api_error(
            400,
            "allow_fallbacks conflicts with provider.allow_fallbacks",
            ErrorType.BAD_REQUEST,
        )
    allow_fallbacks = (
        top_level_allow_fallbacks
        if top_level_allow_fallbacks is not None
        else nested_allow_fallbacks
    )
    if allow_fallbacks is None:
        allow_fallbacks_bool = True
    else:
        allow_fallbacks_bool = allow_fallbacks

    data_collection = raw.get("data_collection")
    if data_collection is not None:
        data_collection = str(data_collection).strip().lower()
        if data_collection not in {"allow", "deny"}:
            raise api_error(
                400,
                "provider.data_collection must be 'allow' or 'deny'",
                ErrorType.BAD_REQUEST,
            )

    sort, sort_partition = _sort_preferences(raw.get("sort"))
    usage_type = _usage_type(raw.get("usage") or raw.get("usage_type") or raw.get("billing"))
    provider_jurisdiction = _provider_jurisdiction(
        raw.get("jurisdiction")
        or raw.get("country")
        or raw.get("headquarters_country")
        or raw.get("provider_country")
    )

    # provider.min_privacy: route only to providers with this exact posture.
    # Accepts friendly names ("zdr", "confidential", "no_store", "any").
    # Unknown values are a 400 so a typo cannot silently weaken the request.
    min_privacy_rank = 0
    min_privacy = raw.get("min_privacy")
    if min_privacy is not None:
        key = str(min_privacy).strip().lower()
        if key not in PRIVACY_TIER_ALIASES:
            raise api_error(
                400,
                "provider.min_privacy must be one of: open, no_store, zdr, verified, trusted (open aliases: standard, any; verified aliases: confidential, e2e, e2ee)",
                ErrorType.BAD_REQUEST,
            )
        min_privacy_rank = PRIVACY_TIER_ALIASES[key]
    privacy_requirements = frozenset({min_privacy_rank}) if min_privacy_rank else frozenset()

    zdr = raw.get("zdr")
    if zdr is not None and not isinstance(zdr, bool):
        raise api_error(400, "provider.zdr must be a boolean", ErrorType.BAD_REQUEST)
    if zdr:
        privacy_requirements = privacy_requirements | frozenset({PRIVACY_TIER_ZERO_RETENTION})
        min_privacy_rank = max(privacy_requirements)

    require_parameters = raw.get("require_parameters", False)
    if not isinstance(require_parameters, bool):
        raise api_error(
            400,
            "provider.require_parameters must be a boolean",
            ErrorType.BAD_REQUEST,
        )
    requested_parameters = _requested_parameters(body)
    capability_parameters = (
        frozenset(name for name in requested_parameters if name in CAPABILITY_REQUIRED_PARAMETERS)
        if body.get("route_type") in _ROUTE_TYPES_DESCRIBED_BY_REQUESTED_PARAMETERS
        else frozenset()
    )
    max_prompt_price, max_completion_price = _max_token_prices(raw.get("max_price"))

    return RoutePreferences(
        order=order,
        only=only,
        ignore=ignore,
        allow_fallbacks=allow_fallbacks_bool,
        data_collection=data_collection,
        min_privacy_rank=min_privacy_rank,
        privacy_requirements=privacy_requirements,
        sort=sort,
        sort_partition=sort_partition,
        usage_type=usage_type,
        provider_jurisdiction=provider_jurisdiction,
        require_parameters=require_parameters,
        requested_parameters=requested_parameters,
        capability_parameters=capability_parameters,
        input_modalities=_requested_input_modalities(body),
        max_prompt_price_microdollars_per_million_tokens=max_prompt_price,
        max_completion_price_microdollars_per_million_tokens=max_completion_price,
        aligned_only=body.get("aligned_only") is True,
        preferred_max_latency=parse_thresholds(raw.get("preferred_max_latency"), "preferred_max_latency"),
        preferred_min_throughput=parse_thresholds(raw.get("preferred_min_throughput"), "preferred_min_throughput"),
    )


def _requested_input_modalities(body: dict[str, Any]) -> frozenset[str]:
    raw = body.get("input_modalities")
    if raw is None:
        return frozenset()
    if not isinstance(raw, list) or any(
        not isinstance(value, str) or value not in {"text", "image", "audio", "video"}
        for value in raw
    ):
        raise api_error(400, "input_modalities must be a supported modality array", ErrorType.BAD_REQUEST)
    return frozenset(raw)


def endpoint_supports_input_modalities(
    endpoint: ModelEndpoint, requested: frozenset[str],
) -> bool:
    # Missing endpoint metadata must never inherit a model-level vision union.
    return requested.issubset(endpoint.input_modalities or ("text",))


def _requested_parameters(body: dict[str, Any]) -> frozenset[str]:
    raw = body.get("requested_parameters")
    if raw is None:
        return frozenset()
    if not isinstance(raw, list) or any(not isinstance(item, str) for item in raw):
        raise api_error(400, "requested_parameters must be a string array", ErrorType.BAD_REQUEST)
    return frozenset(item.strip() for item in raw if item.strip())


def _max_token_prices(value: Any) -> tuple[int | None, int | None]:
    if value is None:
        return None, None
    if not isinstance(value, dict):
        raise api_error(400, "provider.max_price must be an object", ErrorType.BAD_REQUEST)
    unknown = sorted(set(value) - {"prompt", "completion"})
    if unknown:
        raise api_error(
            400,
            f"Unsupported provider.max_price option: {unknown[0]}",
            ErrorType.BAD_REQUEST,
        )
    return (
        _price_limit_microdollars(value.get("prompt"), "provider.max_price.prompt"),
        _price_limit_microdollars(value.get("completion"), "provider.max_price.completion"),
    )


def _price_limit_microdollars(value: Any, field: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise api_error(400, f"{field} must be a non-negative decimal", ErrorType.BAD_REQUEST)
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise api_error(400, f"{field} must be a non-negative decimal", ErrorType.BAD_REQUEST) from None
    if not amount.is_finite() or amount < 0:
        raise api_error(400, f"{field} must be a non-negative decimal", ErrorType.BAD_REQUEST)
    microdollars = amount * Decimal(1_000_000)
    if microdollars != microdollars.to_integral_value():
        raise api_error(
            400,
            f"{field} supports at most six decimal places",
            ErrorType.BAD_REQUEST,
        )
    return int(microdollars)


def _strip_variant_suffix(model_id: str) -> tuple[str, dict[str, str]]:
    """Detect an OpenRouter-style variant suffix on the model id. Returns
    `(stripped_id, overrides)`. `overrides` is empty if no suffix matches.
    Multiple suffixes don't compose today — first match wins."""
    for suffix, (key, value) in _VARIANT_SUFFIXES.items():
        if model_id.endswith(suffix):
            return model_id[: -len(suffix)], {key: value}
    return model_id, {}


def canonical_model_id(model_id: str) -> str:
    """The catalog id routing resolves a request's model string to.

    Routing rewrites what the client typed before it looks anything up: a
    variant suffix is stripped (`:nitro`, `:floor`), an alias is followed, a
    dated snapshot suffix is dropped (`-2026-09-19`), a bare OpenAI name gains
    its vendor prefix -- and these compose. A guard that must hold for a MODEL
    has to compare THIS id, never the raw string: `trev-1.0:nitro` and
    `trev-1.0-2026-09-19` are both `trev-1.0` to the router and different
    strings to `==`. Written as "whatever routing would do" rather than as a
    list of spellings, so a rewrite added later is covered without anyone
    remembering this function exists.
    """
    stripped, _overrides = _strip_variant_suffix(model_id)
    return resolve_model_alias(stripped)


def _routing_for_body(
    body: dict[str, Any], settings: Settings
) -> tuple[list[str], RoutePreferences]:
    """Strip variant suffixes from `body.model` / `body.models[]`, expand
    AUTO, build the RoutePreferences. Suffix-derived overrides win over
    body-set fields (per OpenRouter: the suffix is the explicit shorthand
    and is meant to be authoritative)."""
    prefs = provider_route_preferences(body)
    ids, overrides = _requested_model_ids(
        body,
        settings,
        include_fallback_models=prefs.allow_fallbacks,
    )
    # This is a request constraint, not a rewrite rule. The edge delegates
    # local model IDs to this check even when an alias resolves to one.
    if LOCAL_GATEWAY_MODELS.keys() & set(ids) and (body.get("model") != ids[0] or body.get("models") or len(ids) != 1):
        raise api_error(400, "Local inference requires a single exact model", ErrorType.BAD_REQUEST)
    if "pool_model_ids" in overrides:
        prefs = dataclasses.replace(prefs, pool_model_ids=overrides["pool_model_ids"])
    if "sort" in overrides:
        prefs = dataclasses.replace(prefs, sort=overrides["sort"])
    # A caller's explicit pin must not be replaced by the Trusted pool's
    # preference, especially when allow_fallbacks=False makes it a hard pin.
    if "order" in overrides and not (
        prefs.order and PRIVACY_TIER_TRUSTED in overrides.get("privacy_requirements", ())
    ):
        prefs = dataclasses.replace(
            prefs,
            order=tuple(_provider_filter_list("order", overrides["order"])),
        )
    if "only" in overrides:
        override_only = frozenset(_provider_filter_list("only", overrides["only"]))
        effective_only = override_only if not prefs.only else prefs.only & override_only
        if not effective_only:
            raise api_error(
                400,
                "No route candidates match the requested provider filters",
                ErrorType.MODEL_NOT_SUPPORTED,
            )
        prefs = dataclasses.replace(prefs, only=effective_only)
    if overrides.get("renewable_energy_only"):
        eligible = renewable_provider_slugs()
        effective_only = eligible if not prefs.only else prefs.only & eligible
        if not effective_only:
            raise api_error(400, "No renewable-energy route matches the provider filters", ErrorType.MODEL_NOT_SUPPORTED)
        prefs = dataclasses.replace(prefs, only=effective_only)
    override_requirements = frozenset(
        int(requirement) for requirement in overrides.get("privacy_requirements", ())
    )
    if override_requirements:
        requirements = prefs.privacy_requirements | override_requirements
        prefs = dataclasses.replace(
            prefs,
            min_privacy_rank=max(requirements),
            privacy_requirements=requirements,
            measured_privacy_pool=bool(override_requirements & {PRIVACY_TIER_CONFIDENTIAL, PRIVACY_TIER_TRUSTED}),
        )
    if overrides.get("usage") == "Credits":
        if prefs.usage_type == "BYOK":
            raise api_error(
                400,
                "TrustedRouter orchestration models do not support BYOK routes",
                ErrorType.MODEL_NOT_SUPPORTED,
            )
        prefs = dataclasses.replace(prefs, usage_type="Credits")
    if "provider_jurisdiction" in overrides:
        jurisdiction = overrides["provider_jurisdiction"]
        if prefs.provider_jurisdiction and prefs.provider_jurisdiction != jurisdiction:
            raise api_error(
                400,
                "Requested model requires provider.jurisdiction='us'",
                ErrorType.MODEL_NOT_SUPPORTED,
            )
        prefs = dataclasses.replace(prefs, provider_jurisdiction=jurisdiction)
    if not prefs.allow_fallbacks and prefs.order:
        # OpenRouter treats `order` as a preference while fallbacks are enabled,
        # but disabling fallbacks prevents routing outside that ordered set.
        # Keep an explicit `only` restriction as the ceiling by intersecting it
        # with `order`; a disjoint request then fails closed in the normal
        # provider-filter path instead of silently selecting an unlisted host.
        ordered_providers = frozenset(prefs.order)
        effective_only = (
            prefs.only & ordered_providers if prefs.only else ordered_providers
        )
        if not effective_only:
            raise api_error(
                400,
                "No route candidates match the requested provider filters",
                ErrorType.MODEL_NOT_SUPPORTED,
            )
        prefs = dataclasses.replace(prefs, only=effective_only)
    return ids, prefs


def normalize_routing_inputs(
    body: dict[str, Any],
    settings: Settings,
    *,
    resolved_region: str | None = None,
) -> NormalizedRoutingInputs:
    """Build the one routing object selectors and Stage C are allowed to read."""

    from trusted_router.retired_models import reject_retired_models

    fallback_models = body.get("models")
    reject_retired_models(
        body.get("model"),
        *(fallback_models if isinstance(fallback_models, list) else []),
    )

    model_ids, preferences = _routing_for_body(body, settings)
    return NormalizedRoutingInputs(
        model_ids=tuple(model_ids),
        preferences=preferences,
        route_type=str(body["route_type"]) if body.get("route_type") is not None else None,
        region=resolved_region if resolved_region is not None else body.get("region"),
        service_tier=(
            str(body["service_tier"]).strip().lower()
            if body.get("service_tier") is not None
            else None
        ),
        usage_type=preferences.usage_type,
        fallback_policy=preferences.allow_fallbacks,
    )


def resolved_route_preferences(body: dict[str, Any], settings: Settings) -> RoutePreferences:
    """Return the authoritative preferences after aliases and suffixes resolve.

    Cross-cutting policy gates must use this instead of reparsing raw provider
    fields, otherwise shorthand such as ``:zdr`` can diverge from routing.
    """
    return normalize_routing_inputs(body, settings).preferences


# OpenAI-style dated snapshot suffix, e.g. the "-2025-04-14" in
# "gpt-4.1-2025-04-14". Anthropic-style undashed dates ("20241022") don't match.
_DATED_SNAPSHOT_RE = re.compile(r"-\d{4}-\d{2}-\d{2}$")


def resolve_model_alias(model_id: str) -> str:
    """Map a bare or dated OpenAI-style id to its canonical catalog id.

    The OpenAI SDK and LiteLLM send the *bare* name (`gpt-4.1`) or OpenAI's
    *dated snapshot* (`gpt-4.1-2025-04-14`); our catalog ids are vendor-prefixed
    (`openai/gpt-4.1`). Accept what that tooling sends so it works against TR with
    no client-side shim. Conservative by design: only rewrites when the resolved
    id actually exists in the catalog — a genuinely unknown model is returned
    unchanged and still surfaces MODEL_NOT_SUPPORTED downstream. Catalog ids
    (already vendor-prefixed) short-circuit on the first check, so real ids and
    meta ids (AUTO / fusion / zdr / …) are never altered.
    """
    model_id = canonical_router_model_id(model_id)
    if model_id in ROUTING_MODEL_ALIAS_TARGETS:
        return ROUTING_MODEL_ALIAS_TARGETS[model_id]
    if model_id in MODELS:
        return model_id
    resolved = _resolve_bare_or_dated(model_id)
    if resolved != model_id or "/" in model_id:
        return resolved
    return native_model_id_targets().get(model_id, model_id)


def _resolve_bare_or_dated(model_id: str) -> str:
    base = _DATED_SNAPSHOT_RE.sub("", model_id)
    for candidate in (model_id, base):
        if candidate in MODELS:
            return candidate
        prefixed = f"openai/{candidate}"
        if prefixed in MODELS:
            return prefixed
    return model_id


def native_model_id_target(model_id: str) -> str | None:
    """The catalog model a request's id names through the native id map, or
    None when it resolves any other way (or not at all)."""
    stripped, _overrides = _strip_variant_suffix(model_id)
    resolved = resolve_model_alias(stripped)
    if resolved == stripped or native_model_id_targets().get(stripped) != resolved:
        return None
    return resolved


# The provider whose own model ids are accepted as written, and the undashed
# date its ids may end with ("claude-haiku-4-5-20251001").
NATIVE_ID_PROVIDER = "anthropic"
_NATIVE_DATE_SUFFIX_RE = re.compile(r"-\d{8}$")


def native_model_id_targets() -> dict[str, str]:
    """Anthropic's own model ids, each mapped to the catalog model it names.

    Claude Code and the Anthropic SDKs send Anthropic's ids (`claude-opus-5-5`);
    catalog ids are vendor-prefixed and dotted (`anthropic/claude-opus-5.5`).
    The map is read from the catalog, not derived by spelling: a key is the
    upstream id of a model's direct Anthropic route, so the id the client
    typed is the id that route sends upstream. A dated upstream id is also
    reachable by its undated form.

    A closed set by design. The routing snapshot lists these keys beside the
    alias targets, so the Go evaluator hands such a request to this resolver
    instead of answering for an id it does not know. A spelling an older rule
    already resolves is left to that rule, and one that two models claim is
    left out, as is an internal-only model.
    """
    exact: dict[str, set[str]] = {}
    undated: dict[str, set[str]] = {}
    for endpoint in MODEL_ENDPOINTS.values():
        if endpoint.provider != NATIVE_ID_PROVIDER:
            continue
        model = MODELS.get(endpoint.model_id)
        native = endpoint.upstream_id
        if model is None or not model.supports_messages or not native or "/" in native:
            continue
        # A model with its own admission rule is asked for by its catalog id,
        # which is the spelling that rule reads.
        if model.internal_only or names_router_model(model.id):
            continue
        exact.setdefault(native, set()).add(endpoint.model_id)
        base = _NATIVE_DATE_SUFFIX_RE.sub("", native)
        if base != native:
            undated.setdefault(base, set()).add(endpoint.model_id)
    out: dict[str, str] = {}
    for spellings in (undated, exact):  # an exact id outranks an undated form
        for spelling, model_ids in spellings.items():
            if len(model_ids) != 1:
                out.pop(spelling, None)
                continue
            out[spelling] = next(iter(model_ids))
    return {
        spelling: model_id
        for spelling, model_id in sorted(out.items())
        if canonical_router_model_id(spelling) == spelling
        and spelling not in ROUTING_MODEL_ALIAS_TARGETS
        and _resolve_bare_or_dated(spelling) == spelling
    }


def _requested_model_ids(
    body: dict[str, Any],
    settings: Settings,
    *,
    include_fallback_models: bool = True,
) -> tuple[list[str], dict[str, Any]]:
    ids: list[str] = []
    overrides: dict[str, Any] = {}
    pool_ids: set[str] = set()
    named_ids: set[str] = set()

    def take(raw: str) -> None:
        if raw.startswith("featherless/"):
            if raw != body.get("model") or body.get("models"):
                raise api_error(400, "Featherless requires a single exact model", ErrorType.BAD_REQUEST)
            ids.append(raw)
            return
        stripped, ovr = _strip_variant_suffix(raw)
        stripped = resolve_model_alias(stripped)
        if stripped in META_MODEL_IDS:
            overrides["usage"] = "Credits"
        if stripped == GREEN_MODEL_ID:
            overrides["renewable_energy_only"] = True
        if stripped in US_PROVIDER_ONLY_MODEL_IDS:
            overrides["provider_jurisdiction"] = PROVIDER_JURISDICTION_US
        if stripped in {
            SYNTH_MODEL_ID,
            SYNTH_CODE_MODEL_ID,
            FUSION_MODEL_ID,
            FUSION_CODE_MODEL_ID,
            SELECTOR_MODEL_ID,
            MAPREDUCE_MODEL_ID,
        }:
            raise api_error(
                501,
                "TrustedRouter orchestration models execute only inside the attested gateway; control-plane routing must not silently degrade to a single model",
                ErrorType.ENDPOINT_NOT_SUPPORTED,
            )
        if ovr:
            overrides.update(ovr)
        enforced_privacy_tier = ROUTING_MODEL_MIN_PRIVACY_TIERS.get(stripped)
        if enforced_privacy_tier is not None:
            # Retain every requested posture. ZDR and E2EE are orthogonal: a
            # fallback list that names both requires endpoints satisfying both,
            # independent of model order.
            requirements = set(overrides.get("privacy_requirements", ()))
            requirements.add(enforced_privacy_tier)
            overrides["privacy_requirements"] = frozenset(requirements)
        # ZDR uses the normal host ranking inside its privacy-filtered pool.
        # An implicit order would override both commercial floors and user pins.
        if stripped == E2E_MODEL_ID:
            overrides["order"] = "tinfoil,phala"
        elif stripped == TRUSTED_MODEL_ID:
            overrides["order"] = ",".join(TRUSTED_PROVIDER_ORDER)
        elif stripped == EU_MODEL_ID:
            provider_order = ",".join(EU_FOCUSED_PROVIDER_ORDER)
            overrides["order"] = provider_order
            overrides["only"] = provider_order
        expanded = _expand_model_id(stripped, settings)
        (pool_ids if expanded != [stripped] else named_ids).update(expanded)
        ids.extend(expanded)

    model_id = str(body.get("model") or "").strip()
    if model_id:
        take(model_id)

    fallback_models = body.get("models")
    if not model_id and not include_fallback_models and fallback_models is not None:
        if not isinstance(fallback_models, list):
            raise api_error(400, "models must be an array of model IDs", ErrorType.BAD_REQUEST)
        if not fallback_models:
            raise api_error(400, "model is required", ErrorType.BAD_REQUEST)
        primary = fallback_models[0]
        if not isinstance(primary, str) or not primary.strip():
            raise api_error(400, "models must contain only model IDs", ErrorType.BAD_REQUEST)
        take(primary.strip())
    elif include_fallback_models and fallback_models is not None:
        if not isinstance(fallback_models, list):
            raise api_error(400, "models must be an array of model IDs", ErrorType.BAD_REQUEST)
        for item in fallback_models:
            if not isinstance(item, str) or not item.strip():
                raise api_error(400, "models must contain only model IDs", ErrorType.BAD_REQUEST)
            take(item.strip())

    if not ids:
        raise api_error(400, "model is required", ErrorType.BAD_REQUEST)
    if pool_ids - named_ids:
        overrides["pool_model_ids"] = frozenset(pool_ids - named_ids)
    return ids, overrides


def _expand_model_id(model_id: str, settings: Settings) -> list[str]:
    if model_id == AUTO_MODEL_ID:
        return [candidate.id for candidate in auto_candidate_models(settings.auto_model_order)]
    meta_candidates = meta_candidate_models(model_id)
    if meta_candidates:
        return [candidate.id for candidate in meta_candidates]
    if model_id in PRIVATE_PROXY_MODEL_TARGETS:
        # A missing backing model is a refusal, never a concrete alias model
        # or permission to silently choose a different private-proxy target.
        raise api_error(
            400,
            f"Model does not support chat completions: {model_id}",
            ErrorType.MODEL_NOT_SUPPORTED,
        )
    return [model_id]


def _filter_candidates_soft_data_collection(
    candidates: list[_CandidateT],
    prefs: RoutePreferences,
    apply_fn: Callable[[list[_CandidateT], RoutePreferences], list[_CandidateT]],
) -> RoutingCandidates[_CandidateT]:
    """Apply provider filters with data_collection='deny' as a soft preference.

    Some OpenRouter-migrated clients send this compatibility flag on every request
    unconditionally, so it must not hard-fail routing when it is the only filter
    emptying an otherwise valid route. Explicit privacy floors and provider
    inclusion/exclusion filters remain hard.
    """
    filtered = apply_fn(candidates, prefs)
    # Keep OpenRouter compatibility soft only when it is the request's sole
    # privacy preference. Once a caller also asks for an explicit ZDR/E2EE
    # posture, silently dropping `deny` would violate the composed contract.
    if (
        not filtered
        and prefs.data_collection == "deny"
        and not _required_privacy_postures(prefs)
    ):
        relaxed = dataclasses.replace(prefs, data_collection=None)
        filtered = apply_fn(candidates, relaxed)
        if filtered:
            prefs = relaxed
    return RoutingCandidates(filtered, prefs)


def _required_privacy_postures(prefs: RoutePreferences) -> frozenset[int]:
    """Return every posture the route must satisfy.

    ``min_privacy_rank`` remains accepted for internal callers created before
    posture composition became explicit.
    """

    requirements = prefs.privacy_requirements
    if prefs.min_privacy_rank:
        requirements = requirements | {prefs.min_privacy_rank}
    return frozenset(requirements)


def _apply_provider_filters(candidates: list[Model], prefs: RoutePreferences) -> list[Model]:
    out: list[Model] = []
    privacy_requirements = _required_privacy_postures(prefs)
    declared_by_model: dict[str, frozenset[str]] = {}
    for model in candidates:
        if prefs.aligned_only and not is_standard_model(model):
            continue
        provider = PROVIDERS[model.provider]
        if prefs.only and model.provider not in prefs.only:
            continue
        if model.provider in prefs.ignore:
            continue
        if not _provider_matches_jurisdiction(provider, prefs.provider_jurisdiction):
            continue
        model_endpoints = endpoints_for_model(model.id)
        # Retention and confidential-compute guarantees are orthogonal. A TEE
        # route with no tracked retention promise must not satisfy deny/ZDR.
        if prefs.data_collection == "deny" and not any(
            not endpoint_stores_content(endpoint) for endpoint in model_endpoints
        ):
            continue
        if privacy_requirements and not any(
            all(
                endpoint_meets_privacy_requirement(endpoint, requirement)
                for requirement in privacy_requirements
            )
            for endpoint in model_endpoints
        ):
            continue
        if (
            prefs.require_parameters
            or prefs.capability_parameters
            or prefs.input_modalities
            or prefs.max_prompt_price_microdollars_per_million_tokens is not None
            or prefs.max_completion_price_microdollars_per_million_tokens is not None
        ) and not any(
            _endpoint_matches_parameter_and_price_filters(endpoint, prefs)
            and _takes_capability_parameters(model, endpoint, prefs, declared_by_model)
            for endpoint in model_endpoints
        ):
            continue
        out.append(model)
    return out


def _sort_candidates(candidates: list[Model], prefs: RoutePreferences) -> list[Model]:
    with_index = list(enumerate(candidates))
    provider_order = {provider: index for index, provider in enumerate(prefs.order)}

    def key(item: tuple[int, Model]) -> tuple[int, int, int]:
        original_index, model = item
        order_rank = provider_order.get(model.provider, len(provider_order))
        if prefs.sort == "price":
            sort_rank = (
                model.prompt_price_microdollars_per_million_tokens
                + model.completion_price_microdollars_per_million_tokens
            )
        elif prefs.sort in {"latency", "throughput"}:
            sort_rank = measured_provider_rank(model.provider, prefs.sort)
        else:
            # Default: preserve the caller's explicit `models` array order. The
            # reliability preference is applied at the ENDPOINT level (which host
            # serves a model), NOT here — reordering an explicit fallback list
            # would violate the caller's intended order.
            sort_rank = original_index
        return order_rank, sort_rank, original_index

    return [model for _, model in sorted(with_index, key=key)]


def endpoint_matches_provider(
    endpoint: ModelEndpoint, prefs: RoutePreferences, privacy_requirements: frozenset[int],
) -> bool:
    """Hard provider constraints that can be checked before fetching a price."""
    # Match the public pin without changing the identity passed to the gateway.
    listed = listing_provider(endpoint)
    return (
        (not prefs.only or listed in prefs.only)
        and endpoint.provider not in prefs.ignore and listed not in prefs.ignore
        and (prefs.usage_type is None or endpoint.usage_type == prefs.usage_type)
        and _provider_matches_jurisdiction(PROVIDERS[endpoint.provider], prefs.provider_jurisdiction)
        and all(endpoint_meets_privacy_requirement(endpoint, req) for req in privacy_requirements)
    )


def _apply_endpoint_provider_filters(
    candidates: list[tuple[Model, ModelEndpoint]],
    prefs: RoutePreferences,
) -> list[tuple[Model, ModelEndpoint]]:
    out: list[tuple[Model, ModelEndpoint]] = []
    privacy_requirements = _required_privacy_postures(prefs)
    declared_by_model: dict[str, frozenset[str]] = {}
    for model, endpoint in candidates:
        if prefs.aligned_only and not is_standard_route(model, endpoint):
            continue
        if not endpoint_matches_provider(endpoint, prefs, privacy_requirements):
            continue
        if prefs.data_collection == "deny" and endpoint_stores_content(endpoint):
            continue
        if not _endpoint_matches_parameter_and_price_filters(endpoint, prefs):
            continue
        if not _takes_capability_parameters(model, endpoint, prefs, declared_by_model):
            continue
        out.append((model, endpoint))
    return out


def _takes_capability_parameters(
    model: Model,
    endpoint: ModelEndpoint,
    prefs: RoutePreferences,
    declared_by_model: dict[str, frozenset[str]],
) -> bool:
    """Whether a route may serve every capability-required parameter the
    request sends (CAPABILITY_REQUIRED_PARAMETERS). A route that declares one
    takes it. A route that does not is refused only on the catalog's evidence:

    - another route of the same model declares it, for a capability whose
      route declarations are kept per host (_ROUTE_DECLARED_CAPABILITIES); or
    - neither the model nor any of its routes declares it, and routing chose
      the model from a pool (prefs.pool_model_ids).

    Otherwise the model's own declaration, or the caller naming the model,
    stands for the route: GPT-4, Azure's GPT-5.6 deployments and Doubao Seed
    call tools while the catalog declares tools for none of them, so silence
    is a gap, not a refusal. `declared_by_model` caches each model's route
    declarations for one call.
    """
    for parameter in prefs.capability_parameters:
        accepted = CAPABILITY_REQUIRED_PARAMETERS[parameter]
        if not accepted.isdisjoint(endpoint.supported_parameters):
            continue
        if model.id not in declared_by_model:
            declared_by_model[model.id] = frozenset(
                name
                for route in endpoints_for_model(model.id)
                for name in route.supported_parameters
            )
        if not accepted.isdisjoint(declared_by_model[model.id]):
            if accepted in _ROUTE_DECLARED_CAPABILITIES:
                return False
        elif accepted.isdisjoint(model.supported_parameters) and model.id in prefs.pool_model_ids:
            return False
    return True


def _no_route_error(
    candidates: list[tuple[Model, ModelEndpoint]],
    prefs: RoutePreferences,
) -> HTTPException:
    """The 400 for a request no candidate route survives. When the provider
    filters alone keep a route, the capability-required parameters emptied
    the list, and the error names them."""

    def kept(parameters: frozenset[str]) -> bool:
        return bool(
            _filter_candidates_soft_data_collection(
                candidates,
                dataclasses.replace(prefs, capability_parameters=parameters),
                _apply_endpoint_provider_filters,
            )
        )

    if not prefs.capability_parameters or not kept(frozenset()):
        return api_error(
            400,
            "No route candidates match the requested provider filters",
            ErrorType.MODEL_NOT_SUPPORTED,
        )
    unsupported = sorted(
        parameter
        for parameter in prefs.capability_parameters
        if not kept(frozenset({parameter}))
    )
    if unsupported:
        named = ", ".join(unsupported)
        plural = "s" if len(unsupported) > 1 else ""
        text = f"No route for the requested model supports the parameter{plural}: {named}"
    else:
        # Each parameter has a route, but no route takes them all.
        unsupported = sorted(prefs.capability_parameters)
        named = ", ".join(unsupported)
        text = f"No route for the requested model supports these parameters together: {named}"
    return api_error(
        400,
        text,
        ErrorType.MODEL_NOT_SUPPORTED,
        extra={"param": unsupported[0], "unsupported_parameters": unsupported},
    )


def _endpoint_supports_requested_parameters(
    endpoint: ModelEndpoint,
    requested: frozenset[str],
) -> bool:
    supported = frozenset(endpoint.supported_parameters)
    for parameter in requested:
        alternatives = _PARAMETER_CAPABILITY_ALIASES.get(parameter, frozenset({parameter}))
        if supported.isdisjoint(alternatives):
            return False
    return True


def _endpoint_matches_parameter_and_price_filters(
    endpoint: ModelEndpoint,
    prefs: RoutePreferences,
) -> bool:
    if not endpoint_supports_input_modalities(endpoint, prefs.input_modalities):
        return False
    if prefs.require_parameters and not _endpoint_supports_requested_parameters(
        endpoint, prefs.requested_parameters
    ):
        return False
    if (
        prefs.max_prompt_price_microdollars_per_million_tokens is not None
        and endpoint.prompt_price_microdollars_per_million_tokens
        > prefs.max_prompt_price_microdollars_per_million_tokens
    ):
        return False
    return not (
        prefs.max_completion_price_microdollars_per_million_tokens is not None
        and endpoint.completion_price_microdollars_per_million_tokens
        > prefs.max_completion_price_microdollars_per_million_tokens
    )


def _sort_endpoint_candidates(
    candidates: list[tuple[Model, ModelEndpoint]],
    prefs: RoutePreferences,
) -> list[tuple[Model, ModelEndpoint]]:
    with_index = list(enumerate(candidates))
    provider_order = {provider: index for index, provider in enumerate(prefs.order)}
    candidate_model_ids = {model.id for model, _endpoint in candidates}
    single_model_id = next(iter(candidate_model_ids)) if len(candidate_model_ids) == 1 else None

    model_order: dict[str, int] = {}
    # A BYOK twin must not jump ahead of its last-resort prepaid host. Only
    # pair candidates for the same model that survived the caller's filters.
    last_resort_pairs: set[tuple[str, str]] = set()
    for model, endpoint in candidates:
        model_order.setdefault(model.id, len(model_order))
        if (endpoint.usage_type == "Credits"
                and _PREPAID_PROVIDER_MIN_RANK.get(endpoint.provider) == _LAST_RESORT_RANK):
            last_resort_pairs.add((model.id, endpoint.provider))

    # Only compare a lab's own route with independent hosts of the same model.
    # Open-weight models served solely by third parties keep their existing order.
    direct_lab_models = {
        model.id for model, endpoint in candidates
        if endpoint.provider in {"anthropic", "openai"}
        and model.id.startswith(endpoint.provider + "/")
    }

    model_evidence = {
        model_id: workload_ranks(
            model_id, prefs.estimated_input_tokens, prefs.estimated_output_tokens,
        ) for model_id in {model.id for model, _endpoint in candidates if model.supports_chat}
    }

    def key(item: tuple[int, tuple[Model, ModelEndpoint]]) -> tuple[int, ...]:
        original_index, (model, endpoint) = item
        order_rank = provider_order.get(endpoint.provider, len(provider_order))
        # Provider preference ranks endpoints within each requested model. It
        # must not reorder the caller's model fallback chain. The only explicit
        # opt-out is OpenRouter's global sort partition.
        model_rank = model_order[model.id] if prefs.sort_partition == "model" else 0
        health = privacy = independent_host = uncertain = 0
        if prefs.sort == "price":
            sort_rank = (
                endpoint.prompt_price_microdollars_per_million_tokens
                + endpoint.completion_price_microdollars_per_million_tokens
            )
        elif prefs.sort in {"latency", "throughput"}:
            if model.supports_chat:
                health = int(measured_provider_rank(endpoint.provider, prefs.sort) >= 1_000)
            sort_rank = (
                model_evidence[model.id].get(prefs.sort, {}).get(endpoint.provider, 1_000)
                if model.supports_chat else measured_provider_rank(endpoint.provider, prefs.sort)
            )
        else:
            # Default: reliability-informed preference (Phase 4), catalog order
            # preserved within a tier via the original_index tiebreaker below.
            # A provider preference for one model must not promote that model
            # ahead of a caller's primary model or a meta-router's model order.
            model_preference = (
                _MODEL_PROVIDER_PREFERENCE.get(model.id, {}) if model.id == single_model_id else {}
            )
            default_rank = measured_provider_rank(endpoint.provider, None)
            if endpoint.usage_type == "Credits" or (model.id, endpoint.provider) in last_resort_pairs:
                default_rank = max(
                    default_rank, _PREPAID_PROVIDER_MIN_RANK.get(endpoint.provider, default_rank)
                )
            sort_rank = model_preference.get(endpoint.provider, default_rank)
            if model.supports_chat:
                # Availability and explicit host exceptions remain independent
                # of speed. A fast result on another model is never a speed prior.
                health = sort_rank if sort_rank < 0 or sort_rank >= 1_000 else 0
                bands = model_evidence[model.id].get("default", {})
                sort_rank = bands.get(endpoint.provider, 0)
                privacy = int(not endpoint_meets_privacy_requirement(
                    endpoint, PRIVACY_TIER_ZERO_RETENTION,
                ))
                if model.id in direct_lab_models:
                    independent_host = int(not (
                        endpoint.provider in {"amazon-bedrock", "google-vertex"}
                        and privacy == 0
                    ))
                uncertain = int(endpoint.provider not in bands)
        return (model_rank, order_rank, health, sort_rank, privacy,
                independent_host, uncertain, original_index)

    return [candidate for _, candidate in sorted(with_index, key=key)]


def _provider_slug(value: str) -> str:
    slug = value.strip().lower().replace("_", "-").replace(" ", "-")
    return _PROVIDER_ALIASES.get(slug, slug)


def _provider_filter_list(field: str, value: Any) -> list[str]:
    out: list[str] = []
    for item in _string_list(field, value):
        raw_slug = item.strip().lower().replace("_", "-").replace(" ", "-")
        slugs = _PROVIDER_GROUP_ALIASES.get(raw_slug, (_provider_slug(item),))
        if any(slug in _ROUTER_PROVIDER_SLUGS for slug in slugs):
            raise api_error(
                400,
                (
                    f"Routing filters cannot contain router name '{item}'. "
                    "Use model='trustedrouter/zdr' or another TrustedRouter alias, "
                    "and omit the router from provider filters."
                ),
                ErrorType.BAD_REQUEST,
            )
        for slug in slugs:
            if slug not in PROVIDERS:
                raise api_error(
                    400,
                    f"Unknown provider in provider.{field}: {item}",
                    ErrorType.BAD_REQUEST,
                )
            if slug not in out:
                out.append(slug)
    return out


def _provider_jurisdiction(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise api_error(
            400,
            "provider.jurisdiction must be 'us'",
            ErrorType.BAD_REQUEST,
        )
    normalized = value.strip().lower().replace("-", "_").replace(" ", "_")
    if not normalized:
        return None
    if normalized in {"us", "usa", "united_states", "united_states_of_america"}:
        return PROVIDER_JURISDICTION_US
    raise api_error(
        400,
        "provider.jurisdiction currently supports only 'us'",
        ErrorType.BAD_REQUEST,
    )


def _provider_matches_jurisdiction(provider: Any, jurisdiction: str | None) -> bool:
    if jurisdiction is None:
        return True
    if jurisdiction == PROVIDER_JURISDICTION_US:
        return provider.provider_headquarters_country == PROVIDER_JURISDICTION_US
    return False


def _string_list(field: str, value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        values = [item.strip() for item in value.split(",") if item.strip()]
    elif isinstance(value, list):
        values = value
    else:
        raise api_error(
            400,
            f"provider.{field} must be an array of strings or a comma-separated string",
            ErrorType.BAD_REQUEST,
        )
    out: list[str] = []
    for item in values:
        if not isinstance(item, str) or not item.strip():
            raise api_error(
                400,
                f"provider.{field} must contain only provider names",
                ErrorType.BAD_REQUEST,
            )
        out.append(item)
    return out


def _sort_preferences(value: Any) -> tuple[str | None, str]:
    if value is None:
        return None, "model"
    partition = "model"
    if isinstance(value, str):
        candidate = value.strip().lower()
    elif isinstance(value, dict):
        raw = value.get("sort") or value.get("strategy") or value.get("by")
        candidate = str(raw or "").strip().lower()
        raw_partition = value.get("partition")
        if raw_partition is not None:
            partition = str(raw_partition).strip().lower()
            if partition not in {"model", "none"}:
                raise api_error(
                    400,
                    "provider.sort.partition must be 'model' or 'none'",
                    ErrorType.BAD_REQUEST,
                )
    else:
        raise api_error(400, "provider.sort must be a string or object", ErrorType.BAD_REQUEST)
    if candidate in {"price", "latency", "throughput"}:
        return candidate, partition
    if candidate:
        raise api_error(400, "provider.sort is unsupported", ErrorType.BAD_REQUEST)
    return None, partition


def _usage_type(value: Any) -> str | None:
    if value is None:
        return None
    candidate = str(value).strip().lower()
    if candidate in {"byok", "bring-your-own-key"}:
        return "BYOK"
    if candidate in {"credits", "credit", "prepaid"}:
        return "Credits"
    raise api_error(400, "provider.usage must be 'credits' or 'byok'", ErrorType.BAD_REQUEST)
