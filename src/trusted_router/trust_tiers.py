"""Pure trust-tier policy shared by the Spanner computation job and tests."""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

from trusted_router.storage_models import AdverseTrustEvent, CreditProvenance, TrustEvent

TRUST_EVENT_KINDS = frozenset({"payment", "refund", "dispute", "abuse", "grant"})
TRUST_EVENT_PROVIDERS = frozenset(
    {"stripe", "paypal", "adyen", "x402", "lightning", "operator", "system"}
)
TRUST_EVENT_LIFECYCLE_STATUSES = frozenset(
    {
        "pending",
        "succeeded",
        "failed",
        "reversed",
        "won",
        "lost",
        "closed",
        "terminal_by_horizon",
    }
)
TRUST_EVENT_DEBIT_STATUSES = frozenset({"debited", "partial", "unrecovered"})
_PAYMENT_SOURCES = {
    "stripe": frozenset({"checkout", "auto_refill", "gift_card"}),
    "paypal": frozenset({"capture"}),
    "adyen": frozenset({"authorisation"}),
    "x402": frozenset({"x402"}),
    "lightning": frozenset({"invoice"}),
}

TRUST_PAUSE_CAUSES = frozenset(
    {"abuse", "principal_recovery", "resharding", "federation", "migration"}
)

_REFUND_TRANSITIONS = {
    None: frozenset({"pending", "succeeded", "failed", "reversed"}),
    "pending": frozenset({"pending", "succeeded", "failed", "reversed"}),
    "succeeded": frozenset({"succeeded", "reversed"}),
    "failed": frozenset({"failed"}),
    "reversed": frozenset({"reversed"}),
    "terminal_by_horizon": frozenset({"terminal_by_horizon"}),
}
_DISPUTE_TRANSITIONS = {
    None: frozenset({"pending", "succeeded", "won", "lost", "closed"}),
    "pending": frozenset({"pending", "succeeded", "won", "lost", "closed"}),
    "succeeded": frozenset({"succeeded", "won", "lost", "closed"}),
    "won": frozenset({"won"}),
    "lost": frozenset({"lost", "closed"}),
    "closed": frozenset({"closed"}),
    "terminal_by_horizon": frozenset({"terminal_by_horizon"}),
}


def validate_adverse_event(event: AdverseTrustEvent) -> None:
    if event.provider not in {"stripe", "x402", "paypal", "adyen"}:
        raise ValueError("unsupported adverse payment provider")
    if event.kind not in {"refund", "dispute"}:
        raise ValueError("adverse trust event must be a refund or dispute")
    if not event.adverse_ref or not event.original_payment_ref:
        raise ValueError("adverse and original payment references are required")
    if event.provider in {"stripe", "x402"} and not event.original_payment_ref.startswith("pi_"):
        raise ValueError("Stripe/x402 adverse event requires a PaymentIntent id")
    if event.amount_micro < 0:
        raise ValueError("adverse amount must not be negative")
    if event.lifecycle_status not in TRUST_EVENT_LIFECYCLE_STATUSES:
        raise ValueError("unsupported adverse lifecycle status")
    if event.occurred_at.tzinfo is None or event.occurred_at.utcoffset() is None:
        raise ValueError("adverse occurred_at must be timezone-aware")
    if not event.provider_ordering_watermark:
        raise ValueError("provider ordering watermark is required")


def adverse_event_payload(event: AdverseTrustEvent) -> str:
    """Serialize the canonical observation used by transactional inbox drain."""

    return json.dumps(
        {
            "event_id": event.event_id,
            "provider": event.provider,
            "kind": event.kind,
            "adverse_ref": event.adverse_ref,
            "original_payment_ref": event.original_payment_ref,
            "amount_micro": event.amount_micro,
            "provider_subtype": event.provider_subtype,
            "lifecycle_status": event.lifecycle_status,
            "occurred_at": event.occurred_at.isoformat(),
            "provider_ordering_watermark": event.provider_ordering_watermark,
            "payload": event.payload,
            "refund_reason": event.refund_reason,
            "fraud_evidence": event.fraud_evidence,
        },
        separators=(",", ":"),
        sort_keys=True,
    )


