from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests import lifecycle_clock
from tests.pinned_manifests import serve_committed_media_routes
from trusted_router.catalog import MODELS, endpoints_for_model
from trusted_router.provider_lifecycle import provider_model_retired
from trusted_router.speech import SPEECH_MODELS
from trusted_router.storage import STORE


@pytest.fixture(autouse=True)
def _committed_media_routes(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """These rules ride each model's one host, whatever the refresh holds."""
    serve_committed_media_routes(monkeypatch, tmp_path / "media-routes")


# Speech routes the catalog clock has not retired (Mistral's Voxtral TTS 26.03
# retires 2027-04-30; the post-cutover CI clock runs past it).
LIVE_SPEECH_MODELS = {
    mid: spec for mid, spec in SPEECH_MODELS.items()
    if not provider_model_retired(spec.provider, mid, spec.upstream_id, at=lifecycle_clock.CATALOG_CLOCK)
}

# Independent expectations: do not derive these from the catalog under test.
ELEVENLABS_VOICES = {
    "JBFqnCBsd6RMkjVDRZzb": "George",
    "EXAVITQu4vr4xnSDxMaL": "Sarah",
    "Xb7hH8MSUJpSbSDYk0k2": "Alice",
    "XrExE9yKIg1WjnnlVkGX": "Matilda",
    "hpp4J3VqNfWAUOO0d1Us": "Bella",
    "cgSgspJ2msm6clMCkdW9": "Jessica",
    "FGY2WhTYpPnrIDTdsKH5": "Laura",
    "pFZP5JQG7iQjIQuC4Bku": "Lily",
}
ELEVENLABS_MODELS = (
    "elevenlabs/eleven-v4",
    "elevenlabs/eleven-v4-turbo",
    "elevenlabs/eleven-v3-conversational",
    "elevenlabs/eleven-flash-v2",
    "elevenlabs/eleven-v3",
    "elevenlabs/eleven-multilingual-v2",
    "elevenlabs/eleven-flash-v2.5",
    "elevenlabs/eleven-turbo-v2.5",
)
EXPECTED_GEMINI_VOICES = (
    "Zephyr Puck Charon Kore Fenrir Leda Orus Aoede Callirrhoe Autonoe Enceladus "
    "Iapetus Umbriel Algieba Despina Erinome Algenib Rasalgethi Laomedeia Achernar "
    "Alnilam Schedar Gacrux Pulcherrima Achird Zubenelgenubi Vindemiatrix Sadachbia "
    "Sadaltager Sulafat"
).split()


@pytest.mark.parametrize("path", ["/v1/models", "/v1/models?output_modalities=speech"])
def test_speech_catalog_voice_lists(client: TestClient, path: str) -> None:
    expected = {
        "fish-audio/s2-pro": ["default"],
        "fish-audio/s2.1-pro": ["default"],
        "fish-audio/s3-pro": ["default"],
        "fish-audio/drama-3": ["default"],
        "google/gemini-2.5-flash-tts": EXPECTED_GEMINI_VOICES,
        "google/gemini-2.5-pro-tts": EXPECTED_GEMINI_VOICES,
        "google/gemini-3.1-flash-tts-preview": EXPECTED_GEMINI_VOICES,
        "minimax/speech-2.8-hd": ["English_expressive_narrator"],
        "minimax/speech-2.8-turbo": ["English_expressive_narrator"],
        "hexgrad/kokoro-82m": ["default"],
        "canopylabs/orpheus-3b-0.1-ft": ["default"],
        "sesame/csm-1b": ["default"],
        "resembleai/chatterbox-turbo": ["default"],
        "resembleai/chatterbox-multilingual": ["default"],
        "inworld-ai/realtime-tts-2": ["default"],
        "qwen/qwen3-tts": "aiden dylan eric ono_anna ryan serena sohee uncle_fu vivian".split(),
        "mistralai/voxtral-4b-tts-2603": "neutral_female neutral_male casual_female casual_male cheerful_female ar_male de_female de_male es_female es_male fr_female fr_male hi_female hi_male it_female it_male nl_female nl_male pt_female pt_male".split(),
        **{model: list(ELEVENLABS_VOICES) for model in ELEVENLABS_MODELS},
        "x-ai/grok-voice-tts-1.0": ["eve", "ara", "rex", "sal", "leo"],
        "mistralai/voxtral-mini-tts-2603": ["en_paul_neutral"],
        "mistralai/voxtral-mini-tts-3": ["en_paul_neutral"],
        "google/gemini-3.8-flash-tts": EXPECTED_GEMINI_VOICES,
        "google/gemini-3.8-flash-lite-tts": EXPECTED_GEMINI_VOICES,
        "microsoft/mai-voice-2.1": ["en-US-Harper", "en-US-Grant"],
        "microsoft/mai-voice-2.1-flash": ["en-US-Harper", "en-US-Grant"],
    }
    expected = {mid: voices for mid, voices in expected.items() if mid in LIVE_SPEECH_MODELS}
    if path == "/v1/models" and "tencent/mureka-music-v9.5" in LIVE_SPEECH_MODELS:
        expected["tencent/mureka-music-v9.5"] = ["instrumental"]
    response = client.get(path)
    assert response.status_code == 200
    rows = {
        row["id"]: row for row in response.json()["data"] if "supported_voices" in row
    }
    assert {mid: row["supported_voices"] for mid, row in rows.items()} == expected
    assert {
        mid: row["trustedrouter"]["speech"]["supported_voices"] for mid, row in rows.items()
    } == expected


@pytest.mark.parametrize("model", ELEVENLABS_MODELS)
def test_elevenlabs_public_voice_list(client: TestClient, model: str) -> None:
    from bs4 import BeautifulSoup

    response = client.get(f"/models/{model}")
    assert response.status_code == 200
    label = BeautifulSoup(response.text, "html.parser").find("dt", string="Voices")
    assert label is not None
    cell = label.find_next_sibling("dd")
    assert cell is not None
    assert cell.get_text(strip=True).split(", ") == list(ELEVENLABS_VOICES)


def test_elevenlabs_documented_voice_list() -> None:
    guide = (Path(__file__).resolve().parents[1] / "docs/text-to-speech.md").read_text()
    for model in ELEVENLABS_MODELS:
        row = next(line for line in guide.splitlines() if line.startswith(f"| `{model}` |"))
        assert "[Eight shared voices](#elevenlabs-voices)" in row
    section = guide.split("### ElevenLabs voices\n", 1)[1].split("\n## ", 1)[0]
    rows = [line.split("|") for line in section.splitlines() if line.startswith("| `")]
    assert [(row[1].strip().strip("`"), row[2].strip()) for row in rows] == list(
        ELEVENLABS_VOICES.items()
    )


@pytest.fixture
def speech_key(client: TestClient, user_headers: dict[str, str]) -> str:
    return str(
        client.post("/v1/keys", headers=user_headers, json={"name": "speech"}).json()["data"][
            "hash"
        ]
    )


def authorize(client: TestClient, key: str, **changes: Any) -> Any:
    return client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": key,
            "model": "x-ai/grok-voice-tts-1.0",
            "route_type": "audio.speech",
            "region": "us-central1",
            "estimated_input_tokens": 0,
            "max_output_tokens": 1,
            "speech_input_characters": 100,
            "idempotency_key": "speech-one",
            "request_fingerprint": "a" * 64,
            **changes,
        },
    )


