"""The homepage's night skyline hero: its half of visitors, and what it says about each model."""
from __future__ import annotations

import hashlib
import json
import re
from types import SimpleNamespace

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from trusted_router import dashboard, homepage, homepage_skyline
from trusted_router.catalog_data import (
    PRIVACY_TIER_CONFIDENTIAL,
    PRIVACY_TIER_TRUSTED,
    PRIVACY_TIER_ZERO_RETENTION,
)
from trusted_router.config import Settings
from trusted_router.homepage import newest_models_shown
from trusted_router.homepage_skyline import SKYLINE_MODELS, skyline_hero_shown, skyline_model_ids
from trusted_router.routes.catalog import _current_catalog_payload

STREET = [
    {"name": "One </script>", "lab": "DeepSeek", "level": 3, "rows": [{"level": 3, "provider": "Host", "price": "$1.00"}]},
]
ALTERED = homepage_skyline._ALTERED_MODEL
HEADLINE = "Every AI model. Secure by design."


@pytest.fixture
def routes(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[SimpleNamespace]]:
    """Made-up models, so a change to the real catalog cannot fail these tests."""
    names = {"lab/a": "Lab: Model A", "host/a-copy": "model-a", "lab/b": "Lab: Model B ", "lab/none": "None"}
    routes: dict[str, list[SimpleNamespace]] = {model_id: [] for model_id in names}
    tiers = {3: PRIVACY_TIER_TRUSTED, 2: PRIVACY_TIER_CONFIDENTIAL, 1: PRIVACY_TIER_ZERO_RETENTION}
    monkeypatch.setattr(homepage_skyline, "MODELS", {key: SimpleNamespace(name=name) for key, name in names.items()})
    monkeypatch.setattr(homepage_skyline, "SKYLINE_MODELS", {"Lab": ("lab", "a b none gone")})
    monkeypatch.setattr(homepage_skyline, "endpoints_for_model", lambda model_id: routes[model_id])
    monkeypatch.setattr(homepage_skyline, "listing_provider", lambda endpoint: endpoint.provider)
    monkeypatch.setattr(
        homepage_skyline, "endpoint_meets_privacy_requirement",
        lambda endpoint, tier: any(tiers[level] == tier for level in range(1, endpoint.level + 1)),
    )
    return routes


def _route(provider: str, level: int, price: int, usage_type: str = "Credits") -> SimpleNamespace:
    return SimpleNamespace(
        provider=provider, model_id="lab/a", level=level, usage_type=usage_type,
        prompt_price_microdollars_per_million_tokens=price,
    )


def test_a_model_shows_its_strongest_route_across_every_id_it_is_listed_under(
    routes: dict[str, list[SimpleNamespace]],
) -> None:
    routes["lab/a"] = [_route("Cheap", 0, 100_000), _route("Mid", 1, 300_000), _route("Mid", 1, 200_000), _route("Own key", 3, 1, "BYOK")]
    routes["host/a-copy"] = [_route("Sealed", 2, 900_000), _route("Reviewed", 3, 1_500_000)]
    routes["lab/b"] = [_route("Cheap", 0, 0)]
    first, second = homepage_skyline._build(routes)
    assert (first["name"], first["lab"], first["level"]) == ("Model A", "Lab", 3)
    assert first["rows"] == [
        {"level": 3, "provider": "Reviewed", "price": "$1.50"},
        {"level": 2, "provider": "Sealed", "price": "$0.90"},
        {"level": 1, "providers": 1, "price": "$0.20"},
        {"level": 0, "providers": 1, "price": "$0.10"},
    ]
    # An unknown price is left out, not shown as free. Models with no route have no window.
    assert (second["name"], second["rows"]) == ("Model B", [{"level": 0, "providers": 1, "price": ""}])


