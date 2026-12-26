"""Strict window admission: one conditional write that returns the row it wrote."""

from __future__ import annotations

from typing import Any

from trusted_router.spend_windows import (
    KeyWindowLimitDecision,
    KeyWindowLimitExceeded,
    decide_key_window_limits,
    utcnow,
    window_floors,
)
from trusted_router.storage_gcp_counter_dml import (
    KEY_ACCEPTED,
    KEY_INSUFFICIENT,
    KEY_MISSING,
    KEY_NO_HOLD,
)

_KEY_COLUMNS = (
    "include_byok, reserved, day_limit_micro, day_usage, day_start, "
    "week_limit_micro, week_usage, week_start, month_limit_micro, month_usage, month_start"
)


def reserve_strict_key(
    transaction: Any, pt: Any, key_hash: str, amount: int, *, is_byok: bool, enforce_windows: bool
) -> tuple[str, KeyWindowLimitDecision | None]:
    """Hold ``amount`` on the key's one row, or say why not.

    Every request of a strict key writes this row, and the write locks it until
    the transaction ends, so each call between the write and the commit is time
    in which no other request of the key can be admitted or settled. The write
    therefore returns the row it wrote, and only a write that matched no row
    reads it again.
    """
    now = utcnow()
    floors = window_floors(now)
    # All outstanding holds count even across midnight: they could settle in
    # the new window. Settlement releases the hold and books actual usage in
    # its current UTC windows using the existing exactly-once reservation.
    # A key that excludes BYOK matches no row on every BYOK request, and a
    # hinted statement that matches no row still holds the row exclusively
    # until the commit (storage_gcp_counter_dml.EXCLUSIVE_SCAN_HINT). So a
    # BYOK reserve scans under the shared lock.
    sql = (
        ("" if is_byok else "@{LOCK_SCANNED_RANGES=EXCLUSIVE} ")  # noqa: S608 - fixed clauses
        + "UPDATE tr_key_limit SET reserved = reserved + @est "
        "WHERE key_hash=@kh AND shard=0 "
        "AND (@is_byok=FALSE OR include_byok=TRUE) "
        "AND (limit_micro IS NULL OR limit_micro - usage "
        "- IF(include_byok, byok_usage, 0) - reserved >= @est)"
    )
    params: dict[str, Any] = {"kh": key_hash, "est": amount, "is_byok": is_byok}
    types = {"kh": pt.STRING, "est": pt.INT64, "is_byok": pt.BOOL}
    if enforce_windows:
        for window, prefix in (("daily", "day"), ("weekly", "week"), ("monthly", "month")):
            sql += (
                f" AND ({prefix}_limit_micro IS NULL OR {prefix}_limit_micro "
                f"- IF({prefix}_start IS NULL OR {prefix}_start < @{prefix}_floor, 0, {prefix}_usage) "
                "- reserved >= @est)"
            )
            params[f"{prefix}_floor"] = floors[window]
            types[f"{prefix}_floor"] = pt.TIMESTAMP
    # Returned as written, this hold included.
    rows = list(transaction.execute_sql(
        f"{sql} THEN RETURN {_KEY_COLUMNS}", params=params, param_types=types,
    ))
    reserved = bool(rows)
    if not reserved:
        rows = list(
            transaction.execute_sql(
                f"SELECT {_KEY_COLUMNS} FROM tr_key_limit WHERE key_hash=@kh AND shard=0",  # noqa: S608 - fixed columns
                params={"kh": key_hash},
                param_types={"kh": pt.STRING},
            )
        )
    if not rows:
        return KEY_MISSING, None
    row = rows[0]
    if is_byok and not row[0]:
        return KEY_NO_HOLD, None
    held = int(row[1]) - (amount if reserved else 0)
    limits, used = {}, {}
    if enforce_windows:
        for offset, window in ((2, "daily"), (5, "weekly"), (8, "monthly")):
            limit, usage, started = row[offset : offset + 3]
            if limit is not None:
                limits[window] = int(limit)
                used[window] = held + (
                    int(usage or 0) if started is not None and started >= floors[window] else 0
                )
    decision = decide_key_window_limits(limits, used, amount, now=now)
    if reserved:
        return KEY_ACCEPTED, decision
    if decision is not None and not decision.allowed:
        raise KeyWindowLimitExceeded(decision)
    return KEY_INSUFFICIENT, decision
