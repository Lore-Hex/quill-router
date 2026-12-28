import json

import pytest

from scripts.pricing.speech import parse_deepinfra_character_prices
from trusted_router.speech import SPEECH_MODELS
from trusted_router.transcription import TRANSCRIPTION_MODELS


def test_native_character_tariffs_and_units():
    rows = [{"model_name": native, "type": "text-to-speech", "pricing": {
        "type": "input_character_length", "cents_per_input_chars": value,
    }} for native, value in [("hexgrad/Kokoro-82M", 0.000099), ("canopylabs/orpheus-3b-0.1-ft", 0.0007),
                             ("sesame/csm-1b", 0.0007), ("ResembleAI/chatterbox-turbo", 0.0001),
                             ("ResembleAI/chatterbox-multilingual", 0.0001),
                             ("inworld-ai/realtime-tts-2", 0.0035)]]
    rates = parse_deepinfra_character_prices(json.dumps(rows))
    assert rates == {"hexgrad/kokoro-82m": 990_000, "canopylabs/orpheus-3b-0.1-ft": 7_000_000,
                     "sesame/csm-1b": 7_000_000, "resembleai/chatterbox-turbo": 1_000_000,
                     "resembleai/chatterbox-multilingual": 1_000_000,
                     "inworld-ai/realtime-tts-2": 35_000_000}
    for model, rate in rates.items():
        spec = SPEECH_MODELS[model]
        assert spec.cost_microdollars_per_million_characters == rate
        assert spec.quote(6) == {990_000: 7, 7_000_000: 45, 1_000_000: 7, 35_000_000: 222}[rate]
        assert spec.default_response_format == "wav"
        assert spec.voices == ("default",) and spec.max_speed == spec.min_speed == 1
    assert TRANSCRIPTION_MODELS["nvidia/nemotron-3.5-asr-streaming-multilingual-0.6b"].minute_cost_microdollars == 200
    rows[0]["pricing"]["type"] = "input_tokens"
    with pytest.raises(ValueError):
        parse_deepinfra_character_prices(json.dumps(rows))
