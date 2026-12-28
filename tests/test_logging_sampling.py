"""Log sampling exclusions (infra/logging_sampling.tf).

The launcher's journald export carries enclave lines in jsonPayload.message
(lowercase). Field names are case-sensitive in Cloud Logging filters; a
filter that named only jsonPayload.MESSAGE matched nothing for weeks and kept
every success line. These tests pin that each enclave clause names both
spellings, that failures are never sampled, and the heartbeat sample rate.

Every exclusion is also evaluated against log entries shaped like the real
ones: the success lines it is meant to sample must match it (so the checker
is not vacuous), and no failure line, nor any line a log metric, alert or
deploy gate reads, may match any exclusion. The evaluator below implements
the part of the Logging query language these filters use; an exclusion that
needs more of it fails to parse here rather than passing unchecked. The same
evaluator reads the exclude_logs rule the fast path nodes' startup script
gives the Ops Agent, which drops the warnings one exclusion samples.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
TF = (ROOT / "infra/logging_sampling.tf").read_text()
ALERT_TF = (ROOT / "infra/boot_integrity_alert.tf").read_text()
PROJECT_LOGS = "projects/quill-cloud-proxy/logs/"


def _heredoc(text: str, start: int) -> str:
    body_start = text.index("<<-EOT", start) + len("<<-EOT")
    return text[body_start: text.index("EOT", body_start)]


def _filter(name: str) -> str:
    return _heredoc(TF, TF.index(f'resource "google_logging_project_exclusion" "{name}"'))


def _clauses(filter_text: str, field: str) -> list[str]:
    return re.findall(rf'jsonPayload\.{field}:"(enclave\.[a-z_]+) "', filter_text)


EXCLUSIONS = re.findall(r'resource "google_logging_project_exclusion" "([a-z0-9_]+)"', TF)


# --- A small evaluator for Cloud Logging filters -----------------------------
#
# Cloud Logging's precedence is NOT, then OR, then AND, so `a AND b OR c`
# means `a AND (b OR c)`, and terms side by side are joined by an implicit
# AND. Missing fields
# (https://cloud.google.com/logging/docs/view/logging-query-language#missing_fields):
# `field:*` is true only when the entry explicitly has the field, defaulted
# or not. A comparison on a missing field is false (so NOT of it is true),
# except on a LogEntry field with a default value, which compares as that
# default. severity always compares as DEFAULT when missing. For the other
# defaulted scalars the filters compare, every entry is evaluated both ways
# (missing compares false, and missing compares as the default), and an
# entry that must be kept may match in neither.

SEVERITY = {
    "DEFAULT": 0, "DEBUG": 100, "INFO": 200, "NOTICE": 300, "WARNING": 400,
    "ERROR": 500, "CRITICAL": 600, "ALERT": 700, "EMERGENCY": 800,
}
ALWAYS_DEFAULTED = {"severity": "DEFAULT"}
# The defaulted LogEntry scalars the filters compare, besides severity.
SCALAR_DEFAULTS = {"httpRequest.status": 0, "httpRequest.latency": "0s"}
_TOKEN = re.compile(r'\s*(?:(\()|(\))|(,)|(=~|!~|!=|<=|>=|=|<|>|:)|("(?:[^"\\]|\\.)*")|([A-Za-z0-9_.*%/+-]+))')


def _tokens(text: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    pos = 0
    text = text.strip()
    while pos < len(text):
        m = _TOKEN.match(text, pos)
        assert m and m.end() > pos, f"cannot parse filter at: {text[pos:pos + 40]!r}"
        pos = m.end()
        kinds = ("lp", "rp", "comma", "op", "str", "word")
        kind = next(k for k, g in zip(kinds, m.groups(), strict=True) if g is not None)
        value = m.group(kinds.index(kind) + 1)
        if kind == "str":
            value = re.sub(r"\\(.)", r"\1", value[1:-1])
        out.append((kind, value))
        while pos < len(text) and text[pos].isspace():
            pos += 1
    return out


class _Parser:
    def __init__(self, text: str) -> None:
        self.toks = _tokens(text)
        self.i = 0

    def peek(self) -> tuple[str, str] | None:
        return self.toks[self.i] if self.i < len(self.toks) else None

    def take(self) -> tuple[str, str]:
        tok = self.toks[self.i]
        self.i += 1
        return tok

    def parse(self) -> Any:
        node = self.and_expr()
        assert self.peek() is None, f"unparsed tail {self.toks[self.i:]}"
        return node

    def and_expr(self) -> Any:
        # Lowest precedence: explicit AND, or two terms side by side.
        nodes = [self.or_expr()]
        while self.peek() is not None and self.peek() != ("rp", ")"):
            if self.peek() == ("word", "AND"):
                self.take()
            nodes.append(self.or_expr())
        return ("and", nodes) if len(nodes) > 1 else nodes[0]

    def or_expr(self) -> Any:
        nodes = [self.unary()]
        while self.peek() == ("word", "OR"):
            self.take()
            nodes.append(self.unary())
        return ("or", nodes) if len(nodes) > 1 else nodes[0]

    def unary(self) -> Any:
        if self.peek() in (("word", "NOT"), ("word", "-")):
            self.take()
            return ("not", self.unary())
        if self.peek() == ("lp", "("):
            self.take()
            node = self.and_expr()
            assert self.take() == ("rp", ")")
            return node
        kind, word = self.take()
        assert kind == "word" and word not in ("AND", "OR"), f"expected a field, got {word!r}"
        if word == "sample":
            # sample(insertId, fraction): the worst case, as if the entry were
            # in the sampled-out share. A failure must not reach this clause.
            while self.take()[0] != "rp":
                pass
            return ("true",)
        kind, op = self.take()
        assert kind == "op", f"expected an operator after {word}, got {op!r}"
        if self.peek() == ("lp", "("):
            self.take()
            values = [self.take()[1]]
            while self.peek() == ("word", "OR"):
                self.take()
                values.append(self.take()[1])
            assert self.take() == ("rp", ")")
            return ("cmp", word, op, values)
        return ("cmp", word, op, [self.take()[1]])


_MISSING = object()


def _explicit(entry: dict[str, Any], path: str) -> Any:
    """The field's value if the entry explicitly has it, else _MISSING."""
    value: Any = entry
    for part in path.split("."):
        if not isinstance(value, dict) or part not in value or value[part] is None:
            return _MISSING
        value = value[part]
    return value


def _compared(entry: dict[str, Any], path: str, scalar_defaults: bool) -> Any:
    """The value a comparison sees: a missing defaulted field reads as its default."""
    value = _explicit(entry, path)
    if value is _MISSING and path in ALWAYS_DEFAULTED:
        return ALWAYS_DEFAULTED[path]
    if value is _MISSING and scalar_defaults and path in SCALAR_DEFAULTS:
        return SCALAR_DEFAULTS[path]
    return value


def _re2(pattern: str) -> str:
    # RE2's `$` matches only at the end of the text; Python's also matches
    # before a final newline, unless written \Z.
    return re.sub(r"(?<!\\)\$$", r"\\Z", pattern)


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        m = re.fullmatch(r"(-?[0-9.]+)s?", value)
        return float(m.group(1)) if m else None
    return None


def _compare(field: str, actual: Any, op: str, expected: str) -> bool:
    a: Any
    b: Any
    if actual is _MISSING:
        return False
    if field == "severity":
        a, b = SEVERITY[actual], SEVERITY[expected]
    elif op == ":":
        return expected.lower() in str(actual).lower()
    elif op in ("=~", "!~"):
        found = re.search(_re2(expected), str(actual)) is not None
        return found if op == "=~" else not found
    elif isinstance(actual, bool):
        a, b = actual, expected == "true"
        assert op in ("=", "!="), "booleans compare by equality only"
    elif _number(actual) is not None and _number(expected) is not None:
        a, b = _number(actual), _number(expected)
    else:
        a, b = str(actual), expected
    return {
        "=": a == b, "!=": a != b,
        "<": a < b, "<=": a <= b, ">": a > b, ">=": a >= b,
    }[op]


def _eval(node: Any, entry: dict[str, Any], scalar_defaults: bool) -> bool:
    kind = node[0]
    if kind == "true":
        return True
    if kind == "and":
        return all(_eval(n, entry, scalar_defaults) for n in node[1])
    if kind == "or":
        return any(_eval(n, entry, scalar_defaults) for n in node[1])
    if kind == "not":
        return not _eval(node[1], entry, scalar_defaults)
    _, field, op, values = node
    if op == ":" and values == ["*"]:
        # Presence: only a field the entry explicitly has, defaulted or not.
        return _explicit(entry, field) is not _MISSING
    actual = _compared(entry, field, scalar_defaults)
    return any(_compare(field, actual, op, v) for v in values)


def matches(filter_text: str, entry: dict[str, Any], scalar_defaults: bool = False) -> bool:
    return _eval(_Parser(filter_text).parse(), entry, scalar_defaults)


def matches_either_way(filter_text: str, entry: dict[str, Any]) -> bool:
    return matches(filter_text, entry) or matches(filter_text, entry, scalar_defaults=True)


# --- Log entries shaped like the real ones ----------------------------------

def lb(status: int | None, latency: str, details: str = "response_sent_by_backend",
       backend: str = "tr-fastpath-edge-backend", **payload: Any) -> dict[str, Any]:
    http: dict[str, Any] = {"latency": latency, "requestMethod": "POST"}
    if status is not None:
        http["status"] = status
    return {
        "logName": PROJECT_LOGS + "requests",
        "resource": {"type": "http_load_balancer", "labels": {"backend_service_name": backend}},
        "httpRequest": http,
        "jsonPayload": {"statusDetails": details, **payload},
        "severity": "INFO" if status is not None and status < 400 else "WARNING",
    }


TERMINAL_C1 = "trusted-router-control-terminal-c1-backend"
TERMINAL_C1_EXCLUSION = "sample_control_terminal_c1_lb_request_successes"
STATIC_SITE = "sample_static_site_request_noise"
EXCHANGE = "token-exchange-static"
PUBLIC = "trusted-router-public-backend"
# Cloud Armor's record on the public site's requests (cloud_armor.tf, public_edge),
# as the balancer logs it: ACCEPT on every request the policy passes to the
# backend, DENY from the host rule or from the per-source throttle.
ARMOR_ACCEPT = {
    "name": "trusted-router-public-edge", "priority": 1200, "configuredAction": "THROTTLE", "outcome": "ACCEPT",
    "rateLimitAction": {"key": "192.0.2.10", "outcome": "RATE_LIMIT_THRESHOLD_CONFORM"},
}
ARMOR_THROTTLED = {**ARMOR_ACCEPT, "outcome": "DENY",
                   "rateLimitAction": {"key": "192.0.2.10", "outcome": "RATE_LIMIT_THRESHOLD_EXCEED"}}
ARMOR_HOST_DENY = {"name": "trusted-router-public-edge", "priority": 900, "configuredAction": "DENY", "outcome": "DENY"}
ARMOR_PREVIEW = {"name": "trusted-router-public-edge", "priority": 1000, "configuredAction": "DENY", "outcome": "DENY"}


def site(status: int | None, latency: str, details: str = "response_sent_by_backend",
         backend: str = EXCHANGE, **payload: Any) -> dict[str, Any]:
    """A request to the public site or an exchange site, as the balancer logs it.

    A GET with a Cloud CDN lookup; INFO below 400 and when there is no status,
    WARNING for every status of 400 or more, 5xx included.
    """
    entry = lb(status, latency, details, backend, cacheId="IAD", **payload)
    entry["httpRequest"].update(requestMethod="GET", cacheLookup=True)
    if details.startswith("response_from_cache"):
        entry["httpRequest"]["cacheHit"] = True
    entry["severity"] = "WARNING" if status is not None and status >= 400 else "INFO"
    return entry


def integrity(event: str, severity: str = "NOTICE", **body: Any) -> dict[str, Any]:
    return {
        "logName": PROJECT_LOGS + "compute.googleapis.com%2Fshielded_vm_integrity",
        "resource": {"type": "gce_instance", "labels": {"instance_id": "1", "zone": "us-central1-b"}},
        "jsonPayload": {"bootCounter": "1", event: body},
        "severity": severity,
    }


def run_line(text: str, log: str = "stderr", service: str = "trusted-router") -> dict[str, Any]:
    return {
        "logName": PROJECT_LOGS + f"run.googleapis.com%2F{log}",
        "resource": {"type": "cloud_run_revision", "labels": {"service_name": service}},
        "textPayload": text,
    }


def access(status: str, path: str = "/internal/gateway/heartbeat", method: str = "POST",
           service: str = "trusted-router") -> dict[str, Any]:
    return run_line(f'INFO:     192.0.2.10:40312 - "{method} {path} HTTP/1.1" {status}', "stdout", service)


def run_request(status: int, latency: str, url: str) -> dict[str, Any]:
    return {
        "logName": PROJECT_LOGS + "run.googleapis.com%2Frequests",
        "resource": {"type": "cloud_run_revision", "labels": {"service_name": "trusted-router"}},
        "httpRequest": {"status": status, "latency": latency, "requestUrl": url},
    }


