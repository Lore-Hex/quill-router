from dataclasses import replace

import pytest

from tests.fixture_routes import serve_on_fixture_route
from tests.lifecycle_clock import pin_request_clock_before
from trusted_router.catalog_deployment import apply_gateway_admission_holds
from trusted_router.image_generation import ALIBABA_IMAGES
from trusted_router.provider_contracts import (
    ATLAS_IMAGES,
    provider_model_available_from_gateway_region,
)
from trusted_router.provider_lifecycle import DEEPINFRA_DREX_MAX_RETIREMENT_AT

# Routes with a scheduled retirement: the gateway contract is checked on the
# side of the cutover where the route is still live.
_RETIRES_AT = dict.fromkeys(
    (("deepinfra", "nace-ai/drex-max"), ("deepinfra", "nace-ai/drex-max-finance")),
    DEEPINFRA_DREX_MAX_RETIREMENT_AT,
)


@pytest.mark.parametrize("provider,model", [
    *(("atlas-cloud", model) for model in ATLAS_IMAGES),
    ("tencent", "tencent/hy-image-v3.5-preview"),
    ("tencent", "tencent/hy-image-v3.5"),
    ("tencent", "tencent/seedream-image-v5.0-flash"),
    ("tencent", "tencent/seedream-image-v5.5"),
    ("deepinfra", "nace-ai/drex-max"),
    ("deepinfra", "nace-ai/drex-max-finance"),
    ("siliconflow", "jaredpalmer/kev-4b"),
    ("subquadratic", "subquadratic/subq-snap-1.3"),
    ("upstage", "upstage/solar-decide"),
    ("upstage", "upstage/solar-decide-flash"),
    ("tinfoil", "tinfoil/decision-small"),
    ("tinfoil", "tinfoil/decision-medium"),
    ("tinfoil", "tinfoil/decision-large"),
    ("alibaba", "qwen/qwen-image-3"),
    ("alibaba", "qwen/qwen-image-3-pro"),
    ("alibaba", "qwen/qwen-image-2.1-pro"),
    ("alibaba", "qwen/qwen-image-2.1-turbo"),
    ("google-ai-studio", "google/gemini-nano-banana-3"),
    ("fish-audio", "fish-audio/s2-pro"),
    ("fish-audio", "fish-audio/s2.1-pro"),
    ("fish-audio", "fish-audio/s3-pro"),
    ("fish-audio", "fish-audio/drama-3"),
    ("google-ai-studio", "google/gemini-2.5-flash-tts"),
    ("google-ai-studio", "google/gemini-2.5-pro-tts"),
    ("google-ai-studio", "google/gemini-3.1-flash-tts-preview"),
    ("google-ai-studio", "google/gemini-3.1-flash-lite-image"),
    ("google-ai-studio", "google/gemini-3-pro-image"),
    ("azure", "microsoft/microsoft-decision-1.1"),
    ("deepinfra", "qwen/qwen3-reranker-0.6b"),
    ("elevenlabs", "elevenlabs/eleven-v4"),
    ("elevenlabs", "elevenlabs/eleven-v4-turbo"),
    ("elevenlabs", "elevenlabs/eleven-v3-conversational"),
    ("elevenlabs", "elevenlabs/eleven-flash-v2"),
    ("deepinfra", "qwen/qwen3-reranker-8b"),
    ("deepinfra", "qwen/qwen3-reranker-4b"),
    ("deepinfra", "nvidia/nemotron-3.5-rerank-8b-bf16"),
    ("deepinfra", "nvidia/llama-nemotron-rerank-vl-1b-v2"),
    ("fal", "black-forest-labs/flux-1-dev"),
    ("fal", "black-forest-labs/flux-2-dev"),
    ("fal", "black-forest-labs/flux-1-krea-dev"),
    ("fal", "krea/krea-3"),
    ("fal", "qwen/qwen-image"),
    ("fal", "qwen/qwen-image-2512"),
    ("fal", "tongyi-mai/z-image-turbo"),
    ("fal", "fal/flux-2-flash"),
    ("fal", "fal/flux-2-turbo"),
    ("fal", "krea/krea-2-turbo"),
    ("fal", "black-forest-labs/flux-2-klein-4b-base"),
    ("fal", "black-forest-labs/flux-2-klein-9b-base"),
    ("fal", "fal/flux-1-srpo"),
    ("fal", "ideogram/ideogram-v4"),
    ("fal", "ideogram/ideogram-v4-fast"),
    ("fal", "ideogram/ideogram-v4-instant"),
    ("fal", "tongyi-mai/z-image-turbo-tiling"),
    ("fal", "black-forest-labs/flux-1.1-pro"),
    ("fal", "black-forest-labs/flux-1-kontext-pro"),
    ("fal", "black-forest-labs/flux-1-kontext-max"),
    ("deepinfra", "hexgrad/kokoro-82m"),
    ("deepinfra", "canopylabs/orpheus-3b-0.1-ft"),
    ("deepinfra", "sesame/csm-1b"),
    ("deepinfra", "inworld-ai/realtime-tts-2"),
    ("deepinfra", "resembleai/chatterbox-turbo"),
    ("deepinfra", "resembleai/chatterbox-multilingual"),
    ("deepinfra", "mistralai/voxtral-small-24b-2507"),
    ("deepinfra", "nace-ai/drex-max-v2"),
    ("deepinfra", "nvidia/nemotron-3.5-decision-8b"),
    ("deepinfra", "nvidia/nemotron-3.5-asr-streaming-multilingual-0.6b"),
    ("deepinfra", "qwen/qwen3-asr-0.6b"),
    ("together", "nvidia/parakeet-tdt-0.6b-v3"),
    ("openai", "openai/gpt-transcribe"),
    ("elevenlabs", "elevenlabs/scribe-v2"),
    ("elevenlabs", "elevenlabs/scribe-v2-medical"),
    ("deepinfra", "qwen/qwen3-asr-1.7b"),
    ("deepinfra", "nvidia/nemotron-3.5-transcribe"),
    ("bfl", "black-forest-labs/flux-3-image-klein"),
    ("bfl", "black-forest-labs/flux-3-image"),
    ("bfl", "black-forest-labs/flux-3-1-image"),
    ("krea", "krea/krea-2-large"),
    ("krea", "krea/krea-2-medium-turbo"),
    ("recraft", "recraft/recraft-v4.1-flash-v2"),
    ("byteplus", "bytedance-seed/seedream-4.5"),
    ("byteplus", "bytedance-seed/seedream-5-0-flash"),
    ("byteplus", "bytedance-seed/seedream-5-0-pro"),
    ("perceptron-inc", "perceptron/perceptron-mk1.5"),
    ("baseten", "decision-models/baseten-bison-latest"),
    ("baseten", "decision-models/baseten-groundhog-latest"),
    ("baseten", "decision-models/baseten-joey-2b-latest"),
])
@pytest.mark.parametrize("region,listed,authorized", [
    ("us-central1", True, True), ("us-east4", True, True),
    ("us-west1", True, True), ("europe-west4", True, True),
    ("southamerica-east1", True, False),  # Control plane only.
    ("aws-eu-west-1", False, False), ("azure-uaenorth", False, False), ("", False, False),
])
def test_exact_native_routes_require_a_qualified_gateway(monkeypatch, provider, model, region, listed, authorized):
    monkeypatch.setenv("TR_ENVIRONMENT", "production")
    monkeypatch.delenv("TR_PRIMARY_REGION", raising=False)
    monkeypatch.setenv("TR_SERVING_REGION", region)
    if (provider, model) in _RETIRES_AT:
        pin_request_clock_before(monkeypatch, _RETIRES_AT[provider, model])
    origins = {
        "inworld-ai/realtime-tts-2": "inworld-ai/realtime-tts-2",
        "resembleai/chatterbox-turbo": "ResembleAI/chatterbox-turbo",
        "resembleai/chatterbox-multilingual": "ResembleAI/chatterbox-multilingual",
        "mistralai/voxtral-small-24b-2507": "mistralai/Voxtral-Small-24B-2507",
        "nace-ai/drex-max-v2": "nace-ai/drex-max-v2",
        "nvidia/nemotron-3.5-decision-8b": "nvidia/NVIDIA-Nemotron-3.5-Decision-8B-NVFP4",
        "hexgrad/kokoro-82m": "hexgrad/Kokoro-82M",
        "sesame/csm-1b": "sesame/csm-1b",
        "canopylabs/orpheus-3b-0.1-ft": "canopylabs/orpheus-3b-0.1-ft",
        "qwen/qwen3-reranker-4b": "Qwen/Qwen3-Reranker-4B",
        "nvidia/nemotron-3.5-rerank-8b-bf16": "nvidia/Nemotron-3.5-Rerank-8B-BF16",
        "nvidia/llama-nemotron-rerank-vl-1b-v2": "nvidia/llama-nemotron-rerank-vl-1b-v2",
        "black-forest-labs/flux-1-dev": "fal-ai/flux/dev",
        "black-forest-labs/flux-2-dev": "fal-ai/flux-2",
        "black-forest-labs/flux-1-krea-dev": "fal-ai/flux/krea",
        "krea/krea-3": "krea/v3/text-to-image",
        "qwen/qwen-image": "fal-ai/qwen-image",
        "qwen/qwen-image-2512": "fal-ai/qwen-image-2512",
        "tongyi-mai/z-image-turbo": "fal-ai/z-image/turbo",
        "fal/flux-2-flash": "fal-ai/flux-2/flash",
        "fal/flux-2-turbo": "fal-ai/flux-2/turbo",
        "krea/krea-2-turbo": "fal-ai/krea-2/turbo",
        "black-forest-labs/flux-2-klein-4b-base": "fal-ai/flux-2/klein/4b/base",
        "black-forest-labs/flux-2-klein-9b-base": "fal-ai/flux-2/klein/9b/base",
        "fal/flux-1-srpo": "fal-ai/flux-1/srpo",
        "ideogram/ideogram-v4": "ideogram/v4",
        "ideogram/ideogram-v4-fast": "ideogram/v4/fast",
        "ideogram/ideogram-v4-instant": "ideogram/v4/instant",
        "tongyi-mai/z-image-turbo-tiling": "fal-ai/z-image/turbo/tiling",
        "black-forest-labs/flux-1.1-pro": "fal-ai/flux-pro/v1.1",
        "black-forest-labs/flux-1-kontext-pro": "fal-ai/flux-pro/kontext/text-to-image",
        "black-forest-labs/flux-1-kontext-max": "fal-ai/flux-pro/kontext/max/text-to-image",
        "google/gemini-nano-banana-3": "gemini-nano-banana-3",
        "fish-audio/s2-pro": "s2-pro",
        "fish-audio/s2.1-pro": "s2.1-pro",
        "fish-audio/s3-pro": "s3-pro",
        "fish-audio/drama-3": "drama-3",
        "google/gemini-2.5-flash-tts": "gemini-2.5-flash-preview-tts",
        "google/gemini-2.5-pro-tts": "gemini-2.5-pro-preview-tts",
        "google/gemini-3.1-flash-tts-preview": "gemini-3.1-flash-tts-preview",
        "google/gemini-3.1-flash-lite-image": "gemini-3.1-flash-lite-image",
        "google/gemini-3-pro-image": "gemini-3-pro-image",
        "microsoft/microsoft-decision-1.1": "tr-decision-1-1",
        "tencent/hy-image-v3.5-preview": "hy-image-v3.5-preview",
        "tencent/hy-image-v3.5": "hy-image-v3.5",
        "tencent/seedream-image-v5.0-flash": "seedream-image-v5.0-flash",
        "tencent/seedream-image-v5.5": "seedream-image-v5.5",
        "nace-ai/drex-max": "nace-ai/drex-max",
        "nace-ai/drex-max-finance": "nace-ai/drex-max-finance",
        "jaredpalmer/kev-4b": "Kev-4B",
        "subquadratic/subq-snap-1.3": "subq-snap-1.3",
        "upstage/solar-decide": "solar-decide",
        "upstage/solar-decide-flash": "solar-decide-flash",
        "tinfoil/decision-small": "decision-small",
        "tinfoil/decision-medium": "decision-medium",
        "tinfoil/decision-large": "decision-large",
        **{mid: spec[0] for mid, spec in ALIBABA_IMAGES.items()},
        **ATLAS_IMAGES,
        "bytedance-seed/seedream-4.5": "seedream-4-5-251128",
        "bytedance-seed/seedream-5-0-flash": "dola-seedream-5-0-flash-260915",
        "bytedance-seed/seedream-5-0-pro": "dola-seedream-5-0-pro-260628",
        "krea/krea-2-large": "krea/krea-2/large",
        "krea/krea-2-medium-turbo": "krea/krea-2/medium-turbo",
        "recraft/recraft-v4.1-flash-v2": "recraftv4_1_flash_v2",
    }
    ep = serve_on_fixture_route(monkeypatch, model, provider, author=model.split("/", 1)[0], upstream_id=origins.get(model))
    endpoints = {ep.id: ep}
    apply_gateway_admission_holds({}, endpoints)
    assert (ep.id in endpoints) is listed
    assert provider_model_available_from_gateway_region(provider, model, region) is authorized
    if model in origins:
        for overrides in ({"upstream_id": "wrong-model"}, {"usage_type": "BYOK"}):
            wrong = replace(ep, **overrides)
            invalid = {wrong.id: wrong}
            apply_gateway_admission_holds({}, invalid)
            assert not invalid
