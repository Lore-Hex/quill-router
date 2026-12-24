import datetime as dt
import json

import httpx
import pytest
from bs4 import BeautifulSoup

from scripts import long_output_round as runner
from trusted_router.dashboard import public_ultrafast_html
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
    records = [r.model_dump() for r in [measured(12), measured(13), claim(14)]]
    monkeypatch.setattr(rounds, "public_samples", lambda: records)
    settings = test_settings.model_copy(update={"environment": "production"})
    for metric, speed, title in (("generation", "900", "Generation speed"), ("answer", "400", "Visible answer speed")):
        page = BeautifulSoup(public_ultrafast_html(settings, metric=metric), "html.parser")
        assert page.select_one("#ultra-heading").text == title
        assert len(page.select(".ultra-run")) == 2
        assert page.select_one(".ultra-row strong").get_text().endswith(speed)
        assert "Low reasoning" in page.select_one(".ultra-row summary").get_text()
        assert "Run 14" not in page.get_text()
    assert "Archived answer speed" in public_ultrafast_html(settings, metric="archive")
    monkeypatch.setattr(rounds, "public_samples", list)
    assert "Current results unavailable" in public_ultrafast_html(settings)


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
