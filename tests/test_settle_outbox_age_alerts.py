"""The lines the health publisher writes for overdue pending outbox rows and
inconclusive publications, held to the metrics and policy that watch them
(infra/settle_outbox_age_alerts.tf): each filter is rendered from the Terraform
file and evaluated with the repository's Cloud Logging query evaluator against
the lines the publisher writes, rendered by the formatter Cloud Run's
textPayload carries, on an API service and behind the settle drain worker's
output boundary, as well as negative entries. Also verifies dead rows do not
emit either counter, losing/stale publications emit neither, logging failures
do not fail publication, and the runbook names the policy and bounded lookup."""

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
from tests.test_logging_sampling import matches as log_filter_matches
from tests.test_logging_sampling import run_line
from tests.test_settle_outbox_drain import _bare_authorization, _outbox, _row
from trusted_router import storage_gcp_async_admission as admission
from trusted_router.main import _ApplicationConsoleFormatter
from trusted_router.services import settle_drain_observability

ROOT = Path(__file__).resolve().parents[1]
TERRAFORM = ROOT / "infra" / "settle_outbox_age_alerts.tf"
VARIABLES = ROOT / "infra" / "variables.tf"
RUNBOOK = ROOT / "docs" / "runbook.md"
ADMISSION_LOGGER = "trusted_router.storage_gcp_async_admission"


def _uncommented(text: str) -> str:
    return re.sub(r"^\s*#.*$", "", text, flags=re.MULTILINE)


def _hcl_string(literal: str) -> str:
    return re.sub(r"\\(.)", r"\1", literal)


def _line_defs() -> dict[str, dict[str, str]]:
    tf = _uncommented(TERRAFORM.read_text(encoding="utf-8"))
    found = re.findall(
        r'\n    (\w+) = \{\n      metric += "([^"]+)"\n      api_tail += "([^"]+)"',
        tf,
    )
    assert [kind for kind, _metric, _tail in found] == ["overdue", "inconclusive"], found
    return {kind: {"metric": metric, "api_tail": api_tail} for kind, metric, api_tail in found}


def _payloads() -> dict[str, str]:
    """Each kind's rendered log prefix, derived from the Terraform metric names."""
    return {
        kind: f"WARNING {ADMISSION_LOGGER} metric={spec['metric']} "
        for kind, spec in _line_defs().items()
    }


def _services() -> list[str]:
    tf = _uncommented(TERRAFORM.read_text(encoding="utf-8"))
    block = re.search(r"^  settle_outbox_age_services = \[\n(.*?)^  \]$", tf, re.MULTILINE | re.DOTALL)
    assert block is not None, "local.settle_outbox_age_services not found"
    return [_hcl_string(item) for item in re.findall(r'^\s*"((?:[^"\\]|\\.)*)",$', block.group(1), re.MULTILINE)]


