"""Tests for scripts/fastpath/settle_weight_gate.py and step 5 of docs/runbooks/fastpath-deploy.md."""

from __future__ import annotations

import datetime as dt
import itertools
import json
import math
import os
import re
import shutil
import subprocess
import sys
import textwrap
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from scripts.fastpath import settle_weight_gate as gate

ROOT = Path(__file__).resolve().parents[1]
RUNBOOK = ROOT / "docs" / "runbooks" / "fastpath-deploy.md"
SCRIPT = ROOT / "scripts" / "fastpath" / "settle_weight_gate.py"

START_ISO = "2026-12-22T10:00:00Z"
END_ISO = "2026-12-22T11:00:00Z"
HOUR2_ISO = "2026-12-22T11:00:00Z"
HOUR2_END_ISO = "2026-12-22T12:00:00Z"
MID_ISO = "2026-12-22T10:30:00Z"
MID2_ISO = "2026-12-22T11:30:00Z"
START_MS = gate.parse_utc_ms(START_ISO)
END_MS = gate.parse_utc_ms(END_ISO)
HOUR2_END_MS = gate.parse_utc_ms(HOUR2_END_ISO)
MINUTE = 60_000
HOUR = 60 * MINUTE
NODES = ("tr-fastpath-19", "tr-fastpath-20")
SETTLE_URL = "https://trustedrouter.com/internal/gateway/settle"
EXPECTED_GATES = frozenset({"hard", "comparison", "added", "unsuccessful", "slow", "traffic", "count"})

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


def _pass_entry(
    node: str,
    process: str,
    started_ms: int,
    at_ms: int,
    *,
    added: dict[str, int] | None = None,
    status: dict[str, int] | None = None,
    aborted: int = 0,
    cut: int | None = 0,
    passes: int | None = None,
    last: int = 0,
    timestamp: str | None = "AUTO",
    insert_id: str | None = "AUTO",
) -> dict[str, Any]:
    buckets = {k: (added or {}).get(k, 0) for k in gate.ADDED_BUCKETS}
    total_passes = sum(buckets.values()) if passes is None else passes
    status_map = {"200": total_passes} if status is None else status
    if cut is None:
        totals: dict[str, Any] = {"passes": total_passes, "aborted": aborted, "added": buckets, "status": status_map}
    else:
        totals = {"passes": total_passes, "aborted": aborted, "cut": cut, "added": buckets, "status": status_map}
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


def _start_pass_entry(
    node: str,
    process: str,
    started_ms: int,
    *,
    at_ms: int | None = None,
    cut: int | None = 0,
) -> dict[str, Any]:
    return _pass_entry(
        node,
        process,
        started_ms,
        started_ms if at_ms is None else at_ms,
        added={},
        status={},
        aborted=0,
        cut=cut,
        passes=0,
        last=0,
    )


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


def _differs_entry(
    node: str,
    at_ms: int,
    *,
    auth_id: str = "gwa-test-1",
    timestamp: str | None = "AUTO",
    insert_id: str | None = "AUTO",
) -> dict[str, Any]:
    msg = f"fastpath.settle_differs authorization_id={auth_id} what=answer python=200 members=data"
    entry: dict[str, Any] = {
        "labels": {"compute.googleapis.com/resource_name": node, "unit": "fastpath.service"},
        "jsonPayload": {"MESSAGE": msg},
    }
    if timestamp == "AUTO":
        entry["timestamp"] = _ms_to_iso(at_ms)
    elif timestamp is not None:
        entry["timestamp"] = timestamp
    if insert_id == "AUTO":
        entry["insertId"] = _next_id("jd")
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
    cut_n1: int | None = 0,
    cut_n2: int | None = 0,
    base_passes: int = 100,
    base_arrived: int = 100,
    start_ms: int = START_MS,
    end_ms: int = END_MS,
) -> list[dict[str, Any]]:
    """Build two steady processes covering [start_ms, end_ms) across NODES with
    lines around both wide and narrow boundaries."""
    a1 = passes_n1 if arrived_n1 is None else arrived_n1
    a2 = passes_n2 if arrived_n2 is None else arrived_n2
    started = start_ms - 10 * MINUTE
    wbase = start_ms - 30_000
    nbase = start_ms + 30_000
    nclose = end_ms - 30_000
    wclose = end_ms + 30_000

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

    base_cut_1 = None if cut_n1 is None else 0
    base_cut_2 = None if cut_n2 is None else 0

    return [
        # p1 on NODES[0]: wide baseline, narrow baseline, narrow close, wide close.
        _pass_entry(NODES[0], "p1", started, wbase, added={"le_5ms": base_passes}, cut=base_cut_1),
        _pass_entry(NODES[0], "p1", started, nbase, added={"le_5ms": base_passes}, cut=base_cut_1),
        _pass_entry(
            NODES[0], "p1", started, nclose, added=n1_added, status=n1_status, aborted=aborted_n1, cut=cut_n1
        ),
        _pass_entry(
            NODES[0], "p1", started, wclose, added=n1_added, status=n1_status, aborted=aborted_n1, cut=cut_n1
        ),
        _settle_entry(NODES[0], "p1", wbase, totals={"arrived": base_arrived, "same": base_arrived}, held_back={}),
        _settle_entry(NODES[0], "p1", nbase, totals={"arrived": base_arrived, "same": base_arrived}, held_back={}),
        _settle_entry(
            NODES[0], "p1", nclose, totals={"arrived": base_arrived + a1, "same": base_arrived + a1}, held_back={}
        ),
        _settle_entry(
            NODES[0], "p1", wclose, totals={"arrived": base_arrived + a1, "same": base_arrived + a1}, held_back={}
        ),
        # p2 on NODES[1]
        _pass_entry(NODES[1], "p2", started, wbase, added={"le_5ms": base_passes}, cut=base_cut_2),
        _pass_entry(NODES[1], "p2", started, nbase, added={"le_5ms": base_passes}, cut=base_cut_2),
        _pass_entry(NODES[1], "p2", started, nclose, added={"le_5ms": base_passes + passes_n2}, cut=cut_n2),
        _pass_entry(NODES[1], "p2", started, wclose, added={"le_5ms": base_passes + passes_n2}, cut=cut_n2),
        _settle_entry(NODES[1], "p2", wbase, totals={"arrived": base_arrived, "same": base_arrived}),
        _settle_entry(NODES[1], "p2", nbase, totals={"arrived": base_arrived, "same": base_arrived}),
        _settle_entry(NODES[1], "p2", nclose, totals={"arrived": base_arrived + a2, "same": base_arrived + a2}),
        _settle_entry(NODES[1], "p2", wclose, totals={"arrived": base_arrived + a2, "same": base_arrived + a2}),
    ]


def _steady_compare(
    *,
    start_ms: int = START_MS,
    end_ms: int = END_MS,
    base_differs_n1: int = 0,
    close_differs_n1: int = 0,
    close_at_n1: int | None = None,
) -> list[dict[str, Any]]:
    close_1 = end_ms + 5 * MINUTE + 30_000 if close_at_n1 is None else close_at_n1
    close_2 = end_ms + 5 * MINUTE + 30_000
    t_base_1 = {"arrived": 100 + base_differs_n1, "same": 100}
    if base_differs_n1:
        t_base_1["differs"] = base_differs_n1
    t_close_1 = {"arrived": 600 + close_differs_n1, "same": 600}
    if close_differs_n1:
        t_close_1["differs"] = close_differs_n1
    return [
        _settle_entry(NODES[0], "p1", start_ms - 30_000, totals=t_base_1, held_back={}),
        _settle_entry(NODES[0], "p1", close_1, totals=t_close_1, held_back={}),
        _settle_entry(NODES[1], "p2", start_ms - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[1], "p2", close_2, totals={"arrived": 600, "same": 600}),
    ]


