"""The VM of a TLS custody check takes no inbound traffic, by a rule that is made once.

infra/tls_custody.tf holds the deny rule that a gateway release's custody check
(quill-cloud-proxy, docs/runbooks/gcp-tls-cache-cutover.md, "Standing
authorization") used to make and delete at every run, which paged the alert on
firewall changes once a release. The check now reads this rule and makes none,
so what it reads must stay what it relies on: everything is denied, from
everywhere, before any allow rule, to the check's tag and to nothing else.
"""

from __future__ import annotations

import re
from pathlib import Path

from tests.test_gateway_lb_terraform import declared, resource, uncommented

ROOT = Path(__file__).resolve().parents[1]
TLS_CUSTODY = ROOT / "infra" / "tls_custody.tf"
TAG = "tr-tls-custody"

# Every argument of the rule, as terraform fmt writes it. One that is not here
# (a second range, a service account, `disabled`) fails the comparison below.
RULE = """\
  project     = local.gcp_project_id
  name        = "tr-tls-custody-deny-ingress"
  network     = "default"
  description = "No inbound traffic reaches the VM of a TLS custody check"
  direction   = "INGRESS"
  priority    = 0

  deny {
    protocol = "all"
  }

  source_ranges = ["0.0.0.0/0"]
  target_tags   = [local.tls_custody_network_tag]
"""


def source() -> str:
    return uncommented(TLS_CUSTODY.read_text(encoding="utf-8"))


def denies_everything(rule: str) -> bool:
    """Whether a rule's body is the one above: all protocols denied, from every
    address, first among the network's rules, to the check's tag alone."""
    return rule == RULE


def tagged_elsewhere(files: dict[str, str]) -> set[str]:
    """Files other than tls_custody.tf that name the tag or the local that holds it."""
    return {
        name
        for name, text in files.items()
        if name != TLS_CUSTODY.name and (TAG in uncommented(text) or "tls_custody_network_tag" in uncommented(text))
    }


def test_the_file_declares_the_rule_and_nothing_else() -> None:
    text = source()
    assert not re.search(r'^module "', text, re.MULTILINE)
    assert declared(text) == ["google_compute_firewall.tls_custody_isolation"]
    assert re.findall(r"^\s*tls_custody_network_tag\s*=\s*(.+)$", text, re.MULTILINE) == [f'"{TAG}"']


def test_the_rule_denies_everything_to_the_checks_tag() -> None:
    rule = resource(source(), "google_compute_firewall", "tls_custody_isolation")
    assert denies_everything(rule)
    # And the comparison refuses each way that the rule could admit something.
    for opened in (
        rule.replace("  deny {\n", "  allow {\n"),
        rule.replace('    protocol = "all"\n', '    protocol = "tcp"\n'),
        rule.replace("  priority    = 0\n", "  priority    = 1000\n"),
        rule.replace('["0.0.0.0/0"]', '["10.128.0.0/9"]'),
        rule.replace('  direction   = "INGRESS"\n', '  direction   = "EGRESS"\n'),
        rule.replace('  network     = "default"\n', '  network     = "other"\n'),
        rule + "  disabled      = true\n",
        rule.replace("[local.tls_custody_network_tag]", "[local.gateway_network_tag]"),
    ):
        assert opened != rule
        assert not denies_everything(opened)


def test_no_other_file_gives_a_machine_the_tag() -> None:
    # A serving machine with the tag would take no traffic at all.
    files = {path.name: path.read_text(encoding="utf-8") for path in sorted((ROOT / "infra").glob("*.tf*"))}
    assert TLS_CUSTODY.name in files
    assert tagged_elsewhere(files) == set()
    for name, line in (("gateway_lb.tf", f'  tags = ["{TAG}"]\n'), ("fastpath.tf", "  tags = [local.tls_custody_network_tag]\n")):
        assert tagged_elsewhere({**files, name: files[name] + line}) == {name}
    assert tagged_elsewhere({**files, "fastpath.tf": files["fastpath.tf"] + f'# a comment that names "{TAG}"\n'}) == set()
