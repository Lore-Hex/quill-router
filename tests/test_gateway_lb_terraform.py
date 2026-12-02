"""The gateway load balancer carries TCP, holds no key, and opens one port.

infra/gateway_lb.tf puts a proxy Network Load Balancer in front of the GCP
gateways (docs/design/gateway-load-balancer.md). These are the properties a
later edit must not lose without saying so: TLS ends in the measured workload,
the liveness port is reachable by Google's health checkers only, and the
balancer sends no PROXY line until a gateway release reads one.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GATEWAY_LB = ROOT / "infra" / "gateway_lb.tf"

# quill-cloud-proxy tools/gcp-enclave-migs.txt, the gateway fleet's inventory.
GATEWAY_GROUPS = {
    "quill-enclave-mig-us": "us-central1",
    "quill-enclave-mig-uswest1": "us-west1",
    "quill-enclave-mig-useast4": "us-east4",
    "quill-enclave-mig-eu": "europe-west4",
}


def uncommented(text: str) -> str:
    return re.sub(r"^\s*#.*$", "", text, flags=re.MULTILINE)


def resource(text: str, kind: str, name: str) -> str:
    """The body of one top-level resource block (terraform fmt closes it at column 0)."""
    match = re.search(rf'^resource "{kind}" "{name}" \{{\n(.*?)^\}}', text, re.MULTILINE | re.DOTALL)
    assert match is not None, f"{kind}.{name} is not declared"
    return match.group(1)


def key_material(text: str) -> list[str]:
    """Anything that would end TLS at the balancer, or give it a certificate."""
    return sorted(
        set(
            re.findall(
                r'"(google_compute_target_(?:ssl|https)_proxy'
                r"|google_compute_(?:managed_)?ssl_certificate"
                r'|google_certificate_manager_[a-z_]+)"',
                text,
            )
        )
    )


def health_sources(text: str) -> str:
    rule = resource(text, "google_compute_firewall", "gateway_health")
    match = re.search(r"^\s*source_ranges\s*=\s*(.+)$", rule, re.MULTILINE)
    assert match is not None
    return match.group(1).strip()


def source() -> str:
    return uncommented(GATEWAY_LB.read_text(encoding="utf-8"))


def test_the_balancer_carries_tcp_and_holds_no_key() -> None:
    text = source()
    assert key_material(text) == []
    backend = resource(text, "google_compute_backend_service", "gateway")
    assert re.search(r'^\s*protocol\s*=\s*"TCP"$', backend, re.MULTILINE)
    listener = resource(text, "google_compute_global_forwarding_rule", "gateway_tls")
    assert re.search(r'^\s*ip_protocol\s*=\s*"TCP"$', listener, re.MULTILINE)
    assert re.search(r"^\s*target\s*=\s*google_compute_target_tcp_proxy\.gateway\.id$", listener, re.MULTILINE)


def test_the_liveness_port_admits_googles_checkers_only() -> None:
    text = source()
    assert health_sources(text) == "local.google_lb_ranges"
    rule = resource(text, "google_compute_firewall", "gateway_health")
    assert re.search(r'^\s*direction\s*=\s*"INGRESS"$', rule, re.MULTILINE)
    assert re.findall(r"^\s*ports\s*=\s*(.+)$", rule, re.MULTILINE) == ["[tostring(local.gateway_health_port)]"]
    assert re.search(r"^\s*target_tags\s*=\s*\[local\.gateway_network_tag\]$", rule, re.MULTILINE)
    # The ranges are Google's health checker and proxy ranges, which the
    # Internet cannot source from, and nothing wider.
    edge = uncommented((ROOT / "infra" / "fastpath_edge_backend.tf").read_text(encoding="utf-8"))
    ranges = re.search(r"^\s*google_lb_ranges\s*=\s*\[(.*?)\]", edge, re.MULTILINE)
    assert ranges is not None
    assert sorted(re.findall(r'"([^"]+)"', ranges.group(1))) == ["130.211.0.0/22", "35.191.0.0/16"]
    # The check probes the port the rule opens, and the port is the gateway's
    # liveness port, not the port it serves clients on.
    check = resource(text, "google_compute_health_check", "gateway")
    assert re.search(r"^\s*port\s*=\s*local\.gateway_health_port$", check, re.MULTILINE)
    assert re.search(r"^\s*gateway_health_port\s*=\s*8081$", text, re.MULTILINE)
    assert re.search(r"^\s*gateway_tls_port\s*=\s*443$", text, re.MULTILINE)


def test_the_backends_are_the_gateway_fleet() -> None:
    text = source()
    groups = dict(re.findall(r'\{\s*name\s*=\s*"(quill-enclave-mig-[a-z0-9]+)",\s*region\s*=\s*"([a-z0-9-]+)"\s*\}', text))
    assert groups == GATEWAY_GROUPS
    backend = resource(text, "google_compute_backend_service", "gateway")
    assert re.search(r"^\s*for_each\s*=\s*data\.google_compute_region_instance_group\.gateway$", backend, re.MULTILINE)
    assert re.search(r"^\s*health_checks\s*=\s*\[google_compute_health_check\.gateway\.id\]$", backend, re.MULTILINE)


def test_no_proxy_line_until_the_gateway_reads_one() -> None:
    # A PROXY line ahead of the ClientHello breaks every handshake against a
    # gateway that does not parse it. Changing this value is step 2 of the
    # design note and ships with the gateway release that reads the line;
    # change this test in the same pull request, and say which release.
    proxy = resource(source(), "google_compute_target_tcp_proxy", "gateway")
    assert re.findall(r'^\s*proxy_header\s*=\s*"([A-Z0-9_]+)"$', proxy, re.MULTILINE) == ["NONE"]


def test_draining_does_not_slow_a_gateway_rollout_yet() -> None:
    # A group that is a backend waits out this time before deleting any
    # instance, a rollout's old instances included. The gateway rollout's
    # stable waits (quill-cloud-proxy) have no room for it; raising it is step
    # 3 of the design note and ships with those waits. Change this test in the
    # pull request that raises it, and name the change that made the room.
    backend = resource(source(), "google_compute_backend_service", "gateway")
    assert re.findall(r"^\s*connection_draining_timeout_sec\s*=\s*(\d+)$", backend, re.MULTILINE) == ["0"]


def test_the_address_cannot_be_released_by_a_plan() -> None:
    address = resource(source(), "google_compute_global_address", "gateway")
    assert re.search(r"^\s*prevent_destroy\s*=\s*true$", address, re.MULTILINE)


def test_the_checks_find_what_they_guard_against() -> None:
    text = source()
    assert key_material(text + '\nresource "google_compute_target_ssl_proxy" "x" {\n}\n') == [
        "google_compute_target_ssl_proxy"
    ]
    assert key_material(text + '\nresource "google_certificate_manager_certificate" "x" {\n}\n') == [
        "google_certificate_manager_certificate"
    ]
    widened = text.replace("source_ranges = local.google_lb_ranges", 'source_ranges = ["0.0.0.0/0"]')
    assert widened != text
    assert health_sources(widened) == '["0.0.0.0/0"]'
