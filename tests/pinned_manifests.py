"""Provider manifest rows pinned in tests, whatever the hosts list today.

The committed manifests are rebuilt hourly from provider feeds and move on: a
host delists a model and the refresh tombstones its row. A rule that needs a
host's route (a lifecycle cutover, a host's price schedule) runs on rows pinned
here instead: served in this process by serve_manifest_rows, or, for a catalog
built in a fresh process at a chosen instant, in a copy of today's manifests
from pinned_manifests.
"""

from __future__ import annotations

import json
import os
import shutil
from collections.abc import Iterable
from dataclasses import replace
from functools import lru_cache
from pathlib import Path
from typing import Any

import pytest

from tests.fixture_routes import bypass_catalog_caches
from tests.provider_holds import committed_row, row_taken_down_by_refresh
from trusted_router import catalog_ingest, catalog_registry
from trusted_router.catalog_data import Model, ModelEndpoint
from trusted_router.provider_manifest_policy import UNSERVED_ROUTE_HELD_AT_FIELD
from trusted_router.routes import catalog as catalog_routes


def _deepseek_row(model_id: str, display_name: str, **extra: Any) -> dict[str, Any]:
    upstream_id = model_id.removeprefix("deepseek/")
    return {
        "display_name": display_name,
        "title": upstream_id,
        "model_type": "chat",
        "input_modalities": ["text"],
        "output_modalities": ["text"],
        "endpoints": ["chat/completions"],
        "status": 1,
        "id": model_id,
        "upstream_id": upstream_id,
        "input_token_price_per_m": 150000,
        "output_token_price_per_m": 600000,
        "cached_input_token_price_per_m": 3000,
        "context_length": 1048576,
        "supported_features": ["function-calling", "json-mode", "reasoning-effort"],
        **extra,
    }


# DeepSeek's own V4 routes as its manifest lists them. Its time-of-day price
# schedule (provider_lifecycle) applies to DeepSeek's direct routes for these.
DEEPSEEK_V4_FLASH = _deepseek_row("deepseek/deepseek-v4-flash", "deepseek-v4-flash")
DEEPSEEK_V4_PRO = _deepseek_row("deepseek/deepseek-v4-pro", "DeepSeek-V4-Pro")
DEEPSEEK_FLASH = _deepseek_row(
    "deepseek/deepseek-flash", "DeepSeek V4.1 Flash (rolling)", input_modalities=["text", "image"],
)
DEEPSEEK_DIRECT_ROWS = (DEEPSEEK_V4_FLASH, DEEPSEEK_V4_PRO, DEEPSEEK_FLASH)

# xAI's Grok 4.7 row as its feed listed it on 2026-09-28.
GROK_47 = {
    "display_name": "grok-4.7",
    "title": "grok-4.7",
    "model_type": "chat",
    "input_modalities": ["text", "image"],
    "output_modalities": ["text"],
    "endpoints": ["chat/completions"],
    "status": 1,
    "context_length": 500000,
    "features": ["function-calling", "tool-choice", "reasoning-effort"],
    "id": "x-ai/grok-4.7",
    "upstream_id": "grok-4.7",
    "created": 1788307200,
    "routable": True,
    "input_token_price_per_m": 2000000,
    "output_token_price_per_m": 6000000,
    "cached_input_token_price_per_m": 500000,
    "price_tiers": [
        {
            "max_prompt_tokens": 199999,
            "input_token_price_per_m": 2000000,
            "output_token_price_per_m": 6000000,
            "cached_input_token_price_per_m": 500000,
        },
        {
            "max_prompt_tokens": None,
            "input_token_price_per_m": 4000000,
            "output_token_price_per_m": 12000000,
            "cached_input_token_price_per_m": 1000000,
        },
    ],
    "supported_parameters": ["temperature", "top_p", "seed", "response_format", "structured_outputs"],
}

# Featherless's Qwen 3.8 Flash Next row as its feed listed it on 2026-09-28.
FEATHERLESS_QWEN38_FLASH_NEXT = {
    "display_name": "Qwen/Qwen3.8-Flash-Next",
    "title": "Qwen/Qwen3.8-Flash-Next",
    "model_type": "chat",
    "input_modalities": ["text", "image"],
    "output_modalities": ["text"],
    "endpoints": ["chat/completions"],
    "status": 1,
    "id": "qwen/qwen3.8-flash-next",
    "upstream_id": "Qwen/Qwen3.8-Flash-Next",
    "context_length": 262144,
    "max_output_tokens": 32768,
    "routable": True,
    "input_token_price_per_m": 150000,
    "output_token_price_per_m": 500000,
    "cached_input_token_price_per_m": 30000,
}

# Featherless's DeepSeek V4.1 Flash row as its feed listed it on 2026-09-30.
FEATHERLESS_DEEPSEEK_V4_1_FLASH = {
    "display_name": "deepseek-ai/DeepSeek-V4.1-Flash",
    "title": "deepseek-ai/DeepSeek-V4.1-Flash",
    "model_type": "chat",
    "input_modalities": ["text", "image"],
    "output_modalities": ["text"],
    "endpoints": ["chat/completions"],
    "status": 1,
    "id": "deepseek/deepseek-v4.1-flash",
    "upstream_id": "deepseek-ai/DeepSeek-V4.1-Flash",
    "context_length": 262144,
    "max_output_tokens": 32768,
    "routable": True,
    "input_token_price_per_m": 300000,
    "output_token_price_per_m": 1200000,
    "cached_input_token_price_per_m": 30000,
}

# NEAR AI"s only routable row on 2026-09-29, GLM 5.3 Flash, as its feed listed it.
NEAR_AI_GLM_53_FLASH = {
    "display_name": "z-ai/glm-5.3-flash",
    "title": "z-ai/glm-5.3-flash",
    "model_type": "chat",
    "input_modalities": ["text", "image"],
    "output_modalities": ["text"],
    "endpoints": ["chat/completions"],
    "status": 1,
    "id": "z-ai/glm-5.3-flash",
    "upstream_id": "z-ai/glm-5.3-flash",
    "confidential_compute": True,
    "context_length": 1048576,
    "input_token_price_per_m": 150000,
    "output_token_price_per_m": 500000,
    "cached_input_token_price_per_m": 35000,
}

# Anthropic's Claude Opus 5 route as its manifest lists it.
ANTHROPIC_CLAUDE_OPUS_5 = {
    "display_name": "Claude Opus 5",
    "title": "claude-opus-5",
    "model_type": "chat",
    "input_modalities": ["text", "image"],
    "output_modalities": ["text"],
    "endpoints": ["chat/completions"],
    "status": 1,
    "id": "anthropic/claude-opus-5",
    "context_length": 1000000,
    "max_output_tokens": 128000,
    "features": ["function-calling", "structured-outputs", "reasoning"],
    "upstream_id": "claude-opus-5",
    "created_at": "2026-07-24T00:00:00Z",
    "input_token_price_per_m": 5000000,
    "output_token_price_per_m": 25000000,
    "cached_input_token_price_per_m": 500000,
}

