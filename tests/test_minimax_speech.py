from dataclasses import replace
from pathlib import Path

import pytest

from scripts.pricing.speech import parse_minimax_prices
from trusted_router.catalog import endpoints_for_model
from trusted_router.catalog_deployment import _runtime_catalog_available
from trusted_router.speech import SPEECH_MODELS, speech_metadata

PAGE = """| **T2A** (Sync) | speech-2.8-turbo | Voice | $60 / M characters |
| **T2A** (Sync) | speech-2.8-hd | Voice | $100 / M characters |
| **T2A Async** | speech-2.8-hd | Voice | $999 / M characters |"""

# The table since December 2026, with the older models' table below it.
TABLE = (Path(__file__).parent / "fixtures/pricing/minimax_speech_2026-12-26.md").read_text()


@pytest.mark.parametrize("page", [
    PAGE + "\n" + PAGE, PAGE.replace("(Sync)", "(Async)", 1), PAGE.replace("characters", "tokens", 1),
    PAGE.replace("$100", "$0"), PAGE.replace("$60", "$60-$90"),
    TABLE + TABLE, PAGE + "\n" + TABLE, TABLE.replace("| Synchronous", "| Streaming"),
    TABLE.replace("M characters", "M tokens"), TABLE.replace("$60", "$60-$90"),
    TABLE.replace("| speech-2.8-hd |", "| speech-2.8-hd | Global |"),
])
def test_missing_or_ambiguous_native_rate_is_not_publishable(page):
    with pytest.raises(ValueError):
        parse_minimax_prices(page)


@pytest.mark.parametrize(("suffix", "rate", "charge"), [("hd", 100_000_000, 1794), ("turbo", 60_000_000, 1077)])
def test_character_meter_and_exact_origin(suffix, rate, charge):
    mid = "minimax/speech-2.8-" + suffix
    assert parse_minimax_prices(PAGE)[mid] == parse_minimax_prices(TABLE)[mid] == rate
    spec = SPEECH_MODELS[mid]
    assert spec.cost_microdollars_per_million_characters == rate and spec.quote(17) == charge
    assert speech_metadata(mid)["default_response_format"] == "mp3"
    assert "ASCII" in str(speech_metadata(mid)["input_text_restrictions"])
    endpoint, = endpoints_for_model(mid)
    assert endpoint.usage_type == "Credits" and not endpoint.is_byok
    assert _runtime_catalog_available(endpoint, "us-central1")
    for region in ["us-central2", "eu-west-1", "uaenorth", ""]:
        assert not _runtime_catalog_available(endpoint, region)
    for change in [{"upstream_id": "speech-2.6-" + suffix}, {"usage_type": "BYOK"}, {"provider": "together"}]:
        assert not _runtime_catalog_available(replace(endpoint, **change), "us-central1")
