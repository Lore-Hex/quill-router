import datetime as dt
import json

import httpx
import pytest
from bs4 import BeautifulSoup

from scripts import long_output_round as runner
from trusted_router.dashboard import public_ultrafast_html
from trusted_router.synthetic import fast_routes as fast
from trusted_router.synthetic import long_output as bench
from trusted_router.synthetic import long_rounds as rounds

NOW = dt.datetime(2026, 12, 24, 18, tzinfo=dt.UTC)


def claim(run=12):
    return rounds.Sample(provider="fireworks", model="z-ai/glm-5.3-flash-ultrafast", run=run,
                         reserved=30000, started="2026-12-24T18:00:00Z", reasoning_effort="low")


def test_single_slot_quote_boundary_and_rolling_limit(monkeypatch):
    assert rounds.MAX_ROUND == 2_000_000
    assert rounds.MAX_BUDGET == 50_000_000
    assert all((bench.projected_cost(*route) or 0) <= rounds.MAX_ROUND for route in bench.ROUTES)
    monkeypatch.setattr(bench, "projected_cost", lambda *_: 2_000_001)
    assert not rounds.plan([], NOW, 12)
    monkeypatch.setattr(bench, "projected_cost", lambda *_: 2_000_000)
    [pending] = rounds.plan([], NOW, 12)
    assert pending.reserved == 2_000_000


def test_single_slot_spend_expiry_and_failures(monkeypatch):
    monkeypatch.setattr(bench, "projected_cost", lambda *_: 30000)
    monkeypatch.setattr(bench, "ROUTES", (claim().route,))
    assert rounds.plan([], NOW, 12) == [claim()]
    assert not rounds.plan([claim()], NOW, 12)
    assert not rounds.plan([claim(n) for n in range(12, 15)], NOW, 15)
    assert not rounds.plan([measured(n) for n in range(12, 42)], NOW, 42)
    monkeypatch.setattr(rounds, "MAX_BUDGET", 30000)
    assert not rounds.plan([claim()], NOW, 13)
    assert len(rounds.plan([claim()], NOW + rounds.SPEND_WINDOW, 13)) == 1
    assert rounds.SPEND_WINDOW == dt.timedelta(days=30)


def test_maintenance_regime_reaches_target_and_prevents_same_slot_replay(monkeypatch):
    monkeypatch.setattr(bench, "projected_cost", lambda *_: 30000)
    history = []
    for n in range(720):
        now = NOW + dt.timedelta(hours=n*2)
        slot = int(now.timestamp()) // 7200
        [pending] = rounds.plan(history, now, slot)
        assert pending.route == bench.ROUTES[n % len(bench.ROUTES)]
        assert not rounds.plan([pending], now, slot)
        history.append(measured(slot).model_copy(update={
            "provider": pending.provider, "model": pending.model, "reasoning_effort": pending.reasoning_effort,
            "started": pending.started,
        }))
    assert rounds.WINDOW == dt.timedelta(days=60)
    for route in bench.ROUTES:
        assert sum(s.qualifies() for s in history if s.route == route) >= rounds.TARGET


@pytest.mark.asyncio
async def test_probe_refuses_multi_route_job():
    with pytest.raises(ValueError, match="one reservation"):
        await rounds.collect([claim(), claim(13)], "test", object())


def test_strict_public_format_and_expiry():
    s = claim().model_dump()
    for change in ({"content": "private"}, {"model": "other"}, {"run": True}, {"output": 15001},
                   {"started": "2027-01-01T00:00:00Z"}, {"generated_ms": 10000}, {"reasoning_effort": "none"}):
        with pytest.raises(ValueError):
            rounds.decode(json.dumps([{**s, **change}]).encode(), NOW)
    with pytest.raises(ValueError, match="duplicate"):
        rounds.decode(json.dumps([s, s]).encode(), NOW)
    assert not rounds.decode(json.dumps([s]).encode(), NOW + rounds.WINDOW)


