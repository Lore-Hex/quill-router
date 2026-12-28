"""Candidate-model selection for TrustedRouter's meta-models and routing pools.

Given a meta-model target (auto / free / cheap / fast / monitor / eu / zdr /
e2e / socrates / synth / the meta router), these functions produce the ordered
list of concrete provider Models the attested gateway will try. This is the
money-path routing surface, split out of the catalog.py god-module (#38).

Depends on the catalog_registry (the built MODELS / MODEL_ENDPOINTS), the
catalog_data constants, and catalog_privacy.endpoint_privacy_tier — all leaves
with respect to catalog.py, so there is no import cycle."""

from __future__ import annotations

from trusted_router.catalog_data import (
    ADVISOR_CATALOG_MODEL_ORDERS,
    AUTHORS_NAMING_NO_MAKER,
    AUTO_MODEL_ID,
    CHEAP_MODEL_ID,
    DEEPSEEK_V4_1_FLASH_1017_MODEL_ID,
    DEEPSEEK_V4_1_FLASH_1214_MODEL_ID,
    DEEPSEEK_V4_PRO_0813_MODEL_ID,
    DEFAULT_AUTO_MODEL_ORDER,
    E2E_MODEL_ID,
    EU_FOCUSED_PROVIDER_ORDER,
    EU_MODEL_ID,
    FAST_MODEL_ID,
    FREE_MODEL_ID,
    FUSION_CODE_MODEL_ID,
    FUSION_MODEL_ID,
    GRADE_MEMBERS,
    IRIS_1_0_MODEL_ID,
    IRIS_2_0_MODEL_ID,
    IRIS_3_0_MODEL_ID,
    IRIS_CODE_1_0_MODEL_ID,
    IRIS_CODE_MODEL_ID,
    IRIS_MODEL_ID,
    LIBERTY_1_0_1M_MODEL_ID,
    LIBERTY_1_0_1M_MODEL_ORDER,
    LIBERTY_1_0_MODEL_ID,
    LIBERTY_1_0_MODEL_ORDER,
    LIBERTY_4_0_MODEL_ID,
    LIBERTY_4_0_MODEL_ORDER,
    LIBERTY_4_1_MODEL_ID,
    LIBERTY_4_1_MODEL_ORDER,
    MAPREDUCE_CATALOG_MODEL_ORDER,
    MAPREDUCE_MODEL_ID,
    META_MODEL_IDS,
    MONITOR_MODEL_ID,
    OPEN_PATCHER_S1_MODEL_ID,
    OPEN_PATCHER_S2_MODEL_ID,
    OPEN_PATCHER_S3_MODEL_ID,
    PRIVACY_TIER_CONFIDENTIAL,
    PRIVACY_TIER_STANDARD,
    PRIVACY_TIER_TRUSTED,
    PRIVACY_TIER_ZERO_RETENTION,
    PRIVATE_PROXY_MODEL_TARGETS,
    PROMETHEUS_1_0_1M_MODEL_ID,
    PROMETHEUS_1_0_MODEL_ID,
    PROMETHEUS_2_0_MODEL_ID,
    PROMETHEUS_3_0_MODEL_ID,
    PROMETHEUS_4_0_MODEL_ID,
    PROMETHEUS_CODE_1_0_MODEL_ID,
    PROMETHEUS_CODE_MODEL_ID,
    PROMETHEUS_MODEL_ID,
    PROVIDERS,
    ROUTING_MODEL_ALIAS_TARGETS,
    SELECTOR_CATALOG_MODEL_ORDER,
    SELECTOR_MODEL_ID,
    SOCRATES_CATALOG_MODEL_ORDER,
    SUBAGENT_MODEL_ID,
    SYNTH_CODE_BUDGET_1_MODEL_ORDER,
    SYNTH_CODE_BUDGET_MODEL_ORDER,
    SYNTH_CODE_FRONTIER_MODEL_ORDER,
    SYNTH_CODE_MODEL_ID,
    SYNTH_CODE_QUALITY_1_MODEL_ORDER,
    SYNTH_CODE_QUALITY_MODEL_ORDER,
    SYNTH_FRONTIER_1_MODEL_ORDER,
    SYNTH_FRONTIER_MINI_MODEL_ORDER,
    SYNTH_FRONTIER_MODEL_ORDER,
    SYNTH_IRIS_1_MODEL_ORDER,
    SYNTH_IRIS_2_MODEL_ORDER,
    SYNTH_IRIS_3_MODEL_ORDER,
    SYNTH_MODEL_ID,
    SYNTH_PROMETHEUS_1_MODEL_ORDER,
    SYNTH_PROMETHEUS_2_MODEL_ORDER,
    SYNTH_PROMETHEUS_3_MODEL_ORDER,
    SYNTH_PROMETHEUS_4_MODEL_ORDER,
    SYNTH_QUALITY_1M_MIN_MEMBER_CONTEXT,
    SYNTH_QUALITY_1M_MODEL_ORDER,
    SYNTH_ZEUS_3_MODEL_ORDER,
    TIER_MODEL_ORDERS,
    TRUSTED_MODEL_ID,
    TRUSTED_PROVIDER_ORDER,
    ZDR_MODEL_ID,
    ZEUS_1_0_MINI_MODEL_ID,
    ZEUS_1_0_MODEL_ID,
    ZEUS_2_0_MODEL_ID,
    ZEUS_3_0_MODEL_ID,
    ZEUS_CODE_1_0_MODEL_ID,
    ZEUS_CODE_MODEL_ID,
    ZEUS_MODEL_ID,
    Model,
    ModelEndpoint,
    offers_chat,
)
from trusted_router.catalog_energy import GREEN_MODEL_ID, renewable_provider_slugs
from trusted_router.catalog_privacy import (
    endpoint_meets_privacy_requirement,
)
from trusted_router.catalog_privacy import (
    endpoint_privacy_tier as _endpoint_privacy_tier,
)
from trusted_router.catalog_registry import MODEL_ENDPOINTS, MODELS
from trusted_router.gateway_confidential_routes import gateway_supports_floor
from trusted_router.provider_contracts import LOCAL_GATEWAY_MODELS, TASK_INPUT_PROVIDER_MODELS
from trusted_router.provider_lifecycle import provider_model_retired

