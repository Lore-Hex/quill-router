"""Atomic insert-only historical provisioning for restricted managed schedules.

Persists verified original classification evidence and the corresponding
preapproved manifest in one store-owned transaction. This module records
historical evidence only: it never issues permissions, reserves funds,
admits work, dispatches batches, claims or modifies slots, selects routes,
updates or repairs existing rows, or acts as live authority.

The caller must be independently authenticated and provide an authorize
callback that checks provisioning permission, current policy, and the exact
approval inside every transaction attempt. All table reads occur before any
insert with a pending commit timestamp, and the transaction clock must be
independent of the written table.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from typing import Any

from trusted_router import storage_codec, storage_gcp_counter_dml
from trusted_router.gateway_boot import GATEWAY_BOOT_KIND
from trusted_router.services import batch_origin
from trusted_router.services.batch_creator import _current_account
from trusted_router.services.batch_manifest import MANIFEST_KIND, _verify_gateway_boot
from trusted_router.services.batch_origin import OriginalApproval
from trusted_router.services.batch_runs import Run, RunRefused
from trusted_router.storage_batch_runs import BatchRuns, Permission
from trusted_router.storage_models import GatewayBoot

__all__ = ["provision_original"]

_REFUSED = "batch provision unavailable"


def _check_times(
    ts: int,
    *,
    runs: BatchRuns,
    run: Run,
    approval: OriginalApproval,
    permit: Permission,
) -> None:
    binding = approval.scope.job.binding
    if run.classify(runs._workspace, runs._owner, ts) != binding:
        raise RunRefused(_REFUSED)
    approval.create.check_time(ts)
    if not run.starts_at <= approval.classified_at <= ts:
        raise RunRefused(_REFUSED)
    if ts >= run.submit_deadline or approval.create.expires_at > run.submit_deadline:
        raise RunRefused(_REFUSED)
    if not permit.issued_at <= ts < permit.valid_until:
        raise RunRefused(_REFUSED)
    if permit.valid_until > approval.pin.valid_until or ts >= approval.pin.valid_until:
        raise RunRefused(_REFUSED)
    if not approval.issuer.valid_from <= ts < approval.issuer.valid_until:
        raise RunRefused(_REFUSED)
    ts_dt = dt.datetime.fromtimestamp(ts, dt.UTC)
    if not approval.plan.allow_from <= ts_dt < approval.plan.allow_until:
        raise RunRefused(_REFUSED)


def _insert_row(tx: Any, pt: Any, kind: str, entity_id: str, row: dict[str, Any]) -> None:
    body = storage_codec.json_body(row)
    if type(body) is not str or not body:
        raise RunRefused(_REFUSED)
    sql, params, types = storage_gcp_counter_dml.entity_insert_statement(
        pt, kind, entity_id, body
    )
    if type(sql) is not str or not sql:
        raise RunRefused(_REFUSED)
    updated = tx.execute_update(sql, params=params, param_types=types)
    if type(updated) is not int or updated != 1:
        raise RunRefused(_REFUSED)


def provision_original(
    *,
    runs: BatchRuns,
    approval: OriginalApproval,
    proof: str,
    pt: Any,
    authorize: Callable[[Any, OriginalApproval], bool],
) -> None:
    """Atomically insert original classification evidence and its manifest.

    Owns the store transaction via ``runs._transact`` so conflict retries
    recheck authorization, proof verification, live run/policy/slot/admission/
    permission state, and deadlines. Inserts both rows only when absent and
    aborts on any duplicate, error, or late final time sample.
    """
    try:
        if (
            type(runs) is not BatchRuns
            or type(approval) is not OriginalApproval
            or type(proof) is not str
            or not proof
            or pt is None
            or not callable(authorize)
            or not callable(runs._clock)
        ):
            raise RunRefused(_REFUSED)

        def attempt(tx: Any, sample: Callable[[], int]) -> None:
            if tx is None or not callable(getattr(tx, "execute_update", None)):
                raise RunRefused(_REFUSED)
            if authorize(tx, approval) is not True:
                raise RunRefused(_REFUSED)

            scope = approval.scope
            job = scope.job
            binding = job.binding
            if runs._owner != binding.api_key_lookup_hash or runs._workspace != binding.workspace_id:
                raise RunRefused(_REFUSED)

            # Reconstruct both rows together on the current attempt.
            origin_row, manifest_row = batch_origin._verified_rows(approval, proof)
            if any(type(row) is not dict or not row for row in (origin_row, manifest_row)):
                raise RunRefused(_REFUSED)
            origin_kind = batch_origin.ORIGIN_KIND
            entity_id = approval._entity_id()
            manifest_id = runs._owner + ":" + job.batch_id
            if entity_id != runs._owner + ":" + approval.create.nonce:
                raise RunRefused(_REFUSED)
            run, policy = runs._current(tx)
            if (
                run.binding != binding
                or policy.binding != binding
                or run.starts_at != scope.run_starts_at
            ):
                raise RunRefused(_REFUSED)

            if runs._read_admission(tx, job.batch_id) is not None:
                raise RunRefused(_REFUSED)
            runs._match(tx, run, job, scope.shape, None)
            if _current_account(runs, tx) != approval.plan.account:
                raise RunRefused(_REFUSED)
            boot = runs._store._read_entity_tx(tx, GATEWAY_BOOT_KIND, approval.pin.kid, GatewayBoot)
            _verify_gateway_boot(boot, approval.pin)

            permit = runs._permission(tx, run, policy, scope.boot_id)
            if (
                type(permit) is not Permission
                or permit.binding != binding
                or permit.boot_id != scope.boot_id
                or permit.sequence != scope.sequence
            ):
                raise RunRefused(_REFUSED)

            if runs._store._read_entity_tx(tx, origin_kind, entity_id, dict) is not None:
                raise RunRefused(_REFUSED)
            if runs._store._read_entity_tx(tx, MANIFEST_KIND, manifest_id, dict) is not None:
                raise RunRefused(_REFUSED)

            now = sample()
            _check_times(now, runs=runs, run=run, approval=approval, permit=permit)

            _insert_row(tx, pt, origin_kind, entity_id, origin_row)
            _insert_row(tx, pt, MANIFEST_KIND, manifest_id, manifest_row)

            after = sample()
            _check_times(after, runs=runs, run=run, approval=approval, permit=permit)

        runs._transact(attempt)
    except Exception:
        raise RunRefused(_REFUSED) from None
