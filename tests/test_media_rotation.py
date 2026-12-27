"""The scheduled checks of the image, speech and transcription routes on sale."""

from __future__ import annotations

import base64
import json
import wave
from datetime import UTC, datetime, timedelta
from io import BytesIO
from typing import Any

import httpx
import pytest

from trusted_router.catalog import MODEL_ENDPOINTS
from trusted_router.image_generation import IMAGE_MODEL_ID_SET
from trusted_router.speech import SPEECH_MODELS
from trusted_router.storage_models import SyntheticProbeSample
from trusted_router.synthetic import media_probes, media_rotation, media_routes
from trusted_router.synthetic.media_routes import MediaRoute
from trusted_router.synthetic.probes import IMAGE_GENERATION_MODEL, SyntheticTarget
from trusted_router.synthetic.route_health import report_media_route_failures
from trusted_router.transcription import TRANSCRIPTION_MODELS

TARGET = SyntheticTarget("canonical", "https://api.trustedrouter.com/v1", "us-central1")
JPEG = b"\xff\xd8\xff" + bytes(2048) + b"\xff\xd9"
_WEBP_BODY = b"WEBPVP8L" + b"\x01" * 2048
WEBP = b"RIFF" + len(_WEBP_BODY).to_bytes(4, "little") + _WEBP_BODY
# 00:17 UTC, when the audio models have their turn; six hours later they do not.
MIDNIGHT_RUN = datetime(2026, 12, 28, 0, 17, tzinfo=UTC)


def _on_sale(model_ids: Any) -> set[str]:
    return {
        endpoint.model_id
        for endpoint in MODEL_ENDPOINTS.values()
        if endpoint.usage_type == "Credits" and endpoint.model_id in model_ids
    }


# --- Which routes are checked -------------------------------------------------


def test_every_media_model_on_sale_is_in_a_rotation() -> None:
    for routes, model_ids in (
        (media_routes.image_routes(), IMAGE_MODEL_ID_SET),
        (media_routes.speech_routes(), SPEECH_MODELS),
        (media_routes.transcription_routes(), TRANSCRIPTION_MODELS),
    ):
        models = [route.model for route in routes]
        assert set(models) == _on_sale(model_ids)
        assert len(models) == len(set(models)) > 10
        for route in routes:
            assert f"{route.model}@{route.provider}/prepaid" in MODEL_ENDPOINTS


def test_an_image_model_that_needs_a_picture_is_left_out(monkeypatch: pytest.MonkeyPatch) -> None:
    # The gateway sells it nowhere today; the text-only request would be refused.
    editor = "decart/lucy-image-2"
    monkeypatch.setattr(media_routes, "prepaid_media_routes", list)
    offered = media_routes.image_routes()
    assert editor in IMAGE_MODEL_ID_SET
    assert editor not in offered
    assert len(offered) == len(IMAGE_MODEL_ID_SET) - 1


def test_a_big_provider_is_spread_over_the_whole_rotation() -> None:
    routes = [MediaRoute(f"big/{n}", "big") for n in range(9)] + [
        MediaRoute("small/a", "small"),
        MediaRoute("other/a", "other"),
        MediaRoute("other/b", "other"),
    ]
    spread = media_routes.spread_by_provider(reversed(routes))
    assert sorted(spread, key=routes.index) == routes
    # Any four turns in a row reach a provider other than the big one.
    assert all(
        any(route.provider != "big" for route in spread[start : start + 4])
        for start in range(len(spread) - 3)
    )


