"""The stored form of a Pool book's mark, shared by every store.

One row for each exchange database, keyed by that database's own identity
(``book_id``). It never expires: the fence in ``token_auction/fence.py`` reads
it to notice that the database was put back to an earlier moment.
"""

from __future__ import annotations

import re
from typing import Any

from trusted_router.storage_models import iso_now

POOL_BOOK_MARK_KIND = "pool_book_mark"

_BOOK_ID = re.compile(r"[0-9a-f]{12}")


def check_pool_book_id(book_id: object) -> str:
    """Require twelve lowercase hexadecimal characters, as the exchange's schema does."""
    if not isinstance(book_id, str) or _BOOK_ID.fullmatch(book_id) is None:
        raise ValueError("book_id must be twelve lowercase hexadecimal characters")
    return book_id


def check_pool_book_mark(mark: object) -> int:
    """Require a whole number that is not negative."""
    if isinstance(mark, bool) or not isinstance(mark, int) or mark < 0:
        raise ValueError("mark must be a non-negative whole number")
    return mark


def pool_book_mark_body(mark: int) -> dict[str, Any]:
    return {"mark": check_pool_book_mark(mark), "updated_at": iso_now()}


def parse_pool_book_mark(body: object) -> int:
    """Read the mark back. A row that holds no mark is an error, never "no row"."""
    if not isinstance(body, dict):
        raise ValueError("the stored mark is not an object")
    return check_pool_book_mark(body.get("mark"))
