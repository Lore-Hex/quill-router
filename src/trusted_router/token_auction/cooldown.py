"""Timed provider-wide Pool admission holds; ordinary routing is unaffected."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from trusted_router.token_auction.alerts import PauseCause

if TYPE_CHECKING:
    import psycopg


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


def pause_cause(conn: psycopg.Connection[Any], offer_id: str) -> PauseCause | None:
    """What the gateways reported for the offer's error pause in its current live
    period (the row the overload watch writes in the pausing transaction), or None."""
    row = conn.execute(
        """SELECT p.status_codes, p.last_status_code, p.account_reports
           FROM auction_overload_pauses p WHERE p.offer_id = %s AND p.resume_event_id = (
               SELECT COALESCE(max(event_id), 0) FROM auction_events
               WHERE kind = 'offer_resumed' AND offer_id = p.offer_id)""", [offer_id],
    ).fetchone()
    if row is None:
        return None
    codes = tuple(int(part) for part in str(row[0]).split(",") if part.strip())
    return PauseCause(
        status_codes=codes, last_status_code=int(row[1]), account_reports=int(row[2])
    )


def has_timed_pause(conn: psycopg.Connection[Any], offer_id: str) -> bool:
    # Called under the offer lock. An explicit manual pause must supersede
    # the timer, but not relabel an undated, legacy error hold.
    return ready(conn) and conn.execute(
        """SELECT 1 FROM auction_overload_pauses p WHERE p.offer_id = %s
           AND p.cooldown_until IS NOT NULL AND p.resume_event_id = (
               SELECT COALESCE(max(event_id), 0) FROM auction_events
               WHERE kind = 'offer_resumed' AND offer_id = p.offer_id)""", [offer_id],
    ).fetchone() is not None
