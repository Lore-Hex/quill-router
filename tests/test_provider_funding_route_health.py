"""A provider's out-of-funds answer on TR's account pages as a recharge, not an outage.

2026-12-02: TR's prepaid accounts at Z.ai (HTTP 429, code 1113 "Insufficient
balance or no resource package. Please recharge.") and abliterate (HTTP 402
"Insufficient balance") ran dry. The attested gateway already recognizes both
as a funding failure and answers the caller with a fixed HTTP 503
provider_error that hides the provider's words (quill-cloud-proxy #848). The
configured-route probe recorded that as an ordinary outage, so route health
paged "route-availability: zai/z-ai/glm-5.3 failed N consecutive probes
(latest: provider_error, HTTP 503)" and nobody learned the fix was a recharge.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import threading
from typing import Any

import httpx
import pytest

from trusted_router.config import Settings
from trusted_router.dashboard import public_leaderboard_html
from trusted_router.provider_reliability import FailureOwner, classify_provider_failure
from trusted_router.storage_generations import InMemoryGenerations
from trusted_router.storage_models import ProviderBenchmarkSample
from trusted_router.synthetic.leaderboard import aggregate_leaderboard
from trusted_router.synthetic.probes import SyntheticTarget, provider_rotation_probe
from trusted_router.synthetic.route_health import (
    UnservedRoute,
    evaluate_route_health,
    evaluate_unserved_routes,
    report_route_health,
)

TARGET = SyntheticTarget("rotation", "https://api.trustedrouter.com/v1", "us-central1")
ROUTE = ("zai", "z-ai/glm-5.3")
ABLITERATE = ("abliterate", "abliterate/abliterate-0.3-fast")
# quill-cloud-proxy enclave-go/cmd/enclave/http_io.go providerErrorBody for a
# funding failure on a prepaid route: neutral status and message, no provider
# code, param or raw body.
GATEWAY_FUNDING_503 = {
    "error": {
        "message": (
            "The provider for this model is temporarily unavailable. "
            "Retry later or choose another model."
        ),
        "type": "provider_error",
        "code": None,
        "param": None,
        "source": "provider",
        "status": 503,
    }
}
ZAI_RECHARGE = "Insufficient balance or no resource package. Please recharge."


def _passthrough(status: int, message: str, code: str | None = None) -> dict[str, Any]:
    # How a gateway without the funding mask relays a provider's own reply.
    return {"error": {"message": message, "type": "provider_error", "code": code,
                      "param": None, "source": "provider", "status": status}}


async def _probe(handler: Any, route: tuple[str, str] = ROUTE) -> ProviderBenchmarkSample:
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        return await provider_rotation_probe(
            client,
            TARGET,
            monitor_region="us-central1",
            api_key="sk-test",  # noqa: S106 - test placeholder.
            provider=route[0],
            model=route[1],
        )


def _json(status: int, body: dict[str, Any]) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json=body)

    return handler


@pytest.mark.asyncio
async def test_probe_names_the_gateways_out_of_funds_answer() -> None:
    sample = await _probe(_json(503, GATEWAY_FUNDING_503))

    assert sample.error_type == "provider_funding"
    assert (sample.status, sample.error_status, sample.usage_type) == ("error", 503, "Credits")
    # TR's own account, so it no longer lowers the provider's public uptime.
    attribution = classify_provider_failure(
        status=sample.status, error_type=sample.error_type,
        error_status=sample.error_status, usage_type=sample.usage_type,
    )
    assert attribution.owner == FailureOwner.TRUSTEDROUTER
    assert not attribution.counts_toward_provider_availability


@pytest.mark.asyncio
async def test_probe_names_the_out_of_funds_answer_in_a_stream_error_frame() -> None:
    # The gateway's terminal chat frame carries the same providerErrorBody.
    frame = {
        "choices": [{"index": 0, "delta": {}, "finish_reason": "error"}],
        "error": GATEWAY_FUNDING_503["error"],
    }
    body = b"data: " + json.dumps(frame).encode() + b"\n\ndata: [DONE]\n\n"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body)

    sample = await _probe(handler)

    assert (sample.error_type, sample.error_status) == ("provider_funding", 503)


@pytest.mark.asyncio
@pytest.mark.parametrize(("route", "status", "body"), [
    (ROUTE, 429, _passthrough(429, ZAI_RECHARGE, code="1113")),
    (ABLITERATE, 402, _passthrough(402, "Insufficient balance")),
    # A bare provider body with no OpenAI-shaped error object still has its 402.
    (ABLITERATE, 402, {"detail": "Insufficient balance"}),
])
async def test_probe_names_a_relayed_provider_out_of_funds_reply(
    route: tuple[str, str], status: int, body: dict[str, Any],
) -> None:
    sample = await _probe(_json(status, body), route)

    assert (sample.error_type, sample.error_status) == ("provider_funding", status)
    assert sample.provider == route[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "body", "expected"), [
    # An ordinary outage keeps its class, even worded like money (the
    # gateway's own negative case).
    (503, _passthrough(503, "upstream overloaded"), "provider_error"),
    (503, _passthrough(503, "insufficient balance of GPUs"), "provider_error"),
    # A rate limit is capacity, not an empty account.
    (429, _passthrough(429, "Rate limit reached for requests"), "provider_error"),
    # TR's own monitor workspace out of credits is ours, not the provider's.
    (402, {"error": {"message": "Insufficient credits", "type": "insufficient_credits",
                     "source": "router", "status": 402}}, "monitor_account_unavailable"),
    # The same words from the router are not the gateway's provider answer.
    (503, {"error": {**GATEWAY_FUNDING_503["error"], "source": "router"}}, "router_error"),
])
async def test_probe_leaves_other_failures_alone(
    status: int, body: dict[str, Any], expected: str,
) -> None:
    sample = await _probe(_json(status, body))

    assert sample.error_type == expected


class _Store:
    """The in-memory backend's own route and refusal reads."""

    def __init__(self, samples: list[ProviderBenchmarkSample]) -> None:
        self.memory = InMemoryGenerations(lock=threading.RLock(), add_usage_to_key=lambda *a, **k: None)
        self.memory.provider_benchmarks = list(samples)

    def provider_route_benchmark_samples(self, **kwargs: Any) -> list[ProviderBenchmarkSample]:
        return self.memory.route_benchmark_samples(**kwargs)

    def provider_account_refusal_samples(self, **kwargs: Any) -> list[ProviderBenchmarkSample]:
        return self.memory.account_refusal_samples(**kwargs)


