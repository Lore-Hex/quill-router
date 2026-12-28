"""The DNS reconciler's two lines about the gateway load balancer, held to the
policies that watch them (infra/gateway_balancer_alerts.tf).

The lines are written by quill-cloud-proxy's tools/reconcile-enclave-dns.py
(log_balancer_verdict), which this repository cannot import, so their fixed
prefixes are written out below; that repository's tests pin the same prefixes
from its side (tools/test_reconcile_balancer.py). What is held here: each
filter's textPayload substring is read from the Terraform and matched against
the lines, each filter is confined to the reconciler's job, the emergency
pages on the security channel on the first line, and a withdrawal notifies
only when it lasts.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TERRAFORM = ROOT / "infra" / "gateway_balancer_alerts.tf"

# One of each line the reconciler can write about the balancer in a pass, as
# quill-cloud-proxy writes them. The address never appears in one: the
# reconciler redacts it.
EMERGENCY = "reconcile: EMERGENCY gateway path check failed (B7); see docs/runbooks/gateway-balancer.md"
WITHDRAWN = [
    "reconcile: BALANCER WITHDRAWN (setting mixed): an instance behind the balancer was not attested"
    " in this pass. Publishing instance addresses.",
    "reconcile: BALANCER WITHDRAWN (setting only): the balancer's address is unreadable."
    " Publishing instance addresses.",
]
OTHER = [
    "reconcile: balancer setting is mixed; verified with 8 attested instance(s) behind it",
    "reconcile: balancer setting is only; verified with 8 attested instance(s) behind it",
    "balancer: eu stays OUT of the balancer (backend at capacity 0): an instance is not attested",
    "reconcile: floor: withdrawing the balancer's address from canonical api.trustedrouter.com.;"
    " the last-good instance addresses ['192.0.2.10', '192.0.2.11'] stay",
    "reconcile: api.trustedrouter.com. unchanged",
    "reconcile: EMERGENCY",
    "reconcile: BALANCER WITHDRAWN",
]


def uncommented(text: str) -> str:
    return re.sub(r"^\s*#.*$", "", text, flags=re.MULTILINE)


def source() -> str:
    return uncommented(TERRAFORM.read_text(encoding="utf-8"))


def payloads(text: str) -> dict[str, str]:
    """Each kind's textPayload substring, as the Terraform carries it."""
    block = re.search(r"^  gateway_balancer_lines = \{\n(.*?)^  \}", text, re.MULTILINE | re.DOTALL)
    assert block is not None, "local.gateway_balancer_lines is not a map literal"
    return dict(re.findall(r'^\s*(\w+)\s*=\s*"([^"]+)"$', block.group(1), re.MULTILINE))


def resource(text: str, kind: str, name: str) -> str:
    match = re.search(rf'^resource "{kind}" "{name}" \{{\n(.*?)^\}}', text, re.MULTILINE | re.DOTALL)
    assert match is not None, f"{kind}.{name} is not declared"
    return match.group(1)


def test_each_filter_matches_its_line_and_no_other() -> None:
    lines = payloads(source())
    assert sorted(lines) == ["emergency", "withdrawn"]
    everything = [EMERGENCY, *WITHDRAWN, *OTHER]
    assert [line for line in everything if lines["emergency"] in line] == [EMERGENCY]
    assert [line for line in everything if lines["withdrawn"] in line] == WITHDRAWN
    # Each ends in a space, so a longer word after the prefix is not it, and
    # neither names a setting: both settings' lines are matched.
    assert all(payload.endswith(" ") for payload in lines.values())
    assert not any(mode in payload for payload in lines.values() for mode in ("mixed", "only"))


def test_the_filters_read_the_reconciler_job_only() -> None:
    text = source()
    assert re.search(r'^\s*gateway_balancer_reconciler_job\s*=\s*"enclave-dns-reconciler"$', text, re.MULTILINE)
    filters = re.search(r"^  gateway_balancer_filters = \{\n(.*?)^  \}", text, re.MULTILINE | re.DOTALL)
    assert filters is not None
    assert re.findall(r'^\s*"(.+)",$', filters.group(1), re.MULTILINE) == [
        'resource.type=\\"cloud_run_job\\"',
        'resource.labels.job_name=\\"${local.gateway_balancer_reconciler_job}\\"',
        'textPayload:\\"${payload}\\"',
    ]
    assert 'join(" AND ", [' in filters.group(1)


