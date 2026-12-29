from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest

from clickhouse import build_public_snapshots as worker
from scripts.update_provider_throughput_rank import parse_snapshot
from trusted_router import measured
from trusted_router.config import Settings
from trusted_router.dashboard import public_leaderboard_html
from trusted_router.operational_analytics import OperationalAnalyticsClient
from trusted_router.provider_contracts import PEANUT_ID
from trusted_router.routes import public
from trusted_router.storage_models import ProviderBenchmarkSample
from trusted_router.synthetic.leaderboard import aggregate_leaderboard
from trusted_router.synthetic.probes import (
    SyntheticTarget,
    provider_rotation_probe,
    rotation_candidates,
)


def sample(**values):
    return ProviderBenchmarkSample(
        **{
            "id": "evidence-1",
            "model": "openai/gpt-5-mini",
            "provider": "openai",
            "provider_name": "OpenAI",
            "status": "success",
            "usage_type": "Credits",
            "streamed": True,
            "first_token_milliseconds": 100,
            "created_at": "2026-09-05T00:00:00Z",
            **values,
        }
    )


def test_peanut_cutover_applies_to_both_windows_and_picker_without_changing_raw_history():
    old = dict(model=PEANUT_ID, provider="hixtube", created_at="2026-12-25T16:33:37.999Z")
    current = dict(old, created_at="2026-12-25T08:33:38-08:00")
    rate = dict(source="synthetic_throughput", elapsed_milliseconds=2000, output_tokens=200)
    rows = [
        sample(**old, first_token_milliseconds=1), sample(**old, first_token_milliseconds=900),
        sample(**dict(old, provider="trustedrouter"), status="error"),
        sample(**old, **rate), sample(**current, **rate),
        sample(**current, first_token_milliseconds=177),
        sample(**current, status="error", error_status=503, first_token_milliseconds=None),
        sample(**dict(old, model="other/chat")),
    ]
    snapshots = worker.build_snapshots(rows, generated_at="2026-12-25T16:40:00Z", evidence_samples=rows)
    for payload in (snapshots["leaderboard"], snapshots["leaderboard_evidence"], public._leaderboard_payload(rows)):
        assert payload["sample_window_count"] == 4
        assert len(payload["models"]) == 2
        peanut = next(row for row in payload["models"] if row["model"] == PEANUT_ID)
        assert peanut["sample_count"] == 2 and peanut["p50_ttft_ms"] == 177
        assert peanut["completion_rate"] == 0.5 and not peanut["rank_eligible"]
        assert peanut["throughput_sample_count"] == 1 and "p50_probe_ttft_ms" not in peanut
    assert len(rows) == 8


@pytest.mark.parametrize("provider,model", [("hixtube", PEANUT_ID), ("other", "other/chat")])
def test_public_throughput_separates_short_replies_in_all_windows(provider, model):
    route = dict(provider=provider, model=model, created_at="2026-12-28T15:28:00Z")
    # A fast first token and an early stop do not measure sustained output.
    observations = [(58, 385), (58, 1206), (16, 243), (134, 438), (52, 339), (368, 657)]
    probes = [sample(**route, source="synthetic_throughput", elapsed_milliseconds=ms, output_tokens=n)
              for n, ms in observations]
    rows = [sample(**route, first_token_milliseconds=77), *probes]
    snapshots = worker.build_snapshots(
        [], generated_at=route["created_at"], leaderboard_bands={1: rows, 7: [], 30: []},
    )
    for board in (public._leaderboard_payload(rows), snapshots["leaderboard"],
                  snapshots["leaderboard_evidence"], snapshots["leaderboard_month"]):
        assert board["sample_window_count"] == 7
        assert board["total_throughput_samples"] == 2
        for item in (board["models"][0], board["providers"][0]):
            assert item["throughput_sample_count"] == 2
            assert item["short_throughput_sample_count"] == 4
            assert item["p50_tokens_per_second"] == 433.03
            assert item["sample_count"] == 1 and item["p50_ttft_ms"] == 77
        assert board["models"][0]["p50_completion_ms"] == 547.5


def test_sustained_measurements_require_timing_and_actual_output_not_the_request_cap():
    def probe(n, ms):
        return sample(source="synthetic_throughput", output_tokens=n, elapsed_milliseconds=ms,
                      speed_tokens_per_second=9999.0)

    short = probe(127, 100)
    only_short = public._leaderboard_payload([short])["models"][0]
    assert only_short["throughput_sample_count"] == 0
    assert only_short["short_throughput_sample_count"] == 1
    assert only_short["p50_tokens_per_second"] is None and only_short["uptime"] is None
    mixed = public._leaderboard_payload([short, probe(128, 500), probe(512, None), probe(512, 0)])
    assert mixed["total_throughput_samples"] == 1
    assert mixed["models"][0]["p50_tokens_per_second"] == 256


