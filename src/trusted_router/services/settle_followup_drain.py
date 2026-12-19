"""The control plane's drain of the checks that follow a marked settle
(docs/design/fast-admission-terminals.md, section 4.5).

A settle this service writes is followed here and at once by a refill check, its
milestones and a budget alert (routes/internal/gateway). One that a lease's
auditor writes asks for them in the same commit, as rows
(storage_gcp_settle_followups.py), and this drain makes them, in every process
that owns the payments and the email. It reads the settings as they are now.

- A workspace's row: the milestones of its latest settle, and a refill check,
  which reads the balance with every settled charge booked. The check's Stripe
  key is the workspace and the row's generation, which never comes again: a
  check that a crash cut short is made again under the key it had, and the next
  settle's under another. What the refill outbox's drain tries again is put off
  here for as long, as many times.
- A key's rows: a budget check of each window instance, against the key's total
  in it as the row has it, so a crossing just before midnight is told of after.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta

from trusted_router.acquisition import record_successful_api_call_safely
from trusted_router.config import Settings
from trusted_router.safe_logging import safe_log
from trusted_router.services.auto_refill import maybe_charge_after_settle
from trusted_router.services.auto_refill_outbox_drain import (
    ACCOUNT_CHANGED_RETRY_AFTER_SECONDS,
    HELD_AFTER_SECONDS,
    RETRY_AFTER_SECONDS,
    STALE_AFTER_SECONDS,
    TRANSIENT_FAILURE_ALERT_THRESHOLD,
    TRANSIENT_FAILURE_REMINDER_INTERVAL,
)
from trusted_router.services.budget_alerts import alert_on_window_totals
from trusted_router.storage import STORE
from trusted_router.storage_errors import is_transient_store_error
from trusted_router.storage_gcp_settle_followups import (
    Checked,
    Claim,
    Followup,
    SpannerSettleFollowups,
)
from trusted_router.synthetic.alerts import alerts_once, ops_alert

logger = logging.getLogger(__name__)

PASS_INTERVAL_SECONDS = 5.0
ROWS_PER_CLAIM = 50
CLAIMS_PER_PASS = 20
# As the settle outbox gives a refill check up (resolve_auto_refill).
MAX_ATTEMPTS = 12
HEARTBEAT = "scheduler:settle-followups"


@dataclass
class SettleFollowupDrainPass:
    """A pass, whose store's passing failures are told of once they last."""

    failures: int = 0

    def run(self, settings: Settings) -> dict[str, int]:
        try:
            counts = drain_settle_followups(settings)
        except Exception as exc:
            if not is_transient_store_error(exc):
                raise
            self.failures += 1
            lasting = self.failures == TRANSIENT_FAILURE_ALERT_THRESHOLD or (
                self.failures % TRANSIENT_FAILURE_REMINDER_INTERVAL == 0
            )
            logger.log(
                logging.ERROR if lasting else logging.WARNING,
                "settle follow-up drain cannot reach its store consecutive_failures=%d error=%s",
                self.failures, type(exc).__name__, exc_info=lasting,
            )
            return {}
        self.failures = 0
        return counts


def settle_followups() -> SpannerSettleFollowups:
    database = getattr(STORE, "_database", None)
    param_types = getattr(STORE, "_param_types", None)
    if database is None or param_types is None:
        raise RuntimeError("the settle follow-ups require the Spanner store")
    return SpannerSettleFollowups(database, param_types)


def drain_settle_followups(settings: Settings, *, queue: SpannerSettleFollowups | None = None) -> dict[str, int]:
    """Make the checks that are due. Returns how many of each end there were."""
    if settings.service_surface not in {"control", "combined"}:
        raise RuntimeError("the settle follow-ups are the control plane's")
    queue = queue if queue is not None else settle_followups()
    counts: Counter[str] = Counter()
    for _ in range(CLAIMS_PER_PASS):
        claim = queue.claim(limit=ROWS_PER_CLAIM)
        if claim is None:
            break
        with alerts_once(_once_an_hour(queue.clock())):
            _alert_late(claim, queue.clock())
            checked = list(_check(claim, settings, queue.clock))
            for check in checked:
                _alert_held(check, queue.clock())
        counts.update(queue.finish(claim, checked))
        # What is due again by now, as a busy workspace's is, waits for the
        # next pass.
        if len(claim.rows) < ROWS_PER_CLAIM:
            break
    if counts:
        safe_log(
            logger, logging.INFO, "settle_followups.pass ended=%s",
            ",".join(f"{end}:{count}" for end, count in sorted(counts.items())),
        )
    return dict(counts)


