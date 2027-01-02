from __future__ import annotations

import json
from dataclasses import asdict
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.provider_holds import committed_route_taken_down
from tests.video_vehicles import archived_video_routes  # noqa: F401 - fixture
from trusted_router.catalog import (
    MODELS,
    endpoint_for_id,
    endpoints_for_model,
)
from trusted_router.catalog_ingest import _PROVIDER_MODELS_DIR
from trusted_router.closed_weight_routes import closed_weight_route_disallowed
from trusted_router.config import Settings
from trusted_router.provider_contracts import (
    PREPAID_PROVIDER_HOLD_REASONS,
    provider_model_operator_held,
)
from trusted_router.provider_lifecycle import provider_model_retired
from trusted_router.routing import video_route_endpoint_candidates
from trusted_router.security import lookup_hash_api_key
from trusted_router.storage import STORE
from trusted_router.storage_models import VideoJob

VIDEO_MODELS = {
    "bytedance/seedance-2.5",
    "bytedance/seedance-2.0",
    "bytedance/seedance-2.0-fast",
    "google/veo-3.1",
    "google/veo-3.1-fast",
    "runway/gen-4.5",
    "kling/v3-pro",
    "kling/o3-pro",
    "alibaba/wan-2.7",
    "shengshu/vidu-q3",
    "pixverse/c1",
    "sand-ai/magi-2",
    "lightricks/ltx-2.3",
    "lightricks/ltx-2.3-fast",
    "x-ai/grok-imagine-video",
    "decart/lucy-2.5",
    "decart/lucy-vton-3.5",
    "decart/lucy-restyle-2",
}

NATIVE_VIDEO_PROVIDERS = {
    "bytedance/seedance-2.5": ("byteplus",),
    "bytedance/seedance-2.0": ("byteplus",),
    "bytedance/seedance-2.0-fast": ("byteplus",),
    "lightricks/ltx-2.3": ("ltx",),
    "lightricks/ltx-2.3-fast": ("ltx",),
    "minimax/hailuo-3": ("atlas-cloud",),
    "minimax/h3-max": ("fal",),
    "sand-ai/magi-2": ("fal",),
    "google/veo-3.1": ("google-vertex", "google-ai-studio"),
    "google/veo-3.1-fast": ("google-vertex", "google-ai-studio"),
    "alibaba/wan-2.7": ("alibaba",),
    "x-ai/grok-imagine-video": ("grok",),
    "runway/gen-4.5": ("runway",),
    "kling/v3-pro": ("kling",),
    "kling/o3-pro": ("kling",),
    "decart/lucy-2.5": ("decart",),
    "decart/lucy-vton-3.5": ("decart",),
    "decart/lucy-restyle-2": ("decart",),
}

NATIVE_ONLY_VIDEO_MODELS = {
    "sand-ai/magi-2",
    "minimax/h3-max",
    "x-ai/grok-imagine-video",
    "decart/lucy-2.5",
    "decart/lucy-vton-3.5",
    "decart/lucy-restyle-2",
}


def _authorize_video(
    client: TestClient,
    raw_key: str,
    *,
    model: str = "minimax/hailuo-3",
    quote: int = 850_500,
    idempotency_key: str = "video-test-1",
    request_fingerprint: str = "a" * 64,
    provider: str | None = None,
    provider_order: list[str] | None = None,
    region: str | None = None,
) -> dict[str, object]:
    response = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_lookup_hash": lookup_hash_api_key(raw_key),
            "model": model,
            "estimated_input_tokens": 0,
            "max_output_tokens": 1,
            "route_type": "videos",
            "additional_cost_reservation_microdollars": quote,
            "idempotency_key": idempotency_key,
            "request_fingerprint": request_fingerprint,
            **({"provider": {"only": [provider]}} if provider else {}),
            **({"provider": {"order": provider_order}} if provider_order else {}),
            **({"region": region} if region else {}),
        },
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _manifest_dark_routes() -> set[tuple[str, str]]:
    """(provider, model id) pairs a committed provider manifest marks dark."""
    dark: set[tuple[str, str]] = set()
    for path in _PROVIDER_MODELS_DIR.glob("*.json"):
        raw = json.loads(path.read_text(encoding="utf-8"))
        dark.update(
            (raw["provider"], row["id"])
            for row in raw.get("models", [])
            if isinstance(row, dict) and row.get("routable") is False
        )
    return dark


