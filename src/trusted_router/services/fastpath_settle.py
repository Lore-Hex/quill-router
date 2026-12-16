"""A leased authorization's terminal, as the settle route and the drain
forward it to the fast path's front door (docs/design/fast-admission-pilot.md).

The route makes the terminal durable first (today's settle-outbox intent),
then asks the front door; the drain asks again later for an intent the front
door had not decided. Both read the answer the same way: the records say
what the fast path decided, never what the route asked.
"""

from __future__ import annotations

import base64
import dataclasses
import datetime as dt
import json
import logging
import time
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass
from typing import Any

from trusted_router.services import fastpath_frontdoor as frontdoor
from trusted_router.storage_gcp_io import spanner_rpc_deadline
from trusted_router.storage_models import (
    GatewayAuthorization,
    Generation,
    authorization_is_synthetic,
)
from trusted_router.types import UsageType

logger = logging.getLogger("trusted_router.fastpath")

SETTLED_OUTCOMES = frozenset({"settled", "reaped_snapshot"})
REFUNDED_OUTCOMES = frozenset({"refunded", "released"})


@dataclass(frozen=True)
class Decision:
    """What the fast path decided for the terminal: a booking of `charge`
    (success) or none, and the generation to record, carrying that charge."""

    success: bool
    charge: int
    generation: Generation | None
    # REAPED_SNAPSHOT when a reap of the stream's snapshot won: the records
    # come from `reap_snapshot`, never the row's heartbeat fields; None for the
    # terminal's own outcome or a refund.
    outcome: str | None = None
    # The lease had closed before this terminal, and the decision is what
    # its books already said (a reap, or this terminal's earlier try), not
    # this terminal winning. Read by the counts only (services/leased_wire).
    closed: bool = False
    # True when the lease recorded an uncharged zero reap (snapshot_seq 0):
    # writers record a credit refund with zero_reap_at and no generation; a
    # settle then writes its zero-cost records through
    # typed_record_zero_reap_settle.
    zero_reap: bool = False
    # The answer's snapshot when outcome is REAPED_SNAPSHOT.
    reap_snapshot: frontdoor.ReapSnapshot | None = None


REAPED_SNAPSHOT = "reaped_snapshot"


class Undecided(Exception):
    """The front door has not decided the terminal: `recorded` (acknowledged
    durably for the lease to decide, through the drain log, the owner's own
    record acknowledged after its cutoff, or a peer path that appended),
    `failed`, `invalid`, a settle that won over a refund (the settle's own
    intent records it), a closed lease's settle answered to a refund (which
    has no settle body to record), or no front door. The caller keeps the
    intent pending and asks again later."""

    def __init__(
        self,
        message: str,
        *,
        frontdoor_failed: bool = False,
        frontdoor_recorded: bool = False,
    ) -> None:
        super().__init__(message)
        self.frontdoor_failed = frontdoor_failed
        self.frontdoor_recorded = frontdoor_recorded


def _read_reap(
    authorization_id: str,
    answer: frontdoor.Terminal | frontdoor.Disposition,
    *,
    kind: str | None = None,
    priced: int | None = None,
    closed: bool = False,
) -> Decision | None:
    """Read a reap answer from its snapshot sequence and snapshot alone.

    Returns None when the reap is undecided (no sequence, or a positive
    sequence without a snapshot, which is logged as an error once per attempt).
    Contradictory sequences, costs and snapshot charges are refused earlier by
    fastpath_frontdoor._read_answer. Never reads the row's heartbeat fields,
    which may hold an unforwarded heartbeat.
    """
    seq = answer.snapshot_seq
    if seq is None:
        return None
    if seq == 0:
        return Decision(
            success=False,
            charge=0,
            generation=None,
            closed=closed,
            zero_reap=True,
        )
    snapshot = answer.snapshot
    if snapshot is None:
        logger.error(
            "fastpath leased reap without a snapshot authorization_id=%s snapshot_seq=%d",
            authorization_id,
            seq,
        )
        return None
    snapshot_charge = int(snapshot.charge)
    if kind is not None and priced is not None:
        logger.warning(
            "fastpath pilot terminal after a reap authorization_id=%s kind=%s cost=%d priced=%d",
            authorization_id,
            kind,
            snapshot_charge,
            priced,
        )
    return Decision(
        success=True,
        charge=snapshot_charge,
        generation=None,
        outcome=REAPED_SNAPSHOT,
        reap_snapshot=snapshot,
    )


