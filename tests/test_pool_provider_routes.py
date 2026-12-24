"""Route tests for the Pool provider portal (``routes/provider_pool.py``)."""

from __future__ import annotations

import csv
import inspect
import io
import logging
import re
from datetime import UTC, date, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import psycopg
import psycopg_pool
import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from tests.conftest import FROZEN_POOL_GRADES
from tests.pool_fakes import FakeExchange, make_seller_day, make_seller_fill
from trusted_router import pool_portal, storage_rate_limits
from trusted_router.config import Settings, parse_auction_allowed_workspaces
from trusted_router.main import create_app
from trusted_router.routes import provider_pool
from trusted_router.storage import STORE
from trusted_router.storage_models import AuthSession, User, Workspace
from trusted_router.token_auction import offerable
from trusted_router.token_auction import service as auction_service
from trusted_router.token_auction.book import RuleError
from trusted_router.token_auction.lifecycle import (
    OFFER_PAUSED_FOR_ERRORS,
    GrantStatus,
    OfferStatus,
)
from trusted_router.token_auction.service import AuctionUnavailable
from trusted_router.token_auction.views import ViewTimeout, ViewUnavailable

# Portal behaviour, not grade data: see FROZEN_POOL_GRADES in tests/conftest.py.
pytestmark = pytest.mark.usefixtures("frozen_pool_grades")

_ORIGIN = {"Origin": "http://testserver"}


def _make_client(
    *,
    auction_enabled: bool = True,
    service_surface: str = "combined",
    rate_limit_enabled: bool = False,
    **settings_overrides: object,
) -> TestClient:
    extra: dict[str, object] = {}
    if auction_enabled and "auction_database_url" not in settings_overrides:
        extra["auction_database_url"] = "postgresql://auction:pw@127.0.0.1:1/auction"
    settings_overrides.setdefault("auction_selling_providers", "chutes,tinfoil,privatemode")
    settings = Settings(
        _env_file=None,
        environment="test",
        service_surface=service_surface,
        auction_enabled=auction_enabled,
        rate_limit_enabled=rate_limit_enabled,
        **extra,
        **settings_overrides,
    )
    app = create_app(settings, configure_store_arg=False, init_observability=False)
    return TestClient(app, raise_server_exceptions=False)


def _login(
    client: TestClient,
    email: str = "ops@chutes.example",
    *,
    state: str = "active",
) -> tuple[User, AuthSession, Workspace]:
    user = STORE.ensure_user(email, email=email, trial_credit_microdollars=0)
    raw, session = STORE.create_auth_session(
        user_id=user.id,
        provider="email",
        label=email,
        ttl_seconds=3600,
        state=state,
    )
    client.cookies.set("tr_session", raw)
    workspaces = STORE.list_workspaces_for_user(user.id)
    assert workspaces
    return user, session, workspaces[0]


def _csrf(session: AuthSession, user: User, provider: str) -> str:
    return pool_portal.pool_offers_csrf_token(session, user.id, provider)


def _install_fake_exchange(monkeypatch: pytest.MonkeyPatch, fake: FakeExchange) -> None:
    monkeypatch.setattr(pool_portal, "pool_exchange", lambda _settings: fake.as_exchange())
    monkeypatch.setattr(pool_portal, "utc_today", lambda: date(2026, 12, 7))


# --- C1: Feature switch, surfaces, OpenAPI exclusion, sync handlers ----------


def test_c1_routes_hidden_when_auction_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client(auction_enabled=False)
    user, session, ws = _login(client)
    STORE.grant_provider_access(user.id, "chutes", role="admin")
    tok = _csrf(session, user, "chutes")

    for path in (
        "/provider/chutes/offers",
        "/provider/chutes/pool",
        "/provider/chutes/pool.csv",
    ):
        assert client.get(path, follow_redirects=False).status_code == 404

    for path in (
        "/provider/chutes/offers",
        "/provider/chutes/offers/o1/turn-on",
        "/provider/chutes/offers/o1/pause",
        "/provider/chutes/offers/o1/withdraw",
        "/provider/chutes/offers/o1/limit",
        "/provider/chutes/offers/o1/capacity",
    ):
        resp = client.post(
            path,
            data={"csrf_token": tok, "workspace_id": ws.id},
            headers=_ORIGIN,
            follow_redirects=False,
        )
        assert resp.status_code == 404


@pytest.mark.parametrize("surface", ["public", "actions", "internal", "observer"])
def test_c1_routes_not_mounted_on_non_control_surfaces(surface: str) -> None:
    client = _make_client(auction_enabled=True, service_surface=surface)
    assert client.get("/provider/chutes/offers", follow_redirects=False).status_code == 404
    assert client.get("/provider/chutes/pool", follow_redirects=False).status_code == 404
    assert client.get("/provider/chutes/pool.csv", follow_redirects=False).status_code == 404


@pytest.mark.parametrize("surface", ["combined", "control"])
def test_c1_routes_mounted_on_control_and_combined_excluded_from_schema_and_sync(
    surface: str,
) -> None:
    settings = Settings(
        _env_file=None,
        environment="test",
        service_surface=surface,
        auction_enabled=True,
        auction_database_url="postgresql://auction:pw@127.0.0.1:1/auction",
    )
    app = create_app(settings, configure_store_arg=False, init_observability=False)

    pool_routes = [
        route
        for route in app.routes
        if getattr(route, "path", "").startswith("/provider/{provider}/")
    ]
    paths = {(m, r.path) for r in pool_routes for m in getattr(r, "methods", set())}
    assert paths == {
        ("GET", "/provider/{provider}/offers"),
        ("POST", "/provider/{provider}/offers"),
        ("POST", "/provider/{provider}/offers/{offer_id:path}/turn-on"),
        ("POST", "/provider/{provider}/offers/{offer_id:path}/pause"),
        ("POST", "/provider/{provider}/offers/{offer_id:path}/withdraw"),
        ("POST", "/provider/{provider}/offers/{offer_id:path}/limit"),
        ("POST", "/provider/{provider}/offers/{offer_id:path}/capacity"),
        ("GET", "/provider/{provider}/pool"),
        ("GET", "/provider/{provider}/pool.csv"),
    }
    for route in pool_routes:
        assert getattr(route, "include_in_schema", True) is False
        assert not inspect.iscoroutinefunction(route.endpoint)

    assert not inspect.iscoroutinefunction(provider_pool.require_provider_pool_context)
    assert not inspect.iscoroutinefunction(provider_pool.require_provider_pool_post_context)
    openapi_paths = set(app.openapi().get("paths", {}).keys())
    assert not any(p.startswith("/provider/") for p in openapi_paths)


# --- C2: Auth, rate limit, exact provider grant, only admins change offers ---


def test_c2_unauthenticated_and_non_active_sessions_redirect_to_signin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()

    # No cookie.
    for path in ("/provider/chutes/offers", "/provider/chutes/pool", "/provider/chutes/pool.csv"):
        resp = client.get(path, follow_redirects=False)
        assert resp.status_code == 302
        assert resp.headers["location"] == "/?reason=signin&next=/provider"

    # Unknown cookie.
    client.cookies.set("tr_session", "trsess-v1-does-not-exist")
    resp = client.get("/provider/chutes/offers", follow_redirects=False)
    assert resp.status_code == 302
    assert resp.headers["location"] == "/?reason=signin&next=/provider"

    # Non-active session (pending_email).
    user, _sess, _ws = _login(client, "pending@chutes.example", state="pending_email")
    STORE.grant_provider_access(user.id, "chutes", role="admin")
    resp = client.get("/provider/chutes/offers", follow_redirects=False)
    assert resp.status_code == 302
    assert resp.headers["location"] == "/?reason=signin&next=/provider"

    # Disabled user.
    user2, _sess2, _ws2 = _login(client, "disabled@chutes.example")
    STORE.grant_provider_access(user2.id, "chutes", role="admin")
    STORE.close_user_account(user2.id)
    resp = client.get("/provider/chutes/offers", follow_redirects=False)
    assert resp.status_code == 302
    assert resp.headers["location"] == "/?reason=signin&next=/provider"


