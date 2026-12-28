"""W7's alerting, held to what the nodes write (infra/fastpath_alerts.tf,
the service's alert line, the node's log agent, the alert kinds and their
runbook)."""

from __future__ import annotations

import re
import subprocess
from datetime import timedelta
from pathlib import Path

import pytest

from tests.test_fastpath_p1 import _active_terraform

ROOT = Path(__file__).resolve().parents[1]
FASTPATH = ROOT / "infra" / "fastpath.tf"
POLICIES = ROOT / "infra" / "fastpath_alerts.tf"
SECOND_REGION = ROOT / "infra" / "fastpath_second_region.tf"


def _read(*parts: str) -> str:
    return ROOT.joinpath(*parts).read_text(encoding="utf-8")


def _tf(path: Path) -> str:
    """What a Terraform file says: without its comments, wherever they stand, and
    without the lines that were one."""
    text = path.read_text(encoding="utf-8")
    assert "/*" not in text, f"{path.name}: a block comment can hide a resource, and these files have none"
    written, said = text.splitlines(), _active_terraform(text).splitlines()
    assert len(written) == len(said)
    return "".join(
        f"{line if line == whole else line.rstrip()}\n" for whole, line in zip(written, said, strict=True)
        if line.strip() or not whole.strip()
    )


def _resource(tf: str, kind: str, name: str) -> str:
    """One resource's block, through the next top-level closing brace."""
    start = tf.index(f'resource "{kind}" "{name}" {{')
    end = tf.find("\n}\n", start)
    assert end > start
    return tf[start:end]


def _retention_seconds(block: str) -> int:
    (seconds,) = re.findall(r'^\s+message_retention_duration\s+=\s+"(\d+)s"$', block, re.M)
    return int(seconds)


def _topic_expr(block: str) -> str:
    (topic,) = re.findall(r"^\s+topic\s+=\s+(.+)$", block, re.M)
    return topic.strip()


def _archive_retentions(fastpath: str) -> dict[str, tuple[str, int]]:
    """Each entry of google_pubsub_subscription.fastpath_archive's for_each:
    key -> (topic expression, retention seconds)."""
    assert len(re.findall(r'^resource "google_pubsub_subscription" "fastpath_archive" \{', fastpath, re.M)) == 1
    archive = _resource(fastpath, "google_pubsub_subscription", "fastpath_archive")
    assert re.search(r"^\s+topic\s+=\s+each\.value\.topic$", archive, re.M)
    assert re.search(r"^\s+message_retention_duration\s+=\s+each\.value\.retention$", archive, re.M)
    match = re.search(r"^\s+for_each\s+=\s+\{(.*?)\n  \}\n", archive, re.S | re.M)
    assert match, "fastpath_archive for_each parser expects one entry per line"
    entries = re.findall(
        r'^\s+"([^"]+)"\s+=\s+\{\s*topic\s+=\s+([^,]+),\s*retention\s+=\s+"(\d+)s"\s*\}$',
        match.group(1),
        re.M,
    )
    non_empty_lines = [line for line in match.group(1).splitlines() if line.strip()]
    assert len(entries) == len(non_empty_lines), (
        "fastpath_archive for_each parser expects one entry per line"
    )
    return {key: (topic.strip(), int(seconds)) for key, topic, seconds in entries}


def _threshold(policy: str) -> int:
    (value,) = re.findall(r"^\s+threshold_value\s+=\s+(\d+)$", policy, re.M)
    return int(value)


def _condition(policy: str) -> list[str]:
    """The one condition's lines but for its name, with single spaces."""
    assert "ignore_changes" not in policy, "Terraform would leave the live condition as it was"
    assert len(re.findall(r'^\s*(?:dynamic\s+"?)?conditions\b', policy, re.M)) == 1
    (block,) = re.findall(r"^  conditions \{\n(.*?)^  \}$", policy, re.M | re.S)
    said = [line for line in block.splitlines() if line.strip()]
    assert all(line.startswith("    ") for line in said)
    lines = [re.sub(r"(?<=\S) +", " ", line[4:]) for line in said]
    assert lines[0].startswith("display_name = ")
    return lines[1:]


def _around_the_condition(policy: str) -> list[str]:
    """A policy's other lines but for its text, with single spaces."""
    rest = re.sub(r"^  conditions \{\n.*?^  \}$", "", policy, flags=re.M | re.S)
    lines = [" ".join(line.split()) for line in rest.splitlines()[1:]
             if line.strip() and not line.startswith("    content ")]
    return [line for line in lines if line != "enabled = true"]  # As without it.


def _lag_condition(subscriptions: str, threshold: int, duration: str) -> list[str]:
    """Any one of the local's subscriptions, by itself, with a message older than the threshold."""
    return f"""
condition_threshold {{
  filter = join(" AND ", [
    "resource.type = \\"pubsub_subscription\\"",
    "metric.type = \\"pubsub.googleapis.com/subscription/oldest_unacked_message_age\\"",
    "resource.labels.subscription_id = one_of(${{join(", ", [for name in local.{subscriptions} : "\\"${{name}}\\""])}})",
  ])
  comparison = "COMPARISON_GT"
  threshold_value = {threshold}
  duration = "{duration}"
  aggregations {{
    alignment_period = "60s"
    per_series_aligner = "ALIGN_MAX"
  }}
  trigger {{
    count = 1
  }}
}}""".splitlines()[1:]


def _channels(tf: str) -> list[str]:
    """Whom the policies notify, each as its setting in force gives them, whole."""
    return [value.strip() for value in re.findall(r"^\s*notification_channels\s*=(.*)$", tf, re.M)]


def _policy_display_name(policy: str) -> str:
    (value,) = re.findall(r'^  display_name\s+=\s+"([^"]+)"$', policy, re.M)
    return value


def _policy_documentation(policy: str) -> str:
    block = re.search(r"documentation \{\n(.*?)\n  \}", policy, re.S)
    assert block
    (content,) = re.findall(r'^\s+content\s+=\s+"((?:[^"\\]|\\.)*)"$', block.group(1), re.M)
    return re.sub(r"\\(.)", r"\1", content)