def _check(claim: Claim, settings: Settings, clock: Callable[[], datetime]) -> Iterator[Checked]:
    """Each check of a claim, until the claim runs out: what is left is another's
    to claim by then."""
    for rows in _together(claim.rows):
        if clock() >= claim.until:
            return
        put_off: tuple[int, str] | None = None
        try:
            if rows[0].key_hash:
                _check_budgets(rows, settings)
            else:
                put_off = _check_workspace(rows[0], settings)
        except Exception as exc:  # noqa: BLE001 - the others' checks go on, and this one is made again
            logger.exception("settle follow-up failed workspace_id=%s", rows[0].workspace_id)
            put_off = RETRY_AFTER_SECONDS, type(exc).__name__
        for row in rows:
            yield Checked(row) if put_off is None else _put_off(row, *put_off)


def _put_off(row: Followup, seconds: int, reason: str) -> Checked:
    """As the refill outbox's drain: an account that changed under its check
    spends no attempt, and one that has none left is given up, and told of."""
    counted = reason != "account_changed"
    if counted and row.attempts + 1 >= MAX_ATTEMPTS:
        ops_alert(
            f"ALERT settle follow-up exhausted retries workspace_id={row.workspace_id} "
            f"window={row.window or 'none'} reason={reason}; the next settle asks for another check",
            fingerprint=["settle-followups", "dead"],
            tags={"workspace_id": row.workspace_id},
        )
        return Checked(row)
    return Checked(row, timedelta(seconds=seconds), counted)


def _together(rows: Iterable[Followup]) -> Iterator[list[Followup]]:
    """The rows that one check takes: a workspace's by itself, and a key's, so
    that one email tells of all its windows. One check has one instance of each
    window, the oldest first."""
    groups: dict[tuple[str, int], list[Followup]] = {}
    seen: Counter[tuple[str, str]] = Counter()
    for row in sorted(rows, key=lambda row: row.window_start):
        if not row.key_hash:
            yield [row]
            continue
        seen[row.key_hash, row.window] += 1
        groups.setdefault((row.key_hash, seen[row.key_hash, row.window]), []).append(row)
    yield from groups.values()


def _check_budgets(rows: list[Followup], settings: Settings) -> None:
    alert_on_window_totals(
        api_key_hash=rows[0].key_hash, workspace_id=rows[0].workspace_id,
        totals=[(row.window, row.window_start, row.total) for row in rows], settings=settings,
    )


def _check_workspace(row: Followup, settings: Settings) -> tuple[int, str] | None:
    if row.attempts == 0:
        record_successful_api_call_safely(
            row.workspace_id, model=row.model, provider=row.provider,
            occurred_at=row.called_at.isoformat() if row.called_at is not None else None,
        )
    outcome = maybe_charge_after_settle(
        row.workspace_id, settings=settings,
        idempotency_key=f"auto-refill-followup:{row.workspace_id}:{row.generation}",
    )
    if not outcome.retryable:
        return None
    changed = outcome.reason == "account_changed"
    return ACCOUNT_CHANGED_RETRY_AFTER_SECONDS if changed else RETRY_AFTER_SECONDS, outcome.reason


def _once_an_hour(now: datetime) -> Callable[[list[str]], bool]:
    """Every control process in every region runs this drain over the same rows:
    the first to raise an alert in an hour raises it for all."""
    return lambda fingerprint: STORE.record_webhook_event_once(
        "settle-followups-alert", f"{'|'.join(fingerprint)}@{now:%Y-%m-%dT%H}"
    )


def _alert_late(claim: Claim, now: datetime) -> None:
    late = (now - claim.due_since).total_seconds()
    if late >= STALE_AFTER_SECONDS:
        ops_alert(
            f"ALERT settle follow-ups late overdue_seconds={int(late)}; the refill checks, budget "
            "emails and milestones of marked settles wait",
            fingerprint=["settle-followups", "late"],
        )


def _alert_held(check: Checked, now: datetime) -> None:
    waited = (now - check.row.pending_since).total_seconds()
    if check.retry_after is not None and waited >= HELD_AFTER_SECONDS:
        ops_alert(
            f"ALERT settle follow-up held pending_seconds={int(waited)} workspace_id={check.row.workspace_id}; "
            "its refill or its budget check has been put off for half an hour",
            fingerprint=["settle-followups", "held"],
            tags={"workspace_id": check.row.workspace_id},
        )
