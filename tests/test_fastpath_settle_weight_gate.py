"""Tests for scripts/fastpath/settle_weight_gate.py and step 5 of docs/runbooks/fastpath-deploy.md."""

from __future__ import annotations

import datetime as dt
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest

from scripts.fastpath import settle_weight_gate as gate

ROOT = Path(__file__).resolve().parents[1]
RUNBOOK = ROOT / "docs" / "runbooks" / "fastpath-deploy.md"
SCRIPT = ROOT / "scripts" / "fastpath" / "settle_weight_gate.py"

START_ISO = "2026-12-22T10:00:00Z"
END_ISO = "2026-12-22T11:00:00Z"
MID_ISO = "2026-12-22T10:30:00Z"
REF_START_ISO = "2026-12-22T08:00:00Z"
REF_END_ISO = "2026-12-22T10:00:00Z"
REF_MID_ISO = "2026-12-22T09:00:00Z"
START_MS = gate.parse_utc_ms(START_ISO)
END_MS = gate.parse_utc_ms(END_ISO)
MINUTE = 60_000
NODES = ("tr-fastpath-19", "tr-fastpath-20")
SETTLE_URL = "https://trustedrouter.com/internal/gateway/settle"

_ID_SEQ = itertools.count(1)


def _next_id(prefix: str = "id") -> str:
    return f"{prefix}-{next(_ID_SEQ)}"


def _ms_to_iso(ms: int) -> str:
    sec, rem = divmod(ms, 1000)
    base = dt.datetime.fromtimestamp(sec, tz=dt.UTC).strftime("%Y-%m-%dT%H:%M:%S")
    return f"{base}.{rem:03d}Z" if rem else f"{base}Z"


def _lb(
    status: int | None = 200,
    latency: str | None = "0.100s",
    details: str | None = "response_sent_by_backend",
    severity: str | None = "INFO",
    preview: bool = False,
    *,
    backend: str | None = gate.EDGE_BACKEND,
    timestamp: str | None = MID_ISO,
    url: str | None = SETTLE_URL,
    insert_id: str | None = "AUTO",
    resource_type: str | None = "http_load_balancer",
) -> dict[str, Any]:
    req: dict[str, Any] = {}
    if status is not None:
        req["status"] = status
    if latency is not None:
        req["latency"] = latency
    if url is not None:
        req["requestUrl"] = url
    payload: dict[str, Any] = {}
    if details is not None:
        payload["statusDetails"] = details
    if preview:
        payload["previewSecurityPolicy"] = {"name": "edge"}
    entry: dict[str, Any] = {"httpRequest": req, "jsonPayload": payload}
    if severity is not None:
        entry["severity"] = severity
    if timestamp is not None:
        entry["timestamp"] = timestamp
    if insert_id == "AUTO":
        entry["insertId"] = _next_id("lb")
    elif insert_id is not None:
        entry["insertId"] = insert_id
    if resource_type is not None or backend is not None:
        res: dict[str, Any] = {}
        if resource_type is not None:
            res["type"] = resource_type
        if backend is not None:
            res["labels"] = {"backend_service_name": backend}
        entry["resource"] = res
    return entry


def _other_lb(
    status: int | None = 200,
    latency: str | None = "0.100s",
    details: str | None = "response_sent_by_backend",
    severity: str | None = "INFO",
    preview: bool = False,
    *,
    timestamp: str | None = MID_ISO,
    url: str | None = SETTLE_URL,
    insert_id: str | None = "AUTO",
) -> dict[str, Any]:
    return _lb(
        status,
        latency,
        details,
        severity,
        preview,
        backend=gate.OTHER_BACKEND,
        timestamp=timestamp,
        url=url,
        insert_id=insert_id,
    )


def _ref_lb(
    status: int | None = 200,
    latency: str | None = "0.100s",
    details: str | None = "response_sent_by_backend",
    severity: str | None = "INFO",
    preview: bool = False,
    *,
    timestamp: str | None = REF_MID_ISO,
    url: str | None = SETTLE_URL,
    insert_id: str | None = "AUTO",
) -> dict[str, Any]:
    return _lb(
        status,
        latency,
        details,
        severity,
        preview,
        backend=gate.OTHER_BACKEND,
        timestamp=timestamp,
        url=url,
        insert_id=insert_id,
    )


def _pass_entry(
    node: str,
    process: str,
    started_ms: int,
    at_ms: int,
    *,
    added: dict[str, int] | None = None,
    status: dict[str, int] | None = None,
    aborted: int = 0,
    passes: int | None = None,
    last: int = 0,
    timestamp: str | None = "AUTO",
    insert_id: str | None = "AUTO",
) -> dict[str, Any]:
    buckets = {k: (added or {}).get(k, 0) for k in gate.ADDED_BUCKETS}
    total_passes = sum(buckets.values()) if passes is None else passes
    status_map = {"200": total_passes} if status is None else status
    totals = {"passes": total_passes, "aborted": aborted, "added": buckets, "status": status_map}
    msg = (
        f"2026/12/22 10:00:00 fastpath edge settle pass total: "
        f"process={process} started_ms={started_ms} last={last} at_ms={at_ms} "
        f"totals={json.dumps(totals, separators=(',', ':'))}"
    )
    entry: dict[str, Any] = {
        "labels": {"compute.googleapis.com/resource_name": node, "unit": "fastpath.service"},
        "jsonPayload": {"MESSAGE": msg},
    }
    if timestamp == "AUTO":
        entry["timestamp"] = _ms_to_iso(at_ms)
    elif timestamp is not None:
        entry["timestamp"] = timestamp
    if insert_id == "AUTO":
        entry["insertId"] = _next_id("jp")
    elif insert_id is not None:
        entry["insertId"] = insert_id
    return entry


def _settle_entry(
    node: str,
    process: str,
    at_ms: int,
    *,
    totals: dict[str, int] | None = None,
    last: int = 0,
    started_ms: int | None = None,
    held_back: dict[str, int] | None = None,
    timestamp: str | None = "AUTO",
    insert_id: str | None = "AUTO",
) -> dict[str, Any]:
    body = {} if totals is None else totals
    start_part = f"started_ms={started_ms} " if started_ms is not None else ""
    hb_part = f" held_back={json.dumps(held_back, separators=(',', ':'))}" if held_back is not None else ""
    msg = (
        f"2026/12/22 10:00:00 fastpath edge settles total: metric=edge_settles "
        f"process={process} {start_part}last={last} at_ms={at_ms} "
        f"totals={json.dumps(body, separators=(',', ':'))}{hb_part}"
    )
    entry: dict[str, Any] = {
        "labels": {"compute.googleapis.com/resource_name": node, "unit": "fastpath.service"},
        "jsonPayload": {"MESSAGE": msg},
    }
    if timestamp == "AUTO":
        entry["timestamp"] = _ms_to_iso(at_ms)
    elif timestamp is not None:
        entry["timestamp"] = timestamp
    if insert_id == "AUTO":
        entry["insertId"] = _next_id("js")
    elif insert_id is not None:
        entry["insertId"] = insert_id
    return entry


def _steady_journal(
    passes_n1: int = 500,
    passes_n2: int = 500,
    arrived_n1: int | None = None,
    arrived_n2: int | None = None,
    *,
    added_n1: dict[str, int] | None = None,
    status_n1: dict[str, int] | None = None,
    aborted_n1: int = 0,
    base_passes: int = 100,
    base_arrived: int = 100,
) -> list[dict[str, Any]]:
    """Build two steady processes covering [START_MS, END_MS) across NODES with
    lines around both wide and narrow boundaries."""
    a1 = passes_n1 if arrived_n1 is None else arrived_n1
    a2 = passes_n2 if arrived_n2 is None else arrived_n2
    started = START_MS - 10 * MINUTE
    wbase = START_MS - 30_000
    nbase = START_MS + 30_000
    nclose = END_MS - 30_000
    wclose = END_MS + 30_000

    n1_added = (
        {"le_5ms": base_passes + passes_n1}
        if added_n1 is None
        else {k: (base_passes if k == "le_5ms" else 0) + added_n1.get(k, 0) for k in gate.ADDED_BUCKETS}
    )
    n1_status = (
        {"200": base_passes + passes_n1}
        if status_n1 is None
        else {k: (base_passes if k == "200" else 0) + v for k, v in status_n1.items()}
    )
    if "200" not in n1_status and base_passes > 0:
        n1_status["200"] = base_passes

    return [
        # p1 on NODES[0]: wide baseline, narrow baseline, narrow close, wide close.
        _pass_entry(NODES[0], "p1", started, wbase, added={"le_5ms": base_passes}),
        _pass_entry(NODES[0], "p1", started, nbase, added={"le_5ms": base_passes}),
        _pass_entry(NODES[0], "p1", started, nclose, added=n1_added, status=n1_status, aborted=aborted_n1),
        _pass_entry(NODES[0], "p1", started, wclose, added=n1_added, status=n1_status, aborted=aborted_n1),
        _settle_entry(NODES[0], "p1", wbase, totals={"arrived": base_arrived, "same": base_arrived}, held_back={}),
        _settle_entry(NODES[0], "p1", nbase, totals={"arrived": base_arrived, "same": base_arrived}, held_back={}),
        _settle_entry(
            NODES[0], "p1", nclose, totals={"arrived": base_arrived + a1, "same": base_arrived + a1}, held_back={}
        ),
        _settle_entry(
            NODES[0], "p1", wclose, totals={"arrived": base_arrived + a1, "same": base_arrived + a1}, held_back={}
        ),
        # p2 on NODES[1]
        _pass_entry(NODES[1], "p2", started, wbase, added={"le_5ms": base_passes}),
        _pass_entry(NODES[1], "p2", started, nbase, added={"le_5ms": base_passes}),
        _pass_entry(NODES[1], "p2", started, nclose, added={"le_5ms": base_passes + passes_n2}),
        _pass_entry(NODES[1], "p2", started, wclose, added={"le_5ms": base_passes + passes_n2}),
        _settle_entry(NODES[1], "p2", wbase, totals={"arrived": base_arrived, "same": base_arrived}),
        _settle_entry(NODES[1], "p2", nbase, totals={"arrived": base_arrived, "same": base_arrived}),
        _settle_entry(NODES[1], "p2", nclose, totals={"arrived": base_arrived + a2, "same": base_arrived + a2}),
        _settle_entry(NODES[1], "p2", wclose, totals={"arrived": base_arrived + a2, "same": base_arrived + a2}),
    ]


def _run_gate(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    *,
    weight: int = 50,
    scope: str = "hour",
    start: str = START_ISO,
    end: str = END_ISO,
    nodes: str = ",".join(NODES),
    edge_lb: list[dict[str, Any]] | None = None,
    other_lb: list[dict[str, Any]] | None = None,
    journal: list[dict[str, Any]] | None = None,
    reference_lb: list[dict[str, Any]] | None = None,
    reference_start: str | None = "AUTO",
    reference_end: str | None = "AUTO",
    extra_args: list[str] | None = None,
) -> tuple[int, dict[str, Any] | None, str]:
    edge_path = tmp_path / "edge_lb.json"
    other_path = tmp_path / "other_lb.json"
    journal_path = tmp_path / "journal.json"
    edge_path.write_text(json.dumps([_lb() for _ in range(100)] if edge_lb is None else edge_lb), encoding="utf-8")
    other_path.write_text(
        json.dumps([_other_lb() for _ in range(100)] if other_lb is None else other_lb), encoding="utf-8"
    )
    journal_path.write_text(json.dumps(_steady_journal() if journal is None else journal), encoding="utf-8")
    argv = [
        "--weight",
        str(weight),
        "--start",
        start,
        "--end",
        end,
        "--scope",
        scope,
        "--nodes",
        nodes,
        "--edge-lb",
        str(edge_path),
        "--other-lb",
        str(other_path),
        "--journal",
        str(journal_path),
    ]
    if reference_lb is not None:
        ref_path = tmp_path / "reference_lb.json"
        ref_path.write_text(json.dumps(reference_lb), encoding="utf-8")
        argv.extend(["--reference-lb", str(ref_path)])
    if reference_start == "AUTO":
        if reference_lb is not None:
            argv.extend(["--reference-start", REF_START_ISO])
    elif reference_start is not None:
        argv.extend(["--reference-start", reference_start])
    if reference_end == "AUTO":
        if reference_lb is not None:
            argv.extend(["--reference-end", REF_END_ISO])
    elif reference_end is not None:
        argv.extend(["--reference-end", reference_end])
    if extra_args:
        argv.extend(extra_args)
    code = gate.main(argv)
    captured = capsys.readouterr()
    if captured.out.strip():
        return code, json.loads(captured.out), captured.err
    return code, None, captured.err


def test_runbook_materiality_step_start_and_coverage_wording() -> None:
    """Rules A, J, K: step 5 states strict 'more than' materiality, settle span
    and caller disconnect rules, front-door reading from weight 50, per-step
    apply start vs timing release, and 60s restart gap justification."""
    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    flat = " ".join(step5.split())

    for required in (
        "added time of more than 25 ms on more than one settle in ten",
        "more than 100 ms on more than one in a hundred",
        "more than 250 ms on more than one in 500",
        "more than a second on more than one",
        "a share of unsuccessful answers (rejections, failures and caller disconnects) more than one point above the direct path's",
        "the same for successes that took a second or more",
        "a shift of more than 50 ms in the typical latency of a quick 200",
        "quick 200s delayed by more than 100 ms past the direct path's typical, on more than one in twenty above the direct path's own share",
        "a change of more than 10 points in the share answered 202",
        "a traffic share outside half to one and a half times the weight at 1 and 5, outside 40 to 60 percent at 50, and more than 1 percent on the direct path at 100",
        "A settle is counted in the span in which it ends.",
        "a caller that disconnects is not by itself the edge's failure",
        "The time before the edge's handler starts, which only the LB sees, is read from weight 50 on, where the edge carries enough traffic both to load it and to read it, while the edge's own added time is read exactly at every weight.",
        "each step's hours, pool, count, and deadlines start at its own apply time (the infra apply's `Apply complete`).",
        "only the first step applied after the timing release starts instead at the first hour that begins after the last node started that release, when that is later",
        "a restart gap after a clean stop (`last=1`) may be at most 60 seconds",
        "a process that serves writes a line every minute, and the requests of one unseen in a gap still reach the LB entries the other gates read.",
    ):
        assert required in flat, required


