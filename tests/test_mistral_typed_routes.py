from __future__ import annotations

import pytest

from scripts.pricing.base import ModelPrice, ProviderPricingResult
from scripts.pricing.mistral_media import audio_input_rate
from scripts.pricing.parsers.mistral import parse
from scripts.pricing.providers import mistral
from trusted_router.provider_contracts import (
    MISTRAL_TYPED_MODELS,
    provider_model_available_from_gateway_region,
)
from trusted_router.speech import SPEECH_MODELS
from trusted_router.transcription import TRANSCRIPTION_MODELS


def _table(name, rate, output="-"):
    return f"""<table><thead><tr><th>Model</th><th>Output</th><th>Input</th><th>Cached input</th></tr></thead>
    <tbody><tr><td>{name}</td><td>{output}</td><td>{rate}</td><td>-</td></tr></tbody></table>"""


def test_mistral_audio_price_units_do_not_cross_models():
    pages = (_table("Voxtral Mini Transcribe Realtime 3", "$0.008 /Min")
             + _table("Voxtral Mini Transcribe 3", "$<!-- -->0.0035 /Min")
             + _table("Voxtral Small Transcribe 3", "$0.004 /Min")
             + _table("Voxtral Mini TTS 3", "$13 /M Chars"))
    for name, unit, expected in (("Voxtral Mini Transcribe 3", "Min", 3500),
                                 ("Voxtral Small Transcribe 3", "Min", 4000),
                                 ("Voxtral Mini TTS 3", "M Chars", 13_000_000)):
        assert audio_input_rate(pages, name, unit) == expected
        with pytest.raises(ValueError):
            audio_input_rate(pages, name, "Tokens")
        spec = (SPEECH_MODELS if unit == "M Chars" else TRANSCRIPTION_MODELS)["mistralai/" + name.lower().replace(" ", "-")]
        assert spec.provider == "mistral"
    with pytest.raises(ValueError, match="conflicting"):
        audio_input_rate(pages + _table("Voxtral Mini Transcribe 3", "$0.05 /Min"), "Voxtral Mini Transcribe 3", "Min")


def test_mistral_embedding_discovery_requires_pricing_and_typed_native_model(monkeypatch):
    pages = (_table("Mistral Small 4", "$0.15", "$0.60") + _table("Codestral Embed", "$0.15")
             + _table("Mistral Embed", "$0.10"))
    prices = {k: ModelPrice(**v) for k, v in parse(pages).items()}
    monkeypatch.setenv("MISTRAL_API_KEY", "test")
    monkeypatch.setattr(mistral, "UPSTREAM_ID_MAP", {})
    monkeypatch.setattr(mistral, "_DISCOVERED_MANIFEST_ROWS", {})
    monkeypatch.setattr(mistral, "fetch_provider", lambda **_: ProviderPricingResult(
        slug="mistral", source="deterministic", fetched_url=mistral.URL, prices=prices,
    ))
    monkeypatch.setattr(mistral, "fetch_json", lambda *a, **kw: {"data": [
        {"id": "mistral-small-2603", "capabilities": {"completion_chat": True}},
        {"id": "mistral-embed-2312", "max_context_length": 8192, "capabilities": {"embedding": True}},
        {"id": "codestral-embed-2505", "capabilities": {"embedding": False}},
        {"id": "codestral-embed", "capabilities": {"embedding": True}},
    ]})
    result = mistral.fetch()
    assert set(result.prices) == {"mistralai/mistral-embed", "mistralai/mistral-small-2603"}
    price = result.prices["mistralai/mistral-embed"]
    assert (price.prompt_micro_per_m, price.completion_micro_per_m) == (100_000, 0)
    row = mistral._DISCOVERED_MANIFEST_ROWS["mistralai/mistral-embed"]
    assert (row["endpoints"], row["model_type"], row["upstream_id"]) == (["embeddings"], "embedding", "mistral-embed-2312")
    assert not parse(_table("Mistral Embed", "$0.10 /Min"))
    assert not parse(_table("Mistral Embed", "$0.10", "$0.25"))


@pytest.mark.parametrize("model", sorted(MISTRAL_TYPED_MODELS))
def test_mistral_typed_routes_only_on_qualified_fleet(model):
    assert provider_model_available_from_gateway_region("mistral", model, "us-central1")
    assert not provider_model_available_from_gateway_region("mistral", model, "aws-eu-west-1")
    assert not provider_model_available_from_gateway_region("mistral", model, "azure-uaenorth")
    assert not provider_model_available_from_gateway_region("mistral", model, "")
