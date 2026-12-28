"""The growth export's two alerts (infra/growth_export_alerts.tf), held against
the line that the worker writes when it has saved its state. The export stopped
for most of a day twice, on December 8 and 24, 2026, and nothing said so."""

import datetime as dt
import json
import re
from functools import cache
from pathlib import Path

import pytest

from scripts.axiom_growth import checkpoint_index, gateway_attempts, runtime
from tests import terraform_eval, terraform_text
from tests.test_axiom_growth_worker import NOW, FakeIO, cycle, event, state
from tests.test_growth_completion import audit
from tests.test_logging_sampling import matches

ROOT = Path(__file__).resolve().parents[1]
INFRA = terraform_eval.Infra()


@cache
def _made(name: str) -> terraform_eval.Resource:
    """The one that an apply makes of a resource, with what its expressions come to."""
    made = INFRA.of(name)
    if not isinstance(made, terraform_eval.Resource):
        made = list(made.values() if isinstance(made, dict) else made)
        assert len(made) == 1, f"{len(made)} of {name}"
        [made] = made
    return made


def _policy(name: str) -> terraform_eval.Resource:
    return _made(f"google_monitoring_alert_policy.{name}")


def _given(of: terraform_eval.Resource) -> dict[str, object]:
    return {name: of.get(name) for name in of.body.given}


def _only(of: terraform_eval.Resource, kind: str) -> terraform_eval.Resource:
    [block] = of.blocks(kind)
    return block


def _condition(name: str, kind: str) -> terraform_eval.Resource:
    """A policy's one condition, which has to be of this kind and to have nothing else."""
    condition = _only(_policy(name), "conditions")
    assert [names for names, _ in condition.body.blocks] == [(kind,)]
    return _only(condition, kind)


def _metric() -> terraform_eval.Resource:
    return _made("google_logging_metric.growth_checkpoint_committed")


def _saves() -> str:
    return _metric().get("filter")


def _entry(line: dict, *, kind: str = "cloud_run_job", job: str = "trusted-router-growth-sync", at: str = "us-central1") -> dict:
    """A line that the worker prints, as it stands in the log."""
    return {"resource": {"type": kind, "labels": {"job_name": job, "location": at}}, "jsonPayload": line}


def _mailed(name: str, line: dict) -> bool:
    return matches(_condition(name, "condition_matched_log").get("filter"), _entry(line))


def _is_mailed_once_a_day(name: str) -> bool:
    strategy = _only(_policy(name), "alert_strategy")
    return _only(strategy, "notification_rate_limit").get("period") == strategy.get("auto_close") == "86400s"


def _saved(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], name: str, events: int) -> list[dict]:
    """What the worker prints when it saves an object, with `events` rows of 100 at most."""
    worker = object.__new__(runtime.Sources)
    worker._prepared = None
    worker.compact_index = False
    monkeypatch.setattr(worker, "write_wire", lambda *_: "2", raising=False)
    monkeypatch.setattr(runtime, "MAX_EVENTS", 100)
    worker.save(name, {"events": [{}] * events, "daily": [], "hashes": {}, "watermark": "2026-12-24T04:20:51Z"}, "1")
    return [json.loads(line) for line in capsys.readouterr().out.splitlines()]


def test_the_filter_is_the_line_of_a_saved_state(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    [line] = _saved(monkeypatch, capsys, "state.json.gz", 85)
    saved = _saves()
    assert matches(saved, _entry(line))
    # And no other line, nor that of another job.
    for other in (_entry({**line, "event": "growth.sync_failed"}), _entry(line, kind="cloud_run_revision"),
                  _entry(line, job="trusted-router-growth-partition-shadow"), _entry(line, at="us-east4")):
        assert not matches(saved, other)
    # The run's lease is saved the same way, and is no export.
    assert _saved(monkeypatch, capsys, "lock.json.gz", 85) == []


@pytest.mark.parametrize("events, severity", [(69, "INFO"), (70, "WARNING")])
def test_committed_log_warns_at_70_percent(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], events: int, severity: str,
) -> None:
    [line] = _saved(monkeypatch, capsys, "state.json.gz", events)
    assert line["severity"] == severity


def test_a_share_below_the_threshold_is_not_said_to_be_at_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(gateway_attempts, "MAX_AUDITS", 20_000)
    for audits, said in ((16_991, 84.9), (17_000, 85.0)):
        worker = object.__new__(runtime.Sources)
        worker._prepared = None
        worker.compact_index = False
        monkeypatch.setattr(worker, "write_wire", lambda *_: "2", raising=False)
        worker.save("state.json.gz", {"events": [], "daily": [], "hashes": {}, "gateway_audits": [{}] * audits,
                                      "watermark": "2026-12-24T04:20:51Z"}, "1")
        [line] = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
        assert (line["limiting_resource"], line["max_limit_pct"]) == ("gateway_audits", said)
        assert _mailed("growth_export_near_limit", line) is (said == 85.0)


