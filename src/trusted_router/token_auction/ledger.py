"""Credit-ledger worker for the token auction outbox.

The exchange database never touches the credit ledger directly. Instead,
``AuctionBook`` writes instructions to ``auction_ledger_outbox``:

* one ``hold`` when an order is placed (taken up front from the buyer's
  workspace via ``debit_workspace_guarded(..., kind="auction_hold")``);
* at most one ``charge`` per settled grant whose cost rounds above zero
  (moves nothing on the buyer's side because the hold already left; credits
  the grant's seller workspace with ``provider_microdollars`` via
  ``credit_workspace_once`` under ``auction:<idempotency_key>``, leaving
  ``fee_microdollars`` with the exchange; makes no ledger call when
  ``provider_microdollars`` is zero; a charge that cannot be paid stays
  pending and keeps that order's release waiting because the book applies one
  order's instructions strictly in write order);
* one ``release`` when the order is final (returns what is left of the hold
  via ``credit_workspace_once``, or moves nothing when the amount is zero or
  the hold was refused).

Concurrency and pool sizing
---------------------------
Two drains may run concurrently (overlapping scheduler ticks or replicas).
Because the credit ledger does not remember an ``insufficient`` refusal, a
refused hold could otherwise race with a top-up and a second worker's debit
on the same event id, leaving a rejected order with an unreturned debit.

To prevent that race without holding row locks on ``auction_orders`` across
ledger calls (which would block placing, canceling, and settling orders),
``AuctionLedgerWorker`` acquires a non-blocking session-level PostgreSQL
advisory lock keyed on ``(auction_orders OID, order_id)`` before re-reading
the order's outbox, calling the ledger, and reporting the answer back to the
book. Both lock acquire and unlock run in short transactions so the lock
connection stays idle (never ``idle in transaction``) during ledger I/O.

Session-level advisory locks require direct connections to PostgreSQL: a
connection pooler in transaction mode would reassign sessions between
transactions and break lock ownership. The advisory lock guarantees at most
one worker per order only while that lock session lives; it cannot stop a
ledger ``hold`` call that is already in flight if the lock connection drops
mid-call and another worker takes over and records a refusal. When the late
worker's ``record_hold_result(order_id, refused=False)`` then hits
``ConflictError``, the worker returns the whole hold once under
``auction:hold-undo:<order_id>`` (retrying a foreseen ledger error up to two
more times immediately) and logs ``auction_ledger.hold_returned``. If all
three attempts to return the late hold fail, the worker logs
``auction_ledger.hold_return_failed`` with the workspace id, order id, amount,
and undo event id; that case requires an operator to credit the buyer by hand,
because the hold and release rows are already marked applied and nothing
pending points at it any more.

Because each worker holds one connection for the advisory lock while calling
``AuctionBook`` methods that check out a second short-lived connection, any
shared ``ConnectionPool`` must have ``max_size`` strictly greater than the
number of concurrent workers using it (at least ``2`` for one worker), or a
dedicated pool may be passed for advisory locks.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol

import psycopg
from psycopg_pool import ConnectionPool

from trusted_router.storage_errors import is_transient_store_error
from trusted_router.token_auction.book import (
    ConflictError,
    Grant,
    LedgerInstruction,
    Order,
    OutboxKind,
    RuleError,
)
from trusted_router.token_auction.lifecycle import OrderStatus, is_whole

logger = logging.getLogger(__name__)

EVENT_ID_PREFIX = "auction:"
AUCTION_HOLD_KIND = "auction_hold"

_ADVISORY_LOCK_NAMESPACE = "trusted_router.token_auction.ledger"
_PENDING_PEEK_LIMIT = 4
_MISSING_CREDIT_ACCOUNT_MESSAGES = frozenset(
    {"credit_account_not_found", "credit account not found"}
)


class LedgerError(Exception):
    """Foreseen credit-ledger failure that leaves the instruction pending.

    Raised for transient backend errors, timeouts, connection failures, and
    missing credit accounts. The worker records the failure, stops processing
    that order for the current pass, and continues with other orders.
    """


class HoldOutcome(StrEnum):
    """Final answer from the credit ledger for an order's hold."""

    ACCEPTED = "accepted"
    REFUSED = "refused"


class CreditStore(Protocol):
    """Minimum credit-ledger store surface used by ``StoreAuctionLedger``."""

    def debit_workspace_guarded(
        self,
        workspace_id: str,
        amount_microdollars: int,
        event_id: str,
        *,
        kind: str,
    ) -> str: ...

    def credit_workspace_once(
        self,
        workspace_id: str,
        amount_microdollars: int,
        event_id: str,
    ) -> bool: ...


