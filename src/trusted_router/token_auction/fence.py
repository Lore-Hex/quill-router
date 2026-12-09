"""The fence against an exchange database put back to an earlier moment.

The credit ledger does not go back when the exchange database does, so a book
that simply carried on after a restore would clear, charge and release again
what the ledger has already settled. The fence notices and stops the book.

The book keeps a mark (``auction_fence.mark``) that only grows. The credit
store also holds a rounds pause switch (kind ``pool_rounds_pause``, id
``pause``) so an operator can pause rounds across every runner without a
restore or a release undoing it. Every run of the round job or worker, before
anything else:

1. reads the rounds pause switch in the credit store. If rounds are paused, the
   run logs ``auction_fence.paused``, returns ``PAUSED`` and stops without
   reading the exchange database or the mark, and without writing anywhere;
2. reads the book's ``book_id`` and the mark that the credit store holds for
   it;
3. in one transaction with the fence row locked, compares it with the book's
   own mark. A credit store ahead of the book means the book has lost history:
   the run records a stop in the book and does nothing else. Otherwise it
   raises the book's mark by one;
4. writes the raised mark to the credit store;
5. records in the book that it was verified (``verified_at``), unless the mark
   it has just raised is no longer there: then the book was put back meanwhile,
   and the run stops it.

The order matters. The book's mark is raised and committed before the credit
store learns of it, so at any moment the credit store's mark is one the book
has already held: no failed write, no second run at the same time and no
failover (which loses nothing that was committed) can put the credit store
ahead. Only losing committed history can. The credit store is read before the
fence row is locked for the same reason: the value read can only be older than
the book's, never newer.

The credit store is touched by complete primary key only, at most two reads and
one write for each run.

What a stop does: ``AuctionBook`` refuses every change that could move work or
money (``BookStopped``). What a missing verification does: a new order is not
registered, no grant is claimed and the gateway's calls move no money unless a
run verified the book within ``VERIFIED_MAX_AGE_SECONDS``, so that a book put
back by longer than that takes neither before a run has looked at it.

What it cannot see: a restore to a moment after the last mark, which can be a
minute or, while the schedule is paused, much longer ago. ``BookFence.stop`` is
for that: an operator runs it before a restore.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol

import psycopg
from psycopg import errors
from psycopg_pool import ConnectionPool

from trusted_router.token_auction.book import BookStopped, RuleError, _append_event

logger = logging.getLogger(__name__)

# How long one verification by the round job lets orders be registered and
# grants be claimed. The job runs every minute.
VERIFIED_MAX_AGE_SECONDS = 600

STOP_REASON_RESTORED = "restored"
STOP_REASON_OPERATOR = "operator"


class BookMarkUnavailable(Exception):
    """The credit store could not be read or written for this book's mark.

    Carries only fixed text and the error type name, with neither
    ``__cause__`` nor ``__context__``.
    """

    def __init__(self, error_type: str) -> None:
        self.error_type = error_type
        super().__init__(f"book mark store unavailable (error_type={error_type})")


class ClearRefused(RuleError):
    """A stop was not cleared.

    ``reason`` is ``not_stopped``, ``other_mark`` (the stop records another
    mark than the one named) or ``mark_moved`` (the credit store's mark is past
    the one the stop records).
    """

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"the stop was not cleared ({reason})")


def _innermost_frame_location(exc: BaseException) -> str:
    tb = exc.__traceback__
    if tb is None:
        return "<unknown>:<unknown>:0"
    while tb.tb_next is not None:
        tb = tb.tb_next
    frame = tb.tb_frame
    filename = Path(frame.f_code.co_filename).name
    return f"{filename}:{frame.f_code.co_name}:{tb.tb_lineno}"


def _error_type_name(exc: BaseException) -> str:
    error_type = getattr(exc, "error_type", None)
    if isinstance(error_type, str) and error_type:
        return error_type
    return type(exc).__name__


def _to_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.astimezone(UTC)


def _validated_mark(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("credit store returned an invalid book mark")
    return int(value)


def _validated_paused(value: object) -> bool:
    if not isinstance(value, bool):
        raise ValueError("credit store returned an invalid rounds pause value")
    return value


def _state_from_row(row: tuple[Any, ...]) -> FenceState:
    return FenceState(
        mark=int(row[0]),
        verified_at=_to_utc(row[1]),
        stopped_at=_to_utc(row[2]),
        stop_reason=str(row[3]),
        stop_ledger_mark=None if row[4] is None else int(row[4]),
    )


def _record_restored_stop(
    conn: psycopg.Connection[Any], *, book_mark: int, ledger_mark: int
) -> None:
    """Stop the book because the credit store's mark is ahead of it."""
    conn.execute(
        """
        UPDATE auction_fence
        SET stopped_at = clock_timestamp(),
            stop_reason = %s,
            stop_ledger_mark = %s
        WHERE singleton
        """,
        [STOP_REASON_RESTORED, ledger_mark],
    )
    _append_event(
        conn,
        kind="book_stopped",
        grade="",
        detail={
            "reason": STOP_REASON_RESTORED,
            "mark": book_mark,
            "ledger_mark": ledger_mark,
        },
    )


