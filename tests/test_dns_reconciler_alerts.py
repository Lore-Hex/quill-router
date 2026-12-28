"""The DNS reconciler's failure and stall alerts (infra/dns_reconciler_alerts.tf).

The lines are written by quill-cloud-proxy's tools/reconcile-enclave-dns.py,
which this repository cannot import, so samples of them are written out below
in the shape the job's log carries them, with addresses, instance and
execution names and counts replaced by placeholders.

What is held here: the fatal filter is the anchored `[FAIL]` expression,
confined to the reconciler's job, and matches the pass-ending guards but not
the routine per-instance line; the completion filter matches a finished pass
and nothing a failed or skipped execution writes; the fatal policy notifies on
the first line; the stall policy notifies after ten minutes without a finished
pass; both use the security channel; nothing in the file can run into the
retest-window limit; and the stall policy's arming limit is written down where
whoever applies looks for it (infra/README.md).
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TERRAFORM = ROOT / "infra" / "dns_reconciler_alerts.tf"
BALANCER_ALERTS = ROOT / "infra" / "gateway_balancer_alerts.tf"
SECURITY_CHANNEL = "[data.google_monitoring_notification_channel.security_alerts.name]"
LOOKBACK_LIMIT_SECONDS = 25 * 3600

# sys.exit("[FAIL] ...") in the reconciler's pass: the entry's textPayload.
FATAL = [
    "[FAIL] only 1 healthy (< MIN_HEALTHY=2); refusing to shrink DNS",
    "[FAIL] no running enclave instances discovered",
    "[FAIL] trust digest set looks wrong: ''",
]
# The line every finished pass writes as it hands its lease back.
COMPLETED = [
    "reconcile: single-flight released into cooldown for 1.5s",
    "reconcile: single-flight released into cooldown for 0.0s",
]
# Lines of the same job that are neither.
OTHER = [
    "  [FAIL] europe-west4   <address>  <instance>",
    "  [ok ] us-central1    <address>  <instance>",
    "  [probe-error] <address>: TimeoutError: timed out",
    "reconcile: single-flight released into failure cooldown for 1.5s",
    "reconcile: single-flight acquired owner=<execution>",
    "reconcile: single-flight skip; owner=<execution> state=running expires_in=1.5s",
    "reconcile: single-flight contention; another execution won",
    "reconcile: balancer setting is mixed; verified with <n> attested instance(s) behind it",
    "reconcile: BALANCER WITHDRAWN (setting mixed): an instance behind the balancer was not attested"
    " in this pass. Publishing instance addresses.",
    "reconcile: REFUSED: persistent drains changed during this pass: us-west1 (rollout:1) -> <none>.",
    "reconcile: canonical api.trustedrouter.com. already correct (<n> A)",
    "reconcile: NYTE certificate delegation failed: gcloud dns record-sets list failed after <n> attempts",
    "Container called exit(1).",
]


def uncommented(text: str) -> str:
    return re.sub(r"^\s*#.*$", "", text, flags=re.MULTILINE)


def source() -> str:
    return uncommented(TERRAFORM.read_text(encoding="utf-8"))


def hcl_string(literal: str) -> str:
    """The value of an HCL string literal's body (only the escapes used here)."""
    return re.sub(r"\\(.)", r"\1", literal)