class AuctionLedger(Protocol):
    """Credit-ledger operations required by ``AuctionLedgerWorker``."""

    def hold(
        self,
        *,
        workspace_id: str,
        amount_microdollars: int,
        event_id: str,
    ) -> HoldOutcome: ...

    def pay_provider(
        self,
        *,
        workspace_id: str,
        amount_microdollars: int,
        event_id: str,
    ) -> None: ...

    def release(
        self,
        *,
        workspace_id: str,
        amount_microdollars: int,
        event_id: str,
    ) -> None: ...


class AuctionOutboxBook(Protocol):
    """Public ``AuctionBook`` methods used by ``AuctionLedgerWorker``."""

    def pending_ledger_instructions(
        self,
        *,
        limit: int = 100,
        order_id: str | None = None,
        after_outbox_id: int = 0,
    ) -> tuple[LedgerInstruction, ...]: ...

    def get_order(self, order_id: str) -> Order | None: ...

    def get_grant(self, grant_id: str) -> Grant | None: ...

    def list_order_outbox(self, order_id: str) -> tuple[LedgerInstruction, ...]: ...

    def record_hold_result(self, order_id: str, *, refused: bool = False) -> Order: ...

    def mark_ledger_instruction_applied(self, outbox_id: int) -> LedgerInstruction: ...


@dataclass(frozen=True, slots=True)
class KindReport:
    """Disjoint per-instruction outcome counts for one outbox kind.

    ``applied`` counts instructions that landed (accepted holds, marked charges,
    and marked releases). ``refused`` counts holds declined by the ledger for
    insufficient funds. ``skipped`` counts pending instructions whose order was
    already locked by another worker or whose hold refusal conflicted with an
    already-recorded acceptance. ``failed`` counts instructions halted by a
    foreseen ledger error, a defence-in-depth invariant violation, a failed
    late-hold return, or an isolated per-order exception.
    """

    applied: int = 0
    refused: int = 0
    skipped: int = 0
    failed: int = 0


@dataclass(frozen=True, slots=True)
class DrainReport:
    """Summary of one ``apply`` or ``drain`` pass.

    ``hold``, ``charge``, and ``release`` hold per-kind counts.
    ``holds_returned`` counts late holds that landed after another worker had
    already recorded a refusal and were immediately returned under
    ``auction:hold-undo:<order_id>``. ``next_after_outbox_id`` is the outbox id
    of the last row read when a ``drain`` read came back full (pass it back as
    ``after_outbox_id`` to continue scanning), or ``None`` when the pass
    reached the end of the queue (or for ``apply``). ``more_remain`` is a
    read-only shorthand for ``next_after_outbox_id is not None``.
    """

    hold: KindReport = KindReport()
    charge: KindReport = KindReport()
    release: KindReport = KindReport()
    holds_returned: int = 0
    next_after_outbox_id: int | None = None

    @property
    def more_remain(self) -> bool:
        return self.next_after_outbox_id is not None

    def by_kind(self, kind: OutboxKind) -> KindReport:
        if kind is OutboxKind.HOLD:
            return self.hold
        if kind is OutboxKind.CHARGE:
            return self.charge
        return self.release

    @property
    def applied(self) -> int:
        return self.hold.applied + self.charge.applied + self.release.applied

    @property
    def refused(self) -> int:
        return self.hold.refused + self.charge.refused + self.release.refused

    @property
    def skipped(self) -> int:
        return self.hold.skipped + self.charge.skipped + self.release.skipped

    @property
    def failed(self) -> int:
        return self.hold.failed + self.charge.failed + self.release.failed


def _require_non_empty_text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise RuleError(f"{name} must be a non-empty string")
    return value


def _require_positive_int(value: object, name: str) -> int:
    if not is_whole(value) or not isinstance(value, int) or value <= 0:
        raise RuleError(f"{name} must be a positive whole number")
    return value


def _require_non_negative_int(value: object, name: str) -> int:
    if not is_whole(value) or not isinstance(value, int) or value < 0:
        raise RuleError(f"{name} must be a non-negative whole number")
    return value


def ledger_event_id(idempotency_key: str) -> str:
    """Derive a stable credit-ledger event id from an outbox idempotency key."""
    _require_non_empty_text(idempotency_key, "idempotency_key")
    return f"{EVENT_ID_PREFIX}{idempotency_key}"


def _is_foreseen_ledger_error(exc: BaseException) -> bool:
    if isinstance(exc, (LedgerError, TimeoutError, ConnectionError)):
        return True
    return is_transient_store_error(exc)


