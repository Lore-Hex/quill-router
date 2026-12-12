"""HTML rendering and structure tests for the Pool provider portal pages."""

from __future__ import annotations

import csv
import io
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from tests.pool_fakes import FakeExchange, make_seller_day, make_seller_fill
from trusted_router import pool_portal
from trusted_router.catalog_data import Provider
from trusted_router.catalog_registry import PROVIDERS
from trusted_router.config import Settings, parse_auction_allowed_workspaces
from trusted_router.main import create_app
from trusted_router.routes import provider_portal as provider_portal_routes
from trusted_router.storage import STORE, InMemoryStore
from trusted_router.storage_models import AuthSession, ProviderAccessGrant, User, Workspace
from trusted_router.token_auction import offerable
from trusted_router.token_auction.lifecycle import OFFER_PAUSED_FOR_ERRORS
from trusted_router.token_auction.offerable import OfferablePair
from trusted_router.token_auction.views import ViewUnavailable

# Portal behaviour, not grade data: see FROZEN_POOL_GRADES in tests/conftest.py.
pytestmark = pytest.mark.usefixtures("frozen_pool_grades")


def _make_client(*, auction_enabled: bool = True, **overrides: object) -> TestClient:
    extra: dict[str, object] = {}
    if auction_enabled and "auction_database_url" not in overrides:
        extra["auction_database_url"] = "postgresql://auction:pw@127.0.0.1:1/auction"
    overrides.setdefault("auction_selling_providers", "chutes,tinfoil,privatemode")
    settings = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=auction_enabled,
        rate_limit_enabled=False,
        **extra,
        **overrides,
    )
    app = create_app(settings, configure_store_arg=False, init_observability=False)
    return TestClient(app, raise_server_exceptions=False)


def _login(client: TestClient, email: str = "provider@chutes.example") -> tuple[User, AuthSession, Workspace]:
    user = STORE.ensure_user(email, email=email, trial_credit_microdollars=0)
    raw, session = STORE.create_auth_session(
        user_id=user.id,
        provider="email",
        label=email,
        ttl_seconds=3600,
    )
    client.cookies.set("tr_session", raw)
    return user, session, STORE.list_workspaces_for_user(user.id)[0]


def _install_fake_exchange(monkeypatch: pytest.MonkeyPatch, fake: FakeExchange) -> None:
    monkeypatch.setattr(pool_portal, "pool_exchange", lambda _settings: fake.as_exchange())
    monkeypatch.setattr(pool_portal, "utc_today", lambda: date(2026, 12, 7))


def _assert_no_inline_script_style_or_handlers(html: str) -> BeautifulSoup:
    soup = BeautifulSoup(html, "html.parser")
    main = soup.find("main")
    assert main is not None
    assert main.find("script") is None
    assert soup.find("style") is None
    for el in main.find_all(True):
        assert not el.has_attr("style"), f"inline style attribute on <{el.name}>"
        for attr in el.attrs:
            assert not attr.lower().startswith("on"), f"inline handler {attr} on <{el.name}>"
    # Also ensure our provider sidebar has no inline event handlers.
    aside = soup.find("aside")
    assert aside is not None
    for el in aside.find_all(True):
        for attr in el.attrs:
            assert not attr.lower().startswith("on"), f"inline handler {attr} on sidebar <{el.name}>"
    return soup


class _FakeOverviewAnalytics:
    async def summary(self, provider: str, *, days: int = 7) -> dict[str, object]:
        return {
            "provider": provider,
            "days": days,
            "totals": {
                "attempts": 0,
                "completed": 0,
                "failed": 0,
                "completion_rate": None,
                "organic_requests": 0,
                "synthetic_requests": 0,
                "p50_ttft_ms": None,
                "p95_ttft_ms": None,
            },
            "models": [],
            "errors": [],
            "daily": [],
            "minimum_traffic_share_samples": 20,
        }


