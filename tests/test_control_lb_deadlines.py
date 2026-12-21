"""Keep the authorization edge deadline outside the billing work budget."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# The route's Terraform as the second change has it, read from here until it is in infra/.
ROUTE_INFRA = ROOT / "tests" / "fixtures" / "settle_route"


def test_authorize_route_has_an_explicit_deadline_above_billing_budget() -> None:
    from trusted_router.routes.internal.gateway import _BILLING_PATH_SPANNER_BUDGET_SECONDS
    from trusted_router.storage_gcp_io import _ROLLBACK_FLOOR_SECONDS

    # quill-cloud-proxy enclave-go/internal/trustedrouter/http_client_direct.go:
    # ResponseHeaderTimeout. The balancer must answer before the enclave gives up.
    enclave_response_header_seconds = 25
    for route_dir in (ROOT / "infra", ROUTE_INFRA):
        source = (route_dir / "control_lb_url_map.tf").read_text(encoding="utf-8")
        source = re.sub(r"^\s*#.*$", "", source, flags=re.MULTILINE)
        # Terraform fmt gives top-level path rules four-space indentation.
        rules = re.findall(r"^    path_rule \{\n(.*?)^    \}", source, re.MULTILINE | re.DOTALL)
        authorize_rules = [rule for rule in rules if 'paths = ["/internal/gateway/authorize"]' in rule]
        assert len(authorize_rules) == 1, route_dir
        timeout = re.search(r"route_action\s*\{\s*timeout\s*\{\s*seconds\s*=\s*(\d+)\s*\}", authorize_rules[0])
        assert timeout is not None, f"{route_dir}: Authorize must not inherit the fast-path backend's 8s timeout"
        seconds = int(timeout.group(1))
        assert _BILLING_PATH_SPANNER_BUDGET_SECONDS + _ROLLBACK_FLOOR_SECONDS <= seconds, route_dir
        assert seconds < enclave_response_header_seconds, route_dir


SETTLE_WEIGHT_STEPS = frozenset({0, 1, 5, 50, 100})


def _settle_weight(edge_backend_source: str) -> int:
    uncommented = re.sub(r"^\s*#.*$", "", edge_backend_source, flags=re.MULTILINE)
    matches = re.findall(r"^\s*fastpath_edge_settle_weight\s*=\s*(-?\d+)\s*$", uncommented, re.MULTILINE)
    assert len(matches) == 1, matches
    return int(matches[0], 10)


def test_settle_route_has_an_explicit_deadline_and_keeps_existing_rule_indices() -> None:
    source = (ROUTE_INFRA / "control_lb_url_map.tf").read_text(encoding="utf-8")
    source = re.sub(r"^\s*#.*$", "", source, flags=re.MULTILINE)
    matcher = source.split('name            = "trusted-router-service-surfaces"', 1)[1]
    matcher = matcher.split('\n  }\n', 1)[0]
    blocks = re.findall(r'^    (?:dynamic "path_rule"|path_rule) \{\n(.*?)^    \}', matcher, re.MULTILINE | re.DOTALL)
    assert len(blocks) == 8
    # Existing rules stay at their original indices 0..6, with the new weighted
    # settle rule appended at index 7.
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
    edge_backend = (ROUTE_INFRA / "fastpath_edge_backend.tf").read_text(encoding="utf-8")
    assert _settle_weight(edge_backend) in SETTLE_WEIGHT_STEPS


def test_settle_weight_accepts_every_runbook_step_and_rejects_other_weights() -> None:
    source = (ROUTE_INFRA / "fastpath_edge_backend.tf").read_text(encoding="utf-8")
    configured = _settle_weight(source)
    assert configured in SETTLE_WEIGHT_STEPS
    for step in sorted(SETTLE_WEIGHT_STEPS):
        updated, count = re.subn(
            rf"^(\s*fastpath_edge_settle_weight\s*=\s*){configured}(\s*)$",
            rf"\g<1>{step}\g<2>",
            source,
            flags=re.MULTILINE,
        )
        assert count == 1
        if step != configured:
            assert updated != source
        assert _settle_weight(updated) in SETTLE_WEIGHT_STEPS
    for invalid in (-1, 2, 10, 25, 101):
        updated, count = re.subn(
            rf"^(\s*fastpath_edge_settle_weight\s*=\s*){configured}(\s*)$",
            rf"\g<1>{invalid}\g<2>",
            source,
            flags=re.MULTILINE,
        )
        assert count == 1
        assert updated != source
        assert _settle_weight(updated) not in SETTLE_WEIGHT_STEPS


def test_authorize_rule_is_byte_for_byte_unchanged() -> None:
    import hashlib

    for route_dir in (ROOT / "infra", ROUTE_INFRA):
        source = (route_dir / "control_lb_url_map.tf").read_text(encoding="utf-8")
        start = source.index("    # The enclave's authorize")
        # Include the original explanatory comments, path, deadline and weights.
        end = source.index("\n    }", source.index("    path_rule {", start)) + len("\n    }")
        assert hashlib.sha256(source[start:end].encode()).hexdigest() == (
            "9e80c5b2464d684be63eeeb378e17057bbf15de150a37de6e9b8ebb60c7b3fbc"
        ), route_dir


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