def _run_gate(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    *,
    weight: int = 50,
    scope: str = "pool",
    start: str = START_ISO,
    end: str = END_ISO,
    nodes: str = ",".join(NODES),
    edge_lb: list[dict[str, Any]] | dict[str, list[dict[str, Any]]] | None = None,
    other_lb: list[dict[str, Any]] | dict[str, list[dict[str, Any]]] | None = None,
    journal: list[dict[str, Any]] | None = None,
    compare: list[dict[str, Any]] | None | str = "AUTO",
    extra_args: list[str] | None = None,
) -> tuple[int, dict[str, Any] | None, str]:
    start_ms_val = gate.parse_utc_ms(start) if gate.UTC_ISO_RE.fullmatch(start) else START_MS
    end_ms_val = gate.parse_utc_ms(end) if gate.UTC_ISO_RE.fullmatch(end) else END_MS
    if end_ms_val > start_ms_val and (end_ms_val - start_ms_val) % HOUR == 0:
        default_hours = [_ms_to_iso(start_ms_val + k * HOUR) for k in range((end_ms_val - start_ms_val) // HOUR)]
    else:
        default_hours = [START_ISO]

    def write_lb_map(
        prefix: str,
        raw: list[dict[str, Any]] | dict[str, list[dict[str, Any]]] | None,
        default_fn: Any,
    ) -> list[str]:
        if isinstance(raw, dict):
            items = list(raw.items())
        elif raw is None:
            items = [(default_hours[0], [default_fn(timestamp=_ms_to_iso(gate.parse_utc_ms(default_hours[0]) + 30 * MINUTE)) for _ in range(100)])]
            for h in default_hours[1:]:
                items.append((h, []))
        else:
            items = [(default_hours[0], raw)] + [(h, []) for h in default_hours[1:]]
        specs: list[str] = []
        for idx, (hour_key, entries) in enumerate(items):
            p = tmp_path / f"{prefix}_{idx}.json"
            p.write_text(json.dumps(entries), encoding="utf-8")
            specs.append(f"{hour_key}={p}")
        return specs

    edge_specs = write_lb_map("edge_lb", edge_lb, _lb)
    other_specs = write_lb_map("other_lb", other_lb, _other_lb)
    journal_path = tmp_path / "journal.json"
    journal_path.write_text(
        json.dumps(_steady_journal(start_ms=start_ms_val, end_ms=end_ms_val) if journal is None else journal),
        encoding="utf-8",
    )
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
        *edge_specs,
        "--other-lb",
        *other_specs,
        "--journal",
        str(journal_path),
    ]
    if compare == "AUTO":
        if weight > 0 and scope == "hour":
            cmp_path = tmp_path / "compare.json"
            cmp_path.write_text(
                json.dumps(_steady_compare(start_ms=start_ms_val, end_ms=end_ms_val)),
                encoding="utf-8",
            )
            argv.extend(["--compare", str(cmp_path)])
    elif compare is not None:
        cmp_path = tmp_path / "compare.json"
        cmp_path.write_text(json.dumps(compare), encoding="utf-8")
        argv.extend(["--compare", str(cmp_path)])
    if extra_args:
        argv.extend(extra_args)
    code = gate.main(argv)
    captured = capsys.readouterr()
    if captured.out.strip():
        return code, json.loads(captured.out), captured.err
    return code, None, captured.err


def test_gate_set_removed_gates_and_materiality_wording(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Rule 1: only hard, comparison, added, unsuccessful, slow, traffic, and count exist;
    typical, front_door, answers, and --reference-lb are removed; step 5 materiality matches."""
    # Every (weight, scope) combination produces exactly the seven gate keys.
    for w in (0, 1, 5, 50, 100):
        for sc in ("hour", "pool"):
            other_entries = [] if w == 100 else [_other_lb() for _ in range(100)]
            passes_n1 = 2800 if w == 100 else 500
            code, out, _ = _run_gate(
                tmp_path,
                capsys,
                weight=w,
                scope=sc,
                other_lb=other_entries,
                journal=_steady_journal(passes_n1, 500),
            )
            assert out is not None, (w, sc)
            assert set(out["gates"]) == EXPECTED_GATES
            for dropped in ("typical", "front_door", "answers", "latency", "tail", "adverse"):
                assert dropped not in out["gates"]
            assert "reference_lb" not in out
            if w == 0:
                assert code == 0
                assert out["gates"]["hard"]["state"] == "met"
                for g in ("comparison", "added", "unsuccessful", "slow", "traffic", "count"):
                    assert out["gates"][g]["state"] == "skipped", (w, sc, g)
            elif sc == "hour":
                assert code == 0
                assert out["gates"]["hard"]["state"] == "met"
                assert out["gates"]["comparison"]["state"] == "met"
                for g in ("added", "unsuccessful", "slow", "traffic", "count"):
                    assert out["gates"][g]["state"] == "skipped", (w, sc, g)
            else:
                assert out["gates"]["hard"]["state"] == "met"
                assert out["gates"]["comparison"]["state"] == "skipped"
                assert out["gates"]["added"]["state"] == "met"
                if w == 100:
                    assert code == 0
                    assert out["gates"]["unsuccessful"]["state"] == "skipped"
                    assert out["gates"]["slow"]["state"] == "skipped"
                    assert out["gates"]["traffic"]["state"] == "met"
                    assert out["gates"]["count"]["state"] == "met"
                else:
                    assert out["gates"]["unsuccessful"]["state"] != "skipped"
                    assert out["gates"]["slow"]["state"] != "skipped"
                    assert out["gates"]["traffic"]["state"] != "skipped"
                    assert out["gates"]["count"]["state"] != "skipped"

    # Removed CLI flags fail argument parsing.
    for flag in ("--reference-lb", "--reference-start", "--reference-end"):
        with pytest.raises(SystemExit) as exc_info:
            gate.main([
                "--weight", "100", "--start", START_ISO, "--end", END_ISO, "--scope", "pool",
                "--nodes", ",".join(NODES), "--edge-lb", f"{START_ISO}=a.json",
                "--other-lb", f"{START_ISO}=b.json", "--journal", "j.json", flag, "x",
            ])
        assert exc_info.value.code == 2

    # Materiality paragraph in step 5 matches Rule 1 and drops old gates.
    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    flat = " ".join(step5.split())
    for required in (
        "defaultSettleBeforeTerminal",
        "Time the edge adds before or around Python matters to a caller only by making the gateway give up, which the `unsuccessful` gate reads, and by the edge's own added time, which `added` reads exactly.",
        "The answers are Python's own while the edge passes settles through (step 11, when the edge answers, has its own gates).",
        "any settle the edge itself fails, cuts, throttles or leaves unanswered (stops the step)",
        "added time of more than 25 ms on more than one settle in ten, more than 100 ms on more than one in a hundred, more than 250 ms on more than one in 500, or more than a second on more than one",
        "unsuccessful answers (rejections, failures and caller disconnects) or successes of a second or more, each more than one point above the direct path's share",
        "a traffic share outside half to one and a half times the weight at 1 and 5, outside 40 to 60 percent at 50, and more than 1 percent on the direct path at 100",
        "and any difference in the comparison.",
    ):
        assert required in flat, required
    for forbidden in ("`typical`", "`front_door`", "`answers`", "--reference-lb", "typical latency of a quick 200", "share answered 202"):
        assert forbidden not in flat, forbidden


def test_holding_rules_and_no_hourly_statistical_gates(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Rule 2 (finding 5): no hourly statistical gate remains; hour reads only hard and
    comparison; pool reads every hour until met, missed, or 24 hours."""
    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    flat = " ".join(step5.split())
    for required in (
        "each hour, `hard` and `comparison` are read, and either failing (`stop`, exit `4`) stops the step at once",
        "The pool, from the step's start to the latest hour's end, is read every hour",
        "it fails at once when a pool gate is missed (exit `1`)",
        "and it fails when still not met 24 hours after its start.",
        "No hourly statistical gate remains.",
    ):
        assert required in flat, required
    assert "three hours running" not in flat
    assert "1,000 settles (`arrived`) have arrived since it was applied or 24 hours" not in flat

    # An hour with poor added latency, poor traffic share, and slow calls STILL exits 0
    # on --scope hour (only hard and comparison are read), and misses on --scope pool.
    bad_pool_edge = [_lb(200, "1.500s") for _ in range(40)] + [_lb(200, "0.100s") for _ in range(60)]
    bad_pool_j = _steady_journal(50, 0, added_n1={"le_5ms": 0, "le_250ms": 50})
    code_h, out_h, _ = _run_gate(
        tmp_path, capsys, weight=50, scope="hour", edge_lb=bad_pool_edge, journal=bad_pool_j
    )
    assert code_h == 0 and out_h is not None
    assert out_h["gates"]["hard"]["state"] == "met"
    assert out_h["gates"]["comparison"]["state"] == "met"
    for g in ("added", "unsuccessful", "slow", "traffic", "count"):
        assert out_h["gates"][g]["state"] == "skipped"

    code_p, out_p, _ = _run_gate(
        tmp_path, capsys, weight=50, scope="pool", edge_lb=bad_pool_edge, journal=bad_pool_j
    )
    assert code_p == 1 and out_p is not None
    assert out_p["gates"]["added"]["state"] == "missed"
    assert out_p["gates"]["slow"]["state"] == "missed"

    # Finding 5: at weight 100, a healthy 1,000-pass hour 1 is not_met on pool (holds),
    # and pooling 3 healthy 1,000-pass hours (3,000 passes, 0 direct) exits 0.
    code_h1, out_h1, _ = _run_gate(
        tmp_path,
        capsys,
        weight=100,
        scope="pool",
        edge_lb=[_lb() for _ in range(100)],
        other_lb=[],
        journal=_steady_journal(500, 500),
    )
    assert code_h1 == 3 and out_h1 is not None
    assert out_h1["gates"]["traffic"]["state"] == "not_met"

    h3_end = _ms_to_iso(START_MS + 3 * HOUR)
    h3_edge = {
        START_ISO: [_lb(timestamp=MID_ISO) for _ in range(100)],
        _ms_to_iso(START_MS + HOUR): [_lb(timestamp=_ms_to_iso(START_MS + HOUR + 30 * MINUTE)) for _ in range(100)],
        _ms_to_iso(START_MS + 2 * HOUR): [_lb(timestamp=_ms_to_iso(START_MS + 2 * HOUR + 30 * MINUTE)) for _ in range(100)],
    }
    h3_other = {h: [] for h in h3_edge}
    code_h3, out_h3, _ = _run_gate(
        tmp_path,
        capsys,
        weight=100,
        scope="pool",
        start=START_ISO,
        end=h3_end,
        edge_lb=h3_edge,
        other_lb=h3_other,
        journal=_steady_journal(1500, 1500, start_ms=START_MS, end_ms=START_MS + 3 * HOUR),
    )
    assert code_h3 == 0 and out_h3 is not None
    assert out_h3["gates"]["traffic"]["state"] == "met"
    assert out_h3["gates"]["count"]["state"] == "met"


def test_wide_overcounts_with_narrow_passes_for_added_and_traffic(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Rule 3 (finding 1): added reads over-counts wide and bounds them by narrow passes;
    count and traffic use narrow counts."""
    started = START_MS - 10 * MINUTE
    p2 = _steady_journal(500, 500)[8:]

    # Finding 1: 101 of 1,000 narrow passes add 40 ms (le_50ms), and 10 extra healthy
    # passes finish after E before the closing snapshot (wide passes = 1010, narrow = 1000).
    # Allowance uses narrow passes (1000 // 10 == 100), so 101 > 100 misses added.
    p1_f1 = [
        _pass_entry(NODES[0], "p1", started, START_MS - 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "p1", started, END_MS - 30_000, added={"le_5ms": 499, "le_50ms": 101}),
        _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 509, "le_50ms": 101}),
        _settle_entry(NODES[0], "p1", START_MS - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "p1", START_MS + 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "p1", END_MS - 30_000, totals={"arrived": 600, "same": 600}),
        _settle_entry(NODES[0], "p1", END_MS + 30_000, totals={"arrived": 610, "same": 610}),
    ]
    code_f1, out_f1, _ = _run_gate(tmp_path, capsys, weight=50, scope="pool", journal=p1_f1 + p2)
    assert code_f1 == 1 and out_f1 is not None
    assert out_f1["totals"]["passes"] == 1010
    assert out_f1["totals"]["narrow_passes"] == 1000
    assert out_f1["totals"]["over_25ms"] == 101
    assert out_f1["gates"]["added"]["passes"] == 1000
    assert out_f1["gates"]["added"]["over_25ms_max"] == 100
    assert out_f1["gates"]["added"]["state"] == "missed"

    # With 100 over_25ms against 1000 narrow passes, added is met.
    p1_ok = list(p1_f1)
    p1_ok[2] = _pass_entry(NODES[0], "p1", started, END_MS - 30_000, added={"le_5ms": 500, "le_50ms": 100})
    p1_ok[3] = _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 510, "le_50ms": 100})
    code_ok, out_ok, _ = _run_gate(tmp_path, capsys, weight=50, scope="pool", journal=p1_ok + p2)
    assert code_ok == 0 and out_ok is not None
    assert out_ok["gates"]["added"]["state"] == "met"

    # Traffic uses narrow passes, not wide passes: at weight 100 with Q=0 (D_hi=28,
    # needs narrow_passes >= 2772), 2771 narrow passes + 10 post-E passes (wide 2781) is not_met.
    p1_traf = [
        _pass_entry(NODES[0], "p1", started, START_MS - 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "p1", started, END_MS - 30_000, added={"le_5ms": 2371}),
        _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 2381}),
        _settle_entry(NODES[0], "p1", START_MS - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "p1", START_MS + 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "p1", END_MS - 30_000, totals={"arrived": 2371, "same": 2371}),
        _settle_entry(NODES[0], "p1", END_MS + 30_000, totals={"arrived": 2381, "same": 2381}),
    ]
    code_tr, out_tr, _ = _run_gate(
        tmp_path, capsys, weight=100, scope="pool", other_lb=[], journal=p1_traf + p2
    )
    assert code_tr == 3 and out_tr is not None
    assert out_tr["totals"]["passes"] == 2781
    assert out_tr["totals"]["narrow_passes"] == 2771
    assert out_tr["gates"]["traffic"]["passes"] == 2771
    assert out_tr["gates"]["traffic"]["state"] == "not_met"

    # Early regression in [S, S+30s] and late regression in [E-30s, E+30s] are caught wide;
    # narrow arrived of 990 leaves count not_met.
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
    code_er, out_er, _ = _run_gate(tmp_path, capsys, weight=50, scope="pool", journal=early_reg + p2)
    assert code_er == 1 and out_er is not None and out_er["gates"]["added"]["state"] == "missed"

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
    assert out_la["totals"]["arrived"] == 990
    assert out_la["gates"]["count"]["state"] == "not_met"


def test_cuts_counter_wide_stop_and_release_mix_rules(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Rule 4 (finding 2): hard stops when wide cut rose; unrelated disconnects do not excuse
    a cut; caller-caused aborts without cut do not stop hard; mixed cut presence is refused;
    all-without-cut yields hard=not_met."""
    started = START_MS - 10 * MINUTE
    p2 = _steady_journal(500, 500)[8:]

    # Finding 2: a single cut before the first narrow snapshot (S + 30s), with 1,000 healthy
    # passes afterward and even with unrelated LB caller disconnects, stops hard.
    early_cut = [
        _pass_entry(NODES[0], "p1", started, START_MS - 30_000, added={"le_5ms": 100}, cut=0),
        _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={"le_5ms": 101}, aborted=1, cut=1),
        _pass_entry(NODES[0], "p1", started, END_MS - 30_000, added={"le_5ms": 601}, aborted=1, cut=1),
        _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 601}, aborted=1, cut=1),
        _settle_entry(NODES[0], "p1", START_MS - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "p1", START_MS + 30_000, totals={"arrived": 101, "same": 101}),
        _settle_entry(NODES[0], "p1", END_MS - 30_000, totals={"arrived": 601, "same": 601}),
        _settle_entry(NODES[0], "p1", END_MS + 30_000, totals={"arrived": 601, "same": 601}),
    ]
    edge_with_disc = [_lb() for _ in range(100)] + [
        _lb(None, "0.020s", "client_disconnected_before_any_response") for _ in range(5)
    ]
    code_ec, out_ec, _ = _run_gate(
        tmp_path, capsys, weight=50, scope="hour", edge_lb=edge_with_disc, journal=early_cut + p2
    )
    assert code_ec == 4 and out_ec is not None
    assert out_ec["totals"]["cut"] == 1
    assert out_ec["gates"]["hard"]["state"] == "stop"
    assert out_ec["gates"]["hard"]["wide_cut"] == 1

    # A cut after the last narrow snapshot (between E - 30s and E + 30s) also stops hard.
    late_cut = [
        _pass_entry(NODES[0], "p1", started, START_MS - 30_000, added={"le_5ms": 100}, cut=0),
        _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={"le_5ms": 100}, cut=0),
        _pass_entry(NODES[0], "p1", started, END_MS - 30_000, added={"le_5ms": 600}, cut=0),
        _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 601}, status={"200": 600, "none": 1}, cut=1),
        _settle_entry(NODES[0], "p1", START_MS - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "p1", START_MS + 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "p1", END_MS - 30_000, totals={"arrived": 600, "same": 600}),
        _settle_entry(NODES[0], "p1", END_MS + 30_000, totals={"arrived": 601, "same": 601}),
    ]
    code_lc, out_lc, _ = _run_gate(tmp_path, capsys, weight=50, scope="hour", journal=late_cut + p2)
    assert code_lc == 4 and out_lc is not None and out_lc["gates"]["hard"]["state"] == "stop"

    # Pre-existing cut=2 before S that does not rise stays met; rising 2 -> 3 stops hard.
    steady_cut = [
        _pass_entry(NODES[0], "p1", started, START_MS - 30_000, added={"le_5ms": 100}, cut=2),
        _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={"le_5ms": 100}, cut=2),
        _pass_entry(NODES[0], "p1", started, END_MS - 30_000, added={"le_5ms": 600}, cut=2),
        _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 600}, cut=2),
        *early_cut[4:],
    ]
    code_sc, out_sc, _ = _run_gate(tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=steady_cut + p2)
    assert code_sc == 0 and out_sc is not None and out_sc["totals"]["cut"] == 0

    # Caller disconnects (aborted=2 and status none=1, while cut=0) do NOT stop hard even
    # with zero LB disconnect rows (old narrow aborted-plus-none check is removed).
    code_caller, out_caller, _ = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        scope="hour",
        edge_lb=[],
        other_lb=[],
        journal=_steady_journal(3, 0, status_n1={"200": 2, "none": 1}, aborted_n1=2, cut_n1=0),
    )
    assert code_caller == 0 and out_caller is not None
    assert out_caller["gates"]["hard"]["state"] == "met"
    assert "narrow_aborted" not in out_caller["totals"]
    assert "narrow_none" not in out_caller["totals"]

    # Release mix: one node reports cut and the other omits cut -> refused (exit 2).
    mixed_j = _steady_journal(500, 500, cut_n1=0, cut_n2=None)
    code_mix, out_mix, err_mix = _run_gate(tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=mixed_j)
    assert code_mix == 2 and out_mix is None and "cut" in err_mix

    # Pre-#3820 release: NO pass line reports cut -> accepted, hard reads not_met (exit 3).
    no_cut_j = _steady_journal(500, 500, cut_n1=None, cut_n2=None)
    code_nc, out_nc, _ = _run_gate(tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=no_cut_j)
    assert code_nc == 3 and out_nc is not None
    assert out_nc["totals"]["cut"] is None
    assert out_nc["gates"]["hard"]["state"] == "not_met"

    # Even without cut, another hard fault still stops the step (exit 4).
    code_nc_stop, out_nc_stop, _ = _run_gate(
        tmp_path, capsys, weight=0, scope="hour", edge_lb=[_lb(502, "0.100s")], other_lb=[], journal=no_cut_j
    )
    assert code_nc_stop == 4 and out_nc_stop is not None and out_nc_stop["gates"]["hard"]["state"] == "stop"

    # Invalid cut values and monotonicity violations fail the read (exit 2).
    bad_cut_gt = [
        _pass_entry(NODES[0], "p1", started, START_MS - 30_000, added={"le_5ms": 100}, cut=0),
        _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={"le_5ms": 100}, cut=0),
        _pass_entry(NODES[0], "p1", started, END_MS - 30_000, added={"le_5ms": 101}, cut=2),
        _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 101}, cut=2),
        *early_cut[4:],
    ]
    code_bc1, out_bc1, _ = _run_gate(tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=bad_cut_gt + p2)
    assert code_bc1 == 2 and out_bc1 is None

    bad_cut_dec = [
        _pass_entry(NODES[0], "p1", started, START_MS - 30_000, added={"le_5ms": 100}, cut=2),
        _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={"le_5ms": 100}, cut=2),
        _pass_entry(NODES[0], "p1", started, END_MS - 30_000, added={"le_5ms": 105}, cut=1),
        _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 105}, cut=1),
        *early_cut[4:],
    ]
    code_bc2, out_bc2, _ = _run_gate(tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=bad_cut_dec + p2)
    assert code_bc2 == 2 and out_bc2 is None


