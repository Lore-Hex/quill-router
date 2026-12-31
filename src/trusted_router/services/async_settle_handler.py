"""Strict async-v1 boundary and same-snapshot synchronous reconciliation."""
from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import quote

from fastapi import HTTPException
from fastapi.responses import JSONResponse

from trusted_router import async_settle_timing as timing
from trusted_router import billing_snapshot as billing
from trusted_router.async_settle_ticket import TicketClaims, verify_lookup_ticket, verify_ticket
from trusted_router.config import Settings
from trusted_router.errors import ExpectedHTTPException, api_error, expected_api_error
from trusted_router.provider_contracts import (
    openai_lowered_ultrafast,
    provider_input_excludes_cache,
)
from trusted_router.services import shape_counts
from trusted_router.services.async_settle import CACHE_SECONDS, Runtime, admission_cap
from trusted_router.services.settle_activity import SettleActivity, parse_activity
from trusted_router.services.settle_outbox_drain import spanner_settle_outbox
from trusted_router.storage import STORE, typed_billing_store
from trusted_router.storage_errors import (
    ZeroReapIntentConflict,
    uncertain_store_error_types,
)
from trusted_router.storage_gcp_async_settle import ReservationNotOpen, enqueue
from trusted_router.storage_gcp_io import spanner_rpc_deadline
from trusted_router.storage_gcp_request_records import AuthorizationDataError
from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox, _is_already_exists
from trusted_router.storage_models import GatewayAuthorization, SettleOutboxRow
from trusted_router.types import SettleOrigin

if TYPE_CHECKING:
    from trusted_router.services.fastpath_marked import Budget
    from trusted_router.services.fastpath_settle import Undecided

logger = logging.getLogger(__name__)


def metric(event: str, *, reason: str = "", value: float = 1) -> None:
    # Aggregate structured logs follow the existing billing latency plumbing.
    # No authorization/workspace/key IDs or user-supplied labels.
    logger.info("metric=async_settle_%s reason=%s value=%s", event, reason, value,
                extra={"metric": "async_settle_" + event, "reason": reason, "value": value})


def sync_required(reason: str) -> JSONResponse:
    timing.outcome("sync_required")
    metric("sync_required", reason=reason)
    return JSONResponse({"data": {"acceptance": {"status": "sync_required", "payload_hash": None,
                                               "settlement_status": None}, "reason": reason}})


def admission_reason(runtime: Runtime, workspace_id: str, pilot_cap: int, *,
                     queued_micro: int = 0) -> str:
    """Diagnostics only after eligible() denied; never confers admission."""
    cache = runtime.admission
    if cache is None or not cache.lock.acquire(blocking=False):
        return "admission_stale"
    try:
        entry = cache.entries.get(workspace_id)
        if entry == (float("-inf"), None):
            return "admission_stale"
        health = cache.health
        if health is None or health.p95_age_seconds > 5:
            return "drain_unhealthy"
        now = cache.clock()
        if (not 0 <= now - health.observed_at < CACHE_SECONDS or entry is None
                or not 0 <= now - entry[0] < CACHE_SECONDS or entry[1] is None):
            return "admission_stale"
        value = entry[1]
        cap = admission_cap(value.tier, pilot_cap)
        if cap is None:
            return "not_eligible"
        if type(value.pending_micro) is not int or value.pending_micro < 0:
            return "admission_stale"
        if value.pending_micro + queued_micro > cap:
            return "cap_exceeded"
        return "admission_stale"
    finally:
        cache.lock.release()


class SettleFrontDoorFailed(ExpectedHTTPException):
    """503 for a leased snapshot settle whose fast-path front door answered
    `failed`, and for a marked row's on either wire. Caught at the route
    boundary so one gate mark is written only when this 503 actually leaves the
    route within its time: by `deadline` where the settle moved it (a marked
    one's, by its call to the lease), else the route's own."""

    def __init__(
        self, exc: ExpectedHTTPException, *, authorization_id: str, deadline: float | None = None,
    ) -> None:
        super().__init__(status_code=exc.status_code, detail=exc.detail, headers=exc.headers)
        self.authorization_id = authorization_id
        self.deadline = deadline


UnavailableReason = Literal[
    "authorization_missing",
    "authorization_unreadable",
    "deadline_exceeded",
    "done_row_unreadable",
    "duplicate_unresolved",
    "endpoint_not_in_this_catalog",
    "enqueue_unconfirmed",
    "finish_unconfirmed",
    "lease_recorded",
    "lease_undecided",
    "refill_unattached",
    "reservation_unreadable",
    "reservation_unsettled",
    "route_deadline",
    "transient_store_error",
]


def unavailable(reason: UnavailableReason) -> ExpectedHTTPException:
    """503 + Retry-After: the gateway retries the same settlement identity.

    Its intent stays with the gateway (and the outbox, once written) until a
    200, so this is backpressure, not a lost settlement. The counted warning
    is the signal; Sentry skips the response (errors.ExpectedHTTPException).
    """
    metric("unavailable", reason=reason)
    logger.warning("async_settle.unavailable reason=%s", reason)
    return expected_api_error(503, "Persistent storage is temporarily unavailable; retry.",
                              "service_unavailable", headers={"Retry-After": "1"})


