"""Tests for the standing remediator (command-center Increment 3).

Observe-mode contract: detectors run, decisions are recorded as remediation
samples and page-worthy ones alert — and nothing else happens. A broken
detector loses its own signal, never the pass.
"""

from __future__ import annotations

import datetime as dt

import pytest

from tests.patience import HANG
from trusted_router.config import Settings
from trusted_router.storage import STORE, InMemoryStore
from trusted_router.storage_models import SyntheticProbeSample, utcnow
from trusted_router.synthetic import fleet, remediator
from trusted_router.synthetic.remediator import (
    Decision,
    recent_decisions,
    run_remediator_pass,
)


@pytest.fixture(autouse=True)
def _reset() -> None:
    remediator.reset_for_tests()
    fleet.reset_for_tests()


@pytest.fixture
def sentry_events(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    import sentry_sdk

    events: list[str] = []
    monkeypatch.setattr(
        sentry_sdk,
        "capture_message",
        lambda message, level=None: events.append(message),
    )
    return events


def _settings(**kwargs: object) -> Settings:
    return Settings(environment="test", **kwargs)  # type: ignore[arg-type]


def _old_iso(minutes: int) -> str:
    return (utcnow() - dt.timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")


def _record(sample: SyntheticProbeSample) -> None:
    STORE.record_synthetic_probe_sample(sample)


def test_stale_heartbeat_produces_paged_decision(sentry_events: list[str]) -> None:
    fleet.register_heartbeat_target("scheduler:dead")
    _record(
        SyntheticProbeSample(
            id="syn_hb_dead_sched_rem",
            probe_type="heartbeat",
            target="scheduler:dead",
            target_url="",
            monitor_region="test-1",
            status="up",
            created_at=_old_iso(60),
        )
    )

    decisions = run_remediator_pass(_settings())

    stale = [d for d in decisions if d.playbook == "heartbeat-stale"]
    assert [d.subject for d in stale] == ["scheduler:dead"]
    assert any("remediator[observe] heartbeat-stale" in e for e in sentry_events)
    recorded = recent_decisions()
    assert any(row["decision"] == "heartbeat-stale:scheduler:dead" for row in recorded)


def test_monitor_stale_pages_when_probe_fleet_dies(sentry_events: list[str]) -> None:
    # Only OLD real probe samples + a FRESH heartbeat: the remediator must
    # call the probe fleet dead (heartbeats are not probes).
    _record(
        SyntheticProbeSample(
            id="syn_tls_old_rem",
            probe_type="tls_health",
            target="canonical",
            target_url="https://api.trustedrouter.com/v1",
            monitor_region="test-1",
            status="up",
            created_at=_old_iso(30),
        )
    )
    _record(
        SyntheticProbeSample(
            id="syn_hb_fresh_rem",
            probe_type="heartbeat",
            target="scheduler:synthetic",
            target_url="",
            monitor_region="test-1",
            status="up",
        )
    )

    decisions = run_remediator_pass(_settings())

    assert any(d.playbook == "monitor-stale" for d in decisions)
    assert any("monitor-stale" in e for e in sentry_events)


def test_fresh_probes_produce_no_monitor_decision(sentry_events: list[str]) -> None:
    _record(
        SyntheticProbeSample(
            id="syn_tls_fresh_rem",
            probe_type="tls_health",
            target="canonical",
            target_url="https://api.trustedrouter.com/v1",
            monitor_region="test-1",
            status="up",
        )
    )

    decisions = run_remediator_pass(_settings())

    assert not any(d.playbook == "monitor-stale" for d in decisions)


def test_live_probe_fleet_pages_when_transaction_probes_disappear(
    sentry_events: list[str],
) -> None:
    _record(
        SyntheticProbeSample(
            id="syn_tls_live_transaction_blind",
            probe_type="tls_health",
            target="canonical",
            target_url="https://api.trustedrouter.com/v1",
            monitor_region="test-1",
            status="up",
        )
    )

    decisions = run_remediator_pass(
        _settings(
            service_surface="internal",
            synthetic_monitor_api_key="sk-tr-test",
            internal_gateway_token="gateway-test",  # noqa: S106 - test fixture.
        )
    )

    stale = [d for d in decisions if d.playbook == "transaction-monitor-stale"]
    assert {d.subject for d in stale} == {
        "gateway_authorize",
        "gateway_settle",
        "provider_fallback",
    }
    assert sum("transaction-monitor-stale" in event for event in sentry_events) == 3


def test_fresh_transaction_probes_keep_dead_man_quiet(
    sentry_events: list[str],
) -> None:
    for probe_type in (
        "tls_health",
        "gateway_authorize",
        "gateway_settle",
        "provider_fallback",
    ):
        _record(
            SyntheticProbeSample(
                id=f"syn_fresh_{probe_type}",
                probe_type=probe_type,
                target="canonical" if probe_type == "tls_health" else "control-plane",
                target_url="https://trustedrouter.com",
                monitor_region="test-1",
                status="up",
            )
        )

    decisions = run_remediator_pass(
        _settings(
            service_surface="internal",
            synthetic_monitor_api_key="sk-tr-test",
            internal_gateway_token="gateway-test",  # noqa: S106 - test fixture.
        )
    )

    assert not any(d.playbook == "transaction-monitor-stale" for d in decisions)
    assert not any("transaction-monitor-stale" in event for event in sentry_events)


def test_observer_surface_never_claims_transaction_monitor_ownership(
    sentry_events: list[str],
) -> None:
    _record(
        SyntheticProbeSample(
            id="syn_observer_tls_only",
            probe_type="tls_health",
            target="canonical",
            target_url="https://api.trustedrouter.com/v1",
            monitor_region="test-1",
            status="up",
        )
    )

    decisions = run_remediator_pass(
        _settings(
            service_surface="observer",
            synthetic_monitor_api_key="sk-tr-test",
            observer_internal_token="observer-test",  # noqa: S106 - test fixture.
        )
    )

    assert not any(d.playbook == "transaction-monitor-stale" for d in decisions)
    assert not any("transaction-monitor-stale" in event for event in sentry_events)


def test_decision_rows_bucket_and_dedupe(sentry_events: list[str]) -> None:
    fleet.register_heartbeat_target("scheduler:bucketed")
    _record(
        SyntheticProbeSample(
            id="syn_hb_dead_bucket",
            probe_type="heartbeat",
            target="scheduler:bucketed",
            target_url="",
            monitor_region="test-1",
            status="up",
            created_at=_old_iso(90),
        )
    )
    run_remediator_pass(_settings())
    first = [r for r in recent_decisions() if "bucketed" in r["decision"]]
    run_remediator_pass(_settings())  # same bucket: no second row
    second = [r for r in recent_decisions() if "bucketed" in r["decision"]]
    assert len(first) == len(second) == 1


def test_recent_decisions_frame_rows_as_point_in_time_observations() -> None:
    recent_at = _old_iso(1)
    old_at = _old_iso(180)
    _record(
        SyntheticProbeSample(
            id="syn_rem_recent_observation",
            probe_type="remediation",
            target="heartbeat-stale:scheduler:recent",
            target_url="",
            monitor_region="test-1",
            status="down",
            error_type="recent detail",
            created_at=recent_at,
        )
    )
    _record(
        SyntheticProbeSample(
            id="syn_rem_old_observation",
            probe_type="remediation",
            target="heartbeat-stale:scheduler:old",
            target_url="",
            monitor_region="test-1",
            status="down",
            error_type="old detail",
            created_at=old_at,
        )
    )

    rows = {row["decision"]: row for row in recent_decisions()}
    recent = rows["heartbeat-stale:scheduler:recent"]
    old = rows["heartbeat-stale:scheduler:old"]

    assert {key: recent[key] for key in ("at", "decision", "detail")} == {
        "at": recent_at,
        "decision": "heartbeat-stale:scheduler:recent",
        "detail": "recent detail",
    }
    assert recent["point_in_time"] is True
    assert 59 <= recent["observed_age_seconds"] <= 65
    assert old["point_in_time"] is True
    assert 10_799 <= old["observed_age_seconds"] <= 10_805


def test_recent_decisions_reports_no_age_for_unparseable_timestamp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sample = SyntheticProbeSample(
        id="syn_rem_bad_observation_time",
        probe_type="remediation",
        target="heartbeat-stale:scheduler:bad-time",
        target_url="",
        monitor_region="test-1",
        status="down",
        error_type="bad timestamp detail",
        created_at="not-a-timestamp",
    )

    def samples(
        self: InMemoryStore,
        *,
        date: str | None = None,
        target: str | None = None,
        probe_type: str | None = None,
        monitor_region: str | None = None,
        limit: int = 1000,
    ) -> list[SyntheticProbeSample]:
        return [sample]

    monkeypatch.setattr(InMemoryStore, "synthetic_probe_samples", samples)

    row = next(
        row
        for row in recent_decisions()
        if row["decision"] == "heartbeat-stale:scheduler:bad-time"
    )

    assert row["at"] == "not-a-timestamp"
    assert row["detail"] == "bad timestamp detail"
    assert row["observed_age_seconds"] is None
    assert row["point_in_time"] is True


def test_broken_detector_never_kills_the_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def broken(settings: Settings) -> list[Decision]:
        raise RuntimeError("detector exploded")

    def healthy(settings: Settings) -> list[Decision]:
        calls.append("healthy")
        return []

    monkeypatch.setattr(remediator, "DETECTORS", (broken, healthy))
    assert run_remediator_pass(_settings()) == []
    assert calls == ["healthy"]


def test_remediation_samples_stay_out_of_public_surfaces() -> None:
    from trusted_router.synthetic.components import (
        OPS_PROBE_TYPES,
        sample_component_ids,
        sample_slo_class_ids,
    )

    assert remediator.REMEDIATION_PROBE in OPS_PROBE_TYPES
    sample = SyntheticProbeSample(
        id="syn_rem_scope",
        probe_type="remediation",
        target="route-quarantine:x/y",
        target_url="",
        monitor_region="test-1",
        status="down",
    )
    assert sample_component_ids(sample) == []
    assert sample_slo_class_ids(sample) == []


def test_fleet_snapshot_carries_remediator_section() -> None:
    import asyncio

    fleet.register_heartbeat_target("scheduler:fleet-dead")
    _record(
        SyntheticProbeSample(
            id="syn_hb_dead_fleet_rem",
            probe_type="heartbeat",
            target="scheduler:fleet-dead",
            target_url="",
            monitor_region="test-1",
            status="up",
            created_at=_old_iso(45),
        )
    )
    run_remediator_pass(_settings())
    snapshot = asyncio.run(fleet.fleet_snapshot(_settings()))
    assert snapshot["remediator"]["mode"] == "observe"
    assert any(
        "heartbeat-stale:scheduler:fleet-dead" == row["decision"]
        for row in snapshot["remediator"]["decisions"]
    )


def test_detectors_run_concurrently_under_the_read_timeout_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """QUILL-ROUTER-B7: sequential reads at the client's 20 s default let one
    slow analytics answer outlive the 15 s request deadline. Detectors now run
    together, and every read inside the pass is capped by settings."""
    import threading

    from trusted_router import operational_analytics

    # Each detector waits for the other: this only passes if they overlap.
    barrier = threading.Barrier(2, timeout=HANG)
    caps: list[float | None] = []

    def first(settings: Settings) -> list[Decision]:
        caps.append(operational_analytics._READ_TIMEOUT_CAP_SECONDS.get())  # noqa: SLF001
        barrier.wait()
        return [Decision("p", "first", "d", page=False)]

    def second(settings: Settings) -> list[Decision]:
        caps.append(operational_analytics._READ_TIMEOUT_CAP_SECONDS.get())  # noqa: SLF001
        barrier.wait()
        return [Decision("p", "second", "d", page=False)]

    monkeypatch.setattr(remediator, "DETECTORS", (first, second))
    decisions = run_remediator_pass(
        _settings(synthetic_remediator_read_timeout_seconds=1.5)
    )

    # Recorded in detector order, whatever order the threads finished in.
    assert [d.subject for d in decisions] == ["first", "second"]
    assert caps == [1.5, 1.5]
    assert operational_analytics._READ_TIMEOUT_CAP_SECONDS.get() is None  # noqa: SLF001


def test_transaction_detector_reads_each_probe_type_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads: list[str | None] = []
    original = InMemoryStore.synthetic_probe_samples

    def counting(self: InMemoryStore, **kwargs: object) -> list[SyntheticProbeSample]:
        reads.append(kwargs.get("probe_type"))  # type: ignore[arg-type]
        return original(self, **kwargs)  # type: ignore[arg-type]

    _record(
        SyntheticProbeSample(
            id="syn_txn_alive",
            probe_type="chat",
            target="x",
            target_url="",
            monitor_region="test-1",
            status="up",
        )
    )
    monkeypatch.setattr(InMemoryStore, "synthetic_probe_samples", counting)
    decisions = remediator._detect_transaction_probe_stale(  # noqa: SLF001
        _settings(
            service_surface="internal",
            synthetic_monitor_api_key="sk-test",
            internal_gateway_token="internal-token",  # noqa: S106
        )
    )

    typed = [read for read in reads if read is not None]
    assert sorted(typed) == sorted(set(typed))
    assert set(typed) == {
        "gateway_authorize",
        "gateway_authorize_settle",
        "gateway_settle",
        "provider_fallback",
    }
    assert {d.subject for d in decisions} == {
        "gateway_authorize",
        "gateway_settle",
        "provider_fallback",
    }
