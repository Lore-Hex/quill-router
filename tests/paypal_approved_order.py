"""PayPal's merchant-side GET response, distinct from the POST capture result."""
from typing import Any

import pytest

from trusted_router.config import Settings
from trusted_router.services import paypal_billing
from trusted_router.storage import STORE


def approved_order(order_id: str, workspace: str) -> dict[str, Any]:
    return {
        "id": order_id, "status": "APPROVED",
        "payment_source": {"paypal": {"account_status": "VERIFIED", "email_address": "buyer@example.com"}},
        "purchase_units": [{"reference_id": workspace, "custom_id": f"tr1|{workspace}|2500|2606",
                            "amount": {"currency_code": "USD", "value": "26.06"}}],
    }


def mock_approved_order(monkeypatch: pytest.MonkeyPatch, workspace: str) -> None:
    def lookup(_settings: Settings, path: str, *, order_lookup: bool, **_kwargs: Any) -> dict[str, Any]:
        assert order_lookup and path.startswith("/v2/checkout/orders/")
        row = approved_order(path.rsplit("/", 1)[1], workspace)
        ws = STORE.get_workspace(workspace)
        assert ws is not None
        owner = STORE.get_user(ws.owner_user_id)
        assert owner is not None
        row["payment_source"]["paypal"]["email_address"] = owner.email
        return row

    monkeypatch.setattr(paypal_billing, "_paypal_get", lookup)