def test_start_lines_and_unclean_stop_coverage(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Rule 5 (finding 12): every process started in the read writes an all-zero last=0
    start line within 5 s of started_ms; missing start lines or unclean stops fail the read;
    clean restart gaps may be at most 60 s."""
    p2 = _steady_journal()[8:]
    t1 = START_MS + 20 * MINUTE
    t2 = START_MS + 40 * MINUTE
    t3 = END_MS - 30_000

    # Valid restart chain where every process started in the read has its start line.
    chain = [
        _pass_entry(NODES[0], "a", START_MS - 10 * MINUTE, START_MS - 30_000, added={"le_5ms": 50}),
        _pass_entry(NODES[0], "a", START_MS - 10 * MINUTE, START_MS + 30_000, added={"le_5ms": 50}),
        _pass_entry(NODES[0], "a", START_MS - 10 * MINUTE, t1, added={"le_5ms": 200}, last=1),
        _settle_entry(NODES[0], "a", START_MS - 30_000, totals={"arrived": 50, "same": 50}),
        _settle_entry(NODES[0], "a", START_MS + 30_000, totals={"arrived": 50, "same": 50}),
        _settle_entry(NODES[0], "a", t1, totals={"arrived": 200, "same": 200}, last=1),
        _start_pass_entry(NODES[0], "b", t1 + 50_000),
        _pass_entry(NODES[0], "b", t1 + 50_000, t2, added={"le_5ms": 150}, last=1),
        _settle_entry(NODES[0], "b", t2, totals={"arrived": 150, "same": 150}, last=1),
        _start_pass_entry(NODES[0], "c", t2, at_ms=t2 + 5_000),
        _pass_entry(NODES[0], "c", t2, t3, added={"le_5ms": 150}, last=1),
        _settle_entry(NODES[0], "c", t3, totals={"arrived": 150, "same": 150}, last=1),
        _start_pass_entry(NODES[0], "d", t3),
        _pass_entry(NODES[0], "d", t3, END_MS + 30_000, added={"le_5ms": 50}),
        _settle_entry(NODES[0], "d", END_MS + 30_000, totals={"arrived": 50, "same": 50}),
    ]
    code_ok, out_ok, _ = _run_gate(tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=chain + p2)
    assert code_ok == 0 and out_ok is not None
    assert out_ok["totals"]["processes"] == 5
    assert out_ok["totals"]["passes"] == 150 + 150 + 150 + 50 + 500
    assert out_ok["totals"]["narrow_passes"] == 150 + 150 + 150 + 0 + 500
    assert out_ok["totals"]["arrived"] == 150 + 150 + 150 + 0 + 500

    # Finding 12: an intervening process starts inside the 50s gap, writes its start line,
    # serves four bad passes, and dies without last=1 -> refused (exit 2).
    intervening_crash = chain + [_start_pass_entry(NODES[0], "intervening", t1 + 10_000)]
    code_ic, out_ic, _ = _run_gate(
        tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=intervening_crash + p2
    )
    assert code_ic == 2 and out_ic is None

    # Missing start line on process b -> refused.
    no_start_b = [e for i, e in enumerate(chain) if i != 6]
    code_nsb, out_nsb, _ = _run_gate(
        tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=no_start_b + p2
    )
    assert code_nsb == 2 and out_nsb is None

    # Start line 5,001 ms after started_ms -> refused (5,000 ms above passed).
    late_start = list(chain)
    late_start[9] = _start_pass_entry(NODES[0], "c", t2, at_ms=t2 + 5_001)
    code_ls, out_ls, _ = _run_gate(
        tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=late_start + p2
    )
    assert code_ls == 2 and out_ls is None

    # Non-zero first line or last=1 first line is not a valid start line -> refused.
    nonzero_start = list(chain)
    nonzero_start[6] = _pass_entry(NODES[0], "b", t1 + 50_000, t1 + 50_000, added={"le_5ms": 1})
    code_nz, out_nz, _ = _run_gate(
        tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=nonzero_start + p2
    )
    assert code_nz == 2 and out_nz is None

    last_start = list(chain)
    last_start[6] = _pass_entry(NODES[0], "b", t1 + 50_000, t1 + 50_000, added={}, status={}, last=1)
    code_ls1, out_ls1, _ = _run_gate(
        tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=last_start + p2
    )
    assert code_ls1 == 2 and out_ls1 is None

    # Process started at S - 2s whose all-zero start line lands at S + 1s succeeds with baseline 0.
    near_s = [
        _pass_entry(NODES[0], "prev", START_MS - 10 * MINUTE, START_MS - 30_000, added={"le_5ms": 10}, last=1),
        _settle_entry(NODES[0], "prev", START_MS - 30_000, totals={"arrived": 10, "same": 10}, last=1),
        _start_pass_entry(NODES[0], "cur", START_MS - 2_000, at_ms=START_MS + 1_000),
        _pass_entry(NODES[0], "cur", START_MS - 2_000, END_MS - 30_000, added={"le_5ms": 500}),
        _pass_entry(NODES[0], "cur", START_MS - 2_000, END_MS + 30_000, added={"le_5ms": 500}),
        _settle_entry(NODES[0], "cur", START_MS + 30_000, totals={"arrived": 0}),
        _settle_entry(NODES[0], "cur", END_MS - 30_000, totals={"arrived": 500, "same": 500}),
        _settle_entry(NODES[0], "cur", END_MS + 30_000, totals={"arrived": 500, "same": 500}),
    ]
    code_ns, out_ns, _ = _run_gate(tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=near_s + p2)
    assert code_ns == 0 and out_ns is not None and out_ns["totals"]["passes"] == 1000

    # Exact 60s restart gap succeeds; 60,001 ms fails.
    for gap_ms, want in ((60_000, 0), (60_001, 2)):
        gapped = list(chain)
        gapped[6] = _start_pass_entry(NODES[0], "b", t1 + gap_ms)
        gapped[7] = _pass_entry(NODES[0], "b", t1 + gap_ms, t2, added={"le_5ms": 150}, last=1)
        code_g, _, _ = _run_gate(tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=gapped + p2)
        assert code_g == want, gap_ms

    # Process started before S - 5m that stops without last=1 and without a line >= E fails.
    unclean_old = [
        _pass_entry(NODES[0], "old", START_MS - 10 * MINUTE, START_MS - 30_000, added={"le_5ms": 10}, last=0),
        _settle_entry(NODES[0], "old", START_MS - 30_000, totals={"arrived": 10, "same": 10}, last=0),
        _start_pass_entry(NODES[0], "new", START_MS - 20_000),
        _pass_entry(NODES[0], "new", START_MS - 20_000, START_MS + 30_000, added={"le_5ms": 0}),
        _pass_entry(NODES[0], "new", START_MS - 20_000, END_MS - 30_000, added={"le_5ms": 500}),
        _pass_entry(NODES[0], "new", START_MS - 20_000, END_MS + 30_000, added={"le_5ms": 500}),
        _settle_entry(NODES[0], "new", START_MS + 30_000, totals={"arrived": 0}),
        _settle_entry(NODES[0], "new", END_MS - 30_000, totals={"arrived": 500, "same": 500}),
        _settle_entry(NODES[0], "new", END_MS + 30_000, totals={"arrived": 500, "same": 500}),
    ]
    code_uo, out_uo, _ = _run_gate(
        tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=unclean_old + p2
    )
    assert code_uo == 2 and out_uo is None


def test_lb_selection_by_completion_across_overlap_and_boundaries(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Rule 6 (finding 3): LB reads start 30 s before each hour; entries belong to the
    hour holding start + latency (or start when untimed)."""
    # Finding 3: request starts 2 s before S (09:59:58Z) and returns an edge 429 after
    # 3 s (completes at 10:00:01Z) -> selected into hour 10:00 and stops hard.
    edge_f3 = [_lb(429, "3.000s", timestamp="2026-12-22T09:59:58Z")]
    code_f3, out_f3, _ = _run_gate(
        tmp_path, capsys, weight=0, scope="hour", edge_lb=edge_f3, other_lb=[], journal=_steady_journal(0, 0)
    )
    assert code_f3 == 4 and out_f3 is not None
    assert out_f3["edge_lb"]["throttled"] == 1
    assert out_f3["gates"]["hard"]["state"] == "stop"

    # Request starting 2 s before S and completing strictly before S is excluded from hour 10:00.
    # Request starting 2 s before E and completing at exact E is excluded from hour 10:00.
    edge_outside = [
        _lb(429, "1.999999999s", timestamp="2026-12-22T09:59:58Z"),
        _lb(429, "2.000s", timestamp="2026-12-22T10:59:58Z"),
        _lb(200, "0.100s", timestamp="2026-12-22T09:59:30Z"),  # exact H - 30s query boundary, completes before S
    ]
    code_out, out_out, _ = _run_gate(
        tmp_path, capsys, weight=0, scope="hour", edge_lb=edge_outside, other_lb=[], journal=_steady_journal(0, 0)
    )
    assert code_out == 0 and out_out is not None
    assert out_out["edge_lb"]["rows"] == 0

    # Request completing at exact S (start S - 2s, latency 2s) IS selected.
    edge_exact_s = [_lb(429, "2.000s", timestamp="2026-12-22T09:59:58Z")]
    code_es, out_es, _ = _run_gate(
        tmp_path, capsys, weight=0, scope="hour", edge_lb=edge_exact_s, other_lb=[], journal=_steady_journal(0, 0)
    )
    assert code_es == 4 and out_es is not None and out_es["edge_lb"]["rows"] == 1

    # Untimed entry belongs by start: at S - 1s is excluded; at exact S is selected and stops hard.
    code_ut_pre, out_ut_pre, _ = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        scope="hour",
        edge_lb=[_lb(200, None, timestamp="2026-12-22T09:59:59Z")],
        other_lb=[],
        journal=_steady_journal(0, 0),
    )
    assert code_ut_pre == 0 and out_ut_pre is not None and out_ut_pre["edge_lb"]["rows"] == 0

    code_ut_in, out_ut_in, _ = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        scope="hour",
        edge_lb=[_lb(200, None, timestamp=START_ISO)],
        other_lb=[],
        journal=_steady_journal(0, 0),
    )
    assert code_ut_in == 4 and out_ut_in is not None and out_ut_in["edge_lb"]["untimed"] == 1

    # Entry outside [H - 30s, H + 1h) is refused (exit 2).
    for bad_ts in ("2026-12-22T09:59:29.999999999Z", END_ISO):
        code_bad, out_bad, _ = _run_gate(
            tmp_path,
            capsys,
            weight=0,
            scope="hour",
            edge_lb=[_lb(200, "0.100s", timestamp=bad_ts)],
            other_lb=[],
            journal=_steady_journal(0, 0),
        )
        assert code_bad == 2 and out_bad is None, bad_ts

    # Two-hour pool: a request starting at 10:59:50Z with latency 15s (completing at 11:00:05Z)
    # appears in BOTH hour files' 30s overlap with the same insertId, and is selected once (in hour 2).
    cross_id = _next_id("cross")
    cross_entry = _lb(200, "15.000s", timestamp="2026-12-22T10:59:50Z", insert_id=cross_id)
    stay_id = _next_id("stay")
    stay_entry = _lb(200, "5.000s", timestamp="2026-12-22T10:59:50Z", insert_id=stay_id)
    code_2h, out_2h, _ = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        scope="pool",
        start=START_ISO,
        end=HOUR2_END_ISO,
        edge_lb={START_ISO: [cross_entry, stay_entry], HOUR2_ISO: [cross_entry, stay_entry]},
        other_lb={START_ISO: [], HOUR2_ISO: []},
        journal=_steady_journal(0, 0, start_ms=START_MS, end_ms=HOUR2_END_MS),
    )
    assert code_2h == 0 and out_2h is not None
    assert out_2h["edge_lb"]["rows"] == 2
    assert out_2h["edge_lb"]["slow"] == 2

    # If hour 2 drops the cross-boundary overlap entry seen in hour 1, the pool read is refused.
    code_miss_ov, out_miss_ov, _ = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        scope="pool",
        start=START_ISO,
        end=HOUR2_END_ISO,
        edge_lb={START_ISO: [cross_entry, stay_entry], HOUR2_ISO: [stay_entry]},
        other_lb={START_ISO: [], HOUR2_ISO: []},
        journal=_steady_journal(0, 0, start_ms=START_MS, end_ms=HOUR2_END_MS),
    )
    assert code_miss_ov == 2 and out_miss_ov is None


