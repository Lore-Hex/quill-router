"""Take the reaper's scan in a recorded trace back to frozen main's.

Today's scan names its expiry index, reads the earliest expiry first and
leaves a leased row to the leased rows' own pass. Both texts are literals here,
with no call into the code that builds today's, and each is matched whole: any
other statement, and any other change to this one, is left for the comparison
to refuse.
"""
from __future__ import annotations

from typing import Any

FROZEN_SCAN = (
    "SELECT reservation_id, authorization_id, credit_reserved_micro, key_reserved_micro "
    "FROM tr_reservation "
    "WHERE settled=false AND expires_at < @now "
    "AND NOT EXISTS (SELECT 1 FROM tr_settle_outbox o "
    "WHERE o.authorization_id = tr_reservation.authorization_id "
    "AND o.status IN ('pending', 'dead')) "
    "LIMIT @limit"
)
CURRENT_SCAN = (
    "SELECT reservation_id, authorization_id, credit_reserved_micro, key_reserved_micro "
    "FROM tr_reservation@{FORCE_INDEX=tr_reservation_by_expiry} "
    "WHERE settled=false AND expires_at < @now "
    "AND NOT EXISTS (SELECT 1 FROM tr_settle_outbox o "
    "WHERE o.authorization_id = tr_reservation.authorization_id "
    "AND o.status IN ('pending', 'dead')) "
    "AND NOT EXISTS (SELECT 1 FROM tr_gateway_authorization a "
    "WHERE a.authorization_id = tr_reservation.authorization_id "
    "AND a.lease_id IS NOT NULL) "
    "ORDER BY expires_at, reservation_id LIMIT @limit"
)


def normalize_reaper_scan_trace(trace: list[Any]) -> tuple[list[Any], int]:
    """The trace with each of today's scans as frozen main's, and how many."""
    taken_back = 0
    normalized = []
    for entry in trace:
        owner, method, args, kwargs = entry
        if method == "execute_sql" and args and args[0] == CURRENT_SCAN:
            taken_back += 1
            entry = (owner, method, (FROZEN_SCAN, *args[1:]), kwargs)
        normalized.append(entry)
    return normalized, taken_back