class StoreAuctionLedger:
    """``AuctionLedger`` adapter backed by a ``CreditStore`` instance."""

    def __init__(self, store: CreditStore) -> None:
        self._store = store

    def hold(
        self,
        *,
        workspace_id: str,
        amount_microdollars: int,
        event_id: str,
    ) -> HoldOutcome:
        _require_non_empty_text(workspace_id, "workspace_id")
        _require_non_empty_text(event_id, "event_id")
        amount = _require_non_negative_int(amount_microdollars, "amount_microdollars")
        if amount == 0:
            return HoldOutcome.ACCEPTED
        try:
            result = self._store.debit_workspace_guarded(
                workspace_id,
                amount,
                event_id,
                kind=AUCTION_HOLD_KIND,
            )
        except Exception as exc:
            if _is_foreseen_ledger_error(exc):
                raise LedgerError(str(exc)) from exc
            raise
        if result in ("accepted", "duplicate"):
            return HoldOutcome.ACCEPTED
        if result == "insufficient":
            return HoldOutcome.REFUSED
        raise RuntimeError(f"unexpected debit_workspace_guarded result: {result!r}")

    def _credit_once(
        self,
        *,
        workspace_id: str,
        amount_microdollars: int,
        event_id: str,
    ) -> None:
        _require_non_empty_text(workspace_id, "workspace_id")
        _require_non_empty_text(event_id, "event_id")
        amount = _require_non_negative_int(amount_microdollars, "amount_microdollars")
        if amount == 0:
            return
        try:
            self._store.credit_workspace_once(workspace_id, amount, event_id)
        except ValueError as exc:
            if str(exc) in _MISSING_CREDIT_ACCOUNT_MESSAGES:
                raise LedgerError(
                    f"credit account not found for workspace {workspace_id!r}"
                ) from exc
            raise
        except Exception as exc:
            if _is_foreseen_ledger_error(exc):
                raise LedgerError(str(exc)) from exc
            raise

    def pay_provider(
        self,
        *,
        workspace_id: str,
        amount_microdollars: int,
        event_id: str,
    ) -> None:
        """Credit a provider workspace with its net share of a settled grant's charge.

        Credits ``workspace_id`` once under ``event_id`` via
        ``credit_workspace_once`` so retries cannot pay twice. Makes no store
        call when ``amount_microdollars`` is zero, and translates missing
        credit accounts and foreseen store errors into ``LedgerError``.
        """
        self._credit_once(
            workspace_id=workspace_id,
            amount_microdollars=amount_microdollars,
            event_id=event_id,
        )

    def release(
        self,
        *,
        workspace_id: str,
        amount_microdollars: int,
        event_id: str,
    ) -> None:
        self._credit_once(
            workspace_id=workspace_id,
            amount_microdollars=amount_microdollars,
            event_id=event_id,
        )


@dataclass(slots=True)
class _MutableKindCounts:
    applied: int = 0
    refused: int = 0
    skipped: int = 0
    failed: int = 0

    def freeze(self) -> KindReport:
        return KindReport(
            applied=self.applied,
            refused=self.refused,
            skipped=self.skipped,
            failed=self.failed,
        )


class _ReportAccumulator:
    __slots__ = ("_counts", "_holds_returned")

    def __init__(self) -> None:
        self._counts: dict[OutboxKind, _MutableKindCounts] = {
            OutboxKind.HOLD: _MutableKindCounts(),
            OutboxKind.CHARGE: _MutableKindCounts(),
            OutboxKind.RELEASE: _MutableKindCounts(),
        }
        self._holds_returned = 0

    def add_applied(self, kind: OutboxKind) -> None:
        self._counts[kind].applied += 1

    def add_refused(self, kind: OutboxKind) -> None:
        self._counts[kind].refused += 1

    def add_skipped(self, kind: OutboxKind) -> None:
        self._counts[kind].skipped += 1

    def add_failed(self, kind: OutboxKind) -> None:
        self._counts[kind].failed += 1

    def add_hold_returned(self) -> None:
        self._holds_returned += 1

    def build(self, *, next_after_outbox_id: int | None = None) -> DrainReport:
        return DrainReport(
            hold=self._counts[OutboxKind.HOLD].freeze(),
            charge=self._counts[OutboxKind.CHARGE].freeze(),
            release=self._counts[OutboxKind.RELEASE].freeze(),
            holds_returned=self._holds_returned,
            next_after_outbox_id=next_after_outbox_id,
        )


