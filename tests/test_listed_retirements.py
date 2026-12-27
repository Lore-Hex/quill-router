"""Google's listed retirement dates: read hourly, shown once passed, alerted on before."""

from __future__ import annotations

import json
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from scripts.pricing import vertex_retirements
from scripts.pricing.base import ProviderPricingResult
from scripts.pricing.providers import google_vertex
from trusted_router import catalog, dashboard, listed_retirements, provider_lifecycle
from trusted_router.config import Settings
from trusted_router.listed_retirements import ListedRetirement
from trusted_router.synthetic import route_health

PAGE = (Path(__file__).parent / "fixtures/pricing/vertex_model_versions_2026-12-27.html").read_text()
DIGEST = datetime(2026, 12, 27, route_health.DEGRADATION_DIGEST_HOUR_UTC, 1, tzinfo=UTC)


def test_the_page_gives_firm_dates_and_replacements_only() -> None:
    listed = vertex_retirements.parse(PAGE)
    assert listed["gemini-2.5-flash"] == ("2026-10-20", ("gemini-3.8-flash", "gemini-3.5-flash-lite"))
    assert listed["gemini-2.5-pro"][0] == listed["gemini-2.5-flash-lite"][0] == "2026-10-20"
    assert listed["gemini-3.7-flash"] == ("2027-01-28", ("gemini-4-hydrogen",))
    # "October 13, 2027 or later", "No sooner than ..." and "No retirement date announced".
    assert {listed[name][0] for name in ("gemini-4-argon", "gemini-embedding-001", "gemini-helium")} == {None}


@pytest.mark.parametrize("page", [
    "<html>moved</html>",
    PAGE.replace("Retirement date", "End of life"),
    re.sub(r"(October 20, 2026|January 28, 2027|March 1?[0-9]+, 2027|June 1, 2026|(May|September) 24, 2025|April 21, 2025)", "soon", PAGE),
])
def test_a_page_that_no_longer_reads_is_an_error_not_an_empty_list(page: str) -> None:
    with pytest.raises(ValueError, match="google-vertex"):
        vertex_retirements.parse(page)


def test_a_date_that_google_takes_back_is_cleared_and_an_unlisted_model_keeps_its_own() -> None:
    old = {"listed_retirement_on": "2026-10-20", "listed_retirement_replacements": ["google/x"]}
    rows: dict[str, dict[str, Any]] = {f"google/{name}": {"upstream_id": name} for name in ("a", "b", "c")}
    vertex_retirements.annotate(rows, {"google/a": old, "google/b": old}, {"a": (None, ()), "c": (None, ())})
    assert rows["google/a"]["listed_retirement_on"] is None
    assert rows["google/b"] == {"upstream_id": "b"}  # The writer keeps the committed row's fields.
    assert rows["google/c"] == {"upstream_id": "c"}


def test_the_refresh_writes_the_dates_and_an_unreadable_page_leaves_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest = tmp_path / "google-vertex.json"
    row = {"id": "google/gemini-2.5-flash", "upstream_id": "gemini-2.5-flash", "routable": False,
           "routable_reason": "unsupported-vertex-api"}
    manifest.write_text(json.dumps({"provider": "google-vertex", "models": [row]}))
    monkeypatch.setattr(google_vertex, "MANIFEST_PATH", manifest)

    def refresh(page: str) -> dict[str, Any]:
        monkeypatch.setattr(google_vertex, "fetch_html", lambda url: page)
        rows = {row["id"]: dict(row)}
        existing = {r["id"]: r for r in json.loads(manifest.read_text())["models"]}
        monkeypatch.setattr(google_vertex, "_RETIREMENT_PAGE_READ_AT",
                            google_vertex._read_retirement_dates(rows, existing))
        monkeypatch.setattr(google_vertex, "_DISCOVERED_MANIFEST_ROWS", rows)
        google_vertex.write_provider_manifest(ProviderPricingResult(
            slug="google-vertex", prices={}, source="api", fetched_url="https://example.test"))
        return json.loads(manifest.read_text())

    first = refresh(PAGE)
    assert first["models"][0]["listed_retirement_on"] == "2026-10-20"
    assert datetime.fromisoformat(first["retirement_page_read_at"]).tzinfo is not None
    second = refresh("<html>moved</html>")
    assert second["models"][0]["listed_retirement_on"] == "2026-10-20"
    assert second["retirement_page_read_at"] == first["retirement_page_read_at"]