# Compatibility re-export. Privacy remains the leaf implementation; older
# callers import this symbol from routing_candidates and rely on object identity.
endpoint_privacy_tier = _endpoint_privacy_tier


class InvalidAutoModelOrder(ValueError):
    """Raised when TR_AUTO_MODEL_ORDER includes a non-general-chat model."""


def validate_auto_model_order(order: str | None = None) -> None:
    raw_ids = [
        item.strip()
        for item in (order.split(",") if order else DEFAULT_AUTO_MODEL_ORDER)
        if item.strip()
    ]
    meta_ids = [model_id for model_id in raw_ids if model_id in META_MODEL_IDS]
    if meta_ids:
        joined = ", ".join(meta_ids)
        raise InvalidAutoModelOrder(
            "TR_AUTO_MODEL_ORDER cannot include TrustedRouter meta or orchestration "
            f"models: {joined}. Use regular provider/model IDs only."
        )
    task_ids = [
        model_id
        for model_id in raw_ids
        if any(model_id == task_id for _, task_id in TASK_INPUT_PROVIDER_MODELS)
    ]
    if task_ids:
        raise InvalidAutoModelOrder(
            "TR_AUTO_MODEL_ORDER cannot include task-specific models: " + ", ".join(task_ids)
        )


def auto_candidate_models(order: str | None = None) -> list[Model]:
    raw_ids = [
        item.strip()
        for item in (order.split(",") if order else DEFAULT_AUTO_MODEL_ORDER)
        if item.strip()
    ]
    validate_auto_model_order(order)
    candidates: list[Model] = []
    seen: set[str] = set()
    for model_id in raw_ids:
        if model_id in seen:
            continue
        model = MODELS.get(model_id)
        if model is not None and _is_regular_chat_model(model):
            candidates.append(model)
            seen.add(model_id)
    return candidates


def free_candidate_models(limit: int = 16) -> list[Model]:
    candidates = [
        model
        for model in MODELS.values()
        if _is_regular_chat_model(model) and model.id.endswith(":free")
    ]
    candidates.sort(key=_price_sort_key)
    return candidates[:limit]


# The dearest route of a pool sets the credit hold of every request
# (authorize_candidates.py), and new accounts start in `cheap` with a few cents.
# The higher prices some hosts ask for very long prompts do not count: at
# that length the prompt alone costs about as much as such an account holds.
CHEAP_MAX_COMPLETION_MICRODOLLARS_PER_MILLION = 2_000_000


