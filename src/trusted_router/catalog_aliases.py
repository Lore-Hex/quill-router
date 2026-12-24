"""Reviewed model equivalences, independent of provider-native request IDs."""

import re
from collections.abc import Mapping
from dataclasses import replace

from trusted_router.catalog_data import Model, ModelEndpoint
from trusted_router.provider_contracts import DEEPSEEK_FLASH_1214

MODEL_LISTING_ALIASES = {
    "qwen/qwen-3-8-27b": "qwen/qwen3.8-27b",
    "lightning-ai/qwen3.8-27b": "qwen/qwen3.8-27b",
    "cerebras/qwen-3.8-27b": "qwen/qwen3.8-27b",
    # Nebius publishes its native Hugging Face spellings, which duplicated
    # models already listed under their catalog ids.
    "Qwen/Qwen3-235B-A22B-Instruct-2507": "qwen/qwen3-235b-a22b-instruct-2507",
    "Qwen/Qwen3-30B-A3B-Instruct-2507": "qwen/qwen3-30b-a3b-instruct-2507",
    "Qwen/Qwen3-Embedding-8B": "qwen/qwen3-embedding-8b",
    "Qwen/Qwen3.5-397B-A17B": "qwen/qwen3.5-397b-a17b",
    "moonshotai/Kimi-K2.6": "moonshotai/kimi-k2.6",
    "moonshotai/Kimi-K2.7-Code": "moonshotai/kimi-k2.7-code",
    "zai-org/GLM-5.1": "z-ai/glm-5.1",
    "zai-org/glm-5.1": "z-ai/glm-5.1",
    "zai-org/GLM-5.2": "z-ai/glm-5.2",
    # Keep BytePlus's dated endpoint valid for pinned clients and existing holds.
    "bytedance/glm-5-4-261123": "z-ai/glm-5.4",
    "MiniMaxAI/MiniMax-M3": "minimax/minimax-m3",
    "deepseek-ai/DeepSeek-V4-Pro": "deepseek/deepseek-v4-pro",
    # Venice uses dashes in the version. Keep that ID valid for existing callers.
    "deepseek/deepseek-v4-1-flash-1214": DEEPSEEK_FLASH_1214,
}


def model_search_aliases(model_id: str, name: str) -> str:
    """Discovery vocabulary for explicitly named variants, independent of serving provider."""
    identity = f"{model_id.rsplit('/', 1)[-1]} {name.rsplit('/', 1)[-1]}".casefold()
    if "abliterate" in identity or "uncensored" in identity:
        return "abliterated uncensored AI models"
    return ""


# The DeepSeek guide cites the publisher's ABLITERATED alias for these checkpoints.
_DOCUMENTED_ABLITERATED_IDS = {
    "dealignai/deepseek-v4.1-flash-1017-uncensored",
    "dealignai/deepseek-v4.1-flash-1017-uncensored-fp8",
}


# A name that is a provider's serving ID: "Qwen/Qwen3-8B", "@cf/zai-org/glm-4.7-flash",
# or the same behind a label ("Proxy: zai-org/GLM-4.7"). Any other space
# means prose, such as "DeepSeek V4.1 Flash Abliterated/Uncensored".
_SERVING_ID_NAME = re.compile(
    r"((?:[^/:]+: )?)(?:@cf/)?[a-z0-9][\w.-]*/(?!uncensored)([^\s/]+)", re.I | re.A,
)


def model_public_name(model: Model) -> str:
    """The catalog name without stray whitespace or a serving ID's org path.

    Display only: `Model.name` keeps the source's spelling, and the checkpoint
    keeps its own after the path is dropped.
    """
    name = model.name.strip()
    serving_id = _SERVING_ID_NAME.fullmatch(name)
    return f"{serving_id[1]}{serving_id[2]}" if serving_id else name


def model_display_name(model: Model) -> str:
    """Pair the two discovery terms on variants explicitly labeled as abliterated."""
    name = model_public_name(model)
    identity = f"{model.id.rsplit('/', 1)[-1]} {name.rsplit('/', 1)[-1]}".casefold()
    if "abliterate" not in identity and model.id not in _DOCUMENTED_ABLITERATED_IDS:
        return name
    if "abliterated/uncensored" in name.casefold():
        return name
    label = "Abliterated/Uncensored"
    updated, count = re.subn(r"\b(?:abliterated|uncensored)\b", label, name, count=1, flags=re.I)
    return updated if count else f"{name} ({label})"


def canonical_listing_id(model_id: str, models: Mapping[str, object]) -> str:
    target = MODEL_LISTING_ALIASES.get(model_id, model_id)
    return target if target in models else model_id


def is_listing_alias(model_id: str, models: Mapping[str, object]) -> bool:
    return canonical_listing_id(model_id, models) != model_id


def consolidate_model_routes(
    models: dict[str, Model], endpoints: dict[str, ModelEndpoint],
) -> None:
    """Add reviewed aliases' routes to the canonical model without changing aliases.

    Run after admission holds and lifecycle filtering. Old model/endpoint IDs
    remain valid for existing callers and outstanding billing authorizations.
    Canonical endpoints win collisions; never infer equivalence from spelling.
    """
    for alias, target in MODEL_LISTING_ALIASES.items():
        if alias not in models or target not in models:
            continue
        for endpoint in tuple(endpoints.values()):
            if endpoint.model_id != alias:
                continue
            suffix = "byok" if endpoint.is_byok else "prepaid"
            identity = f"{target}@{endpoint.provider}/{suffix}"
            endpoints.setdefault(identity, replace(endpoint, id=identity, model_id=target))
