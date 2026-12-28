"""Public product definitions only. No access to payments, identities or codes."""
from __future__ import annotations

from typing import Any

from trusted_router.config import Settings
from trusted_router.domains import canonical_public_url
from trusted_router.services.checkout_fees import rail_processing_fee

VALUES = (10, 25, 50, 100)
VALUE_STRINGS = frozenset(map(str, VALUES))
PATH = "/console/gift-cards"


def product_name(dollars: int) -> str:
    return f"TrustedRouter ${dollars} gift card for AI credits"


def gift_products(settings: Settings) -> list[dict[str, Any]]:
    products = []
    for dollars in VALUES:
        fee = rail_processing_fee(settings, "card", dollars * 100)
        products.append({
            "sku": f"TR-USD-{dollars}",
            "name": product_name(dollars),
            "currency": "USD",
            "face_usd": dollars,
            "fee_cents": fee.processing_fee_cents,
            "total_cents": fee.charge_amount_cents,
            "url": canonical_public_url(settings, "/gift-cards") + f"#usd-{dollars}",
            "purchase_url": canonical_public_url(settings, PATH, query=f"amount={dollars}"),
        })
    return products