def test_lb_hour_grid_coverage_and_span_length_validation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Rule 7 (finding 9): --edge-lb and --other-lb require contiguous HOUR=FILE coverage
    on the step's hour grid, enforce whole-hour span length (and 1 hour for hour scope),
    allow empty [] files, and refuse files at 100,000 entries."""
    # Finding 9: in a 2-hour pool, omitting one of two direct windows is refused (exit 2).
    code_omit, out_omit, _ = _run_gate(
        tmp_path,
        capsys,
        weight=50,
        scope="pool",
        start=START_ISO,
        end=HOUR2_END_ISO,
        edge_lb={START_ISO: [_lb(timestamp=MID_ISO) for _ in range(50)], HOUR2_ISO: [_lb(timestamp=MID2_ISO) for _ in range(50)]},
        other_lb={START_ISO: [_other_lb(timestamp=MID_ISO) for _ in range(100)]},
        journal=_steady_journal(500, 500, start_ms=START_MS, end_ms=HOUR2_END_MS),
    )
    assert code_omit == 2 and out_omit is None

    # Whole-hour span enforcement and 1-hour limit for --scope hour.
    for sc, s_iso, e_iso in (
        ("hour", START_ISO, "2026-12-22T10:30:00Z"),
        ("pool", START_ISO, "2026-12-22T11:30:00Z"),
        ("hour", START_ISO, HOUR2_END_ISO),
    ):
        code_len, out_len, _ = _run_gate(tmp_path, capsys, weight=0, scope=sc, start=s_iso, end=e_iso, edge_lb=[], other_lb=[])
        assert code_len == 2 and out_len is None, (sc, s_iso, e_iso)

    # Non-top-of-hour step grid (10:17 to 12:17) succeeds on-grid and refuses off-grid.
    g_s = "2026-12-22T10:17:00Z"
    g_h2 = "2026-12-22T11:17:00Z"
    g_e = "2026-12-22T12:17:00Z"
    g_s_ms, g_e_ms = gate.parse_utc_ms(g_s), gate.parse_utc_ms(g_e)
    code_grid_ok, out_grid_ok, _ = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        scope="pool",
        start=g_s,
        end=g_e,
        edge_lb={g_s: [], g_h2: [_lb(timestamp="2026-12-22T11:30:00Z")]},
        other_lb={g_s: [], g_h2: []},
        journal=_steady_journal(0, 0, start_ms=g_s_ms, end_ms=g_e_ms),
    )
    assert code_grid_ok == 0 and out_grid_ok is not None and out_grid_ok["edge_lb"]["rows"] == 1

    code_grid_bad, out_grid_bad, _ = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        scope="pool",
        start=g_s,
        end=g_e,
        edge_lb={g_s: [], "2026-12-22T11:00:00Z": []},
        other_lb={g_s: [], g_h2: []},
        journal=_steady_journal(0, 0, start_ms=g_s_ms, end_ms=g_e_ms),
    )
    assert code_grid_bad == 2 and out_grid_bad is None

    # Duplicate hour, extra hour, and missing "=" in HOUR=FILE are refused.
    empty = tmp_path / "empty.json"
    empty.write_text("[]", encoding="utf-8")
    j_path = tmp_path / "j_grid.json"
    j_path.write_text(json.dumps(_steady_journal(0, 0)), encoding="utf-8")
    for bad_edge_args in (
        [f"{START_ISO}={empty}", f"{START_ISO}={empty}"],
        [f"{START_ISO}={empty}", f"{HOUR2_ISO}={empty}"],
        [str(empty)],
        [f"={empty}"],
        [f"{START_ISO}="],
    ):
        code_ba = gate.main([
            "--weight", "0", "--start", START_ISO, "--end", END_ISO, "--scope", "hour",
            "--nodes", ",".join(NODES), "--edge-lb", *bad_edge_args,
            "--other-lb", f"{START_ISO}={empty}", "--journal", str(j_path),
        ])
        cap = capsys.readouterr()
        assert code_ba == 2 and cap.out == "", bad_edge_args

    # A file holding 100,000 entries fails the read with exit 2.
    full_path = tmp_path / "full.json"
    full_path.write_text("[" + ",".join("{}" for _ in range(100_000)) + "]", encoding="utf-8")
    code_full = gate.main([
        "--weight", "0", "--start", START_ISO, "--end", END_ISO, "--scope", "hour",
        "--nodes", ",".join(NODES), "--edge-lb", f"{START_ISO}={full_path}",
        "--other-lb", f"{START_ISO}={empty}", "--journal", str(j_path),
    ])
    cap_full = capsys.readouterr()
    assert code_full == 2 and cap_full.out == "" and "100000" in cap_full.err


def test_unsuccessful_and_slow_pool_only_2se_met_3se_missed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Rule 8 (finding 6): unsuccessful and slow are pool only, met at d + 2*SE <= 0.01,
    missed at d - 3*SE > 0.01, not_met between; skipped at weight 100."""
    # Finding 6: at weight 1 with 1% slow on both sides, 100 edge + 9,900 direct in hour 1
    # is skipped on hour and not_met on pool; pooling 10 hours (10/1000 vs 990/99000) is met.
    edge_h1 = [_lb(200, "0.100s") for _ in range(10)] + [_lb(200, "1.200s")]
    other_h1 = [_other_lb(200, "0.100s") for _ in range(980)] + [_other_lb(200, "1.200s") for _ in range(99)]
    code_h1_hr, out_h1_hr, _ = _run_gate(
        tmp_path, capsys, weight=1, scope="hour", edge_lb=edge_h1, other_lb=other_h1, journal=_steady_journal(100, 0)
    )
    assert code_h1_hr == 0 and out_h1_hr is not None and out_h1_hr["gates"]["slow"]["state"] == "skipped"

    _, out_h1_pool, _ = _run_gate(
        tmp_path, capsys, weight=1, scope="pool", edge_lb=edge_h1, other_lb=other_h1, journal=_steady_journal(100, 0)
    )
    assert out_h1_pool is not None and out_h1_pool["gates"]["slow"]["state"] == "not_met"

    edge_10h = [_lb(200, "0.100s") for _ in range(99)] + [_lb(200, "1.200s") for _ in range(10)]
    other_10h = [_other_lb(200, "0.100s") for _ in range(9801)] + [_other_lb(200, "1.200s") for _ in range(990)]
    code_10h, out_10h, _ = _run_gate(
        tmp_path, capsys, weight=1, scope="pool", edge_lb=edge_10h, other_lb=other_10h, journal=_steady_journal(1000, 0)
    )
    assert code_10h == 0 and out_10h is not None and out_10h["gates"]["slow"]["state"] == "met"

    # Exact 2*SE met vs 3*SE missed boundaries with n1 = n2 = 10,000, u2 = 0:
    # u1 = 80  -> d + 2*SE = 0.00978 <= 0.01 (met)
    # u1 = 82  -> d + 2*SE = 0.010004 > 0.01 (not_met)
    # u1 = 125 -> d - 2*SE = 0.01028 > 0.01, BUT d - 3*SE = 0.00917 <= 0.01 (not_met under 3*SE!)
    # u1 = 134 -> d - 3*SE = 0.00995 <= 0.01 (not_met)
    # u1 = 135 -> d - 3*SE = 0.01004 > 0.01 (missed)
    def make_edge_with_whole(whole_entries: list[dict[str, Any]], total_all: int = 10_000) -> list[dict[str, Any]]:
        rem = total_all - len(whole_entries)
        q, pad = divmod(rem, 10)
        return (
            [_lb(200, "0.100s") for _ in range(q)]
            + [_lb(200, "0.100s", severity="WARNING") for _ in range(pad)]
            + whole_entries
        )

    other_10k = [_other_lb(200, "0.100s") for _ in range(1000)]
    for u1, want in ((80, "met"), (82, "not_met"), (125, "not_met"), (134, "not_met"), (135, "missed")):
        edge_u = make_edge_with_whole([_lb(400, "0.050s") for _ in range(u1)])
        _, out_u, _ = _run_gate(
            tmp_path, capsys, weight=50, scope="pool", edge_lb=edge_u, other_lb=other_10k, journal=_steady_journal(5000, 5000)
        )
        assert out_u is not None and out_u["gates"]["unsuccessful"]["state"] == want, (u1, out_u["gates"]["unsuccessful"])

        edge_s = make_edge_with_whole([_lb(200, "1.200s") for _ in range(u1)])
        _, out_s, _ = _run_gate(
            tmp_path, capsys, weight=50, scope="pool", edge_lb=edge_s, other_lb=other_10k, journal=_steady_journal(5000, 5000)
        )
        assert out_s is not None and out_s["gates"]["slow"]["state"] == want, (u1, out_s["gates"]["slow"])

    # Slow failures count once under unsuccessful, never under slow; direct 429 is excluded.
    other_base = [_other_lb(200, "0.100s") for _ in range(98)] + [
        _other_lb(429, "0.010s") for _ in range(15)
    ] + [_other_lb(500, "0.200s", "response_sent_by_backend") for _ in range(5)]
    edge_sf = (
        [_lb(200, "0.100s") for _ in range(96)]
        + [_lb(400, "1.500s") for _ in range(20)]
        + [_lb(503, "1.500s") for _ in range(10)]
        + [_lb(None, "0.020s", "client_disconnected_before_any_response") for _ in range(10)]
    )
    _, out_sf, _ = _run_gate(
        tmp_path, capsys, weight=50, scope="pool", edge_lb=edge_sf, other_lb=other_base, journal=_steady_journal(500, 500)
    )
    assert out_sf is not None
    assert out_sf["gates"]["unsuccessful"]["edge_count"] == 40
    assert out_sf["gates"]["unsuccessful"]["other_count"] == 5
    assert out_sf["gates"]["unsuccessful"]["state"] == "missed"
    assert out_sf["gates"]["slow"]["edge_count"] == 0
    assert out_sf["gates"]["slow"]["state"] == "met"


