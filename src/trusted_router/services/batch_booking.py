"""Fixed-terms dispatch booking validation and atomic start gate.

The trusted service independently supplies the booking, policy terms and
Spanner start transition. Never derive policy or budget terms from the
signed dispatch query. Never catch database errors, sample local clocks or
open a nested transaction. Returning False signals the caller to abort the
enclosing transaction, even after start has staged writes.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from trusted_router import sealed_assigned, sealed_budget, sealed_start
from trusted_router.sealed_budget import Budget, ParamTypes
from trusted_router.services.batch_dispatch import DispatchQuery
from trusted_router.services.batch_runs import Binding, Job, RunRefused
from trusted_router.storage_batch_runs import _scope

__all__ = [
    "Booking",
    "consume_booking",
    "consume_held",
    "route_digest",
]

_END = 253_402_300_799
_MAX_UINT64 = (1 << 64) - 1
_MAX_MANAGED_ITEMS = 60
_MAX_BODY_BYTES = 10 << 20
_MAX_TOTAL = 1 << 53
_ZERO_HEX64 = "0" * 64
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_ZERO_DELTA = timedelta(0)

_HEX64_RE = re.compile(r"\A[a-f0-9]{64}\Z", re.ASCII)
_HEX32_RE = re.compile(r"\A[a-f0-9]{32}\Z", re.ASCII)
_MANAGED_BATCH_RE = re.compile(r"\Abatch_[a-f0-9]{32}\Z", re.ASCII)
_WORKSPACE_RE = re.compile(r"\A[A-Za-z0-9_./:@+-]{1,512}\Z", re.ASCII)
_RUN_RE = re.compile(r"\A[a-z0-9][a-z0-9-]{0,39}\Z", re.ASCII)
_ID_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z", re.ASCII)


def _is_int(value: object, low: int, high: int) -> bool:
    return type(value) is int and low <= value <= high


def _is_text(pattern: re.Pattern[str], value: object) -> bool:
    return type(value) is str and pattern.fullmatch(value) is not None


def _is_nonzero_hex64(value: object) -> bool:
    return (
        type(value) is str
        and len(value) == 64
        and value != _ZERO_HEX64
        and _HEX64_RE.fullmatch(value) is not None
    )


def _is_valid_job(job: object) -> bool:
    if type(job) is not Job:
        return False
    binding = job.binding
    return (
        type(binding) is Binding
        and _is_text(_WORKSPACE_RE, binding.workspace_id)
        and _is_nonzero_hex64(binding.api_key_lookup_hash)
        and _is_text(_RUN_RE, binding.run)
        and _is_int(binding.generation, 1, _MAX_UINT64)
        and _is_int(binding.work_deadline, 1, _END)
        and type(job.kind) is str
        and job.kind == "managed"
        and _is_text(_MANAGED_BATCH_RE, job.batch_id)
        and _is_int(job.quantity, 1, _MAX_MANAGED_ITEMS)
        and _is_int(job.body_bytes, 1, _MAX_BODY_BYTES)
    )


def _is_valid_budget(budget: object, job: Job) -> bool:
    if type(budget) is not Budget or budget.valid() is not True:
        return False
    return (
        _is_nonzero_hex64(budget.run_id)
        and _is_nonzero_hex64(budget.authority)
        and _is_nonzero_hex64(budget.owner)
        and budget.count == job.quantity
        and budget.batch == job.batch_id
        and budget.owner == job.binding.api_key_lookup_hash
        and budget.run_id == _scope(job.binding)
        and budget.count * budget.per_item_maximum <= _MAX_TOTAL
    )


def _is_valid_booking(booking: object) -> bool:
    if type(booking) is not Booking or not _is_valid_job(booking.job):
        return False
    return (
        _is_int(booking.index, 0, booking.job.quantity - 1)
        and _is_nonzero_hex64(booking.record_digest)
        and _is_nonzero_hex64(booking.request_sha256)
        and _is_nonzero_hex64(booking.permit_sha256)
        and _is_text(_HEX32_RE, booking.boot_id)
        and _is_int(booking.sequence, 1, _MAX_UINT64)
        and _is_int(booking.claim_generation, 1, _MAX_UINT64)
        and _is_int(booking.expires_at, 1, booking.job.binding.work_deadline)
        and _is_valid_budget(booking.budget, booking.job)
        and _is_nonzero_hex64(booking.route_sha256)
        and _is_text(_ID_RE, booking.authorization_id)
        and _is_text(_ID_RE, booking.reservation_id)
    )


def _is_valid_query(query: object) -> bool:
    if type(query) is not DispatchQuery:
        return False
    return (
        _is_int(query.v, 1, 1)
        and _is_nonzero_hex64(query.api_key_lookup_hash)
        and _is_text(_MANAGED_BATCH_RE, query.batch_id)
        and _is_text(_HEX32_RE, query.boot_id)
        and _is_int(query.claim_generation, 1, _MAX_UINT64)
        and _is_int(query.expires_at, 1, _END)
        and _is_int(query.index, 0, _MAX_MANAGED_ITEMS - 1)
        and _is_text(_HEX32_RE, query.nonce)
        and _is_nonzero_hex64(query.permit_sha256)
        and _is_nonzero_hex64(query.record_digest)
        and _is_nonzero_hex64(query.request_sha256)
        and _is_int(query.run_generation, 1, _MAX_UINT64)
        and _is_int(query.sequence, 1, _MAX_UINT64)
    )


def _is_utc_datetime(value: datetime) -> bool:
    if value.tzinfo is None:
        return False
    offset = value.utcoffset()
    if type(offset) is not timedelta or offset != _ZERO_DELTA:
        return False
    dst = value.dst()
    if dst is not None and (type(dst) is not timedelta or dst != _ZERO_DELTA):
        return False
    return value.tzinfo is UTC or value.tzname() == "UTC"


@dataclass(frozen=True, slots=True, repr=False)
class Booking:
    """Fixed-terms restricted dispatch booking supplied by the trusted service."""

    job: Job
    index: int
    record_digest: str
    request_sha256: str
    permit_sha256: str
    boot_id: str
    sequence: int
    claim_generation: int
    expires_at: int
    budget: Budget
    route_sha256: str
    authorization_id: str
    reservation_id: str

    def __post_init__(self) -> None:
        if not _is_valid_booking(self):
            raise RunRefused("invalid batch booking")


def consume_booking(
    tx: Any,
    query: DispatchQuery,
    *,
    booking: Booking,
    authority: str,
    route_sha256: str,
    unit_maximum: int,
    pt: ParamTypes,
    start: Callable[[Any, Booking], datetime | None],
) -> bool:
    """Verify fixed booking terms and active budget before recording one start.

    Suitable for functools.partial as signed_dispatch's consume callback.
    Returns False to abort the caller's transaction, including after start.
    """
    if (
        tx is None
        or type(tx) is bool
        or pt is None
        or type(pt) is bool
        or not callable(start)
        or not _is_valid_query(query)
        or not _is_valid_booking(booking)
        or not _is_nonzero_hex64(authority)
        or not _is_nonzero_hex64(route_sha256)
        or not _is_int(unit_maximum, 1, _MAX_TOTAL)
    ):
        return False

    if (
        booking.budget.authority != authority
        or booking.route_sha256 != route_sha256
        or booking.budget.per_item_maximum != unit_maximum
        or booking.budget.count * unit_maximum > _MAX_TOTAL
    ):
        return False

    if (
        query.api_key_lookup_hash != booking.job.binding.api_key_lookup_hash
        or query.batch_id != booking.job.batch_id
        or query.run_generation != booking.job.binding.generation
        or query.index != booking.index
        or query.boot_id != booking.boot_id
        or query.sequence != booking.sequence
        or query.claim_generation != booking.claim_generation
        or query.record_digest != booking.record_digest
        or query.request_sha256 != booking.request_sha256
        or query.permit_sha256 != booking.permit_sha256
        or query.expires_at > booking.expires_at
    ):
        return False

    if sealed_budget.covered(tx, pt, booking.budget, active=True) is not True:
        return False

    covered_until = start(tx, booking)
    if not isinstance(covered_until, datetime) or not _is_utc_datetime(covered_until):
        return False

    return (covered_until >= _EPOCH + timedelta(seconds=query.expires_at)) is True


def route_digest(provider: str, model: str, revision: str, maximum: int) -> str:
    """Pin the independently approved route and all-in unit price at booking."""
    fields = ((provider, 64), (model, 256), (revision, 256))
    for value, limit in fields:
        if type(value) is not str or not 1 <= len(value) <= limit or not re.fullmatch("[!-~]+", value):
            raise RunRefused("invalid batch route")
    if not _is_int(maximum, 1, _MAX_TOTAL):
        raise RunRefused("invalid unit price")
    data = json.dumps([provider, model, revision, maximum], separators=(",", ":"))
    return hashlib.sha256(data.encode("ascii")).hexdigest()


def consume_held(
    tx: Any,
    query: DispatchQuery,
    *,
    booking: Booking,
    authority: str,
    provider: str,
    model: str,
    revision: str,
    unit_maximum: int,
    pt: sealed_start.ParamTypes,
    resolve: Callable[[Any, Booking], tuple[sealed_start.Hold, datetime] | None],
) -> bool:
    """Bind signed_dispatch to the Spanner exposure ledger and conditional start.

    Resolve must read the exact current position, claim, account, internal
    commitment and policy inside this attempt's transaction. Return the
    independently verified hold and earliest exclusive deadline. Never copy
    these values from the request. False requires a full transaction abort.
    """
    def start(transaction: Any, saved: Booking) -> datetime | None:
        result = resolve(transaction, saved)
        if type(result) is not tuple or len(result) != 2:
            return None
        hold, deadline = result
        if (
            type(hold) is not sealed_start.Hold or not hold.valid()
            or hold.authorization != saved.authorization_id
            or hold.reservation != saved.reservation_id
            or hold.workspace != saved.job.binding.workspace_id
            or hold.run_id != saved.budget.run_id
            or hold.provider != provider or hold.model_id != model
            or hold.maximum != unit_maximum
            or not isinstance(deadline, datetime) or not _is_utc_datetime(deadline)
            or deadline < _EPOCH + timedelta(seconds=query.expires_at)
        ):
            return None
        # Check the independently resolved hold against the exact item in
        # this attempt before staging the start or writing a dispatch marker.
        if sealed_assigned.assigned(
            transaction, pt, budget=saved.budget, hold=hold, index=saved.index,
            generation=saved.claim_generation, until=deadline,
        ) is not True:
            return None
        return sealed_start.start_held(transaction, pt, hold=hold, until=deadline)

    return consume_booking(
        tx, query, booking=booking, authority=authority,
        route_sha256=route_digest(provider, model, revision, unit_maximum),
        unit_maximum=unit_maximum, pt=pt, start=start,
    )