@pytest.mark.catalog_as_built
def test_launch_video_catalog_is_explicit_and_credits_only() -> None:
    # The launch routes are an explicit list. One leaves the catalog only when
    # its own provider's committed manifest marks the row dark, or the
    # operator explicitly holds that provider's managed billing routes or
    # that one route (xAI video under ZDR).
    dark = _manifest_dark_routes()
    for model_id in VIDEO_MODELS:
        model = MODELS[model_id]
        assert model.supports_video is True
        assert model.supports_chat is False
        assert model.byok_available is False
        endpoints = endpoints_for_model(model_id)
        hosts = list(NATIVE_VIDEO_PROVIDERS.get(model_id, ("venice",)))
        if model_id in NATIVE_VIDEO_PROVIDERS and model_id not in NATIVE_ONLY_VIDEO_MODELS:
            hosts.append("venice")
        expected = [
            host for host in hosts
            if (host, model_id) not in dark and not provider_model_retired(host, model_id)
            and host not in PREPAID_PROVIDER_HOLD_REASONS
            and not provider_model_operator_held(host, model_id)
            and not closed_weight_route_disallowed(host, model_id)
        ]
        assert [endpoint.provider for endpoint in endpoints] == expected
        # A model whose every host is held claims no availability.
        assert model.prepaid_available is bool(expected)
        assert all(endpoint.usage_type == "Credits" for endpoint in endpoints)
        assert all(endpoint.upstream_id for endpoint in endpoints)

    assert MODELS["minimax/hailuo-3"].name == "MiniMax Hailuo 3 (H3)"
    assert MODELS["minimax/hailuo-3"].input_modalities == (
        "text",
        "image",
        "audio",
        "video",
    )
    assert MODELS["minimax/h3-max"].name == "MiniMax H3 Max"
    assert MODELS["minimax/h3-max"].input_modalities == ("text", "image")
    assert MODELS["sand-ai/magi-2"].input_modalities == ("text", "image", "audio", "video")
    assert closed_weight_route_disallowed("venice", "sand-ai/magi-2")
    assert not closed_weight_route_disallowed("fal", "sand-ai/magi-2")


@pytest.mark.catalog_as_built
def test_closed_video_models_route_only_through_their_makers() -> None:
    # OpenAI, Sora's only maker, shut it down on 2026-09-24.
    for model_id in ("openai/sora-2", "openai/sora-2-pro"):
        assert not endpoints_for_model(model_id)
        assert MODELS[model_id].prepaid_available is False
    for model_id in ("openai/sora-2", "openai/sora-2-pro", "google/veo-3.1", "google/veo-3.1-fast"):
        assert endpoint_for_id(f"{model_id}@venice/prepaid") is None
    # Venice was Gemini Omni Flash's only host, so it no longer claims availability.
    omni = MODELS["google/gemini-omni-flash"]
    assert not endpoints_for_model(omni.id)
    assert omni.prepaid_available is False and omni.byok_available is False
    # Seedance routes only through BytePlus, Runway only through Runway, and
    # MiniMax Hailuo (Venice, Atlas Cloud, fal) has no first-party route.
    # An operator hold on BytePlus leaves Seedance with no route at all.
    # So does the hourly refresh taking BytePlus's row for the model down.
    for model_id in ("bytedance/seedance-2.5", "bytedance/seedance-2.0", "bytedance/seedance-2.0-fast"):
        seedance_hosts = [] if (
            "byteplus" in PREPAID_PROVIDER_HOLD_REASONS
            or committed_route_taken_down(f"{model_id}@byteplus/prepaid")
        ) else ["byteplus"]
        assert [endpoint.provider for endpoint in endpoints_for_model(model_id)] == seedance_hosts
        assert MODELS[model_id].prepaid_available is bool(seedance_hosts)
    assert [endpoint.provider for endpoint in endpoints_for_model("runway/gen-4.5")] == ["runway"]
    for model_id in ("minimax/hailuo-3", "minimax/h3-max"):
        assert not endpoints_for_model(model_id)
        assert MODELS[model_id].prepaid_available is False


