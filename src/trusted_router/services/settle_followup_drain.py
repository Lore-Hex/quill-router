"""The control plane's drain of the checks that follow a marked settle
(docs/design/fast-admission-terminals.md, section 4.5).

A settle this service writes is followed here and at once by a refill check, its
milestones and a budget alert (routes/internal/gateway). One that a lease's
auditor writes asks for them in the same commit, as rows
(storage_gcp_settle_followups.py), and this drain makes them, in every process
that owns the payments and the email. It reads the settings as they are now.

- A workspace's row: the milestones of its latest settle, and, if one of its
  settles charged, a refill check, the same that this service makes after a settle
  of its own: it pays if the balance is below the level it is refilled at, and no
  payment is under way. Its Stripe key is the workspace and the generation of the
  last batch that charged, which never comes again, so that check pays once,
  however often it is made and by whom, and one that a later batch asks for has
  another key.
- A key's rows: a budget check of each window instance, against the key's total
  in it as the row has it, so a crossing just before midnight is told of after.
  Just before its email goes the worker looks that the row is still its own. The
  email is sent before the row says so, and so is sent twice rather than not at
  all. One email tells of all the windows that were due together.

A worker claims the rows of one check at a time, so no check holds up another,
however long it takes or often it fails, and the half of a workspace's that was made
is not made again with the half that was not. A check that cannot be made is put
off for as long as the refill outbox's drain puts it off, and is never given up: one
that waits for half an hour is told of, every hour.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from trusted_router.acquisition import record_successful_api_call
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
    Due,
    Ended,
    Followup,
    Key,
    SpannerSettleFollowups,
    settle_followups,
)
from trusted_router.synthetic.alerts import alerts_once, ops_alert

logger = logging.getLogger(__name__)

PASS_INTERVAL_SECONDS = 5.0
ROWS_PER_LOOK = 50
LOOKS_PER_PASS = 20
# The pass ends at the next check's end, so that a busy drain's heartbeat is not late.
PASS_SECONDS = 60
PUT_OFF = timedelta(seconds=RETRY_AFTER_SECONDS)
# A row whose worker stopped waits for its claim to run out, and is not late yet.
LATE_AFTER_SECONDS = STALE_AFTER_SECONDS + CLAIM_SECONDS


@dataclass
class SettleFollowupDrainPass:
    """A process's passes, whose store's passing failures are told of once they last."""

    failures: int = 0
    queue: SpannerSettleFollowups | None = None

    def run(self, settings: Settings) -> dict[str, int] | None:
        """What the pass ended, or None if it could not reach its store."""
        try:
            self.queue = self.queue or settle_followups()
            counts = drain_settle_followups(settings, queue=self.queue)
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


def drain_settle_followups(settings: Settings, *, queue: SpannerSettleFollowups) -> dict[str, int]:
    """Make the checks that are due, the one that has waited longest first. Returns how
    many rows had each end. What is due again meanwhile, as a busy workspace's is, goes
    behind the rest. One whose claim or end the store did not take is in no other's
    way, and its failure is the pass's once the others it looked at are made: the next
    pass begins with others."""
    if settings.service_surface not in {"control", "combined"}:
        raise RuntimeError("the settle follow-ups are the control plane's")
    counts: Counter[str] = Counter()
    failure: Exception | None = None
    ends, asked = queue.clock() + timedelta(seconds=PASS_SECONDS), set[str]()
    for _ in range(LOOKS_PER_PASS):
        at = queue.clock()
        due = queue.due(limit=ROWS_PER_LOOK)
        with alerts_once(_once_an_hour(asked, at)):
            _alert_late(due, at)
        for keys in _together(due):
            try:
                counts.update(_make(keys, settings, queue, asked))
            except Exception as exc:  # noqa: BLE001 - raised below
                failure = failure or exc
            if queue.clock() >= ends:
                break
        if failure is not None or len(due) < ROWS_PER_LOOK or queue.clock() >= ends:
            break
    if counts:
        safe_log(
            logger, logging.INFO, "settle_followups.pass ended=%s",
            ",".join(f"{end}:{count}" for end, count in sorted(counts.items())),
        )
    if failure is not None:
        raise failure
    return dict(counts)


def _together(due: Iterable[Due]) -> list[list[Key]]:
    """The rows that one check takes: a workspace's by itself, and a key's, so that
    one email tells of all its windows. One check has one instance of each window.
    One whose claim the store refused is claimed by itself the next time, so that it
    holds up no other of its key's. The one that has waited longest is first, as it is
    among those that are due."""
    groups: dict[tuple[Any, ...], list[Key]] = {}
    seen: Counter[tuple[str, str, str]] = Counter()
    for row in due:
        workspace_id, key_hash, window, _start = row.key
        if row.refused:
            groups[row.key] = [row.key]
            continue
        seen[workspace_id, key_hash, window] += 1
        groups.setdefault((workspace_id, key_hash, seen[workspace_id, key_hash, window]), []).append(row.key)
    return list(groups.values())


def _make(keys: list[Key], settings: Settings, queue: SpannerSettleFollowups, asked: set[str]) -> list[Ended]:
    """Claim the rows of one check, make it and end it, unless another worker has them."""
    claim = queue.claim(keys)
    if claim is None:
        return []
    checked = _check_budgets(claim, settings, queue) if claim.rows[0].key_hash else [
        _check_workspace(claim.rows[0], settings)]
    at = queue.clock()
    # One whose end raised is told of as if it was put off, which it may be: were the
    # answer lost each time, nothing else would say that the check is never made.
    ended: list[Ended] = ["put_off"] * len(checked)
    try:
        ended = queue.finish(claim, checked)
    finally:
        with alerts_once(_once_an_hour(asked, at)):
            _alert_ended(checked, ended, at)
    return ended


def _check_budgets(claim: Claim, settings: Settings, queue: SpannerSettleFollowups) -> list[Checked]:
    """One end for each row. A window in which the key is not over a budget has nothing
    to be told of, whatever became of the email for the others."""
    rows = claim.rows
    try:
        over, failure = tell_of_window_totals(
            api_key_hash=rows[0].key_hash, workspace_id=rows[0].workspace_id,
            totals=[(row.window, row.window_start, row.total) for row in rows], settings=settings,
            before_dispatch=lambda: queue.holds(claim),
        )
    except Exception as exc:  # noqa: BLE001 - the others' checks go on, and this one is made again
        over, failure = [True] * len(rows), exc
    why = _failed(rows[0], failure) if failure is not None else ""
    return [Checked(row, why, PUT_OFF, told=not why) if each else Checked(row)
            for row, each in zip(rows, over, strict=True)]


def _check_workspace(row: Followup, settings: Settings) -> Checked:
    """Make the refill check and record the milestones, each if it is still to be,
    and neither for the other. The refill check is first, so that no milestone,
    however long it takes, is in its way. It needs no look whether the row is still
    the claim's: whenever it is made, and by whom, it pays only if the balance is
    below its level as the payment is claimed, and once under its key."""
    failed, wait, refilled = "", PUT_OFF, False
    if row.refill_generation is not None:
        try:
            outcome = maybe_charge_after_settle(
                row.workspace_id, settings=settings,
                idempotency_key=f"auto-refill-followup:{row.workspace_id}:{row.refill_generation}",
            )
        except Exception as exc:  # noqa: BLE001 - the others' checks go on, and this one is made again
            failed = _failed(row, exc)
        else:
            refilled = not outcome.retryable and not outcome.resent
            if not refilled:
                failed = outcome.reason
            if failed == "account_changed":
                wait = timedelta(seconds=ACCOUNT_CHANGED_RETRY_AFTER_SECONDS)
    recorded = True
    if row.called_at is not None:
        try:
            record_successful_api_call(
                row.workspace_id, model=row.model, provider=row.provider, occurred_at=row.called_at.isoformat())
        except Exception as exc:  # noqa: BLE001 - as above
            recorded = False
            failed = failed or f"milestone:{_failed(row, exc)}"
    return Checked(row, failed, wait, refilled=refilled, recorded=recorded)


def _failed(row: Followup, exc: Exception) -> str:
    logger.error("settle follow-up failed workspace_id=%s", row.workspace_id, exc_info=exc)
    return type(exc).__name__


def _once_an_hour(asked: set[str], at: datetime) -> Callable[[list[str]], bool]:
    """Every control process in every region runs this drain over the same rows:
    the first to raise an alert in an hour raises it for all. A pass asks for each
    once an hour, however many of its rows call for it. The hour is that of what is
    told of: a worker that stopped in between does not take a later one's alert."""

    def first(fingerprint: list[str]) -> bool:
        alert = f"{'|'.join(fingerprint)}@{at:%Y-%m-%dT%H}"
        if alert in asked:
            return False
        asked.add(alert)
        return STORE.record_webhook_event_once("settle-followups-alert", alert)

    return first


