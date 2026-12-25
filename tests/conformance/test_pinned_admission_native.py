"""Restricted job provenance through independent native store sessions."""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace

import pytest

from tests import test_storage_batch_runs as cases
from tests.conformance.spanner_emulator import emulator_store
from tests.patience import HANG
from trusted_router.services.batch_runs import RunRefused
from trusted_router.storage_batch_runs import BatchRuns

pytestmark = pytest.mark.xdist_group("conformance-spanner-emulator")


@pytest.mark.parametrize("backend", ["spanner-emulator"])
def test_pinned_admission_survives_client_replacement(native_emulator_resources, backend, unique):
    _, instance_id = native_emulator_resources
    fixture = cases.TestRunTransactions()
    fixture.setUp()
    job, shape = fixture.job, cases._MANAGED
    owner = job.binding.api_key_lookup_hash
    workspace = job.binding.workspace_id

    def connect(store):
        # Only prefix the fixture row ids. Both clients use the native
        # transaction runner and the normal entity codec and mutations.
        scoped = SimpleNamespace(
            _run_in_transaction=store._run_in_transaction,
            _read_entity_tx=lambda tx, k, i, cls: store._read_entity_tx(tx, k, unique + i, cls),
            _write_entity_tx=lambda tx, k, i, value: store._write_entity_tx(tx, k, unique + i, value),
        )
        return BatchRuns(scoped, workspace, owner, lambda tx: 11)

    with emulator_store(instance_id) as first:
        def seed(tx):
            for (kind, name), raw in fixture.db.rows.items():
                first._write_entity_tx(tx, kind, unique + name, json.loads(raw))

        first._run_in_transaction(seed)
        start = Barrier(2)

        def reserve(digest):
            api = connect(first)
            start.wait(timeout=HANG)
            try:
                return api.reserve_pinned(job, shape, record_digest=digest).record_digest
            except RunRefused:
                return None

        candidates = ("1" * 64, "2" * 64)
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(reserve, candidates))
        assert outcomes.count(None) == 1
        winner, = (value for value in outcomes if value is not None)
        assert winner in candidates

    with emulator_store(instance_id) as second:
        recovered = connect(second)
        saved = recovered.recover_pinned(job, shape)
        assert saved.record_digest == winner
        assert saved == recovered.reserve_pinned(job, shape, record_digest=winner)
        with pytest.raises(RunRefused):
            recovered.reserve_pinned(job, shape, record_digest="3" * 64)
        with pytest.raises(RunRefused):
            recovered.reserve(job, shape)
        assert recovered.recover_pinned(job, shape) == saved
        recovered.close(job, shape, record_completion=lambda tx: True)
        with pytest.raises(RunRefused):
            recovered.recover_pinned(job, shape)
        assert recovered.reconcile(job.binding, job.batch_id).closed
