import copy
import datetime as dt
import json

import pytest

from scripts.axiom_growth import partition_e2e as bench
from scripts.axiom_growth import partition_hot_bench as hot
from scripts.axiom_growth import partition_hot_e2e as hot_cloud
from scripts.axiom_growth import partition_soak as soak
from scripts.axiom_growth.partition_bench import LocalObjects

START = soak.date("2026-11-28T19:52:00Z")
IMAGE = "sha256:" + "a" * 64


def evidence(i):
    slot = START + i * soak.STEP
    ex = {
        "metadata": {
            "name": str(i),
            "creationTimestamp": slot.isoformat(),
            "annotations": {"run.googleapis.com/creator": soak.CREATOR},
        },
        "status": {
            "succeededCount": 1,
            "completionTime": (slot + dt.timedelta(minutes=1)).isoformat(),
        },
        "spec": {"template": {"spec": {"containers": [{"image": "example/worker@" + IMAGE}]}}},
    }
    log = {
        "labels": {"run.googleapis.com/execution_name": str(i)},
        "jsonPayload": {
            "event": "growth.partition_shadow_verified",
            "source_generation": str(i + 1),
            "observed_through": slot.isoformat(),
            "component_projections_checked": 4,
            "billing_directory_status": "current",
            "billing_usage_checked": 2,
            "source_lag_seconds": 120,
        },
    }
    return ex, log


@pytest.mark.parametrize(("hours", "slots"), [(12, 145), (72, 865)])
def test_elapsed_time_alone_never_completes_evidence_or_authorizes_promotion(hours, slots):
    ex, logs = map(list, zip(*(evidence(i) for i in range(slots)), strict=True))
    end = START + dt.timedelta(hours=hours, minutes=6)
    full = soak.audit(START, end, IMAGE, ex, logs, hours=hours)
    assert full["component_soak_passed"] and full["verified_slots"] == full["required_slots"] == slots
    assert not full["writer_switch_authorized"]
    assert not soak.audit(START, end - dt.timedelta(seconds=1), IMAGE, ex, logs, hours=hours)[
        "component_soak_passed"
    ]
    assert not soak.audit(START, end, IMAGE, ex[:1] + ex[2:], logs, hours=hours)["component_soak_passed"]
    assert not soak.audit(START, end, IMAGE, ex, logs[:-1], hours=hours)["component_soak_passed"]


@pytest.mark.parametrize(
    "defect",
    ["manual", "wrong_image", "failed", "duplicate", "stale", "billing", "cursor", "generation"],
)
def test_slot_audit_rejects_wrong_or_insufficient_evidence(defect):
    ex1, l1 = evidence(0)
    ex2, l2 = evidence(1)
    logs = [l1, l2]
    if defect == "manual":
        ex2["metadata"]["annotations"]["run.googleapis.com/creator"] = "operator"
    elif defect == "wrong_image":
        ex2["spec"]["template"]["spec"]["containers"][0]["image"] = "previous"
    elif defect == "failed":
        ex2["status"]["failedCount"] = 1
    elif defect == "duplicate":
        logs.append(l2)
    elif defect == "cursor":
        l2["jsonPayload"]["observed_through"] = l1["jsonPayload"]["observed_through"]
    elif defect == "generation":
        l2["jsonPayload"]["source_generation"] = "1"
    elif defect == "billing":
        l2["jsonPayload"]["billing_directory_status"] = "stale"
    else:
        l2["jsonPayload"]["source_lag_seconds"] = 901
    result = soak.audit(START, START + dt.timedelta(minutes=11), IMAGE, [ex1, ex2], logs)
    assert result["verified_slots"] == 1 and len(result["failures"]) == 1


class Dataset:
    def __init__(self, corrupt=False):
        self.rows = {}
        self.corrupt = corrupt

    def write(self, stage, step, start, rows):
        dest = self.rows.setdefault((stage, step), [])
        assert len(dest) == start
        dest.extend(copy.deepcopy(list(rows)))

    def read(self, stage, step, count):
        rows = self.rows[stage, step]
        assert len(rows) == count
        if self.corrupt and stage == "delivered":
            rows[-1]["source"] = "wrong"
        yield from json.loads(json.dumps(rows))


def test_source_to_visible_rows_checks_bodies_and_accumulated_state(tmp_path):
    db = LocalObjects(tmp_path / "qa.db")
    try:
        sink = Dataset()
        for i in range(3):
            result = bench.cycle(db, sink, "test", i, 2, START + i * soak.STEP)
            assert result["source_rows"] == 4 and result["delivered"] == 6
        with pytest.raises(ValueError, match="delivered content"):
            bench.cycle(db, Dataset(corrupt=True), "test", 3, 2, START + 3 * soak.STEP)
    finally:
        db.db.close()


