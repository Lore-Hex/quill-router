"""Tinfoil's feed may list more API paths for a reviewed audio model.

The reviewed path keeps routing at its own price and the added paths stay
unrouted. Losing the reviewed path, or any price we do not bill, holds it.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from scripts.pricing.providers import tinfoil
from scripts.pricing.speech import parse_tinfoil_request_prices
from scripts.pricing.transcription import parse_price, parse_token_prices

VOXTRAL = "mistralai/voxtral-small-24b"
WHISPER = "openai/whisper-large-v3-turbo"
TTS = ("qwen/qwen3-tts", "mistralai/voxtral-4b-tts-2603")

# model id -> feed type, reviewed path, the path we call, prices, published row
CASES: dict[str, dict[str, Any]] = {
    # Transcription runs on the audio-chat path, which reports billed tokens.
    VOXTRAL: {
        "native": "voxtral-small-24b", "type": "audio",
        "path": "/v1/audio/transcriptions", "called": "/v1/chat/completions",
        "pricing": {"inputTokenPricePer1M": 0.2, "outputTokenPricePer1M": 0.6, "requestPrice": 0},
        "output": "transcription",
        "billing": {"billing_unit": "tokens", "input_token_price_per_m": 200000, "output_token_price_per_m": 600000},
    },
    **{
        model: {
            "native": native, "type": kind, "path": path, "called": path,
            "pricing": {"inputTokenPricePer1M": 0, "outputTokenPricePer1M": 0, "requestPrice": price},
            "output": output,
            "billing": {"billing_unit": "request", "fixed_request_price_microdollars": micro},
        }
        for model, native, kind, path, output, price, micro in (
            (WHISPER, "whisper-large-v3-turbo", "audio", "/v1/audio/transcriptions", "transcription", 0.01, 10000),
            (TTS[0], "qwen3-tts", "tts", "/v1/audio/speech", "speech", 0.01, 10000),
            (TTS[1], "voxtral-tts", "tts", "/v1/audio/speech", "speech", 0.002, 2000),
        )
    },
}
EXTRA = ["/v1/audio/transcriptions", "/v1/audio/translations", "/v1/audio/speech", "/v1/chat/completions"]


def feed_row(model: str, *, endpoints: Any = EXTRA, **prices: Any) -> dict[str, Any]:
    case = CASES[model]
    pricing = {key: value for key, value in {**case["pricing"], **prices}.items() if value is not None}
    return {"id": case["native"], "type": case["type"], "endpoints": endpoints, "pricing": pricing}


def without(path: str) -> list[str]:
    return [endpoint for endpoint in EXTRA if endpoint != path]


def publish(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, model: str, *feeds: dict[str, Any]
) -> dict[str, Any]:
    """The manifest row after the refresh reads each feed row in turn, beside
    other healthy models so the mass-prune guard sees one model change."""
    others = [
        {"id": native, "type": "chat", "endpoints": ["/v1/chat/completions"],
         "pricing": {"inputTokenPricePer1M": 1, "outputTokenPricePer1M": 2, "requestPrice": 0}}
        for native in ("gemma4-31b", "glm-5-3", "glm-5-3-flash", "gpt-oss-120b", "llama3-3-70b")
    ]
    path = tmp_path / "tinfoil.json"
    monkeypatch.setattr(tinfoil, "MANIFEST_PATH", path)
    for row in feeds:
        monkeypatch.setattr(tinfoil, "fetch_json", lambda _, row=row: {"data": [*others, row]})
        tinfoil.write_provider_manifest(tinfoil.fetch())
    rows = [row for row in json.loads(path.read_text())["models"] if row["id"] == model]
    assert len(rows) == 1
    return rows[0]


def tariff(model: str, row: dict[str, Any]) -> Any:
    """What the separate audio tariff refresh reads from the same feed row."""
    if model == VOXTRAL:
        return parse_token_prices(json.dumps([row]))
    if model == WHISPER:
        return parse_price(model, json.dumps([row]))
    other = next(tts for tts in TTS if tts != model)
    return parse_tinfoil_request_prices(json.dumps([row, feed_row(other, endpoints=["/v1/audio/speech"])]))[model]


@pytest.mark.parametrize("model", CASES)
def test_added_endpoints_keep_only_the_reviewed_route_and_price(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, model: str,
) -> None:
    case, row = CASES[model], feed_row(model)
    saved = publish(monkeypatch, tmp_path, model, row)
    assert saved["routable"] is True
    assert "routable_reason" not in saved
    assert saved["endpoints"] == [case["path"].removeprefix("/v1/")]
    assert saved["output_modalities"] == [case["output"]]
    billing_keys = {key for key in saved if "price" in key or key == "billing_unit"}
    assert {key: saved[key] for key in billing_keys} == case["billing"]
    expected = {"input": 200000, "output": 600000} if model == VOXTRAL else case["billing"]["fixed_request_price_microdollars"]
    assert tariff(model, row) == expected


HELD: list[tuple[str, dict[str, Any]]] = [
    *((model, {"endpoints": without(CASES[model]["called"])}) for model in CASES),
    *((model, {"endpoints": []}) for model in CASES),
    (VOXTRAL, {"requestPrice": None}),
    # Tinfoil's feed since 2026-12-08: the same token prices plus a fee per
    # request, which token billing does not charge.
    (VOXTRAL, {"endpoints": ["/v1/audio/transcriptions", "/v1/audio/translations", "/v1/chat/completions"],
               "requestPrice": 0.001}),
    (VOXTRAL, {"inputTokenPricePer1M": 0, "outputTokenPricePer1M": 0, "requestPrice": 0.001}),
    *((model, prices) for model in (WHISPER, *TTS) for prices in (
        {"requestPrice": None},
        {"requestPrice": 0},
        {"inputTokenPricePer1M": 0.2, "outputTokenPricePer1M": 0.6},
        {"inputTokenPricePer1M": 0.2, "outputTokenPricePer1M": 0.6, "requestPrice": 0},
    )),
]


@pytest.mark.parametrize(("model", "change"), HELD)
def test_a_lost_endpoint_or_unbilled_price_holds_a_live_route(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, model: str, change: dict[str, Any],
) -> None:
    live = feed_row(model, endpoints=[CASES[model]["called"]])
    row = feed_row(model, **change)
    saved = publish(monkeypatch, tmp_path, model, live, row)
    assert saved["routable"] is False
    assert saved["routable_reason"] == "unsupported-endpoint-or-billing"
    assert not {"input_token_price_per_m", "output_token_price_per_m"} & saved.keys()
    with pytest.raises((ValueError, KeyError)):
        tariff(model, row)


def test_missing_token_price_never_publishes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """An unreadable token tariff fails Tinfoil's whole refresh, so its
    committed rows and prices stay as they were."""
    row = feed_row(VOXTRAL, inputTokenPricePer1M=None)
    with pytest.raises(ValueError, match="Invalid Tinfoil audio token tariff"):
        publish(monkeypatch, tmp_path, VOXTRAL, row)
    assert not (tmp_path / "tinfoil.json").exists()
    with pytest.raises((ValueError, KeyError)):
        tariff(VOXTRAL, row)
