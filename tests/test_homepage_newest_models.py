"""The homepage's "Newest models" row: chosen by people, filled in from the live catalog."""
from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from trusted_router import dashboard, homepage
from trusted_router.config import Settings
from trusted_router.homepage import NEWEST_MODEL_DAYS, NEWEST_MODELS, NewModelCard, _newest_models

TODAY = date(2026, 12, 24)
# Made-up models, so a change to the real catalog cannot fail these tests.
IDS = ("lab/zero", "lab/one", "lab/two", "lab/three")


@pytest.fixture
def views(monkeypatch: pytest.MonkeyPatch) -> dict[str, dict[str, object]]:
    """Fixed catalog facts per model; a test edits them before rendering."""
    rows: dict[str, dict[str, object]] = {
        model_id: {
            "id": model_id, "name": f"Lab: Model {index}", "detail_href": f"/models/{model_id}", "prepaid": True,
            "prompt_price_sort": 1_500_000 + index, "completion_price_sort": 2_000_000, "prompt_price": "$1.5/1M",
            "zdr_available": False, "e2e_available": False,
        }
        for index, model_id in enumerate(IDS)
    }
    monkeypatch.setattr(homepage, "MODELS", {model_id: SimpleNamespace(id=model_id) for model_id in IDS})
    monkeypatch.setattr(dashboard, "_model_view", lambda model, *, test_mode=False: rows[model.id])
    monkeypatch.setattr(homepage, "NEWEST_MODELS", tuple(
        NewModelCard(TODAY - timedelta(days=index), f"Copy {index}.", model_id) for index, model_id in enumerate(IDS)
    ))
    return rows


def test_cards_read_name_price_and_privacy_from_the_catalog(views: dict[str, dict[str, object]]) -> None:
    views[IDS[0]].update(prompt_price_sort=52_700, prompt_price="$0.05 to $0.3/1M", zdr_available=True, e2e_available=True)
    views[IDS[1]].update(prompt_price_sort=0, completion_price_sort=0)
    views[IDS[2]].update(zdr_available=True, prompt_price_sort=0, completion_price_sort=None)
    views[IDS[3]].update(zdr_available=True, e2e_available=True, trusted_available=True)
    cards = _newest_models(set(IDS), TODAY)
    assert [card["links"][0]["name"] for card in cards] == ["Model 0", "Model 1", "Model 2", "Model 3"]
    assert (cards[0]["price"], cards[0]["price_from"], cards[0]["free"]) == ("$0.053", True, False)
    assert cards[1]["free"] and not cards[2]["free"]
    # Trusted includes Verified; zero retention alone does not.
    assert [card["verified"] for card in cards] == [True, False, False, True]


