"""Independent membership and saved-plan checks for the proposed dark listener."""
import copy
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1] / "infra" / "gateway-probe"
spec = importlib.util.spec_from_file_location("gateway_probe_membership", ROOT / "membership.py")
assert spec and spec.loader
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)
ZONE = "us-central1-a"
NAME = "tr-gateway-probe-us"
MIG = "quill-enclave-mig-us"
URL = f"{probe.ROOT}/zones/{ZONE}"
GROUP = f"{URL}/networkEndpointGroups/{NAME}"


class Inventory:
    def __init__(self):
        self.g = {"status": {"isStable": True, "versionTarget": {"isReached": True}}, "currentActions": {"none": 2},
                  "targetSize": 2, "instanceTemplate": "template", "distributionPolicy": {"zones": [{"zone": ZONE}]}}
        self.vms = {f"{MIG}-{i}": {"id": str(i), "selfLink": f"{URL}/instances/{MIG}-{i}", "status": "RUNNING",
                    "networkInterfaces": [{"name": "nic0", "networkIP": f"10.1.2.{i}", "network": probe.ROOT+"/global/networks/n",
                                           "subnetwork": probe.ROOT+"/regions/us-central1/subnetworks/s"}]} for i in (1, 2)}
        self.rows = [{"instance": vm["selfLink"], "id": vm["id"], "currentAction": "NONE", "instanceStatus": "RUNNING",
                      "version": {"instanceTemplate": "template"}} for vm in self.vms.values()]
        self.backend = {"backends": [{"group": GROUP, "balancingMode": "CONNECTION", "capacityScaler": 1}],
                        "healthChecks": [probe.ROOT+"/global/healthChecks/tr-gateway-liveness"],
                        "protocol": "TCP", "loadBalancingScheme": "EXTERNAL_MANAGED"}
        self.proxy = {"service": probe.ROOT+"/global/backendServices/"+NAME, "proxyHeader": "PROXY_V1"}
        self.rule = {"target": probe.ROOT+"/global/targetTcpProxies/"+NAME, "portRange": "443-443", "IPAddress": "8.8.8.8",
                     "IPProtocol": "TCP", "loadBalancingScheme": "EXTERNAL_MANAGED"}
        self.endpoints = [{"networkEndpoint": {"instance": v["selfLink"], "ipAddress": v["networkInterfaces"][0]["networkIP"],
                                               "port": 443}} for v in self.vms.values()]
        self.health = [{"backend": GROUP, "status": {"healthStatus": [{"ipAddress": f"10.1.2.{i}", "healthState": "HEALTHY",
                                                                        "port": 443} for i in (1, 2)]}}]

    def read(self, *a, fmt):
        if a[:2] == ("instance-groups", "managed"):
            return copy.deepcopy(self.g if a[2] == "describe" else self.rows)
        if a[0] == "instances":
            return self.vms[a[2]]
        return {("backend-services", "describe"): self.backend, ("target-tcp-proxies", "describe"): self.proxy,
                ("forwarding-rules", "describe"): self.rule, ("backend-services", "get-health"): self.health,
                ("network-endpoint-groups", "list-network-endpoints"): self.endpoints}[a[:2]]


@pytest.fixture
def inv(monkeypatch):
    data = Inventory()
    monkeypatch.setattr(probe, "read", data.read)
    return data


def test_exact_membership_and_listener(inv):
    snap = probe.inventory("us-central1")
    assert set(snap["members"]) == {"1", "2"}
    probe.check_installed(snap)


@pytest.mark.parametrize("failure", [None, "untrusted_pin", "failed_proof", "membership_changed", "address_changed"])
def test_dark_gate_does_not_admit_partial_or_relayed_proofs(inv, monkeypatch, failure, tmp_path):
    import subprocess

    digest = "sha256:"+"1"*64
    calls = []

    def verify(cmd, **kwargs):
        calls.append(cmd)
        assert cmd[-6:] == ["--connect-ip", "8.8.8.8", "--expect-digest", digest, "--samples", "2"]
        assert kwargs["cwd"] == tmp_path
        if failure == "address_changed":
            inv.rule["IPAddress"] = "1.1.1.1"
        if failure == "membership_changed":
            inv.rows.pop()
        return subprocess.CompletedProcess(cmd, int(failure == "failed_proof"), b"All sampled attestation bindings passed.")

    monkeypatch.setattr(probe.subprocess, "run", verify)
    if failure is None:
        probe.verify_transport("us-central1", digest, tmp_path)
    else:
        with pytest.raises(ValueError):
            probe.verify_transport("us-central1", "" if failure == "untrusted_pin" else digest, tmp_path)
    assert len(calls) == (0 if failure == "untrusted_pin" else 1)


