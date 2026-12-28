"""Operational alerts for durable trust recovery work."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from trusted_router.safe_logging import safe_log
from trusted_router.synthetic.alerts import ops_alert
from trusted_router.trust_tiers import adverse_event_from_payload

log = logging.getLogger(__name__)

PROVIDER_CONSISTENCY_DELAY_SECONDS = {"stripe": 900, "x402": 900}


def alert_unrecovered_principal(result: Any, store: Any) -> bool:
    """Report a reversed payment whose credit was already spent.

    A workspace paused for abuse is only logged: the pause already stops its
    spending, so a further reversal there leaves nobody anything to do. The
    issue stays one per workspace: the event limit counts per issue, so losses
    sharing one could drop each other.
    """
    # Reconciliation replays carry the persisted payment shortfall, not a new loss.
    if result.outcome != "applied" or result.unrecovered_micro <= 0 or result.workspace_id is None:
        return False
    message = (
        "trust.unrecovered_principal "
        f"workspace_id={result.workspace_id} "
        f"unrecovered_micro={result.unrecovered_micro}"
    )
    if _paused_for_abuse(store, result.workspace_id):
        safe_log(log, logging.WARNING, "%s paused_for_abuse=true", message)
        return False
    return ops_alert(
        message,
        fingerprint=["trust.unrecovered_principal", result.workspace_id],
        tags={"workspace_id": result.workspace_id},
    )


def _paused_for_abuse(store: Any, workspace_id: str) -> bool:
    """False when unknown, so a failed read never hides a loss."""
    try:
        workspace = store.get_workspace(workspace_id)
    except Exception:  # noqa: BLE001 - the money is already recorded; only the alert is at stake
        safe_log(
            log, logging.WARNING, "trust.unrecovered_principal_pause_read_failed workspace_id=%s",
            workspace_id, exc_info=True,
        )
        return False
    return workspace is not None and "abuse" in workspace.billing_pause_causes


def alert_stale_trust_inbox(store: Any, *, now: datetime | None = None) -> int:
    observed_at = now or datetime.now(UTC)
    alerted = 0
    for provider, delay in PROVIDER_CONSISTENCY_DELAY_SECONDS.items():
        rows = store.list_stale_trust_inbox(
            older_than=observed_at - timedelta(seconds=delay)
        )
        seen: set[str] = set()
        for row in rows:
            if row.provider != provider:
                continue
            reference = _inbox_adverse_ref(row)
            if reference in seen:
                continue
            seen.add(reference)
            ops_alert(
                "trust.inbox_stale "
                f"provider={row.provider} adverse_ref={reference} "
                f"received_at={row.received_at.isoformat()}",
                fingerprint=["trust.inbox_stale", row.provider, reference],
                tags={"provider": row.provider, "adverse_ref": reference},
            )
            alerted += 1
    return alerted


def _inbox_adverse_ref(row: Any) -> str:
    """The id an operator can look up, one per refund or dispute.

    Stripe/x402 keep a row per lifecycle state, so the key is not the id. A
    PayPal/Adyen row is resolved by its key, and the alert names that.
    """

    if row.provider in {"stripe", "x402"}:
        try:
            return adverse_event_from_payload(str(row.payload)).adverse_ref
        except Exception as exc:  # noqa: BLE001 - a row that cannot be read must still page
            safe_log(
                log, logging.WARNING, "trust.inbox_payload_unreadable provider=%s error=%s",
                row.provider, type(exc).__name__,
            )
    return str(row.adverse_ref)


# PR 1b providers remain nonqualifying, but their unmatched adverse work pages.
PROVIDER_CONSISTENCY_DELAY_SECONDS.update({"paypal": 10_800, "adyen": 0})
