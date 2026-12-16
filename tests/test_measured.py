from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest

from trusted_router import measured


def test_measured_snapshot_returns_empty_data_when_analytics_is_unavailable(
    monkeypatch,
    caplog,
) -> None:
    monkeypatch.setattr(measured._CACHE, "entry", None)

    def fail_read(_name):
        raise httpx.ReadTimeout("analytics unavailable")

    monkeypatch.setattr(measured, "STORE", SimpleNamespace(public_analytics_snapshot=fail_read))

    with caplog.at_level(logging.WARNING, logger="trusted_router.measured"):
        snapshot = measured.measured_snapshot()

    assert snapshot["models"] == []
    assert snapshot["providers"] == []
    assert snapshot["total_samples"] == 0
    assert snapshot["generated_at"].endswith("Z")
    [record] = [r for r in caplog.records if r.message == "public_analytics_snapshot_read_degraded"]
    assert record.levelno == logging.WARNING
    assert record.snapshot_name == "leaderboard"
    assert record.error_class == "ReadTimeout"
    assert record.retryable is True
    assert record.exc_info is None
    assert "analytics unavailable" not in caplog.text


def test_measured_snapshot_uses_stale_data_when_refresh_fails(
    monkeypatch,
) -> None:
    stale = {
        "models": [{"model": "minimax/minimax-m3", "provider": "minimax"}],
        "providers": [{"provider": "minimax"}],
        "total_samples": 11,
        "generated_at": "2026-08-10T18:00:00Z",
    }
    monkeypatch.setattr(measured._CACHE, "entry", measured._Snapshot(1.0, stale, True))
    monkeypatch.setattr(measured.time, "monotonic", lambda: 1.0 + measured._TTL_SECONDS + 1)

    def fail_read(_name):
        raise ConnectionError("analytics unavailable")

    monkeypatch.setattr(measured, "STORE", SimpleNamespace(public_analytics_snapshot=fail_read))

    assert measured.measured_snapshot() is stale


def test_measured_snapshot_caches_a_failed_refresh(
    monkeypatch,
) -> None:
    calls = 0
    now = 100.0
    monkeypatch.setattr(measured._CACHE, "entry", None)
    monkeypatch.setattr(measured.time, "monotonic", lambda: now)

    def fail_read(_name):
        nonlocal calls
        calls += 1
        raise TimeoutError

    monkeypatch.setattr(measured, "STORE", SimpleNamespace(public_analytics_snapshot=fail_read))

    first = measured.measured_snapshot()
    now += measured._TTL_SECONDS - 1
    second = measured.measured_snapshot()

    assert second is first
    assert calls == 1


def test_measured_snapshot_uses_precomputed_data_without_raw_sample_scan(
    monkeypatch,
) -> None:
    snapshot = {
        "models": [],
        "providers": [],
        "total_samples": 17,
        "generated_at": "2026-08-10T19:00:00Z",
    }
    monkeypatch.setattr(measured._CACHE, "entry", None)
    monkeypatch.setattr(
        measured,
        "current_public_analytics_snapshot",
        lambda *_args, **_kwargs: snapshot,
    )
    monkeypatch.setattr(measured, "STORE", SimpleNamespace(public_analytics_snapshot=lambda _: snapshot))

    def fail_raw_scan(**_kwargs):
        raise AssertionError("raw benchmark scan should not run in production")

    monkeypatch.setattr(measured, "public_benchmark_samples", fail_raw_scan)

    assert measured.measured_snapshot() is snapshot