def test_lb_classification_matches_sampling_contract_across_single_and_split_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every LB field matches the Cloud Logging sampling rule, identically across
    one file or two disjoint window files."""
    sampled = [
        _lb(202, "0.070s"),
        _lb(202, "0.050s"),
        _lb(202, "0.090s"),
        _lb(200, "0.500s"),
        _lb(200, "0.300s"),
        _lb(200, "0.499s"),
        _lb(200, "0.320s"),
        _lb(302, "0.040s"),
    ]
    whole = [
        _lb(200, None),
        _lb(None, "0.020s", "client_disconnected_before_any_response"),
        _lb(None, None, "internal_error"),
        _lb(200, "0.010s", severity="WARNING"),
        _lb(200, "0.015s", preview=True),
        _lb(200, "0.100s", "client_disconnected_after_partial_response"),
        _lb(429, "0.005s"),
        _lb(404, "0.008s"),
        _lb(503, "0.200s"),
        _lb(200, "1.000s"),
    ]
    entries = [e for pair in itertools.zip_longest(whole, sampled[::-1]) for e in pair if e is not None]
    expected = {
        "rows": 18,
        "failed": [{"status": 503, "details": "response_sent_by_backend", "n": 1}],
        "throttled": 1,
        "rejected": 1,
        "cut": 1,
        "slow": 1,
        "untimed": 2,
        "unanswered": [
            {"details": "client_disconnected_before_any_response", "n": 1},
            {"details": "internal_error", "n": 1},
        ],
        "all": 10 * 8 + 10,
        "odd": 1,
        "quick_by_status": {"200": 4, "202": 3, "302": 1},
        "quick_over_500ms": 1,
    }
    code, out, _ = _run_gate(tmp_path, capsys, weight=0, edge_lb=entries, other_lb=[], journal=_steady_journal(0, 0))
    assert code == 4 and out is not None
    assert out["edge_lb"] == expected

    # Split across two files yields the exact same summary as one file.
    part1 = tmp_path / "part1.json"
    part2 = tmp_path / "part2.json"
    other = tmp_path / "other.json"
    journal = tmp_path / "journal.json"
    part1.write_text(json.dumps(entries[:9]), encoding="utf-8")
    part2.write_text(json.dumps(entries[9:]), encoding="utf-8")
    other.write_text("[]", encoding="utf-8")
    journal.write_text(json.dumps(_steady_journal(0, 0)), encoding="utf-8")
    code2 = gate.main([
        "--weight", "0", "--start", START_ISO, "--end", END_ISO, "--scope", "hour",
        "--nodes", ",".join(NODES), "--edge-lb", str(part1), str(part2),
        "--other-lb", str(other), "--journal", str(journal),
    ])
    out2 = json.loads(capsys.readouterr().out)
    assert code2 == 4
    assert out2["edge_lb"] == expected

    # Missing severity defaults to DEFAULT (sampled); missing status with response_sent_by_backend
    # still falls in the sampled class for `all` (counts 10) while staying out of quick_by_status.
    edge_missing = [_lb(200, "0.050s", severity=None), _lb(None, "0.050s", "response_sent_by_backend")]
    summary = gate.summarize_lb(edge_missing)
    assert summary.to_dict()["all"] == 20
    assert summary.to_dict()["quick_by_status"] == {"200": 1}
    assert summary.to_dict()["unanswered"] == [{"details": "response_sent_by_backend", "n": 1}]


def test_file_at_100000_entry_limit_fails_read(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A log file holding 100,000 entries fails the read with exit 2 and no judged output."""
    full_path = tmp_path / "full.json"
    full_path.write_text("[" + ",".join("{}" for _ in range(100_000)) + "]", encoding="utf-8")
    other = tmp_path / "other.json"
    other.write_text("[]", encoding="utf-8")
    journal = tmp_path / "journal.json"
    journal.write_text(json.dumps(_steady_journal(0, 0)), encoding="utf-8")

    code = gate.main([
        "--weight", "0", "--start", START_ISO, "--end", END_ISO, "--scope", "hour",
        "--nodes", ",".join(NODES), "--edge-lb", str(full_path),
        "--other-lb", str(other), "--journal", str(journal),
    ])
    captured = capsys.readouterr()
    assert code == 2
    assert captured.out == ""
    assert "100000" in captured.err

    # Two files under the limit with distinct entries are accepted.
    p1 = tmp_path / "h1.json"
    p2 = tmp_path / "h2.json"
    p1.write_text(json.dumps([_lb(200, "0.050s"), _lb(200, "0.050s")]), encoding="utf-8")
    p2.write_text(json.dumps([_lb(200, "0.050s"), _lb(200, "0.050s")]), encoding="utf-8")
    code_ok = gate.main([
        "--weight", "0", "--start", START_ISO, "--end", END_ISO, "--scope", "hour",
        "--nodes", ",".join(NODES), "--edge-lb", str(p1), str(p2),
        "--other-lb", str(other), "--journal", str(journal),
    ])
    out_ok = json.loads(capsys.readouterr().out)
    assert code_ok == 0
    assert out_ok["edge_lb"]["rows"] == 4


def test_cli_and_input_file_read_failures_exit_2(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Bad timestamps, inverted spans, invalid nodes, reference mismatches, and malformed
    JSON files all refuse the read with exit 2 and nothing printed to stdout."""
    for kwargs in (
        {"start": "2026-12-22T10:00:00"},
        {"start": "2026-12-22T10:00:00+02:00"},
        {"end": START_ISO},
        {"nodes": ""},
        {"nodes": "tr-fastpath-19,tr-fastpath-19"},
        {"nodes": "tr-fastpath-19,"},
        {"weight": 100, "reference_lb": None, "reference_start": None, "reference_end": None},
        {"weight": 100, "reference_lb": [_ref_lb()], "reference_start": None, "reference_end": REF_END_ISO},
        {"weight": 100, "reference_lb": [_ref_lb()], "reference_start": REF_START_ISO, "reference_end": None},
        {"weight": 100, "reference_lb": [_ref_lb()], "reference_start": REF_END_ISO, "reference_end": REF_START_ISO},
        {"weight": 50, "reference_lb": [_ref_lb()]},
        {"weight": 50, "reference_lb": None, "reference_start": REF_START_ISO, "reference_end": REF_END_ISO},
    ):
        code, out, err = _run_gate(tmp_path, capsys, **kwargs)  # type: ignore[arg-type]
        assert code == 2, (kwargs, out, err)
        assert out is None, kwargs

    other = tmp_path / "other.json"
    other.write_text("[]", encoding="utf-8")
    journal = tmp_path / "journal.json"
    journal.write_text(json.dumps(_steady_journal(0, 0)), encoding="utf-8")
    base_entry = _lb(200, "0.100s")
    for idx, body in enumerate((
        "",
        "{}",
        "[1]",
        '[{"a":1,"a":2}]',
        json.dumps([{**base_entry, "httpRequest": {**base_entry["httpRequest"], "latency": "bad"}}]),
        json.dumps([{**base_entry, "httpRequest": {**base_entry["httpRequest"], "status": True}}]),
        json.dumps([{**base_entry, "httpRequest": {**base_entry["httpRequest"], "status": -1}}]),
        json.dumps([{**base_entry, "httpRequest": "not-an-object"}]),
        json.dumps([{**base_entry, "jsonPayload": "not-an-object"}]),
        json.dumps([{**base_entry, "severity": 123}]),
        json.dumps([{**base_entry, "jsonPayload": {"statusDetails": 123}}]),
    )):
        bad = tmp_path / f"bad_{idx}.json"
        bad.write_text(body, encoding="utf-8")
        code = gate.main([
            "--weight", "0", "--start", START_ISO, "--end", END_ISO, "--scope", "hour",
            "--nodes", ",".join(NODES), "--edge-lb", str(bad),
            "--other-lb", str(other), "--journal", str(journal),
        ])
        cap = capsys.readouterr()
        assert code == 2 and cap.out == "", (idx, body, cap.out, cap.err)


def test_input_identity_lb_and_journal_refusals(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Rule I (finding 9): refuse wrong backend, wrong path, out-of-span timestamps,
    duplicate insertIds within or across files, out-of-range journal entries, and
    journal entries from nodes outside --nodes."""
    # Finding 9: supplying the same 50-entry direct window twice is refused.
    edge_file = tmp_path / "edge.json"
    other_file = tmp_path / "other.json"
    journal_file = tmp_path / "journal.json"
    edge_file.write_text(json.dumps([_lb() for _ in range(100)]), encoding="utf-8")
    other_file.write_text(json.dumps([_other_lb() for _ in range(50)]), encoding="utf-8")
    journal_file.write_text(json.dumps(_steady_journal(500, 500)), encoding="utf-8")
    code_dup_file = gate.main([
        "--weight", "50", "--start", START_ISO, "--end", END_ISO, "--scope", "hour",
        "--nodes", ",".join(NODES),
        "--edge-lb", str(edge_file),
        "--other-lb", str(other_file), str(other_file),
        "--journal", str(journal_file),
    ])
    cap = capsys.readouterr()
    assert code_dup_file == 2 and cap.out == "" and "duplicate" in cap.err

    # Duplicate insertId within one file and across edge/other files.
    dup_id = _next_id("dup")
    for label, overrides in (
        ("dup_in_edge", {"edge_lb": [_lb(insert_id=dup_id), _lb(insert_id=dup_id)]}),
        ("dup_across_edge_other", {"edge_lb": [_lb(insert_id=dup_id)], "other_lb": [_other_lb(insert_id=dup_id)]}),
        ("missing_lb_insert_id", {"edge_lb": [_lb(insert_id=None)]}),
        ("empty_lb_insert_id", {"edge_lb": [_lb(insert_id="")]}),
        ("wrong_edge_backend", {"edge_lb": [_lb(backend=gate.OTHER_BACKEND)]}),
        ("wrong_other_backend", {"other_lb": [_lb(backend=gate.EDGE_BACKEND)]}),
        ("missing_resource_type", {"edge_lb": [_lb(resource_type="gce_instance")]}),
        ("wrong_path_authorize", {"edge_lb": [_lb(url="https://trustedrouter.com/internal/gateway/authorize")]}),
        ("wrong_path_v1_settle", {"edge_lb": [_lb(url="https://trustedrouter.com/v1/internal/gateway/settle")]}),
        ("wrong_path_trailing_slash", {"edge_lb": [_lb(url="https://trustedrouter.com/internal/gateway/settle/")]}),
        ("missing_url", {"edge_lb": [_lb(url=None)]}),
        ("lb_ts_before_start", {"edge_lb": [_lb(timestamp="2026-12-22T09:59:59.999999999Z")]}),
        ("lb_ts_at_end", {"edge_lb": [_lb(timestamp=END_ISO)]}),
        ("lb_ts_missing", {"edge_lb": [_lb(timestamp=None)]}),
        ("other_ts_before_start", {"other_lb": [_other_lb(timestamp="2026-12-22T09:59:59.999Z")]}),
        ("other_ts_at_end", {"other_lb": [_other_lb(timestamp=END_ISO)]}),
    ):
        code, out, _ = _run_gate(tmp_path, capsys, weight=0, journal=_steady_journal(0, 0), **overrides)
        assert code == 2 and out is None, label

    # Exact LB span boundaries [S, E) and query string on settle route succeed.
    code_ok, out_ok, _ = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        edge_lb=[
            _lb(timestamp=START_ISO, url=f"{SETTLE_URL}?foo=1"),
            _lb(timestamp="2026-12-22T10:59:59.999999999Z"),
        ],
        other_lb=[_other_lb(timestamp=START_ISO), _other_lb(timestamp="2026-12-22T10:59:59.999999999Z")],
        journal=_steady_journal(0, 0),
    )
    assert code_ok == 0 and out_ok is not None

    # Reference LB span, backend, and duplicate insertId checks at weight 100.
    ref_ok_edge = [_lb() for _ in range(100)]
    ref_ok_base = [_ref_lb(timestamp=REF_START_ISO)] + [
        _ref_lb(timestamp="2026-12-22T09:59:59.999999999Z") for _ in range(99)
    ]
    code_r_ok, out_r_ok, _ = _run_gate(
        tmp_path,
        capsys,
        weight=100,
        edge_lb=ref_ok_edge,
        other_lb=[],
        reference_lb=ref_ok_base,
        journal=_steady_journal(1000, 1000),
    )
    assert code_r_ok == 0 and out_r_ok is not None
    assert out_r_ok["reference_start"] == REF_START_ISO and out_r_ok["reference_end"] == REF_END_ISO

    shared_id = _next_id("refdup")
    for label, ref_entries, other_entries in (
        ("ref_before_start", [_ref_lb(timestamp="2026-12-22T07:59:59.999999999Z")], []),
        ("ref_at_end", [_ref_lb(timestamp=REF_END_ISO)], []),
        ("ref_wrong_backend", [_lb(backend=gate.EDGE_BACKEND, timestamp=REF_MID_ISO)], []),
        ("ref_dup_with_other", [_ref_lb(insert_id=shared_id)], [_other_lb(insert_id=shared_id)]),
    ):
        code_r, out_r, _ = _run_gate(
            tmp_path,
            capsys,
            weight=100,
            edge_lb=ref_ok_edge,
            other_lb=other_entries,
            reference_lb=ref_entries,
            journal=_steady_journal(1000, 1000),
        )
        assert code_r == 2 and out_r is None, label

    # Journal timestamp boundaries [S - 5m, E + 3m], duplicate insertId, and unknown node.
    base_j = _steady_journal(0, 0)
    # Exact boundaries S - 5m and E + 3m succeed.
    j_edge_ok = list(base_j)
    j_edge_ok[0] = {**j_edge_ok[0], "timestamp": "2026-12-22T09:55:00Z"}
    j_edge_ok[3] = {**j_edge_ok[3], "timestamp": "2026-12-22T11:03:00Z"}
    code_j_ok, _, _ = _run_gate(tmp_path, capsys, weight=0, edge_lb=[], other_lb=[], journal=j_edge_ok)
    assert code_j_ok == 0

    j_before = list(base_j)
    j_before[0] = {**j_before[0], "timestamp": "2026-12-22T09:54:59.999999999Z"}
    j_after = list(base_j)
    j_after[3] = {**j_after[3], "timestamp": "2026-12-22T11:03:00.000000001Z"}
    j_no_ts = list(base_j)
    j_no_ts[0] = {k: v for k, v in j_no_ts[0].items() if k != "timestamp"}
    j_no_id = list(base_j)
    j_no_id[0] = {k: v for k, v in j_no_id[0].items() if k != "insertId"}
    j_dup = [*base_j, dict(base_j[0])]
    p99_started = START_MS - 10 * MINUTE
    j_extra_node = [
        *base_j,
        _pass_entry("tr-fastpath-99", "p99", p99_started, START_MS - 30_000, added={"le_5ms": 1}),
        _pass_entry("tr-fastpath-99", "p99", p99_started, START_MS + 30_000, added={"le_5ms": 1}),
        _pass_entry("tr-fastpath-99", "p99", p99_started, END_MS - 30_000, added={"le_5ms": 2}),
        _pass_entry("tr-fastpath-99", "p99", p99_started, END_MS + 30_000, added={"le_5ms": 2}),
        _settle_entry("tr-fastpath-99", "p99", START_MS - 30_000, totals={"arrived": 1, "same": 1}),
        _settle_entry("tr-fastpath-99", "p99", START_MS + 30_000, totals={"arrived": 1, "same": 1}),
        _settle_entry("tr-fastpath-99", "p99", END_MS - 30_000, totals={"arrived": 2, "same": 2}),
        _settle_entry("tr-fastpath-99", "p99", END_MS + 30_000, totals={"arrived": 2, "same": 2}),
    ]
    for label, bad_j in (
        ("journal_before_s_minus_5m", j_before),
        ("journal_after_e_plus_3m", j_after),
        ("journal_missing_ts", j_no_ts),
        ("journal_missing_insert_id", j_no_id),
        ("journal_duplicate_insert_id", j_dup),
        ("journal_unknown_node", j_extra_node),
    ):
        code_j, out_j, _ = _run_gate(tmp_path, capsys, weight=0, edge_lb=[], other_lb=[], journal=bad_j)
        assert code_j == 2 and out_j is None, label

    # Duplicate journal insertId across two --journal files is also refused.
    j1 = tmp_path / "j1.json"
    j2 = tmp_path / "j2.json"
    j1.write_text(json.dumps(base_j), encoding="utf-8")
    j2.write_text(json.dumps([base_j[0]]), encoding="utf-8")
    empty_lb = tmp_path / "empty.json"
    empty_lb.write_text("[]", encoding="utf-8")
    code_jdup2 = gate.main([
        "--weight", "0", "--start", START_ISO, "--end", END_ISO, "--scope", "hour",
        "--nodes", ",".join(NODES), "--edge-lb", str(empty_lb),
        "--other-lb", str(empty_lb), "--journal", str(j1), str(j2),
    ])
    cap_j = capsys.readouterr()
    assert code_jdup2 == 2 and cap_j.out == ""


