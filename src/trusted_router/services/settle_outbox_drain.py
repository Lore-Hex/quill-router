from __future__ import annotations

import datetime as dt
import json
import logging
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from itertools import chain
from typing import Any, cast

from trusted_router.config import Settings
from trusted_router.services.settle_outbox_apply import (
    _ACTIVITY_PARK_NOTE,
    ApplyOutcome,
    InvalidRowOutcome,
    LeasedUndecidedExpiredOutcome,
    _row_age_seconds,
    apply_frozen_settle,
)
from trusted_router.services.settle_outbox_audit import row_ref as _row_ref
from trusted_router.storage import STORE
from trusted_router.storage_errors import is_deterministic_store_error
from trusted_router.storage_gcp_authorize import ReapPassResult
from trusted_router.storage_gcp_request_records import AuthorizationDataError
from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox, frozen_intent_inputs
from trusted_router.storage_models import SettleOutboxRow, generation_id_for_authorization
from trusted_router.synthetic.alerts import ops_alert
from trusted_router.types import UsageType

logger = logging.getLogger(__name__)


def _audit_log(level: int, message: str, *args: Any) -> None:
    # A successful claim must still be yielded if a handler/filter fails.
    try:
        logger.log(level, message, *args)
    except Exception:
        return  # Logging the logging failure would recurse.


# Six hours is long enough to ride out a real analytics outage on 60-second
# parks, but short enough that a permanently broken row cannot churn the drain
# forever before an operator takes over.
_ACTIVITY_REPAIR_MAX_AGE_SECONDS = 6 * 60 * 60
_REAP_BURST_ALERT_THRESHOLD = 20
# The counter of holds the reaper gave back at their expiry with nothing
# booked: no settle and no refund came from the gateway for two hours. Those
# tagged as our synthetic monitor's go under the second name, which no policy
# reads. infra/hold_release_alerts.tf reads these names, and a test holds the
# places they are written equal.
_RELEASED_EXPIRED_METRIC = "gateway_hold_released_expired_total"
_RELEASED_EXPIRED_SYNTHETIC_METRIC = "gateway_hold_released_expired_synthetic_total"

# Wall-clock budget for the row loop, below the 300s Cloud Run / Cloud
# Scheduler request deadline so a slow batch returns a partial result instead
# of a 504 that hides which rows were resolved. Rows not reached are reported
# as ``deferred`` and stay leased until the lease lapses.
_DRAIN_BUDGET_SECONDS = 240.0
# Leased rows are reconciled in their own pass outside the drain request,
# stopping before the next five-minute tick begins.
_LEASED_REAP_LIMIT = 200
_LEASED_REAP_BUDGET_SECONDS = 240.0
_leased_reap_lock = threading.Lock()
# The claim lease must cover the whole budget (plus the claim pass itself) so a
# row cannot lose its lease mid-run and be resolved by two workers at once.
_DRAIN_LEASE_SECONDS = 300
# Deterministic Spanner rejections (a UNIQUE-index violation, a constraint or
# schema precondition, a malformed statement) fail identically on every replay
# until the code or data changes. Parking keeps the row pending (a
# GUARD_STATUSES member, so the reaper keeps the reservation frozen), does not
# burn attempts toward dead, and retries after a fix lands without operator
# SQL. Transient errors keep the attempts-counted exponential backoff.
_DETERMINISTIC_PARK_SECONDS = 3600
# A leased intent the fast path has not decided: asked again after as long
# as the row has already waited, in whole seconds from one to five minutes'
# worth, no attempt spent (settle_outbox_apply bounds this by the row's
# age). The park's due time is stamped from a clock in whole seconds, so a
# wait of n falls due between n-1 and n seconds on, a wait of one within the
# second: a row is asked at most once in a clock second. An
# owner that is only slow decides within a second or two, so the row is
# settled about as soon as it can be (2026-11-16: one such row, parked five
# minutes at one second old, kept its age in the drain's published health
# for those five minutes and closed async admission for every workspace).
# An owner that is gone decides when its lease closes, hours later: the
# wait doubles to the five minutes, so that row is asked a few dozen times.
# While it is parked with this note its age is the fast path's time, and
# the published health leaves it out of its percentiles until the park
# falls due (storage_gcp_async_admission._ages_past_leased_waits). Past three
# hours it still keeps its attempts and waits _LEASED_UNDECIDED_PARK_SECONDS,
# but under _LEASED_UNDECIDED_EXPIRED_NOTE so published health counts it from
# creation and alerts once. That
# module keeps its own copy of this note and of the bounds, which a test
# holds equal to these, so that this module, which the app imports
# everywhere, does not load the Spanner SDK for a constant.
_LEASED_UNDECIDED_PARK_FLOOR_SECONDS = 1
_LEASED_UNDECIDED_PARK_SECONDS = 300
_LEASED_UNDECIDED_PARK_NOTE = "fast path undecided"
_LEASED_UNDECIDED_EXPIRED_NOTE = "fast path undecided for over three hours"

_monotonic = time.monotonic

# SF7 / §6: the drain fires NONE of the inline post-settle side effects:
# auto-refill, budget-alert emails, metadata broadcast, or provider-error
# benchmark recording. Accepted losses from the §6 addendum: drained
# generations never reach metadata-broadcast destinations, and drained refunds
# record no provider-error benchmark sample.


