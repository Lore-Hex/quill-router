"""Single-use gifts of regular credits, backed by paid Stripe intents.

The PaymentIntent is the durable purchase record. Stripe never receives a
redeemable code. AES-SIV lets the buyer recover exactly the same opaque code
without storing a bearer credential. The ledger, NOT a Stripe metadata update
or a read-before-write check, arbitrates simultaneous redemptions.
"""

from __future__ import annotations

import base64
import hashlib
import re
import secrets
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast

import stripe
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESSIV
from fastapi import HTTPException

from trusted_router.billing_policy import is_wallet_only_user
from trusted_router.config import Settings
from trusted_router.errors import assert_workspace_billing_active
from trusted_router.gift_catalog import PATH, VALUE_STRINGS, VALUES, product_name
from trusted_router.money import MICRODOLLARS_PER_CENT
from trusted_router.services.auto_refill import AUTO_REFILL_PAYMENT_METHOD_TYPES
from trusted_router.services.checkout_fees import rail_processing_fee
from trusted_router.signup_gate import require_non_disposable_billing_email
from trusted_router.storage import STORE
from trusted_router.storage_models import CreditProvenance, User, Workspace

INTENT_ID = re.compile(r"pi_[A-Za-z0-9]{8,100}")
_CODE = re.compile(r"TR-([1-9][0-9]{0,2})-([A-Za-z0-9_-]{30,160})")


class Unavailable(Exception):
    """Do not distinguish invalid, spent, held or refunded codes to a claimant."""


class PaymentMethodRequired(HTTPException):
    def __init__(self) -> None:
        super().__init__(403, "Check your saved card or Stripe Link payment method in Credits.")


class CheckoutLimit(HTTPException):
    def __init__(self, retry_after: int) -> None:
        super().__init__(
            429, "Daily gift checkout limit reached. Try again after 00:00 UTC.",
            headers={"Retry-After": str(retry_after)},
        )


def enabled(settings: Settings) -> bool:
    return bool(
        settings.gift_card_secret and settings.stripe_secret_key
        and (settings.environment in {"test", "local"} or (
            settings.storage_backend == "spanner-clickhouse"
            and settings.stripe_webhook_secret
        ))
    )


def _keys(settings: Settings) -> list[AESSIV]:
    # Keep earlier keys for every outstanding gift, newest first.
    keys = (settings.gift_card_secret or "").split(",")
    if not enabled(settings):
        raise HTTPException(503, "Gift cards are temporarily unavailable.")
    return [AESSIV(bytes.fromhex(key)) for key in keys]


def _context(settings: Settings, purpose: str, *fields: str) -> list[bytes]:
    # The same Stripe account can serve several independent credit ledgers.
    return [value.encode() for value in (
        "tr-gift-v1", settings.environment, settings.storage_backend,
        settings.gcp_project_id, settings.spanner_instance_id or "",
        settings.spanner_database_id or "", purpose, *fields,
    )]


def _seal(key: AESSIV, value: str, context: list[bytes]) -> str:
    return base64.urlsafe_b64encode(key.encrypt(value.encode(), context)).decode().rstrip("=")


def _open(settings: Settings, token: str, context: list[bytes]) -> tuple[str, AESSIV]:
    if not re.fullmatch("[A-Za-z0-9_-]{30,160}", token):
        raise Unavailable
    try:
        data = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
    except ValueError:
        raise Unavailable from None
    if base64.urlsafe_b64encode(data).decode().rstrip("=") != token:
        raise Unavailable
    for key in _keys(settings):
        try:
            return key.decrypt(data, context).decode(), key
        except InvalidTag:
            continue
    raise Unavailable


def active_owner(user_id: str, workspace_id: str) -> tuple[User, Workspace]:
    user = STORE.get_user(user_id)
    workspace = STORE.get_workspace(workspace_id)
    if (
        not user or user.suspended or user.disabled or not workspace or workspace.deleted
        or workspace.federated_home or workspace.owner_user_id != user_id
    ):
        raise HTTPException(403, "Choose an active workspace you own.")
    assert_workspace_billing_active(workspace)
    return user, workspace


def _dict(obj: Any) -> dict[str, Any]:
    if isinstance(obj, dict):
        return obj
    return dict(obj.to_dict())


