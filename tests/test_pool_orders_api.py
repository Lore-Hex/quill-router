"""Tests for GET /v1/pool/orders (and /pool/orders)."""

from __future__ import annotations

import base64
import json
import logging
import os
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import psycopg
import psycopg_pool
import pytest
from fastapi.testclient import TestClient

from tests.pool_fakes import FakeExchange, make_order
from trusted_router import pool_portal
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.storage import STORE
from trusted_router.storage_models import User, Workspace
from trusted_router.token_auction.book import BookStopped
from trusted_router.token_auction.lifecycle import OnDeadline, OrderStatus
from trusted_router.token_auction.service import (
    AuctionUnavailable,
    get_auction_service,
    reset_auction_service_for_tests,
)
from trusted_router.token_auction.views import ViewTimeout, ViewUnavailable

EXPECTED_ORDER_FIELDS = frozenset(
    {
        "order_id",
        "batch_id",
        "grade",
        "min_privacy",
        "status",
        "max_price_bps",
        "ceiling_price",
        "on_deadline",
        "deadline",
        "requests",
        "requests_done",
        "requests_running",
        "requests_open",
        "held_microdollars",
        "charged_microdollars",
        "created_at",
    }
)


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


def _install_fake_exchange(monkeypatch: pytest.MonkeyPatch, fake: FakeExchange) -> None:
    monkeypatch.setattr(pool_portal, "pool_exchange", lambda _settings: fake.as_exchange())


def _create_workspace_and_key(
    email: str,
    *,
    management: bool = True,
) -> tuple[User, Workspace, str]:
    user = STORE.ensure_user(email, email=email, trial_credit_microdollars=0)
    ws = STORE.list_workspaces_for_user(user.id)[0]
    raw_key, _key = STORE.create_api_key(
        workspace_id=ws.id,
        name=f"{'mgmt' if management else 'inf'}-{email}",
        creator_user_id=user.id,
        management=management,
    )
    return user, ws, raw_key


def _auth(raw_key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {raw_key}"}


def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("utf-8")).rstrip(b"=").decode("ascii")


def test_default_open_and_status_all(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    _user, ws, key = _create_workspace_and_key("pool-api-status@example.com")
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
    ]

    r_default = client.get("/v1/pool/orders", headers=_auth(key))
    assert r_default.status_code == 200
    assert r_default.headers.get("cache-control") == "private, no-store"
    body_default = r_default.json()
    assert set(body_default.keys()) == {"data", "next_before"}
    assert [item["order_id"] for item in body_default["data"]] == [
        "ord-pending",
        "ord-new",
        "ord-partial",
    ]
    assert body_default["next_before"] is None

    r_open = client.get("/v1/pool/orders?status=open", headers=_auth(key))
    assert r_open.status_code == 200
    assert r_open.json() == body_default

    r_all = client.get("/v1/pool/orders?status=all", headers=_auth(key))
    assert r_all.status_code == 200
    body_all = r_all.json()
    assert [item["order_id"] for item in body_all["data"]] == [
        "ord-pending",
        "ord-new",
        "ord-partial",
        "ord-filled",
        "ord-canceled",
        "ord-expired",
        "ord-rejected",
    ]
    assert body_all["next_before"] is None

    # Bare /pool/orders alias answers identically.
    r_bare = client.get("/pool/orders", headers=_auth(key))
    assert r_bare.status_code == 200
    assert r_bare.json() == body_default

    # Unknown status value is rejected with 400.
    for bad_status in ("closed", "expired", ""):
        r_bad = client.get("/v1/pool/orders", params={"status": bad_status}, headers=_auth(key))
        assert r_bad.status_code == 400, bad_status
        err = r_bad.json()["error"]
        assert err["code"] == 400
        assert err["type"] == "bad_request"