def _local(tf: str, name: str) -> list[str]:
    """A local's whole value, a line each with single spaces, and there is one of
    that name: a longer name can end in it, and is another's."""
    (value,) = re.findall(rf"^  {name} *= *(.*(?:\n(?:    .*|  [\])}}].*)?$)*)", tf, re.M)
    return [" ".join(line.split()) for line in value.splitlines() if line.strip()]


def _local_list(tf: str, name: str) -> list[str]:
    first, *items, last = _local(tf, name)
    assert (first, last) == ("[", "]")
    return [item.rstrip(",") for item in items]


def test_the_alert_policy_matches_the_lines_the_nodes_write() -> None:
    import yaml

    policies = _tf(POLICIES)
    tf = _resource(policies, "google_monitoring_alert_policy", "fastpath_alert")
    startup = _read("infra", "fastpath_node_startup.sh.tftpl")
    service = _read("fastpath", "internal", "service", "service.go")
    # The agent's active pipeline reads the journal through the receiver
    # that names the log, and parses each line's MESSAGE as JSON, which
    # makes the line's labels the entry's.
    match = re.search(r"<<'AGENT'\n(.*?)\nAGENT\n", startup, re.S)
    assert match
    logging = yaml.safe_load(match.group(1))["logging"]
    assert logging["receivers"] == {"fastpath_journal": {"type": "systemd_journald"}}
    pipeline = logging["service"]["pipelines"]["fastpath"]
    assert pipeline["receivers"] == ["fastpath_journal"] and "fastpath_json" in pipeline["processors"]
    assert logging["processors"]["fastpath_json"] == {"type": "parse_json", "field": "MESSAGE"}
    # The one processor ahead of the parser drops the agent's own parse
    # warnings, a conjunction scoped to the collector's unit, so it cannot
    # drop a line of the service's, an alert among them.
    processors = pipeline["processors"]
    assert processors[: processors.index("fastpath_json")] == ["fastpath_agent_parse_warnings"]
    (rule,) = logging["processors"]["fastpath_agent_parse_warnings"]["match_any"]
    assert rule.startswith('jsonPayload._SYSTEMD_UNIT = "google-cloud-ops-agent-opentelemetry-collector.service" AND ')
    assert " OR " not in rule and "NOT " not in rule and "(" not in rule.replace('"ParseJSON("', "")
    assert '"logName=\\"projects/${local.gcp_project_id}/logs/fastpath_journal\\""' in tf
    # The service labels each alert with its kind and writes it at the
    # journal's err priority, which the agent maps to ERROR.
    # The auditor's alerts by their message's kind; the edge's decide shadow
    # and decide path name their own kinds through the same line.
    assert "writeAlertOf(w, subject, what, auditor.AlertKind(what))" in service
    assert "edgeAlert := func(kind, subject, what string) { writeAlertOf(alertOutput, subject, what, kind) }" in service
    assert "decideShadow = &edge.DecideShadowConfig{Cache: cache, Decides: s, Rows: s, Windows: s, Credit: s, Alert: edgeAlert}" in service
    assert "decide = &edge.DecideConfig{Cache: cache, Decides: s, Rows: s, Windows: s, Alert: edgeAlert}" in service
    assert '"logging.googleapis.com/labels": map[string]string{"fastpath_alert": kind}' in service
    assert 'fmt.Fprintln(w, "<3>"+string(line))' in service
    # A policy per kind, each matching all three parts at once: the log, its
    # kind's label and the severity, so an ordinary entry of the same log, or
    # another kind's, does not match.
    assert re.findall(r"^ *for_each *= *(.*)$", tf, re.M) == ["local.fastpath_alert_kinds"]
    assert tf.count("filter = join(") == 1 and 'filter = join(" AND ", [' in tf
    assert " OR " not in tf
    assert '"labels.fastpath_alert=\\"${each.key}\\""' in tf
    assert '"severity>=ERROR"' in tf
    # Every kind notifies at ERROR but the unnotified ones, an incident at
    # WARNING each: one unavailable period, never the sustained kind.
    assert _local(policies, "fastpath_alert_kinds_unnotified") == ["toset([", '"edge_decide_unavailable",', "])"]
    assert (
        'severity     = contains(local.fastpath_alert_kinds_unnotified, each.key) ? "WARNING" : "ERROR"'
    ) in tf
    assert (
        "notification_channels = contains(local.fastpath_alert_kinds_unnotified, each.key)"
        " ? [] : local.fastpath_alert_channels"
    ) in tf
    # A log-matched policy must carry a notification rate limit, which
    # terraform validate does not check and the API does.
    assert re.search(r'notification_rate_limit \{\n\s+period = "300s"\n\s+\}\n\s+auto_close = "1800s"', tf)


