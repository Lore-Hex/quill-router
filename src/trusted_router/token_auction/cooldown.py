"""Timed provider-wide Pool admission holds; ordinary routing is unaffected."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from trusted_router.safe_logging import safe_log
from trusted_router.token_auction.alerts import PauseCause, log_field

if TYPE_CHECKING:
    import psycopg

log = logging.getLogger(__name__)


def ready(conn: psycopg.Connection[Any]) -> bool:
    # Adding the column enables the new policy. Rebuilding its index must
    # never make a still-active provider eligible.
    return conn.execute(
        """SELECT 1 FROM pg_attribute WHERE attrelid = to_regclass('auction_overload_pauses')
           AND attname = 'cooldown_until' AND NOT attisdropped"""
    ).fetchone() is not None


def held_providers(conn: psycopg.Connection[Any]) -> list[str]:
    rows = conn.execute(
        """SELECT DISTINCT o.provider FROM auction_overload_pauses p
           JOIN auction_offers o ON o.offer_id = p.offer_id
           WHERE p.cooldown_until > statement_timestamp()"""
    ).fetchall()
    return [r[0] for r in rows]


PAUSE_CAUSE_SQL = """SELECT p.status_codes, p.last_status_code, p.account_reports
   FROM auction_overload_pauses p WHERE p.offer_id = %s AND p.resume_event_id = (
       SELECT COALESCE(max(event_id), 0) FROM auction_events
       WHERE kind = 'offer_resumed' AND offer_id = p.offer_id)"""


def pause_cause(conn: psycopg.Connection[Any], offer_id: str) -> PauseCause | None:
    """What the gateways reported for the offer's error pause in its current live
    period (the row the overload watch writes in the pausing transaction), or None.

    Only the alert uses it, so it never raises: it reads in a savepoint, and a
    read that fails or a row it cannot parse (or that names a status outside
    100-599) gives None, leaving the pause that
    is being committed as it is.
    """
    try:
        with conn.transaction():
            row = conn.execute(PAUSE_CAUSE_SQL, [offer_id]).fetchone()
        if row is None:
            return None
        codes = tuple(int(part) for part in str(row[0]).split(",") if part.strip())
        last = int(row[1])
        if not all(100 <= code <= 599 for code in (*codes, last)):
            raise ValueError("pause row names a status outside 100-599")
        return PauseCause(status_codes=codes, last_status_code=last, account_reports=int(row[2]))
    except Exception as exc:  # noqa: BLE001 - the alert's detail must never stop a pause
        safe_log(
            log,
            logging.WARNING,
            "auction_cooldown.pause_cause_unreadable offer_id=%s error_type=%s",
            log_field(offer_id),
            type(exc).__name__,
        )
        return None


def has_timed_pause(conn: psycopg.Connection[Any], offer_id: str) -> bool:
    # Called under the offer lock. An explicit manual pause must supersede
    # the timer, but not relabel an undated, legacy error hold.
    return ready(conn) and conn.execute(
        """SELECT 1 FROM auction_overload_pauses p WHERE p.offer_id = %s
           AND p.cooldown_until IS NOT NULL AND p.resume_event_id = (
               SELECT COALESCE(max(event_id), 0) FROM auction_events
               WHERE kind = 'offer_resumed' AND offer_id = p.offer_id)""", [offer_id],
    ).fetchone() is not None
