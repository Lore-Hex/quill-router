"""Direct live-provider cache accounting and pricing parity with gateway settle."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from fastapi.testclient import TestClient

from tests.fixture_routes import drop_routes, serve_on_fixture_route
from trusted_router.catalog import MODELS, endpoint_for_id
from trusted_router.catalog_data import Model, PriceTier
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.money import token_cost_microdollars
from trusted_router.provider_adapters import anthropic_chat
from trusted_router.provider_streaming import record_anthropic_stream_payload
from trusted_router.provider_types import ProviderResult, ProviderStreamState
from trusted_router.storage import STORE
from trusted_router.typed_balance import live_credit_summary


def _live_client_and_key(tmp_path: Path) -> tuple[TestClient, dict[str, Any]]:
    key_file = tmp_path / "keys.private"
    key_file.write_text(
        "ANTHROPIC_API_KEY=anthropic-test-key\n"
        "OPENAI_API_KEY=openai-test-key\n"
        "GEMINI_API_KEY=gemini-test-key\n",
        encoding="utf-8",
    )
    app = create_app(
        Settings(
            environment="test",
            enable_live_providers=True,
            local_keys_file=key_file,
        ),
        init_observability=False,
    )
    client = TestClient(app)
    created = client.post(
        "/v1/keys",
        headers={"x-trustedrouter-user": "direct-cache@example.com"},
        json={"name": "direct cache billing"},
    )
    assert created.status_code == 201, created.text
    payload = created.json()
    key = dict(payload["data"])
    key["secret"] = payload["key"]
    return client, key


def _credit_usage(workspace_id: str) -> int:
    summary = live_credit_summary(workspace_id)
    assert summary is not None
    return summary["total_usage"]


def _gateway_settle(
    client: TestClient,
    key: dict[str, Any],
    model_id: str,
    *,
    actual_input_tokens: int,
    actual_output_tokens: int,
    cache_read_input_tokens: int = 0,
    cache_creation_input_tokens: int = 0,
    cache_creation_1h_input_tokens: int = 0,
) -> tuple[int, Any]:
    authorize = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": key["hash"],
            "model": model_id,
            "estimated_input_tokens": 10_000,
            "max_output_tokens": 1_000,
        },
    )
    assert authorize.status_code == 200, authorize.text
    auth = authorize.json()["data"]
    settle_body: dict[str, Any] = {
        "authorization_id": auth["authorization_id"],
        "actual_input_tokens": actual_input_tokens,
        "actual_output_tokens": actual_output_tokens,
        "cache_read_input_tokens": cache_read_input_tokens,
        "cache_creation_input_tokens": cache_creation_input_tokens,
        "request_id": f"gw-{auth['authorization_id']}",
        "elapsed_seconds": 1.0,
    }
    if cache_creation_1h_input_tokens:
        settle_body["cache_creation_1h_input_tokens"] = cache_creation_1h_input_tokens
    settle = client.post("/v1/internal/gateway/settle", json=settle_body)
    assert settle.status_code == 200, settle.text
    data = settle.json()["data"]
    generation = STORE.get_generation(data["generation_id"])
    assert generation is not None
    return int(data["cost_microdollars"]), generation


def _anthropic_usage(
    *,
    input_tokens: int,
    output_tokens: int,
    cache_read: int,
    cache_creation: int,
    one_hour: int,
    one_hour_shape: str,
) -> dict[str, Any]:
    usage: dict[str, Any] = {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_input_tokens": cache_read,
        "cache_creation_input_tokens": cache_creation,
    }
    if one_hour_shape == "nested":
        usage["cache_creation"] = {
            "ephemeral_5m_input_tokens": max(cache_creation - one_hour, 0),
            "ephemeral_1h_input_tokens": one_hour,
        }
    elif one_hour_shape in {"flat", "clamped"}:
        usage["cache_creation_1h_input_tokens"] = one_hour
    else:
        raise AssertionError(f"unexpected shape: {one_hour_shape}")
    return usage


def _install_fake_http(
    monkeypatch: pytest.MonkeyPatch,
    *,
    post_json: dict[str, Any] | None = None,
    stream_lines: list[str] | None = None,
) -> None:
    class FakeStreamResponse:
        status_code = 200
        reason_phrase = "OK"

        async def __aenter__(self) -> FakeStreamResponse:
            return self

        async def __aexit__(self, *_exc: object) -> None:
            return None

        async def aiter_lines(self) -> AsyncIterator[str]:
            assert stream_lines is not None
            for line in stream_lines:
                yield line

        async def aread(self) -> bytes:
            return b""

    class FakeAsyncClient:
        def __init__(self, *, timeout: int) -> None:
            self.timeout = timeout

        async def __aenter__(self) -> FakeAsyncClient:
            return self

        async def __aexit__(self, *_exc: object) -> None:
            return None

        async def post(self, *_args: Any, **_kwargs: Any) -> httpx.Response:
            assert post_json is not None
            return httpx.Response(200, json=post_json)

        def stream(self, *_args: Any, **_kwargs: Any) -> FakeStreamResponse:
            return FakeStreamResponse()

    monkeypatch.setattr("trusted_router.provider_adapters.httpx.AsyncClient", FakeAsyncClient)


def _anthropic_sse_lines(
    *,
    request_id: str,
    start_usage: dict[str, Any],
    delta_usage: dict[str, Any],
) -> list[str]:
    return [
        "event: message_start",
        "data: "
        + json.dumps(
            {
                "type": "message_start",
                "message": {
                    "id": request_id,
                    "type": "message",
                    "role": "assistant",
                    "usage": start_usage,
                },
            }
        ),
        "event: content_block_delta",
        'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"ok"}}',
        "event: message_delta",
        "data: "
        + json.dumps(
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                "usage": delta_usage,
            }
        ),
        "event: message_stop",
        'data: {"type":"message_stop"}',
    ]


def _latest_direct_generation(request_id: str) -> Any:
    generations = cast(Any, STORE).generation_store.generations.values()
    matches = [gen for gen in generations if gen.request_id == request_id]
    assert len(matches) == 1
    return matches[0]


@pytest.mark.parametrize("route_path", ["/v1/messages", "/v1/chat/completions"])
@pytest.mark.parametrize(
    ("one_hour_shape", "raw_one_hour"),
    [("nested", 800), ("flat", 800), ("clamped", 3000)],
)
def test_direct_anthropic_stream_matches_gateway_settle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    route_path: str,
    one_hour_shape: str,
    raw_one_hour: int,
) -> None:
    model_id = "anthropic/claude-haiku-4.5"
    client, key = _live_client_and_key(tmp_path)
    usage = _anthropic_usage(
        input_tokens=14,
        output_tokens=1,
        cache_read=6081,
        cache_creation=2000,
        one_hour=raw_one_hour,
        one_hour_shape=one_hour_shape,
    )
    _install_fake_http(
        monkeypatch,
        stream_lines=_anthropic_sse_lines(
            request_id="msg_direct_stream",
            start_usage=usage,
            delta_usage={"output_tokens": 6},
        ),
    )

    before_usage = _credit_usage(key["workspace_id"])
    with client.stream(
        "POST",
        route_path,
        headers={"authorization": f"Bearer {key['secret']}"},
        json={
            "model": model_id,
            "stream": True,
            "max_tokens": 64,
            "messages": [{"role": "user", "content": "hello"}],
        },
    ) as resp:
        assert resp.status_code == 200
        body = b"".join(resp.iter_bytes())
    assert b"ok" in body
    after_usage = _credit_usage(key["workspace_id"])

    direct_gen = _latest_direct_generation("msg_direct_stream")
    gw_cost, gw_gen = _gateway_settle(
        client,
        key,
        model_id,
        actual_input_tokens=14,
        actual_output_tokens=6,
        cache_read_input_tokens=6081,
        cache_creation_input_tokens=2000,
        cache_creation_1h_input_tokens=raw_one_hour,
    )
    gw_5m_only_cost, _ = _gateway_settle(
        client,
        key,
        model_id,
        actual_input_tokens=14,
        actual_output_tokens=6,
        cache_read_input_tokens=6081,
        cache_creation_input_tokens=2000,
        cache_creation_1h_input_tokens=0,
    )

    assert direct_gen.total_cost_microdollars == gw_cost
    assert after_usage - before_usage == gw_cost
    assert direct_gen.total_cost_microdollars > gw_5m_only_cost
    assert direct_gen.tokens_prompt == gw_gen.tokens_prompt == 14 + 6081 + 2000
    assert direct_gen.cached_input_tokens == gw_gen.cached_input_tokens == 6081
    assert direct_gen.tokens_completion == 6


@pytest.mark.parametrize("route_path", ["/v1/chat/completions", "/v1/messages"])
@pytest.mark.parametrize(
    ("raw_input", "one_hour_shape", "raw_one_hour"),
    [
        (14, "nested", 800),
        (14, "flat", 800),
        (14, "clamped", 3000),
        (0, "nested", 800),
    ],
)
def test_direct_anthropic_whole_answer_matches_gateway_settle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    route_path: str,
    raw_input: int,
    one_hour_shape: str,
    raw_one_hour: int,
) -> None:
    model_id = "anthropic/claude-haiku-4.5"
    client, key = _live_client_and_key(tmp_path)
    usage = _anthropic_usage(
        input_tokens=raw_input,
        output_tokens=6,
        cache_read=6081,
        cache_creation=2000,
        one_hour=raw_one_hour,
        one_hour_shape=one_hour_shape,
    )
    _install_fake_http(
        monkeypatch,
        post_json={
            "id": "msg_direct_whole",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "text", "text": "whole answer"}],
            "usage": usage,
            "stop_reason": "end_turn",
        },
    )

    before_usage = _credit_usage(key["workspace_id"])
    resp = client.post(
        route_path,
        headers={"authorization": f"Bearer {key['secret']}"},
        json={
            "model": model_id,
            "max_tokens": 64,
            "messages": [{"role": "user", "content": "hello world with several words"}],
        },
    )
    assert resp.status_code == 200, resp.text
    after_usage = _credit_usage(key["workspace_id"])

    direct_gen = _latest_direct_generation("msg_direct_whole")
    gw_cost, gw_gen = _gateway_settle(
        client,
        key,
        model_id,
        actual_input_tokens=raw_input,
        actual_output_tokens=6,
        cache_read_input_tokens=6081,
        cache_creation_input_tokens=2000,
        cache_creation_1h_input_tokens=raw_one_hour,
    )

    assert direct_gen.total_cost_microdollars == gw_cost
    assert after_usage - before_usage == gw_cost
    assert direct_gen.tokens_prompt == gw_gen.tokens_prompt == raw_input + 6081 + 2000
    assert direct_gen.cached_input_tokens == gw_gen.cached_input_tokens == 6081
    assert direct_gen.tokens_completion == 6
    if route_path == "/v1/chat/completions":
        body = resp.json()
        assert body["usage"]["prompt_tokens"] == raw_input + 6081 + 2000
        assert body["usage"]["prompt_tokens_details"] == {"cached_tokens": 6081}


@pytest.mark.parametrize(
    ("start_usage", "delta_usage", "expected"),
    [
        (
            {
                "input_tokens": 10,
                "output_tokens": 1,
                "cache_read_input_tokens": 100,
                "cache_creation_input_tokens": 200,
                "cache_creation_1h_input_tokens": 50,
            },
            {
                "input_tokens": 14,
                "output_tokens": 6,
                "cache_read_input_tokens": 6081,
                "cache_creation_input_tokens": 2000,
                "cache_creation": {
                    "ephemeral_5m_input_tokens": 1200,
                    "ephemeral_1h_input_tokens": 800,
                },
            },
            (14, 6, 6081, 2000, 800),
        ),
        (
            {
                "input_tokens": 14,
                "output_tokens": 1,
                "cache_read_input_tokens": 6081,
                "cache_creation_input_tokens": 2000,
                "cache_creation_1h_input_tokens": 1500,
            },
            {
                "output_tokens": 6,
                "cache_creation_input_tokens": 1000,
            },
            (14, 6, 6081, 1000, 1000),
        ),
    ],
    ids=["delta_updates_all_cache_fields", "delta_clamps_prior_1h_to_lower_creation"],
)
def test_anthropic_stream_message_delta_updates_cache_counts_and_billing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    start_usage: dict[str, Any],
    delta_usage: dict[str, Any],
    expected: tuple[int, int, int, int, int],
) -> None:
    expected_in, expected_out, expected_read, expected_create, expected_1h = expected
    state = ProviderStreamState(provider_name="Anthropic", request_id="init", input_tokens=0)
    record_anthropic_stream_payload(
        state,
        {
            "type": "message_start",
            "message": {"id": "msg_delta_unit", "usage": start_usage},
        },
    )
    record_anthropic_stream_payload(
        state,
        {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn"},
            "usage": delta_usage,
        },
    )
    assert state.input_tokens == expected_in
    assert state.output_tokens == expected_out
    assert state.cached_input_tokens == expected_read
    assert state.cache_creation_input_tokens == expected_create
    assert state.cache_creation_1h_input_tokens == expected_1h
    result = state.to_result()
    assert result.cached_input_tokens == expected_read
    assert result.cache_creation_input_tokens == expected_create
    assert result.cache_creation_1h_input_tokens == expected_1h

    model_id = "anthropic/claude-haiku-4.5"
    client, key = _live_client_and_key(tmp_path)
    _install_fake_http(
        monkeypatch,
        stream_lines=_anthropic_sse_lines(
            request_id="msg_delta_stream",
            start_usage=start_usage,
            delta_usage=delta_usage,
        ),
    )

    with client.stream(
        "POST",
        "/v1/messages",
        headers={"authorization": f"Bearer {key['secret']}"},
        json={
            "model": model_id,
            "stream": True,
            "max_tokens": 64,
            "messages": [{"role": "user", "content": "hello"}],
        },
    ) as resp:
        assert resp.status_code == 200
        b"".join(resp.iter_bytes())

    direct_gen = _latest_direct_generation("msg_delta_stream")
    gw_cost, gw_gen = _gateway_settle(
        client,
        key,
        model_id,
        actual_input_tokens=expected_in,
        actual_output_tokens=expected_out,
        cache_read_input_tokens=expected_read,
        cache_creation_input_tokens=expected_create,
        cache_creation_1h_input_tokens=expected_1h,
    )
    assert direct_gen.total_cost_microdollars == gw_cost
    assert direct_gen.tokens_prompt == gw_gen.tokens_prompt == (
        expected_in + expected_read + expected_create
    )
    assert direct_gen.cached_input_tokens == expected_read


def test_direct_anthropic_prompt_normalization_selects_high_tier(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model_id = "anthropic/claude-haiku-4.5"
    tiers = (
        PriceTier(8096, 1_000_000, 5_000_000, 80_000),
        PriceTier(None, 2_000_000, 10_000_000, 160_000),
    )
    drop_routes(monkeypatch, model_id)
    serve_on_fixture_route(
        monkeypatch,
        model_id,
        "anthropic",
        author="anthropic",
        prompt_price_microdollars_per_million_tokens=1_000_000,
        completion_price_microdollars_per_million_tokens=5_000_000,
        price_tiers=tiers,
        published_price_tiers=tiers,
    )
    monkeypatch.setitem(
        MODELS,
        model_id,
        replace(
            MODELS[model_id],
            prompt_price_microdollars_per_million_tokens=1_000_000,
            completion_price_microdollars_per_million_tokens=5_000_000,
            price_tiers=tiers,
            published_price_tiers=tiers,
        ),
    )
    client, key = _live_client_and_key(tmp_path)
    usage = _anthropic_usage(
        input_tokens=16,
        output_tokens=6,
        cache_read=6081,
        cache_creation=2000,
        one_hour=800,
        one_hour_shape="nested",
    )

    _install_fake_http(
        monkeypatch,
        stream_lines=_anthropic_sse_lines(
            request_id="msg_tier_stream",
            start_usage={**usage, "output_tokens": 1},
            delta_usage={"output_tokens": 6},
        ),
    )
    with client.stream(
        "POST",
        "/v1/messages",
        headers={"authorization": f"Bearer {key['secret']}"},
        json={
            "model": model_id,
            "stream": True,
            "max_tokens": 64,
            "messages": [{"role": "user", "content": "hello"}],
        },
    ) as resp:
        assert resp.status_code == 200
        b"".join(resp.iter_bytes())

    _install_fake_http(
        monkeypatch,
        post_json={
            "id": "msg_tier_whole",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "text", "text": "ok"}],
            "usage": usage,
            "stop_reason": "end_turn",
        },
    )
    whole_resp = client.post(
        "/v1/chat/completions",
        headers={"authorization": f"Bearer {key['secret']}"},
        json={
            "model": model_id,
            "max_tokens": 64,
            "messages": [{"role": "user", "content": "hello"}],
        },
    )
    assert whole_resp.status_code == 200, whole_resp.text

    gw_cost, gw_gen = _gateway_settle(
        client,
        key,
        model_id,
        actual_input_tokens=16,
        actual_output_tokens=6,
        cache_read_input_tokens=6081,
        cache_creation_input_tokens=2000,
        cache_creation_1h_input_tokens=800,
    )
    # 16 + 6081 + 2000 = 8097 crosses the 8096 threshold into the 2x tier.
    assert gw_cost == 32 + 60 + 973 + 3000 + 3200
    for request_id in ("msg_tier_stream", "msg_tier_whole"):
        gen = _latest_direct_generation(request_id)
        assert gen.total_cost_microdollars == gw_cost
        assert gen.tokens_prompt == gw_gen.tokens_prompt == 8097


@pytest.mark.asyncio
async def test_provider_types_and_anthropic_chat_clamp_1h_cache_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clamped_result = ProviderResult(
        text="ok",
        input_tokens=14,
        output_tokens=6,
        finish_reason="end_turn",
        provider_name="Anthropic",
        request_id="req_clamp",
        cached_input_tokens=6081,
        cache_creation_input_tokens=2000,
        cache_creation_1h_input_tokens=3000,
    )
    assert clamped_result.cache_creation_1h_input_tokens == 2000

    clamped_state = ProviderStreamState(
        provider_name="Anthropic",
        request_id="req_clamp_state",
        input_tokens=14,
        output_tokens=6,
        cache_creation_input_tokens=2000,
        cache_creation_1h_input_tokens=3000,
    )
    assert clamped_state.cache_creation_1h_input_tokens == 2000
    clamped_state.cache_creation_1h_input_tokens = 3500
    assert clamped_state.to_result().cache_creation_1h_input_tokens == 2000

    _install_fake_http(
        monkeypatch,
        post_json={
            "id": "msg_clamp_chat",
            "content": [{"type": "text", "text": "ok"}],
            "usage": _anthropic_usage(
                input_tokens=14,
                output_tokens=6,
                cache_read=6081,
                cache_creation=2000,
                one_hour=3000,
                one_hour_shape="clamped",
            ),
            "stop_reason": "end_turn",
        },
    )
    chat_result = await anthropic_chat(
        MODELS["anthropic/claude-haiku-4.5"],
        {"messages": [{"role": "user", "content": "hello"}]},
        api_key="anthropic-test-key",
    )
    assert chat_result.cached_input_tokens == 6081
    assert chat_result.cache_creation_input_tokens == 2000
    assert chat_result.cache_creation_1h_input_tokens == 2000


def test_direct_openai_compatible_stream_cached_tokens_priced_as_before(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model_id = "openai/gpt-4.1-mini"
    model = MODELS[model_id]
    endpoint = endpoint_for_id(f"{model_id}@openai/prepaid")
    assert endpoint is not None
    tier = model.price_tiers[0]
    assert tier.prompt_cached_price_microdollars_per_million_tokens is not None

    client, key = _live_client_and_key(tmp_path)
    _install_fake_http(
        monkeypatch,
        stream_lines=[
            "data: "
            + json.dumps(
                {
                    "id": "chatcmpl_cached_stream",
                    "object": "chat.completion.chunk",
                    "model": "gpt-4.1-mini",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"role": "assistant", "content": "hi"},
                            "finish_reason": "stop",
                        }
                    ],
                }
            ),
            "data: "
            + json.dumps(
                {
                    "id": "chatcmpl_cached_stream",
                    "object": "chat.completion.chunk",
                    "model": "gpt-4.1-mini",
                    "choices": [],
                    "usage": {
                        "prompt_tokens": 1000,
                        "completion_tokens": 50,
                        "prompt_tokens_details": {"cached_tokens": 900},
                    },
                }
            ),
            "data: [DONE]",
        ],
    )

    before_usage = _credit_usage(key["workspace_id"])
    with client.stream(
        "POST",
        "/v1/chat/completions",
        headers={"authorization": f"Bearer {key['secret']}"},
        json={
            "model": model_id,
            "stream": True,
            "max_tokens": 64,
            "messages": [{"role": "user", "content": "hello"}],
        },
    ) as resp:
        assert resp.status_code == 200
        body = b"".join(resp.iter_bytes())
    assert b"chatcmpl_cached_stream" in body
    after_usage = _credit_usage(key["workspace_id"])

    expected_cost = (
        token_cost_microdollars(100, tier.prompt_price_microdollars_per_million_tokens)
        + token_cost_microdollars(
            900, tier.prompt_cached_price_microdollars_per_million_tokens
        )
        + token_cost_microdollars(50, tier.completion_price_microdollars_per_million_tokens)
    )
    gw_cost, gw_gen = _gateway_settle(
        client,
        key,
        model_id,
        actual_input_tokens=1000,
        actual_output_tokens=50,
        cache_read_input_tokens=900,
    )
    direct_gen = _latest_direct_generation("chatcmpl_cached_stream")
    assert direct_gen.total_cost_microdollars == expected_cost == gw_cost
    assert after_usage - before_usage == expected_cost
    assert direct_gen.tokens_prompt == gw_gen.tokens_prompt == 1000
    assert direct_gen.cached_input_tokens == 900
    assert direct_gen.tokens_completion == 50


def test_direct_gemini_stream_cached_tokens_priced_as_before(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model_id = "google/gemini-cache-fixture"
    tier = PriceTier(None, 316_500, 2_637_500, 31_650)
    fixture_model = Model(
        id=model_id,
        name="Gemini Cache Fixture",
        provider="google-ai-studio",
        context_length=131_072,
        prepaid_available=True,
        prompt_price_microdollars_per_million_tokens=316_500,
        completion_price_microdollars_per_million_tokens=2_637_500,
        published_prompt_price_microdollars_per_million_tokens=316_500,
        published_completion_price_microdollars_per_million_tokens=2_637_500,
        price_tiers=(tier,),
        published_price_tiers=(tier,),
    )
    serve_on_fixture_route(
        monkeypatch,
        model_id,
        "google-ai-studio",
        author="google-ai-studio",
        model=fixture_model,
        prompt_price_microdollars_per_million_tokens=316_500,
        completion_price_microdollars_per_million_tokens=2_637_500,
        price_tiers=(tier,),
        published_price_tiers=(tier,),
    )

    client, key = _live_client_and_key(tmp_path)
    _install_fake_http(
        monkeypatch,
        stream_lines=[
            "data: "
            + json.dumps(
                {
                    "responseId": "gem_cached_stream",
                    "candidates": [
                        {
                            "content": {"parts": [{"text": "hi"}]},
                            "finishReason": "STOP",
                        }
                    ],
                    "usageMetadata": {
                        "promptTokenCount": 1000,
                        "candidatesTokenCount": 50,
                        "cachedContentTokenCount": 900,
                    },
                }
            ),
        ],
    )

    before_usage = _credit_usage(key["workspace_id"])
    with client.stream(
        "POST",
        "/v1/chat/completions",
        headers={"authorization": f"Bearer {key['secret']}"},
        json={
            "model": model_id,
            "stream": True,
            "max_tokens": 64,
            "messages": [{"role": "user", "content": "hello"}],
        },
    ) as resp:
        assert resp.status_code == 200
        body = b"".join(resp.iter_bytes())
    assert b"gem_cached_stream" in body
    after_usage = _credit_usage(key["workspace_id"])

    expected_cost = (
        token_cost_microdollars(100, 316_500)
        + token_cost_microdollars(900, 31_650)
        + token_cost_microdollars(50, 2_637_500)
    )
    gw_cost, gw_gen = _gateway_settle(
        client,
        key,
        model_id,
        actual_input_tokens=1000,
        actual_output_tokens=50,
        cache_read_input_tokens=900,
    )
    direct_gen = _latest_direct_generation("gem_cached_stream")
    assert direct_gen.total_cost_microdollars == expected_cost == gw_cost
    assert after_usage - before_usage == expected_cost
    assert direct_gen.tokens_prompt == gw_gen.tokens_prompt == 1000
    assert direct_gen.cached_input_tokens == 900
    assert direct_gen.tokens_completion == 50