def _replace_pass_close(
    journal: list[dict[str, Any]],
    *,
    raw_totals: str | None = None,
    raw_message: str | None = None,
    entry: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Replace only p1's wide close pass-total entry (index 3) inside an otherwise valid journal."""
    out = list(journal)
    if entry is not None:
        out[3] = entry
        return out
    started = START_MS - 10 * MINUTE
    close_at = END_MS + 30_000
    msg = (
        raw_message
        if raw_message is not None
        else f"2026/12/22 11:00:30 fastpath edge settle pass total: process=p1 started_ms={started} last=0 at_ms={close_at} totals={raw_totals}"
    )
    out[3] = {
        "insertId": _next_id("jp"),
        "timestamp": _ms_to_iso(close_at),
        "labels": {"compute.googleapis.com/resource_name": NODES[0], "unit": "fastpath.service"},
        "jsonPayload": {"MESSAGE": msg},
    }
    return out


@pytest.mark.parametrize(
    "case,mutate",
    [
        ("unparseable_line", lambda j: _replace_pass_close(j, raw_message="fastpath edge settle pass total: process=p1 bad")),
        (
            "missing_started_ms",
            lambda j: _replace_pass_close(
                j,
                raw_message=(
                    f"fastpath edge settle pass total: process=p1 last=0 at_ms={END_MS + 30_000} "
                    'totals={"passes":1,"aborted":0,"added":{"le_5ms":1,"le_10ms":0,"le_25ms":0,'
                    '"le_50ms":0,"le_100ms":0,"le_250ms":0,"le_1s":0,"gt_1s":0},"status":{"200":1}}'
                ),
            ),
        ),
        (
            "missing_node_label",
            lambda j: _replace_pass_close(
                j,
                entry={
                    "insertId": _next_id("jp"),
                    "timestamp": _ms_to_iso(END_MS + 30_000),
                    "labels": {},
                    "jsonPayload": j[3]["jsonPayload"],
                },
            ),
        ),
        (
            "missing_aborted_member",
            lambda j: _replace_pass_close(
                j,
                raw_totals='{"passes":1,"added":{"le_5ms":1,"le_10ms":0,"le_25ms":0,"le_50ms":0,"le_100ms":0,"le_250ms":0,"le_1s":0,"gt_1s":0},"status":{"200":1}}',
            ),
        ),
        (
            "extra_member",
            lambda j: _replace_pass_close(
                j,
                raw_totals='{"passes":1,"aborted":0,"extra":0,"added":{"le_5ms":1,"le_10ms":0,"le_25ms":0,"le_50ms":0,"le_100ms":0,"le_250ms":0,"le_1s":0,"gt_1s":0},"status":{"200":1}}',
            ),
        ),
        (
            "missing_bucket",
            lambda j: _replace_pass_close(
                j,
                raw_totals='{"passes":1,"aborted":0,"added":{"le_5ms":1,"le_10ms":0,"le_25ms":0,"le_50ms":0,"le_100ms":0,"le_250ms":0,"le_1s":0},"status":{"200":1}}',
            ),
        ),
        (
            "extra_bucket",
            lambda j: _replace_pass_close(
                j,
                raw_totals='{"passes":1,"aborted":0,"added":{"le_5ms":1,"le_10ms":0,"le_25ms":0,"le_50ms":0,"le_100ms":0,"le_250ms":0,"le_1s":0,"gt_1s":0,"gt_2s":0},"status":{"200":1}}',
            ),
        ),
        (
            "negative_count",
            lambda j: _replace_pass_close(
                j,
                raw_totals='{"passes":1,"aborted":0,"added":{"le_5ms":2,"le_10ms":-1,"le_25ms":0,"le_50ms":0,"le_100ms":0,"le_250ms":0,"le_1s":0,"gt_1s":0},"status":{"200":1}}',
            ),
        ),
        (
            "float_count",
            lambda j: _replace_pass_close(
                j,
                raw_totals='{"passes":1.0,"aborted":0,"added":{"le_5ms":1,"le_10ms":0,"le_25ms":0,"le_50ms":0,"le_100ms":0,"le_250ms":0,"le_1s":0,"gt_1s":0},"status":{"200":1}}',
            ),
        ),
        (
            "bool_count",
            lambda j: _replace_pass_close(
                j,
                raw_totals='{"passes":true,"aborted":0,"added":{"le_5ms":1,"le_10ms":0,"le_25ms":0,"le_50ms":0,"le_100ms":0,"le_250ms":0,"le_1s":0,"gt_1s":0},"status":{"200":1}}',
            ),
        ),
        (
            "string_count",
            lambda j: _replace_pass_close(
                j,
                raw_totals='{"passes":"1","aborted":0,"added":{"le_5ms":1,"le_10ms":0,"le_25ms":0,"le_50ms":0,"le_100ms":0,"le_250ms":0,"le_1s":0,"gt_1s":0},"status":{"200":1}}',
            ),
        ),
        (
            "added_sum_mismatch",
            lambda j: _replace_pass_close(
                j,
                entry=_pass_entry(NODES[0], "p1", START_MS - 10 * MINUTE, END_MS + 30_000, added={"le_5ms": 1}, status={"200": 2}, passes=2),
            ),
        ),
        (
            "status_sum_mismatch",
            lambda j: _replace_pass_close(
                j,
                entry=_pass_entry(NODES[0], "p1", START_MS - 10 * MINUTE, END_MS + 30_000, added={"le_5ms": 2}, status={"200": 1}, passes=2),
            ),
        ),
        (
            "aborted_exceeds_passes",
            lambda j: _replace_pass_close(
                j,
                entry=_pass_entry(NODES[0], "p1", START_MS - 10 * MINUTE, END_MS + 30_000, added={"le_5ms": 1}, status={"200": 1}, aborted=2),
            ),
        ),
        (
            "status_key_two_digits",
            lambda j: _replace_pass_close(
                j,
                entry=_pass_entry(NODES[0], "p1", START_MS - 10 * MINUTE, END_MS + 30_000, added={"le_5ms": 1}, status={"20": 1}),
            ),
        ),
        (
            "status_key_four_digits",
            lambda j: _replace_pass_close(
                j,
                entry=_pass_entry(NODES[0], "p1", START_MS - 10 * MINUTE, END_MS + 30_000, added={"le_5ms": 1}, status={"2000": 1}),
            ),
        ),
        (
            "status_key_upper_none",
            lambda j: _replace_pass_close(
                j,
                entry=_pass_entry(NODES[0], "p1", START_MS - 10 * MINUTE, END_MS + 30_000, added={"le_5ms": 1}, status={"NONE": 1}),
            ),
        ),
        (
            "status_key_word",
            lambda j: _replace_pass_close(
                j,
                entry=_pass_entry(NODES[0], "p1", START_MS - 10 * MINUTE, END_MS + 30_000, added={"le_5ms": 1}, status={"ok": 1}),
            ),
        ),
        (
            "duplicate_key_in_totals",
            lambda j: _replace_pass_close(
                j,
                raw_totals='{"passes":1,"aborted":0,"added":{"le_5ms":1,"le_10ms":0,"le_25ms":0,"le_50ms":0,"le_100ms":0,"le_250ms":0,"le_1s":0,"gt_1s":0},"status":{"200":1,"200":0}}',
            ),
        ),
        (
            "at_ms_before_started_ms",
            lambda j: j
            + [
                _pass_entry(NODES[0], "p_pre", END_MS + 60_000, END_MS + 30_000, added={}, status={}),
                _settle_entry(NODES[0], "p_pre", END_MS + 30_000, totals={}),
            ],
        ),
        (
            "settle_ended_exceeds_arrived",
            lambda j: j[:7]
            + [_settle_entry(NODES[0], "p1", END_MS + 30_000, totals={"arrived": 1, "same": 2})]
            + j[8:],
        ),
    ],
)
def test_journal_line_schema_read_failures(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], case: str, mutate: Any
) -> None:
    """Every malformed pass-total or settle-total line inside an otherwise passing journal
    fails the read with exit 2."""
    valid_journal = _steady_journal(1, 1, base_passes=0, base_arrived=0)
    code_ok, _, _ = _run_gate(tmp_path, capsys, weight=0, edge_lb=[], other_lb=[], journal=valid_journal)
    assert code_ok == 0
    bad_journal = mutate(valid_journal)
    code, out, _ = _run_gate(tmp_path, capsys, weight=0, edge_lb=[], other_lb=[], journal=bad_journal)
    assert code == 2 and out is None, case


