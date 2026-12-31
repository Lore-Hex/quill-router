"""What a fast path node of each region is given (infra/fastpath.tf, infra/fastpath_second_region.tf),
and what its startup script makes of it. The configuration's own expressions are
worked out (tests/terraform_eval.py) for a made-up fleet with nodes of both
regions, and the script runs with what comes of them."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tests.gcp_network import given, is_the_network, subnet, subnet_of
from tests.terraform_eval import Infra, Resource
from tests.test_fastpath_lists import env_vars_of
from tests.test_fastpath_p1 import _command_flags, _flag_takes_a_word, _source_at
from trusted_router.config import Settings

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = (ROOT / "infra" / "fastpath_node_startup.sh.tftpl").read_text(encoding="utf-8")
NODE = "google_compute_instance.fastpath_node"
COMMAND = "fastpath/cmd/fastpath/main.go"
# A fleet of this file's own, so that a hand-over of the real one changes nothing here.
FLEET = {
    "one": {"zone": "us-central1-a", "machine_type": "e2-standard-4", "cache_wait": "100ms"},
    "two": {"zone": "us-central1-c", "machine_type": "e2-standard-8", "cache_wait": "100ms"},
    "leaving": {"zone": "us-central1-b", "machine_type": "e2-standard-4", "cache_wait": ""},
    "east": {"zone": "us-east4-b", "machine_type": "e2-standard-4", "cache_wait": "100ms"},
    "east-plain": {"zone": "us-east4-c", "machine_type": "e2-standard-4", "cache_wait": ""},
}
ADDRESS = {"one": "10.128.0.27", "two": "10.128.15.254", "leaving": "10.128.7.1", "east": "10.150.0.2", "east-plain": "10.150.15.254"}
UC, UK = "https://trusted-router-vsjf6qu4la-uc.a.run.app", "https://trusted-router-vsjf6qu4la-uk.a.run.app"

# The pinned-source check may fetch into the same shallow checkout.
pytestmark = pytest.mark.xdist_group("fastpath-pinned-source")


def _fleet(first_region_range: bool = True, *, waits: bool = True, edge: dict[str, str] | None = None, **local: Any) -> Infra:
    """With the settings that an operator may change as they are here, whatever
    they are now, among them a key that begins as a flag does. `edge` has other
    values for the edge's, and without `waits` no node has one of its own."""
    fleet = FLEET if waits else {name: {**node, "cache_wait": ""} for name, node in FLEET.items()}
    return Infra(each={NODE: fleet}, local={
        "fastpath_first_region_range": first_region_range, "fastpath_fleet_audit": True, "fastpath_edge_decide_cache_wait": "",
        "fastpath_edge_snapshot": {
            **Infra().local("fastpath_edge_snapshot"),
            "fastpath-edge-shadow": "true", "fastpath-edge-decide-shadow": "true", "fastpath-edge-decide": "true",
            "fastpath-edge-snapshot-public-key": "-" + "k" * 42, **(edge or {})},
        **local})


def _differ(one: dict[str, str], other: dict[str, str]) -> dict[str, tuple[str | None, str | None]]:
    return {name: (one.get(name), other.get(name)) for name in one.keys() | other.keys() if one.get(name) != other.get(name)}


