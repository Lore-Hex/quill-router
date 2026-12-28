"""Cloud Spanner inactive historical reader for a pending sealed batch item."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from trusted_router.sealed_budget import Budget
from trusted_router.sealed_start import (
    MAX_MICRO,
    ParamTypes,
    _is_hex64,
    _is_identifier,
    _is_micro,
    _is_reservation,
    _is_visible_ascii,
)

__all__ = [
    "PendingRow",
    "read_pending",
]

_MAX_COUNT = 60
_MAX_INT64 = (1 << 63) - 1
_MAX_UNIX_SECONDS = 253_402_300_799  # 9999-12-31T23:59:59Z
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

_READ_PENDING_SQL = """\
SELECT
  p.position_ref,
  p.authorization_id,
  p.reservation_id
FROM tr_sealed_position AS p
JOIN tr_reservation AS r
  ON r.reservation_id = p.reservation_id
 AND r.authorization_id = p.authorization_id
JOIN tr_gateway_authorization AS a
  ON a.authorization_id = p.authorization_id
 AND a.reservation_id = r.reservation_id
JOIN tr_sealed_budget AS b
  ON b.run_id = r.sealed_run
 AND b.owner = p.owner_lookup_hash
 AND b.authority = @authority
 AND b.per_item_maximum = r.sealed_cap
WHERE p.owner_lookup_hash = @owner
  AND b.opens < @expires_at
  AND b.expires >= @expires_at
  AND p.batch_id = @batch
  AND p.item_index = @index
  AND p.item_count = @count
  AND p.ledger_authority = @authority
  AND p.restricted = TRUE
  AND p.workspace_id = @workspace
  AND p.position_state = 'booked'
  AND p.claim_generation = @generation
  AND p.closed_generation IS NULL
  AND p.allow_from <= p.decision_at
  AND p.decision_at < @expires_at
  AND @expires_at <= p.request_until
  AND p.request_until <= p.allow_until
  AND p.allow_until < p.close_from
  AND p.close_from < p.assignment_until
  AND r.workspace_id = @workspace
  AND a.workspace_id = @workspace
  AND r.key_hash = p.key_hash
  AND a.key_hash = p.key_hash
  AND REGEXP_CONTAINS(p.key_hash, '^[A-Za-z0-9._:-]{1,64}$')
  AND r.sealed_started = TRUE
  AND r.settled = FALSE
  AND r.sealed_review_micro IS NULL
  AND r.actual_micro IS NULL
  AND r.sealed_run = @run_id
  AND r.sealed_ref = p.position_ref
  AND r.sealed_cap = @maximum
  AND r.credit_reserved_micro = @maximum
  AND r.key_reserved_micro = @maximum
  AND r.hold_usage_type = 'Credits'
  AND r.expires_at >= @expires_at
  AND r.idempotency_scope = CONCAT('tr-sealed-v1:', p.position_ref)
  AND REGEXP_CONTAINS(r.sealed_commitment, '^[0-9a-f]{64}$')
  AND r.idempotency_fingerprint = a.idempotency_fingerprint
  AND REGEXP_CONTAINS(r.idempotency_fingerprint, '^[0-9a-f]{64}$')
  AND a.model_id = @model_id
  AND a.provider = @provider
  AND a.usage_type = 'Credits'
  AND a.estimated_microdollars = @maximum
  AND a.settled = FALSE"""


def _is_positive_int64(value: object) -> bool:
    return type(value) is int and 1 <= value <= _MAX_INT64


def _utc_from_unix_seconds(value: object) -> datetime | None:
    if type(value) is not int or not (1 <= value <= _MAX_UNIX_SECONDS):
        return None
    return _EPOCH + timedelta(seconds=value)


@dataclass(frozen=True, repr=False, slots=True)
class PendingRow:
    """Verified historical identifiers for a pending sealed batch item.

    These identifiers confer no authority to send or settle.
    """

    reference: str
    authorization: str
    reservation: str


def read_pending(
    tx: Any,
    pt: ParamTypes,
    *,
    budget: Budget,
    workspace: str,
    index: int,
    generation: int,
    expires_at: int,
    provider: str,
    model_id: str,
) -> PendingRow | None:
    """Read historical evidence for one pending sealed batch item.

    Inputs must be trusted, independently verified terms, covered exposure, and
    the same transaction's durable dispatch marker. Never catches database
    errors. Returns ``None`` on invalid arguments, missing rows, or ambiguity.
    """
    if type(budget) is not Budget or not budget.valid():
        return None
    if not _is_micro(budget.per_item_maximum):
        return None
    if "0" * 64 in (budget.run_id, budget.authority, budget.owner):
        return None
    if budget.count > _MAX_COUNT or budget.count * budget.per_item_maximum > MAX_MICRO:
        return None
    if type(index) is not int or not (0 <= index < budget.count):
        return None
    if not _is_positive_int64(generation):
        return None
    cutoff = _utc_from_unix_seconds(expires_at)
    if cutoff is None:
        return None
    if not _is_identifier(workspace):
        return None
    if not _is_visible_ascii(provider, 64) or not _is_visible_ascii(model_id, 256):
        return None

    rows = list(
        tx.execute_sql(
            _READ_PENDING_SQL,
            params={
                "owner": budget.owner,
                "batch": budget.batch,
                "index": index,
                "count": budget.count,
                "authority": budget.authority,
                "workspace": workspace,
                "generation": generation,
                "expires_at": cutoff,
                "run_id": budget.run_id,
                "maximum": budget.per_item_maximum,
                "provider": provider,
                "model_id": model_id,
            },
            param_types={
                "owner": pt.STRING,
                "batch": pt.STRING,
                "index": pt.INT64,
                "count": pt.INT64,
                "authority": pt.STRING,
                "workspace": pt.STRING,
                "generation": pt.INT64,
                "expires_at": pt.TIMESTAMP,
                "run_id": pt.STRING,
                "maximum": pt.INT64,
                "provider": pt.STRING,
                "model_id": pt.STRING,
            },
        )
    )
    if len(rows) != 1:
        return None
    row = rows[0]
    if not isinstance(row, (list, tuple)) or len(row) != 3:
        return None
    reference, authorization, reservation = row
    if (
        not _is_hex64(reference)
        or not _is_identifier(authorization)
        or not _is_reservation(reservation)
    ):
        return None
    return PendingRow(
        reference=reference,
        authorization=authorization,
        reservation=reservation,
    )