@pytest.mark.parametrize("events, mailed", [(84, False), (85, True), (100, True)])
def test_near_a_limit_is_85_percent_of_the_nearest(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], events: int, mailed: bool,
) -> None:
    [line] = _saved(monkeypatch, capsys, "state.json.gz", events)
    assert line["max_limit_pct"] == events
    assert _mailed("growth_export_near_limit", line) is mailed is _mailed("growth_export_near_limit", {**line, "replanned": True})
    assert not _mailed("growth_export_near_limit", {**line, "event": "growth.sync_failed"})
    assert _is_mailed_once_a_day("growth_export_near_limit")


@pytest.mark.parametrize(
    ("limit", "resource"),
    [
        ("MAX_EVENTS", "events"),
        ("MAX_DAILY", "usage"),
        ("MAX_STATE_BYTES", "state_bytes"),
        ("MAX_COMPRESSED_BYTES", "compressed_bytes"),
        ("MAX_HASHES", "hashes"),
        ("MAX_MILESTONES", "gateway_milestones"),
        ("MAX_AUDITS", "gateway_audits"),
        ("MAX_BILLING_OWNERS", "billing_owners"),
    ],
)
def test_each_limit_counts_as_the_nearest(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], limit: str, resource: str,
) -> None:
    checkpoint = {
        "events": [{}] * 9,
        "daily": [{}] * 7,
        "watermark": "2026-12-24T04:20:51Z",
        "hashes": {str(n): "" for n in range(5)},
        "gateway_milestones": {str(n): {} for n in range(3)},
        "gateway_audits": [{}] * 4,
        "billing_owners": [{}] * 6,
    }
    data, size = runtime.pack_checkpoint(checkpoint)
    used = {
        "MAX_EVENTS": 9,
        "MAX_DAILY": 7,
        "MAX_STATE_BYTES": size,
        "MAX_COMPRESSED_BYTES": len(data),
        "MAX_HASHES": 5,
        "MAX_MILESTONES": 3,
        "MAX_AUDITS": 4,
        "MAX_BILLING_OWNERS": 6,
    }
    assert len(set(used.values())) == 8
    assert set(runtime.LIMIT_RESOURCES) == {
        "state_bytes", "compressed_bytes", "events", "usage",
        "hashes", "gateway_milestones", "gateway_audits", "billing_owners",
    }
    for name, value in used.items():
        home = {
            "MAX_HASHES": checkpoint_index,
            "MAX_MILESTONES": gateway_attempts,
            "MAX_AUDITS": gateway_attempts,
        }.get(name, runtime)
        monkeypatch.setattr(home, name, value if name == limit else 100 * value)
    worker = object.__new__(runtime.Sources)
    worker._prepared = None
    worker.compact_index = False
    monkeypatch.setattr(worker, "write_wire", lambda *_: "2", raising=False)
    worker.save("state.json.gz", checkpoint, "1")
    logged = json.loads(capsys.readouterr().out)
    assert logged["max_limit_pct"] == 100.0
    assert logged["limiting_resource"] == resource
    assert logged["limiting_resource"] in runtime.LIMIT_RESOURCES


def _save_state(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], checkpoint: dict,
    *, now: dt.datetime | None = None,
) -> dict:
    worker = object.__new__(runtime.Sources)
    worker._prepared = None
    worker.compact_index = False
    monkeypatch.setattr(worker, "write_wire", lambda *_: "2", raising=False)
    worker.save("state.json.gz", checkpoint, "1", now=now)
    return json.loads(capsys.readouterr().out)


@pytest.mark.parametrize(
    ("enabled", "lag_seconds", "mailed"),
    [
        ("true", 0, False),
        ("true", 300, False),
        ("true", 3599, False),
        ("true", 3600, True),
        ("true", 7200, True),
        ("false", 7200, False),
    ],
)
def test_gateway_stalled_alert_fires_after_an_hour_and_not_for_one_slow_cycle(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    enabled: str, lag_seconds: int, mailed: bool,
) -> None:
    strategy = _only(_policy("growth_export_gateway_stalled"), "alert_strategy")
    assert _only(strategy, "notification_rate_limit").get("period") == "86400s"
    # Late runs come every five minutes and keep it open; without one it closes within hours, not a day.
    assert 1800 <= int(strategy.get("auto_close").removesuffix("s")) <= 4 * 3600
    monkeypatch.setenv("GROWTH_GATEWAY_ATTEMPTS_ENABLED", enabled)
    run_at = dt.datetime(2026, 12, 24, 5, 0, 0, tzinfo=dt.UTC)
    watermark = run_at
    logged = _save_state(monkeypatch, capsys, {
        "events": [], "daily": [], "hashes": {},
        "watermark": watermark.isoformat(),
        # Of a second that has begun, none is counted.
        "gateway_watermark": (run_at - dt.timedelta(seconds=lag_seconds, microseconds=999_999)).isoformat(),
    }, now=run_at)
    assert logged.get("gateway_lag_seconds") == (lag_seconds if enabled == "true" else None)
    for line in (logged, {**logged, "replanned": True}):
        assert _mailed("growth_export_gateway_stalled", line) is mailed
    assert not _mailed("growth_export_gateway_stalled", {**logged, "event": "growth.sync_failed"})