def _run(script: str, given: dict[str, str], address: str, at: Path) -> subprocess.CompletedProcess[str]:
    """The script from where it has the node's address to where it installs, and
    then the unit that it writes, with what the machine is given in files."""
    at.mkdir()
    for name, value in given.items():
        (at / name).write_text(value, encoding="utf-8")
    flags = script[script.index('edge_upstream="$(attribute '):script.index("\ninstall -d /opt/fastpath\n") + 1]
    unit = script[script.index("cat > /etc/systemd/system/fastpath.service <<UNIT\n"):]
    unit = unit[:unit.index("\nUNIT\n") + len("\nUNIT\n")].replace(" > /etc/systemd/system/fastpath.service", "", 1)
    machine = (
        'attribute() { if [ -e "$NODE/$1" ]; then cat "$NODE/$1"; fi; }\n'
        "systemd-cat() { cat >&2; }\n"
        f'address="{address}:8080"\nrelease="$(attribute fastpath-release)"\n'
    )
    bash = shutil.which("bash")
    assert bash and script.index("set -euo pipefail\n") < script.index("attribute() {\n")
    return subprocess.run(  # noqa: S603 - bash on the repository's own script
        [bash, "-c", "set -euo pipefail\n" + machine + flags + unit],
        capture_output=True, text=True, check=False, env={"PATH": "/usr/bin:/bin", "NODE": str(at)})


def _flags_of(unit: str) -> tuple[dict[str, str], str]:
    """The command's flags with their values, read as Go reads them, and the unit
    without its command. A switch has its value behind "=" or none."""
    (command,) = re.findall(r"^ExecStart=/opt/fastpath/fastpath (.+)$", unit, re.M)
    takes_a_word = _flag_takes_a_word((ROOT / COMMAND).read_text(encoding="utf-8"))
    flags: dict[str, str] = {}
    words = iter(command.split())
    for word in words:
        name, given, value = re.sub(r"^--?", "", word).partition("=")
        assert word.startswith("-") and name in takes_a_word and name not in flags, word
        flags[name] = next(words) if takes_a_word[name] and not given else value
    return flags, unit.replace(command, "")


def _node(infra: Infra, name: str, tmp_path: Path) -> tuple[dict[str, str], dict[str, str], str, str]:
    """What a node is given, the flags that its command starts with, the rest of
    its unit, and its script."""
    node = infra.of(NODE)[name]
    given, script = node.get("metadata"), node.get("metadata_startup_script")
    ran = _run(script, given, ADDRESS[name], tmp_path / name)
    assert (ran.returncode, ran.stderr) == (0, ""), ran.stderr
    return given, *_flags_of(ran.stdout), script


@pytest.mark.parametrize(("first", "second"), [("one", "east"), ("leaving", "east-plain")])
@pytest.mark.parametrize(("switch", "off"), [
    (False, ()), (True, ()), (True, ("edge-shadow",)), (True, ("edge-decide-shadow",)), (True, ("edge-shadow", "edge-decide-shadow"))])