def launcher(message: str) -> dict[str, Any]:
    return {
        "logName": PROJECT_LOGS + "confidential-space-launcher",
        "resource": {"type": "gce_instance", "labels": {}},
        "jsonPayload": {"message": message},
    }


SERVICE_UNIT = "fastpath.service"
COLLECTOR_UNIT = "google-cloud-ops-agent-opentelemetry-collector.service"


def journal(message: str, unit: str = SERVICE_UNIT, severity: str = "INFO") -> dict[str, Any]:
    """A fast path node's journal line as Cloud Logging stores it (fastpath_journal).

    The node's agent (infra/fastpath_node_startup.sh.tftpl) moved the line's
    _SYSTEMD_UNIT into labels.unit; a line parse_json could not parse keeps
    its MESSAGE. journald records a unit's stdout at priority 6, INFO.
    """
    return {
        "logName": PROJECT_LOGS + "fastpath_journal",
        "resource": {"type": "gce_instance", "labels": {"instance_id": "1", "zone": "us-central1-a"}},
        "labels": {"compute.googleapis.com/resource_name": "tr-fastpath-1", "unit": unit},
        "jsonPayload": {"MESSAGE": message, "PRIORITY": "6", "_TRANSPORT": "stdout"},
        "severity": severity,
    }


def collector(level: str, caller: str, message: str, fields: str = "{}", severity: str = "INFO") -> dict[str, Any]:
    """A line of the agent's collector: its console log, tab separated."""
    return journal(f"2001-02-03T04:05:06.789Z\t{level}\t{caller}\t{message}\t{fields}", COLLECTOR_UNIT, severity)


PARSE_STATEMENT = (
    'set(log.cache[\\"__parsed_json\\"], ParseJSON(log.body[\\"MESSAGE\\"])) '
    'where (log.body != nil and log.body[\\"MESSAGE\\"] != nil)'
)


def parse_warning(error: str = "json: float unexpected end of JSON input", caller: str = "ottl@v1.4.1/parser.go:526",
                  level: str = "warn", statement: str = PARSE_STATEMENT, severity: str = "INFO") -> dict[str, Any]:
    """The collector's warning that a journal line's MESSAGE was not JSON."""
    fields = (
        '{"resource": {"service.name": "otelopscol"}, '
        '"otelcol.component.id": "transform/logs_fastpath_logging_fastpath__journal_0", '
        '"otelcol.component.kind": "processor", "otelcol.signal": "logs", '
        f'"error": "{error}", "statement": "{statement}"}}'
    )
    return collector(level, caller, "failed to execute statement", fields, severity)


def fastpath_alert(kind: str, subject: str) -> dict[str, Any]:
    """An alert the service writes as JSON at err priority; parsed, its labels are the entry's."""
    entry = journal("", severity="ERROR")
    entry["labels"]["fastpath_alert"] = kind
    entry["jsonPayload"] = {"message": f"{kind}: {subject}", "subject": subject, "PRIORITY": "3"}
    return entry


AGENT_WARNINGS = "sample_fastpath_agent_parse_warnings"
OTHER_STATEMENT = '{"error": "expected string", "statement": "set(attributes[\\"unit\\"], body[\\"_SYSTEMD_UNIT\\"])"}'

AUDITOR_SUMMARY_QUIET = journal(
    "2001/02/03 04:05:20 fastpath auditor: window_end=2001-02-03T04:05:00Z period_s=60 rounds=60 "
    "attempts=0 successes=0 failures=0 skipped=0 failure_classes=none stats_callbacks=0 "
    "stats_missing_callbacks=0 stats_nil=0 underestimates=0 late_attempts=0 late_total=0 "
    "in_flight=0 accepted_entries=0 committed_leases=0 refusals=0 malformed=0 pending_count=0 "
    "pending_bytes=0 oldest_delivery_age_ms=0 max_batch=0 max_batch_ms=0 max_round_ms=0 "
    "est_bytes_sum=0 est_bytes_max=0 est_mut_sum=0 est_mut_max=0 actual_mut_sum=0 "
    "actual_mut_max=0 shape_manifest_100=0 shape_charged_accounting=0 shape_return_heavy=0"
)
AUDITOR_SUMMARY_ACTIVE = journal(
    "2001/02/03 04:06:20 fastpath auditor: window_end=2001-02-03T04:06:00Z period_s=60 rounds=60 "
    "attempts=6 successes=1 failures=5 skipped=0 "
    "failure_classes=DeadlineExceeded:2,InvalidArgument:1,local:1,malformed:1 stats_callbacks=1 "
    "stats_missing_callbacks=0 stats_nil=0 underestimates=0 late_attempts=0 late_total=0 "
    "in_flight=0 accepted_entries=2 committed_leases=1 refusals=0 malformed=1 pending_count=0 "
    "pending_bytes=0 oldest_delivery_age_ms=0 max_batch=2 max_batch_ms=12 max_round_ms=15 "
    "est_bytes_sum=20000 est_bytes_max=20000 est_mut_sum=5000 est_mut_max=5000 actual_mut_sum=200 "
    "actual_mut_max=200 shape_manifest_100=0 shape_charged_accounting=1 shape_return_heavy=1"
)
COMMIT_BUDGET_ALERTS = [
    fastpath_alert("commit_too_large", "lease-1"),
    fastpath_alert("commit_mutation_underestimate", "lease=lease-1 committed=1 estimated=38 actual=40"),
    fastpath_alert("lease_quarantined", "lease=lease-1 code=pack_cell_limit"),
    fastpath_alert("commit_failures_repeated", "periods=3 classes=DeadlineExceeded:3"),
]

# The fast path journal's lines that the agent warning exclusion keeps, and
# that the agent's own rule on a node created from today's startup script
# ships (test_the_agent_drops_what_the_exclusion_samples_and_ships_the_rest).
# The counts and times are made up.
JOURNAL_KEPT = [
    # The service's lines that are not JSON, each the cause of one warning.
    journal("2001/02/03 04:05:06 fastpath edge policy: poll status=200 outcome=installed size=123"),
    journal("2001/02/03 04:05:06 fastpath owner: acks=12 ack_avg_ms=3 publish_failures=0"),
    AUDITOR_SUMMARY_QUIET,
    AUDITOR_SUMMARY_ACTIVE,
    # The warning's own text, from any other unit.
    journal(parse_warning()["jsonPayload"]["MESSAGE"]),
    journal(parse_warning()["jsonPayload"]["MESSAGE"], unit="google-guest-agent-manager.service"),
    # The collector's errors: lines it dropped, a journal it stopped reading.
    collector("error", "internal/queue_sender.go:57", "Exporting failed. Dropping data.",
              '{"error": "rpc error: code = Unavailable"}'),
    collector("error", "journald/input.go:102", "journalctl command exited", '{"error": "signal: terminated"}'),
    # Its other warnings and its startup lines.
    collector("warn", "builders/builders.go:40", '"metricstransform" alias is deprecated; use "metrics_transform" instead'),
    collector("info", "adapter/receiver.go:52", "Starting stanza receiver"),
    journal("        processors: [fastpath_json, fastpath_fields]", COLLECTOR_UNIT),
    # Another processor's failed statement, and the parse's at other levels.
    collector("warn", "ottl@v1.4.1/parser.go:526", "failed to execute statement", OTHER_STATEMENT),
    parse_warning(level="error"),
    parse_warning(level="info"),
]

# The fast path journal's lines that its alert policies, its log metric,
# fastpathwatch and the runbooks read. The counts and times are made up.
EDGE_REPORT_LINES = [
    # fastpathwatch's edge report reads these (edgeFilter).
    journal("2001/02/03 04:05:06 fastpath edge decide: answered=1 read_back=2 unavailable=3"),
    journal("2001/02/03 04:05:06 fastpath edge decide shadow: snapshot=s1 policy=p1 agree_full=1 differ=0 "
            "would_admit_python_refused=0 read_back=0"),
    journal("2001/02/03 04:05:06 fastpath edge decide shadow: dropped=0 evictions=0 distinct_keys=1 "
            "distinct_keys_since=981173106"),
]
EDGE_PASS_LINE = journal(
    '2001/02/03 04:05:06 fastpath edge pass: seconds=60 passes=12 aborted=0 connection={"idle":12} '
    'conn_wait={} slow=0 slow_by_phase={} unlogged=0 dropped=0 added={"le_5ms":12}'
)
EDGE_PASS_TOTAL_LINE = journal(
    '2001/02/03 04:05:06 fastpath edge pass total: process=0123456789abcdef started_ms=981173046000 '
    'last=0 at_ms=981173106000 '
    'totals={"passes":12,"aborted":0,"cut":0,"added":{"le_5ms":12,"le_10ms":0,"le_25ms":0,"le_50ms":0,'
    '"le_100ms":0,"le_250ms":0,"le_1s":0,"gt_1s":0},"status":{"200":12}}'
)
EDGE_SETTLE_PASS_LINE = journal(
    '2001/02/03 04:05:06 fastpath edge settle pass: seconds=60 passes=12 aborted=0 connection={"idle":12} '
    'conn_wait={} slow=0 slow_by_phase={} unlogged=0 dropped=0 added={"le_5ms":12}'
)
EDGE_SETTLE_PASS_TOTAL_LINE = journal(
    '2001/02/03 04:05:06 fastpath edge settle pass total: process=0123456789abcdef started_ms=981173046000 '
    'last=1 at_ms=981173106000 '
    'totals={"passes":12,"aborted":1,"cut":1,"added":{"le_5ms":10,"le_10ms":1,"le_25ms":0,"le_50ms":0,'
    '"le_100ms":0,"le_250ms":1,"le_1s":0,"gt_1s":0},"status":{"200":10,"202":1,"none":1}}'
)
EDGE_HEARTBEAT_PASS_LINE = journal(
    '2001/02/03 04:05:06 fastpath edge heartbeat pass: seconds=60 passes=12 aborted=0 connection={"idle":12} '
    'conn_wait={} slow=0 slow_by_phase={} unlogged=0 dropped=0 added={"le_5ms":12}'
)
EDGE_HEARTBEAT_PASS_TOTAL_LINE = journal(
    '2001/02/03 04:05:06 fastpath edge heartbeat pass total: process=0123456789abcdef started_ms=981173046000 '
    'last=0 at_ms=981173106000 '
    'totals={"passes":0,"aborted":0,"cut":0,"added":{"le_5ms":0,"le_10ms":0,"le_25ms":0,"le_50ms":0,'
    '"le_100ms":0,"le_250ms":0,"le_1s":0,"gt_1s":0},"status":{}}'
)
FLEET_AUDIT_LINE = journal("2001/02/03 04:05:06 fastpath fleet audit: due=3 audited=3 faults=0")
RECORD_COMPARE_LINE = journal("2001/02/03 04:05:06 fastpath record compare: window_start=2001-02-03T03:40:00Z settles=3")
EDGE_SETTLE_DIFFERS_LINE = journal(
    "fastpath.settle_differs authorization_id=gwa-1 what=answer python=200 members=cost",
    severity="ERROR",
)
JOURNAL_READ = [
    fastpath_alert("gap", "lease l"),
    fastpath_alert("edge_decide_unavailable", "authorization a"),
    *COMMIT_BUDGET_ALERTS,
    FLEET_AUDIT_LINE,
    RECORD_COMPARE_LINE,
    EDGE_SETTLE_DIFFERS_LINE,
    *EDGE_REPORT_LINES,
    EDGE_PASS_LINE,
    EDGE_PASS_TOTAL_LINE,
    journal("2001/02/03 04:05:06 fastpath edge pass slow: status=200 aborted=false cut=false total_ms=1234 body_ms=1200"),
    EDGE_SETTLE_PASS_LINE,
    EDGE_SETTLE_PASS_TOTAL_LINE,
    journal("2001/02/03 04:05:06 fastpath edge settle pass slow: status=200 aborted=false cut=false total_ms=1234 body_ms=1200"),
    EDGE_HEARTBEAT_PASS_LINE,
    EDGE_HEARTBEAT_PASS_TOTAL_LINE,
    journal("2001/02/03 04:05:06 fastpath edge heartbeat pass slow: status=200 aborted=false cut=false total_ms=1234 body_ms=1200"),
    journal("2001/02/03 04:05:06 fastpath edge proxy error: dropped=1"),
    journal('2001/02/03 04:05:06 fastpath edge heartbeats: arrived=10 ends={"same":10} diffs={} reasons={}'),
    journal(
        '2001/02/03 04:05:06 fastpath edge heartbeats total: metric=edge_heartbeats process=a1 last=0 '
        'at_ms=1798000060000 totals={"arrived":10,"same":10} held_back={}'
    ),
    journal(
        "2001/02/03 04:05:06 fastpath.heartbeat_differs authorization_id=gwa-1 seq=1 what=accept_vs_refuse "
        "edge_status=200 edge_reason=accepted python_status=409 python_reason=already_terminal trace=-",
        severity="ERROR",
    ),
    journal("2001/02/03 04:05:06 fastpath front door: published=12 publish_max_ms=34"),
    journal("2001/02/03 04:05:06 gateway.provider_choice provider=p"),
]


