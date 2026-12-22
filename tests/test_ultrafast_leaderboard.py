import asyncio
import json
from statistics import median

import httpx
import pytest
from bs4 import BeautifulSoup

from trusted_router.synthetic import long_output as bench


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
    ("no_done", "incomplete"), ("no_receipt", "missing_receipt"), ("503", "http_error"),
])
def test_long_output_stream_is_bounded_and_pinned(monkeypatch, case, expected):
    provider, model = bench.ROUTES[0]
    monkeypatch.setattr(bench, "projected_cost", lambda *_: 5000)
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
        events = [
            {"choices": [{"delta": {"content": "" if case == "no_text" else "sample"},
                          "finish_reason": "length" if case == "limit" else "stop"}]},
            {"usage": {"prompt_tokens": 4096, "completion_tokens": 10000,
                       "completion_tokens_details": {"reasoning_tokens": 5000 if case == "short" else 100}}},
            {"usage": {"cost_microdollars": 506, "provider_usage": {} if case == "no_receipt" else metadata}},
        ]
        body = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
        return httpx.Response(200, text=body + ("" if case == "no_done" else "data: [DONE]\n\n"))

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            return await bench.measure(client, provider=provider, model=model, key="fixture", edition=1, region="test")

    result = asyncio.run(run())
    assert len(requests) == 1
    assert result.error_type == expected
    assert result.status == ("success" if expected is None else "error")
    assert result.source == "synthetic_long_output"
    assert bool(result.speed_tokens_per_second) == (expected is None)
    assert "sample" not in str(result)


def test_excluded_route_cannot_send_a_request(monkeypatch):
    monkeypatch.setattr(bench, "projected_cost", lambda *_: 5000)

    async def run():
        transport = httpx.MockTransport(lambda _: pytest.fail("excluded route sent a request"))
        async with httpx.AsyncClient(transport=transport) as client:
            return await bench.measure(
                client, provider="venice", model="deepseek/deepseek-v4-1-flash-1017-ultrafast",
                key="fixture", edition=1, region="test",
            )

    assert asyncio.run(run()).error_type == "ineligible"


def test_published_results_only_rank_multiple_qualifying_stops():
    rows = bench.published_results()
    assert {(row["provider"], row["model"]) for row in rows} == set(bench.ROUTES)
    assert all([s["run"] for s in row["samples"]] == [1, 2, 3, 4, 5] for row in rows)
    medians = [row["median"] or 0 for row in rows]
    assert medians == sorted(medians, reverse=True)
    assert any(row["count"] > 2 for row in rows)
    assert any(row["count"] < 2 for row in rows)
    for row in rows:
        speeds = []
        for sample in row["samples"]:
            assert set(sample) <= {
                "provider", "model", "started", "input", "output", "first_ms",
                "elapsed_ms", "outcome", "run", "speed", "stream_ms", "stream_tokens",
            }
            assert sample["outcome"] in {"complete", "no_text", "capped", "timeout", "short", "error"}
            if "stream_tokens" in sample:
                assert sample["run"] >= 3 and sample["stream_tokens"] >= bench.MIN_OUTPUT
                assert 0 < sample["stream_ms"] <= sample["elapsed_ms"]
            assert ("speed" in sample) == (sample["outcome"] == "complete")
            if "speed" in sample:
                assert sample["first_ms"] and bench.MIN_OUTPUT <= sample["output"] <= bench.CAP
                assert sample["speed"] == pytest.approx(1000 * sample["output"] / sample["elapsed_ms"])
                speeds.append(sample["speed"])
        assert row["count"] == len(speeds)
        assert row["median"] == (median(speeds) if len(speeds) >= 2 else None)
        assert row["best"] == max(speeds, default=None)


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
    assert "Visible:" in soup.select_one(".ultra-results").get_text()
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