def test_what_the_two_regions_nodes_run_differs_in_the_regions_facts_alone(
    tmp_path: Path, switch: bool, off: tuple[str, ...], first: str, second: str,
) -> None:
    """Both finish the packs of each other's leases, so a setting that one alone
    had would decide on the other's money. And what the fleet has turned off is
    off in both."""
    infra = _fleet(switch, edge={f"fastpath-{name}": "false" for name in off})
    given, flags, unit, script = _node(infra, first, tmp_path)
    of_second, second_flags, second_unit, second_script = _node(infra, second, tmp_path)
    range_of_first = "10.128.0.0/20" if switch else None
    assert _differ(given, of_second) == {
        "fastpath-region-range": (range_of_first, "10.150.0.0/20"),
        "fastpath-edge-upstream": (UC, UK),
        "fastpath-edge-snapshot-url": (f"{UC}/internal/fastpath/routing-snapshot", f"{UK}/internal/fastpath/routing-snapshot"),
        "fastpath-edge-snapshot-plane": ("gcp/us-central1", "gcp/us-east4"),
        "fastpath-edge-policy-url": (f"{UC}/internal/fastpath/edge-policy", f"{UK}/internal/fastpath/edge-policy"),
        # The two audits of the whole database, which one region runs.
        "fastpath-fleet-audit": ("true", "false"),
        "fastpath-compare-records": (None, "false"),
        # The second region's minute cell check (docs/design/fast-admission-regions.md section 6).
        "fastpath-cell-check": (None, "8b682b96-d8ef-4631-b0ee-bbf41816f1f8"),
    }
    assert _differ(flags, second_flags) == {
        "region": ("us-central1", "us-east4"),
        "address": (f"{ADDRESS[first]}:8080", f"{ADDRESS[second]}:8080"),
        "edge-address": (f"{ADDRESS[first]}:8081", f"{ADDRESS[second]}:8081"),
        "topics": ("settle-log,records", "settle-log-us-east4,records-us-east4"),
        "subscriptions": ("auditor,stager", "auditor-us-east4,stager-us-east4"),
        "region-range": (range_of_first, "10.150.0.0/20"),
        "edge-upstream": (UC, UK),
        "edge-snapshot-url": (f"{UC}/internal/fastpath/routing-snapshot", f"{UK}/internal/fastpath/routing-snapshot"),
        "edge-snapshot-plane": ("gcp/us-central1", "gcp/us-east4"),
        "edge-policy-url": (f"{UC}/internal/fastpath/edge-policy", f"{UK}/internal/fastpath/edge-policy"),
        "fleet-audit": ("", None),
        "compare-records": (None, "false"),
    }
    assert unit == second_unit
    assert [name for name in ("edge-shadow", "edge-decide-shadow") if name not in flags] == list(off)
    # The money's own settings are there to be compared, and a node's own wait is passed beside its range.
    assert {"required-tier", "allowance", "floor", "allowance-tier2", "allowance-tier1", "write-settles", "edge-decide"} <= set(second_flags)
    assert second_flags.get("edge-decide-cache-wait") == (FLEET[second]["cache_wait"] or None)
    assert set(flags) | set(second_flags) <= _command_flags((ROOT / COMMAND).read_text(encoding="utf-8"))
    # The rest of the script: where the release comes from, and nothing else.
    lines = [(one, other) for one, other in zip(script.splitlines(), second_script.splitlines(), strict=True) if one != other]
    fetched = [(one, other) for one, other in lines if "gs://" in one]
    assert len(fetched) == 2 and all(
        one.replace("gs://tr-fastpath-releases-quill-cloud-proxy/", "gs://tr-fp-releases-us-east4-quill-cloud-proxy/") == other
        for one, other in fetched)
    assert [one.split()[0] for one, other in lines if (one, other) not in fetched] == ["-region", "-topics", "-subscriptions"]


@pytest.mark.parametrize("name", ["one", "leaving", "east", "east-plain"])
@pytest.mark.parametrize(("audit", "wait"), [(True, ""), (False, "0"), (True, "100ms"), (False, "250ms")])
def test_a_node_takes_the_fleets_settings_where_it_has_none_of_its_own(tmp_path: Path, name: str, audit: bool, wait: str) -> None:
    """The audit is on or off in the first region, and in the second it is off
    whatever the first's is; the wait is the node's own, or else the fleet's."""
    _, flags, _, _ = _node(_fleet(fastpath_fleet_audit=audit, fastpath_edge_decide_cache_wait=wait), name, tmp_path)
    assert flags.get("edge-decide-cache-wait") == (FLEET[name]["cache_wait"] or wait or None)
    assert ("fleet-audit" in flags) is (audit and FLEET[name]["zone"].startswith("us-central1-"))


@pytest.mark.parametrize("name", ["one", "leaving", "east", "east-plain"])
def test_the_decide_path_is_off_in_both_regions_once_the_fleet_has_it_off(tmp_path: Path, name: str) -> None:
    """With no node's own wait, which needs it (docs/runbooks/fastpath-edge-decide.md, "The node attribute")."""
    off = {"fastpath-edge-decide": "false"}
    _, on, unit, _ = _node(_fleet(waits=False), name, tmp_path)
    (tmp_path / "off").mkdir()
    _, flags, unit_off, _ = _node(_fleet(waits=False, edge=off), name, tmp_path / "off")
    assert on.pop("edge-decide") == "" and flags == on and unit_off == unit and "edge-decide-cache-wait" not in flags
    node = _fleet(edge=off).of(NODE)[name]
    ran = _run(node.get("metadata_startup_script"), node.get("metadata"), ADDRESS[name], tmp_path / "with a wait")
    assert (ran.returncode == 0) is not bool(FLEET[name]["cache_wait"])