def test_every_alert_kind_has_a_policy_and_a_runbook_entry() -> None:
    alerts = _read("fastpath", "internal", "auditor", "alerts.go")
    kinds = re.findall(r'^\tAlert\w+:\s+"(\w+)",$', alerts, re.M)
    assert len(kinds) == len(re.findall(r"^\tAlert\w+\s+= ", alerts, re.M)) == 22
    assert 'return "other"' in alerts
    # The edge's decide shadow and decide path raise their own kinds through
    # the service's alert line (writeAlertOf): a const line each, or a line
    # of a const block, in any of the edge's files.
    edge_kinds = [
        kind
        for path in sorted((ROOT / "fastpath" / "internal" / "edge").glob("*.go"))
        if not path.name.endswith("_test.go")
        for kind in re.findall(
            r'^\s*(?:const\s+)?Alert\w+\s*(?:string\s*)?=\s*"(\w+)"', path.read_text(encoding="utf-8"), re.M)
    ]
    assert sorted(edge_kinds) == [
        "edge_decide_cap_unread",
        "edge_decide_pass_slow",
        "edge_decide_unavailable",
        "edge_decide_unavailable_sustained",
        "edge_decide_window_unread",
        "edge_funding_race",
        "edge_window_race",
        "edge_would_admit_python_refused",
    ]
    kinds += edge_kinds
    # The fleet audit gives its alerts their kinds itself, as the edge does:
    # the Kind constants of fleet.go.
    fleet = _read("fastpath", "internal", "auditor", "fleet.go")
    fleet_kinds = re.findall(r'^\tKind\w+\s+= "(\w+)"$', fleet, re.M)
    assert sorted(fleet_kinds) == ["fleet_audit_fault", "fleet_audit_stale"]
    assert "writeAlertOf(alertOutput, subject, what, kind)" in _read("fastpath", "internal", "service", "service.go")
    kinds += fleet_kinds
    # Each kind its own policy, so a kind that keeps firing cannot use up
    # another's daily notifications.
    policies = _tf(POLICIES)
    first, *listed, last = _local(policies, "fastpath_alert_kinds")
    assert (first, last) == ("toset([", "])")
    assert sorted(listed) == sorted(f'"{kind}",' for kind in [*kinds, "other"])
    runbook = _read("docs", "runbooks", "fastpath-alerts.md")
    for kind in [*kinds, "other"]:
        assert re.search(rf"^\| `{kind}` \| ", runbook, re.M), kind
    assert "## Retirement overdue" in runbook
    unavailable = re.search(r"^\| `edge_decide_unavailable` \| .*$", runbook, re.M)
    assert unavailable and "notifies no one (`fastpath_alert_kinds_unnotified`" in unavailable.group(0)
    # All nine alert policies point at the runbook, and the service's comment names it.
    assert policies.count("docs/runbooks/fastpath-alerts.md") == 11
    assert "docs/runbooks/fastpath-alerts.md" in _read("fastpath", "internal", "service", "service.go")


def test_no_file_of_the_settle_log_can_go_while_a_refill_may_need_it() -> None:
    """A refill reads files begun up to ten minutes before the lease's grant, and
    takes a lease until 31 days after it (design section 4.8)."""
    fastpath = _tf(FASTPATH)
    bucket = _resource(fastpath, "google_storage_bucket", "fastpath_archive")
    rule = re.search(
        r'^  dynamic "retention_policy" \{\n    for_each = each\.key == "settle-log" \? \[1\] : \[\]\n'
        r"    content \{\n      retention_period = (\d+) \* 24 \* 60 \* 60\n    \}\n  \}$",
        bucket,
        re.M,
    )
    assert rule and int(rule[1]) >= 32
    assert _archive_retentions(fastpath)["settle-log"][1] == 31 * 24 * 60 * 60


def test_the_lag_policy_watches_every_subscription_of_the_fast_path() -> None:
    fastpath = _tf(FASTPATH)
    subscriptions = re.findall(r'^resource "google_pubsub_subscription" "(\w+)"', fastpath, re.M)
    assert sorted(subscriptions) == ["fastpath_archive", "fastpath_auditor", "fastpath_stager"]
    tf = _tf(POLICIES)
    second = re.findall(r'^resource "google_pubsub_subscription" "(\w+)"', _tf(SECOND_REGION), re.M)
    assert sorted(second) == ["fastpath_second", "fastpath_second_archive"]
    for subscription in subscriptions + second:
        assert f"google_pubsub_subscription.{subscription}" in tf, subscription
    # The metric's subscription_id label is the short name ("auditor"), not
    # the resource's full ID (projects/P/subscriptions/auditor). The auditor's
    # has its own policies; the ten-minute one watches the rest.
    assert "google_pubsub_subscription.fastpath_stager.name," in tf
    assert _local_list(tf, "fastpath_auditor_subscriptions") == [
        "google_pubsub_subscription.fastpath_auditor.name",
        'google_pubsub_subscription.fastpath_second["auditor"].name',
    ]
    assert tf.count("google_pubsub_subscription.fastpath_auditor.name") == 1
    assert tf.count('google_pubsub_subscription.fastpath_second["auditor"].name') == 1
    assert "[for subscription in google_pubsub_subscription.fastpath_archive : subscription.name]" in tf
    assert not re.search(r"(fastpath_auditor|fastpath_stager|subscription)\.id\b", tf)
    # The condition itself: the fast path's subscriptions only, their oldest
    # message's age past the threshold, held for the duration.
    lag = _resource(tf, "google_monitoring_alert_policy", "fastpath_subscription_lag")
    assert lag.count("condition_threshold {") == 1
    assert '"resource.type = \\"pubsub_subscription\\""' in lag
    assert '"metric.type = \\"pubsub.googleapis.com/subscription/oldest_unacked_message_age\\""' in lag
    assert (
        '"resource.labels.subscription_id = one_of(${join(", ", '
        '[for name in local.fastpath_lag_subscriptions : "\\"${name}\\""])})"'
    ) in lag
    assert re.search(r'^\s+comparison\s+= "COMPARISON_GT"$', lag, re.M)
    assert re.search(r'^\s+duration\s+= "300s"$', lag, re.M)
    # An archive's oldest message waits up to its max_duration in the normal
    # course: the threshold sits past it, with room for Pub/Sub's writer to
    # fall behind in a burst. On 2026-12-06 it fell about seven
    # minutes (441 s) past a 300 s window and paged; nine minutes of room
    # (a 60 s window, the least Pub/Sub allows) holds that. Read from the
    # archive subscription's own block, as an assignment: a commented-out
    # line would leave the provider's default, 300 s.
    archive = _resource(fastpath, "google_pubsub_subscription", "fastpath_archive")
    (max_duration,) = re.findall(r'^\s+max_duration\s+=\s+"(\d+)s"\s*$', archive, re.M)
    threshold = _threshold(lag)
    assert threshold == 600 > int(max_duration)
    assert int(max_duration) >= 60
    assert threshold - int(max_duration) >= 540
    # The writer acknowledges a file's messages only once it is written, so
    # the deadline must cover the window.
    (deadline,) = re.findall(r"^\s+ack_deadline_seconds\s+=\s+(\d+)\s*$", archive, re.M)
    assert int(deadline) >= int(max_duration)
    # One series past the threshold is enough: any one subscription's.
    assert re.search(r"trigger \{\n\s+count = 1\n\s+\}", lag)


