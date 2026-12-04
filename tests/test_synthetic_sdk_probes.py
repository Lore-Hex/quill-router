from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Iterator
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest
import trustedrouter._telemetry as sdk_telemetry

from tests.fixture_routes import serve_on_fixture_route
from trusted_router.client_events_schema import ClientEventsBatch
from trusted_router.storage_models import SyntheticProbeSample
from trusted_router.synthetic.alerts import alert_on_failure_streak
from trusted_router.synthetic.probes import (
    SyntheticTarget,
    _run_inference_sdk_probes,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("trusted_case", ["ok", "lower_tier", "absent_receipt", "reasoning_only", "503"])
async def test_canonical_privacy_alias_probes(monkeypatch, telemetry_requests, trusted_case):
    ep = serve_on_fixture_route(monkeypatch, "openai/gpt-oss-120b", "tinfoil", author="openai", upstream_id="gpt-oss-120b")
    lower = serve_on_fixture_route(monkeypatch, "z-ai/glm-5.2", "chutes", author="zai", upstream_id="zai-org/GLM-5.2-TEE")
    seen = []

    def handler(request):
        model = json.loads(request.content)["model"]
        if model not in {"trustedrouter/confidential", "trustedrouter/trusted"}:
            return httpx.Response(200, json={})
        seen.append(model)
        assert "provider" not in json.loads(request.content)
        assert request.headers["x-openrouter-metadata"] == "enabled"
        case = trusted_case if model == "trustedrouter/trusted" else "ok"
        if case == "503":
            return httpx.Response(503, json={"error": {"message": "No verified route"}})
        route = lower if case == "lower_tier" else ep
        return httpx.Response(200, json={
            "choices": [{"finish_reason": "stop", "message": {
                "content": "" if case == "reasoning_only" else "PONG", "reasoning_content": "PONG",
            }}],
            "usage": {} if case == "absent_receipt" else {"provider_usage": {
                "selected_provider": route.provider, "selected_model": route.model_id,
                "selected_endpoint": route.id, "usage_type": "Credits",
            }},
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        samples = await _run_inference_sdk_probes(
            client, SyntheticTarget("canonical", _REGIONAL_API, "us-east4"),
            monitor_region="us-east4", api_key=_API_KEY, model=_MODEL,
            billing_semaphore=asyncio.Semaphore(2), control_plane_base_url="https://control.example",
        )
    assert sorted(seen) == ["trustedrouter/confidential", "trustedrouter/trusted"]
    by_type = {s.probe_type: s for s in samples}
    assert by_type["confidential_alias_pong"].status == "up"
    assert by_type["trusted_alias_pong"].status == ("up" if trusted_case == "ok" else "down")

_API_KEY = "sk-test-monitor"
_MODEL = "trustedrouter/monitor"
_REGIONAL_API = "https://api-us-east4.quillrouter.com/v1"


@pytest.fixture
def telemetry_requests(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[httpx.Request]]:
    """Capture the SDK reporter's synchronous close-time POST."""
    requests: list[httpx.Request] = []
    real_client = httpx.Client

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            202,
            json={
                "data": {"accepted_events": 2, "accepted_counters": 4, "dropped": 0},
                "policy": {
                    "success_sample_rate": 1.0,
                    "flush_seconds": 30,
                    "pause_seconds": 0,
                },
            },
        )

    def client_factory(*args: Any, **kwargs: Any) -> httpx.Client:
        return real_client(*args, transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(sdk_telemetry.httpx, "Client", client_factory)
    yield requests


async def _run_pair(
    handler: Callable[[httpx.Request], httpx.Response],
) -> list[SyntheticProbeSample]:
    target = SyntheticTarget("us-east4", _REGIONAL_API, "us-east4")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        timeout=httpx.Timeout(7.0),
    ) as client:
        return await _run_inference_sdk_probes(
            client,
            target,
            monitor_region="europe-west4",
            api_key=_API_KEY,
            model=_MODEL,
            billing_semaphore=asyncio.Semaphore(2),
            control_plane_base_url="https://control.example",
        )


@pytest.mark.asyncio
async def test_real_sdk_pong_probes_mark_requests_and_flush_valid_telemetry(
    telemetry_requests: list[httpx.Request],
) -> None:
    gateway_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        gateway_requests.append(request)
        if request.url.path.endswith("/chat/completions"):
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": "PONG"}}]},
            )
        return httpx.Response(
            200,
            json={"output": [{"type": "message", "content": [{"text": "PONG"}]}]},
        )

    samples = await _run_pair(handler)

    assert [request.url.path for request in gateway_requests] == [
        "/v1/chat/completions",
        "/v1/responses",
    ]
    expected_top_level_keys = {
        "/v1/chat/completions": {
            "model",
            "messages",
            "max_tokens",
            "temperature",
            "metadata",
            "store",
        },
        "/v1/responses": {"model", "input", "max_output_tokens", "temperature", "metadata"},
    }
    for request in gateway_requests:
        assert request.headers["x-tr-client"] == "v=1;a=0;s=0"
        assert request.headers["user-agent"].startswith("trusted-router-py/")
        assert request.extensions["timeout"] == {
            "connect": 7.0,
            "read": 7.0,
            "write": 7.0,
            "pool": 7.0,
        }
        body = json.loads(request.content)
        assert body["metadata"] == {"trustedrouter_synthetic": "true"}
        # validateResponsesFields answers 501 not_supported_in_alpha for keys outside its
        # allowlist; on 2026-08-22 an added "app" key took responses_pong down.
        assert set(body) == expected_top_level_keys[request.url.path]
        if request.url.path.endswith("/chat/completions"):
            # OpenCode / @ai-sdk/openai-compatible sends this on every chat request.
            assert body["store"] is False

    assert [sample.probe_type for sample in samples] == ["openai_sdk_pong", "responses_pong"]
    for sample in samples:
        assert sample.status == "up"
        assert sample.http_status == 200
        assert sample.error_type is None
        assert sample.output_match is True
        assert sample.latency_milliseconds is not None
        assert sample.latency_milliseconds >= 0
        assert sample.ttfb_milliseconds == sample.latency_milliseconds

    # _run_inference_sdk_probes does not return until close() has attempted
    # the reporter's final flush, so the request must already be observable.
    [telemetry_request] = telemetry_requests
    assert str(telemetry_request.url) == "https://control.example/v1/client-events"
    assert telemetry_request.headers["authorization"] == f"Bearer {_API_KEY}"
    batch = ClientEventsBatch.model_validate(json.loads(telemetry_request.content))
    assert batch.sdk.name == "tr-py"
    assert batch.sdk.version != "0.0.0"
    assert {event.endpoint for event in batch.events} == {"chat_completions", "responses"}
    assert all(event.attempts[0].host == "us_east4" for event in batch.events)
    assert all(event.sample_rate == 1.0 for event in batch.events)


@pytest.mark.asyncio
async def test_real_sdk_pong_probes_make_one_attempt_each_on_503(
    telemetry_requests: list[httpx.Request],
) -> None:
    attempts: dict[str, int] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts[request.url.path] = attempts.get(request.url.path, 0) + 1
        # This explicitly authorizes a replay in SDKs configured to retry.
        # The monitor's max_retries=0 must still make exactly one attempt.
        return httpx.Response(
            503,
            headers={"x-should-retry": "true"},
            json={"error": {"message": "unavailable"}},
        )

    samples = await _run_pair(handler)

    assert attempts == {"/v1/chat/completions": 1, "/v1/responses": 1}
    assert len(telemetry_requests) == 1
    for sample in samples:
        assert sample.status == "down"
        assert sample.http_status == 503
        assert sample.error_type == "pong_mismatch"
        assert sample.output_match is False
        assert sample.latency_milliseconds is not None
        assert sample.ttfb_milliseconds == sample.latency_milliseconds


@pytest.mark.asyncio
async def test_real_sdk_pong_probes_restore_httpx_transport_error_taxonomy(
    telemetry_requests: list[httpx.Request],
) -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        raise httpx.ConnectError("gateway unavailable", request=request)

    samples = await _run_pair(handler)

    assert attempts == 2
    assert len(telemetry_requests) == 1
    for sample in samples:
        assert sample.status == "down"
        assert sample.http_status is None
        assert sample.error_type == "ConnectError"
        assert sample.output_match is False
        assert sample.latency_milliseconds is not None
        assert sample.ttfb_milliseconds is None


@pytest.mark.parametrize("status", [400, 401, 429, 500, 502, 503, 504])
@pytest.mark.parametrize("source", ["provider", "router", None, "unknown"])
@pytest.mark.asyncio
async def test_pong_failures_preserve_explicit_gateway_error_source(
    telemetry_requests: list[httpx.Request],
    status: int,
    source: str | None,
) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status,
            json={"error": {"source": source, "message": "private failure detail"}},
        )

    samples = await _run_pair(handler)

    for sample in samples:
        assert sample.status == "down"
        assert sample.http_status == status
        assert sample.error_type == (
            f"{source}_error" if source in {"provider", "router"} else "pong_mismatch"
        )
        assert "private failure detail" not in str(asdict(sample))


