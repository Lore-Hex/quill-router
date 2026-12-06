"""The gateway fleet's attestation quotas (infra/gateway_attestation_quotas.tf).

Every attestation token a GCP gateway mints costs one CreateChallenge and one
VerifyConfidentialSpace call to the Confidential Computing API, counted per
region against the project, and both default to 300 a minute. These are the
properties a later edit must not lose without saying so:

- the file is off until an owner turns it on, and off it declares nothing live;
- on, both quotas are raised, to at least 1,200 a minute, in every region the
  gateway groups run in (read from infra/gateway_lb.tf) and only there, in the
  project the groups run in;
- the contact address comes from a secret, never from this public repository;
  a value that is not one plain mailbox address stops the plan without being
  quoted, and the apply job masks the value in its log before Terraform runs;
- a request approved below what it asked for, or denied, warns on every plan,
  never fails it;
- the file does nothing else, and nothing in it lets the API lower a quota
  below what is in use.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path

import pytest
import yaml

from tests.test_gateway_lb_terraform import (
    GATEWAY_GROUPS,
    GATEWAY_LB,
    group_entries,
    resource,
    uncommented,
)

ROOT = Path(__file__).resolve().parents[1]
TERRAFORM = ROOT / "infra" / "gateway_attestation_quotas.tf"

PROJECT = "quill-cloud-proxy"
SERVICE = "confidentialcomputing.googleapis.com"
# Each quota's metric, as Monitoring's quota series name it after the
# service's name (their quota_metric label), and its id, as the Cloud Quotas
# API and the series' limit_name label spell it.
QUOTA_IDS = {
    "create_challenge": "CreateChallengePerRegionPerProject",
    "verify_confidential_space": "VerifyConfidentialSpacePerRegionPerProject",
}
REGIONS = ["europe-west4", "us-central1", "us-east4", "us-west1"]
VALUE = 1200
# The default in each region, which the request has to clear.
DEFAULT = 300
CONTACT_SECRET = "tr-quota-contact-email"  # noqa: S105 - a Secret Manager secret's name, not its value
CONTACT_DATA = "data.google_secret_manager_secret_version.gateway_attestation_quota_contact"

# Where the switch is now: off until an owner has done the three steps in
# infra/README.md ("Gateway attestation quotas"). The pull request that turns
# it on changes this too; every other test here holds in either state.
ENABLED = False
SWITCH = re.compile(r"^  gateway_attestation_quotas_enabled = (true|false)$", re.MULTILINE)

# The one expression the instances come from, as terraform fmt writes it:
# nothing while the switch is off, and on, one instance per quota per region,
# keyed "<metric>-<region>".
FOR_EACH = """  gateway_attestation_quotas = local.gateway_attestation_quotas_enabled ? merge([
    for metric, quota_id in local.gateway_attestation_quota_ids : {
      for region in local.gateway_attestation_regions :
      "${metric}-${region}" => { quota_id = quota_id, region = region }
    }
  ]...) : {}
"""

SETTINGS = {
    "for_each": "local.gateway_attestation_quotas",
    "parent": '"projects/${local.gcp_project_id}"',
    "name": '"gateway-${each.key}"',
    "service": f'"{SERVICE}"',
    "quota_id": "each.value.quota_id",
    "dimensions": "{ region = each.value.region }",
    "contact_email": "trimspace(local.gateway_attestation_quota_contact)",
}

CONFIGURATION_BLOCKS = re.compile(
    r'^\s*(resource|data|ephemeral|module|import|moved|removed|check|output|variable)\b\s*"?([\w-]*)"?', re.MULTILINE
)
DECLARED = [
    ("data", "google_secret_manager_secret_version"),
    ("resource", "google_cloud_quotas_quota_preference"),
    ("check", "gateway_attestation_quotas_approved_in_full"),
]


def source() -> str:
    return uncommented(TERRAFORM.read_text(encoding="utf-8"))


def preference(text: str) -> str:
    return resource(text, "google_cloud_quotas_quota_preference", "gateway_attestation")


def block(text: str, header: str) -> str:
    """The body of the top-level block opened by `header {` (terraform fmt closes it at column 0)."""
    match = re.search(rf"^{re.escape(header)} \{{\n(.*?)^\}}", text, re.MULTILINE | re.DOTALL)
    assert match is not None, f"{header} is not declared"
    return match.group(1)


CONTACT_BLOCK = 'data "google_secret_manager_secret_version" "gateway_attestation_quota_contact"'
APPROVAL_BLOCK = 'check "gateway_attestation_quotas_approved_in_full"'


def settings(text: str) -> dict[str, list[str]]:
    """Every top-level setting of the preference resource, as written (two spaces in, as fmt indents)."""
    found: dict[str, list[str]] = {}
    for key, value in re.findall(r"^  ([a-z_]+)\s*=\s*(.+)$", preference(text), re.MULTILINE):
        found.setdefault(key, []).append(value.strip())
    return found


def switch(text: str) -> bool:
    values = SWITCH.findall(text)
    assert len(values) == 1, "local.gateway_attestation_quotas_enabled is not one true or false literal"
    return values[0] == "true"


def regions(text: str) -> list[str]:
    """The list's regions, every element of it a plain quoted region or the list is not read."""
    match = re.search(r"^  gateway_attestation_regions = \[(.*)\]$", text, re.MULTILINE)
    assert match is not None, "local.gateway_attestation_regions is not a one-line list"
    items = [item.strip() for item in match.group(1).split(",")]
    parsed = [re.fullmatch(r'"([a-z]+-[a-z]+[0-9]+)"', item) for item in items]
    assert all(parsed), f"not a quoted region: {[item for item, ok in zip(items, parsed, strict=True) if not ok]}"
    return [found.group(1) for found in parsed if found]


