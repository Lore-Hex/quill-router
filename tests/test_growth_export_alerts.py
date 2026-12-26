"""The growth export's two alerts (infra/growth_export_alerts.tf), held against
the line that the worker writes when it has saved its state. The export stopped
for most of a day twice, on December 8 and 24, 2026, and nothing said so."""

import datetime as dt
import json
import re
from pathlib import Path

import pytest

from scripts.axiom_growth import checkpoint_index, gateway_attempts, runtime
from tests.test_axiom_growth_worker import NOW, FakeIO, cycle, event, state
from tests.test_growth_completion import audit

ROOT = Path(__file__).resolve().parents[1]
TF = re.sub(r"^\s*#.*$", "", (ROOT / "infra" / "growth_export_alerts.tf").read_text(encoding="utf-8"), flags=re.M)


def _resource(kind: str, name: str) -> str:
    match = re.search(rf'^resource "{kind}" "{name}" \{{\n(.*?)^\}}', TF, re.M | re.S)
    assert match is not None, f"{kind}.{name} is not declared"
    return match[1]


def _committed_terms() -> dict[str, str]:
    """The log filter's terms, field to value."""
    block = re.search(r'growth_export_committed_filter = join\(" AND ", \[\n(.*?)^  \]\)$', TF, re.M | re.S)
    assert block is not None
    terms = [re.fullmatch(r'\s*"([\w.]+)=\\"([^"\\]+)\\"",', line) for line in block[1].splitlines()]
    assert all(terms), block[1]
    fields = {term[1]: term[2] for term in terms if term is not None}
    assert len(fields) == len(terms), "a field twice matches nothing"
    return fields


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
    assert _committed_terms() == {
        "resource.type": "cloud_run_job",
        "resource.labels.job_name": "trusted-router-growth-sync",
        "resource.labels.location": "us-central1",
        "jsonPayload.event": line["event"],
    }
    # The run's lease is saved the same way, and is no export.
    assert _saved(monkeypatch, capsys, "lock.json.gz", 85) == []


@pytest.mark.parametrize("events, mailed", [(84, False), (85, True), (100, True)])
def test_near_a_limit_is_85_percent_of_the_nearest(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], events: int, mailed: bool,
) -> None:
    policy = _resource("google_monitoring_alert_policy", "growth_export_near_limit")
    limit = re.search(r'filter = "\$\{local\.growth_export_committed_filter\} AND jsonPayload\.max_limit_pct>=(\d+)"', policy)
    assert limit is not None
    [line] = _saved(monkeypatch, capsys, "state.json.gz", events)
    assert (line["max_limit_pct"] >= int(limit[1])) is mailed
    assert re.search(r'notification_rate_limit \{\s*period = "86400s"\s*\}', policy)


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
) -> dict:
    worker = object.__new__(runtime.Sources)
    worker._prepared = None
    worker.compact_index = False
    monkeypatch.setattr(worker, "write_wire", lambda *_: "2", raising=False)
    worker.save("state.json.gz", checkpoint, "1")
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
    policy = _resource("google_monitoring_alert_policy", "growth_export_gateway_stalled")
    threshold = re.search(
        r'filter = "\$\{local\.growth_export_committed_filter\} AND jsonPayload\.gateway_lag_seconds>=(\d+)"',
        policy,
    )
    assert threshold is not None and int(threshold[1]) == 3600
    assert re.search(r'notification_rate_limit \{\s*period = "86400s"\s*\}', policy)
    assert re.search(r'^\s+auto_close = "86400s"$', policy, re.M)
    monkeypatch.setenv("GROWTH_GATEWAY_ATTEMPTS_ENABLED", enabled)
    watermark = dt.datetime(2026, 12, 24, 5, 0, 0, tzinfo=dt.UTC)
    logged = _save_state(monkeypatch, capsys, {
        "events": [], "daily": [], "hashes": {},
        "watermark": watermark.isoformat(),
        "gateway_watermark": (watermark - dt.timedelta(seconds=lag_seconds)).isoformat(),
    })
    if enabled == "true":
        assert logged["gateway_lag_seconds"] == lag_seconds
        assert (logged["gateway_lag_seconds"] >= int(threshold[1])) is mailed
    else:
        assert "gateway_lag_seconds" not in logged
        assert not mailed


