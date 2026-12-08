"""The fence against an exchange database put back to an earlier moment.

The credit ledger does not go back when the exchange database does, so a book
that simply carried on after a restore would clear, charge and release again
what the ledger has already settled. The fence notices and stops the book.

The book keeps a mark (``auction_fence.mark``) that only grows. Every run of
the round job, before anything else:

1. reads the mark that the credit store holds for this book's ``book_id``;
2. in one transaction with the fence row locked, compares it with the book's
   own mark. A credit store ahead of the book means the book has lost history:
   the run records a stop in the book and does nothing else. Otherwise it
   raises the book's mark by one;
3. writes the raised mark to the credit store;
4. records in the book that it was verified (``verified_at``).

The order matters. The book's mark is raised and committed before the credit
store learns of it, so at any moment the credit store's mark is one the book
has already held: no failed write, no second run at the same time and no
failover (which loses nothing that was committed) can put the credit store
ahead. Only losing committed history can. The credit store is read before the
fence row is locked for the same reason: the value read can only be older than
the book's, never newer.

The credit store is touched by complete primary key only, at most one read and
one write for each run.

What a stop does: ``AuctionBook`` refuses every change that could move work or
money (``BookStopped``). What a missing verification does: a new order is not
registered and no grant is claimed unless a run verified the book within
``VERIFIED_MAX_AGE_SECONDS``, so that a book which has just been put back takes
neither before a run has looked at it.

What it cannot see: a restore to a moment after the last mark, which can be a
minute or, while the schedule is paused, much longer ago. ``BookFence.stop`` is
for that: an operator runs it before a restore.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, Protocol

from psycopg_pool import ConnectionPool

logger = logging.getLogger(__name__)

# How long one verification by the round job lets orders be registered and
# grants be claimed. The job runs every minute.
VERIFIED_MAX_AGE_SECONDS = 600

STOP_REASON_RESTORED = "restored"
STOP_REASON_OPERATOR = "operator"


class BookMarkStore(Protocol):
    """Where the credit store keeps each book's mark: one row for each ``book_id``."""

    def get_pool_book_mark(self, book_id: str) -> int | None: ...

    def put_pool_book_mark(self, book_id: str, mark: int) -> None: ...


class TickFence(Protocol):
    """What ``AuctionService`` needs of the fence."""

    def check(self) -> FenceReport: ...

    def require_verified(self) -> None: ...


class FenceOutcome(StrEnum):
    """What one check found."""

    OPEN = "open"
    STOPPED = "stopped"
    UNVERIFIED = "unverified"


@dataclass(frozen=True, slots=True)
class FenceReport:
    """Result of one ``check``.

    ``OPEN``: the book is not behind, and both sides hold the raised mark.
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

    def check(self) -> FenceReport:
        """The round job's check. Never raises an ``Exception``."""
        raise NotImplementedError

    def require_verified(self) -> None:
        """Raise ``BookStopped`` unless the book is running and recently verified."""
        raise NotImplementedError

    def state(self) -> FenceState:
        """Read the fence row."""
        raise NotImplementedError

    def ledger_mark(self) -> int | None:
        """Read the credit store's mark for this book."""
        raise NotImplementedError

    def stop(self) -> FenceState:
        """Stop the book by hand, and put the credit store's mark ahead of the book's."""
        raise NotImplementedError

    def clear(self, *, ledger_mark: int) -> FenceState:
        """Clear the stop that recorded ``ledger_mark``, after reconciliation."""
        raise NotImplementedError