def charge_for(*, success: bool, actual_cost: int, selected_usage_type: UsageType | str) -> int:
    """What the lease is told: the credit charge, or nothing for a BYOK
    terminal, which books no credit usage on today's path either."""
    credit = UsageType.coerce(selected_usage_type) == UsageType.CREDITS
    return int(actual_cost) if success and credit else 0


def boot_binding(boot_kid: str | None, *, authorization_id: str) -> str:
    """The authorizing boot as the auditor reads it, under "boot", from a
    settle's full record or a refund's money fields."""
    if not boot_kid:
        logger.error("fastpath pilot terminal without a boot binding authorization_id=%s", authorization_id)
    return base64.b64encode((boot_kid or "").encode("utf-8")).decode("ascii")


def full_record(authorization: GatewayAuthorization, *, generation: Generation | None, charge: int) -> bytes:
    """The full record the front door publishes for the auditor's pending
    work: the boot binding under "boot", as the pending worker reads it."""
    return json.dumps(
        {
            "boot": boot_binding(authorization.stage_d_boot_kid, authorization_id=authorization.id),
            "kind": "settle",
            "authorization_id": authorization.id,
            "workspace_id": authorization.workspace_id,
            "generation_id": generation.id if generation is not None else None,
            "model": authorization.model_id,
            "charge": charge,
            "estimate": int(authorization.estimated_microdollars),
        },
        separators=(",", ":"),
    ).encode("utf-8")


def forward_terminal(
    client: frontdoor.FrontDoorClient | None,
    authorization: GatewayAuthorization,
    *,
    success: bool,
    charge: int,
    generation: Generation | None,
) -> Decision:
    """The terminal sent to the front door and its answer read as a decision.
    Raises Undecided when the fast path has not decided it."""
    if client is None:
        raise Undecided("no front door")
    envelope = str(authorization.fastpath_envelope)
    kind = "settle" if success else "refund"
    money = {"charge": charge, "estimate": int(authorization.estimated_microdollars)}
    try:
        if success:
            terminal = client.settle(
                envelope=envelope, charge=charge, full=full_record(authorization, generation=generation, charge=charge),
                money=money,
            )
        else:
            # The drain log may have nothing else to read the boot from.
            boot = boot_binding(authorization.stage_d_boot_kid, authorization_id=authorization.id)
            terminal = client.refund(envelope=envelope, money={**money, "boot": boot})
    except frontdoor.FrontDoorUnavailable as exc:
        raise Undecided(f"{kind}: no front door answered") from exc
    logger.info(
        "fastpath pilot terminal %s authorization_id=%s kind=%s won=%s charge=%d outcome=%s",
        terminal.status,
        authorization.id,
        kind,
        terminal.kind,
        terminal.charge,
        terminal.outcome,
    )
    closed = False
    if terminal.status == frontdoor.WON:
        if terminal.kind == "reap":
            decision = _read_reap(
                authorization.id,
                terminal,
                kind=kind,
                priced=charge,
                closed=False,
            )
            if decision is None:
                raise Undecided(f"{kind}: reap undecided")
            return decision
        if terminal.kind in {"refund", "release"} and kind != terminal.kind:
            # The lease ended the hold uncharged before this terminal: a
            # refund, or a release, which no intent of Python's would ever
            # record. So this terminal records it, whichever it is.
            logger.warning(
                "fastpath pilot terminal after an uncharged end authorization_id=%s kind=%s won=%s priced=%d",
                authorization.id,
                kind,
                terminal.kind,
                charge,
            )
            return Decision(success=False, charge=0, generation=None)
        if terminal.kind != kind:
            # A settle won over this refund: its own intent writes the records.
            raise Undecided(f"{kind}: lost to {terminal.kind}")
        booked_success, booked = success, int(terminal.charge)
        if booked != charge:
            logger.warning(
                "fastpath pilot winner's charge differs authorization_id=%s won=%d priced=%d",
                authorization.id,
                booked,
                charge,
            )
    elif terminal.status == frontdoor.SETTLED:
        if terminal.outcome == REAPED_SNAPSHOT:
            decision = _read_reap(
                authorization.id,
                terminal,
                kind=kind,
                priced=charge,
                closed=True,
            )
            if decision is None:
                raise Undecided(f"{kind}: closed lease reap undecided")
            if decision.zero_reap:
                logger.warning(
                    "fastpath pilot terminal after the lease closed authorization_id=%s outcome=%s cost=%d priced=%d",
                    authorization.id,
                    terminal.outcome,
                    0,
                    charge,
                )
            return decision
        if terminal.outcome in SETTLED_OUTCOMES and terminal.cost_known:
            if not success:
                raise Undecided(f"{kind}: answered with a booking")
            booked_success, booked = True, int(terminal.cost)
        elif terminal.outcome in REFUNDED_OUTCOMES:
            booked_success, booked = False, 0
        else:
            raise Undecided(f"{kind}: closed lease with no outcome")
        closed = True
        logger.warning(
            "fastpath pilot terminal after the lease closed authorization_id=%s outcome=%s cost=%d priced=%d",
            authorization.id,
            terminal.outcome,
            booked,
            charge,
        )
    else:
        raise Undecided(
            f"{kind}: {terminal.status}",
            frontdoor_failed=terminal.status == frontdoor.FAILED,
            frontdoor_recorded=terminal.status == frontdoor.RECORDED,
        )
    recorded = generation if booked_success else None
    if recorded is not None and recorded.total_cost_microdollars != booked:
        recorded = dataclasses.replace(recorded, total_cost_microdollars=booked)
    return Decision(success=booked_success, charge=booked, generation=recorded, closed=closed)