def test_traffic_exact_binomial_bounds_and_bands(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Rule 9 (finding 8): exact binomial bounds D_lo and D_hi from sampled Q and whole W;
    bands checked on pool only."""
    # Verify binomial_direct_bounds against exact Fraction(1, 10) binomial sums for Q = 0..25.
    p = Fraction(1, 10)
    r = Fraction(9, 10)
    alpha = Fraction(1, 20)
    for q in range(26):
        d_lo, d_hi = gate.binomial_direct_bounds(q, 0)
        p_hi = sum(math.comb(d_hi, j) * (p**j) * (r ** (d_hi - j)) for j in range(q + 1))
        p_hi1 = sum(math.comb(d_hi + 1, j) * (p**j) * (r ** (d_hi + 1 - j)) for j in range(q + 1))
        assert p_hi >= alpha > p_hi1, (q, d_hi)
        if q == 0:
            assert d_lo == 0 and d_hi == 28
        else:
            p_lo = sum(math.comb(d_lo, j) * (p**j) * (r ** (d_lo - j)) for j in range(q, d_lo + 1))
            p_lo1 = sum(math.comb(d_lo - 1, j) * (p**j) * (r ** (d_lo - 1 - j)) for j in range(q, d_lo))
            assert p_lo >= alpha > p_lo1, (q, d_lo)
        assert gate.binomial_direct_bounds(q, 7) == (d_lo + 7, d_hi + 7)

    assert gate.binomial_direct_bounds(100, 0) == (850, 1171)
    assert gate.binomial_direct_bounds(900, 0) == (8537, 9483)

    def make_other(q: int, w_rows: int = 0) -> list[dict[str, Any]]:
        return [_other_lb(200, "0.100s") for _ in range(q)] + [
            _other_lb(200, "0.100s", severity="WARNING") for _ in range(w_rows)
        ]

    # Finding 8: at weight 100 with Q=0, W=0 -> D_hi=28, so 2,000 passes is NOT met
    # (needs 99 * 28 = 2,772 passes); 2,771 is not_met, 2,772 is met.
    for p_cnt, q, w_rows, want in (
        (2000, 0, 0, "not_met"),
        (2771, 0, 0, "not_met"),
        (2772, 0, 0, "met"),
        (1088, 0, 11, "missed"),
        (1089, 0, 11, "not_met"),
        (84149, 100, 0, "missed"),  # 99 * 850 = 84150
        (84150, 100, 0, "not_met"),
    ):
        _, out_100, _ = _run_gate(
            tmp_path,
            capsys,
            weight=100,
            scope="pool",
            edge_lb=[_lb() for _ in range(100)],
            other_lb=make_other(q, w_rows),
            journal=_steady_journal(p_cnt, 0),
        )
        assert out_100 is not None and out_100["gates"]["traffic"]["state"] == want, (p_cnt, q, w_rows)

    # Exact met / not_met / missed boundaries for weights 1, 5, 50 on pool:
    # Weight 50 ([40%, 60%]) with Q=100, W=0 -> D_lo=850, D_hi=1171:
    #   lo: 5p >= 2(p + d) -> 3p >= 2d: d_lo=850 -> 566 missed, 567 not_met; d_hi=1171 -> 780 not_met, 781 met
    #   hi: 5p <= 3(p + d) -> 2p <= 3d: d_lo=850 -> 1275 met, 1276 not_met; d_hi=1171 -> 1756 not_met, 1757 missed
    # Weight 1 ([0.5%, 1.5%]) with Q=900, W=0 -> D_lo=8537, D_hi=9483:
    #   lo: 199p >= d: d_lo -> 42 missed, 43 not_met; d_hi -> 47 not_met, 48 met
    #   hi: 197p <= 3d: d_lo -> 130 met, 131 not_met; d_hi -> 144 not_met, 145 missed
    # Weight 5 ([2.5%, 7.5%]) with Q=900, W=0 -> D_lo=8537, D_hi=9483:
    #   lo: 39p >= d: d_lo -> 218 missed, 219 not_met; d_hi -> 243 not_met, 244 met
    #   hi: 37p <= 3d: d_lo -> 692 met, 693 not_met; d_hi -> 768 not_met, 769 missed
    for w, p_cnt, q, w_rows, want in (
        (50, 566, 100, 0, "missed"),
        (50, 567, 100, 0, "not_met"),
        (50, 780, 100, 0, "not_met"),
        (50, 781, 100, 0, "met"),
        (50, 1275, 100, 0, "met"),
        (50, 1276, 100, 0, "not_met"),
        (50, 1756, 100, 0, "not_met"),
        (50, 1757, 100, 0, "missed"),
        (1, 42, 900, 0, "missed"),
        (1, 43, 900, 0, "not_met"),
        (1, 47, 900, 0, "not_met"),
        (1, 48, 900, 0, "met"),
        (1, 130, 900, 0, "met"),
        (1, 131, 900, 0, "not_met"),
        (1, 144, 900, 0, "not_met"),
        (1, 145, 900, 0, "missed"),
        (5, 218, 900, 0, "missed"),
        (5, 219, 900, 0, "not_met"),
        (5, 243, 900, 0, "not_met"),
        (5, 244, 900, 0, "met"),
        (5, 692, 900, 0, "met"),
        (5, 693, 900, 0, "not_met"),
        (5, 768, 900, 0, "not_met"),
        (5, 769, 900, 0, "missed"),
        # Mixed Q and W at weight 50: Q=100, W=100 -> D_lo=950, D_hi=1271 -> 3*950/2 = 1425 met, 1426 not_met.
        (50, 1425, 100, 100, "met"),
        (50, 1426, 100, 100, "not_met"),
    ):
        _, out_t, _ = _run_gate(
            tmp_path,
            capsys,
            weight=w,
            scope="pool",
            edge_lb=[_lb() for _ in range(100)],
            other_lb=make_other(q, w_rows),
            journal=_steady_journal(p_cnt, 0),
        )
        assert out_t is not None and out_t["gates"]["traffic"]["state"] == want, (w, p_cnt, q, out_t["gates"]["traffic"])

    # Traffic is skipped on hour scope at every weight.
    for w in (1, 5, 50, 100):
        _, out_h, _ = _run_gate(
            tmp_path, capsys, weight=w, scope="hour", other_lb=[] if w == 100 else [_other_lb() for _ in range(100)]
        )
        assert out_h is not None and out_h["gates"]["traffic"]["state"] == "skipped"


def test_held_weight_timing_release_restart_wording_and_behavior(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Rule 10 (finding 10): whatever weight is held when the timing release reaches the
    last node of tr-fastpath-edge-backend restarts its measurement at the first hour after
    that node started it; every later step starts at its own apply."""
    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    flat = " ".join(step5.split())
    assert (
        "whatever weight is held when the timing release reaches the last node of `tr-fastpath-edge-backend` "
        "restarts its measurement (hours, pool, count, and 24-hour deadline) at the first hour that begins "
        "after that node started it."
    ) in flat
    assert "Every later step starts at its own apply (the infra apply's `Apply complete`)." in flat
    assert "only the first step applied after the timing release" not in flat

    # While nodes run pre-timing-release lines without cut, weight 1 holds (exit 3);
    # during rollout mix it is refused (exit 2); after restarting on the timing release it passes (exit 0).
    other_w1 = [_other_lb() for _ in range(990)]
    edge_w1 = [_lb() for _ in range(10)]
    c_pre, o_pre, _ = _run_gate(
        tmp_path, capsys, weight=1, scope="pool", edge_lb=edge_w1, other_lb=other_w1,
        journal=_steady_journal(100, 0, cut_n1=None, cut_n2=None),
    )
    assert c_pre == 3 and o_pre is not None and o_pre["gates"]["hard"]["state"] == "not_met"

    c_mix, o_mix, _ = _run_gate(
        tmp_path, capsys, weight=1, scope="pool", edge_lb=edge_w1, other_lb=other_w1,
        journal=_steady_journal(100, 0, cut_n1=0, cut_n2=None),
    )
    assert c_mix == 2 and o_mix is None

    c_post, o_post, _ = _run_gate(
        tmp_path, capsys, weight=1, scope="pool", edge_lb=edge_w1, other_lb=other_w1,
        journal=_steady_journal(100, 0, cut_n1=0, cut_n2=0),
    )
    assert c_post == 0 and o_post is not None and o_post["gates"]["hard"]["state"] == "met"


def test_cross_stream_shutdown_order_validation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Rule 11 (finding 13): per service.go shutdown order, a process's last=1 settles total
    must have at_ms <= its last=1 settle pass total's, with no impossible cross-stream lines."""
    p2 = _steady_journal()[8:]
    started = START_MS - 10 * MINUTE
    t_stop = START_MS + 30 * MINUTE

    def shutdown_journal(
        p_last_at: int | None,
        s_last_at: int | None,
        *,
        extra_pass: list[dict[str, Any]] | None = None,
        extra_settle: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        lines = [
            _pass_entry(NODES[0], "a", started, START_MS - 30_000, added={"le_5ms": 100}),
            _pass_entry(NODES[0], "a", started, START_MS + 30_000, added={"le_5ms": 100}),
            _settle_entry(NODES[0], "a", START_MS - 30_000, totals={"arrived": 100, "same": 100}),
            _settle_entry(NODES[0], "a", START_MS + 30_000, totals={"arrived": 100, "same": 100}),
        ]
        if p_last_at is not None:
            lines.append(_pass_entry(NODES[0], "a", started, p_last_at, added={"le_5ms": 300}, last=1))
        if s_last_at is not None:
            lines.append(_settle_entry(NODES[0], "a", s_last_at, totals={"arrived": 300, "same": 300}, last=1))
        if extra_pass:
            lines.extend(extra_pass)
        if extra_settle:
            lines.extend(extra_settle)
        restart_at = (p_last_at or s_last_at or t_stop) + 1_000
        lines.extend([
            _start_pass_entry(NODES[0], "b", restart_at),
            _pass_entry(NODES[0], "b", restart_at, END_MS - 30_000, added={"le_5ms": 300}),
            _pass_entry(NODES[0], "b", restart_at, END_MS + 30_000, added={"le_5ms": 300}),
            _settle_entry(NODES[0], "b", END_MS - 30_000, totals={"arrived": 300, "same": 300}),
            _settle_entry(NODES[0], "b", END_MS + 30_000, totals={"arrived": 300, "same": 300}),
        ])
        return lines + p2

    # Valid: settles last=1 before or equal to pass last=1.
    for s_at in (t_stop - 2_000, t_stop):
        code_ok, out_ok, _ = _run_gate(
            tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=shutdown_journal(t_stop, s_at)
        )
        assert code_ok == 0 and out_ok is not None, s_at

    # Finding 13: pass last=1 at 10:30, settles last=1 at 10:30+1ms or 10:31 -> refused.
    for s_after in (t_stop + 1, t_stop + MINUTE):
        code_bad, out_bad, _ = _run_gate(
            tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=shutdown_journal(t_stop, s_after)
        )
        assert code_bad == 2 and out_bad is None, s_after

    # Pass last=1 without settles last=1 -> refused.
    code_no_s, out_no_s, _ = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        scope="hour",
        edge_lb=[],
        other_lb=[],
        journal=shutdown_journal(
            t_stop,
            None,
            extra_settle=[_settle_entry(NODES[0], "a", t_stop - 10_000, totals={"arrived": 300, "same": 300}, last=0)],
        ),
    )
    assert code_no_s == 2 and out_no_s is None

    # Settles last=1 before E with a non-final pass line after it (and no pass last=1) -> refused.
    code_nonfinal, out_nonfinal, _ = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        scope="hour",
        edge_lb=[],
        other_lb=[],
        journal=shutdown_journal(
            None,
            t_stop,
            extra_pass=[
                _pass_entry(NODES[0], "a", started, END_MS - 30_000, added={"le_5ms": 300}, last=0),
                _pass_entry(NODES[0], "a", started, END_MS + 30_000, added={"le_5ms": 300}, last=0),
            ],
        ),
    )
    assert code_nonfinal == 2 and out_nonfinal is None

    # Non-final pass line after settles last=1 even when pass last=1 follows -> refused.
    code_mid, out_mid, _ = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        scope="hour",
        edge_lb=[],
        other_lb=[],
        journal=shutdown_journal(
            t_stop + 10_000,
            t_stop,
            extra_pass=[_pass_entry(NODES[0], "a", started, t_stop + 5_000, added={"le_5ms": 300}, last=0)],
        ),
    )
    assert code_mid == 2 and out_mid is None

    # Compare journal settle line after pass last=1 is also refused.
    ok_j = shutdown_journal(t_stop, t_stop)
    bad_cmp = [
        _settle_entry(NODES[0], "a", START_MS - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "a", t_stop + MINUTE, totals={"arrived": 300, "same": 300}, last=1),
        _settle_entry(NODES[0], "b", END_MS + 5 * MINUTE + 30_000, totals={"arrived": 300, "same": 300}),
        _settle_entry(NODES[1], "p2", START_MS - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[1], "p2", END_MS + 5 * MINUTE + 30_000, totals={"arrived": 600, "same": 600}),
    ]
    code_cmp_bad, out_cmp_bad, _ = _run_gate(
        tmp_path, capsys, weight=50, scope="hour", journal=ok_j, compare=bad_cmp
    )
    assert code_cmp_bad == 2 and out_cmp_bad is None