GW = "INFO trusted_router.routes.internal.gateway "
AID = "gwa-" + "0" * 32
SETTLE = (f"{GW}settle timing authorization_id={AID} success=True origin=typed total_ms=41.2 auth_ms=3.1 "
          "enqueue_ms=0.0 finalize_ms=30.4 mark_ms=1.2 commit_path=one_commit one_commit_ms=29.9 boot_auth=absent")
FINALIZE = f"INFO trusted_router.storage_gcp typed finalize timing authorization_id={AID} spanner_ms=28.1 index_ms=0.0 attempts=1"
# The speculation timing line is logged in a finally block with its fallback
# fields still at their initial values when the transaction raises
# (storage_gcp_authorize.py), so a FailedPrecondition or a DeadlineExceeded
# logs exactly the routine form; none of them may be sampled.
SPECULATION = ("INFO trusted_router.storage_gcp_authorize typed finalize speculation timing eligible_attempts=1 "
               "attempts=1 fallback_reason=none rollback_ms=0.0 remaining_ms=19000.0 fallback_outcome=not_attempted")
SPECULATION_FAILED_PRECONDITION = SPECULATION.replace("remaining_ms=19000.0", "remaining_ms=18950.4")
SPECULATION_DEADLINE_EXCEEDED = SPECULATION.replace("remaining_ms=19000.0", "remaining_ms=0.0")
KEY_SOURCE = f"{GW}gateway.idempotency_key_source source=gateway declared=gateway image_digest=sha256:{'a' * 64}"

# What each new exclusion is meant to sample, so the evaluator is shown to
# match real lines (a parser that matched nothing would pass every test below).
SAMPLED = {
    "sample_cloud_run_request_successes": [run_request(200, "0.2s", "https://x/internal/gateway/settle")],
    "sample_enclave_success_lifecycle": [
        launcher('enclave.request_end method="POST" route="/v1/chat/completions" status=200 outcome="ok" ms=812'),
        launcher("enclave.request_start method=POST"),
    ],
    "sample_enclave_stage_d_heartbeats": [launcher("enclave.stage_d_heartbeat_sent seq=4")],
    "sample_edge_lb_request_successes": [
        lb(200, "0.183s"),
        lb(200, "0.999s", enforcedSecurityPolicy={"outcome": "ACCEPT"}),
    ],
    TERMINAL_C1_EXCLUSION: [
        lb(200, "0.183s", backend=TERMINAL_C1),
        lb(200, "0.999s", backend=TERMINAL_C1, enforcedSecurityPolicy={"outcome": "ACCEPT"}),
    ],
    "sample_tdx_quote_events": [integrity("tdxLaunchAttestationReportEvent", tdQuoteBody={"reportData": "00"})],
    "sample_control_plane_access_successes": [
        access("200 OK"),
        access("202 Accepted", "/internal/gateway/settle"),
        access("304 Not Modified", "/internal/fastpath/edge-policy", "GET"),
        access("200 OK", "/pricing", "GET", service="trusted-router-public"),
    ],
    "sample_control_plane_routine_lines": [
        run_line(SETTLE),
        run_line(SETTLE.replace("total_ms=41.2", "total_ms=12.3")),
        run_line(SETTLE.replace("total_ms=41.2", "total_ms=999.9")),
        run_line(SETTLE.replace("boot_auth=absent", "boot_auth=verified")),
        {**run_line(SETTLE), "severity": "INFO"},
        run_line(FINALIZE),
        run_line(FINALIZE.replace("spanner_ms=28.1 index_ms=0.0", "spanner_ms=999.9 index_ms=999.9")),
        run_line(f"{GW}gateway.authorize_affinity affinity=cold region=us-east4"),
        run_line(f"{GW}gateway.authorize_affinity affinity=warm_same region=us-central1"),
        run_line(KEY_SOURCE),
        run_line(f"{GW}fastpath pilot passed over reason=key_cap workspace_id=ws_x"),
    ],
    STATIC_SITE: [
        site(200, "0.002s", "response_from_cache"),
        site(200, "0.130s"),
        site(200, "0.120s", "response_from_cache_validated"),
        site(304, "0.004s", "response_from_cache"),
        # A directory brute force's guess, logged at WARNING like every 4xx.
        site(404, "0.140s"),
        # The public site: a cache miss carries Cloud Armor's ACCEPT, a cache hit no Armor record.
        site(200, "0.042s", backend=PUBLIC, enforcedSecurityPolicy=ARMOR_ACCEPT),
        site(200, "0.005s", "response_from_cache", PUBLIC),
        site(304, "0.003s", "response_from_cache", PUBLIC),
        site(308, "0.010s", backend=PUBLIC, enforcedSecurityPolicy=ARMOR_ACCEPT),
        site(404, "0.020s", backend=PUBLIC, enforcedSecurityPolicy=ARMOR_ACCEPT),
        site(404, "0.999s", backend=PUBLIC, enforcedSecurityPolicy=ARMOR_ACCEPT),
    ],
    AGENT_WARNINGS: [
        parse_warning(),
        # A node on an older agent, whose OTTL is another version.
        parse_warning(caller="ottl@v0.162.0/parser.go:483"),
        # A line that starts with a letter fails with another error.
        parse_warning(error="invalid character 'M' looking for beginning of value"),
    ],
}

# Failure forms, and the forms each new exclusion must keep whole.
KEPT = {
    "edge balancer failures and slow calls": [
        lb(503, "0.020s"),
        lb(504, "8.004314s", "backend_timeout"),
        lb(402, "0.150s"),
        lb(401, "0.090s"),
        lb(429, "0.001s", "denied_by_security_policy"),
        lb(200, "1.2s"),
        lb(200, "4.2s"),
        lb(200, "0.300s", "client_disconnected_after_partial_response"),
        lb(None, "0.050s", "client_disconnected_before_any_response"),
        lb(200, "0.100s", previewSecurityPolicy={"outcome": "DENY"}),
        # Other backends sample at the backend (control backend).
        lb(200, "0.100s", backend="trusted-router-control-backend"),
    ],
    "terminal c1 balancer failures and slow calls": [
        lb(503, "0.020s", backend=TERMINAL_C1),
        lb(504, "24.004314s", "backend_timeout", backend=TERMINAL_C1),
        lb(502, "0.005s", "failed_to_connect_to_backend", backend=TERMINAL_C1),
        lb(503, "0.005s", "failed_to_pick_backend", backend=TERMINAL_C1),
        lb(402, "0.150s", backend=TERMINAL_C1),
        lb(401, "0.090s", backend=TERMINAL_C1),
        lb(429, "0.001s", "denied_by_security_policy", backend=TERMINAL_C1),
        lb(200, "1.0s", backend=TERMINAL_C1),
        lb(200, "4.2s", backend=TERMINAL_C1),
        lb(200, "0.300s", "client_disconnected_after_partial_response", backend=TERMINAL_C1),
        lb(None, "0.050s", "client_disconnected_before_any_response", backend=TERMINAL_C1),
        lb(200, "0.100s", backend=TERMINAL_C1, previewSecurityPolicy={"outcome": "DENY"}),
    ],
    "integrity boot reports and other events": [
        integrity("lateBootReportEvent", policyEvaluationPassed=False),
        integrity("earlyBootReportEvent", policyEvaluationPassed=False),
        integrity("lateBootReportEvent"),
        integrity("lateBootReportEvent", policyEvaluationPassed=True),
        integrity("earlyBootReportEvent", policyEvaluationPassed=True),
        integrity("startupEvent"),
        integrity("shutdownEvent"),
        integrity("tdxLaunchAttestationReportEvent", severity="WARNING"),
        integrity("tdxLaunchAttestationReportEvent", severity="ERROR"),
    ],
    "control plane access failures and other stdout lines": [
        access("500 Internal Server Error", "/internal/gateway/authorize"),
        access("503 Service Unavailable", "/internal/gateway/authorize"),
        access("401 Unauthorized"),
        access("404 Not Found", "/x", "GET", service="trusted-router-public"),
        access("429 Too Many Requests", "/v1/chat/completions"),
        access("200 OK", service="lorehex-site"),
        run_line("LIVENESS_TICK 12.5", "stdout"),
        {**run_line("", "stdout"), "textPayload": None, "jsonPayload": {"event": "acquisition.api_key_created"}},
    ],
    "control plane failure forms": [
        run_line(SETTLE.replace("success=True", "success=False")),
        run_line(SETTLE.replace("commit_path=one_commit", "commit_path=deferred")),
        run_line(SETTLE.replace("boot_auth=absent", "boot_auth=ignored_no_boot_kid")),
        run_line(SETTLE.replace("INFO ", "WARNING ", 1)),
        run_line(SETTLE, service="trusted-router-settle-drain"),
        run_line(FINALIZE.replace("attempts=1", "attempts=2")),
        run_line(FINALIZE.replace("attempts=1", "attempts=12")),
        run_line(SPECULATION),
        run_line(SPECULATION_FAILED_PRECONDITION),
        run_line(SPECULATION_DEADLINE_EXCEEDED),
        run_line(SPECULATION.replace("fallback_reason=none", "fallback_reason=aborted")),
        run_line(SPECULATION.replace("fallback_outcome=not_attempted", "fallback_outcome=committed")),
        run_line(KEY_SOURCE.replace("source=gateway", "source=legacy")),
        run_line(KEY_SOURCE.replace("source=gateway declared=gateway", "source=legacy declared=absent")),
        run_line("WARNING trusted_router.routes.internal.gateway gateway.idempotency_key_source_mismatch "
                 "reason=boot_unverified image_digest=- request_id=r"),
        run_line(f"{GW}fastpath pilot passed over reason=stream.hold workspace_id=ws_x"),
        run_line(f"{GW}fastpath pilot passed over reason=stream.stage_d:stage_d_disabled workspace_id=ws_x"),
    ],
    # A settle or finalize of 1 s or more is kept whole, whatever its other fields.
    "slow timing lines": [
        run_line(SETTLE.replace("total_ms=41.2", "total_ms=20001.2")),
        run_line(SETTLE.replace("total_ms=41.2", "total_ms=1000.0")),
        run_line(SETTLE.replace("total_ms=41.2", "total_ms=1234.5")),
        run_line(FINALIZE.replace("spanner_ms=28.1", "spanner_ms=20001.1")),
        run_line(FINALIZE.replace("spanner_ms=28.1", "spanner_ms=1000.0")),
        run_line(FINALIZE.replace("index_ms=0.0", "index_ms=1500.0")),
        run_line(FINALIZE.replace("spanner_ms=28.1", "spanner_ms=-0.3")),
    ],
    "lines a metric, alert, gate, script or runbook reads": [
        run_line(f"INFO trusted_router.fastpath fastpath pilot terminal won authorization_id={AID} "
                 "kind=settle won=settle charge=1200 outcome="),
        run_line(f"{GW}fastpath edge boot verdict compared result=agree edge=verified python=verified"),
        run_line(f"{GW}fastpath edge boot verdict compared result=differ edge=verified python=invalid"),
        run_line("INFO trusted_router.async_settle_timing metric=async_settle_projection_admission eligible=yes "
                 "admission_ms=1.0 lock_wait_ms=0.0 health=none health_ms=0.0 workspace_ms=0.4"),
        run_line("WARNING trusted_router.storage_gcp_authorize metric=key_usage_unbooked_total value=1"),
        # docs/runbooks/fastpath-terminal-counts.md: at most one line a minute per tally.
        run_line('INFO trusted_router.services.shape_counts metric=settle_shapes more=0 counts='
                 '{"wire=older kind=settle again=0 endpoint=first route=chat.completions '
                 'fields=ss--------pppf-p-nn--p-p-------p-------- extra=0":41}'),
        run_line('INFO trusted_router.services.shape_counts metric=settle_shapes more=1 counts='
                 '{"wire=async-v1 kind=settle mode=async candidates=1 route=chat.completions stream=f '
                 'raw=11000 usage=111000 charge=s observed=----------------------":7}'),
        run_line('INFO trusted_router.services.shape_counts metric=heartbeat_verdicts more=0 counts='
                 '{"leased.accepted":12,"refused.owner.stale_seq":1}'),
        run_line('INFO trusted_router.services.shape_counts metric=leased_wire more=0 counts='
                 '{"authorize async=ticket":7,"settle wire=async-v1 age=live seq=0":7}'),
        run_line("WARNING trusted_router.services.settle_outbox_drain metric=gateway_hold_released_expired_total value=1"),
        run_line("WARNING trusted_router.services.settle_outbox_drain "
                 "metric=gateway_hold_released_expired_synthetic_total value=1"),
        run_line("WARNING trusted_router.storage_gcp_async_admission "
                 "metric=settle_outbox_unresolved_overdue_total oldest_seconds=75 backlog=1"),
        run_line("WARNING trusted_router.storage_gcp_async_admission "
                 "metric=settle_outbox_unresolved_inconclusive_total backlog=1"),
        # infra/email_verification_alerts.tf
        run_line("WARNING trusted_router.services.verification_send_guard email_verify.breaker_tripped "
                 "threshold=5 window_seconds=3600 pause_seconds=3600"),
        run_line("WARNING trusted_router.services.verification_send_guard email_verify.global_ceiling_reached "
                 "limit=60 window_seconds=3600"),
        run_line("WARNING trusted_router.routes.ses_notifications ses_feedback.received kind=bounce "
                 "bounce_type=Permanent recipients=1 blocked=1 class=email_verification profile=unknown "
                 "source=unknown medium=unknown campaign=unknown message_id=m feedback_id=f"),
        run_line("ERROR trusted_router.fastpath fastpath.heartbeat_divergence authorization_id=x"),
        run_line("ERROR trusted_router.fastpath fastpath.leased_reap_overdue count=1"),
        run_line("INFO trusted_router.routes.client_events client_observed.invisible_outage tenant=t"),
        run_line(f"{GW}billing.lease_headroom_unavailable workspace_id=ws_x"),
        run_request(503, "0.4s", "https://x/internal/gateway/authorize"),
        run_request(500, "0.4s", "https://x/internal/gateway/settle"),
        run_request(200, "12.0s", "https://x/internal/gateway/settle"),
        launcher('enclave.request_end method="POST" route="/v1/chat/completions" status=502 outcome="fail" ms=812'),
        launcher("enclave.invoke_attempt provider=x outcome=fail "),
        launcher("enclave.stage_d_cap_reached streams=64"),
        launcher("settle_outbox.sweep dead=1 quarantined=0"),
        # infra/fastpath_alerts.tf, fastpathwatch and the fast path runbooks.
        *JOURNAL_READ,
    ],
    "fast path journal: the agent's other lines and the service's": JOURNAL_KEPT,
    "public site and exchange site failures, slow calls and Armor matches": [
        site(403, "0.002s", "denied_by_security_policy", PUBLIC, enforcedSecurityPolicy=ARMOR_HOST_DENY),
        site(403, "0.030s"),
        site(429, "0.100s", "denied_by_security_policy", PUBLIC, enforcedSecurityPolicy=ARMOR_THROTTLED),
        site(429, "0.050s", backend=PUBLIC, enforcedSecurityPolicy=ARMOR_ACCEPT),
        site(400, "0.020s"),
        site(405, "0.010s", backend=PUBLIC, enforcedSecurityPolicy=ARMOR_ACCEPT),
        site(500, "0.200s", backend=PUBLIC, enforcedSecurityPolicy=ARMOR_ACCEPT),
        site(503, "0.050s"),
        # The balancer's own failures.
        site(503, "0.010s", "failed_to_connect_to_backend", PUBLIC),
        site(502, "0.005s", "failed_to_pick_backend", PUBLIC),
        site(None, "0s", "internal_error"),
        # Cloud CDN's revalidation sub-entry: no status, which compares as 0.
        site(None, "0s", "response_from_cache_validated"),
        site(None, "0.050s", "client_disconnected_before_any_response", PUBLIC),
        site(200, "0.300s", "client_disconnected_after_partial_response"),
        site(404, "0.100s", "client_disconnected_after_partial_response"),
        site(200, "1.250s", backend=PUBLIC, enforcedSecurityPolicy=ARMOR_ACCEPT),
        site(200, "1.5s", "response_from_cache"),
        site(404, "1.0s"),
        site(200, "0.040s", backend=PUBLIC, enforcedSecurityPolicy=ARMOR_ACCEPT, previewSecurityPolicy=ARMOR_PREVIEW),
        site(404, "0.040s", backend=PUBLIC, enforcedSecurityPolicy=ARMOR_ACCEPT, previewSecurityPolicy=ARMOR_PREVIEW),
        site(404, "0.040s", previewSecurityPolicy=ARMOR_PREVIEW),
        # Armor's denials also carry a 4xx and denied_by_security_policy; an
        # outcome other than ACCEPT on a served form is kept on its own too.
        site(200, "0.040s", backend=PUBLIC, enforcedSecurityPolicy=ARMOR_HOST_DENY),
        site(404, "0.040s", backend=PUBLIC, enforcedSecurityPolicy=ARMOR_THROTTLED),
        {**site(200, "0.050s"), "severity": "ERROR"},
        {**site(404, "0.050s", backend=PUBLIC, enforcedSecurityPolicy=ARMOR_ACCEPT), "severity": "ERROR"},
        {**site(404, "0.050s"), "severity": "CRITICAL"},
        {**site(200, "0.050s", backend=PUBLIC, enforcedSecurityPolicy=ARMOR_ACCEPT), "severity": "WARNING"},
        # Another backend's 404 is not part of a static site's scan.
        site(404, "0.020s", backend="trusted-router-control-backend"),
        site(404, "0.020s", backend="tr-fastpath-edge-backend"),
    ],
}

