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


def test_reserve_once_and_stop_after_target_or_budget(monkeypatch):
    monkeypatch.setattr(bench, "projected_cost", lambda *_: 30000)
    pending = rounds.plan([], NOW, 12)
    assert len(pending) == len(bench.ROUTES)
    assert not rounds.plan(pending, NOW, 12)
    assert claim() in pending
    assert claim(13) in rounds.plan(pending, NOW, 13)
    assert claim(15) not in rounds.plan([claim(n) for n in range(12, 15)], NOW, 15)
    history = [rounds.Sample.model_validate({
        **claim(n).model_dump(), "outcome": "capped", "input": 4300, "output": 15000, "elapsed_ms": 12000,
        "first_generated_ms": 200, "generated_tokens": 6100, "generated_ms": 11600,
    }) for n in range(12, 32)]
    assert claim(32) in rounds.plan(history[:-1], NOW, 32)
    assert claim(32) not in rounds.plan(history, NOW, 32)
    monkeypatch.setattr(rounds, "MAX_BUDGET", 30000)
    assert not rounds.plan([claim()], NOW, 13)
    assert len(rounds.plan([], NOW, 13)) == 1
    p, m = bench.ROUTES[0]
    first = measured(12).model_copy(update={"provider": p, "model": m, "reasoning_effort": None})
    monkeypatch.setattr(rounds, "MAX_BUDGET", 60000)
    [next_up] = rounds.plan([first], NOW, 13)
    assert next_up.route == bench.ROUTES[1]


def test_maintenance_rotates_and_prevents_any_same_slot_replay(monkeypatch):
    monkeypatch.setattr(bench, "projected_cost", lambda *_: 30000)
    history = [measured(n).model_copy(update={
        "provider": p, "model": m, "reasoning_effort": bench.EFFORTS.get((p, m)),
    }) for p, m in bench.ROUTES for n in range(12, 32)]
    selected = []
    for n in range(32, 32 + len(bench.ROUTES)):
        [pending] = rounds.plan(history, NOW, n, rotate=True)
        selected.append(pending.route)
        assert not rounds.plan([pending], NOW, n, rotate=True)
        history.append(pending)
    assert set(selected) == set(bench.ROUTES)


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
