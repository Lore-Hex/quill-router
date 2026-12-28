"""Durable completion evidence for scheduled work across retries."""

from __future__ import annotations

import json
from dataclasses import asdict, replace

import pytest

from tests import test_storage_batch_runs as cases
from trusted_router.services.batch_runs import RunRefused
from trusted_router.storage_batch_runs import BatchRuns, PinnedAdmission
from trusted_router.storage_codec import json_body

_PIN = "1" * 64
_DECISION = "2" * 64
_EVIDENCE = dict(record_digest=_PIN, admission_generation=17, completion_digest=_DECISION)


def _unexpected(tx):
    pytest.fail("unexpected completion callback")


def _finish(case, callback=_unexpected, **changes):
    # A fresh client can depend only on the persisted admission and receipt.
    api = BatchRuns(case.db, "example", cases._OWNER, lambda tx: case.now)
    return api.close_pinned(
        case.job, cases._MANAGED, record_completion=callback, **(_EVIDENCE | changes),
    )


def _receipt(case):
    return "batch_run_completion", cases._batch(case.job)[1]


@pytest.fixture
def case():
    fixture = cases.TestRunTransactions()
    fixture.setUp()
    fixture.api.reserve_pinned(fixture.job, cases._MANAGED, record_digest=_PIN)
    return fixture


def test_lost_reply_after_halt_replays_only_exact_evidence(case):
    case.api.halt(cases._BINDING)
    case.now = cases._BINDING.work_deadline + 1
    del case.db.rows[cases._POLICY]
    marker = ("fixture_terminal", case.job.batch_id)

    def record(tx):
        tx.writes[marker] = _DECISION
        return True

    case.db.lose_response = True
    with pytest.raises(OSError):
        _finish(case, record)
    after = case.db.rows.copy()
    assert after[marker] == _DECISION
    assert json.loads(after[_receipt(case)]) == {
        "v": 1,
        "value": dict(job=asdict(case.job), shape=asdict(cases._MANAGED), **_EVIDENCE),
    }
    assert case.counters() == (case.job.quantity, 0, 0)
    for changes in (
        {"record_digest": "3" * 64},
        {"admission_generation": 18},
        {"completion_digest": "4" * 64},
    ):
        with pytest.raises(RunRefused):
            _finish(case, **changes)
    replay = _finish(case)
    assert type(replay) is PinnedAdmission and replay.reservation.closed
    assert replay.record_digest == _PIN and case.db.rows == after
    with pytest.raises(RunRefused):
        case.api.recover_pinned(case.job, cases._MANAGED)


@pytest.mark.parametrize("bad", [None, False, True, 0, -1, 1 << 63, 17.0, "17"])
def test_generation_is_a_positive_storage_generation(case, bad):
    with pytest.raises(RunRefused):
        _finish(case, admission_generation=bad)
    _finish(case, lambda tx: True)
    with pytest.raises(RunRefused):
        _finish(case, admission_generation=bad)


@pytest.mark.parametrize("field", ["record_digest", "completion_digest"])
@pytest.mark.parametrize("bad", [None, 1, "0" * 64, "1" * 63, "A" * 64, "g" * 64, "1" * 64 + "\n"])
def test_both_digests_are_canonical(case, field, bad):
    with pytest.raises(RunRefused):
        _finish(case, **{field: bad})


def test_missing_or_different_admission_cannot_stage_completion(case):
    baseline = case.db.rows.copy()
    with pytest.raises(RunRefused):
        _finish(case, record_digest="3" * 64)
    with pytest.raises(RunRefused):
        _finish(case, admission_generation=17, completion_digest="0" * 64)
    assert baseline == case.db.rows
    address = cases._batch(case.job)
    del case.db.rows[address]
    with pytest.raises(RunRefused):
        _finish(case)
    # Version one has the same reservation and shape but lacks the original pin.
    old = json.loads(baseline[address])
    old["v"] = 1
    del old["value"]["record_digest"]
    case.db.rows[address] = json_body(old)
    with pytest.raises(RunRefused):
        _finish(case)
    assert _receipt(case) not in case.db.rows


def test_older_close_does_not_supply_a_receipt(case):
    assert case.close().reservation.closed
    before = case.db.rows.copy()
    with pytest.raises(RunRefused):
        _finish(case)
    assert case.db.rows == before and _receipt(case) not in before


def test_unavailable_or_unexpected_receipt_refuses_before_recording(case):
    before = case.db.rows.copy()
    case.db.unavailable = _receipt(case)
    with pytest.raises(OSError):
        _finish(case)
    case.db.unavailable = None
    assert case.db.rows == before
    _finish(case, lambda tx: True)
    raw = case.db.rows[_receipt(case)]
    case.db.rows = before
    case.db.rows[_receipt(case)] = raw
    with pytest.raises(RunRefused):
        _finish(case)
    assert case.counters() == (case.job.quantity, 1, case.job.body_bytes)


def test_missing_corrupt_or_substituted_receipt_cannot_be_rebuilt(case):
    _finish(case, lambda tx: True)
    address = _receipt(case)
    raw = case.db.rows.pop(address)
    with pytest.raises(RunRefused):
        _finish(case)
    assert address not in case.db.rows
    row = json.loads(raw)
    original = row["value"]
    for changed in (
        None, {}, {**row, "v": True}, {**row, "v": 2}, {**row, "extra": "unknown"},
        {"v": 1, "value": {**original, "unknown": 1}},
        {"v": 1, "value": {**original, "admission_generation": 17.0}},
        {"v": 1, "value": {**original, "job": asdict(replace(case.job, batch_id="batch_" + "8" * 32))}},
        {"v": 1, "value": {**original, "shape": asdict(replace(cases._MANAGED, job="s2"))}},
        *({"v": 1, "value": {k: v for k, v in original.items() if k != field}} for field in original),
    ):
        case.db.rows[address] = json_body(changed)
        before = case.db.rows.copy()
        with pytest.raises(RunRefused):
            _finish(case)
        assert case.db.rows == before


def test_atomic_refusal_and_retry_after_conflict(case):
    marker = ("fixture_terminal", case.job.batch_id)
    before = case.db.rows.copy()

    def refuse(tx):
        tx.writes[marker] = "uncommitted"
        return 1

    with pytest.raises(RunRefused):
        _finish(case, refuse)
    assert case.db.rows == before

    def first(tx):
        tx.writes[marker] = "first"
        return True

    def other(tx):
        tx.writes[marker] = "other"
        return True

    case.db.interleave = lambda: _finish(case, other, admission_generation=18)
    with pytest.raises(RunRefused):
        _finish(case, first)
    assert case.db.conflicts == 1
    assert case.db.rows[marker] == "other"
    assert _finish(case, admission_generation=18).reservation.closed
    assert case.counters() == (case.job.quantity, 0, 0)