def _graded_model_ids() -> set[str]:
    """Return every model ID graded by the daily Token Index."""
    return {member for grade in GRADE_MEMBERS.values() for member in grade}


def cheap_candidate_models(limit: int = 8) -> list[Model]:
    """Each lab's cheapest paid model that the day's Token Index grades,
    cheapest first.

    Price alone picks free previews that promise nothing about retention, tiny
    old models and models for one task. The index grades what people use, every
    day; the prices are those a request would pay now. A model with a dear
    route is left out.
    """
    from trusted_router.catalog import effective_endpoint  # it imports this module

    window = MODELS[CHEAP_MODEL_ID].context_length
    graded = _graded_model_ids()
    routes: dict[str, list[ModelEndpoint]] = {}
    for endpoint in MODEL_ENDPOINTS.values():
        if (
            endpoint.model_id in graded
            and endpoint.usage_type == "Credits"
            and endpoint.catalog_is_current()
            and not provider_model_retired(endpoint.provider, endpoint.model_id, endpoint.upstream_id)
        ):
            routes.setdefault(endpoint.model_id, []).append(effective_endpoint(endpoint))
    by_lab: dict[str, tuple[int, str]] = {}
    for model_id, offers in routes.items():
        model = MODELS.get(model_id)
        lab = model_id.split("/", 1)[0]
        if (
            model is None
            or model_id.endswith(":free")
            or not _is_regular_chat_model(model)
            # cerebras/gpt-oss-120b is OpenAI's: a host is not a lab.
            or lab in AUTHORS_NAMING_NO_MAKER
        ):
            continue
        dearest = max(offer.completion_price_microdollars_per_million_tokens for offer in offers)
        prices = [
            offer.prompt_price_microdollars_per_million_tokens
            + offer.completion_price_microdollars_per_million_tokens
            for offer in offers
            if offer.effective_context_length(model) >= window
        ]
        if dearest > CHEAP_MAX_COMPLETION_MICRODOLLARS_PER_MILLION or not any(prices):
            continue
        offer_price = min(price for price in prices if price)
        by_lab[lab] = min(by_lab.get(lab, (offer_price, model_id)), (offer_price, model_id))
    return [MODELS[model_id] for _price, model_id in sorted(by_lab.values())[: max(0, limit)]]


# Fastest first, by the median of our own requests for 200 tokens or more
# (14 days to 2026-12-26, tokens per second): 1221, 450 and 386. The first host
# of each keeps no prompts. A request too long for one goes to the next.
FAST_MODEL_ORDER = (
    "cerebras/qwen-3.8-27b",
    "cerebras/gpt-oss-120b",
    "deepseek/deepseek-v4.1-flash-1214-fast",
)


def fast_candidate_models(limit: int = 8) -> list[Model]:
    # Keep this as a small explicit pool so callers who choose
    # `trustedrouter/fast` do not accidentally get a cheap-but-slower model
    # just because it has a lower token price.
    return [
        model
        for model_id in FAST_MODEL_ORDER
        if (model := MODELS.get(model_id)) is not None and _is_regular_chat_model(model)
    ][: max(0, limit)]


def tier_candidate_models(model_id: str) -> list[Model]:
    return [
        model
        for member_id in TIER_MODEL_ORDERS[model_id]
        if (model := MODELS.get(member_id)) is not None and _is_regular_chat_model(model)
    ]