def test_evidence_expires_between_refreshes_and_caches_failures(monkeypatch) -> None:
    from trusted_router.public_analytics_snapshots import current_public_analytics_snapshot

    clock = 0
    start = datetime(2026, 12, 12, tzinfo=UTC)
    reads = []

    def read(name):
        reads.append(name)
        if name == "leaderboard_evidence":
            if clock >= 365:
                return dict(models=[], generated_at=start.isoformat())
            if clock >= measured._TTL_SECONDS:
                raise TimeoutError
            return {"models": [], "generated_at": (start - timedelta(minutes=9)).isoformat()}
        return {"models": [], "generated_at": start.isoformat()}

    monkeypatch.setattr(measured, "STORE", SimpleNamespace(public_analytics_snapshot=read))
    monkeypatch.setattr(measured, "time", SimpleNamespace(monotonic=lambda: clock))
    monkeypatch.setattr(measured._CACHE, "entry", None)
    monkeypatch.setattr(measured._EVIDENCE_CACHE, "entry", None)
    monkeypatch.setattr(
        measured, "current_public_analytics_snapshot",
        lambda name, reader: current_public_analytics_snapshot(
            name, reader=reader, now=start + timedelta(seconds=clock),
        ),
    )

    weekly, window = measured.performance_snapshot()
    assert window == "7d"
    clock = 61
    daily, window = measured.performance_snapshot()
    assert window == "24h" and daily is not weekly
    assert reads == ["leaderboard_evidence", "leaderboard"]

    clock = measured._TTL_SECONDS
    assert measured.leaderboard_evidence_snapshot() is weekly
    assert measured.performance_snapshot() == (daily, "24h")
    clock += 59
    assert measured.leaderboard_evidence_snapshot() is weekly
    assert reads == ["leaderboard_evidence", "leaderboard", "leaderboard_evidence"]

    clock = 365
    recovered, window = measured.performance_snapshot()
    assert window == "7d"
    assert recovered is not weekly
    clock += measured._TTL_SECONDS - 1
    assert measured.leaderboard_evidence_snapshot() is recovered
    assert reads.count("leaderboard_evidence") == 3


def test_evidence_read_defect_logs_traceback(monkeypatch, caplog) -> None:
    def read(name):
        return json.loads("{")

    monkeypatch.setattr(measured, "STORE", SimpleNamespace(public_analytics_snapshot=read))
    monkeypatch.setattr(measured._EVIDENCE_CACHE, "entry", None)
    assert measured.leaderboard_evidence_snapshot()["total_samples"] == 0
    [record] = [r for r in caplog.records if r.message == "public_analytics_snapshot_read_failed"]
    assert record.levelno == logging.ERROR
    assert record.snapshot_name == "leaderboard_evidence"
    assert record.error_class == "JSONDecodeError"
    assert record.retryable is False
    assert record.exc_info and record.exc_info[2] is not None
    assert record.error_message == str(record.exc_info[1])


@pytest.mark.parametrize("expired", [False, True])
def test_successful_empty_refresh_clears_only_weekly_evidence(monkeypatch, expired) -> None:
    clock = 0
    reads = []
    published = {"total_samples": 24, "models": [], "generated_at": datetime.now(UTC).isoformat()}

    def read(name):
        reads.append(name)
        return published

    monkeypatch.setattr(measured, "STORE", SimpleNamespace(public_analytics_snapshot=read))
    monkeypatch.setattr(measured, "time", SimpleNamespace(monotonic=lambda: clock))
    monkeypatch.setattr(measured._CACHE, "entry", None)
    monkeypatch.setattr(measured._EVIDENCE_CACHE, "entry", None)
    daily = measured.measured_snapshot()
    assert measured.leaderboard_evidence_snapshot()["total_samples"] == 24

    clock += measured._TTL_SECONDS
    old = datetime.now(UTC) - timedelta(seconds=10_000)
    published = dict(daily, generated_at=old.isoformat()) if expired else None
    assert measured.measured_snapshot() is daily
    warming = measured.leaderboard_evidence_snapshot()
    assert warming["total_samples"] == 0
    assert "awaiting publication" in warming["window_label"]
    assert measured.leaderboard_evidence_snapshot() is warming
    assert measured.performance_snapshot() == (daily, "24h")
    assert reads == ["leaderboard", "leaderboard_evidence"] * 2
