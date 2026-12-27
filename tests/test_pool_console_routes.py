"""Route and rendering tests for the buyer Pool console pages (``routes/console/pool.py``)."""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import psycopg
import psycopg_pool
import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from tests.pool_fakes import FakeExchange, make_buyer_fill, make_order
from trusted_router import pool_portal
from trusted_router.catalog_registry import MODELS
from trusted_router.config import Settings, parse_auction_allowed_workspaces
from trusted_router.main import create_app
from trusted_router.storage import STORE
from trusted_router.storage_models import AuthSession, User, Workspace
from trusted_router.token_auction import service as auction_service
from trusted_router.token_auction.access import workspace_allowed
from trusted_router.token_auction.book import NotFoundError, RuleError
from trusted_router.token_auction.lifecycle import (
    OPEN_ORDER_STATUSES,
    GrantStatus,
    OnDeadline,
    OrderStatus,
)
from trusted_router.token_auction.service import AuctionUnavailable
from trusted_router.token_auction.views import ViewTimeout, ViewUnavailable


def _make_client(
    *,
    auction_enabled: bool = True,
    service_surface: str = "combined",
    rate_limit_enabled: bool = False,
    **settings_overrides: object,
) -> TestClient:
    extra: dict[str, object] = {}
    if auction_enabled and "auction_database_url" not in settings_overrides:
        extra["auction_database_url"] = "postgresql://unused@127.0.0.1:9/unused"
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
    email: str = "buyer@example.com",
    *,
    state: str = "active",
    workspace_id: str | None = None,
) -> tuple[User, AuthSession, Workspace]:
    user = STORE.ensure_user(email, email=email, trial_credit_microdollars=0)
    workspaces = STORE.list_workspaces_for_user(user.id)
    assert workspaces
    selected = (
        next(ws for ws in workspaces if ws.id == workspace_id)
        if workspace_id is not None
        else workspaces[0]
    )
    raw, session = STORE.create_auth_session(
        user_id=user.id,
        provider="email",
        label=email,
        ttl_seconds=3600,
        state=state,
        workspace_id=selected.id,
    )
    client.cookies.set("tr_session", raw)
    return user, session, selected


def _install_fake_exchange(monkeypatch: pytest.MonkeyPatch, fake: FakeExchange) -> None:
    monkeypatch.setattr(pool_portal, "pool_exchange", lambda _settings: fake.as_exchange())


def _assert_clean_main(html: str) -> BeautifulSoup:
    soup = BeautifulSoup(html, "html.parser")
    main = soup.find("main")
    assert main is not None
    assert main.find("script") is None
    assert main.find("style") is None
    for el in main.find_all(True):
        assert not el.has_attr("style"), f"inline style attribute on <{el.name}>"
        for attr in el.attrs:
            assert not attr.lower().startswith("on"), f"inline handler {attr} on <{el.name}>"
    return soup


# --- B1 / B2: Auth & feature switch ------------------------------------------


def test_unauthenticated_and_non_active_sessions_redirect_to_signin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()

    # No session cookie.
    for path in ("/console/pool", "/console/pool/orders/ord-1"):
        resp = client.get(path, follow_redirects=False)
        assert resp.status_code == 302
        assert resp.headers["location"] == "/?reason=signin"

    # Unknown session cookie.
    client.cookies.set("tr_session", "trsess-v1-unknown")
    for path in ("/console/pool", "/console/pool/orders/ord-1"):
        resp = client.get(path, follow_redirects=False)
        assert resp.status_code == 302
        assert resp.headers["location"] == "/?reason=signin"

    # Non-active session (pending_email).
    _login(client, "pending-buyer@example.com", state="pending_email")
    for path in ("/console/pool", "/console/pool/orders/ord-1"):
        resp = client.get(path, follow_redirects=False)
        assert resp.status_code == 302
        assert resp.headers["location"] == "/?reason=signin"

    # Closed user account.
    user, _sess, _ws = _login(client, "closed-buyer@example.com")
    STORE.close_user_account(user.id)
    for path in ("/console/pool", "/console/pool/orders/ord-1"):
        resp = client.get(path, follow_redirects=False)
        assert resp.status_code == 302
        assert resp.headers["location"] == "/?reason=signin"


def test_switch_off_returns_404_and_hides_sidebar_link_switch_on_shows_link(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)

    # Default settings: auction_enabled=False.
    client_off = _make_client(auction_enabled=False)
    _login(client_off, "switch-off@example.com")

    ordinary_404 = client_off.get("/console/does-not-exist", follow_redirects=False)
    assert ordinary_404.status_code == 404
    for path in ("/console/pool", "/console/pool/orders/ord-1"):
        resp = client_off.get(path, follow_redirects=False)
        assert resp.status_code == 404
        assert resp.text == ordinary_404.text

    for page in ("/console/settings", "/console/credits"):
        resp = client_off.get(page)
        assert resp.status_code == 200
        soup = BeautifulSoup(resp.text, "html.parser")
        aside_links = [(a.get_text(strip=True), str(a.get("href"))) for a in soup.select("aside a")]
        assert all(href != "/console/pool" for _, href in aside_links)
        assert all(text != "Pool" for text, _ in aside_links)

    # Switch on: auction_enabled=True.
    client_on = _make_client(auction_enabled=True)
    _user, _sess, ws = _login(client_on, "switch-on@example.com")
    fake.views.orders = [make_order(order_id="ord-nav-1", owner=ws.id, batch_id="batch-nav-1")]

    for page in ("/console/settings", "/console/credits"):
        resp = client_on.get(page)
        assert resp.status_code == 200
        soup = BeautifulSoup(resp.text, "html.parser")
        aside_links = [(a.get_text(strip=True), str(a.get("href"))) for a in soup.select("aside a")]
        obs_idx = aside_links.index(("Observability", "/console/activity"))
        assert aside_links[obs_idx + 1] == ("Pool", "/console/pool")
        assert all(a.get_text(strip=True) != "Pool" for a in soup.select("aside a.active"))

    r_list = client_on.get("/console/pool")
    assert r_list.status_code == 200
    soup_list = _assert_clean_main(r_list.text)
    assert [a.get_text(strip=True) for a in soup_list.select("aside a.active")] == ["Pool"]

    r_detail = client_on.get("/console/pool/orders/ord-nav-1")
    assert r_detail.status_code == 200
    soup_detail = _assert_clean_main(r_detail.text)
    assert [a.get_text(strip=True) for a in soup_detail.select("aside a.active")] == ["Pool"]

    # Read-only pages: no POST routes exist.
    assert client_on.post("/console/pool", headers={"Origin": "http://testserver"}).status_code == 405
    assert client_on.post("/console/pool/orders/ord-nav-1", headers={"Origin": "http://testserver"}).status_code == 405


# --- B2: Workspace scoping, switching, member access, uniform 404 ------------