def _stripe_refund_reason_from_raw_event(raw_event: str, adverse_ref: str) -> str:
    """The Refund.reason inside a raw Stripe Event, for inbox rows from before
    the observation carried ``refund_reason``.

    The live webhook stored the whole Event as ``payload``. Its refund is
    ``data.object`` (``refund.*``, ``charge.refund.updated``) or one of
    ``data.object.refunds.data[]`` (``charge.refunded``); match it by id.
    """

    try:
        event = json.loads(raw_event) if raw_event else None
    except ValueError:
        return ""
    data = event.get("data") if isinstance(event, dict) else None
    obj = data.get("object") if isinstance(data, dict) else None
    if not isinstance(obj, dict):
        return ""
    refunds = obj.get("refunds")
    listed = refunds.get("data") if isinstance(refunds, dict) else None
    for candidate in [obj, *(listed if isinstance(listed, list) else ())]:
        if isinstance(candidate, dict) and str(candidate.get("id") or "") == adverse_ref:
            return str(candidate.get("reason") or "")
    return ""


def adverse_event_from_payload(payload: str) -> AdverseTrustEvent:
    body = json.loads(payload)
    if "refund_reason" in body:
        refund_reason = str(body["refund_reason"] or "")
    elif body.get("kind") == "refund" and body.get("provider") in {"stripe", "x402"}:
        refund_reason = _stripe_refund_reason_from_raw_event(
            str(body.get("payload") or ""), str(body["adverse_ref"])
        )
    else:
        refund_reason = ""
    event = AdverseTrustEvent(
        event_id=str(body["event_id"]),
        provider=str(body["provider"]),
        kind=str(body["kind"]),
        adverse_ref=str(body["adverse_ref"]),
        original_payment_ref=str(body["original_payment_ref"]),
        amount_micro=int(body["amount_micro"]),
        provider_subtype=str(body["provider_subtype"]),
        lifecycle_status=str(body["lifecycle_status"]),
        occurred_at=datetime.fromisoformat(str(body["occurred_at"])),
        provider_ordering_watermark=str(body["provider_ordering_watermark"]),
        payload=str(body.get("payload") or ""),
        refund_reason=refund_reason,
        fraud_evidence=body.get("fraud_evidence") is True,
    )
    validate_adverse_event(event)
    return event


#: The Stripe Refund.reason an operator gives when refunding a charge as fraud.
FRAUD_REFUND_REASON = "fraudulent"
#: Dispute states in which the provider has taken the funds back: an active
#: chargeback, or one already decided either way.
CHARGEBACK_STATUSES = frozenset({"succeeded", "won", "lost"})
#: Adyen files these as disputes so that they claim principal, but each is a
#: merchant or processing reversal, not a cardholder chargeback or fraud report.
_ADYEN_NON_FRAUD_DISPUTE_SUBTYPES = frozenset(
    {"cancellation", "capture_failure", "refund_reversal"}
)