# What reconcile_reaped did with a leased row the reaper found expired. A
# refund of our own synthetic monitor's counts apart, as the reaper's own do.
RECONCILED_REAP = "reaped_snapshot"
RECONCILED_REFUND = "refunded"
RECONCILED_REFUND_SYNTHETIC = "refunded_synthetic"
RECONCILED_SETTLED_WITHOUT_INTENT = "settled_without_intent"
RECONCILED_PENDING = "pending"
RECONCILED_SKIPPED = "skipped"
# Not reached within the pass's time, or cut off by it: left unsettled, its
# expiry five minutes on from the reaper's renewal, so a pass after that finds
# it again.
RECONCILED_DEFERRED = "deferred"

# Past the hold's end of life by this much, a disposition still pending is
# told. A hold the owner never logged writes nothing to the settle log
# (started_at is this control plane's own commit and shows nothing about
# whether the lease ever learned of the hold), so when an owner stops without
# listing its holds (a crash, a revocation, a workspace turned off) the auditor
# closes the draining lease only at the lease's expiry plus a hold's maximum
# life (2 h 20 min) plus its grace (fastpath/internal/auditor/runtime.go
# closeAt), up to about 2 h 22 min past the hold's end of life. Every leased
# row is told only past that, and the margin.
LEASED_REAP_OVERDUE = dt.timedelta(hours=2, minutes=40)