def spanner_settle_outbox() -> SpannerSettleOutbox:
    """Build the native-table settle outbox from the active Spanner store."""
    database = getattr(STORE, "_database", None)
    param_types = getattr(STORE, "_param_types", None)
    if database is None or param_types is None:
        raise RuntimeError("settle outbox drain requires the Spanner store")
    return SpannerSettleOutbox(
        database, param_types,
        async_fence=bool(getattr(getattr(STORE, "trust_settings", None), "async_settle_protection", False)),
    )


def _recover_async(outbox: SpannerSettleOutbox, *, limit: int, deadline: float,
                   settings: Settings | None) -> Iterator[SettleOutboxRow]:
    """Last-resort watchdog: short leases, immediately consumed, never health writes."""
    from trusted_router.services.async_settle import CACHE_SECONDS
    from trusted_router.storage_gcp_async_admission import read_health

    protection = outbox._async_fence
    lease = min(30, settings.settle_outbox_lease_seconds if settings is not None else 30)
    health_checked = False
    claimed = blocked = 0
    # One sweep when empty. Under backlog repeat bounded sweeps within this
    # pass's remaining budget; a yielded row is applied before the next claim.
    try:
        while claimed < limit:
            sweep_claimed = 0
            for shard in range(16):
                if _monotonic() >= deadline or claimed >= limit:
                    return
                try:
                    candidates = outbox.due_shard(shard=shard, async_only=True)
                    if not candidates:
                        continue
                    if not protection:
                        blocked += len(candidates)
                        continue
                    if not health_checked:
                        health_checked = True
                        try:
                            health = read_health(outbox._database)
                        except Exception as exc:
                            logger.warning("async_recovery.health_read_failed error_class=%s", type(exc).__name__)
                            health = None
                        now = time.time()
                        if health is not None and all(
                            0 <= now - health[field] < CACHE_SECONDS
                            for field in ("observed_at", "worker_heartbeat")
                        ):
                            return
                    if _monotonic() >= deadline:
                        return
                    prior_leases = {id(candidate): (candidate.lease_owner, candidate.leased_until)
                                    for candidate in candidates}
                    rows = outbox.claim_candidates(candidates, lease_seconds=lease)
                except Exception as exc:
                    logger.warning("async_recovery.claim_failed error_class=%s", type(exc).__name__)
                    continue
                for row in rows:
                    prior_owner, prior_leased_until = prior_leases[id(row)]
                    _audit_log(
                        logging.INFO,
                        "async_recovery.claim ref=%s prior_owner=%s prior_leased_until=%s owner=%s leased_until=%s",
                        _row_ref(row.payload_hash), prior_owner or "none", prior_leased_until or "none",
                        row.lease_owner or "none", row.leased_until or "none",
                    )
                    claimed += 1
                    sweep_claimed += 1
                    yield row
            if not sweep_claimed:
                return
    finally:
        if blocked:
            logger.warning("async_recovery.protection_disabled due_count_at_least=%s", blocked)


def reconcile_expired_leases(settings: Settings, *, unleased: ReapPassResult | None = None) -> None:
    """The leased rows' pass, and then one burst alert for the tick: `unleased`
    is what the reaper did in the drain this pass follows, told here also when
    the pass itself ended nothing, did not run or failed. Never raises."""
    leased = _reconcile_expired_leases(settings)
    try:
        _alert_reap_burst(*([] if unleased is None else [unleased]), leased)
    except Exception:  # noqa: BLE001 - background pass must never raise
        logger.exception("fastpath leased reap burst alert failed")


def _reconcile_expired_leases(settings: Settings) -> ReapPassResult:
    """Scan expired leased authorizations and reconcile them with their leases
    in scan order, within _LEASED_REAP_BUDGET_SECONDS. At most one pass runs at
    a time per process, and failures are logged and never raised. Returns the
    holds it released with nothing booked."""
    acquired = False
    released_holds = ReapPassResult(count=0)
    try:
        acquired = _leased_reap_lock.acquire(blocking=False)
        if not acquired:
            logger.info("fastpath leased reap already running; skipping")
            return released_holds
        from trusted_router.storage import typed_billing_store

        store = typed_billing_store()
        scan = getattr(store, "expired_leased_authorizations", None)
        if store is None or not callable(scan):
            return released_holds
        deadline = _monotonic() + _LEASED_REAP_BUDGET_SECONDS
        now = dt.datetime.now(dt.UTC)
        rows = cast(list[tuple[str, int]], scan(now=now, limit=_LEASED_REAP_LIMIT))
        if not rows:
            return released_holds
        from trusted_router.routes.internal.gateway import _fastpath_front_door
        from trusted_router.services import fastpath_settle

        def every_intent_pending(_authorization_id: str) -> bool:
            return True

        has_intent: Callable[[str], bool]
        try:
            has_intent = spanner_settle_outbox().has_intent
        except Exception:  # noqa: BLE001 - without the outbox no settled row pages: every one reads as pending
            logger.warning("fastpath leased reap reconcile without the settle outbox count=%s", len(rows))
            has_intent = every_intent_pending

        authorization_ids = [str(authorization_id) for authorization_id, _hold in rows]
        holds = {str(authorization_id): int(hold) for authorization_id, hold in rows}
        outcomes = fastpath_settle.reconcile_each(
            _fastpath_front_door(settings),
            store,
            authorization_ids,
            now=now,
            grace_seconds=settings.heartbeat_grace_seconds,
            has_intent=has_intent,
            deadline=deadline,
            clock=_monotonic,
        )
        counts: Counter[str] = Counter(outcomes.values())
        refund_outcomes = {
            fastpath_settle.RECONCILED_REFUND,
            fastpath_settle.RECONCILED_REFUND_SYNTHETIC,
        }
        released_hold_micro = sum(
            holds[authorization_id]
            for authorization_id, outcome in outcomes.items()
            if outcome in refund_outcomes
        )
        log_counts: dict[str, int] = dict(counts)
        not_reached = sum(1 for authorization_id in authorization_ids if authorization_id not in outcomes)
        if not_reached:
            log_counts["not_reached"] = not_reached
        log_counts["released_hold_micro"] = released_hold_micro
        logger.info(
            "fastpath leased reap reconciled %s",
            json.dumps(log_counts, sort_keys=True, separators=(",", ":")),
        )
        synthetic_refunded = counts.get(fastpath_settle.RECONCILED_REFUND_SYNTHETIC, 0)
        released = counts.get(fastpath_settle.RECONCILED_REFUND, 0) + synthetic_refunded
        if released:
            released_holds = ReapPassResult(
                count=released,
                refunded=released,
                synthetic_refunded=synthetic_refunded,
                released_hold_micro=released_hold_micro,
            )
            _record_released_at_expiry(released_holds)
    except Exception:  # noqa: BLE001 - background pass must never raise
        logger.exception("fastpath leased reap pass failed")
    finally:
        if acquired:
            _leased_reap_lock.release()
    return released_holds