@pytest.mark.parametrize(
    ("status", "stale_seconds", "use_read_at", "mailed"),
    [
        ("current", 0, True, False),
        ("disabled", 7200, True, False),
        ("stale", 300, True, False),
        ("stale", 3599, True, False),
        ("stale", 3600, True, True),
        ("stale", 3600, False, True),
        ("stale", 3601, True, True),
        ("stale", 90_000, False, True),
        ("unavailable", 3599, True, False),
        ("unavailable", 3600, True, True),
        ("unavailable", 3601, False, True),
        ("unavailable", 90_000, True, True),
    ],
)
def test_directory_stale_alert_fires_after_an_hour_and_not_when_current_or_disabled(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    status: str, stale_seconds: int, use_read_at: bool, mailed: bool,
) -> None:
    monkeypatch.setenv("GROWTH_BILLING_OWNERS_ENABLED", "false" if status == "disabled" else "true")
    assert _is_mailed_once_a_day("growth_export_directory_stale")
    run_at = dt.datetime(2026, 12, 24, 5, 0, 0, tzinfo=dt.UTC)
    checkpoint: dict = {
        "events": [], "daily": [], "hashes": {},
        "watermark": (run_at - dt.timedelta(minutes=1)).isoformat(),
        "billing_owner_status": status,
    }
    # Good for an hour, and this long over it. Of a second that has begun, none is counted.
    last = (run_at - dt.timedelta(hours=1, seconds=stale_seconds, microseconds=999_999)).isoformat()
    if status == "current":
        checkpoint["billing_owners"] = [{"billing_owner_observed_at": run_at.isoformat()}]
        checkpoint["billing_directory_read_at"] = run_at.isoformat()
    elif use_read_at:
        checkpoint["billing_directory_read_at"] = last
    else:
        checkpoint["billing_owners"] = [{"billing_owner_observed_at": last}]
    logged = _save_state(monkeypatch, capsys, checkpoint, now=run_at)
    assert logged["billing_owner_status"] == status
    assert logged.get("billing_directory_stale_seconds") == {"current": 0, "disabled": None}.get(status, stale_seconds)
    for line in (logged, {**logged, "replanned": True}):
        assert _mailed("growth_export_directory_stale", line) is mailed
    # It is of both: a directory that is current again says nothing, whatever its age was, and neither does another line.
    for line in ({**logged, "billing_owner_status": "current"}, {**logged, "event": "growth.sync_failed"}):
        assert not _mailed("growth_export_directory_stale", line)


def _directory_run(
    monkeypatch, capsys, checkpoint: dict, run_at: dt.datetime, directory, *, replans: bool = False, compact: bool = False,
) -> tuple[dict, dict]:
    """What the next run loads after this one, and what the line of its save says, when the directory answers this."""
    from scripts.axiom_growth import source_windows

    class Worker(FakeIO):
        compact_index = compact
        preflight_checkpoint = runtime.Sources.preflight_checkpoint
        save = runtime.Sources.save
        load = runtime.Sources.load

        def usage(self, start, end, **kwargs):
            if replans:
                raise source_windows.Capacity("usage", "aggregate cap")
            return []

        def write_wire(self, name, data, generation):
            self.wire = data
            self.committed_through = self.load(name)[0]["watermark"]
            return "2"

        def read_wire(self, name):
            return self.wire, "2"

        def billing_owners(self):
            if isinstance(directory, Exception):
                raise directory
            return [{"workspace_fingerprint": "b" * 64, "billing_account_fingerprint": "a" * 64,
                     "billing_owner_observed_at": at.isoformat()} for at in directory]

    monkeypatch.setenv("GROWTH_BILLING_OWNERS_ENABLED", "true")
    worker = Worker()
    worker._prepared = None
    runtime.cycle(checkpoint, worker, run_at, generation="1")
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    [saved] = [line for line in lines if line["event"] == "growth.checkpoint_committed"]
    assert saved.get("replanned", False) is replans
    after, _ = worker.load("state.json.gz")
    assert worker.compact_index is compact
    return after, saved


_MIDNIGHT = dt.datetime(2026, 12, 24, 0, 0, 0, tzinfo=dt.UTC)


def _at(hour: int, minute: int, second: int = 0) -> dt.datetime:
    return _MIDNIGHT + dt.timedelta(hours=hour, minutes=minute, seconds=second)