KEPT_ENTRIES = [pytest.param(e, id=f"{group}-{i}") for group, entries in KEPT.items() for i, e in enumerate(entries)]


def test_every_exclusion_has_lines_it_samples() -> None:
    assert sorted(SAMPLED) == sorted(EXCLUSIONS)
    for name, entries in SAMPLED.items():
        for entry in entries:
            assert matches(_filter(name), entry), (name, entry)


@pytest.mark.parametrize("entry", KEPT_ENTRIES)
def test_no_exclusion_matches_a_failure_or_a_line_something_reads(entry: dict[str, Any]) -> None:
    for name in EXCLUSIONS:
        assert not matches_either_way(_filter(name), entry), name


NEW_EXCLUSIONS = (
    "sample_edge_lb_request_successes",
    TERMINAL_C1_EXCLUSION,
    "sample_tdx_quote_events",
    "sample_control_plane_access_successes",
    "sample_control_plane_routine_lines",
    AGENT_WARNINGS,
)
HIGH_SEVERITY = [
    pytest.param({**entry, "severity": severity}, id=f"{name}-{i}-{severity}")
    for name in NEW_EXCLUSIONS
    for i, entry in enumerate(SAMPLED[name])
    for severity in ("WARNING", "ERROR", "CRITICAL")
] + [
    # The balancer logs every 4xx at WARNING, so the static-site exclusion
    # samples a 404 at WARNING by design; every other entry it samples is held
    # to the same rule as above, and a 404 at ERROR or above is kept.
    pytest.param({**entry, "severity": severity}, id=f"{STATIC_SITE}-{i}-{severity}")
    for i, entry in enumerate(SAMPLED[STATIC_SITE])
    for severity in ("WARNING", "ERROR", "CRITICAL")
    if severity != "WARNING" or entry["httpRequest"]["status"] != 404
]


@pytest.mark.parametrize("entry", HIGH_SEVERITY)
def test_no_exclusion_matches_an_otherwise_sampled_entry_at_warning_or_above(entry: dict[str, Any]) -> None:
    for name in EXCLUSIONS:
        assert not matches_either_way(_filter(name), entry), name


def test_the_new_exclusions_still_match_default_info_and_notice() -> None:
    for name in ("sample_edge_lb_request_successes", TERMINAL_C1_EXCLUSION, "sample_control_plane_access_successes",
                 "sample_control_plane_routine_lines", STATIC_SITE, AGENT_WARNINGS):
        entry = SAMPLED[name][0]
        for severity in (None, "DEFAULT", "INFO", "NOTICE"):
            assert matches(_filter(name), {**entry, "severity": severity}), (name, severity)


def test_the_duration_bounds_keep_one_second_and_more() -> None:
    f = _filter("sample_control_plane_routine_lines")
    settle = re.search(r'textPayload=~"( total_ms=[^"]+)"', f)
    finalize = re.search(r'textPayload=~"( spanner_ms=[^"]+)"', f)
    assert settle and finalize
    # No backslashes, only character classes and counts, which RE2 and Python
    # read alike; the finalize pattern's trailing `$` goes through _re2, since
    # Python's `$` alone would also match before a final newline.
    assert "\\" not in settle.group(1) + finalize.group(1)
    settle_re, finalize_re = _re2(settle.group(1)), _re2(finalize.group(1))
    assert re.search(settle_re, " total_ms=12.3 ")
    assert re.search(settle_re, " total_ms=999.9 ")
    assert not re.search(settle_re, " total_ms=20001.2 ")
    assert not re.search(settle_re, " total_ms=1000.0 ")
    assert re.search(finalize_re, " spanner_ms=12.3 index_ms=0.0 attempts=1")
    assert not re.search(finalize_re, " spanner_ms=12.3 index_ms=0.0 attempts=1\n")
    assert not re.search(finalize_re, " spanner_ms=20001.1 index_ms=0.0 attempts=1")
    assert not re.search(finalize_re, " spanner_ms=12.3 index_ms=1500.0 attempts=1")
    assert not re.search(finalize_re, " spanner_ms=12.3 index_ms=0.0 attempts=12")


def test_the_check_fails_a_filter_that_would_sample_failures() -> None:
    # Each guard removed in turn lets a kept entry match: the tests above
    # would fail on the loosened filter.
    edge = _filter("sample_edge_lb_request_successes")
    loose = re.sub(r"\n\s*AND httpRequest\.(status|latency)<[^\n]+", "", edge)
    assert loose != edge
    # At INFO, so only the status and latency guards stand between it and the sample.
    assert matches(loose, {**lb(504, "8.004314s"), "severity": "INFO"})
    assert not matches(edge, {**lb(504, "8.004314s"), "severity": "INFO"})
    loose = edge.replace("AND severity<WARNING", "")
    assert matches(loose, {**lb(200, "0.183s"), "severity": "ERROR"})
    routine = _filter("sample_control_plane_routine_lines")
    loose = routine.replace('AND textPayload:" success=True "', "")
    assert matches(loose, run_line(SETTLE.replace("success=True", "success=False")))
    loose = re.sub(r'\n\s*AND textPayload=~" total_ms=[^\n]+', "", routine)
    assert loose != routine
    assert matches(loose, run_line(SETTLE.replace("total_ms=41.2", "total_ms=20001.2")))
    loose = routine.replace("AND severity<WARNING", "")
    assert matches(loose, {**run_line(SETTLE), "severity": "WARNING"})
    loose = _filter("sample_control_plane_access_successes").replace("[23][0-9][0-9]", "[0-9]+")
    assert matches(loose, access("503 Service Unavailable"))


def _loosened(filter_text: str, pattern: str, replacement: str = "") -> str:
    loose, count = re.subn(pattern, replacement, filter_text)
    assert count == 1, (pattern, count)
    return loose


# Each guard of the static-site exclusion, and entries that guard alone
# keeps: with the guard taken out, each would be sampled.
STATIC_SITE_GUARDS = [
    # LB logs put every status of 400 or more at WARNING, which the 404
    # branch admits, so its status is what keeps the other 4xx and the 5xx.
    pytest.param(r"httpRequest\.status=404 AND ", [
        site(500, "0.200s", backend=PUBLIC, enforcedSecurityPolicy=ARMOR_ACCEPT),
        site(503, "0.050s"),
        site(403, "0.030s"),
        site(429, "0.050s", backend=PUBLIC, enforcedSecurityPolicy=ARMOR_ACCEPT),
    ], id="status-404"),
    # Cloud Logging compares a missing status as 0, so without the lower
    # bound status<400 would sample Cloud CDN's revalidation sub-entry, which
    # has none and a statusDetails the exclusion otherwise admits.
    pytest.param(r"httpRequest\.status>=200 AND ", [
        site(None, "0s", "response_from_cache_validated"),
        {**site(None, "0.020s", "response_from_cache_validated", PUBLIC), "severity": "DEFAULT"},
    ], id="status-lower-bound"),
    # At INFO, so only the upper bound stands between them and the sample.
    pytest.param(r" AND httpRequest\.status<400", [
        {**site(503, "0.050s"), "severity": "INFO"},
        {**site(403, "0.030s"), "severity": "INFO"},
    ], id="status-upper-bound"),
    pytest.param(r"\n\s*AND httpRequest\.latency<[^\n]+", [
        site(200, "1.250s", backend=PUBLIC, enforcedSecurityPolicy=ARMOR_ACCEPT),
        site(200, "1.5s", "response_from_cache"),
        site(404, "1.0s"),
    ], id="latency"),
    pytest.param(r"\n\s*AND resource\.labels\.backend_service_name=[^\n]+", [
        site(404, "0.020s", backend="trusted-router-control-backend"),
        site(404, "0.020s", backend="tr-fastpath-edge-backend"),
    ], id="backend"),
    pytest.param(r"\n\s*AND jsonPayload\.statusDetails=[^\n]+", [
        site(404, "0.100s", "client_disconnected_after_partial_response"),
        site(200, "0.300s", "client_disconnected_after_partial_response"),
    ], id="status-details"),
    pytest.param(r"\n\s*AND NOT jsonPayload\.previewSecurityPolicy:\*", [
        site(404, "0.040s", backend=PUBLIC, enforcedSecurityPolicy=ARMOR_ACCEPT, previewSecurityPolicy=ARMOR_PREVIEW),
        site(404, "0.040s", previewSecurityPolicy=ARMOR_PREVIEW),
    ], id="armor-preview"),
    pytest.param(r"\n\s*AND \(NOT jsonPayload\.enforcedSecurityPolicy:\*[^\n]+", [
        site(200, "0.040s", backend=PUBLIC, enforcedSecurityPolicy=ARMOR_HOST_DENY),
        site(404, "0.040s", backend=PUBLIC, enforcedSecurityPolicy=ARMOR_THROTTLED),
    ], id="armor-enforced"),
    pytest.param(r" AND severity<ERROR", [
        {**site(404, "0.050s"), "severity": "ERROR"},
        {**site(404, "0.050s", backend=PUBLIC, enforcedSecurityPolicy=ARMOR_ACCEPT), "severity": "CRITICAL"},
    ], id="severity-404"),
    pytest.param(r" AND severity<WARNING", [
        {**site(200, "0.050s"), "severity": "ERROR"},
        {**site(200, "0.050s", backend=PUBLIC, enforcedSecurityPolicy=ARMOR_ACCEPT), "severity": "WARNING"},
    ], id="severity-2xx-3xx"),
]