def test_comparison_gate_closing_lines_differs_and_truncation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Rule 12 (finding 14): script reads --compare hourly; requires closing line >= E + 5m
    or last=1 for every active process; refuses truncation at 100,000; stops on differs
    growth or fastpath.settle_differs in span."""
    # Finding 14: at E + 5:00, a process whose latest line is E + 4:30 (or E + 4:59.999)
    # without last=1 fails the read (exit 2); at exact E + 5:00.000 it succeeds.
    for close_at, want_code in (
        (END_MS + 4 * MINUTE + 30_000, 2),
        (END_MS + 5 * MINUTE - 1, 2),
        (END_MS + 5 * MINUTE, 0),
        (END_MS + 5 * MINUTE + 30_000, 0),
    ):
        code, out, _ = _run_gate(
            tmp_path,
            capsys,
            weight=50,
            scope="hour",
            compare=_steady_compare(close_at_n1=close_at),
        )
        assert code == want_code, (close_at, out)
        if want_code == 0:
            assert out is not None and out["gates"]["comparison"]["state"] == "met"
        else:
            assert out is None

    # Truncated --compare file (100,000 entries) fails the read with exit 2.
    edge_p = tmp_path / "cmp_e.json"
    other_p = tmp_path / "cmp_o.json"
    j_p = tmp_path / "cmp_j.json"
    full_cmp = tmp_path / "cmp_full.json"
    edge_p.write_text(json.dumps([_lb()]), encoding="utf-8")
    other_p.write_text(json.dumps([_other_lb()]), encoding="utf-8")
    j_p.write_text(json.dumps(_steady_journal()), encoding="utf-8")
    full_cmp.write_text("[" + ",".join("{}" for _ in range(100_000)) + "]", encoding="utf-8")
    code_trunc = gate.main([
        "--weight", "50", "--start", START_ISO, "--end", END_ISO, "--scope", "hour",
        "--nodes", ",".join(NODES),
        "--edge-lb", f"{START_ISO}={edge_p}",
        "--other-lb", f"{START_ISO}={other_p}",
        "--journal", str(j_p),
        "--compare", str(full_cmp),
    ])
    cap_t = capsys.readouterr()
    assert code_trunc == 2 and cap_t.out == "" and "100000" in cap_t.err

    # Missing --compare at positive weight on hour scope fails the read (exit 2);
    # --compare at weight 0 is refused (exit 2).
    code_miss_cmp, out_miss_cmp, _ = _run_gate(tmp_path, capsys, weight=50, scope="hour", compare=None)
    assert code_miss_cmp == 2 and out_miss_cmp is None

    code_w0_cmp, out_w0_cmp, _ = _run_gate(
        tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], compare=_steady_compare()
    )
    assert code_w0_cmp == 2 and out_w0_cmp is None

    # Empty --compare or missing active process fails the read (exit 2).
    code_empty_cmp, out_empty_cmp, _ = _run_gate(tmp_path, capsys, weight=50, scope="hour", compare=[])
    assert code_empty_cmp == 2 and out_empty_cmp is None

    # differs growing in settles total (even without a fastpath.settle_differs line) stops (exit 4).
    code_dg, out_dg, _ = _run_gate(
        tmp_path,
        capsys,
        weight=50,
        scope="hour",
        compare=_steady_compare(base_differs_n1=0, close_differs_n1=1),
    )
    assert code_dg == 4 and out_dg is not None
    assert out_dg["gates"]["comparison"]["state"] == "stop"
    assert out_dg["gates"]["comparison"]["differs_delta"] == 1

    # Pre-existing differs before S that does not grow stays met; a pre-S fastpath.settle_differs
    # line (in [S - 5m, S) pre-padding) does not spoil the span.
    pre_diff_cmp = _steady_compare(base_differs_n1=2, close_differs_n1=2) + [
        _differs_entry(NODES[0], START_MS - 1_000),
    ]
    code_pre, out_pre, _ = _run_gate(tmp_path, capsys, weight=50, scope="hour", compare=pre_diff_cmp)
    assert code_pre == 0 and out_pre is not None
    assert out_pre["gates"]["comparison"]["state"] == "met"
    assert out_pre["gates"]["comparison"]["differs_delta"] == 0
    assert out_pre["gates"]["comparison"]["differs_lines"] == 0

    # fastpath.settle_differs at exact S or in the 4-minute retry tail (E + 4m) stops (exit 4).
    for diff_at in (START_MS, START_MS + 30 * MINUTE, END_MS + 4 * MINUTE):
        code_dl, out_dl, _ = _run_gate(
            tmp_path,
            capsys,
            weight=50,
            scope="hour",
            compare=_steady_compare() + [_differs_entry(NODES[0], diff_at)],
        )
        assert code_dl == 4 and out_dl is not None, diff_at
        assert out_dl["gates"]["comparison"]["state"] == "stop"
        assert out_dl["gates"]["comparison"]["differs_lines"] == 1

    # Clean stop (last=1) before E + 5m qualifies as closing line, and a new process started
    # after S uses baseline 0 so differs=1 on it stops.
    t_mid = START_MS + 30 * MINUTE
    p2 = _steady_journal()[8:]
    restart_j = [
        _pass_entry(NODES[0], "a", START_MS - 10 * MINUTE, START_MS - 30_000, added={"le_5ms": 50}),
        _pass_entry(NODES[0], "a", START_MS - 10 * MINUTE, START_MS + 30_000, added={"le_5ms": 50}),
        _pass_entry(NODES[0], "a", START_MS - 10 * MINUTE, t_mid, added={"le_5ms": 200}, last=1),
        _settle_entry(NODES[0], "a", START_MS - 30_000, totals={"arrived": 50, "same": 50}),
        _settle_entry(NODES[0], "a", START_MS + 30_000, totals={"arrived": 50, "same": 50}),
        _settle_entry(NODES[0], "a", t_mid, totals={"arrived": 200, "same": 200}, last=1),
        _start_pass_entry(NODES[0], "b", t_mid),
        _pass_entry(NODES[0], "b", t_mid, END_MS - 30_000, added={"le_5ms": 300}),
        _pass_entry(NODES[0], "b", t_mid, END_MS + 30_000, added={"le_5ms": 300}),
        _settle_entry(NODES[0], "b", END_MS - 30_000, totals={"arrived": 300, "same": 300}),
        _settle_entry(NODES[0], "b", END_MS + 30_000, totals={"arrived": 300, "same": 300}),
    ] + p2
    cmp_clean = [
        _settle_entry(NODES[0], "a", START_MS - 30_000, totals={"arrived": 50, "same": 50}),
        _settle_entry(NODES[0], "a", t_mid, totals={"arrived": 200, "same": 200}, last=1),
        _settle_entry(NODES[0], "b", END_MS + 5 * MINUTE + 30_000, totals={"arrived": 300, "same": 300}),
        _settle_entry(NODES[1], "p2", START_MS - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[1], "p2", END_MS + 5 * MINUTE + 30_000, totals={"arrived": 600, "same": 600}),
    ]
    code_rc, out_rc, _ = _run_gate(tmp_path, capsys, weight=50, scope="hour", journal=restart_j, compare=cmp_clean)
    assert code_rc == 0 and out_rc is not None and out_rc["gates"]["comparison"]["state"] == "met"

    cmp_b_diff = list(cmp_clean)
    cmp_b_diff[2] = _settle_entry(
        NODES[0], "b", END_MS + 5 * MINUTE + 30_000, totals={"arrived": 301, "same": 300, "differs": 1}
    )
    code_bd, out_bd, _ = _run_gate(tmp_path, capsys, weight=50, scope="hour", journal=restart_j, compare=cmp_b_diff)
    assert code_bd == 4 and out_bd is not None
    assert out_bd["gates"]["comparison"]["state"] == "stop"
    assert out_bd["gates"]["comparison"]["differs_delta"] == 1


def test_alerts_prefix_covers_all_fastpath_terraform_policies() -> None:
    """Rule 13 (finding 15): step 5 covers every open or opened incident of any policy
    whose name begins 'TR Fast path' (including enabler policies) plus the three gateway policies."""
    infra_dir = ROOT / "infra"
    policy_names: list[str] = []
    for tf_name in ("fastpath_alerts.tf", "fastpath_control_plane_alerts.tf", "fastpath_enabler_alerts.tf"):
        text = (infra_dir / tf_name).read_text(encoding="utf-8")
        found = re.findall(
            r'resource\s+"google_monitoring_alert_policy"[^{]*\{[^{}]*?display_name\s*=\s*"([^"]+)"',
            text,
            flags=re.S,
        )
        assert found, tf_name
        policy_names.extend(found)
    assert any(name.startswith("TR Fast path enabler:") for name in policy_names)
    assert all(name.startswith("TR Fast path") for name in policy_names), policy_names

    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    flat = " ".join(step5.split())
    assert flat.count("any policy whose name begins `TR Fast path`") >= 2
    for gw in (
        "`TR Gateway: settle unavailable surge`",
        "`TR Gateway: billing path 5xx`",
        "`TR Gateway: settle 503 not marked retryable`",
    ):
        assert flat.count(gw) >= 2, gw


def test_lb_classification_matches_sampling_contract(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every LB summary field matches Cloud Logging's sampling contract."""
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
    }
    code, out, _ = _run_gate(
        tmp_path, capsys, weight=0, scope="hour", edge_lb=entries, other_lb=[], journal=_steady_journal(0, 0)
    )
    assert code == 4 and out is not None
    assert out["edge_lb"] == expected

    # Missing severity defaults to DEFAULT (sampled); missing status with response_sent_by_backend
    # still falls in the sampled class for all (counts 10) while staying out of quick_by_status.
    edge_missing = [_lb(200, "0.050s", severity=None), _lb(None, "0.050s", "response_sent_by_backend")]
    summary = gate.summarize_lb(edge_missing)
    assert summary.to_dict()["all"] == 20
    assert summary.to_dict()["quick_by_status"] == {"200": 1}
    assert summary.to_dict()["unanswered"] == [{"details": "response_sent_by_backend", "n": 1}]