def test_the_channels_are_read_not_managed() -> None:
    """The channel is the reliability scripts'; a second manager would
    mint duplicates (gcp_security_baseline_check.sh flags them)."""
    tf = _tf(POLICIES)
    assert 'resource "google_monitoring_notification_channel"' not in tf
    assert tf.count('data "google_monitoring_notification_channel"') == 1
    for script in ("gateway_reliability.sh", "clickhouse_reliability.sh"):
        assert 'ALERT_CHANNEL_DISPLAY_NAME:-TrustedRouter Spanner on-call}' in _read("scripts", "deploy", script)
    assert 'display_name = "TrustedRouter Spanner on-call"' in tf
    # The on-call channel alone is the list every policy notifies: ten
    # policies always, the per-kind one but for its unnotified kinds.
    assert _local_list(tf, "fastpath_alert_channels") == [
        "data.google_monitoring_notification_channel.fastpath_oncall.name"]
    by_kind = "contains(local.fastpath_alert_kinds_unnotified, each.key) ? [] : local.fastpath_alert_channels"
    assert sorted(_channels(tf)) == [by_kind, *["local.fastpath_alert_channels"] * 10]


def test_the_auditor_has_its_own_tighter_policies() -> None:
    """A member whose commits are wedged holds its leases' keys shut
    (2026-10-26): the auditor's subscription is watched at two minutes, held
    for one, and for messages waiting while none is acked."""
    tf = _tf(POLICIES)
    lag = _resource(tf, "google_monitoring_alert_policy", "fastpath_auditor_lag")
    no_acks = _resource(tf, "google_monitoring_alert_policy", "fastpath_auditor_no_acks")
    # Whole: another clause, or one series made of two, would leave a region out.
    assert _condition(lag) == _lag_condition("fastpath_auditor_subscriptions", 120, "60s")
    # Past the commit watchdog's minute (auditor.CommitStall), after which
    # a wedged member's records go to the others, and well under the
    # ten minutes the archives need.
    stall = re.search(r"^const CommitStall = (\d+) \* time.Second$", _read("fastpath", "internal", "auditor", "runtime.go"), re.M)
    assert stall and int(stall.group(1)) < _threshold(lag) == 120 < 600
    selector = (
        '{monitored_resource="pubsub_subscription",'
        'subscription_id=~"${join("|", local.fastpath_auditor_subscriptions)}"}'
    )
    # Messages waiting at each reading of the window, kept unless a nonzero ack
    # rate in the same window matches them: an absent ack series fires as a zero one.
    assert [line.strip() for line in _condition(no_acks)] == [
        "condition_prometheus_query_language {",
        "query = <<-EOT",
        f"min_over_time(pubsub_googleapis_com:subscription_num_undelivered_messages{selector}[5m]) > 0",
        "unless on (subscription_id)",
        f"sum by (subscription_id) (rate(pubsub_googleapis_com:subscription_ack_message_count{selector}[5m])) > 0",
        "EOT",
        'evaluation_interval = "60s"',
        "}",
    ]
    runbook = _read("docs", "runbooks", "fastpath-alerts.md")
    # Whole: each is on, is one, and pages whoever is on call.
    others = _resource(tf, "google_monitoring_alert_policy", "fastpath_subscription_lag")
    for policy, name in ((lag, "auditor lag"), (no_acks, "auditor acknowledges nothing"), (others, "subscription lag")):
        assert _around_the_condition(policy) == [
            "project = local.gcp_project_id", f'display_name = "TR Fast path: {name}"', 'combiner = "OR"', 'severity = "ERROR"',
            "alert_strategy {", 'auto_close = "1800s"', "}", "documentation {", 'mime_type = "text/markdown"', "}",
            "notification_channels = local.fastpath_alert_channels",
        ]
        assert "docs/runbooks/fastpath-alerts.md" in _policy_documentation(policy)
        assert f"TR Fast path: {name}" in runbook


@pytest.mark.parametrize("fails", ["", "gcloud", "curl"])
def test_the_no_acks_policy_is_asked_by_hand_as_the_policy_asks(tmp_path: Path, fails: str) -> None:
    """The runbook's commands, in one shell: the first half's query, and then the
    whole one's by the same curl. What Monitoring gets is the policy's."""
    policy = _condition(_resource(_tf(POLICIES), "google_monitoring_alert_policy", "fastpath_auditor_no_acks"))
    query = [line.strip().replace('${join("|", local.fastpath_auditor_subscriptions)}', "auditor|auditor-us-east4") for line in policy[2:5]]
    runbook = _read("docs", "runbooks", "fastpath-alerts.md")
    section = runbook[runbook.index("The auditor's no-acks policy is a PromQL query"):]
    first, whole = re.findall(r"^```bash\n(.*?)^```$", section, re.M | re.S)[:2]
    ask = first[first.index("\ncurl ") + 1:]
    asked = tmp_path / "asked"
    for name, answer in (("gcloud", "echo a-token"), ("curl", "echo '{\"status\": \"success\"}'")):
        (tmp_path / name).write_text(
            f"#!/bin/sh\nprintf '%s\\0' {name} \"$@\" >>'{asked}'\nprintf '\\001' >>'{asked}'\n"
            f"echo 'of {name}' >&2\n{answer}\n[ '{fails}' != {name} ]\n", encoding="utf-8")
        (tmp_path / name).chmod(0o755)
    done = subprocess.run(["/bin/bash", "-c", f"{first}{whole}{ask}"],  # noqa: S603
                          env={"PATH": f"{tmp_path}:/usr/bin:/bin"}, capture_output=True, text=True, check=False)
    calls = [call.split("\0")[:-1] for call in asked.read_text(encoding="utf-8").split("\1")[:-1]]
    token = ["gcloud", "auth", "print-access-token"]
    curl = ["curl", "-sS", "-G", "-H", "Authorization: Bearer a-token",
            "https://monitoring.googleapis.com/v1/projects/quill-cloud-proxy/location/global/prometheus/api/v1/query", "--data-urlencode"]
    assert calls == [token, [*curl, f"query={query[0]}"], token, [*curl, "query=" + "\n".join(query)]]
    assert (done.stdout, done.stderr) == ('{"status": "success"}\n' * 2, "of gcloud\nof curl\n" * 2)
    assert (done.returncode != 0) is (fails == "curl")


