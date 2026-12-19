"""Regression: refresh 50097490736 quarantined Chutes for a third lab ID."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from scripts.pricing import origin_review as review


def test_count_registered_and_public_ids_once_across_providers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(review, "MODELS", {"lab/a", "unscoped"})
    monkeypatch.setattr(review, "EXPLICIT_GATEWAY_REGIONS_BY_PROVIDER_MODEL", {
        ("one", "lab/a"), ("two", "lab/a"), ("one", "lab/b"),
    })
    before = review.catalog_ids()
    assert before == {"lab/a", "lab/b", "unscoped"}
    assert not review.review_holds(before, before)
    assert review.review_holds(before, before | {"lab/c"}) == {"lab": ["lab/c"]}
    assert not review.review_holds(before, {"lab/a", "lab/c"})  # one removed


def test_batch_is_deterministic_and_never_evicts_existing_models() -> None:
    ids = {"other/z", "lab/z", "lab/a", "lab/c", "lab/b"}
    assert review.review_holds({"lab/z"}, ids) == {"lab": ["lab/b", "lab/c"]}
    assert review.review_holds(set(), ids) == {"lab": ["lab/c", "lab/z"]}
    with pytest.raises(ValueError, match="existing or registered"):
        review.review_holds(ids, ids)


def test_hold_then_readmit_without_rolling_back_provider_prices(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = tmp_path / "ids.json"
    old = tmp_path / "old"
    old.mkdir()
    manifests = tmp_path / "manifests"
    manifests.mkdir()
    snapshot = tmp_path / "snapshot.json"
    report = tmp_path / "report.txt"
    monkeypatch.setattr(review, "_INGEST_PATH", snapshot)
    monkeypatch.setattr(review, "_PROVIDER_MODELS_DIR", manifests)
    monkeypatch.setattr(review, "EXPLICIT_GATEWAY_REGIONS_BY_PROVIDER_MODEL", {})
    origins: dict[str, object] = {}
    monkeypatch.setattr(review, "MODEL_ORIGINS", origins)

    def run(*args: str | Path) -> None:
        monkeypatch.setattr(sys, "argv", ["origin_review", *map(str, args)])
        review.main()

    incumbent = {"id": "lab/z", "input_token_price_per_m": 400}
    fresh = {**incumbent, "input_token_price_per_m": 425}
    new = {"id": "lab/a", "input_token_price_per_m": 320000}
    unrelated = {"id": "other/model"}
    dark = {**new, "routable": False, "routable_reason": "canary-failed"}
    monkeypatch.setattr(review, "MODELS", {"lab/y", "lab/z"})
    run("capture", before)
    (old / "one.json").write_text(json.dumps({"models": [incumbent]}))
    (old / "two.json").write_text(json.dumps({"models": [dark]}))
    (old / snapshot.name).write_text('{"models": []}')
    unchanged = manifests / "three.json"
    unchanged.write_text(json.dumps({"models": [dark]}))
    candidate = json.dumps({"models": [new, fresh, unrelated], "model_count": 3})
    monkeypatch.setattr(review, "MODELS", {"lab/y", "lab/z", "lab/a", "other/model"})

    def refresh() -> None:
        (manifests / "one.json").write_text(candidate)
        (manifests / "two.json").write_text(json.dumps({"models": [new]}))
        snapshot.write_text(candidate)
        run("hold", before, old / snapshot.name, old, report)

    refresh()
    for path in (snapshot, manifests / "one.json"):
        assert json.loads(path.read_text()) == {"models": [fresh, unrelated], "model_count": 2}
    assert json.loads((manifests / "two.json").read_text()) == {"models": [dark]}
    assert unchanged.read_text() == json.dumps({"models": [dark]})
    assert "lab/a" in report.read_text() and "MODEL_ORIGINS" in report.read_text()
    # An extra source still exposing the ID must stop the workflow.
    with pytest.raises(ValueError, match="existing or registered"):
        run("verify")
    origins["lab"] = object()
    refresh()
    run("verify")
    assert snapshot.read_text() == (manifests / "one.json").read_text() == candidate
    assert not report.read_text()


def test_discovery_ids_cannot_inject_workflow_commands() -> None:
    summary = review.report({"lab\n::error::": ["lab/%0A::error::@team"]})
    assert len(summary.splitlines()) == 1
    assert "::error::" not in summary and "@team" not in summary and "%" not in summary


@pytest.mark.parametrize(("held", "rc"), [(False, 0), (True, 0), (True, 1)])
def test_workflow_tracks_review_without_masking_coverage_failures(
    tmp_path: Path, held: bool, rc: int,
) -> None:
    workflow = Path(".github/workflows/refresh-prices.yml").read_text()
    assert workflow.index("origin_review capture") < workflow.index("scripts.pricing.refresh |")
    assert workflow.index("unserved_route_holds |") < workflow.index("origin_review hold")
    assert workflow.index("origin_review hold") < workflow.index("origin_review verify")
    assert workflow.index("origin_review verify") < workflow.index("scripts/check_price_spike.py")
    steps = next(iter(yaml.safe_load(workflow)["jobs"].values()))["steps"]
    audit = next(step["run"] for step in steps if step.get("id") == "coverage_audit")
    if held:
        (tmp_path / "origin-review.txt").write_text(review.report({"lab": ["lab/c"]}))
    result = subprocess.run(  # noqa: S603
        ["/bin/bash", "-ec", f"uv() {{ return {rc}; }}\n" + audit.replace("/tmp/", "./")],  # noqa: S108 - redirect the workflow's paths to tmp_path
        cwd=tmp_path, check=False, capture_output=True,
        env={"PATH": os.environ["PATH"], "GITHUB_STEP_SUMMARY": "summary", "GITHUB_OUTPUT": "output"},
    )
    assert result.returncode == rc
    assert f"gap_attention={str(held).lower()}" in (tmp_path / "output").read_text()
    for name in ("summary", "coverage-summary.txt"):
        assert ("lab/c" in (tmp_path / name).read_text()) is held
