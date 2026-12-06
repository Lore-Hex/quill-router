"""The gateway groups' autoscalers: one per group, scale-out only, mode left to the tooling.

infra/gateway_autoscalers.tf is step 5 of docs/design/gateway-load-balancer.md.
Its policy is quill-router's; its mode belongs to quill-cloud-proxy's
tools/gcp-mig-autoscaler.sh, which suspends an autoscaler (OFF) for a roll and
resumes it (ONLY_SCALE_OUT, in every balancer setting). These are the
properties a later edit must not lose without saying so: every gateway group
has exactly one autoscaler, targeting the group the tooling suspends and
resumes; the policy is the note's; the fleet at its ceiling fits what counts
its VMs; nothing Terraform creates starts in ON; and Terraform ignores the
mode, and only the mode.
"""

from __future__ import annotations

import re
from pathlib import Path

from tests.test_gateway_lb_terraform import (
    GATEWAY_AUTOSCALERS,
    GATEWAY_GROUPS,
    GATEWAY_LB,
    group_entries,
    ignored,
    resource,
    scales_and_nothing_else,
    uncommented,
)
from trusted_router.services.receipt_key_collector import RECEIPT_KEY_MAX_TARGETS

ROOT = Path(__file__).resolve().parents[1]

# quill-cloud-proxy tools/gcp-mig-autoscaler.sh: the project it reads and
# changes (PROJECT_ID's default), and the mode it calls steady in every
# balancer setting, spelled as the API reports it.
TOOLING_PROJECT = "quill-cloud-proxy"
STEADY_MODE = "ONLY_SCALE_OUT"

# The resource's own settings, as terraform fmt writes them. The target is the
# group's MANAGER, the resource an autoscaler scales; a group's instanceGroups
# URL (what the lookup in gateway_lb.tf returns as self_link) is not one.
SETTINGS = {
    "for_each": "local.gateway_groups",
    "project": "local.gcp_project_id",
    "name": "each.value.name",
    "region": "each.value.region",
    "target": '"projects/${local.gcp_project_id}/regions/${each.value.region}/instanceGroupManagers/${each.value.name}"',
}

# The whole policy, in order: 2 to 16 VMs, a 480 s initialization period,
# created scale-out only, one signal (CPU at 60%), and at most one VM removed
# in any 10 minutes once scale-in is on. A second signal, a schedule or a
# percentage would each change what the design note decided.
POLICY = [
    "min_replicas = 2",
    "max_replicas = 16",
    "cooldown_period = 480",
    f'mode = "{STEADY_MODE}"',
    "cpu_utilization {",
    "target = 0.6",
    "}",
    "scale_in_control {",
    "max_scaled_in_replicas {",
    "fixed = 1",
    "}",
    "time_window_sec = 600",
    "}",
]


# What counts the fleet's VMs and fails past a fixed number (design note,
# step 5, "The ceiling"). Both are hard limits: past them a DNS write or a
# receipt-key run fails, whatever the load.
#
# Cloud DNS holds at most this many addresses in one record set (the
# project's resourceRecordsPerRrset quota). quill-cloud-proxy's DNS
# reconciler publishes every attested gateway of the serving regions under
# the policy names (api.confidential.*, api.trusted.*), and under the
# canonical names with the balancer setting `off`.
CLOUD_DNS_RECORDS_PER_RRSET = 100
# The most regions a gateway rollout rolls at once: its secondary wave rolls
# europe-west4 and us-east4 together (quill-cloud-proxy
# .github/workflows/deploy-enclave-gcp.yml). A rolling group makes at most
# one replacement per VM at a time, whatever its surge, and its region's own
# name lists the replacements as they attest, beside the VMs they replace.
REGIONS_ROLLED_AT_ONCE = 2


def fits_one_record_set(ceiling: int) -> bool:
    """Whether every group at `ceiling` fits one Cloud DNS record set."""
    return len(GATEWAY_GROUPS) * ceiling <= CLOUD_DNS_RECORDS_PER_RRSET


def fits_the_collector(ceiling: int) -> bool:
    """Whether the receipt-key collector reaches every gateway with every group at `ceiling`.

    It reaches at most RECEIPT_KEY_MAX_TARGETS gateways in a run. Counted the
    most it can see under any setting: every group at the ceiling, a
    replacement for every VM of the groups a rollout rolls at once, and the
    balancer's address.
    """
    groups = len(GATEWAY_GROUPS)
    return (groups + REGIONS_ROLLED_AT_ONCE) * ceiling + 1 <= RECEIPT_KEY_MAX_TARGETS