def _rendered_filters() -> dict[str, str]:
    """Render local.settle_outbox_age_filters directly from the Terraform source."""
    tf = _uncommented(TERRAFORM.read_text(encoding="utf-8"))
    vars_tf = _uncommented(VARIABLES.read_text(encoding="utf-8"))
    project_match = re.search(r'^\s*gcp_project_id\s*=\s*"([^"]+)"$', vars_tf, re.MULTILINE)
    assert project_match is not None, "local.gcp_project_id not found"
    project_id = project_match.group(1)
    worker_tail_match = re.search(
        r'^  settle_outbox_age_worker_tail = "((?:[^"\\]|\\.)*)"$',
        tf,
        re.MULTILINE,
    )
    assert worker_tail_match is not None, "local.settle_outbox_age_worker_tail not found"
    worker_tail = _hcl_string(worker_tail_match.group(1))
    block = re.search(
        r'^  settle_outbox_age_filters = \{\n'
        r'    for kind, line in local\.settle_outbox_age_lines : kind => join\(" AND ", \[\n'
        r'(.*?)'
        r'^    \]\)\n'
        r'^  \}$',
        tf,
        re.MULTILINE | re.DOTALL,
    )
    assert block is not None, "local.settle_outbox_age_filters block not found"
    terms = [
        _hcl_string(term)
        for term in re.findall(r'^\s*"((?:[^"\\]|\\.)*)",$', block.group(1), re.MULTILINE)
    ]
    assert terms, "no filter terms parsed"
    template = " AND ".join(terms)
    out: dict[str, str] = {}
    for kind, spec in _line_defs().items():
        rendered = (
            template
            .replace("${local.gcp_project_id}", project_id)
            .replace("${local.settle_outbox_age_worker_tail}", worker_tail)
            .replace("${line.metric}", spec["metric"])
            .replace("${line.api_tail}", spec["api_tail"])
        )
        assert "${" not in rendered, rendered
        out[kind] = rendered
    return out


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
    flt = _rendered_filters()["overdue"]
    assert admission.logger.name == ADMISSION_LOGGER
    admission._emit_unresolved_age_metric(75.0, inconclusive=False, backlog_count=3)
    assert rendered.lines == [payload + "oldest_seconds=75 backlog=3"]
    assert rendered.records[0].levelno == logging.WARNING
    assert rendered.records[0].metric == admission.UNRESOLVED_OVERDUE_METRIC  # type: ignore[attr-defined]
    api_line = rendered.lines[0]
    assert log_filter_matches(flt, run_line(api_line, log="stderr", service="trusted-router"))
    assert log_filter_matches(
        flt,
        run_line(payload + "oldest_seconds=3600 backlog=0", log="stderr", service="trusted-router"),
    )
    assert not log_filter_matches(flt, run_line(api_line, log="stdout", service="trusted-router"))
    assert not log_filter_matches(flt, run_line(api_line, log="stderr", service="unrelated-service"))
    # Crossed service/formatter pair: unsanitized API line must not match on the worker service.
    assert not log_filter_matches(flt, run_line(api_line, log="stderr", service="trusted-router-settle-drain"))
    # A longer name, another level, another logger, or the debug summary does not match.
    for bad in (
        f"WARNING {ADMISSION_LOGGER} metric={admission.UNRESOLVED_OVERDUE_METRIC}_x oldest_seconds=75 backlog=3",
        f"INFO {ADMISSION_LOGGER} metric={admission.UNRESOLVED_OVERDUE_METRIC} oldest_seconds=75 backlog=3",
        f"INFO trusted_router.other saw: {api_line}",
        f"WARNING trusted_router.other metric={admission.UNRESOLVED_OVERDUE_METRIC} oldest_seconds=75 backlog=3",
        f"WARNING trusted_routerXstorage_gcp_async_admission metric={admission.UNRESOLVED_OVERDUE_METRIC} oldest_seconds=75 backlog=3",
        f"DEBUG {ADMISSION_LOGGER} async_drain.health {{}}",
        api_line.lower(),
        api_line.upper(),
        api_line + " extra=1",
        api_line + " ",
        api_line + "\ntrailing",
        " " + api_line,
        payload + "oldest_seconds=-1 backlog=3",
        payload + "oldest_seconds=75 backlog=abc",
        payload + "oldest_seconds=75 backlog=3.0",
        payload + f"logger={ADMISSION_LOGGER} level=WARNING exception_class=RuntimeError",
    ):
        assert not log_filter_matches(flt, run_line(bad, log="stderr", service="trusted-router")), bad
    assert not log_filter_matches(
        flt,
        run_line(
            payload + f"logger={ADMISSION_LOGGER} level=WARNING exception_class=RuntimeError",
            log="stderr",
            service="trusted-router-settle-drain",
        ),
    )


def test_the_inconclusive_line_is_counted_and_the_alert_does_not_match_it(rendered: _Rendered) -> None:
    payloads = _payloads()
    filters = _rendered_filters()
    admission._emit_unresolved_age_metric(None, inconclusive=True, backlog_count=2)
    assert rendered.lines == [payloads["inconclusive"] + "backlog=2"]
    inc_line = rendered.lines[0]
    assert log_filter_matches(filters["inconclusive"], run_line(inc_line, log="stderr", service="trusted-router"))
    assert not log_filter_matches(filters["overdue"], run_line(inc_line, log="stderr", service="trusted-router"))
    assert not log_filter_matches(
        filters["inconclusive"], run_line(inc_line, log="stderr", service="trusted-router-settle-drain")
    )
    overdue_line = payloads["overdue"] + "oldest_seconds=75 backlog=2"
    assert not log_filter_matches(filters["inconclusive"], run_line(overdue_line, log="stderr", service="trusted-router"))
    for bad in (
        inc_line.lower(),
        f"INFO trusted_router.other {inc_line}",
        inc_line + " extra=1",
        payloads["inconclusive"] + "backlog=x",
        f"WARNING {ADMISSION_LOGGER} metric={admission.UNRESOLVED_INCONCLUSIVE_METRIC}_x backlog=2",
    ):
        assert not log_filter_matches(filters["inconclusive"], run_line(bad, log="stderr", service="trusted-router")), bad


