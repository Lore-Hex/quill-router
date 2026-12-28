"""No live Stripe calls. Exercise the actual console, payment handlers and ledger."""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
import stripe
from fastapi import BackgroundTasks
from fastapi.testclient import TestClient

from trusted_router.config import Settings
from trusted_router.gift_catalog import PATH
from trusted_router.main import create_app
from trusted_router.routes.internal.webhook import _handle_stripe_event
from trusted_router.services import gift_cards as gifts
from trusted_router.storage import STORE
from trusted_router.storage_models import CreditProvenance
from trusted_router.stripe_trust_history import gift_recipients, scan_stripe_responses
from trusted_router.trust_reconciliation import canonical_mapping, canonical_records_from_events
from trusted_router.trust_tiers import compute_trust_tier
from trusted_router.typed_balance import live_credit_summary

ORIGIN = {"Origin": "http://testserver"}
PI = "pi_testGiftABC123456"
CUSTOMER = "cus_testGift"
METHOD = "pm_testGift"


def identity(client, name):
    user = STORE.ensure_user(f"{name}@example.com", email_verified=True, trial_credit_microdollars=0)
    ws = STORE.list_workspaces_for_user(user.id)[0]
    cookie, _ = STORE.create_auth_session(
        user_id=user.id, provider="test", label="gift", ttl_seconds=3600, workspace_id=ws.id,
    )
    client.cookies.set("tr_session", cookie)
    return user.id, ws.id


def balance(ws):
    return live_credit_summary(ws)["total_credits"]


@pytest.fixture
def shop(monkeypatch):
    # Keep multi-request tests inside one rate-limit window, even at UTC midnight.
    now = datetime(2026, 12, 23, 12, tzinfo=UTC)
    monkeypatch.setattr("trusted_router.storage_rate_limits.utcnow", lambda: now)
    settings = Settings(
        environment="test", gift_card_secret="ab" * 32, gift_card_sales_enabled=True,
        stripe_secret_key="sk_test_fake",  # noqa: S106
    )
    client = TestClient(create_app(settings, init_observability=False), follow_redirects=False)
    buyer, workspace = identity(client, "buyer")
    STORE.set_user_identity_status(buyer, status="approved")
    STORE.set_stripe_customer(workspace, customer_id=CUSTOMER, payment_method_id=METHOD)
    method = {"customer": CUSTOMER, "type": "card", "id": METHOD}
    payments = {}
    orders = []

    def create(**kwargs):
        orders.append(kwargs)
        total = sum(x["price_data"]["unit_amount"] for x in kwargs["line_items"])
        payments[PI] = {
            "id": PI, "metadata": kwargs["payment_intent_data"]["metadata"], "created": 1795000000,
            "customer": kwargs["customer"], "amount": total, "amount_received": total, "currency": "usd",
            "status": "succeeded", "livemode": False, "latest_charge": {
                "payment_intent": PI, "paid": True, "captured": True, "amount_captured": total,
                "amount_refunded": 0, "refunded": False, "currency": "usd", "status": "succeeded",
                "disputed": False, "payment_method_details": {"type": "card"},
            },
        }
        return {"url": "https://checkout.stripe.com/c/pay/fixture"}

    def listing(**kwargs):
        return {"data": [p for p in payments.values() if p["customer"] == kwargs["customer"]]}

    monkeypatch.setattr(stripe.PaymentMethod, "retrieve", lambda *a, **k: method)
    monkeypatch.setattr(stripe.checkout.Session, "create", create)
    monkeypatch.setattr(stripe.PaymentIntent, "list", listing)
    monkeypatch.setattr(stripe.PaymentIntent, "retrieve", lambda intent, **kw: payments.get(intent, {}))
    return client, settings, buyer, workspace, method, payments, orders


def select(client, amount=25):
    response = client.get(PATH + f"?amount={amount}")
    assert response.status_code == 200
    assert "no-store" in response.headers["cache-control"]
    return re.search(r'name="selection" value="([^"]+)" checked', response.text)[1]


def post(client, workspace, action, **data):
    return client.post(PATH + "/" + action, data={"workspace": workspace, **data}, headers=ORIGIN)