@pytest.mark.parametrize("count", [1, 3, 4, 60, 61])
def test_the_rotation_reaches_every_route_before_repeating(count: int) -> None:
    routes = [MediaRoute(str(n), "p") for n in range(count)]
    runs = -(-count // 4)
    for first in (0, 7, 82_000):
        seen = [
            route
            for slot in range(first, first + runs)
            for route in media_routes.rotation_batch(routes, slot=slot, size=4)
        ]
        assert set(seen) == set(routes)
        assert len(seen) < count + 4
    assert media_routes.rotation_batch(routes, slot=5, size=0) == []
    assert media_routes.rotation_batch([], slot=5, size=4) == []


def test_images_take_turns_every_run_and_audio_every_second_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runs = [MIDNIGHT_RUN + timedelta(hours=6 * n) for n in range(16)]
    assert [media_rotation.audio_due(run) for run in runs[:4]] == [True, False, True, False]
    # The time a run really starts does not matter, only its six-hour slot.
    assert media_rotation.audio_due(MIDNIGHT_RUN + timedelta(hours=5))

    batches = [
        media_rotation.image_routes_due(run, fixed_image_model=IMAGE_GENERATION_MODEL)
        for run in runs
    ]
    assert {len(batch) for batch in batches} == {4}
    drawn = {route.model for batch in batches for route in batch}
    expected = {route.model for route in media_routes.image_routes()} - {IMAGE_GENERATION_MODEL}
    assert drawn == expected, "four days of runs reach every other image model"

    monkeypatch.setenv("TR_SYNTHETIC_IMAGE_ROUTES_PER_RUN", "0")
    assert media_rotation.image_routes_due(runs[0], fixed_image_model="") == []


# --- One request --------------------------------------------------------------


async def _probe(
    probe: Any, model: str, provider: str, answer: httpx.Response | Exception
) -> tuple[SyntheticProbeSample, dict[str, Any]]:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        if isinstance(answer, Exception):
            raise answer
        return answer

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        sample = await probe(
            client,
            TARGET,
            MediaRoute(model, provider),
            monitor_region="us-central1",
            api_key="sk-test",  # noqa: S106 - test placeholder.
            timeout_seconds=30.0,
        )
    assert len(sent) == 1
    assert sent[0].headers["authorization"] == "Bearer sk-test"
    body = json.loads(sent[0].content)
    assert body["model"] == model
    assert body["provider"] == {"only": [provider], "allow_fallbacks": False}
    assert (sample.model, sample.provider) == (model, provider)
    return sample, {"path": sent[0].url.path, **body}


def _image_answer(*images: tuple[str, bytes]) -> httpx.Response:
    return httpx.Response(
        200,
        headers={"x-generation-id": "gen-image"},
        json={
            "data": [
                {"media_type": kind, "b64_json": base64.b64encode(data).decode()}
                for kind, data in images
            ],
            "usage": {"cost": 0.014911},
        },
    )


@pytest.mark.asyncio
async def test_image_route_probe_draws_one_cheap_image_and_keeps_only_metadata() -> None:
    sample, sent = await _probe(
        media_probes.image_route_probe, "x-ai/grok-imagine-image-2.0", "grok",
        _image_answer(("image/jpeg", JPEG)),
    )
    assert sent["path"] == "/v1/images"
    assert (sent["quality"], sent["resolution"]) == ("low", "1K")
    assert sent["metadata"] == {"trustedrouter_synthetic": "true"}
    assert (sample.probe_type, sample.status) == ("image_route", "up")
    assert (sample.generation_id, sample.cost_microdollars) == ("gen-image", 14_911)
    public = json.dumps(sample.public_dict())
    assert "circle" not in public
    assert base64.b64encode(JPEG).decode()[:24] not in public


@pytest.mark.parametrize(
    ("model", "options"),
    [
        ("midjourney/v8.2", {"n": 4, "resolution": "1K"}),
        ("openai/gpt-image-2.5-flare", {"quality": "low", "size": "1024x1024"}),
        ("google/gemini-3.1-flash-image", {"resolution": "512"}),
        ("bytedance-seed/seedream-5-0-pro", {"resolution": "2K"}),
    ],
)
def test_image_request_is_the_cheapest_the_model_takes(model: str, options: dict[str, Any]) -> None:
    request = media_probes.image_request(model)
    assert {k: v for k, v in request.items() if k not in {"prompt", "metadata"}} == options


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "images", "status"),
    [
        ("recraft/recraftv4", [("image/webp", WEBP)], "up"),
        ("recraft/recraftv4", [("image/webp", WEBP[:-1])], "down"),
        ("recraft/recraftv4", [("image/webp", JPEG)], "down"),
        ("recraft/recraftv4", [("image/jpeg", JPEG[:-2])], "down"),
        ("recraft/recraftv4", [("text/html", b"<html>" * 400)], "down"),
        ("recraft/recraftv4", [], "down"),
        # Midjourney bills one job of four pictures.
        ("midjourney/v8.2", [("image/jpeg", JPEG)] * 4, "up"),
        ("midjourney/v8.2", [("image/jpeg", JPEG)] * 3, "down"),
        ("midjourney/v8.2", [("image/jpeg", JPEG)] * 3 + [("image/jpeg", b"")], "down"),
    ],
)
async def test_image_route_probe_needs_whole_pictures(
    model: str, images: list[tuple[str, bytes]], status: str
) -> None:
    sample, _ = await _probe(
        media_probes.image_route_probe, model, "any", _image_answer(*images)
    )
    assert sample.status == status
    assert sample.error_type == (None if status == "up" else "invalid_image_payload")


