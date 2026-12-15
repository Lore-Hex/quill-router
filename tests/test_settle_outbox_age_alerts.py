"""The lines the health publisher writes for overdue pending outbox rows and
inconclusive publications, held to the metrics and policy that watch them
(infra/settle_outbox_age_alerts.tf): the filter's textPayload substring is read
from the Terraform and matched against the line the publisher writes, rendered
by the formatter Cloud Run's textPayload carries, on an API service and behind
the settle drain worker's output boundary. Also verifies dead rows do not emit
either counter, losing/stale publications emit neither, logging failures do not
fail publication, and the runbook names the policy and bounded lookup."""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
import time
from pathlib import Path
from typing import Any

import pytest

from tests.conformance import spanner_schema_source as schema
from tests.fakes.spanner import make_fake_store
from tests.test_settle_outbox_drain import _bare_authorization, _outbox, _row
from trusted_router import storage_gcp_async_admission as admission
from trusted_router.main import _ApplicationConsoleFormatter
from trusted_router.services import settle_drain_observability

ROOT = Path(__file__).resolve().parents[1]
TERRAFORM = ROOT / "infra" / "settle_outbox_age_alerts.tf"
RUNBOOK = ROOT / "docs" / "runbook.md"
ADMISSION_LOGGER = "trusted_router.storage_gcp_async_admission"


def _payloads() -> dict[str, str]:
    """Each kind's textPayload substring, as the Terraform carries it."""
    tf = TERRAFORM.read_text(encoding="utf-8")
    found = re.findall(r'\n    (\w+) = \{\n      payload += "([^"]+)"', tf)
    assert [kind for kind, _payload in found] == ["overdue", "inconclusive"], found
    return dict(found)


