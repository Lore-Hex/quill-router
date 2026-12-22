"""Tests for scripts/fastpath/settle_weight_gate.py and step 5 of docs/runbooks/fastpath-deploy.md."""

from __future__ import annotations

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
START_MS = gate.parse_utc_ms(START_ISO)
END_MS = gate.parse_utc_ms(END_ISO)
MINUTE = 60_000
NODES = ("tr-fastpath-19", "tr-fastpath-20")


def _lb(
    status: int | None = 200,
    latency: str | None = "0.100s",
    details: str | None = "response_sent_by_backend",
    severity: str | None = "INFO",
    preview: bool = False,
) -> dict[str, Any]:
    req: dict[str, Any] = {}
    if status is not None:
        req["status"] = status
    if latency is not None:
        req["latency"] = latency
    payload: dict[str, Any] = {}
    if details is not None:
        payload["statusDetails"] = details
    if preview:
        payload["previewSecurityPolicy"] = {"name": "edge"}
    entry: dict[str, Any] = {"httpRequest": req, "jsonPayload": payload}
    if severity is not None:
        entry["severity"] = severity
    return entry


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
    return {
        "labels": {"compute.googleapis.com/resource_name": node, "unit": "fastpath.service"},
        "jsonPayload": {"MESSAGE": msg},
    }


def _settle_entry(
    node: str,
    process: str,
    at_ms: int,
    *,
    totals: dict[str, int] | None = None,
    last: int = 0,
    started_ms: int | None = None,
    held_back: dict[str, int] | None = None,
) -> dict[str, Any]:
    body = {} if totals is None else totals
    start_part = f"started_ms={started_ms} " if started_ms is not None else ""
    hb_part = f" held_back={json.dumps(held_back, separators=(',', ':'))}" if held_back is not None else ""
    msg = (
        f"2026/12/22 10:00:00 fastpath edge settles total: metric=edge_settles "
        f"process={process} {start_part}last={last} at_ms={at_ms} "
        f"totals={json.dumps(body, separators=(',', ':'))}{hb_part}"
    )
    return {
        "labels": {"compute.googleapis.com/resource_name": node, "unit": "fastpath.service"},
        "jsonPayload": {"MESSAGE": msg},
    }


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
    """Build two steady processes covering [START_MS, END_MS) across NODES."""
    a1 = passes_n1 if arrived_n1 is None else arrived_n1
    a2 = passes_n2 if arrived_n2 is None else arrived_n2
    started = START_MS - 10 * MINUTE
    base_at = START_MS + 30_000
    close_at = END_MS + 30_000
    n1_added = {"le_5ms": base_passes + passes_n1} if added_n1 is None else {
        k: (base_passes if k == "le_5ms" else 0) + added_n1.get(k, 0) for k in gate.ADDED_BUCKETS
    }
    n1_status = {"200": base_passes + passes_n1} if status_n1 is None else {
        k: (base_passes if k == "200" else 0) + v for k, v in status_n1.items()
    }
    if "200" not in n1_status and base_passes > 0:
        n1_status["200"] = base_passes
    return [
        _pass_entry(NODES[0], "p1", started, base_at, added={"le_5ms": base_passes}),
        _pass_entry(
            NODES[0],
            "p1",
            started,
            close_at,
            added=n1_added,
            status=n1_status,
            aborted=aborted_n1,
        ),
        _settle_entry(NODES[0], "p1", base_at, totals={"arrived": base_arrived, "same": base_arrived}, held_back={}),
        _settle_entry(NODES[0], "p1", close_at, totals={"arrived": base_arrived + a1, "same": base_arrived + a1}, held_back={}),
        _pass_entry(NODES[1], "p2", started, base_at, added={"le_5ms": base_passes}),
        _pass_entry(NODES[1], "p2", started, close_at, added={"le_5ms": base_passes + passes_n2}),
        _settle_entry(NODES[1], "p2", base_at, totals={"arrived": base_arrived, "same": base_arrived}),
        _settle_entry(NODES[1], "p2", close_at, totals={"arrived": base_arrived + a2, "same": base_arrived + a2}),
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
    extra_args: list[str] | None = None,
) -> tuple[int, dict[str, Any] | None, str]:
    edge_path = tmp_path / "edge_lb.json"
    other_path = tmp_path / "other_lb.json"
    journal_path = tmp_path / "journal.json"
    edge_path.write_text(json.dumps([_lb() for _ in range(100)] if edge_lb is None else edge_lb), encoding="utf-8")
    other_path.write_text(json.dumps([_lb() for _ in range(100)] if other_lb is None else other_lb), encoding="utf-8")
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
    if extra_args:
        argv.extend(extra_args)
    code = gate.main(argv)
    captured = capsys.readouterr()
    if captured.out.strip():
        return code, json.loads(captured.out), captured.err
    return code, None, captured.err


