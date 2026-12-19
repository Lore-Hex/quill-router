"""A marked row's settle (docs/design/fast-admission-terminals.md section 4.2).

The lease's auditor writes the records of a marked row's settle, from the full
record that the settle goes to the lease with. So Python writes no intent for
one: it asks the lease, and answers only what the lease says. A settle that the
lease decided against, a refund or a reap that came first, has its records
written here, as any leased settle's. Whatever else the lease says is Undecided,
which each wire answers with a retry and never with an acceptance.
"""

from __future__ import annotations

import contextlib
import copy
import datetime as dt
import logging
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

from trusted_router.config import Settings
from trusted_router.money import money_pair
from trusted_router.services import fastpath_settle, leased_wire
from trusted_router.services.fastpath_frontdoor import FrontDoorClient, FrontDoorUnavailable
from trusted_router.services.fastpath_settle import Undecided
from trusted_router.storage_errors import (
    LeasedAuthorizationSettled,
    StoreError,
    uncertain_store_error_types,
)
from trusted_router.storage_gcp_io import spanner_rpc_deadline
from trusted_router.storage_models import GatewayAuthorization, Generation, SettleOutboxRow
from trusted_router.types import SettleOrigin, UsageType

__all__ = ["Answer", "Budget", "Undecided", "as_decided", "finished", "settle"]

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Answer:
    """What became of the hold, with the row's facts to answer by."""

    authorization: GatewayAuthorization
    # This body is the one that won. The row may not say so yet, and
    # `authorization` is what the auditor makes of it. Otherwise it is the row's.
    ours: bool


@dataclass
class Budget:
    """When a settle's own work has to be done by, on its caller's clock. The call
    to the lease has a time limit of its own, and moves this by what it takes."""

    deadline: float
    clock: Callable[[], float]

    def spent(self) -> bool:
        return self.clock() >= self.deadline

    @contextlib.contextmanager
    def at_the_lease(self) -> Iterator[None]:
        """Around the call alone: what makes the record before it, and what reads
        the answer after it, are the settle's own work."""
        asked = self.clock()
        if asked >= self.deadline:
            raise Undecided("settle: no time is left to ask the lease")
        try:
            yield
        finally:
            self.deadline += self.clock() - asked


def settle(
    client: FrontDoorClient | None,
    store: Any,
    typed_store: Any,
    authorization: GatewayAuthorization,
    intent: SettleOutboxRow,
    *,
    origin: SettleOrigin,
    settings: Settings,
    budget: Budget | None = None,
) -> Answer:
    """Ask the lease of a settle that has the frozen inputs of `intent`, which is
    written nowhere. Raises Undecided when the hold's outcome is not known, or is
    another body's win whose record is not written yet. With a budget, the lease is
    asked only while some of it is left, and what is read and written is held to
    that."""
    try:
        return _settle(client, store, typed_store, authorization, intent, origin=origin, settings=settings,
                       budget=budget)
    except Undecided as undecided:
        logger.warning(
            "fastpath marked settle undecided, to be retried authorization_id=%s why=%s", authorization.id, undecided)
        raise


def _settle(
    client: FrontDoorClient | None,
    store: Any,
    typed_store: Any,
    authorization: GatewayAuthorization,
    intent: SettleOutboxRow,
    *,
    origin: SettleOrigin,
    settings: Settings,
    budget: Budget | None,
) -> Answer:
    def within_budget() -> contextlib.AbstractContextManager[None]:
        return spanner_rpc_deadline(budget.deadline) if budget is not None else contextlib.nullcontext()

    generation = _frozen_generation(authorization, intent)
    if authorization.settled:
        with within_budget():
            _record_at_no_cost(typed_store, authorization, generation)
        return Answer(authorization, ours=False)
    if wrong := _unrecordable(authorization):
        logger.error("fastpath marked row does not hold together authorization_id=%s %s", authorization.id, wrong)
        raise Undecided(f"settle: the auditor would not write it by its row's {wrong}")
    charge = fastpath_settle.charge_for(
        success=True, actual_cost=intent.actual_cost_micro, selected_usage_type=UsageType.CREDITS)
    full = fastpath_settle.full_record_v1(
        authorization, generation=generation, charge=charge, usage_type=UsageType.CREDITS)
    # Its count's, read before the lease is asked, which can take the time a ticket has left.
    arrived = dt.datetime.now(dt.UTC)
    decision = fastpath_settle.forward_terminal(
        client, authorization, success=True, charge=charge, generation=generation, origin=origin, full=full,
        around=budget.at_the_lease if budget is not None else contextlib.nullcontext)
    if decision.success and decision.outcome is None and decision.ours:
        won = fastpath_settle.compose_leased_finalization(
            authorization, success=True, actual_microdollars=decision.charge,
            selected_usage_type=UsageType.CREDITS, generation=decision.generation)
        leased_wire.settled(
            authorization, wire=leased_wire.WIRE_OLDER if origin == "older" else leased_wire.WIRE_ASYNC,
            settings=settings, arrived_at=arrived, closed=decision.closed)
        return Answer(won.authorization, ours=True)
    with within_budget():
        if decision.success and decision.outcome is None:
            # Another body's win, or one whose record is not told: the row has its
            # facts once the auditor has written it.
            return Answer(_settled_row(store, authorization), ours=False)
        row = _recorded(store, typed_store, authorization, decision)
        _record_at_no_cost(typed_store, row, generation)
        return Answer(row, ours=False)