def settlement(auth: dict[str, Any], **changes: Any) -> dict[str, Any]:
    return {
        "authorization_id": auth["authorization_id"],
        "request_id": "speech-result",
        "actual_input_tokens": 0,
        "actual_output_tokens": 0,
        "elapsed_seconds": 1,
        "route_type": "audio.speech",
        "finish_reason": "stop",
        "additional_cost_microdollars": auth["additional_cost_reservation_microdollars"],
        **changes,
    }


def test_speech_catalog(client: TestClient) -> None:
    response = client.get("/v1/models?output_modalities=speech")
    assert response.status_code == 200
    rows = {row["id"]: row for row in response.json()["data"]}
    music_id = "tencent/mureka-music-v9.5"
    assert set(rows) == set(LIVE_SPEECH_MODELS) - {music_id}
    if music_id in LIVE_SPEECH_MODELS:
        audio = client.get("/v1/models?output_modalities=audio")
        assert audio.status_code == 200
        track = next(row for row in audio.json()["data"] if row["id"] == music_id)
        assert track["trustedrouter"]["media"]["endpoint"] == "/v1/audio/music"
        assert track["pricing"] == {"request": "0.15825"}
        rows[music_id] = track
    for mid in SPEECH_MODELS.keys() - LIVE_SPEECH_MODELS.keys():
        # A retired speech model is gone, not listed with a dead endpoint.
        assert mid not in MODELS
        assert endpoints_for_model(mid) == []
    for mid, spec in LIVE_SPEECH_MODELS.items():
        assert not MODELS[mid].supports_chat
        assert rows[mid]["architecture"]["modality"] == ("text->audio" if mid == music_id else "text->speech")
        assert rows[mid]["trustedrouter"]["speech"]["billing_unit"] == (
            "tokens" if spec.token_billed else "request" if spec.provider == "tinfoil" or mid == music_id
            else "input_bytes" if spec.provider == "fish-audio" else "input_characters"
        )
        assert ("prompt" in rows[mid]["pricing"]) == spec.token_billed
        assert rows[mid]["supported_voices"] == list(spec.voices)
        assert endpoints_for_model(mid)
        assert all(not e.is_byok for e in endpoints_for_model(mid))
        from trusted_router.routes.catalog import _endpoint_pricing_payload

        for endpoint in endpoints_for_model(mid):
            assert _endpoint_pricing_payload(endpoint) == rows[mid]["pricing"]


