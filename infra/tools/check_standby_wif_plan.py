"""Allow only the reversible, exact one-workflow change in the reviewed plan."""
import json
import sys

from check_nyte_404_plan import _has_unknown

ADDRESS = "google_iam_workload_identity_pool_provider.github"
PREFIX = "Lore-Hex/quill-cloud-proxy/.github/workflows/"
PREVIOUS = "'" + PREFIX + "set-gateway-balancer-mode.yml@refs/heads/main'"
REF = "'" + PREFIX + "stage-central-bc.yml@refs/heads/main'"


def check(plan: dict) -> None:
    for row in plan["resource_changes"]:
        delta = row["change"]
        if delta["actions"] in (["read"], ["no-op"]):
            continue
        if row["address"] != ADDRESS or delta["actions"] != ["update"] or _has_unknown(delta["after_unknown"]):
            raise ValueError("standby approval does not cover this write or unknown")
        before, after = dict(delta["before"]), dict(delta["after"])
        old, new = before.pop("attribute_condition"), after.pop("attribute_condition")
        narrow, wide = (new, old) if REF in old else (old, new)
        if (before != after or REF in narrow or narrow.count(PREVIOUS) != 1
                or wide != narrow.replace(PREVIOUS, PREVIOUS + ", " + REF)):
            raise ValueError("not an exact standby workflow admission or revocation")


if __name__ == "__main__":
    check(json.load(sys.stdin))