def monitor_candidate_models(limit: int = 12) -> list[Model]:
    # Order favors models that reliably emit a visible one-token PONG.
    # DeepSeek V4 Flash is cheaper, but in thinking-default mode it can spend
    # the entire tiny output budget on hidden reasoning and return an empty
    # visible message. That is a false status-page outage. Keep cheap reasoning
    # models in the tail; use visible-output models for the steady-state probe.
    #
    # Costs at 2026-06 prices ($/M tokens, in / out):
    #   deepseek/deepseek-v4-flash    0.154 / 0.308   ← lead (4 providers)
    #   deepseek/deepseek-v3.2        0.308 / 0.495   ← same-family backup
    #   deepseek/deepseek-v4-pro      0.478 / 0.957   ← +tinfoil +gmi
    #   mistralai/mistral-small-2603  0.165 / 0.660   ← cross-provider
    #   openai/gpt-4.1-mini           0.440 / 1.760
    #   z-ai/glm-4.5-air              0.220 / 1.210
    #   google/gemini-2.5-flash       0.330 / 2.750
    #   z-ai/glm-4.6                  0.660 / 2.420   ← reasoning, tail
    #   moonshotai/kimi-k2.6          0.880 / 3.850   ← reasoning, tail
    #   anthropic/claude-haiku-4.5    1.100 / 5.500   ← most expensive
    preferred_ids = [
        "openai/gpt-4.1-mini",
        "mistralai/mistral-small-2603",
        "google/gemini-2.5-flash",
        "anthropic/claude-haiku-4.5",
        "deepseek/deepseek-v4-flash",
        "deepseek/deepseek-v3.2",
        "deepseek/deepseek-v4-pro",
        "z-ai/glm-4.5-air",
        "z-ai/glm-4.6",
        "moonshotai/kimi-k2.6",
    ]
    candidates: list[Model] = []
    seen: set[str] = set()
    for model_id in preferred_ids:
        model = MODELS.get(model_id)
        if model is not None and _is_regular_chat_model(model) and not model.id.endswith(":free"):
            candidates.append(model)
            seen.add(model.id)
    for model in cheap_candidate_models(limit=limit * 2):
        if model.id not in seen:
            candidates.append(model)
            seen.add(model.id)
        if len(candidates) >= limit:
            break
    return candidates[:limit]


def _privacy_candidate_models(
    *,
    requirement: int,
    preferred_providers: tuple[str, ...] = (),
    preferred_models: tuple[str, ...] = (),
    allowed_providers: frozenset[str] | None = None,
    require_gateway_admission: bool = False,
    limit: int = 12,
) -> list[Model]:
    """Unique chat models with an endpoint meeting one privacy requirement.

    This builds the model-level rollover ladder. The routing layer forces the
    same exact requirement, so the gateway still picks only qualifying
    endpoints. Retention and confidential-compute guarantees are orthogonal;
    the integer values are API vocabulary, not an implication ladder.
    """
    if limit <= 0:
        return []
    graded = _graded_model_ids()
    provider_rank = {provider: index for index, provider in enumerate(preferred_providers)}
    eligible: list[tuple[int, int, int, int, str, Model]] = []
    per_provider: dict[str, list[tuple[int, int, Model]]] = {}
    for endpoint in MODEL_ENDPOINTS.values():
        if not endpoint.catalog_is_current():
            continue
        provider = PROVIDERS.get(endpoint.provider)
        model = MODELS.get(endpoint.model_id)
        if (
            provider is None
            or model is None
            or not _is_regular_chat_model(model)
            or model.id.endswith(":free")
            or not endpoint_meets_privacy_requirement(endpoint, requirement)
            or (require_gateway_admission and not gateway_supports_floor(endpoint, (requirement,)))
        ):
            continue
        if allowed_providers is not None and endpoint.provider not in allowed_providers:
            continue
        price = (
            endpoint.prompt_price_microdollars_per_million_tokens
            + endpoint.completion_price_microdollars_per_million_tokens
        )
        usage_rank = 0 if endpoint.usage_type == "Credits" else 1
        rank = provider_rank.get(endpoint.provider, len(provider_rank))
        # Outside preferred providers, take index-graded models before ungraded
        # ones so cheap small or old models do not fill the remaining slots.
        grade_rank = 0 if endpoint.provider in provider_rank or model.id in graded else 1
        eligible.append((rank, usage_rank, grade_rank, price, endpoint.provider, model))
        per_provider.setdefault(endpoint.provider, []).append((usage_rank, price, model))

    result: list[Model] = []
    seen: set[str] = set()
    eligible_models = {model.id: model for *_route, model in eligible}
    for model_id in preferred_models:
        if model_id in eligible_models and model_id not in seen:
            result.append(eligible_models[model_id])
            seen.add(model_id)
        if len(result) >= limit:
            return result
    for provider_slug in preferred_providers:
        options = sorted(
            per_provider.get(provider_slug, []),
            key=lambda item: (item[0], item[1], item[2].provider, item[2].id),
        )
        for _usage_rank, _price, model in options:
            if model.id not in seen:
                result.append(model)
                seen.add(model.id)
                break
        if len(result) >= limit:
            return result

    for _rank, _usage_rank, _grade_rank, _price, _provider, model in sorted(
        eligible,
        key=lambda item: (item[0], item[1], item[2], item[3], item[4], item[5].provider, item[5].id),
    ):
        if model.id in seen:
            continue
        result.append(model)
        seen.add(model.id)
        if len(result) >= limit:
            break
    return result


