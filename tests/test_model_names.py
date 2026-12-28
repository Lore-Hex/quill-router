"""Clean display names for provider-manifest models without losing identity or safety flags."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import replace

import pytest

from trusted_router import dashboard, model_names
from trusted_router.catalog import MODELS
from trusted_router.catalog_aliases import model_display_name
from trusted_router.model_names import clean_model_name
from trusted_router.routes.catalog import public_model_shapes


@pytest.mark.parametrize(
    ("model_id", "raw", "expected"),
    [
        # Rule 1: human-written names (spaced, mixed-case, non-Proxy) stay byte-for-byte identical.
        ("openai/gpt-5.2", "OpenAI: GPT-5.2", "OpenAI: GPT-5.2"),
        ("openai/gpt-oss-120b", "OpenAI: gpt-oss-120b", "OpenAI: gpt-oss-120b"),
        ("fortanix/glm-5.3-flash", "GLM 5.3 Flash (Fortanix)", "GLM 5.3 Flash (Fortanix)"),
        # Rule 1 exceptions: all-lowercase spaced names and `Proxy: ` placeholders are cleaned.
        ("google/gemma-2-2b-it", "gemma 2 2b it", "Gemma 2 2B IT"),
        ("z-ai/glm-4.7-fp8", "Proxy: zai-org/GLM-4.7", "GLM 4.7 FP8"),
        ("z-ai/glm-4.7-fp8", "Proxy: zai-org/GLM-4.7-Uncensored", "GLM 4.7 Uncensored"),
        ("example/demo-7b", "Proxy: vendor/demo-7b", "Demo 7B"),
        # Safety: refusal-removal markers must never disappear, even before a `/`.
        ("example/qwen-3-6-plus", "Uncensored/Qwen-3-6-Plus", "Uncensored/Qwen-3-6-Plus"),
        ("example/model-7b", "NSFW/Model-7B", "NSFW/Model-7B"),
        ("example/model-7b", "NSFW/model-7b-uncensored", "NSFW/model-7b-uncensored"),
        # Empty or punctuation-only raw names fall back to cleaning the model id's slug.
        ("example/demo-7b", "", "Demo 7B"),
        ("example/demo-7b", "---", "Demo 7B"),
        ("example/demo-7b", "vendor/", "Demo 7B"),
        ("example/demo-7b", "   ", "Demo 7B"),
        # Rule 2: drop everything up to the last `/`, never splitting Abliterated/Uncensored.
        ("qwen/qwen2.5-7b-instruct", "Qwen/Qwen2.5-7B-Instruct", "Qwen2.5 7B Instruct"),
        (
            "meta-llama/llama-3.2-11b-vision-instruct",
            "@cf/meta/llama-3.2-11b-vision-instruct",
            "Llama 3.2 11B Vision Instruct",
        ),
        (
            "deepseek/deepseek-v4-pro-0813-p",
            "deepseek/deepseek-v4-pro-0813-p",
            "DeepSeek V4 Pro 0813 P",
        ),
        (
            "huihui-ai/huihui-qwen3.8-27b-abliterated",
            "huihui-ai/Huihui-Qwen3.8-27B-Abliterated/Uncensored",
            "Huihui Qwen3.8 27B Abliterated/Uncensored",
        ),
        # Rule 3: GPT-version hyphens, trailing dates (month 01-12 only), hyphenated version dots.
        ("openai/gpt-5-mini", "gpt-5-mini", "GPT-5 Mini"),
        ("example/text-to-sql", "text-to-sql", "Text To SQL"),
        ("openai/gpt-5-search-api", "gpt-5-search-api", "GPT-5 Search API"),
        ("openai/gpt-5.2-2025-12-11", "gpt-5.2-2025-12-11", "GPT-5.2 (2025-12-11)"),
        ("cohere/command-r-plus-08-2024", "command-r-plus-08-2024", "Command R Plus (08-2024)"),
        ("cohere/command-r7b-12-2024", "command-r7b-12-2024", "Command R7B (12-2024)"),
        ("x-ai/grok-4.20", "grok-4-20-0309", "Grok 4.20 0309"),
        ("deepseek/deepseek-v4-1-flash-1017", "deepseek-v4-1-flash-1017", "DeepSeek V4.1 Flash 1017"),
        ("example/seed-2-0-pro", "seed-2-0-pro", "Seed 2.0 Pro"),
        ("meta-llama/llama-3.1-8b", "llama-3-1-8b", "Llama 3.1 8B"),
        ("x-ai/grok-4.20-non-reasoning", "grok-4-20-non-reasoning", "Grok 4.20 Non Reasoning"),
        ("upstage/solar-mini-4-5", "solar-mini-4-5", "Solar Mini 4.5"),
        ("upstage/solar-mini-4-5-261203", "solar-mini-4-5-261203", "Solar Mini 4.5 261203"),
        ("mistralai/ministral-3-3b-instruct", "ministral-3-3b-instruct", "Ministral 3 3B Instruct"),
        # Rule 4: preserve uppercase words except sizes; formats, spelling table, version casing.
        ("qwen/qwen2.5-0.5b", "Qwen/Qwen2.5-0.5b", "Qwen2.5 0.5B"),
        ("google/gemma-4-e2b-it", "google/gemma-4-E2B-it", "Gemma 4 E2B IT"),
        ("google/gemma-4-31b-it-nvfp4", "nvidia/Gemma-4-31B-IT-NVFP4", "Gemma 4 31B IT NVFP4"),
        (
            "nvidia/nemotron-3.5-embed-1b-bf16",
            "Nemotron-3.5-Embed-1B-BF16",
            "Nemotron 3.5 Embed 1B BF16",
        ),
        (
            "nvidia/llama-3.1-nemotron-8b-ultralong-1m-instruct",
            "nvidia/Llama-3.1-Nemotron-8B-UltraLong-1M-Instruct",
            "Llama 3.1 Nemotron 8B UltraLong 1M Instruct",
        ),
        (
            "microsoft/phi-3-mini-4k-instruct",
            "microsoft/Phi-3-mini-4k-instruct",
            "Phi 3 Mini 4K Instruct",
        ),
        ("openai/gpt-oss-120b-ultra", "openai/gpt-oss-120b-Ultra", "GPT OSS 120B Ultra"),
        (
            "allenai/tulu-v2.5-dpo-13b-uf-mean",
            "allenai/tulu-v2.5-dpo-13b-uf-mean",
            "Tulu V2.5 DPO 13B UF Mean",
        ),
        (
            "allenai/tulu-v2.5-ppo-13b-uf-mean",
            "allenai/tulu-v2.5-ppo-13b-uf-mean",
            "Tulu V2.5 PPO 13B UF Mean",
        ),
        (
            "codellama/codellama-13b-instruct-hf",
            "codellama/CodeLlama-13b-Instruct-hf",
            "CodeLlama 13B Instruct HF",
        ),
        ("liquid/lfm2.5-24b-a2b", "lfm2.5-24b-a2b", "LFM2.5 24B A2B"),
        ("liquid/lfm3-vl-2b", "lfm3-vl-2b", "LFM3 VL 2B"),
        ("minimax/minimax-m2.1", "minimax-m2.1", "MiniMax M2.1"),
        ("xiaomi/mimo-v2.6-flash-rl", "XiaomiMiMo/MiMo-V2.6-Flash-RL", "MiMo V2.6 Flash RL"),
        ("baai/bge-m3-multi-8k", "bge-m3-multi-8k", "BGE M3 Multi 8K"),
        ("sentence-transformers/clip-vit-b-32", "clip-ViT-B-32", "CLIP ViT B 32"),
        ("morph/morph-v3-fast", "morph-v3-fast", "Morph V3 Fast"),
        (
            "mistralai/mistral-7b-instruct-v0.1",
            "mistralai/Mistral-7B-Instruct-v0.1",
            "Mistral 7B Instruct v0.1",
        ),
        # Rule 5: reviewed (model_id, raw) exceptions and reseller author brackets.
        (
            "coralbricks/deepseek-v4.1-flash",
            "deepseek-v4.1-flash",
            "DeepSeek V4.1 Flash (Coral Bricks)",
        ),
        ("regolo/glm5.3", "glm5.3", "GLM 5.3 (Regolo)"),
        (
            "bytedance/seed-2-0-pro-260328",
            "seed-2-0-pro",
            "Seed 2.0 Pro (260328)",
        ),
        (
            "bytedance/seed-2-0-code-preview-260328",
            "seed-2-0-code",
            "Seed 2.0 Code Preview (260328)",
        ),
        (
            "bytedance/seed-2-0-lite-260428",
            "seed-2-0-lite",
            "Seed 2.0 Lite (260428)",
        ),
        (
            "bytedance/seed-2-0-lite-260228",
            "seed-2-0-lite",
            "Seed 2.0 Lite (260228)",
        ),
        (
            "bytedance/seed-2-0-mini-260428",
            "seed-2-0-mini",
            "Seed 2.0 Mini (260428)",
        ),
        (
            "bytedance/seed-2-0-mini-260215",
            "seed-2-0-mini",
            "Seed 2.0 Mini (260215)",
        ),
        # When an upstream host changes its raw name, the general rules apply again.
        (
            "bytedance/seed-2-0-pro-260328",
            "seed-2-0-pro-v2",
            "Seed 2.0 Pro v2",
        ),
        # Authored directly as display names in scripts/pricing/providers/tencent.py.
        ("tencent/hy-image-v3.5", "Hy-Image-3.5", "Hy-Image-3.5"),
        ("openai/gpt-transcribe", "GPT-Transcribe", "GPT-Transcribe"),
        ("tencent/hy-image-v3.5-preview", "Hy-Image-3.5-preview", "Hy-Image-3.5-preview"),
        (
            "dealignai/deepseek-v4.1-flash-1214-uncensored",
            "dealignai/DeepSeek-V4.1-Flash-1214-UNCENSORED",
            "DeepSeek V4.1 Flash 1214 Uncensored (DealignAI)",
        ),
        (
            "nvidia/nemotron-3_5-lightning",
            "Nemotron-3.5-Lightning",
            "Nemotron 3.5 Lightning (Nebius)",
        ),
        (
            "meta/muse-glimmer-1.5-30b",
            "meta/Muse-Glimmer-1.5-30B",
            "Muse Glimmer 1.5 30B (Chutes)",
        ),
        (
            "deepseek/deepseek-v4.1-flash-1214-ultra",
            "DeepSeek-V4.1-Flash-ultra",
            "DeepSeek V4.1 Flash 1214 Ultra",
        ),
    ],
)
def test_clean_model_name_rules(model_id: str, raw: str, expected: str) -> None:
    assert clean_model_name(model_id, raw) == expected


def test_exception_cannot_drop_refusal_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    key = ("example/guarded-7b", "example/guarded-7b-uncensored")
    monkeypatch.setitem(model_names._CLEAN_NAME_EXCEPTIONS, key, "Guarded 7B")
    clean_model_name.cache_clear()
    try:
        assert clean_model_name(*key) == key[1]
    finally:
        clean_model_name.cache_clear()


def _normalized_raw_key(name: str) -> str:
    return (name.split(": ", 1)[1] if ": " in name else name).casefold()


def _duplicate_pairs(
    names_by_id: dict[str, str],
    key_fn,
) -> set[tuple[str, str]]:
    grouped: dict[str, list[str]] = defaultdict(list)
    for model_id, name in names_by_id.items():
        grouped[key_fn(name)].append(model_id)
    pairs: set[tuple[str, str]] = set()
    for ids in grouped.values():
        if len(ids) > 1:
            ordered = sorted(ids)
            for i, left in enumerate(ordered):
                for right in ordered[i + 1 :]:
                    pairs.add((left, right))
    return pairs


# No test here is marked live_catalog: a cosmetic slip in a new row must not
# hold back the hourly price refresh.
def test_public_names_have_alnum_and_no_raw_ids_slashes_or_all_lowercase() -> None:
    shapes = public_model_shapes()
    assert shapes
    for row in shapes:
        model_id = str(row["id"])
        name = str(row["name"])
        slug = model_id.rsplit("/", 1)[-1]
        assert any(ch.isalnum() for ch in name), (model_id, name)
        assert "/" not in name.replace("Abliterated/Uncensored", ""), (model_id, name)
        assert name != model_id and name != slug, (model_id, name)
        assert not name.islower(), (model_id, name)


def test_no_new_duplicate_display_names_across_all_models() -> None:
    raw_names = {model_id: model.name for model_id, model in MODELS.items()}
    display_names = {model_id: model_display_name(model) for model_id, model in MODELS.items()}

    raw_dupes = _duplicate_pairs(raw_names, _normalized_raw_key)
    new_all_dupes = _duplicate_pairs(display_names, str.casefold) - raw_dupes
    assert not new_all_dupes, [
        (left, right, raw_names[left], raw_names[right], display_names[left])
        for left, right in sorted(new_all_dupes)
    ]

    listed_ids = [str(row["id"]) for row in public_model_shapes()]
    listed_raw = {model_id: raw_names[model_id] for model_id in listed_ids}
    listed_display = {model_id: display_names[model_id] for model_id in listed_ids}
    new_listed_dupes = _duplicate_pairs(listed_display, _normalized_raw_key) - _duplicate_pairs(
        listed_raw, _normalized_raw_key
    )
    assert not new_listed_dupes, [
        (left, right, listed_display[left], listed_display[right])
        for left, right in sorted(new_listed_dupes)
    ]


def test_refusal_markers_survive_display_cleaning_for_every_model() -> None:
    dropped = [
        (model_id, model.name, model_display_name(model))
        for model_id, model in MODELS.items()
        if not model_names._refusal_markers(model.name)
        <= model_names._refusal_markers(model_display_name(model))
    ]
    assert not dropped, dropped


def test_model_name_is_untouched_while_public_shape_shows_clean_name() -> None:
    model_id = "qwen/qwen2.5-7b-instruct"
    assert MODELS[model_id].name == "Qwen/Qwen2.5-7B-Instruct"
    shape = next(row for row in public_model_shapes() if row["id"] == model_id)
    assert shape["name"] == "Qwen2.5 7B Instruct"


def test_human_written_spaced_names_stay_byte_for_byte() -> None:
    for model_id, model in MODELS.items():
        raw = model.name
        if (
            " " in raw
            and not raw.islower()
            and not raw.startswith("Proxy: ")
            and any(ch.isalnum() for ch in raw)
        ):
            assert clean_model_name(model_id, raw) == raw, (model_id, raw)


def test_comparison_headings_start_from_the_clean_name() -> None:
    template = next(iter(MODELS.values()))
    host_row = replace(template, id="z-ai/glm-4.7-fp8", name="Proxy: zai-org/GLM-4.7")
    assert dashboard._comparison_model_name(host_row) == "GLM 4.7 FP8"
    lab_row = replace(template, id="example/demo", name="Example Lab: Demo Model")
    assert dashboard._comparison_model_name(lab_row) == "Example Lab Demo Model"
    # A name that starts with its publisher does not repeat it.
    repeated = replace(template, id="example/demo", name="example: example-demo")
    assert dashboard._comparison_model_name(repeated) == "example-demo"