def test_config_only_routes_remain_visible_without_fake_availability() -> None:
    row = sample(
        status="unsupported", error_type="probe_config_error", first_token_milliseconds=None
    )
    payload = aggregate_leaderboard(
        [row], model_rank_min_samples=10, provider_rank_min_samples=30, rank_min_ttft_samples=3
    )
    for result in [payload["models"][0], payload["providers"][0]]:
        assert result["sample_count"] == 0
        assert result["excluded_count"] == 1
        assert result["rank"] is None
        assert result["completion_rate"] is None
        assert result["provider_availability"] is None
        assert result["errors"] == {}
    assert payload["models"][0]["last_seen"] == row.created_at


def test_evidence_does_not_blend_into_recent_sample_or_lower_rank_floor() -> None:
    recent = [sample(status="error", error_type="provider_error", error_status=503)]
    historical = [sample(id=f"older-{n}") for n in range(10)]
    snapshots = worker.build_snapshots(
        recent, evidence_samples=historical, generated_at="2026-09-05T00:00:00Z"
    )
    current, evidence = snapshots["leaderboard"], snapshots["leaderboard_evidence"]
    assert current["total_samples"] == 1
    assert current["models"][0]["completion_rate"] == 0
    assert current["models"][0]["rank"] is None
    assert evidence["total_samples"] == 10
    assert evidence["models"][0]["rank"] == 1
    assert evidence["providers"][0]["rank"] is None
    assert evidence["rank_minimums"] == current["rank_minimums"]
    assert evidence["window"] == "7d"


def test_routing_refresh_reads_the_rendered_seven_day_leaderboard() -> None:
    now = datetime(2026, 9, 5, tzinfo=UTC)
    rows = [sample(), sample(id="failed", status="error", error_type="provider_error", error_status=503),
            sample(id="excluded", provider="config", status="unsupported", error_type="probe_config_error")]
    evidence = worker.build_snapshots(rows, evidence_samples=rows, generated_at=now.isoformat())["leaderboard_evidence"]
    html = public_leaderboard_html(Settings(environment="test"), evidence)
    [provider] = parse_snapshot(html, now=now)["providers"]
    assert provider["provider"] == "openai"
    assert provider["completion_rate"] == .5
    assert provider["samples"] == 2
    assert provider["throughput_samples"] == 0
    with pytest.raises(ValueError, match="completion rate field missing"):
        parse_snapshot(html.replace("data-completion=", "data-missing=", 1), now=now)


def test_every_published_snapshot_can_be_read_by_the_production_adapter() -> None:
    snapshots = worker.build_snapshots(
        [sample()], leaderboard_bands={1: [sample()], 7: [], 30: []}, generated_at="2026-09-05T00:00:00Z"
    )
    observed: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        name = request.url.params["param_name"]
        observed.append(name)
        assert "WHERE name = {name:String}" in request.content.decode()
        assert request.extensions["timeout"]["read"] == 2.0
        return httpx.Response(200, json={"data": [{"payload": json.dumps(snapshots[name])}]})

    reader = OperationalAnalyticsClient(
        base_url="https://analytics.invalid",
        user="reader",
        password="unused-test-credential",  # noqa: S106 - local transport only.
        transport=httpx.MockTransport(respond),
    )
    for name, payload in snapshots.items():
        assert reader.public_snapshot(name) == payload
    assert set(observed) == set(snapshots)
    assert "leaderboard_month" in observed
    with pytest.raises(ValueError, match="unsupported public analytics snapshot"):
        reader.public_snapshot("leaderboard_other")


def test_all_windows_aggregate_before_limits_and_do_not_filter_failures(monkeypatch):
    queries = []
    monkeypatch.setattr(worker, "_query", lambda password, query, params: queries.append((query, params)) or "")
    assert worker._leaderboard_bands("unused", datetime(2026, 12, 28, tzinfo=UTC)) == {1: [], 7: [], 30: []}
    [(sql, params)] = queries
    for fragment in [
        "INTERVAL 30 DAY", "INTERVAL 7 DAY", "INTERVAL 1 DAY", "GROUP BY provider, model, band",
        "provider_benchmark_samples FINAL", "max_execution_time=15", "max_memory_usage=1073741824",
        "max_threads=2", "max_result_rows=30000", "result_overflow_mode='throw'",
        "groupArrayIf(first_token_milliseconds, ordinary)", "NOT ordinary",
    ]:
        assert fragment in sql
    assert "LIMIT " not in sql and "workspace_id" not in sql
    assert params["peanut"] == PEANUT_ID and params["cutover"] == "2026-12-25 16:33:38"