def unreadable(broken: AuthorizationDataError) -> ExpectedHTTPException:
    """The answer to a terminal whose row is not as any write leaves one: no body
    is at fault, so none is refused for good."""
    logger.error("gateway authorization %s cannot be read: %s", broken.authorization_id, broken)
    return unavailable("authorization_unreadable")


class MarkedSettleFrontDoorFailed(SettleFrontDoorFailed):
    """A marked row's, the one kind that the older wire marks too: an unmarked
    row's settle is queued there, and answers pending."""


def marked_settle_undecided(
    undecided: Undecided, authorization_id: str, *, deadline: float | None = None,
) -> ExpectedHTTPException:
    """The retry that the older wire and `sync` mode answer until the lease of a
    marked row has decided (services/fastpath_marked.py). Only one that the lease
    has durably, for it to decide, has the reason that its alert leaves out."""
    retry = unavailable("lease_recorded" if undecided.frontdoor_recorded else "lease_undecided")
    if undecided.frontdoor_failed:
        return MarkedSettleFrontDoorFailed(retry, authorization_id=authorization_id, deadline=deadline)
    return retry


@dataclass(frozen=True)
class MarkedSettle:
    """A marked row's settle that passed today's checks of a fresh one, for the
    lease to decide. `row` holds its frozen inputs, and is written nowhere."""

    authorization: GatewayAuthorization
    row: SettleOutboxRow


@dataclass(frozen=True)
class Input:
    snapshot: billing.BillingSnapshot
    terminal: billing.TerminalEnvelope
    raw: billing.RawUsage
    observed: billing.Eligibility
    ticket: str
    activity: SettleActivity | None = None


def parse(raw: bytes) -> Input:
    try:
        obj = billing.strict_json_loads(raw)
        if (not isinstance(obj, dict) or set(obj) - {"activity"} != {
                "billing_snapshot", "settlement_ticket", "raw_usage", "observed", "terminal"}
                or not isinstance(obj["settlement_ticket"], str)):
            raise ValueError("outer shape")
        return Input(billing.parse_snapshot(json.dumps(obj["billing_snapshot"])),
                     billing.parse_envelope(json.dumps(obj["terminal"])),
                     billing.RawUsage.model_validate(obj["raw_usage"]),
                     billing.parse_eligibility(json.dumps(obj["observed"])), obj["settlement_ticket"],
                     parse_activity(obj["activity"]) if "activity" in obj else None)
    except (ValueError, TypeError, OverflowError, RecursionError) as exc:
        raise api_error(400, "Invalid async settlement snapshot", "bad_request") from exc


def verify(value: Input, runtime: Runtime, kind: str, now: int) -> TicketClaims:
    try:
        claims = verify_lookup_ticket(value.ticket, runtime.ticket_keys, now)
        terminal = value.terminal.model_dump(mode="json")
        bindings = claims.model_dump(mode="json")
        if (value.terminal.terminal_kind != kind or any(
                terminal[k] != bindings[k] for k in terminal.keys() & bindings.keys())
                or value.observed.route_type != claims.route_type
                or value.observed.streamed != claims.streamed):
            raise ValueError("terminal binding")
    except (ValueError, TypeError) as exc:
        raise api_error(401, "Invalid settlement ticket", "unauthorized") from exc
    if billing.canonical_hash(value.snapshot) != claims.snapshot_hash:
        metric("hash_mismatch")
        raise api_error(400, "Invalid async settlement snapshot", "bad_request")
    return claims


def price(value: Input) -> int:
    try:
        result = billing.evaluate(value.snapshot, value.terminal.selected_endpoint,
                                  value.raw, value.observed)
        amount = result.charge_micro if value.terminal.terminal_kind == "settle" else 0
        if amount != value.terminal.charge_micro:
            metric("amount_mismatch")
            raise api_error(409, "Async settlement amount mismatch", "conflict", extra={
                "expected_cost_microdollars": amount,
                "claimed_cost_microdollars": value.terminal.charge_micro})
        if result.usage != value.terminal.usage:
            raise ValueError("usage mismatch")
        billing.validate_envelope(value.snapshot, value.terminal)
        return amount
    except (ValueError, OverflowError) as exc:
        raise api_error(400, "Invalid async settlement snapshot", "bad_request") from exc


