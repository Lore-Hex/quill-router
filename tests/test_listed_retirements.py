"""Google's listed retirement dates: read hourly, shown once passed, alerted on before."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from scripts.pricing import vertex_retirements
from scripts.pricing.providers import google_vertex
from tests.test_vertex_native_discovery import _rates, _table
from trusted_router import (
    catalog,
    dashboard,
    listed_retirements,
    provider_lifecycle,
    refreshed_data,
)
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


def _current(old: str, new: str) -> str:
    """The page with a change before its last table, the one of long-retired models."""
    current, last = PAGE.rsplit("<table", 1)
    assert old in current
    return current.replace(old, new) + "<table" + last


@pytest.mark.parametrize("page", [
    "<html>moved</html>",
    PAGE.replace("Model ID", "Model"),
    _current("Retirement date", "Discontinuation date"),
    _current("Release date", "GA date"),
    _current("October 20, 2026", "Oct 20, 2026"),
    _current("October 20, 2026", "October 20, 2026 (extended)"),
    PAGE.rsplit("<table", 1)[0].split("<table", 1)[0] + "<table" + PAGE.rsplit("<table", 1)[1],
    PAGE + PAGE.replace("October 20, 2026", "October 21, 2026"),
], ids=["moved", "first-heading", "date-heading", "release-heading", "short-month", "extended",
        "old-table-only", "two-dates"])
def test_a_page_that_reads_differently_is_an_error_even_if_old_tables_still_read(page: str) -> None:
    with pytest.raises(ValueError):  # noqa: PT011 - strptime words its own
        vertex_retirements.parse(page)


def test_a_footnote_mark_hides_neither_model_nor_date() -> None:
    page = _current("October 20, 2026", "October 20, 2026<sup>*</sup>").replace(
        ">gemini-2.5-pro</code>", ">gemini-2.5-pro</code><sup>*</sup>")
    assert vertex_retirements.parse(page) == vertex_retirements.parse(PAGE)


def test_a_model_on_sale_that_left_the_page_means_a_table_was_not_read() -> None:
    first, rest = PAGE.split("</table>", 1)
    page = first.replace("Model ID", "Model").replace("Retirement date", "Ends") + "</table>" + rest
    assert "gemini-2.5-pro" not in vertex_retirements.parse(page)
    before = vertex_retirements.reading(PAGE, None, {"gemini-2.5-pro"})
    assert before["models"]["gemini-2.5-pro"]["on"] == "2026-10-20"
    assert vertex_retirements.reading(page, before, {"gemini-3.7-flash"})
    with pytest.raises(ValueError, match="gemini-2.5-pro"):
        vertex_retirements.reading(page, before, {"gemini-2.5-pro"})


def test_the_refresh_writes_the_dates_and_an_unreadable_page_leaves_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    model_id = "google/gemini-2.5-flash"
    manifest = tmp_path / "google-vertex.json"
    manifest.write_text(json.dumps({"provider": "google-vertex", "models": []}))
    pages = {google_vertex.URL: _table(_rates("Gemini 2.5 Flash")), vertex_retirements.URL: PAGE}
    monkeypatch.setattr(google_vertex, "MANIFEST_PATH", manifest)
    monkeypatch.setattr(google_vertex, "_authorization", lambda: ({}, "test-project"))
    monkeypatch.setattr(google_vertex, "_live_model_ids", lambda headers: {"gemini-2.5-flash"})
    monkeypatch.setattr(google_vertex, "_live_claude_rows", lambda headers: {})
    monkeypatch.setattr(google_vertex, "_metadata",
                        lambda: {model_id: {"context_length": 1_048_576, "max_output_tokens": 65_536}})
    monkeypatch.setattr(google_vertex, "_probe", lambda headers, project, mid: (True, 200))
    monkeypatch.setattr(google_vertex, "fetch_html", lambda url: pages[url])

    def refresh() -> bytes:
        google_vertex.write_provider_manifest(google_vertex.fetch())
        row, = json.loads(manifest.read_text())["models"]
        assert row["routable"] is True and row["input_token_price_per_m"] == 750_000
        return manifest.read_bytes()

    refresh()
    monkeypatch.setattr(refreshed_data, "PROVIDER_MODELS", tmp_path)
    listed, read_at = listed_retirements.listed_retirements(), listed_retirements.page_read_at()
    assert listed["gemini-2.5-flash"] == ListedRetirement(
        date(2026, 10, 20), ("gemini-3.8-flash", "gemini-3.5-flash-lite"))
    assert listed["veo-3.1-generate-001"].on is None
    assert read_at is not None and read_at.tzinfo is not None

    # The table of video models no longer reads, and one of them is on sale here.
    assert {"veo-3.1-generate-001", "gemini-2.5-flash"} <= google_vertex._native_ids_on_sale()
    assert "gemini-3.6-flash" not in google_vertex._native_ids_on_sale()  # Retired.
    before, veo = PAGE.split("veo-3.1-generate-001", 1)
    table = before.rindex("<table")
    pages[vertex_retirements.URL] = (
        before[:table] + before[table:].replace("Model ID", "Model").replace("Retirement date", "Ends")
        + "veo-3.1-generate-001" + veo
    )
    assert "veo-3.1-generate-001" not in vertex_retirements.parse(pages[vertex_retirements.URL])
    assert json.loads(refresh())["retirement_page"]["models"]["veo-3.1-generate-001"]["on"] is None

    pages[vertex_retirements.URL] = "<html>moved</html>"
    after = json.loads(refresh())["retirement_page"]
    assert after["models"]["gemini-2.5-flash"]["on"] == "2026-10-20"
    assert datetime.fromisoformat(after["read_at"]) == read_at

    damaged = json.loads(manifest.read_text()) | {"retirement_page": {"models": None}}
    manifest.write_text(json.dumps(damaged))
    pages[vertex_retirements.URL] = PAGE
    assert "gemini-2.5-flash" in json.loads(refresh())["retirement_page"]["models"]


_READ = "2026-12-27T07:00:00+00:00"
_MODELS = {"x": {"on": None, "replacements": []}}


@pytest.mark.parametrize("damage", ["{", "[]", *(json.dumps({"retirement_page": page}) for page in (
    [], {}, {"read_at": "2026-12-27T07:00:00", "models": _MODELS}, {"read_at": _READ, "models": [None]},
    {"read_at": _READ, "models": {}}, {"read_at": "0001-01-01T00:00:00+01:00", "models": _MODELS},
    {"read_at": _READ, "models": {"x": {"on": None, "replacements": "gemini-3.8-flash"}}},
    {"read_at": _READ, "models": {"x": {"on": None, "replacements": [123]}}},
    {"read_at": _READ, "models": {"x": None}}, {"read_at": _READ, "models": {"x": {"on": "soon", "replacements": []}}},
))])
def test_a_damaged_file_reads_as_never_read_and_breaks_no_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str,
) -> None:
    (tmp_path / "google-vertex.json").write_text(damage)
    monkeypatch.setattr(refreshed_data, "PROVIDER_MODELS", tmp_path)
    assert listed_retirements.listed_retirements() == {}
    assert listed_retirements.page_read_at() is None


@pytest.fixture
def google(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Models on sale at Vertex, their listed dates, our cutovers, and the alerts sent."""
    state: dict[str, Any] = {"listed": {}, "entered": (), "read_at": DIGEST, "alerts": []}
    routes = {name: SimpleNamespace(provider="google-vertex", model_id=name, upstream_id=name.removeprefix("google/"))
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
    google["listed"] = {"near": _listed(60), "far": _listed(61), "past": _listed(-15),
                        "not-on-sale": _listed(5)}
    assert route_health.report_listed_retirements(now=DIGEST + timedelta(hours=1)) == []
    assert route_health.report_listed_retirements(now=DIGEST) == ["google/near"]
    assert "no cutover" in google["alerts"][0]


def test_our_date_must_be_the_listed_one_however_far_off(google: dict[str, Any]) -> None:
    google["listed"] = {"far": _listed(200)}
    google["entered"] = (_entered("google/far", 200),)
    assert route_health.report_listed_retirements(now=DIGEST) == []
    google["entered"] = (_entered("google/far", 100),)
    assert route_health.report_listed_retirements(now=DIGEST) == ["google/far"]
    google["listed"] = {}  # Not on the page at all, as a preview: nothing to compare.
    assert route_health.report_listed_retirements(now=DIGEST) == []
    google["listed"] = {"far": ListedRetirement(None, ())}  # Taken back; ours would still end the sale.
    assert route_health.report_listed_retirements(now=DIGEST) == ["google/far"]
    assert "no firm date" in google["alerts"][-1]


def test_a_page_unread_for_days_is_reported(google: dict[str, Any]) -> None:
    google["read_at"] = DIGEST - timedelta(days=3)
    assert route_health.report_listed_retirements(now=DIGEST) == []
    for read_at in (DIGEST - timedelta(days=3, hours=1), None):
        google["read_at"] = read_at
        assert route_health.report_listed_retirements(now=DIGEST) == ["google-vertex"]


def test_the_model_page_says_so_only_after_the_date(monkeypatch: pytest.MonkeyPatch) -> None:
    model_id, native = next((e.model_id, e.upstream_id) for e in catalog.MODEL_ENDPOINTS.values()
                            if e.provider == "google-vertex" and e.model_id.startswith("google/gemini-3"))
    other = next(e.model_id for e in catalog.MODEL_ENDPOINTS.values()
                 if e.provider == "google-vertex" and e.model_id not in (model_id,) and e.model_id.startswith("google/"))

    def page(on: date) -> str:
        listed = {native: ListedRetirement(on, (other.removeprefix("google/"), "unknown"))}
        monkeypatch.setattr(dashboard, "listed_retirements", lambda: listed)
        return dashboard.public_model_detail_html(Settings(environment="test"), model_id) or ""

    passed = page(date(2026, 1, 20))
    assert "Google listed January 20, 2026" in passed
    assert f'<a href="/models/{other}">' in passed.split("data-passed-retirement")[1].split("</p>")[0]
    assert "google/unknown" not in passed
    assert "data-passed-retirement" not in page(date(2999, 1, 1))
    served = catalog.endpoints_for_model
    monkeypatch.setattr(dashboard, "endpoints_for_model", lambda name, **kw: [] if name == other else served(name, **kw))
    assert "Google suggests" not in page(date(2026, 1, 20))