@pytest.fixture
def google(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Models on sale at Vertex, their listed dates, our cutovers, and the alerts sent."""
    state: dict[str, Any] = {"listed": {}, "entered": (), "read_at": DIGEST, "alerts": []}
    routes = {name: SimpleNamespace(provider="google-vertex", model_id=name, upstream_id=name)
              for name in ("google/near", "google/far", "google/past")}
    monkeypatch.setattr(catalog, "MODEL_ENDPOINTS", routes)
    monkeypatch.setattr(listed_retirements, "listed_retirements", lambda: state["listed"])
    monkeypatch.setattr(listed_retirements, "page_read_at", lambda: state["read_at"])
    monkeypatch.setattr(provider_lifecycle, "provider_retirements", lambda: state["entered"])
    monkeypatch.setattr("trusted_router.synthetic.alerts.ops_alert",
                        lambda message, **kw: state["alerts"].append(message))
    return state


def _listed(days: int) -> ListedRetirement:
    return ListedRetirement(DIGEST.date() + timedelta(days=days), ())


def _entered(model_id: str, days: int) -> Any:
    midnight = DIGEST.replace(hour=0, minute=0)
    return SimpleNamespace(provider="google-vertex", model_ids={model_id}, effective_at=midnight + timedelta(days=days))


def test_a_near_date_without_a_cutover_is_reported_once_a_day(google: dict[str, Any]) -> None:
    google["listed"] = {"google/near": _listed(60), "google/far": _listed(61), "google/past": _listed(-15),
                        "google/not-on-sale": _listed(5)}
    assert route_health.report_listed_retirements(now=DIGEST + timedelta(hours=1)) == []
    assert route_health.report_listed_retirements(now=DIGEST) == ["google/near"]
    assert "no cutover" in google["alerts"][0]


def test_our_date_must_be_the_listed_one_however_far_off(google: dict[str, Any]) -> None:
    google["listed"] = {"google/far": _listed(200)}
    google["entered"] = (_entered("google/far", 200),)
    assert route_health.report_listed_retirements(now=DIGEST) == []
    google["entered"] = (_entered("google/far", 100),)
    assert route_health.report_listed_retirements(now=DIGEST) == ["google/far"]


def test_a_page_unread_for_days_is_reported(google: dict[str, Any]) -> None:
    google["read_at"] = DIGEST - timedelta(days=3)
    assert route_health.report_listed_retirements(now=DIGEST) == []
    google["read_at"] = DIGEST - timedelta(days=3, hours=1)
    assert route_health.report_listed_retirements(now=DIGEST) == ["google-vertex"]


def test_the_model_page_says_so_only_after_the_date(monkeypatch: pytest.MonkeyPatch) -> None:
    model_id = next(e.model_id for e in catalog.MODEL_ENDPOINTS.values()
                    if e.provider == "google-vertex" and e.model_id.startswith("google/gemini-3"))
    other = next(e.model_id for e in catalog.MODEL_ENDPOINTS.values()
                 if e.provider == "google-vertex" and e.model_id not in (model_id,) and e.model_id.startswith("google/"))

    def page(on: date) -> str:
        listed = {model_id: ListedRetirement(on, (other, "google/unknown"))}
        monkeypatch.setattr(dashboard, "listed_retirements", lambda: listed)
        return dashboard.public_model_detail_html(Settings(environment="test"), model_id) or ""

    passed = page(date(2026, 1, 20))
    assert "Google listed January 20, 2026" in passed
    assert f'<a href="/models/{other}">' in passed.split("data-passed-retirement")[1].split("</p>")[0]
    assert "google/unknown" not in passed
    assert "data-passed-retirement" not in page(date(2999, 1, 1))
