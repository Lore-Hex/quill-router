"""HTTP route tests for /internal/gateway/auction/* through TestClient and the real app."""

from __future__ import annotations

import dataclasses
import gc
import json
import logging
import os
import re
import subprocess
import sys
import uuid
import weakref
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from types import SimpleNamespace
from typing import Any

import psycopg
import psycopg_pool
import pytest
from fastapi import BackgroundTasks
from fastapi.testclient import TestClient
from psycopg import sql

import trusted_router.routes.internal.auction as auction_routes_mod
import trusted_router.token_auction.gateway_desk as desk_mod
import trusted_router.token_auction.overload as overload_mod
import trusted_router.token_auction.service as service_mod
import trusted_router.token_auction.tick_cli as tick_cli_mod
from trusted_router.catalog_data import PROVIDERS, ModelEndpoint
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.prepaid_usage import POOL_PROVIDER
from trusted_router.routes.internal.auction import (
    ERROR_TYPE_ORDER_NOT_FOUND,
    ERROR_TYPE_POOL_INDEX_UNAVAILABLE,
    ERROR_TYPE_POOL_KEY_CAPPED,
    ERROR_TYPE_POOL_RULE_REFUSED,
    ERROR_TYPE_POOL_UNAVAILABLE,
    _announce_unsent_pauses,
    _reset_announce_sweep_for_tests,
    _reset_book_identity_cache_for_tests,
)
from trusted_router.scopes import SCOPE_BALANCE_READ
from trusted_router.storage import STORE, InMemoryStore
from trusted_router.storage_errors import (
    StoreConflict,
    StoreUnavailable,
    conflict_store_error_types,
    transient_store_error_types,
)
from trusted_router.storage_models import Generation
from trusted_router.token_auction.book import (
    MAX_API_KEY_HASH_BYTES,
    MAX_IDENTIFIER_BYTES,
    MAX_ORDER_ID_BYTES,
    AuctionBook,
    ConflictError,
    Grant,
    KeyHoldUnavailable,
    NotFoundError,
    Order,
    OutboxKind,
    ReadyOrder,
    RuleError,
)
from trusted_router.token_auction.gateway_desk import (
    INSTANT_NEEDS_SPOT_MESSAGE,
    ClaimedGrant,
    GatewayDesk,
    IndexUnavailable,
    OrderNotFound,
    OrderOutcomeUnknown,
    RegisteredOrder,
    ceiling_price,
    order_hold,
)
from trusted_router.token_auction.ledger import (
    AuctionLedgerWorker,
    hold_event_id,
    ledger_event_id,
)
from trusted_router.token_auction.lifecycle import (
    OFFER_PAUSED_FOR_ERRORS,
    GrantStatus,
    OfferStatus,
    OnDeadline,
    OrderState,
    OrderStatus,
)
from trusted_router.token_auction.overload import OverloadOutcome
from trusted_router.token_auction.pricing import MAX_WEIGHTED_TOKENS
from trusted_router.token_auction.service import (
    AuctionPoolConnectionError,
    AuctionUnavailable,
    get_auction_service,
    reset_auction_service_for_tests,
)
from trusted_router.token_auction.usage import grant_generation_id
from trusted_router.token_auction.views import ViewUnavailable
from trusted_router.typed_balance import live_credit_summary
from trusted_router.types import ErrorType, UsageType

# Pool's money path with made-up sellers: see pool_sells_any_model in tests/conftest.py.
pytestmark = pytest.mark.usefixtures("pool_sells_any_model", "pool_pause_emails_on")

_INTERNAL_TOKEN = "test-auction-internal-secret"  # noqa: S105

_ALL_ROUTES: tuple[tuple[str, dict[str, Any]], ...] = (
    (
        "/internal/gateway/auction/orders/register",
        {
            "order_id": "ord-1",
            "batch_id": "batch-1",
            "api_key_lookup_hash": "lookup-1",
            "grade": "advanced",
            "limit_bps": 10_000,
            "lifetime_seconds": 3600,
            "on_deadline": "spot",
            "requests": [[1000, 200]],
        },
    ),
    (
        "/internal/gateway/auction/orders/cancel",
        {"order_id": "ord-1", "api_key_lookup_hash": "lookup-1"},
    ),
    (
        "/internal/gateway/auction/orders/status",
        {"order_id": "ord-1", "api_key_lookup_hash": "lookup-1"},
    ),
    (
        "/internal/gateway/auction/orders/ready",
        {"limit": 10},
    ),
    (
        "/internal/gateway/auction/grants/claim",
        {"order_id": "ord-1", "gateway_id": "pool:batch-1", "limit": 5, "lease_seconds": 300},
    ),
    (
        "/internal/gateway/auction/grants/renew",
        {"grant_id": "grant-1", "gateway_id": "pool:batch-1", "lease_seconds": 300},
    ),
    (
        "/internal/gateway/auction/grants/settle",
        {
            "grant_id": "grant-1",
            "gateway_id": "pool:batch-1",
            "delivered_quantity": 1,
            "input_tokens": 100,
            "output_tokens": 50,
            "cached_tokens": 0,
        },
    ),
    (
        "/internal/gateway/auction/grants/overload",
        {
            "grant_id": "grant-1",
            "gateway_id": "pool:batch-1",
            "status_code": 503,
            "detail": "overloaded",
        },
    ),
)


@pytest.fixture(autouse=True)
def _reset_auction_singleton() -> Iterator[None]:
    reset_auction_service_for_tests()
    _reset_announce_sweep_for_tests()
    _reset_book_identity_cache_for_tests()
    try:
        yield
    finally:
        reset_auction_service_for_tests()
        _reset_announce_sweep_for_tests()
        _reset_book_identity_cache_for_tests()


@pytest.fixture(scope="module")
def pg_dsn() -> str:
    dsn = os.environ.get("TR_CONFORMANCE_POSTGRES_DSN")
    if not dsn:
        pytest.skip("set TR_CONFORMANCE_POSTGRES_DSN to test auction routes against PostgreSQL")
    return dsn


@pytest.fixture(scope="module")
def admin_conn(pg_dsn: str) -> Iterator[psycopg.Connection[Any]]:
    with psycopg.connect(pg_dsn, autocommit=True) as conn:
        yield conn


@pytest.fixture()
def scratch_schema(admin_conn: psycopg.Connection[Any]) -> Iterator[str]:
    schema = f"auction_routes_test_{uuid.uuid4().hex}"
    try:
        yield schema
    finally:
        admin_conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))


def _headers() -> dict[str, str]:
    return {"x-trustedrouter-internal-token": _INTERNAL_TOKEN}


def _make_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "_env_file": None,
        "environment": "test",
        "sentry_dsn": None,
        "internal_gateway_token": _INTERNAL_TOKEN,
        "stripe_secret_key": None,
        "stripe_webhook_secret": None,
        "google_client_id": None,
        "google_client_secret": None,
        "google_oauth_redirect_url": None,
        "github_client_id": None,
        "github_client_secret": None,
        "github_oauth_redirect_url": None,
    }
    values.update(overrides)
    return Settings(**values)


def _assert_typed_error(
    resp: Any,
    status_code: int,
    expected_type: str | None = None,
) -> dict[str, Any]:
    assert resp.status_code == status_code, resp.text
    payload = resp.json()
    assert "error" in payload, payload
    err = payload["error"]
    assert isinstance(err.get("type"), str) and err["type"], payload
    assert isinstance(err.get("message"), str) and err["message"], payload
    if expected_type is not None:
        assert err["type"] == expected_type, payload
    return err


def _assert_not_final_refusal(resp: Any) -> None:
    assert resp.status_code not in {400, 403, 404, 409, 422, 429}, (
        resp.status_code,
        resp.text,
    )
    if resp.status_code == 503:
        payload = resp.json()
        err = payload.get("error") if isinstance(payload, dict) else None
        err_type = err.get("type") if isinstance(err, dict) else None
        assert err_type not in {
            ERROR_TYPE_POOL_UNAVAILABLE,
            ERROR_TYPE_POOL_INDEX_UNAVAILABLE,
        }, payload
    elif resp.status_code == 200:
        payload = resp.json()
        data = payload.get("data") if isinstance(payload, dict) else None
        status = data.get("status") if isinstance(data, dict) else None
        assert status != "rejected", payload


def _sample_order(
    *,
    order_id: str = "ord-fake",
    owner: str = "ws-buyer",
    status: OrderStatus = OrderStatus.NEW,
    api_key_hash: str = "key-hash",
) -> Order:
    now = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    if status in (OrderStatus.CANCELED, OrderStatus.REJECTED):
        state = OrderState(status=status, quantity=2, open=0, granted=0, done=0)
    else:
        state = OrderState(status=status, quantity=2, open=2, granted=0, done=0)
    return Order(
        order_id=order_id,
        grade="advanced",
        owner=owner,
        batch_id="batch-fake",
        api_key_hash=api_key_hash,
        state=state,
        limit_price=50_000_000,
        limit_bps=10_000,
        deadline=now + timedelta(hours=1),
        on_deadline=OnDeadline.SPOT,
        hold_microdollars=100_000,
        charged_microdollars=0,
        sequence=1,
        created_at=now,
        updated_at=now,
    )


class _FakeBookWithIdentity:
    def __init__(self, book_id: str = "0123456789ab") -> None:
        self._book_id = book_id

    def book_id(self) -> str:
        return self._book_id


class _FakeService:
    def __init__(
        self,
        *,
        book: Any = None,
        book_pool: Any = None,
    ) -> None:
        self.book = book if book is not None else _FakeBookWithIdentity()
        self.book_pool = book_pool if book_pool is not None else object()
        self.fence = SimpleNamespace(require_verified=lambda: None, paused=lambda: False)

    def open(self) -> None:
        return None


def _seed_workspace_and_key(
    *,
    user_id: str,
    email: str,
    ws_name: str,
    credits: int = 0,
    email_verified: bool = False,
    **key_kwargs: Any,
) -> tuple[str, Any]:
    user = STORE.ensure_user(
        user_id,
        email,
        trial_credit_microdollars=0,
        email_verified=email_verified,
    )
    ws = STORE.create_workspace(str(user.id), ws_name, trial_credit_microdollars=0)
    ws_id = str(ws.id)
    if credits > 0:
        assert STORE.credit_workspace_once(ws_id, credits, f"seed-{ws_id}") is True
    _, api_key = STORE.create_api_key(
        workspace_id=ws_id,
        name=f"key-{ws_name}",
        creator_user_id=str(user.id),
        **key_kwargs,
    )
    return ws_id, api_key


# --- Pure HTTP route tests (no database) -------------------------------------


def test_auction_route_module_imports_nothing_heavy() -> None:
    code = (
        "import sys, trusted_router.routes.internal.auction; "
        "forbidden = ("
        "'psycopg_pool', "
        "'trusted_router.token_auction.book', "
        "'trusted_router.token_auction.ledger', "
        "'trusted_router.token_auction.usage', "
        "'trusted_router.token_auction.service', "
        "'trusted_router.token_auction.gateway_desk', "
        "'trusted_router.token_auction.overload'"
        "); "
        "loaded = [m for m in forbidden if m in sys.modules]; "
        "assert not loaded, f'unexpectedly imported: {loaded}'"
    )
    proc = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


@pytest.fixture(scope="module")
def disabled_client() -> TestClient:
    return TestClient(
        create_app(_make_settings(auction_enabled=False), init_observability=False)
    )


@pytest.fixture(scope="module")
def enabled_client() -> TestClient:
    return TestClient(
        create_app(
            _make_settings(
                auction_enabled=True,
                auction_database_url="host=127.0.0.1 port=1 dbname=auction user=u password=pw",
            ),
            init_observability=False,
        )
    )


@pytest.mark.parametrize(("path", "body"), _ALL_ROUTES)
def test_pool_gate_runs_before_body_validation_on_all_eight_routes(
    disabled_client: TestClient,
    enabled_client: TestClient,
    path: str,
    body: dict[str, Any],
) -> None:
    body_with_unknown = {**body, "unexpected_extra_field": True}

    # (a) No credential and a body with an unknown field -> 401.
    no_cred_off = disabled_client.post(path, json=body_with_unknown)
    _assert_typed_error(no_cred_off, 401, ErrorType.UNAUTHORIZED)
    no_cred_on = enabled_client.post(path, json=body_with_unknown)
    _assert_typed_error(no_cred_on, 401, ErrorType.UNAUTHORIZED)

    # (b) Pool off, valid credential, body with an unknown field -> 503 pool_unavailable.
    off_unknown = disabled_client.post(path, headers=_headers(), json=body_with_unknown)
    err_unknown = _assert_typed_error(off_unknown, 503, ERROR_TYPE_POOL_UNAVAILABLE)
    assert err_unknown["message"] == "Pool is not available"

    # (c) Pool off, valid credential, empty JSON object -> 503 pool_unavailable.
    off_empty = disabled_client.post(path, headers=_headers(), json={})
    err_empty = _assert_typed_error(off_empty, 503, ERROR_TYPE_POOL_UNAVAILABLE)
    assert err_empty["message"] == "Pool is not available"

    # (d) Pool on, valid credential, body with an unknown field -> 400 bad_request.
    on_unknown = enabled_client.post(path, headers=_headers(), json=body_with_unknown)
    _assert_typed_error(on_unknown, 400, ErrorType.BAD_REQUEST)


@pytest.mark.parametrize(("path", "_body"), _ALL_ROUTES)
def test_non_json_body_answers_400_bad_request_on_all_eight_routes(
    disabled_client: TestClient,
    enabled_client: TestClient,
    path: str,
    _body: dict[str, Any],
) -> None:
    headers_with_auth = {**_headers(), "content-type": "application/json"}
    resp_on = enabled_client.post(path, headers=headers_with_auth, content=b"{")
    _assert_typed_error(resp_on, 400, ErrorType.BAD_REQUEST)

    resp_off = disabled_client.post(path, headers=headers_with_auth, content=b"{")
    _assert_typed_error(resp_off, 400, ErrorType.BAD_REQUEST)

    resp_unauth = enabled_client.post(
        path, headers={"content-type": "application/json"}, content=b"{"
    )
    _assert_typed_error(resp_unauth, 400, ErrorType.BAD_REQUEST)


@pytest.mark.parametrize(("path", "body"), _ALL_ROUTES)
def test_all_eight_routes_require_internal_gateway_credential(
    disabled_client: TestClient,
    path: str,
    body: dict[str, Any],
) -> None:
    missing = disabled_client.post(path, json=body)
    _assert_typed_error(missing, 401, ErrorType.UNAUTHORIZED)

    wrong = disabled_client.post(
        path,
        headers={"x-trustedrouter-internal-token": "wrong-token"},
        json=body,
    )
    _assert_typed_error(wrong, 401, ErrorType.UNAUTHORIZED)


@pytest.mark.parametrize(("path", "body"), _ALL_ROUTES)
def test_off_switch_returns_503_pool_unavailable_without_touching_store_or_exchange(
    disabled_client: TestClient,
    path: str,
    body: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom_store(self: InMemoryStore, lookup_hash: str) -> Any:
        _ = (self, lookup_hash)
        raise AssertionError("store must not be touched when auction_enabled is false")

    def _boom_service(*args: Any, **kwargs: Any) -> Any:
        _ = (args, kwargs)
        raise AssertionError("exchange service must not be built when auction_enabled is false")

    monkeypatch.setattr(InMemoryStore, "get_key_by_lookup_hash", _boom_store)
    monkeypatch.setattr(service_mod, "build_auction_service", _boom_service)
    monkeypatch.setattr(service_mod, "get_auction_service", _boom_service)
    monkeypatch.setattr(auction_routes_mod, "_auction_service", _boom_service)

    resp = disabled_client.post(path, headers=_headers(), json=body)
    err = _assert_typed_error(resp, 503, ERROR_TYPE_POOL_UNAVAILABLE)
    assert err["message"] == "Pool is not available"


def test_strict_body_validation_and_uncapped_order_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _make_settings(
        auction_enabled=True,
        auction_database_url="host=127.0.0.1 port=1 dbname=auction user=u password=pw",
    )
    client = TestClient(create_app(settings, init_observability=False))
    ws_id, api_key = _seed_workspace_and_key(
        user_id="u-strict", email="strict@example.com", ws_name="ws-strict"
    )

    # Unknown extra field -> typed 400.
    extra = client.post(
        "/internal/gateway/auction/orders/ready",
        headers=_headers(),
        json={"limit": 10, "unexpected": True},
    )
    _assert_typed_error(extra, 400, ErrorType.BAD_REQUEST)

    # Type coercion refused (strict=True) -> typed 400.
    coerced = client.post(
        "/internal/gateway/auction/orders/ready",
        headers=_headers(),
        json={"limit": "10"},
    )
    _assert_typed_error(coerced, 400, ErrorType.BAD_REQUEST)

    bool_as_int = client.post(
        "/internal/gateway/auction/orders/ready",
        headers=_headers(),
        json={"limit": True},
    )
    _assert_typed_error(bool_as_int, 400, ErrorType.BAD_REQUEST)

    # An order_id between 129 and 255 chars passes model validation and hits the book's RuleError -> 422.
    class _LongOrderIdDesk:
        def register_order(self, **kwargs: Any) -> RegisteredOrder:
            assert kwargs["owner"] == ws_id
            assert kwargs["api_key_hash"] == api_key.hash
            assert len(kwargs["order_id"]) == 200
            raise RuleError("order_id must be at most 128 UTF-8 bytes")

    monkeypatch.setattr(service_mod, "get_auction_service", lambda _s: _FakeService())
    monkeypatch.setattr(desk_mod, "desk_for", lambda _svc: _LongOrderIdDesk())

    long_id_resp = client.post(
        "/internal/gateway/auction/orders/register",
        headers=_headers(),
        json={
            "order_id": "x" * 200,
            "batch_id": "batch-long",
            "api_key_lookup_hash": api_key.lookup_hash,
            "grade": "advanced",
            "limit_bps": 10_000,
            "lifetime_seconds": 3600,
            "on_deadline": "spot",
            "requests": [[1000, 200]],
        },
    )
    _assert_typed_error(long_id_resp, 422, ERROR_TYPE_POOL_RULE_REFUSED)


def test_route_body_char_bounds_and_book_utf8_byte_and_weighted_token_bounds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert MAX_IDENTIFIER_BYTES == 255
    assert MAX_ORDER_ID_BYTES == 128
    assert MAX_API_KEY_HASH_BYTES == 128
    assert MAX_WEIGHTED_TOKENS == 10**15

    settings = _make_settings(
        auction_enabled=True,
        auction_database_url="host=127.0.0.1 port=1 dbname=auction user=u password=pw",
    )
    client = TestClient(create_app(settings, init_observability=False))
    ws_id, api_key = _seed_workspace_and_key(
        user_id="u-bounds", email="bounds@example.com", ws_name="ws-bounds"
    )
    now = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)

    # 1. Body character and numeric bounds -> 400 bad_request.
    too_long_id = "x" * 256
    bad_body_cases: tuple[tuple[str, dict[str, Any]], ...] = (
        (
            "/internal/gateway/auction/orders/register",
            {
                "order_id": too_long_id,
                "batch_id": "b-1",
                "api_key_lookup_hash": api_key.lookup_hash,
                "grade": "advanced",
                "limit_bps": 10_000,
                "lifetime_seconds": 3600,
                "on_deadline": "spot",
                "requests": [[100, 10]],
            },
        ),
        (
            "/internal/gateway/auction/orders/register",
            {
                "order_id": "o-1",
                "batch_id": too_long_id,
                "api_key_lookup_hash": api_key.lookup_hash,
                "grade": "advanced",
                "limit_bps": 10_000,
                "lifetime_seconds": 3600,
                "on_deadline": "spot",
                "requests": [[100, 10]],
            },
        ),
        (
            "/internal/gateway/auction/orders/register",
            {
                "order_id": "o-1",
                "batch_id": "b-1",
                "api_key_lookup_hash": "h" * 129,
                "grade": "advanced",
                "limit_bps": 10_000,
                "lifetime_seconds": 3600,
                "on_deadline": "spot",
                "requests": [[100, 10]],
            },
        ),
        (
            "/internal/gateway/auction/orders/register",
            {
                "order_id": "o-1",
                "batch_id": "b-1",
                "api_key_lookup_hash": api_key.lookup_hash,
                "grade": "g" * 65,
                "limit_bps": 10_000,
                "lifetime_seconds": 3600,
                "on_deadline": "spot",
                "requests": [[100, 10]],
            },
        ),
        (
            "/internal/gateway/auction/orders/ready",
            {"limit": 10, "after_order_id": too_long_id},
        ),
        (
            "/internal/gateway/auction/grants/claim",
            {"order_id": "o-1", "gateway_id": too_long_id, "limit": 1, "lease_seconds": 60},
        ),
        (
            "/internal/gateway/auction/grants/renew",
            {"grant_id": too_long_id, "gateway_id": "pool:b", "lease_seconds": 60},
        ),
        (
            "/internal/gateway/auction/grants/renew",
            {"grant_id": "gr-1", "gateway_id": too_long_id, "lease_seconds": 60},
        ),
        (
            "/internal/gateway/auction/grants/settle",
            {
                "grant_id": "gr-1",
                "gateway_id": "pool:b",
                "delivered_quantity": 1_000_001,
                "input_tokens": 0,
                "output_tokens": 0,
                "cached_tokens": 0,
            },
        ),
        (
            "/internal/gateway/auction/grants/settle",
            {
                "grant_id": "gr-1",
                "gateway_id": "pool:b",
                "delivered_quantity": 1,
                "input_tokens": 10**15 + 1,
                "output_tokens": 0,
                "cached_tokens": 0,
            },
        ),
        (
            "/internal/gateway/auction/grants/settle",
            {
                "grant_id": "gr-1",
                "gateway_id": "pool:b",
                "delivered_quantity": 1,
                "input_tokens": 0,
                "output_tokens": 10**15 + 1,
                "cached_tokens": 0,
            },
        ),
        (
            "/internal/gateway/auction/grants/settle",
            {
                "grant_id": "gr-1",
                "gateway_id": "pool:b",
                "delivered_quantity": 1,
                "input_tokens": 0,
                "output_tokens": 0,
                "cached_tokens": 10**15 + 1,
            },
        ),
    )
    for path, body in bad_body_cases:
        resp = client.post(path, headers=_headers(), json=body)
        _assert_typed_error(resp, 400, ErrorType.BAD_REQUEST)

    # 2. Real AuctionBook UTF-8 byte and weighted-token bounds -> 422 pool_rule_refused (no SQL run).
    class _ForbidSqlPool:
        def connection(self) -> Any:
            raise AssertionError("SQL must not run when AuctionBook input validation refuses")

    two_byte_130 = chr(0xE9) * 65  # 65 chars <= 255, but 130 UTF-8 bytes > MAX_ORDER_ID_BYTES
    assert len(two_byte_130) == 65 and len(two_byte_130.encode("utf-8")) == 130

    sample_ord = _sample_order(order_id="ord-b", owner=ws_id)

    class _ValidatingBook(AuctionBook):
        def get_order(self, order_id: str) -> Order | None:
            return sample_ord if order_id == "ord-b" else None

        def get_grant(self, grant_id: str) -> Grant | None:
            if grant_id != "grant-b":
                return None
            return Grant(
                grant_id="grant-b",
                clear_id=1,
                grade="advanced",
                order_id="ord-b",
                buyer=ws_id,
                offer_id="off-b",
                seller="ws-seller",
                quantity=1,
                price=50_000_000,
                status=GrantStatus.CLAIMED,
                claimed_by="pool:b",
                lease_expires_at=now + timedelta(minutes=5),
                delivered_quantity=0,
                weighted_tokens=0,
                charged_microdollars=0,
                created_at=now,
                updated_at=now,
            )

    validating_book = _ValidatingBook(_ForbidSqlPool())  # type: ignore[arg-type]
    validating_desk = GatewayDesk(
        book=validating_book,
        pool=_ForbidSqlPool(),  # type: ignore[arg-type]
        apply_ledger=lambda _oid: None,
        index_level=lambda _g: 500_000_000,
        grades=("advanced",),
        fee_bps=550,
    )
    monkeypatch.setattr(service_mod, "get_auction_service", lambda _s: _FakeService())
    monkeypatch.setattr(desk_mod, "desk_for", lambda _svc: validating_desk)

    # 65-char two-byte order_id (130 UTF-8 bytes > 128) -> 422 on register, 404 on cancel/status.
    resp_order_utf8 = client.post(
        "/internal/gateway/auction/orders/register",
        headers=_headers(),
        json={
            "order_id": two_byte_130,
            "batch_id": "batch-ok",
            "api_key_lookup_hash": api_key.lookup_hash,
            "grade": "advanced",
            "limit_bps": 10_000,
            "lifetime_seconds": 3600,
            "on_deadline": "spot",
            "requests": [[100, 10]],
        },
    )
    _assert_typed_error(resp_order_utf8, 422, ERROR_TYPE_POOL_RULE_REFUSED)

    for lookup_path in (
        "/internal/gateway/auction/orders/cancel",
        "/internal/gateway/auction/orders/status",
    ):
        resp_lookup_130 = client.post(
            lookup_path,
            headers=_headers(),
            json={"order_id": two_byte_130, "api_key_lookup_hash": api_key.lookup_hash},
        )
        _assert_typed_error(resp_lookup_130, 404, ERROR_TYPE_ORDER_NOT_FOUND)

    # Weighted total one above MAX_WEIGHTED_TOKENS (10 * 10**14 + 0 + 1 = 10**15 + 1) -> 422.
    resp_wt_in = client.post(
        "/internal/gateway/auction/grants/settle",
        headers=_headers(),
        json={
            "grant_id": "grant-b",
            "gateway_id": "pool:b",
            "delivered_quantity": 1,
            "input_tokens": 10**14,
            "output_tokens": 0,
            "cached_tokens": 1,
        },
    )
    _assert_typed_error(resp_wt_in, 422, ERROR_TYPE_POOL_RULE_REFUSED)

    # Weighted total one above MAX_WEIGHTED_TOKENS via output tokens (40 * 2.5e13 + 1 = 10**15 + 1) -> 422.
    resp_wt_out = client.post(
        "/internal/gateway/auction/grants/settle",
        headers=_headers(),
        json={
            "grant_id": "grant-b",
            "gateway_id": "pool:b",
            "delivered_quantity": 1,
            "input_tokens": 0,
            "output_tokens": 25_000_000_000_000,
            "cached_tokens": 1,
        },
    )
    _assert_typed_error(resp_wt_out, 422, ERROR_TYPE_POOL_RULE_REFUSED)

    # Resolved key hash above MAX_API_KEY_HASH_BYTES (128 UTF-8 bytes) -> 422.
    _, long_hash_key = _seed_workspace_and_key(
        user_id="u-longhash", email="longhash@example.com", ws_name="ws-longhash"
    )
    stored_lh = STORE.get_key_by_lookup_hash(long_hash_key.lookup_hash)
    assert stored_lh is not None
    stored_lh.hash = "h" * (MAX_API_KEY_HASH_BYTES + 1)
    resp_key_hash_utf8 = client.post(
        "/internal/gateway/auction/orders/register",
        headers=_headers(),
        json={
            "order_id": "ord-keyhash-utf8",
            "batch_id": "batch-keyhash-utf8",
            "api_key_lookup_hash": long_hash_key.lookup_hash,
            "grade": "advanced",
            "limit_bps": 10_000,
            "lifetime_seconds": 3600,
            "on_deadline": "spot",
            "requests": [[100, 10]],
        },
    )
    _assert_typed_error(resp_key_hash_utf8, 422, ERROR_TYPE_POOL_RULE_REFUSED)


