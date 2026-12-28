"""The September presets are new graphs, never rewrites of published versions."""

import pytest

from tests.provider_holds import assert_still_served, committed_rows
from trusted_router.catalog import (
    MODELS,
    endpoints_for_model,
    meta_candidate_models,
    model_to_openrouter_shape,
)


@pytest.mark.parametrize(
    "alias,version,primitive,components",
    [
        ("prometheus", "4.0", "synth", [
            "xiaomi/mimo-v2.6-pro", "z-ai/glm-5.3", "moonshotai/kimi-k3.1-pro",
            "deepseek/deepseek-v4.1-flash", "minimax/minimax-m3", "qwen/qwen3.8-2.4t-a95b",
        ]),
        ("zeus", "3.0", "synth", [
            "openai/gpt-6-astra", "anthropic/claude-fable-5.1", "google/gemini-3.8-flash",
            "xiaomi/mimo-v2.6-pro", "z-ai/glm-5.3", "moonshotai/kimi-k3",
            "deepseek/deepseek-v4.1-flash",
        ]),
        ("plato", "4.0", "advisor", [
            "xiaomi/mimo-v2.6-pro", "deepseek/deepseek-v4.1-flash", "z-ai/glm-5.3",
            "trustedrouter/prometheus-4.0",
        ]),
        ("socrates", "3.0", "advisor", [
            "xiaomi/mimo-v2.6-pro-ultraspeed", "xiaomi/mimo-v2.6-pro",
            "deepseek/deepseek-v4.1-flash", "z-ai/glm-5.3", "trustedrouter/zeus-3.0",
        ]),
    ],
)
def test_new_combos_are_cataloged(alias: str, version: str, primitive: str, components: list[str]) -> None:
    canonical = f"trustedrouter/{alias}-{version}"
    for model_id in (canonical, f"trustedrouter/{alias}"):
        shape = model_to_openrouter_shape(MODELS[model_id])
        assert shape["context_length"] == 1_000_000
        assert shape["trustedrouter"]["canonical_model_id"] == canonical
        assert shape["trustedrouter"]["orchestration_primitive"] == primitive
        assert shape["trustedrouter"]["stores_content"] is False
        assert shape["trustedrouter"]["byok_available"] is False
        # The graph is frozen; a component leaves it only while the catalog
        # does not carry that model.
        assert [model.id for model in meta_candidate_models(model_id)] == [
            component for component in components if component in MODELS
        ]


# The hosts the gateway allows for these two panel members
# (docs/combo-models-september-2026.md); it refuses the model anywhere else,
# whatever window the host has.
@pytest.mark.parametrize(
    "model_id,providers",
    [
        ("qwen/qwen3.8-2.4t-a95b", ("novita", "siliconflow", "together")),
        ("minimax/minimax-m3", ("minimax", "novita")),
    ],
)
@pytest.mark.provider_health
def test_retained_panel_members_have_a_million_token_route(model_id: str, providers: tuple[str, ...]) -> None:
    """Live provider state: which hosts serve each panel member today.
    provider-catalog-health.yml reports it hourly, and the price refresh does
    not wait on it. A host the refresh took down with its reason on record is a
    warning; with none left the member is out of the panel."""
    hosts = [provider for provider in providers if assert_still_served(f"{model_id}@{provider}/prepaid")]
    assert hosts, f"the gateway has no host left for {model_id}"
    windows = {ep.provider: ep.context_length or 0 for ep in endpoints_for_model(model_id) if ep.usage_type == "Credits"}
    for provider in hosts:
        assert windows[provider] >= 1_000_000, f"{model_id} at {provider} takes only {windows[provider]} tokens"
        # The catalog fills a window the host no longer states with the model's own.
        stated = [row.get("context_length") or 0 for row in committed_rows(provider, model_id)]
        assert stated and min(stated) >= 1_000_000, f"{provider} states {stated} tokens for {model_id}"