def test_dataset_token_is_scoped_and_revoked_when_load_fails(monkeypatch):
    calls = []

    def api(*args):
        calls.append(args)
        return {"id": "abc", "token": "synthetic"}

    monkeypatch.setattr(bench.admin_api, "api", api)
    with pytest.raises(RuntimeError), bench.qualification_token("test") as token:
        assert token == "synthetic"  # noqa: S105 - fake credential from the stub.
        raise RuntimeError("failed load")
    assert calls[0][2]["datasetCapabilities"] == {
        bench.DATASET: {"query": ["read"], "ingest": ["create"]}
    }
    assert calls[0][2]["orgCapabilities"] == {} and calls[-1] == ("DELETE", "/v2/tokens/abc")


def test_hot_workspace_bisects_to_one_and_preserves_last_commit(tmp_path, monkeypatch):
    monkeypatch.setattr(hot.inc, "MAX_COMPONENT", 9)
    db = LocalObjects(tmp_path / "hot.db")
    try:
        result = hot.run(db, 20, 4)
        assert result["last_committed"] == 9 and result["rejected_new_rows"] == 1
        assert result["unchanged_root"] and "fanout" in result["error"]
    finally:
        db.db.close()


def test_linked_cloud_harness_reads_every_committed_body(tmp_path):
    class Dataset:
        def __init__(self):
            self.stages = {}

        def write(self, stage, step, start, values):
            rows = self.stages.setdefault((stage, step), [])
            assert start == len(rows)
            rows.extend(values)

        def read(self, stage, step, count):
            rows = self.stages[stage, step]
            assert len(rows) == count
            return iter(rows)

    db = LocalObjects(tmp_path / 'linked.db')
    try:
        wire = hot_cloud.Wire(Dataset())
        result = hot.run(db, 20, 4, linked=True, bisect=False, wire=wire)
        assert result['oldest_correction_exact'] == 2 and result['unchanged_replay_outputs'] == 0
        # One signup, twenty usage sources and one correction. Destination also
        # contains a seed journey, five changed journey totals and its correction.
        assert wire.source_count == 22 and wire.delivered == 29
    finally:
        db.db.close()


@pytest.mark.parametrize('mode', ['visible_later', 'missing', 'duplicate', 'outside_page'])
def test_only_missing_synthetic_readback_is_retried(monkeypatch, mode):
    import httpx

    calls = []
    def query(req):
        calls.append(req.method)
        if len(calls) == 1:
            return httpx.Response(200, json=[{'n':2}])
        values = {'visible_later':[0] if len(calls) == 2 else [0,1],
                  'missing':[0], 'duplicate':[0,0], 'outside_page':[0,2]}[mode]
        return httpx.Response(200, json=[{'bench_seq':v,'bench_body':str(v)} for v in values])
    monkeypatch.setattr(bench, 'complete', lambda result: result)
    monkeypatch.setattr(bench.time, 'sleep', lambda _: None)
    with httpx.Client(transport=httpx.MockTransport(query)) as http:
        dataset = bench.IsolatedDataset(http, '1'*32, 'fixture')
        if mode == 'visible_later':
            assert list(dataset.read('delivered', 0, 2)) == [0, 1] and len(calls) == 3
        else:
            with pytest.raises(ValueError, match='missing|extra or duplicate'):
                list(dataset.read('delivered', 0, 2))
            assert len(calls) == (6 if mode == 'missing' else 2)


def test_cold_cohort_correction_and_replay(tmp_path):
    db = LocalObjects(tmp_path / "correct.db")
    try:
        parent = Dataset()
        for i in range(2):
            bench.cycle(db, parent, "raw", i, 2, START + i * soak.STEP)
        result = bench.correct(db, parent, Dataset(), 2)
        assert result["delivered"] == 6 and result["unchanged_replay_outputs"] == 0
    finally:
        db.db.close()


def test_token_expiry_is_not_assumed(monkeypatch):
    credential = {"access_token": "unused", "token_expiry": dt.datetime.now(dt.UTC).isoformat()}
    monkeypatch.setattr(
        bench.subprocess, "check_output", lambda *a, **k: json.dumps({"credential": credential})
    )
    with pytest.raises(RuntimeError, match="lifetime"):
        bench.OperatorToken().refresh(None)