@pytest.mark.parametrize(
    ("kind", "other_kind", "metric", "oldest", "inconclusive"),
    [
        ("overdue", "inconclusive", admission.UNRESOLVED_OVERDUE_METRIC, 75.0, False),
        ("inconclusive", "overdue", admission.UNRESOLVED_INCONCLUSIVE_METRIC, None, True),
    ],
)
def test_the_settle_drain_workers_boundary_keeps_the_counter(
    rendered: _Rendered, kind: str, other_kind: str, metric: str, oldest: float | None, inconclusive: bool
) -> None:
    filters = _rendered_filters()
    assert metric in settle_drain_observability._COUNTED_METRICS
    remove = settle_drain_observability.install_logging()
    try:
        admission._emit_unresolved_age_metric(oldest, inconclusive=inconclusive, backlog_count=4)
    finally:
        remove()
    tail = f"logger={ADMISSION_LOGGER} level=WARNING exception_class=none"
    worker_line = _payloads()[kind] + tail
    assert rendered.lines == [worker_line]
    assert log_filter_matches(filters[kind], run_line(worker_line, log="stderr", service="trusted-router-settle-drain"))
    assert not log_filter_matches(filters[other_kind], run_line(worker_line, log="stderr", service="trusted-router-settle-drain"))
    # Crossed service/formatter pair: scrubbed worker line must not match on the API service.
    assert not log_filter_matches(filters[kind], run_line(worker_line, log="stderr", service="trusted-router"))
    assert not log_filter_matches(
        filters[kind],
        run_line(
            _payloads()[kind] + f"logger={ADMISSION_LOGGER} level=WARNING exception_class=RuntimeError",
            log="stderr",
            service="trusted-router-settle-drain",
        ),
    )
    # Reject unrelated services, stdout, wrong resource type, case drift, and arbitrary tails.
    for service in ("unrelated-service", "trusted-router-public", "trusted-router-pool-rounds", "trusted-router-internal"):
        assert not log_filter_matches(filters[kind], run_line(worker_line, log="stderr", service=service)), service
    for service in ("trusted-router", "trusted-router-settle-drain"):
        assert not log_filter_matches(filters[kind], run_line(worker_line, log="stdout", service=service)), service
    assert not log_filter_matches(
        filters[kind],
        {
            "logName": "projects/quill-cloud-proxy/logs/run.googleapis.com%2Fstderr",
            "resource": {"type": "cloud_run_job", "labels": {"service_name": "trusted-router-settle-drain"}},
            "textPayload": worker_line,
        },
    )
    assert not log_filter_matches(
        filters[kind], run_line(worker_line + " extra=1", log="stderr", service="trusted-router-settle-drain")
    )
    assert not log_filter_matches(
        filters[kind], run_line(worker_line.lower(), log="stderr", service="trusted-router-settle-drain")
    )


def test_publish_health_emits_overdue_and_inconclusive_lines_without_identifiers(
    rendered: _Rendered, monkeypatch: pytest.MonkeyPatch
) -> None:
    payloads = _payloads()
    db_overdue = _seed_row(age_seconds=125.0, status="pending", monkeypatch=monkeypatch)
    admission.publish_health(db_overdue)
    metric_lines = [line for line in rendered.lines if "metric=settle_outbox_unresolved_" in line]
    assert metric_lines == [payloads["overdue"] + "oldest_seconds=125 backlog=1"]
    assert "private-auth-id" not in "\n".join(rendered.lines)
    assert "private-workspace-id" not in "\n".join(rendered.lines)

    rendered.lines.clear()
    db_mid = _seed_row(age_seconds=90.0, status="pending", monkeypatch=monkeypatch)
    admission.publish_health(db_mid)
    metric_lines = [line for line in rendered.lines if "metric=settle_outbox_unresolved_" in line]
    assert metric_lines == [payloads["inconclusive"] + "backlog=1"]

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
    db_stale = _seed_row(age_seconds=125.0, status="pending", monkeypatch=monkeypatch)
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
    db = _seed_row(age_seconds=125.0, status="pending", monkeypatch=monkeypatch)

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
    assert "textPayload:" not in _uncommented(tf)
    worker_script = (ROOT / "scripts" / "deploy" / "settle_drain_worker.sh").read_text(encoding="utf-8")
    deploy_lib = (ROOT / "scripts" / "deploy" / "_lib.sh").read_text(encoding="utf-8")
    assert "WORKER_SERVICE=trusted-router-settle-drain" in worker_script
    assert 'SERVICE="${SERVICE:-trusted-router}"' in deploy_lib
    assert _services() == ["trusted-router", "trusted-router-settle-drain"]
    for kind, flt in _rendered_filters().items():
        assert 'logName="projects/quill-cloud-proxy/logs/run.googleapis.com%2Fstderr"' in flt, kind
        assert 'resource.labels.service_name=(' not in flt, kind
        assert sorted(re.findall(r'resource\.labels\.service_name="([^"]+)"', flt)) == _services(), kind
        assert '((resource.labels.service_name="trusted-router" AND textPayload=~"^WARNING ' in flt, kind
        assert ') OR (resource.labels.service_name="trusted-router-settle-drain" AND textPayload=~"^WARNING ' in flt, kind
        assert flt.endswith('$"))'), kind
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
    assert "121 s" in section
    assert "condition_matched_log" in section
    assert "1.5 s" in section
    assert "ALERT_GRACE_ROW_LIMIT" not in runbook
    assert "ALERT_LEASED_WAIT_ROW_LIMIT" not in runbook
    design = (ROOT / "docs" / "design" / "async-settle-outbox-v1.md").read_text(encoding="utf-8")
    assert "121 s" in design
    assert "ALERT_GRACE_ROW_LIMIT" not in design
    assert "ALERT_LEASED_WAIT_ROW_LIMIT" not in design
