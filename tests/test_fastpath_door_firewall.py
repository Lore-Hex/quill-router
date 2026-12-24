"""Who can connect to the fast path nodes' internal port
(infra/fastpath_door_firewall.tf), and that the services that must can: each
one's deploy gives it the tag that the rule names."""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TF = re.sub(r"^\s*#.*\n", "", (ROOT / "infra" / "fastpath_door_firewall.tf").read_text(encoding="utf-8"), flags=re.M)
RUNBOOK = (ROOT / "docs" / "runbooks" / "fastpath-deploy.md").read_text(encoding="utf-8")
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
            " destination_ranges = local.fastpath_door_addresses")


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


def test_the_rules_are_of_each_node_and_its_internal_port() -> None:
    assert re.search(rf"^  fastpath_door_port +(= {PORT})$", TF, re.M)
    assert re.search(rf'^  fastpath_door_client_tag += "{TAG}"$', TF, re.M)
    assert re.search(r'^  fastpath_door_addresses = sort\(\[\n    for node in google_compute_instance\.fastpath_node :'
                     r' "\$\{node\.network_interface\[0\]\.network_ip\}/32"\n  \]\)$', TF, re.M)
    script = (ROOT / "infra" / "fastpath_node_startup.sh.tftpl").read_text(encoding="utf-8")
    (address,) = re.findall(r'^address=.*$', script, re.M)
    assert address.endswith(f'/network-interfaces/0/ip\'):{PORT}"')


def test_the_port_is_open_until_the_routers_have_the_tag() -> None:
    assert re.search(r"^  fastpath_door_closed += false$", TF, re.M)


@pytest.mark.parametrize("script", ["rollout.sh", "settle_drain_worker.sh", "internal_surface.sh"])
def test_each_service_that_calls_a_node_is_deployed_with_the_tag(script: str) -> None:
    code = re.sub(r"^\s*#.*\n", "", (ROOT / "scripts" / "deploy" / script).read_text(encoding="utf-8"), flags=re.M)
    networks = re.findall(r"--network \S+(?: \\)?\n\s*--subnet \S+(?: \\)?\n\s*(\S+ ?\S*)", code)
    assert networks == [f"--network-tags {TAG}"]


def test_no_other_deploy_has_the_tag() -> None:
    having = {path.name for path in (ROOT / "scripts" / "deploy").rglob("*") if path.is_file()
              and TAG in path.read_text(encoding="utf-8", errors="ignore")}
    assert having == {"rollout.sh", "settle_drain_worker.sh", "internal_surface.sh"}


def test_the_runbook_closes_the_port_in_order_and_has_the_way_back() -> None:
    section = RUNBOOK.split("\n## Closing the internal port to everyone else\n")[1].split("\n## ")[0]
    revisions, flows, closing, job, back = (section.index(words) for words in (
        "gcloud run revisions list", "vpc_flows", "`local.fastpath_door_closed = true`", "gcloud run jobs execute",
        "gcloud compute firewall-rules update tr-fastpath-door-closed --project=quill-cloud-proxy --disabled"))
    assert revisions < flows < closing < job < back
    assert f"--clear-network-tags --network-tags={TAG}; do" in section
    assert f'"http://$NODE:{PORT}/owner/ping"' in section and f"jsonPayload.connection.dest_port={PORT} " in section
