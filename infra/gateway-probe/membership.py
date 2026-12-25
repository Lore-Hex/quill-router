"""Read-only: collect a stable inventory, check a saved membership plan, or verify installed endpoints."""
from __future__ import annotations

import argparse
import ipaddress
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

PROJECT = "quill-cloud-proxy"
REGIONS = {"us-central1": "us", "us-east4": "useast4", "us-west1": "uswest1", "europe-west4": "eu"}
ROOT = f"https://www.googleapis.com/compute/v1/projects/{PROJECT}"


def require(ok: object, why: str) -> None:
    if not ok:
        raise ValueError(why)


def read(*args: str, fmt: str) -> Any:
    return json.loads(subprocess.check_output(  # noqa: S603 - fixed compute reads, validated inventory names, no shell
        [binary("gcloud"), "compute", *args, f"--project={PROJECT}", f"--format=json({fmt})"], timeout=45,
    ))


def binary(name: str) -> str:
    resolved = shutil.which(name)
    if not resolved:
        raise FileNotFoundError(name)
    return resolved


def inventory(region: str) -> dict[str, Any]:
    mig = "quill-enclave-mig-" + REGIONS[region]
    describe = ("instance-groups", "managed", "describe", mig, f"--region={region}")
    fields = "id,targetSize,status,instanceTemplate,distributionPolicy,currentActions"
    g = read(*describe, fmt=fields)
    require(g["status"]["isStable"] is True and g["status"]["versionTarget"]["isReached"] is True
            and g["targetSize"] >= 2 and not any(v for k, v in g["currentActions"].items() if k != "none"),
            "MIG is not stable on its target version")
    zones = {z["zone"].split("/")[-1] for z in g["distributionPolicy"]["zones"]}
    require(zones and all(re.fullmatch(region + "-[a-z]", z) for z in zones), "invalid allowed zones")
    member_args = ("instance-groups", "managed", "list-instances", mig, f"--region={region}")
    member_fields = "id,instance,currentAction,instanceStatus,version.instanceTemplate"
    rows = read(*member_args, fmt=member_fields)
    members: dict[str, Any] = {}
    networks: set[tuple[str, str]] = set()
    for row in rows:
        match = re.fullmatch(re.escape(ROOT) + r"/zones/([^/]+)/instances/("+re.escape(mig)+r"-[a-z0-9-]+)", row["instance"])
        require(match and match[1] in zones and row["instanceStatus"] == "RUNNING" and row["currentAction"] == "NONE"
                and row["version"]["instanceTemplate"] == g["instanceTemplate"], "unexpected or moving MIG member")
        assert match is not None
        zone, name = match.groups()
        vm = read("instances", "describe", name, f"--zone={zone}", fmt="id,selfLink,status,networkInterfaces")
        uid = str(vm["id"])
        require(uid == str(row["id"]) and uid.isdecimal() and uid not in members and vm["selfLink"] == row["instance"]
                and vm["status"] == "RUNNING" and len(vm["networkInterfaces"]) == 1, "VM identity changed")
        nic = vm["networkInterfaces"][0]
        ip = ipaddress.IPv4Address(nic["networkIP"])
        require(nic["name"] == "nic0" and not ip.is_unspecified and not ip.is_multicast and
                re.fullmatch(re.escape(ROOT)+r"/global/networks/[^/]+", nic["network"]) and
                re.fullmatch(re.escape(ROOT)+f"/regions/{region}/subnetworks/[^/]+", nic["subnetwork"]), "unexpected VM network")
        networks.add((nic["network"], nic["subnetwork"]))
        members[uid] = {"zone": zone, "name": name, "ip": str(ip)}
    require(len(members) == g["targetSize"] and len({m["ip"] for m in members.values()}) == len(members)
            and len(networks) == 1, "incomplete or ambiguous membership")
    require(read(*describe, fmt=fields) == g and sorted(rows, key=lambda r: r["instance"]) ==
            sorted(read(*member_args, fmt=member_fields), key=lambda r: r["instance"]), "inventory changed while reading")
    network, subnet = networks.pop()
    return {"region": region, "zones": sorted(zones), "network": network, "subnet": subnet, "members": members}


def check_plan(plan: dict[str, Any], snap: dict[str, Any]) -> None:
    """Only routine membership writes. Provisioning or rewiring the listener always needs a separate review."""
    require(plan["variables"]["snapshot"]["value"] == snap, "stale or wrong-region saved plan")
    require(plan.get("complete") is True and plan.get("errored") is False and not plan.get("deferred_changes"),
            "incomplete plan")
    name = "tr-gateway-probe-" + REGIONS[snap["region"]]
    desired = {(m["zone"], m["name"], m["ip"]) for m in snap["members"].values()}
    for rc in plan["resource_changes"]:
        change = rc["change"]
        if change["actions"] == ["no-op"]:
            continue
        require(not rc.get("module_address") and rc["mode"] == "managed" and
                change["actions"] in (["create"], ["delete"], ["delete", "create"]), "unexpected resource action")
        if (rc["type"], rc["name"], rc["provider_name"]) == ("terraform_data", "vm", "terraform.io/builtin/terraform"):
            continue
        require((rc["type"], rc["name"], rc["provider_name"]) ==
                ("google_compute_network_endpoint", "probe", "registry.terraform.io/hashicorp/google"), "not a probe endpoint")
        fields = ("project", "zone", "network_endpoint_group", "instance", "ip_address", "port")
        unknown = change.get("after_unknown")
        require(unknown is None or unknown is False or
                (isinstance(unknown, dict) and not any(unknown.get(k) for k in fields)), "unknown endpoint destination")
        for side in ("before", "after"):
            obj = change[side]
            if obj is None:
                continue
            require(obj["project"] == PROJECT and obj["zone"] in snap["zones"] and
                    obj["network_endpoint_group"] == name and obj["port"] == 443, "not this region's test NEG")
            if side == "after":
                require((obj["zone"], obj["instance"], obj["ip_address"]) in desired, "endpoint not a current member")


