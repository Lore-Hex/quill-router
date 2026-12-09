"""Auto-refill checks for settles booked after their answer.

Today's settle checks the workspace's auto-refill once its charge is booked,
right after the answer (routes/internal/gateway._schedule_auto_refill). Two
kinds of settle are booked later, so they never made the check:

- a leased settle (the fast path's older wire): the lease's owner decides
  the charge, and the lease's auditor books it on the credit rows a moment
  later;
- an async-v1 settle: accepted, then booked by the settle drain, a worker
  with no payment credential.

The settle path notes such a settle here (RefillFollowUps.note), which costs
the answer nothing: no read and no write. A pass every second, in the
process that owns payments, makes the check once the charge is booked, with
the settlement's idempotency key, at most once per workspace per pass:

1. Auto-refill off at a setting read made after a settle was noted drops
   it, as today's check finds it off. A workspace's setting is read at most
   once per SETTING_TTL_SECONDS; a settle noted after the last read waits
   for the next.
2. An accepted settle waits until its authorization reads settled, which
   the drain's booking commit sets. One that ended refunded or at no charge
   is dropped.
3. A booked settle's workspace is checked on its two balances
   (typed_balance.refill_balance): available, which counts what the
   workspace's fast-path leases reserve and have not spent as spent, and
   available plus that headroom.
   - Below the threshold with the headroom added: the check charges
     (auto_refill.maybe_charge_after_settle, whose claim decides on the same
     sum). A charge a lease has decided and its auditor has not booked yet
     is inside the headroom, so the balance once it is booked is lower
     still: the charge is never early.
   - Not below the threshold with no headroom added: done. Within its
     headroom, no charge a lease decided can take the balance below this.
   - Between the two: checked again after 5 s, then less often, up to every
     60 s, until one of the two holds. The auditor's booking moves the first
     sum down, a lease's return of its headroom moves the second up.

Like today's in-process check on this surface, the work is in memory: a
restart loses settles noted and not yet checked, and the workspace's next
settle notes it again.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from trusted_router.config import Settings

log = logging.getLogger(__name__)

PASS_INTERVAL_SECONDS = 1.0
SETTING_TTL_SECONDS = 30.0
# How long an accepted settle waits between reads of its authorization. The
# drain books most within the first wait; a refill a few seconds later is as
# good as one at once.
UNBOOKED_POLL_SECONDS = (5.0, 10.0, 30.0, 60.0)
# An accepted settle not booked after this stops waiting (the settle drain
# parks an undecided leased intent for at most three hours).
UNBOOKED_GIVE_UP_SECONDS = 4 * 3600.0
# How long a workspace waits between checks that could not decide.
RECHECK_SECONDS = (5.0, 10.0, 20.0, 40.0, 60.0)
# A check whose charge answered retryable (a refill in flight, a recent
# failure, an ambiguous Stripe error) is made again this many times.
RETRYABLE_RECHECKS = 5
MAX_WORKSPACES = 20_000
MAX_UNBOOKED_PER_WORKSPACE = 2_000
# Spanner reads one pass may make, each a point read by key; the rest wait
# for the next pass.
READS_PER_PASS = 200


def settled_without_charge(authorization: Any) -> bool:
    """A settled authorization whose settle charged nothing: refunded, or
    settled at no cost (a closed lease's reap with no heartbeat is recorded
    as settled at cost 0)."""
    if not authorization.settled:
        return False
    if authorization.finalization_outcome == "refunded":
        return True
    return int(authorization.finalized_cost_microdollars or 0) == 0


@dataclass(slots=True)
class _Unbooked:
    noted_at: float
    next_poll: float
    polls: int = 0


@dataclass(slots=True)
class _Followed:
    unbooked: dict[str, _Unbooked] = field(default_factory=dict)
    # The latest booked settle not yet checked: the check's idempotency key.
    booked: str | None = None
    booked_noted_at: float = 0.0
    due: float = 0.0
    rechecks: int = 0


@dataclass(frozen=True)
class _Setting:
    enabled: bool
    read_at: float


@dataclass
class PassResult:
    reads: int = 0
    checks: int = 0
    charges: int = 0
    rechecks: int = 0
    dropped: int = 0
    errors: int = 0


_UNREAD = object()


class RefillFollowUps:
    """The settles noted and not yet checked, per workspace, in memory."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._work: dict[str, _Followed] = {}
        # Settles the settle drain booked, by authorization: the pass reads
        # each one's workspace before following it.
        self._unplaced: dict[str, float] = {}
        self._settings: dict[str, _Setting] = {}
        self._overflow = 0
        self._overflow_told = 0
        self.enabled = False

    def enable(self) -> None:
        """Turned on where the pass runs: the surfaces that own payments."""
        self.enabled = True

    def note(self, workspace_id: str | None, authorization_id: str | None, *, booked: bool) -> None:
        """A customer's successful credit settle. booked: its charge is on
        the credit rows, or decided by its lease, whose auditor books it.
        Otherwise it is accepted, and the settle drain books it later."""
        if not self.enabled or not workspace_id or not authorization_id:
            return
        now = self._clock()
        with self._lock:
            followed = self._work.get(workspace_id)
            if followed is None:
                if len(self._work) >= MAX_WORKSPACES:
                    self._overflow += 1
                    return
                followed = self._work[workspace_id] = _Followed()
            if booked:
                followed.unbooked.pop(authorization_id, None)
                followed.booked = authorization_id
                followed.booked_noted_at = now
                followed.due = now
                followed.rechecks = 0
            elif authorization_id not in followed.unbooked:
                if len(followed.unbooked) >= MAX_UNBOOKED_PER_WORKSPACE:
                    # The oldest goes; a later settle's check comes after
                    # its booking all the same, in the usual case.
                    followed.unbooked.pop(next(iter(followed.unbooked)))
                    self._overflow += 1
                followed.unbooked[authorization_id] = _Unbooked(now, now + UNBOOKED_POLL_SECONDS[0])

    def note_booked(self, authorization_id: str | None) -> None:
        """A credit settle the settle drain just booked, whose workspace
        the drain's row does not carry."""
        if not self.enabled or not authorization_id:
            return
        with self._lock:
            if authorization_id in self._unplaced:
                return
            if len(self._unplaced) >= MAX_WORKSPACES:
                self._overflow += 1
                return
            self._unplaced[authorization_id] = self._clock()

    def setting_changed(self, workspace_id: str) -> None:
        """This process saved the workspace's auto-refill settings."""
        with self._lock:
            self._settings.pop(workspace_id, None)

    def pending(self) -> int:
        with self._lock:
            followed = sum(len(f.unbooked) + (f.booked is not None) for f in self._work.values())
            return followed + len(self._unplaced)

    def run_pass(self, settings: Settings) -> PassResult:
        result = PassResult()
        now = self._clock()
        self._place(result)
        with self._lock:
            order = list(self._work)
        for workspace_id in order:
            if result.reads >= READS_PER_PASS:
                break
            try:
                self._follow(workspace_id, now, settings, result)
            except Exception as exc:  # noqa: BLE001 - one workspace never stops the pass
                result.errors += 1
                log.warning("auto_refill.follow_up_failed workspace=%s error=%s", workspace_id, type(exc).__name__)
            with self._lock:
                # Round robin: a workspace served goes to the back, so a
                # pass that runs out of reads serves the others next.
                followed = self._work.pop(workspace_id, None)
                if followed is not None and (followed.unbooked or followed.booked is not None):
                    self._work[workspace_id] = followed
        with self._lock:
            for workspace_id in [w for w, s in self._settings.items() if now - s.read_at >= SETTING_TTL_SECONDS]:
                del self._settings[workspace_id]
            if self._overflow > self._overflow_told:
                log.warning("auto_refill.follow_up_overflow dropped=%d", self._overflow - self._overflow_told)
                self._overflow_told = self._overflow
        return result

    def _place(self, result: PassResult) -> None:
        from trusted_router.storage import STORE

        with self._lock:
            unplaced = list(self._unplaced.items())
        for authorization_id, noted_at in unplaced:
            if result.reads >= READS_PER_PASS:
                return
            result.reads += 1
            try:
                authorization = STORE.get_gateway_authorization(authorization_id)
            except Exception as exc:  # noqa: BLE001 - read again next pass
                result.errors += 1
                log.warning(
                    "auto_refill.follow_up_authorization_unread authorization_id=%s error=%s",
                    authorization_id, type(exc).__name__,
                )
                continue
            with self._lock:
                self._unplaced.pop(authorization_id, None)
                if authorization is None or not authorization.settled or settled_without_charge(authorization):
                    result.dropped += 1
                    continue
                followed = self._work.get(authorization.workspace_id)
                if followed is None:
                    if len(self._work) >= MAX_WORKSPACES:
                        self._overflow += 1
                        continue
                    followed = self._work[authorization.workspace_id] = _Followed()
                if followed.booked is None or noted_at >= followed.booked_noted_at:
                    followed.booked = authorization_id
                    followed.booked_noted_at = noted_at
                followed.due = noted_at
                followed.rechecks = 0

    def _follow(self, workspace_id: str, now: float, settings: Settings, result: PassResult) -> None:
        setting = self._setting(workspace_id, now, result)
        if setting is None:
            return
        if not setting.enabled:
            self._drop_noted_before(workspace_id, setting.read_at, result)
            return
        self._poll_unbooked(workspace_id, now, result)
        self._check_booked(workspace_id, now, settings, result)

    def _setting(self, workspace_id: str, now: float, result: PassResult) -> _Setting | None:
        with self._lock:
            cached = self._settings.get(workspace_id)
        if cached is not None and now - cached.read_at < SETTING_TTL_SECONDS:
            return cached
        from trusted_router.storage import STORE

        result.reads += 1
        try:
            account = STORE.get_credit_account(workspace_id)
        except Exception as exc:  # noqa: BLE001 - read again next pass
            result.errors += 1
            log.warning("auto_refill.follow_up_setting_unread workspace=%s error=%s", workspace_id, type(exc).__name__)
            return None
        # read_at is the pass's start, before the read: a settle noted
        # after it waits for the next read.
        setting = _Setting(enabled=_wants_refill(account), read_at=now)
        with self._lock:
            self._settings[workspace_id] = setting
        return setting

    def _drop_noted_before(self, workspace_id: str, read_at: float, result: PassResult) -> None:
        with self._lock:
            followed = self._work.get(workspace_id)
            if followed is None:
                return
            for authorization_id in [a for a, u in followed.unbooked.items() if u.noted_at <= read_at]:
                del followed.unbooked[authorization_id]
                result.dropped += 1
            if followed.booked is not None and followed.booked_noted_at <= read_at:
                followed.booked = None
                result.dropped += 1

    def _poll_unbooked(self, workspace_id: str, now: float, result: PassResult) -> None:
        from trusted_router.storage import STORE

        with self._lock:
            followed = self._work.get(workspace_id)
            due = [(a, u) for a, u in followed.unbooked.items() if u.next_poll <= now] if followed else []
        for authorization_id, entry in due:
            if result.reads >= READS_PER_PASS:
                return
            result.reads += 1
            authorization: Any
            try:
                authorization = STORE.get_gateway_authorization(authorization_id)
            except Exception as exc:  # noqa: BLE001 - read again later
                result.errors += 1
                log.warning(
                    "auto_refill.follow_up_authorization_unread authorization_id=%s error=%s",
                    authorization_id, type(exc).__name__,
                )
                authorization = _UNREAD
            with self._lock:
                followed = self._work.get(workspace_id)
                if followed is None or followed.unbooked.get(authorization_id) is not entry:
                    continue
                if authorization is _UNREAD or (authorization is not None and not authorization.settled):
                    if now - entry.noted_at >= UNBOOKED_GIVE_UP_SECONDS:
                        del followed.unbooked[authorization_id]
                        result.dropped += 1
                        log.warning("auto_refill.follow_up_gave_up authorization_id=%s", authorization_id)
                        continue
                    entry.polls += 1
                    entry.next_poll = now + UNBOOKED_POLL_SECONDS[min(entry.polls, len(UNBOOKED_POLL_SECONDS) - 1)]
                    continue
                del followed.unbooked[authorization_id]
                if authorization is None or settled_without_charge(authorization):
                    result.dropped += 1
                    continue
                if followed.booked is None or entry.noted_at >= followed.booked_noted_at:
                    followed.booked = authorization_id
                    followed.booked_noted_at = entry.noted_at
                followed.due = now
                followed.rechecks = 0

    def _check_booked(self, workspace_id: str, now: float, settings: Settings, result: PassResult) -> None:
        from trusted_router.services.auto_refill import (
            maybe_charge_after_settle,
            settlement_auto_refill_idempotency_key,
        )
        from trusted_router.storage import STORE
        from trusted_router.typed_balance import refill_balance

        with self._lock:
            followed = self._work.get(workspace_id)
            if followed is None or followed.booked is None or followed.due > now:
                return
            authorization_id, rechecks = followed.booked, followed.rechecks
        result.reads += 2
        result.checks += 1
        account = STORE.get_credit_account(workspace_id)
        balance = refill_balance(workspace_id, store=STORE)
        if account is None or balance is None or not _wants_refill(account):
            finished = True
        else:
            available, held = balance
            threshold = account.auto_refill_threshold_microdollars
            if available + held < threshold:
                result.charges += 1
                outcome = maybe_charge_after_settle(
                    workspace_id,
                    settings=settings,
                    idempotency_key=settlement_auto_refill_idempotency_key(authorization_id),
                )
                log.info(
                    "auto_refill.follow_up_checked authorization_id=%s reason=%s",
                    authorization_id, outcome.reason,
                )
                finished = not outcome.retryable or rechecks >= RETRYABLE_RECHECKS
            else:
                finished = available >= threshold
        with self._lock:
            followed = self._work.get(workspace_id)
            if followed is None or followed.booked != authorization_id:
                # A settle booked since takes its place and is checked next.
                return
            if finished:
                followed.booked = None
                return
            followed.rechecks += 1
            followed.due = now + RECHECK_SECONDS[min(rechecks, len(RECHECK_SECONDS) - 1)]
            result.rechecks += 1


def _wants_refill(account: Any) -> bool:
    return bool(account is not None and account.auto_refill_enabled and account.auto_refill_amount_microdollars > 0)


FOLLOW_UPS = RefillFollowUps()
