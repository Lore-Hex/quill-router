"""The token auction.

Buyers post deadline orders for a capability grade; providers offer idle
capacity; a call auction clears each grade at one price per round.
docs/design/token-auction.md is the specification.

Importing this package loads only pure data (``GRADE_INDEX_CODES``) and tiny
string helpers: it does no I/O and imports no submodules, database drivers, or
control-plane code, so ``trusted_router.config`` can import it without pulling
in ``psycopg``, ``psycopg_pool``, or reading ``schema.sql``.

The rules are pure: ``clearing``, ``lifecycle``, and ``pricing`` do no I/O,
read no clock, and import nothing from the control plane, so every rule in them
can be tested exhaustively. ``book`` persists them to the exchange database
(``schema.sql``), ``ledger`` applies its outbox to the credit ledger, and
``service``, ``tick_cli``, and ``schema_cli`` wire the pool and scheduled jobs.
"""

from __future__ import annotations

_OPEN_GRADE_SUFFIX = "-open"

# Capability grade name -> NYTE Token Index quote code (content/token_index.py).
GRADE_INDEX_CODES: dict[str, str] = {
    "frontier": "AAA",
    "advanced": "A",
    "professional": "B",
    "efficient": "C",
    "advanced-open": "A",
    "professional-open": "B",
    "efficient-open": "C",
}


def is_open_grade(grade: str) -> bool:
    """Return True iff ``grade`` is an open-provider capability grade."""
    return grade.endswith(_OPEN_GRADE_SUFFIX) and grade != _OPEN_GRADE_SUFFIX


def plain_grade(grade: str) -> str:
    """Return ``grade`` without its ``-open`` suffix."""
    return grade.removesuffix(_OPEN_GRADE_SUFFIX) if is_open_grade(grade) else grade
