"""Register every quota contact address the next Terraform plan can print as a log mask.

infra-apply.yml runs this after `terraform init` and before the plan, with the
root's directory as its one argument. The plan can print an address from two
places, and this masks both:

- the secret version gateway_attestation_quotas.tf pins, which the plan reads
  while its switch is on. This reads that same version, never `latest`, so a
  version added in between cannot reach the plan unmasked;
- the contact_email of every quota preference already in state, which a plan
  shows when it changes or removes one, whatever the switch says.

With the switch off and no preference in state it reads no secret and prints
nothing. It prints nothing but `::add-mask::` lines, and stops the job when it
cannot read what it needs, so the plan never runs unmasked.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

QUOTAS = "gateway_attestation_quotas.tf"
SECRET = "tr-quota-contact-email"  # noqa: S105 - the secret's name, not its value
PROJECT = "quill-cloud-proxy"
PREFERENCE = "google_cloud_quotas_quota_preference"
SWITCH = re.compile(r"^  gateway_attestation_quotas_enabled = (true|false)$", re.MULTILINE)
VERSION = re.compile(r"^  gateway_attestation_quota_contact_version = ([1-9][0-9]*)$", re.MULTILINE)
# What Terraform's trimspace() strips: Go's unicode.IsSpace.
TRIMSPACE = (
    "\t\n\v\f\r \x85\xa0        "
    "        　"
)


def fail(message: str, detail: str = "") -> None:
    print(f"mask_quota_contact: {message}", file=sys.stderr)
    if detail:
        print(detail, file=sys.stderr, end="" if detail.endswith("\n") else "\n")
    sys.exit(1)


def one(pattern: re.Pattern[str], text: str, what: str) -> str:
    found = pattern.findall(text)
    if len(found) != 1:
        fail(f"{QUOTAS} does not set {what} exactly once, as a literal")
    return str(found[0])


def addresses_in_state(root: Path) -> list[str]:
    pulled = subprocess.run(  # noqa: S603 - fixed command; terraform from PATH, as the job's other steps run it
        ["terraform", f"-chdir={root}", "state", "pull"],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )
    if pulled.returncode != 0:
        fail("terraform state pull failed, so what the plan can print is unknown", pulled.stderr)
    try:
        state = json.loads(pulled.stdout) if pulled.stdout.strip() else {}
    except ValueError:
        fail("terraform state pull did not print a state")
    found = []
    for resource in state.get("resources", []):
        if resource.get("mode") == "managed" and resource.get("type") == PREFERENCE:
            for instance in resource.get("instances", []):
                contact = (instance.get("attributes") or {}).get("contact_email")
                if isinstance(contact, str):
                    found.append(contact)
    return found


def pinned_secret(version: str) -> str:
    read = subprocess.run(  # noqa: S603 - fixed command; gcloud from PATH, signed in by the job's earlier steps
        ["gcloud", "secrets", "versions", "access", version, f"--secret={SECRET}", f"--project={PROJECT}"],  # noqa: S607
        capture_output=True,
        check=False,
    )
    if read.returncode != 0:
        fail(f"cannot read version {version} of {SECRET}", read.stderr.decode("utf-8", "replace"))
    return read.stdout.decode("utf-8", "replace")


def forms(value: str) -> list[str]:
    """The value as trimspace() leaves it and line by line, each as is and in lower case."""
    pieces = [value.strip(TRIMSPACE)] + [line.strip(TRIMSPACE) for line in value.split("\n")]
    found = []
    for piece in pieces:
        if piece and "\n" not in piece:
            found += [piece, piece.lower()]
    return found


def escaped(value: str) -> str:
    # The runner reads %25, %0D and %0A in a command's value as %, CR and LF.
    return value.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def main(argv: list[str]) -> None:
    if len(argv) != 2:
        fail("usage: mask_quota_contact.py TERRAFORM_ROOT")
    root = Path(argv[1])
    text = (root / QUOTAS).read_text(encoding="utf-8")
    switched_on = one(SWITCH, text, "local.gateway_attestation_quotas_enabled") == "true"
    version = one(VERSION, text, "local.gateway_attestation_quota_contact_version")
    values = addresses_in_state(root)
    if switched_on:
        values.insert(0, pinned_secret(version))
    masked: list[str] = []
    for value in values:
        for form in forms(value):
            if form not in masked:
                masked.append(form)
    for form in masked:
        print(f"::add-mask::{escaped(form)}", flush=True)


if __name__ == "__main__":
    main(sys.argv)
