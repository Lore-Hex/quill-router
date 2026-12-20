"""An interrupted controller can read durable evidence but cannot authorize another send."""

import json
from dataclasses import replace

import pytest
from google.cloud.spanner_v1 import param_types as pt

from tests import test_batch_dispatch as dispatch
from trusted_router import storage_batch_runs as br
from trusted_router.sealed_pending import PendingRow
from trusted_router.services import batch_history as history
from trusted_router.services.batch_dispatch import DISPATCH_KIND, _dispatch_key
from trusted_router.services.batch_runs import RunRefused


@pytest.fixture
def booked(monkeypatch):
    case = dispatch.TestBatchDispatch()
    case.setUp()
    case.dispatch()
    fixture, binding = case.fixture, case.job.binding
    db = fixture.db
    owner = binding.api_key_lookup_hash
    marker = DISPATCH_KIND, _dispatch_key(owner, case.job.batch_id, 0)
    calls = []

    def verify(tx, types, budget, *, active):
        assert types is pt and active is False and marker in tx.reads
        assert budget == history.Budget(br._scope(binding), "6" * 64, owner, case.job.batch_id, case.job.quantity, 9)
        calls.append(tx)
        return True

    def evidence(tx, types, **params):
        assert tx is calls[-1] and types is pt
        assert params == dict(
            budget=history.Budget(br._scope(binding), "6" * 64, owner, case.job.batch_id, case.job.quantity, 9),
            workspace=binding.workspace_id, index=0, generation=1, expires_at=16,
            provider="example-provider", model_id="example-model",
        )
        return PendingRow("7" * 64, "example-auth", "sbc-" + "8" * 32)

    monkeypatch.setattr(history, "covered", verify)
    monkeypatch.setattr(history, "read_pending", evidence)
    args = dict(
        runs=br.BatchRuns(db, binding.workspace_id, owner, lambda _: 100),
        pt=pt, binding=binding, batch_id=case.job.batch_id, index=0, maximum=9,
        authority="6" * 64, provider="example-provider", model_id="example-model",
    )
    return case, args, marker, calls


def test_no_current_authority_needed_for_reconciliation(booked):
    case, args, marker, calls = booked
    api, db = case.fixture.api, case.fixture.db
    binding = case.job.binding
    api.issue(binding, dispatch._BOOT, 2, 19)
    api.halt(binding)
    api.close(case.job, dispatch._MANAGED, record_completion=lambda _: True)
    del db.rows[br._KINDS[br.Policy], binding.api_key_lookup_hash]
    db.rows = {k: v for k, v in db.rows.items() if k[0] != br._KINDS[br.Permission]}
    snapshot = db.rows.copy()
    observed = history.pending_dispatch(**args)
    assert observed.record.record_digest == dispatch._DIGEST
    assert observed.record.sequence == 1 and observed.record.boot_id == dispatch._BOOT
    assert observed.row.reference == "7" * 64
    assert len(calls) == 1 and calls[0].writes == {}
    assert db.rows == snapshot and marker in snapshot
    with pytest.raises(RunRefused):
        case.dispatch(case.query(nonce="a" * 32))


@pytest.mark.parametrize("change", [
    {"index": True}, {"index": -1}, {"index": 60}, {"maximum": True},
    {"authority": "0" * 64}, {"maximum": (1 << 53) // 11 + 1},
    {"maximum": 0}, {"maximum": (1 << 53) + 1}, {"provider": " "}, {"authority": "short"},
    {"model_id": ""}, {"batch_id": "batch_" + "0" * 32},
])
def test_wrong_reconciler_terms(booked, change):
    _, args, _, calls = booked
    with pytest.raises(RunRefused):
        history.pending_dispatch(**(args | change))
    assert not calls


@pytest.mark.parametrize("change", [
    {"index": True}, {"index": 1}, {"claim_generation": True}, {"boot_id": ""},
    {"record_digest": "a" * 64}, {"request_sha256": "0" * 64}, {"extra": 1},
    {"batch_id": "batch_" + "9" * 32}, {"expires_at": 19}, {"expires_at": 9},
    {"sequence": False}, {"binding": None}, {"boot_id": "B" * 32},
    {"sequence": 1 << 64}, {"expires_at": True}, {"claim_generation": 0},
])
def test_conflicting_marker(booked, change):
    case, args, marker, calls = booked
    rows = case.fixture.db.rows
    value = json.loads(rows[marker])
    value["value"].update(change)
    rows[marker] = json.dumps(value)
    with pytest.raises(RunRefused):
        history.pending_dispatch(**args)
    assert not calls


@pytest.mark.parametrize("kind", ["missing", "unversioned", "bool", "unexpected", "old", "different", "owner"])
def test_missing_or_malformed_records(booked, kind):
    case, args, marker, calls = booked
    db = case.fixture.db
    row = json.loads(db.rows[marker])
    if kind == "missing":
        del db.rows[marker]
    elif kind == "old":
        address = br._KINDS[br.Admission], case.fixture.api._batch(case.job.batch_id)
        admission = json.loads(db.rows[address])
        del admission["value"]["record_digest"]
        db.rows[address] = json.dumps({"v": 1, "value": admission["value"]})
    elif kind == "owner":
        args["binding"] = replace(case.job.binding, workspace_id="someone-else")
    else:
        if kind == "bool":
            row["v"] = True
        if kind == "unexpected":
            row["extra"] = None
        if kind == "unversioned":
            del row["v"]
        if kind == "different":
            row["value"]["binding"]["generation"] += 1
        db.rows[marker] = json.dumps(row)
    with pytest.raises(RunRefused):
        history.pending_dispatch(**args)
    assert not calls


def test_conflict_rechecks_marker_before_returning(booked):
    case, args, marker, calls = booked
    db = case.fixture.db
    db.interleave = lambda: db.rows.pop(marker)
    with pytest.raises(RunRefused):
        history.pending_dispatch(**args)
    assert db.conflicts == 1 and len(calls) == 1


def test_uncertain_or_incomplete_evidence_is_inconclusive(booked, monkeypatch):
    _, args, _, _ = booked
    for missing in (None, {}, "other"):
        monkeypatch.setattr(history, "read_pending", lambda *a, value=missing, **kw: value)
        with pytest.raises(RunRefused, match="missing pending"):
            history.pending_dispatch(**args)
    for unconfirmed in (False, None, 0, 1, "true"):
        monkeypatch.setattr(history, "covered", lambda *a, value=unconfirmed, **kw: value)
        with pytest.raises(RunRefused, match="uncovered"):
            history.pending_dispatch(**args)


def test_store_error_and_retried_read_under_stop(booked):
    case, args, marker, calls = booked
    db = case.fixture.db
    db.unavailable = marker
    with pytest.raises(OSError):
        history.pending_dispatch(**args)
    assert not calls
    db.unavailable = None
    db.interleave = lambda: case.fixture.api.halt(case.job.binding)
    observed = history.pending_dispatch(**args)
    assert observed.record.record_digest == dispatch._DIGEST
    assert db.conflicts == 1 and len(calls) == 2
    assert calls[0] is not calls[1]
    assert all(not tx.writes for tx in calls)