def buy(client, workspace, amount=25):
    selection = select(client, amount)
    response = post(client, workspace, "checkout", selection=selection)
    assert response.status_code == 303
    assert response.headers["location"] == "https://checkout.stripe.com/c/pay/fixture"
    receipt = post(client, workspace, "reveal", intent=PI)
    assert receipt.status_code == 200
    assert "no-store" in receipt.headers["cache-control"]
    return receipt.json()["code"]


def test_checkout_send_redeem_refund(shop):
    client, settings, _, ws, _, payments, orders = shop
    code = buy(client, ws)
    assert code.startswith("TR-25-") and len(code) > 45 and PI not in code
    assert code not in client.get(PATH).text
    order = orders[0]
    receipt = urlsplit(order["success_url"])
    assert "Payment confirmed" in client.get(receipt.path + "?" + receipt.query).text
    assert "Payment confirmed" not in client.get(PATH + "?receipt=forged").text
    assert order["customer"] == CUSTOMER and order["payment_method_types"] == ["card"]
    assert order["payment_method_options"]["card"]["request_three_d_secure"] == "any"
    assert order["metadata"] == payments[PI]["metadata"]
    assert "workspace_id" not in order["metadata"]
    assert code not in str(order)
    assert payments[PI]["amount"] == client.get("/gift-cards/catalog.json").json()["products"][1]["total_cents"]
    for event_type in ("checkout.session.completed", "payment_intent.succeeded"):
        event = {"id": "evt_gift", "type": event_type, "data": {"object": {
            **payments[PI], "payment_status": "paid", "amount_total": payments[PI]["amount"],
            "metadata": {**order["metadata"], "workspace_id": ws},
        }}}
        assert not _handle_stripe_event(event, settings, BackgroundTasks())["data"]["credited"]
    assert balance(ws) == 0
    user, recipient = identity(client, "friend")
    assert post(client, recipient, "reveal", intent=PI).status_code == 409
    assert "Level 4" in client.get(PATH).text
    result = post(client, recipient, "redeem", gift_code=f" {code} ")
    assert result.json() == {"redeemed_usd": 25, "credits_available": "$25.00", "credits_empty": False}
    assert code not in result.text
    assert balance(recipient) == 25_000_000
    assert STORE.get_lifetime_topup_microdollars(user) == 0
    assert post(client, recipient, "redeem", gift_code=code).status_code == 409
    tier = compute_trust_tier(
        list(STORE.target.trust_events.values()), owner_identity_status="approved",
        trust_latched_at=None, trust_override_tier=None, qualifying_providers=frozenset({"stripe"}),
        tier3_min_days=0, tier3_min_paid_microdollars=1, now=datetime.now(UTC),
    )
    assert tier.effective_tier == 0
    identity(client, "buyer")
    assert "Redeemed" in client.get(PATH).text
    assert post(client, ws, "reveal", intent=PI).status_code == 409
    refund = {"id": "evt_gift_refund", "type": "refund.created", "created": 1795000300,
              "data": {"object": {"id": "re_gift", "payment_intent": PI, "status": "succeeded",
                                  "amount": payments[PI]["amount"]}}}
    for _ in range(2):
        _handle_stripe_event(refund, settings, BackgroundTasks())
    assert balance(recipient) == balance(ws) == 0


