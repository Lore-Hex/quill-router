"""The growth export's two alerts (infra/growth_export_alerts.tf), held against
the line that the worker writes when it has saved its state. The export stopped
for most of a day twice, on December 8 and 24, 2026, and nothing said so."""

import json
import re
from pathlib import Path

import pytest

from scripts.axiom_growth import runtime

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
    return {term[1]: term[2] for term in terms if term is not None}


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
        "jsonPayload.event": line["event"],
    }
    # The run's lease is saved the same way, and is no export.
    assert _saved(monkeypatch, capsys, "lock.json.gz", 85) == []


@pytest.mark.parametrize("events, mailed", [(84, False), (85, True), (100, True)])
def test_near_a_limit_is_85_percent_of_the_nearest(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], events: int, mailed: bool,
) -> None:
    policy = _resource("google_monitoring_alert_policy", "growth_export_near_limit")
    limit = re.search(r'filter = "\$\{local\.growth_export_committed_filter\} AND jsonPayload\.(\w+)>=(\d+)"', policy)
    assert limit is not None
    [line] = _saved(monkeypatch, capsys, "state.json.gz", events)
    assert (line[limit[1]] >= int(limit[2])) is mailed
    assert re.search(r'notification_rate_limit \{\s*period = "86400s"\s*\}', policy)


def test_stopped_is_an_hour_without_a_saved_state() -> None:
    metric = _resource("google_logging_metric", "growth_checkpoint_committed")
    assert re.search(r"^  filter\s+= local\.growth_export_committed_filter$", metric, re.M)
    policy = _resource("google_monitoring_alert_policy", "growth_export_stopped")
    assert policy.count("condition_") == 1 and "condition_absent {" in policy
    assert "user/${google_logging_metric.growth_checkpoint_committed.name}" in policy
    assert re.search(r'^\s+duration\s*= "3600s"$', policy, re.M)
    # No data is the stop itself: it must not close the incident.
    assert re.search(r'^\s+auto_close = "604800s"$', policy, re.M)
    section = (ROOT / "infra" / "README.md").read_text(encoding="utf-8").split("\n## After an apply\n")[1].split("\n## ")[0]
    assert "`growth_checkpoint_committed`" in section


@pytest.mark.parametrize("name", ["growth_export_stopped", "growth_export_near_limit"])
def test_both_are_mailed_and_name_the_runbook(name: str) -> None:
    policy = _resource("google_monitoring_alert_policy", name)
    assert "notification_channels = [data.google_monitoring_notification_channel.security_alerts.name]" in policy
    assert "enabled" not in policy
    assert "docs/marketing/axiom-growth-refresh.md" in policy