@pytest.mark.parametrize("bad", ["unstable", "wrong_template", "recreated", "extra_nic", "duplicate", "wrong_project"])
def test_rejects_unsafe_inventory(inv, bad):
    vm = next(iter(inv.vms.values()))
    if bad == "unstable":
        inv.g["status"]["isStable"] = False
    elif bad == "wrong_template":
        inv.rows[0]["version"]["instanceTemplate"] = "other"
    elif bad == "recreated":
        vm["id"] = "9"
    elif bad == "extra_nic":
        vm["networkInterfaces"] *= 2
    elif bad == "duplicate":
        inv.rows[1] = inv.rows[0]
    else:
        inv.rows[0]["instance"] = inv.rows[0]["instance"].replace(probe.PROJECT, "other")
    with pytest.raises(ValueError):
        probe.inventory("us-central1")


@pytest.mark.parametrize("bad", ["shared", "wrong_proxy", "wrong_target", "stale", "missing", "wrong_port", "unhealthy", "missing_health"])
def test_rejects_wrong_data_plane(inv, bad):
    snap = probe.inventory("us-central1")
    if bad == "shared":
        inv.backend["backends"][0]["group"] = f"{URL}/instanceGroups/{MIG}"
    elif bad == "wrong_proxy":
        inv.proxy["proxyHeader"] = "NONE"
    elif bad == "wrong_target":
        inv.rule["target"] += "-other"
    elif bad == "stale":
        inv.endpoints[0]["networkEndpoint"]["instance"] = "other"
    elif bad == "missing":
        inv.endpoints.pop()
    elif bad == "wrong_port":
        inv.endpoints[0]["networkEndpoint"]["port"] = 80
    elif bad == "unhealthy":
        inv.health[0]["status"]["healthStatus"][0]["healthState"] = "UNHEALTHY"
    else:
        inv.health[0]["status"]["healthStatus"].pop()
    with pytest.raises(ValueError):
        probe.check_installed(snap)


@pytest.mark.parametrize("bad", [None, "allowed_delete", "stale", "unknown", "wholly_unknown", "delete_foreign", "wrong_type", "partial", "extra_vm"])
def test_plan_can_only_write_exact_probe_membership(inv, bad):
    snap = probe.inventory("us-central1")
    obj = {"project": probe.PROJECT, "zone": ZONE, "network_endpoint_group": NAME, "instance": MIG+"-1",
           "ip_address": "10.1.2.1", "port": 443}
    change = {"actions": ["create"], "before": None, "after": obj}
    rc = {"type": "google_compute_network_endpoint", "name": "probe", "mode": "managed",
          "provider_name": "registry.terraform.io/hashicorp/google", "change": change}
    plan = {"complete": True, "errored": False, "variables": {"snapshot": {"value": copy.deepcopy(snap)}}, "resource_changes": [rc]}
    if bad == "allowed_delete":
        change.update(actions=["delete"], before=obj, after=None, after_unknown=False)
    if bad is None or bad == "allowed_delete":
        probe.check_plan(plan, snap)
        return
    if bad == "stale":
        plan["variables"]["snapshot"]["value"]["members"].pop("1")
    elif bad == "unknown":
        change["after_unknown"] = {"project": True}
    elif bad == "wholly_unknown":
        change["after_unknown"] = True
    elif bad == "delete_foreign":
        change.update(actions=["delete"], before=dict(obj, network_endpoint_group="tr-gateway-backend"), after=None)
    elif bad == "wrong_type":
        rc["type"] = "google_dns_record_set"
    elif bad == "partial":
        plan["complete"] = False
    else:
        obj["instance"] += "-other"
    with pytest.raises(ValueError):
        probe.check_plan(plan, snap)