@contextmanager
def _try_order_advisory_lock(
    pool: ConnectionPool[Any],
    order_id: str,
) -> Iterator[bool]:
    """Acquire a non-blocking session-level PostgreSQL advisory lock for ``order_id``.

    Scoping the lock key by the OID of ``auction_orders`` keeps independent
    schemas on the same PostgreSQL server from blocking one another while
    ensuring every connection targeting the same table computes the same key.
    """
    with pool.connection() as conn:
        with conn.transaction():
            row = conn.execute(
                """
                WITH lock_key AS (
                    SELECT hashtextextended(
                        %s || ':' || 'auction_orders'::regclass::oid::text || ':' || %s,
                        0
                    ) AS key
                )
                SELECT key, pg_try_advisory_lock(key) FROM lock_key
                """,
                [_ADVISORY_LOCK_NAMESPACE, order_id],
            ).fetchone()
        if row is None:
            raise RuntimeError("pg_try_advisory_lock returned no row")
        lock_key = int(row[0])
        acquired = bool(row[1])
        if not acquired:
            yield False
            return

        body_raised = False
        try:
            yield True
        except BaseException:
            body_raised = True
            raise
        finally:
            unlocked = False
            try:
                if conn.closed or conn.broken:
                    logger.warning(
                        "auction_ledger.lock_connection_lost order_id=%s lock_key=%d",
                        order_id,
                        lock_key,
                    )
                else:
                    with conn.transaction():
                        unlock_row = conn.execute(
                            "SELECT pg_advisory_unlock(%s)",
                            [lock_key],
                        ).fetchone()
                    unlocked = bool(unlock_row is not None and unlock_row[0])
                    if not unlocked:
                        logger.error(
                            "auction_ledger.unlock_failed order_id=%s lock_key=%d",
                            order_id,
                            lock_key,
                        )
                        if not body_raised:
                            raise RuntimeError(
                                f"advisory lock for order {order_id!r} was not held at unlock"
                            )
            except (psycopg.OperationalError, psycopg.InterfaceError):
                logger.warning(
                    "auction_ledger.lock_connection_lost order_id=%s lock_key=%d",
                    order_id,
                    lock_key,
                    exc_info=True,
                )
            except Exception:
                if unlocked:
                    raise
                logger.exception(
                    "auction_ledger.unlock_error order_id=%s lock_key=%d",
                    order_id,
                    lock_key,
                )
                if not body_raised:
                    raise
            finally:
                if not unlocked:
                    try:
                        conn.close()
                    except Exception:
                        logger.warning(
                            "auction_ledger.lock_conn_close_error order_id=%s lock_key=%d",
                            order_id,
                            lock_key,
                            exc_info=True,
                        )


def _validate_hold(
    order_id: str,
    instr: LedgerInstruction,
    outbox: tuple[LedgerInstruction, ...],
    order: Order | None,
) -> str | None:
    if order is None:
        return "order_not_found"
    if instr.order_id != order_id or order.order_id != order_id:
        return "order_id_mismatch"
    if not is_whole(instr.amount_microdollars, order.hold_microdollars):
        return "non_integer_amount"
    if instr.amount_microdollars < 0 or order.hold_microdollars < 0:
        return "negative_amount"
    holds = [row for row in outbox if row.kind is OutboxKind.HOLD]
    if len(holds) != 1 or holds[0].outbox_id != instr.outbox_id:
        return "unexpected_hold_row_count"
    if any(row.outbox_id < instr.outbox_id for row in outbox):
        return "instruction_precedes_hold"
    if instr.amount_microdollars != order.hold_microdollars:
        return (
            f"hold_amount_mismatch:outbox={instr.amount_microdollars}"
            f":order={order.hold_microdollars}"
        )
    return None


def _validate_charge(
    order_id: str,
    instr: LedgerInstruction,
    pending: tuple[LedgerInstruction, ...],
    order: Order | None,
) -> str | None:
    if order is None:
        return "order_not_found"
    if instr.order_id != order_id or order.order_id != order_id:
        return "order_id_mismatch"
    if (
        not pending
        or pending[0].outbox_id != instr.outbox_id
        or any(row.outbox_id < instr.outbox_id and row.applied_at is None for row in pending)
    ):
        return "charge_not_first_pending"
    if order.state.status in (OrderStatus.PENDING_NEW, OrderStatus.REJECTED):
        return f"charge_order_status_unfunded:status={order.state.status.value}"
    if not instr.grant_id:
        return "charge_missing_grant_id"
    if not is_whole(
        instr.amount_microdollars,
        instr.provider_microdollars,
        instr.fee_microdollars,
        order.charged_microdollars,
    ):
        return "non_integer_amount"
    if (
        instr.amount_microdollars <= 0
        or instr.provider_microdollars < 0
        or instr.fee_microdollars < 0
        or instr.provider_microdollars + instr.fee_microdollars != instr.amount_microdollars
    ):
        return "invalid_charge_split"
    if instr.amount_microdollars > order.charged_microdollars:
        return (
            f"charge_exceeds_order_charged:charge={instr.amount_microdollars}"
            f":order_charged={order.charged_microdollars}"
        )
    return None