@pytest.mark.asyncio
async def test_reasoning_only_uses_one_stream_and_requires_receipt(monkeypatch):
    c = claim()
    monkeypatch.setattr(bench, "projected_cost", lambda *_: 30000)
    events = [
        {"choices": [{"delta": {"reasoning": "first"}}]},
        {"choices": [{"delta": {"reasoning": "second", "reasoning_content": "second", "thinking": "second"}}]},
        {"choices": [{"delta": {}, "finish_reason": "length"}]},
        {"usage": {"prompt_tokens": 4096, "completion_tokens": 15000, "cost_microdollars": 10000}},
        {"usage": {"provider_usage": {"selected_model": c.model, "selected_provider": c.provider,
           "selected_endpoint": f"{c.model}@{c.provider}/prepaid", "upstream_attempt_count": 1,
           "fallback_attempt_count": 0}}},
    ]

    class Encoder:
        name = "o200k_base"

        def encode_ordinary(self, text):
            assert text == "second"
            return [1] * 2600

    for receipt in (True, False):
        ticks = iter([0.0, 0.1, 1.6, 2.0])
        monkeypatch.setattr(bench, "time", type("Timer", (), {"perf_counter": ticks.__next__}))
        body = "".join("data: " + json.dumps(e) + "\n\n" for e in (events if receipt else events[:-1]))
        transport = httpx.MockTransport(lambda _, body=body: httpx.Response(200, text=body + "data: [DONE]\n\n"))
        async with httpx.AsyncClient(transport=transport) as client:
            s = await bench.measure(client, provider=c.provider, model=c.model, key="fixture",
                                    edition=12, region="us", encoder=Encoder(), effort="low")
        row = rounds.result(c, s, NOW)
        assert row.qualifies() == receipt
        assert row.outcome == ("no_text" if receipt else "error")
        assert bench.sustained_speed(row.model_dump()) is None
        assert "second" not in row.model_dump_json()
        if receipt:
            assert row.generated_tokens == 2600 and row.generated_ms == 1500 and row.reasoning_chunks == 2
        else:
            assert row.failure == "receipt"


def measured(run):
    return rounds.Sample.model_validate({
        **claim(run).model_dump(), "outcome": "capped", "input": 4300, "output": 15000,
        "elapsed_ms": 12000, "first_generated_ms": 200, "generated_tokens": 9000, "generated_ms": 10000,
        "first_ms": 2200, "stream_tokens": 3200, "stream_ms": 8000, "reasoning_chunks": 400,
    })


def test_publish_only_matching_reserved_data():
    batch = runner.unpack(runner.pack([claim()]), NOW)
    assert runner.replace_claims(batch, [measured(12)], 12) == [measured(12)]
    for invalid in ([], [claim()], [measured(13)], [measured(12), measured(12)]):
        with pytest.raises(ValueError):
            runner.replace_claims(batch, invalid, 12)
    with pytest.raises(ValueError):
        runner.replace_claims([measured(12)], [measured(12)], 12)


def test_two_metrics_never_mix_or_leak_unpublished_runs(monkeypatch, test_settings):
    monkeypatch.setattr("trusted_router.dashboard.performance_snapshot", lambda **kw: ({"models": []}, "7d"))
    records = [r.model_dump() for r in [measured(12), measured(13), claim(14)]]
    monkeypatch.setattr(rounds, "public_samples", lambda: records)
    settings = test_settings.model_copy(update={"environment": "production"})
    for metric, speed, title in (("generation", "900", "Generation speed"), ("answer", "400", "Visible answer speed")):
        page = BeautifulSoup(public_ultrafast_html(settings, metric=metric), "html.parser")
        assert page.select_one("#ultra-heading").text == title
        assert [a.get_text(strip=True) for a in page.select(".ultra-metrics a")] == [
            "Generation", "Visible answer",
        ]
        assert page.select_one("#method") and not page.select_one("#short-output")
        assert len(page.select(".ultra-run")) == 2
        assert page.select_one(".ultra-row strong").get_text().endswith(speed)
        assert "Low reasoning" in page.select_one(".ultra-row summary").get_text()
        assert "Run 14" not in page.get_text()
    for empty in ([], [claim(15).model_dump()]):
        monkeypatch.setattr(rounds, "public_samples", lambda empty=empty: empty)
        page = BeautifulSoup(public_ultrafast_html(settings), "html.parser")
        assert not page.select(".ultra-results h2, .ultra-head, .ultra-metrics, .ultra-run, .ultra-row, .ultra-results time")
        assert "0 routes" not in page.text and "Run 15" not in page.text
        assert page.select_one('.ultra-results a[href="/leaderboard?view=models&sort=throughput"]')
    monkeypatch.setattr(rounds, "public_samples", lambda: [measured(15).model_dump()])
    single = BeautifulSoup(public_ultrafast_html(settings), "html.parser")
    assert single.select_one(".ultra-unranked .ultra-run")
    assert not single.select(".ultra-results h2, .ultra-head, .ultra-metrics, .ultra-results > .ultra-row")


def test_publication_reader_keeps_last_good_when_data_invalid(monkeypatch):
    timestamp = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    s = measured(12).model_copy(update={"started": timestamp})
    monkeypatch.setattr(rounds, "_last_good", (s,))
    monkeypatch.setattr(rounds, "_next_fetch", 0.0)
    from contextlib import contextmanager

    @contextmanager
    def bad_snapshot(method, url, **kwargs):
        assert url == rounds.PUBLIC_URL and kwargs["follow_redirects"] is False
        yield httpx.Response(200, json=[{"prompt": "not allowed"}], request=httpx.Request(method, url))

    monkeypatch.setattr(rounds.httpx, "stream", bad_snapshot)
    assert rounds.public_samples() == [s.model_dump(exclude_none=True)]


