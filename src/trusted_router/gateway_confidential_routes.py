"""Control-plane admission ceiling, not a grant of Confidential status.

Mirror of quill-cloud-proxy #1308 enclave-go/internal/trustedrouter/
confidential_routes.go and confidential_ai_multi.go. Expand only after the reviewed gateway route is serving;
discovery and provider-wide privacy flags cannot authorize a new identity.
The enclave still checks the entire authorization and each actual dispatch.
"""

from __future__ import annotations

from collections.abc import Collection

from trusted_router.catalog_data import (
    PRIVACY_TIER_CONFIDENTIAL,
    PRIVACY_TIER_TRUSTED,
    TRUSTED_PROVIDER_SLUGS,
    ModelEndpoint,
)
from trusted_router.provider_contracts import (
    CONFIDENTIAL_AI_MODEL,
    CONFIDENTIAL_AI_NATIVE,
    DEEPSEEK_FLASH_1214,
    MAPLE_INKLING_MODEL_ID,
    MAPLE_UNCENSORED_1214_MODEL_ID,
    PHALA_QWEN_EMBED,
    PHALA_QWEN_NATIVE,
)


def phala_managed_embedding(endpoint: ModelEndpoint) -> bool:
    """The gateway pins one ACI session for the exact managed embedding identity."""
    return (
        endpoint.provider == "phala"
        and endpoint.model_id == PHALA_QWEN_EMBED
        and endpoint.upstream_id == PHALA_QWEN_NATIVE
        and endpoint.id == f"{PHALA_QWEN_EMBED}@phala/prepaid"
        and endpoint.usage_type == "Credits"
        and endpoint.input_modalities == ("text",)
    )


def confidential_ai_managed_endpoint(endpoint: ModelEndpoint) -> bool:
    """The attested gateway adapter admits only this exact managed text identity."""
    return (
        endpoint.provider == "confidential-ai"
        and endpoint.model_id == CONFIDENTIAL_AI_MODEL
        and endpoint.upstream_id == CONFIDENTIAL_AI_NATIVE
        and endpoint.id == f"{CONFIDENTIAL_AI_MODEL}@confidential-ai/prepaid"
        and endpoint.usage_type == "Credits"
        and endpoint.input_modalities == ("text",)
    )