def test_malformed_identifiers_answer_400_on_every_route_without_calling_desk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _make_settings(
        auction_enabled=True,
        auction_database_url="host=127.0.0.1 port=1 dbname=auction user=u password=pw",
    )
    client = TestClient(create_app(settings, init_observability=False))
    _, api_key = _seed_workspace_and_key(
        user_id="u-malformed-id", email="malformed-id@example.com", ws_name="ws-malformed-id"
    )

    calls: list[str] = []

    class _RecordingDesk:
        def __getattr__(self, name: str) -> Any:
            def _record(*_args: Any, **_kwargs: Any) -> Any:
                calls.append(f"desk.{name}")
                raise AssertionError(f"desk.{name} must not be called")

            return _record

    class _RecordingWatch:
        def __init__(self, **_kwargs: Any) -> None:
            calls.append("watch.__init__")

        def report(self, **_kwargs: Any) -> Any:
            calls.append("watch.report")
            raise AssertionError("watch.report must not be called")

    def _record_service(_settings: Settings) -> Any:
        calls.append("service")
        return _FakeService()

    def _record_key_lookup(self: InMemoryStore, lookup_hash: str) -> Any:
        _ = (self, lookup_hash)
        calls.append("store.get_key_by_lookup_hash")
        raise AssertionError("store key lookup must not run before body validation")

    monkeypatch.setattr(service_mod, "get_auction_service", _record_service)
    monkeypatch.setattr(desk_mod, "desk_for", lambda _svc: _RecordingDesk())
    monkeypatch.setattr(overload_mod, "OverloadWatch", _RecordingWatch)
    monkeypatch.setattr(InMemoryStore, "get_key_by_lookup_hash", _record_key_lookup)

    two_byte_256 = chr(0xE9) * 128
    two_byte_130 = chr(0xE9) * 65
    four_byte_256 = chr(0x1F600) * 64
    with_nul = "bad\x00id"
    lone_surrogate = chr(0xD800)
    assert len(two_byte_256) == 128 and len(two_byte_256.encode("utf-8")) == 256
    assert len(two_byte_130) == 65 and len(two_byte_130.encode("utf-8")) == 130
    assert len(four_byte_256) == 64 and len(four_byte_256.encode("utf-8")) == 256

    common_bad = (two_byte_256, with_nul, lone_surrogate)
    lookup_bad = (two_byte_130, two_byte_256, with_nul, lone_surrogate)
    grade_bad = (four_byte_256, two_byte_256, with_nul, lone_surrogate)

    def _post_raw(path: str, payload: dict[str, Any]) -> Any:
        # ensure_ascii=True emits lone surrogates as the JSON escape \ud800.
        raw = json.dumps(payload, ensure_ascii=True).encode("ascii")
        return client.post(
            path,
            headers={**_headers(), "content-type": "application/json"},
            content=raw,
        )

    register_base: dict[str, Any] = {
        "order_id": "ord-existing",
        "batch_id": "batch-existing",
        "api_key_lookup_hash": api_key.lookup_hash,
        "grade": "advanced",
        "limit_bps": 10_000,
        "lifetime_seconds": 3600,
        "on_deadline": "spot",
        "requests": [[100, 10]],
    }
    cases: list[tuple[str, dict[str, Any]]] = []
    for bad in common_bad:
        cases.append(("/internal/gateway/auction/orders/register", {**register_base, "order_id": bad}))
        cases.append(("/internal/gateway/auction/orders/register", {**register_base, "batch_id": bad}))
    for bad in lookup_bad:
        cases.append(
            ("/internal/gateway/auction/orders/register", {**register_base, "api_key_lookup_hash": bad})
        )
    for bad in grade_bad:
        cases.append(("/internal/gateway/auction/orders/register", {**register_base, "grade": bad}))

    for order_path in (
        "/internal/gateway/auction/orders/cancel",
        "/internal/gateway/auction/orders/status",
    ):
        for bad in common_bad:
            cases.append((order_path, {"order_id": bad, "api_key_lookup_hash": api_key.lookup_hash}))
        for bad in lookup_bad:
            for order_id in ("ord-existing", "ord-missing", "ord-other-ws"):
                cases.append((order_path, {"order_id": order_id, "api_key_lookup_hash": bad}))

    for bad in common_bad:
        cases.append(("/internal/gateway/auction/orders/ready", {"limit": 10, "after_order_id": bad}))

    for bad in common_bad:
        cases.append(
            (
                "/internal/gateway/auction/grants/claim",
                {"order_id": bad, "gateway_id": "pool:mine", "limit": 1, "lease_seconds": 60},
            )
        )
        for order_id in ("ord-existing", "ord-missing", "ord-other-gw"):
            cases.append(
                (
                    "/internal/gateway/auction/grants/claim",
                    {"order_id": order_id, "gateway_id": bad, "limit": 1, "lease_seconds": 60},
                )
            )

    for bad in common_bad:
        cases.append(
            (
                "/internal/gateway/auction/grants/renew",
                {"grant_id": bad, "gateway_id": "pool:mine", "lease_seconds": 60},
            )
        )
        for grant_id in ("grant-mine", "grant-missing", "grant-other-gw"):
            cases.append(
                (
                    "/internal/gateway/auction/grants/renew",
                    {"grant_id": grant_id, "gateway_id": bad, "lease_seconds": 60},
                )
            )

    settle_tail = {
        "delivered_quantity": 1,
        "input_tokens": 10,
        "output_tokens": 0,
        "cached_tokens": 0,
    }
    for bad in common_bad:
        cases.append(
            (
                "/internal/gateway/auction/grants/settle",
                {"grant_id": bad, "gateway_id": "pool:mine", **settle_tail},
            )
        )
        for grant_id in ("grant-mine", "grant-missing", "grant-other-gw"):
            cases.append(
                (
                    "/internal/gateway/auction/grants/settle",
                    {"grant_id": grant_id, "gateway_id": bad, **settle_tail},
                )
            )

    for bad in common_bad:
        cases.append(
            (
                "/internal/gateway/auction/grants/overload",
                {"grant_id": bad, "gateway_id": "pool:mine", "status_code": 503},
            )
        )
        for grant_id in ("grant-mine", "grant-missing", "grant-other-gw"):
            cases.append(
                (
                    "/internal/gateway/auction/grants/overload",
                    {"grant_id": grant_id, "gateway_id": bad, "status_code": 503},
                )
            )

    for path, payload in cases:
        resp = _post_raw(path, payload)
        _assert_typed_error(resp, 400, ErrorType.BAD_REQUEST)

    # Confirm existing, missing, and other-gateway targets return the exact same error payload.
    for path, id_field, targets, tail in (
        (
            "/internal/gateway/auction/grants/claim",
            "order_id",
            ("ord-existing", "ord-missing", "ord-other-gw"),
            {"limit": 1, "lease_seconds": 60},
        ),
        (
            "/internal/gateway/auction/grants/renew",
            "grant_id",
            ("grant-mine", "grant-missing", "grant-other-gw"),
            {"lease_seconds": 60},
        ),
        (
            "/internal/gateway/auction/grants/settle",
            "grant_id",
            ("grant-mine", "grant-missing", "grant-other-gw"),
            settle_tail,
        ),
        (
            "/internal/gateway/auction/grants/overload",
            "grant_id",
            ("grant-mine", "grant-missing", "grant-other-gw"),
            {"status_code": 503},
        ),
    ):
        for bad in common_bad:
            payloads = [
                _post_raw(path, {id_field: target, "gateway_id": bad, **tail}).json()
                for target in targets
            ]
            assert payloads[0] == payloads[1] == payloads[2]

    assert calls == []


def test_register_key_refusals_allow_list_and_precedence_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    allowed_calls: list[dict[str, Any]] = []

    class _RecordingDesk:
        def key_holds_ready(self) -> bool:
            # The exchange database lacks the release trigger (before the
            # schema job runs): keys with limits are refused as capped.
            return False

        def register_order(self, **kwargs: Any) -> RegisteredOrder:
            allowed_calls.append(kwargs)
            return RegisteredOrder(
                order=_sample_order(order_id=kwargs["order_id"], owner=kwargs["owner"]),
                created=True,
            )

    monkeypatch.setattr(service_mod, "get_auction_service", lambda _s: _FakeService())
    monkeypatch.setattr(desk_mod, "desk_for", lambda _svc: _RecordingDesk())

    # Part 1: empty allow list (open to all workspaces) -> every refusal in exact order.
    settings_open = _make_settings(
        auction_enabled=True,
        auction_database_url="host=127.0.0.1 port=1 dbname=auction user=u password=pw",
        auction_allowed_workspaces="",
    )
    client_open = TestClient(create_app(settings_open, init_observability=False))

    def _post_register(client: TestClient, lookup_hash: str, order_id: str = "ord-k") -> Any:
        return client.post(
            "/internal/gateway/auction/orders/register",
            headers=_headers(),
            json={
                "order_id": order_id,
                "batch_id": f"batch-{order_id}",
                "api_key_lookup_hash": lookup_hash,
                "grade": "advanced",
                "limit_bps": 10_000,
                "lifetime_seconds": 3600,
                "on_deadline": "spot",
                "requests": [[1000, 200]],
            },
        )

    # Unknown key -> 404 invalid_api_key.
    _assert_typed_error(_post_register(client_open, "no-such-lookup"), 404, ErrorType.INVALID_API_KEY)

    # Valid key passes and sends key.hash (NOT lookup_hash) as api_key_hash.
    ws_ok, key_ok = _seed_workspace_and_key(user_id="u-ok", email="ok@example.com", ws_name="ws-ok")
    ok_resp = _post_register(client_open, key_ok.lookup_hash, "ord-ok")
    assert ok_resp.status_code == 200, ok_resp.text
    assert allowed_calls[-1]["owner"] == ws_ok
    assert allowed_calls[-1]["api_key_hash"] == key_ok.hash
    assert key_ok.hash != key_ok.lookup_hash

    # Disabled key (also capped) -> 404 invalid_api_key (disabled checked before cap).
    _, key_dis_cap = _seed_workspace_and_key(
        user_id="u-dc",
        email="dc@example.com",
        ws_name="ws-dc",
        limit_microdollars=1_000_000,
    )
    STORE.update_key(key_dis_cap.hash, {"disabled": True})
    _assert_typed_error(_post_register(client_open, key_dis_cap.lookup_hash), 404, ErrorType.INVALID_API_KEY)

    # Expired key -> 404 invalid_api_key.
    _, key_exp = _seed_workspace_and_key(
        user_id="u-exp",
        email="exp@example.com",
        ws_name="ws-exp",
        expires_at="2020-01-01T00:00:00Z",
    )
    _assert_typed_error(_post_register(client_open, key_exp.lookup_hash), 404, ErrorType.INVALID_API_KEY)

    # Scope-narrowed key -> 403 insufficient_scope.
    _, key_narrow = _seed_workspace_and_key(
        user_id="u-scope",
        email="scope@example.com",
        ws_name="ws-scope",
        scopes=[SCOPE_BALANCE_READ],
    )
    _assert_typed_error(
        _post_register(client_open, key_narrow.lookup_hash), 403, ErrorType.INSUFFICIENT_SCOPE
    )

    # Federated key (also capped) -> 403 forbidden (federated checked before cap).
    _, key_fed = _seed_workspace_and_key(
        user_id="u-fed",
        email="fed@example.com",
        ws_name="ws-fed",
        limit_microdollars=500_000,
    )
    stored_fed = STORE.get_key_by_lookup_hash(key_fed.lookup_hash)
    assert stored_fed is not None
    stored_fed.federated_home = "https://home.example"
    _assert_typed_error(_post_register(client_open, key_fed.lookup_hash), 403, ErrorType.FORBIDDEN)

    # Registered-app key (also capped) -> 403 forbidden (app_id checked before cap).
    _, key_app = _seed_workspace_and_key(
        user_id="u-app",
        email="app@example.com",
        ws_name="ws-app",
        app_id="oauth-app-1",
        limit_microdollars=500_000,
    )
    _assert_typed_error(_post_register(client_open, key_app.lookup_hash), 403, ErrorType.FORBIDDEN)

    # Capped keys (lifetime and alert-only window budget) -> 403 pool_key_capped.
    _, key_cap_life = _seed_workspace_and_key(
        user_id="u-cap1",
        email="cap1@example.com",
        ws_name="ws-cap1",
        limit_microdollars=500_000,
    )
    _assert_typed_error(
        _post_register(client_open, key_cap_life.lookup_hash), 403, ERROR_TYPE_POOL_KEY_CAPPED
    )

    _, key_cap_alert = _seed_workspace_and_key(
        user_id="u-cap2",
        email="cap2@example.com",
        ws_name="ws-cap2",
        limit_daily_microdollars=500_000,
        budget_alert_only=True,
    )
    _assert_typed_error(
        _post_register(client_open, key_cap_alert.lookup_hash), 403, ERROR_TYPE_POOL_KEY_CAPPED
    )

    # Missing / deleted workspace -> 403 forbidden "Workspace is unavailable".
    ws_del, key_del = _seed_workspace_and_key(
        user_id="u-del", email="del@example.com", ws_name="ws-del"
    )
    STORE.update_workspace(ws_del, deleted=True)
    del_err = _assert_typed_error(
        _post_register(client_open, key_del.lookup_hash), 403, ErrorType.FORBIDDEN
    )
    assert del_err["message"] == "Workspace is unavailable"

    # Federated workspace -> 403 forbidden.
    ws_fw, key_fw = _seed_workspace_and_key(
        user_id="u-fw", email="fw@example.com", ws_name="ws-fw"
    )
    stored_fw = STORE.get_workspace(ws_fw)
    assert stored_fw is not None
    stored_fw.federated_home = "https://home.example"
    _assert_typed_error(_post_register(client_open, key_fw.lookup_hash), 403, ErrorType.FORBIDDEN)

    # Billing-paused workspace: migration -> 503 service_unavailable WITH Retry-After; abuse -> 403 forbidden.
    ws_pause, key_pause = _seed_workspace_and_key(
        user_id="u-pause", email="pause@example.com", ws_name="ws-pause"
    )
    STORE.update_workspace(ws_pause, billing_paused=True)
    paused_resp = _post_register(client_open, key_pause.lookup_hash)
    _assert_typed_error(paused_resp, 503, ErrorType.SERVICE_UNAVAILABLE)
    retry_after = paused_resp.headers.get("retry-after")
    assert retry_after is not None and int(retry_after) > 0
    stored_pause = STORE.get_workspace(ws_pause)
    assert stored_pause is not None
    stored_pause.billing_pause_causes = ["abuse"]
    stored_pause.billing_paused = True
    _assert_typed_error(_post_register(client_open, key_pause.lookup_hash), 403, ErrorType.FORBIDDEN)

    # Part 2: non-empty allow list -> checked BEFORE disabled, scope, and cap.
    settings_scoped = _make_settings(
        auction_enabled=True,
        auction_database_url="host=127.0.0.1 port=1 dbname=auction user=u password=pw",
        auction_allowed_workspaces="placeholder",
    )
    client_scoped = TestClient(create_app(settings_scoped, init_observability=False))
    ws_in, key_in = _seed_workspace_and_key(user_id="u-in", email="in@example.com", ws_name="ws-in")
    _, key_out = _seed_workspace_and_key(
        user_id="u-out",
        email="out@example.com",
        ws_name="ws-out",
        scopes=[SCOPE_BALANCE_READ],
        limit_microdollars=1_000,
    )
    STORE.update_key(key_out.hash, {"disabled": True})
    settings_scoped.auction_allowed_workspaces = ws_in

    # Outside allow list AND disabled AND scope-narrowed AND capped -> 503 pool_unavailable.
    # Neither the exchange service nor the desk may be asked for anything.
    forbidden_calls: list[str] = []

    class _ForbidService:
        def __getattr__(self, name: str) -> Any:
            def _fail(*_args: Any, **_kwargs: Any) -> Any:
                forbidden_calls.append(f"service.{name}")
                raise AssertionError(f"exchange service.{name} must not be called on allow-list refusal")

            return _fail

    class _ForbidDesk:
        def __getattr__(self, name: str) -> Any:
            def _fail(*_args: Any, **_kwargs: Any) -> Any:
                forbidden_calls.append(f"desk.{name}")
                raise AssertionError(f"desk.{name} must not be called on allow-list refusal")

            return _fail

    def _forbid_get_service(_settings: Settings) -> Any:
        forbidden_calls.append("get_auction_service")
        return _ForbidService()

    def _forbid_desk_for(_svc: Any) -> Any:
        forbidden_calls.append("desk_for")
        return _ForbidDesk()

    _, key_out_clean = _seed_workspace_and_key(
        user_id="u-out-clean", email="out-clean@example.com", ws_name="ws-out-clean"
    )
    monkeypatch.setattr(service_mod, "get_auction_service", _forbid_get_service)
    monkeypatch.setattr(desk_mod, "desk_for", _forbid_desk_for)

    out_err = _assert_typed_error(
        _post_register(client_scoped, key_out.lookup_hash), 503, ERROR_TYPE_POOL_UNAVAILABLE
    )
    assert out_err["message"] == "Pool is not available"
    out_clean_err = _assert_typed_error(
        _post_register(client_scoped, key_out_clean.lookup_hash), 503, ERROR_TYPE_POOL_UNAVAILABLE
    )
    assert out_clean_err["message"] == "Pool is not available"
    assert forbidden_calls == []

    # Listed workspace succeeds once exchange fakes are restored.
    monkeypatch.setattr(service_mod, "get_auction_service", lambda _s: _FakeService())
    monkeypatch.setattr(desk_mod, "desk_for", lambda _svc: _RecordingDesk())
    in_resp = _post_register(client_scoped, key_in.lookup_hash, "ord-in")
    assert in_resp.status_code == 200, in_resp.text


def test_cancel_is_for_the_key_of_the_order_and_status_for_its_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _make_settings(
        auction_enabled=True,
        auction_database_url="host=127.0.0.1 port=1 dbname=auction user=u password=pw",
    )
    client = TestClient(create_app(settings, init_observability=False))
    ws_owner, key_disabled = _seed_workspace_and_key(
        user_id="u-own", email="own@example.com", ws_name="ws-own"
    )
    STORE.update_key(key_disabled.hash, {"disabled": True})
    _, key_expired = STORE.create_api_key(
        workspace_id=ws_owner,
        name="k-exp",
        creator_user_id="u-own",
        expires_at="2020-01-01T00:00:00Z",
    )
    _, key_narrow = STORE.create_api_key(
        workspace_id=ws_owner,
        name="k-narrow",
        creator_user_id="u-own",
        scopes=[SCOPE_BALANCE_READ],
    )
    _, key_other = _seed_workspace_and_key(
        user_id="u-other", email="other@example.com", ws_name="ws-other"
    )

    _, key_same_workspace = STORE.create_api_key(
        workspace_id=ws_owner,
        name="k-same",
        creator_user_id="u-own",
    )
    placed_by = [""]

    class _OwnershipDesk:
        def cancel_order(self, *, order_id: str, owner: str, api_key_hash: str) -> Order:
            if (owner, api_key_hash) != (ws_owner, placed_by[0]):
                raise OrderNotFound(f"order {order_id!r} does not exist")
            return _sample_order(order_id=order_id, owner=owner, status=OrderStatus.CANCELED)

        def order_status(self, *, order_id: str, owner: str) -> Order:
            if owner != ws_owner:
                raise OrderNotFound(f"order {order_id!r} does not exist")
            return _sample_order(order_id=order_id, owner=owner, status=OrderStatus.NEW)

    monkeypatch.setattr(service_mod, "get_auction_service", lambda _s: _FakeService())
    monkeypatch.setattr(desk_mod, "desk_for", lambda _svc: _OwnershipDesk())

    for route in (
        "/internal/gateway/auction/orders/cancel",
        "/internal/gateway/auction/orders/status",
    ):
        # The key that placed the order is taken also when it could not place
        # one any more.
        for key in (key_disabled, key_expired, key_narrow):
            placed_by[0] = key.hash
            resp = client.post(
                route,
                headers=_headers(),
                json={"order_id": "ord-owned", "api_key_lookup_hash": key.lookup_hash},
            )
            assert resp.status_code == 200, (route, resp.text)
            assert resp.json()["data"]["order_id"] == "ord-owned"

        same_workspace_resp = client.post(
            route,
            headers=_headers(),
            json={"order_id": "ord-owned", "api_key_lookup_hash": key_same_workspace.lookup_hash},
        )
        if route.endswith("/cancel"):
            _assert_typed_error(same_workspace_resp, 404, ERROR_TYPE_ORDER_NOT_FOUND)
        else:
            assert same_workspace_resp.status_code == 200, same_workspace_resp.text

        other_resp = client.post(
            route,
            headers=_headers(),
            json={"order_id": "ord-owned", "api_key_lookup_hash": key_other.lookup_hash},
        )
        _assert_typed_error(other_resp, 404, ERROR_TYPE_ORDER_NOT_FOUND)

        unknown_resp = client.post(
            route,
            headers=_headers(),
            json={"order_id": "ord-owned", "api_key_lookup_hash": "unknown-hash"},
        )
        _assert_typed_error(unknown_resp, 404, ErrorType.INVALID_API_KEY)


def test_order_status_open_quantity_formula_for_every_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _make_settings(
        auction_enabled=True,
        auction_database_url="host=127.0.0.1 port=1 dbname=auction user=u password=pw",
    )
    client = TestClient(create_app(settings, init_observability=False))
    ws_id, api_key = _seed_workspace_and_key(
        user_id="u-open-qty", email="open-qty@example.com", ws_name="ws-open-qty"
    )
    now = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)

    cases: list[tuple[OrderState, int]] = [
        (OrderState(OrderStatus.PENDING_NEW, quantity=5, open=5, granted=0, done=0), 5),
        (OrderState(OrderStatus.NEW, quantity=5, open=5, granted=0, done=0), 5),
        (OrderState(OrderStatus.PARTIALLY_FILLED, quantity=5, open=3, granted=2, done=0), 3),
        (OrderState(OrderStatus.PARTIALLY_FILLED, quantity=5, open=2, granted=2, done=1), 2),
        (OrderState(OrderStatus.FILLED, quantity=5, open=0, granted=3, done=2), 0),
        (OrderState(OrderStatus.FILLED, quantity=5, open=0, granted=0, done=5), 0),
        (OrderState(OrderStatus.CANCELED, quantity=5, open=0, granted=0, done=0), 5),
        (OrderState(OrderStatus.CANCELED, quantity=5, open=0, granted=2, done=1), 2),
        (OrderState(OrderStatus.CANCELED, quantity=5, open=0, granted=0, done=2), 3),
        (OrderState(OrderStatus.EXPIRED, quantity=5, open=0, granted=2, done=1), 2),
        (OrderState(OrderStatus.EXPIRED, quantity=5, open=0, granted=0, done=1), 4),
        (OrderState(OrderStatus.REJECTED, quantity=5, open=0, granted=0, done=0), 5),
    ]
    assert {state.status for state, _ in cases} == set(OrderStatus)

    current_state: list[OrderState] = []

    class _StatusDesk:
        def order_status(self, *, order_id: str, owner: str) -> Order:
            state = current_state[0]
            return Order(
                order_id=order_id,
                grade="advanced",
                owner=owner,
                batch_id=f"batch-{order_id}",
                api_key_hash=api_key.hash,
                state=state,
                limit_price=50_000_000,
                limit_bps=10_000,
                deadline=now + timedelta(hours=1),
                on_deadline=OnDeadline.SPOT,
                hold_microdollars=100_000,
                charged_microdollars=0,
                sequence=1,
                created_at=now,
                updated_at=now,
            )

    monkeypatch.setattr(service_mod, "get_auction_service", lambda _s: _FakeService())
    monkeypatch.setattr(desk_mod, "desk_for", lambda _svc: _StatusDesk())

    for idx, (state, expected_open) in enumerate(cases):
        current_state[:] = [state]
        resp = client.post(
            "/internal/gateway/auction/orders/status",
            headers=_headers(),
            json={"order_id": f"ord-st-{idx}", "api_key_lookup_hash": api_key.lookup_hash},
        )
        assert resp.status_code == 200, (state, resp.text)
        data = resp.json()["data"]
        assert data["workspace_id"] == ws_id
        assert data["status"] == state.status.value
        assert data["quantity"] == state.quantity
        assert data["filled_quantity"] == state.done
        assert data["open_quantity"] == expected_open
        assert data["open_quantity"] == state.quantity - state.done - state.granted
        assert data["open_quantity"] == state.open + state.closed


@pytest.mark.parametrize(
    ("exc", "expected_status", "expected_type", "expect_warning_class"),
    [
        (OrderNotFound("order 'ord-missing' does not exist"), 404, ERROR_TYPE_ORDER_NOT_FOUND, None),
        (NotFoundError("missing thing"), 404, ErrorType.NOT_FOUND, None),
        (ConflictError("conflict thing"), 409, ErrorType.CONFLICT, None),
        (RuleError("rule broken"), 422, ERROR_TYPE_POOL_RULE_REFUSED, None),
        (IndexUnavailable("stale index"), 503, ERROR_TYPE_POOL_INDEX_UNAVAILABLE, None),
        (AuctionUnavailable("secret-dsn-do-not-log"), 503, ERROR_TYPE_POOL_UNAVAILABLE, "AuctionUnavailable"),
        (
            psycopg.OperationalError("secret-dsn-do-not-log"),
            503,
            ERROR_TYPE_POOL_UNAVAILABLE,
            "OperationalError",
        ),
        (
            psycopg.InterfaceError("secret-dsn-do-not-log"),
            503,
            ERROR_TYPE_POOL_UNAVAILABLE,
            "InterfaceError",
        ),
        (
            ViewUnavailable("secret-dsn-do-not-log"),
            503,
            ERROR_TYPE_POOL_UNAVAILABLE,
            "ViewUnavailable",
        ),
        (
            psycopg_pool.PoolTimeout("secret-dsn-do-not-log"),
            503,
            ERROR_TYPE_POOL_UNAVAILABLE,
            "PoolTimeout",
        ),
        (
            psycopg_pool.PoolClosed("secret-dsn-do-not-log"),
            503,
            ERROR_TYPE_POOL_UNAVAILABLE,
            "PoolClosed",
        ),
        (
            psycopg_pool.TooManyRequests("secret-dsn-do-not-log"),
            503,
            ERROR_TYPE_POOL_UNAVAILABLE,
            "TooManyRequests",
        ),
        (
            AuctionPoolConnectionError("OperationalError"),
            503,
            ERROR_TYPE_POOL_UNAVAILABLE,
            "AuctionPoolConnectionError",
        ),
        (
            StoreUnavailable("secret-dsn-do-not-log"),
            503,
            ERROR_TYPE_POOL_UNAVAILABLE,
            "StoreUnavailable",
        ),
        (
            StoreConflict("secret-dsn-do-not-log"),
            503,
            ERROR_TYPE_POOL_UNAVAILABLE,
            "StoreConflict",
        ),
    ],
)
def test_error_mapping_and_unavailable_warning_log(
    exc: Exception,
    expected_status: int,
    expected_type: str,
    expect_warning_class: str | None,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    settings = _make_settings(
        auction_enabled=True,
        auction_database_url="host=127.0.0.1 port=1 dbname=auction user=u password=pw",
    )
    client = TestClient(create_app(settings, init_observability=False))

    class _RaisingDesk:
        def ready_orders(self, *, limit: int, after_order_id: str | None = None) -> tuple[Any, ...]:
            _ = (limit, after_order_id)
            raise exc

    monkeypatch.setattr(service_mod, "get_auction_service", lambda _s: _FakeService())
    monkeypatch.setattr(desk_mod, "desk_for", lambda _svc: _RaisingDesk())

    with caplog.at_level(logging.WARNING, logger="trusted_router.routes.internal.auction"):
        resp = client.post(
            "/internal/gateway/auction/orders/ready",
            headers=_headers(),
            json={"limit": 5},
        )
    _assert_typed_error(resp, expected_status, expected_type)
    if expect_warning_class is not None:
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        msg = warnings[0].getMessage()
        assert expect_warning_class in msg
        assert "secret-dsn-do-not-log" not in msg


def test_register_order_maps_order_outcome_unknown_to_503_service_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    settings = _make_settings(
        auction_enabled=True,
        auction_database_url="host=127.0.0.1 port=1 dbname=auction user=u password=pw",
    )
    client = TestClient(create_app(settings, init_observability=False))
    ws_id, api_key = _seed_workspace_and_key(
        user_id="u-unk-map", email="unk-map@example.com", ws_name="ws-unk-map"
    )
    marker = "secret-db-host-10.0.0.42-do-not-leak"
    expected_msg = (
        "The outcome of this registration is unknown. "
        "Replay it with the same order id and body, or ask the order's status."
    )

    # 1. Direct OrderOutcomeUnknown from desk maps to 503 service_unavailable without auction.unavailable warning.
    class _DirectUnknownDesk:
        def register_order(self, **kwargs: Any) -> RegisteredOrder:
            raise OrderOutcomeUnknown(kwargs["order_id"])

    monkeypatch.setattr(service_mod, "get_auction_service", lambda _s: _FakeService())
    monkeypatch.setattr(desk_mod, "desk_for", lambda _svc: _DirectUnknownDesk())

    body = {
        "order_id": "ord-unk-direct",
        "batch_id": "batch-unk-direct",
        "api_key_lookup_hash": api_key.lookup_hash,
        "grade": "advanced",
        "limit_bps": 10_000,
        "lifetime_seconds": 3600,
        "on_deadline": "spot",
        "requests": [[1000, 200]],
    }
    with caplog.at_level(logging.WARNING, logger="trusted_router.routes.internal.auction"):
        resp = client.post(
            "/internal/gateway/auction/orders/register",
            headers=_headers(),
            json=body,
        )
    _assert_not_final_refusal(resp)
    err = _assert_typed_error(resp, 503, ErrorType.SERVICE_UNAVAILABLE)
    assert err["type"] == "service_unavailable"
    assert err["message"] == expected_msg
    assert not [r for r in caplog.records if "auction.unavailable" in r.getMessage()]

    # 2. Real GatewayDesk failing during _record_registration maps to 503 service_unavailable and leaks no marker.
    placed = _sample_order(order_id="ord-unk-reg", owner=ws_id, status=OrderStatus.PENDING_NEW)

    class _PlaceOkBook:
        def get_order(self, _oid: str) -> Order | None:
            return None

        def place_order(self, **_kwargs: Any) -> Order:
            return placed

    class _FailingPool:
        def connection(self) -> Any:
            raise psycopg.OperationalError(marker)

    real_desk = GatewayDesk(
        book=_PlaceOkBook(),  # type: ignore[arg-type]
        pool=_FailingPool(),  # type: ignore[arg-type]
        apply_ledger=lambda _oid: None,
        index_level=lambda _g: 500_000_000,
        grades=("advanced",),
        fee_bps=550,
    )
    monkeypatch.setattr(desk_mod, "desk_for", lambda _svc: real_desk)

    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        resp_real = client.post(
            "/internal/gateway/auction/orders/register",
            headers=_headers(),
            json={**body, "order_id": "ord-unk-reg", "batch_id": "batch-unk-reg"},
        )
    _assert_not_final_refusal(resp_real)
    err_real = _assert_typed_error(resp_real, 503, ErrorType.SERVICE_UNAVAILABLE)
    assert err_real["type"] == "service_unavailable"
    assert err_real["message"] == expected_msg
    assert marker not in resp_real.text
    formatter = logging.Formatter()
    for record in caplog.records:
        assert marker not in formatter.format(record)
    unknown_records = [
        r for r in caplog.records if "auction_desk.register_outcome_unknown" in r.getMessage()
    ]
    assert len(unknown_records) == 1
    assert unknown_records[0].levelno == logging.ERROR
    assert unknown_records[0].exc_info is None
    assert (
        unknown_records[0].getMessage()
        == "auction_desk.register_outcome_unknown order_id=ord-unk-reg step=registration error_type=OperationalError"
    )


def test_key_and_workspace_store_transient_and_conflict_errors_map_to_503_pool_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    settings = _make_settings(
        auction_enabled=True,
        auction_database_url="host=127.0.0.1 port=1 dbname=auction user=u password=pw",
    )
    client = TestClient(create_app(settings, init_observability=False))
    _, api_key = _seed_workspace_and_key(
        user_id="u-store-away", email="store-away@example.com", ws_name="ws-store-away"
    )

    transient_cls = transient_store_error_types()[0]
    conflict_cls = conflict_store_error_types()[0]

    # 1. Key lookup failing on register, cancel, and status -> 503 pool_unavailable.
    key_routes = (
        (
            "/internal/gateway/auction/orders/register",
            {
                "order_id": "ord-away",
                "batch_id": "batch-away",
                "api_key_lookup_hash": api_key.lookup_hash,
                "grade": "advanced",
                "limit_bps": 10_000,
                "lifetime_seconds": 3600,
                "on_deadline": "spot",
                "requests": [[1000, 200]],
            },
        ),
        (
            "/internal/gateway/auction/orders/cancel",
            {"order_id": "ord-away", "api_key_lookup_hash": api_key.lookup_hash},
        ),
        (
            "/internal/gateway/auction/orders/status",
            {"order_id": "ord-away", "api_key_lookup_hash": api_key.lookup_hash},
        ),
    )

    for exc_cls in (transient_cls, conflict_cls):
        def _boom_key(self: InMemoryStore, lookup_hash: str, _cls: type[Exception] = exc_cls) -> Any:
            _ = (self, lookup_hash)
            raise _cls("secret-store-detail")

        monkeypatch.setattr(InMemoryStore, "get_key_by_lookup_hash", _boom_key)
        for path, body in key_routes:
            caplog.clear()
            with caplog.at_level(logging.WARNING, logger="trusted_router.routes.internal.auction"):
                resp = client.post(path, headers=_headers(), json=body)
            _assert_typed_error(resp, 503, ERROR_TYPE_POOL_UNAVAILABLE)
            warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
            assert len(warnings) == 1
            assert exc_cls.__name__ in warnings[0].getMessage()
            assert "secret-store-detail" not in warnings[0].getMessage()

    # 2. Workspace lookup failing on register -> 503 pool_unavailable.
    monkeypatch.undo()
    for exc_cls in (transient_cls, conflict_cls):
        def _boom_ws(self: InMemoryStore, workspace_id: str, _cls: type[Exception] = exc_cls) -> Any:
            _ = (self, workspace_id)
            raise _cls("secret-ws-store-detail")

        monkeypatch.setattr(InMemoryStore, "get_workspace", _boom_ws)
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="trusted_router.routes.internal.auction"):
            resp = client.post(
                key_routes[0][0],
                headers=_headers(),
                json=key_routes[0][1],
            )
        _assert_typed_error(resp, 503, ERROR_TYPE_POOL_UNAVAILABLE)
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert exc_cls.__name__ in warnings[0].getMessage()
        assert "secret-ws-store-detail" not in warnings[0].getMessage()