def test_workspace_scoping_switching_and_uniform_404(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()

    user, _sess, ws1 = _login(client, "multi-ws@example.com")
    ws2 = STORE.create_workspace(user.id, "Second Workspace", trial_credit_microdollars=0)

    other_user = STORE.ensure_user("other-owner@example.com", email="other-owner@example.com", trial_credit_microdollars=0)
    foreign_ws = STORE.list_workspaces_for_user(other_user.id)[0]

    fake.views.orders = [
        make_order(order_id="ord-ws1", owner=ws1.id, batch_id="batch-ws1-only"),
        make_order(order_id="ord-ws2", owner=ws2.id, batch_id="batch-ws2-only"),
        make_order(order_id="ord-foreign", owner=foreign_ws.id, batch_id="batch-foreign-secret"),
    ]

    # Initially on ws1: sees only ws1, ignores any spoofed query parameters.
    r1 = client.get(f"/console/pool?owner={foreign_ws.id}&workspace_id={ws2.id}")
    assert r1.status_code == 200
    assert fake.views.list_orders_calls[-1] == (ws1.id, 20, None, None)
    assert "batch-ws1-only" in r1.text
    assert "batch-ws2-only" not in r1.text
    assert "batch-foreign-secret" not in r1.text

    # Workspace selector posts to /console/workspaces/select with next=/console/pool.
    soup1 = BeautifulSoup(r1.text, "html.parser")
    next_input = soup1.select_one('form.workspace-selector input[name="next"]')
    assert next_input is not None
    assert next_input.get("value") == "/console/pool"

    # Switch to ws2 via the console's own selector POST route.
    r_switch = client.post(
        "/console/workspaces/select",
        headers={"Origin": "http://testserver"},
        data={"workspace_id": ws2.id, "next": "/console/pool"},
        follow_redirects=False,
    )
    assert r_switch.status_code == 303
    assert r_switch.headers["location"] == "/console/pool"

    r2 = client.get("/console/pool")
    assert r2.status_code == 200
    assert fake.views.list_orders_calls[-1] == (ws2.id, 20, None, None)
    assert "batch-ws2-only" in r2.text
    assert "batch-ws1-only" not in r2.text
    assert "batch-foreign-secret" not in r2.text

    # Foreign order, unselected workspace's order, missing order, and malformed id
    # all answer the exact same HTTP 404 status and body.
    for headers in ({}, {"Accept": "application/json"}):
        r_missing = client.get("/console/pool/orders/does-not-exist", headers=headers)
        r_foreign = client.get("/console/pool/orders/ord-foreign", headers=headers)
        r_other_ws = client.get("/console/pool/orders/ord-ws1", headers=headers)
        r_malformed = client.get(f"/console/pool/orders/{'a' * 256}", headers=headers)

        assert r_missing.status_code == 404
        assert r_foreign.status_code == 404
        assert r_other_ws.status_code == 404
        assert r_malformed.status_code == 404
        assert r_foreign.text == r_missing.text
        assert r_other_ws.text == r_missing.text
        assert r_malformed.text == r_missing.text
        assert r_missing.json()["error"]["message"] == "Not Found"


def test_plain_member_sees_both_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()

    owner = STORE.ensure_user("team-owner@example.com", email="team-owner@example.com", trial_credit_microdollars=0)
    team_ws = STORE.list_workspaces_for_user(owner.id)[0]
    member_email = "plain-member@example.com"
    member = STORE.ensure_user(member_email, email=member_email, trial_credit_microdollars=0)
    STORE.add_members(team_ws.id, [member_email], role="member")
    assert STORE.user_is_member(member.id, team_ws.id)
    assert not STORE.user_can_manage(member.id, team_ws.id)

    _login(client, member_email, workspace_id=team_ws.id)

    fake.views.orders = [
        make_order(
            order_id="ord-member-1",
            owner=team_ws.id,
            batch_id="batch-member-visible",
            status=OrderStatus.FILLED,
            quantity=2,
            open_quantity=0,
            granted_quantity=0,
            done_quantity=2,
        )
    ]
    fake.views.buyer_fills["ord-member-1"] = [
        make_buyer_fill(
            grant_id="g-member-1",
            model="moonshotai/kimi-k3",
            provider="chutes",
            quantity=2,
            delivered_quantity=2,
        )
    ]

    r_list = client.get("/console/pool")
    assert r_list.status_code == 200
    assert "batch-member-visible" in r_list.text
    assert fake.views.list_orders_calls[-1] == (team_ws.id, 20, None, None)

    r_detail = client.get("/console/pool/orders/ord-member-1")
    assert r_detail.status_code == 200
    assert "batch-member-visible" in r_detail.text
    assert "MoonshotAI: Kimi K3" in r_detail.text
    assert fake.views.get_order_for_calls[-1] == (team_ws.id, "ord-member-1")
    assert fake.views.order_fills_calls[-1] == (team_ws.id, "ord-member-1")


def test_auction_allowed_workspaces_does_not_gate_buyer_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    _user, _sess, ws = _login(client, "allowlist-buyer@example.com")

    allowed_other_ws = "other-allowed-ws"
    assert allowed_other_ws != ws.id
    monkeypatch.setattr(
        Settings,
        "auction_allowed_workspace_ids",
        parse_auction_allowed_workspaces(allowed_other_ws),
    )
    assert not workspace_allowed(
        Settings(_env_file=None, environment="test"),
        ws.id,
    )

    fake.views.orders = [
        make_order(
            order_id="ord-allowlist-1",
            owner=ws.id,
            batch_id="batch-allowlist-1",
            status=OrderStatus.FILLED,
            quantity=2,
            open_quantity=0,
            granted_quantity=0,
            done_quantity=2,
        )
    ]
    fake.views.buyer_fills["ord-allowlist-1"] = [
        make_buyer_fill(
            grant_id="g-allowlist-1",
            model="moonshotai/kimi-k3",
            provider="chutes",
            quantity=2,
            delivered_quantity=2,
        )
    ]

    r_list = client.get("/console/pool")
    assert r_list.status_code == 200
    assert "batch-allowlist-1" in r_list.text
    assert "/console/pool/orders/ord-allowlist-1" in r_list.text
    assert fake.views.list_orders_calls[-1] == (ws.id, 20, None, None)

    r_detail = client.get("/console/pool/orders/ord-allowlist-1")
    assert r_detail.status_code == 200
    assert "batch-allowlist-1" in r_detail.text
    assert "MoonshotAI: Kimi K3" in r_detail.text
    assert fake.views.get_order_for_calls[-1] == (ws.id, "ord-allowlist-1")
    assert fake.views.order_fills_calls[-1] == (ws.id, "ord-allowlist-1")


# --- B3: Empty state, all statuses, limits, deadlines, requests, money -------


def test_empty_state_mentions_docs_pool_as_text_not_link(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    _login(client, "empty-buyer@example.com")

    resp = client.get("/console/pool")
    assert resp.status_code == 200
    soup = _assert_clean_main(resp.text)
    assert "/docs/pool" in soup.find("main").get_text()  # type: ignore[union-attr]
    assert soup.find("a", href="/docs/pool") is None


def test_all_order_states_limits_deadlines_requests_and_money_rules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    _user, _sess, ws = _login(client, "states-buyer@example.com")
    base = datetime(2026, 12, 6, 16, 0, 0, tzinfo=UTC)

    orders = [
        # 1. pending_new: pegged 85% Professional, spot, no Released line.
        make_order(
            order_id="ord-pending",
            owner=ws.id,
            batch_id="batch-pending",
            grade="professional",
            status=OrderStatus.PENDING_NEW,
            quantity=10,
            open_quantity=10,
            granted_quantity=0,
            done_quantity=0,
            limit_bps=8_500,
            limit_price=35_945_945,
            on_deadline=OnDeadline.SPOT,
            hold_microdollars=500,
            charged_microdollars=0,
            created_at=base - timedelta(minutes=1),
        ),
        # 2. new: fixed price (limit_bps=None), cancel, no Released line.
        make_order(
            order_id="ord-new",
            owner=ws.id,
            batch_id="batch-new",
            grade="advanced",
            status=OrderStatus.NEW,
            quantity=6,
            open_quantity=6,
            granted_quantity=0,
            done_quantity=0,
            limit_bps=None,
            limit_price=50_000_000,
            on_deadline=OnDeadline.CANCEL,
            hold_microdollars=1_000,
            charged_microdollars=0,
            created_at=base - timedelta(minutes=2),
        ),
        # 3. partially_filled: working, no Released line.
        make_order(
            order_id="ord-partial",
            owner=ws.id,
            batch_id="batch-partial",
            grade="efficient",
            status=OrderStatus.PARTIALLY_FILLED,
            quantity=10,
            open_quantity=4,
            granted_quantity=2,
            done_quantity=4,
            hold_microdollars=2_000,
            charged_microdollars=250,
            created_at=base - timedelta(minutes=3),
        ),
        # 4. filled with granted=0: shows Released, sub-cent precision preserved!
        make_order(
            order_id="ord-filled-done",
            owner=ws.id,
            batch_id="batch-filled-done",
            status=OrderStatus.FILLED,
            quantity=8,
            open_quantity=0,
            granted_quantity=0,
            done_quantity=8,
            hold_microdollars=500,
            charged_microdollars=1,
            created_at=base - timedelta(minutes=4),
        ),
        # 5. filled with granted > 0: still running -> NO Released line!
        make_order(
            order_id="ord-filled-running",
            owner=ws.id,
            batch_id="batch-filled-running",
            status=OrderStatus.FILLED,
            quantity=8,
            open_quantity=0,
            granted_quantity=3,
            done_quantity=5,
            hold_microdollars=900,
            charged_microdollars=300,
            created_at=base - timedelta(minutes=5),
        ),
        # 6. canceled with granted=0 and left > 0: shows Released and not-run note.
        make_order(
            order_id="ord-canceled-final",
            owner=ws.id,
            batch_id="batch-canceled-final",
            status=OrderStatus.CANCELED,
            quantity=10,
            open_quantity=0,
            granted_quantity=0,
            done_quantity=3,
            on_deadline=OnDeadline.SPOT,
            hold_microdollars=1_000,
            charged_microdollars=300,
            created_at=base - timedelta(minutes=6),
        ),
        # 7. expired + spot + granted=0 + left > 0: spot sentence + Released.
        make_order(
            order_id="ord-expired-spot",
            owner=ws.id,
            batch_id="batch-expired-spot",
            status=OrderStatus.EXPIRED,
            quantity=9,
            open_quantity=0,
            granted_quantity=0,
            done_quantity=4,
            on_deadline=OnDeadline.SPOT,
            hold_microdollars=800,
            charged_microdollars=200,
            created_at=base - timedelta(minutes=7),
        ),
        # 8. expired + cancel + granted > 0 + left > 0: not-run note, NO Released yet.
        make_order(
            order_id="ord-expired-cancel-running",
            owner=ws.id,
            batch_id="batch-expired-cancel-running",
            status=OrderStatus.EXPIRED,
            quantity=7,
            open_quantity=0,
            granted_quantity=2,
            done_quantity=1,
            on_deadline=OnDeadline.CANCEL,
            hold_microdollars=700,
            charged_microdollars=100,
            created_at=base - timedelta(minutes=8),
        ),
        # 9. expired + spot + left == 0 (all granted): no left-over sentence, no Released.
        make_order(
            order_id="ord-expired-zero-left",
            owner=ws.id,
            batch_id="batch-expired-zero-left",
            status=OrderStatus.EXPIRED,
            quantity=5,
            open_quantity=0,
            granted_quantity=2,
            done_quantity=3,
            on_deadline=OnDeadline.SPOT,
            hold_microdollars=500,
            charged_microdollars=200,
            created_at=base - timedelta(minutes=9),
        ),
        # 10. rejected: "Nothing was held or run." and NO money lines.
        make_order(
            order_id="ord-rejected",
            owner=ws.id,
            batch_id="batch-rejected",
            status=OrderStatus.REJECTED,
            quantity=4,
            open_quantity=0,
            granted_quantity=0,
            done_quantity=0,
            hold_microdollars=400,
            charged_microdollars=0,
            created_at=base - timedelta(minutes=10),
        ),
    ]
    fake.views.orders = orders

    resp = client.get("/console/pool")
    assert resp.status_code == 200
    soup = _assert_clean_main(resp.text)

    cards_by_batch: dict[str, str] = {}
    card_hrefs_by_batch: dict[str, str] = {}
    for article in soup.select("main article.panel"):
        code = article.find("code")
        assert code is not None
        batch = code.get_text(strip=True)
        cards_by_batch[batch] = article.get_text(" ", strip=True)
        link = article.find("a", string="Show fills")
        assert link is not None
        card_hrefs_by_batch[batch] = str(link["href"])

    assert len(cards_by_batch) == 10
    assert card_hrefs_by_batch["batch-pending"] == "/console/pool/orders/ord-pending"
    assert card_hrefs_by_batch["batch-rejected"] == "/console/pool/orders/ord-rejected"

    # 1. pending_new
    c1 = cards_by_batch["batch-pending"]
    assert "Being placed" in c1
    assert "Professional" in c1
    assert "85% of the Professional index" in c1
    assert "at most $0.3595 per million input tokens and $1.438 per million output tokens" in c1
    assert "At the deadline, requests still open run at the ordinary price" in c1
    assert "10 requests: 0 finished, 0 running, 10 waiting" in c1
    assert "Held: $0.0005" in c1
    assert "the worst case at your limit, taken when the order was placed" in c1
    assert "Charged: $0.00" in c1
    assert "Released:" not in c1

    # 2. new + fixed price + cancel on deadline
    c2 = cards_by_batch["batch-new"]
    assert "Waiting for a round" in c2
    assert "Advanced" in c2
    assert "At most $0.50 per million input tokens and $2.00 per million output tokens" in c2
    assert "of the Advanced index" not in c2
    assert "At the deadline, requests still open are canceled" in c2
    assert "6 requests: 0 finished, 0 running, 6 waiting" in c2
    assert "Released:" not in c2

    # 3. partially_filled
    c3 = cards_by_batch["batch-partial"]
    assert "Partly filled" in c3
    assert "Efficient" in c3
    assert "10 requests: 4 finished, 2 running, 4 waiting" in c3
    assert "Released:" not in c3

    # 4. filled with granted=0 + sub-cent precision
    c4 = cards_by_batch["batch-filled-done"]
    assert "Filled" in c4
    assert "8 requests: 8 finished, 0 running, 0 waiting" in c4
    assert "Held: $0.0005" in c4
    assert "Charged: $0.000001" in c4
    assert "Released: $0.000499" in c4
    assert "$0.00 " not in c4 and not c4.endswith("$0.00")

    # 5. filled with granted > 0 -> no Released
    c5 = cards_by_batch["batch-filled-running"]
    assert "Filled" in c5
    assert "8 requests: 5 finished, 3 running, 0 waiting" in c5
    assert "Released:" not in c5

    # 6. canceled with granted=0 and left=7 -> not run note + Released
    c6 = cards_by_batch["batch-canceled-final"]
    assert "Canceled" in c6
    assert "3 finished, 0 running, 7 not filled" in c6
    assert "The 7 requests not filled were not run and not charged." in c6
    assert "Released: $0.0007" in c6

    # 7. expired + spot + granted=0 + left=5 -> spot note + Released
    c7 = cards_by_batch["batch-expired-spot"]
    assert "Deadline passed" in c7
    assert "4 finished, 0 running, 5 not filled" in c7
    assert (
        "The 5 requests not filled were sent to run at the ordinary price; "
        "they are billed as ordinary requests and show under Observability, not here."
    ) in c7
    assert "Released: $0.0006" in c7

    # 8. expired + cancel + granted=2 + left=4 -> not-run note, NO Released
    c8 = cards_by_batch["batch-expired-cancel-running"]
    assert "Deadline passed" in c8
    assert "1 finished, 2 running, 4 not filled" in c8
    assert "The 4 requests not filled were not run and not charged." in c8
    assert "Released:" not in c8

    # 9. expired + spot + closed=0 (matched whole Instant order) -> labeled "Filled", no leftover sentence, NO Released (granted=2)
    c9 = cards_by_batch["batch-expired-zero-left"]
    assert "Filled" in c9
    assert "Deadline passed" not in c9
    assert "3 finished, 2 running, 0 not filled" in c9
    assert "requests not filled were" not in c9
    assert "Released:" not in c9

    # 10. rejected -> Nothing was held or run, NO money lines
    c10 = cards_by_batch["batch-rejected"]
    assert "Refused: your credits did not cover the hold" in c10
    assert "Nothing was held or run." in c10
    assert "Held:" not in c10
    assert "Charged:" not in c10
    assert "Released:" not in c10
    assert "the worst case at your limit, taken when the order was placed" not in c10


# --- B5: Never expose forbidden internal fields ------------------------------


def test_forbidden_fields_never_appear_on_either_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    _user, _sess, ws = _login(client, "b5-secrecy@example.com")

    hidden_key_hash = "FORBIDDEN_API_KEY_HASH_987654321"
    hidden_sequence = 887766554
    hidden_grant_id = "FORBIDDEN_GRANT_ID_11223344"
    hidden_clear_id = 998877665

    fake.views.orders = [
        make_order(
            order_id="ord-hidden-check",
            owner=ws.id,
            batch_id="batch-public-id",
            api_key_hash=hidden_key_hash,
            sequence=hidden_sequence,
            status=OrderStatus.FILLED,
            quantity=2,
            open_quantity=0,
            granted_quantity=0,
            done_quantity=2,
        )
    ]
    fake.views.buyer_fills["ord-hidden-check"] = [
        make_buyer_fill(
            grant_id=hidden_grant_id,
            clear_id=hidden_clear_id,
            model="moonshotai/kimi-k3",
            provider="chutes",
        )
    ]

    for path in ("/console/pool", "/console/pool/orders/ord-hidden-check"):
        resp = client.get(path)
        assert resp.status_code == 200
        assert "batch-public-id" in resp.text
        assert hidden_key_hash not in resp.text
        assert str(hidden_sequence) not in resp.text
        assert ws.id not in resp.text
        assert hidden_grant_id not in resp.text
        assert str(hidden_clear_id) not in resp.text


# --- B4: Order detail page, fills ordering, cap at 200, empty fills ----------


def test_order_detail_fills_newest_first_states_models_providers_and_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    _user, _sess, ws = _login(client, "detail-buyer@example.com")
    base = datetime(2026, 12, 6, 18, 0, 0, tzinfo=UTC)

    fake.views.orders = [
        make_order(
            order_id="ord-no-fills",
            owner=ws.id,
            batch_id="batch-no-fills",
            status=OrderStatus.NEW,
        ),
        make_order(
            order_id="ord-with-fills",
            owner=ws.id,
            batch_id="batch-with-fills",
            status=OrderStatus.PARTIALLY_FILLED,
            quantity=12,
            open_quantity=2,
            granted_quantity=6,
            done_quantity=4,
            hold_microdollars=1_000,
            charged_microdollars=7,
        ),
    ]

    # Empty fills case.
    r_empty = client.get("/console/pool/orders/ord-no-fills")
    assert r_empty.status_code == 200
    soup_empty = _assert_clean_main(r_empty.text)
    assert "No fills for this order yet." in r_empty.text
    assert soup_empty.find("a", href="/console/pool") is not None

    # Four fills covering all 4 states, catalog + unknown model, named + unnamed provider.
    fake.views.buyer_fills["ord-with-fills"] = [
        make_buyer_fill(
            grant_id="g-oldest",
            clear_id=101,
            model="moonshotai/kimi-k3",
            provider="chutes",
            quantity=4,
            delivered_quantity=4,
            price=35_945_945,
            status=GrantStatus.SETTLED,
            charged_microdollars=7,
            created_at=base + timedelta(minutes=1),
        ),
        make_buyer_fill(
            grant_id="g-second",
            clear_id=102,
            model="z-ai/glm-5.2",
            provider=None,
            quantity=2,
            delivered_quantity=0,
            price=50_000_000,
            status=GrantStatus.LAPSED,
            charged_microdollars=0,
            created_at=base + timedelta(minutes=2),
        ),
        make_buyer_fill(
            grant_id="g-third",
            clear_id=103,
            model="vendor/unlisted-model-v1",
            provider=None,
            quantity=3,
            delivered_quantity=1,
            price=25_000_000,
            status=GrantStatus.CLAIMED,
            charged_microdollars=0,
            created_at=base + timedelta(minutes=3),
        ),
        make_buyer_fill(
            grant_id="g-newest",
            clear_id=104,
            model="deepseek/deepseek-v4.1-flash-1017",
            provider="tinfoil",
            quantity=3,
            delivered_quantity=0,
            price=10_000_000,
            status=GrantStatus.OFFERED,
            charged_microdollars=0,
            created_at=base + timedelta(minutes=4),
        ),
    ]

    r_fills = client.get("/console/pool/orders/ord-with-fills")
    assert r_fills.status_code == 200
    soup = _assert_clean_main(r_fills.text)
    rows = soup.select("main table tbody tr")
    assert len(rows) == 4

    row_texts = [row.get_text(" ", strip=True) for row in rows]
    # Newest first!
    assert "deepseek/deepseek-v4.1-flash-1017" in row_texts[0]
    assert "DeepSeek: DeepSeek V4.1 Flash 1017" in row_texts[0]
    assert "tinfoil" in row_texts[0]
    assert "0 of 3 requests delivered" in row_texts[0]
    assert "Waiting for the gateway" in row_texts[0]
    assert "$0.10 / 1M in · $0.40 / 1M out" in row_texts[0]

    assert "vendor/unlisted-model-v1" in row_texts[1]
    assert "Not named" in row_texts[1]
    assert "1 of 3 requests delivered" in row_texts[1]
    assert "Running" in row_texts[1]

    assert "Z.ai: GLM 5.2" in row_texts[2]
    assert "z-ai/glm-5.2" in row_texts[2]
    assert "Not named" in row_texts[2]
    assert "0 of 2 requests delivered" in row_texts[2]
    assert "Handed back, not charged" in row_texts[2]
    assert "$0.50 / 1M in · $2.00 / 1M out" in row_texts[2]

    assert "MoonshotAI: Kimi K3" in row_texts[3]
    assert "moonshotai/kimi-k3" in row_texts[3]
    assert "chutes" in row_texts[3]
    assert "4 of 4 requests delivered" in row_texts[3]
    assert "Settled" in row_texts[3]
    assert "$0.000007" in row_texts[3]
    assert "$0.3595 / 1M in · $1.438 / 1M out" in row_texts[3]

    # Link back to list exists.
    assert soup.find("a", href="/console/pool") is not None


def test_order_detail_caps_at_newest_200_of_201_fills(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    _user, _sess, ws = _login(client, "cap-buyer@example.com")
    base = datetime(2026, 12, 6, 12, 0, 0, tzinfo=UTC)

    fake.views.orders = [
        make_order(
            order_id="ord-many-fills",
            owner=ws.id,
            batch_id="batch-many-fills",
            status=OrderStatus.FILLED,
            quantity=201,
            open_quantity=0,
            granted_quantity=0,
            done_quantity=201,
        )
    ]
    fake.views.buyer_fills["ord-many-fills"] = [
        make_buyer_fill(
            grant_id=f"g-{i:03d}",
            clear_id=2000 + i,
            model=f"model/fill-{i:03d}",
            provider=None,
            quantity=1,
            delivered_quantity=1,
            created_at=base + timedelta(seconds=i),
        )
        for i in range(201)
    ]

    resp = client.get("/console/pool/orders/ord-many-fills")
    assert resp.status_code == 200
    assert "Showing the newest 200 of 201 fills." in resp.text
    soup = _assert_clean_main(resp.text)
    rows = soup.select("main table tbody tr")
    assert len(rows) == 200
    # Newest fill (200) is first; fill 001 is last; oldest fill (000) is omitted.
    assert "model/fill-200" in rows[0].get_text()
    assert "model/fill-001" in rows[-1].get_text()
    assert "model/fill-000" not in resp.text


# --- B3: Cursor pagination & malformed cursors -------------------------------


def test_cursor_pagination_round_trip_and_malformed_cursors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    _user, _sess, ws = _login(client, "pager-buyer@example.com")
    base = datetime(2026, 12, 6, 20, 0, 0, tzinfo=UTC)

    fake.views.orders = [
        make_order(
            order_id=f"ord-{i:03d}",
            owner=ws.id,
            batch_id=f"batch-{i:03d}",
            created_at=base - timedelta(seconds=i),
        )
        for i in range(25)
    ]

    r1 = client.get("/console/pool")
    assert r1.status_code == 200
    assert fake.views.list_orders_calls[-1] == (ws.id, 20, None, None)
    soup1 = _assert_clean_main(r1.text)
    assert len(soup1.select("main article.panel")) == 20

    older_link = soup1.find("a", string="Older orders")
    assert older_link is not None
    older_href = str(older_link["href"])
    qs = parse_qs(urlsplit(older_href).query)
    expected_ts = base - timedelta(seconds=19)
    assert qs["before_id"] == ["ord-019"]
    assert qs["before_at"] == [pool_portal.format_iso_utc(expected_ts)]

    r2 = client.get(older_href)
    assert r2.status_code == 200
    assert fake.views.list_orders_calls[-1] == (ws.id, 20, (expected_ts, "ord-019"), None)
    soup2 = _assert_clean_main(r2.text)
    assert len(soup2.select("main article.panel")) == 5
    assert "batch-020" in r2.text
    assert "batch-024" in r2.text
    assert "batch-019" not in r2.text
    assert soup2.find("a", string="Older orders") is None
    assert soup2.find("a", string="Newest orders") is not None

    # Malformed or half-given cursors -> HTTP 400.
    for bad_query in (
        "before_at=2026-12-06T00:00:00Z",
        "before_id=ord-001",
        "before_at=2026-12-06T00:00:00&before_id=ord-001",
        "before_at=not-a-date&before_id=ord-001",
        f"before_at=2026-12-06T00:00:00Z&before_id={'x' * 256}",
    ):
        resp = client.get(f"/console/pool?{bad_query}")
        assert resp.status_code == 400, bad_query


# --- B6 / A2: Exchange unavailability -> 503 HTML page + Retry-After: 30 -----


def _assert_buyer_unavailable_page(
    resp: object,
    *,
    expected_heading: str,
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
    assert "/console/pool" in aside_hrefs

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
        AuctionUnavailable("secret-buyer-auction-disabled"),
        ViewTimeout("secret-buyer-view-timeout"),
        ViewUnavailable("secret-buyer-view-unavailable"),
        psycopg.OperationalError("secret-buyer-pg-conn-refused"),
        psycopg.InterfaceError("secret-buyer-pg-interface-closed"),
        psycopg_pool.PoolTimeout("secret-buyer-pool-exhausted"),
        psycopg_pool.PoolClosed("secret-buyer-pool-closed"),
        psycopg.errors.UndefinedTable('secret relation "auction_orders" missing'),
        psycopg.errors.UndefinedColumn('secret column "api_key_hash" missing'),
        psycopg.errors.InsufficientPrivilege("secret permission denied auction_orders"),
    ],
)
def test_exchange_unavailability_returns_503_with_retry_after_on_both_pages(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    exc: Exception,
) -> None:
    assert isinstance(pool_portal.UNAVAILABLE_ERRORS, tuple)
    assert type(exc) in pool_portal.UNAVAILABLE_ERRORS
    secret_text = str(exc)

    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    _user, _sess, ws = _login(client, "unavail-buyer@example.com")
    fake.views.orders = [make_order(order_id="ord-503", owner=ws.id)]

    with caplog.at_level(logging.ERROR):
        # 1. list_orders fails.
        fake.views.errors["list_orders"] = exc
        r_list = client.get("/console/pool")
        _assert_buyer_unavailable_page(
            r_list,
            expected_heading="Pool orders",
            secret_exc_text=secret_text,
        )

        # 2. get_order_for fails.
        fake.views.errors["get_order_for"] = exc
        r_get = client.get("/console/pool/orders/ord-503")
        _assert_buyer_unavailable_page(
            r_get,
            expected_heading="Pool order",
            secret_exc_text=secret_text,
        )

        # 3. get_order_for succeeds, order_fills fails.
        fake.views.errors.pop("get_order_for")
        fake.views.errors["order_fills"] = exc
        r_fills = client.get("/console/pool/orders/ord-503")
        _assert_buyer_unavailable_page(
            r_fills,
            expected_heading="Pool order",
            secret_exc_text=secret_text,
        )

    records = [r for r in caplog.records if r.getMessage() == "pool_portal.exchange_unavailable"]
    assert len(records) == 3
    for rec in records:
        assert ws.id not in rec.getMessage()
        assert "ord-503" not in rec.getMessage()


def test_a2_doorway_failure_renders_unavailable_page_for_both_buyer_pages(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    exc = ViewUnavailable("secret-buyer-doorway-unavailable")
    fake = FakeExchange()
    fake.doorway_error = exc
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    _login(client, "doorway-buyer@example.com")

    with caplog.at_level(logging.ERROR):
        r_list = client.get("/console/pool")
        r_detail = client.get("/console/pool/orders/ord-any")

    _assert_buyer_unavailable_page(
        r_list,
        expected_heading="Pool orders",
        secret_exc_text=str(exc),
    )
    _assert_buyer_unavailable_page(
        r_detail,
        expected_heading="Pool order",
        secret_exc_text=str(exc),
    )
    records = [r for r in caplog.records if r.getMessage() == "pool_portal.exchange_unavailable"]
    assert len(records) == 2


def test_a3_opaque_128_byte_order_id_with_special_chars_and_cross_workspace_404(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    _user, _sess, ws = _login(client, "opaque-buyer@example.com")

    prefix = "ord/a b?c#d%e/é/"
    opaque_id = prefix + "x" * (128 - len(prefix.encode("utf-8")))
    assert len(opaque_id.encode("utf-8")) == 128

    fake.views.orders = [
        make_order(
            order_id=opaque_id,
            batch_id=opaque_id,
            owner=ws.id,
            status=OrderStatus.FILLED,
            quantity=2,
            open_quantity=0,
            granted_quantity=0,
            done_quantity=2,
        )
    ]
    fake.views.buyer_fills[opaque_id] = [
        make_buyer_fill(
            grant_id="g-opaque-1",
            model="moonshotai/kimi-k3",
            provider="chutes",
            quantity=2,
            delivered_quantity=2,
        )
    ]

    r_list = client.get("/console/pool")
    assert r_list.status_code == 200
    soup_list = _assert_clean_main(r_list.text)
    link = soup_list.find("a", string="Show fills")
    assert link is not None
    href = str(link["href"])

    # Fetch the exact href emitted in the list page's HTML.
    r_detail = client.get(href)
    assert r_detail.status_code == 200
    soup_detail = _assert_clean_main(r_detail.text)
    assert opaque_id in soup_detail.find("main").get_text()  # type: ignore[union-attr]
    assert fake.views.get_order_for_calls[-1] == (ws.id, opaque_id)
    assert fake.views.order_fills_calls[-1] == (ws.id, opaque_id)

    # Another workspace's member gets the same 404 on that exact href.
    other_client = _make_client()
    _login(other_client, "other-opaque-buyer@example.com")
    r_other = other_client.get(href)
    r_missing = other_client.get("/console/pool/orders/does-not-exist")
    assert r_other.status_code == 404
    assert r_missing.status_code == 404
    assert r_other.text == r_missing.text


def test_b1_orders_cursor_refuses_nul_and_control_characters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    _login(client, "b1-cursor-buyer@example.com")

    r_baseline = client.get("/console/pool?before_at=not-a-date&before_id=ord-001")
    assert r_baseline.status_code == 400

    for encoded_ts in (
        "2026-12-06T00:00:00Z%00",
        "2026-12-06T00:00:00Z%00garbage",
        "2026-12-06T00:00:00Z%0A",
        "2026-12-06T00:00:00Z%0D",
        "2026-12-06T00:00:00Z%09",
        "2026-12-06T00:00:00%1FZ",
        "2026-12-06T00:00:00Z%7F",
    ):
        resp = client.get(f"/console/pool?before_at={encoded_ts}&before_id=ord-001")
        assert resp.status_code == 400, encoded_ts
        assert resp.json()["error"]["message"] == r_baseline.json()["error"]["message"]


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


def test_b4_buyer_pool_pages_match_console_sibling_document_scripts_styles_and_handlers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    user, _sess, ws = _login(client, "b4-console-buyer@example.com")
    # Also create a second workspace so the shared sidebar's workspace selector is exercised.
    STORE.create_workspace(user.id, "Second Workspace", trial_credit_microdollars=0)

    fake.views.orders = [make_order(order_id="ord-b4", batch_id="batch-b4", owner=ws.id)]
    fake.views.buyer_fills["ord-b4"] = [make_buyer_fill(grant_id="g-b4")]

    sibling_resp = client.get("/console/routing")
    assert sibling_resp.status_code == 200
    sib_sheets, sib_scripts, sib_bodies, sib_styles, sib_on = _doc_assets(sibling_resp.text)
    assert sib_sheets
    assert sib_scripts

    for path in ("/console/pool", "/console/pool/orders/ord-b4"):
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

    # Unavailable 503 HTML variants also match the console sibling's document assets.
    fake.doorway_error = ViewUnavailable("down")
    for path in ("/console/pool", "/console/pool/orders/ord-b4"):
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


def test_a3_buyer_pages_apply_wrapping_classes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    _user, _sess, ws = _login(client, "wrap-buyer@example.com")

    long_id = "ord" + "a" * 125
    fake.views.orders = [
        make_order(
            order_id=long_id,
            batch_id=long_id,
            owner=ws.id,
            status=OrderStatus.REJECTED,
        )
    ]
    fake.views.buyer_fills[long_id] = [
        make_buyer_fill(
            grant_id="g-wrap-1",
            model="vendor/very-long-unbroken-model-identifier-v1",
            provider="chutes",
        )
    ]

    r_list = client.get("/console/pool")
    assert r_list.status_code == 200
    soup_list = _assert_clean_main(r_list.text)
    list_head = soup_list.select_one("main article.panel > .panel-head")
    assert list_head is not None
    assert "pool-wrap" in (list_head.get("class") or [])

    r_detail = client.get(f"/console/pool/orders/{long_id}")
    assert r_detail.status_code == 200
    soup_detail = _assert_clean_main(r_detail.text)
    detail_head = soup_detail.select_one("main article.panel > .panel-head")
    assert detail_head is not None
    assert "pool-wrap" in (detail_head.get("class") or [])
    fill_tds = soup_detail.select("main table tbody tr")[0].select("td")
    for idx in (0, 1, 2, 3, 4):
        assert "pool-wrap" in (fill_tds[idx].get("class") or []), idx


# --- B8 / B10: XSS escaping and no inline script or on... attributes ---------


def test_xss_escaping_for_batch_id_and_model_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    _user, _sess, ws = _login(client, "xss-buyer@example.com")

    xss_batch = '<script>alert("batch")</script>'
    xss_model_id = '<script>alert("model-id")</script>'
    xss_model_name = 'Model <script>alert("model-name")</script>'
    catalog_key = "xss/catalog-model"
    monkeypatch.setitem(
        MODELS,
        catalog_key,
        replace(next(iter(MODELS.values())), id=catalog_key, name=xss_model_name),
    )

    fake.views.orders = [
        make_order(
            order_id="ord-xss",
            owner=ws.id,
            batch_id=xss_batch,
        )
    ]
    fake.views.buyer_fills["ord-xss"] = [
        make_buyer_fill(
            grant_id="g-xss-1",
            model=xss_model_id,
            provider='<img src=x onerror="alert(1)">',
        ),
        make_buyer_fill(
            grant_id="g-xss-2",
            model=catalog_key,
            provider=None,
        ),
    ]

    r_list = client.get("/console/pool")
    assert r_list.status_code == 200
    _assert_clean_main(r_list.text)
    assert xss_batch not in r_list.text
    assert "&lt;script&gt;alert(&#34;batch&#34;)&lt;/script&gt;" in r_list.text

    r_detail = client.get("/console/pool/orders/ord-xss")
    assert r_detail.status_code == 200
    _assert_clean_main(r_detail.text)
    assert xss_batch not in r_detail.text
    assert xss_model_id not in r_detail.text
    assert xss_model_name not in r_detail.text
    assert '<img src=x onerror="alert(1)">' not in r_detail.text
    assert "&lt;script&gt;alert(&#34;batch&#34;)&lt;/script&gt;" in r_detail.text
    assert "&lt;script&gt;alert(&#34;model-id&#34;)&lt;/script&gt;" in r_detail.text
    assert "&lt;script&gt;alert(&#34;model-name&#34;)&lt;/script&gt;" in r_detail.text


# --- B9: FakeViews buyer contract sanity checks ------------------------------


def test_fake_views_buyer_methods_match_real_error_and_filter_contract() -> None:
    fake = FakeExchange()
    fake.views.orders = [
        make_order(order_id="o1", owner="ws-a", status=OrderStatus.NEW),
        make_order(order_id="o2", owner="ws-a", status=OrderStatus.FILLED),
        make_order(order_id="o3", owner="ws-b", status=OrderStatus.NEW),
    ]

    assert [o.order_id for o in fake.views.list_orders("ws-a", status=OrderStatus.FILLED)] == ["o2"]
    assert [o.order_id for o in fake.views.list_orders("ws-b")] == ["o3"]

    with pytest.raises(NotFoundError) as missing_exc:
        fake.views.get_order_for("ws-a", "no-such")
    with pytest.raises(NotFoundError) as foreign_exc:
        fake.views.get_order_for("ws-a", "o3")
    assert str(missing_exc.value) == "order 'no-such' does not exist"
    assert str(foreign_exc.value) == "order 'o3' does not exist"

    with pytest.raises(NotFoundError) as foreign_fills_exc:
        fake.views.order_fills("ws-a", "o3")
    assert str(foreign_fills_exc.value) == str(foreign_exc.value)

    with pytest.raises(RuleError):
        fake.views.get_order_for("ws-a", "x" * 256)
    with pytest.raises(RuleError):
        fake.views.list_orders("ws-a", limit=0)


# --- Display: thousands separators on buyer pages ----------------------------


def test_orders_page_formats_large_request_counts_with_thousands_separators(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    _user, _sess, ws = _login(client, "counts-orders@example.com")
    base = datetime(2026, 12, 6, 12, 0, 0, tzinfo=UTC)

    fake.views.orders = [
        make_order(
            order_id="ord-large-active",
            owner=ws.id,
            batch_id="batch-large-active",
            status=OrderStatus.PARTIALLY_FILLED,
            quantity=12_500,
            done_quantity=10_000,
            granted_quantity=1_500,
            open_quantity=1_000,
            created_at=base,
        ),
        make_order(
            order_id="ord-large-expired",
            owner=ws.id,
            batch_id="batch-large-expired",
            status=OrderStatus.EXPIRED,
            on_deadline=OnDeadline.CANCEL,
            quantity=15_000,
            done_quantity=2_000,
            granted_quantity=0,
            open_quantity=0,
            created_at=base - timedelta(minutes=1),
        ),
    ]

    resp = client.get("/console/pool")
    assert resp.status_code == 200
    soup = _assert_clean_main(resp.text)
    main_text = soup.find("main").get_text(" ", strip=True)  # type: ignore[union-attr]

    assert "12,500 requests: 10,000 finished, 1,500 running, 1,000 waiting" in main_text
    assert "2,000 finished, 0 running, 13,000 not filled" in main_text
    assert "The 13,000 requests not filled were not run and not charged." in main_text
    for raw in ("12500", "10000", "13000"):
        assert raw not in main_text


def test_order_detail_page_formats_large_request_and_fill_counts_with_thousands_separators(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    _user, _sess, ws = _login(client, "counts-detail@example.com")
    base = datetime(2026, 12, 6, 12, 0, 0, tzinfo=UTC)

    fake.views.orders = [
        make_order(
            order_id="ord-large-detail",
            owner=ws.id,
            batch_id="batch-large-detail",
            status=OrderStatus.PARTIALLY_FILLED,
            quantity=12_500,
            done_quantity=10_000,
            granted_quantity=1_500,
            open_quantity=1_000,
            created_at=base,
        )
    ]
    fake.views.buyer_fills["ord-large-detail"] = [
        make_buyer_fill(
            grant_id=f"g-cnt-{i:04d}",
            clear_id=3000 + i,
            model="moonshotai/kimi-k3",
            provider=None,
            quantity=2_500 if i == 1_004 else 10,
            delivered_quantity=1_250 if i == 1_004 else 10,
            created_at=base + timedelta(seconds=i),
        )
        for i in range(1_005)
    ]

    resp = client.get("/console/pool/orders/ord-large-detail")
    assert resp.status_code == 200
    soup = _assert_clean_main(resp.text)
    main_text = soup.find("main").get_text(" ", strip=True)  # type: ignore[union-attr]

    assert "12,500 requests: 10,000 finished, 1,500 running, 1,000 waiting" in main_text
    assert "1,005 fills" in main_text
    assert "Showing the newest 200 of 1,005 fills." in main_text
    assert "1,250 of 2,500 requests delivered" in main_text
    for raw in ("12500", "10000", "1005", "2500", "1250"):
        assert raw not in main_text


def test_buyer_pages_format_twenty_cents_held_with_two_decimals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    _user, _sess, ws = _login(client, "cents-buyer@example.com")

    fake.views.orders = [
        make_order(
            order_id="ord-20c",
            owner=ws.id,
            batch_id="batch-20c",
            status=OrderStatus.FILLED,
            quantity=2,
            open_quantity=0,
            granted_quantity=0,
            done_quantity=2,
            hold_microdollars=200_000,
            charged_microdollars=100_000,
        )
    ]
    fake.views.buyer_fills["ord-20c"] = [
        make_buyer_fill(
            grant_id="g-20c",
            model="moonshotai/kimi-k3",
            provider="chutes",
            quantity=2,
            delivered_quantity=2,
            price=18_000_000,
            charged_microdollars=100_000,
        )
    ]

    r_list = client.get("/console/pool")
    assert r_list.status_code == 200
    soup_list = _assert_clean_main(r_list.text)
    list_money = [el.get_text(" ", strip=True) for el in soup_list.select("main .earnings-money")]
    assert "Held: $0.20" in list_money
    assert "Charged: $0.10" in list_money
    assert "Released: $0.10" in list_money

    r_detail = client.get("/console/pool/orders/ord-20c")
    assert r_detail.status_code == 200
    soup_detail = _assert_clean_main(r_detail.text)
    detail_money = [el.get_text(" ", strip=True) for el in soup_detail.select("main .earnings-money")]
    assert "Held: $0.20" in detail_money
    assert "Charged: $0.10" in detail_money
    assert "Released: $0.10" in detail_money
    fill_cells = [td.get_text(" ", strip=True) for td in soup_detail.select("main table tbody tr")[0].select("td")]
    assert fill_cells[4] == "$0.18 / 1M in · $0.72 / 1M out"
    assert fill_cells[6] == "$0.10"


def test_path_uncarriable_order_ids_render_in_list_and_newline_link_is_404(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    _user, _sess, ws = _login(client, "uncarriable-ids@example.com")
    base = datetime(2026, 12, 6, 18, 0, 0, tzinfo=UTC)

    fake.views.orders = [
        make_order(
            order_id=".",
            batch_id="batch-dot",
            owner=ws.id,
            created_at=base - timedelta(minutes=1),
        ),
        make_order(
            order_id="..",
            batch_id="batch-dotdot",
            owner=ws.id,
            created_at=base - timedelta(minutes=2),
        ),
        make_order(
            order_id="a\nb",
            batch_id="batch-newline",
            owner=ws.id,
            created_at=base - timedelta(minutes=3),
        ),
        make_order(
            order_id="ord-normal",
            batch_id="batch-normal",
            owner=ws.id,
            created_at=base - timedelta(minutes=4),
        ),
    ]

    r_list = client.get("/console/pool")
    assert r_list.status_code == 200
    soup_list = _assert_clean_main(r_list.text)

    href_by_batch: dict[str, str] = {}
    for article in soup_list.select("main article.panel"):
        code = article.find("code")
        assert code is not None
        link = article.find("a", string="Show fills")
        assert link is not None
        href_by_batch[code.get_text(strip=True)] = str(link["href"])

    assert {"batch-dot", "batch-dotdot", "batch-newline"} <= set(href_by_batch)
    newline_href = href_by_batch["batch-newline"]
    assert newline_href == "/console/pool/orders/a%0Ab"

    r_newline = client.get(newline_href, follow_redirects=False)
    assert r_newline.status_code == 404
    for batch_id in ("batch-dot", "batch-dotdot", "batch-newline", "batch-normal"):
        assert batch_id not in r_newline.text


def test_order_detail_states_pre_provider_refusal_and_omits_when_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    _user, _sess, ws = _login(client, "refused-note-buyer@example.com")

    fake.views.orders = [
        make_order(
            order_id="ord-refusal-note",
            owner=ws.id,
            batch_id="batch-refusal-note",
            status=OrderStatus.FILLED,
            quantity=3,
            open_quantity=0,
            granted_quantity=0,
            done_quantity=3,
        )
    ]

    expected = (
        "A request refused before it reached a provider counts as finished, "
        "keeps that error as its result and is not charged."
    )

    resp = client.get("/console/pool/orders/ord-refusal-note")
    assert resp.status_code == 200
    soup = _assert_clean_main(resp.text)
    fills_head = soup.select_one("main section.panel .panel-head")
    assert fills_head is not None
    assert expected in " ".join(fills_head.get_text(" ").split())

    exc = ViewUnavailable("exchange-unavailable-detail")
    fake.views.errors["get_order_for"] = exc
    r_unavail = client.get("/console/pool/orders/ord-refusal-note")
    _assert_buyer_unavailable_page(
        r_unavail,
        expected_heading="Pool order",
        secret_exc_text=str(exc),
    )
    assert expected not in r_unavail.text


def test_real_pool_exchange_get_auction_service_off_renders_buyer_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    def _raise_off(_settings: Settings) -> object:
        nonlocal calls
        calls += 1
        raise AuctionUnavailable("off")

    monkeypatch.setattr(auction_service, "get_auction_service", _raise_off)
    client = _make_client()
    _login(client, "real-doorway-off-buyer@example.com")

    resp = client.get("/console/pool")
    assert calls == 1
    assert resp.status_code == 503
    assert resp.headers.get("retry-after") == "30"
    assert resp.headers.get("content-type", "").startswith("text/html")
    assert resp.headers.get("cache-control") == "private, no-store"

    soup = BeautifulSoup(resp.text, "html.parser")
    main = soup.find("main")
    assert main is not None
    h1 = main.find("h1")
    assert h1 is not None
    assert h1.get_text(" ", strip=True) == "Pool orders"
    notices = main.select(".notice")
    assert len(notices) == 1
    assert notices[0].get_text(" ", strip=True) == "Pool is not available right now. Try again in a minute."
    assert main.find("table") is None
    assert main.find("form") is None


def test_open_grade_buyer_order_shows_open_title_and_plain_index_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    _user, _sess, ws = _login(client, "open-buyer@example.com")

    fake.views.orders = [
        make_order(
            order_id="ord-open-pro",
            owner=ws.id,
            batch_id="batch-open-pro",
            grade="professional-open",
            limit_bps=8_500,
        )
    ]

    for path in ("/console/pool", "/console/pool/orders/ord-open-pro"):
        resp = client.get(path)
        assert resp.status_code == 200
        soup = _assert_clean_main(resp.text)
        main_text = soup.find("main").get_text(" ", strip=True)  # type: ignore[union-attr]
        assert "Professional (open)" in main_text
        assert "85% of the Professional index" in main_text
        assert "Professional (open) index" not in main_text


def _filter_links(soup: BeautifulSoup) -> tuple[object, object]:
    nav = soup.select_one('main nav[aria-label="Filter orders"]')
    assert nav is not None
    all_link = nav.find("a", string="All")
    open_link = nav.find("a", string="Open")
    assert all_link is not None
    assert open_link is not None
    return all_link, open_link


def test_console_pool_show_filter_open_all_and_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    _user, _sess, ws = _login(client, "filter-buyer@example.com")
    base = datetime(2026, 12, 6, 20, 0, 0, tzinfo=UTC)

    fake.views.orders = [
        make_order(
            order_id="ord-pending",
            owner=ws.id,
            batch_id="batch-pending",
            status=OrderStatus.PENDING_NEW,
            quantity=3,
            open_quantity=3,
            created_at=base - timedelta(seconds=1),
        ),
        make_order(
            order_id="ord-new",
            owner=ws.id,
            batch_id="batch-new",
            status=OrderStatus.NEW,
            quantity=3,
            open_quantity=3,
            created_at=base - timedelta(seconds=2),
        ),
        make_order(
            order_id="ord-partial",
            owner=ws.id,
            batch_id="batch-partial",
            status=OrderStatus.PARTIALLY_FILLED,
            quantity=3,
            open_quantity=1,
            granted_quantity=1,
            done_quantity=1,
            created_at=base - timedelta(seconds=3),
        ),
        make_order(
            order_id="ord-filled",
            owner=ws.id,
            batch_id="batch-filled",
            status=OrderStatus.FILLED,
            quantity=3,
            open_quantity=0,
            done_quantity=3,
            created_at=base - timedelta(seconds=4),
        ),
        make_order(
            order_id="ord-canceled",
            owner=ws.id,
            batch_id="batch-canceled",
            status=OrderStatus.CANCELED,
            quantity=3,
            open_quantity=0,
            created_at=base - timedelta(seconds=5),
        ),
        make_order(
            order_id="ord-expired",
            owner=ws.id,
            batch_id="batch-expired",
            status=OrderStatus.EXPIRED,
            quantity=3,
            open_quantity=0,
            created_at=base - timedelta(seconds=6),
        ),
        make_order(
            order_id="ord-rejected",
            owner=ws.id,
            batch_id="batch-rejected",
            status=OrderStatus.REJECTED,
            quantity=3,
            open_quantity=0,
            hold_microdollars=0,
            created_at=base - timedelta(seconds=7),
        ),
        make_order(
            order_id="ord-other-open",
            owner="other-ws-id",
            batch_id="batch-other-open",
            status=OrderStatus.NEW,
            created_at=base,
        ),
    ]

    # "All" (default) shows every status for this workspace and marks All.
    r_all = client.get("/console/pool")
    assert r_all.status_code == 200
    assert fake.views.list_orders_calls[-1] == (ws.id, 20, None, None)
    soup_all = _assert_clean_main(r_all.text)
    assert len(soup_all.select("main article.panel")) == 7
    for bid in (
        "batch-pending",
        "batch-new",
        "batch-partial",
        "batch-filled",
        "batch-canceled",
        "batch-expired",
        "batch-rejected",
    ):
        assert bid in r_all.text
    assert "batch-other-open" not in r_all.text
    all_link, open_link = _filter_links(soup_all)
    assert all_link["href"] == "/console/pool"  # type: ignore[index]
    assert open_link["href"] == "/console/pool?show=open"  # type: ignore[index]
    assert "primary" in all_link.get("class", [])  # type: ignore[attr-defined]
    assert all_link.get("aria-current") == "page"  # type: ignore[attr-defined]
    assert "primary" not in open_link.get("class", [])  # type: ignore[attr-defined]
    assert open_link.get("aria-current") is None  # type: ignore[attr-defined]

    # "Open" shows only pending_new, new, partially_filled and marks Open.
    r_open = client.get("/console/pool?show=open")
    assert r_open.status_code == 200
    assert fake.views.list_orders_calls[-1] == (ws.id, 20, None, OPEN_ORDER_STATUSES)
    soup_open = _assert_clean_main(r_open.text)
    assert len(soup_open.select("main article.panel")) == 3
    for bid in ("batch-pending", "batch-new", "batch-partial"):
        assert bid in r_open.text
    for bid in ("batch-filled", "batch-canceled", "batch-expired", "batch-rejected", "batch-other-open"):
        assert bid not in r_open.text
    all_link, open_link = _filter_links(soup_open)
    assert "primary" not in all_link.get("class", [])  # type: ignore[attr-defined]
    assert all_link.get("aria-current") is None  # type: ignore[attr-defined]
    assert "primary" in open_link.get("class", [])  # type: ignore[attr-defined]
    assert open_link.get("aria-current") == "page"  # type: ignore[attr-defined]

    # Unknown show values fall back to "All" and never reflect raw input.
    for unknown in ("all", "closed", "OPEN", "<script>alert(1)</script>"):
        r_unk = client.get("/console/pool", params={"show": unknown})
        assert r_unk.status_code == 200, unknown
        assert fake.views.list_orders_calls[-1] == (ws.id, 20, None, None)
        soup_unk = _assert_clean_main(r_unk.text)
        assert len(soup_unk.select("main article.panel")) == 7
        assert "<script>" not in r_unk.text
        all_link, open_link = _filter_links(soup_unk)
        assert "primary" in all_link.get("class", [])  # type: ignore[attr-defined]
        assert all_link.get("aria-current") == "page"  # type: ignore[attr-defined]
        assert "primary" not in open_link.get("class", [])  # type: ignore[attr-defined]


def test_console_pool_show_open_empty_sentence(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    _user, _sess, ws = _login(client, "empty-open-buyer@example.com")

    fake.views.orders = [
        make_order(
            order_id="ord-filled-only",
            owner=ws.id,
            batch_id="batch-filled-only",
            status=OrderStatus.FILLED,
            quantity=2,
            open_quantity=0,
            done_quantity=2,
        ),
        make_order(
            order_id="ord-expired-only",
            owner=ws.id,
            batch_id="batch-expired-only",
            status=OrderStatus.EXPIRED,
            quantity=2,
            open_quantity=0,
        ),
    ]

    r_open = client.get("/console/pool?show=open")
    assert r_open.status_code == 200
    soup = _assert_clean_main(r_open.text)
    empty = soup.select_one("main p.empty")
    assert empty is not None
    assert empty.get_text(" ", strip=True) == "No open orders."
    assert "batch-filled-only" not in r_open.text
    assert "batch-expired-only" not in r_open.text
    _all_link, open_link = _filter_links(soup)
    assert "primary" in open_link.get("class", [])  # type: ignore[attr-defined]
    assert open_link.get("aria-current") == "page"  # type: ignore[attr-defined]


def test_console_pool_show_open_pagination_preserves_filter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    _user, _sess, ws = _login(client, "open-pager-buyer@example.com")
    base = datetime(2026, 12, 6, 20, 0, 0, tzinfo=UTC)

    open_orders = [
        make_order(
            order_id=f"open-{i:03d}",
            owner=ws.id,
            batch_id=f"batch-open-{i:03d}",
            status=OrderStatus.NEW if i % 2 == 0 else OrderStatus.PENDING_NEW,
            created_at=base - timedelta(seconds=i * 2),
        )
        for i in range(25)
    ]
    closed_orders = [
        make_order(
            order_id=f"closed-{i:03d}",
            owner=ws.id,
            batch_id=f"batch-closed-{i:03d}",
            status=OrderStatus.EXPIRED,
            open_quantity=0,
            created_at=base - timedelta(seconds=i * 2 + 1),
        )
        for i in range(10)
    ]
    fake.views.orders = open_orders + closed_orders

    r1 = client.get("/console/pool?show=open")
    assert r1.status_code == 200
    assert fake.views.list_orders_calls[-1] == (ws.id, 20, None, OPEN_ORDER_STATUSES)
    soup1 = _assert_clean_main(r1.text)
    assert len(soup1.select("main article.panel")) == 20
    assert "batch-closed-000" not in r1.text

    older_link = soup1.find("a", string="Older orders")
    assert older_link is not None
    older_href = str(older_link["href"])
    qs = parse_qs(urlsplit(older_href).query)
    expected_ts = base - timedelta(seconds=19 * 2)
    assert qs["show"] == ["open"]
    assert qs["before_id"] == ["open-019"]
    assert qs["before_at"] == [pool_portal.format_iso_utc(expected_ts)]

    r2 = client.get(older_href)
    assert r2.status_code == 200
    assert fake.views.list_orders_calls[-1] == (
        ws.id,
        20,
        (expected_ts, "open-019"),
        OPEN_ORDER_STATUSES,
    )
    soup2 = _assert_clean_main(r2.text)
    assert len(soup2.select("main article.panel")) == 5
    assert "batch-open-020" in r2.text
    assert "batch-open-024" in r2.text
    assert "batch-open-019" not in r2.text
    assert "batch-closed-000" not in r2.text
    assert soup2.find("a", string="Older orders") is None
    newest_link = soup2.find("a", string="Newest orders")
    assert newest_link is not None
    assert newest_link["href"] == "/console/pool?show=open"
    _all_link, open_link = _filter_links(soup2)
    assert "primary" in open_link.get("class", [])  # type: ignore[attr-defined]
    assert open_link.get("aria-current") == "page"  # type: ignore[attr-defined]


def test_expired_zero_closed_instant_order_labeled_filled_on_list_and_detail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An expired order with closed == 0 (matched whole Instant order) shows 'Filled' with
    tone 'good' on both the list and detail pages; expired with closed > 0 stays 'Deadline passed'."""
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    _user, _sess, ws = _login(client, "instant-console-label@example.com")
    base = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)

    # 1. Matched whole Instant order while running (expired, granted=4, done=0, closed=0).
    inst_running = make_order(
        order_id="ord-inst-running",
        owner=ws.id,
        batch_id="batch-inst-running",
        status=OrderStatus.EXPIRED,
        quantity=4,
        open_quantity=0,
        granted_quantity=4,
        done_quantity=0,
        hold_microdollars=400_000,
        charged_microdollars=0,
        created_at=base,
    )
    # 2. Matched whole Instant order after full delivery (expired, granted=0, done=4, closed=0).
    inst_done = make_order(
        order_id="ord-inst-done",
        owner=ws.id,
        batch_id="batch-inst-done",
        status=OrderStatus.EXPIRED,
        quantity=4,
        open_quantity=0,
        granted_quantity=0,
        done_quantity=4,
        hold_microdollars=400_000,
        charged_microdollars=150_000,
        created_at=base - timedelta(seconds=1),
    )
    # 3. Expired with closed > 0 (not matched whole): stays 'Deadline passed' with tone 'warn'.
    exp_partial = make_order(
        order_id="ord-exp-closed",
        owner=ws.id,
        batch_id="batch-exp-closed",
        status=OrderStatus.EXPIRED,
        quantity=4,
        open_quantity=0,
        granted_quantity=0,
        done_quantity=2,
        hold_microdollars=400_000,
        charged_microdollars=100_000,
        created_at=base - timedelta(seconds=2),
    )
    fake.views.orders = [inst_running, inst_done, exp_partial]
    fake.views.buyer_fills["ord-inst-running"] = []
    fake.views.buyer_fills["ord-inst-done"] = []
    fake.views.buyer_fills["ord-exp-closed"] = []

    list_resp = client.get("/console/pool")
    assert list_resp.status_code == 200
    soup = _assert_clean_main(list_resp.text)
    cards = {}
    for card in soup.select("main article.panel"):
        code_el = card.find("code")
        assert code_el is not None
        cards[code_el.get_text(strip=True)] = card

    for batch_id in ("batch-inst-running", "batch-inst-done"):
        card = cards[batch_id]
        pill = card.select_one("div.panel-head > span.pill")
        assert pill is not None
        assert pill.get_text(strip=True) == "Filled"
        assert "good" in pill.get("class", [])
        assert "Deadline passed" not in card.get_text()
    assert "Released:" not in cards["batch-inst-running"].get_text()
    assert "Released: $0.25" in cards["batch-inst-done"].get_text()

    closed_pill = cards["batch-exp-closed"].select_one("div.panel-head > span.pill")
    assert closed_pill is not None
    assert closed_pill.get_text(strip=True) == "Deadline passed"
    assert "warn" in closed_pill.get("class", [])

    # Detail page agrees for all three orders.
    for oid, expected_label, expected_tone in (
        ("ord-inst-running", "Filled", "good"),
        ("ord-inst-done", "Filled", "good"),
        ("ord-exp-closed", "Deadline passed", "warn"),
    ):
        detail = client.get(f"/console/pool/orders/{oid}")
        assert detail.status_code == 200
        d_soup = _assert_clean_main(detail.text)
        pill = d_soup.select_one("main article.panel > div.panel-head > span.pill")
        assert pill is not None
        assert pill.get_text(strip=True) == expected_label
        assert expected_tone in pill.get("class", [])
        if expected_label == "Filled":
            assert "Deadline passed" not in detail.text
