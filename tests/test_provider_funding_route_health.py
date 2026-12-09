"""A provider's out-of-funds answer on TR's account pages as a recharge, not an outage.

A provider whose prepaid upstream account is out of funds answers with an HTTP
402, or with funding wording on another 4xx (for example a 429 "Insufficient
balance ... Please recharge"). The attested gateway recognizes that as a
funding failure and answers the caller with a fixed HTTP 503 provider_error
that hides the provider's words (quill-cloud-proxy #848). Without the funding
classification the configured-route probe records an ordinary outage, so
route health pages "route-availability: ... (latest: provider_error, HTTP
503)" and the alert never says the fix is a recharge.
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
# The gateway's circuit-open answer (quill-cloud-proxy provider_circuit.go
# providerCircuitOpenMessage): the same neutral body shape as the funding
# mask, but a capacity answer.
GATEWAY_CIRCUIT_OPEN_503 = {
    "error": {
        **GATEWAY_FUNDING_503["error"],
        "message": (
            "All providers for this model are temporarily unavailable. "
            "Retry after the Retry-After interval."
        ),
    }
}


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
    # The gateway's circuit-open 503 has the masked shape and also says
    # "temporarily unavailable"; only the exact funding message counts.
    (503, GATEWAY_CIRCUIT_OPEN_503, "provider_error"),
])
async def test_probe_leaves_other_failures_alone(
    status: int, body: dict[str, Any], expected: str,
) -> None:
    sample = await _probe(_json(status, body))

    assert sample.error_type == expected


# A provider 5xx the gateway passes through always carries the provider's raw
# body in metadata.raw (providerErrorBody), and may carry the provider's code
# or param. The gateway's funding mask has none of them, so a provider that
# copies the public message text into its own 503 is still an outage.
_COPIED_MESSAGE_BODIES = [
    {**GATEWAY_FUNDING_503["error"],
     "metadata": {"provider_name": "upstream", "raw": '{"message": "copied"}'}},
    {**GATEWAY_FUNDING_503["error"], "metadata": {"provider_request_id": "req-1"}},
    {**GATEWAY_FUNDING_503["error"], "code": "service_unavailable"},
    {**GATEWAY_FUNDING_503["error"], "param": "model"},
]


@pytest.mark.asyncio
@pytest.mark.parametrize("error", _COPIED_MESSAGE_BODIES)
async def test_probe_needs_the_gateways_masked_shape_not_just_its_words(
    error: dict[str, Any],
) -> None:
    sample = await _probe(_json(503, {"error": error}))

    assert (sample.error_type, sample.error_status) == ("provider_error", 503)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", _COPIED_MESSAGE_BODIES)
async def test_stream_error_frame_needs_the_masked_shape_too(error: dict[str, Any]) -> None:
    frame = {"choices": [{"index": 0, "delta": {}, "finish_reason": "error"}], "error": error}
    body = b"data: " + json.dumps(frame).encode() + b"\n\ndata: [DONE]\n\n"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body)

    sample = await _probe(handler)

    assert (sample.error_type, sample.error_status) == ("provider_error", 503)


@pytest.mark.asyncio
async def test_stream_tap_judges_the_frame_the_error_came_from() -> None:
    # The stream observer stops at the first error frame, so the shape check
    # must read that frame's object, not a later one in the same chunk.
    def frame(error: dict[str, Any]) -> bytes:
        body = {"choices": [{"index": 0, "delta": {}, "finish_reason": "error"}], "error": error}
        return b"data: " + json.dumps(body).encode() + b"\n\n"

    later = {**GATEWAY_FUNDING_503["error"], "metadata": {"raw": "later frame"}}
    content = frame(GATEWAY_FUNDING_503["error"]) + frame(later) + b"data: [DONE]\n\n"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=content)

    sample = await _probe(handler)

    assert (sample.error_type, sample.error_status) == ("provider_funding", 503)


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


def _as(
    sample: ProviderBenchmarkSample, error_type: str, error_status: int | None,
) -> ProviderBenchmarkSample:
    # A provider-side failure that counts toward uptime ("error"), at the
    # same time as ``sample``.
    return dataclasses.replace(
        sample, status="error", error_type=error_type, error_status=error_status,
        error_message="other failure",
    )


def _flags(samples: list[ProviderBenchmarkSample]) -> list[tuple[str, str | None, int]]:
    flags = evaluate_route_health(_Store(samples), routes=[ROUTE])  # type: ignore[arg-type]
    return [(flag.kind, flag.newest_error_type, flag.failures) for flag in flags]


@pytest.mark.asyncio
async def test_a_timeout_inside_an_out_of_funds_streak_does_not_flip_it_to_availability() -> None:
    # Eight hourly out-of-funds answers, newest first, with one timeout at
    # hour 2 and one plain 503 at hour 5. Neither says anything about the
    # account: the streak stays configuration, counting the six funding
    # answers, instead of paging availability over all eight failures.
    samples = await _streak(count=8)
    samples[2] = _as(samples[2], "ReadTimeout", None)
    samples[5] = _as(samples[5], "provider_error", 503)

    assert _flags(samples) == [("configuration", "provider_funding", 6)]


@pytest.mark.asyncio
async def test_new_out_of_funds_answers_over_older_plain_503s_never_page_availability() -> None:
    # Right after deploy: the gateway's same answer was stored as
    # provider_error 503 before probes could name it. Three new funding
    # answers over five old 503s are too few for the configured-route rule,
    # and the newest answer is out-of-funds, so nothing pages as an outage.
    samples = await _streak(count=8)
    old = [_as(sample, "provider_error", 503) for sample in samples[3:]]

    assert _flags(samples[:3] + old) == []

    # Once six funding answers have arrived, the recharge alert pages.
    samples = await _streak(count=11)
    old = [_as(sample, "provider_error", 503) for sample in samples[6:]]
    assert _flags(samples[:6] + old) == [("configuration", "provider_funding", 6)]


@pytest.mark.asyncio
async def test_a_real_outage_still_pages_availability_beside_funding_answers() -> None:
    # Guard: the newest answer decides first. One old out-of-funds answer
    # inside a run of plain 503s does not silence the outage...
    samples = await _streak(count=8)
    outage = [_as(sample, "provider_error", 503) for sample in samples]
    outage[3] = samples[3]

    assert _flags(outage) == [("availability", "provider_error", 8)]

    # ...and an outage that follows an out-of-funds streak (no success in
    # between) pages availability as soon as its newest answer is not funding.
    after = [_as(samples[0], "provider_error", 503), *samples[1:]]
    assert _flags(after) == [("availability", "provider_error", 8)]


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "body"), [
    (503, {"error": {"message": "database contention, retry", "type": "server_error",
                     "source": "router", "status": 503}}),
    (402, {"error": {"message": "Insufficient credits", "type": "insufficient_credits",
                     "source": "router", "status": 402}}),
])
async def test_a_router_origin_failure_inside_an_out_of_funds_streak_keeps_it_configuration(
    status: int, body: dict[str, Any],
) -> None:
    # Our own failure (router- or monitor-origin) is stored as "unsupported":
    # the availability rule drops it, so if it ended the configured-route
    # streak nothing would page at all. It neither counts nor ends it.
    ours = await _probe(_json(status, body))
    assert ours.status == "unsupported"
    assert ours.error_type in {"router_database_contention", "monitor_account_unavailable"}
    samples = await _streak(count=8)
    samples[2] = dataclasses.replace(ours, id="ours", created_at=samples[2].created_at)

    assert _flags(samples) == [("configuration", "provider_funding", 7)]


@pytest.mark.asyncio
async def test_any_other_failure_ends_an_out_of_funds_streak() -> None:
    # Only transients and our own failures are skipped. An empty stream is
    # the provider failing in another way: it ends the configured-route
    # streak (two funding answers are too few), and the route pages
    # availability over all eight failures.
    samples = await _streak(count=8)
    samples[2] = _as(samples[2], "empty_stream", None)

    assert _flags(samples) == [("availability", "provider_funding", 8)]


@pytest.mark.asyncio
async def test_a_timeout_still_ends_any_other_configuration_streak() -> None:
    # The skip belongs to out-of-funds streaks only: other configured-route
    # streaks keep their old rule, where a timeout ends the streak.
    refused = await _streak(403, _passthrough(403, "Forbidden"), count=8)
    assert refused[0].error_type == "provider_auth_config"
    assert _flags(refused) == [("configuration", "provider_auth_config", 8)]

    refused[2] = _as(refused[2], "ReadTimeout", None)
    assert refused[2].status == "error"
    assert _flags(refused) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("other", "status"), [("empty_stream", None), ("http_520", 520)])
async def test_funding_answers_alternating_with_other_failures_page_availability(
    other: str, status: int | None,
) -> None:
    # Out of funds and down in another way at once: the newest answer is
    # out-of-funds, but the streak also holds failures that are neither
    # funding nor transient, so the availability guard does not hold it back.
    samples = await _streak(count=8)
    for hours in (1, 3, 5, 7):
        samples[hours] = _as(samples[hours], other, status)

    assert _flags(samples) == [("availability", "provider_funding", 8)]


@pytest.mark.asyncio
async def test_one_funding_answer_over_other_failures_pages_availability() -> None:
    samples = await _streak(count=6)
    samples[1:] = [_as(sample, "empty_stream", None) for sample in samples[1:]]

    assert _flags(samples) == [("availability", "provider_funding", 6)]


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
        "route-configuration: TR's account at zai is out of funds or quota; "
        "recharge it or raise its quota (z-ai/glm-5.3: 6 configured-route probes over "
        "at least 30 minutes got the provider's out-of-funds or quota answer and none "
        "succeeded, provider_funding); excluded from provider uptime, not operations"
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
    # A funding type describes TR's own provider account, not the provider's
    # service. The public page and its JSON show a neutral account-side
    # label; the stored sample keeps the internal type.
    probe = await _probe(_json(503, GATEWAY_FUNDING_503))
    legacy = [
        dataclasses.replace(probe, id="legacy-quota", error_type="insufficient_quota",
                            error_status=429),
        dataclasses.replace(probe, id="legacy-402", error_type=None, error_status=402),
    ]
    assert probe.error_type == "provider_funding"

    snapshot = aggregate_leaderboard([probe, *legacy])
    snapshot["generated_at"] = "2026-01-01T00:00:00Z"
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
        *ROUTE, samples=8, first_failure_at="2026-01-01T00:00:00Z",
        last_failure_at="2026-01-01T07:00:00Z",
        error_types=("provider_error", "provider_funding"), kind="unavailable",
    )
    monkeypatch.setattr(route_health, "evaluate_unserved_routes", lambda *a, **k: [held])

    body = public._unserved_routes_json_body()

    assert b"funding" not in body.lower()
    [route] = json.loads(body)["routes"]
    assert route["error_types"] == ["provider_error", "trustedrouter_account_config"]