def eu_candidate_models(limit: int = 12) -> list[Model]:
    return _privacy_candidate_models(
        requirement=PRIVACY_TIER_STANDARD,
        preferred_providers=EU_FOCUSED_PROVIDER_ORDER,
        allowed_providers=frozenset(EU_FOCUSED_PROVIDER_ORDER),
        limit=limit,
    )


def green_candidate_models(limit: int = 12) -> list[Model]:
    return _privacy_candidate_models(
        requirement=PRIVACY_TIER_STANDARD,
        preferred_providers=("regolo",),
        allowed_providers=renewable_provider_slugs(),
        limit=limit,
    )


def zdr_candidate_models(limit: int = 12) -> list[Model]:
    return _privacy_candidate_models(
        requirement=PRIVACY_TIER_ZERO_RETENTION,
        preferred_models=(DEEPSEEK_V4_1_FLASH_1214_MODEL_ID,),
        preferred_providers=(
            "amazon-bedrock",
            "google-vertex",
            "anthropic",
            "openai",
            "google-ai-studio",
            "tinfoil",
            "phala",
            "nextbit-eu",
        ),
        limit=limit,
    )


def e2e_candidate_models(limit: int = 12, *, require_gateway_admission: bool = False) -> list[Model]:
    return _privacy_candidate_models(
        requirement=PRIVACY_TIER_CONFIDENTIAL,
        # AWS and Azure gateways reach 1017 only.
        preferred_models=(DEEPSEEK_V4_1_FLASH_1214_MODEL_ID, DEEPSEEK_V4_1_FLASH_1017_MODEL_ID),
        preferred_providers=("tinfoil", "phala"),
        require_gateway_admission=require_gateway_admission,
        limit=limit,
    )


def trusted_candidate_models(limit: int = 12, *, require_gateway_admission: bool = False) -> list[Model]:
    return _privacy_candidate_models(
        requirement=PRIVACY_TIER_TRUSTED,
        # AWS and Azure gateways reach 1017 only.
        preferred_models=(DEEPSEEK_V4_1_FLASH_1214_MODEL_ID, DEEPSEEK_V4_1_FLASH_1017_MODEL_ID),
        preferred_providers=TRUSTED_PROVIDER_ORDER,
        require_gateway_admission=require_gateway_admission,
        limit=limit,
    )


def _models_for_ids(model_ids: tuple[str, ...]) -> list[Model]:
    models: list[Model] = []
    seen: set[str] = set()
    for model_id in model_ids:
        if model_id in seen or model_id not in MODELS:
            continue
        seen.add(model_id)
        models.append(MODELS[model_id])
    return models


def prometheus_1m_candidate_models() -> list[Model]:
    """Prometheus 1.0 1M's members that serve its 1M window, in its order."""
    return [
        model
        for model in _models_for_ids(SYNTH_QUALITY_1M_MODEL_ORDER)
        if model.context_length >= SYNTH_QUALITY_1M_MIN_MEMBER_CONTEXT
    ]


def socrates_candidate_models() -> list[Model]:
    return _models_for_ids(SOCRATES_CATALOG_MODEL_ORDER)


