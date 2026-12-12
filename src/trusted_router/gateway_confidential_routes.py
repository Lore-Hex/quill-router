"""Control-plane admission ceiling, not a grant of Confidential status.

Mirror of quill-cloud-proxy@5818b3cd enclave-go/internal/trustedrouter/
confidential_routes.go. Expand only after the reviewed gateway route is serving;
discovery and provider-wide privacy flags cannot authorize a new identity.
The enclave still checks the entire authorization and each actual dispatch.
"""

from __future__ import annotations

from collections.abc import Collection

from trusted_router.catalog_data import (
    PRIVACY_TIER_CONFIDENTIAL,
    PRIVACY_TIER_TRUSTED,
    ModelEndpoint,
)

# (provider, canonical model, exact upstream model) -> also permits BYOK.
_GATEWAY_ROUTES: dict[tuple[str, str, str], bool] = {
    ("chutes", "deepseek/deepseek-v3.2", "deepseek-ai/DeepSeek-V3.2-TEE"): True,
    ("chutes", "deepseek/deepseek-v4-flash-0731", "deepseek-ai/DeepSeek-V4-Flash-0731-TEE"): True,
    ("chutes", "google/gemma-4-31b-turbo", "google/gemma-4-31B-turbo-TEE"): True,
    ("chutes", "moonshotai/kimi-k2.6", "moonshotai/Kimi-K2.6-TEE"): True,
    ("chutes", "moonshotai/kimi-k3", "moonshotai/Kimi-K3-TEE"): True,
    ("chutes", "qwen/qwen3.6-27b", "Qwen/Qwen3.6-27B-TEE"): True,
    ("chutes", "qwen/qwen3.8-27b", "Qwen/Qwen3.8-27B-TEE"): True,
    ("chutes", "z-ai/glm-5.1", "zai-org/GLM-5.1-TEE"): True,
    ("chutes", "z-ai/glm-5.2", "zai-org/GLM-5.2-TEE"): True,
    ("maple", "amazon/ergo", "ergo"): False,
    ("maple", "benthecarman/inkling-2-small-uncensored", "inkling-2-small-uncensored"): False,
    ("maple", "dealignai/deepseek-v4.1-flash-1017-uncensored", "deepseek-v4-1-flash-1017-uncensored"): False,
    ("phala", "ath-maas/ovisocr3", "ath-maas/ovisocr3"): False,
    ("phala", "deepseek/deepseek-v4.1-flash-1017", "deepseek/deepseek-v4.1-flash-1017"): False,
    ("phala", "google/gemma-4-31b-it", "google/gemma-4-31b-it"): False,
    ("phala", "moonshotai/kimi-k3.1-pro", "moonshotai/kimi-k3.1-pro"): False,
    ("phala", "paddlepaddle/paddleocr-vl-1.6", "paddlepaddle/paddleocr-vl-1.6"): False,
    ("phala", "phala/deepseek-v4.1-flash-1017-uncensored", "phala/deepseek-v4.1-flash-1017-uncensored"): False,
    ("phala", "phala/gemma-4-26b-a4b-uncensored", "phala/gemma-4-26b-a4b-uncensored"): False,
    ("phala", "phala/qwen3.8-27b-uncensored", "phala/qwen3.8-27b-uncensored"): False,
    ("phala", "phala/qwen4-35b-a3b-uncensored", "phala/qwen4-35b-a3b-uncensored"): False,
    ("phala", "qwen/qwen-2.5-7b-instruct", "qwen/qwen-2.5-7b-instruct"): False,
    ("phala", "qwen/qwen3.8-27b", "qwen/qwen3.8-27b"): False,
    ("phala", "qwen/qwen4-35b-a3b", "qwen/qwen4-35b-a3b"): False,
    ("phala", "xiaomi/xiaomi-ocr-0", "xiaomi/xiaomi-ocr-0"): False,
    ("phala", "z-ai/glm-5.3", "z-ai/glm-5.3"): False,
    ("phala", "z-ai/glm-5.3-uncensored", "phala/glm-5.3-uncensored"): False,
    ("phala", "z-ai/glm-ocr", "z-ai/glm-ocr"): False,
    ("privatemode", "deepseek/deepseek-ocr-2", "deepseek-ocr-2"): False,
    ("privatemode", "mistralai/voxtral-mini-3b-2507", "voxtral-mini-3b"): False,
    ("privatemode", "openai/gpt-oss-120b", "gpt-oss-120b"): False,
    ("privatemode", "openai/whisper-large-v3", "whisper-large-v3"): False,
    ("privatemode", "qwen/qwen3-embedding-4b", "qwen3-embedding-4b"): False,
    ("privatemode", "z-ai/glm-5.3", "glm-5.3"): False,
    ("privatemode", "z-ai/glm-5.3-flash", "glm-5.3-flash"): False,
    ("tinfoil", "deepseek/deepseek-v4.1-flash", "deepseek-v4-1-flash"): True,
    ("tinfoil", "deepseek/deepseek-v4.1-flash-1017", "deepseek-v4-1-flash"): True,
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


def gateway_supports_floor(endpoint: ModelEndpoint, requirements: Collection[int]) -> bool:
    if PRIVACY_TIER_TRUSTED in requirements and endpoint.provider not in {"tinfoil", "privatemode"}:
        return False
    if PRIVACY_TIER_CONFIDENTIAL not in requirements and PRIVACY_TIER_TRUSTED not in requirements:
        return True
    byok = _GATEWAY_ROUTES.get((endpoint.provider, endpoint.model_id, endpoint.upstream_id or endpoint.model_id))
    return byok is not None and (endpoint.usage_type == "Credits" or (endpoint.usage_type == "BYOK" and byok))