# (provider, canonical model, exact upstream model) -> also permits BYOK.
_GATEWAY_ROUTES: dict[tuple[str, str, str], bool] = {
    ("chutes", "deepseek/deepseek-v3.2", "deepseek-ai/DeepSeek-V3.2-TEE"): True,
    ("chutes", "deepseek/deepseek-v4-flash-0731", "deepseek-ai/DeepSeek-V4-Flash-0731-TEE"): True,
    ("chutes", "google/gemma-4-31b-turbo", "google/gemma-4-31B-turbo-TEE"): True,
    ("chutes", "moonshotai/kimi-k2.6", "moonshotai/Kimi-K2.6-TEE"): True,
    ("chutes", "moonshotai/kimi-k3", "moonshotai/Kimi-K3-TEE"): True,
    ("confidential-ai", CONFIDENTIAL_AI_MODEL, CONFIDENTIAL_AI_NATIVE): False,
    ("phala", PHALA_QWEN_EMBED, PHALA_QWEN_NATIVE): False,
    ("chutes", "qwen/qwen3.6-27b", "Qwen/Qwen3.6-27B-TEE"): True,
    ("chutes", "qwen/qwen3.8-27b", "Qwen/Qwen3.8-27B-TEE"): True,
    ("chutes", "z-ai/glm-5.1", "zai-org/GLM-5.1-TEE"): True,
    ("chutes", "z-ai/glm-5.2", "zai-org/GLM-5.2-TEE"): True,
    ("maple", "amazon/ergo", "ergo"): False,
    ("maple", "benthecarman/deepseek-v4.1-flash-1214-uncensored", "deepseek-v4-1-flash-1214-uncensored"): False,
    ("maple", "benthecarman/inkling-2-small-uncensored", "inkling-2-small-uncensored"): False,
    ("maple", "dealignai/deepseek-v4.1-flash-1017-uncensored", "deepseek-v4-1-flash-1017-uncensored"): False,
    ("maple", "deepseek/deepseek-v4.1-flash-1214", "deepseek-v4-1-flash-1214"): False,
    ("privatemode", "deepseek/deepseek-ocr-2", "deepseek-ocr-2"): False,
    ("privatemode", "mistralai/voxtral-mini-3b-2507", "voxtral-mini-3b"): False,
    ("privatemode", "openai/gpt-oss-120b", "gpt-oss-120b"): False,
    ("privatemode", "openai/whisper-large-v3", "whisper-large-v3"): False,
    ("privatemode", "qwen/qwen3-embedding-4b", "qwen3-embedding-4b"): False,
    ("privatemode", "z-ai/glm-5.3", "glm-5.3"): False,
    ("privatemode", "z-ai/glm-5.3-flash", "glm-5.3-flash"): False,
    ("tinfoil", "deepseek/deepseek-v4.1-flash", "deepseek-v4-1-flash"): True,
    ("tinfoil", "deepseek/deepseek-v4.1-flash-1017", "deepseek-v4-1-flash"): True,
    ("tinfoil", "deepseek/deepseek-v4.1-flash-1214", "deepseek-v4-1-flash-1214"): True,
    ("tinfoil", "google/gemma-4-31b-it", "gemma4-31b"): True,
    ("tinfoil", "meta-llama/llama-3.3-70b-instruct", "llama3-3-70b"): True,
    ("tinfoil", "mistralai/voxtral-4b-tts-2603", "voxtral-tts"): False,
    ("tinfoil", "mistralai/voxtral-small-24b", "voxtral-small-24b"): False,
    ("tinfoil", "moonshotai/kimi-k3.1-pro", "kimi-k3-1-pro"): True,
    ("tinfoil", "nomic-ai/nomic-embed-text", "nomic-embed-text"): True,
    ("tinfoil", "openai/gpt-oss-120b", "gpt-oss-120b"): True,
    ("tinfoil", "openai/gpt-oss-safeguard-120b", "gpt-oss-safeguard-120b"): True,
    ("tinfoil", "openai/whisper-large-v3-turbo", "whisper-large-v3-turbo"): False,
    ("tinfoil", "qwen/qwen3-embedding-0.6b-tinfoil", "qwen-embed-text"): True,
    ("tinfoil", "qwen/qwen3-tts", "qwen3-tts"): False,
    ("tinfoil", "thinkingmachines/inkling-2-small", "inkling-2-small"): False,
    ("tinfoil", "z-ai/glm-5.3", "glm-5-3"): True,
}


TRUSTED_MAPLE_MODELS = frozenset({DEEPSEEK_FLASH_1214, MAPLE_UNCENSORED_1214_MODEL_ID, MAPLE_INKLING_MODEL_ID})


def trusted_identity(endpoint: ModelEndpoint) -> bool:
    if endpoint.provider not in TRUSTED_PROVIDER_SLUGS:
        return False
    if endpoint.provider == "confidential-ai":
        return confidential_ai_managed_endpoint(endpoint)
    if endpoint.provider == "maple":
        return (
            endpoint.model_id in TRUSTED_MAPLE_MODELS
            and endpoint.upstream_id is not None
            and (endpoint.provider, endpoint.model_id, endpoint.upstream_id) in _GATEWAY_ROUTES
            and endpoint.id == f"{endpoint.model_id}@maple/prepaid"
            and endpoint.usage_type == "Credits"
            and endpoint.input_modalities == ("text",)
        )
    return endpoint.provider in {"tinfoil", "privatemode"}


def gateway_supports_floor(endpoint: ModelEndpoint, requirements: Collection[int]) -> bool:
    if PRIVACY_TIER_TRUSTED in requirements and not trusted_identity(endpoint):
        return False
    if PRIVACY_TIER_CONFIDENTIAL not in requirements and PRIVACY_TIER_TRUSTED not in requirements:
        return True
    if endpoint.provider == "confidential-ai" and not confidential_ai_managed_endpoint(endpoint):
        return False
    if endpoint.provider == "phala" and not phala_managed_embedding(endpoint):
        return False
    byok = _GATEWAY_ROUTES.get((endpoint.provider, endpoint.model_id, endpoint.upstream_id or endpoint.model_id))
    return byok is not None and (endpoint.usage_type == "Credits" or (endpoint.usage_type == "BYOK" and byok))