def intent(
    value: Input, claims: TicketClaims, amount: int, *, refill: bool = False, freeze_provider_name: bool = False,
) -> SettleOutboxRow:
    """The settle's intent. With refill (the internal surface, which owns no
    payments), a settle's intent carries its auto-refill work for the
    payment-owning refill drain, as the gateway's own settle intent does on
    that surface (auto_refill_workspace_id); both handoff modes insert it."""
    terminal = value.terminal
    candidate = next(c for c in value.snapshot.candidates if c.endpoint_id == terminal.selected_endpoint)
    if len(candidate.endpoint_id) > 128 or len(candidate.model_id) > 128:
        raise api_error(400, "Invalid async settlement snapshot", "bad_request")
    usage = terminal.usage
    # The existing repair primitive interprets a cache-exclusive candidate's
    # input as uncached (Anthropic-native usage), every other's as the total
    # prompt, by the provider slug and model id of the row it reads. Map
    # conventions once at this boundary, by its rule.
    repair = dict(authorization_id=claims.authorization_id, selected_endpoint=candidate.endpoint_id,
                  actual_input_tokens=(usage.uncached_input_tokens
                                       if provider_input_excludes_cache(candidate.provider, candidate.model_id)
                                       else usage.total_prompt_tokens),
                  actual_output_tokens=usage.output_tokens, cache_read_input_tokens=usage.cache_read_tokens,
                  cache_creation_input_tokens=usage.cache_creation_tokens,
                  reasoning_tokens=usage.reasoning_tokens, route_type=claims.route_type,
                  streamed=claims.streamed)
    if value.activity is not None and terminal.terminal_kind == "settle":
        repair |= value.activity.settle_fields()
    if freeze_provider_name and terminal.terminal_kind == "settle":
        from trusted_router.services.settle_outbox_apply import settle_body_with_provider_name

        settle_body = settle_body_with_provider_name(
            repair, authorization_id=claims.authorization_id,
            model_id=candidate.model_id, selected_endpoint_id=candidate.endpoint_id)
    else:
        settle_body = json.dumps(repair, separators=(",", ":"))
    return SettleOutboxRow(
        authorization_id=claims.authorization_id, intent_kind=terminal.terminal_kind,
        settle_origin="typed", actual_cost_micro=amount, reservation_id=claims.reservation_id,
        selected_endpoint_id=candidate.endpoint_id, model_id=candidate.model_id,
        selected_usage_type="Credits", settle_body=settle_body,
        async_version=1, workspace_id=claims.workspace_id, snapshot_hash=claims.snapshot_hash,
        payload_hash=billing.canonical_hash(terminal),
        auto_refill_workspace_id=(
            claims.workspace_id if refill and terminal.terminal_kind == "settle" else None
        ),
    )


_UNSET = object()


def settlement(
    row: SettleOutboxRow, *, resolve: bool = True, _auth: Any = _UNSET,
) -> dict[str, Any]:
    status, amount = ("failed" if row.status == "release_approved" else "pending"), row.actual_cost_micro
    if resolve:
        auth = STORE.get_gateway_authorization(row.authorization_id) if _auth is _UNSET else _auth
        if auth is not None and auth.settled:
            # Authorization is written atomically with the reservation winner;
            # done alone is insufficient (a sibling or reaper can win).
            amount = auth.finalized_cost_microdollars or 0
            status = "refunded" if auth.finalization_outcome == "refunded" else "settled"
    sid = row.authorization_id + "." + row.intent_kind
    view = dict(v=1, settlement_id=sid, settlement_status=status, cost_microdollars=amount,
                status_url="/v1/settlements/" + quote(sid, safe=""),
                poll_after_ms=1000 if status == "pending" else None)
    if row.intent_kind == "refund" and status == "settled":
        view["review_required"] = True
    return view


class SettlementResponse(JSONResponse):
    """An accepted or duplicate settlement's answer, with the intent it
    answers for and its settlement view, for note_refill."""

    def __init__(self, content: Any, *, status_code: int, row: SettleOutboxRow, view: dict[str, Any]) -> None:
        super().__init__(content, status_code=status_code)
        self.row = row
        self.view = view


def response(
    row: SettleOutboxRow, *, duplicate: bool = False, resolve: bool = True, _auth: Any = _UNSET,
) -> JSONResponse:
    timing.outcome("duplicate" if duplicate else "accepted")
    view = settlement(row, resolve=duplicate and resolve, _auth=_auth)
    return SettlementResponse({"data": {"acceptance": {
        "status": "duplicate" if duplicate else "accepted", "payload_hash": row.payload_hash,
        "settlement_status": view["settlement_status"]}, "trusted_router_settlement": view}},
        status_code=202 if view["settlement_status"] == "pending" else 200, row=row, view=view)


def note_refill(result: JSONResponse) -> None:
    """Hand a settle's auto-refill check to services/refill_followups, which
    makes it once the charge is booked: an accepted settle, and one answered
    settled with a charge (finish books it in the commit that settles it, or
    its lease decided it and the lease's auditor books it). No read and no
    write: the note is in memory, and does nothing on a surface that owns no
    payments. An async settle is a customer's credit settle
    (services/async_settle.Eligibility leaves out partner billing and every
    usage type but credits)."""
    if not isinstance(result, SettlementResponse) or result.row.intent_kind != "settle":
        return
    status = result.view["settlement_status"]
    if status != "pending" and not (status == "settled" and int(result.view["cost_microdollars"] or 0) > 0):
        return
    from trusted_router.services.refill_followups import FOLLOW_UPS

    FOLLOW_UPS.note(result.row.workspace_id, result.row.authorization_id)


