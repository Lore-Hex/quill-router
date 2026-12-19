"""A leased authorization's terminal, as the settle route and the drain
forward it to the fast path's front door (docs/design/fast-admission-pilot.md).

The route makes the terminal durable first (today's settle-outbox intent),
then asks the front door; the drain asks again later for an intent the front
door had not decided. A marked row's settle (fastpath_marked) has no intent: the
lease is asked first, with the record that its auditor writes the rows from, and
the gateway's copy is all there is until it answers. Either way the answer is read
alike: the records say what the fast path decided, never what the route asked.
"""

from __future__ import annotations

import base64
import copy
import dataclasses
import datetime as dt
import hashlib
import json
import logging
import math
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

from trusted_router.client_context import parse_gateway_request_id
from trusted_router.services import fastpath_frontdoor as frontdoor
from trusted_router.services import fastpath_marks
from trusted_router.stage_d import billing_pricing_snapshot, frozen_pricing_text
from trusted_router.storage_models import (
    GatewayAuthorization,
    Generation,
    ProviderBenchmarkSample,
    SettleOutboxRow,
    authorization_is_synthetic,
)
from trusted_router.types import SettleOrigin, UsageType

logger = logging.getLogger("trusted_router.fastpath")

SETTLED_OUTCOMES = frozenset({"settled", "reaped_snapshot"})
REFUNDED_OUTCOMES = frozenset({"refunded", "released"})
_PARAM_TYPES = SimpleNamespace(STRING="STRING", INT64="INT64", TIMESTAMP="TIMESTAMP")


@dataclass(frozen=True)
class LeasedFinalization:
    """Pure output of finalizing a leased authorization before building DML."""

    authorization: GatewayAuthorization
    usage_type: UsageType
    generation: Generation | None
    benchmark: ProviderBenchmarkSample | None
    key_usage: int
    book_to_byok: bool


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
    # The hold was closed by another terminal: the decision is what the
    # lease's books already said (a reap, a refund, a release, or this
    # terminal's earlier try), not this terminal winning. The lease itself may
    # be open, draining or closed.
    # Read by the counts only (services/leased_wire).
    closed: bool = False
    # True when the lease recorded an uncharged zero reap (snapshot_seq 0):
    # writers record a credit refund with zero_reap_at and no generation; a
    # settle then writes its zero-cost records through
    # typed_record_zero_reap_settle.
    zero_reap: bool = False
    # The answer's snapshot when outcome is REAPED_SNAPSHOT.
    reap_snapshot: frontdoor.ReapSnapshot | None = None
    # Whether the settle that won is the one this call sent, by the SHA-256 of
    # its record; None when the answer does not say which won, or none did.
    ours: bool | None = None


REAPED_SNAPSHOT = "reaped_snapshot"


class Undecided(Exception):
    """The front door has not decided the terminal: `recorded` (acknowledged
    durably for the lease to decide, through the drain log, the owner's own
    record acknowledged after its cutoff, or a peer path that appended),
    `failed`, `invalid`, a settle that won over a refund (the settle's own
    intent records it), a settle already in the lease's books answered to a
    refund (which has no settle body to record), or no front door. The caller
    keeps the intent pending and asks again later."""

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


class SettleWon(Undecided):
    """A settle won over this refund, or had before it, at `charge`. To a row whose
    settle Python writes that is undecided: the settle's own intent records it. A
    marked row has no such intent, and its auditor writes the records."""

    def __init__(self, message: str, *, charge: int) -> None:
        super().__init__(message)
        self.charge = charge