def _count_released_holds(metric: str, count: int) -> None:
    """One line for each hold released with no terminal from the gateway,
    naming nothing but the counter: no workspace, key, authorization or
    amount. infra/hold_release_alerts.tf counts the lines and notifies on
    customers', and the settle drain worker's output boundary keeps a listed
    counter's name (settle_drain_observability._COUNTED_METRICS). Each is
    nearly always a gateway that authorized and then sent no terminal.

    Best effort: the pass has already committed when this runs, so a handler
    that raises must not turn a finished pass into a failed one and lose its
    answer and the scheduler's heartbeat."""
    try:
        for _ in range(max(0, int(count))):
            logger.warning("metric=%s value=1", metric, extra={"metric": metric, "value": 1})
    except Exception:  # noqa: BLE001
        return


def _released_at_expiry(reap_result: ReapPassResult) -> dict[str, int]:
    """The holds a reaper pass gave back with nothing booked, by counter: those
    tagged as our monitor's, and all others as customers'. A stream the reaper
    ended at its last heartbeat's snapshot is charged that snapshot: it is not
    a release, and the reaper's own line counts it (snapshot_bookings).

    A count of the monitor's that is missing, not a whole number, or outside
    the holds released reads as none, so every hold notifies."""
    released = max(0, int(reap_result.count) - int(reap_result.snapshot_bookings))
    synthetic = getattr(reap_result, "synthetic_refunded", 0)
    if type(synthetic) is not int or not 0 <= synthetic <= released:
        synthetic = 0
    return {
        _RELEASED_EXPIRED_METRIC: released - synthetic,
        _RELEASED_EXPIRED_SYNTHETIC_METRIC: synthetic,
    }


def _alert_reap_burst(*passes: ReapPassResult) -> None:
    """Send the reaper burst alert when the holds that the passes of one tick
    released or reaped together reach the threshold."""
    count = sum(one.count for one in passes)
    if count >= _REAP_BURST_ALERT_THRESHOLD:
        ops_alert(
            "ALERT gateway reaper burst "
            f"count={count} "
            f"released_hold_micro={sum(one.released_hold_micro for one in passes)} "
            f"snapshot_bookings={sum(one.snapshot_bookings for one in passes)}",
            fingerprint=["gateway", "reaped-burst"],
            tags={"reaped_count": str(count)},
        )


def _record_released_at_expiry(reap_result: ReapPassResult) -> None:
    """Emit one counter line per hold released with nothing booked."""
    try:
        released_at_expiry = _released_at_expiry(reap_result)
    except Exception:  # noqa: BLE001
        released_at_expiry = {}
    for metric, count in released_at_expiry.items():
        _count_released_holds(metric, count)


