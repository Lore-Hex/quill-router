from copy import deepcopy
from pathlib import Path

import pytest


def test_webfont_release_rejects_unrelated_route_and_resource_writes(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "infra/tools"))
    import check_webfont_plan as guard

    before = {"path_matcher": [{"name": n, "path_rule": [{"paths": ["/other"], "service": "unchanged"}]}
                               for n in sorted(guard.MATCHERS)]}
    after = deepcopy(before)
    for matcher in after["path_matcher"]:
        matcher["path_rule"].append({"paths": sorted(guard.PATHS), "service": guard.BUCKET})
    change = {"address": "google_compute_url_map.control",
              "change": {"actions": ["update"], "before": before, "after": after, "after_unknown": {}}}
    guard.check({"resource_changes": [change]})
    for field in ("service", "paths"):
        tampered = deepcopy(change)
        tampered["change"]["after"]["path_matcher"][0]["path_rule"][0][field] = "changed"
        with pytest.raises(ValueError):
            guard.check({"resource_changes": [tampered]})
    with pytest.raises(ValueError):
        guard.check({"resource_changes": [dict(change, address="unrelated.resource")]})