def _read_reap(
    authorization: GatewayAuthorization,
    answer: frontdoor.Terminal | frontdoor.Disposition,
    *,
    kind: str | None = None,
    priced: int | None = None,
    closed: bool = False,
) -> Decision | None:
    """Read a reap answer from its snapshot sequence and snapshot alone.

    Returns None when the reap is undecided (no sequence, or a positive
    sequence without a snapshot, or at an endpoint that a marked row did not let
    in, whose records no read of the row would take; each of the two is logged as
    an error once per attempt).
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
            authorization.id,
            seq,
        )
        return None
    if authorization.lease_mark is not None and snapshot.endpoint not in authorization.candidate_endpoint_ids:
        logger.error(
            "fastpath leased reap at an endpoint its row did not let in authorization_id=%s snapshot_seq=%d",
            authorization.id,
            seq,
        )
        return None
    snapshot_charge = int(snapshot.charge)
    if kind is not None and priced is not None:
        logger.warning(
            "fastpath pilot terminal after a reap authorization_id=%s kind=%s cost=%d priced=%d",
            authorization.id,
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


def disposed(authorization: GatewayAuthorization, answer: frontdoor.Disposition) -> Decision | None:
    """The decision that a disposition tells of, with no generation; None for one
    still pending, which has no outcome, or told without what its records need."""
    if answer.outcome == REAPED_SNAPSHOT:
        return _read_reap(authorization, answer)
    if answer.outcome in REFUNDED_OUTCOMES:
        return Decision(success=False, charge=0, generation=None)
    if answer.outcome == "settled" and answer.cost_known:
        return Decision(success=True, charge=answer.cost, generation=None)
    return None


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


def compose_leased_finalization(
    authorization: GatewayAuthorization,
    *,
    success: bool,
    actual_microdollars: int,
    selected_usage_type: UsageType | str,
    generation: Generation | None = None,
    outcome: str | None = None,
    refund_benchmark: ProviderBenchmarkSample | None = None,
) -> LeasedFinalization:
    """Turn a leased terminal decision into the finalized authorization,
    generation, benchmark sample, and key usage without mutating inputs."""
    from trusted_router.storage_gcp_generations import SpannerGenerations

    finalized = copy.deepcopy(authorization)
    actual_usage_type = UsageType.coerce(selected_usage_type)
    finalized.record_finalization(
        success=success,
        actual_microdollars=actual_microdollars,
        selected_usage_type=actual_usage_type,
        generation=generation,
        outcome=outcome,
    )
    benchmark = (
        # A reaped snapshot is no measured request: no benchmark, as the
        # reaper writes none.
        None
        if outcome == REAPED_SNAPSHOT
        else SpannerGenerations.benchmark_sample(generation)
        if success and generation is not None
        else refund_benchmark if not success else None
    )
    key_usage = int(actual_microdollars) if success else 0
    return LeasedFinalization(
        authorization=finalized,
        usage_type=actual_usage_type,
        generation=generation,
        benchmark=benchmark,
        key_usage=key_usage,
        book_to_byok=actual_usage_type == UsageType.BYOK,
    )


def _recorded_generation(generation: Generation | None, *, booked_success: bool, booked: int) -> Generation | None:
    recorded = generation if booked_success else None
    if recorded is not None and recorded.total_cost_microdollars != booked:
        recorded = dataclasses.replace(recorded, total_cost_microdollars=booked)
    return recorded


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


def finished_at(authorization: GatewayAuthorization, generation: Generation | None) -> str:
    """When a settle ended: the row's time and what the settle says elapsed. The
    auditor writes the generation itself at the row's time, as Python does."""
    from trusted_router.storage_gcp_generation_records import _timestamp
    from trusted_router.storage_gcp_request_records import _payload_timestamp

    ended = _timestamp(authorization.created_at)
    if (
        generation is not None
        and generation.elapsed_milliseconds is not None
        and generation.elapsed_milliseconds > 0
    ):
        try:
            ended = ended + dt.timedelta(milliseconds=int(generation.elapsed_milliseconds))
        except OverflowError:
            # An elapsed time past what a timestamp holds, which the settle's
            # schema allows: the row's own time, the same on every path.
            pass
    return str(_payload_timestamp(ended))


