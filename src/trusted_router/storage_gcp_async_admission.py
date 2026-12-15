"""One strong, bounded admission read. No writes, entity scans, or fleet scans."""
from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Any, Literal, TypeVar

from google.api_core import exceptions as api_errors
from google.cloud.spanner_v1 import TransactionOptions, param_types

from trusted_router.services.async_settle import Admission, parse_health_record, valid_health_record
from trusted_router.storage_gcp_authorize import snapshot_read_timestamp_ns
from trusted_router.storage_gcp_io import (
    _rollback_discarded_transaction,
    remaining_rpc_budget,
    spanner_rpc_budget,
    spanner_rpc_deadline,
)

# Sao Paulo to nam6 measured ~150 ms per round trip; allow reads and read+commit.
READ_DEADLINE_SECONDS = 0.5
ROW_LIMIT = 1000
logger = logging.getLogger(__name__)
_ReadOperation = Literal["admission", "drain_health", "drain_grace", "drain_leased_wait"]
_LookupState = Literal["not_checked", "empty", "ok", "failed", "capped"]
_read_failure_lock = threading.Lock()
_read_failure_logs: dict[tuple[_ReadOperation, str], tuple[float, int]] = {}
# Log-based counter metrics emitted after a winning, committed health
# publication (infra/settle_outbox_age_alerts.tf;
# services/settle_drain_observability._COUNTED_METRICS):
# - overdue: confirmed oldest unresolved pending age exceeds HEALTH_OLDEST_ALERT_SECONDS.
# - inconclusive: evidence could not confirm pending age is within the threshold.
UNRESOLVED_OVERDUE_METRIC = "settle_outbox_unresolved_overdue_total"
UNRESOLVED_INCONCLUSIVE_METRIC = "settle_outbox_unresolved_inconclusive_total"


def _emit_unresolved_age_metric(
    oldest_pending_overdue: float | None,
    *,
    inconclusive: bool,
    backlog_count: int,
) -> None:
    """Write at most one aggregate counter line after a committed publication.

    Carries only fixed counter names and aggregate numbers, never row or
    customer identifiers. Best effort: the health record has already committed,
    so a logging failure must not fail publish_health().
    """
    try:
        if oldest_pending_overdue is not None and oldest_pending_overdue > HEALTH_OLDEST_ALERT_SECONDS:
            logger.warning(
                "metric=%s oldest_seconds=%d backlog=%d",
                UNRESOLVED_OVERDUE_METRIC,
                int(oldest_pending_overdue),
                int(backlog_count),
                extra={"metric": UNRESOLVED_OVERDUE_METRIC},
            )
        elif inconclusive:
            logger.warning(
                "metric=%s backlog=%d",
                UNRESOLVED_INCONCLUSIVE_METRIC,
                int(backlog_count),
                extra={"metric": UNRESOLVED_INCONCLUSIVE_METRIC},
            )
    except Exception:  # noqa: BLE001 - alerting must never break health publication
        return


def _report_read_failure(operation: _ReadOperation, error: Exception, started: float) -> None:
    # Only fixed categories leave this module: exceptions may contain SQL,
    # credentials and customer data. Never attach the exception or stack.
    reason = "other"
    for cls, label in ((api_errors.DeadlineExceeded, "deadline_exceeded"),
                       (api_errors.Cancelled, "cancelled"),
                       (api_errors.Aborted, "aborted"),
                       (api_errors.ServiceUnavailable, "unavailable"),
                       (api_errors.InternalServerError, "internal"),
                       (api_errors.PermissionDenied, "permission_denied"),
                       (api_errors.ResourceExhausted, "resource_exhausted")):
        if isinstance(error, cls):
            reason = label
            break
    now = time.monotonic()
    key = (operation, reason)
    # Bounded to four operations times eight reasons, regardless of customers.
    # Count repeats without letting one cause suppress another kind of failure.
    with _read_failure_lock:
        next_log, failures = _read_failure_logs.get(key, (0., 0))
        failures += 1
        if now < next_log:
            _read_failure_logs[key] = (next_log, failures)
            return
        _read_failure_logs[key] = (now + 60, 0)
    logger.warning("async admission read failed operation=%s reason=%s elapsed_ms=%d failures=%d",
                   operation, reason, max(0, round((now-started)*1000)), failures)


def _snapshot_rows(database: Any, statement: tuple[str, dict[str, Any], dict[str, Any]],
                   operation: _ReadOperation, deadline_seconds: float = READ_DEADLINE_SECONDS) -> list[Any]:
    started = time.monotonic()
    sql, params, types = statement
    try:
        # retry=None does not disable the SDK's result-stream restarts. Keep
        # one deadline active through iteration, rather than renewing on restart.
        with spanner_rpc_deadline(started + deadline_seconds):
            with database.snapshot() as snapshot:
                return list(snapshot.execute_sql(
                    sql, params=params, param_types=types, retry=None,
                    timeout=remaining_rpc_budget(deadline_seconds),
                    request_options={"priority": "PRIORITY_LOW", "request_tag": "tr_async_" + operation}))
    except Exception as error:
        _report_read_failure(operation, error, started)
        raise