@pytest.mark.usefixtures("archived_video_routes")
def test_video_router_rejects_text_models_and_honors_provider_filters() -> None:
    candidates = video_route_endpoint_candidates(
        {
            "model": "minimax/hailuo-3",
            "provider": {"only": ["venice"]},
        },
        Settings(environment="test"),
    )
    assert [(model.id, endpoint.provider) for model, endpoint in candidates] == [
        ("minimax/hailuo-3", "venice")
    ]
    atlas_candidates = video_route_endpoint_candidates(
        {
            "model": "minimax/hailuo-3",
            "provider": {"only": ["atlas-cloud"]},
        },
        Settings(environment="test"),
    )
    assert [(model.id, endpoint.provider) for model, endpoint in atlas_candidates] == [
        ("minimax/hailuo-3", "atlas-cloud")
    ]


@pytest.mark.usefixtures("archived_video_routes")
@pytest.mark.parametrize(
    ("model_id", "provider", "resolution", "quote"),
    [
        ("minimax/hailuo-3", "atlas-cloud", "2K", 850_500),
        ("bytedance/seedance-2.5", "venice", "480p", 850_500),
        ("sand-ai/magi-2", "fal", "1080p", 600_000),
    ],
)
def test_video_authorize_and_settle_bill_exact_fixed_microdollars(
    client: TestClient,
    inference_key: str,
    model_id: str,
    provider: str,
    resolution: str,
    quote: int,
) -> None:
    auth = _authorize_video(client, inference_key, model=model_id, quote=quote, provider=provider)
    authorization = STORE.get_gateway_authorization(str(auth["authorization_id"]))
    assert authorization is not None
    assert authorization.estimated_microdollars == quote
    assert authorization.additional_cost_reservation_microdollars == quote
    assert auth["provider"] == provider
    assert auth["usage_type"] == "Credits"

    response = client.post(
        "/v1/internal/gateway/settle",
        json={
            "authorization_id": auth["authorization_id"],
            "actual_input_tokens": 0,
            "actual_output_tokens": 0,
            "elapsed_seconds": 2.5,
            "finish_reason": "completed",
            "route_type": "videos",
            "selected_model": model_id,
            "selected_endpoint": auth["endpoint_id"],
            "additional_cost_microdollars": quote,
            "video_input_mode": "image",
            "video_duration_seconds": 5,
            "video_resolution": resolution,
            "video_aspect_ratio": "source",
            "video_generate_audio": True,
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["cost_microdollars"] == quote
    generations = list(STORE.generation_store.generations.values())
    assert len(generations) == 1
    assert generations[0].total_cost_microdollars == quote
    assert generations[0].model == model_id
    assert generations[0].route_type == "videos"
    assert generations[0].video_input_mode == "image"
    assert generations[0].video_duration_seconds == 5
    assert generations[0].video_resolution == resolution
    assert generations[0].video_aspect_ratio == "source"
    assert generations[0].video_generate_audio is True
    benchmark = STORE.provider_benchmark_samples(date=None, limit=10)[0]
    assert benchmark.route_type == "videos"
    assert benchmark.video_duration_seconds == 5
    assert benchmark.video_resolution == resolution


@pytest.mark.usefixtures("archived_video_routes")
def test_video_settlement_cannot_exceed_content_free_quote(
    client: TestClient,
    inference_key: str,
) -> None:
    auth = _authorize_video(client, inference_key, quote=400_000)
    response = client.post(
        "/v1/internal/gateway/settle",
        json={
            "authorization_id": auth["authorization_id"],
            "actual_input_tokens": 0,
            "actual_output_tokens": 0,
            "route_type": "videos",
            "selected_endpoint": auth["endpoint_id"],
            "additional_cost_microdollars": 400_001,
        },
    )
    assert response.status_code == 400, response.text
    authorization = STORE.get_gateway_authorization(str(auth["authorization_id"]))
    assert authorization is not None
    assert authorization.settled is False


@pytest.mark.usefixtures("archived_video_routes")
def test_video_idempotency_binds_request_not_fresh_provider_quote(
    client: TestClient,
    inference_key: str,
) -> None:
    first = _authorize_video(
        client,
        inference_key,
        quote=850_500,
        idempotency_key="video-price-retry",
        request_fingerprint="1" * 64,
    )
    replay = _authorize_video(
        client,
        inference_key,
        quote=900_000,
        idempotency_key="video-price-retry",
        request_fingerprint="1" * 64,
    )
    assert replay["authorization_id"] == first["authorization_id"]
    assert replay["additional_cost_reservation_microdollars"] == 850_500

    mismatch = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_lookup_hash": lookup_hash_api_key(inference_key),
            "model": "minimax/hailuo-3",
            "estimated_input_tokens": 0,
            "max_output_tokens": 1,
            "route_type": "videos",
            "additional_cost_reservation_microdollars": 900_000,
            "idempotency_key": "video-price-retry",
            "request_fingerprint": "2" * 64,
        },
    )
    assert mismatch.status_code == 409