def test_cli_and_input_identity_refusals(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Bad timestamps, inverted spans, invalid nodes, malformed JSON, wrong backend,
    wrong route, and duplicate insertIds all refuse the read with exit 2."""
    for kwargs in (
        {"start": "2026-12-22T10:00:00"},
        {"start": "2026-12-22T10:00:00+02:00"},
        {"end": START_ISO},
        {"nodes": ""},
        {"nodes": "tr-fastpath-19,tr-fastpath-19"},
        {"nodes": "tr-fastpath-19,"},
    ):
        code, out, err = _run_gate(tmp_path, capsys, weight=0, scope="hour", **kwargs)  # type: ignore[arg-type]
        assert code == 2 and out is None, (kwargs, out, err)

    empty = tmp_path / "other.json"
    empty.write_text("[]", encoding="utf-8")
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
            "--nodes", ",".join(NODES), "--edge-lb", f"{START_ISO}={bad}",
            "--other-lb", f"{START_ISO}={empty}", "--journal", str(journal),
        ])
        cap = capsys.readouterr()
        assert code == 2 and cap.out == "", (idx, body, cap.out, cap.err)

    dup_id = _next_id("dup")
    for label, overrides in (
        ("dup_in_edge", {"edge_lb": [_lb(insert_id=dup_id), _lb(insert_id=dup_id)]}),
        ("dup_across_edge_other", {"edge_lb": [_lb(insert_id=dup_id)], "other_lb": [_other_lb(insert_id=dup_id)]}),
        ("missing_lb_insert_id", {"edge_lb": [_lb(insert_id=None)]}),
        ("empty_lb_insert_id", {"edge_lb": [_lb(insert_id="")]}),
        ("wrong_edge_backend", {"edge_lb": [_lb(backend=gate.OTHER_BACKEND)]}),
        ("wrong_other_backend", {"other_lb": [_lb(backend=gate.EDGE_BACKEND)]}),
        ("wrong_resource_type", {"edge_lb": [_lb(resource_type="gce_instance")]}),
        ("wrong_path_authorize", {"edge_lb": [_lb(url="https://trustedrouter.com/internal/gateway/authorize")]}),
        ("wrong_path_v1_settle", {"edge_lb": [_lb(url="https://trustedrouter.com/v1/internal/gateway/settle")]}),
        ("wrong_path_trailing_slash", {"edge_lb": [_lb(url="https://trustedrouter.com/internal/gateway/settle/")]}),
        ("missing_url", {"edge_lb": [_lb(url=None)]}),
        ("lb_ts_missing", {"edge_lb": [_lb(timestamp=None)]}),
    ):
        code, out, _ = _run_gate(tmp_path, capsys, weight=0, scope="hour", journal=_steady_journal(0, 0), **overrides)
        assert code == 2 and out is None, label

    # Journal timestamp bounds [S - 5m, E + 3m], duplicate insertId, and unknown node.
    base_j = _steady_journal(0, 0)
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
        code_j, out_j, _ = _run_gate(tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=bad_j)
        assert code_j == 2 and out_j is None, label


def _replace_pass_close(
    journal: list[dict[str, Any]],
    *,
    raw_totals: str | None = None,
    raw_message: str | None = None,
    entry: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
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
                    'totals={"passes":1,"aborted":0,"cut":0,"added":{"le_5ms":1,"le_10ms":0,"le_25ms":0,'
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
            "extra_member",
            lambda j: _replace_pass_close(
                j,
                raw_totals='{"passes":1,"aborted":0,"cut":0,"extra":0,"added":{"le_5ms":1,"le_10ms":0,"le_25ms":0,"le_50ms":0,"le_100ms":0,"le_250ms":0,"le_1s":0,"gt_1s":0},"status":{"200":1}}',
            ),
        ),
        (
            "missing_bucket",
            lambda j: _replace_pass_close(
                j,
                raw_totals='{"passes":1,"aborted":0,"cut":0,"added":{"le_5ms":1,"le_10ms":0,"le_25ms":0,"le_50ms":0,"le_100ms":0,"le_250ms":0,"le_1s":0},"status":{"200":1}}',
            ),
        ),
        (
            "negative_count",
            lambda j: _replace_pass_close(
                j,
                raw_totals='{"passes":1,"aborted":0,"cut":0,"added":{"le_5ms":2,"le_10ms":-1,"le_25ms":0,"le_50ms":0,"le_100ms":0,"le_250ms":0,"le_1s":0,"gt_1s":0},"status":{"200":1}}',
            ),
        ),
        (
            "bool_count",
            lambda j: _replace_pass_close(
                j,
                raw_totals='{"passes":true,"aborted":0,"cut":0,"added":{"le_5ms":1,"le_10ms":0,"le_25ms":0,"le_50ms":0,"le_100ms":0,"le_250ms":0,"le_1s":0,"gt_1s":0},"status":{"200":1}}',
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
            "cut_exceeds_passes",
            lambda j: _replace_pass_close(
                j,
                entry=_pass_entry(NODES[0], "p1", START_MS - 10 * MINUTE, END_MS + 30_000, added={"le_5ms": 1}, status={"200": 1}, cut=2),
            ),
        ),
        (
            "status_key_invalid",
            lambda j: _replace_pass_close(
                j,
                entry=_pass_entry(NODES[0], "p1", START_MS - 10 * MINUTE, END_MS + 30_000, added={"le_5ms": 1}, status={"NONE": 1}),
            ),
        ),
        (
            "duplicate_key_in_totals",
            lambda j: _replace_pass_close(
                j,
                raw_totals='{"passes":1,"aborted":0,"cut":0,"added":{"le_5ms":1,"le_10ms":0,"le_25ms":0,"le_50ms":0,"le_100ms":0,"le_250ms":0,"le_1s":0,"gt_1s":0},"status":{"200":1,"200":0}}',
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
    """Every malformed pass-total or settle-total line fails the read with exit 2."""
    valid_journal = _steady_journal(1, 1, base_passes=0, base_arrived=0)
    code_ok, _, _ = _run_gate(tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=valid_journal)
    assert code_ok == 0
    bad_journal = mutate(valid_journal)
    code, out, _ = _run_gate(tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=bad_journal)
    assert code == 2 and out is None, case


def test_journal_monotonicity_delta_and_final_settle_totals(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Decreasing counters, impossible rises, process-set mismatch, or incomplete final
    settle totals fail the read with exit 2."""
    started = START_MS - 10 * MINUTE
    p2 = _steady_journal()[8:]
    base_s = [
        _settle_entry(NODES[0], "p1", START_MS - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "p1", START_MS + 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "p1", END_MS - 30_000, totals={"arrived": 101, "same": 101}),
        _settle_entry(NODES[0], "p1", END_MS + 30_000, totals={"arrived": 101, "same": 101}),
    ]

    # Aborted rise exceeding passes rise is refused.
    bad_aborted = [
        _pass_entry(NODES[0], "p1", started, START_MS - 30_000, added={"le_5ms": 100}, aborted=0),
        _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={"le_5ms": 100}, aborted=0),
        _pass_entry(NODES[0], "p1", started, END_MS - 30_000, added={"le_5ms": 101}, aborted=2),
        _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 101}, aborted=2),
        *base_s,
    ]
    code_ba, out_ba, _ = _run_gate(tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=bad_aborted + p2)
    assert code_ba == 2 and out_ba is None

    # Status rise exceeding passes rise is refused.
    empty_added = {b: 0 for b in gate.ADDED_BUCKETS}
    prev_ln = gate.PassLine(NODES[0], "p1", started, False, START_MS, 100, 0, 0, {**empty_added, "le_5ms": 100}, {"200": 100})
    cur_bad_status = gate.PassLine(
        NODES[0], "p1", started, False, START_MS + MINUTE, 101, 0, 0, {**empty_added, "le_5ms": 101}, {"200": 102}
    )
    with pytest.raises(gate.Refused, match=r"status\.200 rose"):
        gate._validate_pass_series("p1", [prev_ln, cur_bad_status])

    # Final settle total with unended arrivals is refused; exact ends (including differs) accepted.
    t_mid = START_MS + 30 * MINUTE

    def stop_j(final_totals: dict[str, int]) -> list[dict[str, Any]]:
        return [
            _pass_entry(NODES[0], "a", started, START_MS - 30_000, added={"le_5ms": 100}),
            _pass_entry(NODES[0], "a", started, START_MS + 30_000, added={"le_5ms": 100}),
            _pass_entry(NODES[0], "a", started, t_mid, added={"le_5ms": 500}, last=1),
            _settle_entry(NODES[0], "a", START_MS - 30_000, totals={"arrived": 100, "same": 100}),
            _settle_entry(NODES[0], "a", START_MS + 30_000, totals={"arrived": 100, "same": 100}),
            _settle_entry(NODES[0], "a", t_mid, totals=final_totals, last=1),
            _start_pass_entry(NODES[0], "b", t_mid),
            _pass_entry(NODES[0], "b", t_mid, END_MS - 30_000, added={"le_5ms": 100}),
            _pass_entry(NODES[0], "b", t_mid, END_MS + 30_000, added={"le_5ms": 100}),
            _settle_entry(NODES[0], "b", END_MS - 30_000, totals={"arrived": 100, "same": 100}),
            _settle_entry(NODES[0], "b", END_MS + 30_000, totals={"arrived": 100, "same": 100}),
        ] + p2

    c_inc, o_inc, _ = _run_gate(
        tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=stop_j({"arrived": 500, "same": 499})
    )
    assert c_inc == 2 and o_inc is None

    c_ok, _, _ = _run_gate(
        tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=stop_j({"arrived": 500, "same": 499, "differs": 1})
    )
    assert c_ok == 0


