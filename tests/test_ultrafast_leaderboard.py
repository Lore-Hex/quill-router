import asyncio
import json

import httpx
import pytest
from bs4 import BeautifulSoup

from trusted_router.synthetic import long_output as bench


def test_paid_set_and_budget():
    assert len(bench.ROUTES) == len(set(bench.ROUTES)) == 20
    assert len({p for p, _ in bench.ROUTES}) == 10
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


def test_published_results_are_complete_pairs_and_only_normal_stops_rank():
    rows = bench.published_results()
    assert {(row["provider"], row["model"]) for row in rows} == set(bench.ROUTES)
    assert all([s["run"] for s in row["pair"]] == [1, 2] for row in rows)
    assert sum(r["count"] for r in rows) == 8
    assert [round(r["median"]) for r in rows if r["median"]] == [613, 188]
    for row in rows:
        for sample in row["pair"]:
            assert set(sample) <= {
                "provider", "model", "started", "input", "output", "first_ms",
                "elapsed_ms", "outcome", "run", "speed",
            }
            assert ("speed" in sample) == (sample["outcome"] == "complete")
            if "speed" in sample:
                assert sample["first_ms"] and bench.MIN_OUTPUT <= sample["output"] <= bench.CAP
                assert sample["speed"] == pytest.approx(1000 * sample["output"] / sample["elapsed_ms"])


def test_benchmark_is_indexable_without_javascript(client):
    path = "/leaderboard/ultrafast"
    url = f"https://trustedrouter.com{path}"
    page = client.get(path)
    assert page.status_code == 200
    soup = BeautifulSoup(page.text, "html.parser")
    assert soup.select_one('link[rel="canonical"]')["href"] == url
    assert len(soup.select("details.ultra-row")) == 20
    assert len(soup.select(".ultra-run")) == 40
    assert "613" in soup.select_one(".ultra-row").get_text()
    assert "noindex" not in page.text
    graph = json.loads(soup.select_one('script[type="application/ld+json"]').string)["@graph"]
    assert any(n["@type"] == "Dataset" and n["url"] == url for n in graph)
    assert f"<loc>{url}</loc>" in client.get("/sitemap-core.xml").text
    assert url in client.get("/docs/llms.txt").text
    for source in ("/leaderboard", "/ultra-low-latency-llm-api"):
        assert f'href="{path}"' in client.get(source).text
