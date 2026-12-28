"""The scheduled checks of the image, speech and transcription routes on sale."""

from __future__ import annotations

import base64
import json
import re
import wave
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image

from trusted_router.catalog import MODEL_ENDPOINTS, endpoints_for_model
from trusted_router.config import Settings
from trusted_router.image_generation import IMAGE_MODEL_ID_SET
from trusted_router.speech import SPEECH_MODELS
from trusted_router.storage_models import SyntheticProbeSample
from trusted_router.synthetic import media_probes, media_rotation, media_routes
from trusted_router.synthetic.media_routes import MediaRoute
from trusted_router.synthetic.probes import SyntheticTarget
from trusted_router.synthetic.route_health import report_media_route_failures
from trusted_router.synthetic.status import status_snapshot
from trusted_router.transcription import TRANSCRIPTION_MODELS

ROOT = Path(__file__).resolve().parents[1]
TARGET = SyntheticTarget("canonical", "https://api.trustedrouter.com/v1", "us-central1")
JPEG = b"\xff\xd8\xff" + bytes(2048) + b"\xff\xd9"
_WEBP_BODY = b"WEBPVP8L" + b"\x01" * 2048
WEBP = b"RIFF" + len(_WEBP_BODY).to_bytes(4, "little") + _WEBP_BODY


def _wav(sound: bytes, *, size: int | None = None, after: bytes = b"") -> bytes:
    """A WAV with an encoder's note before the sound, which names it "data"."""
    note = b"LIST" + (12).to_bytes(4, "little") + b"INFOmetadata"
    length = len(sound) if size is None else size
    return (
        b"RIFF" + bytes(4) + b"WAVEfmt " + (16).to_bytes(4, "little") + b"\x01" * 16
        + note + b"data" + length.to_bytes(4, "little") + sound + after
    )


# 6,000 bytes of tag.
_ID3 = b"ID3\x04\x00\x00" + bytes([0, 0, 6000 >> 7, 6000 & 127]) + b"\x01" * 6_000
# 00:17 UTC, when both an image model and an audio model have their turn.
MIDNIGHT_RUN = datetime(2026, 12, 28, 0, 17, tzinfo=UTC)


def _on_sale(model_ids: Any) -> set[str]:
    return {
        model_id
        for model_id in model_ids
        if any(endpoint.usage_type == "Credits" for endpoint in endpoints_for_model(model_id))
    }


# --- Which routes are checked -------------------------------------------------


