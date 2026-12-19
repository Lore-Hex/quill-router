"""Operational alerts for durable trust recovery work."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from trusted_router.synthetic.alerts import ops_alert

log = logging.getLogger(__name__)

PROVIDER_CONSISTENCY_DELAY_SECONDS = {"stripe": 900, "x402": 900}


def alert_unrecovered_principal(result: Any, store: Any) -> bool:
    """Report a reversed payment whose credit was already spent.

    Every loss is an event in one Sentry issue. A workspace paused for abuse is
    only logged: the pause already stops its spending, and each further reversal
    there used to open another issue that nobody could act on.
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
        log.warning("%s paused_for_abuse=true", message)
        return False
    return ops_alert(
        message,
        fingerprint=["trust.unrecovered_principal"],
        tags={"workspace_id": result.workspace_id},
    )


def _paused_for_abuse(store: Any, workspace_id: str) -> bool:
    """False when unknown, so a failed read never hides a loss."""
    try:
        workspace = store.get_workspace(workspace_id)
    except Exception:  # noqa: BLE001 - the money is already recorded; only the alert is at stake
        log.warning("trust.unrecovered_principal_pause_read_failed workspace_id=%s", workspace_id, exc_info=True)
        return False
    return workspace is not None and "abuse" in workspace.billing_pause_causes


def alert_stale_trust_inbox(store: Any, *, now: datetime | None = None) -> int:
    observed_at = now or datetime.now(UTC)
    alerted = 0
    for provider, delay in PROVIDER_CONSISTENCY_DELAY_SECONDS.items():
        rows = store.list_stale_trust_inbox(
            older_than=observed_at - timedelta(seconds=delay)
        )
        for row in rows:
            if row.provider != provider:
                continue
            ops_alert(
                "trust.inbox_stale "
                f"provider={row.provider} adverse_ref={row.adverse_ref} "
                f"received_at={row.received_at.isoformat()}",
                fingerprint=["trust.inbox_stale", row.provider, row.adverse_ref],
                tags={"provider": row.provider, "adverse_ref": row.adverse_ref},
            )
            alerted += 1
    return alerted


# PR 1b providers remain nonqualifying, but their unmatched adverse work pages.
PROVIDER_CONSISTENCY_DELAY_SECONDS.update({"paypal": 10_800, "adyen": 0})