def drain_settle_outbox(
    limit: int,
    *,
    reap_snapshot_booking_enabled: bool = False,
    settings: Settings | None = None,
    on_reaped: Callable[[ReapPassResult], object] | None = None,
) -> dict[str, Any]:
    """One tick of the drain, and the reaper's pass after it. `on_reaped` is
    given that pass's result, and its burst to tell (reconcile_expired_leases
    does, with the leased rows')."""
    if settings is not None and settings.settle_outbox_fast_drain_enabled:
        from trusted_router.services.settle_outbox_worker import drain_pass
        return drain_pass(limit, settings=settings)
    limit = max(1, min(int(limit), 500))
    from trusted_router.config import get_settings

    surface = (settings or get_settings()).service_surface
    outbox = spanner_settle_outbox()
    rows = outbox.claim(limit=limit, lease_seconds=_DRAIN_LEASE_SECONDS)
    deadline = _monotonic() + _DRAIN_BUDGET_SECONDS
    outcomes: Counter[str] = Counter()
    recovered_micro = 0
    deferred = 0

    async_claimed = 0
    for row in chain(rows, _recover_async(outbox, limit=limit, deadline=deadline, settings=settings)):
        async_claimed += int(row.async_version is not None)
        if _monotonic() >= deadline:
            # Out of budget: leave the row leased and untouched. Its lease
            # outlives this request, so the next tick reclaims it cleanly.
            deferred += 1
            continue
        if (not attach_missing_refill(row, outbox, surface) or _monotonic() >= deadline
                or lease_ran_out(row, dt.datetime.now(dt.UTC))):
            # Left unapplied, as above: the next tick retries it. The
            # attachment is a transaction of its own, so the budget and the
            # row's lease (the watchdog's are short) are read after it, just
            # before the apply.
            deferred += 1
            continue
        error_note: str | None = None
        apply_error: Exception | None = None
        try:
            outcome = apply_frozen_settle(row)
        except Exception as exc:  # noqa: BLE001 - generic drain handler; apply classifies known errors.
            outcome = ApplyOutcome.ERROR
            apply_error = exc
            error_note = f"{type(exc).__name__}: {exc}"
            logger.exception(
                "settle outbox apply failed authorization_id=%s intent_kind=%s",
                row.authorization_id,
                row.intent_kind,
            )
        # Before the resolve, which may fail after the charge is booked.
        note_refill_after_apply(row, outcome)
        outcomes[outcome] += 1
        try:
            _resolve_row(outbox, row, outcome, error_note=error_note, apply_error=apply_error)
        except Exception:  # noqa: BLE001 - keep one bad row from aborting the batch.
            # A Spanner blip during resolve must not abort the batch; unresolved
            # rows stay leased and are reclaimed after lease expiry.
            logger.exception(
                "settle outbox resolve failed authorization_id=%s intent_kind=%s",
                row.authorization_id,
                row.intent_kind,
            )
            outcomes["resolve_error"] += 1
            continue
        if outcome == ApplyOutcome.SETTLED_NOW and row.intent_kind == "settle":
            recovered_micro += int(row.actual_cost_micro)
    purged = outbox.purge_done()
    # §3/§4: free-release only expired settled=false holds whose authorization
    # has no pending/dead outbox row. Running after row resolution means a just-
    # recovered charge is already settled; the claim gate makes that ordering a
    # latency nicety, while the Increment-2 guard is the lost-charge interlock.
    # Limit 200 drains the ~2.6k wiring-time backlog in about an hour of 5-min
    # ticks without a tr_credit_balance write burst; steady state is far lower.
    # Operationally, INFO logs ship to Axiom via the scoped `trusted_router`
    # package logger (`TR_AXIOM_LOG_LEVEL`, default INFO), but Cloud Logging
    # still only has request logs. The durable health signals are request-log
    # tick latency plus the response's reaped/outcomes fields. See
    # docs/runbook.md#settle-outbox.
    reap_now = dt.datetime.now(dt.UTC)
    rich_reaper = getattr(STORE, "reap_expired_reservations_result", None)
    if callable(rich_reaper):
        reap_result = cast(
            ReapPassResult,
            rich_reaper(
                now=reap_now,
                limit=200,
                snapshot_booking_enabled=reap_snapshot_booking_enabled,
            ),
        )
    else:
        reaped_count = cast(Any, STORE).reap_expired_reservations(
            now=reap_now,
            limit=200,
        )
        reap_result = ReapPassResult(count=int(reaped_count))
    logger.info(
        "gateway.reaped count=%s released_hold_micro=%s started_marker_share=%.6f "
        "snapshot_bookings=%s out_of_cohort_share=%.6f not_eligible=%s guarded=%s "
        "guard_lost=%s errors=%s refunded=%s orphans_closed=%s",
        reap_result.count,
        reap_result.released_hold_micro,
        reap_result.started_marker_share,
        reap_result.snapshot_bookings,
        reap_result.out_of_cohort_share,
        reap_result.not_eligible,
        reap_result.guarded,
        reap_result.guard_lost,
        reap_result.errors,
        reap_result.refunded,
        reap_result.orphans_closed,
    )
    if on_reaped is None:
        _alert_reap_burst(reap_result)
    # Lines only: the drain's statements and what it books are unchanged.
    _record_released_at_expiry(reap_result)
    if on_reaped is not None:
        on_reaped(reap_result)

    if deferred:
        logger.warning(
            "settle outbox drain budget exhausted claimed=%s deferred=%s budget_seconds=%s",
            len(rows),
            deferred,
            _DRAIN_BUDGET_SECONDS,
        )

    return {
        "claimed": len(rows) + async_claimed,
        "outcomes": dict(outcomes),
        "recovered_micro": recovered_micro,
        "purged": purged,
        "reaped": reap_result.count,
        "deferred": deferred,
    }


def _leased_undecided_park_seconds(row: SettleOutboxRow) -> int:
    """The seconds an undecided leased intent is parked before the fast path
    is asked again: the row's age in whole seconds, within the floor and the
    cap. A row with no readable creation time waits the cap; settle_outbox_apply
    treats it as aged, which also waits the cap under the over-three-hours note."""
    age = _row_age_seconds(row)
    if age is None:
        return _LEASED_UNDECIDED_PARK_SECONDS
    return max(_LEASED_UNDECIDED_PARK_FLOOR_SECONDS, min(_LEASED_UNDECIDED_PARK_SECONDS, int(age)))


def _log_not_parked(row: SettleOutboxRow, what: str) -> None:
    """A park that found no pending row this caller holds changed nothing.

    The drain's lease was lost (the new holder resolves the row), or the row
    was never written: a synchronous settle applies its frozen intent without
    an outbox row (async_settle_handler.finish), so its caller's retry is what
    decides it, and the drain has nothing to pick up. Saying "parked" there
    would claim a durable intent that does not exist.
    """
    logger.warning(
        "settle outbox did not park %s: no pending row held by this caller "
        "authorization_id=%s intent_kind=%s",
        what,
        row.authorization_id,
        row.intent_kind,
    )


