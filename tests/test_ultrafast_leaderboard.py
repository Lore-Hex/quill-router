import asyncio
import json
from statistics import median
from types import SimpleNamespace

import httpx
import pytest
from bs4 import BeautifulSoup

from trusted_router.synthetic import long_output as bench


class Encoder:
    name = "o200k_base"

    def encode_ordinary(self, text):
        assert text == "second chunk"
        return [1] * 3200


def test_paid_set_and_budget():
    assert len(bench.ROUTES) == len(set(bench.ROUTES)) == 19
    assert len({p for p, _ in bench.ROUTES}) == 9
    assert not any(p == "venice" for p, _ in bench.ROUTES)
    assert bench.CAP == 15_000
    assert bench.writing_task(1).count("\n") == 100
    assert bench.writing_task(1) != bench.writing_task(2)
    assert bench.projected_cost("maple", "unknown") is None


@pytest.mark.parametrize("case,expected", [
    ("ok", None), ("wrong", "wrong_route"), ("short", "short_output"),
    ("limit", "truncated"), ("no_text", "missing_usage_or_content"),
    ("gateway", "truncated"), ("lost", "incomplete"), ("bad_usage", "invalid_usage"),
    ("no_done", "incomplete"), ("no_receipt", "missing_receipt"), ("503", "http_error"),
])
def test_long_output_stream_is_bounded_and_pinned(monkeypatch, case, expected):
    provider, model = bench.ROUTES[0]
    monkeypatch.setattr(bench, "projected_cost", lambda *_: 5000)
    times = iter([0.0, 0.1, 0.5, 2.1, 2.5])
    monkeypatch.setattr(bench, "time", SimpleNamespace(perf_counter=lambda: next(times)))
    requests = []

    def respond(req):
        requests.append(req)
        payload = json.loads(req.content)
        assert payload["provider"] == {"only": [provider], "usage": "credits", "allow_fallbacks": False}
        assert payload["model"] == model and payload["max_tokens"] == 15000
        if case == "503":
            return httpx.Response(503)
        metadata = {
            "selected_model": model, "selected_endpoint": f"{model}@{provider}/prepaid",
            "selected_provider": provider, "fallback_attempt_count": 0,
            "upstream_attempt_count": 2 if case == "wrong" else 1,
        }
        chunks = [] if case == "no_text" else ["sample", "second ", "chunk"]
        events = [
            {"choices": [{"delta": {"reasoning_content": "internal"}}]},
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
    if case in {"ok", "limit", "short", "gateway"}:
        assert (result.stream_tokens, result.stream_ms) == (3200, 2000)
    else:
        assert result.stream_tokens is result.stream_ms is None


def test_excluded_route_cannot_send_a_request(monkeypatch):
    monkeypatch.setattr(bench, "projected_cost", lambda *_: 5000)

    async def run():
        transport = httpx.MockTransport(lambda _: pytest.fail("excluded route sent a request"))
        async with httpx.AsyncClient(transport=transport) as client:
            return await bench.measure(
                client, provider="venice", model="deepseek/deepseek-v4-1-flash-1017-ultrafast",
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


def test_published_results_separate_sustained_streams_from_finished_runs():
    rows = bench.published_results()
    assert {(row["provider"], row["model"]) for row in rows} == set(bench.ROUTES)
    assert all([s["run"] for s in row["samples"]] == [1, 2, 3, 4, 5] for row in rows)
    medians = [row["stream_median"] or 0 for row in rows]
    assert medians == sorted(medians, reverse=True)
    assert sum(bool(m) for m in medians) == 12
    assert sum(row["stream_count"] for row in rows) == 31
    assert sum(row["count"] for row in rows) == 19
    assert sum(row["median"] is not None for row in rows) == 5
    for row in rows:
        speeds = []
        streams = []
        for sample in row["samples"]:
            assert set(sample) <= {
                "provider", "model", "started", "input", "output", "first_ms",
                "elapsed_ms", "outcome", "run", "speed", "stream_ms", "stream_tokens", "stream_speed",
            }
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


def test_benchmark_is_indexable_without_javascript(client):
    path = "/leaderboard/ultrafast"
    url = f"https://trustedrouter.com{path}"
    page = client.get(path)
    assert page.status_code == 200
    soup = BeautifulSoup(page.text, "html.parser")
    assert soup.select_one('link[rel="canonical"]')["href"] == url
    assert len(soup.select("details.ultra-row")) == 19
    assert len(soup.select(".ultra-run")) == 95
    assert "venice" not in str(soup.select_one(".ultra-results")).lower()
    assert "31 streams" in soup.select_one(".ultra-results").get_text()
    assert "1,520" in soup.select_one(".ultra-row summary strong").get_text()
    assert "Brief stream" in soup.select_one(".ultra-results").get_text()
    assert "Limit, no text" in soup.select_one(".ultra-results").get_text()
    assert "95 streaming requests" in soup.select_one('meta[name="description"]')["content"]
    assert "noindex" not in page.text
    graph = json.loads(soup.select_one('script[type="application/ld+json"]').string)["@graph"]
    dataset = next(n for n in graph if n["@type"] == "Dataset" and n["url"] == url)
    assert "95 streaming requests" in dataset["description"]
    assert f"<loc>{url}</loc>" in client.get("/sitemap-core.xml").text
    assert url in client.get("/docs/llms.txt").text
    for source in ("/leaderboard", "/ultra-low-latency-llm-api"):
        assert f'href="{path}"' in client.get(source).text
