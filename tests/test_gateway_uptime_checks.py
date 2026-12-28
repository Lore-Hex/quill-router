"""The API names' uptime checks and the policies on them (infra/gateway_uptime_checks.tf).

What is held here: which names are checked and that no other is; the request
each check makes (GET /health over validated TLS on 443, keyless, 200 with the
gateway's own body); that it runs every minute from at least three checker
locations; that each name's policy reads that name's check and fires on two or
more failing locations for two minutes; that it notifies the channel the
gateway balancer's EMERGENCY page uses; and that nothing in it can run into
Cloud Monitoring's retest-window limit, which only the create API enforces.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TERRAFORM = ROOT / "infra" / "gateway_uptime_checks.tf"
BALANCER_ALERTS = ROOT / "infra" / "gateway_balancer_alerts.tf"

# The canonical name, its compatibility mirror, and the two backup names every
# TrustedRouter SDK appends to its candidates (ALIAS_API_BASE_URLS in
# Lore-Hex/trusted-router-py, and the same list in the other SDKs).
NAMES = {
    "canonical": ("api.trustedrouter.com", "CRITICAL"),
    "mirror": ("api.quillrouter.com", "CRITICAL"),
    "ally": ("api.allyrouter.com", "ERROR"),
    "uptime": ("api.uptimerouter.com", "ERROR"),
}
CHECKER_REGIONS = {"USA_OREGON", "USA_IOWA", "USA_VIRGINIA", "EUROPE", "SOUTH_AMERICA", "ASIA_PACIFIC"}
SECURITY_CHANNEL = "[data.google_monitoring_notification_channel.security_alerts.name]"
# Cloud Monitoring refuses a retest window on a query that looks back more than
# a day and an hour. Nothing here should come near it.
LOOKBACK_LIMIT_SECONDS = 25 * 3600


def uncommented(text: str) -> str:
    return re.sub(r"^\s*#.*$", "", text, flags=re.MULTILINE)


def source() -> str:
    return uncommented(TERRAFORM.read_text(encoding="utf-8"))


def local_block(text: str, name: str) -> str:
    match = re.search(rf"^  {name} = \{{\n(.*?)^  \}}", text, re.MULTILINE | re.DOTALL)
    assert match is not None, f"local.{name} is not a map literal"
    return match.group(1)


def local_string(text: str, name: str) -> str:
    match = re.search(rf'^\s*{name}\s*=\s*"([^"]*)"$', text, re.MULTILINE)
    assert match is not None, f"local.{name} is not a string literal"
    return match.group(1)


def resource(text: str, kind: str, name: str) -> str:
    match = re.search(rf'^resource "{kind}" "{name}" \{{\n(.*?)^\}}', text, re.MULTILINE | re.DOTALL)
    assert match is not None, f"{kind}.{name} is not declared"
    return match.group(1)


def nested(block: str, name: str, indent: int) -> str:
    pad = " " * indent
    match = re.search(rf"^{pad}{name} \{{\n(.*?)^{pad}\}}", block, re.MULTILINE | re.DOTALL)
    assert match is not None, f"no {name} block at indent {indent}"
    return match.group(1)


def attribute(block: str, name: str) -> list[str]:
    return [value.strip() for value in re.findall(rf"^\s*{name}\s*=\s*(.+)$", block, re.MULTILINE)]


def names(text: str) -> dict[str, tuple[str, str]]:
    rows = re.findall(
        r'^\s*(\w+)\s*=\s*\{\s*host\s*=\s*"([^"]+)",\s*severity\s*=\s*"([^"]+)"\s*\}$',
        local_block(text, "gateway_uptime_names"),
        re.MULTILINE,
    )
    return {key: (host, severity) for key, host, severity in rows}


def seconds(value: str) -> int:
    match = re.fullmatch(r'"(\d+)s"', value)
    assert match is not None, value
    return int(match.group(1))


def test_the_four_names_that_follow_the_canonical_record_are_checked() -> None:
    text = source()
    assert names(text) == NAMES
    # Both the check and the policy are made for every name, from the same map.
    for kind, name in (
        ("google_monitoring_uptime_check_config", "gateway_api"),
        ("google_monitoring_alert_policy", "gateway_api_uptime"),
    ):
        assert attribute(resource(text, kind, name), "for_each") == ["local.gateway_uptime_names"]


def test_each_check_gets_health_over_validated_tls_without_a_key() -> None:
    text = source()
    assert local_string(text, "gateway_uptime_path") == "/health"
    check = resource(text, "google_monitoring_uptime_check_config", "gateway_api")
    http = nested(check, "http_check", 2)
    assert attribute(http, "request_method") == ['"GET"']
    assert attribute(http, "path") == ["local.gateway_uptime_path"]
    assert attribute(http, "port") == ["443"]
    assert attribute(http, "use_ssl") == ["true"]
    assert attribute(http, "validate_ssl") == ["true"]
    assert attribute(nested(http, "accepted_response_status_codes", 4), "status_value") == ["200"]
    # Nothing that would carry a key, a body or a credential.
    for field in ("headers", "auth_info", "body", "content_type", "service_agent_authentication"):
        assert not re.search(rf"^\s*{field}\b", http, re.MULTILINE), field
    assert not re.search(r"(?i)bearer|authorization|api[_-]?key", check)
    # The gateway's own answer, not any 200.
    matcher = nested(check, "content_matchers", 2)
    assert attribute(matcher, "content") == ['"\\"status\\":\\"ok\\""']
    assert attribute(matcher, "matcher") == ['"CONTAINS_STRING"']
    # The monitored resource is the name itself: what a client resolves.
    resource_block = nested(check, "monitored_resource", 2)
    assert attribute(resource_block, "type") == ['"uptime_url"']
    assert attribute(resource_block, "host") == ["each.value.host"]
    assert attribute(resource_block, "project_id") == ["local.gcp_project_id"]


def test_each_check_runs_every_minute_from_at_least_three_locations() -> None:
    text = source()
    check = resource(text, "google_monitoring_uptime_check_config", "gateway_api")
    assert attribute(check, "period") == ['"60s"']
    assert seconds(attribute(check, "timeout")[0]) <= 30
    assert attribute(check, "selected_regions") == ["local.gateway_uptime_regions"]
    match = re.search(r"^\s*gateway_uptime_regions\s*=\s*\[(.*)\]$", text, re.MULTILINE)
    assert match is not None
    regions = re.findall(r'"([A-Z_]+)"', match.group(1))
    assert len(regions) == len(set(regions)) >= 3
    assert set(regions) <= CHECKER_REGIONS
    # "USA" is three locations in one name and deprecated: name each one.
    assert "USA" not in regions
    assert attribute(check, "log_check_failures") == ["true"]


def test_each_policy_reads_its_own_check_and_fires_on_two_locations_for_two_minutes() -> None:
    policy = resource(source(), "google_monitoring_alert_policy", "gateway_api_uptime")
    assert attribute(policy, "severity") == ["each.value.severity"]
    assert len(re.findall(r"^\s*condition_threshold \{$", policy, re.MULTILINE)) == 1
    filters = re.search(r'^      filter = join\(" AND ", \[\n(.*?)^      \]\)$', policy, re.MULTILINE | re.DOTALL)
    assert filters is not None
    assert [line.strip() for line in filters.group(1).splitlines()] == [
        '"resource.type = \\"uptime_url\\"",',
        '"metric.type = \\"monitoring.googleapis.com/uptime_check/check_passed\\"",',
        '"metric.label.check_id = \\"${google_monitoring_uptime_check_config.gateway_api[each.key].uptime_check_id}\\"",',
    ]
    # Count the locations whose latest result failed; more than one, held for
    # two minutes.
    assert attribute(policy, "per_series_aligner") == ['"ALIGN_NEXT_OLDER"']
    assert attribute(policy, "cross_series_reducer") == ['"REDUCE_COUNT_FALSE"']
    assert attribute(policy, "group_by_fields") == ['["resource.label.host"]']
    assert attribute(policy, "comparison") == ['"COMPARISON_GT"']
    assert attribute(policy, "threshold_value") == ["1"]
    assert attribute(policy, "duration") == ['"120s"']
    assert re.search(r"trigger \{\n\s*count = 1\n\s*\}", policy)
    assert "enabled" not in policy
    assert re.search(r'alert_strategy \{\n\s*auto_close = "1800s"\n\s*\}', policy)


def test_each_policy_notifies_the_channel_of_the_balancers_emergency_page() -> None:
    policy = resource(source(), "google_monitoring_alert_policy", "gateway_api_uptime")
    assert attribute(policy, "notification_channels") == [SECURITY_CHANNEL]
    emergency = resource(
        uncommented(BALANCER_ALERTS.read_text(encoding="utf-8")),
        "google_monitoring_alert_policy",
        "gateway_balancer_emergency",
    )
    assert attribute(emergency, "notification_channels") == [SECURITY_CHANNEL]
    assert "${local.gateway_uptime_runbook}" in policy


def test_the_page_says_when_off_is_not_enough() -> None:
    # Answering /health is not attesting: below the reconciler's floor `off`
    # publishes nothing, and the backup names follow only on a Route 53 copy.
    policy = resource(source(), "google_monitoring_alert_policy", "gateway_api_uptime")
    content = attribute(policy, "content")
    assert len(content) == 1
    for phrase in (
        "With at least two gateways attested",
        "below that floor",
        '\\"Below the floor, by hand\\"',
        "`python3 tools/sync-route53-api-aliases.py --apply`",
    ):
        assert phrase in content[0], phrase


def test_no_condition_can_hit_the_retest_window_limit() -> None:
    text = source()
    assert "condition_prometheus_query_language" not in text
    assert "condition_monitoring_query_language" not in text
    for name in ("alignment_period", "duration"):
        for value in attribute(text, name):
            assert seconds(value) <= LOOKBACK_LIMIT_SECONDS, (name, value)


def test_the_file_declares_these_two_and_names_no_address() -> None:
    text = source()
    assert sorted(re.findall(r'^resource "([^"]+)" "([^"]+)" \{', text, re.MULTILINE)) == [
        ("google_monitoring_alert_policy", "gateway_api_uptime"),
        ("google_monitoring_uptime_check_config", "gateway_api"),
    ]
    # Checked by name, never by address: the balancer's is never written down,
    # and this repository is public.
    assert not re.search(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", TERRAFORM.read_text(encoding="utf-8"))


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