def note_followups(result: JSONResponse, seen: dict[str, Any]) -> None:
    """The rest of what today's settle does once it is booked
    (routes/internal/gateway._schedule_successful_settle_followups), for a
    settle answered accepted or settled with a charge: services/settle_followups
    claims its acquisition milestones, while this process's gate says they
    are due, and checks its key's budgets, each once the charge is booked. No
    read and no write here, nothing where no email is sent, and a failure is
    logged, never the answer's. `seen` is what _handle verified: the ticket's
    claims and the parsed body, which name the key and the provider."""
    try:
        if not isinstance(result, SettlementResponse) or result.row.intent_kind != "settle":
            return
        status = result.view["settlement_status"]
        claims, value = seen.get("claims"), seen.get("value")
        if claims is None or value is None:
            return
        if status != "pending" and not (status == "settled" and int(result.view["cost_microdollars"] or 0) > 0):
            return
        from trusted_router.acquisition import usage_check_due
        from trusted_router.services.settle_followups import SETTLE_FOLLOW_UPS

        row = result.row
        workspace_id = row.workspace_id or claims.workspace_id
        milestone = None
        if usage_check_due(workspace_id):
            provider = next(
                (c.provider for c in value.snapshot.candidates if c.endpoint_id == row.selected_endpoint_id), "",
            )
            milestone = (row.model_id or "", provider)
        SETTLE_FOLLOW_UPS.note(claims.key_id, workspace_id, row.authorization_id, milestone=milestone)
    except Exception as exc:  # noqa: BLE001 - best effort; the settle's answer stands
        logger.warning("async settle follow-up note failed error=%s", type(exc).__name__)


def duplicate(outbox: SpannerSettleOutbox, row: SettleOutboxRow) -> JSONResponse | None:
    timing.stop_validation()
    existing = outbox.get(row.authorization_id, row.intent_kind)
    return duplicate_response(existing, row)


def _zero_reap_generation_outstanding(row: SettleOutboxRow, auth: Any) -> bool:
    return (
        row.intent_kind == "settle"
        and auth is not None
        and bool(auth.settled)
        and auth.zero_reap_at is not None
        and auth.finalized_generation_id is None
    )


def _resolve_duplicate(
    existing: SettleOutboxRow,
    *,
    resolve: bool = True,
    reconcile: Callable[[SettleOutboxRow], JSONResponse] | None = None,
) -> JSONResponse:
    metric("duplicate")
    if not resolve:
        return response(existing, duplicate=True, resolve=False)
    auth = STORE.get_gateway_authorization(existing.authorization_id)
    if reconcile is not None and _zero_reap_generation_outstanding(existing, auth):
        return reconcile(existing)
    return response(existing, duplicate=True, resolve=True, _auth=auth)


def duplicate_response(
    existing: SettleOutboxRow | None,
    row: SettleOutboxRow,
    *,
    resolve: bool = True,
    reconcile: Callable[[SettleOutboxRow], JSONResponse] | None = None,
) -> JSONResponse | None:
    if existing is None:
        return None
    if conflicting(existing, row):
        timing.outcome("rejected")
        raise api_error(409, "Settlement intent already exists with a different payload", "conflict")
    return _resolve_duplicate(existing, resolve=resolve, reconcile=reconcile)


def conflicting(existing: SettleOutboxRow, row: SettleOutboxRow) -> bool:
    return existing.async_version != 1 or existing.payload_hash != row.payload_hash


def enqueue_outcome(
    outbox: SpannerSettleOutbox,
    row: SettleOutboxRow,
    deadline: float,
    *,
    lookup: Callable[[str, str], SettleOutboxRow | None] | None = None,
) -> tuple[str, SettleOutboxRow | None]:
    """Shared commit classification; uncertain failures remain retryable exceptions."""
    try:
        enqueue(outbox, row, deadline)
    except Exception as exc:
        return enqueue_failure(exc, outbox, row, lookup=lookup)
    return "committed", None


def enqueue_failure(
    exc: Exception,
    outbox: SpannerSettleOutbox,
    row: SettleOutboxRow,
    *,
    lookup: Callable[[str, str], SettleOutboxRow | None] | None = None,
) -> tuple[str, SettleOutboxRow | None]:
    if isinstance(exc, ReservationNotOpen):
        return "reservation_not_open", None
    if not _is_already_exists(exc):
        raise exc
    existing = (
        lookup(row.authorization_id, row.intent_kind)
        if lookup is not None
        else outbox.get(row.authorization_id, row.intent_kind)
    )
    if existing is None:
        return "unknown", None
    return ("conflict" if conflicting(existing, row) else "duplicate"), existing


def _apply_with_zero_reap(row: SettleOutboxRow) -> tuple[str, Any]:
    from trusted_router.services.settle_outbox_apply import (
        ZERO_REAP_RECORDED,
        apply_frozen_settle,
    )

    recorded: list[tuple[Any, Any]] = []
    token = ZERO_REAP_RECORDED.set(recorded)
    try:
        outcome = apply_frozen_settle(row)
    except ZeroReapIntentConflict as exc:
        raise api_error(409, str(exc), "conflict") from exc
    finally:
        ZERO_REAP_RECORDED.reset(token)
    return outcome, (recorded[-1][1] if recorded else None)


def finish(
    row: SettleOutboxRow,
    outbox: SpannerSettleOutbox | None,
    *,
    surface: str,
    origin: SettleOrigin = "sync",
) -> JSONResponse:
    from trusted_router.services.settle_outbox_apply import SETTLE_ORIGIN

    token = SETTLE_ORIGIN.set(origin)
    try:
        return _finish(row, outbox, surface=surface)
    except uncertain_store_error_types() as exc:
        raise unavailable("transient_store_error") from exc
    finally:
        SETTLE_ORIGIN.reset(token)


