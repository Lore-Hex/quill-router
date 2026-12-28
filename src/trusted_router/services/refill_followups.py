"""Auto-refill checks for settles booked after their answer.

Today's settle checks the workspace's auto-refill once its charge is booked,
right after the answer (routes/internal/gateway._schedule_auto_refill). Two
kinds of settle are booked later, so they never made the check:

- a leased settle (the fast path's older wire): the lease's owner decides
  the charge, and the lease's auditor books it on the credit rows later; or
  the settle is left to the settle drain, undecided;
- an async-v1 settle: accepted, then booked by the settle drain, a worker
  with no payment credential.

The settle path notes such a settle here (RefillFollowUps.note), which costs
the answer nothing: no read and no write. A pass every second, in the
process that owns payments, waits for evidence that the settle's charge is
booked, then checks the workspace once:

1. Evidence. The pass reads the settle's authorization by key. Not settled
   yet: it reads it again after 5 s, then 10, 30 and every 60, and stops
   waiting after four hours. Settled with no charge (refunded, or at cost
   0): dropped. Settled with a charge and not leased: booked, since such a
   settle books its charge in the commit that settles it. Leased (its
   fast-path envelope set): it reads settled once the lease's owner has
   decided the charge, before the auditor books it, and the owner may decide
   a charge past what the lease holds and store that shortfall later, so
   nothing on the credit rows bounds it yet. The pass then also asks the
   front door for the authorization's disposition, a read that answers
   pending until the auditor has stored the winner, in the one commit that
   also books its charge (fastpath/internal/store/commit.go): settled or
   reaped_snapshot is booked, refunded or released is dropped, and pending
   or no answer waits as above. The same evidence (booking_evidence) gates
   the internal surface's refill drain (services/auto_refill_outbox_drain).
2. The check. A workspace keeps its booked settles in the order they were
   found booked, and checks with the newest one's idempotency key
   (auto_refill.maybe_charge_after_settle, which compares the balance with
   the threshold, counting what open leases hold unspent as available, and
   claims the charge). One check answers for every booked settle before it.
   - already_attempted: that key was used before, a settle noted twice;
     only it is dropped, and the next newest is checked on the next pass.
   - Retryable (a refill in flight, a recent failure, an ambiguous Stripe
     error): all are kept and the check is made again after
     CHARGE_RETRY_SECONDS, about 68 minutes in all, past the claim's own
     waits (five minutes after a failure or a send not yet answered, thirty
     after an accepted one). reconcile_required is retryable too. Once the
     retries are spent it logs auto_refill.follow_up_retries_exhausted and
     stops; the workspace's next settle starts again.
   - Anything else: done, and every booked settle is cleared.
3. The setting. Each workspace's auto-refill setting is read at most once
   per SETTING_TTL_SECONDS. Off at a read drops the settles noted before
   that read; a settle noted after it waits for the next. Saving the setting
   here clears this process's copy at once.
4. The budget. A pass makes at most READS_PER_PASS reads, and one workspace,
   or the unplaced settles together, at most SHARE_PER_PASS of them. Each
   step's reads are reserved before it is made, at its worst case with no
   transaction retry. An aborted transaction is retried by two layers, the
   Spanner client re-running its callback and the store's wrapper
   (storage_gcp_io.run_in_transaction_with_retry, up to 8 outer attempts),
   both inside one wall-clock budget (TXN_BUDGET_SECONDS, 20 s); a retried
   claim or outcome repeats its reads within that budget, not a fixed number
   of times. A workspace's due check comes before its polls, so a backlog of
   polls never holds its check back; with none due, a settle its polls find
   booked is checked after them. One check a workspace a pass. A settle
   polled and still waiting goes to the back of its workspace's settles, so
   the next pass polls the ones not yet read first. A step past the
   workspace's share ends its turn; one past the pass's reads ends the pass.
   A workspace that finished a settle's step (a poll's verdict or a check)
   goes to the back, and one that finished none stays in front, so the next
   pass gives it its reads first: a poll that read the authorization and
   could not afford the disposition finished nothing, and is made first
   again. Reading the setting is not such a step, so a setting read again
   each pass (its 30 s copy aged) never sends an unfinished poll back.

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
# How long a settle waits between reads of its evidence. The drain and the
# lease's auditor book most within the first wait; a refill a few seconds
# later is as good as one at once.
UNBOOKED_POLL_SECONDS = (5.0, 10.0, 30.0, 60.0)
# A settle with no evidence after this stops waiting. An undecided leased
# intent in the settle drain stays pending past three hours without spending
# attempts, so this in-memory follow-up gives up if booking takes longer.
UNBOOKED_GIVE_UP_SECONDS = 4 * 3600.0
# How long a workspace waits before checking again after its charge answered
# retryable, one wait per retry: about 68 minutes in all.
CHARGE_RETRY_SECONDS = (30.0, 60.0, 120.0, 300.0, 600.0, 1200.0, 1800.0)
MAX_WORKSPACES = 20_000
MAX_UNBOOKED_PER_WORKSPACE = 2_000
MAX_BOOKED_PER_WORKSPACE = 2_000
# The reads one pass may make; the rest wait for the next pass.
READS_PER_PASS = 200
# The most of them one workspace, or the unplaced settles together, may
# spend in a pass.
SHARE_PER_PASS = 50
# What each step reads at its worst, with no transaction retry, reserved
# before it is made.
# The authorization: its typed row by key (1), then the legacy entity when
# the typed row is missing (1).
AUTHORIZATION_READS = 2
# A leased authorization's disposition: the front doors' membership when
# this process's 30 s copy of it has aged (1); then up to DOORS_PER_CALL (2)
# front doors, each reading the lease by its ID, its winners and, while
# pending, its records (3 each).
DISPOSITION_READS = 7
SETTING_READS = 1  # the credit account
# auto_refill.maybe_charge_after_settle at its most: the credit account (1);
# refill_balance's snapshot, the account, the leases and the credit rows (3);
# the workspace, for closure (1) and for the charge's metadata (1); the
# claim's transaction, the account, the claim, the key's trigger, the leases
# and the credit rows (5); and the outcome's, the account and the claim (2).
# None of them falls back to a second read. An aborted transaction is
# retried by the Spanner client, which re-runs its callback, and by the
# store's wrapper (storage_gcp_io.run_in_transaction_with_retry, up to 8 outer
# attempts), both within TXN_BUDGET_SECONDS (20 s): a retried claim or outcome
# repeats its reads past this count, as often as that budget allows.
CHECK_READS = 13
# A leased authorization's disposition once its auditor has booked a charge.
BOOKED_OUTCOMES = frozenset({"settled", "reaped_snapshot"})


def settled_without_charge(authorization: Any) -> bool:
    """A settled authorization whose settle charged nothing: refunded, or
    settled at no cost (a closed lease's reap with no heartbeat is recorded
    as settled at cost 0)."""
    if not authorization.settled:
        return False
    if authorization.finalization_outcome == "refunded":
        return True
    return int(authorization.finalized_cost_microdollars or 0) == 0


# booking_evidence's answers.
WAIT, DROP, BOOKED, UNANSWERED = "wait", "drop", "booked", "unanswered"


def booking_evidence(
    authorization: Any, settings: Settings, *, before_disposition: Callable[[], None] | None = None,
) -> str:
    """Whether a settle's charge is booked on the credit rows, so an
    auto-refill check after it sees the balance the charge left: BOOKED,
    DROP (there is none to make here: it ended with no charge, or it is marked,
    and its lease's auditor asks for its check), WAIT (not yet), or UNANSWERED (a
    leased one whose disposition no front door answered, which waits too).

    A settle that is not leased books its charge in the commit that settles
    it. A leased one reads settled once the lease's owner has decided the
    charge, which its auditor books later, so its disposition is read: the
    front door answers pending until the auditor has stored the winner, in
    the commit that also books its charge. `before_disposition` runs before
    that read (the pass reserves its reads there)."""
    return booked_outcome(authorization, settings, before_disposition=before_disposition)[0]


def booked_outcome(
    authorization: Any, settings: Settings, *, before_disposition: Callable[[], None] | None = None,
) -> tuple[str, str]:
    """booking_evidence's answer, and with BOOKED what was booked: the
    authorization's finalization outcome, or for a leased one its
    disposition's (settled, or reaped_snapshot for a reap that charged its
    stream's snapshot); "" otherwise.

    DROP for a marked one, whatever the settings say now: its lease's auditor asks
    for what follows its settle (services/settle_followup_drain.py), under a key of
    its own, and a second check here could pay a second time."""
    if authorization.lease_mark is not None:
        return DROP, ""
    if not authorization.settled:
        return WAIT, ""
    if settled_without_charge(authorization):
        return DROP, ""
    envelope = authorization.fastpath_envelope
    if envelope is None:
        return BOOKED, str(authorization.finalization_outcome or "")
    if before_disposition is not None:
        before_disposition()
    from trusted_router.routes.internal.gateway import _fastpath_front_door
    from trusted_router.services import fastpath_frontdoor as frontdoor
    from trusted_router.services.fastpath_settle import row_of

    client = _fastpath_front_door(settings)
    try:
        if client is None:
            raise frontdoor.FrontDoorUnavailable("no front door")
        answer = client.disposition(envelope=str(envelope), row=row_of(authorization, every=client.names_every_row))
    except frontdoor.FrontDoorUnavailable as exc:
        log.warning("auto_refill.disposition_unread authorization_id=%s why=%s", authorization.id, exc)
        return UNANSWERED, ""
    if answer.status != frontdoor.SETTLED:
        return WAIT, ""
    return (BOOKED, answer.outcome) if answer.outcome in BOOKED_OUTCOMES else (DROP, "")


@dataclass(slots=True)
class _Unbooked:
    noted_at: float
    next_poll: float
    polls: int = 0


@dataclass(slots=True)
class _Followed:
    unbooked: dict[str, _Unbooked] = field(default_factory=dict)
    # Settles found booked and not yet checked, by when each was noted,
    # oldest found first: the check's key is the last one's.
    booked: dict[str, float] = field(default_factory=dict)
    # A check its charge asked to make again: when, and how many so far.
    retry_at: float | None = None
    retries: int = 0


@dataclass(frozen=True)
class _Setting:
    enabled: bool
    read_at: float


@dataclass
class PassResult:
    # Named apart from other "reads" attributes: the key-limit writer scan
    # (tests/key_limit_writers.py) resolves an attribute by its name across
    # modules.
    reads_used: int = 0
    checks: int = 0
    charges: int = 0
    retries: int = 0
    dropped: int = 0
    errors: int = 0


@dataclass(slots=True)
class _Share:
    """What one workspace, or the unplaced settles, spent in this pass."""

    spent: int = 0
    # A settle's step finished: a poll's verdict or a check. A setting read
    # is not one.
    finished: bool = False


class _OutOfReads(Exception):
    """A step that does not fit in the pass's reads: the pass ends."""


