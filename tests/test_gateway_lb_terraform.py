"""The gateway load balancer carries TCP, holds no key, and opens one port.

infra/gateway_lb.tf puts a proxy Network Load Balancer in front of the GCP
gateways (docs/design/gateway-load-balancer.md). These are the properties a
later edit must not lose without saying so: TLS ends in the measured workload,
the liveness port is reachable by Google's health checkers only, and the
balancer writes the PROXY line a gateway release requires from it.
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


def declared(text: str) -> list[str]:
    """Every resource the file declares, as kind.name."""
    return sorted(f"{kind}.{name}" for kind, name in re.findall(r'^resource "([^"]+)" "([^"]+)" \{', text, re.MULTILINE))


def group_entries(text: str) -> list[str]:
    """The entries of local.gateway_groups, one per line as terraform fmt writes them.

    An empty map is the documented way to switch the balancer off, so `{}` on
    one line is a map with no entries, not a parse failure.
    """
    if re.search(r"^  gateway_groups = \{\}$", text, re.MULTILINE):
        return []
    match = re.search(r"^  gateway_groups = \{\n(.*?)^  \}", text, re.MULTILINE | re.DOTALL)
    assert match is not None, "local.gateway_groups is not a map literal"
    return [line.strip() for line in match.group(1).splitlines() if line.strip()]


# The gateway groups by name, this file's map and lookup, and the backend
# service and proxy themselves: a second proxy on the same backend service
# would be a second path to the gateways with its own PROXY header setting.
# The last two are the resources' names in GCP: a second proxy can reach the
# backend service by its URL as a plain string, with no Terraform reference.
GROUP_REFERENCES = (
    "quill-enclave-mig",
    "gateway_groups",
    "google_compute_region_instance_group.gateway",
    "google_compute_backend_service.gateway",
    "google_compute_target_tcp_proxy.gateway",
    "tr-gateway-backend",
    "tr-gateway-tcp-proxy",
)


def others_naming_the_groups(files: dict[str, str]) -> set[str]:
    """Files other than gateway_lb.tf that name the gateway groups, the map or the lookup."""
    return {
        name
        for name, text in files.items()
        if name != GATEWAY_LB.name and any(reference in uncommented(text) for reference in GROUP_REFERENCES)
    }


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
    assert re.search(r'^\s*load_balancing_scheme\s*=\s*"EXTERNAL_MANAGED"$', backend, re.MULTILINE)
    assert re.search(r"^\s*port_name\s*=\s*local\.gateway_tls_port_name$", backend, re.MULTILINE)
    assert re.search(r'^\s*gateway_tls_port_name\s*=\s*"tls"$', text, re.MULTILINE)
    listener = resource(text, "google_compute_global_forwarding_rule", "gateway_tls")
    assert re.search(r'^\s*load_balancing_scheme\s*=\s*"EXTERNAL_MANAGED"$', listener, re.MULTILINE)
    assert re.search(r'^\s*ip_protocol\s*=\s*"TCP"$', listener, re.MULTILINE)
    assert re.search(r"^\s*port_range\s*=\s*tostring\(local\.gateway_tls_port\)$", listener, re.MULTILINE)
    assert re.search(r"^\s*ip_address\s*=\s*google_compute_global_address\.gateway\.id$", listener, re.MULTILINE)
    assert re.search(r"^\s*target\s*=\s*google_compute_target_tcp_proxy\.gateway\.id$", listener, re.MULTILINE)
    proxy = resource(text, "google_compute_target_tcp_proxy", "gateway")
    assert re.search(r"^\s*backend_service\s*=\s*google_compute_backend_service\.gateway\.id$", proxy, re.MULTILINE)


def test_the_file_declares_one_balancer_and_nothing_else() -> None:
    # A second listener, backend service or firewall rule beside these would
    # escape every other test here: a listener on another proxy, a backend
    # service whose draining time the groups would inherit (the longest of a
    # group's backend services wins), a rule opening the liveness port wider.
    assert not re.search(r'^module "', source(), re.MULTILINE)
    assert declared(source()) == [
        "google_compute_backend_service.gateway",
        "google_compute_firewall.gateway_health",
        "google_compute_global_address.gateway",
        "google_compute_global_forwarding_rule.gateway_tls",
        "google_compute_health_check.gateway",
        "google_compute_target_tcp_proxy.gateway",
    ]


def test_the_liveness_port_admits_googles_checkers_only() -> None:
    text = source()
    assert health_sources(text) == "local.google_lb_ranges"
    rule = resource(text, "google_compute_firewall", "gateway_health")
    assert re.search(r'^\s*direction\s*=\s*"INGRESS"$', rule, re.MULTILINE)
    assert re.findall(r"^\s*ports\s*=\s*(.+)$", rule, re.MULTILINE) == ["[tostring(local.gateway_health_port)]"]
    assert re.search(r"^\s*target_tags\s*=\s*\[local\.gateway_network_tag\]$", rule, re.MULTILINE)
    assert re.search(r'^\s*gateway_network_tag\s*=\s*"quill-enclave"$', text, re.MULTILINE)
    # One allow block, TCP, that port: a second block would open more.
    assert len(re.findall(r"^\s*(?:allow|deny)\s*\{", rule, re.MULTILINE)) == 1
    assert "dynamic" not in rule
    assert re.findall(r'^\s*protocol\s*=\s*"([a-z0-9]+)"$', rule, re.MULTILINE) == ["tcp"]
    assert not re.search(r"^\s*(?:source_tags|source_service_accounts|target_service_accounts)\s*=", rule, re.MULTILINE)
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
    entries = group_entries(text)
    parsed = [
        re.fullmatch(r'[a-z0-9]+\s*=\s*\{\s*name\s*=\s*"([^"]+)",\s*region\s*=\s*"([^"]+)"\s*\}', entry)
        for entry in entries
    ]
    assert all(parsed), entries
    # Every gateway group, or none: the empty map is the off switch
    # (docs/design/gateway-load-balancer.md), and nothing in between is.
    groups = {m.group(1): m.group(2) for m in parsed if m}
    assert len(entries) == len(groups)
    assert groups in (GATEWAY_GROUPS, {})
    lookup = re.search(
        r'^data "google_compute_region_instance_group" "gateway" \{\n(.*?)^\}', text, re.MULTILINE | re.DOTALL
    )
    assert lookup is not None
    assert re.search(r"^\s*for_each\s*=\s*local\.gateway_groups$", lookup.group(1), re.MULTILINE)
    backend = resource(text, "google_compute_backend_service", "gateway")
    assert re.search(r"^\s*for_each\s*=\s*data\.google_compute_region_instance_group\.gateway$", backend, re.MULTILINE)
    assert re.search(r"^\s*health_checks\s*=\s*\[google_compute_health_check\.gateway\.id\]$", backend, re.MULTILINE)
    # The looked-up groups are the only backends: no backend block written
    # out beside the generated ones.
    assert len(re.findall(r'^\s*dynamic "backend" \{$', backend, re.MULTILINE)) == 1
    assert not re.search(r"^\s*backend \{$", backend, re.MULTILINE)


def test_no_other_file_makes_the_gateway_groups_a_backend() -> None:
    # A second backend service over the same groups, in any file, would bring
    # its own draining time, and the longest of a group's backend services is
    # the one a rollout waits out. The groups are named here and nowhere else:
    # not by name, and not through this file's map or its lookup, which is how
    # a second balancer over the same groups would naturally be written.
    files = {path.name: path.read_text(encoding="utf-8") for path in sorted((ROOT / "infra").glob("*.tf"))}
    assert GATEWAY_LB.name in files and len(files) > 1
    assert others_naming_the_groups(files) == set()


def test_the_balancer_writes_the_proxy_line() -> None:
    # The balancer's PROXY line is the first thing on every proxied
    # connection, and the gateway release that follows requires it from
    # Google's proxy ranges (step 2 of the design note). It must not go back
    # to NONE while such a release serves: a gateway that reads lines would
    # then take a caller's own first bytes for the balancer's, and the caller
    # could name any address. The gateway release brings a deploy check of
    # the live setting (Lore-Hex/quill-cloud-proxy#977); this pins the source
    # that setting is applied from. Exactly one setting in the block, so a
    # second or conditional one cannot hide behind the first.
    text = source()
    proxy = resource(text, "google_compute_target_tcp_proxy", "gateway")
    assert re.findall(r'^\s*proxy_header\s*=\s*"([A-Z0-9_]+)"$', proxy, re.MULTILINE) == ["PROXY_V1"]
    # And nothing that keeps the written setting from being the applied one.
    # uncommented() strips # lines only, so a block comment around the line
    # would still match above while Terraform applied the default, NONE: the
    # file's configuration has no block comment (a # comment may still name a
    # glob). And the proxy ignores no change, which would leave whatever
    # production holds; other resources in the file may, as step 3 of the
    # note plans for the backend service's capacity.
    assert "/*" not in text and "*/" not in text
    assert "ignore_changes" not in proxy


def test_the_health_check_carries_no_proxy_line() -> None:
    # A health check has a proxy_header of its own, separate from the proxy's.
    # The liveness port answers plain HTTP and does not read a PROXY line, so
    # a probe that began with one would fail, every backend would go
    # unhealthy, and the balancer would have nowhere to send. The setting is
    # left out altogether (the default is NONE): writing NONE fails here too.
    check = resource(source(), "google_compute_health_check", "gateway")
    assert "proxy_header" not in check


def test_nothing_overrides_these_files() -> None:
    # Terraform merges an override file over the blocks it names, and reads
    # JSON configuration beside the .tf files. Either could set the proxy's
    # header back, ignore a change to it, put a PROXY line on the health
    # check or declare a second proxy, and the scans in this file would not
    # see it: they read *.tf and look for the resources' dotted addresses.
    # This root has neither kind of file.
    infra = ROOT / "infra"
    assert sorted(path.name for path in infra.glob("*override.tf")) == []
    assert sorted(path.name for path in infra.glob("*.tf.json")) == []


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
    assert "google_compute_firewall.other" in declared(text + '\nresource "google_compute_firewall" "other" {\n}\n')
    assert "google_compute_firewall.gateway-health-wide" in declared(
        text + '\nresource "google_compute_firewall" "gateway-health-wide" {\n}\n'
    )
    sample = (
        "locals {\n  gateway_groups = {\n"
        '    eu    = { name = "quill-enclave-mig-eu", region = "europe-west4" }\n'
        '    other = { name = "some-other-group", region = "us-central1" }\n'
        "  }\n}\n"
    )
    assert group_entries(sample) == [
        'eu    = { name = "quill-enclave-mig-eu", region = "europe-west4" }',
        'other = { name = "some-other-group", region = "us-central1" }',
    ]
    assert group_entries("locals {\n  gateway_groups = {}\n}\n") == []
    second = 'resource "google_compute_region_backend_service" "x" {\n  for_each = %s\n}\n'
    assert others_naming_the_groups(
        {
            "gateway_lb.tf": text,
            "by_lookup.tf": second % "data.google_compute_region_instance_group.gateway",
            "by_map.tf": second % "local.gateway_groups",
            "by_name.tf": '  group = "regions/us-west1/instanceGroups/quill-enclave-mig-uswest1"\n',
            "second_proxy.tf": "  backend_service = google_compute_backend_service.gateway.id\n",
            "second_listener.tf": "  target = google_compute_target_tcp_proxy.gateway.id\n",
            "second_proxy_by_url.tf": '  backend_service = "projects/p/global/backendServices/tr-gateway-backend"\n',
            "second_listener_by_url.tf": '  target = "projects/p/global/targetTcpProxies/tr-gateway-tcp-proxy"\n',
            "in_a_comment.tf": "# quill-enclave-mig-us is described in gateway_lb.tf\n",
            "unrelated.tf": 'resource "google_compute_firewall" "y" {\n}\n',
        }
    ) == {
        "by_lookup.tf",
        "by_map.tf",
        "by_name.tf",
        "second_listener.tf",
        "second_listener_by_url.tf",
        "second_proxy.tf",
        "second_proxy_by_url.tf",
    }
    widened = text.replace("source_ranges = local.google_lb_ranges", 'source_ranges = ["0.0.0.0/0"]')
    assert widened != text
    assert health_sources(widened) == '["0.0.0.0/0"]'