def test_the_speech_sentence_suits_every_model() -> None:
    # MiniMax takes printable ASCII without angle brackets only.
    text = media_probes.SPOKEN_TEXT
    assert text.isascii()
    assert text.isprintable()
    assert not {"<", ">"} & set(text)
    assert len(text) <= min(spec.max_characters for spec in SPEECH_MODELS.values())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "audio_format", "audio"),
    [
        ("fish-audio/s2-pro", "wav", b"RIFF\x00\x00\x00\x00WAVE" + b"\x01" * 20_000),
        ("elevenlabs/eleven-v4", "pcm", b"\x01" * 20_000),
        ("minimax/speech-2.8-hd", "mp3", b"ID3" + b"\x01" * 5_000),
    ],
)
async def test_speech_route_probe_uses_the_model_own_voice_and_format(
    model: str, audio_format: str, audio: bytes
) -> None:
    spec = SPEECH_MODELS[model]
    sample, sent = await _probe(
        media_probes.speech_route_probe, model, spec.provider,
        httpx.Response(
            200, content=audio, headers={"x-usage-cost": "0.001857", "x-generation-id": "gen-s"}
        ),
    )
    assert sent["path"] == "/v1/audio/speech"
    assert (sent["voice"], sent["response_format"]) == (spec.voices[0], audio_format)
    assert (sample.probe_type, sample.status) == ("speech_route", "up")
    assert (sample.generation_id, sample.cost_microdollars) == ("gen-s", 1_857)
    assert "fox" not in json.dumps(sample.public_dict())


@pytest.mark.parametrize(
    ("audio_format", "audio"),
    [
        ("wav", b""),
        ("wav", b"RIFF\x00\x00\x00\x00WAVE" + bytes(20_000)),  # silence
        ("wav", b"\x01" * 20_000),
        ("wav", b"RIFF\x00\x00\x00\x00WAVE" + b"\x01" * 9_000),  # a click, not a sentence
        ("pcm", bytes(20_000)),
        ("pcm", b"\x01" * 9_000),
        ("mp3", b'{"error":"no"}' * 500),
        ("mp3", b"\xff\xfb" + b"\x01" * 100),
    ],
)
def test_broken_audio_is_not_speech(audio_format: str, audio: bytes) -> None:
    assert media_probes.valid_speech(audio, audio_format) is False


def test_the_recording_is_what_every_transcription_model_accepts() -> None:
    # Chirp 3 takes a mono WAV only, and at most 59 seconds.
    with wave.open(BytesIO(media_probes.media_file("fox.wav"))) as clip:
        assert (clip.getnchannels(), clip.getsampwidth(), clip.getframerate()) == (1, 2, 16_000)
        assert 2 < clip.getnframes() / clip.getframerate() < 5


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "status"),
    [("The quick brown FOX jumps over the lazy dog.", "up"), ("Thank you.", "down"), (None, "down")],
)
async def test_transcription_route_probe_needs_the_right_words(text: Any, status: str) -> None:
    sample, sent = await _probe(
        media_probes.transcription_route_probe, "openai/whisper-1", "openai",
        httpx.Response(200, json={"text": text, "usage": {"cost": 0.000422}}),
    )
    assert sent["path"] == "/v1/audio/transcriptions"
    assert base64.b64decode(sent["input_audio"]["data"]) == media_probes.media_file("fox.wav")
    # The endpoint refuses a field that it does not know.
    assert set(sent) - {"path"} == {"model", "input_audio", "response_format", "provider"}
    assert (sample.probe_type, sample.status) == ("transcription_route", status)
    assert sample.cost_microdollars == 422
    assert "fox" not in json.dumps(sample.public_dict()).casefold()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "http_status", "error_type"),
    [
        (httpx.Response(502, json={"error": {"message": "private detail"}}), 502, "speech_http_502"),
        (httpx.ConnectError("private detail"), None, "ConnectError"),
        (httpx.ReadTimeout("private detail"), None, "ReadTimeout"),
    ],
)
async def test_a_failed_request_is_down_without_the_error_text(
    answer: Any, http_status: int | None, error_type: str
) -> None:
    sample, _ = await _probe(media_probes.speech_route_probe, "fish-audio/s2-pro", "fish-audio", answer)
    assert (sample.status, sample.http_status) == ("down", http_status)
    assert sample.error_type == error_type
    assert "private detail" not in json.dumps(sample.public_dict())