def _alert_late(due: Iterable[Due], at: datetime) -> None:
    """As of the look, at, and before any claim: a claim whose answer is lost each time
    would hide that its rows wait, and this worker may have stopped since the look, and
    another made the check."""
    late = max(((at - row.due_at).total_seconds() for row in due), default=0)
    if late >= LATE_AFTER_SECONDS:
        ops_alert(
            f"ALERT settle follow-ups late overdue_seconds={int(late)}; the refill checks, budget "
            "emails and milestones of marked settles wait",
            fingerprint=["settle-followups", "late"],
        )


def _alert_ended(checked: Iterable[Checked], ended: Iterable[Ended], at: datetime) -> None:
    """Told of once it is written: a batch that landed meanwhile has asked for another
    check, and another worker's row is its own to tell of. And as of before, at: this
    worker may have stopped since, as in _alert_late."""
    for check, end in zip(checked, ended, strict=True):
        row, waited = check.row, (at - check.row.pending_since).total_seconds()
        if check.failed and end in {"put_off", "asked_again"} and waited >= HELD_AFTER_SECONDS:
            ops_alert(
                f"ALERT settle follow-up held row_pending_seconds={int(waited)} workspace_id={row.workspace_id} "
                f"window={row.window or 'none'} reason={check.failed}; its check is put off again, and will be "
                "until it can be made",
                fingerprint=["settle-followups", "held"],
                tags={"workspace_id": row.workspace_id},
            )
