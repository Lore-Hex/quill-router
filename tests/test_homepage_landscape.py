from __future__ import annotations

import json
import re
from dataclasses import replace
from pathlib import Path

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from trusted_router import dashboard
from trusted_router.catalog import MODELS, Model
from trusted_router.config import Settings
from trusted_router.homepage import (
    HERO_MODELS,
    _hero_model_name,
    _hero_models,
    _pricing_comparison,
    homepage_context,
    publisher_icons,
)


def test_homepage_is_the_landscape_page_for_every_brand() -> None:
    # No setting chooses the page: the default Settings serve the landscape
    # homepage, and alternate brands get the same page under their own name.
    settings = Settings(environment="test", storage_backend="memory")
    assert 'class="hero-promises"' in dashboard.dashboard_html(settings)
    alternate = dashboard.dashboard_html(settings, brand_name="UptimeRouter")
    assert 'class="hero-promises"' in alternate
    assert 'property="og:site_name" content="UptimeRouter"' in alternate
    assert "<title>UptimeRouter: Encrypt all your AI chats</title>" in alternate
    assert "600+ AI Models at your fingertips" not in alternate


def test_landscape_root_integrates_catalog_assets_csp_and_signin(client: TestClient) -> None:
    response = client.get("/")
    assert response.status_code == 200
    page = BeautifulSoup(response.text, "html.parser")
    for section in ("top", "request", "models", "migrate", "verify", "press", "pricing", "customers", "faq"):
        assert page.select_one(f"section#{section}")
    order = [section["id"] for section in page.select("section[id]")]
    assert order.index("verify") < order.index("press") < order.index("pricing")
    for section in page.select("section[id]"):
        heading = section.select_one("h1, h2")
        assert heading is not None and heading.get_text(strip=True), section["id"]
    # The verification section links to its live evidence. The production
    # smoke test checks the same links on the deployed homepage.
    verify_links = {anchor["href"] for anchor in page.select("section#verify a[href]")}
    assert {"/trust", "/status"} <= verify_links
    # Disclosures render open so no-JS and desktop readers see their content;
    # site-chrome.js collapses them on small screens.
    disclosures = page.select("[data-mobile-disclosure]")
    assert disclosures
    assert all(item.name == "details" and item.has_attr("open") for item in disclosures)
    assert page.select_one("#signinModal")
    assert page.select_one('a[href="/console/api-keys"]')
    assert page.select_one('a[href="/models"]')
    for script in page.select("script:not([src])"):
        assert script.get("nonce")
    runtime = json.loads(page.select_one("#homepage-data").string)
    assert "catalog" not in runtime  # no fixture prices in the browser payload
    assert runtime["catalog_total"] == len(client.get("/v1/models/picker").json()["data"])
    # The request diagram is a captured receipt: an ordered path whose every
    # node is named, headed by the model id it was captured with. (Not checked
    # against the live catalog: a provider delisting must not fail this test.)
    receipt = page.select_one("#request figure.request-receipt")
    assert receipt is not None
    nodes = receipt.select("ol > li")
    assert nodes and all(node.select_one("h3").get_text(strip=True) for node in nodes)
    receipt_model = receipt.select("figcaption span")[-1].get_text(strip=True)
    assert re.fullmatch(r"[a-z0-9-]+/[a-z0-9.:-]+", receipt_model), receipt_model
    assert not page.select_one("#request details")
    # The homepage never claims live system health; /status does.
    assert "All systems operational" not in page.get_text()
    for image in page.select("img[src^='/static/homepage/']"):
        assert client.get(image["src"]).status_code == 200


