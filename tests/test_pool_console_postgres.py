"""End-to-end PostgreSQL route walk for the buyer Pool console pages.

Runs when ``TR_CONFORMANCE_POSTGRES_DSN`` is set and skips otherwise. Exercises
the real ``AuctionService``, ``service.book_pool``, ``PortalViews`` (inheriting
``AuctionViews``), and ``AuctionBook`` behind ``create_app`` with no exchange
fakes, cleaning up the singleton service and scratch schema on exit.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator

import psycopg
import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from trusted_router.catalog_registry import MODELS
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.storage import STORE
from trusted_router.token_auction.service import (
    get_auction_service,
    reset_auction_service_for_tests,
)

# Pool's money path with made-up sellers: see pool_sells_any_model in tests/conftest.py.
pytestmark = pytest.mark.usefixtures("pool_sells_any_model")


@pytest.fixture()
def pg_pool_console_env() -> Iterator[tuple[Settings, str]]:
    dsn = os.environ.get("TR_CONFORMANCE_POSTGRES_DSN")
    if not dsn:
        pytest.skip("set TR_CONFORMANCE_POSTGRES_DSN to run PostgreSQL Pool console tests")

    schema = f"pool_console_pg_{uuid.uuid4().hex[:16]}"
    settings = Settings(
        _env_file=None,
        environment="test",
        service_surface="combined",
        auction_enabled=True,
        auction_database_url=dsn,
        auction_database_schema=schema,
        auction_grades="advanced,professional,efficient",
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


def test_buyer_pool_console_end_to_end_against_postgres(
    pg_pool_console_env: tuple[Settings, str],
) -> None:
    settings, _schema = pg_pool_console_env
    app = create_app(settings, configure_store_arg=False, init_observability=False)
    service = get_auction_service(settings)

    buyer_user = STORE.ensure_user(
        "buyer-pg@example.com",
        email="buyer-pg@example.com",
        trial_credit_microdollars=0,
    )
    buyer_ws = STORE.list_workspaces_for_user(buyer_user.id)[0]
    buyer_session_raw, _buyer_session = STORE.create_auth_session(
        user_id=buyer_user.id,
        provider="email",
        label="buyer-pg@example.com",
        ttl_seconds=3600,
        workspace_id=buyer_ws.id,
    )

    other_user = STORE.ensure_user(
        "other-buyer-pg@example.com",
        email="other-buyer-pg@example.com",
        trial_credit_microdollars=0,
    )
    other_ws = STORE.list_workspaces_for_user(other_user.id)[0]
    other_session_raw, _other_session = STORE.create_auth_session(
        user_id=other_user.id,
        provider="email",
        label="other-buyer-pg@example.com",
        ttl_seconds=3600,
        workspace_id=other_ws.id,
    )

    # 1. Place two live offers in "advanced": one reveals its provider, one hides it.
    revealed_model = "moonshotai/kimi-k3"
    hidden_model = "z-ai/glm-5.2"
    assert revealed_model in MODELS
    assert hidden_model in MODELS

    service.book.place_offer(
        offer_id="pg-off-reveal",
        grade="advanced",
        owner="seller-reveal-ws",
        provider="chutes",
        model=revealed_model,
        limit_price=50_000_000,
        max_concurrency=2,
        reveal_provider=True,
    )
    service.book.resume_offer("pg-off-reveal")

    service.book.place_offer(
        offer_id="pg-off-hidden",
        grade="advanced",
        owner="seller-hidden-ws",
        provider="secret-provider-pg",
        model=hidden_model,
        limit_price=50_000_000,
        max_concurrency=2,
        reveal_provider=False,
    )
    service.book.resume_offer("pg-off-hidden")

    # 2. Place and fund a 4-request buyer order; one round fills 2 requests from each offer.
    hidden_key_hash = "pg_hidden_api_key_hash_987654"
    service.book.place_order(
        order_id="buyer-pg-ord-1",
        grade="advanced",
        owner=buyer_ws.id,
        batch_id="batch-pg-console-1",
        limit_price=60_000_000,
        quantity=4,
        hold_microdollars=10_000_000,
        lifetime_seconds=3600,
        api_key_hash=hidden_key_hash,
    )
    service.book.record_hold_result("buyer-pg-ord-1")

    round_res = service.book.run_round("advanced")
    assert len(round_res.grants) == 2

    claimed = service.book.claim_grants("gw-pg-console", limit=10)
    assert len(claimed) == 2
    for grant in claimed:
        service.book.settle_grant(
            grant.grant_id,
            "gw-pg-console",
            delivered_quantity=grant.quantity,
            input_tokens=10_000,
            output_tokens=2_000,
            fee_bps=settings.auction_fee_bps,
        )

    # 3. Owner's workspace sees the order on /console/pool and both settled fills on its detail page.
    buyer_client = TestClient(app, raise_server_exceptions=False)
    buyer_client.cookies.set("tr_session", buyer_session_raw)

    r_list = buyer_client.get("/console/pool")
    assert r_list.status_code == 200
    assert "batch-pg-console-1" in r_list.text
    assert "Advanced" in r_list.text
    assert "Filled" in r_list.text
    assert "4 requests: 4 finished, 0 running, 0 waiting" in r_list.text
    assert "Held:" in r_list.text
    assert "Charged:" in r_list.text
    assert "Released:" in r_list.text
    assert "/console/pool/orders/buyer-pg-ord-1" in r_list.text
    assert hidden_key_hash not in r_list.text
    assert buyer_ws.id not in r_list.text

    r_detail = buyer_client.get("/console/pool/orders/buyer-pg-ord-1")
    assert r_detail.status_code == 200
    assert "batch-pg-console-1" in r_detail.text
    assert "secret-provider-pg" not in r_detail.text
    assert hidden_key_hash not in r_detail.text
    assert buyer_ws.id not in r_detail.text
    for grant in claimed:
        assert grant.grant_id not in r_detail.text

    soup = BeautifulSoup(r_detail.text, "html.parser")
    rows = soup.select("main table tbody tr")
    assert len(rows) == 2
    row_texts = [row.get_text(" ", strip=True) for row in rows]

    revealed_row = next(text for text in row_texts if revealed_model in text)
    assert MODELS[revealed_model].name in revealed_row
    assert "chutes" in revealed_row
    assert "2 of 2 requests delivered" in revealed_row
    assert "Settled" in revealed_row

    hidden_row = next(text for text in row_texts if hidden_model in text)
    assert MODELS[hidden_model].name in hidden_row
    assert "Not named" in hidden_row
    assert "secret-provider-pg" not in hidden_row
    assert "2 of 2 requests delivered" in hidden_row
    assert "Settled" in hidden_row

    # 4. A user of another workspace sees neither on the list and gets 404 on the order page.
    other_client = TestClient(app, raise_server_exceptions=False)
    other_client.cookies.set("tr_session", other_session_raw)

    r_other_list = other_client.get("/console/pool")
    assert r_other_list.status_code == 200
    assert "batch-pg-console-1" not in r_other_list.text
    assert "buyer-pg-ord-1" not in r_other_list.text
    assert "/docs/pool" in r_other_list.text

    r_other_order = other_client.get("/console/pool/orders/buyer-pg-ord-1")
    r_other_missing = other_client.get("/console/pool/orders/does-not-exist-pg")
    assert r_other_order.status_code == 404
    assert r_other_missing.status_code == 404
    assert r_other_order.text == r_other_missing.text

    # 5. ?show=open hides filled orders (showing "No open orders.") and surfaces open ones.
    r_open_empty = buyer_client.get("/console/pool?show=open")
    assert r_open_empty.status_code == 200
    assert "No open orders." in r_open_empty.text
    assert "batch-pg-console-1" not in r_open_empty.text

    service.book.place_order(
        order_id="buyer-pg-ord-open",
        grade="advanced",
        owner=buyer_ws.id,
        batch_id="batch-pg-console-open",
        limit_price=60_000_000,
        quantity=2,
        hold_microdollars=5_000_000,
        lifetime_seconds=3600,
    )
    r_open = buyer_client.get("/console/pool?show=open")
    assert r_open.status_code == 200
    assert "batch-pg-console-open" in r_open.text
    assert "batch-pg-console-1" not in r_open.text

    r_other_open = other_client.get("/console/pool?show=open")
    assert r_other_open.status_code == 200
    assert "No open orders." in r_other_open.text
    assert "batch-pg-console-open" not in r_other_open.text