def group_regions() -> list[str]:
    """The regions of local.gateway_groups, read from infra/gateway_lb.tf itself."""
    entries = group_entries(uncommented(GATEWAY_LB.read_text(encoding="utf-8")))
    parsed = [re.fullmatch(r'[\w-]+\s*=\s*\{\s*name\s*=\s*"[^"]+",\s*region\s*=\s*"([a-z0-9-]+)"\s*\}', e) for e in entries]
    assert entries and all(parsed), entries
    return sorted({found.group(1) for found in parsed if found})


def quota_ids(text: str) -> dict[str, str]:
    match = re.search(r"^  gateway_attestation_quota_ids = \{\n(.*?)^  \}$", text, re.MULTILINE | re.DOTALL)
    assert match is not None, "local.gateway_attestation_quota_ids is not a map literal"
    lines = [line.strip() for line in match.group(1).splitlines() if line.strip()]
    pairs = [re.fullmatch(r'"([a-z_]+)"\s*=\s*"(\w+)"', line) for line in lines]
    assert all(pairs), lines
    return {pair.group(1): pair.group(2) for pair in pairs if pair}


def value(text: str) -> int:
    match = re.search(r"^  gateway_attestation_quota_value = (\d+)$", text, re.MULTILINE)
    assert match is not None, "local.gateway_attestation_quota_value is not a number literal"
    return int(match.group(1))


def instances(text: str) -> dict[str, dict[str, str]]:
    """What Terraform makes from the file, rendered the way FOR_EACH and SETTINGS say it is."""
    assert FOR_EACH in text, "local.gateway_attestation_quotas is not the expression this test renders"
    assert settings(text)["for_each"] == [SETTINGS["for_each"]]
    if not switch(text):
        return {}
    rendered = {}
    for metric, quota_id in quota_ids(text).items():
        for region in regions(text):
            key = f"{metric}-{region}"
            rendered[key] = {"name": f"gateway-{key}", "quota_id": quota_id, "region": region}
    return rendered


def with_switch(text: str, on: bool) -> str:
    """The file with its switch set to `on`, whatever it is set to now."""
    assert len(SWITCH.findall(text)) == 1, "local.gateway_attestation_quotas_enabled is not one true or false literal"
    return SWITCH.sub(f"  gateway_attestation_quotas_enabled = {'true' if on else 'false'}", text)


def turned_on(text: str) -> str:
    return with_switch(text, True)


def turned_off(text: str) -> str:
    return with_switch(text, False)


def test_off_the_file_declares_nothing_and_reads_no_secret() -> None:
    text = turned_off(source())
    assert switch(text) is False
    assert instances(text) == {}
    # The secret is read only with the switch on: the read is the switch's too,
    # and nothing else here looks at it.
    assert re.findall(r"^  count\s*=\s*(.+)$", block(text, CONTACT_BLOCK), re.MULTILINE) == [
        "local.gateway_attestation_quotas_enabled ? 1 : 0"
    ]
    assert text.count("local.gateway_attestation_quotas_enabled") == 2


def test_on_the_file_files_one_request_per_quota_and_region() -> None:
    text = turned_on(source())
    assert switch(text) is True
    assert len(instances(text)) == len(QUOTA_IDS) * len(REGIONS) == 8


def test_the_switch_is_where_the_owner_left_it() -> None:
    # The deployment state, apart from the behaviour above: the pull request
    # that turns the requests on sets ENABLED with the switch.
    text = source()
    assert switch(text) is ENABLED
    assert len(instances(text)) == (8 if ENABLED else 0)