def _finish(row: SettleOutboxRow, outbox: SpannerSettleOutbox | None, *, surface: str) -> JSONResponse:
    from trusted_router.services.settle_outbox_apply import (
        ApplyOutcome,
        FrontDoorFailedOutcome,
        LeasedUndecidedExpiredOutcome,
        LeaseRecordedOutcome,
    )
    from trusted_router.services.settle_outbox_drain import (
        _resolve_row,
        attach_missing_refill,
        note_refill_after_apply,
    )

    assert outbox is not None
    existing = outbox.get(row.authorization_id, row.intent_kind)
    if existing is not None:
        if existing.async_version != 1 or existing.payload_hash != row.payload_hash:
            raise api_error(409, "Settlement intent already exists with a different payload", "conflict")
        row = replace(existing, lease_owner=None, leased_until=None)
        if row.status == "release_approved":
            raise api_error(409, "Settlement intent has been abandoned", "conflict")
        # An intent accepted before it carried its refill work gets it
        # before this retry answers; if that cannot be made durable, nothing
        # is applied and the gateway keeps its copy.
        if not attach_missing_refill(row, outbox, surface):
            raise unavailable("refill_unattached")
        if row.status == "done":
            auth = STORE.get_gateway_authorization(row.authorization_id)
            result = response(row, duplicate=True, _auth=auth)
            if result.status_code == 200 and not _zero_reap_generation_outstanding(row, auth):
                return result
            raise unavailable("done_row_unreadable")
    outcome, recorded_auth = _apply_with_zero_reap(row)
    if recorded_auth is not None:
        # Records and any matching unleased pending intent done-mark committed
        # atomically inside typed_record_zero_reap_settle.
        return response(row, duplicate=True, _auth=recorded_auth)
    # Before anything can fail after the booking: a resolve that raises
    # leaves no row a later pass would note.
    note_refill_after_apply(row, outcome)
    def _resolve_finish_row(target_outcome: str) -> None:
        # A direct synchronous fallback can race a new INSERT after its first read.
        # Never let its resolution mark/park a different accepted payload.
        current = outbox.get(row.authorization_id, row.intent_kind)
        if current is not None and current.payload_hash != row.payload_hash:
            raise api_error(
                409,
                "Settlement intent already exists with a different payload",
                "conflict",
            )
        _resolve_row(outbox, row, target_outcome, error_note=None)

    def _reconcile_outstanding_zero_reap() -> Any:
        # A competing zero-reap refund committed after the initial read (for
        # example after an undecided lease answer or during resolution). Write
        # the records through the one transaction before confirming completion.
        reconciled, reconcile_auth = _apply_with_zero_reap(row)
        if reconcile_auth is not None:
            return reconcile_auth
        _resolve_finish_row(reconciled)
        if reconciled == ApplyOutcome.PARK_TYPED_UNAVAILABLE:
            raise unavailable("finish_unconfirmed")
        refreshed = STORE.get_gateway_authorization(row.authorization_id)
        if (
            refreshed is None
            or not refreshed.settled
            or (refreshed.zero_reap_at is not None and refreshed.finalized_generation_id is None)
        ):
            raise unavailable("finish_unconfirmed")
        return refreshed

    check_auth_first = (
        outcome == ApplyOutcome.PARK_LEASED_UNDECIDED
        or isinstance(outcome, LeasedUndecidedExpiredOutcome)
    )
    if check_auth_first:
        # Use this pre-resolution read only to decide whether to reconcile or
        # which outcome to resolve; answer from the read taken after resolution.
        pre_auth = STORE.get_gateway_authorization(row.authorization_id)
        if _zero_reap_generation_outstanding(row, pre_auth):
            auth = _reconcile_outstanding_zero_reap()
        else:
            if pre_auth is not None and pre_auth.settled and pre_auth.zero_reap_at is not None:
                target_outcome: str = (
                    ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE
                    if row.intent_kind == "settle"
                    else ApplyOutcome.ALREADY_RELEASED_FREE
                )
            else:
                target_outcome = outcome
            _resolve_finish_row(target_outcome)
            auth = STORE.get_gateway_authorization(row.authorization_id)
            if _zero_reap_generation_outstanding(row, auth):
                auth = _reconcile_outstanding_zero_reap()
    else:
        _resolve_finish_row(outcome)
        auth = STORE.get_gateway_authorization(row.authorization_id)
        if _zero_reap_generation_outstanding(row, auth):
            if outcome == ApplyOutcome.PARK_TYPED_UNAVAILABLE:
                raise unavailable("finish_unconfirmed")
            auth = _reconcile_outstanding_zero_reap()
    result = response(row, duplicate=True, _auth=auth)
    if result.status_code != 200:
        if isinstance(outcome, LeaseRecordedOutcome):
            raise unavailable("lease_recorded")
        exc = unavailable("finish_unconfirmed")
        if row.intent_kind == "settle" and isinstance(outcome, FrontDoorFailedOutcome):
            raise SettleFrontDoorFailed(exc, authorization_id=row.authorization_id)
        raise exc
    return result