def admission_statement(workspace_id: str) -> tuple[str, dict[str, Any], dict[str, Any]]:
    # LIMIT is INSIDE the aggregate. A sentinel row rejects truncation rather
    # than treating a partial SUM as the full exposure. Pending includes leases;
    # dead unresolved rows remain exposure. Shard zero carries replicated trust.
    return (
        "SELECT pending.n, pending.amount, trust.trust_tier FROM "
        "(SELECT COUNT(*) AS n, SUM(actual_cost_micro) AS amount FROM "
        "(SELECT actual_cost_micro FROM tr_settle_outbox@{FORCE_INDEX=tr_settle_outbox_workspace_status} "
        "WHERE workspace_id=@ws AND status IN ('pending', 'dead') LIMIT 1001)) AS pending "
        "CROSS JOIN (SELECT trust_tier FROM tr_credit_balance "
        "WHERE workspace_id=@ws AND shard=0 AND trust_latched_at IS NULL "
        "AND COALESCE(ARRAY_LENGTH(billing_pause_causes), 0)=0) AS trust",
        {"ws": workspace_id}, {"ws": param_types.STRING},
    )


def read_admission(database: Any, workspace_id: str, *,
                   deadline_seconds: float = READ_DEADLINE_SECONDS) -> Admission:
    """``deadline_seconds`` is the RPC deadline. Money admission keeps 500 ms;
    the shadow observer passes a generous one and applies its own install
    cut-off, so its slow tail never ends as a Spanner client deadline error."""
    rows = _snapshot_rows(database, admission_statement(workspace_id), "admission", deadline_seconds)
    if len(rows) != 1 or rows[0][0] > ROW_LIMIT:
        raise ValueError("admission unavailable")
    count, amount, tier = rows[0]
    if type(count) is not int or count < 0 or type(tier) is not int:
        raise ValueError("admission unavailable")
    if count == 0 and amount is None:
        amount = 0
    if type(amount) is not int or not 0 <= amount <= (1 << 63) - 1:
        raise ValueError("admission unavailable")
    return Admission(amount, tier)


# Fixed primary keys; one record per standalone billing database/authority.
HEALTH_KIND = "settle_drain_control"
HEALTH_ID = "fleet-v1"
HOUSEKEEPING_ID = "housekeeping-v1"
HEALTH_PUBLISH_ID = "health-publish-v1"
HEALTH_ROW_LIMIT = 10_000


def control_statement(identity: str) -> tuple[str, dict[str, Any], dict[str, Any]]:
    return ("SELECT body FROM tr_entities WHERE kind=@kind AND id=@id",
            {"kind": HEALTH_KIND, "id": identity},
            {"kind": param_types.STRING, "id": param_types.STRING})


# The health publisher's backlog read gets a longer deadline than the money
# reads. It reads the head of tr_settle_outbox_unresolved, a sparse index that
# every pending-to-done settle deletes an entry from, and the database keeps
# deleted versions for its whole version retention period (seven days in
# production until 2026-11-29, one day since, once garbage collection catches
# up). The read steps over all of them however small the live backlog
# is: on 2026-11-29 it scanned under one live row and spent about 0.3 CPU-
# seconds an execution, so the 500 ms cut timed out tens of times an hour and
# tripped the Spanner API-failure alert. A slow read now publishes evidence
# observed at its START (so it is never fresher than it is), instead of none;
# 1.5 s plus the 2 s publish interval stays inside the 5 s health freshness.
HEALTH_BACKLOG_READ_SECONDS = 1.5
HEALTH_BACKLOG_REQUEST_TAG = "tr_async_drain_backlog"


def unresolved_statement() -> tuple[str, dict[str, Any], dict[str, Any]]:
    # Sparse covering index includes old rows without workspace ownership, dead
    # rows and active leases. A sentinel makes truncation explicitly unhealthy.
    return (
        "SELECT unresolved_at, actual_cost_micro, status FROM tr_settle_outbox"
        "@{FORCE_INDEX=tr_settle_outbox_unresolved} "
        "WHERE unresolved_at IS NOT NULL ORDER BY unresolved_at LIMIT @limit",
        {"limit": HEALTH_ROW_LIMIT + 1}, {"limit": param_types.INT64},
    )