def adverse_event_latches(event: AdverseTrustEvent) -> bool:
    """Whether an adverse observation sets the write-once trust latch.

    Only evidence of fraud latches. Every backend asks this one question of
    every observation it can tie to a payment, before it classifies the
    lifecycle transition: a ``stale`` or ``replay`` observation moves no money
    but is evidence all the same, so the latch does not depend on the order in
    which a provider delivers its events (Stripe stamps an inquiry and its
    chargeback with whole seconds, and can deliver them in either order). A
    fact that first arrives in a non-latching stage latches when a later
    observation makes it evidence, and nothing here ever clears a latch.

    * A refund latches when its reason is ``fraudulent``, at whatever status
      it is observed (pending, succeeded, failed, cancelled, reversed): the
      operator's fraud call is the evidence whether or not the money moved,
      and a refund to a stolen card often fails. A refund with another reason
      or none (a courtesy refund) never latches.
    * A dispute latches once it is a chargeback: the funds were withdrawn
      (``succeeded``) or the chargeback was decided (``won`` or ``lost``).
      ``won`` latches too, so the result does not depend on whether the
      chargeback stage itself was ever delivered; the history backfill sees
      only a dispute's current status. A Stripe inquiry (``pending``, or
      ``closed`` from ``warning_closed``), an Adyen notification of chargeback
      (``pending``) and a horizon terminalization do not latch.
    * An observation marked ``fraud_evidence`` stands for another one of the
      same refund or dispute that was evidence but is not itself written.
    * Adyen's notification of fraud is an issuer fraud report and latches.
      Adyen's cancellations, failed captures and reversed refunds do not.
    """

    if event.fraud_evidence:
        return True
    if event.kind == "refund":
        return event.refund_reason.strip().lower() == FRAUD_REFUND_REASON
    if event.kind != "dispute":
        return False
    if event.provider == "adyen":
        if event.provider_subtype == "fraud":
            return True
        if event.provider_subtype in _ADYEN_NON_FRAUD_DISPUTE_SUBTYPES:
            return False
    return event.lifecycle_status in CHARGEBACK_STATUSES


def mark_waiting_payload(waiting: str, event: AdverseTrustEvent) -> str | None:
    """The waiting row's payload once ``event`` adds evidence of fraud to it.

    ``None`` when it adds none. The row keeps the first observation of a refund
    or dispute, so without the mark an inquiry that arrives before its payment
    would swallow the chargeback that follows it.
    """

    if not adverse_event_latches(event):
        return None
    first = adverse_event_from_payload(waiting)
    if adverse_event_latches(first):
        return None
    return adverse_event_payload(replace(first, fraud_evidence=True))


def adverse_transition_outcome(
    *,
    kind: str,
    old_status: str | None,
    old_watermark: str | None,
    new_status: str,
    new_watermark: str,
) -> str:
    """Classify one lifecycle observation without applying money."""

    if old_status == new_status:
        return "replay"
    if old_watermark is not None and new_watermark <= old_watermark:
        return "stale"
    graph = _REFUND_TRANSITIONS if kind == "refund" else _DISPUTE_TRANSITIONS
    if new_status not in graph.get(old_status, frozenset()):
        return "illegal"
    return "applied"


def adverse_restamp_wins(old_watermark: str | None, event: AdverseTrustEvent) -> bool:
    """Whether a same-status ``replay`` should restamp the stored adverse fact.

    Stripe emits several Events with the same lifecycle status for one refund
    or dispute (``charge.refunded`` + ``refund.created`` in the same second,
    ``refund.updated`` hours later). The live writer keeps the stored fact's
    Event-derived stamps (``occurred_at``, ``provider_subtype``,
    ``provider_ordering_watermark``) converged on the greatest watermark among
    those Events, regardless of delivery order; the history converter chooses
    the same Event, so canonical parity holds (P1 review, findings 2/7).
    Money never moves on a replay.
    """

    return old_watermark is None or event.provider_ordering_watermark > str(old_watermark)


def payment_recovery_target(payment: TrustEvent, adverse: Iterable[TrustEvent]) -> tuple[int, int]:
    """Return (target, net_refunded) from aggregate current adverse state."""

    credited = int(payment.credited_micro or 0)
    payment_amount = int(payment.payment_amount_micro or 0)
    if payment_amount <= 0:
        raise ValueError("payment fact has no positive payment amount")
    rows = list(adverse)
    net_refunded = min(
        payment_amount,
        sum(
            int(row.amount_micro or 0)
            for row in rows
            if row.kind == "refund" and row.lifecycle_status == "succeeded"
        ),
    )
    refund_target = credited * net_refunded // payment_amount
    # ``closed`` is not here: it is Stripe's ``warning_closed``, an inquiry
    # that ended without becoming a chargeback, so no funds were withdrawn.
    # See the horizon wrapper below for the claim a closed row may keep.
    dispute_claims_all = any(
        row.kind == "dispute" and row.lifecycle_status in {"succeeded", "lost"}
        for row in rows
    )
    return (credited if dispute_claims_all else refund_target), net_refunded


