from __future__ import annotations

import itertools
import json
from dataclasses import replace

import httpx
import pytest

from trusted_router.catalog import MODEL_ENDPOINTS
from trusted_router.config import Settings
from trusted_router.probed_routes import rotation_candidates
from trusted_router.provider_contracts import (
    LOCAL_GATEWAY_MODELS,
    PEANUT_ENDPOINT,
    PEANUT_ID,
    WALNUT_ID,
)
from trusted_router.synthetic import cli, peanut, probes, throughput


def test_peanut_is_a_public_probe_target_only(monkeypatch: pytest.MonkeyPatch) -> None:
    pool = rotation_candidates()
    assert "trustedrouter" not in pool and PEANUT_ID not in pool.get("hixtube", [])
    peanut.include_local_route(pool)
    peanut.include_local_route(pool)
    assert pool["hixtube"].count(PEANUT_ID) == 1
    assert pool["hixtube"].count(WALNUT_ID) == 1
    assert probes.rotation_candidates() == pool
    peanut.exclude_local_route(pool)
    assert pool == rotation_candidates()
    assert PEANUT_ID in throughput._text_routes()["hixtube"]
    assert throughput.credits_endpoint_prices(*peanut.ROUTE) == (10_000, 10_000)
    ep = MODEL_ENDPOINTS[PEANUT_ENDPOINT]
    monkeypatch.setitem(MODEL_ENDPOINTS, PEANUT_ENDPOINT, replace(ep, upstream_id="another-worker"))
    changed: dict[str, list[str]] = {}
    peanut.include_local_route(changed)
    assert changed == {"hixtube": [WALNUT_ID]}
    assert throughput.credits_endpoint_prices(*peanut.ROUTE) is None


def test_both_local_routes_in_fixed_sweep() -> None:
    inventory = throughput.throughput_candidates(limit=None)
    for route in peanut.ROUTES:
        assert inventory.count(route) == 1
        assert inventory.index(route) < throughput._fixed_slots(throughput.THROUGHPUT_SWEEP_LIMIT)
        assert throughput.credits_endpoint_prices(*route) == (10_000, 10_000)


@pytest.mark.asyncio
@pytest.mark.parametrize("sustained", [False, True])
@pytest.mark.parametrize("bad", [
    "", "fallback", "provider", "endpoint", "missing", "truncated", "region", "estimated",
    "incomplete", "bad_tokens", "conflicting", "no_usage", "duplicate_done",
])
@pytest.mark.parametrize("model", [PEANUT_ID, WALNUT_ID])
async def test_public_pin_and_local_receipt(sustained: bool, bad: str, model: str) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        body = json.loads(request.content)
        assert body["model"] == model and "temperature" not in body
        assert body["provider"] == {
            "only": ["hixtube"], "min_privacy": "trusted", "allow_fallbacks": False,
            "usage": "credits", "data_collection": "deny",
        }
        assert body["stream_options"]["include_usage"]
        assert request.headers["X-OpenRouter-Metadata"] == "enabled"
        assert 0 < body["max_tokens"] <= 1024
        if sustained:
            assert body["max_tokens"] == 1024
        identity = {
            "selected_provider": "other" if bad == "provider" else "trustedrouter",
            "selected_endpoint": "other" if bad == "endpoint" else LOCAL_GATEWAY_MODELS[model][1],
            "selected_model": model,
            "gateway_region": "other" if bad == "region" else "us-central1",
        }
        frames = [
            {"choices": [{"delta": {"content": "ok"}, "finish_reason": None if bad == "incomplete" else "stop"}]},
            {"choices": [], "usage": {"provider_usage": {} if bad == "missing" else identity}},
            {"choices": [], "usage": {"usage_estimated": bad == "estimated",
                                        "provider_usage": {"upstream_attempt_count": 1, "fallback_candidate_count": 1,
                                                           "fallback_attempt_count": int(bad == "fallback")}}},
        ]
        if bad != "no_usage":
            frames.insert(1, {"choices": [], "usage": {
                "prompt_tokens": 10, "completion_tokens": True if bad == "bad_tokens" else 3,
            }})
        if bad == "conflicting":
            frames.append({"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 9}})
        sse = "".join("data: " + json.dumps(f) + "\n\n" for f in frames)
        if bad == "duplicate_done":
            sse += "data: [DONE]\n\n"
        return httpx.Response(200, headers={"x-trustedrouter-provider": "trustedrouter"},
                              content=sse if bad == "truncated" else sse + "data: [DONE]\n\n")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        target = probes.SyntheticTarget("rotation", peanut.GATEWAY, "us-central1")
        clock = itertools.count(0, 0.1).__next__
        if sustained:
            result = await probes.provider_throughput_probe(
                client, target, monitor_region="test", api_key="fixture", provider="hixtube",
                model=model, clock=clock, max_tokens=2000,
            )
        else:
            result = await probes.provider_rotation_probe(
                client, target, monitor_region="test", api_key="fixture", provider="hixtube",
                model=model, clock=clock,
            )
    assert calls == 1
    assert result.provider == "hixtube" and result.model == model
    if bad:
        assert result.status != "success" and result.error_type == f"invalid_{model.split('/')[1]}_receipt"
    else:
        assert result.status == "success"
        assert result.first_token_milliseconds == 100
        if sustained:
            assert result.speed_tokens_per_second == 15


@pytest.mark.asyncio
@pytest.mark.parametrize("base,attested", [("https://other.example/v1", False), (peanut.GATEWAY, True)])
async def test_no_peanut_probe_off_gcp(monkeypatch: pytest.MonkeyPatch, base: str, attested: bool) -> None:
    settings = Settings(environment="test", api_base_url=base, synthetic_canonical_attested=attested)
    monkeypatch.setattr(cli, "throughput_candidates", lambda **kw: [peanut.ROUTE])
    monkeypatch.setattr(cli, "choose_throughput_targets", lambda *args, **kw: [peanut.ROUTE])
    monkeypatch.setattr(cli, "probe_throughput_route", lambda *args, **kw: pytest.fail("unexpected request"))
    assert await cli._throughput_pass(
        settings=settings, monitor_region="test", api_key="fixture", route_limit=1,
        max_tokens=1024, timeout_seconds=90, timeout_ceiling_seconds=210, interval_seconds=300,
    ) == []