# Admission requires the published p95 age to be at most this (eligible() and
# decode_health() in services/async_settle.py).
HEALTH_P95_LIMIT_SECONDS = 5
# Healthy-worker completion objective with alerting (docs/design/async-settle-outbox-v1.md):
# write one counter line per winning publication when confirmed oldest unresolved
# pending age exceeds 60 s (infra/settle_outbox_age_alerts.tf).
HEALTH_OLDEST_ALERT_SECONDS = 60
# The longest grace a settle intent's writer gives its own inline settle before
# the drain may take the row: routes/internal/gateway.py enqueues its two-commit
# and fast-path pilot intents due 60 s after it writes them. A row due sooner
# is read as due; a row written due later still counts from 60 s.
INLINE_GRACE_SECONDS = 60
GRACE_ROW_LIMIT = 100
# Explicit per-publication cap for the alert's separate extra inline-grace
# lookup covering (66 s, 121 s], beyond admission's 5-to-66 s lookup.
ALERT_GRACE_ROW_LIMIT = 100


def grace_statement(since: str, until: str) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """Unresolved rows that may still be in their inline grace, created in [since, until).

    A non-async pending row the drain has neither attempted nor parked: a failed
    apply counts an attempt, and both a failure and a park write last_error.
    The range is on the unresolved index; the other columns come from the base
    rows of that range only.
    """
    return (
        "SELECT unresolved_at, next_attempt_at FROM tr_settle_outbox"
        "@{FORCE_INDEX=tr_settle_outbox_unresolved} "
        "WHERE unresolved_at IS NOT NULL AND unresolved_at >= @since AND unresolved_at < @until "
        "AND status='pending' AND async_version IS NULL AND attempts=0 AND last_error IS NULL "
        "ORDER BY unresolved_at LIMIT @limit",
        {"since": since, "until": until, "limit": GRACE_ROW_LIMIT},
        {"since": param_types.TIMESTAMP, "until": param_types.TIMESTAMP, "limit": param_types.INT64},
    )


# The note the settle drain parks a leased intent with while the fast path has
# not decided its terminal (settle_outbox_drain._LEASED_UNDECIDED_PARK_NOTE,
# held equal by a test). Any later failure or other park of the row writes a
# different last_error.
LEASED_WAIT_NOTE = "fast path undecided"
# The drain parks such an intent only while it is at most this old
# (settle_outbox_apply._LEASED_UNDECIDED_MAX_AGE_SECONDS), and for at most
# this long at a time (settle_outbox_drain._LEASED_UNDECIDED_PARK_SECONDS).
LEASED_WAIT_MAX_AGE_SECONDS = 3 * 3600
LEASED_WAIT_PARK_SECONDS = 300
LEASED_WAIT_ROW_LIMIT = 100
# Explicit per-publication cap for the alert's separate leased-wait lookup
# covering (60 s, 11101 s] when admission did not run its own (p95 <= 5 s).
ALERT_LEASED_WAIT_ROW_LIMIT = 100
# Explicit small clock-skew tolerance applied to the snapshot's own read
# timestamp when deciding whether a pending row arrived during the read.
ALERT_SNAPSHOT_SKEW_TOLERANCE_SECONDS = 0.05


def leased_wait_statement(since: str, until: str) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """Unresolved rows parked for the fast path's decision, created in [since, until).

    A pending row whose last_error is the drain's note for an undecided leased
    intent. As for the grace rows, the range is on the unresolved index and
    the other columns come from the base rows of that range only.
    """
    return (
        "SELECT next_attempt_at, unresolved_at FROM tr_settle_outbox"
        "@{FORCE_INDEX=tr_settle_outbox_unresolved} "
        "WHERE unresolved_at IS NOT NULL AND unresolved_at >= @since AND unresolved_at < @until "
        "AND status='pending' AND last_error=@note "
        "ORDER BY unresolved_at LIMIT @limit",
        {"since": since, "until": until, "note": LEASED_WAIT_NOTE, "limit": LEASED_WAIT_ROW_LIMIT},
        {"since": param_types.TIMESTAMP, "until": param_types.TIMESTAMP, "note": param_types.STRING,
         "limit": param_types.INT64},
    )


def _timestamp(value: Any) -> float:
    """Seconds since the epoch of a stored timestamp; a naive one is refused."""
    import datetime as dt

    stamp = value if isinstance(value, dt.datetime) else dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("naive timestamp")
    return stamp.timestamp()


def _iso_utc(seconds: float) -> str:
    import datetime as dt

    return dt.datetime.fromtimestamp(seconds, dt.UTC).isoformat().replace("+00:00", "Z")