def meta_candidate_models(model_id: str) -> list[Model]:
    model_id = ROUTING_MODEL_ALIAS_TARGETS.get(model_id, model_id)
    private_proxy_target = PRIVATE_PROXY_MODEL_TARGETS.get(model_id)
    if private_proxy_target is not None:
        return _models_for_ids((private_proxy_target,))
    if model_id == AUTO_MODEL_ID:
        return auto_candidate_models()
    if model_id == FREE_MODEL_ID:
        return free_candidate_models()
    if model_id == CHEAP_MODEL_ID:
        return cheap_candidate_models()
    if model_id == FAST_MODEL_ID:
        return fast_candidate_models()
    if model_id in TIER_MODEL_ORDERS:
        return tier_candidate_models(model_id)
    if model_id == EU_MODEL_ID:
        return eu_candidate_models()
    if model_id == GREEN_MODEL_ID:
        return green_candidate_models()
    if model_id == ZDR_MODEL_ID:
        return zdr_candidate_models()
    if model_id == E2E_MODEL_ID:
        return e2e_candidate_models(require_gateway_admission=True)
    if model_id == TRUSTED_MODEL_ID:
        return trusted_candidate_models(require_gateway_admission=True)
    if model_id == MONITOR_MODEL_ID:
        return monitor_candidate_models()
    advisor_order = ADVISOR_CATALOG_MODEL_ORDERS.get(model_id)
    if advisor_order is not None:
        return _models_for_ids(advisor_order)
    if model_id == PROMETHEUS_1_0_1M_MODEL_ID:
        return prometheus_1m_candidate_models()
    if model_id in (PROMETHEUS_MODEL_ID, PROMETHEUS_4_0_MODEL_ID):
        return _models_for_ids(SYNTH_PROMETHEUS_4_MODEL_ORDER)
    if model_id == PROMETHEUS_3_0_MODEL_ID:
        return _models_for_ids(SYNTH_PROMETHEUS_3_MODEL_ORDER)
    if model_id == PROMETHEUS_2_0_MODEL_ID:
        return _models_for_ids(SYNTH_PROMETHEUS_2_MODEL_ORDER)
    if model_id == PROMETHEUS_1_0_MODEL_ID:
        return _models_for_ids(SYNTH_PROMETHEUS_1_MODEL_ORDER)
    if model_id in (IRIS_MODEL_ID, IRIS_3_0_MODEL_ID):
        return _models_for_ids(SYNTH_IRIS_3_MODEL_ORDER)
    if model_id == IRIS_2_0_MODEL_ID:
        return _models_for_ids(SYNTH_IRIS_2_MODEL_ORDER)
    if model_id == IRIS_1_0_MODEL_ID:
        return _models_for_ids(SYNTH_IRIS_1_MODEL_ORDER)
    if model_id in (ZEUS_MODEL_ID, ZEUS_3_0_MODEL_ID):
        return _models_for_ids(SYNTH_ZEUS_3_MODEL_ORDER)
    if model_id == ZEUS_2_0_MODEL_ID:
        return _models_for_ids(SYNTH_FRONTIER_MODEL_ORDER)
    if model_id == ZEUS_1_0_MODEL_ID:
        return _models_for_ids(SYNTH_FRONTIER_1_MODEL_ORDER)
    if model_id == LIBERTY_1_0_MODEL_ID:
        return _models_for_ids(LIBERTY_1_0_MODEL_ORDER)
    if model_id == LIBERTY_1_0_1M_MODEL_ID:
        return _models_for_ids(LIBERTY_1_0_1M_MODEL_ORDER)
    if model_id == LIBERTY_4_0_MODEL_ID:
        return _models_for_ids(LIBERTY_4_0_MODEL_ORDER)
    if model_id == LIBERTY_4_1_MODEL_ID:
        return _models_for_ids(LIBERTY_4_1_MODEL_ORDER)
    if model_id == ZEUS_1_0_MINI_MODEL_ID:
        return _models_for_ids(SYNTH_FRONTIER_MINI_MODEL_ORDER)
    if model_id == OPEN_PATCHER_S1_MODEL_ID:
        return _models_for_ids(
            (
                "moonshotai/kimi-k2.7-code",
                "z-ai/glm-5.2",
            )
        )
    if model_id == OPEN_PATCHER_S2_MODEL_ID:
        return _models_for_ids(("moonshotai/kimi-k3", "z-ai/glm-5.2"))
    if model_id == OPEN_PATCHER_S3_MODEL_ID:
        return _models_for_ids(("z-ai/glm-5.2", DEEPSEEK_V4_PRO_0813_MODEL_ID))
    if model_id == PROMETHEUS_CODE_MODEL_ID:
        return _models_for_ids(SYNTH_CODE_QUALITY_MODEL_ORDER)
    if model_id == PROMETHEUS_CODE_1_0_MODEL_ID:
        return _models_for_ids(SYNTH_CODE_QUALITY_1_MODEL_ORDER)
    if model_id == IRIS_CODE_MODEL_ID:
        return _models_for_ids(SYNTH_CODE_BUDGET_MODEL_ORDER)
    if model_id == IRIS_CODE_1_0_MODEL_ID:
        return _models_for_ids(SYNTH_CODE_BUDGET_1_MODEL_ORDER)
    if model_id in (ZEUS_CODE_MODEL_ID, ZEUS_CODE_1_0_MODEL_ID):
        return _models_for_ids(SYNTH_CODE_FRONTIER_MODEL_ORDER)
    if model_id == SELECTOR_MODEL_ID:
        return _models_for_ids(SELECTOR_CATALOG_MODEL_ORDER)
    if model_id == MAPREDUCE_MODEL_ID:
        return _models_for_ids(MAPREDUCE_CATALOG_MODEL_ORDER)
    return []