def test_the_emergency_pages_on_the_first_line() -> None:
    policy = resource(source(), "google_monitoring_alert_policy", "gateway_balancer_emergency")
    assert re.search(r'^\s*severity\s*=\s*"CRITICAL"$', policy, re.MULTILINE)
    assert re.findall(r"^\s*filter\s*=\s*(.+)$", policy, re.MULTILINE) == ['local.gateway_balancer_filters["emergency"]']
    assert len(re.findall(r"^\s*condition_matched_log \{$", policy, re.MULTILINE)) == 1
    assert "condition_threshold" not in policy and "enabled" not in policy
    # A log-matched policy must carry a rate limit, or the apply fails.
    assert re.search(r"notification_rate_limit \{\n\s*period = \"3600s\"\n", policy)
    assert re.findall(r"^\s*notification_channels\s*=\s*(.+)$", policy, re.MULTILINE) == [
        "[data.google_monitoring_notification_channel.security_alerts.name]"
    ]


def test_a_withdrawal_notifies_only_when_it_lasts() -> None:
    text = source()
    metric = resource(text, "google_logging_metric", "gateway_balancer_withdrawn")
    assert re.search(r'^\s*name\s*=\s*"gateway_balancer_withdrawn"$', metric, re.MULTILINE)
    assert re.findall(r"^\s*filter\s*=\s*(.+)$", metric, re.MULTILINE) == ['local.gateway_balancer_filters["withdrawn"]']
    policy = resource(text, "google_monitoring_alert_policy", "gateway_balancer_withdrawn")
    assert "condition_matched_log" not in policy
    # The series it reads: this metric, as the Cloud Run job writes it. A
    # log-based metric carries the monitored resource of its log entries;
    # another resource type here would match no series and never fire.
    filters = re.search(r'^      filter = join\(" AND ", \[\n(.*?)^      \]\)$', policy, re.MULTILINE | re.DOTALL)
    assert filters is not None
    assert [line.strip() for line in filters.group(1).splitlines()] == [
        '"resource.type = \\"cloud_run_job\\"",',
        '"metric.type = \\"logging.googleapis.com/user/${google_logging_metric.gateway_balancer_withdrawn.name}\\"",',
    ]
    assert len(re.findall(r"^\s*condition_threshold \{$", policy, re.MULTILINE)) == 1
    # More than three of the five passes the job makes in ten minutes: one
    # failed read of the balancer's state withdraws a single pass and is not
    # this.
    assert re.search(r'^\s*comparison\s*=\s*"COMPARISON_GT"$', policy, re.MULTILINE)
    assert re.findall(r"^\s*threshold_value\s*=\s*(\d+)$", policy, re.MULTILINE) == ["3"]
    assert re.findall(r'^\s*alignment_period\s*=\s*"(\d+)s"$', policy, re.MULTILINE) == ["600"]
    assert re.search(r'^\s*per_series_aligner\s*=\s*"ALIGN_SUM"$', policy, re.MULTILINE)
    assert re.search(r'^\s*cross_series_reducer\s*=\s*"REDUCE_SUM"$', policy, re.MULTILINE)
    assert re.search(r'^\s*severity\s*=\s*"WARNING"$', policy, re.MULTILINE)
    # It fires on the first ten-minute sum over the threshold: the window is
    # the wait, so no further duration is asked for.
    assert re.findall(r'^\s*duration\s*=\s*"(\d+)s"$', policy, re.MULTILINE) == ["0"]
    assert re.search(r"trigger \{\n\s*count = 1\n\s*\}", policy)
    # It is on (the provider's default, so nothing switches it off) and it
    # reaches someone.
    assert "enabled" not in policy
    assert re.findall(r"^\s*notification_channels\s*=\s*(.+)$", policy, re.MULTILINE) == [
        "[data.google_monitoring_notification_channel.security_alerts.name]"
    ]
    assert re.search(r'alert_strategy \{\n\s*auto_close = "1800s"\n\s*\}', policy)


def test_the_file_declares_these_three_and_names_no_address() -> None:
    text = source()
    assert sorted(re.findall(r'^resource "([^"]+)" "([^"]+)" \{', text, re.MULTILINE)) == [
        ("google_logging_metric", "gateway_balancer_withdrawn"),
        ("google_monitoring_alert_policy", "gateway_balancer_emergency"),
        ("google_monitoring_alert_policy", "gateway_balancer_withdrawn"),
    ]
    # No address of any kind, in the configuration or its comments: the
    # balancer's is unpublished, and this repository is public.
    assert not re.search(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", TERRAFORM.read_text(encoding="utf-8"))
    # Both policies say where the steps are.
    assert text.count("${local.gateway_balancer_runbook}") == 2
