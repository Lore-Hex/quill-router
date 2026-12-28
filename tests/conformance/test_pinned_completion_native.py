"""Competing completion receipts on independent native Spanner clients."""

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from threading import Barrier
from types import SimpleNamespace

import pytest

from tests import test_storage_batch_runs as cases
from tests.conformance.spanner_emulator import emulator_store
from tests.patience import HANG
from trusted_router.services.batch_runs import RunRefused
from trusted_router.storage_batch_runs import BatchRuns, PinnedAdmission

pytestmark = pytest.mark.xdist_group("conformance-spanner-emulator")


@pytest.mark.parametrize("backend", ["spanner-emulator"])
def test_pinned_completion_across_clients(native_emulator_resources, backend, unique):
    _, instance_id = native_emulator_resources
    fixture = cases.TestRunTransactions()
    fixture.setUp()
    job, shape = fixture.job, cases._MANAGED
    other_shape = replace(shape, job="s2")
    other = cases._job(other_shape, count=3, suffix="2")
    fixture.approve(other, other_shape)
    pin = "1" * 64
    candidates = ((17, "2" * 64), (18, "3" * 64))
    receipt = ("batch_run_completion", cases._batch(job)[1])

    def connect(store):
        scoped = SimpleNamespace(
            _run_in_transaction=store._run_in_transaction,
            _read_entity_tx=lambda tx, k, i, cls: store._read_entity_tx(tx, k, unique + i, cls),
            _write_entity_tx=lambda tx, k, i, value: store._write_entity_tx(tx, k, unique + i, value),
        )
        return BatchRuns(scoped, job.binding.workspace_id, job.binding.api_key_lookup_hash, lambda tx: 11)

    def read(store):
        def snapshot(tx):
            def row(kind, name):
                return store._read_entity_tx(tx, kind, unique + name, dict)

            run = row(*cases._RUN)["value"]
            counters = run["accepted_items"], run["outstanding_jobs"], run["outstanding_bytes"]
            marks = [row("fixture_terminal", str(gen)) for gen, _ in candidates]
            return counters, row(*cases._batch(job)), row(*receipt), marks

        return store._run_in_transaction(snapshot)

    def finish(store, candidate, record, digest=pin):
        generation, completion = candidate
        return connect(store).close_pinned(
            job, shape, record_digest=digest, admission_generation=generation,
            completion_digest=completion, record_completion=record,
        )

    with emulator_store(instance_id) as first, emulator_store(instance_id) as second:
        def seed(tx):
            for (kind, name), raw in fixture.db.rows.items():
                first._write_entity_tx(tx, kind, unique + name, json.loads(raw))

        first._run_in_transaction(seed)
        api = connect(first)
        saved = api.reserve_pinned(job, shape, record_digest=pin)
        outstanding = api.reserve_pinned(other, other_shape, record_digest="4" * 64)
        accepted = job.quantity + other.quantity
        before = (
            (accepted, 2, job.body_bytes + other.body_bytes),
            {"v": 2, "value": asdict(saved)}, None, [None, None],
        )
        assert read(second) == before

        staged = []

        def refuse(tx):
            first._write_entity_tx(tx, "fixture_terminal", unique + "17", {"aborted": True})
            staged.append(True)
            return False

        with pytest.raises(RunRefused):
            finish(first, candidates[0], refuse)
        assert staged
        assert read(second) == before

        # Spanner can retry either callback. Count only the writes that committed.
        start = Barrier(2)

        def attempt(store, candidate):
            generation, completion = candidate

            def record(tx):
                store._write_entity_tx(
                    tx, "fixture_terminal", unique + str(generation), {"digest": completion},
                )
                return True

            start.wait(timeout=HANG)
            try:
                return finish(store, candidate, record)
            except RunRefused:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(attempt, (first, second), candidates))
        assert results.count(None) == 1
        winner = 1 - results.index(None)
        closed = replace(saved, reservation=replace(saved.reservation, closed=True))
        assert type(results[winner]) is PinnedAdmission
        assert results[winner] == closed

    with emulator_store(instance_id) as fresh:
        def unexpected(tx):
            pytest.fail("a closed admission reached the completion callback")

        generation, completion = candidates[winner]
        marks = [None, None]
        marks[winner] = {"digest": completion}
        counters, admission, stored, committed = read(fresh)
        assert counters == (accepted, 1, other.body_bytes)
        assert admission == {"v": 2, "value": asdict(closed)}
        assert committed == marks
        assert stored == {
            "v": 1,
            "value": {
                "job": asdict(job), "shape": asdict(shape), "record_digest": pin,
                "admission_generation": generation, "completion_digest": completion,
            },
        }
        assert finish(fresh, candidates[winner], unexpected) == closed
        with pytest.raises(RunRefused):
            finish(fresh, (generation + 1, completion), unexpected)
        with pytest.raises(RunRefused):
            finish(fresh, (generation, "5" * 64), unexpected)
        with pytest.raises(RunRefused):
            finish(fresh, candidates[winner], unexpected, digest="6" * 64)
        assert connect(fresh).recover_pinned(other, other_shape) == outstanding
        assert read(fresh) == (counters, admission, stored, committed)

        # A closed bit alone cannot reconstruct missing evidence.
        fresh._delete_entities(receipt[0], [unique + receipt[1]])
        with pytest.raises(RunRefused):
            finish(fresh, candidates[winner], unexpected)
        assert read(fresh) == (counters, admission, None, committed)