def full_record_v1(
    authorization: GatewayAuthorization,
    *,
    generation: Generation | None,
    charge: int,
    usage_type: UsageType | str,
) -> bytes:
    """Version 1 full record for a leased settle: the exact values Python's
    statements would bind if the lease books ``charge``, with fixed fields in a
    fixed order and times derived from the row and settle rather than the clock."""
    from trusted_router.storage_gcp_analytics_outbox import SpannerAnalyticsOutbox
    from trusted_router.storage_gcp_generation_records import generation_insert_statement
    from trusted_router.storage_gcp_operational_analytics_outbox import (
        SpannerOperationalAnalyticsOutbox,
    )
    from trusted_router.storage_gcp_request_records import (
        _payload_timestamp,
        gateway_authorization_settled_statement,
    )

    booked = int(charge)
    ended = finished_at(authorization, generation)
    recorded = _recorded_generation(generation, booked_success=True, booked=booked)
    if recorded is not None:
        recorded = dataclasses.replace(recorded, created_at=ended)
    composed = compose_leased_finalization(
        authorization,
        success=True,
        actual_microdollars=booked,
        selected_usage_type=usage_type,
        generation=recorded,
    )
    _, auth_params, _ = gateway_authorization_settled_statement(_PARAM_TYPES, composed.authorization)
    authorization_record = {
        "authorization_id": auth_params["authorization_id"],
        "payload": auth_params["payload"],
        "finalization_outcome": auth_params["finalization_outcome"],
        "finalized_cost_microdollars": auth_params["finalized_cost_microdollars"],
        "gateway_request_id": auth_params["gateway_request_id"],
    }
    generation_record: dict[str, Any] | None = None
    activity_record: dict[str, Any] | None = None
    if composed.generation is not None:
        _, gen_params, _ = generation_insert_statement(
            _PARAM_TYPES, composed.generation, terminal_at=None,
        )
        generation_record = {
            "generation_id": gen_params["generation_id"],
            "workspace_id": gen_params["workspace_id"],
            "key_hash": gen_params["key_hash"],
            "created_at": str(_payload_timestamp(gen_params["created_at"])),
            "payload": gen_params["payload"],
        }
        _, activity_params, _ = SpannerOperationalAnalyticsOutbox(
            None, _PARAM_TYPES,
        ).activity_insert_statement(composed.generation)
        activity_record = {
            "shard": activity_params["shard"],
            "event_id": activity_params["event_id"],
            "event_kind": activity_params["event_kind"],
            "payload": activity_params["payload"],
        }
    benchmark_record: dict[str, Any] | None = None
    if composed.benchmark is not None:
        _, benchmark_params, _ = SpannerAnalyticsOutbox(None, _PARAM_TYPES).enqueue_statement(
            composed.benchmark,
        )
        benchmark_record = {
            "shard": benchmark_params["shard"],
            "event_id": benchmark_params["event_id"],
            "payload": benchmark_params["payload"],
        }
    key_usage_record: dict[str, Any] | None = None
    if composed.key_usage > 0:
        key_usage_record = {
            "key_hash": composed.authorization.key_hash,
            "amount": composed.key_usage,
            "book_to_byok": composed.book_to_byok,
        }
    return json.dumps(
        {
            "v": 1,
            "boot": boot_binding(authorization.stage_d_boot_kid, authorization_id=authorization.id),
            "kind": "settle",
            "authorization_id": authorization.id,
            "workspace_id": authorization.workspace_id,
            "key_hash": authorization.key_hash,
            "reservation_id": authorization.credit_reservation_id,
            "charge": booked,
            "estimate": int(authorization.estimated_microdollars),
            "usage_type": str(composed.usage_type),
            "finished_at": ended,
            "authorization": authorization_record,
            "generation": generation_record,
            "activity": activity_record,
            "benchmark": benchmark_record,
            "key_usage": key_usage_record,
        },
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


# A full record above this goes as today's short record, since the front door
# refuses a body past 4 MiB (fastpath/internal/frontdoor/http.go, maxBody) and
# base64 makes 2 MiB some 2.7 MiB, which leaves room for the rest of the body.
# A settle's fields have no limit of their own that keeps it under.
FULL_RECORD_MAX_BYTES = 2 << 20


def record_or_short(authorization_id: str, make: Callable[[], bytes]) -> bytes | None:
    """The full record that `make` makes, or None when it cannot be made: the
    settle then goes as today's short one (forward_terminal). Only the record
    comparer reads the full one, so no charge waits for it."""
    try:
        return make()
    except Exception as failed:  # noqa: BLE001 - whatever it is, the settle goes on
        # Its class alone: what it says can quote the request.
        logger.error(
            "fastpath full record not made, sent short authorization_id=%s error=%s",
            authorization_id,
            type(failed).__name__,
        )
        return None


def marked_record(authorization: GatewayAuthorization, *, generation: Generation | None, charge: int) -> bytes:
    """The full record of a marked row's settle. The lease's auditor writes the
    rows from it and has nothing else to, so one it would not write by is never
    sent, short or whole: the lease would have charged it by then. Raises
    Undecided, and no body is at fault."""
    try:
        wrong = _unrecordable(authorization, generation)
        if wrong is None:
            full = full_record_v1(authorization, generation=generation, charge=charge, usage_type=UsageType.CREDITS)
            if len(full) <= FULL_RECORD_MAX_BYTES:
                return full
            wrong = f"{len(full)} bytes"
    except Exception as failed:  # noqa: BLE001 - whatever it is, the lease is not asked
        # Its class alone: what it says can quote the request.
        wrong = type(failed).__name__
    logger.error("fastpath marked settle has no record to write by authorization_id=%s why=%s", authorization.id, wrong)
    raise Undecided(f"settle: no record for the auditor to write by ({wrong})")


_END_OF_LIFE = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d{6})?(Z|[+-]\d\d:\d\d)", re.ASCII)


