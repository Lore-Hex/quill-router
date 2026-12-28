"""The catalog routes the configured-route probes watch.

Kept apart from trusted_router.synthetic, whose probes load the stores and the
control plane's settings: the hourly price refresh reads this list
(scripts/pricing/unserved_route_holds.py), and every module it imports is a
refresh input, which makes a merge to that module discard an unpublished price
snapshot (scripts/pricing/refresh_inputs.py). Import catalog modules only.
"""

from __future__ import annotations

from trusted_router.provider_contracts import TASK_INPUT_PROVIDER_MODELS

# QUILL-ROUTER-PC: Crusoe streams one decision token over the chat API.
# It can answer an uptime probe, but cannot generate sustained text.
SINGLE_TOKEN_ROUTES = frozenset({("crusoe", "nvidia/nemotron-3.5-decision")})

# Monitor our primary Featherless offering, not every community checkpoint.
# Old catalog names remain callable even when outside this rotation.
FEATHERLESS_MONITORED = frozenset({
    "deepseek/deepseek-v4.1-flash", "deepseek/deepseek-v4-flash-0731",
    "moonshotai/kimi-k3", "qwen/qwen3.8-flash-next",
    "z-ai/glm-5.2", "z-ai/glm-5.3", "z-ai/glm-5.3-flash",
    "minimax/minimax-m3.1-flash", "google/gemma-4-e4b-it",
    "nousresearch/hermes-4-70b",
})


def rotation_candidates(
    *, include_task_input: bool = True, extra_featherless_models: frozenset[str] = frozenset(),
) -> dict[str, list[str]]:
    """Map each provider to the model IDs it serves via a prepaid (Credits)
    endpoint. Iterates ENDPOINTS rather than Model.prepaid_available (a catalog
    dedup marker) so supplemental provider-native models are covered too."""
    from trusted_router.catalog import MODEL_ENDPOINTS, MODELS, PROVIDERS
    from trusted_router.provider_lifecycle import provider_model_retired

    pool: dict[str, list[str]] = {}
    for endpoint in MODEL_ENDPOINTS.values():
        if endpoint.provider in {"openrouter", "trustedrouter"}:
            # Router names are not callable provider.only targets.
            continue
        if not endpoint.catalog_is_current():
            continue
        if endpoint.usage_type != "Credits":
            continue
        if (endpoint.provider == "featherless" and endpoint.model_id not in FEATHERLESS_MONITORED
                and endpoint.model_id not in extra_featherless_models):
            continue
        if (endpoint.provider, endpoint.model_id) == ("scaledown", "scaledown/toolcall"):
            # This probe streams text. Toolcall needs functions and cannot stream.
            continue
        route = (endpoint.provider, endpoint.model_id)
        if not include_task_input and (
            route in TASK_INPUT_PROVIDER_MODELS or route in SINGLE_TOKEN_ROUTES
        ):
            continue
        if provider_model_retired(
            endpoint.provider,
            endpoint.model_id,
            endpoint.upstream_id,
        ):
            continue
        model = MODELS.get(endpoint.model_id)
        provider = PROVIDERS.get(endpoint.provider)
        if model is None or provider is None:
            continue
        if model.internal_only or provider.internal_only:
            continue
        if not model.supports_chat or not provider.supports_chat:
            continue
        if "image" in model.output_modalities:
            # These probes ask for a word. An image model refuses that, or bills
            # a picture; the six-hourly image check covers it.
            continue
        models = pool.setdefault(endpoint.provider, [])
        if endpoint.model_id not in models:
            models.append(endpoint.model_id)
    return pool


def probed_routes() -> frozenset[tuple[str, str]]:
    """Every (provider, model) the configured-route probes watch: the chat
    routes a provider serves on our own key in this catalog. Unserved-route
    evidence can only name these, and the unserved-route hold counts a
    provider's routes from the same list (unserved_route_hold_plan)."""
    return frozenset(
        (provider, model)
        for provider, models in rotation_candidates().items()
        for model in models
    )