def test_every_subscription_keeps_31_days_and_the_settle_log_topic_seven() -> None:
    """docs/design/fast-admission-terminals.md section 4.3, step 6: the record
    topic, the stager's subscription and the records archive's subscription
    keep 31 days (2,678,400 s). So do the settle log's two subscriptions
    (docs/design/fast-admission-and-batched-settlement.md section 4.8,
    Retention), while its topic stays at seven (604,800 s). fastpath_archive
    is one for_each resource."""
    fastpath = _tf(FASTPATH)
    assert sorted(re.findall(r'^resource "google_pubsub_topic" "(\w+)"', fastpath, re.M)) == [
        "fastpath_records",
        "fastpath_settle_log",
    ]
    assert sorted(re.findall(r'^resource "google_pubsub_subscription" "(\w+)"', fastpath, re.M)) == [
        "fastpath_archive",
        "fastpath_auditor",
        "fastpath_stager",
    ]
    assert _retention_seconds(_resource(fastpath, "google_pubsub_topic", "fastpath_records")) == 2_678_400
    stager = _resource(fastpath, "google_pubsub_subscription", "fastpath_stager")
    assert _retention_seconds(stager) == 2_678_400
    assert _topic_expr(stager) == "google_pubsub_topic.fastpath_records.id"
    assert "fastpath_settle_log" not in stager
    assert _retention_seconds(_resource(fastpath, "google_pubsub_topic", "fastpath_settle_log")) == 604_800
    auditor = _resource(fastpath, "google_pubsub_subscription", "fastpath_auditor")
    # Records that expire at the end of a lease's log leave no gap, so nothing would tell of their loss.
    assert _retention_seconds(auditor) == 2_678_400
    assert _topic_expr(auditor) == "google_pubsub_topic.fastpath_settle_log.id"
    archives = _archive_retentions(fastpath)
    assert archives == {
        "settle-log": ("google_pubsub_topic.fastpath_settle_log.id", 2_678_400),
        "records": ("google_pubsub_topic.fastpath_records.id", 2_678_400),
    }
    runbook = _read("docs", "runbooks", "fastpath-alerts.md")
    sub_lag_intro = runbook[
        runbook.index("## Subscription lag\n") : runbook.index("### Record subscription lag at one hour\n")
    ]
    assert "seven days" not in sub_lag_intro
    keeps = " ".join(sub_lag_intro.split())
    assert (
        "- `settle-log-archive`, `records-archive`: the archives are not being written. Nothing is lost while a "
        "message is in its subscription: these two, `auditor` and `stager` each keep unacknowledged messages 31 days."
    ) in keeps


def test_the_record_lag_policies_watch_the_stager_and_records_archive() -> None:
    """The one-hour (ERROR) and seven-day (CRITICAL) policies watch only
    stager and records-archive, using oldest_unacked_message_age and the
    shared on-call channel."""
    overrides = sorted(
        path.name
        for path in (ROOT / "infra").iterdir()
        if path.name in {"override.tf", "override.tf.json"}
        or path.name.endswith(("_override.tf", "_override.tf.json"))
    )
    assert not overrides, overrides
    tf = _tf(POLICIES)
    record_subs = _local_list(tf, "fastpath_record_lag_subscriptions")
    assert record_subs == [
        "google_pubsub_subscription.fastpath_stager.name",
        'google_pubsub_subscription.fastpath_archive["records"].name',
        'google_pubsub_subscription.fastpath_second["stager"].name',
        'google_pubsub_subscription.fastpath_second_archive["records"].name',
    ]
    assert not re.search(r'fastpath_archive\["[^"]+"\]\.id\b', tf)
    for name, expected_name, expected_threshold, expected_severity, expected_auto_close in (
        ("fastpath_record_lag_one_hour", "one hour", 3600, "ERROR", 86400),
        ("fastpath_record_lag_seven_days", "seven days", 604800, "CRITICAL", 604800),
    ):
        assert tf.count(f'resource "google_monitoring_alert_policy" "{name}" {{') == 1, name
        policy = _resource(tf, "google_monitoring_alert_policy", name)
        assert len(re.findall(r"\bcount\s*=", policy)) == 1, name
        assert not re.search(r"\bfor_each\s*=", policy), name
        assert not re.search(r'\bdynamic\s+"', policy), name
        assert re.findall(r"\benabled\s*=\s*(\S+)", policy) == ["true"], name
        assert re.search(r"^  enabled\s*=\s*true$", policy, re.M), name
        assert _condition(policy) == _lag_condition("fastpath_record_lag_subscriptions", expected_threshold, "300s")
        assert _around_the_condition(policy) == [
            "project = local.gcp_project_id", f'display_name = "TR Fast path: record subscription lag, {expected_name}"',
            'combiner = "OR"', f'severity = "{expected_severity}"', "alert_strategy {", f'auto_close = "{expected_auto_close}s"', "}",
            "documentation {", 'mime_type = "text/markdown"', "}", "notification_channels = local.fastpath_alert_channels",
        ]
        assert re.search(rf'^  severity\s+= "{expected_severity}"$', policy, re.M)
        (duration,) = re.findall(r'^\s+duration\s+= "(\d+)s"$', policy, re.M)
        assert 60 <= int(duration) == 300 < 86400
        (auto_close,) = re.findall(r'^\s+auto_close\s+= "(\d+)s"$', policy, re.M)
        assert int(auto_close) == expected_auto_close
        assert _channels(policy) == ["local.fastpath_alert_channels"]