def test_live_levels_match_the_models_page() -> None:
    """The hero must never disagree with /models about how private a model can be."""
    public_ids = {shape["id"] for shape in _current_catalog_payload().shapes}
    ranks = ["open", "zdr", "confidential", "trusted"]
    levels = {model["name"]: model["level"] for model in homepage_skyline.skyline_models()}
    assert levels
    best: dict[str, int] = {}
    variants: dict[str, int] = {}
    for model_id in public_ids:
        model = homepage_skyline.MODELS.get(model_id)
        view = dashboard._model_view(model, test_mode=True) if model else {}
        if view.get("prepaid") and not view["is_meta"]:
            level = ranks.index(str(dashboard._catalog_row_facts(view)["privacy_level"]))
            if name := homepage_skyline._VARIANT_NAMES.get(model_id):
                variants[name] = level
            elif not ALTERED.search(model_id):
                key = homepage_skyline._same_name_key(model.name)
                best[key] = max(best.get(key, 0), level)
    # The label is the cleaned name; the grouping uses the raw one.
    shown = {
        homepage_skyline._display_name(str(dashboard._model_view(model)["name"])): model.name
        for _, model_id in skyline_model_ids()
        if model_id not in homepage_skyline._VARIANT_NAMES and (model := homepage_skyline.MODELS.get(model_id))
    }
    assert levels == {
        **{name: best[homepage_skyline._same_name_key(shown[name])] for name in levels.keys() - variants.keys()},
        **variants,
    }


def test_a_seller_label_never_splits_a_model_from_its_other_hosts(
    routes: dict[str, list[SimpleNamespace]],
) -> None:
    homepage_skyline.MODELS["regolo/model-a"] = SimpleNamespace(name="model-a")
    routes["lab/a"] = [_route("Cheap", 0, 100_000)]
    routes["regolo/model-a"] = [_route("Regolo", 1, 200_000)]
    model = homepage_skyline._build(routes)[0]
    assert (model["name"], [row["level"] for row in model["rows"]]) == ("Model A", [1, 0])