def _read_grace_due(
    reader: Any,
    observed: float,
    since_age: float,
    until_age: float,
    *,
    limit: int = GRACE_ROW_LIMIT,
) -> dict[float, list[float]] | None:
    """Read inline-grace due ages for rows created in [observed - since_age, observed - until_age).

    Returns None on read failure so admission keeps creation ages and the alert
    marks unverified pending rows inconclusive.
    """
    import time

    started = time.monotonic()
    try:
        sql, params, types = grace_statement(
            _iso_utc(observed - since_age),
            _iso_utc(observed - until_age),
        )
        if limit != params["limit"]:
            params = {**params, "limit": limit}
        rows = _query(reader, (sql, params, types))
    except Exception as error:  # any failure: publish the creation ages, never no record
        _report_read_failure("drain_grace", error, started)
        return None
    due: dict[float, list[float]] = {}
    for row in rows:
        try:
            created, next_attempt = row
            start = _timestamp(created)
            # Never before creation: a row's due age is at most its creation age.
            due_at = max(start, min(_timestamp(next_attempt), start + INLINE_GRACE_SECONDS))
        except (TypeError, ValueError, AttributeError, OverflowError):
            continue  # an unreadable row keeps its creation age
        # Keyed by the creation age exactly as the caller computed it, so this
        # replaces one of the equal ages, whichever row it was.
        due.setdefault(observed - start, []).append(max(0.0, observed - due_at))
    return due


def _admission_ages_from_due(
    reader: Any,
    observed: float,
    ages: list[float],
) -> tuple[list[float], dict[float, list[float]] | None, _LookupState]:
    """Admission's inline-grace adjustment, matching main's query, cap and failure boundary."""
    if len(ages) > HEALTH_ROW_LIMIT:
        return ages, None, "not_checked"
    span = INLINE_GRACE_SECONDS + HEALTH_P95_LIMIT_SECONDS + 1
    in_range = sum(HEALTH_P95_LIMIT_SECONDS < age <= span for age in ages)
    if in_range == 0:
        return ages, None, "empty"
    if in_range > GRACE_ROW_LIMIT:
        return ages, None, "capped"
    due = _read_grace_due(reader, observed, span, HEALTH_P95_LIMIT_SECONDS, limit=GRACE_ROW_LIMIT)
    if due is None:
        return ages, None, "failed"
    alert_copy = {age: list(values) for age, values in due.items()}
    out = []
    for age in ages:
        replacements = due.get(age)
        out.append(replacements.pop() if replacements else age)
    return out, alert_copy, "ok"


def _ages_from_due(reader: Any, observed: float, ages: list[float]) -> list[float]:
    """The unresolved ages, with a row in its inline grace counted from when it falls due.

    A row is in its grace while it is not an async row, is pending, and the drain
    has neither attempted nor parked it: its writer settles it inline and gave
    the drain the row only from next_attempt_at, at most INLINE_GRACE_SECONDS
    after writing it. Until then its age is not drain lag, so it counts from
    that due time instead of from its creation. Every other row, dead, retried
    and parked ones included, keeps its creation age.

    Only a row whose creation age is over HEALTH_P95_LIMIT_SECONDS and at most
    INLINE_GRACE_SECONDS + HEALTH_P95_LIMIT_SECONDS (plus a second's margin) can
    be over the limit by creation age but not by due age; younger rows are under
    it either way and older ones over it. So the base rows are read only for
    that range, and only when it holds at least one and at most GRACE_ROW_LIMIT
    rows (the same snapshot's backlog says how many); with more, every age
    stays a creation age. A truncated backlog cannot say how many, and its
    record is incomplete and never admits, so it is not read. If the read
    fails, every age stays a creation age too: the evidence before this read
    existed, and a record still goes out.
    """
    return _admission_ages_from_due(reader, observed, ages)[0]


def _read_leased_waits(
    reader: Any,
    observed: float,
    since_age: float,
    until_age: float,
    *,
    limit: int = LEASED_WAIT_ROW_LIMIT,
) -> dict[float, list[float | None]] | None:
    """Read leased-wait due ages for rows created in [observed - since_age, observed - until_age)."""
    import time

    margin = 1
    started = time.monotonic()
    try:
        sql, params, types = leased_wait_statement(
            _iso_utc(observed - since_age),
            _iso_utc(observed - until_age),
        )
        if limit != params["limit"]:
            params = {**params, "limit": limit}
        rows = _query(reader, (sql, params, types))
    except Exception as error:  # any failure: publish the ages as counted, never no record
        _report_read_failure("drain_leased_wait", error, started)
        return None
    # By creation age, exactly as the caller computed it: None leaves the row
    # out, a number is its age from when its park fell due.
    waits: dict[float, list[float | None]] = {}
    for row in rows:
        try:
            next_attempt, created = row
            start, due_at = _timestamp(created), _timestamp(next_attempt)
        except (TypeError, ValueError, AttributeError, OverflowError):
            continue  # an unreadable row keeps its age
        if due_at < start or due_at > observed + LEASED_WAIT_PARK_SECONDS + margin:
            continue  # not a park the drain makes for an undecided intent
        waits.setdefault(observed - start, []).append(None if due_at > observed else observed - due_at)
    return waits


