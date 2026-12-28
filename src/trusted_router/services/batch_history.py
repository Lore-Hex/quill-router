"""Inactive read-only historical reconciliation for a managed batch item.

Call only from an independently authenticated historical reconciler with
verified original route terms and owner scope. Never use worker inputs
or HTTP parameters. The result cannot start or reissue work, establish
provider usage, settle, or refund. Absence is inconclusive.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, fields
from typing import Any, TypeVar

from trusted_router.sealed_budget import Budget, covered
from trusted_router.sealed_pending import PendingRow, read_pending
from trusted_router.sealed_start import ParamTypes, _is_hex64, _is_micro, _is_visible_ascii
from trusted_router.services.batch_booking import _is_valid_budget, _is_valid_job
from trusted_router.services.batch_dispatch import (
    DISPATCH_KIND,
    DispatchRecord,
    _dispatch_key,
)
from trusted_router.services.batch_frame import _restricted_request_digest
from trusted_router.services.batch_runs import Binding, Job, RunRefused
from trusted_router.storage_batch_runs import (
    BatchRuns,
    EntityStore,
    Permission,
    PinnedAdmission,
    Shape,
    _decode,
    _scope,
)
from trusted_router.storage_codec import json_body

__all__ = [
    "PendingDispatch",
    "pending_dispatch",
    "recorded_dispatch",
]

_MAX_MANAGED_ITEMS = 60
_MANAGED_BATCH_RE = re.compile(r"\Abatch_[a-f0-9]{32}\Z", re.ASCII)
_DISPATCH_FIELDS = frozenset(part.name for part in fields(DispatchRecord))
_T = TypeVar("_T")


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


@dataclass(frozen=True, slots=True, repr=False)
class _HistoryStore:
    """Keep the existing typed decoders, checking raw evidence before JSON loses duplicate keys."""

    store: EntityStore
    pt: ParamTypes

    def _run_in_transaction(self, func: Callable[[Any], _T]) -> _T:
        return self.store._run_in_transaction(func)

    def _write_entity_tx(self, transaction: Any, kind: str, entity_id: str, value: Any) -> None:
        raise RunRefused("read-only history")

    def _read_entity_tx(self, transaction: Any, kind: str, entity_id: str, cls: type[_T]) -> _T:
        rows = list(transaction.execute_sql(
            "SELECT body FROM tr_entities WHERE kind=@kind AND id=@id",
            params={"kind": kind, "id": entity_id},
            param_types={"kind": self.pt.STRING, "id": self.pt.STRING},
        ))
        if len(rows) != 1 or type(rows[0]) not in (tuple, list) or len(rows[0]) != 1:
            raise RunRefused("missing or ambiguous history")
        raw = rows[0][0]
        # These six bounded metadata envelopes all use storage_codec.json_body.
        if type(raw) is not str or not 0 < len(raw) <= 4096:
            raise RunRefused("invalid history body")
        data = json.loads(raw)
        if type(data) is not dict or json_body(data) != raw:
            raise RunRefused("noncanonical history")
        return cls(**data)


def recorded_dispatch(
    *,
    runs: BatchRuns,
    pt: ParamTypes,
    job: Job,
    shape: Shape,
    record_digest: str,
    index: int,
    claim_generation: int,
    permission: Permission,
    expires_at: int,
) -> DispatchRecord:
    """Confirm a committed dispatch marker against independent historical terms.

    The trusted reconciler supplies the original permission, including its
    issuance and cutoff. Only boot and sequence survive in the marker. The
    live permission may have been renewed or removed. This read grants no
    rights and makes no assertion about a hold, provider call or settlement.
    """
    if (
        type(runs) is not BatchRuns or getattr(pt, "STRING", None) is None
        or type(runs._workspace) is not str or type(runs._owner) is not str
    ):
        raise RunRefused("invalid history reader")
    view = BatchRuns(_HistoryStore(runs._store, pt), runs._workspace, runs._owner, runs._clock)

    def read(tx: Any, _: Any) -> DispatchRecord:
        request = _restricted_request_digest(job, shape, index)
        if (
            type(permission) is not Permission or type(permission.binding) is not Binding
            or permission.binding != job.binding
        ):
            raise RunRefused("different worker assignment")
        permission.binding.__post_init__()
        permission.__post_init__()
        expected = DispatchRecord(
            binding=job.binding, batch_id=job.batch_id, index=index,
            boot_id=permission.boot_id, sequence=permission.sequence,
            claim_generation=claim_generation, record_digest=record_digest,
            request_sha256=request, expires_at=expires_at,
        )
        run = view._owned(tx, job.binding)
        saved = view._find(tx, run, job.batch_id)
        view._check(saved, job, shape, record_digest=record_digest)
        if (
            type(saved) is not PinnedAdmission or run.accepted_items < job.quantity
            or not run.starts_at <= permission.issued_at < expires_at <= permission.valid_until
            or permission.valid_until > run.last_permission_end
            or permission.valid_until - permission.issued_at > run.permission_seconds
        ):
            raise RunRefused("inconsistent dispatch history")
        if saved.reservation.closed:
            if run.accepted_items < job.quantity + run.outstanding_jobs:
                raise RunRefused("inconsistent closed reservation")
        else:
            run._check_open(job)
        key = _dispatch_key(job.binding.api_key_lookup_hash, job.batch_id, index)
        record = _read_dispatch_record(view, tx, key)
        if record != expected:
            raise RunRefused("different recorded dispatch")
        return record

    try:
        result = view._transact(read)
        if type(result) is not DispatchRecord:
            raise RunRefused("inconclusive dispatch history")
        return result
    except (TypeError, AttributeError, KeyError, ValueError, RecursionError, OverflowError):
        raise RunRefused("dispatch history unavailable") from None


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