def test_both_quotas_are_raised_in_every_gateway_region() -> None:
    text = turned_on(source())
    assert quota_ids(text) == QUOTA_IDS
    assert regions(text) == REGIONS
    # The gateway groups' regions, from gateway_lb.tf (which this file may not
    # name) and from the inventory the balancer's own tests hold it to: a group
    # in a new region fails here until its region is added to the list.
    assert group_regions() == REGIONS
    assert sorted(set(GATEWAY_GROUPS.values())) == REGIONS
    assert instances(text) == {
        f"{metric}-{region}": {"name": f"gateway-{metric}-{region}", "quota_id": quota_id, "region": region}
        for metric, quota_id in QUOTA_IDS.items()
        for region in REGIONS
    }
    assert len(instances(text)) == 8


def quota_configs(text: str) -> list[list[str]]:
    """Each quota_config block's lines; a dynamic block or a second block reads as a different list."""
    body = preference(text)
    configs = re.findall(r"^  quota_config \{\n(.*?)^  \}$", body, re.MULTILINE | re.DOTALL)
    rendered = [[line.strip() for line in config.splitlines() if line.strip()] for config in configs]
    if "dynamic" in body or body.count("quota_config") != len(configs):
        rendered.append(["unread quota_config"])
    return rendered


def test_the_value_is_four_times_the_default() -> None:
    text = source()
    assert value(text) == VALUE
    assert value(text) >= 4 * DEFAULT
    assert quota_configs(text) == [["preferred_value = local.gateway_attestation_quota_value"]]


def test_each_preference_is_for_the_groups_project_and_service() -> None:
    text = source()
    found = settings(text)
    assert set(found) == {*SETTINGS, "justification"}
    assert all(len(values) == 1 for values in found.values())
    assert {key: found[key][0] for key in SETTINGS} == SETTINGS
    variables = (ROOT / "infra" / "variables.tf").read_text(encoding="utf-8")
    project = re.search(r'^\s*gcp_project_id\s*=\s*"([^"]+)"$', variables, re.MULTILINE)
    assert project is not None and project.group(1) == PROJECT


def test_the_preference_ids_are_short_and_plain() -> None:
    # The id is fixed at creation and part of the resource's name in the API.
    # Lower case, digits, hyphens and underscores (Google's own examples of
    # preference ids use both), within 63 characters.
    for instance in instances(turned_on(source())).values():
        assert re.fullmatch(r"[a-z][a-z0-9_-]{0,62}", instance["name"]), instance["name"]


CONTACT_VALUE = "trimspace(local.gateway_attestation_quota_contact)"
SHAPE_CLAUSE = re.compile(r'can\(regex\("((?:[^"\\]|\\.)*)", ' + re.escape(CONTACT_VALUE) + r"\)\)")
# Syntax Python's re and Terraform's RE2 read differently: RE2 takes {,n} as
# text and refuses lookarounds and back references, so a test run in Python
# would pass a rule that refuses everything in Terraform.
RE2_DIVERGENT = re.compile(r"\{,|\(\?[=!<]|\\[1-9]")
ENDING_CLAUSE = re.compile(r"!endswith\(lower\(" + re.escape(CONTACT_VALUE) + r'\), "([a-z0-9@.-]+)"\)')

# What the rule must take: one plain address, trimmed as Terraform trims it.
ACCEPTED = [
    "ops@example.com",
    "first.last+quota@mail.example.co.uk",
    "a_b%c-d@sub-domain.example.io",
    "team5+quota@example.com",
    "first.Last_5%x-y@example.com",
    "a.b.c@example.com",
    "ops@5mail.s3-eu2.example.com",
    "ops@x.example.com",
    "  ops@example.com\n",
    "OPS@EXAMPLE.COM",
    "x@" + "a" * 63 + ".com",
]
# What it must refuse: what an owner might paste by mistake, what the API
# refuses (groups, service accounts), and what is not one address.
REFUSED = [
    "user:ops@example.com",
    "group:ops@example.com",
    "serviceAccount:ops@example.com",
    "mailto:ops@example.com",
    '"ops@example.com"',
    '"ops@example.com',
    "'ops@example.com",
    "<ops@example.com>",
    "<ops@example.com",
    "Ops Team <ops@example.com>",
    "ops.user:x@example.com",
    "first.<last>@example.com",
    "ops@example..com",
    "ops@.example.com",
    "ops@-example.com",
    "ops@example-.com",
    "ops@exa_mple.com",
    "ops@example.com.",
    ".ops@example.com",
    "ops.@example.com",
    "op..s@example.com",
    "ops@example",
    "ops@example.c",
    "ops@example.c0m",
    "ops@@example.com",
    "ops\\@example.com",
    "@example.com",
    "ops",
    "",
    "   ",
    "ops@example.com, other@example.com",
    "ops@example.com other@example.com",
    "ops@example.com\nother@example.com",
    "ops@example.com;",
    "x@" + "a" * 64 + ".com",
    "example@googlegroups.com",
    "Example@GoogleGroups.COM",
    "tr-deploy@quill-cloud-proxy.iam.gserviceaccount.com",
    "1234-compute@developer.gserviceaccount.com",
]