@pytest.mark.parametrize("pattern,entries", STATIC_SITE_GUARDS)
def test_each_static_site_guard_keeps_what_it_guards(pattern: str, entries: list[dict[str, Any]]) -> None:
    f = _filter(STATIC_SITE)
    loose = _loosened(f, pattern)
    for entry in entries:
        assert not matches_either_way(f, entry), entry
        assert matches_either_way(loose, entry), entry


def test_static_site_armor_guard_names_the_outcome_not_the_field() -> None:
    # The public site's policy logs enforcedSecurityPolicy, outcome ACCEPT, on
    # every request it passes to the backend; a guard on the field's presence
    # would sample no cache miss and none of a scan's 404s.
    f = _filter(STATIC_SITE)
    presence = _loosened(f, r"\(NOT jsonPayload\.enforcedSecurityPolicy:\* OR [^)\n]+\)",
                         "NOT jsonPayload.enforcedSecurityPolicy:*")
    for entry in SAMPLED[STATIC_SITE]:
        assert matches(f, entry), entry
    accepted = [e for e in SAMPLED[STATIC_SITE] if "enforcedSecurityPolicy" in e["jsonPayload"]]
    assert accepted
    for entry in accepted:
        assert not matches(presence, entry), entry


# Each guard of the agent warning exclusion, and entries that guard alone
# keeps: with the guard taken out, each would be sampled.
AGENT_WARNING_GUARDS = [
    pytest.param(r"\n\s*AND labels\.unit=[^\n]+", [
        journal(parse_warning()["jsonPayload"]["MESSAGE"]),
        journal(parse_warning()["jsonPayload"]["MESSAGE"], unit="google-guest-agent-manager.service"),
    ], id="unit"),
    pytest.param(r"\n\s*AND severity<WARNING", [
        parse_warning(severity="WARNING"),
        parse_warning(severity="ERROR"),
    ], id="severity"),
    pytest.param(r"\n\s*AND jsonPayload\.MESSAGE=~[^\n]+", [
        parse_warning(level="error"),
        parse_warning(level="info"),
    ], id="level-and-message"),
    pytest.param(r'\n\s*AND jsonPayload\.MESSAGE:"ParseJSON\("', [
        collector("warn", "ottl@v1.4.1/parser.go:526", "failed to execute statement", OTHER_STATEMENT),
    ], id="statement"),
]


@pytest.mark.parametrize("pattern,entries", AGENT_WARNING_GUARDS)
def test_each_agent_warning_guard_keeps_what_it_guards(pattern: str, entries: list[dict[str, Any]]) -> None:
    f = _filter(AGENT_WARNINGS)
    loose = _loosened(f, pattern)
    for entry in entries:
        assert not matches_either_way(f, entry), entry
        assert matches_either_way(loose, entry), entry


# --- The evaluator follows Cloud Logging's rules -------------------------------

def test_evaluator_precedence_is_not_then_or_then_and() -> None:
    entry = {"a": "1", "c": "1"}  # a true, b false, c true
    # a AND (b OR c), not (a AND b) OR c
    assert matches('a="1" AND b="1" OR c="1"', entry)
    assert not matches('a="0" AND b="1" OR c="1"', entry)
    # NOT binds tighter than OR: (NOT a) OR c
    assert matches('NOT a="1" OR c="1"', entry)
    assert not matches('NOT a="1" OR b="1"', entry)


def test_evaluator_joins_adjacent_terms_with_and() -> None:
    entry = {"a": "1", "b": "2"}
    assert matches('a="1" b="2"', entry)
    assert not matches('a="1" b="3"', entry)
    assert matches('a="1" b="3" OR b="2"', entry)


def test_evaluator_absent_fields_and_defaults() -> None:
    entry = {"httpRequest": {"latency": "0.1s"}}
    assert not matches("httpRequest.status<400", entry)
    assert matches("NOT httpRequest.status<400", entry)
    assert not matches("jsonPayload.x:*", entry)
    assert matches("NOT jsonPayload.x:*", entry)
    # Read as its default, a missing status compares as 0.
    assert matches("httpRequest.status<400", entry, scalar_defaults=True)
    assert not matches("NOT httpRequest.status<400", entry, scalar_defaults=True)


def test_evaluator_presence_needs_the_field_even_when_it_has_a_default() -> None:
    for scalar_defaults in (False, True):
        # severity compares as DEFAULT when missing, but is not present.
        assert not matches("severity:*", {}, scalar_defaults)
        assert matches("NOT severity:*", {}, scalar_defaults)
        assert matches("severity=DEFAULT", {}, scalar_defaults)
        assert matches("severity<WARNING", {}, scalar_defaults)
        assert not matches("severity>=WARNING", {}, scalar_defaults)
        assert matches("severity:*", {"severity": "DEFAULT"}, scalar_defaults)
        assert not matches("httpRequest.status:*", {"httpRequest": {}}, scalar_defaults)
        assert not matches("httpRequest.latency:*", {"httpRequest": {"status": 200}}, scalar_defaults)


def test_evaluator_missing_latency_compares_as_zero_when_defaulted() -> None:
    entry = {"httpRequest": {"status": 200}}
    assert not matches('httpRequest.latency<"1s"', entry)
    assert matches('NOT httpRequest.latency<"1s"', entry)
    assert matches('httpRequest.latency<"1s"', entry, scalar_defaults=True)
    assert not matches('httpRequest.latency>="1s"', entry, scalar_defaults=True)
    assert matches('httpRequest.latency<"1s"', {}, scalar_defaults=True)
    # A must-keep edge entry without latency stays out of the sample either
    # way: it is not a response the edge sent.
    no_latency = lb(200, "0s", "client_disconnected_before_any_response")
    del no_latency["httpRequest"]["latency"]
    assert not matches_either_way(_filter("sample_edge_lb_request_successes"), no_latency)


def _gateway_reliability_metrics() -> dict[str, str]:
    script = (ROOT / "scripts/deploy/gateway_reliability.sh").read_text()
    found = dict(re.findall(r'ensure_log_metric "\$(\w+)" \\\n\s*"(?:[^"\\]|\\.)*" \\\n\s*\'([^\']+)\'', script))
    assert len(found) >= 6, found
    return found


# An entry each gateway log metric counts (scripts/deploy/gateway_reliability.sh).
GATEWAY_METRIC_ENTRIES = {
    "SLOW_METRIC_NAME": run_request(200, "12.5s", "https://x/internal/gateway/settle"),
    "AUTHORIZE_503_METRIC_NAME": run_request(503, "0.3s", "https://x/internal/gateway/authorize"),
    "LEASE_HEADROOM_METRIC_NAME": run_line(f"{GW}billing.lease_headroom_unavailable workspace_id=ws_x"),
    "REBALANCE_BUSY_METRIC_NAME": run_line(f"{GW}billing.credit_rebalance_busy workspace_id=ws_x"),
    "STRICT_BUDGET_BUSY_METRIC_NAME": run_line(f"{GW}billing.strict_budget_busy key=k"),
    "HEADROOM_RACED_METRIC_NAME": run_line(f"{GW}billing.credit_headroom_raced workspace_id=ws_x"),
    "SETTLE_503_METRIC_NAME": run_request(503, "0.3s", "https://x/internal/gateway/settle"),
    "SETTLE_UNAVAILABLE_METRIC_NAME": run_line(
        "WARNING trusted_router.services.async_settle_handler async_settle.unavailable reason=finish_unconfirmed"
    ),
    "SETTLE_UNAVAILABLE_SURGE_METRIC_NAME": run_line(
        "WARNING trusted_router.services.async_settle_handler async_settle.unavailable reason=finish_unconfirmed"
    ),
    "POOL_ROUND_COMPLETED_METRIC_NAME": run_line(
        'INFO:trusted_router.token_auction.tick_cli:auction_tick.report {"fence":{"outcome":"open"},"rounds":[{"outcome":"cleared"}]}',
        "stderr",
        service="trusted-router-pool-rounds",
    ),
    "POOL_LEDGER_FAILED_RUN_METRIC_NAME": run_line(
        'ERROR:trusted_router.token_auction.tick_cli:auction_tick.report {"ledger":{"failed":1}}',
        "stderr",
        service="trusted-router-pool-rounds",
    ),
}


def test_no_exclusion_matches_a_line_a_gateway_log_metric_counts() -> None:
    metrics = _gateway_reliability_metrics()
    assert sorted(metrics) == sorted(GATEWAY_METRIC_ENTRIES)
    for name, metric_filter in metrics.items():
        entry = GATEWAY_METRIC_ENTRIES[name]
        assert matches(metric_filter, entry), f"the fixture for {name} no longer matches its metric"
        for exclusion in EXCLUSIONS:
            assert not matches(_filter(exclusion), entry), (name, exclusion)
    recorded = run_line(
        "WARNING trusted_router.services.async_settle_handler async_settle.unavailable reason=lease_recorded"
    )
    assert matches(metrics["SETTLE_UNAVAILABLE_METRIC_NAME"], recorded)
    assert not matches(metrics["SETTLE_UNAVAILABLE_SURGE_METRIC_NAME"], recorded)
    for exclusion in EXCLUSIONS:
        assert not matches(_filter(exclusion), recorded), ("lease_recorded", exclusion)


def test_no_exclusion_matches_a_line_a_gateway_alert_reads() -> None:
    alerts = {}
    for path in sorted((ROOT / "scripts/deploy/gateway-alerts").glob("*.yaml")):
        for f in re.findall(r"^\s*filter: '([^']+)'", path.read_text(), re.M):
            if "textPayload" in f or "httpRequest" in f:
                alerts[path.name] = f
    def pool_job(text: str) -> dict[str, Any]:
        return {
            "logName": PROJECT_LOGS + "run.googleapis.com%2Fstderr",
            "resource": {"type": "cloud_run_job", "labels": {"job_name": "trusted-router-pool-round"}},
            "textPayload": text,
        }

    pool_order_error = (
        "ERROR:trusted_router.token_auction.ledger:auction_ledger.order_error "
        "order_id=o-1 error_type=RuntimeError where=ledger.py:_apply_order:1"
    )
    pool_fence_stopped = "ERROR:trusted_router.token_auction.fence:auction_fence.stopped reason=restored book_mark=1 ledger_mark=2"
    pool_round_error = 'ERROR:trusted_router.token_auction.tick_cli:auction_tick.report {"error_count":1}'
    entries: dict[str, list[dict[str, Any]]] = {
        "billing-5xx.yaml": [
            run_request(500, "0.4s", "https://x/internal/gateway/settle"),
            {**lb(502, "0.2s", "response_sent_by_backend"),
             "httpRequest": {"status": 502, "latency": "0.2s", "requestUrl": "https://trustedrouter.com/internal/gateway/settle"}},
            {**lb(504, "24.0s", "backend_timeout"),
             "httpRequest": {"status": 504, "latency": "24.0s", "requestUrl": "https://trustedrouter.com/internal/gateway/settle"}},
            {**lb(504, "24.0s", "backend_timeout", backend=TERMINAL_C1),
             "httpRequest": {"status": 504, "latency": "24.0s", "requestUrl": "https://trustedrouter.com/internal/gateway/settle"}},
            {**lb(502, "0.01s", "failed_to_connect_to_backend", backend=TERMINAL_C1),
             "httpRequest": {"status": 502, "latency": "0.01s", "requestUrl": "https://trustedrouter.com/internal/gateway/settle"}},
            {**lb(502, "0.2s", "response_sent_by_backend"),
             "httpRequest": {"status": 502, "latency": "0.2s", "requestUrl": "https://trustedrouter.com/internal/gateway/heartbeat"}},
            {**lb(503, "0.2s", "failed_to_pick_backend"),
             "httpRequest": {"status": 503, "latency": "0.2s", "requestUrl": "https://trustedrouter.com/internal/gateway/heartbeat"}},
            {**lb(504, "24.0s", "backend_timeout"),
             "httpRequest": {"status": 504, "latency": "24.0s", "requestUrl": "https://trustedrouter.com/internal/gateway/heartbeat"}},
            {**lb(504, "24.0s", "backend_timeout", backend=TERMINAL_C1),
             "httpRequest": {"status": 504, "latency": "24.0s", "requestUrl": "https://trustedrouter.com/internal/gateway/heartbeat"}},
            {**lb(502, "0.01s", "failed_to_connect_to_backend", backend=TERMINAL_C1),
             "httpRequest": {"status": 502, "latency": "0.01s", "requestUrl": "https://trustedrouter.com/internal/gateway/heartbeat"}},
        ],
        "client-invisible-outage.yaml": [
            run_line("INFO trusted_router.routes.client_events client_observed.invisible_outage t")
        ],
        "client-telemetry-stale.yaml": [
            run_line("WARNING trusted_router.client_telemetry client_observed.pipeline_stale")
        ],
        "pool-fence-stopped.yaml": [
            pool_job(pool_fence_stopped),
            run_line(pool_fence_stopped, "stderr", service="trusted-router-pool-rounds"),
        ],
        "pool-ledger-order-error.yaml": [
            pool_job(pool_order_error),
            run_line(pool_order_error, "stderr", service="trusted-router-pool-rounds"),
        ],
        "pool-pause-email.yaml": [
            pool_job("ERROR:trusted_router.token_auction.tick_cli:auction_tick.announce_failed error_type=RuntimeError"),
            run_line(
                "ERROR:trusted_router.token_auction.overload:auction_overload.announce_failed offer_id=o pause_id=1 error_type=RuntimeError",
                "stderr",
                service="trusted-router-pool-rounds",
            ),
            run_line("ERROR trusted_router.routes.internal.auction auction.announce_failed error_type=RuntimeError"),
        ],
        "pool-round-errors.yaml": [
            pool_job(pool_round_error),
            run_line(pool_round_error, "stderr", service="trusted-router-pool-rounds"),
        ],
    }
    assert sorted(alerts) == sorted(entries)
    for name, alert_filter in alerts.items():
        for entry in entries[name]:
            assert matches(alert_filter, entry), (name, entry)
            for exclusion in EXCLUSIONS:
                assert not matches(_filter(exclusion), entry), (name, exclusion)
    assert not matches(alerts["pool-ledger-order-error.yaml"], run_line(pool_order_error))
    # The designed retries, which both routes answer with a 503 of the backend's own.
    for route in ("settle", "heartbeat"):
        retry = {**lb(503, "0.2s", "response_sent_by_backend"),
                 "httpRequest": {"status": 503, "latency": "0.2s",
                                 "requestUrl": f"https://trustedrouter.com/internal/gateway/{route}"}}
        assert not matches(alerts["billing-5xx.yaml"], retry), route