def test_the_record_lag_policies_match_the_runbook_headings_and_list() -> None:
    """Each new policy's documentation names its own heading in the runbook
    and not the other's, and the runbook's alert list at the top names both
    policies' display names."""
    tf = _tf(POLICIES)
    runbook = _read("docs", "runbooks", "fastpath-alerts.md")
    top_list = runbook[: runbook.index("\n## First, for any alert\n")]
    headings = set(re.findall(r"^#{2,3} (.+)$", runbook, re.M))
    expected_headings = {
        "fastpath_record_lag_one_hour": "Record subscription lag at one hour",
        "fastpath_record_lag_seven_days": "Record subscription lag at seven days",
    }
    for name, expected_heading in expected_headings.items():
        policy = _resource(tf, "google_monitoring_alert_policy", name)
        display_name = _policy_display_name(policy)
        doc = _policy_documentation(policy)
        assert "docs/runbooks/fastpath-alerts.md" in doc
        (heading,) = re.findall(r'docs/runbooks/fastpath-alerts\.md,\s*"([^"]+)"', doc)
        assert heading == expected_heading, (name, heading)
        assert expected_heading in headings, (name, expected_heading)
        for other_name, other_heading in expected_headings.items():
            if other_name != name:
                assert other_heading not in doc, (name, other_heading)
        assert f"- **{display_name}**," in top_list


def test_the_ten_minute_lag_policy_keeps_its_subscriptions_and_threshold() -> None:
    """The ten-minute policy: each region's stager and both archives at 600 s."""
    fastpath = _tf(FASTPATH)
    tf = _tf(POLICIES)
    assert [line.rstrip(",") for line in _local(tf, "fastpath_lag_subscriptions")] == [
        "concat(",
        "[",
        "google_pubsub_subscription.fastpath_stager.name",
        'google_pubsub_subscription.fastpath_second["stager"].name',
        "]",
        "[for subscription in google_pubsub_subscription.fastpath_archive : subscription.name]",
        "[for subscription in google_pubsub_subscription.fastpath_second_archive : subscription.name]",
        ")",
    ]
    # Three subscriptions of each region: its stager plus the two archive keys.
    assert sorted(_archive_retentions(fastpath)) == ["records", "settle-log"]
    lag = _resource(tf, "google_monitoring_alert_policy", "fastpath_subscription_lag")
    assert _condition(lag) == _lag_condition("fastpath_lag_subscriptions", 600, "300s")
    assert not re.search(r"^ *enabled *=(?! *true$)|^  (for_each|count) *=|^ *dynamic ", lag, re.M)  # On, and one.
    assert re.search(r'^  severity\s+= "ERROR"$', lag, re.M)
    assert re.search(r'^\s+auto_close\s+= "1800s"$', lag, re.M)
    assert _channels(lag) == ["local.fastpath_alert_channels"]


def test_the_record_topics_31_days_and_its_two_pages_match_the_calendar() -> None:
    """docs/design/fast-admission-terminals.md section 8.1 ("The calendar"):
    "the record topic's 31 days and its two pages (section 4.3), by their
    deployed values", computed from days and hours rather than copied as
    seconds."""
    plan = _read("docs", "design", "fast-admission-terminals.md")
    assert "the record topic's 31 days and its two pages (§4.3), by their deployed" in plan
    thirty_one_days = int(timedelta(days=31).total_seconds())
    one_hour = int(timedelta(hours=1).total_seconds())
    seven_days = int(timedelta(days=7).total_seconds())

    fastpath = _tf(FASTPATH)
    tf = _tf(POLICIES)
    assert _retention_seconds(_resource(fastpath, "google_pubsub_topic", "fastpath_records")) == thirty_one_days
    stager = _resource(fastpath, "google_pubsub_subscription", "fastpath_stager")
    archive_sub = _resource(fastpath, "google_pubsub_subscription", "fastpath_archive")
    archive_bucket = _resource(fastpath, "google_storage_bucket", "fastpath_archive")
    assert _retention_seconds(stager) == thirty_one_days
    assert _archive_retentions(fastpath)["records"][1] == thirty_one_days
    # Neither subscription expires for idleness, and the archive bucket keeps every written record.
    for sub in (stager, archive_sub):
        assert re.search(r'expiration_policy \{\n\s+ttl = ""\n\s+\}', sub)
    assert "lifecycle_rule" not in archive_bucket
    assert re.search(r"lifecycle \{\n\s+prevent_destroy = true\n\s+\}", archive_bucket)
    assert _threshold(_resource(tf, "google_monitoring_alert_policy", "fastpath_record_lag_one_hour")) == one_hour
    assert _threshold(_resource(tf, "google_monitoring_alert_policy", "fastpath_record_lag_seven_days")) == seven_days


_COMMIT_BUDGET_ALERT_KINDS = (
    "commit_too_large",
    "commit_mutation_underestimate",
    "lease_quarantined",
    "commit_failures_repeated",
)


def _markdown_section(doc: str, heading: str) -> str:
    """One Markdown section from its heading through the next heading of same or higher level."""
    level = len(heading) - len(heading.lstrip("#"))
    heading_re = re.compile(rf"^#{{1,{level}}} ")
    lines = doc.splitlines(keepends=True)
    target = heading + "\n"
    start = next(i for i, line in enumerate(lines) if line == target or (i == len(lines) - 1 and line == heading))
    in_fence = False
    for i in range(start + 1, len(lines)):
        stripped = lines[i].lstrip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if not in_fence and heading_re.match(lines[i]):
            return "".join(lines[start:i])
    return "".join(lines[start:])


