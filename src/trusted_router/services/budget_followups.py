"""Budget alerts for async-v1 settles, once their charge is booked.

Today's settle checks the key's alert-mode budgets right after its own commit
books the charge (routes/internal/gateway._schedule_successful_settle_followups,
budget_alerts.maybe_send_budget_alerts). An async-v1 settle is answered before
the settle drain books it, so it made no check. Its acquisition milestones
need no booking, and its route claims them after the answer
(async_settle_handler.note_followups).

The settle path notes the settle here with its key (BudgetFollowUps.note): no
read and no write. A pass every second, in a process that sends email:

1. The setting. Each noted key's budget setting is read at most once per
   SETTING_TTL_SECONDS. A key with no alert-mode budget (not
   `budget_alert_only`, or no window limits) drops the settles noted before
   that read, and a settle noted while that read is fresh is dropped at the
   note. A key switched to alert mode is followed from its next read.
2. Evidence. For an alert-mode key, each settle's authorization is read on
   the auto-refill follow-ups' schedule (refill_followups.booking_evidence,
   UNBOOKED_POLL_SECONDS, at most UNBOOKED_GIVE_UP_SECONDS): booked, dropped
   (it ended with no charge), or read again later. A leased one is booked
   only once its lease's auditor has stored the winner.
3. The check. Once a pass finds any of a key's settles booked, the key is
   checked once (maybe_send_budget_alerts, which compares its booked window
   usage with its budgets and emails each window crossed once per window
   instance). A check covers every settle booked before it.
   A key is checked at most once a pass, a due check before its polls, so a
   backlog of polls never holds its check back; a settle found booked after
   the pass's check is checked in the next.
4. The budget. A pass makes at most READS_PER_PASS reads, and one key at
   most SHARE_PER_PASS of them, each step's reserved at its worst case
   before it is made. A step past the key's share ends its turn; one past
   the pass's reads ends the pass, and that key is served first in the
   next. A key that made a step goes to the back.

Like today's alert, this is best effort and in memory: a restart loses the
notes, and a crossing is then mailed after the key's next settle in the same
window instance. A check reads the key's current windows, so a crossing
booked just before a window turns and checked after it is not mailed; today's
check runs right after its commit, and this one within seconds of the
booking.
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
    booking_evidence,
)

log = logging.getLogger(__name__)

PASS_INTERVAL_SECONDS = 1.0
SETTING_TTL_SECONDS = 30.0
MAX_KEYS = 20_000
MAX_WAITING_PER_KEY = 2_000
READS_PER_PASS = 200
SHARE_PER_PASS = 50
SETTING_READS = 1  # the key
# maybe_send_budget_alerts at its most: the key and its window usage (2); the
# alert marker's update (1); and, to mail it, the workspace, its owner and
# its attribution (3).
CHECK_READS = 6


@dataclass(slots=True)
class _Wait:
    noted_at: float
    due: float
    step: int = 0


@dataclass(slots=True)
class _Key:
    workspace_id: str
    # Insertion order is the poll order: one read and still waiting goes to
    # the back, so the next pass reads the others first.
    waiting: dict[str, _Wait] = field(default_factory=dict)
    check_due: bool = False


@dataclass(slots=True)
class _Setting:
    read_at: float
    alerts: bool


@dataclass(slots=True)
class PassResult:
    reads_used: int = 0
    checked: int = 0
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


class BudgetFollowUps:
    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._keys: dict[str, _Key] = {}
        self._settings: dict[str, _Setting] = {}
        self._overflow = 0
        self._overflow_told = 0
        self.enabled = False

    def enable(self) -> None:
        """Turned on where the pass runs: the surfaces that send email."""
        self.enabled = True

    def note(self, key_hash: str | None, workspace_id: str | None, authorization_id: str | None) -> None:
        """A customer's settle with a charge, not known to be booked."""
        if not self.enabled or not key_hash or not workspace_id or not authorization_id:
            return
        now = self._clock()
        with self._lock:
            setting = self._settings.get(key_hash)
            if setting is not None and not setting.alerts and now - setting.read_at < SETTING_TTL_SECONDS:
                return
            followed = self._keys.get(key_hash)
            if followed is None:
                if len(self._keys) >= MAX_KEYS:
                    self._overflow += 1
                    return
                followed = self._keys[key_hash] = _Key(workspace_id)
            if authorization_id in followed.waiting:
                return
            if len(followed.waiting) >= MAX_WAITING_PER_KEY:
                self._overflow += 1
                return
            followed.waiting[authorization_id] = _Wait(noted_at=now, due=now + UNBOOKED_POLL_SECONDS[0])

    def pending(self) -> int:
        with self._lock:
            return sum(len(followed.waiting) + followed.check_due for followed in self._keys.values())

    def run_pass(self, settings: Settings) -> PassResult:
        result = PassResult()
        now = self._clock()
        with self._lock:
            order = list(self._keys)
            self._forget_settings(now)
            if self._overflow > self._overflow_told:
                log.warning("budget_alert.follow_up_overflow dropped=%d", self._overflow - self._overflow_told)
                self._overflow_told = self._overflow
        for key_hash in order:
            try:
                stepped = self._serve(key_hash, now, settings, result)
            except _OutOfReads:
                break
            if stepped:
                with self._lock:
                    followed = self._keys.pop(key_hash, None)
                    if followed is not None and (followed.waiting or followed.check_due):
                        self._keys[key_hash] = followed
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
        result.reads_used += reads
        share.spent += reads

    def _serve(self, key_hash: str, now: float, settings: Settings, result: PassResult) -> bool:
        """One key's turn; whether it made a step (a read). A step that does
        not fit the pass raises _OutOfReads, after any steps made."""
        with self._lock:
            followed = self._keys.get(key_hash)
            if followed is None:
                return False
            setting = self._settings.get(key_hash)
            fresh = setting is not None and now - setting.read_at < SETTING_TTL_SECONDS
            due = [aid for aid, wait in followed.waiting.items() if wait.due <= now]
            if fresh and not followed.check_due and not due:
                return False
        share = _Share()
        try:
            if not fresh:
                self._reserve(result, share, SETTING_READS)
                if not self._read_setting(key_hash, now, result):
                    return True
            checked = False
            if followed.check_due:
                self._check(key_hash, followed, settings, result, share)
                checked = True
            for authorization_id in due:
                self._poll(followed, authorization_id, now, settings, result, share)
            if followed.check_due and not checked:
                self._check(key_hash, followed, settings, result, share)
        except _ShareSpent:
            pass
        return share.spent > 0

    def _read_setting(self, key_hash: str, now: float, result: PassResult) -> bool:
        """Reads the key's setting; whether its settles are still followed."""
        from trusted_router.storage import STORE

        try:
            alerts = alerts_on(STORE.get_key_by_hash(key_hash))
        except Exception as exc:  # noqa: BLE001 - read again next pass
            result.errors += 1
            log.warning("budget_alert.follow_up_key_unread error=%s", type(exc).__name__)
            return False
        with self._lock:
            self._settings[key_hash] = _Setting(read_at=now, alerts=alerts)
            if alerts:
                return True
            followed = self._keys.get(key_hash)
            if followed is None:
                return False
            kept = {aid: wait for aid, wait in followed.waiting.items() if wait.noted_at > now}
            result.dropped += len(followed.waiting) - len(kept)
            followed.waiting = kept
            followed.check_due = False
            if not kept:
                del self._keys[key_hash]
            return False

    def _poll(
        self, followed: _Key, authorization_id: str, now: float, settings: Settings, result: PassResult,
        share: _Share,
    ) -> None:
        from trusted_router.storage import STORE

        self._reserve(result, share, AUTHORIZATION_READS)
        try:
            authorization = STORE.get_gateway_authorization(authorization_id)
        except Exception as exc:  # noqa: BLE001 - read again later
            result.errors += 1
            log.warning(
                "budget_alert.follow_up_authorization_unread authorization_id=%s error=%s",
                authorization_id, type(exc).__name__,
            )
            verdict = UNANSWERED
        else:
            # A disposition that does not fit leaves the settle due, read
            # first again (booking_evidence logs one no front door answered).
            verdict = DROP if authorization is None else booking_evidence(
                authorization, settings, before_disposition=lambda: self._reserve(result, share, DISPOSITION_READS),
            )
            if verdict == UNANSWERED:
                result.errors += 1
        with self._lock:
            wait = followed.waiting.pop(authorization_id, None)
            if wait is None:
                return
            if verdict == BOOKED:
                followed.check_due = True
                return
            if verdict == DROP:
                result.dropped += 1
                return
            if now - wait.noted_at >= UNBOOKED_GIVE_UP_SECONDS:
                result.dropped += 1
                log.warning("budget_alert.follow_up_gave_up authorization_id=%s", authorization_id)
                return
            wait.step = min(wait.step + 1, len(UNBOOKED_POLL_SECONDS) - 1)
            wait.due = now + UNBOOKED_POLL_SECONDS[wait.step]
            followed.waiting[authorization_id] = wait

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
            log.warning("budget_alert.follow_up_check_failed error=%s", type(exc).__name__)
            return
        result.checked += 1
        with self._lock:
            if not followed.waiting and not followed.check_due and self._keys.get(key_hash) is followed:
                del self._keys[key_hash]


BUDGET_FOLLOW_UPS = BudgetFollowUps()