@pytest.mark.parametrize(("zone", "bucket"), [
    *((f"us-central1-{letter}", "tr-fastpath-releases-quill-cloud-proxy") for letter in "abcf"),
    *((f"us-east4-{letter}", "tr-fp-releases-us-east4-quill-cloud-proxy") for letter in "abc"),
])
def test_a_node_may_stand_in_any_zone_of_its_region(zone: str, bucket: str) -> None:
    infra = Infra(each={NODE: {"of-this-test": {"zone": zone, "machine_type": "e2-standard-4", "cache_wait": ""}}})
    node = infra.of(NODE)["of-this-test"]
    script = node.get("metadata_startup_script")
    assert node.get("zone") == zone and set(re.findall(r"gs://([a-z0-9-]+)/", script)) == {bucket}
    assert re.findall(r"^\s*-region (\S+)", script, re.M) == [zone.rsplit("-", 1)[0]]


def _says(block: Resource) -> dict[str, Any]:
    """All that a block says, what is in it as well, but for what a plan does with it."""
    inner = [(names, Resource("", body, block.scope)) for names, body in block.body.blocks if names != ("lifecycle",)]
    # Which subnet it is in may be said in several ways: subnet_of() reads them.
    apart = {"depends_on", "network", "subnetwork", "subnetwork_project"}
    return {**{name: block.get(name) for name in block.body.given if name not in apart},
            **{f"{' '.join(names)} {at}": _says(of) for at, (names, of) in enumerate(inner)}}


def test_a_second_regions_node_is_made_as_one_of_the_firsts_is() -> None:
    infra = _fleet()
    first, second = (_says(infra.of(NODE)[name]) for name in ("one", "east"))
    assert {name for name in first.keys() | second.keys() if first.get(name) != second.get(name)} == {
        "name", "zone", "metadata", "metadata_startup_script"}
    assert [subnet_of(infra, infra.of(NODE)[name]) for name in ("one", "east")] == [
        (infra.local("gcp_project_id"), region, "default") for region in ("us-central1", "us-east4")]
    # What a node has of its own is had alike in both regions, its own wait or the fleet's.
    entries = [(node.get("zone").rsplit("-", 1)[0], (node.get("machine_type"), node.get("metadata").get("fastpath-edge-decide-cache-wait")))
               for node in Infra().of(NODE).values()]
    of_first = [said for region, said in entries if region == "us-central1"]
    assert of_first and all(said in of_first for region, said in entries if region == "us-east4")
    assert {region for region, _ in entries} <= {"us-central1", "us-east4"}


def test_a_node_is_made_only_once_its_account_may_read_what_it_reads() -> None:
    needs = _fleet().of(NODE)["east"].get("depends_on")
    names = {(one if isinstance(one, Resource) else next(iter(one.values()))).name.split("[")[0] for one in needs}
    assert {f"google_{kind}_iam_member.fastpath_{name}" for kind, name in (
        ("spanner_database", "node_data"),
        ("pubsub_subscription", "node_subscriber"), ("pubsub_subscription", "node_subscription_viewer"),
        ("storage_bucket", "releases_reader"),
        ("pubsub_subscription", "second_subscriber"), ("pubsub_subscription", "second_subscription_viewer"),
        ("storage_bucket", "second_releases_reader"),
    )} <= names