# Apply outcomes after which the authorization may have a charge booked: this
# apply booked it (its activity may still be pending), a retry finds an earlier
# apply booked it, or its lease reaped it at a snapshot's charge.
_REFILL_OUTCOMES = frozenset({
    ApplyOutcome.SETTLED_NOW, ApplyOutcome.ACTIVITY_PENDING, ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE,
    ApplyOutcome.REAPED_SNAPSHOT,
})


# Processes that own no payments and apply async-v1 settles: the internal
# surface, which accepts them (only it and `combined` mount the gateway's
# settle route) and drains them, and the dedicated drain worker. A note in
# memory does nothing there.
_DURABLE_REFILL_SURFACES = frozenset({"internal", "settle-drain"})
# As the gateway's own settle attaches it to an older intent: the booking
# lands first, and the refill drain waits for its evidence either way.
_ATTACH_DELAY_SECONDS = 60


def lease_ran_out(row: SettleOutboxRow, now: dt.datetime) -> bool:
    """Whether a claimed row is no longer held at `now`: its lease has
    passed, so another drain may claim it, or it records none (every claim
    sets one). The drain tick and the dedicated worker apply a row only while
    held, each reading `now` from its own clock."""
    if row.leased_until is None:
        return True
    return dt.datetime.fromisoformat(row.leased_until.replace("Z", "+00:00")) <= now


def attach_missing_refill(row: SettleOutboxRow, outbox: SpannerSettleOutbox, surface: str) -> bool:
    """Before an async-v1 settle is applied where payments are not owned:
    an intent accepted before it carried its refill work
    (async_settle_handler.intent) gets that work now, durably, for the
    payment-owning refill drain. True when the row may be applied; False
    when the attachment is not confirmed, and the caller leaves the row,
    unapplied, for a retry."""
    if (surface not in _DURABLE_REFILL_SURFACES or row.async_version != 1 or row.intent_kind != "settle"
            or row.auto_refill_workspace_id is not None or not row.workspace_id):
        return True
    try:
        return outbox.attach_auto_refill(
            row.authorization_id, row.workspace_id, initial_delay_seconds=_ATTACH_DELAY_SECONDS,
        )
    except Exception as exc:  # noqa: BLE001 - the row waits for a retry
        logger.warning(
            "settle outbox refill attach failed authorization_id=%s error=%s",
            row.authorization_id, type(exc).__name__,
        )
        return False


def note_refill_after_apply(row: SettleOutboxRow, outcome: str) -> None:
    """Right after the apply, before its row is resolved: a resolve that
    fails leaves the row to a retry, which finds the settle already settled
    and notes it again (the notes dedupe by authorization). A note that
    fails is logged; the row goes on to its resolve."""
    if row.intent_kind != "settle" or outcome not in _REFILL_OUTCOMES:
        return
    try:
        _note_refill(row)
    except Exception as exc:  # noqa: BLE001 - the row's resolve comes first
        logger.warning(
            "settle outbox refill note failed authorization_id=%s error=%s", row.authorization_id, type(exc).__name__,
        )


def _note_refill(row: SettleOutboxRow) -> None:
    """A credit settle this pass applied gets the auto-refill check its
    request did not make: the request answered before the booking, or did
    not finish. In memory, for services/refill_followups, which waits for
    the authorization's evidence before any check: the row's amount is what
    was asked, and a leased row resolved here may have lost to a refund or
    a reap at no charge. Nothing on a surface that owns no payments, where
    an internal intent carries its own check."""
    if row.selected_usage_type is None or int(row.actual_cost_micro) <= 0:
        return
    if UsageType.coerce(row.selected_usage_type) != UsageType.CREDITS:
        return
    from trusted_router.services.refill_followups import FOLLOW_UPS

    if row.workspace_id:
        FOLLOW_UPS.note(row.workspace_id, row.authorization_id)
    else:
        FOLLOW_UPS.note_unplaced(row.authorization_id)


