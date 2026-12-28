"""Render the four Pool pages from synthetic in-memory exchange state.

Builds the FastAPI app on the in-memory store with ``auction_enabled=True``,
substitutes ``tests.pool_fakes.FakeExchange`` for ``pool_portal.pool_exchange``,
signs in an invented user with provider access to an invented provider, fetches
the provider offers page, provider statement page, buyer order list, and buyer
order detail page through the real routes with ``TestClient``, and prints one
JSON object to stdout. Every name here is invented.
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from trusted_router import pool_portal
from trusted_router.catalog_data import Model, Provider
from trusted_router.catalog_registry import MODELS, PROVIDERS
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.storage import STORE
from trusted_router.token_auction import offerable
from trusted_router.token_auction.lifecycle import (
    OFFER_PAUSED_FOR_ERRORS,
    GrantStatus,
    OfferStatus,
    OnDeadline,
    OrderStatus,
)
from trusted_router.token_auction.offerable import OfferablePair

PROVIDER_SLUG = "northwind"
PROVIDER_NAME = "Northwind Cloud"
USER_EMAIL = "ops@northwind.example"
WORKSPACE_NAME = "Northwind Lab"

LONG_ERROR_MODEL_ID = "nw/northwind-enterprise-confidential-reasoning-v4-preview-2026"
LONG_ORDER_ID = "ord105" + "abcdefgh12345678" * 7 + "0123456789"
assert len(LONG_ORDER_ID) == 128
assert " " not in LONG_ORDER_ID and "-" not in LONG_ORDER_ID

SYNTHETIC_MODELS: tuple[tuple[str, str, str], ...] = (
    ("professional", "nw/atlas-pro", "Atlas Pro"),
    ("efficient", "nw/breeze", "Breeze Lite"),
    ("professional", LONG_ERROR_MODEL_ID, "Comet Enterprise Confidential"),
    ("efficient", "nw/drift", "Drift"),
    ("advanced", "nw/echo", "Echo"),
)


def render() -> dict[str, Any]:
    repo_root = str(Path(__file__).resolve().parents[2])
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)

    from tests.pool_fakes import FakeExchange, make_buyer_fill, make_order, make_seller_fill

    now = datetime(2026, 12, 7, 15, 30, 0, tzinfo=UTC)
    fake = FakeExchange(now=now)
    fake.index_levels = {
        "advanced": 40_000_000,
        "professional": 30_000_000,
        "efficient": 15_000_000,
    }

    assert PROVIDER_SLUG not in PROVIDERS, f"unexpected real provider collision: {PROVIDER_SLUG}"
    PROVIDERS[PROVIDER_SLUG] = Provider(slug=PROVIDER_SLUG, name=PROVIDER_NAME)
    synthetic_pairs = tuple(
        OfferablePair(grade=grade, provider=PROVIDER_SLUG, model=model_id)
        for grade, model_id, _display_name in SYNTHETIC_MODELS
    )
    for _grade, model_id, display_name in SYNTHETIC_MODELS:
        MODELS[model_id] = Model(
            id=model_id, name=display_name, provider=PROVIDER_SLUG, context_length=8_192
        )

    offerable.offerable_pairs = lambda: synthetic_pairs  # type: ignore[assignment]
    pool_portal.pool_exchange = lambda _settings: fake.as_exchange()  # type: ignore[assignment]
    pool_portal.utc_today = lambda: now.date()  # type: ignore[assignment]

    settings = Settings(
        _env_file=None,
        environment="test",
        storage_backend="memory",
        sentry_dsn=None,
        rate_limit_enabled=False,
        auction_enabled=True,
        auction_selling_providers=PROVIDER_SLUG,
        auction_database_url="postgresql://unused@127.0.0.1:9/unused",
    )
    app = create_app(settings, init_observability=False)
    client = TestClient(app)

    user = STORE.ensure_user(USER_EMAIL, email=USER_EMAIL, trial_credit_microdollars=0)
    workspaces = STORE.list_workspaces_for_user(user.id)
    assert workspaces
    workspace = workspaces[0]
    STORE.update_workspace(workspace.id, name=WORKSPACE_NAME)
    raw_session, session = STORE.create_auth_session(
        user_id=user.id,
        provider="email",
        label=USER_EMAIL,
        ttl_seconds=3600,
        state="active",
        workspace_id=workspace.id,
    )
    client.cookies.set("tr_session", raw_session)
    STORE.grant_provider_access(user.id, PROVIDER_SLUG, role="admin")

    # Four offers covering all four visible states, each with a distinct model id.
    # 1. On (live)
    offer_on = fake.book.place_offer(
        offer_id="off-on",
        grade="professional",
        owner=workspace.id,
        provider=PROVIDER_SLUG,
        model="nw/atlas-pro",
        limit_bps=8_500,
        max_concurrency=16,
        reveal_provider=True,
    )
    fake.book.resume_offer(offer_on.offer_id)
    fake.book.set_in_flight(offer_on.offer_id, 3)

    # 2. Off (paused by provider)
    offer_off = fake.book.place_offer(
        offer_id="off-off",
        grade="efficient",
        owner=workspace.id,
        provider=PROVIDER_SLUG,
        model="nw/breeze",
        limit_price=36_000_000,
        max_concurrency=12,
        reveal_provider=False,
    )

    # 3. Off: stopped after errors (paused by exchange on overload errors),
    #    with a long grade and long model id to exercise narrow-width wrapping.
    offer_err = fake.book.place_offer(
        offer_id="off-err",
        grade="professional",
        owner=workspace.id,
        provider=PROVIDER_SLUG,
        model=LONG_ERROR_MODEL_ID,
        limit_bps=9_000,
        max_concurrency=8,
        reveal_provider=False,
    )
    fake.book.pause_offer(offer_err.offer_id, paused_for=OFFER_PAUSED_FOR_ERRORS)

    # 4. Suspended (suspended by exchange)
    offer_susp = fake.book.place_offer(
        offer_id="off-susp",
        grade="efficient",
        owner=workspace.id,
        provider=PROVIDER_SLUG,
        model="nw/drift",
        limit_price=42_000_000,
        max_concurrency=6,
        reveal_provider=False,
    )
    fake.book.suspend_offer(offer_susp.offer_id)
    assert fake.book.offers[offer_on.offer_id].status is OfferStatus.LIVE
    assert fake.book.offers[offer_susp.offer_id].status is OfferStatus.SUSPENDED

    # Provider statement: settled fills across two UTC days (daily rollup derived by FakeViews).
    fake.views.fills[(workspace.id, PROVIDER_SLUG)] = [
        make_seller_fill(
            grant_id="grant-st-1",
            clear_id=501,
            grade="professional",
            offer_id=offer_on.offer_id,
            model="nw/atlas-pro",
            quantity=12,
            delivered_quantity=12,
            weighted_tokens=1_250_000,
            price=30_000_000,
            status=GrantStatus.SETTLED,
            charged_microdollars=37_500,
            earned_microdollars=35_438,
            fee_microdollars=2_062,
            created_at=now - timedelta(hours=5),
            updated_at=now - timedelta(hours=4, minutes=55),
        ),
        make_seller_fill(
            grant_id="grant-st-2",
            clear_id=502,
            grade="professional",
            offer_id=offer_err.offer_id,
            model=LONG_ERROR_MODEL_ID,
            quantity=8,
            delivered_quantity=8,
            weighted_tokens=400_000,
            price=15_000_000,
            status=GrantStatus.SETTLED,
            charged_microdollars=6_000,
            earned_microdollars=5_670,
            fee_microdollars=330,
            created_at=now - timedelta(days=1, hours=2),
            updated_at=now - timedelta(days=1, hours=1, minutes=55),
        ),
    ]

    # Buyer orders across several states.
    fake.views.orders = [
        make_order(
            order_id="ord-101",
            owner=workspace.id,
            batch_id="batch-101",
            grade="advanced",
            status=OrderStatus.NEW,
            quantity=20,
            open_quantity=20,
            granted_quantity=0,
            done_quantity=0,
            limit_bps=8_500,
            limit_price=40_000_000,
            on_deadline=OnDeadline.SPOT,
            hold_microdollars=200_000,
            charged_microdollars=0,
            created_at=now - timedelta(minutes=15),
            deadline=now + timedelta(hours=4),
        ),
        make_order(
            order_id="ord-102",
            owner=workspace.id,
            batch_id="batch-102",
            grade="efficient",
            status=OrderStatus.PARTIALLY_FILLED,
            quantity=1_500,
            open_quantity=300,
            granted_quantity=200,
            done_quantity=1_000,
            limit_bps=None,
            limit_price=20_000_000,
            on_deadline=OnDeadline.SPOT,
            hold_microdollars=500_000,
            charged_microdollars=120_000,
            created_at=now - timedelta(hours=2),
            deadline=now + timedelta(hours=6),
        ),
        make_order(
            order_id="ord-103",
            owner=workspace.id,
            batch_id="batch-103",
            grade="professional",
            status=OrderStatus.FILLED,
            quantity=10,
            open_quantity=0,
            granted_quantity=0,
            done_quantity=10,
            limit_bps=9_000,
            limit_price=35_000_000,
            on_deadline=OnDeadline.CANCEL,
            hold_microdollars=100_000,
            charged_microdollars=45_000,
            created_at=now - timedelta(hours=6),
            deadline=now + timedelta(hours=2),
        ),
        make_order(
            order_id="ord-104",
            owner=workspace.id,
            batch_id="batch-104",
            grade="advanced",
            status=OrderStatus.EXPIRED,
            quantity=15,
            open_quantity=0,
            granted_quantity=0,
            done_quantity=6,
            limit_bps=None,
            limit_price=38_000_000,
            on_deadline=OnDeadline.CANCEL,
            hold_microdollars=150_000,
            charged_microdollars=60_000,
            created_at=now - timedelta(days=1),
            deadline=now - timedelta(hours=2),
        ),
        make_order(
            order_id=LONG_ORDER_ID,
            owner=workspace.id,
            batch_id=LONG_ORDER_ID,
            grade="professional",
            status=OrderStatus.REJECTED,
            quantity=12,
            open_quantity=0,
            granted_quantity=0,
            done_quantity=0,
            limit_bps=8_500,
            limit_price=30_000_000,
            on_deadline=OnDeadline.CANCEL,
            hold_microdollars=0,
            charged_microdollars=0,
            created_at=now - timedelta(days=1, hours=4),
            deadline=now - timedelta(hours=1),
        ),
    ]

    # One named fill and one unnamed fill (with a long model id) for ord-102.
    fake.views.buyer_fills["ord-102"] = [
        make_buyer_fill(
            grant_id="g-buy-1",
            clear_id=601,
            model="nw/atlas-pro",
            provider=PROVIDER_SLUG,
            quantity=600,
            delivered_quantity=600,
            price=18_000_000,
            status=GrantStatus.SETTLED,
            charged_microdollars=72_000,
            created_at=now - timedelta(hours=1, minutes=30),
        ),
        make_buyer_fill(
            grant_id="g-buy-2",
            clear_id=602,
            model=LONG_ERROR_MODEL_ID,
            provider=None,
            quantity=400,
            delivered_quantity=400,
            price=18_000_000,
            status=GrantStatus.SETTLED,
            charged_microdollars=48_000,
            created_at=now - timedelta(hours=1),
        ),
    ]

    offers_path = f"/provider/{PROVIDER_SLUG}/offers"
    statement_path = f"/provider/{PROVIDER_SLUG}/pool"
    orders_path = "/console/pool"
    order_path = "/console/pool/orders/ord-102"
    long_order_path = f"/console/pool/orders/{LONG_ORDER_ID}"

    offers_resp = client.get(offers_path)
    statement_resp = client.get(statement_path)
    orders_resp = client.get(orders_path)
    order_resp = client.get(order_path)
    long_order_resp = client.get(long_order_path)

    for label, resp in (
        ("offers", offers_resp),
        ("statement", statement_resp),
        ("orders", orders_resp),
        ("order", order_resp),
        ("long_order", long_order_resp),
    ):
        assert resp.status_code == 200, f"{label} returned {resp.status_code}"

    csrf_token = pool_portal.pool_offers_csrf_token(session, user.id, PROVIDER_SLUG)
    return {
        "provider": PROVIDER_SLUG,
        "workspace_id": workspace.id,
        "csrf_token": csrf_token,
        "paths": {
            "offers": offers_path,
            "statement": statement_path,
            "orders": orders_path,
            "order": order_path,
            "long_order": long_order_path,
        },
        "pages": {
            "offers": offers_resp.text,
            "statement": statement_resp.text,
            "orders": orders_resp.text,
            "order": order_resp.text,
            "long_order": long_order_resp.text,
        },
        "offers": {
            "on": {"offer_id": offer_on.offer_id, "model": "nw/atlas-pro"},
            "off": {"offer_id": offer_off.offer_id, "model": "nw/breeze"},
            "off_errors": {"offer_id": offer_err.offer_id, "model": LONG_ERROR_MODEL_ID},
            "suspended": {"offer_id": offer_susp.offer_id, "model": "nw/drift"},
        },
        "create_choice": "advanced|nw/echo",
        "order": {
            "order_id": "ord-102",
            "batch_id": "batch-102",
            "named_model": "nw/atlas-pro",
            "named_provider": PROVIDER_SLUG,
            "unnamed_model": LONG_ERROR_MODEL_ID,
        },
        "long_order": {
            "order_id": LONG_ORDER_ID,
            "batch_id": LONG_ORDER_ID,
        },
    }


if __name__ == "__main__":
    print(json.dumps(render()))
