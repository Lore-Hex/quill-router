"""An interrupted controller can read durable evidence but cannot authorize another send."""

import hashlib
import json
from dataclasses import dataclass, field, replace
from typing import Any

import pytest
from google.cloud.spanner_v1 import param_types as pt

from tests import test_batch_dispatch as dispatch
from tests import test_storage_batch_runs as storage
from trusted_router import storage_batch_runs as br
from trusted_router.sealed_pending import PendingRow
from trusted_router.services import batch_history as history
from trusted_router.services.batch_dispatch import DISPATCH_KIND, _dispatch_key
from trusted_router.services.batch_runs import RunRefused
from trusted_router.storage_codec import json_body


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


def _wire_digest(index: int) -> str:
    # Independently serialize the gateway's synthetic streaming body.
    marker = f"trload/1 run=example-run phase=warm kind=managed job=s1 item={index} pad="
    wire = {
        "max_tokens": 20,
        "messages": [{"role": "user", "content": marker.ljust(128, "x")}],
        "model": "trustedrouter/stand-in-chat",
        "stream": True,
    }
    return hashlib.sha256(json.dumps(wire, separators=(",", ":")).encode("ascii")).hexdigest()


@dataclass
class _Recorded:
    case: dispatch.TestBatchDispatch
    args: dict[str, Any]
    marker: storage._Address
    attempts: list[storage._Transaction] = field(default_factory=list)
    duplicate: storage._Address | None = None


@pytest.fixture
def recorded(monkeypatch: pytest.MonkeyPatch) -> _Recorded:
    case = dispatch.TestBatchDispatch()
    case.setUp()
    db = case.fixture.db
    binding = case.job.binding
    permission = case.fixture.api.issue(binding, dispatch._BOOT, 1, 18)
    query = case.query(index=10, claim_generation=7, request_sha256=_wire_digest(10))
    case.dispatch(query)
    marker = DISPATCH_KIND, _dispatch_key(binding.api_key_lookup_hash, query.batch_id, query.index)
    args: dict[str, Any] = dict(
        runs=br.BatchRuns(db, binding.workspace_id, binding.api_key_lookup_hash, lambda _: 100),
        pt=pt, job=case.job, shape=dispatch._MANAGED, record_digest=dispatch._DIGEST,
        index=10, claim_generation=7, permission=permission, expires_at=16,
    )
    state = _Recorded(case, args, marker)

    def read(
        tx: storage._Transaction, sql: str, *, params: dict[str, str], param_types: dict[str, Any],
    ) -> list[tuple[str]]:
        assert sql == "SELECT body FROM tr_entities WHERE kind=@kind AND id=@id"
        assert param_types == {"kind": pt.STRING, "id": pt.STRING}
        if not state.attempts or state.attempts[-1] is not tx:
            state.attempts.append(tx)
        key = params["kind"], params["id"]
        assert key not in tx.reads
        tx.reads.add(key)
        if key == db.unavailable:
            raise OSError("inconclusive read")
        rows = [(tx.before[key],)] if key in tx.before else []
        return rows * 2 if key == state.duplicate else rows

    monkeypatch.setattr(storage._Transaction, "execute_sql", read, raising=False)
    return state