def test_overload_route_wires_overload_watch_announce_and_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _make_settings(
        auction_enabled=True,
        auction_database_url="host=127.0.0.1 port=1 dbname=auction user=u password=pw",
        auction_overload_reports=5,
        auction_overload_window_seconds=120,
        auction_overload_statuses="429,503,529",
    )
    client = TestClient(create_app(settings, init_observability=False))

    fake_book = _FakeBookWithIdentity()
    fake_pool = object()
    fake_service = _FakeService(book=fake_book, book_pool=fake_pool)
    monkeypatch.setattr(service_mod, "get_auction_service", lambda _s: fake_service)

    init_calls: list[dict[str, Any]] = []
    report_calls: list[dict[str, Any]] = []
    announce_offer_calls: list[tuple[str, Any]] = []
    email_calls: list[tuple[Any, Any, Any, Any, Any]] = []
    next_result: list[Any] = [OverloadOutcome(offer_id="off-1", offer_paused=False)]

    class _FakeOverloadWatch:
        def __init__(
            self,
            *,
            book: Any,
            pool: Any,
            threshold: int,
            window_seconds: int,
            counted_statuses: frozenset[int],
            timed: bool,
        ) -> None:
            init_calls.append(
                {
                    "book": book,
                    "pool": pool,
                    "threshold": threshold,
                    "window_seconds": window_seconds,
                    "counted_statuses": counted_statuses,
                    "timed": timed,
                }
            )

        def report(
            self,
            *,
            grant_id: str,
            gateway_id: str,
            status_code: int,
            detail: str = "",
            announce: Any = None,
        ) -> OverloadOutcome:
            report_calls.append(
                {
                    "grant_id": grant_id,
                    "gateway_id": gateway_id,
                    "status_code": status_code,
                    "detail": detail,
                    "announce": announce,
                }
            )
            item = next_result.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        def announce_offer(self, offer_id: str, announce: Any) -> bool:
            announce_offer_calls.append((offer_id, announce))
            return True

    sentinel_outcome = overload_mod.AnnounceOutcome(recipients=1, sent=1, outstanding=0)

    def _fake_email(
        cfg: Any, pause: Any, offer: Any, progress: Any, *, store: Any
    ) -> overload_mod.AnnounceOutcome:
        email_calls.append((cfg, pause, offer, progress, store))
        return sentinel_outcome

    monkeypatch.setattr(overload_mod, "email_delivery_available", lambda _s: True)
    monkeypatch.setattr(overload_mod, "OverloadWatch", _FakeOverloadWatch)
    monkeypatch.setattr(overload_mod, "email_overload_pause", _fake_email)

    resp1 = client.post(
        "/internal/gateway/auction/grants/overload",
        headers=_headers(),
        json={
            "grant_id": "grant-ov-1",
            "gateway_id": "pool:b-ov",
            "status_code": 529,
            "detail": "capacity saturated",
        },
    )
    assert resp1.status_code == 200, resp1.text
    assert resp1.json() == {"data": {"offer_paused": False}}
    assert init_calls[-1] == {
        "book": fake_book,
        "pool": fake_pool,
        "threshold": 5,
        "window_seconds": 120,
        "counted_statuses": frozenset({429, 503, 529}),
        "timed": True,
    }
    assert report_calls[-1]["grant_id"] == "grant-ov-1"
    assert report_calls[-1]["gateway_id"] == "pool:b-ov"
    assert report_calls[-1]["status_code"] == 529
    assert report_calls[-1]["detail"] == "capacity saturated"
    assert report_calls[-1]["announce"] is None
    assert announce_offer_calls == []

    next_result.append(OverloadOutcome(offer_id="off-1", offer_paused=True))
    resp2 = client.post(
        "/internal/gateway/auction/grants/overload",
        headers=_headers(),
        json={"grant_id": "grant-ov-1", "gateway_id": "pool:b-ov", "status_code": 503},
    )
    assert resp2.status_code == 200, resp2.text
    assert resp2.json() == {"data": {"offer_paused": True}}
    assert report_calls[-1]["detail"] == ""
    assert report_calls[-1]["announce"] is None
    assert len(announce_offer_calls) == 1
    assert announce_offer_calls[0][0] == "off-1"
    announce = announce_offer_calls[0][1]
    assert callable(announce)
    sentinel_pause = object()
    sentinel_offer = object()
    sentinel_progress = object()
    assert announce(sentinel_pause, sentinel_offer, sentinel_progress) == sentinel_outcome
    assert email_calls == [(settings, sentinel_pause, sentinel_offer, sentinel_progress, STORE)]

    # Explicit JSON null for detail behaves identically to an absent detail field.
    next_result.append(OverloadOutcome(offer_id="off-1", offer_paused=True))
    resp2_null = client.post(
        "/internal/gateway/auction/grants/overload",
        headers=_headers(),
        json={
            "grant_id": "grant-ov-1",
            "gateway_id": "pool:b-ov",
            "status_code": 503,
            "detail": None,
        },
    )
    assert resp2_null.status_code == 200, resp2_null.text
    assert resp2_null.json() == resp2.json()
    assert report_calls[-1]["detail"] == ""
    assert len(announce_offer_calls) == 2

    next_result.append(NotFoundError("grant 'grant-missing' does not exist"))
    resp3 = client.post(
        "/internal/gateway/auction/grants/overload",
        headers=_headers(),
        json={"grant_id": "grant-missing", "gateway_id": "pool:b-ov", "status_code": 503},
    )
    _assert_typed_error(resp3, 404, ErrorType.NOT_FOUND)
    assert len(announce_offer_calls) == 2


def test_overload_route_registers_announce_background_task_only_when_paused_and_after_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _make_settings(
        auction_enabled=True,
        auction_database_url="host=127.0.0.1 port=1 dbname=auction user=u password=pw",
    )
    client = TestClient(create_app(settings, init_observability=False))
    events: list[str] = []
    next_paused = [False]

    class _TrackedOutcome:
        def __init__(self, offer_id: str, paused: bool) -> None:
            self.offer_id = offer_id
            self._paused = paused

        @property
        def offer_paused(self) -> bool:
            events.append("build_response")
            return self._paused

    class _FakeWatch:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def report(self, **_kwargs: Any) -> _TrackedOutcome:
            events.append("watch.report")
            return _TrackedOutcome("off-bg-1", next_paused[0])

    def _spy_announce_pause(cfg: Settings, svc: Any, offer_id: str) -> None:
        _ = (cfg, svc)
        events.append(f"announce_pause:{offer_id}")

    orig_add_task = BackgroundTasks.add_task

    def _spy_add_task(self: BackgroundTasks, func: Any, *args: Any, **kwargs: Any) -> None:
        assert func is _spy_announce_pause
        events.append("add_task")
        orig_add_task(self, func, *args, **kwargs)

    monkeypatch.setattr(service_mod, "get_auction_service", lambda _s: _FakeService())
    monkeypatch.setattr(overload_mod, "OverloadWatch", _FakeWatch)
    monkeypatch.setattr(auction_routes_mod, "_announce_pause", _spy_announce_pause)
    monkeypatch.setattr(BackgroundTasks, "add_task", _spy_add_task)

    # Not paused: no background task is registered or run.
    r_live = client.post(
        "/internal/gateway/auction/grants/overload",
        headers=_headers(),
        json={"grant_id": "grant-bg-1", "gateway_id": "pool:bg", "status_code": 503},
    )
    assert r_live.status_code == 200, r_live.text
    assert r_live.json() == {"data": {"offer_paused": False}}
    assert events == ["watch.report", "build_response"]

    # Paused: background task is registered and runs after the answer is built.
    events.clear()
    next_paused[0] = True
    r_paused = client.post(
        "/internal/gateway/auction/grants/overload",
        headers=_headers(),
        json={"grant_id": "grant-bg-1", "gateway_id": "pool:bg", "status_code": 503},
    )
    assert r_paused.status_code == 200, r_paused.text
    assert r_paused.json() == {"data": {"offer_paused": True}}
    assert events == [
        "watch.report",
        "build_response",
        "add_task",
        "announce_pause:off-bg-1",
    ]


def test_the_routes_send_no_pause_email_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TR_AUCTION_PAUSE_EMAILS")
    settings = _make_settings(
        auction_enabled=True,
        auction_database_url="host=127.0.0.1 port=1 dbname=auction user=u password=pw",
    )
    client = TestClient(create_app(settings, init_observability=False))
    tasks: list[Any] = []

    class _Paused:
        offer_id = "off-bg-1"
        offer_paused = True

    class _FakeWatch:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def report(self, **_kwargs: Any) -> _Paused:
            return _Paused()

    class _ReadyDesk:
        def ready_orders(self, **_kwargs: Any) -> tuple[Any, ...]:
            return ()

    monkeypatch.setattr(service_mod, "get_auction_service", lambda _s: _FakeService())
    monkeypatch.setattr(overload_mod, "OverloadWatch", _FakeWatch)
    monkeypatch.setattr(desk_mod, "desk_for", lambda _svc: _ReadyDesk())
    monkeypatch.setattr(
        BackgroundTasks, "add_task", lambda self, func, *args, **kwargs: tasks.append(func)
    )

    paused = client.post(
        "/internal/gateway/auction/grants/overload",
        headers=_headers(),
        json={"grant_id": "grant-bg-1", "gateway_id": "pool:bg", "status_code": 503},
    )
    ready = client.post(
        "/internal/gateway/auction/orders/ready", headers=_headers(), json={"limit": 10}
    )

    assert (paused.status_code, paused.json()) == (200, {"data": {"offer_paused": True}})
    assert (ready.status_code, ready.json()) == (200, {"data": {"orders": []}})
    assert tasks == []


def test_overload_route_announce_pause_exception_keeps_answer_and_hides_exception_text(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    settings = _make_settings(
        auction_enabled=True,
        auction_database_url="host=127.0.0.1 port=1 dbname=auction user=u password=pw",
    )
    client = TestClient(create_app(settings, init_observability=False))
    recipient_addr = "ops-secret@provider.example"
    secret_token = "sk-do-not-log-123"  # noqa: S105

    class _ExplodingAnnounceWatch:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def report(self, **_kwargs: Any) -> OverloadOutcome:
            return OverloadOutcome(offer_id="off-boom", offer_paused=True)

        def announce_offer(self, offer_id: str, announce: Any) -> bool:
            _ = (offer_id, announce)
            raise RuntimeError(f"smtp boom for {recipient_addr} using {secret_token}")

    monkeypatch.setattr(service_mod, "get_auction_service", lambda _s: _FakeService())
    monkeypatch.setattr(overload_mod, "email_delivery_available", lambda _s: True)
    monkeypatch.setattr(overload_mod, "OverloadWatch", _ExplodingAnnounceWatch)

    with caplog.at_level(logging.DEBUG, logger="trusted_router.routes.internal.auction"):
        resp = client.post(
            "/internal/gateway/auction/grants/overload",
            headers=_headers(),
            json={"grant_id": "grant-boom", "gateway_id": "pool:boom", "status_code": 503},
        )

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"data": {"offer_paused": True}}
    error_records = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(error_records) == 1
    assert error_records[0].exc_info is None
    assert error_records[0].getMessage() == "auction.announce_failed error_type=RuntimeError"
    formatter = logging.Formatter()
    for record in caplog.records:
        rendered = formatter.format(record)
        assert recipient_addr not in rendered
        assert secret_token not in rendered


