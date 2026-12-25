"""Keep the authorization edge deadline outside the billing work budget."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_authorize_route_has_an_explicit_deadline_above_billing_budget() -> None:
    source = (ROOT / "infra" / "control_lb_url_map.tf").read_text(encoding="utf-8")
    source = re.sub(r"^\s*#.*$", "", source, flags=re.MULTILINE)
    # Terraform fmt gives top-level path rules four-space indentation.
    rules = re.findall(r"^    path_rule \{\n(.*?)^    \}", source, re.MULTILINE | re.DOTALL)
    authorize_rules = [rule for rule in rules if 'paths = ["/internal/gateway/authorize"]' in rule]
    assert len(authorize_rules) == 1
    timeout = re.search(r"route_action\s*\{\s*timeout\s*\{\s*seconds\s*=\s*(\d+)\s*\}", authorize_rules[0])
    assert timeout is not None, "Authorize must not inherit the fast-path backend's 8s timeout"
    from trusted_router.routes.internal.gateway import _BILLING_PATH_SPANNER_BUDGET_SECONDS
    from trusted_router.storage_gcp_io import _ROLLBACK_FLOOR_SECONDS

    # quill-cloud-proxy enclave-go/internal/trustedrouter/http_client_direct.go:
    # ResponseHeaderTimeout. The balancer must answer before the enclave gives up.
    enclave_response_header_seconds = 25
    seconds = int(timeout.group(1))
    assert _BILLING_PATH_SPANNER_BUDGET_SECONDS + _ROLLBACK_FLOOR_SECONDS <= seconds
    assert seconds < enclave_response_header_seconds


WEIGHT_STEPS = frozenset({0, 1, 5, 50, 100})


def _weight_local(edge_backend_source: str, name: str) -> int:
    uncommented = re.sub(r"^\s*#.*$", "", edge_backend_source, flags=re.MULTILINE)
    matches = re.findall(rf"^\s*{re.escape(name)}\s*=\s*(-?\d+)\s*$", uncommented, re.MULTILINE)
    assert len(matches) == 1, matches
    return int(matches[0], 10)


def _settle_weight(edge_backend_source: str) -> int:
    return _weight_local(edge_backend_source, "fastpath_edge_settle_weight")


def _heartbeat_weight(edge_backend_source: str) -> int:
    return _weight_local(edge_backend_source, "fastpath_edge_heartbeat_weight")


def test_settle_route_has_an_explicit_deadline_and_keeps_existing_rule_indices() -> None:
    source = (ROOT / "infra" / "control_lb_url_map.tf").read_text(encoding="utf-8")
    source = re.sub(r"^\s*#.*$", "", source, flags=re.MULTILINE)
    matcher = source.split('name            = "trusted-router-service-surfaces"', 1)[1]
    matcher = matcher.split('\n  }\n', 1)[0]
    blocks = re.findall(r'^    (?:dynamic "path_rule"|path_rule) \{\n(.*?)^    \}', matcher, re.MULTILINE | re.DOTALL)
    assert len(blocks) == 9
    # The rules from before stay at their original indices 0..6, with the weighted
    # settle rule at index 7.
    assert '"/v1/internal/gateway/settle"' in blocks[4]
    assert '"/internal/gateway/settle"' not in blocks[4]
    assert 'paths = ["/internal/gateway/authorize"]' in blocks[5]
    assert "local.webfont_paths" in blocks[6]
    settle = blocks[7]
    assert "for_each = local.terminal_c1_route_enabled ? [1] : []" in settle
    assert 'paths = ["/internal/gateway/settle"]' in settle
    assert "trusted-router-control-backend" not in settle
    timeout = re.search(r"route_action\s*\{\s*timeout\s*\{\s*seconds\s*=\s*(\d+)\s*\}", settle)
    assert timeout is not None, "Settle must not inherit the fast-path backend's 8s timeout"
    from trusted_router.routes.internal.gateway import _BILLING_PATH_SPANNER_BUDGET_SECONDS
    from trusted_router.storage_gcp_io import _ROLLBACK_FLOOR_SECONDS

    enclave_response_header_seconds = 25
    seconds = int(timeout.group(1))
    assert _BILLING_PATH_SPANNER_BUDGET_SECONDS + _ROLLBACK_FLOOR_SECONDS <= seconds
    assert seconds < enclave_response_header_seconds
    weights = re.findall(
        r"weighted_backend_services\s*\{\s*backend_service\s*=\s*([^\n]+?)\s*weight\s*=\s*([^\n]+?)\s*\}",
        settle,
    )
    assert weights == [
        ("google_compute_backend_service.control_terminal_c1.id", "100 - local.fastpath_edge_settle_weight"),
        ("google_compute_backend_service.fastpath_edge.id", "local.fastpath_edge_settle_weight"),
    ]
    edge_backend = (ROOT / "infra" / "fastpath_edge_backend.tf").read_text(encoding="utf-8")
    assert _settle_weight(edge_backend) in WEIGHT_STEPS


@pytest.mark.parametrize("name", ["fastpath_edge_settle_weight", "fastpath_edge_heartbeat_weight"])
def test_each_weight_accepts_every_runbook_step_and_rejects_other_weights(name: str) -> None:
    source = (ROOT / "infra" / "fastpath_edge_backend.tf").read_text(encoding="utf-8")
    configured = _weight_local(source, name)
    assert configured in WEIGHT_STEPS
    for step in sorted(WEIGHT_STEPS):
        updated, count = re.subn(
            rf"^(\s*{name}\s*=\s*){configured}(\s*)$",
            rf"\g<1>{step}\g<2>",
            source,
            flags=re.MULTILINE,
        )
        assert count == 1
        if step != configured:
            assert updated != source
        assert _weight_local(updated, name) in WEIGHT_STEPS
    for invalid in (-1, 2, 10, 25, 101):
        updated, count = re.subn(
            rf"^(\s*{name}\s*=\s*){configured}(\s*)$",
            rf"\g<1>{invalid}\g<2>",
            source,
            flags=re.MULTILINE,
        )
        assert count == 1
        assert updated != source
        assert _weight_local(updated, name) not in WEIGHT_STEPS


def test_the_retry_path_of_each_node_route_never_goes_to_the_nodes() -> None:
    """The enclave sends the retry of an authorize, a settle and a heartbeat to
    the same path under /v1 (quill-cloud-proxy
    enclave-go/internal/trustedrouter/around_nodes.go). A path that can go to
    the nodes and is not one of the three has no way around them.

    The map is read whole, from the hosts to the last rule of their matcher: a
    rule written in any other way than these is one that this test cannot read,
    and fails."""
    source = (ROOT / "infra" / "control_lb_url_map.tf").read_text(encoding="utf-8")
    source = re.sub(r"^\s*#.*$", "", source, flags=re.MULTILINE)
    assert "/*" not in re.sub(r'"[^"\n]*"', "", source)  # nothing is commented out in a block
    (_before, control_map) = source.split('resource "google_compute_url_map" "control" {\n')
    text = " ".join(control_map.split())
    control, public = (f'"projects/${{local.gcp_project_id}}/global/backendServices/trusted-router-{name}-backend"'
                       for name in ("control", "public"))
    terminal = "google_compute_backend_service.control_terminal_c1.id"
    nodes = "google_compute_backend_service.fastpath_edge.id"
    head = re.fullmatch(
        r'depends_on = \[[\w., ]+\] name = "trusted-router-control-map" default_service = (\S+)'
        r' host_rule \{ hosts = \[ (?P<hosts>(?:"[a-z.-]+", )+)\] path_matcher = "trusted-router-service-surfaces" \}'
        r' dynamic "host_rule" \{ for_each = local\.exchange_matchers'
        r" content \{ hosts = host_rule\.value\.hosts path_matcher = host_rule\.value\.name \} \}"
        r' path_matcher \{ name = "trusted-router-service-surfaces" default_service = (\S+)', text.split(" path_rule {", 1)[0])
    assert head and head[1] == head[3] == public and '"trustedrouter.com", ' in head["hosts"]
    rule = re.compile(
        r' (?:(?P<dynamic>dynamic "path_rule" \{ for_each = local\.terminal_c1_route_enabled \? \[1\] : \[\] content)|path_rule) \{'
        r' paths = (?:local\.webfont_paths service = local\.webfont_link|\[ ?(?P<paths>(?:"[^"$]+",? ?)+)\]'
        r" (?:service = (?P<service>\S+)|route_action \{ timeout \{ seconds = \d+ \}"
        r" weighted_backend_services \{ backend_service = (?P<rest>\S+) weight = 100 - local\.(?P<weight>\w+) \}"
        r" weighted_backend_services \{ backend_service = (?P<share>\S+) weight = local\.(?P=weight) \} \})) \}(?(dynamic) \})")
    goes_to: dict[str, list[str]] = {}
    at = head.end()
    while not text.startswith(' } dynamic "path_matcher" { for_each = local.exchange_matchers content { name = path_matcher.value.name ', at):
        found = rule.match(text, at)
        assert found, text[at:at + 300]
        at = found.end()
        for path in re.findall(r'"([^"]+)"', found["paths"] or ""):  # none in the web fonts' (/static/fonts/...)
            assert path not in goes_to, path
            goes_to[path] = [service for service in (found["service"], found["rest"], found["share"]) if service]
    assert {service for to in goes_to.values() for service in to} == {control, public, terminal, nodes}
    assert {path: to for path, to in goes_to.items() if "gateway/" in path} == {
        "/internal/gateway/authorize": [control, nodes],
        "/internal/gateway/settle": [terminal, nodes],
        "/internal/gateway/heartbeat": [terminal, nodes],
        "/internal/gateway/refund": [terminal],
        "/v1/internal/gateway/settle": [terminal],
        "/v1/internal/gateway/heartbeat": [terminal],
        "/v1/internal/gateway/refund": [terminal],
    }
    # /v1/internal/gateway/authorize has no rule of its own: the longest prefix
    # that covers it does.
    covering = [path for path in goes_to if path.endswith("/*") and "/v1/internal/gateway/authorize".startswith(path[:-1])]
    assert goes_to[max(covering, key=len)] == [control]
    assert sum(nodes in to for to in goes_to.values()) == 3


def test_heartbeat_route_has_an_explicit_deadline_and_keeps_existing_rule_indices() -> None:
    source = (ROOT / "infra" / "control_lb_url_map.tf").read_text(encoding="utf-8")
    source = re.sub(r"^\s*#.*$", "", source, flags=re.MULTILINE)
    matcher = source.split('name            = "trusted-router-service-surfaces"', 1)[1]
    matcher = matcher.split('\n  }\n', 1)[0]
    blocks = re.findall(r'^    (?:dynamic "path_rule"|path_rule) \{\n(.*?)^    \}', matcher, re.MULTILINE | re.DOTALL)
    assert len(blocks) == 9
    # Existing rules stay at indices 0..7, with the weighted heartbeat rule appended at index 8.
    plain = blocks[4]
    assert '"/internal/gateway/heartbeat"' not in plain
    assert '"/internal/gateway/settle"' not in plain
    for kept in (
        "/internal/gateway/refund",
        "/v1/internal/gateway/settle",
        "/v1/internal/gateway/heartbeat",
        "/v1/internal/gateway/refund",
    ):
        assert f'"{kept}"' in plain, kept
    assert 'paths = ["/internal/gateway/authorize"]' in blocks[5]
    assert "local.webfont_paths" in blocks[6]
    assert 'paths = ["/internal/gateway/settle"]' in blocks[7]

    heartbeat = blocks[8]
    assert "for_each = local.terminal_c1_route_enabled ? [1] : []" in heartbeat
    assert 'paths = ["/internal/gateway/heartbeat"]' in heartbeat
    assert "trusted-router-control-backend" not in heartbeat
    timeout = re.search(r"route_action\s*\{\s*timeout\s*\{\s*seconds\s*=\s*(\d+)\s*\}", heartbeat)
    assert timeout is not None, "Heartbeat must not inherit the fast-path backend's 8s timeout"
    from trusted_router.config import Settings
    from trusted_router.routes.internal.gateway import _BILLING_PATH_SPANNER_BUDGET_SECONDS
    from trusted_router.storage_gcp_io import _ROLLBACK_FLOOR_SECONDS

    front_door_default = Settings.model_fields["fastpath_front_door_timeout_seconds"].default
    assert isinstance(front_door_default, (int, float))
    rollout = (ROOT / "scripts" / "deploy" / "rollout.sh").read_text(encoding="utf-8")
    deployed_front_door = [
        float(value) for value in re.findall(r"TR_FASTPATH_FRONT_DOOR_TIMEOUT_SECONDS=([0-9.]+)", rollout)
    ]
    front_door_seconds = max([float(front_door_default), *deployed_front_door])
    python_heartbeat_budget = (
        _BILLING_PATH_SPANNER_BUDGET_SECONDS + _ROLLBACK_FLOOR_SECONDS + front_door_seconds
    )

    service_go = (ROOT / "fastpath" / "internal" / "service" / "service.go").read_text(encoding="utf-8")
    stopping_match = re.search(r"const\s+defaultStopping\s*=\s*(\d+)\s*\*\s*time\.Second", service_go)
    assert stopping_match is not None
    edge_stopping_seconds = int(stopping_match.group(1), 10)

    edge_backend = (ROOT / "infra" / "fastpath_edge_backend.tf").read_text(encoding="utf-8")
    backend_block = re.sub(r"^\s*#.*$", "", edge_backend, flags=re.MULTILINE).split(
        'resource "google_compute_backend_service" "fastpath_edge"', 1
    )[1]
    edge_timeout_match = re.search(r"^\s*timeout_sec\s*=\s*(\d+)\s*$", backend_block, re.MULTILINE)
    assert edge_timeout_match is not None
    edge_backend_default_seconds = int(edge_timeout_match.group(1), 10)

    # Python's heartbeat budget is Spanner (20 s) plus rollback cleanup (2 s)
    # plus front-door timeout (1.5 s) = 23.5 s. The gateway's default
    # per-heartbeat context is 5 s (docs/design/fast-admission-streams.md
    # section 3.2), while its shared transport ResponseHeaderTimeout and the
    # edge node's defaultStopping are 25 s. The route timeout (24 s) sits above
    # Python's full 23.5 s budget (and above the edge backend's 8 s default) and
    # strictly below the 25 s transport and node-stop limits.
    transport_response_header_seconds = 25
    gateway_heartbeat_context_seconds = 5
    seconds = int(timeout.group(1), 10)
    assert gateway_heartbeat_context_seconds < edge_backend_default_seconds < seconds
    assert python_heartbeat_budget <= seconds
    assert seconds < edge_stopping_seconds
    assert seconds < transport_response_header_seconds
    weights = re.findall(
        r"weighted_backend_services\s*\{\s*backend_service\s*=\s*([^\n]+?)\s*weight\s*=\s*([^\n]+?)\s*\}",
        heartbeat,
    )
    assert weights == [
        ("google_compute_backend_service.control_terminal_c1.id", "100 - local.fastpath_edge_heartbeat_weight"),
        ("google_compute_backend_service.fastpath_edge.id", "local.fastpath_edge_heartbeat_weight"),
    ]

    assert _heartbeat_weight(edge_backend) in WEIGHT_STEPS
    # Without the routers' member the edge has no rules, and would count every
    # heartbeat that it is sent as a fault (passed.no_rules).
    for weight, routers, right in (
        (_heartbeat_weight(edge_backend), rollout, True),
        (0, "", True), (1, "", False), (1, '  "TR_FASTPATH_EDGE_HEARTBEATS=false"\n', False),
        (1, '  "TR_FASTPATH_EDGE_HEARTBEATS=true"\n', True),
    ):
        said = re.search(r'^\s*"TR_FASTPATH_EDGE_HEARTBEATS=true"$', routers, re.MULTILINE)
        assert (weight == 0 or said is not None) is right, (weight, routers[:60])

    # The rule's comment matches infra/control_terminal_backend.tf (timeout_sec
    # does not apply to serverless NEGs), and the gate and the alert say that the
    # route has its 24 s.
    def _flat_comments(text: str) -> str:
        return " ".join(re.sub(r"^\s*#\s?", "", text, flags=re.MULTILINE).split())

    route_doc = _flat_comments((ROOT / "infra" / "control_lb_url_map.tf").read_text(encoding="utf-8"))
    assert "control_terminal_c1's 30 s default" not in route_doc
    assert "timeout_sec does not apply" in route_doc
    gate_doc = _flat_comments((ROOT / "scripts" / "deploy" / "assert_no_billing_5xx.sh").read_text(encoding="utf-8"))
    alert_doc = _flat_comments(
        (ROOT / "scripts" / "deploy" / "gateway-alerts" / "billing-5xx.yaml").read_text(encoding="utf-8")
    )
    assert "/internal/gateway/heartbeat each carry a 24 s" in gate_doc
    assert "/internal/gateway/heartbeat each carry a 24 s" in alert_doc


def test_authorize_rule_is_byte_for_byte_unchanged() -> None:
    import hashlib

    source = (ROOT / "infra/control_lb_url_map.tf").read_text()
    start = source.index("    # The enclave's authorize")
    # Include the original explanatory comments, path, deadline and weights.
    end = source.index('\n    }', source.index('    path_rule {', start)) + len('\n    }')
    assert hashlib.sha256(source[start:end].encode()).hexdigest() == (
        "9e80c5b2464d684be63eeeb378e17057bbf15de150a37de6e9b8ebb60c7b3fbc"
    )


def test_terminal_backend_matches_reviewed_control_subset() -> None:
    import json

    control = json.loads((ROOT / "tests/fixtures/gateway-edge/control-backend.fixture.json").read_text())
    source = (ROOT / "infra/control_terminal_backend.tf").read_text()
    for field, value in {
        "protocol": control["protocol"],
        "load_balancing_scheme": control["loadBalancingScheme"],
        "enable": control["logConfig"]["enable"],
        "optional_mode": control["logConfig"]["optionalMode"],
    }.items():
        assert re.search(rf"\b{field}\s*=\s*{re.escape(json.dumps(value))}(?:\s|$)", source), field
    # Reviewed exceptions: CDN off, and so no compression mode (the API takes
    # one only with CDN on); serverless timeout omitted (API reports 30);
    # log sample_rate is 1.0 so balancer-generated failures on the 24 s settle
    # route are never sampled out (fast successes are sampled in logging_sampling.tf).
    assert control["logConfig"]["sampleRate"] == 0.1
    assert re.search(r"\bsample_rate\s*=\s*1\.0(?:\s|$)", source)
    # Optional/computed port name is omitted; serverless NEGs forbid health checks.
    assert control["timeoutSec"] == 30 and control["portName"] == "http"
    assert control["enableCDN"] is True and control["compressionMode"] == "AUTOMATIC"
    uncommented = re.sub(r"^\s*#.*$", "", source, flags=re.MULTILINE)
    for field in ("timeout_sec", "port_name", "health_checks", "compression_mode"):
        assert not re.search(rf"\b{field}\s*=", uncommented), field
    assert control["securityPolicy"].endswith("/trusted-router-legacy-edge")
    assert re.search(r"security_policy\s*=\s*google_compute_security_policy\.legacy_edge\.id\s", source)
    assert 'name        = "trusted-router-legacy-edge"' in (ROOT / "infra/cloud_armor.tf").read_text()
    groups = re.findall(r'\bgroup\s*=\s*"([^"]+)"', source)
    assert groups == [
        "projects/${local.gcp_project_id}/regions/us-central1/networkEndpointGroups/trusted-router-control-neg"
    ]
    assert control["customRequestHeaders"] == ["X-TrustedRouter-Client-IP:{client_ip_address}"]
    assert '"X-TrustedRouter-Client-IP:{client_ip_address}"' in source
    assert re.search(r"enable_cdn\s*=\s*false\b", source)
    assert control["connectionDraining"] == {"drainingTimeoutSec": 0}
    assert re.search(r"\bconnection_draining_timeout_sec\s*=\s*0\s", source)
    security = (ROOT / "scripts/deploy/_edge_security.sh").read_text()
    assert '${TR_CLOUD_ARMOR_LOG_SAMPLE_RATE:-0.1}' in security
    assert '--custom-request-header=X-TrustedRouter-Client-IP:{client_ip_address}' in security
    assert '--enable-logging' in security and '--security-policy="$policy"' in security