@pytest.mark.parametrize("cost", [None, "", "NaN", "Infinity", -1, "free"])
def test_an_unreadable_cost_counts_as_nothing(cost: Any) -> None:
    assert media_probes._microdollars(cost) == 0


# --- One run ------------------------------------------------------------------


def _sample(
    route: MediaRoute, status: str = "up", *, kind: str = "speech", **fields: Any
) -> SyntheticProbeSample:
    return SyntheticProbeSample(
        id=f"syn-{kind}-{route.model}-{status}",
        probe_type=f"{kind}_route",
        target="canonical",
        target_url="https://api.trustedrouter.com/v1/audio/speech",
        monitor_region="us-central1",
        status=status,
        provider=route.provider,
        model=route.model,
        **fields,
    )


@pytest.mark.asyncio
async def test_only_a_failed_route_is_tried_a_second_time() -> None:
    good, flaky, broken = (MediaRoute(name, name) for name in ("good", "flaky", "broken"))
    tries: list[str] = []

    async def probe(route: MediaRoute, **_: Any) -> SyntheticProbeSample:
        tries.append(route.model)
        up = route is good or (route is flaky and tries.count("flaky") == 2)
        return _sample(route, "up" if up else "down")

    samples = await media_rotation.check_routes(
        probe, [good, flaky, broken], concurrency=1, retry_delay_seconds=0
    )
    assert [(sample.model, sample.status) for sample in samples] == [
        ("good", "up"), ("flaky", "down"), ("flaky", "up"), ("broken", "down"), ("broken", "down"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("ingest_status", [200, 500])
async def test_a_run_stores_images_and_audio_apart(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], ingest_status: int
) -> None:
    probed: dict[str, list[str]] = {}
    stored: list[list[SyntheticProbeSample]] = []

    def fake(kind: str) -> Any:
        async def probe(route: MediaRoute, **args: Any) -> SyntheticProbeSample:
            assert args["target"] is TARGET
            assert args["timeout_seconds"] > 0
            probed.setdefault(kind, []).append(route.model)
            return _sample(route, "down" if route.provider == "fish-audio" else "up", kind=kind)
        return probe

    for kind in ("image", "speech", "transcription"):
        monkeypatch.setattr(media_rotation, f"{kind}_route_probe", fake(kind))

    async def ingest(samples: list[SyntheticProbeSample]) -> int:
        stored.append(samples)
        return ingest_status

    async def run(now: datetime) -> bool:
        async with httpx.AsyncClient() as client:
            return await media_rotation.run_media_rotation(
                client, TARGET, now=now, fixed_image_model=IMAGE_GENERATION_MODEL,
                monitor_region="us-central1", api_key="sk-test",  # noqa: S106 - test placeholder.
                ingest=ingest, retry_delay_seconds=0,
            )

    # A broken route does not fail the run; a result that was not stored does.
    assert await run(MIDNIGHT_RUN) is (ingest_status == 200)
    assert len(probed["image"]) == 4
    assert set(probed["speech"]) == {route.model for route in media_routes.speech_routes()}
    assert set(probed["transcription"]) == {
        route.model for route in media_routes.transcription_routes()
    }
    assert sorted({sample.probe_type for sample in batch} == {"image_route"} for batch in stored) == [
        False, True,
    ]
    printed = {line["rotation"]: line for line in map(json.loads, capsys.readouterr().out.splitlines())}
    assert printed["image"]["failed"] == []
    assert any("fish-audio/" in failure for failure in printed["audio"]["failed"])

    probed.clear()
    stored.clear()
    await run(MIDNIGHT_RUN + timedelta(hours=6))
    assert set(probed) == {"image"}
    assert len(stored) == 1


# --- What a result may change -------------------------------------------------


@pytest.fixture
def alerts(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, list[str]]]:
    seen: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(
        "trusted_router.synthetic.alerts.ops_alert",
        lambda message, *, fingerprint, tags=None: seen.append((message, fingerprint)),
    )
    return seen


