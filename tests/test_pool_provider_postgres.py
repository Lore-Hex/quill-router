"""End-to-end PostgreSQL route walk for the Pool provider portal.

Runs when ``TR_CONFORMANCE_POSTGRES_DSN`` is set and skips otherwise. Exercises
the real ``AuctionService``, ``service.book_pool``, ``PortalViews``, and
``AuctionBook`` behind ``create_app`` with no exchange fakes, cleaning up the
singleton service and scratch schema on exit.
"""

from __future__ import annotations

import csv
import io
import os
import re
import uuid
from collections.abc import Iterator
from dataclasses import replace

import psycopg
import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.storage import STORE
from trusted_router.token_auction.fence import FenceOutcome
from trusted_router.token_auction.lifecycle import OfferStatus
from trusted_router.token_auction.offer_cli import Listing, Refused, run
from trusted_router.token_auction.service import (
    AuctionUnavailable,
    get_auction_service,
    reset_auction_service_for_tests,
)

# Portal behaviour, not grade data: see FROZEN_POOL_GRADES in tests/conftest.py.
pytestmark = pytest.mark.usefixtures("frozen_pool_grades")

_ORIGIN = {"Origin": "http://testserver"}


@pytest.fixture()
def pg_pool_env() -> Iterator[tuple[Settings, str]]:
    dsn = os.environ.get("TR_CONFORMANCE_POSTGRES_DSN")
    if not dsn:
        pytest.skip("set TR_CONFORMANCE_POSTGRES_DSN to run PostgreSQL Pool route tests")

    schema = f"pool_portal_pg_{uuid.uuid4().hex[:16]}"
    settings = Settings(
        _env_file=None,
        environment="test",
        service_surface="combined",
        auction_enabled=True,
        auction_selling_providers="chutes",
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


def test_operator_listing_against_postgres(pg_pool_env: tuple[Settings, str]) -> None:
    settings, _ = pg_pool_env
    service = get_auction_service(settings)
    user = STORE.ensure_user("seller@example.test", email="seller@example.test",
                             trial_credit_microdollars=0)
    STORE.grant_provider_access(user.id, "chutes", role="admin")
    ws = STORE.list_workspaces_for_user(user.id)[0]
    spec = Listing("chutes", "moonshotai/kimi-k3", "advanced", user.id, ws.id,
                   7_940_000, 10, "offer_" + uuid.uuid4().hex)
    STORE.mark_user_email_verified(user.id)
    assert service.fence.check().outcome is FenceOutcome.OPEN
    preview = run(settings, STORE, service, spec)
    assert preview["input_usd_per_million"] == "0.0794"
    assert preview["status"] == "preview"
    book = service.book
    assert run(settings, STORE, service, spec, inspect=True) == {
        "status": "absent", "provider_holds": 0,
    }
    assert book.get_offer(spec.offer_id) is None
    token = str(preview["confirmation"])
    with pytest.raises(Refused, match="inspection"):
        run(settings, STORE, service, spec, apply=token, inspect=True)
    with pytest.raises(Refused, match="confirmation"):
        run(settings, STORE, service, replace(spec, capacity=11), apply=token)
    STORE.revoke_provider_access(user.id, "chutes")
    with pytest.raises(Refused, match="admin grant"):
        run(settings, STORE, service, spec, apply=token)
    STORE.grant_provider_access(user.id, "chutes", role="admin")
    assert book.get_offer(spec.offer_id) is None
    assert run(settings, STORE, service, spec, apply=token)["created"] is True
    assert run(settings, STORE, service, spec, apply=token)["created"] is False
    other = replace(spec, offer_id="other")
    found = run(settings, STORE, service, other, inspect=True)
    assert found["created"] is False and found["offer_id"] == spec.offer_id
    changed = run(settings, STORE, service, replace(other, capacity=2), inspect=True)
    assert changed["status"] == "conflict" and changed["capacity"] == 10
    assert "confirmation" not in changed
    with pytest.raises(Refused, match="existing"):
        run(settings, STORE, service, replace(spec, offer_id="other"))
    book.place_order(order_id="buyer_order", owner="buyer", batch_id="batch",
                     grade=spec.grade, quantity=1, limit_price=spec.limit_price,
                     lifetime_seconds=600, hold_microdollars=100_000)
    book.record_hold_result("buyer_order")
    result = book.run_round(spec.grade)
    assert [(g.offer_id, g.seller, g.price) for g in result.grants] == [
        (spec.offer_id, ws.id, spec.limit_price)
    ]
    book.pause_offer(spec.offer_id)
    paused = run(settings, STORE, service, other, inspect=True)
    assert paused["status"] == "conflict" and paused["actual_status"] == "paused"
    with pytest.raises(Refused, match="not live"):
        run(settings, STORE, service, spec, apply=token)
    assert book.get_offer(spec.offer_id).status is OfferStatus.PAUSED


def test_provider_pool_end_to_end_against_postgres(
    pg_pool_env: tuple[Settings, str],
) -> None:
    settings, _schema = pg_pool_env
    app = create_app(settings, configure_store_arg=False, init_observability=False)
    client = TestClient(app, raise_server_exceptions=False)

    user = STORE.ensure_user("ops@chutes.example", email="ops@chutes.example", trial_credit_microdollars=0)
    raw_session, _session = STORE.create_auth_session(
        user_id=user.id,
        provider="email",
        label="ops@chutes.example",
        ttl_seconds=3600,
    )
    client.cookies.set("tr_session", raw_session)
    STORE.grant_provider_access(user.id, "chutes", role="admin")
    ws = STORE.list_workspaces_for_user(user.id)[0]

    # 1. Load offers page and extract real CSRF token from the rendered form.
    r_get = client.get("/provider/chutes/offers")
    assert r_get.status_code == 200
    soup = BeautifulSoup(r_get.text, "html.parser")
    create_form = soup.find("form", attrs={"action": "/provider/chutes/offers"})
    assert create_form is not None
    tok_el = create_form.find("input", attrs={"name": "csrf_token"})
    assert tok_el is not None
    csrf_token = str(tok_el["value"])

    # 2. Create a paused offer via POST.
    r_create = client.post(
        "/provider/chutes/offers",
        data={
            "csrf_token": csrf_token,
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

    # 3. Verify the paused offer appears in PostgreSQL and on the offers page.
    r_after_create = client.get("/provider/chutes/offers?saved=created")
    assert r_after_create.status_code == 200
    assert "Offer created. It is off until you turn it on." in r_after_create.text
    match = re.search(r'/provider/chutes/offers/([^/"]+)/turn-on', r_after_create.text)
    assert match is not None
    offer_id = match.group(1)

    service = get_auction_service(settings)
    stored = service.book.get_offer(offer_id)
    assert stored is not None
    assert stored.status is OfferStatus.PAUSED
    assert stored.provider == "chutes"
    assert stored.model == "moonshotai/kimi-k3"
    assert stored.grade == "advanced"
    assert stored.owner == ws.id

    # 4. Turn on, change price to a fixed rate ($0.50 / 1M input), and change capacity.
    assert (
        client.post(
            f"/provider/chutes/offers/{offer_id}/turn-on",
            data={"csrf_token": csrf_token},
            headers=_ORIGIN,
            follow_redirects=False,
        ).headers["location"]
        == "/provider/chutes/offers?saved=turned_on"
    )
    assert (
        client.post(
            f"/provider/chutes/offers/{offer_id}/limit",
            data={
                "csrf_token": csrf_token,
                "limit_kind": "price",
                "limit_price": "0.50",
            },
            headers=_ORIGIN,
            follow_redirects=False,
        ).headers["location"]
        == "/provider/chutes/offers?saved=limit"
    )
    assert (
        client.post(
            f"/provider/chutes/offers/{offer_id}/capacity",
            data={"csrf_token": csrf_token, "max_concurrency": "12"},
            headers=_ORIGIN,
            follow_redirects=False,
        ).headers["location"]
        == "/provider/chutes/offers?saved=capacity"
    )
    live_offer = service.book.get_offer(offer_id)
    assert live_offer is not None
    assert live_offer.status is OfferStatus.LIVE
    assert live_offer.limit_price == 50_000_000
    assert live_offer.limit_bps is None
    assert live_offer.max_concurrency == 12

    # 5. Match against a funded buyer order, claim, and settle a real grant.
    service.book.place_order(
        order_id="buyer-ord-1",
        grade="advanced",
        owner="buyer-ws-1",
        batch_id="batch-pg-1",
        limit_price=60_000_000,
        quantity=4,
        hold_microdollars=10_000_000,
        lifetime_seconds=3600,
    )
    service.book.record_hold_result("buyer-ord-1")
    round_res = service.book.run_round("advanced")
    assert len(round_res.grants) == 1
    grant = round_res.grants[0]
    assert grant.offer_id == offer_id

    claimed = service.book.claim_grants("gw-pg-test", limit=5)
    assert [g.grant_id for g in claimed] == [grant.grant_id]
    service.book.settle_grant(
        grant.grant_id,
        "gw-pg-test",
        delivered_quantity=4,
        input_tokens=10_000,
        output_tokens=2_000,
        fee_bps=settings.auction_fee_bps,
    )

    # 6. Statement page and CSV download reflect the real settled grant.
    r_stmt = client.get("/provider/chutes/pool")
    assert r_stmt.status_code == 200
    assert "moonshotai/kimi-k3" in r_stmt.text
    assert "Settled" in r_stmt.text
    assert "buyer-ws-1" not in r_stmt.text
    assert "buyer-ord-1" not in r_stmt.text
    assert "batch-pg-1" not in r_stmt.text

    r_csv = client.get("/provider/chutes/pool.csv")
    assert r_csv.status_code == 200
    rows = list(csv.reader(io.StringIO(r_csv.text)))
    assert len(rows) == 2
    assert rows[0][:3] == ["created_at", "settled_at", "updated_at"]
    assert rows[1][1] == rows[1][2]
    assert rows[1][3] == grant.grant_id
    assert rows[1][5] == "advanced"
    assert rows[1][6] == "moonshotai/kimi-k3"
    assert rows[1][7] == offer_id
    assert rows[1][8] == "settled"

    # 7. Pause and withdraw via POST -> offer disappears from active offers list.
    assert (
        client.post(
            f"/provider/chutes/offers/{offer_id}/pause",
            data={"csrf_token": csrf_token},
            headers=_ORIGIN,
            follow_redirects=False,
        ).headers["location"]
        == "/provider/chutes/offers?saved=paused"
    )
    assert (
        client.post(
            f"/provider/chutes/offers/{offer_id}/withdraw",
            data={"csrf_token": csrf_token},
            headers=_ORIGIN,
            follow_redirects=False,
        ).headers["location"]
        == "/provider/chutes/offers?saved=withdrawn"
    )
    withdrawn = service.book.get_offer(offer_id)
    assert withdrawn is not None
    assert withdrawn.status is OfferStatus.WITHDRAWN

    r_final = client.get("/provider/chutes/offers")
    assert r_final.status_code == 200
    assert offer_id not in r_final.text

    # 8. Closing the service makes book_pool raise AuctionUnavailable.
    service.close()
    with pytest.raises(AuctionUnavailable):
        _ = service.book_pool