def _end_of_life(authorization: GatewayAuthorization) -> dt.datetime | None:
    value = authorization.fastpath_end_of_life
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def reconcile_reaped(
    client: frontdoor.FrontDoorClient | None,
    store: Any,
    authorization_id: str,
    *,
    now: dt.datetime,
    grace_seconds: int,
    has_intent: Callable[[str], bool] | None = None,
    push_expiry: bool = True,
) -> str:
    """A leased row the reaper found expired (docs/design/fast-admission-
    streams.md section 6.4): its hold is the lease's, which ends it, so
    Python never decides it and never sends a refund for it (in a draining lease a refund could come
    before the auditor's reap in the drain log and charge nothing). It reads
    the lease's disposition by the envelope and writes the records the lease
    decided, booking nothing, and starts the rows' retention:

    - reaped_snapshot: read through _read_reap from snapshot_seq and snapshot
      alone (sequence 0 records a marked credit refund, positive sequence with
      a snapshot records from that snapshot, and anything else stays pending);
    - refunded or released: refunded;
    - settled: a settle the lease booked with no Python intent left to
      write it (the reaper's scan passes over a row with a pending intent),
      told as fastpath.settled_without_intent and left;
    - anything else, a front door that does not answer, answers an error, or
      does not serve the read: pending, never refunded. The row's expiry is
      pushed out by the grace (unless `push_expiry` is false: the reaper's
      own pass already pushed it), so the next pass asks again, and a
      pending disposition past the hold's end of life plus LEASED_REAP_OVERDUE
      is told as fastpath.leased_reap_overdue.
    """
    authorization = store.get_gateway_authorization(authorization_id)
    if authorization is None or authorization.settled or authorization.fastpath_envelope is None:
        return RECONCILED_SKIPPED

    def push() -> None:
        if push_expiry:
            _push_expiry(store, authorization, now=now, grace_seconds=grace_seconds)
    answer: frontdoor.Disposition | None = None
    if client is not None:
        try:
            answer = client.disposition(envelope=str(authorization.fastpath_envelope))
        except frontdoor.FrontDoorUnavailable as exc:
            logger.warning("fastpath leased reap disposition unanswered authorization_id=%s why=%s", authorization.id, exc)
    if answer is not None and answer.status == frontdoor.SETTLED:
        if answer.outcome == REAPED_SNAPSHOT:
            decision = _read_reap(authorization.id, answer)
            if decision is not None:
                finalized = store.typed_finalize_leased_result(
                    authorization.id,
                    success=decision.success,
                    actual_microdollars=decision.charge,
                    selected_usage_type=UsageType.CREDITS,
                    generation=None,
                    authorization_snapshot=authorization,
                    outcome=decision.outcome,
                    zero_reap=decision.zero_reap,
                    reap_snapshot=decision.reap_snapshot,
                    start_retention=True,
                )
                if finalized is None:
                    return RECONCILED_SKIPPED
                if decision.zero_reap:
                    return (
                        RECONCILED_REFUND_SYNTHETIC
                        if authorization_is_synthetic(authorization)
                        else RECONCILED_REFUND
                    )
                logger.info(
                    "fastpath leased reap recorded authorization_id=%s cost=%d",
                    authorization.id,
                    decision.charge,
                )
                return RECONCILED_REAP
            if answer.snapshot_seq is None:
                logger.warning(
                    "fastpath leased reap disposition not recordable authorization_id=%s outcome=%s cost_known=%s",
                    authorization.id,
                    answer.outcome,
                    answer.cost_known,
                )
        elif answer.outcome in REFUNDED_OUTCOMES:
            finalized = store.typed_finalize_leased_result(
                authorization.id,
                success=False,
                actual_microdollars=0,
                selected_usage_type=UsageType.CREDITS,
                generation=None,
                authorization_snapshot=authorization,
                start_retention=True,
            )
            if finalized is None:
                return RECONCILED_SKIPPED
            return RECONCILED_REFUND_SYNTHETIC if authorization_is_synthetic(authorization) else RECONCILED_REFUND
        elif answer.outcome == "settled":
            # The intent first, then the row: the settle's intent is written
            # before it asks the lease, and resolved in the commit that
            # writes its records, so an intent gone by the first read is a
            # commit the second read sees.
            if _intent_pending(has_intent, authorization.id):
                # The settle's own intent writes its records: a reaper pass
                # with the outbox guard off scans past it. Asked again later.
                logger.info("fastpath leased reap settled, its intent pending authorization_id=%s", authorization.id)
                push()
                return RECONCILED_PENDING
            settled_now = _settled_now(store, authorization.id)
            if settled_now is True:
                # The settle's own commit landed while the lease was asked:
                # its intent is done and its records are written.
                return RECONCILED_SKIPPED
            if settled_now is None:
                # Not known: asked again later, never told.
                push()
                return RECONCILED_PENDING
            logger.error(
                "fastpath.settled_without_intent authorization_id=%s cost=%d cost_known=%s",
                authorization.id,
                int(answer.cost),
                answer.cost_known,
            )
            push()
            return RECONCILED_SETTLED_WITHOUT_INTENT
        else:
            # An outcome this router does not know: asked again later, never refunded.
            logger.warning(
                "fastpath leased reap disposition not recordable authorization_id=%s outcome=%s cost_known=%s",
                authorization.id,
                answer.outcome,
                answer.cost_known,
            )
    if answer is not None and answer.status == frontdoor.INVALID:
        logger.error("fastpath leased reap envelope refused authorization_id=%s", authorization.id)
    push()
    end = _end_of_life(authorization)
    if end is not None and now > end + LEASED_REAP_OVERDUE:
        logger.error(
            "fastpath.leased_reap_overdue authorization_id=%s end_of_life=%s status=%s",
            authorization.id,
            authorization.fastpath_end_of_life,
            answer.status if answer is not None else "unanswered",
        )
    return RECONCILED_PENDING