def test_the_pool_ledger_alert_reads_the_worker_line_and_not_an_order_named_like_it() -> None:
    policy = (ROOT / "scripts/deploy/gateway-alerts/pool-ledger-order-error.yaml").read_text()
    (alert_filter,) = re.findall(r"^\s*filter: '([^']+)'", policy, re.M)

    def job_line(text: str, job: str = "trusted-router-pool-round") -> dict[str, Any]:
        return {
            "logName": PROJECT_LOGS + "run.googleapis.com%2Fstderr",
            "resource": {"type": "cloud_run_job", "labels": {"job_name": job}},
            "textPayload": text,
        }

    def service_line(text: str, service: str = "trusted-router-pool-rounds") -> dict[str, Any]:
        return run_line(text, "stderr", service=service)

    ledger = "trusted_router.token_auction.ledger"
    fires = [
        # No instruction in hand: what the drain counts as order_errors.
        f"ERROR:{ledger}:auction_ledger.order_error order_id=o-1 error_type=RuntimeError where=ledger.py:_apply_order:1",
        # An instruction in hand.
        f"ERROR:{ledger}:auction_ledger.order_error order_id=o-1 kind=charge outbox_id=7 "
        "error_type=KeyError where=book.py:get_order:1",
        # The same line in the service's log format, should the job ever be configured like it.
        f"ERROR {ledger} auction_ledger.order_error order_id=o-1 error_type=RuntimeError where=ledger.py:_apply_order:1",
    ]
    for text in fires:
        for entry in (job_line(text), service_line(text)):
            assert matches(alert_filter, entry), entry
            for exclusion in EXCLUSIONS:
                assert not matches(_filter(exclusion), entry), (entry, exclusion)
    # A buyer chooses the order id, so a line can carry the marker as data.
    marker = "auction_ledger.order_error"
    silent = [
        f"INFO:{ledger}:auction_ledger.applied kind=hold outbox_id=1 order_id={marker} workspace_id=w "
        f"amount_microdollars=1 event_id=auction_hold:0123456789ab:{marker} outcome=accepted ledger_called=True",
        f"WARNING:{ledger}:auction_ledger.failed kind=hold outbox_id=1 order_id=ERROR:{ledger}:{marker} x "
        "grant_id=None workspace_id=w amount_microdollars=1 event_id=e error_type=E reason=store_error",
        f"ERROR:{ledger}:auction_ledger.invariant_failed kind=hold outbox_id=1 order_id={marker} "
        "grant_id=None amount_microdollars=1 reason=order_missing",
    ]
    for text in silent:
        assert not matches(alert_filter, job_line(text)), text
        assert not matches(alert_filter, service_line(text)), text
    # The same text from the schema job, another service, or a mismatched resource/label must not page.
    assert not matches(alert_filter, job_line(fires[0], job="trusted-router-pool-schema"))
    assert not matches(alert_filter, service_line(fires[0], service="trusted-router"))
    assert not matches(alert_filter, service_line(fires[0], service="trusted-router-settle-drain"))
    assert not matches(
        alert_filter,
        {
            "logName": PROJECT_LOGS + "run.googleapis.com%2Fstderr",
            "resource": {"type": "cloud_run_job", "labels": {"service_name": "trusted-router-pool-rounds"}},
            "textPayload": fires[0],
        },
    )
    assert not matches(
        alert_filter,
        {
            "logName": PROJECT_LOGS + "run.googleapis.com%2Fstderr",
            "resource": {"type": "cloud_run_revision", "labels": {"job_name": "trusted-router-pool-round"}},
            "textPayload": fires[0],
        },
    )


@pytest.mark.parametrize(
    "payload",
    [
        'INFO:trusted_router.token_auction.tick_cli:auction_tick.report {"book_id":"0123456789ab","error_count":0}',
        "INFO:trusted_router.token_auction.round_worker:auction_rounds.started mode=live",
        "INFO:trusted_router.token_auction.fence:auction_fence.open book_id=0123456789ab",
    ],
    ids=["auction_tick.report", "auction_rounds.", "auction_fence."],
)
def test_no_exclusion_drops_pool_rounds_worker_info_lines(payload: str) -> None:
    """The always-on Pool rounds service logs INFO lines to stderr that no exclusion may drop."""
    entry = {
        **run_line(payload, "stderr", service="trusted-router-pool-rounds"),
        "severity": "INFO",
    }
    for name in EXCLUSIONS:
        assert not matches_either_way(_filter(name), entry), (name, entry)


def _fastpath_alerts_filter(after: str, kind: str = "") -> str:
    """The filter a join(" AND ", [...]) of quoted strings in infra/fastpath_alerts.tf builds."""
    tf = (ROOT / "infra/fastpath_alerts.tf").read_text()
    start = tf.index('join(" AND ", [', tf.index(after)) + len('join(" AND ", [')
    parts = re.findall(r'"((?:[^"\\]|\\.)*)"', tf[start: tf.index("])", start)])
    assert parts, after
    text = " AND ".join(re.sub(r"\\(.)", r"\1", p) for p in parts)
    return text.replace("${local.gcp_project_id}", "quill-cloud-proxy").replace("${each.key}", kind)


def test_no_exclusion_matches_a_line_a_fast_path_alert_or_log_metric_reads() -> None:
    reads = [
        (_fastpath_alerts_filter('resource "google_monitoring_alert_policy" "fastpath_alert"', "gap"),
         fastpath_alert("gap", "lease l")),
        (_fastpath_alerts_filter('resource "google_monitoring_alert_policy" "fastpath_alert"', "edge_decide_unavailable"),
         fastpath_alert("edge_decide_unavailable", "authorization a")),
        (_fastpath_alerts_filter("fastpath_fleet_audit_summary_filter = "), FLEET_AUDIT_LINE),
        (_fastpath_alerts_filter("fastpath_record_compare_filter = "), RECORD_COMPARE_LINE),
        *[
            (
                _fastpath_alerts_filter(
                    'resource "google_monitoring_alert_policy" "fastpath_alert"',
                    entry["labels"]["fastpath_alert"],
                ),
                entry,
            )
            for entry in COMMIT_BUDGET_ALERTS
        ],
    ]
    for read_filter, entry in reads:
        assert matches(read_filter, entry), f"the fixture no longer matches {read_filter}"
        for exclusion in EXCLUSIONS:
            assert not matches_either_way(_filter(exclusion), entry), (read_filter, exclusion)
    # The fixture of each kind matches only its own policy.
    assert not matches(reads[0][0], reads[1][1])
    by_kind = dict(zip([entry["labels"]["fastpath_alert"] for entry in COMMIT_BUDGET_ALERTS],
                       reads[-len(COMMIT_BUDGET_ALERTS) :], strict=True))
    assert not matches(by_kind["commit_too_large"][0], by_kind["lease_quarantined"][1])


SYNTHETIC_CANARY_NODE = "node-canary"
SYNTHETIC_PEER_NODE = "node-peer"


def _canary_deploy_filters() -> list[str]:
    """The three single-quoted gcloud logging read filters in the canary gate
    section of docs/runbooks/fastpath-deploy.md, normalized for _Parser."""
    deploy = (ROOT / "docs/runbooks/fastpath-deploy.md").read_text(encoding="utf-8")
    marker = "## One-node canary gate for auditor commit budgets\n"
    start = deploy.index(marker)
    rest = deploy[start + len(marker) :]
    nxt = re.search(r"^## ", rest, re.M)
    section = deploy[start : start + len(marker) + nxt.start()] if nxt else deploy[start:]
    raw = re.findall(r"gcloud logging read \\\n\s*'([^']+)'", section)
    assert len(raw) == 3, raw
    for f in raw:
        assert "projects/PROJECT/logs/" in f, f
        assert '"CANARY_NODE"' in f, f
    return [
        f.replace("projects/PROJECT/logs/", PROJECT_LOGS)
        .replace('labels."unit"', "labels.unit")
        .replace('labels."compute.googleapis.com/resource_name"', "labels.resource_name")
        .replace('"CANARY_NODE"', f'"{SYNTHETIC_CANARY_NODE}"')
        .replace("CHUNK_START_UTC", "2001-02-03T04:00:00Z")
        .replace("CHUNK_END_UTC", "2001-02-03T05:00:00Z")
        for f in raw
    ]


def _on_node(entry: dict[str, Any], node: str = SYNTHETIC_CANARY_NODE) -> dict[str, Any]:
    labels = dict(entry["labels"])
    labels["resource_name"] = node
    labels["compute.googleapis.com/resource_name"] = node
    return {**entry, "labels": labels, "timestamp": "2001-02-03T04:06:20Z"}


def test_no_exclusion_matches_the_auditor_summary_or_canary_deploy_lines() -> None:
    """The 34-field auditor summary line and the three canary gate log queries
    in docs/runbooks/fastpath-deploy.md match real line shapes and are never
    dropped by any Cloud Logging exclusion or by the Ops Agent rule."""
    tally = (ROOT / "fastpath/internal/auditor/tally.go").read_text(encoding="utf-8")
    start = tally.index("func (t Tally) Line() string {")
    end = tally.index("t.WindowEnd.UTC()", start)
    fmt = "".join(re.findall(r'"([^"]*)"', tally[start:end]))
    expected_fields = [tok.split("=", 1)[0] for tok in fmt.removeprefix("fastpath auditor: ").split(" ")]
    assert len(expected_fields) == 34

    for entry in (AUDITOR_SUMMARY_QUIET, AUDITOR_SUMMARY_ACTIVE):
        msg = entry["jsonPayload"]["MESSAGE"]
        assert "fastpath auditor: " in msg
        body = msg.split("fastpath auditor: ", 1)[1]
        got_fields = [tok.split("=", 1)[0] for tok in body.split(" ")]
        assert got_fields == expected_fields
        for severity in ("INFO", "DEFAULT", None):
            variant = {**entry, "severity": severity}
            for exclusion in EXCLUSIONS:
                assert not matches_either_way(_filter(exclusion), variant), (exclusion, severity)
            if severity is not None:
                assert not matches(_agent_rule(), _as_the_agent_reads_it(variant)), severity

    summary_filter, alert_filter, diag_filter = _canary_deploy_filters()
    warning = _on_node(SAMPLED[AGENT_WARNINGS][0])

    for entry in (AUDITOR_SUMMARY_QUIET, AUDITOR_SUMMARY_ACTIVE):
        assert matches(summary_filter, _on_node(entry)), entry
        assert not matches(summary_filter, _on_node(entry, SYNTHETIC_PEER_NODE)), entry
    assert not matches(summary_filter, _on_node(FLEET_AUDIT_LINE))
    assert not matches(summary_filter, _on_node(COMMIT_BUDGET_ALERTS[0]))
    assert not matches(summary_filter, warning)

    for entry in COMMIT_BUDGET_ALERTS:
        assert matches(alert_filter, _on_node(entry)), entry
        assert not matches(alert_filter, _on_node(entry, SYNTHETIC_PEER_NODE)), entry
    assert not matches(alert_filter, _on_node(AUDITOR_SUMMARY_QUIET))
    assert not matches(alert_filter, warning)

    diagnostics = [
        journal("2001/02/03 04:06:20 auditor: a round of commits took 7.2s (3 commits; slow past 5s)"),
        journal("2001/02/03 04:06:20 auditor: spanner commit failed: DeadlineExceeded"),
        journal(
            "2001/02/03 04:06:20 auditor: a spanner commit has been under way 1m0.2s, "
            "past 1m0s: the member stops so that the others take its leases"
        ),
        journal(
            "2001/02/03 04:06:20 service: the process had not stopped 30s after its failure "
            "(service: auditor: stalled); exiting"
        ),
    ]
    for entry in diagnostics:
        assert matches(diag_filter, _on_node(entry)), entry
        assert not matches(diag_filter, _on_node(entry, SYNTHETIC_PEER_NODE)), entry
        for exclusion in EXCLUSIONS:
            assert not matches_either_way(_filter(exclusion), entry), (exclusion, entry)
        assert not matches(_agent_rule(), _as_the_agent_reads_it(entry)), entry
    assert not matches(diag_filter, _on_node(AUDITOR_SUMMARY_QUIET))
    assert not matches(diag_filter, warning)