A1, A2, B1, B2, C1 = (
    MediaRoute(f"{name}/{n}", name)
    for name, n in (("a", 1), ("a", 2), ("b", 1), ("b", 2), ("c", 1))
)


def test_one_broken_route_is_one_alert(alerts: list[tuple[str, list[str]]]) -> None:
    report_media_route_failures([
        _sample(A1), _sample(A2, "down"), _sample(A2, "up"),
        _sample(B1), _sample(B2, "down"),
        _sample(B2, "down", error_type="speech_http_502", http_status=502),
    ])
    assert alerts == [(
        "media-route-check: b speech_route failed twice: b/2 (speech_http_502, HTTP 502)",
        ["media-route-check", "b", "speech_route", "b/2"],
    )]


def test_a_provider_that_is_down_is_one_alert(alerts: list[tuple[str, list[str]]]) -> None:
    # Speech and transcription both: one provider, one cause.
    report_media_route_failures([
        _sample(A1), _sample(A2),
        _sample(B1, "down"), _sample(B2, "down", kind="transcription"),
        _sample(C1, "down"),
    ])
    assert [fingerprint for _, fingerprint in alerts] == [
        ["media-route-check", "b"],
        ["media-route-check", "c", "speech_route", "c/1"],
    ]
    assert "all 2 b routes checked failed twice" in alerts[0][0]


def test_everything_down_is_one_alert(alerts: list[tuple[str, list[str]]]) -> None:
    report_media_route_failures([_sample(route, "down") for route in (A1, A2, B1, B2, C1)])
    assert [fingerprint for _, fingerprint in alerts] == [["media-route-check", "all"]]


def test_other_samples_never_raise_a_media_alert(alerts: list[tuple[str, list[str]]]) -> None:
    other = _sample(A1, "down")
    other.probe_type = "video_generation"
    report_media_route_failures([other, _sample(B1)])
    assert alerts == []


@pytest.mark.parametrize("kind", ["image", "speech", "transcription"])
def test_a_route_result_changes_nothing_public(kind: str) -> None:
    """One small provider's failure must not turn a status row red, and a
    success must not hide a monitor that stopped."""
    from trusted_router.config import Settings
    from trusted_router.synthetic.alerts import alert_on_failure_streak
    from trusted_router.synthetic.components import (
        OPS_PROBE_TYPES,
        sample_component_ids,
        sample_slo_class_ids,
    )
    from trusted_router.synthetic.status import status_snapshot

    sample = _sample(A1, "down", kind=kind)
    assert sample.probe_type in OPS_PROBE_TYPES
    assert sample_component_ids(sample) == []
    assert sample_slo_class_ids(sample) == []

    class NoStore:
        def __getattr__(self, name: str) -> Any:
            raise AssertionError("samples in a row are different routes: no streak to read")

    assert alert_on_failure_streak(NoStore(), sample) is False

    settings = Settings(environment="test", sentry_dsn=None)
    now = datetime.now(UTC)
    without = status_snapshot([], settings=settings, now=now)
    assert json.dumps(status_snapshot([sample], settings=settings, now=now), default=str) == (
        json.dumps(without, default=str)
    )


def test_text_checks_leave_image_models_to_the_image_check() -> None:
    from trusted_router.catalog import MODELS
    from trusted_router.image_generation import IMAGE_MODEL_ID_SET
    from trusted_router.probed_routes import probed_routes

    asked_for_text = {model for _, model in probed_routes()}
    assert asked_for_text
    assert not asked_for_text & IMAGE_MODEL_ID_SET
    makers = {m.id for m in MODELS.values() if m.supports_chat and "image" in m.output_modalities}
    assert makers, "no chat model makes images any more: drop the rule in probed_routes"
    assert makers <= IMAGE_MODEL_ID_SET