def _resolve_row(
    outbox: SpannerSettleOutbox,
    row: SettleOutboxRow,
    outcome: str,
    *,
    error_note: str | None,
    apply_error: Exception | None = None,
) -> None:
    lease_owner = row.lease_owner
    # Benign done transitions may ignore a lost fence: the winner re-runs the
    # idempotent apply and marks the row done.
    if outcome == ApplyOutcome.SETTLED_NOW:
        outbox.mark(row.authorization_id, row.intent_kind, done=True, lease_owner=lease_owner)
        logger.info(
            "recovered settle charge authorization_id=%s actual_cost_micro=%s",
            row.authorization_id,
            row.actual_cost_micro,
        )
        return

    if outcome == ApplyOutcome.ACTIVITY_PENDING:
        now = dt.datetime.now(dt.UTC)
        since = now
        since_text = now.isoformat().replace("+00:00", "Z")
        candidate_since_text = _activity_since_text(row.last_error)
        if candidate_since_text is not None:
            try:
                candidate_since = dt.datetime.fromisoformat(
                    candidate_since_text.replace("Z", "+00:00")
                )
                if candidate_since.tzinfo is None or candidate_since.utcoffset() is None:
                    raise ValueError("activity repair since must include a timezone")
            except (OverflowError, ValueError):
                # A malformed timestamp is a separate data bug. Start the
                # window now instead of risking a premature terminal transition.
                logger.warning(
                    "settle outbox activity repair has malformed since; parking "
                    "authorization_id=%s intent_kind=%s since=%r",
                    row.authorization_id,
                    row.intent_kind,
                    candidate_since_text,
                )
            else:
                if candidate_since > now:
                    # A bad writer clock must not create a negative-age repair
                    # window that can never expire; start its clock locally.
                    logger.warning(
                        "settle outbox activity repair has future since; clamping "
                        "authorization_id=%s intent_kind=%s since=%r",
                        row.authorization_id,
                        row.intent_kind,
                        candidate_since_text,
                    )
                else:
                    since = candidate_since
                    since_text = candidate_since_text

        # last_error carries the continuous unrepaired-activity clock. The
        # activity note survives PARK_TYPED_UNAVAILABLE below, making this a
        # genuine overall bound instead of a per-outage window. Typed-store
        # outage time deliberately counts: throughout that outage the activity
        # index is genuinely still unrepaired.
        age_seconds = (now - since).total_seconds()
        if age_seconds > _ACTIVITY_REPAIR_MAX_AGE_SECONDS:
            # Dead preserves settle_body, the only typed activity-repair
            # evidence; done destroys it and makes the missing activity
            # permanently unrecoverable. Dead is the existing human-review
            # terminal, monitored by the status='dead' count and documented in
            # the runbook, and stops a full apply every 60 seconds. Keeping
            # terminal_at NULL is deliberate: the reservation and gateway
            # authorization are repair evidence, so retention stays pinned only
            # until an operator responds. Freezing the hold costs nothing
            # because the reservation is already settled. After fixing
            # delivery, the operator can set this row back to pending with
            # next_attempt_at in the past for due() to reclaim it.
            status = outbox.mark(
                row.authorization_id,
                row.intent_kind,
                done=False,
                error="activity_repair_expired",
                lease_owner=lease_owner,
                force_dead=True,
                expected_intent_inputs=frozen_intent_inputs(row),
            )
            if status == "pending":
                logger.warning(
                    "settle outbox activity repair escalation superseded before dead-letter; "
                    "released authorization_id=%s intent_kind=%s",
                    row.authorization_id,
                    row.intent_kind,
                )
                return
            if status != "dead":
                # The status='dead' monitor is the source of truth. A duplicate
                # or contradictory page is worse than none; the worker that
                # actually wins this row will emit the alert.
                logger.warning(
                    "settle outbox activity repair escalation skipped because "
                    "row is no longer claimable by this owner "
                    "authorization_id=%s intent_kind=%s",
                    row.authorization_id,
                    row.intent_kind,
                )
                return
            ops_alert(
                "ALERT settle outbox activity repair expired "
                f"authorization_id={row.authorization_id} "
                f"generation_id={generation_id_for_authorization(row.authorization_id)} "
                f"request_id={_request_id(row)} "
                f"reservation_id={row.reservation_id}; CHARGE IS ALREADY APPLIED and Spanner is "
                "correct; only the per-request ClickHouse activity row is missing; "
                "row is now dead with settle_body PRESERVED for repair; fix "
                "delivery, then set the row back to pending to let the drain retry",
                fingerprint=["settle-outbox", "activity-repair-expired"],
                tags={"authorization_id": row.authorization_id},
            )
            return
        outbox.park(
            row.authorization_id,
            row.intent_kind,
            lease_owner=lease_owner,
            retry_after_seconds=60,
            note=f"{_ACTIVITY_PARK_NOTE} since={since_text}",
        )
        logger.warning(
            "settle outbox activity repair pending authorization_id=%s",
            row.authorization_id,
        )
        return

    if outcome == ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE:
        outbox.mark(row.authorization_id, row.intent_kind, done=True, lease_owner=lease_owner)
        if row.intent_kind == "refund":
            logger.warning(
                "settle outbox review: kept charge beat refund intent authorization_id=%s",
                row.authorization_id,
            )
        return

    if outcome == ApplyOutcome.REAPED_SNAPSHOT:
        outbox.mark(row.authorization_id, row.intent_kind, done=True, lease_owner=lease_owner)
        telemetry = "settle_lost" if row.intent_kind == "settle" else "refund_lost"
        logger.warning(
            "gateway.%s authorization_id=%s disposition=reaped_snapshot late_actual_cost_micro=%s",
            telemetry,
            row.authorization_id,
            row.actual_cost_micro,
        )
        return

    if outcome == ApplyOutcome.RESOLVED_ZERO_COST_ELSEWHERE:
        outbox.mark(row.authorization_id, row.intent_kind, done=True, lease_owner=lease_owner)
        # Rare $0 race: the money path is unchanged and no alert is warranted.
        # Apply verified the idempotent activity delivery before resolving
        # without creating a Spanner billing Generation.
        if row.intent_kind == "settle":
            logger.warning(
                "settle outbox warning: settle intent found reservation already zero-resolved "
                "authorization_id=%s reservation_id=%s likely reaper race; "
                "activity index verified without a Spanner billing write",
                row.authorization_id,
                row.reservation_id,
            )
        return

    if outcome == ApplyOutcome.ALREADY_SETTLED_LEGACY:
        outbox.mark(row.authorization_id, row.intent_kind, done=True, lease_owner=lease_owner)
        if row.intent_kind == "settle" and outbox.get(row.authorization_id, "refund") is not None:
            logger.warning(
                "settle outbox review: legacy settled with sibling refund intent authorization_id=%s",
                row.authorization_id,
            )
        return

    if outcome == ApplyOutcome.ALREADY_RELEASED_FREE:
        if row.intent_kind == "settle":
            error = "already_released_free: settle charge was lost"
            status = outbox.mark(
                row.authorization_id,
                row.intent_kind,
                done=False,
                error=error,
                lease_owner=lease_owner,
                force_dead=True,
                expected_intent_inputs=frozen_intent_inputs(row),
            )
            if status == "pending":
                logger.warning(
                    "settle outbox lost-charge escalation superseded before dead-letter; "
                    "released authorization_id=%s intent_kind=%s",
                    row.authorization_id,
                    row.intent_kind,
                )
                return
            if status != "dead":
                # The winner re-derives the observation and alerts exactly once;
                # a stale duplicate or contradictory page is worse than none.
                logger.warning(
                    "settle outbox resolution skipped because row was no longer "
                    "claimable by this owner authorization_id=%s intent_kind=%s",
                    row.authorization_id,
                    row.intent_kind,
                )
                return
            ops_alert(
                f"ALERT settle outbox lost charge authorization_id={row.authorization_id} "
                f"actual_cost_micro={row.actual_cost_micro}",
                fingerprint=["settle-outbox", "lost-charge"],
                tags={"authorization_id": row.authorization_id},
            )
        else:
            outbox.mark(row.authorization_id, row.intent_kind, done=True, lease_owner=lease_owner)
        return

    if outcome == ApplyOutcome.RESERVATION_MISSING:
        status = outbox.mark(
            row.authorization_id,
            row.intent_kind,
            done=False,
            error="reservation_missing",
            lease_owner=lease_owner,
            force_dead=True,
            expected_intent_inputs=frozen_intent_inputs(row),
        )
        if status == "pending":
            logger.warning(
                "settle outbox reservation-missing escalation superseded before dead-letter; "
                "released authorization_id=%s intent_kind=%s",
                row.authorization_id,
                row.intent_kind,
            )
            return
        if status != "dead":
            # The winner re-derives the observation and alerts exactly once;
            # a stale duplicate or contradictory page is worse than none.
            logger.warning(
                "settle outbox resolution skipped because row was no longer "
                "claimable by this owner authorization_id=%s intent_kind=%s",
                row.authorization_id,
                row.intent_kind,
            )
            return
        ops_alert(
            f"ALERT settle outbox reservation missing authorization_id={row.authorization_id} "
            f"reservation_id={row.reservation_id}",
            fingerprint=["settle-outbox", "reservation-missing"],
            tags={"authorization_id": row.authorization_id},
        )
        return

    if outcome == ApplyOutcome.CANDIDATE_SUPERSEDED:
        released = outbox.release_claim(row) if lease_owner is not None else False
        logger.warning(
            "settle outbox invalid candidate superseded; released=%s "
            "authorization_id=%s intent_kind=%s",
            released,
            row.authorization_id,
            row.intent_kind,
        )
        return

    if outcome == ApplyOutcome.INVALID_ROW:
        failed_inputs = (
            outcome.failed_inputs
            if isinstance(outcome, InvalidRowOutcome)
            else frozen_intent_inputs(row)
        )
        status = outbox.mark(
            row.authorization_id,
            row.intent_kind,
            done=False,
            error="invalid_row",
            lease_owner=lease_owner,
            force_dead=True,
            expected_intent_inputs=failed_inputs,
        )
        if status == "pending":
            logger.warning(
                "settle outbox invalid candidate superseded before dead-letter; "
                "released authorization_id=%s intent_kind=%s",
                row.authorization_id,
                row.intent_kind,
            )
            return
        if status != "dead":
            # The winner re-derives the observation and warns exactly once; a
            # stale duplicate or contradictory warning is worse than none.
            logger.warning(
                "settle outbox resolution skipped because row was no longer "
                "claimable by this owner authorization_id=%s intent_kind=%s",
                row.authorization_id,
                row.intent_kind,
            )
            return
        logger.warning(
            "settle outbox invalid frozen row authorization_id=%s intent_kind=%s",
            row.authorization_id,
            row.intent_kind,
        )
        return

    if outcome == ApplyOutcome.PARK_TYPED_UNAVAILABLE:
        note = "typed store unavailable"
        activity_since_text = _activity_since_text(row.last_error)
        if activity_since_text is not None:
            note = f"{_ACTIVITY_PARK_NOTE} since={activity_since_text}"
        if not outbox.park(
            row.authorization_id,
            row.intent_kind,
            lease_owner=lease_owner,
            note=note,
        ):
            _log_not_parked(row, "typed row")
            return
        logger.warning(
            "settle outbox parked typed row authorization_id=%s intent_kind=%s",
            row.authorization_id,
            row.intent_kind,
        )
        return

    if outcome == ApplyOutcome.PARK_LEASED_UNDECIDED:
        if not outbox.park(
            row.authorization_id,
            row.intent_kind,
            lease_owner=lease_owner,
            retry_after_seconds=_leased_undecided_park_seconds(row),
            note=_LEASED_UNDECIDED_PARK_NOTE,
        ):
            _log_not_parked(row, "undecided leased intent")
            return
        logger.warning(
            "settle outbox parked undecided leased intent authorization_id=%s intent_kind=%s",
            row.authorization_id,
            row.intent_kind,
        )
        return

    if outcome == ApplyOutcome.ERROR:
        if apply_error is not None and (
            is_deterministic_store_error(apply_error) or isinstance(apply_error, AuthorizationDataError)
        ):
            # Replaying a transaction that Spanner rejects deterministically
            # burns the drain's budget (each replay re-takes and re-orphans
            # the same locks) and walks the row toward dead in 8 ticks. Park
            # it: status stays 'pending' (hold frozen), attempts unchanged.
            # So is one whose authorization cannot be read until it is mended.
            if not outbox.park(
                row.authorization_id,
                row.intent_kind,
                lease_owner=lease_owner,
                retry_after_seconds=_DETERMINISTIC_PARK_SECONDS,
                note=error_note or "apply_frozen_settle error",
            ):
                _log_not_parked(row, "deterministic apply error")
                return
            logger.warning(
                "settle outbox parked deterministic apply error authorization_id=%s "
                "intent_kind=%s error=%s",
                row.authorization_id,
                row.intent_kind,
                type(apply_error).__name__,
            )
            return
        if isinstance(outcome, LeasedUndecidedExpiredOutcome):
            status = outbox.mark(
                row.authorization_id,
                row.intent_kind,
                done=False,
                error=_LEASED_UNDECIDED_EXPIRED_NOTE,
                lease_owner=lease_owner,
                expected_intent_inputs=frozen_intent_inputs(row),
                guard_zero_reap=True,
                park_seconds=_LEASED_UNDECIDED_PARK_SECONDS,
            )
            if status == "parked" and row.last_error != _LEASED_UNDECIDED_EXPIRED_NOTE:
                ops_alert(
                    "ALERT settle outbox leased intent undecided for over three hours "
                    f"authorization_id={row.authorization_id} intent_kind={row.intent_kind}",
                    fingerprint=["settle-outbox", "undecided-lease"],
                    tags={"authorization_id": row.authorization_id, "intent_kind": row.intent_kind},
                )
            return
        status = outbox.mark(
            row.authorization_id,
            row.intent_kind,
            done=False,
            error=error_note or "apply_frozen_settle error",
            lease_owner=lease_owner,
            expected_intent_inputs=frozen_intent_inputs(row),
        )
        if status == "dead":
            ops_alert(
                f"ALERT settle outbox exhausted retries authorization_id={row.authorization_id} "
                f"intent_kind={row.intent_kind}",
                fingerprint=["settle-outbox", "exhausted-retries"],
                tags={"authorization_id": row.authorization_id, "intent_kind": row.intent_kind},
            )
        return

    status = outbox.mark(
        row.authorization_id,
        row.intent_kind,
        done=False,
        error=f"unknown outcome: {outcome}",
        lease_owner=lease_owner,
        expected_intent_inputs=frozen_intent_inputs(row),
    )
    if status == "dead":
        ops_alert(
            f"ALERT settle outbox exhausted retries authorization_id={row.authorization_id} "
            f"intent_kind={row.intent_kind}",
            fingerprint=["settle-outbox", "exhausted-retries"],
            tags={"authorization_id": row.authorization_id, "intent_kind": row.intent_kind},
        )


