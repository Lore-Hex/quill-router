"""The policy on the record comparer's silence (infra/fastpath_alerts.tf),
held to the line the Go code writes, to how often it writes one, and to the
release the nodes are pinned to (docs/design/fast-admission-terminals.md
section 8, step 7)."""

from __future__ import annotations

import re
from pathlib import Path

from tests.test_fastpath_p1 import _source_at

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_ON = re.compile(r"^\t\tCompareRecords: true,$", re.M)
ON = re.compile(r"^\s*fastpath_record_compare\s*=\s*(\w+)$", re.M)


def _read(*parts: str) -> str:
    return ROOT.joinpath(*parts).read_text(encoding="utf-8")


def _block(tf: str, kind: str, name: str) -> str:
    start = tf.index(f'resource "{kind}" "{name}" {{')
    end = tf.find("\n}\n", start)
    assert end > start
    return tf[start:end]


def test_the_policy_counts_the_line_the_comparer_writes() -> None:
    tf = _read("infra", "fastpath_alerts.tf")
    compare = _read("fastpath", "internal", "auditor", "compare.go")
    line = re.search(r'^const CompareSummaryLine = "([^"]*)"', compare, re.M)
    assert line
    prefix = line.group(1)[: line.group(1).index("%")]
    assert prefix == "fastpath record compare: window_start="
    # One place writes it, as a window's reading ends, however it ends.
    assert compare.count("logf(CompareSummaryLine,") == 1
    found = re.search(r'fastpath_record_compare_filter = join\(" AND ", \[\n(.*?)\n\s+\]\)', tf, re.S)
    assert found
    assert [part.strip().rstrip(",") for part in found.group(1).splitlines()] == [
        '"logName=\\"projects/${local.gcp_project_id}/logs/fastpath_journal\\""',
        f'"jsonPayload.MESSAGE:\\"{prefix}\\""',
    ]
    metric = _block(tf, "google_logging_metric", "fastpath_record_compare_window")
    assert "filter      = local.fastpath_record_compare_filter" in metric
    assert 'metric_kind = "DELTA"' in metric and 'value_type  = "INT64"' in metric
    assert prefix in _read("docs", "runbooks", "fastpath-alerts.md")


def test_the_policy_fires_before_a_window_is_missed() -> None:
    """Summed over the nodes, so the key moving is not an absence. Silent for
    longer than a few windows take, and for less than the hour a node that
    takes the key reads back."""
    policy = _block(_read("infra", "fastpath_alerts.tf"), "google_monitoring_alert_policy", "fastpath_record_compare_absent")
    assert policy.count("conditions {") == 1 and policy.count("condition_absent {") == 1
    assert (
        '"metric.type = \\"logging.googleapis.com/user/${google_logging_metric.fastpath_record_compare_window.name}\\""'
        in policy
    )
    assert re.search(r'^\s+per_series_aligner\s+= "ALIGN_SUM"$', policy, re.M)
    assert re.search(r'^\s+cross_series_reducer\s+= "REDUCE_SUM"$', policy, re.M)
    assert "group_by_fields" not in policy
    (silent,) = re.findall(r'^\s+duration = "(\d+)s"$', policy, re.M)
    (alignment,) = re.findall(r'^\s+alignment_period\s+= "(\d+)s"$', policy, re.M)
    assert re.search(
        r"Compare: auditor\.CompareConfig\{Window: 10 \* time\.Minute, Delay: 10 \* time\.Minute, Check: time\.Minute,\n"
        r"\s+Lookback: time\.Hour,", _read("fastpath", "internal", "service", "service.go"))
    window, check, lookback = 10 * 60, 60, 60 * 60
    # A line comes at most a window and a check after the one before, plus as
    # long as the window takes to read, which is under a window while the
    # comparer keeps up.
    assert 2 * window + check + int(alignment) < int(silent) < lookback
    display = "TR Fast path: record comparer, no window read"
    runbook = _read("docs", "runbooks", "fastpath-alerts.md")
    assert f'display_name = "{display}"' in policy
    assert f"**{display}**" in runbook and "\n## The record comparer\n" in runbook
    # An absence is only of a series that has had a point, so the pin that
    # turns the policy on is followed by a look for the first one.
    deploy = _read("docs", "runbooks", "fastpath-deploy.md")
    turning_on = deploy[deploy.index("\n## Turning the record comparer on\n") :]
    turning_on = turning_on[: turning_on.index("\n## ", 4)]
    assert "**Gate: a line from the owner, counted after the policy was changed.**" in turning_on
    assert "logging.googleapis.com/user/fastpath_record_compare_window" in turning_on and display in turning_on
    assert 'severity     = "ERROR"' in policy
    assert "notification_channels = local.fastpath_alert_channels" in policy


def test_the_policy_is_on_exactly_when_the_pinned_release_compares() -> None:
    """An older release writes no such line, and its silence would page."""
    policy = _block(_read("infra", "fastpath_alerts.tf"), "google_monitoring_alert_policy", "fastpath_record_compare_absent")
    assert re.search(r"^\s+enabled\s+= local\.fastpath_record_compare$", policy, re.M)
    tf = _read("infra", "fastpath.tf")
    (on,) = ON.findall(tf)
    pinned = re.search(r'fastpath_release\s*=\s*"([0-9a-f]{40})"', tf)
    assert pinned
    compares = DEFAULT_ON.search(_source_at(pinned.group(1), "fastpath/internal/service/service.go"))
    assert on == ("true" if compares else "false")
    # This tree's own release does.
    assert DEFAULT_ON.search(_read("fastpath", "internal", "service", "service.go"))
