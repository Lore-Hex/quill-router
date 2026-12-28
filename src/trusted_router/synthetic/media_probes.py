"""One small paid request to one image, speech or transcription route.

Each probe judges the answer (a real picture, real audio, the right words) and
keeps only metadata: never the picture, the audio or the transcript.
"""

from __future__ import annotations

import asyncio
import base64
import struct
import time
import zlib
from collections.abc import Callable
from decimal import Decimal, InvalidOperation
from functools import cache
from pathlib import Path
from typing import Any

import httpx

from trusted_router import tencent_media
from trusted_router.image_generation import IMAGE_JOB_COUNTS, image_supported_parameters
from trusted_router.speech import SPEECH_MODELS
from trusted_router.storage_models import SyntheticProbeSample
from trusted_router.synthetic.media_routes import MediaRoute
from trusted_router.synthetic.probes import (
    SyntheticTarget,
    _api_url,
    _auth_headers,
    _connect_host_request,
    _elapsed_ms,
    _json_object,
    _probe_response_error,
    _sample,
    _valid_image_data_url,
)

# Printable ASCII: MiniMax takes nothing else.
SPOKEN_TEXT = "The quick brown fox jumps over the lazy dog."
# media/fox.wav is SPOKEN_TEXT read by Kokoro (Apache-2.0), 3.3 s, 16 kHz mono.
_HEARD_WORD = "fox"
_IMAGE_PROMPT = "One solid red circle centered on a plain white background."
_SYNTHETIC_METADATA = {"trustedrouter_synthetic": "true"}
# About a third of a second of 16-bit 24 kHz audio, and of a 96 kbit/s MP3. The
# sentence takes over two seconds to say.
_MIN_PCM_BYTES = 16_000
_MIN_MP3_BYTES = 4_000
_MIN_WEBP_BYTES = 1_024

# (is the answer good, what it cost in USD)
Verdict = tuple[bool, Any]


@cache
def media_file(name: str) -> bytes:
    return (Path(__file__).parent / "media" / name).read_bytes()


async def image_route_probe(
    client: httpx.AsyncClient, target: SyntheticTarget, route: MediaRoute, **context: Any
) -> SyntheticProbeSample:
    def judge(response: httpx.Response) -> Verdict:
        payload = _json_object(response)
        images = payload.get("data")
        good = (
            isinstance(images, list)
            and len(images) == IMAGE_JOB_COUNTS.get(route.model, 1)
            and all(isinstance(image, dict) and valid_image(image) for image in images)
        )
        return good, _usage_cost(payload)

    return await _probe(
        client, target, route, kind="image", path="/images", body=image_request(route.model),
        judge=judge, **context,
    )


def valid_image(image: dict[str, Any]) -> bool:
    media_type, encoded = str(image.get("media_type")), str(image.get("b64_json"))
    if media_type != "image/webp":
        return _valid_image_data_url(f"data:{media_type};base64,{encoded}")
    try:
        data = base64.b64decode(encoded, validate=True)
    except ValueError:
        return False
    # The RIFF header states the length of all that follows it, so a picture
    # cut short is refused.
    whole = len(data) == int.from_bytes(data[4:8], "little") + 8
    return whole and data[:4] == b"RIFF" and data[8:12] == b"WEBP" and len(data) >= _MIN_WEBP_BYTES


@cache
def source_frame() -> str:
    """Synthetic reference: a blue square on a white 960x540 frame, as a PNG.

    Drawn by hand because the production image has no Pillow (a dev dependency).
    """
    white, blue = b"\xff\xff\xff", b"\x00\x00\xff"
    plain = b"\x00" + white * 960
    square = b"\x00" + white * 320 + blue * 320 + white * 320

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 960, 540, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(plain * 110 + square * 320 + plain * 110))
        + chunk(b"IEND", b"")
    )
    return "data:image/png;base64," + base64.b64encode(png).decode("ascii")


def image_request(model: str) -> dict[str, Any]:
    """The cheapest text-to-image request the model accepts."""
    parameters = image_supported_parameters(model)
    body: dict[str, Any] = {"prompt": _IMAGE_PROMPT, "metadata": _SYNTHETIC_METADATA}
    if model == tencent_media.HIDREAM_EDIT:
        body["prompt"] = "Turn the blue square green."
        body["input_references"] = [{"type": "image_url", "image_url": {"url": source_frame()}}]
    if model in IMAGE_JOB_COUNTS:
        body["n"] = IMAGE_JOB_COUNTS[model]
    if "low" in parameters.get("quality", {}).get("values", ()):  # type: ignore[operator]
        body["quality"] = "low"
    if resolutions := parameters.get("resolution", {}).get("values"):
        body["resolution"] = resolutions[0]  # type: ignore[index]
    elif "1024x1024" in parameters.get("size", {}).get("values", ()):  # type: ignore[operator]
        body["size"] = "1024x1024"
    return body