def _meta_route_kind(model_id: str) -> str:
    model_id = ROUTING_MODEL_ALIAS_TARGETS.get(model_id, model_id)
    if model_id in PRIVATE_PROXY_MODEL_TARGETS:
        return "private_proxy"
    if model_id == FREE_MODEL_ID:
        return "free_pool"
    if model_id == CHEAP_MODEL_ID:
        return "cheap_pool"
    if model_id == FAST_MODEL_ID:
        return "fast_pool"
    if model_id in TIER_MODEL_ORDERS:
        return "tier_pool"
    if model_id == EU_MODEL_ID:
        return "eu_pool"
    if model_id == ZDR_MODEL_ID:
        return "zdr_pool"
    if model_id == E2E_MODEL_ID:
        return "e2e_pool"
    if model_id == TRUSTED_MODEL_ID:
        return "trusted_pool"
    if model_id == MONITOR_MODEL_ID:
        return "synthetic_monitor_pool"
    if model_id == SUBAGENT_MODEL_ID:
        return "subagent_orchestration"
    if model_id in ADVISOR_CATALOG_MODEL_ORDERS:
        return "advisor_orchestration"
    if model_id in (
        SYNTH_MODEL_ID,
        IRIS_MODEL_ID,
        IRIS_2_0_MODEL_ID,
        IRIS_3_0_MODEL_ID,
        PROMETHEUS_MODEL_ID,
        ZEUS_MODEL_ID,
        IRIS_1_0_MODEL_ID,
        PROMETHEUS_1_0_MODEL_ID,
        PROMETHEUS_1_0_1M_MODEL_ID,
        PROMETHEUS_2_0_MODEL_ID,
        PROMETHEUS_3_0_MODEL_ID,
        PROMETHEUS_4_0_MODEL_ID,
        LIBERTY_1_0_MODEL_ID,
        LIBERTY_1_0_1M_MODEL_ID,
        LIBERTY_4_0_MODEL_ID,
        LIBERTY_4_1_MODEL_ID,
        ZEUS_1_0_MODEL_ID,
        ZEUS_1_0_MINI_MODEL_ID,
        ZEUS_2_0_MODEL_ID,
        ZEUS_3_0_MODEL_ID,
        SYNTH_CODE_MODEL_ID,
        IRIS_CODE_MODEL_ID,
        PROMETHEUS_CODE_MODEL_ID,
        ZEUS_CODE_MODEL_ID,
        IRIS_CODE_1_0_MODEL_ID,
        PROMETHEUS_CODE_1_0_MODEL_ID,
        ZEUS_CODE_1_0_MODEL_ID,
        OPEN_PATCHER_S1_MODEL_ID,
        OPEN_PATCHER_S2_MODEL_ID,
        OPEN_PATCHER_S3_MODEL_ID,
        FUSION_MODEL_ID,
        FUSION_CODE_MODEL_ID,
    ):
        return "fusion_panel"
    if model_id == SELECTOR_MODEL_ID:
        return "selector_orchestration"
    if model_id == MAPREDUCE_MODEL_ID:
        return "mapreduce_orchestration"
    if model_id == AUTO_MODEL_ID:
        return "auto_pool"
    return "model"


def _is_regular_chat_model(model: Model) -> bool:
    return (
        model.id not in META_MODEL_IDS
        and model.id not in LOCAL_GATEWAY_MODELS
        and not model.internal_only
        and offers_chat(model)
        and (model.provider, model.id) not in TASK_INPUT_PROVIDER_MODELS
    )


def _price_sort_key(model: Model) -> tuple[int, str, str]:
    return (
        model.prompt_price_microdollars_per_million_tokens
        + model.completion_price_microdollars_per_million_tokens,
        model.provider,
        model.id,
    )
