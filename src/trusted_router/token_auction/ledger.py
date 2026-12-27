"""Credit-ledger worker for the token auction outbox.

The exchange database never touches the credit ledger directly. Instead,
``AuctionBook`` writes instructions to ``auction_ledger_outbox``:

* one ``hold`` when an order is placed (debited up front from the buyer's
  workspace via ``debit_workspace_guarded(..., kind="auction_hold",
  remember_refusal=True)`` under ``auction_hold:<book_id>:<order_id>``);
* at most one ``charge`` per settled grant whose cost rounds above zero
  (moves nothing on the buyer's side because the hold already left; credits
  the grant's seller workspace with ``provider_microdollars`` via
  ``credit_workspace_once`` under ``auction:<book_id>:charge:<grant_id>``,
  leaving ``fee_microdollars`` credited to nobody; makes no ledger call when
  ``provider_microdollars`` is zero; a charge that cannot be paid stays
  pending and keeps that order's release waiting because the book applies one
  order's instructions strictly in write order);
* one ``release`` when the order is final (returns what is left of the hold
  via ``credit_workspace_once`` under ``auction:<book_id>:release:<order_id>``,
  or moves nothing when the amount is zero or the hold was refused).

Concurrency without locks
-------------------------
Any number of workers may apply the same order at the same time:

* The credit ledger answers each event id once: ``debit_workspace_guarded``
  with ``remember_refusal=True`` records both accepted debits and refusals
  under the hold's event id, so every later call with that event id returns
  the same outcome and moves nothing; ``credit_workspace_once`` credits at
  most once per event id.
* ``AuctionBook.record_hold_result`` is idempotent for the same answer and
  refuses a conflicting one.
* ``AuctionBook.mark_ledger_instruction_applied`` is idempotent and refuses
  to mark an instruction applied ahead of an earlier pending instruction.

A second worker's calls for an order are therefore replays that move nothing.

Crash recovery after each ledger call
-------------------------------------
If a worker dies after the credit-ledger call returns and before reporting
back to the exchange database, the next pass converges with exact balances:

* ``hold``: the debit or remembered refusal is already recorded in the credit
  ledger under ``auction_hold:<book_id>:<order_id>``, while the hold row
  stays pending and the order stays in its prior status (``pending_new`` or
  ``canceled``). The next pass asks the ledger again with the same event id,
  receives ``duplicate`` (mapped to accepted) or ``refused`` without moving
  money, and records that answer via ``record_hold_result``.
* ``charge``: the seller workspace is already credited
  ``provider_microdollars`` under ``auction:<book_id>:charge:<grant_id>``,
  while the charge row stays pending and blocks any later charge or release
  for that order. The next pass replays ``pay_provider`` with the same event
  id (which moves nothing) and marks the charge row applied.
* ``release``: the buyer workspace is already credited the leftover hold
  under ``auction:<book_id>:release:<order_id>``, while the release row stays
  pending. The next pass replays ``release`` with the same event id (which
  moves nothing) and marks the release row applied. For an order held against
  its key (``key-release:<order_id>``), the key's refund (``settle_key``) runs
  between the two, once per hold: a pass that stopped after either one
  repeats both, and the row is marked applied only after both.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from trusted_router.storage_errors import is_transient_store_error
from trusted_router.token_auction.book import (
    BookStopped,
    ConflictError,
    Grant,
    LedgerInstruction,
    Order,
    OutboxKind,
    RuleError,
    key_hold_idempotency_key,
    key_release_idempotency_key,
)
from trusted_router.token_auction.lifecycle import GrantStatus, OrderStatus, is_whole

logger = logging.getLogger(__name__)

EVENT_ID_PREFIX = "auction:"
AUCTION_HOLD_KIND = "auction_hold"
MAX_LEDGER_EVENT_ID_CHARS = 160

_BOOK_ID_RE = re.compile(r"\A[0-9a-f]{12}\Z")
_PENDING_PEEK_LIMIT = 4
_MISSING_CREDIT_ACCOUNT_MESSAGES = frozenset(
    {"credit_account_not_found", "credit account not found"}
)
_LEDGER_ERROR_REASONS = frozenset(
    {"missing_credit_account", "store_error", "pool_key_hold_mismatch"}
)


class LedgerError(Exception):
    """Foreseen credit-ledger failure that leaves the instruction pending.

    Raised for transient backend errors, timeouts, connection failures, and
    missing credit accounts, and a key hold its marker does not record
    (``settle_key``). Carries only a fixed ``reason`` word
    (``"missing_credit_account"``, ``"store_error"`` or
    ``"pool_key_hold_mismatch"``) and ``cause_type``
    (the underlying exception class name) so callers and logs never carry raw
    backend exception text; ``StoreAuctionLedger`` raises it with neither a
    cause nor a context. The worker records the failure, stops processing
    that order for the current pass, and continues with other orders.
    """

    def __init__(
        self,
        reason: str = "store_error",
        *,
        cause_type: str = "LedgerError",
    ) -> None:
        if reason not in _LEDGER_ERROR_REASONS:
            raise ValueError(f"unsupported LedgerError reason: {reason!r}")
        if not isinstance(cause_type, str) or not cause_type:
            raise ValueError("cause_type must be a non-empty string")
        self.reason = reason
        self.cause_type = cause_type
        super().__init__(f"{reason} ({cause_type})")


class HoldOutcome(StrEnum):
    """Answer from the credit ledger for an order's hold."""

    ACCEPTED = "accepted"
    REFUSED = "refused"
    UNANSWERED = "unanswered"