def filters(text: str) -> dict[str, str]:
    """Each filter of local.dns_reconciler_filters, as Cloud Logging receives it."""
    job = re.search(r"^  dns_reconciler_job_filter = join\(\" AND \", \[\n(.*?)^  \]\)$", text, re.MULTILINE | re.DOTALL)
    assert job is not None, "local.dns_reconciler_job_filter is not a join of literals"
    job_terms = [hcl_string(term) for term in re.findall(r'^\s*"(.+)",$', job.group(1), re.MULTILINE)]
    reconciler = re.search(r'^\s*gateway_balancer_reconciler_job\s*=\s*"([^"]+)"$', uncommented(BALANCER_ALERTS.read_text(encoding="utf-8")), re.MULTILINE)
    assert reconciler is not None
    job_filter = " AND ".join(job_terms).replace("${local.gateway_balancer_reconciler_job}", reconciler.group(1))
    block = re.search(r"^  dns_reconciler_filters = \{\n(.*?)^  \}", text, re.MULTILINE | re.DOTALL)
    assert block is not None, "local.dns_reconciler_filters is not a map literal"
    out = {}
    for kind, body in re.findall(r'^\s*(\w+)\s*=\s*"((?:[^"\\]|\\.)*)"$', block.group(1), re.MULTILINE):
        assert body.startswith("${local.dns_reconciler_job_filter} AND "), kind
        out[kind] = hcl_string(body).replace("${local.dns_reconciler_job_filter}", job_filter)
    return out


def payload_test(filter_text: str) -> tuple[str, str]:
    """The textPayload term of a filter: its operator and its quoted operand."""
    match = re.search(r'textPayload(=~|:)"((?:[^"\\]|\\.)*)"$', filter_text)
    assert match is not None, filter_text
    return match.group(1), match.group(2)


def matches(filter_text: str, line: str) -> bool:
    operator, operand = payload_test(filter_text)
    if operator == "=~":
        # Cloud Logging hands the operand to RE2; this one uses nothing that
        # Python's re reads differently.
        return re.search(operand, line) is not None
    return operand in line


def resource(text: str, kind: str, name: str) -> str:
    match = re.search(rf'^resource "{kind}" "{name}" \{{\n(.*?)^\}}', text, re.MULTILINE | re.DOTALL)
    assert match is not None, f"{kind}.{name} is not declared"
    return match.group(1)


def attribute(block: str, name: str) -> list[str]:
    return [value.strip() for value in re.findall(rf"^\s*{name}\s*=\s*(.+)$", block, re.MULTILINE)]


def metric_filter(policy: str) -> list[str]:
    found = re.search(r'^      filter = join\(" AND ", \[\n(.*?)^      \]\)$', policy, re.MULTILINE | re.DOTALL)
    assert found is not None
    return [line.strip() for line in found.group(1).splitlines()]


def seconds(value: str) -> int:
    match = re.fullmatch(r'"(\d+)s"', value)
    assert match is not None, value
    return int(match.group(1))


def test_the_filters_are_these_exact_strings() -> None:
    assert filters(source()) == {
        "fatal": 'resource.type="cloud_run_job" AND resource.labels.job_name="enclave-dns-reconciler"'
        ' AND textPayload=~"^\\[FAIL\\] "',
        "completed": 'resource.type="cloud_run_job" AND resource.labels.job_name="enclave-dns-reconciler"'
        ' AND textPayload:"reconcile: single-flight released into cooldown "',
    }


def test_the_fatal_filter_matches_the_guards_and_not_the_instance_lines() -> None:
    fatal = filters(source())["fatal"]
    everything = [*FATAL, *COMPLETED, *OTHER]
    assert [line for line in everything if matches(fatal, line)] == FATAL
    # The routine line differs only by its indent: the anchor is what keeps
    # it out.
    assert "[FAIL] " in OTHER[0]
    assert payload_test(fatal) == ("=~", "^\\[FAIL\\] ")


def test_the_completion_filter_matches_a_finished_pass_only() -> None:
    completed = filters(source())["completed"]
    everything = [*FATAL, *COMPLETED, *OTHER]
    assert [line for line in everything if matches(completed, line)] == COMPLETED
    # Ends in a space, so "cooldown" is the whole word, and is not the
    # balancer's verdict, which is absent whenever the setting is off.
    assert payload_test(completed)[1].endswith(" ")
    assert "balancer" not in completed


