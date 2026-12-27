"""Who can connect to the fast path nodes' internal port
(infra/fastpath_door_firewall.tf), and that the services that must can: each
one's deploy gives it the tag that the rule names."""

import re
from pathlib import Path

from tests.terraform_eval import Infra
from tests.test_fastpath_p1 import _active_terraform

ROOT = Path(__file__).resolve().parents[1]
TF = _active_terraform((ROOT / "infra" / "fastpath_door_firewall.tf").read_text(encoding="utf-8"))
PORT, TAG = "8080", "tr-fastpath-client"


def _rule(name: str) -> str:
    match = re.search(rf'^resource "google_compute_firewall" "{name}" \{{\n(.*?)^\}}', TF, re.M | re.S)
    assert match is not None, f"{name} is not declared"
    body = re.sub(r'^  description .*\n', "", match[1], flags=re.M)
    return re.sub(r"\s+", " ", body).strip()


def _opened(rule: str, verb: str) -> str:
    return (f'project = local.gcp_project_id name = "tr-fastpath-door-{rule}" network = "default" direction = "EGRESS" '
            + ("priority = 900 " if verb == "allow" else "priority = 1000 disabled = !local.fastpath_door_closed ")
            + verb + ' { protocol = "tcp" ports = [tostring(local.fastpath_door_port)] }'
            " destination_ranges = local.fastpath_door_ranges")


def test_the_callers_come_before_the_rule_that_refuses_everyone_else() -> None:
    assert _rule("fastpath_door_services") == (
        _opened("services", "allow") + " target_tags = [local.fastpath_door_client_tag]")
    assert _rule("fastpath_door_machines") == (
        _opened("machines", "allow") + " target_service_accounts = [ google_service_account.fastpath_node.email,"
        " google_service_account.fastpath_loadgen.email, ]")
    # No target: every machine and service on the network.
    assert _rule("fastpath_door_closed") == (
        _opened("closed", "deny") + " depends_on = [ google_compute_firewall.fastpath_door_services,"
        " google_compute_firewall.fastpath_door_machines, ]")
    assert TF.count('resource "') == 3


def test_the_rules_cover_every_node_before_it_starts() -> None:
    """The subnets and not the nodes' addresses, which are known once they run:
    us-central1's, and us-east4's before the second region's first node."""
    assert re.search(rf"^  fastpath_door_port +(= {PORT}) *$", TF, re.M)
    assert re.search(rf'^  fastpath_door_client_tag += "{TAG}" *$', TF, re.M)
    infra = Infra()
    assert infra.local("fastpath_door_ranges") == ["10.128.0.0/20", "10.150.0.0/20"]
    regions = {infra.local("fastpath_zones")[node.get("zone")]["region"]
               for node in infra.of("google_compute_instance.fastpath_node").values()}
    assert "us-central1" in regions
    assert {infra.local("flow_log_subnets")[region] for region in regions} <= set(infra.local("fastpath_door_ranges"))
    nodes = _active_terraform((ROOT / "infra" / "fastpath.tf").read_text(encoding="utf-8"))
    node = nodes[nodes.index('resource "google_compute_instance" "fastpath_node" {'):]
    assert re.search(r'^  network_interface \{\n    network    = "default"\n    subnetwork = "default"\n', node[:node.index("\n}\n")], re.M)
    script = (ROOT / "infra" / "fastpath_node_startup.sh.tftpl").read_text(encoding="utf-8")
    (address,) = re.findall(r'^address=.*$', script, re.M)
    assert address.endswith(f'/network-interfaces/0/ip\'):{PORT}"')


def test_the_port_is_closed_to_everyone_else() -> None:
    assert re.search(r"^  fastpath_door_closed += true *$", TF, re.M)


def test_only_the_services_that_call_a_node_are_deployed_with_the_tag() -> None:
    """That each one's deploy sends it is held where the scripts are run
    (test_deploy_script_execution.py, test_settle_drain_deploy.py)."""
    having = {path.name for path in (ROOT / "scripts" / "deploy").rglob("*") if path.is_file()
              and TAG in path.read_text(encoding="utf-8", errors="ignore")}
    assert having == {"rollout.sh", "settle_drain_worker.sh", "internal_surface.sh"}