@dataclass(frozen=True, slots=True)
class TrustTierDecision:
    computed_tier: int
    effective_tier: int


def validate_credit_provenance(
    *,
    source: str,
    provider: str,
    external_ref: str | None,
    occurred_at: datetime,
) -> None:
    if provider not in TRUST_EVENT_PROVIDERS:
        raise ValueError("unsupported trust-event provider")
    if not source.strip():
        raise ValueError("credit provenance source is required")
    if occurred_at.tzinfo is None or occurred_at.utcoffset() is None:
        raise ValueError("credit provenance occurred_at must be timezone-aware")
    if provider in _PAYMENT_SOURCES and not external_ref:
        raise ValueError("payment credit provenance requires a provider object reference")
    if provider in _PAYMENT_SOURCES and source not in _PAYMENT_SOURCES[provider]:
        raise ValueError("payment credit provenance source does not match its provider")
    if provider in {"stripe", "x402"} and not str(external_ref).startswith("pi_"):
        raise ValueError("Stripe/x402 credit provenance requires a PaymentIntent id")
    if provider == "paypal" and str(external_ref).startswith("WH-"):
        raise ValueError("PayPal credit provenance requires a capture id, not a webhook id")
    if provider in {"operator", "system"}:
        if source not in {"grant", "provisioning"}:
            raise ValueError("operator/system credit source must be grant or provisioning")
        if external_ref is not None:
            raise ValueError("operator/system credit must not carry an external reference")


def payment_or_grant_event(
    workspace_id: str,
    event_id: str,
    amount_microdollars: int,
    provenance: CreditProvenance,
    *,
    recorded_at: datetime,
    payment_amount_microdollars: int | None = None,
    currency: str | None = None,
) -> TrustEvent:
    validate_credit_provenance(
        source=provenance.source,
        provider=provenance.provider,
        external_ref=provenance.external_ref,
        occurred_at=provenance.occurred_at,
    )
    is_payment = provenance.provider in _PAYMENT_SOURCES
    if provenance.source == "gift_card" and event_id != f"gift_card:{provenance.external_ref}":
        raise ValueError("Gift card redemption requires its canonical payment event ID")
    credited = int(amount_microdollars)
    payment_amount = (
        int(payment_amount_microdollars)
        if payment_amount_microdollars is not None
        else credited
    )
    if is_payment and payment_amount <= 0:
        raise ValueError("payment amount must be positive")
    normalized_currency = currency.upper() if currency else None
    if is_payment and (payment_amount_microdollars is None or normalized_currency is None):
        raise ValueError("payment amount and currency are required for payment facts")
    return TrustEvent(
        workspace_id=workspace_id,
        event_id=event_id,
        kind="payment" if is_payment else "grant",
        provider=provenance.provider,
        amount_micro=payment_amount if is_payment else credited,
        original_payment_ref=provenance.external_ref,
        adverse_ref=None,
        occurred_at=provenance.occurred_at,
        recorded_at=recorded_at,
        payment_amount_micro=payment_amount if is_payment else None,
        currency=normalized_currency if is_payment else None,
        credited_micro=credited,
        recovered_micro=0 if is_payment else None,
        provider_subtype=provenance.source,
        lifecycle_status="succeeded",
        cumulative_refunded=0 if is_payment else None,
        recovery_target=0 if is_payment else None,
        debit_status=None,
        unrecovered_micro=0 if is_payment else None,
        provider_ordering_watermark=None,
    )


def effective_trust_tier(
    computed: int, *, trust_override_tier: int | None = None,
    identity_ceiling: int = 3, trust_latched_at: datetime | None = None,
) -> int:
    """Resolve raw policy, or recheck an already materialized shard tier.

    Shards store the effective tier; readers must not reapply a raw override
    because doing so would undo a transactional identity demotion.
    """
    if trust_latched_at is not None:
        return 0
    return max(0, min(3, identity_ceiling, max(computed, trust_override_tier or 0)))