def _log_stopped(reason: str, book_mark: int, ledger_mark: int | None) -> None:
    logger.error(
        "auction_fence.stopped reason=%s book_mark=%d ledger_mark=%s",
        reason,
        book_mark,
        "none" if ledger_mark is None else ledger_mark,
    )


def _unverified_report(
    step: str,
    exc: Exception,
    *,
    book_mark: int | None = None,
    ledger_mark: int | None = None,
) -> FenceReport:
    error_type = _error_type_name(exc)
    logger.error(
        "auction_fence.unverified step=%s error_type=%s where=%s",
        step,
        error_type,
        _innermost_frame_location(exc),
    )
    return FenceReport(
        outcome=FenceOutcome.UNVERIFIED,
        book_mark=book_mark,
        ledger_mark=ledger_mark,
        error_type=error_type,
    )


class BookMarkStore(Protocol):
    """Where the credit store keeps each book's mark and the rounds pause switch."""

    def get_pool_book_mark(self, book_id: str) -> int | None: ...

    def put_pool_book_mark(self, book_id: str, mark: int) -> None: ...

    def get_pool_rounds_paused(self) -> bool: ...

    def put_pool_rounds_paused(self, paused: bool) -> None: ...


class TickFence(Protocol):
    """What ``AuctionService`` needs of the fence."""

    def check(self) -> FenceReport: ...

    def require_verified(self) -> None: ...

    def paused(self) -> bool: ...


class FenceOutcome(StrEnum):
    """What one check found."""

    OPEN = "open"
    PAUSED = "paused"
    STOPPED = "stopped"
    UNVERIFIED = "unverified"


@dataclass(frozen=True, slots=True)
class FenceReport:
    """Result of one ``check``.

    ``OPEN``: the book is not behind, and both sides hold the raised mark.
    ``PAUSED``: an operator paused rounds in the credit store; nothing was
    written and no round may run.
    ``STOPPED``: the book is stopped, by this check or before it.
    ``UNVERIFIED``: something could not be read or written; nothing was found
    wrong and nothing may run. ``error_type`` is then the exception's type name.
    """

    outcome: FenceOutcome
    book_mark: int | None = None
    ledger_mark: int | None = None
    stop_reason: str = ""
    error_type: str | None = None


@dataclass(frozen=True, slots=True)
class FenceState:
    """The row of ``auction_fence``."""

    mark: int
    verified_at: datetime | None
    stopped_at: datetime | None
    stop_reason: str
    stop_ledger_mark: int | None


def _require_clearable(state: FenceState, ledger_mark: int) -> None:
    if state.stopped_at is None or state.stop_ledger_mark is None:
        raise ClearRefused("not_stopped")
    if state.stop_ledger_mark != ledger_mark:
        raise ClearRefused("other_mark")