def _auditor_summary_format() -> str:
    """Tally.Line's format string as Go spells it, its literals joined."""
    tally = _read("fastpath", "internal", "auditor", "tally.go")
    start = tally.index("func (t Tally) Line() string {")
    end = tally.index("t.WindowEnd.UTC()", start)
    fmt = "".join(re.findall(r'"([^"]*)"', tally[start:end]))
    assert fmt.startswith("fastpath auditor: window_end=%s "), fmt
    return fmt


def test_the_commit_budget_alerts_are_notifying_and_documented() -> None:
    """The four commit-budget alert kinds are registered in auditor/alerts.go,
    covered by the notifying ERROR condition_matched_log policy, and documented
    with operator triage steps in docs/runbooks/fastpath-alerts.md."""
    alerts = _read("fastpath", "internal", "auditor", "alerts.go")
    alert_kinds = set(re.findall(r'^\tAlert\w+:\s+"(\w+)",$', alerts, re.M))
    assert set(_COMMIT_BUDGET_ALERT_KINDS) <= alert_kinds

    policies = _tf(POLICIES)
    listed_kinds, unnotified_kinds = (
        set(re.findall(r'"(\w+)"', " ".join(_local(policies, name))))
        for name in ("fastpath_alert_kinds", "fastpath_alert_kinds_unnotified"))
    assert set(_COMMIT_BUDGET_ALERT_KINDS) <= listed_kinds
    assert not (set(_COMMIT_BUDGET_ALERT_KINDS) & unnotified_kinds)

    policy = _resource(policies, "google_monitoring_alert_policy", "fastpath_alert")
    assert re.findall(r"^ *for_each *= *(.*)$", policy, re.M) == ["local.fastpath_alert_kinds"]
    assert "condition_matched_log {" in policy

    runbook = _read("docs", "runbooks", "fastpath-alerts.md")
    for kind in _COMMIT_BUDGET_ALERT_KINDS:
        row = re.search(rf"^\| `{kind}` \| (.+)$", runbook, re.M)
        assert row, kind
        cells = [cell.strip() for cell in row.group(0).strip().strip("|").split("|")]
        assert len(cells) == 3 and all(cells), (kind, cells)

    tally = _read("fastpath", "internal", "auditor", "tally.go")
    (periods,) = re.findall(r"^const SustainedCommitFailurePeriods = (\d+)$", tally, re.M)
    assert int(periods) == 3

    section = _markdown_section(
        runbook, "## Commit budgets, quarantine and repeated commit failures"
    )
    for token in (
        "FORCE_INDEX=tr_lease_by_id",
        "--priority=low",
        "fastpathctl",
        "pack_cell_limit",
        "SIGUSR1",
        "systemctl restart fastpath",
        "/owner/ping",
        "failure_classes",
        "DeadlineExceeded",
        "SustainedCommitFailurePeriods",
        "pending_count",
        "oldest_delivery_age_ms",
    ):
        assert token in section, token


def test_the_auditor_summary_line_and_canary_filters_match_the_go_code() -> None:
    """The 34-field auditor summary line and the one-node canary gate queries
    stay pinned to the Go emitters and Terraform alert definitions."""
    fmt = _auditor_summary_format()
    pairs = fmt.removeprefix("fastpath auditor: ").split(" ")
    assert len(pairs) == 34, len(pairs)
    fields: list[str] = []
    for pair in pairs:
        name, verb = pair.split("=", 1)
        fields.append(name)
        expected_verb = "%s" if name in {"window_end", "failure_classes"} else "%d"
        assert verb == expected_verb, (name, verb)
    assert len(set(fields)) == 34

    alerts_runbook = _read("docs", "runbooks", "fastpath-alerts.md")
    summary_section = _markdown_section(alerts_runbook, "### The auditor's minute summary line")
    assert fmt in summary_section
    for field in fields:
        assert f"`{field}`" in summary_section, field

    service = _read("fastpath", "internal", "service", "service.go")
    assert "const auditorTallyGrace = 20 * time.Second" in service
    assert "func auditorTallyLine(t auditor.Tally) string { return t.Line() }" in service
    assert "func(line string) { log.Print(line) }" in service

    store_commit = _read("fastpath", "internal", "store", "commit.go")
    store_root = _read("fastpath", "internal", "store", "store.go")
    assert 'TransactionTag: tag("commit-v2")' in store_commit
    assert 'return "fastpath-" + operation' in store_root

    runtime = _read("fastpath", "internal", "auditor", "runtime.go")
    deadline = _read("fastpath", "internal", "auditor", "deadline.go")
    policies = _tf(POLICIES)

    deploy = _read("docs", "runbooks", "fastpath-deploy.md")
    canary = _markdown_section(deploy, "## One-node canary gate for auditor commit budgets")
    for predicate, source, needle in (
        ('jsonPayload.MESSAGE:"fastpath auditor: window_end="', fmt, "fastpath auditor: window_end="),
        (
            "labels.fastpath_alert:*",
            policies,
            '"labels.fastpath_alert=\\"${each.key}\\""',
        ),
        (
            'jsonPayload.MESSAGE:"auditor: a round of commits took "',
            runtime,
            '"auditor: a round of commits took %v (%d commits; slow past %v)"',
        ),
        (
            'jsonPayload.MESSAGE:"auditor: spanner commit failed:"',
            deadline,
            '"auditor: spanner %s%s failed: %s"',
        ),
        ('jsonPayload.MESSAGE:"has been under way "', runtime, " has been under way "),
        (
            'jsonPayload.MESSAGE:"service: the process had not stopped"',
            service,
            '"service: the process had not stopped ',
        ),
    ):
        assert predicate in canary, predicate
        assert needle in source, (predicate, needle)
    assert 'call2(s.bound, ctx, "commit", "",' in deadline

    for required in (
        "SPANNER_SYS.TXN_STATS_TOP_10MINUTE",
        "transaction_tag = 'fastpath-commit-v2'",
        "LIMIT 50",
        "--limit=200",
        "PROC_START_UTC",
        "PROC_PID",
        "START_UTC",
        "END_UTC",
        "CUTOFF_UTC",
        "FREEZE_UTC",
        "DECISION_UTC",
        "COLLECT_UTC",
        "in_flight == 0",
        "boot_id",
        "audit_fault",
        "fault_usage",
        "gap",
        "shape_charged_accounting",
        "shape_return_heavy",
        "shape_manifest_100",
        '"not observed"',
        "6cca24c2e",
        "never induce",
    ):
        assert required.lower() in canary.lower(), required


