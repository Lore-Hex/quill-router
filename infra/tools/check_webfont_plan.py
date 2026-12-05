"""Limit this release to its new origin and exact additions to the live URL map."""
import json
import sys
from copy import deepcopy
from pathlib import Path

from check_nyte_404_plan import _has_unknown

ORIGIN = {
    "google_compute_backend_bucket.webfonts", "google_storage_bucket.webfonts",
    "google_storage_bucket_iam_member.webfont_reader", "google_compute_security_policy.webfonts",
}
MATCHERS = {"trusted-router-service-surfaces", "exchange-new-york"}
PATHS = {f"/static/fonts/pelikan-v1/{f}" for f in json.loads(
    (Path(__file__).resolve().parents[1] / "pelikan-v1.json").read_text())}
BUCKET = "projects/quill-cloud-proxy/global/backendBuckets/licensed-webfonts"


def check(plan: dict) -> None:
    for resource in plan["resource_changes"]:
        delta = resource["change"]
        address = resource["address"]
        if delta["actions"] in (["read"], ["no-op"]):
            continue
        if address in ORIGIN and delta["actions"] == ["create"]:
            continue
        if address != "google_compute_url_map.control" or delta["actions"] != ["update"]:
            raise ValueError(f"unexpected write: {address}")
        before, after = deepcopy(delta["before"]), deepcopy(delta["after"])
        unknown = dict(delta["after_unknown"])
        for obj in (before, after, unknown):
            obj.pop("fingerprint", None)
        found = set()
        for m in after["path_matcher"]:
            if m["name"] not in MATCHERS:
                continue
            rules = [r for r in m["path_rule"] if set(r["paths"]) == PATHS]
            if len(rules) != 1:
                raise ValueError("missing exact font rule")
            rule = rules[0]
            if (rule["service"].removeprefix("https://www.googleapis.com/compute/v1/") != BUCKET
                    or any(v for k, v in rule.items() if k not in {"service", "paths"})):
                raise ValueError("unexpected font backend or route action")
            m["path_rule"].remove(rule)
            found.add(m["name"])
        if found != MATCHERS or before != after or _has_unknown(unknown):
            raise ValueError("URL map would change beyond the two font routes")


if __name__ == "__main__":
    check(json.load(sys.stdin))
