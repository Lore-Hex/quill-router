from pathlib import Path

import pytest

from tests import wif_tiers

ROOT = Path(__file__).resolve().parents[1]


def test_admission_and_revocation_are_exact(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(ROOT / "infra/tools"))
    from check_standby_wif_plan import ADDRESS, PREVIOUS, REF, check

    current = wif_tiers.rendered(ROOT, "github_attribute_condition")
    old = current.replace(", " + REF, "")
    admitted = old.replace(PREVIOUS, PREVIOUS + ", " + REF)
    assert current in (old, admitted) and old != admitted

    def plan(a: str, b: str) -> dict:
        return {"resource_changes": [{"address": ADDRESS, "change": {"actions": ["update"],
                "before": {"attribute_condition": a}, "after": {"attribute_condition": b},
                "after_unknown": {}}}]}

    check(plan(old, admitted))
    check(plan(admitted, old))
    for bad in (admitted.replace("@refs/heads/main", "@refs/heads/dev"), admitted + " || true"):
        with pytest.raises(ValueError):
            check(plan(old, bad))
    for field, value in (("actions", ["delete", "create"]), ("after_unknown", {"attribute_mapping": True})):
        changed = plan(old, admitted)
        changed["resource_changes"][0]["change"][field] = value
        with pytest.raises(ValueError):
            check(changed)
    unrelated = plan(old, admitted)
    unrelated["resource_changes"][0]["address"] = "google_compute_region_autoscaler.gateway"
    with pytest.raises(ValueError):
        check(unrelated)