@pytest.mark.parametrize("payload", [[], {"error": "provider"}, {"source": "provider"}])
@pytest.mark.asyncio
async def test_pong_malformed_errors_are_not_attributed_to_providers(
    telemetry_requests: list[httpx.Request],
    payload: object,
) -> None:
    samples = await _run_pair(lambda _request: httpx.Response(503, json=payload))
    assert all(sample.error_type == "pong_mismatch" for sample in samples)


@pytest.mark.asyncio
async def test_sdk_telemetry_delivery_failure_cannot_change_probe_outcomes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_client = httpx.Client

    def telemetry_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("telemetry unavailable", request=request)

    def client_factory(*args: Any, **kwargs: Any) -> httpx.Client:
        return real_client(
            *args,
            transport=httpx.MockTransport(telemetry_handler),
            **kwargs,
        )

    monkeypatch.setattr(sdk_telemetry.httpx, "Client", client_factory)

    def gateway_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chat/completions"):
            return httpx.Response(200, json={"choices": [{"message": {"content": "PONG"}}]})
        return httpx.Response(200, json={"output": [{"content": [{"text": "PONG"}]}]})

    samples = await _run_pair(gateway_handler)

    assert [sample.status for sample in samples] == ["up", "up"]
    assert [sample.output_match for sample in samples] == [True, True]