def test_compacted_observations_equal_full_history_and_do_not_lose_quiet_routes(monkeypatch):
    now = datetime(2026, 12, 28, 12, tzinfo=UTC)
    when = "2026-12-28 10:02:03.000"
    created = "2026-12-28T10:02:03.000Z"
    # More than 10k ordinary observations must not displace even the oldest probe.
    starts = [30, 45, 60, 100000] * 2501
    common = dict(provider="openai", model="openai/gpt-5-mini", newest=when)
    failure = ["synthetic", "error", "Credits", None, 42, 500, 0, None, "provider_error", 503, None, when]
    config = ["synthetic", "unsupported", "Credits", None, None, 20, 0, None, "probe_config_error", 400, None, when]
    def probe(n):
        return ["synthetic_throughput", "success", "Credits", 77, 44, 1000, n, None, None, None, None, when]
    rows = [
        dict(**common, band=1, successes=str(len(starts)+1), ttft=starts, ttfb=[22],
             details=[failure, config, probe(200)]),
        dict(**common, band=7, successes="0", ttft=[], ttfb=[], details=[probe(400), probe(900)]),
        dict(**common, band=30, successes="0", ttft=[], ttfb=[], details=[probe(600)]),
    ]
    monkeypatch.setattr(worker, "_query", lambda *a, **kw: "\n".join(map(json.dumps, rows)))
    bands = worker._leaderboard_bands("unused", now)
    boards = worker.build_snapshots([], leaderboard_bands=bands, generated_at=now.isoformat())
    assert boards["leaderboard"]["total_throughput_samples"] == 1
    assert boards["leaderboard_evidence"]["total_throughput_samples"] == 3
    assert boards["leaderboard_evidence"]["models"][0]["p50_probe_ttft_ms"] == 77
    month = boards["leaderboard_month"]
    assert month["window"] == "30d" and month["total_throughput_samples"] == 4
    assert month["models"][0]["p50_tokens_per_second"] == 500
    ordinary = [sample(first_token_milliseconds=t, created_at=created) for t in starts]
    ordinary.append(sample(first_token_milliseconds=None, ttfb_milliseconds=22, created_at=created))
    ordinary.extend([
        sample(status="error", error_type="provider_error", error_status=503,
               first_token_milliseconds=None, ttfb_milliseconds=42, created_at=created),
        sample(status="unsupported", error_type="probe_config_error", error_status=400,
               first_token_milliseconds=None, created_at=created),
    ])
    ordinary.extend(sample(source="synthetic_throughput", output_tokens=n, elapsed_milliseconds=1000,
                           created_at=created) for n in (200, 400, 900, 600))
    assert month == worker._board(ordinary, now.isoformat(), "30d")


def test_monthly_page_uses_only_its_own_snapshot(monkeypatch):
    names = []
    monkeypatch.setattr(measured._MONTH_CACHE, "entry", None)
    def read(name):
        names.append(name)
        return {"generated_at": datetime.now(UTC).isoformat(), "total_samples": 123}
    monkeypatch.setattr(measured, "STORE", SimpleNamespace(public_analytics_snapshot=read))
    monkeypatch.setattr(public, "public_benchmark_samples", lambda **kw: pytest.fail("raw sample scan"))
    assert public._leaderboard_snapshot(Settings(environment="local"), window="30d")["total_samples"] == 123
    assert names == ["leaderboard_month"]


def test_monthly_worker_query_uses_stored_months_and_preserves_histograms(monkeypatch) -> None:
    queries = []
    monkeypatch.setattr(worker, "_query", lambda password, query: queries.append(query) or "")
    worker._status_inputs("unused")
    sql = queries[-1]
    assert "period = 'month'" in sql
    assert "INTERVAL 23 MONTH" in sql
    assert "period = 'hour'" in sql
    assert "histogram" not in sql.split("FROM")[0]  # SELECT * retains histograms.


