"""Direct live-provider cache accounting and pricing parity with gateway settle."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from fastapi.testclient import TestClient

from tests.fixture_routes import drop_routes, serve_on_fixture_route
from trusted_router.catalog import MODELS, effective_endpoint, endpoint_for_id
from trusted_router.catalog_data import Model, PriceTier
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.money import token_cost_microdollars
from trusted_router.provider_adapters import (
    anthropic_chat,
    gemini_chat,
    openai_compatible_chat,
)
from trusted_router.provider_streaming import (
    record_anthropic_stream_payload,
    record_gemini_stream_payload,
    record_openai_stream_payload,
)
from trusted_router.provider_types import (
    ProviderResult,
    ProviderStreamState,
    estimate_tokens_from_text,
)
from trusted_router.routes.helpers import cost_microdollars
from trusted_router.services.inference import _estimate_reserve
from trusted_router.storage import STORE
from trusted_router.typed_balance import live_credit_summary


def _live_client_and_key(tmp_path: Path) -> tuple[TestClient, dict[str, Any]]:
    key_file = tmp_path / "keys.private"
    key_file.write_text(
        "ANTHROPIC_API_KEY=anthropic-test-key\n"
        "OPENAI_API_KEY=openai-test-key\n"
        "GEMINI_API_KEY=gemini-test-key\n"
        "KIMI_API_KEY=kimi-test-key\n",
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
    actual_input_tokens: int | None,
    actual_output_tokens: int,
    cache_read_input_tokens: int = 0,
    cache_creation_input_tokens: int = 0,
    cache_creation_1h_input_tokens: int = 0,
    provider: dict[str, Any] | None = None,
) -> tuple[int, Any]:
    authorize_body: dict[str, Any] = {
        "api_key_hash": key["hash"],
        "model": model_id,
        "estimated_input_tokens": 10_000,
        "max_output_tokens": 1_000,
    }
    if provider is not None:
        authorize_body["provider"] = provider
    authorize = client.post(
        "/v1/internal/gateway/authorize",
        json=authorize_body,
    )
    assert authorize.status_code == 200, authorize.text
    auth = authorize.json()["data"]
    settle_body: dict[str, Any] = {
        "authorization_id": auth["authorization_id"],
        "actual_output_tokens": actual_output_tokens,
        "cache_read_input_tokens": cache_read_input_tokens,
        "cache_creation_input_tokens": cache_creation_input_tokens,
        "request_id": f"gw-{auth['authorization_id']}",
        "elapsed_seconds": 1.0,
    }
    if actual_input_tokens is not None:
        settle_body["actual_input_tokens"] = actual_input_tokens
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
    on_send: Callable[[], None] = lambda: None,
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
            on_send()
            return httpx.Response(200, json=post_json)

        def stream(self, *_args: Any, **_kwargs: Any) -> FakeStreamResponse:
            on_send()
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
    body = resp.json()
    if route_path == "/v1/chat/completions":
        assert body["usage"]["prompt_tokens"] == raw_input + 6081 + 2000
        assert body["usage"]["prompt_tokens_details"] == {"cached_tokens": 6081}
    else:
        clamped_1h = min(raw_one_hour, 2000)
        assert body["usage"] == {
            "input_tokens": raw_input,
            "output_tokens": 6,
            "cache_read_input_tokens": 6081,
            "cache_creation_input_tokens": 2000,
            "cache_creation": {
                "ephemeral_5m_input_tokens": 2000 - clamped_1h,
                "ephemeral_1h_input_tokens": clamped_1h,
            },
        }


@pytest.mark.parametrize(
    ("start_usage", "delta_usage", "raw_state_1h", "expected"),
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
            800,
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
            1500,
            (14, 6, 6081, 1000, 1000),
        ),
        (
            {
                "input_tokens": 14,
                "output_tokens": 1,
                "cache_read_input_tokens": 6081,
                "cache_creation": {
                    "ephemeral_5m_input_tokens": 0,
                    "ephemeral_1h_input_tokens": 800,
                },
            },
            {
                "output_tokens": 6,
                "cache_creation_input_tokens": 2000,
            },
            800,
            (14, 6, 6081, 2000, 800),
        ),
    ],
    ids=[
        "delta_updates_all_cache_fields",
        "delta_clamps_prior_1h_to_lower_creation",
        "one_hour_in_start_total_in_delta",
    ],
)
def test_anthropic_stream_message_delta_updates_cache_counts_and_billing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    start_usage: dict[str, Any],
    delta_usage: dict[str, Any],
    raw_state_1h: int,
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
    # State keeps the reported 1-hour subset until to_result() clamps it to total writes.
    assert state.cache_creation_1h_input_tokens == raw_state_1h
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
        cache_creation_input_tokens=0,
        cache_creation_1h_input_tokens=800,
    )
    assert clamped_state.cache_creation_1h_input_tokens == 800
    clamped_state.cache_creation_input_tokens = 2000
    assert clamped_state.to_result().cache_creation_1h_input_tokens == 800
    clamped_state.cache_creation_1h_input_tokens = 3500
    assert clamped_state.cache_creation_1h_input_tokens == 3500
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


def test_direct_openai_stream_cached_charge_unchanged_guard(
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


def test_direct_gemini_stream_cached_charge_unchanged_guard(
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


@pytest.mark.parametrize("route_path", ["/v1/messages", "/v1/chat/completions"])
@pytest.mark.parametrize("stream", [False, True], ids=["whole", "stream"])
def test_direct_anthropic_omitted_input_tokens_matches_gateway_settle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    route_path: str,
    stream: bool,
) -> None:
    model_id = "anthropic/claude-haiku-4.5"
    client, key = _live_client_and_key(tmp_path)
    # Estimated at 2,000 tokens, which is not the number of cache reads.
    prompt = "a" * 8000
    request_id = f"msg_omitted_input_{'stream' if stream else 'whole'}"
    if stream:
        _install_fake_http(
            monkeypatch,
            stream_lines=_anthropic_sse_lines(
                request_id=request_id,
                start_usage={"cache_read_input_tokens": 1000},
                delta_usage={"output_tokens": 1},
            ),
        )
    else:
        _install_fake_http(
            monkeypatch,
            post_json={
                "id": request_id,
                "type": "message",
                "role": "assistant",
                "content": [{"type": "text", "text": "ok"}],
                "usage": {"cache_read_input_tokens": 1000, "output_tokens": 1},
                "stop_reason": "end_turn",
            },
        )

    before_usage = _credit_usage(key["workspace_id"])
    payload = {
        "model": model_id,
        "max_tokens": 64,
        "messages": [{"role": "user", "content": prompt}],
    }
    if stream:
        with client.stream(
            "POST",
            route_path,
            headers={"authorization": f"Bearer {key['secret']}"},
            json={**payload, "stream": True},
        ) as resp:
            assert resp.status_code == 200
            b"".join(resp.iter_bytes())
    else:
        resp = client.post(
            route_path,
            headers={"authorization": f"Bearer {key['secret']}"},
            json=payload,
        )
        assert resp.status_code == 200, resp.text
        if route_path == "/v1/messages":
            assert resp.json()["usage"] == {
                "input_tokens": 0,
                "output_tokens": 1,
                "cache_read_input_tokens": 1000,
            }
    after_usage = _credit_usage(key["workspace_id"])

    direct_gen = _latest_direct_generation(request_id)
    gw_cost, gw_gen = _gateway_settle(
        client,
        key,
        model_id,
        actual_input_tokens=None,
        actual_output_tokens=1,
        cache_read_input_tokens=1000,
    )
    assert direct_gen.total_cost_microdollars == gw_cost
    assert after_usage - before_usage == gw_cost
    assert direct_gen.tokens_prompt == gw_gen.tokens_prompt == 1000
    assert direct_gen.cached_input_tokens == gw_gen.cached_input_tokens == 1000
    assert direct_gen.tokens_completion == 1


@pytest.mark.parametrize("route_path", ["/v1/messages", "/v1/chat/completions"])
@pytest.mark.parametrize("mode", ["whole", "stream_empty", "stream_delta_lowers_to_zero"])
def test_direct_anthropic_reported_zero_counts_not_replaced_by_estimate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    route_path: str,
    mode: str,
) -> None:
    model_id = "anthropic/claude-haiku-4.5"
    client, key = _live_client_and_key(tmp_path)
    request_id = f"msg_zero_{mode}"
    stream = mode != "whole"
    if mode == "whole":
        _install_fake_http(
            monkeypatch,
            post_json={
                "id": request_id,
                "type": "message",
                "role": "assistant",
                "content": [],
                "usage": {"input_tokens": 0, "output_tokens": 0},
                "stop_reason": "end_turn",
            },
        )
    elif mode == "stream_empty":
        _install_fake_http(
            monkeypatch,
            stream_lines=[
                "event: message_start",
                "data: "
                + json.dumps(
                    {
                        "type": "message_start",
                        "message": {
                            "id": request_id,
                            "type": "message",
                            "role": "assistant",
                            "usage": {"input_tokens": 0, "output_tokens": 0},
                        },
                    }
                ),
                "event: message_stop",
                'data: {"type":"message_stop"}',
            ],
        )
    else:
        _install_fake_http(
            monkeypatch,
            stream_lines=[
                "event: message_start",
                "data: "
                + json.dumps(
                    {
                        "type": "message_start",
                        "message": {
                            "id": request_id,
                            "type": "message",
                            "role": "assistant",
                            "usage": {"input_tokens": 10, "output_tokens": 1},
                        },
                    }
                ),
                "event: message_delta",
                "data: "
                + json.dumps(
                    {
                        "type": "message_delta",
                        "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                        "usage": {"input_tokens": 0, "output_tokens": 0},
                    }
                ),
                "event: message_stop",
                'data: {"type":"message_stop"}',
            ],
        )

    before_usage = _credit_usage(key["workspace_id"])
    payload = {
        "model": model_id,
        "max_tokens": 64,
        "messages": [{"role": "user", "content": "hello world"}],
    }
    if stream:
        with client.stream(
            "POST",
            route_path,
            headers={"authorization": f"Bearer {key['secret']}"},
            json={**payload, "stream": True},
        ) as resp:
            assert resp.status_code == 200
            b"".join(resp.iter_bytes())
    else:
        resp = client.post(
            route_path,
            headers={"authorization": f"Bearer {key['secret']}"},
            json=payload,
        )
        assert resp.status_code == 200, resp.text
    after_usage = _credit_usage(key["workspace_id"])

    direct_gen = _latest_direct_generation(request_id)
    gw_cost, gw_gen = _gateway_settle(
        client,
        key,
        model_id,
        actual_input_tokens=0,
        actual_output_tokens=0,
    )
    assert direct_gen.total_cost_microdollars == gw_cost == 0
    assert after_usage - before_usage == 0
    assert direct_gen.tokens_prompt == gw_gen.tokens_prompt == 0
    assert direct_gen.tokens_completion == 0


@pytest.mark.asyncio
async def test_adapters_and_streams_keep_reported_zero_and_estimate_unreported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = {"messages": [{"role": "user", "content": "a" * 400}]}
    _install_fake_http(
        monkeypatch,
        post_json={
            "id": "chatcmpl_zero",
            "choices": [{"message": {"content": "hello world"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0},
        },
    )
    openai_res = await openai_compatible_chat(
        MODELS["openai/gpt-4.1-mini"],
        request,
        api_key="openai-test-key",
        base_url="https://api.openai.com/v1",
    )
    assert openai_res.input_tokens == 0
    assert openai_res.output_tokens == 0
    assert openai_res.usage_estimated is False

    _install_fake_http(
        monkeypatch,
        post_json={
            "candidates": [{"content": {"parts": [{"text": "hello world"}]}, "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 0, "candidatesTokenCount": 0},
        },
    )
    gemini_res = await gemini_chat(
        MODELS["google/gemini-2.5-flash"],
        request,
        api_key="gemini-test-key",
    )
    assert gemini_res.input_tokens == 0
    assert gemini_res.output_tokens == 0
    assert gemini_res.usage_estimated is False

    openai_state = ProviderStreamState(provider_name="OpenAI", request_id="o", input_tokens=100)
    record_openai_stream_payload(
        openai_state,
        {
            "choices": [{"delta": {"content": "hello world"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0},
        },
    )
    assert openai_state.to_result().input_tokens == 0
    assert openai_state.to_result().output_tokens == 0

    gemini_state = ProviderStreamState(provider_name="Gemini", request_id="g", input_tokens=100)
    record_gemini_stream_payload(
        gemini_state,
        {
            "candidates": [{"content": {"parts": [{"text": "hello world"}]}, "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 0, "candidatesTokenCount": 0},
        },
    )
    assert gemini_state.to_result().input_tokens == 0
    assert gemini_state.to_result().output_tokens == 0

    # No event gave output_tokens, so to_result() estimates the output from its
    # text, as it did before cache writes were read.
    missing_out_state = ProviderStreamState(
        provider_name="Anthropic", request_id="a", input_tokens=100
    )
    record_anthropic_stream_payload(
        missing_out_state,
        {"type": "message_start", "message": {"id": "msg_no_out", "usage": {"input_tokens": 14}}},
    )
    record_anthropic_stream_payload(
        missing_out_state,
        {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "hello world"}},
    )
    missing_out_result = missing_out_state.to_result()
    assert missing_out_result.input_tokens == 14
    assert missing_out_result.output_tokens == estimate_tokens_from_text("hello world")


def test_reserve_estimates_and_embeddings_cost_unchanged_without_floor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    embed_model = MODELS["openai/text-embedding-3-small"]
    assert cost_microdollars(embed_model, 1, 0) == 0
    assert cost_microdollars(embed_model, 23, 0) == 0
    assert cost_microdollars(embed_model, 24, 0) == 1

    gpt_oss = MODELS["openai/gpt-oss-20b"]
    assert cost_microdollars(gpt_oss, 1, 1) == 0
    assert (
        _estimate_reserve(
            {"messages": [{"role": "user", "content": "a"}], "max_tokens": 1},
            gpt_oss,
            input_estimate=1,
        )
        == 0
    )

    client, key = _live_client_and_key(tmp_path)
    for token_count, expected_cost in ((1, 0), (23, 0), (24, 1)):
        _install_fake_http(
            monkeypatch,
            post_json={
                "object": "list",
                "data": [{"object": "embedding", "embedding": [0.1, 0.2], "index": 0}],
                "usage": {"prompt_tokens": token_count, "total_tokens": token_count},
            },
        )
        before_usage = _credit_usage(key["workspace_id"])
        resp = client.post(
            "/v1/embeddings",
            headers={"authorization": f"Bearer {key['secret']}"},
            json={"model": embed_model.id, "input": "a" * (token_count * 4)},
        )
        assert resp.status_code == 200, resp.text
        after_usage = _credit_usage(key["workspace_id"])
        generation = STORE.get_generation(resp.json()["trustedrouter"]["generation_id"])
        assert generation is not None
        assert generation.total_cost_microdollars == expected_cost
        assert after_usage - before_usage == expected_cost


@pytest.mark.parametrize("stream", [False, True], ids=["whole", "stream"])
def test_direct_chat_actual_cost_applies_one_microdollar_floor_like_gateway(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stream: bool,
) -> None:
    model_id = "openai/tiny-chat-fixture"
    tier = PriceTier(None, 1_000, 1_000, None)
    fixture_model = Model(
        id=model_id,
        name="Tiny Chat Fixture",
        provider="openai",
        context_length=131_072,
        prepaid_available=True,
        prompt_price_microdollars_per_million_tokens=1_000,
        completion_price_microdollars_per_million_tokens=1_000,
        published_prompt_price_microdollars_per_million_tokens=1_000,
        published_completion_price_microdollars_per_million_tokens=1_000,
        price_tiers=(tier,),
        published_price_tiers=(tier,),
    )
    serve_on_fixture_route(
        monkeypatch,
        model_id,
        "openai",
        author="openai",
        model=fixture_model,
        prompt_price_microdollars_per_million_tokens=1_000,
        completion_price_microdollars_per_million_tokens=1_000,
        price_tiers=(tier,),
        published_price_tiers=(tier,),
    )
    assert _estimate_reserve({"max_tokens": 1}, fixture_model, input_estimate=1) == 0

    client, key = _live_client_and_key(tmp_path)
    request_id = f"chatcmpl_tiny_{'stream' if stream else 'whole'}"
    if stream:
        _install_fake_http(
            monkeypatch,
            stream_lines=[
                "data: "
                + json.dumps(
                    {
                        "id": request_id,
                        "object": "chat.completion.chunk",
                        "model": model_id,
                        "choices": [{"index": 0, "delta": {"content": "x"}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 1, "completion_tokens": 1},
                    }
                ),
                "data: [DONE]",
            ],
        )
    else:
        _install_fake_http(
            monkeypatch,
            post_json={
                "id": request_id,
                "choices": [{"message": {"content": "x"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            },
        )

    before_usage = _credit_usage(key["workspace_id"])
    payload = {
        "model": model_id,
        "max_tokens": 1,
        "messages": [{"role": "user", "content": "a"}],
    }
    if stream:
        with client.stream(
            "POST",
            "/v1/chat/completions",
            headers={"authorization": f"Bearer {key['secret']}"},
            json={**payload, "stream": True},
        ) as resp:
            assert resp.status_code == 200
            b"".join(resp.iter_bytes())
    else:
        resp = client.post(
            "/v1/chat/completions",
            headers={"authorization": f"Bearer {key['secret']}"},
            json=payload,
        )
        assert resp.status_code == 200, resp.text
    after_usage = _credit_usage(key["workspace_id"])

    direct_gen = _latest_direct_generation(request_id)
    gw_cost, _ = _gateway_settle(
        client,
        key,
        model_id,
        actual_input_tokens=1,
        actual_output_tokens=1,
    )
    assert direct_gen.total_cost_microdollars == gw_cost == 1
    assert after_usage - before_usage == 1


@pytest.mark.parametrize("stream", [False, True], ids=["whole", "stream"])
def test_direct_inclusive_cached_exceeding_input_matches_gateway_settle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stream: bool,
) -> None:
    model_id = "openai/gpt-4.1-mini"
    client, key = _live_client_and_key(tmp_path)
    request_id = f"chatcmpl_excess_cached_{'stream' if stream else 'whole'}"
    usage = {
        "prompt_tokens": 100,
        "completion_tokens": 1,
        "prompt_tokens_details": {"cached_tokens": 200},
    }
    if stream:
        _install_fake_http(
            monkeypatch,
            stream_lines=[
                "data: "
                + json.dumps(
                    {
                        "id": request_id,
                        "object": "chat.completion.chunk",
                        "model": "gpt-4.1-mini",
                        "choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}],
                        "usage": usage,
                    }
                ),
                "data: [DONE]",
            ],
        )
    else:
        _install_fake_http(
            monkeypatch,
            post_json={
                "id": request_id,
                "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                "usage": usage,
            },
        )

    before_usage = _credit_usage(key["workspace_id"])
    payload = {
        "model": model_id,
        "max_tokens": 64,
        "messages": [{"role": "user", "content": "hello"}],
    }
    if stream:
        with client.stream(
            "POST",
            "/v1/chat/completions",
            headers={"authorization": f"Bearer {key['secret']}"},
            json={**payload, "stream": True},
        ) as resp:
            assert resp.status_code == 200
            b"".join(resp.iter_bytes())
    else:
        resp = client.post(
            "/v1/chat/completions",
            headers={"authorization": f"Bearer {key['secret']}"},
            json=payload,
        )
        assert resp.status_code == 200, resp.text
    after_usage = _credit_usage(key["workspace_id"])

    direct_gen = _latest_direct_generation(request_id)
    gw_cost, gw_gen = _gateway_settle(
        client,
        key,
        model_id,
        actual_input_tokens=100,
        actual_output_tokens=1,
        cache_read_input_tokens=200,
    )
    capped_cost = cost_microdollars(MODELS[model_id], 100, 1, cached_input_tokens=100)
    assert gw_cost == capped_cost
    assert direct_gen.total_cost_microdollars == gw_cost
    assert after_usage - before_usage == gw_cost
    assert direct_gen.tokens_prompt == gw_gen.tokens_prompt == 100
    assert direct_gen.cached_input_tokens == gw_gen.cached_input_tokens == 100
    assert direct_gen.tokens_completion == 1


@pytest.mark.parametrize("stream", [False, True], ids=["whole", "stream"])
def test_direct_kimi_prices_serving_endpoint_tariff_matching_gateway(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stream: bool,
) -> None:
    model_id = "moonshotai/kimi-k2.6"
    model = MODELS[model_id]
    endpoint = endpoint_for_id(f"{model_id}@kimi/prepaid")
    assert endpoint is not None
    client, key = _live_client_and_key(tmp_path)
    request_id = f"chatcmpl_kimi_ep_{'stream' if stream else 'whole'}"
    usage = {
        "prompt_tokens": 1000,
        "completion_tokens": 1,
        "prompt_tokens_details": {"cached_tokens": 1000},
    }
    if stream:
        _install_fake_http(
            monkeypatch,
            stream_lines=[
                "data: "
                + json.dumps(
                    {
                        "id": request_id,
                        "object": "chat.completion.chunk",
                        "model": "kimi-k2.6",
                        "choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}],
                        "usage": usage,
                    }
                ),
                "data: [DONE]",
            ],
        )
    else:
        _install_fake_http(
            monkeypatch,
            post_json={
                "id": request_id,
                "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                "usage": usage,
            },
        )

    before_usage = _credit_usage(key["workspace_id"])
    payload = {
        "model": model_id,
        "max_tokens": 64,
        "messages": [{"role": "user", "content": "hello"}],
    }
    if stream:
        with client.stream(
            "POST",
            "/v1/chat/completions",
            headers={"authorization": f"Bearer {key['secret']}"},
            json={**payload, "stream": True},
        ) as resp:
            assert resp.status_code == 200
            b"".join(resp.iter_bytes())
    else:
        resp = client.post(
            "/v1/chat/completions",
            headers={"authorization": f"Bearer {key['secret']}"},
            json=payload,
        )
        assert resp.status_code == 200, resp.text
    after_usage = _credit_usage(key["workspace_id"])

    direct_gen = _latest_direct_generation(request_id)
    gw_cost, gw_gen = _gateway_settle(
        client,
        key,
        model_id,
        actual_input_tokens=1000,
        actual_output_tokens=1,
        cache_read_input_tokens=1000,
        provider={"only": ["kimi"]},
    )
    assert direct_gen.total_cost_microdollars == gw_cost
    assert after_usage - before_usage == gw_cost
    assert direct_gen.tokens_prompt == gw_gen.tokens_prompt == 1000
    assert direct_gen.cached_input_tokens == gw_gen.cached_input_tokens == 1000
    if endpoint.price_tiers != model.price_tiers:
        assert direct_gen.total_cost_microdollars != cost_microdollars(
            model, 1000, 1, cached_input_tokens=1000
        )


def test_direct_falls_back_to_model_tariff_when_serving_endpoint_absent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model_id = "openai/direct-no-endpoint-fixture"
    tier = PriceTier(None, 422_000, 1_688_000, 105_500)
    fixture_model = Model(
        id=model_id,
        name="No Endpoint Fixture",
        provider="openai",
        context_length=8192,
        prepaid_available=True,
        prompt_price_microdollars_per_million_tokens=422_000,
        completion_price_microdollars_per_million_tokens=1_688_000,
        published_prompt_price_microdollars_per_million_tokens=422_000,
        published_completion_price_microdollars_per_million_tokens=1_688_000,
        price_tiers=(tier,),
        published_price_tiers=(tier,),
    )
    monkeypatch.setitem(MODELS, model_id, fixture_model)
    assert endpoint_for_id(f"{model_id}@openai/prepaid") is None

    client, key = _live_client_and_key(tmp_path)
    _install_fake_http(
        monkeypatch,
        post_json={
            "id": "chatcmpl_no_ep_fallback",
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {
                "prompt_tokens": 100,
                "completion_tokens": 1,
                "prompt_tokens_details": {"cached_tokens": 200},
            },
        },
    )
    resp = client.post(
        "/v1/chat/completions",
        headers={"authorization": f"Bearer {key['secret']}"},
        json={
            "model": model_id,
            "max_tokens": 64,
            "messages": [{"role": "user", "content": "hello"}],
        },
    )
    assert resp.status_code == 200, resp.text
    direct_gen = _latest_direct_generation("chatcmpl_no_ep_fallback")
    assert direct_gen.cached_input_tokens == direct_gen.tokens_prompt == 100
    # ceil(100 * 0.1055) cached input + ceil(1 * 1.688) output.
    assert direct_gen.total_cost_microdollars == 13


@pytest.mark.parametrize("stream", [False, True])
def test_direct_charge_uses_the_prices_from_before_the_request_was_sent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stream: bool,
) -> None:
    model_id = "anthropic/claude-haiku-4.5"
    client, key = _live_client_and_key(tmp_path)
    request_id = f"msg_price_change_{'stream' if stream else 'whole'}"
    usage = {
        "input_tokens": 14,
        "output_tokens": 2,
        "cache_read_input_tokens": 1000,
        "cache_creation_input_tokens": 2000,
    }
    events: list[str] = []

    def price_now(endpoint: Any) -> Any:
        current = effective_endpoint(endpoint)
        events.append("priced")
        if "sent" not in events:
            return current
        return replace(
            current,
            prompt_price_microdollars_per_million_tokens=90_000_000,
            completion_price_microdollars_per_million_tokens=90_000_000,
            price_tiers=(),
        )

    monkeypatch.setattr("trusted_router.services.inference.effective_endpoint", price_now)
    if stream:
        _install_fake_http(
            monkeypatch,
            stream_lines=_anthropic_sse_lines(
                request_id=request_id, start_usage=usage, delta_usage={"output_tokens": 2}
            ),
            on_send=lambda: events.append("sent"),
        )
    else:
        _install_fake_http(
            monkeypatch,
            post_json={
                "id": request_id,
                "content": [{"type": "text", "text": "ok"}],
                "stop_reason": "end_turn",
                "usage": usage,
            },
            on_send=lambda: events.append("sent"),
        )

    payload = {
        "model": model_id,
        "max_tokens": 64,
        "messages": [{"role": "user", "content": "hello"}],
        "stream": stream,
    }
    with client.stream(
        "POST",
        "/v1/messages",
        headers={"authorization": f"Bearer {key['secret']}"},
        json=payload,
    ) as resp:
        assert resp.status_code == 200
        b"".join(resp.iter_bytes())

    assert events == ["priced", "sent"]
    gw_cost, _ = _gateway_settle(
        client,
        key,
        model_id,
        actual_input_tokens=14,
        actual_output_tokens=2,
        cache_read_input_tokens=1000,
        cache_creation_input_tokens=2000,
    )
    assert _latest_direct_generation(request_id).total_cost_microdollars == gw_cost


def test_gemini_stream_takes_a_later_lower_reasoning_count() -> None:
    state = ProviderStreamState(provider_name="Gemini", request_id="g", input_tokens=100)
    record_gemini_stream_payload(
        state,
        {"usageMetadata": {"promptTokenCount": 1000, "candidatesTokenCount": 50, "thoughtsTokenCount": 10}},
    )
    assert state.output_tokens == 60
    record_gemini_stream_payload(state, {"usageMetadata": {"thoughtsTokenCount": 0}})
    assert state.reasoning_tokens == 0
    assert state.output_tokens == 50