def hcl_string(literal: str) -> str:
    """The value of an HCL quoted string's contents, for the escapes a regex needs and nothing else."""
    assert "${" not in literal and "%{" not in literal, f"a template sequence in {literal}"
    value, rest = "", literal
    while "\\" in rest:
        before, rest = rest.split("\\", 1)
        assert rest[:1] in ("\\", '"'), f"an escape this test does not read in {literal}"
        value, rest = value + before + rest[0], rest[1:]
    return value + rest


def contact_rule(raw: str) -> Callable[[str], bool]:
    """The precondition's own rule, read from the Terraform, every clause one this test can run."""
    preconditions = re.findall(r"^    precondition \{\n(.*?)^    \}$", preference(uncommented(raw)), re.MULTILINE | re.DOTALL)
    assert len(preconditions) == 1, "not exactly one precondition"
    condition = re.search(r"^      condition = \(\n(.*?)^      \)$", preconditions[0], re.MULTILINE | re.DOTALL)
    assert condition is not None, "the condition is not a bracketed list of clauses"
    shapes, endings = [], []
    for clause in (part.strip() for part in condition.group(1).split("&&")):
        if shape := SHAPE_CLAUSE.fullmatch(clause):
            pattern = hcl_string(shape.group(1))
            assert not RE2_DIVERGENT.search(pattern), f"Python and Terraform read this pattern differently: {pattern}"
            shapes.append(re.compile(pattern))
        elif ending := ENDING_CLAUSE.fullmatch(clause):
            endings.append(ending.group(1))
        else:
            raise AssertionError(f"a clause this test cannot run: {clause}")
    assert len(shapes) == 1, "not one shape for the address"

    def accepts(contact: str) -> bool:
        # trimspace, then Terraform's regex() (a search; the pattern anchors
        # itself), then lower() and endswith().
        trimmed = contact.strip()
        return bool(shapes[0].search(trimmed)) and not any(trimmed.lower().endswith(end) for end in endings)

    return accepts


def misjudged(raw: str) -> list[str]:
    accepts = contact_rule(raw)
    return [contact for contact in ACCEPTED if not accepts(contact)] + [contact for contact in REFUSED if accepts(contact)]


def contact_problems(raw: str) -> list[str]:
    """Why the contact is not as the file promises; empty when it is."""
    text = uncommented(raw)
    problems = []
    if re.findall(r"[\w.+${}-]+@[\w.${}-]+", raw):
        problems.append("an address is written in the file")
    data = re.search(r'^data "google_secret_manager_secret_version" "gateway_attestation_quota_contact" \{\n(.*?)^\}', text, re.MULTILINE | re.DOTALL)
    if data is None or re.findall(r"^  secret\s*=\s*(.+)$", data.group(1), re.MULTILINE) != [f'"{CONTACT_SECRET}"']:
        problems.append("the contact is not read from its secret")
    if f"gateway_attestation_quota_contact = one({CONTACT_DATA}[*].secret_data)\n" not in text:
        problems.append("the local is not the secret's value")
    if settings(text).get("contact_email") != [SETTINGS["contact_email"]]:
        problems.append("contact_email is not the local")
    preconditions = re.findall(r"^    precondition \{\n(.*?)^    \}$", preference(text), re.MULTILINE | re.DOTALL)
    if len(preconditions) != 1:
        problems.append("not exactly one precondition")
    else:
        check = preconditions[0]
        message = re.findall(r'^\s*error_message\s*=\s*"(.*)"$', check, re.MULTILINE)
        try:
            wrong = misjudged(raw)
        except AssertionError as unreadable:
            problems.append(f"the precondition is not a rule this test can run: {unreadable}")
        else:
            if wrong:
                problems.append(f"the precondition misjudges {wrong}")
        if len(message) != 1 or "${" in message[0] or "%{" in message[0]:
            problems.append("the precondition's message is not fixed text")
    return problems


def test_the_contact_comes_from_a_secret_and_is_never_quoted() -> None:
    # Google may write to the contact before it decides, so it is a mailbox
    # someone reads, and this repository is public: it lives in a secret,
    # which Terraform keeps hidden in plans. The check refuses a value that
    # is not one plain address, or is a group's or a service account's, with
    # a message that cannot carry the value into the public apply log.
    assert contact_problems(TERRAFORM.read_text(encoding="utf-8")) == []


