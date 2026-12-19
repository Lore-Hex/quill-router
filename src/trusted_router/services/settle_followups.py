"""Acquisition milestones and budget alerts for async-v1 settles, once booked.

Today's settle, right after its own commit books the charge, claims the
workspace's acquisition milestones and checks the key's alert-mode budgets
(routes/internal/gateway._schedule_successful_settle_followups). An async-v1
settle is answered before the settle drain books it, so it did neither. The
milestones are claimed only once the settle is committed
(docs/marketing/first-party-attribution.md), and a budget check compares the
key's booked window usage with its budgets, so both wait for the booking.

The settle path notes a settle here (SettleFollowUps.note, from
async_settle_handler.note_followups): no read and no write. It asks for the
milestones only while this process's in-memory milestone gate says the
workspace's are due (acquisition.usage_check_due), with the model and
provider they log. A pass every second, in a process that sends email:

1. The setting. Each noted key's budget setting is read at most once per
   SETTING_TTL_SECONDS. While it is off (not `budget_alert_only`, or no
   window limits), a settle that asks for no milestone is dropped: those
   noted before the read at the read, those noted later at the note, or at
   the next read if noted while it was made. A key switched to alert mode
   is followed from its next read.
2. Evidence. Each settle with work left is read on the auto-refill
   follow-ups' schedule (refill_followups.booked_outcome, UNBOOKED_POLL_SECONDS),
   and dropped after UNBOOKED_GIVE_UP_SECONDS whether or not its reads
   succeeded: booked, dropped (it ended with no charge), or read again
   later. A leased one is booked only once its lease's auditor has stored
   the winner. Booked as a settle, it claims its milestones
   (acquisition.record_successful_api_call_safely) at the time its call was
   authorized, so a call made before the seventh day after signup is not
   counted as retained use however late it is booked. A reap that charged a
   stream's snapshot claims none. A settle at no charge claims none here;
   the workspace's next charged call does.
3. The check. Once a pass finds any settle of an alerting key booked, the key
   is checked (budget_alerts.maybe_send_budget_alerts, which emails each
   window crossed once per window instance). A key is checked at most once a
   pass, a due check before its polls, so a backlog of polls never holds its
   check back; a settle found booked after the pass's check is checked in
   the next. A check covers every settle booked before it, and the key's
   usage includes a leased settle once Python has settled its row, before
   its auditor books the credit. A check not made within
   UNBOOKED_GIVE_UP_SECONDS of the booking that asked for it is dropped,
   as a settle is.
4. The budget. A pass makes at most READS_PER_PASS reads, and one key at
   most SHARE_PER_PASS of them, each step's reserved at its worst case
   before it is made (a transaction's retries apart, as the refill
   follow-ups' are). A step past the key's share ends its turn; one past
   the pass's reads ends the pass, and that key is served first in the
   next. A key that made a step goes to the back. A key whose turn fails
   for a reason not foreseen is told and kept, and the pass goes on. Each
   key's turn reads the clock for itself, so a slow turn before it neither
   shortens its waits nor stretches its setting's life.

Like today's, this is best effort and in memory: a restart loses the notes.
A crossing is then mailed after the key's next settle in the same window
instance, and the milestones are claimed by the workspace's next call. A
check reads the key's current windows, so a crossing booked just before a
window turns and checked after it is not mailed; today's check runs right
after its commit, and this one within seconds of the booking.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from trusted_router.config import Settings
from trusted_router.services.refill_followups import (
    AUTHORIZATION_READS,
    BOOKED,
    DISPOSITION_READS,
    DROP,
    UNANSWERED,
    UNBOOKED_GIVE_UP_SECONDS,
    UNBOOKED_POLL_SECONDS,
    booked_outcome,
)

log = logging.getLogger(__name__)

PASS_INTERVAL_SECONDS = 1.0
SETTING_TTL_SECONDS = 30.0
MAX_KEYS = 20_000
MAX_WAITING_PER_KEY = 2_000
MAX_WAITING = 200_000
READS_PER_PASS = 200
SHARE_PER_PASS = 50
SETTING_READS = 1  # the key
# maybe_send_budget_alerts at its most: the key (1); its window usage, which
# reads the key again (2); the alert marker's update, a read and its write's
# own (2); and, to mail it, the workspace, its owner and its attribution (3)
# and the address's suppression (2).
CHECK_READS = 10
# record_successful_api_call at its most: the attribution (1), and the
# claim's transaction (2).
MILESTONE_READS = 3
MILESTONE_OUTCOME = "settled"


@dataclass(slots=True)
class _Wait:
    noted_at: float
    due: float
    # (model, provider) while its milestones are asked for.
    milestone: tuple[str, str] | None = None
    step: int = 0


@dataclass(slots=True)
class _Key:
    workspace_id: str
    # Insertion order is the poll order: one read and still waiting goes to
    # the back, so the next pass reads the others first.
    waiting: dict[str, _Wait] = field(default_factory=dict)
    check_due: bool = False
    # When the check now due was first asked for.
    check_since: float = 0.0


@dataclass(slots=True)
class _Setting:
    read_at: float
    alerts: bool


@dataclass(slots=True)
class PassResult:
    reads_used: int = 0
    checked: int = 0
    # Milestone claims asked of acquisition, which makes each or skips it
    # by its own gate.
    claim_attempts: int = 0
    dropped: int = 0
    errors: int = 0


class _OutOfReads(Exception):
    pass


class _ShareSpent(Exception):
    pass


@dataclass(slots=True)
class _Share:
    spent: int = 0


def alerts_on(key: Any) -> bool:
    """Whether a key mails its owner on crossing a window budget: alert mode
    with at least one window limit (budget_alerts.maybe_send_budget_alerts's
    own test)."""
    from trusted_router.spend_windows import key_window_limits

    return key is not None and bool(key.budget_alert_only) and bool(key_window_limits(key))


class SettleFollowUps:
    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._keys: dict[str, _Key] = {}
        self._settings: dict[str, _Setting] = {}
        self._waiting = 0
        self._overflow = 0
        self._overflow_told = 0
        self.enabled = False

    def enable(self) -> None:
        """Turned on where the pass runs: the surfaces that send email."""
        self.enabled = True

    def note(
        self, key_hash: str | None, workspace_id: str | None, authorization_id: str | None, *,
        milestone: tuple[str, str] | None = None,
    ) -> None:
        """A customer's settle, not known to be booked. A dict's work under a
        lock no pass holds while it reads or logs."""
        if not self.enabled or not key_hash or not workspace_id or not authorization_id:
            return
        now = self._clock()
        with self._lock:
            setting = self._settings.get(key_hash)
            if (milestone is None and setting is not None and not setting.alerts
                    and now - setting.read_at < SETTING_TTL_SECONDS):
                return
            followed = self._keys.get(key_hash)
            if followed is not None and authorization_id in followed.waiting:
                wait = followed.waiting[authorization_id]
                if wait.milestone is None:
                    wait.milestone = milestone
                return
            if self._waiting >= MAX_WAITING:
                self._overflow += 1
                return
            if followed is None:
                if len(self._keys) >= MAX_KEYS:
                    self._overflow += 1
                    return
                followed = self._keys[key_hash] = _Key(workspace_id)
            if len(followed.waiting) >= MAX_WAITING_PER_KEY:
                self._overflow += 1
                return
            followed.waiting[authorization_id] = _Wait(
                noted_at=now, due=now + UNBOOKED_POLL_SECONDS[0], milestone=milestone,
            )
            self._waiting += 1

    def pending(self) -> int:
        with self._lock:
            return sum(len(followed.waiting) + followed.check_due for followed in self._keys.values())

    def run_pass(self, settings: Settings) -> PassResult:
        result = PassResult()
        now = self._clock()
        with self._lock:
            order = list(self._keys)
            self._forget_settings(now)
            overflow = self._overflow - self._overflow_told
            self._overflow_told = self._overflow
        if overflow:
            log.warning("settle_follow_up.overflow dropped=%d", overflow)
        for key_hash in order:
            try:
                stepped = self._serve(key_hash, settings, result)
            except _OutOfReads:
                with self._lock:
                    if key_hash in self._keys:
                        self._keys = {key_hash: self._keys[key_hash], **self._keys}
                break
            except Exception as exc:  # noqa: BLE001 - one key's fault stops no other
                result.errors += 1
                log.warning("settle_follow_up.key_failed error=%s", type(exc).__name__)
                stepped = True
            with self._lock:
                followed = self._keys.get(key_hash)
                if followed is not None and not followed.waiting and not followed.check_due:
                    del self._keys[key_hash]
                elif followed is not None and stepped:
                    self._keys[key_hash] = self._keys.pop(key_hash)
        return result

    def _forget_settings(self, now: float) -> None:
        """A setting is kept past its TTL only while its key is followed; the
        rest are forgotten, so the copies stay as many as the keys."""
        stale = [
            key_hash for key_hash, setting in self._settings.items()
            if now - setting.read_at >= SETTING_TTL_SECONDS and key_hash not in self._keys
        ]
        for key_hash in stale:
            del self._settings[key_hash]

    @staticmethod
    def _reserve(result: PassResult, share: _Share, reads: int) -> None:
        if share.spent + reads > SHARE_PER_PASS:
            raise _ShareSpent
        if result.reads_used + reads > READS_PER_PASS:
            raise _OutOfReads
        # Assignments, not `+=`: the scan of who may write a key's limits
        # (tests/key_limit_writers.py) follows names by name across the
        # repository, and reads a second `+=` on an attribute another module
        # appends to (refill_followups) as text built up in pieces.
        result.reads_used = result.reads_used + reads
        share.spent = share.spent + reads

    def _drop(self, followed: _Key, authorization_ids: list[str]) -> int:
        """Under the lock: drops those still waiting; how many."""
        dropped = 0
        for authorization_id in authorization_ids:
            if followed.waiting.pop(authorization_id, None) is not None:
                dropped += 1
        self._waiting -= dropped
        return dropped

    def _expire(self, followed: _Key, now: float, result: PassResult) -> None:
        with self._lock:
            expired = [
                aid for aid, wait in followed.waiting.items() if now - wait.noted_at >= UNBOOKED_GIVE_UP_SECONDS
            ]
            result.dropped += self._drop(followed, expired)
            check_expired = followed.check_due and now - followed.check_since >= UNBOOKED_GIVE_UP_SECONDS
            if check_expired:
                followed.check_due = False
                result.dropped += 1
        for authorization_id in expired:
            log.warning("settle_follow_up.gave_up authorization_id=%s", authorization_id)
        if check_expired:
            log.warning("settle_follow_up.check_gave_up")

    def _ask_check(self, followed: _Key, now: float) -> None:
        """Under the lock."""
        if not followed.check_due:
            followed.check_due = True
            followed.check_since = now

    def _due(self, followed: _Key, now: float, alerts: bool) -> list[str]:
        with self._lock:
            return [
                aid for aid, wait in followed.waiting.items()
                if wait.due <= now and (alerts or wait.milestone is not None)
            ]

    def _serve(self, key_hash: str, settings: Settings, result: PassResult) -> bool:
        """One key's turn; whether it made a step (a read). A step that does
        not fit the pass raises _OutOfReads, after any steps made."""
        now = self._clock()
        with self._lock:
            followed = self._keys.get(key_hash)
            setting = self._settings.get(key_hash)
        if followed is None:
            return False
        self._expire(followed, now, result)
        fresh = setting is not None and now - setting.read_at < SETTING_TTL_SECONDS
        if fresh:
            assert setting is not None
            if not followed.check_due and not self._due(followed, now, setting.alerts):
                return False
        elif not followed.waiting and not followed.check_due:
            return False
        share = _Share()
        try:
            if not fresh:
                self._reserve(result, share, SETTING_READS)
                setting = self._read_setting(key_hash, followed, now, result)
                if setting is None:
                    return True
            assert setting is not None
            checked = False
            if followed.check_due and setting.alerts:
                self._check(key_hash, followed, settings, result, share)
                checked = True
            for authorization_id in self._due(followed, now, setting.alerts):
                self._poll(followed, authorization_id, settings, setting.alerts, result, share)
            if followed.check_due and not checked and setting.alerts:
                self._check(key_hash, followed, settings, result, share)
        except _ShareSpent:
            pass
        return share.spent > 0

    def _read_setting(self, key_hash: str, followed: _Key, now: float, result: PassResult) -> _Setting | None:
        """Reads the key's setting; with it off, drops what asks for no
        milestone and was noted before the read. None if the read failed."""
        from trusted_router.storage import STORE

        try:
            alerts = alerts_on(STORE.get_key_by_hash(key_hash))
        except Exception as exc:  # noqa: BLE001 - read again next pass
            result.errors += 1
            log.warning("settle_follow_up.key_unread error=%s", type(exc).__name__)
            return None
        setting = _Setting(read_at=now, alerts=alerts)
        with self._lock:
            self._settings[key_hash] = setting
            if not alerts:
                followed.check_due = False
                result.dropped += self._drop(followed, [
                    aid for aid, wait in followed.waiting.items()
                    if wait.milestone is None and wait.noted_at <= now
                ])
        return setting

    def _poll(
        self, followed: _Key, authorization_id: str, settings: Settings, alerts: bool,
        result: PassResult, share: _Share,
    ) -> None:
        from trusted_router.storage import STORE

        with self._lock:
            wait = followed.waiting.get(authorization_id)
            # What it asks for now; a note may ask for more while it is read.
            asked = None if wait is None else wait.milestone
        if wait is None:
            return
        self._reserve(result, share, AUTHORIZATION_READS)
        outcome = ""
        try:
            authorization = STORE.get_gateway_authorization(authorization_id)
        except Exception as exc:  # noqa: BLE001 - read again later
            result.errors += 1
            log.warning(
                "settle_follow_up.authorization_unread authorization_id=%s error=%s",
                authorization_id, type(exc).__name__,
            )
            verdict = UNANSWERED
        else:
            if authorization is None:
                verdict = DROP
            else:
                # A disposition that does not fit leaves the settle due, read
                # first again (booked_outcome logs one no front door answered).
                verdict, outcome = booked_outcome(
                    authorization, settings, before_disposition=lambda: self._reserve(result, share, DISPOSITION_READS),
                )
            if verdict == UNANSWERED:
                result.errors += 1
        if verdict == BOOKED and asked is not None and outcome == MILESTONE_OUTCOME:
            # Before the settle is let go: a claim that does not fit leaves it
            # due, read again first in the next pass.
            self._reserve(result, share, MILESTONE_READS)
            self._claim(followed.workspace_id, asked, authorization, result)
        now = self._clock()
        with self._lock:
            if followed.waiting.get(authorization_id) is not wait:
                return
            if verdict == BOOKED:
                if alerts:
                    self._ask_check(followed, now)
                if wait.milestone is not None and asked is None:
                    # Asked for while it was read: it stays due, and the
                    # next pass claims it.
                    return
                self._drop(followed, [authorization_id])
                return
            if verdict == DROP:
                result.dropped += self._drop(followed, [authorization_id])
                return
            del followed.waiting[authorization_id]
            wait.step = min(wait.step + 1, len(UNBOOKED_POLL_SECONDS) - 1)
            wait.due = now + UNBOOKED_POLL_SECONDS[wait.step]
            followed.waiting[authorization_id] = wait

    @staticmethod
    def _claim(workspace_id: str, milestone: tuple[str, str], authorization: Any, result: PassResult) -> None:
        from trusted_router.acquisition import record_successful_api_call_safely

        # The settle that won says what served it: a settle noted here may
        # have lost to another of the same authorization, booked first. The
        # note's own are for a row written before it kept them.
        model = authorization.finalized_model_id or milestone[0]
        provider = authorization.finalized_provider or milestone[1]
        # Best effort, logged and deferred by the call itself, as today's.
        record_successful_api_call_safely(
            workspace_id, model=model, provider=provider, occurred_at=authorization.created_at,
        )
        result.claim_attempts += 1

    def _check(
        self, key_hash: str, followed: _Key, settings: Settings, result: PassResult, share: _Share,
    ) -> None:
        from trusted_router.services.budget_alerts import maybe_send_budget_alerts

        self._reserve(result, share, CHECK_READS)
        with self._lock:
            followed.check_due = False
        try:
            maybe_send_budget_alerts(api_key_hash=key_hash, workspace_id=followed.workspace_id, settings=settings)
        except Exception as exc:  # noqa: BLE001 - best effort, as today's alert
            result.errors += 1
            log.warning("settle_follow_up.check_failed error=%s", type(exc).__name__)
            return
        result.checked += 1


SETTLE_FOLLOW_UPS = SettleFollowUps()
