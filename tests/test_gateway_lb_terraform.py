"""The gateway load balancer carries TCP, holds no key, and opens one port.

infra/gateway_lb.tf puts a proxy Network Load Balancer in front of the GCP
gateways (docs/design/gateway-load-balancer.md). These are the properties a
later edit must not lose without saying so: TLS ends in the measured workload,
the liveness port is reachable by Google's health checkers only, the balancer
writes the PROXY line a gateway release requires from it, the backend set
is left to the gateway rollout, which drains a region by its backend's
capacity, and the balancer keeps no log of who connects.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GATEWAY_LB = ROOT / "infra" / "gateway_lb.tf"
# The groups' autoscalers (tests/test_gateway_autoscalers_terraform.py).
GATEWAY_AUTOSCALERS = ROOT / "infra" / "gateway_autoscalers.tf"

# quill-cloud-proxy tools/gcp-enclave-migs.txt, the gateway fleet's inventory.
GATEWAY_GROUPS = {
    "quill-enclave-mig-us": "us-central1",
    "quill-enclave-mig-uswest1": "us-west1",
    "quill-enclave-mig-useast4": "us-east4",
    "quill-enclave-mig-eu": "europe-west4",
}

# quill-cloud-proxy tools/gcp_gateway_balancer.py, CAPACITY_OWNER_MARKER. The
# gateway tooling reads the live backend service's description for it before
# it turns the reconciler's balancer setting on or publishes the balancer's
# address: it is how that tooling knows Terraform leaves the backends alone.
CAPACITY_OWNER_MARKER = "[gateway-rollout-owns-capacity]"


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

    An empty map (`{}` on one line) is not read: it was the off switch while
    Terraform owned the backend set, and it would now read as "off" while
    every live backend stayed.
    """
    match = re.search(r"^  gateway_groups = \{\n(.*?)^  \}", text, re.MULTILINE | re.DOTALL)
    assert match is not None, "local.gateway_groups is not a map literal"
    return [line.strip() for line in match.group(1).splitlines() if line.strip()]


# The backend service and proxy themselves: a second proxy on the same backend
# service would be a second path to the gateways with its own PROXY header
# setting. The last two are the resources' names in GCP: a second proxy can
# reach the backend service by its URL as a plain string, with no Terraform
# reference.
BALANCER_REFERENCES = (
    "google_compute_backend_service.gateway",
    "google_compute_target_tcp_proxy.gateway",
    "tr-gateway-backend",
    "tr-gateway-tcp-proxy",
)
# And the gateway groups by name, this file's map and its lookup.
GROUP_REFERENCES = (
    "quill-enclave-mig",
    "gateway_groups",
    "google_compute_region_instance_group.gateway",
    *BALANCER_REFERENCES,
)

# Every top-level block that makes or reads something, with its first label,
# quoted or not (HCL accepts both, and terraform fmt does not add quotes).
CONFIGURATION_BLOCKS = re.compile(r'^\s*(resource|data|ephemeral|module)\s+"?([\w-]+)"?', re.MULTILINE)


def scales_and_nothing_else(text: str) -> bool:
    """The file declares region autoscalers and nothing else: no data source, module or other resource."""
    blocks = CONFIGURATION_BLOCKS.findall(uncommented(text))
    return bool(blocks) and set(blocks) == {("resource", "google_compute_region_autoscaler")}


def others_naming_the_groups(files: dict[str, str]) -> set[str]:
    """Files other than gateway_lb.tf that name the gateway groups, the map or the lookup.

    gateway_autoscalers.tf scales the groups, so it names them through the
    map. It may, while it declares autoscalers and nothing else, which cannot
    be a path to the gateways, and names neither the backend service nor the
    proxy.
    """
    return {
        name
        for name, text in files.items()
        if name != GATEWAY_LB.name
        and any(
            reference in uncommented(text)
            for reference in (
                BALANCER_REFERENCES
                if name == GATEWAY_AUTOSCALERS.name and scales_and_nothing_else(text)
                else GROUP_REFERENCES
            )
        )
    }