def test_the_contact_rule_takes_one_plain_address_and_nothing_else() -> None:
    # The rule as Terraform runs it, regex and all, read from the file.
    assert misjudged(TERRAFORM.read_text(encoding="utf-8")) == []


# Still deciding passes. Decided, it passes only when what was approved is at
# least what was asked for; an empty or unreadable granted_value (a denial)
# falls back to false, a warning. A conditional, because HCL's || evaluates
# both sides and would read the granted value while Google decides.
APPROVED_IN_FULL = (
    "try(preference.reconciling == true, false) ? true : "
    "try(tonumber(preference.quota_config[0].granted_value) >= tonumber(preference.quota_config[0].preferred_value), false)"
)


def approval_problems(text: str) -> list[str]:
    """Why the partial-approval check is not as the file promises; empty when it is."""
    check = block(text, APPROVAL_BLOCK)
    problems = []
    if re.findall(r"^\s*for preference in (.+) :$", check, re.MULTILINE) != [
        "google_cloud_quotas_quota_preference.gateway_attestation"
    ]:
        problems.append("it does not read every preference")
    body = re.search(r"^\s*for preference in .+ :\n(.*?)^\s*\]\)$", check, re.MULTILINE | re.DOTALL)
    condition = " ".join(body.group(1).split()) if body else ""
    if re.search(r",\s*true\s*\)", condition):
        problems.append("a try() falls back to true, so a request it cannot read, a denial among them, passes")
    if condition != APPROVED_IN_FULL:
        problems.append("the condition is not: deciding passes, then approved at least asked for, else a warning")
    message = re.findall(r'^\s*error_message\s*=\s*"(.*)"$', check, re.MULTILINE)
    if len(message) != 1 or "${" in message[0] or "%{" in message[0]:
        problems.append("its message is not fixed text")
    return problems


def test_a_partial_approval_or_a_denial_warns_and_never_fails_the_plan() -> None:
    # A check block warns and cannot fail the plan; try() keeps a value the
    # provider has not filled in from passing silently.
    assert approval_problems(source()) == []


def test_the_file_asks_for_quota_and_does_nothing_else() -> None:
    text = source()
    assert CONFIGURATION_BLOCKS.findall(text) == DECLARED
    assert "/*" not in text and "*/" not in text
    # No ignore rule: an ignored value would let the live preference drift
    # from this file without a plan saying so.
    assert "ignore_changes" not in text


def skips_safety_checks(text: str) -> bool:
    return "ignore_safety_checks" in text or "QUOTA_DECREASE" in text


def test_nothing_lets_the_api_lower_a_quota_below_usage() -> None:
    # The API refuses a decrease below current usage, or by too large a
    # share, unless the request names the safety check to skip.
    assert not skips_safety_checks(source())