def _admission_ages_past_leased_waits(
    reader: Any,
    observed: float,
    ages: list[float],
    counted: list[float],
) -> tuple[list[float], dict[float, list[float | None]] | None, _LookupState]:
    """Admission's leased-wait adjustment, matching main's query, cap and failure boundary."""
    if len(ages) > HEALTH_ROW_LIMIT:
        return counted, None, "not_checked"
    margin = 1
    span = LEASED_WAIT_MAX_AGE_SECONDS + LEASED_WAIT_PARK_SECONDS + margin
    in_range = sum(HEALTH_P95_LIMIT_SECONDS < age <= span for age in ages)
    if in_range == 0:
        return counted, None, "empty"
    if in_range > LEASED_WAIT_ROW_LIMIT:
        return counted, None, "capped"
    waits = _read_leased_waits(
        reader, observed, span, HEALTH_P95_LIMIT_SECONDS, limit=LEASED_WAIT_ROW_LIMIT,
    )
    if waits is None:
        return counted, None, "failed"
    alert_copy = {age: list(values) for age, values in waits.items()}
    out = []
    for age, count in zip(ages, counted, strict=True):
        waiting = waits.get(age)
        # count == age: of equal creation ages, not the one the grace recounted.
        if waiting and count == age:
            late = waiting.pop()
            if late is not None:
                out.append(late)
        else:
            out.append(count)
    return out, alert_copy, "ok"


def _ages_past_leased_waits(
    reader: Any,
    observed: float,
    ages: list[float],
    counted: list[float],
) -> list[float]:
    """The counted ages without the rows that wait on the fast path, not on the drain.

    ``ages`` are the creation ages and ``counted`` the same rows' ages after
    the inline grace (_ages_from_due), in the same order.

    A leased intent's terminal is decided by the fast path. Until it is, the
    drain asks, parks the row with LEASED_WAIT_NOTE and asks again when the
    park falls due: the row's age is then the fast path's time, not drain
    lag, and after an owner crash it can be hours. So a row parked with that
    note is left out of the percentiles until its park falls due, and from
    then counts from that due time, which is the drain's own lag in asking
    again. It is left out rather than counted as zero, so it cannot lower a
    percentile the other rows set. The row still counts in the backlog, the
    frozen amount and the oldest age, and its workspace's own admission still
    counts its amount.

    The exception is bounded three ways. Only a row the drain itself would
    still park: created at most LEASED_WAIT_MAX_AGE_SECONDS (plus its last
    park and a second's margin) ago, and due at most LEASED_WAIT_PARK_SECONDS
    (plus the margin) ahead; a row parked for longer, or due before it was
    written, keeps its creation age. Only when the backlog has at most
    LEASED_WAIT_ROW_LIMIT rows created in that range, whatever they are: with
    more, every age stands, so a fast path that decides nothing for many
    requests still closes admission. And only when it could turn the gate:
    the caller reads these rows when the p95 is over the limit without them.
    A truncated backlog is not read, and if the read fails every age stands:
    a record still goes out.
    """
    return _admission_ages_past_leased_waits(reader, observed, ages, counted)[0]