def test_journal_per_process_monotonicity_and_consistency_failures(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Decreasing buckets, decreasing status/aborted/arrived, changing started_ms,
    changing node, duplicate last=1, or a line after last=1 all exit 2."""
    started = START_MS - 10 * MINUTE
    p2 = _steady_journal()[8:]

    def check_fail(p1_entries: list[dict[str, Any]], label: str) -> None:
        code, out, _ = _run_gate(tmp_path, capsys, journal=p1_entries + p2)
        assert code == 2 and out is None, label

    def p1_series(p_at: list[dict[str, Any]], s_at: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [*p_at, *s_at]

    base_s = [
        _settle_entry(NODES[0], "p1", START_MS - 30_000, totals={"arrived": 110, "same": 110}),
        _settle_entry(NODES[0], "p1", START_MS + 30_000, totals={"arrived": 110, "same": 110}),
        _settle_entry(NODES[0], "p1", END_MS - 30_000, totals={"arrived": 200, "same": 200}),
        _settle_entry(NODES[0], "p1", END_MS + 30_000, totals={"arrived": 200, "same": 200}),
    ]

    check_fail(
        p1_series(
            [
                _pass_entry(NODES[0], "p1", started, START_MS - 30_000, added={"le_5ms": 10, "le_250ms": 100}),
                _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={"le_5ms": 10, "le_250ms": 100}),
                _pass_entry(NODES[0], "p1", started, END_MS - 30_000, added={"le_5ms": 200, "le_250ms": 0}),
                _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 200, "le_250ms": 0}),
            ],
            base_s,
        ),
        "bucket_decreased_with_rising_passes",
    )
    check_fail(
        p1_series(
            [
                _pass_entry(NODES[0], "p1", started, START_MS - 30_000, added={"le_5ms": 20}, status={"200": 10, "202": 10}),
                _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={"le_5ms": 20}, status={"200": 10, "202": 10}),
                _pass_entry(NODES[0], "p1", started, END_MS - 30_000, added={"le_5ms": 30}, status={"200": 25, "202": 5}),
                _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 30}, status={"200": 25, "202": 5}),
            ],
            base_s,
        ),
        "status_decreased",
    )
    check_fail(
        p1_series(
            [
                _pass_entry(NODES[0], "p1", started, START_MS - 30_000, added={"le_5ms": 20}, aborted=5),
                _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={"le_5ms": 20}, aborted=5),
                _pass_entry(NODES[0], "p1", started, END_MS - 30_000, added={"le_5ms": 30}, aborted=4),
                _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 30}, aborted=4),
            ],
            base_s,
        ),
        "aborted_decreased",
    )
    check_fail(
        p1_series(
            [
                _pass_entry(NODES[0], "p1", started, START_MS - 30_000, added={"le_5ms": 20}),
                _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={"le_5ms": 20}),
                _pass_entry(NODES[0], "p1", started, END_MS - 30_000, added={"le_5ms": 30}),
                _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 30}),
            ],
            [
                _settle_entry(NODES[0], "p1", START_MS + 30_000, totals={"arrived": 20, "same": 20}),
                _settle_entry(NODES[0], "p1", END_MS - 30_000, totals={"arrived": 19, "same": 19}),
            ],
        ),
        "arrived_decreased",
    )
    check_fail(
        p1_series(
            [
                _pass_entry(NODES[0], "p1", started, START_MS - 30_000, added={"le_5ms": 20}),
                _pass_entry(NODES[0], "p1", started + 1, END_MS + 30_000, added={"le_5ms": 30}),
            ],
            base_s,
        ),
        "started_ms_changed",
    )
    check_fail(
        p1_series(
            [
                _pass_entry(NODES[0], "p1", started, START_MS - 30_000, added={"le_5ms": 20}),
                _pass_entry(NODES[1], "p1", started, END_MS + 30_000, added={"le_5ms": 30}),
            ],
            base_s,
        ),
        "two_nodes",
    )
    check_fail(
        p1_series(
            [
                _pass_entry(NODES[0], "p1", started, START_MS - 30_000, added={"le_5ms": 20}),
                _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 30}, last=1),
                _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 30}, last=1),
            ],
            base_s,
        ),
        "duplicate_last_1",
    )
    check_fail(
        p1_series(
            [
                _pass_entry(NODES[0], "p1", started, START_MS - 30_000, added={"le_5ms": 20}),
                _pass_entry(NODES[0], "p1", started, START_MS + 20 * MINUTE, added={"le_5ms": 25}, last=1),
                _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 30}, last=0),
            ],
            base_s,
        ),
        "line_after_last_1",
    )
    check_fail(
        p1_series(
            [
                _pass_entry(NODES[0], "p1", started, START_MS - 30_000, added={"le_5ms": 20}, status={"200": 15, "202": 5}),
                _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={"le_5ms": 20}, status={"200": 15, "202": 5}),
                _pass_entry(NODES[0], "p1", started, END_MS - 30_000, added={"le_5ms": 25}, status={"200": 25}),
                _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 25}, status={"200": 25}),
            ],
            base_s,
        ),
        "status_key_dropped",
    )
    check_fail(
        p1_series(
            [
                _pass_entry(NODES[0], "p1", started, START_MS - 30_000, added={"le_5ms": 20}),
                _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={"le_5ms": 20}),
                _pass_entry(NODES[0], "p1", started, END_MS - 30_000, added={"le_5ms": 30}),
                _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 30}),
            ],
            [
                _settle_entry(NODES[1], "p1", START_MS + 30_000, totals={"arrived": 20, "same": 20}),
                _settle_entry(NODES[1], "p1", END_MS - 30_000, totals={"arrived": 30, "same": 30}),
            ],
        ),
        "node_mismatch_pass_vs_settle",
    )
    check_fail(
        p1_series(
            [
                _pass_entry(NODES[0], "p1", started, START_MS - 30_000, added={"le_5ms": 20}),
                _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={"le_5ms": 20}),
                _pass_entry(NODES[0], "p1", started, END_MS - 30_000, added={"le_5ms": 30}),
                _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 30}),
            ],
            [
                _settle_entry(NODES[0], "p1", START_MS + 30_000, totals={"arrived": 20}, started_ms=started + 1),
                _settle_entry(NODES[0], "p1", END_MS - 30_000, totals={"arrived": 30}, started_ms=started + 1),
            ],
        ),
        "started_ms_mismatch_pass_vs_settle",
    )
    # Status key "none" parses as a valid pass-total status key and passes hard when explained by a caller disconnect.
    code_none, out_none, _ = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        edge_lb=[_lb(None, "0.050s", "client_disconnected_before_any_response")],
        other_lb=[],
        journal=_steady_journal(1, 0, status_n1={"none": 1}),
    )
    assert code_none == 0 and out_none is not None and out_none["totals"]["status"] == {"none": 1}


def test_counter_history_delta_and_final_settle_totals(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Rule L (finding 12): aborted rise and each status rise cannot exceed passes rise
    between consecutive lines, and a last=1 settle line must account for every arrival."""
    started = START_MS - 10 * MINUTE
    p2 = _steady_journal()[8:]
    base_s = [
        _settle_entry(NODES[0], "p1", START_MS - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "p1", START_MS + 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "p1", END_MS - 30_000, totals={"arrived": 101, "same": 101}),
        _settle_entry(NODES[0], "p1", END_MS + 30_000, totals={"arrived": 101, "same": 101}),
    ]

    # Finding 12: 100 passes / 0 aborts -> 101 passes / 5 aborts (aborted rose by 5 > passes rise 1).
    bad_aborted = [
        _pass_entry(NODES[0], "p1", started, START_MS - 30_000, added={"le_5ms": 100}, aborted=0),
        _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={"le_5ms": 100}, aborted=0),
        _pass_entry(NODES[0], "p1", started, END_MS - 30_000, added={"le_5ms": 101}, aborted=5),
        _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 101}, aborted=5),
        *base_s,
    ]
    code_bad, out_bad, _ = _run_gate(tmp_path, capsys, weight=0, edge_lb=[], other_lb=[], journal=bad_aborted + p2)
    assert code_bad == 2 and out_bad is None

    # Exact boundary: +1 pass with +2 aborts fails, +1 pass with +1 abort succeeds (when explained on LB).
    bad_aborted_2 = [
        _pass_entry(NODES[0], "p1", started, START_MS - 30_000, added={"le_5ms": 100}, aborted=0),
        _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={"le_5ms": 100}, aborted=0),
        _pass_entry(NODES[0], "p1", started, END_MS - 30_000, added={"le_5ms": 101}, aborted=2),
        _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 101}, aborted=2),
        *base_s,
    ]
    code_bad2, out_bad2, _ = _run_gate(tmp_path, capsys, weight=0, edge_lb=[], other_lb=[], journal=bad_aborted_2 + p2)
    assert code_bad2 == 2 and out_bad2 is None

    ok_aborted_1 = [
        _pass_entry(NODES[0], "p1", started, START_MS - 30_000, added={"le_5ms": 100}, aborted=0),
        _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={"le_5ms": 100}, aborted=0),
        _pass_entry(NODES[0], "p1", started, END_MS - 30_000, added={"le_5ms": 101}, aborted=1),
        _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 101}, aborted=1),
        *base_s,
    ]
    code_ok1, out_ok1, _ = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        edge_lb=[_lb(200, "0.100s", "client_disconnected_after_partial_response")],
        other_lb=[],
        journal=ok_aborted_1 + p2,
    )
    assert code_ok1 == 0 and out_ok1 is not None

    # Status rise exceeding passes rise between consecutive lines is refused.
    empty_added = {b: 0 for b in gate.ADDED_BUCKETS}
    prev_ln = gate.PassLine(NODES[0], "p1", started, False, START_MS, 100, 0, {**empty_added, "le_5ms": 100}, {"200": 100})
    cur_bad_status = gate.PassLine(
        NODES[0], "p1", started, False, START_MS + MINUTE, 101, 0, {**empty_added, "le_5ms": 101}, {"200": 102}
    )
    with pytest.raises(gate.Refused, match=r"status\.200 rose"):
        gate._validate_pass_series("p1", [prev_ln, cur_bad_status])

    # Finding 12: a last=1 settle line with 500 arrivals and only 400 ends is refused.
    t_mid = START_MS + 30 * MINUTE

    def stop_restart_journal(final_totals: dict[str, int], *, last_flag: int = 1) -> list[dict[str, Any]]:
        if last_flag == 1:
            return [
                _pass_entry(NODES[0], "a", started, START_MS - 30_000, added={"le_5ms": 100}),
                _pass_entry(NODES[0], "a", started, START_MS + 30_000, added={"le_5ms": 100}),
                _pass_entry(NODES[0], "a", started, t_mid, added={"le_5ms": 500}, last=1),
                _settle_entry(NODES[0], "a", START_MS - 30_000, totals={"arrived": 100, "same": 100}),
                _settle_entry(NODES[0], "a", START_MS + 30_000, totals={"arrived": 100, "same": 100}),
                _settle_entry(NODES[0], "a", t_mid, totals=final_totals, last=1),
                _pass_entry(NODES[0], "b", t_mid, END_MS - 30_000, added={"le_5ms": 100}),
                _pass_entry(NODES[0], "b", t_mid, END_MS + 30_000, added={"le_5ms": 100}),
                _settle_entry(NODES[0], "b", END_MS - 30_000, totals={"arrived": 100, "same": 100}),
                _settle_entry(NODES[0], "b", END_MS + 30_000, totals={"arrived": 100, "same": 100}),
            ] + p2
        return [
            _pass_entry(NODES[0], "a", started, START_MS - 30_000, added={"le_5ms": 100}),
            _pass_entry(NODES[0], "a", started, START_MS + 30_000, added={"le_5ms": 100}),
            _pass_entry(NODES[0], "a", started, END_MS - 30_000, added={"le_5ms": 500}),
            _pass_entry(NODES[0], "a", started, END_MS + 30_000, added={"le_5ms": 500}),
            _settle_entry(NODES[0], "a", START_MS - 30_000, totals={"arrived": 100, "same": 100}),
            _settle_entry(NODES[0], "a", START_MS + 30_000, totals={"arrived": 100, "same": 100}),
            _settle_entry(NODES[0], "a", END_MS - 30_000, totals=final_totals, last=0),
            _settle_entry(NODES[0], "a", END_MS + 30_000, totals=final_totals, last=0),
        ] + p2

    # 400 ends for 500 arrivals on last=1 -> refused; 499 for 500 -> refused.
    for incomplete in ({"arrived": 500, "same": 400}, {"arrived": 500, "same": 499}):
        c, o, _ = _run_gate(
            tmp_path, capsys, weight=0, edge_lb=[], other_lb=[], journal=stop_restart_journal(incomplete)
        )
        assert c == 2 and o is None, incomplete

    # differs is one of the mutually exclusive ends: same=499 + differs=1 == 500 -> accepted;
    # same=500 + differs=1 == 501 > 500 -> refused.
    c_diff_ok, _, _ = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        edge_lb=[],
        other_lb=[],
        journal=stop_restart_journal({"arrived": 500, "same": 499, "differs": 1}),
    )
    assert c_diff_ok == 0
    c_diff_over, o_diff_over, _ = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        edge_lb=[],
        other_lb=[],
        journal=stop_restart_journal({"arrived": 500, "same": 500, "differs": 1}),
    )
    assert c_diff_over == 2 and o_diff_over is None

    # Non-final (last=0) settle line may have in-flight settles (400 ends for 500 arrived).
    c_open, _, _ = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        edge_lb=[],
        other_lb=[],
        journal=stop_restart_journal({"arrived": 500, "same": 400}, last_flag=0),
    )
    assert c_open == 0


def test_journal_two_windows_wide_and_narrow_boundaries(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Rule B (finding 1): regression gates read wide ([last<=S, first>=E]), while
    count (arrived) and rule C's explained check read narrow ([first>=S, last<=E])."""
    started = START_MS - 10 * MINUTE
    p2 = _steady_journal()[8:]

    # Finding 1a: 100 passes adding 200 ms finish between 10:00:00 and 10:00:30,
    # followed by 1,000 healthy passes. Wide counts all 100 regressions -> latency missed.
    early_reg = [
        _pass_entry(NODES[0], "p1", started, START_MS - 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={"le_5ms": 100, "le_250ms": 100}),
        _pass_entry(NODES[0], "p1", started, END_MS - 30_000, added={"le_5ms": 600, "le_250ms": 100}),
        _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 600, "le_250ms": 100}),
        _settle_entry(NODES[0], "p1", START_MS - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "p1", START_MS + 30_000, totals={"arrived": 200, "same": 200}),
        _settle_entry(NODES[0], "p1", END_MS - 30_000, totals={"arrived": 700, "same": 700}),
        _settle_entry(NODES[0], "p1", END_MS + 30_000, totals={"arrived": 700, "same": 700}),
    ]
    code_er, out_er, _ = _run_gate(tmp_path, capsys, weight=50, scope="hour", journal=early_reg + p2)
    assert code_er == 1 and out_er is not None
    assert out_er["totals"]["passes"] == 1100
    assert out_er["totals"]["over_100ms"] == 100
    assert out_er["gates"]["latency"]["state"] == "missed"

    # Finding 1b: 990 arrivals between 10:00:30 and 10:59:30 plus 10 arrivals after
    # 10:59:30 -> narrow arrived is 990 (< 1000) -> count is not_met.
    late_arr = [
        _pass_entry(NODES[0], "p1", started, START_MS - 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "p1", started, END_MS - 30_000, added={"le_5ms": 590}),
        _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 600}),
        _settle_entry(NODES[0], "p1", START_MS - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "p1", START_MS + 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "p1", END_MS - 30_000, totals={"arrived": 590, "same": 590}),
        _settle_entry(NODES[0], "p1", END_MS + 30_000, totals={"arrived": 600, "same": 600}),
    ]
    code_la, out_la, _ = _run_gate(tmp_path, capsys, weight=50, scope="pool", journal=late_arr + p2)
    assert code_la == 3 and out_la is not None
    assert out_la["totals"]["passes"] == 1000
    assert out_la["totals"]["arrived"] == 990
    assert out_la["gates"]["count"]["state"] == "not_met"

    # Last-minute regressions between E - 30s and E + 30s are caught by wide.
    last_min = [
        _pass_entry(NODES[0], "p1", started, START_MS - 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "p1", started, END_MS - 30_000, added={"le_5ms": 600}),
        _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 600, "le_250ms": 100}),
        _settle_entry(NODES[0], "p1", START_MS - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "p1", START_MS + 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "p1", END_MS - 30_000, totals={"arrived": 600, "same": 600}),
        _settle_entry(NODES[0], "p1", END_MS + 30_000, totals={"arrived": 700, "same": 700}),
    ]
    code_lm, out_lm, _ = _run_gate(tmp_path, capsys, weight=50, scope="hour", journal=last_min + p2)
    assert code_lm == 1 and out_lm is not None
    assert out_lm["totals"]["passes"] == 1100
    assert out_lm["totals"]["over_100ms"] == 100
    assert out_lm["gates"]["latency"]["state"] == "missed"

    # Rule B + Rule C: an abort or none before S + 30s (outside narrow) does not
    # false-stop hard, while one inside narrow does stop hard.
    edge_boundary_abort = [
        _pass_entry(NODES[0], "p1", started, START_MS - 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={"le_5ms": 101}, aborted=1),
        _pass_entry(NODES[0], "p1", started, END_MS - 30_000, added={"le_5ms": 601}, aborted=1),
        _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 601}, aborted=1),
        _settle_entry(NODES[0], "p1", START_MS - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "p1", START_MS + 30_000, totals={"arrived": 101, "same": 101}),
        _settle_entry(NODES[0], "p1", END_MS - 30_000, totals={"arrived": 601, "same": 601}),
        _settle_entry(NODES[0], "p1", END_MS + 30_000, totals={"arrived": 601, "same": 601}),
    ]
    code_ba, out_ba, _ = _run_gate(tmp_path, capsys, weight=50, scope="hour", journal=edge_boundary_abort + p2)
    assert code_ba == 0 and out_ba is not None
    assert out_ba["totals"]["aborted"] == 1
    assert out_ba["totals"]["narrow_aborted"] == 0
    assert out_ba["gates"]["hard"]["state"] == "met"

    # Exact 2-minute boundaries for wide baseline, wide close, narrow baseline, narrow close.
    def make_p1(
        p_started: int,
        wbase_at: int | None,
        nbase_at: int,
        nclose_at: int,
        wclose_at: int,
        *,
        s_nbase_at: int | None = None,
        s_nclose_at: int | None = None,
    ) -> list[dict[str, Any]]:
        sn_b = nbase_at if s_nbase_at is None else s_nbase_at
        sn_c = nclose_at if s_nclose_at is None else s_nclose_at
        lines: list[dict[str, Any]] = []
        if wbase_at is not None:
            lines.append(_pass_entry(NODES[0], "p1", p_started, wbase_at, added={"le_5ms": 100}))
            lines.append(_settle_entry(NODES[0], "p1", wbase_at, totals={"arrived": 100, "same": 100}))
        lines.extend([
            _pass_entry(NODES[0], "p1", p_started, nbase_at, added={"le_5ms": 100}),
            _pass_entry(NODES[0], "p1", p_started, nclose_at, added={"le_5ms": 600}),
            _pass_entry(NODES[0], "p1", p_started, wclose_at, added={"le_5ms": 600}),
            _settle_entry(NODES[0], "p1", sn_b, totals={"arrived": 100, "same": 100}),
            _settle_entry(NODES[0], "p1", sn_c, totals={"arrived": 600, "same": 600}),
        ])
        return lines

    # Just inside all four boundaries -> passes.
    code_in, out_in, _ = _run_gate(
        tmp_path,
        capsys,
        journal=make_p1(started, START_MS, START_MS + 119_999, END_MS - 119_999, END_MS + 119_999) + p2,
    )
    assert code_in == 0 and out_in is not None and out_in["totals"]["passes"] == 1000

    # No line <= S when started after S - 2m (S - 119_999) uses baseline 0; started at S - 120_000 fails.
    code_ws_ok, out_ws_ok, _ = _run_gate(
        tmp_path,
        capsys,
        journal=make_p1(START_MS - 119_999, None, START_MS + 30_000, END_MS - 30_000, END_MS + 30_000) + p2,
    )
    assert code_ws_ok == 0 and out_ws_ok is not None and out_ws_ok["totals"]["passes"] == 1100

    for bad_label, bad_p1 in (
        (
            "no_wide_baseline_started_at_s_minus_2m",
            make_p1(START_MS - 120_000, None, START_MS + 30_000, END_MS - 30_000, END_MS + 30_000),
        ),
        (
            "pass_narrow_baseline_at_s_plus_2m",
            make_p1(started, START_MS - 30_000, START_MS + 120_000, END_MS - 30_000, END_MS + 30_000, s_nbase_at=START_MS + 30_000),
        ),
        (
            "pass_narrow_close_at_e_minus_2m",
            make_p1(started, START_MS - 30_000, START_MS + 30_000, END_MS - 120_000, END_MS + 30_000, s_nclose_at=END_MS - 30_000),
        ),
        (
            "pass_wide_close_at_e_plus_2m",
            make_p1(started, START_MS - 30_000, START_MS + 30_000, END_MS - 30_000, END_MS + 120_000),
        ),
        (
            "settle_narrow_baseline_at_s_plus_2m",
            make_p1(started, START_MS - 30_000, START_MS + 30_000, END_MS - 30_000, END_MS + 30_000, s_nbase_at=START_MS + 120_000),
        ),
        (
            "settle_narrow_close_at_e_minus_2m",
            make_p1(started, START_MS - 30_000, START_MS + 30_000, END_MS - 30_000, END_MS + 30_000, s_nclose_at=END_MS - 120_000),
        ),
    ):
        code_bad, out_bad, _ = _run_gate(tmp_path, capsys, journal=bad_p1 + p2)
        assert code_bad == 2 and out_bad is None, bad_label

    # Process started at E - 120_000 (not strictly within 2m before E) with no line <= E fails.
    late_proc_bad = [
        _pass_entry(NODES[0], "a", started, START_MS - 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "a", started, START_MS + 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "a", started, END_MS - 120_000, added={"le_5ms": 500}, last=1),
        _settle_entry(NODES[0], "a", START_MS - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "a", START_MS + 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "a", END_MS - 120_000, totals={"arrived": 500, "same": 500}, last=1),
        _pass_entry(NODES[0], "b", END_MS - 120_000, END_MS + 30_000, added={"le_5ms": 50}),
        _settle_entry(NODES[0], "b", END_MS + 30_000, totals={"arrived": 50, "same": 50}),
    ]
    code_lpb, out_lpb, _ = _run_gate(tmp_path, capsys, journal=late_proc_bad + p2)
    assert code_lpb == 2 and out_lpb is None

    # Processes that started at or after E, or wrote last=1 strictly before S, take no part.
    extras = [
        _pass_entry(NODES[0], "old_done", started - MINUTE, START_MS - 1, added={"gt_1s": 99}, last=1),
        _settle_entry(NODES[0], "old_done", START_MS - 1, totals={"arrived": 99, "same": 99}, last=1),
        _pass_entry(NODES[0], "after_e", END_MS, END_MS + 30_000, added={"gt_1s": 99}),
        _settle_entry(NODES[0], "after_e", END_MS + 30_000, totals={"arrived": 99, "same": 99}),
    ]
    code_ex, out_ex, _ = _run_gate(tmp_path, capsys, journal=_steady_journal() + extras)
    assert code_ex == 0 and out_ex is not None
    assert out_ex["totals"]["passes"] == 1000
    assert out_ex["totals"]["arrived"] == 1000
    assert out_ex["totals"]["over_1s"] == 0


