"""The name that says which address is the gateway load balancer's.

infra/gateway_balancer_name.tf publishes it for the receipt-key collector,
which reads it to tell whether the canonical API name is the balancer's
address alone (src/trusted_router/services/receipt_key_collector.py). These
are the properties a later edit must not lose without saying so: the record
is the balancer's address resource and nothing else, with no address written
in the repository, and its name is the one the collector looks up.
"""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import urlsplit

from tests.test_gateway_lb_terraform import declared, resource, uncommented
from trusted_router.config import Settings
from trusted_router.services import receipt_key_collector as collector

ROOT = Path(__file__).resolve().parents[1]
BALANCER_NAME_TF = ROOT / "infra" / "gateway_balancer_name.tf"


def source() -> str:
    return uncommented(BALANCER_NAME_TF.read_text(encoding="utf-8"))


def record() -> str:
    return resource(source(), "google_dns_record_set", "gateway_balancer_name")


def setting(body: str, name: str) -> str:
    values = re.findall(rf"^\s*{name}\s*=\s*(.+)$", body, re.MULTILINE)
    assert len(values) == 1, f"{name} is set {len(values)} times"
    return values[0].strip()


def test_the_file_declares_the_one_record() -> None:
    assert not re.search(r'^(?:module|data) "', source(), re.MULTILINE)
    assert declared(source()) == ["google_dns_record_set.gateway_balancer_name"]


def test_the_record_is_the_balancers_address_and_nothing_else() -> None:
    body = record()
    assert setting(body, "type") == '"A"'
    # The address resource, so no address is written here and the record
    # follows the address. One value: the collector reads a second address
    # as "the balancer is unknown".
    assert setting(body, "rrdatas") == "[sensitive(google_compute_global_address.gateway.address)]"
    assert re.search(r'^resource "google_compute_global_address" "gateway" \{', (ROOT / "infra" / "gateway_lb.tf").read_text(encoding="utf-8"), re.MULTILINE)
    assert not re.search(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", BALANCER_NAME_TF.read_text(encoding="utf-8"))
    assert "for_each" not in body and "count" not in body


def test_the_record_is_the_name_the_collector_looks_up() -> None:
    canonical_host = urlsplit(Settings.model_fields["api_base_url"].default).hostname
    assert canonical_host == "api.trustedrouter.com"
    assert setting(record(), "name") == f'"{collector.gateway_balancer_name(canonical_host)}."'
    # The zone that serves the canonical name (control_lb_certificates.tf
    # names it for trustedrouter.com; the reconciler writes the API name there).
    assert setting(record(), "managed_zone") == '"trustedrouter-com"'
    certificates = (ROOT / "infra" / "control_lb_certificates.tf").read_text(encoding="utf-8")
    assert re.search(r'^\s*"trustedrouter\.com"\s*=\s*\{ cloud_dns_zone = "trustedrouter-com"', certificates, re.MULTILINE)