def check_installed(snap: dict[str, Any]) -> str:
    region = snap["region"]
    name = "tr-gateway-probe-" + REGIONS[region]
    service = read("backend-services", "describe", name, "--global", fmt="backends,healthChecks,protocol,loadBalancingScheme")
    urls = {f"{ROOT}/zones/{zone}/networkEndpointGroups/{name}" for zone in snap["zones"]}
    require({b["group"] for b in service["backends"]} == urls and len(service["backends"]) == len(urls)
            and all(b["balancingMode"] == "CONNECTION" and b.get("capacityScaler") == 1 for b in service["backends"])
            and service["healthChecks"] == [f"{ROOT}/global/healthChecks/tr-gateway-liveness"]
            and service["protocol"] == "TCP" and service["loadBalancingScheme"] == "EXTERNAL_MANAGED", "unexpected test backend")
    proxy = read("target-tcp-proxies", "describe", name, fmt="service,proxyHeader")
    require(proxy["service"] == f"{ROOT}/global/backendServices/{name}" and proxy["proxyHeader"] == "PROXY_V1", "wrong proxy")
    rule = read("forwarding-rules", "describe", name, "--global", fmt="target,IPAddress,IPProtocol,portRange,loadBalancingScheme")
    require(rule["target"] == f"{ROOT}/global/targetTcpProxies/{name}" and rule["IPProtocol"] == "TCP"
            and rule["portRange"] in ("443", "443-443") and rule["loadBalancingScheme"] == "EXTERNAL_MANAGED", "wrong listener")
    seen = []
    for zone in snap["zones"]:
        rows = read("network-endpoint-groups", "list-network-endpoints", name, "--zone="+zone, fmt="networkEndpoint")
        for row in rows:
            ep = row["networkEndpoint"]
            instance = ep["instance"]
            vm = instance.rsplit("/", 1)[-1]
            require(instance in (vm, f"{ROOT}/zones/{zone}/instances/{vm}") and ep["port"] == 443, "invalid endpoint")
            seen.append((zone, vm, ep["ipAddress"]))
    require(sorted(seen) == sorted((m["zone"], m["name"], m["ip"]) for m in snap["members"].values()),
            "missing, stale or extra test endpoints")
    health = read("backend-services", "get-health", name, "--global", fmt="backend,status")
    require({h["backend"] for h in health} == urls and len(health) == len(urls), "incomplete backend health")
    healthy = []
    for group in health:
        zone = group["backend"].split("/")[-3]
        for ep in group["status"].get("healthStatus", []):
            require(ep["healthState"] == "HEALTHY" and ep["port"] == 443, "unhealthy endpoint")
            healthy.append((zone, ep["ipAddress"]))
    require(sorted(healthy) == sorted((m["zone"], m["ip"]) for m in snap["members"].values()), "health membership mismatch")
    address = ipaddress.IPv4Address(rule["IPAddress"])
    require(address.is_global, "listener does not have a public IPv4 address")
    return str(address)


def verify_transport(region: str, digest: str, checkout: Path) -> None:
    require(re.fullmatch("sha256:[0-9a-f]{64}", digest), "supply exactly one independently approved digest")
    snap = inventory(region)
    address = check_installed(snap)
    # Do not print the unpublished listener address or any verifier output.
    checked = subprocess.run(  # noqa: S603 - reviewed verifier, fixed SNI, checked IP and approved digest, no shell
        [binary("uv"), "run", "--script", "tools/verify-attestation.py", "--api-host", f"api-{region}.quillrouter.com",
         "--connect-ip", address, "--expect-digest", digest, "--samples", "2"],
        cwd=checkout, capture_output=True, timeout=180, check=False,
    )
    require(checked.returncode == 0 and b"All sampled attestation bindings passed." in checked.stdout,
            "strict same-socket attestation through regional test listener failed")
    require(check_installed(snap) == address and inventory(region) == snap, "membership or listener changed during attestation")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("snapshot", "check-plan", "verify"))
    parser.add_argument("region", choices=sorted(REGIONS))
    parser.add_argument("--approved-digest", default="")
    parser.add_argument("--gateway-checkout", type=Path)
    args = parser.parse_args()
    if args.operation == "snapshot":
        print(json.dumps({"snapshot": inventory(args.region)}, sort_keys=True))
    elif args.operation == "check-plan":
        check_plan(json.load(sys.stdin), inventory(args.region))
        print("Saved membership-only plan matches current MIG")
    else:
        if args.gateway_checkout is None:
            parser.error("verify requires the reviewed --gateway-checkout and --approved-digest")
        verify_transport(args.region, args.approved_digest, args.gateway_checkout)
        print(f"{args.region}: healthy membership and strict TLS-bound dark path verified; normal rollout gates still apply")


if __name__ == "__main__":
    main()
