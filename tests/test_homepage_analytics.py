from __future__ import annotations

import json
import logging
import re
import typing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from scripts.axiom_growth import model
from trusted_router.acquisition import PAGE_SCOPED_BROWSER_EVENTS
from trusted_router.main import _ApplicationConsoleFormatter
from trusted_router.routes.acquisition import MarketingEventRequest, PageClickDetails

STATIC = Path(__file__).resolve().parents[1] / "src/trusted_router/static"
CTA_MODULES = ("hero", "migration", "closing")  # trackHomepageCta in homepage.js
IPHONE = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148"


@pytest.mark.parametrize("event", [
    "landing_viewed", "landing_engaged", "sign_in_opened", "signin_mode_switched", "signup_mode_switched",
])
def test_page_counts_follow_navigation_without_replacing_campaign_landing(
    client: TestClient, caplog: pytest.LogCaptureFixture, event: str,
) -> None:
    client.get("/pricing?utm_source=page-count-test")
    caplog.set_level(logging.INFO, logger="trusted_router.acquisition")
    for path in ("/pricing", "/"):
        client.get(path)
        caplog.clear()
        response = client.post(
            "/analytics/events", json={"event": event},
            headers={"referer": f"http://testserver{path}?private=value#fragment", "user-agent": IPHONE},
        )
        assert response.status_code == 204
        record = next(r for r in caplog.records if r.getMessage() == f"acquisition.{event}")
        assert record.page_path == path
        assert record.device_category == "mobile"
        assert record.landing_path == "/pricing"
        assert record.utm_source == "page-count-test"
        # Browser events reach the worker through Cloud Logging's allowlist.
        cloud_row = json.loads(_ApplicationConsoleFormatter().format(record))
        exported = model.project_event({
            **cloud_row, "_time": "2026-10-10T12:00:00Z",
        }, source="cloud_logging")
        assert exported["page_path"] == path
        assert exported["landing_path"] == "/pricing"
        assert exported["device_category"] == "mobile"


def test_worker_and_app_agree_on_page_scoped_events() -> None:
    assert model.PAGE_SCOPED_EVENTS == {f"acquisition.{name}" for name in PAGE_SCOPED_BROWSER_EVENTS}


@pytest.mark.parametrize("referer", [None, "https://elsewhere.example/pricing"])
def test_page_counts_without_same_site_referer_stay_unknown(
    client: TestClient, caplog: pytest.LogCaptureFixture, referer: str | None,
) -> None:
    client.get("/pricing?utm_source=page-count-test")
    caplog.set_level(logging.INFO, logger="trusted_router.acquisition")
    client.post("/analytics/events", json={"event": "landing_viewed"},
                headers={"referer": referer} if referer else {})
    record = next(r for r in caplog.records if r.getMessage() == "acquisition.landing_viewed")
    assert record.page_path == ""
    exported = model.project_event({
        **record.__dict__, "_time": "2026-10-10T12:00:00Z",
    }, source="cloud_logging")
    assert exported["page_path"] == "(unknown)"


@pytest.mark.parametrize(("path", "expected"), [
    ("/console/api-keys", "(account flow)"),
    ("/docs/private-slug?secret=value", "/docs/*"),
    (None, "(unknown)"),
])
def test_exported_page_counts_use_existing_path_privacy_filters(
    path: str | None, expected: str,
) -> None:
    row = model.project_event({
        "event": "acquisition.landing_viewed", "anonymous_fingerprint": "a" * 64,
        "_time": "2026-10-10T12:00:00Z", "page_path": path,
    }, source="cloud_logging")
    assert "page_path" in model.FIELDS
    assert row["page_path"] == expected


@pytest.mark.parametrize("event", [
    "home.catalog_filter", "home.alias_copied", "home.migration_tab",
    "home.base_url_copied", "home.hero_agent_prompt_copied", "home.agent_prompt_copied",
    "home.code_copied", "home.faq_opened", "home.catalog_row_clicked",
    "home.token_exchange_clicked", "home.newest_model_opened", "home.newest_models_scrolled",
    "home.cta_clicked.hero", "home.cta_clicked.migration", "home.cta_clicked.closing",
    "signin_mode_switched", "signup_mode_switched", "landing_viewed",
])
def test_homepage_events_use_existing_attributed_pipeline(
    client: TestClient, caplog: pytest.LogCaptureFixture, event: str,
) -> None:
    client.get("/?utm_source=homepage-test")
    caplog.set_level(logging.INFO, logger="trusted_router.acquisition")
    assert client.post("/analytics/events", json={"event": event}).status_code == 204
    record = next(item for item in caplog.records if item.getMessage() == f"acquisition.{event}")
    assert record.anonymous_fingerprint
    assert not hasattr(record, "properties")


@pytest.mark.parametrize("extra", [
    {"properties": {"query": "private search"}},
    {"model_id": "private-model"},
    {"elapsed_ms": 10},
])
def test_homepage_events_reject_content_and_onboarding_metadata(
    client: TestClient, extra: dict[str, object],
) -> None:
    response = client.post("/analytics/events", json={"event": "home.cta_clicked.hero", **extra})
    assert response.status_code == 400


@pytest.mark.parametrize("headers", [{"sec-gpc": "1"}, {"dnt": "1"}])
@pytest.mark.parametrize("event", ["home.cta_clicked.hero", "landing_viewed", "landing_engaged"])
def test_homepage_events_respect_privacy_even_with_existing_attribution(
    client: TestClient, caplog: pytest.LogCaptureFixture, headers: dict[str, str], event: str,
) -> None:
    client.get("/?utm_source=homepage-test")
    caplog.set_level(logging.INFO, logger="trusted_router.acquisition")
    response = client.post("/analytics/events", json={"event": event}, headers={
        **headers, "referer": "http://testserver/pricing",
    })
    assert response.status_code == 204
    assert f"acquisition.{event}" not in caplog.text