def test_process_start_stop_restart_and_node_coverage_gaps(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Rule K (finding 11): restart gap after a clean stop (last=1) may be at most
    60 seconds (60,000 ms accepted; 60,001 ms and 90,000 ms refused)."""
    p2 = _steady_journal()[8:]
    t1 = START_MS + 20 * MINUTE
    t2 = START_MS + 40 * MINUTE
    t3 = END_MS - 30_000  # process starting in the final minute, reporting first after E

    chain = [
        _pass_entry(NODES[0], "a", START_MS - 10 * MINUTE, START_MS - 30_000, added={"le_5ms": 50}),
        _pass_entry(NODES[0], "a", START_MS - 10 * MINUTE, START_MS + 30_000, added={"le_5ms": 50}),
        _pass_entry(NODES[0], "a", START_MS - 10 * MINUTE, t1, added={"le_5ms": 200}, last=1),
        _settle_entry(NODES[0], "a", START_MS - 30_000, totals={"arrived": 50, "same": 50}),
        _settle_entry(NODES[0], "a", START_MS + 30_000, totals={"arrived": 50, "same": 50}),
        _settle_entry(NODES[0], "a", t1, totals={"arrived": 200, "same": 200}, last=1),
        _pass_entry(NODES[0], "b", t1, t2, added={"le_5ms": 150}, last=1),
        _settle_entry(NODES[0], "b", t2, totals={"arrived": 150, "same": 150}, last=1),
        _pass_entry(NODES[0], "c", t2, t3, added={"le_5ms": 150}, last=1),
        _settle_entry(NODES[0], "c", t3, totals={"arrived": 150, "same": 150}, last=1),
        # Process d started at E - 30s and first reports at E + 30s: wide counts 50, narrow counts 0.
        _pass_entry(NODES[0], "d", t3, END_MS + 30_000, added={"le_5ms": 50}),
        _settle_entry(NODES[0], "d", END_MS + 30_000, totals={"arrived": 50, "same": 50}),
    ]
    code, out, _ = _run_gate(tmp_path, capsys, journal=chain + p2)
    assert code == 0 and out is not None
    assert out["totals"]["processes"] == 5
    assert out["totals"]["passes"] == 150 + 150 + 150 + 50 + 500
    assert out["totals"]["arrived"] == 150 + 150 + 150 + 0 + 500

    # Exact 60s restart gap after a clean stop succeeds; 60s + 1 ms and 90s fail.
    gap_60 = list(chain)
    gap_60[6] = _pass_entry(NODES[0], "b", t1 + 60_000, t2, added={"le_5ms": 150}, last=1)
    code_60, out_60, _ = _run_gate(tmp_path, capsys, journal=gap_60 + p2)
    assert code_60 == 0 and out_60 is not None

    for gap_ms in (60_001, 90_000):
        gapped = list(chain)
        gapped[6] = _pass_entry(NODES[0], "b", t1 + gap_ms, t2, added={"le_5ms": 150}, last=1)
        code_g, out_g, _ = _run_gate(tmp_path, capsys, journal=gapped + p2)
        assert code_g == 2 and out_g is None, gap_ms

    # Restart gap spanning S after a clean stop just before S: 60s passes, 60s + 1ms fails.
    for after_s_ms, want_code in ((30_000, 0), (30_001, 2)):
        before_s = [
            _pass_entry(NODES[0], "x", START_MS - 10 * MINUTE, START_MS - 30_000, added={"le_5ms": 40}, last=1),
            _settle_entry(NODES[0], "x", START_MS - 30_000, totals={"arrived": 40, "same": 40}, last=1),
            _pass_entry(NODES[0], "y", START_MS + after_s_ms, END_MS - 30_000, added={"le_5ms": 500}),
            _pass_entry(NODES[0], "y", START_MS + after_s_ms, END_MS + 30_000, added={"le_5ms": 500}),
            _settle_entry(NODES[0], "y", END_MS - 30_000, totals={"arrived": 500, "same": 500}),
            _settle_entry(NODES[0], "y", END_MS + 30_000, totals={"arrived": 500, "same": 500}),
        ]
        code_bs, _, _ = _run_gate(tmp_path, capsys, journal=before_s + p2)
        assert code_bs == want_code, after_s_ms

    # A 1 ms gap at S with no prior clean stop fails.
    gapped_start = [
        _pass_entry(NODES[0], "late", START_MS + 1, END_MS - 30_000, added={"le_5ms": 500}),
        _pass_entry(NODES[0], "late", START_MS + 1, END_MS + 30_000, added={"le_5ms": 500}),
        _settle_entry(NODES[0], "late", END_MS - 30_000, totals={"arrived": 500, "same": 500}),
    ]
    code_gs, out_gs, _ = _run_gate(tmp_path, capsys, journal=gapped_start + p2)
    assert code_gs == 2 and out_gs is None

    # A 1 ms gap at E fails.
    gapped_end = [
        _pass_entry(NODES[0], "early", START_MS - 10 * MINUTE, START_MS - 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "early", START_MS - 10 * MINUTE, START_MS + 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "early", START_MS - 10 * MINUTE, END_MS - 1, added={"le_5ms": 600}, last=1),
        _settle_entry(NODES[0], "early", START_MS - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "early", START_MS + 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "early", END_MS - 1, totals={"arrived": 600, "same": 600}, last=1),
    ]
    code_ge, out_ge, _ = _run_gate(tmp_path, capsys, journal=gapped_end + p2)
    assert code_ge == 2 and out_ge is None

    # Missing required node fails.
    code_mn, out_mn, _ = _run_gate(tmp_path, capsys, nodes="tr-fastpath-19,tr-fastpath-20,tr-fastpath-21")
    assert code_mn == 2 and out_mn is None

    # Overlapping processes cover [S, E) cleanly with no gap.
    overlap = [
        _pass_entry(NODES[0], "old", START_MS - 10 * MINUTE, START_MS - 30_000, added={"le_5ms": 50}),
        _pass_entry(NODES[0], "old", START_MS - 10 * MINUTE, START_MS + 30_000, added={"le_5ms": 50}),
        _pass_entry(NODES[0], "old", START_MS - 10 * MINUTE, t1 + 5000, added={"le_5ms": 300}, last=1),
        _settle_entry(NODES[0], "old", START_MS - 30_000, totals={"arrived": 50, "same": 50}),
        _settle_entry(NODES[0], "old", START_MS + 30_000, totals={"arrived": 50, "same": 50}),
        _settle_entry(NODES[0], "old", t1 + 5000, totals={"arrived": 300, "same": 300}, last=1),
        _pass_entry(NODES[0], "new", t1, END_MS - 30_000, added={"le_5ms": 250}),
        _pass_entry(NODES[0], "new", t1, END_MS + 30_000, added={"le_5ms": 250}),
        _settle_entry(NODES[0], "new", END_MS - 30_000, totals={"arrived": 250, "same": 250}),
    ]
    code_ov, out_ov, _ = _run_gate(tmp_path, capsys, journal=overlap + p2)
    assert code_ov == 0 and out_ov is not None and out_ov["totals"]["passes"] == 1000


def test_process_set_reconciliation_and_missing_arrived_counts_zero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Pass-total and settle-total process sets must match over the span, and an empty
    settle totals object counts 0 arrived."""
    base = _steady_journal()

    only_settle = base + [
        _settle_entry(NODES[0], "p_lost_pass", START_MS + 30_000, totals={"arrived": 0}),
        _settle_entry(NODES[0], "p_lost_pass", END_MS - 30_000, totals={"arrived": 500, "same": 500}),
    ]
    code1, out1, _ = _run_gate(tmp_path, capsys, journal=only_settle)
    assert code1 == 2 and out1 is None

    only_pass = [
        e
        for e in base
        if not ("metric=edge_settles" in e["jsonPayload"]["MESSAGE"] and "process=p2 " in e["jsonPayload"]["MESSAGE"])
    ]
    code2, out2, _ = _run_gate(tmp_path, capsys, journal=only_pass)
    assert code2 == 2 and out2 is None

    started = START_MS - 10 * MINUTE
    idle_journal = [
        _pass_entry(NODES[0], "p1", started, START_MS - 30_000, added={}, status={}),
        _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={}, status={}),
        _pass_entry(NODES[0], "p1", started, END_MS - 30_000, added={}, status={}),
        _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={}, status={}),
        _settle_entry(NODES[0], "p1", START_MS + 30_000, totals={}),
        _settle_entry(NODES[0], "p1", END_MS - 30_000, totals={}),
        _pass_entry(NODES[1], "p2", started, START_MS - 30_000, added={}, status={}),
        _pass_entry(NODES[1], "p2", started, START_MS + 30_000, added={}, status={}),
        _pass_entry(NODES[1], "p2", started, END_MS - 30_000, added={}, status={}),
        _pass_entry(NODES[1], "p2", started, END_MS + 30_000, added={}, status={}),
        _settle_entry(NODES[1], "p2", START_MS + 30_000, totals={}, started_ms=started),
        _settle_entry(NODES[1], "p2", END_MS - 30_000, totals={}, started_ms=started),
    ]
    code3, out3, _ = _run_gate(tmp_path, capsys, weight=0, edge_lb=[], other_lb=[], journal=idle_journal)
    assert code3 == 0 and out3 is not None
    assert out3["totals"]["arrived"] == 0
    assert out3["totals"]["passes"] == 0


def test_weight_zero_and_zero_pass_rules(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """At weight 0 only hard is read (all others skipped). At a positive weight, zero
    passes makes every applicable gate other than hard not_met (exit 3)."""
    zero_journal = _steady_journal(0, 0)
    code0, out0, _ = _run_gate(
        tmp_path, capsys, weight=0, scope="pool", edge_lb=[], other_lb=[_other_lb()], journal=zero_journal
    )
    assert code0 == 0 and out0 is not None
    assert out0["gates"]["hard"]["state"] == "met"
    for name in ("latency", "typical", "front_door", "answers", "unsuccessful", "slow", "traffic", "count"):
        assert out0["gates"][name]["state"] == "skipped", name
    assert "tail" not in out0["gates"] and "adverse" not in out0["gates"]

    # Positive weight 1 with 0 passes at pool scope: typical/front_door stay skipped; others not_met.
    code_p, out_p, _ = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        edge_lb=[],
        other_lb=[_other_lb() for _ in range(30)],
        journal=zero_journal,
    )
    assert code_p == 3 and out_p is not None
    assert out_p["gates"]["hard"]["state"] == "met"
    for name in ("typical", "front_door"):
        assert out_p["gates"][name]["state"] == "skipped", name
    for name in ("latency", "answers", "unsuccessful", "slow", "traffic", "count"):
        assert out_p["gates"][name]["state"] == "not_met", name

    # Positive weight 50 with 0 passes at pool scope: every non-hard gate is not_met.
    code_50, out_50, _ = _run_gate(
        tmp_path,
        capsys,
        weight=50,
        scope="pool",
        edge_lb=[],
        other_lb=[_other_lb() for _ in range(100)],
        journal=zero_journal,
    )
    assert code_50 == 3 and out_50 is not None
    for name in ("latency", "typical", "front_door", "answers", "unsuccessful", "slow", "traffic", "count"):
        assert out_50["gates"][name]["state"] == "not_met", name