# GMI's verified Kimi K3 and HY4 Preview routes as its manifest lists them.
GMI_KIMI_K3 = {
    "id": "moonshotai/kimi-k3",
    "upstream_id": "moonshotai/kimi-k3",
    "display_name": "moonshotai/Kimi: K3",
    "title": "moonshotai/kimi-k3",
    "context_length": 1048576,
    "max_output_tokens": 65535,
    "input_token_price_per_m": 3000000,
    "output_token_price_per_m": 15000000,
    "cached_input_token_price_per_m": 300000,
    "model_type": "chat",
    "features": ["reasoning", "function-calling", "structured-outputs", "serverless"],
    "input_modalities": ["text"],
    "output_modalities": ["text"],
    "endpoints": ["chat/completions"],
    "status": 1,
}
GMI_HY4_PREVIEW = {
    "display_name": "tencent/hy4-preview",
    "title": "tencent/hy4-preview",
    "model_type": "chat",
    "input_modalities": ["text"],
    "output_modalities": ["text"],
    "endpoints": ["chat/completions"],
    "status": 1,
    "id": "tencent/hy4-preview",
    "upstream_id": "tencent/hy4-preview",
    "context_length": 262144,
    "input_token_price_per_m": 834000,
    "output_token_price_per_m": 2501000,
    "cached_input_token_price_per_m": 42000,
}

# Phala's pass-through Kimi K3 route as its manifest lists it.
PHALA_KIMI_K3 = {
    "id": "moonshotai/kimi-k3",
    "upstream_id": "moonshotai/kimi-k3",
    "display_name": "MoonshotAI: Kimi K3",
    "title": "moonshotai/kimi-k3",
    "context_length": 1048576,
    "max_output_tokens": 1048576,
    "input_token_price_per_m": 3000000,
    "output_token_price_per_m": 15000000,
    "cached_input_token_price_per_m": 300000,
    "model_type": "chat",
    "features": ["reasoning", "function-calling", "structured-outputs", "serverless"],
    "input_modalities": ["text", "image", "video"],
    "output_modalities": ["text"],
    "endpoints": ["chat/completions"],
    "status": 1,
    "supported_features": ["json_mode", "logprobs", "reasoning", "structured_outputs", "tools"],
    "supported_sampling_parameters": [
        "frequency_penalty", "logit_bias", "max_tokens", "min_p", "presence_penalty",
        "repetition_penalty", "seed", "stop", "temperature", "top_k", "top_p",
    ],
    "provider_route_class": "standard_pass_through",
}

# Routes the provider-contract tests check, as their manifests list them.
FIREWORKS_GPT_OSS_120B = {
    "id": "openai/gpt-oss-120b",
    "upstream_id": "accounts/fireworks/models/gpt-oss-120b",
    "display_name": "OpenAI GPT OSS 120B on Fireworks",
    "title": "accounts/fireworks/models/gpt-oss-120b",
    "context_length": 131072,
    "max_output_tokens": 65536,
    "input_token_price_per_m": 150000,
    "output_token_price_per_m": 600000,
    "cached_input_token_price_per_m": 15000,
    "model_type": "chat",
    "features": ["reasoning", "serverless"],
    "input_modalities": ["text"],
    "output_modalities": ["text"],
    "endpoints": ["chat/completions"],
    "status": 1,
    "created": 1754345600,
}
FIREWORKS_KIMI_K3 = {
    "id": "moonshotai/kimi-k3",
    "upstream_id": "accounts/fireworks/models/kimi-k3",
    "display_name": "Kimi K3 on Fireworks",
    "title": "accounts/fireworks/models/kimi-k3",
    "context_length": 1048576,
    "max_output_tokens": 65536,
    "input_token_price_per_m": 3000000,
    "output_token_price_per_m": 15000000,
    "cached_input_token_price_per_m": 300000,
    "model_type": "chat",
    "features": ["reasoning", "function-calling", "serverless", "vision"],
    "input_modalities": ["text", "image"],
    "output_modalities": ["text"],
    "endpoints": ["chat/completions"],
    "status": 1,
    "created": 1784483409,
}
# Cerebras's GPT OSS 120B row as its feed listed it on 2026-09-29.
CEREBRAS_GPT_OSS_120B = {
    "id": "openai/gpt-oss-120b",
    "upstream_id": "gpt-oss-120b",
    "display_name": "OpenAI GPT OSS",
    "title": "gpt-oss-120b",
    "context_length": 131072,
    "max_output_tokens": 40960,
    "input_token_price_per_m": 350000,
    "output_token_price_per_m": 750000,
    "model_type": "chat",
    "features": [
        "function-calling", "high-throughput", "json-mode", "reasoning", "response-format",
        "structured-outputs", "tool-choice", "tools",
    ],
    "input_modalities": ["text"],
    "output_modalities": ["text"],
    "endpoints": ["chat/completions"],
    "status": 1,
}
BASETEN_GLM_5_2_FAST = {
    "display_name": "GLM 5.2 Fast",
    "title": "zai-org/GLM-5.2-Fast",
    "model_type": "chat",
    "input_modalities": ["text", "image"],
    "output_modalities": ["text"],
    "endpoints": ["chat/completions"],
    "status": 1,
    "id": "z-ai/glm-5.2-fast",
    "upstream_id": "zai-org/GLM-5.2-Fast",
    "context_length": 1048576,
    "supported_features": ["tools", "json_mode", "structured_outputs", "reasoning"],
    "supported_sampling_parameters": ["temperature", "top_p", "stop"],
    "input_token_price_per_m": 2100000,
    "output_token_price_per_m": 6600000,
    "cached_input_token_price_per_m": 210000,
    "max_output_tokens": 262144,
}
ALIBABA_QWEN_3_7_FLASH = tuple(
    {
        "id": f"qwen/{upstream_id}",
        "upstream_id": upstream_id,
        "display_name": display_name,
        "title": upstream_id,
        "model_type": "chat",
        "endpoints": ["chat/completions"],
        "created": 1790607786,
        "context_length": 1048576,
        "input_modalities": ["text", "image"],
        "output_modalities": ["text"],
        "input_token_price_per_m": 30000,
        "output_token_price_per_m": 130000,
        "cached_input_token_price_per_m": 6000,
        "price_tiers": [
            {
                "max_prompt_tokens": 32000,
                "input_token_price_per_m": 30000,
                "output_token_price_per_m": 130000,
                "cached_input_token_price_per_m": 6000,
            },
            {
                "max_prompt_tokens": 256000,
                "input_token_price_per_m": 100000,
                "output_token_price_per_m": 400000,
                "cached_input_token_price_per_m": 20000,
            },
            {
                "max_prompt_tokens": None,
                "input_token_price_per_m": 200000,
                "output_token_price_per_m": 800000,
                "cached_input_token_price_per_m": 40000,
            },
        ],
    }
    for upstream_id, display_name in (
        ("qwen3.7-flash", "Qwen3.7 Flash"),
        ("qwen3.7-flash-2026-07-15", "Qwen3.7 Flash 2026 07 15"),
    )
)