def _ticketed_row(claims: TicketClaims) -> GatewayAuthorization:
    """The ticket's authorization. One that is not there may have been marked, so
    nothing is said of its terminal, kept or not. A marked one, whose settle the
    lease's auditor records, has to agree with its ticket: the auditor holds its
    record to that, and the lease has charged it by then."""
    authorization = STORE.get_gateway_authorization(claims.authorization_id)
    if authorization is None:
        raise unavailable("authorization_missing")
    if authorization.lease_mark is not None and (
        (authorization.workspace_id, authorization.key_hash, authorization.credit_reservation_id,
         authorization.invocation_nonce)
        != (claims.workspace_id, claims.key_id, claims.reservation_id, claims.invocation_nonce)
    ):
        raise api_error(401, "Invalid settlement ticket", "unauthorized")
    return authorization


def _let_in(authorization: GatewayAuthorization, row: SettleOutboxRow) -> None:
    """Refuse a marked row's terminal, kept or not, at what the row did not let in."""
    from trusted_router.services.fastpath_settle import let_in

    if not let_in(authorization, row):
        raise api_error(401, "Invalid settlement ticket", "unauthorized")


def _ask_the_lease(
    asked: MarkedSettle, budget: Budget, *, settings: Settings, synchronous: bool,
) -> JSONResponse:
    """A marked settle's answer (docs/design/fast-admission-terminals.md section
    4.2): the lease's decision, in the shape the gateway takes from each mode, or
    a retry. It is never pending, which the gateway would take as final."""
    from trusted_router.routes.internal.gateway import (
        _already_settled_gateway_data,
        _fastpath_front_door,
    )
    from trusted_router.services import fastpath_marked

    answer: fastpath_marked.Answer | fastpath_marked.Undecided
    data = None
    try:
        answer = fastpath_marked.settle(
            _fastpath_front_door(settings), STORE, typed_billing_store(), asked.authorization, asked.row,
            origin="sync" if synchronous else "async_v1", settings=settings, budget=budget,
        )
        if synchronous and not budget.spent():
            with spanner_rpc_deadline(budget.deadline):
                data = (fastpath_marked.finished(answer.authorization, asked.row) if answer.ours
                        else _already_settled_gateway_data(answer.authorization))
    except fastpath_marked.Undecided as undecided:
        answer = undecided
    made: JSONResponse | HTTPException | None = None
    if isinstance(answer, fastpath_marked.Undecided):
        made = None if synchronous else sync_required("admission_stale")
    elif synchronous:
        made = JSONResponse({"data": data})
    elif answer.ours:
        made = response(asked.row, duplicate=True, _auth=answer.authorization)
    else:
        # The gateway asks again at once in `sync` mode, which tells it the
        # winner's facts.
        made = api_error(409, "Settlement intent already exists with a different payload", "conflict")
    if budget.spent():
        # Whatever the answer is, and once it is made: the gateway has given up on it.
        raise unavailable("deadline_exceeded")
    if isinstance(answer, fastpath_marked.Undecided) and made is None:
        raise marked_settle_undecided(answer, asked.authorization.id, deadline=budget.deadline)
    if isinstance(made, HTTPException):
        metric("rejected")
        raise made
    assert made is not None
    return made


