"""Content-free transcription pricing and admission contracts.

The enclave measures audio; neither audio nor transcript enters this module.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

from trusted_router import refreshed_data
from trusted_router.pricing import customer_fixed_price_microdollars
from trusted_router.provider_contracts import DEEPINFRA_VOXTRAL_NATIVE

MAX_INPUT_TOKENS = 28_672
MAX_OUTPUT_TOKENS = 4_096


@dataclass(frozen=True)
class TranscriptionModel:
    id: str
    name: str
    provider: str
    upstream_id: str
    minute_cost_microdollars: int = 0
    request_cost_microdollars: int = 0
    pricing_source: str = ""
    input_token_cost: int = 0
    output_token_cost: int = 0
    hour_cost_microdollars: int = 0
    max_duration_seconds: int = 600

    def hourly_rate(self, now: datetime) -> int:
        if self.id == "fish-audio/transcribe-2-pro":
            promo = _PRICES["hour_promotion"][self.id]
            if now < datetime.fromisoformat(promo["until"]):
                return int(promo["rate"])
        return self.hour_cost_microdollars

    @property
    def token_billed(self) -> bool:
        return self.input_token_cost > 0

    @property
    def basic_batch(self) -> bool:
        return self.provider in {"deepinfra", "elevenlabs", "together", "fish-audio", "grok", "meta", "google-ai-studio", "google-cloud-speech"} or self.id == "openai/gpt-transcribe"

    @property
    def response_formats(self) -> tuple[str, ...]:
        return ("json",) if self.basic_batch or self.token_billed or self.id == "mistralai/voxtral-mini-3b-2507" else ("json", "verbose_json")

    def quote(self, duration_ms: int) -> int:
        if type(duration_ms) is not int or not 1 <= duration_ms <= self.max_duration_seconds * 1000:
            raise ValueError(f"Audio must be positive and at most {self.max_duration_seconds} seconds")
        if self.token_billed:
            return 0  # Token reservation uses the catalog's frozen input/output rates.
        if self.request_cost_microdollars:
            return customer_fixed_price_microdollars(self.request_cost_microdollars)
        # Bill whole seconds, never a complete minute for a partial clip.
        seconds = (duration_ms + 999) // 1000
        if self.hour_cost_microdollars:
            rate = customer_fixed_price_microdollars(self.hourly_rate(datetime.now(UTC)))
            return (seconds * rate + 3599) // 3600
        rate = customer_fixed_price_microdollars(self.minute_cost_microdollars)
        return (seconds * rate + 59) // 60

    @property
    def pricing(self) -> dict[str, str]:
        if self.token_billed:
            return {
                "prompt": str(Decimal(customer_fixed_price_microdollars(self.input_token_cost)) / 1_000_000_000_000),
                "completion": str(Decimal(customer_fixed_price_microdollars(self.output_token_cost)) / 1_000_000_000_000),
            }
        if self.request_cost_microdollars:
            return {"request": str(Decimal(customer_fixed_price_microdollars(self.request_cost_microdollars)) / 1_000_000)}
        if self.hour_cost_microdollars:
            return {"input_audio_hour": str(Decimal(customer_fixed_price_microdollars(self.hourly_rate(datetime.now(UTC)))) / 1_000_000)}
        return {"input_audio_minute": str(Decimal(customer_fixed_price_microdollars(self.minute_cost_microdollars)) / 1_000_000)}

    @property
    def price_label(self) -> str:
        if self.token_billed:
            prompt = (Decimal(self.pricing["prompt"]) * 1_000_000).normalize()
            completion = (Decimal(self.pricing["completion"]) * 1_000_000).normalize()
            return f"${prompt:f} input / ${completion:f} output per million tokens"
        if self.request_cost_microdollars:
            return "$" + self.pricing["request"] + "/request"
        if self.hour_cost_microdollars:
            return "$" + self.pricing["input_audio_hour"] + "/audio hour"
        return "$" + self.pricing["input_audio_minute"] + "/audio minute"


_PRICES = json.loads((refreshed_data.DIRECTORY / "transcription_pricing.json").read_text())
if _PRICES["unit"] != "microdollars":
    raise ValueError("Invalid transcription price unit")


DEEPINFRA_AUDIO = {
    DEEPINFRA_VOXTRAL_NATIVE.lower(): DEEPINFRA_VOXTRAL_NATIVE,
    "nvidia/nemotron-3.5-asr-streaming-multilingual-0.6b": "nvidia/Nemotron-3.5-ASR-Streaming-Multilingual-0.6b",
    "qwen/qwen3-asr-0.6b": "Qwen/Qwen3-ASR-0.6B",
    "qwen/qwen3-asr-1.7b": "Qwen/Qwen3-ASR-1.7B",
    "nvidia/nemotron-3.5-transcribe": "nvidia/NVIDIA-Nemotron-3.5-Transcribe-30B-A4B",
}

TRANSCRIPTION_MODELS = {
    spec.id: spec for spec in (
        *(TranscriptionModel(mid, name, provider, native, hour_cost_microdollars=_PRICES["hour_prices"][mid], pricing_source=url)
          for mid, name, provider, native, url in (
              ("fish-audio/transcribe-1-pro", "Fish Audio Transcribe 1 Pro", "fish-audio", "transcribe-1-pro", "https://docs.fish.audio/developer-guide/models-pricing/pricing-and-rate-limits.md"),
              ("fish-audio/transcribe-2-pro", "Fish Audio Transcribe 2 Pro", "fish-audio", "transcribe-2-pro", "https://docs.fish.audio/developer-guide/models-pricing/pricing-and-rate-limits.md"),
              ("x-ai/grok-stt-2.0", "Grok Speech to Text 2.0", "grok", "grok-voice-transcribe-2.0", "https://docs.grok.com/developers/pricing.md"),
              ("meta/muse-voice-transcribe-1.0", "Muse Voice Transcribe 1.0", "meta", "muse-voice-transcribe-1.0", "https://dev.meta.ai/docs/pricing-rate-limits"),
          )),
        TranscriptionModel("google/chirp-3", "Chirp 3", "google-cloud-speech", "chirp_3",
                           minute_cost_microdollars=_PRICES["minute_prices"]["google/chirp-3"], max_duration_seconds=59,
                           pricing_source="https://cloud.google.com/speech-to-text/pricing"),
        TranscriptionModel("google/gemini-3.5-transcribe", "Gemini 3.5 Transcribe", "google-ai-studio", "gemini-3.5-transcribe",
                           input_token_cost=_PRICES["token_prices"]["google/gemini-3.5-transcribe"]["input"],
                           output_token_cost=_PRICES["token_prices"]["google/gemini-3.5-transcribe"]["output"],
                           pricing_source="https://ai.google.dev/gemini-api/docs/pricing"),
        *(TranscriptionModel(mid, name, provider, native, minute_cost_microdollars=_PRICES["minute_prices"][mid], pricing_source=url)
          for mid, name, provider, native, url in (
              ("nvidia/parakeet-tdt-0.6b-v3", "NVIDIA Parakeet TDT 0.6B v3", "together", "nvidia/parakeet-tdt-0.6b-v3", "https://docs.together.ai/docs/serverless/models.md"),
              ("elevenlabs/scribe-v2", "ElevenLabs Scribe v2", "elevenlabs", "scribe_v2", "https://elevenlabs.io/pricing/api"),
              ("elevenlabs/scribe-v2-medical", "ElevenLabs Scribe v2 Medical", "elevenlabs", "scribe_v2_medical", "https://elevenlabs.io/pricing/api"),
          )),
        *(TranscriptionModel(mid, native.split("/")[1], "deepinfra", native,
                             minute_cost_microdollars=_PRICES["minute_prices"][mid],
                             pricing_source="https://api.deepinfra.com/models/list")
          for mid, native in DEEPINFRA_AUDIO.items()),
        TranscriptionModel("mistralai/voxtral-small-24b", "Voxtral Small 24B", "tinfoil", "voxtral-small-24b", input_token_cost=_PRICES["token_prices"]["mistralai/voxtral-small-24b"]["input"], output_token_cost=_PRICES["token_prices"]["mistralai/voxtral-small-24b"]["output"], pricing_source="https://inference.tinfoil.sh/v1/models"),
        TranscriptionModel("openai/whisper-large-v3-turbo", "Whisper Large V3 Turbo", "tinfoil", "whisper-large-v3-turbo", request_cost_microdollars=_PRICES["request_prices"]["openai/whisper-large-v3-turbo"], pricing_source="https://inference.tinfoil.sh/v1/models"),
        TranscriptionModel("openai/whisper-1", "OpenAI Whisper", "openai", "whisper-1", minute_cost_microdollars=_PRICES["minute_prices"]["openai/whisper-1"], pricing_source="https://developers.openai.com/api/docs/models/whisper-1"),
        TranscriptionModel("openai/gpt-transcribe", "GPT-Transcribe", "openai", "gpt-transcribe",
                           minute_cost_microdollars=_PRICES["minute_prices"]["openai/gpt-transcribe"],
                           pricing_source="https://developers.openai.com/api/docs/models/gpt-transcribe"),
        TranscriptionModel("mistralai/voxtral-mini-2602", "Voxtral Mini Transcribe 2", "mistral", "voxtral-mini-2602", minute_cost_microdollars=_PRICES["minute_prices"]["mistralai/voxtral-mini-2602"], pricing_source="https://docs.mistral.ai/models/voxtral-mini-transcribe-26-02"),
        TranscriptionModel("mistralai/voxtral-mini-transcribe-3", "Voxtral Mini Transcribe 3", "mistral", "voxtral-mini-transcribe-3", minute_cost_microdollars=_PRICES["minute_prices"]["mistralai/voxtral-mini-transcribe-3"], pricing_source="https://docs.mistral.ai/inference/pricing"),
        TranscriptionModel("mistralai/voxtral-small-transcribe-3", "Voxtral Small Transcribe 3", "mistral", "voxtral-small-transcribe-3", minute_cost_microdollars=_PRICES["minute_prices"]["mistralai/voxtral-small-transcribe-3"], pricing_source="https://docs.mistral.ai/inference/pricing"),
        TranscriptionModel("mistralai/voxtral-mini-3b-2507", "Voxtral Mini 3B", "privatemode", "voxtral-mini-3b", minute_cost_microdollars=_PRICES["minute_prices"]["mistralai/voxtral-mini-3b-2507"], pricing_source="https://docs.privatemode.ai/pricing/"),
        TranscriptionModel("openai/whisper-large-v3", "Whisper Large V3", "privatemode", "whisper-large-v3", minute_cost_microdollars=_PRICES["minute_prices"]["openai/whisper-large-v3"], pricing_source="https://docs.privatemode.ai/pricing/"),
    )
}
for _model in TRANSCRIPTION_MODELS.values():
    _rates = (_model.input_token_cost, _model.output_token_cost) if _model.token_billed else (_model.request_cost_microdollars or _model.minute_cost_microdollars or _model.hour_cost_microdollars,)
    if any(type(rate) is not int or rate <= 0 for rate in _rates):
        raise ValueError("Invalid transcription price")


def transcription_metadata(model_id: str) -> dict[str, object]:
    spec = TRANSCRIPTION_MODELS[model_id]
    return {
        "endpoint": "/v1/audio/transcriptions",
        "billing_unit": "tokens" if spec.token_billed else "request" if spec.request_cost_microdollars else "audio_seconds",
        "pricing": spec.pricing,
        "input_formats": ["mp3", "wav"],
        "response_formats": list(spec.response_formats),
        "max_audio_bytes": 7 * 1024 * 1024,
        "max_duration_seconds": spec.max_duration_seconds,
        **({"max_wav_channels": 1} if spec.provider == "google-cloud-speech" else {}),
        "max_decoded_audio_bytes": 24_000_000,
        "pricing_source": spec.pricing_source,
    }
