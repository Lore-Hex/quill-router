from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from trusted_router import tencent_media
from trusted_router.security import lookup_hash_api_key
from trusted_router.storage import STORE

# Total billable TokenHub units observed on the minimum profiles. These
# intentionally differ from the reservation on usage-metered products.
UNITS = {
    "hidream-image-o1-1.5": 50_000,
    "hidream-image-o1-1.5-edit": 62_500,
    "minimax-image-h3": 9_759,
    "minimax-image-h3-highspeed": 19_467,
    "kling-image-v4": 39_375,
    "kling-image-v4-long": 343_125,
    "wand-vega-image-2.0-flash": 22_220,
    "kling-video-v4": 294_375,
    "kling-video-v4-flash": 176_250,
    "kling-video-v4.5-preview": 123_750,
    "minimax-video-h3-highspeed": 100_000,
    "minimax-video-h3-lite": 62_500,
    "pixverse-video-v6.0-max": 16_667,
    "pixverse-video-v7": 66_669,
    "vidu-video-q3-pro": 28_125,
    "vidu-video-q3-turbo": 21_875,
    "vidu-video-q3": 65_625,
    "vidu-video-q4-preview": 90_000,
    "wand-vega-video-1.0-lite": 114_250,
    "wand-vega-video-1.0-rtc": 125_000,
    "wand-vega-video-1.5-lite": 112_500,
    "wand-vega-video-1.8-flash": 112_500,
    "wand-vega-video-1.8-flash-hw": 112_500,
    "wand-vega-video-1.8-flash-hwp": 153_000,
    "wand-vega-motion-1.0-lite": 128_455,
}


@pytest.mark.parametrize("mid", sorted(tencent_media.METERED))
def test_metered_media_settles_once(client: TestClient, inference_key: str, mid: str) -> None:
    spec = tencent_media.METERED[mid]
    tokens = UNITS[mid.removeprefix("tencent/")]
    kind = "videos" if spec.seconds else "images"
    assert 0 < tokens <= spec.limit
    result = client.post("/v1/internal/gateway/authorize", json={
        "api_key_lookup_hash": lookup_hash_api_key(inference_key),
        "model": mid, "route_type": kind, "region": "us-central1",
        "estimated_input_tokens": 0, "max_output_tokens": spec.limit,
        "provider": {"only": ["tencent"], "allow_fallbacks": False},
        "idempotency_key": "tokenhub-meter", "request_fingerprint": "a" * 64,
        **({"video_resolution": spec.resolution} if spec.seconds else {}),
    })
    assert result.status_code == 200, result.text
    auth = result.json()["data"]
    assert auth["provider"] == "tencent" and auth["usage_type"] == "Credits"
    assert auth["estimated_cost_microdollars"] == (spec.limit * 1688 + 500) // 1000
    body = {
        "authorization_id": auth["authorization_id"], "actual_input_tokens": 0,
        "actual_output_tokens": tokens, "elapsed_seconds": 2.5,
        "finish_reason": "completed" if spec.seconds else "stop",
        "route_type": kind, "selected_model": mid, "selected_endpoint": auth["endpoint_id"],
        "additional_cost_microdollars": 0,
        **({
            "video_input_mode": "image" if spec.source_image else "text",
            "video_duration_seconds": spec.seconds, "video_resolution": spec.resolution,
            "video_aspect_ratio": "16:9", "video_generate_audio": False,
        } if spec.seconds else {}),
    }
    expected = (tokens * 1688 + 500) // 1000
    for _ in range(2):
        settled = client.post("/v1/internal/gateway/settle", json=body)
        assert settled.status_code == 200, settled.text
        assert settled.json()["data"]["cost_microdollars"] == expected
    generation, = STORE.generation_store.generations.values()
    assert generation.total_cost_microdollars == expected
    assert generation.model == mid and generation.route_type == kind