@pytest.mark.parametrize("compact", [False, True])
@pytest.mark.parametrize("then", [[_at(0, 34)], RuntimeError("directory down"), [], None], ids=["old rows", "failed", "no rows", "replans"])
def test_an_outage_counts_from_one_moment_however_a_run_meets_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], then: object, compact: bool,
) -> None:
    """Runs of every five minutes, and a directory that was last written at 00:34 and
    read healthily until 01:30. Each run has what the one before it saved."""
    checkpoint = {**state(), "watermark": _at(0, 25).isoformat(), "repair_day": _at(0, 0).date().isoformat()}
    for minute in range(35, 91, 5):
        checkpoint, saved = _directory_run(monkeypatch, capsys, checkpoint, _at(0, minute), [_at(0, 34)], compact=compact)
        assert (saved["billing_owner_status"], saved["billing_directory_stale_seconds"]) == ("current", 0)
    # No rows leave the read alone to count from.
    since = _at(2, 30) if then == [] else _at(1, 34)
    for hour, minute, second in ((1, 35, 0), (2, 30, 0), (2, 33, 59), (2, 34, 0), (3, 29, 59), (3, 30, 0)):
        run_at = _at(hour, minute, second)
        checkpoint, saved = _directory_run(monkeypatch, capsys, checkpoint, run_at, then or [], replans=then is None, compact=compact)
        assert saved["billing_owner_status"] == ("unavailable" if then == [] else "stale")
        assert saved["billing_directory_stale_seconds"] == max(0, int((run_at - since).total_seconds()))
        assert _mailed("growth_export_directory_stale", saved) is (run_at >= since + dt.timedelta(hours=1))


def test_an_outage_counts_from_the_last_healthy_read_if_its_rows_are_from_after_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """The directory's clock may be ahead of the run's. A run that reads it and one that only replans agree on it."""
    healthy = {**state(), "watermark": _at(0, 25).isoformat(), "repair_day": _at(0, 0).date().isoformat()}
    healthy, _ = _directory_run(monkeypatch, capsys, healthy, _at(0, 30), [_at(0, 35, 30)])
    for run_at, status, seconds in ((_at(1, 30), "current", 0), (_at(1, 30, 1), "stale", 1), (_at(1, 35), "stale", 300)):
        _, replanned = _directory_run(monkeypatch, capsys, healthy, run_at, [], replans=True)
        assert (replanned["billing_owner_status"], replanned["billing_directory_stale_seconds"]) == (status, seconds)
        _, failed = _directory_run(monkeypatch, capsys, healthy, run_at, RuntimeError("directory down"))
        assert (failed["billing_owner_status"], failed["billing_directory_stale_seconds"]) == ("stale", seconds)


@pytest.mark.parametrize("compact", [False, True])
def test_rows_that_are_old_whenever_they_come_are_an_outage(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], compact: bool,
) -> None:
    """Their own time moves on with each, and the last healthy read does not. One
    that is far ahead of the clock would never be too old by its own time."""
    for written in (dt.timedelta(minutes=-61), dt.timedelta(hours=9)):
        checkpoint = {**state(), "watermark": _at(0, 25).isoformat(), "repair_day": _at(0, 0).date().isoformat()}
        checkpoint, _ = _directory_run(monkeypatch, capsys, checkpoint, _at(0, 30), [_at(0, 30)], compact=compact)
        for hour, minute, mailed in ((1, 31, False), (2, 29, False), (2, 30, True), (5, 0, True)):
            run_at = _at(hour, minute)
            checkpoint, saved = _directory_run(monkeypatch, capsys, checkpoint, run_at, [run_at + written], compact=compact)
            assert saved["billing_owner_status"] == "stale"
            assert saved["billing_directory_stale_seconds"] == (run_at - _at(1, 30)).total_seconds()
            assert _mailed("growth_export_directory_stale", saved) is mailed