@pytest.mark.parametrize("model", ["qwen/qwen3-tts", "mistralai/voxtral-4b-tts-2603"])
def test_tinfoil_speech_admits_confidential_only_route(
    client: TestClient, speech_key: str, model: str,
) -> None:
    result = authorize(
        client, speech_key, model=model,
        provider={"only": ["tinfoil"], "min_privacy": "confidential"},
    )
    assert result.status_code == 200, result.text
    auth = result.json()["data"]
    assert auth["provider"] == "tinfoil"
    assert auth["estimated_cost_microdollars"] == SPEECH_MODELS[model].quote(100)


@pytest.mark.parametrize(
    "model", [mid for mid, spec in LIVE_SPEECH_MODELS.items() if not spec.token_billed]
)
def test_speech_bills_exact_frozen_quote_once(
    client: TestClient, speech_key: str, model: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    byte_count = 150 if model.startswith("fish-audio/") else None
    result = authorize(client, speech_key, model=model, speech_input_bytes=byte_count)
    assert result.status_code == 200, result.text
    auth = result.json()["data"]
    quote = SPEECH_MODELS[model].quote(100, input_bytes=byte_count)
    assert auth["estimated_cost_microdollars"] == quote
    assert auth["additional_cost_reservation_microdollars"] == quote
    monkeypatch.setitem(
        SPEECH_MODELS,
        model,
        replace(SPEECH_MODELS[model], cost_microdollars_per_million_characters=99_000_000,
                cost_microdollars_per_million_bytes=99_000_000 if byte_count else 0,
                request_cost_microdollars=99_000 if SPEECH_MODELS[model].request_cost_microdollars else 0),
    )
    replay = authorize(client, speech_key, model=model, speech_input_bytes=byte_count)
    assert replay.status_code == 200, replay.text
    assert replay.json()["data"]["additional_cost_reservation_microdollars"] == quote
    assert replay.json()["data"]["idempotent_replay"]
    body = settlement(auth)
    for _ in range(2):
        settled = client.post("/v1/internal/gateway/settle", json=body)
        assert settled.status_code == 200, settled.text
        data = settled.json()["data"]
        assert data["cost_microdollars"] == quote
        assert data["input_tokens"] == data["output_tokens"] == 0
    generation = STORE.get_generation(data["generation_id"])
    assert generation is not None and generation.route_type == "audio.speech"


@pytest.mark.parametrize("origin", [None, "aws-eu-west-1", "azure-uaenorth"])
def test_voxtral_three_speech_rejects_unqualified_gateway(client: TestClient, speech_key: str, origin) -> None:
    assert authorize(client, speech_key, model="mistralai/voxtral-mini-tts-3", region=origin).status_code == 400


@pytest.mark.parametrize(
    "changes",
    [
        {"speech_input_characters": None},
        {"speech_input_characters": 0},
        {"speech_input_characters": 60_001},
        {"estimated_input_tokens": 10},
        {"model": "mistralai/voxtral-mini-tts-2603", "speech_input_characters": 10_001},
        {"models": ["x-ai/grok-voice-tts-1.0"]},
        {"service_tier": "priority"},
        {"provider": {"usage": "byok"}},
        {"provider": {"only": ["openai"]}},
        {"provider": {"ignore": ["grok"]}},
        {"provider": {"min_privacy": "confidential"}},
        {"route_type": "chat.completions"},
        {"request_fingerprint": ""},
        {"provider": {"max_price": {"prompt": 1}}},
    ],
)
def test_speech_rejects_invalid_admission(
    client: TestClient, speech_key: str, changes: dict[str, Any]
) -> None:
    result = authorize(client, speech_key, **changes)
    assert result.status_code in (400, 422), result.text


@pytest.mark.parametrize(
    "changes",
    [
        {"additional_cost_microdollars": 0},
        {"additional_cost_microdollars": 999999},
        {"route_type": "images"},
        {"route_type": None},
        {"actual_input_tokens": 1},
        {"actual_output_tokens": 1},
    ],
)
@pytest.mark.parametrize("model", ["x-ai/grok-voice-tts-1.0", "qwen/qwen3-tts", "mistralai/voxtral-4b-tts-2603"])
def test_speech_rejects_underbilling_and_route_confusion(
    client: TestClient, speech_key: str, changes: dict[str, Any], model: str
) -> None:
    result = authorize(client, speech_key, model=model)
    assert result.status_code == 200, result.text
    result = client.post(
        "/v1/internal/gateway/settle", json=settlement(result.json()["data"], **changes)
    )
    assert result.status_code == 400, result.text


@pytest.mark.parametrize("model", ["x-ai/grok-voice-tts-1.0", "qwen/qwen3-tts", "mistralai/voxtral-4b-tts-2603"])
def test_speech_refund_accepts_generic_abort(client: TestClient, speech_key: str, model: str) -> None:
    result = authorize(client, speech_key, model=model)
    assert result.status_code == 200, result.text
    result = client.post(
        "/v1/internal/gateway/refund",
        json=settlement(
            result.json()["data"],
            route_type=None,
            additional_cost_microdollars=0,
            error_status=502,
            error_type="speech_provider_error",
        ),
    )
    assert result.status_code == 200, result.text
    assert result.json()["data"]["cost_microdollars"] == 0


def test_speech_quote_rounds_up_and_rejects_boolean() -> None:
    spec = SPEECH_MODELS["x-ai/grok-voice-tts-1.0"]
    assert spec.quote(1) == 16
    assert spec.quote(100) == 1583
    for invalid in (True, -1, 0, 60001):
        with pytest.raises(ValueError):
            spec.quote(invalid)


def test_elevenlabs_and_microsoft_price_parsers() -> None:
    from scripts.pricing.speech import parse_elevenlabs_prices, parse_microsoft_prices

    html = "".join(
        f"<section><h3>{name}</h3><p>Text to Speech</p><p>${price}</p><p>Price per 1K characters</p></section>"
        for name, price in (("v3", "0.08"), ("v4", "0.08"), ("v4 Turbo", "0.04"),
                            ("v3 Conversational", "0.04"), ("v2 Multilingual", "0.08"), ("Flash / Turbo", "0.04"))
    )
    rates = parse_elevenlabs_prices(html)
    assert rates["elevenlabs/eleven-v3"] == 80_000_000
    assert rates["elevenlabs/eleven-v4"] == 80_000_000
    assert rates["elevenlabs/eleven-v4-turbo"] == rates["elevenlabs/eleven-v3-conversational"] == 40_000_000
    assert rates["elevenlabs/eleven-flash-v2"] == 40_000_000
    assert rates["elevenlabs/eleven-flash-v2.5"] == 40_000_000
    for broken in (
        html.replace("1K characters", "1M tokens"),
        html.replace("$0.08", "$0.08 $0.02"),
        html.replace("<h3>v3</h3>", "<h3>v4</h3>"),
    ):
        with pytest.raises(ValueError):
            parse_elevenlabs_prices(broken)
    article = "".join(
        f'<p class="text-lead">{name}: Speech synthesis</p><p>${rate} per 1M characters</p>'
        for name, rate in (("MAI-Voice-2.1", 22), ("MAI-Voice-2.1-Flash", 15))
    )
    assert parse_microsoft_prices(article) == {
        "microsoft/mai-voice-2.1": 22_000_000,
        "microsoft/mai-voice-2.1-flash": 15_000_000,
    }
    with pytest.raises(ValueError):
        parse_microsoft_prices(article.replace("characters", "tokens"))


def test_gemini_discovery_preserves_speech_admission(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from scripts.pricing.base import ProviderPricingResult
    from scripts.pricing.providers import gemini

    model = "google/gemini-3.8-flash-tts"
    path = tmp_path / "manifest.json"
    path.write_text(
        json.dumps(
            {
                "models": [
                    {
                        "id": model,
                        "model_type": "chat",
                        "routable": False,
                        "routable_reason": "awaiting-price",
                    }
                ]
            }
        )
    )
    monkeypatch.setattr(gemini, "MANIFEST_PATH", path)
    monkeypatch.setattr(
        gemini,
        "_DISCOVERED_MANIFEST_ROWS",
        {model: {"id": model, "upstream_id": "gemini-3.8-flash-tts"}},
    )
    result = ProviderPricingResult(slug="gemini", prices={}, source="api")
    gemini.write_provider_manifest(result)
    row = json.loads(path.read_text())["models"][0]
    assert row["routable"] is True and row["model_type"] == "speech"
    assert row["endpoints"] == ["audio/speech"]
    row.update(routable=False, routable_reason="operator-hold")
    path.write_text(json.dumps({"models": [row]}))
    gemini.write_provider_manifest(result)
    assert json.loads(path.read_text())["models"][0]["routable"] is False


def test_speech_enforces_key_limit(client: TestClient, user_headers: dict[str, str]) -> None:
    key = client.post(
        "/v1/keys", headers=user_headers, json={"name": "tiny", "limit": 0.000001}
    ).json()["data"]["hash"]
    response = authorize(client, key)
    assert response.status_code == 402, response.text
    assert response.json()["error"]["type"] == "key_limit_exceeded"


def test_speech_enforces_balance(
    client: TestClient, speech_key: str, user_headers: dict[str, str]
) -> None:
    workspace_id = client.get("/v1/workspaces", headers=user_headers).json()["data"][0]["id"]
    STORE.credit_money[workspace_id].total_credits_microdollars = 0
    response = authorize(client, speech_key)
    assert response.status_code == 402, response.text
    assert response.json()["error"]["type"] == "insufficient_credits"


def test_speech_price_parser_is_unit_strict() -> None:
    from scripts.pricing.speech import parse_character_price

    xai = "<table><tr><td>Pricing</td><td>$15.00 / 1M chars</td></tr></table>"
    mistral = "<table><tr><td>Voxtral TTS</td><td>$0 /M Chars</td><td>$0 /M Chars</td><td>$16 /M Chars</td></tr></table>"
    assert parse_character_price("x-ai/grok-voice-tts-1.0", xai) == 15_000_000
    assert parse_character_price("mistralai/voxtral-mini-tts-2603", mistral) == 16_000_000
    for html in ("", xai.replace("chars", "tokens"), xai + xai.replace("15.00", "30.00")):
        with pytest.raises(ValueError):
            parse_character_price("x-ai/grok-voice-tts-1.0", html)


def test_speech_doc_contract(client: TestClient) -> None:
    operation = client.app.openapi()["paths"]["/audio/speech"]["post"]  # type: ignore[attr-defined]
    assert operation["servers"][0]["url"] == "https://api.trustedrouter.com/v1"
    assert "audio/mpeg" in operation["responses"]["200"]["content"]
    assert "application/json" not in operation["responses"]["200"]["content"]
    assert operation["requestBody"]["content"]["application/json"]["schema"]["required"] == [
        "model",
        "input",
        "voice",
    ]


def test_public_speech_guide_explains_billing_units_and_token_hold(client: TestClient) -> None:
    from bs4 import BeautifulSoup

    from trusted_router.speech import GEMINI_INPUT_LIMIT, GEMINI_OUTPUT_LIMIT

    response = client.get("/docs")
    assert response.status_code == 200
    section = BeautifulSoup(response.text, "html.parser").select_one("#text-to-speech")
    assert section is not None
    text = section.get_text(" ", strip=True)
    assert "xAI, Mistral, ElevenLabs, and Microsoft charge by input characters" in text
    assert "Gemini charges by text-input and audio-output tokens" in text
    assert f"{GEMINI_INPUT_LIMIT:,} text-input and {GEMINI_OUTPUT_LIMIT:,} audio-output tokens" in text
    assert "provider-reported usage" in text
    assert "releases the unused hold" in text
    assert "Charges use input characters, not tokens" not in text


def test_speech_public_prices_use_the_correct_billing_unit(client: TestClient) -> None:
    from trusted_router.dashboard import _model_detail_view, _model_view

    for mid in [mid for mid, spec in LIVE_SPEECH_MODELS.items() if not spec.token_billed]:
        row = _model_view(MODELS[mid], test_mode=True)
        unit = ("/request" if SPEECH_MODELS[mid].request_cost_microdollars else
                "/M UTF-8 bytes" if mid.startswith("fish-audio/") else "/M characters")
        assert str(row["prompt_price"]).endswith(unit)
        assert row["completion_price"] == "Included"
        detail = _model_detail_view(MODELS[mid], test_mode=True)
        assert detail["speech"]
        for endpoint in detail["endpoints"]:
            assert endpoint["prompt_price"] == row["prompt_price"]
        page = client.get(f"/models/{mid}")
        assert page.status_code == 200
        assert unit in page.text


def test_elevenlabs_provider_page_labels_character_limits(client: TestClient) -> None:
    page = client.get("/providers/elevenlabs")
    assert page.status_code == 200
    assert "40000 characters" in page.text
    assert "/M characters" in page.text
    assert "elevenlabs/eleven-flash-v2.5" in page.text


def test_speech_price_refresh_preserves_snapshot_on_failure(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from scripts.pricing import speech

    snapshot = tmp_path / "speech.json"
    before = json.dumps({
        "byte_prices": {},
        "byte_price_unit": "microdollars_per_million_input_bytes",
        "prices": {key: 16_000_000 for key in speech.SOURCES},
        "token_prices": {},
        "request_prices": {},
        "request_price_unit": "microdollars_per_request",
    })
    snapshot.write_text(before)
    monkeypatch.setattr(speech, "SNAPSHOT", snapshot)

    class Response:
        text = "<table><tr><td>Pricing</td><td>$16.00 / 1M chars</td></tr></table>"

        def raise_for_status(self) -> None:
            pass

    monkeypatch.setattr(speech.requests, "get", lambda *args, **kwargs: Response())
    # Only the xAI page shape parses; a strict majority of sources failing
    # publishes nothing, so the last-known-good file is untouched.
    assert speech.refresh() == 1
    assert snapshot.read_text() == before


def test_speech_idempotency_binds_character_count_and_content(
    client: TestClient, speech_key: str
) -> None:
    assert authorize(client, speech_key).status_code == 200
    for changes in ({"speech_input_characters": 101}, {"request_fingerprint": "b" * 64}):
        result = authorize(client, speech_key, **changes)
        assert result.status_code == 409, result.text


@pytest.mark.parametrize("model", [mid for mid, spec in SPEECH_MODELS.items() if spec.token_billed])
def test_gemini_speech_bills_reported_tokens_not_reserved_maximum(
    client: TestClient, speech_key: str, model: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    from trusted_router import catalog

    result = authorize(
        client, speech_key, model=model, estimated_input_tokens=8192, max_output_tokens=16384
    )
    assert result.status_code == 200, result.text
    auth = result.json()["data"]
    assert auth["additional_cost_reservation_microdollars"] == 0
    assert auth["estimated_cost_microdollars"] > 100_000
    stored = STORE.get_gateway_authorization(auth["authorization_id"])
    assert stored is not None and stored.pricing_snapshot is not None
    for changes in (
        {"actual_output_tokens": 0},
        {"actual_output_tokens": 16385},
        {"actual_input_tokens": 8193},
        {"additional_cost_microdollars": 1},
        {"route_type": "chat.completions"},
        {"service_tier": "priority"},
    ):
        body = settlement(auth, actual_input_tokens=6, actual_output_tokens=52)
        body.update(changes)
        rejected = client.post("/v1/internal/gateway/settle", json=body)
        assert rejected.status_code == 400, rejected.text
    body = settlement(auth, actual_input_tokens=6, actual_output_tokens=52)
    endpoint = endpoints_for_model(model)[0]
    # The frozen price contract rounds each metered component independently.
    expected = (
        (6 * endpoint.prompt_price_microdollars_per_million_tokens + 500_000) // 1_000_000
        + (52 * endpoint.completion_price_microdollars_per_million_tokens + 500_000) // 1_000_000
    )
    monkeypatch.setitem(
        catalog.MODEL_ENDPOINTS,
        endpoint.id,
        replace(
            endpoint,
            prompt_price_microdollars_per_million_tokens=50_000_000,
            completion_price_microdollars_per_million_tokens=100_000_000,
        ),
    )
    for _ in range(2):
        response = client.post("/v1/internal/gateway/settle", json=body)
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        assert data["cost_microdollars"] == expected
        assert data["input_tokens"] == 6 and data["output_tokens"] == 52
    page = client.get(f"/models/{model}")
    assert "/M audio tokens" in page.text and "/M characters" not in page.text


def test_gemini_speech_admission_rejects_under_reserved_tokens(
    client: TestClient, speech_key: str
) -> None:
    model = "google/gemini-3.8-flash-tts"
    for changes in (
        {},
        {"estimated_input_tokens": 8192, "max_output_tokens": 1},
        {"estimated_input_tokens": 1, "max_output_tokens": 16384},
        {
            "estimated_input_tokens": 8192,
            "max_output_tokens": 16384,
            "provider": {"min_privacy": "confidential"},
        },
    ):
        assert authorize(client, speech_key, model=model, **changes).status_code == 400


def test_fish_requires_byte_meter(client: TestClient, speech_key: str) -> None:
    from datetime import UTC, datetime

    mid = "fish-audio/s3-pro"
    for count in (None, 99, 401, True, "150"):
        assert authorize(client, speech_key, model=mid, speech_input_bytes=count).status_code in {400, 422}
    assert authorize(client, speech_key, speech_input_bytes=100).status_code == 400
    assert SPEECH_MODELS[mid].quote(4, input_bytes=len("caf\u00e9".encode())) == 80
    assert SPEECH_MODELS[mid].non_token_pricing == {"input_byte": "0.000015825"}
    promo = SPEECH_MODELS["fish-audio/drama-3"]
    assert promo.byte_rate(datetime(2026, 12, 15, 7, 59, 59, tzinfo=UTC)) == 10_000_000
    assert promo.byte_rate(datetime(2026, 12, 15, 8, tzinfo=UTC)) == 50_000_000


def test_gemini_speech_price_schedule() -> None:
    from datetime import date

    from scripts.pricing.speech import parse_gemini_token_prices

    html = "".join(
        f"""<h2>{name}</h2><h3>Standard</h3><table>
    <tr><th></th><th>Free</th><th>Paid Tier, per 1M tokens in USD</th></tr>
    <tr><td>Input price</td><td>Free</td><td>$0.50 (text) through December 31, 2026. $1.00 (text) starting January 1, 2027.</td></tr>
    <tr><td>Output price</td><td>Free</td><td>${rate} (audio) through December 31, 2026. ${rate * 2} (audio) starting January 1, 2027.</td></tr>
    </table><h3>Batch</h3><table><tr><td>Output price</td><td>Free</td><td>$1 (audio)</td></tr></table>"""
        for name, rate in (("Gemini 3.8 Flash TTS", 9), ("Gemini 3.8 Flash-Lite TTS", 6))
    )
    for year, scale in ((2026, 1), (2027, 2)):
        rates = parse_gemini_token_prices(html, today=date(year, 12, 31))
        assert rates["google/gemini-3.8-flash-tts"] == {
            "input": 500_000 * scale,
            "output": 9_000_000 * scale,
        }
    with pytest.raises(ValueError):
        parse_gemini_token_prices(html.replace("per 1M tokens", "per hour"))
