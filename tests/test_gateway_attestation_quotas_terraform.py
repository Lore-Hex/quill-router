"""The gateway fleet's attestation quotas (infra/gateway_attestation_quotas.tf).

Every attestation token a GCP gateway mints costs one CreateChallenge and one
VerifyConfidentialSpace call to the Confidential Computing API, counted per
region against the project, and both default to 300 a minute. These are the
properties a later edit must not lose without saying so:

- the file is off until an owner turns it on, and off it declares nothing live;
- on, both quotas are raised, to at least 1,200 a minute, in every region the
  gateway groups run in (read from infra/gateway_lb.tf) and only there, in the
  project the groups run in;
- the contact address comes from a secret, never from this public repository,
  and a value that is not one mailbox stops the plan without being quoted;
- a request approved below what it asked for warns on every plan, never fails it;
- the file does nothing else, and nothing in it lets the API lower a quota
  below what is in use.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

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

# Off until an owner has done the three steps in infra/README.md ("Gateway
# attestation quotas"). The pull request that turns it on changes this too.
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


def turned_on(text: str) -> str:
    return text.replace("  gateway_attestation_quotas_enabled = false\n", "  gateway_attestation_quotas_enabled = true\n")


def test_the_file_is_off_until_an_owner_turns_it_on() -> None:
    text = source()
    assert switch(text) is ENABLED
    assert instances(text) == {}
    # Off, nothing reads the secret either: the read is the switch's too.
    assert re.findall(r"^  count\s*=\s*(.+)$", block(text, CONTACT_BLOCK), re.MULTILINE) == [
        "local.gateway_attestation_quotas_enabled ? 1 : 0"
    ]
    assert text.count("local.gateway_attestation_quotas_enabled") == 2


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
        if "can(regex(" not in check or '"gserviceaccount.com"' not in check or "!endswith(" not in check:
            problems.append("the precondition does not refuse a non-address or a service account")
        if len(message) != 1 or "${" in message[0] or "%{" in message[0]:
            problems.append("the precondition's message is not fixed text")
    return problems


def test_the_contact_comes_from_a_secret_and_is_never_quoted() -> None:
    # Google may write to the contact before it decides, so it is a mailbox
    # someone reads, and this repository is public: it lives in a secret,
    # which Terraform keeps hidden in plans. The check refuses a value that
    # is not one address, or is a service account's (no mailbox), with a
    # message that cannot carry the value into the public apply log.
    assert contact_problems(TERRAFORM.read_text(encoding="utf-8")) == []


def approval_problems(text: str) -> list[str]:
    """Why the partial-approval check is not as the file promises; empty when it is."""
    check = block(text, APPROVAL_BLOCK)
    problems = []
    if re.findall(r"^\s*for preference in (.+) :$", check, re.MULTILINE) != [
        "google_cloud_quotas_quota_preference.gateway_attestation"
    ]:
        problems.append("it does not read every preference")
    condition = re.findall(r"^\s*try\((.*), true\)$", check, re.MULTILINE)
    if len(condition) != 1:
        problems.append("the condition is not inside try(..., true), so it could fail the plan")
    elif condition[0] != (
        "preference.reconciling || tonumber(preference.quota_config[0].granted_value)"
        " >= tonumber(preference.quota_config[0].preferred_value)"
    ):
        problems.append("it does not compare what was approved with what was asked for, once decided")
    message = re.findall(r'^\s*error_message\s*=\s*"(.*)"$', check, re.MULTILINE)
    if len(message) != 1 or "${" in message[0]:
        problems.append("its message is not fixed text")
    return problems


def test_a_partial_approval_warns_and_never_fails_the_plan() -> None:
    # A check block warns; try() keeps a value the provider has not filled in
    # from turning the warning into an error that blocks every apply.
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

    off = "  gateway_attestation_quotas_enabled = false\n"
    assert text.count(off) == 1
    assert switch(turned_on(text)) is not ENABLED
    with pytest.raises(AssertionError):
        switch(text.replace(off, "  gateway_attestation_quotas_enabled = var.on\n"))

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
    refusal = '        && !endswith(lower(trimspace(local.gateway_attestation_quota_contact)), "gserviceaccount.com")\n'
    assert raw.count(refusal) == 1
    assert contact_problems(raw.replace(refusal, "")) != []
    fixed = 'error_message = "The secret tr-quota-contact-email must hold one mailbox address'
    assert raw.count(fixed) == 1
    quoting = 'error_message = "The secret tr-quota-contact-email (${local.gateway_attestation_quota_contact}) must hold one mailbox address'
    assert contact_problems(raw.replace(fixed, quoting)) != []

    lenient = "      try(preference.reconciling || "
    assert text.count(lenient) == 1
    strict = text.replace(lenient, "      (preference.reconciling || ").replace(
        "quota_config[0].preferred_value), true)\n", "quota_config[0].preferred_value))\n"
    )
    assert strict != text and approval_problems(strict) != []
    assert approval_problems(text.replace("preference.reconciling || ", "")) != []
    assert approval_problems(text.replace(">= tonumber(preference.quota_config[0].preferred_value)", "> 0")) != []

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