def _order_context(
    settings: Settings, user: str, workspace: str, customer: str, dollars: int, total: int,
) -> list[bytes]:
    return _context(settings, "order", user, workspace, customer, str(dollars), str(total))


def quote(settings: Settings, user: str, workspace: str, customer: str, dollars: int) -> str:
    total = rail_processing_fee(settings, "card", dollars * 100).charge_amount_cents
    return _seal(
        _keys(settings)[0], f"{int(time.time())}:{secrets.token_hex(16)}",
        _order_context(settings, user, workspace, customer, dollars, total),
    )


def _reference(order: str) -> str:
    # Identifies the row to highlight on return. Never a payment or a code.
    return hashlib.sha256(order.encode()).hexdigest()[:16]


def checkout(
    settings: Settings, user_id: str, workspace_id: str, dollars: int, order: str, origin: str,
) -> str:
    if not settings.gift_card_sales_enabled or not enabled(settings):
        raise HTTPException(404)
    user, workspace = active_owner(user_id, workspace_id)
    if not user.identity_verified or is_wallet_only_user(user):
        raise HTTPException(403, "Level 4 verification is required.")
    require_non_disposable_billing_email(user.email)
    account = STORE.get_credit_account(workspace_id)
    if not account or not account.stripe_customer_id or not account.stripe_payment_method_id:
        raise PaymentMethodRequired
    if dollars not in VALUES:
        raise Unavailable
    customer = account.stripe_customer_id
    fee = rail_processing_fee(settings, "card", dollars * 100)
    payload, _ = _open(settings, order, _order_context(
        settings, user.id, workspace.id, customer, dollars, fee.charge_amount_cents,
    ))
    issued, nonce = payload.split(":")
    if not 0 <= int(time.time()) - int(issued) <= 900:
        raise Unavailable
    method = _dict(stripe.PaymentMethod.retrieve(
        account.stripe_payment_method_id, api_key=settings.stripe_secret_key,
    ))
    # Match the webhook's saved-method policy, not the type of the new charge.
    # A saved Link method qualifies the buyer; the gift itself stays card-only.
    if (
        method.get("customer") != customer or method.get("type") not in AUTO_REFILL_PAYMENT_METHOD_TYPES
        or method.get("id") != account.stripe_payment_method_id
    ):
        raise PaymentMethodRequired

    # Do not set workspace_id: top-up webhook and historical backfill readers
    # use it to attribute purchased principal to the funding workspace.
    metadata = {
        "kind": "gift_card", "gift_buyer": user.id, "gift_workspace": workspace.id,
        "gift_usd": str(dollars), "gift_order": order, "tr_identity_verified": "true",
    }
    items = fee.checkout_line_items()
    items[0]["price_data"]["product_data"]["name"] = product_name(dollars)
    # Reserve before creating a session, but do not spend a daily slot on
    # rejected prerequisites. Keep the original bucket across rolling deploys.
    hit = STORE.hit_rate_limit(namespace="gift_purchase", subject=user.id, limit=5, window_seconds=86400)
    if not hit.allowed:
        raise CheckoutLimit(hit.retry_after_seconds)
    session = _dict(stripe.checkout.Session.create(
        api_key=settings.stripe_secret_key,
        idempotency_key=f"tr-gift:{nonce}",
        customer=customer, mode="payment", payment_method_types=["card"],
        payment_method_options={"card": {"request_three_d_secure": "any"}},
        line_items=cast(Any, items), metadata=metadata, payment_intent_data={"metadata": metadata},
        expires_at=int(issued) + 3600,
        success_url=f"{origin}{PATH}?receipt={_reference(order)}#purchases", cancel_url=f"{origin}{PATH}",
    ))
    url = str(session.get("url") or "")
    if not url.startswith("https://checkout.stripe.com/"):
        raise Unavailable
    return url


@dataclass(frozen=True)
class Purchase:
    intent: str
    dollars: int
    total: int
    created: datetime
    buyer: str
    workspace: str
    reference: str

    @property
    def event(self) -> str:
        return f"gift_card:{self.intent}"