def test_order_fields_exact_and_open_vs_confidential_grade(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    _user, ws, key = _create_workspace_and_key("pool-api-fields@example.com")
    created = datetime(2026, 12, 6, 19, 30, 15, 123456, tzinfo=UTC)
    deadline = datetime(2026, 12, 7, 19, 30, 15, 0, tzinfo=UTC)

    fake.views.orders = [
        make_order(
            order_id="ord-open-grade",
            owner=ws.id,
            batch_id="batch-open-grade",
            grade="professional-open",
            status=OrderStatus.NEW,
            limit_price=40_000_000,
            limit_bps=8_500,
            on_deadline=OnDeadline.CANCEL,
            quantity=12,
            open_quantity=12,
            granted_quantity=0,
            done_quantity=0,
            hold_microdollars=500_000,
            charged_microdollars=0,
            deadline=deadline,
            created_at=created + timedelta(seconds=1),
            api_key_hash="secret_hash_open_grade",
        ),
        make_order(
            order_id="ord-conf-grade",
            owner=ws.id,
            batch_id="batch-conf-grade",
            grade="advanced",
            status=OrderStatus.PARTIALLY_FILLED,
            limit_price=60_000_000,
            limit_bps=None,
            on_deadline=OnDeadline.SPOT,
            quantity=10,
            open_quantity=5,
            granted_quantity=2,
            done_quantity=3,
            hold_microdollars=800_000,
            charged_microdollars=123_456,
            deadline=deadline,
            created_at=created,
            api_key_hash="secret_hash_conf_grade",
        ),
    ]

    resp = client.get("/v1/pool/orders", headers=_auth(key))
    assert resp.status_code == 200
    assert "secret_hash_open_grade" not in resp.text
    assert "secret_hash_conf_grade" not in resp.text
    assert ws.id not in resp.text

    items = resp.json()["data"]
    assert len(items) == 2

    open_item, conf_item = items
    assert set(open_item.keys()) == EXPECTED_ORDER_FIELDS
    assert open_item == {
        "order_id": "ord-open-grade",
        "batch_id": "batch-open-grade",
        "grade": "professional",
        "min_privacy": "open",
        "status": "new",
        "max_price_bps": 8_500,
        "ceiling_price": 40_000_000,
        "on_deadline": "cancel",
        "deadline": "2026-12-07T19:30:15Z",
        "requests": 12,
        "requests_done": 0,
        "requests_running": 0,
        "requests_open": 12,
        "held_microdollars": 500_000,
        "charged_microdollars": 0,
        "created_at": "2026-12-06T19:30:16.123456Z",
    }

    assert set(conf_item.keys()) == EXPECTED_ORDER_FIELDS
    assert conf_item == {
        "order_id": "ord-conf-grade",
        "batch_id": "batch-conf-grade",
        "grade": "advanced",
        "min_privacy": "confidential",
        "status": "partially_filled",
        "max_price_bps": None,
        "ceiling_price": 60_000_000,
        "on_deadline": "spot",
        "deadline": "2026-12-07T19:30:15Z",
        "requests": 10,
        "requests_done": 3,
        "requests_running": 2,
        "requests_open": 5,
        "held_microdollars": 800_000,
        "charged_microdollars": 123_456,
        "created_at": "2026-12-06T19:30:15.123456Z",
    }


@pytest.mark.parametrize("bad_limit", ["0", "-1", "101", "ten"])
def test_limit_bounds_rejected(
    monkeypatch: pytest.MonkeyPatch,
    bad_limit: str,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    _user, _ws, key = _create_workspace_and_key("pool-api-limit@example.com")

    resp = client.get("/v1/pool/orders", params={"limit": bad_limit}, headers=_auth(key))
    assert resp.status_code == 400
    err = resp.json()["error"]
    assert err["code"] == 400
    assert err["type"] == "bad_request"
    assert fake.views.list_orders_calls == []


def test_limit_min_and_max_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    _user, ws, key = _create_workspace_and_key("pool-api-limit-ok@example.com")
    fake.views.orders = [make_order(order_id="ord-1", owner=ws.id, batch_id="batch-1")]

    for valid in (1, 100):
        resp = client.get("/v1/pool/orders", params={"limit": valid}, headers=_auth(key))
        assert resp.status_code == 200
        assert len(resp.json()["data"]) == 1


def test_three_page_pagination_exact_and_remainder(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    _user, ws, key = _create_workspace_and_key("pool-api-paging@example.com")
    t1 = datetime(2026, 12, 6, 20, 0, 10, tzinfo=UTC)
    t0 = datetime(2026, 12, 6, 20, 0, 0, tzinfo=UTC)

    # 6 open orders with created_at ties across pages -> exact 3 pages of 2.
    fake.views.orders = [
        make_order(order_id="ord-f", owner=ws.id, batch_id="b-f", created_at=t1),
        make_order(order_id="ord-e", owner=ws.id, batch_id="b-e", created_at=t1),
        make_order(order_id="ord-d", owner=ws.id, batch_id="b-d", created_at=t1),
        make_order(order_id="ord-c", owner=ws.id, batch_id="b-c", created_at=t0),
        make_order(order_id="ord-b", owner=ws.id, batch_id="b-b", created_at=t0),
        make_order(order_id="ord-a", owner=ws.id, batch_id="b-a", created_at=t0),
    ]

    seen: list[str] = []
    pages = 0
    before: str | None = None
    while True:
        params: dict[str, object] = {"limit": 2}
        if before is not None:
            params["before"] = before
        resp = client.get("/v1/pool/orders", params=params, headers=_auth(key))
        assert resp.status_code == 200
        body = resp.json()
        pages += 1
        seen.extend(item["order_id"] for item in body["data"])
        before = body["next_before"]
        if before is None:
            break
        assert pages < 10

    assert pages == 3
    assert seen == ["ord-f", "ord-e", "ord-d", "ord-c", "ord-b", "ord-a"]


@pytest.mark.parametrize(
    "bad_cursor",
    [
        "",
        "not!base64",
        "a",
        "abc=",
        "ab=cd",
        "a" * 513,
        "éééé",
        _b64("not json"),
        _b64("{}"),
        _b64("[]"),
        _b64('["2026-12-06T00:00:00Z"]'),
        _b64('["2026-12-06T00:00:00Z","ord-1","extra"]'),
        _b64('[123,"ord-1"]'),
        _b64('["2026-12-06T00:00:00Z",123]'),
        _b64('["","ord-1"]'),
        _b64('["2026-12-06T00:00:00Z",""]'),
        _b64('["not-a-date","ord-1"]'),
        _b64('["2026-12-06T00:00:00","ord-1"]'),
        _b64(json.dumps(["2026-12-06T00:00:00Z", "bad\x00id"])),
        _b64(json.dumps(["2026-12-06T00:00:00Z", "x" * 256])),
    ],
)
def test_bad_cursor_returns_400_standard_error(
    monkeypatch: pytest.MonkeyPatch,
    bad_cursor: str,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    _user, _ws, key = _create_workspace_and_key("pool-api-cursor@example.com")

    resp = client.get("/v1/pool/orders", params={"before": bad_cursor}, headers=_auth(key))
    assert resp.status_code == 400
    assert resp.headers.get("cache-control") == "private, no-store"
    body = resp.json()
    assert set(body.keys()) == {"error"}
    assert body["error"]["code"] == 400
    assert body["error"]["type"] == "bad_request"
    assert body["error"]["source"] == "router"
    assert fake.views.list_orders_calls == []


def test_auth_and_workspace_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()

    user_a, ws_a, key_a = _create_workspace_and_key("pool-api-ws-a@example.com", management=True)
    _user_b, ws_b, key_b = _create_workspace_and_key("pool-api-ws-b@example.com", management=True)
    inf_key_a, _ = STORE.create_api_key(
        workspace_id=ws_a.id,
        name="inference-only",
        creator_user_id=user_a.id,
        management=False,
    )

    fake.views.orders = [
        make_order(order_id="ord-a-1", owner=ws_a.id, batch_id="batch-a-1"),
        make_order(order_id="ord-b-1", owner=ws_b.id, batch_id="batch-b-1"),
    ]

    # Missing key -> 401.
    r_no_key = client.get("/v1/pool/orders")
    assert r_no_key.status_code == 401
    assert r_no_key.json()["error"]["type"] == "unauthorized"

    # Invalid key -> 401.
    r_bad_key = client.get("/v1/pool/orders", headers=_auth("sk-tr-not-a-real-key"))
    assert r_bad_key.status_code == 401

    # Ordinary inference key -> 403 (ManagementPrincipal required, same as GET /v1/credits).
    r_inf = client.get("/v1/pool/orders", headers=_auth(inf_key_a))
    assert r_inf.status_code == 403
    assert r_inf.json()["error"]["type"] == "forbidden"

    # Workspace A sees only A's order; workspace B sees only B's order.
    r_a = client.get("/v1/pool/orders", headers=_auth(key_a))
    assert r_a.status_code == 200
    assert [item["order_id"] for item in r_a.json()["data"]] == ["ord-a-1"]

    r_b = client.get("/v1/pool/orders", headers=_auth(key_b))
    assert r_b.status_code == 200
    assert [item["order_id"] for item in r_b.json()["data"]] == ["ord-b-1"]

    # Management bearer session works too (same as GET /v1/credits).
    raw_sess, _ = STORE.create_auth_session(
        user_id=user_a.id,
        provider="email",
        label=user_a.email or "session",
        ttl_seconds=3600,
        workspace_id=ws_a.id,
    )
    r_sess = client.get("/v1/pool/orders", headers=_auth(raw_sess))
    assert r_sess.status_code == 200
    assert [item["order_id"] for item in r_sess.json()["data"]] == ["ord-a-1"]


def test_workspace_not_in_allowlist_gets_empty_list_like_console_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client(auction_allowed_workspaces="some-other-allowed-workspace")
    _user, _ws, key = _create_workspace_and_key("pool-api-unlisted@example.com")

    resp = client.get("/v1/pool/orders", headers=_auth(key))
    assert resp.status_code == 200
    assert resp.json() == {"data": [], "next_before": None}


def test_pool_disabled_returns_503_with_retry_after() -> None:
    client = _make_client(auction_enabled=False)
    _user, _ws, key = _create_workspace_and_key("pool-api-disabled@example.com")

    resp = client.get("/v1/pool/orders", headers=_auth(key))
    assert resp.status_code == 503
    assert resp.headers.get("retry-after") == "30"
    assert resp.headers.get("cache-control") == "private, no-store"
    body = resp.json()
    assert body["error"]["code"] == 503
    assert body["error"]["type"] == "service_unavailable"
    assert body["error"]["source"] == "router"


@pytest.mark.parametrize(
    "exc",
    [
        AuctionUnavailable("secret-api-auction-disabled"),
        BookStopped("stopped"),
        ViewTimeout("secret-api-view-timeout"),
        ViewUnavailable("secret-api-view-unavailable"),
        psycopg.OperationalError("secret-api-pg-conn-refused"),
        psycopg.InterfaceError("secret-api-pg-interface-closed"),
        psycopg_pool.PoolTimeout("secret-api-pool-exhausted"),
        psycopg_pool.PoolClosed("secret-api-pool-closed"),
        psycopg.errors.UndefinedTable('secret relation "auction_orders" missing'),
        psycopg.errors.UndefinedColumn('secret column "api_key_hash" missing'),
        psycopg.errors.InsufficientPrivilege("secret permission denied auction_orders"),
    ],
)
def test_exchange_unavailable_errors_return_503_with_retry_after(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    exc: Exception,
) -> None:
    assert type(exc) in pool_portal.UNAVAILABLE_ERRORS
    fake = FakeExchange()
    fake.views.errors["list_orders"] = exc
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    _user, _ws, key = _create_workspace_and_key("pool-api-unavail@example.com")

    with caplog.at_level(logging.ERROR):
        resp = client.get("/v1/pool/orders", headers=_auth(key))

    assert resp.status_code == 503
    assert resp.headers.get("retry-after") == "30"
    assert resp.headers.get("cache-control") == "private, no-store"
    assert str(exc) not in resp.text
    body = resp.json()
    assert body["error"]["code"] == 503
    assert body["error"]["type"] == "service_unavailable"
    assert body["error"]["source"] == "router"


@pytest.fixture()
def pg_pool_orders_env() -> Iterator[tuple[Settings, str]]:
    dsn = os.environ.get("TR_CONFORMANCE_POSTGRES_DSN")
    if not dsn:
        pytest.skip("set TR_CONFORMANCE_POSTGRES_DSN to run PostgreSQL Pool API tests")

    schema = f"pool_orders_api_pg_{uuid.uuid4().hex[:16]}"
    settings = Settings(
        _env_file=None,
        environment="test",
        service_surface="combined",
        auction_enabled=True,
        auction_database_url=dsn,
        auction_database_schema=schema,
        auction_grades="advanced,professional,professional-open",
        auction_index_max_age_days=365,
        rate_limit_enabled=False,
    )
    reset_auction_service_for_tests()
    try:
        service = get_auction_service(settings)
        service.apply_schema()
        yield settings, schema
    finally:
        reset_auction_service_for_tests()
        with psycopg.connect(dsn, autocommit=True) as admin_conn:
            admin_conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


def test_pool_orders_api_end_to_end_against_postgres(
    pg_pool_orders_env: tuple[Settings, str],
) -> None:
    settings, _schema = pg_pool_orders_env
    app = create_app(settings, configure_store_arg=False, init_observability=False)
    service = get_auction_service(settings)

    _u1, ws1, key1 = _create_workspace_and_key("pg-api-owner-1@example.com")
    _u2, ws2, key2 = _create_workspace_and_key("pg-api-owner-2@example.com")

    # Offer in advanced so we can partially fill one order and fully fill another.
    service.book.place_offer(
        offer_id="pg-api-offer-adv",
        grade="advanced",
        owner="seller-api-ws",
        provider="secret-provider-name",
        model="moonshotai/kimi-k3",
        limit_price=50_000_000,
        max_concurrency=3,
        reveal_provider=True,
    )
    service.book.resume_offer("pg-api-offer-adv")

    # 1. Filled order (closed -> hidden by default, shown under status=all).
    service.book.place_order(
        order_id="pg-ord-filled",
        grade="advanced",
        owner=ws1.id,
        batch_id="batch-pg-filled",
        limit_price=60_000_000,
        quantity=2,
        hold_microdollars=4_000_000,
        lifetime_seconds=3600,
        api_key_hash="secret_pg_key_hash_filled",
    )
    service.book.record_hold_result("pg-ord-filled")
    rnd1 = service.book.run_round("advanced")
    assert len(rnd1.grants) == 1
    service.book.claim_grants("gw-pg-api", limit=5)
    service.book.settle_grant(
        rnd1.grants[0].grant_id,
        "gw-pg-api",
        delivered_quantity=2,
        input_tokens=1_000,
        output_tokens=200,
        fee_bps=settings.auction_fee_bps,
    )

    # 2. Canceled order (closed).
    service.book.place_order(
        order_id="pg-ord-canceled",
        grade="professional",
        owner=ws1.id,
        batch_id="batch-pg-canceled",
        limit_price=40_000_000,
        quantity=2,
        hold_microdollars=2_000_000,
        lifetime_seconds=3600,
    )
    service.book.record_hold_result("pg-ord-canceled")
    service.book.cancel_order("pg-ord-canceled")

    # 3. Rejected order (closed).
    service.book.place_order(
        order_id="pg-ord-rejected",
        grade="professional",
        owner=ws1.id,
        batch_id="batch-pg-rejected",
        limit_price=40_000_000,
        quantity=2,
        hold_microdollars=2_000_000,
        lifetime_seconds=3600,
    )
    service.book.record_hold_result("pg-ord-rejected", refused=True)

    # 4. Expired order (closed).
    service.book.place_order(
        order_id="pg-ord-expired",
        grade="professional",
        owner=ws1.id,
        batch_id="batch-pg-expired",
        limit_price=40_000_000,
        quantity=2,
        hold_microdollars=2_000_000,
        lifetime_seconds=60,
    )
    service.book.record_hold_result("pg-ord-expired")
    with service.book_pool.connection() as conn, conn.transaction():
        conn.execute(
            """
            UPDATE auction_orders
            SET created_at = now() - interval '10 minutes',
                deadline = now() - interval '5 minutes'
            WHERE order_id = %s
            """,
            ["pg-ord-expired"],
        )
    service.book.run_round("professional")

    # 5. Partially filled order (open: 3 granted running, 2 open).
    service.book.place_order(
        order_id="pg-ord-partial",
        grade="advanced",
        owner=ws1.id,
        batch_id="batch-pg-partial",
        limit_price=60_000_000,
        quantity=5,
        hold_microdollars=10_000_000,
        lifetime_seconds=3600,
    )
    service.book.record_hold_result("pg-ord-partial")
    rnd2 = service.book.run_round("advanced")
    assert len(rnd2.grants) == 1

    # 6-9. Four more open orders (new + pending_new, including professional-open with limit_bps)
    # so ws1 has 5 open orders -> 3 pages at limit=2.
    service.book.place_order(
        order_id="pg-ord-new-1",
        grade="professional-open",
        owner=ws1.id,
        batch_id="batch-pg-new-1",
        limit_price=40_000_000,
        limit_bps=8_500,
        on_deadline=OnDeadline.CANCEL,
        quantity=4,
        hold_microdollars=6_000_000,
        lifetime_seconds=3600,
    )
    service.book.record_hold_result("pg-ord-new-1")

    service.book.place_order(
        order_id="pg-ord-new-2",
        grade="professional",
        owner=ws1.id,
        batch_id="batch-pg-new-2",
        limit_price=40_000_000,
        quantity=3,
        hold_microdollars=5_000_000,
        lifetime_seconds=3600,
    )
    service.book.record_hold_result("pg-ord-new-2")

    service.book.place_order(
        order_id="pg-ord-pending-1",
        grade="professional",
        owner=ws1.id,
        batch_id="batch-pg-pending-1",
        limit_price=40_000_000,
        quantity=1,
        hold_microdollars=1_000_000,
        lifetime_seconds=3600,
    )
    service.book.place_order(
        order_id="pg-ord-pending-2",
        grade="professional",
        owner=ws1.id,
        batch_id="batch-pg-pending-2",
        limit_price=40_000_000,
        quantity=1,
        hold_microdollars=1_000_000,
        lifetime_seconds=3600,
        api_key_hash="secret_pg_key_hash_pending",
    )

    # Another workspace's open order: must never leak to ws1.
    service.book.place_order(
        order_id="pg-ord-ws2-open",
        grade="professional",
        owner=ws2.id,
        batch_id="batch-pg-ws2-open",
        limit_price=40_000_000,
        quantity=2,
        hold_microdollars=2_000_000,
        lifetime_seconds=3600,
    )
    service.book.record_hold_result("pg-ord-ws2-open")

    client = TestClient(app, raise_server_exceptions=False)

    # Walk 3 pages of open orders for ws1 at limit=2.
    open_items: list[dict[str, object]] = []
    before: str | None = None
    pages = 0
    while True:
        params: dict[str, object] = {"limit": 2}
        if before is not None:
            params["before"] = before
        resp = client.get("/v1/pool/orders", params=params, headers=_auth(key1))
        assert resp.status_code == 200
        assert "secret-provider-name" not in resp.text
        assert "pg-api-offer-adv" not in resp.text
        assert "secret_pg_key_hash_pending" not in resp.text
        assert "pg-ord-ws2-open" not in resp.text
        body = resp.json()
        pages += 1
        open_items.extend(body["data"])
        before = body["next_before"]
        if before is None:
            break
        assert pages < 10

    assert pages == 3
    open_ids = [str(item["order_id"]) for item in open_items]
    assert len(open_ids) == len(set(open_ids)) == 5
    assert set(open_ids) == {
        "pg-ord-partial",
        "pg-ord-new-1",
        "pg-ord-new-2",
        "pg-ord-pending-1",
        "pg-ord-pending-2",
    }
    for item in open_items:
        assert set(item.keys()) == EXPECTED_ORDER_FIELDS

    open_grade_item = next(item for item in open_items if item["order_id"] == "pg-ord-new-1")
    assert open_grade_item["grade"] == "professional"
    assert open_grade_item["min_privacy"] == "open"
    assert open_grade_item["max_price_bps"] == 8_500
    assert open_grade_item["on_deadline"] == "cancel"

    partial_item = next(item for item in open_items if item["order_id"] == "pg-ord-partial")
    assert partial_item["status"] == "partially_filled"
    assert partial_item["grade"] == "advanced"
    assert partial_item["min_privacy"] == "confidential"
    assert partial_item["requests"] == 5
    assert partial_item["requests_running"] == 3
    assert partial_item["requests_open"] == 2
    assert partial_item["requests_done"] == 0

    # status=all includes closed orders (9 total for ws1, still excluding ws2).
    r_all = client.get("/v1/pool/orders?status=all", headers=_auth(key1))
    assert r_all.status_code == 200
    assert "secret_pg_key_hash_filled" not in r_all.text
    all_ids = [item["order_id"] for item in r_all.json()["data"]]
    assert set(all_ids) == {
        "pg-ord-filled",
        "pg-ord-canceled",
        "pg-ord-rejected",
        "pg-ord-expired",
        "pg-ord-partial",
        "pg-ord-new-1",
        "pg-ord-new-2",
        "pg-ord-pending-1",
        "pg-ord-pending-2",
    }

    # ws2 only sees its own open order.
    r_ws2 = client.get("/v1/pool/orders", headers=_auth(key2))
    assert r_ws2.status_code == 200
    assert [item["order_id"] for item in r_ws2.json()["data"]] == ["pg-ord-ws2-open"]