def _activity_since_text(last_error: str | None) -> str | None:
    if not isinstance(last_error, str):
        return None
    prefix = f"{_ACTIVITY_PARK_NOTE} since="
    if not last_error.startswith(prefix):
        return None
    return last_error.removeprefix(prefix)


def _request_id(row: SettleOutboxRow) -> str | None:
    try:
        body = json.loads(row.settle_body) if row.settle_body is not None else None
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(body, dict) or body.get("request_id") is None:
        return None
    return str(body["request_id"])


def housekeeping(outbox: SpannerSettleOutbox, *, reap_snapshot_booking_enabled: bool) -> tuple[int, int]:
    purged = outbox.purge_done()
    # §3/§4: free-release only expired settled=false holds whose authorization
    # has no pending/dead outbox row. Running after row resolution means a just-
    # recovered charge is already settled; the claim gate makes that ordering a
    # latency nicety, while the Increment-2 guard is the lost-charge interlock.
    # Limit 200 drains the ~2.6k wiring-time backlog in about an hour of 5-min
    # ticks without a tr_credit_balance write burst; steady state is far lower.
    # Operationally, INFO logs ship to Axiom via the scoped `trusted_router`
    # package logger (`TR_AXIOM_LOG_LEVEL`, default INFO), but Cloud Logging
    # still only has request logs. The durable health signals are request-log
    # tick latency plus the response's reaped/outcomes fields. See
    # docs/runbook.md#settle-outbox.
    reap_now = dt.datetime.now(dt.UTC)
    rich_reaper = getattr(STORE, "reap_expired_reservations_result", None)
    if callable(rich_reaper):
        reap_result = cast(
            ReapPassResult,
            rich_reaper(
                now=reap_now,
                limit=200,
                snapshot_booking_enabled=reap_snapshot_booking_enabled,
            ),
        )
    else:
        reaped_count = cast(Any, STORE).reap_expired_reservations(
            now=reap_now,
            limit=200,
        )
        reap_result = ReapPassResult(count=int(reaped_count))
    logger.info(
        "gateway.reaped count=%s released_hold_micro=%s started_marker_share=%.6f "
        "snapshot_bookings=%s out_of_cohort_share=%.6f not_eligible=%s guarded=%s "
        "guard_lost=%s errors=%s refunded=%s orphans_closed=%s",
        reap_result.count,
        reap_result.released_hold_micro,
        reap_result.started_marker_share,
        reap_result.snapshot_bookings,
        reap_result.out_of_cohort_share,
        reap_result.not_eligible,
        reap_result.guarded,
        reap_result.guard_lost,
        reap_result.errors,
        reap_result.refunded,
        reap_result.orphans_closed,
    )
    _alert_reap_burst(reap_result)

    return purged, reap_result.count