class _ShareSpent(Exception):
    """A step past the workspace's share of the pass: its turn ends."""


_UNREAD = object()


class RefillFollowUps:
    """The settles noted and not yet checked, per workspace, in memory."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._work: dict[str, _Followed] = {}
        # Settles the settle drain resolved whose row carries no workspace,
        # by authorization: the pass reads each one's workspace first.
        self._unplaced: dict[str, _Unbooked] = {}
        self._settings: dict[str, _Setting] = {}
        self._overflow = 0
        self._overflow_told = 0
        self.enabled = False

    def enable(self) -> None:
        """Turned on where the pass runs: the surfaces that own payments."""
        self.enabled = True

    def note(self, workspace_id: str | None, authorization_id: str | None) -> None:
        """A customer's credit settle with a charge, not known to be booked:
        the pass waits for the evidence, then checks."""
        if not self.enabled or not workspace_id or not authorization_id:
            return
        now = self._clock()
        with self._lock:
            followed = self._followed(workspace_id)
            if followed is not None:
                self._wait_for(followed, authorization_id, now, now + UNBOOKED_POLL_SECONDS[0])

    def note_unplaced(self, authorization_id: str | None) -> None:
        """A credit settle the settle drain resolved, whose workspace the
        drain's row does not carry: placed, then waits like any other."""
        if not self.enabled or not authorization_id:
            return
        with self._lock:
            if authorization_id in self._unplaced:
                return
            if len(self._unplaced) >= MAX_WORKSPACES:
                self._overflow += 1
                return
            now = self._clock()
            self._unplaced[authorization_id] = _Unbooked(now, now)

    def setting_changed(self, workspace_id: str) -> None:
        """This process saved the workspace's auto-refill settings."""
        with self._lock:
            self._settings.pop(workspace_id, None)

    def pending(self) -> int:
        with self._lock:
            followed = sum(len(f.unbooked) + len(f.booked) for f in self._work.values())
            return followed + len(self._unplaced)

    def run_pass(self, settings: Settings) -> PassResult:
        result = PassResult()
        now = self._clock()
        try:
            self._place(now, result)
            with self._lock:
                order = list(self._work.items())
            for workspace_id, followed in order:
                share = _Share()
                try:
                    self._follow(workspace_id, followed, now, settings, result, share)
                except _ShareSpent:
                    pass
                except _OutOfReads:
                    # One that finished nothing stays in front: reads spent on
                    # a poll that could not afford its disposition decided
                    # nothing, and the next pass makes that poll first.
                    if share.finished:
                        self._to_back(workspace_id, followed)
                    raise
                except Exception as exc:  # noqa: BLE001 - one workspace never stops the pass
                    result.errors += 1
                    log.warning(
                        "auto_refill.follow_up_failed workspace=%s error=%s", workspace_id, type(exc).__name__,
                    )
                self._to_back(workspace_id, followed)
        except _OutOfReads:
            pass
        with self._lock:
            for workspace_id in [w for w, s in self._settings.items() if now - s.read_at >= SETTING_TTL_SECONDS]:
                del self._settings[workspace_id]
            if self._overflow > self._overflow_told:
                log.warning("auto_refill.follow_up_overflow dropped=%d", self._overflow - self._overflow_told)
                self._overflow_told = self._overflow
        return result

    # -- with the lock held -----------------------------------------------

    def _followed(self, workspace_id: str) -> _Followed | None:
        followed = self._work.get(workspace_id)
        if followed is None:
            if len(self._work) >= MAX_WORKSPACES:
                self._overflow += 1
                return None
            followed = self._work[workspace_id] = _Followed()
        return followed

    def _wait_for(self, followed: _Followed, authorization_id: str, noted_at: float, next_poll: float) -> None:
        if authorization_id in followed.unbooked or authorization_id in followed.booked:
            return
        if len(followed.unbooked) >= MAX_UNBOOKED_PER_WORKSPACE:
            # The oldest goes; a later settle's check comes after its
            # booking all the same, in the usual case.
            del followed.unbooked[next(iter(followed.unbooked))]
            self._overflow += 1
        followed.unbooked[authorization_id] = _Unbooked(noted_at, next_poll)

    def _book(self, followed: _Followed, authorization_id: str, noted_at: float) -> None:
        if len(followed.booked) >= MAX_BOOKED_PER_WORKSPACE:
            del followed.booked[next(iter(followed.booked))]
            self._overflow += 1
        followed.booked[authorization_id] = noted_at

    def _done(self, followed: _Followed) -> None:
        followed.booked.clear()
        followed.retry_at = None
        followed.retries = 0

    def _waits_on(self, entry: _Unbooked, authorization_id: str, now: float, result: PassResult) -> bool:
        """A settle with no evidence yet: read again after its backoff, or
        given up past UNBOOKED_GIVE_UP_SECONDS (False)."""
        if now - entry.noted_at >= UNBOOKED_GIVE_UP_SECONDS:
            result.dropped += 1
            log.warning("auto_refill.follow_up_gave_up authorization_id=%s", authorization_id)
            return False
        entry.polls += 1
        entry.next_poll = now + UNBOOKED_POLL_SECONDS[min(entry.polls, len(UNBOOKED_POLL_SECONDS) - 1)]
        return True

    def _to_back(self, workspace_id: str, followed: _Followed) -> None:
        """Round robin: a workspace served goes to the back, so a pass that
        runs out of reads serves the others next."""
        with self._lock:
            del self._work[workspace_id]
            if followed.unbooked or followed.booked:
                self._work[workspace_id] = followed

    # -- the steps --------------------------------------------------------

    @staticmethod
    def _reserve(result: PassResult, share: _Share, reads: int) -> None:
        if result.reads_used + reads > READS_PER_PASS:
            raise _OutOfReads
        if share.spent + reads > SHARE_PER_PASS:
            raise _ShareSpent
        result.reads_used += reads
        share.spent += reads

    def _read_authorization(self, authorization_id: str, result: PassResult, share: _Share) -> Any:
        from trusted_router.storage import STORE

        self._reserve(result, share, AUTHORIZATION_READS)
        try:
            return STORE.get_gateway_authorization(authorization_id)
        except Exception as exc:  # noqa: BLE001 - read again later
            result.errors += 1
            log.warning(
                "auto_refill.follow_up_authorization_unread authorization_id=%s error=%s",
                authorization_id, type(exc).__name__,
            )
            return _UNREAD

    def _place(self, now: float, result: PassResult) -> None:
        """Reads each due unplaced settle's authorization, within their share
        of the pass, and places it under its workspace, where its evidence
        is read in this pass. One whose read fails waits on the same backoff
        as any other, at the back."""
        share = _Share()
        with self._lock:
            due = [(a, u) for a, u in self._unplaced.items() if u.next_poll <= now]
        for authorization_id, entry in due:
            try:
                authorization = self._read_authorization(authorization_id, result, share)
            except _ShareSpent:
                return
            with self._lock:
                del self._unplaced[authorization_id]
                if authorization is _UNREAD:
                    if self._waits_on(entry, authorization_id, now, result):
                        self._unplaced[authorization_id] = entry
                    continue
                if authorization is None:
                    result.dropped += 1
                    continue
                followed = self._followed(authorization.workspace_id)
                if followed is not None:
                    self._wait_for(followed, authorization_id, entry.noted_at, now)

    def _follow(
        self, workspace_id: str, followed: _Followed, now: float, settings: Settings, result: PassResult,
        share: _Share,
    ) -> None:
        with self._lock:
            due = [(a, u) for a, u in followed.unbooked.items() if u.next_poll <= now]
            check_due = bool(followed.booked) and (followed.retry_at is None or followed.retry_at <= now)
        if not due and not check_due:
            return
        setting = self._setting(workspace_id, now, result, share)
        if setting is None:
            return
        if not setting.enabled:
            self._drop_noted_before(followed, setting.read_at, result)
            return
        # A due check first: a backlog of polls never holds it back. One
        # check a pass: with none due before them, a settle the polls find
        # booked is checked after them, if the share still affords it.
        checked = self._check(workspace_id, followed, now, settings, result, share)
        for authorization_id, entry in due:
            self._poll(authorization_id, entry, followed, now, settings, result, share)
        if not checked:
            self._check(workspace_id, followed, now, settings, result, share)

    def _setting(self, workspace_id: str, now: float, result: PassResult, share: _Share) -> _Setting | None:
        with self._lock:
            cached = self._settings.get(workspace_id)
        if cached is not None and now - cached.read_at < SETTING_TTL_SECONDS:
            return cached
        from trusted_router.storage import STORE

        self._reserve(result, share, SETTING_READS)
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

    def _drop_noted_before(self, followed: _Followed, read_at: float, result: PassResult) -> None:
        with self._lock:
            for authorization_id in [a for a, u in followed.unbooked.items() if u.noted_at <= read_at]:
                del followed.unbooked[authorization_id]
                result.dropped += 1
            for authorization_id in [a for a, noted_at in followed.booked.items() if noted_at <= read_at]:
                del followed.booked[authorization_id]
                result.dropped += 1
            if not followed.booked:
                self._done(followed)

    def _poll(
        self,
        authorization_id: str,
        entry: _Unbooked,
        followed: _Followed,
        now: float,
        settings: Settings,
        result: PassResult,
        share: _Share,
    ) -> None:
        authorization = self._read_authorization(authorization_id, result, share)
        if authorization is None:
            verdict = DROP
        elif authorization is _UNREAD:
            verdict = WAIT
        else:
            verdict = booking_evidence(
                authorization, settings, before_disposition=lambda: self._reserve(result, share, DISPOSITION_READS),
            )
            if verdict == UNANSWERED:
                result.errors += 1
                verdict = WAIT
        share.finished = True
        with self._lock:
            if followed.unbooked.get(authorization_id) is not entry:
                # Dropped while it was read: a newer settle took its place.
                return
            del followed.unbooked[authorization_id]
            if verdict == WAIT:
                # Still waiting: to the back of the workspace's settles, so
                # the next pass polls the ones it has not read yet first.
                if self._waits_on(entry, authorization_id, now, result):
                    followed.unbooked[authorization_id] = entry
                return
            if verdict == DROP:
                result.dropped += 1
                return
            self._book(followed, authorization_id, entry.noted_at)

    def _check(
        self, workspace_id: str, followed: _Followed, now: float, settings: Settings, result: PassResult,
        share: _Share,
    ) -> bool:
        """Checks the workspace if a check is due; whether one was made."""
        from trusted_router.services.auto_refill import (
            maybe_charge_after_settle,
            settlement_auto_refill_idempotency_key,
        )

        with self._lock:
            if not followed.booked or (followed.retry_at is not None and followed.retry_at > now):
                return False
            authorization_id = next(reversed(followed.booked))
        self._reserve(result, share, CHECK_READS)
        result.checks += 1
        share.finished = True
        try:
            outcome = maybe_charge_after_settle(
                workspace_id,
                settings=settings,
                idempotency_key=settlement_auto_refill_idempotency_key(authorization_id),
            )
        except Exception as exc:  # noqa: BLE001 - made again, as a retryable answer
            result.errors += 1
            log.warning("auto_refill.follow_up_check_failed workspace=%s error=%s", workspace_id, type(exc).__name__)
            reason, retryable = "check_failed", True
        else:
            reason, retryable = outcome.reason, outcome.retryable
            result.charges += outcome.fired
            log.info("auto_refill.follow_up_checked authorization_id=%s reason=%s", authorization_id, reason)
        with self._lock:
            if reason == "already_attempted":
                # A settle noted twice: its key is spent, the others' are not.
                del followed.booked[authorization_id]
                return True
            if retryable:
                if followed.retries < len(CHARGE_RETRY_SECONDS):
                    followed.retry_at = now + CHARGE_RETRY_SECONDS[followed.retries]
                    followed.retries += 1
                    result.retries += 1
                    return True
                log.warning(
                    "auto_refill.follow_up_retries_exhausted workspace=%s authorization_id=%s",
                    workspace_id, authorization_id,
                )
            self._done(followed)
        return True


def _wants_refill(account: Any) -> bool:
    return bool(account is not None and account.auto_refill_enabled and account.auto_refill_amount_microdollars > 0)


FOLLOW_UPS = RefillFollowUps()