def test_discovery_requires_current_pool_and_deduplicates_aliases():
    primary = bench.ROUTES[0]
    alias = primary[0], "vendor/alias-fast"
    entrant = ("example", "vendor/new-ultrafast")
    regular = ("example", "vendor/quick")
    removed = ("example", "vendor/removed-fast")
    pool = {primary: "one", alias: "one", entrant: "two", regular: "three"}
    assert fast.nominees(pool, [removed, alias, regular]) == [primary, regular, entrant]
    assert fast.nominees(pool, []) == [primary, entrant]
    assert rounds.roster([], pool, [removed, alias], 13) == [primary]
    assert rounds.roster([], pool, [removed, alias], 18) == [primary, entrant]
    assert not fast.eligible([("venice", "deepseek/deepseek-v4-1-flash-1017-ultrafast"),
                              ("tinfoil", "moonshotai/kimi-k3.1-pro")])


def test_rolling_challenger_uses_only_qualifying_speeds(monkeypatch):
    base = {r: r[1] for r in bench.ROUTES}
    arrivals = [("example", f"vendor/{i}-fast") for i in range(8)]
    pool = base | {r: r[1] for r in arrivals}
    monkeypatch.setattr(bench, "projected_cost", lambda *_: 30000)
    history = []
    for i, route in enumerate(arrivals):
        for n in range(3):
            slot = 12 + 6 * (i * 3 + n)
            active = rounds.roster(history, pool, [], slot)
            assert len(active) <= 30 and set(bench.ROUTES) <= set(active)
            [c] = rounds.plan(history, NOW, slot, routes=active)
            assert c.route == route
            history.append(measured(slot).model_copy(update={
                "provider": c.provider, "model": c.model, "reasoning_effort": None,
                "generated_tokens": 3000 + i * 500, "generated_ms": 10000 if i else 100,
            }))
    active = rounds.roster(history, pool, [], 157)
    assert len(active) == 29 and active[-3:] == arrivals[-3:][::-1]
    assert arrivals[0] not in active
    del pool[arrivals[-1]]
    assert arrivals[-1] not in rounds.roster(history, pool, [], 158)
    assert runner.unpack(runner.pack(history), NOW) == history


def test_leaders_use_best_sampled_exact_deployment():
    def row(name, rate, n):
        return {"model": "a/x", "provider": name, "p50_tokens_per_second": rate, "throughput_sample_count": n}
    assert fast.observed_leaders([
        row("slow", 1000, 3), row("slow", 90, 10), row("winner", 315, 7),
        row("burst", 1200, 2), row("unmeasured", None, 0), row("boundary", 150, 3),
    ]) == [("winner", "a/x"), ("boundary", "a/x")]


def test_new_route_waits_for_three_trials_before_ranking(monkeypatch, test_settings):
    route = "example", "vendor/new-fast"
    samples = [measured(i).model_copy(update={
        "provider": route[0], "model": route[1], "reasoning_effort": None,
    }).model_dump() for i in range(12, 15)]
    monkeypatch.setattr(fast, "text_pool", lambda: {route: "native"})
    monkeypatch.setattr(rounds, "public_samples", lambda: samples[:2])
    settings = test_settings.model_copy(update={"environment": "production"})
    assert "Trial in progress" in public_ultrafast_html(settings)
    monkeypatch.setattr(rounds, "public_samples", lambda: samples)
    assert "1 route ranked" in public_ultrafast_html(settings)
    monkeypatch.setattr(fast, "text_pool", dict)
    assert "Outside rotation" in public_ultrafast_html(settings)


def test_public_nominees_only_return_current_routes(client, monkeypatch):
    from trusted_router.routes import public
    provider, model = bench.ROUTES[0]
    monkeypatch.setattr(public, "current_public_analytics_snapshot", lambda *a, **k: {"models": [
        {"provider": p, "model": model, "throughput_sample_count": 8, "p50_tokens_per_second": 355}
        for p in (provider, "missing")
    ]})
    response = client.get("/leaderboard/ultrafast/nominees.json")
    assert response.status_code == 200 and response.json() == {"routes": [[provider, model]]}


@pytest.mark.asyncio
async def test_unlisted_nominee_cannot_invoke(monkeypatch):
    c = rounds.Sample(provider="example", model="example/unlisted-fast", reserved=30000,
                      run=22, started="2026-12-24T18:00:00Z")
    monkeypatch.setattr(bench, "projected_cost", lambda *_: 30000)
    with pytest.raises(ValueError, match="changed quote"):
        await rounds.collect([c], "test", object())