def source() -> str:
    return uncommented(GATEWAY_AUTOSCALERS.read_text(encoding="utf-8"))


def autoscaler(text: str) -> str:
    return resource(text, "google_compute_region_autoscaler", "gateway")


def settings(text: str) -> dict[str, list[str]]:
    """Every top-level setting of the autoscaler resource, as written (two spaces in, as fmt indents)."""
    found: dict[str, list[str]] = {}
    for key, value in re.findall(r"^  ([a-z_]+)\s*=\s*(.+)$", autoscaler(text), re.MULTILINE):
        found.setdefault(key, []).append(value.strip())
    return found


def policies(text: str) -> list[list[str]]:
    """Each autoscaling_policy block's lines, blank lines dropped and spacing around `=` made single."""
    blocks = re.findall(r"^  autoscaling_policy \{\n(.*?)^  \}$", autoscaler(text), re.MULTILINE | re.DOTALL)
    return [
        [re.sub(r"\s*=\s*", " = ", line.strip()) for line in block.splitlines() if line.strip()] for block in blocks
    ]


def modes(text: str) -> list[str]:
    """Every value the file gives a `mode`, anywhere."""
    return [value.strip() for value in re.findall(r"^\s*mode\s*=\s*(.+)$", text, re.MULTILINE)]


def targets(text: str) -> dict[str, str]:
    """The target of each group's autoscaler, rendered from the map in gateway_lb.tf."""
    template = settings(text)["target"][0].strip('"')
    variables = (ROOT / "infra" / "variables.tf").read_text(encoding="utf-8")
    project = re.search(r'^\s*gcp_project_id\s*=\s*"([^"]+)"$', variables, re.MULTILINE)
    assert project is not None
    rendered = {}
    for name, region in GATEWAY_GROUPS.items():
        rendered[name] = (
            template.replace("${local.gcp_project_id}", project.group(1))
            .replace("${each.value.region}", region)
            .replace("${each.value.name}", name)
        )
    return rendered


def test_every_gateway_group_has_one_autoscaler() -> None:
    text = source()
    assert scales_and_nothing_else(text)
    assert re.findall(r'^resource "([^"]+)" "([^"]+)" \{', text, re.MULTILINE) == [
        ("google_compute_region_autoscaler", "gateway")
    ]
    # One autoscaler per entry of the map the backend service is created
    # with, and the map is the four groups of the gateway fleet's inventory.
    found = settings(text)
    assert set(found) == {*SETTINGS, "description"}
    assert all(len(values) == 1 for values in found.values())
    assert {key: found[key][0] for key in SETTINGS} == SETTINGS
    assert len(group_entries(uncommented(GATEWAY_LB.read_text(encoding="utf-8")))) == len(GATEWAY_GROUPS) == 4
    assert sorted(GATEWAY_GROUPS.values()) == ["europe-west4", "us-central1", "us-east4", "us-west1"]


def test_each_autoscaler_targets_the_group_the_tooling_holds() -> None:
    # The tooling finds an autoscaler through the group it is attached to
    # (gcloud update-autoscaling and stop-autoscaling take the group's name),
    # in the project it is given. So what has to match is the target: each
    # group's manager, in that project, named as the inventory names it.
    assert targets(source()) == {
        name: f"projects/{TOOLING_PROJECT}/regions/{region}/instanceGroupManagers/{name}"
        for name, region in GATEWAY_GROUPS.items()
    }


def test_the_policy_is_the_design_notes() -> None:
    text = source()
    assert policies(text) == [POLICY]
    assert "dynamic" not in autoscaler(text)


def max_replicas(text: str) -> int:
    found = [line for line in policies(text)[0] if line.startswith("max_replicas = ")]
    assert len(found) == 1
    return int(found[0].removeprefix("max_replicas = "))


def test_the_fleet_at_its_ceiling_fits_what_counts_its_vms() -> None:
    ceiling = max_replicas(source())
    assert ceiling == 16
    assert fits_one_record_set(ceiling)
    assert fits_the_collector(ceiling)


