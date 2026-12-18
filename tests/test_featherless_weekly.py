"""The weekly inventory is separate from routing, probes and hourly discovery."""
import json
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml

from scripts.pricing import featherless_directory as weekly

ROOT = Path(__file__).resolve().parents[1]


def row(name):
    return {
        "id": name, "is_gated": False, "available_on_current_plan": True,
        "context_length": 8192, "pricing": {"prompt": "0.000001", "completion": "0.000002"},
    }


def test_only_weekly_and_explicit_dispatch_request_export():
    workflow = yaml.safe_load((ROOT / ".github/workflows/refresh-prices.yml").read_text())
    triggers = workflow[True] if True in workflow else workflow["on"]
    assert {"37 * * * *", "13 6 * * 0"} <= {item["cron"] for item in triggers["schedule"]}
    assert triggers["workflow_dispatch"]["inputs"]["featherless_directory"]["default"] is False
    steps = workflow["jobs"]["refresh"]["steps"]
    export, = [s for s in steps if "scripts.pricing.featherless_directory" in s.get("run", "")]
    assert export["if"] == "${{ github.event.schedule == '13 6 * * 0' || inputs.featherless_directory == true }}"
    assert export["continue-on-error"] is True
    assert "--write" in export["run"]


@pytest.fixture
def files(tmp_path):
    path = tmp_path / "directory.json"
    manifest = tmp_path / "manifest.json"
    old = [f"author/Name{i:03d}" for i in range(100)]
    path.write_text(json.dumps({"as_of": "2026-12-13", "names": old}))
    manifest.write_text(json.dumps({"models": [{"upstream_id": "author/Regular", "routable": False}]}))
    return path, manifest, old


def test_short_pages_overlap_exclusions_and_names_only(files, monkeypatch):
    path, manifest, old = files
    pages = [[row(n) for n in old[:60]], [row(n) for n in old[59:99]] + [
        row("author/Regular"), row("author/Added"), row("author/../bad"),
        dict(row("author/Gated"), is_gated=True), dict(row("author/Unavailable"), available_on_current_plan=False),
        dict(row("author/Unpriced"), pricing={}), dict(row("author/Inactive"), status="not_deployed"),
        dict(row("author/NoWindow"), context_length=0),
    ]]
    calls = []

    def fetch(url, *, extra_headers, follow_redirects):
        assert url.startswith(weekly.featherless.URL + "?")
        assert extra_headers == {"Authorization": "Bearer test-key"} and not follow_redirects
        query = parse_qs(urlsplit(url).query)
        assert query["status"] == ["active"] and query["available_on_current_plan"] == ["true"]
        page = int(query["page"][0])
        calls.append(page)
        return {"data": pages[page - 1], "pagination": {
            "current_page": page, "total_pages": 2, "per_page": 60, "total_items": 107,
        }}

    monkeypatch.setattr(weekly.featherless, "fetch_json", fetch)
    original = path.read_bytes()
    weekly.refresh(path, manifest, "test-key", write=False)
    assert path.read_bytes() == original
    weekly.refresh(path, manifest, "test-key", write=True)
    assert calls == [1, 2, 1, 2]
    assert json.loads(path.read_text()) == {
        "as_of": datetime.now(UTC).date().isoformat(),
        "names": ["author/Added", *old[:-1]],
    }


@pytest.mark.parametrize("failure", ["missing", "repeated", "eligibility", "conflict", "churn", "network", "empty"])
def test_bad_inventory_keeps_previous_snapshot(files, monkeypatch, failure):
    path, manifest, old = files
    before = path.read_bytes()

    def pages(key):
        rows = [row(name) for name in old]
        if failure == "missing":
            yield 100, rows[:90]
        elif failure == "repeated":
            yield 100, rows
            yield 100, rows
        elif failure == "eligibility":
            rows[0].pop("available_on_current_plan")
            yield 100, rows
        elif failure == "conflict":
            yield 100, rows[:50]
            yield 100, [dict(rows[49], is_gated=True), *rows[50:]]
        elif failure == "churn":
            yield 100, [*rows[:90], *(row(f"other/Name{i}") for i in range(10))]
        elif failure == "network":
            yield 100, rows[:50]
            raise RuntimeError("upstream error")

    monkeypatch.setattr(weekly.featherless, "active_plan_pages", pages)
    with pytest.raises((ValueError, RuntimeError)):
        weekly.refresh(path, manifest, "test-key", write=True)
    assert path.read_bytes() == before