def test_a_redemption_and_its_refund_are_the_facts_that_the_stripe_scan_derives(shop):
    """The reconciler compares the ledger with Stripe and stops at a payment
    that only one of them has. The first gift ever redeemed stopped it."""
    client, settings, _, ws, _, payments, _ = shop
    code = buy(client, ws)
    user, recipient = identity(client, "friend")

    def scanned(refunds=()):
        return scan_stripe_responses(
            payment_intents=[payments[PI]], refunds=refunds, disputes=(), recorded_at=datetime.now(UTC),
            recipients=gift_recipients(STORE.target.trust_events.values()),
        )

    def records(events):
        return canonical_mapping(canonical_records_from_events(
            event for event in events if event.kind != "grant"
        ))

    # Bought and not redeemed: the ledger has no payment, so the scan has none.
    assert scanned().source_events == () and records(STORE.target.trust_events.values()) == {}
    assert gifts.redeem(settings, user, recipient, code) == 25
    ledger = records(STORE.target.trust_events.values())
    assert set(ledger) == {("stripe", "payment", PI)}
    assert records(scanned().source_events) == ledger
    refund = {"id": "re_gift", "payment_intent": PI, "status": "succeeded",
              "amount": payments[PI]["amount"], "created": 1795000300}
    _handle_stripe_event(
        {"id": "evt_gift_refund", "type": "refund.created", "created": 1795000300, "data": {"object": refund}},
        settings, BackgroundTasks(),
    )
    ledger = records(STORE.target.trust_events.values())
    assert len(ledger) == 2
    stamped = {**refund, "_trust_event_created": 1795000300, "_trust_event_type": "refund.created",
               "_trust_ordering_watermark": f"{1795000300:020d}:evt_gift_refund"}
    assert records(scanned([stamped]).source_events) == ledger


def test_dispute_and_reinstatement_follow_recipient_without_reissuing_code(shop):
    client, settings, _, ws, _, payments, _ = shop
    code = buy(client, ws)
    user, recipient = identity(client, "friend")
    assert gifts.redeem(settings, user, recipient, code) == 25
    for kind, status, expected in (("created", "needs_response", 0), ("closed", "won", 25_000_000)):
        event = {
            "id": "evt_gift_" + kind, "type": "charge.dispute." + kind,
            "created": 1795000300 if kind == "created" else 1795000400,
            "data": {"object": {
                "id": "dp_gift", "payment_intent": PI, "status": status,
                "amount": payments[PI]["amount"],
            }},
        }
        for _ in range(2):
            _handle_stripe_event(event, settings, BackgroundTasks())
        assert balance(ws) == 0
        assert balance(recipient) == expected
        assert STORE.credit_event_recorded("gift_card:" + PI)
    assert post(client, recipient, "redeem", gift_code=code).status_code == 409


def test_gift_adds_to_existing_balance_with_normal_transfer_rules(shop):
    client, _, _, ws, *_ = shop
    code = buy(client, ws)
    user, recipient = identity(client, "friend")
    assert STORE.credit_workspace_typed_direct(
        recipient, 3_000_000, "existing-credits", provenance=CreditProvenance.system_grant(),
    )
    assert post(client, recipient, "redeem", gift_code=code).status_code == 200
    assert [w.id for w in STORE.list_workspaces_for_user(user)] == [recipient]
    assert balance(recipient) == 28_000_000
    STORE.set_user_identity_status(user, status="approved")
    outcome, _ = STORE.transfer_workspace_credits(
        recipient, ws, 5_000_000, "transfer", daily_cap_microdollars=10_000_000,
    )
    assert outcome == "accepted"
    assert balance(recipient) == 23_000_000 and balance(ws) == 5_000_000


def test_checkout_guards_and_stale_selection(shop):
    client, settings, buyer, ws, method, _, orders = shop
    selection = select(client)
    assert client.post(PATH + "/checkout", data={"workspace": ws, "selection": selection}).status_code == 403
    assert post(client, "other", "checkout", selection=selection).status_code == 409
    assert "error=checkout" in post(client, ws, "checkout", selection="100." + selection.split(".")[1]).headers["location"]
    method["customer"] = "cus_unrelated"
    assert post(client, ws, "checkout", selection=selection).status_code == 403
    STORE.clear_stripe_payment_method(ws)
    assert post(client, ws, "checkout", selection=selection).status_code == 403
    STORE.set_user_identity_status(buyer, status="declined")
    STORE.set_stripe_customer(ws, customer_id=CUSTOMER, payment_method_id=METHOD)
    assert post(client, ws, "checkout", selection=selection).status_code == 403
    assert not orders
    settings.gift_card_sales_enabled = False
    assert post(client, ws, "checkout", selection=selection).status_code == 404