def _unrecordable(authorization: GatewayAuthorization) -> str | None:
    """What of the row would keep the auditor from writing a settle by its record,
    which it holds to what an admission writes (holdCandidates and admitted in
    fastpath/internal/auditor/compare_record.go): the lease would have charged it by
    then. Every marked admission writes all of it, so this is a row gone wrong. The
    settle's own endpoint is one of these by now, on either wire."""
    endpoints = authorization.candidate_endpoint_ids
    models = [endpoint.rpartition("@")[0] for endpoint in endpoints]
    if (
        models != authorization.candidate_model_ids
        or (endpoints[:1], models[:1]) != ([authorization.endpoint_id], [authorization.model_id])
    ):
        return "candidates"
    for name in ("idempotency_key", "idempotency_fingerprint", "stage_d_boot_kid", "fastpath_end_of_life"):
        if not getattr(authorization, name):
            return name
    return None


def _recorded(
    store: Any,
    typed_store: Any,
    authorization: GatewayAuthorization,
    decision: fastpath_settle.Decision,
) -> GatewayAuthorization:
    """The row with the records of a hold that ended by a refund or a reap."""
    try:
        written = typed_store.typed_finalize_leased_result(
            authorization.id, success=decision.success, actual_microdollars=decision.charge,
            selected_usage_type=UsageType.CREDITS, generation=None, authorization_snapshot=authorization,
            outcome=decision.outcome, zero_reap=decision.zero_reap, reap_snapshot=decision.reap_snapshot,
            # No intent's resolution starts it.
            start_retention=True,
        )
    except LeasedAuthorizationSettled as race:
        return race.authorization
    except uncertain_store_error_types() as exc:
        raise Undecided("settle: the lease's decision is not written") from exc
    # A zero reap is read back, since its commit stamps the time of it.
    return written[1] if written is not None and not decision.zero_reap else _settled_row(store, authorization)


def finished(authorization: GatewayAuthorization, intent: SettleOutboxRow) -> dict[str, Any]:
    """The plain settle shape for a settle that won, from the facts of the
    finalized row (Answer.authorization): what an unleased settle answers."""
    return {
        "authorization_id": authorization.id,
        "settled": True,
        "disposition": "finalized",
        "finalization_outcome": authorization.finalization_outcome,
        "generation_id": authorization.finalized_generation_id,
        **money_pair("cost", int(authorization.finalized_cost_microdollars or 0)),
        "usage_type": authorization.finalized_usage_type,
        "limit_usage_type": UsageType.coerce(authorization.usage_type).value,
        "model": authorization.finalized_model_id,
        "endpoint_id": intent.selected_endpoint_id,
        "provider": authorization.finalized_provider,
        "region": authorization.region,
        "input_tokens": int(authorization.finalized_input_tokens or 0),
        "output_tokens": int(authorization.finalized_output_tokens or 0),
        "reasoning_tokens": int(authorization.finalized_reasoning_tokens or 0),
        "cache_read_input_tokens": int(authorization.finalized_cached_input_tokens or 0),
    }


def as_decided(client: FrontDoorClient | None, authorization: GatewayAuthorization) -> GatewayAuthorization:
    """The row as a read of it tells of it (section 4.6). The auditor writes a
    decision some time after the lease makes it, so a marked row that is still open
    has the outcome and the cost that its lease tells of. It stays open while the
    lease has not decided it, or cannot be read."""
    if authorization.lease_mark is None or authorization.settled or client is None:
        return authorization
    try:
        answer = client.disposition(envelope=str(authorization.fastpath_envelope), decided=True)
    except FrontDoorUnavailable as exc:
        logger.warning("fastpath marked row's lease unanswered authorization_id=%s why=%s", authorization.id, exc)
        return authorization
    decision = fastpath_settle.disposed(authorization.id, answer)
    if decision is None:
        return authorization
    told = copy.copy(authorization)
    told.record_finalization(
        success=decision.success, actual_microdollars=decision.charge, selected_usage_type=UsageType.CREDITS,
        generation=None, outcome=decision.outcome)
    return told


def _frozen_generation(authorization: GatewayAuthorization, intent: SettleOutboxRow) -> Generation:
    """The generation that an intent drain would build, from frozen facts alone."""
    from trusted_router.services.settle_outbox_apply import frozen_generation_for_row

    generation = frozen_generation_for_row(authorization, intent)
    if generation is None:
        raise Undecided("settle: its frozen inputs make no generation")
    return generation


def _settled_row(store: Any, authorization: GatewayAuthorization) -> GatewayAuthorization:
    try:
        row = store.get_gateway_authorization(authorization.id)
    except uncertain_store_error_types() as exc:
        raise Undecided("settle: the row cannot be read") from exc
    if row is None or not row.settled:
        raise Undecided("settle: the winner's record is not written")
    return row


def _record_at_no_cost(typed_store: Any, row: GatewayAuthorization, generation: Generation) -> None:
    """A hold that the lease reaped with nothing delivered ends uncharged, and the
    first settle that comes after it writes its records at no cost."""
    if row.zero_reap_at is None or row.finalized_generation_id is not None:
        return
    try:
        typed_store.typed_record_zero_reap_settle(row.id, generation=generation)
    except uncertain_store_error_types() as exc:
        raise Undecided("settle: its zero-cost records are not written") from exc
    except StoreError as exc:
        # An intent, which no marked settle writes, has them to write.
        raise Undecided(f"settle: {exc}") from exc
