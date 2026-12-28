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
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from trusted_router.config import Settings
from trusted_router.money import money_pair
from trusted_router.services import fastpath_settle, leased_wire
from trusted_router.services.fastpath_frontdoor import (
    INVALID,
    FrontDoorClient,
    FrontDoorUnavailable,
)
from trusted_router.services.fastpath_settle import Undecided
from trusted_router.storage_codec import fits_a_row
from trusted_router.storage_errors import (
    LeasedAuthorizationSettled,
    StoreError,
    ZeroReapIntentConflict,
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


class Budget:
    """When a settle's own work has to be done by, on its caller's clock. The lease
    has a time limit of its own to answer in, and the time that it takes moves
    this (fastpath_frontdoor.CallersBudget): what makes and sends the settle
    before, and what reads the answer after, are the settle's own work."""

    def __init__(self, deadline: float, clock: Callable[[], float]) -> None:
        self.deadline = deadline
        self._clock = clock
        self._since: float | None = None
        # The worker that sends the settle, and the caller that waits for it.
        self._lock = threading.Lock()

    def spent(self) -> bool:
        return self._clock() >= self.deadline

    def ask(self) -> bool:
        with self._lock:
            now = self._clock()
            if now >= self.deadline:
                return False
            self._since = now
            return True

    def asked(self) -> None:
        with self._lock:
            if self._since is not None:
                self.deadline += self._clock() - self._since
                self._since = None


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
    endpoint: str | None = None,
) -> Answer:
    """Ask the lease of a settle that has the frozen inputs of `intent`, which is
    written nowhere. Raises Undecided when the hold's outcome is not known, or is
    another body's win whose record is not written yet. With a budget, the lease is
    asked only while some of it is left, and what is read and written is held to
    that."""
    try:
        return _settle(client, store, typed_store, authorization, intent, origin=origin, settings=settings,
                       budget=budget, endpoint=endpoint)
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
    endpoint: str | None = None,
) -> Answer:
    def within_budget() -> contextlib.AbstractContextManager[None]:
        return spanner_rpc_deadline(budget.deadline) if budget is not None else contextlib.nullcontext()

    if not fastpath_settle.let_in(authorization, intent):
        raise Undecided("settle: its row did not let in what it names")
    generation = _frozen_generation(authorization, intent)
    if authorization.settled:
        with within_budget():
            _record_at_no_cost(store, typed_store, authorization, generation)
        return Answer(authorization, ours=False)
    charge = fastpath_settle.charge_for(
        success=True, actual_cost=intent.actual_cost_micro, selected_usage_type=UsageType.CREDITS)
    full = fastpath_settle.marked_record(authorization, generation=generation, charge=charge)
    # Its count's, read before the lease is asked, which can take the time a ticket has left.
    arrived = dt.datetime.now(dt.UTC)
    decision = fastpath_settle.forward_terminal(
        client, authorization, success=True, charge=charge, generation=generation, origin=origin, full=full,
        budget=budget, endpoint=endpoint)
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
        _record_at_no_cost(store, typed_store, row, generation)
        return Answer(row, ours=False)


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
        answer = client.disposition(
            envelope=str(authorization.fastpath_envelope),
            row=fastpath_settle.row_of(authorization, every=client.names_every_row), decided=True)
    except FrontDoorUnavailable as exc:
        logger.warning("fastpath marked row's lease unanswered authorization_id=%s why=%s", authorization.id, exc)
        return authorization
    if answer.status == INVALID:
        logger.error("fastpath marked row's envelope is not its own authorization_id=%s", authorization.id)
    decision = fastpath_settle.disposed(authorization, answer)
    if decision is None:
        return authorization
    told = copy.copy(authorization)
    told.record_finalization(
        success=decision.success, actual_microdollars=decision.charge, selected_usage_type=UsageType.CREDITS,
        generation=None, outcome=decision.outcome)
    return told


def _frozen_generation(authorization: GatewayAuthorization, intent: SettleOutboxRow) -> Generation:
    """The generation that an intent drain would build, from frozen facts alone,
    and that a row can hold."""
    from trusted_router.services.settle_outbox_apply import frozen_generation_for_row

    try:
        generation = frozen_generation_for_row(authorization, intent)
    except OverflowError:  # a time that has no whole number of milliseconds
        generation = None
    if generation is None or not fits_a_row(vars(generation)):
        logger.error("fastpath marked settle makes no generation that can be kept authorization_id=%s", authorization.id)
        raise Undecided("settle: its frozen inputs make no generation that can be kept")
    return generation


def _settled_row(store: Any, authorization: GatewayAuthorization) -> GatewayAuthorization:
    try:
        row = store.get_gateway_authorization(authorization.id)
    except uncertain_store_error_types() as exc:
        raise Undecided("settle: the row cannot be read") from exc
    if row is None or not row.settled:
        raise Undecided("settle: the winner's record is not written")
    return row


def _record_at_no_cost(store: Any, typed_store: Any, row: GatewayAuthorization, generation: Generation) -> None:
    """A hold that the lease reaped with nothing delivered ends uncharged, and the
    first settle that comes after it writes its records at no cost. What the row
    answers is the same before and after."""
    if row.zero_reap_at is None or row.finalized_generation_id is not None:
        return
    try:
        # With the intent that an older process may have left, as its own retry has it.
        written = typed_store.typed_record_zero_reap_settle(row.id, generation=generation, mark_intent="settle")
    except uncertain_store_error_types() as exc:
        raise Undecided("settle: its zero-cost records are not written") from exc
    except ZeroReapIntentConflict:
        # An operator gave up that process's settle, and the row stays as it ended.
        logger.warning("fastpath marked zero reap's settle was given up authorization_id=%s", row.id)
        return
    except StoreError as exc:
        # That intent is a worker's, which writes them.
        raise Undecided(f"settle: {exc}") from exc
    # It writes none where another settle's came first, and where the row is not as
    # it was read.
    if written is None and _settled_row(store, row).finalized_generation_id is None:
        raise Undecided("settle: its zero-cost records are not written")
