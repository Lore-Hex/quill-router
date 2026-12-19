"""The control plane's drain of the checks that follow a marked settle
(docs/design/fast-admission-terminals.md, section 4.5).

A settle this service writes is followed here and at once by a refill check, its
milestones and a budget alert (routes/internal/gateway). One that a lease's
auditor writes asks for them in the same commit, as rows
(storage_gcp_settle_followups.py), and this drain makes them, in every process
that owns the payments and the email. It reads the settings as they are now.

- A workspace's row: the milestones of its latest settle, and, if one of its
  settles charged, a refill check, which reads the balance with every settled
  charge booked. The check's Stripe key is the workspace and the generation of
  the batch that asked, which never comes again: a check that a crash cut short
  is made again under the key it had, and a later settle's under another. The
  payment is claimed only while this worker still has the row. What the refill
  outbox's drain tries again is put off here for as long, as many times.
- A key's rows: a budget check of each window instance, against the key's total
  in it as the row has it, so a crossing just before midnight is told of after.
  Its email is sent before the row says so, and so is sent twice rather than not
  at all.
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
from trusted_router.services.budget_alerts import tell_of_window_totals
from trusted_router.storage import STORE
from trusted_router.storage_errors import is_transient_store_error
from trusted_router.storage_gcp_settle_followups import (
    CLAIM_SECONDS,
    Checked,
    Claim,
    Ended,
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
# A row whose worker stopped waits for its claim to run out, and is not late yet.
LATE_AFTER_SECONDS = STALE_AFTER_SECONDS + CLAIM_SECONDS


@dataclass
class SettleFollowupDrainPass:
    """A pass, whose store's passing failures are told of once they last."""

    failures: int = 0

    def run(self, settings: Settings) -> dict[str, int] | None:
        """What the pass ended, or None if it could not reach its store."""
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
            return None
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
        with alerts_once(_once_an_hour(queue.clock)):
            _alert_late(claim, queue.clock())
            checked = list(_check(claim, settings, queue))
            ended = queue.finish(claim, checked)
            # Told of once it is written: a batch that landed meanwhile has asked
            # for another check, and another worker's row is its own to tell of.
            _alert_ended(claim, checked, ended, queue.clock())
        counts.update(ended)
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


def _check(claim: Claim, settings: Settings, queue: SpannerSettleFollowups) -> Iterator[Checked]:
    """Each check of a claim, until the claim runs out. finish lets go of what is
    left, which keeps its place in line."""
    for rows in _together(claim.rows):
        if queue.clock() >= claim.until:
            return
        try:
            if rows[0].key_hash:
                yield from _check_budgets(rows, settings)
            else:
                yield _check_workspace(rows[0], claim, settings, queue)
        except Exception as exc:  # noqa: BLE001 - the others' checks go on, and this one is made again
            logger.exception("settle follow-up failed workspace_id=%s", rows[0].workspace_id)
            for row in rows:
                yield _put_off(row, RETRY_AFTER_SECONDS, type(exc).__name__)


def _put_off(row: Followup, seconds: int, reason: str) -> Checked:
    """As the refill outbox's drain: an account that changed under its check
    spends no attempt, and a check that has none left is given up."""
    counted = reason != "account_changed"
    if counted and row.attempts + 1 >= MAX_ATTEMPTS:
        return Checked(row, reason)
    return Checked(row, reason, timedelta(seconds=seconds), counted)


def _together(rows: Iterable[Followup]) -> list[list[Followup]]:
    """The rows that one check takes: a workspace's by itself, and a key's, so
    that one email tells of all its windows. One check has one instance of each
    window. The one that has waited longest is first."""
    groups: dict[tuple[str, str, int], list[Followup]] = {}
    seen: Counter[tuple[str, str, str]] = Counter()
    for row in sorted(rows, key=lambda row: row.window_start):
        of = row.workspace_id, row.key_hash, row.window
        seen[of] += 1
        groups.setdefault((row.workspace_id, row.key_hash, seen[of]), []).append(row)
    return sorted(groups.values(), key=lambda group: min(row.due_at for row in group))


def _check_budgets(rows: list[Followup], settings: Settings) -> list[Checked]:
    told = tell_of_window_totals(
        api_key_hash=rows[0].key_hash, workspace_id=rows[0].workspace_id,
        totals=[(row.window, row.window_start, row.total) for row in rows], settings=settings,
    )
    return [Checked(row, told=each) for row, each in zip(rows, told, strict=True)]


def _check_workspace(row: Followup, claim: Claim, settings: Settings, queue: SpannerSettleFollowups) -> Checked:
    recorded = record_successful_api_call_safely(
        row.workspace_id, model=row.model, provider=row.provider,
        occurred_at=row.called_at.isoformat() if row.called_at is not None else None,
    )
    if row.refill_generation is not None:
        key = f"auto-refill-followup:{row.workspace_id}:{row.refill_generation}"
        outcome = maybe_charge_after_settle(
            row.workspace_id, settings=settings, idempotency_key=key,
            still_ours=lambda transaction: queue.holds(transaction, claim, row),
        )
        if outcome.retryable:
            changed = outcome.reason == "account_changed"
            return _put_off(row, ACCOUNT_CHANGED_RETRY_AFTER_SECONDS if changed else RETRY_AFTER_SECONDS, outcome.reason)
        if outcome.attempt_key not in (None, key):
            # It sent an earlier check's payment again, whose answer was lost. The
            # balance can have fallen below the level once more since that one.
            return _put_off(row, RETRY_AFTER_SECONDS, "earlier_payment")
    return Checked(row) if recorded else _put_off(row, RETRY_AFTER_SECONDS, "milestone")


def _once_an_hour(clock: Callable[[], datetime]) -> Callable[[list[str]], bool]:
    """Every control process in every region runs this drain over the same rows:
    the first to raise an alert in an hour raises it for all."""
    return lambda fingerprint: STORE.record_webhook_event_once(
        "settle-followups-alert", f"{'|'.join(fingerprint)}@{clock():%Y-%m-%dT%H}"
    )


def _alert_late(claim: Claim, now: datetime) -> None:
    late = max(((now - row.due_at).total_seconds() for row in claim.rows), default=0)
    if late >= LATE_AFTER_SECONDS:
        ops_alert(
            f"ALERT settle follow-ups late overdue_seconds={int(late)}; the refill checks, budget "
            "emails and milestones of marked settles wait",
            fingerprint=["settle-followups", "late"],
        )


def _alert_ended(claim: Claim, checked: Iterable[Checked], ended: Iterable[Ended], now: datetime) -> None:
    checks = {check.row.key: check for check in checked}
    for row, end in zip(claim.rows, ended, strict=True):
        check = checks.get(row.key)
        if check is None or not check.failed:
            continue
        waited = (now - row.pending_since).total_seconds()
        if end == "given_up":
            ops_alert(
                f"ALERT settle follow-up exhausted retries workspace_id={row.workspace_id} "
                f"window={row.window or 'none'} reason={check.failed}; the next settle asks for another check",
                fingerprint=["settle-followups", "dead"],
                tags={"workspace_id": row.workspace_id},
            )
        elif end in {"put_off", "asked_again"} and waited >= HELD_AFTER_SECONDS:
            ops_alert(
                f"ALERT settle follow-up held pending_seconds={int(waited)} workspace_id={row.workspace_id} "
                f"reason={check.failed}; its refill or its budget check has been put off for half an hour",
                fingerprint=["settle-followups", "held"],
                tags={"workspace_id": row.workspace_id},
            )