def test_the_checks_find_what_they_guard_against() -> None:
    raw = TERRAFORM.read_text(encoding="utf-8")
    text = source()

    current = f"  gateway_attestation_quotas_enabled = {'true' if ENABLED else 'false'}\n"
    assert text.count(current) == 1
    assert switch(with_switch(text, not ENABLED)) is not ENABLED
    assert len(instances(with_switch(text, not ENABLED))) == (0 if ENABLED else 8)
    with pytest.raises(AssertionError):
        switch(text.replace(current, "  gateway_attestation_quotas_enabled = var.on\n"))
    with pytest.raises(AssertionError):
        turned_on(text.replace(current, current + current))
    unswitched = '  count = local.gateway_attestation_quotas_enabled ? 1 : 0\n'
    assert text.count(unswitched) == 1
    assert text.replace(unswitched, "  count = 1\n").count("local.gateway_attestation_quotas_enabled") != 2

    line = f"  gateway_attestation_quota_value = {VALUE}\n"
    assert text.count(line) == 1
    assert value(text.replace(line, f"  gateway_attestation_quota_value = {DEFAULT}\n")) < 4 * DEFAULT

    listed = '"europe-west4", "us-central1", "us-east4", "us-west1"'
    assert text.count(listed) == 1
    assert regions(text.replace(listed, '"us-central1", "us-east4", "us-west1"')) != REGIONS
    assert regions(text.replace(listed, listed + ', "asia-east1"')) != REGIONS
    for unreadable in (listed + ", local.extra_region", listed + ', "US_WEST2"', listed + ",", '"us-central1" "us-east4"'):
        with pytest.raises(AssertionError):
            regions(text.replace(listed, unreadable))

    quota = '"verify_confidential_space" = "VerifyConfidentialSpacePerRegionPerProject"'
    assert text.count(quota) == 1
    assert quota_ids(text.replace(quota, '"verify_confidential_space" = "VerifyAttestationPerRegionPerProject"')) != (
        QUOTA_IDS
    )

    loop = "      for region in local.gateway_attestation_regions :\n"
    assert text.count(loop) == 1
    with pytest.raises(AssertionError):
        instances(text.replace(loop, '      for region in ["us-central1"] :\n'))
    with pytest.raises(AssertionError):
        instances(text.replace("  ]...) : {}\n", "  ]...)\n"))

    setting = '  service       = "confidentialcomputing.googleapis.com"\n'
    assert text.count(setting) == 1
    assert settings(text.replace(setting, '  service       = "compute.googleapis.com"\n'))["service"] != [SETTINGS["service"]]

    contact = "  contact_email = trimspace(local.gateway_attestation_quota_contact)\n"
    assert raw.count(contact) == 1
    for other in (
        '  contact_email = "someone@example.com"\n',
        '  contact_email = "tr-deploy@${local.gcp_project_id}.iam.gserviceaccount.com"\n',
        "  contact_email = trimspace(var.contact)\n",
    ):
        assert contact_problems(raw.replace(contact, other)) != []
    secret = f'  secret  = "{CONTACT_SECRET}"\n'
    assert raw.count(secret) == 1
    assert contact_problems(raw.replace(secret, '  secret  = "tr-laptop-key-known-addresses"\n')) != []
    for refusal in ('"gserviceaccount.com")\n', '"@googlegroups.com")\n'):
        line = f"        && !endswith(lower(trimspace(local.gateway_attestation_quota_contact)), {refusal}"
        assert raw.count(line) == 1
        assert contact_problems(raw.replace(line, "")) != []
    shape = re.search(r'can\(regex\("([^"]*)", trimspace', raw)
    assert shape is not None and raw.count(shape.group(1)) == 1
    for weaker in (".*", "@", "^[^@\\\\s,]+@[^@\\\\s,]+\\\\.[A-Za-z]{2,}$", shape.group(1).lstrip("^"), shape.group(1).rstrip("$")):
        assert misjudged(raw.replace(shape.group(1), weaker)) != [], weaker
    assert contact_problems(raw.replace(shape.group(1), ".*")) != []
    for unreadable in (
        raw.replace("\n        && !endswith", "\n        || !endswith", 1),
        raw.replace("&& !endswith(lower(", "&& endswith(lower(", 1),
        raw.replace("trimspace(local.gateway_attestation_quota_contact)))", "local.gateway_attestation_quota_contact))", 1),
        raw.replace(shape.group(1), shape.group(1) + "${local.gcp_project_id}"),
        raw.replace("{0,61}", "{,61}"),
        raw.replace("^[A-Za-z0-9_%+-]+", "^(?=[a-z])[A-Za-z0-9_%+-]+"),
    ):
        assert unreadable != raw
        with pytest.raises(AssertionError):
            misjudged(unreadable)
        assert contact_problems(unreadable) != []
    fixed = 'error_message = "The secret tr-quota-contact-email must hold one plain mailbox address'
    assert raw.count(fixed) == 1
    quoting = 'error_message = "The secret tr-quota-contact-email (${local.gateway_attestation_quota_contact}) must hold one plain mailbox address'
    assert contact_problems(raw.replace(fixed, quoting)) != []

    assert text.count(APPROVED_IN_FULL) == 1
    for weaker in (
        # Round 1's: a denial with no granted value passed, through try's true.
        "try(preference.reconciling || tonumber(preference.quota_config[0].granted_value)"
        " >= tonumber(preference.quota_config[0].preferred_value), true)",
        APPROVED_IN_FULL.removesuffix(", false)") + ", true)",
        APPROVED_IN_FULL.replace("try(preference.reconciling == true, false)", "try(preference.reconciling == true, true)"),
        APPROVED_IN_FULL.replace("try(preference.reconciling == true, false)", "preference.reconciling"),
        APPROVED_IN_FULL.replace(" >= ", " > "),
        APPROVED_IN_FULL.replace("? true :", "? false :"),
        APPROVED_IN_FULL.replace("tonumber(preference.quota_config[0].preferred_value)", "0"),
    ):
        assert weaker != APPROVED_IN_FULL
        assert approval_problems(text.replace(APPROVED_IN_FULL, weaker)) != [], weaker
    assert any("falls back to true" in problem for problem in approval_problems(
        text.replace(APPROVED_IN_FULL, APPROVED_IN_FULL.removesuffix(", false)") + ", true)")
    ))
    templated = 'shows which."'
    assert text.count(templated) == 1
    for sequence in ("${local.gcp_project_id}", "%{if true}x%{endif}"):
        assert approval_problems(text.replace(templated, f'shows which {sequence}."')) != []

    extra = '\nresource "google_project_service" "quotas" {\n  service = "cloudquotas.googleapis.com"\n}\n'
    assert CONFIGURATION_BLOCKS.findall(text + extra) != DECLARED

    end = text.rindex('\ncheck "')
    assert not skips_safety_checks(text)
    assert skips_safety_checks(text[:end] + '\n  ignore_safety_checks = "QUOTA_DECREASE_BELOW_USAGE"' + text[end:])

    configs = "  quota_config {\n    preferred_value = local.gateway_attestation_quota_value\n  }\n"
    assert text.count(configs) == 1
    expected = [["preferred_value = local.gateway_attestation_quota_value"]]
    assert quota_configs(text.replace(configs, configs + "\n" + configs)) != expected
    assert quota_configs(text.replace(configs, '  dynamic "quota_config" {\n    for_each = [1]\n  }\n')) != expected