# NVIDIA NIM's Llama 3.2 11B Vision row as its feed listed it on 2026-09-30.
# NVIDIA publishes no per-token price; the refresh writes its conservative
# accounting rate (nvidia_nim._CONSERVATIVE_HOSTED_PRICE) into every row.
NVIDIA_NIM_LLAMA_3_2_11B_VISION = {
    "display_name": "meta/llama-3.2-11b-vision-instruct",
    "title": "meta/llama-3.2-11b-vision-instruct",
    "model_type": "chat",
    "input_modalities": ["text", "image"],
    "output_modalities": ["text"],
    "endpoints": ["chat/completions"],
    "status": 1,
    "id": "meta-llama/llama-3.2-11b-vision-instruct",
    "upstream_id": "meta/llama-3.2-11b-vision-instruct",
    "routable": True,
    "input_token_price_per_m": 2000000,
    "output_token_price_per_m": 10000000,
}

# Tinfoil's confidential routes as its manifest lists them.
TINFOIL_DEEPSEEK_V4_1_FLASH = {
    "display_name": "DeepSeek V4.1 Flash",
    "title": "deepseek/deepseek-v4.1-flash",
    "model_type": "chat",
    "input_modalities": ["text", "image"],
    "output_modalities": ["text"],
    "endpoints": ["chat/completions", "responses"],
    "status": 1,
    "id": "deepseek/deepseek-v4.1-flash",
    "upstream_id": "deepseek-v4-1-flash",
    "features": ["reasoning", "function-calling", "multimodal"],
    "context_length": 1048576,
    "input_token_price_per_m": 650000,
    "output_token_price_per_m": 1450000,
    "cached_input_token_price_per_m": 130000,
}
TINFOIL_KIMI_K3 = {
    "id": "moonshotai/kimi-k3",
    "upstream_id": "kimi-k3",
    "display_name": "Kimi K3",
    "title": "moonshotai/kimi-k3",
    "context_length": 262144,
    "input_token_price_per_m": 4000000,
    "cached_input_token_price_per_m": 800000,
    "output_token_price_per_m": 20000000,
    "model_type": "chat",
    "features": ["reasoning", "function-calling", "multimodal"],
    "input_modalities": ["text", "image"],
    "output_modalities": ["text"],
    "endpoints": ["chat/completions", "responses"],
    "status": 1,
}
TINFOIL_GLM_5_3 = {
    "display_name": "GLM-5.3",
    "title": "z-ai/glm-5.3",
    "model_type": "chat",
    "input_modalities": ["text"],
    "output_modalities": ["text"],
    "endpoints": ["chat/completions", "responses"],
    "status": 1,
    "id": "z-ai/glm-5.3",
    "upstream_id": "glm-5-3",
    "features": ["reasoning", "function-calling"],
    "context_length": 1048576,
    "input_token_price_per_m": 1800000,
    "output_token_price_per_m": 5750000,
    "cached_input_token_price_per_m": 450000,
}
TINFOIL_GLM_5_3_FLASH = {
    "display_name": "GLM-5.3 Flash",
    "title": "z-ai/glm-5.3-flash",
    "model_type": "chat",
    "input_modalities": ["text", "image"],
    "output_modalities": ["text"],
    "endpoints": ["chat/completions", "responses"],
    "status": 1,
    "id": "z-ai/glm-5.3-flash",
    "upstream_id": "glm-5-3-flash",
    "features": ["reasoning", "function-calling", "multimodal"],
    "context_length": 1048576,
    "input_token_price_per_m": 400000,
    "output_token_price_per_m": 1250000,
    "cached_input_token_price_per_m": 100000,
}

# Sakana's direct Fugu route as its manifest lists it.
SAKANA_FUGU_ULTRA_V1_1 = {
    "display_name": "fugu-ultra-v1.1",
    "title": "fugu-ultra-v1.1",
    "model_type": "chat",
    "input_modalities": ["text"],
    "output_modalities": ["text"],
    "endpoints": ["chat/completions"],
    "status": 1,
    "id": "sakana-ai/fugu-ultra-v1.1",
    "upstream_id": "fugu-ultra-v1.1",
    "context_length": 1000000,
    "created": 1784781704,
    "routable": True,
    "input_token_price_per_m": 5000000,
    "output_token_price_per_m": 30000000,
    "cached_input_token_price_per_m": 500000,
    "price_tiers": [
        {
            "max_prompt_tokens": 272000,
            "input_token_price_per_m": 5000000,
            "output_token_price_per_m": 30000000,
            "cached_input_token_price_per_m": 500000,
        },
        {
            "max_prompt_tokens": None,
            "input_token_price_per_m": 10000000,
            "output_token_price_per_m": 45000000,
            "cached_input_token_price_per_m": 1000000,
        },
    ],
}

# Xiaomi's MiMo V2.6 routes as its manifest lists them.
XIAOMI_MIMO_V2_6 = tuple(
    {
        "id": f"xiaomi/mimo-v2.6-{suffix}",
        "upstream_id": f"mimo-v2.6-{suffix}",
        "display_name": f"Xiaomi MiMo V2.6 {display}",
        "title": f"MiMo-V2.6-{title}",
        "created": 1790051106,
        "context_length": 1048576,
        "max_output_tokens": 131072,
        "model_type": "chat",
        "endpoints": ["chat/completions"],
        "features": ["serverless", "function-calling", "reasoning", "structured-output"],
        "input_modalities": ["text"],
        "output_modalities": ["text"],
        "metadata_source": f"https://mimo.mi.com/models/en-US/mimo-v2.6-{suffix}",
        "input_token_price_per_m": prompt,
        "output_token_price_per_m": output,
        "cached_input_token_price_per_m": cached,
    }
    for suffix, display, title, prompt, output, cached in (
        ("flash", "Flash", "Flash", 140000, 280000, 2800),
        ("pro", "Pro", "Pro", 435000, 870000, 3600),
        ("pro-ultraspeed", "Pro UltraSpeed", "Pro-UltraSpeed", 4350000, 8700000, 36000),
    )
)

# Thinking Machines' Tinker GLM-5.3 sampler route as its manifest lists it.
THINKINGMACHINES_GLM_5_3 = {
    "id": "z-ai/glm-5.3",
    "upstream_id": "zai-org/GLM-5.3:peft:262144",
    "display_name": "Z.ai GLM 5.3 256K",
    "context_length": 262144,
    "input_modalities": ["text"],
    "output_modalities": ["text"],
    "endpoints": ["chat/completions"],
    "input_token_price_per_m": 4860000,
    "output_token_price_per_m": 12150000,
    "cached_input_token_price_per_m": 972000,
}

# Pearl's GLM-5.3 route as its manifest lists it.
PEARL_GLM_5_3 = {
    "display_name": "Z.AI: GLM-5.3",
    "title": "zai-org/GLM-5.3",
    "model_type": "chat",
    "input_modalities": ["text"],
    "output_modalities": ["text"],
    "endpoints": ["chat/completions"],
    "status": 1,
    "id": "z-ai/glm-5.3",
    "upstream_id": "zai-org/GLM-5.3",
    "context_length": 1000000,
    "max_output_tokens": 1000000,
    "supported_features": [
        "chat", "completion", "tools", "json_mode", "reasoning", "structured_outputs",
        "prompt_caching",
    ],
    "supported_sampling_parameters": [
        "temperature", "top_p", "top_k", "frequency_penalty", "presence_penalty", "stop", "seed",
        "max_tokens",
    ],
    "routable": True,
    "input_token_price_per_m": 1100000,
    "output_token_price_per_m": 3500000,
    "cached_input_token_price_per_m": 230000,
}