def test_no_autoscaler_starts_in_on() -> None:
    # Terraform writes the mode only when it creates an autoscaler, so this
    # is the mode every new one starts in, and the one a group gets back when
    # the next apply recreates the autoscaler the stockout workflow detached.
    # ON would scale in, which needs the balancer's draining and the setting
    # `only` first. One mode, written as a literal: not a variable or a
    # condition that could evaluate to ON.
    text = source()
    assert modes(text) == [f'"{STEADY_MODE}"']
    assert '"ON"' not in text and "ONLY_UP" not in text


def test_terraform_leaves_the_mode_to_the_tooling() -> None:
    # The tooling suspends an autoscaler for a roll and resumes it afterwards.
    # Without this, an apply during a roll would undo the suspend, and an
    # apply under `only` would turn scale-in off. Only the mode: ignoring the
    # policy or the whole resource would leave whatever production holds.
    text = source()
    assert ignored(text) == {"google_compute_region_autoscaler.gateway": ["[autoscaling_policy[0].mode]"]}
    assert text.count("ignore_changes") == 1
    assert len(re.findall(r"^\s*lifecycle \{$", autoscaler(text), re.MULTILINE)) == 1
    # uncommented() strips # lines only: a block comment could hide any of
    # the lines above from Terraform while they still matched here.
    assert "/*" not in text and "*/" not in text


def test_the_checks_find_what_they_guard_against() -> None:
    text = source()
    mode = f'    mode = "{STEADY_MODE}"\n'
    assert text.count(mode) == 1
    for other in ('    mode = "ON"\n', '    mode = "OFF"\n', "    mode = var.mode\n"):
        assert modes(text.replace(mode, other)) != [f'"{STEADY_MODE}"']
        assert policies(text.replace(mode, other)) != [POLICY]
    assert modes(text.replace(mode, mode + '    mode = "ON"\n')) == [f'"{STEADY_MODE}"', '"ON"']
    rule = "    ignore_changes = [autoscaling_policy[0].mode]\n"
    assert text.count(rule) == 1
    for other in (
        "",
        "    ignore_changes = [autoscaling_policy]\n",
        "    ignore_changes = all\n",
        "    ignore_changes = [\n      autoscaling_policy[0].mode,\n      target,\n    ]\n",
        "    ignore_changes = [autoscaling_policy[0].mode, autoscaling_policy[0].max_replicas]\n",
    ):
        assert ignored(text.replace(rule, other)) != {
            "google_compute_region_autoscaler.gateway": ["[autoscaling_policy[0].mode]"]
        }
    for line, other in (
        ("    min_replicas = 2\n", "    min_replicas = 1\n"),
        ("    max_replicas = 16\n", "    max_replicas = 160\n"),
        ("    cooldown_period = 480\n", "    cooldown_period = 60\n"),
        ("      target = 0.6\n", "      target = 0.9\n"),
        ("        fixed = 1\n", "        percent = 50\n"),
        ("      time_window_sec = 600\n", "      time_window_sec = 60\n"),
        ("      target = 0.6\n", "      target = 0.6\n    }\n\n    load_balancing_utilization {\n      target = 0.8\n"),
    ):
        assert text.count(line) == 1, line
        assert policies(text.replace(line, other)) != [POLICY]
    # Each ceiling check fails where its limit does: four groups of 26 are
    # 104 addresses, past one Cloud DNS record set; at 22 the collector's
    # targets (88 VMs, 44 replacements and the balancer) are 133, past 128.
    assert fits_one_record_set(25) and not fits_one_record_set(26)
    assert fits_the_collector(21) and not fits_the_collector(22)
    assert max_replicas(text.replace("    max_replicas = 16\n", "    max_replicas = 26\n")) == 26
    managers = "/instanceGroupManagers/"
    assert text.count(managers) == 1
    assert set(targets(text.replace(managers, "/instanceGroups/")).values()).isdisjoint(targets(text).values())
    loop = "  for_each = local.gateway_groups\n"
    assert text.count(loop) == 1
    assert settings(text.replace(loop, '  for_each = { for k, v in local.gateway_groups : k => v if k != "eu" }\n'))[
        "for_each"
    ] != [SETTINGS["for_each"]]
    assert "count" in settings(text.replace(loop, "  count = 1\n"))
    second = '\nresource "google_compute_region_autoscaler" "second" {\n  for_each = local.gateway_groups\n}\n'
    assert scales_and_nothing_else(text + second)
    assert re.findall(r'^resource "([^"]+)" "([^"]+)" \{', text + second, re.MULTILINE) != [
        ("google_compute_region_autoscaler", "gateway")
    ]