def test_catalog_prices_and_privacy_follow_application_view(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = dashboard._model_view

    def changed(model: Model, *, test_mode: bool = False) -> dict[str, object]:
        result = original(model, test_mode=test_mode)
        if model.id == "z-ai/glm-5.3":
            result.update(prompt_price_sort=1234567, prompt_price="$1.234567/1M",
                          zdr_available=False, e2e_available=False, provider_count=7)
        return result

    monkeypatch.setattr(dashboard, "_model_view", changed)
    result = homepage_context("https://example.test/v1")
    row = next(row for row in result["homepage_catalog"]["lists"]["all"]
               if row["id"] == "z-ai/glm-5.3")
    assert row["input_price"] == "$1.234567"
    assert row["provider_count"] == 7
    assert row["route_labels"] == []
    for key in ("z", "c"):
        assert all(row["id"] != "z-ai/glm-5.3"
                   for row in result["homepage_catalog"]["lists"][key])
    assert result["homepage_data"]["migration"]["base_url"] == "https://example.test/v1"


# The offer is live until Fortanix's 2026-11-27 suspension (tests/fortanix_live.py).
@pytest.mark.usefixtures("fortanix_route_live")
def test_homepage_banner_shows_the_live_glm_offer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("trusted_router.fortanix_launch._offer_window_open", lambda: True)
    settings = Settings(environment="test", storage_backend="memory")
    page = BeautifulSoup(dashboard.dashboard_html(settings), "html.parser")
    banner = page.select_one("main > a[data-glm-offer-banner]")
    assert banner is not None
    assert page.select_one("[data-token-exchange-banner]") is None
    assert banner["href"] == "/models/fortanix/glm-5.3-flash"
    assert "GLM 5.3 Flash" in banner.get_text()
    assert "is basically free" in banner.get_text()
    assert "1¢ per million tokens" in banner.get_text()
    assert "Ends Nov 27, 2026" in banner.get_text()
    assert banner.find_next_sibling("section")["id"] == "top"


def test_no_banner_when_no_offer_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    # The header and footer say "from NY Token Exchange", so the homepage no longer
    # carries a separate exchange banner between offers.
    monkeypatch.setitem(dashboard._env().globals, "launch_offer_facts", lambda: None)
    settings = Settings(environment="test", storage_backend="memory")
    page = BeautifulSoup(dashboard.dashboard_html(settings), "html.parser")
    assert page.select_one(".exchange-banner") is None
    assert page.select_one("main > section")["id"] == "top"


def test_homepage_catalog_matches_model_directory() -> None:
    result = homepage_context("https://api.trustedrouter.com/v1")
    for key, rows in result["homepage_catalog"]["lists"].items():
        for row in rows:
            view = dashboard._model_view(MODELS[row["id"]], test_mode=True)
            assert row["provider_count"] == view["provider_count"]
            assert ("ZDR" in row["route_labels"]) == view["zdr_available"]
            assert ("E2EE" in row["route_labels"]) == view["e2e_available"]
            if key == "z":
                assert view["zdr_available"]
            if key == "c":
                assert view["e2e_available"]
    # The model search lives in the shared header script, which the homepage loads.
    shell = Path("src/trusted_router/templates/homepage/index.html").read_text()
    assert 'src="/static/site-chrome.js' in shell
    script = Path("src/trusted_router/static/site-chrome.js").read_text()
    assert 'fetch("/v1/models/picker"' in script
    assert "AbortSignal.timeout" in script


def _hero_page() -> BeautifulSoup:
    settings = Settings(environment="test", storage_backend="memory")
    return BeautifulSoup(dashboard.dashboard_html(settings), "html.parser")


def test_hero_strip_shows_catalog_names_and_repeats_them_hidden(monkeypatch: pytest.MonkeyPatch) -> None:
    model_id = homepage_context("https://example.test/v1")["hero_models"][0]["id"]
    monkeypatch.setitem(MODELS, model_id, replace(MODELS[model_id], name="Some Lab: Renamed 9"))
    first, second = _hero_page().select(".labtrack > .labgroup")
    buttons = first.select("button[data-search-model]")
    assert buttons[0]["data-search-model"] == model_id
    assert buttons[0].get_text(strip=True) == "Renamed 9"
    assert all(button.img["alt"] for button in buttons)
    # The second group only makes the scroll loop: same models, out of the tab order.
    repeats = second.select("button")
    assert [b["data-search-model"] for b in repeats] == [b["data-search-model"] for b in buttons]
    assert second["aria-hidden"] == "true" and all(b["tabindex"] == "-1" for b in repeats)
    assert not first.has_attr("aria-hidden") and not any(b.has_attr("tabindex") for b in buttons)


@pytest.mark.parametrize(
    ("catalog_name", "shown"),
    [("Lab: Model 5.2", "Model 5.2"), ("Model V4 Pro 0813", "Model V4 Pro"), ("Lab: Model: Max", "Model: Max")],
)
def test_hero_model_name(catalog_name: str, shown: str) -> None:
    assert _hero_model_name(catalog_name) == shown


def test_hero_strip_drops_unlisted_models(monkeypatch: pytest.MonkeyPatch) -> None:
    public = {row["id"] for row in _hero_models(set(MODELS))}
    delisted = next(iter(public))
    assert {row["id"] for row in _hero_models(public - {delisted})} == public - {delisted}
    assert _hero_models(set()) == []
    monkeypatch.setattr("trusted_router.homepage.HERO_MODELS", ())
    assert _hero_page().select_one(".labs") is None


def test_every_hero_publisher_has_a_name_and_logo() -> None:
    # Checks the publishers, not the listing: a provider delisting must not fail this test.
    for model_id in HERO_MODELS:
        publisher = model_id.split("/")[0]
        assert publisher in publisher_icons(), model_id
        assert publisher in dashboard._BRAND_DISPLAY_NAMES, model_id


@pytest.mark.parametrize(
    ("prices", "low", "high", "ratio"),
    [([1_000_000, 3_000_000], "$1", "$3", "3.0"),
     ([0, 2_000_000], "$0", "$2", None),
     ([1_000_000, 1_000_000], "$1", "$1", None)],
)
def test_pricing_comparison_uses_current_credits_routes(
    monkeypatch: pytest.MonkeyPatch, prices: list[int], low: str, high: str,
    ratio: str | None,
) -> None:
    model_id = "z-ai/glm-5.3-flash"
    original = dashboard.endpoints_for_model(model_id)[0]
    routes = [replace(original, usage_type="Credits",
                      prompt_price_microdollars_per_million_tokens=price) for price in prices]
    # The parallel BYOK record must not create a fictitious free route.
    routes.append(replace(original, usage_type="BYOK",
                          prompt_price_microdollars_per_million_tokens=0))
    monkeypatch.setattr(dashboard, "endpoints_for_model", lambda _: routes)
    result = _pricing_comparison({model_id})
    assert result is not None
    assert (result["low"], result["high"], result["ratio"]) == (low, high, ratio)
    assert result["has_range"] == (low != high)
    assert result["href"] == f"/models/{model_id}"


def test_pricing_comparison_does_not_reuse_a_removed_model_or_missing_prices(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert _pricing_comparison(set()) is None
    monkeypatch.setattr(dashboard, "endpoints_for_model", lambda _: [])
    assert _pricing_comparison({"z-ai/glm-5.3-flash"}) is None


def test_homepage_social_card_is_fetchable_for_every_brand(
    client: TestClient, previous_theme: None
) -> None:
    page = BeautifulSoup(client.get("/").text, "html.parser")
    url = page.select_one('meta[property="og:image"]')["content"]
    assert url.startswith("https://")
    assert url.endswith("/static/homepage/social-card-v2.jpg")
    assert page.select_one('meta[name="twitter:image"]')["content"] == url
    assert page.select_one('meta[property="og:image:width"]')["content"] == "1200"
    assert page.select_one('meta[property="og:image:height"]')["content"] == "630"
    headline = page.select_one("#top h1").get_text(" ", strip=True)
    description = page.select_one("#top .sub").get_text(" ", strip=True)
    assert page.select_one('meta[property="og:title"]')["content"] == f"TrustedRouter: {headline}"
    assert page.select_one('meta[property="og:description"]')["content"] == description
    image_alt = f"TrustedRouter — {headline}. A river winds through a mountain valley."
    assert page.select_one('meta[property="og:image:alt"]')["content"] == image_alt
    assert page.select_one('meta[name="twitter:image:alt"]')["content"] == image_alt
    image = client.get("/static/homepage/social-card-v2.jpg")
    assert image.status_code == 200
    assert image.headers["content-type"].startswith("image/jpeg")
    assert image.content.startswith(b"\xff\xd8\xff")
    alternate = BeautifulSoup(
        dashboard.dashboard_html(client.app.state.settings, brand_name="UptimeRouter"), "html.parser",
    )
    assert alternate.select_one('meta[property="og:image"]')["content"] == url
    assert alternate.select_one('meta[property="og:site_name"]')["content"] == "UptimeRouter"


@pytest.mark.parametrize("google,github", [(False, False), (True, False), (False, True), (True, True)])
def test_signin_dialog_offers_exactly_the_configured_providers(google: bool, github: bool) -> None:
    settings = Settings(
        environment="test", storage_backend="memory",
        google_client_id="test-google" if google else "",
        google_client_secret="test-only" if google else "",
        github_client_id="test-github" if github else "",
        github_client_secret="test-only" if github else "",
    )
    page = BeautifulSoup(dashboard.dashboard_html(settings), "html.parser")
    options = [(button.get_text(" ", strip=True), button.get("href"), button.get("data-action"))
               for button in page.select("#signinModal .signin-providers .signin-btn")]
    assert len(options) == 1 + int(google) + int(github)
    assert any("MetaMask" in label for label, _, _ in options)
    assert any(href == "/auth/google/login" for _, href, _ in options) == google
    assert any(href == "/auth/github/login" for _, href, _ in options) == github