# Novita's Hy3 row as its feed listed it on 2026-09-30. Novita's feed prices
# 100x below its public table; its manifest header's scale restores them.
NOVITA_TENCENT_HY3 = {
    "id": "tencent/hy3",
    "display_name": "Hy3",
    "title": "tencent/hy3",
    "created": 1782798401,
    "context_length": 262144,
    "max_output_tokens": 262144,
    "input_token_price_per_m": 1400,
    "output_token_price_per_m": 5800,
    "model_type": "chat",
    "features": ["serverless", "function-calling", "structured-outputs", "reasoning"],
    "input_modalities": ["text"],
    "output_modalities": ["text"],
    "endpoints": ["chat/completions"],
    "status": 1,
    "upstream_id": "tencent/hy3",
    "cached_input_token_price_per_m": 350,
}

# Parasail's Qwen3.5 397B row, under its own deployment id, as its feed listed
# it on 2026-09-30.
PARASAIL_QWEN_3_5_397B = {
    "id": "qwen/qwen3.5-397b-a17b",
    "upstream_id": "parasail-qwen35-397b-a17b",
    "display_name": "Parasail Qwen3.5 397B A17B",
    "title": "qwen/qwen3.5-397b-a17b",
    "context_length": 262144,
    "max_output_tokens": 65536,
    "input_token_price_per_m": 500000,
    "output_token_price_per_m": 3600000,
    "cached_input_token_price_per_m": 300000,
    "model_type": "chat",
    "features": ["reasoning", "function-calling", "serverless"],
    "input_modalities": ["text", "image"],
    "output_modalities": ["text"],
    "endpoints": ["chat/completions"],
    "status": 1,
}

# OpenAI's own routes as its manifest lists them, for rules of OpenAI's
# routes: its prepaid ZDR contract, Priority processing, image billing.
OPENAI_GPT_4O_MINI = {
    "display_name": "gpt-4o-mini",
    "title": "gpt-4o-mini",
    "model_type": "chat",
    "input_modalities": ["text"],
    "output_modalities": ["text"],
    "endpoints": ["chat/completions"],
    "status": 1,
    "id": "openai/gpt-4o-mini",
    "upstream_id": "gpt-4o-mini",
    "created": 1721172741,
    "routable": True,
    "input_token_price_per_m": 150000,
    "output_token_price_per_m": 600000,
    "cached_input_token_price_per_m": 75000,
}
OPENAI_GPT_5_5 = {
    "display_name": "gpt-5.5",
    "title": "gpt-5.5",
    "model_type": "chat",
    "input_modalities": ["text"],
    "output_modalities": ["text"],
    "endpoints": ["chat/completions"],
    "status": 1,
    "id": "openai/gpt-5.5",
    "upstream_id": "gpt-5.5",
    "created": 1776824847,
    "routable": True,
    "input_token_price_per_m": 5000000,
    "output_token_price_per_m": 30000000,
    "cached_input_token_price_per_m": 500000,
    "price_tiers": [
        {
            "max_prompt_tokens": 272000,
            "input_token_price_per_m": 5000000,
            "output_token_price_per_m": 30000000,
            "cached_input_token_price_per_m": 500000,
        },
        {
            "max_prompt_tokens": None,
            "input_token_price_per_m": 10000000,
            "output_token_price_per_m": 45000000,
            "cached_input_token_price_per_m": 1000000,
        },
    ],
}
OPENAI_GPT_5_6_SOL = {
    "display_name": "gpt-5.6-sol",
    "title": "gpt-5.6-sol",
    "model_type": "chat",
    "input_modalities": ["text"],
    "output_modalities": ["text"],
    "endpoints": ["chat/completions"],
    "status": 1,
    "id": "openai/gpt-5.6-sol",
    "upstream_id": "gpt-5.6-sol",
    "created": 1782228018,
    "routable": True,
    "input_token_price_per_m": 4000000,
    "output_token_price_per_m": 20000000,
    "cached_input_token_price_per_m": 400000,
    "price_tiers": [
        {
            "max_prompt_tokens": 272000,
            "input_token_price_per_m": 4000000,
            "output_token_price_per_m": 20000000,
            "cached_input_token_price_per_m": 400000,
        },
        {
            "max_prompt_tokens": None,
            "input_token_price_per_m": 8000000,
            "output_token_price_per_m": 30000000,
            "cached_input_token_price_per_m": 800000,
        },
    ],
}
OPENAI_GPT_IMAGE_2_5 = tuple(
    {
        "display_name": f"GPT Image 2.5 {variant.title()}",
        "title": f"gpt-image-2.5-{variant}",
        "model_type": "image",
        "input_modalities": ["text"],
        "output_modalities": ["image"],
        "endpoints": ["images"],
        "status": 1,
        "id": f"openai/gpt-image-2.5-{variant}",
        "upstream_id": f"gpt-image-2.5-{variant}",
        "routable": True,
        "input_token_price_per_m": 5000000,
        "output_token_price_per_m": 30000000,
        "cached_input_token_price_per_m": 1250000,
    }
    for variant in ("flare", "sunburst")
)

# The routes the DeepSeek V4 Pro 0813 release leaf is built from
# (catalog_registry._install_deepseek_v4_pro_release_routes), as their
# manifests listed them before Fireworks retired its route on 2026-09-25.
DEEPSEEK_V4_PRO_0813_ROUTES: tuple[tuple[str, dict[str, Any]], ...] = (
    ("deepseek", DEEPSEEK_V4_PRO),
    ("baseten", {
        "display_name": "DeepSeek V4 Pro 0813",
        "title": "deepseek-ai/DeepSeek-V4-Pro-0813",
        "model_type": "chat",
        "input_modalities": ["text"],
        "output_modalities": ["text"],
        "endpoints": ["chat/completions"],
        "status": 1,
        "id": "deepseek/deepseek-v4-pro-0813",
        "upstream_id": "deepseek-ai/DeepSeek-V4-Pro-0813",
        "context_length": 1048576,
        "supported_features": ["tools", "json_mode", "structured_outputs", "reasoning"],
        "supported_sampling_parameters": ["temperature", "stop"],
        "input_token_price_per_m": 1320000,
        "output_token_price_per_m": 3960000,
        "cached_input_token_price_per_m": 132000,
        "max_output_tokens": 262144,
    }),
    ("fireworks", {
        "display_name": "DeepSeek V4 Pro 0813 on Fireworks",
        "title": "accounts/fireworks/models/deepseek-v4-pro-0813",
        "model_type": "chat",
        "input_modalities": ["text"],
        "output_modalities": ["text"],
        "endpoints": ["chat/completions"],
        "status": 1,
        "id": "deepseek/deepseek-v4-pro-0813",
        "upstream_id": "accounts/fireworks/models/deepseek-v4-pro-0813",
        "retirement_at": "2026-09-25T00:00:00Z",
        "context_length": 1048576,
        "created": 1786637155,
        "input_token_price_per_m": 1320000,
        "output_token_price_per_m": 3960000,
        "cached_input_token_price_per_m": 44000,
    }),
)