def test_the_second_regions_nodes_have_a_way_out_and_none_in() -> None:
    """No node has an address outside the network, and what one installs and calls is
    outside it. The first region's gateway is older than the configuration."""
    infra = Infra()
    project = infra.local("gcp_project_id")
    # The nodes there are, and one of each kind.
    for fleet in (infra, _fleet()):
        for name, node in fleet.of(NODE).items():
            (nic,) = node.blocks("network_interface")
            assert not nic.blocks("access_config") and not nic.blocks("ipv6_access_config"), name
            assert given(node, "project", project) == project, name
            assert subnet_of(fleet, node) == (project, node.get("zone").rsplit("-", 1)[0], "default"), name
    router, gateway = (infra.of(f"google_compute_{kind}.fastpath_second") for kind in ("router", "router_nat"))
    assert router.get("region") == "us-east4" and is_the_network(infra, router.get("network"))
    assert [gateway.get(key) for key in ("region", "router")] == [router.get(key) for key in ("region", "name")]

    assert {given(thing, "project", project) for thing in (router, gateway)} == {project}
    # Google finds its own addresses, and gives them to this subnet alone.
    assert gateway.get("nat_ip_allocate_option") == "AUTO_ONLY"
    assert gateway.get("source_subnetwork_ip_ranges_to_nat") == "LIST_OF_SUBNETWORKS"
    (served,) = gateway.blocks("subnetwork")
    # A node has its subnet's own addresses, and none of a range beside them.
    assert set(served.get("source_ip_ranges_to_nat")) in ({"ALL_IP_RANGES"}, {"PRIMARY_IP_RANGE"})
    assert not given(served, "secondary_ip_range_names", [])
    # It serves machines, on the way to the outside.
    assert "ENDPOINT_TYPE_VM" in given(gateway, "endpoint_types", ["ENDPOINT_TYPE_VM"])
    assert given(gateway, "type", "PUBLIC") == "PUBLIC"
    assert not any(given(gateway, name, []) for name in ("nat_ips", "initial_nat_ips", "drain_nat_ips"))
    assert subnet(infra, served.get("name"), project, "us-east4") == (project, "us-east4", "default")


def test_the_routers_ask_the_nodes_of_every_region_that_the_balancer_sends_to() -> None:
    """Each by the addresses that its nodes have. Without a list a cell on trial would
    be asked too, for it serves. A region that joins may be in the list first."""
    [cells] = [value for name, value in env_vars_of((ROOT / "scripts/deploy/rollout.sh").read_text(encoding="utf-8"))
               if name == "TR_FASTPATH_CELLS"]
    # A router starts with it, and reads as many.
    settings = Settings(_env_file=None, environment="test", service_surface="internal", fastpath_cells=cells)
    asked = dict(part.strip().split("=") for part in cells.split(",") if part.strip())
    assert sorted(map(str, settings.fastpath_cells_to_ask)) == sorted(asked.values())
    infra = Infra()
    subnets, sent_to = infra.local("flow_log_subnets"), set(infra.local("fastpath_edge_regions"))
    assert sent_to and sent_to <= asked.keys()
    assert asked == {region: subnets[region] for region in asked}


def test_no_customers_request_reaches_the_region_on_trial() -> None:
    """Step 8 of docs/design/fast-admission-regions.md: us-east4 may have nodes, and they
    are in no router's list and behind no balancer. Step 10 changes both, and this."""
    [cells] = [value for name, value in env_vars_of((ROOT / "scripts/deploy/rollout.sh").read_text(encoding="utf-8"))
               if name == "TR_FASTPATH_CELLS"]
    assert [part.strip().split("=")[0] for part in cells.split(",") if part.strip()] == ["us-central1"]
    assert Infra().local("fastpath_edge_regions") == ["us-central1"]