def _unrecordable(authorization: GatewayAuthorization, generation: Generation | None) -> str | None:
    """What the auditor would refuse a settle's record for, of the row and of the
    generation: what it holds a marked admission and what served it to, by the
    record alone (holdAdmission, holdCandidates and record in
    fastpath/internal/auditor/compare_record.go). Every marked admission writes
    all of it, so this is a row gone wrong, or an intent that is not the row's. What
    its read holds already (storage_gcp_request_records._not_as_written) is left out,
    and what the front door holds to the envelope (row_of).
    scripts/fastpath/marked_row_vectors.py holds the two to each other."""
    prices = billing_pricing_snapshot(authorization)
    prompt, output = authorization.stage_d_prompt_tokens, authorization.stage_d_max_output_tokens
    held = {
        "pricing_snapshot": authorization.stage_d_reason == "ok" and prices is not None
        and frozen_pricing_text(prices) == authorization.pricing_snapshot,
        "stage_d_tokens": prompt is not None and prompt >= 0 and output is not None and output > 0,
        "gateway_request_id": authorization.gateway_request_id is None
        or parse_gateway_request_id(authorization.gateway_request_id) is not None,
        "stage_d_boot_kid": bool(authorization.stage_d_boot_kid),
        "fastpath_end_of_life": _is_end_of_life(authorization.fastpath_end_of_life or ""),
        # Beside what billing_pricing_snapshot takes no row with (admittedAtNone).
        "amounts": not authorization.key_reserved_microdollars and not authorization.rampart_fee_basis_points,
        "generation": generation is not None and generation.usage_type == UsageType.CREDITS
        and f"{generation.model}@{generation.provider}/prepaid" in authorization.candidate_endpoint_ids,
        # Those of the settle's body are in the generation's.
        "numbers": _numbers_fit(vars(authorization)) and _numbers_fit(vars(generation)),
    }
    return next((name for name, holds in held.items() if not holds), None)


def _numbers_fit(value: Any) -> bool:
    """Whether a row can hold every number in it: a whole one that is an INT64, and a
    float that JSON has. The commit that writes the rows can fail on any other."""
    if isinstance(value, int):
        return -(2**63) <= value < 2**63
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, dict):
        value = value.values()
    return not isinstance(value, Iterable) or isinstance(value, str | bytes) or all(map(_numbers_fit, value))


def let_in(authorization: GatewayAuthorization, intent: SettleOutboxRow) -> bool:
    """Whether a marked row let in the endpoint that an intent says served its
    request, with the model and the payment beside it. What an intent becomes is
    made of all three, and the row is all that the auditor has to hold it to."""
    return intent.selected_usage_type == UsageType.CREDITS.value and any(
        pair == (intent.selected_endpoint_id, intent.model_id)
        for pair in zip(authorization.candidate_endpoint_ids, authorization.candidate_model_ids, strict=True))


