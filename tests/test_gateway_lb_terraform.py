"""The gateway load balancer carries TCP, holds no key, and opens one port.

infra/gateway_lb.tf puts a proxy Network Load Balancer in front of the GCP
gateways (docs/design/gateway-load-balancer.md). These are the properties a
later edit must not lose without saying so: TLS ends in the measured workload,
the liveness port is reachable by Google's health checkers only, the balancer
writes the PROXY line a gateway release requires from it, the backend set
is left to the gateway rollout, which drains a region by its backend's
capacity, and the balancer keeps no log of who connects.

infra/gateway_lb_regional_test.tf adds one dark test listener per region: the
same path narrowed to one region's group, at full capacity, under fixed names
the gateway tooling looks up, and never in DNS. Its tests hold it to the
balancer's settings, so a region tested there meets what the balancer gives
it.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GATEWAY_LB = ROOT / "infra" / "gateway_lb.tf"
# The groups' autoscalers (tests/test_gateway_autoscalers_terraform.py).
GATEWAY_AUTOSCALERS = ROOT / "infra" / "gateway_autoscalers.tf"
# One dark test listener per region, beside the balancer.
REGION_TEST_LISTENERS = ROOT / "infra" / "gateway_lb_regional_test.tf"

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

# The test listeners' names in GCP, by the key of local.gateway_groups. The
# gateway tooling in quill-cloud-proxy looks them up by exactly these names,
# so a rename here breaks it without any error in this repository.
REGION_TEST_NAMES = {
    "google_compute_global_address": {
        "tr-gateway-test-us",
        "tr-gateway-test-uswest1",
        "tr-gateway-test-useast4",
        "tr-gateway-test-eu",
    },
    "google_compute_backend_service": {
        "tr-gateway-test-backend-us",
        "tr-gateway-test-backend-uswest1",
        "tr-gateway-test-backend-useast4",
        "tr-gateway-test-backend-eu",
    },
    "google_compute_target_tcp_proxy": {
        "tr-gateway-test-tcp-proxy-us",
        "tr-gateway-test-tcp-proxy-uswest1",
        "tr-gateway-test-tcp-proxy-useast4",
        "tr-gateway-test-tcp-proxy-eu",
    },
    "google_compute_global_forwarding_rule": {
        "tr-gateway-test-us",
        "tr-gateway-test-uswest1",
        "tr-gateway-test-useast4",
        "tr-gateway-test-eu",
    },
}
# What the test listeners' file declares, each resource once per region.
REGION_TEST_RESOURCES = sorted(f"{kind}.region_test" for kind in REGION_TEST_NAMES)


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


def listens_per_region_and_nothing_else(text: str) -> bool:
    """The file declares the four test listener resources, once each, and no other block.

    In a file terraform fmt has written, only a top-level block's first line
    and its closing brace start at column 0, so this sees every block: an
    output (which would put an address in the apply's public log), a data
    source, a module, a check, a second resource of the same kinds.
    """
    code = uncommented(text)
    blocks = CONFIGURATION_BLOCKS.findall(code)
    top_level = re.findall(r"^([A-Za-z_][\w-]*)\b", code, re.MULTILINE)
    return (
        sorted(blocks) == sorted(("resource", kind) for kind in REGION_TEST_NAMES)
        and declared(text) == REGION_TEST_RESOURCES
        and top_level == ["resource"] * len(REGION_TEST_NAMES)
    )


def others_naming_the_groups(files: dict[str, str]) -> set[str]:
    """Files other than gateway_lb.tf that name the gateway groups, the map or the lookup.

    gateway_autoscalers.tf scales the groups, so it names them through the
    map. It may, while it declares autoscalers and nothing else, which cannot
    be a path to the gateways, and names neither the backend service nor the
    proxy.

    gateway_lb_regional_test.tf gives each group a dark test listener, so it
    names the map and the lookup. It may, while it declares the four test
    listener resources and nothing else, and names neither the balancer's
    backend service nor its proxy, nor a group by name: what its backend
    services hold and copy is pinned by the tests on that file.
    """

    def references(name: str, text: str) -> tuple[str, ...]:
        if name == GATEWAY_AUTOSCALERS.name and scales_and_nothing_else(text):
            return BALANCER_REFERENCES
        if name == REGION_TEST_LISTENERS.name and listens_per_region_and_nothing_else(text):
            return (*BALANCER_REFERENCES, "quill-enclave-mig")
        return GROUP_REFERENCES

    return {
        name
        for name, text in files.items()
        if name != GATEWAY_LB.name and any(reference in uncommented(text) for reference in references(name, text))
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


def connection_logging(text: str, name: str = "gateway") -> list[list[str]]:
    """The settings of each log_config block of the backend service, a line each."""
    backend = resource(text, "google_compute_backend_service", name)
    return [
        [line.strip() for line in body.splitlines() if line.strip()]
        for body in re.findall(r"^  log_config \{\n(.*?)^  \}$", backend, re.MULTILINE | re.DOTALL)
    ]


# What would read the balancer's connection logs: its three resources by
# their names in GCP (a log filter names them as resource labels), the test
# listeners' by their common prefix, and the log resource types of Google's
# proxy balancers.
CONNECTION_LOG_REFERENCES = (
    "tr-gateway-backend",
    "tr-gateway-tcp-proxy",
    "tr-gateway-tls",
    "tr-gateway-test-",
    "l4_proxy_rule",
    "tcp_ssl_proxy_rule",
)


def others_reading_connection_logs(files: dict[str, str]) -> set[str]:
    """Files that name what a filter on the balancer's or the test listeners' logs would.

    The two files that declare those resources are left out.
    """
    return {
        name
        for name, text in files.items()
        if name not in {GATEWAY_LB.name, REGION_TEST_LISTENERS.name}
        and any(reference in uncommented(text) for reference in CONNECTION_LOG_REFERENCES)
    }


def health_sources(text: str) -> str:
    rule = resource(text, "google_compute_firewall", "gateway_health")
    match = re.search(r"^\s*source_ranges\s*=\s*(.+)$", rule, re.MULTILINE)
    assert match is not None
    return match.group(1).strip()


def source() -> str:
    return uncommented(GATEWAY_LB.read_text(encoding="utf-8"))


def region_test_source() -> str:
    return uncommented(REGION_TEST_LISTENERS.read_text(encoding="utf-8"))


def written(body: str, key: str) -> list[str]:
    """Every value written for `key` in a block's body, as terraform fmt writes it."""
    return re.findall(rf"^\s*{key}\s*=\s*(.+?)\s*$", body, re.MULTILINE)


def proxy_header(text: str, name: str) -> list[str]:
    """The proxy_header settings of one target TCP proxy."""
    proxy = resource(text, "google_compute_target_tcp_proxy", name)
    return re.findall(r'^\s*proxy_header\s*=\s*"([A-Z0-9_]+)"$', proxy, re.MULTILINE)


def region_test_names(text: str, keys: list[str]) -> dict[str, set[str]]:
    """Each test listener resource's name in GCP, rendered for every key of the map."""
    names: dict[str, set[str]] = {}
    for kind in REGION_TEST_NAMES:
        templates = re.findall(r'^\s*name\s*=\s*"([^"]+)"$', resource(text, kind, "region_test"), re.MULTILINE)
        assert len(templates) == 1, (kind, templates)
        names[kind] = {templates[0].replace("${each.key}", key) for key in keys}
    return names


def group_keys(text: str) -> list[str]:
    """The keys of local.gateway_groups."""
    keys = [re.match(r"([a-z0-9]+)\s*=", entry) for entry in group_entries(text)]
    assert all(keys)
    return [key.group(1) for key in keys if key]


# DNS records this root can write, in any provider it uses or might.
DNS_RESOURCE = re.compile(
    r'^resource "((?:google_dns|aws_route53|cloudflare|azurerm_dns)_[a-z_]+)" "([^"]+)" \{', re.MULTILINE
)
# How a configuration would name a test listener's address: through the
# address or the listener's resource, or by the names in GCP (a data lookup).
TEST_ADDRESS_REFERENCES = (
    "google_compute_global_address.region_test",
    "google_compute_global_forwarding_rule.region_test",
    "tr-gateway-test-",
)


def dns_naming_a_test_address(files: dict[str, str]) -> set[str]:
    """Every DNS resource, in any file, whose body names a test listener's address."""
    found = set()
    for name, text in files.items():
        code = uncommented(text)
        for kind, label in DNS_RESOURCE.findall(code):
            if any(reference in resource(code, kind, label) for reference in TEST_ADDRESS_REFERENCES):
                found.add(f"{name}:{kind}.{label}")
    return found


def others_naming_the_test_listeners(files: dict[str, str]) -> set[str]:
    """Files other than gateway_lb_regional_test.tf that name a test listener at all."""
    references = (*TEST_ADDRESS_REFERENCES, *(f"{kind}.region_test" for kind in REGION_TEST_NAMES))
    return {
        name
        for name, text in files.items()
        if name != REGION_TEST_LISTENERS.name and any(reference in uncommented(text) for reference in references)
    }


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
    # The per-region test listeners are in their own file, under their own
    # tests below.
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
    # A second backend service over the same groups, in any file, would bring
    # its own draining time, and the longest of a group's backend services is
    # the one a rollout waits out. The groups are named here and nowhere else:
    # not by name, and not through this file's map or its lookup, which is how
    # a second balancer over the same groups would naturally be written. The
    # exceptions are the groups' autoscalers and the per-region test
    # listeners, each in a file that declares nothing else
    # (others_naming_the_groups). The test listeners' backend services do
    # make the groups backends a second time, so their draining time is held
    # to the balancer's (test_each_test_backend_copies_the_balancers_settings).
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


def test_the_test_listeners_file_declares_them_and_nothing_else() -> None:
    # An address, a listener, a proxy and a backend service per region, and
    # no other block: not an output, which would print the addresses in the
    # apply's public log, and not a second backend service over the groups.
    assert REGION_TEST_LISTENERS.name in {path.name for path in (ROOT / "infra").glob("*.tf")}
    text = region_test_source()
    assert listens_per_region_and_nothing_else(text)
    assert declared(text) == REGION_TEST_RESOURCES
    for kind in REGION_TEST_NAMES:
        assert written(resource(text, kind, "region_test"), "for_each") == ["local.gateway_groups"], kind
    assert key_material(text) == []
    # Nothing that keeps the written settings from being the applied ones: no
    # block comment, and no ignore of any change.
    assert "/*" not in text and "*/" not in text
    assert "ignore_changes" not in text and "lifecycle" not in text


def test_the_test_listeners_have_the_names_the_tooling_looks_up() -> None:
    # The gateway tooling in quill-cloud-proxy finds each region's listener
    # by these names in GCP. A rename makes it find nothing, and nothing in
    # this repository would fail.
    keys = group_keys(source())
    assert sorted(keys) == ["eu", "us", "useast4", "uswest1"]
    assert region_test_names(region_test_source(), keys) == REGION_TEST_NAMES


def test_each_test_backend_holds_its_own_region_alone() -> None:
    # One backend: the group of the backend service's own key, looked up as
    # the balancer looks it up, at full capacity. A second backend, or a
    # generated set, would make it a second balancer over several regions.
    backend = resource(region_test_source(), "google_compute_backend_service", "region_test")
    assert len(re.findall(r"^\s*backend \{$", backend, re.MULTILINE)) == 1
    assert "dynamic" not in backend
    assert written(backend, "group") == ["data.google_compute_region_instance_group.gateway[each.key].self_link"]
    assert written(backend, "capacity_scaler") == ["1"]
    # The proxy fronts its own region's test backend, the listener its own
    # region's address and proxy: no reference crosses regions or reaches the
    # balancer's own resources.
    text = region_test_source()
    proxy = resource(text, "google_compute_target_tcp_proxy", "region_test")
    assert written(proxy, "backend_service") == ["google_compute_backend_service.region_test[each.key].id"]
    listener = resource(text, "google_compute_global_forwarding_rule", "region_test")
    assert written(listener, "ip_address") == ["google_compute_global_address.region_test[each.key].id"]
    assert written(listener, "target") == ["google_compute_target_tcp_proxy.region_test[each.key].id"]
    assert not any(reference in text for reference in (*BALANCER_REFERENCES, "quill-enclave-mig"))


# What a test backend copies from the balancer's backend service, as written.
# The draining time matters beyond the copy: a group waits out the longest
# draining time of the backend services that name it before it deletes an
# instance, a rollout's included.
MIRRORED_BACKEND_SETTINGS = (
    "load_balancing_scheme",
    "protocol",
    "port_name",
    "health_checks",
    "timeout_sec",
    "connection_draining_timeout_sec",
    "balancing_mode",
    "max_utilization",
)
MIRRORED_LISTENER_SETTINGS = ("load_balancing_scheme", "ip_protocol", "port_range")


def mirrored(main: str, copy: str, settings: tuple[str, ...]) -> list[str]:
    """The settings the copy does not write exactly once and exactly as the balancer does."""
    return [
        key for key in settings if len(written(main, key)) != 1 or written(copy, key) != written(main, key)
    ]


def test_each_test_backend_copies_the_balancers_settings() -> None:
    main_text, test_text = source(), region_test_source()
    main = resource(main_text, "google_compute_backend_service", "gateway")
    copy = resource(test_text, "google_compute_backend_service", "region_test")
    assert mirrored(main, copy, MIRRORED_BACKEND_SETTINGS) == []
    main_listener = resource(main_text, "google_compute_global_forwarding_rule", "gateway_tls")
    copy_listener = resource(test_text, "google_compute_global_forwarding_rule", "region_test")
    assert mirrored(main_listener, copy_listener, MIRRORED_LISTENER_SETTINGS) == []
    # No connection log, as on the balancer: a line carries the caller's
    # address.
    assert connection_logging(test_text, "region_test") == connection_logging(main_text) == [["enable = false"]]
    # And not the marker: it tells the gateway tooling that Terraform leaves a
    # backend set to the rollout, which is not true here. Terraform owns
    # these backends, at full capacity.
    assert CAPACITY_OWNER_MARKER not in test_text


def test_each_test_proxy_writes_the_balancers_proxy_line() -> None:
    # A gateway that reads the PROXY line requires it from Google's proxies,
    # and the gateway deploy refuses to roll while any target TCP proxy with
    # backends does not write it. The test path must meet the gateway as the
    # balancer does, or a region could pass here and fail there.
    assert proxy_header(region_test_source(), "region_test") == proxy_header(source(), "gateway") == ["PROXY_V1"]


def test_no_dns_record_names_a_test_listener() -> None:
    # The test addresses carry no customer traffic: no DNS record in this
    # root names them, and no other file names a test listener at all (no
    # output, no lookup a record could be built from).
    files = {path.name: path.read_text(encoding="utf-8") for path in sorted((ROOT / "infra").glob("*.tf"))}
    assert REGION_TEST_LISTENERS.name in files
    assert any(DNS_RESOURCE.search(uncommented(text)) for text in files.values())
    assert dns_naming_a_test_address(files) == set()
    assert others_naming_the_test_listeners(files) == set()


def test_the_test_listener_checks_find_what_they_guard_against() -> None:
    raw = REGION_TEST_LISTENERS.read_text(encoding="utf-8")
    text = region_test_source()
    main = source()
    # Names: one renamed.
    renamed = text.replace('"tr-gateway-test-backend-${each.key}"', '"tr-gateway-test-be-${each.key}"')
    assert renamed != text
    assert region_test_names(renamed, group_keys(main)) != REGION_TEST_NAMES
    # The file: an output, a data source, a second backend service.
    for beside in (
        'output "test_addresses" {\n  value = google_compute_global_address.region_test\n}\n',
        'data "google_compute_global_address" "x" {\n  name = "tr-gateway-test-us"\n}\n',
        'resource "google_compute_backend_service" "second" {\n  for_each = local.gateway_groups\n}\n',
        'locals {\n  x = 1\n}\n',
    ):
        assert not listens_per_region_and_nothing_else(text + "\n" + beside)
        assert others_naming_the_groups({REGION_TEST_LISTENERS.name: raw + "\n" + beside}) == {
            REGION_TEST_LISTENERS.name
        }
    assert others_naming_the_groups({REGION_TEST_LISTENERS.name: raw}) == set()
    # The balancer's own resources, or a group by name, named from the file.
    for reference in (
        "google_compute_backend_service.gateway.id",
        '"projects/p/global/backendServices/tr-gateway-backend"',
        '"regions/us-west1/instanceGroups/quill-enclave-mig-uswest1"',
    ):
        crossed = raw.replace(
            "google_compute_backend_service.region_test[each.key].id", reference
        )
        assert crossed != raw
        assert others_naming_the_groups({REGION_TEST_LISTENERS.name: crossed}) == {REGION_TEST_LISTENERS.name}
    # One group per backend: a second backend, or a generated set.
    group = "    group           = data.google_compute_region_instance_group.gateway[each.key].self_link\n"
    assert text.count(group) == 1
    backend = resource(
        text.replace("  backend {\n" + group, "  backend {\n" + group + "  }\n\n  backend {\n" + group),
        "google_compute_backend_service",
        "region_test",
    )
    assert len(re.findall(r"^\s*backend \{$", backend, re.MULTILINE)) == 2
    # Settings: each copied one changed, and the PROXY line off.
    for before, after in (
        ("timeout_sec                     = 3600", "timeout_sec                     = 30"),
        ("connection_draining_timeout_sec = 0", "connection_draining_timeout_sec = 600"),
        ('balancing_mode  = "UTILIZATION"', 'balancing_mode  = "CONNECTION"'),
        ("max_utilization = 0.8", "max_utilization = 1.0"),
        ("health_checks         = [google_compute_health_check.gateway.id]", "health_checks         = []"),
    ):
        assert text.count(before) == 1, before
        changed = resource(text.replace(before, after), "google_compute_backend_service", "region_test")
        assert mirrored(resource(main, "google_compute_backend_service", "gateway"), changed, MIRRORED_BACKEND_SETTINGS) != []
    no_line = text.replace('proxy_header = "PROXY_V1"', 'proxy_header = "NONE"')
    assert no_line != text
    assert proxy_header(no_line, "region_test") != proxy_header(main, "gateway")
    logging_on = text.replace("    enable = false\n", "    enable = true\n")
    assert logging_on != text
    assert connection_logging(logging_on, "region_test") != [["enable = false"]]
    # DNS: a record built from a test address, by resource or by name, and
    # one that is not.
    record = 'resource "google_dns_record_set" "r" {\n  rrdatas = [%s]\n}\n'
    assert dns_naming_a_test_address(
        {
            "by_address.tf": record % 'google_compute_global_address.region_test["us"].address',
            "by_listener.tf": record % 'google_compute_global_forwarding_rule.region_test["eu"].ip_address',
            "by_name.tf": record % 'data.google_compute_global_address.x["tr-gateway-test-us"].address',
            "route53.tf": 'resource "aws_route53_record" "r" {\n  records = [google_compute_global_address.region_test["us"].address]\n}\n',
            "in_a_comment.tf": "# google_compute_global_address.region_test is never in DNS\n" + record % '"192.0.2.1"',
            "unrelated.tf": record % "google_compute_global_address.gateway.address",
        }
    ) == {
        "by_address.tf:google_dns_record_set.r",
        "by_listener.tf:google_dns_record_set.r",
        "by_name.tf:google_dns_record_set.r",
        "route53.tf:aws_route53_record.r",
    }
    assert others_naming_the_test_listeners(
        {
            REGION_TEST_LISTENERS.name: raw,
            "outputs.tf": 'output "x" {\n  value = google_compute_global_address.region_test["us"].address\n}\n',
            "lookup.tf": 'data "google_compute_global_address" "x" {\n  name = "tr-gateway-test-us"\n}\n',
            "in_a_comment.tf": "# tr-gateway-test-us is never in DNS\n",
        }
    ) == {"outputs.tf", "lookup.tf"}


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
            "by_test_backend.tf": '  filter = "resource.labels.backend_service_name=\\"tr-gateway-test-backend-us\\""\n',
            "in_a_comment.tf": "# tr-gateway-tls logs nothing\n",
            "unrelated.tf": '  filter = "resource.type=\\"http_load_balancer\\""\n',
            REGION_TEST_LISTENERS.name: REGION_TEST_LISTENERS.read_text(encoding="utf-8"),
        }
    ) == {"by_backend.tf", "by_rule.tf", "by_type.tf", "by_test_backend.tf"}