class _Rendered(logging.Handler):
    """The admission logger's lines, as the console handler renders them."""

    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []
        self.records: list[logging.LogRecord] = []
        self.setFormatter(_ApplicationConsoleFormatter("%(levelname)s %(name)s %(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)
        self.lines.append(self.format(record))


@pytest.fixture
def rendered() -> Any:
    handler = _Rendered()
    logger = logging.getLogger(ADMISSION_LOGGER)
    level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    try:
        yield handler
    finally:
        logger.setLevel(level)
        logger.removeHandler(handler)


def _seed_row(
    *,
    age_seconds: float | None = 75.0,
    status: str = "pending",
    last_error: str | None = "typed store unavailable",
    monkeypatch: pytest.MonkeyPatch,
) -> Any:
    store, db = make_fake_store()
    now = dt.datetime.now(dt.UTC)
    monkeypatch.setattr(time, "time", now.timestamp)
    auth = _bare_authorization("private-auth-id")
    auth.workspace_id = "private-workspace-id"
    _outbox(store).enqueue(_row(auth))
    created = (
        None
        if age_seconds is None
        else (now - dt.timedelta(seconds=age_seconds)).isoformat().replace("+00:00", "Z")
    )
    db.settle_outbox[(auth.id, "settle")].update(
        created_at=created,
        status=status,
        last_error=last_error,
        async_version=1,
    )
    return db


def test_the_filter_matches_the_overdue_line_and_no_other(rendered: _Rendered) -> None:
    payload = _payloads()["overdue"]
    assert admission.logger.name == ADMISSION_LOGGER
    admission._emit_unresolved_age_metric(75.0, inconclusive=False, backlog_count=3)
    assert rendered.lines == [payload + "oldest_seconds=75 backlog=3"]
    assert rendered.records[0].levelno == logging.WARNING
    assert rendered.records[0].metric == admission.UNRESOLVED_OVERDUE_METRIC  # type: ignore[attr-defined]
    # A longer name, another level, another logger, or the debug summary does not match.
    assert payload not in f"WARNING {ADMISSION_LOGGER} metric={admission.UNRESOLVED_OVERDUE_METRIC}_x oldest_seconds=75 backlog=3"
    assert payload not in f"INFO {ADMISSION_LOGGER} metric={admission.UNRESOLVED_OVERDUE_METRIC} oldest_seconds=75 backlog=3"
    assert payload not in f"WARNING trusted_router.other metric={admission.UNRESOLVED_OVERDUE_METRIC} oldest_seconds=75 backlog=3"
    assert payload not in f"DEBUG {ADMISSION_LOGGER} async_drain.health {{}}"


def test_the_inconclusive_line_is_counted_and_the_alert_does_not_match_it(rendered: _Rendered) -> None:
    payloads = _payloads()
    admission._emit_unresolved_age_metric(None, inconclusive=True, backlog_count=2)
    assert rendered.lines == [payloads["inconclusive"] + "backlog=2"]
    assert payloads["overdue"].lower() not in rendered.lines[0].lower()
    assert payloads["inconclusive"] not in payloads["overdue"] + "oldest_seconds=75 backlog=2"


@pytest.mark.parametrize(
    ("kind", "metric", "oldest", "inconclusive"),
    [
        ("overdue", admission.UNRESOLVED_OVERDUE_METRIC, 75.0, False),
        ("inconclusive", admission.UNRESOLVED_INCONCLUSIVE_METRIC, None, True),
    ],
)
def test_the_settle_drain_workers_boundary_keeps_the_counter(
    rendered: _Rendered, kind: str, metric: str, oldest: float | None, inconclusive: bool
) -> None:
    assert metric in settle_drain_observability._COUNTED_METRICS
    remove = settle_drain_observability.install_logging()
    try:
        admission._emit_unresolved_age_metric(oldest, inconclusive=inconclusive, backlog_count=4)
    finally:
        remove()
    tail = f"logger={ADMISSION_LOGGER} level=WARNING exception_class=none"
    assert rendered.lines == [_payloads()[kind] + tail]


def test_publish_health_emits_overdue_and_inconclusive_lines_without_identifiers(
    rendered: _Rendered, monkeypatch: pytest.MonkeyPatch
) -> None:
    payloads = _payloads()
    db_overdue = _seed_row(age_seconds=90.0, status="pending", monkeypatch=monkeypatch)
    admission.publish_health(db_overdue)
    metric_lines = [line for line in rendered.lines if "metric=settle_outbox_unresolved_" in line]
    assert metric_lines == [payloads["overdue"] + "oldest_seconds=90 backlog=1"]
    assert "private-auth-id" not in "\n".join(rendered.lines)
    assert "private-workspace-id" not in "\n".join(rendered.lines)

    rendered.lines.clear()
    db_inconclusive = _seed_row(age_seconds=None, status="pending", monkeypatch=monkeypatch)
    admission.publish_health(db_inconclusive)
    metric_lines = [line for line in rendered.lines if "metric=settle_outbox_unresolved_" in line]
    assert metric_lines == [payloads["inconclusive"] + "backlog=1"]
    assert "private-auth-id" not in "\n".join(rendered.lines)
    assert "private-workspace-id" not in "\n".join(rendered.lines)


def test_dead_rows_and_stale_publications_emit_neither_counter(
    rendered: _Rendered, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_dead = _seed_row(age_seconds=600.0, status="dead", monkeypatch=monkeypatch)
    value = admission.publish_health(db_dead)
    assert value["dead_count"] == 1
    assert [line for line in rendered.lines if "metric=settle_outbox_unresolved_" in line] == []

    rendered.lines.clear()
    db_stale = _seed_row(age_seconds=90.0, status="pending", monkeypatch=monkeypatch)
    admission.publish_health(db_stale)
    rendered.lines.clear()
    newer = {
        "v": 1, "authority": "local", "observed_at": time.time() + 100.0,
        "worker_heartbeat": time.time() + 100.0, "complete": True,
        "sample_count": 0, "backlog_count": 0, "frozen_micro": 0,
        "p50_age_seconds": 0.0, "p95_age_seconds": 0.0,
        "oldest_unresolved_age_seconds": 0.0, "dead_count": 0,
    }
    db_stale.rows[(admission.HEALTH_KIND, admission.HEALTH_ID)].body = json.dumps(newer)
    admission.publish_health(db_stale)
    assert [line for line in rendered.lines if "metric=settle_outbox_unresolved_" in line] == []


def test_a_logging_failure_does_not_fail_health_publication(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _seed_row(age_seconds=90.0, status="pending", monkeypatch=monkeypatch)

    class Raising(logging.Handler):
        def __init__(self) -> None:
            super().__init__(level=logging.WARNING)
            self.seen = 0

        def emit(self, record: logging.LogRecord) -> None:
            if admission.UNRESOLVED_OVERDUE_METRIC in record.getMessage():
                self.seen += 1
                raise OSError("the log pipe is gone")

    monkeypatch.setattr(logging, "raiseExceptions", True)
    handler = Raising()
    monkeypatch.setattr(
        logging.Handler, "handleError",
        lambda _self, _record: (_ for _ in ()).throw(OSError("handler failed")),
    )
    target = logging.getLogger(ADMISSION_LOGGER)
    target.addHandler(handler)
    try:
        value = admission.publish_health(db)
    finally:
        target.removeHandler(handler)

    assert handler.seen == 1
    assert admission.read_health(db) == value


def test_the_metric_and_the_policy_read_one_filter_and_notify_hourly() -> None:
    tf = TERRAFORM.read_text(encoding="utf-8")
    assert tf.count("filter      = local.settle_outbox_age_filters[each.key]") == 1
    assert tf.count("filter = local.settle_outbox_age_filters[each.key]") == 1
    assert '"resource.type=\\"cloud_run_revision\\""' in tf
    assert 'metric_kind = "DELTA"' in tf and 'value_type  = "INT64"' in tf
    assert "notification_channels = local.fastpath_alert_channels" in tf
    assert re.search(
        r'notification_rate_limit \{\n\s+period = each\.value\.period\n\s+\}\n\s+auto_close = "1800s"',
        tf,
    )
    assert re.findall(r'period   = "(\d+s)"', tf) == ["3600s"]
    assert re.findall(r'severity = "(\w+)"', tf) == ["WARNING"]
    metric, policy = tf.split('resource "google_monitoring_alert_policy" "settle_outbox_age" {\n')
    assert "  for_each = local.settle_outbox_age_lines\n" in metric
    assert policy.startswith(
        "  for_each = { for kind, line in local.settle_outbox_age_lines : kind => line if line.notify }\n"
    )
    assert re.findall(r"\n      notify += (\w+)", tf) == ["true", "false"]
    # The schema guard scans infra/ for DDL verbs and transport tokens, comments included.
    assert not schema.DDL_STATEMENT.search(tf)
    schema.assert_ddl_carriers_consumed(TERRAFORM, [], ROOT)


def test_the_runbook_names_the_policy_its_line_and_bounded_lookup() -> None:
    tf = TERRAFORM.read_text(encoding="utf-8")
    runbook = RUNBOOK.read_text(encoding="utf-8")
    title = re.findall(r'title    = "(TR Settle: [^"]+)"', tf)[0]
    assert f"Alert `{title}`" in runbook.replace("\n", " ")
    assert f"`{_payloads()['overdue']}`" in runbook
    assert '<a id="unresolved-settle-outbox-age-overdue"></a>' in runbook
    assert "Unresolved settle outbox age overdue" in tf
    section = runbook.split('<a id="unresolved-settle-outbox-age-overdue"></a>', 1)[1].split(
        "\nThe worker drains both", 1
    )[0]
    assert f"`metric={admission.UNRESOLVED_INCONCLUSIVE_METRIC}`" in section
    assert "settle_outbox_unresolved_inconclusive" in section
    assert "not notified" in section
    assert "sustained" in section
    assert "Dead rows do" in section
    assert "FORCE_INDEX=tr_settle_outbox_unresolved" in section
    assert "ORDER BY unresolved_at, authorization_id, intent_kind" in section
    assert "complete=True" in section
    assert "oldest_unresolved_age_seconds" in section
    assert "PRIORITY_LOW" in section
