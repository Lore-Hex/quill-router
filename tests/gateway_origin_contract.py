"""Reviewed gateway rollout limits, independent of the runtime and hourly manifests.

Keep this test reference explicit: a new adapter needs review even if its
first priced row has not been discovered yet. Maple and Bedrock have their
own per-workload rules.
"""

_GCP = frozenset({"us-central1", "us-east4", "us-west1", "europe-west4"})
PROVIDER_REGIONS = dict.fromkeys(
    ("doubleword", "juice", "lyber", "particle", "primalabs", "liquid", "sail-research",
     "hetzner", "lithosai", "onton", "stealth", "general-reasoning",
     "river", "subquadratic"), _GCP,
)
PROVIDER_REGIONS["confidential-ai"] = frozenset()
CREDENTIAL_REGIONS = {
    (slug, "Credits"): _GCP
    for slug in ("friendli", "phala", "inceptron", "wandb", "thinkingmachines", "chutes")
}
_GCP_ROUTES = {
    ("atlas-cloud", "midjourney/niji-8"),
    ("atlas-cloud", "midjourney/v8.1"),
    ("atlas-cloud", "midjourney/v8.2"),
    ("alibaba", "qwen/qwen-image-2.1-pro"),
    ("alibaba", "qwen/qwen-image-2.1-turbo"),
    ("alibaba", "qwen/qwen-image-3"),
    ("alibaba", "qwen/qwen-image-3-pro"),
    ("azure", "anthropic/claude-opus-5.6"),
    ("azure", "anthropic/claude-sonnet-5.6"),
    ("azure", "microsoft/microsoft-decision-1.1"),
    ("baseten", "decision-models/baseten-bison-latest"),
    ("baseten", "decision-models/baseten-elephant-9b-latest"),
    ("baseten", "decision-models/baseten-groundhog-latest"),
    ("baseten", "decision-models/baseten-joey-2b-latest"),
    ("baseten", "decision-models/baseten-mammoth-27b-latest"),
    ("bfl", "black-forest-labs/flux-3-1-image"),
    ("bfl", "black-forest-labs/flux-3-image"),
    ("bfl", "black-forest-labs/flux-3-image-klein"),
    ("byteplus", "bytedance-seed/seedream-4.5"),
    ("byteplus", "bytedance-seed/seedream-5-0-flash"),
    ("byteplus", "bytedance-seed/seedream-5-0-pro"),
    ("cloudflare-workers-ai", "cloudflare/clairic"),
    ("cloudflare-workers-ai", "cloudflare/clairic-flash"),
    ("cloudflare-workers-ai", "cloudflare/clef"),
    ("cloudflare-workers-ai", "cloudflare/clef-2"),
    ("cloudflare-workers-ai", "cloudflare/clef-omni"),
    ("cloudflare-workers-ai", "deepseek/deepseek-v4.1-flash-1017"),
    ("cohere", "cohere/command-r-08-2024"),
    ("cohere", "cohere/command-r-plus-08-2024"),
    ("cohere", "cohere/command-r7b-12-2024"),
    ("deepinfra", "canopylabs/orpheus-3b-0.1-ft"),
    ("deepinfra", "hexgrad/kokoro-82m"),
    ("deepinfra", "nace-ai/drex-max"),
    ("deepinfra", "nace-ai/drex-max-finance"),
    ("deepinfra", "nvidia/nemotron-3.5-asr-streaming-multilingual-0.6b"),
    ("deepinfra", "nvidia/nemotron-3.5-decision-8b"),
    ("deepinfra", "nvidia/nemotron-3.5-transcribe"),
    ("deepinfra", "qwen/qwen3-asr-0.6b"),
    ("deepinfra", "qwen/qwen3-asr-1.7b"),
    ("deepinfra", "qwen/qwen3-reranker-0.6b"),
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
    ("deepinfra", "sesame/csm-1b"),
    ("deepinfra", "inworld-ai/realtime-tts-2"),
    ("deepinfra", "resembleai/chatterbox-turbo"),
    ("deepinfra", "resembleai/chatterbox-multilingual"),
    ("deepinfra", "mistralai/voxtral-small-24b-2507"),
    ("deepinfra", "nace-ai/drex-max-v2"),
    ("elevenlabs", "elevenlabs/eleven-flash-v2"),
    ("elevenlabs", "elevenlabs/eleven-v3-conversational"),
    ("elevenlabs", "elevenlabs/eleven-v4"),
    ("elevenlabs", "elevenlabs/eleven-v4-turbo"),
    ("elevenlabs", "elevenlabs/scribe-v2"),
    ("elevenlabs", "elevenlabs/scribe-v2-medical"),
    ("fireworks", "fireworks/qwen3-reranker-8b"),
    ("fireworks", "fireworks/rune"),
    ("fireworks", "qwen/qwen3-embedding-8b"),
    ("fish-audio", "fish-audio/drama-3"),
    ("fish-audio", "fish-audio/s2-pro"),
    ("fish-audio", "fish-audio/s2.1-pro"),
    ("fish-audio", "fish-audio/s3-pro"),
    ("fish-audio", "fish-audio/transcribe-1-pro"),
    ("fish-audio", "fish-audio/transcribe-2-pro"),
    ("google-ai-studio", "google/gemini-2.5-flash-tts"),
    ("google-ai-studio", "google/gemini-2.5-pro-tts"),
    ("google-ai-studio", "google/gemini-3-pro-image"),
    ("google-ai-studio", "google/gemini-3.1-flash-lite-image"),
    ("google-ai-studio", "google/gemini-3.1-flash-tts-preview"),
    ("google-ai-studio", "google/gemini-3.5-transcribe"),
    ("google-ai-studio", "google/gemini-decision-1"),
    ("google-ai-studio", "google/gemini-nano-banana-3"),
    ("grok", "x-ai/grok-imagine-image-2.0"),
    ("grok", "x-ai/grok-stt-2.0"),
    ("krea", "krea/krea-2-large"),
    ("krea", "krea/krea-2-medium-turbo"),
    ("meta", "meta/muse-voice-transcribe-1.0"),
    ("minimax", "minimax/speech-2.8-hd"),
    ("minimax", "minimax/speech-2.8-turbo"),
    ("mistral", "mistralai/codestral-embed"),
    ("mistral", "mistralai/mistral-embed"),
    ("mistral", "mistralai/voxtral-mini-transcribe-3"),
    ("mistral", "mistralai/voxtral-mini-tts-3"),
    ("mistral", "mistralai/voxtral-small-transcribe-3"),
    ("near-ai", "levanto/sage2"),
    ("near-ai", "z-ai/glm-5.3-flash"),
    ("neurometric", "deepseek/deepseek-v4.1-flash-1017"),
    ("openai", "openai/gpt-image-2.6-flare"),
    ("openai", "openai/gpt-image-2.6-sunburst"),
    ("openai", "openai/gpt-transcribe"),
    ("perceptron-inc", "perceptron/perceptron-mk1.5"),
    ("phala", "qwen/qwen3-embedding-8b-phala"),
    ("recraft", "recraft/recraft-v4.1-flash-v2"),
    ("regolo", "cloudflare/clef-flash"),
    ("scaledown", "scaledown/toolcall"),
    ("siliconflow", "jaredpalmer/kev-4b"),
    ("subquadratic", "subquadratic/subq-snap-1.3"),
    ("tencent", "tencent/hy-image-v3.5-preview"),
    ("tencent", "tencent/hy-image-v3.5"),
    ("tencent", "tencent/seedream-image-v5.0-flash"),
    ("tencent", "tencent/seedream-image-v5.5"),
    ("tencent", "tencent/kinfra-text-embedding-0.6b"),
    ("tencent", "tencent/kinfra-text-embedding-4b"),
    ("tencent", "tencent/kinfra-vl-embedding-2b"),
    ("tencent", "tencent/kinfra-vl-embedding-8b"),
    ("tinfoil", "qwen/qwen3-embedding-0.6b-tinfoil"),
    ("tinfoil", "thinkingmachines/inkling-2-small"),
    ("tinfoil", "deepseek/deepseek-v4.1-flash-1214"),
    ("tinfoil", "tinfoil/decision-large"),
    ("tinfoil", "tinfoil/decision-medium"),
    ("tinfoil", "tinfoil/decision-small"),
    ("together", "nvidia/parakeet-tdt-0.6b-v3"),
    ("trustedrouter", "hixtube/peanut"),
    ("trustedrouter", "hixtube/walnut"),
    ("upstage", "upstage/solar-decide"),
    ("upstage", "upstage/solar-decide-flash"),
}
MODEL_REGIONS = {
    **dict.fromkeys(_GCP_ROUTES, _GCP),
    ("confidential-ai", "deepseek/deepseek-v4.1-flash-1017"): _GCP | frozenset({
        "aws-eu-west-1", "aws-eu-west-3", "azure-uaenorth", "azure-australiaeast",
        "eu-west-1", "eu-west-3", "uaenorth", "australiaeast",
    }),
    ("google-cloud-speech", "google/chirp-3"): _GCP - {"europe-west4"},
}


def reviewed_regions(provider: str, model: str) -> frozenset[str] | None:
    regions = MODEL_REGIONS.get((provider, model), PROVIDER_REGIONS.get(provider))
    if regions is None and provider in {"decisionmodelsio", "decisionmodelsio-eu"}:
        # Gateways outside GCP know only this provider's s1- names.
        return None if model.startswith(f"{provider}/s1-") else _GCP
    return regions


def requires_explicit_origin(provider: str, model: str, usage_type: str) -> bool:
    return (
        provider in {"amazon-bedrock", "maple"}
        or (provider, usage_type) in CREDENTIAL_REGIONS
        or reviewed_regions(provider, model) is not None
    )