def row_of(authorization: GatewayAuthorization, *, every: bool) -> dict[str, Any] | None:
    """What a row says of its hold beside the envelope on it, which only a front
    door can open: it acts on none that was sealed for another row, or for this one
    as it was not admitted. A marked row always says it, and `every` other says its
    admission while settles can be marked (FrontDoorClient.names_every_row), since
    the envelope on it can be a marked one's."""
    unmarked = authorization.lease_mark is None
    if unmarked and not every:
        return None
    admitted = fastpath_marks.admission(
        authorization_id=authorization.id, reservation_id=authorization.credit_reservation_id or "",
        workspace_id=authorization.workspace_id, key_hash=authorization.key_hash,
        idempotency_key=authorization.idempotency_key or "", fingerprint=authorization.idempotency_fingerprint or "",
        estimate=authorization.estimated_microdollars)
    if unmarked:
        return {"Admission": admitted, "Unmarked": True}
    return {"Admission": admitted, "Lease": str(authorization.lease_id), "EndOfLife": str(authorization.fastpath_end_of_life)}


def _is_end_of_life(text: str) -> bool:
    """Whether it is a time as both that admit a request write one (endsAt)."""
    try:
        return _END_OF_LIFE.fullmatch(text) is not None and (
            dt.datetime.fromisoformat(text.replace("Z", "+00:00")).isoformat().replace("+00:00", "Z") == text)
    except ValueError:
        return False


def forward_terminal(
    client: frontdoor.FrontDoorClient | None,
    authorization: GatewayAuthorization,
    *,
    success: bool,
    charge: int,
    generation: Generation | None,
    full: bytes | None = None,
    origin: SettleOrigin | None = None,
    budget: frontdoor.CallersBudget | None = None,
) -> Decision:
    """The terminal sent to the front door and its answer read as a decision.
    A settle goes with `full` and its `origin`, or with today's short record
    and no origin: when `full` is None, or past FULL_RECORD_MAX_BYTES. `budget`
    is the caller's, which the time a settle is with its lease is no part of.
    Raises Undecided when the fast path has not decided it."""
    if client is None:
        raise Undecided("no front door")
    envelope, row = str(authorization.fastpath_envelope), row_of(authorization, every=client.names_every_row)
    kind = "settle" if success else "refund"
    sent: bytes | None = None
    money = {"charge": charge, "estimate": int(authorization.estimated_microdollars)}
    try:
        if success:
            if full is not None and len(full) > FULL_RECORD_MAX_BYTES:
                # The same bytes from every path, so every path does the same.
                logger.warning(
                    "fastpath full record too large, sent short authorization_id=%s bytes=%d",
                    authorization.id,
                    len(full),
                )
                full = None
            if full is None:
                full, origin = full_record(authorization, generation=generation, charge=charge), None
            sent = hashlib.sha256(full).digest()
            terminal = client.settle(
                envelope=envelope, charge=charge, full=full, money=money, origin=origin, row=row, budget=budget)
        else:
            # The drain log may have nothing else to read the boot from.
            boot = boot_binding(authorization.stage_d_boot_kid, authorization_id=authorization.id)
            terminal = client.refund(envelope=envelope, money={**money, "boot": boot}, row=row)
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
                authorization,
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
            if terminal.kind != "settle":
                # It names no winner, so it is no proof that there is one.
                raise Undecided(f"{kind}: won by {terminal.kind or 'a terminal of no kind'}")
            # A settle won over this refund: its own intent writes the records.
            raise SettleWon(f"{kind}: lost to {terminal.kind}", charge=int(terminal.charge))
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
                authorization,
                terminal,
                kind=kind,
                priced=charge,
                closed=True,
            )
            if decision is None:
                raise Undecided(f"{kind}: closed lease reap undecided")
            if decision.zero_reap:
                logger.warning(
                    "fastpath pilot terminal already decided authorization_id=%s outcome=%s cost=%d priced=%d",
                    authorization.id,
                    terminal.outcome,
                    0,
                    charge,
                )
            return decision
        if terminal.outcome in SETTLED_OUTCOMES and terminal.cost_known:
            if not success:
                raise SettleWon(f"{kind}: answered with a booking", charge=int(terminal.cost))
            booked_success, booked = True, int(terminal.cost)
        elif terminal.outcome in REFUNDED_OUTCOMES:
            booked_success, booked = False, 0
        else:
            raise Undecided(f"{kind}: closed lease with no outcome")
        closed = True
        logger.warning(
            "fastpath pilot terminal already decided authorization_id=%s outcome=%s cost=%d priced=%d",
            authorization.id,
            terminal.outcome,
            booked,
            charge,
        )
    else:
        if terminal.status == frontdoor.INVALID and row is not None:
            logger.error("fastpath marked row's envelope is not its own authorization_id=%s", authorization.id)
        raise Undecided(
            f"{kind}: {terminal.status}",
            frontdoor_failed=terminal.status == frontdoor.FAILED,
            frontdoor_recorded=terminal.status == frontdoor.RECORDED,
        )
    recorded = _recorded_generation(generation, booked_success=booked_success, booked=booked)
    ours = terminal.digest == sent if booked_success and terminal.digest is not None else None
    if ours and booked != charge and authorization.lease_mark is not None:
        # The auditor has this record alone to write the rows from, and refuses one
        # whose charge is not the lease's.
        logger.error(
            "fastpath marked settle's record won at another charge authorization_id=%s won=%d sent=%d",
            authorization.id,
            booked,
            charge,
        )
        raise Undecided(f"{kind}: its own record is answered with another charge")
    return Decision(success=booked_success, charge=booked, generation=recorded, closed=closed, ours=ours)


