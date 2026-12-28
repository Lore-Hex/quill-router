"""Atomic restricted managed batch creation and read-only confirmation.

Only an authenticated trusted creator with the exact recorded frame digest,
approved boot permission, server authority and unit maximum may call these
operations. The caller-supplied resolver must independently read previously
persisted, verified original terms, fresh permission and references from the
authoritative manifest and validate the current boot, policy and exact digest
on every transaction attempt. Never mint, echo, cache across attempts, repair
or upgrade admissions, reclassify work or grant dispatch permission.
"""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Callable
from dataclasses import asdict, replace
from typing import Any

from trusted_router import sealed_ready
from trusted_router.sealed_budget import Budget
from trusted_router.sealed_ready import ReadyPlan
from trusted_router.services.batch_runs import Job, Run, RunRefused
from trusted_router.storage_batch_runs import (
    _KINDS,
    Admission,
    BatchRuns,
    Permission,
    PinnedAdmission,
    Shape,
    Slot,
    _scope,
)
from trusted_router.storage_codec import json_body
from trusted_router.storage_gcp_counter_dml import entity_insert_statement, update_entity_body_dml

__all__ = ["confirm_admission", "reserve_ready"]

_MAX_SEQUENCE = (1 << 64) - 1
_ZERO_DIGEST = "0" * 64
_MAX_READY_COUNT = 60
_MAX_READY_TOTAL = 1 << 53
_MAX_VALID_SECONDS = 30
_HEX32 = re.compile(r"\A[a-f0-9]{32}\Z", re.ASCII)
_HEX64 = re.compile(r"\A[a-f0-9]{64}\Z", re.ASCII)
_Resolver = Callable[[Any, Job, Shape, str], ReadyPlan | None]


def _as_utc(seconds: int) -> dt.datetime:
    return dt.datetime.fromtimestamp(seconds, dt.UTC)


def _check_inputs(
    runs: BatchRuns,
    job: Job,
    shape: Shape,
    *,
    record_digest: str,
    boot_id: str,
    sequence: int,
    authority: str,
    unit_maximum: int,
    resolve: _Resolver,
) -> None:
    if type(runs) is not BatchRuns:
        raise RunRefused("invalid batch runs")
    if type(job) is not Job or job.kind != "managed":
        raise RunRefused("invalid pinned work")
    if type(shape) is not Shape:
        raise RunRefused("invalid pinned work")
    shape.check(job)
    if (
        type(record_digest) is not str
        or _HEX64.fullmatch(record_digest) is None
        or record_digest == _ZERO_DIGEST
    ):
        raise RunRefused("invalid record digest")
    if type(boot_id) is not str or _HEX32.fullmatch(boot_id) is None:
        raise RunRefused("invalid boot")
    if type(sequence) is not int or not 1 <= sequence <= _MAX_SEQUENCE:
        raise RunRefused("invalid permission sequence")
    if type(authority) is not str or _HEX64.fullmatch(authority) is None or authority == _ZERO_DIGEST:
        raise RunRefused("invalid authority")
    if (
        type(unit_maximum) is not int
        or unit_maximum < 1
        or not 1 <= job.quantity <= _MAX_READY_COUNT
        or job.quantity * unit_maximum > _MAX_READY_TOTAL
    ):
        raise RunRefused("invalid ready budget")
    if not callable(resolve):
        raise RunRefused("invalid ready resolver")


def _current_account(runs: BatchRuns, tx: Any) -> str:
    lookup = runs._store._read_entity_tx(tx, "api_key_lookup", runs._owner, dict)
    if not isinstance(lookup, dict) or type(lookup) is not dict:
        raise RunRefused("missing batch identity")
    account = lookup.get("key_id")
    if not isinstance(account, str) or type(account) is not str or not account:
        raise RunRefused("missing batch identity")
    return account


def _valid_window(
    run: Run,
    permit: Permission | None,
    *,
    sequence: int,
    for_create: bool,
) -> tuple[int, int]:
    if permit is None or permit.sequence != sequence:
        raise RunRefused("permission unavailable")
    valid_from = permit.issued_at
    valid_until = min(
        permit.valid_until,
        permit.issued_at + _MAX_VALID_SECONDS,
        run.binding.work_deadline,
    )
    if for_create:
        valid_until = min(valid_until, run.submit_deadline)
    if valid_from >= valid_until:
        raise RunRefused("permission expired")
    return valid_from, valid_until