def _classify_unresolved_age_for_alert(
    reader: Any,
    *,
    observed: float,
    read_ts_ns: int | None,
    read_after: float,
    ages: list[float],
    statuses: list[Any],
    stamps: list[float | None],
    adm_grace_due: dict[float, list[float]] | None,
    adm_grace_state: _LookupState,
    adm_waits: dict[float, list[float | None]] | None,
    adm_waits_state: _LookupState,
) -> tuple[float | None, bool]:
    """Classify the snapshot for the 60 s overdue alert without altering admission.

    Called only after every published admission field is fixed. Reuses
    admission's grace and leased-wait results where admission already queried
    the range, and runs separate lookups with their own explicit caps
    (ALERT_GRACE_ROW_LIMIT for the (66 s, 121 s] grace range past admission's,
    and ALERT_LEASED_WAIT_ROW_LIMIT for (60 s, 11101 s] leased waits when
    admission did not check leased waits). Any failure or cap here marks only
    the unverified pending rows inconclusive.
    """
    truncated = len(ages) > HEALTH_ROW_LIMIT
    inconclusive = truncated
    fallback_read_at = max(observed, read_after)
    if read_ts_ns is not None:
        snap_ts = read_ts_ns / 1_000_000_000
        if snap_ts <= fallback_read_at + HEALTH_BACKLOG_READ_SECONDS:
            alert_read_at = snap_ts + ALERT_SNAPSHOT_SKEW_TOLERANCE_SECONDS
        else:
            alert_read_at = fallback_read_at
    else:
        alert_read_at = fallback_read_at

    pending_alert_ages: list[float | None] = []
    for status, stamp in zip(statuses, stamps, strict=True):
        if type(status) is not str or status not in ("pending", "dead"):
            inconclusive = True
            pending_alert_ages.append(None)
        elif status != "pending":
            pending_alert_ages.append(None)
        elif stamp is None:
            inconclusive = True
            pending_alert_ages.append(None)
        else:
            raw_age = observed - stamp
            if raw_age < 0:
                if stamp <= alert_read_at:
                    pending_alert_ages.append(0.0)
                else:
                    inconclusive = True
                    pending_alert_ages.append(None)
            elif stamp <= 0:
                inconclusive = True
                pending_alert_ages.append(None)
            else:
                pending_alert_ages.append(raw_age)

    leased_wait_span = LEASED_WAIT_MAX_AGE_SECONDS + LEASED_WAIT_PARK_SECONDS + 1
    if truncated:
        confirmed = [age for age in pending_alert_ages if age is not None and age > leased_wait_span]
        return max(confirmed, default=None), True

    admission_span = INLINE_GRACE_SECONDS + HEALTH_P95_LIMIT_SECONDS + 1
    alert_span = INLINE_GRACE_SECONDS + HEALTH_OLDEST_ALERT_SECONDS + 1
    grace_adjusted = [False] * len(ages)

    lower_alert = [
        idx
        for idx, alert_age in enumerate(pending_alert_ages)
        if alert_age is not None and HEALTH_OLDEST_ALERT_SECONDS < alert_age <= admission_span
    ]
    upper_alert = [
        idx
        for idx, alert_age in enumerate(pending_alert_ages)
        if alert_age is not None and admission_span < alert_age <= alert_span
    ]

    def apply_grace(indices: list[int], due: dict[float, list[float]]) -> None:
        for idx in indices:
            replacements = due.get(ages[idx])
            if not replacements:
                continue
            pending_alert_ages[idx] = replacements.pop()
            grace_adjusted[idx] = True

    if lower_alert:
        if adm_grace_state == "ok" and adm_grace_due is not None:
            apply_grace(lower_alert, {age: list(values) for age, values in adm_grace_due.items()})
        else:
            for idx in lower_alert:
                pending_alert_ages[idx] = None
            inconclusive = True

    if upper_alert:
        # Strictly disjoint from admission's [observed - 66, observed - 5) range.
        upper_in_range = sum(admission_span < age <= alert_span for age in ages)
        due_upper = (
            _read_grace_due(
                reader, observed, alert_span, admission_span, limit=ALERT_GRACE_ROW_LIMIT,
            )
            if 0 < upper_in_range <= ALERT_GRACE_ROW_LIMIT
            else None
        )
        if due_upper is None:
            for idx in upper_alert:
                pending_alert_ages[idx] = None
            inconclusive = True
        else:
            apply_grace(upper_alert, due_upper)

    need_wait = [
        idx
        for idx, (alert_age, was_grace) in enumerate(zip(pending_alert_ages, grace_adjusted, strict=True))
        if (
            alert_age is not None
            and alert_age > HEALTH_OLDEST_ALERT_SECONDS
            and not was_grace
            and ages[idx] <= leased_wait_span
        )
    ]
    if need_wait:
        waits: dict[float, list[float | None]] | None
        if adm_waits_state == "ok" and adm_waits is not None:
            waits = {age: list(values) for age, values in adm_waits.items()}
        elif adm_waits_state == "not_checked":
            wait_in_range = sum(HEALTH_OLDEST_ALERT_SECONDS < age <= leased_wait_span for age in ages)
            waits = (
                _read_leased_waits(
                    reader,
                    observed,
                    leased_wait_span,
                    HEALTH_OLDEST_ALERT_SECONDS,
                    limit=ALERT_LEASED_WAIT_ROW_LIMIT,
                )
                if 0 < wait_in_range <= ALERT_LEASED_WAIT_ROW_LIMIT
                else None
            )
        else:
            waits = None
        if waits is None:
            for idx in need_wait:
                pending_alert_ages[idx] = None
            inconclusive = True
        else:
            for idx in need_wait:
                waiting = waits.get(ages[idx])
                if waiting:
                    pending_alert_ages[idx] = waiting.pop()

    confirmed = [age for age in pending_alert_ages if age is not None]
    return max(confirmed, default=None), inconclusive


def _percentile(sorted_ages: list[float], p: float) -> float:
    import math

    return sorted_ages[max(0, math.ceil(len(sorted_ages) * p) - 1)] if sorted_ages else 0.0


def _query(reader: Any, statement: tuple[str, dict[str, Any], dict[str, Any]], *,
           timeout: float = READ_DEADLINE_SECONDS, request_tag: str | None = None) -> list[Any]:
    sql, params, types = statement
    options: dict[str, str] = {"priority": "PRIORITY_LOW"}
    if request_tag is not None:
        options["request_tag"] = request_tag
    return list(reader.execute_sql(sql, params=params, param_types=types,
                timeout=timeout, retry=None, request_options=options))