def ignored(text: str) -> dict[str, list[str]]:
    """What each resource in the file tells Terraform to ignore, as written on one line."""
    found: dict[str, list[str]] = {}
    for kind, name in re.findall(r'^resource "([^"]+)" "([^"]+)" \{', text, re.MULTILINE):
        entries = re.findall(r"^\s*ignore_changes\s*=\s*(.+)$", resource(text, kind, name), re.MULTILINE)
        if entries:
            found[f"{kind}.{name}"] = entries
    return found


def capacity_owner(text: str) -> tuple[bool, bool]:
    """(the backend service's description carries the marker, it ignores exactly its backend set)."""
    backend = resource(text, "google_compute_backend_service", "gateway")
    descriptions = re.findall(r'^\s*description\s*=\s*"([^"]*)"$', backend, re.MULTILINE)
    assert len(descriptions) == 1, descriptions
    return (
        descriptions[0].endswith(" " + CAPACITY_OWNER_MARKER) and text.count(CAPACITY_OWNER_MARKER) == 1,
        ignored(text) == {"google_compute_backend_service.gateway": ["[backend]"]} and text.count("ignore_changes") == 1,
    )


def backend_check(text: str) -> str:
    """The body of the check that compares the live backends with the map."""
    match = re.search(r'^check "gateway_backends_are_the_gateway_groups" \{\n(.*?)^\}', text, re.MULTILINE | re.DOTALL)
    assert match is not None, "the check on the live backends is not declared"
    return match.group(1)


# What the check asserts, as terraform fmt writes it: the live groups equal
# the map's. Each live group is reduced to its regional path inside try(), so
# a group of another kind is compared whole and fails the comparison; without
# the try() it would raise, and an error in a check's condition fails every
# plan of the root.
BACKEND_CHECK_CONDITION = [
    "toset([for backend in google_compute_backend_service.gateway.backend : "
    'try(regex("regions/[^/]+/instanceGroups/[^/]+$", backend.group), backend.group)])',
    '== toset([for group in values(local.gateway_groups) : "regions/${group.region}/instanceGroups/${group.name}"])',
]


def backend_check_condition(text: str) -> list[str]:
    """The lines of the check's one condition, as written."""
    conditions = re.findall(r"^    condition = \(\n(.*?)^    \)$", backend_check(text), re.MULTILINE | re.DOTALL)
    assert len(conditions) == 1, "the check has one parenthesised condition"
    return [line.strip() for line in conditions[0].splitlines()]


def connection_logging(text: str) -> list[list[str]]:
    """The settings of each log_config block of the backend service, a line each."""
    backend = resource(text, "google_compute_backend_service", "gateway")
    return [
        [line.strip() for line in body.splitlines() if line.strip()]
        for body in re.findall(r"^  log_config \{\n(.*?)^  \}$", backend, re.MULTILINE | re.DOTALL)
    ]


# What would read the balancer's connection logs: its three resources by
# their names in GCP (a log filter names them as resource labels) and the
# log resource types of Google's proxy balancers.
CONNECTION_LOG_REFERENCES = (
    "tr-gateway-backend",
    "tr-gateway-tcp-proxy",
    "tr-gateway-tls",
    "l4_proxy_rule",
    "tcp_ssl_proxy_rule",
)