@pytest.mark.asyncio
async def test_chat_contract_rejection_reaches_debounced_sentry_without_content(
    telemetry_requests: list[httpx.Request],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sentry_sdk

    events: list[str] = []
    monkeypatch.setattr(
        sentry_sdk,
        "capture_message",
        lambda message, **_kwargs: events.append(message),
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chat/completions"):
            assert json.loads(request.content)["store"] is False
            return httpx.Response(
                400,
                json={
                    "error": {
                        "code": "bad_request",
                        "message": "private request detail",
                        "param": "store",
                        "source": "router",
                        "type": "invalid_request_error",
                    }
                },
            )
        return httpx.Response(200, json={"output": [{"content": [{"text": "PONG"}]}]})

    chat, responses = await _run_pair(handler)
    assert (chat.status, chat.http_status, chat.error_type) == ("down", 400, "router_error")
    assert responses.status == "up"

    class StreakStore:
        def __init__(self) -> None:
            self.rows: list[SyntheticProbeSample] = []

        def synthetic_probe_samples(self, **kwargs: Any) -> list[SyntheticProbeSample]:
            assert kwargs["probe_type"] == chat.probe_type
            assert kwargs["target"] == chat.target
            return self.rows[: kwargs["limit"]]

    store = StreakStore()
    fired: list[bool] = []
    started = datetime.fromisoformat(chat.created_at)
    for cycle in range(6):
        sample = replace(
            chat,
            id=f"contract-{cycle}",
            created_at=(started + timedelta(seconds=cycle)).isoformat(),
        )
        store.rows.insert(0, sample)
        fired.append(alert_on_failure_streak(store, sample))
    assert fired == [False, False, True, True, False, False]
    assert all("router_error" in event and "http_status=400" in event for event in events)
    serialized = json.dumps(asdict(chat), default=str) + " ".join(events)
    assert "private request detail" not in serialized
    assert _API_KEY not in serialized
