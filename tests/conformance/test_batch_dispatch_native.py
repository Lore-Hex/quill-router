"""A dispatch grant and its consumption share one native transaction."""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace

import pytest

from tests import test_batch_dispatch as cases
from tests.conformance.spanner_emulator import emulator_store
from trusted_router.services.batch_dispatch import DISPATCH_KIND, _dispatch_key
from trusted_router.services.batch_runs import RunRefused
from trusted_router.storage_batch_runs import BatchRuns

pytestmark = pytest.mark.xdist_group("conformance-spanner-emulator")


@pytest.mark.parametrize("backend", ["spanner-emulator"])
def test_single_dispatch_across_native_sessions(native_emulator_resources, backend, unique):
    _, instance_id = native_emulator_resources
    case = cases.TestBatchDispatch()
    case.setUp()
    query = case.query()
    job = case.job
    owner = job.binding.api_key_lookup_hash
    marker = _dispatch_key(owner, job.batch_id, query.index)
    accounting = case.consume_key(query.index)

    def connect(store):
        scoped = SimpleNamespace(
            _run_in_transaction=store._run_in_transaction,
            _read_entity_tx=lambda tx, k, i, cls: store._read_entity_tx(tx, k, unique + i, cls),
            _write_entity_tx=lambda tx, k, i, value: store._write_entity_tx(tx, k, unique + i, value),
        )
        return BatchRuns(scoped, job.binding.workspace_id, owner, lambda tx: 11)

    def read_pair(api):
        def check(tx):
            read = api._store._read_entity_tx
            return read(tx, DISPATCH_KIND, marker, dict), read(tx, *accounting, dict)

        return api._store._run_in_transaction(check)

    with emulator_store(instance_id) as first:
        def seed(tx):
            for (kind, name), raw in case.fixture.db.rows.items():
                first._write_entity_tx(tx, kind, unique + name, json.loads(raw))

        first._run_in_transaction(seed)
        initial = connect(first)

        def refuse(tx, item):
            initial._store._write_entity_tx(tx, *accounting, {"nonce": item.nonce})
            return False

        with pytest.raises(RunRefused):
            case.dispatch(runs=initial, consume=refuse)
        assert read_pair(initial) == (None, None)

        start = Barrier(2)

        def attempt(nonce):
            api = connect(first)
            item = case.query(nonce=nonce)

            def consume(tx, request):
                api._store._write_entity_tx(tx, *accounting, {"nonce": request.nonce})
                return True

            start.wait(timeout=10)
            try:
                reply, proof = case.dispatch(item, runs=api, consume=consume)
            except RunRefused:
                return None
            case.verify_proof(item.encode(), reply, proof)
            return nonce

        candidates = ("a" * 32, "b" * 32)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(attempt, candidates))
        assert results.count(None) == 1
        winner, = (value for value in results if value is not None)
        assert winner in candidates

    with emulator_store(instance_id) as second:
        fresh = connect(second)
        recorded, payment = read_pair(fresh)
        assert recorded["value"]["record_digest"] == query.record_digest
        assert recorded["value"]["request_sha256"] == query.request_sha256
        assert payment == {"nonce": winner}
        invoked = []

        def refuse_replay(tx, item):
            invoked.append(item)
            return True

        with pytest.raises(RunRefused):
            case.dispatch(case.query(nonce="c" * 32), runs=fresh, consume=refuse_replay)
        assert not invoked
        assert read_pair(fresh) == (recorded, payment)