# GLM 5.2 as OpenRouter's snapshot listed it on 2026-09-29, trimmed to Z.AI's own
# endpoint and the three resellers that reported another window, without their
# parameter lists and uptimes.
OPENROUTER_GLM_5_2: dict[str, Any] = {
    "id": "z-ai/glm-5.2",
    "name": "Z.ai: GLM 5.2",
    "created": 1781631930,
    "context_length": 1048576,
    "architecture": {
        "modality": "text->text",
        "input_modalities": ["text"],
        "output_modalities": ["text"],
        "tokenizer": "Other",
        "instruct_type": None,
    },
    "pricing": {"prompt": "0.0000004433", "completion": "0.0000027417", "input_cache_read": "0.000000191"},
    "top_provider": {"context_length": 1048576, "max_completion_tokens": 131072, "is_moderated": False},
    "endpoints": [
        {
            "name": f"{name} | z-ai/glm-5.2-20260616",
            "model_id": upstream_id,
            "provider_name": name,
            "tr_provider_slug": slug,
            "context_length": context_length,
            "pricing": {"prompt": "0.0000014", "completion": "0.0000044", "input_cache_read": "0.00000026"},
            "max_completion_tokens": max_completion_tokens,
            "pricing_source": "provider_direct",
        }
        for name, slug, upstream_id, context_length, max_completion_tokens in (
            ("Parasail", "parasail", "zai-org/GLM-5.2-FP8", 262144, 235929),
            ("Together", "together", "zai-org/GLM-5.2", 1048575, 943717),
            ("Venice", "venice", "zai-org-glm-5-2", 1000000, 131072),
            ("Z.AI", "zai", "glm-5.2", 1048576, 131072),
        )
    ],
    "pricing_source": "provider_direct",
}

# Hy3 as OpenRouter's snapshot listed it on 2026-09-30, trimmed to DeepInfra,
# the first host it lists, and Novita, without parameter lists and uptimes.
# Every host listed a 262144 window.
OPENROUTER_TENCENT_HY3: dict[str, Any] = {
    "id": "tencent/hy3",
    "name": "Tencent: Hy3",
    "created": 1783344048,
    "context_length": 262144,
    "architecture": {
        "modality": "text->text",
        "input_modalities": ["text"],
        "output_modalities": ["text"],
        "tokenizer": "Other",
        "instruct_type": None,
    },
    "pricing": {"prompt": "0.00000013", "completion": "0.00000053", "input_cache_read": "0.000000033"},
    "top_provider": {"context_length": 262144, "max_completion_tokens": 128000, "is_moderated": False},
    "endpoints": [
        {
            "name": f"{name} | tencent/hy3-20260706",
            "model_id": upstream_id,
            "provider_name": name,
            "tr_provider_slug": slug,
            "context_length": 262144,
            "pricing": {"prompt": prompt, "completion": completion, "input_cache_read": cache_read},
            "max_completion_tokens": max_completion_tokens,
            "pricing_source": "provider_direct",
        }
        for name, slug, upstream_id, prompt, completion, cache_read, max_completion_tokens in (
            ("DeepInfra", "deepinfra", "tencent/Hy3", "0.00000013", "0.00000053", "0.000000033", 131072),
            ("Novita", "novita", "tencent/hy3", "0.00000014", "0.00000058", "0.000000035", 235929),
        )
    ],
    "pricing_source": "provider_direct",
}

# Qwen3.5 397B as OpenRouter's snapshot listed it on 2026-09-30, trimmed to
# DeepInfra, the first host it lists, and Parasail, without parameter lists and
# uptimes. Both listed a 262144 window.
OPENROUTER_QWEN_3_5_397B: dict[str, Any] = {
    "id": "qwen/qwen3.5-397b-a17b",
    "name": "Qwen: Qwen3.5 397B A17B",
    "created": 1771223018,
    "context_length": 262144,
    "architecture": {
        "modality": "text+image+video->text",
        "input_modalities": ["text", "image", "video"],
        "output_modalities": ["text"],
        "tokenizer": "Qwen3",
        "instruct_type": None,
    },
    "pricing": {"prompt": "0.00000045", "completion": "0.000003", "input_cache_read": "0.000000045"},
    "top_provider": {"context_length": 262144, "max_completion_tokens": 235929, "is_moderated": False},
    "endpoints": [
        {
            "name": f"{name} | qwen/qwen3.5-397b-a17b-20260216",
            "model_id": "Qwen/Qwen3.5-397B-A17B",
            "provider_name": name,
            "tr_provider_slug": slug,
            "context_length": 262144,
            "pricing": {"prompt": prompt, "completion": completion, "input_cache_read": cache_read},
            "max_completion_tokens": max_completion_tokens,
            "pricing_source": "provider_direct",
        }
        for name, slug, prompt, completion, cache_read, max_completion_tokens in (
            ("DeepInfra", "deepinfra", "0.00000045", "0.000003", "0.00000022", 81920),
            ("Parasail", "parasail", "0.0000005", "0.0000036", "0.0000003", 235929),
        )
    ],
    "pricing_source": "provider_direct",
}