def test_magi_only_capable_workers_can_poll(client: TestClient, inference_key: str) -> None:
    lookup_hash = lookup_hash_api_key(inference_key)
    key = STORE.get_key_by_lookup_hash(lookup_hash)
    assert key is not None
    job, _ = STORE.prepare_video_job(VideoJob(
        id="job-1234567890abcdef", workspace_id=key.workspace_id, key_hash=key.hash,
        model="sand-ai/magi-2", provider="fal", provider_model="sand-ai/magi-2/text-to-video",
        endpoint_id="sand-ai/magi-2@fal/prepaid", authorization_id="auth-video",
        quoted_microdollars=480_000, status="pending", provider_job_id="fal-test",
    ))
    job.next_poll_at = "2000-01-01T00:00:00Z"
    base = "/v1/internal/gateway/video/jobs"
    lookup = f"{base}/{job.id}/lookup"
    credentials = {"api_key_lookup_hash": lookup_hash}
    lease = {"lease_owner": "worker-1", "limit": 1, "lease_seconds": 60}
    for headers in ({}, {"X-Quill-Video-Poll-Models": "sand-ai/magi-20"}):
        assert client.post(f"{base}/claim", json=lease, headers=headers).json()["data"] == []
        cached = client.post(lookup, json=credentials, headers=headers).json()["data"]
        assert cached["status"] == "pending" and cached["provider_job_id"] is None
        assert job.lease_owner is None and job.provider_job_id == "fal-test"
    capable = {"X-Quill-Video-Poll-Models": "future, sand-ai/magi-2"}
    claimed = client.post(f"{base}/claim", json=lease, headers=capable).json()["data"]
    assert [j["id"] for j in claimed] == [job.id]
    assert client.post(lookup, json=credentials, headers=capable).json()["data"]["provider_job_id"] == "fal-test"
    STORE.update_video_job(job.id, status="completed", lease_owner="worker-1")
    assert client.post(lookup, json=credentials).status_code == 503
    assert client.post(lookup, json=credentials, headers=capable).status_code == 200