WORKFLOWS = ROOT / ".github" / "workflows"
MASK_STEP = "Mask the quota contact address"
PLAN_OR_APPLY = re.compile(r"\bterraform\b[^\n]*\b(?:plan|apply)\b")
SECRET_READ = f"secrets versions access latest --secret={CONTACT_SECRET} --project={PROJECT}"


def workflows() -> dict[str, dict]:
    return {path.name: yaml.safe_load(path.read_text(encoding="utf-8")) for path in sorted(WORKFLOWS.glob("*.y*ml"))}


def terraform_jobs(found: dict[str, dict]) -> dict[tuple[str, str], list[dict]]:
    """Every job, in every workflow, that runs a Terraform plan or apply: the jobs that can read the secret."""
    jobs = {}
    for file, workflow in found.items():
        for name, job in (workflow.get("jobs") or {}).items():
            steps = job.get("steps") or []
            if any(PLAN_OR_APPLY.search(str(step.get("run", ""))) for step in steps):
                jobs[(file, name)] = steps
    return jobs


def mask_step_problems(steps: list[dict]) -> list[str]:
    """Why a job's mask step does not run first, every time, quietly; empty when it does."""
    named = [index for index, step in enumerate(steps) if step.get("name") == MASK_STEP]
    if len(named) != 1:
        return ["the job has no single mask step"]
    mask = named[0]
    step = steps[mask]
    problems = []
    terraform = [
        index
        for index, other in enumerate(steps)
        if index != mask
        and ("setup-terraform" in str(other.get("uses", "")) or re.search(r"\bterraform\b", str(other.get("run", ""))))
    ]
    if not terraform or min(terraform) < mask:
        problems.append("a Terraform step runs before the mask")
    signed_in = [index for index, other in enumerate(steps) if "/gcp-auth@" in str(other.get("uses", ""))]
    if not signed_in or min(signed_in) > mask:
        problems.append("the mask runs before the job can read the secret")
    checkout = [other for other in steps if str(other.get("uses", "")).startswith("actions/checkout@")]
    if len(checkout) != 1 or (checkout[0].get("with") or {}).get("path") != "src":
        problems.append("the repository is not checked out at src/, where the mask step reads the switch")
    if "if" in step or "continue-on-error" in step or step.get("shell") != "bash":
        problems.append("the mask step can be skipped, or fail without stopping the job")
    run = str(step.get("run", ""))
    if not run.startswith("set -euo pipefail\n") or re.search(r"set -[a-z]*x|xtrace|GITHUB_|\$\{\{", run):
        problems.append("the mask step can print, pass on or splice in the value")
    if f"src/{TERRAFORM.relative_to(ROOT).as_posix()}" not in run or SECRET_READ not in run:
        problems.append("the mask step does not read this file's switch and its secret")
    return problems