class BookFence:
    """Compares the book's mark with the credit store's, and stops or clears the book."""

    def __init__(
        self,
        pool: ConnectionPool[Any],
        marks: BookMarkStore,
        *,
        book_id: Callable[[], str],
    ) -> None:
        self._pool = pool
        self._marks = marks
        self._book_id = book_id

    def _read_book_id_or_missing(self) -> str:
        missing = False
        try:
            return self._book_id()
        except errors.UndefinedTable:
            missing = True
        if missing:
            logger.error("auction_fence.missing")
            raise BookStopped("missing")
        raise AssertionError("unreachable")

    def check(self) -> FenceReport:
        """The round job's check. Never raises an ``Exception``."""
        try:
            rounds_paused = _validated_paused(self._marks.get_pool_rounds_paused())
        except Exception as exc:
            return _unverified_report("read_pause", exc)
        if rounds_paused:
            logger.warning("auction_fence.paused")
            return FenceReport(outcome=FenceOutcome.PAUSED)

        try:
            book_id = self._book_id()
        except errors.UndefinedTable:
            logger.error("auction_fence.missing")
            return FenceReport(
                outcome=FenceOutcome.UNVERIFIED,
                error_type="UndefinedTable",
            )
        except Exception as exc:
            return _unverified_report("read_identity", exc)

        try:
            ledger_mark = _validated_mark(self._marks.get_pool_book_mark(book_id))
        except Exception as exc:
            return _unverified_report("read_mark", exc)

        missing_row = False
        stopped_mark: int | None = None
        stopped_reason = ""
        new_mark: int | None = None
        try:
            with self._pool.connection() as conn, conn.transaction():
                row = conn.execute(
                    """
                    SELECT mark, verified_at, stopped_at, stop_reason, stop_ledger_mark
                    FROM auction_fence
                    WHERE singleton
                    FOR UPDATE
                    """
                ).fetchone()
                if row is None:
                    missing_row = True
                else:
                    book_mark = int(row[0])
                    stopped_at = row[2]
                    if stopped_at is not None:
                        stopped_mark = book_mark
                        stopped_reason = str(row[3])
                    elif ledger_mark is not None and ledger_mark > book_mark:
                        _record_restored_stop(conn, book_mark=book_mark, ledger_mark=ledger_mark)
                        stopped_mark = book_mark
                        stopped_reason = STOP_REASON_RESTORED
                    else:
                        new_mark = book_mark + 1
                        conn.execute(
                            """
                            UPDATE auction_fence
                            SET mark = %s
                            WHERE singleton
                            """,
                            [new_mark],
                        )
        except errors.UndefinedTable:
            logger.error("auction_fence.missing")
            return FenceReport(
                outcome=FenceOutcome.UNVERIFIED,
                ledger_mark=ledger_mark,
                error_type="UndefinedTable",
            )
        except Exception as exc:
            return _unverified_report("advance", exc, ledger_mark=ledger_mark)

        if missing_row:
            logger.error("auction_fence.missing")
            return FenceReport(
                outcome=FenceOutcome.UNVERIFIED,
                ledger_mark=ledger_mark,
                error_type="BookStopped",
            )
        if stopped_mark is not None:
            _log_stopped(stopped_reason, stopped_mark, ledger_mark)
            return FenceReport(
                outcome=FenceOutcome.STOPPED,
                book_mark=stopped_mark,
                ledger_mark=ledger_mark,
                stop_reason=stopped_reason,
            )

        assert new_mark is not None
        try:
            self._marks.put_pool_book_mark(book_id, new_mark)
        except Exception as exc:
            return _unverified_report(
                "write_mark",
                exc,
                book_mark=new_mark,
                ledger_mark=ledger_mark,
            )

        confirm_missing = False
        confirm_stopped_mark: int | None = None
        confirm_stopped_reason = ""
        try:
            with self._pool.connection() as conn, conn.transaction():
                row = conn.execute(
                    """
                    SELECT mark, stopped_at, stop_reason
                    FROM auction_fence
                    WHERE singleton
                    FOR UPDATE
                    """
                ).fetchone()
                if row is None:
                    confirm_missing = True
                elif row[1] is not None:
                    confirm_stopped_mark = int(row[0])
                    confirm_stopped_reason = str(row[2])
                elif int(row[0]) < new_mark:
                    # This run has committed new_mark, so the book was put back
                    # between the two transactions.
                    confirm_stopped_mark = int(row[0])
                    confirm_stopped_reason = STOP_REASON_RESTORED
                    _record_restored_stop(
                        conn, book_mark=confirm_stopped_mark, ledger_mark=new_mark
                    )
                else:
                    conn.execute(
                        """
                        UPDATE auction_fence
                        SET verified_at = clock_timestamp()
                        WHERE singleton AND stopped_at IS NULL
                        """
                    )
        except errors.UndefinedTable:
            logger.error("auction_fence.missing")
            return FenceReport(
                outcome=FenceOutcome.UNVERIFIED,
                book_mark=new_mark,
                ledger_mark=new_mark,
                error_type="UndefinedTable",
            )
        except Exception as exc:
            return _unverified_report(
                "confirm",
                exc,
                book_mark=new_mark,
                ledger_mark=new_mark,
            )

        if confirm_missing:
            logger.error("auction_fence.missing")
            return FenceReport(
                outcome=FenceOutcome.UNVERIFIED,
                book_mark=new_mark,
                ledger_mark=new_mark,
                error_type="BookStopped",
            )
        if confirm_stopped_mark is not None:
            _log_stopped(confirm_stopped_reason, confirm_stopped_mark, new_mark)
            return FenceReport(
                outcome=FenceOutcome.STOPPED,
                book_mark=confirm_stopped_mark,
                ledger_mark=new_mark,
                stop_reason=confirm_stopped_reason,
            )
        return FenceReport(
            outcome=FenceOutcome.OPEN,
            book_mark=new_mark,
            ledger_mark=new_mark,
        )

    def require_verified(self) -> None:
        """Raise ``BookStopped`` unless the book is running and recently verified."""
        row: tuple[Any, ...] | None = None
        missing = False
        try:
            with self._pool.connection() as conn, conn.transaction():
                row = conn.execute(
                    """
                    SELECT
                        stopped_at IS NOT NULL,
                        verified_at IS NOT NULL
                            AND clock_timestamp() - verified_at <= make_interval(secs => %s)
                    FROM auction_fence
                    WHERE singleton
                    """,
                    [VERIFIED_MAX_AGE_SECONDS],
                ).fetchone()
        except errors.UndefinedTable:
            missing = True
        if missing or row is None:
            logger.error("auction_fence.missing")
            raise BookStopped("missing")
        stopped, verified_recently = bool(row[0]), bool(row[1])
        if stopped:
            raise BookStopped("stopped")
        if not verified_recently:
            logger.warning("auction_fence.refused reason=unverified")
            raise BookStopped("unverified")

    def state(self) -> FenceState:
        """Read the fence row."""
        row: tuple[Any, ...] | None = None
        missing = False
        try:
            with self._pool.connection() as conn, conn.transaction():
                row = conn.execute(
                    """
                    SELECT mark, verified_at, stopped_at, stop_reason, stop_ledger_mark
                    FROM auction_fence
                    WHERE singleton
                    """
                ).fetchone()
        except errors.UndefinedTable:
            missing = True
        if missing or row is None:
            logger.error("auction_fence.missing")
            raise BookStopped("missing")
        return _state_from_row(row)

    def ledger_mark(self) -> int | None:
        """Read the credit store's mark for this book."""
        book_id = self._book_id()
        return _validated_mark(self._marks.get_pool_book_mark(book_id))

    def paused(self) -> bool:
        """Read whether Pool rounds are paused in the credit store."""
        error_type: str | None = None
        result = False
        try:
            result = _validated_paused(self._marks.get_pool_rounds_paused())
        except Exception as exc:
            error_type = _error_type_name(exc)
        if error_type is not None:
            raise BookMarkUnavailable(error_type)
        return result

    def set_paused(self, paused: bool) -> None:
        """Write whether Pool rounds are paused in the credit store."""
        if not isinstance(paused, bool):
            raise ValueError("paused must be a boolean")
        error_type: str | None = None
        try:
            self._marks.put_pool_rounds_paused(paused)
        except Exception as exc:
            error_type = _error_type_name(exc)
        if error_type is not None:
            raise BookMarkUnavailable(error_type)

    def stop(self) -> FenceState:
        """Stop the book by hand, and put the credit store's mark ahead of the book's.

        A book that is stopped already stays as it is, except that the mark its
        stop records follows a credit store that has moved past it. Running it
        again finishes a call that could not reach the credit store.
        """
        book_id = self._read_book_id_or_missing()
        read_error_type: str | None = None
        ledger_mark: int | None = None
        try:
            ledger_mark = _validated_mark(self._marks.get_pool_book_mark(book_id))
        except Exception as exc:
            read_error_type = _error_type_name(exc)

        row: tuple[Any, ...] | None = None
        missing = False
        try:
            with self._pool.connection() as conn, conn.transaction():
                row = conn.execute(
                    """
                    SELECT mark, verified_at, stopped_at, stop_reason, stop_ledger_mark
                    FROM auction_fence
                    WHERE singleton
                    FOR UPDATE
                    """
                ).fetchone()
                if row is not None and row[2] is None:
                    book_mark = int(row[0])
                    target_mark = max(book_mark, ledger_mark or 0) + 1
                    updated = conn.execute(
                        """
                        UPDATE auction_fence
                        SET stopped_at = clock_timestamp(),
                            stop_reason = %s,
                            stop_ledger_mark = %s
                        WHERE singleton
                        RETURNING mark, verified_at, stopped_at, stop_reason, stop_ledger_mark
                        """,
                        [STOP_REASON_OPERATOR, target_mark],
                    ).fetchone()
                    assert updated is not None
                    _append_event(
                        conn,
                        kind="book_stopped",
                        grade="",
                        detail={
                            "reason": STOP_REASON_OPERATOR,
                            "mark": book_mark,
                            "ledger_mark": target_mark,
                        },
                    )
                    row = updated
                elif row is not None and ledger_mark is not None and ledger_mark > row[4]:
                    updated = conn.execute(
                        """
                        UPDATE auction_fence
                        SET stop_ledger_mark = %s
                        WHERE singleton
                        RETURNING mark, verified_at, stopped_at, stop_reason, stop_ledger_mark
                        """,
                        [ledger_mark],
                    ).fetchone()
                    assert updated is not None
                    _append_event(
                        conn,
                        kind="book_stopped",
                        grade="",
                        detail={
                            "reason": str(row[3]),
                            "mark": int(row[0]),
                            "ledger_mark": ledger_mark,
                        },
                    )
                    row = updated
        except errors.UndefinedTable:
            missing = True
        if missing or row is None:
            logger.error("auction_fence.missing")
            raise BookStopped("missing")

        state = _state_from_row(row)
        if read_error_type is not None:
            raise BookMarkUnavailable(read_error_type)

        assert state.stop_ledger_mark is not None
        if ledger_mark is None or ledger_mark < state.stop_ledger_mark:
            write_error_type: str | None = None
            try:
                self._marks.put_pool_book_mark(book_id, state.stop_ledger_mark)
            except Exception as exc:
                write_error_type = _error_type_name(exc)
            if write_error_type is not None:
                raise BookMarkUnavailable(write_error_type)
        return state

    def clear(self, *, ledger_mark: int) -> FenceState:
        """Clear the stop that recorded ``ledger_mark``, after reconciliation.

        Refuses (``ClearRefused``) if the credit store has moved past that mark.
        Rounds run by another copy of this book move it, and what they did was
        not reconciled. A call of this method that failed half-way also moves
        it, by one.

        Both marks end up past the one the stop recorded, so that no later stop
        can record the same one and be cleared by the same command. The credit
        store's goes first: if it cannot be written (``BookMarkUnavailable``)
        the book stays stopped. A run that sees it ahead meanwhile finds the
        book stopped already.
        """
        if isinstance(ledger_mark, bool) or not isinstance(ledger_mark, int):
            raise RuleError("ledger_mark must be a whole number")

        before = self.state()
        _require_clearable(before, ledger_mark)
        book_id = self._read_book_id_or_missing()
        new_mark = max(before.mark, ledger_mark) + 1
        store_error_type: str | None = None
        store_mark: int | None = None
        try:
            store_mark = _validated_mark(self._marks.get_pool_book_mark(book_id))
            if store_mark is None or store_mark <= ledger_mark:
                self._marks.put_pool_book_mark(book_id, new_mark)
        except Exception as exc:
            store_error_type = _error_type_name(exc)
        if store_error_type is not None:
            raise BookMarkUnavailable(store_error_type)
        if store_mark is not None and store_mark > ledger_mark:
            raise ClearRefused("mark_moved")

        row: tuple[Any, ...] | None = None
        missing = False
        try:
            with self._pool.connection() as conn, conn.transaction():
                row = conn.execute(
                    """
                    SELECT mark, verified_at, stopped_at, stop_reason, stop_ledger_mark
                    FROM auction_fence
                    WHERE singleton
                    FOR UPDATE
                    """
                ).fetchone()
                if row is not None:
                    _require_clearable(_state_from_row(row), ledger_mark)
                    row = conn.execute(
                        """
                        UPDATE auction_fence
                        SET mark = %s,
                            verified_at = NULL,
                            stopped_at = NULL,
                            stop_reason = '',
                            stop_ledger_mark = NULL
                        WHERE singleton
                        RETURNING mark, verified_at, stopped_at, stop_reason, stop_ledger_mark
                        """,
                        [new_mark],
                    ).fetchone()
                    assert row is not None
                    _append_event(
                        conn,
                        kind="book_cleared",
                        grade="",
                        detail={"mark": new_mark, "ledger_mark": ledger_mark},
                    )
        except errors.UndefinedTable:
            missing = True
        if missing or row is None:
            logger.error("auction_fence.missing")
            raise BookStopped("missing")
        return _state_from_row(row)