def compute_trust_tier(
    events: Iterable[TrustEvent],
    *,
    owner_identity_status: str,
    trust_latched_at: datetime | None,
    trust_override_tier: int | None,
    qualifying_providers: frozenset[str],
    tier3_min_days: int,
    tier3_min_paid_microdollars: int,
    now: datetime,
    identity_bypass: bool = False,
) -> TrustTierDecision:
    """Compute the converged tier without mutating or clearing a latch."""

    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    qualifying = [
        event
        for event in events
        if event.kind == "payment"
        # A gift carries chargeback liability, not the purchaser's trust.
        and event.provider_subtype != "gift_card"
        and event.provider in qualifying_providers
        and event.lifecycle_status == "succeeded"
    ]
    approved = owner_identity_status == "approved"
    computed = 0
    if qualifying:
        computed = 2 if approved else 1
        first_payment_at = min(event.occurred_at for event in qualifying)
        total_paid = sum(int(event.payment_amount_micro or 0) for event in qualifying)
        has_adverse_history = any(
            event.kind in {"refund", "dispute"} for event in events
        )
        if (
            approved
            and first_payment_at <= now.astimezone(UTC) - timedelta(days=tier3_min_days)
            and total_paid >= tier3_min_paid_microdollars
            and not has_adverse_history
        ):
            computed = 3

    effective = effective_trust_tier(
        computed, trust_override_tier=trust_override_tier,
        identity_ceiling=3 if approved or identity_bypass else 1,
        trust_latched_at=trust_latched_at,
    )
    return TrustTierDecision(computed_tier=computed, effective_tier=effective)


# Slice 1d adds the horizon terminal as an allowed reconciler transition. Kept
# at the end so the independently authored owner/override slice can merge its
# additions without touching the existing transition literals.
_payment_recovery_target_without_horizon = payment_recovery_target


def _payment_recovery_target_with_horizon(
    payment: TrustEvent,
    adverse: Iterable[TrustEvent],
) -> tuple[int, int]:
    rows = tuple(adverse)
    target, net_refunded = _payment_recovery_target_without_horizon(payment, rows)
    credited = int(payment.credited_micro or 0)
    # Horizon terminalization is observational, not a won outcome. Preserve a
    # claim that was already active without turning a warning/pending dispute
    # into a new monetary claim. ``closed`` follows the same rule: a closed
    # inquiry claims nothing of its own, and a ``closed`` row that already
    # holds the full claim keeps it. Before this rule ``closed`` claimed all
    # credited principal, so rows stored then hold that claim; it is released
    # only by an operator, never by the next event on the payment.
    if any(
        row.kind == "dispute"
        and row.lifecycle_status in {"closed", "terminal_by_horizon"}
        and int(row.recovery_target or 0) >= credited
        for row in rows
    ):
        return credited, net_refunded
    return target, net_refunded


payment_recovery_target = _payment_recovery_target_with_horizon

_REFUND_TRANSITIONS["pending"] = _REFUND_TRANSITIONS["pending"] | {
    "terminal_by_horizon"
}
_DISPUTE_TRANSITIONS["pending"] = _DISPUTE_TRANSITIONS["pending"] | {
    "terminal_by_horizon"
}
_DISPUTE_TRANSITIONS["succeeded"] = _DISPUTE_TRANSITIONS["succeeded"] | {
    "terminal_by_horizon"
}


def trust_reconciliation_is_fresh(
    reconciled_through: datetime | None,
    *,
    now: datetime,
    max_age_seconds: int,
) -> bool:
    """Pure PR-2 mint-guard seam; slice 1d deliberately does not call it."""

    from trusted_router.trust_reconciliation import reconciliation_is_fresh

    return reconciliation_is_fresh(
        reconciled_through,
        now=now,
        max_age_seconds=max_age_seconds,
    )