def mask_behaviour_problems(run: str, root: Path) -> list[str]:
    """Run the step's script against the file switched on and off, with a stand-in gcloud; empty when it masks right."""
    bash = shutil.which("bash")
    assert bash is not None
    raw = TERRAFORM.read_text(encoding="utf-8")
    problems = []

    def run_step(on: bool, stored: str, status: int = 0) -> tuple[int, list[str], list[str]]:
        case = Path(tempfile.mkdtemp(dir=root))
        (case / "src" / "infra").mkdir(parents=True)
        (case / "src" / "infra" / TERRAFORM.name).write_text(with_switch(raw, on), encoding="utf-8")
        (case / "bin").mkdir()
        calls = case / "gcloud-calls"
        fake = case / "bin" / "gcloud"
        fake.write_text(f'#!/bin/sh\necho "$*" >> "{calls}"\nprintf "%s" "$STORED"\nexit {status}\n', encoding="utf-8")
        fake.chmod(0o755)
        result = subprocess.run(  # noqa: S603 - the workflow's own step, with a stand-in gcloud first on PATH
            [bash, "-c", run],
            cwd=case,
            env={**os.environ, "PATH": f"{case / 'bin'}{os.pathsep}{os.environ['PATH']}", "STORED": stored},
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        read = calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []
        return result.returncode, result.stdout.splitlines(), read

    def masks(*values: str) -> list[str]:
        return [f"::add-mask::{value}" for value in values]

    # Stored with spaces and a newline around it, as a hand-made version may be.
    expected = {
        "  Ops.Team+quota@Example.com\n": masks("Ops.Team+quota@Example.com", "ops.team+quota@example.com"),
        "first@example.com\n\nsecond@example.com": masks(*["first@example.com"] * 2, *["second@example.com"] * 2),
        # The runner unescapes %25 and %0D, so the step escapes them first.
        "a%25b@example.com": masks(*["a%2525b@example.com"] * 2),
        "a\rb@example.com": masks(*["a%0Db@example.com"] * 2),
        # Read and printed as stored: no backslash is taken for an escape.
        "a\\b@example.com": masks(*["a\\b@example.com"] * 2),
    }
    for stored, lines in expected.items():
        status, output, read = run_step(True, stored)
        if status != 0 or output != lines:
            problems.append(f"switched on, it does not mask {stored!r} as stored and in lower case, and print only that")
        if read != [SECRET_READ]:
            problems.append("switched on, it does not read the secret once")
    status, output, read = run_step(True, "ops@example.com", status=1)
    if status == 0 or output:
        problems.append("switched on, an unreadable secret does not stop the job before Terraform runs")
    status, output, read = run_step(False, "ops@example.com")
    if status != 0 or output or read:
        problems.append("switched off, it reads or prints something")
    return problems


def test_every_job_that_plans_masks_the_contact_before_terraform_runs(tmp_path: Path) -> None:
    # An API refusal at apply can quote the contact, and the apply log is
    # public; Terraform's own hiding stops at its plan. infra-apply.yml's apply
    # job is the one job that plans this root; the mask step comes first in it.
    jobs = terraform_jobs(workflows())
    assert list(jobs) == [("infra-apply.yml", "apply")]
    steps = jobs[("infra-apply.yml", "apply")]
    assert mask_step_problems(steps) == []
    run = next(step["run"] for step in steps if step.get("name") == MASK_STEP)
    assert mask_behaviour_problems(run, tmp_path) == []


def test_the_mask_checks_find_what_they_guard_against(tmp_path: Path) -> None:
    found = workflows()
    steps = terraform_jobs(found)[("infra-apply.yml", "apply")]
    mask = next(index for index, step in enumerate(steps) if step.get("name") == MASK_STEP)
    plan = next(index for index, step in enumerate(steps) if step.get("name") == "Plan static infrastructure")
    run = steps[mask]["run"]

    missing = [step for index, step in enumerate(steps) if index != mask]
    late = [*missing[:plan], steps[mask], *missing[plan:]]
    early = [steps[mask], *missing]
    assert mask_step_problems(missing) != []
    assert mask_step_problems(late) != []
    assert mask_step_problems(early) != []
    for change in ({"if": "${{ always() }}"}, {"continue-on-error": True}, {"shell": "sh"}):
        assert mask_step_problems([*steps[:mask], {**steps[mask], **change}, *steps[mask + 1 :]]) != []
    for edited in (
        run.replace("set -euo pipefail\n", "set -euxo pipefail\n"),
        run.replace("set -euo pipefail\n", ""),
        run.replace('done <<<"$contact"\n', 'done <<<"$contact"\n  echo "CONTACT=${contact}" >> "$GITHUB_ENV"\n'),
        run.replace("src/infra/", "infra/"),
        run.replace(f"--secret={CONTACT_SECRET}", "--secret=tr-laptop-key-known-addresses"),
    ):
        assert edited != run
        assert mask_step_problems([*steps[:mask], {**steps[mask], "run": edited}, *steps[mask + 1 :]]) != []

    extra = dict(found)
    extra["other.yml"] = {"jobs": {"plan": {"steps": [{"run": "terraform -chdir=infra plan"}]}}}
    assert list(terraform_jobs(extra)) != [("infra-apply.yml", "apply")]

    for edited in (
        run.replace("= true$'", "= (true|false)$'"),
        run.replace("= true$'", "= on$'"),
        run.replace("printf '::add-mask::%s", "printf '%s"),
        run.replace('"$(printf ' + "'%s'" + ' "$line" | tr ' + "'[:upper:]' '[:lower:]')" + '"', '"$line"'),
        run.replace('form="${form//[%]/%25}"', ":"),
        run.replace('${form//"$cr"/%0D}', "${form}"),
        run.replace("[[ -n \"$line\" ]] || continue\n", ""),
        run.replace("sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//'", "cat"),
        run.replace("set -euo pipefail\n", ""),
    ):
        assert edited != run, edited
        assert mask_behaviour_problems(edited, tmp_path) != [], edited