def test_recorded_dispatch_after_renewal_and_closure(recorded: _Recorded) -> None:
    case, args = recorded.case, recorded.args
    marker, attempts = recorded.marker, recorded.attempts
    db, api = case.fixture.db, case.fixture.api
    binding = case.job.binding
    before = db.rows.copy()
    record = history.recorded_dispatch(**args)
    assert db.rows == before
    assert record.index == 10 and record.request_sha256 == _wire_digest(10)
    assert record.record_digest == dispatch._DIGEST and record.claim_generation == 7
    assert record.sequence == 1 and record.boot_id == dispatch._BOOT and record.expires_at == 16
    api.issue(binding, dispatch._BOOT, 2, 19)
    api.halt(binding)
    api.close(case.job, dispatch._MANAGED, record_completion=lambda _: True)
    del db.rows[storage._POLICY], db.rows[storage._permit()]
    before = db.rows.copy()
    assert history.recorded_dispatch(**args) == record
    assert len(attempts) == 2 and all(not tx.writes for tx in attempts)
    expected = {
        storage._ASSIGNMENT, (br._KINDS[br.WorkspaceHistory], br._workspace_run(binding)),
        storage._RUN, storage._slot(dispatch._MANAGED), storage._batch(case.job), marker,
    }
    assert all(tx.reads == expected for tx in attempts)
    assert db.rows == before and len(case.consumed) == 1


def test_recorded_dispatch_rejects_signed_marker_for_wrong_request(recorded: _Recorded) -> None:
    case, args, attempts = recorded.case, recorded.args, recorded.attempts
    # The signed query, index, consumed claim and committed marker all agree.
    # Only regeneration from the approved schedule detects item 10 in slot 9.
    query = case.query(index=9, claim_generation=7, nonce="8" * 32, request_sha256=_wire_digest(10))
    case.dispatch(query)
    assert case.consumed[-1] == query
    before = case.fixture.db.rows.copy()
    with pytest.raises(RunRefused):
        history.recorded_dispatch(**(args | {"index": 9}))
    assert case.fixture.db.rows == before and len(case.consumed) == 2
    assert len(attempts) == 1 and not attempts[0].writes


@pytest.mark.parametrize("change", [
    {"index": True}, {"index": 11}, {"index": -1}, {"record_digest": "4" * 64},
    {"claim_generation": 8}, {"claim_generation": True}, {"expires_at": 17},
    {"permission": None}, {"shape": replace(dispatch._MANAGED, phase="other")},
    {"job": storage._job(suffix="2")}, {"job": storage._job(count=10)},
])
def test_recorded_dispatch_requires_original_terms(
    recorded: _Recorded, change: dict[str, Any],
) -> None:
    case, args, attempts = recorded.case, recorded.args, recorded.attempts
    before = case.fixture.db.rows.copy()
    with pytest.raises(RunRefused):
        history.recorded_dispatch(**(args | change))
    assert case.fixture.db.rows == before and all(not tx.writes for tx in attempts)


@pytest.mark.parametrize("change", [
    {"boot_id": "a" * 32}, {"sequence": 2}, {"issued_at": 9}, {"issued_at": 16},
    {"valid_until": 15}, {"valid_until": 19}, {"binding": replace(storage._BINDING, generation=2)},
])
def test_recorded_dispatch_wrong_original_permission(
    recorded: _Recorded, change: dict[str, Any],
) -> None:
    args, attempts = recorded.args, recorded.attempts
    args["permission"] = replace(args["permission"], **change)
    with pytest.raises(RunRefused):
        history.recorded_dispatch(**args)
    assert all(not tx.writes for tx in attempts)


def test_recorded_dispatch_limits_original_permission_after_renewal(recorded: _Recorded) -> None:
    case, args = recorded.case, recorded.args
    db = case.fixture.db
    # Renewal raises the historical cutoff without lengthening the first grant.
    case.fixture.now = 12
    case.fixture.api.issue(case.job.binding, dispatch._BOOT, 2, 22)
    before = db.rows.copy()
    assert history.recorded_dispatch(**args).sequence == 1
    run = json.loads(before[storage._RUN])["value"]
    longer = replace(args["permission"], valid_until=21)
    assert run["starts_at"] <= longer.issued_at < args["expires_at"] <= longer.valid_until
    assert longer.valid_until <= run["last_permission_end"] <= case.job.binding.work_deadline
    assert longer.valid_until - longer.issued_at == run["permission_seconds"] + 1
    with pytest.raises(RunRefused):
        history.recorded_dispatch(**(args | {"permission": longer}))
    assert db.rows == before and len(recorded.attempts) == 2
    assert all(not tx.writes for tx in recorded.attempts)