def test_lb_classification_matches_sampling_contract_across_single_and_split_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Ported from the runbook jq test: every LB field matches the Cloud Logging
    sampling rule, identically across one file or two disjoint window files."""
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
    code, out, _ = _run_gate(tmp_path, capsys, weight=0, edge_lb=entries, other_lb=[])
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

    # Two files under the limit (50,000 each) are accepted.
    half = "[" + ",".join('{"httpRequest":{"status":200,"latency":"0.050s"},"jsonPayload":{"statusDetails":"response_sent_by_backend"}}' for _ in range(2)) + "]"
    p1 = tmp_path / "h1.json"
    p2 = tmp_path / "h2.json"
    p1.write_text(half, encoding="utf-8")
    p2.write_text(half, encoding="utf-8")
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
    # Non-UTC timestamp, inverted span, empty/duplicate nodes, weight 100 without reference,
    # non-100 weight with reference.
    for kwargs in (
        {"start": "2026-12-22T10:00:00"},
        {"start": "2026-12-22T10:00:00+02:00"},
        {"end": START_ISO},
        {"nodes": ""},
        {"nodes": "tr-fastpath-19,tr-fastpath-19"},
        {"nodes": "tr-fastpath-19,"},
        {"weight": 100, "reference_lb": None},
        {"weight": 50, "reference_lb": [_lb()]},
    ):
        code, out, err = _run_gate(tmp_path, capsys, **kwargs)  # type: ignore[arg-type]
        assert code == 2, (kwargs, out, err)
        assert out is None, kwargs

    # Non-array JSON, duplicate keys, non-object entry, invalid latency, invalid status.
    other = tmp_path / "other.json"
    other.write_text("[]", encoding="utf-8")
    journal = tmp_path / "journal.json"
    journal.write_text(json.dumps(_steady_journal(0, 0)), encoding="utf-8")
    for idx, body in enumerate((
        "",
        "{}",
        "[1]",
        '[{"a":1,"a":2}]',
        '[{"httpRequest":{"status":200,"latency":"bad"}}]',
        '[{"httpRequest":{"status":true,"latency":"0.1s"}}]',
        '[{"httpRequest":{"status":-1,"latency":"0.1s"}}]',
        '[{"httpRequest":"not-an-object"}]',
        '[{"jsonPayload":"not-an-object"}]',
        '[{"severity":123}]',
        '[{"jsonPayload":{"statusDetails":123}}]',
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


def _replace_pass_close(
    journal: list[dict[str, Any]],
    *,
    raw_totals: str | None = None,
    raw_message: str | None = None,
    entry: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Replace only p1's close pass-total entry inside an otherwise valid passing journal."""
    out = list(journal)
    if entry is not None:
        out[1] = entry
        return out
    started = START_MS - 10 * MINUTE
    close_at = END_MS + 30_000
    msg = (
        raw_message
        if raw_message is not None
        else f"2026/12/22 11:00:30 fastpath edge settle pass total: process=p1 started_ms={started} last=0 at_ms={close_at} totals={raw_totals}"
    )
    out[1] = {"labels": {"compute.googleapis.com/resource_name": NODES[0], "unit": "fastpath.service"}, "jsonPayload": {"MESSAGE": msg}}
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
        ("missing_node_label", lambda j: _replace_pass_close(j, entry={"labels": {}, "jsonPayload": j[1]["jsonPayload"]})),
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
            lambda j: j[:3]
            + [_settle_entry(NODES[0], "p1", END_MS + 30_000, totals={"arrived": 1, "same": 2})]
            + j[4:],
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
    """Decreasing buckets (even with equal sums), decreasing status/aborted/arrived,
    changing started_ms, changing node, duplicate last=1, or a line after last=1 all exit 2."""
    started = START_MS - 10 * MINUTE
    p2 = _steady_journal()[4:]  # valid second node

    def check_fail(p1_entries: list[dict[str, Any]], label: str) -> None:
        code, out, _ = _run_gate(tmp_path, capsys, journal=p1_entries + p2)
        assert code == 2 and out is None, label

    # Finding 8: le_250ms drops from 100 to 0 while le_5ms rises to preserve sum.
    check_fail(
        [
            _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={"le_5ms": 10, "le_250ms": 100}),
            _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 200, "le_250ms": 0}),
            _settle_entry(NODES[0], "p1", START_MS + 30_000, totals={"arrived": 110}),
            _settle_entry(NODES[0], "p1", END_MS + 30_000, totals={"arrived": 200}),
        ],
        "bucket_decreased_with_rising_passes",
    )
    # Status count decreases (202 drops from 10 to 5 while 200 rises).
    check_fail(
        [
            _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={"le_5ms": 20}, status={"200": 10, "202": 10}),
            _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 30}, status={"200": 25, "202": 5}),
            _settle_entry(NODES[0], "p1", START_MS + 30_000, totals={"arrived": 20}),
            _settle_entry(NODES[0], "p1", END_MS + 30_000, totals={"arrived": 30}),
        ],
        "status_decreased",
    )
    # Aborted count decreases.
    check_fail(
        [
            _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={"le_5ms": 20}, aborted=5),
            _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 30}, aborted=4),
            _settle_entry(NODES[0], "p1", START_MS + 30_000, totals={"arrived": 20}),
            _settle_entry(NODES[0], "p1", END_MS + 30_000, totals={"arrived": 30}),
        ],
        "aborted_decreased",
    )
    # Settle arrived count decreases.
    check_fail(
        [
            _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={"le_5ms": 20}),
            _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 30}),
            _settle_entry(NODES[0], "p1", START_MS + 30_000, totals={"arrived": 20}),
            _settle_entry(NODES[0], "p1", END_MS + 30_000, totals={"arrived": 19}),
        ],
        "arrived_decreased",
    )
    # started_ms changes across lines.
    check_fail(
        [
            _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={"le_5ms": 20}),
            _pass_entry(NODES[0], "p1", started + 1, END_MS + 30_000, added={"le_5ms": 30}),
            _settle_entry(NODES[0], "p1", START_MS + 30_000, totals={"arrived": 20}),
            _settle_entry(NODES[0], "p1", END_MS + 30_000, totals={"arrived": 30}),
        ],
        "started_ms_changed",
    )
    # Process appears on two nodes.
    check_fail(
        [
            _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={"le_5ms": 20}),
            _pass_entry(NODES[1], "p1", started, END_MS + 30_000, added={"le_5ms": 30}),
            _settle_entry(NODES[0], "p1", START_MS + 30_000, totals={"arrived": 20}),
            _settle_entry(NODES[0], "p1", END_MS + 30_000, totals={"arrived": 30}),
        ],
        "two_nodes",
    )
    # Two last=1 lines.
    check_fail(
        [
            _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={"le_5ms": 20}),
            _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 30}, last=1),
            _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 30}, last=1),
            _settle_entry(NODES[0], "p1", START_MS + 30_000, totals={"arrived": 20}),
            _settle_entry(NODES[0], "p1", END_MS + 30_000, totals={"arrived": 30}, last=1),
        ],
        "duplicate_last_1",
    )
    # Status key "none" is accepted as a valid pass-total status key.
    code_none, out_none, _ = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        edge_lb=[],
        other_lb=[],
        journal=_steady_journal(1, 0, status_n1={"none": 1}),
    )
    assert code_none == 0 and out_none is not None and out_none["totals"]["status"] == {"none": 1}

    # A line after last=1.
    check_fail(
        [
            _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={"le_5ms": 20}),
            _pass_entry(NODES[0], "p1", started, START_MS + 20 * MINUTE, added={"le_5ms": 25}, last=1),
            _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 30}, last=0),
            _settle_entry(NODES[0], "p1", START_MS + 30_000, totals={"arrived": 20}),
            _settle_entry(NODES[0], "p1", END_MS + 30_000, totals={"arrived": 30}),
        ],
        "line_after_last_1",
    )
    # Passes decreases overall and dropped status key fails.
    check_fail(
        [
            _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={"le_5ms": 20}, status={"200": 15, "202": 5}),
            _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 25}, status={"200": 25}),
            _settle_entry(NODES[0], "p1", START_MS + 30_000, totals={"arrived": 20}),
            _settle_entry(NODES[0], "p1", END_MS + 30_000, totals={"arrived": 25}),
        ],
        "status_key_dropped",
    )
    # Node mismatch between pass totals and settle totals.
    check_fail(
        [
            _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={"le_5ms": 20}),
            _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 30}),
            _settle_entry(NODES[1], "p1", START_MS + 30_000, totals={"arrived": 20}),
            _settle_entry(NODES[1], "p1", END_MS + 30_000, totals={"arrived": 30}),
        ],
        "node_mismatch_pass_vs_settle",
    )
    # started_ms mismatch between pass totals and settle totals.
    check_fail(
        [
            _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={"le_5ms": 20}),
            _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 30}),
            _settle_entry(NODES[0], "p1", START_MS + 30_000, totals={"arrived": 20}, started_ms=started + 1),
            _settle_entry(NODES[0], "p1", END_MS + 30_000, totals={"arrived": 30}, started_ms=started + 1),
        ],
        "started_ms_mismatch_pass_vs_settle",
    )
    # Settle totals missing baseline before S + 2m or missing close before E + 2m.
    check_fail(
        [
            _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={"le_5ms": 20}),
            _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 30}),
            _settle_entry(NODES[0], "p1", START_MS + 120_000, totals={"arrived": 20}),
            _settle_entry(NODES[0], "p1", END_MS + 30_000, totals={"arrived": 30}),
        ],
        "settle_missing_baseline",
    )
    check_fail(
        [
            _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={"le_5ms": 20}),
            _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 30}),
            _settle_entry(NODES[0], "p1", START_MS + 30_000, totals={"arrived": 20}),
            _settle_entry(NODES[0], "p1", END_MS + 120_000, totals={"arrived": 30}),
        ],
        "settle_missing_close",
    )