# GLM 5.2 as each host that served it listed it in its manifest on 2026-09-29.
GLM_5_2_ROUTES: tuple[tuple[str, dict[str, Any]], ...] = (
    ("zai", {
        "id": "z-ai/glm-5.2",
        "upstream_id": "glm-5.2",
        "display_name": "glm-5.2",
        "title": "z-ai/glm-5.2",
        "context_length": 1000000,
        "max_output_tokens": 131072,
        "input_token_price_per_m": 1400000,
        "output_token_price_per_m": 4400000,
        "cached_input_token_price_per_m": 260000,
        "model_type": "chat",
        "features": ["reasoning", "function-calling", "structured-output"],
        "input_modalities": ["text"],
        "output_modalities": ["text"],
        "endpoints": ["chat/completions"],
        "status": 1,
        "created": 1781625600,
    }),
    ("gmi", {
        "id": "z-ai/glm-5.2",
        "upstream_id": "zai-org/GLM-5.2-FP8",
        "display_name": "zai-org/GLM-5.2-FP8",
        "title": "z-ai/glm-5.2",
        "context_length": 1048576,
        "max_output_tokens": 131072,
        "input_token_price_per_m": 1400000,
        "output_token_price_per_m": 4400000,
        "cached_input_token_price_per_m": 260000,
        "model_type": "chat",
        "features": ["reasoning", "function-calling", "structured-outputs", "serverless"],
        "input_modalities": ["text"],
        "output_modalities": ["text"],
        "endpoints": ["chat/completions"],
        "status": 1,
    }),
    ("deepinfra", {
        "id": "z-ai/glm-5.2",
        "upstream_id": "zai-org/GLM-5.2",
        "display_name": "zai-org/GLM-5.2",
        "title": "z-ai/glm-5.2",
        "context_length": 1048576,
        "max_output_tokens": 1048576,
        "input_token_price_per_m": 750000,
        "output_token_price_per_m": 2400000,
        "model_type": "chat",
        "features": ["reasoning", "serverless"],
        "input_modalities": ["text"],
        "output_modalities": ["text"],
        "endpoints": ["chat/completions"],
        "status": 1,
        "cached_input_token_price_per_m": 140000,
    }),
    ("novita", {
        "id": "z-ai/glm-5.2",
        "upstream_id": "zai-org/glm-5.2",
        "display_name": "GLM 5.2",
        "title": "zai-org/glm-5.2",
        "created": 1781262235,
        "context_length": 1048576,
        "max_output_tokens": 131072,
        "input_token_price_per_m": 14000,
        "output_token_price_per_m": 44000,
        "cached_input_token_price_per_m": 2600,
        "model_type": "chat",
        "features": ["function-calling", "structured-outputs", "reasoning", "serverless"],
        "input_modalities": ["text"],
        "output_modalities": ["text"],
        "endpoints": ["chat/completions", "anthropic"],
        "status": 1,
    }),
    ("phala", {
        "id": "z-ai/glm-5.2",
        "upstream_id": "z-ai/glm-5.2",
        "display_name": "Z.ai: GLM 5.2",
        "title": "z-ai/glm-5.2",
        "context_length": 1048576,
        "max_output_tokens": 131072,
        "input_token_price_per_m": 1260000,
        "output_token_price_per_m": 3000000,
        "cached_input_token_price_per_m": 220000,
        "model_type": "chat",
        "features": ["reasoning", "function-calling", "structured-outputs", "serverless"],
        "input_modalities": ["text"],
        "output_modalities": ["text"],
        "endpoints": ["chat/completions"],
        "status": 1,
        "supported_features": ["json_mode", "reasoning", "structured_outputs", "tools"],
        "supported_sampling_parameters": [
            "frequency_penalty", "max_tokens", "min_p", "presence_penalty",
            "repetition_penalty", "seed", "stop", "temperature", "top_k", "top_p",
        ],
        "provider_route_class": "standard_pass_through",
    }),
    ("siliconflow", {
        "id": "z-ai/glm-5.2",
        "upstream_id": "zai-org/GLM-5.2",
        "display_name": "zai-org/GLM-5.2",
        "title": "z-ai/glm-5.2",
        "context_length": 1048576,
        "max_output_tokens": 262144,
        "input_token_price_per_m": 1302000,
        "output_token_price_per_m": 4092000,
        "cached_input_token_price_per_m": 260000,
        "model_type": "chat",
        "features": ["reasoning", "function-calling", "serverless"],
        "input_modalities": ["text"],
        "output_modalities": ["text"],
        "endpoints": ["chat/completions"],
        "status": 1,
    }),
    ("together", {
        "id": "z-ai/glm-5.2",
        "upstream_id": "zai-org/GLM-5.2",
        "display_name": "GLM 5.2",
        "title": "zai-org/GLM-5.2",
        "context_length": 1048575,
        "max_output_tokens": 131072,
        "input_token_price_per_m": 1400000,
        "output_token_price_per_m": 4400000,
        "cached_input_token_price_per_m": 260000,
        "model_type": "chat",
        "features": ["serverless"],
        "input_modalities": ["text"],
        "output_modalities": ["text"],
        "endpoints": ["chat/completions"],
        "status": 1,
    }),
    ("venice", {
        "id": "z-ai/glm-5.2",
        "upstream_id": "zai-org-glm-5-2",
        "display_name": "GLM 5.2",
        "title": "z-ai/glm-5.2",
        "context_length": 1000000,
        "max_output_tokens": 131072,
        "input_token_price_per_m": 1400000,
        "output_token_price_per_m": 4400000,
        "cached_input_token_price_per_m": 260000,
        "model_type": "chat",
        "features": ["function-calling", "reasoning", "structured-outputs"],
        "input_modalities": ["text"],
        "output_modalities": ["text"],
        "endpoints": ["chat/completions"],
        "status": 1,
    }),
    ("parasail", {
        "id": "z-ai/glm-5.2",
        "upstream_id": "parasail-glm-52",
        "display_name": "Parasail GLM 5.2",
        "title": "z-ai/glm-5.2",
        "context_length": 262144,
        "max_output_tokens": 262144,
        "input_token_price_per_m": 1400000,
        "output_token_price_per_m": 4400000,
        "cached_input_token_price_per_m": 260000,
        "model_type": "chat",
        "features": ["reasoning", "function-calling", "structured-outputs", "serverless"],
        "input_modalities": ["text"],
        "output_modalities": ["text"],
        "endpoints": ["chat/completions"],
        "status": 1,
    }),
    ("baseten", {
        "id": "z-ai/glm-5.2",
        "upstream_id": "zai-org/GLM-5.2",
        "display_name": "GLM 5.2",
        "context_length": 1048576,
        "endpoints": ["chat/completions"],
        "input_token_price_per_m": 1400000,
        "output_token_price_per_m": 4400000,
        "cached_input_token_price_per_m": 140000,
        "input_modalities": ["text", "image"],
        "output_modalities": ["text"],
        "supported_features": ["tools", "json_mode", "structured_outputs", "reasoning"],
        "supported_sampling_parameters": ["temperature", "top_p", "stop"],
        "max_output_tokens": 262144,
    }),
)