def test_saved_link_qualifies_but_gift_payment_still_requires_a_card(shop, monkeypatch):
    client, settings, _, ws, method, payments, orders = shop
    method.update(type="link", link={"email": "private@example.com"})
    saved = stripe.PaymentMethod.construct_from(method, settings.stripe_secret_key)
    monkeypatch.setattr(stripe, "api_key", settings.stripe_secret_key)
    monkeypatch.setattr(stripe.PaymentMethod, "retrieve", lambda *a, **kw: saved)
    monkeypatch.setattr(stripe.PaymentIntent, "search", lambda **kw: {"data": []})
    details = client.get("/console/credits/stripe-details")
    assert details.status_code == 200
    assert "Stripe Link" in details.text and "private@example.com" not in details.text
    assert buy(client, ws).startswith("TR-25-")
    assert orders[0]["customer"] == CUSTOMER
    assert orders[0]["payment_method_types"] == ["card"]
    assert orders[0]["payment_method_options"]["card"]["request_three_d_secure"] == "any"
    payments[PI]["latest_charge"]["payment_method_details"]["type"] = "link"
    assert post(client, ws, "reveal", intent=PI).status_code == 409


def test_failed_method_checks_do_not_spend_daily_checkout_quota(shop):
    client, _, _, ws, method, _, orders = shop
    selection = select(client)
    for mismatch in (
        {"customer": None}, {"customer": "cus_elsewhere"}, {"id": "pm_other"},
        {"type": "us_bank_account"}, {"type": "unknown"}, {"type": None},
    ):
        method.update({"customer": CUSTOMER, "id": METHOD, "type": "link", **mismatch})
        assert post(client, ws, "checkout", selection=selection).status_code == 403
    assert not orders
    method["type"] = "link"
    for _ in range(5):
        assert post(client, ws, "checkout", selection=select(client)).status_code == 303
    limited = post(client, ws, "checkout", selection=select(client))
    assert limited.status_code == 429
    assert 0 < int(limited.headers["retry-after"]) <= 86400
    assert len(orders) == 5


def test_repeated_invalid_checkouts_still_hit_the_short_limit(shop, monkeypatch):
    from trusted_router.storage_rate_limits import utcnow

    client, _, _, ws, method, _, orders = shop
    selection = select(client)
    method["customer"] = None
    for _ in range(20):
        assert post(client, ws, "checkout", selection=selection).status_code == 403
    method["customer"] = CUSTOMER
    assert post(client, ws, "checkout", selection=selection).status_code == 429
    assert not orders
    monkeypatch.setattr("trusted_router.storage_rate_limits.utcnow", lambda: utcnow() + timedelta(minutes=10))
    assert post(client, ws, "checkout", selection=selection).status_code == 303
    assert len(orders) == 1


def test_browser_keeps_amount_and_can_recover_from_saved_method_or_quota_error(shop):
    client, _, buyer, ws, method, _, orders = shop
    selection = select(client, 50)
    for error, copy in (("payment_method", "Check your payment method"), ("limit", "00:00 UTC")):
        method["customer"] = None if error == "payment_method" else CUSTOMER
        if error == "limit":
            for _ in range(5):
                STORE.hit_rate_limit(namespace="gift_purchase", subject=buyer, limit=5, window_seconds=86400)
        result = client.post(PATH + "/checkout", headers={**ORIGIN, "Accept": "text/html"},
                             data={"workspace": ws, "selection": selection})
        assert result.status_code == 303
        assert result.headers["location"] == f"{PATH}?amount=50&error={error}"
        page = client.get(result.headers["location"])
        assert copy in page.text and 'role="alert"' in page.text
        assert re.search(r'name="selection" value="50\.[^"]+" checked', page.text)
    assert not orders


def test_same_quote_reuses_checkout_and_paid_card_survives_sales_pause_and_rotation(shop):
    client, settings, buyer, ws, _, _, orders = shop
    selection = select(client, 100)
    for _ in range(2):
        assert post(client, ws, "checkout", selection=selection).status_code == 303
    assert orders[0] == orders[1]
    code = gifts.reveal(settings, buyer, ws, PI)
    settings.gift_card_sales_enabled = False
    settings.gift_card_secret = "cd" * 32 + "," + settings.gift_card_secret
    assert gifts.reveal(settings, buyer, ws, PI) == code
    with pytest.raises(gifts.Unavailable):
        gifts.redeem(settings.model_copy(update={"spanner_database_id": "wrong"}), buyer, ws, code)
    assert gifts.redeem(settings, buyer, ws, code) == 100


