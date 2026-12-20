"""Inactive read-only historical reconciliation for a managed batch item.

Call only from an independently authenticated historical reconciler with
verified original route terms and owner scope. Never use worker inputs
or HTTP parameters. The result cannot start or reissue work, establish
provider usage, settle, or refund. Absence is inconclusive.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, fields
from typing import Any

from trusted_router.sealed_budget import Budget, covered
from trusted_router.sealed_pending import PendingRow, read_pending
from trusted_router.sealed_start import ParamTypes, _is_hex64, _is_micro, _is_visible_ascii
from trusted_router.services.batch_booking import _is_valid_budget, _is_valid_job
from trusted_router.services.batch_dispatch import (
    DISPATCH_KIND,
    DispatchRecord,
    _dispatch_key,
)
from trusted_router.services.batch_runs import Binding, RunRefused
from trusted_router.storage_batch_runs import (
    BatchRuns,
    PinnedAdmission,
    _decode,
    _scope,
)

__all__ = [
    "PendingDispatch",
    "pending_dispatch",
]

_MAX_MANAGED_ITEMS = 60
_MANAGED_BATCH_RE = re.compile(r"\Abatch_[a-f0-9]{32}\Z", re.ASCII)
_DISPATCH_FIELDS = frozenset(part.name for part in fields(DispatchRecord))


def _decode_dispatch(data: Any) -> DispatchRecord:
    if type(data) is not dict or set(data) != _DISPATCH_FIELDS:
        raise RunRefused("invalid dispatch record")
    values = data.copy()
    values["binding"] = _decode(Binding, data["binding"])
    return DispatchRecord(**values)


class _DispatchEnvelope:
    """Strict plain constructor for version 1 dispatch marker envelopes."""

    def __init__(self, *, v: int, value: dict[str, Any]) -> None:
        if type(v) is not int or v != 1:
            raise RunRefused("invalid dispatch version")
        self.record = _decode_dispatch(value)


@dataclass(frozen=True, repr=False, slots=True)
class PendingDispatch:
    """Immutable internal reconciliation evidence for one dispatched item."""

    record: DispatchRecord
    row: PendingRow


def _read_dispatch_record(runs: BatchRuns, tx: Any, dispatch_key: str) -> DispatchRecord:
    try:
        envelope = runs._store._read_entity_tx(tx, DISPATCH_KIND, dispatch_key, _DispatchEnvelope)
    except RunRefused:
        raise
    except (TypeError, AttributeError, KeyError, ValueError):
        raise RunRefused("invalid dispatch record") from None
    if type(envelope) is not _DispatchEnvelope or type(envelope.record) is not DispatchRecord:
        raise RunRefused("missing dispatch record")
    return envelope.record


def pending_dispatch(
    *,
    runs: BatchRuns,
    pt: ParamTypes,
    binding: Binding,
    batch_id: str,
    index: int,
    authority: str,
    provider: str,
    model_id: str,
    maximum: int,
) -> PendingDispatch:
    """Read historical dispatch and sealed pending evidence in one transaction."""
    if type(runs) is not BatchRuns or type(binding) is not Binding:
        raise RunRefused("invalid reconciliation inputs")
    if any(getattr(pt, name, None) is None for name in ("INT64", "STRING", "TIMESTAMP")):
        raise RunRefused("invalid param types")
    if (runs._workspace, runs._owner) != (binding.workspace_id, binding.api_key_lookup_hash):
        raise RunRefused("different batch owner")
    if type(batch_id) is not str or _MANAGED_BATCH_RE.fullmatch(batch_id) is None:
        raise RunRefused("invalid batch")
    if type(index) is not int or not 0 <= index < _MAX_MANAGED_ITEMS:
        raise RunRefused("invalid batch index")
    if not _is_hex64(authority):
        raise RunRefused("invalid authority")
    if not _is_visible_ascii(provider, 64) or not _is_visible_ascii(model_id, 256):
        raise RunRefused("invalid route terms")
    if not _is_micro(maximum):
        raise RunRefused("invalid maximum")

    dispatch_key = _dispatch_key(binding.api_key_lookup_hash, batch_id, index)
    run_id = _scope(binding)

    def read(tx: Any, _: Any) -> PendingDispatch:
        run = runs._owned(tx, binding)

        saved = runs._find(tx, run, batch_id)
        if type(saved) is not PinnedAdmission:
            raise RunRefused("missing work pin")

        job = saved.reservation.job
        if not _is_valid_job(job) or index >= job.quantity:
            raise RunRefused("mismatched batch admission")

        record = _read_dispatch_record(runs, tx, dispatch_key)
        if (
            record.binding != binding
            or record.batch_id != batch_id
            or record.index != index
            or record.record_digest != saved.record_digest
        ):
            raise RunRefused("mismatched dispatch record")
        if not run.starts_at < record.expires_at <= run.last_permission_end <= run.binding.work_deadline:
            raise RunRefused("dispatch outside historical run")

        budget = Budget(
            run_id=run_id,
            authority=authority,
            owner=binding.api_key_lookup_hash,
            batch=job.batch_id,
            count=job.quantity,
            per_item_maximum=maximum,
        )
        if not _is_valid_budget(budget, job):
            raise RunRefused("invalid batch budget")

        if covered(tx, pt, budget, active=False) is not True:
            raise RunRefused("batch budget uncovered")

        row = read_pending(
            tx, pt, budget=budget, workspace=binding.workspace_id, index=index,
            generation=record.claim_generation, expires_at=record.expires_at,
            provider=provider, model_id=model_id,
        )
        if type(row) is not PendingRow:
            raise RunRefused("missing pending dispatch")
        return PendingDispatch(record=record, row=row)

    return runs._transact(read)