def _validate_charge_grant(instr: LedgerInstruction, grant: Grant | None) -> str | None:
    if grant is None:
        return "grant_not_found"
    if grant.order_id != instr.order_id:
        return "grant_order_id_mismatch"
    if (
        not is_whole(grant.charged_microdollars)
        or grant.charged_microdollars != instr.amount_microdollars
    ):
        return (
            f"grant_charge_mismatch:grant={grant.charged_microdollars}"
            f":outbox={instr.amount_microdollars}"
        )
    if not isinstance(grant.seller, str) or not grant.seller:
        return "grant_missing_seller"
    return None


def _validate_release(
    order_id: str,
    instr: LedgerInstruction,
    outbox: tuple[LedgerInstruction, ...],
    order: Order | None,
) -> tuple[LedgerInstruction | None, str | None]:
    if order is None:
        return None, "order_not_found"
    if instr.order_id != order_id or order.order_id != order_id:
        return None, "order_id_mismatch"
    if any(row.outbox_id < instr.outbox_id and row.applied_at is None for row in outbox):
        return None, "earlier_instruction_pending"
    holds = [row for row in outbox if row.kind is OutboxKind.HOLD]
    if len(holds) != 1:
        return None, "missing_or_duplicate_hold"
    hold = holds[0]
    if hold.outbox_id >= instr.outbox_id or hold.applied_at is None:
        return None, "hold_not_applied"
    releases = [row for row in outbox if row.kind is OutboxKind.RELEASE]
    if len(releases) != 1 or releases[0].outbox_id != instr.outbox_id:
        return None, "unexpected_release_row_count"
    charges = [row for row in outbox if row.kind is OutboxKind.CHARGE]
    if any(c.outbox_id > instr.outbox_id or c.applied_at is None for c in charges):
        return None, "charge_after_or_unapplied_before_release"
    if hold.refused and charges:
        return None, "charges_present_on_refused_hold"
    if not is_whole(instr.amount_microdollars, hold.amount_microdollars, order.hold_microdollars):
        return None, "non_integer_amount"
    if any(not is_whole(c.amount_microdollars) or c.amount_microdollars <= 0 for c in charges):
        return None, "invalid_charge_amount"
    if instr.amount_microdollars < 0 or hold.amount_microdollars < 0:
        return None, "negative_amount"
    if hold.amount_microdollars != order.hold_microdollars:
        return (
            None,
            f"hold_order_mismatch:hold={hold.amount_microdollars}:order={order.hold_microdollars}",
        )
    if not order.state.is_final:
        return None, f"order_not_final:status={order.state.status.value}"
    expected_release = hold.amount_microdollars - sum(c.amount_microdollars for c in charges)
    if expected_release < 0 or instr.amount_microdollars != expected_release:
        return (
            None,
            f"release_amount_mismatch:outbox={instr.amount_microdollars}:expected={expected_release}",
        )
    return hold, None