def test_tampered_codes_refunds_reviews_and_holds_never_credit(shop):
    client, _, _, ws, _, payments, _ = shop
    code = buy(client, ws)
    _, recipient = identity(client, "friend")
    obj = payments[PI]
    charge = obj["latest_charge"]
    for invalid in ("", code.replace("TR-25-", "TR-100-"), code[:-3] + "!", "z" * 1024):
        result = post(client, recipient, "redeem", gift_code=invalid)
        assert result.status_code == 409
        assert not invalid or invalid not in result.text
    for target, key, bad in (
        (obj, "livemode", True), (obj, "status", "processing"), (obj, "amount_received", 1),
        (obj, "customer", "cus_other"), (obj["metadata"], "gift_usd", "10"),
        (charge, "captured", False), (charge, "amount_refunded", 1),
        (charge, "disputed", True), (charge, "review", "prv_open"),
    ):
        original = target.get(key)
        target[key] = bad
        assert post(client, recipient, "redeem", gift_code=code).status_code == 409
        target[key] = original
    STORE.update_workspace(ws, billing_paused=True)
    assert post(client, recipient, "redeem", gift_code=code).status_code == 409
    assert balance(recipient) == 0 and not STORE.credit_event_recorded("gift_card:" + PI)


def test_one_winner_even_with_many_different_recipients(shop):
    client, settings, _, ws, *_ = shop
    code = buy(client, ws, 10)
    users = [identity(client, f"friend{i}") for i in range(8)]

    def claim(pair):
        try:
            return gifts.redeem(settings, *pair, code)
        except gifts.Unavailable:
            return 0

    with ThreadPoolExecutor(max_workers=8) as threads:
        assert sorted(threads.map(claim, users)) == [0] * 7 + [10]
    assert sum(balance(recipient) for _, recipient in users) == 10_000_000


def test_public_catalog_and_signin(shop):
    client, _, _, _, _, _, orders = shop
    client.cookies.clear()
    page = client.get("/gift-cards")
    assert page.status_code == 200
    assert 'rel="canonical" href="https://trustedrouter.com/gift-cards"' in page.text
    assert client.head("/gift-cards").status_code == 200
    catalog = client.get("/gift-cards/catalog.json").json()
    assert catalog["purchase_requires"] == ["identity_verified", "saved_card_or_link"]
    assert "Stripe Link" in page.text
    assert [item["face_usd"] for item in catalog["products"]] == [10, 25, 50, 100]
    for item in catalog["products"]:
        assert f'id="usd-{item["face_usd"]}"' in page.text
        assert item["total_cents"] == item["face_usd"] * 100 + item["fee_cents"]
        expected = f'{PATH}?amount={item["face_usd"]}'
        assert expected in page.text
        dest = client.get(expected).headers["location"]
        assert parse_qs(urlsplit(dest).query)["next"] == [expected]
    assert not orders


def test_sales_off_by_default():
    client = TestClient(create_app(Settings(environment="test"), init_observability=False))
    assert client.get("/gift-cards/catalog.json").json()["products"] == []
    assert "Sales paused" in client.get("/gift-cards").text
    _, ws = identity(client, "friend")
    assert "currently unavailable" in client.get(PATH).text
    assert post(client, ws, "redeem", gift_code="TR-25-demo").status_code == 404


def test_sales_configuration():
    with pytest.raises(ValueError, match="TR_GIFT_CARD_SECRET"):
        Settings(environment="test", gift_card_sales_enabled=True)
    with pytest.raises(ValueError, match="32-byte"):
        Settings(environment="test", gift_card_secret="ab" * 12)
    with pytest.raises(ValueError, match="Stripe test key"):
        Settings(environment="local", gift_card_sales_enabled=True, gift_card_secret="ab" * 32,
                 stripe_secret_key="not-a-test-key")  # noqa: S106
    public = Settings(environment="test", service_surface="public", gift_card_sales_enabled=True)
    assert not gifts.enabled(public)