def test_the_policy_lets_the_edge_of_every_region_that_can_have_nodes_admit() -> None:
    """Before it has one, and before the balancer sends to it. A router still admits
    only where the list of cells says so too, whichever region it serves."""
    said = env_vars_of((ROOT / "scripts/deploy/rollout.sh").read_text(encoding="utf-8"))
    [regions], [cells] = ([value for name, value in said if name == f"TR_FASTPATH_{one}"] for one in ("PILOT_REGIONS", "CELLS"))
    infra = Infra()
    can_have_nodes = set(infra.local("fastpath_cells"))
    assert {"us-central1", "us-east4"} <= can_have_nodes and set(infra.local("fastpath_edge_regions")) <= can_have_nodes
    for serving in ("us-central1", "us-east4", "europe-west4", "southamerica-east1"):
        # As a router starts with the two, the pilot on.
        settings = Settings(_env_file=None, environment="test", service_surface="internal", serving_region=serving,
                            fastpath_pilot_enabled=True, fastpath_pilot_workspaces="ws-1",
                            fastpath_pilot_regions=regions, fastpath_cells=cells)
        assert settings.fastpath_pilot_region_ids == can_have_nodes
        assert settings.fastpath_admission_region_ids == {part.strip().split("=")[0] for part in cells.split(",") if part.strip()}


def test_the_first_regions_nodes_have_their_range_before_the_second_has_a_node() -> None:
    """Without it they would count the second's among their own, and publish for
    leases that another log has. A release from before the flag refuses it, and
    one from before the marked message cannot read what a node with it publishes."""
    infra = Infra()
    switch, zones = infra.local("fastpath_first_region_range"), {name: node.get("zone") for name, node in infra.of(NODE).items()}
    if any(zone.startswith("us-east4-") for zone in zones.values()):
        assert switch is True
        # A node keeps the script that it was made with, and these are from
        # before the one that reads the range (docs/runbooks/fastpath-deploy.md,
        # "The range of a region's nodes", step 3).
        assert not {"tr-fastpath-21", "tr-fastpath-22"} & set(zones)
    if switch:
        pinned = infra.local("fastpath_release")
        assert "region-range" in _command_flags(_source_at(pinned, COMMAND))
        assert re.search(r"^const ProbeAttr\b", _source_at(pinned, "fastpath/internal/settlelog/reach.go"), re.M)
    # The two flags that turn the second region's audits off are in the release that is pinned.
    assert {"fleet-audit", "compare-records"} <= _command_flags(_source_at(infra.local("fastpath_release"), COMMAND))


def test_the_nodes_that_run_are_told_of_no_range_until_the_switch_says_so() -> None:
    for name, node in Infra(local={"fastpath_first_region_range": False}).of(NODE).items():
        if node.get("zone").startswith("us-central1-"):
            assert not {"fastpath-region-range", "fastpath-compare-records"} & set(node.get("metadata")), name


def _backends(infra: Infra) -> list[str]:
    (group,) = {names for names, _ in infra.of("google_compute_backend_service.fastpath_edge").body.blocks if names[-1] == "backend"}
    assert group == ("dynamic", "backend")
    return [backend.get("group") for backend in infra.of("google_compute_backend_service.fastpath_edge").blocks("backend")]


@pytest.mark.parametrize(("regions", "retiring", "serving"), [
    (None, ["leaving"], ["one", "two"]),
    (None, [], ["leaving", "one", "two"]),
    (None, ["leaving", "east"], ["one", "two"]),
    (["us-central1", "us-east4"], ["leaving"], ["east", "east-plain", "one", "two"]),
    (["us-east4"], ["leaving", "east-plain"], ["east"]),
])
def test_only_the_named_regions_nodes_that_stay_are_backends(
    regions: list[str] | None, retiring: list[str], serving: list[str],
) -> None:
    infra = _fleet(fastpath_edge_retiring=retiring, **({} if regions is None else {"fastpath_edge_regions": regions}))
    group = "google_compute_instance_group.fastpath_edge"
    assert _backends(infra) == [f'{group}["{name}"].self_link' for name in serving]
    # Each node is as its entry has it, and has its group all the same, in its own zone.
    assert {name: {"zone": node.get("zone"), "machine_type": node.get("machine_type")} for name, node in infra.of(NODE).items()} == {
        name: {"zone": node["zone"], "machine_type": node["machine_type"]} for name, node in FLEET.items()}
    assert {name: (one.get("zone"), one.get("instances")) for name, one in infra.of(group).items()} == {
        name: (node["zone"], [f'{NODE}["{name}"].self_link']) for name, node in FLEET.items()}


