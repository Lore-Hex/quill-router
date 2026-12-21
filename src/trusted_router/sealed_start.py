"""Cloud Spanner single-row conditional start for an existing sealed batch hold."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol

__all__ = [
    "Hold",
    "MAX_MICRO",
    "MIN_MICRO",
    "ParamTypes",
    "start_held",
]

MIN_MICRO = 1
MAX_MICRO = 1 << 53

_RESERVATION_RE = re.compile(r"\Asbc-[0-9a-f]{32}\Z", re.ASCII)
_IDENTIFIER_RE = re.compile(r"\A[A-Za-z0-9._:-]{1,64}\Z", re.ASCII)
_HEX64_RE = re.compile(r"\A[0-9a-f]{64}\Z", re.ASCII)
_VISIBLE_ASCII_RE = re.compile(r"\A[\x21-\x7e]+\Z", re.ASCII)

_START_HELD_SQL = """\
UPDATE tr_reservation
SET sealed_started = TRUE
WHERE reservation_id = @reservation
  AND authorization_id = @authorization
  AND workspace_id = @workspace
  AND key_hash = @account
  AND sealed_started IS NULL
  AND settled = FALSE
  AND sealed_review_micro IS NULL
  AND actual_micro IS NULL
  AND sealed_run = @run_id
  AND sealed_ref = @reference
  AND sealed_cap = @maximum
  AND credit_reserved_micro = @maximum
  AND key_reserved_micro = @maximum
  AND sealed_commitment = @commitment
  AND idempotency_fingerprint = @fingerprint
  AND hold_usage_type = 'Credits'
  AND CURRENT_TIMESTAMP() < @until
  AND expires_at >= @until
  AND EXISTS (
    SELECT 1
    FROM tr_sealed_budget AS b
    WHERE b.run_id = @run_id
      AND b.per_item_maximum = @maximum
      AND b.enabled = TRUE
      AND b.opens <= CURRENT_TIMESTAMP()
      AND CURRENT_TIMESTAMP() < b.expires
      AND b.expires >= @until
  )
  AND EXISTS (
    SELECT 1
    FROM tr_credit_balance AS c
    WHERE c.workspace_id = @workspace
      AND c.shard = tr_reservation.credit_shard
      AND NOT COALESCE(c.in_debt, FALSE)
      AND COALESCE(ARRAY_LENGTH(c.billing_pause_causes), 0) = 0
  )
  AND EXISTS (
    SELECT 1
    FROM tr_gateway_authorization AS a
    WHERE a.authorization_id = @authorization
      AND a.reservation_id = @reservation
      AND a.workspace_id = @workspace
      AND a.key_hash = @account
      AND a.model_id = @model_id
      AND a.provider = @provider
      AND a.usage_type = 'Credits'
      AND a.estimated_microdollars = @maximum
      AND a.idempotency_fingerprint = @fingerprint
      AND a.settled = FALSE
  )"""


class ParamTypes(Protocol):
    INT64: Any
    STRING: Any
    TIMESTAMP: Any


def _is_reservation(value: object) -> bool:
    return type(value) is str and len(value) == 36 and _RESERVATION_RE.fullmatch(value) is not None


def _is_identifier(value: object) -> bool:
    return (
        type(value) is str
        and 1 <= len(value) <= 64
        and _IDENTIFIER_RE.fullmatch(value) is not None
    )


def _is_hex64(value: object) -> bool:
    return type(value) is str and len(value) == 64 and _HEX64_RE.fullmatch(value) is not None


def _is_visible_ascii(value: object, max_len: int) -> bool:
    return (
        type(value) is str
        and 1 <= len(value) <= max_len
        and _VISIBLE_ASCII_RE.fullmatch(value) is not None
    )


def _is_micro(value: object) -> bool:
    return type(value) is int and MIN_MICRO <= value <= MAX_MICRO


def _is_utc_datetime(value: object) -> bool:
    if not isinstance(value, datetime):
        return False
    if value.tzinfo is None or value.fold != 0:
        return False
    try:
        offset = value.utcoffset()
        dst = value.dst()
    except (NotImplementedError, TypeError, ValueError):
        return False
    return offset == timedelta(0) and (dst is None or dst == timedelta(0))


@dataclass(frozen=True, repr=False, slots=True)
class Hold:
    """Verified accounting state for an existing restricted batch hold.

    Inputs must be independently resolved from verified accounting state,
    never from HTTP values. ``commitment`` is the hex64 SHA-256 accounting
    permit digest, distinct from any external worker handle.
    """

    reservation: str
    authorization: str
    workspace: str
    account: str
    run_id: str
    reference: str
    fingerprint: str
    commitment: str
    model_id: str
    provider: str
    maximum: int

    def valid(self) -> bool:
        return (
            _is_reservation(self.reservation)
            and _is_identifier(self.authorization)
            and _is_identifier(self.workspace)
            and _is_identifier(self.account)
            and _is_hex64(self.run_id)
            and _is_hex64(self.reference)
            and _is_hex64(self.fingerprint)
            and _is_hex64(self.commitment)
            and _is_visible_ascii(self.model_id, 256)
            and _is_visible_ascii(self.provider, 64)
            and _is_micro(self.maximum)
        )


def start_held(tx: Any, pt: ParamTypes, *, hold: Hold, until: datetime) -> datetime | None:
    """Conditionally mark an existing batch hold started in a single UPDATE.

    Must run inside a caller-owned read-write transaction after authenticated
    boot, job, and live position, claim, and provider policy checks. Returns
    ``until`` only when exactly one row is affected. Otherwise returns ``None``
    so the caller aborts. Never catches database errors.
    """
    if type(hold) is not Hold or not hold.valid() or not _is_utc_datetime(until):
        return None

    updated = tx.execute_update(
        _START_HELD_SQL,
        params={
            "reservation": hold.reservation,
            "authorization": hold.authorization,
            "workspace": hold.workspace,
            "account": hold.account,
            "run_id": hold.run_id,
            "reference": hold.reference,
            "fingerprint": hold.fingerprint,
            "commitment": hold.commitment,
            "model_id": hold.model_id,
            "provider": hold.provider,
            "maximum": hold.maximum,
            "until": until,
        },
        param_types={
            "reservation": pt.STRING,
            "authorization": pt.STRING,
            "workspace": pt.STRING,
            "account": pt.STRING,
            "run_id": pt.STRING,
            "reference": pt.STRING,
            "fingerprint": pt.STRING,
            "commitment": pt.STRING,
            "model_id": pt.STRING,
            "provider": pt.STRING,
            "maximum": pt.INT64,
            "until": pt.TIMESTAMP,
        },
    )
    if type(updated) is not int or updated != 1:
        return None
    return until