def test_the_metrics_count_those_lines() -> None:
    text = source()
    for name, kind in (("dns_reconciler_fatal", "fatal"), ("dns_reconciler_pass_completed", "completed")):
        metric = resource(text, "google_logging_metric", name)
        assert attribute(metric, "name") == [f'"{name}"']
        assert attribute(metric, "filter") == [f'local.dns_reconciler_filters["{kind}"]']
        assert attribute(metric, "metric_kind") == ['"DELTA"']
        assert attribute(metric, "value_type") == ['"INT64"']


def test_a_fatal_line_notifies_at_once() -> None:
    policy = resource(source(), "google_monitoring_alert_policy", "dns_reconciler_fatal")
    assert metric_filter(policy) == [
        '"resource.type = \\"cloud_run_job\\"",',
        '"metric.type = \\"logging.googleapis.com/user/${google_logging_metric.dns_reconciler_fatal.name}\\"",',
    ]
    assert len(re.findall(r"^\s*condition_threshold \{$", policy, re.MULTILINE)) == 1
    assert attribute(policy, "comparison") == ['"COMPARISON_GT"']
    assert attribute(policy, "threshold_value") == ["0"]
    assert attribute(policy, "duration") == ['"0s"']
    assert attribute(policy, "auto_close") == ['"1800s"']
    assert attribute(policy, "per_series_aligner") == ['"ALIGN_SUM"']
    assert attribute(policy, "cross_series_reducer") == ['"REDUCE_SUM"']
    assert attribute(policy, "severity") == ['"CRITICAL"']
    assert "enabled" not in policy
    assert attribute(policy, "notification_channels") == [SECURITY_CHANNEL]


def test_the_fatal_page_says_how_to_get_off_the_balancer_below_the_floor() -> None:
    # Below the floor the pass takes the balancer's address out only from a
    # record that also holds instances (`mixed`). A record that is the
    # balancer alone (`only`) stays, and `off` publishes nothing there: the
    # page has to send whoever reads it to the runbook's hand publish.
    policy = resource(source(), "google_monitoring_alert_policy", "dns_reconciler_fatal")
    content = attribute(policy, "content")
    assert len(content) == 1
    for phrase in ("`mixed`", "`only`", "`off` alone publishes nothing", '\\"Below the floor, by hand\\"', "${local.dns_reconciler_runbook}"):
        assert phrase in content[0], phrase


def test_the_stall_page_covers_the_names_a_hand_publish_leaves() -> None:
    # The runbook's hand publish writes the canonical record and its mirror;
    # NYTE's plain name is reconciled by every pass that runs, so with no
    # pass running it keeps whatever the last one left. A guard that stops
    # before any name is reconciled leaves it the same way.
    stalled = resource(source(), "google_monitoring_alert_policy", "dns_reconciler_stalled")
    content = attribute(stalled, "content")
    assert len(content) == 1
    for phrase in (
        "api.nytokenexchange.com (zone exchange-nytokenexchange-com)",
        "execute the job once by hand",
        "read `owner=` and `expires_in=`",
        '\\"Below the floor, by hand\\"',
    ):
        assert phrase in content[0], phrase
    assert "expires on its own" not in content[0]
    fatal = resource(source(), "google_monitoring_alert_policy", "dns_reconciler_fatal")
    assert "api.nytokenexchange.com included" in attribute(fatal, "content")[0]


def test_ten_minutes_without_a_finished_pass_notifies() -> None:
    policy = resource(source(), "google_monitoring_alert_policy", "dns_reconciler_stalled")
    assert metric_filter(policy) == [
        '"resource.type = \\"cloud_run_job\\"",',
        '"metric.type = \\"logging.googleapis.com/user/${google_logging_metric.dns_reconciler_pass_completed.name}\\"",',
    ]
    assert len(re.findall(r"^\s*condition_absent \{$", policy, re.MULTILINE)) == 1
    assert "condition_threshold" not in policy
    assert attribute(policy, "duration") == ['"600s"']
    # Auto-close counts time without data, which for an absence condition is
    # the stall itself; at the maximum it cannot close an open stall.
    assert attribute(policy, "auto_close") == ['"604800s"']
    # One-minute points, so the ten minutes are the wait and not ten more.
    assert attribute(policy, "alignment_period") == ['"60s"']
    assert attribute(policy, "per_series_aligner") == ['"ALIGN_SUM"']
    assert attribute(policy, "cross_series_reducer") == ['"REDUCE_SUM"']
    assert attribute(policy, "severity") == ['"CRITICAL"']
    assert "enabled" not in policy
    assert attribute(policy, "notification_channels") == [SECURITY_CHANNEL]