def test_the_balancer_sends_to_the_pair_that_serves() -> None:
    """The configuration as it is: a hand-over that names the wrong node as leaving would
    take one that serves out, and leave one that is off in its place."""
    assert _backends(Infra()) == [
        f'google_compute_instance_group.fastpath_edge["{name}"].self_link' for name in ("tr-fastpath-23", "tr-fastpath-24")]


def test_nothing_compared_is_said_of_the_nodes_that_the_balancer_sends_to() -> None:
    single = Infra().of("google_monitoring_alert_policy.fastpath_compared_absent")
    both = Infra(local={"fastpath_edge_regions": ["us-central1", "us-east4"]}).of(
        "google_monitoring_alert_policy.fastpath_compared_absent"
    )
    cases = [
        (
            single,
            "(us-central1)-[a-z]",
            {
                "us-central1-a": True,
                "us-central1-f": True,
                "us-east4-b": False,
                "europe-west4-a": False,
                "us-central10-a": False,
                "us-central1-ab": False,
                "xus-central1-a": False,
            },
        ),
        (
            both,
            "(us-central1|us-east4)-[a-z]",
            {
                "us-central1-a": True,
                "us-central1-f": True,
                "us-east4-b": True,
                "us-east4-c": True,
                "europe-west4-a": False,
                "us-central10-a": False,
                "us-east40-b": False,
                "us-east4-ab": False,
            },
        ),
    ]
    for policies, expected_pattern, zones in cases:
        assert set(policies) == {"heartbeat", "settle"}
        for policy in policies.values():
            (condition,) = policy.blocks("conditions")
            (absent,) = condition.blocks("condition_absent")
            zone_clauses = absent.get("filter").split(" AND ")[2:]
            assert zone_clauses == [f'resource.labels.zone = monitoring.regex.full_match("{expected_pattern}")']
            match = re.fullmatch(
                r'resource\.labels\.zone = monitoring\.regex\.full_match\("([^"]+)"\)',
                zone_clauses[0],
            )
            assert match
            pattern = match.group(1)
            for zone, taken in zones.items():
                assert bool(re.fullmatch(pattern, zone)) is taken, (pattern, zone)


def _cell(tmp_path: Path, address: str = "10.150.0.7", **given: str) -> subprocess.CompletedProcess[str]:
    script = _fleet().of(NODE)["east-plain"].get("metadata_startup_script")
    return _run(script, {f"fastpath-{name.replace('_', '-')}": value for name, value in given.items()}, address, tmp_path / "node")


@pytest.mark.parametrize(("address", "given", "flags"), [
    ("10.150.0.7", {}, {}),
    ("10.150.0.7", {"region_range": "", "compare_records": ""}, {}),
    ("10.128.0.27", {"region_range": "10.128.0.0/20"}, {"region-range": "10.128.0.0/20"}),
    # The first and the last address of a subnet, and one whose range is written from within it.
    ("10.150.0.0", {"region_range": "10.150.0.0/20"}, {"region-range": "10.150.0.0/20"}),
    ("10.150.15.255", {"region_range": "10.150.0.0/20"}, {"region-range": "10.150.0.0/20"}),
    ("10.255.240.1", {"region_range": "10.255.240.0/20"}, {"region-range": "10.255.240.0/20"}),
    ("10.199.240.9", {"region_range": "10.199.249.100/20"}, {"region-range": "10.199.249.100/20"}),
    ("10.150.0.7", {"compare_records": "false"}, {"compare-records": "false"}),
    ("10.150.0.7", {"region_range": "10.150.0.0/20", "compare_records": "false"},
     {"region-range": "10.150.0.0/20", "compare-records": "false"}),
])
def test_the_unit_passes_the_range_that_the_node_is_given(
    tmp_path: Path, address: str, given: dict[str, str], flags: dict[str, str],
) -> None:
    ran = _cell(tmp_path, address, **given)
    assert (ran.returncode, ran.stderr) == (0, "")
    found, _ = _flags_of(ran.stdout)
    assert {name: found[name] for name in ("region-range", "compare-records") if name in found} == flags