def test_c2_provider_grant_exact_match_and_uniform_404(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    user, session, ws = _login(client)
    json_accept = {"Accept": "application/json"}

    # No grant at all -> 404 Not Found.
    r_none = client.get("/provider/chutes/offers", headers=json_accept)
    assert r_none.status_code == 404
    assert r_none.json()["error"]["message"] == "Not Found"

    # Grant for chutes only -> other provider, wrong case, and nonexistent provider all give identical 404.
    STORE.grant_provider_access(user.id, "chutes", role="viewer")
    for path in (
        "/provider/tinfoil/offers",
        "/provider/Chutes/offers",
        "/provider/no-such-provider/offers",
        "/provider/tinfoil/pool",
        "/provider/tinfoil/pool.csv",
    ):
        resp = client.get(path, headers=json_accept)
        assert resp.status_code == 404
        assert resp.json()["error"]["message"] == "Not Found"

    # Holding a grant for an invented provider slug absent from catalog PROVIDERS
    # still returns the exact same 404 on every GET and POST, with no book calls.
    invented = "invented-not-in-catalog"
    STORE.grant_provider_access(user.id, invented, role="admin")
    invented_tok = _csrf(session, user, invented)
    fake.book.calls.clear()
    fake.book.mutating_calls.clear()

    for path in (
        f"/provider/{invented}/offers",
        f"/provider/{invented}/pool",
        f"/provider/{invented}/pool.csv",
    ):
        resp = client.get(path, headers=json_accept, follow_redirects=False)
        assert resp.status_code == 404
        assert resp.text == r_none.text

    for path, extra in (
        (
            f"/provider/{invented}/offers",
            {
                "choice": "advanced|moonshotai/kimi-k3",
                "limit_kind": "percent",
                "limit_percent": "80",
                "max_concurrency": "5",
                "workspace_id": ws.id,
            },
        ),
        (f"/provider/{invented}/offers/off-1/turn-on", {}),
        (f"/provider/{invented}/offers/off-1/pause", {}),
        (f"/provider/{invented}/offers/off-1/withdraw", {}),
        (f"/provider/{invented}/offers/off-1/limit", {"limit_kind": "percent", "limit_percent": "50"}),
        (f"/provider/{invented}/offers/off-1/capacity", {"max_concurrency": "1"}),
    ):
        resp = client.post(
            path,
            data={"csrf_token": invented_tok, **extra},
            headers={**_ORIGIN, **json_accept},
            follow_redirects=False,
        )
        assert resp.status_code == 404
        assert resp.text == r_none.text

    assert fake.book.calls == []
    assert fake.views.offers_calls == []
    assert fake.views.fills_calls == []
    assert fake.views.daily_calls == []


_VIEWER_REFUSED = "Only an admin of this provider can change its Pool offers."


def _offer_post_paths(offer_id: str) -> list[str]:
    return [
        "/provider/chutes/offers",
        f"/provider/chutes/offers/{offer_id}/turn-on",
        f"/provider/chutes/offers/{offer_id}/pause",
        f"/provider/chutes/offers/{offer_id}/withdraw",
        f"/provider/chutes/offers/{offer_id}/limit",
        f"/provider/chutes/offers/{offer_id}/capacity",
    ]


@pytest.mark.parametrize("status", [OfferStatus.LIVE, OfferStatus.PAUSED, OfferStatus.SUSPENDED])
def test_c2_viewer_role_sees_offers_but_cannot_change_them(
    monkeypatch: pytest.MonkeyPatch, status: OfferStatus
) -> None:
    """A viewer grant reads the offers page, the statement and the CSV, but
    every action is refused (403) and changes nothing, even with a valid
    confirmation token for a workspace the viewer manages; the page shows no
    forms and no token."""
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    user, session, ws = _login(client)
    STORE.grant_provider_access(user.id, "chutes", role="viewer")
    offer = fake.book.place_offer(
        offer_id="off-viewed",
        grade="advanced",
        owner=ws.id,
        provider="chutes",
        model="moonshotai/kimi-k3",
        limit_bps=8_500,
        max_concurrency=10,
    )
    if status is OfferStatus.LIVE:
        fake.book.resume_offer(offer.offer_id)
    elif status is OfferStatus.SUSPENDED:
        fake.book.suspend_offer(offer.offer_id)
    assert fake.book.offers[offer.offer_id].status is status
    tok = _csrf(session, user, "chutes")
    offers_before = dict(fake.book.offers)
    fake.book.mutating_calls.clear()

    page = client.get("/provider/chutes/offers")
    assert page.status_code == 200
    html = page.text
    for action in ("/turn-on", "/pause", "/withdraw", "/limit", "/capacity"):
        assert f'action="/provider/chutes/offers/off-viewed{action}"' not in html
    assert 'action="/provider/chutes/offers"' not in html
    assert 'name="csrf_token"' not in html
    assert tok not in html
    assert "Only its admins can change them; you can view them." in html
    assert "Only an admin of chutes can offer a model." in html
    assert "kimi-k3" in html  # the offer itself is still shown
    assert "You can still withdraw it." not in html  # no action is offered to a viewer
    if status is OfferStatus.SUSPENDED:
        assert "Suspended by the exchange" in html
    assert client.get("/provider/chutes/pool").status_code == 200
    assert client.get("/provider/chutes/pool.csv").status_code == 200

    for path in _offer_post_paths(offer.offer_id):
        resp = client.post(
            path,
            data={
                "csrf_token": tok,
                "choice": "advanced|moonshotai/kimi-k3",
                "limit_kind": "percent",
                "limit_percent": "80",
                "max_concurrency": "12",
                "workspace_id": ws.id,
            },
            headers=_ORIGIN,
            follow_redirects=False,
        )
        assert resp.status_code == 403, path
        assert resp.json()["error"]["message"] == _VIEWER_REFUSED
        assert fake.book.offers == offers_before
        assert fake.book.mutating_calls == []


def test_c2_admin_role_has_full_write_access(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    user, session, ws = _login(client)
    STORE.grant_provider_access(user.id, "chutes", role="admin")
    tok = _csrf(session, user, "chutes")

    page = client.get("/provider/chutes/offers")
    assert page.status_code == 200
    assert 'action="/provider/chutes/offers"' in page.text
    assert tok in page.text
    assert "Only its admins can change them." in page.text

    r_create = client.post(
        "/provider/chutes/offers",
        data={
            "csrf_token": tok,
            "choice": "advanced|moonshotai/kimi-k3",
            "limit_kind": "percent",
            "limit_percent": "80",
            "max_concurrency": "12",
            "workspace_id": ws.id,
        },
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert r_create.status_code == 303
    assert r_create.headers["location"] == "/provider/chutes/offers?saved=created"
    offer_id = next(iter(fake.book.offers))

    page = client.get("/provider/chutes/offers")
    for action in ("/turn-on", "/withdraw", "/limit", "/capacity"):
        assert f'action="/provider/chutes/offers/{offer_id}{action}"' in page.text

    r_on = client.post(
        f"/provider/chutes/offers/{offer_id}/turn-on",
        data={"csrf_token": tok},
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert r_on.status_code == 303
    assert fake.book.offers[offer_id].status is OfferStatus.LIVE

    assert client.get("/provider/chutes/pool").status_code == 200
    assert client.get("/provider/chutes/pool.csv").status_code == 200


def test_c2_role_is_per_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    """An admin grant for one provider does not let its holder change another
    provider's offers where the grant is only viewer."""
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    user, session, ws = _login(client)
    STORE.grant_provider_access(user.id, "tinfoil", role="admin")
    STORE.grant_provider_access(user.id, "chutes", role="viewer")
    offer = fake.book.place_offer(
        offer_id="off-chutes",
        grade="advanced",
        owner=ws.id,
        provider="chutes",
        model="moonshotai/kimi-k3",
        limit_bps=8_500,
        max_concurrency=10,
    )
    tinfoil_offer = fake.book.place_offer(
        offer_id="off-tinfoil",
        grade="advanced",
        owner=ws.id,
        provider="tinfoil",
        model="moonshotai/kimi-k3",
        limit_bps=8_500,
        max_concurrency=10,
    )
    fake.book.mutating_calls.clear()
    resp = client.post(
        f"/provider/chutes/offers/{offer.offer_id}/turn-on",
        data={"csrf_token": _csrf(session, user, "chutes")},
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert resp.status_code == 403
    assert resp.json()["error"]["message"] == _VIEWER_REFUSED
    assert fake.book.offers[offer.offer_id].status is OfferStatus.PAUSED
    assert fake.book.mutating_calls == []
    chutes_page = client.get("/provider/chutes/offers")
    tinfoil_page = client.get("/provider/tinfoil/offers")
    assert chutes_page.status_code == tinfoil_page.status_code == 200
    assert "kimi-k3" in chutes_page.text
    assert 'name="csrf_token"' not in chutes_page.text
    assert f'action="/provider/tinfoil/offers/{tinfoil_offer.offer_id}/withdraw"' in tinfoil_page.text
    assert 'name="csrf_token"' in tinfoil_page.text


def test_c2_authenticated_rate_limit_enforced(monkeypatch: pytest.MonkeyPatch) -> None:
    # All three requests must land in one window. With the real clock, a run
    # that crosses a minute between them correctly gets a fresh window and 200.
    monkeypatch.setattr(
        storage_rate_limits,
        "utcnow",
        lambda: datetime(2026, 7, 14, 20, 48, 30, tzinfo=UTC),
    )
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client(rate_limit_enabled=True, rate_limit_key_per_window=2)
    user, _session, _ws = _login(client)
    STORE.grant_provider_access(user.id, "chutes", role="viewer")

    assert client.get("/provider/chutes/offers").status_code == 200
    assert client.get("/provider/chutes/offers").status_code == 200
    assert client.get("/provider/chutes/offers").status_code == 429


# --- C3: POST check order (same-origin -> C2 -> CSRF) ------------------------


def test_c3_post_check_order_and_csrf_binding(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    user, session, ws = _login(client)
    STORE.grant_provider_access(user.id, "chutes", role="admin")
    STORE.grant_provider_access(user.id, "tinfoil", role="admin")

    offer = fake.book.place_offer(
        offer_id="off-1",
        grade="advanced",
        owner=ws.id,
        provider="chutes",
        model="moonshotai/kimi-k3",
        limit_bps=8_500,
        max_concurrency=10,
    )
    valid_tok = _csrf(session, user, "chutes")
    other_provider_tok = _csrf(session, user, "tinfoil")

    post_paths = [
        "/provider/chutes/offers",
        f"/provider/chutes/offers/{offer.offer_id}/turn-on",
        f"/provider/chutes/offers/{offer.offer_id}/pause",
        f"/provider/chutes/offers/{offer.offer_id}/withdraw",
        f"/provider/chutes/offers/{offer.offer_id}/limit",
        f"/provider/chutes/offers/{offer.offer_id}/capacity",
    ]
    mutation_fields = {
        "choice": "professional|z-ai/glm-5.2",
        "limit_kind": "percent",
        "limit_percent": "90",
        "max_concurrency": "5",
        "workspace_id": ws.id,
    }

    offers_before = dict(fake.book.offers)
    fake.book.calls.clear()
    fake.book.mutating_calls.clear()

    # 1. Cross-origin / missing Origin fails BEFORE auth (even with no cookie) and mutates nothing.
    anon = _make_client()
    for path in post_paths:
        resp = anon.post(
            path,
            data={"csrf_token": valid_tok, **mutation_fields},
            follow_redirects=False,
        )
        assert resp.status_code == 403
        assert resp.json()["error"]["message"] == "Same-origin request required."
        assert fake.book.offers == offers_before
        assert fake.book.mutating_calls == []

        resp_evil = client.post(
            path,
            data={"csrf_token": valid_tok, **mutation_fields},
            headers={"Origin": "https://evil.example"},
            follow_redirects=False,
        )
        assert resp_evil.status_code == 403
        assert fake.book.offers == offers_before
        assert fake.book.mutating_calls == []

    # 2. Same-origin without session hits C2 (302), BEFORE CSRF.
    for path in post_paths:
        resp = anon.post(
            path,
            data={"csrf_token": valid_tok, **mutation_fields},
            headers=_ORIGIN,
            follow_redirects=False,
        )
        assert resp.status_code == 302
        assert resp.headers["location"] == "/?reason=signin&next=/provider"
        assert fake.book.offers == offers_before
        assert fake.book.mutating_calls == []

    # 2b. Same-origin for ungranted provider or user with no grant at all hits C2 (404), BEFORE CSRF.
    no_grant_client = _make_client()
    no_grant_user, no_grant_session, no_grant_ws = _login(no_grant_client, "nogrant@example.com")
    no_grant_tok = _csrf(no_grant_session, no_grant_user, "chutes")
    for path in post_paths:
        resp_no_grant = no_grant_client.post(
            path,
            data={
                "csrf_token": no_grant_tok,
                **mutation_fields,
                "workspace_id": no_grant_ws.id,
            },
            headers=_ORIGIN,
            follow_redirects=False,
        )
        assert resp_no_grant.status_code == 404
        assert fake.book.offers == offers_before
        assert fake.book.mutating_calls == []

    resp_ungranted = client.post(
        "/provider/privatemode/offers",
        data={**mutation_fields},
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert resp_ungranted.status_code == 404
    assert fake.book.offers == offers_before
    assert fake.book.mutating_calls == []

    # 2c. A viewer grant is refused (403) after C2 and BEFORE CSRF: with a valid
    # token or a bad one, the answer names the role, and nothing changes.
    viewer_client = _make_client()
    viewer_user, viewer_session, viewer_ws = _login(viewer_client, "viewer@chutes.example")
    STORE.grant_provider_access(viewer_user.id, "chutes", role="viewer")
    viewer_tok = _csrf(viewer_session, viewer_user, "chutes")
    for path in post_paths:
        for tok in (viewer_tok, "", "0" * 64):
            resp_viewer = viewer_client.post(
                path,
                data={"csrf_token": tok, **mutation_fields, "workspace_id": viewer_ws.id},
                headers=_ORIGIN,
                follow_redirects=False,
            )
            assert resp_viewer.status_code == 403
            assert resp_viewer.json()["error"]["message"] == _VIEWER_REFUSED
            assert fake.book.offers == offers_before
            assert fake.book.mutating_calls == []

    # 3. Missing, wrong, or wrong-provider CSRF token -> 403 with exact detail, changes nothing.
    for path in post_paths:
        for bad_tok in ("", "0" * 64, other_provider_tok):
            resp = client.post(
                path,
                data={"csrf_token": bad_tok, **mutation_fields},
                headers=_ORIGIN,
                follow_redirects=False,
            )
            assert resp.status_code == 403
            assert resp.json()["error"]["message"] == "Invalid confirmation. Reload the page and try again."
            assert fake.book.offers == offers_before
            assert fake.book.mutating_calls == []

    # 3b. Token from another session of the same user is rejected and mutates nothing.
    _raw2, session2 = STORE.create_auth_session(
        user_id=user.id,
        provider="email",
        label="other-sess",
        ttl_seconds=3600,
    )
    other_session_tok = _csrf(session2, user, "chutes")
    for path in post_paths:
        resp_other_sess = client.post(
            path,
            data={"csrf_token": other_session_tok, **mutation_fields},
            headers=_ORIGIN,
            follow_redirects=False,
        )
        assert resp_other_sess.status_code == 403
        assert fake.book.offers == offers_before
        assert fake.book.mutating_calls == []

    # Complete stored offers and mutating calls are unchanged.
    assert fake.book.offers == offers_before
    assert fake.book.mutating_calls == []


# --- C5 & C7: Create offer ---------------------------------------------------


def test_c5_create_offer_percent_and_fixed_price_and_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    user, session, ws = _login(client)
    STORE.grant_provider_access(user.id, "chutes", role="admin")
    tok = _csrf(session, user, "chutes")

    # Another workspace where user is only a plain member (cannot manage).
    other_owner = STORE.ensure_user("boss@chutes.example", email="boss@chutes.example", trial_credit_microdollars=0)
    member_ws = STORE.list_workspaces_for_user(other_owner.id)[0]
    STORE.add_members(member_ws.id, [user.email or ""], role="member")

    # 1. Percent offer succeeds, starts paused, reveal_provider defaults False.
    r1 = client.post(
        "/provider/chutes/offers",
        data={
            "csrf_token": tok,
            "choice": "advanced|moonshotai/kimi-k3",
            "limit_kind": "percent",
            "limit_percent": "85.5%",
            "limit_price": "ignored-garbage",
            "max_concurrency": "24",
            "workspace_id": ws.id,
        },
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert r1.status_code == 303
    assert r1.headers["location"] == "/provider/chutes/offers?saved=created"
    assert r1.headers["cache-control"] == "private, no-store"
    assert r1.headers["referrer-policy"] == "same-origin"
    o1 = next(iter(fake.book.offers.values()))
    assert o1.grade == "advanced"
    assert o1.provider == "chutes"
    assert o1.model == "moonshotai/kimi-k3"
    assert o1.owner == ws.id
    assert o1.status is OfferStatus.PAUSED
    assert o1.limit_bps == 8_550
    assert o1.limit_price is None
    assert o1.max_concurrency == 24
    assert o1.reveal_provider is False

    # 2. Duplicate active offer -> ConflictError -> ?error=conflict.
    r_dup = client.post(
        "/provider/chutes/offers",
        data={
            "csrf_token": tok,
            "choice": "advanced|moonshotai/kimi-k3",
            "limit_kind": "percent",
            "limit_percent": "80",
            "max_concurrency": "5",
            "workspace_id": ws.id,
        },
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert r_dup.status_code == 303
    assert r_dup.headers["location"] == "/provider/chutes/offers?error=conflict"
    page_dup = client.get(r_dup.headers["location"])
    assert (
        "This provider already has an offer for that model in that grade. "
        "Change the one listed below."
    ) in page_dup.text

    # 3. Fixed-price offer with reveal_provider="yes" succeeds.
    r2 = client.post(
        "/provider/chutes/offers",
        data={
            "csrf_token": tok,
            "choice": "professional|z-ai/glm-5.2",
            "limit_kind": "price",
            "limit_percent": "ignored-garbage",
            "limit_price": "$0.25",
            "max_concurrency": "0",
            "reveal_provider": "yes",
            "workspace_id": ws.id,
        },
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert r2.status_code == 303
    assert r2.headers["location"] == "/provider/chutes/offers?saved=created"
    o2 = next(o for o in fake.book.offers.values() if o.model == "z-ai/glm-5.2")
    assert o2.limit_price == 25_000_000
    assert o2.limit_bps is None
    assert o2.max_concurrency == 0
    assert o2.reveal_provider is True

    # 4. Spoofed / non-offerable choices are refused.
    for bad_choice in (
        "",
        "professional|moonshotai/kimi-k3",  # wrong grade for kimi-k3
        "professional|deepseek/deepseek-v4.1-flash-1017",  # tinfoil's model, not chutes'
        "advanced|openai/gpt-5.5",  # not offerable
        "efficient|deepseek/deepseek-v4-flash-0731",  # held Chutes deployment
        "efficient-open|deepseek/deepseek-v4-flash-0731",
    ):
        r = client.post(
            "/provider/chutes/offers",
            data={
                "csrf_token": tok,
                "choice": bad_choice,
                "limit_kind": "percent",
                "limit_percent": "80",
                "max_concurrency": "5",
                "workspace_id": ws.id,
            },
            headers=_ORIGIN,
            follow_redirects=False,
        )
        assert r.status_code == 303
        assert r.headers["location"] == "/provider/chutes/offers?error=choice"
    assert (
        "Choose one of the models listed for this provider."
        in client.get("/provider/chutes/offers?error=choice").text
    )

    # 5. Bad limit, bad capacity, unmanaged workspace.
    valid_choice = "professional-open|z-ai/glm-5.2"
    r_lim = client.post(
        "/provider/chutes/offers",
        data={
            "csrf_token": tok,
            "choice": valid_choice,
            "limit_kind": "percent",
            "limit_percent": "-5",
            "max_concurrency": "5",
            "workspace_id": ws.id,
        },
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert r_lim.headers["location"] == "/provider/chutes/offers?error=limit"

    r_cap = client.post(
        "/provider/chutes/offers",
        data={
            "csrf_token": tok,
            "choice": valid_choice,
            "limit_kind": "percent",
            "limit_percent": "80",
            "max_concurrency": "1.5",
            "workspace_id": ws.id,
        },
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert r_cap.headers["location"] == "/provider/chutes/offers?error=capacity"

    r_ws = client.post(
        "/provider/chutes/offers",
        data={
            "csrf_token": tok,
            "choice": valid_choice,
            "limit_kind": "percent",
            "limit_percent": "80",
            "max_concurrency": "5",
            "workspace_id": member_ws.id,
        },
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert r_ws.headers["location"] == "/provider/chutes/offers?error=workspace"

    # 6. C7 workspace allowlist blocks disallowed account.
    monkeypatch.setattr(pool_portal, "selling_allowed", lambda _s, _p, wid: wid != ws.id)
    r_denied = client.post(
        "/provider/chutes/offers",
        data={
            "csrf_token": tok,
            "choice": valid_choice,
            "limit_kind": "percent",
            "limit_percent": "80",
            "max_concurrency": "5",
            "workspace_id": ws.id,
        },
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert r_denied.headers["location"] == "/provider/chutes/offers?error=workspace_not_allowed"
    assert "Pool is not open to this account yet." in client.get(r_denied.headers["location"]).text

    # 7. Grade not yet open in exchange DB -> ?error=grade_closed.
    monkeypatch.setattr(pool_portal, "selling_allowed", lambda _s, _p, _wid: True)
    fake.book.grades.discard("professional-open")
    r_closed = client.post(
        "/provider/chutes/offers",
        data={
            "csrf_token": tok,
            "choice": valid_choice,
            "limit_kind": "percent",
            "limit_percent": "80",
            "max_concurrency": "5",
            "workspace_id": ws.id,
        },
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert r_closed.headers["location"] == "/provider/chutes/offers?error=grade_closed"


# --- C6: Offer mutations, ownership isolation, and error mapping -------------


def test_c6_offer_lifecycle_and_ownership_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    user, session, ws = _login(client)
    STORE.grant_provider_access(user.id, "chutes", role="admin")
    tok = _csrf(session, user, "chutes")

    chutes_offer = fake.book.place_offer(
        offer_id="off-chutes",
        grade="advanced",
        owner=ws.id,
        provider="chutes",
        model="moonshotai/kimi-k3",
        limit_bps=8_500,
        max_concurrency=10,
    )
    tinfoil_offer = fake.book.place_offer(
        offer_id="off-tinfoil",
        grade="professional",
        owner=ws.id,
        provider="tinfoil",
        model="deepseek/deepseek-v4.1-flash-1017",
        limit_bps=9_000,
        max_concurrency=8,
    )

    # The same provider grant does not grant management of another payout account.
    other = fake.book.place_offer(
        offer_id="off-chutes-other", grade="professional", owner="other-workspace",
        provider="chutes", model="deepseek/deepseek-v4.1-flash-1017", limit_bps=9000,
        max_concurrency=8,
    )
    # Cross-provider offer_id returns 404 on every mutation route and leaves all offers untouched.
    offers_before = dict(fake.book.offers)
    mutating_before = list(fake.book.mutating_calls)
    for action, extra in (
        ("turn-on", {}),
        ("pause", {}),
        ("withdraw", {}),
        ("limit", {"limit_kind": "percent", "limit_percent": "50"}),
        ("capacity", {"max_concurrency": "1"}),
    ):
        denied = client.post(
            f"/provider/chutes/offers/{other.offer_id}/{action}",
            data={"csrf_token": tok, **extra}, headers=_ORIGIN, follow_redirects=False,
        )
        assert denied.status_code == 404
        resp = client.post(
            f"/provider/chutes/offers/{tinfoil_offer.offer_id}/{action}",
            data={"csrf_token": tok, **extra},
            headers=_ORIGIN,
            follow_redirects=False,
        )
        assert resp.status_code == 404
        assert resp.json()["error"]["message"] == "Not Found"
        assert fake.book.offers == offers_before
        assert fake.book.mutating_calls == mutating_before

    # Unknown and overlong offer_ids also return 404.
    assert (
        client.post(
            "/provider/chutes/offers/no-such-offer/turn-on",
            data={"csrf_token": tok},
            headers=_ORIGIN,
            follow_redirects=False,
        ).status_code
        == 404
    )
    assert (
        client.post(
            f"/provider/chutes/offers/{'x' * 300}/turn-on",
            data={"csrf_token": tok},
            headers=_ORIGIN,
            follow_redirects=False,
        ).status_code
        == 404
    )

    # Turn on -> LIVE.
    r_on = client.post(
        f"/provider/chutes/offers/{chutes_offer.offer_id}/turn-on",
        data={"csrf_token": tok},
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert r_on.status_code == 303
    assert r_on.headers["location"] == "/provider/chutes/offers?saved=turned_on"
    assert fake.book.offers["off-chutes"].status is OfferStatus.LIVE

    # Pause -> PAUSED.
    r_pause = client.post(
        f"/provider/chutes/offers/{chutes_offer.offer_id}/pause",
        data={"csrf_token": tok},
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert r_pause.headers["location"] == "/provider/chutes/offers?saved=paused"
    assert fake.book.offers["off-chutes"].status is OfferStatus.PAUSED

    # Overload-error pause clears when turned on again.
    fake.book.pause_offer("off-chutes", paused_for=OFFER_PAUSED_FOR_ERRORS)
    assert fake.book.offers["off-chutes"].paused_for == OFFER_PAUSED_FOR_ERRORS
    client.post(
        "/provider/chutes/offers/off-chutes/turn-on",
        data={"csrf_token": tok},
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert fake.book.offers["off-chutes"].status is OfferStatus.LIVE
    assert fake.book.offers["off-chutes"].paused_for == ""

    # Change limit bumps sequence; change capacity preserves sequence.
    seq_before_limit = fake.book.offers["off-chutes"].sequence
    r_lim = client.post(
        "/provider/chutes/offers/off-chutes/limit",
        data={"csrf_token": tok, "limit_kind": "price", "limit_price": "0.50"},
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert r_lim.headers["location"] == "/provider/chutes/offers?saved=limit"
    assert fake.book.offers["off-chutes"].limit_price == 50_000_000
    assert fake.book.offers["off-chutes"].limit_bps is None
    seq_after_limit = fake.book.offers["off-chutes"].sequence
    assert seq_after_limit > seq_before_limit

    r_cap = client.post(
        "/provider/chutes/offers/off-chutes/capacity",
        data={"csrf_token": tok, "max_concurrency": "32"},
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert r_cap.headers["location"] == "/provider/chutes/offers?saved=capacity"
    assert fake.book.offers["off-chutes"].max_concurrency == 32
    assert fake.book.offers["off-chutes"].sequence == seq_after_limit

    # Withdraw -> WITHDRAWN; subsequent mutations report ?error=offer_withdrawn.
    r_wd = client.post(
        "/provider/chutes/offers/off-chutes/withdraw",
        data={"csrf_token": tok},
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert r_wd.headers["location"] == "/provider/chutes/offers?saved=withdrawn"
    assert fake.book.offers["off-chutes"].status is OfferStatus.WITHDRAWN

    for action, extra in (
        ("turn-on", {}),
        ("pause", {}),
        ("limit", {"limit_kind": "percent", "limit_percent": "80"}),
        ("capacity", {"max_concurrency": "5"}),
    ):
        r_after = client.post(
            f"/provider/chutes/offers/off-chutes/{action}",
            data={"csrf_token": tok, **extra},
            headers=_ORIGIN,
            follow_redirects=False,
        )
        assert r_after.headers["location"] == "/provider/chutes/offers?error=offer_withdrawn"


def test_c6_turn_on_blocks_non_offerable_disallowed_and_suspended_while_allowing_withdraw(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    user, session, ws = _login(client)
    STORE.grant_provider_access(user.id, "chutes", role="admin")
    tok = _csrf(session, user, "chutes")

    # 1. Suspended offer refuses turn-on and pause, but withdraw succeeds.
    fake.book.place_offer(
        offer_id="off-susp",
        grade="advanced",
        owner=ws.id,
        provider="chutes",
        model="moonshotai/kimi-k3",
        limit_bps=8_500,
        max_concurrency=5,
    )
    fake.book.suspend_offer("off-susp")
    r_susp_on = client.post(
        "/provider/chutes/offers/off-susp/turn-on",
        data={"csrf_token": tok},
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert r_susp_on.headers["location"] == "/provider/chutes/offers?error=offer_suspended"
    r_susp_pause = client.post(
        "/provider/chutes/offers/off-susp/pause",
        data={"csrf_token": tok},
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert r_susp_pause.headers["location"] == "/provider/chutes/offers?error=offer_suspended"
    r_susp_wd = client.post(
        "/provider/chutes/offers/off-susp/withdraw",
        data={"csrf_token": tok},
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert r_susp_wd.headers["location"] == "/provider/chutes/offers?saved=withdrawn"

    # 2. Paused offer whose model is no longer offerable refuses turn-on (even before allowlist),
    #    and withdraw still succeeds.
    fake.book.place_offer(
        offer_id="off-stale",
        grade="professional",
        owner=ws.id,
        provider="chutes",
        model="z-ai/glm-5.2",
        limit_bps=8_500,
        max_concurrency=5,
    )
    monkeypatch.setattr(offerable, "offerable_pairs", lambda: ())
    monkeypatch.setattr(pool_portal, "selling_allowed", lambda _s, _p, _wid: False)
    r_stale = client.post(
        "/provider/chutes/offers/off-stale/turn-on",
        data={"csrf_token": tok},
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert r_stale.headers["location"] == "/provider/chutes/offers?error=not_offerable"
    assert (
        "This model can no longer be offered in this grade, so the offer cannot be turned on. Withdraw it."
        in client.get(r_stale.headers["location"]).text
    )
    assert fake.book.offers["off-stale"].status is OfferStatus.PAUSED
    assert (
        client.post(
            "/provider/chutes/offers/off-stale/withdraw",
            data={"csrf_token": tok},
            headers=_ORIGIN,
            follow_redirects=False,
        ).headers["location"]
        == "/provider/chutes/offers?saved=withdrawn"
    )

    # 3. Paused offer that IS offerable but whose owner workspace is not allowed refuses turn-on.
    monkeypatch.undo()
    _install_fake_exchange(monkeypatch, fake)
    # undo() also dropped the module's frozen grade lists; put them back.
    monkeypatch.setattr(offerable, "GRADE_MEMBERS", FROZEN_POOL_GRADES)
    monkeypatch.setattr(pool_portal, "selling_allowed", lambda _s, _p, _wid: False)
    fake.book.place_offer(
        offer_id="off-gated",
        grade="advanced",
        owner=ws.id,
        provider="chutes",
        model="moonshotai/kimi-k3",
        limit_bps=8_500,
        max_concurrency=5,
    )
    r_gated = client.post(
        "/provider/chutes/offers/off-gated/turn-on",
        data={"csrf_token": tok},
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert r_gated.headers["location"] == "/provider/chutes/offers?error=workspace_not_allowed"
    assert fake.book.offers["off-gated"].status is OfferStatus.PAUSED


# --- C9: Statement page, account selection, and cursor round-trip ------------


def test_c9_statement_account_selection_status_labels_and_cursor_roundtrip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    user, _session, ws1 = _login(client)
    ws2 = STORE.create_workspace(owner_user_id=user.id, name="Pool Settlement Account")
    STORE.grant_provider_access(user.id, "chutes", role="viewer")

    # Offer owned by ws2 makes ws2 the default account when ?account= is omitted.
    fake.book.place_offer(
        offer_id="off-ws2",
        grade="advanced",
        owner=ws2.id,
        provider="chutes",
        model="moonshotai/kimi-k3",
        limit_bps=8_500,
        max_concurrency=10,
    )

    base = datetime(2026, 12, 6, 18, 0, 0, 123456, tzinfo=UTC)
    # 55 settled fills in the period: page 1 has 50, page 2 has 5.
    fake.views.fills[(ws2.id, "chutes")] = [
        make_seller_fill(
            grant_id=f"grant-{i:03d}",
            created_at=base - timedelta(seconds=i),
            updated_at=base - timedelta(seconds=i) + timedelta(seconds=5),
            status=GrantStatus.SETTLED,
            charged_microdollars=1 if i == 0 else 1_000,
            earned_microdollars=1 if i == 0 else 945,
            fee_microdollars=0 if i == 0 else 55,
        )
        for i in range(55)
    ]
    fake.views.daily[(ws2.id, "chutes")] = [
        make_seller_day(
            day=date(2026, 12, 6),
            fills=2,
            delivered_requests=8,
            weighted_tokens=200_000,
            charged_microdollars=1,
            earned_microdollars=1,
            fee_microdollars=0,
        )
    ]

    r1 = client.get("/provider/chutes/pool")
    assert r1.status_code == 200
    assert r1.headers["cache-control"] == "private, no-store"
    assert r1.headers["referrer-policy"] == "same-origin"
    assert fake.views.daily_calls[-1] == (ws2.id, "chutes", 30, date(2026, 12, 7))
    assert fake.views.fills_calls[-1] == (ws2.id, "chutes", 50, None, 30, date(2026, 12, 7))

    # Settled status label and precise sub-cent formatting appear.
    for label in ("Settled", "$0.000001"):
        assert label in r1.text

    # Parse "Older fills" link and follow it -> exact last row cursor passed to view!
    soup = BeautifulSoup(r1.text, "html.parser")
    older_link = soup.find("a", string="Older fills")
    assert older_link is not None
    older_href = str(older_link["href"])
    qs = parse_qs(urlsplit(older_href).query)
    assert qs["account"] == [ws2.id]
    assert qs["days"] == ["30"]
    expected_last_ts = base - timedelta(seconds=49)
    assert qs["before_id"] == ["grant-049"]

    r2 = client.get(older_href)
    assert r2.status_code == 200
    assert fake.views.fills_calls[-1] == (
        ws2.id,
        "chutes",
        50,
        (expected_last_ts, "grant-049"),
        30,
        date(2026, 12, 7),
    )
    soup2 = BeautifulSoup(r2.text, "html.parser")
    assert soup2.find("a", string="Newest fills") is not None
    assert soup2.find("a", string="Older fills") is None  # only 5 rows on page 2

    # Explicit ?account= for ws1 works; foreign workspace -> 404.
    r_ws1 = client.get(f"/provider/chutes/pool?account={ws1.id}&days=7")
    assert r_ws1.status_code == 200
    assert fake.views.daily_calls[-1] == (ws1.id, "chutes", 7, date(2026, 12, 7))
    assert client.get("/provider/chutes/pool?account=foreign-ws").status_code == 404

    # Invalid days or malformed/half cursor -> 400.
    assert client.get("/provider/chutes/pool?days=0").status_code == 400
    assert client.get("/provider/chutes/pool?days=93").status_code == 400
    assert client.get("/provider/chutes/pool?before_at=2026-12-06T00:00:00Z").status_code == 400
    assert client.get("/provider/chutes/pool?before_id=grant-1").status_code == 400
    assert client.get("/provider/chutes/pool?before_at=2026-12-06T00:00:00&before_id=g1").status_code == 400


# --- C10: CSV download -------------------------------------------------------


def test_c10_csv_download_headers_columns_cutoff_and_paging(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    user, _session, ws = _login(client)
    STORE.grant_provider_access(user.id, "chutes", role="viewer")

    now = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    monkeypatch.setattr(pool_portal, "utc_today", lambda: now.date())
    # 205 recent settled fills (crosses the 200-row page boundary) + 3 fills older than 7 days.
    recent = [
        make_seller_fill(
            grant_id=f"recent-{i:03d}",
            clear_id=1000 + i,
            created_at=now - timedelta(minutes=i + 1),
            updated_at=now - timedelta(minutes=i),
        )
        for i in range(205)
    ]
    old = [
        make_seller_fill(
            grant_id=f"old-{i}",
            created_at=now - timedelta(days=10, minutes=i),
            updated_at=now - timedelta(days=10, minutes=i),
        )
        for i in range(3)
    ]
    fake.views.fills[(ws.id, "chutes")] = recent + old

    resp = client.get(f"/provider/chutes/pool.csv?account={ws.id}&days=7")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/csv")
    assert resp.headers["content-disposition"] == 'attachment; filename="trustedrouter-chutes-pool-7d.csv"'
    assert resp.headers["cache-control"] == "private, no-store"
    assert resp.headers["referrer-policy"] == "same-origin"
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["x-robots-tag"] == "noindex, nofollow"

    rows = list(csv.reader(io.StringIO(resp.text)))
    assert rows[0] == [
        "created_at",
        "settled_at",
        "updated_at",
        "grant_id",
        "clear_id",
        "grade",
        "model",
        "offer_id",
        "status",
        "requests_granted",
        "requests_delivered",
        "weighted_tokens",
        "price_microdollars_per_billion_weighted_tokens",
        "gross_microdollars",
        "fee_microdollars",
        "net_microdollars",
    ]
    assert len(rows) == 1 + 205
    assert rows[1][1] == pool_portal.format_iso_utc(recent[0].updated_at)
    assert rows[1][2] == pool_portal.format_iso_utc(recent[0].updated_at)
    assert rows[1][3] == "recent-000"
    assert rows[-1][3] == "recent-204"
    assert all(not r[3].startswith("old-") for r in rows[1:])

    # Invalid account or days.
    assert client.get("/provider/chutes/pool.csv?account=not-mine").status_code == 404
    assert client.get("/provider/chutes/pool.csv?days=0").status_code == 400
    assert client.get("/provider/chutes/pool.csv?days=93").status_code == 400


def test_c10_csv_enforces_100_page_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    user, _session, ws = _login(client)
    STORE.grant_provider_access(user.id, "chutes", role="viewer")

    now = datetime.now(UTC).replace(microsecond=0)
    calls = 0

    def _endless_fills(
        seller: str,
        provider: str,
        *,
        limit: int = 50,
        before: tuple[datetime, str] | None = None,
        days: int | None = None,
        today: date | None = None,
    ) -> tuple[object, ...]:
        nonlocal calls
        calls += 1
        base = now - timedelta(seconds=calls * 300)
        return tuple(
            make_seller_fill(
                grant_id=f"p{calls}-g{i:03d}",
                created_at=base - timedelta(seconds=i),
                updated_at=base - timedelta(seconds=i),
            )
            for i in range(limit)
        )

    monkeypatch.setattr(fake.views, "provider_fills", _endless_fills)
    resp = client.get(f"/provider/chutes/pool.csv?account={ws.id}&days=92")
    assert resp.status_code == 400
    assert resp.json()["error"]["message"] == "Too many fills for one download. Choose a shorter period."
    assert calls == 101


# --- 2B: Configured grade required for turn-on -------------------------------


def test_turn_on_blocked_when_offer_grade_is_not_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    # Only advanced and professional are configured; efficient is not.
    client = _make_client(auction_grades="advanced,professional")
    user, session, ws = _login(client)
    STORE.grant_provider_access(user.id, "chutes", role="admin")
    tok = _csrf(session, user, "chutes")

    fake.book.place_offer(
        offer_id="off-unconfigured",
        grade="efficient",
        owner=ws.id,
        provider="chutes",
        model="deepseek/deepseek-v4-flash-0731",
        limit_bps=8_500,
        max_concurrency=5,
    )

    # POST turn-on changes nothing and flashes the not-offerable sentence.
    r_on = client.post(
        "/provider/chutes/offers/off-unconfigured/turn-on",
        data={"csrf_token": tok},
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert r_on.status_code == 303
    assert r_on.headers["location"] == "/provider/chutes/offers?error=not_offerable"
    assert fake.book.offers["off-unconfigured"].status is OfferStatus.PAUSED

    # Page shows the blocking sentence (both in flash and in place of the button) and no turn-on button.
    page = client.get(r_on.headers["location"])
    assert page.status_code == 200
    expected = (
        "This model can no longer be offered in this grade, "
        "so the offer cannot be turned on. Withdraw it."
    )
    soup = BeautifulSoup(page.text, "html.parser")
    flash = soup.select_one(".console-flash")
    assert flash is not None
    assert flash.get_text(" ", strip=True) == expected
    article = soup.select_one("main article.panel")
    assert article is not None
    assert expected in article.get_text(" ", strip=True)
    assert article.find("form", attrs={"action": "/provider/chutes/offers/off-unconfigured/turn-on"}) is None


# --- 2C: RuleError refusal chosen by re-reading offer status -----------------


def test_rule_error_refusal_uses_offer_status_not_exception_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert not hasattr(provider_pool, "_rule_error_key")

    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    user, session, ws = _login(client)
    STORE.grant_provider_access(user.id, "chutes", role="admin")
    tok = _csrf(session, user, "chutes")

    # Opaque RuleError message containing neither "withdrawn" nor "suspended".
    fake.book.errors["pause_offer"] = RuleError("operation rejected by invariant 42")

    # 1. Withdrawn offer -> "This offer was withdrawn."
    o_wd = fake.book.place_offer(
        offer_id="off-wd",
        grade="advanced",
        owner=ws.id,
        provider="chutes",
        model="moonshotai/kimi-k3",
        limit_bps=8_500,
        max_concurrency=5,
    )
    fake.book.withdraw_offer(o_wd.offer_id)
    r_wd = client.post(
        "/provider/chutes/offers/off-wd/pause",
        data={"csrf_token": tok},
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert r_wd.status_code == 303
    assert r_wd.headers["location"] == "/provider/chutes/offers?error=offer_withdrawn"
    assert "This offer was withdrawn." in client.get(r_wd.headers["location"]).text

    # 2. Suspended offer -> "This offer is suspended by the exchange."
    o_susp = fake.book.place_offer(
        offer_id="off-susp",
        grade="professional",
        owner=ws.id,
        provider="chutes",
        model="z-ai/glm-5.2",
        limit_bps=8_500,
        max_concurrency=5,
    )
    fake.book.suspend_offer(o_susp.offer_id)
    r_susp = client.post(
        "/provider/chutes/offers/off-susp/pause",
        data={"csrf_token": tok},
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert r_susp.status_code == 303
    assert r_susp.headers["location"] == "/provider/chutes/offers?error=offer_suspended"
    assert "This offer is suspended by the exchange." in client.get(r_susp.headers["location"]).text

    # 3. Paused offer -> "That change was refused."
    fake.book.place_offer(
        offer_id="off-paused",
        grade="efficient",
        owner=ws.id,
        provider="chutes",
        model="deepseek/deepseek-v4-flash-0731",
        limit_bps=8_500,
        max_concurrency=5,
    )
    r_paused = client.post(
        "/provider/chutes/offers/off-paused/pause",
        data={"csrf_token": tok},
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert r_paused.status_code == 303
    assert r_paused.headers["location"] == "/provider/chutes/offers?error=refused"
    assert "That change was refused." in client.get(r_paused.headers["location"]).text


# --- 2D: Over-long form inputs refused before touching the book --------------


def test_overlong_65_char_inputs_flash_and_never_call_book(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    exchange_calls = 0

    def _tracked_exchange(_settings: object) -> pool_portal.PoolExchange:
        nonlocal exchange_calls
        exchange_calls += 1
        return fake.as_exchange()

    monkeypatch.setattr(pool_portal, "pool_exchange", _tracked_exchange)
    fake.book.errors["place_offer"] = AssertionError("book must not be called")

    client = _make_client()
    user, session, ws = _login(client)
    STORE.grant_provider_access(user.id, "chutes", role="admin")
    tok = _csrf(session, user, "chutes")

    cases = [
        (
            {
                "limit_kind": "percent",
                "limit_percent": (" " * 63) + "85",
                "limit_price": "",
                "max_concurrency": "10",
            },
            "limit",
            "That price was not understood. Give a percent such as 85, or a fixed price such as 0.36.",
        ),
        (
            {
                "limit_kind": "price",
                "limit_percent": "",
                "limit_price": (" " * 61) + "0.36",
                "max_concurrency": "10",
            },
            "limit",
            "That price was not understood. Give a percent such as 85, or a fixed price such as 0.36.",
        ),
        (
            {
                "limit_kind": "percent",
                "limit_percent": "85",
                "limit_price": "",
                "max_concurrency": (" " * 63) + "10",
            },
            "capacity",
            "Requests to run at once must be a whole number from 0 to 1,000,000.",
        ),
    ]

    for fields, error_key, expected_flash in cases:
        before_calls = exchange_calls
        resp = client.post(
            "/provider/chutes/offers",
            data={
                "csrf_token": tok,
                "choice": "advanced|moonshotai/kimi-k3",
                "workspace_id": ws.id,
                **fields,
            },
            headers=_ORIGIN,
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert resp.headers["location"] == f"/provider/chutes/offers?error={error_key}"
        assert exchange_calls == before_calls
        assert not fake.book.offers
        page = client.get(resp.headers["location"])
        assert expected_flash in page.text


# --- 2E: Complete CSV or error (3rd page 503 and exact 20,000 boundaries) ----


def test_csv_failure_on_third_page_returns_503_with_no_csv_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    user, _session, ws = _login(client)
    STORE.grant_provider_access(user.id, "chutes", role="viewer")

    now = datetime.now(UTC).replace(microsecond=0)
    calls = 0

    def _fail_on_third(
        seller: str,
        provider: str,
        *,
        limit: int = 50,
        before: tuple[datetime, str] | None = None,
        days: int | None = None,
        today: date | None = None,
    ) -> tuple[object, ...]:
        nonlocal calls
        calls += 1
        if calls == 3:
            raise ViewTimeout("page 3 timed out")
        base = now - timedelta(seconds=calls * 300)
        return tuple(
            make_seller_fill(
                grant_id=f"p{calls}-g{i:03d}",
                created_at=base - timedelta(seconds=i),
                updated_at=base - timedelta(seconds=i),
            )
            for i in range(limit)
        )

    monkeypatch.setattr(fake.views, "provider_fills", _fail_on_third)
    resp = client.get(f"/provider/chutes/pool.csv?account={ws.id}&days=30")
    assert calls == 3
    assert resp.status_code == 503
    assert resp.headers.get("retry-after") == "30"
    assert resp.json()["error"]["message"] == "Pool is temporarily unavailable"
    assert not resp.headers.get("content-type", "").startswith("text/csv")
    assert "created_at" not in resp.text


def test_csv_100_full_pages_with_nothing_after_returns_200_with_20000_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    user, _session, ws = _login(client)
    STORE.grant_provider_access(user.id, "chutes", role="viewer")

    now = datetime.now(UTC).replace(microsecond=0)
    calls = 0

    seen_todays: list[date | None] = []

    def _exactly_20000(
        seller: str,
        provider: str,
        *,
        limit: int = 50,
        before: tuple[datetime, str] | None = None,
        days: int | None = None,
        today: date | None = None,
    ) -> tuple[object, ...]:
        nonlocal calls
        calls += 1
        seen_todays.append(today)
        if calls > 100:
            return ()
        base = now - timedelta(seconds=calls * 300)
        return tuple(
            make_seller_fill(
                grant_id=f"p{calls:03d}-g{i:03d}",
                created_at=base - timedelta(seconds=i),
                updated_at=base - timedelta(seconds=i),
            )
            for i in range(limit)
        )

    monkeypatch.setattr(fake.views, "provider_fills", _exactly_20000)
    resp = client.get(f"/provider/chutes/pool.csv?account={ws.id}&days=92")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/csv")
    lines = resp.text.splitlines()
    assert len(lines) == 1 + 20_000
    assert calls == 101
    assert seen_todays == [date(2026, 12, 7)] * 101


def test_csv_100_full_pages_with_more_in_period_returns_400(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    user, _session, ws = _login(client)
    STORE.grant_provider_access(user.id, "chutes", role="viewer")

    now = datetime.now(UTC).replace(microsecond=0)
    calls = 0

    def _20001_in_period(
        seller: str,
        provider: str,
        *,
        limit: int = 50,
        before: tuple[datetime, str] | None = None,
        days: int | None = None,
        today: date | None = None,
    ) -> tuple[object, ...]:
        nonlocal calls
        calls += 1
        base = now - timedelta(seconds=calls * 300)
        count = 1 if calls == 101 else limit
        return tuple(
            make_seller_fill(
                grant_id=f"p{calls:03d}-g{i:03d}",
                created_at=base - timedelta(seconds=i),
                updated_at=base - timedelta(seconds=i),
            )
            for i in range(count)
        )

    monkeypatch.setattr(fake.views, "provider_fills", _20001_in_period)
    resp = client.get(f"/provider/chutes/pool.csv?account={ws.id}&days=92")
    assert resp.status_code == 400
    assert resp.json()["error"]["message"] == "Too many fills for one download. Choose a shorter period."
    assert not resp.headers.get("content-type", "").startswith("text/csv")
    assert calls == 101


# --- 2A: Workspace allowlist (listed, not listed, empty) ---------------------


def test_allowed_workspaces_listed(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    user, session, ws = _login(client)
    STORE.grant_provider_access(user.id, "chutes", role="admin")
    tok = _csrf(session, user, "chutes")
    monkeypatch.setattr(
        Settings,
        "auction_allowed_workspace_ids",
        parse_auction_allowed_workspaces(f"other-ws, {ws.id}"),
    )

    r_create = client.post(
        "/provider/chutes/offers",
        data={
            "csrf_token": tok,
            "choice": "advanced|moonshotai/kimi-k3",
            "limit_kind": "percent",
            "limit_percent": "85",
            "max_concurrency": "10",
            "workspace_id": ws.id,
        },
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert r_create.status_code == 303
    assert r_create.headers["location"] == "/provider/chutes/offers?saved=created"
    offer_id = next(iter(fake.book.offers))

    r_on = client.post(
        f"/provider/chutes/offers/{offer_id}/turn-on",
        data={"csrf_token": tok},
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert r_on.status_code == 303
    assert r_on.headers["location"] == "/provider/chutes/offers?saved=turned_on"
    assert fake.book.offers[offer_id].status is OfferStatus.LIVE


@pytest.mark.parametrize("sellers", ["", "tinfoil,privatemode"])
def test_no_offer_is_created_or_turned_on_by_an_unlisted_provider(
    monkeypatch: pytest.MonkeyPatch, sellers: str
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    selling = _make_client()
    user, session, ws = _login(selling)
    STORE.grant_provider_access(user.id, "chutes", role="admin")
    tok = _csrf(session, user, "chutes")
    form = {
        "csrf_token": tok,
        "choice": "advanced|moonshotai/kimi-k3",
        "limit_kind": "percent",
        "limit_percent": "85",
        "max_concurrency": "10",
        "workspace_id": ws.id,
    }
    made = selling.post(
        "/provider/chutes/offers", data=form, headers=_ORIGIN, follow_redirects=False
    )
    assert made.headers["location"] == "/provider/chutes/offers?saved=created"
    (offer_id,) = fake.book.offers

    closed = _make_client(auction_selling_providers=sellers)
    closed.cookies = selling.cookies
    refused = "/provider/chutes/offers?error=workspace_not_allowed"
    again = closed.post(
        "/provider/chutes/offers", data=form, headers=_ORIGIN, follow_redirects=False
    )
    assert (again.status_code, again.headers["location"]) == (303, refused)
    assert list(fake.book.offers) == [offer_id]
    on = closed.post(
        f"/provider/chutes/offers/{offer_id}/turn-on",
        data={"csrf_token": tok},
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert (on.status_code, on.headers["location"]) == (303, refused)
    assert fake.book.offers[offer_id].status is OfferStatus.PAUSED

    page = closed.get("/provider/chutes/offers")
    assert page.status_code == 200
    assert "Create offer" not in page.text
    assert "/turn-on" not in page.text


def test_allowed_workspaces_not_listed(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    user, session, ws = _login(client)
    STORE.grant_provider_access(user.id, "chutes", role="admin")
    tok = _csrf(session, user, "chutes")
    monkeypatch.setattr(
        Settings,
        "auction_allowed_workspace_ids",
        parse_auction_allowed_workspaces("other-ws"),
    )

    # Create is blocked and leaves book untouched.
    r_create = client.post(
        "/provider/chutes/offers",
        data={
            "csrf_token": tok,
            "choice": "advanced|moonshotai/kimi-k3",
            "limit_kind": "percent",
            "limit_percent": "85",
            "max_concurrency": "10",
            "workspace_id": ws.id,
        },
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert r_create.status_code == 303
    assert r_create.headers["location"] == "/provider/chutes/offers?error=workspace_not_allowed"
    assert not fake.book.offers
    assert "Pool is not open to this account yet." in client.get(r_create.headers["location"]).text

    # Pre-existing paused offer cannot be turned on.
    o_paused = fake.book.place_offer(
        offer_id="off-paused",
        grade="advanced",
        owner=ws.id,
        provider="chutes",
        model="moonshotai/kimi-k3",
        limit_bps=8_500,
        max_concurrency=10,
    )
    r_on = client.post(
        f"/provider/chutes/offers/{o_paused.offer_id}/turn-on",
        data={"csrf_token": tok},
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert r_on.status_code == 303
    assert r_on.headers["location"] == "/provider/chutes/offers?error=workspace_not_allowed"
    assert fake.book.offers[o_paused.offer_id].status is OfferStatus.PAUSED
    assert "Pool is not open to this account yet." in client.get(r_on.headers["location"]).text

    # Pre-existing live offer can still be paused, repriced, resized, and withdrawn.
    o_live = fake.book.place_offer(
        offer_id="off-live",
        grade="professional",
        owner=ws.id,
        provider="chutes",
        model="z-ai/glm-5.2",
        limit_bps=8_500,
        max_concurrency=10,
    )
    fake.book.resume_offer(o_live.offer_id)

    r_pause = client.post(
        f"/provider/chutes/offers/{o_live.offer_id}/pause",
        data={"csrf_token": tok},
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert r_pause.headers["location"] == "/provider/chutes/offers?saved=paused"
    assert fake.book.offers[o_live.offer_id].status is OfferStatus.PAUSED

    r_lim = client.post(
        f"/provider/chutes/offers/{o_live.offer_id}/limit",
        data={"csrf_token": tok, "limit_kind": "percent", "limit_percent": "90"},
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert r_lim.headers["location"] == "/provider/chutes/offers?saved=limit"
    assert fake.book.offers[o_live.offer_id].limit_bps == 9_000

    r_cap = client.post(
        f"/provider/chutes/offers/{o_live.offer_id}/capacity",
        data={"csrf_token": tok, "max_concurrency": "20"},
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert r_cap.headers["location"] == "/provider/chutes/offers?saved=capacity"
    assert fake.book.offers[o_live.offer_id].max_concurrency == 20

    r_wd = client.post(
        f"/provider/chutes/offers/{o_live.offer_id}/withdraw",
        data={"csrf_token": tok},
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert r_wd.headers["location"] == "/provider/chutes/offers?saved=withdrawn"
    assert fake.book.offers[o_live.offer_id].status is OfferStatus.WITHDRAWN


def test_allowed_workspaces_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    user, session, ws = _login(client)
    STORE.grant_provider_access(user.id, "chutes", role="admin")
    tok = _csrf(session, user, "chutes")
    monkeypatch.setattr(
        Settings,
        "auction_allowed_workspace_ids",
        parse_auction_allowed_workspaces(""),
    )

    r_create = client.post(
        "/provider/chutes/offers",
        data={
            "csrf_token": tok,
            "choice": "advanced|moonshotai/kimi-k3",
            "limit_kind": "percent",
            "limit_percent": "85",
            "max_concurrency": "10",
            "workspace_id": ws.id,
        },
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert r_create.status_code == 303
    assert r_create.headers["location"] == "/provider/chutes/offers?saved=created"
    offer_id = next(iter(fake.book.offers))

    r_on = client.post(
        f"/provider/chutes/offers/{offer_id}/turn-on",
        data={"csrf_token": tok},
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert r_on.status_code == 303
    assert r_on.headers["location"] == "/provider/chutes/offers?saved=turned_on"
    assert fake.book.offers[offer_id].status is OfferStatus.LIVE


# --- C14 / A2 / B3: Unavailability error handling ----------------------------


def _assert_provider_unavailable_page(
    resp: object,
    *,
    expected_heading: str,
    provider: str,
    secret_exc_text: str,
) -> None:
    from httpx import Response as HttpxResponse

    assert isinstance(resp, HttpxResponse)
    assert resp.status_code == 503
    assert resp.headers.get("retry-after") == "30"
    assert resp.headers.get("content-type", "").startswith("text/html")
    assert resp.headers.get("cache-control") == "private, no-store"
    assert secret_exc_text not in resp.text

    soup = BeautifulSoup(resp.text, "html.parser")
    aside_hrefs = {str(a.get("href")) for a in soup.select("aside a")}
    assert f"/provider/{provider}/offers" in aside_hrefs
    assert f"/provider/{provider}/pool" in aside_hrefs

    main = soup.find("main")
    assert main is not None
    h1 = main.find("h1")
    assert h1 is not None
    assert h1.get_text(" ", strip=True) == expected_heading
    notices = main.select(".notice")
    assert len(notices) == 1
    assert notices[0].get_text(" ", strip=True) == "Pool is not available right now. Try again in a minute."
    assert main.find("table") is None
    assert main.find("form") is None


@pytest.mark.parametrize(
    "exc",
    [
        AuctionUnavailable("secret-auction-unavailable-detail"),
        ViewTimeout("secret-view-timeout-detail"),
        ViewUnavailable("secret-view-unavailable-detail"),
        psycopg.OperationalError("secret-pg-host-10.0.0.1-refused"),
        psycopg.InterfaceError("secret-pg-interface-closed"),
        psycopg_pool.PoolTimeout("secret-pool-timeout-exhausted"),
        psycopg_pool.PoolClosed("secret-pool-closed-handle"),
        psycopg.errors.UndefinedTable('secret relation "auction_offers" missing'),
        psycopg.errors.UndefinedColumn('secret column "paused_for" missing'),
        psycopg.errors.InsufficientPrivilege("secret permission denied auction_offers"),
    ],
)
def test_c14_exchange_unavailability_returns_503_with_retry_after_and_clean_log(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    exc: Exception,
) -> None:
    assert type(exc) in pool_portal.UNAVAILABLE_ERRORS
    secret_text = str(exc)
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    user, session, ws = _login(client)
    STORE.grant_provider_access(user.id, "chutes", role="admin")
    tok = _csrf(session, user, "chutes")

    fake.views.errors["offers_for_provider"] = exc
    fake.views.errors["provider_fills"] = exc
    fake.views.errors["provider_daily"] = exc
    fake.book.errors["place_offer"] = exc
    fake.book.errors["get_offer"] = exc

    with caplog.at_level(logging.ERROR):
        r_offers = client.get("/provider/chutes/offers")
        r_stmt_acct = client.get(f"/provider/chutes/pool?account={ws.id}")
        r_stmt_default = client.get("/provider/chutes/pool")
        r_csv = client.get(f"/provider/chutes/pool.csv?account={ws.id}")
        r_post_create = client.post(
            "/provider/chutes/offers",
            data={
                "csrf_token": tok,
                "choice": "advanced|moonshotai/kimi-k3",
                "limit_kind": "percent",
                "limit_percent": "80",
                "max_concurrency": "5",
                "workspace_id": ws.id,
            },
            headers=_ORIGIN,
            follow_redirects=False,
        )
        r_post_on = client.post(
            "/provider/chutes/offers/off-1/turn-on",
            data={"csrf_token": tok},
            headers=_ORIGIN,
            follow_redirects=False,
        )

    _assert_provider_unavailable_page(
        r_offers,
        expected_heading="chutes Pool offers",
        provider="chutes",
        secret_exc_text=secret_text,
    )
    _assert_provider_unavailable_page(
        r_stmt_acct,
        expected_heading="chutes Pool statement",
        provider="chutes",
        secret_exc_text=secret_text,
    )
    _assert_provider_unavailable_page(
        r_stmt_default,
        expected_heading="chutes Pool statement",
        provider="chutes",
        secret_exc_text=secret_text,
    )

    # CSV and POST routes keep the plain 503 response and never redirect.
    for resp in (r_csv, r_post_create, r_post_on):
        assert resp.status_code == 503
        assert resp.headers.get("retry-after") == "30"
        assert "location" not in resp.headers
        assert resp.json()["error"]["message"] == "Pool is temporarily unavailable"
        assert secret_text not in resp.text

    records = [r for r in caplog.records if r.getMessage() == "pool_portal.exchange_unavailable"]
    assert len(records) == 6
    for rec in records:
        assert "chutes" not in rec.getMessage()
        assert ws.id not in rec.getMessage()


def test_a2_doorway_failure_renders_unavailable_page_for_provider_gets_and_plain_503_for_csv_and_post(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    exc = ViewUnavailable("secret-doorway-pool-closed")
    fake = FakeExchange()
    fake.doorway_error = exc
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    user, session, ws = _login(client)
    STORE.grant_provider_access(user.id, "chutes", role="admin")
    tok = _csrf(session, user, "chutes")

    with caplog.at_level(logging.ERROR):
        r_offers = client.get("/provider/chutes/offers")
        r_stmt = client.get("/provider/chutes/pool")
        r_csv = client.get(f"/provider/chutes/pool.csv?account={ws.id}")
        r_post = client.post(
            "/provider/chutes/offers",
            data={
                "csrf_token": tok,
                "choice": "advanced|moonshotai/kimi-k3",
                "limit_kind": "percent",
                "limit_percent": "80",
                "max_concurrency": "5",
                "workspace_id": ws.id,
            },
            headers=_ORIGIN,
            follow_redirects=False,
        )

    _assert_provider_unavailable_page(
        r_offers,
        expected_heading="chutes Pool offers",
        provider="chutes",
        secret_exc_text=str(exc),
    )
    _assert_provider_unavailable_page(
        r_stmt,
        expected_heading="chutes Pool statement",
        provider="chutes",
        secret_exc_text=str(exc),
    )
    for resp in (r_csv, r_post):
        assert resp.status_code == 503
        assert resp.headers.get("retry-after") == "30"
        assert "location" not in resp.headers
        assert resp.json()["error"]["message"] == "Pool is temporarily unavailable"
        assert str(exc) not in resp.text

    records = [r for r in caplog.records if r.getMessage() == "pool_portal.exchange_unavailable"]
    assert len(records) == 4


def test_b3_all_six_post_routes_return_503_on_write_and_preceding_read_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    user, session, ws = _login(client)
    STORE.grant_provider_access(user.id, "chutes", role="admin")
    tok = _csrf(session, user, "chutes")

    paused_offer = fake.book.place_offer(
        offer_id="off-b3-paused",
        grade="professional",
        owner=ws.id,
        provider="chutes",
        model="z-ai/glm-5.2",
        limit_bps=8_500,
        max_concurrency=10,
    )
    live_offer = fake.book.place_offer(
        offer_id="off-b3-live",
        grade="efficient",
        owner=ws.id,
        provider="chutes",
        model="deepseek/deepseek-v4-flash-0731",
        limit_bps=9_000,
        max_concurrency=12,
    )
    fake.book.resume_offer(live_offer.offer_id)

    exc = ViewUnavailable("secret-write-or-read-outage")
    offers_before = dict(fake.book.offers)

    # 1. Create: write method (place_offer) fails, and separately doorway fails.
    create_data = {
        "csrf_token": tok,
        "choice": "advanced|moonshotai/kimi-k3",
        "limit_kind": "percent",
        "limit_percent": "80",
        "max_concurrency": "5",
        "workspace_id": ws.id,
    }
    fake.book.calls.clear()
    fake.book.errors["place_offer"] = exc
    r_create_write = client.post(
        "/provider/chutes/offers",
        data=create_data,
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert r_create_write.status_code == 503
    assert r_create_write.headers.get("retry-after") == "30"
    assert "location" not in r_create_write.headers
    assert r_create_write.json()["error"]["message"] == "Pool is temporarily unavailable"
    assert any(method == "place_offer" for method, _ in fake.book.calls)
    assert fake.book.offers == offers_before
    fake.book.errors.clear()

    fake.book.calls.clear()
    fake.doorway_error = exc
    r_create_doorway = client.post(
        "/provider/chutes/offers",
        data=create_data,
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert r_create_doorway.status_code == 503
    assert r_create_doorway.headers.get("retry-after") == "30"
    assert "location" not in r_create_doorway.headers
    assert r_create_doorway.json()["error"]["message"] == "Pool is temporarily unavailable"
    assert fake.book.calls == []
    assert fake.book.offers == offers_before
    fake.doorway_error = None

    # 2-6. Turn-on, pause, withdraw, limit, capacity: each tested on its own write method
    #      and separately on the preceding get_offer read.
    action_cases: list[tuple[str, str, dict[str, str]]] = [
        (
            f"/provider/chutes/offers/{paused_offer.offer_id}/turn-on",
            "resume_offer",
            {"csrf_token": tok},
        ),
        (
            f"/provider/chutes/offers/{live_offer.offer_id}/pause",
            "pause_offer",
            {"csrf_token": tok},
        ),
        (
            f"/provider/chutes/offers/{live_offer.offer_id}/withdraw",
            "withdraw_offer",
            {"csrf_token": tok},
        ),
        (
            f"/provider/chutes/offers/{live_offer.offer_id}/limit",
            "change_offer_limit",
            {"csrf_token": tok, "limit_kind": "percent", "limit_percent": "95"},
        ),
        (
            f"/provider/chutes/offers/{live_offer.offer_id}/capacity",
            "change_offer_capacity",
            {"csrf_token": tok, "max_concurrency": "25"},
        ),
    ]
    for path, write_method, form_data in action_cases:
        # (a) Write method fails after preceding get_offer succeeds.
        fake.book.calls.clear()
        fake.book.errors.clear()
        fake.book.errors[write_method] = exc
        r_write = client.post(path, data=form_data, headers=_ORIGIN, follow_redirects=False)
        assert r_write.status_code == 503, (path, write_method)
        assert r_write.headers.get("retry-after") == "30"
        assert "location" not in r_write.headers
        assert r_write.json()["error"]["message"] == "Pool is temporarily unavailable"
        called_methods = [m for m, _ in fake.book.calls]
        assert called_methods == ["get_offer", write_method], (path, called_methods)
        assert fake.book.offers == offers_before

        # (b) Preceding get_offer read fails before the write method is called.
        fake.book.calls.clear()
        fake.book.errors.clear()
        fake.book.errors["get_offer"] = exc
        r_read = client.post(path, data=form_data, headers=_ORIGIN, follow_redirects=False)
        assert r_read.status_code == 503, (path, "get_offer")
        assert r_read.headers.get("retry-after") == "30"
        assert "location" not in r_read.headers
        assert r_read.json()["error"]["message"] == "Pool is temporarily unavailable"
        called_methods = [m for m, _ in fake.book.calls]
        assert called_methods == ["get_offer"], (path, called_methods)
        assert fake.book.offers == offers_before


def test_b2_manager_in_two_workspaces_acts_on_offer_and_allowlist_checks_offer_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)

    # User A owns ws_a, the workspace the offer pays.
    user_a = STORE.ensure_user("owner-a@chutes.example", email="owner-a@chutes.example", trial_credit_microdollars=0)
    ws_a = STORE.list_workspaces_for_user(user_a.id)[0]

    # User B owns ws_b, is NOT a member of ws_a, and holds an admin grant for chutes
    # (a viewer grant changes no offer: test_c2_viewer_role_sees_offers_but_cannot_change_them).
    client_b = _make_client()
    user_b, session_b, ws_b = _login(client_b, "actor-b@chutes.example")
    STORE.grant_provider_access(user_b.id, "chutes", role="admin")
    assert not STORE.user_is_member(user_b.id, ws_a.id)
    tok_b = _csrf(session_b, user_b, "chutes")

    offer = fake.book.place_offer(
        offer_id="off-owned-by-a",
        grade="advanced",
        owner=ws_a.id,
        provider="chutes",
        model="moonshotai/kimi-k3",
        limit_bps=8_500,
        max_concurrency=10,
    )

    # The provider grant alone is not authority over another payout account.
    assert client_b.post(
        f"/provider/chutes/offers/{offer.offer_id}/turn-on",
        data={"csrf_token": tok_b},
        headers=_ORIGIN,
        follow_redirects=False,
    ).status_code == 404
    STORE.add_members(ws_a.id, ["actor-b@chutes.example"], role="admin")
    # With management rights over A, B can act without switching the selected workspace.
    r_on = client_b.post(
        f"/provider/chutes/offers/{offer.offer_id}/turn-on",
        data={"csrf_token": tok_b},
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert r_on.status_code == 303
    assert r_on.headers["location"] == "/provider/chutes/offers?saved=turned_on"
    assert fake.book.offers[offer.offer_id].status is OfferStatus.LIVE

    r_pause = client_b.post(
        f"/provider/chutes/offers/{offer.offer_id}/pause",
        data={"csrf_token": tok_b},
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert r_pause.status_code == 303
    assert r_pause.headers["location"] == "/provider/chutes/offers?saved=paused"
    assert fake.book.offers[offer.offer_id].status is OfferStatus.PAUSED

    r_limit = client_b.post(
        f"/provider/chutes/offers/{offer.offer_id}/limit",
        data={"csrf_token": tok_b, "limit_kind": "price", "limit_price": "0.42"},
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert r_limit.status_code == 303
    assert r_limit.headers["location"] == "/provider/chutes/offers?saved=limit"
    assert fake.book.offers[offer.offer_id].limit_price == 42_000_000
    assert fake.book.offers[offer.offer_id].limit_bps is None

    r_cap = client_b.post(
        f"/provider/chutes/offers/{offer.offer_id}/capacity",
        data={"csrf_token": tok_b, "max_concurrency": "22"},
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert r_cap.status_code == 303
    assert r_cap.headers["location"] == "/provider/chutes/offers?saved=capacity"
    assert fake.book.offers[offer.offer_id].max_concurrency == 22

    r_wd = client_b.post(
        f"/provider/chutes/offers/{offer.offer_id}/withdraw",
        data={"csrf_token": tok_b},
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert r_wd.status_code == 303
    assert r_wd.headers["location"] == "/provider/chutes/offers?saved=withdrawn"
    assert fake.book.offers[offer.offer_id].status is OfferStatus.WITHDRAWN

    # Allow-list on Turn on checks the OFFER's paid workspace (ws_a), not the actor's (ws_b).
    gated_offer = fake.book.place_offer(
        offer_id="off-allowlist-a",
        grade="professional",
        owner=ws_a.id,
        provider="chutes",
        model="z-ai/glm-5.2",
        limit_bps=8_500,
        max_concurrency=8,
    )

    # Case 1: allow-list names ws_a (offer's paid workspace) and NOT ws_b (actor's) -> succeeds.
    monkeypatch.setattr(
        Settings,
        "auction_allowed_workspace_ids",
        parse_auction_allowed_workspaces(ws_a.id),
    )
    r_allowed = client_b.post(
        f"/provider/chutes/offers/{gated_offer.offer_id}/turn-on",
        data={"csrf_token": tok_b},
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert r_allowed.status_code == 303
    assert r_allowed.headers["location"] == "/provider/chutes/offers?saved=turned_on"
    assert fake.book.offers[gated_offer.offer_id].status is OfferStatus.LIVE

    # Pause it again so Case 2 tests turn-on from PAUSED.
    fake.book.pause_offer(gated_offer.offer_id)

    # Case 2: allow-list names ws_b (actor's workspace) and NOT ws_a (offer's) -> refused, stays off.
    monkeypatch.setattr(
        Settings,
        "auction_allowed_workspace_ids",
        parse_auction_allowed_workspaces(ws_b.id),
    )
    r_refused = client_b.post(
        f"/provider/chutes/offers/{gated_offer.offer_id}/turn-on",
        data={"csrf_token": tok_b},
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert r_refused.status_code == 303
    assert r_refused.headers["location"] == "/provider/chutes/offers?error=workspace_not_allowed"
    assert fake.book.offers[gated_offer.offer_id].status is OfferStatus.PAUSED
    page_refused = client_b.get(r_refused.headers["location"])
    assert page_refused.status_code == 200
    assert "Pool is not open to this account yet." in page_refused.text


def test_a3_provider_offer_actions_handle_opaque_offer_id_with_slashes_and_special_chars(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    user, session, ws = _login(client)
    STORE.grant_provider_access(user.id, "chutes", role="admin")
    tok = _csrf(session, user, "chutes")

    opaque_offer_id = "off/a b?c#d%e/é/turn-on"
    fake.book.place_offer(
        offer_id=opaque_offer_id,
        grade="advanced",
        owner=ws.id,
        provider="chutes",
        model="moonshotai/kimi-k3",
        limit_bps=8_500,
        max_concurrency=10,
    )

    # Read action URLs straight from the rendered HTML and invoke every action.
    r_page = client.get("/provider/chutes/offers")
    assert r_page.status_code == 200
    soup = BeautifulSoup(r_page.text, "html.parser")
    card = soup.select_one("main article.panel")
    assert card is not None

    def _form_action(suffix: str) -> str:
        form = next(
            f
            for f in card.select("form[method='post']")
            if str(f.get("action", "")).endswith(f"/{suffix}")
        )
        return str(form["action"])

    turn_on_url = _form_action("turn-on")
    limit_url = _form_action("limit")
    capacity_url = _form_action("capacity")
    withdraw_url = _form_action("withdraw")

    r_on = client.post(turn_on_url, data={"csrf_token": tok}, headers=_ORIGIN, follow_redirects=False)
    assert r_on.status_code == 303
    assert r_on.headers["location"] == "/provider/chutes/offers?saved=turned_on"
    assert fake.book.offers[opaque_offer_id].status is OfferStatus.LIVE

    # Re-render while LIVE to grab the rendered pause URL.
    soup_live = BeautifulSoup(client.get("/provider/chutes/offers").text, "html.parser")
    card_live = soup_live.select_one("main article.panel")
    assert card_live is not None
    pause_url = str(
        next(
            f
            for f in card_live.select("form[method='post']")
            if str(f.get("action", "")).endswith("/pause")
        )["action"]
    )
    r_pause = client.post(pause_url, data={"csrf_token": tok}, headers=_ORIGIN, follow_redirects=False)
    assert r_pause.status_code == 303
    assert r_pause.headers["location"] == "/provider/chutes/offers?saved=paused"
    assert fake.book.offers[opaque_offer_id].status is OfferStatus.PAUSED

    r_lim = client.post(
        limit_url,
        data={"csrf_token": tok, "limit_kind": "percent", "limit_percent": "90"},
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert r_lim.status_code == 303
    assert r_lim.headers["location"] == "/provider/chutes/offers?saved=limit"
    assert fake.book.offers[opaque_offer_id].limit_bps == 9_000

    r_cap = client.post(
        capacity_url,
        data={"csrf_token": tok, "max_concurrency": "15"},
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert r_cap.status_code == 303
    assert r_cap.headers["location"] == "/provider/chutes/offers?saved=capacity"
    assert fake.book.offers[opaque_offer_id].max_concurrency == 15

    r_wd = client.post(withdraw_url, data={"csrf_token": tok}, headers=_ORIGIN, follow_redirects=False)
    assert r_wd.status_code == 303
    assert r_wd.headers["location"] == "/provider/chutes/offers?saved=withdrawn"
    assert fake.book.offers[opaque_offer_id].status is OfferStatus.WITHDRAWN


def test_b1_statement_refuses_nul_and_control_characters_in_cursor_timestamp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    user, _session, ws = _login(client)
    STORE.grant_provider_access(user.id, "chutes", role="viewer")

    r_baseline = client.get(
        f"/provider/chutes/pool?account={ws.id}&before_at=not-a-date&before_id=grant-1"
    )
    assert r_baseline.status_code == 400

    for encoded_ts in (
        "2026-12-06T00:00:00Z%00",
        "2026-12-06T00:00:00Z%00trailing",
        "2026-12-06T00:00:00Z%0A",
        "2026-12-06T00:00:00Z%0D",
        "2026-12-06T00:00:00Z%09",
    ):
        resp = client.get(
            f"/provider/chutes/pool?account={ws.id}&before_at={encoded_ts}&before_id=grant-1"
        )
        assert resp.status_code == 400, encoded_ts
        assert resp.json()["error"]["message"] == r_baseline.json()["error"]["message"]


# --- 4B: Statement daily totals, fills list, and CSV share one UTC period ----


def test_statement_daily_fills_and_csv_agree_on_utc_settled_period(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    user, _session, ws = _login(client)
    STORE.grant_provider_access(user.id, "chutes", role="viewer")

    # Under days=7 ending on 2026-12-07 UTC, the UTC window is
    # [2026-12-01 00:00:00Z, 2026-12-08 00:00:00Z) on settled updated_at.
    monkeypatch.setattr(pool_portal, "utc_today", lambda: date(2026, 12, 7))
    period_start = datetime(2026, 12, 1, 0, 0, 0, tzinfo=UTC)

    fill_before = make_seller_fill(
        grant_id="grant-before",
        model="m/before",
        created_at=period_start - timedelta(minutes=2),
        updated_at=period_start - timedelta(microseconds=1),
        status=GrantStatus.SETTLED,
        quantity=9,
        delivered_quantity=9,
        weighted_tokens=900_000,
        charged_microdollars=90_000,
        earned_microdollars=85_050,
        fee_microdollars=4_950,
    )
    # Created BEFORE the window, settled AT the exact first instant of the window:
    # must appear in daily totals, statement fills, and CSV (proves updated_at, not created_at).
    fill_at_start = make_seller_fill(
        grant_id="grant-at-start",
        model="m/at-start",
        created_at=period_start - timedelta(minutes=10),
        updated_at=period_start,
        status=GrantStatus.SETTLED,
        quantity=5,
        delivered_quantity=4,
        weighted_tokens=100_000,
        charged_microdollars=2_000,
        earned_microdollars=1_890,
        fee_microdollars=110,
    )
    fill_inside = make_seller_fill(
        grant_id="grant-inside",
        model="m/inside",
        created_at=datetime(2026, 12, 5, 10, 0, 0, tzinfo=UTC),
        updated_at=datetime(2026, 12, 5, 10, 5, 0, tzinfo=UTC),
        status=GrantStatus.SETTLED,
        quantity=6,
        delivered_quantity=6,
        weighted_tokens=250_000,
        charged_microdollars=5_000,
        earned_microdollars=4_725,
        fee_microdollars=275,
    )
    fill_unsettled = make_seller_fill(
        grant_id="grant-unsettled",
        model="m/unsettled",
        created_at=datetime(2026, 12, 6, 11, 0, 0, tzinfo=UTC),
        updated_at=datetime(2026, 12, 6, 11, 1, 0, tzinfo=UTC),
        status=GrantStatus.CLAIMED,
        quantity=8,
        delivered_quantity=0,
        weighted_tokens=0,
        charged_microdollars=0,
        earned_microdollars=0,
        fee_microdollars=0,
    )
    # Do not set fake.views.daily so provider_daily rolls up from fake.views.fills.
    fake.views.fills[(ws.id, "chutes")] = [
        fill_before,
        fill_at_start,
        fill_inside,
        fill_unsettled,
    ]

    page = client.get(f"/provider/chutes/pool?account={ws.id}&days=7")
    assert page.status_code == 200
    assert "Fills are listed under the day they settled (UTC)." in page.text
    assert fake.views.daily_calls[-1] == (ws.id, "chutes", 7, date(2026, 12, 7))
    assert fake.views.fills_calls[-1] == (ws.id, "chutes", 50, None, 7, date(2026, 12, 7))

    soup = BeautifulSoup(page.text, "html.parser")
    tables = soup.select("table.leaderboard-table")
    assert len(tables) == 2

    # 1. Per-day table has only 2026-12-05 and 2026-12-01 (newest first).
    daily_rows = tables[0].select("tbody tr")
    assert len(daily_rows) == 2
    daily_cells = [[td.get_text(" ", strip=True) for td in tr.select("td")] for tr in daily_rows]
    assert [row[0] for row in daily_cells] == ["2026-12-05", "2026-12-01"]
    assert sum(int(row[1].replace(",", "")) for row in daily_cells) == 2
    assert sum(int(row[2].replace(",", "")) for row in daily_cells) == 10
    assert sum(int(row[3].replace(",", "")) for row in daily_cells) == 350_000

    # Summary metrics match daily sums.
    metrics = {
        m.select_one(".label").get_text(" ", strip=True): m.select_one(".value").get_text(  # type: ignore[union-attr]
            " ", strip=True
        )
        for m in soup.select(".metric")
    }
    assert int(metrics["Fills settled"].replace(",", "")) == 2
    assert int(metrics["Weighted tokens"].replace(",", "")) == 350_000
    assert metrics["Gross"] == "$0.007"
    assert metrics["Pool fee"] == "$0.000385"
    assert metrics["Net"] == "$0.006615"

    # 2. Fills table lists the exact same 2 settled fills, ordered by created_at DESC,
    #    showing each fill's settlement time (updated_at) rather than its creation time.
    fills_headers = [th.get_text(" ", strip=True) for th in tables[1].select("thead th")]
    assert fills_headers[0] == "Settled (UTC)"
    fill_rows = tables[1].select("tbody tr")
    assert len(fill_rows) == 2
    fill_models = [tr.select_one("code.mono").get_text(" ", strip=True) for tr in fill_rows]  # type: ignore[union-attr]
    assert fill_models == ["m/inside", "m/at-start"]
    assert "m/before" not in page.text
    assert "m/unsettled" not in page.text

    inside_time = fill_rows[0].select_one("td time")
    assert inside_time is not None
    assert inside_time.get("datetime") == "2026-12-05T10:05:00Z"
    assert inside_time.get_text(" ", strip=True) == "2026-12-05 10:05 UTC"

    boundary_time = fill_rows[1].select_one("td time")
    assert boundary_time is not None
    assert boundary_time.get("datetime") == "2026-12-01T00:00:00Z"
    assert boundary_time.get_text(" ", strip=True) == "2026-12-01 00:00 UTC"
    assert "2026-11-30 23:50 UTC" not in page.text
    assert "2026-11-30T23:50:00Z" not in page.text

    # 3. CSV download contains the exact same 2 fills, identical sums, and both timestamps.
    csv_resp = client.get(f"/provider/chutes/pool.csv?account={ws.id}&days=7")
    assert csv_resp.status_code == 200
    raw_csv_rows = list(csv.reader(io.StringIO(csv_resp.text)))
    assert raw_csv_rows[0][:3] == ["created_at", "settled_at", "updated_at"]
    csv_rows = list(csv.DictReader(io.StringIO(csv_resp.text)))
    assert [row["grant_id"] for row in csv_rows] == ["grant-inside", "grant-at-start"]
    assert csv_rows[1]["created_at"] == "2026-11-30T23:50:00Z"
    assert csv_rows[1]["settled_at"] == "2026-12-01T00:00:00Z"
    assert csv_rows[1]["updated_at"] == "2026-12-01T00:00:00Z"
    assert sum(int(row["requests_delivered"]) for row in csv_rows) == 10
    assert sum(int(row["weighted_tokens"]) for row in csv_rows) == 350_000
    assert sum(int(row["gross_microdollars"]) for row in csv_rows) == 7_000
    assert sum(int(row["fee_microdollars"]) for row in csv_rows) == 385
    assert sum(int(row["net_microdollars"]) for row in csv_rows) == 6_615


def test_statement_and_csv_fix_one_utc_today_across_midnight_and_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    user, _session, ws = _login(client)
    STORE.grant_provider_access(user.id, "chutes", role="viewer")

    day_d = date(2026, 12, 7)
    day_next = date(2026, 12, 8)
    base = datetime(2026, 12, 7, 23, 59, 0, tzinfo=UTC)
    fake.views.fills[(ws.id, "chutes")] = [
        make_seller_fill(
            grant_id=f"mid-{i:03d}",
            clear_id=5000 + i,
            created_at=base - timedelta(seconds=i + 1),
            updated_at=base - timedelta(seconds=i),
            status=GrantStatus.SETTLED,
        )
        for i in range(201)
    ]

    # 1. CSV download spanning 2 pages with a clock that flips D -> D+1 after the first call.
    csv_clock_calls = 0

    def _flipping_csv_today() -> date:
        nonlocal csv_clock_calls
        csv_clock_calls += 1
        return day_d if csv_clock_calls == 1 else day_next

    monkeypatch.setattr(pool_portal, "utc_today", _flipping_csv_today)
    fake.views.fills_calls.clear()

    csv_resp = client.get(f"/provider/chutes/pool.csv?account={ws.id}&days=1")
    assert csv_resp.status_code == 200
    csv_rows = list(csv.DictReader(io.StringIO(csv_resp.text)))
    assert len(csv_rows) == 201
    assert csv_clock_calls == 1
    assert len(fake.views.fills_calls) == 2
    assert all(call[4] == 1 and call[5] == day_d for call in fake.views.fills_calls)

    # 2. Cap probe also carries the same fixed today (with max pages = 1, probe sees row 201 -> 400).
    probe_clock_calls = 0

    def _flipping_probe_today() -> date:
        nonlocal probe_clock_calls
        probe_clock_calls += 1
        return day_d if probe_clock_calls == 1 else day_next

    monkeypatch.setattr(pool_portal, "utc_today", _flipping_probe_today)
    monkeypatch.setattr(provider_pool, "_CSV_MAX_PAGES", 1)
    fake.views.fills_calls.clear()

    probe_resp = client.get(f"/provider/chutes/pool.csv?account={ws.id}&days=1")
    assert probe_resp.status_code == 400
    assert probe_clock_calls == 1
    assert len(fake.views.fills_calls) == 2
    assert fake.views.fills_calls[0][2] == 200
    assert fake.views.fills_calls[1][2] == 1
    assert all(call[4] == 1 and call[5] == day_d for call in fake.views.fills_calls)

    # 3. Statement page: totals and fills list share the same single utc_today() call.
    stmt_clock_calls = 0

    def _flipping_stmt_today() -> date:
        nonlocal stmt_clock_calls
        stmt_clock_calls += 1
        return day_d if stmt_clock_calls == 1 else day_next

    monkeypatch.setattr(pool_portal, "utc_today", _flipping_stmt_today)
    fake.views.daily_calls.clear()
    fake.views.fills_calls.clear()

    stmt_resp = client.get(f"/provider/chutes/pool?account={ws.id}&days=1")
    assert stmt_resp.status_code == 200
    assert stmt_clock_calls == 1
    assert fake.views.daily_calls == [(ws.id, "chutes", 1, day_d)]
    assert fake.views.fills_calls == [(ws.id, "chutes", 50, None, 1, day_d)]

    soup = BeautifulSoup(stmt_resp.text, "html.parser")
    tables = soup.select("table.leaderboard-table")
    assert len(tables) == 2
    assert len(tables[0].select("tbody tr")) == 1
    assert tables[0].select("tbody tr td")[0].get_text(" ", strip=True) == "2026-12-07"
    assert tables[0].select("tbody tr td")[1].get_text(" ", strip=True) == "201"
    assert len(tables[1].select("tbody tr")) == 50


# --- 5F: Statement & CSV refuse another user's workspace without reading -----


def test_statement_and_csv_refuse_foreign_and_missing_account_without_reading_views(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    user, _session, _ws = _login(client)
    STORE.grant_provider_access(user.id, "chutes", role="viewer")

    # A second real user with a real workspace and real canned fills in the fake.
    other_user = STORE.ensure_user(
        "other@chutes.example",
        email="other@chutes.example",
        trial_credit_microdollars=0,
    )
    other_workspaces = STORE.list_workspaces_for_user(other_user.id)
    assert other_workspaces
    other_ws = other_workspaces[0]

    fake.views.fills[(other_ws.id, "chutes")] = [
        make_seller_fill(grant_id="other-grant-1", model="m/secret"),
    ]
    fake.views.daily[(other_ws.id, "chutes")] = [
        make_seller_day(day=date(2026, 12, 6), fills=1),
    ]
    fake.views.offers_calls.clear()
    fake.views.fills_calls.clear()
    fake.views.daily_calls.clear()

    r_other_html = client.get(f"/provider/chutes/pool?account={other_ws.id}")
    r_missing_html = client.get("/provider/chutes/pool?account=ws-does-not-exist")
    r_other_csv = client.get(f"/provider/chutes/pool.csv?account={other_ws.id}")
    r_missing_csv = client.get("/provider/chutes/pool.csv?account=ws-does-not-exist")

    for resp in (r_other_html, r_missing_html, r_other_csv, r_missing_csv):
        assert resp.status_code == 404
        assert "m/secret" not in resp.text
        assert "other-grant-1" not in resp.text

    assert r_other_html.text == r_missing_html.text
    assert r_other_csv.text == r_missing_csv.text
    assert fake.views.offers_calls == []
    assert fake.views.fills_calls == []
    assert fake.views.daily_calls == []


def test_statement_and_csv_page_66_char_grant_ids_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    user, _session, ws = _login(client)
    STORE.grant_provider_access(user.id, "chutes", role="viewer")

    base = datetime(2026, 12, 6, 18, 0, 0, 123456, tzinfo=UTC)
    grant_id_re = re.compile(r"^grant-[0-9]{19}-[0-9]{7}-[0-9a-f]{32}$")
    clear_part = f"{10**18 + 42:019d}"
    seq_part = f"{1:07d}"
    grant_ids = [
        f"grant-{clear_part}-{seq_part}-{0xABCDEF0123456789ABCDEF0123456700 + (100 - i):032x}"
        for i in range(55)
    ]
    assert all(len(gid) == 66 and grant_id_re.fullmatch(gid) for gid in grant_ids)

    # Fills 49 (last on page 1) and 50 (first on page 2) share created_at so
    # paging depends on the full 66-character grant_id cursor tie-breaker.
    fake.views.fills[(ws.id, "chutes")] = [
        make_seller_fill(
            grant_id=grant_ids[i],
            model=f"m/long-grant-{i:03d}",
            created_at=base - timedelta(seconds=49 if i in (49, 50) else i),
            updated_at=base - timedelta(seconds=i) + timedelta(seconds=5),
            status=GrantStatus.SETTLED,
        )
        for i in range(55)
    ]

    r1 = client.get(f"/provider/chutes/pool?account={ws.id}&days=30")
    assert r1.status_code == 200
    soup1 = BeautifulSoup(r1.text, "html.parser")
    fills_table1 = soup1.select("table.leaderboard-table")[1]
    page1_models = [
        tr.select_one("code.mono").get_text(" ", strip=True)  # type: ignore[union-attr]
        for tr in fills_table1.select("tbody tr")
    ]
    assert page1_models == [f"m/long-grant-{i:03d}" for i in range(50)]
    assert all(gid not in fills_table1.get_text() for gid in grant_ids)

    older_link = soup1.find("a", string="Older fills")
    assert older_link is not None
    older_href = str(older_link["href"])
    qs = parse_qs(urlsplit(older_href).query)
    assert qs["before_id"] == [grant_ids[49]]

    r2 = client.get(older_href)
    assert r2.status_code == 200
    soup2 = BeautifulSoup(r2.text, "html.parser")
    fills_table2 = soup2.select("table.leaderboard-table")[1]
    page2_models = [
        tr.select_one("code.mono").get_text(" ", strip=True)  # type: ignore[union-attr]
        for tr in fills_table2.select("tbody tr")
    ]
    assert page2_models == [f"m/long-grant-{i:03d}" for i in range(50, 55)]
    assert set(page1_models).isdisjoint(page2_models)
    assert soup2.find("a", string="Older fills") is None
    assert all(gid not in fills_table2.get_text() for gid in grant_ids)

    csv_resp = client.get(f"/provider/chutes/pool.csv?account={ws.id}&days=30")
    assert csv_resp.status_code == 200
    csv_rows = list(csv.DictReader(io.StringIO(csv_resp.text)))
    assert [row["grant_id"] for row in csv_rows] == grant_ids


def test_real_pool_exchange_get_auction_service_off_renders_provider_unavailable_and_post_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    def _raise_off(_settings: Settings) -> object:
        nonlocal calls
        calls += 1
        raise AuctionUnavailable("off")

    monkeypatch.setattr(auction_service, "get_auction_service", _raise_off)
    client = _make_client()
    user, session, ws = _login(client)
    STORE.grant_provider_access(user.id, "chutes", role="admin")
    tok = _csrf(session, user, "chutes")

    r_offers = client.get("/provider/chutes/offers")
    assert calls == 1
    assert r_offers.status_code == 503
    assert r_offers.headers.get("retry-after") == "30"
    assert r_offers.headers.get("content-type", "").startswith("text/html")
    assert r_offers.headers.get("cache-control") == "private, no-store"

    soup = BeautifulSoup(r_offers.text, "html.parser")
    main = soup.find("main")
    assert main is not None
    h1 = main.find("h1")
    assert h1 is not None
    assert h1.get_text(" ", strip=True) == "chutes Pool offers"
    notices = main.select(".notice")
    assert len(notices) == 1
    assert notices[0].get_text(" ", strip=True) == "Pool is not available right now. Try again in a minute."
    assert main.find("table") is None
    assert main.find("form") is None

    r_post = client.post(
        "/provider/chutes/offers",
        data={
            "csrf_token": tok,
            "choice": "advanced|moonshotai/kimi-k3",
            "limit_kind": "percent",
            "limit_percent": "80",
            "max_concurrency": "5",
            "workspace_id": ws.id,
        },
        headers=_ORIGIN,
        follow_redirects=False,
    )
    assert calls == 2
    assert r_post.status_code == 503
    assert r_post.headers.get("retry-after") == "30"
    assert "location" not in r_post.headers
    assert r_post.json()["error"]["message"] == "Pool is temporarily unavailable"