@pytest.mark.usefixtures("archived_video_routes")
def test_video_job_state_is_content_free_idempotent_and_key_scoped(
    client: TestClient,
    inference_key: str,
) -> None:
    auth = _authorize_video(client, inference_key)
    endpoint = endpoint_for_id(str(auth["endpoint_id"]))
    assert endpoint is not None
    prepare_body = {
        "job_id": "job-0123456789abcdef",
        "authorization_id": auth["authorization_id"],
        "model": "minimax/hailuo-3",
        "provider": auth["provider"],
        "endpoint_id": endpoint.id,
        "provider_model": "MiniMax-H3",
        "quoted_microdollars": 850_500,
        "input_mode": "reference",
        "duration_seconds": 5,
        "resolution": "2K",
        "aspect_ratio": "16:9",
        "generate_audio": True,
        "region": "us-central1",
    }
    first = client.post("/v1/internal/gateway/video/jobs/prepare", json=prepare_body)
    second = client.post("/v1/internal/gateway/video/jobs/prepare", json=prepare_body)
    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert first.json()["data"]["created"] is True
    assert second.json()["data"]["created"] is False

    forbidden = client.post(
        "/v1/internal/gateway/video/jobs/prepare",
        json={**prepare_body, "prompt": "must never cross into the control plane"},
    )
    assert forbidden.status_code == 400

    queued = client.post(
        "/v1/internal/gateway/video/jobs/job-0123456789abcdef/queued",
        json={
            "provider_job_id": "provider-job-1",
            "poll_after_seconds": 1,
        },
    )
    assert queued.status_code == 200, queued.text
    assert queued.json()["data"]["provider"] == auth["provider"]
    assert queued.json()["data"]["endpoint_id"] == endpoint.id
    assert queued.json()["data"]["quoted_microdollars"] == 850_500
    stored = STORE.get_video_job("job-0123456789abcdef")
    assert stored is not None
    assert stored.input_mode == "reference"
    assert stored.duration_seconds == 5
    assert stored.resolution == "2K"
    assert stored.aspect_ratio == "16:9"
    assert stored.generate_audio is True
    assert stored.region == "us-central1"
    stored.next_poll_at = "2000-01-01T00:00:00Z"

    claimed = client.post(
        "/v1/internal/gateway/video/jobs/claim",
        json={"lease_owner": "worker-1", "limit": 1, "lease_seconds": 60},
    )
    assert claimed.status_code == 200, claimed.text
    assert [job["id"] for job in claimed.json()["data"]] == [stored.id]

    completed = client.post(
        f"/v1/internal/gateway/video/jobs/{stored.id}/update",
        json={
            "status": "completed",
            "lease_owner": "worker-1",
            "provider_status": "COMPLETED",
        },
    )
    assert completed.status_code == 200, completed.text
    assert completed.json()["data"]["generation_id"] is None

    repaired = client.post(
        f"/v1/internal/gateway/video/jobs/{stored.id}/update",
        json={"status": "completed", "generation_id": "gen-video-1"},
    )
    assert repaired.status_code == 200, repaired.text
    completed_data = repaired.json()["data"]
    assert completed_data["generation_id"] == "gen-video-1"
    assert completed_data["content_expires_at"]
    assert completed_data["next_poll_at"] == completed_data["content_expires_at"]

    raw_fields = asdict(STORE.get_video_job(stored.id))
    assert not ({"prompt", "output", "media", "download_url"} & raw_fields.keys())
    assert "must never cross" not in repr(raw_fields)

    bob_key = client.post(
        "/v1/keys",
        headers={"x-trustedrouter-user": "bob@example.com"},
        json={"name": "bob video key"},
    )
    assert bob_key.status_code == 201, bob_key.text
    lookup = client.post(
        f"/v1/internal/gateway/video/jobs/{stored.id}/lookup",
        json={"api_key_lookup_hash": lookup_hash_api_key(bob_key.json()["key"])},
    )
    assert lookup.status_code == 404