@pytest.mark.parametrize("value", [
    "us-east4", "10.150.0.0", "0.0.0.0/0", " 10.150.0.0/20", "10.150.0.0/20 -roles x", "10.150.0.0/20\n-roles x", "x\n10.150.0.0/20", "fd00::/64",
    # Wide enough for two regions' nodes, or for every address.
    "10.150.0.0/0", "10.150.0.0/2", "10.150.0.0/8", "10.150.0.0/19", "10.150.0.0/21",
    # What the release would not read.
    "10.256.0.0/20", "10.150.300.0/20", "10.01.0.0/20", "10.150.0.0/020", "10.150.0.0/200", "10.150.0/20",
])
def test_a_range_that_is_no_regions_stops_the_script(tmp_path: Path, value: str) -> None:
    ran = _cell(tmp_path, region_range=value)
    assert (ran.returncode, ran.stdout) == (1, "") and "fastpath-region-range is a subnet's range" in ran.stderr


@pytest.mark.parametrize("address", ["10.128.0.27", "10.149.255.255", "10.150.16.0", "11.150.0.7", "10.151.0.7", "10.150.128.7"])
def test_a_range_that_the_node_is_not_in_stops_the_script_before_it_installs(tmp_path: Path, address: str) -> None:
    """The release refuses it at every start (service.CheckRange)."""
    ran = _cell(tmp_path, address, region_range="10.150.0.0/20")
    assert (ran.returncode, ran.stdout) == (1, "") and f"{address}:8080 is not in fastpath-region-range 10.150.0.0/20" in ran.stderr


@pytest.mark.parametrize("value", ["true", "no", "false -roles x"])
def test_the_record_comparison_is_turned_off_or_left_alone(tmp_path: Path, value: str) -> None:
    ran = _cell(tmp_path, compare_records=value)
    assert (ran.returncode, ran.stdout) == (1, "") and "fastpath-compare-records is false" in ran.stderr


@pytest.mark.parametrize("unread", [
    '"a%{if length(local.known) > 1}, more {\\"%{endif}"',
    '"${join(",", [for one in ["}"] : "${one}%{if one != "}"}!%{endif}"])}"',
    '{ for name in ["}"] : name => name... if name != "}" } # } "',
    "<<-EOT\n    %{ for one in [\"a\"] ~}\n    }\n    ${one}\n    %{ endfor ~}\n  EOT",
    "[\n    1e5, // ]\n    2, /* ]\n    } */\n  ]",
])
def test_an_expression_that_is_not_read_stops_only_who_asks_for_it(tmp_path: Path, unread: str) -> None:
    """Another part of infra/ may use more of the language than these tests read."""
    (tmp_path / "of_this_test.tf").write_text(
        f"locals {{\n  before = 1\n  unread = {unread}\n  known = \"k\"\n  uses = local.unread\n}}\n"
        f"resource \"of\" \"this_test\" {{\n  name = local.known\n  other = {unread}\n}}\n", encoding="utf-8")
    infra = Infra(folder=tmp_path)
    assert (infra.local("before"), infra.local("known"), infra.of("of.this_test").get("name")) == (1, "k", "k")
    for ask in (lambda: infra.local("unread"), lambda: infra.local("uses"), lambda: infra.of("of.this_test").get("other")):
        with pytest.raises(AssertionError, match="is not read here"):
            ask()