def test_both_use_the_channel_of_the_balancers_emergency_page() -> None:
    emergency = resource(
        uncommented(BALANCER_ALERTS.read_text(encoding="utf-8")),
        "google_monitoring_alert_policy",
        "gateway_balancer_emergency",
    )
    assert attribute(emergency, "notification_channels") == [SECURITY_CHANNEL]
    text = source()
    assert attribute(text, "notification_channels") == [SECURITY_CHANNEL, SECURITY_CHANNEL]


def test_no_condition_can_hit_the_retest_window_limit() -> None:
    text = source()
    assert "condition_prometheus_query_language" not in text
    assert "condition_monitoring_query_language" not in text
    for name in ("alignment_period", "duration"):
        for value in attribute(text, name):
            assert seconds(value) <= LOOKBACK_LIMIT_SECONDS, (name, value)


def test_the_file_declares_these_four_and_names_no_address() -> None:
    text = source()
    assert sorted(re.findall(r'^resource "([^"]+)" "([^"]+)" \{', text, re.MULTILINE)) == [
        ("google_logging_metric", "dns_reconciler_fatal"),
        ("google_logging_metric", "dns_reconciler_pass_completed"),
        ("google_monitoring_alert_policy", "dns_reconciler_fatal"),
        ("google_monitoring_alert_policy", "dns_reconciler_stalled"),
    ]
    assert not re.search(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", TERRAFORM.read_text(encoding="utf-8"))


def test_the_stall_policys_arming_check_is_written_down() -> None:
    # A metric-absence condition watches only a series it has seen since the
    # policy was made or changed, so an apply during a stall leaves it silent.
    # The Terraform says so and points at the check; the README holds it.
    raw = TERRAFORM.read_text(encoding="utf-8")
    assert "infra/README.md, \"After an apply\"" in " ".join(raw.replace("#", " ").split())
    readme = (ROOT / "infra" / "README.md").read_text(encoding="utf-8")
    section = readme.split("## After an apply\n", 1)
    assert len(section) == 2, "infra/README.md has no After an apply section"
    body = " ".join(section[1].split("\n## ", 1)[0].split())
    assert "google_monitoring_alert_policy.dns_reconciler_stalled" in body
    assert "logging.googleapis.com/user/dns_reconciler_pass_completed" in body
    assert "do not count on the stall alert until it does" in body


def quoted_tool_commands(text: str) -> list[str]:
    """The backticked spans that name a Python tool.

    The spans are paired first, each on one line, and only then filtered: a
    pattern that looks for a tool path between any two backticks resumes at
    the closing backtick of a span without one, and captures the prose up to
    the next opening backtick instead, across lines too.
    """
    return [span for span in re.findall(r"`([^`\n]+)`", text) if re.search(r"tools/\S*\.py\b", span)]


def test_quoted_tool_commands_pairs_the_backticks() -> None:
    text = "Read `mode` first; tools/prose.py is no command.\nThen `python3 tools/x.py --apply`, and `ok`."
    assert quoted_tool_commands(text) == ["python3 tools/x.py --apply"]
    assert quoted_tool_commands("`a`\ntools/prose.py\n`b`") == []


def test_every_quoted_tool_command_runs_through_python3() -> None:
    # The quill-cloud-proxy tools are not executable (mode 0644) and every
    # caller there runs them with python3, so a command pasted from the page
    # must say so or it fails with "Permission denied".
    commands = quoted_tool_commands(source())
    assert commands
    for command in commands:
        assert command.startswith("python3 tools/"), command