class CreditStore(Protocol):
    """Minimum credit-ledger store surface used by ``StoreAuctionLedger``."""

    def debit_workspace_guarded(
        self,
        workspace_id: str,
        amount_microdollars: int,
        event_id: str,
        *,
        kind: str,
        remember_refusal: bool = False,
        pool_key_hash: str | None = None,
    ) -> str: ...

    def settle_pool_key(
        self, workspace_id: str, key_hash: str, event_id: str, held: int, actual: int,
    ) -> None: ...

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
        pool_key_hash: str | None = None,
    ) -> HoldOutcome: ...

    def settle_key(
        self,
        *,
        workspace_id: str,
        key_hash: str,
        hold_event_id: str,
        hold_microdollars: int,
        actual_microdollars: int,
    ) -> None:
        """Close the key side of an accepted key hold once: release the hold
        and book what the order cost against the key's limits."""
        ...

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

    def book_id(self) -> str: ...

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

    One instruction is counted at most once per pass, in exactly one bucket:

    * ``applied``: instructions this pass applied (an accepted hold recorded,
      a charge marked applied, or a release marked applied).
    * ``refused``: holds the ledger refused and the book recorded as refused.
    * ``failed``: instructions this pass could not confirm as applied (a
      foreseen ledger error, an unanswered hold, an invariant failure, an
      answer that conflicts with the one already recorded for a hold, or an
      unforeseen exception while that instruction was in hand). A failed row
      is usually still pending, but not always: the row is already applied
      when the write that marked it committed and only its acknowledgment was
      lost, or when another worker completed it in the meantime; and a
      conflicting answer leaves the answer that was recorded first.

    When two workers apply the same row at the same moment, both workers may
    count it.
    """

    applied: int = 0
    refused: int = 0
    failed: int = 0


@dataclass(frozen=True, slots=True)
class DrainReport:
    """Summary of one ``apply`` or ``drain`` pass.

    ``hold``, ``charge``, and ``release`` hold per-kind counts.
    ``order_errors`` counts unforeseen exceptions raised while no instruction
    was in hand (for example while reading an order's pending rows); they are
    not charged to a kind and are included in ``failed``.
    ``next_after_outbox_id`` is the outbox id of the last row read when a
    ``drain`` read came back full, or ``None`` when the pass reached the end
    of the queue (or for ``apply``). It is a cursor inside one pass only and
    must never be carried across passes. ``more_remain`` is a read-only
    shorthand for ``next_after_outbox_id is not None``.

    When two workers apply the same row at the same moment, both workers may
    count it.
    """

    hold: KindReport = KindReport()
    charge: KindReport = KindReport()
    release: KindReport = KindReport()
    order_errors: int = 0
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
    def failed(self) -> int:
        return self.hold.failed + self.charge.failed + self.release.failed + self.order_errors


def _require_non_empty_text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise RuleError(f"{name} must be a non-empty string")
    return value


def _require_book_id(value: object) -> str:
    if not isinstance(value, str) or _BOOK_ID_RE.fullmatch(value) is None:
        raise RuleError("book_id must be 12 lowercase hex characters")
    return value


def _require_positive_int(value: object, name: str) -> int:
    if not is_whole(value) or not isinstance(value, int) or value <= 0:
        raise RuleError(f"{name} must be a positive whole number")
    return value


def _require_non_negative_int(value: object, name: str) -> int:
    if not is_whole(value) or not isinstance(value, int) or value < 0:
        raise RuleError(f"{name} must be a non-negative whole number")
    return value


def hold_event_id(book_id: str, order_id: str) -> str:
    """Derive a hold event id scoped to ``book_id`` under the ``auction_hold:`` prefix."""
    _require_book_id(book_id)
    _require_non_empty_text(order_id, "order_id")
    return f"{AUCTION_HOLD_KIND}:{book_id}:{order_id}"


def ledger_event_id(book_id: str, idempotency_key: str) -> str:
    """Derive a charge or release event id scoped to ``book_id``."""
    _require_book_id(book_id)
    _require_non_empty_text(idempotency_key, "idempotency_key")
    return f"{EVENT_ID_PREFIX}{book_id}:{idempotency_key}"


def _is_foreseen_ledger_error(exc: BaseException) -> bool:
    if isinstance(exc, (LedgerError, TimeoutError, ConnectionError)):
        return True
    return is_transient_store_error(exc)


def _ledger_error_fields(exc: Exception) -> tuple[str, str]:
    if isinstance(exc, LedgerError):
        return exc.cause_type, exc.reason
    return type(exc).__name__, "store_error"


def _innermost_frame_location(exc: BaseException) -> str:
    tb = exc.__traceback__
    if tb is None:
        return "<unknown>:<unknown>:0"
    while tb.tb_next is not None:
        tb = tb.tb_next
    frame = tb.tb_frame
    filename = Path(frame.f_code.co_filename).name
    return f"{filename}:{frame.f_code.co_name}:{tb.tb_lineno}"


class StoreAuctionLedger:
    """``AuctionLedger`` adapter backed by a ``CreditStore`` instance."""

    def __init__(
        self, store: CreditStore, *, on_key_booked: Callable[[str, str], None] | None = None,
    ) -> None:
        self._store = store
        # Called with (workspace_id, key_hash) after a hold booked an order to
        # its key, outside the money transaction: the key's budget alerts. It
        # runs before the hold answers, so it must return at once (the
        # service's hands the check to the post-commit runner).
        self._on_key_booked = on_key_booked

    def settle_key(
        self,
        *,
        workspace_id: str,
        key_hash: str,
        hold_event_id: str,
        hold_microdollars: int,
        actual_microdollars: int,
    ) -> None:
        _require_non_empty_text(workspace_id, "workspace_id")
        _require_non_empty_text(key_hash, "key_hash")
        _require_non_empty_text(hold_event_id, "hold_event_id")
        hold = _require_non_negative_int(hold_microdollars, "hold_microdollars")
        actual = _require_non_negative_int(actual_microdollars, "actual_microdollars")
        # Raised after the handler has ended, as in ``hold``.
        failure: LedgerError | None = None
        try:
            self._store.settle_pool_key(workspace_id, key_hash, hold_event_id, hold, actual)
        except ValueError as exc:
            # The hold marker does not record this order's key hold. Leave the
            # release pending and visible rather than guess.
            failure = LedgerError("pool_key_hold_mismatch", cause_type=type(exc).__name__)
        except LedgerError:
            raise
        except Exception as exc:
            if not _is_foreseen_ledger_error(exc):
                raise
            failure = LedgerError("store_error", cause_type=type(exc).__name__)
        if failure is not None:
            raise failure

    def hold(
        self,
        *,
        workspace_id: str,
        amount_microdollars: int,
        event_id: str,
        pool_key_hash: str | None = None,
    ) -> HoldOutcome:
        _require_non_empty_text(workspace_id, "workspace_id")
        _require_non_empty_text(event_id, "event_id")
        amount = _require_non_negative_int(amount_microdollars, "amount_microdollars")
        if amount == 0:
            return HoldOutcome.ACCEPTED
        # Raised after the handler has ended: an exception raised inside one
        # carries the backend's exception, and its text, as its context.
        failure: LedgerError | None = None
        result: str | None = None
        try:
            extra = {"pool_key_hash": pool_key_hash} if pool_key_hash is not None else {}
            result = self._store.debit_workspace_guarded(
                workspace_id,
                amount,
                event_id,
                kind=AUCTION_HOLD_KIND,
                remember_refusal=True,
                **extra,
            )
        except LedgerError:
            raise
        except Exception as exc:
            if not _is_foreseen_ledger_error(exc):
                raise
            failure = LedgerError("store_error", cause_type=type(exc).__name__)
        if failure is not None:
            raise failure
        # "duplicate" may be read as accepted only because hold event ids live
        # in the dedicated ``auction_hold:<book_id>:<order_id>`` namespace that
        # nothing else uses.
        if result in ("accepted", "duplicate"):
            # A duplicate too: its first attempt may have committed and lost
            # its answer before the hook ran. The alerts mark each window they
            # have told of, so a retry after the first check sends nothing
            # more; two checks at the same moment may both send, as for
            # ordinary settles.
            if pool_key_hash is not None and self._on_key_booked:
                try:
                    self._on_key_booked(workspace_id, pool_key_hash)
                except Exception as exc:
                    # Fixed text only (the package's log rule): the hook may
                    # reach mail and storage backends whose messages are theirs.
                    logger.error(
                        "auction_ledger.key_booked_hook_failed workspace_id=%s "
                        "error_class=%s at=%s",
                        workspace_id,
                        type(exc).__name__,
                        _innermost_frame_location(exc),
                    )
            return HoldOutcome.ACCEPTED
        if result == "refused":
            return HoldOutcome.REFUSED
        if result == "insufficient":
            return HoldOutcome.UNANSWERED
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
        # Raised after the handler has ended, as in ``hold``.
        failure: LedgerError | None = None
        try:
            self._store.credit_workspace_once(workspace_id, amount, event_id)
        except ValueError as exc:
            if str(exc) not in _MISSING_CREDIT_ACCOUNT_MESSAGES:
                raise
            failure = LedgerError("missing_credit_account", cause_type=type(exc).__name__)
        except LedgerError:
            raise
        except Exception as exc:
            if not _is_foreseen_ledger_error(exc):
                raise
            failure = LedgerError("store_error", cause_type=type(exc).__name__)
        if failure is not None:
            raise failure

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
    failed: int = 0

    def freeze(self) -> KindReport:
        return KindReport(
            applied=self.applied,
            refused=self.refused,
            failed=self.failed,
        )


class _ReportAccumulator:
    __slots__ = ("_counts", "_order_errors")

    def __init__(self) -> None:
        self._counts: dict[OutboxKind, _MutableKindCounts] = {
            OutboxKind.HOLD: _MutableKindCounts(),
            OutboxKind.CHARGE: _MutableKindCounts(),
            OutboxKind.RELEASE: _MutableKindCounts(),
        }
        self._order_errors = 0

    def add_applied(self, kind: OutboxKind) -> None:
        self._counts[kind].applied += 1

    def add_refused(self, kind: OutboxKind) -> None:
        self._counts[kind].refused += 1

    def add_failed(self, kind: OutboxKind) -> None:
        self._counts[kind].failed += 1

    def add_order_error(self) -> None:
        self._order_errors += 1

    def build(self, *, next_after_outbox_id: int | None = None) -> DrainReport:
        return DrainReport(
            hold=self._counts[OutboxKind.HOLD].freeze(),
            charge=self._counts[OutboxKind.CHARGE].freeze(),
            release=self._counts[OutboxKind.RELEASE].freeze(),
            order_errors=self._order_errors,
            next_after_outbox_id=next_after_outbox_id,
        )


def _validate_hold(
    order_id: str,
    instr: LedgerInstruction,
    outbox: tuple[LedgerInstruction, ...],
    order: Order | None,
) -> str | None:
    # instr comes from the earlier pending snapshot; applied_at is fixed on that snapshot.
    if instr.applied_at is not None:
        return "instruction_already_applied"
    # Orders are never deleted, so a missing order is never a race.
    if order is None:
        return "order_not_found"
    # order_id is immutable on both auction_orders and auction_ledger_outbox.
    if instr.order_id != order_id or order.order_id != order_id:
        return "order_id_mismatch"
    # order.owner is immutable once placed.
    if not isinstance(order.owner, str) or not order.owner:
        return "order_missing_owner"
    # idempotency_key is immutable on auction_ledger_outbox.
    if instr.idempotency_key != f"hold:{order_id}" and not (
        order.api_key_hash and instr.idempotency_key == key_hold_idempotency_key(order_id)
    ):
        return "idempotency_key_mismatch"
    # Both hold amounts are immutable once written.
    if not is_whole(instr.amount_microdollars, order.hold_microdollars):
        return "non_integer_amount"
    if instr.amount_microdollars < 0 or order.hold_microdollars < 0:
        return "negative_amount"
    # Exactly one hold row is written in place_order; kind and outbox_id are immutable and rows are never deleted.
    holds = [row for row in outbox if row.kind is OutboxKind.HOLD]
    if len(holds) != 1 or holds[0].outbox_id != instr.outbox_id:
        return "unexpected_hold_row_count"
    # Hold is inserted in place_order before any other outbox row can exist; later rows get higher outbox_ids.
    if any(row.outbox_id < instr.outbox_id for row in outbox):
        return "instruction_precedes_hold"
    # order was read before outbox, and _apply_hold reaches this check only when the hold is still pending
    # in that later outbox read; applied_at only moves NULL -> non-NULL, so the hold was also pending at
    # the earlier order read, when status could only be PENDING_NEW or CANCELED.
    if order.state.status not in (OrderStatus.PENDING_NEW, OrderStatus.CANCELED):
        return f"hold_order_status:status={order.state.status.value}"
    # Both hold amounts are immutable once written.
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
    # instr comes from the pending snapshot; applied_at is fixed on that snapshot.
    if instr.applied_at is not None:
        return "instruction_already_applied"
    # Orders are never deleted.
    if order is None:
        return "order_not_found"
    # order_id is immutable on both rows.
    if instr.order_id != order_id or order.order_id != order_id:
        return "order_id_mismatch"
    # order.owner is immutable once placed.
    if not isinstance(order.owner, str) or not order.owner:
        return "order_missing_owner"
    # pending is one transactional snapshot ordered by outbox_id; another worker cannot reorder it.
    if (
        not pending
        or pending[0].outbox_id != instr.outbox_id
        or any(row.outbox_id < instr.outbox_id and row.applied_at is None for row in pending)
    ):
        return "charge_not_first_pending"
    # order is read after pending saw this charge; once an order leaves PENDING_NEW to enter the book,
    # its status never returns to PENDING_NEW or REJECTED.
    if order.state.status in (OrderStatus.PENDING_NEW, OrderStatus.REJECTED):
        return f"charge_order_status_unfunded:status={order.state.status.value}"
    # grant_id is immutable on the outbox row.
    if not isinstance(instr.grant_id, str) or not instr.grant_id:
        return "charge_missing_grant_id"
    # idempotency_key and grant_id are immutable on the outbox row.
    if instr.idempotency_key != f"charge:{instr.grant_id}":
        return "idempotency_key_mismatch"
    # All amount columns are integers; order.charged_microdollars stays an int as it grows.
    if not is_whole(
        instr.amount_microdollars,
        instr.provider_microdollars,
        instr.fee_microdollars,
        order.charged_microdollars,
    ):
        return "non_integer_amount"
    # Outbox charge split columns are immutable.
    if (
        instr.amount_microdollars <= 0
        or instr.provider_microdollars < 0
        or instr.fee_microdollars < 0
        or instr.provider_microdollars + instr.fee_microdollars != instr.amount_microdollars
    ):
        return "invalid_charge_split"
    # order is read after pending saw this charge (inserted atomically with incrementing
    # order.charged_microdollars), and order.charged_microdollars only moves up.
    if instr.amount_microdollars > order.charged_microdollars:
        return (
            f"charge_exceeds_order_charged:charge={instr.amount_microdollars}"
            f":order_charged={order.charged_microdollars}"
        )
    return None


def _validate_charge_grant(
    instr: LedgerInstruction,
    grant: Grant | None,
    order: Order,
) -> str | None:
    # Settled grants are never deleted.
    if grant is None:
        return "grant_not_found"
    # grant_id is immutable on both auction_grants and auction_ledger_outbox.
    if grant.grant_id != instr.grant_id:
        return "grant_id_mismatch"
    # order_id is immutable on both rows.
    if grant.order_id != instr.order_id:
        return "grant_order_id_mismatch"
    # settle_grant marks the grant settled in the same transaction that writes the charge,
    # and the schema trigger makes settled grants immutable.
    if grant.status is not GrantStatus.SETTLED:
        return f"grant_not_settled:status={grant.status.value}"
    # grant.buyer and order.owner are both immutable.
    if grant.buyer != order.owner:
        return "grant_buyer_mismatch"
    # Both grant.charged_microdollars (on a settled grant) and instr.amount_microdollars are immutable.
    if (
        not is_whole(grant.charged_microdollars)
        or grant.charged_microdollars != instr.amount_microdollars
    ):
        return (
            f"grant_charge_mismatch:grant={grant.charged_microdollars}"
            f":outbox={instr.amount_microdollars}"
        )
    # grant.seller is immutable.
    if not isinstance(grant.seller, str) or not grant.seller:
        return "grant_missing_seller"
    return None


def _validate_release(
    order_id: str,
    instr: LedgerInstruction,
    outbox: tuple[LedgerInstruction, ...],
    order: Order | None,
) -> tuple[LedgerInstruction | None, str | None]:
    # instr comes from the earlier pending snapshot; applied_at is fixed on that snapshot.
    if instr.applied_at is not None:
        return None, "instruction_already_applied"
    # Orders are never deleted.
    if order is None:
        return None, "order_not_found"
    # order_id is immutable on both rows.
    if instr.order_id != order_id or order.order_id != order_id:
        return None, "order_id_mismatch"
    # order.owner is immutable once placed.
    if not isinstance(order.owner, str) or not order.owner:
        return None, "order_missing_owner"
    # idempotency_key is immutable on the outbox row. A key hold's release is
    # named key-release (the book reads the hold row); a book that predates key
    # holds names every release release:, which closes the key side as well.
    if instr.idempotency_key not in (
        f"release:{order_id}", key_release_idempotency_key(order_id)
    ):
        return None, "idempotency_key_mismatch"
    # Every earlier row was already committed (serialized on the order lock before the release was
    # written) and applied before pending returned this release first; applied_at only moves NULL -> non-NULL.
    if any(row.outbox_id < instr.outbox_id and row.applied_at is None for row in outbox):
        return None, "earlier_instruction_pending"
    # Exactly one hold row exists per order; rows are never deleted and kind is immutable.
    holds = [row for row in outbox if row.kind is OutboxKind.HOLD]
    if len(holds) != 1:
        return None, "missing_or_duplicate_hold"
    hold = holds[0]
    if hold.idempotency_key != f"hold:{order_id}" and not (
        order.api_key_hash and hold.idempotency_key == key_hold_idempotency_key(order_id)
    ):
        return None, "idempotency_key_mismatch"
    if (
        instr.idempotency_key == key_release_idempotency_key(order_id)
        and hold.idempotency_key != key_hold_idempotency_key(order_id)
    ):
        return None, "idempotency_key_mismatch"
    # Hold was created before release and applied before pending returned release first; applied_at only moves one way.
    if hold.outbox_id >= instr.outbox_id or hold.applied_at is None:
        return None, "hold_not_applied"
    # At most one release row exists per order; outbox_id and kind are immutable (applied_at is not checked here
    # because another worker may mark the release applied between pending and outbox reads).
    releases = [row for row in outbox if row.kind is OutboxKind.RELEASE]
    if len(releases) != 1 or releases[0].outbox_id != instr.outbox_id:
        return None, "unexpected_release_row_count"
    # Once the release is written the order is final (open=0, granted=0), so no new charge can appear after it;
    # every earlier charge was already applied before pending returned release first and applied_at only moves one way.
    # Outbox ids are unique, so a charge can never share the release's id; like the hold above, it must be strictly earlier.
    charges = [row for row in outbox if row.kind is OutboxKind.CHARGE]
    if any(c.outbox_id >= instr.outbox_id or c.applied_at is None for c in charges):
        return None, "charge_after_or_unapplied_before_release"
    # hold.refused is immutable once hold.applied_at is set, and a refused order never gets charges.
    if hold.refused and charges:
        return None, "charges_present_on_refused_hold"
    # Amounts are immutable once the order is final.
    if not is_whole(
        instr.amount_microdollars,
        hold.amount_microdollars,
        order.hold_microdollars,
        order.charged_microdollars,
    ):
        return None, "non_integer_amount"
    # Charge amounts are immutable on the outbox rows.
    if any(not is_whole(c.amount_microdollars) or c.amount_microdollars <= 0 for c in charges):
        return None, "invalid_charge_amount"
    # Hold and release amounts are immutable.
    if instr.amount_microdollars < 0 or hold.amount_microdollars < 0:
        return None, "negative_amount"
    # Both hold amounts are immutable.
    if hold.amount_microdollars != order.hold_microdollars:
        return (
            None,
            f"hold_order_mismatch:hold={hold.amount_microdollars}:order={order.hold_microdollars}",
        )
    # Release is written only when order.state.is_final becomes True, and is_final only moves False -> True.
    if not order.state.is_final:
        return None, f"order_not_final:status={order.state.status.value}"
    # Once final (open=0, granted=0), no grant can settle, so both charge rows and order.charged_microdollars are immutable.
    charges_total = sum(c.amount_microdollars for c in charges)
    if charges_total != order.charged_microdollars:
        return (
            None,
            f"charges_order_charged_mismatch:rows={charges_total}:order={order.charged_microdollars}",
        )
    # hold, charges, and release amounts are all immutable once final.
    expected_release = hold.amount_microdollars - charges_total
    if expected_release < 0 or instr.amount_microdollars != expected_release:
        return (
            None,
            f"release_amount_mismatch:outbox={instr.amount_microdollars}:expected={expected_release}",
        )
    return hold, None


class AuctionLedgerWorker:
    """Applies pending ``auction_ledger_outbox`` rows to the credit ledger."""

    def __init__(
        self,
        book: AuctionOutboxBook,
        ledger: AuctionLedger,
        *,
        on_charge: Callable[[LedgerInstruction, Grant, Order, str], None] | None = None,
    ) -> None:
        """Build a worker for ``book`` and ``ledger``.

        When ``on_charge`` is set, it runs on every attempt of a ``charge``
        instruction (after the provider credit and even when the provider's
        share is zero) with ``(instruction, grant, order, book_id)``, where
        ``book_id`` is the exchange database's 12-hex-character identity so the
        usage record's id and the charge's ledger event id name the same
        database. Because it runs on retries, it must be idempotent; the
        instruction is marked applied only after the provider credit and the
        hook have both succeeded.
        """
        self._book = book
        self._ledger = ledger
        self._on_charge = on_charge

    def _read_book_id(self) -> str:
        raw = self._book.book_id()
        if not isinstance(raw, str) or _BOOK_ID_RE.fullmatch(raw) is None:
            raise RuntimeError("exchange book_id must be 12 lowercase hex characters")
        return raw

    def apply(self, order_id: str) -> DrainReport:
        """Apply all pending outbox instructions for ``order_id`` in write order.

        Counts every instruction processed at most once in ``applied``,
        ``refused``, or ``failed``. Unforeseen exceptions raised while no
        instruction is in hand are counted in ``order_errors`` (and included in
        ``failed``).
        """
        _require_non_empty_text(order_id, "order_id")
        book_id = self._read_book_id()
        counts = _ReportAccumulator()
        self._apply_order(order_id, book_id=book_id, counts=counts)
        return counts.build(next_after_outbox_id=None)

    def drain(self, *, limit: int = 100, after_outbox_id: int = 0) -> DrainReport:
        """Read up to ``limit`` pending rows after ``after_outbox_id`` and process their orders.

        ``after_outbox_id`` and the returned ``next_after_outbox_id`` are a
        paging cursor inside ONE pass only. ``outbox_id`` values are allotted
        at insert time rather than commit time, so a row with a lower
        ``outbox_id`` can become visible after a reader has already moved past
        it. Callers must therefore start every new pass at ``0`` and pass
        ``next_after_outbox_id`` only to continue paging within that same
        pass, never across passes.

        An order whose first pending row keeps failing or stays unanswered is
        tried at most once per ``drain`` call. In a multi-page pass where a
        later page reads another pending row for that same order, its first
        pending row is tried, counted as failed, and logged once per page.
        """
        _require_positive_int(limit, "limit")
        _require_non_negative_int(after_outbox_id, "after_outbox_id")
        book_id = self._read_book_id()
        counts = _ReportAccumulator()
        fetched = self._book.pending_ledger_instructions(
            limit=limit,
            after_outbox_id=after_outbox_id,
        )
        if not fetched:
            return counts.build(next_after_outbox_id=None)

        order_ids: list[str] = []
        seen_orders: set[str] = set()
        for instr in fetched:
            if instr.order_id not in seen_orders:
                seen_orders.add(instr.order_id)
                order_ids.append(instr.order_id)

        for order_id in order_ids:
            self._apply_order(order_id, book_id=book_id, counts=counts)

        next_cursor = fetched[-1].outbox_id if len(fetched) == limit else None
        return counts.build(next_after_outbox_id=next_cursor)

    def _apply_order(
        self,
        order_id: str,
        *,
        book_id: str,
        counts: _ReportAccumulator,
    ) -> None:
        current_instr: LedgerInstruction | None = None
        handled_outbox_ids: set[int] = set()
        try:
            while True:
                pending = self._book.pending_ledger_instructions(
                    order_id=order_id,
                    limit=_PENDING_PEEK_LIMIT,
                )
                if not pending:
                    return

                instr = pending[0]
                if instr.outbox_id in handled_outbox_ids:
                    return
                current_instr = instr

                if instr.kind is OutboxKind.HOLD:
                    # Read order BEFORE outbox: applied_at only moves NULL -> non-NULL,
                    # so a hold still pending in the later outbox read was also pending
                    # when the order was read, making the status check race-safe.
                    order = self._book.get_order(order_id)
                    outbox = self._book.list_order_outbox(order_id)
                    ok = self._apply_hold(order_id, book_id, instr, outbox, order, counts)
                elif instr.kind is OutboxKind.CHARGE:
                    order = self._book.get_order(order_id)
                    ok = self._apply_charge(order_id, book_id, instr, pending, order, counts)
                elif instr.kind is OutboxKind.RELEASE:
                    outbox = self._book.list_order_outbox(order_id)
                    order = self._book.get_order(order_id)
                    ok = self._apply_release(order_id, book_id, instr, outbox, order, counts)
                else:
                    raise RuntimeError(f"unsupported outbox instruction kind: {instr.kind!r}")
                handled_outbox_ids.add(instr.outbox_id)
                if not ok:
                    return
                current_instr = None
        except BookStopped:
            # Nothing is wrong with this order, and no other order can be
            # applied either. An instruction whose money has moved but that
            # could not be marked applied is answered the same when it is
            # applied again.
            raise
        except Exception as exc:
            where = _innermost_frame_location(exc)
            error_type = type(exc).__name__
            if current_instr is not None and isinstance(current_instr.kind, OutboxKind):
                logger.error(
                    "auction_ledger.order_error order_id=%s kind=%s outbox_id=%d "
                    "error_type=%s where=%s",
                    order_id,
                    current_instr.kind.value,
                    current_instr.outbox_id,
                    error_type,
                    where,
                )
                counts.add_failed(current_instr.kind)
            else:
                logger.error(
                    "auction_ledger.order_error order_id=%s error_type=%s where=%s",
                    order_id,
                    error_type,
                    where,
                )
                counts.add_order_error()

    def _record_invariant_failure(
        self,
        instr: LedgerInstruction,
        reason: str,
        counts: _ReportAccumulator,
    ) -> bool:
        logger.error(
            "auction_ledger.invariant_failed kind=%s outbox_id=%d order_id=%s "
            "grant_id=%s amount_microdollars=%r reason=%s",
            instr.kind.value,
            instr.outbox_id,
            instr.order_id,
            instr.grant_id,
            instr.amount_microdollars,
            reason,
        )
        counts.add_failed(instr.kind)
        return False

    def _record_ledger_failure(
        self,
        instr: LedgerInstruction,
        workspace_id: str,
        event_id: str,
        exc: Exception,
        counts: _ReportAccumulator,
    ) -> bool:
        error_type, reason = _ledger_error_fields(exc)
        level = (
            logging.ERROR
            if instr.kind is OutboxKind.RELEASE and reason == "missing_credit_account"
            else logging.WARNING
        )
        logger.log(
            level,
            "auction_ledger.failed kind=%s outbox_id=%d order_id=%s workspace_id=%s "
            "amount_microdollars=%d event_id=%s error_type=%s reason=%s",
            instr.kind.value,
            instr.outbox_id,
            instr.order_id,
            workspace_id,
            instr.amount_microdollars,
            event_id,
            error_type,
            reason,
        )
        counts.add_failed(instr.kind)
        return False

    def _record_charge_ledger_failure(
        self,
        instr: LedgerInstruction,
        provider_workspace_id: str,
        event_id: str,
        exc: Exception,
        counts: _ReportAccumulator,
    ) -> bool:
        error_type, reason = _ledger_error_fields(exc)
        logger.error(
            "auction_ledger.failed kind=%s outbox_id=%d order_id=%s grant_id=%s "
            "provider_workspace_id=%s amount_microdollars=%d provider_microdollars=%d "
            "event_id=%s error_type=%s reason=%s",
            instr.kind.value,
            instr.outbox_id,
            instr.order_id,
            instr.grant_id,
            provider_workspace_id,
            instr.amount_microdollars,
            instr.provider_microdollars,
            event_id,
            error_type,
            reason,
        )
        counts.add_failed(instr.kind)
        return False

    def _apply_hold(
        self,
        order_id: str,
        book_id: str,
        instr: LedgerInstruction,
        outbox: tuple[LedgerInstruction, ...],
        order: Order | None,
        counts: _ReportAccumulator,
    ) -> bool:
        if instr.applied_at is None:
            holds = [row for row in outbox if row.kind is OutboxKind.HOLD]
            if (
                len(holds) == 1
                and holds[0].outbox_id == instr.outbox_id
                and holds[0].applied_at is not None
            ):
                logger.debug(
                    "auction_ledger.hold_already_applied outbox_id=%d order_id=%s",
                    instr.outbox_id,
                    order_id,
                )
                return True
        reason = _validate_hold(order_id, instr, outbox, order)
        if reason is not None:
            return self._record_invariant_failure(instr, reason, counts)
        assert order is not None

        event_id = hold_event_id(book_id, order_id)
        # The order's release must fit as well, and its id is the longer one:
        # a hold whose release could never be applied would leave the buyer
        # debited with no way back.
        release_event_id = ledger_event_id(book_id, f"release:{order_id}")
        if max(len(event_id), len(release_event_id)) > MAX_LEDGER_EVENT_ID_CHARS:
            return self._record_invariant_failure(instr, "event_id_too_long", counts)
        if instr.amount_microdollars == 0:
            outcome = HoldOutcome.ACCEPTED
            ledger_called = False
        else:
            ledger_called = True
            try:
                extra = (
                    {"pool_key_hash": order.api_key_hash}
                    if instr.idempotency_key == key_hold_idempotency_key(order_id)
                    else {}
                )
                outcome = self._ledger.hold(
                    workspace_id=order.owner,
                    amount_microdollars=instr.amount_microdollars,
                    event_id=event_id,
                    **extra,
                )
            except Exception as exc:
                if _is_foreseen_ledger_error(exc):
                    return self._record_ledger_failure(instr, order.owner, event_id, exc, counts)
                raise

        if outcome is HoldOutcome.UNANSWERED:
            logger.warning(
                "auction_ledger.hold_unanswered kind=%s outbox_id=%d order_id=%s "
                "workspace_id=%s amount_microdollars=%d event_id=%s",
                instr.kind.value,
                instr.outbox_id,
                order_id,
                order.owner,
                instr.amount_microdollars,
                event_id,
            )
            counts.add_failed(OutboxKind.HOLD)
            return False
        if outcome is HoldOutcome.ACCEPTED:
            refused = False
        elif outcome is HoldOutcome.REFUSED:
            refused = True
        else:
            raise RuntimeError(f"unexpected hold outcome: {outcome!r}")

        try:
            self._book.record_hold_result(order_id, refused=refused)
        except ConflictError:
            logger.error(
                "auction_ledger.hold_answer_conflict kind=%s outbox_id=%d order_id=%s "
                "workspace_id=%s amount_microdollars=%d event_id=%s outcome=%s",
                instr.kind.value,
                instr.outbox_id,
                order_id,
                order.owner,
                instr.amount_microdollars,
                event_id,
                outcome.value,
            )
            counts.add_failed(OutboxKind.HOLD)
            return False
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
        if refused:
            counts.add_refused(OutboxKind.HOLD)
        else:
            counts.add_applied(OutboxKind.HOLD)
        return True

    def _apply_charge(
        self,
        order_id: str,
        book_id: str,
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
        grant_reason = _validate_charge_grant(instr, grant, order)
        if grant_reason is not None or grant is None:
            return self._record_invariant_failure(instr, grant_reason or "grant_not_found", counts)

        event_id = ledger_event_id(book_id, instr.idempotency_key)
        if len(event_id) > MAX_LEDGER_EVENT_ID_CHARS:
            return self._record_invariant_failure(instr, "event_id_too_long", counts)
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

        if self._on_charge is not None:
            try:
                self._on_charge(instr, grant, order, book_id)
            except Exception as exc:
                if _is_foreseen_ledger_error(exc):
                    return self._record_charge_ledger_failure(
                        instr, grant.seller, event_id, exc, counts
                    )
                raise

        self._book.mark_ledger_instruction_applied(instr.outbox_id)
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
        counts.add_applied(OutboxKind.CHARGE)
        return True

    def _apply_release(
        self,
        order_id: str,
        book_id: str,
        instr: LedgerInstruction,
        outbox: tuple[LedgerInstruction, ...],
        order: Order | None,
        counts: _ReportAccumulator,
    ) -> bool:
        hold, reason = _validate_release(order_id, instr, outbox, order)
        if reason is not None or hold is None:
            return self._record_invariant_failure(instr, reason or "invalid_release", counts)
        assert order is not None

        # The wallet credit is named release:<order_id> whatever the instruction
        # is named (a key release is longer): the hold preflight checked that
        # this id fits, and a worker that predates key releases names it so too.
        event_id = ledger_event_id(book_id, f"release:{order_id}")
        if len(event_id) > MAX_LEDGER_EVENT_ID_CHARS:
            return self._record_invariant_failure(instr, "event_id_too_long", counts)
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

        # Closing the key side is required even when the entire hold sold.
        # A crash after the wallet credit replays both operations safely.
        # ledger_called (logged below) is the wallet credit; key_settled is this.
        key_settled = bool(
            not hold.refused
            and hold.amount_microdollars
            and hold.idempotency_key == key_hold_idempotency_key(order_id)
        )
        if key_settled:
            try:
                self._ledger.settle_key(
                    workspace_id=order.owner,
                    key_hash=order.api_key_hash,
                    hold_event_id=hold_event_id(book_id, order_id),
                    hold_microdollars=hold.amount_microdollars,
                    actual_microdollars=hold.amount_microdollars - instr.amount_microdollars,
                )
            except Exception as exc:
                if _is_foreseen_ledger_error(exc):
                    key_event_id = hold_event_id(book_id, order_id)
                    if _ledger_error_fields(exc)[1] == "pool_key_hold_mismatch":
                        # Retrying cannot mend the marker: the release stays
                        # pending until an operator reads the hold's marker.
                        logger.error(
                            "auction_ledger.key_settle_mismatch outbox_id=%d order_id=%s "
                            "workspace_id=%s hold_event_id=%s",
                            instr.outbox_id, order_id, order.owner, key_event_id,
                        )
                    return self._record_ledger_failure(
                        instr, order.owner, key_event_id, exc, counts
                    )
                raise
        self._book.mark_ledger_instruction_applied(instr.outbox_id)
        logger.info(
            "auction_ledger.applied kind=%s outbox_id=%d order_id=%s workspace_id=%s "
            "amount_microdollars=%d event_id=%s hold_refused=%s ledger_called=%s key_settled=%s",
            instr.kind.value,
            instr.outbox_id,
            order_id,
            order.owner,
            instr.amount_microdollars,
            event_id,
            hold.refused,
            ledger_called,
            key_settled,
        )
        counts.add_applied(OutboxKind.RELEASE)
        return True
