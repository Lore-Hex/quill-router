from __future__ import annotations

import asyncio
from collections import Counter
from types import SimpleNamespace
from typing import Any

import pytest

from tests.real_time_free import FakeClock
from trusted_router.storage_models import ProviderBenchmarkSample
from trusted_router.synthetic import throughput_sweep as sweep


@pytest.fixture
def inventory(monkeypatch: pytest.MonkeyPatch) -> list[sweep.Route]:
    rows = [(str(i % 20), f"model/{i}") for i in range(1200)]
    monkeypatch.setattr(sweep, "throughput_candidates", lambda **_: rows)
    monkeypatch.setattr(sweep, "credits_endpoint_prices", lambda *_: (1_000_000, 2_000_000))
    return rows


def test_preview_pins_cost_and_exact_rotation(
    inventory: list[sweep.Route], monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows, total, fingerprint = sweep.plan()
    assert len(rows) == len(set(rows)) == 800
    assert set(inventory[:640]) <= set(rows) <= set(inventory)
    assert total == (160 + 2 * 2000) * 1600
    inventory[0] = ("other", "model/0")
    assert sweep.plan()[2] != fingerprint
    inventory[0] = rows[0]
    monkeypatch.setattr(sweep, "credits_endpoint_prices", lambda *_: (1_000_000, 2_500_000))
    assert sweep.plan()[2] != fingerprint
    monkeypatch.setattr(sweep, "credits_endpoint_prices", lambda *_: (1_000_000, 10_000_000))
    with pytest.raises(ValueError, match="budget"):
        sweep.plan()
    monkeypatch.setattr(sweep, "credits_endpoint_prices", lambda *_: None)
    with pytest.raises(ValueError, match="unpriced"):
        sweep.plan()
    inventory[0] = inventory[1]
    with pytest.raises(ValueError, match="distinct"):
        sweep.plan()


def test_subset_preview_binds_exact_scheduled_routes_and_cost(inventory: list[sweep.Route]) -> None:
    rows, cost, fingerprint = sweep.plan(["1:model/1", "0:model/0"])
    assert set(rows) == set(inventory[:2])
    assert cost == (160 + 2 * 2000) * 4
    assert sweep.plan(["0:model/0", "1:model/1"])[2] == fingerprint
    assert sweep.plan(["0:model/0", "2:model/2"])[2] != fingerprint
    for invalid in ([], [""], ["0:model/0", "0:model/0"], ["0:model/0", "other:model/0"]):
        with pytest.raises(ValueError, match="distinct provider:model"):
            sweep.plan(invalid)


@pytest.mark.asyncio
async def test_preview_and_invalid_launch_never_probe(
    inventory: list[sweep.Route], monkeypatch: pytest.MonkeyPatch,
) -> None:
    def forbidden() -> None:
        pytest.fail("invalid sweep must stop before loading credentials")

    monkeypatch.setattr(sweep, "get_settings", forbidden)
    await sweep.run(None)
    with pytest.raises(ValueError, match="changed"):
        await sweep.run(sweep.plan(["0:model/0"])[2], ["1:model/1"])
    with pytest.raises(ValueError, match="changed"):
        await sweep.run("wrong")
    monkeypatch.setenv("CLOUD_RUN_TASK_ATTEMPT", "1")
    with pytest.raises(RuntimeError, match="first-attempt"):
        await sweep.run(sweep.plan()[2])


@pytest.mark.asyncio
async def test_two_pass_worker(
    inventory: list[sweep.Route], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    rows = sweep.plan()[0]
    completed: Counter[sweep.Route] = Counter()
    active: set[str] = set()
    peak = 0
    sleep = asyncio.sleep

    async def yield_once(_: float) -> None:
        await sleep(0)

    monkeypatch.setattr(sweep.asyncio, "sleep", yield_once)

    async def probe(provider: str, model: str) -> ProviderBenchmarkSample:
        nonlocal peak
        assert provider not in active
        if completed[provider, model]:
            assert len(completed) == 800
        active.add(provider)
        peak = max(peak, len(active))
        await sleep(0)
        active.remove(provider)
        return ProviderBenchmarkSample(
            id="bench-test", provider=provider, model=model, provider_name=provider,
            status="error" if model == "model/0" else "success", usage_type="Credits",
            streamed=True, output_tokens=1000, source="synthetic_throughput",
        )

    async def record(samples: list[ProviderBenchmarkSample]) -> None:
        assert len(samples) == 8
        for sample in samples:
            completed[sample.provider, sample.model] += 1

    await sweep.measure(rows, probe, record)
    assert completed == Counter({row: 2 for row in rows})
    assert peak == 8
    assert "routes_measured=799 paired=799" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_unconfirmed_partial_batch_stops_before_the_next_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = FakeClock(1000.375)
    real_sleep = asyncio.sleep

    async def fake_sleep(seconds: float) -> None:
        clock.sleep(seconds)
        await real_sleep(0)

    monkeypatch.setattr(sweep, "time", clock)
    monkeypatch.setattr(
        sweep, "asyncio", SimpleNamespace(**{**vars(asyncio), "sleep": fake_sleep})
    )
    calls = 0

    async def probe(provider: str, model: str) -> ProviderBenchmarkSample:
        nonlocal calls
        calls += 1
        return ProviderBenchmarkSample(
            id="bench-test", provider=provider, model=model, provider_name=provider,
            status="success", usage_type="Credits", streamed=True, source="synthetic_throughput",
        )

    async def reject(_: Any) -> None:
        raise RuntimeError("ingestion failed")

    with pytest.raises(RuntimeError, match="ingestion failed"):
        await sweep.measure([("provider", "first")], probe, reject)
    assert calls == 1
    assert clock.sleeps == [1.0, 0.0]


@pytest.mark.asyncio
async def test_busy_ingest_retries_only_the_upload(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in {
        "CLOUD_RUN_JOB": "trusted-router-throughput-us-central1",
        "CLOUD_RUN_TASK_COUNT": "1",
        "CLOUD_RUN_TASK_INDEX": "0",
        "CLOUD_RUN_TASK_ATTEMPT": "0",
        "TR_SYNTHETIC_MONITOR_REGION": "us-central1",
        "TR_SYNTHETIC_THROUGHPUT_ONLY": "true",
        "TR_SYNTHETIC_THROUGHPUT_ENABLED": "true",
        "TR_SYNTHETIC_THROUGHPUT_MAX_TOKENS": "2000",
        "TR_SYNTHETIC_BENCHMARK_INGEST_URL": "https://example.invalid",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(sweep, "plan", lambda only: ([("provider", "model")], 100, "plan"))
    monkeypatch.setattr(sweep, "get_settings", lambda: SimpleNamespace(synthetic_monitor_api_key="fixture"))
    monkeypatch.setattr(sweep, "synthetic_observer_token", lambda _: "fixture")
    probes = 0
    uploads: list[str] = []
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    async def probe(provider: str, model: str, **kwargs: Any) -> ProviderBenchmarkSample:
        nonlocal probes
        probes += 1
        assert kwargs["max_tokens"] == 2000
        assert "minimum_output_tokens" not in kwargs
        return ProviderBenchmarkSample(
            id=f"result-{probes}", provider=provider, model=model, provider_name=provider,
            status="success", usage_type="Credits", streamed=True, source="synthetic_throughput",
            output_tokens=2005,
        )

    async def post(*args: Any) -> SimpleNamespace:
        uploads.append(args[-1][0].id)
        return SimpleNamespace(
            status_code=429 if len(uploads) == 1 else 200,
            json=lambda: {"data": {"recorded": 1}},
        )

    monkeypatch.setattr(sweep.asyncio, "sleep", sleep)
    monkeypatch.setattr(sweep, "post_benchmarks", post)
    monkeypatch.setattr(sweep, "probe_throughput_route", probe)
    await sweep.run("plan")
    assert probes == 2
    assert uploads == ["result-1", "result-1", "result-2"]
    assert 65 in waits
