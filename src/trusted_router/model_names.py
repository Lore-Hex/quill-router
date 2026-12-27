"""Clean display names for provider-manifest models.

Standard-library only so any module can use it without importing catalog state.
"""

from __future__ import annotations

import re
from functools import lru_cache

# Shared with standard_models.py so cleaning can never drop a refusal-removal flag.
REFUSALS_REMOVED = re.compile(
    r"uncensor|decensor|unfilter|ablit|oblit|heretic|derestrict|unrestrict|amoral|jailb(?:reak|roken)|nsfw",
    re.IGNORECASE,
)

# Lower-case tokens whose standard spelling is not simple title case.
_CLEAN_WORD_SPELLING: dict[str, str] = {
    "abliterated/uncensored": "Abliterated/Uncensored",
    "agentlm": "AgentLM",
    "ai": "AI",
    "api": "API",
    "asr": "ASR",
    "bge": "BGE",
    "clip": "CLIP",
    "csm": "CSM",
    "deepseek": "DeepSeek",
    "dpo": "DPO",
    "embeddinggemma": "EmbeddingGemma",
    "en": "EN",
    "ft": "FT",
    "glm": "GLM",
    "glm5.3": "GLM 5.3",
    "gpt": "GPT",
    "gte": "GTE",
    "hf": "HF",
    "icl": "ICL",
    "it": "IT",
    "lfm2.5": "LFM2.5",
    "lfm3": "LFM3",
    "lora": "LoRA",
    "mimo": "MiMo",
    "minimax": "MiniMax",
    "moe": "MoE",
    "mpnet": "MPNet",
    "ocr": "OCR",
    "orm": "ORM",
    "oss": "OSS",
    "phonellm": "PhoneLLM",
    "ppo": "PPO",
    "qa": "QA",
    "r7b": "R7B",
    "rl": "RL",
    "sft": "SFT",
    "sql": "SQL",
    "text2vec": "Text2Vec",
    "tts": "TTS",
    "uf": "UF",
    "vit": "ViT",
    "vl": "VL",
    "webrl": "WebRL",
    "xs": "XS",
}

# Reviewed exceptions keyed by (model_id, raw) so a changed upstream name
# falls back to the general rules instead of keeping a stale override.
_CLEAN_NAME_EXCEPTIONS: dict[tuple[str, str], str] = {
    ("bsc-lt/alia-40b-instruct-2601", "alia-salamandra:40b"): "Alia Salamandra 40B Instruct 2601",
    # BytePlus drops the checkpoint date in raw display_name, colliding across checkpoints.
    ("bytedance/seed-2-0-code-preview-260328", "seed-2-0-code"): "Seed 2.0 Code Preview (260328)",
    ("bytedance/seed-2-0-lite-260228", "seed-2-0-lite"): "Seed 2.0 Lite (260228)",
    ("bytedance/seed-2-0-lite-260428", "seed-2-0-lite"): "Seed 2.0 Lite (260428)",
    ("bytedance/seed-2-0-mini-260215", "seed-2-0-mini"): "Seed 2.0 Mini (260215)",
    ("bytedance/seed-2-0-mini-260428", "seed-2-0-mini"): "Seed 2.0 Mini (260428)",
    ("bytedance/seed-2-0-pro-260328", "seed-2-0-pro"): "Seed 2.0 Pro (260328)",
    (
        "dealignai/deepseek-v4.1-flash-1214-uncensored",
        "dealignai/DeepSeek-V4.1-Flash-1214-UNCENSORED",
    ): "DeepSeek V4.1 Flash 1214 Uncensored (DealignAI)",
    ("deepseek/deepseek-v4.1-flash-1214-ultra", "DeepSeek-V4.1-Flash-ultra"): (
        "DeepSeek V4.1 Flash 1214 Ultra"
    ),
    ("deepseek/deepseek-v4.1-flash-1214-ultra-chat", "DeepSeek-V4.1-Flash-ultra-chat"): (
        "DeepSeek V4.1 Flash 1214 Ultra Chat"
    ),
    ("meta/muse-glimmer-1.5-30b", "meta/Muse-Glimmer-1.5-30B"): "Muse Glimmer 1.5 30B (Chutes)",
    ("nvidia/nemotron-3-nano-30b-a3b", "nemotron-nano-3-30b"): "Nemotron 3 Nano 30B A3B",
    ("nvidia/nemotron-3_5-lightning", "Nemotron-3.5-Lightning"): "Nemotron 3.5 Lightning (Nebius)",
    # OpenAI writes this product name with a hyphen.
    ("openai/gpt-transcribe", "GPT-Transcribe"): "GPT-Transcribe",
    ("reflection/beam-1.0", "Beam"): "Beam 1.0",
    ("swiss-ai/apertus-70b-instruct", "apertus-70b"): "Apertus 70B Instruct",
    # Authored directly as display names in scripts/pricing/providers/tencent.py.
    ("tencent/hy-image-v3.5", "Hy-Image-3.5"): "Hy-Image-3.5",
    ("tencent/hy-image-v3.5-preview", "Hy-Image-3.5-preview"): "Hy-Image-3.5-preview",
    ("undi95/remm-slerp-l2-13b", "ReMM-SLerp"): "ReMM SLerp L2 13B",
    ("z-ai/glm-4.7-fp8", "Proxy: zai-org/GLM-4.7"): "GLM 4.7 FP8",
}