def test_homepage_events_without_attribution_do_not_create_identifiers(
    client: TestClient, caplog: pytest.LogCaptureFixture,
) -> None:
    client.cookies.clear()
    caplog.set_level(logging.INFO, logger="trusted_router.acquisition")
    response = client.post("/analytics/events", json={"event": "home.cta_clicked.hero"})
    assert response.status_code == 204
    assert "acquisition.home.cta_clicked.hero" not in caplog.text
    assert not response.cookies


def _browser_event_names() -> set[str]:
    names: set[str] = set()
    for script in ("homepage/homepage.js", "dashboard.js", "console.js"):
        source = (STATIC / script).read_text()
        names |= set(
            re.findall(
                r"""(?:track|trackFunnelEvent|postActivationEvent)\(\s*['"]([a-z_.]+)['"]""",
                source,
            )
        )
        names |= set(re.findall(r"""['"](home\.[a-z_.]+)['"]""", source))
    names.discard("home.cta_clicked.")
    return names | {f"home.cta_clicked.{module}" for module in CTA_MODULES}


# Homepage names were missing from the Axiom export list for a week in Oct 2026 and nothing caught it.
def test_browser_event_names_are_accepted_and_exported() -> None:
    accepted = set(typing.get_args(MarketingEventRequest.model_fields["event"].annotation))
    sent = _browser_event_names()
    assert sent, "no event names found in the browser scripts"
    assert sent <= accepted, sent - accepted
    exported = {name.removeprefix("acquisition.") for name in model.BROWSER_EVENTS}
    assert accepted <= exported, accepted - exported


def test_page_clicks_log_labels_and_export_page_names(
    client: TestClient, caplog: pytest.LogCaptureFixture,
) -> None:
    client.get("/compare/openrouter?utm_source=click-test")
    caplog.set_level(logging.INFO, logger="trusted_router.acquisition")
    headers = {"referer": "http://testserver/compare/models/a/vs/b?q=private", "user-agent": IPHONE}
    clicks = [
        ({"section": "header", "kind": "sign_in"}, {}),
        ({"section": "site_menu", "kind": "sign_in_returning"}, {}),
        ({"section": "body", "kind": "link", "destination_path": "/models/z-ai/glm-5.3"}, {"destination_path": "/models/*"}),
        ({"section": "footer", "kind": "link", "destination_path": "/console/workspaces/ws_123"},
         {"destination_path": "(account flow)"}),
        ({"section": "body", "kind": "link", "destination_path": "/api/reference"}, {"destination_path": "/api/reference"}),
        ({"section": "site_menu", "kind": "outside_link", "destination_host": "GitHub.com"},
         {"destination_host": "github.com"}),
        ({"section": "body", "kind": "sign_in", "element": "closing"}, {"click_element": "closing"}),
    ]
    for click, expected in clicks:
        caplog.clear()
        response = client.post("/analytics/events", json={"event": "page.clicked", "click": click}, headers=headers)
        assert response.status_code == 204
        record = next(r for r in caplog.records if r.getMessage() == "acquisition.page.clicked")
        assert record.page_path == "/compare/models/a/vs/b"
        assert "ws_123" not in caplog.text
        cloud_row = json.loads(_ApplicationConsoleFormatter().format(record))
        exported = model.project_event({**cloud_row, "_time": "2026-12-01T12:00:00Z"}, source="cloud_logging")
        assert exported["page_path"] == "/compare/models/*"
        assert exported["device_category"] == "mobile"
        assert (exported["click_section"], exported["click_kind"]) == (click["section"], click["kind"])
        for field, value in expected.items():
            assert exported[field] == value


@pytest.mark.parametrize("body", [
    {"event": "page.clicked"},
    {"event": "landing_viewed", "click": {"section": "body", "kind": "button"}},
    {"event": "page.clicked", "click": {"section": "sidebar", "kind": "button"}},
    {"event": "page.clicked", "click": {"section": "body", "kind": "button", "destination_path": "/pricing"}},
    {"event": "page.clicked", "click": {"section": "body", "kind": "link", "destination_path": "/x?email=a@b.c"}},
    {"event": "page.clicked", "click": {"section": "body", "kind": "outside_link", "destination_host": "a.b/c"}},
    {"event": "page.clicked", "click": {"section": "body", "kind": "link", "label": "Start building"}},
    {"event": "page.clicked", "click": {"section": "body", "kind": "button", "element": "sidebar"}},
])
def test_page_click_requests_reject_anything_but_fixed_labels(client: TestClient, body: dict[str, object]) -> None:
    assert client.post("/analytics/events", json=body).status_code == 400


def test_click_element_names_match_in_the_page_script_the_api_and_the_exporter(client: TestClient) -> None:
    accepted = set(typing.get_args(typing.get_args(PageClickDetails.model_fields["element"].annotation)[0]))
    script = (STATIC.parents[2] / "frontend/src/dashboard.ts").read_text()
    sent = set(re.findall(r'"([a-z_]+)"', script.split("CLICK_ELEMENTS: readonly ClickElement[] = [")[1].split("]")[0]))
    html = client.get("/models/deepseek/deepseek-v4.1-flash").text
    marked = set(re.findall(r'data-track-element="([^"]+)"', html))
    assert accepted == sent == marked == model.CLICK_ELEMENTS
