"""New York Token Exchange's 404 relay: its backend service and edge policy.

The load balancer fetches New York's branded 404 from the public app
(src/trusted_router/routes/token_exchange_not_found.py) through a backend
service of its own on the public app's serverless NEGs, behind a Cloud Armor
policy that admits New York's host and keeps a per-source ceiling.
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INFRA = ROOT / "infra"


def block(text: str, kind: str, name: str) -> str:
    found = re.search(rf'^resource "{kind}" "{name}" \{{\n(.*?)^\}}', text, re.M | re.S)
    assert found, f"{kind}.{name}"
    return found.group(1)


def setting(body: str, key: str) -> str:
    found = re.search(rf"^\s*{key}\s*=\s*(.+?)\s*(#.*)?$", body, re.M)
    assert found, key
    return found.group(1)


def compact(body: str) -> str:
    """The block without comments or whitespace, so formatting cannot matter."""
    return re.sub(r"\s+", "", re.sub(r"(?m)#.*$", "", body))


def test_the_relay_backend_reaches_only_the_public_app_through_its_own_policy() -> None:
    text = (INFRA / "token_exchange_static.tf").read_text()
    backend = block(text, "google_compute_backend_service", "token_exchange_not_found")
    assert setting(backend, "name") == '"token-exchange-not-found"'
    assert setting(backend, "load_balancing_scheme") == '"EXTERNAL_MANAGED"'
    assert setting(backend, "security_policy") == (
        "google_compute_security_policy.token_exchange_not_found.id"
    )
    assert setting(backend, "enable_cdn") == "false"
    assert re.findall(r"^\s*group\s*=\s*(.+)$", backend, re.M) == [
        '"projects/${local.gcp_project_id}/regions/${backend.value}/networkEndpointGroups/trusted-router-public-neg"'
    ]
    assert setting(backend, "for_each") == "local.public_app_regions"
    # The public app trusts this header as the client's address (edge_header
    # mode), so the load balancer must overwrite whatever the client sent.
    assert re.findall(r'"X-TrustedRouter-Client-IP:[^"]*"', backend) == [
        '"X-TrustedRouter-Client-IP:{client_ip_address}"'
    ]
    # Serverless NEG backends take none of these.
    for absent in ("timeout_sec", "port_name", "health_checks", "compression_mode"):
        assert not re.search(rf"^\s*{absent}\s*=", backend, re.M), absent


def test_its_regions_are_the_public_apps() -> None:
    regions = re.search(
        r"public_app_regions\s*=\s*\[([^\]]*)\]", (INFRA / "token_exchange_static.tf").read_text()
    )
    assert regions
    declared = [r.strip().strip('"') for r in regions.group(1).split(",") if r.strip()]
    deployed = re.search(
        r'^TR_CONTROL_PLANE_REGIONS="\$\{TR_CONTROL_PLANE_REGIONS:-([a-z0-9,-]+)\}"$',
        (ROOT / "scripts/deploy/_lib.sh").read_text(),
        re.M,
    )
    assert deployed
    assert declared == deployed.group(1).split(",")


def test_its_policy_admits_both_new_york_hosts_only_and_keeps_the_public_ceiling() -> None:
    text = (INFRA / "cloud_armor.tf").read_text()
    policy = block(text, "google_compute_security_policy", "token_exchange_not_found")
    rules = re.findall(r"^  rule \{\n(.*?)^  \}", policy, re.M | re.S)
    by_priority = {setting(rule, "priority"): rule for rule in rules}
    assert sorted(by_priority, key=int) == ["900", "1200", "2147483647"]
    host = by_priority["900"]
    assert setting(host, "action") == '"deny(403)"'
    assert setting(host, "preview") == "false"
    assert setting(host, "expression") == (
        "\"!has(request.headers['host']) || "
        "(request.headers['host'].lower() != 'nytokenexchange.com' && "
        "request.headers['host'].lower() != 'nytex.com')\""
    )
    assert "adaptive_protection_config{layer_7_ddos_defense_config{enable=true}}" in compact(policy)
    ceiling = by_priority["1200"]
    assert setting(ceiling, "action") == '"throttle"'
    assert re.search(r'src_ip_ranges=\["\*",?\]', compact(ceiling))
    public = block(text, "google_compute_security_policy", "public_edge")
    public_ceiling = re.search(r"rate_limit_options \{.*?\n    \}", public, re.S)
    assert public_ceiling
    assert public_ceiling.group(0) in ceiling
    assert setting(ceiling, "preview") == "false"
    assert setting(by_priority["2147483647"], "action") == '"allow"'