async def _streak(
    status: int = 503, body: dict[str, Any] = GATEWAY_FUNDING_503, *, count: int = 6,
) -> list[ProviderBenchmarkSample]:
    """``count`` probes of the same answer, one per hour, newest now."""
    sample = await _probe(_json(status, body))
    now = dt.datetime.now(dt.UTC)
    return [
        dataclasses.replace(
            sample, id=f"probe-{hours}",
            created_at=(now - dt.timedelta(hours=hours)).isoformat(),
        )
        for hours in range(count)
    ]


@pytest.mark.asyncio
async def test_an_out_of_funds_streak_is_configuration_not_availability() -> None:
    [flag] = evaluate_route_health(_Store(await _streak()), routes=[ROUTE])  # type: ignore[arg-type]

    assert (flag.kind, flag.newest_error_type, flag.failures) == (
        "configuration", "provider_funding", 6,
    )
    assert not flag.account_refusal
    # Positive control: an ordinary 503 streak still pages as availability.
    outage = await _streak(503, _passthrough(503, "upstream overloaded"))
    [flag] = evaluate_route_health(_Store(outage), routes=[ROUTE])  # type: ignore[arg-type]
    assert flag.kind == "availability"


@pytest.mark.asyncio
async def test_out_of_funds_alert_says_recharge_and_carries_no_provider_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from trusted_router.synthetic import alerts

    captured: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(alerts, "ops_alert", lambda message, **kw: captured.append((message, kw)))
    # A relayed reply stores the provider's words; the alert must not repeat them.
    samples = await _streak(429, _passthrough(429, ZAI_RECHARGE, code="1113"))
    flags = evaluate_route_health(_Store(samples), routes=[ROUTE])  # type: ignore[arg-type]

    report_route_health(flags)

    (message, kwargs), = captured
    assert message == (
        "route-configuration: TR's account at zai is out of balance; recharge it "
        "(z-ai/glm-5.3 failed 6 consecutive configured-route probes over at least 30 minutes "
        "with the provider's out-of-funds answer, provider_funding); "
        "excluded from provider uptime, not operations"
    )
    assert "recharge." not in message and "1113" not in message
    assert kwargs["fingerprint"] == ["route-configuration", *ROUTE]
    assert kwargs["tags"] == {"route_provider": "zai", "route_model": "z-ai/glm-5.3"}