def _edge_report_filter(region: str, since: str, until: str) -> str:
    """The filter fastpathwatch's edge report reads the journal with
    (edgeFilter in fastpath/cmd/fastpathwatch/edge.go), for the region and the
    span given."""
    go = (ROOT / "fastpath/cmd/fastpathwatch/edge.go").read_text()
    start = go.index("func edgeFilter(")
    call = go[go.index("fmt.Sprintf(", start): go.index(", project,", start)]
    text = "".join(re.findall(r"`([^`]*)`", call))
    assert text.count("%s") == 4, text
    for value in ("quill-cloud-proxy", region, since, until):
        text = text.replace("%s", value, 1)
    return text


def test_no_exclusion_matches_a_line_fastpathwatchs_edge_report_reads() -> None:
    edge, its = (_edge_report_filter(region, "2001-02-03T00:00:00Z", "2001-02-04T00:00:00Z") for region in ("us-central1", "us-east4"))
    where = {"timestamp": "2001-02-03T04:05:06Z", "resource": {"type": "gce_instance", "labels": {"zone": "us-central1-a"}}}
    for entry in EDGE_REPORT_LINES:
        entry = {**entry, **where}
        assert matches(edge, entry), f"the fixture no longer matches {edge}"
        assert not matches(its, entry), entry
        for exclusion in EXCLUSIONS:
            assert not matches_either_way(_filter(exclusion), entry), (entry, exclusion)
    # The report reads the decide path's and the shadow's lines, not the
    # pass timers', nor the agent's warning about one of them.
    for entry in (
        EDGE_PASS_LINE,
        EDGE_PASS_TOTAL_LINE,
        EDGE_SETTLE_PASS_LINE,
        EDGE_SETTLE_PASS_TOTAL_LINE,
        EDGE_HEARTBEAT_PASS_LINE,
        EDGE_HEARTBEAT_PASS_TOTAL_LINE,
        SAMPLED[AGENT_WARNINGS][0],
    ):
        assert not matches(edge, {**entry, **where}), entry


def test_runbook_states_how_long_a_stalled_start_line_holds_the_exit() -> None:
    """The edge's start lines have a StartStall of their own, and FailStop's
    exit comes up to failStopLogWait late when its standard error does not
    drain: the runbook's exit bounds say both."""
    runbook = (ROOT / "docs/runbooks/fastpath-alerts.md").read_text(encoding="utf-8")
    normalized = " ".join(runbook.split())
    assert (
        "and exits with code 1 all the same, at most a second later (`service.failStopLogWait`) if that line "
        "cannot be written, its standard error no longer draining."
    ) in normalized
    assert (
        "The edge starts first among the parts, and the node takes its ring row only once its writes of the "
        "edge's start lines have returned, and only if it comes to its ring join within a quarter of the parts' "
        "`StartStall` (one `StartDeadline`), so the join and the two reads after it have the other three; the "
        "edge's server also waits "
        "for them, under a `StartStall` of its own from when it begins to wait. A process whose start stalls anywhere exits within the sum of the five (the first "
        "budget, `WarmStall`, the parts' `StartStall`, the edge's start lines' `StartStall` and "
        "`service.FailStop`, with a second more if its standard error does not drain): under seven minutes"
    ) in normalized
    assert "under six minutes" not in normalized
    assert (
        "A call deaf to its deadline trips a watchdog instead: a warming still under way past `WarmStall` fails "
        "with `service: the Spanner client's session was not warm within its limit`, a parts' start past "
        "`StartStall` with `service: the process had not started within its limit`, as does a node with an "
        "edge that comes to its ring join at or after a quarter of it (`(15s, before the ring join)`), and either "
        "exits within "
        "`service.FailStop`, as above."
    ) in normalized
    stalled = normalized.split("### A start that stalls", 1)[1].split("### ", 1)[0]
    assert (
        "A node that restarts again and again with one of these Spanner lines points at Spanner from that node, "
        "as above, all but `the process had not started within its limit`, which names a Spanner call's "
        "deadline whatever held the start."
    ) in stalled
    assert (
        "A journal that takes no writes stalls the start lines before the node takes its ring row, and gives "
        "that same `the process had not started within its limit`"
    ) in stalled
    assert (
        "So a node that restarts again and again with that line, or with no `service:` line of its own, may be "
        "held by Spanner or by its journal: compare its Spanner lines with the other nodes', as above, and read "
        "the journal's state:"
    ) in stalled
    assert "systemctl status fastpath --no-pager" in stalled and "systemctl status systemd-journald --no-pager" in stalled
    assert (
        "A write to a standard error whose reader has gone (`EPIPE`, as when the journal's end of the stream is "
        "closed) ends the process by `SIGPIPE`, which systemd counts as a clean stop and does not restart "
        "(`Restart=on-failure`): once the journal takes writes again, start it with "
        "`sudo systemctl start fastpath`."
    ) in stalled
    assert (
        "The edge's start lines, and every line the process writes, go to its standard error, which the journal "
        "reads."
    ) in stalled
    assert "whose own line may then reach the journal late or not at all" in stalled
    assert (
        "A stop is bounded by systemd's stop timeout (`TimeoutStopSec`, 60 s, then `SIGKILL`): stop a node with "
        "`systemctl`, not with a signal sent by hand."
    ) in normalized


def test_no_exclusion_matches_edge_pass_totals_and_runbook_queries() -> None:
    """The runbook documents body_ms, started_ms, the settle route's weight
    gate that reads the totals, the start lines' limit and the three running
    totals lines,
    its gcloud logging read filters match only their own totals line with
    limits above one hour of multi-process output, and no Cloud Logging
    exclusion or Ops Agent rule drops any of them."""
    runbook = (ROOT / "docs/runbooks/fastpath-alerts.md").read_text(encoding="utf-8")
    normalized = " ".join(runbook.split())
    assert "`body_ms`" in runbook
    assert "it sits inside `edge_ms` or `write_ms`" not in normalized
    assert "whichever phase runs beside it" in normalized
    assert "`added` subtracts `body_ms` once" in normalized
    assert "a lost line costs nothing" not in runbook
    assert "One line closes a span and opens the next" not in normalized
    assert "last line before the end" not in normalized
    assert "last line before the start" not in normalized
    assert "`cut=true`" in runbook
    assert '{"passes":N,"aborted":N,"cut":N,"added":' in runbook
    assert "written whole at once when the writer starts (`last=0`)" in normalized
    assert "whose docstring" not in normalized
    assert (
        "The totals are for the settle route's weight gate, which PR #3818 adds and which is not merged yet."
    ) in normalized
    assert (
        "The edge serves, and the node takes its ring row, only once its writes of the three start lines have "
        "returned. A node whose lines never come fails at `StartStall`, and one that comes to its ring join at or "
        "after a quarter of `StartStall` (15 s), its lines late or anything else, fails there; neither takes its "
        "ring row, and it then exits as a stalled start does, whether or not its standard error still drains. A stop (`SIGTERM` or `SIGINT`; a `SIGUSR1` leave does not count) ends the wait at once, and the "
        "node takes no ring row."
    ) in normalized

    totals_entries = [
        ("fastpath edge pass total: ", EDGE_PASS_TOTAL_LINE),
        ("fastpath edge settle pass total: ", EDGE_SETTLE_PASS_TOTAL_LINE),
        ("fastpath edge heartbeat pass total: ", EDGE_HEARTBEAT_PASS_TOTAL_LINE),
    ]
    commands = re.findall(r"gcloud logging read '([^']+)'[^\n]*\n([^\n]+)", runbook)
    for prefix, entry in totals_entries:
        assert f"`{prefix}process=<id> started_ms=<ms> last=<0|1> at_ms=<ms> totals={{...}}`" in runbook
        msg = entry["jsonPayload"]["MESSAGE"]
        assert re.search(
            rf"{re.escape(prefix)}process=[0-9a-f]{{16}} started_ms=\d+ last=[01] at_ms=\d+ "
            r'totals=\{"passes":\d+,"aborted":\d+,"cut":\d+,"added":\{',
            msg,
        ), msg
        matching = [(q, flags) for q, flags in commands if f'jsonPayload.MESSAGE:"{prefix}"' in q]
        assert len(matching) == 1, (prefix, matching)
        query, flags = matching[0]
        limit_match = re.search(r"--limit=(\d+)", flags)
        assert limit_match is None or int(limit_match.group(1)) >= 1000, (prefix, flags)
        assert matches(query, entry), (query, entry)
        for other_prefix, other_entry in totals_entries:
            if other_prefix != prefix:
                assert not matches(query, other_entry), (query, other_entry)
        for period_entry in (EDGE_PASS_LINE, EDGE_SETTLE_PASS_LINE, EDGE_HEARTBEAT_PASS_LINE):
            assert not matches(query, period_entry), (query, period_entry)
        for severity in ("INFO", "DEFAULT", None):
            variant = {**entry, "severity": severity}
            for exclusion in EXCLUSIONS:
                assert not matches_either_way(_filter(exclusion), variant), (prefix, exclusion, severity)
            if severity is not None:
                assert not matches(_agent_rule(), _as_the_agent_reads_it(variant)), (prefix, severity)


# --- Pins on each exclusion --------------------------------------------------

def test_enclave_success_sampling_names_both_field_spellings() -> None:
    f = _filter("sample_enclave_success_lifecycle")
    lower, upper = _clauses(f, "message"), _clauses(f, "MESSAGE")
    assert lower, "the lowercase field the launcher actually exports must be matched"
    assert sorted(lower) == sorted(upper)
    assert set(lower) == {
        "enclave.request_accept",
        "enclave.request_start",
        "enclave.request_end",
        "enclave.invoke_attempt",
        "enclave.invoke_complete",
    }
    # Only successful ends and invokes are sampled; failures always stay.
    assert f.count('status=200 outcome=\\"ok\\"') == 2
    assert f.count('" outcome=ok "') == 4
    assert "sample(insertId, 0.9)" in f


def test_stage_d_heartbeats_keep_one_percent_and_only_success_lines() -> None:
    f = _filter("sample_enclave_stage_d_heartbeats")
    lines = {"enclave.stage_d_heartbeat_sent", "enclave.stage_d_heartbeat_accepted"}
    assert set(_clauses(f, "message")) == lines
    assert set(_clauses(f, "MESSAGE")) == lines
    assert "sample(insertId, 0.99)" in f
    assert "stage_d_cap" not in f and "refus" not in f and "fail" not in f


def test_every_exclusion_samples_rather_than_drops() -> None:
    assert EXCLUSIONS, "no exclusions found"
    for name in EXCLUSIONS:
        assert re.search(r"sample\(insertId, 0\.9{1,2}\)", _filter(name)), name


def test_edge_balancer_sampling_is_scoped_to_the_edge_and_keeps_failures() -> None:
    f = _filter("sample_edge_lb_request_successes")
    assert 'resource.labels.backend_service_name="tr-fastpath-edge-backend"' in f
    assert "AND severity<WARNING" in f
    assert "httpRequest.status<400" in f
    # 1 s, the edge's budget in docs/runbooks/fastpath-alerts.md (edge_decide_pass_slow).
    assert 'httpRequest.latency<"1s"' in f
    assert 'jsonPayload.statusDetails="response_sent_by_backend"' in f
    assert "NOT jsonPayload.previewSecurityPolicy:*" in f
    assert "sample(insertId, 0.9)" in f
    # The backend itself still logs every request: sampling there would
    # sample the failures too.
    backend = (ROOT / "infra/fastpath_edge_backend.tf").read_text()
    block = backend[backend.index('resource "google_compute_backend_service" "fastpath_edge"'):]
    assert "sample_rate" not in block


