"""Atomic restricted creator and lost-result recovery on the native Spanner emulator."""

import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from threading import Barrier

import pytest
from google.api_core.exceptions import FailedPrecondition
from google.cloud.spanner_v1 import param_types as pt

from tests import test_batch_classification as identity
from tests import test_batch_dispatch as cases
from tests.conformance.spanner_emulator import emulator_resources, emulator_store
from tests.conformance.test_spanner_sql_acceptance import (
    _apply_draft,
    _held_start_case,
    execute_dml,
    rolled_back,
)
from tests.patience import HANG
from trusted_router import sealed_budget, sealed_ready
from trusted_router import storage_batch_runs as br
from trusted_router.services import batch_creator
from trusted_router.services.batch_runs import RunRefused
from trusted_router.storage_codec import json_body
from trusted_router.storage_gcp_counter_dml import insert_entity_dml_at

pytestmark = pytest.mark.xdist_group("conformance-spanner-emulator")


@pytest.fixture
def isolated_draft():
    with emulator_resources() as (database, instance_id):
        _apply_draft(database)
        yield instance_id


def _instant(at):
    return datetime.fromtimestamp(at, UTC)


def _fixture(now):
    fixture = identity.TestClassification()
    fixture.setUp()
    binding = replace(identity._BINDING, work_deadline=now + 150)
    job = replace(cases._job(), binding=binding)
    fixture.now = now
    fixture.db.rows = {k: v for k, v in fixture.db.rows.items() if not k[0].startswith("batch_run_")}
    expiry = _instant(binding.work_deadline).isoformat()
    fixture.db.rows[identity._KEY] = json_body(replace(identity._RESERVED, expires_at=expiry))
    fixture.db.seed(identity._ASSIGNMENT, binding)
    fixture.db.seed(identity._HISTORY, br.WorkspaceHistory(binding))
    fixture.db.seed(identity._ROLE, br.WorkspaceRole(binding, True))
    fixture.db.seed(identity._POLICY, br.Policy(binding, now - 5, now + 60, identity._LIMITS, 30))
    run = br.RunState(binding, now - 5, now + 60, identity._LIMITS, permission_seconds=30)
    fixture.db.seed(("batch_run", br._scope(binding)), run)
    fixture.db.seed(
        cases._slot(cases._MANAGED, binding),
        br.Slot(binding, job.kind, job.quantity, cases._MANAGED, None),
    )
    fixture.api.issue(binding, cases._BOOT, 1, now + 30)
    budget = sealed_budget.Budget(
        br._scope(binding), "b" * 64, binding.api_key_lookup_hash, job.batch_id, job.quantity, 1,
    )
    plan = sealed_ready.ReadyPlan(
        budget, binding.workspace_id, identity._KEY[1],
        tuple(f"{i + 1:064x}" for i in range(job.quantity)),
        _instant(now - 1).replace(microsecond=123456), _instant(now + 90),
        _instant(now + 100), _instant(now + 150),
    )
    return job, plan, fixture.db.rows


def _state(store, job):
    def read(tx):
        def one(sql):
            row, = tx.execute_sql(sql)
            return row[0]

        pin = store._read_entity_tx(
            tx, "batch_run_admission", job.binding.api_key_lookup_hash + ":" + job.batch_id, dict,
        )
        run = store._read_entity_tx(tx, "batch_run", br._scope(job.binding), dict)["value"]
        return (
            pin["value"]["record_digest"] if pin else None,
            run["accepted_items"], run["outstanding_jobs"], run["outstanding_bytes"],
            one("SELECT held_micro FROM tr_sealed_budget"),
            one("SELECT COUNT(*) FROM tr_sealed_exposure"),
            one("SELECT COUNT(*) FROM tr_sealed_position"),
        )

    return store._run_in_transaction(read)


