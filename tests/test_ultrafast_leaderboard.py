import asyncio
import json
from statistics import median
from types import SimpleNamespace

import httpx
import pytest
from bs4 import BeautifulSoup

from trusted_router import dashboard
from trusted_router.provider_lifecycle import provider_model_retired
from trusted_router.synthetic import long_output as bench
from trusted_router.synthetic import long_rounds as rounds


class Encoder:
    name = "o200k_base"

    def encode_ordinary(self, text):
        assert text in {"second chunk", "samplesecond chunk", "analysis"}
        return [1] * 3200


def test_paid_set_and_budget():
    assert len(bench.ROUTES) == len(set(bench.ROUTES)) == 26
    assert len({p for p, _ in bench.ROUTES}) == 11
    assert not any(p == "venice" for p, _ in bench.ROUTES)
    assert bench.CAP == 15_000
    assert bench.writing_task(1).count("\n") == 100
    assert bench.writing_task(1) != bench.writing_task(2)
    assert bench.projected_cost("maple", "unknown") is None


@pytest.mark.parametrize("provider,floor,count", [("maple", "confidential", 2), ("tinfoil", "trusted", 2)])
@pytest.mark.asyncio
async def test_private_text_streams_pin_tier_and_exclude_duplicates(provider, floor, count, monkeypatch):
    from trusted_router import catalog

    retired = {m for p, m in bench.ROUTES if p == provider and provider_model_retired(p, m)}
    assert retired <= {"benthecarman/inkling-2-small-uncensored"}
    models = [m for p, m in bench.ROUTES if p == provider and m not in retired]
    endpoints = [catalog.MODEL_ENDPOINTS[f"{m}@{provider}/prepaid"] for m in models]
    assert len(models) == len({e.upstream_id for e in endpoints}) == count - len(retired)
    assert all("max_tokens" in e.supported_parameters for e in endpoints)
    seen = []

    def respond(req):
        payload = json.loads(req.content)
        seen.append(payload["model"])
        assert payload["provider"] == {
            "only": [provider], "usage": "credits", "allow_fallbacks": False,
            "min_privacy": floor, "data_collection": "deny",
        }
        return httpx.Response(503)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        for model in models:
            await bench.measure(client, provider=provider, model=model, key="fixture",
                                edition=12, region="us", encoder=Encoder())
        assert seen == models
        monkeypatch.setattr(catalog, "endpoint_meets_privacy_requirement", lambda *_: False)
        denied = await bench.measure(client, provider=provider, model=models[0], key="fixture",
                                     edition=13, region="us", encoder=Encoder())
        assert denied.error_type == "ineligible" and seen == models


@pytest.mark.parametrize("case,expected", [
    ("ok", None), ("reasoning_off", None), ("low", None), ("wrong", "wrong_route"), ("short", "short_output"),
    ("limit", "truncated"), ("no_text", "missing_usage_or_content"),
    ("gateway", "truncated"), ("lost", "incomplete"), ("bad_usage", "invalid_usage"),
    ("no_done", "incomplete"), ("no_receipt", "missing_receipt"), ("503", "http_error"),
])
def test_long_output_stream_is_bounded_and_pinned(monkeypatch, case, expected):
    provider, model = bench.ROUTES[0]
    if case == "reasoning_off":
        provider, model = "fireworks", "moonshotai/kimi-k3.1-pro-ultrafast"
    if case == "low":
        provider, model = "fireworks", "z-ai/glm-5.3-flash-ultrafast"
    monkeypatch.setattr(bench, "projected_cost", lambda *_: 5000)
    times = iter([0.0, 0.05, 0.1, 0.5, 2.1, 2.5])
    monkeypatch.setattr(bench, "time", SimpleNamespace(perf_counter=lambda: next(times)))
    requests = []

    def respond(req):
        requests.append(req)
        payload = json.loads(req.content)
        assert payload["provider"] == {"only": [provider], "usage": "credits", "allow_fallbacks": False}
        assert payload["model"] == model and payload["max_tokens"] == 15000
        if case == "reasoning_off":
            assert payload["reasoning_effort"] == "none"
        elif case == "low":
            assert payload["reasoning_effort"] == "low"
        else:
            assert "reasoning_effort" not in payload
        if case == "503":
            return httpx.Response(503)
        metadata = {
            "selected_model": model, "selected_endpoint": f"{model}@{provider}/prepaid",
            "selected_provider": provider, "fallback_attempt_count": 0,
            "upstream_attempt_count": 2 if case == "wrong" else 1,
        }
        chunks = [] if case == "no_text" else ["sample", "second ", "chunk"]
        events = [
            {"choices": [{"delta": {"reasoning_content": "internal", "reasoning": "internal", "thinking": "internal"}}]},
            *({"choices": [{"delta": {"content": chunk}}]} for chunk in chunks),
            {"choices": [{"delta": {}, "finish_reason": "length" if case in {"limit", "gateway"} else "stop"}],
             "tr_finish_reason": {"lost": "heartbeat_lost", "gateway": "cap_reached"}.get(case)},
            {"usage": {"prompt_tokens": 4096, "completion_tokens": 10000,
                       "completion_tokens_details": {
                           "reasoning_tokens": {"short": 5000, "bad_usage": -1}.get(case, 100),
                       }}},
            {"usage": {"cost_microdollars": 506, "provider_usage": {} if case == "no_receipt" else metadata}},
        ]
        body = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
        return httpx.Response(200, text=body + ("" if case == "no_done" else "data: [DONE]\n\n"))

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            return await bench.measure(
                client, provider=provider, model=model, key="fixture", edition=1, region="test", encoder=Encoder(),
                effort={"reasoning_off": "none", "low": "low"}.get(case),
            )

    result = asyncio.run(run())
    assert len(requests) == 1
    assert result.error_type == expected
    assert result.status == ("success" if expected is None else "error")
    assert result.source == "synthetic_long_output"
    assert bool(result.speed_tokens_per_second) == (expected is None)
    assert "sample" not in str(result)
    assert "second chunk" not in str(result) and "internal" not in str(result)
    assert result.gateway_cap == (case == "gateway")
    if case in {"ok", "limit", "short", "gateway", "reasoning_off", "low"}:
        assert (result.stream_tokens, result.stream_ms) == (3200, 2000)
        assert (result.generated_tokens, result.generated_ms, result.reasoning_chunks) == (3200, 2050, 1)
    else:
        assert result.stream_tokens is result.stream_ms is None