# The media routes a staggered gateway release holds off non-GCP gateways
# (catalog_deployment.unavailable_gateway_routes), with the Novita OCR and
# Tinfoil Whisper Turbo routes that hold leaves up, as their manifests listed
# them on 2026-11-16. The hourly refresh holds a listed route for a day when
# its host refuses it (scripts/pricing/unserved_route_holds.py), so a rule
# about these routes runs on these rows, not on today's manifests.
CONFIDENTIAL_MEDIA_ROUTES: tuple[tuple[str, dict[str, Any]], ...] = (
    ("privatemode", {
        "display_name": "DeepSeek OCR 2",
        "title": "deepseek-ocr-2",
        "model_type": "chat",
        "input_modalities": ["text", "image"],
        "output_modalities": ["text"],
        "endpoints": ["chat/completions"],
        "status": 1,
        "id": "deepseek/deepseek-ocr-2",
        "upstream_id": "deepseek-ocr-2",
        "context_length": 8192,
        "supports_tools": False,
        "supports_reasoning": False,
        "routable": True,
        "input_token_price_per_m": 893555,
        "output_token_price_per_m": 1473785,
        "cached_input_token_price_per_m": 92837,
    }),
    ("privatemode", {
        "display_name": "Qwen3-Embedding 4B",
        "title": "qwen3-embedding-4b",
        "model_type": "embedding",
        "input_modalities": ["text"],
        "output_modalities": ["embeddings"],
        "endpoints": ["embeddings"],
        "status": 1,
        "id": "qwen/qwen3-embedding-4b",
        "upstream_id": "qwen3-embedding-4b",
        "context_length": 32768,
        "supports_tools": False,
        "supports_reasoning": False,
        "routable": True,
        "input_token_price_per_m": 150860,
        "output_token_price_per_m": 0,
    }),
    ("privatemode", {
        "display_name": "Voxtral Mini 3B",
        "title": "voxtral-mini-3b",
        "model_type": "audio",
        "input_modalities": ["audio"],
        "output_modalities": ["transcription"],
        "endpoints": ["audio/transcriptions"],
        "status": 1,
        "id": "mistralai/voxtral-mini-3b-2507",
        "upstream_id": "voxtral-mini-3b",
        "supports_tools": False,
        "supports_reasoning": False,
        "routable": True,
        "billing_unit": "audio_minute",
        "audio_minute_price_microdollars": 4642,
    }),
    ("privatemode", {
        "display_name": "Whisper large-v3",
        "title": "whisper-large-v3",
        "model_type": "audio",
        "input_modalities": ["audio"],
        "output_modalities": ["transcription"],
        "endpoints": ["audio/transcriptions"],
        "status": 1,
        "id": "openai/whisper-large-v3",
        "upstream_id": "whisper-large-v3",
        "supports_tools": False,
        "supports_reasoning": False,
        "routable": True,
        "billing_unit": "audio_minute",
        "audio_minute_price_microdollars": 16247,
    }),
    ("tinfoil", {
        "display_name": "Nomic Embed Text",
        "title": "nomic-ai/nomic-embed-text",
        "model_type": "embedding",
        "input_modalities": ["text"],
        "output_modalities": ["embeddings"],
        "endpoints": ["embeddings"],
        "status": 1,
        "id": "nomic-ai/nomic-embed-text",
        "upstream_id": "nomic-embed-text",
        "features": [],
        "context_length": 8192,
        "input_token_price_per_m": 16000,
        "output_token_price_per_m": 0,
        "routable": True,
    }),
    ("tinfoil", {
        "display_name": "Voxtral Small 24B",
        "title": "voxtral-small-24b",
        "model_type": "audio",
        "input_modalities": ["audio"],
        "output_modalities": ["transcription"],
        "endpoints": ["audio/transcriptions"],
        "status": 1,
        "id": "mistralai/voxtral-small-24b",
        "upstream_id": "voxtral-small-24b",
        "routable": True,
        "billing_unit": "tokens",
        "input_token_price_per_m": 200000,
        "output_token_price_per_m": 600000,
    }),
    ("tinfoil", {
        "display_name": "Whisper Large V3 Turbo",
        "title": "whisper-large-v3-turbo",
        "model_type": "audio",
        "input_modalities": ["audio"],
        "output_modalities": ["transcription"],
        "endpoints": ["audio/transcriptions"],
        "status": 1,
        "id": "openai/whisper-large-v3-turbo",
        "upstream_id": "whisper-large-v3-turbo",
        "routable": True,
        "billing_unit": "request",
        "fixed_request_price_microdollars": 10000,
    }),
    # Listed by the refresh from Tinfoil's feed on 2026-12-09.
    ("tinfoil", {
        "display_name": "Qwen3 Embedding 0.6B (Tinfoil)",
        "title": "qwen/qwen3-embedding-0.6b-tinfoil",
        "model_type": "embedding",
        "input_modalities": ["text"],
        "output_modalities": ["embeddings"],
        "endpoints": ["embeddings"],
        "status": 1,
        "id": "qwen/qwen3-embedding-0.6b-tinfoil",
        "upstream_id": "qwen-embed-text",
        "features": [],
        "context_length": 4096,
        "input_token_price_per_m": 20000,
        "output_token_price_per_m": 0,
    }),
    # Novita's feed prices 100x below its public table; its manifest header's
    # scale restores them.
    ("novita", {
        "id": "deepseek/deepseek-ocr-2",
        "display_name": "DeepSeek OCR 2",
        "title": "deepseek/deepseek-ocr-2",
        "created": 1769499613,
        "context_length": 8192,
        "max_output_tokens": 8192,
        "input_token_price_per_m": 300,
        "output_token_price_per_m": 300,
        "model_type": "chat",
        "features": ["serverless"],
        "input_modalities": ["text", "image"],
        "output_modalities": ["text"],
        "endpoints": ["chat/completions"],
        "status": 1,
        "upstream_id": "deepseek/deepseek-ocr-2",
    }),
)

# MiniMax M3.1 Flash on MiniMax itself and on Featherless, whose shared
# deployment lists a narrower window, as their feeds listed them on 2026-11-18.
MINIMAX_M3_1_FLASH = {
    "id": "minimax/minimax-m3.1-flash",
    "upstream_id": "MiniMax-M3.1-Flash",
    "display_name": "MiniMax-M3.1-Flash",
    "title": "MiniMax-M3.1-Flash",
    "model_type": "chat",
    "input_modalities": ["text", "image"],
    "output_modalities": ["text"],
    "endpoints": ["chat/completions"],
    "status": 1,
    "context_length": 1000000,
    "supported_parameters": ["tools", "tool_choice", "reasoning_effort"],
    "created": 1789556118,
    "input_token_price_per_m": 150000,
    "output_token_price_per_m": 600000,
    "cached_input_token_price_per_m": 15000,
}
FEATHERLESS_MINIMAX_M3_1_FLASH = {
    "display_name": "MiniMaxAI/MiniMax-M3.1-Flash",
    "title": "MiniMaxAI/MiniMax-M3.1-Flash",
    "model_type": "chat",
    "input_modalities": ["text", "image"],
    "output_modalities": ["text"],
    "endpoints": ["chat/completions"],
    "status": 1,
    "id": "minimax/minimax-m3.1-flash",
    "upstream_id": "MiniMaxAI/MiniMax-M3.1-Flash",
    "context_length": 262144,
    "supported_features": ["tools"],
    "routable": True,
    "input_token_price_per_m": 150000,
    "output_token_price_per_m": 600000,
    "max_output_tokens": 131072,
}

# Novita's MiniMax M3.1 Flash row as its feed listed it on 2026-11-18. Novita's
# feed prices 100x below its public table ($0.15/$0.60/$0.015 per million).
NOVITA_MINIMAX_M3_1_FLASH = {
    "id": "minimax/minimax-m3.1-flash",
    "upstream_id": "minimax/minimax-m3.1-flash",
    "display_name": "MiniMax M3.1 Flash",
    "title": "minimax/minimax-m3.1-flash",
    "model_type": "chat",
    "features": ["serverless", "function-calling", "structured-outputs", "reasoning"],
    "input_modalities": ["text", "image", "video"],
    "output_modalities": ["text"],
    "endpoints": ["chat/completions", "anthropic", "responses"],
    "status": 1,
    "created": 1792406343,
    "context_length": 1000000,
    "max_output_tokens": 524288,
    "routable": True,
    "input_token_price_per_m": 1500,
    "output_token_price_per_m": 6000,
    "cached_input_token_price_per_m": 150,
}

# TypeSafe's Jev decision row as its models page listed it on 2026-09-30.
TYPESAFE_JEV = {
    "id": "typesafe-ai/jev",
    "upstream_id": "jev-latest",
    "display_name": "TypeSafe AI Jev",
    "context_length": 32000,
    "model_type": "decision",
    "endpoints": ["decide"],
    "input_token_price_per_m": 42000,
    "output_token_price_per_m": 0,
    "pricing_source": "https://docs.typesafe.ai/models.md",
}

# Run in the subprocess before the catalog is built.
USE_PINNED_MANIFESTS = """
from pathlib import Path as _Path
from trusted_router import catalog_ingest as _catalog_ingest
_catalog_ingest._PROVIDER_MODELS_DIR = _Path(__import__("os").environ["TR_TEST_PROVIDER_MODELS_DIR"])
"""


def pinned_manifests(
    directory: Path, rows: Iterable[tuple[str, dict[str, Any]]]
) -> dict[str, str]:
    """Copy today's manifests into `directory`, put each (provider, row) in
    place of that provider's row with the same id, and return the environment
    for a subprocess that runs USE_PINNED_MANIFESTS first."""
    manifests = directory / "provider_models"
    shutil.copytree(catalog_ingest._PROVIDER_MODELS_DIR, manifests)
    for provider, row in rows:
        path = manifests / f"{provider}.json"
        raw = json.loads(path.read_text(encoding="utf-8"))
        raw["models"] = [r for r in raw["models"] if r.get("id") != row["id"]] + [dict(row)]
        path.write_text(json.dumps(raw), encoding="utf-8")
    environ = dict(os.environ)
    environ["TR_TEST_PROVIDER_MODELS_DIR"] = str(manifests)
    return environ


