"""Reviewed gateway rollout limits, independent of the runtime and hourly manifests.

Keep this test reference explicit: a new adapter needs review even if its
first priced row has not been discovered yet. Maple and Bedrock have their
own per-workload rules.
"""

_GCP = frozenset({"us-central1", "us-east4", "us-west1", "europe-west4"})
PROVIDER_REGIONS = dict.fromkeys(("doubleword", "juice", "lyber"), _GCP)
PROVIDER_REGIONS["confidential-ai"] = frozenset()
_GCP_ROUTES = {
    ("atlas-cloud", "midjourney/niji-8"),
    ("atlas-cloud", "midjourney/v8.1"),
    ("atlas-cloud", "midjourney/v8.2"),
    ("alibaba", "qwen/qwen-image-2.1-pro"),
    ("alibaba", "qwen/qwen-image-2.1-turbo"),
    ("alibaba", "qwen/qwen-image-3"),
    ("alibaba", "qwen/qwen-image-3-pro"),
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
    ("cloudflare-workers-ai", "cloudflare/clef"),
    ("cloudflare-workers-ai", "cloudflare/clef-2"),
    ("cloudflare-workers-ai", "cloudflare/clef-omni"),
    ("cohere", "cohere/command-r-08-2024"),
    ("cohere", "cohere/command-r-plus-08-2024"),
    ("cohere", "cohere/command-r7b-12-2024"),
    ("deepinfra", "canopylabs/orpheus-3b-0.1-ft"),
    ("deepinfra", "hexgrad/kokoro-82m"),
    ("deepinfra", "nace-ai/drex-max"),
    ("deepinfra", "nace-ai/drex-max-finance"),
    ("deepinfra", "nvidia/nemotron-3.5-asr-streaming-multilingual-0.6b"),
    ("deepinfra", "nvidia/nemotron-3.5-transcribe"),
    ("deepinfra", "qwen/qwen3-asr-0.6b"),
    ("deepinfra", "qwen/qwen3-asr-1.7b"),
    ("deepinfra", "qwen/qwen3-reranker-0.6b"),
    ("deepinfra", "qwen/qwen3-reranker-8b"),
    ("deepinfra", "sesame/csm-1b"),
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
    ("near-ai", "z-ai/glm-5.3-flash"),
    ("openai", "openai/gpt-image-2.6-flare"),
    ("openai", "openai/gpt-image-2.6-sunburst"),
    ("openai", "openai/gpt-transcribe"),
    ("perceptron-inc", "perceptron/perceptron-mk1.5"),
    ("recraft", "recraft/recraft-v4.1-flash-v2"),
    ("regolo", "cloudflare/clef-flash"),
    ("scaledown", "scaledown/toolcall"),
    ("siliconflow", "jaredpalmer/kev-4b"),
    ("tencent", "tencent/hy-image-v3.5-preview"),
    ("tinfoil", "qwen/qwen3-embedding-0.6b-tinfoil"),
    ("tinfoil", "thinkingmachines/inkling-2-small"),
    ("together", "nvidia/parakeet-tdt-0.6b-v3"),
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


def requires_explicit_origin(provider: str, model: str) -> bool:
    return (
        provider in {"amazon-bedrock", "maple"}
        or provider in PROVIDER_REGIONS
        or (provider, model) in MODEL_REGIONS
    )