def _purchase(settings: Settings, obj: dict[str, Any]) -> tuple[Purchase, AESSIV]:
    meta = obj.get("metadata") or {}
    charge = obj.get("latest_charge")
    intent = obj.get("id")
    total = obj.get("amount")
    live = settings.environment not in {"test", "local"}
    if (
        meta.get("kind") != "gift_card" or "workspace_id" in meta
        or not isinstance(intent, str) or not INTENT_ID.fullmatch(intent)
        or meta.get("gift_usd") not in VALUE_STRINGS
        or not isinstance(total, int) or total < int(meta["gift_usd"]) * 100
        or obj.get("currency") != "usd" or obj.get("amount_received") != total
        or obj.get("status") != "succeeded" or obj.get("livemode") is not live
        or not obj.get("customer") or obj.get("review")
        or not isinstance(charge, dict) or charge.get("payment_intent") != intent
        or charge.get("status") != "succeeded" or charge.get("paid") is not True
        or charge.get("captured") is not True or charge.get("amount_captured") != total
        or charge.get("currency") != "usd" or charge.get("disputed") is not False
        or charge.get("refunded") is not False or charge.get("amount_refunded") != 0
        or charge.get("review") or (charge.get("payment_method_details") or {}).get("type") != "card"
    ):
        raise Unavailable
    purchase = Purchase(
        intent, int(meta["gift_usd"]), total, datetime.fromtimestamp(obj["created"], tz=UTC),
        meta.get("gift_buyer", ""), meta.get("gift_workspace", ""), _reference(meta.get("gift_order", "")),
    )
    _, key = _open(settings, meta.get("gift_order", ""), _order_context(
        settings, purchase.buyer, purchase.workspace, obj["customer"], purchase.dollars, total,
    ))
    return purchase, key


def history(
    settings: Settings, user_id: str, workspace_id: str, customer: str, after: str,
) -> tuple[list[tuple[Purchase, bool]], str]:
    if after and not INTENT_ID.fullmatch(after):
        raise Unavailable
    params: dict[str, Any] = {"starting_after": after} if after else {}
    page = _dict(stripe.PaymentIntent.list(
        api_key=settings.stripe_secret_key, customer=customer, limit=10,
        expand=["data.latest_charge"], **params,
    ))
    rows = []
    for obj in page["data"]:
        try:
            card, _ = _purchase(settings, obj)
        except Unavailable:
            continue
        if (card.buyer, card.workspace, obj["customer"]) == (user_id, workspace_id, customer):
            rows.append((card, STORE.credit_event_recorded(card.event)))
    return rows, page["data"][-1]["id"] if page.get("has_more") and page["data"] else ""


def _fetch(settings: Settings, intent: str) -> tuple[Purchase, AESSIV]:
    if not INTENT_ID.fullmatch(intent):
        raise Unavailable
    obj = _dict(stripe.PaymentIntent.retrieve(
        intent, api_key=settings.stripe_secret_key, expand=["latest_charge"],
    ))
    if obj.get("id") != intent:
        raise Unavailable
    return _purchase(settings, obj)


def reveal(settings: Settings, user_id: str, workspace_id: str, intent: str) -> str:
    active_owner(user_id, workspace_id)
    card, key = _fetch(settings, intent)
    if (card.buyer, card.workspace) != (user_id, workspace_id) or STORE.credit_event_recorded(card.event):
        raise Unavailable
    payload = _seal(key, card.intent, _context(settings, "code", str(card.dollars)))
    return f"TR-{card.dollars}-{payload}"


def redeem(settings: Settings, user_id: str, workspace_id: str, code: str) -> int:
    active_owner(user_id, workspace_id)
    match = _CODE.fullmatch(code.strip())
    if not match:
        raise Unavailable
    face, token = match.groups()
    intent, _ = _open(settings, token, _context(settings, "code", face))
    card, _ = _fetch(settings, intent)
    if str(card.dollars) != face:
        raise Unavailable
    try:
        active_owner(card.buyer, card.workspace)
    except HTTPException:
        raise Unavailable from None
    try:
        credited = STORE.credit_workspace_typed_direct(
            workspace_id, card.dollars * 100 * MICRODOLLARS_PER_CENT, card.event,
            provenance=CreditProvenance("gift_card", "stripe", card.intent, card.created),
            payment_amount_microdollars=card.total * MICRODOLLARS_PER_CENT, currency="usd",
            required_owner_user_id=user_id,
        )
    except ValueError as exc:
        if str(exc) == "credit_workspace_owner_mismatch":
            raise Unavailable from None
        raise
    if not credited:
        raise Unavailable
    return card.dollars
