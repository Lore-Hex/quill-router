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

from tests.test_gateway_lb_terraform import uncommented

ROOT = Path(__file__).resolve().parents[1]
TLS_CUSTODY = ROOT / "infra" / "tls_custody.tf"
TAG = "tr-tls-custody"
LOCAL = "tls_custody_network_tag"

# What Terraform reads in a root as configuration or as values (`.json` is also `.tf.json` and
# `.tfvars.json`), and what the configuration here reads with `templatefile` and `file`.
READ_BY_TERRAFORM = (".tf", ".tfvars", ".json", ".tftpl")
# Anything of the check's: its tag, the local that holds the tag, the rule, this file.
OF_THE_CHECK = re.compile(r"tls[_-]custody")

# Every line of the file but its `#` comment lines and its empty ones: one local
# and one rule. An argument that is not here (a second range, a service account,
# `disabled`), a second local or resource, or a block comment around any of it,
# is a file that differs from this.
CONFIGURATION = """\
locals {
  tls_custody_network_tag = "tr-tls-custody"
}

resource "google_compute_firewall" "tls_custody_isolation" {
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
}
"""


def configuration(text: str) -> list[str]:
    """A file's lines but its `#` comment lines and its empty ones, which Terraform reads as nothing."""
    return [line for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]


def tagged_elsewhere(files: dict[str, str]) -> set[str]:
    """Files other than tls_custody.tf that name anything of the check's.

    A machine gets the tag by its value, by the local that holds it, or by the
    rule's own `target_tags`; each of them has the check's name in it.
    """
    return {
        name
        for name, text in files.items()
        if name != TLS_CUSTODY.name and OF_THE_CHECK.search(uncommented(text))
    }


def test_the_file_is_the_rule_and_nothing_else() -> None:
    text = TLS_CUSTODY.read_text(encoding="utf-8")
    expected = configuration(CONFIGURATION)
    assert len(expected) == 16
    assert configuration(text) == expected
    # A comment line or an empty line more, anywhere, is the same file to Terraform, and to this.
    for same in (
        text.replace("locals {\n", "# One more comment.\nlocals {\n"),
        text.replace("  priority    = 0\n", "  # Before any allow rule.\n  priority    = 0\n"),
        text.replace("  priority    = 0\n", "\n  # Before any allow rule.\n\n  priority    = 0\n"),
        text.replace("  deny {\n", "\n\n  deny {\n"),
    ):
        assert same != text
        assert configuration(same) == expected
    # Each of these is another file to Terraform: a rule that it does not make, a second name for
    # the tag that another file could give a machine, and a rule that admits or denies otherwise.
    rule = text[text.index('resource "google_compute_firewall"') :]
    for other in (
        text.replace(rule, "/*\n" + rule + "*/\n"),
        text.replace(rule, "".join(f"// {line}\n" for line in rule.splitlines())),
        text.replace(rule, "".join(f"# {line}\n" for line in rule.splitlines())),
        text.replace("locals {\n", "locals {\n  node_tags = [local.tls_custody_network_tag]\n"),
        text + 'locals {\n  other_tag = "tr-tls-custody"\n}\n',
        text.replace("  deny {\n", "  allow {\n"),
        text.replace('    protocol = "all"\n', '    protocol = "tcp"\n'),
        text.replace("  priority    = 0\n", "  priority    = 1000\n"),
        text.replace('["0.0.0.0/0"]', '["10.128.0.0/9"]'),
        text.replace('  direction   = "INGRESS"\n', '  direction   = "EGRESS"\n'),
        text.replace('  network     = "default"\n', '  network     = "other"\n'),
        text.replace("  target_tags   = [", "  disabled      = true\n  target_tags   = ["),
        text.replace("[local.tls_custody_network_tag]", "[local.gateway_network_tag]"),
    ):
        assert other != text
        assert configuration(other) != expected


def test_no_other_file_gives_a_machine_the_tag() -> None:
    # A serving machine with the tag would take no traffic at all.
    files = {
        path.name: path.read_text(encoding="utf-8")
        for path in sorted((ROOT / "infra").iterdir())
        if path.is_file() and path.name.endswith(READ_BY_TERRAFORM)
    }
    assert {TLS_CUSTODY.name, "fastpath.tf", "gateway_lb.tf", "fastpath_node_startup.sh.tftpl"} <= set(files)
    assert tagged_elsewhere(files) == set()
    for name, line in (
        ("gateway_lb.tf", f'  tags = ["{TAG}"]\n'),
        ("fastpath.tf", f"  tags = [local.{LOCAL}]\n"),
        ("fastpath.tf", f"locals {{\n  node_tags = [local.{LOCAL}]\n}}\n"),
        ("fastpath.tf", "  tags = google_compute_firewall.tls_custody_isolation.target_tags\n"),
        ("more.json", f'{{"tags": ["{TAG}"]}}\n'),
        ("more.auto.tfvars", f'tags = ["{TAG}"]\n'),
        ("more.tf.json", f'{{"locals": {{"tags": ["{TAG}"]}}}}\n'),
        ("fastpath_node_startup.sh.tftpl", f"tag={TAG}\n"),
    ):
        assert tagged_elsewhere({**files, name: files.get(name, "") + line}) == {name}
    assert tagged_elsewhere({**files, "fastpath.tf": files["fastpath.tf"] + f'# a comment that names "{TAG}"\n'}) == set()
    # A saved plan is no configuration, and is not read as text.
    assert not "review.tfplan".endswith(READ_BY_TERRAFORM)
