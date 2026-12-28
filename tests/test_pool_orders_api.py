"""Tests for GET /v1/pool/orders (and /pool/orders)."""

from __future__ import annotations

import base64
import json
import logging
import os
import subprocess
import sys
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import psycopg_pool
import pytest
from fastapi.testclient import TestClient

from tests.pool_fakes import FakeExchange, make_order
from trusted_router import pool_portal
from trusted_router.config import Settings
from trusted_router.errors import ExpectedHTTPException
from trusted_router.main import create_app
from trusted_router.routes import pool_orders as pool_orders_routes
from trusted_router.scopes import SCOPE_INFERENCE
from trusted_router.sentry_config import before_send as sentry_before_send
from trusted_router.storage import STORE
from trusted_router.storage_models import User, Workspace
from trusted_router.token_auction.access import workspace_allowed
from trusted_router.token_auction.book import BookStopped
from trusted_router.token_auction.lifecycle import OPEN_ORDER_STATUSES, OnDeadline, OrderStatus
from trusted_router.token_auction.service import (
    AuctionUnavailable,
    get_auction_service,
    reset_auction_service_for_tests,
)
from trusted_router.token_auction.views import ViewTimeout, ViewUnavailable

# Pool's money path with made-up sellers: see pool_sells_any_model in tests/conftest.py.
pytestmark = pytest.mark.usefixtures("pool_sells_any_model")

_ROOT = Path(__file__).resolve().parents[1]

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
    base = datetime(2026, 12, 6, 20, 0, 0, tzinfo=UTC)
    fake.views.orders = [
        make_order(order_id="ord-2", owner=ws.id, batch_id="batch-2", created_at=base),
        make_order(
            order_id="ord-1",
            owner=ws.id,
            batch_id="batch-1",
            created_at=base - timedelta(seconds=1),
        ),
    ]

    r_min = client.get("/v1/pool/orders", params={"limit": 1}, headers=_auth(key))
    assert r_min.status_code == 200
    body_min = r_min.json()
    assert [item["order_id"] for item in body_min["data"]] == ["ord-2"]
    assert body_min["next_before"] is not None

    r_max = client.get("/v1/pool/orders", params={"limit": 100}, headers=_auth(key))
    assert r_max.status_code == 200
    body_max = r_max.json()
    assert [item["order_id"] for item in body_max["data"]] == ["ord-2", "ord-1"]
    assert body_max["next_before"] is None

    r_default = client.get("/v1/pool/orders", headers=_auth(key))
    assert r_default.status_code == 200
    assert [item["order_id"] for item in r_default.json()["data"]] == ["ord-2", "ord-1"]

    # The route asks the view for limit + 1 to detect whether another page exists.
    assert fake.views.list_orders_calls == [
        (ws.id, 2, None, OPEN_ORDER_STATUSES),
        (ws.id, 101, None, OPEN_ORDER_STATUSES),
        (ws.id, 51, None, OPEN_ORDER_STATUSES),
    ]