def test_settle_differs_alert_matches_go_line_and_rejects_other_lines() -> None:
    """infra/fastpath_alerts.tf pages on any fastpath.settle_differs line
    exactly as settle_compare.go and service.go write it, with a log-based
    metric, rate limit, on-call channel, and runbook entry, and rejects
    non-matching lines."""
    from tests.test_logging_sampling import (
        EXCLUSIONS,
        _filter,
        journal,
        matches,
        matches_either_way,
    )

    settle_compare = _read("fastpath", "internal", "edge", "settle_compare.go")
    service = _read("fastpath", "internal", "service", "service.go")
    assert 'fmt.Sprintf("fastpath.settle_differs authorization_id=%s what=%s python=%d members=%s",' in settle_compare
    settles = re.search(r"settles = &edge\.SettleConfig\{\n(.*?)\n\t\t\}", service, re.S)
    assert settles and "LogDiff: func(line string) { writeError(alertOutput, line) }," in settles.group(1)
    assert 'fmt.Fprintln(w, "<3>"+line)' in service

    tf = _tf(POLICIES)
    found = re.search(r'fastpath_settle_differs_filter = join\(" AND ", \[\n(.*?)\n\s+\]\)', tf, re.S)
    assert found
    parts = [part.strip().rstrip(",") for part in found.group(1).splitlines()]
    assert parts == [
        '"logName=\\"projects/${local.gcp_project_id}/logs/fastpath_journal\\""',
        '"labels.unit=\\"fastpath.service\\""',
        '"jsonPayload.MESSAGE=~\\"^fastpath[.]settle_differs \\""',
        '"severity>=ERROR"',
    ]

    # Evaluate the exact Terraform filter against Cloud Logging entries.
    rendered_parts = [
        p[1:-1].replace('\\"', '"').replace("${local.gcp_project_id}", "quill-cloud-proxy")
        for p in parts
    ]
    alert_filter = " AND ".join(rendered_parts)

    real_line = journal(
        "fastpath.settle_differs authorization_id=gwa-1 what=answer python=200 members=cost",
        severity="ERROR",
    )
    assert matches(alert_filter, real_line)

    # No logging exclusion may drop a real fastpath.settle_differs entry.
    for excl in EXCLUSIONS:
        assert not matches_either_way(_filter(excl), real_line), excl

    # Longer event names, lower severities, other units, other logs, and apart lines do not match.
    assert not matches(
        alert_filter,
        journal("fastpath.settle_differs_extra authorization_id=gwa-1 what=answer python=200 members=-", severity="ERROR"),
    )
    assert not matches(
        alert_filter,
        journal("fastpath.settle_differs authorization_id=gwa-1 what=answer python=200 members=-", severity="WARNING"),
    )
    assert not matches(
        alert_filter,
        journal("fastpath.settle_differs authorization_id=gwa-1 what=answer python=200 members=-", severity="INFO"),
    )
    assert not matches(
        alert_filter,
        journal(
            "fastpath.settle_differs authorization_id=gwa-1 what=answer python=200 members=-",
            unit="other.service",
            severity="ERROR",
        ),
    )
    # Another line that was given the name in an id.
    assert not matches(
        alert_filter,
        journal("fastpath.heartbeat_differs authorization_id=fastpath.settle_differs seq=1 what=answer", severity="ERROR"),
    )
    wrong_log = dict(real_line, logName="projects/quill-cloud-proxy/logs/other_log")
    assert not matches(alert_filter, wrong_log)
    assert not matches(
        alert_filter,
        journal("fastpath.settle_apart process=a1 end=undecided number=1 authorization_id=gwa-1", severity="ERROR"),
    )

    metric = _resource(tf, "google_logging_metric", "fastpath_settle_differs")
    assert "filter      = local.fastpath_settle_differs_filter" in metric
    assert 'metric_kind = "DELTA"' in metric and 'value_type  = "INT64"' in metric

    policy = _resource(tf, "google_monitoring_alert_policy", "fastpath_settle_differs")
    assert 'display_name = "TR Fast path: settle_differs"' in policy
    assert 'severity     = "ERROR"' in policy
    assert policy.count("condition_matched_log {") == 1
    assert "filter = local.fastpath_settle_differs_filter" in policy
    assert re.search(r'notification_rate_limit \{\n\s+period = "300s"\n\s+\}\n\s+auto_close = "1800s"', policy)
    assert _channels(policy) == ["local.fastpath_alert_channels"]
    assert "docs/runbooks/fastpath-alerts.md" in policy

    runbook = _read("docs", "runbooks", "fastpath-alerts.md")
    assert "**TR Fast path: settle_differs**" in runbook
    assert "\n## Edge settle differences (`settle_differs`)\n" in runbook
    (query,) = re.findall(r"gcloud logging read '([^']*settle_\(differs\|record_members\)[^']*)'", runbook)
    for said, wanted in (
        (journal("fastpath.settle_differs authorization_id=gwa-1 what=record", severity="ERROR"), True),
        (journal("fastpath.settle_record_members authorization_id=gwa-1 members=unread", severity="ERROR"), True),
        # Neither a line below an error nor one given the name in an id.
        (journal("fastpath.settle_differs authorization_id=gwa-1 what=record", severity="INFO"), False),
        (journal("fastpath.heartbeat_differs authorization_id=fastpath.settle_differs seq=1", severity="ERROR"), False),
    ):
        assert matches(query, said) is wanted, said
    assert "logging.googleapis.com/user/fastpath_settle_differs" in runbook