@pytest.mark.parametrize("provider,model,disable_reasoning", [
    ("venice", "deepseek/deepseek-v4-1-flash-1017-ultrafast", False),
    ("fireworks", "z-ai/glm-5.3-flash-ultrafast", True),
])
def test_excluded_route_cannot_send_a_request(monkeypatch, provider, model, disable_reasoning):
    monkeypatch.setattr(bench, "projected_cost", lambda *_: 5000)

    async def run():
        transport = httpx.MockTransport(lambda _: pytest.fail("excluded route sent a request"))
        async with httpx.AsyncClient(transport=transport) as client:
            return await bench.measure(
                client, provider=provider, model=model, effort="none" if disable_reasoning else None,
                key="fixture", edition=1, region="test", encoder=Encoder(),
            )

    assert asyncio.run(run()).error_type == "ineligible"


@pytest.mark.parametrize("field,value", [
    ("stream_tokens", 2047), ("stream_ms", 999), ("stream_ms", 1100), ("first_ms", None),
    ("outcome", "no_text"), ("outcome", "timeout"), ("outcome", "error"),
])
def test_sustained_speed_rejects_bursts_and_unverified_samples(field, value):
    sample = dict(outcome="capped", stream_tokens=2048, stream_ms=1000, first_ms=200, elapsed_ms=1200)
    assert bench.sustained_speed(sample) == 2048
    assert bench.sustained_speed({**sample, field: value}) is None


def live_results():
    def record(route, run, outcome="complete", tokens=3000, **extra):
        sample = dict(provider=route[0], model=route[1], outcome=outcome, run=run,
                      started="2026-12-25T10:00:00Z", reserved=30000, reasoning_effort=bench.EFFORTS.get(route))
        if outcome not in {"error", "pending"}:
            sample.update(input=2000, output=8000, elapsed_ms=10000)
            if tokens:
                sample.update(first_ms=400, stream_ms=3000, stream_tokens=tokens)
        return rounds.Sample.model_validate({**sample, **extra}).model_dump(exclude_none=True)

    kimi, glm = bench.REASONING_OFF_ROUTE, bench.REASONING_LOW_ROUTE
    return [
        record(kimi, 10, tokens=4500), record(kimi, 11, tokens=6000), record(kimi, 12, "pending"),
        record(glm, 13, "error", http_status=400), record(glm, 14, "capped", tokens=600),
        record(bench.ROUTES[1], 15, "short"), record(bench.ROUTES[1], 16, "no_text", tokens=0),
        record(bench.ROUTES[2], 17), record(bench.ROUTES[2], 18, tokens=3600),
    ]