@pytest.mark.parametrize(
    ("status", "stale_seconds", "use_read_at", "mailed"),
    [
        ("current", 0, True, False),
        ("disabled", 7200, True, False),
        ("stale", 300, True, False),
        ("stale", 3599, True, False),
        ("stale", 3600, True, True),
        ("stale", 3600, False, True),
        ("unavailable", 3600, True, True),
    ],
)
def test_directory_stale_alert_fires_after_an_hour_and_not_when_current_or_disabled(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    status: str, stale_seconds: int, use_read_at: bool, mailed: bool,
) -> None:
    policy = _resource("google_monitoring_alert_policy", "growth_export_directory_stale")
    match = re.search(
        r'filter = "\$\{local\.growth_export_committed_filter\} AND '
        r'\(jsonPayload\.billing_owner_status=\\"stale\\" OR jsonPayload\.billing_owner_status=\\"unavailable\\"\) '
        r'AND jsonPayload\.billing_directory_stale_seconds>=(\d+)"',
        policy,
    )
    assert match is not None and int(match[1]) == 3600
    assert re.search(r'notification_rate_limit \{\s*period = "86400s"\s*\}', policy)
    assert re.search(r'^\s+auto_close = "86400s"$', policy, re.M)
    watermark = dt.datetime(2026, 12, 24, 5, 0, 0, tzinfo=dt.UTC)
    checkpoint: dict = {
        "events": [], "daily": [], "hashes": {},
        "watermark": watermark.isoformat(),
        "billing_owner_status": status,
    }
    if use_read_at:
        checkpoint["billing_directory_read_at"] = (watermark - dt.timedelta(seconds=stale_seconds)).isoformat()
    else:
        observed = watermark - runtime.MAX_BILLING_DIRECTORY_AGE - dt.timedelta(seconds=stale_seconds)
        checkpoint["billing_owners"] = [{"billing_owner_observed_at": observed.isoformat()}]
    logged = _save_state(monkeypatch, capsys, checkpoint)
    assert logged["billing_owner_status"] == status
    if status == "disabled":
        assert "billing_directory_stale_seconds" not in logged
        assert not mailed
    else:
        matched = (
            logged["billing_owner_status"] in {"stale", "unavailable"}
            and logged["billing_directory_stale_seconds"] >= int(match[1])
        )
        assert logged["billing_directory_stale_seconds"] == (0 if status == "current" else stale_seconds)
        assert matched is mailed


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

    # Run at t=NOW+60m so acquisition advances an hour ahead of the stuck gateway cursor.
    later = start + dt.timedelta(hours=1, minutes=1)
    updated, _ = cycle(checkpoint, Worker(incoming), later)
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    committed = next(line for line in lines if line["event"] == "growth.checkpoint_committed")
    assert updated["gateway_watermark"] == start.isoformat()
    assert committed["gateway_lag_seconds"] == 3600
    assert committed["limiting_resource"] == ("gateway_audits" if overflow == "audits" else "gateway_milestones")
    assert committed["max_limit_pct"] == (50.0 if overflow == "audits" else 100.0)


def test_stopped_is_an_hour_without_a_saved_state() -> None:
    metric = _resource("google_logging_metric", "growth_checkpoint_committed")
    assert re.search(r"^  filter\s+= local\.growth_export_committed_filter$", metric, re.M)
    policy = _resource("google_monitoring_alert_policy", "growth_export_stopped")
    condition = re.search(r"^    condition_absent \{\n(.*?)^    \}$", policy, re.M | re.S)
    assert condition is not None and policy.count("condition_") == 1
    assert " ".join(condition[1].split()) == (
        'filter = join(" AND ", [ "resource.type = \\"cloud_run_job\\"",'
        ' "metric.type = \\"logging.googleapis.com/user/${google_logging_metric.growth_checkpoint_committed.name}\\"", ])'
        ' duration = "3600s"'
        ' aggregations { alignment_period = "300s" per_series_aligner = "ALIGN_SUM" cross_series_reducer = "REDUCE_SUM" }'
        " trigger { count = 1 }"
    )
    # No data is the stop itself: it must not close the incident.
    assert re.search(r'^\s+auto_close = "604800s"$', policy, re.M)


def test_the_notes_after_an_apply_name_every_absence_policy() -> None:
    section = (ROOT / "infra" / "README.md").read_text(encoding="utf-8").split("\n## After an apply\n")[1].split("\n## ")[0]
    absent = set()
    for path in (ROOT / "infra").glob("*.tf"):
        for policy in re.finditer(r'^resource "google_monitoring_alert_policy" "(\w+)" \{\n(.*?)^\}', path.read_text(encoding="utf-8"), re.M | re.S):
            if re.search(r"^\s*condition_absent \{", policy[2], re.M):
                absent.add(policy[1])
    assert absent == set(re.findall(r"^- `google_monitoring_alert_policy\.(\w+)`", section, re.M)) >= {"growth_export_stopped"}


@pytest.mark.parametrize(
    "name",
    [
        "growth_export_stopped",
        "growth_export_near_limit",
        "growth_export_gateway_stalled",
        "growth_export_directory_stale",
    ],
)
def test_both_are_mailed_and_name_the_runbook(name: str) -> None:
    policy = _resource("google_monitoring_alert_policy", name)
    assert "notification_channels = [data.google_monitoring_notification_channel.security_alerts.name]" in policy
    assert "enabled" not in policy
    assert "docs/marketing/axiom-growth-refresh.md" in policy


def test_near_limit_text_names_limiting_resource_and_partial_collector_stops() -> None:
    policy = _resource("google_monitoring_alert_policy", "growth_export_near_limit")
    assert "limiting_resource" in policy
    assert "gateway_audits" in policy and "gateway_milestones" in policy and "billing_owners" in policy
