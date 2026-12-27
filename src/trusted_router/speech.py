"""Speech catalog and admission; never accepts speech text."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

from trusted_router import refreshed_data, tencent_media
from trusted_router.money import format_money_precise
from trusted_router.pricing import customer_fixed_price_microdollars
from trusted_router.provider_contracts import (
    DEEPINFRA_TTS_NATIVE,
    FISH_SPEECH,
    GEMINI_PREVIEW_SPEECH,
    MINIMAX_SPEECH_28,
)

FISH_PRICE_URL = "https://docs.fish.audio/developer-guide/models-pricing/pricing-and-rate-limits"
DRAMA_PROMO_END = datetime(2026, 12, 15, 8, tzinfo=UTC)
DRAMA_PROMO_RATE = 10_000_000


@dataclass(frozen=True)
class SpeechModel:
    id: str
    name: str
    provider: str
    upstream_id: str
    cost_microdollars_per_million_characters: int
    voices: tuple[str, ...]
    formats: tuple[str, ...]
    max_characters: int
    min_speed: float
    max_speed: float
    pricing_source: str
    input_token_cost: int = 0
    output_token_cost: int = 0
    request_cost_microdollars: int = 0
    cost_microdollars_per_million_bytes: int = 0

    @property
    def music(self) -> bool:
        return self.id == tencent_media.MUREKA

    @property
    def default_response_format(self) -> str | None:
        if self.provider == "minimax" or self.music:
            return "mp3"
        default = "wav" if self.provider in {"tinfoil", "deepinfra", "fish-audio"} else "pcm"
        return default if default in self.formats else None

    @property
    def customer_request_price(self) -> int:
        return customer_fixed_price_microdollars(self.request_cost_microdollars)

    @property
    def billing_unit(self) -> str:
        if self.cost_microdollars_per_million_bytes:
            return "input_bytes"
        return "tokens" if self.token_billed else "request" if self.request_cost_microdollars else "input_characters"

    @property
    def non_token_pricing(self) -> dict[str, str]:
        if self.request_cost_microdollars:
            return {"request": str(Decimal(self.customer_request_price) / 1_000_000)}
        unit = "input_byte" if self.cost_microdollars_per_million_bytes else "input_character"
        return {unit: str(Decimal(self.customer_rate) / 1_000_000_000_000)}

    @property
    def non_token_price_label(self) -> str:
        if self.request_cost_microdollars:
            return f"{format_money_precise(self.customer_request_price)}/request"
        unit = "UTF-8 bytes" if self.cost_microdollars_per_million_bytes else "characters"
        return f"{format_money_precise(self.customer_rate)}/M {unit}"

    @property
    def token_billed(self) -> bool:
        return self.output_token_cost > 0

    @property
    def customer_rate(self) -> int:
        if self.cost_microdollars_per_million_bytes:
            return customer_fixed_price_microdollars(self.byte_rate(datetime.now(UTC)))
        return customer_fixed_price_microdollars(self.cost_microdollars_per_million_characters)

    def byte_rate(self, now: datetime) -> int:
        if self.id == "fish-audio/drama-3" and now < DRAMA_PROMO_END:
            return DRAMA_PROMO_RATE
        return self.cost_microdollars_per_million_bytes

    def quote(self, characters: int, *, input_bytes: int | None = None) -> int:
        if type(characters) is not int or not 1 <= characters <= self.max_characters:
            raise ValueError("speech input character count is outside the model limit")
        if self.cost_microdollars_per_million_bytes:
            if type(input_bytes) is not int or not characters <= input_bytes <= 4 * characters:
                raise ValueError("speech requires a valid UTF-8 byte count")
            return (input_bytes * self.customer_rate + 999_999) // 1_000_000
        if input_bytes is not None:
            raise ValueError("speech byte usage requires a byte-billed model")
        if self.request_cost_microdollars:
            return self.customer_request_price
        return 0 if self.token_billed else (characters * self.customer_rate + 999_999) // 1_000_000


def _load_prices() -> dict[str, int]:
    snapshot = json.loads((refreshed_data.DIRECTORY / "speech_pricing.json").read_text())
    if snapshot.get("unit") != "microdollars_per_million_input_characters":
        raise ValueError("Speech pricing snapshot has the wrong unit")
    prices = snapshot["prices"]
    if not isinstance(prices, dict) or any(
        type(rate) is not int or rate <= 0 for rate in prices.values()
    ):
        raise ValueError("Speech pricing must be positive integer microdollars")
    return prices


_PRICES = _load_prices()
_SNAPSHOT = json.loads((refreshed_data.DIRECTORY / "speech_pricing.json").read_text())
_BYTE_PRICES = _SNAPSHOT["byte_prices"]
if (_SNAPSHOT.get("byte_price_unit") != "microdollars_per_million_input_bytes"
        or set(_BYTE_PRICES) != set(FISH_SPEECH)
        or any(type(v) is not int or v <= 0 for v in _BYTE_PRICES.values())):
    raise ValueError("Invalid speech byte pricing")
if _SNAPSHOT.get("request_price_unit") != "microdollars_per_request":
    raise ValueError("Speech request pricing snapshot has the wrong unit")
_REQUEST_PRICES = _SNAPSHOT["request_prices"]
if any(type(v) is not int or v <= 0 for v in _REQUEST_PRICES.values()):
    raise ValueError("Speech request pricing must be positive integer microdollars per request")
_TOKEN_PRICES = json.loads((refreshed_data.DIRECTORY / "speech_pricing.json").read_text())[
    "token_prices"
]
GEMINI_INPUT_LIMIT = 8192
GEMINI_OUTPUT_LIMIT = 16384
GEMINI_VOICES = tuple(
    "Zephyr Puck Charon Kore Fenrir Leda Orus Aoede Callirrhoe Autonoe Enceladus Iapetus Umbriel Algieba Despina Erinome Algenib Rasalgethi Laomedeia Achernar Alnilam Schedar Gacrux Pulcherrima Achird Zubenelgenubi Vindemiatrix Sadachbia Sadaltager Sulafat".split()
)
ELEVENLABS_VOICES = (
    "JBFqnCBsd6RMkjVDRZzb",  # George
    "EXAVITQu4vr4xnSDxMaL",  # Sarah
    "Xb7hH8MSUJpSbSDYk0k2",  # Alice
    "XrExE9yKIg1WjnnlVkGX",  # Matilda
    "hpp4J3VqNfWAUOO0d1Us",  # Bella
    "cgSgspJ2msm6clMCkdW9",  # Jessica
    "FGY2WhTYpPnrIDTdsKH5",  # Laura
    "pFZP5JQG7iQjIQuC4Bku",  # Lily
)
for _rates in _TOKEN_PRICES.values():
    if set(_rates) != {"input", "output"} or any(
        type(v) is not int or v <= 0 for v in _rates.values()
    ):
        raise ValueError("Speech token pricing must be positive integer microdollars")

SPEECH_MODELS = {
    spec.id: spec
    for spec in (
        SpeechModel(
            "x-ai/grok-voice-tts-1.0",
            "xAI: Grok Voice TTS 1.0",
            "grok",
            "grok-voice-tts-1.0",
            _PRICES["x-ai/grok-voice-tts-1.0"],
            ("eve", "ara", "rex", "sal", "leo"),
            ("mp3", "pcm"),
            60_000,
            0.7,
            1.5,
            "https://docs.x.ai/developers/models/text-to-speech",
        ),
        SpeechModel(
            "mistralai/voxtral-mini-tts-2603",
            "Mistral: Voxtral Mini TTS",
            "mistral",
            "voxtral-mini-tts-2603",
            _PRICES["mistralai/voxtral-mini-tts-2603"],
            ("en_paul_neutral",),
            ("mp3",),
            10_000,
            1.0,
            1.0,
            "https://docs.mistral.ai/inference/pricing",
        ),
        SpeechModel(
            "mistralai/voxtral-mini-tts-3", "Mistral: Voxtral Mini TTS 3", "mistral", "voxtral-mini-tts-3",
            _PRICES["mistralai/voxtral-mini-tts-3"], ("en_paul_neutral",), ("mp3",), 4096, 1.0, 1.0,
            "https://docs.mistral.ai/inference/pricing",
        ),
    )
}
SPEECH_MODELS[tencent_media.MUREKA] = SpeechModel(
    tencent_media.MUREKA, "Mureka Music 9.5", "tencent", "mureka-music-v9.5", 0,
    ("instrumental",), ("mp3",), 256, 1, 1,
    "https://www.tencentcloud.com/document/product/1300/85441",
    request_cost_microdollars=tencent_media.INSTRUMENTAL_MICROS,
)
for _id in sorted(MINIMAX_SPEECH_28):
    _native = _id.removeprefix("minimax/")
    SPEECH_MODELS[_id] = SpeechModel(
        _id, "MiniMax: Speech 2.8 " + _native.rsplit("-", 1)[1].upper(), "minimax", _native,
        _PRICES[_id], ("English_expressive_narrator",), ("mp3",), 256, 1, 1,
        "https://platform.minimax.io/docs/pricing/overview.md",
    )
for _id, _native in DEEPINFRA_TTS_NATIVE.items():
    SPEECH_MODELS[_id] = SpeechModel(
        _id, _native.split("/")[1], "deepinfra", _native, _PRICES[_id],
        ("default",), ("wav",), 256, 1, 1, "https://api.deepinfra.com/models/list",
    )
for _id, _native in FISH_SPEECH.items():
    SPEECH_MODELS[_id] = SpeechModel(
        _id, "Fish Audio: " + _native.replace("-", " ").title(), "fish-audio", _native,
        0, ("default",), ("wav",), 256, 1, 1, FISH_PRICE_URL,
        cost_microdollars_per_million_bytes=_BYTE_PRICES[_id],
    )
for _id, _native in GEMINI_PREVIEW_SPEECH.items():
    SPEECH_MODELS[_id] = SpeechModel(
        _id, "Google: " + _native.replace("-", " ").title().replace("Tts", "TTS"),
        "google-ai-studio", _native, 0, GEMINI_VOICES, ("pcm",), GEMINI_INPUT_LIMIT, 1, 1,
        "https://ai.google.dev/gemini-api/docs/pricing",
        _TOKEN_PRICES[_id]["input"], _TOKEN_PRICES[_id]["output"],
    )
for _model in ("gemini-3.8-flash-tts", "gemini-3.8-flash-lite-tts"):
    _id = "google/" + _model
    SPEECH_MODELS[_id] = SpeechModel(
        _id,
        "Google: " + _model.replace("-", " ").title().replace("Tts", "TTS"),
        "google-ai-studio",
        _model,
        0,
        GEMINI_VOICES,
        ("pcm", "wav"),
        8192,
        1,
        1,
        "https://ai.google.dev/gemini-api/docs/pricing",
        _TOKEN_PRICES[_id]["input"],
        _TOKEN_PRICES[_id]["output"],
    )

for _slug, _native, _limit in (
    ("eleven-v3", "eleven_v3", 5000),
    ("eleven-v4", "eleven_v4", 10000),
    ("eleven-v4-turbo", "eleven_v4_turbo", 5000),
    ("eleven-v3-conversational", "eleven_v3_conversational", 5000),
    ("eleven-flash-v2", "eleven_flash_v2", 30000),
    ("eleven-multilingual-v2", "eleven_multilingual_v2", 10000),
    ("eleven-flash-v2.5", "eleven_flash_v2_5", 40000),
    ("eleven-turbo-v2.5", "eleven_turbo_v2_5", 40000),
):
    _id = "elevenlabs/" + _slug
    SPEECH_MODELS[_id] = SpeechModel(
        _id,
        "ElevenLabs: " + _slug.replace("-", " ").title(),
        "elevenlabs",
        _native,
        _PRICES[_id],
        ELEVENLABS_VOICES,
        ("pcm", "mp3"),
        _limit,
        1,
        1,
        "https://elevenlabs.io/pricing/api",
    )

for _slug, _native in (
    ("mai-voice-2.1", "MAI-Voice-2.1"),
    ("mai-voice-2.1-flash", "MAI-Voice-2.1-Flash"),
):
    _id = "microsoft/" + _slug
    SPEECH_MODELS[_id] = SpeechModel(
        _id,
        "Microsoft: " + _native,
        "azure",
        _native,
        _PRICES[_id],
        ("en-US-Harper", "en-US-Grant"),
        ("pcm", "mp3"),
        5000,
        1,
        1,
        "https://microsoft.ai/news/our-first-streaming-transcription-model/",
    )


for _id, _name, _native, _voices in (
    ("qwen/qwen3-tts", "Qwen: Qwen3 TTS", "qwen3-tts", "aiden dylan eric ono_anna ryan serena sohee uncle_fu vivian"),
    ("mistralai/voxtral-4b-tts-2603", "Mistral: Voxtral 4B TTS", "voxtral-tts", "neutral_female neutral_male casual_female casual_male cheerful_female ar_male de_female de_male es_female es_male fr_female fr_male hi_female hi_male it_female it_male nl_female nl_male pt_female pt_male"),
):
    SPEECH_MODELS[_id] = SpeechModel(
        _id, _name, "tinfoil", _native, 0, tuple(_voices.split()), ("wav",), 4096, 1, 1,
        "https://inference.tinfoil.sh/v1/models", request_cost_microdollars=_REQUEST_PRICES[_id],
    )


def speech_metadata(model_id: str) -> dict[str, object]:
    spec = SPEECH_MODELS[model_id]
    return {
        "endpoint": "/v1/audio/music" if spec.music else "/v1/audio/speech",
        "billing_unit": spec.billing_unit,
        **(
            {
                "input_token_price_per_million": str(
                    Decimal(customer_fixed_price_microdollars(spec.input_token_cost)) / 1_000_000
                ),
                "output_audio_token_price_per_million": str(
                    Decimal(customer_fixed_price_microdollars(spec.output_token_cost)) / 1_000_000
                ),
                "max_input_tokens": GEMINI_INPUT_LIMIT,
                "max_output_audio_tokens": GEMINI_OUTPUT_LIMIT,
            }
            if spec.token_billed
            else {"input_byte_price_per_million": str(Decimal(spec.customer_rate) / 1_000_000),
                  "input_encoding": "UTF-8"}
            if spec.cost_microdollars_per_million_bytes
            else {"request_price": str(Decimal(spec.customer_request_price) / 1_000_000)}
            if spec.request_cost_microdollars else {
                "input_character_price_per_million": str(Decimal(spec.customer_rate) / 1_000_000),
            }
        ),
        "supported_voices": list(spec.voices),
        **({"input_text_restrictions": "Printable ASCII without angle brackets; no markup or voice cloning."}
           if model_id in MINIMAX_SPEECH_28 else {}),
        "response_formats": list(spec.formats),
        "default_response_format": spec.default_response_format,
        "example_response_format": spec.default_response_format or spec.formats[0],
        "max_input_characters": spec.max_characters,
        "speed": {"min": spec.min_speed, "max": spec.max_speed, "default": 1},
        "pricing_source": spec.pricing_source,
    }