class AuctionLedgerWorker:
    """Applies pending ``auction_ledger_outbox`` rows to the credit ledger.

    ``lock_pool`` supplies the direct PostgreSQL connections used to hold
    per-order session advisory locks. It may be the book's own pool only if
    that pool has more connections than there are workers using it at once;
    otherwise a book call made while the lock is held waits for a connection
    until the pool's timeout.
    """

    def __init__(
        self,
        book: AuctionOutboxBook,
        lock_pool: ConnectionPool[Any],
        ledger: AuctionLedger,
    ) -> None:
        self._book = book
        self._lock_pool = lock_pool
        self._ledger = ledger

    def apply(self, order_id: str) -> DrainReport:
        """Apply all pending outbox instructions for ``order_id`` in write order."""
        _require_non_empty_text(order_id, "order_id")
        counts = _ReportAccumulator()
        pending = self._book.pending_ledger_instructions(order_id=order_id)
        if not pending:
            return counts.build(next_after_outbox_id=None)
        self._apply_order(
            order_id,
            counts=counts,
            observed_pending=pending,
        )
        return counts.build(next_after_outbox_id=None)

    def drain(self, *, limit: int = 100, after_outbox_id: int = 0) -> DrainReport:
        """Read up to ``limit`` pending rows after ``after_outbox_id`` and process their orders.

        Each distinct order appearing in the page has all of its pending
        instructions processed in write order. When the read returns ``limit``
        rows, ``DrainReport.next_after_outbox_id`` is the outbox id of the last
        row read; otherwise it is ``None``. The worker is stateless: callers
        pass ``next_after_outbox_id`` back on the next tick and restart from
        ``0`` after ``None``.
        """
        _require_positive_int(limit, "limit")
        _require_non_negative_int(after_outbox_id, "after_outbox_id")
        counts = _ReportAccumulator()
        fetched = self._book.pending_ledger_instructions(
            limit=limit,
            after_outbox_id=after_outbox_id,
        )
        if not fetched:
            return counts.build(next_after_outbox_id=None)

        order_ids: list[str] = []
        window_by_order: dict[str, list[LedgerInstruction]] = {}
        for instr in fetched:
            bucket = window_by_order.get(instr.order_id)
            if bucket is None:
                order_ids.append(instr.order_id)
                window_by_order[instr.order_id] = [instr]
            else:
                bucket.append(instr)

        for order_id in order_ids:
            self._apply_order(
                order_id,
                counts=counts,
                observed_pending=tuple(window_by_order[order_id]),
            )

        next_cursor = fetched[-1].outbox_id if len(fetched) == limit else None
        return counts.build(next_after_outbox_id=next_cursor)

    def _apply_order(
        self,
        order_id: str,
        *,
        counts: _ReportAccumulator,
        observed_pending: tuple[LedgerInstruction, ...],
    ) -> None:
        """Process all pending instructions for one order under its advisory lock.

        Isolates unforeseen ``Exception``s per order (never ``BaseException``),
        logging with traceback, counting the instruction failed, and releasing
        the advisory lock so other orders in the pass proceed.
        """
        current_instr: LedgerInstruction | None = None
        try:
            with _try_order_advisory_lock(self._lock_pool, order_id) as acquired:
                if not acquired:
                    for instr in observed_pending:
                        counts.add_skipped(instr.kind)
                    return

                while True:
                    # Read only the order's earliest pending rows (small bounded peek).
                    # Full outbox history is fetched only for holds (1-2 rows) and
                    # releases (once per order), avoiding O(n^2) reads over charges.
                    pending = self._book.pending_ledger_instructions(
                        order_id=order_id,
                        limit=_PENDING_PEEK_LIMIT,
                    )
                    if not pending:
                        return

                    # Take the first pending row in write order, one instruction at a time.
                    instr = pending[0]
                    current_instr = instr

                    if instr.kind is OutboxKind.HOLD:
                        # Read outbox BEFORE order so observed rows match committed order state.
                        outbox = self._book.list_order_outbox(order_id)
                        order = self._book.get_order(order_id)
                        ok = self._apply_hold(order_id, instr, outbox, order, counts)
                    elif instr.kind is OutboxKind.CHARGE:
                        order = self._book.get_order(order_id)
                        ok = self._apply_charge(order_id, instr, pending, order, counts)
                    elif instr.kind is OutboxKind.RELEASE:
                        # Read outbox BEFORE order so any release row observed is guaranteed
                        # to see the order's committed final state.
                        outbox = self._book.list_order_outbox(order_id)
                        order = self._book.get_order(order_id)
                        ok = self._apply_release(order_id, instr, outbox, order, counts)
                    else:
                        raise RuntimeError(f"unsupported outbox instruction kind: {instr.kind!r}")
                    if not ok:
                        return
                    current_instr = None
        except Exception:
            failed_instr = current_instr if current_instr is not None else observed_pending[0]
            counts.add_failed(failed_instr.kind)
            logger.exception(
                "auction_ledger.order_error order_id=%s kind=%s outbox_id=%d",
                order_id,
                failed_instr.kind.value,
                failed_instr.outbox_id,
            )

    def _record_invariant_failure(
        self,
        instr: LedgerInstruction,
        reason: str,
        counts: _ReportAccumulator,
    ) -> bool:
        counts.add_failed(instr.kind)
        logger.error(
            "auction_ledger.invariant_failed kind=%s outbox_id=%d order_id=%s "
            "amount_microdollars=%d reason=%s",
            instr.kind.value,
            instr.outbox_id,
            instr.order_id,
            instr.amount_microdollars,
            reason,
        )
        return False

    def _record_ledger_failure(
        self,
        instr: LedgerInstruction,
        workspace_id: str,
        event_id: str,
        exc: Exception,
        counts: _ReportAccumulator,
    ) -> bool:
        counts.add_failed(instr.kind)
        logger.warning(
            "auction_ledger.failed kind=%s outbox_id=%d order_id=%s workspace_id=%s "
            "amount_microdollars=%d event_id=%s error_type=%s error=%s",
            instr.kind.value,
            instr.outbox_id,
            instr.order_id,
            workspace_id,
            instr.amount_microdollars,
            event_id,
            type(exc).__name__,
            exc,
        )
        return False

    def _record_charge_ledger_failure(
        self,
        instr: LedgerInstruction,
        provider_workspace_id: str,
        event_id: str,
        exc: Exception,
        counts: _ReportAccumulator,
    ) -> bool:
        counts.add_failed(instr.kind)
        logger.error(
            "auction_ledger.failed kind=%s outbox_id=%d order_id=%s grant_id=%s "
            "provider_workspace_id=%s amount_microdollars=%d provider_microdollars=%d "
            "event_id=%s error_type=%s error=%s",
            instr.kind.value,
            instr.outbox_id,
            instr.order_id,
            instr.grant_id,
            provider_workspace_id,
            instr.amount_microdollars,
            instr.provider_microdollars,
            event_id,
            type(exc).__name__,
            exc,
        )
        return False

    def _apply_hold(
        self,
        order_id: str,
        instr: LedgerInstruction,
        outbox: tuple[LedgerInstruction, ...],
        order: Order | None,
        counts: _ReportAccumulator,
    ) -> bool:
        reason = _validate_hold(order_id, instr, outbox, order)
        if reason is not None:
            return self._record_invariant_failure(instr, reason, counts)
        assert order is not None

        event_id = ledger_event_id(instr.idempotency_key)
        if instr.amount_microdollars == 0:
            outcome = HoldOutcome.ACCEPTED
            ledger_called = False
        else:
            ledger_called = True
            try:
                outcome = self._ledger.hold(
                    workspace_id=order.owner,
                    amount_microdollars=instr.amount_microdollars,
                    event_id=event_id,
                )
            except Exception as exc:
                if _is_foreseen_ledger_error(exc):
                    return self._record_ledger_failure(instr, order.owner, event_id, exc, counts)
                raise

        if outcome is HoldOutcome.ACCEPTED:
            refused = False
        elif outcome is HoldOutcome.REFUSED:
            refused = True
        else:
            raise RuntimeError(f"unexpected hold outcome: {outcome!r}")

        try:
            self._book.record_hold_result(order_id, refused=refused)
        except ConflictError:
            return self._handle_hold_conflict(
                order_id=order_id,
                instr=instr,
                order=order,
                refused=refused,
                ledger_called=ledger_called,
                event_id=event_id,
                counts=counts,
            )
        if refused:
            counts.add_refused(OutboxKind.HOLD)
        else:
            counts.add_applied(OutboxKind.HOLD)
        logger.info(
            "auction_ledger.applied kind=%s outbox_id=%d order_id=%s workspace_id=%s "
            "amount_microdollars=%d event_id=%s outcome=%s ledger_called=%s",
            instr.kind.value,
            instr.outbox_id,
            order_id,
            order.owner,
            instr.amount_microdollars,
            event_id,
            outcome.value,
            ledger_called,
        )
        return True

    def _handle_hold_conflict(
        self,
        *,
        order_id: str,
        instr: LedgerInstruction,
        order: Order,
        refused: bool,
        ledger_called: bool,
        event_id: str,
        counts: _ReportAccumulator,
    ) -> bool:
        if refused:
            # This worker saw insufficient, while another worker's debit was already recorded
            # as accepted. Nothing landed from this call; skip and continue with remaining rows.
            counts.add_skipped(OutboxKind.HOLD)
            logger.warning(
                "auction_ledger.hold_answer_conflict outbox_id=%d order_id=%s "
                "workspace_id=%s amount_microdollars=%d event_id=%s",
                instr.outbox_id,
                order_id,
                order.owner,
                instr.amount_microdollars,
                event_id,
            )
            return True

        # This worker's hold answer was ACCEPTED, while the book already recorded REFUSED.
        if not ledger_called:
            logger.error(
                "auction_ledger.zero_hold_refused_conflict outbox_id=%d order_id=%s "
                "workspace_id=%s amount_microdollars=%d event_id=%s",
                instr.outbox_id,
                order_id,
                order.owner,
                instr.amount_microdollars,
                event_id,
            )
            counts.add_failed(OutboxKind.HOLD)
            return False

        undo_event_id = ledger_event_id(f"hold-undo:{order_id}")
        last_exc: Exception | None = None
        for _attempt in range(3):
            try:
                self._ledger.release(
                    workspace_id=order.owner,
                    amount_microdollars=instr.amount_microdollars,
                    event_id=undo_event_id,
                )
            except Exception as exc:
                if _is_foreseen_ledger_error(exc):
                    last_exc = exc
                    continue
                raise
            else:
                counts.add_hold_returned()
                logger.error(
                    "auction_ledger.hold_returned outbox_id=%d order_id=%s "
                    "workspace_id=%s amount_microdollars=%d hold_event_id=%s event_id=%s",
                    instr.outbox_id,
                    order_id,
                    order.owner,
                    instr.amount_microdollars,
                    event_id,
                    undo_event_id,
                )
                return True

        assert last_exc is not None
        counts.add_failed(OutboxKind.HOLD)
        logger.error(
            "auction_ledger.hold_return_failed outbox_id=%d order_id=%s "
            "workspace_id=%s amount_microdollars=%d event_id=%s error_type=%s error=%s",
            instr.outbox_id,
            order_id,
            order.owner,
            instr.amount_microdollars,
            undo_event_id,
            type(last_exc).__name__,
            last_exc,
        )
        return False

    def _apply_charge(
        self,
        order_id: str,
        instr: LedgerInstruction,
        pending: tuple[LedgerInstruction, ...],
        order: Order | None,
        counts: _ReportAccumulator,
    ) -> bool:
        reason = _validate_charge(order_id, instr, pending, order)
        if reason is not None:
            return self._record_invariant_failure(instr, reason, counts)
        assert order is not None
        assert instr.grant_id is not None

        grant = self._book.get_grant(instr.grant_id)
        grant_reason = _validate_charge_grant(instr, grant)
        if grant_reason is not None or grant is None:
            return self._record_invariant_failure(instr, grant_reason or "grant_not_found", counts)

        event_id = ledger_event_id(instr.idempotency_key)
        if instr.provider_microdollars == 0:
            ledger_called = False
        else:
            ledger_called = True
            try:
                self._ledger.pay_provider(
                    workspace_id=grant.seller,
                    amount_microdollars=instr.provider_microdollars,
                    event_id=event_id,
                )
            except Exception as exc:
                if _is_foreseen_ledger_error(exc):
                    return self._record_charge_ledger_failure(
                        instr, grant.seller, event_id, exc, counts
                    )
                raise

        self._book.mark_ledger_instruction_applied(instr.outbox_id)
        counts.add_applied(OutboxKind.CHARGE)
        logger.info(
            "auction_ledger.applied kind=%s outbox_id=%d order_id=%s grant_id=%s "
            "workspace_id=%s provider_workspace_id=%s amount_microdollars=%d "
            "provider_microdollars=%d fee_microdollars=%d event_id=%s ledger_called=%s",
            instr.kind.value,
            instr.outbox_id,
            order_id,
            instr.grant_id,
            order.owner,
            grant.seller,
            instr.amount_microdollars,
            instr.provider_microdollars,
            instr.fee_microdollars,
            event_id,
            ledger_called,
        )
        return True

    def _apply_release(
        self,
        order_id: str,
        instr: LedgerInstruction,
        outbox: tuple[LedgerInstruction, ...],
        order: Order | None,
        counts: _ReportAccumulator,
    ) -> bool:
        hold, reason = _validate_release(order_id, instr, outbox, order)
        if reason is not None or hold is None:
            return self._record_invariant_failure(instr, reason or "invalid_release", counts)
        assert order is not None

        event_id = ledger_event_id(instr.idempotency_key)
        if hold.refused or instr.amount_microdollars == 0:
            ledger_called = False
        else:
            ledger_called = True
            try:
                self._ledger.release(
                    workspace_id=order.owner,
                    amount_microdollars=instr.amount_microdollars,
                    event_id=event_id,
                )
            except Exception as exc:
                if _is_foreseen_ledger_error(exc):
                    return self._record_ledger_failure(instr, order.owner, event_id, exc, counts)
                raise

        self._book.mark_ledger_instruction_applied(instr.outbox_id)
        counts.add_applied(OutboxKind.RELEASE)
        logger.info(
            "auction_ledger.applied kind=%s outbox_id=%d order_id=%s workspace_id=%s "
            "amount_microdollars=%d event_id=%s hold_refused=%s ledger_called=%s",
            instr.kind.value,
            instr.outbox_id,
            order_id,
            order.owner,
            instr.amount_microdollars,
            event_id,
            hold.refused,
            ledger_called,
        )
        return True
