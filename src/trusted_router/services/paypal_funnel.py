"""Private, best-effort telemetry for the operator PayPal refusal report."""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any, Literal

from trusted_router.safe_logging import safe_log

log = logging.getLogger(__name__)
EVENT = "billing.paypal_funnel.v1"


def _fingerprint(namespace: str, value: object) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    return hashlib.sha256(f"{EVENT}:{namespace}:{value}".encode(errors="replace")).hexdigest()


def _positive(value: object) -> int | None:
    return value if type(value) is int and value > 0 else None


@dataclass(frozen=True)
class FunnelEvent:
    kind: Literal["refused", "stripe_credit", "paypal_credit", "charge"]
    user: str | None = None
    workspace: str | None = None
    payment: str | None = None
    credit_cents: int | None = None
    gross_cents: int | None = None
    stage: str | None = None
    precheck: bool = False
    reasons: tuple[str, ...] = ()
    card: bool | None = None
    paid_at: int | None = None
    started_at: int | None = None

    def emit(self) -> None:
        safe_log(log, logging.INFO, EVENT, extra={"paypal_funnel": self})

    def payload(self) -> dict[str, object]:
        # Project this record only; never serialize the request or arbitrary log extras.
        return {"event": EVENT, "severity": "INFO",
                **{k: v for k, v in asdict(self).items() if v is not None and v != ()}}


def refused(
    stage: Literal["checkout", "capture"], workspace_id: str, user_id: str | None,
    reasons: Sequence[str], credit_cents: int | None, gross_cents: int | None = None,
    *, precheck: bool = False,
) -> None:
    FunnelEvent(
        "refused", user=_fingerprint("user", user_id), workspace=_fingerprint("ws", workspace_id),
        stage=stage, reasons=tuple(sorted(set(reasons))), precheck=precheck,
        credit_cents=_positive(credit_cents), gross_cents=_positive(gross_cents),
    ).emit()


def paypal_credit(
    workspace_id: str, user_id: str | None, capture_id: str, credit_cents: int, gross_cents: int,
) -> None:
    FunnelEvent(
        "paypal_credit", user=_fingerprint("user", user_id), workspace=_fingerprint("ws", workspace_id),
        payment=_fingerprint("paypal", capture_id), credit_cents=credit_cents, gross_cents=gross_cents,
    ).emit()


def stripe_payment(
    event: Mapping[str, Any], obj: Mapping[str, Any], *, credited_cents: int | None = None,
) -> None:
    """Join the actual charge rail and the committed manual credit, in either order."""
    if event.get("livemode") is not True or obj.get("currency") != "usd":
        return
    metadata = obj.get("metadata")
    if not isinstance(metadata, Mapping) or metadata.get("payment_method") != "card":
        return
    payment = _fingerprint("stripe", obj.get("payment_intent"))
    if not payment:
        return
    paid_at = _positive(event.get("created"))
    if credited_cents is not None:
        FunnelEvent(
            "stripe_credit", payment=payment, user=_fingerprint("user", metadata.get("initiating_user_id")),
            workspace=_fingerprint("ws", metadata.get("workspace_id")),
            credit_cents=credited_cents, gross_cents=_positive(obj.get("amount_total")),
            # A choice of multiple methods is NOT confirmation of a card payment.
            card=True if obj.get("payment_method_types") == ["card"] else None,
            paid_at=paid_at, started_at=_positive(obj.get("created")),
        ).emit()
    elif event.get("type") == "charge.succeeded" and obj.get("paid") is True:
        details = obj.get("payment_method_details")
        if isinstance(details, Mapping) and isinstance(details.get("type"), str):
            FunnelEvent("charge", payment=payment, card=details["type"] == "card", paid_at=paid_at).emit()