def test_hard_gate_stop_conditions_and_exit_code_precedence(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Hard gate stops on untimed, odd, edge non-503 failure, edge throttle, bad details,
    direct balancer failure, and odd pass-total statuses; exit code precedence is 4 > 1 > 3 > 0."""
    code_ok, out_ok, _ = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        scope="hour",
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
        journal=_steady_journal(0, 0),
    )
    assert code_ok == 0 and out_ok is not None and out_ok["gates"]["hard"]["state"] == "met"

    stop_cases: list[tuple[str, dict[str, Any]]] = [
        ("edge_untimed", {"edge_lb": [_lb(200, None)]}),
        ("edge_odd", {"edge_lb": [_lb(302, "0.050s")]}),
        ("other_untimed", {"other_lb": [_other_lb(200, None)]}),
        ("other_odd", {"other_lb": [_other_lb(204, "0.050s")]}),
        ("edge_502", {"edge_lb": [_lb(502, "0.100s", "response_sent_by_backend")]}),
        ("edge_502_disconnect", {"edge_lb": [_lb(502, "0.100s", "client_disconnected_after_partial_response")]}),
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
        code, out, _ = _run_gate(tmp_path, capsys, weight=0, scope="hour", **call_kwargs)
        assert code == 4 and out is not None and out["gates"]["hard"]["state"] == "stop", label

    # Precedence: stop (4) > missed (1) > not_met (3) > met (0).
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
    assert out_stop["gates"]["added"]["state"] == "missed"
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
    assert out_miss["gates"]["added"]["state"] == "missed"
    assert out_miss["gates"]["count"]["state"] == "not_met"


def test_added_and_count_gate_boundaries(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Exact floor bounds on added and exact count minimums at pool scope, plus zero-pass rule."""
    # Zero narrow passes at positive weight makes all pool gates not_met (exit 3).
    code_z, out_z, _ = _run_gate(
        tmp_path, capsys, weight=50, scope="pool", edge_lb=[], other_lb=[_other_lb() for _ in range(100)],
        journal=_steady_journal(0, 0),
    )
    assert code_z == 3 and out_z is not None
    for name in ("added", "unsuccessful", "slow", "traffic", "count"):
        assert out_z["gates"][name]["state"] == "not_met", name

    for label, added_n1, want in (
        ("over_25_met", {"le_5ms": 400, "le_50ms": 100}, "met"),
        ("over_25_missed", {"le_5ms": 399, "le_50ms": 101}, "missed"),
        ("over_100_met", {"le_5ms": 490, "le_250ms": 10}, "met"),
        ("over_100_missed", {"le_5ms": 489, "le_250ms": 11}, "missed"),
        ("over_250_met", {"le_5ms": 498, "le_1s": 2}, "met"),
        ("over_250_missed", {"le_5ms": 497, "le_1s": 3}, "missed"),
        ("over_1s_met", {"le_5ms": 499, "gt_1s": 1}, "met"),
        ("over_1s_missed", {"le_5ms": 498, "gt_1s": 2}, "missed"),
    ):
        code, out, _ = _run_gate(
            tmp_path, capsys, weight=50, scope="pool", journal=_steady_journal(500, 500, added_n1=added_n1)
        )
        assert out is not None and out["gates"]["added"]["state"] == want, label
        assert code == (0 if want == "met" else 1), label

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
            scope="pool",
            journal=_steady_journal(passes, 0, added_n1={"le_5ms": passes - count, bucket: count}),
        )
        assert out_f is not None and out_f["gates"]["added"]["state"] == want, (passes, bucket, count)

    for w, minimum in ((1, 100), (5, 500), (50, 1000), (100, 1000)):
        for arrived, want in ((minimum - 1, "not_met"), (minimum, "met")):
            _, out_c, _ = _run_gate(
                tmp_path,
                capsys,
                weight=w,
                scope="pool",
                other_lb=[] if w == 100 else [_other_lb() for _ in range(100)],
                journal=_steady_journal(1000, 1000, arrived_n1=arrived, arrived_n2=0),
            )
            assert out_c is not None and out_c["gates"]["count"]["state"] == want, (w, arrived)


def test_runbook_gcloud_blocks_run_end_to_end_into_script(tmp_path: Path) -> None:
    """Step 5's LB (with 30s overlap and distinct hourly files), journal, comparison, and
    script blocks run end-to-end for both single-hour and multi-hour pools, and fail closed."""
    bash = shutil.which("bash") or "/bin/bash"

    doc = RUNBOOK.read_text(encoding="utf-8")
    section = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    blocks = [textwrap.dedent(b) for b in re.findall(r"```bash\n(.*?)```", section, flags=re.S)]

    hourly_lb_block = next(b for b in blocks if "EDGE_LB_OUT:-edge_lb_${tag}.json" in b)
    assert "OTHER_LB_OUT:-other_lb_${tag}.json" in hourly_lb_block
    journal_block = next(b for b in blocks if "fastpath edge settle pass total: " in b)
    compare_block = next(b for b in blocks if "COMPARE_OUT:-compare_journal.json" in b)
    script_block = next(b for b in blocks if "scripts/fastpath/settle_weight_gate.py" in b)

    assert "fastpath.settle_differs" in compare_block
    assert "fastpath edge settles total: metric=edge_settles " in compare_block
    assert "11:07:00Z" in compare_block
    assert "--compare compare_journal.json" in script_block

    work = tmp_path / "e2e"
    work.mkdir()
    bin_dir = tmp_path / "e2e_bin"
    bin_dir.mkdir()

    # Hour 1 (10:00-11:00) and Hour 2 (11:00-12:00) with a cross-boundary entry in the 30s overlap.
    cross_id = _next_id("e2e-cross")
    cross_entry = _lb(200, "0.500s", timestamp="2026-12-22T10:59:59.800Z", insert_id=cross_id)
    edge_h1 = [_lb(200, "0.100s", timestamp="2026-12-22T10:15:00Z") for _ in range(50)] + [cross_entry]
    edge_h2 = [cross_entry] + [_lb(200, "0.120s", timestamp="2026-12-22T11:45:00Z") for _ in range(49)]
    other_h1 = [_other_lb(200, "0.090s", timestamp="2026-12-22T10:15:00Z") for _ in range(50)]
    other_h2 = [_other_lb(200, "0.110s", timestamp="2026-12-22T11:45:00Z") for _ in range(50)]
    j_h1 = _steady_journal(500, 500, start_ms=START_MS, end_ms=END_MS)
    cmp_h1 = _steady_compare(start_ms=START_MS, end_ms=END_MS)
    j_pool = _steady_journal(500, 500, start_ms=START_MS, end_ms=HOUR2_END_MS)
    cmp_pool = _steady_compare(start_ms=START_MS, end_ms=HOUR2_END_MS)

    fixtures = {
        "tr-fastpath-edge-backend|2026-12-22T09:59:30Z|2026-12-22T11:00:00Z": edge_h1,
        "tr-fastpath-edge-backend|2026-12-22T10:59:30Z|2026-12-22T12:00:00Z": edge_h2,
        "trusted-router-control-terminal-c1-backend|2026-12-22T09:59:30Z|2026-12-22T11:00:00Z": other_h1,
        "trusted-router-control-terminal-c1-backend|2026-12-22T10:59:30Z|2026-12-22T12:00:00Z": other_h2,
        "journal|2026-12-22T09:55:00Z|2026-12-22T11:03:00Z": j_h1,
        "compare|2026-12-22T09:55:00Z|2026-12-22T11:07:00Z": cmp_h1,
        "journal|2026-12-22T09:55:00Z|2026-12-22T12:03:00Z": j_pool,
        "compare|2026-12-22T09:55:00Z|2026-12-22T12:07:00Z": cmp_pool,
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
        "E2E_FIXTURES": str(fixtures_path),
    }

    # 1. Single-hour runbook blocks compose in ONE shared shell session without colliding.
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
    assert hour_report["gates"]["comparison"]["state"] == "met"
    assert hour_report["gates"]["added"]["state"] == "skipped"
    assert hour_report["edge_lb"]["rows"] == 50  # cross_entry completed in hour 2, excluded from hour 1
    assert hour_report["other_lb"]["rows"] == 50

    # 2. Read hour 2 into distinct files without overwriting hour 1, then run --scope pool.
    h2_res = subprocess.run(  # noqa: S603
        [bash, "-c", hourly_lb_block],
        cwd=work,
        env={**env, "HOUR": HOUR2_ISO},
        capture_output=True,
        text=True,
        check=False,
    )
    assert h2_res.returncode == 0, h2_res.stderr
    assert (work / "edge_lb_2026-12-22T100000Z.json").is_file()
    assert (work / "edge_lb_2026-12-22T110000Z.json").is_file()
    assert (work / "other_lb_2026-12-22T100000Z.json").is_file()
    assert (work / "other_lb_2026-12-22T110000Z.json").is_file()

    jp_res = subprocess.run(  # noqa: S603
        [bash, "-c", journal_block],
        cwd=work,
        env={**env, "J_START": "2026-12-22T09:55:00Z", "J_END": "2026-12-22T12:03:00Z", "JOURNAL_OUT": "journal_pool.json"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert jp_res.returncode == 0, jp_res.stderr
    cp_res = subprocess.run(  # noqa: S603
        [bash, "-c", compare_block],
        cwd=work,
        env={**env, "CMP_START": "2026-12-22T09:55:00Z", "CMP_END": "2026-12-22T12:07:00Z", "COMPARE_OUT": "compare_pool.json"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert cp_res.returncode == 0, cp_res.stderr

    pool_res = subprocess.run(  # noqa: S603
        [
            sys.executable,
            str(SCRIPT),
            "--weight",
            "50",
            "--start",
            START_ISO,
            "--end",
            HOUR2_END_ISO,
            "--scope",
            "pool",
            "--nodes",
            ",".join(NODES),
            "--edge-lb",
            f"{START_ISO}={work / 'edge_lb_2026-12-22T100000Z.json'}",
            f"{HOUR2_ISO}={work / 'edge_lb_2026-12-22T110000Z.json'}",
            "--other-lb",
            f"{START_ISO}={work / 'other_lb_2026-12-22T100000Z.json'}",
            f"{HOUR2_ISO}={work / 'other_lb_2026-12-22T110000Z.json'}",
            "--journal",
            str(work / "journal_pool.json"),
            "--compare",
            str(work / "compare_pool.json"),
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
    for name in EXPECTED_GATES:
        assert pool_report["gates"][name]["state"] == "met", name

    # 3. Failing gcloud exits nonzero and prints nothing to stdout for every block.
    fail_bin = tmp_path / "fail_bin"
    fail_bin.mkdir()
    (fail_bin / "gcloud").write_text("#!/usr/bin/env bash\nprintf '[]\\n'\nexit 1\n", encoding="utf-8")
    (fail_bin / "gcloud").chmod(0o755)
    (fail_bin / "python3").symlink_to(sys.executable)
    fail_env = {**env, "PATH": f"{fail_bin}:{os.environ['PATH']}"}
    for name, block in (
        ("hourly_lb", hourly_lb_block),
        ("journal", journal_block),
        ("compare", compare_block),
    ):
        sub = tmp_path / f"fail_{name}"
        sub.mkdir()
        fres = subprocess.run([bash, "-c", block], cwd=sub, env=fail_env, capture_output=True, text=True, check=False)  # noqa: S603
        assert fres.returncode != 0 and fres.stdout.strip() == "", (name, fres.returncode, fres.stdout, fres.stderr)