def test_journal_baseline_close_and_last_minute_boundaries(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Baseline must arrive before S + 2m, close before E + 2m (or last=1 before E),
    processes outside [S, E) take no part, and passes in the final minute before E are counted."""
    started = START_MS - 10 * MINUTE
    p2 = _steady_journal()[4:]

    # Exact baseline and close boundaries: S + 119_999 and E + 119_999 succeed;
    # S + 120_000 and E + 120_000 fail with exit 2.
    def make_p1(base_at: int, close_at: int) -> list[dict[str, Any]]:
        return [
            _pass_entry(NODES[0], "p1", started, base_at, added={"le_5ms": 100}),
            _pass_entry(NODES[0], "p1", started, close_at, added={"le_5ms": 600}),
            _settle_entry(NODES[0], "p1", base_at, totals={"arrived": 100}),
            _settle_entry(NODES[0], "p1", close_at, totals={"arrived": 600}),
        ]

    code, out, _ = _run_gate(tmp_path, capsys, journal=make_p1(START_MS + 119_999, END_MS + 119_999) + p2)
    assert code == 0 and out is not None and out["totals"]["passes"] == 1000

    # Exact S and E boundaries also succeed, and an earlier line before S is ignored as baseline.
    with_before = [
        _pass_entry(NODES[0], "p1", started, START_MS - 30_000, added={"le_5ms": 10}),
        _settle_entry(NODES[0], "p1", START_MS - 30_000, totals={"arrived": 10}),
        *make_p1(START_MS, END_MS),
    ]
    code_se, out_se, _ = _run_gate(tmp_path, capsys, journal=with_before + p2)
    assert code_se == 0 and out_se is not None and out_se["totals"]["passes"] == 1000
    assert out_se["totals"]["arrived"] == 1000

    for bad_label, p1 in (
        (
            "pass_baseline_at_s_plus_2m",
            [
                _pass_entry(NODES[0], "p1", started, START_MS + 120_000, added={"le_5ms": 100}),
                _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 600}),
                _settle_entry(NODES[0], "p1", START_MS + 30_000, totals={"arrived": 100}),
                _settle_entry(NODES[0], "p1", END_MS + 30_000, totals={"arrived": 600}),
            ],
        ),
        (
            "pass_close_at_e_plus_2m",
            [
                _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={"le_5ms": 100}),
                _pass_entry(NODES[0], "p1", started, END_MS + 120_000, added={"le_5ms": 600}),
                _settle_entry(NODES[0], "p1", START_MS + 30_000, totals={"arrived": 100}),
                _settle_entry(NODES[0], "p1", END_MS + 30_000, totals={"arrived": 600}),
            ],
        ),
        (
            "quiet_before_e_without_last",
            [
                _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={"le_5ms": 100}),
                _pass_entry(NODES[0], "p1", started, END_MS - 30_000, added={"le_5ms": 600}),
                _settle_entry(NODES[0], "p1", START_MS + 30_000, totals={"arrived": 100}),
                _settle_entry(NODES[0], "p1", END_MS + 30_000, totals={"arrived": 600}),
            ],
        ),
    ):
        code_bad, out_bad, _ = _run_gate(tmp_path, capsys, journal=p1 + p2)
        assert code_bad == 2 and out_bad is None, bad_label

    # Processes that started at or after E, or wrote last=1 strictly before S, take no part.
    extras = [
        _pass_entry(NODES[0], "old_done", started - MINUTE, START_MS - 1, added={"gt_1s": 99}, last=1),
        _settle_entry(NODES[0], "old_done", START_MS - 1, totals={"arrived": 99}, last=1),
        _pass_entry(NODES[0], "after_e", END_MS, END_MS + 30_000, added={"gt_1s": 99}),
        _settle_entry(NODES[0], "after_e", END_MS + 30_000, totals={"arrived": 99}),
    ]
    code_ex, out_ex, _ = _run_gate(tmp_path, capsys, journal=_steady_journal() + extras)
    assert code_ex == 0 and out_ex is not None
    assert out_ex["totals"]["passes"] == 1000
    assert out_ex["totals"]["arrived"] == 1000
    assert out_ex["totals"]["over_1s"] == 0

    # Finding 1: 100 passes in the final minute (between E - 30s and E) add 200 ms each
    # and appear only in the E + 30s close snapshot. They MUST be counted and fail latency.
    last_min = [
        _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "p1", started, END_MS - 30_000, added={"le_5ms": 600}),
        _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 600, "le_250ms": 100}),
        _settle_entry(NODES[0], "p1", START_MS + 30_000, totals={"arrived": 100}),
        _settle_entry(NODES[0], "p1", END_MS - 30_000, totals={"arrived": 600}),
        _settle_entry(NODES[0], "p1", END_MS + 30_000, totals={"arrived": 700}),
    ]
    code_lm, out_lm, _ = _run_gate(tmp_path, capsys, journal=last_min + p2)
    assert code_lm == 1 and out_lm is not None
    assert out_lm["totals"]["passes"] == 1100
    assert out_lm["totals"]["over_100ms"] == 100
    assert out_lm["gates"]["latency"]["state"] == "missed"


def test_process_start_stop_restart_and_node_coverage_gaps(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A process starting, stopping with last=1, and restarting within [S, E) sums
    all three processes cleanly. A gap on a required node fails with exit 2,
    but for a restart: one that begins at a clean stop (last=1) and ends at
    the next process's start within two minutes, while nothing can pass."""
    p2 = _steady_journal()[4:]
    t1 = START_MS + 20 * MINUTE
    t2 = START_MS + 40 * MINUTE
    t3 = END_MS - 30_000  # process starting in the final minute, reporting first after E

    chain = [
        # Old process running before S, stops cleanly at t1.
        _pass_entry(NODES[0], "a", START_MS - 10 * MINUTE, START_MS + 30_000, added={"le_5ms": 50}),
        _pass_entry(NODES[0], "a", START_MS - 10 * MINUTE, t1, added={"le_5ms": 200}, last=1),
        _settle_entry(NODES[0], "a", START_MS + 30_000, totals={"arrived": 50}),
        _settle_entry(NODES[0], "a", t1, totals={"arrived": 200}, last=1),
        # Middle process starts at t1, stops cleanly at t2 (baseline = 0).
        _pass_entry(NODES[0], "b", t1, t2, added={"le_5ms": 150}, last=1),
        _settle_entry(NODES[0], "b", t2, totals={"arrived": 150}, last=1),
        # Third process starts at t2, stops at t3.
        _pass_entry(NODES[0], "c", t2, t3, added={"le_5ms": 150}, last=1),
        _settle_entry(NODES[0], "c", t3, totals={"arrived": 150}, last=1),
        # Fourth process starts in the final minute at t3 and reports first at E + 30s.
        _pass_entry(NODES[0], "d", t3, END_MS + 30_000, added={"le_5ms": 50}),
        _settle_entry(NODES[0], "d", END_MS + 30_000, totals={"arrived": 50}),
    ]
    code, out, _ = _run_gate(tmp_path, capsys, journal=chain + p2)
    assert code == 0 and out is not None
    assert out["totals"]["processes"] == 5
    assert out["totals"]["passes"] == 150 + 150 + 150 + 50 + 500
    assert out["totals"]["arrived"] == 1000

    # A restart: b starts five seconds after a's clean stop. The read holds.
    restarted = list(chain)
    restarted[4] = _pass_entry(NODES[0], "b", t1 + 5_000, t2, added={"le_5ms": 150}, last=1)
    code_rs, out_rs, _ = _run_gate(tmp_path, capsys, journal=restarted + p2)
    assert code_rs == 0 and out_rs is not None
    assert out_rs["totals"]["passes"] == 150 + 150 + 150 + 50 + 500

    # The same gap, two minutes long, fails the read.
    gapped_mid = list(chain)
    gapped_mid[4] = _pass_entry(NODES[0], "b", t1 + 2 * MINUTE, t2, added={"le_5ms": 150}, last=1)
    code_gm, out_gm, _ = _run_gate(tmp_path, capsys, journal=gapped_mid + p2)
    assert code_gm == 2 and out_gm is None

    # A restart gap that follows a clean stop just before S holds too.
    before_s = [
        _pass_entry(NODES[0], "x", START_MS - 10 * MINUTE, START_MS - 3_000, added={"le_5ms": 40}, last=1),
        _settle_entry(NODES[0], "x", START_MS - 3_000, totals={"arrived": 40}, last=1),
        _pass_entry(NODES[0], "y", START_MS + 2_000, END_MS + 30_000, added={"le_5ms": 500}),
        _settle_entry(NODES[0], "y", END_MS + 30_000, totals={"arrived": 500}),
    ]
    code_bs, out_bs, _ = _run_gate(tmp_path, capsys, journal=before_s + p2)
    assert code_bs == 0 and out_bs is not None and out_bs["totals"]["passes"] == 1000

    # A 1 ms gap at S (first process starts at S + 1) fails the read.
    gapped_start = [
        _pass_entry(NODES[0], "late", START_MS + 1, END_MS + 30_000, added={"le_5ms": 500}),
        _settle_entry(NODES[0], "late", END_MS + 30_000, totals={"arrived": 500}),
    ]
    code_gs, out_gs, _ = _run_gate(tmp_path, capsys, journal=gapped_start + p2)
    assert code_gs == 2 and out_gs is None

    # A 1 ms gap at E (process stops with last=1 at E - 1 and nothing replaces it) fails the read.
    gapped_end = [
        _pass_entry(NODES[0], "early", START_MS - 10 * MINUTE, START_MS + 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "early", START_MS - 10 * MINUTE, END_MS - 1, added={"le_5ms": 600}, last=1),
        _settle_entry(NODES[0], "early", START_MS + 30_000, totals={"arrived": 100}),
        _settle_entry(NODES[0], "early", END_MS - 1, totals={"arrived": 600}, last=1),
    ]
    code_ge, out_ge, _ = _run_gate(tmp_path, capsys, journal=gapped_end + p2)
    assert code_ge == 2 and out_ge is None

    # Missing required node entirely fails the read.
    code_mn, out_mn, _ = _run_gate(tmp_path, capsys, nodes="tr-fastpath-19,tr-fastpath-20,tr-fastpath-21")
    assert code_mn == 2 and out_mn is None

    # Overlapping processes cover [S, E) cleanly with no gap.
    overlap = [
        _pass_entry(NODES[0], "old", START_MS - 10 * MINUTE, START_MS + 30_000, added={"le_5ms": 50}),
        _pass_entry(NODES[0], "old", START_MS - 10 * MINUTE, t1 + 5000, added={"le_5ms": 300}, last=1),
        _settle_entry(NODES[0], "old", START_MS + 30_000, totals={"arrived": 50}),
        _settle_entry(NODES[0], "old", t1 + 5000, totals={"arrived": 300}, last=1),
        _pass_entry(NODES[0], "new", t1, END_MS + 30_000, added={"le_5ms": 250}),
        _settle_entry(NODES[0], "new", END_MS + 30_000, totals={"arrived": 250}),
    ]
    code_ov, out_ov, _ = _run_gate(tmp_path, capsys, journal=overlap + p2)
    assert code_ov == 0 and out_ov is not None and out_ov["totals"]["passes"] == 1000


def test_process_set_reconciliation_and_missing_arrived_counts_zero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Finding 2: pass-total and settle-total process sets must match over the span,
    and an empty settle totals object counts 0 arrived."""
    base = _steady_journal()

    # Extra process in settle totals only (pass totals lost) fails the read.
    only_settle = base + [
        _settle_entry(NODES[0], "p_lost_pass", START_MS + 30_000, totals={"arrived": 0}),
        _settle_entry(NODES[0], "p_lost_pass", END_MS + 30_000, totals={"arrived": 500}),
    ]
    code1, out1, _ = _run_gate(tmp_path, capsys, journal=only_settle)
    assert code1 == 2 and out1 is None

    # Process present in pass totals only (settle totals lost) fails the read.
    only_pass = [e for e in base if not ("metric=edge_settles" in e["jsonPayload"]["MESSAGE"] and "process=p2 " in e["jsonPayload"]["MESSAGE"])]
    code2, out2, _ = _run_gate(tmp_path, capsys, journal=only_pass)
    assert code2 == 2 and out2 is None

    # A settle totals object with no `arrived` key counts zero.
    started = START_MS - 10 * MINUTE
    idle_journal = [
        _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={}, status={}),
        _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={}, status={}),
        _settle_entry(NODES[0], "p1", START_MS + 30_000, totals={}),
        _settle_entry(NODES[0], "p1", END_MS + 30_000, totals={}),
        _pass_entry(NODES[1], "p2", started, START_MS + 30_000, added={}, status={}),
        _pass_entry(NODES[1], "p2", started, END_MS + 30_000, added={}, status={}),
        _settle_entry(NODES[1], "p2", START_MS + 30_000, totals={}, started_ms=started),
        _settle_entry(NODES[1], "p2", END_MS + 30_000, totals={}, started_ms=started),
    ]
    code3, out3, _ = _run_gate(tmp_path, capsys, weight=0, edge_lb=[], other_lb=[], journal=idle_journal)
    assert code3 == 0 and out3 is not None
    assert out3["totals"]["arrived"] == 0
    assert out3["totals"]["passes"] == 0


def test_weight_zero_and_zero_pass_rules(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """At weight 0 only hard is read (all others skipped). At a positive weight,
    zero passes makes every applicable gate other than hard not_met (exit 3)."""
    zero_journal = _steady_journal(0, 0)
    code0, out0, _ = _run_gate(tmp_path, capsys, weight=0, scope="pool", edge_lb=[], other_lb=[_lb()], journal=zero_journal)
    assert code0 == 0 and out0 is not None
    assert out0["gates"]["hard"]["state"] == "met"
    for name in ("latency", "typical", "tail", "answers", "adverse", "traffic", "count"):
        assert out0["gates"][name]["state"] == "skipped", name

    # Positive weight with 0 passes at pool scope: every non-hard gate is not_met.
    code_p, out_p, _ = _run_gate(tmp_path, capsys, weight=1, scope="pool", edge_lb=[], other_lb=[_lb() for _ in range(30)], journal=zero_journal)
    assert code_p == 3 and out_p is not None
    assert out_p["gates"]["hard"]["state"] == "met"
    for name in ("latency", "typical", "tail", "answers", "adverse", "traffic", "count"):
        assert out_p["gates"][name]["state"] == "not_met", name

    # Positive weight with 0 passes at hour scope at weight 1: traffic and count stay skipped.
    code_h, out_h, _ = _run_gate(tmp_path, capsys, weight=1, scope="hour", edge_lb=[], other_lb=[_lb() for _ in range(30)], journal=zero_journal)
    assert code_h == 3 and out_h is not None
    assert out_h["gates"]["traffic"]["state"] == "skipped"
    assert out_h["gates"]["count"]["state"] == "skipped"
    for name in ("latency", "typical", "tail", "answers", "adverse"):
        assert out_h["gates"][name]["state"] == "not_met", name


def test_hard_gate_stop_conditions_and_exit_code_precedence(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every hard-gate trigger stops with exit 4 (taking precedence over missed and not_met),
    while permitted entries keep hard met."""
    # Permitted entries: edge backend-sent 503, other backend-sent 500, other 429,
    # other client_disconnected_before_any_response.
    code_ok, out_ok, _ = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        edge_lb=[_lb(503, "0.200s", "response_sent_by_backend")],
        other_lb=[
            _lb(500, "0.200s", "response_sent_by_backend"),
            _lb(429, "0.010s", "response_sent_by_backend"),
            _lb(None, "0.020s", "client_disconnected_before_any_response"),
        ],
        journal=_steady_journal(0, 0),
    )
    assert code_ok == 0 and out_ok is not None and out_ok["gates"]["hard"]["state"] == "met"

    stop_cases: list[tuple[str, dict[str, Any]]] = [
        ("edge_untimed", {"edge_lb": [_lb(200, None)]}),
        ("edge_odd", {"edge_lb": [_lb(302, "0.050s")]}),
        ("other_untimed", {"other_lb": [_lb(200, None)]}),
        ("other_odd", {"other_lb": [_lb(204, "0.050s")]}),
        ("edge_502", {"edge_lb": [_lb(502, "0.100s", "response_sent_by_backend")]}),
        ("edge_balancer_503", {"edge_lb": [_lb(503, "0.100s", "failed_to_pick_backend")]}),
        ("edge_throttled", {"edge_lb": [_lb(429, "0.010s")]}),
        ("edge_unanswered", {"edge_lb": [_lb(None, "0.010s", "client_disconnected_before_any_response")]}),
        ("other_balancer_504", {"other_lb": [_lb(504, "24.000s", "backend_timeout")]}),
        ("other_unanswered_internal", {"other_lb": [_lb(None, "0.010s", "internal_error")]}),
        ("totals_odd_status", {"journal": _steady_journal(1, 0, status_n1={"302": 1})}),
    ]
    for label, overrides in stop_cases:
        code, out, _ = _run_gate(tmp_path, capsys, weight=0, **overrides)
        assert code == 4 and out is not None and out["gates"]["hard"]["state"] == "stop", label

    # Precedence: stop (4) beats missed (1) and not_met (3); missed (1) beats not_met (3).
    code_stop, out_stop, _ = _run_gate(
        tmp_path,
        capsys,
        weight=50,
        scope="pool",
        edge_lb=[_lb(502, "0.100s")],
        other_lb=[_lb() for _ in range(10)],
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
        other_lb=[_lb() for _ in range(10)],
        journal=_steady_journal(5, 5, added_n1={"gt_1s": 5}),
    )
    assert code_miss == 1 and out_miss is not None
    assert out_miss["gates"]["latency"]["state"] == "missed"
    assert out_miss["gates"]["count"]["state"] == "not_met"