def test_three_page_pagination_exact_and_remainder(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    _user, ws, key = _create_workspace_and_key("pool-api-paging@example.com")
    t1 = datetime(2026, 12, 6, 20, 0, 10, tzinfo=UTC)
    t0 = datetime(2026, 12, 6, 20, 0, 0, tzinfo=UTC)

    def _walk(limit: int) -> tuple[list[int], list[str]]:
        page_sizes: list[int] = []
        seen: list[str] = []
        before: str | None = None
        while True:
            params: dict[str, object] = {"limit": limit}
            if before is not None:
                params["before"] = before
            resp = client.get("/v1/pool/orders", params=params, headers=_auth(key))
            assert resp.status_code == 200
            body = resp.json()
            page_sizes.append(len(body["data"]))
            seen.extend(item["order_id"] for item in body["data"])
            before = body["next_before"]
            if before is None:
                break
            assert len(page_sizes) < 10
        return page_sizes, seen

    # 6 open orders with created_at ties across pages -> exact 3 pages of 2.
    fake.views.orders = [
        make_order(order_id="ord-f", owner=ws.id, batch_id="b-f", created_at=t1),
        make_order(order_id="ord-e", owner=ws.id, batch_id="b-e", created_at=t1),
        make_order(order_id="ord-d", owner=ws.id, batch_id="b-d", created_at=t1),
        make_order(order_id="ord-c", owner=ws.id, batch_id="b-c", created_at=t0),
        make_order(order_id="ord-b", owner=ws.id, batch_id="b-b", created_at=t0),
        make_order(order_id="ord-a", owner=ws.id, batch_id="b-a", created_at=t0),
    ]
    exact_sizes, exact_seen = _walk(limit=2)
    assert exact_sizes == [2, 2, 2]
    assert exact_seen == ["ord-f", "ord-e", "ord-d", "ord-c", "ord-b", "ord-a"]

    # 5 open orders (plus a closed one excluded by status=open) -> 3 pages with remainder [2, 2, 1].
    fake.views.orders = [
        make_order(order_id="ord-e", owner=ws.id, batch_id="b-e", created_at=t1),
        make_order(order_id="ord-d", owner=ws.id, batch_id="b-d", created_at=t1),
        make_order(order_id="ord-c", owner=ws.id, batch_id="b-c", created_at=t1),
        make_order(order_id="ord-b", owner=ws.id, batch_id="b-b", created_at=t0),
        make_order(order_id="ord-a", owner=ws.id, batch_id="b-a", created_at=t0),
        make_order(
            order_id="ord-closed",
            owner=ws.id,
            batch_id="b-closed",
            status=OrderStatus.FILLED,
            created_at=t1,
        ),
    ]
    rem_sizes, rem_seen = _walk(limit=2)
    assert rem_sizes == [2, 2, 1]
    assert rem_seen == ["ord-e", "ord-d", "ord-c", "ord-b", "ord-a"]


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


@pytest.mark.parametrize(
    ("label", "order_id", "expected_utf8_bytes", "expected_cursor_len"),
    [
        ("ascii-255", "a" * 255, 255, 386),
        ("two-byte-60", "é" * 60, 120, 206),
        ("two-byte-255", "é" * 127 + "a", 255, 386),
        ("three-byte-255", "あ" * 85, 255, 386),
        ("four-byte-255", "😀" * 63 + "abc", 255, 386),
    ],
)
def test_cursor_round_trip_longest_legal_ascii_and_non_ascii_ids(
    monkeypatch: pytest.MonkeyPatch,
    label: str,
    order_id: str,
    expected_utf8_bytes: int,
    expected_cursor_len: int,
) -> None:
    assert len(order_id.encode("utf-8")) == expected_utf8_bytes
    ts = datetime(2026, 12, 6, 19, 30, 15, 123456, tzinfo=UTC)

    cursor = pool_orders_routes._encode_cursor(ts, order_id)
    assert cursor.isascii()
    assert len(cursor) == expected_cursor_len
    assert len(cursor) <= pool_orders_routes._MAX_CURSOR_CHARS
    assert pool_orders_routes._decode_cursor(cursor) == (ts, order_id)

    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    _user, ws, key = _create_workspace_and_key(f"pool-api-cursor-{label}@example.com")
    fake.views.orders = [
        make_order(order_id=order_id, owner=ws.id, batch_id="b-newest", created_at=ts),
        make_order(
            order_id="ord-older",
            owner=ws.id,
            batch_id="b-older",
            created_at=ts - timedelta(seconds=1),
        ),
    ]

    page1 = client.get("/v1/pool/orders", params={"limit": 1}, headers=_auth(key))
    assert page1.status_code == 200
    body1 = page1.json()
    assert [item["order_id"] for item in body1["data"]] == [order_id]
    next_before = body1["next_before"]
    assert isinstance(next_before, str)
    assert next_before == cursor

    page2 = client.get(
        "/v1/pool/orders",
        params={"limit": 1, "before": next_before},
        headers=_auth(key),
    )
    assert page2.status_code == 200
    body2 = page2.json()
    assert [item["order_id"] for item in body2["data"]] == ["ord-older"]
    assert body2["next_before"] is None
    assert fake.views.list_orders_calls[-1][2] == (ts, order_id)


def test_cursor_cap_and_whitespace_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()
    _user, ws, key = _create_workspace_and_key("pool-api-cursor-guards@example.com")
    ts = datetime(2026, 12, 6, 19, 30, 15, 123456, tzinfo=UTC)
    fake.views.orders = [
        make_order(
            order_id="ord-older",
            owner=ws.id,
            batch_id="b-older",
            created_at=ts - timedelta(seconds=1),
        ),
    ]

    # Well-formed JSON cursor padded with JSON whitespace inside the array:
    # 384 bytes encodes to 512 base64 chars (exact cap -> accepted), while
    # 385 bytes encodes to 514 base64 chars (just above cap -> rejected solely
    # because of _MAX_CURSOR_CHARS).
    tail = '"2026-12-06T19:30:15.123456Z","ord-1"]'
    at_cap_json = "[" + " " * (384 - 1 - len(tail)) + tail
    over_cap_json = "[" + " " * (385 - 1 - len(tail)) + tail
    assert len(at_cap_json.encode("utf-8")) == 384
    assert len(over_cap_json.encode("utf-8")) == 385
    at_cap_cursor = _b64(at_cap_json)
    over_cap_cursor = _b64(over_cap_json)
    assert len(at_cap_cursor) == pool_orders_routes._MAX_CURSOR_CHARS == 512
    assert len(over_cap_cursor) == 514

    # Without the cap, over_cap_cursor decodes to the exact (ts, "ord-1") pair.
    with monkeypatch.context() as raised_cap:
        raised_cap.setattr(pool_orders_routes, "_MAX_CURSOR_CHARS", 1024)
        assert pool_orders_routes._decode_cursor(over_cap_cursor) == (ts, "ord-1")

    r_at_cap = client.get(
        "/v1/pool/orders",
        params={"before": at_cap_cursor},
        headers=_auth(key),
    )
    assert r_at_cap.status_code == 200
    assert [item["order_id"] for item in r_at_cap.json()["data"]] == ["ord-older"]
    assert fake.views.list_orders_calls[-1][2] == (ts, "ord-1")

    fake.views.list_orders_calls.clear()
    r_over_cap = client.get(
        "/v1/pool/orders",
        params={"before": over_cap_cursor},
        headers=_auth(key),
    )
    assert r_over_cap.status_code == 400
    assert r_over_cap.headers.get("cache-control") == "private, no-store"
    assert r_over_cap.json()["error"]["type"] == "bad_request"
    assert fake.views.list_orders_calls == []

    # A valid cursor with any whitespace character answers 400.
    valid_cursor = pool_orders_routes._encode_cursor(ts, "ord-1")
    for ws_cursor in (
        f" {valid_cursor}",
        f"{valid_cursor} ",
        f"{valid_cursor}\n",
        f"{valid_cursor[:8]} {valid_cursor[8:]}",
        f"{valid_cursor[:8]}\t{valid_cursor[8:]}",
    ):
        resp = client.get(
            "/v1/pool/orders",
            params={"before": ws_cursor},
            headers=_auth(key),
        )
        assert resp.status_code == 400, repr(ws_cursor)
        assert resp.headers.get("cache-control") == "private, no-store"
        assert resp.json()["error"]["type"] == "bad_request"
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


def test_auth_refuses_scoped_expired_and_disabled_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client()

    user, ws, _valid_key = _create_workspace_and_key("pool-api-auth-refusals@example.com")
    fake.views.orders = [make_order(order_id="ord-secret", owner=ws.id, batch_id="batch-secret")]

    # Key with scopes and management=True -> 403 insufficient_scope (require_management guard).
    raw_scoped_mgmt, scoped_mgmt = STORE.create_api_key(
        workspace_id=ws.id,
        name="scoped-mgmt",
        creator_user_id=user.id,
        management=True,
    )
    STORE.api_keys.keys[scoped_mgmt.hash].scopes = [SCOPE_INFERENCE]
    r_scoped_mgmt = client.get("/v1/pool/orders", headers=_auth(raw_scoped_mgmt))
    assert r_scoped_mgmt.status_code == 403
    assert r_scoped_mgmt.json()["error"]["type"] == "insufficient_scope"

    # Key with scopes and management=False -> 403 forbidden.
    raw_scoped_inf, _ = STORE.create_api_key(
        workspace_id=ws.id,
        name="scoped-inf",
        creator_user_id=user.id,
        management=False,
        scopes=[SCOPE_INFERENCE],
    )
    r_scoped_inf = client.get("/v1/pool/orders", headers=_auth(raw_scoped_inf))
    assert r_scoped_inf.status_code == 403
    assert r_scoped_inf.json()["error"]["type"] == "forbidden"

    # Expired management key -> 401 unauthorized.
    raw_expired, _ = STORE.create_api_key(
        workspace_id=ws.id,
        name="expired-mgmt",
        creator_user_id=user.id,
        management=True,
        expires_at="2020-01-01T00:00:00Z",
    )
    r_expired = client.get("/v1/pool/orders", headers=_auth(raw_expired))
    assert r_expired.status_code == 401
    assert r_expired.json()["error"]["type"] == "unauthorized"
    assert r_expired.json()["error"]["message"] == "API key expired"

    # Disabled management key -> 401 unauthorized.
    raw_disabled, disabled_key = STORE.create_api_key(
        workspace_id=ws.id,
        name="disabled-mgmt",
        creator_user_id=user.id,
        management=True,
    )
    STORE.update_key(disabled_key.hash, {"disabled": True})
    r_disabled = client.get("/v1/pool/orders", headers=_auth(raw_disabled))
    assert r_disabled.status_code == 401
    assert r_disabled.json()["error"]["type"] == "unauthorized"
    assert r_disabled.json()["error"]["message"] == "Invalid API key"

    assert fake.views.list_orders_calls == []


def test_workspace_not_in_allowlist_still_lists_its_orders(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExchange()
    _install_fake_exchange(monkeypatch, fake)
    client = _make_client(auction_allowed_workspaces="some-other-allowed-workspace")
    _user, ws, key = _create_workspace_and_key("pool-api-unlisted@example.com")
    assert not workspace_allowed(client.app.state.settings, ws.id)  # type: ignore[attr-defined]

    base = datetime(2026, 12, 6, 20, 0, 0, tzinfo=UTC)
    fake.views.orders = [
        make_order(
            order_id="ord-unlisted-open",
            owner=ws.id,
            batch_id="batch-unlisted-open",
            status=OrderStatus.NEW,
            created_at=base,
        ),
        make_order(
            order_id="ord-unlisted-filled",
            owner=ws.id,
            batch_id="batch-unlisted-filled",
            status=OrderStatus.FILLED,
            created_at=base - timedelta(seconds=1),
        ),
        make_order(
            order_id="ord-other-ws",
            owner="some-other-allowed-workspace",
            batch_id="batch-other-ws",
            status=OrderStatus.NEW,
            created_at=base,
        ),
    ]

    r_open = client.get("/v1/pool/orders", headers=_auth(key))
    assert r_open.status_code == 200
    assert [item["order_id"] for item in r_open.json()["data"]] == ["ord-unlisted-open"]
    assert r_open.json()["next_before"] is None

    r_all = client.get("/v1/pool/orders?status=all", headers=_auth(key))
    assert r_all.status_code == 200
    assert [item["order_id"] for item in r_all.json()["data"]] == [
        "ord-unlisted-open",
        "ord-unlisted-filled",
    ]
    assert "ord-other-ws" not in r_all.text


def test_pool_disabled_returns_503_with_retry_after(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def _must_not_touch_exchange(*_args: object, **_kwargs: object) -> Any:
        raise AssertionError("Pool switched off must not touch the exchange")

    monkeypatch.setattr(pool_portal, "pool_exchange", _must_not_touch_exchange)
    monkeypatch.setattr(pool_portal, "call_exchange", _must_not_touch_exchange)

    raised: list[ExpectedHTTPException] = []
    real_expected = pool_orders_routes.expected_api_error

    def _recording_expected(*args: Any, **kwargs: Any) -> ExpectedHTTPException:
        exc = real_expected(*args, **kwargs)
        raised.append(exc)
        return exc

    monkeypatch.setattr(pool_orders_routes, "expected_api_error", _recording_expected)

    client = _make_client(auction_enabled=False)
    _user, _ws, key = _create_workspace_and_key("pool-api-disabled@example.com")

    # Authentication still runs before the Pool off-switch check.
    assert client.get("/v1/pool/orders").status_code == 401
    assert raised == []
    # The switch is checked before the cursor: with Pool off even a malformed
    # cursor answers 503, and nothing of the exchange is loaded to parse it.
    bad_cursor = client.get("/v1/pool/orders", params={"before": "not!base64"}, headers=_auth(key))
    assert bad_cursor.status_code == 503
    assert bad_cursor.headers["retry-after"] == "30"
    assert len(raised) == 1
    raised.clear()

    valid_cursor = pool_orders_routes._encode_cursor(
        datetime(2026, 12, 6, 19, 30, 15, 123456, tzinfo=UTC),
        "ord-1",
    )
    with caplog.at_level(logging.WARNING):
        resp = client.get("/v1/pool/orders", headers=_auth(key))
        resp_with_cursor = client.get(
            "/v1/pool/orders",
            params={"before": valid_cursor},
            headers=_auth(key),
        )

    for r in (resp, resp_with_cursor):
        assert r.status_code == 503
        assert r.headers.get("retry-after") == "30"
        assert r.headers.get("cache-control") == "private, no-store"
        body = r.json()
        assert body["error"] == {
            "code": 503,
            "message": "Pool is temporarily unavailable",
            "type": "service_unavailable",
            "source": "router",
        }

    assert [rec for rec in caplog.records if rec.levelno >= logging.ERROR] == []
    assert caplog.records == []
    assert len(raised) == 2
    for exc in raised:
        assert isinstance(exc, ExpectedHTTPException)
        event: dict[str, Any] = {
            "exception": {"values": [{"type": type(exc).__name__, "value": str(exc.detail)}]},
        }
        assert sentry_before_send(event, {"exc_info": (type(exc), exc, None)}) is None


def test_pool_orders_route_module_imports_nothing_heavy() -> None:
    script = (
        "import sys, trusted_router.routes.pool_orders; "
        "forbidden = ("
        "'psycopg', "
        "'psycopg_pool', "
        "'trusted_router.pool_portal', "
        "'trusted_router.token_auction.book', "
        "'trusted_router.token_auction.service', "
        "'trusted_router.token_auction.views', "
        "'trusted_router.token_auction.portal_views', "
        "'trusted_router.storage_postgres'"
        "); "
        "loaded = [m for m in forbidden if m in sys.modules]; "
        "assert not loaded, f'unexpectedly imported: {loaded}'"
    )
    env = {
        **os.environ,
        "TR_ENVIRONMENT": "test",
        "TR_STORAGE_BACKEND": "memory",
        "PYTHONPATH": str(_ROOT / "src"),
    }
    env.setdefault("PYTEST_CURRENT_TEST", "1")
    proc = subprocess.run(  # noqa: S603 - fixed Python script, no shell or caller input
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        cwd=_ROOT,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_app_with_pool_off_loads_no_exchange_modules_on_any_surface() -> None:
    # Plain `psycopg` is already imported by `trusted_router.main` on every
    # surface because `services/settle_outbox_apply.py` (at import time) and
    # `main.create_app` call `storage_errors.transient_store_error_types()` /
    # `conflict_store_error_types()`, which probe `import psycopg` when the
    # wheel is installed. `routes/pool_orders.py` itself does not even import
    # `psycopg` (pinned above), and with Pool off the whole app across all
    # service surfaces must never load `psycopg_pool`, `pool_portal`,
    # `storage_postgres`, or the heavy `token_auction` modules.
    script = "\n".join(
        [
            "import sys",
            "from fastapi.testclient import TestClient",
            "import trusted_router.main as main_mod",
            "from trusted_router.config import Settings",
            "from trusted_router.storage import STORE",
            "surfaces = ('combined', 'control', 'public', 'actions', 'internal', 'observer', 'settle-drain')",
            "control_app = None",
            "for surface in surfaces:",
            "    cfg = Settings(",
            "        _env_file=None,",
            "        environment='test',",
            "        service_surface=surface,",
            "        auction_enabled=False,",
            "        auction_docs_enabled=False,",
            "    )",
            "    app = main_mod.create_app(cfg, configure_store_arg=False, init_observability=False)",
            "    if surface == 'control':",
            "        control_app = app",
            "assert control_app is not None",
            "user = STORE.ensure_user('pool-off-import@example.com', email='pool-off-import@example.com', trial_credit_microdollars=0)",
            "ws = STORE.list_workspaces_for_user(user.id)[0]",
            "raw_key, _ = STORE.create_api_key(workspace_id=ws.id, name='mgmt', creator_user_id=user.id, management=True)",
            "client = TestClient(control_app, raise_server_exceptions=False)",
            "r1 = client.get('/v1/pool/orders', headers={'Authorization': f'Bearer {raw_key}'})",
            "assert r1.status_code == 503, r1.status_code",
            "r2 = client.get('/v1/pool/orders', params={'before': 'not!base64'}, headers={'Authorization': f'Bearer {raw_key}'})",
            "assert r2.status_code == 503, r2.status_code",
            "forbidden = (",
            "    'psycopg_pool',",
            "    'trusted_router.pool_portal',",
            "    'trusted_router.token_auction.book',",
            "    'trusted_router.token_auction.service',",
            "    'trusted_router.token_auction.views',",
            "    'trusted_router.token_auction.portal_views',",
            "    'trusted_router.token_auction.gateway_desk',",
            "    'trusted_router.token_auction.ledger',",
            "    'trusted_router.token_auction.overload',",
            "    'trusted_router.storage_postgres',",
            "    'trusted_router.routes.console.pool',",
            "    'trusted_router.routes.provider_pool',",
            ")",
            "loaded = [m for m in forbidden if m in sys.modules]",
            "assert not loaded, f'unexpectedly imported with Pool off: {loaded}'",
        ]
    )
    env = {
        **os.environ,
        "TR_ENVIRONMENT": "test",
        "TR_STORAGE_BACKEND": "memory",
        "TR_AUCTION_ENABLED": "false",
        "TR_AUCTION_DOCS_ENABLED": "false",
        "PYTHONPATH": str(_ROOT / "src"),
    }
    env.setdefault("PYTEST_CURRENT_TEST", "1")
    proc = subprocess.run(  # noqa: S603 - fixed Python script, no shell or caller input
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
        cwd=_ROOT,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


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

    raised: list[ExpectedHTTPException] = []
    real_expected = pool_orders_routes.expected_api_error

    def _recording_expected(*args: Any, **kwargs: Any) -> ExpectedHTTPException:
        err = real_expected(*args, **kwargs)
        raised.append(err)
        return err

    monkeypatch.setattr(pool_orders_routes, "expected_api_error", _recording_expected)

    client = _make_client()
    _user, ws, key = _create_workspace_and_key("pool-api-unavail@example.com")

    with caplog.at_level(logging.WARNING):
        resp = client.get("/v1/pool/orders", headers=_auth(key))

    assert resp.status_code == 503
    assert resp.headers.get("retry-after") == "30"
    assert resp.headers.get("cache-control") == "private, no-store"
    assert str(exc) not in resp.text
    body = resp.json()
    assert body["error"] == {
        "code": 503,
        "message": "Pool is temporarily unavailable",
        "type": "service_unavailable",
        "source": "router",
    }
    assert len(raised) == 1
    assert isinstance(raised[0], ExpectedHTTPException)
    assert len(caplog.records) == 1
    rec = caplog.records[0]
    assert rec.name == "trusted_router.pool_portal"
    assert rec.levelno == logging.ERROR
    assert rec.getMessage() == "pool_portal.exchange_unavailable"
    assert rec.exc_info is not None and rec.exc_info[1] is exc
    assert ws.id not in rec.getMessage()


def test_unexpected_exchange_error_is_not_swallowed_into_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exc = RuntimeError("unexpected-internal-bug-secret")
    assert type(exc) not in pool_portal.UNAVAILABLE_ERRORS
    fake = FakeExchange()
    fake.views.errors["list_orders"] = exc
    _install_fake_exchange(monkeypatch, fake)

    settings = Settings(
        _env_file=None,
        environment="test",
        service_surface="combined",
        auction_enabled=True,
        auction_database_url="postgresql://unused@127.0.0.1:9/unused",
        rate_limit_enabled=False,
    )
    app = create_app(settings, configure_store_arg=False, init_observability=False)
    _user, _ws, key = _create_workspace_and_key("pool-api-unexpected-err@example.com")

    # With server-error middleware (as in production), the caller gets 500, not 503.
    resp = TestClient(app, raise_server_exceptions=False).get("/v1/pool/orders", headers=_auth(key))
    assert resp.status_code == 500
    assert "retry-after" not in resp.headers
    assert "unexpected-internal-bug-secret" not in resp.text

    # Without ServerErrorMiddleware catching it, the RuntimeError propagates unhandled.
    with pytest.raises(RuntimeError, match="unexpected-internal-bug-secret"):
        TestClient(app, raise_server_exceptions=True).get("/v1/pool/orders", headers=_auth(key))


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