def test_segmented_recovery_reports_outage_from_run_clock_and_healthy_catchup_never_pages(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("GROWTH_GATEWAY_ATTEMPTS_ENABLED", "true")
    monkeypatch.setenv("GROWTH_BILLING_OWNERS_ENABLED", "true")
    outage_start = dt.datetime(2026, 12, 24, 5, 0, 0, tzinfo=dt.UTC)
    run_at = outage_start + dt.timedelta(minutes=90)
    # Segmented catch-up moved the export cursor only 546 seconds over 90 minutes.
    export_cursor = outage_start + dt.timedelta(seconds=546)

    # Of 90 minutes without either, the gateway lags all, and the directory was good for the first 60.
    logged = _save_state(monkeypatch, capsys, {
        "events": [], "daily": [], "hashes": {},
        "watermark": export_cursor.isoformat(),
        "gateway_watermark": outage_start.isoformat(),
        "billing_owner_status": "stale",
        "billing_directory_read_at": outage_start.isoformat(),
    }, now=run_at)
    assert logged["gateway_lag_seconds"] == 5400
    assert logged["billing_directory_stale_seconds"] == 1800

    # Healthy catch-up: gateway matches the export cursor (still 81 minutes behind run_at).
    # It must report 0 lag so a healthy export catch-up cannot page.
    healthy = _save_state(monkeypatch, capsys, {
        "events": [], "daily": [], "hashes": {},
        "watermark": export_cursor.isoformat(),
        "gateway_watermark": export_cursor.isoformat(),
        "billing_owner_status": "current",
        "billing_directory_read_at": run_at.isoformat(),
    }, now=run_at)
    assert healthy["gateway_lag_seconds"] == 0
    assert healthy["billing_directory_stale_seconds"] == 0

    # End-to-end through runtime.cycle with Reference wrapper passes the run's clock to save.
    from scripts.axiom_growth import source_windows
    from scripts.axiom_growth.writer_witness import Reference

    class CatchupWorker(FakeIO):
        compact_index = False
        preflight_checkpoint = runtime.Sources.preflight_checkpoint
        save = runtime.Sources.save

        def usage(self, start, end, **kwargs):
            return []

        def write_wire(self, name, data, generation):
            self.committed_through = runtime.unpack_checkpoint(data)["watermark"]
            return "2"

        def gateway_audits(self, start, end):
            raise RuntimeError("gateway down")

        def billing_owners(self):
            raise RuntimeError("directory down")

    segmented = {
        **state(),
        "watermark": outage_start.isoformat(),
        "gateway_watermark": outage_start.isoformat(),
        "billing_directory_read_at": outage_start.isoformat(),
        "billing_owners": [{"workspace_fingerprint": "b" * 64, "billing_account_fingerprint": "a" * 64,
                            "billing_owner_observed_at": outage_start.isoformat()}],
        "source_windows": {**source_windows.begin(outage_start), "live_seconds": 1},
    }
    runtime.cycle(segmented, Reference(CatchupWorker()), run_at, generation="1")
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    committed = next(line for line in lines if line["event"] == "growth.checkpoint_committed")
    assert committed["observed_through"] == (outage_start + dt.timedelta(seconds=1)).isoformat()
    assert committed["gateway_lag_seconds"] == 5400
    assert committed["billing_directory_stale_seconds"] == 1800
    gw_fail = next(line for line in lines if line["event"] == "growth.gateway_collection_failed")
    dir_fail = next(line for line in lines if line["event"] == "growth.billing_directory_failed")
    assert gw_fail["error_class"] == "RuntimeError" and gw_fail["failed_at"]
    assert dir_fail["error_class"] == "RuntimeError" and dir_fail["failed_at"]


@pytest.mark.parametrize("overflow", ["audits", "milestones"])
def test_gateway_limit_overflow_reports_resource_and_lag_while_export_continues(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], overflow: str,
) -> None:
    monkeypatch.setenv("GROWTH_GATEWAY_ATTEMPTS_ENABLED", "true")
    monkeypatch.setenv("GROWTH_BILLING_OWNERS_ENABLED", "false")
    monkeypatch.setattr(gateway_attempts, "MAX_AUDITS", 2)
    monkeypatch.setattr(gateway_attempts, "MAX_MILESTONES", 2)

    class Worker(FakeIO):
        compact_index = False
        preflight_checkpoint = runtime.Sources.preflight_checkpoint
        save = runtime.Sources.save

        def write_wire(self, name, data, generation):
            self.committed_through = runtime.unpack_checkpoint(data)["watermark"]
            return "2"

        def gateway_audits(self, start, end):
            stamp = (end - dt.timedelta(seconds=1)).isoformat()
            if overflow == "audits":
                return [
                    gateway_attempts.project({**audit("start", instance="new-1"), "timestamp": stamp}),
                    gateway_attempts.project({**audit("start", instance="new-2"), "timestamp": stamp}),
                ]
            return [
                gateway_attempts.project({**audit("start", instance="new-1"), "timestamp": stamp}),
                gateway_attempts.project({**audit("end", instance="new-1"), "timestamp": stamp}),
            ]

    start = NOW - dt.timedelta(minutes=5)
    checkpoint = {**state(), "watermark": start.isoformat(), "gateway_watermark": start.isoformat()}
    if overflow == "audits":
        checkpoint["gateway_audits"] = [
            gateway_attempts.project({**audit("start", instance="old-1"), "timestamp": start.isoformat()})
        ]
        incoming = [event()]
    else:
        existing_events = [
            event(anonymous_fingerprint="1" * 64, account_fingerprint="a" * 64, workspace_fingerprint="b" * 64),
            event(anonymous_fingerprint="2" * 64, account_fingerprint="c" * 64, workspace_fingerprint="d" * 64),
        ]
        checkpoint["events"] = existing_events
        checkpoint["gateway_milestones"] = {
            runtime.m.digest("journey:" + "1" * 64): {
                "account_fingerprint": "a" * 64, "workspace_fingerprint": "b" * 64,
                "first_gateway_attempt_at": start.isoformat(),
            },
            runtime.m.digest("journey:" + "2" * 64): {
                "account_fingerprint": "c" * 64, "workspace_fingerprint": "d" * 64,
                "first_gateway_attempt_at": start.isoformat(),
            },
        }
        incoming = [event(anonymous_fingerprint="3" * 64, account_fingerprint="e" * 64,
                          workspace_fingerprint=runtime.m.digest("ws-private"))]

    # Run at t=start+1h01m so acquisition advances an hour ahead of the stuck gateway cursor.
    later = start + dt.timedelta(hours=1, minutes=1)
    updated, _ = cycle(checkpoint, Worker(incoming), later)
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    committed = next(line for line in lines if line["event"] == "growth.checkpoint_committed")
    failed = next(line for line in lines if line["event"] == "growth.gateway_collection_failed")
    assert updated["gateway_watermark"] == start.isoformat()
    assert committed["gateway_lag_seconds"] == 3660
    assert committed["limiting_resource"] == ("gateway_audits" if overflow == "audits" else "gateway_milestones")
    assert committed["max_limit_pct"] == (50.0 if overflow == "audits" else 100.0)
    assert failed["error_class"] == "ValueError"
    expected_fn = "collect" if overflow == "audits" else "preserve_milestones"
    assert failed["failed_at"][-1].startswith("gateway_attempts.py:")
    assert failed["failed_at"][-1].endswith(" " + expected_fn)


