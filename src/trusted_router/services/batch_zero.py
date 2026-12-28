"""Read one ordinary zero-cost pair and its restricted managed position.

Inactive. Only a trusted consumer inside signed_dispatch can supply the
independently approved booking for this transaction attempt. The caller
must verify the original classification, live worker, account and route,
including zero prices, fees, minimums and payouts, with no fallback.
This read cannot prove the pricing policy, a send, settlement or a refund.

Only ordinary typed authorize_atomic bookings with an explicit idempotency
scope and the minimal canonical GatewayAuthorization payload are supported.
The extra idempotency data from authorize_gateway_typed must be refused.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from trusted_router.sealed_ready import _matches_plan_timestamp
from trusted_router.sealed_start import ParamTypes, _is_identifier, _is_visible_ascii
from trusted_router.services.batch_booking import _is_nonzero_hex64, _is_valid_query
from trusted_router.services.batch_dispatch import DispatchQuery
from trusted_router.services.batch_frame import _HIDDEN_MODEL, _restricted_request_digest
from trusted_router.services.batch_runs import Job, RunRefused
from trusted_router.storage_batch_runs import Shape
from trusted_router.storage_codec import json_body
from trusted_router.storage_models import GatewayAuthorization
from trusted_router.types import UsageType

__all__ = ["ZeroBooking", "check_zero_booking"]

_REFUSED = "zero booking unavailable"
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

# Bind all three primary keys. A free ordinary reservation must carry neither
# a sealed hold nor a lease. Compare its typed amounts and the complete
# authorization payload separately, including fields used only by settlement.
_READ = """\
SELECT a.created_at, a.payload, a.estimated_microdollars,
       r.credit_reserved_micro, r.key_reserved_micro
FROM tr_sealed_position AS p
JOIN tr_reservation AS r
  ON r.reservation_id = p.reservation_id AND r.authorization_id = p.authorization_id
JOIN tr_gateway_authorization AS a
  ON a.authorization_id = p.authorization_id AND a.reservation_id = p.reservation_id