def test_published_results_separate_sustained_streams_from_finished_runs():
    assert bench.published_results([]) == []
    rows = bench.published_results(live_results())
    assert [row["stream_median"] for row in rows] == [1750, 1100, None, None]
    assert [row["stream_count"] for row in rows] == [2, 2, 1, 0]
    assert rows[0]["reasoning_off"] and not rows[1]["reasoning_off"]
    assert sum(row["count"] for row in rows) == 4
    assert sum(row["median"] is not None for row in rows) == 2
    for row in rows:
        speeds = []
        streams = []
        for sample in row["samples"]:
            assert set(sample) <= {
                "provider", "model", "started", "input", "output", "first_ms",
                "elapsed_ms", "outcome", "run", "speed", "stream_ms", "stream_tokens", "stream_speed",
                "reasoning_effort", "http_status", "reserved", "reasoning_chunks",
            }
            assert sample["run"] != 12
            assert sample.get("reasoning_effort") == bench.EFFORTS.get((row["provider"], row["model"]))
            assert sample["outcome"] in {"complete", "no_text", "capped", "timeout", "short", "error"}
            if "stream_tokens" in sample:
                assert sample["run"] >= 3 and sample["stream_tokens"] > 0
                assert 0 < sample["stream_ms"] <= sample["elapsed_ms"]
                if sample["stream_tokens"] >= 2048 and sample["stream_ms"] >= 1000:
                    streams.append(1000 * sample["stream_tokens"] / sample["stream_ms"])
                    assert sample["stream_speed"] == pytest.approx(streams[-1])
                else:
                    assert "stream_speed" not in sample
            assert ("speed" in sample) == (sample["outcome"] == "complete")
            if "speed" in sample:
                assert sample["first_ms"] and bench.MIN_OUTPUT <= sample["output"] <= bench.CAP
                assert sample["speed"] == pytest.approx(1000 * sample["output"] / sample["elapsed_ms"])
                speeds.append(sample["speed"])
        assert row["count"] == len(speeds)
        assert row["median"] == (median(speeds) if len(speeds) >= 2 else None)
        assert row["best"] == max(speeds, default=None)
        assert row["stream_count"] == len(streams)
        assert row["stream_median"] == (median(streams) if len(streams) >= 2 else None)
        assert row["stream_min"] == min(streams, default=None)
        assert row["stream_max"] == max(streams, default=None)


def test_benchmark_is_indexable_without_javascript(client, monkeypatch, test_settings):
    path = "/leaderboard/ultrafast"
    url = f"https://trustedrouter.com{path}"
    page = client.get(path)
    assert page.status_code == 200
    soup = BeautifulSoup(page.text, "html.parser")
    assert soup.select_one('link[rel="canonical"]')["href"] == url
    assert not soup.select(".ultra-row, .ultra-results h2, .ultra-metrics")
    for suffix in ("?metric=archive", "?metric=answer"):
        empty = BeautifulSoup(client.get(path + suffix).text, "html.parser")
        assert not empty.select(".ultra-row, .ultra-run, .ultra-results time, .ultra-results h2, .ultra-head")
        assert "archive" not in empty.select_one(".ultra-results").get_text().lower()
    monkeypatch.setattr(rounds, "public_samples", live_results)
    monkeypatch.setattr(dashboard, "performance_snapshot", lambda **kw: ({"models": []}, "7d"))
    settings = test_settings.model_copy(update={"environment": "production"})
    soup = BeautifulSoup(dashboard.public_ultrafast_html(settings, metric="answer"), "html.parser")
    ranked = soup.select(".ultra-results > .ultra-row")
    unranked = soup.select(".ultra-unranked > .ultra-row")
    assert len(ranked) == 2 and len(unranked) == 2
    for row in ranked + unranked:
        provider_name = row.select_one(".ultra-id small").contents[0].strip()
        assert row.select_one(".ultra-id img")["alt"] == f"{provider_name} logo"
    assert len(soup.select(".ultra-run")) == 8
    assert "Finished" not in soup.select_one(".ultra-results").get_text()
    assert all(int(r.select_one("summary strong").contents[-1].replace(",", "")) > 0 for r in ranked)
    assert all(r.select_one("summary .ultra-reason") and not r.select_one("summary strong") for r in unranked)
    assert any("HTTP 400" in r.get_text() and "z-ai/glm-5.3-flash-ultrafast" in r.get_text() for r in unranked)
    kimi = next(r for r in ranked if "moonshotai/kimi-k3.1-pro-ultrafast" in r.get_text())
    assert "Reasoning off requested" in kimi.summary.get_text() and "1,750" in kimi.summary.get_text()
    assert kimi.select_one('a[href="/providers/fireworks"]')
    assert "venice" not in str(soup.select_one(".ultra-results")).lower()
    assert "5 qualifying streams" in soup.select_one(".ultra-results").get_text()
    assert sum("One sample at" in row.summary.get_text() for row in unranked) == 1
    assert sum(int(r.summary.select("span")[-2].get_text(strip=True).removeprefix("Samples")) for r in ranked) == 4
    assert "1,750" in soup.select_one(".ultra-row summary strong").get_text()
    assert "Brief stream" in soup.select_one(".ultra-results").get_text()
    assert "Token limit before text" in soup.select_one(".ultra-results").get_text()
    assert "8 streaming requests" in soup.select_one('meta[name="description"]')["content"]
    assert "noindex" not in page.text
    graph = json.loads(soup.select_one('script[type="application/ld+json"]').string)["@graph"]
    dataset = next(n for n in graph if n["@type"] == "Dataset" and n["url"] == url)
    assert "8 streaming requests" in dataset["description"]
    assert f"<loc>{url}</loc>" in client.get("/sitemap-core.xml").text
    assert url in client.get("/docs/llms.txt").text
    for source in ("/leaderboard", "/ultra-low-latency-llm-api"):
        assert f'href="{path}"' in client.get(source).text