def build_manifest_rows(
    monkeypatch: pytest.MonkeyPatch,
    directory: Path,
    provider: str,
    rows: Iterable[dict[str, Any]],
) -> tuple[dict[str, Model], dict[str, ModelEndpoint]]:
    """The models and routes the catalog's own manifest ingestion builds from
    these rows of `provider`'s manifest, without touching the registry. The
    rows keep the provider's committed manifest header (its generation time,
    which dates an expiring manifest's deadline, and any price scale)."""
    committed = catalog_ingest._PROVIDER_MODELS_DIR / f"{provider}.json"
    header: dict[str, Any] = {"provider": provider}
    if committed.exists():
        header = json.loads(committed.read_text(encoding="utf-8"))
    manifests = directory / "served_provider_models"
    manifests.mkdir(parents=True, exist_ok=True)
    manifest = {**header, "models": [dict(row) for row in rows]}
    (manifests / f"{provider}.json").write_text(json.dumps(manifest), encoding="utf-8")
    with monkeypatch.context() as patch:
        patch.setattr(catalog_ingest, "_PROVIDER_MODELS_DIR", manifests)
        models, endpoints = catalog_ingest._supplemental_provider_models_and_endpoints()
    assert endpoints, f"the catalog built no {provider} route from {manifest}"
    return models, endpoints


def serve_manifest_rows(
    monkeypatch: pytest.MonkeyPatch,
    directory: Path,
    provider: str,
    rows: Iterable[dict[str, Any]],
) -> None:
    """Serve `provider`'s routes for these manifest rows in this process's
    registry, built by build_manifest_rows, in place of any route with the
    same id. A model the registry lacks is added with them."""
    models, endpoints = build_manifest_rows(monkeypatch, directory, provider, rows)
    for model_id, model in models.items():
        if model_id not in catalog_registry.MODELS:
            monkeypatch.setitem(catalog_registry.MODELS, model_id, model)
    for endpoint_id, endpoint in endpoints.items():
        monkeypatch.setitem(catalog_registry.MODEL_ENDPOINTS, endpoint_id, endpoint)
    bypass_catalog_caches(monkeypatch)
    isolate_public_catalog_cache(monkeypatch)


def isolate_public_catalog_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """The public catalog projection is cached per price period: a test that
    serves its own routes builds its own projection from them, and the
    process's cache is left as it was. The cache stays a cache, so a test can
    check how it revalidates."""
    projection = catalog_routes._public_catalog_payload
    monkeypatch.setattr(
        catalog_routes,
        "_public_catalog_payload",
        lru_cache(maxsize=1)(getattr(projection, "__wrapped__", projection)),
    )


# What the hourly refresh writes on a row it takes down on its own (a
# delisting, the unserved-route hold, a canary quarantine): undone, the row is
# the route it was.
_REFRESH_TAKE_DOWN_FIELDS = ("routable", "routable_reason", "missing_since", UNSERVED_ROUTE_HELD_AT_FIELD)


def serve_committed_route(monkeypatch: pytest.MonkeyPatch, directory: Path, endpoint_id: str) -> None:
    """Keep a committed route a rule rides on, if the refresh took its row down.

    A billing or routing rule that needs a host's route with its committed
    tariff (a video resolution table, a price schedule) is not about whether
    the host serves it this hour. When the hourly refresh has delisted, held
    or quarantined the row (provider_holds.row_taken_down_by_refresh), the row
    is served again in this process with only those fields undone, built by
    the catalog's own ingestion; a row that routes, or is unroutable for any
    other reason, is left exactly as it is."""
    model_id, _, rest = endpoint_id.rpartition("@")
    provider = rest.split("/", 1)[0]
    # Toolcall shares the provider slug, but ingestion rejects its SKU in
    # scaledown.json and requires an explicit live flag in its companion.
    feed = "scaledown_toolcall" if endpoint_id == "scaledown/toolcall@scaledown/prepaid" else provider
    row = committed_row(feed, model_id)
    # Voxtral's contract tests exercise token-only audio. Its adapter can
    # explicitly withdraw that tariff even while Tinfoil still lists it.
    voxtral_tariff_hold = (endpoint_id == "mistralai/voxtral-small-24b@tinfoil/prepaid"
                           and row is not None and row.get("routable") is False
                           and row.get("routable_reason") in {
                               "tinfoil-unsupported-transcription-tariff", "unsupported-endpoint-or-billing",
                           })
    if row is None or not (row_taken_down_by_refresh(row) or voxtral_tariff_hold):
        return
    if _media_model(model_id):
        # Speech and transcription routes are not built from manifest rows:
        # the catalog builds each from its static model and drops it while the
        # host's row is dark. Rebuild it the same way.
        model = catalog_registry.MODELS[model_id]
        built = catalog_ingest._build_endpoints({model_id: model})[endpoint_id]
        bypass_catalog_caches(monkeypatch)
        isolate_public_catalog_cache(monkeypatch)
        monkeypatch.setitem(
            catalog_registry.MODEL_ENDPOINTS, endpoint_id, replace(built, input_modalities=model.input_modalities)
        )
        return
    revived = {key: value for key, value in row.items() if key not in _REFRESH_TAKE_DOWN_FIELDS}
    if feed == "scaledown_toolcall":
        revived["routable"] = True
    serve_manifest_rows(monkeypatch, directory, feed, [revived])
    assert endpoint_id in catalog_registry.MODEL_ENDPOINTS, f"{endpoint_id} was not rebuilt from {revived}"


def _media_model(model_id: str) -> bool:
    from trusted_router.speech import SPEECH_MODELS
    from trusted_router.transcription import TRANSCRIPTION_MODELS

    return model_id in SPEECH_MODELS or model_id in TRANSCRIPTION_MODELS


def serve_shadow_benchmark_routes(monkeypatch: pytest.MonkeyPatch, directory: Path) -> None:
    """The OpenAI routes scripts/async_settle/shadow_benchmark.py names for its
    measured shapes, kept whether or not the refresh has one down this hour."""
    from scripts.async_settle.shadow_benchmark import NAMED_MODELS

    for model_id in NAMED_MODELS:
        serve_committed_route(monkeypatch, directory / model_id.replace("/", "_"), f"{model_id}@openai/prepaid")


def serve_committed_media_routes(monkeypatch: pytest.MonkeyPatch, directory: Path) -> None:
    """Every speech and transcription model's route on its one host, kept
    whether or not the refresh has that host's row down this hour. Each of
    these models has a single host, so one held row would otherwise take the
    model out of every speech or transcription rule."""
    from trusted_router.speech import SPEECH_MODELS
    from trusted_router.transcription import TRANSCRIPTION_MODELS

    for model_id, spec in (*SPEECH_MODELS.items(), *TRANSCRIPTION_MODELS.items()):
        serve_committed_route(monkeypatch, directory, f"{model_id}@{spec.provider}/prepaid")