def others_reading_connection_logs(files: dict[str, str]) -> set[str]:
    """Files other than gateway_lb.tf that name what a filter on the balancer's logs would."""
    return {
        name
        for name, text in files.items()
        if name != GATEWAY_LB.name and any(reference in uncommented(text) for reference in CONNECTION_LOG_REFERENCES)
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
    # Every gateway group. The map is what the backend service is created
    # with and what the check below compares the live backends to; it is no
    # longer a switch (docs/design/gateway-load-balancer.md).
    groups = {m.group(1): m.group(2) for m in parsed if m}
    assert len(entries) == len(groups)
    assert groups == GATEWAY_GROUPS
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


def test_terraform_leaves_the_backend_set_to_the_rollout() -> None:
    # The gateway rollout drains a region by setting its backend's capacity
    # to 0, and restores it after the region's gates. An apply of this root
    # in between must not put the capacity back: balancer traffic would go to
    # instances no gate has passed. Capacity is one field of an element of a
    # set, which Terraform cannot ignore by itself, so the backend service
    # ignores its whole backend set, and only that: an ignore of anything
    # else here, or on any other resource of the file, would leave whatever
    # production holds.
    text = source()
    assert ignored(text) == {"google_compute_backend_service.gateway": ["[backend]"]}
    # One ignore in the file, on one line: a second, or a list spread over
    # lines that the reader above would see only the first bracket of.
    assert text.count("ignore_changes") == 1
    assert len(re.findall(r"^\s*lifecycle \{$", resource(text, "google_compute_backend_service", "gateway"), re.M)) == 1


def test_the_marker_says_what_the_lifecycle_does() -> None:
    # The gateway tooling cannot read this file at run time. It reads the
    # live backend service's description, and takes the marker to mean that
    # the lifecycle rule above has been applied. So the two go together: the
    # marker without the rule would tell the tooling a drain is safe from an
    # apply when it is not, and the rule without the marker keeps the
    # reconciler's setting off for no reason anyone could find.
    assert capacity_owner(source()) == (True, True)


def test_a_plan_says_when_the_live_backends_are_not_the_map() -> None:
    # With the backend set ignored, Terraform no longer corrects a backend
    # added or removed by hand, or a map edit that nobody carried out. The
    # check block warns on every plan while the two differ. It reads the
    # resource (refreshed, so live) and not a second lookup, and it compares
    # membership only: capacity is the rollout's.
    text = source()
    check = backend_check(text)
    assert len(re.findall(r"^\s*assert \{$", check, re.MULTILINE)) == 1
    assert "for backend in google_compute_backend_service.gateway.backend : " in check
    assert "for group in values(local.gateway_groups) : " in check
    assert not re.search(r"^\s*data ", check, re.MULTILINE)
    assert "capacity_scaler" not in check
    # The comparison itself: the two sets are EQUAL. A condition that is
    # always true, or that asks for a difference, would never warn or always
    # warn. And every regex() is inside a try(): a backend that is not a
    # regional instance group must make the check warn, not make the plan of
    # the whole root fail.
    assert backend_check_condition(text) == BACKEND_CHECK_CONDITION
    assert check.count("regex(") == check.count("try(regex(") == 1
    assert len(re.findall(r"^\s*condition\s*=", check, re.MULTILINE)) == 1
    assert len(re.findall(r"^\s*error_message\s*=", check, re.MULTILINE)) == 1


def test_no_other_file_makes_the_gateway_groups_a_backend() -> None:
    # A second backend service over the same groups, in any file, breaks the
    # rollout's drain: GCP refuses a capacity for a group that differs from
    # the capacity another backend service gives the same group (400
    # INCOMPATIBLE_BACKEND_SERVICES, seen in production on 2026-12-06 with the
    # dark test listeners), so a region could no longer be taken out of the
    # balancer. It would also bring its own draining time, and the longest of
    # a group's backend services is the one a rollout waits out. The groups
    # are named here and nowhere else:
    # not by name, and not through this file's map or its lookup, which is how
    # a second balancer over the same groups would naturally be written. The
    # one exception is the groups' autoscalers, in a file that declares
    # nothing else (others_naming_the_groups).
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
    # production holds; the one ignore in the file is the backend service's
    # backend set (test_terraform_leaves_the_backend_set_to_the_rollout).
    assert "/*" not in text and "*/" not in text
    assert "ignore_changes" not in proxy


def test_the_health_check_asks_for_readiness_and_its_body() -> None:
    # /ready answers 200 "ready" only once the gateway has served an
    # attestation (Lore-Hex/quill-cloud-proxy#1005). The body matters: an
    # older image answers "ok" with 200 on every path, so a path check alone
    # would admit it. The gateway tooling refuses the setting mixed or only
    # unless the check reads exactly HTTP, the health port, /ready and ready.
    check = resource(source(), "google_compute_health_check", "gateway")
    http = re.search(r"http_health_check\s*\{(.*?)\}", check, re.DOTALL)
    assert http is not None
    body = http.group(1)
    assert re.findall(r'^\s*request_path\s*=\s*"([^"]*)"\s*$', body, re.MULTILINE) == ["/ready"]
    assert re.findall(r'^\s*response\s*=\s*"([^"]*)"\s*$', body, re.MULTILINE) == ["ready"]
    assert re.search(r"^\s*port\s*=\s*local\.gateway_health_port\s*$", body, re.MULTILINE)
    # One HTTP check, nothing else (the tooling reads exactly one).
    assert len(re.findall(r"^\s*(https?|http2|tcp|ssl|grpc)_health_check\s*\{", check, re.MULTILINE)) == 1


def test_the_readiness_pin_rejects_a_liveness_check() -> None:
    # Negative control: the pin above fails for today's liveness check and
    # for a path without the body.
    for http in ('request_path = "/"', 'request_path = "/ready"'):
        check = f"http_health_check {{\n    port = local.gateway_health_port\n    {http}\n  }}"
        body = re.search(r"http_health_check\s*\{(.*?)\}", check, re.DOTALL)
        assert body is not None
        found = re.findall(r'^\s*response\s*=\s*"([^"]*)"\s*$', body.group(1), re.MULTILINE)
        assert found != ["ready"]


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
    # stable waits (quill-cloud-proxy) have no room for it: the rollout job's
    # modelled worst case is 354.5 of its 355 minutes. Raising it belongs to
    # step 5 of the design note, which has the plan and what must be proven
    # first. Change this test in the pull request that raises it, and name
    # the gateway change that made the room.
    backend = resource(source(), "google_compute_backend_service", "gateway")
    assert re.findall(r"^\s*connection_draining_timeout_sec\s*=\s*(\d+)$", backend, re.MULTILINE) == ["0"]


def test_the_balancer_keeps_no_connection_log() -> None:
    # A connection log line of the backend service carries the caller's
    # address. The cutover's decision is privacy first: no connection logs,
    # sampled or not, from before the first customer connection
    # (docs/design/gateway-load-balancer.md, "Decisions for the operator").
    # The block is written out with logging off, because the provider takes
    # log_config as computed: a configuration without the block plans nothing
    # and leaves whatever production holds. One block, one setting, so a
    # sample rate or a second block cannot sit beside it.
    assert connection_logging(source()) == [["enable = false"]]


def test_nothing_reads_the_balancers_connection_logs() -> None:
    # The logs were turned off on the ground that nothing depends on them: the
    # balancer's alerts read the DNS reconciler's lines
    # (infra/gateway_balancer_alerts.tf), and no log metric, sink or
    # exclusion names this balancer. A file that starts to read them belongs
    # in the same change as turning them back on.
    files = {path.name: path.read_text(encoding="utf-8") for path in sorted((ROOT / "infra").glob("*.tf"))}
    assert "gateway_balancer_alerts.tf" in files
    assert others_reading_connection_logs(files) == set()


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
    # The empty map is refused, not read as "no groups".
    try:
        group_entries("locals {\n  gateway_groups = {}\n}\n")
    except AssertionError as refused:
        assert "not a map literal" in str(refused)
    else:
        raise AssertionError("an empty gateway_groups map was read as a state of the balancer")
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
    # The autoscalers' file may name the groups while it scales them and does
    # nothing else; the same text in another file may not, and neither may
    # that file once it declares anything beside the autoscalers.
    scaling = 'resource "google_compute_region_autoscaler" "gateway" {\n  for_each = local.gateway_groups\n}\n'
    autoscalers = GATEWAY_AUTOSCALERS.read_text(encoding="utf-8")
    assert scales_and_nothing_else(autoscalers) and scales_and_nothing_else(scaling)
    assert others_naming_the_groups(
        {
            "gateway_lb.tf": text,
            GATEWAY_AUTOSCALERS.name: autoscalers,
            "second_autoscalers.tf": scaling,
        }
    ) == {"second_autoscalers.tf"}
    for beside in (
        second % "local.gateway_groups",
        "resource google_compute_region_backend_service x {\n  for_each = local.gateway_groups\n}\n",
        'data "google_compute_region_instance_group" "again" {\n  for_each = local.gateway_groups\n}\n',
        'module "balancer" {\n  groups = local.gateway_groups\n}\n',
    ):
        assert not scales_and_nothing_else(scaling + beside)
        assert others_naming_the_groups({GATEWAY_AUTOSCALERS.name: scaling + beside}) == {GATEWAY_AUTOSCALERS.name}
    assert not scales_and_nothing_else("# nothing but a comment\n")
    for balancer in BALANCER_REFERENCES:
        assert others_naming_the_groups({GATEWAY_AUTOSCALERS.name: scaling + f'  x = "{balancer}"\n'}) == {
            GATEWAY_AUTOSCALERS.name
        }
    widened = text.replace("source_ranges = local.google_lb_ranges", 'source_ranges = ["0.0.0.0/0"]')
    assert widened != text
    assert health_sources(widened) == '["0.0.0.0/0"]'
    # The ignore: widened, moved to everything, spread over lines, added to
    # the proxy, or gone. And the marker without the rule, or the rule
    # without the marker.
    rule = "    ignore_changes = [backend]\n"
    assert text.count(rule) == 1
    for other in (
        "    ignore_changes = [backend, connection_draining_timeout_sec]\n",
        "    ignore_changes = all\n",
        "    ignore_changes = [\n      backend,\n      health_checks,\n    ]\n",
    ):
        assert ignored(text.replace(rule, other)) != {"google_compute_backend_service.gateway": ["[backend]"]}
        assert capacity_owner(text.replace(rule, other)) == (True, False)
    on_the_proxy = text.replace(
        '  proxy_header = "PROXY_V1"\n', '  proxy_header = "PROXY_V1"\n\n  lifecycle {\n    ignore_changes = [proxy_header]\n  }\n'
    )
    assert on_the_proxy != text
    assert ignored(on_the_proxy)["google_compute_target_tcp_proxy.gateway"] == ["[proxy_header]"]
    assert capacity_owner(on_the_proxy) == (True, False)
    assert capacity_owner(text.replace(rule, "")) == (True, False)
    # The check: its comparison turned round or made always true, and a
    # regex() that can raise again.
    compared = "      == toset([for group in values(local.gateway_groups)"
    assert text.count(compared) == 1
    assert backend_check_condition(text.replace(compared, compared.replace("==", "!="))) != BACKEND_CHECK_CONDITION
    assert backend_check_condition(text.replace(compared, "      || true || toset([for group in values(local.gateway_groups)")) != BACKEND_CHECK_CONDITION
    bare = text.replace(
        'try(regex("regions/[^/]+/instanceGroups/[^/]+$", backend.group), backend.group)',
        'regex("regions/[^/]+/instanceGroups/[^/]+$", backend.group)',
    )
    assert bare != text
    assert backend_check_condition(bare) != BACKEND_CHECK_CONDITION
    assert backend_check(bare).count("try(regex(") == 0
    assert capacity_owner(text.replace(" " + CAPACITY_OWNER_MARKER, "")) == (False, True)
    assert capacity_owner(text + f'\nlocals {{\n  second = "x {CAPACITY_OWNER_MARKER}"\n}}\n') == (False, True)
    # Connection logging: back on, sampled, or the block gone (which plans
    # nothing and leaves it as it is live). The health check's own log_config
    # is not the backend service's.
    logging_off = "  log_config {\n    enable = false\n  }\n"
    assert text.count(logging_off) == 1
    for other in (
        "  log_config {\n    enable = true\n  }\n",
        "  log_config {\n    enable      = true\n    sample_rate = 0.01\n  }\n",
        "  log_config {\n    enable      = false\n    sample_rate = 1.0\n  }\n",
        "",
    ):
        assert connection_logging(text.replace(logging_off, other)) != [["enable = false"]]
    assert connection_logging(text.replace(logging_off, logging_off + "\n" + logging_off)) != [["enable = false"]]
    assert others_reading_connection_logs(
        {
            "gateway_lb.tf": text,
            "by_backend.tf": '  filter = "resource.labels.backend_service_name=\\"tr-gateway-backend\\""\n',
            "by_rule.tf": '  filter = "resource.labels.forwarding_rule_name=\\"tr-gateway-tls\\""\n',
            "by_type.tf": '  filter = "resource.type=\\"l4_proxy_rule\\""\n',
            "in_a_comment.tf": "# tr-gateway-tls logs nothing\n",
            "unrelated.tf": '  filter = "resource.type=\\"http_load_balancer\\""\n',
        }
    ) == {"by_backend.tf", "by_rule.tf", "by_type.tf"}