def test_c15_sidebar_links_and_active_states(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    monkeypatch.setattr(provider_portal_routes, "_client", lambda _s: _FakeOverviewAnalytics())

    # 1. With auction_enabled=False, overview shows NO Pool links and keeps #request-export.
    client_off = _make_client(auction_enabled=False)
    user_off, _s, _ws = _login(client_off, "off@chutes.example")
    STORE.grant_provider_access(user_off.id, "chutes", role="viewer")
    r_off = client_off.get("/provider/chutes")
    assert r_off.status_code == 200
    soup_off = BeautifulSoup(r_off.text, "html.parser")
    hrefs_off = {str(a.get("href")) for a in soup_off.select("aside a")}
    assert "/provider/chutes/offers" not in hrefs_off
    assert "/provider/chutes/pool" not in hrefs_off
    export_off = soup_off.select_one("aside a:-soup-contains('Request export')")
    assert export_off is not None
    assert str(export_off.get("href")) == "#request-export"
    assert "/provider/chutes#request-export" not in hrefs_off

    # 2. With auction_enabled=True, overview shows Pool links, keeps #request-export, and Overview is active.
    client_on = _make_client(auction_enabled=True)
    user_on, _s2, _ws2 = _login(client_on, "on@chutes.example")
    STORE.grant_provider_access(user_on.id, "chutes", role="viewer")

    r_overview = client_on.get("/provider/chutes")
    assert r_overview.status_code == 200
    soup_ov = BeautifulSoup(r_overview.text, "html.parser")
    active_ov = [a.get_text(strip=True) for a in soup_ov.select("aside a.active")]
    assert active_ov == ["Overview"]
    hrefs_ov = {str(a.get("href")) for a in soup_ov.select("aside a")}
    assert "/provider/chutes/offers" in hrefs_ov
    assert "/provider/chutes/pool" in hrefs_ov
    export_ov = soup_ov.select_one("aside a:-soup-contains('Request export')")
    assert export_ov is not None
    assert str(export_ov.get("href")) == "#request-export"

    # 3. On Pool offers page, Pool offers is active and Request export uses the absolute overview link.
    r_offers = client_on.get("/provider/chutes/offers")
    assert r_offers.status_code == 200
    soup_offers = _assert_no_inline_script_style_or_handlers(r_offers.text)
    assert [a.get_text(strip=True) for a in soup_offers.select("aside a.active")] == ["Pool offers"]
    export_offers = soup_offers.select_one("aside a:-soup-contains('Request export')")
    assert export_offers is not None
    assert str(export_offers.get("href")) == "/provider/chutes#request-export"

    # 4. On Pool statement page, Pool statement is active and Request export uses the absolute overview link.
    r_stmt = client_on.get("/provider/chutes/pool")
    assert r_stmt.status_code == 200
    soup_stmt = _assert_no_inline_script_style_or_handlers(r_stmt.text)
    assert [a.get_text(strip=True) for a in soup_stmt.select("aside a.active")] == ["Pool statement"]
    export_stmt = soup_stmt.select_one("aside a:-soup-contains('Request export')")
    assert export_stmt is not None
    assert str(export_stmt.get("href")) == "/provider/chutes#request-export"


def test_c15_multi_provider_switcher_stays_on_same_page_kind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    user, _session, _ws = _login(client)
    STORE.grant_provider_access(user.id, "chutes", role="viewer")
    STORE.grant_provider_access(user.id, "tinfoil", role="viewer")

    r_offers = client.get("/provider/chutes/offers")
    soup_offers = _assert_no_inline_script_style_or_handlers(r_offers.text)
    switcher = soup_offers.find("nav", attrs={"aria-label": "Switch provider"})
    assert switcher is not None
    assert [str(a["href"]) for a in switcher.find_all("a")] == [
        "/provider/chutes/offers",
        "/provider/tinfoil/offers",
    ]

    r_stmt = client.get("/provider/chutes/pool?days=7")
    soup_stmt = _assert_no_inline_script_style_or_handlers(r_stmt.text)
    switcher_stmt = soup_stmt.find("nav", attrs={"aria-label": "Switch provider"})
    assert switcher_stmt is not None
    assert [str(a["href"]) for a in switcher_stmt.find_all("a")] == [
        "/provider/chutes/pool?days=7",
        "/provider/tinfoil/pool?days=7",
    ]


def test_provider_switcher_omits_non_catalog_grants_and_percent_encodes_hrefs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    user, _session, _ws = _login(client)
    invented = "invented-not-in-catalog"
    assert invented not in PROVIDERS
    STORE.grant_provider_access(user.id, "chutes", role="viewer")
    STORE.grant_provider_access(user.id, invented, role="admin")

    # With one real catalog provider and one invented slug, only one catalog grant
    # remains so the switcher nav is omitted; both pages still link to the real
    # provider and contain no link and no text for the invented slug.
    for path, expected_real_href in (
        ("/provider/chutes/offers", "/provider/chutes/offers"),
        ("/provider/chutes/pool?days=7", "/provider/chutes/pool"),
    ):
        resp = client.get(path)
        assert resp.status_code == 200, path
        soup = _assert_no_inline_script_style_or_handlers(resp.text)
        assert soup.find("nav", attrs={"aria-label": "Switch provider"}) is None, path
        all_hrefs = [str(a.get("href") or "") for a in soup.find_all("a")]
        assert expected_real_href in all_hrefs, path
        assert all(invented not in href for href in all_hrefs), path
        assert invented not in resp.text, path

    # With a second real catalog provider alongside the invented slug, the switcher
    # lists only the real catalog providers and still omits the invented slug completely.
    STORE.grant_provider_access(user.id, "tinfoil", role="viewer")

    r_offers = client.get("/provider/chutes/offers")
    assert r_offers.status_code == 200
    soup_offers = _assert_no_inline_script_style_or_handlers(r_offers.text)
    switcher_offers = soup_offers.find("nav", attrs={"aria-label": "Switch provider"})
    assert switcher_offers is not None
    assert [(str(a["href"]), a.get_text(strip=True)) for a in switcher_offers.find_all("a")] == [
        ("/provider/chutes/offers", "chutes"),
        ("/provider/tinfoil/offers", "tinfoil"),
    ]
    assert invented not in r_offers.text

    r_stmt = client.get("/provider/chutes/pool?days=7")
    assert r_stmt.status_code == 200
    soup_stmt = _assert_no_inline_script_style_or_handlers(r_stmt.text)
    switcher_stmt = soup_stmt.find("nav", attrs={"aria-label": "Switch provider"})
    assert switcher_stmt is not None
    assert [(str(a["href"]), a.get_text(strip=True)) for a in switcher_stmt.find_all("a")] == [
        ("/provider/chutes/pool?days=7", "chutes"),
        ("/provider/tinfoil/pool?days=7", "tinfoil"),
    ]
    assert invented not in r_stmt.text

    # Catalog provider slugs with reserved URL characters are percent-encoded as one
    # path segment in href while the label prints the provider text unencoded.
    special_slug = "weird/prov?a=1#b c"
    encoded_slug = "weird%2Fprov%3Fa%3D1%23b%20c"
    monkeypatch.setitem(PROVIDERS, special_slug, Provider(slug=special_slug, name="Special"))
    monkeypatch.setattr(
        InMemoryStore,
        "list_provider_access_for_user",
        lambda _self, uid: (
            [
                ProviderAccessGrant(user_id=uid, provider="chutes", role="viewer"),
                ProviderAccessGrant(user_id=uid, provider=invented, role="admin"),
                ProviderAccessGrant(user_id=uid, provider=special_slug, role="viewer"),
            ]
            if uid == user.id
            else []
        ),
    )

    r_offers_enc = client.get("/provider/chutes/offers")
    assert r_offers_enc.status_code == 200
    soup_offers_enc = _assert_no_inline_script_style_or_handlers(r_offers_enc.text)
    sw_offers_enc = soup_offers_enc.find("nav", attrs={"aria-label": "Switch provider"})
    assert sw_offers_enc is not None
    assert [(str(a["href"]), a.get_text(strip=True)) for a in sw_offers_enc.find_all("a")] == [
        ("/provider/chutes/offers", "chutes"),
        (f"/provider/{encoded_slug}/offers", special_slug),
    ]
    assert invented not in r_offers_enc.text

    r_stmt_enc = client.get("/provider/chutes/pool?days=7")
    assert r_stmt_enc.status_code == 200
    soup_stmt_enc = _assert_no_inline_script_style_or_handlers(r_stmt_enc.text)
    sw_stmt_enc = soup_stmt_enc.find("nav", attrs={"aria-label": "Switch provider"})
    assert sw_stmt_enc is not None
    assert [(str(a["href"]), a.get_text(strip=True)) for a in sw_stmt_enc.find_all("a")] == [
        ("/provider/chutes/pool?days=7", "chutes"),
        (f"/provider/{encoded_slug}/pool?days=7", special_slug),
    ]
    assert invented not in r_stmt_enc.text


def test_c8_offers_page_forms_csrf_ordering_statuses_paid_to_and_xss(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    user, session, ws = _login(client)
    # Give workspace an XSS-like name to verify Jinja autoescaping.
    STORE.update_workspace(ws.id, name='Acme <img src=x onerror=alert(1)> Co')
    STORE.grant_provider_access(user.id, "chutes", role="admin")
    expected_csrf = pool_portal.pool_offers_csrf_token(session, user.id, "chutes")

    # Another user's workspace (viewer is NOT a member).
    other_user = STORE.ensure_user("other@chutes.example", email="other@chutes.example", trial_credit_microdollars=0)
    other_ws = STORE.list_workspaces_for_user(other_user.id)[0]
    STORE.update_workspace(other_ws.id, name="SECRET_OTHER_ORG")

    # Place offers out of configured grade order to verify sorting (advanced -> professional -> efficient).
    o_eff = fake.book.place_offer(
        offer_id="off-eff",
        grade="efficient",
        owner=ws.id,
        provider="chutes",
        model="deepseek/deepseek-v4-flash-0731",
        limit_price=35_945_945,
        max_concurrency=16,
        reveal_provider=True,
    )
    fake.book.resume_offer(o_eff.offer_id)
    fake.book.set_in_flight(o_eff.offer_id, 4)

    o_pro = fake.book.place_offer(
        offer_id="off-pro",
        grade="professional",
        owner=other_ws.id,
        provider="chutes",
        model="z-ai/glm-5.2",
        limit_bps=10_000,
        max_concurrency=8,
    )
    fake.book.pause_offer(o_pro.offer_id, paused_for=OFFER_PAUSED_FOR_ERRORS)

    o_adv = fake.book.place_offer(
        offer_id="off-adv",
        grade="advanced",
        owner=ws.id,
        provider="chutes",
        model="moonshotai/kimi-k3",
        limit_bps=8_500,
        max_concurrency=12,
    )
    fake.book.suspend_offer(o_adv.offer_id)

    resp = client.get("/provider/chutes/offers")
    assert resp.status_code == 200
    soup = _assert_no_inline_script_style_or_handlers(resp.text)

    # Every POST form has the exact hidden csrf_token and a submit button.
    post_forms = soup.select("main form[method='post']")
    assert len(post_forms) >= 9
    for form in post_forms:
        tok_input = form.find("input", attrs={"type": "hidden", "name": "csrf_token"})
        assert tok_input is not None
        assert tok_input.get("value") == expected_csrf
        assert form.find("button", attrs={"type": "submit"}) is not None

    # Create form has reveal_provider unchecked by default and value="yes".
    create_form = soup.find("form", attrs={"action": "/provider/chutes/offers"})
    assert create_form is not None
    reveal_box = create_form.find("input", attrs={"type": "checkbox", "name": "reveal_provider"})
    assert reveal_box is not None
    assert reveal_box.get("value") == "yes"
    assert not reveal_box.has_attr("checked")

    # Offer cards appear in configured grade order: advanced, professional, efficient.
    articles = soup.select("main article.panel")
    assert len(articles) == 3
    article_models = [a.find("code").get_text(strip=True) for a in articles]  # type: ignore[union-attr]
    assert article_models == [
        "moonshotai/kimi-k3",
        "z-ai/glm-5.2",
        "deepseek/deepseek-v4-flash-0731",
    ]

    # Suspended offer (advanced): has Withdraw, NO Turn on / Pause.
    assert articles[0].find("form", attrs={"action": "/provider/chutes/offers/off-adv/withdraw"}) is not None
    assert articles[0].find("form", attrs={"action": "/provider/chutes/offers/off-adv/turn-on"}) is None
    assert articles[0].find("form", attrs={"action": "/provider/chutes/offers/off-adv/pause"}) is None

    # Overload-paused offer owned by another workspace: hides other account's name & id!
    pro_text = articles[1].get_text(" ", strip=True)
    assert "Off: stopped after errors" in pro_text
    assert "an account you are not a member of" in pro_text
    assert "SECRET_OTHER_ORG" not in resp.text
    assert other_ws.id not in resp.text
    # At index 133_000_000 and 100%, price resolves to 35_945_945 -> $0.3595 and $1.438.
    assert "$0.3595" in pro_text
    assert "$1.438" in pro_text

    # Live offer shows Pause + Withdraw offer + fixed price rates + capacity.
    eff_text = articles[2].get_text(" ", strip=True)
    assert "Runs at most 16 at once" in eff_text
    assert "4 running now" in eff_text
    assert "$0.3595" in eff_text
    assert "$1.438" in eff_text
    assert "Fixed price," in eff_text
    assert "of today's index" in eff_text
    assert articles[2].find("form", attrs={"action": "/provider/chutes/offers/off-eff/pause"}) is not None

    # XSS workspace name was escaped (no injected <img> tag).
    assert soup.find("img", attrs={"src": "x"}) is None
    assert "Acme <img src=x onerror=alert(1)> Co" in soup.get_text()

    # Unknown flash query params render no flash and never echo raw text.
    r_bad_flash = client.get("/provider/chutes/offers?error=<script>alert(1)</script>")
    soup_bad = BeautifulSoup(r_bad_flash.text, "html.parser")
    assert soup_bad.select_one(".console-flash") is None
    assert "<script>alert(1)</script>" not in r_bad_flash.text


def test_c8_paused_offer_turn_on_replacement_and_index_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange(index_levels={"advanced": None, "professional": None, "efficient": None})
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    user, _session, ws = _login(client)
    STORE.grant_provider_access(user.id, "chutes", role="admin")

    fake.book.place_offer(
        offer_id="off-stale",
        grade="advanced",
        owner=ws.id,
        provider="chutes",
        model="moonshotai/kimi-k3",
        limit_bps=8_500,
        max_concurrency=5,
    )
    fake.book.place_offer(
        offer_id="off-ok-model-gated-ws",
        grade="professional",
        owner=ws.id,
        provider="chutes",
        model="z-ai/glm-5.2",
        limit_bps=8_500,
        max_concurrency=5,
    )

    # Make kimi-k3 non-offerable and disallow ws: kimi-k3 gets C6 sentence (takes precedence),
    # while z-ai/glm-5.2 gets C7 sentence, and create form is replaced by C7 sentence!
    monkeypatch.setattr(
        offerable,
        "offerable_pairs",
        lambda: (OfferablePair("professional", "chutes", "z-ai/glm-5.2"),),
    )
    monkeypatch.setattr(pool_portal, "selling_allowed", lambda _s, _p, _wid: False)

    resp = client.get("/provider/chutes/offers")
    assert resp.status_code == 200
    soup = _assert_no_inline_script_style_or_handlers(resp.text)

    # Index unavailable wording shown.
    assert "Not available right now" in resp.text

    # Neither paused offer has a Turn on button; both have Withdraw.
    assert soup.find("form", attrs={"action": "/provider/chutes/offers/off-stale/turn-on"}) is None
    assert soup.find("form", attrs={"action": "/provider/chutes/offers/off-ok-model-gated-ws/turn-on"}) is None
    assert soup.find("form", attrs={"action": "/provider/chutes/offers/off-stale/withdraw"}) is not None
    assert soup.find("form", attrs={"action": "/provider/chutes/offers/off-ok-model-gated-ws/withdraw"}) is not None

    articles = soup.select("main article.panel")
    assert (
        "This model can no longer be offered in this grade, so the offer cannot be turned on. Withdraw it."
        in articles[0].get_text(" ", strip=True)
    )
    assert "Pool is not open to this account yet." in articles[1].get_text(" ", strip=True)

    # Create form is NOT rendered when allowlist excludes every managed account.
    assert soup.find("form", attrs={"action": "/provider/chutes/offers"}) is None



def test_live_offer_whose_model_left_the_grade_says_it_is_not_selling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The grades follow the index daily: a live offer's model can leave its grade.
    # The book stops matching it (AuctionBook offerable_now), so the portal must not
    # show it as a plain "On"; it stays live and can still be paused or withdrawn.
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    user, _session, ws = _login(client)
    STORE.grant_provider_access(user.id, "chutes", role="admin")
    for offer_id, model in (("off-left", "moonshotai/kimi-k3"), ("off-in", "z-ai/glm-5.2")):
        fake.book.place_offer(
            offer_id=offer_id,
            grade="professional",
            owner=ws.id,
            provider="chutes",
            model=model,
            limit_bps=8_500,
            max_concurrency=5,
        )
        fake.book.resume_offer(offer_id)
    monkeypatch.setattr(
        offerable,
        "offerable_pairs",
        lambda: (OfferablePair("professional", "chutes", "z-ai/glm-5.2"),),
    )

    resp = client.get("/provider/chutes/offers")
    assert resp.status_code == 200
    soup = _assert_no_inline_script_style_or_handlers(resp.text)
    by_id = {
        article.find("form", action=lambda a: bool(a) and a.endswith("/withdraw"))["action"].split("/")[-2]: article
        for article in soup.select("main article.panel")
    }
    left = by_id["off-left"].get_text(" ", strip=True)
    assert "On, not selling: model left this grade" in left
    assert "so this offer gets no work" in left
    assert by_id["off-left"].find("form", attrs={"action": "/provider/chutes/offers/off-left/pause"}) is not None
    kept = by_id["off-in"].get_text(" ", strip=True)
    assert "not selling" not in kept and "gets no work" not in kept


def test_live_offer_still_in_its_grade_whose_route_stopped_qualifying_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The model is still a member of the grade, but this provider's route no
    # longer qualifies: the portal must not claim the model left the grade.
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    user, _session, ws = _login(client)
    STORE.grant_provider_access(user.id, "chutes", role="admin")
    fake.book.place_offer(
        offer_id="off-route",
        grade="advanced",
        owner=ws.id,
        provider="chutes",
        model="moonshotai/kimi-k3",
        limit_bps=8_500,
        max_concurrency=5,
    )
    fake.book.resume_offer("off-route")
    monkeypatch.setattr(offerable, "offerable_pairs", lambda: ())
    assert offerable.in_grade("advanced", "moonshotai/kimi-k3")

    resp = client.get("/provider/chutes/offers")
    assert resp.status_code == 200
    text = _assert_no_inline_script_style_or_handlers(resp.text).get_text(" ", strip=True)
    assert "On, not selling" in text
    assert "model left this grade" not in text
    assert "route for it no longer qualifies" in text


def test_live_offer_in_a_switched_off_grade_is_not_called_ineligible(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A grade missing from auction_grades is not a route or membership problem:
    # the offer is still offerable, so the portal shows no "not selling" note.
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    user, _session, ws = _login(client)
    STORE.grant_provider_access(user.id, "chutes", role="admin")
    fake.book.place_offer(
        offer_id="off-eff",
        grade="efficient",
        owner=ws.id,
        provider="chutes",
        model="z-ai/glm-5.2",
        limit_bps=8_500,
        max_concurrency=5,
    )
    fake.book.resume_offer("off-eff")
    monkeypatch.setattr(
        offerable,
        "offerable_pairs",
        lambda: (OfferablePair("efficient", "chutes", "z-ai/glm-5.2"),),
    )
    monkeypatch.setattr(pool_portal, "can_be_offered", lambda *_args: False)

    resp = client.get("/provider/chutes/offers")
    assert resp.status_code == 200
    text = _assert_no_inline_script_style_or_handlers(resp.text).get_text(" ", strip=True)
    assert "not selling" not in text
    assert "no longer qualifies" not in text

def _offers_without_neurometric(monkeypatch: pytest.MonkeyPatch) -> None:
    # A live catalog refresh can restore Neurometric's open-grade routes.
    # Exercise the empty seller state independently of that availability.
    monkeypatch.setattr(
        offerable,
        "offerable_pairs",
        lambda: (
            OfferablePair("advanced", "chutes", "moonshotai/kimi-k3"),
            OfferablePair("professional", "tinfoil", "deepseek/deepseek-v4.1-flash-1017"),
            OfferablePair("efficient", "chutes", "deepseek/deepseek-v4-flash-0731"),
        ),
    )


def test_c8c_provider_with_no_offerable_models_shows_qualifying_list_and_no_form(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _offers_without_neurometric(monkeypatch)
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    user, _session, _ws = _login(client)
    STORE.grant_provider_access(user.id, "neurometric", role="admin")

    resp = client.get("/provider/neurometric/offers")
    assert resp.status_code == 200
    soup = _assert_no_inline_script_style_or_handlers(resp.text)
    assert soup.find("form", attrs={"action": "/provider/neurometric/offers"}) is None
    assert "moonshotai/kimi-k3" in resp.text
    assert "deepseek/deepseek-v4.1-flash-1017" in resp.text

    # When no model qualifies globally either, show the explicit empty sentence.
    monkeypatch.setattr(offerable, "offerable_pairs", lambda: ())
    resp_empty = client.get("/provider/neurometric/offers")
    assert resp_empty.status_code == 200
    assert "No model qualifies today." in resp_empty.text


def test_c9_statement_page_escapes_workspace_name_and_has_valid_csv_link(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    user, _session, ws = _login(client)
    STORE.update_workspace(ws.id, name="<b>Pool Co</b>")
    STORE.grant_provider_access(user.id, "chutes", role="viewer")

    fake.views.daily[(ws.id, "chutes")] = [make_seller_day(day=date(2026, 12, 6))]
    fake.views.fills[(ws.id, "chutes")] = [
        make_seller_fill(
            grant_id="grant-1",
            created_at=datetime(2026, 12, 6, 12, 0, 0, tzinfo=UTC),
        )
    ]

    resp = client.get(f"/provider/chutes/pool?account={ws.id}&days=14")
    assert resp.status_code == 200
    soup = _assert_no_inline_script_style_or_handlers(resp.text)
    assert soup.find("b", string="Pool Co") is None
    assert "<b>Pool Co</b>" in soup.get_text()
    csv_link = soup.find("a", string="Download fills as CSV")
    assert csv_link is not None
    assert str(csv_link["href"]) == f"/provider/chutes/pool.csv?account={ws.id}&days=14"


def test_offers_page_states_and_exact_action_buttons(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    user, _session, ws = _login(client)
    STORE.grant_provider_access(user.id, "chutes", role="admin")

    # Need 4 offerable models so all 4 states appear side-by-side in one page.
    monkeypatch.setattr(
        offerable,
        "offerable_pairs",
        lambda: (
            OfferablePair("advanced", "chutes", "m/a-on"),
            OfferablePair("advanced", "chutes", "m/b-off"),
            OfferablePair("professional", "chutes", "m/c-errors"),
            OfferablePair("efficient", "chutes", "m/d-suspended"),
        ),
    )

    o_on = fake.book.place_offer(
        offer_id="off-on",
        grade="advanced",
        owner=ws.id,
        provider="chutes",
        model="m/a-on",
        limit_bps=8_500,
        max_concurrency=10,
    )
    fake.book.resume_offer(o_on.offer_id)

    fake.book.place_offer(
        offer_id="off-off",
        grade="advanced",
        owner=ws.id,
        provider="chutes",
        model="m/b-off",
        limit_bps=8_500,
        max_concurrency=10,
    )

    o_err = fake.book.place_offer(
        offer_id="off-err",
        grade="professional",
        owner=ws.id,
        provider="chutes",
        model="m/c-errors",
        limit_bps=8_500,
        max_concurrency=10,
    )
    fake.book.pause_offer(o_err.offer_id, paused_for=OFFER_PAUSED_FOR_ERRORS)

    o_susp = fake.book.place_offer(
        offer_id="off-susp",
        grade="efficient",
        owner=ws.id,
        provider="chutes",
        model="m/d-suspended",
        limit_bps=8_500,
        max_concurrency=10,
    )
    fake.book.suspend_offer(o_susp.offer_id)

    resp = client.get("/provider/chutes/offers")
    assert resp.status_code == 200
    soup = _assert_no_inline_script_style_or_handlers(resp.text)

    articles = soup.select("main article.panel")
    assert len(articles) == 4

    def _state_pill(article: BeautifulSoup) -> tuple[str, list[str]]:
        head = article.select_one(".panel-head")
        assert head is not None
        pills = head.find_all("span", class_="pill", recursive=False)
        assert len(pills) == 1
        return pills[0].get_text(strip=True), list(pills[0].get("class", []))

    def _action_buttons(article: BeautifulSoup) -> list[str]:
        return [
            btn.get_text(" ", strip=True)
            for btn in article.select("button[type='submit']")
            if btn.get_text(" ", strip=True) not in {"Change price", "Change capacity"}
        ]

    # 1. On (live)
    assert _state_pill(articles[0]) == ("On", ["pill", "good"])
    assert _action_buttons(articles[0]) == ["Pause", "Withdraw offer"]

    # 2. Off (paused with no reason)
    assert _state_pill(articles[1]) == ("Off", ["pill"])
    assert _action_buttons(articles[1]) == ["Turn on", "Withdraw offer"]

    # 3. Off after errors
    assert _state_pill(articles[2]) == ("Off: stopped after errors", ["pill", "warn"])
    assert _action_buttons(articles[2]) == ["Turn back on", "Withdraw offer"]
    assert (
        "Pool recorded an upstream error. New automatic cooldowns stop Pool work across this provider "
        "for 15 minutes; the alert email gives the end time. Older indefinite holds still need a manual restart."
    ) in articles[2].get_text(" ", strip=True)

    # 4. Suspended
    assert _state_pill(articles[3]) == ("Suspended", ["pill", "warn"])
    assert _action_buttons(articles[3]) == ["Withdraw offer"]
    assert (
        "Suspended by the exchange: it cannot be turned on or paused until the suspension is lifted. "
        "Contact support. You can still withdraw it."
    ) in articles[3].get_text(" ", strip=True)

    for article in articles:
        assert (
            "Withdrawing ends this offer for good. The model can be offered again as a new offer."
            in article.get_text(" ", strip=True)
        )


@pytest.mark.parametrize(("fee_bps", "expected_fee"), [(550, "5.5%"), (325, "3.25%")])
def test_offers_page_intro_five_sentences_and_fee_from_settings(
    monkeypatch: pytest.MonkeyPatch,
    fee_bps: int,
    expected_fee: str,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client(auction_fee_bps=fee_bps)
    user, _session, _ws = _login(client)
    STORE.grant_provider_access(user.id, "chutes", role="viewer")

    resp = client.get("/provider/chutes/offers")
    assert resp.status_code == 200
    soup = _assert_no_inline_script_style_or_handlers(resp.text)

    first_panel = soup.select("main section.panel")[0]
    intro_p = first_panel.select_one(".panel-head p")
    assert intro_p is not None
    expected_intro = (
        "Pool is an auction that runs once a minute for work on a capability grade. "
        "You set the lowest price you accept and how many requests you run at once, "
        "and you are paid the round's price for what you deliver. "
        f"Pool keeps a fee of {expected_fee} of each fill, taken from the provider's side; "
        "the rest is added to the credit balance of the account the offer is paid to. "
        "Open grades accept any provider on a grade's list; "
        "the other grades are for confidential routes only. "
        "One price covers every token: an output token is paid four times an input token, "
        "and a cached input token one tenth of one."
    )
    assert intro_p.get_text(" ", strip=True) == expected_intro

    # Index tiles appear once per plain grade (not duplicated for open grades), followed by Pool fee.
    tiles = first_panel.select(".metric")
    assert [t.select_one(".label").get_text(strip=True) for t in tiles] == [  # type: ignore[union-attr]
        "Advanced index today",
        "Professional index today",
        "Efficient index today",
        "Pool fee",
    ]
    fee_tile = tiles[-1]
    assert fee_tile.select_one(".label").get_text(strip=True) == "Pool fee"  # type: ignore[union-attr]
    assert fee_tile.select_one(".value").get_text(strip=True) == expected_fee  # type: ignore[union-attr]
    assert fee_tile.select_one(".sub").get_text(strip=True) == "of each fill, from the provider's side"  # type: ignore[union-attr]

    # Subtitle matches 1A.
    subtitle = soup.select_one(".console-page-head p")
    assert subtitle is not None
    assert (
        subtitle.get_text(" ", strip=True)
        == "Offer spare capacity to Pool, the auction that runs once a minute."
    )


def test_offers_page_offer_tiles_percent_fixed_capacity_name_and_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange(
        index_levels={
            "advanced": None,
            "professional": 133_000_000,
            "efficient": None,
        }
    )
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    user, _session, ws = _login(client)
    STORE.grant_provider_access(user.id, "chutes", role="admin")

    o_adv = fake.book.place_offer(
        offer_id="off-adv-none",
        grade="advanced",
        owner=ws.id,
        provider="chutes",
        model="moonshotai/kimi-k3",
        limit_bps=8_500,
        max_concurrency=8,
        reveal_provider=False,
    )
    o_pro = fake.book.place_offer(
        offer_id="off-pro-pct",
        grade="professional",
        owner=ws.id,
        provider="chutes",
        model="z-ai/glm-5.2",
        limit_bps=8_500,
        max_concurrency=16,
        reveal_provider=True,
    )
    fake.book.set_in_flight(o_pro.offer_id, 3)

    o_eff = fake.book.place_offer(
        offer_id="off-eff-fixed",
        grade="efficient",
        owner=ws.id,
        provider="chutes",
        model="deepseek/deepseek-v4-flash-0731",
        limit_price=35_945_945,
        max_concurrency=12,
        reveal_provider=False,
    )

    resp = client.get("/provider/chutes/offers")
    assert resp.status_code == 200
    soup = _assert_no_inline_script_style_or_handlers(resp.text)
    articles = soup.select("main article.panel")
    assert len(articles) == 3

    def _tile_map(article: BeautifulSoup) -> dict[str, tuple[str, str]]:
        out: dict[str, tuple[str, str]] = {}
        for tile in article.select(".metric"):
            label = tile.select_one(".label").get_text(" ", strip=True)  # type: ignore[union-attr]
            val = tile.select_one(".value").get_text(" ", strip=True)  # type: ignore[union-attr]
            sub_el = tile.select_one(".sub")
            sub = sub_el.get_text(" ", strip=True) if sub_el is not None else ""
            out[label] = (val, sub)
        return out

    # Advanced offer: percent limit with index level None, Not named, <time>.
    adv_tiles = _tile_map(articles[0])
    assert adv_tiles["Lowest price accepted"] == (
        "85% of the Advanced index",
        "The index is not available right now.",
    )
    assert adv_tiles["Name on results"] == ("Not named", "Buyers always see the model.")
    adv_time = articles[0].find("time")
    assert adv_time is not None
    assert adv_time.get("datetime") == pool_portal.format_iso_utc(o_adv.updated_at)
    assert adv_time.get_text(strip=True) == pool_portal.format_utc_datetime(o_adv.updated_at)

    # Professional offer: 85% of the Professional index with today's dollars, 16 / 3 running, Named.
    pro_tiles = _tile_map(articles[1])
    assert pro_tiles["Lowest price accepted"][0] == "85% of the Professional index"
    assert pro_tiles["Lowest price accepted"][1].startswith("Today: $")
    assert "/ 1M input · $" in pro_tiles["Lowest price accepted"][1]
    assert pro_tiles["Lowest price accepted"][1].endswith("/ 1M output")
    assert pro_tiles["Capacity"] == ("Runs at most 16 at once", "3 running now")
    assert pro_tiles["Name on results"] == ("Named on results", "Buyers always see the model.")
    pro_time = articles[1].find("time")
    assert pro_time is not None
    assert pro_time.get("datetime") == pool_portal.format_iso_utc(o_pro.updated_at)
    assert pro_time.get_text(strip=True) == pool_portal.format_utc_datetime(o_pro.updated_at)

    # Efficient offer: fixed price with index level None -> value and "Fixed price".
    eff_tiles = _tile_map(articles[2])
    assert eff_tiles["Lowest price accepted"] == (
        "$0.3595 / 1M input · $1.438 / 1M output",
        "Fixed price",
    )
    eff_time = articles[2].find("time")
    assert eff_time is not None
    assert eff_time.get("datetime") == pool_portal.format_iso_utc(o_eff.updated_at)
    assert eff_time.get_text(strip=True) == pool_portal.format_utc_datetime(o_eff.updated_at)


def test_offers_page_create_form_checkbox_button_and_no_form_states(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    user, _session, ws = _login(client)
    STORE.grant_provider_access(user.id, "chutes", role="admin")
    STORE.grant_provider_access(user.id, "neurometric", role="admin")

    # 1. Ready create form: checkbox label text, unchecked, button "Create offer" + sentence after it.
    resp = client.get("/provider/chutes/offers")
    assert resp.status_code == 200
    soup = _assert_no_inline_script_style_or_handlers(resp.text)
    create_form = soup.find("form", attrs={"action": "/provider/chutes/offers"})
    assert create_form is not None

    checkbox = create_form.find("input", attrs={"type": "checkbox", "name": "reveal_provider"})
    assert checkbox is not None
    assert not checkbox.has_attr("checked")
    checkbox_label = checkbox.find_parent("label")
    assert checkbox_label is not None
    assert checkbox_label.get_text(" ", strip=True) == "Show our name on results"
    assert (
        "Leave this off to stay unnamed: buyers then see only the model that ran. "
        "This is fixed when the offer is created."
    ) in create_form.get_text(" ", strip=True)

    submit_btn = create_form.find("button", attrs={"type": "submit"})
    assert submit_btn is not None
    assert submit_btn.get_text(strip=True) == "Create offer"
    after_btn = submit_btn.find_next_sibling()
    assert after_btn is not None
    assert (
        after_btn.get_text(" ", strip=True)
        == "A new offer starts off. Turn it on when you are ready to take work."
    )

    # Empty offers list wording.
    assert "chutes has no offers yet." in soup.get_text(" ", strip=True)
    assert "0 offers" in soup.get_text(" ", strip=True)

    # 2. No-choice state.
    with monkeypatch.context() as empty_seller:
        _offers_without_neurometric(empty_seller)
        r_no_models = client.get("/provider/neurometric/offers")
    assert r_no_models.status_code == 200
    soup_nm = _assert_no_inline_script_style_or_handlers(r_no_models.text)
    assert soup_nm.find("form", attrs={"action": "/provider/neurometric/offers"}) is None
    nm_text = soup_nm.get_text(" ", strip=True)
    assert (
        "neurometric has no model that can be offered in Pool today. "
        "A model can be offered only if it is on a grade's list at the router "
        "and this provider serves it for TrustedRouter credits. "
        "Open grades accept any provider; the others require a confidential route."
    ) in nm_text
    assert "Models that qualify today:" in nm_text
    qualifying_items = soup_nm.select("ul.plain-list li")
    assert [li.find("strong").get_text(strip=True) for li in qualifying_items] == [  # type: ignore[union-attr]
        "Advanced:",
        "Professional:",
        "Efficient:",
    ]

    # 3. Not-allowed state.
    monkeypatch.setattr(
        Settings,
        "auction_allowed_workspace_ids",
        parse_auction_allowed_workspaces("other-ws"),
    )
    r_not_allowed = client.get("/provider/chutes/offers")
    assert r_not_allowed.status_code == 200
    soup_na = _assert_no_inline_script_style_or_handlers(r_not_allowed.text)
    assert soup_na.find("form", attrs={"action": "/provider/chutes/offers"}) is None
    assert "Pool is not open to this account yet." in soup_na.get_text(" ", strip=True)

    # 4. No-managed-account state.
    monkeypatch.setattr(Settings, "auction_allowed_workspace_ids", frozenset())
    other_owner = STORE.ensure_user(
        "owner@chutes.example",
        email="owner@chutes.example",
        trial_credit_microdollars=0,
    )
    member_only_ws = STORE.list_workspaces_for_user(other_owner.id)[0]
    STORE.remove_members(ws.id, [user.id])
    STORE.add_members(member_only_ws.id, [user.email or ""], role="member")
    r_no_mgr = client.get("/provider/chutes/offers")
    assert r_no_mgr.status_code == 200
    soup_mgr = _assert_no_inline_script_style_or_handlers(r_no_mgr.text)
    assert soup_mgr.find("form", attrs={"action": "/provider/chutes/offers"}) is None
    assert (
        "An offer pays an account you manage as owner or admin. You do not manage one."
        in soup_mgr.get_text(" ", strip=True)
    )


def test_offers_page_contains_none_of_the_forbidden_words(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    user, _session, ws = _login(client)
    STORE.grant_provider_access(user.id, "chutes", role="admin")

    o_live = fake.book.place_offer(
        offer_id="off-live",
        grade="advanced",
        owner=ws.id,
        provider="chutes",
        model="moonshotai/kimi-k3",
        limit_bps=8_500,
        max_concurrency=10,
        reveal_provider=True,
    )
    fake.book.resume_offer(o_live.offer_id)
    o_err = fake.book.place_offer(
        offer_id="off-err",
        grade="professional",
        owner=ws.id,
        provider="chutes",
        model="z-ai/glm-5.2",
        limit_price=35_945_945,
        max_concurrency=8,
        reveal_provider=False,
    )
    fake.book.pause_offer(o_err.offer_id, paused_for=OFFER_PAUSED_FOR_ERRORS)
    o_susp = fake.book.place_offer(
        offer_id="off-susp",
        grade="efficient",
        owner=ws.id,
        provider="chutes",
        model="deepseek/deepseek-v4-flash-0731",
        limit_bps=10_000,
        max_concurrency=4,
    )
    fake.book.suspend_offer(o_susp.offer_id)

    resp = client.get("/provider/chutes/offers")
    assert resp.status_code == 200
    soup = BeautifulSoup(resp.text, "html.parser")
    body_block = soup.select_one("main .console-page-body")
    assert body_block is not None
    main_el = soup.find("main")
    assert main_el is not None

    forbidden = (
        "Live",
        "Paused",
        "Exchange fee",
        "Concurrency",
        "arrival priority",
        "Create paused offer",
        "Save price",
        "Save capacity",
        "Hidden",
        "Shown after fill",
        "\u2014",
    )
    for text in (body_block.get_text(" "), main_el.get_text(" ")):
        for word in forbidden:
            assert word not in text, f"forbidden word {word!r} appeared on offers page"


def test_statement_page_tiles_sentences_columns_periods_empty_and_no_forbidden_words(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client(auction_fee_bps=550)
    user, _session, ws = _login(client)
    STORE.update_workspace(ws.id, name="Acme Compute")
    STORE.grant_provider_access(user.id, "chutes", role="viewer")

    fake.views.daily[(ws.id, "chutes")] = [
        make_seller_day(day=date(2026, 12, 6), fills=3, delivered_requests=12)
    ]
    fake.views.fills[(ws.id, "chutes")] = [
        make_seller_fill(
            grant_id="grant-1",
            quantity=4,
            delivered_quantity=3,
            created_at=datetime(2026, 12, 6, 12, 0, 0, tzinfo=UTC),
        )
    ]

    # 1. Default days=30.
    resp = client.get(f"/provider/chutes/pool?account={ws.id}&days=30")
    assert resp.status_code == 200
    soup = _assert_no_inline_script_style_or_handlers(resp.text)

    subtitle = soup.select_one(".console-page-head p")
    assert subtitle is not None
    assert (
        subtitle.get_text(" ", strip=True)
        == "What Pool paid this account for this provider's fills. Buyers are never named."
    )

    period_select = soup.find("select", attrs={"name": "days"})
    assert period_select is not None
    assert [opt.get_text(strip=True) for opt in period_select.find_all("option")] == [
        "Last 7 days",
        "Last 30 days",
        "Last 90 days",
    ]
    show_btn = soup.select_one("main form button[type='submit']")
    assert show_btn is not None
    assert show_btn.get_text(strip=True) == "Show"
    assert soup.find("a", string="Download fills as CSV") is not None

    tiles = {}
    for tile in soup.select("main .metric"):
        label = tile.select_one(".label").get_text(" ", strip=True)  # type: ignore[union-attr]
        sub = tile.select_one(".sub").get_text(" ", strip=True)  # type: ignore[union-attr]
        tiles[label] = sub
    assert tiles == {
        "Fills settled": "12 requests delivered",
        "Weighted tokens": "a cached input token counts 1, an input token 10, an output token 40",
        "Gross": "what buyers paid for these fills",
        "Pool fee": "5.5% of each fill, from the provider's side",
        "Net": "added to Acme Compute's credit balance",
    }

    main_el = soup.find("main")
    assert main_el is not None
    main_text = main_el.get_text(" ", strip=True)
    assert (
        "Offers that pay an account you are not a member of are not shown here. Buyers are never named."
        in main_text
    )

    panels = soup.select("main section.panel")
    assert len(panels) == 3
    assert panels[1].find("h2").get_text(strip=True) == "Per day (UTC)"  # type: ignore[union-attr]
    assert (
        panels[1].select_one(".panel-head p").get_text(" ", strip=True)  # type: ignore[union-attr]
        == "Fills settled on each day of the last 30 days, newest first."
    )
    assert [th.get_text(strip=True) for th in panels[1].select("thead th")] == [
        "Day (UTC)",
        "Fills settled",
        "Requests delivered",
        "Weighted tokens",
        "Gross",
        "Pool fee",
        "Net",
    ]

    assert panels[2].find("h2").get_text(strip=True) == "Fills"  # type: ignore[union-attr]
    assert (
        panels[2].select_one(".panel-head p").get_text(" ", strip=True)  # type: ignore[union-attr]
        == "Newest first, 50 to a page. Fills are listed under the day they settled (UTC)."
    )
    assert [th.get_text(strip=True) for th in panels[2].select("thead th")] == [
        "Settled (UTC)",
        "Grade",
        "Model",
        "Requests",
        "Weighted tokens",
        "Price",
        "Gross",
        "Pool fee",
        "Net",
        "State",
    ]
    assert "3 of 4 delivered" in panels[2].get_text(" ", strip=True)

    for forbidden in ("Exchange fee", "Net earned", "Apply"):
        assert forbidden not in main_text
    assert "settlement" not in main_text.lower()

    # 2. days=45 adds 45 in ascending order.
    resp_45 = client.get(f"/provider/chutes/pool?account={ws.id}&days=45")
    assert resp_45.status_code == 200
    soup_45 = _assert_no_inline_script_style_or_handlers(resp_45.text)
    period_45 = soup_45.find("select", attrs={"name": "days"})
    assert period_45 is not None
    assert [opt.get_text(strip=True) for opt in period_45.find_all("option")] == [
        "Last 7 days",
        "Last 30 days",
        "Last 45 days",
        "Last 90 days",
    ]

    # 3. Empty tables state (account with no daily rows and no fills).
    fake.views.daily.clear()
    fake.views.fills.clear()
    resp_empty = client.get(f"/provider/chutes/pool?account={ws.id}")
    assert resp_empty.status_code == 200
    soup_empty = _assert_no_inline_script_style_or_handlers(resp_empty.text)
    empty_text = soup_empty.find("main").get_text(" ", strip=True)  # type: ignore[union-attr]
    assert "No fills settled in this period." in empty_text
    assert "No fills yet for this account and provider." in empty_text
    assert "settlement" not in empty_text.lower()

    # 4. User with no account at all.
    STORE.remove_members(ws.id, [user.id])
    resp_no_acct = client.get("/provider/chutes/pool")
    assert resp_no_acct.status_code == 200
    soup_na = _assert_no_inline_script_style_or_handlers(resp_no_acct.text)
    na_text = soup_na.find("main").get_text(" ", strip=True)  # type: ignore[union-attr]
    assert "You are not a member of any account, so there is no statement to show." in na_text
    assert "settlement" not in na_text.lower()


def test_statement_formats_counts_with_thousands_separators_and_keeps_csv_plain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    user, _session, ws = _login(client)
    STORE.grant_provider_access(user.id, "chutes", role="viewer")

    fake.views.daily[(ws.id, "chutes")] = [
        make_seller_day(
            day=date(2026, 12, 6),
            fills=1_500,
            delivered_requests=25_000,
            weighted_tokens=1_250_000,
        )
    ]
    fake.views.fills[(ws.id, "chutes")] = [
        make_seller_fill(
            grant_id="grant-sep-1",
            quantity=2_500,
            delivered_quantity=1_250,
            weighted_tokens=1_250_000,
            created_at=datetime(2026, 12, 6, 12, 0, 0, tzinfo=UTC),
            updated_at=datetime(2026, 12, 6, 12, 5, 0, tzinfo=UTC),
        )
    ]

    resp = client.get(f"/provider/chutes/pool?account={ws.id}&days=30")
    assert resp.status_code == 200
    soup = _assert_no_inline_script_style_or_handlers(resp.text)
    main_text = soup.find("main").get_text(" ", strip=True)  # type: ignore[union-attr]

    assert "1,500" in main_text
    assert "25,000" in main_text
    assert "1,250,000" in main_text
    assert "1,250 of 2,500 delivered" in main_text
    for raw in ("1250000", "25000", "1500", "2500", "1250"):
        assert raw not in main_text

    csv_resp = client.get(f"/provider/chutes/pool.csv?account={ws.id}&days=30")
    assert csv_resp.status_code == 200
    rows = list(csv.DictReader(io.StringIO(csv_resp.text)))
    assert len(rows) == 1
    assert rows[0]["requests_granted"] == "2500"
    assert rows[0]["requests_delivered"] == "1250"
    assert rows[0]["weighted_tokens"] == "1250000"


def _doc_assets(html: str) -> tuple[
    list[tuple[tuple[str, str], ...]],
    list[tuple[tuple[str, str], ...]],
    list[str],
    list[str],
    set[tuple[str, str, str]],
]:
    soup = BeautifulSoup(html, "html.parser")
    stylesheets = [
        tuple(sorted((k.lower(), str(v)) for k, v in link.attrs.items()))
        for link in soup.find_all("link")
        if "stylesheet" in [str(r).lower() for r in (link.get("rel") or [])]
    ]
    scripts_meta = [
        tuple(sorted((k.lower(), str(v)) for k, v in script.attrs.items() if k.lower() != "nonce"))
        for script in soup.find_all("script")
    ]
    script_bodies = [script.string or "" for script in soup.find_all("script")]
    styles = [str(style) for style in soup.find_all("style")]
    on_attrs = {
        (el.name, attr.lower(), str(val))
        for el in soup.find_all(True)
        for attr, val in el.attrs.items()
        if attr.lower().startswith("on")
    }
    return stylesheets, scripts_meta, script_bodies, styles, on_attrs


def test_b4_provider_pool_pages_match_overview_document_scripts_styles_and_handlers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    monkeypatch.setattr(provider_portal_routes, "_client", lambda _s: _FakeOverviewAnalytics())
    client = _make_client(auction_enabled=True)
    user, _session, ws = _login(client)
    STORE.grant_provider_access(user.id, "chutes", role="admin")

    fake.book.place_offer(
        offer_id="off-b4",
        grade="advanced",
        owner=ws.id,
        provider="chutes",
        model="moonshotai/kimi-k3",
        limit_bps=8_500,
        max_concurrency=10,
    )
    fake.views.fills[(ws.id, "chutes")] = [make_seller_fill(grant_id="grant-b4")]

    sibling_resp = client.get("/provider/chutes")
    assert sibling_resp.status_code == 200
    sib_sheets, sib_scripts, sib_bodies, sib_styles, sib_on = _doc_assets(sibling_resp.text)
    assert sib_sheets
    assert sib_scripts

    for path in ("/provider/chutes/offers", "/provider/chutes/pool"):
        resp = client.get(path)
        assert resp.status_code == 200
        sheets, scripts, bodies, styles, on_attrs = _doc_assets(resp.text)
        assert sheets == sib_sheets, path
        assert scripts == sib_scripts, path
        for body, sib_body in zip(bodies, sib_bodies, strict=True):
            if body.strip():
                assert body == sib_body, path
        assert styles == sib_styles == [], path
        assert on_attrs <= sib_on, (path, on_attrs - sib_on)
        assert on_attrs == set(), path

    # Unavailable 503 HTML variants also match the overview document's assets and hygiene.
    fake.doorway_error = ViewUnavailable("down")
    for path in ("/provider/chutes/offers", "/provider/chutes/pool"):
        resp = client.get(path)
        assert resp.status_code == 503
        sheets, scripts, bodies, styles, on_attrs = _doc_assets(resp.text)
        assert sheets == sib_sheets, path
        assert scripts == sib_scripts, path
        for body, sib_body in zip(bodies, sib_bodies, strict=True):
            if body.strip():
                assert body == sib_body, path
        assert styles == sib_styles == [], path
        assert on_attrs <= sib_on, (path, on_attrs - sib_on)


def test_a3_provider_pages_apply_wrapping_classes_and_console_css_rule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    console_css = (
        Path(__file__).resolve().parents[1] / "src" / "trusted_router" / "static" / "console.css"
    ).read_text(encoding="utf-8")
    assert ".pool-wrap" in console_css
    assert "overflow-wrap: anywhere" in console_css
    assert "flex-wrap: wrap" in console_css
    assert ".leaderboard-table td.pool-wrap" in console_css

    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client(auction_enabled=True)
    user, _session, ws = _login(client)
    STORE.grant_provider_access(user.id, "chutes", role="admin")

    fake.book.place_offer(
        offer_id="off-wrap",
        grade="professional",
        owner=ws.id,
        provider="chutes",
        model="z-ai/glm-5.2",
        limit_bps=8_500,
        max_concurrency=10,
    )
    fake.views.fills[(ws.id, "chutes")] = [
        make_seller_fill(grant_id="grant-wrap", model="z-ai/glm-5.2")
    ]

    r_offers = client.get("/provider/chutes/offers")
    assert r_offers.status_code == 200
    soup_offers = _assert_no_inline_script_style_or_handlers(r_offers.text)
    offer_head = soup_offers.select_one("main article.panel > .panel-head")
    assert offer_head is not None
    assert "pool-wrap" in (offer_head.get("class") or [])
    create_form = soup_offers.find("form", attrs={"action": "/provider/chutes/offers"})
    assert create_form is not None
    assert "pool-wrap" in (create_form.get("class") or [])

    r_stmt = client.get(f"/provider/chutes/pool?account={ws.id}")
    assert r_stmt.status_code == 200
    soup_stmt = _assert_no_inline_script_style_or_handlers(r_stmt.text)
    fills_tables = soup_stmt.select("main table.leaderboard-table")
    assert len(fills_tables) == 2
    fill_tds = fills_tables[1].select("tbody tr")[0].select("td")
    assert "pool-wrap" not in (fill_tds[1].get("class") or [])
    for idx in (0, 2, 3, 5):
        assert "pool-wrap" in (fill_tds[idx].get("class") or []), idx


def test_statement_formats_twenty_cents_gross_with_two_decimals_and_keeps_csv_raw(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    user, _session, ws = _login(client)
    STORE.grant_provider_access(user.id, "chutes", role="viewer")

    fake.views.daily[(ws.id, "chutes")] = [
        make_seller_day(
            day=date(2026, 12, 6),
            fills=1,
            delivered_requests=4,
            weighted_tokens=100_000,
            charged_microdollars=200_000,
            fee_microdollars=11_000,
            earned_microdollars=189_000,
        )
    ]
    fake.views.fills[(ws.id, "chutes")] = [
        make_seller_fill(
            grant_id="grant-20c",
            charged_microdollars=200_000,
            fee_microdollars=11_000,
            earned_microdollars=189_000,
            created_at=datetime(2026, 12, 6, 12, 0, 0, tzinfo=UTC),
            updated_at=datetime(2026, 12, 6, 12, 5, 0, tzinfo=UTC),
        )
    ]

    resp = client.get(f"/provider/chutes/pool?account={ws.id}&days=30")
    assert resp.status_code == 200
    soup = _assert_no_inline_script_style_or_handlers(resp.text)

    metrics = {
        m.select_one(".label").get_text(" ", strip=True): m.select_one(".value").get_text(" ", strip=True)  # type: ignore[union-attr]
        for m in soup.select("main .metric")
    }
    assert metrics["Gross"] == "$0.20"

    tables = soup.select("main table.leaderboard-table")
    assert len(tables) == 2
    daily_cells = [td.get_text(" ", strip=True) for td in tables[0].select("tbody tr")[0].select("td")]
    assert daily_cells[4] == "$0.20"
    fill_cells = [td.get_text(" ", strip=True) for td in tables[1].select("tbody tr")[0].select("td")]
    assert fill_cells[6] == "$0.20"

    csv_resp = client.get(f"/provider/chutes/pool.csv?account={ws.id}&days=30")
    assert csv_resp.status_code == 200
    rows = list(csv.DictReader(io.StringIO(csv_resp.text)))
    assert len(rows) == 1
    assert rows[0]["gross_microdollars"] == "200000"
    assert rows[0]["fee_microdollars"] == "11000"
    assert rows[0]["net_microdollars"] == "189000"


def test_statement_grade_cell_never_breaks_mid_word(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client(auction_enabled=True)
    user, _session, ws = _login(client)
    STORE.grant_provider_access(user.id, "chutes", role="viewer")

    fake.views.fills[(ws.id, "chutes")] = [
        make_seller_fill(
            grant_id="grant-grade-wrap",
            grade="professional",
            model="nw/northwind-enterprise-confidential-reasoning-v4-preview-2026",
        )
    ]

    resp = client.get(f"/provider/chutes/pool?account={ws.id}")
    assert resp.status_code == 200
    soup = _assert_no_inline_script_style_or_handlers(resp.text)
    tables = soup.select("main table.leaderboard-table")
    assert len(tables) == 2

    headers = [th.get_text(" ", strip=True) for th in tables[1].select("thead th")]
    grade_idx = headers.index("Grade")
    model_idx = headers.index("Model")
    requests_idx = headers.index("Requests")
    price_idx = headers.index("Price")

    fill_tds = tables[1].select("tbody tr")[0].select("td")
    assert fill_tds[grade_idx].get_text(" ", strip=True) == "Professional"
    assert "pool-wrap" not in (fill_tds[grade_idx].get("class") or [])
    for idx in (model_idx, requests_idx, price_idx):
        assert "pool-wrap" in (fill_tds[idx].get("class") or []), headers[idx]


def test_open_grades_form_choices_index_tiles_offers_statement_and_csv(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client(auction_selling_providers="chutes,deepinfra")
    user, _session, ws = _login(client)
    STORE.grant_provider_access(user.id, "chutes", role="admin")
    STORE.grant_provider_access(user.id, "deepinfra", role="admin")

    # Place an open-grade offer for chutes to check card pill and index wording.
    fake.book.place_offer(
        offer_id="off-pro-open",
        grade="professional-open",
        owner=ws.id,
        provider="chutes",
        model="z-ai/glm-5.2",
        limit_bps=8_500,
        max_concurrency=10,
    )

    resp = client.get("/provider/chutes/offers")
    assert resp.status_code == 200
    soup = _assert_no_inline_script_style_or_handlers(resp.text)

    # Index tiles show each plain grade's index once (never duplicated for open grades).
    top_tiles = soup.select("main section.panel")[0].select(".metric .label")
    assert [el.get_text(strip=True) for el in top_tiles] == [
        "Advanced index today",
        "Professional index today",
        "Efficient index today",
        "Pool fee",
    ]

    # Open-grade offer card shows "Professional (open) grade" pill and "Professional index" limit.
    offer_card = soup.select_one("main article.panel")
    assert offer_card is not None
    card_text = offer_card.get_text(" ", strip=True)
    assert "Professional (open) grade" in card_text
    assert "85% of the Professional index" in card_text
    assert "Professional (open) index" not in card_text

    # Confidential provider sees both plain and open grades with their titles and the open-grade help sentence.
    create_form = soup.find("form", attrs={"action": "/provider/chutes/offers"})
    assert create_form is not None
    assert (
        "Open grades are for buyers who accept any provider. "
        "The others are for confidential providers only."
    ) in create_form.get_text(" ", strip=True)
    choice_select = create_form.find("select", attrs={"name": "choice"})
    assert choice_select is not None
    option_pairs = [
        (str(opt.get("value")), opt.get_text(" ", strip=True))
        for opt in choice_select.find_all("option")
    ]
    option_map = dict(option_pairs)
    assert "advanced|moonshotai/kimi-k3" in option_map
    assert "advanced-open|moonshotai/kimi-k3" in option_map
    assert option_map["advanced|moonshotai/kimi-k3"].endswith(", Advanced grade")
    assert option_map["advanced-open|moonshotai/kimi-k3"].endswith(", Advanced (open) grade")
    assert "professional|z-ai/glm-5.2" in option_map
    assert "professional-open|z-ai/glm-5.2" in option_map
    assert option_map["professional-open|z-ai/glm-5.2"].endswith(", Professional (open) grade")
    assert "efficient|deepseek/deepseek-v4-flash-0731" in option_map
    assert "efficient-open|deepseek/deepseek-v4-flash-0731" in option_map
    assert option_map["efficient-open|deepseek/deepseek-v4-flash-0731"].endswith(", Efficient (open) grade")

    # Non-confidential provider (deepinfra) sees only open-grade options, never plain confidential grades.
    resp_open_only = client.get("/provider/deepinfra/offers")
    assert resp_open_only.status_code == 200
    soup_open_only = _assert_no_inline_script_style_or_handlers(resp_open_only.text)
    open_form = soup_open_only.find("form", attrs={"action": "/provider/deepinfra/offers"})
    assert open_form is not None
    open_select = open_form.find("select", attrs={"name": "choice"})
    assert open_select is not None
    open_values = [str(opt.get("value")) for opt in open_select.find_all("option")]
    assert open_values
    assert all(val.split("|", 1)[0].endswith("-open") for val in open_values)
    assert "advanced-open|moonshotai/kimi-k3" in open_values

    # Statement shows "Professional (open)" while CSV carries raw "professional-open".
    fake.views.fills[(ws.id, "chutes")] = [
        make_seller_fill(grant_id="grant-open-1", grade="professional-open")
    ]
    stmt_resp = client.get(f"/provider/chutes/pool?account={ws.id}&days=30")
    assert stmt_resp.status_code == 200
    stmt_soup = _assert_no_inline_script_style_or_handlers(stmt_resp.text)
    fills_table = stmt_soup.select("main table.leaderboard-table")[1]
    assert "Professional (open)" in fills_table.select("tbody tr")[0].get_text(" ", strip=True)

    csv_resp = client.get(f"/provider/chutes/pool.csv?account={ws.id}&days=30")
    assert csv_resp.status_code == 200
    csv_rows = list(csv.DictReader(io.StringIO(csv_resp.text)))
    assert len(csv_rows) == 1
    assert csv_rows[0]["grade"] == "professional-open"
