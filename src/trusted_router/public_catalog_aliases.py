"""Public-page aliases shared by redirects and links in historical reports."""

from collections.abc import Mapping

from trusted_router.catalog_aliases import canonical_listing_id
from trusted_router.model_aliases import canonical_router_model_id

LEGACY_MODEL_ID_ALIASES: dict[str, str] = {
    "anthropic/claude-opus-4.5-20251101": "anthropic/claude-opus-4.5",
    "anthropic/claude-sonnet-4-5-20250929": "anthropic/claude-sonnet-4.5-20250929",
    "black-forest-labs/flux.1-schnell": "fal/flux-1-schnell",
    "lightning-ai/deepseek-v4-pro": "deepseek/deepseek-v4-pro",
    "lightning-ai/deepseek-v4.1-flash": "deepseek/deepseek-v4.1-flash",
    "lightning-ai/glm-5.3": "z-ai/glm-5.3",
    "lightning-ai/glm-5.3-flash": "z-ai/glm-5.3-flash",
    "lightning-ai/gpt-oss-120b": "openai/gpt-oss-120b",
    "lightning-ai/gpt-oss-20b": "openai/gpt-oss-20b",
    "lightning-ai/mimo-v2.6-pro": "xiaomi/mimo-v2.6-pro",
    "lightning-ai/nemotron-3-ultra-550b-a55b": "nvidia/nemotron-3-ultra-550b-a55b",
    "minimax/minimax-m27": "minimax/minimax-m2.7",
    "nvidia/nemotron-3-super-120b": "nvidia/nemotron-3-super-120b-a12b",
    "nvidia/nemotron-3-ultra-550b": "nvidia/nemotron-3-ultra-550b-a55b",
    "nvidia/nvidia-nemotron-3-nano-30b-a3b": "nvidia/nemotron-3-nano-30b-a3b",
    "openai/gpt-5.2-2025-12-11": "openai/gpt-5.2",
    "openai/gpt-5.4-2026-03-05": "openai/gpt-5.4",
    "openai/gpt-5.4-mini-2026-03-17": "openai/gpt-5.4-mini",
    "openai/gpt-5.4-nano-2026-03-17": "openai/gpt-5.4-nano",
    "openai/gpt-5.5-2026-04-23": "openai/gpt-5.5",
    "anthropic/claude-haiku-4-5-20251001": "anthropic/claude-haiku-4.5",
    "anthropic/claude-opus-4-5-20251101": "anthropic/claude-opus-4.5",
    "anthropic/claude-opus-4-6": "anthropic/claude-opus-4.6",
    "cerebras/gemma-4-31b": "google/gemma-4-31b-it",
    "cerebras/zai-glm-4.7": "z-ai/glm-4.7",
    "moonshotai/kimi-k2-7-code": "moonshotai/kimi-k2.7-code",
    "nvidia/nemotron-3-super": "nvidia/nemotron-3-super-120b-a12b",
    "thinkingmachines/inkling-1m": "thinkingmachines/inkling",
    "xiaomimimo/mimo-v2.5": "xiaomi/mimo-v2.5",
    "xiaomimimo/mimo-v2.5-pro": "xiaomi/mimo-v2.5-pro",
    "moonshotai/kimi-k2-5": "moonshotai/kimi-k2.5",
    "meta-llama/llama-4-scout": "meta-llama/llama-4-scout-17b-16e-instruct",
    "mistralai/mistral-small-3.2-24b-instruct": "mistralai/mistral-small-3.2-24b-instruct-2506",
    "lightning-ai/nemotron-3-nano-omni-30b-a3b-reasoning": (
        "nvidia/nemotron-3-nano-omni-reasoning-30b-a3b"
    ),
    "minimaxai/minimax-m2.5": "minimax/minimax-m2.5",
    "nvidia/nemotron-120b-a12b": "nvidia/nemotron-3-120b-a12b",
    "nvidia/nvidia-nemotron-3-ultra-550b-a55b": "nvidia/nemotron-3-ultra-550b-a55b",
    "xiaomi/mimo-v2-flash": "xiaomimimo/mimo-v2-flash",
    # The current Featherless listings use these exact upstream checkpoint IDs.
    "thedrummer/unslopnemo-12b-v4.1": "thedrummer/unslopnemo-12b",
    "zai-org/glm-4.7-flash": "z-ai/glm-4.7-flash",
    "zai-org/glm-4.5": "z-ai/glm-4.5",
}
LEGACY_PROVIDER_PAGE_ALIASES = {
    "coreweave": "wandb",
    "gemini": "google-ai-studio",
    "system1models": "decisionmodelsio",
    "system1models-eu": "decisionmodelsio-eu",
}


def provider_page_slug(slug: str) -> str:
    """Public URL only. Provider filters, receipts and billing still use wandb."""
    if slug == "decisionmodelsio":
        return "decisionmodelsio-eu"
    return "coreweave" if slug == "wandb" else slug


def canonical_public_provider_slug(provider_slug: str, providers: Mapping[str, object]) -> str:
    if provider_slug in providers:
        return provider_slug
    target = LEGACY_PROVIDER_PAGE_ALIASES.get(provider_slug.casefold())
    return target if target is not None and target in providers else provider_slug


def canonical_public_model_id(model_id: str, models: Mapping[str, object]) -> str:
    """Resolve known aliases and unambiguous casing to existing catalog IDs."""
    model_id = canonical_router_model_id(model_id)
    model_id = canonical_listing_id(model_id, models)
    # Exact native IDs remain authoritative, including mixed-case provider IDs.
    if model_id in models:
        return model_id
    alias = LEGACY_MODEL_ID_ALIASES.get(model_id.casefold())
    if alias is not None and alias in models:
        return alias
    matches = [candidate for candidate in models if candidate.casefold() == model_id.casefold()]
    return matches[0] if len(matches) == 1 else model_id