async def music_route_probe(
    client: httpx.AsyncClient, target: SyntheticTarget, route: MediaRoute, **context: Any
) -> SyntheticProbeSample:
    def judge(response: httpx.Response) -> Verdict:
        cost = response.headers.get("x-usage-cost")
        return (response.headers.get("content-type", "").split(";")[0] == "audio/mpeg"
                and valid_speech(response.content, "mp3")
                and _microdollars(cost) == SPEECH_MODELS[route.model].customer_request_price), cost

    return await _probe(
        client, target, route, kind="music", path="/audio/music",
        body={"input": "Original ambient piece, irregular soft glass percussion and slow fading synth. No vocals.",
              "response_format": "mp3", "metadata": _SYNTHETIC_METADATA},
        judge=judge, **context,
    )


async def speech_route_probe(
    client: httpx.AsyncClient, target: SyntheticTarget, route: MediaRoute, **context: Any
) -> SyntheticProbeSample:
    spec = SPEECH_MODELS[route.model]
    audio_format = spec.default_response_format or spec.formats[0]
    return await _probe(
        client, target, route, kind="speech", path="/audio/speech",
        body={
            "input": SPOKEN_TEXT,
            "voice": spec.voices[0],
            "response_format": audio_format,
            "metadata": _SYNTHETIC_METADATA,
        },
        judge=lambda response: (
            valid_speech(response.content, audio_format),
            response.headers.get("x-usage-cost"),
        ),
        **context,
    )


def valid_speech(audio: bytes, audio_format: str) -> bool:
    if audio_format == "mp3":
        if audio[:3] == b"ID3" and len(audio) > 10:
            # A tag comes first; its length has seven bits in each byte, and
            # leaves out the header and the footer that a flag announces.
            length = sum((byte & 127) << 7 * (3 - n) for n, byte in enumerate(audio[6:10]))
            audio = audio[10 + length + (10 if audio[5] & 0x10 else 0) :]
        # An MPEG frame starts with eleven set bits.
        return audio[:1] == b"\xff" and audio[1:2] >= b"\xe0" and len(audio) >= _MIN_MP3_BYTES
    if audio_format == "wav":
        audio = _wav_sound(audio)
    # Silence is as broken as no audio at all.
    return len(audio) >= _MIN_PCM_BYTES and any(audio)


def _wav_sound(audio: bytes) -> bytes:
    """What the "data" part holds; an encoder may put text before or after it."""
    if audio[:4] != b"RIFF" or audio[8:12] != b"WAVE":
        return b""
    at = 12
    while at + 8 <= len(audio):
        size = int.from_bytes(audio[at + 4 : at + 8], "little")
        if audio[at : at + 4] == b"data":
            # A stream does not know its length and says 0 or the largest number.
            return audio[at + 8 :][: size or None]
        at += 8 + size + size % 2
    return b""


async def transcription_route_probe(
    client: httpx.AsyncClient, target: SyntheticTarget, route: MediaRoute, **context: Any
) -> SyntheticProbeSample:
    def judge(response: httpx.Response) -> Verdict:
        payload = _json_object(response)
        return _HEARD_WORD in str(payload.get("text") or "").casefold(), _usage_cost(payload)

    return await _probe(
        client, target, route, kind="transcription", path="/audio/transcriptions",
        # This endpoint refuses fields it does not know, metadata included.
        body={
            "input_audio": {
                "data": base64.b64encode(media_file("fox.wav")).decode(),
                "format": "wav",
            },
            "response_format": "json",
        },
        judge=judge, **context,
    )


def _usage_cost(payload: dict[str, Any]) -> Any:
    usage = payload.get("usage")
    return usage.get("cost") if isinstance(usage, dict) else None


async def _probe(
    client: httpx.AsyncClient,
    target: SyntheticTarget,
    route: MediaRoute,
    *,
    kind: str,
    path: str,
    body: dict[str, Any],
    judge: Callable[[httpx.Response], Verdict],
    monitor_region: str,
    api_key: str,
    timeout_seconds: float,
) -> SyntheticProbeSample:
    url = _api_url(target.api_base_url, path)
    request_url, connect_headers, extensions = _connect_host_request(target, url)
    started = time.perf_counter()
    response: httpx.Response | None = None
    cost: Any = None
    error_type: str | None = None
    try:
        # httpx only limits the gap between reads; this limits the whole call.
        async with asyncio.timeout(timeout_seconds):
            response = await client.post(
                request_url,
                json={
                    "model": route.model,
                    **body,
                    "provider": {"only": [route.provider], "allow_fallbacks": False},
                },
                headers={**_auth_headers(api_key), **connect_headers},
                extensions=extensions,
                timeout=timeout_seconds,
            )
        if response.status_code == 200:
            good, cost = judge(response)
            error_type = None if good else f"invalid_{kind}_payload"
        else:
            error_type = _probe_response_error(response, operation=kind)
    except (TimeoutError, httpx.HTTPError) as exc:
        error_type = exc.__class__.__name__
    return _sample(
        f"{kind}_route",
        target,
        monitor_region,
        url,
        status="up" if error_type is None else "down",
        latency_milliseconds=_elapsed_ms(started),
        http_status=response.status_code if response is not None else None,
        error_type=error_type,
        provider=route.provider,
        model=route.model,
        generation_id=response.headers.get("x-generation-id") if response is not None else None,
        cost_microdollars=_microdollars(cost),
        output_match=error_type is None,
    )


def _microdollars(usd: Any) -> int:
    try:
        return max(0, round(Decimal(str(usd)) * 1_000_000))
    except (InvalidOperation, ValueError, OverflowError):
        return 0