@pytest.mark.live_catalog
def test_every_media_model_on_sale_is_in_a_rotation() -> None:
    for routes, model_ids in (
        (media_routes.image_routes(), IMAGE_MODEL_ID_SET),
        (media_routes.audio_routes(), {*SPEECH_MODELS, *TRANSCRIPTION_MODELS}),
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


def test_an_image_every_six_hours_and_audio_every_four() -> None:
    """At the hours the deploy scripts schedule, every model has its turn
    before any has a second one."""
    lib = (ROOT / "scripts/deploy/_lib.sh").read_text()
    [(minute, hours)] = re.findall(r'^MEDIA_CHECK_SCHEDULE="(\d+) ([\d,]+) \* \* \*"$', lib, re.M)
    starts = [int(hour) for hour in hours.split(",")]

    assert (media_rotation.IMAGE_EVERY_HOURS, media_rotation.AUDIO_EVERY_HOURS) == (6, 4)
    for routes, every in ((media_routes.image_routes(), 6), (media_routes.audio_routes(), 4)):
        def due(now: datetime, routes: Any = routes, every: int = every) -> list[MediaRoute]:
            return media_rotation.in_turn(routes, now, every_hours=every)

        assert [hour for hour in range(24) if due(MIDNIGHT_RUN.replace(hour=hour))] == [
            hour for hour in starts if hour % every == 0
        ] == list(range(0, 24, every))
        turns = [
            due(MIDNIGHT_RUN + timedelta(days=day, hours=hour - 0, minutes=int(minute) - 17))
            for day in range(len(routes)) for hour in starts
        ]
        order = [turn[0] for turn in turns if turn][:len(routes)]
        assert sorted(order, key=str) == sorted(routes, key=str)
    # No run without something to do.
    assert all(hour % 6 == 0 or hour % 4 == 0 for hour in starts)


def test_a_turn_is_told_in_utc_and_nothing_on_sale_is_nothing_due() -> None:
    routes = [MediaRoute("a", "a"), MediaRoute("b", "b")]
    pacific = MIDNIGHT_RUN.astimezone(timezone(timedelta(hours=-8)))
    assert media_rotation.in_turn(routes, pacific, every_hours=6) == media_rotation.in_turn(
        routes, MIDNIGHT_RUN, every_hours=6
    )
    assert media_rotation.in_turn([], MIDNIGHT_RUN, every_hours=6) == []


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
        ("fish-audio/s2-pro", "wav", _wav(b"\x01" * 20_000)),
        # A stream does not know its length.
        ("fish-audio/s2-pro", "wav", _wav(b"\x01" * 20_000, size=0)),
        ("fish-audio/s2-pro", "wav", _wav(b"\x01" * 20_000, size=0xFFFFFFFF)),
        ("elevenlabs/eleven-v4", "pcm", b"\x01" * 20_000),
        ("minimax/speech-2.8-hd", "mp3", b"\xff\xfb" + b"\x01" * 5_000),
        ("minimax/speech-2.8-hd", "mp3", _ID3 + b"\xff\xfb" + b"\x01" * 5_000),
        # The same tag, whose flag announces a footer of ten bytes.
        (
            "minimax/speech-2.8-hd", "mp3",
            _ID3[:5] + b"\x10" + _ID3[6:] + b"3DI" + bytes(7) + b"\xff\xfb" + b"\x01" * 5_000,
        ),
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


@pytest.mark.asyncio
@pytest.mark.parametrize(("price", "status"), [("0.15825", "up"), ("0.15000", "down")])
async def test_music_check_uses_audio_turn_and_checks_track_price(price: str, status: str) -> None:
    model = "tencent/mureka-music-v9.5"
    assert MediaRoute(model, "tencent") in media_routes.audio_routes()
    sample, sent = await _probe(
        media_probes.music_route_probe, model, "tencent",
        httpx.Response(
            200, content=b"\xff\xfb" + bytes(6000),
            headers={"content-type": "audio/mpeg", "x-usage-cost": price, "x-generation-id": "gen-m"},
        ),
    )
    assert sent["path"] == "/v1/audio/music"
    assert sent["response_format"] == "mp3"
    assert (sample.probe_type, sample.status) == ("music_route", status)
    assert sent["input"] not in json.dumps(sample.public_dict())


@pytest.mark.parametrize(
    ("audio_format", "audio"),
    [
        ("wav", b""),
        ("wav", _wav(bytes(20_000))),  # silence
        ("wav", _wav(bytes(20_000), after=b"LIST\x04\x00\x00\x00name")),
        ("wav", _wav(b"")),
        ("wav", b"RIFF" + bytes(4) + b"WAVEfmt "),
        ("wav", b"\x01" * 20_000),
        ("wav", _wav(b"\x01" * 9_000)),  # a click, not a sentence
        ("pcm", bytes(20_000)),
        ("pcm", b"\x01" * 9_000),
        ("mp3", b'{"error":"no"}' * 500),
        ("mp3", b"\xff\xfb" + b"\x01" * 100),
        ("mp3", _ID3),  # a tag and no sound
        ("mp3", b"ID3"),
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
        (httpx.Response(502, json={"error": {"type": "private detail"}}), 502, "speech_http_502"),
        (httpx.Response(429, json={"error": {"type": "rate_limited"}}), 429, "speech_rate_limited"),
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


class Run:
    """Runs the rotation with models that work, fail once ("flaky") or fail."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, ingest_status: int = 200) -> None:
        self.tries: list[tuple[str, str]] = []
        self.stored: list[list[SyntheticProbeSample]] = []
        self.ingest_status = ingest_status
        self.monkeypatch = monkeypatch
        for kind in ("image", "speech", "transcription"):
            monkeypatch.setattr(media_rotation, f"{kind}_route_probe", self._probe(kind))

    def _probe(self, kind: str) -> Any:
        async def probe(*, route: MediaRoute, **args: Any) -> SyntheticProbeSample:
            assert args["target"] is TARGET
            assert args["timeout_seconds"] > 0
            self.tries.append((kind, route.model))
            up = "good" in route.model or (
                "flaky" in route.model and self.tries.count((kind, route.model)) == 2
            )
            return _sample(route, "up" if up else "down", kind=kind, cost_microdollars=10)
        return probe

    async def __call__(self, *, images: list[MediaRoute], audio: list[MediaRoute],
                       now: datetime = datetime(1970, 1, 1, tzinfo=UTC)) -> bool:
        # At the first hour of 1970 the first of each list has its turn.
        self.monkeypatch.setattr(media_rotation, "image_routes", lambda: images)
        self.monkeypatch.setattr(media_rotation, "audio_routes", lambda: audio)

        async def ingest(samples: list[SyntheticProbeSample]) -> int:
            self.stored.append(samples)
            return self.ingest_status

        async with httpx.AsyncClient() as client:
            return await media_rotation.run_media_rotation(
                client, TARGET, now=now, monitor_region="us-central1",
                api_key="sk-test",  # noqa: S106 - test placeholder.
                ingest=ingest, retry_delay_seconds=0,
            )

    def results(self) -> list[tuple[str, str | None, str]]:
        [batch] = self.stored
        return [(sample.probe_type, sample.model, sample.status) for sample in batch]


SPEECH, HEARD = "fish-audio/s2-pro", "openai/whisper-1"


@pytest.mark.asyncio
@pytest.mark.parametrize("ingest_status", [200, 500])
async def test_a_picture_feeds_the_public_row_and_all_results_are_one_batch(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], ingest_status: int
) -> None:
    run = Run(monkeypatch, ingest_status=ingest_status)
    # A broken route does not fail the run; a result that was not stored does.
    assert await run(
        images=[MediaRoute("flaky", "a"), MediaRoute("good", "b")], audio=[MediaRoute(SPEECH, "fish-audio")],
    ) is (ingest_status == 200)
    assert run.results() == [
        ("image_route", "flaky", "down"), ("image_generation", "flaky", "up"),
        ("speech_route", SPEECH, "down"), ("speech_route", SPEECH, "down"),
    ]
    printed = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [(line["model"], line["status"], line["attempts"], line["total_cost_microdollars"])
            for line in printed] == [("flaky", "up", 2, 20), (SPEECH, "down", 2, 20)]


@pytest.mark.asyncio
async def test_one_provider_that_fails_does_not_turn_the_public_row_red(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = Run(monkeypatch)
    await run(
        images=[MediaRoute("broken", "a"), MediaRoute("good-same", "a"), MediaRoute("good", "b")],
        audio=[MediaRoute(HEARD, "openai")],
    )
    assert run.results() == [
        ("image_route", "broken", "down"), ("image_route", "broken", "down"),
        ("image_generation", "good", "up"),
        ("transcription_route", HEARD, "down"), ("transcription_route", HEARD, "down"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("others", [[], [MediaRoute("broken-too", "b")]])
async def test_the_public_row_is_red_when_no_provider_makes_a_picture(
    monkeypatch: pytest.MonkeyPatch, others: list[MediaRoute],
) -> None:
    run = Run(monkeypatch)
    await run(images=[MediaRoute("broken", "a"), *others], audio=[])
    last = (others or [MediaRoute("broken", "a")])[-1].model
    # One result for the row, whatever it took to find out.
    assert run.results()[-2:] == [("image_route", last, "down"), ("image_generation", last, "down")]
    assert [kind for kind, _, _ in run.results()].count("image_generation") == 1

    # Red at once, not only when the hourly totals take over.
    now = datetime.now(UTC)
    snapshot = status_snapshot(
        [replace(sample, created_at=now.isoformat()) for sample in reversed(run.stored[0])],
        settings=Settings(environment="test", sentry_dsn=None), now=now,
    )
    [row] = [row for row in snapshot["components"] if row["id"] == "image_generation"]
    assert row["status"] == "down"


@pytest.mark.asyncio
async def test_a_run_between_turns_asks_for_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    run = Run(monkeypatch)
    now = MIDNIGHT_RUN + timedelta(hours=1)
    assert await run(images=[MediaRoute("good", "a")], audio=[MediaRoute(SPEECH, "b")], now=now) is True
    assert (run.tries, run.stored) == ([], [])


# --- What a result may change -------------------------------------------------


@pytest.fixture
def alerts(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, list[str]]]:
    seen: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(
        "trusted_router.synthetic.alerts.ops_alert",
        lambda message, *, fingerprint, tags=None: seen.append((message, fingerprint)),
    )
    return seen


A, B, C = (MediaRoute(f"{name}/1", name) for name in "abc")


def test_a_route_that_failed_both_tries_is_one_alert(alerts: list[tuple[str, list[str]]]) -> None:
    report_media_route_failures([
        # Its second try worked, and is stored as "image_generation".
        _sample(A, "down", kind="image"),
        _sample(B, "down"), _sample(B, "up"),
        _sample(C, "down"), _sample(C, "down", error_type="speech_http_502", http_status=502),
    ])
    assert alerts == [(
        "media-route-check: c speech_route failed twice: c/1 (speech_http_502, HTTP 502)",
        ["media-route-check", "c", "speech_route", "c/1"],
    )]


def test_music_alerts_on_its_only_try(alerts: list[tuple[str, list[str]]]) -> None:
    """A second try would pay for a second piece, so there is none to wait for."""
    failed = _sample(A, "down", kind="music", error_type="invalid_music_payload", http_status=200)
    report_media_route_failures([failed])
    report_media_route_failures([_sample(B, kind="music")])
    assert alerts == [(
        "media-route-check: a music_route failed: a/1 (invalid_music_payload, HTTP 200)",
        ["media-route-check", "a", "music_route", "a/1"],
    )]


def test_other_samples_never_raise_a_media_alert(alerts: list[tuple[str, list[str]]]) -> None:
    other = _sample(A, "down")
    other.probe_type = "video_generation"
    report_media_route_failures([other, _sample(B)])
    assert alerts == []


@pytest.mark.parametrize("kind", ["image", "speech", "transcription"])
def test_a_route_result_changes_nothing_public(kind: str) -> None:
    """One small provider's failure must not turn a status row red, and a
    success must not hide a monitor that stopped."""
    from trusted_router.synthetic.alerts import alert_on_failure_streak
    from trusted_router.synthetic.components import (
        OPS_PROBE_TYPES,
        sample_component_ids,
        sample_slo_class_ids,
    )

    sample = _sample(A, "down", kind=kind)
    assert sample.probe_type in OPS_PROBE_TYPES
    assert sample_component_ids(sample) == []
    assert sample_slo_class_ids(sample) == []

    class NoStore:
        def __getattr__(self, name: str) -> Any:
            raise AssertionError("samples in a row are different routes: no streak to read")

    assert alert_on_failure_streak(NoStore(), sample) is False

    settings = Settings(environment="test", sentry_dsn=None)
    now = datetime.now(UTC)
    # The time of the answer is the wall clock's.
    without, with_sample = (
        {**status_snapshot(samples, settings=settings, now=now), "generated_at": None}
        for samples in ([], [sample])
    )
    assert json.dumps(with_sample, default=str) == json.dumps(without, default=str)


@pytest.mark.live_catalog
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


def test_the_reference_picture_is_a_blue_square_on_white() -> None:
    head, _, data = media_probes.source_frame().partition(",")
    assert head == "data:image/png;base64"
    drawn = Image.open(BytesIO(base64.b64decode(data, validate=True)))
    drawn.load()
    expected = Image.new("RGB", (960, 540), "white")
    expected.paste("blue", (320, 110, 640, 430))
    assert (drawn.format, drawn.mode, drawn.size) == ("PNG", "RGB", (960, 540))
    assert drawn.tobytes() == expected.tobytes()