def test_evidence_build_failure_does_not_stop_status_publication(monkeypatch, capsys) -> None:
    def fail(password, now):
        raise RuntimeError("query resource limit")
    inserted = []
    monkeypatch.setenv("CH_PASSWORD", "test-placeholder")
    monkeypatch.setattr(worker, "_leaderboard_bands", fail)
    monkeypatch.setattr(worker, "_status_inputs", lambda password: ([], []))
    monkeypatch.setattr(worker, "_samples", lambda password: [])
    monkeypatch.setattr(worker, "_video_samples", lambda password: [])
    monkeypatch.setattr(worker, "_client_reliability_rows", lambda *args, **kwargs: [])
    monkeypatch.setattr(worker, "_client_reliability_signals", lambda *args, **kwargs: {})
    monkeypatch.setattr(worker, "_query", lambda *args, **kwargs: inserted.extend(json.loads(line) for line in kwargs["input_bytes"].splitlines()) or "")
    assert worker.main() == 0
    assert "status_inputs" in {row["name"] for row in inserted}
    assert "leaderboard" in {row["name"] for row in inserted}
    assert not {"leaderboard_month", "leaderboard_evidence"} & {row["name"] for row in inserted}
    assert "leaderboard_evidence_build_failed" in capsys.readouterr().err


def test_monthly_public_read_rejects_truncated_history(monkeypatch) -> None:
    monkeypatch.setattr(public, "STATUS_MONTH_ROLLUP_LIMIT", 2)
    monkeypatch.setattr(
        public, "STORE", SimpleNamespace(synthetic_rollups=lambda **kw: [object(), object()])
    )
    with pytest.raises(RuntimeError, match="refusing partial history"):
        public._status_rollups("monthly")


@pytest.mark.parametrize(
    "precomputed", [None, {"total_samples": 42}]
)
def test_evidence_never_scans_raw_samples_and_keeps_separate_cache(
    monkeypatch, precomputed
) -> None:
    def no_scan(**kwargs):
        raise AssertionError("seven-day page must not scan raw rows")

    names = []
    monkeypatch.setattr(measured._EVIDENCE_CACHE, "entry", None)
    monkeypatch.setattr(public, "_LEADERBOARD_CACHE", (0, {"total_samples": 999}))
    monkeypatch.setattr(public, "public_benchmark_samples", no_scan)
    monkeypatch.setattr(measured, "public_benchmark_samples", no_scan)

    def read(name):
        names.append(name)
        return dict(precomputed, generated_at=datetime.now(UTC).isoformat()) if precomputed else None

    monkeypatch.setattr(measured, "STORE", SimpleNamespace(public_analytics_snapshot=read))
    payload = public._leaderboard_snapshot(Settings(environment="local"), window="7d")
    assert payload["total_samples"] == (42 if precomputed else 0)
    assert names == ["leaderboard_evidence"]
    assert public._LEADERBOARD_CACHE[1]["total_samples"] == 999
    assert public._leaderboard_snapshot(Settings(environment="local"), window="7d") is payload


def test_unknown_evidence_window_is_rejected(client) -> None:
    assert client.get("/leaderboard?window=forever").status_code == 400


def test_rotation_does_not_schedule_router_names_as_direct_providers() -> None:
    pool = rotation_candidates()
    assert pool
    assert {"openrouter", "trustedrouter"}.isdisjoint(pool)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [429, 500, 503])
async def test_new_reasoning_probe_keeps_failures_and_does_not_retry(status) -> None:
    bodies = []

    def respond(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(
            status, json={"error": {"type": "provider_error", "message": "upstream unavailable"}}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await provider_rotation_probe(
            client,
            SyntheticTarget("rotation", "https://example.test/v1", "us-central1"),
            monitor_region="us-central1",
            api_key="test-placeholder",
            provider="azure",
            model="openai/gpt-5-mini",
        )
    assert len(bodies) == 1
    assert bodies[0]["max_tokens"] == 512
    assert "temperature" not in bodies[0]
    assert result.status == "error"
    assert result.error_status == status
    assert result.error_type != "probe_config_error"


def test_public_details_escape_model_names_and_never_render_error_body() -> None:
    row = sample(
        model='publisher/<script>alert("oops")</script>',
        status="error",
        error_type="provider_error",
        error_message="PRIVATE-ERROR-BODY",
        error_status=503,
    )
    snapshot = aggregate_leaderboard([row])
    snapshot["generated_at"] = "2026-09-05T00:00:00Z"
    html = public_leaderboard_html(Settings(environment="test"), snapshot)
    assert "PRIVATE-ERROR-BODY" not in html
    assert '<script>alert("oops")</script>' not in html
    assert "&lt;script&gt;" in html
    assert "data-lb-controls" in html