def _settled_now(store: Any, authorization_id: str) -> bool | None:
    """Whether the authorization is settled now, by a strong read; None when
    the read fails."""
    try:
        current = store.get_gateway_authorization(authorization_id)
    except Exception:  # noqa: BLE001 - the caller decides what not knowing means
        logger.warning("fastpath leased reap re-read failed authorization_id=%s", authorization_id)
        return None
    return current is not None and bool(current.settled)


def _intent_pending(has_intent: Callable[[str], bool] | None, authorization_id: str) -> bool:
    """Whether the authorization has a settle-outbox intent that freezes its
    hold. A read that fails counts as pending: the line pages a person, and
    an intent that may be there is not a settle without one."""
    if has_intent is None:
        return False
    try:
        return bool(has_intent(authorization_id))
    except Exception:  # noqa: BLE001 - a failed read must not page, nor end the pass
        logger.warning("fastpath leased reap intent read failed authorization_id=%s", authorization_id)
        return True


def _push_expiry(store: Any, authorization: GatewayAuthorization, *, now: dt.datetime, grace_seconds: int) -> None:
    """The row's reservation expires again a grace from now, so the reaper's
    next pass asks the lease again and its scan is not filled by one row."""
    reservation_id = authorization.credit_reservation_id
    if reservation_id:
        store.extend_reservation_expiry(str(reservation_id), now + dt.timedelta(seconds=int(grace_seconds)))


def reconcile_each(
    client: frontdoor.FrontDoorClient | None,
    store: Any,
    authorization_ids: tuple[str, ...] | list[str],
    *,
    now: dt.datetime,
    grace_seconds: int,
    has_intent: Callable[[str], bool] | None = None,
    deadline: float | None = None,
    finish_by: float | None = None,
    clock: Callable[[], float] = time.monotonic,
    push_expiry: bool = True,
) -> dict[str, str]:
    """reconcile_reaped for each of a reaper pass's leased rows, in the order
    given, one's failure that one's error alone: each one's outcome. None is
    started past `deadline` (of `clock`): those are deferred to the next
    pass. Every Spanner call of a row, its re-reads included, ends by
    `finish_by`, and a row cut off by it is deferred too: nothing it did is
    partial, since each write is one transaction, and the row stays
    unsettled for a later pass. Its front-door call has its own timeout.
    `push_expiry` false leaves each row's expiry as the reaper's pass left
    it, already pushed out (storage_gcp_authorize.LEASED_RESCAN_SECONDS)."""
    outcomes: dict[str, str] = {}
    for authorization_id in authorization_ids:
        if deadline is not None and clock() >= deadline:
            outcomes[authorization_id] = RECONCILED_DEFERRED
            continue
        remaining = None if finish_by is None else finish_by - clock()
        scope = nullcontext() if remaining is None else spanner_rpc_deadline(time.monotonic() + remaining)
        try:
            with scope:
                outcomes[authorization_id] = _reconcile_one(
                    client, store, authorization_id, now=now, grace_seconds=grace_seconds, has_intent=has_intent,
                    spent=lambda: finish_by is not None and clock() >= finish_by, push_expiry=push_expiry,
                )
        except Exception:  # noqa: BLE001 - one row's failure must not end the pass
            # Only entering a scope already spent gets here (its first check
            # raises DeadlineExceeded): _reconcile_one answers for its own.
            outcomes[authorization_id] = RECONCILED_DEFERRED
    return outcomes


def _reconcile_one(
    client: frontdoor.FrontDoorClient | None,
    store: Any,
    authorization_id: str,
    *,
    now: dt.datetime,
    grace_seconds: int,
    has_intent: Callable[[str], bool] | None,
    spent: Callable[[], bool],
    push_expiry: bool = True,
) -> str:
    """One row's reconcile, whose failure is its outcome, never raised."""
    try:
        return reconcile_reaped(
            client, store, authorization_id, now=now, grace_seconds=grace_seconds, has_intent=has_intent,
            push_expiry=push_expiry,
        )
    except Exception:  # noqa: BLE001 - one row's failure must not end the pass
        if spent():
            logger.warning("fastpath leased reap reconcile cut off authorization_id=%s", authorization_id)
            return RECONCILED_DEFERRED
        if _settled_now(store, authorization_id) is True:
            # Another writer's commit won the row (the records commit
            # refuses a settled one): nothing was written here.
            logger.info("fastpath leased reap reconcile lost to a settle authorization_id=%s", authorization_id)
            return RECONCILED_SKIPPED
        logger.exception("fastpath leased reap reconcile failed authorization_id=%s", authorization_id)
        return "error"