@pytest.mark.parametrize("kind", [
    "owner", "workspace", "missing binding", "missing history", "missing run", "missing slot",
    "missing admission", "missing marker", "wrong slot", "swapped pin", "wrong counters",
    "inconsistent closure",
    "duplicate admission field", "duplicate marker field", "wrong version", "incomplete marker",
])
def test_recorded_dispatch_requires_complete_unambiguous_history(
    recorded: _Recorded, kind: str,
) -> None:
    case, args = recorded.case, recorded.args
    marker, attempts = recorded.marker, recorded.attempts
    db = case.fixture.db
    binding = case.job.binding
    slot = storage._slot(dispatch._MANAGED)
    admission = storage._batch(case.job)
    if kind == "owner":
        args["runs"] = br.BatchRuns(db, binding.workspace_id, "9" * 64, lambda _: 100)
    elif kind == "workspace":
        args["runs"] = br.BatchRuns(db, "other", binding.api_key_lookup_hash, lambda _: 100)
    elif kind.startswith("missing "):
        addresses = {
            "binding": storage._ASSIGNMENT,
            "history": (br._KINDS[br.WorkspaceHistory], br._workspace_run(binding)),
            "run": storage._RUN, "slot": slot, "admission": admission, "marker": marker,
        }
        del db.rows[addresses[kind.removeprefix("missing ")]]
    elif kind.startswith("duplicate "):
        key = admission if kind == "duplicate admission field" else marker
        assert '"record_digest":' in db.rows[key]
        db.rows[key] = db.rows[key].replace(
            '"record_digest":', '"record_digest":"' + "9" * 64 + '","record_digest":',
        )
    else:
        key = {
            "wrong slot": slot, "swapped pin": admission, "wrong counters": storage._RUN,
            "inconsistent closure": admission,
        }.get(kind, marker)
        raw = json.loads(db.rows[key])
        if kind == "wrong slot":
            raw["value"]["batch_id"] = "batch_" + "2" * 32
        elif kind == "swapped pin":
            raw["value"]["record_digest"] = "4" * 64
        elif kind == "wrong counters":
            raw["value"]["outstanding_bytes"] -= 1
        elif kind == "inconsistent closure":
            raw["value"]["reservation"]["closed"] = True
        elif kind == "wrong version":
            raw["v"] = True
        else:
            del raw["value"]["sequence"]
        db.rows[key] = json_body(raw)
    before = db.rows.copy()
    with pytest.raises(RunRefused):
        history.recorded_dispatch(**args)
    assert db.rows == before and all(not tx.writes for tx in attempts)


def test_recorded_dispatch_refuses_duplicate_marker_rows(recorded: _Recorded) -> None:
    case, args, attempts = recorded.case, recorded.args, recorded.attempts
    before = case.fixture.db.rows.copy()
    recorded.duplicate = recorded.marker
    with pytest.raises(RunRefused):
        history.recorded_dispatch(**args)
    assert case.fixture.db.rows == before and len(attempts) == 1 and not attempts[0].writes


def test_recorded_dispatch_drops_aborted_evidence_and_propagates_store_failure(
    recorded: _Recorded,
) -> None:
    case, args = recorded.case, recorded.args
    marker, attempts = recorded.marker, recorded.attempts
    db = case.fixture.db
    db.unavailable = marker
    with pytest.raises(OSError):
        history.recorded_dispatch(**args)
    db.unavailable = None
    db.interleave = lambda: db.rows.pop(marker)
    with pytest.raises(RunRefused):
        history.recorded_dispatch(**args)
    assert db.conflicts == 1 and len(attempts) == 3
    assert all(marker in tx.reads and not tx.writes for tx in attempts)
    assert marker not in db.rows and len(case.consumed) == 1