# What reconcile_reaped did with a leased row the reaper found expired. A
# refund of our own synthetic monitor's counts apart, as the reaper's own do.
RECONCILED_REAP = "reaped_snapshot"
RECONCILED_REFUND = "refunded"
RECONCILED_REFUND_SYNTHETIC = "refunded_synthetic"
RECONCILED_SETTLED_WITHOUT_INTENT = "settled_without_intent"
RECONCILED_PENDING = "pending"
RECONCILED_SKIPPED = "skipped"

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
    - settled: for a marked row, pending until the auditor writes its records,
      which tells by itself when it is late (pending_work_overdue). For any other,
      a settle the lease booked with no Python intent left to
      write it (the reaper's scan passes over a row with a pending intent),
      told as fastpath.settled_without_intent and left;
    - anything else, a front door that does not answer, answers an error, or
      does not serve the read: pending, never refunded. The row's expiry is
      pushed out by the grace, so the next pass asks again, and a pending disposition past the hold's end of life plus LEASED_REAP_OVERDUE
      is told as fastpath.leased_reap_overdue.
    """
    authorization = store.get_gateway_authorization(authorization_id)
    if authorization is None or authorization.settled or authorization.fastpath_envelope is None:
        return RECONCILED_SKIPPED

    def asked_again_later(outcome: str) -> str:
        # A row settled while its lease was asked has nothing to ask again.
        still_open = _push_expiry(store, authorization, now=now, grace_seconds=grace_seconds)
        return outcome if still_open else RECONCILED_SKIPPED

    answer: frontdoor.Disposition | None = None
    if client is not None:
        try:
            answer = client.disposition(
                envelope=str(authorization.fastpath_envelope), row=row_of(authorization, every=client.names_every_row))
        except frontdoor.FrontDoorUnavailable as exc:
            logger.warning("fastpath leased reap disposition unanswered authorization_id=%s why=%s", authorization.id, exc)
    if answer is not None and answer.status == frontdoor.SETTLED:
        if answer.outcome == REAPED_SNAPSHOT:
            decision = _read_reap(authorization, answer)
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
                    unless_intent=True,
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
                unless_intent=True,
            )
            if finalized is None:
                return RECONCILED_SKIPPED
            return RECONCILED_REFUND_SYNTHETIC if authorization_is_synthetic(authorization) else RECONCILED_REFUND
        elif answer.outcome == "settled" and authorization.lease_mark is not None:
            return asked_again_later(RECONCILED_PENDING)
        elif answer.outcome == "settled":
            # The intent first, then the row: the settle's intent is written
            # before it asks the lease, and resolved in the commit that
            # writes its records, so an intent gone by the first read is a
            # commit the second read sees.
            if _intent_pending(has_intent, authorization.id):
                # The settle's own intent writes its records: a reaper pass
                # with the outbox guard off scans past it. Asked again later.
                logger.info("fastpath leased reap settled, its intent pending authorization_id=%s", authorization.id)
                return asked_again_later(RECONCILED_PENDING)
            settled_now = _settled_now(store, authorization.id)
            if settled_now is True:
                # The settle's own commit landed while the lease was asked:
                # its intent is done and its records are written.
                return RECONCILED_SKIPPED
            if settled_now is None:
                # Not known: asked again later, never told.
                return asked_again_later(RECONCILED_PENDING)
            outcome = asked_again_later(RECONCILED_SETTLED_WITHOUT_INTENT)
            if outcome == RECONCILED_SETTLED_WITHOUT_INTENT:
                logger.error(
                    "fastpath.settled_without_intent authorization_id=%s cost=%d cost_known=%s",
                    authorization.id,
                    int(answer.cost),
                    answer.cost_known,
                )
            return outcome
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
    outcome = asked_again_later(RECONCILED_PENDING)
    end = _end_of_life(authorization)
    if outcome == RECONCILED_PENDING and end is not None and now > end + LEASED_REAP_OVERDUE:
        logger.error(
            "fastpath.leased_reap_overdue authorization_id=%s end_of_life=%s status=%s",
            authorization.id,
            authorization.fastpath_end_of_life,
            answer.status if answer is not None else "unanswered",
        )
    return outcome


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


def _push_expiry(store: Any, authorization: GatewayAuthorization, *, now: dt.datetime, grace_seconds: int) -> bool:
    """The row's reservation expires again a grace from now, so the reaper's
    next pass asks the lease again and its scan is not filled by one row.
    False when the reservation is no longer open: the row was settled
    meanwhile."""
    reservation_id = authorization.credit_reservation_id
    if not reservation_id:
        return True
    return bool(store.extend_reservation_expiry(str(reservation_id), now + dt.timedelta(seconds=int(grace_seconds))))


def reconcile_each(
    client: frontdoor.FrontDoorClient | None,
    store: Any,
    authorization_ids: tuple[str, ...] | list[str],
    *,
    now: dt.datetime,
    grace_seconds: int,
    has_intent: Callable[[str], bool] | None = None,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, str]:
    """reconcile_reaped for each expired leased row, in the order given, one's
    failure that one's error alone: each started row's outcome. Past `deadline`
    (of `clock`), no further row is started; a row not started is omitted from
    the result and is not written to."""
    outcomes: dict[str, str] = {}
    for authorization_id in authorization_ids:
        if deadline is not None and clock() >= deadline:
            break
        outcomes[authorization_id] = _reconcile_one(
            client,
            store,
            authorization_id,
            now=now,
            grace_seconds=grace_seconds,
            has_intent=has_intent,
        )
    return outcomes


def _reconcile_one(
    client: frontdoor.FrontDoorClient | None,
    store: Any,
    authorization_id: str,
    *,
    now: dt.datetime,
    grace_seconds: int,
    has_intent: Callable[[str], bool] | None,
) -> str:
    """One row's reconcile, whose failure is its outcome, never raised."""
    try:
        return reconcile_reaped(
            client, store, authorization_id, now=now, grace_seconds=grace_seconds, has_intent=has_intent,
        )
    except Exception:  # noqa: BLE001 - one row's failure must not end the pass
        try:
            current = store.get_gateway_authorization(authorization_id)
        except Exception:  # noqa: BLE001 - cannot tell whether settled; log original failure
            logger.warning("fastpath leased reap re-read failed authorization_id=%s", authorization_id)
            current = None
        if current is not None and bool(current.settled):
            # Another writer's commit won the row (the records commit
            # refuses a settled one), or this one's landed and its answer
            # was lost.
            logger.info("fastpath leased reap reconcile found its row settled authorization_id=%s", authorization_id)
            return RECONCILED_SKIPPED
        logger.exception("fastpath leased reap reconcile failed authorization_id=%s", authorization_id)
        if current is not None:
            try:
                _push_expiry(store, current, now=now, grace_seconds=grace_seconds)
            except Exception:  # noqa: BLE001 - best effort; outcome stays error
                logger.warning("fastpath leased reap expiry push failed authorization_id=%s", authorization_id)
        return "error"