def test_hard_gate_stop_conditions_and_exit_code_precedence(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Rule C (finding 2): caller disconnects on edge no longer stop by themselves,
    non-backend/non-disconnect statusDetails stops, and narrow aborted + status none
    exceeding edge client disconnects stops."""
    # Permitted entries: edge backend-sent 503, edge client_disconnected_* (both
    # before_any_response and after_partial_response, including 503), and direct
    # backend-sent 500, 429, client_disconnected_before_any_response.
    code_ok, out_ok, _ = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        edge_lb=[
            _lb(503, "0.200s", "response_sent_by_backend"),
            _lb(None, "0.020s", "client_disconnected_before_any_response"),
            _lb(200, "0.050s", "client_disconnected_after_partial_response"),
            _lb(503, "0.050s", "client_disconnected_after_partial_response"),
        ],
        other_lb=[
            _other_lb(500, "0.200s", "response_sent_by_backend"),
            _other_lb(429, "0.010s", "response_sent_by_backend"),
            _other_lb(None, "0.020s", "client_disconnected_before_any_response"),
        ],
        journal=_steady_journal(2, 0, status_n1={"200": 1, "none": 1}, aborted_n1=1),
    )
    assert code_ok == 0 and out_ok is not None and out_ok["gates"]["hard"]["state"] == "met"
    assert out_ok["gates"]["hard"]["edge_client_disconnects"] == 3
    assert out_ok["gates"]["hard"]["narrow_aborted"] == 1
    assert out_ok["gates"]["hard"]["narrow_none"] == 1

    # Finding 2: 1,000 passes, 100 direct quick 200s, 1 aborted partial 200 (0 client disconnects) -> stop.
    code_f2, out_f2, _ = _run_gate(
        tmp_path,
        capsys,
        weight=50,
        scope="hour",
        edge_lb=[_lb() for _ in range(100)],
        other_lb=[_other_lb() for _ in range(100)],
        journal=_steady_journal(500, 500, aborted_n1=1),
    )
    assert code_f2 == 4 and out_f2 is not None and out_f2["gates"]["hard"]["state"] == "stop"

    # Unexplained none (1 none, 0 client disconnects) -> stop.
    code_none_stop, out_none_stop, _ = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        edge_lb=[],
        other_lb=[],
        journal=_steady_journal(1, 0, status_n1={"none": 1}),
    )
    assert code_none_stop == 4 and out_none_stop is not None and out_none_stop["gates"]["hard"]["state"] == "stop"

    # Combined narrow aborted (1) + narrow none (1) = 2 > 1 client disconnect -> stop;
    # with 2 client disconnects -> met.
    code_sum_stop, out_sum_stop, _ = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        edge_lb=[_lb(None, "0.020s", "client_disconnected_before_any_response")],
        other_lb=[],
        journal=_steady_journal(2, 0, status_n1={"200": 1, "none": 1}, aborted_n1=1),
    )
    assert code_sum_stop == 4 and out_sum_stop is not None and out_sum_stop["gates"]["hard"]["state"] == "stop"

    code_sum_ok, out_sum_ok, _ = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        edge_lb=[
            _lb(None, "0.020s", "client_disconnected_before_any_response"),
            _lb(200, "0.050s", "client_disconnected_after_partial_response"),
        ],
        other_lb=[],
        journal=_steady_journal(2, 0, status_n1={"200": 1, "none": 1}, aborted_n1=1),
    )
    assert code_sum_ok == 0 and out_sum_ok is not None and out_sum_ok["gates"]["hard"]["state"] == "met"

    stop_cases: list[tuple[str, dict[str, Any]]] = [
        ("edge_untimed", {"edge_lb": [_lb(200, None)]}),
        ("edge_odd", {"edge_lb": [_lb(302, "0.050s")]}),
        ("other_untimed", {"other_lb": [_other_lb(200, None)]}),
        ("other_odd", {"other_lb": [_other_lb(204, "0.050s")]}),
        ("edge_502", {"edge_lb": [_lb(502, "0.100s", "response_sent_by_backend")]}),
        ("edge_502_client_disconnect", {"edge_lb": [_lb(502, "0.100s", "client_disconnected_after_partial_response")]}),
        ("edge_balancer_503", {"edge_lb": [_lb(503, "0.100s", "failed_to_pick_backend")]}),
        ("edge_throttled", {"edge_lb": [_lb(429, "0.010s")]}),
        ("edge_unanswered_internal", {"edge_lb": [_lb(None, "0.010s", "internal_error")]}),
        ("edge_unanswered_backend_sent", {"edge_lb": [_lb(None, "0.010s", "response_sent_by_backend")]}),
        ("edge_bad_details_backend_cut", {"edge_lb": [_lb(200, "0.100s", "backend_connection_closed_before_data_sent_to_client")]}),
        ("edge_bad_details_none", {"edge_lb": [_lb(200, "0.100s", None)]}),
        ("edge_bad_details_armor", {"edge_lb": [_lb(403, "0.010s", "denied_by_security_policy")]}),
        ("other_balancer_504", {"other_lb": [_other_lb(504, "24.000s", "backend_timeout")]}),
        ("other_unanswered_internal", {"other_lb": [_other_lb(None, "0.010s", "internal_error")]}),
        ("totals_odd_status", {"journal": _steady_journal(1, 0, status_n1={"302": 1})}),
    ]
    for label, overrides in stop_cases:
        call_kwargs: dict[str, Any] = {"journal": _steady_journal(0, 0), **overrides}
        code, out, _ = _run_gate(tmp_path, capsys, weight=0, **call_kwargs)
        assert code == 4 and out is not None and out["gates"]["hard"]["state"] == "stop", label

    # Precedence: stop (4) beats missed (1) and not_met (3); missed (1) beats not_met (3).
    code_stop, out_stop, _ = _run_gate(
        tmp_path,
        capsys,
        weight=50,
        scope="pool",
        edge_lb=[_lb(502, "0.100s")],
        other_lb=[_other_lb() for _ in range(10)],
        journal=_steady_journal(5, 5, added_n1={"gt_1s": 5}),
    )
    assert code_stop == 4 and out_stop is not None
    assert out_stop["gates"]["hard"]["state"] == "stop"
    assert out_stop["gates"]["latency"]["state"] == "missed"
    assert out_stop["gates"]["count"]["state"] == "not_met"

    code_miss, out_miss, _ = _run_gate(
        tmp_path,
        capsys,
        weight=50,
        scope="pool",
        edge_lb=[_lb() for _ in range(10)],
        other_lb=[_other_lb() for _ in range(10)],
        journal=_steady_journal(5, 5, added_n1={"gt_1s": 5}),
    )
    assert code_miss == 1 and out_miss is not None
    assert out_miss["gates"]["latency"]["state"] == "missed"
    assert out_miss["gates"]["count"]["state"] == "not_met"


def test_latency_gate_boundaries(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Rule E (finding 4): exact floor bounds with no extra allowances."""
    # With 1000 passes: over_25ms <= 100, over_100ms <= 10, over_250ms <= 2, over_1s <= 1.
    cases = [
        ("over_25_met", {"le_5ms": 400, "le_50ms": 100}, "met"),
        ("over_25_missed", {"le_5ms": 399, "le_50ms": 101}, "missed"),
        ("over_100_met", {"le_5ms": 490, "le_250ms": 10}, "met"),
        ("over_100_missed", {"le_5ms": 489, "le_250ms": 11}, "missed"),
        ("over_250_met", {"le_5ms": 498, "le_1s": 2}, "met"),
        ("over_250_missed", {"le_5ms": 497, "le_1s": 3}, "missed"),
        ("over_1s_met", {"le_5ms": 499, "gt_1s": 1}, "met"),
        ("over_1s_missed", {"le_5ms": 498, "gt_1s": 2}, "missed"),
    ]
    for label, added_n1, want in cases:
        code, out, _ = _run_gate(
            tmp_path,
            capsys,
            weight=50,
            scope="hour",
            journal=_steady_journal(500, 500, added_n1=added_n1),
        )
        assert out is not None
        assert out["gates"]["latency"]["state"] == want, label
        assert code == (0 if want == "met" else 1), label

    # Exact floor boundaries at small counts: 9 vs 10 (1/10), 99 vs 100 (1/100), 499 vs 500 (1/500).
    for passes, bucket, count, want in (
        (9, "le_50ms", 0, "met"),
        (9, "le_50ms", 1, "missed"),
        (10, "le_50ms", 1, "met"),
        (10, "le_50ms", 2, "missed"),
        (99, "le_250ms", 0, "met"),
        (99, "le_250ms", 1, "missed"),
        (100, "le_250ms", 1, "met"),
        (100, "le_250ms", 2, "missed"),
        (499, "le_1s", 0, "met"),
        (499, "le_1s", 1, "missed"),
        (500, "le_1s", 1, "met"),
        (500, "le_1s", 2, "missed"),
    ):
        _, out_f, _ = _run_gate(
            tmp_path,
            capsys,
            weight=50,
            scope="hour",
            journal=_steady_journal(passes, 0, added_n1={"le_5ms": passes - count, bucket: count}),
        )
        assert out_f is not None and out_f["gates"]["latency"]["state"] == want, (passes, bucket, count)


def test_typical_and_front_door_gates(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Rule F (findings 5, 6): typical and front_door are skipped at 1 and 5, need 100
    quick 200s per side at 50 and 100, and bound median shift and delays above median + 100ms."""
    # Finding 6: at weight 1 with 100 healthy quick 200s (~10 retained on edge, 990 direct),
    # typical and front_door are skipped so both hour and pool exit 0.
    for w in (1, 5):
        edge_low = [_lb(200, "0.100s") for _ in range(10)]
        other_low = [_other_lb(200, "0.100s") for _ in range(900)]
        p = 100 if w == 1 else 500
        for sc in ("hour", "pool"):
            code_l, out_l, _ = _run_gate(
                tmp_path,
                capsys,
                weight=w,
                scope=sc,
                edge_lb=edge_low,
                other_lb=other_low,
                journal=_steady_journal(p, 0),
            )
            assert code_l == 0 and out_l is not None, (w, sc, out_l)
            assert out_l["gates"]["typical"]["state"] == "skipped"
            assert out_l["gates"]["front_door"]["state"] == "skipped"

    # At weight 50, under 100 quick 200s on either side -> both typical and front_door not_met.
    for edge_n, other_n in ((99, 100), (100, 99)):
        code_u, out_u, _ = _run_gate(
            tmp_path,
            capsys,
            edge_lb=[_lb(200, "0.100s") for _ in range(edge_n)],
            other_lb=[_other_lb(200, "0.100s") for _ in range(other_n)],
        )
        assert code_u == 3 and out_u is not None
        assert out_u["gates"]["typical"]["state"] == "not_met"
        assert out_u["gates"]["front_door"]["state"] == "not_met"

    # Typical exact boundary: 120 ms + 50 ms == 170 ms (met), 171 ms (missed).
    code_t_met, out_t_met, _ = _run_gate(
        tmp_path,
        capsys,
        edge_lb=[_lb(200, "0.170s") for _ in range(100)],
        other_lb=[_other_lb(200, "0.120s") for _ in range(100)],
    )
    assert code_t_met == 0 and out_t_met is not None and out_t_met["gates"]["typical"]["state"] == "met"

    code_t_miss, out_t_miss, _ = _run_gate(
        tmp_path,
        capsys,
        edge_lb=[_lb(200, "0.171s") for _ in range(100)],
        other_lb=[_other_lb(200, "0.120s") for _ in range(100)],
    )
    assert code_t_miss == 1 and out_t_miss is not None and out_t_miss["gates"]["typical"]["state"] == "missed"

    # Front door threshold T = direct median + 100 ms: exact T (160 ms) is not above T;
    # 161 ms is above T.
    direct_60 = [_other_lb(200, "0.060s") for _ in range(100)]
    edge_at_t = [_lb(200, "0.160s") for _ in range(40)] + [_lb(200, "0.060s") for _ in range(60)]
    code_eq, out_eq, _ = _run_gate(tmp_path, capsys, edge_lb=edge_at_t, other_lb=direct_60)
    assert code_eq == 0 and out_eq is not None
    assert out_eq["gates"]["front_door"]["threshold_ms"] == 160.0
    assert out_eq["gates"]["front_door"]["edge_above"] == 0
    assert out_eq["gates"]["front_door"]["state"] == "met"

    # Finding 5: 5% of edge requests delayed 300 ms (360 ms total) while median stays 60 ms
    # does NOT pass front_door (d = 0.05 -> d + 2*SE > 0.05 -> not_met).
    edge_f5 = [_lb(200, "0.360s") for _ in range(5)] + [_lb(200, "0.060s") for _ in range(95)]
    code_f5, out_f5, _ = _run_gate(tmp_path, capsys, edge_lb=edge_f5, other_lb=direct_60)
    assert code_f5 == 3 and out_f5 is not None
    assert out_f5["gates"]["typical"]["state"] == "met"
    assert out_f5["gates"]["front_door"]["state"] == "not_met"

    # Exact front_door boundaries with m1 = 1000, m2 = 1000, k2 = 0:
    # k1 = 37 (upper 0.0489 <= 0.05) -> met; k1 = 38 (upper 0.0501) -> not_met;
    # k1 = 65 (lower 0.0494 <= 0.05) -> not_met; k1 = 66 (lower 0.0503 > 0.05) -> missed.
    direct_1000 = [_other_lb(200, "0.060s") for _ in range(1000)]
    for k1, want_state, want_code in (
        (37, "met", 0),
        (38, "not_met", 3),
        (65, "not_met", 3),
        (66, "missed", 1),
    ):
        edge_fd = [_lb(200, "0.161s") for _ in range(k1)] + [_lb(200, "0.060s") for _ in range(1000 - k1)]
        code_fd, out_fd, _ = _run_gate(
            tmp_path,
            capsys,
            edge_lb=edge_fd,
            other_lb=direct_1000,
            journal=_steady_journal(5000, 5000),
        )
        assert out_fd is not None and out_fd["gates"]["front_door"]["state"] == want_state, (k1, out_fd["gates"]["front_door"])
        assert code_fd == want_code, k1

    # Nonzero direct share above T: matching 10% share on both sides (100/1000) -> met.
    direct_10pct = [_other_lb(200, "0.200s") for _ in range(100)] + [_other_lb(200, "0.060s") for _ in range(900)]
    edge_10pct = [_lb(200, "0.200s") for _ in range(100)] + [_lb(200, "0.060s") for _ in range(900)]
    code_match, out_match, _ = _run_gate(
        tmp_path, capsys, edge_lb=edge_10pct, other_lb=direct_10pct, journal=_steady_journal(5000, 5000)
    )
    assert code_match == 0 and out_match is not None and out_match["gates"]["front_door"]["state"] == "met"

    # Weight 100 compares against reference_lb for both typical and front_door.
    ref_100 = [_ref_lb(200, "0.060s") for _ in range(100)]
    edge_100_bad = [_lb(200, "0.360s") for _ in range(20)] + [_lb(200, "0.060s") for _ in range(80)]
    code_100, out_100, _ = _run_gate(
        tmp_path,
        capsys,
        weight=100,
        scope="hour",
        edge_lb=edge_100_bad,
        other_lb=[],
        reference_lb=ref_100,
        journal=_steady_journal(1000, 1000),
    )
    assert code_100 == 1 and out_100 is not None
    assert out_100["gates"]["front_door"]["state"] == "missed"


def test_answers_gate_equivalence_boundaries(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Rule G (finding 7): equivalence test on 202 share with |d| + 2*SE <= 0.10 met
    and |d| - 2*SE > 0.10 missed."""
    # n1 == 0 or m2 == 0 -> not_met.
    _, out_n1, _ = _run_gate(
        tmp_path,
        capsys,
        edge_lb=[_lb(503, "0.100s") for _ in range(10)],
        journal=_steady_journal(10, 0, status_n1={"503": 10}),
    )
    assert out_n1 is not None and out_n1["gates"]["answers"]["state"] == "not_met"

    _, out_m2, _ = _run_gate(tmp_path, capsys, other_lb=[_other_lb(400, "0.100s")])
    assert out_m2 is not None and out_m2["gates"]["answers"]["state"] == "not_met"

    # Finding 7a: edge 360/2000 (18%), direct retains 18/200 (9%) -> |d|=0.09,
    # |d| + 2*SE = 0.134 > 0.10 -> not_met (never passes).
    other_7a = [_other_lb(202, "0.100s") for _ in range(18)] + [_other_lb(200, "0.100s") for _ in range(182)]
    edge_7a = [_lb(202, "0.100s") for _ in range(36)] + [_lb(200, "0.100s") for _ in range(164)]
    code_7a, out_7a, _ = _run_gate(
        tmp_path,
        capsys,
        edge_lb=edge_7a,
        other_lb=other_7a,
        journal=_steady_journal(2000, 0, status_n1={"200": 1640, "202": 360}),
    )
    assert code_7a == 3 and out_7a is not None
    assert out_7a["gates"]["answers"]["state"] == "not_met"

    # Finding 7b: identical 50% rates with n1=1000, m2=100 -> 2*SE = 0.1049 > 0.10 -> not_met;
    # pooling to n1=2000, m2=200 -> 2*SE = 0.0742 <= 0.10 -> met.
    _, out_7b_small, _ = _run_gate(
        tmp_path,
        capsys,
        edge_lb=[_lb(200, "0.100s") for _ in range(100)],
        other_lb=[_other_lb(200, "0.100s") for _ in range(50)] + [_other_lb(202, "0.100s") for _ in range(50)],
        journal=_steady_journal(1000, 0, status_n1={"200": 500, "202": 500}),
    )
    assert out_7b_small is not None and out_7b_small["gates"]["answers"]["state"] == "not_met"

    code_7b_pool, out_7b_pool, _ = _run_gate(
        tmp_path,
        capsys,
        scope="pool",
        edge_lb=[_lb(200, "0.100s") for _ in range(100)] + [_lb(202, "0.100s") for _ in range(100)],
        other_lb=[_other_lb(200, "0.100s") for _ in range(100)] + [_other_lb(202, "0.100s") for _ in range(100)],
        journal=_steady_journal(2000, 0, status_n1={"200": 1000, "202": 1000}),
    )
    assert code_7b_pool == 0 and out_7b_pool is not None
    assert out_7b_pool["gates"]["answers"]["state"] == "met"

    # Whole + sampled direct entries keep population r2 = x2/n2 with m2 effective size.
    other_mix = [_other_lb(200, "0.100s") for _ in range(980)] + [_other_lb(202, "1.200s") for _ in range(200)]
    edge_mix = [_lb(200, "0.100s") for _ in range(980)] + [_lb(202, "1.200s") for _ in range(200)]
    code_mix, out_mix, _ = _run_gate(
        tmp_path,
        capsys,
        edge_lb=edge_mix,
        other_lb=other_mix,
        journal=_steady_journal(5000, 5000, status_n1={"200": 4800, "202": 200}),
    )
    assert code_mix == 0 and out_mix is not None
    assert out_mix["gates"]["answers"]["state"] == "met"
    assert out_mix["gates"]["answers"]["x2"] == 200
    assert out_mix["gates"]["answers"]["n2"] == 10_000
    assert out_mix["gates"]["answers"]["m2"] == 1180

    # Exact boundaries for met / not_met / missed when r1 > r2 (r2 = 0.20, m2 = 1000, n1 = 1000).
    other_20 = [_other_lb(202, "0.100s") for _ in range(200)] + [_other_lb(200, "0.100s") for _ in range(800)]
    edge_q = [_lb(200, "0.100s") for _ in range(100)]
    for x1, want in ((262, "met"), (266, "not_met"), (338, "not_met"), (340, "missed")):
        _, out_b, _ = _run_gate(
            tmp_path,
            capsys,
            edge_lb=edge_q,
            other_lb=other_20,
            journal=_steady_journal(1000, 0, status_n1={"200": 1000 - x1, "202": x1}),
        )
        assert out_b is not None and out_b["gates"]["answers"]["state"] == want, (x1, out_b["gates"]["answers"])

    # Opposite direction (r1 < r2): r2 = 0.50, m2 = 1000, n1 = 1000.
    # x1 = 445 (upper 0.0996 <= 0.10) -> met; x1 = 444 (upper 0.1006) -> not_met;
    # x1 = 357 (lower 0.0992 <= 0.10) -> not_met; x1 = 356 (lower 0.1002 > 0.10) -> missed.
    other_50 = [_other_lb(202, "0.100s") for _ in range(500)] + [_other_lb(200, "0.100s") for _ in range(500)]
    for x1, want in ((445, "met"), (444, "not_met"), (357, "not_met"), (356, "missed")):
        _, out_neg, _ = _run_gate(
            tmp_path,
            capsys,
            edge_lb=edge_q,
            other_lb=other_50,
            journal=_steady_journal(1000, 0, status_n1={"200": 1000 - x1, "202": x1}),
        )
        assert out_neg is not None and out_neg["gates"]["answers"]["state"] == want, (x1, out_neg["gates"]["answers"])


def test_unsuccessful_and_slow_gates_bounded_apart(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Rule D (findings 2, 3): unsuccessful and slow are bounded separately from LB files
    with d - 2*SE > 0.01 missed and d + 2*SE <= 0.01 met; slow failures count once."""
    # n1 == 0 or n2 == 0 -> not_met.
    _, out_n2, _ = _run_gate(tmp_path, capsys, other_lb=[])
    assert out_n2 is not None
    assert out_n2["gates"]["unsuccessful"]["state"] == "not_met"
    assert out_n2["gates"]["slow"]["state"] == "not_met"

    # Finding 3: direct serves 990 quick 200s (99 retained) + 10 slow 200s;
    # edge serves 980 quick 200s (98 retained) + 20 fast 400s -> unsuccessful missed, slow met.
    other_f3 = [_other_lb(200, "0.100s") for _ in range(99)] + [_other_lb(200, "1.200s") for _ in range(10)]
    edge_f3 = [_lb(200, "0.100s") for _ in range(98)] + [_lb(400, "0.050s") for _ in range(20)]
    code_f3, out_f3, _ = _run_gate(
        tmp_path, capsys, edge_lb=edge_f3, other_lb=other_f3, journal=_steady_journal(500, 500)
    )
    assert code_f3 == 1 and out_f3 is not None
    assert out_f3["gates"]["unsuccessful"]["state"] == "missed"
    assert out_f3["gates"]["slow"]["state"] == "met"

    # A slow failure (400 or 503 taking >= 1s) counts ONCE as unsuccessful, never in slow.
    # A 400 with client_disconnected_after_partial_response also counts ONCE in unsuccessful.
    edge_slow_fail = (
        [_lb(200, "0.100s") for _ in range(98)]
        + [_lb(400, "1.500s") for _ in range(10)]
        + [_lb(503, "1.500s") for _ in range(5)]
        + [_lb(400, "1.500s", "client_disconnected_after_partial_response") for _ in range(5)]
    )
    _, out_sf, _ = _run_gate(
        tmp_path, capsys, edge_lb=edge_slow_fail, other_lb=other_f3, journal=_steady_journal(500, 500)
    )
    assert out_sf is not None
    assert out_sf["gates"]["unsuccessful"]["edge_count"] == 20
    assert out_sf["gates"]["unsuccessful"]["state"] == "missed"
    assert out_sf["gates"]["slow"]["edge_count"] == 0
    assert out_sf["gates"]["slow"]["state"] == "met"

    # Caller disconnects on edge count under unsuccessful (not hard stop) and can miss unsuccessful.
    edge_disc = [_lb(200, "0.100s") for _ in range(98)] + [
        _lb(None, "0.020s", "client_disconnected_before_any_response") for _ in range(20)
    ]
    code_disc, out_disc, _ = _run_gate(
        tmp_path, capsys, edge_lb=edge_disc, other_lb=other_f3, journal=_steady_journal(500, 500)
    )
    assert code_disc == 1 and out_disc is not None
    assert out_disc["gates"]["hard"]["state"] == "met"
    assert out_disc["gates"]["unsuccessful"]["edge_count"] == 20
    assert out_disc["gates"]["unsuccessful"]["state"] == "missed"

    # Direct 429 is excluded from unsuccessful, while direct backend-sent 500 is included.
    other_429_500 = (
        [_other_lb(200, "0.100s") for _ in range(98)]
        + [_other_lb(429, "0.010s") for _ in range(15)]
        + [_other_lb(500, "0.200s", "response_sent_by_backend") for _ in range(5)]
    )
    _, out_429, _ = _run_gate(
        tmp_path, capsys, edge_lb=[_lb(200, "0.100s") for _ in range(100)], other_lb=other_429_500
    )
    assert out_429 is not None and out_429["gates"]["unsuccessful"]["other_count"] == 5

    # Exact boundaries for both unsuccessful and slow with n1 = n2 = 10,000, u2 = 0:
    # u1 = 80 (upper 0.00978 <= 0.01) -> met; u1 = 82 (upper 0.010004) -> not_met;
    # u1 = 121 (lower 0.00991 <= 0.01) -> not_met; u1 = 122 (lower 0.010004 > 0.01) -> missed.
    def make_edge_with_whole(whole_entries: list[dict[str, Any]], total_all: int = 10_000) -> list[dict[str, Any]]:
        rem = total_all - len(whole_entries)
        q, pad = divmod(rem, 10)
        return (
            [_lb(200, "0.100s") for _ in range(q)]
            + [_lb(200, "0.100s", severity="WARNING") for _ in range(pad)]
            + whole_entries
        )

    other_10k = [_other_lb(200, "0.100s") for _ in range(1000)]
    for u1, want in ((80, "met"), (82, "not_met"), (121, "not_met"), (122, "missed")):
        edge_u = make_edge_with_whole([_lb(400, "0.050s") for _ in range(u1)])
        _, out_u, _ = _run_gate(
            tmp_path, capsys, edge_lb=edge_u, other_lb=other_10k, journal=_steady_journal(5000, 5000)
        )
        assert out_u is not None and out_u["gates"]["unsuccessful"]["state"] == want, (u1, out_u["gates"]["unsuccessful"])

        edge_s = make_edge_with_whole([_lb(200, "1.200s") for _ in range(u1)])
        _, out_s, _ = _run_gate(
            tmp_path, capsys, edge_lb=edge_s, other_lb=other_10k, journal=_steady_journal(5000, 5000)
        )
        assert out_s is not None and out_s["gates"]["slow"]["state"] == want, (u1, out_s["gates"]["slow"])


def test_traffic_and_count_gates_across_all_weights_and_scopes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Rule H (finding 8): sample-size-dependent direct bounds D_lo/D_hi and
    [0.5w, 1.5w]% bands at 1 and 5, [40, 60]% at 50, D_hi <= 1% at 100; plus count minimums."""
    for w in (1, 5):
        _, out_h, _ = _run_gate(tmp_path, capsys, weight=w, scope="hour")
        assert out_h is not None
        assert out_h["gates"]["traffic"]["state"] == "skipped"
        assert out_h["gates"]["count"]["state"] == "skipped"

    _, out_50h, _ = _run_gate(tmp_path, capsys, weight=50, scope="hour")
    assert out_50h is not None
    assert out_50h["gates"]["traffic"]["state"] == "met"
    assert out_50h["gates"]["count"]["state"] == "skipped"

    def make_other(q: int, w_rows: int = 0) -> list[dict[str, Any]]:
        return [_other_lb(200, "0.100s") for _ in range(q)] + [
            _other_lb(200, "0.100s", severity="WARNING") for _ in range(w_rows)
        ]

    # Finding 8a: at weight 5, 900 passes and 910 retained direct quick 200s -> missed (outside 7.5%).
    _, out_f8a, _ = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        scope="pool",
        edge_lb=[_lb() for _ in range(90)],
        other_lb=make_other(910),
        journal=_steady_journal(900, 0),
    )
    assert out_f8a is not None and out_f8a["gates"]["traffic"]["state"] == "missed"

    # Finding 8b: at weight 100, 1,000 passes with 0 or 1 retained direct entry -> not_met (cannot prove <= 1%).
    ref_100 = [_ref_lb(200, "0.100s") for _ in range(100)]
    for q_100 in (0, 1):
        code_f8b, out_f8b, _ = _run_gate(
            tmp_path,
            capsys,
            weight=100,
            scope="hour",
            edge_lb=[_lb(200, "0.100s") for _ in range(100)],
            other_lb=make_other(q_100),
            reference_lb=ref_100,
            journal=_steady_journal(1000, 0),
        )
        assert code_f8b == 3 and out_f8b is not None and out_f8b["gates"]["traffic"]["state"] == "not_met", q_100

    # Exact weight 100 boundaries:
    # Q=0, W=0 -> D_hi=20, D_lo=0: P=1980 met, P=1979 not_met.
    # Q=0, W=11 -> D_lo=11, D_hi=31: P=1088 missed (99*11=1089>1088), P=1089 not_met.
    # Q=100, W=0 -> D_lo=800: P=79199 missed, P=79200 not_met.
    for p, q, w_rows, want in (
        (1980, 0, 0, "met"),
        (1979, 0, 0, "not_met"),
        (1088, 0, 11, "missed"),
        (1089, 0, 11, "not_met"),
        (79199, 100, 0, "missed"),
        (79200, 100, 0, "not_met"),
    ):
        _, out_100, _ = _run_gate(
            tmp_path,
            capsys,
            weight=100,
            scope="hour",
            edge_lb=[_lb(200, "0.100s") for _ in range(100)],
            other_lb=make_other(q, w_rows),
            reference_lb=ref_100,
            journal=_steady_journal(p, 0),
        )
        assert out_100 is not None and out_100["gates"]["traffic"]["state"] == want, (p, q, w_rows)

    # Exact met / not_met / missed boundaries for weights 1, 5, 50.
    # Weight 50 with Q=100, W=0 (D_lo=800, D_hi=1220):
    #   [533: missed, 534: not_met, 813: not_met, 814: met, 1200: met, 1201: not_met, 1830: not_met, 1831: missed]
    # Weight 1 ([0.5%, 1.5%]) with Q=900, W=0 (D_lo=8400, D_hi=9620):
    #   [42: missed, 43: not_met, 49: met, 127: met, 128: not_met, 146: not_met, 147: missed]
    # Weight 5 ([2.5%, 7.5%]) with Q=900, W=0 (D_lo=8400, D_hi=9620):
    #   [215: missed, 216: not_met, 247: met, 681: met, 682: not_met, 780: not_met, 781: missed]
    traffic_cases = [
        (50, "hour", 533, 100, 0, "missed"),
        (50, "hour", 534, 100, 0, "not_met"),
        (50, "hour", 813, 100, 0, "not_met"),
        (50, "hour", 814, 100, 0, "met"),
        (50, "hour", 1200, 100, 0, "met"),
        (50, "hour", 1201, 100, 0, "not_met"),
        (50, "hour", 1830, 100, 0, "not_met"),
        (50, "hour", 1831, 100, 0, "missed"),
        (1, "pool", 42, 900, 0, "missed"),
        (1, "pool", 43, 900, 0, "not_met"),
        (1, "pool", 49, 900, 0, "met"),
        (1, "pool", 127, 900, 0, "met"),
        (1, "pool", 128, 900, 0, "not_met"),
        (1, "pool", 146, 900, 0, "not_met"),
        (1, "pool", 147, 900, 0, "missed"),
        (5, "pool", 215, 900, 0, "missed"),
        (5, "pool", 216, 900, 0, "not_met"),
        (5, "pool", 247, 900, 0, "met"),
        (5, "pool", 681, 900, 0, "met"),
        (5, "pool", 682, 900, 0, "not_met"),
        (5, "pool", 780, 900, 0, "not_met"),
        (5, "pool", 781, 900, 0, "missed"),
        # Mixed Q and W at weight 50: Q=100, W=100 -> D_lo=900, D_hi=1320.
        # P=1350 -> share_hi = 1350/2250 = 60.0% (met); P=1351 -> not_met.
        (50, "hour", 1350, 100, 100, "met"),
        (50, "hour", 1351, 100, 100, "not_met"),
    ]
    for w, sc, p, q, w_rows, want in traffic_cases:
        _, out_t, _ = _run_gate(
            tmp_path,
            capsys,
            weight=w,
            scope=sc,
            edge_lb=[_lb(200, "0.100s") for _ in range(100)],
            other_lb=make_other(q, w_rows),
            journal=_steady_journal(p, 0),
        )
        assert out_t is not None and out_t["gates"]["traffic"]["state"] == want, (w, p, q, out_t["gates"]["traffic"])

    # Weight 100 reference_lb hard fault stops the step (exit 4).
    code_ref_hard, out_ref_hard, _ = _run_gate(
        tmp_path,
        capsys,
        weight=100,
        scope="hour",
        edge_lb=[_lb(200, "0.100s") for _ in range(100)],
        other_lb=[],
        reference_lb=[_ref_lb(504, "24.000s", "backend_timeout")],
        journal=_steady_journal(1000, 1000),
    )
    assert code_ref_hard == 4 and out_ref_hard is not None and out_ref_hard["gates"]["hard"]["state"] == "stop"

    # Count minimums at pool scope: 100 at 1, 500 at 5, 1000 at 50 and 100.
    for w, minimum in ((1, 100), (5, 500), (50, 1000), (100, 1000)):
        ref = ref_100 if w == 100 else None
        for arrived, want in ((minimum - 1, "not_met"), (minimum, "met")):
            _, out_c, _ = _run_gate(
                tmp_path,
                capsys,
                weight=w,
                scope="pool",
                edge_lb=[_lb(200, "0.100s") for _ in range(100)],
                other_lb=[] if w == 100 else [_other_lb(200, "0.100s") for _ in range(100)],
                reference_lb=ref,
                journal=_steady_journal(1000, 1000, arrived_n1=arrived, arrived_n2=0),
            )
            assert out_c is not None and out_c["gates"]["count"]["state"] == want, (w, arrived)


def test_runbook_gcloud_blocks_run_end_to_end_into_script(tmp_path: Path) -> None:
    """Rule M (finding 13): step 5's LB, journal, comparison, and script blocks compose
    in one shared shell environment without clobbering files, and every read fails closed."""
    bash = shutil.which("bash") or "/bin/bash"
    real_mktemp = shutil.which("mktemp")
    assert real_mktemp, "mktemp is required"

    doc = RUNBOOK.read_text(encoding="utf-8")
    section = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    blocks = [textwrap.dedent(b) for b in re.findall(r"```bash\n(.*?)```", section, flags=re.S)]

    hourly_lb_block = next(b for b in blocks if "EDGE_LB_OUT:-edge_lb.json" in b)
    assert "OTHER_LB_OUT:-other_lb.json" in hourly_lb_block
    window_lb_block = next(b for b in blocks if "window-${i}.json" in b)
    journal_block = next(b for b in blocks if "fastpath edge settle pass total: " in b)
    compare_block = next(b for b in blocks if "COMPARE_OUT:-compare_journal.json" in b)
    script_block = next(b for b in blocks if "scripts/fastpath/settle_weight_gate.py" in b)

    assert "fastpath.settle_differs" in compare_block
    assert "fastpath edge settles total: metric=edge_settles " in compare_block
    assert "11:07:00Z" in compare_block

    work = tmp_path / "e2e"
    work.mkdir()
    sub_tmp = tmp_path / "e2e_tmp"
    sub_tmp.mkdir()
    bin_dir = tmp_path / "e2e_bin"
    bin_dir.mkdir()
    mktemp_log = tmp_path / "e2e_mktemp.log"

    (bin_dir / "mktemp").write_text(
        f"#!/usr/bin/env bash\n"
        f'd="$({real_mktemp} -d "${{TMPDIR:?}}/win.XXXXXX")" || exit 1\n'
        'printf \'%s\\n\' "$d" >> "${MKTEMP_LOG:?}"\n'
        'printf \'%s\\n\' "$d"\n',
        encoding="utf-8",
    )
    (bin_dir / "mktemp").chmod(0o755)

    edge_h1 = [_lb(200, "0.100s", timestamp="2026-12-22T10:15:00Z") for _ in range(50)]
    edge_h2 = [_lb(200, "0.120s", timestamp="2026-12-22T10:45:00Z") for _ in range(50)]
    other_h1 = [_other_lb(200, "0.090s", timestamp="2026-12-22T10:15:00Z") for _ in range(50)]
    other_h2 = [_other_lb(200, "0.110s", timestamp="2026-12-22T10:45:00Z") for _ in range(50)]
    steady_j = _steady_journal(500, 500)
    compare_j = [
        _settle_entry(NODES[0], "p1", START_MS - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "p1", END_MS + 5 * MINUTE + 30_000, totals={"arrived": 600, "same": 600}),
        _settle_entry(NODES[1], "p2", START_MS - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[1], "p2", END_MS + 5 * MINUTE + 30_000, totals={"arrived": 600, "same": 600}),
    ]
    fixtures = {
        "tr-fastpath-edge-backend|2026-12-22T10:00:00Z|2026-12-22T11:00:00Z": edge_h1 + edge_h2,
        "tr-fastpath-edge-backend|2026-12-22T10:00:00Z|2026-12-22T10:30:00Z": edge_h1,
        "tr-fastpath-edge-backend|2026-12-22T10:30:00Z|2026-12-22T11:00:00Z": edge_h2,
        "trusted-router-control-terminal-c1-backend|2026-12-22T10:00:00Z|2026-12-22T11:00:00Z": other_h1 + other_h2,
        "trusted-router-control-terminal-c1-backend|2026-12-22T10:00:00Z|2026-12-22T10:30:00Z": other_h1,
        "trusted-router-control-terminal-c1-backend|2026-12-22T10:30:00Z|2026-12-22T11:00:00Z": other_h2,
        "journal|2026-12-22T09:55:00Z|2026-12-22T11:03:00Z": steady_j,
        "compare|2026-12-22T09:55:00Z|2026-12-22T11:07:00Z": compare_j,
    }
    fixtures_path = tmp_path / "fixtures.json"
    fixtures_path.write_text(json.dumps(fixtures), encoding="utf-8")

    (bin_dir / "gcloud").write_text(
        f"#!{sys.executable}\n"
        "import json, os, re, sys\n"
        "assert sys.argv[1:3] == ['logging', 'read'], sys.argv\n"
        "query = sys.argv[3]\n"
        "assert '--limit=100000' in sys.argv and '--format=json' in sys.argv, sys.argv\n"
        "start = re.search(r'timestamp>=\"([^\"]+)\"', query).group(1)\n"
        "end = re.search(r'timestamp<\"([^\"]+)\"', query).group(1)\n"
        "fixtures = json.loads(open(os.environ['E2E_FIXTURES'], encoding='utf-8').read())\n"
        "if 'fastpath_journal' in query:\n"
        "    assert 'labels.\"unit\"=\"fastpath.service\"' in query, query\n"
        "    if 'fastpath.settle_differs' in query:\n"
        "        assert 'fastpath edge settles total: metric=edge_settles ' in query, query\n"
        "        print(json.dumps(fixtures[f'compare|{start}|{end}']))\n"
        "    else:\n"
        "        assert 'fastpath edge settle pass total: ' in query, query\n"
        "        assert 'fastpath edge settles total: metric=edge_settles ' in query, query\n"
        "        print(json.dumps(fixtures[f'journal|{start}|{end}']))\n"
        "else:\n"
        "    assert 'httpRequest.requestUrl=~\"^https?://[^/?#]+/internal/gateway/settle([?].*)?$\"' in query, query\n"
        "    backend = re.search(r'backend_service_name=\"([^\"]+)\"', query).group(1)\n"
        "    print(json.dumps(fixtures[f'{backend}|{start}|{end}']))\n",
        encoding="utf-8",
    )
    (bin_dir / "gcloud").chmod(0o755)
    (bin_dir / "python3").symlink_to(sys.executable)

    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "TMPDIR": str(sub_tmp),
        "MKTEMP_LOG": str(mktemp_log),
        "E2E_FIXTURES": str(fixtures_path),
    }

    # 1. Run hourly LB reads, journal read, comparison read, and script in ONE shared shell
    # session (even with a leftover OUT=other_lb.json in the environment) to prove files do not collide.
    run_cmd = script_block.replace("scripts/fastpath/settle_weight_gate.py", str(SCRIPT))
    composed = "\n".join([
        "set -e",
        "OUT=other_lb.json",
        hourly_lb_block,
        journal_block,
        compare_block,
        run_cmd,
    ])
    sres = subprocess.run([bash, "-c", composed], cwd=work, env=env, capture_output=True, text=True, check=False)  # noqa: S603
    assert sres.returncode == 0, sres.stdout + sres.stderr
    hour_report = json.loads(sres.stdout)
    assert hour_report["gates"]["hard"]["state"] == "met"
    assert hour_report["gates"]["front_door"]["state"] == "met"
    assert hour_report["gates"]["unsuccessful"]["state"] == "met"
    assert hour_report["gates"]["slow"]["state"] == "met"
    assert hour_report["gates"]["traffic"]["state"] == "met"
    assert hour_report["gates"]["count"]["state"] == "skipped"
    assert len(json.loads((work / "edge_lb.json").read_text(encoding="utf-8"))) == 100
    assert len(json.loads((work / "other_lb.json").read_text(encoding="utf-8"))) == 100
    assert len(json.loads((work / "journal.json").read_text(encoding="utf-8"))) == len(steady_j)
    assert len(json.loads((work / "compare_journal.json").read_text(encoding="utf-8"))) == len(compare_j)

    # 2. Split-window LB reads (each in its own mktemp -d directory) into the script at pool scope.
    w_edge = subprocess.run(  # noqa: S603
        [bash, "-c", window_lb_block],
        cwd=work,
        env={**env, "BACKEND": "tr-fastpath-edge-backend"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert w_edge.returncode == 0, w_edge.stderr
    edge_win_dir = Path(w_edge.stdout.strip())
    assert edge_win_dir.is_dir()

    w_other = subprocess.run(  # noqa: S603
        [bash, "-c", window_lb_block],
        cwd=work,
        env={**env, "BACKEND": "trusted-router-control-terminal-c1-backend"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert w_other.returncode == 0, w_other.stderr
    other_win_dir = Path(w_other.stdout.strip())
    assert other_win_dir.is_dir() and other_win_dir != edge_win_dir

    pool_res = subprocess.run(  # noqa: S603
        [
            sys.executable,
            str(SCRIPT),
            "--weight",
            "50",
            "--start",
            START_ISO,
            "--end",
            END_ISO,
            "--scope",
            "pool",
            "--nodes",
            ",".join(NODES),
            "--edge-lb",
            *sorted(str(p) for p in edge_win_dir.glob("window-*.json")),
            "--other-lb",
            *sorted(str(p) for p in other_win_dir.glob("window-*.json")),
            "--journal",
            str(work / "journal.json"),
        ],
        cwd=work,
        capture_output=True,
        text=True,
        check=False,
    )
    assert pool_res.returncode == 0, pool_res.stdout + pool_res.stderr
    pool_report = json.loads(pool_res.stdout)
    assert pool_report["edge_lb"]["rows"] == 100
    assert pool_report["other_lb"]["rows"] == 100
    assert pool_report["gates"]["count"]["state"] == "met"
    shutil.rmtree(edge_win_dir)
    shutil.rmtree(other_win_dir)

    # 3. Failing gcloud exits nonzero, prints nothing to stdout, and cleans up window temp dirs.
    fail_bin = tmp_path / "fail_bin"
    fail_bin.mkdir()
    (fail_bin / "gcloud").write_text("#!/usr/bin/env bash\nprintf '[]\\n'\nexit 1\n", encoding="utf-8")
    (fail_bin / "gcloud").chmod(0o755)
    (fail_bin / "mktemp").write_text((bin_dir / "mktemp").read_text(encoding="utf-8"), encoding="utf-8")
    (fail_bin / "mktemp").chmod(0o755)
    fail_tmp = tmp_path / "fail_tmp"
    fail_tmp.mkdir()
    fail_env = {**env, "PATH": f"{fail_bin}:{os.environ['PATH']}", "TMPDIR": str(fail_tmp)}
    for name, block in (
        ("hourly", hourly_lb_block),
        ("window", window_lb_block),
        ("journal", journal_block),
        ("compare", compare_block),
    ):
        sub = tmp_path / f"fail_{name}"
        sub.mkdir()
        fres = subprocess.run([bash, "-c", block], cwd=sub, env=fail_env, capture_output=True, text=True, check=False)  # noqa: S603
        assert fres.returncode != 0 and fres.stdout.strip() == "", (name, fres.returncode, fres.stdout, fres.stderr)
    assert list(fail_tmp.iterdir()) == []