def read_health(database: Any) -> dict[str, Any] | None:
    rows = _snapshot_rows(database, control_statement(HEALTH_ID), "drain_health")
    if len(rows) != 1:
        return None
    return parse_health_record(rows[0][0])


def _begin_explicitly(transaction: Any) -> None:
    """Begin explicitly so an attempt that fails anywhere can still be rolled back.

    With the SDK's inline begin, the transaction ID arrives with the first
    read's response; a read that times out first leaves the client no ID, and
    Transaction.rollback() then sends nothing (2026-11-09 02:07Z alert, when
    the read still took a lock). Beginning first costs one round trip and takes
    no locks. The store's database wrapper (configure_spanner_rpc_deadlines)
    holds the begin to the transaction's timeout_secs with the read and commit;
    the rollback keeps its own floor.
    """
    transaction.begin()


# Control-row reads take no lock. Spanner checks at commit that the row is
# unchanged since the read and aborts the commit otherwise, so each guard and
# its write still form one serializable step (google.spanner.v1 ReadLockMode).
CONTROL_READ_LOCK_MODE = TransactionOptions.ReadWrite.ReadLockMode.OPTIMISTIC
_T = TypeVar("_T")


def _run_control(database: Any, txn: Callable[[Any], _T], transaction_tag: str) -> _T:
    """One read-modify-write of a control row that leaves no lock behind.

    The drain is the row's only writer, yet the row was hot (2026-11-13 22:08Z
    alert): under the default pessimistic mode the read held a ReaderShared
    lock until the commit returned. When a commit timed out on the client,
    Session.run_in_transaction re-raised it without a rollback, so the server
    kept the transaction and its lock. Each later attempt is younger, so under
    wound-wait it waited behind that orphan past its 500 ms deadline and left
    its own, until Spanner reaped them. Now no read holds a lock between round
    trips, and whatever ends an attempt (a read, the commit or the abort budget),
    its transaction is rolled back. A rollback after a commit that did land
    fails harmlessly.
    """
    opened: list[Any] = []

    def attempt(transaction: Any) -> _T:
        opened[:] = [transaction]  # the SDK's abort retries begin a new one
        _begin_explicitly(transaction)
        return txn(transaction)

    try:
        return database.run_in_transaction(attempt, timeout_secs=READ_DEADLINE_SECONDS,
                                           transaction_tag=transaction_tag,
                                           read_lock_mode=CONTROL_READ_LOCK_MODE)
    except BaseException:
        # Out here the runner's deadline no longer applies. Without one, the
        # rollback would get the store's 20 s transaction budget; with this
        # one it gets the rollback floor (storage_gcp_io._ROLLBACK_FLOOR_SECONDS).
        spanner_rpc_budget(READ_DEADLINE_SECONDS)(_dispose_attempt)(opened)
        raise


def _dispose_attempt(opened: list[Any]) -> None:
    # Earlier attempts in one runner call ended in Aborted, which the server
    # already released. The SDK rolls back a callback's plain exception itself.
    last = opened[-1] if opened else None
    if (last is not None and getattr(last, "committed", None) is None
            and not getattr(last, "rolled_back", False)):
        _rollback_discarded_transaction(last)


def _write_control(transaction: Any, identity: str, value: dict[str, Any]) -> None:
    import datetime as dt
    import json

    transaction.insert_or_update(table="tr_entities",
        columns=("kind", "id", "body", "updated_at"),
        values=[(HEALTH_KIND, identity, json.dumps(value, allow_nan=False), dt.datetime.now(dt.UTC))])


def claim_housekeeping(database: Any) -> bool:
    return _claim_cadence(database, HOUSEKEEPING_ID, 300)


def claim_health_publish(database: Any, interval_seconds: float) -> bool:
    from trusted_router.services.async_settle import CACHE_SECONDS

    if not 0 < interval_seconds <= CACHE_SECONDS:
        raise ValueError("health publish interval must be within cache freshness")
    return _claim_cadence(database, HEALTH_PUBLISH_ID, interval_seconds)


def _claim_cadence(database: Any, identity: str, interval_seconds: float) -> bool:
    import json
    import time

    now = time.time()

    def txn(transaction: Any) -> bool:
        rows = _query(transaction, control_statement(identity))
        if rows and now - float(json.loads(rows[0][0])["observed_at"]) < interval_seconds:
            return False
        _write_control(transaction, identity, {"observed_at": now})
        return True

    # Two drains (old and new revisions in a deploy) can both read a free
    # claim; the commit check aborts the later writer, whose retry reads the
    # winner's claim, so only one of them publishes in the interval.
    return bool(_run_control(database, txn, "tr_drain_control_claim"))