def test_latency_gate_boundaries(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Test exact met and missed boundaries for all four added-time buckets."""
    # With 1000 passes: over_25ms <= 102, over_100ms <= 12, over_250ms <= 3, over_1s <= 1.
    cases = [
        ("over_25_met", {"le_5ms": 398, "le_50ms": 102}, "met"),
        ("over_25_missed", {"le_5ms": 397, "le_50ms": 103}, "missed"),
        ("over_100_met", {"le_5ms": 488, "le_250ms": 12}, "met"),
        ("over_100_missed", {"le_5ms": 487, "le_250ms": 13}, "missed"),
        ("over_250_met", {"le_5ms": 497, "le_1s": 3}, "met"),
        ("over_250_missed", {"le_5ms": 496, "le_1s": 4}, "missed"),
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

    # Fractional threshold check: passes = 9 gives 9/10 + 2 = 2.9, so 2 passes and 3 misses.
    for over25, want in ((2, "met"), (3, "missed")):
        _, out_f, _ = _run_gate(
            tmp_path,
            capsys,
            weight=50,
            scope="hour",
            journal=_steady_journal(9, 0, added_n1={"le_5ms": 9 - over25, "le_50ms": over25}),
        )
        assert out_f is not None and out_f["gates"]["latency"]["state"] == want


def test_typical_gate_boundaries(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Typical checks median of quick 200s <= other + 50 ms, and is not_met under 20 samples."""
    # Under 20 quick 200s on either side -> not_met.
    code_e, out_e, _ = _run_gate(
        tmp_path, capsys, edge_lb=[_lb(200, "0.100s") for _ in range(19)], other_lb=[_lb(200, "0.100s") for _ in range(100)]
    )
    assert code_e == 3 and out_e is not None and out_e["gates"]["typical"]["state"] == "not_met"

    code_o, out_o, _ = _run_gate(
        tmp_path, capsys, edge_lb=[_lb(200, "0.100s") for _ in range(100)], other_lb=[_lb(200, "0.100s") for _ in range(19)]
    )
    assert out_o is not None and out_o["gates"]["typical"]["state"] == "not_met"

    # Exact +50 ms boundary with binary-float-sensitive values (120 ms + 50 ms == 170 ms).
    code_met, out_met, _ = _run_gate(
        tmp_path,
        capsys,
        edge_lb=[_lb(200, "0.170s") for _ in range(100)],
        other_lb=[_lb(200, "0.120s") for _ in range(100)],
    )
    assert code_met == 0 and out_met is not None and out_met["gates"]["typical"]["state"] == "met"

    code_miss, out_miss, _ = _run_gate(
        tmp_path,
        capsys,
        edge_lb=[_lb(200, "0.171s") for _ in range(100)],
        other_lb=[_lb(200, "0.120s") for _ in range(100)],
    )
    assert code_miss == 1 and out_miss is not None and out_miss["gates"]["typical"]["state"] == "missed"

    # Finding 4: 400 ms accept-queue delay (edge 460 ms vs direct 60 ms) misses typical.
    code_f4, out_f4, _ = _run_gate(
        tmp_path,
        capsys,
        edge_lb=[_lb(200, "0.460s") for _ in range(100)],
        other_lb=[_lb(200, "0.060s") for _ in range(100)],
    )
    assert code_f4 == 1 and out_f4 is not None and out_f4["gates"]["typical"]["state"] == "missed"


def test_tail_gate_boundaries(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Tail checks edge quick_over_500ms <= 1.5 * ((x + 3) / m) * n + 3, not_met when m == 0."""
    # m == 0 -> not_met (only a slow entry on other side, zero quick successes).
    _, out_m0, _ = _run_gate(tmp_path, capsys, other_lb=[_lb(200, "1.200s")])
    assert out_m0 is not None and out_m0["gates"]["tail"]["state"] == "not_met"

    # x = 1, m = 100, n = 100 -> limit = 1.5 * (4/100) * 100 + 3 = 9.0.
    other = [_lb(200, "0.600s")] + [_lb(200, "0.100s") for _ in range(99)]
    for over, want in ((9, "met"), (10, "missed")):
        edge = [_lb(200, "0.600s") for _ in range(over)] + [_lb(200, "0.100s") for _ in range(100 - over)]
        code, out, _ = _run_gate(tmp_path, capsys, edge_lb=edge, other_lb=other)
        assert out is not None and out["gates"]["tail"]["state"] == want
        assert code == (0 if want == "met" else 1)

    # Finding 9: healthy frozen reference at weight 100 (x = 0, m = 100) with edge (4 of 200) -> met.
    ref = [_lb(200, "0.100s") for _ in range(100)]
    edge_100 = [_lb(200, "0.600s") for _ in range(4)] + [_lb(200, "0.100s") for _ in range(196)]
    code_f9, out_f9, _ = _run_gate(
        tmp_path,
        capsys,
        weight=100,
        scope="hour",
        edge_lb=edge_100,
        other_lb=[],
        reference_lb=ref,
        journal=_steady_journal(1000, 1000),
    )
    assert code_f9 == 0 and out_f9 is not None and out_f9["gates"]["tail"]["state"] == "met"


def test_answers_gate_boundaries_and_population_equivalence(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Answers checks population-estimated 202 share within 3.5 SE and tolerance <= 0.10."""
    # n1 == 0 (all passes returned 503) -> not_met.
    _, out_n1, _ = _run_gate(
        tmp_path,
        capsys,
        edge_lb=[_lb(503, "0.100s") for _ in range(10)],
        journal=_steady_journal(10, 0, status_n1={"503": 10}),
    )
    assert out_n1 is not None and out_n1["gates"]["answers"]["state"] == "not_met"

    # m2 == 0 -> not_met.
    _, out_m2, _ = _run_gate(tmp_path, capsys, other_lb=[_lb(400, "0.100s")])
    assert out_m2 is not None and out_m2["gates"]["answers"]["state"] == "not_met"

    # Finding 5: direct retains 100 quick 200s, edge has 900 200s and 100 202s -> t = 0.1055 > 0.10 -> not_met.
    code_f5, out_f5, _ = _run_gate(
        tmp_path,
        capsys,
        weight=50,
        scope="hour",
        edge_lb=[_lb(200, "0.100s") for _ in range(90)] + [_lb(202, "0.100s") for _ in range(10)],
        other_lb=[_lb(200, "0.100s") for _ in range(100)],
        journal=_steady_journal(1000, 0, status_n1={"200": 900, "202": 100}),
    )
    assert code_f5 == 3 and out_f5 is not None
    assert out_f5["gates"]["answers"]["state"] == "not_met"
    assert out_f5["gates"]["answers"]["tolerance"] > 0.10

    # Finding 5 at weight 1: 0 of 10 on edge vs 49 of 99 direct -> t > 0.10 -> not_met.
    _, out_f5w1, _ = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        edge_lb=[_lb(200, "0.100s") for _ in range(20)],
        other_lb=[_lb(200, "0.100s") for _ in range(50)] + [_lb(202, "0.100s") for _ in range(49)],
        journal=_steady_journal(10, 0, status_n1={"200": 10}),
    )
    assert out_f5w1 is not None and out_f5w1["gates"]["answers"]["state"] == "not_met"

    # Degenerate p = 0 (all 200) and p = 1 (all 202) both agree with tolerance 0 -> met.
    _, out_p1, _ = _run_gate(
        tmp_path,
        capsys,
        weight=50,
        scope="hour",
        edge_lb=[_lb(202, "0.100s") for _ in range(100)],
        other_lb=[_lb(202, "0.100s") for _ in range(100)],
        journal=_steady_journal(500, 500, status_n1={"202": 500})[:4]
        + [
            _pass_entry(NODES[1], "p2", START_MS - 10 * MINUTE, START_MS + 30_000, added={"le_5ms": 100}, status={"202": 100}),
            _pass_entry(NODES[1], "p2", START_MS - 10 * MINUTE, END_MS + 30_000, added={"le_5ms": 600}, status={"202": 600}),
            _settle_entry(NODES[1], "p2", START_MS + 30_000, totals={"arrived": 100}),
            _settle_entry(NODES[1], "p2", END_MS + 30_000, totals={"arrived": 600}),
        ],
    )
    assert out_p1 is not None and out_p1["gates"]["answers"]["state"] == "met"
    assert out_p1["gates"]["answers"]["tolerance"] == 0.0

    # Finding 6: 9,800 quick 200s (980 sampled) + 200 slow 202s (200 whole) matches edge 9,800 200 + 200 202.
    other_f6 = [_lb(200, "0.100s") for _ in range(980)] + [_lb(202, "1.200s") for _ in range(200)]
    edge_f6 = [_lb(200, "0.100s") for _ in range(980)] + [_lb(202, "1.200s") for _ in range(200)]
    code_f6, out_f6, _ = _run_gate(
        tmp_path,
        capsys,
        weight=50,
        scope="hour",
        edge_lb=edge_f6,
        other_lb=other_f6,
        journal=_steady_journal(5000, 5000, status_n1={"200": 4800, "202": 200}),
    )
    assert code_f6 == 0 and out_f6 is not None
    assert out_f6["gates"]["answers"]["state"] == "met"
    assert out_f6["gates"]["answers"]["x2"] == 200
    assert out_f6["gates"]["answers"]["n2"] == 10_000
    assert out_f6["gates"]["answers"]["m2"] == 1180

    # Boundary of |r1 - r2| <= t with t <= 0.10:
    # other: 200 quick 200s + 200 quick 202s (r2 = 0.5, m2 = 400); edge n1 = 4000.
    # For x1 = 2368 (r1 = 0.592), diff = 0.092, p = 0.5836, t = 0.0906 -> missed.
    # For x1 = 2350 (r1 = 0.5875), diff = 0.0875, p = 0.5795, t = 0.0908 -> met.
    other_b = [_lb(200, "0.100s") for _ in range(200)] + [_lb(202, "0.100s") for _ in range(200)]
    edge_b = [_lb(200, "0.100s") for _ in range(200)] + [_lb(202, "0.100s") for _ in range(200)]
    for x1, want in ((2350, "met"), (2368, "missed")):
        code_b, out_b, _ = _run_gate(
            tmp_path,
            capsys,
            weight=50,
            scope="hour",
            edge_lb=edge_b,
            other_lb=other_b,
            journal=_steady_journal(4000, 0, status_n1={"200": 4000 - x1, "202": x1}),
        )
        assert out_b is not None and out_b["gates"]["answers"]["state"] == want, (x1, out_b["gates"]["answers"])
        assert code_b == (0 if want == "met" else 1)

    # Boundary of t <= 0.10 vs t > 0.10 with identical rates (r1 = r2 = 0.5):
    # p = 0.5 => t = 3.5 * 0.5 * sqrt(1/n1 + 1/m2). With n1 = 10000:
    # m2 = 317 => t = 0.0998 <= 0.10 (met); m2 = 314 => t = 0.1003 > 0.10 (not_met).
    for half_m2, want in ((159, "met"), (157, "not_met")):
        other_t = [_lb(200, "0.100s") for _ in range(half_m2)] + [_lb(202, "0.100s") for _ in range(half_m2)]
        _, out_t, _ = _run_gate(
            tmp_path,
            capsys,
            weight=50,
            scope="hour",
            edge_lb=[_lb(200, "0.100s") for _ in range(50)] + [_lb(202, "0.100s") for _ in range(50)],
            other_lb=other_t,
            journal=_steady_journal(10_000, 0, status_n1={"200": 5000, "202": 5000}),
        )
        assert out_t is not None and out_t["gates"]["answers"]["state"] == want, (half_m2, out_t["gates"]["answers"])


def test_adverse_gate_boundaries_and_max_cut_aborted(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Adverse bounds rejected + max(cut, aborted) + slow + backend 503 against direct path."""
    # other_all == 0 -> not_met.
    _, out_0, _ = _run_gate(tmp_path, capsys, other_lb=[])
    assert out_0 is not None and out_0["gates"]["adverse"]["state"] == "not_met"

    # other: 99 quick 200s (all = 990) + 10 adverse (4 rejected + 2 cut + 2 slow + 2 backend 503) => all = 1000, a = 10.
    # passes = 1000 => limit = 1.5 * ((10 + 3) / 1000) * 1000 + 2 = 21.5 => 21 met, 22 missed.
    other = (
        [_lb(200, "0.100s") for _ in range(99)]
        + [_lb(400, "0.050s") for _ in range(4)]
        + [_lb(200, "0.050s", "client_disconnected_after_partial_response") for _ in range(2)]
        + [_lb(200, "1.200s") for _ in range(2)]
        + [_lb(503, "0.100s", "response_sent_by_backend") for _ in range(2)]
    )
    edge_base = [_lb(200, "0.100s") for _ in range(95)]
    # 5 rejected + max(cut=3, aborted=6) + 5 slow + 5 backend_503 = 21 (met).
    edge_21 = (
        edge_base
        + [_lb(400, "0.050s") for _ in range(5)]
        + [_lb(200, "0.050s", "client_disconnected_after_partial_response") for _ in range(3)]
        + [_lb(200, "1.200s") for _ in range(5)]
        + [_lb(503, "0.100s", "response_sent_by_backend") for _ in range(5)]
    )
    code_21, out_21, _ = _run_gate(
        tmp_path, capsys, edge_lb=edge_21, other_lb=other, journal=_steady_journal(500, 500, aborted_n1=6)
    )
    assert code_21 == 0 and out_21 is not None and out_21["gates"]["adverse"]["state"] == "met"
    assert out_21["gates"]["adverse"]["edge_adverse"] == 21

    # Raising aborted to 7 pushes edge_adverse to 22 -> missed (proving aborted is used).
    code_22a, out_22a, _ = _run_gate(
        tmp_path, capsys, edge_lb=edge_21, other_lb=other, journal=_steady_journal(500, 500, aborted_n1=7)
    )
    assert code_22a == 1 and out_22a is not None and out_22a["gates"]["adverse"]["state"] == "missed"

    # Raising cut to 7 (with aborted=0) also pushes edge_adverse to 22 -> missed (proving cut is used).
    edge_22c = edge_21 + [_lb(200, "0.050s", "client_disconnected_after_partial_response") for _ in range(4)]
    code_22c, out_22c, _ = _run_gate(
        tmp_path, capsys, edge_lb=edge_22c, other_lb=other, journal=_steady_journal(500, 500, aborted_n1=0)
    )
    assert code_22c == 1 and out_22c is not None and out_22c["gates"]["adverse"]["state"] == "missed"

    # Finding 3: 10 edge arrivals = 5 cut 200s + 5 backend 503s vs 99 direct quick 200s -> missed.
    edge_f3 = (
        [_lb(200, "0.050s", "client_disconnected_after_partial_response") for _ in range(5)]
        + [_lb(503, "0.100s", "response_sent_by_backend") for _ in range(5)]
    )
    _, out_f3, _ = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        edge_lb=edge_f3,
        other_lb=[_lb(200, "0.100s") for _ in range(99)],
        journal=_steady_journal(10, 0, status_n1={"200": 5, "503": 5}),
    )
    assert out_f3 is not None and out_f3["gates"]["adverse"]["state"] == "missed"


def test_traffic_and_count_gates_across_all_weights_and_scopes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify traffic bands, scope skipping, Finding 11, weight 100 live other_lb check,
    and count minimums at every weight."""
    # Hour scope skips traffic at 1 and 5, skips count at every positive weight.
    for w in (1, 5):
        _, out_h, _ = _run_gate(tmp_path, capsys, weight=w, scope="hour")
        assert out_h is not None
        assert out_h["gates"]["traffic"]["state"] == "skipped"
        assert out_h["gates"]["count"]["state"] == "skipped"

    _, out_50h, _ = _run_gate(tmp_path, capsys, weight=50, scope="hour")
    assert out_50h is not None
    assert out_50h["gates"]["traffic"]["state"] == "met"
    assert out_50h["gates"]["count"]["state"] == "skipped"

    # Traffic boundaries: passes / (passes + other_all).
    # Build other_lb with exact `all` by combining quick (x10) and slow/WARNING (x1) entries.
    def lb_with_all(target_all: int) -> list[dict[str, Any]]:
        q, rem = divmod(target_all, 10)
        return [_lb(200, "0.100s") for _ in range(q)] + [_lb(200, "0.100s", severity="WARNING") for _ in range(rem)]

    traffic_cases = [
        (1, "pool", 5, 995, "met"),      # 0.5% exact
        (1, "pool", 4, 996, "missed"),   # 0.4%
        (1, "pool", 20, 980, "met"),     # 2.0% exact
        (1, "pool", 21, 979, "missed"),  # 2.1%
        (1, "pool", 30, 990, "missed"),  # Finding 11: 2.94%
        (5, "pool", 25, 975, "met"),     # 2.5% exact
        (5, "pool", 24, 976, "missed"),  # 2.4%
        (5, "pool", 100, 900, "met"),    # 10.0% exact
        (5, "pool", 101, 899, "missed"), # 10.1%
        (50, "hour", 400, 600, "met"),   # 40% exact
        (50, "hour", 399, 601, "missed"),
        (50, "hour", 600, 400, "met"),   # 60% exact
        (50, "hour", 601, 399, "missed"),
    ]
    for w, sc, passes, other_all, want in traffic_cases:
        _, out_t, _ = _run_gate(
            tmp_path,
            capsys,
            weight=w,
            scope=sc,
            edge_lb=[_lb(200, "0.100s") for _ in range(25)],
            other_lb=lb_with_all(other_all),
            journal=_steady_journal(passes, 0),
        )
        assert out_t is not None and out_t["gates"]["traffic"]["state"] == want, (w, passes, other_all)

    # Weight 100: other_lb's `all` <= 1% of (passes + other_all); reference_lb stands in for other gates.
    ref_100 = [_lb(200, "0.100s") for _ in range(100)]
    for passes, other_all, want in ((990, 10, "met"), (989, 11, "missed")):
        code_100, out_100, _ = _run_gate(
            tmp_path,
            capsys,
            weight=100,
            scope="hour",
            edge_lb=[_lb(200, "0.100s") for _ in range(100)],
            other_lb=lb_with_all(other_all),
            reference_lb=ref_100,
            journal=_steady_journal(passes, 0),
        )
        assert out_100 is not None and out_100["gates"]["traffic"]["state"] == want
        assert code_100 == (0 if want == "met" else 1)

    # Weight 100 reference_lb hard fault stops the step (exit 4).
    code_ref_hard, out_ref_hard, _ = _run_gate(
        tmp_path,
        capsys,
        weight=100,
        scope="hour",
        edge_lb=[_lb(200, "0.100s") for _ in range(100)],
        other_lb=[],
        reference_lb=[_lb(504, "24.000s", "backend_timeout")],
        journal=_steady_journal(500, 500),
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
                other_lb=[] if w == 100 else [_lb(200, "0.100s") for _ in range(100)],
                reference_lb=ref,
                journal=_steady_journal(500, 500, arrived_n1=arrived, arrived_n2=0),
            )
            assert out_c is not None and out_c["gates"]["count"]["state"] == want, (w, arrived)


def test_runbook_gcloud_blocks_run_end_to_end_into_script(tmp_path: Path) -> None:
    """Run step 5's actual single-hour LB, window LB, journal, and script bash blocks
    with a stub gcloud end to end, and verify each read block fails closed on gcloud error."""
    bash = shutil.which("bash") or "/bin/bash"
    real_mktemp = shutil.which("mktemp")
    assert real_mktemp, "mktemp is required"

    doc = RUNBOOK.read_text(encoding="utf-8")
    section = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    blocks = [textwrap.dedent(b) for b in re.findall(r"```bash\n(.*?)```", section, flags=re.S)]

    hourly_lb_block = next(b for b in blocks if "OUT:-edge_lb.json" in b)
    window_lb_block = next(b for b in blocks if "window-${i}.json" in b)
    journal_block = next(b for b in blocks if "fastpath edge settle pass total: " in b)
    script_block = next(b for b in blocks if "scripts/fastpath/settle_weight_gate.py" in b)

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

    edge_h1 = [_lb(200, "0.100s") for _ in range(50)]
    edge_h2 = [_lb(200, "0.120s") for _ in range(50)]
    other_h1 = [_lb(200, "0.090s") for _ in range(50)]
    other_h2 = [_lb(200, "0.110s") for _ in range(50)]
    fixtures = {
        "tr-fastpath-edge-backend|2026-12-22T10:00:00Z|2026-12-22T11:00:00Z": edge_h1 + edge_h2,
        "tr-fastpath-edge-backend|2026-12-22T10:00:00Z|2026-12-22T10:30:00Z": edge_h1,
        "tr-fastpath-edge-backend|2026-12-22T10:30:00Z|2026-12-22T11:00:00Z": edge_h2,
        "trusted-router-control-terminal-c1-backend|2026-12-22T10:00:00Z|2026-12-22T11:00:00Z": other_h1 + other_h2,
        "trusted-router-control-terminal-c1-backend|2026-12-22T10:00:00Z|2026-12-22T10:30:00Z": other_h1,
        "trusted-router-control-terminal-c1-backend|2026-12-22T10:30:00Z|2026-12-22T11:00:00Z": other_h2,
        "journal|2026-12-22T09:55:00Z|2026-12-22T11:03:00Z": _steady_journal(500, 500),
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
        "    assert 'fastpath edge settle pass total: ' in query, query\n"
        "    assert 'fastpath edge settles total: metric=edge_settles ' in query, query\n"
        "    print(json.dumps(fixtures[f'journal|{start}|{end}']))\n"
        "else:\n"
        "    assert 'httpRequest.requestUrl=~\"^https?://[^/?#]+/internal/gateway/settle([?].*)?$\"' in query, query\n"
        "    backend = re.search(r'backend_service_name=\"([^\"]+)\"', query).group(1)\n"
        "    print(json.dumps(fixtures[f'{backend}|{start}|{end}']))\n",
        encoding="utf-8",
    )
    (bin_dir / "gcloud").chmod(0o755)
    # Symlink python3 to the active test interpreter so the runbook's `python3` call works offline.
    (bin_dir / "python3").symlink_to(sys.executable)

    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "TMPDIR": str(sub_tmp),
        "MKTEMP_LOG": str(mktemp_log),
        "E2E_FIXTURES": str(fixtures_path),
    }

    # 1. Single-hour LB reads (edge + other) and journal read, then runbook's script block.
    for extra in (
        {"BACKEND": "tr-fastpath-edge-backend", "OUT": "edge_lb.json"},
        {"BACKEND": "trusted-router-control-terminal-c1-backend", "OUT": "other_lb.json"},
    ):
        res = subprocess.run([bash, "-c", hourly_lb_block], cwd=work, env={**env, **extra}, capture_output=True, text=True, check=False)  # noqa: S603
        assert res.returncode == 0, res.stderr

    jres = subprocess.run([bash, "-c", journal_block], cwd=work, env=env, capture_output=True, text=True, check=False)  # noqa: S603
    assert jres.returncode == 0, jres.stderr

    # Run the exact script command from the runbook (pointing at the repo's script path).
    run_cmd = script_block.replace("scripts/fastpath/settle_weight_gate.py", str(SCRIPT))
    sres = subprocess.run([bash, "-c", run_cmd], cwd=work, env=env, capture_output=True, text=True, check=False)  # noqa: S603
    assert sres.returncode == 0, sres.stdout + sres.stderr
    hour_report = json.loads(sres.stdout)
    assert hour_report["gates"]["hard"]["state"] == "met"
    assert hour_report["gates"]["traffic"]["state"] == "met"
    assert hour_report["gates"]["count"]["state"] == "skipped"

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
    for name, block in (("hourly", hourly_lb_block), ("window", window_lb_block), ("journal", journal_block)):
        sub = tmp_path / f"fail_{name}"
        sub.mkdir()
        fres = subprocess.run([bash, "-c", block], cwd=sub, env=fail_env, capture_output=True, text=True, check=False)  # noqa: S603
        assert fres.returncode != 0 and fres.stdout.strip() == "", (name, fres.returncode, fres.stdout, fres.stderr)
    assert list(fail_tmp.iterdir()) == []