def test_variants_with_a_shared_catalog_name_use_their_own_routes(
    routes: dict[str, list[SimpleNamespace]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    variants = {"host/a-uncensored": "Model A Uncensored", "host/a-abliterated": "Model A Abliterated"}
    monkeypatch.setattr(homepage_skyline, "_VARIANT_NAMES", variants)
    monkeypatch.setattr(homepage_skyline, "SKYLINE_MODELS", {"Lab": ("lab", "a host/a-uncensored host/a-abliterated")})
    for model_id in variants:
        homepage_skyline.MODELS[model_id] = SimpleNamespace(name="Lab: Model A")
    homepage_skyline.MODELS["host/unpicked-uncensored"] = SimpleNamespace(name="Lab: Model A")
    routes["lab/a"] = [_route("Cheap", 0, 100_000)]
    routes["host/a-uncensored"] = [_route("Uncensored host", 3, 200_000)]
    routes["host/a-abliterated"] = [_route("Abliterated host", 2, 300_000)]
    routes["host/unpicked-uncensored"] = [_route("Unpicked host", 3, 1)]
    assert [(model["name"], model.get("checkpoint_publisher"), model["rows"]) for model in homepage_skyline._build(routes)] == [
        ("Model A", None, [{"level": 0, "providers": 1, "price": "$0.10"}]),
        ("Model A Uncensored", "host", [{"level": 3, "provider": "Uncensored host", "price": "$0.20"}]),
        ("Model A Abliterated", "host", [{"level": 2, "provider": "Abliterated host", "price": "$0.30"}]),
    ]
    assert [model["name"] for model in homepage_skyline._build(["lab/a", "host/a-uncensored"])] == [
        "Model A", "Model A Uncensored",
    ]


def test_picks_are_unique_and_modified_picks_have_distinct_labels() -> None:
    ids = [model_id for _, model_id in skyline_model_ids()]
    assert len(ids) == len(set(ids))
    assert {model_id for model_id in ids if ALTERED.search(model_id)} == homepage_skyline._VARIANT_NAMES.keys()
    names = homepage_skyline._VARIANT_NAMES.values()
    assert len(set(names)) == len(names)


def test_every_lab_has_a_place_on_the_street() -> None:
    script = (homepage._ROOT / "static/homepage/skyline.js").read_text()
    # A lab missing from any of these lists would silently have no building.
    named = {homepage_skyline.OTHER_LABS}
    for start in ("const KEEP = [", "  left: [", "  center: ["):
        listed = script.split(start, 1)[1].split("]", 1)[0].replace("OTHER_LABS", f'"{homepage_skyline.OTHER_LABS}"')
        assert set(re.findall(r'"([^"]+)"', listed)) | named == set(SKYLINE_MODELS), start


def test_a_catalog_too_thin_for_a_skyline_keeps_the_current_hero(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(_revision: object) -> None:
        raise RuntimeError("catalog")

    monkeypatch.setattr(homepage_skyline, "_cached", broken)
    assert homepage_skyline.skyline_models() == ()
    monkeypatch.setattr(homepage_skyline, "_cached", lambda _revision: tuple(STREET))
    assert homepage_skyline.skyline_models() == ()
    page = dashboard.dashboard_html(Settings(environment="test", storage_backend="memory"), show_skyline=True)
    assert "Encrypt all your<br>" in page and 'id="skyline"' not in page


def test_the_skyline_swaps_the_hero_and_nothing_a_search_engine_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(homepage, "skyline_models", lambda: STREET)
    settings = Settings(environment="test", storage_backend="memory")
    current = BeautifulSoup(dashboard.dashboard_html(settings), "html.parser")
    page = BeautifulSoup(dashboard.dashboard_html(settings, show_skyline=True), "html.parser")
    hero = page.select_one("#top")
    assert hero is not None and hero.h1.get_text() == HEADLINE
    assert hero.select_one(".sub .sky-wide").get_text().startswith("1,000+ models through one OpenAI-compatible API. ")
    assert hero.select_one(".sub .sky-phone").get_text() == (
        "1,000+ models through one OpenAI-compatible API, with end-to-end encrypted routes for sensitive work."
    )
    assert json.loads(hero.select_one("#skyline-data").string) == STREET
    assert [button.get_text() for button in hero.select(".sky-filter button")] == ["All models", "ZDR", "Confidential", "Trusted"]
    assert "Free" not in hero.get_text() and not hero.select("[data-search-model]")
    # The main buttons are the ones being compared, so they stay the same.
    assert [str(tag) for tag in hero.select(".cta > .button")] == [str(tag) for tag in current.select("#top .cta > .button")]
    assert not current.select(".skyline, #skyline, [href*='skyline'], [src*='skyline']")
    assert page.title == current.title
    assert [str(tag) for tag in page.select("meta")] == [str(tag) for tag in current.select("meta")]


def test_the_previous_theme_has_no_skyline(previous_theme: None) -> None:
    page = dashboard.dashboard_html(Settings(environment="test", storage_backend="memory"), show_skyline=True)
    assert 'id="skyline"' not in page


def test_the_split_is_even_and_independent_of_the_newest_models_split() -> None:
    cells = dict.fromkeys([(True, True), (True, False), (False, True), (False, False)], 0)
    for visitor in range(4000):
        fingerprint = hashlib.sha256(str(visitor).encode()).hexdigest()
        cells[skyline_hero_shown(fingerprint), newest_models_shown(fingerprint)] += 1
    assert all(900 < count < 1100 for count in cells.values()), cells
    assert not skyline_hero_shown(None)


def test_tracked_visitors_keep_their_half_and_untracked_ones_keep_the_current_hero(
    client: TestClient, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(homepage, "skyline_models", lambda: STREET)
    caplog.set_level("INFO")
    seen = set()
    for _ in range(40):
        client.cookies.clear()
        shown = 'id="skyline"' in client.get("/").text
        # Analysis splits visitors on the logged fingerprint, so it must agree with the page.
        caplog.clear()
        client.post("/analytics/events", json={"event": "landing_viewed"}, headers={"Referer": "http://testserver/"})
        record = next(r for r in caplog.records if r.getMessage() == "acquisition.landing_viewed")
        assert skyline_hero_shown(record.anonymous_fingerprint) is shown
        assert ('id="skyline"' in client.get("/").text) is shown, "same half on the next visit"
        assert ('id="skyline"' in client.get("/", headers={"Host": "uptimerouter.com"}).text) is shown
        assert 'id="skyline"' in client.get("/?show=skyline").text
        seen.add(shown)
    assert seen == {True, False}
    client.cookies.clear()
    assert 'id="skyline"' not in client.get("/", headers={"Sec-GPC": "1"}).text