@pytest.mark.usefixtures("archived_video_routes")
def test_failed_video_job_records_one_public_safe_benchmark_sample(
    client: TestClient,
    inference_key: str,
) -> None:
    auth = _authorize_video(client, inference_key, idempotency_key="video-failure")
    prepared = client.post(
        "/v1/internal/gateway/video/jobs/prepare",
        json={
            "job_id": "job-failure-safe",
            "authorization_id": auth["authorization_id"],
            "model": "minimax/hailuo-3",
            "provider": auth["provider"],
            "endpoint_id": auth["endpoint_id"],
            "provider_model": "MiniMax-H3",
            "quoted_microdollars": 850_500,
            "input_mode": "text",
            "duration_seconds": 5,
            "resolution": "2K",
            "aspect_ratio": "16:9",
            "generate_audio": True,
            "region": "europe-west4",
        },
    )
    assert prepared.status_code == 200, prepared.text

    update = {
        "status": "failed",
        "provider_status": "FAILED",
        "error": "Bearer private-key and private prompt",
    }
    first = client.post("/v1/internal/gateway/video/jobs/job-failure-safe/update", json=update)
    replay = client.post("/v1/internal/gateway/video/jobs/job-failure-safe/update", json=update)
    assert first.status_code == 200, first.text
    assert replay.status_code == 200, replay.text

    rows = [
        sample
        for sample in STORE.provider_benchmark_samples(date=None, limit=20)
        if sample.model == "minimax/hailuo-3"
    ]
    assert len(rows) == 1
    assert rows[0].status == "error"
    assert rows[0].error_type == "provider_error"
    assert rows[0].region == "europe-west4"
    assert rows[0].video_duration_seconds == 5
    assert "private-key" not in repr(rows[0])
    assert "private prompt" not in repr(rows[0])


@pytest.mark.usefixtures("archived_video_routes")
@pytest.mark.parametrize(
    ("refund", "error", "samples"),
    [("client_error", "client_error", 0), ("video_provider_error", "provider_error", 2)],
)
def test_a_video_that_the_caller_got_wrong_is_no_failure_of_the_provider(
    client: TestClient,
    inference_key: str,
    refund: str,
    error: str,
    samples: int,
) -> None:
    auth = _authorize_video(client, inference_key)
    prepared = client.post(
        "/v1/internal/gateway/video/jobs/prepare",
        json={
            "job_id": "job-of-the-caller",
            "authorization_id": auth["authorization_id"],
            "model": "minimax/hailuo-3",
            "provider": auth["provider"],
            "endpoint_id": auth["endpoint_id"],
            "provider_model": "MiniMax-H3",
            "quoted_microdollars": 850_500,
        },
    )
    assert prepared.status_code == 200, prepared.text
    refunded = client.post(
        "/v1/internal/gateway/refund",
        json={
            "authorization_id": auth["authorization_id"],
            "error_status": 400,
            "error_type": refund,
        },
    )
    assert refunded.status_code == 200, refunded.text
    authorization = STORE.get_gateway_authorization(str(auth["authorization_id"]))
    assert authorization is not None
    assert authorization.finalization_outcome == "refunded"
    for said in (error, "another poller's"):  # what ended the job is what counts
        failed = client.post(
            "/v1/internal/gateway/video/jobs/job-of-the-caller/update",
            json={"status": "failed", "provider_status": "FAILED", "error": said},
        )
        assert failed.status_code == 200, failed.text
        assert failed.json()["data"]["status"] == "failed"
    assert len(STORE.provider_benchmark_samples(date=None, limit=20)) == samples


@pytest.mark.usefixtures("archived_video_routes")
def test_video_job_prepare_rejects_mismatched_quote(
    client: TestClient,
    inference_key: str,
) -> None:
    auth = _authorize_video(client, inference_key, quote=550_000)
    response = client.post(
        "/v1/internal/gateway/video/jobs/prepare",
        json={
            "job_id": "job-quote-mismatch",
            "authorization_id": auth["authorization_id"],
            "model": "minimax/hailuo-3",
            "provider": auth["provider"],
            "endpoint_id": auth["endpoint_id"],
            "provider_model": "gemini-omni-flash-text-to-video",
            "quoted_microdollars": 550_001,
        },
    )
    assert response.status_code == 400