def _validate_plan(
    plan: ReadyPlan | None,
    *,
    run: Run,
    job: Job,
    account: str,
    authority: str,
    unit_maximum: int,
    observed: int,
) -> ReadyPlan:
    if type(plan) is not ReadyPlan or not plan.valid():
        raise RunRefused("invalid ready plan")
    if plan.workspace != job.binding.workspace_id:
        raise RunRefused("different plan workspace")
    if plan.account != account:
        raise RunRefused("different plan account")
    expected_budget = Budget(
        run_id=_scope(run.binding),
        authority=authority,
        owner=run.binding.api_key_lookup_hash,
        batch=job.batch_id,
        count=job.quantity,
        per_item_maximum=unit_maximum,
    )
    if plan.budget != expected_budget:
        raise RunRefused("different plan budget")
    if (plan.allow_from < _as_utc(run.starts_at)
            or plan.assignment_until > _as_utc(run.binding.work_deadline)):
        raise RunRefused("plan outside run")
    if _as_utc(observed) >= plan.allow_until:
        raise RunRefused("plan allow window closed")
    return plan


def reserve_ready(
    runs: BatchRuns,
    job: Job,
    shape: Shape,
    *,
    record_digest: str,
    boot_id: str,
    sequence: int,
    authority: str,
    unit_maximum: int,
    resolve: _Resolver,
    pt: Any,
) -> PinnedAdmission:
    """Atomically pin fresh managed work and prepare sealed ready positions."""
    return _admission(
        runs, job, shape, record_digest, boot_id, sequence, authority, unit_maximum, resolve, pt,
        create=True,
    )


def confirm_admission(
    runs: BatchRuns,
    job: Job,
    shape: Shape,
    *,
    record_digest: str,
    boot_id: str,
    sequence: int,
    authority: str,
    unit_maximum: int,
    resolve: _Resolver,
    pt: Any,
) -> PinnedAdmission:
    """Confirm an existing open pinned admission and sealed ready state read-only."""
    return _admission(
        runs, job, shape, record_digest, boot_id, sequence, authority, unit_maximum, resolve, pt,
        create=False,
    )


def _write_admission(
    tx: Any, pt: Any, run: Run, slot: Slot, admission: PinnedAdmission, now: int, batch: str,
) -> None:
    # Keep every write in DML. Run and slot already exist. Insert the new
    # pin last, after all reads, because it sets the pending commit time.
    prefix = _scope(run.binding)
    for row, name in ((run, prefix), (slot, prefix + ":" + slot.shape.job)):
        updated = update_entity_body_dml(
            tx, pt, _KINDS[type(row)], name,
            json_body({"v": 1, "value": asdict(row)}), _as_utc(now),
        )
        if type(updated) is not int or updated != 1:
            raise RunRefused("admission update incomplete")
    sql, params, types = entity_insert_statement(
        pt, _KINDS[PinnedAdmission], batch, json_body({"v": 2, "value": asdict(admission)}),
    )
    written = tx.execute_update(sql, params=params, param_types=types)
    if type(written) is not int or written != 1:
        raise RunRefused("admission insert incomplete")


def _admission(
    runs: BatchRuns, job: Job, shape: Shape, record_digest: str, boot_id: str, sequence: int,
    authority: str, unit_maximum: int, resolve: _Resolver, pt: Any, *, create: bool,
) -> PinnedAdmission:
    _check_inputs(
        runs, job, shape, record_digest=record_digest, boot_id=boot_id, sequence=sequence,
        authority=authority, unit_maximum=unit_maximum, resolve=resolve,
    )

    def attempt(tx: Any, sample: Callable[[], int]) -> PinnedAdmission:
        run, policy = runs._current(tx)
        if run.binding != job.binding:
            raise RunRefused("wrong run")
        permit = runs._permission(tx, run, policy, boot_id)
        first, end = _valid_window(run, permit, sequence=sequence, for_create=create)
        before = sample()
        if not first <= before < end:
            raise RunRefused("permission expired")
        if create:
            if runs._read_admission(tx, job.batch_id) is not None:
                raise RunRefused("existing admission")
            slot = runs._match(tx, run, job, shape, None)
            updated, reservation = run.reserve(job, None, before)
            saved: Admission = PinnedAdmission(reservation, shape, record_digest)
        else:
            saved = runs._open(tx, run, job.batch_id, lambda: before)
            runs._check(saved, job, shape, record_digest=record_digest)
        if type(saved) is not PinnedAdmission:
            raise RunRefused("missing work pin")
        account = _current_account(runs, tx)
        plan = _validate_plan(
            resolve(tx, job, shape, record_digest), run=run, job=job, account=account,
            authority=authority, unit_maximum=unit_maximum, observed=before,
        )
        if create:
            sealed_ready.prepare(
                tx, pt, plan=plan, valid_from=_as_utc(first), valid_until=_as_utc(end),
            )
            _write_admission(
                tx, pt, updated, replace(slot, batch_id=job.batch_id), saved, before, runs._batch(job.batch_id),
            )
        elif sealed_ready.confirm_ready(
            tx, pt, plan=plan, valid_from=_as_utc(first), valid_until=_as_utc(end),
        ) is not True:
            raise RunRefused("ready confirmation refused")
        after = sample()
        if after >= end or _as_utc(after) >= plan.allow_until:
            raise RunRefused("permission expired before commit")
        return saved

    return runs._transact(attempt)