def test_two_models_share_a_card_at_the_lower_price(
    views: dict[str, dict[str, object]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    views[IDS[3]].update(prompt_price_sort=500_000, zdr_available=True, e2e_available=True)
    first, second, third = homepage.NEWEST_MODELS[:3]
    monkeypatch.setattr(homepage, "NEWEST_MODELS", (replace(first, sibling=(IDS[3], "Mini")), second, third))
    card = _newest_models(set(IDS), TODAY)[0]
    assert [link["name"] for link in card["links"]] == ["Model 0", "Mini"]
    assert (card["price"], card["price_from"]) == ("$0.50", True)
    assert not card["verified"], "the badge covers every model on the card"
    # On its own, the second model needs its full name.
    card = _newest_models(set(IDS) - {IDS[0]}, TODAY)[0]
    assert [link["name"] for link in card["links"]] == ["Model 3"]


def test_delisted_uncallable_and_old_models_leave_then_the_section_goes(views: dict[str, dict[str, object]]) -> None:
    assert len(_newest_models(set(IDS), TODAY)) == 4
    assert len(_newest_models(set(IDS) - {IDS[0]}, TODAY)) == 3
    # The oldest card is three days older than the first.
    assert len(_newest_models(set(IDS), TODAY + timedelta(days=NEWEST_MODEL_DAYS - 2))) == 3
    assert _newest_models(set(IDS), TODAY + timedelta(days=NEWEST_MODEL_DAYS - 1)) == []
    views[IDS[1]]["prepaid"] = False
    assert len(_newest_models(set(IDS), TODAY)) == 3
    # Image models and routing aliases have no token price; one must not break the homepage.
    views[IDS[2]]["prompt_price_sort"] = None
    assert _newest_models(set(IDS), TODAY) == []


def test_section_renders_above_the_catalog_or_not_at_all(monkeypatch: pytest.MonkeyPatch) -> None:
    card = {"links": [{"name": "One", "href": "/models/a/one"}, {"name": "Two", "href": "/models/a/two"}],
            "blurb": "Copy.", "icon": "/static/homepage/mark.svg", "price": "$1.00", "price_from": True,
            "free": False, "verified": True}
    settings = Settings(environment="test", storage_backend="memory")
    monkeypatch.setattr(homepage, "_newest_models", lambda *_: [card, {**card, "free": True, "verified": False}])
    monkeypatch.setitem(homepage.PRIVACY_TIER_LABELS, homepage.PRIVACY_TIER_CONFIDENTIAL, "Renamed level")
    page = BeautifulSoup(dashboard.dashboard_html(settings), "html.parser")
    section = page.select_one("#newest-models")
    assert section is not None and section.find_next_sibling("section")["id"] == "models"
    paid, free = section.select("li")
    assert paid.h3.get_text() == "One and Two"
    assert [link["href"] for link in paid.select("[data-newest-model]")] == ["/models/a/one", "/models/a/two"]
    assert paid.select_one(".trn-price").get_text() == "from $1.00 in / 1M"
    assert paid.select_one(".trn-badge").get_text() == "Renamed level"
    assert free.select_one(".trn-price").get_text() == "Free" and free.select_one(".trn-badge") is None

    monkeypatch.setattr(homepage, "_newest_models", lambda *_: [])
    assert 'id="newest-models"' not in dashboard.dashboard_html(settings)


def test_every_pick_has_a_logo_and_a_finished_line_of_copy() -> None:
    # Checks our own list, not the listing: a provider delisting must not fail this test.
    for card in NEWEST_MODELS:
        icon = homepage.publisher_icons().get(card.model_id.split("/")[0]) or homepage.provider_logo_url(card.logo)
        assert Path("src/trusted_router" + icon).is_file(), card.model_id
        assert not icon.endswith("favicon.svg"), card.model_id
        assert card.blurb.endswith("."), card.model_id


def test_half_of_tracked_visitors_see_the_section_and_keep_their_half(
    client: TestClient, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    card = {"links": [{"name": "One", "href": "/models/a/one"}], "blurb": "Copy.", "icon": "/static/homepage/mark.svg",
            "price": "$1.00", "price_from": False, "free": False, "verified": False}
    monkeypatch.setattr(homepage, "_newest_models", lambda *_: [card])
    caplog.set_level("INFO")
    seen = set()
    for _ in range(40):
        client.cookies.clear()
        shown = 'id="newest-models"' in client.get("/").text
        # Analysis splits visitors on the logged fingerprint, so it must agree with the page.
        caplog.clear()
        client.post("/analytics/events", json={"event": "landing_viewed"}, headers={"Referer": "http://testserver/"})
        record = next(r for r in caplog.records if r.getMessage() == "acquisition.landing_viewed")
        assert homepage.newest_models_shown(record.anonymous_fingerprint) is shown
        assert ('id="newest-models"' in client.get("/").text) is shown, "same half on the next visit"
        assert ('id="newest-models"' in client.get("/", headers={"Host": "uptimerouter.com"}).text) is shown
        assert 'id="newest-models"' in client.get("/?show=newest-models").text
        seen.add(shown)
    assert seen == {True, False}
    client.cookies.clear()
    assert 'id="newest-models"' in client.get("/", headers={"Sec-GPC": "1"}).text