def test_terminal_c1_balancer_sampling_matches_edge_exclusion_and_logs_all_at_backend() -> None:
    edge = _filter("sample_edge_lb_request_successes")
    c1 = _filter(TERMINAL_C1_EXCLUSION)
    assert c1 == edge.replace("tr-fastpath-edge-backend", TERMINAL_C1)
    # Each guard removed in turn lets a kept terminal-c1 entry match.
    for pattern, entry in (
        (r"\n\s*AND severity<WARNING", {**lb(200, "0.183s", backend=TERMINAL_C1), "severity": "WARNING"}),
        (r"\n\s*AND httpRequest\.status<400", {**lb(504, "0.183s", backend=TERMINAL_C1), "severity": "INFO"}),
        (r'\n\s*AND httpRequest\.latency<"1s"', lb(200, "1.0s", backend=TERMINAL_C1)),
        (r'\n\s*AND jsonPayload\.statusDetails="response_sent_by_backend"',
         lb(200, "0.183s", "client_disconnected_after_partial_response", backend=TERMINAL_C1)),
        (r"\n\s*AND NOT jsonPayload\.previewSecurityPolicy:\*",
         lb(200, "0.100s", backend=TERMINAL_C1, previewSecurityPolicy={"outcome": "DENY"})),
    ):
        loose = _loosened(c1, pattern)
        assert not matches_either_way(c1, entry), entry
        assert matches_either_way(loose, entry), entry
    # The backend logs every request so failures are never sampled out before Logging.
    backend = (ROOT / "infra/control_terminal_backend.tf").read_text()
    assert re.search(r"\bsample_rate\s*=\s*1\.0(?:\s|$)", backend)


def test_both_backends_keep_heartbeat_failures_slow_calls_and_sample_quick_successes() -> None:
    """Both backends log every heartbeat at the backend and keep every >= 400,
    every >= 1 s call, every answer the backend did not send, and 10% of quick
    successes in Cloud Logging."""
    hb_url = "https://trustedrouter.com/internal/gateway/heartbeat"

    def hb_lb(
        status: int | None, latency: str, details: str = "response_sent_by_backend",
        *, backend: str, severity: str | None = None,
    ) -> dict[str, Any]:
        entry = lb(status, latency, details, backend=backend)
        entry["httpRequest"]["requestUrl"] = hb_url
        if severity is not None:
            entry["severity"] = severity
        return entry

    for backend, exclusion_name in (
        ("tr-fastpath-edge-backend", "sample_edge_lb_request_successes"),
        (TERMINAL_C1, TERMINAL_C1_EXCLUSION),
    ):
        exclusion = _filter(exclusion_name)
        assert "sample(insertId, 0.9)" in exclusion
        # Quick successes sent by the backend are sampled 90% (keeping 10%).
        for quick in (
            hb_lb(200, "0.183s", backend=backend),
            hb_lb(200, "0.999s", backend=backend),
        ):
            assert matches(exclusion, quick), (backend, quick)
        # Every >= 400, every >= 1 s call, and every non-backend-sent answer stays whole.
        kept = [
            hb_lb(400, "0.050s", backend=backend, severity="INFO"),
            hb_lb(401, "0.050s", backend=backend),
            hb_lb(409, "0.050s", backend=backend),
            hb_lb(429, "0.001s", "denied_by_security_policy", backend=backend),
            hb_lb(500, "0.100s", backend=backend, severity="INFO"),
            hb_lb(502, "0.050s", backend=backend),
            hb_lb(503, "0.050s", backend=backend),
            hb_lb(504, "24.000s", "backend_timeout", backend=backend),
            hb_lb(200, "1.0s", backend=backend),
            hb_lb(200, "2.5s", backend=backend),
            hb_lb(502, "0.005s", "failed_to_connect_to_backend", backend=backend),
            hb_lb(503, "0.005s", "failed_to_pick_backend", backend=backend),
            hb_lb(200, "0.200s", "client_disconnected_after_partial_response", backend=backend),
            hb_lb(None, "0.050s", "client_disconnected_before_any_response", backend=backend),
        ]
        for entry in kept:
            for name in EXCLUSIONS:
                assert not matches_either_way(_filter(name), entry), (backend, name, entry)

    # Confirm both backends' Terraform configs log every request without sampling.
    edge_tf = (ROOT / "infra/fastpath_edge_backend.tf").read_text(encoding="utf-8")
    edge_block = edge_tf[edge_tf.index('resource "google_compute_backend_service" "fastpath_edge"'):]
    assert re.search(r"log_config\s*\{\s*enable\s*=\s*true\s*\}", edge_block)
    assert "sample_rate" not in edge_block
    c1_tf = (ROOT / "infra/control_terminal_backend.tf").read_text(encoding="utf-8")
    assert re.search(r"log_config\s*\{[^}]*enable\s*=\s*true[^}]*sample_rate\s*=\s*1\.0", c1_tf, re.DOTALL)


def test_static_site_sampling_is_scoped_to_the_two_site_backends() -> None:
    f = _filter(STATIC_SITE)
    assert 'logName="projects/quill-cloud-proxy/logs/requests"' in f
    assert 'resource.type="http_load_balancer"' in f
    backends = re.search(r"resource\.labels\.backend_service_name=\(([^)]*)\)", f)
    assert backends and set(re.findall(r'"([^"]+)"', backends.group(1))) == {EXCHANGE, PUBLIC}
    # Answered by the backend or by Cloud CDN; client disconnects, byte range
    # forms and the balancer's own failures stay whole.
    details = re.search(r"jsonPayload\.statusDetails=\(([^)]*)\)", f)
    assert details and set(re.findall(r'"([^"]+)"', details.group(1))) == {
        "response_sent_by_backend", "response_from_cache", "response_from_cache_validated",
    }
    # 1 s, the edge exclusion's bound.
    assert 'httpRequest.latency<"1s"' in f
    assert "sample(insertId, 0.9)" in f


def test_tdx_quote_sampling_keeps_every_boot_report() -> None:
    f = _filter("sample_tdx_quote_events")
    assert "jsonPayload.tdxLaunchAttestationReportEvent:*" in f
    assert "NOT jsonPayload.earlyBootReportEvent:*" in f
    assert "NOT jsonPayload.lateBootReportEvent:*" in f
    assert "severity<=NOTICE" in f
    assert "policyEvaluationPassed" not in f
    assert "sample(insertId, 0.9)" in f


def test_access_line_sampling_keeps_only_2xx_and_3xx() -> None:
    f = _filter("sample_control_plane_access_successes")
    assert "run.googleapis.com%2Fstdout" in f
    assert "AND severity<WARNING" in f
    assert re.search(r'textPayload=~"\^INFO: .* \[23\]\[0-9\]\[0-9\] "', f)
    assert "sample(insertId, 0.9)" in f


def test_routine_line_sampling_names_only_info_lines_and_their_success_forms() -> None:
    f = _filter("sample_control_plane_routine_lines")
    assert 'resource.labels.service_name="trusted-router"' in f
    assert "AND severity<WARNING" in f
    prefixes = re.findall(r'textPayload:"((?:INFO|WARNING|ERROR) [^"]+)"', f)
    assert prefixes and all(p.startswith("INFO trusted_router.") for p in prefixes)
    for guard in ('" success=True "', '" total_ms=[0-9]{1,3}[.][0-9] "', '" commit_path=one_commit "',
                  '" spanner_ms=[0-9]{1,3}[.][0-9] index_ms=[0-9]{1,3}[.][0-9] attempts=1$"',
                  "source=gateway declared=gateway ", "reason=key_cap "):
        assert guard in f, guard
    # Its routine form is also the form it logs when the transaction raises.
    assert "speculation" not in f
    for read_elsewhere in ("billing.", "metric=", "fastpath.", "client_observed", "terminal won", "verdict compared"):
        assert read_elsewhere not in f, read_elsewhere
    assert "sample(insertId, 0.9)" in f


def test_agent_parse_warning_sampling_is_scoped_to_the_collector_and_keeps_one_percent() -> None:
    f = _filter(AGENT_WARNINGS)
    assert 'logName="projects/quill-cloud-proxy/logs/fastpath_journal"' in f
    assert 'resource.type="gce_instance"' in f
    assert f'labels.unit="{COLLECTOR_UNIT}"' in f
    assert "AND severity<WARNING" in f
    assert 'jsonPayload.MESSAGE:"ParseJSON("' in f
    # 1%: the sample is only evidence that a node still warns.
    assert "sample(insertId, 0.99)" in f
    assert "fastpath_alert" not in f and SERVICE_UNIT not in f


def _agent_warning_pattern() -> str:
    found = re.search(r'jsonPayload\.MESSAGE=~"([^"]+)"', _filter(AGENT_WARNINGS))
    assert found
    return found.group(1)


def test_agent_parse_warning_pattern_names_the_level_and_the_message() -> None:
    pattern = _agent_warning_pattern()
    # No backslash: Cloud Logging hands RE2 the pattern as written, so one
    # would be RE2's and two would match a backslash; and the startup script
    # carries the same pattern through a heredoc and YAML. Each `.` stands
    # for a tab, and RE2 and Python read the pattern alike.
    assert "\\" not in pattern and "$" not in pattern
    line = parse_warning()["jsonPayload"]["MESSAGE"]
    assert re.search(pattern, line)
    assert re.search(pattern, parse_warning(caller="ottl@v0.162.0/parser.go:483")["jsonPayload"]["MESSAGE"])
    for other in (
        line.replace("\twarn\t", "\terror\t"),
        line.replace("\twarn\t", "\twarning\t"),
        line.replace("\twarn\t", "\tinfo\t"),
        line.replace("failed to execute statement", "failed to execute"),
        "fastpath: " + line,
    ):
        assert not re.search(pattern, other), other


def _agent_rule() -> str:
    """The exclude_logs rule a node created from today's startup script runs."""
    import yaml

    script = (ROOT / "infra/fastpath_node_startup.sh.tftpl").read_text()
    agent = re.search(r"<<'AGENT'\n(.*?)\nAGENT\n", script, re.S)
    assert agent
    (rule,) = yaml.safe_load(agent.group(1))["logging"]["processors"]["fastpath_agent_parse_warnings"]["match_any"]
    return str(rule)


def _as_the_agent_reads_it(entry: dict[str, Any]) -> dict[str, Any]:
    """The journal record the agent's exclude_logs sees: before parse_json, and
    before fastpath_fields moves _SYSTEMD_UNIT into labels.unit."""
    payload = dict(entry["jsonPayload"])
    if "MESSAGE" not in payload:
        # A JSON line, which the journal held as text.
        payload = {"MESSAGE": json.dumps(payload), "PRIORITY": payload.get("PRIORITY", "6")}
    payload["_SYSTEMD_UNIT"] = entry["labels"]["unit"]
    return {"jsonPayload": payload, "severity": entry["severity"]}


def test_the_agent_drops_what_the_exclusion_samples_and_ships_the_rest() -> None:
    """A node created from today's startup script gives the agent a rule
    that drops each of the same warnings before parse_json, so it never
    warns about it again. The rule is the exclusion's pattern and statement guard, word for
    word, on the unit's journal field; it has no severity guard, unlike the
    exclusion, since the collector's lines are its stdout, which journald
    records at INFO. The agent compares `=` without case,
    which this evaluator does not; the fixtures spell the unit as journald
    does."""
    rule = _agent_rule()
    assert rule == (
        f'jsonPayload._SYSTEMD_UNIT = "{COLLECTOR_UNIT}"'
        f' AND jsonPayload.MESSAGE =~ "{_agent_warning_pattern()}"'
        ' AND jsonPayload.MESSAGE : "ParseJSON("'
    )
    for entry in SAMPLED[AGENT_WARNINGS]:
        assert matches(rule, _as_the_agent_reads_it(entry)), entry
    for entry in JOURNAL_KEPT + JOURNAL_READ:
        assert not matches(rule, _as_the_agent_reads_it(entry)), entry


# --- The boot integrity alert (infra/boot_integrity_alert.tf) -----------------

def _alert_filter() -> str:
    return _heredoc(ALERT_TF, ALERT_TF.index("condition_matched_log"))


@pytest.mark.parametrize("entry,pages", [
    (integrity("lateBootReportEvent", policyEvaluationPassed=False), True),
    (integrity("earlyBootReportEvent", policyEvaluationPassed=False), True),
    (integrity("lateBootReportEvent"), True),
    (integrity("lateBootReportEvent", policyEvaluationPassed=True), False),
    (integrity("earlyBootReportEvent", policyEvaluationPassed=True), False),
    (integrity("tdxLaunchAttestationReportEvent"), False),
    (integrity("startupEvent"), False),
])
def test_boot_integrity_alert_pages_on_a_report_that_did_not_pass(entry: dict[str, Any], pages: bool) -> None:
    assert matches(_alert_filter(), entry) is pages


def test_boot_integrity_alert_reaches_the_security_channel_at_a_bounded_rate() -> None:
    assert "data.google_monitoring_notification_channel.security_alerts.name" in ALERT_TF
    assert 'period = "3600s"' in ALERT_TF
    assert "compute.googleapis.com%2Fshielded_vm_integrity" in _alert_filter()