def test_refused_collector_reads_name_failure_location_when_saved_limit_is_another_resource(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("GROWTH_GATEWAY_ATTEMPTS_ENABLED", "true")
    monkeypatch.setenv("GROWTH_BILLING_OWNERS_ENABLED", "true")
    monkeypatch.setattr(gateway_attempts, "MAX_AUDITS", 5)
    monkeypatch.setattr(runtime, "MAX_DAILY", 2)
    monkeypatch.setattr(runtime, "MAX_BILLING_OWNERS", 1)

    class Worker(FakeIO):
        compact_index = False
        preflight_checkpoint = runtime.Sources.preflight_checkpoint
        save = runtime.Sources.save

        def write_wire(self, name, data, generation):
            self.committed_through = runtime.unpack_checkpoint(data)["watermark"]
            return "2"

        def gateway_audits(self, start, end):
            stamp = (end - dt.timedelta(seconds=1)).isoformat()
            return [gateway_attempts.project({**audit("start", instance=f"i-{n}"), "timestamp": stamp})
                    for n in range(6)]

        def billing_owners(self):
            # Trigger the real cap check inside Sources.billing_owners via mock HTTP.
            import httpx

            rows = [
                {"workspace_fingerprint": f"{i:064x}", "billing_account_fingerprint": "a" * 64,
                 "billing_owner_observed_at": "2026-09-16 21:55:00"}
                for i in range(2)
            ]
            src = object.__new__(runtime.Sources)
            monkeypatch.setenv("GROWTH_CH_PASSWORD", "test-only")
            with httpx.Client(transport=httpx.MockTransport(
                lambda _: httpx.Response(200, text="\n".join(json.dumps(r) for r in rows) + "\n")
            )) as client:
                src.http = client
                return src.billing_owners()

    start = NOW - dt.timedelta(minutes=5)
    daily_rows = [{
        "event_id": runtime.m.digest(f"u:{i}"), "event": "growth.daily_usage",
        "_time": start.isoformat(), "workspace_fingerprint": "b" * 64,
        "successful_calls": 1, "input_tokens": 5, "output_tokens": 2,
    } for i in range(2)]
    checkpoint = {
        **state(), "watermark": start.isoformat(), "gateway_watermark": start.isoformat(),
        "daily": daily_rows,
        "gateway_audits": [gateway_attempts.project({**audit("start", instance="old"), "timestamp": start.isoformat()})],
    }
    cycle(checkpoint, Worker([event()], daily_rows), start + dt.timedelta(minutes=10))
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    committed = next(line for line in lines if line["event"] == "growth.checkpoint_committed")
    gw_failed = next(line for line in lines if line["event"] == "growth.gateway_collection_failed")
    dir_failed = next(line for line in lines if line["event"] == "growth.billing_directory_failed")
    # Saved counts have usage at 100%, while refused reads never reach saved counts.
    assert committed["limiting_resource"] == "usage"
    assert gw_failed["error_class"] == "ValueError"
    assert gw_failed["failed_at"][-1].startswith("gateway_attempts.py:")
    assert gw_failed["failed_at"][-1].endswith(" collect")
    assert dir_failed["error_class"] == "ValueError"
    assert dir_failed["failed_at"][-1].startswith("runtime.py:")
    assert dir_failed["failed_at"][-1].endswith(" billing_owners")


def test_stopped_is_an_hour_without_a_saved_state() -> None:
    counted, line = _saves(), {"event": "growth.checkpoint_committed"}
    assert matches(counted, _entry(line)) and matches(counted, _entry({**line, "replanned": False}))
    assert not matches(counted, _entry({**line, "replanned": True}))
    absent = _condition("growth_export_stopped", "condition_absent")
    assert absent.body.given.keys() == {"filter", "duration"}
    # One that is switched off has no points, and the alert then nothing that could be absent.
    assert _given(_metric()).get("disabled", False) is False
    terms: list[list[str]] = [[]]
    for word in terraform_text.tokens(absent.get("filter")):
        if word == "AND":
            terms.append([])
        else:
            terms[-1].append(word)
    assert sorted(terms) == [
        ["metric.type", "=", f'"logging.googleapis.com/user/{_metric().get("name")}"'],
        ["resource.type", "=", '"cloud_run_job"'],
    ]
    assert absent.get("duration") == "3600s" and len(absent.body.blocks) == 2
    assert _given(_only(absent, "trigger")) == {"count": 1}
    assert _given(_only(absent, "aggregations")) == {
        "alignment_period": "300s", "per_series_aligner": "ALIGN_SUM", "cross_series_reducer": "REDUCE_SUM"}
    # No data is the stop itself: it must not close the incident.
    assert _only(_policy("growth_export_stopped"), "alert_strategy").get("auto_close") == "604800s"


def test_capacity_replans_recalculate_directory_staleness_and_exclude_stopped_metric(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from scripts.axiom_growth import source_windows
    from scripts.axiom_growth.writer_witness import Reference

    monkeypatch.setenv("GROWTH_BILLING_OWNERS_ENABLED", "true")
    monkeypatch.setenv("GROWTH_GATEWAY_ATTEMPTS_ENABLED", "true")

    t0 = dt.datetime(2026, 12, 24, 5, 0, 0, tzinfo=dt.UTC)
    newest_observed = t0 - dt.timedelta(minutes=20)
    older_observed = t0 - dt.timedelta(hours=5)

    class ReplanWorker(FakeIO):
        compact_index = False
        preflight_checkpoint = runtime.Sources.preflight_checkpoint
        save = runtime.Sources.save

        def __init__(self, *, fail_capacity: bool):
            super().__init__()
            self.fail_capacity = fail_capacity
            self.saved_states: list[dict] = []

        def usage(self, start, end, **kwargs):
            if self.fail_capacity:
                raise source_windows.Capacity("usage", "aggregate cap")
            return []

        def gateway_audits(self, start, end):
            return []

        def billing_owners(self):
            return [
                {"workspace_fingerprint": "1" * 64, "billing_account_fingerprint": "a" * 64,
                 "billing_owner_observed_at": older_observed.isoformat()},
                {"workspace_fingerprint": "b" * 64, "billing_account_fingerprint": "a" * 64,
                 "billing_owner_observed_at": newest_observed.isoformat()},
            ]

        def write_wire(self, name, data, generation):
            saved = runtime.unpack_checkpoint(data)
            self.saved_states.append(saved)
            self.committed_through = saved["watermark"]
            return str(int(generation) + 1)

    # Normal export: no replanned field (counts for growth_checkpoint_committed), status current.
    initial = {
        **state(),
        "watermark": (t0 - dt.timedelta(minutes=5)).isoformat(),
        "gateway_watermark": (t0 - dt.timedelta(minutes=5)).isoformat(),
        "repair_day": t0.date().isoformat(),
    }
    normal_io = ReplanWorker(fail_capacity=False)
    current, _ = runtime.cycle(initial, Reference(normal_io), t0, generation="1")
    normal_lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    normal_committed = next(line for line in normal_lines if line["event"] == "growth.checkpoint_committed")
    assert "replanned" not in normal_committed
    assert normal_committed["billing_owner_status"] == "current"
    assert normal_committed["billing_directory_stale_seconds"] == 0
    assert current["billing_owner_status"] == "current"

    # Forced usage replans over 104 minutes (newest directory evidence reaches 124 minutes old):
    # - replanned is True on every replan line (excluded by NOT jsonPayload.replanned=true);
    # - saved state's billing_owner_status stays 'current' untouched;
    # - logged freshness flips to 'stale' once run_at - newest_observed > 1h and counts from newest_observed + 1h.
    replan_io = ReplanWorker(fail_capacity=True)
    gen = 2
    checkpoints = [
        (t0 + dt.timedelta(minutes=35), "current", 0),
        (t0 + dt.timedelta(minutes=40), "current", 0),
        (t0 + dt.timedelta(minutes=40, seconds=1, microseconds=999_999), "stale", 1),
        (t0 + dt.timedelta(minutes=104), "stale", 3840),
    ]
    for run_at, expected_status, expected_stale in checkpoints:
        current, count = runtime.cycle(current, Reference(replan_io), run_at, generation=str(gen))
        gen += 1
        assert count == 0
        lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
        committed = next(line for line in lines if line["event"] == "growth.checkpoint_committed")
        assert any(line["event"] == "growth.source_replanned" for line in lines)
        assert committed["replanned"] is True
        assert committed["billing_owner_status"] == expected_status
        assert committed["billing_directory_stale_seconds"] == expected_stale
        # Only the log line changes, never the persisted state.
        assert current["billing_owner_status"] == "current"
        assert replan_io.saved_states[-1]["billing_owner_status"] == "current"

    # Switched off, it reads no directory: one that has aged since is no fault, in a replan either.
    with monkeypatch.context() as off:
        off.setenv("GROWTH_BILLING_OWNERS_ENABLED", "false")
        current, _ = runtime.cycle(current, Reference(replan_io), t0 + dt.timedelta(minutes=109), generation=str(gen))
        lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
        committed = next(line for line in lines if line["event"] == "growth.checkpoint_committed")
        assert committed["replanned"] is True and committed["billing_owner_status"] == "disabled"
        assert "billing_directory_stale_seconds" not in committed
        assert current["billing_owner_status"] == "current"

    # Helper covers absent and unavailable-without-timestamps cleanly too.
    assert runtime._billing_directory_log({}, t0) == {}
    assert runtime._billing_directory_log({"billing_owner_status": "disabled"}, t0) == {
        "billing_owner_status": "disabled",
    }
    assert runtime._billing_directory_log({"billing_owner_status": "unavailable"}, t0) == {
        "billing_owner_status": "unavailable",
    }


def test_the_notes_after_an_apply_name_every_absence_policy() -> None:
    section = (ROOT / "infra" / "README.md").read_text(encoding="utf-8").split("\n## After an apply\n")[1].split("\n## ")[0]
    absent = set()
    for path in (ROOT / "infra").glob("*.tf"):
        for policy in re.finditer(r'^resource "google_monitoring_alert_policy" "(\w+)" \{\n(.*?)^\}', path.read_text(encoding="utf-8"), re.M | re.S):
            if re.search(r"^\s*condition_absent \{", policy[2], re.M):
                absent.add(policy[1])
    assert absent == set(re.findall(r"^- `google_monitoring_alert_policy\.(\w+)`", section, re.M)) >= {"growth_export_stopped"}


# What each mail names, for whoever looks into it: what the worker's lines have.
NAMED = {
    "growth_export_stopped": {"growth.sync_failed", "failed_at", "growth.source_replanned"},
    "growth_export_near_limit": {
        "max_limit_pct", "limiting_resource", "failed_at",
        "growth.sync_failed", "growth.gateway_collection_failed", "growth.billing_directory_failed",
        "state_bytes", "compressed_bytes", "events", "usage", "hashes", "gateway_milestones", "gateway_audits", "billing_owners",
    },
    "growth_export_gateway_stalled": {"gateway_lag_seconds", "growth.gateway_collection_failed", "failed_at"},
    "growth_export_directory_stale": {
        "billing_owner_status", "billing_directory_stale_seconds", "growth.billing_directory_failed", "failed_at"},
}
# And the parts of the runbook, by their titles.
PARTS = {
    "growth_export_near_limit": {"Growth capacity"},
    "growth_export_gateway_stalled": {"Growth capacity", "Gateway Attempt Recovery"},
    "growth_export_directory_stale": {"Growth capacity"},
}
BOOK = "docs/marketing/axiom-growth-refresh.md"


@pytest.mark.parametrize("name", NAMED)
def test_each_is_mailed_and_names_the_lines_and_the_runbook(name: str) -> None:
    policy = _policy(name)
    assert policy.get("notification_channels") == ["data.google_monitoring_notification_channel.security_alerts.name"]
    assert _given(policy).get("enabled", True) is True
    text = _only(policy, "documentation").get("content")
    assert BOOK in text
    assert {word for word in NAMED[name] if re.search(rf"(?<![\w.]){re.escape(word)}(?!\w)", text) is None} == set()
    titles = set(re.findall(r"^#+ (.+)$", (ROOT / BOOK).read_text(encoding="utf-8"), re.M))
    assert {part for part in PARTS.get(name, ()) if part not in text or part not in titles} == set()


def test_these_are_all_the_alerts() -> None:
    of = terraform_text.read((ROOT / "infra" / "growth_export_alerts.tf").read_text(encoding="utf-8"))
    assert {names[2] for names, _ in of.blocks if names[1:2] == ("google_monitoring_alert_policy",)} == NAMED.keys()