def test_announce_unsent_pauses_rate_limit_and_swallows_errors(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    settings = _make_settings(
        auction_enabled=True,
        auction_database_url="host=127.0.0.1 port=1 dbname=auction user=u password=pw",
    )
    fake_service: Any = SimpleNamespace(
        book=object(),
        book_pool=object(),
        open=lambda: None,
        fence=SimpleNamespace(require_verified=lambda: None, paused=lambda: False),
    )
    clock = [10.0]
    sweep_calls: list[Any] = []
    should_raise = [False]

    class _FakeWatch:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def announce_unsent(self, announce: Any, *, limit: int = 20) -> int:
            _ = limit
            sweep_calls.append(announce)
            if should_raise[0]:
                raise RuntimeError("transient sweep boom")
            return 0

    monkeypatch.setattr(auction_routes_mod.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(overload_mod, "email_delivery_available", lambda _s: True)
    monkeypatch.setattr(overload_mod, "OverloadWatch", _FakeWatch)

    _reset_announce_sweep_for_tests()
    # First call of process runs even when monotonic < 60.
    _announce_unsent_pauses(settings, fake_service)
    assert len(sweep_calls) == 1

    # Within 60 seconds -> skipped.
    clock[0] = 69.9
    _announce_unsent_pauses(settings, fake_service)
    assert len(sweep_calls) == 1

    # At 60 seconds -> runs again.
    clock[0] = 70.0
    _announce_unsent_pauses(settings, fake_service)
    assert len(sweep_calls) == 2

    # Exception from announce_unsent is logged and swallowed.
    should_raise[0] = True
    clock[0] = 130.0
    with caplog.at_level(logging.ERROR, logger="trusted_router.routes.internal.auction"):
        _announce_unsent_pauses(settings, fake_service)
    assert len(sweep_calls) == 3
    error_records = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(error_records) == 1
    assert "auction.announce_sweep_failed" in error_records[0].getMessage()

    # Reset allows immediate retry even without advancing clock.
    should_raise[0] = False
    _reset_announce_sweep_for_tests()
    _announce_unsent_pauses(settings, fake_service)
    assert len(sweep_calls) == 4


@pytest.mark.parametrize(
    ("exc", "expected_level", "expected_message"),
    [
        (
            RuntimeError("sweep database hiccup"),
            logging.ERROR,
            "auction.announce_sweep_failed error_type=RuntimeError",
        ),
        (
            psycopg.errors.AdminShutdown(
                "terminating connection due to administrator command"
            ),
            logging.WARNING,
            "auction.announce_sweep_retry error_type=AdminShutdown",
        ),
        (
            psycopg.OperationalError("connection failed"),
            logging.ERROR,
            "auction.announce_sweep_failed error_type=OperationalError",
        ),
        (
            psycopg.errors.QueryCanceled("canceling statement due to statement timeout"),
            logging.ERROR,
            "auction.announce_sweep_failed error_type=QueryCanceled",
        ),
    ],
)
def test_orders_ready_answers_200_with_same_body_when_announce_sweep_raises(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    exc: Exception,
    expected_level: int,
    expected_message: str,
) -> None:
    settings = _make_settings(
        auction_enabled=True,
        auction_database_url="host=127.0.0.1 port=1 dbname=auction user=u password=pw",
    )
    client = TestClient(create_app(settings, init_observability=False))
    now = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    ready_item = ReadyOrder(
        order_id="ord-ready-1",
        batch_id="batch-ready-1",
        grade="advanced",
        offered_grants=2,
        offered_quantity=5,
        oldest_offered_at=now,
    )

    class _ReadyDesk:
        def ready_orders(
            self, *, limit: int, after_order_id: str | None = None
        ) -> tuple[ReadyOrder, ...]:
            _ = (limit, after_order_id)
            return (ready_item,)

    class _BoomWatch:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def announce_unsent(self, announce: Any, *, limit: int = 20) -> int:
            _ = (announce, limit)
            raise exc

    monkeypatch.setattr(
        service_mod,
        "get_auction_service",
        lambda _s: _FakeService(),
    )
    monkeypatch.setattr(desk_mod, "desk_for", lambda _svc: _ReadyDesk())
    monkeypatch.setattr(overload_mod, "email_delivery_available", lambda _s: True)
    monkeypatch.setattr(overload_mod, "OverloadWatch", _BoomWatch)
    _reset_announce_sweep_for_tests()

    with caplog.at_level(logging.WARNING, logger="trusted_router.routes.internal.auction"):
        resp = client.post(
            "/internal/gateway/auction/orders/ready",
            headers=_headers(),
            json={"limit": 10},
        )
    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "data": {
            "orders": [
                {
                    "order_id": "ord-ready-1",
                    "batch_id": "batch-ready-1",
                    "grade": "advanced",
                    "offered_grants": 2,
                    "offered_quantity": 5,
                }
            ]
        }
    }
    records = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(records) == 1
    assert records[0].levelno == expected_level
    assert records[0].exc_info is None
    assert records[0].getMessage() == expected_message

    def _raise_on_availability(_s: Any) -> bool:
        raise exc

    caplog.clear()
    fake_service: Any = _FakeService()
    monkeypatch.setattr(overload_mod, "email_delivery_available", _raise_on_availability)
    with caplog.at_level(logging.WARNING, logger="trusted_router.routes.internal.auction"):
        _announce_unsent_pauses(settings, fake_service)
    first_records = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert [(r.levelno, r.exc_info, r.getMessage()) for r in first_records] == [
        (expected_level, None, expected_message)
    ]


def test_orders_ready_logs_interrupted_error_and_retry_warning_when_owed_claim_drops_connection(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    settings = _make_settings(
        auction_enabled=True,
        auction_database_url="host=127.0.0.1 port=1 dbname=auction user=u password=pw",
    )
    client = TestClient(create_app(settings, init_observability=False))
    now = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    ready_item = ReadyOrder(
        order_id="ord-ready-1",
        batch_id="batch-ready-1",
        grade="advanced",
        offered_grants=2,
        offered_quantity=5,
        oldest_offered_at=now,
    )

    class _ReadyDesk:
        def ready_orders(
            self, *, limit: int, after_order_id: str | None = None
        ) -> tuple[ReadyOrder, ...]:
            _ = (limit, after_order_id)
            return (ready_item,)

    class _DueThenDropCursor:
        def fetchall(self) -> list[tuple[str, int, None]]:
            return [("off-owed-1", 1, None)]

    class _DueThenDropConn:
        def execute(self, sql: str, _params: Any = None) -> _DueThenDropCursor:
            if "RETURNING pause_id" in sql:
                raise psycopg.errors.AdminShutdown(
                    "terminating connection due to administrator command"
                )
            return _DueThenDropCursor()

        @contextmanager
        def transaction(self) -> Iterator[None]:
            yield

    class _DueThenDropPool:
        @contextmanager
        def connection(self) -> Iterator[_DueThenDropConn]:
            yield _DueThenDropConn()

    class _PausedBook(_FakeBookWithIdentity):
        def get_offer(self, offer_id: str) -> Any:
            if offer_id != "off-owed-1":
                return None
            return SimpleNamespace(
                status=OfferStatus.PAUSED,
                paused_for=OFFER_PAUSED_FOR_ERRORS,
            )

    fake_service = _FakeService(book=_PausedBook(), book_pool=_DueThenDropPool())
    monkeypatch.setattr(service_mod, "get_auction_service", lambda _s: fake_service)
    monkeypatch.setattr(desk_mod, "desk_for", lambda _svc: _ReadyDesk())
    monkeypatch.setattr(overload_mod, "email_delivery_available", lambda _s: True)
    _reset_announce_sweep_for_tests()

    with (
        caplog.at_level(logging.WARNING, logger="trusted_router.token_auction.overload"),
        caplog.at_level(logging.WARNING, logger="trusted_router.routes.internal.auction"),
    ):
        resp = client.post(
            "/internal/gateway/auction/orders/ready",
            headers=_headers(),
            json={"limit": 10},
        )
    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "data": {
            "orders": [
                {
                    "order_id": "ord-ready-1",
                    "batch_id": "batch-ready-1",
                    "grade": "advanced",
                    "offered_grants": 2,
                    "offered_quantity": 5,
                }
            ]
        }
    }
    records = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert [(r.name, r.levelno, r.exc_info, r.getMessage()) for r in records] == [
        (
            "trusted_router.token_auction.overload",
            logging.ERROR,
            None,
            "auction_overload.announce_interrupted pauses=1 error_type=AdminShutdown",
        ),
        (
            "trusted_router.routes.internal.auction",
            logging.WARNING,
            None,
            "auction.announce_sweep_retry error_type=AdminShutdown",
        ),
    ]


def test_route_announce_helpers_do_nothing_when_email_delivery_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Default test settings have no SES credentials, so real email_delivery_available is False.
    settings = _make_settings(
        auction_enabled=True,
        auction_database_url="host=127.0.0.1 port=1 dbname=auction user=u password=pw",
    )
    assert overload_mod.email_delivery_available(settings) is False
    client = TestClient(create_app(settings, init_observability=False))

    class _ForbidPool:
        def connection(self) -> Any:
            raise AssertionError("pool must not be touched when email delivery is unavailable")

    class _ReportOnlyWatch:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def report(self, **_kwargs: Any) -> OverloadOutcome:
            return OverloadOutcome(offer_id="off-no-mail", offer_paused=True)

        def announce_offer(self, offer_id: str, announce: Any) -> bool:
            _ = (offer_id, announce)
            raise AssertionError("announce_offer must not run when email delivery is unavailable")

        def announce_unsent(
            self, announce: Any, *, limit: int = 20, budget_seconds: float | None = None
        ) -> int:
            _ = (announce, limit, budget_seconds)
            raise AssertionError("announce_unsent must not run when email delivery is unavailable")

    class _EmptyReadyDesk:
        def ready_orders(
            self, *, limit: int, after_order_id: str | None = None
        ) -> tuple[ReadyOrder, ...]:
            _ = (limit, after_order_id)
            return ()

    fake_service = _FakeService(book=_FakeBookWithIdentity(), book_pool=_ForbidPool())
    monkeypatch.setattr(service_mod, "get_auction_service", lambda _s: fake_service)
    monkeypatch.setattr(desk_mod, "desk_for", lambda _svc: _EmptyReadyDesk())
    monkeypatch.setattr(overload_mod, "OverloadWatch", _ReportOnlyWatch)

    # Direct calls to both route helpers return at once without claiming or writing.
    _reset_announce_sweep_for_tests()
    auction_routes_mod._announce_pause(settings, fake_service, "off-no-mail")  # type: ignore[arg-type]
    _announce_unsent_pauses(settings, fake_service)  # type: ignore[arg-type]
    assert auction_routes_mod._LAST_ANNOUNCE_SWEEP == float("-inf")

    # Both routes still answer 200 and run nothing that claims.
    ov_resp = client.post(
        "/internal/gateway/auction/grants/overload",
        headers=_headers(),
        json={"grant_id": "grant-nm", "gateway_id": "pool:nm", "status_code": 503},
    )
    assert ov_resp.status_code == 200, ov_resp.text
    assert ov_resp.json() == {"data": {"offer_paused": True}}

    ready_resp = client.post(
        "/internal/gateway/auction/orders/ready",
        headers=_headers(),
        json={"limit": 10},
    )
    assert ready_resp.status_code == 200, ready_resp.text
    assert ready_resp.json() == {"data": {"orders": []}}
    assert auction_routes_mod._LAST_ANNOUNCE_SWEEP == float("-inf")


def test_orders_ready_registers_announce_as_background_task_after_building_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _make_settings(
        auction_enabled=True,
        auction_database_url="host=127.0.0.1 port=1 dbname=auction user=u password=pw",
    )
    client = TestClient(create_app(settings, init_observability=False))
    events: list[str] = []

    class _TrackedReadyItem:
        order_id = "ord-bg-1"
        batch_id = "batch-bg-1"
        grade = "advanced"
        offered_grants = 1

        @property
        def offered_quantity(self) -> int:
            events.append("build_response")
            return 3

    class _ReadyDesk:
        def ready_orders(
            self, *, limit: int, after_order_id: str | None = None
        ) -> tuple[Any, ...]:
            _ = (limit, after_order_id)
            events.append("desk.ready_orders")
            return (_TrackedReadyItem(),)

    def _spy_announce(cfg: Settings, svc: Any) -> None:
        _ = (cfg, svc)
        events.append("announce_unsent_pauses")

    orig_add_task = BackgroundTasks.add_task

    def _spy_add_task(self: BackgroundTasks, func: Any, *args: Any, **kwargs: Any) -> None:
        assert func is _spy_announce
        events.append("add_task")
        orig_add_task(self, func, *args, **kwargs)

    monkeypatch.setattr(service_mod, "get_auction_service", lambda _s: _FakeService())
    monkeypatch.setattr(desk_mod, "desk_for", lambda _svc: _ReadyDesk())
    monkeypatch.setattr(auction_routes_mod, "_announce_unsent_pauses", _spy_announce)
    monkeypatch.setattr(BackgroundTasks, "add_task", _spy_add_task)

    resp = client.post(
        "/internal/gateway/auction/orders/ready",
        headers=_headers(),
        json={"limit": 10},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "data": {
            "orders": [
                {
                    "order_id": "ord-bg-1",
                    "batch_id": "batch-bg-1",
                    "grade": "advanced",
                    "offered_grants": 1,
                    "offered_quantity": 3,
                }
            ]
        }
    }
    assert events == [
        "desk.ready_orders",
        "add_task",
        "build_response",
        "announce_unsent_pauses",
    ]


def test_immediate_ledger_apply_failure_does_not_change_cancel_or_settle_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _make_settings(
        auction_enabled=True,
        auction_database_url="host=127.0.0.1 port=1 dbname=auction user=u password=pw",
    )
    client = TestClient(create_app(settings, init_observability=False))
    ws_id, api_key = _seed_workspace_and_key(
        user_id="u-apply-fail", email="apply-fail@example.com", ws_name="ws-apply-fail"
    )
    now = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    active_order = _sample_order(
        order_id="ord-af", owner=ws_id, status=OrderStatus.NEW, api_key_hash=api_key.hash
    )
    canceled_order = _sample_order(
        order_id="ord-af", owner=ws_id, status=OrderStatus.CANCELED, api_key_hash=api_key.hash
    )
    claimed_grant = Grant(
        grant_id="grant-af",
        clear_id=1,
        grade="advanced",
        order_id="ord-af",
        buyer=ws_id,
        offer_id="off-af",
        seller="ws-seller-af",
        quantity=1,
        price=50_000_000,
        status=GrantStatus.CLAIMED,
        claimed_by="pool:af",
        lease_expires_at=now + timedelta(minutes=5),
        delivered_quantity=0,
        weighted_tokens=0,
        charged_microdollars=0,
        created_at=now,
        updated_at=now,
    )
    settled_grant = Grant(
        grant_id="grant-af",
        clear_id=1,
        grade="advanced",
        order_id="ord-af",
        buyer=ws_id,
        offer_id="off-af",
        seller="ws-seller-af",
        quantity=1,
        price=50_000_000,
        status=GrantStatus.SETTLED,
        claimed_by="pool:af",
        lease_expires_at=None,
        delivered_quantity=1,
        weighted_tokens=10_000,
        charged_microdollars=500,
        created_at=now,
        updated_at=now,
    )

    class _FakeBook:
        def get_order(self, order_id: str) -> Order | None:
            return active_order if order_id == "ord-af" else None

        def cancel_order(self, order_id: str) -> Order:
            assert order_id == "ord-af"
            return canceled_order

        def get_grant(self, grant_id: str) -> Grant | None:
            return claimed_grant if grant_id == "grant-af" else None

        def settle_grant(
            self,
            grant_id: str,
            gateway_id: str,
            *,
            delivered_quantity: int,
            input_tokens: int,
            output_tokens: int,
            cached_tokens: int = 0,
            fee_bps: int,
            on_settled: Any = None,
        ) -> Grant:
            _ = (grant_id, gateway_id, delivered_quantity, input_tokens, output_tokens, cached_tokens, fee_bps)
            if on_settled is not None:
                on_settled(object(), settled_grant)
            return settled_grant

    class _NoopUsageWriter:
        def remember_in(
            self,
            conn: Any,
            grant_id: str,
            *,
            input_tokens: int,
            output_tokens: int,
            cached_tokens: int = 0,
        ) -> None:
            _ = (conn, grant_id, input_tokens, output_tokens, cached_tokens)

    apply_calls: list[str] = []

    def _exploding_apply(order_id: str) -> object:
        apply_calls.append(order_id)
        raise RuntimeError("immediate ledger apply boom")

    real_desk = GatewayDesk(
        book=_FakeBook(),  # type: ignore[arg-type]
        pool=None,  # type: ignore[arg-type]
        apply_ledger=_exploding_apply,
        index_level=lambda _g: 500_000_000,
        grades=("advanced",),
        fee_bps=550,
        usage_log=_NoopUsageWriter(),
    )
    monkeypatch.setattr(service_mod, "get_auction_service", lambda _s: _FakeService())
    monkeypatch.setattr(desk_mod, "desk_for", lambda _svc: real_desk)

    cancel_resp = client.post(
        "/internal/gateway/auction/orders/cancel",
        headers=_headers(),
        json={"order_id": "ord-af", "api_key_lookup_hash": api_key.lookup_hash},
    )
    assert cancel_resp.status_code == 200, cancel_resp.text
    assert cancel_resp.json() == {"data": {"order_id": "ord-af", "status": "canceled"}}
    assert apply_calls == ["ord-af"]

    settle_resp = client.post(
        "/internal/gateway/auction/grants/settle",
        headers=_headers(),
        json={
            "grant_id": "grant-af",
            "gateway_id": "pool:af",
            "delivered_quantity": 1,
            "input_tokens": 1_000,
            "output_tokens": 0,
            "cached_tokens": 0,
        },
    )
    assert settle_resp.status_code == 200, settle_resp.text
    expected_fee = (500 * 550) // 10_000
    assert settle_resp.json() == {
        "data": {
            "grant_id": "grant-af",
            "status": "settled",
            "charged_microdollars": 500,
            "provider_microdollars": 500 - expected_fee,
            "fee_microdollars": expected_fee,
        }
    }
    assert apply_calls == ["ord-af", "ord-af"]


def test_book_identity_check_maps_missing_row_caches_success_and_does_not_keep_service_alive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _make_settings(
        auction_enabled=True,
        auction_database_url="host=127.0.0.1 port=1 dbname=auction user=u password=pw",
    )
    client = TestClient(create_app(settings, init_observability=False))

    class _CountingBook:
        def __init__(self) -> None:
            self.calls = 0
            self.missing = True

        def book_id(self) -> str:
            self.calls += 1
            if self.missing:
                raise NotFoundError("auction_book_identity row is missing")
            return "0123456789ab"

    class _EmptyReadyDesk:
        def ready_orders(
            self, *, limit: int, after_order_id: str | None = None
        ) -> tuple[ReadyOrder, ...]:
            _ = (limit, after_order_id)
            return ()

    book = _CountingBook()
    fake_service: _FakeService | None = _FakeService(book=book)
    service_ref = weakref.ref(fake_service)
    current_service: list[Any] = [fake_service]

    monkeypatch.setattr(service_mod, "get_auction_service", lambda _s: current_service[0])
    monkeypatch.setattr(desk_mod, "desk_for", lambda _svc: _EmptyReadyDesk())
    monkeypatch.setattr(auction_routes_mod, "_announce_unsent_pauses", lambda _s, _svc: None)

    # Missing identity row -> 503 pool_unavailable, not cached.
    r_missing = client.post(
        "/internal/gateway/auction/orders/ready",
        headers=_headers(),
        json={"limit": 10},
    )
    _assert_typed_error(r_missing, 503, ERROR_TYPE_POOL_UNAVAILABLE)
    assert book.calls == 1

    # Once the identity row exists -> 200, and a second call does not read book_id() again.
    book.missing = False
    r_ok_1 = client.post(
        "/internal/gateway/auction/orders/ready",
        headers=_headers(),
        json={"limit": 10},
    )
    assert r_ok_1.status_code == 200, r_ok_1.text
    assert book.calls == 2

    r_ok_2 = client.post(
        "/internal/gateway/auction/orders/ready",
        headers=_headers(),
        json={"limit": 10},
    )
    assert r_ok_2.status_code == 200, r_ok_2.text
    assert book.calls == 2

    # Resetting the cache causes the next call to check book_id() again.
    _reset_book_identity_cache_for_tests()
    r_ok_3 = client.post(
        "/internal/gateway/auction/orders/ready",
        headers=_headers(),
        json={"limit": 10},
    )
    assert r_ok_3.status_code == 200, r_ok_3.text
    assert book.calls == 3

    # Cache does not keep the service alive once callers drop their references.
    current_service.clear()
    fake_service = None
    gc.collect()
    assert service_ref() is None


def test_order_status_and_cancel_order_not_found_contract_through_app(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert ERROR_TYPE_ORDER_NOT_FOUND == "order_not_found"
    settings = _make_settings(
        auction_enabled=True,
        auction_database_url="host=127.0.0.1 port=1 dbname=auction user=u password=pw",
    )
    client = TestClient(create_app(settings, init_observability=False))
    disabled = TestClient(
        create_app(
            _make_settings(auction_enabled=False),
            configure_store_arg=False,
            init_observability=False,
        )
    )

    ws_a, key_a = _seed_workspace_and_key(
        user_id="u-onf-a", email="onf-a@example.com", ws_name="ws-onf-a"
    )
    _, key_a_other = STORE.create_api_key(
        workspace_id=ws_a, name="k-onf-a-other", creator_user_id="u-onf-a"
    )
    _, key_b = _seed_workspace_and_key(
        user_id="u-onf-b", email="onf-b@example.com", ws_name="ws-onf-b"
    )

    now = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    stored: dict[str, Order] = {}
    registered: set[str] = set()

    class _FakeCursor:
        def __init__(self, row: tuple[str] | None) -> None:
            self._row = row

        def fetchone(self) -> tuple[str] | None:
            return self._row

    class _FakeConn:
        @contextmanager
        def transaction(self) -> Iterator[None]:
            yield

        def execute(self, _sql_text: str, params: list[Any]) -> _FakeCursor:
            oid = str(params[0])
            if oid in registered:
                return _FakeCursor(None)
            registered.add(oid)
            return _FakeCursor((oid,))

    class _FakeRegPool:
        @contextmanager
        def connection(self) -> Iterator[_FakeConn]:
            yield _FakeConn()

    class _InMemoryBook:
        def __init__(self) -> None:
            self.get_order_error: Exception | None = None
            self.cancel_error: Exception | None = None

        def get_order(self, order_id: str) -> Order | None:
            if self.get_order_error is not None:
                raise self.get_order_error
            return stored.get(order_id)

        def place_order(self, **kwargs: Any) -> Order:
            oid = kwargs["order_id"]
            if oid in stored:
                return stored[oid]
            order = Order(
                order_id=oid,
                grade=kwargs["grade"],
                owner=kwargs["owner"],
                batch_id=kwargs["batch_id"],
                api_key_hash=kwargs["api_key_hash"],
                state=OrderState(
                    OrderStatus.NEW, kwargs["quantity"], kwargs["quantity"], 0, 0
                ),
                limit_price=kwargs["limit_price"],
                limit_bps=kwargs["limit_bps"],
                deadline=now + timedelta(seconds=kwargs["lifetime_seconds"]),
                on_deadline=kwargs["on_deadline"],
                hold_microdollars=kwargs["hold_microdollars"],
                charged_microdollars=0,
                sequence=1,
                created_at=now,
                updated_at=now,
            )
            stored[oid] = order
            return order

        def cancel_order(self, order_id: str) -> Order:
            if self.cancel_error is not None:
                raise self.cancel_error
            existing = stored.get(order_id)
            if existing is None:
                raise NotFoundError(f"order {order_id!r} does not exist")
            canceled = Order(
                order_id=existing.order_id,
                grade=existing.grade,
                owner=existing.owner,
                batch_id=existing.batch_id,
                api_key_hash=existing.api_key_hash,
                state=existing.state.canceled(),
                limit_price=existing.limit_price,
                limit_bps=existing.limit_bps,
                deadline=existing.deadline,
                on_deadline=existing.on_deadline,
                hold_microdollars=existing.hold_microdollars,
                charged_microdollars=existing.charged_microdollars,
                sequence=existing.sequence,
                created_at=existing.created_at,
                updated_at=existing.updated_at,
            )
            stored[order_id] = canceled
            return canceled

        def renew_lease(
            self, grant_id: str, gateway_id: str, *, lease_seconds: int = 300
        ) -> Grant:
            _ = (gateway_id, lease_seconds)
            raise NotFoundError(f"grant {grant_id!r} does not exist")

        def get_grant(self, grant_id: str) -> Grant | None:
            _ = grant_id
            return None

    class _MissingGrantWatch:
        def report(self, *, grant_id: str, **_kwargs: Any) -> Any:
            raise NotFoundError(f"grant {grant_id!r} does not exist")

    book = _InMemoryBook()
    desk = GatewayDesk(
        book=book,  # type: ignore[arg-type]
        pool=_FakeRegPool(),  # type: ignore[arg-type]
        apply_ledger=lambda _oid: None,
        index_level=lambda _g: 500_000_000,
        grades=("advanced",),
        fee_bps=550,
    )
    monkeypatch.setattr(service_mod, "get_auction_service", lambda _s: _FakeService())
    monkeypatch.setattr(desk_mod, "desk_for", lambda _svc: desk)
    monkeypatch.setattr(
        auction_routes_mod, "_overload_watch", lambda _s, _svc: _MissingGrantWatch()
    )

    reg_resp = client.post(
        "/internal/gateway/auction/orders/register",
        headers=_headers(),
        json={
            "order_id": "ord-onf-owned",
            "batch_id": "batch-onf-owned",
            "api_key_lookup_hash": key_a.lookup_hash,
            "grade": "advanced",
            "limit_bps": 10_000,
            "lifetime_seconds": 3600,
            "on_deadline": "spot",
            "requests": [[1000, 200]],
        },
    )
    assert reg_resp.status_code == 200, reg_resp.text
    assert stored["ord-onf-owned"].owner == ws_a

    transient_cls = transient_store_error_types()[0]

    for route in (
        "/internal/gateway/auction/orders/status",
        "/internal/gateway/auction/orders/cancel",
    ):
        # Positive case 1: order id that does not exist -> 404 order_not_found.
        missing_resp = client.post(
            route,
            headers=_headers(),
            json={"order_id": "ord-onf-absent", "api_key_lookup_hash": key_a.lookup_hash},
        )
        missing_err = _assert_typed_error(missing_resp, 404, ERROR_TYPE_ORDER_NOT_FOUND)
        assert missing_err["type"] == "order_not_found"

        # Positive case 2: order registered by another workspace's key -> 404 order_not_found.
        other_resp = client.post(
            route,
            headers=_headers(),
            json={"order_id": "ord-onf-owned", "api_key_lookup_hash": key_b.lookup_hash},
        )
        other_err = _assert_typed_error(other_resp, 404, ERROR_TYPE_ORDER_NOT_FOUND)
        assert other_err["type"] == "order_not_found"

        # Same status, type, metadata, and wording apart from the order id.
        assert missing_resp.status_code == other_resp.status_code == 404
        assert missing_err["type"] == other_err["type"] == "order_not_found"
        assert missing_err["code"] == other_err["code"] == 404
        assert missing_err["source"] == other_err["source"]
        assert missing_err["message"].replace("ord-onf-absent", "<ID>") == other_err[
            "message"
        ].replace("ord-onf-owned", "<ID>")
        assert stored["ord-onf-owned"].state.status is OrderStatus.NEW

        # Another key of the same workspace reads the order's status. To a
        # cancellation it is answered like the key of another workspace.
        same_ws_resp = client.post(
            route,
            headers=_headers(),
            json={"order_id": "ord-onf-owned", "api_key_lookup_hash": key_a_other.lookup_hash},
        )
        if route.endswith("/cancel"):
            assert _assert_typed_error(same_ws_resp, 404, ERROR_TYPE_ORDER_NOT_FOUND) == other_err
        else:
            assert same_ws_resp.status_code == 200, same_ws_resp.text
            assert same_ws_resp.json()["data"]["status"] == "new"
        assert stored["ord-onf-owned"].state.status is OrderStatus.NEW

        # Never order_not_found: unknown lookup hash (absent and existing order) -> 404 invalid_api_key.
        for oid in ("ord-onf-absent", "ord-onf-owned"):
            unknown_key_resp = client.post(
                route,
                headers=_headers(),
                json={"order_id": oid, "api_key_lookup_hash": "no-such-lookup-hash"},
            )
            unknown_key_err = _assert_typed_error(
                unknown_key_resp, 404, ErrorType.INVALID_API_KEY
            )
            assert unknown_key_err["type"] != ERROR_TYPE_ORDER_NOT_FOUND

        # Never order_not_found: auction_enabled false -> 503 pool_unavailable.
        for oid in ("ord-onf-absent", "ord-onf-owned"):
            off_resp = disabled.post(
                route,
                headers=_headers(),
                json={"order_id": oid, "api_key_lookup_hash": key_a.lookup_hash},
            )
            off_err = _assert_typed_error(off_resp, 503, ERROR_TYPE_POOL_UNAVAILABLE)
            assert off_err["type"] != ERROR_TYPE_ORDER_NOT_FOUND

        # Never order_not_found: book.get_order raising OperationalError and PoolTimeout -> 503 pool_unavailable.
        for read_exc in (
            psycopg.OperationalError("connection lost"),
            psycopg_pool.PoolTimeout("pool exhausted"),
        ):
            book.get_order_error = read_exc
            try:
                read_err_resp = client.post(
                    route,
                    headers=_headers(),
                    json={"order_id": "ord-onf-owned", "api_key_lookup_hash": key_a.lookup_hash},
                )
            finally:
                book.get_order_error = None
            read_err = _assert_typed_error(read_err_resp, 503, ERROR_TYPE_POOL_UNAVAILABLE)
            assert read_err["type"] != ERROR_TYPE_ORDER_NOT_FOUND

        # Never order_not_found: AuctionUnavailable where the route obtains the service -> 503 pool_unavailable.
        with monkeypatch.context() as mp:

            def _svc_unavailable(_s: Settings) -> Any:
                raise AuctionUnavailable("exchange pool closed")

            mp.setattr(service_mod, "get_auction_service", _svc_unavailable)
            svc_resp = client.post(
                route,
                headers=_headers(),
                json={"order_id": "ord-onf-owned", "api_key_lookup_hash": key_a.lookup_hash},
            )
        svc_err = _assert_typed_error(svc_resp, 503, ERROR_TYPE_POOL_UNAVAILABLE)
        assert svc_err["type"] != ERROR_TYPE_ORDER_NOT_FOUND

        # Never order_not_found: key store transient error -> 503 pool_unavailable.
        with monkeypatch.context() as mp:

            def _store_transient(self: InMemoryStore, lookup_hash: str) -> Any:
                _ = (self, lookup_hash)
                raise transient_cls("transient key store failure")

            mp.setattr(InMemoryStore, "get_key_by_lookup_hash", _store_transient)
            store_resp = client.post(
                route,
                headers=_headers(),
                json={"order_id": "ord-onf-owned", "api_key_lookup_hash": key_a.lookup_hash},
            )
        store_err = _assert_typed_error(store_resp, 503, ERROR_TYPE_POOL_UNAVAILABLE)
        assert store_err["type"] != ERROR_TYPE_ORDER_NOT_FOUND

    # Never order_not_found: book rule/conflict refusals on cancel keep their own types.
    for cancel_exc, expected_status, expected_type in (
        (RuleError("cannot cancel now"), 422, ERROR_TYPE_POOL_RULE_REFUSED),
        (ConflictError("concurrent update"), 409, ErrorType.CONFLICT),
    ):
        book.cancel_error = cancel_exc
        try:
            cancel_refusal_resp = client.post(
                "/internal/gateway/auction/orders/cancel",
                headers=_headers(),
                json={"order_id": "ord-onf-owned", "api_key_lookup_hash": key_a.lookup_hash},
            )
        finally:
            book.cancel_error = None
        cancel_refusal_err = _assert_typed_error(
            cancel_refusal_resp, expected_status, expected_type
        )
        assert cancel_refusal_err["type"] != ERROR_TYPE_ORDER_NOT_FOUND

    # orders/register for another workspace's order id still answers 404 not_found.
    reg_other_resp = client.post(
        "/internal/gateway/auction/orders/register",
        headers=_headers(),
        json={
            "order_id": "ord-onf-owned",
            "batch_id": "batch-onf-other",
            "api_key_lookup_hash": key_b.lookup_hash,
            "grade": "advanced",
            "limit_bps": 10_000,
            "lifetime_seconds": 3600,
            "on_deadline": "spot",
            "requests": [[1000, 200]],
        },
    )
    reg_other_err = _assert_typed_error(reg_other_resp, 404, ErrorType.NOT_FOUND)
    assert reg_other_err["type"] != ERROR_TYPE_ORDER_NOT_FOUND

    # Grants routes still answer 404 not_found.
    grant_not_found_calls: tuple[tuple[str, dict[str, Any]], ...] = (
        (
            "/internal/gateway/auction/grants/claim",
            {
                "order_id": "ord-onf-absent",
                "gateway_id": "pool:batch-absent",
                "limit": 1,
                "lease_seconds": 60,
            },
        ),
        (
            "/internal/gateway/auction/grants/renew",
            {
                "grant_id": "grant-onf-absent",
                "gateway_id": "pool:batch-absent",
                "lease_seconds": 60,
            },
        ),
        (
            "/internal/gateway/auction/grants/settle",
            {
                "grant_id": "grant-onf-absent",
                "gateway_id": "pool:batch-absent",
                "delivered_quantity": 1,
                "input_tokens": 10,
                "output_tokens": 5,
                "cached_tokens": 0,
            },
        ),
        (
            "/internal/gateway/auction/grants/overload",
            {
                "grant_id": "grant-onf-absent",
                "gateway_id": "pool:batch-absent",
                "status_code": 503,
            },
        ),
    )
    for grant_path, grant_body in grant_not_found_calls:
        grant_resp = client.post(grant_path, headers=_headers(), json=grant_body)
        grant_err = _assert_typed_error(grant_resp, 404, ErrorType.NOT_FOUND)
        assert grant_err["type"] != ERROR_TYPE_ORDER_NOT_FOUND


# --- PostgreSQL tests (skipped when TR_CONFORMANCE_POSTGRES_DSN is unset) ----


def _pg_app_client(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
    *,
    quotes: dict[str, dict[str, Any]] | None = None,
    fee_bps: int = 550,
    grades: str = "advanced,professional",
) -> tuple[TestClient, Settings]:
    monkeypatch.setattr(
        service_mod,
        "token_index",
        SimpleNamespace(
            AS_OF_ISO=datetime.now(UTC).date().isoformat(),
            QUOTES=quotes or {"A": {"value": 500}, "B": {"value": 133}},
        ),
    )
    settings = _make_settings(
        auction_enabled=True,
        auction_database_url=pg_dsn,
        auction_database_schema=scratch_schema,
        auction_grades=grades,
        auction_fee_bps=fee_bps,
    )
    client = TestClient(create_app(settings, init_observability=False))
    service = get_auction_service(settings)
    service.apply_schema()
    with service.book_pool.connection() as conn, conn.transaction():
        conn.execute("UPDATE auction_fence SET verified_at = clock_timestamp()")
    return client, settings


def _ref_charge_and_split(
    *,
    price: int,
    input_tokens: int,
    output_tokens: int,
    cached_tokens: int,
    fee_bps: int,
) -> tuple[int, int, int]:
    weighted = cached_tokens * 1 + input_tokens * 10 + output_tokens * 40
    exact = Fraction(weighted * price, 1_000_000_000)
    charge = (exact.numerator * 2 + exact.denominator) // (2 * exact.denominator)
    fee = (charge * fee_bps) // 10_000
    return charge, charge - fee, fee


def test_pg_full_order_lifecycle_through_routes(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, settings = _pg_app_client(pg_dsn, scratch_schema, monkeypatch)
    service = get_auction_service(settings)

    buyer_ws, buyer_key = _seed_workspace_and_key(
        user_id="u-life-buyer",
        email="life-buyer@example.com",
        ws_name="ws-life-buyer",
        credits=20_000_000,
    )
    _, broke_key = _seed_workspace_and_key(
        user_id="u-life-broke",
        email="life-broke@example.com",
        ws_name="ws-life-broke",
        credits=0,
    )
    seller_ws, _ = _seed_workspace_and_key(
        user_id="u-life-seller",
        email="life-seller@example.com",
        ws_name="ws-life-seller",
        credits=0,
    )

    offer_price = 40_000_000
    service.book.place_offer(
        offer_id="off-life",
        grade="advanced",
        owner=seller_ws,
        provider="tinfoil",
        model="acme/life-model",
        limit_price=offer_price,
        max_concurrency=10,
        reveal_provider=True,
    )
    service.book.resume_offer("off-life")

    register_body = {
        "order_id": "ord-life-1",
        "batch_id": "batch-life-1",
        "api_key_lookup_hash": buyer_key.lookup_hash,
        "grade": "advanced",
        "limit_bps": 10_000,
        "lifetime_seconds": 3600,
        "on_deadline": "spot",
        "requests": [[50_000, 10_000], [50_000, 10_000]],
    }
    reg = client.post(
        "/internal/gateway/auction/orders/register",
        headers=_headers(),
        json=register_body,
    )
    assert reg.status_code == 200, reg.text
    reg_data = reg.json()["data"]
    assert set(reg_data) == {
        "order_id",
        "workspace_id",
        "status",
        "ceiling_price",
        "hold_microdollars",
        "expires_at",
        "created",
    }
    assert reg_data["order_id"] == "ord-life-1"
    assert reg_data["workspace_id"] == buyer_ws
    assert reg_data["status"] == "new"
    assert reg_data["created"] is True
    assert reg_data["expires_at"].endswith("Z")

    # Replay returns same order with created=False.
    replay = client.post(
        "/internal/gateway/auction/orders/register",
        headers=_headers(),
        json=register_body,
    )
    assert replay.status_code == 200, replay.text
    replay_data = replay.json()["data"]
    assert replay_data["created"] is False
    assert replay_data["ceiling_price"] == reg_data["ceiling_price"]
    assert replay_data["hold_microdollars"] == reg_data["hold_microdollars"]

    # Second order for same batch -> 409 conflict.
    dup_batch = client.post(
        "/internal/gateway/auction/orders/register",
        headers=_headers(),
        json={**register_body, "order_id": "ord-life-dup"},
    )
    _assert_typed_error(dup_batch, 409, ErrorType.CONFLICT)

    # Empty balance -> 200 with status="rejected".
    broke_reg = client.post(
        "/internal/gateway/auction/orders/register",
        headers=_headers(),
        json={
            **register_body,
            "order_id": "ord-life-broke",
            "batch_id": "batch-life-broke",
            "api_key_lookup_hash": broke_key.lookup_hash,
        },
    )
    assert broke_reg.status_code == 200, broke_reg.text
    assert broke_reg.json()["data"]["status"] == "rejected"
    assert broke_reg.json()["data"]["created"] is True

    # Status before round.
    st = client.post(
        "/internal/gateway/auction/orders/status",
        headers=_headers(),
        json={"order_id": "ord-life-1", "api_key_lookup_hash": buyer_key.lookup_hash},
    )
    assert st.status_code == 200, st.text
    st_data = st.json()["data"]
    assert set(st_data) == {
        "order_id",
        "workspace_id",
        "status",
        "quantity",
        "filled_quantity",
        "open_quantity",
        "hold_microdollars",
        "charged_microdollars",
        "expires_at",
        "on_deadline",
    }
    assert st_data["workspace_id"] == buyer_ws
    assert st_data["status"] == "new"
    assert st_data["quantity"] == 2
    assert st_data["filled_quantity"] == 0
    assert st_data["open_quantity"] == 2
    assert st_data["charged_microdollars"] == 0
    assert st_data["on_deadline"] == "spot"
    assert st_data["expires_at"].endswith("Z")

    # Clear round, then discover via orders/ready.
    service.book.run_round("advanced", index_level=500_000_000)
    ready = client.post(
        "/internal/gateway/auction/orders/ready",
        headers=_headers(),
        json={"limit": 50},
    )
    assert ready.status_code == 200, ready.text
    ready_orders = ready.json()["data"]["orders"]
    assert ready_orders == [
        {
            "order_id": "ord-life-1",
            "batch_id": "batch-life-1",
            "grade": "advanced",
            "offered_grants": 1,
            "offered_quantity": 2,
        }
    ]

    # Claim grant via grants/claim.
    gw_id = "pool:batch-life-1"
    claim = client.post(
        "/internal/gateway/auction/grants/claim",
        headers=_headers(),
        json={"order_id": "ord-life-1", "gateway_id": gw_id, "limit": 10, "lease_seconds": 60},
    )
    assert claim.status_code == 200, claim.text
    grants = claim.json()["data"]["grants"]
    assert len(grants) == 1
    g = grants[0]
    assert set(g) == {
        "grant_id",
        "order_id",
        "quantity",
        "price",
        "model",
        "provider",
        "reveal_provider",
        "lease_expires_at",
    }
    assert g["order_id"] == "ord-life-1"
    assert g["quantity"] == 2
    assert g["price"] == offer_price
    assert g["model"] == "acme/life-model"
    assert g["provider"] == "tinfoil"
    assert g["reveal_provider"] is True
    assert g["lease_expires_at"].endswith("Z")

    # Renew lease via grants/renew.
    renew = client.post(
        "/internal/gateway/auction/grants/renew",
        headers=_headers(),
        json={"grant_id": g["grant_id"], "gateway_id": gw_id, "lease_seconds": 600},
    )
    assert renew.status_code == 200, renew.text
    assert set(renew.json()["data"]) == {"lease_expires_at"}
    assert renew.json()["data"]["lease_expires_at"].endswith("Z")
    assert datetime.fromisoformat(
        renew.json()["data"]["lease_expires_at"].replace("Z", "+00:00")
    ) > datetime.fromisoformat(g["lease_expires_at"].replace("Z", "+00:00"))

    # Settle via grants/settle.
    settle_body = {
        "grant_id": g["grant_id"],
        "gateway_id": gw_id,
        "delivered_quantity": 2,
        "input_tokens": 30_000,
        "output_tokens": 4_000,
        "cached_tokens": 5_000,
    }
    expected_charge, expected_provider, expected_fee = _ref_charge_and_split(
        price=offer_price,
        input_tokens=30_000,
        output_tokens=4_000,
        cached_tokens=5_000,
        fee_bps=settings.auction_fee_bps,
    )
    settle = client.post(
        "/internal/gateway/auction/grants/settle",
        headers=_headers(),
        json=settle_body,
    )
    assert settle.status_code == 200, settle.text
    settle_data = settle.json()["data"]
    assert settle_data == {
        "grant_id": g["grant_id"],
        "status": "settled",
        "charged_microdollars": expected_charge,
        "provider_microdollars": expected_provider,
        "fee_microdollars": expected_fee,
    }

    # Replay settle with same body -> exact same answer.
    settle_replay = client.post(
        "/internal/gateway/auction/grants/settle",
        headers=_headers(),
        json=settle_body,
    )
    assert settle_replay.status_code == 200, settle_replay.text
    assert settle_replay.json()["data"] == settle_data

    # Replay settle with different numbers -> 409 conflict.
    settle_diff = client.post(
        "/internal/gateway/auction/grants/settle",
        headers=_headers(),
        json={**settle_body, "output_tokens": 4_001},
    )
    _assert_typed_error(settle_diff, 409, ErrorType.CONFLICT)

    # Register a second order and cancel it via orders/cancel.
    reg2 = client.post(
        "/internal/gateway/auction/orders/register",
        headers=_headers(),
        json={
            **register_body,
            "order_id": "ord-life-cancel",
            "batch_id": "batch-life-cancel",
            "on_deadline": "cancel",
        },
    )
    assert reg2.status_code == 200, reg2.text
    cancel = client.post(
        "/internal/gateway/auction/orders/cancel",
        headers=_headers(),
        json={"order_id": "ord-life-cancel", "api_key_lookup_hash": buyer_key.lookup_hash},
    )
    assert cancel.status_code == 200, cancel.text
    assert cancel.json()["data"] == {"order_id": "ord-life-cancel", "status": "canceled"}


def test_pg_order_status_open_quantity_across_cancel_claim_partial_settle_and_reject(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, settings = _pg_app_client(pg_dsn, scratch_schema, monkeypatch)
    service = get_auction_service(settings)

    _, buyer_key = _seed_workspace_and_key(
        user_id="u-oq-buyer",
        email="oq-buyer@example.com",
        ws_name="ws-oq-buyer",
        credits=20_000_000,
    )
    _, broke_key = _seed_workspace_and_key(
        user_id="u-oq-broke",
        email="oq-broke@example.com",
        ws_name="ws-oq-broke",
        credits=0,
    )
    seller_ws, _ = _seed_workspace_and_key(
        user_id="u-oq-seller",
        email="oq-seller@example.com",
        ws_name="ws-oq-seller",
        credits=0,
    )

    service.book.place_offer(
        offer_id="off-oq",
        grade="advanced",
        owner=seller_ws,
        provider="tinfoil",
        model="acme/oq-model",
        limit_price=40_000_000,
        max_concurrency=3,
    )
    service.book.resume_offer("off-oq")

    def _status(order_id: str, lookup_hash: str) -> dict[str, Any]:
        resp = client.post(
            "/internal/gateway/auction/orders/status",
            headers=_headers(),
            json={"order_id": order_id, "api_key_lookup_hash": lookup_hash},
        )
        assert resp.status_code == 200, resp.text
        return resp.json()["data"]

    # (a) Order of several requests cancelled before any grant.
    reg_cancel = client.post(
        "/internal/gateway/auction/orders/register",
        headers=_headers(),
        json={
            "order_id": "ord-oq-cancel",
            "batch_id": "batch-oq-cancel",
            "api_key_lookup_hash": buyer_key.lookup_hash,
            "grade": "advanced",
            "limit_bps": 10_000,
            "lifetime_seconds": 3600,
            "on_deadline": "spot",
            "requests": [[10_000, 1_000]] * 4,
        },
    )
    assert reg_cancel.status_code == 200, reg_cancel.text
    assert reg_cancel.json()["data"]["status"] == "new"

    cancel_none = client.post(
        "/internal/gateway/auction/orders/cancel",
        headers=_headers(),
        json={"order_id": "ord-oq-cancel", "api_key_lookup_hash": buyer_key.lookup_hash},
    )
    assert cancel_none.status_code == 200, cancel_none.text
    assert cancel_none.json()["data"]["status"] == "canceled"

    st_a = _status("ord-oq-cancel", buyer_key.lookup_hash)
    assert st_a["status"] == "canceled"
    assert st_a["quantity"] == 4
    assert st_a["filled_quantity"] == 0
    assert st_a["open_quantity"] == 4

    # (b) Order of 5 requests with one grant of 3 claimed and nothing else.
    reg_partial = client.post(
        "/internal/gateway/auction/orders/register",
        headers=_headers(),
        json={
            "order_id": "ord-oq-partial",
            "batch_id": "batch-oq-partial",
            "api_key_lookup_hash": buyer_key.lookup_hash,
            "grade": "advanced",
            "limit_bps": 10_000,
            "lifetime_seconds": 3600,
            "on_deadline": "spot",
            "requests": [[10_000, 1_000]] * 5,
        },
    )
    assert reg_partial.status_code == 200, reg_partial.text
    assert reg_partial.json()["data"]["status"] == "new"

    service.book.run_round("advanced", index_level=500_000_000)
    gw_id = "pool:batch-oq-partial"
    claim = client.post(
        "/internal/gateway/auction/grants/claim",
        headers=_headers(),
        json={"order_id": "ord-oq-partial", "gateway_id": gw_id, "limit": 5, "lease_seconds": 300},
    )
    assert claim.status_code == 200, claim.text
    grants = claim.json()["data"]["grants"]
    assert len(grants) == 1
    grant_id = grants[0]["grant_id"]
    granted_qty = grants[0]["quantity"]
    assert granted_qty == 3

    st_b = _status("ord-oq-partial", buyer_key.lookup_hash)
    assert st_b["status"] == "partially_filled"
    assert st_b["quantity"] == 5
    assert st_b["filled_quantity"] == 0
    assert st_b["open_quantity"] == 5 - granted_qty

    # (c) Same order after settling fewer requests than granted (2 of 3), then cancelled.
    settle = client.post(
        "/internal/gateway/auction/grants/settle",
        headers=_headers(),
        json={
            "grant_id": grant_id,
            "gateway_id": gw_id,
            "delivered_quantity": 2,
            "input_tokens": 5_000,
            "output_tokens": 500,
            "cached_tokens": 0,
        },
    )
    assert settle.status_code == 200, settle.text
    assert settle.json()["data"]["status"] == "settled"

    cancel_partial = client.post(
        "/internal/gateway/auction/orders/cancel",
        headers=_headers(),
        json={"order_id": "ord-oq-partial", "api_key_lookup_hash": buyer_key.lookup_hash},
    )
    assert cancel_partial.status_code == 200, cancel_partial.text
    assert cancel_partial.json()["data"]["status"] == "canceled"

    st_c = _status("ord-oq-partial", buyer_key.lookup_hash)
    assert st_c["status"] == "canceled"
    assert st_c["quantity"] == 5
    assert st_c["filled_quantity"] == 2
    assert st_c["open_quantity"] == 5 - 2

    # (d) Rejected order (balance too small) answers open_quantity equal to quantity.
    reg_rejected = client.post(
        "/internal/gateway/auction/orders/register",
        headers=_headers(),
        json={
            "order_id": "ord-oq-rejected",
            "batch_id": "batch-oq-rejected",
            "api_key_lookup_hash": broke_key.lookup_hash,
            "grade": "advanced",
            "limit_bps": 10_000,
            "lifetime_seconds": 3600,
            "on_deadline": "spot",
            "requests": [[10_000, 1_000]] * 4,
        },
    )
    assert reg_rejected.status_code == 200, reg_rejected.text
    assert reg_rejected.json()["data"]["status"] == "rejected"

    st_d = _status("ord-oq-rejected", broke_key.lookup_hash)
    assert st_d["status"] == "rejected"
    assert st_d["quantity"] == 4
    assert st_d["filled_quantity"] == 0
    assert st_d["open_quantity"] == 4


def test_pg_overload_route_before_timed_cooldown_migration(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, settings = _pg_app_client(pg_dsn, scratch_schema, monkeypatch)
    service = get_auction_service(settings)

    class _FakeMailService:
        enabled = True

        def __init__(self) -> None:
            self.sent: list[Any] = []

        def can_receive_product_email(self, email: str) -> bool:
            _ = email
            return True

        def send(self, message: Any) -> bool:
            self.sent.append(message)
            return True

    fake_mail = _FakeMailService()
    monkeypatch.setattr(overload_mod, "get_email_service", lambda _cfg: fake_mail)

    _, buyer_key = _seed_workspace_and_key(
        user_id="u-ov-buyer",
        email="ov-buyer@example.com",
        ws_name="ws-ov-buyer",
        credits=20_000_000,
    )
    seller_ws, _ = _seed_workspace_and_key(
        user_id="u-ov-seller",
        email="ov-seller@example.com",
        ws_name="ws-ov-seller",
        credits=0,
    )
    viewer = STORE.ensure_user(
        "u-ov-viewer",
        "provider-viewer@example.com",
        trial_credit_microdollars=0,
        email_verified=True,
    )
    STORE.grant_provider_access(str(viewer.id), "tinfoil", role="viewer")

    service.book.place_offer(
        offer_id="off-ov-real",
        grade="advanced",
        owner=seller_ws,
        provider="tinfoil",
        model="acme/ov-model",
        limit_price=40_000_000,
        max_concurrency=5,
    )
    service.book.resume_offer("off-ov-real")

    reg = client.post(
        "/internal/gateway/auction/orders/register",
        headers=_headers(),
        json={
            "order_id": "ord-ov-real",
            "batch_id": "batch-ov-real",
            "api_key_lookup_hash": buyer_key.lookup_hash,
            "grade": "advanced",
            "limit_bps": 10_000,
            "lifetime_seconds": 3600,
            "on_deadline": "spot",
            "requests": [[10_000, 1_000]],
        },
    )
    assert reg.status_code == 200, reg.text
    service.book.run_round("advanced", index_level=500_000_000)

    gw_id = "pool:batch-ov-real"
    claim = client.post(
        "/internal/gateway/auction/grants/claim",
        headers=_headers(),
        json={"order_id": "ord-ov-real", "gateway_id": gw_id, "limit": 1, "lease_seconds": 300},
    )
    assert claim.status_code == 200, claim.text
    grant_id = claim.json()["data"]["grants"][0]["grant_id"]

    # A rolling upgrade still honors the old policy until the column is installed.
    with service.book_pool.connection() as conn:
        conn.execute("ALTER TABLE auction_overload_pauses DROP COLUMN cooldown_until")
    # Reports 1 and 2 (counted 503): offer stays live, no email.
    for idx in (1, 2):
        r = client.post(
            "/internal/gateway/auction/grants/overload",
            headers=_headers(),
            json={
                "grant_id": grant_id,
                "gateway_id": gw_id,
                "status_code": 503,
                "detail": f"failure {idx}",
            },
        )
        assert r.status_code == 200, r.text
        assert r.json()["data"] == {"offer_paused": False}
        assert fake_mail.sent == []

    # Uncounted status 400 before the third counted report is accepted and does not count.
    r400 = client.post(
        "/internal/gateway/auction/grants/overload",
        headers=_headers(),
        json={
            "grant_id": grant_id,
            "gateway_id": gw_id,
            "status_code": 400,
            "detail": "client invalid request",
        },
    )
    assert r400.status_code == 200, r400.text
    assert r400.json()["data"] == {"offer_paused": False}
    mid_offer = service.book.get_offer("off-ov-real")
    assert mid_offer is not None and mid_offer.status is OfferStatus.LIVE
    assert fake_mail.sent == []

    # 3rd counted report pauses the offer with errors reason and emails the viewer once.
    r3 = client.post(
        "/internal/gateway/auction/grants/overload",
        headers=_headers(),
        json={
            "grant_id": grant_id,
            "gateway_id": gw_id,
            "status_code": 503,
            "detail": "failure 3",
        },
    )
    assert r3.status_code == 200, r3.text
    assert r3.json()["data"] == {"offer_paused": True}
    paused_offer = service.book.get_offer("off-ov-real")
    assert paused_offer is not None
    assert paused_offer.status is OfferStatus.PAUSED
    assert paused_offer.paused_for == OFFER_PAUSED_FOR_ERRORS
    assert len(fake_mail.sent) == 1
    assert fake_mail.sent[0].to == "provider-viewer@example.com"
    with service.book_pool.connection() as conn, conn.transaction():
        pause_rows = conn.execute(
            """
            SELECT emailed_at, recipients, announce_claimed_at, announce_claim_token
            FROM auction_overload_pauses
            WHERE offer_id = %s
            """,
            ["off-ov-real"],
        ).fetchall()
    assert len(pause_rows) == 1
    assert pause_rows[0][0] is not None
    assert pause_rows[0][1] == 1
    assert pause_rows[0][2] is None
    assert pause_rows[0][3] is None

    # 4th report sends no additional email.
    r4 = client.post(
        "/internal/gateway/auction/grants/overload",
        headers=_headers(),
        json={
            "grant_id": grant_id,
            "gateway_id": gw_id,
            "status_code": 503,
            "detail": "failure 4",
        },
    )
    assert r4.status_code == 200, r4.text
    assert r4.json()["data"] == {"offer_paused": True}
    assert len(fake_mail.sent) == 1


def test_pg_overload_route_email_failure_is_retried_by_orders_ready(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, settings = _pg_app_client(pg_dsn, scratch_schema, monkeypatch)
    service = get_auction_service(settings)

    class _FlakyMailService:
        enabled = True

        def __init__(self) -> None:
            self.fail = True
            self.sent: list[Any] = []

        def can_receive_product_email(self, email: str) -> bool:
            _ = email
            return True

        def send(self, message: Any) -> bool:
            if self.fail:
                raise RuntimeError("mail transport unavailable")
            self.sent.append(message)
            return True

    flaky_mail = _FlakyMailService()
    monkeypatch.setattr(overload_mod, "get_email_service", lambda _cfg: flaky_mail)

    _, buyer_key = _seed_workspace_and_key(
        user_id="u-retry-buyer",
        email="retry-buyer@example.com",
        ws_name="ws-retry-buyer",
        credits=20_000_000,
    )
    seller_ws, _ = _seed_workspace_and_key(
        user_id="u-retry-seller",
        email="retry-seller@example.com",
        ws_name="ws-retry-seller",
        credits=0,
    )
    viewer = STORE.ensure_user(
        "u-retry-viewer",
        "provider-retry-viewer@example.com",
        trial_credit_microdollars=0,
        email_verified=True,
    )
    STORE.grant_provider_access(str(viewer.id), "tinfoil", role="viewer")

    service.book.place_offer(
        offer_id="off-ov-retry",
        grade="advanced",
        owner=seller_ws,
        provider="tinfoil",
        model="acme/retry-model",
        limit_price=40_000_000,
        max_concurrency=5,
    )
    service.book.resume_offer("off-ov-retry")

    reg = client.post(
        "/internal/gateway/auction/orders/register",
        headers=_headers(),
        json={
            "order_id": "ord-ov-retry",
            "batch_id": "batch-ov-retry",
            "api_key_lookup_hash": buyer_key.lookup_hash,
            "grade": "advanced",
            "limit_bps": 10_000,
            "lifetime_seconds": 3600,
            "on_deadline": "spot",
            "requests": [[10_000, 1_000]],
        },
    )
    assert reg.status_code == 200, reg.text
    service.book.run_round("advanced", index_level=500_000_000)

    gw_id = "pool:batch-ov-retry"
    claim = client.post(
        "/internal/gateway/auction/grants/claim",
        headers=_headers(),
        json={"order_id": "ord-ov-retry", "gateway_id": gw_id, "limit": 1, "lease_seconds": 300},
    )
    assert claim.status_code == 200, claim.text
    grant_id = claim.json()["data"]["grants"][0]["grant_id"]

    # Three counted reports while mail service is failing: offer pauses, no email delivered.
    for idx in (1, 2, 3):
        resp = client.post(
            "/internal/gateway/auction/grants/overload",
            headers=_headers(),
            json={
                "grant_id": grant_id,
                "gateway_id": gw_id,
                "status_code": 503,
                "detail": f"outage {idx}",
            },
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["data"] == {"offer_paused": True}

    paused = service.book.get_offer("off-ov-retry")
    assert paused is not None
    assert paused.status is OfferStatus.PAUSED
    assert paused.paused_for == OFFER_PAUSED_FOR_ERRORS
    assert flaky_mail.sent == []

    # Mail recovers; reset sweep clock and call orders/ready -> sends the one email.
    flaky_mail.fail = False
    _reset_announce_sweep_for_tests()
    ready = client.post(
        "/internal/gateway/auction/orders/ready",
        headers=_headers(),
        json={"limit": 10},
    )
    assert ready.status_code == 200, ready.text
    assert ready.json() == {"data": {"orders": []}}
    assert len(flaky_mail.sent) == 1
    assert flaky_mail.sent[0].to == "provider-retry-viewer@example.com"

    # A second sweep sends nothing further.
    _reset_announce_sweep_for_tests()
    ready_again = client.post(
        "/internal/gateway/auction/orders/ready",
        headers=_headers(),
        json={"limit": 10},
    )
    assert ready_again.status_code == 200, ready_again.text
    assert len(flaky_mail.sent) == 1


def test_pg_disabled_email_route_leaves_pause_unclaimed_and_tick_delivers_once(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, settings = _pg_app_client(pg_dsn, scratch_schema, monkeypatch)
    assert overload_mod.email_delivery_available(settings) is False
    service = get_auction_service(settings)

    _, buyer_key = _seed_workspace_and_key(
        user_id="u-tick-buyer",
        email="tick-buyer@example.com",
        ws_name="ws-tick-buyer",
        credits=20_000_000,
    )
    seller_ws, _ = _seed_workspace_and_key(
        user_id="u-tick-seller",
        email="tick-seller@example.com",
        ws_name="ws-tick-seller",
        credits=0,
    )
    viewer = STORE.ensure_user(
        "u-tick-viewer",
        "tick-viewer@example.com",
        trial_credit_microdollars=0,
        email_verified=True,
    )
    admin = STORE.ensure_user(
        "u-tick-admin",
        "tick-admin@example.com",
        trial_credit_microdollars=0,
        email_verified=True,
    )
    STORE.grant_provider_access(str(viewer.id), "tinfoil", role="viewer")
    STORE.grant_provider_access(str(admin.id), "tinfoil", role="admin")

    service.book.place_offer(
        offer_id="off-tick-mail",
        grade="advanced",
        owner=seller_ws,
        provider="tinfoil",
        model="acme/tick-mail-model",
        limit_price=40_000_000,
        max_concurrency=5,
    )
    service.book.resume_offer("off-tick-mail")

    reg = client.post(
        "/internal/gateway/auction/orders/register",
        headers=_headers(),
        json={
            "order_id": "ord-tick-mail",
            "batch_id": "batch-tick-mail",
            "api_key_lookup_hash": buyer_key.lookup_hash,
            "grade": "advanced",
            "limit_bps": 10_000,
            "lifetime_seconds": 3600,
            "on_deadline": "spot",
            "requests": [[10_000, 1_000]],
        },
    )
    assert reg.status_code == 200, reg.text
    service.book.run_round("advanced", index_level=500_000_000)

    gw_id = "pool:batch-tick-mail"
    claim = client.post(
        "/internal/gateway/auction/grants/claim",
        headers=_headers(),
        json={"order_id": "ord-tick-mail", "gateway_id": gw_id, "limit": 1, "lease_seconds": 300},
    )
    assert claim.status_code == 200, claim.text
    grant_id = claim.json()["data"]["grants"][0]["grant_id"]

    for idx in (1, 2, 3):
        resp = client.post(
            "/internal/gateway/auction/grants/overload",
            headers=_headers(),
            json={
                "grant_id": grant_id,
                "gateway_id": gw_id,
                "status_code": 503,
                "detail": f"err {idx}",
            },
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["data"] == {"offer_paused": True}

    ready = client.post(
        "/internal/gateway/auction/orders/ready",
        headers=_headers(),
        json={"limit": 10},
    )
    assert ready.status_code == 200, ready.text

    with service.book_pool.connection() as conn, conn.transaction():
        before_rows = conn.execute(
            """
            SELECT emailed_at, announce_claimed_at, announce_claim_token,
                   announce_attempted_at, recipients
            FROM auction_overload_pauses
            WHERE offer_id = %s
            """,
            ["off-tick-mail"],
        ).fetchall()
    assert before_rows == [(None, None, None, None, None)]

    class _EnabledFakeMail:
        enabled = True

        def __init__(self) -> None:
            self.sent: list[Any] = []

        def can_receive_product_email(self, email: str) -> bool:
            _ = email
            return True

        def send(self, message: Any) -> bool:
            self.sent.append(message)
            return True

    fake_mail = _EnabledFakeMail()
    monkeypatch.setattr(overload_mod, "get_email_service", lambda _cfg: fake_mail)

    delivered = tick_cli_mod.announce_unsent_pauses(settings, service, store=STORE)
    assert delivered == 1
    assert {msg.to for msg in fake_mail.sent} == {
        "tick-viewer@example.com",
        "tick-admin@example.com",
    }
    assert len(fake_mail.sent) == 2

    with service.book_pool.connection() as conn, conn.transaction():
        after_rows = conn.execute(
            """
            SELECT emailed_at, announce_claimed_at, announce_claim_token,
                   announce_attempted_at, recipients
            FROM auction_overload_pauses
            WHERE offer_id = %s
            """,
            ["off-tick-mail"],
        ).fetchall()
    assert len(after_rows) == 1
    assert after_rows[0][0] is not None  # emailed_at
    assert after_rows[0][1] is None  # announce_claimed_at
    assert after_rows[0][2] is None  # announce_claim_token
    assert after_rows[0][3] is not None  # announce_attempted_at
    assert after_rows[0][4] == 2  # recipients

    assert tick_cli_mod.announce_unsent_pauses(settings, service, store=STORE) == 0
    assert len(fake_mail.sent) == 2


def test_pg_zero_token_settlement_moves_no_charge_and_writes_no_usage(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, settings = _pg_app_client(pg_dsn, scratch_schema, monkeypatch)
    service = get_auction_service(settings)

    starting_buyer_credits = 15_000_000
    buyer_ws, buyer_key = _seed_workspace_and_key(
        user_id="u-z-buyer",
        email="z-buyer@example.com",
        ws_name="ws-z-buyer",
        credits=starting_buyer_credits,
    )
    seller_ws, _ = _seed_workspace_and_key(
        user_id="u-z-seller",
        email="z-seller@example.com",
        ws_name="ws-z-seller",
        credits=0,
    )

    service.book.place_offer(
        offer_id="off-z-route",
        grade="advanced",
        owner=seller_ws,
        provider="tinfoil",
        model="acme/z-model",
        limit_price=40_000_000,
        max_concurrency=5,
    )
    service.book.resume_offer("off-z-route")

    # Wrap store class methods AFTER seeding to record every auction ledger/usage call.
    recorded_credits: list[tuple[str, int, str]] = []
    recorded_debits: list[tuple[str, int, str, str]] = []
    recorded_generations: list[Generation] = []

    orig_credit = InMemoryStore.credit_workspace_once
    orig_debit = InMemoryStore.debit_workspace_guarded
    orig_gen = InMemoryStore.record_prepaid_generation

    def spy_credit(
        self: InMemoryStore,
        workspace_id: str,
        amount_microdollars: int,
        event_id: str,
    ) -> bool:
        recorded_credits.append((workspace_id, amount_microdollars, event_id))
        return orig_credit(self, workspace_id, amount_microdollars, event_id)

    def spy_debit(
        self: InMemoryStore,
        workspace_id: str,
        amount_microdollars: int,
        event_id: str,
        *,
        kind: str,
        **kwargs: Any,
    ) -> str:
        recorded_debits.append((workspace_id, amount_microdollars, event_id, kind))
        return orig_debit(self, workspace_id, amount_microdollars, event_id, kind=kind, **kwargs)

    def spy_gen(self: InMemoryStore, generation: Generation) -> bool:
        recorded_generations.append(generation)
        return orig_gen(self, generation)

    monkeypatch.setattr(InMemoryStore, "credit_workspace_once", spy_credit)
    monkeypatch.setattr(InMemoryStore, "debit_workspace_guarded", spy_debit)
    monkeypatch.setattr(InMemoryStore, "record_prepaid_generation", spy_gen)

    reg = client.post(
        "/internal/gateway/auction/orders/register",
        headers=_headers(),
        json={
            "order_id": "ord-z-route",
            "batch_id": "batch-z-route",
            "api_key_lookup_hash": buyer_key.lookup_hash,
            "grade": "advanced",
            "limit_bps": 10_000,
            "lifetime_seconds": 3600,
            "on_deadline": "spot",
            "requests": [[30_000, 5_000], [30_000, 5_000]],
        },
    )
    assert reg.status_code == 200, reg.text
    assert reg.json()["data"]["status"] == "new"

    service.book.run_round("advanced", index_level=500_000_000)
    gw_id = "pool:batch-z-route"
    claim = client.post(
        "/internal/gateway/auction/grants/claim",
        headers=_headers(),
        json={"order_id": "ord-z-route", "gateway_id": gw_id, "limit": 5, "lease_seconds": 300},
    )
    assert claim.status_code == 200, claim.text
    grant_id = claim.json()["data"]["grants"][0]["grant_id"]

    settle_body = {
        "grant_id": grant_id,
        "gateway_id": gw_id,
        "delivered_quantity": 2,
        "input_tokens": 0,
        "output_tokens": 0,
        "cached_tokens": 0,
    }
    settle = client.post(
        "/internal/gateway/auction/grants/settle",
        headers=_headers(),
        json=settle_body,
    )
    assert settle.status_code == 200, settle.text
    expected_answer = {
        "grant_id": grant_id,
        "status": "settled",
        "charged_microdollars": 0,
        "provider_microdollars": 0,
        "fee_microdollars": 0,
    }
    assert settle.json()["data"] == expected_answer

    replay = client.post(
        "/internal/gateway/auction/grants/settle",
        headers=_headers(),
        json=settle_body,
    )
    assert replay.status_code == 200, replay.text
    assert replay.json()["data"] == expected_answer

    status_resp = client.post(
        "/internal/gateway/auction/orders/status",
        headers=_headers(),
        json={"order_id": "ord-z-route", "api_key_lookup_hash": buyer_key.lookup_hash},
    )
    assert status_resp.status_code == 200, status_resp.text
    st_data = status_resp.json()["data"]
    assert st_data["filled_quantity"] == 2
    assert st_data["open_quantity"] == 0
    assert st_data["charged_microdollars"] == 0

    assert recorded_generations == []
    assert STORE.generation_store.generations == {}
    assert len(recorded_debits) == 1
    assert len(recorded_credits) == 1
    assert all(amt > 0 for _, amt, _ in recorded_credits)
    assert all(amt > 0 for _, amt, _, _ in recorded_debits)
    book_id = service.book.book_id()
    expected_hold_event = hold_event_id(book_id, "ord-z-route")
    expected_release_event = ledger_event_id(book_id, "release:ord-z-route")
    expected_charge_event = ledger_event_id(book_id, f"charge:{grant_id}")
    assert recorded_debits[0][2] == expected_hold_event
    assert recorded_credits[0][2] == expected_release_event
    assert all(ev != expected_charge_event for _, _, ev in recorded_credits)
    assert all(ev != expected_charge_event for _, _, ev, _ in recorded_debits)
    assert service.book.pending_ledger_instructions(order_id="ord-z-route") == ()

    buyer_bal = live_credit_summary(buyer_ws, store=STORE)
    seller_bal = live_credit_summary(seller_ws, store=STORE)
    assert buyer_bal is not None and buyer_bal["available"] == starting_buyer_credits
    assert seller_bal is not None and seller_bal["available"] == 0


def test_pg_large_hold_releases_unspent_difference_and_records_exact_buyer_usage(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, settings = _pg_app_client(
        pg_dsn,
        scratch_schema,
        monkeypatch,
        quotes={"A": {"value": 900}},
        fee_bps=550,
    )
    service = get_auction_service(settings)

    starting_buyer_credits = 100_000_000
    buyer_ws, buyer_key = _seed_workspace_and_key(
        user_id="u-money-buyer",
        email="money-buyer@example.com",
        ws_name="ws-money-buyer",
        credits=starting_buyer_credits,
    )
    seller_ws, _ = _seed_workspace_and_key(
        user_id="u-money-seller",
        email="money-seller@example.com",
        ws_name="ws-money-seller",
        credits=0,
    )

    def _all_balances() -> dict[str, int]:
        result: dict[str, int] = {}
        for ws_id in STORE.credits:
            summary = live_credit_summary(ws_id, store=STORE)
            assert summary is not None
            result[ws_id] = int(summary["total_credits"])
        return result

    initial_balances = _all_balances()

    offer_price = 60_000_000
    service.book.place_offer(
        offer_id="off-money",
        grade="advanced",
        owner=seller_ws,
        provider="tinfoil",
        model="acme/confidential-70b",
        limit_price=offer_price,
        max_concurrency=10,
        reveal_provider=True,
    )
    service.book.resume_offer("off-money")

    # Gateway registers input bound as byte length (~4x actual tokens) plus large max_output_tokens.
    reg = client.post(
        "/internal/gateway/auction/orders/register",
        headers=_headers(),
        json={
            "order_id": "ord-money-1",
            "batch_id": "batch-money-1",
            "api_key_lookup_hash": buyer_key.lookup_hash,
            "grade": "advanced",
            "limit_bps": 10_000,
            "lifetime_seconds": 3600,
            "on_deadline": "spot",
            "requests": [[400_000, 100_000], [400_000, 100_000]],
        },
    )
    assert reg.status_code == 200, reg.text
    hold = reg.json()["data"]["hold_microdollars"]
    assert reg.json()["data"]["status"] == "new"

    service.book.run_round("advanced", index_level=900_000_000)
    gw_id = "pool:batch-money-1"
    claim = client.post(
        "/internal/gateway/auction/grants/claim",
        headers=_headers(),
        json={"order_id": "ord-money-1", "gateway_id": gw_id, "limit": 5, "lease_seconds": 300},
    )
    assert claim.status_code == 200, claim.text
    grant_id = claim.json()["data"]["grants"][0]["grant_id"]

    # Actual usage is much smaller than the byte-length hold.
    in_tok, out_tok, cached_tok = 85_432, 9_876, 14_321
    expected_charge, expected_provider, expected_fee = _ref_charge_and_split(
        price=offer_price,
        input_tokens=in_tok,
        output_tokens=out_tok,
        cached_tokens=cached_tok,
        fee_bps=550,
    )
    assert hold > 10 * expected_charge
    assert expected_fee > 0

    settle = client.post(
        "/internal/gateway/auction/grants/settle",
        headers=_headers(),
        json={
            "grant_id": grant_id,
            "gateway_id": gw_id,
            "delivered_quantity": 2,
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "cached_tokens": cached_tok,
        },
    )
    assert settle.status_code == 200, settle.text
    assert settle.json()["data"] == {
        "grant_id": grant_id,
        "status": "settled",
        "charged_microdollars": expected_charge,
        "provider_microdollars": expected_provider,
        "fee_microdollars": expected_fee,
    }

    # Outbox is completely drained; unspent hold returned to buyer; fee went to nobody.
    assert service.book.pending_ledger_instructions() == ()
    buyer_after = live_credit_summary(buyer_ws, store=STORE)
    seller_after = live_credit_summary(seller_ws, store=STORE)
    assert buyer_after is not None and seller_after is not None
    assert buyer_after["available"] == starting_buyer_credits - expected_charge
    assert seller_after["available"] == expected_provider

    after_balances = _all_balances()
    assert set(after_balances) == set(initial_balances)
    assert sum(initial_balances.values()) - sum(after_balances.values()) == expected_fee

    # Buyer usage record exists once with every field of section 2.4.
    settled_grant = service.book.get_grant(grant_id)
    assert settled_grant is not None and settled_grant.status is GrantStatus.SETTLED
    book_id = service.book.book_id()
    expected_gen_id = grant_generation_id(book_id, grant_id)
    assert expected_gen_id.startswith(f"pool-{book_id}-")
    assert list(STORE.generation_store.generations) == [expected_gen_id]
    gen = STORE.generation_store.generations[expected_gen_id]
    assert gen.id == expected_gen_id
    assert gen.request_id == grant_id
    assert gen.workspace_id == buyer_ws
    assert gen.key_hash == buyer_key.hash
    assert gen.model == "acme/confidential-70b"
    assert gen.requested_model == "trustedrouter/advanced"
    assert gen.provider == POOL_PROVIDER
    assert gen.provider_name == f"{PROVIDERS['tinfoil'].name} via Pool"
    assert gen.app == ""
    assert gen.usage_type is UsageType.CREDITS
    assert gen.total_cost_microdollars == expected_charge
    assert gen.tokens_prompt == in_tok + cached_tok
    assert gen.cached_input_tokens == cached_tok
    assert gen.tokens_completion == out_tok
    assert gen.usage_estimated is False
    assert gen.speed_tokens_per_second == 0.0
    assert gen.finish_reason == "stop"
    assert gen.status == "success"
    assert gen.streamed is False
    assert re.fullmatch(
        r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$",
        gen.created_at,
    )
    assert gen.created_at == (
        settled_grant.updated_at.astimezone(UTC)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def test_pg_orders_ready_opens_new_service_pool_after_reset(
    pg_dsn: str,
    scratch_schema: str,
) -> None:
    settings = _make_settings(
        auction_enabled=True,
        auction_database_url=pg_dsn,
        auction_database_schema=scratch_schema,
        auction_grades="advanced",
        auction_fee_bps=550,
    )
    initial = get_auction_service(settings)
    initial.apply_schema()
    initial.close()
    reset_auction_service_for_tests()

    client = TestClient(create_app(settings, init_observability=False))
    resp = client.post(
        "/internal/gateway/auction/orders/ready",
        headers=_headers(),
        json={"limit": 10},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"data": {"orders": []}}


def test_pg_orders_ready_requires_book_identity_and_caches_check(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, settings = _pg_app_client(pg_dsn, scratch_schema, monkeypatch)
    service = get_auction_service(settings)

    with service.book_pool.connection() as conn, conn.transaction():
        conn.execute(
            "ALTER TABLE auction_book_identity DISABLE TRIGGER auction_book_identity_immutable"
        )
        conn.execute("DELETE FROM auction_book_identity")

    missing_resp = client.post(
        "/internal/gateway/auction/orders/ready",
        headers=_headers(),
        json={"limit": 10},
    )
    err = _assert_typed_error(missing_resp, 503, ERROR_TYPE_POOL_UNAVAILABLE)
    assert err["message"] == "Pool is not available"

    with service.book_pool.connection() as conn, conn.transaction():
        conn.execute("INSERT INTO auction_book_identity (book_id) VALUES ('0123456789ab')")
        conn.execute(
            "ALTER TABLE auction_book_identity ENABLE TRIGGER auction_book_identity_immutable"
        )

    orig_book_id = AuctionBook.book_id
    book_id_calls = [0]

    def spy_book_id(self: AuctionBook) -> str:
        book_id_calls[0] += 1
        return orig_book_id(self)

    monkeypatch.setattr(AuctionBook, "book_id", spy_book_id)

    first_ok = client.post(
        "/internal/gateway/auction/orders/ready",
        headers=_headers(),
        json={"limit": 10},
    )
    assert first_ok.status_code == 200, first_ok.text
    assert first_ok.json() == {"data": {"orders": []}}
    assert book_id_calls[0] == 1

    second_ok = client.post(
        "/internal/gateway/auction/orders/ready",
        headers=_headers(),
        json={"limit": 10},
    )
    assert second_ok.status_code == 200, second_ok.text
    assert second_ok.json() == {"data": {"orders": []}}
    assert book_id_calls[0] == 1


def test_pg_register_order_other_workspace_answers_404_not_found_and_overflow_replay_is_409(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, settings = _pg_app_client(
        pg_dsn,
        scratch_schema,
        monkeypatch,
        quotes={"A": {"value": 10_000}},
    )
    service = get_auction_service(settings)

    _, key_a = _seed_workspace_and_key(
        user_id="u-iso-a",
        email="iso-a@example.com",
        ws_name="ws-iso-a",
        credits=50_000_000,
    )
    b_initial = 25_000_000
    ws_b, key_b = _seed_workspace_and_key(
        user_id="u-iso-b",
        email="iso-b@example.com",
        ws_name="ws-iso-b",
        credits=b_initial,
    )

    body_a = {
        "order_id": "ord-iso-a",
        "batch_id": "batch-iso-a",
        "api_key_lookup_hash": key_a.lookup_hash,
        "grade": "advanced",
        "limit_bps": 10_000,
        "lifetime_seconds": 3600,
        "on_deadline": "spot",
        "requests": [[1_000, 100]],
    }
    reg_a = client.post(
        "/internal/gateway/auction/orders/register",
        headers=_headers(),
        json=body_a,
    )
    assert reg_a.status_code == 200, reg_a.text
    order_before = service.book.get_order("ord-iso-a")
    assert order_before is not None

    overflow_requests = [[0, 20_000_000_000_000]]
    bodies_b = [
        {**body_a, "api_key_lookup_hash": key_b.lookup_hash},
        {
            **body_a,
            "api_key_lookup_hash": key_b.lookup_hash,
            "batch_id": "batch-iso-b-diff",
            "requests": [[2_000, 200]],
        },
        {
            **body_a,
            "api_key_lookup_hash": key_b.lookup_hash,
            "batch_id": "batch-iso-b-overflow",
            "requests": overflow_requests,
        },
    ]
    error_payloads: list[dict[str, Any]] = []
    for body_b in bodies_b:
        resp_b = client.post(
            "/internal/gateway/auction/orders/register",
            headers=_headers(),
            json=body_b,
        )
        _assert_typed_error(resp_b, 404, ErrorType.NOT_FOUND)
        error_payloads.append(resp_b.json())

    assert error_payloads[0] == error_payloads[1] == error_payloads[2]
    assert service.book.get_order("ord-iso-a") == order_before
    b_bal = live_credit_summary(ws_b, store=STORE)
    assert b_bal is not None and b_bal["available"] == b_initial

    # A's own replay with an overflowing request list answers 409 conflict.
    resp_a_overflow = client.post(
        "/internal/gateway/auction/orders/register",
        headers=_headers(),
        json={**body_a, "requests": overflow_requests},
    )
    _assert_typed_error(resp_a_overflow, 409, ErrorType.CONFLICT)
    assert service.book.get_order("ord-iso-a") == order_before


def test_pg_unanswered_hold_returns_pending_new_then_status_becomes_new(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, settings = _pg_app_client(pg_dsn, scratch_schema, monkeypatch)
    service = get_auction_service(settings)

    _, buyer_key = _seed_workspace_and_key(
        user_id="u-unans-buyer",
        email="unans-buyer@example.com",
        ws_name="ws-unans-buyer",
        credits=20_000_000,
    )

    orig_debit = InMemoryStore.debit_workspace_guarded
    unanswered_mode = [True]

    def spy_debit(
        self: InMemoryStore,
        workspace_id: str,
        amount_microdollars: int,
        event_id: str,
        *,
        kind: str,
        **kwargs: Any,
    ) -> str:
        if unanswered_mode[0]:
            return "insufficient"
        return orig_debit(self, workspace_id, amount_microdollars, event_id, kind=kind, **kwargs)

    monkeypatch.setattr(InMemoryStore, "debit_workspace_guarded", spy_debit)

    reg = client.post(
        "/internal/gateway/auction/orders/register",
        headers=_headers(),
        json={
            "order_id": "ord-unans-1",
            "batch_id": "batch-unans-1",
            "api_key_lookup_hash": buyer_key.lookup_hash,
            "grade": "advanced",
            "limit_bps": 10_000,
            "lifetime_seconds": 3600,
            "on_deadline": "spot",
            "requests": [[10_000, 1_000]],
        },
    )
    assert reg.status_code == 200, reg.text
    reg_data = reg.json()["data"]
    assert reg_data["status"] == "pending_new"
    assert reg_data["status"] not in ("new", "rejected")
    assert reg_data["created"] is True

    st_pending = client.post(
        "/internal/gateway/auction/orders/status",
        headers=_headers(),
        json={"order_id": "ord-unans-1", "api_key_lookup_hash": buyer_key.lookup_hash},
    )
    assert st_pending.status_code == 200, st_pending.text
    assert st_pending.json()["data"]["status"] == "pending_new"

    # Credit store now answers "accepted"; the ledger worker decides the hold.
    unanswered_mode[0] = False
    service.worker.drain()

    st_new = client.post(
        "/internal/gateway/auction/orders/status",
        headers=_headers(),
        json={"order_id": "ord-unans-1", "api_key_lookup_hash": buyer_key.lookup_hash},
    )
    assert st_new.status_code == 200, st_new.text
    assert st_new.json()["data"]["status"] == "new"


def test_pg_positive_tokens_rounding_to_zero_charge_writes_no_usage_and_no_zero_ledger_event(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, settings = _pg_app_client(pg_dsn, scratch_schema, monkeypatch)
    service = get_auction_service(settings)

    starting_buyer_credits = 15_000_000
    buyer_ws, buyer_key = _seed_workspace_and_key(
        user_id="u-rzero-buyer",
        email="rzero-buyer@example.com",
        ws_name="ws-rzero-buyer",
        credits=starting_buyer_credits,
    )
    seller_ws, _ = _seed_workspace_and_key(
        user_id="u-rzero-seller",
        email="rzero-seller@example.com",
        ws_name="ws-rzero-seller",
        credits=0,
    )

    # Low price so 145 weighted tokens * 1_000_000 / 1_000_000_000 = 0.145 -> rounds to 0 microdollars.
    service.book.place_offer(
        offer_id="off-rzero",
        grade="advanced",
        owner=seller_ws,
        provider="tinfoil",
        model="acme/rzero-model",
        limit_price=1_000_000,
        max_concurrency=5,
    )
    service.book.resume_offer("off-rzero")

    recorded_credits: list[tuple[str, int, str]] = []
    recorded_debits: list[tuple[str, int, str, str]] = []
    recorded_generations: list[Generation] = []

    orig_credit = InMemoryStore.credit_workspace_once
    orig_debit = InMemoryStore.debit_workspace_guarded
    orig_gen = InMemoryStore.record_prepaid_generation

    def spy_credit(
        self: InMemoryStore,
        workspace_id: str,
        amount_microdollars: int,
        event_id: str,
    ) -> bool:
        recorded_credits.append((workspace_id, amount_microdollars, event_id))
        return orig_credit(self, workspace_id, amount_microdollars, event_id)

    def spy_debit(
        self: InMemoryStore,
        workspace_id: str,
        amount_microdollars: int,
        event_id: str,
        *,
        kind: str,
        **kwargs: Any,
    ) -> str:
        recorded_debits.append((workspace_id, amount_microdollars, event_id, kind))
        return orig_debit(self, workspace_id, amount_microdollars, event_id, kind=kind, **kwargs)

    def spy_gen(self: InMemoryStore, generation: Generation) -> bool:
        recorded_generations.append(generation)
        return orig_gen(self, generation)

    monkeypatch.setattr(InMemoryStore, "credit_workspace_once", spy_credit)
    monkeypatch.setattr(InMemoryStore, "debit_workspace_guarded", spy_debit)
    monkeypatch.setattr(InMemoryStore, "record_prepaid_generation", spy_gen)

    reg = client.post(
        "/internal/gateway/auction/orders/register",
        headers=_headers(),
        json={
            "order_id": "ord-rzero",
            "batch_id": "batch-rzero",
            "api_key_lookup_hash": buyer_key.lookup_hash,
            "grade": "advanced",
            "limit_bps": 10_000,
            "lifetime_seconds": 3600,
            "on_deadline": "spot",
            "requests": [[10_000, 1_000]],
        },
    )
    assert reg.status_code == 200, reg.text
    assert reg.json()["data"]["status"] == "new"

    service.book.run_round("advanced", index_level=500_000_000)
    gw_id = "pool:batch-rzero"
    claim = client.post(
        "/internal/gateway/auction/grants/claim",
        headers=_headers(),
        json={"order_id": "ord-rzero", "gateway_id": gw_id, "limit": 5, "lease_seconds": 300},
    )
    assert claim.status_code == 200, claim.text
    grant_id = claim.json()["data"]["grants"][0]["grant_id"]

    # Positive token counts whose charge rounds to 0 microdollars.
    settle = client.post(
        "/internal/gateway/auction/grants/settle",
        headers=_headers(),
        json={
            "grant_id": grant_id,
            "gateway_id": gw_id,
            "delivered_quantity": 1,
            "input_tokens": 10,
            "output_tokens": 1,
            "cached_tokens": 5,
        },
    )
    assert settle.status_code == 200, settle.text
    assert settle.json()["data"] == {
        "grant_id": grant_id,
        "status": "settled",
        "charged_microdollars": 0,
        "provider_microdollars": 0,
        "fee_microdollars": 0,
    }

    book_id = service.book.book_id()
    expected_charge_event = ledger_event_id(book_id, f"charge:{grant_id}")
    assert recorded_generations == []
    assert STORE.generation_store.generations == {}
    assert all(row.kind is not OutboxKind.CHARGE for row in service.book.list_order_outbox("ord-rzero"))
    assert len(recorded_debits) == 1
    assert len(recorded_credits) == 1
    assert all(amt > 0 for _, amt, _ in recorded_credits)
    assert all(amt > 0 for _, amt, _, _ in recorded_debits)
    assert all(ev != expected_charge_event for _, _, ev in recorded_credits)
    assert all(ev != expected_charge_event for _, _, ev, _ in recorded_debits)
    assert service.book.pending_ledger_instructions(order_id="ord-rzero") == ()

    buyer_bal = live_credit_summary(buyer_ws, store=STORE)
    seller_bal = live_credit_summary(seller_ws, store=STORE)
    assert buyer_bal is not None and buyer_bal["available"] == starting_buyer_credits
    assert seller_bal is not None and seller_bal["available"] == 0


def test_pg_lapsed_grants_overload_and_settle_routes(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, settings = _pg_app_client(pg_dsn, scratch_schema, monkeypatch)
    service = get_auction_service(settings)

    _, buyer_key = _seed_workspace_and_key(
        user_id="u-lap-buyer",
        email="lap-buyer@example.com",
        ws_name="ws-lap-buyer",
        credits=30_000_000,
    )
    seller_ws, _ = _seed_workspace_and_key(
        user_id="u-lap-seller",
        email="lap-seller@example.com",
        ws_name="ws-lap-seller",
        credits=0,
    )

    service.book.place_offer(
        offer_id="off-lap",
        grade="advanced",
        owner=seller_ws,
        provider="tinfoil",
        model="acme/lap-model",
        limit_price=40_000_000,
        max_concurrency=10,
    )
    service.book.resume_offer("off-lap")

    for suffix in ("mine", "other", "unclaimed"):
        reg = client.post(
            "/internal/gateway/auction/orders/register",
            headers=_headers(),
            json={
                "order_id": f"ord-lap-{suffix}",
                "batch_id": f"batch-lap-{suffix}",
                "api_key_lookup_hash": buyer_key.lookup_hash,
                "grade": "advanced",
                "limit_bps": 10_000,
                "lifetime_seconds": 3600,
                "on_deadline": "spot",
                "requests": [[10_000, 1_000]],
            },
        )
        assert reg.status_code == 200, reg.text

    round_res = service.book.run_round("advanced", index_level=500_000_000)
    assert len(round_res.grants) == 3

    claim_mine = client.post(
        "/internal/gateway/auction/grants/claim",
        headers=_headers(),
        json={"order_id": "ord-lap-mine", "gateway_id": "pool:mine", "limit": 1, "lease_seconds": 60},
    )
    assert claim_mine.status_code == 200, claim_mine.text
    g_mine_id = claim_mine.json()["data"]["grants"][0]["grant_id"]

    claim_other = client.post(
        "/internal/gateway/auction/grants/claim",
        headers=_headers(),
        json={"order_id": "ord-lap-other", "gateway_id": "pool:other", "limit": 1, "lease_seconds": 60},
    )
    assert claim_other.status_code == 200, claim_other.text
    g_other_id = claim_other.json()["data"]["grants"][0]["grant_id"]

    g_unclaimed_id = next(
        g.grant_id for g in round_res.grants if g.order_id == "ord-lap-unclaimed"
    )

    with service.book_pool.connection() as conn, conn.transaction():
        conn.execute(
            """
            UPDATE auction_grants
            SET lease_expires_at = now() - interval '10 seconds'
            WHERE grant_id = ANY(%s)
            """,
            [[g_mine_id, g_other_id]],
        )

    lapsed = service.book.lapse_grants(offered_max_age_seconds=0)
    assert {g.grant_id for g in lapsed.grants} == {g_mine_id, g_other_id, g_unclaimed_id}
    assert service.book.get_grant(g_mine_id).status is GrantStatus.LAPSED  # type: ignore[union-attr]
    assert service.book.get_grant(g_mine_id).claimed_by == "pool:mine"  # type: ignore[union-attr]
    assert service.book.get_grant(g_other_id).status is GrantStatus.LAPSED  # type: ignore[union-attr]
    assert service.book.get_grant(g_other_id).claimed_by == "pool:other"  # type: ignore[union-attr]
    assert service.book.get_grant(g_unclaimed_id).status is GrantStatus.LAPSED  # type: ignore[union-attr]
    assert service.book.get_grant(g_unclaimed_id).claimed_by is None  # type: ignore[union-attr]

    # grants/settle: 409 when lapsed in this gateway's hands; 404 when unclaimed or last held by another.
    settle_tail = {
        "delivered_quantity": 1,
        "input_tokens": 100,
        "output_tokens": 10,
        "cached_tokens": 0,
    }
    resp_settle_mine = client.post(
        "/internal/gateway/auction/grants/settle",
        headers=_headers(),
        json={"grant_id": g_mine_id, "gateway_id": "pool:mine", **settle_tail},
    )
    _assert_typed_error(resp_settle_mine, 409, ErrorType.CONFLICT)

    resp_settle_unclaimed = client.post(
        "/internal/gateway/auction/grants/settle",
        headers=_headers(),
        json={"grant_id": g_unclaimed_id, "gateway_id": "pool:mine", **settle_tail},
    )
    _assert_typed_error(resp_settle_unclaimed, 404, ErrorType.NOT_FOUND)

    resp_settle_other = client.post(
        "/internal/gateway/auction/grants/settle",
        headers=_headers(),
        json={"grant_id": g_other_id, "gateway_id": "pool:mine", **settle_tail},
    )
    _assert_typed_error(resp_settle_other, 404, ErrorType.NOT_FOUND)

    # grants/overload: 404 when lapsed unclaimed; accepted and counted when lapsed in this gateway's hands.
    resp_ov_unclaimed = client.post(
        "/internal/gateway/auction/grants/overload",
        headers=_headers(),
        json={"grant_id": g_unclaimed_id, "gateway_id": "pool:mine", "status_code": 503},
    )
    _assert_typed_error(resp_ov_unclaimed, 404, ErrorType.NOT_FOUND)

    for _ in range(3):
        resp_ov_mine = client.post(
            "/internal/gateway/auction/grants/overload",
            headers=_headers(),
            json={"grant_id": g_mine_id, "gateway_id": "pool:mine", "status_code": 503},
        )
        assert resp_ov_mine.status_code == 200, resp_ov_mine.text
        assert resp_ov_mine.json() == {"data": {"offer_paused": True}}

    paused_offer = service.book.get_offer("off-lap")
    assert paused_offer is not None
    assert paused_offer.status is OfferStatus.PAUSED
    assert paused_offer.paused_for == OFFER_PAUSED_FOR_ERRORS


def test_pg_register_order_replay_succeeds_when_index_unavailable(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    quotes: dict[str, dict[str, Any]] = {"A": {"value": 500}, "B": {"value": 133}}
    client, settings = _pg_app_client(pg_dsn, scratch_schema, monkeypatch, quotes=quotes)
    service = get_auction_service(settings)

    _, buyer_key = _seed_workspace_and_key(
        user_id="u-stale-idx",
        email="stale-idx@example.com",
        ws_name="ws-stale-idx",
        credits=20_000_000,
    )
    body = {
        "order_id": "ord-stale-idx",
        "batch_id": "batch-stale-idx",
        "api_key_lookup_hash": buyer_key.lookup_hash,
        "grade": "advanced",
        "limit_bps": 10_000,
        "lifetime_seconds": 3600,
        "on_deadline": "spot",
        "requests": [[10_000, 1_000]],
    }
    first = client.post(
        "/internal/gateway/auction/orders/register",
        headers=_headers(),
        json=body,
    )
    assert first.status_code == 200, first.text
    first_data = first.json()["data"]
    assert first_data["created"] is True

    # Make the grade's index level unavailable (index_level returns None).
    quotes["A"]["value"] = None
    assert service.index_level("advanced") is None

    replay = client.post(
        "/internal/gateway/auction/orders/register",
        headers=_headers(),
        json=body,
    )
    assert replay.status_code == 200, replay.text
    assert replay.json()["data"] == {**first_data, "created": False}

    # A brand-new order on that grade still gets 503 pool_index_unavailable.
    fresh = client.post(
        "/internal/gateway/auction/orders/register",
        headers=_headers(),
        json={**body, "order_id": "ord-stale-new", "batch_id": "batch-stale-new"},
    )
    _assert_typed_error(fresh, 503, ERROR_TYPE_POOL_INDEX_UNAVAILABLE)


@pytest.mark.parametrize(
    "field_name",
    [
        "grade",
        "batch_id",
        "limit_bps",
        "lifetime_seconds",
        "on_deadline",
        "api_key_lookup_hash",
    ],
)
def test_pg_register_order_replay_differs_in_one_field_answers_409_conflict(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
    field_name: str,
) -> None:
    client, settings = _pg_app_client(pg_dsn, scratch_schema, monkeypatch)
    service = get_auction_service(settings)

    buyer_ws, key_one = _seed_workspace_and_key(
        user_id=f"u-diff-{field_name}",
        email=f"diff-{field_name}@example.com",
        ws_name=f"ws-diff-{field_name}",
        credits=20_000_000,
    )
    _, key_two = STORE.create_api_key(
        workspace_id=buyer_ws,
        name=f"key-two-{field_name}",
        creator_user_id=f"u-diff-{field_name}",
    )

    base_body: dict[str, Any] = {
        "order_id": f"ord-diff-{field_name}",
        "batch_id": f"batch-diff-{field_name}",
        "api_key_lookup_hash": key_one.lookup_hash,
        "grade": "advanced",
        "limit_bps": 10_000,
        "lifetime_seconds": 3600,
        "on_deadline": "spot",
        "requests": [[10_000, 1_000]],
    }
    first = client.post(
        "/internal/gateway/auction/orders/register",
        headers=_headers(),
        json=base_body,
    )
    assert first.status_code == 200, first.text
    stored_before = service.book.get_order(base_body["order_id"])
    assert stored_before is not None

    mutated_values: dict[str, Any] = {
        "grade": "professional",
        "batch_id": f"batch-diff-other-{field_name}",
        "limit_bps": 9_000,
        "lifetime_seconds": 7200,
        "on_deadline": "cancel",
        "api_key_lookup_hash": key_two.lookup_hash,
    }
    mutated_body = {**base_body, field_name: mutated_values[field_name]}
    replay = client.post(
        "/internal/gateway/auction/orders/register",
        headers=_headers(),
        json=mutated_body,
    )
    _assert_typed_error(replay, 409, ErrorType.CONFLICT)
    assert service.book.get_order(base_body["order_id"]) == stored_before


@pytest.mark.parametrize(
    ("case_id", "injection", "exc_cls", "expected_step"),
    [
        ("ledger_runtime_error", "ledger", RuntimeError, None),
        ("refresh_auction_unavailable", "refresh", AuctionUnavailable, None),
        ("refresh_view_unavailable", "refresh", ViewUnavailable, None),
        ("refresh_pool_timeout", "refresh", psycopg_pool.PoolTimeout, None),
        ("refresh_operational_error", "refresh", psycopg.OperationalError, None),
        ("refresh_runtime_error", "refresh", RuntimeError, None),
        (
            "registration_operational_error",
            "registration",
            psycopg.OperationalError,
            "registration",
        ),
        (
            "registration_pool_timeout",
            "registration",
            psycopg_pool.PoolTimeout,
            "registration",
        ),
        ("registration_runtime_error", "registration", RuntimeError, "registration"),
        (
            "place_commit_then_operational_error",
            "place_after_commit",
            psycopg.OperationalError,
            "place",
        ),
        (
            "replay_pool_timeout",
            "replay_pool_timeout",
            psycopg_pool.PoolTimeout,
            "replay",
        ),
    ],
)
def test_pg_register_order_failure_after_placement_never_gives_final_refusal(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    case_id: str,
    injection: str,
    exc_cls: type[Exception],
    expected_step: str | None,
) -> None:
    client, settings = _pg_app_client(pg_dsn, scratch_schema, monkeypatch)
    service = get_auction_service(settings)
    assert isinstance(service.worker, AuctionLedgerWorker)
    worker = service.worker

    _, buyer_key = _seed_workspace_and_key(
        user_id=f"u-after-{case_id}",
        email=f"after-{case_id}@example.com",
        ws_name=f"ws-after-{case_id}",
        credits=20_000_000,
    )
    order_id = f"ord-after-{case_id}"
    expected_ceiling = ceiling_price(500_000_000, 10_000)
    expected_hold = order_hold(expected_ceiling, [(10_000, 1_000)])
    body = {
        "order_id": order_id,
        "batch_id": f"batch-after-{case_id}",
        "api_key_lookup_hash": buyer_key.lookup_hash,
        "grade": "advanced",
        "limit_bps": 10_000,
        "lifetime_seconds": 3600,
        "on_deadline": "spot",
        "requests": [[10_000, 1_000]],
    }
    marker = f"secret-after-marker-{case_id}-do-not-leak"

    order_before_replay: Order | None = None
    if injection == "replay_pool_timeout":
        seed_resp = client.post(
            "/internal/gateway/auction/orders/register",
            headers=_headers(),
            json=body,
        )
        assert seed_resp.status_code == 200, seed_resp.text
        assert seed_resp.json()["data"]["created"] is True
        order_before_replay = service.book.get_order(order_id)
        assert order_before_replay is not None
        caplog.clear()

    fired = [False]
    with caplog.at_level(logging.DEBUG), monkeypatch.context() as mp:
        if injection == "ledger":
            orig_apply = worker.apply

            def _fail_apply_once(oid: str) -> Any:
                if not fired[0]:
                    fired[0] = True
                    raise exc_cls(marker)
                return orig_apply(oid)

            mp.setattr(worker, "apply", _fail_apply_once)
        elif injection == "refresh":
            orig_apply = worker.apply
            orig_get_order = service.book.get_order
            armed = [False]

            def _apply_then_arm(oid: str) -> Any:
                try:
                    return orig_apply(oid)
                finally:
                    armed[0] = True

            def _fail_refresh_once(oid: str) -> Any:
                if armed[0] and not fired[0]:
                    fired[0] = True
                    armed[0] = False
                    raise exc_cls(marker)
                return orig_get_order(oid)

            mp.setattr(worker, "apply", _apply_then_arm)
            mp.setattr(service.book, "get_order", _fail_refresh_once)
        elif injection == "registration":
            orig_record = GatewayDesk._record_registration

            def _fail_record_once(self: GatewayDesk, oid: str) -> bool:
                if not fired[0]:
                    fired[0] = True
                    raise exc_cls(marker)
                return orig_record(self, oid)

            mp.setattr(GatewayDesk, "_record_registration", _fail_record_once)
        elif injection == "place_after_commit":
            orig_place = service.book.place_order

            def _commit_then_raise(**kwargs: Any) -> Order:
                placed = orig_place(**kwargs)
                if not fired[0]:
                    fired[0] = True
                    raise exc_cls(marker)
                return placed

            mp.setattr(service.book, "place_order", _commit_then_raise)
        elif injection == "replay_pool_timeout":
            orig_place = service.book.place_order

            def _fail_replay_once(**kwargs: Any) -> Order:
                if not fired[0]:
                    fired[0] = True
                    raise exc_cls(marker)
                return orig_place(**kwargs)

            mp.setattr(service.book, "place_order", _fail_replay_once)
        else:
            raise AssertionError(f"unexpected injection {injection!r}")

        first = client.post(
            "/internal/gateway/auction/orders/register",
            headers=_headers(),
            json=body,
        )

    assert fired[0] is True
    _assert_not_final_refusal(first)

    stored = service.book.get_order(order_id)
    assert stored is not None
    assert stored.limit_price == expected_ceiling
    assert stored.hold_microdollars == expected_hold
    if order_before_replay is not None:
        assert stored == order_before_replay

    formatter = logging.Formatter()
    if expected_step is None:
        assert first.status_code == 200, first.text
        first_data = first.json()["data"]
        assert first_data["order_id"] == order_id
        assert first_data["status"] == "pending_new"
        assert first_data["created"] is True
        assert first_data["ceiling_price"] == expected_ceiling
        assert first_data["hold_microdollars"] == expected_hold
        assert marker not in first.text
        for record in caplog.records:
            assert marker not in formatter.format(record)
    else:
        err = _assert_typed_error(first, 503, ErrorType.SERVICE_UNAVAILABLE)
        assert err["type"] == "service_unavailable"
        assert err["message"] == (
            "The outcome of this registration is unknown. "
            "Replay it with the same order id and body, or ask the order's status."
        )
        assert marker not in first.text
        for record in caplog.records:
            assert marker not in formatter.format(record)
        unknown_records = [
            r for r in caplog.records if "auction_desk.register_outcome_unknown" in r.getMessage()
        ]
        assert len(unknown_records) == 1
        assert unknown_records[0].levelno == logging.ERROR
        assert unknown_records[0].exc_info is None
        assert unknown_records[0].getMessage() == (
            f"auction_desk.register_outcome_unknown order_id={order_id} "
            f"step={expected_step} error_type={exc_cls.__name__}"
        )

    replay = client.post(
        "/internal/gateway/auction/orders/register",
        headers=_headers(),
        json=body,
    )
    assert replay.status_code == 200, replay.text
    replay_data = replay.json()["data"]
    assert replay_data["order_id"] == order_id
    assert replay_data["ceiling_price"] == expected_ceiling
    assert replay_data["hold_microdollars"] == expected_hold

    if injection == "ledger":
        assert replay_data["created"] is False
    elif injection == "refresh":
        assert replay_data["created"] is False
        assert replay_data["status"] == "new"
    elif injection == "registration":
        assert replay_data["created"] is True
        second_replay = client.post(
            "/internal/gateway/auction/orders/register",
            headers=_headers(),
            json=body,
        )
        assert second_replay.status_code == 200, second_replay.text
        second_data = second_replay.json()["data"]
        assert second_data["order_id"] == order_id
        assert second_data["ceiling_price"] == expected_ceiling
        assert second_data["hold_microdollars"] == expected_hold
        assert second_data["created"] is False
    elif injection == "place_after_commit":
        assert replay_data["created"] is True
    elif injection == "replay_pool_timeout":
        assert replay_data["created"] is False


@pytest.mark.parametrize(
    ("case_id", "expected_status", "expected_type"),
    [
        ("index_unavailable", 503, ERROR_TYPE_POOL_INDEX_UNAVAILABLE),
        ("auction_disabled", 503, ERROR_TYPE_POOL_UNAVAILABLE),
        ("pool_timeout_first_read", 503, ERROR_TYPE_POOL_UNAVAILABLE),
        ("pool_timeout_first_place", 503, ERROR_TYPE_POOL_UNAVAILABLE),
        ("halted_grade", 422, ERROR_TYPE_POOL_RULE_REFUSED),
        ("untradable_grade", 422, ERROR_TYPE_POOL_RULE_REFUSED),
    ],
)
def test_pg_register_order_refusal_before_placement_leaves_no_order_outbox_registration_or_hold(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    case_id: str,
    expected_status: int,
    expected_type: str,
) -> None:
    quotes: dict[str, dict[str, Any]] = {"A": {"value": 500}, "B": {"value": 133}}
    client, settings = _pg_app_client(pg_dsn, scratch_schema, monkeypatch, quotes=quotes)
    service = get_auction_service(settings)

    starting_credits = 20_000_000
    buyer_ws, buyer_key = _seed_workspace_and_key(
        user_id=f"u-before-{case_id}",
        email=f"before-{case_id}@example.com",
        ws_name=f"ws-before-{case_id}",
        credits=starting_credits,
    )
    bal_before = live_credit_summary(buyer_ws, store=STORE)
    assert bal_before is not None
    assert bal_before["available"] == starting_credits
    assert bal_before["reserved"] == 0

    order_id = f"ord-before-{case_id}"
    body = {
        "order_id": order_id,
        "batch_id": f"batch-before-{case_id}",
        "api_key_lookup_hash": buyer_key.lookup_hash,
        "grade": "efficient" if case_id == "untradable_grade" else "advanced",
        "limit_bps": 10_000,
        "lifetime_seconds": 3600,
        "on_deadline": "spot",
        "requests": [[10_000, 1_000]],
    }

    target_client = client
    with caplog.at_level(logging.DEBUG), monkeypatch.context() as mp:
        if case_id == "index_unavailable":
            quotes["A"]["value"] = None
        elif case_id == "auction_disabled":
            target_client = TestClient(
                create_app(
                    _make_settings(auction_enabled=False),
                    configure_store_arg=False,
                    init_observability=False,
                )
            )
        elif case_id == "pool_timeout_first_read":

            def _timeout_read(_oid: str) -> Order | None:
                raise psycopg_pool.PoolTimeout("pool-timeout-first-read")

            mp.setattr(service.book, "get_order", _timeout_read)
        elif case_id == "pool_timeout_first_place":

            def _timeout_place(**_kwargs: Any) -> Order:
                raise psycopg_pool.PoolTimeout("pool-timeout-first-place")

            mp.setattr(service.book, "place_order", _timeout_place)
        elif case_id == "halted_grade":
            service.book.halt_grade("advanced", "maintenance")
        elif case_id == "untradable_grade":
            pass
        else:
            raise AssertionError(f"unexpected case_id {case_id!r}")

        resp = target_client.post(
            "/internal/gateway/auction/orders/register",
            headers=_headers(),
            json=body,
        )

    _assert_typed_error(resp, expected_status, expected_type)
    assert not [
        r for r in caplog.records if "auction_desk.register_outcome_unknown" in r.getMessage()
    ]

    assert service.book.get_order(order_id) is None
    with service.book_pool.connection() as conn, conn.transaction():
        orders_count = conn.execute(
            "SELECT count(*) FROM auction_orders WHERE order_id = %s",
            [order_id],
        ).fetchone()
        outbox_count = conn.execute(
            "SELECT count(*) FROM auction_ledger_outbox WHERE order_id = %s",
            [order_id],
        ).fetchone()
        reg_count = conn.execute(
            "SELECT count(*) FROM auction_order_registrations WHERE order_id = %s",
            [order_id],
        ).fetchone()
    assert orders_count == (0,)
    assert outbox_count == (0,)
    assert reg_count == (0,)

    bal_after = live_credit_summary(buyer_ws, store=STORE)
    assert bal_after == bal_before
    assert bal_after is not None
    assert bal_after["available"] == starting_credits
    assert bal_after["reserved"] == 0


def test_pg_register_order_insufficient_credit_answers_rejected_and_replays_cleanly(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, settings = _pg_app_client(pg_dsn, scratch_schema, monkeypatch)
    service = get_auction_service(settings)

    starting_credits = 1_000
    buyer_ws, buyer_key = _seed_workspace_and_key(
        user_id="u-rej-buyer",
        email="rej-buyer@example.com",
        ws_name="ws-rej-buyer",
        credits=starting_credits,
    )
    bal_before = live_credit_summary(buyer_ws, store=STORE)
    assert bal_before is not None
    assert bal_before["available"] == starting_credits
    assert bal_before["reserved"] == 0

    order_id = "ord-rej-1"
    body = {
        "order_id": order_id,
        "batch_id": "batch-rej-1",
        "api_key_lookup_hash": buyer_key.lookup_hash,
        "grade": "advanced",
        "limit_bps": 10_000,
        "lifetime_seconds": 3600,
        "on_deadline": "spot",
        "requests": [[10_000, 1_000]],
    }
    resp = client.post(
        "/internal/gateway/auction/orders/register",
        headers=_headers(),
        json=body,
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["order_id"] == order_id
    assert data["status"] == "rejected"
    assert data["created"] is True
    assert data["hold_microdollars"] > starting_credits

    stored = service.book.get_order(order_id)
    assert stored is not None
    assert stored.state.status is OrderStatus.REJECTED

    outbox = service.book.list_order_outbox(order_id)
    holds = [row for row in outbox if row.kind is OutboxKind.HOLD]
    assert len(holds) == 1
    assert holds[0].applied_at is not None
    assert holds[0].refused is True
    assert service.book.pending_ledger_instructions(order_id=order_id) == ()

    bal_after = live_credit_summary(buyer_ws, store=STORE)
    assert bal_after == bal_before
    assert bal_after is not None
    assert bal_after["available"] == starting_credits
    assert bal_after["reserved"] == 0

    replay = client.post(
        "/internal/gateway/auction/orders/register",
        headers=_headers(),
        json=body,
    )
    assert replay.status_code == 200, replay.text
    assert replay.json()["data"] == {**data, "created": False}
    assert live_credit_summary(buyer_ws, store=STORE) == bal_before


def test_pg_cancel_order_across_pending_new_expired_rejected_and_filled(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, settings = _pg_app_client(pg_dsn, scratch_schema, monkeypatch)
    service = get_auction_service(settings)

    buyer_ws, buyer_key = _seed_workspace_and_key(
        user_id="u-cstates-buyer",
        email="cstates-buyer@example.com",
        ws_name="ws-cstates-buyer",
        credits=30_000_000,
    )
    seller_ws, _ = _seed_workspace_and_key(
        user_id="u-cstates-seller",
        email="cstates-seller@example.com",
        ws_name="ws-cstates-seller",
        credits=0,
    )

    def _cancel(order_id: str) -> dict[str, Any]:
        resp = client.post(
            "/internal/gateway/auction/orders/cancel",
            headers=_headers(),
            json={"order_id": order_id, "api_key_lookup_hash": buyer_key.lookup_hash},
        )
        assert resp.status_code == 200, resp.text
        return resp.json()["data"]

    # 1. pending_new -> transitions to canceled.
    service.book.place_order(
        order_id="ord-st-pending",
        grade="advanced",
        owner=buyer_ws,
        batch_id="batch-st-pending",
        limit_price=50_000_000,
        limit_bps=10_000,
        quantity=1,
        hold_microdollars=100_000,
        lifetime_seconds=3600,
        on_deadline=OnDeadline.SPOT,
        api_key_hash=buyer_key.hash,
    )
    assert service.book.get_order("ord-st-pending").state.status is OrderStatus.PENDING_NEW  # type: ignore[union-attr]
    assert _cancel("ord-st-pending") == {"order_id": "ord-st-pending", "status": "canceled"}

    # 2. expired -> stays expired and answers its status again.
    service.book.place_order(
        order_id="ord-st-expired",
        grade="advanced",
        owner=buyer_ws,
        batch_id="batch-st-expired",
        limit_price=50_000_000,
        limit_bps=10_000,
        quantity=1,
        hold_microdollars=100_000,
        lifetime_seconds=3600,
        on_deadline=OnDeadline.CANCEL,
        api_key_hash=buyer_key.hash,
    )
    service.book.record_hold_result("ord-st-expired", refused=False)
    with service.book_pool.connection() as conn, conn.transaction():
        conn.execute(
            """
            UPDATE auction_orders
            SET created_at = now() - interval '2 minutes',
                deadline = now() - interval '1 minute'
            WHERE order_id = %s
            """,
            ["ord-st-expired"],
        )
    exp_round = service.book.run_round("advanced")
    assert "ord-st-expired" in exp_round.expired_order_ids
    assert service.book.get_order("ord-st-expired").state.status is OrderStatus.EXPIRED  # type: ignore[union-attr]
    assert _cancel("ord-st-expired") == {"order_id": "ord-st-expired", "status": "expired"}

    # 3. rejected -> stays rejected and answers its status again.
    service.book.place_order(
        order_id="ord-st-rejected",
        grade="advanced",
        owner=buyer_ws,
        batch_id="batch-st-rejected",
        limit_price=50_000_000,
        limit_bps=10_000,
        quantity=1,
        hold_microdollars=100_000,
        lifetime_seconds=3600,
        on_deadline=OnDeadline.SPOT,
        api_key_hash=buyer_key.hash,
    )
    service.book.record_hold_result("ord-st-rejected", refused=True)
    assert service.book.get_order("ord-st-rejected").state.status is OrderStatus.REJECTED  # type: ignore[union-attr]
    assert _cancel("ord-st-rejected") == {"order_id": "ord-st-rejected", "status": "rejected"}

    # 4. filled: (a) complete (all delivered) answers filled; (b) granted not yet delivered cancels.
    service.book.place_offer(
        offer_id="off-cstates",
        grade="advanced",
        owner=seller_ws,
        provider="tinfoil",
        model="acme/cstates-model",
        limit_price=40_000_000,
        max_concurrency=10,
    )
    service.book.resume_offer("off-cstates")

    for oid, bid in (
        ("ord-st-filled-complete", "batch-st-filled-complete"),
        ("ord-st-filled-granted", "batch-st-filled-granted"),
    ):
        service.book.place_order(
            order_id=oid,
            grade="advanced",
            owner=buyer_ws,
            batch_id=bid,
            limit_price=50_000_000,
            limit_bps=10_000,
            quantity=1,
            hold_microdollars=100_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
            api_key_hash=buyer_key.hash,
        )
        service.book.record_hold_result(oid, refused=False)

    filled_round = service.book.run_round("advanced", index_level=500_000_000)
    assert len(filled_round.grants) == 2

    complete_grant = service.book.claim_grants(
        "pool:cstates", limit=1, order_id="ord-st-filled-complete"
    )[0]
    service.book.settle_grant(
        complete_grant.grant_id,
        "pool:cstates",
        delivered_quantity=1,
        input_tokens=100,
        output_tokens=10,
        fee_bps=settings.auction_fee_bps,
    )
    complete_order = service.book.get_order("ord-st-filled-complete")
    assert complete_order is not None
    assert complete_order.state.status is OrderStatus.FILLED
    assert complete_order.state.is_final is True
    assert _cancel("ord-st-filled-complete") == {
        "order_id": "ord-st-filled-complete",
        "status": "filled",
    }

    granted_order = service.book.get_order("ord-st-filled-granted")
    assert granted_order is not None
    assert granted_order.state.status is OrderStatus.FILLED
    assert granted_order.state.is_final is False
    assert _cancel("ord-st-filled-granted") == {
        "order_id": "ord-st-filled-granted",
        "status": "canceled",
    }


def test_pg_overload_route_provider_account_prefix_400_pauses_offer(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, settings = _pg_app_client(pg_dsn, scratch_schema, monkeypatch)
    service = get_auction_service(settings)

    class _FakeMailService:
        enabled = True

        def __init__(self) -> None:
            self.sent: list[Any] = []

        def can_receive_product_email(self, email: str) -> bool:
            _ = email
            return True

        def send(self, message: Any) -> bool:
            self.sent.append(message)
            return True

    fake_mail = _FakeMailService()
    monkeypatch.setattr(overload_mod, "get_email_service", lambda _cfg: fake_mail)

    _, buyer_key = _seed_workspace_and_key(
        user_id="u-pa-buyer",
        email="pa-buyer@example.com",
        ws_name="ws-pa-buyer",
        credits=20_000_000,
    )
    seller_ws, _ = _seed_workspace_and_key(
        user_id="u-pa-seller",
        email="pa-seller@example.com",
        ws_name="ws-pa-seller",
        credits=0,
    )
    viewer = STORE.ensure_user(
        "u-pa-viewer",
        "provider-pa-viewer@example.com",
        trial_credit_microdollars=0,
        email_verified=True,
    )
    STORE.grant_provider_access(str(viewer.id), "tinfoil", role="viewer")

    service.book.place_offer(
        offer_id="off-pa-route",
        grade="advanced",
        owner=seller_ws,
        provider="tinfoil",
        model="acme/pa-model",
        limit_price=40_000_000,
        max_concurrency=5,
    )
    service.book.resume_offer("off-pa-route")

    reg = client.post(
        "/internal/gateway/auction/orders/register",
        headers=_headers(),
        json={
            "order_id": "ord-pa-route",
            "batch_id": "batch-pa-route",
            "api_key_lookup_hash": buyer_key.lookup_hash,
            "grade": "advanced",
            "limit_bps": 10_000,
            "lifetime_seconds": 3600,
            "on_deadline": "spot",
            "requests": [[10_000, 1_000]],
        },
    )
    assert reg.status_code == 200, reg.text
    service.book.run_round("advanced", index_level=500_000_000)

    gw_id = "pool:batch-pa-route"
    claim = client.post(
        "/internal/gateway/auction/grants/claim",
        headers=_headers(),
        json={"order_id": "ord-pa-route", "gateway_id": gw_id, "limit": 1, "lease_seconds": 300},
    )
    assert claim.status_code == 200, claim.text
    grant_id = claim.json()["data"]["grants"][0]["grant_id"]

    answers: list[bool] = []
    for _ in range(3):
        resp = client.post(
            "/internal/gateway/auction/grants/overload",
            headers=_headers(),
            json={
                "grant_id": grant_id,
                "gateway_id": gw_id,
                "status_code": 400,
                "detail": "provider_account: no credit",
            },
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert set(data) == {"offer_paused"}
        answers.append(data["offer_paused"])

    assert answers == [True, True, True]

    paused_offer = service.book.get_offer("off-pa-route")
    assert paused_offer is not None
    assert paused_offer.status is OfferStatus.PAUSED
    assert paused_offer.paused_for == OFFER_PAUSED_FOR_ERRORS

    with service.book_pool.connection() as conn, conn.transaction():
        pause_rows = conn.execute(
            """
            SELECT report_count, account_reports, status_codes, last_status_code
            FROM auction_overload_pauses
            WHERE offer_id = %s
            """,
            ["off-pa-route"],
        ).fetchall()
    assert pause_rows == [(1, 1, "400", 400)]

    assert len(fake_mail.sent) == 1
    expected_sentence = "HTTP 400"
    assert expected_sentence in fake_mail.sent[0].text_body
    assert fake_mail.sent[0].html_body is not None
    assert expected_sentence in fake_mail.sent[0].html_body
    for surface in (fake_mail.sent[0].subject, fake_mail.sent[0].text_body, fake_mail.sent[0].html_body):
        assert "overload" not in surface.lower()
        assert "credit" not in surface.lower()


def test_pg_order_status_and_cancel_order_not_found_contract(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, settings = _pg_app_client(pg_dsn, scratch_schema, monkeypatch)
    service = get_auction_service(settings)
    disabled = TestClient(
        create_app(
            _make_settings(auction_enabled=False),
            configure_store_arg=False,
            init_observability=False,
        )
    )

    ws_a, key_a = _seed_workspace_and_key(
        user_id="u-pg-onf-a",
        email="pg-onf-a@example.com",
        ws_name="ws-pg-onf-a",
        credits=20_000_000,
    )
    _, key_a_other = STORE.create_api_key(
        workspace_id=ws_a, name="k-pg-onf-a-other", creator_user_id="u-pg-onf-a"
    )
    _, key_b = _seed_workspace_and_key(
        user_id="u-pg-onf-b",
        email="pg-onf-b@example.com",
        ws_name="ws-pg-onf-b",
        credits=20_000_000,
    )

    reg_resp = client.post(
        "/internal/gateway/auction/orders/register",
        headers=_headers(),
        json={
            "order_id": "ord-pg-onf-owned",
            "batch_id": "batch-pg-onf-owned",
            "api_key_lookup_hash": key_a.lookup_hash,
            "grade": "advanced",
            "limit_bps": 10_000,
            "lifetime_seconds": 3600,
            "on_deadline": "spot",
            "requests": [[10_000, 1_000]],
        },
    )
    assert reg_resp.status_code == 200, reg_resp.text
    order_before = service.book.get_order("ord-pg-onf-owned")
    assert order_before is not None
    assert order_before.state.status is OrderStatus.NEW

    transient_cls = transient_store_error_types()[0]

    for route in (
        "/internal/gateway/auction/orders/status",
        "/internal/gateway/auction/orders/cancel",
    ):
        missing_resp = client.post(
            route,
            headers=_headers(),
            json={"order_id": "ord-pg-onf-absent", "api_key_lookup_hash": key_a.lookup_hash},
        )
        missing_err = _assert_typed_error(missing_resp, 404, ERROR_TYPE_ORDER_NOT_FOUND)
        assert missing_err["type"] == "order_not_found"

        other_resp = client.post(
            route,
            headers=_headers(),
            json={"order_id": "ord-pg-onf-owned", "api_key_lookup_hash": key_b.lookup_hash},
        )
        other_err = _assert_typed_error(other_resp, 404, ERROR_TYPE_ORDER_NOT_FOUND)
        assert other_err["type"] == "order_not_found"

        assert missing_resp.status_code == other_resp.status_code == 404
        assert missing_err["code"] == other_err["code"] == 404
        assert missing_err["source"] == other_err["source"]
        assert missing_err["message"].replace("ord-pg-onf-absent", "<ID>") == other_err[
            "message"
        ].replace("ord-pg-onf-owned", "<ID>")
        assert service.book.get_order("ord-pg-onf-owned") == order_before

        same_ws_resp = client.post(
            route,
            headers=_headers(),
            json={"order_id": "ord-pg-onf-owned", "api_key_lookup_hash": key_a_other.lookup_hash},
        )
        if route.endswith("/cancel"):
            assert _assert_typed_error(same_ws_resp, 404, ERROR_TYPE_ORDER_NOT_FOUND) == other_err
        else:
            assert same_ws_resp.status_code == 200, same_ws_resp.text
            assert same_ws_resp.json()["data"]["status"] == "new"
        assert service.book.get_order("ord-pg-onf-owned") == order_before

        for oid in ("ord-pg-onf-absent", "ord-pg-onf-owned"):
            unknown_key_resp = client.post(
                route,
                headers=_headers(),
                json={"order_id": oid, "api_key_lookup_hash": "no-such-pg-lookup-hash"},
            )
            unknown_key_err = _assert_typed_error(
                unknown_key_resp, 404, ErrorType.INVALID_API_KEY
            )
            assert unknown_key_err["type"] != ERROR_TYPE_ORDER_NOT_FOUND

            off_resp = disabled.post(
                route,
                headers=_headers(),
                json={"order_id": oid, "api_key_lookup_hash": key_a.lookup_hash},
            )
            off_err = _assert_typed_error(off_resp, 503, ERROR_TYPE_POOL_UNAVAILABLE)
            assert off_err["type"] != ERROR_TYPE_ORDER_NOT_FOUND

        for read_exc in (
            psycopg.OperationalError("pg connection dropped"),
            psycopg_pool.PoolTimeout("pg pool exhausted"),
        ):
            with monkeypatch.context() as mp:

                def _fail_get_order(_oid: str, _exc: Exception = read_exc) -> Order | None:
                    raise _exc

                mp.setattr(service.book, "get_order", _fail_get_order)
                read_err_resp = client.post(
                    route,
                    headers=_headers(),
                    json={
                        "order_id": "ord-pg-onf-owned",
                        "api_key_lookup_hash": key_a.lookup_hash,
                    },
                )
            read_err = _assert_typed_error(read_err_resp, 503, ERROR_TYPE_POOL_UNAVAILABLE)
            assert read_err["type"] != ERROR_TYPE_ORDER_NOT_FOUND

        with monkeypatch.context() as mp:

            def _fail_service(_s: Settings) -> Any:
                raise AuctionUnavailable("pg exchange service unavailable")

            mp.setattr(service_mod, "get_auction_service", _fail_service)
            svc_resp = client.post(
                route,
                headers=_headers(),
                json={"order_id": "ord-pg-onf-owned", "api_key_lookup_hash": key_a.lookup_hash},
            )
        svc_err = _assert_typed_error(svc_resp, 503, ERROR_TYPE_POOL_UNAVAILABLE)
        assert svc_err["type"] != ERROR_TYPE_ORDER_NOT_FOUND

        with monkeypatch.context() as mp:

            def _fail_store(self: InMemoryStore, lookup_hash: str) -> Any:
                _ = (self, lookup_hash)
                raise transient_cls("pg test store transient error")

            mp.setattr(InMemoryStore, "get_key_by_lookup_hash", _fail_store)
            store_resp = client.post(
                route,
                headers=_headers(),
                json={"order_id": "ord-pg-onf-owned", "api_key_lookup_hash": key_a.lookup_hash},
            )
        store_err = _assert_typed_error(store_resp, 503, ERROR_TYPE_POOL_UNAVAILABLE)
        assert store_err["type"] != ERROR_TYPE_ORDER_NOT_FOUND

    # orders/register for another workspace's order id still answers 404 not_found.
    reg_other = client.post(
        "/internal/gateway/auction/orders/register",
        headers=_headers(),
        json={
            "order_id": "ord-pg-onf-owned",
            "batch_id": "batch-pg-onf-other",
            "api_key_lookup_hash": key_b.lookup_hash,
            "grade": "advanced",
            "limit_bps": 10_000,
            "lifetime_seconds": 3600,
            "on_deadline": "spot",
            "requests": [[10_000, 1_000]],
        },
    )
    reg_other_err = _assert_typed_error(reg_other, 404, ErrorType.NOT_FOUND)
    assert reg_other_err["type"] != ERROR_TYPE_ORDER_NOT_FOUND

    # Grants routes still answer 404 not_found against real PostgreSQL.
    for grant_path, grant_body in (
        (
            "/internal/gateway/auction/grants/claim",
            {
                "order_id": "ord-pg-onf-absent",
                "gateway_id": "pool:pg-absent",
                "limit": 1,
                "lease_seconds": 60,
            },
        ),
        (
            "/internal/gateway/auction/grants/renew",
            {
                "grant_id": "grant-pg-onf-absent",
                "gateway_id": "pool:pg-absent",
                "lease_seconds": 60,
            },
        ),
        (
            "/internal/gateway/auction/grants/settle",
            {
                "grant_id": "grant-pg-onf-absent",
                "gateway_id": "pool:pg-absent",
                "delivered_quantity": 1,
                "input_tokens": 10,
                "output_tokens": 5,
                "cached_tokens": 0,
            },
        ),
        (
            "/internal/gateway/auction/grants/overload",
            {
                "grant_id": "grant-pg-onf-absent",
                "gateway_id": "pool:pg-absent",
                "status_code": 503,
            },
        ),
    ):
        grant_resp = client.post(grant_path, headers=_headers(), json=grant_body)
        grant_err = _assert_typed_error(grant_resp, 404, ErrorType.NOT_FOUND)
        assert grant_err["type"] != ERROR_TYPE_ORDER_NOT_FOUND

    assert service.book.get_order("ord-pg-onf-owned") == order_before


def test_pg_offered_grant_of_expired_order_is_claimed_settled_and_charged(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, settings = _pg_app_client(pg_dsn, scratch_schema, monkeypatch)
    service = get_auction_service(settings)

    _, buyer_key = _seed_workspace_and_key(
        user_id="u-exp-offered-buyer",
        email="exp-offered-buyer@example.com",
        ws_name="ws-exp-offered-buyer",
        credits=20_000_000,
    )
    seller_ws, _ = _seed_workspace_and_key(
        user_id="u-exp-offered-seller",
        email="exp-offered-seller@example.com",
        ws_name="ws-exp-offered-seller",
        credits=0,
    )

    offer_price = 40_000_000
    service.book.place_offer(
        offer_id="off-exp-offered",
        grade="advanced",
        owner=seller_ws,
        provider="tinfoil",
        model="acme/exp-offered-model",
        limit_price=offer_price,
        max_concurrency=3,
    )
    service.book.resume_offer("off-exp-offered")

    def _status(target_order_id: str) -> dict[str, Any]:
        resp = client.post(
            "/internal/gateway/auction/orders/status",
            headers=_headers(),
            json={
                "order_id": target_order_id,
                "api_key_lookup_hash": buyer_key.lookup_hash,
            },
        )
        assert resp.status_code == 200, resp.text
        return resp.json()["data"]

    order_id = "ord-exp-offered"
    batch_id = "batch-exp-offered"

    # 1. Order of 5 requests and an offer of capacity 3: one round yields one
    # offered grant of 3 and leaves the order partially_filled.
    reg = client.post(
        "/internal/gateway/auction/orders/register",
        headers=_headers(),
        json={
            "order_id": order_id,
            "batch_id": batch_id,
            "api_key_lookup_hash": buyer_key.lookup_hash,
            "grade": "advanced",
            "limit_bps": 10_000,
            "lifetime_seconds": 3600,
            "on_deadline": "cancel",
            "requests": [[20_000, 5_000]] * 5,
        },
    )
    assert reg.status_code == 200, reg.text
    assert reg.json()["data"]["status"] == "new"

    first_round = service.book.run_round("advanced", index_level=500_000_000)
    assert len(first_round.grants) == 1
    offered_grant = first_round.grants[0]
    assert offered_grant.order_id == order_id
    assert offered_grant.quantity == 3
    assert offered_grant.status is GrantStatus.OFFERED
    assert offered_grant.price == offer_price

    st_partial = _status(order_id)
    assert st_partial["status"] == "partially_filled"
    assert st_partial["quantity"] == 5
    assert st_partial["filled_quantity"] == 0
    assert st_partial["open_quantity"] == 2

    # 2. Deadline passes and a round runs: order expires, open_quantity is 2,
    # 3 remain under the still-offered grant, and orders/ready still lists it.
    with service.book_pool.connection() as conn, conn.transaction():
        conn.execute(
            """
            UPDATE auction_orders
            SET created_at = now() - interval '2 minutes',
                deadline = now() - interval '1 minute'
            WHERE order_id = %s
            """,
            [order_id],
        )
    exp_round = service.book.run_round("advanced", index_level=500_000_000)
    assert order_id in exp_round.expired_order_ids
    assert exp_round.grants == ()

    grant_after_expiry = service.book.get_grant(offered_grant.grant_id)
    assert grant_after_expiry is not None
    assert grant_after_expiry.status is GrantStatus.OFFERED

    st_expired = _status(order_id)
    assert st_expired["status"] == "expired"
    assert st_expired["quantity"] == 5
    assert st_expired["filled_quantity"] == 0
    assert st_expired["open_quantity"] == 2
    assert (
        st_expired["quantity"]
        - st_expired["filled_quantity"]
        - st_expired["open_quantity"]
        == 3
    )
    assert st_expired["charged_microdollars"] == 0

    ready = client.post(
        "/internal/gateway/auction/orders/ready",
        headers=_headers(),
        json={"limit": 50},
    )
    assert ready.status_code == 200, ready.text
    assert ready.json()["data"]["orders"] == [
        {
            "order_id": order_id,
            "batch_id": batch_id,
            "grade": "advanced",
            "offered_grants": 1,
            "offered_quantity": 3,
        }
    ]

    # 3. grants/claim after expiry returns that grant (quantity 3); status stays
    # expired with the same quantities.
    gw_id = f"pool:{batch_id}"
    claim = client.post(
        "/internal/gateway/auction/grants/claim",
        headers=_headers(),
        json={
            "order_id": order_id,
            "gateway_id": gw_id,
            "limit": 10,
            "lease_seconds": 300,
        },
    )
    assert claim.status_code == 200, claim.text
    claimed_grants = claim.json()["data"]["grants"]
    assert len(claimed_grants) == 1
    claimed = claimed_grants[0]
    assert claimed["grant_id"] == offered_grant.grant_id
    assert claimed["order_id"] == order_id
    assert claimed["quantity"] == 3
    assert claimed["price"] == offered_grant.price

    st_claimed = _status(order_id)
    assert st_claimed["status"] == "expired"
    assert st_claimed["quantity"] == 5
    assert st_claimed["filled_quantity"] == 0
    assert st_claimed["open_quantity"] == 2
    assert (
        st_claimed["quantity"]
        - st_claimed["filled_quantity"]
        - st_claimed["open_quantity"]
        == 3
    )
    assert st_claimed["charged_microdollars"] == 0

    # 4. grants/settle delivers all 3 and charges at the grant's price.
    input_tokens = 30_000
    output_tokens = 4_000
    cached_tokens = 5_000
    expected_charge, expected_provider, expected_fee = _ref_charge_and_split(
        price=claimed["price"],
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cached_tokens=cached_tokens,
        fee_bps=settings.auction_fee_bps,
    )
    assert expected_charge > 0

    settle = client.post(
        "/internal/gateway/auction/grants/settle",
        headers=_headers(),
        json={
            "grant_id": claimed["grant_id"],
            "gateway_id": gw_id,
            "delivered_quantity": 3,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cached_tokens": cached_tokens,
        },
    )
    assert settle.status_code == 200, settle.text
    assert settle.json()["data"] == {
        "grant_id": claimed["grant_id"],
        "status": "settled",
        "charged_microdollars": expected_charge,
        "provider_microdollars": expected_provider,
        "fee_microdollars": expected_fee,
    }

    st_settled = _status(order_id)
    assert st_settled["status"] == "expired"
    assert st_settled["quantity"] == 5
    assert st_settled["filled_quantity"] == 3
    assert st_settled["open_quantity"] == 2
    assert (
        st_settled["quantity"]
        - st_settled["filled_quantity"]
        - st_settled["open_quantity"]
        == 0
    )
    assert st_settled["charged_microdollars"] == expected_charge

    # 5. A second grants/claim for the order returns no grant.
    claim_again = client.post(
        "/internal/gateway/auction/grants/claim",
        headers=_headers(),
        json={
            "order_id": order_id,
            "gateway_id": gw_id,
            "limit": 10,
            "lease_seconds": 300,
        },
    )
    assert claim_again.status_code == 200, claim_again.text
    assert claim_again.json()["data"]["grants"] == []


def test_claim_grants_upstream_model_for_open_plain_and_missing_endpoints(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    lease_end = now + timedelta(minutes=5)

    def _claimed(grant_id: str, grade: str, model: str, provider: str) -> ClaimedGrant:
        return ClaimedGrant(
            grant=Grant(
                grant_id=grant_id,
                clear_id=1,
                grade=grade,
                order_id="ord-up-1",
                buyer="ws-buyer",
                offer_id=f"off-{grant_id}",
                seller="ws-seller",
                quantity=2,
                price=10_000_000,
                status=GrantStatus.CLAIMED,
                claimed_by="pool:batch-up",
                lease_expires_at=lease_end,
                delivered_quantity=0,
                weighted_tokens=0,
                charged_microdollars=0,
                created_at=now,
                updated_at=now,
            ),
            model=model,
            provider=provider,
            reveal_provider=False,
        )

    synthetic_endpoints = {
        "moonshotai/kimi-k3@fireworks/prepaid": ModelEndpoint(
            id="moonshotai/kimi-k3@fireworks/prepaid",
            model_id="moonshotai/kimi-k3",
            provider="fireworks",
            usage_type="Credits",
            upstream_id="accounts/fireworks/models/kimi-k3",
        ),
        "org/fallback-model@prov/prepaid": ModelEndpoint(
            id="org/fallback-model@prov/prepaid",
            model_id="org/fallback-model",
            provider="prov",
            usage_type="Credits",
            upstream_id=None,
        ),
        "moonshotai/kimi-k3@chutes/prepaid": ModelEndpoint(
            id="moonshotai/kimi-k3@chutes/prepaid",
            model_id="moonshotai/kimi-k3",
            provider="chutes",
            usage_type="Credits",
            upstream_id="moonshotai/Kimi-K3-TEE",
        ),
        "org/byok-named-prepaid@prov/prepaid": ModelEndpoint(
            id="org/byok-named-prepaid@prov/prepaid",
            model_id="org/byok-named-prepaid",
            provider="prov",
            usage_type="BYOK",
            upstream_id="should-not-appear",
        ),
    }
    claimed_batch = (
        _claimed("g-open-upstream", "advanced-open", "moonshotai/kimi-k3", "fireworks"),
        _claimed("g-open-fallback", "professional-open", "org/fallback-model", "prov"),
        _claimed("g-plain", "advanced", "moonshotai/kimi-k3", "chutes"),
        _claimed("g-open-missing", "efficient-open", "org/delisted-model", "prov"),
        _claimed("g-open-byok", "efficient-open", "org/byok-named-prepaid", "prov"),
    )

    class _StubDesk:
        def claim_grants(self, **_kwargs: Any) -> tuple[ClaimedGrant, ...]:
            return claimed_batch

    monkeypatch.setattr(auction_routes_mod, "MODEL_ENDPOINTS", synthetic_endpoints)
    monkeypatch.setattr(auction_routes_mod, "_auction_desk", lambda _settings: _StubDesk())

    settings = _make_settings(
        auction_enabled=True,
        auction_database_url="postgresql://unused@127.0.0.1:1/auction",
    )
    client = TestClient(create_app(settings, init_observability=False))
    resp = client.post(
        "/internal/gateway/auction/grants/claim",
        headers=_headers(),
        json={"order_id": "ord-up-1", "gateway_id": "pool:batch-up", "limit": 10, "lease_seconds": 300},
    )
    assert resp.status_code == 200, resp.text
    by_id = {row["grant_id"]: row for row in resp.json()["data"]["grants"]}

    # Open grant with Credits endpoint carries upstream_model.
    assert by_id["g-open-upstream"]["upstream_model"] == "accounts/fireworks/models/kimi-k3"
    # Open grant whose Credits endpoint has upstream_id=None falls back to endpoint.model_id.
    assert by_id["g-open-fallback"]["upstream_model"] == "org/fallback-model"
    # Plain grant never carries upstream_model (exact existing 8 keys).
    assert "upstream_model" not in by_id["g-plain"]
    assert set(by_id["g-plain"]) == {
        "grant_id",
        "order_id",
        "quantity",
        "price",
        "model",
        "provider",
        "reveal_provider",
        "lease_expires_at",
    }
    # Open grant whose catalog endpoint is gone succeeds without upstream_model.
    assert "upstream_model" not in by_id["g-open-missing"]
    assert by_id["g-open-missing"]["model"] == "org/delisted-model"
    # Open grant whose endpoint at that id is not Credits omits upstream_model.
    assert "upstream_model" not in by_id["g-open-byok"]


def test_pg_claim_grants_upstream_model_for_open_and_plain_grades(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, settings = _pg_app_client(
        pg_dsn,
        scratch_schema,
        monkeypatch,
        grades="professional,professional-open",
    )
    service = get_auction_service(settings)
    _, buyer_key = _seed_workspace_and_key(
        user_id="u-claim-up-buyer",
        email="claim-up-buyer@example.com",
        ws_name="ws-claim-up-buyer",
        credits=50_000_000,
    )
    seller_ws, _ = _seed_workspace_and_key(
        user_id="u-claim-up-seller",
        email="claim-up-seller@example.com",
        ws_name="ws-claim-up-seller",
        credits=0,
    )

    # 1. Plain grade offer on a real catalog confidential route.
    service.book.place_offer(
        offer_id="off-plain-pro",
        grade="professional",
        owner=seller_ws,
        provider="tinfoil",
        model="deepseek/deepseek-v4.1-flash-1017",
        limit_price=20_000_000,
        max_concurrency=5,
    )
    service.book.resume_offer("off-plain-pro")

    # 2. Open grade offer on a real catalog Credits route whose upstream_id != model_id.
    service.book.place_offer(
        offer_id="off-open-pro",
        grade="professional-open",
        owner=seller_ws,
        provider="fireworks",
        model="z-ai/glm-5.3-flash",
        limit_price=20_000_000,
        max_concurrency=5,
    )
    service.book.resume_offer("off-open-pro")

    for order_id, grade in (("ord-plain-pro", "professional"), ("ord-open-pro", "professional-open")):
        reg = client.post(
            "/internal/gateway/auction/orders/register",
            headers=_headers(),
            json={
                "order_id": order_id,
                "batch_id": f"batch-{order_id}",
                "api_key_lookup_hash": buyer_key.lookup_hash,
                "grade": grade,
                "limit_bps": 10_000,
                "lifetime_seconds": 3600,
                "on_deadline": "spot",
                "requests": [[10_000, 1_000]],
            },
        )
        assert reg.status_code == 200, reg.text

    for grade in ("professional", "professional-open"):
        service.book.run_round(grade, index_level=service.index_level(grade), once_per_minute=False)

    plain_claim = client.post(
        "/internal/gateway/auction/grants/claim",
        headers=_headers(),
        json={"order_id": "ord-plain-pro", "gateway_id": "pool:plain", "limit": 10, "lease_seconds": 300},
    )
    assert plain_claim.status_code == 200, plain_claim.text
    plain_grants = plain_claim.json()["data"]["grants"]
    assert len(plain_grants) == 1
    assert "upstream_model" not in plain_grants[0]

    open_claim = client.post(
        "/internal/gateway/auction/grants/claim",
        headers=_headers(),
        json={"order_id": "ord-open-pro", "gateway_id": "pool:open", "limit": 10, "lease_seconds": 300},
    )
    assert open_claim.status_code == 200, open_claim.text
    open_grants = open_claim.json()["data"]["grants"]
    assert len(open_grants) == 1
    assert open_grants[0]["model"] == "z-ai/glm-5.3-flash"
    assert open_grants[0]["provider"] == "fireworks"
    assert open_grants[0]["upstream_model"] == "accounts/fireworks/models/glm-5p3-flash"


def test_pg_route_register_order_instant_and_e2e_claim_settle_at_buyers_limit(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """(h, i) Route instant=true/false, strict typing, replay, solo failure, and full claim/settle/charge."""
    index_level = 133_000_000
    client, settings = _pg_app_client(
        pg_dsn,
        scratch_schema,
        monkeypatch,
        quotes={"A": {"value": 133}},
        grades="advanced",
    )
    service = get_auction_service(settings)
    buyer_ws, buyer_key = _seed_workspace_and_key(
        user_id="u-rt-inst-buyer",
        email="rt-inst-buyer@example.com",
        ws_name="ws-rt-inst-buyer",
        credits=50_000_000,
    )
    seller_ws, _ = _seed_workspace_and_key(
        user_id="u-rt-inst-seller",
        email="rt-inst-seller@example.com",
        ws_name="ws-rt-inst-seller",
        credits=0,
    )

    from trusted_router.token_auction.pricing import price_at, split_fee, usage_cost_microdollars

    offer_price = price_at(index_level, 5_000)
    buyer_limit = ceiling_price(index_level, 10_000)
    assert buyer_limit > offer_price

    service.book.place_offer(
        offer_id="off-rt-inst",
        grade="advanced",
        owner=seller_ws,
        provider="tinfoil",
        model="deepseek/deepseek-v4.1-flash-1017",
        limit_price=offer_price,
        max_concurrency=2,
    )
    service.book.resume_offer("off-rt-inst")

    expected_keys = {
        "order_id",
        "workspace_id",
        "status",
        "ceiling_price",
        "hold_microdollars",
        "expires_at",
        "created",
    }

    # 1. Strict typing refuses non-bool instant.
    bad_instant = client.post(
        "/internal/gateway/auction/orders/register",
        headers=_headers(),
        json={
            "order_id": "ord-rt-bad-bool",
            "batch_id": "batch-rt-bad-bool",
            "api_key_lookup_hash": buyer_key.lookup_hash,
            "grade": "advanced",
            "limit_bps": 10_000,
            "lifetime_seconds": 60,
            "on_deadline": "spot",
            "requests": [[10_000, 1_000]],
            "instant": "true",
        },
    )
    _assert_typed_error(bad_instant, 400, ErrorType.BAD_REQUEST)

    # 1b. An Instant order choosing "cancel" is refused with the Pool rule
    # type, which the gateway passes to the buyer as a 400, and nothing is placed.
    instant_cancel = client.post(
        "/internal/gateway/auction/orders/register",
        headers=_headers(),
        json={
            "order_id": "ord-rt-inst-cancel",
            "batch_id": "batch-rt-inst-cancel",
            "api_key_lookup_hash": buyer_key.lookup_hash,
            "grade": "advanced",
            "limit_bps": 10_000,
            "lifetime_seconds": 60,
            "on_deadline": "cancel",
            "requests": [[10_000, 1_000]],
            "instant": True,
        },
    )
    _assert_typed_error(instant_cancel, 422, ERROR_TYPE_POOL_RULE_REFUSED)
    assert instant_cancel.json()["error"]["message"] == INSTANT_NEEDS_SPOT_MESSAGE
    assert service.book.get_order("ord-rt-inst-cancel") is None

    # 2. instant=false matches existing behaviour byte-for-byte (status=new, no solo grant).
    resp_false = client.post(
        "/internal/gateway/auction/orders/register",
        headers=_headers(),
        json={
            "order_id": "ord-rt-false",
            "batch_id": "batch-rt-false",
            "api_key_lookup_hash": buyer_key.lookup_hash,
            "grade": "advanced",
            "limit_bps": 10_000,
            "lifetime_seconds": 60,
            "on_deadline": "spot",
            "requests": [[10_000, 1_000]],
            "instant": False,
        },
    )
    assert resp_false.status_code == 200, resp_false.text
    data_false = resp_false.json()["data"]
    assert set(data_false) == expected_keys
    assert data_false["status"] == "new"
    assert data_false["created"] is True
    assert service.book.list_order_grants("ord-rt-false") == ()

    # 3. instant=true fills immediately, returns status "expired" (matched whole), replay never double-trades.
    inst_body = {
        "order_id": "ord-rt-inst-1",
        "batch_id": "batch-rt-inst-1",
        "api_key_lookup_hash": buyer_key.lookup_hash,
        "grade": "advanced",
        "limit_bps": 10_000,
        "lifetime_seconds": 60,
        "on_deadline": "spot",
        "requests": [[10_000, 2_000], [10_000, 2_000]],
        "instant": True,
    }
    buyer_bal_before = live_credit_summary(buyer_ws, store=STORE)
    assert buyer_bal_before is not None
    resp_inst = client.post(
        "/internal/gateway/auction/orders/register",
        headers=_headers(),
        json=inst_body,
    )
    assert resp_inst.status_code == 200, resp_inst.text
    data_inst = resp_inst.json()["data"]
    assert set(data_inst) == expected_keys
    assert data_inst["status"] == "expired"
    assert data_inst["ceiling_price"] == buyer_limit
    assert data_inst["created"] is True

    # Replay returns same final status with created=False and no second grant.
    resp_replay = client.post(
        "/internal/gateway/auction/orders/register",
        headers=_headers(),
        json=inst_body,
    )
    assert resp_replay.status_code == 200, resp_replay.text
    data_replay = resp_replay.json()["data"]
    assert data_replay == {**data_inst, "created": False}
    assert len(service.book.list_order_grants("ord-rt-inst-1")) == 1

    # 4. instant=true when offer is full -> status "expired", hold immediately released.
    bal_before_exp = live_credit_summary(buyer_ws, store=STORE)
    assert bal_before_exp is not None
    resp_exp = client.post(
        "/internal/gateway/auction/orders/register",
        headers=_headers(),
        json={
            "order_id": "ord-rt-inst-exp",
            "batch_id": "batch-rt-inst-exp",
            "api_key_lookup_hash": buyer_key.lookup_hash,
            "grade": "advanced",
            "limit_bps": 10_000,
            "lifetime_seconds": 60,
            "on_deadline": "spot",
            "requests": [[10_000, 1_000]],
            "instant": True,
        },
    )
    assert resp_exp.status_code == 200, resp_exp.text
    data_exp = resp_exp.json()["data"]
    assert set(data_exp) == expected_keys
    assert data_exp["status"] == "expired"
    assert data_exp["created"] is True
    bal_after_exp = live_credit_summary(buyer_ws, store=STORE)
    assert bal_after_exp is not None and bal_after_exp["available"] == bal_before_exp["available"]

    # 5. End-to-end claim & settle of the solo grant charges at buyer's limit.
    claim_resp = client.post(
        "/internal/gateway/auction/grants/claim",
        headers=_headers(),
        json={
            "order_id": "ord-rt-inst-1",
            "gateway_id": "pool:batch-rt-inst-1",
            "limit": 10,
            "lease_seconds": 300,
        },
    )
    assert claim_resp.status_code == 200, claim_resp.text
    grants = claim_resp.json()["data"]["grants"]
    assert len(grants) == 1
    assert grants[0]["quantity"] == 2
    assert grants[0]["price"] == buyer_limit
    grant_id = grants[0]["grant_id"]

    settle_resp = client.post(
        "/internal/gateway/auction/grants/settle",
        headers=_headers(),
        json={
            "grant_id": grant_id,
            "gateway_id": "pool:batch-rt-inst-1",
            "delivered_quantity": 2,
            "input_tokens": 8_000,
            "output_tokens": 1_500,
            "cached_tokens": 2_000,
        },
    )
    assert settle_resp.status_code == 200, settle_resp.text
    settled_data = settle_resp.json()["data"]
    expected_charge = usage_cost_microdollars(
        buyer_limit,
        input_tokens=8_000,
        output_tokens=1_500,
        cached_tokens=2_000,
    )
    expected_provider, expected_fee = split_fee(expected_charge, settings.auction_fee_bps)
    assert settled_data["status"] == "settled"
    assert settled_data["charged_microdollars"] == expected_charge
    assert settled_data["provider_microdollars"] == expected_provider
    assert settled_data["fee_microdollars"] == expected_fee
    seller_after = live_credit_summary(seller_ws, store=STORE)
    buyer_after = live_credit_summary(buyer_ws, store=STORE)
    assert seller_after is not None and seller_after["available"] == expected_provider
    assert buyer_after is not None and buyer_after["available"] == (
        buyer_bal_before["available"] - expected_charge
    )

    # 6. Solo failure at the book layer is logged and route still returns 200 with status "new".
    sentinel_detail = "route-solo-error-text-never-log"

    def _boom_fill_instant(
        self: AuctionBook,
        order_id: str,
        *,
        index_level: int | None = None,
        expire_only: bool = False,
    ) -> Any:
        _ = (self, order_id, index_level, expire_only)
        raise RuntimeError(sentinel_detail)

    monkeypatch.setattr(AuctionBook, "fill_instant", _boom_fill_instant)
    with caplog.at_level(logging.ERROR, logger="trusted_router.token_auction.gateway_desk"):
        resp_fail = client.post(
            "/internal/gateway/auction/orders/register",
            headers=_headers(),
            json={
                "order_id": "ord-rt-inst-fail",
                "batch_id": "batch-rt-inst-fail",
                "api_key_lookup_hash": buyer_key.lookup_hash,
                "grade": "advanced",
                "limit_bps": 10_000,
                "lifetime_seconds": 60,
                "on_deadline": "spot",
                "requests": [[10_000, 1_000]],
                "instant": True,
            },
        )
    assert resp_fail.status_code == 200, resp_fail.text
    data_fail = resp_fail.json()["data"]
    assert set(data_fail) == expected_keys
    assert data_fail["status"] == "new"
    assert data_fail["created"] is True
    assert any(
        rec.getMessage()
        == "auction_desk.instant_failed order_id=ord-rt-inst-fail error_type=RuntimeError"
        for rec in caplog.records
    )
    assert all(sentinel_detail not in rec.getMessage() for rec in caplog.records)


def test_register_with_key_budgets_admits_limited_keys_and_explains_refusals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With key budgets on, a key with limits may order. When the order's
    hold was refused and the key's limits explain it, the buyer gets the
    key-limit answer; otherwise the rejected order goes back as it is."""

    class _Desk:
        status = OrderStatus.NEW
        ready = True
        unavailable = False
        key_limits: list[bool] = []

        def key_holds_ready(self) -> bool:
            return self.ready

        def register_order(self, **kwargs: Any) -> RegisteredOrder:
            self.key_limits.append(kwargs["key_limits"])
            if self.unavailable:
                raise KeyHoldUnavailable("this order cannot be held against its key's limits")
            return RegisteredOrder(
                order=_sample_order(
                    order_id=kwargs["order_id"], owner=kwargs["owner"], status=self.status
                ),
                created=True,
            )

    desk = _Desk()
    monkeypatch.setattr(service_mod, "get_auction_service", lambda _s: _FakeService())
    monkeypatch.setattr(desk_mod, "desk_for", lambda _svc: desk)
    settings = _make_settings(
        auction_enabled=True,
        auction_database_url="host=127.0.0.1 port=1 dbname=auction user=u password=pw",
        auction_key_budgets=True,
    )
    client = TestClient(create_app(settings, init_observability=False))

    def post(lookup_hash: str, order_id: str) -> Any:
        return client.post(
            "/internal/gateway/auction/orders/register",
            headers=_headers(),
            json={
                "order_id": order_id,
                "batch_id": f"batch-{order_id}",
                "api_key_lookup_hash": lookup_hash,
                "grade": "advanced",
                "limit_bps": 10_000,
                "lifetime_seconds": 3600,
                "on_deadline": "spot",
                "requests": [[1000, 200]],
            },
        )

    _, life = _seed_workspace_and_key(
        user_id="u-kb1", email="kb1@example.com", ws_name="ws-kb1", limit_microdollars=500_000
    )
    assert post(life.lookup_hash, "ord-kb-fits").json()["data"]["status"] == "new"

    # The sample order's hold is $0.10. Rejected, with the room to explain it:
    desk.status = OrderStatus.REJECTED
    resp = post(life.lookup_hash, "ord-kb-room")
    assert resp.status_code == 200 and resp.json()["data"]["status"] == "rejected"
    STORE.api_keys.add_usage(life.hash, 450_000, is_byok=False)
    err = _assert_typed_error(post(life.lookup_hash, "ord-kb-life"), 403, ErrorType.KEY_LIMIT_EXCEEDED)
    assert "$0.10" in err["message"] and "$0.05" in err["message"]
    assert "Nothing was charged" in err["message"]
    STORE.api_keys.add_usage(life.hash, 49_999, is_byok=False)
    err = _assert_typed_error(post(life.lookup_hash, "ord-kb-cent"), 403, ErrorType.KEY_LIMIT_EXCEEDED)
    assert "$0.000001" in err["message"]

    _, daily = _seed_workspace_and_key(
        user_id="u-kb2", email="kb2@example.com", ws_name="ws-kb2", limit_daily_microdollars=60_000
    )
    resp = post(daily.lookup_hash, "ord-kb-daily")
    err = _assert_typed_error(resp, 429, ErrorType.KEY_WINDOW_LIMIT_EXCEEDED)
    assert "daily" in err["message"] and "$0.06" in err["message"]
    assert int(resp.headers["retry-after"]) > 0

    # The explanation reads the key's limits as they are now: a limit
    # removed after registration read the key explains nothing.
    removed = STORE.get_key_by_hash(life.hash)
    assert removed is not None
    real_get = InMemoryStore.get_key_by_hash

    def limit_removed(self: Any, key_hash: str) -> Any:
        found = real_get(self, key_hash)
        return dataclasses.replace(found, limit_microdollars=None) if found is not None else None

    monkeypatch.setattr(InMemoryStore, "get_key_by_hash", limit_removed)
    resp = post(life.lookup_hash, "ord-kb-removed")
    assert resp.status_code == 200 and resp.json()["data"]["status"] == "rejected"
    monkeypatch.undo()
    monkeypatch.setattr(service_mod, "get_auction_service", lambda _s: _FakeService())
    monkeypatch.setattr(desk_mod, "desk_for", lambda _svc: desk)

    # Alert-only windows and keys without limits never explain a refusal.
    _, alert = _seed_workspace_and_key(
        user_id="u-kb3",
        email="kb3@example.com",
        ws_name="ws-kb3",
        limit_daily_microdollars=1,
        budget_alert_only=True,
    )
    _, free = _seed_workspace_and_key(user_id="u-kb4", email="kb4@example.com", ws_name="ws-kb4")
    for key, order_id in ((alert, "ord-kb-alert"), (free, "ord-kb-free")):
        resp = post(key.lookup_hash, order_id)
        assert resp.status_code == 200 and resp.json()["data"]["status"] == "rejected"

    # The explanation is only that: a usage read that fails leaves the
    # rejected order as the answer.
    def unreadable(_self: Any, _key_hash: str, **_kw: Any) -> Any:
        raise RuntimeError("configured tr_key_limit usage shard set is incomplete")

    monkeypatch.setattr(InMemoryStore, "typed_key_usage", unreadable)
    resp = post(life.lookup_hash, "ord-kb-unread")
    assert resp.status_code == 200 and resp.json()["data"]["status"] == "rejected"

    # Until the exchange database has the guard key holds need, a key with
    # limits is refused as with the setting off; a key without limits orders.
    desk.ready = False
    desk.status = OrderStatus.NEW
    _assert_typed_error(post(life.lookup_hash, "ord-kb-unready"), 403, ERROR_TYPE_POOL_KEY_CAPPED)
    assert post(free.lookup_hash, "ord-kb-unready-free").json()["data"]["status"] == "new"

    # The book is told which orders must be held against their key's limits,
    # and refuses one it cannot hold so (the trigger changed after the
    # readiness check): the same answer as the setting off.
    assert desk.key_limits[0] is True and desk.key_limits[-1] is False
    desk.ready = True
    desk.unavailable = True
    _assert_typed_error(post(life.lookup_hash, "ord-kb-race"), 403, ERROR_TYPE_POOL_KEY_CAPPED)

    # A key with limits on several counter shards is not held
    # (pool_budget.holdable), window limits alone included, and the buyer is
    # told so before any order; a key without limits on several orders.
    desk.unavailable = False
    placed = len(desk.key_limits)
    from trusted_router.routes.internal import auction as route_mod

    real_lookup = route_mod._lookup_buyer_key

    def split(lookup_hash: str) -> Any:
        return dataclasses.replace(real_lookup(lookup_hash), usage_shard_count=2)

    monkeypatch.setattr(route_mod, "_lookup_buyer_key", split)
    err = _assert_typed_error(post(life.lookup_hash, "ord-kb-split"), 403, ERROR_TYPE_POOL_KEY_CAPPED)
    assert "several counters" in err["message"]
    _assert_typed_error(post(daily.lookup_hash, "ord-kb-split-daily"), 403, ERROR_TYPE_POOL_KEY_CAPPED)
    assert len(desk.key_limits) == placed
    assert post(free.lookup_hash, "ord-kb-split-free").json()["data"]["status"] == "new"