WHERE p.owner_lookup_hash = @owner AND p.batch_id = @batch AND p.item_index = @idx
  AND p.restricted = TRUE AND p.position_state = 'booked'
  AND p.position_ref = @reference AND p.ledger_authority = @authority
  AND p.item_count = @quantity AND p.claim_generation = @claim
  AND p.closed_generation IS NULL
  AND p.workspace_id = @workspace AND p.key_hash = @account
  AND p.allow_from <= p.decision_at AND p.decision_at <= CURRENT_TIMESTAMP()
  AND CURRENT_TIMESTAMP() < @expires
  AND @expires <= TIMESTAMP_ADD(CURRENT_TIMESTAMP(), INTERVAL 30 SECOND)
  AND @expires <= p.request_until AND p.request_until <= p.allow_until
  AND p.allow_until < p.close_from AND p.close_from < p.assignment_until
  AND p.assignment_until <= @deadline
  AND r.reservation_id = @reservation AND r.workspace_id = @workspace AND r.key_hash = @account
  AND r.ws_shard = r.credit_shard AND r.credit_shard >= 0 AND r.key_shard >= 0
  AND r.created_at <= p.decision_at AND p.request_until <= r.expires_at
  AND r.idempotency_scope = @scope AND r.idempotency_fingerprint = @fingerprint
  AND r.hold_usage_type = 'Credits' AND r.settled_usage_type IS NULL
  AND r.settled = FALSE AND r.actual_micro IS NULL AND r.terminal_at IS NULL
  AND r.sealed_commitment IS NULL AND r.sealed_started IS NULL
  AND r.sealed_run IS NULL AND r.sealed_ref IS NULL
  AND r.sealed_cap IS NULL AND r.sealed_review_micro IS NULL
  AND a.authorization_id = @authorization AND a.workspace_id = @workspace AND a.key_hash = @account
  AND a.provider = @provider AND a.model_id = @model AND a.usage_type = 'Credits'
  AND a.created_at <= p.decision_at AND a.idempotency_fingerprint = @fingerprint
  AND a.settled = FALSE AND a.started_at IS NULL AND a.terminal_at IS NULL
  AND a.finalization_outcome IS NULL AND a.finalized_cost_microdollars IS NULL
  AND a.finalized_generation_id IS NULL AND a.zero_reap_at IS NULL
  AND a.settle_origins IS NULL
  AND a.lease_mark IS NULL AND a.lease_id IS NULL
  AND a.spend_lease_id IS NULL AND a.spend_lease_gen IS NULL
  AND a.spend_lease_status IS NULL AND a.spend_lease_allocated_micro IS NULL
  AND a.spend_lease_exp IS NULL AND a.spend_lease_token IS NULL
  AND a.spend_lease_admission_receipt IS NULL AND a.spend_lease_receipt_hash IS NULL
  AND a.heartbeat_seq IS NULL AND a.heartbeat_at IS NULL AND a.heartbeat_hash IS NULL
  AND a.selected_endpoint_id IS NULL AND a.delivered_usage IS NULL
  AND a.pricing_snapshot IS NULL AND a.stage_d_boot_kid IS NULL
  AND a.invocation_nonce IS NULL AND a.gateway_request_id IS NULL
  AND BYTE_LENGTH(a.payload) BETWEEN 1 AND 4096"""


@dataclass(frozen=True, slots=True, repr=False, kw_only=True)
class ZeroBooking:
    """Trusted server terms for a single ordinary pair at a scheduled position.

    Never populate these fields from the incoming query or from the rows
    being checked. The fingerprint and scope identify the original ordinary
    authorization. The worker's nonce is fresh for each signed query.
    """

    job: Job
    shape: Shape
    index: int
    boot_id: str
    sequence: int
    claim_generation: int
    expires_at: int
    record_digest: str
    permit_sha256: str
    request_sha256: str
    authority: str
    reference: str
    account: str
    authorization: str
    reservation: str
    provider: str
    fingerprint: str
    idempotency_scope: str


def _matches(booking: ZeroBooking, query: DispatchQuery) -> bool:
    if type(booking) is not ZeroBooking or not _is_valid_query(query):
        return False
    job = booking.job
    digest = _restricted_request_digest(job, booking.shape, booking.index)
    expected = DispatchQuery(
        api_key_lookup_hash=job.binding.api_key_lookup_hash, batch_id=job.batch_id,
        boot_id=booking.boot_id, claim_generation=booking.claim_generation,
        expires_at=booking.expires_at, index=booking.index, nonce=query.nonce,
        permit_sha256=booking.permit_sha256, record_digest=booking.record_digest,
        request_sha256=booking.request_sha256, run_generation=job.binding.generation,
        sequence=booking.sequence, v=1,
    )
    return (
        query == expected and query.request_sha256 == digest
        and query.claim_generation < 1 << 63 and query.expires_at <= job.binding.work_deadline
        and query.boot_id != "0" * 32 and query.nonce != "0" * 32
        and _is_nonzero_hex64(booking.authority) and _is_nonzero_hex64(booking.reference)
        and _is_nonzero_hex64(booking.fingerprint)
        and _is_identifier(job.binding.workspace_id)
        and _is_identifier(booking.account) and booking.account != "0" * 64
        and _is_identifier(booking.authorization) and _is_identifier(booking.reservation)
        and not booking.reservation.lower().startswith("sbc-")
        and _is_visible_ascii(booking.idempotency_scope, 256)
        and "tr-sealed-v1:" not in booking.idempotency_scope.lower()
        and type(booking.provider) is str
        and re.fullmatch("[a-z][a-z0-9-]{0,62}", booking.provider) is not None
        and not booking.provider.endswith("-")
    )


def _check_row(row: Any, booking: ZeroBooking) -> None:
    if type(row) not in (tuple, list) or len(row) != 5:
        raise RunRefused(_REFUSED)
    created, payload, *amounts = row
    if (
        not isinstance(created, datetime) or type(payload) is not str
        or any(type(amount) is not int or amount != 0 for amount in amounts)
    ):
        raise RunRefused(_REFUSED)
    # The payload writer preserves only microseconds. Require the typed
    # instant to match exactly before formatting it at that precision.
    stamp = datetime(
        created.year, created.month, created.day, created.hour, created.minute,
        created.second, created.microsecond, tzinfo=UTC,
    )
    if not _matches_plan_timestamp(created, stamp):
        raise RunRefused(_REFUSED)
    # Match the canonical typed writer. Even a second spelling of the same
    # member or an additional charge in the payload must cause refusal.
    expected = GatewayAuthorization(
        id=booking.authorization, workspace_id=booking.job.binding.workspace_id,
        key_hash=booking.account, credit_reservation_id=booking.reservation,
        model_id=_HIDDEN_MODEL, provider=booking.provider, usage_type=UsageType.CREDITS,
        estimated_microdollars=0, idempotency_fingerprint=booking.fingerprint,
        created_at=stamp.isoformat().replace("+00:00", "Z"),
    )
    if payload != json_body(expected):
        raise RunRefused(_REFUSED)


def check_zero_booking(
    tx: Any, pt: ParamTypes, *, booking: ZeroBooking, query: DispatchQuery,
) -> None:
    """Check open evidence inside consume(tx, query). Abort on any exception.

    This is a read only. The caller must still verify unique ownership of
    both accounting IDs, enforce spending and quota controls and atomically
    retire the one-use reservation before reporting consumption. Never reuse
    the result on a transaction retry. Database errors propagate.
    """
    try:
        if not _matches(booking, query):
            raise RunRefused(_REFUSED)
    except (AttributeError, TypeError, ValueError):
        raise RunRefused(_REFUSED) from None

    binding = booking.job.binding
    strings = {
        "owner": binding.api_key_lookup_hash, "batch": booking.job.batch_id,
        "reference": booking.reference, "authority": booking.authority,
        "workspace": binding.workspace_id, "account": booking.account,
        "authorization": booking.authorization, "reservation": booking.reservation,
        "scope": booking.idempotency_scope, "fingerprint": booking.fingerprint,
        "provider": booking.provider, "model": _HIDDEN_MODEL,
    }
    numbers = {"idx": booking.index, "quantity": booking.job.quantity, "claim": booking.claim_generation}
    times = {
        "expires": _EPOCH + timedelta(seconds=booking.expires_at),
        "deadline": _EPOCH + timedelta(seconds=binding.work_deadline),
    }
    if not callable(getattr(tx, "execute_sql", None)) or any(
        getattr(pt, name, None) is None for name in ("STRING", "INT64", "TIMESTAMP")
    ):
        raise RunRefused(_REFUSED)
    rows = tx.execute_sql(
        _READ,
        params={**strings, **numbers, **times},
        param_types={
            **dict.fromkeys(strings, pt.STRING),
            **dict.fromkeys(numbers, pt.INT64),
            **dict.fromkeys(times, pt.TIMESTAMP),
        },
    )
    result = list(rows)
    if len(result) != 1:
        raise RunRefused(_REFUSED)
    _check_row(result[0], booking)
