"""Route and rendering tests for the buyer Pool console pages (``routes/console/pool.py``)."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import psycopg
import psycopg_pool
import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from tests.pool_fakes import FakeExchange, make_buyer_fill, make_order
from trusted_router import pool_portal
from trusted_router.catalog_registry import MODELS
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.storage import STORE
from trusted_router.storage_models import AuthSession, User, Workspace
from trusted_router.token_auction.book import NotFoundError, RuleError
from trusted_router.token_auction.lifecycle import GrantStatus, OnDeadline, OrderStatus
from trusted_router.token_auction.service import AuctionUnavailable
from trusted_router.token_auction.views import ViewTimeout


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
    assert client_on.post("/console/pool").status_code == 405
    assert client_on.post("/console/pool/orders/ord-nav-1").status_code == 405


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

    # 9. expired + spot + left=0 -> no leftover sentence, NO Released (granted=2)
    c9 = cards_by_batch["batch-expired-zero-left"]
    assert "Deadline passed" in c9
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
    assert "$0.10 per million input tokens and $0.40 per million output tokens" in row_texts[0]

    assert "vendor/unlisted-model-v1" in row_texts[1]
    assert "Not named" in row_texts[1]
    assert "1 of 3 requests delivered" in row_texts[1]
    assert "Running" in row_texts[1]

    assert "Z.ai: GLM 5.2" in row_texts[2]
    assert "z-ai/glm-5.2" in row_texts[2]
    assert "Not named" in row_texts[2]
    assert "0 of 2 requests delivered" in row_texts[2]
    assert "Handed back, not charged" in row_texts[2]
    assert "$0.50 per million input tokens and $2.00 per million output tokens" in row_texts[2]

    assert "MoonshotAI: Kimi K3" in row_texts[3]
    assert "moonshotai/kimi-k3" in row_texts[3]
    assert "chutes" in row_texts[3]
    assert "4 of 4 requests delivered" in row_texts[3]
    assert "Settled" in row_texts[3]
    assert "$0.000007" in row_texts[3]
    assert "$0.3595 per million input tokens and $1.438 per million output tokens" in row_texts[3]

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


# --- B6: Exchange unavailability -> 503 + Retry-After: 30 --------------------


@pytest.mark.parametrize(
    "exc",
    [
        AuctionUnavailable("disabled"),
        ViewTimeout("timed out"),
        psycopg.OperationalError("connection refused"),
        psycopg_pool.PoolTimeout("pool exhausted"),
        psycopg.errors.UndefinedTable('relation "auction_orders" does not exist'),
        psycopg.errors.UndefinedColumn('column "api_key_hash" does not exist'),
        psycopg.errors.InsufficientPrivilege("permission denied for table auction_orders"),
    ],
)
def test_exchange_unavailability_returns_503_with_retry_after_on_both_pages(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    exc: Exception,
) -> None:
    assert isinstance(pool_portal.UNAVAILABLE_ERRORS, tuple)
    assert type(exc) in pool_portal.UNAVAILABLE_ERRORS

    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    _user, _sess, ws = _login(client, "unavail-buyer@example.com")
    fake.views.orders = [make_order(order_id="ord-503", owner=ws.id)]

    with caplog.at_level(logging.ERROR):
        # 1. list_orders fails.
        fake.views.errors["list_orders"] = exc
        r_list = client.get("/console/pool")
        assert r_list.status_code == 503
        assert r_list.headers.get("retry-after") == "30"
        assert r_list.json()["error"]["message"] == "Pool is temporarily unavailable"

        # 2. get_order_for fails.
        fake.views.errors["get_order_for"] = exc
        r_get = client.get("/console/pool/orders/ord-503")
        assert r_get.status_code == 503
        assert r_get.headers.get("retry-after") == "30"
        assert r_get.json()["error"]["message"] == "Pool is temporarily unavailable"

        # 3. get_order_for succeeds, order_fills fails.
        fake.views.errors.pop("get_order_for")
        fake.views.errors["order_fills"] = exc
        r_fills = client.get("/console/pool/orders/ord-503")
        assert r_fills.status_code == 503
        assert r_fills.headers.get("retry-after") == "30"
        assert r_fills.json()["error"]["message"] == "Pool is temporarily unavailable"

    records = [r for r in caplog.records if r.getMessage() == "pool_portal.exchange_unavailable"]
    assert len(records) == 3
    for rec in records:
        assert ws.id not in rec.getMessage()
        assert "ord-503" not in rec.getMessage()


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
    xss_model_name = '<script>alert("model-name")</script>'
    catalog_key = "xss/catalog-model"
    monkeypatch.setitem(MODELS, catalog_key, SimpleNamespace(name=xss_model_name))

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