@pytest.mark.usefixtures("archived_video_routes")
def test_video_job_can_persist_an_authorized_fallback_route_and_exact_charge(
    client: TestClient,
    inference_key: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from trusted_router import routing

    monkeypatch.setattr(
        routing, "measured_provider_rank",
        lambda provider, sort: 0 if provider == "venice" else 100,
    )
    auth = _authorize_video(
        client,
        inference_key,
        quote=900_000,
        idempotency_key="video-authorized-fallback",
        provider_order=["atlas-cloud", "venice"],
    )
    assert auth["provider"] == "atlas-cloud"
    venice = next(
        candidate for candidate in auth["route_candidates"] if candidate["provider"] == "venice"
    )
    prepare = client.post(
        "/v1/internal/gateway/video/jobs/prepare",
        json={
            "job_id": "job-authorized-fallback",
            "authorization_id": auth["authorization_id"],
            "model": "minimax/hailuo-3",
            "provider": "atlas-cloud",
            "endpoint_id": auth["endpoint_id"],
            "provider_model": "minimax/h3/text-to-video",
            "quoted_microdollars": 840_000,
            "duration_seconds": 5,
            "resolution": "2K",
        },
    )
    assert prepare.status_code == 200, prepare.text

    queued = client.post(
        "/v1/internal/gateway/video/jobs/job-authorized-fallback/queued",
        json={
            "provider_job_id": "venice-fallback-job",
            "provider": "venice",
            "endpoint_id": venice["endpoint_id"],
            "provider_model": "minimax-h3-text-to-video",
            "quoted_microdollars": 850_500,
            "poll_after_seconds": 5,
        },
    )
    assert queued.status_code == 200, queued.text
    job = queued.json()["data"]
    assert job["provider"] == "venice"
    assert job["endpoint_id"] == venice["endpoint_id"]
    assert job["quoted_microdollars"] == 850_500

    unauthorized = client.post(
        "/v1/internal/gateway/video/jobs/job-authorized-fallback/queued",
        json={
            "provider_job_id": "other-job",
            "provider": "grok",
            "endpoint_id": "x-ai/grok-imagine-video@grok/prepaid",
            "provider_model": "grok-imagine-video",
            "quoted_microdollars": 300_000,
            "poll_after_seconds": 5,
        },
    )
    assert unauthorized.status_code == 400


@pytest.mark.usefixtures("archived_video_routes")
@pytest.mark.parametrize("archive", ["HELD_PREPAID_SETTLEMENT_ENDPOINTS", "CLOSED_WEIGHT_SETTLEMENT_ENDPOINTS"])
def test_a_submitted_job_is_kept_when_its_route_left_the_catalog(
    client: TestClient, inference_key: str, monkeypatch: pytest.MonkeyPatch, archive: str,
) -> None:
    from trusted_router import catalog_registry

    auth = _authorize_video(
        client, inference_key, quote=900_000, idempotency_key="video-withdrawn", provider="venice",
    )
    endpoint_id = str(auth["endpoint_id"])
    route = {
        "provider": "venice", "endpoint_id": endpoint_id,
        "provider_model": "minimax-h3-text-to-video", "quoted_microdollars": 850_500,
    }

    def prepare(job_id: str) -> int:
        return client.post("/v1/internal/gateway/video/jobs/prepare", json={
            "job_id": job_id, "authorization_id": auth["authorization_id"], "model": "minimax/hailuo-3",
            "duration_seconds": 5, "resolution": "2K", **route,
        }).status_code

    def queue() -> Any:
        return client.post(
            "/v1/internal/gateway/video/jobs/job-withdrawn/queued",
            json={"provider_job_id": "upstream-job", "poll_after_seconds": 5, **route},
        )

    assert prepare("job-withdrawn") == 200
    # A release withdraws the route while the provider accepts the job.
    left = catalog_registry.MODEL_ENDPOINTS[endpoint_id]
    monkeypatch.delitem(catalog_registry.MODEL_ENDPOINTS, endpoint_id)
    for name in ("HELD_PREPAID_SETTLEMENT_ENDPOINTS", "CLOSED_WEIGHT_SETTLEMENT_ENDPOINTS"):
        monkeypatch.delitem(getattr(catalog_registry, name), endpoint_id, raising=False)
    assert queue().status_code == 400
    monkeypatch.setitem(getattr(catalog_registry, archive), endpoint_id, left)
    queued = queue()
    assert queued.status_code == 200, queued.text
    assert queued.json()["data"]["provider_job_id"] == "upstream-job"
    # Only a job that exists may use it: a new one needs a route on sale.
    assert prepare("job-too-late") == 400