def publish_health(database: Any) -> dict[str, Any]:
    """Cover unresolved work, including NULL-age rows via the epoch sentinel.

    Logical index costs even when fast mode is off: inline done INSERT 0;
    pending/dead INSERT +1; lease-only/retry/park 0; pending->dead updates
    stored status; pending->done deletes 1. The due index already incurs
    comparable maintenance on these transitions.

    The p50 and p95 ages count a row in its inline grace from when it falls
    due (_ages_from_due), and leave out a row parked for the fast path's
    decision until its park falls due (_ages_past_leased_waits); the oldest
    age is every row's creation age, and the counts and the amount are every
    row's.
    """
    import json
    import math
    import time

    observed = time.time()  # read START, never refresh old evidence on receipt
    # One snapshot for the backlog and its lookup reads: grace and leased-wait
    # rows are read as of the backlog.
    with database.snapshot(multi_use=True) as snapshot:
        rows = _query(snapshot, unresolved_statement(), timeout=HEALTH_BACKLOG_READ_SECONDS,
                      request_tag=HEALTH_BACKLOG_REQUEST_TAG)
        try:
            read_ts_ns = snapshot_read_timestamp_ns(snapshot)
        except Exception:  # noqa: BLE001 - alert metadata must never alter admission
            read_ts_ns = None
        complete = len(rows) <= HEALTH_ROW_LIMIT
        ages: list[float] = []
        statuses: list[Any] = []
        stamps: list[float | None] = []
        amount = dead = 0
        for created, micro, status in rows:
            age = observed  # Unknown age sorts as oldest, including NULL's epoch sentinel.
            if type(micro) is not int or micro < 0:
                complete, micro = False, 0
            amount += micro
            if type(status) is not str or status not in ("pending", "dead"):
                complete = False
            dead += status == "dead"
            parsed_stamp: float | None = None
            try:
                parsed = _timestamp(created)
                raw_age = observed - parsed
                if not math.isfinite(raw_age):
                    raise ValueError("invalid unresolved observation")
                parsed_stamp = parsed
                if raw_age < 0:
                    raise ValueError("invalid unresolved observation")
                age = raw_age
                # An epoch (or earlier) timestamp cannot establish a known age.
                if parsed <= 0:
                    complete = False
            except (TypeError, ValueError, AttributeError, OverflowError):
                complete, age = False, observed
            ages.append(age)
            statuses.append(status)
            stamps.append(parsed_stamp)
        counted, adm_grace_due, adm_grace_state = _admission_ages_from_due(snapshot, observed, ages)
        adm_waits: dict[float, list[float | None]] | None = None
        adm_waits_state: _LookupState = "not_checked"
        if _percentile(sorted(counted), .95) > HEALTH_P95_LIMIT_SECONDS:
            # Only then can leaving a row out turn the gate: one more read.
            counted, adm_waits, adm_waits_state = _admission_ages_past_leased_waits(
                snapshot, observed, ages, counted,
            )
        due_ages = sorted(counted)
        def percentile(p: float) -> float:
            return _percentile(due_ages, p)
        # Fix every published admission field before any alert-only lookup runs.
        value: dict[str, Any] = dict(v=1, authority="local", observed_at=observed,
                     worker_heartbeat=time.time(), complete=complete,
                     sample_count=len(ages), backlog_count=len(rows), frozen_micro=amount,
                     p50_age_seconds=percentile(.5), p95_age_seconds=percentile(.95),
                     oldest_unresolved_age_seconds=max(ages, default=0), dead_count=dead)
        if not valid_health_record(value):
            raise ValueError("invalid health publication")
        try:
            alert_oldest, alert_inconclusive = _classify_unresolved_age_for_alert(
                snapshot,
                observed=observed,
                read_ts_ns=read_ts_ns,
                read_after=value["worker_heartbeat"],
                ages=ages,
                statuses=statuses,
                stamps=stamps,
                adm_grace_due=adm_grace_due,
                adm_grace_state=adm_grace_state,
                adm_waits=adm_waits,
                adm_waits_state=adm_waits_state,
            )
        except Exception:  # noqa: BLE001 - alert classification must never alter publication
            alert_oldest, alert_inconclusive = None, True

    def txn(transaction: Any) -> bool:
        previous = _query(transaction, control_statement(HEALTH_ID))
        prior = parse_health_record(previous[0][0]) if len(previous) == 1 else None
        if prior is not None and prior["observed_at"] > observed:
            return False  # A slower old pass cannot overwrite a newer observation.
        # A newer record committed after this read aborts this commit; the
        # retry then reads it and returns above.
        _write_control(transaction, HEALTH_ID, value)
        return True

    published = bool(_run_control(database, txn, "tr_drain_health_publish"))
    logging.getLogger(__name__).debug("async_drain.health %s", json.dumps(value))
    if published:
        _emit_unresolved_age_metric(
            alert_oldest,
            inconclusive=alert_inconclusive,
            backlog_count=len(rows),
        )
    return value
