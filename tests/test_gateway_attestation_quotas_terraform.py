"""The gateway fleet's attestation quotas (infra/gateway_attestation_quotas.tf).

Every attestation token a GCP gateway mints costs one CreateChallenge and one
VerifyConfidentialSpace call to the Confidential Computing API, counted per
region against the project, and both default to 300 a minute. These are the
properties a later edit must not lose without saying so: both quotas are
raised, to at least 1,200 a minute, in every region the gateway groups run in
and only there, in the project the groups run in; the file asks for quota and
does nothing else; and nothing in it lets the API lower a quota below what is
in use.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.test_gateway_lb_terraform import GATEWAY_GROUPS, resource, uncommented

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
DEPLOY_ACCOUNT = "tr-deploy@${local.gcp_project_id}.iam.gserviceaccount.com"

# The one expression the instances come from, as terraform fmt writes it:
# one instance per quota per region, keyed "<metric>-<region>".
FOR_EACH = """  gateway_attestation_quotas = merge([
    for metric, quota_id in local.gateway_attestation_quota_ids : {
      for region in local.gateway_attestation_regions :
      "${metric}-${region}" => { quota_id = quota_id, region = region }
    }
  ]...)
"""

SETTINGS = {
    "for_each": "local.gateway_attestation_quotas",
    "parent": '"projects/${local.gcp_project_id}"',
    "name": '"gateway-${each.key}"',
    "service": f'"{SERVICE}"',
    "quota_id": "each.value.quota_id",
    "dimensions": "{ region = each.value.region }",
    "contact_email": f'"{DEPLOY_ACCOUNT}"',
}

CONFIGURATION_BLOCKS = re.compile(r'^\s*(resource|data|ephemeral|module|import|moved|removed)\b\s*"?([\w-]*)"?', re.MULTILINE)


def source() -> str:
    return uncommented(TERRAFORM.read_text(encoding="utf-8"))


def preference(text: str) -> str:
    return resource(text, "google_cloud_quotas_quota_preference", "gateway_attestation")


def settings(text: str) -> dict[str, list[str]]:
    """Every top-level setting of the preference resource, as written (two spaces in, as fmt indents)."""
    found: dict[str, list[str]] = {}
    for key, value in re.findall(r"^  ([a-z_]+)\s*=\s*(.+)$", preference(text), re.MULTILINE):
        found.setdefault(key, []).append(value.strip())
    return found


def regions(text: str) -> list[str]:
    match = re.search(r"^  gateway_attestation_regions = \[(.*)\]$", text, re.MULTILINE)
    assert match is not None, "local.gateway_attestation_regions is not a one-line list"
    return re.findall(r'"([a-z0-9-]+)"', match.group(1))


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
    rendered = {}
    for metric, quota_id in quota_ids(text).items():
        for region in regions(text):
            key = f"{metric}-{region}"
            rendered[key] = {"name": f"gateway-{key}", "quota_id": quota_id, "region": region}
    return rendered


def test_both_quotas_are_raised_in_every_gateway_region() -> None:
    text = source()
    assert quota_ids(text) == QUOTA_IDS
    assert regions(text) == REGIONS
    # The gateway groups' regions (local.gateway_groups in gateway_lb.tf),
    # which this file may not name: a group in a new region fails here until
    # its region is added to the list.
    assert sorted(set(GATEWAY_GROUPS.values())) == REGIONS
    assert instances(text) == {
        f"{metric}-{region}": {"name": f"gateway-{metric}-{region}", "quota_id": quota_id, "region": region}
        for metric, quota_id in QUOTA_IDS.items()
        for region in REGIONS
    }
    assert len(instances(text)) == 8


def test_the_value_is_four_times_the_default() -> None:
    text = source()
    assert value(text) == VALUE
    assert value(text) >= 4 * DEFAULT
    config = re.search(r"^  quota_config \{\n(.*?)^  \}$", preference(text), re.MULTILINE | re.DOTALL)
    assert config is not None
    assert [line.strip() for line in config.group(1).splitlines() if line.strip()] == [
        "preferred_value = local.gateway_attestation_quota_value"
    ]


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
    for instance in instances(source()).values():
        assert re.fullmatch(r"[a-z][a-z0-9_-]{0,62}", instance["name"]), instance["name"]


def test_the_file_asks_for_quota_and_does_nothing_else() -> None:
    text = source()
    assert CONFIGURATION_BLOCKS.findall(text) == [("resource", "google_cloud_quotas_quota_preference")]
    assert "/*" not in text and "*/" not in text
    # No lifecycle rule: an ignored value would let the live preference drift
    # from this file without a plan saying so.
    assert "lifecycle" not in preference(text)


def skips_safety_checks(text: str) -> bool:
    return "ignore_safety_checks" in text or "QUOTA_DECREASE" in text


def test_nothing_lets_the_api_lower_a_quota_below_usage() -> None:
    # The API refuses a decrease below current usage, or by too large a
    # share, unless the request names the safety check to skip.
    assert not skips_safety_checks(source())


def test_the_justification_names_no_one() -> None:
    # Google reads the justification. It explains the need from the
    # configuration alone, and the only address in the file is the applying
    # identity's own, which Google requires as the contact for an increase.
    raw = TERRAFORM.read_text(encoding="utf-8")
    addresses = re.findall(r"[\w.+${}-]+@[\w.${}-]+", raw)
    assert addresses == [DEPLOY_ACCOUNT]
    justification = settings(source())["justification"][0]
    assert justification.startswith('"') and justification.endswith('"')
    assert "${each.value.region}" in justification
    assert str(DEFAULT) in justification


def test_the_checks_find_what_they_guard_against() -> None:
    text = source()
    line = f"  gateway_attestation_quota_value = {VALUE}\n"
    assert text.count(line) == 1
    assert value(text.replace(line, f"  gateway_attestation_quota_value = {DEFAULT}\n")) < 4 * DEFAULT

    listed = '"europe-west4", "us-central1", "us-east4", "us-west1"'
    assert text.count(listed) == 1
    assert regions(text.replace(listed, '"us-central1", "us-east4", "us-west1"')) != REGIONS
    assert regions(text.replace(listed, listed + ', "asia-east1"')) != REGIONS

    quota = '"verify_confidential_space" = "VerifyConfidentialSpacePerRegionPerProject"'
    assert text.count(quota) == 1
    assert quota_ids(text.replace(quota, '"verify_confidential_space" = "VerifyAttestationPerRegionPerProject"')) != (
        QUOTA_IDS
    )

    loop = "      for region in local.gateway_attestation_regions :\n"
    assert text.count(loop) == 1
    with pytest.raises(AssertionError):
        instances(text.replace(loop, '      for region in ["us-central1"] :\n'))

    setting = '  service       = "confidentialcomputing.googleapis.com"\n'
    assert text.count(setting) == 1
    other = settings(text.replace(setting, '  service       = "compute.googleapis.com"\n'))
    assert other["service"] != [SETTINGS["service"]]

    extra = '\nresource "google_project_service" "quotas" {\n  service = "cloudquotas.googleapis.com"\n}\n'
    assert CONFIGURATION_BLOCKS.findall(text + extra) != [("resource", "google_cloud_quotas_quota_preference")]

    end = text.rindex("\n}")
    assert not skips_safety_checks(text)
    assert skips_safety_checks(text[:end] + '\n  ignore_safety_checks = "QUOTA_DECREASE_BELOW_USAGE"' + text[end:])