@pytest.mark.asyncio
async def test_a_dry_account_is_not_held_one_route_at_a_time() -> None:
    # Eight hourly failures: past the six-hour outage hold's span. Every model
    # on the account fails alike, so no sibling success proves the provider
    # serves and the price refresh holds nothing, exactly as for a
    # provider-wide 401/403. The alert above is the action.
    samples = await _streak(count=8)
    sibling = [dataclasses.replace(s, id=f"sib-{s.id}", model="z-ai/glm-5.2") for s in samples]
    routes = [ROUTE, ("zai", "z-ai/glm-5.2")]

    assert evaluate_unserved_routes(_Store(samples + sibling), routes=routes) == []  # type: ignore[arg-type]

    # Unchanged: a model failing this way while the same account serves another
    # model (a missing per-model plan) is held like any other outage.
    served = dataclasses.replace(
        sibling[0], id="sib-served", status="success", error_type=None, error_status=None,
        error_message=None, created_at=dt.datetime.now(dt.UTC).isoformat(),
    )
    [held] = evaluate_unserved_routes(  # type: ignore[arg-type]
        _Store(samples + sibling + [served]), routes=routes,
    )
    assert ((held.provider, held.model), held.kind) == (ROUTE, "unavailable")


@pytest.mark.asyncio
async def test_public_leaderboard_never_says_funding() -> None:
    # Saying "provider_funding" publicly announces that one of TR's provider
    # accounts ran dry. The public page and its JSON show a neutral
    # account-side label; the stored sample keeps the internal type.
    probe = await _probe(_json(503, GATEWAY_FUNDING_503))
    legacy = [
        dataclasses.replace(probe, id="legacy-quota", error_type="insufficient_quota",
                            error_status=429),
        dataclasses.replace(probe, id="legacy-402", error_type=None, error_status=402),
    ]
    assert probe.error_type == "provider_funding"

    snapshot = aggregate_leaderboard([probe, *legacy])
    snapshot["generated_at"] = "2026-12-02T00:00:00Z"
    html = public_leaderboard_html(Settings(environment="test"), snapshot)

    assert "funding" not in json.dumps(snapshot).lower()
    assert "funding" not in html.lower()
    for row in (*snapshot["models"], *snapshot["providers"]):
        assert row["excluded_reasons"] == {"trustedrouter_account_config": 3}
        assert row["top_excluded"] == "trustedrouter_account_config"
    assert "trustedrouter_account_config: 3" in html


def test_public_unserved_routes_json_never_says_funding(monkeypatch: pytest.MonkeyPatch) -> None:
    from trusted_router.routes import public
    from trusted_router.synthetic import route_health

    held = UnservedRoute(
        *ROUTE, samples=8, first_failure_at="2026-12-02T00:00:00Z",
        last_failure_at="2026-12-02T07:00:00Z",
        error_types=("provider_error", "provider_funding"), kind="unavailable",
    )
    monkeypatch.setattr(route_health, "evaluate_unserved_routes", lambda *a, **k: [held])

    body = public._unserved_routes_json_body()

    assert b"funding" not in body.lower()
    [route] = json.loads(body)["routes"]
    assert route["error_types"] == ["provider_error", "trustedrouter_account_config"]