# Resellers that publish another lab's models under their own author prefix.
# Bracket the reseller so the cleaned name stays distinct from the upstream model.
_RESELLER_AUTHOR_LABELS: dict[str, str] = {
    "coralbricks": "Coral Bricks",
    "regolo": "Regolo",
}

_SIZE_OR_FORMAT = re.compile(
    r"^(?:[ae]?\d+(?:\.\d+)?[bkm]|\d+e|(?:nv)?fp\d+|int\d+|bf\d+)$",
    re.IGNORECASE,
)
# Only months 01-12 count as MM-YYYY, so version-checkpoint tails like 20-0309 do not match.
_TRAILING_DATE = re.compile(
    r"[-_ ](\d{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])|(?:0[1-9]|1[0-2])-\d{4})$"
)
_V_MAJOR = re.compile(r"^v\d+$", re.IGNORECASE)
_VERSION_WORD = re.compile(r"^v\d+(?:\.\d+)*$", re.IGNORECASE)
_GPT_VERSION = re.compile(r"^\d+(?:\.\d+)*o?$", re.IGNORECASE)
_ABLITERATED_LABEL = re.compile(r"(abliterated)/(uncensored)", re.IGNORECASE)


def _has_alnum(text: str) -> bool:
    return any(ch.isalnum() for ch in text)


def _refusal_markers(name: str) -> set[str]:
    return {marker.lower() for marker in REFUSALS_REMOVED.findall(name)}


def _format_slug(source: str) -> str:
    text = source.removeprefix("Proxy: ")
    # Abliterated/Uncensored is a label, not a path separator.
    text = _ABLITERATED_LABEL.sub(lambda match: f"{match.group(1)}\x00{match.group(2)}", text)
    text = text.rsplit("/", 1)[-1].replace("\x00", "/")
    date_suffix = ""
    if (match := _TRAILING_DATE.search(text)) and _has_alnum(text[: match.start()]):
        date_suffix = f" ({match.group(1)})"
        text = text[: match.start()]
    tokens = [token for token in re.split(r"[-_ :]+", text) if token]
    merged: list[str] = []
    index = 0
    while index < len(tokens):
        # Rejoin hyphenated version pairs like 2-0, 4-20, or v4-1, but never dates.
        if (
            index + 1 < len(tokens)
            and tokens[index + 1].isdigit()
            and len(tokens[index + 1]) <= 2
            and (
                (
                    tokens[index].isdigit()
                    and len(tokens[index]) <= 2
                    and not (merged and merged[-1].isdigit() and len(merged[-1]) == 4)
                )
                or _V_MAJOR.match(tokens[index]) is not None
            )
        ):
            merged.append(f"{tokens[index]}.{tokens[index + 1]}")
            index += 2
        else:
            merged.append(tokens[index])
            index += 1
    words: list[str] = []
    for position, token in enumerate(merged):
        lowered = token.lower()
        if _SIZE_OR_FORMAT.match(token):
            words.append(token.upper())
        elif _VERSION_WORD.match(token):
            words.append(f"V{token[1:]}" if position == 1 else token)
        elif any(ch.isupper() for ch in token):
            words.append(token)
        elif lowered in _CLEAN_WORD_SPELLING:
            words.append(_CLEAN_WORD_SPELLING[lowered])
        else:
            words.append(token[:1].upper() + token[1:])
    joined: list[str] = []
    index = 0
    while index < len(words):
        if words[index] == "GPT" and index + 1 < len(words) and _GPT_VERSION.match(words[index + 1]):
            joined.append(f"GPT-{words[index + 1]}")
            index += 2
        else:
            joined.append(words[index])
            index += 1
    return " ".join(joined) + date_suffix


def _clean_model_name(model_id: str, raw: str) -> str:
    if " " in raw and not raw.islower() and not raw.startswith("Proxy: ") and _has_alnum(raw):
        return raw
    if exception := _CLEAN_NAME_EXCEPTIONS.get((model_id, raw)):
        return exception
    cleaned = _format_slug(raw)
    if not _has_alnum(cleaned):
        # Fall back to the model id's slug so blank or punctuation-only raw names never stay empty.
        cleaned = _format_slug(model_id.rsplit("/", 1)[-1])
    if not _has_alnum(cleaned):
        cleaned = model_id.rsplit("/", 1)[-1] or model_id
    author = model_id.partition("/")[0].lower()
    if label := _RESELLER_AUTHOR_LABELS.get(author):
        cleaned = f"{cleaned} ({label})"
    return cleaned


@lru_cache(maxsize=8192)
def clean_model_name(model_id: str, raw: str) -> str:
    """Turn a provider's raw model id into a readable display name.

    Human-written names (anything with a space that is neither all lower case
    nor a `Proxy: ` placeholder) are returned byte for byte.
    """
    cleaned = _clean_model_name(model_id, raw)
    # Every low-refusal or NSFW marker must survive, whether it stood before a `/` or an
    # exception replaced the name.
    return cleaned if _refusal_markers(raw) <= _refusal_markers(cleaned) else raw