@pytest.mark.parametrize("backend", ["spanner-emulator"])
def test_one_admission_across_sessions(isolated_draft, backend, monkeypatch):
    with emulator_store(isolated_draft) as first:
        now = int(time.time())
        job, plan, rows = _fixture(now)
        budget = plan.budget
        _, seeds, _, _ = _held_start_case(budget)

        def connect(store):
            return br.BatchRuns(store, plan.workspace, budget.owner, lambda tx: int(time.time()))

        def provision(tx):
            for (kind, name), raw in rows.items():
                insert_entity_dml_at(tx, pt, kind, name, raw, _instant(now))
            assert execute_dml(tx, seeds[:1], batch=False) == [1]

        first._run_in_transaction(provision)
        empty = (None, 0, 0, 0, 0, 0, 0)
        assert _state(first, job) == empty

        def resolve(tx, expected, shape, digest):
            assert (expected, shape, digest) == (job, cases._MANAGED, cases._DIGEST)
            return plan

        args = dict(
            record_digest=cases._DIGEST, boot_id=cases._BOOT, sequence=1,
            authority=budget.authority, unit_maximum=budget.per_item_maximum, resolve=resolve, pt=pt,
        )

        def create():
            return batch_creator.reserve_ready(connect(first), job, cases._MANAGED, **args)

        original = batch_creator._write_admission
        staged = []

        def interrupt(tx, *pos, **kwargs):
            original(tx, *pos, **kwargs)
            staged.append(True)
            raise RunRefused("interrupted after final write")

        with monkeypatch.context() as patch:
            patch.setattr(batch_creator, "_write_admission", interrupt)
            with pytest.raises(RunRefused, match="interrupted after final write"):
                create()
        assert staged and _state(first, job) == empty
        with pytest.raises(RunRefused):
            batch_creator.confirm_admission(connect(first), job, cases._MANAGED, **args)
        assert _state(first, job) == empty

        start = Barrier(2)

        def submit():
            start.wait(timeout=HANG)
            try:
                return create()
            except RunRefused:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            calls = [pool.submit(submit) for _ in range(2)]
            results = [call.result() for call in calls]
        assert results.count(None) == 1
        winner, = (value for value in results if value is not None)
        assert winner.record_digest == cases._DIGEST
        q = job.quantity
        committed = (cases._DIGEST, q, 1, job.body_bytes, q, 1, q)
        assert _state(first, job) == committed

    with emulator_store(isolated_draft) as second:
        fresh = connect(second)

        def recover(**changes):
            return batch_creator.confirm_admission(fresh, job, cases._MANAGED, **(args | changes))

        assert recover() == winner
        reversed_plan = replace(plan, references=tuple(reversed(plan.references)))
        with pytest.raises(RunRefused):
            recover(resolve=lambda *_: reversed_plan)
        with pytest.raises(RunRefused):
            batch_creator.reserve_ready(fresh, job, cases._MANAGED, **args)
        assert _state(second, job) == committed

        def revoke(tx):
            assert tx.execute_update("UPDATE tr_sealed_budget SET enabled=FALSE WHERE TRUE") == 1

        second._run_in_transaction(revoke)
        with pytest.raises(RunRefused):
            recover()
        assert _state(second, job) == committed


@pytest.mark.parametrize("backend", ["spanner-emulator"])
def test_position_conflicts_and_freshness(isolated_draft, backend):
    with emulator_store(isolated_draft) as store:
        now = int(time.time())
        _, plan, _ = _fixture(now)
        budget = plan.budget
        _, seeds, hold, _ = _held_start_case(budget)
        plan = replace(plan, references=(*plan.references[:-1], hold.reference))
        current = dict(valid_from=_instant(now - 2), valid_until=_instant(now + 28))
        future = dict(valid_from=_instant(now + 60), valid_until=_instant(now + 65))
        expired = dict(valid_from=_instant(now - 60), valid_until=_instant(now - 59))

        def confirm(tx, window):
            return sealed_ready.confirm_ready(tx, pt, plan=plan, **window)

        for stale in (expired, future):
            with rolled_back(store._database) as tx:
                assert execute_dml(tx, seeds[:1], batch=False) == [1]
                with pytest.raises((FailedPrecondition, sealed_budget.BudgetError)):
                    sealed_ready.prepare(tx, pt, plan=plan, **stale)

        with rolled_back(store._database) as tx:
            assert execute_dml(tx, seeds, batch=False) == [1] * len(seeds)
            with pytest.raises(sealed_budget.BudgetError):
                sealed_ready.prepare(tx, pt, plan=plan, **current)
            assert not sealed_budget.covered(tx, pt, budget, active=False)

        with rolled_back(store._database) as tx:
            assert execute_dml(tx, seeds[:1], batch=False) == [1]
            sealed_ready.prepare(tx, pt, plan=plan, **current)
            assert confirm(tx, current)
            assert not confirm(tx, future)
            assert not confirm(tx, expired)
            assert execute_dml(tx, seeds[1:], batch=False) == [1] * (len(seeds) - 1)
            assert not confirm(tx, current)

        for statement in (
            "UPDATE tr_sealed_position SET restricted=FALSE WHERE item_index=1",
            "UPDATE tr_sealed_position SET workspace_id='different' WHERE item_index=1",
            "UPDATE tr_sealed_position SET key_hash='different' WHERE item_index=1",
            "UPDATE tr_sealed_position SET item_count=item_count+1 WHERE item_index=1",
            "UPDATE tr_sealed_position SET ledger_authority=owner_lookup_hash WHERE item_index=1",
            "UPDATE tr_sealed_position SET allow_from=TIMESTAMP_ADD(allow_from, INTERVAL 1 MICROSECOND) "
            "WHERE item_index=1",
            "DELETE FROM tr_sealed_position WHERE item_index=1",
        ):
            with rolled_back(store._database) as tx:
                assert execute_dml(tx, seeds[:1], batch=False) == [1]
                sealed_ready.prepare(tx, pt, plan=plan, **current)
                assert confirm(tx, current)
                assert tx.execute_update(statement) == 1
                assert not confirm(tx, current), statement