def _handle(raw: bytes, *, kind: str, runtime: Runtime | None, settings: Settings,
           started: float, synchronous: bool = False, seen: dict[str, Any] | None = None,
           ) -> JSONResponse | MarkedSettle:
    """The absolute deadlines start before body IO/queueing, not in this worker.
    `seen` gets the verified claims and parsed body, for note_followups. A
    marked row's settle that passes the checks comes back for the lease to
    decide, outside these deadlines."""
    try:
        with spanner_rpc_deadline(started + 2):
            value = parse(raw)
            if runtime is None or runtime.signer is None:
                return sync_required("not_eligible")
            now = int(time.time())
            claims = verify(value, runtime, kind, now)
            if seen is not None:
                seen.update(claims=claims, value=value)
            shape_counts.async_settle(value, kind=kind, synchronous=synchronous)
            memory_mode = settings.async_settle_handoff_mode == "memory" and not synchronous
            memory = runtime.memory if memory_mode else None
            if getattr(STORE, "_database", None) is None:
                return sync_required("unsupported_cohort")
            outbox = None if memory_mode else spanner_settle_outbox()
            read: list[GatewayAuthorization] = []

            def ticketed_row() -> GatewayAuthorization:
                """Read once a request, and not at all by one that needs none."""
                if not read:
                    read.append(_ticketed_row(claims))
                return read[0]

            def marked_row(row: SettleOutboxRow) -> GatewayAuthorization | None:
                """The row of a terminal that nothing has kept, if it is marked."""
                held = ticketed_row()
                if held.lease_mark is None:
                    return None
                _let_in(held, row)
                return held

            def lookup(authorization_id: str, intent_kind: str) -> SettleOutboxRow | None:
                if memory_mode:
                    found = memory.get(authorization_id, intent_kind) if memory is not None else None
                else:
                    assert outbox is not None
                    found = outbox.get(authorization_id, intent_kind)
                if (found is not None and settings.fastpath_marked_settles
                        and (held := ticketed_row()).lease_mark is not None):
                    if kind == "settle":
                        # An older process's, and what it proposed says nothing of
                        # what the lease decided.
                        return None
                    _let_in(held, found)
                return found

            def finish_here(row: SettleOutboxRow) -> JSONResponse:
                # Every synchronous apply here, on this surface: an intent
                # accepted before it carried its refill work gets it first.
                return finish(
                    row,
                    outbox,
                    surface=settings.service_surface,
                    origin="sync" if synchronous else "async_v1",
                )

            reconcile_here = None if memory_mode else finish_here

            def find_duplicate(row: SettleOutboxRow) -> JSONResponse | None:
                timing.stop_validation()
                return duplicate_response(
                    lookup(row.authorization_id, row.intent_kind),
                    row,
                    resolve=not memory_mode,
                    reconcile=reconcile_here,
                )

            excluded = billing.exclusion(value.observed)
            if not synchronous and claims.route_type == "decide" and not settings.async_settle_decide_route:
                excluded = "unsupported_route"
            if openai_lowered_ultrafast(value.terminal.selected_endpoint, value.observed.service_tier):
                excluded = "service_tier"  # It owes that tier's price, not the frozen one.
            if synchronous or excluded:
                timing.stop_validation()
                existing = lookup(claims.authorization_id, kind)
                if existing is not None:
                    if (existing.async_version != 1
                            or existing.payload_hash != billing.canonical_hash(value.terminal)):
                        raise api_error(409, "Settlement intent already exists with a different payload", "conflict")
                    if synchronous:
                        metric("duplicate")
                        return finish_here(existing)
                    return _resolve_duplicate(existing, resolve=not memory_mode, reconcile=reconcile_here)
            if excluded:
                return sync_required("unsupported_cohort")
            try:
                amount = price(value)
            except HTTPException:
                # MF5: an evaluator disagreement can reject NEW acceptance, but
                # cannot reprice or invalidate a previously accepted payload.
                timing.stop_validation()
                existing = lookup(claims.authorization_id, kind)
                if (existing is not None and existing.async_version == 1
                        and existing.payload_hash == billing.canonical_hash(value.terminal)):
                    if synchronous:
                        metric("duplicate")
                        return finish_here(existing)
                    return _resolve_duplicate(existing, resolve=not memory_mode, reconcile=reconcile_here)
                raise
            row = intent(
                value, claims, amount, refill=settings.service_surface == "internal",
                freeze_provider_name=settings.fastpath_full_record,
            )
            # Expired/disabled/admission-flipped retries still resolve accepted work.
            if synchronous or now >= claims.exp or not settings.async_settle_admission_enabled:
                timing.stop_validation()
                existing = lookup(row.authorization_id, kind)
                if existing is not None:
                    result = duplicate_response(
                        existing, row, resolve=not memory_mode, reconcile=reconcile_here,
                    )
                    if synchronous and result is not None and result.status_code == 202:
                        return finish_here(existing)
                    assert result is not None
                    return result
                if not synchronous:
                    return sync_required("ticket_expired" if now >= claims.exp else "disabled")
            if synchronous:
                if settings.fastpath_marked_settles:
                    # A marked row's refund is held to its ticket too, and goes on
                    # as any: the gateway sends its refunds on the older wire.
                    marked = marked_row(row)
                    if marked is not None and kind == "settle":
                        return MarkedSettle(marked, row)
                if row.auto_refill_workspace_id is not None:
                    # The internal surface owns no payments: a settle's
                    # refill rides its intent row, and a fresh synchronous
                    # apply writes none. As the gateway's own settle there
                    # refuses when it cannot make the refill durable, this
                    # one is not made: the gateway's older-wire copy settles
                    # it with the refill attached.
                    raise unavailable("refill_unattached")
                kept = runtime.memory.get(row.authorization_id, kind) if runtime.memory is not None else None
                if kept is not None and kept.payload_hash == row.payload_hash:
                    # Accepted here and not yet in the outbox, which finish()
                    # reads after this: what the first said of its request stays.
                    row = replace(row, settle_body=kept.settle_body)
                return finish_here(row)
            if not synchronous:
                expected = claims.model_dump(mode="json")
                # Its issuer is the one of the key that signed it, which verify holds it to.
                expected.update(journal_region=runtime.effective_journal_region, epoch=runtime.epoch,
                                aud="router-settlement")
                verify_ticket(value.ticket, runtime.ticket_keys, expected, now)
                if settings.fastpath_marked_settles:
                    timing.stop_validation()
                    marked = marked_row(row)
                else:
                    marked = None
                if marked is not None:
                    # What follows protects an intent, and a marked settle writes
                    # none. Nor may its refund be one that only this process's
                    # memory holds: `sync` mode asks the lease for it.
                    if kind == "refund":
                        return sync_required("unsupported_cohort")
                    if not settings.async_settle_pilot_allows(claims.workspace_id):
                        return sync_required("not_eligible")
                    return MarkedSettle(marked, row)
                if not settings.async_settle_accept_region_allowed():
                    # The enqueue's batch DML and commit are serial round trips
                    # to the leader; outside the measured regions they cannot
                    # fit the handoff, and a timed-out attempt leaves its row
                    # locks for every retry of the same identity. Accept
                    # nothing new here; accepted work still resolves.
                    metric("region_not_accepting")
                    return find_duplicate(row) or sync_required("unsupported_cohort")
                if not settings.async_settle_pilot_allows(claims.workspace_id):
                    return find_duplicate(row) or sync_required("not_eligible")
                if not claims.async_eligible:
                    return find_duplicate(row) or sync_required("not_eligible")
                queued_micro = memory.pending(claims.workspace_id) if memory is not None else 0
                if runtime.admission is None or not timing.eligible(
                        runtime.admission, claims.workspace_id, settings.async_settle_pilot_cap_micro,
                        queued_micro=queued_micro,
                        cached_only=memory_mode):
                    return find_duplicate(row) or sync_required(admission_reason(
                        runtime, claims.workspace_id, settings.async_settle_pilot_cap_micro,
                        queued_micro=queued_micro))
            # Sync fallback also freezes before applying: identical money primitive,
            # priced with no catalog lookup (with the full record on, the intent's
            # provider display name is the catalog's). Expired tickets may create
            # only synchronous work.
            timing.stop_validation()
            deadline = started + (2 if synchronous else 0.5)
            if memory_mode:
                with timing.measure("enqueue_ms"):
                    result = memory.accept(row) if memory is not None else sync_required("handoff_unhealthy")
                timing.save_total(time.monotonic())
                return result
            assert outbox is not None
            try:
                with timing.measure("enqueue_ms"):
                    enqueue(outbox, row, deadline)
            except ReservationNotOpen:
                result = find_duplicate(row)
                if result is not None:
                    return result
                typed = typed_billing_store()
                if typed is None or row.reservation_id is None:
                    raise unavailable("reservation_unreadable") from None
                winner = typed.read_typed_reservation(row.reservation_id)
                authorization = STORE.get_gateway_authorization(row.authorization_id)
                if winner is not None:
                    if winner.get("authorization_id") != row.authorization_id:
                        raise api_error(401, "Invalid settlement ticket", "unauthorized") from None
                    if not winner.get("settled"):
                        # Do not turn an inconsistent observation into admission.
                        raise unavailable("reservation_unsettled") from None
                if authorization is not None and (authorization.workspace_id != claims.workspace_id
                                                  or authorization.key_hash != claims.key_id):
                    raise api_error(401, "Invalid settlement ticket", "unauthorized") from None
                # No async intent was accepted. The unchanged synchronous path
                # returns the confirmed sync/reaper winner on the same identity.
                return sync_required("reservation_not_open")
            except Exception as exc:
                if _is_already_exists(exc):
                    timing.stop_validation()
                    _, existing = enqueue_failure(exc, outbox, row)
                    result = duplicate_response(existing, row, reconcile=finish_here)
                    if result is not None:
                        if synchronous:
                            existing = lookup(row.authorization_id, kind)
                            assert existing is not None
                            return finish_here(existing)
                        return result
                    raise unavailable("duplicate_unresolved") from exc
                # The class only (e.g. DeadlineExceeded): never exception text,
                # which can carry request or row identifiers.
                timing.outcome("unknown")
                metric("unknown_outcome", reason=type(exc).__name__)
                # Retry exactly the same identity while handoff time remains.
                # A miss after this is still unknown; never authorize repricing.
                if time.monotonic() < deadline:
                    try:
                        with timing.measure("enqueue_ms"):
                            enqueue(outbox, row, deadline)
                    except Exception as retry_exc:
                        metric("unknown_outcome", reason=type(retry_exc).__name__)
                result = find_duplicate(row)
                if result is not None and time.monotonic() < deadline:
                    return result
                raise unavailable("enqueue_unconfirmed") from exc
            metric("accepted")
            finished = time.monotonic()
            timing.save_total(finished)
            metric("handoff_ms", value=(finished-started)*1000)
            metric("remaining_budget_ms", value=max(0, deadline-time.monotonic())*1000)
            return finish_here(row) if synchronous else response(row)
    except HTTPException:
        metric("rejected")
        raise
    except AuthorizationDataError:
        # Not the ticket's fault, which is what any other ValueError here says.
        raise
    except ValueError as exc:
        metric("rejected")
        raise api_error(401, "Invalid settlement ticket", "unauthorized") from exc


def handle(raw: bytes, *, kind: str, runtime: Runtime | None, settings: Settings,
           started: float, synchronous: bool = False) -> JSONResponse:
    entered = timing.stamp()
    with timing.handoff_scope(started, entered, enabled=not synchronous):
        try:
            seen: dict[str, Any] = {}
            result = _handle(raw, kind=kind, runtime=runtime, settings=settings,
                             started=started, synchronous=synchronous, seen=seen)
            if isinstance(result, MarkedSettle):
                from trusted_router.services.fastpath_marked import Budget

                # What follows it is the auditor's to note, with its records.
                return _ask_the_lease(
                    result, Budget(started + 2, time.monotonic), settings=settings, synchronous=synchronous)
            note_refill(result)
            note_followups(result, seen)
            # After the notes, so their time counts against the answer's.
            if time.monotonic() >= started + 2:
                raise unavailable("deadline_exceeded")
            return result
        except AuthorizationDataError as broken:
            raise unreadable(broken) from broken
        except uncertain_store_error_types() as exc:
            raise unavailable("transient_store_error") from exc
