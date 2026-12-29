"""Tests for scripts/fastpath/settle_weight_gate.py and step 5 of docs/runbooks/fastpath-deploy.md."""

from __future__ import annotations

import datetime as dt
import hashlib
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from scripts.fastpath import settle_weight_gate as gate
from tests.test_logging_sampling import matches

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
# The pair the runbook's commands name when NODES is not set.
NODES = ("tr-fastpath-23", "tr-fastpath-24")
SETTLE_URL = "https://trustedrouter.com/internal/gateway/settle"
EXPECTED_GATES = frozenset({"hard", "comparison", "added", "count"})
DEFAULT_NOW_NS = gate.parse_utc_ns("2099-01-01T00:00:00Z")
TEST_RELEASE = "a" * 40
OLD_RELEASE = "b" * 40

_ID_SEQ = itertools.count(1)


@pytest.fixture(autouse=True)
def _fixed_gate_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fix the script's clock later than every fixture fetched time, and its nodes."""
    monkeypatch.setattr(gate, "utc_now_ns", lambda: DEFAULT_NOW_NS)
    # The runbook's commands take the nodes from it when the shell has one.
    monkeypatch.delenv("NODES", raising=False)


def _next_id(prefix: str = "id") -> str:
    return f"{prefix}-{next(_ID_SEQ)}"


def _invocation_id(node: str, process: str) -> str:
    """Return a deterministic 32-hex systemd invocation id for one made-up process."""
    return hashlib.sha256(f"{node}\0{process}".encode()).hexdigest()[:32]


def _next_invocation_id() -> str:
    """Return a unique 32-hex systemd invocation id for a standalone start entry."""
    return f"{next(_ID_SEQ):032x}"


def _ms_to_iso(ms: int) -> str:
    sec, rem = divmod(ms, 1000)
    base = dt.datetime.fromtimestamp(sec, tz=dt.UTC).strftime("%Y-%m-%dT%H:%M:%S")
    return f"{base}.{rem:03d}Z" if rem else f"{base}Z"


def _wrap_lb(
    hour_iso: str,
    entries: list[dict[str, Any]],
    *,
    backend: str = gate.EDGE_BACKEND,
    fetched: str | None = "AUTO",
) -> dict[str, Any]:
    hour_ms = gate.parse_utc_ms(hour_iso)
    end_ms = hour_ms + HOUR
    obj: dict[str, Any] = {
        "backend": backend,
        "start": _ms_to_iso(hour_ms - 30_000),
        "end": _ms_to_iso(end_ms),
        "entries": entries,
    }
    if fetched == "AUTO":
        obj["fetched"] = _ms_to_iso(end_ms + 5 * MINUTE)
    elif fetched is not None:
        obj["fetched"] = fetched
    return obj


GATEWAY_HOSTS = (
    "allyrouter.com",
    "eu.trustedrouter.com",
    "status-eu.trustedrouter.com",
    "status-us.trustedrouter.com",
    "status.allyrouter.com",
    "status.trustedrouter.com",
    "status.uptimerouter.com",
    "trust.allyrouter.com",
    "trust.trustedrouter.com",
    "trust.uptimerouter.com",
    "trustedrouter.com",
    "uptimerouter.com",
    "www.allyrouter.com",
    "www.trustedrouter.com",
    "www.uptimerouter.com",
)


def _url_map_json(
    edge_weight: int,
    other_weight: int | None = None,
    *,
    timeout_seconds: Any = "24",
    host_rules: list[dict[str, Any]] | None = None,
    zero_left_out: bool = True,
) -> dict[str, Any]:
    """As the live map is read, a weight of 0 is left out."""
    c1_weight = 100 - edge_weight if other_weight is None else other_weight

    def weight(value: int) -> dict[str, int]:
        return {} if zero_left_out and value == 0 else {"weight": value}

    rules = (
        [{"hosts": list(GATEWAY_HOSTS), "pathMatcher": "trusted-router-service-surfaces"}]
        if host_rules is None
        else host_rules
    )
    return {
        "name": "trusted-router-control-map",
        "hostRules": rules,
        "pathMatchers": [
            {
                "name": "trusted-router-service-surfaces",
                "pathRules": [
                    {
                        "paths": ["/internal/gateway/settle"],
                        "routeAction": {
                            "timeout": {"seconds": timeout_seconds},
                            "weightedBackendServices": [
                                {
                                    "backendService": (
                                        "https://www.googleapis.com/compute/v1/projects/quill-cloud-proxy/"
                                        "global/backendServices/trusted-router-control-terminal-c1-backend"
                                    ),
                                    **weight(c1_weight),
                                },
                                {
                                    "backendService": (
                                        "https://www.googleapis.com/compute/v1/projects/quill-cloud-proxy/"
                                        "global/backendServices/tr-fastpath-edge-backend"
                                    ),
                                    **weight(edge_weight),
                                },
                            ],
                        },
                    }
                ],
            }
        ],
    }


def _lb(
    status: int | None = 200,
    latency: str | None = "0.100s",
    details: str | None = "response_sent_by_backend",
    severity: str | None = "AUTO",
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
    if severity == "AUTO":
        entry["severity"] = "WARNING" if (status is None or status >= 400) else "INFO"
    elif severity is not None:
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
    severity: str | None = "AUTO",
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


_UNSET: Any = object()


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
    invocation_id: Any = "AUTO",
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
    payload: dict[str, Any] = {"MESSAGE": msg}
    if invocation_id == "AUTO":
        payload["_SYSTEMD_INVOCATION_ID"] = _invocation_id(node, process)
    elif invocation_id is not _UNSET:
        payload["_SYSTEMD_INVOCATION_ID"] = invocation_id
    entry: dict[str, Any] = {
        "labels": {"compute.googleapis.com/resource_name": node, "unit": "fastpath.service"},
        "jsonPayload": payload,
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
    invocation_id: Any = "AUTO",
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
        invocation_id=invocation_id,
    )


def _systemd_start_entry(
    node: str,
    at_ms: int,
    *,
    process: str | None = None,
    release: str = TEST_RELEASE,
    message: str | None = None,
    unit: Any = "fastpath.service",
    syslog_identifier: Any = "systemd",
    invocation_id: Any = "AUTO",
    timestamp: str | None = "AUTO",
    insert_id: str | None = "AUTO",
) -> dict[str, Any]:
    msg = (
        f"Started fastpath.service - TrustedRouter fast admission node ({release})."
        if message is None
        else message
    )
    payload: dict[str, Any] = {"MESSAGE": msg}
    if unit is not _UNSET:
        payload["UNIT"] = unit
    if syslog_identifier is not _UNSET:
        payload["SYSLOG_IDENTIFIER"] = syslog_identifier
    if invocation_id == "AUTO":
        payload["INVOCATION_ID"] = _invocation_id(node, process) if process is not None else _next_invocation_id()
    elif invocation_id is not _UNSET:
        payload["INVOCATION_ID"] = invocation_id
    entry: dict[str, Any] = {
        "labels": {"compute.googleapis.com/resource_name": node, "unit": "init.scope"},
        "jsonPayload": payload,
    }
    if timestamp == "AUTO":
        entry["timestamp"] = _ms_to_iso(at_ms)
    elif timestamp is not None:
        entry["timestamp"] = timestamp
    if insert_id == "AUTO":
        entry["insertId"] = _next_id("sys")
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
    invocation_id: Any = "AUTO",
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
    payload: dict[str, Any] = {"MESSAGE": msg}
    if invocation_id == "AUTO":
        payload["_SYSTEMD_INVOCATION_ID"] = _invocation_id(node, process)
    elif invocation_id is not _UNSET:
        payload["_SYSTEMD_INVOCATION_ID"] = invocation_id
    entry: dict[str, Any] = {
        "labels": {"compute.googleapis.com/resource_name": node, "unit": "fastpath.service"},
        "jsonPayload": payload,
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
    process: str = "p1",
    invocation_id: Any = "AUTO",
    timestamp: str | None = "AUTO",
    insert_id: str | None = "AUTO",
) -> dict[str, Any]:
    msg = f"fastpath.settle_differs authorization_id={auth_id} what=answer python=200 members=data"
    payload: dict[str, Any] = {"MESSAGE": msg}
    if invocation_id == "AUTO":
        payload["_SYSTEMD_INVOCATION_ID"] = _invocation_id(node, process)
    elif invocation_id is not _UNSET:
        payload["_SYSTEMD_INVOCATION_ID"] = invocation_id
    entry: dict[str, Any] = {
        "labels": {"compute.googleapis.com/resource_name": node, "unit": "fastpath.service"},
        "jsonPayload": payload,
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
    base_differs_n1: int = 0,
    close_differs_n1: int | None = None,
    start_ms: int = START_MS,
    end_ms: int = END_MS,
    narrow_start_ms: int | None = None,
    narrow_end_ms: int | None = None,
    compare_close: bool = False,
) -> list[dict[str, Any]]:
    """Build two steady processes covering [start_ms, end_ms) across NODES with
    lines around both wide and narrow boundaries."""
    a1 = passes_n1 if arrived_n1 is None else arrived_n1
    a2 = passes_n2 if arrived_n2 is None else arrived_n2
    d_close = base_differs_n1 if close_differs_n1 is None else close_differs_n1
    n_start = start_ms if narrow_start_ms is None else narrow_start_ms
    n_end = end_ms if narrow_end_ms is None else narrow_end_ms
    started = start_ms - 10 * MINUTE
    wbase = start_ms - 30_000
    nbase = n_start + 30_000
    nclose = n_end - 30_000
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

    s1_base: dict[str, int] = {"arrived": base_arrived + base_differs_n1, "same": base_arrived}
    if base_differs_n1:
        s1_base["differs"] = base_differs_n1
    s1_close: dict[str, int] = {"arrived": base_arrived + a1 + d_close, "same": base_arrived + a1}
    if d_close:
        s1_close["differs"] = d_close

    entries = [
        # p1 on NODES[0]: wide baseline, narrow baseline, narrow close, wide close.
        _pass_entry(NODES[0], "p1", started, wbase, added={"le_5ms": base_passes}, cut=base_cut_1),
        _pass_entry(NODES[0], "p1", started, nbase, added={"le_5ms": base_passes}, cut=base_cut_1),
        _pass_entry(
            NODES[0], "p1", started, nclose, added=n1_added, status=n1_status, aborted=aborted_n1, cut=cut_n1
        ),
        _pass_entry(
            NODES[0], "p1", started, wclose, added=n1_added, status=n1_status, aborted=aborted_n1, cut=cut_n1
        ),
        _settle_entry(NODES[0], "p1", wbase, totals=s1_base, held_back={}),
        _settle_entry(NODES[0], "p1", nbase, totals=s1_base, held_back={}),
        _settle_entry(NODES[0], "p1", nclose, totals=s1_close, held_back={}),
        _settle_entry(NODES[0], "p1", wclose, totals=s1_close, held_back={}),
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
    # Spans past 72 hours need snapshots around the hold point H = start_ms + 72h.
    hold_ms = start_ms + gate.HOLD_MS
    if end_ms > hold_ms:
        h_before = hold_ms - 30_000
        h_after = hold_ms + 30_000
        if h_before > nbase and h_after < nclose:
            entries.extend([
                _pass_entry(
                    NODES[0], "p1", started, h_before, added=n1_added, status=n1_status, aborted=aborted_n1, cut=cut_n1
                ),
                _pass_entry(
                    NODES[0], "p1", started, h_after, added=n1_added, status=n1_status, aborted=aborted_n1, cut=cut_n1
                ),
                _pass_entry(NODES[1], "p2", started, h_before, added={"le_5ms": base_passes + passes_n2}, cut=cut_n2),
                _pass_entry(NODES[1], "p2", started, h_after, added={"le_5ms": base_passes + passes_n2}, cut=cut_n2),
            ])
    if compare_close:
        cmp_close = end_ms + 5 * MINUTE + 30_000
        entries.extend([
            _settle_entry(NODES[0], "p1", cmp_close, totals=s1_close, held_back={}),
            _settle_entry(NODES[1], "p2", cmp_close, totals={"arrived": base_arrived + a2, "same": base_arrived + a2}),
        ])
    return entries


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


def _leading_invocation_id(journal_path: Path, node: str) -> str:
    """The invocation id of the first process whose passes the journal has on node."""
    for entry in json.loads(journal_path.read_text(encoding="utf-8")):
        if entry["labels"].get("compute.googleapis.com/resource_name") == node:
            found = entry["jsonPayload"].get("_SYSTEMD_INVOCATION_ID")
            if isinstance(found, str) and "settle pass total: " in entry["jsonPayload"]["MESSAGE"]:
                return found
    return _next_invocation_id()


def _run_gate(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    *,
    weight: int = 50,
    configured_weight: int | None = None,
    scope: str = "pool",
    start: str | None = _UNSET,
    end: str | None = _UNSET,
    applied: str | None = None,
    next_applied: str | None = None,
    previous_end: str | None = None,
    handoff: str | None = "AUTO",
    ramp: str | None = "AUTO",
    way_back: str | Path | None = "AUTO",
    closing: bool = False,
    nodes: str = ",".join(NODES),
    edge_lb: list[dict[str, Any]] | dict[str, list[dict[str, Any]]] | None = None,
    other_lb: list[dict[str, Any]] | dict[str, list[dict[str, Any]]] | None = None,
    journal: list[dict[str, Any]] | None = None,
    restart_journal: list[dict[str, Any]] | None | str | Path = "AUTO",
    release: str | None = "AUTO",
    compare: list[dict[str, Any]] | None | str = "AUTO",
    extra_args: list[str] | None = None,
) -> tuple[int, dict[str, Any] | None, str]:
    start_arg: str | None = (START_ISO if applied is None else None) if start is _UNSET else start
    end_arg: str | None = (END_ISO if not (closing and next_applied is not None) else None) if end is _UNSET else end

    wide_start_val = START_MS
    narrow_start_val = START_MS
    if applied is not None:
        parts = applied.split(",")
        if len(parts) == 2 and gate.UTC_ISO_RE.fullmatch(parts[0]) and gate.UTC_ISO_RE.fullmatch(parts[1]):
            wide_start_val = gate.parse_utc_ms(parts[0])
            narrow_start_val = gate.parse_utc_ms(parts[1]) + 5 * MINUTE
    elif start_arg is not None and gate.UTC_ISO_RE.fullmatch(start_arg):
        wide_start_val = gate.parse_utc_ms(start_arg)
        narrow_start_val = wide_start_val

    wide_end_val = END_MS
    narrow_end_val = END_MS
    if next_applied is not None:
        parts = next_applied.split(",")
        if len(parts) == 2 and gate.UTC_ISO_RE.fullmatch(parts[0]) and gate.UTC_ISO_RE.fullmatch(parts[1]):
            narrow_end_val = gate.parse_utc_ms(parts[0])
            wide_end_val = gate.parse_utc_ms(parts[1]) + 5 * MINUTE
    elif end_arg is not None and gate.UTC_ISO_RE.fullmatch(end_arg):
        wide_end_val = gate.parse_utc_ms(end_arg)
        narrow_end_val = wide_end_val

    if applied is None and next_applied is None and wide_end_val > wide_start_val and (wide_end_val - wide_start_val) % HOUR == 0:
        default_hours = [_ms_to_iso(wide_start_val + k * HOUR) for k in range((wide_end_val - wide_start_val) // HOUR)]
    elif wide_end_val > wide_start_val:
        first_h = (wide_start_val // HOUR) * HOUR
        last_h = ((wide_end_val - 1) // HOUR) * HOUR
        default_hours = [_ms_to_iso(h) for h in range(first_h, last_h + 1, HOUR)]
    else:
        default_hours = [START_ISO]

    def write_lb_map(
        prefix: str,
        raw: list[dict[str, Any]] | dict[str, list[dict[str, Any]]] | None,
        default_fn: Any,
        backend_name: str,
    ) -> list[str]:
        if isinstance(raw, dict):
            items = list(raw.items())
        elif raw is None:
            first_ts = _ms_to_iso(gate.parse_utc_ms(default_hours[0]) + 30 * MINUTE)
            items = [(default_hours[0], [default_fn(timestamp=first_ts) for _ in range(100)])]
            for h in default_hours[1:]:
                items.append((h, []))
        else:
            items = [(default_hours[0], raw)] + [(h, []) for h in default_hours[1:]]
        specs: list[str] = []
        for idx, (hour_key, entries) in enumerate(items):
            p = tmp_path / f"{prefix}_{idx}.json"
            p.write_text(json.dumps(_wrap_lb(hour_key, entries, backend=backend_name)), encoding="utf-8")
            specs.append(f"{hour_key}={p}")
        return specs

    edge_specs = write_lb_map("edge_lb", edge_lb, _lb, gate.EDGE_BACKEND)
    other_specs = write_lb_map("other_lb", other_lb, _other_lb, gate.OTHER_BACKEND)
    journal_path = tmp_path / "journal.json"
    closing_without_compare = closing and (compare is None or compare == "AUTO")
    journal_path.write_text(
        json.dumps(
            _steady_journal(
                start_ms=wide_start_val,
                end_ms=wide_end_val,
                narrow_start_ms=narrow_start_val,
                narrow_end_ms=narrow_end_val,
                compare_close=closing_without_compare,
            )
            if journal is None
            else journal
        ),
        encoding="utf-8",
    )
    cw = weight if configured_weight is None else configured_weight
    argv = [
        "--weight",
        str(weight),
        "--configured-weight",
        str(cw),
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
    if start_arg is not None:
        argv.extend(["--start", start_arg])
    if end_arg is not None:
        argv.extend(["--end", end_arg])
    if applied is not None:
        argv.extend(["--applied", applied])
    if next_applied is not None:
        argv.extend(["--next-applied", next_applied])
    if closing:
        argv.append("--closing")
    if previous_end is not None:
        argv.extend(["--previous-end", previous_end])
    has_extra_handoff = any(a == "--handoff" or a.startswith("--handoff=") for a in (extra_args or ()))
    if handoff == "AUTO":
        if (
            scope == "pool"
            and start_arg is not None
            and applied is None
            and weight in gate.NEXT_WEIGHT.values()
            and previous_end is None
            and not has_extra_handoff
        ):
            auto_b0 = wide_start_val - 2 * HOUR
            auto_b1 = auto_b0 + 30_000
            argv.extend(["--handoff", f"{weight},{_ms_to_iso(auto_b0)},{_ms_to_iso(auto_b1)}"])
    elif handoff is not None:
        argv.extend(["--handoff", handoff])
    has_extra_ramp = any(a == "--ramp" or a.startswith("--ramp=") for a in (extra_args or ()))
    if ramp == "AUTO":
        if scope == "pool" and weight > 0 and not has_extra_ramp:
            if weight == 1 and applied is not None:
                try:
                    gate.parse_applied_window(applied, "--applied")
                except gate.Refused:
                    auto_r0 = wide_start_val - 3 * HOUR
                    argv.extend(["--ramp", f"{_ms_to_iso(auto_r0)},{_ms_to_iso(auto_r0 + 30_000)}"])
                else:
                    argv.extend(["--ramp", applied])
            else:
                ramp_anchor = wide_start_val
                if handoff is not None and handoff != "AUTO":
                    try:
                        _, h0_val, _, _, _ = gate.parse_handoff(handoff)
                    except gate.Refused:
                        pass
                    else:
                        ramp_anchor = min(ramp_anchor, h0_val)
                if next_applied is not None:
                    try:
                        na0_val, _, _, _ = gate.parse_applied_window(next_applied, "--next-applied")
                    except gate.Refused:
                        pass
                    else:
                        ramp_anchor = min(ramp_anchor, na0_val)
                auto_r0 = ramp_anchor - 3 * HOUR
                argv.extend(["--ramp", f"{_ms_to_iso(auto_r0)},{_ms_to_iso(auto_r0 + 30_000)}"])
    elif ramp is not None:
        argv.extend(["--ramp", ramp])
    has_extra_way_back = any(a == "--way-back" or a.startswith("--way-back=") for a in (extra_args or ()))
    if way_back == "AUTO":
        if not has_extra_way_back:
            argv.extend(["--way-back", str(tmp_path / "way_back.txt")])
    elif way_back is not None:
        argv.extend(["--way-back", str(way_back)])
    has_extra_release = any(a == "--release" or a.startswith("--release=") for a in (extra_args or ()))
    rj_release = TEST_RELEASE
    if release == "AUTO":
        if scope == "pool" and start_arg is not None and applied is None and not has_extra_release:
            argv.extend(["--release", TEST_RELEASE])
    elif release is not None:
        argv.extend(["--release", release])
        rj_release = release
    if restart_journal == "AUTO":
        if scope == "pool" and start_arg is not None and applied is None:
            first_node = nodes.split(",")[0] or NODES[0]
            rj_path = tmp_path / "restart_journal.json"
            rj_path.write_text(
                json.dumps(
                    [
                        _systemd_start_entry(
                            first_node,
                            wide_start_val - 10 * MINUTE,
                            release=rj_release,
                            invocation_id=_leading_invocation_id(journal_path, first_node),
                        )
                    ]
                ),
                encoding="utf-8",
            )
            argv.extend(["--restart-journal", str(rj_path)])
    elif isinstance(restart_journal, (str, Path)):
        argv.extend(["--restart-journal", str(restart_journal)])
    elif restart_journal is not None:
        rj_path = tmp_path / "restart_journal.json"
        rj_path.write_text(json.dumps(restart_journal), encoding="utf-8")
        argv.extend(["--restart-journal", str(rj_path)])
    if compare == "AUTO":
        if weight > 0 and scope == "hour":
            cmp_path = tmp_path / "compare.json"
            cmp_path.write_text(
                json.dumps(_steady_compare(start_ms=wide_start_val, end_ms=wide_end_val)),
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
    """Rules A and H: only hard, comparison, added, and count exist; rate gates,
    checkpoints, z, delta-method variance, and 10x sampling expansion are removed;
    step 5 materiality matches."""
    for removed_attr in (
        "binomial_direct_bounds",
        "_one_sided_rate_gate",
        "RATE_DIFF_MAX",
        "RATE_Z",
        "RATE_WEIGHTS",
        "RATE_CHECKPOINT_HOURS",
        "SAMPLED_SEVERITIES",
    ):
        assert not hasattr(gate, removed_attr), removed_attr

    for w in (0, 1, 5, 50, 100):
        for sc in ("hour", "pool"):
            other_entries = [] if w == 100 else [_other_lb() for _ in range(100)]
            code, out, _ = _run_gate(
                tmp_path,
                capsys,
                weight=w,
                scope=sc,
                start=START_ISO,
                end=END_ISO,
                other_lb=other_entries,
                journal=_steady_journal(500, 500, start_ms=START_MS, end_ms=END_MS),
            )
            assert out is not None, (w, sc)
            assert set(out["gates"]) == EXPECTED_GATES
            assert out["configured_weight"] == w
            for dropped in (
                "unsuccessful",
                "slow",
                "traffic",
                "typical",
                "front_door",
                "answers",
                "latency",
                "tail",
                "adverse",
            ):
                assert dropped not in out["gates"]
            assert "reference_lb" not in out
            for lb_key in ("edge_lb", "other_lb"):
                assert "all" not in out[lb_key]
                assert "rows" not in out[lb_key]
                assert "quick_by_status" not in out[lb_key]
            if w == 0:
                assert code == 0
                assert out["gates"]["hard"]["state"] == "met"
                for g in ("comparison", "added", "count"):
                    assert out["gates"][g]["state"] == "skipped", (w, sc, g)
            elif sc == "hour":
                assert code == 0
                assert out["gates"]["hard"]["state"] == "met"
                assert out["gates"]["comparison"]["state"] == "met"
                for g in ("added", "count"):
                    assert out["gates"][g]["state"] == "skipped", (w, sc, g)
            else:
                assert code == 0
                assert out["gates"]["hard"]["state"] == "met"
                assert out["gates"]["comparison"]["state"] == "skipped"
                assert out["gates"]["added"]["state"] == "met"
                assert out["gates"]["count"]["state"] == "met"

    # Removed CLI flags fail argument parsing.
    for flag in ("--reference-lb", "--reference-start", "--reference-end"):
        with pytest.raises(SystemExit) as exc_info:
            gate.main([
                "--weight", "100", "--configured-weight", "100",
                "--start", START_ISO, "--end", END_ISO, "--scope", "pool",
                "--nodes", ",".join(NODES), "--edge-lb", f"{START_ISO}=a.json",
                "--other-lb", f"{START_ISO}=b.json", "--journal", "j.json", flag, "x",
            ])
        assert exc_info.value.code == 2

    # Materiality paragraph and gate list in step 5 match Rule H.
    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    flat = " ".join(step5.split())
    for required in (
        "defaultSettleBeforeTerminal",
        "What the edge can do to a settle is counted whole, by the edge's own totals (added, cut, unanswered, aborted, and Python's status) and by the load balancer's failures to reach the edge, which the 10% sample never drops, so no gate estimates a rate from samples.",
        "Python's answers and time are its own on either path, since the edge passes the request through (step 11, when the edge answers, has its own gates).",
        "Time before the edge's handler is the load balancer's connection to a node, which the change does not alter, and the gateway's 2 s wait bounds it for callers.",
        "At 100, nothing runs beside the edge, and the gateway alerts named below read its failures.",
        "any settle the edge itself fails, cuts, throttles or leaves unanswered (stops the step)",
        "added time of more than 25 ms on more than one settle in ten, more than 100 ms on more than one in a hundred, more than 250 ms on more than one in 500, or more than a second on more than one",
        "the load balancer's configured settle route weights matching the step's weight (no measured traffic share)",
        "and any difference in the comparison.",
        "No rate gate or hourly statistical gate remains.",
    ):
        assert required in flat, required
    for forbidden in (
        "`unsuccessful`",
        "`slow`",
        "unsuccessful answers",
        "hour checkpoints",
        "2.128",
        "delta method",
        "90*Q",
        "10*Q",
        "`traffic`",
        "binomial bounds",
        "`typical`",
        "`front_door`",
        "`answers`",
        "--reference-lb",
    ):
        assert forbidden not in flat, forbidden


def test_configured_weight_replaces_measured_traffic_share(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Findings 1 and 2 (Rule A): measured traffic share and binomial bounds are dropped;
    the script requires --configured-weight matching --weight and refuses mismatches;
    the runbook reads trusted-router-control-map and validates both backends."""
    # Finding 1 scenario: weight 1, 140 edge passes (10 outside narrow), 900 retained direct successes.
    # Passes when configured weight matches 1; refused when configured weight differs.
    started = START_MS - 10 * MINUTE
    f1_journal = [
        _pass_entry(NODES[0], "p1", started, START_MS - 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={"le_5ms": 105}),
        _pass_entry(NODES[0], "p1", started, END_MS - 30_000, added={"le_5ms": 235}),
        _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 240}),
        _settle_entry(NODES[0], "p1", START_MS - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "p1", END_MS + 30_000, totals={"arrived": 240, "same": 240}),
        *_steady_journal(0, 0)[8:],
    ]
    code_f1, out_f1, _ = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        configured_weight=1,
        scope="pool",
        edge_lb=[_lb() for _ in range(14)],
        other_lb=[_other_lb() for _ in range(900)],
        journal=f1_journal,
    )
    assert code_f1 == 0 and out_f1 is not None
    assert "traffic" not in out_f1["gates"]
    assert out_f1["configured_weight"] == 1

    # Finding 2 scenario: weight 100, 3,000 edge passes and 31 direct quick successes.
    # No measured traffic gate; passes when configured weight is 100, refused when different.
    code_f2, out_f2, _ = _run_gate(
        tmp_path,
        capsys,
        weight=100,
        configured_weight=100,
        scope="pool",
        edge_lb=[_lb() for _ in range(300)],
        other_lb=[_other_lb() for _ in range(31)],
        journal=_steady_journal(1500, 1500),
    )
    assert code_f2 == 0 and out_f2 is not None
    assert "traffic" not in out_f2["gates"]

    # Any configured weight differing from --weight refuses the read (exit 2).
    for w, cw in ((0, 1), (1, 0), (1, 5), (5, 50), (50, 5), (50, 25), (100, 50), (100, 99), (50, -1), (50, 101)):
        code_bad, out_bad, err_bad = _run_gate(
            tmp_path, capsys, weight=w, configured_weight=cw, scope="hour", edge_lb=[], other_lb=[]
        )
        assert code_bad == 2 and out_bad is None and "configured-weight" in err_bad, (w, cw)

    # Omitting --configured-weight fails CLI argument parsing with exit 2.
    with pytest.raises(SystemExit) as exc_info:
        gate.main([
            "--weight", "50", "--start", START_ISO, "--end", END_ISO, "--scope", "hour",
            "--nodes", ",".join(NODES), "--edge-lb", f"{START_ISO}=a.json",
            "--other-lb", f"{START_ISO}=b.json", "--journal", "j.json",
        ])
    assert exc_info.value.code == 2

    # Runbook URL map block reads trusted-router-control-map and validates weights and timeout.
    bash = shutil.which("bash") or "/bin/bash"
    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    blocks = [textwrap.dedent(b) for b in re.findall(r"```bash\n(.*?)```", step5, flags=re.S)]
    weight_block = next(b for b in blocks if "url-maps describe trusted-router-control-map" in b)
    assert "--global --project=quill-cloud-proxy --format=json" in weight_block

    for ok_w, left_out, edge_first in (
        (0, True, False), (0, False, False), (1, True, False), (5, True, False), (50, True, False),
        (100, True, False), (100, False, False), (0, True, True), (5, True, True), (100, True, True),
    ):
        sub = tmp_path / f"um_ok_{ok_w}_{left_out}_{edge_first}"
        sub.mkdir()
        sbin = sub / "bin"
        sbin.mkdir()
        url_map = _url_map_json(ok_w, zero_left_out=left_out)
        if edge_first:
            [ok_rule] = url_map["pathMatchers"][0]["pathRules"]
            ok_rule["routeAction"]["weightedBackendServices"].reverse()
        payload = json.dumps(url_map)
        (sbin / "gcloud").write_text(f"#!/usr/bin/env bash\nprintf '%s\\n' '{payload}'\n", encoding="utf-8")
        (sbin / "gcloud").chmod(0o755)
        (sbin / "python3").symlink_to(sys.executable)
        res = subprocess.run(  # noqa: S603
            [bash, "-c", weight_block],
            cwd=sub,
            env={**os.environ, "HOME": str(sub), "PATH": f"{sbin}:{os.environ['PATH']}"},
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0 and res.stdout == "", (ok_w, res.stdout, res.stderr)
        assert (sub / ".tr-settle-weight" / "configured_weight.txt").read_text(encoding="utf-8").strip() == str(ok_w)

    # Bad URL maps (weights not summing to 100, wrong timeout, wrong backend) fail closed.
    bad_maps = {
        "sum_not_100": _url_map_json(50, 40),
        "no_weight": _url_map_json(0, 0),
        "one_left_out_of_50": _url_map_json(50, 0),
        "null_weight": _url_map_json(100, None, zero_left_out=False),
        "bool_weight": _url_map_json(True, 99),  # type: ignore[arg-type]
        "float_weight": _url_map_json(50.0, 50),  # type: ignore[arg-type]
        "false_weight": _url_map_json(100, False, zero_left_out=False),
        "float_zero_weight": _url_map_json(100, 0.0, zero_left_out=False),  # type: ignore[arg-type]
        "below_0": _url_map_json(-1, 101),
        "over_100": _url_map_json(101, -1),
        "sum_over_100": _url_map_json(50, 51),
        "extra_key": _url_map_json(100),
        "extra_key_beside_weight": _url_map_json(50),
        "no_backend": _url_map_json(100),
        "bad_timeout": _url_map_json(50, timeout_seconds="8"),
        "wrong_backend": {
            "hostRules": [{"hosts": list(GATEWAY_HOSTS), "pathMatcher": "trusted-router-service-surfaces"}],
            "pathMatchers": [
                {
                    "name": "trusted-router-service-surfaces",
                    "pathRules": [
                        {
                            "paths": ["/internal/gateway/settle"],
                            "routeAction": {
                                "timeout": {"seconds": "24"},
                                "weightedBackendServices": [
                                    {"backendService": ".../trusted-router-control-backend", "weight": 50},
                                    {"backendService": ".../tr-fastpath-edge-backend", "weight": 50},
                                ],
                            },
                        }
                    ],
                }
            ],
        },
    }
    [null_rule] = bad_maps["null_weight"]["pathMatchers"][0]["pathRules"]
    null_rule["routeAction"]["weightedBackendServices"][0]["weight"] = None
    for label in ("extra_key", "extra_key_beside_weight"):
        [extra_rule] = bad_maps[label]["pathMatchers"][0]["pathRules"]
        extra_rule["routeAction"]["weightedBackendServices"][0]["headerAction"] = {}
    [no_backend_rule] = bad_maps["no_backend"]["pathMatchers"][0]["pathRules"]
    no_backend_rule["routeAction"]["weightedBackendServices"][0] = {"weight": 0}
    for label, obj in bad_maps.items():
        sub = tmp_path / f"um_bad_{label}"
        sub.mkdir()
        sbin = sub / "bin"
        sbin.mkdir()
        payload = json.dumps(obj)
        (sbin / "gcloud").write_text(f"#!/usr/bin/env bash\nprintf '%s\\n' '{payload}'\n", encoding="utf-8")
        (sbin / "gcloud").chmod(0o755)
        (sbin / "python3").symlink_to(sys.executable)
        res = subprocess.run(  # noqa: S603
            [bash, "-c", weight_block],
            cwd=sub,
            env={**os.environ, "HOME": str(sub), "PATH": f"{sbin}:{os.environ['PATH']}"},
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode != 0 and res.stdout == "" and not (sub / ".tr-settle-weight" / "configured_weight.txt").exists(), label


def test_dropping_quick_backend_sent_successes_leaves_output_unchanged(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Findings 1 and 2 (Rule A): no gate reads a sampled entry; dropping every quick
    backend-sent success from both LB files leaves the script's output and exit code
    unchanged, and low-volume Finding 2 holds on count instead of falsely missing."""
    quick_edge = [
        _lb(200, "0.050s", severity="INFO"),
        _lb(202, "0.100s", severity="DEFAULT"),
        _lb(200, "0.999s", severity="NOTICE"),
        _lb(200, "0.080s", severity="WARNING"),
        _lb(202, "0.040s", severity=None),
        _lb(200, "0.060s", preview=True),
    ]
    adverse_edge = [
        _lb(200, "1.200s"),
        _lb(400, "0.030s"),
        _lb(503, "0.200s", "response_sent_by_backend"),
        _lb(None, "0.020s", "client_disconnected_before_any_response"),
        _lb(200, "0.050s", "client_disconnected_after_partial_response"),
    ]
    quick_other = [
        _other_lb(200, "0.050s", severity="INFO"),
        _other_lb(202, "0.100s", severity="DEFAULT"),
        _other_lb(200, "0.080s", severity="WARNING"),
        _other_lb(200, "0.060s", preview=True),
    ]
    adverse_other = [
        _other_lb(200, "1.500s"),
        _other_lb(404, "0.010s"),
        _other_lb(429, "0.010s"),
        _other_lb(500, "0.200s", "response_sent_by_backend"),
        _other_lb(None, "0.020s", "client_disconnected_before_any_response"),
    ]

    for w in (0, 1, 5, 50, 100):
        for sc in ("hour", "pool"):
            c_with, o_with, e_with = _run_gate(
                tmp_path,
                capsys,
                weight=w,
                scope=sc,
                edge_lb=quick_edge + adverse_edge,
                other_lb=quick_other + adverse_other,
                journal=_steady_journal(500, 500),
            )
            c_drop, o_drop, e_drop = _run_gate(
                tmp_path,
                capsys,
                weight=w,
                scope=sc,
                edge_lb=adverse_edge,
                other_lb=adverse_other,
                journal=_steady_journal(500, 500),
            )
            assert c_with == c_drop == 0, (w, sc, e_with, e_drop)
            assert o_with == o_drop and o_with is not None, (w, sc)
            assert json.dumps(o_with, sort_keys=True) == json.dumps(o_drop, sort_keys=True)

    # Finding 1 scenario (weight 50, 6h): 1,050 edge slow successes, 1,039 direct slow
    # successes with 0 vs 11 quick direct successes. No rate gate exists and dropping the
    # quick successes produces the exact same output.
    end_6h = _ms_to_iso(START_MS + 6 * HOUR)
    end_6h_ms = START_MS + 6 * HOUR
    f1_edge = [_lb(200, "1.200s") for _ in range(1050)]
    f1_other_slow = [_other_lb(200, "1.200s") for _ in range(1039)]
    f1_other_with_quick = f1_other_slow + [_other_lb(200, "0.100s") for _ in range(11)]
    c_f1_a, o_f1_a, _ = _run_gate(
        tmp_path,
        capsys,
        weight=50,
        scope="pool",
        start=START_ISO,
        end=end_6h,
        edge_lb=f1_edge,
        other_lb=f1_other_with_quick,
        journal=_steady_journal(525, 525, start_ms=START_MS, end_ms=end_6h_ms),
    )
    c_f1_b, o_f1_b, _ = _run_gate(
        tmp_path,
        capsys,
        weight=50,
        scope="pool",
        start=START_ISO,
        end=end_6h,
        edge_lb=f1_edge,
        other_lb=f1_other_slow,
        journal=_steady_journal(525, 525, start_ms=START_MS, end_ms=end_6h_ms),
    )
    assert c_f1_a == c_f1_b == 0 and o_f1_a == o_f1_b and o_f1_a is not None
    assert "slow" not in o_f1_a["gates"] and "unsuccessful" not in o_f1_a["gates"]

    # Finding 2 scenario (weight 5, 6h): 1 slow among 20 edge requests (0 retained quick),
    # 19 slow among 380 direct requests (36 retained quick), count 20 < 500. Holds with
    # exit 3 on count instead of falsely missing with exit 1, and dropping quick successes
    # leaves output unchanged.
    f2_edge_slow = [_lb(200, "1.200s")]
    f2_other_slow = [_other_lb(200, "1.200s") for _ in range(19)]
    f2_other_with_quick = f2_other_slow + [_other_lb(200, "0.100s") for _ in range(36)]
    c_f2_a, o_f2_a, _ = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        scope="pool",
        start=START_ISO,
        end=end_6h,
        edge_lb=f2_edge_slow,
        other_lb=f2_other_with_quick,
        journal=_steady_journal(20, 0, start_ms=START_MS, end_ms=end_6h_ms),
    )
    c_f2_b, o_f2_b, _ = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        scope="pool",
        start=START_ISO,
        end=end_6h,
        edge_lb=f2_edge_slow,
        other_lb=f2_other_slow,
        journal=_steady_journal(20, 0, start_ms=START_MS, end_ms=end_6h_ms),
    )
    assert c_f2_a == c_f2_b == 3 and o_f2_a == o_f2_b and o_f2_a is not None
    assert o_f2_a["gates"]["count"]["state"] == "not_met"
    assert o_f2_a["gates"]["added"]["state"] == "met"


def test_pool_72h_hold_exit_5_for_count_and_added(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Rule A: exit 5 is kept for a positive-weight pool still not met at or past
    72 hours (count or added), held for a person to decide; precedence at 72 hours
    remains 4 > 1 > 5 > 0."""
    end_71h = _ms_to_iso(START_MS + 71 * HOUR)
    end_71h_ms = START_MS + 71 * HOUR
    end_72h = _ms_to_iso(START_MS + 72 * HOUR)
    end_72h_ms = START_MS + 72 * HOUR
    end_73h = _ms_to_iso(START_MS + 73 * HOUR)
    end_73h_ms = START_MS + 73 * HOUR

    # Count not met: exit 3 at 71h, exit 5 at 72h and 73h.
    for end_iso, end_ms, want in ((end_71h, end_71h_ms, 3), (end_72h, end_72h_ms, 5), (end_73h, end_73h_ms, 5)):
        code_c, out_c, _ = _run_gate(
            tmp_path,
            capsys,
            weight=50,
            scope="pool",
            start=START_ISO,
            end=end_iso,
            edge_lb=[],
            other_lb=[],
            journal=_steady_journal(400, 400, start_ms=START_MS, end_ms=end_ms),
        )
        assert code_c == want and out_c is not None, (end_iso, code_c)
        assert out_c["gates"]["count"]["state"] == "not_met"
        assert out_c["gates"]["added"]["state"] == "met"

    # Added not met (wide vs narrow bounds disagree with count met): exit 3 at 71h, exit 5 at 72h.
    def disagree_journal(end_ms: int) -> list[dict[str, Any]]:
        started = START_MS - 10 * MINUTE
        p1 = [
            _pass_entry(NODES[0], "p1", started, START_MS - 30_000, added={"le_5ms": 100}),
            _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={"le_5ms": 100, "gt_1s": 1}),
            _pass_entry(NODES[0], "p1", started, end_ms - 30_000, added={"le_5ms": 599, "gt_1s": 2}),
            _pass_entry(NODES[0], "p1", started, end_ms + 30_000, added={"le_5ms": 599, "gt_1s": 2}),
            _settle_entry(NODES[0], "p1", START_MS - 30_000, totals={"arrived": 100, "same": 100}),
            _settle_entry(NODES[0], "p1", end_ms + 30_000, totals={"arrived": 601, "same": 601}),
        ]
        return p1 + _steady_journal(500, 500, start_ms=START_MS, end_ms=end_ms)[8:]

    for end_iso, end_ms, want in ((end_71h, end_71h_ms, 3), (end_72h, end_72h_ms, 5)):
        code_a, out_a, _ = _run_gate(
            tmp_path,
            capsys,
            weight=50,
            scope="pool",
            start=START_ISO,
            end=end_iso,
            edge_lb=[],
            other_lb=[],
            journal=disagree_journal(end_ms),
        )
        assert code_a == want and out_a is not None, (end_iso, code_a)
        assert out_a["gates"]["added"]["state"] == "not_met"
        assert out_a["gates"]["count"]["state"] == "met"

    # At 72h and 73h when count and added are met, the pool exits 0.
    for end_iso, end_ms in ((end_72h, end_72h_ms), (end_73h, end_73h_ms)):
        code_ok, out_ok, _ = _run_gate(
            tmp_path,
            capsys,
            weight=50,
            scope="pool",
            start=START_ISO,
            end=end_iso,
            edge_lb=[],
            other_lb=[],
            journal=_steady_journal(500, 500, start_ms=START_MS, end_ms=end_ms),
        )
        assert code_ok == 0 and out_ok is not None, end_iso

    # Precedence at 72 hours: stop (4) > missed (1) > hold (5) > met (0).
    c_72_stop, o_72_stop, _ = _run_gate(
        tmp_path,
        capsys,
        weight=50,
        scope="pool",
        start=START_ISO,
        end=end_72h,
        edge_lb=[_lb(502, "0.100s")],
        other_lb=[],
        journal=_steady_journal(100, 0, start_ms=START_MS, end_ms=end_72h_ms),
    )
    assert c_72_stop == 4 and o_72_stop is not None and o_72_stop["gates"]["hard"]["state"] == "stop"

    c_72_miss, o_72_miss, _ = _run_gate(
        tmp_path,
        capsys,
        weight=50,
        scope="pool",
        start=START_ISO,
        end=end_72h,
        edge_lb=[],
        other_lb=[],
        journal=_steady_journal(100, 0, added_n1={"le_5ms": 95, "gt_1s": 5}, start_ms=START_MS, end_ms=end_72h_ms),
    )
    assert c_72_miss == 1 and o_72_miss is not None and o_72_miss["gates"]["added"]["state"] == "missed"

    # Weight 0 never exits 5 even at 72h (stays exit 3 when hard is not_met without cut).
    c_w0, o_w0, _ = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        scope="pool",
        start=START_ISO,
        end=end_72h,
        edge_lb=[],
        other_lb=[],
        journal=_steady_journal(0, 0, cut_n1=None, cut_n2=None, start_ms=START_MS, end_ms=end_72h_ms),
    )
    assert c_w0 == 3 and o_w0 is not None and o_w0["gates"]["hard"]["state"] == "not_met"


def test_lb_recorded_backend_validation_empty_and_nonempty(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Finding 3 (Rule B): every LB file records its queried backend beside its interval;
    passing an empty direct file for both backends at weight 100, swapping backends, or
    omitting the backend field is refused with exit 2."""
    j_path = tmp_path / "j_f3.json"
    j_path.write_text(json.dumps(_steady_journal(500, 500)), encoding="utf-8")
    rj_path = tmp_path / "rj_f3.json"
    rj_path.write_text(json.dumps([_systemd_start_entry(NODES[0], START_MS - 10 * MINUTE, process="p1")]), encoding="utf-8")

    empty_direct = tmp_path / "empty_direct.json"
    empty_direct.write_text(json.dumps(_wrap_lb(START_ISO, [], backend=gate.OTHER_BACKEND)), encoding="utf-8")
    empty_edge = tmp_path / "empty_edge.json"
    empty_edge.write_text(json.dumps(_wrap_lb(START_ISO, [], backend=gate.EDGE_BACKEND)), encoding="utf-8")

    # Finding 3 exact attack at weight 100: pass the empty direct file for both backends.
    w100_handoff = "100,2026-12-22T09:30:00Z,2026-12-22T09:35:00Z"
    w100_ramp = "2026-12-22T09:00:00Z,2026-12-22T09:00:30Z"
    wb_path = str(tmp_path / "way_back.txt")
    code_dup = gate.main([
        "--weight", "100", "--configured-weight", "100",
        "--start", START_ISO, "--end", END_ISO, "--scope", "pool",
        "--handoff", w100_handoff, "--ramp", w100_ramp, "--way-back", wb_path,
        "--nodes", ",".join(NODES),
        "--edge-lb", f"{START_ISO}={empty_direct}",
        "--other-lb", f"{START_ISO}={empty_direct}",
        "--journal", str(j_path),
        "--restart-journal", str(rj_path),
        "--release", TEST_RELEASE,
    ])
    cap_dup = capsys.readouterr()
    assert code_dup == 2 and cap_dup.out == "" and "backend" in cap_dup.err

    # Empty edge file passed to --other-lb is also refused.
    code_swap = gate.main([
        "--weight", "100", "--configured-weight", "100",
        "--start", START_ISO, "--end", END_ISO, "--scope", "pool",
        "--handoff", w100_handoff, "--ramp", w100_ramp, "--way-back", wb_path,
        "--nodes", ",".join(NODES),
        "--edge-lb", f"{START_ISO}={empty_edge}",
        "--other-lb", f"{START_ISO}={empty_edge}",
        "--journal", str(j_path),
        "--restart-journal", str(rj_path),
        "--release", TEST_RELEASE,
    ])
    cap_swap = capsys.readouterr()
    assert code_swap == 2 and cap_swap.out == "" and "backend" in cap_swap.err

    # Properly labeled empty files for each backend pass.
    code_ok = gate.main([
        "--weight", "100", "--configured-weight", "100",
        "--start", START_ISO, "--end", END_ISO, "--scope", "pool",
        "--handoff", w100_handoff, "--ramp", w100_ramp, "--way-back", wb_path,
        "--nodes", ",".join(NODES),
        "--edge-lb", f"{START_ISO}={empty_edge}",
        "--other-lb", f"{START_ISO}={empty_direct}",
        "--journal", str(j_path),
        "--restart-journal", str(rj_path),
        "--release", TEST_RELEASE,
    ])
    cap_ok = capsys.readouterr()
    assert code_ok == 0 and json.loads(cap_ok.out)["gates"]["hard"]["state"] == "met"

    # Missing, empty, non-string, or wrong recorded backend on empty or non-empty files fails.
    bad_backends: dict[str, dict[str, Any]] = {
        "missing_backend": {
            "start": "2026-12-22T09:59:30Z",
            "end": "2026-12-22T11:00:00Z",
            "fetched": "2026-12-22T11:05:00Z",
            "entries": [],
        },
        "empty_backend": {
            "backend": "",
            "start": "2026-12-22T09:59:30Z",
            "end": "2026-12-22T11:00:00Z",
            "fetched": "2026-12-22T11:05:00Z",
            "entries": [],
        },
        "none_backend": {
            "backend": None,
            "start": "2026-12-22T09:59:30Z",
            "end": "2026-12-22T11:00:00Z",
            "fetched": "2026-12-22T11:05:00Z",
            "entries": [],
        },
        "int_backend": {
            "backend": 123,
            "start": "2026-12-22T09:59:30Z",
            "end": "2026-12-22T11:00:00Z",
            "fetched": "2026-12-22T11:05:00Z",
            "entries": [],
        },
        "wrong_nonempty": _wrap_lb(START_ISO, [_lb()], backend=gate.OTHER_BACKEND),
    }
    for label, obj in bad_backends.items():
        bad_p = tmp_path / f"bad_backend_{label}.json"
        bad_p.write_text(json.dumps(obj), encoding="utf-8")
        code_b = gate.main([
            "--weight", "0", "--configured-weight", "0",
            "--start", START_ISO, "--end", END_ISO, "--scope", "hour",
            "--way-back", wb_path,
            "--nodes", ",".join(NODES),
            "--edge-lb", f"{START_ISO}={bad_p}",
            "--other-lb", f"{START_ISO}={empty_direct}",
            "--journal", str(j_path),
        ])
        cap_b = capsys.readouterr()
        assert code_b == 2 and cap_b.out == "", (label, cap_b.out, cap_b.err)


def test_hour_continuity_previous_end_and_handoff_coverage(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Finding 4 (Rule C): hard and comparison are read for every hour without a gap
    from the first step's start through weight 100 (the hour holding an apply included),
    using --previous-end; a gap across a weight handoff is refused, while the continuous
    apply hour catches a difference at 11:09."""
    # First hour of first step (weight 0, no --previous-end) succeeds.
    code_first, out_first, _ = _run_gate(
        tmp_path, capsys, weight=0, scope="hour", start=START_ISO, end=END_ISO, edge_lb=[], other_lb=[]
    )
    assert code_first == 0 and out_first is not None
    assert "previous_end" not in out_first

    # Finding 4 scenario: qualifying hour ends at 11:00, apply 5 -> 50 completes at 11:20.
    # Starting the next hour read at 11:20 with --previous-end 11:00 is refused (exit 2).
    gap_start = "2026-12-22T11:20:00Z"
    gap_end = "2026-12-22T12:20:00Z"
    gap_s_ms, gap_e_ms = gate.parse_utc_ms(gap_start), gate.parse_utc_ms(gap_end)
    code_gap, out_gap, err_gap = _run_gate(
        tmp_path,
        capsys,
        weight=50,
        scope="hour",
        start=gap_start,
        end=gap_end,
        previous_end=END_ISO,
        edge_lb=[],
        other_lb=[],
        journal=_steady_journal(500, 500, start_ms=gap_s_ms, end_ms=gap_e_ms),
        compare=_steady_compare(start_ms=gap_s_ms, end_ms=gap_e_ms),
    )
    assert code_gap == 2 and out_gap is None and "previous-end" in err_gap

    # Any other mismatch, malformed --previous-end, or --previous-end on pool scope is refused.
    for bad_prev in (
        "2026-12-22T10:59:59.999Z",
        "2026-12-22T11:00:00.001Z",
        "2026-12-22T10:00:00Z",
        "",
        "not-a-time",
        "2026-12-22T11:00:00+02:00",
    ):
        code_bp, out_bp, _ = _run_gate(
            tmp_path,
            capsys,
            weight=50,
            scope="hour",
            start=HOUR2_ISO,
            end=HOUR2_END_ISO,
            previous_end=bad_prev,
            edge_lb=[],
            other_lb=[],
            journal=_steady_journal(500, 500, start_ms=END_MS, end_ms=HOUR2_END_MS),
            compare=_steady_compare(start_ms=END_MS, end_ms=HOUR2_END_MS),
        )
        assert code_bp == 2 and out_bp is None, bad_prev

    # On --scope pool with --start, --previous-end is refused.
    code_pool_prev, out_pool_prev, err_pool_prev = _run_gate(
        tmp_path,
        capsys,
        weight=50,
        scope="pool",
        start=HOUR2_ISO,
        end=HOUR2_END_ISO,
        previous_end=HOUR2_ISO,
        edge_lb=[],
        other_lb=[],
        journal=_steady_journal(500, 500, start_ms=END_MS, end_ms=HOUR2_END_MS),
    )
    assert code_pool_prev == 2 and out_pool_prev is None and "--previous-end" in err_pool_prev

    code_pool_gap, out_pool_gap, err_pool_gap = _run_gate(
        tmp_path,
        capsys,
        weight=50,
        scope="pool",
        start=gap_start,
        end=gap_end,
        previous_end=END_ISO,
        edge_lb=[],
        other_lb=[],
        journal=_steady_journal(500, 500, start_ms=gap_s_ms, end_ms=gap_e_ms),
    )
    assert code_pool_gap == 2 and out_pool_gap is None and "--previous-end" in err_pool_gap

    # Continuous apply-holding hour [11:00, 12:00) with --previous-end 11:00 passes when
    # clean (including equivalent +00:00 formatting) and stops (exit 4) when a difference
    # occurs at 11:09 (between the previous compare end 11:07 and apply at 11:20).
    for prev_ok in (END_ISO, "2026-12-22T11:00:00+00:00"):
        code_cont, out_cont, _ = _run_gate(
            tmp_path,
            capsys,
            weight=50,
            scope="hour",
            start=HOUR2_ISO,
            end=HOUR2_END_ISO,
            previous_end=prev_ok,
            edge_lb=[],
            other_lb=[],
            journal=_steady_journal(500, 500, start_ms=END_MS, end_ms=HOUR2_END_MS),
            compare=_steady_compare(start_ms=END_MS, end_ms=HOUR2_END_MS),
        )
        assert code_cont == 0 and out_cont is not None and out_cont["previous_end"] == prev_ok

    diff_1109_ms = gate.parse_utc_ms("2026-12-22T11:09:00Z")
    code_1109, out_1109, _ = _run_gate(
        tmp_path,
        capsys,
        weight=50,
        scope="hour",
        start=HOUR2_ISO,
        end=HOUR2_END_ISO,
        previous_end=END_ISO,
        edge_lb=[],
        other_lb=[],
        journal=_steady_journal(500, 500, close_differs_n1=1, start_ms=END_MS, end_ms=HOUR2_END_MS),
        compare=_steady_compare(close_differs_n1=1, start_ms=END_MS, end_ms=HOUR2_END_MS)
        + [_differs_entry(NODES[0], diff_1109_ms)],
    )
    assert code_1109 == 4 and out_1109 is not None
    assert out_1109["gates"]["comparison"]["state"] == "stop"
    assert out_1109["gates"]["comparison"]["differs_delta"] == 1
    assert out_1109["gates"]["comparison"]["differs_lines"] == 1

    # First step's pool may omit --previous-end.
    code_pool50, out_pool50, _ = _run_gate(
        tmp_path,
        capsys,
        weight=50,
        scope="pool",
        start=HOUR2_ISO,
        end=HOUR2_END_ISO,
        edge_lb=[],
        other_lb=[],
        journal=_steady_journal(500, 500, start_ms=END_MS, end_ms=HOUR2_END_MS),
    )
    assert code_pool50 == 0 and out_pool50 is not None and "previous_end" not in out_pool50

    # Runbook evaluator block requires last_hour_end.txt, passes --previous-end, advances
    # last_hour_end.txt only on exit 0, and refuses a gapped hour without advancing it.
    bash = shutil.which("bash") or "/bin/bash"
    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    blocks = [textwrap.dedent(b) for b in re.findall(r"```bash\n(.*?)```", step5, flags=re.S)]
    script_block = next(b for b in blocks if "scripts/fastpath/settle_weight_gate.py" in b)

    work = tmp_path / "cont_runbook"
    work.mkdir()
    state = work / ".tr-settle-weight"
    state.mkdir()
    sbin = work / "bin"
    sbin.mkdir()
    (sbin / "python3").symlink_to(sys.executable)
    (state / "configured_weight.txt").write_text("50\n", encoding="utf-8")
    (state / "edge_lb_2026-12-22T100000Z.json").write_text(
        json.dumps(_wrap_lb(START_ISO, [], backend=gate.EDGE_BACKEND)), encoding="utf-8"
    )
    (state / "other_lb_2026-12-22T100000Z.json").write_text(
        json.dumps(_wrap_lb(START_ISO, [], backend=gate.OTHER_BACKEND)), encoding="utf-8"
    )
    (state / "journal.json").write_text(json.dumps(_steady_journal(500, 500)), encoding="utf-8")
    (state / "compare_journal.json").write_text(json.dumps(_steady_compare()), encoding="utf-8")
    base_env = {**os.environ, "HOME": str(work), "PATH": f"{sbin}:{os.environ['PATH']}"}

    # Missing last_hour_end.txt fails closed.
    res_miss = subprocess.run([bash, "-c", script_block], cwd=ROOT, env=base_env, capture_output=True, text=True, check=False)  # noqa: S603
    assert res_miss.returncode != 0 and res_miss.stdout == "" and not (state / "last_hour_end.txt").exists()

    # Matching last_hour_end.txt exits 0 and advances to 11:00.
    (state / "last_hour_end.txt").write_text(f"{START_ISO}\n", encoding="utf-8")
    res_ok = subprocess.run([bash, "-c", script_block], cwd=ROOT, env=base_env, capture_output=True, text=True, check=False)  # noqa: S603
    assert res_ok.returncode == 0, res_ok.stdout + res_ok.stderr
    assert (state / "last_hour_end.txt").read_text(encoding="utf-8").strip() == END_ISO

    # Gapped next hour (11:20) exits 2 and leaves last_hour_end.txt at 11:00.
    (state / "edge_lb_2026-12-22T112000Z.json").write_text(
        json.dumps(_wrap_lb(gap_start, [], backend=gate.EDGE_BACKEND)), encoding="utf-8"
    )
    (state / "other_lb_2026-12-22T112000Z.json").write_text(
        json.dumps(_wrap_lb(gap_start, [], backend=gate.OTHER_BACKEND)), encoding="utf-8"
    )
    (state / "journal.json").write_text(
        json.dumps(_steady_journal(500, 500, start_ms=gap_s_ms, end_ms=gap_e_ms)), encoding="utf-8"
    )
    (state / "compare_journal.json").write_text(
        json.dumps(_steady_compare(start_ms=gap_s_ms, end_ms=gap_e_ms)), encoding="utf-8"
    )
    res_gap = subprocess.run(  # noqa: S603
        [bash, "-c", script_block],
        cwd=ROOT,
        env={**base_env, "HOUR": gap_start},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_gap.returncode == 2 and res_gap.stdout == ""
    assert (state / "last_hour_end.txt").read_text(encoding="utf-8").strip() == END_ISO

    # Continuous apply hour [11:00, 12:00) with a difference at 11:09 exits 4 and does not advance.
    (state / "edge_lb_2026-12-22T110000Z.json").write_text(
        json.dumps(_wrap_lb(HOUR2_ISO, [], backend=gate.EDGE_BACKEND)), encoding="utf-8"
    )
    (state / "other_lb_2026-12-22T110000Z.json").write_text(
        json.dumps(_wrap_lb(HOUR2_ISO, [], backend=gate.OTHER_BACKEND)), encoding="utf-8"
    )
    (state / "journal.json").write_text(
        json.dumps(_steady_journal(500, 500, close_differs_n1=1, start_ms=END_MS, end_ms=HOUR2_END_MS)),
        encoding="utf-8",
    )
    (state / "compare_journal.json").write_text(
        json.dumps(
            _steady_compare(close_differs_n1=1, start_ms=END_MS, end_ms=HOUR2_END_MS)
            + [_differs_entry(NODES[0], diff_1109_ms)]
        ),
        encoding="utf-8",
    )
    res_stop = subprocess.run(  # noqa: S603
        [bash, "-c", script_block],
        cwd=ROOT,
        env={**base_env, "HOUR": HOUR2_ISO},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_stop.returncode == 4
    assert (state / "last_hour_end.txt").read_text(encoding="utf-8").strip() == END_ISO
    assert "--previous-end" in script_block and "$HOME/.tr-settle-weight/last_hour_end.txt" in script_block
    assert "LAST_HOUR_END_OUT" not in script_block


def test_configured_weight_override_shared_by_reader_and_evaluator(tmp_path: Path) -> None:
    """Finding 8 (Rule F): the configured-weight reader and evaluator both use
    $HOME/.tr-settle-weight/configured_weight.txt and ignore CONFIGURED_WEIGHT_OUT,
    so a stale file in cwd or an env override cannot mask a live weight mismatch."""
    bash = shutil.which("bash") or "/bin/bash"
    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    blocks = [textwrap.dedent(b) for b in re.findall(r"```bash\n(.*?)```", step5, flags=re.S)]
    weight_block = next(b for b in blocks if "url-maps describe trusted-router-control-map" in b)
    script_block = next(b for b in blocks if "scripts/fastpath/settle_weight_gate.py" in b)

    work = tmp_path / "f8_override"
    work.mkdir()
    state = work / ".tr-settle-weight"
    state.mkdir()
    sbin = work / "bin"
    sbin.mkdir()
    (sbin / "python3").symlink_to(sys.executable)
    (state / "edge_lb_2026-12-22T100000Z.json").write_text(
        json.dumps(_wrap_lb(START_ISO, [], backend=gate.EDGE_BACKEND)), encoding="utf-8"
    )
    (state / "other_lb_2026-12-22T100000Z.json").write_text(
        json.dumps(_wrap_lb(START_ISO, [], backend=gate.OTHER_BACKEND)), encoding="utf-8"
    )
    (state / "journal.json").write_text(json.dumps(_steady_journal(500, 500)), encoding="utf-8")
    (state / "compare_journal.json").write_text(json.dumps(_steady_compare()), encoding="utf-8")
    (state / "last_hour_end.txt").write_text(f"{START_ISO}\n", encoding="utf-8")
    (work / "scripts").symlink_to(ROOT / "scripts")
    # Stale cwd file matches --weight 50 while live URL map actually has weight 5.
    (work / "configured_weight.txt").write_text("50\n", encoding="utf-8")
    live_map = json.dumps(_url_map_json(5))
    (sbin / "gcloud").write_text(f"#!/usr/bin/env bash\nprintf '%s\\n' '{live_map}'\n", encoding="utf-8")
    (sbin / "gcloud").chmod(0o755)

    composed = "\n".join([weight_block, script_block])
    env = {
        **os.environ,
        "HOME": str(work),
        "PATH": f"{sbin}:{os.environ['PATH']}",
        "CONFIGURED_WEIGHT_OUT": "live_weight.txt",
    }
    res_bad = subprocess.run([bash, "-c", composed], cwd=work, env=env, capture_output=True, text=True, check=False)  # noqa: S603
    assert res_bad.returncode == 2, (res_bad.returncode, res_bad.stdout, res_bad.stderr)
    assert "does not match --weight" in res_bad.stderr
    assert (state / "configured_weight.txt").read_text(encoding="utf-8").strip() == "5"
    assert not (work / "live_weight.txt").exists()
    assert (work / "configured_weight.txt").read_text(encoding="utf-8").strip() == "50"

    # Conversely, when live URL map matches 50 and stale cwd file says 5, both
    # use $HOME/.tr-settle-weight/configured_weight.txt and pass, from both the
    # temp checkout and the repository root directly.
    (work / "configured_weight.txt").write_text("5\n", encoding="utf-8")
    live_map_50 = json.dumps(_url_map_json(50))
    (sbin / "gcloud").write_text(f"#!/usr/bin/env bash\nprintf '%s\\n' '{live_map_50}'\n", encoding="utf-8")
    res_ok = subprocess.run([bash, "-c", composed], cwd=work, env=env, capture_output=True, text=True, check=False)  # noqa: S603
    assert res_ok.returncode == 0, res_ok.stdout + res_ok.stderr
    assert json.loads(res_ok.stdout)["configured_weight"] == 50
    (state / "last_hour_end.txt").write_text(f"{START_ISO}\n", encoding="utf-8")
    res_ok_root = subprocess.run([bash, "-c", composed], cwd=ROOT, env=env, capture_output=True, text=True, check=False)  # noqa: S603
    assert res_ok_root.returncode == 0, res_ok_root.stdout + res_ok_root.stderr
    assert json.loads(res_ok_root.stdout)["configured_weight"] == 50
    assert "$HOME/.tr-settle-weight/configured_weight.txt" in weight_block
    assert "$HOME/.tr-settle-weight/configured_weight.txt" in script_block
    assert "CONFIGURED_WEIGHT_OUT" not in weight_block
    assert "CONFIGURED_WEIGHT_OUT" not in script_block


def test_clean_restart_crossing_end_boundary(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Finding 6 (Rule E): a clean stop (last=1) before E followed by a verified start
    (systemd line and pass start line) after E within the 60-second gap is accepted;
    exceeding 60 seconds, missing the following start, missing verification, or an
    unclean stop before E is refused."""
    started = START_MS - 10 * MINUTE
    p2 = _steady_journal(500, 500)[8:]

    def trailing_restart_journal(
        stop_at: int,
        restart_at: int | None,
        *,
        stop_last: int = 1,
        include_systemd: bool = True,
        include_start_line: bool = True,
        include_post_settle: bool = False,
    ) -> list[dict[str, Any]]:
        lines = [
            _pass_entry(NODES[0], "a", started, START_MS - 30_000, added={"le_5ms": 100}),
            _pass_entry(NODES[0], "a", started, START_MS + 30_000, added={"le_5ms": 100}),
            _pass_entry(NODES[0], "a", started, stop_at, added={"le_5ms": 600}, last=stop_last),
            _settle_entry(NODES[0], "a", START_MS - 30_000, totals={"arrived": 100, "same": 100}),
            _settle_entry(NODES[0], "a", START_MS + 30_000, totals={"arrived": 100, "same": 100}),
            _settle_entry(NODES[0], "a", stop_at, totals={"arrived": 600, "same": 600}, last=stop_last),
        ]
        if restart_at is not None:
            if include_systemd:
                lines.append(_systemd_start_entry(NODES[0], restart_at - 1_000, process="b"))
            if include_start_line:
                lines.append(_start_pass_entry(NODES[0], "b", restart_at))
            else:
                lines.append(_pass_entry(NODES[0], "b", restart_at, restart_at + MINUTE, added={"le_5ms": 10}))
            if include_post_settle:
                lines.append(_settle_entry(NODES[0], "b", restart_at + MINUTE, totals={"arrived": 10, "same": 10}))
        return lines + p2

    def trailing_compare(stop_at: int, restart_at: int | None = None) -> list[dict[str, Any]]:
        lines = [
            _settle_entry(NODES[0], "a", START_MS - 30_000, totals={"arrived": 100, "same": 100}),
            _settle_entry(NODES[0], "a", stop_at, totals={"arrived": 600, "same": 600}, last=1),
            _settle_entry(NODES[1], "p2", START_MS - 30_000, totals={"arrived": 100, "same": 100}),
            _settle_entry(NODES[1], "p2", END_MS + 5 * MINUTE + 30_000, totals={"arrived": 600, "same": 600}),
        ]
        if restart_at is not None:
            lines.append(_settle_entry(NODES[0], "b", END_MS + 5 * MINUTE + 30_000, totals={"arrived": 20, "same": 20}))
        return lines

    # Finding 6 exact scenario: clean stop at E - 5s, verified restart at E + 5s (10s gap).
    for post_settle in (False, True):
        j_10s = trailing_restart_journal(END_MS - 5_000, END_MS + 5_000, include_post_settle=post_settle)
        code_h, out_h, err_h = _run_gate(
            tmp_path,
            capsys,
            weight=50,
            scope="hour",
            edge_lb=[],
            other_lb=[],
            journal=j_10s,
            compare=trailing_compare(END_MS - 5_000, END_MS + 5_000 if post_settle else None),
        )
        assert code_h == 0 and out_h is not None, (post_settle, err_h)
        assert out_h["totals"]["processes"] == 2
        assert out_h["totals"]["narrow_passes"] == 1000

        code_p, out_p, err_p = _run_gate(
            tmp_path, capsys, weight=50, scope="pool", edge_lb=[], other_lb=[], journal=j_10s
        )
        assert code_p == 2 and out_p is None, (post_settle, err_p)
        assert (
            NODES[0] in err_p
            and "coverage gap" in err_p
            and str(END_MS - 5_000) in err_p
            and str(END_MS + 5_000) in err_p
        ), (post_settle, err_p)

    # Exact 60s gap crossing E succeeds; 60,001 ms gap fails.
    for restart_at, want in ((END_MS + 30_000, 0), (END_MS + 30_001, 2)):
        j_edge = trailing_restart_journal(END_MS - 30_000, restart_at)
        code_e, _, _ = _run_gate(
            tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=j_edge
        )
        assert code_e == want, restart_at

    # Missing following process, missing systemd start, missing pass start line, or unclean
    # stop before E are all refused (exit 2).
    for label, j_bad in (
        ("no_following_proc", trailing_restart_journal(END_MS - 5_000, None)),
        ("missing_systemd", trailing_restart_journal(END_MS - 5_000, END_MS + 5_000, include_systemd=False)),
        ("missing_start_line", trailing_restart_journal(END_MS - 5_000, END_MS + 5_000, include_start_line=False)),
        ("unclean_stop", trailing_restart_journal(END_MS - 5_000, END_MS + 5_000, stop_last=0)),
    ):
        code_b, out_b, _ = _run_gate(
            tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=j_bad
        )
        assert code_b == 2 and out_b is None, label


def test_added_two_sided_bounds_hold_when_bounds_disagree(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Finding 5 (Rule C): added is met when the conservative bound holds (wide over-counts
    within narrow-pass allowances), missed only when the opposite bound fails (narrow
    over-counts above wide-pass allowances), and not_met when the bounds disagree."""
    started = START_MS - 10 * MINUTE
    p2 = _steady_journal(500, 500)[8:]

    # Finding 5 exact numbers: 1,010 wide passes, 999 narrow passes (11 healthy passes outside
    # narrow), 2 passes adding 300 ms (le_1s) inside narrow. Conservative allowance is
    # floor(999/500) = 1 < 2, opposite allowance is floor(1010/500) = 2 >= 2 -> not_met (exit 3).
    f5_p1 = [
        _pass_entry(NODES[0], "p1", started, START_MS - 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={"le_5ms": 106}),
        _pass_entry(NODES[0], "p1", started, END_MS - 30_000, added={"le_5ms": 603, "le_1s": 2}),
        _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 608, "le_1s": 2}),
        _settle_entry(NODES[0], "p1", START_MS - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "p1", END_MS + 30_000, totals={"arrived": 610, "same": 610}),
    ]
    code_f5, out_f5, _ = _run_gate(tmp_path, capsys, weight=1, scope="pool", journal=f5_p1 + p2)
    assert code_f5 == 3 and out_f5 is not None
    assert out_f5["totals"]["passes"] == 1010
    assert out_f5["totals"]["narrow_passes"] == 999
    assert out_f5["totals"]["over_250ms"] == 2
    assert out_f5["totals"]["narrow_over_250ms"] == 2
    assert out_f5["gates"]["added"]["over_250ms_max"] == 1
    assert out_f5["gates"]["added"]["over_250ms_miss_max"] == 2
    assert out_f5["gates"]["added"]["state"] == "not_met"

    # With 3 narrow passes over 250 ms and 1,010 wide passes: 3 > floor(1010/500) = 2 -> missed (exit 1).
    f5_miss = list(f5_p1)
    f5_miss[2] = _pass_entry(NODES[0], "p1", started, END_MS - 30_000, added={"le_5ms": 602, "le_1s": 3})
    f5_miss[3] = _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 607, "le_1s": 3})
    code_miss, out_miss, _ = _run_gate(tmp_path, capsys, weight=1, scope="pool", journal=f5_miss + p2)
    assert code_miss == 1 and out_miss is not None and out_miss["gates"]["added"]["state"] == "missed"

    # With 1,000 narrow passes and 2 over 250 ms: 2 <= floor(1000/500) = 2 -> met (exit 0).
    f5_met = list(f5_p1)
    f5_met[1] = _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={"le_5ms": 105})
    code_met, out_met, _ = _run_gate(tmp_path, capsys, weight=1, scope="pool", journal=f5_met + p2)
    assert code_met == 0 and out_met is not None and out_met["gates"]["added"]["state"] == "met"

    # over_25ms disagreement: 101 wide over_25ms, 100 narrow over_25ms, 1,000 narrow passes, 1,010 wide passes.
    # Conservative: 101 <= 100 False; Opposite: 100 > 101 False -> not_met.
    disagree_25 = [
        _pass_entry(NODES[0], "p1", started, START_MS - 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={"le_5ms": 100, "le_50ms": 1}),
        _pass_entry(NODES[0], "p1", started, END_MS - 30_000, added={"le_5ms": 500, "le_50ms": 101}),
        _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 509, "le_50ms": 101}),
        _settle_entry(NODES[0], "p1", START_MS - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "p1", END_MS + 30_000, totals={"arrived": 610, "same": 610}),
    ]
    code_d25, out_d25, _ = _run_gate(tmp_path, capsys, weight=1, scope="pool", journal=disagree_25 + p2)
    assert code_d25 == 3 and out_d25 is not None and out_d25["gates"]["added"]["state"] == "not_met"

    # over_1s disagreement: 1 inside narrow + 1 in the wide tail -> wide=2 (>1), narrow=1 (<=1) -> not_met.
    disagree_1s = [
        _pass_entry(NODES[0], "p1", started, START_MS - 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={"le_5ms": 100, "gt_1s": 1}),
        _pass_entry(NODES[0], "p1", started, END_MS - 30_000, added={"le_5ms": 599, "gt_1s": 2}),
        _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 599, "gt_1s": 2}),
        _settle_entry(NODES[0], "p1", START_MS - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "p1", END_MS + 30_000, totals={"arrived": 601, "same": 601}),
    ]
    code_d1s, out_d1s, _ = _run_gate(tmp_path, capsys, weight=1, scope="pool", journal=disagree_1s + p2)
    assert code_d1s == 3 and out_d1s is not None and out_d1s["gates"]["added"]["state"] == "not_met"

    # Both >1s passes inside narrow -> narrow_over_1s = 2 > 1 -> missed.
    miss_1s = list(disagree_1s)
    miss_1s[1] = _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={"le_5ms": 100})
    code_m1s, out_m1s, _ = _run_gate(tmp_path, capsys, weight=1, scope="pool", journal=miss_1s + p2)
    assert code_m1s == 1 and out_m1s is not None and out_m1s["gates"]["added"]["state"] == "missed"


def test_lb_recorded_query_interval_validation_and_runbook_ignores_lb_end(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Finding 6 (Rule E): each hourly LB file records its query interval [H - 30s, H + 1h)
    beside entries; the script refuses any mismatched interval (empty files included) or
    unwrapped array; the runbook derives query bounds exclusively from HOUR."""
    j_path = tmp_path / "j_int.json"
    j_path.write_text(json.dumps(_steady_journal(500, 500)), encoding="utf-8")
    good_other = tmp_path / "good_other.json"
    good_other.write_text(json.dumps(_wrap_lb(START_ISO, [], backend=gate.OTHER_BACKEND)), encoding="utf-8")

    # Half-hour LB_END (both non-empty and empty), missing 30s overlap, bare JSON array,
    # extra key, missing key -> all refused (exit 2).
    bad_files = {
        "half_hour_nonempty": {
            "backend": gate.EDGE_BACKEND,
            "start": "2026-12-22T09:59:30Z",
            "end": "2026-12-22T10:30:00Z",
            "fetched": "2026-12-22T11:05:00Z",
            "entries": [_lb()],
        },
        "half_hour_empty": {
            "backend": gate.EDGE_BACKEND,
            "start": "2026-12-22T09:59:30Z",
            "end": "2026-12-22T10:30:00Z",
            "fetched": "2026-12-22T11:05:00Z",
            "entries": [],
        },
        "missing_overlap_nonempty": {
            "backend": gate.EDGE_BACKEND,
            "start": "2026-12-22T10:00:00Z",
            "end": "2026-12-22T11:00:00Z",
            "fetched": "2026-12-22T11:05:00Z",
            "entries": [_lb()],
        },
        "missing_overlap_empty": {
            "backend": gate.EDGE_BACKEND,
            "start": "2026-12-22T10:00:00Z",
            "end": "2026-12-22T11:00:00Z",
            "fetched": "2026-12-22T11:05:00Z",
            "entries": [],
        },
        "bare_array_empty": [],
        "bare_array_nonempty": [_lb()],
        "extra_key": {
            "backend": gate.EDGE_BACKEND,
            "start": "2026-12-22T09:59:30Z",
            "end": "2026-12-22T11:00:00Z",
            "fetched": "2026-12-22T11:05:00Z",
            "entries": [],
            "extra": 1,
        },
        "missing_end": {
            "backend": gate.EDGE_BACKEND,
            "start": "2026-12-22T09:59:30Z",
            "fetched": "2026-12-22T11:05:00Z",
            "entries": [],
        },
        "bad_entries_type": {
            "backend": gate.EDGE_BACKEND,
            "start": "2026-12-22T09:59:30Z",
            "end": "2026-12-22T11:00:00Z",
            "fetched": "2026-12-22T11:05:00Z",
            "entries": {},
        },
        "non_string_start": {
            "backend": gate.EDGE_BACKEND,
            "start": 123,
            "end": "2026-12-22T11:00:00Z",
            "fetched": "2026-12-22T11:05:00Z",
            "entries": [],
        },
    }
    for label, obj in bad_files.items():
        bad_p = tmp_path / f"bad_lb_{label}.json"
        bad_p.write_text(json.dumps(obj), encoding="utf-8")
        code = gate.main([
            "--weight", "0", "--configured-weight", "0",
            "--start", START_ISO, "--end", END_ISO, "--scope", "hour",
            "--way-back", str(tmp_path / "way_back.txt"),
            "--nodes", ",".join(NODES),
            "--edge-lb", f"{START_ISO}={bad_p}",
            "--other-lb", f"{START_ISO}={good_other}",
            "--journal", str(j_path),
        ])
        cap = capsys.readouterr()
        assert code == 2 and cap.out == "", (label, cap.out, cap.err)

    # Runbook single-hour LB block ignores LB_START and LB_END and records exact [H - 30s, H + 1h),
    # including when gcloud returns an empty array [].
    bash = shutil.which("bash") or "/bin/bash"
    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    blocks = [textwrap.dedent(b) for b in re.findall(r"```bash\n(.*?)```", step5, flags=re.S)]
    hourly_lb_block = next(
        b for b in blocks if 'mv "$work/edge_out.json" "$HOME/.tr-settle-weight/edge_lb_${tag}.json"' in b
    )
    assert "LB_START" not in hourly_lb_block and "LB_END" not in hourly_lb_block
    assert "EDGE_LB_OUT" not in hourly_lb_block and "OTHER_LB_OUT" not in hourly_lb_block

    work = tmp_path / "lb_env_ignore"
    work.mkdir()
    sbin = work / "bin"
    sbin.mkdir()
    qlog = work / "queries.log"
    (sbin / "gcloud").write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "with open(os.environ['QLOG'], 'a', encoding='utf-8') as h:\n"
        "    h.write(json.dumps(sys.argv[3]) + '\\n')\n"
        "print('[]')\n",
        encoding="utf-8",
    )
    (sbin / "gcloud").chmod(0o755)
    (sbin / "python3").symlink_to(sys.executable)
    res = subprocess.run(  # noqa: S603
        [bash, "-c", hourly_lb_block],
        cwd=work,
        env={
            **os.environ,
            "HOME": str(work),
            "PATH": f"{sbin}:{os.environ['PATH']}",
            "QLOG": str(qlog),
            "HOUR": START_ISO,
            "LB_START": "2026-12-22T10:15:00Z",
            "LB_END": "2026-12-22T10:30:00Z",
            "EDGE_LB_OUT": "ignored_edge.json",
            "OTHER_LB_OUT": "ignored_other.json",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert not (work / "ignored_edge.json").exists()
    assert not (work / "ignored_other.json").exists()
    queries = [json.loads(line) for line in qlog.read_text(encoding="utf-8").splitlines()]
    assert len(queries) == 2
    for q in queries:
        assert 'timestamp>="2026-12-22T09:59:30Z"' in q, q
        assert 'timestamp<"2026-12-22T11:00:00Z"' in q, q
    for fname, expected_backend in (
        ("edge_lb_2026-12-22T100000Z.json", gate.EDGE_BACKEND),
        ("other_lb_2026-12-22T100000Z.json", gate.OTHER_BACKEND),
    ):
        recorded = json.loads((work / ".tr-settle-weight" / fname).read_text(encoding="utf-8"))
        assert set(recorded) == {"backend", "start", "end", "fetched", "entries"}
        assert recorded["backend"] == expected_backend
        assert recorded["start"] == "2026-12-22T09:59:30Z"
        assert recorded["end"] == "2026-12-22T11:00:00Z"
        assert re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", recorded["fetched"])
        assert recorded["entries"] == []


def test_strict_wide_start_and_narrow_end_boundaries(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Finding 7 (Rule F): wide start is strictly before S (at_ms < S) and narrow end is
    strictly before E (at_ms < E), so millisecond truncation cannot hide an in-span
    regression or include a post-E completion."""
    started = START_MS - 10 * MINUTE
    p2 = _steady_journal(0, 0)[8:]

    # Finding 7 exact case at S: pass ending at S + 0.2ms adding 40ms (le_50ms) is in a
    # snapshot floored to exact S; 100 more of the next 1,000 passes also add 40ms.
    # Strictly pre-S wide baseline sees 101 over_25ms against 1,000 narrow passes -> not_met.
    j_s = [
        _pass_entry(NODES[0], "p1", started, START_MS - MINUTE, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "p1", started, START_MS, added={"le_5ms": 100, "le_50ms": 1}),
        _pass_entry(NODES[0], "p1", started, END_MS - 30_000, added={"le_5ms": 1000, "le_50ms": 101}),
        _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 1000, "le_50ms": 101}),
        _settle_entry(NODES[0], "p1", START_MS - MINUTE, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "p1", END_MS + 30_000, totals={"arrived": 1101, "same": 1101}),
    ] + p2
    code_s, out_s, _ = _run_gate(tmp_path, capsys, weight=1, scope="pool", journal=j_s)
    assert code_s == 3 and out_s is not None
    assert out_s["totals"]["passes"] == 1001
    assert out_s["totals"]["narrow_passes"] == 1000
    assert out_s["totals"]["over_25ms"] == 101
    assert out_s["gates"]["added"]["state"] == "not_met"

    # Without any snapshot strictly before S, a snapshot at exact S cannot serve as wide baseline -> refused.
    j_no_pre_s = [e for i, e in enumerate(j_s) if i != 0]
    code_nps, out_nps, _ = _run_gate(tmp_path, capsys, weight=1, scope="pool", journal=j_no_pre_s)
    assert code_nps == 2 and out_nps is None

    # Finding 7 exact case at E: 99 passes by E - 60s and 100 by exact E (100th finished at E + 0.2ms).
    # Strictly pre-E narrow close picks E - 60s -> narrow_passes = 99 < 100 -> count not_met.
    j_e = [
        _pass_entry(NODES[0], "p1", started, START_MS - 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "p1", started, END_MS - MINUTE, added={"le_5ms": 199}),
        _pass_entry(NODES[0], "p1", started, END_MS, added={"le_5ms": 200}),
        _settle_entry(NODES[0], "p1", START_MS - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "p1", END_MS, totals={"arrived": 200, "same": 200}),
    ] + p2
    code_e, out_e, _ = _run_gate(tmp_path, capsys, weight=1, scope="pool", journal=j_e)
    assert code_e == 3 and out_e is not None
    assert out_e["totals"]["narrow_passes"] == 99
    assert out_e["totals"]["passes"] == 100
    assert out_e["gates"]["count"]["state"] == "not_met"

    # Without any snapshot strictly before E within 2m (only at exact E), narrow close fails -> refused.
    j_no_pre_e = [e for i, e in enumerate(j_e) if i != 2]
    code_npe, out_npe, _ = _run_gate(tmp_path, capsys, weight=1, scope="pool", journal=j_no_pre_e)
    assert code_npe == 2 and out_npe is None

    # Differs baseline is also strictly before S: a differs rising in a snapshot floored to S stops (exit 4).
    j_diff_s = _steady_journal(500, 500)
    j_diff_s[5] = _settle_entry(NODES[0], "p1", START_MS, totals={"arrived": 101, "same": 100, "differs": 1}, held_back={})
    j_diff_s[6] = _settle_entry(NODES[0], "p1", END_MS - 30_000, totals={"arrived": 601, "same": 600, "differs": 1}, held_back={})
    j_diff_s[7] = _settle_entry(NODES[0], "p1", END_MS + 30_000, totals={"arrived": 601, "same": 600, "differs": 1}, held_back={})
    cmp_diff_s = [
        _settle_entry(NODES[0], "p1", START_MS - 30_000, totals={"arrived": 100, "same": 100}, held_back={}),
        _settle_entry(NODES[0], "p1", START_MS, totals={"arrived": 101, "same": 100, "differs": 1}, held_back={}),
        _settle_entry(NODES[0], "p1", END_MS + 5 * MINUTE + 30_000, totals={"arrived": 601, "same": 600, "differs": 1}, held_back={}),
        _settle_entry(NODES[1], "p2", START_MS - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[1], "p2", END_MS + 5 * MINUTE + 30_000, totals={"arrived": 600, "same": 600}),
    ]
    code_ds, out_ds, _ = _run_gate(tmp_path, capsys, weight=50, scope="hour", journal=j_diff_s, compare=cmp_diff_s)
    assert code_ds == 4 and out_ds is not None and out_ds["gates"]["comparison"]["state"] == "stop"


def test_count_requires_completed_narrow_passes_not_arrivals(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Finding 8 (Rule B): count uses narrow completed passes from pass totals, not arrived."""
    started = START_MS - 10 * MINUTE
    p2 = _steady_journal(0, 0)[8:]

    # Finding 8 exact case at weight 1: 99 completed passes before narrow close, 1 settle
    # arrived before narrow close (arrived = 100) and finishing after E (wide passes = 100).
    f8_p1 = [
        _pass_entry(NODES[0], "p1", started, START_MS - 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "p1", started, END_MS - 30_000, added={"le_5ms": 199}),
        _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 200}),
        _settle_entry(NODES[0], "p1", START_MS - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "p1", START_MS + 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "p1", END_MS - 30_000, totals={"arrived": 200, "same": 199}),
        _settle_entry(NODES[0], "p1", END_MS + 30_000, totals={"arrived": 200, "same": 200}),
    ]
    code_f8, out_f8, _ = _run_gate(tmp_path, capsys, weight=1, scope="pool", journal=f8_p1 + p2)
    assert code_f8 == 3 and out_f8 is not None
    assert "arrived" not in out_f8["totals"]
    assert out_f8["gates"]["count"] == {"state": "not_met", "passes": 99, "min_passes": 100}

    # Once the 100th pass completes before narrow close, count is met (exit 0).
    f8_met = list(f8_p1)
    f8_met[2] = _pass_entry(NODES[0], "p1", started, END_MS - 30_000, added={"le_5ms": 200})
    code_f8m, out_f8m, _ = _run_gate(tmp_path, capsys, weight=1, scope="pool", journal=f8_met + p2)
    assert code_f8m == 0 and out_f8m is not None
    assert out_f8m["gates"]["count"] == {"state": "met", "passes": 100, "min_passes": 100}

    # Exact boundaries for every positive weight (arrived inflated above minimum does not qualify).
    for w, minimum in ((1, 100), (5, 500), (50, 1000), (100, 1000)):
        for completed, want in ((minimum - 1, "not_met"), (minimum, "met")):
            _, out_c, _ = _run_gate(
                tmp_path,
                capsys,
                weight=w,
                scope="pool",
                start=START_ISO,
                end=END_ISO,
                other_lb=[] if w == 100 else [_other_lb() for _ in range(100)],
                journal=_steady_journal(
                    completed, 0, arrived_n1=minimum + 50, arrived_n2=0, start_ms=START_MS, end_ms=END_MS
                ),
            )
            assert out_c is not None and out_c["gates"]["count"]["state"] == want, (w, completed)


def test_comparison_reconciles_journal_and_compare_and_stops_on_either(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Finding 9 (Rule G): stop on differs growth or fastpath.settle_differs in either
    --journal or --compare; refuse when both reads have the same process at the same
    at_ms with different totals."""
    # Finding 9 case 1: --journal sees differs rise 0 -> 1 at E - 30s / E + 30s while
    # --compare only has S - 30s (differs=0) and E + 5m30s (differs=0) -> stops (exit 4).
    j_diff = _steady_journal(500, 500, base_differs_n1=0, close_differs_n1=1)
    cmp_clean = _steady_compare(base_differs_n1=0, close_differs_n1=0)
    code_jd, out_jd, _ = _run_gate(tmp_path, capsys, weight=50, scope="hour", journal=j_diff, compare=cmp_clean)
    assert code_jd == 4 and out_jd is not None
    assert out_jd["gates"]["comparison"]["state"] == "stop"
    assert out_jd["gates"]["comparison"]["differs_delta"] == 1

    # Finding 9 case 2: same process at same at_ms with different totals between --journal
    # and --compare -> refused (exit 2).
    cmp_conflict = _steady_compare(base_differs_n1=2, close_differs_n1=2)
    code_cf, out_cf, err_cf = _run_gate(
        tmp_path, capsys, weight=50, scope="hour", journal=_steady_journal(500, 500), compare=cmp_conflict
    )
    assert code_cf == 2 and out_cf is None and "differ between --journal and --compare" in err_cf

    # fastpath.settle_differs in --journal (at >= S) stops even when --compare is clean;
    # same insertId in both counts once; pre-S settle_differs in --journal does not stop.
    shared_id = _next_id("shared-diff")
    j_line = _steady_journal(500, 500) + [_differs_entry(NODES[0], START_MS + 10 * MINUTE, insert_id=shared_id)]
    code_jl, out_jl, _ = _run_gate(tmp_path, capsys, weight=50, scope="hour", journal=j_line, compare=cmp_clean)
    assert code_jl == 4 and out_jl is not None
    assert out_jl["gates"]["comparison"]["state"] == "stop"
    assert out_jl["gates"]["comparison"]["differs_lines"] == 1

    cmp_same_id = cmp_clean + [_differs_entry(NODES[0], START_MS + 10 * MINUTE, insert_id=shared_id)]
    code_dedup, out_dedup, _ = _run_gate(tmp_path, capsys, weight=50, scope="hour", journal=j_line, compare=cmp_same_id)
    assert code_dedup == 4 and out_dedup is not None and out_dedup["gates"]["comparison"]["differs_lines"] == 1

    j_pre_diff = _steady_journal(500, 500) + [_differs_entry(NODES[0], START_MS - 1_000)]
    code_pre, out_pre, _ = _run_gate(tmp_path, capsys, weight=50, scope="hour", journal=j_pre_diff, compare=cmp_clean)
    assert code_pre == 0 and out_pre is not None and out_pre["gates"]["comparison"]["state"] == "met"

    # On --scope pool without --compare at positive weight: differs in --journal still stops (exit 4).
    code_pool_jd, out_pool_jd, _ = _run_gate(
        tmp_path, capsys, weight=1, scope="pool", journal=j_diff, compare=None
    )
    assert code_pool_jd == 4 and out_pool_jd is not None and out_pool_jd["gates"]["comparison"]["state"] == "stop"

    code_pool_jl, out_pool_jl, _ = _run_gate(
        tmp_path, capsys, weight=1, scope="pool", journal=j_line, compare=None
    )
    assert code_pool_jl == 4 and out_pool_jl is not None and out_pool_jl["gates"]["comparison"]["state"] == "stop"


def test_systemd_start_lines_match_processes_one_to_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every systemd 'Started fastpath.service' line in the read must match a
    process on that node by invocation id, and every process started in the read
    must match such a line 1-to-1; any unmatched one refuses the read."""
    p2 = _steady_journal()[8:]
    a_start = START_MS - 30_000
    t1 = START_MS + 20 * MINUTE
    t2 = START_MS + 40 * MINUTE
    t3 = END_MS - 30_000

    # Valid restart chain where every process started in the read has its systemd start line
    # with the same invocation id and its all-zero pass start line, including a start 270 s
    # (more than 240 s) before started_ms.
    chain = [
        _systemd_start_entry(NODES[0], START_MS - 5 * MINUTE, process="a"),
        _start_pass_entry(NODES[0], "a", a_start),
        _pass_entry(NODES[0], "a", a_start, START_MS - 10_000, added={"le_5ms": 50}),
        _pass_entry(NODES[0], "a", a_start, START_MS + 30_000, added={"le_5ms": 50}),
        _pass_entry(NODES[0], "a", a_start, t1, added={"le_5ms": 200}, last=1),
        _settle_entry(NODES[0], "a", START_MS - 10_000, totals={"arrived": 50, "same": 50}),
        _settle_entry(NODES[0], "a", START_MS + 30_000, totals={"arrived": 50, "same": 50}),
        _settle_entry(NODES[0], "a", t1, totals={"arrived": 200, "same": 200}, last=1),
        _systemd_start_entry(NODES[0], t1 + 49_000, process="b"),
        _start_pass_entry(NODES[0], "b", t1 + 50_000),
        _pass_entry(NODES[0], "b", t1 + 50_000, t2 - 40_000, added={"le_5ms": 150}, last=1),
        _settle_entry(NODES[0], "b", t2 - 40_000, totals={"arrived": 150, "same": 150}, last=1),
        _systemd_start_entry(NODES[0], t2 - 40_000, process="c"),
        _start_pass_entry(NODES[0], "c", t2, at_ms=t2 + 5_000),
        _pass_entry(NODES[0], "c", t2, t3, added={"le_5ms": 150}, last=1),
        _settle_entry(NODES[0], "c", t3, totals={"arrived": 150, "same": 150}, last=1),
        _systemd_start_entry(NODES[0], t3, process="d"),
        _start_pass_entry(NODES[0], "d", t3),
        _pass_entry(NODES[0], "d", t3, END_MS + 30_000, added={"le_5ms": 50}),
        _settle_entry(NODES[0], "d", END_MS + 30_000, totals={"arrived": 50, "same": 50}),
    ]
    code_ok, out_ok, err_ok = _run_gate(
        tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=chain + p2
    )
    assert code_ok == 0 and out_ok is not None, err_ok
    assert out_ok["totals"]["processes"] == 5
    assert out_ok["totals"]["passes"] == 150 + 150 + 150 + 50 + 500
    assert out_ok["totals"]["narrow_passes"] == 150 + 150 + 150 + 0 + 500

    # An intervening process starts inside the 50s gap, crashes before its first minute,
    # and its pass start line is lost -> unmatched systemd start line refuses the read (exit 2).
    for hidden_at in (t1 + 10_000, t1 + 45_000):
        hidden_crash = chain + [_systemd_start_entry(NODES[0], hidden_at)]
        code_hc, out_hc, _ = _run_gate(
            tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=hidden_crash + p2
        )
        assert code_hc == 2 and out_hc is None, hidden_at

    # Missing systemd start line for process b -> refused (exit 2).
    no_sys_b = [e for i, e in enumerate(chain) if i != 8]
    code_nsb, out_nsb, _ = _run_gate(
        tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=no_sys_b + p2
    )
    assert code_nsb == 2 and out_nsb is None

    # Systemd start line on wrong node (with or without matching id) -> refused (exit 2).
    for wrong_inv in (_invocation_id(NODES[0], "b"), _next_invocation_id()):
        wrong_node_sys = list(chain)
        wrong_node_sys[8] = _systemd_start_entry(NODES[1], t1 + 49_000, invocation_id=wrong_inv)
        code_wn, out_wn, _ = _run_gate(
            tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=wrong_node_sys + p2
        )
        assert code_wn == 2 and out_wn is None, wrong_inv

    # Systemd start line carrying a different invocation id than its process -> refused (exit 2).
    for idx_sys, sys_at in ((0, START_MS - 5 * MINUTE), (12, t2 - 40_000)):
        bad_id = list(chain)
        bad_id[idx_sys] = _systemd_start_entry(NODES[0], sys_at)
        code_bw, out_bw, _ = _run_gate(
            tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=bad_id + p2
        )
        assert code_bw == 2 and out_bw is None, idx_sys

    # Stray systemd start line on a node whose steady process started before the read -> refused.
    stray_sys = _steady_journal(0, 0) + [_systemd_start_entry(NODES[0], START_MS + 10 * MINUTE)]
    code_st, out_st, _ = _run_gate(tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=stray_sys)
    assert code_st == 2 and out_st is None


def test_clean_stop_straddling_start_or_end_is_one_process_in_both(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Rule I: process sets of settles totals and pass totals are compared over each process's
    whole life within the read (start to last=1), so a clean stop whose settles last=1 and
    pass last=1 straddle S or E is one process in both, not a refusal."""
    started = START_MS - 10 * MINUTE
    p2 = _steady_journal(500, 500)[8:]

    # Clean stop straddling S: settles last=1 at S - 50ms, pass last=1 at S + 50ms.
    straddle_s = [
        _pass_entry(NODES[0], "a", started, START_MS - 30_000, added={"le_5ms": 50}),
        _pass_entry(NODES[0], "a", started, START_MS + 50, added={"le_5ms": 55}, last=1),
        _settle_entry(NODES[0], "a", START_MS - 30_000, totals={"arrived": 50, "same": 50}),
        _settle_entry(NODES[0], "a", START_MS - 50, totals={"arrived": 55, "same": 55}, last=1),
        _systemd_start_entry(NODES[0], START_MS + 50, process="b"),
        _start_pass_entry(NODES[0], "b", START_MS + 50),
        _pass_entry(NODES[0], "b", START_MS + 50, END_MS - 30_000, added={"le_5ms": 500}),
        _pass_entry(NODES[0], "b", START_MS + 50, END_MS + 30_000, added={"le_5ms": 500}),
        _settle_entry(NODES[0], "b", END_MS - 30_000, totals={"arrived": 500, "same": 500}),
        _settle_entry(NODES[0], "b", END_MS + 30_000, totals={"arrived": 500, "same": 500}),
    ] + p2
    cmp_s = [
        _settle_entry(NODES[0], "a", START_MS - 30_000, totals={"arrived": 50, "same": 50}),
        _settle_entry(NODES[0], "a", START_MS - 50, totals={"arrived": 55, "same": 55}, last=1),
        _settle_entry(NODES[0], "b", END_MS + 5 * MINUTE + 30_000, totals={"arrived": 500, "same": 500}),
        _settle_entry(NODES[1], "p2", START_MS - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[1], "p2", END_MS + 5 * MINUTE + 30_000, totals={"arrived": 600, "same": 600}),
    ]
    code_sh, out_sh, err_sh = _run_gate(
        tmp_path, capsys, weight=50, scope="hour", journal=straddle_s, compare=cmp_s
    )
    assert code_sh == 0 and out_sh is not None, err_sh
    assert out_sh["totals"]["processes"] == 3
    assert out_sh["totals"]["narrow_passes"] == 1000

    code_sp, out_sp, err_sp = _run_gate(tmp_path, capsys, weight=1, scope="pool", journal=straddle_s)
    assert code_sp == 2 and out_sp is None, err_sp
    assert NODES[0] in err_sp and " b " in err_sp and str(START_MS + 50) in err_sp, err_sp

    # Clean stop straddling E: settles last=1 at E - 50ms, pass last=1 at E + 50ms.
    straddle_e = [
        _pass_entry(NODES[0], "a", started, START_MS - 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "a", started, START_MS + 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "a", started, END_MS - 30_000, added={"le_5ms": 600}),
        _pass_entry(NODES[0], "a", started, END_MS + 50, added={"le_5ms": 605}, last=1),
        _settle_entry(NODES[0], "a", START_MS - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "a", END_MS - 50, totals={"arrived": 605, "same": 605}, last=1),
    ] + p2
    cmp_e = [
        _settle_entry(NODES[0], "a", START_MS - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "a", END_MS - 50, totals={"arrived": 605, "same": 605}, last=1),
        _settle_entry(NODES[1], "p2", START_MS - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[1], "p2", END_MS + 5 * MINUTE + 30_000, totals={"arrived": 600, "same": 600}),
    ]
    code_eh, out_eh, err_eh = _run_gate(
        tmp_path, capsys, weight=50, scope="hour", journal=straddle_e, compare=cmp_e
    )
    assert code_eh == 0 and out_eh is not None, err_eh
    assert out_eh["totals"]["processes"] == 2
    assert out_eh["totals"]["narrow_passes"] == 1000
    assert out_eh["totals"]["passes"] == 1005

    code_ep, out_ep, err_ep = _run_gate(tmp_path, capsys, weight=1, scope="pool", journal=straddle_e)
    assert code_ep == 0 and out_ep is not None, err_ep

    # A genuinely missing settle-total process or pass-total process is still refused (exit 2).
    only_pass = [e for e in _steady_journal(500, 500) if not ("edge settles total" in e["jsonPayload"]["MESSAGE"] and "process=p1 " in e["jsonPayload"]["MESSAGE"])]
    code_op, out_op, _ = _run_gate(tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=only_pass)
    assert code_op == 2 and out_op is None

    extra_settle = _steady_journal(500, 500) + [_settle_entry(NODES[0], "ghost", START_MS + 10 * MINUTE, totals={"arrived": 1, "same": 1})]
    code_es, out_es, _ = _run_gate(tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=extra_settle)
    assert code_es == 2 and out_es is None


def test_holding_rules_and_no_hourly_statistical_gates(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """No rate gate or hourly statistical gate remains; hour reads only hard and comparison
    continuously; pool reads every hour, misses immediately on missed added, and holds at
    72 hours (exit 5)."""
    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    flat = " ".join(step5.split())
    for required in (
        "each hour, `hard` and `comparison` are read without a gap from the first step's start through weight `100` (the hour that holds an apply included), and either failing (`stop`, exit `4`) stops the step at once",
        "The pool, from the step's apply (or fresh start after a prescribed restart) to the latest hour's end, is read every hour",
        "it fails at once when a pool gate is missed (exit `1`)",
        "and when `count` or `added` is still not met `72` hours after the step's start, it exits `5` and stays held at its weight for a person to decide rather than failing.",
        "A closing pool read has a fixed end, so if it is neither met nor missed it exits `5` at once, held for a person to decide.",
        "No rate gate or hourly statistical gate remains.",
    ):
        assert required in flat, required
    assert "three hours running" not in flat
    assert "still not met 24 hours after its start" not in flat

    # An hour with poor added latency STILL exits 0 on --scope hour (only hard and comparison
    # are read), and misses immediately on --scope pool once count is reached.
    bad_pool_j = _steady_journal(500, 500, added_n1={"le_5ms": 450, "le_250ms": 50})
    code_h, out_h, _ = _run_gate(
        tmp_path, capsys, weight=50, scope="hour", edge_lb=[], journal=bad_pool_j
    )
    assert code_h == 0 and out_h is not None
    assert out_h["gates"]["hard"]["state"] == "met"
    assert out_h["gates"]["comparison"]["state"] == "met"
    for g in ("added", "count"):
        assert out_h["gates"][g]["state"] == "skipped"

    code_p, out_p, _ = _run_gate(
        tmp_path,
        capsys,
        weight=50,
        scope="pool",
        start=START_ISO,
        end=END_ISO,
        edge_lb=[],
        journal=bad_pool_j,
    )
    assert code_p == 1 and out_p is not None
    assert out_p["gates"]["added"]["state"] == "missed"


def test_cuts_counter_wide_stop_and_release_mix_rules(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Hard stops when wide cut rose; unrelated disconnects do not excuse a cut; caller-caused
    aborts without cut do not stop hard; mixed cut presence is refused; all-without-cut yields
    hard=not_met."""
    started = START_MS - 10 * MINUTE
    p2 = _steady_journal(500, 500)[8:]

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

    steady_cut = [
        _pass_entry(NODES[0], "p1", started, START_MS - 30_000, added={"le_5ms": 100}, cut=2),
        _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={"le_5ms": 100}, cut=2),
        _pass_entry(NODES[0], "p1", started, END_MS - 30_000, added={"le_5ms": 600}, cut=2),
        _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 600}, cut=2),
        *early_cut[4:],
    ]
    code_sc, out_sc, _ = _run_gate(tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=steady_cut + p2)
    assert code_sc == 0 and out_sc is not None and out_sc["totals"]["cut"] == 0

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

    mixed_j = _steady_journal(500, 500, cut_n1=0, cut_n2=None)
    code_mix, out_mix, err_mix = _run_gate(tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=mixed_j)
    assert code_mix == 2 and out_mix is None and "cut" in err_mix

    no_cut_j = _steady_journal(500, 500, cut_n1=None, cut_n2=None)
    code_nc, out_nc, _ = _run_gate(tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=no_cut_j)
    assert code_nc == 3 and out_nc is not None
    assert out_nc["totals"]["cut"] is None
    assert out_nc["gates"]["hard"]["state"] == "not_met"

    code_nc_stop, out_nc_stop, _ = _run_gate(
        tmp_path, capsys, weight=0, scope="hour", edge_lb=[_lb(502, "0.100s")], other_lb=[], journal=no_cut_j
    )
    assert code_nc_stop == 4 and out_nc_stop is not None and out_nc_stop["gates"]["hard"]["state"] == "stop"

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
    """Every process started in the read writes an all-zero last=0 start line within 5 s of
    started_ms and matches a systemd start line; missing start lines or unclean stops fail
    the read; clean restart gaps may be at most 60 s."""
    p2 = _steady_journal()[8:]
    t1 = START_MS + 20 * MINUTE
    t2 = START_MS + 40 * MINUTE
    t3 = END_MS - 30_000

    chain = [
        _pass_entry(NODES[0], "a", START_MS - 10 * MINUTE, START_MS - 30_000, added={"le_5ms": 50}),
        _pass_entry(NODES[0], "a", START_MS - 10 * MINUTE, START_MS + 30_000, added={"le_5ms": 50}),
        _pass_entry(NODES[0], "a", START_MS - 10 * MINUTE, t1, added={"le_5ms": 200}, last=1),
        _settle_entry(NODES[0], "a", START_MS - 30_000, totals={"arrived": 50, "same": 50}),
        _settle_entry(NODES[0], "a", START_MS + 30_000, totals={"arrived": 50, "same": 50}),
        _settle_entry(NODES[0], "a", t1, totals={"arrived": 200, "same": 200}, last=1),
        _systemd_start_entry(NODES[0], t1 + 50_000, process="b"),
        _start_pass_entry(NODES[0], "b", t1 + 50_000),
        _pass_entry(NODES[0], "b", t1 + 50_000, t2, added={"le_5ms": 150}, last=1),
        _settle_entry(NODES[0], "b", t2, totals={"arrived": 150, "same": 150}, last=1),
        _systemd_start_entry(NODES[0], t2, process="c"),
        _start_pass_entry(NODES[0], "c", t2, at_ms=t2 + 5_000),
        _pass_entry(NODES[0], "c", t2, t3, added={"le_5ms": 150}, last=1),
        _settle_entry(NODES[0], "c", t3, totals={"arrived": 150, "same": 150}, last=1),
        _systemd_start_entry(NODES[0], t3, process="d"),
        _start_pass_entry(NODES[0], "d", t3),
        _pass_entry(NODES[0], "d", t3, END_MS + 30_000, added={"le_5ms": 50}),
        _settle_entry(NODES[0], "d", END_MS + 30_000, totals={"arrived": 50, "same": 50}),
    ]
    code_ok, out_ok, _ = _run_gate(tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=chain + p2)
    assert code_ok == 0 and out_ok is not None

    # Intervening crash process with start line and no last=1 -> refused (exit 2).
    intervening_crash = chain + [
        _systemd_start_entry(NODES[0], t1 + 10_000, process="intervening"),
        _start_pass_entry(NODES[0], "intervening", t1 + 10_000),
    ]
    code_ic, out_ic, _ = _run_gate(
        tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=intervening_crash + p2
    )
    assert code_ic == 2 and out_ic is None

    # Missing pass start line on process b -> refused.
    no_start_b = [e for i, e in enumerate(chain) if i != 7]
    code_nsb, out_nsb, _ = _run_gate(
        tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=no_start_b + p2
    )
    assert code_nsb == 2 and out_nsb is None

    # Start line 5,001 ms after started_ms -> refused.
    late_start = list(chain)
    late_start[11] = _start_pass_entry(NODES[0], "c", t2, at_ms=t2 + 5_001)
    code_ls, out_ls, _ = _run_gate(
        tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=late_start + p2
    )
    assert code_ls == 2 and out_ls is None

    # Non-zero first line or last=1 first line -> refused.
    nonzero_start = list(chain)
    nonzero_start[7] = _pass_entry(NODES[0], "b", t1 + 50_000, t1 + 50_000, added={"le_5ms": 1})
    code_nz, out_nz, _ = _run_gate(
        tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=nonzero_start + p2
    )
    assert code_nz == 2 and out_nz is None

    last_start = list(chain)
    last_start[7] = _pass_entry(NODES[0], "b", t1 + 50_000, t1 + 50_000, added={}, status={}, last=1)
    code_ls1, out_ls1, _ = _run_gate(
        tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=last_start + p2
    )
    assert code_ls1 == 2 and out_ls1 is None

    # Process started at S - 2s whose all-zero start line lands at S + 1s succeeds with baseline 0.
    near_s = [
        _pass_entry(NODES[0], "prev", START_MS - 10 * MINUTE, START_MS - 30_000, added={"le_5ms": 10}, last=1),
        _settle_entry(NODES[0], "prev", START_MS - 30_000, totals={"arrived": 10, "same": 10}, last=1),
        _systemd_start_entry(NODES[0], START_MS - 2_000, process="cur"),
        _start_pass_entry(NODES[0], "cur", START_MS - 2_000, at_ms=START_MS + 1_000),
        _pass_entry(NODES[0], "cur", START_MS - 2_000, END_MS - 30_000, added={"le_5ms": 500}),
        _pass_entry(NODES[0], "cur", START_MS - 2_000, END_MS + 30_000, added={"le_5ms": 500}),
        _settle_entry(NODES[0], "cur", START_MS + 30_000, totals={"arrived": 0}),
        _settle_entry(NODES[0], "cur", END_MS - 30_000, totals={"arrived": 500, "same": 500}),
        _settle_entry(NODES[0], "cur", END_MS + 30_000, totals={"arrived": 500, "same": 500}),
    ]
    code_ns, out_ns, _ = _run_gate(tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=near_s + p2)
    assert code_ns == 0 and out_ns is not None and out_ns["totals"]["passes"] == 1000

    # Without --restart-journal, a leading process started in [S - 5m, S) may
    # have its systemd line before the read; from S on it must be matched.
    win = gate.FIVE_MINUTES_MS
    for offset_ms, with_systemd, want in (
        (0, False, 0), (win - 1, False, 0), (win, False, 2), (win, True, 0), (win - 1, True, 0),
    ):
        started = START_MS - 5 * MINUTE + offset_ms
        at_read_start = [
            *([_systemd_start_entry(NODES[0], started - 1_000, process="cur")] if with_systemd else []),
            _start_pass_entry(NODES[0], "cur", started),
            *(
                [_pass_entry(NODES[0], "cur", started, START_MS - 30_000, added={})]
                if started <= START_MS - 30_000
                else []
            ),
            _pass_entry(NODES[0], "cur", started, START_MS + 30_000, added={}),
            _pass_entry(NODES[0], "cur", started, END_MS - 30_000, added={"le_5ms": 500}),
            _pass_entry(NODES[0], "cur", started, END_MS + 30_000, added={"le_5ms": 500}),
            *(
                [_settle_entry(NODES[0], "cur", START_MS - 30_000, totals={"arrived": 0})]
                if started <= START_MS - 30_000
                else []
            ),
            _settle_entry(NODES[0], "cur", START_MS + 30_000, totals={"arrived": 0}),
            _settle_entry(NODES[0], "cur", END_MS - 30_000, totals={"arrived": 500, "same": 500}),
            _settle_entry(NODES[0], "cur", END_MS + 30_000, totals={"arrived": 500, "same": 500}),
        ]
        code_rs, _, err_rs = _run_gate(
            tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=at_read_start + p2
        )
        assert code_rs == want, (offset_ms, with_systemd, err_rs)

    # Exact 60s restart gap succeeds; 60,001 ms fails.
    for gap_ms, want in ((60_000, 0), (60_001, 2)):
        gapped = list(chain)
        gapped[6] = _systemd_start_entry(NODES[0], t1 + gap_ms, process="b")
        gapped[7] = _start_pass_entry(NODES[0], "b", t1 + gap_ms)
        gapped[8] = _pass_entry(NODES[0], "b", t1 + gap_ms, t2, added={"le_5ms": 150}, last=1)
        code_g, _, _ = _run_gate(tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=gapped + p2)
        assert code_g == want, gap_ms

    # Process started before S - 5m that stops without last=1 and without a line >= E fails.
    unclean_old = [
        _pass_entry(NODES[0], "old", START_MS - 10 * MINUTE, START_MS - 30_000, added={"le_5ms": 10}, last=0),
        _settle_entry(NODES[0], "old", START_MS - 30_000, totals={"arrived": 10, "same": 10}, last=0),
        _systemd_start_entry(NODES[0], START_MS - 20_000, process="new"),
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
    """LB reads start 30 s before each hour; entries belong to the hour holding start + latency
    (or start when untimed)."""
    edge_f3 = [_lb(429, "3.000s", timestamp="2026-12-22T09:59:58Z")]
    code_f3, out_f3, _ = _run_gate(
        tmp_path, capsys, weight=0, scope="hour", edge_lb=edge_f3, other_lb=[], journal=_steady_journal(0, 0)
    )
    assert code_f3 == 4 and out_f3 is not None
    assert out_f3["edge_lb"]["throttled"] == 1
    assert out_f3["gates"]["hard"]["state"] == "stop"

    edge_outside = [
        _lb(429, "1.999999999s", timestamp="2026-12-22T09:59:58Z"),
        _lb(429, "2.000s", timestamp="2026-12-22T10:59:58Z"),
        _lb(200, "0.100s", timestamp="2026-12-22T09:59:30Z"),
    ]
    code_out, out_out, _ = _run_gate(
        tmp_path, capsys, weight=0, scope="hour", edge_lb=edge_outside, other_lb=[], journal=_steady_journal(0, 0)
    )
    assert code_out == 0 and out_out is not None and out_out["edge_lb"]["throttled"] == 0

    edge_exact_s = [_lb(429, "2.000s", timestamp="2026-12-22T09:59:58Z")]
    code_es, out_es, _ = _run_gate(
        tmp_path, capsys, weight=0, scope="hour", edge_lb=edge_exact_s, other_lb=[], journal=_steady_journal(0, 0)
    )
    assert code_es == 4 and out_es is not None and out_es["edge_lb"]["throttled"] == 1

    code_ut_pre, out_ut_pre, _ = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        scope="hour",
        edge_lb=[_lb(200, None, severity="WARNING", timestamp="2026-12-22T09:59:59Z")],
        other_lb=[],
        journal=_steady_journal(0, 0),
    )
    assert code_ut_pre == 0 and out_ut_pre is not None and out_ut_pre["edge_lb"]["untimed"] == 0

    code_ut_in, out_ut_in, _ = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        scope="hour",
        edge_lb=[_lb(200, None, severity="WARNING", timestamp=START_ISO)],
        other_lb=[],
        journal=_steady_journal(0, 0),
    )
    assert code_ut_in == 4 and out_ut_in is not None and out_ut_in["edge_lb"]["untimed"] == 1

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
    assert out_2h["edge_lb"]["slow"] == 2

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
    """--edge-lb and --other-lb require contiguous HOUR=FILE coverage on the step's hour grid,
    enforce whole-hour span length (and 1 hour for hour scope), allow empty wrapped files,
    and refuse files at 100,000 entries."""
    code_omit, out_omit, _ = _run_gate(
        tmp_path,
        capsys,
        weight=50,
        scope="pool",
        start=START_ISO,
        end=HOUR2_END_ISO,
        edge_lb={
            START_ISO: [_lb(timestamp=MID_ISO) for _ in range(50)],
            HOUR2_ISO: [_lb(timestamp=MID2_ISO) for _ in range(50)],
        },
        other_lb={START_ISO: [_other_lb(timestamp=MID_ISO) for _ in range(100)]},
        journal=_steady_journal(500, 500, start_ms=START_MS, end_ms=HOUR2_END_MS),
    )
    assert code_omit == 2 and out_omit is None

    for sc, s_iso, e_iso in (
        ("hour", START_ISO, "2026-12-22T10:30:00Z"),
        ("pool", START_ISO, "2026-12-22T11:30:00Z"),
        ("hour", START_ISO, HOUR2_END_ISO),
    ):
        code_len, out_len, _ = _run_gate(
            tmp_path, capsys, weight=0, scope=sc, start=s_iso, end=e_iso, edge_lb=[], other_lb=[]
        )
        assert code_len == 2 and out_len is None, (sc, s_iso, e_iso)

    code_grid_ok, out_grid_ok, err_grid_ok = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        scope="pool",
        start=START_ISO,
        end=HOUR2_END_ISO,
        edge_lb={START_ISO: [], HOUR2_ISO: [_lb(200, "1.200s", timestamp="2026-12-22T11:30:00Z")]},
        other_lb={START_ISO: [], HOUR2_ISO: []},
        journal=_steady_journal(0, 0, start_ms=START_MS, end_ms=HOUR2_END_MS),
    )
    assert code_grid_ok == 0 and out_grid_ok is not None and out_grid_ok["edge_lb"]["slow"] == 1, err_grid_ok

    code_grid_bad, out_grid_bad, _ = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        scope="pool",
        start=START_ISO,
        end=HOUR2_END_ISO,
        edge_lb={START_ISO: [], "2026-12-22T12:00:00Z": []},
        other_lb={START_ISO: [], HOUR2_ISO: []},
        journal=_steady_journal(0, 0, start_ms=START_MS, end_ms=HOUR2_END_MS),
    )
    assert code_grid_bad == 2 and out_grid_bad is None

    # Non-zero-minute HOUR=FILE arguments are refused with exit 2.
    g_s = "2026-12-22T10:17:00Z"
    g_h2 = "2026-12-22T11:17:00Z"
    code_noncanon, out_noncanon, err_noncanon = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        scope="pool",
        start=START_ISO,
        end=HOUR2_END_ISO,
        edge_lb={g_s: [], g_h2: []},
        other_lb={g_s: [], g_h2: []},
        journal=_steady_journal(0, 0, start_ms=START_MS, end_ms=HOUR2_END_MS),
    )
    assert code_noncanon == 2 and out_noncanon is None and g_s in err_noncanon

    empty_edge = tmp_path / "empty_edge_grid.json"
    empty_edge.write_text(json.dumps(_wrap_lb(START_ISO, [], backend=gate.EDGE_BACKEND)), encoding="utf-8")
    empty_other = tmp_path / "empty_other_grid.json"
    empty_other.write_text(json.dumps(_wrap_lb(START_ISO, [], backend=gate.OTHER_BACKEND)), encoding="utf-8")
    j_path = tmp_path / "j_grid.json"
    j_path.write_text(json.dumps(_steady_journal(0, 0)), encoding="utf-8")
    for bad_edge_args in (
        [f"{START_ISO}={empty_edge}", f"{START_ISO}={empty_edge}"],
        [f"{START_ISO}={empty_edge}", f"{HOUR2_ISO}={empty_edge}"],
        [str(empty_edge)],
        [f"={empty_edge}"],
        [f"{START_ISO}="],
    ):
        code_ba = gate.main([
            "--weight", "0", "--configured-weight", "0",
            "--start", START_ISO, "--end", END_ISO, "--scope", "hour",
            "--way-back", str(tmp_path / "way_back.txt"),
            "--nodes", ",".join(NODES), "--edge-lb", *bad_edge_args,
            "--other-lb", f"{START_ISO}={empty_other}",
            "--journal", str(j_path),
        ])
        cap = capsys.readouterr()
        assert code_ba == 2 and cap.out == "", bad_edge_args

    full_path = tmp_path / "full.json"
    full_path.write_text(
        '{"backend":"tr-fastpath-edge-backend","start":"2026-12-22T09:59:30Z","end":"2026-12-22T11:00:00Z","fetched":"2026-12-22T11:05:00Z","entries":['
        + ",".join("{}" for _ in range(100_000))
        + "]}",
        encoding="utf-8",
    )
    code_full = gate.main([
        "--weight", "0", "--configured-weight", "0",
        "--start", START_ISO, "--end", END_ISO, "--scope", "hour",
        "--way-back", str(tmp_path / "way_back.txt"),
        "--nodes", ",".join(NODES), "--edge-lb", f"{START_ISO}={full_path}",
        "--other-lb", f"{START_ISO}={empty_other}",
        "--journal", str(j_path),
    ])
    cap_full = capsys.readouterr()
    assert code_full == 2 and cap_full.out == "" and "100000" in cap_full.err


def test_held_weight_timing_release_restart_wording_and_behavior(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Finding 5 (Rule D): whatever weight is held when the timing release reaches the last
    node restarts its measurement at the first hour boundary at least five minutes after the
    last systemd start that came with the release, so the old binary's start lines fall
    before the read's five-minute lookback."""
    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    flat = " ".join(step5.split())
    assert (
        "whatever weight is held when the timing release reaches the last node of `tr-fastpath-edge-backend` "
        "restarts its measurement (hours, pool, count, and 72-hour hold) at the first hour boundary at least "
        "five minutes after the last systemd start that came with the release, so the old binary's start lines "
        "fall before the read's five-minute lookback. That prescribed restart starts both continuity chains "
        "afresh: read the fresh pool (`--start` at that hour boundary) without `--previous-end`, and read its "
        "first hourly read likewise without `--previous-end` and with the pool's `--restart-journal`. Pass "
        "`--restart-journal \"$HOME/.tr-settle-weight/restart_journal.json\"` "
        "and `--release COMMIT` (the 40-hex release the roll "
        "took, read from `fastpath_release` in `infra/fastpath.tf` on the commit that pinned it) on every "
        "`--start` pool read so the script verifies the restart, and at weights `5`, `50`, and `100` (closing "
        "reads included) also pass `--handoff` from `$HOME/.tr-settle-weight/handoff.txt` (omitted and refused "
        "at weights `0` and `1`, since weight `0` sends the edge no settles) so the restart line is verified to "
        "fall at or after `B1 + 5 minutes` when the weight was surely held."
    ) in flat
    assert (
        "Otherwise, each positive weight's pool is read by its own apply times (`--applied A0,A1`, not an "
        "hour boundary), with overages from `A0` to `E` (or to `B1 + 5 minutes` on a closing read) and "
        "minimum count and proportional allowances from `A1 + 5 minutes` to `E` (or to `B0` on a closing "
        "read), so the five-minute propagation margin after an apply counts in both pools' overages and in "
        "neither pool's count, and a first positive weight after weight `0` is covered from its own apply."
    ) in flat
    assert "only the first step applied after the timing release" not in flat
    assert "at the first hour that begins after that node started it." not in flat
    assert "first hour boundary at least five minutes after its apply completed" not in flat

    # Finding 5 scenario: node 0 resets at 09:56 (old binary systemd start, no pass totals),
    # then restarts onto the new binary at 09:57 (second systemd start, new process started
    # at 09:57:01). Starting the pool at 10:00 puts both systemd starts inside [09:55, ...),
    # refusing the pool (exit 2). Moving the start to 11:00 (first hour boundary at least
    # 5 minutes after 09:57) places both reset starts before the 10:55 lookback and passes.
    old_sys = START_MS - 4 * MINUTE
    new_sys = START_MS - 3 * MINUTE
    new_start = new_sys + 1_000
    p2_10 = _steady_journal(50, 50, start_ms=START_MS, end_ms=END_MS)[8:]
    j_at_10 = [
        _systemd_start_entry(NODES[0], old_sys, process="p1"),
        _systemd_start_entry(NODES[0], new_sys, process="new1"),
        _start_pass_entry(NODES[0], "new1", new_start),
        _pass_entry(NODES[0], "new1", new_start, START_MS - 30_000, added={"le_5ms": 0}),
        _pass_entry(NODES[0], "new1", new_start, START_MS + 30_000, added={"le_5ms": 0}),
        _pass_entry(NODES[0], "new1", new_start, END_MS - 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "new1", new_start, END_MS + 30_000, added={"le_5ms": 100}),
        _settle_entry(NODES[0], "new1", START_MS - 30_000, totals={"arrived": 0}),
        _settle_entry(NODES[0], "new1", END_MS + 30_000, totals={"arrived": 100, "same": 100}),
    ] + p2_10
    c_10, o_10, e_10 = _run_gate(
        tmp_path, capsys, weight=1, scope="pool", start=START_ISO, end=END_ISO, edge_lb=[], other_lb=[], journal=j_at_10
    )
    assert c_10 == 2 and o_10 is None and "systemd start" in e_10

    p2_11 = _steady_journal(50, 50, start_ms=END_MS, end_ms=HOUR2_END_MS)[8:]
    j_at_11 = [
        _pass_entry(NODES[0], "new1", new_start, END_MS - 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "new1", new_start, END_MS + 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "new1", new_start, HOUR2_END_MS - 30_000, added={"le_5ms": 200}),
        _pass_entry(NODES[0], "new1", new_start, HOUR2_END_MS + 30_000, added={"le_5ms": 200}),
        _settle_entry(NODES[0], "new1", END_MS - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "new1", HOUR2_END_MS + 30_000, totals={"arrived": 200, "same": 200}),
    ] + p2_11
    c_11, o_11, err_11 = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=HOUR2_ISO,
        end=HOUR2_END_ISO,
        edge_lb=[],
        other_lb=[],
        journal=j_at_11,
    )
    assert c_11 == 0 and o_11 is not None, err_11

    # Exact 5-minute boundary: old binary booted at 09:54:20 (< 09:55), new binary systemd
    # start at 09:55:00 (== S - 5m) with process start at 09:55:01 -> S = 10:00 passes.
    exact_sys = START_MS - 5 * MINUTE
    exact_start = exact_sys + 1_000
    j_exact = [
        _systemd_start_entry(NODES[0], exact_sys, process="new2"),
        _start_pass_entry(NODES[0], "new2", exact_start),
        _pass_entry(NODES[0], "new2", exact_start, START_MS - 30_000, added={"le_5ms": 0}),
        _pass_entry(NODES[0], "new2", exact_start, START_MS + 30_000, added={"le_5ms": 0}),
        _pass_entry(NODES[0], "new2", exact_start, END_MS - 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "new2", exact_start, END_MS + 30_000, added={"le_5ms": 100}),
        _settle_entry(NODES[0], "new2", START_MS - 30_000, totals={"arrived": 0}),
        _settle_entry(NODES[0], "new2", END_MS + 30_000, totals={"arrived": 100, "same": 100}),
    ] + p2_10
    c_ex, o_ex, err_ex = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=START_ISO,
        end=END_ISO,
        restart_journal=[_systemd_start_entry(NODES[0], exact_sys, process="new2")],
        edge_lb=[],
        other_lb=[],
        journal=j_exact,
    )
    assert c_ex == 0 and o_ex is not None, err_ex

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
    """Per service.go shutdown order, a process's last=1 settles total must have at_ms <=
    its last=1 settle pass total's, with no impossible cross-stream lines."""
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
            _systemd_start_entry(NODES[0], restart_at, process="b"),
            _start_pass_entry(NODES[0], "b", restart_at),
            _pass_entry(NODES[0], "b", restart_at, END_MS - 30_000, added={"le_5ms": 300}),
            _pass_entry(NODES[0], "b", restart_at, END_MS + 30_000, added={"le_5ms": 300}),
            _settle_entry(NODES[0], "b", END_MS - 30_000, totals={"arrived": 300, "same": 300}),
            _settle_entry(NODES[0], "b", END_MS + 30_000, totals={"arrived": 300, "same": 300}),
        ])
        return lines + p2

    for s_at in (t_stop - 2_000, t_stop):
        code_ok, out_ok, _ = _run_gate(
            tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=shutdown_journal(t_stop, s_at)
        )
        assert code_ok == 0 and out_ok is not None, s_at

    for s_after in (t_stop + 1, t_stop + MINUTE):
        code_bad, out_bad, _ = _run_gate(
            tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=shutdown_journal(t_stop, s_after)
        )
        assert code_bad == 2 and out_bad is None, s_after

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
    """Script reads --compare hourly; requires closing line >= E + 5m or last=1 for every
    active process; refuses truncation at 100,000; stops on differs growth or
    fastpath.settle_differs in span."""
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

    edge_p = tmp_path / "cmp_e.json"
    other_p = tmp_path / "cmp_o.json"
    j_p = tmp_path / "cmp_j.json"
    full_cmp = tmp_path / "cmp_full.json"
    edge_p.write_text(json.dumps(_wrap_lb(START_ISO, [_lb()], backend=gate.EDGE_BACKEND)), encoding="utf-8")
    other_p.write_text(json.dumps(_wrap_lb(START_ISO, [_other_lb()], backend=gate.OTHER_BACKEND)), encoding="utf-8")
    j_p.write_text(json.dumps(_steady_journal()), encoding="utf-8")
    full_cmp.write_text("[" + ",".join("{}" for _ in range(100_000)) + "]", encoding="utf-8")
    code_trunc = gate.main([
        "--weight", "50", "--configured-weight", "50",
        "--start", START_ISO, "--end", END_ISO, "--scope", "hour",
        "--way-back", str(tmp_path / "way_back.txt"),
        "--nodes", ",".join(NODES),
        "--edge-lb", f"{START_ISO}={edge_p}",
        "--other-lb", f"{START_ISO}={other_p}",
        "--journal", str(j_p),
        "--compare", str(full_cmp),
    ])
    cap_t = capsys.readouterr()
    assert code_trunc == 2 and cap_t.out == "" and "100000" in cap_t.err

    code_miss_cmp, out_miss_cmp, _ = _run_gate(tmp_path, capsys, weight=50, scope="hour", compare=None)
    assert code_miss_cmp == 2 and out_miss_cmp is None

    code_w0_cmp, out_w0_cmp, _ = _run_gate(
        tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], compare=_steady_compare()
    )
    assert code_w0_cmp == 2 and out_w0_cmp is None

    code_empty_cmp, out_empty_cmp, _ = _run_gate(tmp_path, capsys, weight=50, scope="hour", compare=[])
    assert code_empty_cmp == 2 and out_empty_cmp is None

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

    # Pre-existing differs matching in both --journal and --compare stays met.
    pre_diff_j = _steady_journal(base_differs_n1=2, close_differs_n1=2)
    pre_diff_cmp = _steady_compare(base_differs_n1=2, close_differs_n1=2) + [
        _differs_entry(NODES[0], START_MS - 1_000),
    ]
    code_pre, out_pre, _ = _run_gate(
        tmp_path, capsys, weight=50, scope="hour", journal=pre_diff_j, compare=pre_diff_cmp
    )
    assert code_pre == 0 and out_pre is not None
    assert out_pre["gates"]["comparison"]["state"] == "met"
    assert out_pre["gates"]["comparison"]["differs_delta"] == 0
    assert out_pre["gates"]["comparison"]["differs_lines"] == 0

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

    t_mid = START_MS + 30 * MINUTE
    p2 = _steady_journal()[8:]
    restart_j = [
        _pass_entry(NODES[0], "a", START_MS - 10 * MINUTE, START_MS - 30_000, added={"le_5ms": 50}),
        _pass_entry(NODES[0], "a", START_MS - 10 * MINUTE, START_MS + 30_000, added={"le_5ms": 50}),
        _pass_entry(NODES[0], "a", START_MS - 10 * MINUTE, t_mid, added={"le_5ms": 200}, last=1),
        _settle_entry(NODES[0], "a", START_MS - 30_000, totals={"arrived": 50, "same": 50}),
        _settle_entry(NODES[0], "a", START_MS + 30_000, totals={"arrived": 50, "same": 50}),
        _settle_entry(NODES[0], "a", t_mid, totals={"arrived": 200, "same": 200}, last=1),
        _systemd_start_entry(NODES[0], t_mid, process="b"),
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
    """Step 5 covers every open or opened incident of any policy whose name begins
    'TR Fast path' (including enabler policies) plus the three gateway policies."""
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


def test_lb_classification_ignores_quick_successes_and_counts_adverse(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every LB summary field counts adverse or unsampled entries without expanding or
    counting quick backend-sent successes."""
    sampled = [
        _lb(202, "0.070s"),
        _lb(202, "0.050s"),
        _lb(202, "0.090s"),
        _lb(200, "0.500s"),
        _lb(200, "0.300s"),
        _lb(200, "0.499s"),
        _lb(200, "0.320s"),
        _lb(204, "0.040s"),
        _lb(302, "0.040s"),
        _lb(200, None, severity="INFO"),
        _lb(None, "0.050s", "response_sent_by_backend", severity="INFO"),
    ]
    whole = [
        _lb(200, None, severity="WARNING"),
        _lb(302, "0.040s", severity="WARNING"),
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
        "odd": 1,
    }
    code, out, _ = _run_gate(
        tmp_path, capsys, weight=0, scope="hour", edge_lb=entries, other_lb=[], journal=_steady_journal(0, 0)
    )
    assert code == 4 and out is not None
    assert out["edge_lb"] == expected

    edge_missing = [_lb(200, "0.050s", severity=None), _lb(None, "0.050s", "response_sent_by_backend")]
    summary = gate.summarize_lb(edge_missing)
    assert summary.to_dict()["unanswered"] == [{"details": "response_sent_by_backend", "n": 1}]
    assert "all" not in summary.to_dict()
    assert "rows" not in summary.to_dict()
    assert "quick_by_status" not in summary.to_dict()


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
    empty.write_text(json.dumps(_wrap_lb(START_ISO, [], backend=gate.OTHER_BACKEND)), encoding="utf-8")
    journal = tmp_path / "journal.json"
    journal.write_text(json.dumps(_steady_journal(0, 0)), encoding="utf-8")
    base_entry = _lb(200, "0.100s")
    for idx, body in enumerate((
        "",
        "{}",
        "[1]",
        '{"backend":"tr-fastpath-edge-backend","start":"2026-12-22T09:59:30Z","end":"2026-12-22T11:00:00Z","fetched":"2026-12-22T11:05:00Z","entries":[{"a":1,"a":2}]}',
        json.dumps(_wrap_lb(START_ISO, [{**base_entry, "httpRequest": {**base_entry["httpRequest"], "latency": "bad"}}])),
        json.dumps(_wrap_lb(START_ISO, [{**base_entry, "httpRequest": {**base_entry["httpRequest"], "status": True}}])),
        json.dumps(_wrap_lb(START_ISO, [{**base_entry, "httpRequest": {**base_entry["httpRequest"], "status": -1}}])),
        json.dumps(_wrap_lb(START_ISO, [{**base_entry, "httpRequest": "not-an-object"}])),
        json.dumps(_wrap_lb(START_ISO, [{**base_entry, "jsonPayload": "not-an-object"}])),
        json.dumps(_wrap_lb(START_ISO, [{**base_entry, "severity": 123}])),
        json.dumps(_wrap_lb(START_ISO, [{**base_entry, "jsonPayload": {"statusDetails": 123}}])),
    )):
        bad = tmp_path / f"bad_{idx}.json"
        bad.write_text(body, encoding="utf-8")
        code = gate.main([
            "--weight", "0", "--configured-weight", "0",
            "--start", START_ISO, "--end", END_ISO, "--scope", "hour",
            "--way-back", str(tmp_path / "way_back.txt"),
            "--nodes", ",".join(NODES), "--edge-lb", f"{START_ISO}={bad}",
            "--other-lb", f"{START_ISO}={empty}",
            "--journal", str(journal),
        ])
        cap = capsys.readouterr()
        assert code == 2 and cap.out == "", (idx, body, cap.out, cap.err)

    dup_id = _next_id("dup")
    lb_refusal_cases: tuple[tuple[str, dict[str, Any]], ...] = (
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
    )
    for label, overrides in lb_refusal_cases:
        code, out, _ = _run_gate(tmp_path, capsys, weight=0, scope="hour", journal=_steady_journal(0, 0), **overrides)
        assert code == 2 and out is None, label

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
        "jsonPayload": {"MESSAGE": msg, "_SYSTEMD_INVOCATION_ID": _invocation_id(NODES[0], "p1")},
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
    """Decreasing counters, impossible rises, or incomplete final settle totals fail the
    read with exit 2."""
    started = START_MS - 10 * MINUTE
    p2 = _steady_journal()[8:]
    base_s = [
        _settle_entry(NODES[0], "p1", START_MS - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "p1", START_MS + 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "p1", END_MS - 30_000, totals={"arrived": 101, "same": 101}),
        _settle_entry(NODES[0], "p1", END_MS + 30_000, totals={"arrived": 101, "same": 101}),
    ]

    bad_aborted = [
        _pass_entry(NODES[0], "p1", started, START_MS - 30_000, added={"le_5ms": 100}, aborted=0),
        _pass_entry(NODES[0], "p1", started, START_MS + 30_000, added={"le_5ms": 100}, aborted=0),
        _pass_entry(NODES[0], "p1", started, END_MS - 30_000, added={"le_5ms": 101}, aborted=2),
        _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 101}, aborted=2),
        *base_s,
    ]
    code_ba, out_ba, _ = _run_gate(tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=bad_aborted + p2)
    assert code_ba == 2 and out_ba is None

    empty_added = {b: 0 for b in gate.ADDED_BUCKETS}
    p1_inv = _invocation_id(NODES[0], "p1")
    prev_ln = gate.PassLine(
        NODES[0], "p1", p1_inv, started, False, START_MS, 100, 0, 0, {**empty_added, "le_5ms": 100}, {"200": 100}
    )
    cur_bad_status = gate.PassLine(
        NODES[0], "p1", p1_inv, started, False, START_MS + MINUTE, 101, 0, 0, {**empty_added, "le_5ms": 101}, {"200": 102}
    )
    with pytest.raises(gate.Refused, match=r"status\.200 rose"):
        gate._validate_pass_series("p1", [prev_ln, cur_bad_status])

    t_mid = START_MS + 30 * MINUTE

    def stop_j(final_totals: dict[str, int]) -> list[dict[str, Any]]:
        return [
            _pass_entry(NODES[0], "a", started, START_MS - 30_000, added={"le_5ms": 100}),
            _pass_entry(NODES[0], "a", started, START_MS + 30_000, added={"le_5ms": 100}),
            _pass_entry(NODES[0], "a", started, t_mid, added={"le_5ms": 500}, last=1),
            _settle_entry(NODES[0], "a", START_MS - 30_000, totals={"arrived": 100, "same": 100}),
            _settle_entry(NODES[0], "a", START_MS + 30_000, totals={"arrived": 100, "same": 100}),
            _settle_entry(NODES[0], "a", t_mid, totals=final_totals, last=1),
            _systemd_start_entry(NODES[0], t_mid, process="b"),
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
    direct balancer failure, and odd pass-total statuses; exit code precedence is
    4 > 1 > 3/5 > 0."""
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
        ("edge_untimed_warning", {"edge_lb": [_lb(200, None, severity="WARNING")]}),
        ("edge_odd_warning", {"edge_lb": [_lb(302, "0.050s", severity="WARNING")]}),
        ("edge_odd_not_backend_sent", {"edge_lb": [_lb(204, "0.050s", "client_disconnected_after_partial_response", severity="INFO")]}),
        ("other_untimed_warning", {"other_lb": [_other_lb(200, None, severity="WARNING")]}),
        ("other_odd_warning", {"other_lb": [_other_lb(204, "0.050s", severity="WARNING")]}),
        ("edge_502", {"edge_lb": [_lb(502, "0.100s", "response_sent_by_backend")]}),
        ("edge_502_disconnect", {"edge_lb": [_lb(502, "0.100s", "client_disconnected_after_partial_response")]}),
        ("edge_balancer_503", {"edge_lb": [_lb(503, "0.100s", "failed_to_pick_backend")]}),
        ("edge_throttled", {"edge_lb": [_lb(429, "0.010s")]}),
        ("edge_unanswered_internal", {"edge_lb": [_lb(None, "0.010s", "internal_error")]}),
        ("edge_unanswered_backend_sent_warning", {"edge_lb": [_lb(None, "0.010s", "response_sent_by_backend", severity="WARNING")]}),
        ("edge_bad_details_backend_cut", {"edge_lb": [_lb(200, "0.100s", "backend_connection_closed_before_data_sent_to_client")]}),
        ("edge_bad_details_none", {"edge_lb": [_lb(200, "0.100s", None)]}),
        ("edge_bad_details_armor", {"edge_lb": [_lb(403, "0.010s", "denied_by_security_policy")]}),
        ("other_balancer_504", {"other_lb": [_other_lb(504, "24.000s", "backend_timeout")]}),
        ("other_unanswered_internal", {"other_lb": [_other_lb(None, "0.010s", "internal_error")]}),
        ("totals_odd_status_204", {"journal": _steady_journal(1, 0, status_n1={"204": 1})}),
        ("totals_odd_status_302", {"journal": _steady_journal(1, 0, status_n1={"302": 1})}),
        ("totals_500_status", {"journal": _steady_journal(1, 0, status_n1={"500": 1})}),
        ("totals_502_status", {"journal": _steady_journal(1, 0, status_n1={"502": 1})}),
        ("totals_504_status", {"journal": _steady_journal(1, 0, status_n1={"504": 1})}),
    ]
    for label, overrides in stop_cases:
        call_kwargs: dict[str, Any] = {"journal": _steady_journal(0, 0), **overrides}
        code, out, _ = _run_gate(tmp_path, capsys, weight=0, scope="hour", **call_kwargs)
        assert code == 4 and out is not None and out["gates"]["hard"]["state"] == "stop", label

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
    """Exact floor bounds on added and zero-pass rule at pool scope."""
    code_z, out_z, _ = _run_gate(
        tmp_path,
        capsys,
        weight=50,
        scope="pool",
        start=START_ISO,
        end=END_ISO,
        edge_lb=[],
        other_lb=[_other_lb() for _ in range(100)],
        journal=_steady_journal(0, 0, start_ms=START_MS, end_ms=END_MS),
    )
    assert code_z == 3 and out_z is not None
    for name in ("added", "count"):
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
            tmp_path,
            capsys,
            weight=50,
            scope="pool",
            start=START_ISO,
            end=END_ISO,
            journal=_steady_journal(500, 500, added_n1=added_n1, start_ms=START_MS, end_ms=END_MS),
        )
        assert out is not None and out["gates"]["added"]["state"] == want, label
        assert code == (0 if want == "met" else 1), label

    for passes, bucket, count, want in (
        (9, "le_50ms", 0, "met"),
        (9, "le_50ms", 1, "not_met"),
        (10, "le_50ms", 1, "met"),
        (10, "le_50ms", 2, "not_met"),
        (99, "le_250ms", 0, "met"),
        (99, "le_250ms", 1, "not_met"),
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
            weight=1,
            scope="pool",
            journal=_steady_journal(passes, 0, added_n1={"le_5ms": passes - count, bucket: count}),
        )
        assert out_f is not None and out_f["gates"]["added"]["state"] == want, (passes, bucket, count)


# What gcloud says to the runbook's own commands: the fixture of each read, by its times.
RUNBOOK_GCLOUD = (
    "import json, os, re, sys\n"
    "fixtures = json.loads(open(os.environ['E2E_FIXTURES'], encoding='utf-8').read())\n"
    "if sys.argv[1:4] == ['compute', 'url-maps', 'describe']:\n"
    "    assert sys.argv[4] == 'trusted-router-control-map', sys.argv\n"
    "    print(json.dumps(fixtures['url_map']))\n"
    "    sys.exit(0)\n"
    "assert sys.argv[1:3] == ['logging', 'read'], sys.argv\n"
    "query = sys.argv[3]\n"
    "assert '--limit=100000' in sys.argv and '--format=json' in sys.argv, sys.argv\n"
    "start = re.search(r'timestamp *>=? *\"([^\"]+)\"', query).group(1)\n"
    "end = re.search(r'timestamp *<=? *\"([^\"]+)\"', query).group(1)\n"
    "if 'fastpath_journal' in query:\n"
    "    if 'fastpath edge settle pass total: ' in query:\n"
    "        assert 'labels.\"unit\"=\"fastpath.service\"' in query, query\n"
    "        assert 'fastpath edge settles total: metric=edge_settles ' in query, query\n"
    "        assert '^fastpath[.]settle_differs ' in query, query\n"
    "        assert 'jsonPayload.UNIT=\"fastpath.service\"' in query, query\n"
    "        assert 'Started fastpath.service' in query, query\n"
    "        print(json.dumps(fixtures[f'journal|{start}|{end}']))\n"
    "    elif 'fastpath edge settles total: metric=edge_settles ' in query:\n"
    "        assert 'labels.\"unit\"=\"fastpath.service\"' in query, query\n"
    "        assert '^fastpath[.]settle_differs ' in query, query\n"
    "        print(json.dumps(fixtures[f'compare|{start}|{end}']))\n"
    "    else:\n"
    "        assert 'jsonPayload.UNIT=\"fastpath.service\"' in query, query\n"
    "        assert 'Started fastpath.service' in query, query\n"
    "        assert 'labels.\"unit\"=\"fastpath.service\"' not in query, query\n"
    "        print(json.dumps(fixtures[f'restart|{start}|{end}']))\n"
    "else:\n"
    "    assert 'httpRequest.requestUrl=~\"^https?://[^/?#]+/internal/gateway/settle([?].*)?$\"' in query, query\n"
    "    backend = re.search(r'backend_service_name=\"([^\"]+)\"', query).group(1)\n"
    "    print(json.dumps(fixtures[f'{backend}|{start}|{end}']))\n"
)


@pytest.mark.parametrize("where", ["journal", "compare"])
def test_a_difference_is_read_by_its_own_line_alone(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], where: str,
) -> None:
    """The line of a record that differs is read as either release writes it, and the line
    of its members, or one given a difference's name in an id, is not one."""

    def read(message: str) -> tuple[int, dict[str, Any] | None, str]:
        entry = _differs_entry(NODES[0], START_MS + 10 * MINUTE)
        entry["jsonPayload"]["MESSAGE"] = message
        lines = {"journal": _steady_journal(), "compare": _steady_compare()}
        lines[where] = [*lines[where], entry]
        return _run_gate(tmp_path, capsys, scope="hour", **lines)

    for members in ("-", "charge,shard"):
        code, report, _ = read(f"fastpath.settle_differs authorization_id=gwa-1 what=record python=200 members={members}")
        assert code == 4 and report is not None and report["gates"]["comparison"]["state"] == "stop"
    for other in (
        "fastpath.settle_record_members authorization_id=fastpath.settle_differs members=unread",
        "fastpath.heartbeat_differs authorization_id=fastpath.settle_differs seq=1",
    ):
        code, report, err = read(other)
        assert (code, report) == (2, None) and "does not parse" in err, other


@pytest.mark.parametrize(("where", "until", "minutes"), [("journal", "J_END", 3), ("compare", "CMP_END", 7)])
def test_a_read_ends_where_its_export_does(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], where: str, until: str, minutes: int,
) -> None:
    """The runbook's export leaves out the instant it ends at, so the reader takes no line of
    that instant: one that it counted would be in no export that anybody reads."""
    assert f'AND timestamp<\\"${{{until}:-' in RUNBOOK.read_text(encoding="utf-8")
    end = START_MS + 60 * MINUTE + minutes * MINUTE
    for at, want in ((end - 1, 4), (end, 2)):
        lines = {"journal": _steady_journal(), "compare": _steady_compare()}
        lines[where] = [*lines[where], _differs_entry(NODES[0], at)]
        code, report, err = _run_gate(tmp_path, capsys, scope="hour", **lines)
        assert code == want, (at - end, err)
        assert (report is None) == (want == 2) and ("outside allowed span" in err) == (want == 2)


def test_runbook_gcloud_blocks_run_end_to_end_into_script(tmp_path: Path) -> None:
    """Step 5's URL map weight read, hourly LB read (recording backend and query intervals),
    journal read (including systemd starts), comparison read, and script block run end-to-end
    for both single-hour and multi-hour pools, and fail closed."""
    bash = shutil.which("bash") or "/bin/bash"

    doc = RUNBOOK.read_text(encoding="utf-8")
    section = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    blocks = [textwrap.dedent(b) for b in re.findall(r"```bash\n(.*?)```", section, flags=re.S)]

    weight_block = next(b for b in blocks if "url-maps describe trusted-router-control-map" in b)
    hourly_lb_block = next(
        b for b in blocks if 'mv "$work/edge_out.json" "$HOME/.tr-settle-weight/edge_lb_${tag}.json"' in b
    )
    assert 'mv "$work/other_out.json" "$HOME/.tr-settle-weight/other_lb_${tag}.json"' in hourly_lb_block
    journal_block = next(b for b in blocks if "fastpath edge settle pass total: " in b)
    restart_block = next(
        b for b in blocks if '$HOME/.tr-settle-weight/restart_journal.json' in b and "logging read" in b
    )
    compare_block = next(b for b in blocks if "COMPARE_OUT:-$HOME/.tr-settle-weight/compare_journal.json" in b)
    script_block = next(b for b in blocks if "scripts/fastpath/settle_weight_gate.py" in b)
    assert '--edge-lb "${hour}=$HOME/.tr-settle-weight/edge_lb_${tag}.json"' in script_block
    assert '--other-lb "${hour}=$HOME/.tr-settle-weight/other_lb_${tag}.json"' in script_block

    assert (
        '((labels.\\"unit\\"=\\"fastpath.service\\" AND ('
        'jsonPayload.MESSAGE:\\"fastpath edge settle pass total: \\" '
        'OR jsonPayload.MESSAGE:\\"fastpath edge settles total: metric=edge_settles \\" '
        'OR jsonPayload.MESSAGE=~\\"^fastpath[.]settle_differs \\"'
        ')) OR (jsonPayload.UNIT=\\"fastpath.service\\" AND jsonPayload.MESSAGE:\\"Started fastpath.service\\"))'
    ) in " ".join(journal_block.split())
    assert 'jsonPayload.UNIT=\\"fastpath.service\\" AND jsonPayload.MESSAGE:\\"Started fastpath.service\\"' in restart_block
    assert "--project=quill-cloud-proxy" in restart_block
    assert "--limit=100000" in restart_block
    assert "--format=json" in restart_block
    assert 'jsonPayload.MESSAGE=~\\"^fastpath[.]settle_differs \\"' in compare_block
    assert "fastpath edge settles total: metric=edge_settles " in compare_block
    assert "11:07:00Z" in compare_block
    assert "--configured-weight" in script_block
    assert "--previous-end" in script_block
    assert "$HOME/.tr-settle-weight/configured_weight.txt" in script_block
    assert "COMPARE_OUT:-$HOME/.tr-settle-weight/compare_journal.json" in script_block

    work = tmp_path / "e2e"
    work.mkdir()
    state = work / ".tr-settle-weight"
    state.mkdir()
    bin_dir = tmp_path / "e2e_bin"
    bin_dir.mkdir()

    end_2h = HOUR2_END_ISO
    end_2h_ms = HOUR2_END_MS
    cross_id = _next_id("e2e-cross")
    cross_entry = _lb(200, "1.500s", timestamp="2026-12-22T10:59:59.500Z", insert_id=cross_id)
    edge_h1 = [_lb(200, "1.100s", timestamp="2026-12-22T10:15:00Z")] + [
        _lb(200, "0.100s", timestamp="2026-12-22T10:20:00Z") for _ in range(10)
    ] + [cross_entry]
    edge_h2 = [cross_entry] + [_lb(200, "0.120s", timestamp="2026-12-22T11:45:00Z") for _ in range(10)]
    other_h1 = [_other_lb(200, "1.200s", timestamp="2026-12-22T10:15:00Z")] + [
        _other_lb(200, "0.090s", timestamp="2026-12-22T10:20:00Z") for _ in range(10)
    ]
    other_h2: list[dict[str, Any]] = []
    j_h1 = _steady_journal(500, 500, start_ms=START_MS, end_ms=END_MS)
    cmp_h1 = _steady_compare(start_ms=START_MS, end_ms=END_MS)
    j_pool = _steady_journal(500, 500, start_ms=START_MS, end_ms=end_2h_ms)
    cmp_pool = _steady_compare(start_ms=START_MS, end_ms=end_2h_ms)
    rj_pool = [_systemd_start_entry(NODES[0], START_MS - 10 * MINUTE, process="p1")]

    fixtures: dict[str, Any] = {
        "url_map": _url_map_json(50),
        "tr-fastpath-edge-backend|2026-12-22T09:59:30Z|2026-12-22T11:00:00Z": edge_h1,
        "tr-fastpath-edge-backend|2026-12-22T10:59:30Z|2026-12-22T12:00:00Z": edge_h2,
        "trusted-router-control-terminal-c1-backend|2026-12-22T09:59:30Z|2026-12-22T11:00:00Z": other_h1,
        "trusted-router-control-terminal-c1-backend|2026-12-22T10:59:30Z|2026-12-22T12:00:00Z": other_h2,
        "journal|2026-12-22T09:55:00Z|2026-12-22T11:03:00Z": j_h1,
        "compare|2026-12-22T09:55:00Z|2026-12-22T11:07:00Z": cmp_h1,
        "journal|2026-12-22T09:55:00Z|2026-12-22T12:03:00Z": j_pool,
        "compare|2026-12-22T09:55:00Z|2026-12-22T12:07:00Z": cmp_pool,
        "restart|2026-12-22T08:55:00Z|2026-12-22T09:55:00Z": rj_pool,
    }
    fixtures_path = tmp_path / "fixtures.json"
    fixtures_path.write_text(json.dumps(fixtures), encoding="utf-8")

    (bin_dir / "gcloud").write_text(f"#!{sys.executable}\n{RUNBOOK_GCLOUD}", encoding="utf-8")
    (bin_dir / "gcloud").chmod(0o755)
    (bin_dir / "python3").symlink_to(sys.executable)

    env = {
        **os.environ,
        "HOME": str(work),
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "E2E_FIXTURES": str(fixtures_path),
        "EDGE_LB_OUT": "ignored_e2e_edge.json",
        "OTHER_LB_OUT": "ignored_e2e_other.json",
    }

    # 1. Single-hour runbook blocks compose in one shared shell session without colliding.
    (state / "last_hour_end.txt").write_text(f"{START_ISO}\n", encoding="utf-8")
    composed = "\n".join([
        "set -e",
        "OUT=other_lb.json",
        weight_block,
        hourly_lb_block,
        journal_block,
        compare_block,
        script_block,
    ])
    sres = subprocess.run([bash, "-c", composed], cwd=ROOT, env=env, capture_output=True, text=True, check=False)  # noqa: S603
    assert sres.returncode == 0, sres.stdout + sres.stderr
    assert not (work / "ignored_e2e_edge.json").exists()
    assert not (work / "ignored_e2e_other.json").exists()
    hour_report = json.loads(sres.stdout)
    assert hour_report["configured_weight"] == 50
    assert hour_report["previous_end"] == START_ISO
    assert hour_report["gates"]["hard"]["state"] == "met"
    assert hour_report["gates"]["comparison"]["state"] == "met"
    assert hour_report["gates"]["added"]["state"] == "skipped"
    assert hour_report["edge_lb"]["slow"] == 1
    assert hour_report["other_lb"]["slow"] == 1
    assert (state / "last_hour_end.txt").read_text(encoding="utf-8").strip() == END_ISO

    # 2. Read hour 2 (with empty other_lb) and run 2-hour --scope pool.
    h2_res = subprocess.run(  # noqa: S603
        [bash, "-c", hourly_lb_block],
        cwd=ROOT,
        env={**env, "HOUR": HOUR2_ISO},
        capture_output=True,
        text=True,
        check=False,
    )
    assert h2_res.returncode == 0, h2_res.stderr
    edge_args = [
        f"{START_ISO}={state / 'edge_lb_2026-12-22T100000Z.json'}",
        f"{HOUR2_ISO}={state / 'edge_lb_2026-12-22T110000Z.json'}",
    ]
    other_args = [
        f"{START_ISO}={state / 'other_lb_2026-12-22T100000Z.json'}",
        f"{HOUR2_ISO}={state / 'other_lb_2026-12-22T110000Z.json'}",
    ]

    jp_res = subprocess.run(  # noqa: S603
        [bash, "-c", journal_block],
        cwd=ROOT,
        env={
            **env,
            "J_START": "2026-12-22T09:55:00Z",
            "J_END": "2026-12-22T12:03:00Z",
            "JOURNAL_OUT": str(work / "journal_pool.json"),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert jp_res.returncode == 0, jp_res.stderr
    cp_res = subprocess.run(  # noqa: S603
        [bash, "-c", compare_block],
        cwd=ROOT,
        env={
            **env,
            "CMP_START": "2026-12-22T09:55:00Z",
            "CMP_END": "2026-12-22T12:07:00Z",
            "COMPARE_OUT": str(work / "compare_pool.json"),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert cp_res.returncode == 0, cp_res.stderr
    rj_res = subprocess.run(  # noqa: S603
        [bash, "-c", restart_block],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert rj_res.returncode == 0, rj_res.stderr

    cw = (state / "configured_weight.txt").read_text(encoding="utf-8").strip()
    pool_res = subprocess.run(  # noqa: S603
        [
            sys.executable,
            "scripts/fastpath/settle_weight_gate.py",
            "--weight",
            "50",
            "--configured-weight",
            cw,
            "--start",
            START_ISO,
            "--end",
            end_2h,
            "--handoff",
            "50,2026-12-22T09:30:00Z,2026-12-22T09:35:00Z",
            "--ramp",
            "2026-12-22T09:00:00Z,2026-12-22T09:00:30Z",
            "--way-back",
            str(state / "way_back.txt"),
            "--scope",
            "pool",
            "--nodes",
            ",".join(NODES),
            "--edge-lb",
            *edge_args,
            "--other-lb",
            *other_args,
            "--journal",
            str(work / "journal_pool.json"),
            "--restart-journal",
            str(state / "restart_journal.json"),
            "--release",
            TEST_RELEASE,
            "--compare",
            str(work / "compare_pool.json"),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert pool_res.returncode == 0, pool_res.stdout + pool_res.stderr
    pool_report = json.loads(pool_res.stdout)
    assert pool_report["edge_lb"]["slow"] == 2
    assert pool_report["other_lb"]["slow"] == 1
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
        ("weight", weight_block),
        ("hourly_lb", hourly_lb_block),
        ("journal", journal_block),
        ("restart_journal", restart_block),
        ("compare", compare_block),
    ):
        sub = tmp_path / f"fail_{name}"
        sub.mkdir()
        fres = subprocess.run([bash, "-c", block], cwd=sub, env={**fail_env, "HOME": str(sub)}, capture_output=True, text=True, check=False)  # noqa: S603
        assert fres.returncode != 0 and fres.stdout.strip() == "", (name, fres.returncode, fres.stdout, fres.stderr)


def test_contiguous_pools_catch_pass_between_qualify_and_apply(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Each positive weight's pool is read by its apply times (--applied A0,A1)
    and closed by the next weight's apply (--closing --next-applied B0,B1) with
    the live next weight. A pass over 1 s between the qualifying read and the
    next apply fails the closing read, and the next weight's pool does not count
    passes before its apply."""
    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    flat = " ".join(step5.split())
    assert "A weight's latency is read by the times of its own apply (`A0`, `A1`) and of the next weight's apply (`B0`, `B1`), not by hour boundaries" in flat
    assert "For example, if weight `5` applied from `10:20:00Z` to `10:20:30Z` and weight `50` applied from `11:20:00Z` to `11:20:30Z`" in flat
    assert "first hour boundary at least five minutes after its apply completed" not in flat

    hour3_iso = "2026-12-22T13:00:00Z"
    hour3_ms = gate.parse_utc_ms(hour3_iso)
    a0_iso = "2026-12-22T10:00:00Z"
    a1_iso = "2026-12-22T10:00:30Z"
    a_spec = f"{a0_iso},{a1_iso}"
    a0_ms = gate.parse_utc_ms(a0_iso)
    a1_plus_p_ms = gate.parse_utc_ms(a1_iso) + 5 * MINUTE
    b0_iso = "2026-12-22T11:20:00Z"
    b1_iso = "2026-12-22T11:20:30Z"
    b_spec = f"{b0_iso},{b1_iso}"
    b0_ms = gate.parse_utc_ms(b0_iso)
    b1_plus_p_ms = gate.parse_utc_ms(b1_iso) + 5 * MINUTE
    b1_plus_p_iso = gate.format_utc_ms(b1_plus_p_ms)
    started = a0_ms - 10 * MINUTE
    t_1109 = gate.parse_utc_ms("2026-12-22T11:09:00Z")

    # Weight 5 qualifies at 11:00 from apply A with 500 passes and one pass over 1 s.
    p2_h1 = _steady_journal(
        250, 250, start_ms=a0_ms, end_ms=END_MS, narrow_start_ms=a1_plus_p_ms, narrow_end_ms=END_MS
    )[8:]
    w5_qual_j = [
        _pass_entry(NODES[0], "p1", started, a0_ms - 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "p1", started, a1_plus_p_ms + 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "p1", started, END_MS - 30_000, added={"le_5ms": 349, "gt_1s": 1}),
        _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 349, "gt_1s": 1}),
        _settle_entry(NODES[0], "p1", a0_ms - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "p1", a1_plus_p_ms + 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "p1", END_MS - 30_000, totals={"arrived": 350, "same": 350}),
        _settle_entry(NODES[0], "p1", END_MS + 30_000, totals={"arrived": 350, "same": 350}),
    ] + p2_h1
    code_w5, out_w5, err_w5 = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        scope="pool",
        applied=a_spec,
        end=END_ISO,
        previous_end=gate.format_utc_ms(a1_plus_p_ms),
        handoff=f"5,{a_spec}",
        edge_lb=[],
        other_lb=[],
        journal=w5_qual_j,
    )
    assert code_w5 == 0 and out_w5 is not None, err_w5
    assert out_w5["gates"]["added"]["over_1s"] == 1

    # Another pass over 1 s lands at 11:09 while still at weight 5. Weight 50
    # applies from 11:20:00Z to 11:20:30Z.
    p2_close = _steady_journal(
        250, 500, start_ms=a0_ms, end_ms=b1_plus_p_ms, narrow_start_ms=a1_plus_p_ms, narrow_end_ms=b0_ms
    )[8:] + [_settle_entry(NODES[1], "p2", b1_plus_p_ms + 5 * MINUTE + 30_000, totals={"arrived": 600, "same": 600})]
    w5_closing_miss_j = [
        _pass_entry(NODES[0], "p1", started, a0_ms - 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "p1", started, a1_plus_p_ms + 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "p1", started, END_MS - 30_000, added={"le_5ms": 349, "gt_1s": 1}),
        _pass_entry(NODES[0], "p1", started, t_1109, added={"le_5ms": 349, "gt_1s": 2}),
        _pass_entry(NODES[0], "p1", started, b0_ms - 30_000, added={"le_5ms": 648, "gt_1s": 2}),
        _pass_entry(NODES[0], "p1", started, b1_plus_p_ms + 30_000, added={"le_5ms": 648, "gt_1s": 2}),
        _settle_entry(NODES[0], "p1", a0_ms - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "p1", a1_plus_p_ms + 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "p1", b0_ms - 30_000, totals={"arrived": 650, "same": 650}),
        _settle_entry(NODES[0], "p1", b1_plus_p_ms + 30_000, totals={"arrived": 650, "same": 650}),
        _settle_entry(NODES[0], "p1", b1_plus_p_ms + 5 * MINUTE + 30_000, totals={"arrived": 650, "same": 650}),
    ] + p2_close
    # The hourly read for [11:00, 12:00) stays without a gap at live weight 50.
    p2_h2 = _steady_journal(300, 250, start_ms=END_MS, end_ms=HOUR2_END_MS)[8:]
    h2_journal = [
        _pass_entry(NODES[0], "p1", started, END_MS - 30_000, added={"le_5ms": 349, "gt_1s": 1}),
        _pass_entry(NODES[0], "p1", started, END_MS + 30_000, added={"le_5ms": 349, "gt_1s": 1}),
        _pass_entry(NODES[0], "p1", started, t_1109, added={"le_5ms": 349, "gt_1s": 2}),
        _pass_entry(NODES[0], "p1", started, HOUR2_END_MS - 30_000, added={"le_5ms": 648, "gt_1s": 2}),
        _pass_entry(NODES[0], "p1", started, HOUR2_END_MS + 30_000, added={"le_5ms": 648, "gt_1s": 2}),
        _settle_entry(NODES[0], "p1", END_MS - 30_000, totals={"arrived": 350, "same": 350}),
        _settle_entry(NODES[0], "p1", END_MS + 30_000, totals={"arrived": 350, "same": 350}),
        _settle_entry(NODES[0], "p1", HOUR2_END_MS - 30_000, totals={"arrived": 650, "same": 650}),
        _settle_entry(NODES[0], "p1", HOUR2_END_MS + 30_000, totals={"arrived": 650, "same": 650}),
    ] + p2_h2
    cmp_h2 = [
        _settle_entry(NODES[0], "p1", END_MS - 30_000, totals={"arrived": 350, "same": 350}),
        _settle_entry(NODES[0], "p1", HOUR2_END_MS + 5 * MINUTE + 30_000, totals={"arrived": 650, "same": 650}),
        _settle_entry(NODES[1], "p2", END_MS - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[1], "p2", HOUR2_END_MS + 5 * MINUTE + 30_000, totals={"arrived": 350, "same": 350}),
    ]
    code_hr, out_hr, err_hr = _run_gate(
        tmp_path,
        capsys,
        weight=50,
        configured_weight=50,
        scope="hour",
        start=HOUR2_ISO,
        end=HOUR2_END_ISO,
        previous_end=END_ISO,
        edge_lb=[],
        other_lb=[],
        journal=h2_journal,
        compare=cmp_h2,
    )
    assert code_hr == 0 and out_hr is not None, err_hr
    assert out_hr["gates"]["added"]["state"] == "skipped"

    # Weight 5's closing pool read runs against live weight 50 with --closing
    # and --next-applied and misses on the second pass over 1 s at 11:09.
    code_close_miss, out_close_miss, err_close_miss = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        configured_weight=50,
        closing=True,
        scope="pool",
        applied=a_spec,
        next_applied=b_spec,
        previous_end=gate.format_utc_ms(a1_plus_p_ms),
        handoff=f"5,{a_spec}",
        edge_lb=[],
        other_lb=[],
        journal=w5_closing_miss_j,
    )
    assert code_close_miss == 1 and out_close_miss is not None, err_close_miss
    assert out_close_miss["closing"] is True
    assert out_close_miss["weight"] == 5
    assert out_close_miss["configured_weight"] == 50
    assert out_close_miss["next_weight"] == 50
    assert out_close_miss["end"] == b1_plus_p_iso
    assert out_close_miss["gates"]["added"]["state"] == "missed"
    assert out_close_miss["gates"]["added"]["narrow_over_1s"] == 2
    assert out_close_miss["gates"]["count"]["state"] == "met"

    # Without a second pass over 1 s, weight 5's closing pool read exits 0.
    w5_closing_ok_j = _steady_journal(
        550,
        500,
        added_n1={"le_5ms": 549, "gt_1s": 1},
        start_ms=a0_ms,
        end_ms=b1_plus_p_ms,
        narrow_start_ms=a1_plus_p_ms,
        narrow_end_ms=b0_ms,
        compare_close=True,
    )
    code_close_ok, out_close_ok, err_close_ok = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        configured_weight=50,
        closing=True,
        scope="pool",
        applied=a_spec,
        next_applied=b_spec,
        previous_end=gate.format_utc_ms(a1_plus_p_ms),
        handoff=f"5,{a_spec}",
        edge_lb=[],
        other_lb=[],
        journal=w5_closing_ok_j,
    )
    assert code_close_ok == 0 and out_close_ok is not None, err_close_ok
    assert out_close_ok["closing"] is True
    assert out_close_ok["next_weight"] == 50
    assert out_close_ok["gates"]["added"]["state"] == "met"

    # Closing weight 1 after applying weight 5 judges proportional added using
    # weight 1's minimum count (100), not weight 5's (500).
    code_w1_close, out_w1_close, err_w1_close = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        configured_weight=5,
        closing=True,
        scope="pool",
        applied=a_spec,
        next_applied=b_spec,
        edge_lb=[],
        other_lb=[],
        journal=_steady_journal(
            140,
            0,
            added_n1={"le_5ms": 138, "le_250ms": 2},
            start_ms=a0_ms,
            end_ms=b1_plus_p_ms,
            narrow_start_ms=a1_plus_p_ms,
            narrow_end_ms=b0_ms,
            compare_close=True,
        ),
    )
    assert code_w1_close == 1 and out_w1_close is not None, err_w1_close
    assert out_w1_close["gates"]["count"]["state"] == "met"
    assert out_w1_close["gates"]["added"]["state"] == "missed"

    # --closing validates scope, step weight, and next configured weight; a
    # non-closing pool read still refuses any configured-weight mismatch.
    for w, cw, sc, use_closing in (
        (5, 50, "pool", False),
        (5, 50, "hour", True),
        (0, 1, "pool", True),
        (100, 100, "pool", True),
        (5, 5, "pool", True),
        (5, 100, "pool", True),
        (1, 50, "pool", True),
    ):
        rc_bad, out_bad, _ = _run_gate(
            tmp_path,
            capsys,
            weight=w,
            configured_weight=cw,
            closing=use_closing,
            scope=sc,
            applied=a_spec if sc == "pool" and w > 0 else None,
            next_applied=b_spec if use_closing else None,
            start=START_ISO if (sc == "hour" or w == 0) else _UNSET,
            end=END_ISO if not use_closing else _UNSET,
            edge_lb=[],
            other_lb=[],
            journal=_steady_journal(500, 500, start_ms=START_MS, end_ms=END_MS),
        )
        assert rc_bad == 2 and out_bad is None, (w, cw, sc, use_closing)

    # Weight 50's new pool reads from apply B (chained via --previous-end B1 + P).
    # Passes from before B0 (here 650 passes on p1 before 11:20, including two over
    # 1 s) do not count toward weight 50's minimum count or added allowances.
    w50_p1_pre = {"le_5ms": 648, "gt_1s": 2}
    w50_p1_end = {"le_5ms": 848, "gt_1s": 2}
    p2_h3 = _steady_journal(
        0,
        200,
        base_passes=600,
        base_arrived=600,
        start_ms=b0_ms,
        end_ms=hour3_ms,
        narrow_start_ms=b1_plus_p_ms,
        narrow_end_ms=hour3_ms,
    )[8:]
    w50_only_own_j = [
        _pass_entry(NODES[0], "p1", started, b0_ms - 30_000, added=w50_p1_pre),
        _pass_entry(NODES[0], "p1", started, b1_plus_p_ms + 30_000, added=w50_p1_pre),
        _pass_entry(NODES[0], "p1", started, hour3_ms - 30_000, added=w50_p1_end),
        _pass_entry(NODES[0], "p1", started, hour3_ms + 30_000, added=w50_p1_end),
        _settle_entry(NODES[0], "p1", b0_ms - 30_000, totals={"arrived": 650, "same": 650}),
        _settle_entry(NODES[0], "p1", b1_plus_p_ms + 30_000, totals={"arrived": 650, "same": 650}),
        _settle_entry(NODES[0], "p1", hour3_ms - 30_000, totals={"arrived": 850, "same": 850}),
        _settle_entry(NODES[0], "p1", hour3_ms + 30_000, totals={"arrived": 850, "same": 850}),
    ] + p2_h3
    code_w50_short, out_w50_short, err_w50_short = _run_gate(
        tmp_path,
        capsys,
        weight=50,
        configured_weight=50,
        scope="pool",
        applied=b_spec,
        end=hour3_iso,
        previous_end=b1_plus_p_iso,
        handoff=f"50,{b_spec}",
        edge_lb=[],
        other_lb=[],
        journal=w50_only_own_j,
    )
    assert code_w50_short == 3 and out_w50_short is not None, err_w50_short
    assert out_w50_short["previous_end"] == b1_plus_p_iso
    assert out_w50_short["totals"]["passes"] == 400
    assert out_w50_short["totals"]["narrow_passes"] == 400
    assert out_w50_short["totals"]["over_1s"] == 0
    assert out_w50_short["gates"]["count"]["state"] == "not_met"
    assert out_w50_short["gates"]["added"]["state"] == "met"

    # A gap between the closing read's end (B1 + P) and a later apply is refused
    # by --previous-end.
    gap_applied = "2026-12-22T11:30:00Z,2026-12-22T11:30:30Z"
    gap_a0_ms = gate.parse_utc_ms("2026-12-22T11:30:00Z")
    gap_n_start_ms = gate.parse_utc_ms("2026-12-22T11:30:30Z") + 5 * MINUTE
    code_gap, out_gap, err_gap = _run_gate(
        tmp_path,
        capsys,
        weight=50,
        scope="pool",
        applied=gap_applied,
        end=hour3_iso,
        previous_end=b1_plus_p_iso,
        handoff=f"50,{gap_applied}",
        edge_lb=[],
        other_lb=[],
        journal=_steady_journal(
            500, 500, start_ms=gap_a0_ms, end_ms=hour3_ms, narrow_start_ms=gap_n_start_ms, narrow_end_ms=hour3_ms
        ),
    )
    assert code_gap == 2 and out_gap is None
    assert "does not match --previous-end" in err_gap

    # Clean new weight 50 pool from apply B to 13:00 with 1,000 of its own fast
    # passes and matching --previous-end and --handoff passes with exit 0.
    code_clean, out_clean, err_clean = _run_gate(
        tmp_path,
        capsys,
        weight=50,
        scope="pool",
        applied=b_spec,
        end=hour3_iso,
        previous_end=b1_plus_p_iso,
        handoff=f"50,{b_spec}",
        edge_lb=[],
        other_lb=[],
        journal=_steady_journal(
            500, 500, start_ms=b0_ms, end_ms=hour3_ms, narrow_start_ms=b1_plus_p_ms, narrow_end_ms=hour3_ms
        ),
    )
    assert code_clean == 0 and out_clean is not None, err_clean
    assert out_clean["previous_end"] == b1_plus_p_iso


def test_answer_statuses_from_edge_totals_and_logging_sampling_exclusions(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Edge answer statuses come whole from pass totals (odd < 400 and non-503
    5xx stop, while 503 is allowed); the LB log is read only for entries the
    backend did not send or entries at WARNING and above; no exclusion in
    infra/logging_sampling.tf can drop any entry class the gate counts."""
    from tests import test_logging_sampling as sampling

    # 1. Read infra/logging_sampling.tf directly and compile every exclusion.
    tf_text = (ROOT / "infra" / "logging_sampling.tf").read_text(encoding="utf-8")
    exclusion_names = re.findall(r'resource\s+"google_logging_project_exclusion"\s+"([a-z0-9_]+)"', tf_text)
    assert "sample_edge_lb_request_successes" in exclusion_names
    assert "sample_control_terminal_c1_lb_request_successes" in exclusion_names

    compiled: list[tuple[str, Any]] = []
    for name in exclusion_names:
        start = tf_text.index(f'resource "google_logging_project_exclusion" "{name}"')
        body_start = tf_text.index("<<-EOT", start) + len("<<-EOT")
        body_end = tf_text.index("EOT", body_start)
        compiled.append((name, sampling._Parser(tf_text[body_start:body_end]).parse()))

    def matching_exclusions(log_entry: dict[str, Any]) -> list[str]:
        hits: list[str] = []
        for name, ast in compiled:
            if sampling._eval(ast, log_entry, False) or sampling._eval(ast, log_entry, True):
                hits.append(name)
        return hits

    # 2. Verify non-vacuity: sample_edge_lb_request_successes drops fast INFO
    # backend-sent 204, 302, untimed 200, and unanswered entries.
    for sampled_case in (
        _lb(204, "0.050s", "response_sent_by_backend", severity="INFO"),
        _lb(302, "0.050s", "response_sent_by_backend", severity="INFO"),
        _lb(200, None, "response_sent_by_backend", severity="INFO"),
        _lb(None, "0.050s", "response_sent_by_backend", severity="INFO"),
    ):
        log_entry = {"logName": sampling.PROJECT_LOGS + "requests", **sampled_case}
        assert "sample_edge_lb_request_successes" in matching_exclusions(log_entry), sampled_case
        # Gate ignores every one of these sampled LB entries.
        assert gate.summarize_lb([sampled_case]) == gate.summarize_lb([]), sampled_case

    # 3. Exhaustive matrix over both backends: any entry that changes LBSummary
    # or hard-gate evaluation must match ZERO exclusions in logging_sampling.tf.
    empty_lb = gate.summarize_lb([])
    clean_totals = gate.SpanTotals(
        processes=2,
        passes=100,
        narrow_passes=100,
        aborted=0,
        cut=0,
        added={b: (100 if b == "le_5ms" else 0) for b in gate.ADDED_BUCKETS},
        narrow_added={b: (100 if b == "le_5ms" else 0) for b in gate.ADDED_BUCKETS},
        status={"200": 100},
        over_25ms=0,
        over_100ms=0,
        over_250ms=0,
        over_1s=0,
        narrow_over_25ms=0,
        narrow_over_100ms=0,
        narrow_over_250ms=0,
        narrow_over_1s=0,
    )
    clean_hard = gate._evaluate_hard(empty_lb, empty_lb, clean_totals)

    statuses: tuple[int | None, ...] = (None, 200, 202, 204, 302, 400, 403, 429, 500, 502, 503, 504)
    latencies: tuple[str | None, ...] = (None, "0.050s", "1.000s")
    details_opts: tuple[str | None, ...] = (
        None,
        "response_sent_by_backend",
        "client_disconnected_before_any_response",
        "client_disconnected_after_partial_response",
        "backend_timeout",
        "failed_to_pick_backend",
        "denied_by_security_policy",
        "internal_error",
    )
    severities: tuple[str | None, ...] = (None, "DEFAULT", "INFO", "NOTICE", "WARNING", "ERROR")
    counted_classes = 0
    for backend in (gate.EDGE_BACKEND, gate.OTHER_BACKEND):
        for status in statuses:
            for latency in latencies:
                for details in details_opts:
                    for severity in severities:
                        for preview in (False, True):
                            entry = _lb(
                                status,
                                latency,
                                details,
                                severity=severity,
                                preview=preview,
                                backend=backend,
                            )
                            summary = gate.summarize_lb([entry])
                            hard_as_edge = gate._evaluate_hard(summary, empty_lb, clean_totals)
                            hard_as_other = gate._evaluate_hard(empty_lb, summary, clean_totals)
                            if summary != empty_lb or hard_as_edge != clean_hard or hard_as_other != clean_hard:
                                counted_classes += 1
                                log_entry = {"logName": sampling.PROJECT_LOGS + "requests", **entry}
                                hits = matching_exclusions(log_entry)
                                assert not hits, (
                                    f"gate-counted entry for {backend} matches sampling exclusions {hits}: {entry}"
                                )
    assert counted_classes > 0

    # 4. Every fastpath_journal line type the gate reads matches zero exclusions.
    journal_entries = [
        _pass_entry(NODES[0], "p1", START_MS, START_MS + MINUTE),
        _settle_entry(NODES[0], "p1", START_MS + MINUTE, totals={"arrived": 1, "same": 1}),
        _systemd_start_entry(NODES[0], START_MS),
        _differs_entry(NODES[0], START_MS + MINUTE),
    ]
    for jentry in journal_entries:
        jlog = {
            "logName": sampling.PROJECT_LOGS + "fastpath_journal",
            "resource": {"type": "gce_instance", "labels": {}},
            "severity": "INFO",
            **jentry,
        }
        assert not matching_exclusions(jlog), jentry

    # 5. Edge pass totals catch odd statuses (< 400 other than 200/202) and
    # non-503 5xx whole even when edge_lb is empty; Python 503 is allowed.
    for code_str, field in (
        ("204", "totals_odd_status"),
        ("302", "totals_odd_status"),
        ("500", "totals_failed_status"),
        ("502", "totals_failed_status"),
        ("504", "totals_failed_status"),
    ):
        rc, out, err = _run_gate(
            tmp_path,
            capsys,
            weight=0,
            scope="hour",
            edge_lb=[],
            other_lb=[],
            journal=_steady_journal(1, 0, status_n1={code_str: 1}),
        )
        assert rc == 4 and out is not None, (code_str, err)
        assert out["gates"]["hard"]["state"] == "stop", code_str
        assert out["gates"]["hard"][field] == {code_str: 1}, (code_str, out["gates"]["hard"])

    rc_503, out_503, err_503 = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        scope="hour",
        edge_lb=[],
        other_lb=[],
        journal=_steady_journal(1, 0, status_n1={"503": 1}),
    )
    assert rc_503 == 0 and out_503 is not None, err_503
    assert out_503["gates"]["hard"]["state"] == "met"
    assert out_503["gates"]["hard"]["totals_failed_status"] == {}

    # 6. Unknown severity string is refused (exit 2).
    rc_bad_sev, out_bad_sev, err_bad_sev = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        scope="hour",
        edge_lb=[_lb(200, "0.100s", severity="BOGUS")],
        other_lb=[],
        journal=_steady_journal(0, 0),
    )
    assert rc_bad_sev == 2 and out_bad_sev is None and "severity" in err_bad_sev


def test_early_added_overage_absorbable_by_minimum_count(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Before a pool reaches its step's minimum count, the proportional parts
    of added (over 25 ms, 100 ms, 250 ms) are never missed (only met or
    not_met), while more than one pass over 1 s still misses at once at any
    count. Once count is met, added is decided against the pool's own passes."""
    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    flat = " ".join(step5.split())
    assert (
        "before `count` is met (`narrow_passes < min_passes`), the proportional parts "
        "(over 25 ms, 100 ms, and 250 ms) are never `missed` (only `met` or `not_met`), "
        "while the absolute cap (`narrow_over_1s > 1`, more than one pass over 1 s) still "
        "misses at once at any count; once `count` is met, `added` is missed when the "
        "opposite bound fails against the pool's own passes"
    ) in flat

    # Weight 1 (min 100): 90 passes in hour 1 with 2 passes over 100 ms
    # (le_250ms), then 120 fast passes in hour 2 (210 passes total). Hour 1
    # must hold as not_met (exit 3), and hour 2 must qualify (exit 0).
    rc_h1, out_h1, err_h1 = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=START_ISO,
        end=END_ISO,
        edge_lb=[],
        other_lb=[],
        journal=_steady_journal(90, 0, added_n1={"le_5ms": 88, "le_250ms": 2}, start_ms=START_MS, end_ms=END_MS),
    )
    assert rc_h1 == 3 and out_h1 is not None, err_h1
    assert out_h1["gates"]["count"]["state"] == "not_met"
    assert out_h1["gates"]["added"]["state"] == "not_met"

    rc_h2, out_h2, err_h2 = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=START_ISO,
        end=HOUR2_END_ISO,
        edge_lb=[],
        other_lb=[],
        journal=_steady_journal(210, 0, added_n1={"le_5ms": 208, "le_250ms": 2}, start_ms=START_MS, end_ms=HOUR2_END_MS),
    )
    assert rc_h2 == 0 and out_h2 is not None, err_h2
    assert out_h2["gates"]["count"]["state"] == "met"
    assert out_h2["gates"]["added"]["state"] == "met"

    # A second pass over 1 s before count is reached still misses at once.
    rc_1s_early, out_1s_early, err_1s_early = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=START_ISO,
        end=END_ISO,
        edge_lb=[],
        other_lb=[],
        journal=_steady_journal(90, 0, added_n1={"le_5ms": 88, "gt_1s": 2}, start_ms=START_MS, end_ms=END_MS),
    )
    assert rc_1s_early == 1 and out_1s_early is not None, err_1s_early
    assert out_1s_early["gates"]["count"]["state"] == "not_met"
    assert out_1s_early["gates"]["added"]["state"] == "missed"

    # Weight 1 (min 100): 20 passes an hour for five hours, one adding 120 ms
    # (le_250ms), the rest under 25 ms. Hours 1-4 hold; hour 5 qualifies.
    for hours, passes, want_code, want_added, want_count in (
        (1, 20, 3, "not_met", "not_met"),
        (2, 40, 3, "not_met", "not_met"),
        (3, 60, 3, "not_met", "not_met"),
        (4, 80, 3, "not_met", "not_met"),
        (5, 100, 0, "met", "met"),
    ):
        end_h = _ms_to_iso(START_MS + hours * HOUR)
        end_h_ms = START_MS + hours * HOUR
        rc, out, err = _run_gate(
            tmp_path,
            capsys,
            weight=1,
            scope="pool",
            start=START_ISO,
            end=end_h,
            edge_lb=[],
            other_lb=[],
            journal=_steady_journal(
                passes,
                0,
                added_n1={"le_5ms": passes - 1, "le_250ms": 1},
                start_ms=START_MS,
                end_ms=end_h_ms,
            ),
        )
        assert rc == want_code and out is not None, (hours, passes, err)
        assert out["gates"]["added"]["state"] == want_added, (hours, passes)
        assert out["gates"]["count"]["state"] == want_count, (hours, passes)

    # Before count is met, proportional overages stay not_met (exit 3) while
    # more than one pass over 1 s misses immediately (exit 1). Once count is
    # met, proportional overages miss against the pool's own passes.
    cases: tuple[tuple[int, int, str, int, int, str], ...] = (
        # weight 1 (min 100) before count: proportional never misses, gt_1s > 1 misses
        (1, 20, "le_50ms", 10, 3, "not_met"),
        (1, 20, "le_50ms", 11, 3, "not_met"),
        (1, 20, "le_250ms", 1, 3, "not_met"),
        (1, 20, "le_250ms", 2, 3, "not_met"),
        (1, 20, "le_1s", 1, 3, "not_met"),
        (1, 20, "gt_1s", 1, 3, "not_met"),
        (1, 20, "gt_1s", 2, 1, "missed"),
        # weight 5 (min 500) before count: proportional never misses, gt_1s > 1 misses
        (5, 40, "le_250ms", 5, 3, "not_met"),
        (5, 40, "le_250ms", 6, 3, "not_met"),
        (5, 40, "le_1s", 1, 3, "not_met"),
        (5, 40, "le_1s", 2, 3, "not_met"),
        (5, 40, "gt_1s", 1, 3, "not_met"),
        (5, 40, "gt_1s", 2, 1, "missed"),
        # weight 50 (min 1000) before count: proportional never misses, gt_1s > 1 misses
        (50, 40, "le_250ms", 10, 3, "not_met"),
        (50, 40, "le_250ms", 11, 3, "not_met"),
        (50, 40, "le_1s", 2, 3, "not_met"),
        (50, 40, "le_1s", 3, 3, "not_met"),
        (50, 40, "gt_1s", 1, 3, "not_met"),
        (50, 40, "gt_1s", 2, 1, "missed"),
        # At or after minimum count: wide_passes governs as before.
        (1, 100, "le_250ms", 2, 1, "missed"),
        (1, 200, "le_250ms", 2, 0, "met"),
        (1, 200, "le_250ms", 3, 1, "missed"),
        (1, 499, "le_1s", 1, 1, "missed"),
        (5, 500, "le_1s", 1, 0, "met"),
        (5, 500, "le_1s", 2, 1, "missed"),
    )
    for weight, passes, bucket, count, want_code, want_state in cases:
        rc, out, err = _run_gate(
            tmp_path,
            capsys,
            weight=weight,
            scope="pool",
            edge_lb=[],
            other_lb=[],
            journal=_steady_journal(passes, 0, added_n1={"le_5ms": passes - count, bucket: count}),
        )
        assert rc == want_code and out is not None, (weight, passes, bucket, count, err)
        assert out["gates"]["added"]["state"] == want_state, (weight, passes, bucket, count)


def test_trailing_systemd_start_near_read_end(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A trailing systemd start line at or after E, after every other start on
    the node, need not yet have a process in the read; every earlier systemd
    line and every process still must be matched by invocation id."""
    read_end_ms = END_MS + 3 * MINUTE

    # Systemd start at E + 2:59 while the new process's zero line lands after
    # E + 3:00 (outside the read) is accepted.
    j_259 = _steady_journal(500, 500) + [_systemd_start_entry(NODES[0], read_end_ms - 1_000)]
    rc_259, out_259, err_259 = _run_gate(
        tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=j_259
    )
    assert rc_259 == 0 and out_259 is not None, err_259

    # Exact boundary: at E passes; 1 ms before E is refused.
    for ts_ms, want in ((END_MS, 0), (END_MS - 1, 2)):
        j_bound = _steady_journal(500, 500) + [_systemd_start_entry(NODES[0], ts_ms)]
        rc, _, err = _run_gate(tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=j_bound)
        assert rc == want, (ts_ms, err)

    # Two unmatched systemd starts near the read end are refused (the earlier
    # one must have exited without a process before the second started).
    j_two_tail = _steady_journal(500, 500) + [
        _systemd_start_entry(NODES[0], read_end_ms - 10_000),
        _systemd_start_entry(NODES[0], read_end_ms - 1_000),
    ]
    rc_two, out_two, _ = _run_gate(tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=j_two_tail)
    assert rc_two == 2 and out_two is None

    # An unmatched systemd start near read end followed by a later matched
    # process is refused (the earlier systemd line cannot wait past read end).
    t_crash = read_end_ms - 30_000
    t_real_sys = read_end_ms - 15_000
    t_real_start = read_end_ms - 10_000
    j_before_proc = _steady_journal(500, 500) + [
        _systemd_start_entry(NODES[0], t_crash),
        _systemd_start_entry(NODES[0], t_real_sys, process="tail_p"),
        _start_pass_entry(NODES[0], "tail_p", t_real_start),
    ]
    rc_bp, out_bp, _ = _run_gate(
        tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=j_before_proc
    )
    assert rc_bp == 2 and out_bp is None

    # A process starting near read end without any systemd start line is still
    # refused (every process must be matched).
    j_proc_no_sys = _steady_journal(500, 500) + [_start_pass_entry(NODES[0], "tail_nosys", read_end_ms - 1_000)]
    rc_pns, out_pns, _ = _run_gate(
        tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=j_proc_no_sys
    )
    assert rc_pns == 2 and out_pns is None


def test_configured_weight_reader_verifies_gateway_host_rules(tmp_path: Path) -> None:
    """The configured-weight reader checks hostRules so moving a gateway host
    to another path matcher (or omitting/wildcarding it) fails closed, while
    unrelated Token Exchange hostRules still pass."""
    bash = shutil.which("bash") or "/bin/bash"
    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    blocks = [textwrap.dedent(b) for b in re.findall(r"```bash\n(.*?)```", step5, flags=re.S)]
    weight_block = next(b for b in blocks if "url-maps describe trusted-router-control-map" in b)

    # Reader's gateway host list matches infra/control_lb_url_map.tf.
    tf_text = (ROOT / "infra" / "control_lb_url_map.tf").read_text(encoding="utf-8")
    tf_match = re.search(
        r'host_rule\s*\{\s*hosts\s*=\s*\[([^\]]*)\]\s*path_matcher\s*=\s*"trusted-router-service-surfaces"',
        tf_text,
        flags=re.S,
    )
    assert tf_match is not None
    tf_hosts = set(re.findall(r'"([a-z0-9.-]+)"', tf_match.group(1)))
    assert tf_hosts == set(GATEWAY_HOSTS)
    for host in tf_hosts:
        assert f'"{host}"' in weight_block, host

    def run_reader(label: str, obj: dict[str, Any]) -> tuple[subprocess.CompletedProcess[str], Path]:
        sub = tmp_path / f"hr_{label}"
        sub.mkdir()
        sbin = sub / "bin"
        sbin.mkdir()
        payload = json.dumps(obj)
        (sbin / "gcloud").write_text(f"#!/usr/bin/env bash\nprintf '%s\\n' '{payload}'\n", encoding="utf-8")
        (sbin / "gcloud").chmod(0o755)
        (sbin / "python3").symlink_to(sys.executable)
        res = subprocess.run(  # noqa: S603
            [bash, "-c", weight_block],
            cwd=sub,
            env={**os.environ, "HOME": str(sub), "PATH": f"{sbin}:{os.environ['PATH']}"},
            capture_output=True,
            text=True,
            check=False,
        )
        return res, sub / ".tr-settle-weight" / "configured_weight.txt"

    # Valid URL map with an unrelated Token Exchange host rule passes.
    valid_with_exchange = _url_map_json(
        50,
        host_rules=[
            {"hosts": list(GATEWAY_HOSTS), "pathMatcher": "trusted-router-service-surfaces"},
            {"hosts": ["nytokenexchange.com"], "pathMatcher": "exchange-new-york"},
        ],
    )
    res_ok, out_ok = run_reader("valid_with_exchange", valid_with_exchange)
    assert res_ok.returncode == 0 and res_ok.stdout == "", res_ok.stderr
    assert out_ok.read_text(encoding="utf-8").strip() == "50"

    # Exact review attack: trustedrouter.com moved to another matcher at weight
    # 100 while trusted-router-service-surfaces still holds weight 50.
    moved_primary = _url_map_json(
        50,
        host_rules=[
            {
                "hosts": [h for h in GATEWAY_HOSTS if h != "trustedrouter.com"],
                "pathMatcher": "trusted-router-service-surfaces",
            },
            {"hosts": ["trustedrouter.com"], "pathMatcher": "other-matcher"},
        ],
    )
    moved_primary["pathMatchers"].append(
        {
            "name": "other-matcher",
            "pathRules": [
                {
                    "paths": ["/internal/gateway/settle"],
                    "routeAction": {
                        "timeout": {"seconds": "24"},
                        "weightedBackendServices": [
                            {
                                "backendService": ".../trusted-router-control-terminal-c1-backend",
                                "weight": 0,
                            },
                            {
                                "backendService": ".../tr-fastpath-edge-backend",
                                "weight": 100,
                            },
                        ],
                    },
                }
            ],
        }
    )

    bad_host_maps: dict[str, dict[str, Any]] = {
        "moved_primary": moved_primary,
        "moved_eu_host": _url_map_json(
            50,
            host_rules=[
                {
                    "hosts": [h for h in GATEWAY_HOSTS if h != "eu.trustedrouter.com"],
                    "pathMatcher": "trusted-router-service-surfaces",
                },
                {"hosts": ["eu.trustedrouter.com"], "pathMatcher": "other-matcher"},
            ],
        ),
        "missing_host_rules": {k: v for k, v in _url_map_json(50).items() if k != "hostRules"},
        "empty_host_rules": _url_map_json(50, host_rules=[]),
        "omitted_primary": _url_map_json(
            50,
            host_rules=[
                {
                    "hosts": [h for h in GATEWAY_HOSTS if h != "trustedrouter.com"],
                    "pathMatcher": "trusted-router-service-surfaces",
                }
            ],
        ),
        "catch_all_other": _url_map_json(
            50,
            host_rules=[
                {"hosts": list(GATEWAY_HOSTS), "pathMatcher": "trusted-router-service-surfaces"},
                {"hosts": ["*"], "pathMatcher": "other-matcher"},
            ],
        ),
        "wildcard_domain_other": _url_map_json(
            50,
            host_rules=[
                {"hosts": list(GATEWAY_HOSTS), "pathMatcher": "trusted-router-service-surfaces"},
                {"hosts": ["*.trustedrouter.com"], "pathMatcher": "other-matcher"},
            ],
        ),
        "host_with_port_other": _url_map_json(
            50,
            host_rules=[
                {"hosts": list(GATEWAY_HOSTS), "pathMatcher": "trusted-router-service-surfaces"},
                {"hosts": ["trustedrouter.com:443"], "pathMatcher": "other-matcher"},
            ],
        ),
        "duplicate_host": _url_map_json(
            50,
            host_rules=[
                {"hosts": list(GATEWAY_HOSTS), "pathMatcher": "trusted-router-service-surfaces"},
                {"hosts": ["trustedrouter.com"], "pathMatcher": "trusted-router-service-surfaces"},
            ],
        ),
    }
    for label, obj in bad_host_maps.items():
        res_bad, out_bad = run_reader(label, obj)
        assert res_bad.returncode != 0 and res_bad.stdout == "" and not out_bad.exists(), label


def test_slow_warmup_and_close_restarts_systemd_matching(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Processes match systemd starts by invocation id regardless of warmup
    duration; the all-zero start line still must land within 5 s of started_ms,
    and close restarts match 1-to-1 by invocation id."""
    assert gate.START_LINE_WINDOW_MS == 5_000
    assert not hasattr(gate, "SYSTEMD_START_WINDOW_MS")
    assert not hasattr(gate, "SYSTEMD_START_MARGIN_MS")

    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    flat = " ".join(step5.split())
    assert "`INVOCATION_ID`" in flat
    assert "`_SYSTEMD_INVOCATION_ID`" in flat
    assert "within 240 s" not in flat
    assert "startBudget" not in flat

    p2 = _steady_journal(500, 500)[8:]
    t_stop = START_MS + 20 * MINUTE

    # 12 s warmup (systemd start at t_stop + 1s, edge started_ms at t_stop + 13s)
    # passes, while a start line more than 5 s after started_ms still fails.
    j_12s = [
        _pass_entry(NODES[0], "a", START_MS - 10 * MINUTE, START_MS - 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "a", START_MS - 10 * MINUTE, START_MS + 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "a", START_MS - 10 * MINUTE, t_stop, added={"le_5ms": 300}, last=1),
        _settle_entry(NODES[0], "a", START_MS - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "a", START_MS + 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "a", t_stop, totals={"arrived": 300, "same": 300}, last=1),
        _systemd_start_entry(NODES[0], t_stop + 1_000, process="b"),
        _start_pass_entry(NODES[0], "b", t_stop + 13_000, at_ms=t_stop + 13_000 + 5_000),
        _pass_entry(NODES[0], "b", t_stop + 13_000, END_MS - 30_000, added={"le_5ms": 300}),
        _pass_entry(NODES[0], "b", t_stop + 13_000, END_MS + 30_000, added={"le_5ms": 300}),
        _settle_entry(NODES[0], "b", END_MS - 30_000, totals={"arrived": 300, "same": 300}),
        _settle_entry(NODES[0], "b", END_MS + 30_000, totals={"arrived": 300, "same": 300}),
    ]
    rc_12s, out_12s, err_12s = _run_gate(
        tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=j_12s + p2
    )
    assert rc_12s == 0 and out_12s is not None, err_12s

    j_12s_late_zero = list(j_12s)
    j_12s_late_zero[7] = _start_pass_entry(NODES[0], "b", t_stop + 13_000, at_ms=t_stop + 13_000 + 5_001)
    rc_lz, out_lz, _ = _run_gate(
        tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=j_12s_late_zero + p2
    )
    assert rc_lz == 2 and out_lz is None

    # Two restarts 30 s apart (closer than SYSTEMD_START_WINDOW_MS),
    # each with a 12 s warmup.
    sys1 = t_stop + 1_000
    start1 = sys1 + 12_000
    stop1 = start1 + 15_000
    sys2 = stop1 + 3_000  # 30 s after sys1, well inside SYSTEMD_START_WINDOW_MS
    start2 = sys2 + 12_000
    j_close = [
        _pass_entry(NODES[0], "a", START_MS - 10 * MINUTE, START_MS - 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "a", START_MS - 10 * MINUTE, START_MS + 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "a", START_MS - 10 * MINUTE, t_stop, added={"le_5ms": 200}, last=1),
        _settle_entry(NODES[0], "a", START_MS - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "a", START_MS + 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "a", t_stop, totals={"arrived": 200, "same": 200}, last=1),
        _systemd_start_entry(NODES[0], sys1, process="b"),
        _start_pass_entry(NODES[0], "b", start1),
        _pass_entry(NODES[0], "b", start1, stop1, added={"le_5ms": 100}, last=1),
        _settle_entry(NODES[0], "b", stop1, totals={"arrived": 100, "same": 100}, last=1),
        _systemd_start_entry(NODES[0], sys2, process="c"),
        _start_pass_entry(NODES[0], "c", start2),
        _pass_entry(NODES[0], "c", start2, END_MS - 30_000, added={"le_5ms": 200}),
        _pass_entry(NODES[0], "c", start2, END_MS + 30_000, added={"le_5ms": 200}),
        _settle_entry(NODES[0], "c", END_MS - 30_000, totals={"arrived": 200, "same": 200}),
        _settle_entry(NODES[0], "c", END_MS + 30_000, totals={"arrived": 200, "same": 200}),
    ]
    rc_close, out_close, err_close = _run_gate(
        tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=j_close + p2
    )
    assert rc_close == 0 and out_close is not None, err_close
    assert out_close["totals"]["processes"] == 4
    assert out_close["totals"]["passes"] == 900

    # Missing the second systemd start line must fail even though sys1 is
    # within SYSTEMD_START_WINDOW_MS of c's started_ms (1-to-1 matching refuses reuse).
    j_close_no_sys2 = [e for i, e in enumerate(j_close) if i != 10]
    rc_ns2, out_ns2, _ = _run_gate(
        tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=j_close_no_sys2 + p2
    )
    assert rc_ns2 == 2 and out_ns2 is None

    # Adding an intervening crashed systemd start between b and c (still closer
    # than SYSTEMD_START_WINDOW_MS) must fail.
    j_close_crash = j_close + [_systemd_start_entry(NODES[0], stop1 + 1_000)]
    rc_cr, out_cr, _ = _run_gate(
        tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=j_close_crash + p2
    )
    assert rc_cr == 2 and out_cr is None


def test_restart_first_line_150s_after_systemd_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A restart taking 150 s (or even 250 s) from systemd start to first line
    reads clean when invocation ids match, and is refused when ids differ."""
    p2 = _steady_journal(500, 500)[8:]
    pre_stop = START_MS - 4 * MINUTE
    sys_150 = START_MS - 3 * MINUTE - 30_000
    start_150 = sys_150 + 150_000
    j_150s = [
        _pass_entry(NODES[0], "a", START_MS - 10 * MINUTE, pre_stop, added={"le_5ms": 100}, last=1),
        _settle_entry(NODES[0], "a", pre_stop, totals={"arrived": 100, "same": 100}, last=1),
        _systemd_start_entry(NODES[0], sys_150, process="b"),
        _start_pass_entry(NODES[0], "b", start_150, at_ms=start_150),
        _pass_entry(NODES[0], "b", start_150, START_MS - 30_000, added={"le_5ms": 0}),
        _pass_entry(NODES[0], "b", start_150, START_MS + 30_000, added={"le_5ms": 0}),
        _pass_entry(NODES[0], "b", start_150, END_MS - 30_000, added={"le_5ms": 300}),
        _pass_entry(NODES[0], "b", start_150, END_MS + 30_000, added={"le_5ms": 300}),
        _settle_entry(NODES[0], "b", START_MS - 30_000, totals={"arrived": 0}),
        _settle_entry(NODES[0], "b", START_MS + 30_000, totals={"arrived": 0}),
        _settle_entry(NODES[0], "b", END_MS - 30_000, totals={"arrived": 300, "same": 300}),
        _settle_entry(NODES[0], "b", END_MS + 30_000, totals={"arrived": 300, "same": 300}),
    ]
    rc_150, out_150, err_150 = _run_gate(
        tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=j_150s + p2
    )
    assert rc_150 == 0 and out_150 is not None, err_150
    assert out_150["totals"]["passes"] == 800

    # Matching by invocation id accepts warmups beyond 240 s (e.g., 250 s) and
    # refuses mismatched ids even at 1 s.
    start_bound = START_MS - 30_000
    for delta_ms, matched, want in ((250_000, True, 0), (1_000, False, 2)):
        j_bound = [
            _systemd_start_entry(NODES[0], start_bound - delta_ms, process="b" if matched else None),
            _start_pass_entry(NODES[0], "b", start_bound, at_ms=start_bound),
            _pass_entry(NODES[0], "b", start_bound, START_MS + 30_000, added={"le_5ms": 0}),
            _pass_entry(NODES[0], "b", start_bound, END_MS - 30_000, added={"le_5ms": 300}),
            _pass_entry(NODES[0], "b", start_bound, END_MS + 30_000, added={"le_5ms": 300}),
            _settle_entry(NODES[0], "b", START_MS + 30_000, totals={"arrived": 0}),
            _settle_entry(NODES[0], "b", END_MS - 30_000, totals={"arrived": 300, "same": 300}),
            _settle_entry(NODES[0], "b", END_MS + 30_000, totals={"arrived": 300, "same": 300}),
        ]
        rc_b, _, err_b = _run_gate(
            tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=j_bound + p2
        )
        assert rc_b == want, (delta_ms, matched, err_b)


def test_unclean_stop_restart_rule_clears_lookback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """After an unclean stop, restarting the step at the first hour boundary at
    least five minutes after the replacement process's systemd start line puts
    the stopped process's lines before the read's lookback so the restarted step
    reads clean."""
    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    flat = " ".join(step5.split())
    assert (
        "once why it stopped is known, the step starts again at the first hour boundary at "
        "least five minutes after the systemd start line that replaced the stopped process, "
        "the same rule as the timing release's, so the stopped process's lines fall before "
        "the read's five-minute lookback, its hours, count and baselines included. A closing "
        "read that can never complete, because a process ended in the closing tail without a "
        "`last=1` line before writing the comparison close at or after `E + 5 minutes`, is "
        "recovered as a restart within its span is: once why it stopped is known, take the way "
        "back (step 6) and ramp again from weight `1`. When a restart "
        "falls before the bound a `--start` pool requires (`R1 + 5 minutes` at weight `1`; the "
        "handoff's `B1 + 5 minutes` at weights `5`, `50`, and `100`), restart that node once more by "
        "\"Taking a pinned release\"'s leave and restart (the other node serving, the balancer saying "
        "`HEALTHY` of it before and after) at or after the bound, then read the fresh `--start` pool "
        "at the first hour boundary at least five minutes after that start, as for any prescribed "
        "restart. When a node is replaced or added under a new name during a step, once the old "
        "node has drained and is removed, restart a serving node once more by \"Taking a pinned "
        "release\"'s leave and restart (the other node serving, the balancer saying `HEALTHY` of "
        "it before and after) only once the retired node has written its last line, then read the "
        "fresh `--start` pool at the first hour boundary at least five minutes after that start, "
        "with `--nodes` naming only the nodes that serve, as for any prescribed restart. That prescribed restart starts both continuity chains afresh: read the fresh pool "
        "(`--start` at that hour boundary) without `--previous-end`, and read its first "
        "hourly read likewise without `--previous-end` and with the pool's `--restart-journal`. Pass "
        "`--restart-journal \"$HOME/.tr-settle-weight/restart_journal.json\"` and `--release COMMIT` (the 40-hex "
        "release the roll took, read from `fastpath_release` in `infra/fastpath.tf` on the commit "
        "that pinned it) on every `--start` pool read so the script verifies the restart, and at "
        "weights `5`, `50`, and `100` (closing reads included) also pass `--handoff` from "
        "`$HOME/.tr-settle-weight/handoff.txt` (omitted and refused at weights `0` and `1`, since "
        "weight `0` sends the edge no settles) so the restart line is verified to fall at or after "
        "`B1 + 5 minutes` when the weight was surely held."
    ) in flat
    assert "read as if it had been applied at the start of the next hour" not in flat

    # Same stopped process and replacement as unclean_old: old wrote its last
    # totals line at 09:59:30 without last=1, and systemd started new at
    # 09:59:40. Both hours' reads slice this single node journal by [S - 5m, E + 3m].
    old_started = START_MS - 10 * MINUTE
    new_started = START_MS - 20_000
    full_journal = [
        _pass_entry(NODES[0], "old", old_started, START_MS - 30_000, added={"le_5ms": 10}, last=0),
        _settle_entry(NODES[0], "old", START_MS - 30_000, totals={"arrived": 10, "same": 10}, last=0),
        _systemd_start_entry(NODES[0], new_started, process="new"),
        _start_pass_entry(NODES[0], "new", new_started),
        _pass_entry(NODES[0], "new", new_started, START_MS + 30_000, added={"le_5ms": 0}),
        _pass_entry(NODES[0], "new", new_started, END_MS - 30_000, added={"le_5ms": 500}),
        _pass_entry(NODES[0], "new", new_started, END_MS + 30_000, added={"le_5ms": 500}),
        _pass_entry(NODES[0], "new", new_started, HOUR2_END_MS - 30_000, added={"le_5ms": 1000}),
        _pass_entry(NODES[0], "new", new_started, HOUR2_END_MS + 30_000, added={"le_5ms": 1000}),
        _settle_entry(NODES[0], "new", START_MS + 30_000, totals={"arrived": 0}),
        _settle_entry(NODES[0], "new", END_MS - 30_000, totals={"arrived": 500, "same": 500}),
        _settle_entry(NODES[0], "new", END_MS + 30_000, totals={"arrived": 500, "same": 500}),
        _settle_entry(NODES[0], "new", HOUR2_END_MS - 30_000, totals={"arrived": 1000, "same": 1000}),
        _settle_entry(NODES[0], "new", HOUR2_END_MS + 30_000, totals={"arrived": 1000, "same": 1000}),
    ]

    def slice_journal(entries: list[dict[str, Any]], s_ms: int, e_ms: int) -> list[dict[str, Any]]:
        lo_ns = (s_ms - 5 * MINUTE) * 1_000_000
        hi_ns = (e_ms + 3 * MINUTE) * 1_000_000
        return [e for e in entries if lo_ns <= gate.parse_utc_ns(e["timestamp"]) < hi_ns]

    # Starting at the next hour (10:00) keeps old inside [09:55, 11:03) and is refused.
    p2_h1 = _steady_journal(500, 500, start_ms=START_MS, end_ms=END_MS)[8:]
    rc_10, out_10, _ = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=START_ISO,
        end=END_ISO,
        edge_lb=[],
        other_lb=[],
        journal=slice_journal(full_journal, START_MS, END_MS) + p2_h1,
    )
    assert rc_10 == 2 and out_10 is None

    # Starting by the rule at 11:00 (first hour boundary at least five minutes
    # after 09:59:40) puts old before the 10:55 lookback, so both hour and pool
    # reads are clean.
    p2_h2 = _steady_journal(500, 500, start_ms=END_MS, end_ms=HOUR2_END_MS)[8:]
    h2_journal = slice_journal(full_journal, END_MS, HOUR2_END_MS) + p2_h2
    h2_compare = [
        _settle_entry(NODES[0], "new", END_MS - 30_000, totals={"arrived": 500, "same": 500}),
        _settle_entry(NODES[0], "new", HOUR2_END_MS + 5 * MINUTE + 30_000, totals={"arrived": 1000, "same": 1000}),
        _settle_entry(NODES[1], "p2", END_MS - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[1], "p2", HOUR2_END_MS + 5 * MINUTE + 30_000, totals={"arrived": 600, "same": 600}),
    ]
    rc_11_h, out_11_h, err_11_h = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="hour",
        start=HOUR2_ISO,
        end=HOUR2_END_ISO,
        edge_lb=[],
        other_lb=[],
        journal=h2_journal,
        compare=h2_compare,
    )
    assert rc_11_h == 0 and out_11_h is not None, err_11_h
    assert out_11_h["totals"]["processes"] == 2

    rc_11_p, out_11_p, err_11_p = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=HOUR2_ISO,
        end=HOUR2_END_ISO,
        edge_lb=[],
        other_lb=[],
        journal=h2_journal,
    )
    assert rc_11_p == 0 and out_11_p is not None, err_11_p
    assert out_11_p["totals"]["passes"] == 1000

    # Exact five-minute boundary: old stopped at 09:54:50 and systemd replaced
    # it at 09:55:00 (exact 5 minutes before 10:00), so old falls before 09:55
    # and the restart at 10:00 reads clean.
    boundary_journal = [
        _pass_entry(NODES[0], "old", old_started, START_MS - 5 * MINUTE - 10_000, added={"le_5ms": 10}, last=0),
        _settle_entry(NODES[0], "old", START_MS - 5 * MINUTE - 10_000, totals={"arrived": 10, "same": 10}, last=0),
        _systemd_start_entry(NODES[0], START_MS - 5 * MINUTE, process="new"),
        _start_pass_entry(NODES[0], "new", START_MS - 5 * MINUTE + 1_000),
        _pass_entry(NODES[0], "new", START_MS - 5 * MINUTE + 1_000, START_MS - 30_000, added={"le_5ms": 0}),
        _pass_entry(NODES[0], "new", START_MS - 5 * MINUTE + 1_000, START_MS + 30_000, added={"le_5ms": 0}),
        _pass_entry(NODES[0], "new", START_MS - 5 * MINUTE + 1_000, END_MS - 30_000, added={"le_5ms": 500}),
        _pass_entry(NODES[0], "new", START_MS - 5 * MINUTE + 1_000, END_MS + 30_000, added={"le_5ms": 500}),
        _settle_entry(NODES[0], "new", START_MS - 30_000, totals={"arrived": 0}),
        _settle_entry(NODES[0], "new", END_MS + 30_000, totals={"arrived": 500, "same": 500}),
    ]
    rc_ex, out_ex, err_ex = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=START_ISO,
        end=END_ISO,
        restart_journal=[_systemd_start_entry(NODES[0], START_MS - 5 * MINUTE, process="new")],
        edge_lb=[],
        other_lb=[],
        journal=slice_journal(boundary_journal, START_MS, END_MS) + p2_h1,
    )
    assert rc_ex == 0 and out_ex is not None, err_ex


def test_configured_weight_reader_verifies_whole_backend_identity(tmp_path: Path) -> None:
    """The configured-weight reader checks each weighted backend's whole
    resource identity (project, global scope, and backend name) and refuses a
    same-named backend in another project, a regional backend, or any other
    unexpected resource."""
    bash = shutil.which("bash") or "/bin/bash"
    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    blocks = [textwrap.dedent(b) for b in re.findall(r"```bash\n(.*?)```", step5, flags=re.S)]
    weight_block = next(b for b in blocks if "url-maps describe trusted-router-control-map" in b)

    def make_map(c1_link: str, edge_link: str, *, edge_weight: int = 50) -> dict[str, Any]:
        obj = _url_map_json(edge_weight)
        obj["pathMatchers"][0]["pathRules"][0]["routeAction"]["weightedBackendServices"] = [
            {"backendService": c1_link, "weight": 100 - edge_weight},
            {"backendService": edge_link, "weight": edge_weight},
        ]
        return obj

    def run_reader(label: str, obj: dict[str, Any]) -> tuple[subprocess.CompletedProcess[str], Path]:
        sub = tmp_path / f"bid_{label}"
        sub.mkdir()
        sbin = sub / "bin"
        sbin.mkdir()
        payload = json.dumps(obj)
        (sbin / "gcloud").write_text(f"#!/usr/bin/env bash\nprintf '%s\\n' '{payload}'\n", encoding="utf-8")
        (sbin / "gcloud").chmod(0o755)
        (sbin / "python3").symlink_to(sys.executable)
        res = subprocess.run(  # noqa: S603
            [bash, "-c", weight_block],
            cwd=sub,
            env={**os.environ, "HOME": str(sub), "PATH": f"{sbin}:{os.environ['PATH']}"},
            capture_output=True,
            text=True,
            check=False,
        )
        return res, sub / ".tr-settle-weight" / "configured_weight.txt"

    edge_rel = "projects/quill-cloud-proxy/global/backendServices/tr-fastpath-edge-backend"
    c1_rel = "projects/quill-cloud-proxy/global/backendServices/trusted-router-control-terminal-c1-backend"
    edge_www = f"https://www.googleapis.com/compute/v1/{edge_rel}"
    c1_www = f"https://www.googleapis.com/compute/v1/{c1_rel}"
    edge_compute = f"https://compute.googleapis.com/compute/v1/{edge_rel}"
    c1_compute = f"https://compute.googleapis.com/compute/v1/{c1_rel}"

    # Valid whole resource identities in this project (full URL or relative path) pass.
    for label, c1_link, edge_link in (
        ("www_full", c1_www, edge_www),
        ("compute_full", c1_compute, edge_compute),
        ("relative", c1_rel, edge_rel),
    ):
        res_ok, out_ok = run_reader(label, make_map(c1_link, edge_link, edge_weight=50))
        assert res_ok.returncode == 0 and res_ok.stdout == "", (label, res_ok.stderr)
        assert out_ok.read_text(encoding="utf-8").strip() == "50"

    # Same-named backend in another project, in a region, wrong resource type,
    # bare name, wrong API host, or duplicate across forms must all be refused.
    bad_identities: dict[str, tuple[str, str]] = {
        "edge_other_project_full": (
            c1_www,
            "https://www.googleapis.com/compute/v1/projects/other-project/global/backendServices/tr-fastpath-edge-backend",
        ),
        "edge_other_project_rel": (
            c1_rel,
            "projects/other-project/global/backendServices/tr-fastpath-edge-backend",
        ),
        "c1_other_project_full": (
            "https://www.googleapis.com/compute/v1/projects/other-project/global/backendServices/trusted-router-control-terminal-c1-backend",
            edge_www,
        ),
        "edge_regional_full": (
            c1_www,
            "https://www.googleapis.com/compute/v1/projects/quill-cloud-proxy/regions/us-central1/backendServices/tr-fastpath-edge-backend",
        ),
        "edge_regional_rel": (
            c1_rel,
            "projects/quill-cloud-proxy/regions/us-central1/backendServices/tr-fastpath-edge-backend",
        ),
        "c1_regional_full": (
            "https://www.googleapis.com/compute/v1/projects/quill-cloud-proxy/regions/us-central1/backendServices/trusted-router-control-terminal-c1-backend",
            edge_www,
        ),
        "edge_bare_name": (c1_www, "tr-fastpath-edge-backend"),
        "edge_backend_bucket": (
            c1_www,
            "https://www.googleapis.com/compute/v1/projects/quill-cloud-proxy/global/backendBuckets/tr-fastpath-edge-backend",
        ),
        "edge_wrong_host": (c1_www, f"https://example.com/compute/v1/{edge_rel}"),
        "dup_full_and_rel": (edge_www, edge_rel),
    }
    for label, (c1_link, edge_link) in bad_identities.items():
        res_bad, out_bad = run_reader(label, make_map(c1_link, edge_link))
        assert res_bad.returncode != 0 and res_bad.stdout == "" and not out_bad.exists(), label


def test_apply_bounded_pools_reviewer_cases_and_fast_pass_allowances(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Pools are read by apply times A0,A1 and B0,B1 with the 5-minute load
    balancer margin P: both reviewer cases fail as expected, fast passes after
    the next apply do not raise the old weight's allowances, lookbacks start at
    A0 - 5 minutes, and clean restarts inside the propagation margins pass."""
    assert gate.WEIGHT_PROPAGATION_MS == 5 * 60_000

    a0_iso = "2026-12-22T10:20:00Z"
    a1_iso = "2026-12-22T10:20:30Z"
    a_spec = f"{a0_iso},{a1_iso}"
    a0_ms = gate.parse_utc_ms(a0_iso)
    a1_plus_p_ms = gate.parse_utc_ms(a1_iso) + 5 * MINUTE
    a1_plus_p_iso = gate.format_utc_ms(a1_plus_p_ms)
    a_handoff = f"5,{a_spec}"

    b0_iso = "2026-12-22T11:20:00Z"
    b1_iso = "2026-12-22T11:20:30Z"
    b_spec = f"{b0_iso},{b1_iso}"
    b0_ms = gate.parse_utc_ms(b0_iso)
    b1_plus_p_ms = gate.parse_utc_ms(b1_iso) + 5 * MINUTE
    b1_plus_p_iso = gate.format_utc_ms(b1_plus_p_ms)

    hour3_iso = "2026-12-22T13:00:00Z"
    hour3_ms = gate.parse_utc_ms(hour3_iso)
    started = a0_ms - 30 * MINUTE

    def slice_journal(
        entries: list[dict[str, Any]], w_start: int, w_end: int, *, tail_min: int = 3
    ) -> list[dict[str, Any]]:
        lo_ns = (w_start - 5 * MINUTE) * 1_000_000
        hi_ns = (w_end + tail_min * MINUTE) * 1_000_000
        return [e for e in entries if lo_ns <= gate.parse_utc_ns(e["timestamp"]) <= hi_ns]

    # Reviewer case 1: weight 50 applies at 11:20, with one pass over 1 s at
    # 11:40 and another at 12:20. Weight 50's pool sees both and misses; weight
    # 5's closing pool does not absorb 11:40.
    t_1140 = gate.parse_utc_ms("2026-12-22T11:40:00Z")
    t_1220 = gate.parse_utc_ms("2026-12-22T12:20:00Z")
    r1_timeline = [
        _pass_entry(NODES[0], "p1", started, a0_ms - 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "p1", started, a1_plus_p_ms + 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "p1", started, b0_ms - 30_000, added={"le_5ms": 350}),
        _pass_entry(NODES[0], "p1", started, b1_plus_p_ms + 30_000, added={"le_5ms": 350}),
        _pass_entry(NODES[0], "p1", started, t_1140, added={"le_5ms": 350, "gt_1s": 1}),
        _pass_entry(NODES[0], "p1", started, t_1220, added={"le_5ms": 600, "gt_1s": 2}),
        _pass_entry(NODES[0], "p1", started, hour3_ms - 30_000, added={"le_5ms": 848, "gt_1s": 2}),
        _pass_entry(NODES[0], "p1", started, hour3_ms + 30_000, added={"le_5ms": 848, "gt_1s": 2}),
        _settle_entry(NODES[0], "p1", a0_ms - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "p1", a1_plus_p_ms + 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "p1", b0_ms - 30_000, totals={"arrived": 350, "same": 350}),
        _settle_entry(NODES[0], "p1", b1_plus_p_ms + 30_000, totals={"arrived": 350, "same": 350}),
        _settle_entry(NODES[0], "p1", b1_plus_p_ms + 5 * MINUTE + 30_000, totals={"arrived": 350, "same": 350}),
        _settle_entry(NODES[0], "p1", hour3_ms - 30_000, totals={"arrived": 850, "same": 850}),
        _settle_entry(NODES[0], "p1", hour3_ms + 30_000, totals={"arrived": 850, "same": 850}),
        _pass_entry(NODES[1], "p2", started, a0_ms - 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[1], "p2", started, a1_plus_p_ms + 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[1], "p2", started, b0_ms - 30_000, added={"le_5ms": 350}),
        _pass_entry(NODES[1], "p2", started, b1_plus_p_ms + 30_000, added={"le_5ms": 350}),
        _pass_entry(NODES[1], "p2", started, hour3_ms - 30_000, added={"le_5ms": 850}),
        _pass_entry(NODES[1], "p2", started, hour3_ms + 30_000, added={"le_5ms": 850}),
        _settle_entry(NODES[1], "p2", a0_ms - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[1], "p2", a1_plus_p_ms + 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[1], "p2", b0_ms - 30_000, totals={"arrived": 350, "same": 350}),
        _settle_entry(NODES[1], "p2", b1_plus_p_ms + 30_000, totals={"arrived": 350, "same": 350}),
        _settle_entry(NODES[1], "p2", b1_plus_p_ms + 5 * MINUTE + 30_000, totals={"arrived": 350, "same": 350}),
        _settle_entry(NODES[1], "p2", hour3_ms - 30_000, totals={"arrived": 850, "same": 850}),
        _settle_entry(NODES[1], "p2", hour3_ms + 30_000, totals={"arrived": 850, "same": 850}),
    ]
    rc_w5_c, out_w5_c, err_w5_c = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        configured_weight=50,
        closing=True,
        scope="pool",
        applied=a_spec,
        next_applied=b_spec,
        previous_end=a1_plus_p_iso,
        handoff=a_handoff,
        edge_lb=[],
        other_lb=[],
        journal=slice_journal(r1_timeline, a0_ms, b1_plus_p_ms, tail_min=7),
    )
    assert rc_w5_c == 0 and out_w5_c is not None, err_w5_c
    assert out_w5_c["totals"]["over_1s"] == 0
    assert out_w5_c["totals"]["narrow_passes"] == 500
    assert out_w5_c["end"] == b1_plus_p_iso
    assert out_w5_c["narrow_start"] == gate.format_utc_ms(a1_plus_p_ms)
    assert out_w5_c["narrow_end"] == b0_iso

    rc_w50_miss, out_w50_miss, err_w50_miss = _run_gate(
        tmp_path,
        capsys,
        weight=50,
        configured_weight=50,
        scope="pool",
        applied=b_spec,
        end=hour3_iso,
        previous_end=b1_plus_p_iso,
        handoff=f"50,{b_spec}",
        edge_lb=[],
        other_lb=[],
        journal=slice_journal(r1_timeline, b0_ms, hour3_ms),
    )
    assert rc_w50_miss == 1 and out_w50_miss is not None, err_w50_miss
    assert out_w50_miss["gates"]["added"]["state"] == "missed"
    assert out_w50_miss["totals"]["over_1s"] == 2
    assert out_w50_miss["totals"]["narrow_over_1s"] == 2
    assert out_w50_miss["totals"]["narrow_passes"] == 1000

    # Passes over 1 s inside the 5-minute propagation window [B0, B1 + P) count
    # in both pools' overages and in neither pool's narrow count.
    t_1122 = gate.parse_utc_ms("2026-12-22T11:22:00Z")
    overlap_timeline = [
        _pass_entry(NODES[0], "p1", started, a0_ms - 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "p1", started, a1_plus_p_ms + 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "p1", started, b0_ms - 30_000, added={"le_5ms": 349, "gt_1s": 1}),
        _pass_entry(NODES[0], "p1", started, t_1122, added={"le_5ms": 349, "gt_1s": 2}),
        _pass_entry(NODES[0], "p1", started, b1_plus_p_ms + 30_000, added={"le_5ms": 349, "gt_1s": 2}),
        _pass_entry(NODES[0], "p1", started, hour3_ms - 30_000, added={"le_5ms": 848, "gt_1s": 3}),
        _pass_entry(NODES[0], "p1", started, hour3_ms + 30_000, added={"le_5ms": 848, "gt_1s": 3}),
        _settle_entry(NODES[0], "p1", a0_ms - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "p1", a1_plus_p_ms + 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "p1", b0_ms - 30_000, totals={"arrived": 350, "same": 350}),
        _settle_entry(NODES[0], "p1", b1_plus_p_ms + 30_000, totals={"arrived": 351, "same": 351}),
        _settle_entry(NODES[0], "p1", b1_plus_p_ms + 5 * MINUTE + 30_000, totals={"arrived": 351, "same": 351}),
        _settle_entry(NODES[0], "p1", hour3_ms - 30_000, totals={"arrived": 851, "same": 851}),
        _settle_entry(NODES[0], "p1", hour3_ms + 30_000, totals={"arrived": 851, "same": 851}),
        *r1_timeline[15:],
    ]
    rc_ov_w5, out_ov_w5, err_ov_w5 = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        configured_weight=50,
        closing=True,
        scope="pool",
        applied=a_spec,
        next_applied=b_spec,
        previous_end=a1_plus_p_iso,
        handoff=a_handoff,
        edge_lb=[],
        other_lb=[],
        journal=slice_journal(overlap_timeline, a0_ms, b1_plus_p_ms, tail_min=7),
    )
    assert rc_ov_w5 == 5 and out_ov_w5 is not None, err_ov_w5
    assert out_ov_w5["totals"]["over_1s"] == 2
    assert out_ov_w5["totals"]["narrow_over_1s"] == 1
    assert out_ov_w5["totals"]["narrow_passes"] == 500
    assert out_ov_w5["gates"]["added"]["state"] == "not_met"

    rc_ov_w50, out_ov_w50, err_ov_w50 = _run_gate(
        tmp_path,
        capsys,
        weight=50,
        configured_weight=50,
        scope="pool",
        applied=b_spec,
        end=hour3_iso,
        previous_end=b1_plus_p_iso,
        handoff=f"50,{b_spec}",
        edge_lb=[],
        other_lb=[],
        journal=slice_journal(overlap_timeline, b0_ms, hour3_ms),
    )
    assert rc_ov_w50 == 3 and out_ov_w50 is not None, err_ov_w50
    assert out_ov_w50["totals"]["over_1s"] == 2
    assert out_ov_w50["totals"]["narrow_over_1s"] == 1
    assert out_ov_w50["totals"]["narrow_passes"] == 1000
    assert out_ov_w50["gates"]["added"]["state"] == "not_met"

    # Reviewer case 2: after rollback to weight 0, applying weight 1 at 11:20
    # covers passes between the apply and noon; two passes over 1 s before noon
    # fail the weight 1 pool at noon and at 13:00.
    t_1135 = gate.parse_utc_ms("2026-12-22T11:35:00Z")
    t_1145 = gate.parse_utc_ms("2026-12-22T11:45:00Z")
    w1_after_w0 = [
        _pass_entry(NODES[0], "p1", started, b0_ms - 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "p1", started, b1_plus_p_ms + 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "p1", started, t_1135, added={"le_5ms": 150, "gt_1s": 1}),
        _pass_entry(NODES[0], "p1", started, t_1145, added={"le_5ms": 198, "gt_1s": 2}),
        _pass_entry(NODES[0], "p1", started, HOUR2_END_MS - 30_000, added={"le_5ms": 198, "gt_1s": 2}),
        _pass_entry(NODES[0], "p1", started, HOUR2_END_MS + 30_000, added={"le_5ms": 198, "gt_1s": 2}),
        _pass_entry(NODES[0], "p1", started, hour3_ms - 30_000, added={"le_5ms": 300, "gt_1s": 2}),
        _pass_entry(NODES[0], "p1", started, hour3_ms + 30_000, added={"le_5ms": 300, "gt_1s": 2}),
        _settle_entry(NODES[0], "p1", b0_ms - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "p1", b1_plus_p_ms + 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "p1", HOUR2_END_MS - 30_000, totals={"arrived": 200, "same": 200}),
        _settle_entry(NODES[0], "p1", HOUR2_END_MS + 30_000, totals={"arrived": 200, "same": 200}),
        _settle_entry(NODES[0], "p1", hour3_ms - 30_000, totals={"arrived": 302, "same": 302}),
        _settle_entry(NODES[0], "p1", hour3_ms + 30_000, totals={"arrived": 302, "same": 302}),
        _pass_entry(NODES[1], "p2", started, b0_ms - 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[1], "p2", started, b1_plus_p_ms + 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[1], "p2", started, HOUR2_END_MS - 30_000, added={"le_5ms": 150}),
        _pass_entry(NODES[1], "p2", started, HOUR2_END_MS + 30_000, added={"le_5ms": 150}),
        _pass_entry(NODES[1], "p2", started, hour3_ms - 30_000, added={"le_5ms": 200}),
        _pass_entry(NODES[1], "p2", started, hour3_ms + 30_000, added={"le_5ms": 200}),
        _settle_entry(NODES[1], "p2", b0_ms - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[1], "p2", b1_plus_p_ms + 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[1], "p2", HOUR2_END_MS - 30_000, totals={"arrived": 150, "same": 150}),
        _settle_entry(NODES[1], "p2", HOUR2_END_MS + 30_000, totals={"arrived": 150, "same": 150}),
        _settle_entry(NODES[1], "p2", hour3_ms - 30_000, totals={"arrived": 200, "same": 200}),
        _settle_entry(NODES[1], "p2", hour3_ms + 30_000, totals={"arrived": 200, "same": 200}),
    ]
    for read_end_iso, read_end_ms in ((HOUR2_END_ISO, HOUR2_END_MS), (hour3_iso, hour3_ms)):
        rc_w1, out_w1, err_w1 = _run_gate(
            tmp_path,
            capsys,
            weight=1,
            configured_weight=1,
            scope="pool",
            applied=b_spec,
            end=read_end_iso,
            edge_lb=[],
            other_lb=[],
            journal=slice_journal(w1_after_w0, b0_ms, read_end_ms),
        )
        assert rc_w1 == 1 and out_w1 is not None, (read_end_iso, err_w1)
        assert out_w1["gates"]["added"]["state"] == "missed"
        assert out_w1["totals"]["over_1s"] == 2
        assert out_w1["totals"]["narrow_over_1s"] == 2

    # Omitting the 11:00 LB file fails because the LB files must cover A0 = 11:20.
    rc_no_h11, out_no_h11, err_no_h11 = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        configured_weight=1,
        scope="pool",
        applied=b_spec,
        end=hour3_iso,
        edge_lb={HOUR2_END_ISO: []},
        other_lb={HOUR2_END_ISO: []},
        journal=slice_journal(w1_after_w0, b0_ms, hour3_ms),
    )
    assert rc_no_h11 == 2 and out_no_h11 is None and "do not cover overage span" in err_no_h11

    # Fast passes after the next apply no longer raise the old weight's
    # proportional allowances: 500 narrow passes at weight 5 with 2 adding
    # 300 ms (allowance 1), followed by 500 fast passes at 11:40 at weight 50,
    # still misses on weight 5's closing read.
    fast_after_b = [
        _pass_entry(NODES[0], "p1", started, a0_ms - 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "p1", started, a1_plus_p_ms + 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "p1", started, b0_ms - 30_000, added={"le_5ms": 348, "le_1s": 2}),
        _pass_entry(NODES[0], "p1", started, b1_plus_p_ms + 30_000, added={"le_5ms": 348, "le_1s": 2}),
        _pass_entry(NODES[0], "p1", started, t_1140, added={"le_5ms": 848, "le_1s": 2}),
        _settle_entry(NODES[0], "p1", a0_ms - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "p1", b1_plus_p_ms + 30_000, totals={"arrived": 350, "same": 350}),
        _settle_entry(NODES[0], "p1", b1_plus_p_ms + 5 * MINUTE + 30_000, totals={"arrived": 350, "same": 350}),
        *r1_timeline[15:19],
        *r1_timeline[21:26],
    ]
    rc_no_inflate, out_no_inflate, err_no_inflate = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        configured_weight=50,
        closing=True,
        scope="pool",
        applied=a_spec,
        next_applied=b_spec,
        previous_end=a1_plus_p_iso,
        handoff=a_handoff,
        edge_lb=[],
        other_lb=[],
        journal=slice_journal(fast_after_b, a0_ms, b1_plus_p_ms, tail_min=7),
    )
    assert rc_no_inflate == 1 and out_no_inflate is not None, err_no_inflate
    assert out_no_inflate["totals"]["narrow_passes"] == 500
    assert out_no_inflate["totals"]["passes"] == 500
    assert out_no_inflate["gates"]["added"]["over_250ms_max"] == 1
    assert out_no_inflate["gates"]["added"]["over_250ms_miss_max"] == 1
    assert out_no_inflate["gates"]["added"]["state"] == "missed"

    # A single fast pass inside [B0, B1 + P) (at 11:22) also does not raise
    # weight 5's narrow pass count or conservative allowance from 1 to 2.
    fast_in_margin = [
        _pass_entry(NODES[0], "p1", started, a0_ms - 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "p1", started, a1_plus_p_ms + 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "p1", started, b0_ms - 30_000, added={"le_5ms": 597, "le_1s": 2}),
        _pass_entry(NODES[0], "p1", started, t_1122, added={"le_5ms": 598, "le_1s": 2}),
        _pass_entry(NODES[0], "p1", started, b1_plus_p_ms + 30_000, added={"le_5ms": 598, "le_1s": 2}),
        _settle_entry(NODES[0], "p1", a0_ms - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "p1", b1_plus_p_ms + 30_000, totals={"arrived": 600, "same": 600}),
        _settle_entry(NODES[0], "p1", b1_plus_p_ms + 5 * MINUTE + 30_000, totals={"arrived": 600, "same": 600}),
        _pass_entry(NODES[1], "p2", started, a0_ms - 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[1], "p2", started, a1_plus_p_ms + 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[1], "p2", started, b0_ms - 30_000, added={"le_5ms": 600}),
        _pass_entry(NODES[1], "p2", started, b1_plus_p_ms + 30_000, added={"le_5ms": 600}),
        _settle_entry(NODES[1], "p2", a0_ms - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[1], "p2", b1_plus_p_ms + 30_000, totals={"arrived": 600, "same": 600}),
        _settle_entry(NODES[1], "p2", b1_plus_p_ms + 5 * MINUTE + 30_000, totals={"arrived": 600, "same": 600}),
    ]
    rc_margin, out_margin, err_margin = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        configured_weight=50,
        closing=True,
        scope="pool",
        applied=a_spec,
        next_applied=b_spec,
        previous_end=a1_plus_p_iso,
        handoff=a_handoff,
        edge_lb=[],
        other_lb=[],
        journal=fast_in_margin,
    )
    assert rc_margin == 5 and out_margin is not None, err_margin
    assert out_margin["totals"]["narrow_passes"] == 999
    assert out_margin["totals"]["passes"] == 1000
    assert out_margin["gates"]["added"]["over_250ms_max"] == 1
    assert out_margin["gates"]["added"]["state"] == "not_met"

    # Journal lookback starts at A0 - 5 minutes: entry at A0 - 5m is accepted,
    # and 1 ns earlier is refused.
    base_j = _steady_journal(
        250,
        250,
        start_ms=a0_ms,
        end_ms=b1_plus_p_ms,
        narrow_start_ms=a1_plus_p_ms,
        narrow_end_ms=b0_ms,
        compare_close=True,
    )
    at_lookback = list(base_j)
    at_lookback[0] = {**at_lookback[0], "timestamp": "2026-12-22T10:15:00Z"}
    rc_lb_ok, _, err_lb_ok = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        configured_weight=50,
        closing=True,
        scope="pool",
        applied=a_spec,
        next_applied=b_spec,
        previous_end=a1_plus_p_iso,
        handoff=a_handoff,
        edge_lb=[],
        other_lb=[],
        journal=at_lookback,
    )
    assert rc_lb_ok == 0, err_lb_ok

    before_lookback = list(base_j)
    before_lookback[0] = {**before_lookback[0], "timestamp": "2026-12-22T10:14:59.999999999Z"}
    rc_lb_bad, out_lb_bad, _ = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        configured_weight=50,
        closing=True,
        scope="pool",
        applied=a_spec,
        next_applied=b_spec,
        previous_end=a1_plus_p_iso,
        handoff=a_handoff,
        edge_lb=[],
        other_lb=[],
        journal=before_lookback,
    )
    assert rc_lb_bad == 2 and out_lb_bad is None

    # Process restarts inside [A0, A1 + P) and [B0, B1 + P) refuse a pool read
    # (exit 2) because every restart at or after S starts the step again.
    t_early_stop = a0_ms + 2 * MINUTE
    t_early_start = t_early_stop + 10_000
    t_late_stop = b0_ms + 2 * MINUTE
    t_late_start = t_late_stop + 10_000
    margin_restarts = [
        _pass_entry(NODES[0], "p_early", started, a0_ms - 30_000, added={"le_5ms": 50}),
        _pass_entry(NODES[0], "p_early", started, t_early_stop, added={"le_5ms": 55}, last=1),
        _settle_entry(NODES[0], "p_early", a0_ms - 30_000, totals={"arrived": 50, "same": 50}),
        _settle_entry(NODES[0], "p_early", t_early_stop, totals={"arrived": 55, "same": 55}, last=1),
        _systemd_start_entry(NODES[0], t_early_start, process="p_mid"),
        _start_pass_entry(NODES[0], "p_mid", t_early_start),
        _pass_entry(NODES[0], "p_mid", t_early_start, a1_plus_p_ms + 30_000, added={"le_5ms": 10}),
        _pass_entry(NODES[0], "p_mid", t_early_start, b0_ms - 30_000, added={"le_5ms": 260}),
        _pass_entry(NODES[0], "p_mid", t_early_start, t_late_stop, added={"le_5ms": 265}, last=1),
        _settle_entry(NODES[0], "p_mid", a1_plus_p_ms + 30_000, totals={"arrived": 10, "same": 10}),
        _settle_entry(NODES[0], "p_mid", t_late_stop, totals={"arrived": 265, "same": 265}, last=1),
        _systemd_start_entry(NODES[0], t_late_start, process="p_late"),
        _start_pass_entry(NODES[0], "p_late", t_late_start),
        _pass_entry(NODES[0], "p_late", t_late_start, b1_plus_p_ms + 30_000, added={"le_5ms": 5}),
        _settle_entry(NODES[0], "p_late", b1_plus_p_ms + 30_000, totals={"arrived": 5, "same": 5}),
        _settle_entry(NODES[0], "p_late", b1_plus_p_ms + 5 * MINUTE + 30_000, totals={"arrived": 5, "same": 5}),
        *base_j[8:16],
        base_j[-1],
    ]
    rc_mr, out_mr, err_mr = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        configured_weight=50,
        closing=True,
        scope="pool",
        applied=a_spec,
        next_applied=b_spec,
        previous_end=a1_plus_p_iso,
        handoff=a_handoff,
        edge_lb=[],
        other_lb=[],
        journal=margin_restarts,
    )
    assert rc_mr == 2 and out_mr is None, err_mr
    assert NODES[0] in err_mr and ("p_mid" in err_mr or "p_late" in err_mr)


def test_apply_window_boundaries_one_ms_either_side_and_out_of_order_refusals(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Each of the four apply-window boundaries A0, A1 + P, B0, and B1 + P is
    tested one millisecond either side, and out-of-order times or invalid flag
    combinations are refused with exit 2."""
    a0_iso = "2026-12-22T10:20:00Z"
    a1_iso = "2026-12-22T10:20:30Z"
    a_spec = f"{a0_iso},{a1_iso}"
    a0_ms = gate.parse_utc_ms(a0_iso)
    a1_ms = gate.parse_utc_ms(a1_iso)
    a1_p_ms = a1_ms + 5 * MINUTE
    a1_p_iso = gate.format_utc_ms(a1_p_ms)
    a_handoff = f"5,{a_spec}"

    b0_iso = "2026-12-22T11:20:00Z"
    b1_iso = "2026-12-22T11:20:30Z"
    b_spec = f"{b0_iso},{b1_iso}"
    b0_ms = gate.parse_utc_ms(b0_iso)
    b1_ms = gate.parse_utc_ms(b1_iso)
    b1_p_ms = b1_ms + 5 * MINUTE

    started = a0_ms - 30 * MINUTE
    p2_close = _steady_journal(
        0, 500, start_ms=a0_ms, end_ms=b1_p_ms, narrow_start_ms=a1_p_ms, narrow_end_ms=b0_ms
    )[8:] + [_settle_entry(NODES[1], "p2", b1_p_ms + 5 * MINUTE + 30_000, totals={"arrived": 600, "same": 600})]

    # 1. A0 boundary (wide start, strictly < A0 baseline):
    # A pass over 1 s in a snapshot at A0 - 1 ms is excluded from wide;
    # at A0 and A0 + 1 ms it is included in wide (and excluded from narrow).
    for offset_ms, want_wide_1s in ((-1, 0), (0, 1), (1, 1)):
        p1 = [
            _pass_entry(NODES[0], "p1", started, a0_ms - 10_000, added={"le_5ms": 100}),
            *(
                [_pass_entry(NODES[0], "p1", started, a0_ms - 1, added={"le_5ms": 100})]
                if offset_ms >= 0
                else []
            ),
            _pass_entry(NODES[0], "p1", started, a0_ms + offset_ms, added={"le_5ms": 100, "gt_1s": 1}),
            _pass_entry(NODES[0], "p1", started, a1_p_ms, added={"le_5ms": 100, "gt_1s": 1}),
            _pass_entry(NODES[0], "p1", started, b0_ms - 1, added={"le_5ms": 100, "gt_1s": 1}),
            _pass_entry(NODES[0], "p1", started, b1_p_ms, added={"le_5ms": 100, "gt_1s": 1}),
            _settle_entry(NODES[0], "p1", a0_ms - 10_000, totals={"arrived": 100, "same": 100}),
            _settle_entry(NODES[0], "p1", b1_p_ms, totals={"arrived": 101, "same": 101}),
            _settle_entry(NODES[0], "p1", b1_p_ms + 5 * MINUTE + 30_000, totals={"arrived": 101, "same": 101}),
        ]
        rc, out, err = _run_gate(
            tmp_path,
            capsys,
            weight=5,
            configured_weight=50,
            closing=True,
            scope="pool",
            applied=a_spec,
            next_applied=b_spec,
            previous_end=a1_p_iso,
            handoff=a_handoff,
            edge_lb=[],
            other_lb=[],
            journal=p1 + p2_close,
        )
        assert rc == 0 and out is not None, (offset_ms, err)
        assert out["totals"]["over_1s"] == want_wide_1s, offset_ms
        assert out["totals"]["narrow_over_1s"] == 0, offset_ms

    # LB completion time at A0 - 1 ms vs A0 vs A0 + 1 ms.
    for offset_ms, want_rc in ((-1, 0), (0, 4), (1, 4)):
        lb_ts = _ms_to_iso(a0_ms + offset_ms - 100)
        rc_lb, _, err_lb = _run_gate(
            tmp_path,
            capsys,
            weight=5,
            configured_weight=50,
            closing=True,
            scope="pool",
            applied=a_spec,
            next_applied=b_spec,
            previous_end=a1_p_iso,
            handoff=a_handoff,
            edge_lb={START_ISO: [_lb(502, "0.100s", timestamp=lb_ts)], HOUR2_ISO: []},
            other_lb={START_ISO: [], HOUR2_ISO: []},
            journal=_steady_journal(
                250, 250, start_ms=a0_ms, end_ms=b1_p_ms, narrow_start_ms=a1_p_ms, narrow_end_ms=b0_ms, compare_close=True
            ),
        )
        assert rc_lb == want_rc, (offset_ms, err_lb)

    # 2. A1 + P boundary (narrow start, >= A1 + P baseline):
    # A pass counted at A1 + P - 1 ms or A1 + P is excluded from narrow;
    # a pass counted at A1 + P + 1 ms (after clean baseline at A1 + P) is in narrow.
    for offset_ms, want_narrow_1s in ((-1, 0), (0, 0), (1, 1)):
        p1 = [
            _pass_entry(NODES[0], "p1", started, a0_ms - 1, added={"le_5ms": 100}),
            *(
                [_pass_entry(NODES[0], "p1", started, a1_p_ms, added={"le_5ms": 100})]
                if offset_ms == 1
                else []
            ),
            _pass_entry(NODES[0], "p1", started, a1_p_ms + offset_ms, added={"le_5ms": 100, "gt_1s": 1}),
            *(
                [_pass_entry(NODES[0], "p1", started, a1_p_ms, added={"le_5ms": 100, "gt_1s": 1})]
                if offset_ms == -1
                else []
            ),
            _pass_entry(NODES[0], "p1", started, b0_ms - 1, added={"le_5ms": 100, "gt_1s": 1}),
            _pass_entry(NODES[0], "p1", started, b1_p_ms, added={"le_5ms": 100, "gt_1s": 1}),
            _settle_entry(NODES[0], "p1", a0_ms - 1, totals={"arrived": 100, "same": 100}),
            _settle_entry(NODES[0], "p1", b1_p_ms, totals={"arrived": 101, "same": 101}),
            _settle_entry(NODES[0], "p1", b1_p_ms + 5 * MINUTE + 30_000, totals={"arrived": 101, "same": 101}),
        ]
        rc, out, err = _run_gate(
            tmp_path,
            capsys,
            weight=5,
            configured_weight=50,
            closing=True,
            scope="pool",
            applied=a_spec,
            next_applied=b_spec,
            previous_end=a1_p_iso,
            handoff=a_handoff,
            edge_lb=[],
            other_lb=[],
            journal=p1 + p2_close,
        )
        assert rc == 0 and out is not None, (offset_ms, err)
        assert out["totals"]["over_1s"] == 1, offset_ms
        assert out["totals"]["narrow_over_1s"] == want_narrow_1s, offset_ms

    # Process starting at A1 + P - 1 ms, A1 + P, or A1 + P + 1 ms is after A0
    # and therefore refuses the closing pool read (exit 2).
    for offset_ms in (-1, 0, 1):
        new_start = a1_p_ms + offset_ms
        p1_restart = [
            _pass_entry(NODES[0], "p_old", started, a0_ms - 1, added={"le_5ms": 100}),
            _pass_entry(NODES[0], "p_old", started, new_start - 10_000, added={"le_5ms": 100}, last=1),
            _settle_entry(NODES[0], "p_old", a0_ms - 1, totals={"arrived": 100, "same": 100}),
            _settle_entry(NODES[0], "p_old", new_start - 10_000, totals={"arrived": 100, "same": 100}, last=1),
            _systemd_start_entry(NODES[0], new_start),
            _start_pass_entry(NODES[0], "p_new", new_start),
            _pass_entry(NODES[0], "p_new", new_start, new_start + 10_000, added={"gt_1s": 1}),
            _pass_entry(NODES[0], "p_new", new_start, b0_ms - 1, added={"gt_1s": 1}),
            _pass_entry(NODES[0], "p_new", new_start, b1_p_ms, added={"gt_1s": 1}),
            _settle_entry(NODES[0], "p_new", b1_p_ms, totals={"arrived": 1, "same": 1}),
            _settle_entry(NODES[0], "p_new", b1_p_ms + 5 * MINUTE + 30_000, totals={"arrived": 1, "same": 1}),
        ]
        rc_r, out_r, err_r = _run_gate(
            tmp_path,
            capsys,
            weight=5,
            configured_weight=50,
            closing=True,
            scope="pool",
            applied=a_spec,
            next_applied=b_spec,
            previous_end=a1_p_iso,
            handoff=a_handoff,
            edge_lb=[],
            other_lb=[],
            journal=p1_restart + p2_close,
        )
        assert rc_r == 2 and out_r is None, (offset_ms, err_r)
        assert NODES[0] in err_r and "p_new" in err_r and str(new_start) in err_r, (offset_ms, err_r)

    # 3. B0 boundary (narrow end, strictly < B0 close):
    # A pass counted at B0 - 1 ms is in narrow; at B0 and B0 + 1 ms it is
    # excluded from narrow and still included in wide.
    for offset_ms, want_narrow_1s in ((-1, 1), (0, 0), (1, 0)):
        p1 = [
            _pass_entry(NODES[0], "p1", started, a0_ms - 1, added={"le_5ms": 100}),
            _pass_entry(NODES[0], "p1", started, a1_p_ms, added={"le_5ms": 100}),
            *(
                [_pass_entry(NODES[0], "p1", started, b0_ms - 1, added={"le_5ms": 100})]
                if offset_ms >= 0
                else []
            ),
            _pass_entry(NODES[0], "p1", started, b0_ms + offset_ms, added={"le_5ms": 100, "gt_1s": 1}),
            _pass_entry(NODES[0], "p1", started, b1_p_ms, added={"le_5ms": 100, "gt_1s": 1}),
            _settle_entry(NODES[0], "p1", a0_ms - 1, totals={"arrived": 100, "same": 100}),
            _settle_entry(NODES[0], "p1", b1_p_ms, totals={"arrived": 101, "same": 101}),
            _settle_entry(NODES[0], "p1", b1_p_ms + 5 * MINUTE + 30_000, totals={"arrived": 101, "same": 101}),
        ]
        rc, out, err = _run_gate(
            tmp_path,
            capsys,
            weight=5,
            configured_weight=50,
            closing=True,
            scope="pool",
            applied=a_spec,
            next_applied=b_spec,
            previous_end=a1_p_iso,
            handoff=a_handoff,
            edge_lb=[],
            other_lb=[],
            journal=p1 + p2_close,
        )
        assert rc == 0 and out is not None, (offset_ms, err)
        assert out["totals"]["over_1s"] == 1, offset_ms
        assert out["totals"]["narrow_over_1s"] == want_narrow_1s, offset_ms

    # 4. B1 + P boundary (wide end, >= B1 + P close):
    # A pass counted at B1 + P - 1 ms or B1 + P (after clean snapshot at
    # B1 + P - 1 ms) is in wide; at B1 + P + 1 ms (after clean close at B1 + P)
    # it is excluded from wide.
    for offset_ms, want_wide_1s in ((-1, 1), (0, 1), (1, 0)):
        p1 = [
            _pass_entry(NODES[0], "p1", started, a0_ms - 1, added={"le_5ms": 100}),
            _pass_entry(NODES[0], "p1", started, a1_p_ms, added={"le_5ms": 100}),
            _pass_entry(NODES[0], "p1", started, b0_ms - 1, added={"le_5ms": 100}),
            *(
                [_pass_entry(NODES[0], "p1", started, b1_p_ms - 1, added={"le_5ms": 100})]
                if offset_ms == 0
                else []
            ),
            *(
                [_pass_entry(NODES[0], "p1", started, b1_p_ms, added={"le_5ms": 100})]
                if offset_ms == 1
                else []
            ),
            _pass_entry(NODES[0], "p1", started, b1_p_ms + offset_ms, added={"le_5ms": 100, "gt_1s": 1}),
            *(
                [_pass_entry(NODES[0], "p1", started, b1_p_ms, added={"le_5ms": 100, "gt_1s": 1})]
                if offset_ms == -1
                else []
            ),
            _settle_entry(NODES[0], "p1", a0_ms - 1, totals={"arrived": 100, "same": 100}),
            _settle_entry(NODES[0], "p1", b1_p_ms + max(offset_ms, 0), totals={"arrived": 101, "same": 101}),
            _settle_entry(NODES[0], "p1", b1_p_ms + 5 * MINUTE + 30_000, totals={"arrived": 101, "same": 101}),
        ]
        rc, out, err = _run_gate(
            tmp_path,
            capsys,
            weight=5,
            configured_weight=50,
            closing=True,
            scope="pool",
            applied=a_spec,
            next_applied=b_spec,
            previous_end=a1_p_iso,
            handoff=a_handoff,
            edge_lb=[],
            other_lb=[],
            journal=p1 + p2_close,
        )
        assert rc == 0 and out is not None, (offset_ms, err)
        assert out["totals"]["over_1s"] == want_wide_1s, offset_ms
        assert out["totals"]["narrow_over_1s"] == 0, offset_ms

    # LB completion time at B1 + P - 1 ms vs B1 + P vs B1 + P + 1 ms.
    for offset_ms, want_rc in ((-1, 4), (0, 0), (1, 0)):
        lb_ts = _ms_to_iso(b1_p_ms + offset_ms - 100)
        rc_lb, _, err_lb = _run_gate(
            tmp_path,
            capsys,
            weight=5,
            configured_weight=50,
            closing=True,
            scope="pool",
            applied=a_spec,
            next_applied=b_spec,
            previous_end=a1_p_iso,
            handoff=a_handoff,
            edge_lb={START_ISO: [], HOUR2_ISO: [_lb(502, "0.100s", timestamp=lb_ts)]},
            other_lb={START_ISO: [], HOUR2_ISO: []},
            journal=_steady_journal(
                250, 250, start_ms=a0_ms, end_ms=b1_p_ms, narrow_start_ms=a1_p_ms, narrow_end_ms=b0_ms, compare_close=True
            ),
        )
        assert rc_lb == want_rc, (offset_ms, err_lb)

    # LB file boundary when B1 + P lands on exact 12:00:00.000Z vs 12:00:00.001Z.
    b_exact_noon = "2026-12-22T11:54:00Z,2026-12-22T11:55:00Z"
    b_past_noon = "2026-12-22T11:54:00Z,2026-12-22T11:55:00.001Z"
    rc_en, out_en, err_en = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        configured_weight=50,
        closing=True,
        scope="pool",
        applied=a_spec,
        next_applied=b_exact_noon,
        previous_end=a1_p_iso,
        handoff=a_handoff,
        edge_lb={START_ISO: [], HOUR2_ISO: []},
        other_lb={START_ISO: [], HOUR2_ISO: []},
    )
    assert rc_en == 0 and out_en is not None, err_en

    rc_pn_miss, out_pn_miss, _ = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        configured_weight=50,
        closing=True,
        scope="pool",
        applied=a_spec,
        next_applied=b_past_noon,
        previous_end=a1_p_iso,
        handoff=a_handoff,
        edge_lb={START_ISO: [], HOUR2_ISO: []},
        other_lb={START_ISO: [], HOUR2_ISO: []},
    )
    assert rc_pn_miss == 2 and out_pn_miss is None

    rc_pn_ok, out_pn_ok, err_pn_ok = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        configured_weight=50,
        closing=True,
        scope="pool",
        applied=a_spec,
        next_applied=b_past_noon,
        previous_end=a1_p_iso,
        handoff=a_handoff,
        edge_lb={START_ISO: [], HOUR2_ISO: [], HOUR2_END_ISO: []},
        other_lb={START_ISO: [], HOUR2_ISO: [], HOUR2_END_ISO: []},
    )
    assert rc_pn_ok == 0 and out_pn_ok is not None, err_pn_ok

    # 5. Out-of-order times and invalid flag combinations all refuse with exit 2.
    bad_calls: list[tuple[str, dict[str, Any]]] = [
        ("a1_before_a0", {"weight": 5, "scope": "pool", "applied": f"{a0_iso},{_ms_to_iso(a0_ms - 1)}", "end": HOUR2_END_ISO}),
        ("b1_before_b0", {"weight": 5, "configured_weight": 50, "closing": True, "scope": "pool", "applied": a_spec, "next_applied": f"{b0_iso},{_ms_to_iso(b0_ms - 1)}"}),
        ("end_before_a0", {"weight": 5, "scope": "pool", "applied": a_spec, "end": _ms_to_iso(a0_ms - 1)}),
        ("end_eq_a0", {"weight": 5, "scope": "pool", "applied": a_spec, "end": a0_iso}),
        ("end_before_a1", {"weight": 5, "scope": "pool", "applied": a_spec, "end": _ms_to_iso(a1_ms - 1)}),
        ("end_eq_a1", {"weight": 5, "scope": "pool", "applied": a_spec, "end": a1_iso}),
        ("end_before_a1_plus_p", {"weight": 5, "scope": "pool", "applied": a_spec, "end": _ms_to_iso(a1_p_ms - 1)}),
        ("end_eq_a1_plus_p", {"weight": 5, "scope": "pool", "applied": a_spec, "end": _ms_to_iso(a1_p_ms)}),
        ("b0_before_a0", {"weight": 5, "configured_weight": 50, "closing": True, "scope": "pool", "applied": a_spec, "next_applied": f"{_ms_to_iso(a0_ms - 1)},{a0_iso}"}),
        ("b0_before_a1", {"weight": 5, "configured_weight": 50, "closing": True, "scope": "pool", "applied": a_spec, "next_applied": f"{_ms_to_iso(a1_ms - 1)},{a1_iso}"}),
        ("b0_eq_a1", {"weight": 5, "configured_weight": 50, "closing": True, "scope": "pool", "applied": a_spec, "next_applied": f"{a1_iso},{a1_iso}"}),
        ("b0_before_a1_plus_p", {"weight": 5, "configured_weight": 50, "closing": True, "scope": "pool", "applied": a_spec, "next_applied": f"{_ms_to_iso(a1_p_ms - 1)},{_ms_to_iso(a1_p_ms)}"}),
        ("b0_eq_a1_plus_p", {"weight": 5, "configured_weight": 50, "closing": True, "scope": "pool", "applied": a_spec, "next_applied": f"{_ms_to_iso(a1_p_ms)},{_ms_to_iso(a1_p_ms)}"}),
        ("restart_closing_b0_before_start", {"weight": 5, "configured_weight": 50, "closing": True, "scope": "pool", "start": START_ISO, "next_applied": f"{_ms_to_iso(START_MS - 1)},{START_ISO}"}),
        ("restart_closing_b0_eq_start", {"weight": 5, "configured_weight": 50, "closing": True, "scope": "pool", "start": START_ISO, "next_applied": f"{START_ISO},{START_ISO}"}),
        ("applied_on_hour", {"weight": 5, "scope": "hour", "applied": a_spec, "start": START_ISO, "end": END_ISO}),
        ("next_applied_on_hour", {"weight": 5, "scope": "hour", "start": START_ISO, "end": END_ISO, "next_applied": b_spec}),
        ("next_applied_without_closing", {"weight": 5, "scope": "pool", "applied": a_spec, "end": HOUR2_END_ISO, "next_applied": b_spec}),
        ("closing_without_next_applied", {"weight": 5, "configured_weight": 50, "closing": True, "scope": "pool", "applied": a_spec, "end": None}),
        ("closing_with_end", {"weight": 5, "configured_weight": 50, "closing": True, "scope": "pool", "applied": a_spec, "next_applied": b_spec, "end": HOUR2_END_ISO}),
        ("both_start_and_applied", {"weight": 5, "scope": "pool", "start": START_ISO, "applied": a_spec, "end": HOUR2_END_ISO}),
        ("neither_start_nor_applied", {"weight": 5, "scope": "pool", "start": None, "end": HOUR2_END_ISO}),
        ("applied_at_weight_0", {"weight": 0, "scope": "pool", "applied": a_spec, "end": HOUR2_END_ISO}),
        ("malformed_applied_single", {"weight": 5, "scope": "pool", "applied": a0_iso, "end": HOUR2_END_ISO}),
        ("malformed_applied_three", {"weight": 5, "scope": "pool", "applied": f"{a0_iso},{a1_iso},{a1_iso}", "end": HOUR2_END_ISO}),
        ("malformed_applied_space", {"weight": 5, "scope": "pool", "applied": f"{a0_iso}, {a1_iso}", "end": HOUR2_END_ISO}),
        ("mismatched_lb_grids", {"weight": 5, "scope": "pool", "applied": a_spec, "end": HOUR2_END_ISO, "previous_end": a1_p_iso, "handoff": a_handoff, "edge_lb": {START_ISO: [], HOUR2_ISO: []}, "other_lb": {"2026-12-22T10:15:00Z": [], "2026-12-22T11:15:00Z": []}}),
        ("extra_lb_hour_outside_span", {"weight": 5, "scope": "pool", "applied": a_spec, "end": END_ISO, "previous_end": a1_p_iso, "handoff": a_handoff, "edge_lb": {START_ISO: [], HOUR2_ISO: []}, "other_lb": {START_ISO: [], HOUR2_ISO: []}}),
    ]
    for label, kwargs in bad_calls:
        rc_b, out_b, _ = _run_gate(tmp_path, capsys, **kwargs)
        assert rc_b == 2 and out_b is None, label


def test_undecided_closing_read_exits_5_and_ordinary_pool_exits_3(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An undecided closing read (neither met nor missed) exits 5 at once,
    held for a person to decide, while the same undecided read as an ordinary
    pool read before 72 hours exits 3."""
    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    flat = " ".join(step5.split())
    assert (
        "when `count` or `added` is still not met `72` hours after the step's start, it exits `5` "
        "and stays held at its weight for a person to decide rather than failing. A closing pool "
        "read has a fixed end, so if it is neither met nor missed it exits `5` at once, held for "
        "a person to decide."
    ) in flat

    a0_iso = "2026-12-22T10:20:00Z"
    a1_iso = "2026-12-22T10:20:30Z"
    a_spec = f"{a0_iso},{a1_iso}"
    a0_ms = gate.parse_utc_ms(a0_iso)
    a1_p_ms = gate.parse_utc_ms(a1_iso) + 5 * MINUTE
    a1_p_iso = gate.format_utc_ms(a1_p_ms)
    b0_iso = "2026-12-22T11:20:00Z"
    b1_iso = "2026-12-22T11:20:30Z"
    b_spec = f"{b0_iso},{b1_iso}"
    b0_ms = gate.parse_utc_ms(b0_iso)
    b1_p_ms = gate.parse_utc_ms(b1_iso) + 5 * MINUTE
    started = a0_ms - 30 * MINUTE

    # Reviewer's exact numbers: 999 narrow passes, 1,010 wide passes (11 fast
    # passes outside narrow), and 2 passes adding 300 ms (le_1s) inside narrow.
    # Conservative allowance floor(999/500) = 1 < 2; opposite floor(1010/500) = 2 >= 2.
    def undecided_journal(
        n_end_ms: int, w_end_ms: int, *, compare_close: bool = False
    ) -> list[dict[str, Any]]:
        p1 = [
            _pass_entry(NODES[0], "p1", started, a0_ms - 30_000, added={"le_5ms": 100}),
            _pass_entry(NODES[0], "p1", started, a1_p_ms + 30_000, added={"le_5ms": 106}),
            _pass_entry(NODES[0], "p1", started, n_end_ms - 30_000, added={"le_5ms": 603, "le_1s": 2}),
            _pass_entry(NODES[0], "p1", started, w_end_ms + 30_000, added={"le_5ms": 608, "le_1s": 2}),
            _settle_entry(NODES[0], "p1", a0_ms - 30_000, totals={"arrived": 100, "same": 100}),
            _settle_entry(NODES[0], "p1", w_end_ms + 30_000, totals={"arrived": 610, "same": 610}),
        ]
        p2 = _steady_journal(
            500, 500, start_ms=a0_ms, end_ms=w_end_ms, narrow_start_ms=a1_p_ms, narrow_end_ms=n_end_ms
        )[8:]
        if compare_close:
            cmp_close = w_end_ms + 5 * MINUTE + 30_000
            p1.append(_settle_entry(NODES[0], "p1", cmp_close, totals={"arrived": 610, "same": 610}))
            p2.append(_settle_entry(NODES[1], "p2", cmp_close, totals={"arrived": 600, "same": 600}))
        return p1 + p2

    for weight, next_w, want_count_state in ((1, 5, "met"), (5, 50, "met"), (50, 100, "not_met")):
        prev_arg = a1_p_iso if weight > 1 else None
        ho_arg = f"{weight},{a_spec}" if weight > 1 else None
        rc_close, out_close, err_close = _run_gate(
            tmp_path,
            capsys,
            weight=weight,
            configured_weight=next_w,
            closing=True,
            scope="pool",
            applied=a_spec,
            next_applied=b_spec,
            previous_end=prev_arg,
            handoff=ho_arg,
            edge_lb=[],
            other_lb=[],
            journal=undecided_journal(b0_ms, b1_p_ms, compare_close=True),
        )
        assert rc_close == 5 and out_close is not None, (weight, err_close)
        assert out_close["closing"] is True
        assert out_close["pool_hours"] < gate.HOLD_HOURS
        assert out_close["totals"]["narrow_passes"] == 999
        assert out_close["totals"]["passes"] == 1010
        assert out_close["totals"]["over_250ms"] == 2
        assert out_close["totals"]["narrow_over_250ms"] == 2
        assert out_close["gates"]["added"]["state"] == "not_met"
        assert out_close["gates"]["count"]["state"] == want_count_state

        rc_ord, out_ord, err_ord = _run_gate(
            tmp_path,
            capsys,
            weight=weight,
            configured_weight=weight,
            closing=False,
            scope="pool",
            applied=a_spec,
            end=HOUR2_END_ISO,
            previous_end=prev_arg,
            handoff=ho_arg,
            edge_lb=[],
            other_lb=[],
            journal=undecided_journal(HOUR2_END_MS, HOUR2_END_MS),
        )
        assert rc_ord == 3 and out_ord is not None, (weight, err_ord)
        assert out_ord["totals"]["narrow_passes"] == 999
        assert out_ord["totals"]["passes"] == 1010
        assert out_ord["gates"]["added"]["state"] == "not_met"
        assert out_ord["gates"]["count"]["state"] == want_count_state

    # Precedence on a closing read: stop (4) > missed (1) > undecided (5) > met (0).
    rc_stop, out_stop, _ = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        configured_weight=50,
        closing=True,
        scope="pool",
        applied=a_spec,
        next_applied=b_spec,
        previous_end=a1_p_iso,
        handoff=f"5,{a_spec}",
        edge_lb={START_ISO: [_lb(502, "0.100s", timestamp="2026-12-22T10:30:00Z")], HOUR2_ISO: []},
        other_lb={START_ISO: [], HOUR2_ISO: []},
        journal=undecided_journal(b0_ms, b1_p_ms, compare_close=True),
    )
    assert rc_stop == 4 and out_stop is not None and out_stop["gates"]["hard"]["state"] == "stop"

    rc_miss, out_miss, _ = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        configured_weight=50,
        closing=True,
        scope="pool",
        applied=a_spec,
        next_applied=b_spec,
        previous_end=a1_p_iso,
        handoff=f"5,{a_spec}",
        edge_lb=[],
        other_lb=[],
        journal=_steady_journal(
            250,
            250,
            added_n1={"le_5ms": 248, "gt_1s": 2},
            start_ms=a0_ms,
            end_ms=b1_p_ms,
            narrow_start_ms=a1_p_ms,
            narrow_end_ms=b0_ms,
            compare_close=True,
        ),
    )
    assert rc_miss == 1 and out_miss is not None and out_miss["gates"]["added"]["state"] == "missed"


def test_prescribed_restart_resets_both_continuity_chains(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """After an unclean stop, the prescribed fresh start at the first hour
    boundary at least five minutes after the replacing systemd start begins
    both the pool chain and the hourly chain afresh: accepted without
    --previous-end and refused with a stale one, at both weight 50 and weight 1."""
    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    flat = " ".join(step5.split())
    reset_sentence = (
        "That prescribed restart starts both continuity chains afresh: read the fresh pool "
        "(`--start` at that hour boundary) without `--previous-end`, and read its first hourly "
        "read likewise without `--previous-end` and with the pool's `--restart-journal`. Pass "
        "`--restart-journal \"$HOME/.tr-settle-weight/restart_journal.json\"` and `--release COMMIT` (the 40-hex "
        "release the roll took, read from `fastpath_release` in `infra/fastpath.tf` on the commit "
        "that pinned it) on every `--start` pool read so the script verifies the restart, and at "
        "weights `5`, `50`, and `100` (closing reads included) also pass `--handoff` from "
        "`$HOME/.tr-settle-weight/handoff.txt` (omitted and refused at weights `0` and `1`, since "
        "weight `0` sends the edge no settles) so the restart line is verified to fall at or after "
        "`B1 + 5 minutes` when the weight was surely held."
    )
    assert flat.count(reset_sentence) == 2

    # Unclean stop at 13:59:30Z, replacing systemd start at 13:59:40Z; first
    # hour boundary at least 5 minutes later is 15:00:00Z. Last completed hour
    # before the stop ended at 14:00:00Z, and at weight 50 the previous step's
    # closing pool ended at 11:25:30Z.
    stale_closing_end = "2026-12-22T11:25:30Z"
    stale_w0_end = "2026-12-22T11:00:00Z"
    stale_hour_end = "2026-12-22T14:00:00Z"
    fresh_start = "2026-12-22T15:00:00Z"
    fresh_end = "2026-12-22T16:00:00Z"
    next_end = "2026-12-22T17:00:00Z"
    fresh_s_ms = gate.parse_utc_ms(fresh_start)
    fresh_e_ms = gate.parse_utc_ms(fresh_end)
    next_e_ms = gate.parse_utc_ms(next_end)

    for weight, stale_pool_prev in ((50, stale_closing_end), (1, stale_w0_end)):
        fresh_j = _steady_journal(500, 500, start_ms=fresh_s_ms, end_ms=fresh_e_ms)
        fresh_cmp = _steady_compare(start_ms=fresh_s_ms, end_ms=fresh_e_ms)
        w_handoff = f"{weight},2026-12-22T11:20:00Z,2026-12-22T11:20:30Z"

        # Fresh pool read: accepted without --previous-end (with --handoff at
        # weight 50, without --handoff at weight 1); refused with stale
        # --previous-end, and with the opposite --handoff presence.
        rc_pool_ok, out_pool_ok, err_pool_ok = _run_gate(
            tmp_path,
            capsys,
            weight=weight,
            scope="pool",
            start=fresh_start,
            end=fresh_end,
            handoff=w_handoff if weight > 1 else None,
            edge_lb=[],
            other_lb=[],
            journal=fresh_j,
        )
        assert rc_pool_ok == 0 and out_pool_ok is not None, (weight, err_pool_ok)
        assert "previous_end" not in out_pool_ok
        if weight > 1:
            assert out_pool_ok["handoff"] == {"weight": weight, "applied": ["2026-12-22T11:20:00Z", "2026-12-22T11:20:30Z"]}
        else:
            assert "handoff" not in out_pool_ok

        rc_pool_ho, out_pool_ho, err_pool_ho = _run_gate(
            tmp_path,
            capsys,
            weight=weight,
            scope="pool",
            start=fresh_start,
            end=fresh_end,
            handoff=None if weight > 1 else w_handoff,
            edge_lb=[],
            other_lb=[],
            journal=fresh_j,
        )
        assert rc_pool_ho == 2 and out_pool_ho is None and "--handoff" in err_pool_ho, weight

        for stale_prev in (stale_pool_prev, stale_hour_end):
            rc_pool_bad, out_pool_bad, err_pool_bad = _run_gate(
                tmp_path,
                capsys,
                weight=weight,
                scope="pool",
                start=fresh_start,
                end=fresh_end,
                previous_end=stale_prev,
                handoff=None,
                edge_lb=[],
                other_lb=[],
                journal=fresh_j,
            )
            assert rc_pool_bad == 2 and out_pool_bad is None, (weight, stale_prev)
            assert "--previous-end" in err_pool_bad

            rc_pool_both, out_pool_both, _ = _run_gate(
                tmp_path,
                capsys,
                weight=weight,
                scope="pool",
                start=fresh_start,
                end=fresh_end,
                previous_end=stale_prev,
                handoff=w_handoff,
                edge_lb=[],
                other_lb=[],
                journal=fresh_j,
            )
            assert rc_pool_both == 2 and out_pool_both is None, (weight, stale_prev)

        # First fresh hourly read: accepted without --previous-end, refused with stale hour end.
        rc_hr_ok, out_hr_ok, err_hr_ok = _run_gate(
            tmp_path,
            capsys,
            weight=weight,
            scope="hour",
            start=fresh_start,
            end=fresh_end,
            edge_lb=[],
            other_lb=[],
            journal=fresh_j,
            compare=fresh_cmp,
        )
        assert rc_hr_ok == 0 and out_hr_ok is not None, (weight, err_hr_ok)
        assert "previous_end" not in out_hr_ok

        rc_hr_bad, out_hr_bad, err_hr_bad = _run_gate(
            tmp_path,
            capsys,
            weight=weight,
            scope="hour",
            start=fresh_start,
            end=fresh_end,
            previous_end=stale_hour_end,
            edge_lb=[],
            other_lb=[],
            journal=fresh_j,
            compare=fresh_cmp,
        )
        assert rc_hr_bad == 2 and out_hr_bad is None, weight
        assert "does not match --previous-end" in err_hr_bad

        # Subsequent hourly read chains from fresh_end normally.
        rc_hr2, out_hr2, err_hr2 = _run_gate(
            tmp_path,
            capsys,
            weight=weight,
            scope="hour",
            start=fresh_end,
            end=next_end,
            previous_end=fresh_end,
            edge_lb=[],
            other_lb=[],
            journal=_steady_journal(500, 500, start_ms=fresh_e_ms, end_ms=next_e_ms),
            compare=_steady_compare(start_ms=fresh_e_ms, end_ms=next_e_ms),
        )
        assert rc_hr2 == 0 and out_hr2 is not None, (weight, err_hr2)
        assert out_hr2["previous_end"] == fresh_end

    # When restarted weight 50 later moves to weight 100, its closing read
    # starts at fresh_start without --previous-end (with weight 50's --handoff)
    # and chains weight 100's pool.
    next_apply = "2026-12-22T16:20:00Z,2026-12-22T16:20:30Z"
    b0_ms = gate.parse_utc_ms("2026-12-22T16:20:00Z")
    b1_p_ms = gate.parse_utc_ms("2026-12-22T16:20:30Z") + 5 * MINUTE
    b1_p_iso = gate.format_utc_ms(b1_p_ms)
    rc_close, out_close, err_close = _run_gate(
        tmp_path,
        capsys,
        weight=50,
        configured_weight=100,
        closing=True,
        scope="pool",
        start=fresh_start,
        next_applied=next_apply,
        handoff="50,2026-12-22T11:20:00Z,2026-12-22T11:20:30Z",
        edge_lb=[],
        other_lb=[],
        journal=_steady_journal(
            500,
            500,
            start_ms=fresh_s_ms,
            end_ms=b1_p_ms,
            narrow_start_ms=fresh_s_ms,
            narrow_end_ms=b0_ms,
            compare_close=True,
        ),
    )
    assert rc_close == 0 and out_close is not None, err_close
    assert out_close["end"] == b1_p_iso
    assert out_close["next_weight"] == 100

    rc_w100, out_w100, err_w100 = _run_gate(
        tmp_path,
        capsys,
        weight=100,
        configured_weight=100,
        scope="pool",
        applied=next_apply,
        end=next_end,
        previous_end=b1_p_iso,
        handoff=f"100,{next_apply}",
        edge_lb=[],
        other_lb=[],
        journal=_steady_journal(
            500, 500, start_ms=b0_ms, end_ms=next_e_ms, narrow_start_ms=b1_p_ms, narrow_end_ms=next_e_ms
        ),
    )
    assert rc_w100 == 0 and out_w100 is not None, err_w100
    assert out_w100["previous_end"] == b1_p_iso
    assert out_w100["handoff"] == {"weight": 100, "applied": next_apply.split(",")}


def test_hold_point_72h_keeps_undecided_pool_held(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Any positive-weight pool read whose wide span passes H = A0 + 72 hours
    first judges the pool as of H. An undecided pool at H exits 5 regardless of
    passes after H, a missed pool at H exits 1, and only a pool met at H is
    then judged over its whole span."""
    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    flat = " ".join(step5.split())
    assert (
        "Any pool read whose wide span goes past `72` hours after the step's start "
        "first judges the pool at that `72`-hour hold point, exiting `1` if missed or "
        "`5` if undecided there and judging the whole span only if it was met there."
    ) in flat

    a0_iso = "2026-12-22T11:20:00Z"
    a1_iso = "2026-12-22T11:20:30Z"
    a_spec = f"{a0_iso},{a1_iso}"
    a0_ms = gate.parse_utc_ms(a0_iso)
    a1_p_ms = gate.parse_utc_ms(a1_iso) + 5 * MINUTE
    a1_p_iso = gate.format_utc_ms(a1_p_ms)
    a_handoff = f"5,{a_spec}"
    hold_ms = a0_ms + 72 * HOUR
    hold_iso = gate.format_utc_ms(hold_ms)
    assert hold_iso == "2026-12-25T11:20:00Z"

    read_11_iso = "2026-12-25T11:00:00Z"
    read_11_ms = gate.parse_utc_ms(read_11_iso)
    read_12_iso = "2026-12-25T12:00:00Z"
    read_12_ms = gate.parse_utc_ms(read_12_iso)
    started = a0_ms - 30 * MINUTE

    def make_pool_journal(
        *,
        p1_at_11: dict[str, int],
        p1_before_h: dict[str, int],
        p1_at_h: dict[str, int],
        p1_end: dict[str, int],
        p2_before_h: int = 250,
        p2_end: int = 250,
        end_ms: int = read_12_ms,
        narrow_end_ms: int | None = None,
        h_before_ms: int | None = None,
        h_after_ms: int | None = None,
        extra_p1_points: list[tuple[int, dict[str, int]]] | None = None,
        compare_close: bool = False,
    ) -> list[dict[str, Any]]:
        n_end = end_ms if narrow_end_ms is None else narrow_end_ms
        hb = hold_ms - 30_000 if h_before_ms is None else h_before_ms
        ha = hold_ms + 30_000 if h_after_ms is None else h_after_ms
        p1_base = {"le_5ms": 100}

        def add_base(d: dict[str, int]) -> dict[str, int]:
            out = {b: d.get(b, 0) for b in gate.ADDED_BUCKETS}
            out["le_5ms"] += 100
            return out

        p1_points: list[tuple[int, dict[str, int]]] = [
            (a0_ms - 30_000, p1_base),
            (a1_p_ms + 30_000, p1_base),
            (read_11_ms - 30_000, add_base(p1_at_11)),
            (read_11_ms + 30_000, add_base(p1_at_11)),
        ]
        if end_ms > hold_ms:
            if hb != n_end - 30_000:
                p1_points.append((hb, add_base(p1_before_h)))
            p1_points.append((ha, add_base(p1_at_h)))
        if extra_p1_points:
            for ts, d in extra_p1_points:
                p1_points.append((ts, add_base(d)))
        if n_end != read_11_ms:
            p1_points.append((n_end - 30_000, add_base(p1_end if n_end > hold_ms else p1_at_11)))
        if end_ms != read_11_ms:
            p1_points.append((end_ms + 30_000, add_base(p1_end)))

        p1_entries = [_pass_entry(NODES[0], "p1", started, ts, added=ad) for ts, ad in p1_points]
        p1_total = sum(add_base(p1_end).values())
        p1_entries.extend([
            _settle_entry(NODES[0], "p1", a0_ms - 30_000, totals={"arrived": 100, "same": 100}),
            _settle_entry(NODES[0], "p1", end_ms + 30_000, totals={"arrived": p1_total, "same": p1_total}),
        ])

        p2_points: list[tuple[int, int]] = [
            (a0_ms - 30_000, 100),
            (a1_p_ms + 30_000, 100),
            (read_11_ms - 30_000, 100 + p2_before_h),
            (read_11_ms + 30_000, 100 + p2_before_h),
        ]
        if end_ms > hold_ms:
            if hb != n_end - 30_000:
                p2_points.append((hb, 100 + p2_before_h))
            p2_points.append((ha, 100 + p2_before_h))
        if n_end != read_11_ms:
            p2_points.append((n_end - 30_000, 100 + (p2_end if n_end > hold_ms else p2_before_h)))
        if end_ms != read_11_ms:
            p2_points.append((end_ms + 30_000, 100 + p2_end))

        p2_entries = [_pass_entry(NODES[1], "p2", started, ts, added={"le_5ms": cnt}) for ts, cnt in p2_points]
        p2_entries.extend([
            _settle_entry(NODES[1], "p2", a0_ms - 30_000, totals={"arrived": 100, "same": 100}),
            _settle_entry(NODES[1], "p2", end_ms + 30_000, totals={"arrived": 100 + p2_end, "same": 100 + p2_end}),
        ])
        if compare_close:
            cmp_close = end_ms + 5 * MINUTE + 30_000
            p1_entries.append(_settle_entry(NODES[0], "p1", cmp_close, totals={"arrived": p1_total, "same": p1_total}))
            p2_entries.append(
                _settle_entry(NODES[1], "p2", cmp_close, totals={"arrived": 100 + p2_end, "same": 100 + p2_end})
            )
        return p1_entries + p2_entries

    # 1. Reviewer's case: weight 5 applies at 11:20. Three days later 499 passes
    # (249 on p1 with one 300 ms pass in le_1s, 250 on p2) leave count and added
    # not met at H = 11:20. At 11:00 the read exits 3 (71 pool hours, no hold
    # judgement). One fast pass at 11:40 brings count to 500 and allowance to 1,
    # yet the noon read exits 5 because the pool was undecided at H.
    rev_before_h = {"le_5ms": 248, "le_1s": 1}
    rev_after_h = {"le_5ms": 249, "le_1s": 1}
    t_1140 = gate.parse_utc_ms("2026-12-25T11:40:00Z")

    rc_11, out_11, err_11 = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        scope="pool",
        applied=a_spec,
        end=read_11_iso,
        previous_end=a1_p_iso,
        handoff=a_handoff,
        edge_lb=[],
        other_lb=[],
        journal=make_pool_journal(
            p1_at_11=rev_before_h,
            p1_before_h=rev_before_h,
            p1_at_h=rev_before_h,
            p1_end=rev_before_h,
            end_ms=read_11_ms,
        ),
    )
    assert rc_11 == 3 and out_11 is not None, err_11
    assert out_11["pool_hours"] == 71
    assert "hold" not in out_11
    assert out_11["gates"]["count"]["state"] == "not_met"
    assert out_11["gates"]["added"]["state"] == "not_met"

    rc_12_hold, out_12_hold, err_12_hold = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        scope="pool",
        applied=a_spec,
        end=read_12_iso,
        previous_end=a1_p_iso,
        handoff=a_handoff,
        edge_lb=[],
        other_lb=[],
        journal=make_pool_journal(
            p1_at_11=rev_before_h,
            p1_before_h=rev_before_h,
            p1_at_h=rev_before_h,
            p1_end=rev_after_h,
            extra_p1_points=[(t_1140, rev_after_h)],
        ),
    )
    assert rc_12_hold == 5 and out_12_hold is not None, err_12_hold
    assert out_12_hold["hold"]["at"] == hold_iso
    assert out_12_hold["hold"]["narrow_end"] == hold_iso
    assert out_12_hold["hold"]["state"] == "not_met"
    assert out_12_hold["hold"]["gates"]["count"]["state"] == "not_met"
    assert out_12_hold["hold"]["gates"]["count"]["passes"] == 499
    assert out_12_hold["hold"]["gates"]["added"]["state"] == "not_met"
    assert out_12_hold["hold"]["gates"]["added"]["over_250ms"] == 1
    assert out_12_hold["hold"]["gates"]["added"]["over_250ms_max"] == 0
    assert out_12_hold["gates"]["count"]["state"] == "met"
    assert out_12_hold["gates"]["added"]["state"] == "met"

    # Same case when the 500th fast pass arrives before H (at 11:10): exits 0.
    t_1110 = gate.parse_utc_ms("2026-12-25T11:10:00Z")
    rc_12_ok, out_12_ok, err_12_ok = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        scope="pool",
        applied=a_spec,
        end=read_12_iso,
        previous_end=a1_p_iso,
        handoff=a_handoff,
        edge_lb=[],
        other_lb=[],
        journal=make_pool_journal(
            p1_at_11=rev_before_h,
            p1_before_h=rev_after_h,
            p1_at_h=rev_after_h,
            p1_end=rev_after_h,
            extra_p1_points=[(t_1110, rev_after_h)],
        ),
    )
    assert rc_12_ok == 0 and out_12_ok is not None, err_12_ok
    assert out_12_ok["hold"]["state"] == "met"
    assert out_12_ok["hold"]["gates"]["count"]["state"] == "met"
    assert out_12_ok["hold"]["gates"]["added"]["state"] == "met"

    # Undecided at H stays exit 5 even when passes after H would miss, while a
    # hard stop still takes precedence (exit 4).
    rc_12_after_miss, out_12_after_miss, err_12_after_miss = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        scope="pool",
        applied=a_spec,
        end=read_12_iso,
        previous_end=a1_p_iso,
        handoff=a_handoff,
        edge_lb=[],
        other_lb=[],
        journal=make_pool_journal(
            p1_at_11=rev_before_h,
            p1_before_h=rev_before_h,
            p1_at_h=rev_before_h,
            p1_end={"le_5ms": 248, "le_1s": 1, "gt_1s": 2},
            extra_p1_points=[(t_1140, {"le_5ms": 248, "le_1s": 1, "gt_1s": 2})],
        ),
    )
    assert rc_12_after_miss == 5 and out_12_after_miss is not None, err_12_after_miss
    assert out_12_after_miss["hold"]["state"] == "not_met"
    assert out_12_after_miss["gates"]["added"]["state"] == "missed"

    rc_12_stop, out_12_stop, _ = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        scope="pool",
        applied=a_spec,
        end=read_12_iso,
        previous_end=a1_p_iso,
        handoff=a_handoff,
        edge_lb=[_lb(502, "0.100s", timestamp="2026-12-22T11:30:00Z")],
        other_lb=[],
        journal=make_pool_journal(
            p1_at_11=rev_before_h,
            p1_before_h=rev_before_h,
            p1_at_h=rev_before_h,
            p1_end=rev_after_h,
        ),
    )
    assert rc_12_stop == 4 and out_12_stop is not None
    assert out_12_stop["gates"]["hard"]["state"] == "stop"
    assert out_12_stop["hold"]["state"] == "not_met"

    # 2. A pool missed at H exits 1, even if fast passes after H make the whole
    # span look met.
    missed_at_h = {"le_5ms": 248, "le_1s": 2}
    diluted_after_h = {"le_5ms": 848, "le_1s": 2}
    rc_miss_h, out_miss_h, err_miss_h = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        scope="pool",
        applied=a_spec,
        end=read_12_iso,
        previous_end=a1_p_iso,
        handoff=a_handoff,
        edge_lb=[],
        other_lb=[],
        journal=make_pool_journal(
            p1_at_11=missed_at_h,
            p1_before_h=missed_at_h,
            p1_at_h=missed_at_h,
            p1_end=diluted_after_h,
            extra_p1_points=[(t_1140, diluted_after_h)],
        ),
    )
    assert rc_miss_h == 1 and out_miss_h is not None, err_miss_h
    assert out_miss_h["hold"]["state"] == "missed"
    assert out_miss_h["hold"]["gates"]["added"]["state"] == "missed"
    assert out_miss_h["gates"]["added"]["state"] == "met"

    # 3. A pool met at H whose later passes miss exits 1.
    met_1s_h = {"le_5ms": 249, "gt_1s": 1}
    miss_1s_after = {"le_5ms": 249, "gt_1s": 2}
    rc_later_miss, out_later_miss, err_later_miss = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        scope="pool",
        applied=a_spec,
        end=read_12_iso,
        previous_end=a1_p_iso,
        handoff=a_handoff,
        edge_lb=[],
        other_lb=[],
        journal=make_pool_journal(
            p1_at_11=met_1s_h,
            p1_before_h=met_1s_h,
            p1_at_h=met_1s_h,
            p1_end=miss_1s_after,
            extra_p1_points=[(t_1140, miss_1s_after)],
        ),
    )
    assert rc_later_miss == 1 and out_later_miss is not None, err_later_miss
    assert out_later_miss["hold"]["state"] == "met"
    assert out_later_miss["gates"]["added"]["state"] == "missed"

    # 4. A pool met at H and met over the whole span exits 0.
    met_clean_h = {"le_5ms": 250}
    met_clean_end = {"le_5ms": 350}
    rc_all_met, out_all_met, err_all_met = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        scope="pool",
        applied=a_spec,
        end=read_12_iso,
        previous_end=a1_p_iso,
        handoff=a_handoff,
        edge_lb=[],
        other_lb=[],
        journal=make_pool_journal(
            p1_at_11=met_clean_h,
            p1_before_h=met_clean_h,
            p1_at_h=met_clean_h,
            p1_end=met_clean_end,
            extra_p1_points=[(t_1140, met_clean_end)],
        ),
    )
    assert rc_all_met == 0 and out_all_met is not None, err_all_met
    assert out_all_met["hold"]["state"] == "met"
    assert out_all_met["gates"]["added"]["state"] == "met"
    assert out_all_met["gates"]["count"]["state"] == "met"

    # 4b. A process that starts after H (within the pool) refuses the pool read
    # with exit 2 because every restart at or after S starts the step again.
    p3_start = t_1140 + 20_000

    def p2_after_1140(entry: dict[str, Any]) -> bool:
        msg = entry["jsonPayload"]["MESSAGE"]
        if entry["labels"]["compute.googleapis.com/resource_name"] != NODES[1] or "process=p2 " not in msg:
            return False
        return int(msg.split("at_ms=")[1].split()[0]) > t_1140

    restarted = [
        e
        for e in make_pool_journal(
            p1_at_11=met_clean_h,
            p1_before_h=met_clean_h,
            p1_at_h=met_clean_h,
            p1_end=met_clean_end,
            extra_p1_points=[(t_1140, met_clean_end)],
        )
        if not p2_after_1140(e)
    ]
    restarted.extend([
        _pass_entry(NODES[1], "p2", started, t_1140, added={"le_5ms": 350}, last=1),
        _settle_entry(NODES[1], "p2", t_1140, totals={"arrived": 350, "same": 350}, last=1),
        _systemd_start_entry(NODES[1], p3_start - 1_000),
        _start_pass_entry(NODES[1], "p3", p3_start),
        _pass_entry(NODES[1], "p3", p3_start, read_12_ms - 30_000, added={"le_5ms": 10}),
        _pass_entry(NODES[1], "p3", p3_start, read_12_ms + 30_000, added={"le_5ms": 10}),
        _settle_entry(NODES[1], "p3", read_12_ms + 30_000, totals={"arrived": 10, "same": 10}),
    ])
    rc_late, out_late, err_late = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        scope="pool",
        applied=a_spec,
        end=read_12_iso,
        previous_end=a1_p_iso,
        handoff=a_handoff,
        edge_lb=[],
        other_lb=[],
        journal=restarted,
    )
    assert rc_late == 2 and out_late is None, err_late
    assert NODES[1] in err_late and "p3" in err_late and str(p3_start) in err_late

    # 5. Closing reads whose wide span crosses H.
    # 5a. B0 > H: 499 passes + 1 le_1s at H, 500th fast pass at 11:30 before B0
    # = 11:40. Undecided at H, so exits 5 even though the whole closing span is met.
    b_after_h = "2026-12-25T11:40:00Z,2026-12-25T11:40:30Z"
    b_after_b0 = gate.parse_utc_ms("2026-12-25T11:40:00Z")
    b_after_wend = gate.parse_utc_ms("2026-12-25T11:45:30Z")
    t_1130 = gate.parse_utc_ms("2026-12-25T11:30:00Z")
    rc_cl_a, out_cl_a, err_cl_a = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        configured_weight=50,
        closing=True,
        scope="pool",
        applied=a_spec,
        next_applied=b_after_h,
        previous_end=a1_p_iso,
        handoff=a_handoff,
        edge_lb=[],
        other_lb=[],
        journal=make_pool_journal(
            p1_at_11=rev_before_h,
            p1_before_h=rev_before_h,
            p1_at_h=rev_before_h,
            p1_end=rev_after_h,
            end_ms=b_after_wend,
            narrow_end_ms=b_after_b0,
            extra_p1_points=[(t_1130, rev_after_h)],
            compare_close=True,
        ),
    )
    assert rc_cl_a == 5 and out_cl_a is not None, err_cl_a
    assert out_cl_a["closing"] is True
    assert out_cl_a["hold"]["at"] == hold_iso
    assert out_cl_a["hold"]["narrow_end"] == hold_iso
    assert out_cl_a["hold"]["state"] == "not_met"
    assert out_cl_a["gates"]["count"]["state"] == "met"
    assert out_cl_a["gates"]["added"]["state"] == "met"

    # 5b. B0 < H < B1 + 5m: B0 = 11:18, B1 = 11:18:30, B1 + 5m = 11:23:30.
    # Narrow at H stops at B0, so a 500th fast pass at 11:19 (between B0 and H,
    # already present in the snapshot at H - 30s) does not count toward narrow
    # passes at H and the closing read exits 5.
    b_straddle = "2026-12-25T11:18:00Z,2026-12-25T11:18:30Z"
    b_str_b0 = gate.parse_utc_ms("2026-12-25T11:18:00Z")
    b_str_wend = gate.parse_utc_ms("2026-12-25T11:23:30Z")
    t_1119 = gate.parse_utc_ms("2026-12-25T11:19:00Z")
    rc_cl_b, out_cl_b, err_cl_b = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        configured_weight=50,
        closing=True,
        scope="pool",
        applied=a_spec,
        next_applied=b_straddle,
        previous_end=a1_p_iso,
        handoff=a_handoff,
        edge_lb=[],
        other_lb=[],
        journal=make_pool_journal(
            p1_at_11=rev_before_h,
            p1_before_h=rev_after_h,
            p1_at_h=rev_after_h,
            p1_end=rev_after_h,
            end_ms=b_str_wend,
            narrow_end_ms=b_str_b0,
            extra_p1_points=[(t_1119, rev_after_h)],
            compare_close=True,
        ),
    )
    assert rc_cl_b == 5 and out_cl_b is not None, err_cl_b
    assert out_cl_b["hold"]["at"] == hold_iso
    assert out_cl_b["hold"]["narrow_end"] == "2026-12-25T11:18:00Z"
    assert out_cl_b["hold"]["totals"]["narrow_passes"] == 499
    assert out_cl_b["hold"]["totals"]["passes"] == 500
    assert out_cl_b["hold"]["state"] == "not_met"

    # When 500 passes and 1 le_1s landed before B0 and a 2nd le_1s lands at
    # 11:19 (between B0 and H), narrow at H stops at B0 so the read is undecided
    # (exit 5), never missed (exit 1).
    rc_cl_b2, out_cl_b2, err_cl_b2 = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        configured_weight=50,
        closing=True,
        scope="pool",
        applied=a_spec,
        next_applied=b_straddle,
        previous_end=a1_p_iso,
        handoff=a_handoff,
        edge_lb=[],
        other_lb=[],
        journal=make_pool_journal(
            p1_at_11={"le_5ms": 249, "le_1s": 1},
            p1_before_h={"le_5ms": 249, "le_1s": 2},
            p1_at_h={"le_5ms": 249, "le_1s": 2},
            p1_end={"le_5ms": 249, "le_1s": 2},
            end_ms=b_str_wend,
            narrow_end_ms=b_str_b0,
            extra_p1_points=[(t_1119, {"le_5ms": 249, "le_1s": 2})],
            compare_close=True,
        ),
    )
    assert rc_cl_b2 == 5 and out_cl_b2 is not None, err_cl_b2
    assert out_cl_b2["hold"]["narrow_end"] == "2026-12-25T11:18:00Z"
    assert out_cl_b2["hold"]["totals"]["narrow_over_250ms"] == 1
    assert out_cl_b2["hold"]["totals"]["over_250ms"] == 2
    assert out_cl_b2["hold"]["state"] == "not_met"

    # A closing read ending at exactly H has no hold judgement, while ending 1 ms
    # past H produces one.
    b_exact_h = "2026-12-25T11:14:30Z,2026-12-25T11:15:00Z"
    b_exact_b0 = gate.parse_utc_ms("2026-12-25T11:14:30Z")
    rc_eq_h, out_eq_h, err_eq_h = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        configured_weight=50,
        closing=True,
        scope="pool",
        applied=a_spec,
        next_applied=b_exact_h,
        previous_end=a1_p_iso,
        handoff=a_handoff,
        edge_lb=[],
        other_lb=[],
        journal=make_pool_journal(
            p1_at_11=met_clean_h,
            p1_before_h=met_clean_h,
            p1_at_h=met_clean_h,
            p1_end=met_clean_h,
            end_ms=hold_ms,
            narrow_end_ms=b_exact_b0,
            compare_close=True,
        ),
    )
    assert rc_eq_h == 0 and out_eq_h is not None, err_eq_h
    assert "hold" not in out_eq_h

    b_past_h_1ms = "2026-12-25T11:14:30Z,2026-12-25T11:15:00.001Z"
    rc_past_1ms, out_past_1ms, err_past_1ms = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        configured_weight=50,
        closing=True,
        scope="pool",
        applied=a_spec,
        next_applied=b_past_h_1ms,
        previous_end=a1_p_iso,
        handoff=a_handoff,
        edge_lb=[],
        other_lb=[],
        journal=make_pool_journal(
            p1_at_11=met_clean_h,
            p1_before_h=met_clean_h,
            p1_at_h=met_clean_h,
            p1_end=met_clean_h,
            end_ms=hold_ms + 1,
            narrow_end_ms=b_exact_b0,
            compare_close=True,
        ),
    )
    assert rc_past_1ms == 0 and out_past_1ms is not None, err_past_1ms
    assert out_past_1ms["hold"]["at"] == hold_iso
    assert out_past_1ms["hold"]["state"] == "met"

    # 6. Passes one millisecond either side of H.
    # 6a. Fast 500th pass in reviewer's case: at H - 1 ms exits 0; at H or
    # H + 1 ms exits 5.
    for offset_ms, want_rc, want_h_narrow, want_h_wide in (
        (-1, 0, 500, 500),
        (0, 5, 499, 500),
        (1, 5, 499, 499),
    ):
        extra: list[tuple[int, dict[str, int]]] = []
        if offset_ms == -1:
            p1_bh, p1_ah = rev_after_h, rev_after_h
            hb_ms, ha_ms = hold_ms - 1, hold_ms
        elif offset_ms == 0:
            p1_bh, p1_ah = rev_before_h, rev_after_h
            hb_ms, ha_ms = hold_ms - 1, hold_ms
        else:
            p1_bh, p1_ah = rev_before_h, rev_before_h
            hb_ms, ha_ms = hold_ms - 1, hold_ms
            extra = [(hold_ms + 1, rev_after_h)]
        rc_b, out_b, err_b = _run_gate(
            tmp_path,
            capsys,
            weight=5,
            scope="pool",
            applied=a_spec,
            end=read_12_iso,
            previous_end=a1_p_iso,
            handoff=a_handoff,
            edge_lb=[],
            other_lb=[],
            journal=make_pool_journal(
                p1_at_11=rev_before_h,
                p1_before_h=p1_bh,
                p1_at_h=p1_ah,
                p1_end=rev_after_h,
                h_before_ms=hb_ms,
                h_after_ms=ha_ms,
                extra_p1_points=extra,
            ),
        )
        assert rc_b == want_rc and out_b is not None, (offset_ms, err_b)
        assert out_b["hold"]["totals"]["narrow_passes"] == want_h_narrow, offset_ms
        assert out_b["hold"]["totals"]["passes"] == want_h_wide, offset_ms

    # 6b. Second le_1s pass (with 500 passes + 1 le_1s before H and 500 fast
    # passes at 11:40 so the whole span is met): at H - 1 ms misses at H
    # (exit 1); at H leaves wide overage 2 vs narrow 1 so undecided at H
    # (exit 5); at H + 1 ms is met at H and met over the whole span (exit 0).
    base_500 = {"le_5ms": 249, "le_1s": 1}
    second_le1s = {"le_5ms": 249, "le_1s": 2}
    whole_met_1000 = {"le_5ms": 749, "le_1s": 2}
    for offset_ms, want_rc, want_h_state in ((-1, 1, "missed"), (0, 5, "not_met"), (1, 0, "met")):
        extra_o: list[tuple[int, dict[str, int]]] = [(t_1140, whole_met_1000)]
        if offset_ms == -1:
            p1_bh, p1_ah = second_le1s, second_le1s
        elif offset_ms == 0:
            p1_bh, p1_ah = base_500, second_le1s
        else:
            p1_bh, p1_ah = base_500, base_500
            extra_o.insert(0, (hold_ms + 1, second_le1s))
        rc_o, out_o, err_o = _run_gate(
            tmp_path,
            capsys,
            weight=5,
            scope="pool",
            applied=a_spec,
            end=read_12_iso,
            previous_end=a1_p_iso,
            handoff=a_handoff,
            edge_lb=[],
            other_lb=[],
            journal=make_pool_journal(
                p1_at_11=base_500,
                p1_before_h=p1_bh,
                p1_at_h=p1_ah,
                p1_end=whole_met_1000,
                h_before_ms=hold_ms - 1,
                h_after_ms=hold_ms,
                extra_p1_points=extra_o,
            ),
        )
        assert rc_o == want_rc and out_o is not None, (offset_ms, err_o)
        assert out_o["hold"]["state"] == want_h_state, offset_ms

    # Missing snapshots around H (more than 2 minutes away) refuses the read.
    j_no_h_snap = [
        _pass_entry(NODES[0], "p1", started, a0_ms - 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "p1", started, a1_p_ms + 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "p1", started, read_12_ms - 30_000, added={"le_5ms": 350}),
        _pass_entry(NODES[0], "p1", started, read_12_ms + 30_000, added={"le_5ms": 350}),
        _settle_entry(NODES[0], "p1", a0_ms - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "p1", read_12_ms + 30_000, totals={"arrived": 350, "same": 350}),
        _pass_entry(NODES[1], "p2", started, a0_ms - 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[1], "p2", started, a1_p_ms + 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[1], "p2", started, read_12_ms - 30_000, added={"le_5ms": 350}),
        _pass_entry(NODES[1], "p2", started, read_12_ms + 30_000, added={"le_5ms": 350}),
        _settle_entry(NODES[1], "p2", a0_ms - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[1], "p2", read_12_ms + 30_000, totals={"arrived": 350, "same": 350}),
    ]
    rc_nh, out_nh, err_nh = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        scope="pool",
        applied=a_spec,
        end=read_12_iso,
        previous_end=a1_p_iso,
        handoff=a_handoff,
        edge_lb=[],
        other_lb=[],
        journal=j_no_h_snap,
    )
    assert rc_nh == 2 and out_nh is None and "H" in err_nh


def test_handoff_comes_whole_or_not_at_all(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """On --scope pool, --previous-end and --handoff are both required when
    --applied is given at weights 5, 50, and 100 (closing reads included) and
    both are refused at weight 1. On --start pools, --previous-end is always
    refused, --handoff is required at weights 5, 50, and 100 (closing reads
    included), and --handoff is refused at weights 0 and 1."""
    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    flat = " ".join(step5.split())
    assert (
        "On `--scope pool`, `--previous-end` and `--handoff` are both required when "
        "`--applied` is given at weights `5`, `50`, and `100` (closing reads included) "
        "and both refused on weight `1`'s apply pool after weight `0`"
    ) in flat
    assert (
        "At weights `5`, `50`, and `100`, a `--start` pool read (closing reads included) "
        "must also pass `--handoff WEIGHT,B0,B1` (its `WEIGHT` must equal `--weight`), "
        "and the qualifying restart line must be at or after `B1 + 5 minutes`"
    ) in flat

    b0_iso = "2026-12-22T11:20:00Z"
    b1_iso = "2026-12-22T11:20:30Z"
    b_spec = f"{b0_iso},{b1_iso}"
    wrong_b_spec = "2026-12-22T11:20:20Z,2026-12-22T11:20:30Z"
    b0_ms = gate.parse_utc_ms(b0_iso)
    b1_p_ms = gate.parse_utc_ms(b1_iso) + 5 * MINUTE
    b1_p_iso = gate.format_utc_ms(b1_p_ms)
    c0_iso = "2026-12-22T12:20:00Z"
    c1_iso = "2026-12-22T12:20:30Z"
    c_spec = f"{c0_iso},{c1_iso}"
    c0_ms = gate.parse_utc_ms(c0_iso)
    c1_p_ms = gate.parse_utc_ms(c1_iso) + 5 * MINUTE
    hour3_iso = "2026-12-22T13:00:00Z"
    hour3_ms = gate.parse_utc_ms(hour3_iso)
    clean_w50_j = _steady_journal(
        500, 500, start_ms=b0_ms, end_ms=hour3_ms, narrow_start_ms=b1_p_ms, narrow_end_ms=hour3_ms
    )
    clean_close_j = _steady_journal(
        500, 500, start_ms=b0_ms, end_ms=c1_p_ms, narrow_start_ms=b1_p_ms, narrow_end_ms=c0_ms, compare_close=True
    )

    # Round 15 case: mistaken --applied start with --previous-end alone is
    # refused, naming --handoff.
    wrong_b0_ms = gate.parse_utc_ms("2026-12-22T11:20:20Z")
    rc_r15, out_r15, err_r15 = _run_gate(
        tmp_path,
        capsys,
        weight=50,
        scope="pool",
        applied=wrong_b_spec,
        end=hour3_iso,
        previous_end=b1_p_iso,
        edge_lb=[],
        other_lb=[],
        journal=_steady_journal(
            500, 500, start_ms=wrong_b0_ms, end_ms=hour3_ms, narrow_start_ms=b1_p_ms, narrow_end_ms=hour3_ms
        ),
    )
    assert rc_r15 == 2 and out_r15 is None and "--handoff" in err_r15

    # --previous-end alone is also refused when --applied matches.
    rc_prev_only, out_prev_only, err_prev_only = _run_gate(
        tmp_path,
        capsys,
        weight=50,
        scope="pool",
        applied=b_spec,
        end=hour3_iso,
        previous_end=b1_p_iso,
        edge_lb=[],
        other_lb=[],
        journal=clean_w50_j,
    )
    assert rc_prev_only == 2 and out_prev_only is None and "--handoff" in err_prev_only

    # --handoff alone is refused, naming --previous-end.
    rc_ho_only, out_ho_only, err_ho_only = _run_gate(
        tmp_path,
        capsys,
        weight=50,
        scope="pool",
        applied=b_spec,
        end=hour3_iso,
        handoff=f"50,{b_spec}",
        edge_lb=[],
        other_lb=[],
        journal=clean_w50_j,
    )
    assert rc_ho_only == 2 and out_ho_only is None and "--previous-end" in err_ho_only

    # Neither flag is refused at weights 5, 50, and 100 with --applied (both
    # ordinary and closing reads), naming both missing flags, while passing both
    # matching flags is accepted.
    for weight in (5, 50, 100):
        rc_miss, out_miss, err_miss = _run_gate(
            tmp_path,
            capsys,
            weight=weight,
            scope="pool",
            applied=b_spec,
            end=hour3_iso,
            edge_lb=[],
            other_lb=[],
            journal=clean_w50_j,
        )
        assert rc_miss == 2 and out_miss is None, (weight, err_miss)
        assert "--previous-end" in err_miss and "--handoff" in err_miss, (weight, err_miss)

        rc_both, out_both, err_both = _run_gate(
            tmp_path,
            capsys,
            weight=weight,
            scope="pool",
            applied=b_spec,
            end=hour3_iso,
            previous_end=b1_p_iso,
            handoff=f"{weight},{b_spec}",
            edge_lb=[],
            other_lb=[],
            journal=clean_w50_j,
        )
        assert rc_both == 0 and out_both is not None, (weight, err_both)
        assert out_both["previous_end"] == b1_p_iso
        assert out_both["handoff"] == {"weight": weight, "applied": [b0_iso, b1_iso]}

    for close_w, next_w in ((5, 50), (50, 100)):
        rc_cm, out_cm, err_cm = _run_gate(
            tmp_path,
            capsys,
            weight=close_w,
            configured_weight=next_w,
            closing=True,
            scope="pool",
            applied=b_spec,
            next_applied=c_spec,
            edge_lb=[],
            other_lb=[],
            journal=clean_close_j,
        )
        assert rc_cm == 2 and out_cm is None, (close_w, err_cm)
        assert "--previous-end" in err_cm and "--handoff" in err_cm, (close_w, err_cm)

        rc_cb, out_cb, err_cb = _run_gate(
            tmp_path,
            capsys,
            weight=close_w,
            configured_weight=next_w,
            closing=True,
            scope="pool",
            applied=b_spec,
            next_applied=c_spec,
            previous_end=b1_p_iso,
            handoff=f"{close_w},{b_spec}",
            edge_lb=[],
            other_lb=[],
            journal=clean_close_j,
        )
        assert rc_cb == 0 and out_cb is not None, (close_w, err_cb)
        assert out_cb["previous_end"] == b1_p_iso
        assert out_cb["handoff"] == {"weight": close_w, "applied": [b0_iso, b1_iso]}

    # Neither flag is accepted only on weight 0's first pool, weight 1's pool
    # after weight 0 (closing and not), and weight 1's fresh pool after a
    # prescribed restart (closing and not).
    neither_cases: tuple[tuple[str, dict[str, Any]], ...] = (
        ("weight_0_first_pool", {"weight": 0, "start": START_ISO, "end": END_ISO, "journal": _steady_journal(0, 0)}),
        (
            "weight_1_after_weight_0",
            {"weight": 1, "applied": b_spec, "end": hour3_iso, "journal": clean_w50_j},
        ),
        (
            "weight_1_closing",
            {
                "weight": 1,
                "configured_weight": 5,
                "closing": True,
                "applied": b_spec,
                "next_applied": c_spec,
                "journal": clean_close_j,
            },
        ),
        (
            "restarted_weight_1_pool",
            {"weight": 1, "start": START_ISO, "end": END_ISO, "journal": _steady_journal(500, 500)},
        ),
    )
    for label, kwargs in neither_cases:
        rc_n, out_n, err_n = _run_gate(
            tmp_path, capsys, scope="pool", handoff=None, edge_lb=[], other_lb=[], **kwargs
        )
        assert rc_n == 0 and out_n is not None, (label, err_n)
        assert "previous_end" not in out_n and "handoff" not in out_n, label

    # Either or both flags are refused at weight 1 (closing and not).
    for flag_label, prev_v, ho_v in (
        ("prev_only", b1_p_iso, None),
        ("handoff_only", None, f"1,{b_spec}"),
        ("both", b1_p_iso, f"1,{b_spec}"),
    ):
        rc_w1, out_w1, _ = _run_gate(
            tmp_path,
            capsys,
            weight=1,
            scope="pool",
            applied=b_spec,
            end=hour3_iso,
            previous_end=prev_v,
            handoff=ho_v,
            edge_lb=[],
            other_lb=[],
            journal=clean_w50_j,
        )
        assert rc_w1 == 2 and out_w1 is None, ("w1_pool", flag_label)

        rc_w1c, out_w1c, _ = _run_gate(
            tmp_path,
            capsys,
            weight=1,
            configured_weight=5,
            closing=True,
            scope="pool",
            applied=b_spec,
            next_applied=c_spec,
            previous_end=prev_v,
            handoff=ho_v,
            edge_lb=[],
            other_lb=[],
            journal=clean_close_j,
        )
        assert rc_w1c == 2 and out_w1c is None, ("w1_closing", flag_label)

    # On --start pools: --previous-end is refused at every weight (closing or
    # not); --handoff is refused at weights 0 and 1, and required (without
    # --previous-end) at weights 5, 50, and 100.
    start_handoff_spec = "2026-12-22T09:30:00Z,2026-12-22T09:35:00Z"
    for weight in (0, 1, 5, 50, 100):
        j_start = _steady_journal(0, 0) if weight == 0 else _steady_journal(500, 500)
        for flag_label, prev_v, ho_v in (
            ("prev_only", START_ISO, None),
            ("both", START_ISO, f"{weight},{start_handoff_spec}"),
        ):
            rc_st, out_st, _ = _run_gate(
                tmp_path,
                capsys,
                weight=weight,
                scope="pool",
                start=START_ISO,
                end=END_ISO,
                previous_end=prev_v,
                handoff=ho_v,
                edge_lb=[],
                other_lb=[],
                journal=j_start,
            )
            assert rc_st == 2 and out_st is None, ("start_pool", weight, flag_label)
        if weight in (0, 1):
            rc_ho_bad, out_ho_bad, _ = _run_gate(
                tmp_path,
                capsys,
                weight=weight,
                scope="pool",
                start=START_ISO,
                end=END_ISO,
                handoff=f"{weight},{start_handoff_spec}",
                edge_lb=[],
                other_lb=[],
                journal=j_start,
            )
            assert rc_ho_bad == 2 and out_ho_bad is None, ("start_pool_ho_refused", weight)
        else:
            rc_ho_miss, out_ho_miss, _ = _run_gate(
                tmp_path,
                capsys,
                weight=weight,
                scope="pool",
                start=START_ISO,
                end=END_ISO,
                handoff=None,
                edge_lb=[],
                other_lb=[],
                journal=j_start,
            )
            assert rc_ho_miss == 2 and out_ho_miss is None, ("start_pool_ho_missing", weight)
            rc_ho_ok, out_ho_ok, err_ho_ok = _run_gate(
                tmp_path,
                capsys,
                weight=weight,
                scope="pool",
                start=START_ISO,
                end=END_ISO,
                handoff=f"{weight},{start_handoff_spec}",
                edge_lb=[],
                other_lb=[],
                journal=j_start,
            )
            assert rc_ho_ok == 0 and out_ho_ok is not None, ("start_pool_ho_ok", weight, err_ho_ok)

    for close_w, next_w in ((1, 5), (5, 50), (50, 100)):
        j_sc = _steady_journal(
            500,
            500,
            start_ms=START_MS,
            end_ms=c1_p_ms,
            narrow_start_ms=START_MS,
            narrow_end_ms=c0_ms,
            compare_close=True,
        )
        for flag_label, prev_v, ho_v in (
            ("prev_only", START_ISO, None),
            ("both", START_ISO, f"{close_w},{start_handoff_spec}"),
        ):
            rc_sc, out_sc, _ = _run_gate(
                tmp_path,
                capsys,
                weight=close_w,
                configured_weight=next_w,
                closing=True,
                scope="pool",
                start=START_ISO,
                next_applied=c_spec,
                previous_end=prev_v,
                handoff=ho_v,
                edge_lb=[],
                other_lb=[],
                journal=j_sc,
            )
            assert rc_sc == 2 and out_sc is None, ("start_closing", close_w, flag_label)
        if close_w == 1:
            rc_sc_ho, out_sc_ho, _ = _run_gate(
                tmp_path,
                capsys,
                weight=close_w,
                configured_weight=next_w,
                closing=True,
                scope="pool",
                start=START_ISO,
                next_applied=c_spec,
                handoff=f"{close_w},{start_handoff_spec}",
                edge_lb=[],
                other_lb=[],
                journal=j_sc,
            )
            assert rc_sc_ho == 2 and out_sc_ho is None, ("start_closing_w1_ho", close_w)
        else:
            rc_sc_miss, out_sc_miss, _ = _run_gate(
                tmp_path,
                capsys,
                weight=close_w,
                configured_weight=next_w,
                closing=True,
                scope="pool",
                start=START_ISO,
                next_applied=c_spec,
                handoff=None,
                edge_lb=[],
                other_lb=[],
                journal=j_sc,
            )
            assert rc_sc_miss == 2 and out_sc_miss is None, ("start_closing_ho_miss", close_w)
            rc_sc_ok, out_sc_ok, err_sc_ok = _run_gate(
                tmp_path,
                capsys,
                weight=close_w,
                configured_weight=next_w,
                closing=True,
                scope="pool",
                start=START_ISO,
                next_applied=c_spec,
                handoff=f"{close_w},{start_handoff_spec}",
                edge_lb=[],
                other_lb=[],
                journal=j_sc,
            )
            assert rc_sc_ok == 0 and out_sc_ok is not None, ("start_closing_ho_ok", close_w, err_sc_ok)


def test_handoff_flag_and_runbook_commands(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The closing read reports next_weight alongside next_applied, and the next
    weight's pool takes WEIGHT,B0,B1 via --handoff with --previous-end. Reusing
    a closing read's handoff for another weight is refused, a mistaken A0 or
    malformed handoff is refused, the right weight and times are accepted, and
    the runbook's handoff commands record and enforce handoff.txt end to end."""
    a0_iso = "2026-12-22T10:20:00Z"
    a1_iso = "2026-12-22T10:20:30Z"
    a_spec = f"{a0_iso},{a1_iso}"
    a_handoff_w5 = f"5,{a_spec}"
    a0_ms = gate.parse_utc_ms(a0_iso)
    a1_p_ms = gate.parse_utc_ms(a1_iso) + 5 * MINUTE
    a1_p_iso = gate.format_utc_ms(a1_p_ms)

    b0_iso = "2026-12-22T11:20:00Z"
    b1_iso = "2026-12-22T11:20:30Z"
    b_spec = f"{b0_iso},{b1_iso}"
    b_handoff_w50 = f"50,{b_spec}"
    wrong_b_spec = "2026-12-22T11:20:20Z,2026-12-22T11:20:30Z"
    b0_ms = gate.parse_utc_ms(b0_iso)
    b1_p_ms = gate.parse_utc_ms(b1_iso) + 5 * MINUTE
    b1_p_iso = gate.format_utc_ms(b1_p_ms)
    hour3_iso = "2026-12-22T13:00:00Z"
    hour3_ms = gate.parse_utc_ms(hour3_iso)
    started = a0_ms - 30 * MINUTE

    t_111950 = gate.parse_utc_ms("2026-12-22T11:19:50Z")
    t_112015 = gate.parse_utc_ms("2026-12-22T11:20:15Z")
    t_1140 = gate.parse_utc_ms("2026-12-22T11:40:00Z")

    def slice_journal(
        entries: list[dict[str, Any]], w_start: int, w_end: int, *, tail_min: int = 3
    ) -> list[dict[str, Any]]:
        lo_ns = (w_start - 5 * MINUTE) * 1_000_000
        hi_ns = (w_end + tail_min * MINUTE) * 1_000_000
        return [e for e in entries if lo_ns <= gate.parse_utc_ns(e["timestamp"]) <= hi_ns]

    # Reviewer's case: pass over 1 s at 11:20:10 (in snapshot at 11:20:15) and
    # second pass over 1 s at 11:40.
    reviewer_timeline = [
        _pass_entry(NODES[0], "p1", started, a0_ms - 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "p1", started, a1_p_ms + 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "p1", started, t_111950, added={"le_5ms": 350}),
        _pass_entry(NODES[0], "p1", started, t_112015, added={"le_5ms": 350, "gt_1s": 1}),
        _pass_entry(NODES[0], "p1", started, b1_p_ms + 30_000, added={"le_5ms": 350, "gt_1s": 1}),
        _pass_entry(NODES[0], "p1", started, t_1140, added={"le_5ms": 600, "gt_1s": 2}),
        _pass_entry(NODES[0], "p1", started, hour3_ms - 30_000, added={"le_5ms": 849, "gt_1s": 2}),
        _pass_entry(NODES[0], "p1", started, hour3_ms + 30_000, added={"le_5ms": 849, "gt_1s": 2}),
        _settle_entry(NODES[0], "p1", a0_ms - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "p1", t_111950, totals={"arrived": 350, "same": 350}),
        _settle_entry(NODES[0], "p1", b1_p_ms + 30_000, totals={"arrived": 351, "same": 351}),
        _settle_entry(NODES[0], "p1", b1_p_ms + 5 * MINUTE + 30_000, totals={"arrived": 351, "same": 351}),
        _settle_entry(NODES[0], "p1", hour3_ms + 30_000, totals={"arrived": 851, "same": 851}),
        _pass_entry(NODES[1], "p2", started, a0_ms - 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[1], "p2", started, a1_p_ms + 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[1], "p2", started, t_111950, added={"le_5ms": 350}),
        _pass_entry(NODES[1], "p2", started, b1_p_ms + 30_000, added={"le_5ms": 350}),
        _pass_entry(NODES[1], "p2", started, hour3_ms - 30_000, added={"le_5ms": 850}),
        _pass_entry(NODES[1], "p2", started, hour3_ms + 30_000, added={"le_5ms": 850}),
        _settle_entry(NODES[1], "p2", a0_ms - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[1], "p2", t_111950, totals={"arrived": 350, "same": 350}),
        _settle_entry(NODES[1], "p2", b1_p_ms + 30_000, totals={"arrived": 350, "same": 350}),
        _settle_entry(NODES[1], "p2", b1_p_ms + 5 * MINUTE + 30_000, totals={"arrived": 350, "same": 350}),
        _settle_entry(NODES[1], "p2", hour3_ms + 30_000, totals={"arrived": 850, "same": 850}),
    ]
    w5_close_j = slice_journal(reviewer_timeline, a0_ms, b1_p_ms, tail_min=7)
    w50_rev_j = slice_journal(reviewer_timeline, b0_ms, hour3_ms)

    # Weight 5 closes cleanly (sees 1 wide pass over 1 s) and emits next_weight
    # and next_applied.
    rc_w5, out_w5, err_w5 = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        configured_weight=50,
        closing=True,
        scope="pool",
        applied=a_spec,
        next_applied=b_spec,
        previous_end=a1_p_iso,
        handoff=a_handoff_w5,
        edge_lb=[],
        other_lb=[],
        journal=w5_close_j,
    )
    assert rc_w5 == 0 and out_w5 is not None, err_w5
    assert out_w5["end"] == b1_p_iso
    assert out_w5["next_weight"] == 50
    assert out_w5["next_applied"] == [b0_iso, b1_iso]
    assert out_w5["handoff"] == {"weight": 5, "applied": [a0_iso, a1_iso]}
    assert out_w5["totals"]["over_1s"] == 1

    # Closing weight 1 reports next_weight 5 without handoff flags; closing
    # weight 50 requires its handoff flags and reports next_weight 100.
    close_nw_j = _steady_journal(
        500, 500, start_ms=a0_ms, end_ms=b1_p_ms, narrow_start_ms=a1_p_ms, narrow_end_ms=b0_ms, compare_close=True
    )
    rc_w50_no_ho, out_w50_no_ho, err_w50_no_ho = _run_gate(
        tmp_path,
        capsys,
        weight=50,
        configured_weight=100,
        closing=True,
        scope="pool",
        applied=a_spec,
        next_applied=b_spec,
        edge_lb=[],
        other_lb=[],
        journal=close_nw_j,
    )
    assert rc_w50_no_ho == 2 and out_w50_no_ho is None
    assert "--previous-end" in err_w50_no_ho and "--handoff" in err_w50_no_ho

    for close_w, next_w in ((1, 5), (50, 100)):
        rc_nw, out_nw, err_nw = _run_gate(
            tmp_path,
            capsys,
            weight=close_w,
            configured_weight=next_w,
            closing=True,
            scope="pool",
            applied=a_spec,
            next_applied=b_spec,
            previous_end=a1_p_iso if close_w > 1 else None,
            handoff=f"{close_w},{a_spec}" if close_w > 1 else None,
            edge_lb=[],
            other_lb=[],
            journal=close_nw_j,
        )
        assert rc_nw == 0 and out_nw is not None, (close_w, err_nw)
        assert out_nw["next_weight"] == next_w

    # Reviewer's mistaken weight 50 read (--applied 11:20:20,11:20:30) agrees
    # with --previous-end 11:25:30 but is refused by --handoff 50,11:20:00,11:20:30.
    rc_wrong, out_wrong, err_wrong = _run_gate(
        tmp_path,
        capsys,
        weight=50,
        scope="pool",
        applied=wrong_b_spec,
        end=hour3_iso,
        previous_end=b1_p_iso,
        handoff=b_handoff_w50,
        edge_lb=[],
        other_lb=[],
        journal=w50_rev_j,
    )
    assert rc_wrong == 2 and out_wrong is None and "--handoff" in err_wrong

    # The same reads with the right --applied 11:20:00,11:20:30 are accepted and
    # catch both >1s passes (not exit 0).
    rc_right, out_right, err_right = _run_gate(
        tmp_path,
        capsys,
        weight=50,
        scope="pool",
        applied=b_spec,
        end=hour3_iso,
        previous_end=b1_p_iso,
        handoff=b_handoff_w50,
        edge_lb=[],
        other_lb=[],
        journal=w50_rev_j,
    )
    assert rc_right == 3 and out_right is not None, err_right
    assert "next_weight" not in out_right
    assert out_right["handoff"] == {"weight": 50, "applied": [b0_iso, b1_iso]}
    assert out_right["totals"]["over_1s"] == 2
    assert out_right["totals"]["narrow_over_1s"] == 1
    assert out_right["gates"]["added"]["state"] == "not_met"

    # Clean weight 50 pool with right --applied and matching --handoff (including
    # equivalent +00:00 / .000Z formatting) exits 0.
    clean_w50_j = _steady_journal(
        500, 500, start_ms=b0_ms, end_ms=hour3_ms, narrow_start_ms=b1_p_ms, narrow_end_ms=hour3_ms
    )
    for ok_handoff in (b_handoff_w50, "50,2026-12-22T11:20:00+00:00,2026-12-22T11:20:30.000Z"):
        rc_ok, out_ok, err_ok = _run_gate(
            tmp_path,
            capsys,
            weight=50,
            scope="pool",
            applied=b_spec,
            end=hour3_iso,
            previous_end=b1_p_iso,
            handoff=ok_handoff,
            edge_lb=[],
            other_lb=[],
            journal=clean_w50_j,
        )
        assert rc_ok == 0 and out_ok is not None, (ok_handoff, err_ok)
        assert "next_weight" not in out_ok
        assert out_ok["handoff"] == {"weight": 50, "applied": ok_handoff.split(",")[1:]}

    # Round 16 cases: files from a closing read reused at another weight than
    # the one it handed to are refused.
    # 1. Stale weight 5 files (5,A0,A1 and A1+5m) with weight 5's 1,000 passes
    # reused when reading weight 50's pool must be refused instead of qualifying.
    w5_1000_j = _steady_journal(
        500, 500, start_ms=a0_ms, end_ms=hour3_ms, narrow_start_ms=a1_p_ms, narrow_end_ms=hour3_ms
    )
    rc_stale_w5, out_stale_w5, err_stale_w5 = _run_gate(
        tmp_path,
        capsys,
        weight=50,
        configured_weight=50,
        scope="pool",
        applied=a_spec,
        end=hour3_iso,
        previous_end=a1_p_iso,
        handoff=a_handoff_w5,
        edge_lb=[],
        other_lb=[],
        journal=w5_1000_j,
    )
    assert rc_stale_w5 == 2 and out_stale_w5 is None
    assert "--handoff" in err_stale_w5 and "--weight" in err_stale_w5

    # 2. Files from weight 5's closing read (50,B0,B1 and B1+5m) reused for
    # weight 100 or weight 5 are refused, while weight 50 is accepted.
    for other_weight in (5, 100):
        rc_ow, out_ow, err_ow = _run_gate(
            tmp_path,
            capsys,
            weight=other_weight,
            configured_weight=other_weight,
            scope="pool",
            applied=b_spec,
            end=hour3_iso,
            previous_end=b1_p_iso,
            handoff=b_handoff_w50,
            edge_lb=[],
            other_lb=[],
            journal=clean_w50_j,
        )
        assert rc_ow == 2 and out_ow is None, other_weight
        assert "--handoff" in err_ow and "--weight" in err_ow, other_weight

    # Any other whole-number weight that does not equal --weight is also refused.
    for wrong_weight in (0, 1, 25, 999):
        rc_ww, out_ww, err_ww = _run_gate(
            tmp_path,
            capsys,
            weight=50,
            scope="pool",
            applied=b_spec,
            end=hour3_iso,
            previous_end=b1_p_iso,
            handoff=f"{wrong_weight},{b_spec}",
            edge_lb=[],
            other_lb=[],
            journal=clean_w50_j,
        )
        assert rc_ww == 2 and out_ww is None and "--handoff" in err_ww, wrong_weight

    # Mismatch in either timestamp (A0 or A1, down to 1 ms) is refused even when
    # --previous-end matches A1 + 5 minutes.
    for bad_applied in (
        "2026-12-22T11:19:59.999Z,2026-12-22T11:20:30Z",
        "2026-12-22T11:20:00.001Z,2026-12-22T11:20:30Z",
        "2026-12-22T11:20:00Z,2026-12-22T11:20:29.999Z",
        "2026-12-22T11:20:00Z,2026-12-22T11:20:30.001Z",
        "2026-12-22T11:20:00Z,2026-12-22T11:20:40Z",
        "2026-12-22T11:20:10Z,2026-12-22T11:20:40Z",
    ):
        bad_a1_p = gate.format_utc_ms(gate.parse_utc_ms(bad_applied.split(",")[1]) + 5 * MINUTE)
        rc_m, out_m, err_m = _run_gate(
            tmp_path,
            capsys,
            weight=50,
            scope="pool",
            applied=bad_applied,
            end=hour3_iso,
            previous_end=bad_a1_p,
            handoff=b_handoff_w50,
            edge_lb=[],
            other_lb=[],
            journal=clean_w50_j,
        )
        assert rc_m == 2 and out_m is None and "--handoff" in err_m, bad_applied

    # Malformed or out-of-order --handoff is refused (with matching --previous-end
    # so the refusal comes from --handoff parsing).
    malformed_handoffs: tuple[tuple[str, str], ...] = (
        ("", "WEIGHT,START,END"),
        ("50", "WEIGHT,START,END"),
        (b_spec, "WEIGHT,START,END"),
        (f"50,{b0_iso}", "WEIGHT,START,END"),
        (f"50,{b0_iso},{b1_iso},{b1_iso}", "WEIGHT,START,END"),
        (f"50,{b0_iso},{b1_iso},extra", "WEIGHT,START,END"),
        (f",{b0_iso},{b1_iso}", "whole number"),
        (f"50.0,{b0_iso},{b1_iso}", "whole number"),
        (f"-50,{b0_iso},{b1_iso}", "whole number"),
        (f"+50,{b0_iso},{b1_iso}", "whole number"),
        (f" 50,{b0_iso},{b1_iso}", "whole number"),
        (f"50 ,{b0_iso},{b1_iso}", "whole number"),
        (f"5_0,{b0_iso},{b1_iso}", "whole number"),
        (f"050,{b0_iso},{b1_iso}", "whole number"),
        (f"fifty,{b0_iso},{b1_iso}", "whole number"),
        (f"\u0665\u0660,{b0_iso},{b1_iso}", "whole number"),
        (f"50, {b0_iso},{b1_iso}", "UTC ISO time"),
        (f"50,{b0_iso}, {b1_iso}", "UTC ISO time"),
        (f"50,not-a-time,{b1_iso}", "UTC ISO time"),
        ("50,2026-12-22T11:20:00+02:00,2026-12-22T11:20:30+02:00", "UTC ISO time"),
        (f"50,{b1_iso},{b0_iso}", "before start"),
        ("50,2026-12-22T11:20:30Z,2026-12-22T11:20:29.999Z", "before start"),
    )
    for bad_handoff, expected_err in malformed_handoffs:
        rc_bh, out_bh, err_bh = _run_gate(
            tmp_path,
            capsys,
            weight=50,
            scope="pool",
            applied=b_spec,
            end=hour3_iso,
            previous_end=b1_p_iso,
            extra_args=[f"--handoff={bad_handoff}"],
            edge_lb=[],
            other_lb=[],
            journal=clean_w50_j,
        )
        assert rc_bh == 2 and out_bh is None and expected_err in err_bh, (bad_handoff, err_bh)

    # Passing a leading-dash weight as a separate token also exits 2.
    with pytest.raises(SystemExit) as neg_exc:
        _run_gate(
            tmp_path,
            capsys,
            weight=50,
            scope="pool",
            applied=b_spec,
            end=hour3_iso,
            previous_end=b1_p_iso,
            handoff=f"-50,{b0_iso},{b1_iso}",
            edge_lb=[],
            other_lb=[],
            journal=clean_w50_j,
        )
    assert neg_exc.value.code == 2

    # --handoff is refused on hour scope, weight 0, weight 1, restarted pools
    # (--start), and on a closing read whose --applied or --weight disagrees.
    disallowed_calls: list[tuple[str, dict[str, Any]]] = [
        ("hour_scope", {"weight": 50, "scope": "hour", "start": START_ISO, "end": END_ISO, "handoff": b_handoff_w50}),
        (
            "weight_0",
            {
                "weight": 0,
                "scope": "pool",
                "start": START_ISO,
                "end": END_ISO,
                "previous_end": START_ISO,
                "handoff": f"0,{b_spec}",
            },
        ),
        (
            "weight_1",
            {
                "weight": 1,
                "scope": "pool",
                "applied": b_spec,
                "end": hour3_iso,
                "previous_end": b1_p_iso,
                "handoff": f"1,{b_spec}",
            },
        ),
        (
            "restarted_pool",
            {
                "weight": 50,
                "scope": "pool",
                "start": START_ISO,
                "end": END_ISO,
                "previous_end": START_ISO,
                "handoff": b_handoff_w50,
            },
        ),
        (
            "closing_mismatch",
            {
                "weight": 5,
                "configured_weight": 50,
                "closing": True,
                "scope": "pool",
                "applied": "2026-12-22T10:20:10Z,2026-12-22T10:20:30Z",
                "next_applied": b_spec,
                "previous_end": a1_p_iso,
                "handoff": a_handoff_w5,
                "journal": w5_close_j,
            },
        ),
        (
            "closing_wrong_weight",
            {
                "weight": 5,
                "configured_weight": 50,
                "closing": True,
                "scope": "pool",
                "applied": a_spec,
                "next_applied": b_spec,
                "previous_end": a1_p_iso,
                "handoff": f"50,{a_spec}",
                "journal": w5_close_j,
            },
        ),
    ]
    for label, kwargs in disallowed_calls:
        rc_d, out_d, _ = _run_gate(tmp_path, capsys, edge_lb=[], other_lb=[], **kwargs)
        assert rc_d == 2 and out_d is None, label

    # Runbook commands for a handoff: extract both bash blocks from Step 5 and
    # run them end to end.
    bash = shutil.which("bash") or "/bin/bash"
    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    blocks = [textwrap.dedent(b) for b in re.findall(r"```bash\n(.*?)```", step5, flags=re.S)]
    closing_block = next(b for b in blocks if "--closing --next-applied" in b)
    pool_block = next(b for b in blocks if "--handoff" in b and "--closing" not in b)
    assert "$HOME/.tr-settle-weight/handoff.txt" in closing_block and "$HOME/.tr-settle-weight/handoff.txt" in pool_block
    assert "$HOME/.tr-settle-weight/last_pool_end.txt" in closing_block
    assert "$HOME/.tr-settle-weight/last_pool_end.txt" in pool_block
    assert "$HOME/.tr-settle-weight/last_hour_end.txt" in pool_block
    assert not re.search(r"\bPOOL_END\b", pool_block) and not re.search(r"\bPOOL_END\b", step5)
    assert '--ramp "$(cat "$HOME/.tr-settle-weight/ramp.txt")"' in closing_block
    assert '--ramp "$(cat "$HOME/.tr-settle-weight/ramp.txt")"' in pool_block

    work = tmp_path / "runbook_handoff"
    work.mkdir()
    state = work / ".tr-settle-weight"
    state.mkdir()
    sbin = work / "bin"
    sbin.mkdir()
    (sbin / "python3").symlink_to(sys.executable)
    for h_iso in ("2026-12-22T10:00:00Z", "2026-12-22T11:00:00Z", "2026-12-22T12:00:00Z"):
        tag = h_iso.replace(":", "")
        (state / f"edge_lb_{tag}.json").write_text(
            json.dumps(_wrap_lb(h_iso, [], backend=gate.EDGE_BACKEND)), encoding="utf-8"
        )
        (state / f"other_lb_{tag}.json").write_text(
            json.dumps(_wrap_lb(h_iso, [], backend=gate.OTHER_BACKEND)), encoding="utf-8"
        )
    (state / "configured_weight.txt").write_text("50\n", encoding="utf-8")
    (state / "last_hour_end.txt").write_text("2026-12-22T13:00:00Z\n", encoding="utf-8")
    (state / "ramp.txt").write_text("2026-12-22T09:20:00Z,2026-12-22T09:20:30Z\n", encoding="utf-8")
    j_w5_path = work / "journal_w5.json"
    j_w5_1000_path = work / "journal_w5_1000.json"
    j_w50_rev_path = work / "journal_w50_rev.json"
    j_w50_clean_path = work / "journal_w50_clean.json"
    j_w5_miss_path = work / "journal_w5_miss.json"
    j_w5_path.write_text(json.dumps(w5_close_j), encoding="utf-8")
    j_w5_1000_path.write_text(json.dumps(w5_1000_j), encoding="utf-8")
    j_w50_rev_path.write_text(json.dumps(w50_rev_j), encoding="utf-8")
    j_w50_clean_path.write_text(json.dumps(clean_w50_j), encoding="utf-8")
    j_w5_miss_path.write_text(
        json.dumps(
            _steady_journal(
                250,
                250,
                added_n1={"le_5ms": 248, "gt_1s": 2},
                start_ms=a0_ms,
                end_ms=b1_p_ms,
                narrow_start_ms=a1_p_ms,
                narrow_end_ms=b0_ms,
                compare_close=True,
            )
        ),
        encoding="utf-8",
    )
    base_env = {**os.environ, "HOME": str(work), "PATH": f"{sbin}:{os.environ['PATH']}"}

    # Missing handoff.txt fails closed on both closing and pool blocks.
    res_no_ho = subprocess.run(  # noqa: S603
        [bash, "-c", closing_block],
        cwd=ROOT,
        env={**base_env, "JOURNAL_OUT": str(j_w5_path)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_no_ho.returncode != 0 and res_no_ho.stdout == ""

    res_pool_no_ho = subprocess.run(  # noqa: S603
        [bash, "-c", pool_block],
        cwd=ROOT,
        env={**base_env, "JOURNAL_OUT": str(j_w50_clean_path)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_pool_no_ho.returncode != 0 and res_pool_no_ho.stdout == ""

    # Seed weight 5's prior handoff files; a missed closing read exits 1 and
    # leaves both files untouched.
    (state / "last_pool_end.txt").write_text(f"{a1_p_iso}\n", encoding="utf-8")
    (state / "handoff.txt").write_text(f"{a_handoff_w5}\n", encoding="utf-8")
    res_close_miss = subprocess.run(  # noqa: S603
        [bash, "-c", closing_block],
        cwd=ROOT,
        env={**base_env, "JOURNAL_OUT": str(j_w5_miss_path)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_close_miss.returncode == 1
    assert json.loads(res_close_miss.stdout)["gates"]["added"]["state"] == "missed"
    assert (state / "last_pool_end.txt").read_text(encoding="utf-8").strip() == a1_p_iso
    assert (state / "handoff.txt").read_text(encoding="utf-8").strip() == a_handoff_w5

    # Round 16 via runbook pool block: before weight 5 closes, stale weight 5
    # files (5,A0,A1) and APPLIED=A0,A1 cannot qualify weight 50.
    res_pool_stale = subprocess.run(  # noqa: S603
        [bash, "-c", pool_block],
        cwd=ROOT,
        env={
            **base_env,
            "WEIGHT": "50",
            "APPLIED": a_spec,
            "HOURS": "2026-12-22T10:00:00Z 2026-12-22T11:00:00Z 2026-12-22T12:00:00Z",
            "JOURNAL_OUT": str(j_w5_1000_path),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_pool_stale.returncode == 2 and res_pool_stale.stdout == ""
    assert "--handoff" in res_pool_stale.stderr and "--weight" in res_pool_stale.stderr

    # Passing weight 5 closing read exits 0 and writes last_pool_end.txt and
    # handoff.txt (next_weight,B0,B1) from the closing report.
    res_close_ok = subprocess.run(  # noqa: S603
        [bash, "-c", closing_block],
        cwd=ROOT,
        env={**base_env, "JOURNAL_OUT": str(j_w5_path)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_close_ok.returncode == 0, res_close_ok.stdout + res_close_ok.stderr
    close_ok_out = json.loads(res_close_ok.stdout)
    assert close_ok_out["next_weight"] == 50
    assert close_ok_out["next_applied"] == [b0_iso, b1_iso]
    assert (state / "last_pool_end.txt").read_text(encoding="utf-8").strip() == b1_p_iso
    assert (state / "handoff.txt").read_text(encoding="utf-8").strip() == b_handoff_w50

    # Round 16 via runbook pool block: reusing weight 5's closing files
    # (50,B0,B1) at weight 100 or weight 5 is refused (exit 2).
    for wrong_w in ("5", "100"):
        (state / "configured_weight.txt").write_text(f"{wrong_w}\n", encoding="utf-8")
        res_pool_ww = subprocess.run(  # noqa: S603
            [bash, "-c", pool_block],
            cwd=ROOT,
            env={
                **base_env,
                "WEIGHT": wrong_w,
                "JOURNAL_OUT": str(j_w50_clean_path),
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_pool_ww.returncode == 2 and res_pool_ww.stdout == "", wrong_w
        assert "--handoff" in res_pool_ww.stderr and "--weight" in res_pool_ww.stderr, wrong_w
    (state / "configured_weight.txt").write_text("50\n", encoding="utf-8")

    # Weight 50 pool block with the reviewer's mistaken APPLIED is refused (exit 2).
    res_pool_wrong = subprocess.run(  # noqa: S603
        [bash, "-c", pool_block],
        cwd=ROOT,
        env={
            **base_env,
            "APPLIED": wrong_b_spec,
            "JOURNAL_OUT": str(j_w50_rev_path),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_pool_wrong.returncode == 2 and res_pool_wrong.stdout == ""
    assert "--handoff" in res_pool_wrong.stderr

    # Weight 50 pool block with the right APPLIED catches both >1s passes (exit 3)
    # and exits 0 on the clean journal.
    res_pool_rev = subprocess.run(  # noqa: S603
        [bash, "-c", pool_block],
        cwd=ROOT,
        env={**base_env, "JOURNAL_OUT": str(j_w50_rev_path)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_pool_rev.returncode == 3, res_pool_rev.stdout + res_pool_rev.stderr
    rev_out = json.loads(res_pool_rev.stdout)
    assert rev_out["handoff"] == {"weight": 50, "applied": [b0_iso, b1_iso]}
    assert rev_out["totals"]["over_1s"] == 2

    res_pool_clean = subprocess.run(  # noqa: S603
        [bash, "-c", pool_block],
        cwd=ROOT,
        env={**base_env, "JOURNAL_OUT": str(j_w50_clean_path)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_pool_clean.returncode == 0, res_pool_clean.stdout + res_pool_clean.stderr
    clean_out = json.loads(res_pool_clean.stdout)
    assert clean_out["handoff"] == {"weight": 50, "applied": [b0_iso, b1_iso]}
    assert clean_out["previous_end"] == b1_p_iso

    # Removed overrides (HANDOFF_OUT, LAST_POOL_END_OUT, RAMP_OUT,
    # LAST_HOUR_END_OUT, CONFIGURED_WEIGHT_OUT, WAY_BACK_OUT) are ignored:
    # every block uses the fixed files under $HOME/.tr-settle-weight.
    (state / "last_pool_end.txt").write_text(f"{a1_p_iso}\n", encoding="utf-8")
    (state / "handoff.txt").write_text(f"{a_handoff_w5}\n", encoding="utf-8")
    ignored_override_env = {
        **base_env,
        "LAST_POOL_END_OUT": str(work / "custom_end.txt"),
        "HANDOFF_OUT": str(work / "custom_handoff.txt"),
        "RAMP_OUT": str(work / "custom_ramp.txt"),
        "LAST_HOUR_END_OUT": str(work / "custom_hour_end.txt"),
        "CONFIGURED_WEIGHT_OUT": str(work / "custom_cw.txt"),
        "WAY_BACK_OUT": str(work / "custom_way_back.txt"),
    }
    res_c_close = subprocess.run(  # noqa: S603
        [bash, "-c", closing_block],
        cwd=ROOT,
        env={**ignored_override_env, "JOURNAL_OUT": str(j_w5_path)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_c_close.returncode == 0, res_c_close.stdout + res_c_close.stderr
    assert (state / "last_pool_end.txt").read_text(encoding="utf-8").strip() == b1_p_iso
    assert (state / "handoff.txt").read_text(encoding="utf-8").strip() == b_handoff_w50
    assert not (work / "custom_end.txt").exists()
    assert not (work / "custom_handoff.txt").exists()
    res_c_pool = subprocess.run(  # noqa: S603
        [bash, "-c", pool_block],
        cwd=ROOT,
        env={**ignored_override_env, "JOURNAL_OUT": str(j_w50_clean_path)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_c_pool.returncode == 0, res_c_pool.stdout + res_c_pool.stderr

    # Missing ramp.txt fails closed on both closing and pool blocks without
    # modifying last_pool_end.txt or handoff.txt.
    ramp_block = next(
        b for b in blocks if "$HOME/.tr-settle-weight/ramp.txt" in b and "--scope pool" not in b
    )
    step6 = doc[doc.index("### 6. The way back") : doc.index("## Turning the edge policy")]
    step6_blocks = [textwrap.dedent(b) for b in re.findall(r"```bash\n(.*?)```", step6, flags=re.S)]
    cleanup_block = next(
        b for b in step6_blocks
        if "$HOME/.tr-settle-weight/ramp.txt" in b and "$HOME/.tr-settle-weight/handoff.txt" in b
    )
    assert "rm -f" in cleanup_block

    (state / "ramp.txt").unlink()
    (state / "last_pool_end.txt").write_text(f"{a1_p_iso}\n", encoding="utf-8")
    (state / "handoff.txt").write_text(f"{a_handoff_w5}\n", encoding="utf-8")
    for block_cmd, j_path_item in ((closing_block, j_w5_path), (pool_block, j_w50_clean_path)):
        res_no_ramp = subprocess.run(  # noqa: S603
            [bash, "-c", block_cmd],
            cwd=ROOT,
            env={**base_env, "JOURNAL_OUT": str(j_path_item)},
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_no_ramp.returncode != 0 and res_no_ramp.stdout == "", j_path_item
    assert (state / "last_pool_end.txt").read_text(encoding="utf-8").strip() == a1_p_iso
    assert (state / "handoff.txt").read_text(encoding="utf-8").strip() == a_handoff_w5

    # Step 5's ramp-record block writes $HOME/.tr-settle-weight/ramp.txt atomically
    # and feeds closing and pool blocks; an unset, malformed or empty RAMP exits
    # nonzero without writing, so no example value is ever recorded.
    unset_env = {k: v for k, v in base_env.items() if k != "RAMP"}
    res_unset_ramp = subprocess.run(  # noqa: S603
        [bash, "-c", ramp_block],
        cwd=ROOT,
        env=unset_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_unset_ramp.returncode != 0 and not (state / "ramp.txt").exists()
    for bad_ramp_val in ("", "2026-12-22T09:20:30Z,2026-12-22T09:20:00Z"):
        res_bad_ramp = subprocess.run(  # noqa: S603
            [bash, "-c", ramp_block],
            cwd=ROOT,
            env={**base_env, "RAMP": bad_ramp_val},
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_bad_ramp.returncode != 0 and not (state / "ramp.txt").exists(), bad_ramp_val

    # A ramp.txt from a later ramp refuses both closing and pool blocks with
    # exit 2 without touching last_pool_end.txt or handoff.txt.
    res_later_ramp = subprocess.run(  # noqa: S603
        [bash, "-c", ramp_block],
        cwd=ROOT,
        env={**base_env, "RAMP": "2026-12-22T12:00:00Z,2026-12-22T12:00:30Z"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_later_ramp.returncode == 0, res_later_ramp.stdout + res_later_ramp.stderr
    for block_cmd, j_path_item in ((closing_block, j_w5_path), (pool_block, j_w50_clean_path)):
        res_predate = subprocess.run(  # noqa: S603
            [bash, "-c", block_cmd],
            cwd=ROOT,
            env={**base_env, "JOURNAL_OUT": str(j_path_item)},
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_predate.returncode == 2 and res_predate.stdout == "", (j_path_item, res_predate.stderr)
        assert "--ramp" in res_predate.stderr, (j_path_item, res_predate.stderr)
    assert (state / "last_pool_end.txt").read_text(encoding="utf-8").strip() == a1_p_iso
    assert (state / "handoff.txt").read_text(encoding="utf-8").strip() == a_handoff_w5

    res_write_ramp = subprocess.run(  # noqa: S603
        [bash, "-c", ramp_block],
        cwd=ROOT,
        env={**base_env, "RAMP": "2026-12-22T09:20:00Z,2026-12-22T09:20:30Z"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_write_ramp.returncode == 0, res_write_ramp.stdout + res_write_ramp.stderr
    assert (state / "ramp.txt").read_text(encoding="utf-8").strip() == "2026-12-22T09:20:00Z,2026-12-22T09:20:30Z"

    res_ramp_close = subprocess.run(  # noqa: S603
        [bash, "-c", closing_block],
        cwd=ROOT,
        env={**base_env, "JOURNAL_OUT": str(j_w5_path)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_ramp_close.returncode == 0, res_ramp_close.stdout + res_ramp_close.stderr
    assert json.loads(res_ramp_close.stdout)["ramp"] == ["2026-12-22T09:20:00Z", "2026-12-22T09:20:30Z"]

    res_ramp_pool = subprocess.run(  # noqa: S603
        [bash, "-c", pool_block],
        cwd=ROOT,
        env={**base_env, "JOURNAL_OUT": str(j_w50_clean_path)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_ramp_pool.returncode == 0, res_ramp_pool.stdout + res_ramp_pool.stderr
    assert json.loads(res_ramp_pool.stdout)["ramp"] == ["2026-12-22T09:20:00Z", "2026-12-22T09:20:30Z"]

    # Step 6's cleanup writes way_back.txt, removes ramp.txt, handoff.txt,
    # last_hour_end.txt, and last_pool_end.txt, and unsets RAMP, after which
    # pool, closing, and stale ramp-record blocks fail closed.
    res_clean = subprocess.run(  # noqa: S603
        [bash, "-c", cleanup_block],
        cwd=ROOT,
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_clean.returncode == 0, res_clean.stdout + res_clean.stderr
    assert not (state / "ramp.txt").exists()
    assert not (state / "handoff.txt").exists()
    assert not (state / "last_hour_end.txt").exists()
    assert not (state / "last_pool_end.txt").exists()
    assert not (state / "configured_weight.txt").exists()
    wb_written = (state / "way_back.txt").read_text(encoding="utf-8").strip()
    assert re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", wb_written)
    gate.parse_utc_ms(wb_written)
    # Running cleanup again when already absent still exits 0 and refreshes way_back.txt.
    res_clean_again = subprocess.run(  # noqa: S603
        [bash, "-c", cleanup_block],
        cwd=ROOT,
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_clean_again.returncode == 0
    wb_written = (state / "way_back.txt").read_text(encoding="utf-8").strip()
    assert re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", wb_written)
    gate.parse_utc_ms(wb_written)

    for block_cmd, j_path_item in ((closing_block, j_w5_path), (pool_block, j_w50_clean_path)):
        res_after_way_back = subprocess.run(  # noqa: S603
            [bash, "-c", block_cmd],
            cwd=ROOT,
            env={**base_env, "JOURNAL_OUT": str(j_path_item)},
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_after_way_back.returncode != 0 and res_after_way_back.stdout == "", j_path_item

    # Re-running the ramp record with the old RAMP after way_back.txt exists
    # refuses and writes nothing, even when old override env vars are set.
    res_stale_ramp = subprocess.run(  # noqa: S603
        [bash, "-c", ramp_block],
        cwd=ROOT,
        env={**ignored_override_env, "RAMP": "2026-12-22T09:20:00Z,2026-12-22T09:20:30Z"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_stale_ramp.returncode != 0
    assert not (state / "ramp.txt").exists()
    assert not (work / "custom_ramp.txt").exists()
    assert "way_back.txt" in res_stale_ramp.stderr and wb_written in res_stale_ramp.stderr

    # Even if earlier ramp, handoff, configured_weight, and checkpoint files are
    # restored in $HOME/.tr-settle-weight, both pool and closing reads pass
    # --way-back $HOME/.tr-settle-weight/way_back.txt and refuse them (exit 2,
    # naming both times).
    (state / "configured_weight.txt").write_text("50\n", encoding="utf-8")
    (state / "ramp.txt").write_text("2026-12-22T09:20:00Z,2026-12-22T09:20:30Z\n", encoding="utf-8")
    (state / "last_hour_end.txt").write_text("2026-12-22T13:00:00Z\n", encoding="utf-8")
    (state / "last_pool_end.txt").write_text(f"{b1_p_iso}\n", encoding="utf-8")
    (state / "handoff.txt").write_text(f"{b_handoff_w50}\n", encoding="utf-8")
    res_old_pool = subprocess.run(  # noqa: S603
        [bash, "-c", pool_block],
        cwd=ROOT,
        env={**ignored_override_env, "JOURNAL_OUT": str(j_w50_clean_path)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_old_pool.returncode == 2 and res_old_pool.stdout == ""
    assert "2026-12-22T09:20:00Z" in res_old_pool.stderr and wb_written in res_old_pool.stderr

    (state / "last_pool_end.txt").write_text(f"{a1_p_iso}\n", encoding="utf-8")
    (state / "handoff.txt").write_text(f"{a_handoff_w5}\n", encoding="utf-8")
    res_old_close = subprocess.run(  # noqa: S603
        [bash, "-c", closing_block],
        cwd=ROOT,
        env={**ignored_override_env, "JOURNAL_OUT": str(j_w5_path)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_old_close.returncode == 2 and res_old_close.stdout == ""
    assert "2026-12-22T09:20:00Z" in res_old_close.stderr and wb_written in res_old_close.stderr

    # Step 6 cleanup ignores removed override vars, writing way_back.txt and
    # removing ramp.txt, handoff.txt, last_hour_end.txt, and last_pool_end.txt
    # inside $HOME/.tr-settle-weight.
    res_custom_clean = subprocess.run(  # noqa: S603
        [bash, "-c", cleanup_block],
        cwd=ROOT,
        env=ignored_override_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_custom_clean.returncode == 0
    assert not (state / "ramp.txt").exists()
    assert not (state / "handoff.txt").exists()
    assert not (state / "last_hour_end.txt").exists()
    assert not (state / "last_pool_end.txt").exists()
    assert not (state / "configured_weight.txt").exists()
    assert not (work / "custom_way_back.txt").exists()
    assert (state / "way_back.txt").exists()


def test_step_5_uses_one_lb_file_name_and_never_names_overrides(tmp_path: Path) -> None:
    """Every command in step 5 writes and reads $HOME/.tr-settle-weight/edge_lb_${tag}.json
    and other_lb_${tag}.json, and no command or prose in step 5 names EDGE_LB_OUT
    or OTHER_LB_OUT."""
    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    blocks = [textwrap.dedent(b) for b in re.findall(r"```bash\n(.*?)```", step5, flags=re.S)]
    assert blocks

    for block in blocks:
        assert "EDGE_LB_OUT" not in block, block
        assert "OTHER_LB_OUT" not in block, block
    assert "EDGE_LB_OUT" not in step5
    assert "OTHER_LB_OUT" not in step5

    hourly_lb_block = next(
        b for b in blocks if 'mv "$work/edge_out.json" "$HOME/.tr-settle-weight/edge_lb_${tag}.json"' in b
    )
    hourly_eval_block = next(b for b in blocks if "--scope hour" in b and "settle_weight_gate.py" in b)
    closing_block = next(b for b in blocks if "--closing --next-applied" in b)
    pool_block = next(b for b in blocks if "--handoff" in b and "--closing" not in b)

    assert 'mv "$work/other_out.json" "$HOME/.tr-settle-weight/other_lb_${tag}.json"' in hourly_lb_block
    assert '--edge-lb "${hour}=$HOME/.tr-settle-weight/edge_lb_${tag}.json"' in hourly_eval_block
    assert '--other-lb "${hour}=$HOME/.tr-settle-weight/other_lb_${tag}.json"' in hourly_eval_block
    for block in (closing_block, pool_block):
        assert 'edge_args+=("${h}=$HOME/.tr-settle-weight/edge_lb_${tag}.json")' in block
        assert 'other_args+=("${h}=$HOME/.tr-settle-weight/other_lb_${tag}.json")' in block

    # With EDGE_LB_OUT and OTHER_LB_OUT set in the environment, the hourly
    # fetch still overwrites $HOME/.tr-settle-weight/edge_lb_${tag}.json and
    # other_lb_${tag}.json, so the pool read catches a later throttle instead
    # of reading an older file.
    bash = shutil.which("bash") or "/bin/bash"
    work = tmp_path / "one_lb_name"
    work.mkdir()
    state = work / ".tr-settle-weight"
    state.mkdir()
    sbin = work / "bin"
    sbin.mkdir()
    (sbin / "python3").symlink_to(sys.executable)

    a0_iso = "2026-12-22T11:20:00Z"
    a1_iso = "2026-12-22T11:20:30Z"
    a_spec = f"{a0_iso},{a1_iso}"
    a0_ms = gate.parse_utc_ms(a0_iso)
    a1_p_ms = gate.parse_utc_ms(a1_iso) + 5 * MINUTE
    a1_p_iso = gate.format_utc_ms(a1_p_ms)
    hour3_iso = "2026-12-22T13:00:00Z"
    hour3_ms = gate.parse_utc_ms(hour3_iso)

    tag_11 = "2026-12-22T110000Z"
    tag_12 = "2026-12-22T120000Z"
    # Seed older clean files at the fixed names.
    (state / f"edge_lb_{tag_11}.json").write_text(
        json.dumps(_wrap_lb(HOUR2_ISO, [], backend=gate.EDGE_BACKEND)), encoding="utf-8"
    )
    (state / f"other_lb_{tag_11}.json").write_text(
        json.dumps(_wrap_lb(HOUR2_ISO, [], backend=gate.OTHER_BACKEND)), encoding="utf-8"
    )
    (state / f"edge_lb_{tag_12}.json").write_text(
        json.dumps(_wrap_lb(HOUR2_END_ISO, [], backend=gate.EDGE_BACKEND)), encoding="utf-8"
    )
    (state / f"other_lb_{tag_12}.json").write_text(
        json.dumps(_wrap_lb(HOUR2_END_ISO, [], backend=gate.OTHER_BACKEND)), encoding="utf-8"
    )

    throttle = _lb(429, "0.010s", timestamp="2026-12-22T11:30:00Z")
    throttle_path = tmp_path / "throttle.json"
    throttle_path.write_text(json.dumps([throttle]), encoding="utf-8")
    (sbin / "gcloud").write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "query = sys.argv[3]\n"
        "if 'tr-fastpath-edge-backend' in query:\n"
        "    print(open(os.environ['THROTTLE_FILE'], encoding='utf-8').read())\n"
        "else:\n"
        "    print('[]')\n",
        encoding="utf-8",
    )
    (sbin / "gcloud").chmod(0o755)

    env = {
        **os.environ,
        "HOME": str(work),
        "PATH": f"{sbin}:{os.environ['PATH']}",
        "THROTTLE_FILE": str(throttle_path),
        "HOUR": HOUR2_ISO,
        "EDGE_LB_OUT": "custom_edge.json",
        "OTHER_LB_OUT": "custom_other.json",
    }
    res_fetch = subprocess.run([bash, "-c", hourly_lb_block], cwd=work, env=env, capture_output=True, text=True, check=False)  # noqa: S603
    assert res_fetch.returncode == 0, res_fetch.stdout + res_fetch.stderr
    assert not (work / "custom_edge.json").exists()
    assert not (work / "custom_other.json").exists()

    (state / "configured_weight.txt").write_text("50\n", encoding="utf-8")
    (state / "last_hour_end.txt").write_text(f"{hour3_iso}\n", encoding="utf-8")
    (state / "last_pool_end.txt").write_text(f"{a1_p_iso}\n", encoding="utf-8")
    (state / "handoff.txt").write_text(f"50,{a_spec}\n", encoding="utf-8")
    (state / "ramp.txt").write_text("2026-12-22T09:20:00Z,2026-12-22T09:20:30Z\n", encoding="utf-8")
    (state / "journal.json").write_text(
        json.dumps(
            _steady_journal(
                500, 500, start_ms=a0_ms, end_ms=hour3_ms, narrow_start_ms=a1_p_ms, narrow_end_ms=hour3_ms
            )
        ),
        encoding="utf-8",
    )
    res_pool = subprocess.run([bash, "-c", pool_block], cwd=ROOT, env=env, capture_output=True, text=True, check=False)  # noqa: S603
    assert res_pool.returncode == 4, res_pool.stdout + res_pool.stderr
    pool_out = json.loads(res_pool.stdout)
    assert pool_out["gates"]["hard"]["state"] == "stop"
    assert pool_out["edge_lb"]["throttled"] == 1


def test_lb_fetched_time_required_and_checked_against_read_end(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every LB file records fetched when its fetch began; any read (hourly,
    pool, or closing) refuses a file missing fetched or fetched earlier than
    five minutes after the earlier of the file's end and the read's end."""
    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    flat = " ".join(step5.split())
    assert (
        "Wait at least five minutes after the read's end (the wide end on a pool or closing read) "
        "before fetching load balancer logs for any read; each load balancer file records `fetched` "
        "when its fetch began, and the script refuses any file without `fetched` or fetched earlier "
        "than five minutes after the earlier of the file's end and the read's end."
    ) in flat

    a0_iso = "2026-12-22T10:20:00Z"
    a1_iso = "2026-12-22T10:20:30Z"
    a_spec = f"{a0_iso},{a1_iso}"
    a0_ms = gate.parse_utc_ms(a0_iso)
    a1_p_ms = gate.parse_utc_ms(a1_iso) + 5 * MINUTE
    a1_p_iso = gate.format_utc_ms(a1_p_ms)
    a_handoff = f"5,{a_spec}"

    b0_iso = "2026-12-22T11:20:00Z"
    b1_iso = "2026-12-22T11:20:30Z"
    b_spec = f"{b0_iso},{b1_iso}"
    b0_ms = gate.parse_utc_ms(b0_iso)
    b1_p_ms = gate.parse_utc_ms(b1_iso) + 5 * MINUTE
    b1_p_iso = gate.format_utc_ms(b1_p_ms)

    close_j = _steady_journal(
        250, 250, start_ms=a0_ms, end_ms=b1_p_ms, narrow_start_ms=a1_p_ms, narrow_end_ms=b0_ms, compare_close=True
    )
    close_j_path = tmp_path / "j_close_fetched.json"
    close_j_path.write_text(json.dumps(close_j), encoding="utf-8")

    def run_closing(
        label: str,
        *,
        h10_edge_f: Any = "2026-12-22T11:05:00Z",
        h10_other_f: Any = "2026-12-22T11:05:00Z",
        h11_edge_f: Any = "2026-12-22T11:30:30Z",
        h11_other_f: Any = "2026-12-22T11:30:30Z",
    ) -> tuple[int, str, str, dict[str, Path]]:
        sub = tmp_path / f"close_{label}"
        sub.mkdir()
        files: dict[str, Path] = {}
        for key, h_iso, backend, f_val in (
            ("e10", START_ISO, gate.EDGE_BACKEND, h10_edge_f),
            ("o10", START_ISO, gate.OTHER_BACKEND, h10_other_f),
            ("e11", HOUR2_ISO, gate.EDGE_BACKEND, h11_edge_f),
            ("o11", HOUR2_ISO, gate.OTHER_BACKEND, h11_other_f),
        ):
            obj = _wrap_lb(h_iso, [], backend=backend, fetched=None)
            if f_val is not None:
                obj["fetched"] = f_val
            p = sub / f"{key}.json"
            p.write_text(json.dumps(obj), encoding="utf-8")
            files[key] = p
        rc = gate.main([
            "--weight", "5", "--configured-weight", "50",
            "--applied", a_spec, "--closing", "--next-applied", b_spec,
            "--previous-end", a1_p_iso, "--handoff", a_handoff,
            "--ramp", "2026-12-22T09:20:00Z,2026-12-22T09:20:30Z",
            "--way-back", str(sub / "way_back.txt"),
            "--scope", "pool", "--nodes", ",".join(NODES),
            "--edge-lb", f"{START_ISO}={files['e10']}", f"{HOUR2_ISO}={files['e11']}",
            "--other-lb", f"{START_ISO}={files['o10']}", f"{HOUR2_ISO}={files['o11']}",
            "--journal", str(close_j_path),
        ])
        cap = capsys.readouterr()
        return rc, cap.out, cap.err, files

    # Round 17 case: closing read ending at 11:25:30 given 11:00 files fetched
    # at 11:25:00 (before 11:30:30) is refused and names the offending file.
    rc_r17, out_r17, err_r17, f_r17 = run_closing(
        "round17", h11_edge_f="2026-12-22T11:25:00Z", h11_other_f="2026-12-22T11:25:00Z"
    )
    assert rc_r17 == 2 and out_r17 == "" and str(f_r17["e11"]) in err_r17

    rc_r17_o, out_r17_o, err_r17_o, f_r17_o = run_closing(
        "round17_other", h11_other_f="2026-12-22T11:25:00Z"
    )
    assert rc_r17_o == 2 and out_r17_o == "" and str(f_r17_o["o11"]) in err_r17_o

    # Exact 5-minute boundary on closing read (11:30:30Z) and 1 ms earlier.
    for lbl, f_ok in (
        ("exact", "2026-12-22T11:30:30Z"),
        ("exact_ms", "2026-12-22T11:30:30.000Z"),
        ("exact_offset", "2026-12-22T11:30:30+00:00"),
    ):
        rc_ok, out_ok, err_ok, _ = run_closing(lbl, h11_edge_f=f_ok, h11_other_f=f_ok)
        assert rc_ok == 0 and json.loads(out_ok)["end"] == b1_p_iso, (lbl, err_ok)

    rc_1ms, out_1ms, err_1ms, f_1ms = run_closing("one_ms_early", h11_edge_f="2026-12-22T11:30:29.999Z")
    assert rc_1ms == 2 and out_1ms == "" and str(f_1ms["e11"]) in err_1ms

    # Earlier 10:00 file in the closing read uses min(11:00:00Z, 11:25:30Z) + 5m = 11:05:00Z.
    rc_h10_early, out_h10_early, err_h10_early, f_h10_early = run_closing(
        "h10_one_ms_early", h10_edge_f="2026-12-22T11:04:59.999Z"
    )
    assert rc_h10_early == 2 and out_h10_early == "" and str(f_h10_early["e10"]) in err_h10_early

    # Missing or malformed fetched field is refused and names the file.
    for lbl, bad_val in (
        ("missing_edge", None),
        ("null_fetched", "NULL"),
        ("int_fetched", 123),
        ("empty_fetched", ""),
        ("bad_str_fetched", "not-a-time"),
        ("non_utc_fetched", "2026-12-22T11:30:30+02:00"),
    ):
        sub = tmp_path / f"bad_f_{lbl}"
        sub.mkdir()
        e10 = sub / "e10.json"
        o10 = sub / "o10.json"
        e11 = sub / "e11.json"
        o11 = sub / "o11.json"
        e10.write_text(json.dumps(_wrap_lb(START_ISO, [], backend=gate.EDGE_BACKEND)), encoding="utf-8")
        o10.write_text(json.dumps(_wrap_lb(START_ISO, [], backend=gate.OTHER_BACKEND)), encoding="utf-8")
        o11.write_text(
            json.dumps(_wrap_lb(HOUR2_ISO, [], backend=gate.OTHER_BACKEND, fetched="2026-12-22T11:30:30Z")),
            encoding="utf-8",
        )
        bad_obj = _wrap_lb(HOUR2_ISO, [], backend=gate.EDGE_BACKEND, fetched=None)
        if bad_val == "NULL":
            bad_obj["fetched"] = None
        elif bad_val is not None:
            bad_obj["fetched"] = bad_val
        e11.write_text(json.dumps(bad_obj), encoding="utf-8")
        rc_b = gate.main([
            "--weight", "5", "--configured-weight", "50",
            "--applied", a_spec, "--closing", "--next-applied", b_spec,
            "--previous-end", a1_p_iso, "--handoff", a_handoff,
            "--ramp", "2026-12-22T09:20:00Z,2026-12-22T09:20:30Z",
            "--way-back", str(sub / "way_back.txt"),
            "--scope", "pool", "--nodes", ",".join(NODES),
            "--edge-lb", f"{START_ISO}={e10}", f"{HOUR2_ISO}={e11}",
            "--other-lb", f"{START_ISO}={o10}", f"{HOUR2_ISO}={o11}",
            "--journal", str(close_j_path),
        ])
        cap_b = capsys.readouterr()
        assert rc_b == 2 and cap_b.out == "" and str(e11) in cap_b.err, (lbl, cap_b.err)

    rc_mo, out_mo, err_mo, f_mo = run_closing("missing_other", h11_other_f=None)
    assert rc_mo == 2 and out_mo == "" and str(f_mo["o11"]) in err_mo

    # Non-closing pool reads enforce 5 minutes after min(file_end, read_end) on
    # hour-boundary ends (a 11:00 file fetched at 11:30:30 for a closing read is
    # refused by the noon pool read, which needs 12:05:00Z), and refuse a
    # mid-hour end such as 11:40:00Z outright.
    noon_j_path = tmp_path / "j_noon_fetched.json"
    noon_j_path.write_text(
        json.dumps(
            _steady_journal(
                250, 250, start_ms=a0_ms, end_ms=HOUR2_END_MS, narrow_start_ms=a1_p_ms, narrow_end_ms=HOUR2_END_MS
            )
        ),
        encoding="utf-8",
    )
    mid_end_iso = "2026-12-22T11:40:00Z"
    mid_end_ms = gate.parse_utc_ms(mid_end_iso)
    mid_j_path = tmp_path / "j_mid_fetched.json"
    mid_j_path.write_text(
        json.dumps(
            _steady_journal(
                250, 250, start_ms=a0_ms, end_ms=mid_end_ms, narrow_start_ms=a1_p_ms, narrow_end_ms=mid_end_ms
            )
        ),
        encoding="utf-8",
    )
    for lbl, end_iso, j_p, f_val, want_rc, expect_in_err in (
        ("noon_from_closing_fetch", HOUR2_END_ISO, noon_j_path, "2026-12-22T11:30:30Z", 2, "FILE"),
        ("noon_1ms_early", HOUR2_END_ISO, noon_j_path, "2026-12-22T12:04:59.999Z", 2, "FILE"),
        ("noon_exact", HOUR2_END_ISO, noon_j_path, "2026-12-22T12:05:00Z", 0, None),
        ("mid_1ms_early", mid_end_iso, mid_j_path, "2026-12-22T11:44:59.999Z", 2, "YYYY-MM-DDTHH:00:00Z"),
        ("mid_refused", mid_end_iso, mid_j_path, "2026-12-22T11:45:00Z", 2, "YYYY-MM-DDTHH:00:00Z"),
        ("mid_late_fetch_refused", mid_end_iso, mid_j_path, "2026-12-22T12:05:00Z", 2, "YYYY-MM-DDTHH:00:00Z"),
    ):
        sub = tmp_path / f"pool_f_{lbl}"
        sub.mkdir()
        e10 = sub / "e10.json"
        o10 = sub / "o10.json"
        e11 = sub / "e11.json"
        o11 = sub / "o11.json"
        e10.write_text(json.dumps(_wrap_lb(START_ISO, [], backend=gate.EDGE_BACKEND)), encoding="utf-8")
        o10.write_text(json.dumps(_wrap_lb(START_ISO, [], backend=gate.OTHER_BACKEND)), encoding="utf-8")
        e11.write_text(json.dumps(_wrap_lb(HOUR2_ISO, [], backend=gate.EDGE_BACKEND, fetched=f_val)), encoding="utf-8")
        o11.write_text(json.dumps(_wrap_lb(HOUR2_ISO, [], backend=gate.OTHER_BACKEND, fetched=f_val)), encoding="utf-8")
        rc_p = gate.main([
            "--weight", "5", "--configured-weight", "5",
            "--applied", a_spec, "--end", end_iso,
            "--previous-end", a1_p_iso, "--handoff", a_handoff,
            "--ramp", "2026-12-22T09:20:00Z,2026-12-22T09:20:30Z",
            "--way-back", str(sub / "way_back.txt"),
            "--scope", "pool", "--nodes", ",".join(NODES),
            "--edge-lb", f"{START_ISO}={e10}", f"{HOUR2_ISO}={e11}",
            "--other-lb", f"{START_ISO}={o10}", f"{HOUR2_ISO}={o11}",
            "--journal", str(j_p),
        ])
        cap_p = capsys.readouterr()
        assert rc_p == want_rc, (lbl, cap_p.err)
        if want_rc == 2:
            assert cap_p.out == "", (lbl, cap_p.out)
            want_str = str(e11) if expect_in_err == "FILE" else expect_in_err
            assert want_str is not None and want_str in cap_p.err, (lbl, cap_p.err)

    # Hourly read accepts a file fetched at H + 1h + 5m and refuses 1 ms earlier
    # or without fetched.
    hr_j = tmp_path / "j_hr_fetched.json"
    hr_j.write_text(json.dumps(_steady_journal(0, 0)), encoding="utf-8")
    hr_cases: tuple[tuple[str, str | None, int], ...] = (
        ("hr_in_time", "2026-12-22T11:05:00Z", 0),
        ("hr_1ms_early", "2026-12-22T11:04:59.999Z", 2),
        ("hr_missing", None, 2),
    )
    for lbl, hr_fetched, want_rc in hr_cases:
        sub = tmp_path / f"hr_f_{lbl}"
        sub.mkdir()
        e10 = sub / "e10.json"
        o10 = sub / "o10.json"
        e10.write_text(
            json.dumps(_wrap_lb(START_ISO, [], backend=gate.EDGE_BACKEND, fetched=hr_fetched)),
            encoding="utf-8",
        )
        o10.write_text(json.dumps(_wrap_lb(START_ISO, [], backend=gate.OTHER_BACKEND)), encoding="utf-8")
        rc_h = gate.main([
            "--weight", "0", "--configured-weight", "0",
            "--start", START_ISO, "--end", END_ISO,
            "--way-back", str(sub / "way_back.txt"),
            "--scope", "hour", "--nodes", ",".join(NODES),
            "--edge-lb", f"{START_ISO}={e10}",
            "--other-lb", f"{START_ISO}={o10}",
            "--journal", str(hr_j),
        ])
        cap_h = capsys.readouterr()
        assert rc_h == want_rc, (lbl, cap_h.err)
        if want_rc == 2:
            assert cap_h.out == "" and str(e10) in cap_h.err, (lbl, cap_h.err)

    # Runbook closing block refuses round 17's early fetch without overwriting
    # handoff files; runbook fetch command writes fetched before calling gcloud.
    bash = shutil.which("bash") or "/bin/bash"
    blocks = [textwrap.dedent(b) for b in re.findall(r"```bash\n(.*?)```", step5, flags=re.S)]
    hourly_lb_block = next(
        b for b in blocks if 'mv "$work/edge_out.json" "$HOME/.tr-settle-weight/edge_lb_${tag}.json"' in b
    )
    closing_block = next(b for b in blocks if "--closing --next-applied" in b)

    work_close = tmp_path / "rb_close_r17"
    work_close.mkdir()
    state_close = work_close / ".tr-settle-weight"
    state_close.mkdir()
    sbin_c = work_close / "bin"
    sbin_c.mkdir()
    (sbin_c / "python3").symlink_to(sys.executable)
    (state_close / "configured_weight.txt").write_text("50\n", encoding="utf-8")
    (state_close / "last_pool_end.txt").write_text(f"{a1_p_iso}\n", encoding="utf-8")
    (state_close / "handoff.txt").write_text(f"{a_handoff}\n", encoding="utf-8")
    (state_close / "ramp.txt").write_text("2026-12-22T09:20:00Z,2026-12-22T09:20:30Z\n", encoding="utf-8")
    (state_close / "journal.json").write_text(json.dumps(close_j), encoding="utf-8")
    (state_close / "edge_lb_2026-12-22T100000Z.json").write_text(
        json.dumps(_wrap_lb(START_ISO, [], backend=gate.EDGE_BACKEND)), encoding="utf-8"
    )
    (state_close / "other_lb_2026-12-22T100000Z.json").write_text(
        json.dumps(_wrap_lb(START_ISO, [], backend=gate.OTHER_BACKEND)), encoding="utf-8"
    )
    (state_close / "edge_lb_2026-12-22T110000Z.json").write_text(
        json.dumps(_wrap_lb(HOUR2_ISO, [], backend=gate.EDGE_BACKEND, fetched="2026-12-22T11:25:00Z")),
        encoding="utf-8",
    )
    (state_close / "other_lb_2026-12-22T110000Z.json").write_text(
        json.dumps(_wrap_lb(HOUR2_ISO, [], backend=gate.OTHER_BACKEND, fetched="2026-12-22T11:25:00Z")),
        encoding="utf-8",
    )
    res_rb_r17 = subprocess.run(  # noqa: S603
        [bash, "-c", closing_block],
        cwd=ROOT,
        env={**os.environ, "HOME": str(work_close), "PATH": f"{sbin_c}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_rb_r17.returncode == 2 and res_rb_r17.stdout == ""
    assert "edge_lb_2026-12-22T110000Z.json" in res_rb_r17.stderr
    assert (state_close / "last_pool_end.txt").read_text(encoding="utf-8").strip() == a1_p_iso
    assert (state_close / "handoff.txt").read_text(encoding="utf-8").strip() == a_handoff

    work_fetch = tmp_path / "rb_fetch_written"
    work_fetch.mkdir()
    sbin_f = work_fetch / "bin"
    sbin_f.mkdir()
    order_log = work_fetch / "order.log"
    (sbin_f / "python3").write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "if len(sys.argv) >= 3 and sys.argv[1] == '-c' and 'now(' in sys.argv[2]:\n"
        "    with open(os.environ['ORDER_LOG'], 'a', encoding='utf-8') as h:\n"
        "        h.write('fetched\\n')\n"
        f"os.execv({sys.executable!r}, [{sys.executable!r}, *sys.argv[1:]])\n",
        encoding="utf-8",
    )
    (sbin_f / "python3").chmod(0o755)
    (sbin_f / "gcloud").write_text(
        f"#!{sys.executable}\n"
        "import os\n"
        "with open(os.environ['ORDER_LOG'], 'a', encoding='utf-8') as h:\n"
        "    h.write('gcloud\\n')\n"
        "print('[]')\n",
        encoding="utf-8",
    )
    (sbin_f / "gcloud").chmod(0o755)
    res_fetch = subprocess.run(  # noqa: S603
        [bash, "-c", hourly_lb_block],
        cwd=work_fetch,
        env={
            **os.environ,
            "HOME": str(work_fetch),
            "PATH": f"{sbin_f}:{os.environ['PATH']}",
            "ORDER_LOG": str(order_log),
            "HOUR": START_ISO,
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_fetch.returncode == 0, res_fetch.stdout + res_fetch.stderr
    events = order_log.read_text(encoding="utf-8").splitlines()
    assert events == ["fetched", "gcloud", "gcloud"], events
    for fname, backend in (
        ("edge_lb_2026-12-22T100000Z.json", gate.EDGE_BACKEND),
        ("other_lb_2026-12-22T100000Z.json", gate.OTHER_BACKEND),
    ):
        obj = json.loads((work_fetch / ".tr-settle-weight" / fname).read_text(encoding="utf-8"))
        assert set(obj) == {"backend", "start", "end", "fetched", "entries"}
        assert re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", obj["fetched"])
        assert gate.read_lb_file(
            work_fetch / ".tr-settle-weight" / fname,
            expected_backend=backend,
            expected_start_ns=gate.parse_utc_ns("2026-12-22T09:59:30Z"),
            expected_end_ns=gate.parse_utc_ns(END_ISO),
            now_ns=gate.parse_utc_ns(obj["fetched"]),
        ) == []


def test_canonical_hour_format_enforced_by_script_and_runbook_fetch(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An hour is written only as YYYY-MM-DDTHH:00:00Z. Both the runbook's fetch
    command and the script refuse any other form with exit 2 (the fetch command
    before calling gcloud, the script naming the bad HOUR), while other time
    arguments keep accepting their existing forms."""
    edge_file = tmp_path / "edge_h10.json"
    other_file = tmp_path / "other_h10.json"
    edge_file.write_text(json.dumps(_wrap_lb(START_ISO, [], backend=gate.EDGE_BACKEND)), encoding="utf-8")
    other_file.write_text(json.dumps(_wrap_lb(START_ISO, [], backend=gate.OTHER_BACKEND)), encoding="utf-8")
    j_file = tmp_path / "j_h10.json"
    j_file.write_text(json.dumps(_steady_journal(0, 0)), encoding="utf-8")

    # Canonical form is accepted; other time arguments keep accepting fractional
    # seconds and +00:00 offsets.
    rc_ok = gate.main([
        "--weight", "0", "--configured-weight", "0",
        "--start", "2026-12-22T10:00:00.000Z", "--end", "2026-12-22T11:00:00+00:00",
        "--previous-end", "2026-12-22T10:00:00+00:00",
        "--way-back", str(tmp_path / "way_back.txt"),
        "--scope", "hour", "--nodes", ",".join(NODES),
        "--edge-lb", f"{START_ISO}={edge_file}",
        "--other-lb", f"{START_ISO}={other_file}",
        "--journal", str(j_file),
    ])
    cap_ok = capsys.readouterr()
    assert rc_ok == 0 and json.loads(cap_ok.out)["gates"]["hard"]["state"] == "met", cap_ok.err

    # Non-canonical HOUR in either --edge-lb or --other-lb is refused (exit 2)
    # and names the rejected HOUR.
    bad_hours = (
        "2026-12-22T10:00:00.000Z",
        "2026-12-22T10:00:00.5Z",
        "2026-12-22T10:00:00+00:00",
        "2026-12-22T10:00:00-00:00",
        "2026-12-22T10:00:00+02:00",
        "2026-12-22T10:30:00Z",
        "2026-12-22T10:00:01Z",
        "2026-12-22T10:00:00z",
        "2026-02-30T10:00:00Z",
    )
    for bad_hour in bad_hours:
        for flag_side in ("edge", "other"):
            e_arg = f"{bad_hour}={edge_file}" if flag_side == "edge" else f"{START_ISO}={edge_file}"
            o_arg = f"{bad_hour}={other_file}" if flag_side == "other" else f"{START_ISO}={other_file}"
            rc_b = gate.main([
                "--weight", "0", "--configured-weight", "0",
                "--start", START_ISO, "--end", END_ISO,
                "--way-back", str(tmp_path / "way_back.txt"),
                "--scope", "hour", "--nodes", ",".join(NODES),
                "--edge-lb", e_arg,
                "--other-lb", o_arg,
                "--journal", str(j_file),
            ])
            cap_b = capsys.readouterr()
            assert rc_b == 2 and cap_b.out == "" and bad_hour in cap_b.err, (bad_hour, flag_side, cap_b.err)

    # Also refused on an apply-bounded pool read (while --applied and --handoff
    # keep accepting non-zero minutes, seconds, fractional seconds, and +00:00).
    a0_iso = "2026-12-22T10:20:00.000Z"
    a1_iso = "2026-12-22T10:20:30+00:00"
    a_spec = f"{a0_iso},{a1_iso}"
    a0_ms = gate.parse_utc_ms(a0_iso)
    a1_p_ms = gate.parse_utc_ms(a1_iso) + 5 * MINUTE
    a1_p_iso = gate.format_utc_ms(a1_p_ms)
    pool_j = tmp_path / "j_pool_canon.json"
    pool_j.write_text(
        json.dumps(
            _steady_journal(
                250, 250, start_ms=a0_ms, end_ms=END_MS, narrow_start_ms=a1_p_ms, narrow_end_ms=END_MS
            )
        ),
        encoding="utf-8",
    )
    canon_ramp = "2026-12-22T09:20:00.000Z,2026-12-22T09:20:30+00:00"
    rc_pool_ok = gate.main([
        "--weight", "5", "--configured-weight", "5",
        "--applied", a_spec, "--end", END_ISO,
        "--previous-end", a1_p_iso, "--handoff", f"5,{a_spec}",
        "--ramp", canon_ramp, "--way-back", str(tmp_path / "way_back.txt"),
        "--scope", "pool", "--nodes", ",".join(NODES),
        "--edge-lb", f"{START_ISO}={edge_file}",
        "--other-lb", f"{START_ISO}={other_file}",
        "--journal", str(pool_j),
    ])
    cap_pok = capsys.readouterr()
    assert rc_pool_ok == 0 and json.loads(cap_pok.out)["gates"]["count"]["state"] == "met", cap_pok.err

    for bad_hour in ("2026-12-22T10:00:00.000Z", "2026-12-22T10:00:00+00:00", "2026-12-22T10:20:00Z"):
        rc_pb = gate.main([
            "--weight", "5", "--configured-weight", "5",
            "--applied", a_spec, "--end", END_ISO,
            "--previous-end", a1_p_iso, "--handoff", f"5,{a_spec}",
            "--ramp", canon_ramp, "--way-back", str(tmp_path / "way_back.txt"),
            "--scope", "pool", "--nodes", ",".join(NODES),
            "--edge-lb", f"{bad_hour}={edge_file}",
            "--other-lb", f"{START_ISO}={other_file}",
            "--journal", str(pool_j),
        ])
        cap_pb = capsys.readouterr()
        assert rc_pb == 2 and cap_pb.out == "" and bad_hour in cap_pb.err, (bad_hour, cap_pb.err)

    # Runbook's fetch command refuses any non-canonical HOUR with exit 2 before
    # calling gcloud, and accepts the canonical form.
    bash = shutil.which("bash") or "/bin/bash"
    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    blocks = [textwrap.dedent(b) for b in re.findall(r"```bash\n(.*?)```", step5, flags=re.S)]
    hourly_lb_block = next(
        b for b in blocks if 'mv "$work/edge_out.json" "$HOME/.tr-settle-weight/edge_lb_${tag}.json"' in b
    )

    work = tmp_path / "rb_hour_canon"
    work.mkdir()
    sbin = work / "bin"
    sbin.mkdir()
    gcloud_calls = work / "gcloud_calls.log"
    (sbin / "python3").symlink_to(sys.executable)
    (sbin / "gcloud").write_text(
        f"#!{sys.executable}\n"
        "import os\n"
        "with open(os.environ['GCLOUD_LOG'], 'a', encoding='utf-8') as h:\n"
        "    h.write('called\\n')\n"
        "print('[]')\n",
        encoding="utf-8",
    )
    (sbin / "gcloud").chmod(0o755)
    base_env = {**os.environ, "HOME": str(work), "PATH": f"{sbin}:{os.environ['PATH']}", "GCLOUD_LOG": str(gcloud_calls)}

    for bad_hour in (
        "2026-12-22T11:00:00.000Z",
        "2026-12-22T11:00:00+00:00",
        "2026-12-22T11:30:00Z",
        "2026-12-22T11:00:01Z",
        "2026-02-30T11:00:00Z",
        "",
    ):
        res_bad = subprocess.run(  # noqa: S603
            [bash, "-c", hourly_lb_block],
            cwd=work,
            env={**base_env, "HOUR": bad_hour},
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_bad.returncode == 2 and res_bad.stdout == "", (bad_hour, res_bad.returncode, res_bad.stderr)
        assert not gcloud_calls.exists(), bad_hour
        assert not (work / ".tr-settle-weight").exists(), bad_hour

    res_good = subprocess.run(  # noqa: S603
        [bash, "-c", hourly_lb_block],
        cwd=work,
        env={**base_env, "HOUR": HOUR2_ISO},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_good.returncode == 0, res_good.stdout + res_good.stderr
    assert len(gcloud_calls.read_text(encoding="utf-8").splitlines()) == 2
    assert (work / ".tr-settle-weight" / "edge_lb_2026-12-22T110000Z.json").exists()
    assert (work / ".tr-settle-weight" / "other_lb_2026-12-22T110000Z.json").exists()


def test_start_pool_requires_restart_journal_and_validates_window_and_runbook(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every --start pool requires --restart-journal showing a systemd start
    in (S - 65m, S - 5m]; bad files, other messages, and disallowed flag
    combinations are refused, and the runbook restart command feeds the script."""
    # Round 18 case: weight 50 applied at 11:20 with processes running for days
    # and two passes over 1 s at 11:35 and 11:40; passing --start 12:00 without
    # --restart-journal is refused so those passes cannot be skipped.
    hour3_iso = "2026-12-22T13:00:00Z"
    hour3_ms = gate.parse_utc_ms(hour3_iso)
    days_ago = HOUR2_END_MS - 48 * HOUR
    j_12_13 = [
        _pass_entry(NODES[0], "p1", days_ago, HOUR2_END_MS - 30_000, added={"le_5ms": 500, "gt_1s": 2}),
        _pass_entry(NODES[0], "p1", days_ago, HOUR2_END_MS + 30_000, added={"le_5ms": 500, "gt_1s": 2}),
        _pass_entry(NODES[0], "p1", days_ago, hour3_ms - 30_000, added={"le_5ms": 1000, "gt_1s": 2}),
        _pass_entry(NODES[0], "p1", days_ago, hour3_ms + 30_000, added={"le_5ms": 1000, "gt_1s": 2}),
        _settle_entry(NODES[0], "p1", HOUR2_END_MS - 30_000, totals={"arrived": 502, "same": 502}),
        _settle_entry(NODES[0], "p1", hour3_ms + 30_000, totals={"arrived": 1002, "same": 1002}),
        _pass_entry(NODES[1], "p2", days_ago, HOUR2_END_MS - 30_000, added={"le_5ms": 500}),
        _pass_entry(NODES[1], "p2", days_ago, HOUR2_END_MS + 30_000, added={"le_5ms": 500}),
        _pass_entry(NODES[1], "p2", days_ago, hour3_ms - 30_000, added={"le_5ms": 1000}),
        _pass_entry(NODES[1], "p2", days_ago, hour3_ms + 30_000, added={"le_5ms": 1000}),
        _settle_entry(NODES[1], "p2", HOUR2_END_MS - 30_000, totals={"arrived": 500, "same": 500}),
        _settle_entry(NODES[1], "p2", hour3_ms + 30_000, totals={"arrived": 1000, "same": 1000}),
    ]
    rc_r18, out_r18, err_r18 = _run_gate(
        tmp_path,
        capsys,
        weight=50,
        scope="pool",
        start=HOUR2_END_ISO,
        end=hour3_iso,
        edge_lb=[],
        other_lb=[],
        journal=j_12_13,
        restart_journal=None,
    )
    assert rc_r18 == 2 and out_r18 is None and "--restart-journal" in err_r18

    # Missing --restart-journal is refused at every weight, including weight 0
    # and closing --start pools.
    for w in (0, 1, 5, 50, 100):
        j_w = _steady_journal(0, 0) if w == 0 else _steady_journal(500, 500)
        rc_w, out_w, err_w = _run_gate(
            tmp_path,
            capsys,
            weight=w,
            scope="pool",
            start=START_ISO,
            end=END_ISO,
            edge_lb=[],
            other_lb=[],
            journal=j_w,
            restart_journal=None,
        )
        assert rc_w == 2 and out_w is None and "--restart-journal" in err_w, w

    b_spec = "2026-12-22T11:20:00Z,2026-12-22T11:20:30Z"
    b0_ms = gate.parse_utc_ms("2026-12-22T11:20:00Z")
    b1_p_ms = gate.parse_utc_ms("2026-12-22T11:20:30Z") + 5 * MINUTE
    rc_cl_no_rj, out_cl_no_rj, err_cl_no_rj = _run_gate(
        tmp_path,
        capsys,
        weight=50,
        configured_weight=100,
        closing=True,
        scope="pool",
        start=START_ISO,
        next_applied=b_spec,
        edge_lb=[],
        other_lb=[],
        journal=_steady_journal(
            500, 500, start_ms=START_MS, end_ms=b1_p_ms, narrow_start_ms=START_MS, narrow_end_ms=b0_ms
        ),
        restart_journal=None,
    )
    assert rc_cl_no_rj == 2 and out_cl_no_rj is None and "--restart-journal" in err_cl_no_rj

    # Exact (S - 65m, S - 5m] boundaries for S = 10:00:00Z.
    clean_j = _steady_journal(500, 500)
    boundary_cases: tuple[tuple[str, list[dict[str, Any]], int], ...] = (
        ("at_s_minus_5m", [_systemd_start_entry(NODES[0], START_MS - 5 * MINUTE, process="p1")], 0),
        ("at_s_minus_5m_plus_1ms", [_systemd_start_entry(NODES[0], START_MS - 5 * MINUTE + 1)], 2),
        ("at_s_minus_65m", [_systemd_start_entry(NODES[0], START_MS - 65 * MINUTE)], 2),
        ("at_s_minus_65m_plus_1ms", [_systemd_start_entry(NODES[0], START_MS - 65 * MINUTE + 1, process="p1")], 0),
        (
            "outside_entries_ignored_when_valid_present",
            [
                _systemd_start_entry(NODES[0], START_MS - 65 * MINUTE),
                _systemd_start_entry(NODES[0], START_MS - 10 * MINUTE, process="p1"),
                _systemd_start_entry(NODES[1], START_MS - 5 * MINUTE + 1, process="p2"),
            ],
            0,
        ),
        ("other_node_only_ignored_leaves_no_match", [_systemd_start_entry("tr-fastpath-99", START_MS - 10 * MINUTE)], 2),
        (
            "other_node_before_s_minus_5m_ignored_when_listed_node_present",
            [
                _systemd_start_entry("tr-fastpath-99", START_MS - 15 * MINUTE),
                _systemd_start_entry(NODES[1], START_MS - 10 * MINUTE, process="p2"),
            ],
            0,
        ),
        (
            "other_node_outside_window_ignored",
            [
                _systemd_start_entry("tr-fastpath-99", START_MS - 70 * MINUTE),
                _systemd_start_entry(NODES[1], START_MS - 10 * MINUTE, process="p2"),
            ],
            0,
        ),
        (
            "other_node_at_s_minus_5m_refused",
            [
                _systemd_start_entry("tr-fastpath-99", START_MS - 5 * MINUTE),
                _systemd_start_entry(NODES[1], START_MS - 10 * MINUTE, process="p2"),
            ],
            2,
        ),
    )
    for label, entries, want_rc in boundary_cases:
        rc_b, out_b, err_b = _run_gate(
            tmp_path,
            capsys,
            weight=50,
            scope="pool",
            start=START_ISO,
            end=END_ISO,
            edge_lb=[],
            other_lb=[],
            journal=clean_j,
            restart_journal=entries,
        )
        assert rc_b == want_rc, (label, err_b)
        if want_rc == 0:
            assert out_b is not None and out_b["gates"]["hard"]["state"] == "met", label
        else:
            assert out_b is None and "restart journal" in err_b, (label, err_b)
            if label == "other_node_at_s_minus_5m_refused":
                assert "tr-fastpath-99" in err_b and "--nodes" in err_b, (label, err_b)

    # Missing file, empty array, non-array, other message, and 100,000-entry file are refused.
    missing_rj = tmp_path / "does_not_exist_rj.json"
    rc_miss, out_miss, err_miss = _run_gate(
        tmp_path,
        capsys,
        weight=50,
        scope="pool",
        start=START_ISO,
        end=END_ISO,
        edge_lb=[],
        other_lb=[],
        journal=clean_j,
        restart_journal=missing_rj,
    )
    assert rc_miss == 2 and out_miss is None and "cannot read" in err_miss

    rc_empty, out_empty, err_empty = _run_gate(
        tmp_path,
        capsys,
        weight=50,
        scope="pool",
        start=START_ISO,
        end=END_ISO,
        edge_lb=[],
        other_lb=[],
        journal=clean_j,
        restart_journal=[],
    )
    assert rc_empty == 2 and out_empty is None and "Started fastpath.service" in err_empty

    non_array_rj = tmp_path / "non_array_rj.json"
    non_array_rj.write_text('{"timestamp": "2026-12-22T09:50:00Z"}', encoding="utf-8")
    rc_na, out_na, err_na = _run_gate(
        tmp_path,
        capsys,
        weight=50,
        scope="pool",
        start=START_ISO,
        end=END_ISO,
        edge_lb=[],
        other_lb=[],
        journal=clean_j,
        restart_journal=non_array_rj,
    )
    assert rc_na == 2 and out_na is None and "JSON array" in err_na

    for bad_msg_label, entries in (
        ("other_message_alone", [_systemd_start_entry(NODES[0], START_MS - 10 * MINUTE, message="Stopped fastpath.service.")]),
        (
            "other_message_with_valid_start",
            [
                _systemd_start_entry(NODES[0], START_MS - 10 * MINUTE),
                _systemd_start_entry(NODES[0], START_MS - 70 * MINUTE, message="Starting fastpath.service."),
            ],
        ),
    ):
        rc_m, out_m, err_m = _run_gate(
            tmp_path,
            capsys,
            weight=50,
            scope="pool",
            start=START_ISO,
            end=END_ISO,
            edge_lb=[],
            other_lb=[],
            journal=clean_j,
            restart_journal=entries,
        )
        assert rc_m == 2 and out_m is None and "Started fastpath.service" in err_m, (bad_msg_label, err_m)

    full_rj = tmp_path / "full_rj.json"
    one_valid = (
        '{"insertId":"rj-%d","timestamp":"2026-12-22T09:50:00Z",'
        '"labels":{"compute.googleapis.com/resource_name":"tr-fastpath-21"},'
        '"jsonPayload":{"MESSAGE":"Started fastpath.service"}}'
    )
    full_rj.write_text("[" + ",".join(one_valid % i for i in range(100_000)) + "]", encoding="utf-8")
    rc_full, out_full, err_full = _run_gate(
        tmp_path,
        capsys,
        weight=50,
        scope="pool",
        start=START_ISO,
        end=END_ISO,
        edge_lb=[],
        other_lb=[],
        journal=clean_j,
        restart_journal=full_rj,
    )
    assert rc_full == 2 and out_full is None and "100000" in err_full

    # --restart-journal is refused with --applied (pool and closing) and on --scope hour.
    valid_rj = [_systemd_start_entry(NODES[0], START_MS - 10 * MINUTE, process="p1")]
    a_spec = "2026-12-22T10:20:00Z,2026-12-22T10:20:30Z"
    a0_ms = gate.parse_utc_ms("2026-12-22T10:20:00Z")
    a1_p_ms = gate.parse_utc_ms("2026-12-22T10:20:30Z") + 5 * MINUTE
    rc_ap, out_ap, err_ap = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        applied=a_spec,
        end=END_ISO,
        edge_lb=[],
        other_lb=[],
        journal=_steady_journal(50, 50, start_ms=a0_ms, end_ms=END_MS, narrow_start_ms=a1_p_ms, narrow_end_ms=END_MS),
        restart_journal=valid_rj,
    )
    assert rc_ap == 2 and out_ap is None and "--restart-journal" in err_ap

    rc_ap_cl, out_ap_cl, err_ap_cl = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        configured_weight=5,
        closing=True,
        scope="pool",
        applied=a_spec,
        next_applied=b_spec,
        edge_lb=[],
        other_lb=[],
        journal=_steady_journal(50, 50, start_ms=a0_ms, end_ms=b1_p_ms, narrow_start_ms=a1_p_ms, narrow_end_ms=b0_ms),
        restart_journal=valid_rj,
    )
    assert rc_ap_cl == 2 and out_ap_cl is None and "--restart-journal" in err_ap_cl

    rc_hr, out_hr, err_hr = _run_gate(
        tmp_path,
        capsys,
        weight=50,
        scope="hour",
        start=START_ISO,
        end=END_ISO,
        edge_lb=[],
        other_lb=[],
        journal=clean_j,
        restart_journal=valid_rj,
        release=TEST_RELEASE,
    )
    assert rc_hr == 2 and out_hr is None and "--release" in err_hr

    # Runbook restart journal read command writes a file the script accepts,
    # and step 5 names --restart-journal on --start pool commands and checks.
    bash = shutil.which("bash") or "/bin/bash"
    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    flat = " ".join(step5.split())
    assert "RESTART_JOURNAL_OUT" not in step5
    assert "$HOME/.tr-settle-weight/restart_journal.json" in step5
    assert (
        "A `--scope pool` read given `--start S` at any weight (closing reads included) "
        "refuses `--previous-end` and must pass `--restart-journal FILE`"
    ) in flat
    assert "--restart-journal-start" not in step5
    blocks = [textwrap.dedent(b) for b in re.findall(r"```bash\n(.*?)```", step5, flags=re.S)]
    restart_block = next(
        b for b in blocks if "$HOME/.tr-settle-weight/restart_journal.json" in b and "logging read" in b
    )
    assert "(set -o pipefail;" in restart_block
    assert "--project=quill-cloud-proxy" in restart_block
    assert "--limit=100000" in restart_block
    assert "--format=json" in restart_block

    work = tmp_path / "rb_restart"
    work.mkdir()
    sbin = work / "bin"
    sbin.mkdir()
    fixture_path = work / "rj_fixture.json"
    fixture_path.write_text(
        json.dumps([_systemd_start_entry(NODES[0], START_MS - 5 * MINUTE, process="p1")]),
        encoding="utf-8",
    )
    (sbin / "gcloud").write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "assert sys.argv[1:3] == ['logging', 'read'], sys.argv\n"
        "query = sys.argv[3]\n"
        "assert 'logName=\"projects/quill-cloud-proxy/logs/fastpath_journal\"' in query, query\n"
        "assert 'jsonPayload.UNIT=\"fastpath.service\"' in query, query\n"
        "assert 'jsonPayload.MESSAGE:\"Started fastpath.service\"' in query, query\n"
        "assert 'timestamp>=\"2026-12-22T08:55:00Z\"' in query, query\n"
        "assert 'timestamp<=\"2026-12-22T09:55:00Z\"' in query, query\n"
        "assert '--project=quill-cloud-proxy' in sys.argv, sys.argv\n"
        "assert '--limit=100000' in sys.argv, sys.argv\n"
        "assert '--format=json' in sys.argv, sys.argv\n"
        "print(open(os.environ['RJ_FIXTURE'], encoding='utf-8').read())\n",
        encoding="utf-8",
    )
    (sbin / "gcloud").chmod(0o755)
    rb_res = subprocess.run(  # noqa: S603
        [bash, "-c", restart_block],
        cwd=work,
        env={**os.environ, "HOME": str(work), "PATH": f"{sbin}:{os.environ['PATH']}", "RJ_FIXTURE": str(fixture_path)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert rb_res.returncode == 0, rb_res.stdout + rb_res.stderr
    rj_out = work / ".tr-settle-weight" / "restart_journal.json"
    assert rj_out.exists()

    rc_rb_ok, out_rb_ok, err_rb_ok = _run_gate(
        tmp_path,
        capsys,
        weight=50,
        scope="pool",
        start=START_ISO,
        end=END_ISO,
        edge_lb=[],
        other_lb=[],
        journal=clean_j,
        restart_journal=rj_out,
    )
    assert rc_rb_ok == 0 and out_rb_ok is not None, err_rb_ok


def test_lb_fetched_in_future_is_refused_against_injected_clock(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A load balancer file fetched after the script's own UTC clock is refused
    with exit 2; one fetched exactly at now is accepted; the clock is taken once
    per run."""
    a0_iso = "2026-12-22T10:20:00Z"
    a1_iso = "2026-12-22T10:20:30Z"
    a_spec = f"{a0_iso},{a1_iso}"
    a0_ms = gate.parse_utc_ms(a0_iso)
    a1_p_ms = gate.parse_utc_ms(a1_iso) + 5 * MINUTE
    a1_p_iso = gate.format_utc_ms(a1_p_ms)
    a_handoff = f"5,{a_spec}"

    b0_iso = "2026-12-22T11:20:00Z"
    b1_iso = "2026-12-22T11:20:30Z"
    b_spec = f"{b0_iso},{b1_iso}"
    b0_ms = gate.parse_utc_ms(b0_iso)
    b1_p_ms = gate.parse_utc_ms(b1_iso) + 5 * MINUTE

    close_j_path = tmp_path / "j_future_close.json"
    close_j_path.write_text(
        json.dumps(
            _steady_journal(
                250,
                250,
                start_ms=a0_ms,
                end_ms=b1_p_ms,
                narrow_start_ms=a1_p_ms,
                narrow_end_ms=b0_ms,
                compare_close=True,
            )
        ),
        encoding="utf-8",
    )

    def run_closing_at_now(
        label: str,
        *,
        now_iso: str,
        h11_edge_f: str,
        h11_other_f: str,
    ) -> tuple[int, str, str, dict[str, Path], int]:
        calls = 0
        now_ns = gate.parse_utc_ns(now_iso)

        def fake_now() -> int:
            nonlocal calls
            calls += 1
            return now_ns

        monkeypatch.setattr(gate, "utc_now_ns", fake_now)
        sub = tmp_path / f"future_{label}"
        sub.mkdir()
        files: dict[str, Path] = {}
        for key, h_iso, backend, f_val in (
            ("e10", START_ISO, gate.EDGE_BACKEND, "2026-12-22T11:05:00Z"),
            ("o10", START_ISO, gate.OTHER_BACKEND, "2026-12-22T11:05:00Z"),
            ("e11", HOUR2_ISO, gate.EDGE_BACKEND, h11_edge_f),
            ("o11", HOUR2_ISO, gate.OTHER_BACKEND, h11_other_f),
        ):
            p = sub / f"{key}.json"
            p.write_text(json.dumps(_wrap_lb(h_iso, [], backend=backend, fetched=f_val)), encoding="utf-8")
            files[key] = p
        rc = gate.main([
            "--weight", "5", "--configured-weight", "50",
            "--applied", a_spec, "--closing", "--next-applied", b_spec,
            "--previous-end", a1_p_iso, "--handoff", a_handoff,
            "--ramp", "2026-12-22T09:20:00Z,2026-12-22T09:20:30Z",
            "--way-back", str(sub / "way_back.txt"),
            "--scope", "pool", "--nodes", ",".join(NODES),
            "--edge-lb", f"{START_ISO}={files['e10']}", f"{HOUR2_ISO}={files['e11']}",
            "--other-lb", f"{START_ISO}={files['o10']}", f"{HOUR2_ISO}={files['o11']}",
            "--journal", str(close_j_path),
        ])
        cap = capsys.readouterr()
        return rc, cap.out, cap.err, files, calls

    # Round 18 case: fetched 11:31:00Z read at now 11:30:40Z is refused.
    rc_r18, out_r18, err_r18, files_r18, calls_r18 = run_closing_at_now(
        "round18",
        now_iso="2026-12-22T11:30:40Z",
        h11_edge_f="2026-12-22T11:31:00Z",
        h11_other_f="2026-12-22T11:30:40Z",
    )
    assert rc_r18 == 2 and out_r18 == "" and str(files_r18["e11"]) in err_r18
    assert calls_r18 == 1

    # Exact now is accepted, and the clock is read once across all four LB files.
    rc_eq, out_eq, err_eq, _, calls_eq = run_closing_at_now(
        "exact_now",
        now_iso="2026-12-22T11:30:40Z",
        h11_edge_f="2026-12-22T11:30:40Z",
        h11_other_f="2026-12-22T11:30:40Z",
    )
    assert rc_eq == 0 and json.loads(out_eq)["gates"]["hard"]["state"] == "met", err_eq
    assert calls_eq == 1

    # One millisecond after now is refused on either backend.
    rc_e1ms, out_e1ms, err_e1ms, files_e1ms, calls_e1ms = run_closing_at_now(
        "edge_1ms_future",
        now_iso="2026-12-22T11:30:40Z",
        h11_edge_f="2026-12-22T11:30:40.001Z",
        h11_other_f="2026-12-22T11:30:40Z",
    )
    assert rc_e1ms == 2 and out_e1ms == "" and str(files_e1ms["e11"]) in err_e1ms
    assert calls_e1ms == 1

    rc_o1ms, out_o1ms, err_o1ms, files_o1ms, calls_o1ms = run_closing_at_now(
        "other_1ms_future",
        now_iso="2026-12-22T11:30:40Z",
        h11_edge_f="2026-12-22T11:30:40Z",
        h11_other_f="2026-12-22T11:30:40.001Z",
    )
    assert rc_o1ms == 2 and out_o1ms == "" and str(files_o1ms["o11"]) in err_o1ms
    assert calls_o1ms == 1

    # Hourly and non-closing pool reads enforce the same boundary against now.
    hr_j = tmp_path / "j_future_hr.json"
    hr_j.write_text(json.dumps(_steady_journal(0, 0)), encoding="utf-8")
    hr_now_ns = gate.parse_utc_ns("2026-12-22T11:05:00Z")
    monkeypatch.setattr(gate, "utc_now_ns", lambda: hr_now_ns)
    for lbl, f_val, want_rc in (
        ("hr_exact_now", "2026-12-22T11:05:00Z", 0),
        ("hr_1ms_future", "2026-12-22T11:05:00.001Z", 2),
    ):
        sub = tmp_path / f"future_{lbl}"
        sub.mkdir()
        e10 = sub / "e10.json"
        o10 = sub / "o10.json"
        e10.write_text(json.dumps(_wrap_lb(START_ISO, [], backend=gate.EDGE_BACKEND, fetched=f_val)), encoding="utf-8")
        o10.write_text(json.dumps(_wrap_lb(START_ISO, [], backend=gate.OTHER_BACKEND, fetched="2026-12-22T11:05:00Z")), encoding="utf-8")
        rc_h = gate.main([
            "--weight", "0", "--configured-weight", "0",
            "--start", START_ISO, "--end", END_ISO,
            "--way-back", str(sub / "way_back.txt"),
            "--scope", "hour", "--nodes", ",".join(NODES),
            "--edge-lb", f"{START_ISO}={e10}",
            "--other-lb", f"{START_ISO}={o10}",
            "--journal", str(hr_j),
        ])
        cap_h = capsys.readouterr()
        assert rc_h == want_rc, (lbl, cap_h.err)
        if want_rc == 2:
            assert cap_h.out == "" and str(e10) in cap_h.err, (lbl, cap_h.err)

    pool_j = tmp_path / "j_future_pool.json"
    pool_j.write_text(
        json.dumps(
            _steady_journal(250, 250, start_ms=a0_ms, end_ms=END_MS, narrow_start_ms=a1_p_ms, narrow_end_ms=END_MS)
        ),
        encoding="utf-8",
    )
    for lbl, f_val, want_rc in (
        ("pool_exact_now", "2026-12-22T11:05:00Z", 0),
        ("pool_1ms_future", "2026-12-22T11:05:00.001Z", 2),
    ):
        sub = tmp_path / f"future_{lbl}"
        sub.mkdir()
        e10 = sub / "e10.json"
        o10 = sub / "o10.json"
        e10.write_text(json.dumps(_wrap_lb(START_ISO, [], backend=gate.EDGE_BACKEND, fetched=f_val)), encoding="utf-8")
        o10.write_text(json.dumps(_wrap_lb(START_ISO, [], backend=gate.OTHER_BACKEND, fetched="2026-12-22T11:05:00Z")), encoding="utf-8")
        rc_p = gate.main([
            "--weight", "5", "--configured-weight", "5",
            "--applied", a_spec, "--end", END_ISO,
            "--previous-end", a1_p_iso, "--handoff", a_handoff,
            "--ramp", "2026-12-22T09:20:00Z,2026-12-22T09:20:30Z",
            "--way-back", str(sub / "way_back.txt"),
            "--scope", "pool", "--nodes", ",".join(NODES),
            "--edge-lb", f"{START_ISO}={e10}",
            "--other-lb", f"{START_ISO}={o10}",
            "--journal", str(pool_j),
        ])
        cap_p = capsys.readouterr()
        assert rc_p == want_rc, (lbl, cap_p.err)
        if want_rc == 2:
            assert cap_p.out == "" and str(e10) in cap_p.err, (lbl, cap_p.err)


def test_closing_read_stops_on_journal_settle_differs_and_runbook_selects_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The runbook journal query selects fastpath.settle_differs inside the
    fastpath.service unit clause, and a closing read without --compare stops on
    a fastpath.settle_differs line inside its span and passes without it."""
    a0_iso = "2026-12-22T10:20:00Z"
    a1_iso = "2026-12-22T10:20:30Z"
    a_spec = f"{a0_iso},{a1_iso}"
    a0_ms = gate.parse_utc_ms(a0_iso)
    a1_p_ms = gate.parse_utc_ms(a1_iso) + 5 * MINUTE
    a1_p_iso = gate.format_utc_ms(a1_p_ms)
    a_handoff = f"5,{a_spec}"

    b0_iso = "2026-12-22T11:20:00Z"
    b1_iso = "2026-12-22T11:20:30Z"
    b_spec = f"{b0_iso},{b1_iso}"
    b0_ms = gate.parse_utc_ms(b0_iso)
    b1_p_ms = gate.parse_utc_ms(b1_iso) + 5 * MINUTE
    b1_p_iso = gate.format_utc_ms(b1_p_ms)

    clean_j = _steady_journal(
        250, 250, start_ms=a0_ms, end_ms=b1_p_ms, narrow_start_ms=a1_p_ms, narrow_end_ms=b0_ms, compare_close=True
    )
    diff_line = _differs_entry(NODES[0], a1_p_ms + 5 * MINUTE, auth_id="gwa-retry-diff")
    pre_diff_line = _differs_entry(NODES[0], a0_ms - 1_000, auth_id="gwa-before-span")

    # Closing read without fastpath.settle_differs exits 0.
    rc_clean, out_clean, err_clean = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        configured_weight=50,
        closing=True,
        scope="pool",
        applied=a_spec,
        next_applied=b_spec,
        previous_end=a1_p_iso,
        handoff=a_handoff,
        edge_lb=[],
        other_lb=[],
        journal=clean_j,
        compare=None,
    )
    assert rc_clean == 0 and out_clean is not None, err_clean
    assert out_clean["gates"]["comparison"]["state"] == "skipped"

    # A fastpath.settle_differs line before A0 does not stop the closing read.
    rc_pre, out_pre, err_pre = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        configured_weight=50,
        closing=True,
        scope="pool",
        applied=a_spec,
        next_applied=b_spec,
        previous_end=a1_p_iso,
        handoff=a_handoff,
        edge_lb=[],
        other_lb=[],
        journal=[*clean_j, pre_diff_line],
        compare=None,
    )
    assert rc_pre == 0 and out_pre is not None, err_pre
    assert out_pre["gates"]["comparison"]["state"] == "skipped"

    # A fastpath.settle_differs line inside the closing span stops as a comparison failure.
    rc_diff, out_diff, err_diff = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        configured_weight=50,
        closing=True,
        scope="pool",
        applied=a_spec,
        next_applied=b_spec,
        previous_end=a1_p_iso,
        handoff=a_handoff,
        edge_lb=[],
        other_lb=[],
        journal=[*clean_j, diff_line],
        compare=None,
    )
    assert rc_diff == 4 and out_diff is not None, err_diff
    assert out_diff["gates"]["comparison"]["state"] == "stop"
    assert out_diff["gates"]["comparison"]["differs_lines"] == 1

    # End-to-end through the runbook's journal read and closing pool read:
    # stub gcloud filters entries by the actual clauses in the runbook query.
    bash = shutil.which("bash") or "/bin/bash"
    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    blocks = [textwrap.dedent(b) for b in re.findall(r"```bash\n(.*?)```", step5, flags=re.S)]
    journal_block = next(b for b in blocks if "fastpath edge settle pass total: " in b)
    closing_block = next(b for b in blocks if "--closing --next-applied" in b)
    assert (
        '((labels.\\"unit\\"=\\"fastpath.service\\" AND ('
        'jsonPayload.MESSAGE:\\"fastpath edge settle pass total: \\" '
        'OR jsonPayload.MESSAGE:\\"fastpath edge settles total: metric=edge_settles \\" '
        'OR jsonPayload.MESSAGE=~\\"^fastpath[.]settle_differs \\"'
        ')) OR (jsonPayload.UNIT=\\"fastpath.service\\" AND jsonPayload.MESSAGE:\\"Started fastpath.service\\"))'
    ) in " ".join(journal_block.split())

    work = tmp_path / "rb_close_differs"
    work.mkdir()
    sbin = work / "bin"
    sbin.mkdir()
    (sbin / "python3").symlink_to(sys.executable)
    (sbin / "gcloud").write_text(
        f"#!{sys.executable}\n"
        "import json, os, re, sys\n"
        "query = sys.argv[3]\n"
        "all_entries = json.loads(open(os.environ['ALL_JOURNAL'], encoding='utf-8').read())\n"
        "m = re.search(r'\\(labels\\.\"unit\"=\"fastpath\\.service\" AND \\(([^)]+)\\)\\)', query)\n"
        "assert m, query\n"
        "assert '(jsonPayload.UNIT=\"fastpath.service\" AND jsonPayload.MESSAGE:\"Started fastpath.service\")' in query, query\n"
        "unit_terms = re.findall(r'jsonPayload\\.MESSAGE:\"([^\"]+)\"', m.group(1))\n"
        "unit_patterns = re.findall(r'jsonPayload\\.MESSAGE=~\"([^\"]+)\"', m.group(1))\n"
        "selected = []\n"
        "for e in all_entries:\n"
        "    msg = e['jsonPayload']['MESSAGE']\n"
        "    unit = e['labels'].get('unit')\n"
        "    if unit == 'fastpath.service' and (any(t in msg for t in unit_terms) or any(re.search(p, msg) for p in unit_patterns)):\n"
        "        selected.append(e)\n"
        "    elif e['jsonPayload'].get('UNIT') == 'fastpath.service' and 'Started fastpath.service' in msg:\n"
        "        selected.append(e)\n"
        "print(json.dumps(selected))\n",
        encoding="utf-8",
    )
    (sbin / "gcloud").chmod(0o755)

    state = work / ".tr-settle-weight"
    state.mkdir()
    for h_iso in (START_ISO, HOUR2_ISO):
        tag = h_iso.replace(":", "")
        (state / f"edge_lb_{tag}.json").write_text(
            json.dumps(_wrap_lb(h_iso, [], backend=gate.EDGE_BACKEND)), encoding="utf-8"
        )
        (state / f"other_lb_{tag}.json").write_text(
            json.dumps(_wrap_lb(h_iso, [], backend=gate.OTHER_BACKEND)), encoding="utf-8"
        )
    (state / "configured_weight.txt").write_text("50\n", encoding="utf-8")
    (state / "last_pool_end.txt").write_text(f"{a1_p_iso}\n", encoding="utf-8")
    (state / "handoff.txt").write_text(f"{a_handoff}\n", encoding="utf-8")
    (state / "ramp.txt").write_text("2026-12-22T09:20:00Z,2026-12-22T09:20:30Z\n", encoding="utf-8")

    all_with_diff = work / "all_with_diff.json"
    all_with_diff.write_text(json.dumps([*clean_j, diff_line]), encoding="utf-8")
    all_clean = work / "all_clean.json"
    all_clean.write_text(json.dumps(clean_j), encoding="utf-8")
    base_env = {
        **os.environ,
        "HOME": str(work),
        "PATH": f"{sbin}:{os.environ['PATH']}",
        "J_START": "2026-12-22T10:15:00Z",
        "J_END": "2026-12-22T11:32:30Z",
    }

    res_j_diff = subprocess.run(  # noqa: S603
        [bash, "-c", journal_block],
        cwd=ROOT,
        env={**base_env, "ALL_JOURNAL": str(all_with_diff)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_j_diff.returncode == 0, res_j_diff.stderr
    res_cl_diff = subprocess.run(  # noqa: S603
        [bash, "-c", closing_block],
        cwd=ROOT,
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_cl_diff.returncode == 4, res_cl_diff.stdout + res_cl_diff.stderr
    assert json.loads(res_cl_diff.stdout)["gates"]["comparison"]["state"] == "stop"
    assert (state / "last_pool_end.txt").read_text(encoding="utf-8").strip() == a1_p_iso
    assert (state / "handoff.txt").read_text(encoding="utf-8").strip() == a_handoff

    res_j_ok = subprocess.run(  # noqa: S603
        [bash, "-c", journal_block],
        cwd=ROOT,
        env={**base_env, "ALL_JOURNAL": str(all_clean)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_j_ok.returncode == 0, res_j_ok.stderr
    res_cl_ok = subprocess.run(  # noqa: S603
        [bash, "-c", closing_block],
        cwd=ROOT,
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_cl_ok.returncode == 0, res_cl_ok.stdout + res_cl_ok.stderr
    assert (state / "last_pool_end.txt").read_text(encoding="utf-8").strip() == b1_p_iso
    assert (state / "handoff.txt").read_text(encoding="utf-8").strip() == f"50,{b_spec}"


def test_start_pool_handoff_binds_restart_to_held_weight(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """At weights 5, 50, and 100, a --start pool (closing or not) requires
    --handoff WEIGHT,B0,B1 matching --weight and a restart line at or after
    B1 + 5 minutes; --previous-end stays refused, and weight 1 keeps refusing
    --handoff with --start."""
    # Round 19 case: weight 5 applied 11:20:00Z..11:20:30Z; a restart at 09:50
    # while weight 1 was held cannot permit --start 10:00 at weight 5 so that
    # 200 clean passes from weight 1 inflate weight 5's >100 ms allowance from
    # 5 to 7 (hiding 6 passes over 100 ms out of 500 at weight 5).
    w5_apply_spec = "2026-12-22T11:20:00Z,2026-12-22T11:20:30Z"
    w5_handoff = f"5,{w5_apply_spec}"
    hour3_iso = "2026-12-22T13:00:00Z"
    hour3_ms = gate.parse_utc_ms(hour3_iso)
    j_r19 = _steady_journal(
        350,
        350,
        added_n1={"le_5ms": 344, "le_250ms": 6},
        start_ms=START_MS,
        end_ms=hour3_ms,
    )
    rc_r19, out_r19, err_r19 = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        scope="pool",
        start=START_ISO,
        end=hour3_iso,
        handoff=w5_handoff,
        restart_journal=[_systemd_start_entry(NODES[0], START_MS - 10 * MINUTE, process="p1")],
        edge_lb=[],
        other_lb=[],
        journal=j_r19,
    )
    assert rc_r19 == 2 and out_r19 is None
    assert "earlier than handoff apply end plus 5 minutes" in err_r19
    assert "2026-12-22T11:25:30Z" in err_r19

    # Exact B1 + 5 minutes boundary: B1 = 09:45:00Z -> B1 + 5m = 09:50:00Z,
    # inside (08:55:00Z, 09:55:00Z] for S = 10:00:00Z.
    b1_plus_5m = gate.parse_utc_ms("2026-12-22T09:50:00Z")
    bound_handoff = "5,2026-12-22T09:44:30Z,2026-12-22T09:45:00Z"
    clean_w5_j = _steady_journal(250, 250, start_ms=START_MS, end_ms=END_MS)

    rc_exact, out_exact, err_exact = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        scope="pool",
        start=START_ISO,
        end=END_ISO,
        handoff=bound_handoff,
        restart_journal=[_systemd_start_entry(NODES[0], b1_plus_5m, process="p1")],
        edge_lb=[],
        other_lb=[],
        journal=clean_w5_j,
    )
    assert rc_exact == 0 and out_exact is not None, err_exact
    assert out_exact["handoff"] == {"weight": 5, "applied": ["2026-12-22T09:44:30Z", "2026-12-22T09:45:00Z"]}

    rc_1ms_early, out_1ms_early, err_1ms_early = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        scope="pool",
        start=START_ISO,
        end=END_ISO,
        handoff=bound_handoff,
        restart_journal=[_systemd_start_entry(NODES[0], b1_plus_5m - 1, process="p1")],
        edge_lb=[],
        other_lb=[],
        journal=clean_w5_j,
    )
    assert rc_1ms_early == 2 and out_1ms_early is None
    assert "earlier than handoff apply end plus 5 minutes" in err_1ms_early
    assert "2026-12-22T09:50:00Z" in err_1ms_early

    # An earlier line in the window is ignored once a line at or after B1 + 5m is present.
    rc_mixed, out_mixed, err_mixed = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        scope="pool",
        start=START_ISO,
        end=END_ISO,
        handoff=bound_handoff,
        restart_journal=[
            _systemd_start_entry(NODES[0], b1_plus_5m - 1, process="p1"),
            _systemd_start_entry(NODES[1], b1_plus_5m, process="p2"),
        ],
        edge_lb=[],
        other_lb=[],
        journal=clean_w5_j,
    )
    assert rc_mixed == 0 and out_mixed is not None, err_mixed

    # Missing --handoff, wrong weight in --handoff, and --previous-end are refused
    # at weights 5, 50, and 100.
    for weight in (5, 50, 100):
        j_w = _steady_journal(500, 500, start_ms=START_MS, end_ms=END_MS)
        rc_no_ho, out_no_ho, err_no_ho = _run_gate(
            tmp_path,
            capsys,
            weight=weight,
            scope="pool",
            start=START_ISO,
            end=END_ISO,
            handoff=None,
            restart_journal=[_systemd_start_entry(NODES[0], b1_plus_5m, process="p1")],
            edge_lb=[],
            other_lb=[],
            journal=j_w,
        )
        assert rc_no_ho == 2 and out_no_ho is None and "--handoff" in err_no_ho, weight

        other_w = 50 if weight == 5 else 5
        rc_wrong_w, out_wrong_w, err_wrong_w = _run_gate(
            tmp_path,
            capsys,
            weight=weight,
            scope="pool",
            start=START_ISO,
            end=END_ISO,
            handoff=f"{other_w},2026-12-22T09:44:30Z,2026-12-22T09:45:00Z",
            restart_journal=[_systemd_start_entry(NODES[0], b1_plus_5m, process="p1")],
            edge_lb=[],
            other_lb=[],
            journal=j_w,
        )
        assert rc_wrong_w == 2 and out_wrong_w is None, weight
        assert "--handoff" in err_wrong_w and "--weight" in err_wrong_w, weight

        rc_prev, out_prev, err_prev = _run_gate(
            tmp_path,
            capsys,
            weight=weight,
            scope="pool",
            start=START_ISO,
            end=END_ISO,
            previous_end=START_ISO,
            handoff=f"{weight},2026-12-22T09:44:30Z,2026-12-22T09:45:00Z",
            restart_journal=[_systemd_start_entry(NODES[0], b1_plus_5m, process="p1")],
            edge_lb=[],
            other_lb=[],
            journal=j_w,
        )
        assert rc_prev == 2 and out_prev is None and "--previous-end" in err_prev, weight

    # Weight 1 with --start refuses --handoff and accepts omitting it.
    clean_w1_j = _steady_journal(50, 50, start_ms=START_MS, end_ms=END_MS)
    rc_w1_ho, out_w1_ho, err_w1_ho = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=START_ISO,
        end=END_ISO,
        handoff="1,2026-12-22T09:44:30Z,2026-12-22T09:45:00Z",
        restart_journal=[_systemd_start_entry(NODES[0], b1_plus_5m, process="p1")],
        edge_lb=[],
        other_lb=[],
        journal=clean_w1_j,
    )
    assert rc_w1_ho == 2 and out_w1_ho is None and "--handoff" in err_w1_ho

    rc_w1_ok, out_w1_ok, err_w1_ok = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=START_ISO,
        end=END_ISO,
        handoff=None,
        restart_journal=[_systemd_start_entry(NODES[0], b1_plus_5m, process="p1")],
        edge_lb=[],
        other_lb=[],
        journal=clean_w1_j,
    )
    assert rc_w1_ok == 0 and out_w1_ok is not None, err_w1_ok
    assert "handoff" not in out_w1_ok

    # Closing read at weight 5 with --start follows the same rules.
    next_spec = "2026-12-22T12:20:00Z,2026-12-22T12:20:30Z"
    next_b0 = gate.parse_utc_ms("2026-12-22T12:20:00Z")
    next_b1_p = gate.parse_utc_ms("2026-12-22T12:20:30Z") + 5 * MINUTE
    close_w5_j = _steady_journal(
        250,
        250,
        start_ms=START_MS,
        end_ms=next_b1_p,
        narrow_start_ms=START_MS,
        narrow_end_ms=next_b0,
        compare_close=True,
    )

    rc_cl_r19, out_cl_r19, err_cl_r19 = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        configured_weight=50,
        closing=True,
        scope="pool",
        start=START_ISO,
        next_applied=next_spec,
        handoff=w5_handoff,
        restart_journal=[_systemd_start_entry(NODES[0], START_MS - 10 * MINUTE, process="p1")],
        edge_lb=[],
        other_lb=[],
        journal=close_w5_j,
    )
    assert rc_cl_r19 == 2 and out_cl_r19 is None
    assert "earlier than handoff apply end plus 5 minutes" in err_cl_r19

    rc_cl_exact, out_cl_exact, err_cl_exact = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        configured_weight=50,
        closing=True,
        scope="pool",
        start=START_ISO,
        next_applied=next_spec,
        handoff=bound_handoff,
        restart_journal=[_systemd_start_entry(NODES[0], b1_plus_5m, process="p1")],
        edge_lb=[],
        other_lb=[],
        journal=close_w5_j,
    )
    assert rc_cl_exact == 0 and out_cl_exact is not None, err_cl_exact

    rc_cl_early, out_cl_early, err_cl_early = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        configured_weight=50,
        closing=True,
        scope="pool",
        start=START_ISO,
        next_applied=next_spec,
        handoff=bound_handoff,
        restart_journal=[_systemd_start_entry(NODES[0], b1_plus_5m - 1, process="p1")],
        edge_lb=[],
        other_lb=[],
        journal=close_w5_j,
    )
    assert rc_cl_early == 2 and out_cl_early is None
    assert "earlier than handoff apply end plus 5 minutes" in err_cl_early

    for lbl, kw in (
        ("closing_missing_handoff", {"handoff": None}),
        ("closing_wrong_weight", {"handoff": "50,2026-12-22T09:44:30Z,2026-12-22T09:45:00Z"}),
        ("closing_with_previous_end", {"handoff": bound_handoff, "previous_end": START_ISO}),
    ):
        rc_cb, out_cb, _ = _run_gate(
            tmp_path,
            capsys,
            weight=5,
            configured_weight=50,
            closing=True,
            scope="pool",
            start=START_ISO,
            next_applied=next_spec,
            restart_journal=[_systemd_start_entry(NODES[0], b1_plus_5m, process="p1")],
            edge_lb=[],
            other_lb=[],
            journal=close_w5_j,
            **kw,
        )
        assert rc_cb == 2 and out_cb is None, lbl

    # Runbook step 5 describes --handoff on --start pools at weights 5, 50,
    # and 100 and why in the closing-read paragraph, the input-check list,
    # and the prescribed-restart rule.
    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    flat = " ".join(step5.split())
    for required in (
        "on a fresh `--start` pool after a prescribed restart at weights `5`, `50`, and `100`, closing reads included, pass `--handoff` without `--previous-end` so the restart line is verified to fall at or after `B1 + 5 minutes` when the weight was surely held and passes from an earlier weight cannot count toward the pool",
        "At weights `5`, `50`, and `100`, a `--start` pool read (closing reads included) must also pass `--handoff WEIGHT,B0,B1` (its `WEIGHT` must equal `--weight`), and the qualifying restart line must be at or after `B1 + 5 minutes` (when the weight was surely held) so passes from an earlier weight cannot count toward the pool",
        "at weights `5`, `50`, and `100` (closing reads included) also pass `--handoff` from `$HOME/.tr-settle-weight/handoff.txt` (omitted and refused at weights `0` and `1`, since weight `0` sends the edge no settles) so the restart line is verified to fall at or after `B1 + 5 minutes` when the weight was surely held.",
    ):
        assert required in flat, required


def test_systemd_start_line_exact_unit_and_syslog_identifier(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Only systemd's start of fastpath.service itself counts: MESSAGE must
    match ^Started fastpath\\.service( - .*)?\\.$, with UNIT fastpath.service
    and SYSLOG_IDENTIFIER systemd (required in the restart journal and checked
    when present in the journal read)."""
    clean_j = _steady_journal(50, 50, start_ms=START_MS, end_ms=END_MS)
    t_mid = START_MS + 30 * MINUTE
    p2 = _steady_journal(50, 50, start_ms=START_MS, end_ms=END_MS)[8:]

    def journal_with_start_entry(start_entry: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            _pass_entry(NODES[0], "a", START_MS - 10 * MINUTE, START_MS - 30_000, added={"le_5ms": 50}),
            _pass_entry(NODES[0], "a", START_MS - 10 * MINUTE, START_MS + 30_000, added={"le_5ms": 50}),
            _pass_entry(NODES[0], "a", START_MS - 10 * MINUTE, t_mid, added={"le_5ms": 100}, last=1),
            _settle_entry(NODES[0], "a", START_MS - 30_000, totals={"arrived": 50, "same": 50}),
            _settle_entry(NODES[0], "a", START_MS + 30_000, totals={"arrived": 50, "same": 50}),
            _settle_entry(NODES[0], "a", t_mid, totals={"arrived": 100, "same": 100}, last=1),
            start_entry,
            _start_pass_entry(NODES[0], "b", t_mid + 1_000),
            _pass_entry(NODES[0], "b", t_mid + 1_000, END_MS - 30_000, added={"le_5ms": 50}),
            _pass_entry(NODES[0], "b", t_mid + 1_000, END_MS + 30_000, added={"le_5ms": 50}),
            _settle_entry(NODES[0], "b", END_MS - 30_000, totals={"arrived": 50, "same": 50}),
            _settle_entry(NODES[0], "b", END_MS + 30_000, totals={"arrived": 50, "same": 50}),
            *p2,
        ]

    # Real node form naming the release is accepted in both restart journal and
    # journal read; bare form and other descriptions are still valid systemd
    # starts in the journal read, while in the restart journal they do not
    # count toward --release (refused when alone, ignored beside a matching start).
    exact_release_msg = f"Started fastpath.service - TrustedRouter fast admission node ({TEST_RELEASE})."
    rc_rj_ok, out_rj_ok, err_rj_ok = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=START_ISO,
        end=END_ISO,
        restart_journal=[_systemd_start_entry(NODES[0], START_MS - 10 * MINUTE, message=exact_release_msg, process="p1")],
        edge_lb=[],
        other_lb=[],
        journal=clean_j,
    )
    assert rc_rj_ok == 0 and out_rj_ok is not None, err_rj_ok

    for msg in (
        exact_release_msg,
        "Started fastpath.service - TrustedRouter fast admission node (tr-fastpath-21 release abc123).",
        "Started fastpath.service.",
    ):
        real_j = _systemd_start_entry(NODES[0], t_mid, message=msg, process="b")
        rc_j, out_j, err_j = _run_gate(
            tmp_path,
            capsys,
            weight=0,
            scope="hour",
            start=START_ISO,
            end=END_ISO,
            edge_lb=[],
            other_lb=[],
            journal=journal_with_start_entry(real_j),
        )
        assert rc_j == 0 and out_j is not None, (msg, err_j)

    for non_matching_msg in (
        "Started fastpath.service - TrustedRouter fast admission node (tr-fastpath-21 release abc123).",
        "Started fastpath.service.",
        f"Started fastpath.service - TrustedRouter fast admission node ({OLD_RELEASE}).",
    ):
        non_match_rj = _systemd_start_entry(NODES[0], START_MS - 10 * MINUTE, message=non_matching_msg)
        rc_nm, out_nm, err_nm = _run_gate(
            tmp_path,
            capsys,
            weight=1,
            scope="pool",
            start=START_ISO,
            end=END_ISO,
            restart_journal=[non_match_rj],
            edge_lb=[],
            other_lb=[],
            journal=clean_j,
        )
        assert rc_nm == 2 and out_nm is None and "--release" in err_nm, (non_matching_msg, err_nm)

        rc_nm_beside, out_nm_beside, err_nm_beside = _run_gate(
            tmp_path,
            capsys,
            weight=1,
            scope="pool",
            start=START_ISO,
            end=END_ISO,
            restart_journal=[
                non_match_rj,
                _systemd_start_entry(NODES[0], START_MS - 8 * MINUTE, message=exact_release_msg, process="p1"),
            ],
            edge_lb=[],
            other_lb=[],
            journal=clean_j,
        )
        assert rc_nm_beside == 0 and out_nm_beside is not None, (non_matching_msg, err_nm_beside)

    # Another unit's start line (Started fastpath.service-check.service - x.)
    # and near-miss messages are refused in the restart journal and not taken
    # as start lines in the journal read.
    for bad_msg, bad_unit in (
        ("Started fastpath.service-check.service - x.", "fastpath.service-check.service"),
        ("Started fastpath.service-check.service - x.", "fastpath.service"),
        ("Started fastpath.service-check.service.", "fastpath.service"),
        ("Started fastpath.service", "fastpath.service"),
        ("Started fastpath.service - no period", "fastpath.service"),
        ("Started fastpath.service extra.", "fastpath.service"),
    ):
        bad_rj = _systemd_start_entry(NODES[0], START_MS - 10 * MINUTE, message=bad_msg, unit=bad_unit)
        rc_brj, out_brj, err_brj = _run_gate(
            tmp_path,
            capsys,
            weight=1,
            scope="pool",
            start=START_ISO,
            end=END_ISO,
            restart_journal=[bad_rj],
            edge_lb=[],
            other_lb=[],
            journal=clean_j,
        )
        assert rc_brj == 2 and out_brj is None and "Started fastpath.service" in err_brj, (bad_msg, bad_unit)

        bad_j = _systemd_start_entry(NODES[0], t_mid, message=bad_msg, unit=bad_unit)
        rc_bj, out_bj, err_bj = _run_gate(
            tmp_path,
            capsys,
            weight=0,
            scope="hour",
            start=START_ISO,
            end=END_ISO,
            edge_lb=[],
            other_lb=[],
            journal=journal_with_start_entry(bad_j),
        )
        assert rc_bj == 2 and out_bj is None and "does not parse" in err_bj, (bad_msg, bad_unit, err_bj)

    # In the restart journal, missing or wrong UNIT or SYSLOG_IDENTIFIER is refused.
    for label, unit_val, ident_val in (
        ("missing_unit", _UNSET, "systemd"),
        ("wrong_unit", "fastpath.service-check.service", "systemd"),
        ("none_unit", None, "systemd"),
        ("missing_syslog_id", "fastpath.service", _UNSET),
        ("wrong_syslog_id", "fastpath.service", "fastpath"),
        ("none_syslog_id", "fastpath.service", None),
    ):
        bad_entry = _systemd_start_entry(
            NODES[0], START_MS - 10 * MINUTE, unit=unit_val, syslog_identifier=ident_val
        )
        rc_f, out_f, err_f = _run_gate(
            tmp_path,
            capsys,
            weight=1,
            scope="pool",
            start=START_ISO,
            end=END_ISO,
            restart_journal=[bad_entry],
            edge_lb=[],
            other_lb=[],
            journal=clean_j,
        )
        assert rc_f == 2 and out_f is None and "Started fastpath.service" in err_f, (label, err_f)

    # In the journal read, omitted UNIT or SYSLOG_IDENTIFIER is accepted, while
    # a present wrong UNIT or SYSLOG_IDENTIFIER is not taken as a start line.
    for label, unit_val, ident_val, want_rc in (
        ("omitted_both", _UNSET, _UNSET, 0),
        ("omitted_unit", _UNSET, "systemd", 0),
        ("omitted_syslog_id", "fastpath.service", _UNSET, 0),
        ("wrong_unit", "fastpath.service-check.service", "systemd", 2),
        ("wrong_syslog_id", "fastpath.service", "logger", 2),
    ):
        j_entry = _systemd_start_entry(NODES[0], t_mid, unit=unit_val, syslog_identifier=ident_val, process="b")
        rc_jf, out_jf, err_jf = _run_gate(
            tmp_path,
            capsys,
            weight=0,
            scope="hour",
            start=START_ISO,
            end=END_ISO,
            edge_lb=[],
            other_lb=[],
            journal=journal_with_start_entry(j_entry),
        )
        assert rc_jf == want_rc, (label, err_jf)
        if want_rc == 0:
            assert out_jf is not None, label
        else:
            assert out_jf is None, label


def test_closing_read_journal_requires_compare_close_at_end_plus_5m(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """On a closing read without --compare, --journal must carry each active
    process's first settles total at or after E + 5 minutes (or last=1), accepts
    lines through E + 7 minutes, takes differs delta to that closing line, and
    the runbook's closing journal read covers through E + 7 minutes."""
    a0_iso = "2026-12-22T10:20:00Z"
    a1_iso = "2026-12-22T10:20:30Z"
    a_spec = f"{a0_iso},{a1_iso}"
    a0_ms = gate.parse_utc_ms(a0_iso)
    a1_p_ms = gate.parse_utc_ms(a1_iso) + 5 * MINUTE
    a1_p_iso = gate.format_utc_ms(a1_p_ms)
    a_handoff = f"5,{a_spec}"

    b0_iso = "2026-12-22T11:20:00Z"
    b1_iso = "2026-12-22T11:20:30Z"
    b_spec = f"{b0_iso},{b1_iso}"
    b0_ms = gate.parse_utc_ms(b0_iso)
    b1_p_ms = gate.parse_utc_ms(b1_iso) + 5 * MINUTE
    b1_p_iso = gate.format_utc_ms(b1_p_ms)
    started = a0_ms - 10 * MINUTE

    base_no_cmp_close = _steady_journal(
        250, 250, start_ms=a0_ms, end_ms=b1_p_ms, narrow_start_ms=a1_p_ms, narrow_end_ms=b0_ms
    )
    p2_cmp_close = _settle_entry(
        NODES[1], "p2", b1_p_ms + 5 * MINUTE + 30_000, totals={"arrived": 350, "same": 350}
    )

    # Round 19 case: journal has both pass closes (narrow and wide), and p2
    # closes past E + 5 minutes, but p1's settles lines stop at E + 30s with
    # no last=1 -> refused (exit 2).
    rc_r19, out_r19, err_r19 = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        configured_weight=50,
        closing=True,
        scope="pool",
        applied=a_spec,
        next_applied=b_spec,
        previous_end=a1_p_iso,
        handoff=a_handoff,
        edge_lb=[],
        other_lb=[],
        journal=[*base_no_cmp_close, p2_cmp_close],
        compare=None,
    )
    assert rc_r19 == 2 and out_r19 is None
    assert "p1" in err_r19 and "E + 5 minutes" in err_r19 and "last=1" in err_r19

    # Exact E + 5 minutes boundary: accepted at E + 5m, refused 1 ms earlier.
    for offset_ms, want_rc in ((0, 0), (-1, 2)):
        p1_close = _settle_entry(
            NODES[0], "p1", b1_p_ms + 5 * MINUTE + offset_ms, totals={"arrived": 350, "same": 350}
        )
        rc_b, out_b, err_b = _run_gate(
            tmp_path,
            capsys,
            weight=5,
            configured_weight=50,
            closing=True,
            scope="pool",
            applied=a_spec,
            next_applied=b_spec,
            previous_end=a1_p_iso,
            handoff=a_handoff,
            edge_lb=[],
            other_lb=[],
            journal=[*base_no_cmp_close, p1_close, p2_cmp_close],
            compare=None,
        )
        assert rc_b == want_rc, (offset_ms, err_b)
        if want_rc == 0:
            assert out_b is not None and out_b["end"] == b1_p_iso, offset_ms
        else:
            assert out_b is None and "E + 5 minutes" in err_b, (offset_ms, err_b)

    # A closing read without --compare ends where its export does: a line of the
    # last millisecond before E + 7 minutes is accepted, and one at E + 7 minutes
    # is refused; a periodic pass line at E + 6 minutes does not change wide pass
    # totals.
    p1_at_5m = _settle_entry(
        NODES[0], "p1", b1_p_ms + 5 * MINUTE, totals={"arrived": 350, "same": 350}
    )
    p1_pass_6m = _pass_entry(
        NODES[0], "p1", started, b1_p_ms + 6 * MINUTE, added={"le_5ms": 350, "gt_1s": 5}
    )
    for tail_offset_ms, want_rc in ((-1, 0), (0, 2)):
        p1_tail = _settle_entry(
            NODES[0], "p1", b1_p_ms + 7 * MINUTE + tail_offset_ms, totals={"arrived": 355, "same": 355}
        )
        rc_t, out_t, err_t = _run_gate(
            tmp_path,
            capsys,
            weight=5,
            configured_weight=50,
            closing=True,
            scope="pool",
            applied=a_spec,
            next_applied=b_spec,
            previous_end=a1_p_iso,
            handoff=a_handoff,
            edge_lb=[],
            other_lb=[],
            journal=[*base_no_cmp_close, p1_at_5m, p1_pass_6m, p1_tail, p2_cmp_close],
            compare=None,
        )
        assert rc_t == want_rc, (tail_offset_ms, err_t)
        if want_rc == 0:
            assert out_t is not None and out_t["totals"]["over_1s"] == 0, tail_offset_ms
        else:
            assert out_t is None and "outside allowed span" in err_t, (tail_offset_ms, err_t)

    # A restart before E (p1_old stops cleanly at t_stop_mid and p1_new starts
    # at t_start_new >= A0) refuses the closing pool read (exit 2).
    t_stop_mid = a1_p_ms + 20 * MINUTE
    t_start_new = t_stop_mid + 10_000
    j_last_before_e = [
        _pass_entry(NODES[0], "p1_old", started, a0_ms - 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "p1_old", started, a1_p_ms + 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "p1_old", started, t_stop_mid, added={"le_5ms": 200}, last=1),
        _settle_entry(NODES[0], "p1_old", a0_ms - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "p1_old", t_stop_mid, totals={"arrived": 200, "same": 200}, last=1),
        _systemd_start_entry(NODES[0], t_start_new, process="p1"),
        _start_pass_entry(NODES[0], "p1_new", t_start_new),
        _pass_entry(NODES[0], "p1_new", t_start_new, b0_ms - 30_000, added={"le_5ms": 150}),
        _pass_entry(NODES[0], "p1_new", t_start_new, b1_p_ms + 30_000, added={"le_5ms": 150}),
        _settle_entry(NODES[0], "p1_new", b0_ms - 30_000, totals={"arrived": 150, "same": 150}),
        _settle_entry(NODES[0], "p1_new", b1_p_ms + 5 * MINUTE, totals={"arrived": 150, "same": 150}),
        *base_no_cmp_close[8:],
        p2_cmp_close,
    ]
    rc_lb, out_lb, err_lb = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        configured_weight=50,
        closing=True,
        scope="pool",
        applied=a_spec,
        next_applied=b_spec,
        previous_end=a1_p_iso,
        handoff=a_handoff,
        edge_lb=[],
        other_lb=[],
        journal=j_last_before_e,
        compare=None,
    )
    assert rc_lb == 2 and out_lb is None, err_lb
    assert NODES[0] in err_lb and "p1_new" in err_lb and str(t_start_new) in err_lb

    # Stopping cleanly at E + 2 minutes (last=1 before E + 5 minutes) is also accepted.
    j_last_after_e = [
        *base_no_cmp_close,
        _settle_entry(NODES[0], "p1", b1_p_ms + 2 * MINUTE, totals={"arrived": 350, "same": 350}, last=1),
        _pass_entry(NODES[0], "p1", started, b1_p_ms + 2 * MINUTE, added={"le_5ms": 350}, last=1),
        p2_cmp_close,
    ]
    rc_la, out_la, err_la = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        configured_weight=50,
        closing=True,
        scope="pool",
        applied=a_spec,
        next_applied=b_spec,
        previous_end=a1_p_iso,
        handoff=a_handoff,
        edge_lb=[],
        other_lb=[],
        journal=j_last_after_e,
        compare=None,
    )
    assert rc_la == 0 and out_la is not None, err_la

    # A differs increase in a line after E (at E + 4m) and at the closing line
    # (at E + 5m) fails the comparison gate (exit 4).
    j_diff_after_e = [
        *base_no_cmp_close,
        _settle_entry(
            NODES[0], "p1", b1_p_ms + 4 * MINUTE, totals={"arrived": 351, "same": 350, "differs": 1}
        ),
        _settle_entry(
            NODES[0], "p1", b1_p_ms + 5 * MINUTE, totals={"arrived": 351, "same": 350, "differs": 1}
        ),
        p2_cmp_close,
    ]
    rc_df, out_df, err_df = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        configured_weight=50,
        closing=True,
        scope="pool",
        applied=a_spec,
        next_applied=b_spec,
        previous_end=a1_p_iso,
        handoff=a_handoff,
        edge_lb=[],
        other_lb=[],
        journal=j_diff_after_e,
        compare=None,
    )
    assert rc_df == 4 and out_df is not None, err_df
    assert out_df["gates"]["comparison"]["state"] == "stop"
    assert out_df["gates"]["comparison"]["differs_delta"] == 1

    # A differs increase only AFTER the closing line (at E + 6m, after a clean
    # closing line at E + 5m) does not count in differs_delta because the delta
    # is taken to the closing line, not the latest.
    j_diff_after_close = [
        *base_no_cmp_close,
        _settle_entry(NODES[0], "p1", b1_p_ms + 5 * MINUTE, totals={"arrived": 350, "same": 350}),
        _settle_entry(
            NODES[0], "p1", b1_p_ms + 6 * MINUTE, totals={"arrived": 351, "same": 350, "differs": 1}
        ),
        p2_cmp_close,
    ]
    rc_dc, out_dc, err_dc = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        configured_weight=50,
        closing=True,
        scope="pool",
        applied=a_spec,
        next_applied=b_spec,
        previous_end=a1_p_iso,
        handoff=a_handoff,
        edge_lb=[],
        other_lb=[],
        journal=j_diff_after_close,
        compare=None,
    )
    assert rc_dc == 0 and out_dc is not None, err_dc

    # Trailing systemd start on a closing read without --compare: at or after E
    # (b1_p_ms) is allowed; 1 ms before E is refused as unmatched.
    clean_close_j = [*base_no_cmp_close, p1_at_5m, p2_cmp_close]
    for sys_at, want_rc in (
        (b1_p_ms, 0),
        (b1_p_ms - 1, 2),
    ):
        rc_ts, out_ts, err_ts = _run_gate(
            tmp_path,
            capsys,
            weight=5,
            configured_weight=50,
            closing=True,
            scope="pool",
            applied=a_spec,
            next_applied=b_spec,
            previous_end=a1_p_iso,
            handoff=a_handoff,
            edge_lb=[],
            other_lb=[],
            journal=[*clean_close_j, _systemd_start_entry(NODES[0], sys_at)],
            compare=None,
        )
        assert rc_ts == want_rc, (sys_at, err_ts)
        if want_rc == 0:
            assert out_ts is not None, sys_at
        else:
            assert out_ts is None and "unmatched systemd start" in err_ts, (sys_at, err_ts)

    # When --compare is supplied on a closing read, --compare enforces E + 5m
    # while --journal stays at E + 3m.
    cmp_close = [
        _settle_entry(NODES[0], "p1", a0_ms - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "p1", b1_p_ms + 5 * MINUTE, totals={"arrived": 350, "same": 350}),
        _settle_entry(NODES[1], "p2", a0_ms - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[1], "p2", b1_p_ms + 5 * MINUTE, totals={"arrived": 350, "same": 350}),
    ]
    rc_with_cmp, out_with_cmp, err_with_cmp = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        configured_weight=50,
        closing=True,
        scope="pool",
        applied=a_spec,
        next_applied=b_spec,
        previous_end=a1_p_iso,
        handoff=a_handoff,
        edge_lb=[],
        other_lb=[],
        journal=base_no_cmp_close,
        compare=cmp_close,
    )
    assert rc_with_cmp == 0 and out_with_cmp is not None, err_with_cmp
    assert out_with_cmp["gates"]["comparison"]["state"] == "met"

    # A closing read with --start (restarted pool) without --compare enforces
    # the same E + 5 minutes / last=1 rule on --journal.
    start_close_no_5m = _steady_journal(
        250, 250, start_ms=START_MS, end_ms=b1_p_ms, narrow_start_ms=START_MS, narrow_end_ms=b0_ms
    )
    rc_sc_ref, out_sc_ref, err_sc_ref = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        configured_weight=50,
        closing=True,
        scope="pool",
        start=START_ISO,
        next_applied=b_spec,
        handoff="5,2026-12-22T09:44:30Z,2026-12-22T09:45:00Z",
        restart_journal=[_systemd_start_entry(NODES[0], START_MS - 10 * MINUTE, process="p1")],
        edge_lb=[],
        other_lb=[],
        journal=start_close_no_5m,
        compare=None,
    )
    assert rc_sc_ref == 2 and out_sc_ref is None and "E + 5 minutes" in err_sc_ref

    start_close_ok = _steady_journal(
        250,
        250,
        start_ms=START_MS,
        end_ms=b1_p_ms,
        narrow_start_ms=START_MS,
        narrow_end_ms=b0_ms,
        compare_close=True,
    )
    rc_sc_ok, out_sc_ok, err_sc_ok = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        configured_weight=50,
        closing=True,
        scope="pool",
        start=START_ISO,
        next_applied=b_spec,
        handoff="5,2026-12-22T09:44:30Z,2026-12-22T09:45:00Z",
        restart_journal=[_systemd_start_entry(NODES[0], START_MS - 10 * MINUTE, process="p1")],
        edge_lb=[],
        other_lb=[],
        journal=start_close_ok,
        compare=None,
    )
    assert rc_sc_ok == 0 and out_sc_ok is not None, err_sc_ok

    # Runbook closing journal read wording and end-to-end check through E + 7m.
    bash = shutil.which("bash") or "/bin/bash"
    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    flat = " ".join(step5.split())
    for required in (
        "through `E + 7 minutes`, run no earlier than `E + 7 minutes`, on a closing pool read without `--compare`",
        "J_START=2026-12-22T10:15:00Z` and `J_END=2026-12-22T11:32:30Z`",
        "its first line at or after `E + 5 minutes` or its `last=1` line in `--compare` and in `--journal` on a closing read without `--compare`, or its latest line in `--journal` otherwise",
        "A process with neither closing line in `--compare`, or in `--journal` on a closing read without `--compare`, fails the read (read again later)",
    ):
        assert required in flat, required

    blocks = [textwrap.dedent(b) for b in re.findall(r"```bash\n(.*?)```", step5, flags=re.S)]
    journal_block = next(b for b in blocks if "fastpath edge settle pass total: " in b)
    closing_block = next(b for b in blocks if "--closing --next-applied" in b)

    work = tmp_path / "rb_close_7m"
    work.mkdir()
    sbin = work / "bin"
    sbin.mkdir()
    (sbin / "python3").symlink_to(sys.executable)
    (sbin / "gcloud").write_text(
        f"#!{sys.executable}\n"
        "import datetime as dt, json, os, re, sys\n"
        "query = sys.argv[3]\n"
        "j_start = re.search(r'timestamp>=\"([^\"]+)\"', query).group(1)\n"
        "j_end = re.search(r'timestamp<\"([^\"]+)\"', query).group(1)\n"
        "def to_dt(s):\n"
        "    return dt.datetime.fromisoformat(s.replace('Z', '+00:00'))\n"
        "lo, hi = to_dt(j_start), to_dt(j_end)\n"
        "entries = json.loads(open(os.environ['ALL_JOURNAL'], encoding='utf-8').read())\n"
        "print(json.dumps([e for e in entries if lo <= to_dt(e['timestamp']) < hi]))\n",
        encoding="utf-8",
    )
    (sbin / "gcloud").chmod(0o755)
    state = work / ".tr-settle-weight"
    state.mkdir()
    for h_iso in (START_ISO, HOUR2_ISO):
        tag = h_iso.replace(":", "")
        (state / f"edge_lb_{tag}.json").write_text(
            json.dumps(_wrap_lb(h_iso, [], backend=gate.EDGE_BACKEND)), encoding="utf-8"
        )
        (state / f"other_lb_{tag}.json").write_text(
            json.dumps(_wrap_lb(h_iso, [], backend=gate.OTHER_BACKEND)), encoding="utf-8"
        )
    (state / "configured_weight.txt").write_text("50\n", encoding="utf-8")
    (state / "last_pool_end.txt").write_text(f"{a1_p_iso}\n", encoding="utf-8")
    (state / "handoff.txt").write_text(f"{a_handoff}\n", encoding="utf-8")
    (state / "ramp.txt").write_text("2026-12-22T09:20:00Z,2026-12-22T09:20:30Z\n", encoding="utf-8")

    all_delayed = work / "all_delayed.json"
    all_delayed.write_text(json.dumps(j_diff_after_e), encoding="utf-8")
    rb_env = {**os.environ, "HOME": str(work), "PATH": f"{sbin}:{os.environ['PATH']}", "ALL_JOURNAL": str(all_delayed)}

    # Reading only to E + 3m (11:28:30Z) misses the closing settles line -> refused (exit 2).
    res_short_j = subprocess.run(  # noqa: S603
        [bash, "-c", journal_block],
        cwd=ROOT,
        env={**rb_env, "J_START": "2026-12-22T10:15:00Z", "J_END": "2026-12-22T11:28:30Z"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_short_j.returncode == 0, res_short_j.stderr
    res_short_cl = subprocess.run(  # noqa: S603
        [bash, "-c", closing_block],
        cwd=ROOT,
        env=rb_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_short_cl.returncode == 2 and res_short_cl.stdout == ""
    assert (state / "last_pool_end.txt").read_text(encoding="utf-8").strip() == a1_p_iso

    # Reading through E + 7m (11:32:30Z) catches the delayed differs at E + 4m -> stop (exit 4).
    res_full_j = subprocess.run(  # noqa: S603
        [bash, "-c", journal_block],
        cwd=ROOT,
        env={**rb_env, "J_START": "2026-12-22T10:15:00Z", "J_END": "2026-12-22T11:32:30Z"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_full_j.returncode == 0, res_full_j.stderr
    res_full_cl = subprocess.run(  # noqa: S603
        [bash, "-c", closing_block],
        cwd=ROOT,
        env=rb_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_full_cl.returncode == 4, res_full_cl.stdout + res_full_cl.stderr
    assert json.loads(res_full_cl.stdout)["gates"]["comparison"]["state"] == "stop"
    assert (state / "last_pool_end.txt").read_text(encoding="utf-8").strip() == a1_p_iso
    assert (state / "handoff.txt").read_text(encoding="utf-8").strip() == a_handoff

    # Clean journal read through E + 7m (11:32:30Z) exits 0 and publishes the handoff.
    all_clean_7m = work / "all_clean_7m.json"
    all_clean_7m.write_text(json.dumps(clean_close_j), encoding="utf-8")
    res_ok_j = subprocess.run(  # noqa: S603
        [bash, "-c", journal_block],
        cwd=ROOT,
        env={
            **rb_env,
            "ALL_JOURNAL": str(all_clean_7m),
            "J_START": "2026-12-22T10:15:00Z",
            "J_END": "2026-12-22T11:32:30Z",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_ok_j.returncode == 0, res_ok_j.stderr
    res_ok_cl = subprocess.run(  # noqa: S603
        [bash, "-c", closing_block],
        cwd=ROOT,
        env=rb_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_ok_cl.returncode == 0, res_ok_cl.stdout + res_ok_cl.stderr
    assert (state / "last_pool_end.txt").read_text(encoding="utf-8").strip() == b1_p_iso
    assert (state / "handoff.txt").read_text(encoding="utf-8").strip() == f"50,{b_spec}"


def test_ramp_binds_pool_evidence_and_runbook_lifecycle(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every positive-weight pool read (closing included) requires --ramp R0,R1
    from weight 1's apply after weight 0, refuses evidence predating the ramp
    with exact 1 ms boundaries, refuses missing or malformed --ramp and --ramp
    on hour scope or weight 0, and matches step 5 and step 6 of the runbook."""
    # Case 1: weight 1 had a real restart at 09:50 and 100 clean passes before
    # a way back to 0; after weight 1 applies again at 12:20, 100 new passes
    # include two at 150 ms. Both --start 10:00 pool and its closing read must
    # be refused instead of counting the 100 old passes to double the allowance.
    hour3_iso = "2026-12-22T13:00:00Z"
    hour3_ms = gate.parse_utc_ms(hour3_iso)
    r_c1_0 = "2026-12-22T12:20:00Z"
    r_c1_1 = "2026-12-22T12:20:30Z"
    r_c1_spec = f"{r_c1_0},{r_c1_1}"
    r_c1_0_ms = gate.parse_utc_ms(r_c1_0)
    r_c1_1_p_ms = gate.parse_utc_ms(r_c1_1) + 5 * MINUTE
    c1_next_spec = "2026-12-22T13:20:00Z,2026-12-22T13:20:30Z"
    c1_next_b0 = gate.parse_utc_ms("2026-12-22T13:20:00Z")
    c1_next_b1_p = gate.parse_utc_ms("2026-12-22T13:20:30Z") + 5 * MINUTE
    c1_started = START_MS - 10 * MINUTE

    c1_timeline = [
        _pass_entry(NODES[0], "p1", c1_started, START_MS - 30_000, added={"le_5ms": 0}),
        _pass_entry(NODES[0], "p1", c1_started, START_MS + 30_000, added={"le_5ms": 0}),
        _pass_entry(NODES[0], "p1", c1_started, END_MS, added={"le_5ms": 50}),
        _pass_entry(NODES[0], "p1", c1_started, r_c1_0_ms - 30_000, added={"le_5ms": 50}),
        _pass_entry(NODES[0], "p1", c1_started, r_c1_1_p_ms + 30_000, added={"le_5ms": 50}),
        _pass_entry(NODES[0], "p1", c1_started, hour3_ms - 30_000, added={"le_5ms": 98, "le_250ms": 2}),
        _pass_entry(NODES[0], "p1", c1_started, hour3_ms + 30_000, added={"le_5ms": 98, "le_250ms": 2}),
        _pass_entry(NODES[0], "p1", c1_started, c1_next_b0 - 30_000, added={"le_5ms": 98, "le_250ms": 2}),
        _pass_entry(NODES[0], "p1", c1_started, c1_next_b1_p + 30_000, added={"le_5ms": 98, "le_250ms": 2}),
        _settle_entry(NODES[0], "p1", START_MS - 30_000, totals={"arrived": 0}),
        _settle_entry(NODES[0], "p1", r_c1_0_ms - 30_000, totals={"arrived": 50, "same": 50}),
        _settle_entry(NODES[0], "p1", hour3_ms + 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "p1", c1_next_b1_p + 5 * MINUTE + 30_000, totals={"arrived": 100, "same": 100}),
        _pass_entry(NODES[1], "p2", c1_started, START_MS - 30_000, added={"le_5ms": 0}),
        _pass_entry(NODES[1], "p2", c1_started, START_MS + 30_000, added={"le_5ms": 0}),
        _pass_entry(NODES[1], "p2", c1_started, END_MS, added={"le_5ms": 50}),
        _pass_entry(NODES[1], "p2", c1_started, r_c1_0_ms - 30_000, added={"le_5ms": 50}),
        _pass_entry(NODES[1], "p2", c1_started, r_c1_1_p_ms + 30_000, added={"le_5ms": 50}),
        _pass_entry(NODES[1], "p2", c1_started, hour3_ms - 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[1], "p2", c1_started, hour3_ms + 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[1], "p2", c1_started, c1_next_b0 - 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[1], "p2", c1_started, c1_next_b1_p + 30_000, added={"le_5ms": 100}),
        _settle_entry(NODES[1], "p2", START_MS - 30_000, totals={"arrived": 0}),
        _settle_entry(NODES[1], "p2", r_c1_0_ms - 30_000, totals={"arrived": 50, "same": 50}),
        _settle_entry(NODES[1], "p2", hour3_ms + 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[1], "p2", c1_next_b1_p + 5 * MINUTE + 30_000, totals={"arrived": 100, "same": 100}),
    ]

    def slice_journal(
        entries: list[dict[str, Any]], w_start: int, w_end: int, *, tail_min: int = 3
    ) -> list[dict[str, Any]]:
        lo_ns = (w_start - 5 * MINUTE) * 1_000_000
        hi_ns = (w_end + tail_min * MINUTE) * 1_000_000
        return [e for e in entries if lo_ns <= gate.parse_utc_ns(e["timestamp"]) <= hi_ns]

    c1_old_restart = [_systemd_start_entry(NODES[0], START_MS - 10 * MINUTE, process="p1")]
    rc_c1_pool, out_c1_pool, err_c1_pool = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=START_ISO,
        end=hour3_iso,
        ramp=r_c1_spec,
        handoff=None,
        restart_journal=c1_old_restart,
        edge_lb=[],
        other_lb=[],
        journal=slice_journal(c1_timeline, START_MS, hour3_ms),
    )
    assert rc_c1_pool == 2 and out_c1_pool is None
    assert "--ramp" in err_c1_pool and "2026-12-22T12:25:30Z" in err_c1_pool

    rc_c1_close, out_c1_close, err_c1_close = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        configured_weight=5,
        closing=True,
        scope="pool",
        start=START_ISO,
        next_applied=c1_next_spec,
        ramp=r_c1_spec,
        handoff=None,
        restart_journal=c1_old_restart,
        edge_lb=[],
        other_lb=[],
        journal=slice_journal(c1_timeline, START_MS, c1_next_b1_p, tail_min=7),
    )
    assert rc_c1_close == 2 and out_c1_close is None
    assert "--ramp" in err_c1_close and "2026-12-22T12:25:30Z" in err_c1_close

    # Genuine weight-1 pool of the new ramp sees only the 100 new passes and misses.
    rc_c1_real, out_c1_real, err_c1_real = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        applied=r_c1_spec,
        end=hour3_iso,
        ramp=r_c1_spec,
        handoff=None,
        edge_lb=[],
        other_lb=[],
        journal=slice_journal(c1_timeline, r_c1_0_ms, hour3_ms),
    )
    assert rc_c1_real == 1 and out_c1_real is not None, err_c1_real
    assert out_c1_real["gates"]["added"]["state"] == "missed"
    assert out_c1_real["totals"]["narrow_passes"] == 100
    assert out_c1_real["totals"]["over_100ms"] == 2

    # Case 2: previous ramp's weight-5 handoff (09:00..09:00:30) survives a way
    # back; the new ramp applies weight 1 at 10:20..10:20:30, restarts under
    # weight 1 at 10:50 (meeting both 09:05:30 and 10:25:30), records 200 clean
    # weight-1 passes in [11:00, 11:20), then applies weight 5 at 11:20..11:20:30
    # with 500 passes including six at 150 ms. Reusing the old handoff must be
    # refused instead of inflating the >100 ms allowance from 5 to 7.
    c2_old_handoff = "5,2026-12-22T09:00:00Z,2026-12-22T09:00:30Z"
    c2_ramp = "2026-12-22T10:20:00Z,2026-12-22T10:20:30Z"
    c2_w5_0 = "2026-12-22T11:20:00Z"
    c2_w5_1 = "2026-12-22T11:20:30Z"
    c2_w5_spec = f"{c2_w5_0},{c2_w5_1}"
    c2_w5_0_ms = gate.parse_utc_ms(c2_w5_0)
    c2_w5_1_p_ms = gate.parse_utc_ms(c2_w5_1) + 5 * MINUTE
    c2_w5_1_p_iso = gate.format_utc_ms(c2_w5_1_p_ms)
    c2_restart_ms = gate.parse_utc_ms("2026-12-22T10:50:00Z")

    c2_timeline = [
        _pass_entry(NODES[0], "p1", c2_restart_ms, END_MS - 30_000, added={"le_5ms": 0}),
        _pass_entry(NODES[0], "p1", c2_restart_ms, END_MS + 30_000, added={"le_5ms": 0}),
        _pass_entry(NODES[0], "p1", c2_restart_ms, c2_w5_0_ms - 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "p1", c2_restart_ms, c2_w5_1_p_ms + 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "p1", c2_restart_ms, hour3_ms - 30_000, added={"le_5ms": 344, "le_250ms": 6}),
        _pass_entry(NODES[0], "p1", c2_restart_ms, hour3_ms + 30_000, added={"le_5ms": 344, "le_250ms": 6}),
        _pass_entry(NODES[0], "p1", c2_restart_ms, c1_next_b0 - 30_000, added={"le_5ms": 344, "le_250ms": 6}),
        _pass_entry(NODES[0], "p1", c2_restart_ms, c1_next_b1_p + 30_000, added={"le_5ms": 344, "le_250ms": 6}),
        _settle_entry(NODES[0], "p1", END_MS - 30_000, totals={"arrived": 0}),
        _settle_entry(NODES[0], "p1", c2_w5_0_ms - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "p1", hour3_ms + 30_000, totals={"arrived": 350, "same": 350}),
        _settle_entry(NODES[0], "p1", c1_next_b1_p + 5 * MINUTE + 30_000, totals={"arrived": 350, "same": 350}),
        _pass_entry(NODES[1], "p2", c2_restart_ms, END_MS - 30_000, added={"le_5ms": 0}),
        _pass_entry(NODES[1], "p2", c2_restart_ms, END_MS + 30_000, added={"le_5ms": 0}),
        _pass_entry(NODES[1], "p2", c2_restart_ms, c2_w5_0_ms - 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[1], "p2", c2_restart_ms, c2_w5_1_p_ms + 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[1], "p2", c2_restart_ms, hour3_ms - 30_000, added={"le_5ms": 350}),
        _pass_entry(NODES[1], "p2", c2_restart_ms, hour3_ms + 30_000, added={"le_5ms": 350}),
        _pass_entry(NODES[1], "p2", c2_restart_ms, c1_next_b0 - 30_000, added={"le_5ms": 350}),
        _pass_entry(NODES[1], "p2", c2_restart_ms, c1_next_b1_p + 30_000, added={"le_5ms": 350}),
        _settle_entry(NODES[1], "p2", END_MS - 30_000, totals={"arrived": 0}),
        _settle_entry(NODES[1], "p2", c2_w5_0_ms - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[1], "p2", hour3_ms + 30_000, totals={"arrived": 350, "same": 350}),
        _settle_entry(NODES[1], "p2", c1_next_b1_p + 5 * MINUTE + 30_000, totals={"arrived": 350, "same": 350}),
    ]
    c2_rj = [_systemd_start_entry(NODES[0], c2_restart_ms, process="p1")]

    rc_c2_pool, out_c2_pool, err_c2_pool = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        scope="pool",
        start=HOUR2_ISO,
        end=hour3_iso,
        handoff=c2_old_handoff,
        ramp=c2_ramp,
        restart_journal=c2_rj,
        edge_lb=[],
        other_lb=[],
        journal=slice_journal(c2_timeline, END_MS, hour3_ms),
    )
    assert rc_c2_pool == 2 and out_c2_pool is None
    assert "--handoff" in err_c2_pool and "--ramp" in err_c2_pool

    rc_c2_close, out_c2_close, err_c2_close = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        configured_weight=50,
        closing=True,
        scope="pool",
        start=HOUR2_ISO,
        next_applied=c1_next_spec,
        handoff=c2_old_handoff,
        ramp=c2_ramp,
        restart_journal=c2_rj,
        edge_lb=[],
        other_lb=[],
        journal=slice_journal(c2_timeline, END_MS, c1_next_b1_p, tail_min=7),
    )
    assert rc_c2_close == 2 and out_c2_close is None
    assert "--handoff" in err_c2_close and "--ramp" in err_c2_close

    # Genuine weight-5 pool of the new ramp sees only the 500 weight-5 passes and misses.
    rc_c2_real, out_c2_real, err_c2_real = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        scope="pool",
        applied=c2_w5_spec,
        end=hour3_iso,
        previous_end=c2_w5_1_p_iso,
        handoff=f"5,{c2_w5_spec}",
        ramp=c2_ramp,
        edge_lb=[],
        other_lb=[],
        journal=slice_journal(c2_timeline, c2_w5_0_ms, hour3_ms),
    )
    assert rc_c2_real == 1 and out_c2_real is not None, err_c2_real
    assert out_c2_real["gates"]["added"]["state"] == "missed"
    assert out_c2_real["totals"]["narrow_passes"] == 500
    assert out_c2_real["totals"]["over_100ms"] == 6

    # Rule 1: weight 1 --applied must equal --ramp exactly (accepted on match
    # including equivalent UTC forms, refused when off by 1 ms in either bound).
    r0_iso = "2026-12-22T10:20:00Z"
    r1_iso = "2026-12-22T10:20:30Z"
    r_spec = f"{r0_iso},{r1_iso}"
    r0_ms = gate.parse_utc_ms(r0_iso)
    r1_ms = gate.parse_utc_ms(r1_iso)
    r1_p_ms = r1_ms + 5 * MINUTE
    b0_iso = "2026-12-22T11:20:00Z"
    b1_iso = "2026-12-22T11:20:30Z"
    b_spec = f"{b0_iso},{b1_iso}"
    b0_ms = gate.parse_utc_ms(b0_iso)
    b1_p_ms = gate.parse_utc_ms(b1_iso) + 5 * MINUTE
    w1_j = _steady_journal(50, 50, start_ms=r0_ms, end_ms=HOUR2_END_MS, narrow_start_ms=r1_p_ms, narrow_end_ms=HOUR2_END_MS)
    w1_close_j = _steady_journal(
        50, 50, start_ms=r0_ms, end_ms=b1_p_ms, narrow_start_ms=r1_p_ms, narrow_end_ms=b0_ms, compare_close=True
    )

    for eq_ramp in (r_spec, "2026-12-22T10:20:00+00:00,2026-12-22T10:20:30.000Z"):
        rc_w1_eq, out_w1_eq, err_w1_eq = _run_gate(
            tmp_path,
            capsys,
            weight=1,
            scope="pool",
            applied=r_spec,
            end=HOUR2_END_ISO,
            ramp=eq_ramp,
            handoff=None,
            edge_lb=[],
            other_lb=[],
            journal=w1_j,
        )
        assert rc_w1_eq == 0 and out_w1_eq is not None, (eq_ramp, err_w1_eq)
        assert out_w1_eq["ramp"] == eq_ramp.split(",")

        rc_w1c_eq, out_w1c_eq, err_w1c_eq = _run_gate(
            tmp_path,
            capsys,
            weight=1,
            configured_weight=5,
            closing=True,
            scope="pool",
            applied=r_spec,
            next_applied=b_spec,
            ramp=eq_ramp,
            handoff=None,
            edge_lb=[],
            other_lb=[],
            journal=w1_close_j,
        )
        assert rc_w1c_eq == 0 and out_w1c_eq is not None, (eq_ramp, err_w1c_eq)

    for off_applied in (
        "2026-12-22T10:19:59.999Z,2026-12-22T10:20:30Z",
        "2026-12-22T10:20:00.001Z,2026-12-22T10:20:30Z",
        "2026-12-22T10:20:00Z,2026-12-22T10:20:29.999Z",
        "2026-12-22T10:20:00Z,2026-12-22T10:20:30.001Z",
    ):
        rc_off, out_off, err_off = _run_gate(
            tmp_path,
            capsys,
            weight=1,
            scope="pool",
            applied=off_applied,
            end=HOUR2_END_ISO,
            ramp=r_spec,
            handoff=None,
            edge_lb=[],
            other_lb=[],
            journal=w1_j,
        )
        assert rc_off == 2 and out_off is None, off_applied
        assert "--applied" in err_off and "--ramp" in err_off, (off_applied, err_off)

        rc_off_c, out_off_c, err_off_c = _run_gate(
            tmp_path,
            capsys,
            weight=1,
            configured_weight=5,
            closing=True,
            scope="pool",
            applied=off_applied,
            next_applied=b_spec,
            ramp=r_spec,
            handoff=None,
            edge_lb=[],
            other_lb=[],
            journal=w1_close_j,
        )
        assert rc_off_c == 2 and out_off_c is None, off_applied
        assert "--applied" in err_off_c and "--ramp" in err_off_c, (off_applied, err_off_c)

    # Rule 2: weights 5, 50, and 100 --applied A0 accepted at R1 and refused at R1 - 1 ms.
    a_at_r1 = f"{r1_iso},2026-12-22T10:21:00Z"
    a_before_r1 = "2026-12-22T10:20:29.999Z,2026-12-22T10:21:00Z"
    a_at_r1_end_p_ms = gate.parse_utc_ms("2026-12-22T10:21:00Z") + 5 * MINUTE
    a_at_r1_end_p_iso = gate.format_utc_ms(a_at_r1_end_p_ms)
    edge_j = _steady_journal(
        500, 500, start_ms=r1_ms, end_ms=HOUR2_END_MS, narrow_start_ms=a_at_r1_end_p_ms, narrow_end_ms=HOUR2_END_MS
    )
    for w in (5, 50, 100):
        rc_ok, out_ok, err_ok = _run_gate(
            tmp_path,
            capsys,
            weight=w,
            scope="pool",
            applied=a_at_r1,
            end=HOUR2_END_ISO,
            previous_end=a_at_r1_end_p_iso,
            handoff=f"{w},{a_at_r1}",
            ramp=r_spec,
            edge_lb=[],
            other_lb=[],
            journal=edge_j,
        )
        assert rc_ok == 0 and out_ok is not None, (w, err_ok)

        rc_early, out_early, err_early = _run_gate(
            tmp_path,
            capsys,
            weight=w,
            scope="pool",
            applied=a_before_r1,
            end=HOUR2_END_ISO,
            previous_end=a_at_r1_end_p_iso,
            handoff=f"{w},{a_before_r1}",
            ramp=r_spec,
            edge_lb=[],
            other_lb=[],
            journal=edge_j,
        )
        assert rc_early == 2 and out_early is None, w
        assert "--applied" in err_early and "--ramp" in err_early, (w, err_early)

    # Rule 3: --handoff B0 accepted at R1 and refused at R1 - 1 ms (tested on
    # --start pools without --applied, and on --applied pool with A0 == R1).
    ho_ramp = "2026-12-22T09:44:00Z,2026-12-22T09:44:30Z"
    ho_at_r1_tail = "2026-12-22T09:44:30Z,2026-12-22T09:45:00Z"
    ho_before_r1_tail = "2026-12-22T09:44:29.999Z,2026-12-22T09:45:00Z"
    ho_rj = [_systemd_start_entry(NODES[0], gate.parse_utc_ms("2026-12-22T09:50:00Z"), process="p1")]
    clean_start_j = _steady_journal(500, 500, start_ms=START_MS, end_ms=END_MS)

    for w in (5, 50, 100):
        rc_ho_ok, out_ho_ok, err_ho_ok = _run_gate(
            tmp_path,
            capsys,
            weight=w,
            scope="pool",
            start=START_ISO,
            end=END_ISO,
            handoff=f"{w},{ho_at_r1_tail}",
            ramp=ho_ramp,
            restart_journal=ho_rj,
            edge_lb=[],
            other_lb=[],
            journal=clean_start_j,
        )
        assert rc_ho_ok == 0 and out_ho_ok is not None, (w, err_ho_ok)

        rc_ho_early, out_ho_early, err_ho_early = _run_gate(
            tmp_path,
            capsys,
            weight=w,
            scope="pool",
            start=START_ISO,
            end=END_ISO,
            handoff=f"{w},{ho_before_r1_tail}",
            ramp=ho_ramp,
            restart_journal=ho_rj,
            edge_lb=[],
            other_lb=[],
            journal=clean_start_j,
        )
        assert rc_ho_early == 2 and out_ho_early is None, w
        assert "--handoff" in err_ho_early and "--ramp" in err_ho_early, (w, err_ho_early)

    rc_ap_ho_early, out_ap_ho_early, err_ap_ho_early = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        scope="pool",
        applied=a_at_r1,
        end=HOUR2_END_ISO,
        previous_end=a_at_r1_end_p_iso,
        handoff=f"5,{a_before_r1}",
        ramp=r_spec,
        edge_lb=[],
        other_lb=[],
        journal=edge_j,
    )
    assert rc_ap_ho_early == 2 and out_ap_ho_early is None
    assert "--handoff" in err_ap_ho_early and "--ramp" in err_ap_ho_early

    # Rule 4: --next-applied B0 refused at R1 - 1 ms naming --next-applied and
    # --ramp, and accepted by the ramp check at R1 (proceeding to later window
    # or restart checks, since closing rules also require B0 > A1 + 5m or B0 > S).
    na_ramp = "2026-12-22T11:00:00Z,2026-12-22T11:00:30Z"
    rc_na_early, out_na_early, err_na_early = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        configured_weight=5,
        closing=True,
        scope="pool",
        start=START_ISO,
        next_applied="2026-12-22T11:00:29.999Z,2026-12-22T11:01:00Z",
        ramp=na_ramp,
        handoff=None,
        restart_journal=c1_old_restart,
        edge_lb=[],
        other_lb=[],
    )
    assert rc_na_early == 2 and out_na_early is None
    assert "--next-applied" in err_na_early and "--ramp" in err_na_early

    rc_na_eq, out_na_eq, err_na_eq = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        configured_weight=5,
        closing=True,
        scope="pool",
        start=START_ISO,
        next_applied="2026-12-22T11:00:30Z,2026-12-22T11:01:00Z",
        ramp=na_ramp,
        handoff=None,
        restart_journal=c1_old_restart,
        edge_lb=[],
        other_lb=[],
    )
    assert rc_na_eq == 2 and out_na_eq is None
    assert "--next-applied" not in err_na_eq and "restart journal" in err_na_eq

    rc_na_ap_early, out_na_ap_early, err_na_ap_early = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        configured_weight=5,
        closing=True,
        scope="pool",
        applied=r_spec,
        next_applied="2026-12-22T10:20:29.999Z,2026-12-22T10:21:00Z",
        ramp=r_spec,
        handoff=None,
        edge_lb=[],
        other_lb=[],
    )
    assert rc_na_ap_early == 2 and out_na_ap_early is None
    assert "--next-applied" in err_na_ap_early and "--ramp" in err_na_ap_early

    rc_na_ap_eq, out_na_ap_eq, err_na_ap_eq = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        configured_weight=5,
        closing=True,
        scope="pool",
        applied=r_spec,
        next_applied="2026-12-22T10:20:30Z,2026-12-22T10:21:00Z",
        ramp=r_spec,
        handoff=None,
        edge_lb=[],
        other_lb=[],
    )
    assert rc_na_ap_eq == 2 and out_na_ap_eq is None
    assert "--ramp" not in err_na_ap_eq and "after --applied end plus 5 minutes" in err_na_ap_eq

    # Rule 5: restart line at R1 + 5 minutes accepted and 1 ms earlier refused,
    # naming the ramp (ordinary and closing reads, weight 1 and weight 5).
    rj_ramp = "2026-12-22T09:44:30Z,2026-12-22T09:45:00Z"
    r1_plus_5m = gate.parse_utc_ms("2026-12-22T09:50:00Z")
    w1_start_j = _steady_journal(50, 50, start_ms=START_MS, end_ms=END_MS)
    w1_start_close_j = _steady_journal(
        50, 50, start_ms=START_MS, end_ms=b1_p_ms, narrow_start_ms=START_MS, narrow_end_ms=b0_ms, compare_close=True
    )

    rc_rj_ok, out_rj_ok, err_rj_ok = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=START_ISO,
        end=END_ISO,
        ramp=rj_ramp,
        handoff=None,
        restart_journal=[_systemd_start_entry(NODES[0], r1_plus_5m, process="p1")],
        edge_lb=[],
        other_lb=[],
        journal=w1_start_j,
    )
    assert rc_rj_ok == 0 and out_rj_ok is not None, err_rj_ok

    rc_rj_early, out_rj_early, err_rj_early = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=START_ISO,
        end=END_ISO,
        ramp=rj_ramp,
        handoff=None,
        restart_journal=[_systemd_start_entry(NODES[0], r1_plus_5m - 1, process="p1")],
        edge_lb=[],
        other_lb=[],
        journal=w1_start_j,
    )
    assert rc_rj_early == 2 and out_rj_early is None
    assert "--ramp" in err_rj_early and "2026-12-22T09:50:00Z" in err_rj_early

    # Mixed restart journal with an earlier line and a qualifying line at R1 + 5m passes.
    rc_rj_mix, out_rj_mix, err_rj_mix = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=START_ISO,
        end=END_ISO,
        ramp=rj_ramp,
        handoff=None,
        restart_journal=[
            _systemd_start_entry(NODES[0], r1_plus_5m - 1, process="p1"),
            _systemd_start_entry(NODES[1], r1_plus_5m, process="p2"),
        ],
        edge_lb=[],
        other_lb=[],
        journal=w1_start_j,
    )
    assert rc_rj_mix == 0 and out_rj_mix is not None, err_rj_mix

    # Empty restart journal at weight 1 names the ramp cutoff.
    rc_rj_empty, out_rj_empty, err_rj_empty = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=START_ISO,
        end=END_ISO,
        ramp=rj_ramp,
        handoff=None,
        restart_journal=[],
        edge_lb=[],
        other_lb=[],
        journal=w1_start_j,
    )
    assert rc_rj_empty == 2 and out_rj_empty is None
    assert "--ramp" in err_rj_empty and "2026-12-22T09:50:00Z" in err_rj_empty

    # Closing read with --start enforces the same R1 + 5m edge.
    rc_rjc_ok, out_rjc_ok, err_rjc_ok = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        configured_weight=5,
        closing=True,
        scope="pool",
        start=START_ISO,
        next_applied=b_spec,
        ramp=rj_ramp,
        handoff=None,
        restart_journal=[_systemd_start_entry(NODES[0], r1_plus_5m, process="p1")],
        edge_lb=[],
        other_lb=[],
        journal=w1_start_close_j,
    )
    assert rc_rjc_ok == 0 and out_rjc_ok is not None, err_rjc_ok

    rc_rjc_early, out_rjc_early, err_rjc_early = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        configured_weight=5,
        closing=True,
        scope="pool",
        start=START_ISO,
        next_applied=b_spec,
        ramp=rj_ramp,
        handoff=None,
        restart_journal=[_systemd_start_entry(NODES[0], r1_plus_5m - 1, process="p1")],
        edge_lb=[],
        other_lb=[],
        journal=w1_start_close_j,
    )
    assert rc_rjc_early == 2 and out_rjc_early is None
    assert "--ramp" in err_rjc_early and "2026-12-22T09:50:00Z" in err_rjc_early

    # Weight 5 with --start and H0 == H1 == R1 also enforces R1 + 5m naming --ramp.
    rc_w5_rj_ok, out_w5_rj_ok, err_w5_rj_ok = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        scope="pool",
        start=START_ISO,
        end=END_ISO,
        handoff="5,2026-12-22T09:45:00Z,2026-12-22T09:45:00Z",
        ramp=rj_ramp,
        restart_journal=[_systemd_start_entry(NODES[0], r1_plus_5m, process="p1")],
        edge_lb=[],
        other_lb=[],
        journal=clean_start_j,
    )
    assert rc_w5_rj_ok == 0 and out_w5_rj_ok is not None, err_w5_rj_ok

    rc_w5_rj_early, out_w5_rj_early, err_w5_rj_early = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        scope="pool",
        start=START_ISO,
        end=END_ISO,
        handoff="5,2026-12-22T09:45:00Z,2026-12-22T09:45:00Z",
        ramp=rj_ramp,
        restart_journal=[_systemd_start_entry(NODES[0], r1_plus_5m - 1, process="p1")],
        edge_lb=[],
        other_lb=[],
        journal=clean_start_j,
    )
    assert rc_w5_rj_early == 2 and out_w5_rj_early is None
    assert "--ramp" in err_w5_rj_early and "2026-12-22T09:50:00Z" in err_w5_rj_early

    # Missing --ramp on --scope pool is refused at every positive weight
    # (--applied, --start, ordinary, and closing); weight 0 accepts omitting it
    # and refuses passing it.
    for w in (1, 5, 50, 100):
        rc_miss_st, out_miss_st, err_miss_st = _run_gate(
            tmp_path,
            capsys,
            weight=w,
            scope="pool",
            start=START_ISO,
            end=END_ISO,
            ramp=None,
            edge_lb=[],
            other_lb=[],
            journal=clean_start_j,
        )
        assert rc_miss_st == 2 and out_miss_st is None and "--ramp" in err_miss_st, (w, err_miss_st)

        rc_miss_ap, out_miss_ap, err_miss_ap = _run_gate(
            tmp_path,
            capsys,
            weight=w,
            scope="pool",
            applied=a_at_r1,
            end=HOUR2_END_ISO,
            previous_end=a_at_r1_end_p_iso if w > 1 else None,
            handoff=f"{w},{a_at_r1}" if w > 1 else None,
            ramp=None,
            edge_lb=[],
            other_lb=[],
            journal=edge_j,
        )
        assert rc_miss_ap == 2 and out_miss_ap is None and "--ramp" in err_miss_ap, (w, err_miss_ap)

    for cw, nw in ((1, 5), (5, 50), (50, 100)):
        rc_miss_cl, out_miss_cl, err_miss_cl = _run_gate(
            tmp_path,
            capsys,
            weight=cw,
            configured_weight=nw,
            closing=True,
            scope="pool",
            applied=r_spec,
            next_applied=b_spec,
            previous_end=gate.format_utc_ms(r1_p_ms) if cw > 1 else None,
            handoff=f"{cw},{r_spec}" if cw > 1 else None,
            ramp=None,
            edge_lb=[],
            other_lb=[],
            journal=w1_close_j,
        )
        assert rc_miss_cl == 2 and out_miss_cl is None and "--ramp" in err_miss_cl, (cw, err_miss_cl)

    rc_w0_no_ramp, out_w0_no_ramp, err_w0_no_ramp = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        scope="pool",
        start=START_ISO,
        end=END_ISO,
        ramp=None,
        edge_lb=[],
        other_lb=[],
        journal=_steady_journal(0, 0),
    )
    assert rc_w0_no_ramp == 0 and out_w0_no_ramp is not None, err_w0_no_ramp
    assert "ramp" not in out_w0_no_ramp

    rc_w0_with_ramp, out_w0_with_ramp, err_w0_with_ramp = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        scope="pool",
        start=START_ISO,
        end=END_ISO,
        ramp=rj_ramp,
        edge_lb=[],
        other_lb=[],
        journal=_steady_journal(0, 0),
    )
    assert rc_w0_with_ramp == 2 and out_w0_with_ramp is None and "--ramp" in err_w0_with_ramp

    # Malformed --ramp values are refused (exit 2).
    for bad_ramp, expected_err in (
        ("", "START,END"),
        (r0_iso, "START,END"),
        (f"{r0_iso},{r1_iso},{r1_iso}", "START,END"),
        (f" {r0_iso},{r1_iso}", "UTC ISO time"),
        (f"{r0_iso}, {r1_iso}", "UTC ISO time"),
        (f"not-a-time,{r1_iso}", "UTC ISO time"),
        ("2026-12-22T10:20:00+02:00,2026-12-22T10:20:30+02:00", "UTC ISO time"),
        ("2026-02-30T10:20:00Z,2026-02-30T10:20:30Z", "valid UTC ISO time"),
        (f"{r1_iso},{r0_iso}", "before start"),
        ("2026-12-22T10:20:30Z,2026-12-22T10:20:29.999Z", "before start"),
    ):
        rc_br, out_br, err_br = _run_gate(
            tmp_path,
            capsys,
            weight=1,
            scope="pool",
            applied=r_spec,
            end=HOUR2_END_ISO,
            handoff=None,
            extra_args=[f"--ramp={bad_ramp}"],
            edge_lb=[],
            other_lb=[],
            journal=w1_j,
        )
        assert rc_br == 2 and out_br is None and expected_err in err_br, (bad_ramp, err_br)

    # --ramp on --scope hour is refused at weight 0 and at positive weights.
    for w in (0, 1, 5, 50, 100):
        rc_hr, out_hr, err_hr = _run_gate(
            tmp_path,
            capsys,
            weight=w,
            scope="hour",
            start=START_ISO,
            end=END_ISO,
            ramp=rj_ramp,
            edge_lb=[],
            other_lb=[],
            journal=_steady_journal(0, 0) if w == 0 else clean_start_j,
        )
        assert rc_hr == 2 and out_hr is None and "--ramp" in err_hr, (w, err_hr)

    # Runbook step 5 and step 6 carry --ramp on every pool and closing read,
    # write ramp.txt at weight 1's apply after weight 0, state why, and remove
    # ramp.txt and handoff.txt in step 6.
    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    step6 = doc[doc.index("### 6. The way back") : doc.index("## Turning the edge policy")]
    flat5 = " ".join(step5.split())
    flat6 = " ".join(step6.split())
    assert '--ramp "$(cat "$HOME/.tr-settle-weight/ramp.txt")"' in flat5
    assert "evidence from before a way back must not count toward a later ramp" in flat5
    assert "so evidence from before a way back cannot count toward a later ramp" in flat5
    assert "when applying weight `1` after weight `0`" in flat5.lower()
    assert "$HOME/.tr-settle-weight/ramp.txt" in flat5
    assert "rm -f" in step6 and "$HOME/.tr-settle-weight/ramp.txt" in flat6 and "$HOME/.tr-settle-weight/handoff.txt" in flat6

    step5_blocks = [textwrap.dedent(b) for b in re.findall(r"```bash\n(.*?)```", step5, flags=re.S)]
    pool_and_closing_blocks = [
        b for b in step5_blocks if "settle_weight_gate.py" in b and "--scope pool" in b
    ]
    hour_blocks = [b for b in step5_blocks if "settle_weight_gate.py" in b and "--scope hour" in b]
    assert len(pool_and_closing_blocks) == 2
    assert len(hour_blocks) == 1
    for blk in pool_and_closing_blocks:
        assert '--ramp "$(cat "$HOME/.tr-settle-weight/ramp.txt")"' in blk, blk
    assert "--ramp" not in hour_blocks[0]


def test_live_ramp_instruction_and_way_back_blocks_stale_ramp_record(tmp_path: Path) -> None:
    """Step 5 instructs how to record a live ramp whose weight 1 predated
    ramp.txt beside the ramp record; step 6 writes way_back.txt, removes
    ramp.txt and handoff.txt, and unsets RAMP; the ramp record refuses R0 at or
    before W0 when way_back.txt exists and writes ramp.txt when R0 is after W0
    or when way_back.txt is absent."""
    bash = shutil.which("bash") or "/bin/bash"
    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    step6 = doc[doc.index("### 6. The way back") : doc.index("## Turning the edge policy")]

    # Item 1: the paragraph immediately before the ramp record block instructs
    # how to record a live ramp whose weight 1 was applied before ramp.txt existed.
    ramp_heading = step5.index("Ramp record (")
    ramp_fence = step5.index("```bash", ramp_heading)
    ramp_intro = " ".join(step5[ramp_heading:ramp_fence].split())
    assert "before this record existed" in ramp_intro
    assert "before its first pool read" in ramp_intro
    assert "running this same ramp record with `RAMP` set" in ramp_intro
    assert "(`R0,R1`), taken the same way as any apply's `A0,A1`" in ramp_intro
    assert "start and completion of the infra apply that set the weight" in ramp_intro
    # Keep the live-ramp instruction free of dates and ids.
    live_tail = ramp_intro.split(").", 1)[1].strip()
    assert not re.search(r"\b20[0-9]{2}\b", live_tail), live_tail
    assert not re.search(r"#\d+|\bgwa-|\bws-", live_tail), live_tail

    step5_blocks = [textwrap.dedent(b) for b in re.findall(r"```bash\n(.*?)```", step5, flags=re.S)]
    step6_blocks = [textwrap.dedent(b) for b in re.findall(r"```bash\n(.*?)```", step6, flags=re.S)]
    ramp_block = next(
        b for b in step5_blocks if "$HOME/.tr-settle-weight/ramp.txt" in b and "--scope pool" not in b
    )
    way_back_block = next(
        b for b in step6_blocks
        if "$HOME/.tr-settle-weight/ramp.txt" in b and "$HOME/.tr-settle-weight/handoff.txt" in b
    )
    assert "$HOME/.tr-settle-weight/way_back.txt" in way_back_block and "WAY_BACK_OUT" not in way_back_block
    assert "unset RAMP" in way_back_block
    assert "$HOME/.tr-settle-weight/way_back.txt" in ramp_block and "WAY_BACK_OUT" not in ramp_block
    assert "WAY_BACK_OUT" not in step5 and "WAY_BACK_OUT" not in step6

    sbin = tmp_path / "bin"
    sbin.mkdir()
    (sbin / "python3").symlink_to(sys.executable)
    base_env = {**os.environ, "PATH": f"{sbin}:{os.environ['PATH']}"}

    # Without way_back.txt, the ramp record behaves as before.
    no_wb_dir = tmp_path / "no_way_back"
    no_wb_dir.mkdir()
    no_wb_state = no_wb_dir / ".tr-settle-weight"
    old_ramp = "2026-12-22T09:20:00Z,2026-12-22T09:20:30Z"
    res_no_wb = subprocess.run(  # noqa: S603
        [bash, "-c", ramp_block],
        cwd=no_wb_dir,
        env={**base_env, "HOME": str(no_wb_dir), "RAMP": old_ramp},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_no_wb.returncode == 0, res_no_wb.stdout + res_no_wb.stderr
    assert (no_wb_state / "ramp.txt").read_text(encoding="utf-8").strip() == old_ramp
    assert not (no_wb_state / "way_back.txt").exists()

    # Step 6's way-back block writes way_back.txt atomically, removes ramp.txt
    # and handoff.txt, and unsets RAMP in the calling shell.
    wb_dir = tmp_path / "way_back_live"
    wb_dir.mkdir()
    wb_state = wb_dir / ".tr-settle-weight"
    wb_state.mkdir()
    (wb_state / "ramp.txt").write_text(f"{old_ramp}\n", encoding="utf-8")
    (wb_state / "handoff.txt").write_text("5,2026-12-22T10:20:00Z,2026-12-22T10:20:30Z\n", encoding="utf-8")
    unset_check_script = (
        f'export RAMP="{old_ramp}"\n'
        f"{way_back_block}\n"
        'printf "%s\\n" "${RAMP-UNSET}"\n'
    )
    res_wb = subprocess.run(  # noqa: S603
        [bash, "-c", unset_check_script],
        cwd=wb_dir,
        env={**base_env, "HOME": str(wb_dir)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_wb.returncode == 0, res_wb.stdout + res_wb.stderr
    assert res_wb.stdout.strip() == "UNSET"
    assert not (wb_state / "ramp.txt").exists()
    assert not (wb_state / "handoff.txt").exists()
    assert not (wb_state / "way_back.txt.tmp").exists()
    wb_raw = (wb_state / "way_back.txt").read_text(encoding="utf-8").strip()
    assert re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", wb_raw), wb_raw
    wb_ms = gate.parse_utc_ms(wb_raw)

    # Against the W0 written by the way-back block: R0 at or before W0 refuses
    # without writing, and R0 one second after W0 writes ramp.txt.
    w0_minus_1s = _ms_to_iso(wb_ms - 1_000)
    w0_plus_1s = _ms_to_iso(wb_ms + 1_000)
    w0_plus_30s = _ms_to_iso(wb_ms + 30_000)
    for refused_ramp in (
        f"{w0_minus_1s},{w0_plus_30s}",
        f"{wb_raw},{w0_plus_30s}",
    ):
        res_ref = subprocess.run(  # noqa: S603
            [bash, "-c", ramp_block],
            cwd=wb_dir,
            env={**base_env, "HOME": str(wb_dir), "RAMP": refused_ramp},
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_ref.returncode != 0, refused_ramp
        assert res_ref.stdout == "" and "way-back" in res_ref.stderr, (refused_ramp, res_ref.stderr)
        assert not (wb_state / "ramp.txt").exists()
        assert not (wb_state / "ramp.txt.tmp").exists()

    good_after_wb = f"{w0_plus_1s},{w0_plus_30s}"
    res_ok = subprocess.run(  # noqa: S603
        [bash, "-c", ramp_block],
        cwd=wb_dir,
        env={**base_env, "HOME": str(wb_dir), "RAMP": good_after_wb},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_ok.returncode == 0, res_ok.stdout + res_ok.stderr
    assert (wb_state / "ramp.txt").read_text(encoding="utf-8").strip() == good_after_wb

    # Exact fixed-time boundary checks including existing ramp.txt preservation,
    # equivalent UTC forms, 1 ms boundary, malformed way_back.txt, and ignoring WAY_BACK_OUT.
    fixed_dir = tmp_path / "fixed_wb"
    fixed_dir.mkdir()
    fixed_state = fixed_dir / ".tr-settle-weight"
    fixed_state.mkdir()
    fixed_w0 = "2026-12-22T12:00:00Z"
    (fixed_state / "way_back.txt").write_text(f"{fixed_w0}\n", encoding="utf-8")
    existing_sentinel = "2026-12-22T12:05:00Z,2026-12-22T12:05:30Z"
    (fixed_state / "ramp.txt").write_text(f"{existing_sentinel}\n", encoding="utf-8")

    for bad_r0 in (
        "2026-12-22T11:59:59Z",
        "2026-12-22T11:59:59.999Z",
        "2026-12-22T12:00:00Z",
        "2026-12-22T12:00:00.000Z",
        "2026-12-22T12:00:00+00:00",
    ):
        res_b = subprocess.run(  # noqa: S603
            [bash, "-c", ramp_block],
            cwd=fixed_dir,
            env={**base_env, "HOME": str(fixed_dir), "RAMP": f"{bad_r0},2026-12-22T12:01:00Z"},
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_b.returncode != 0 and res_b.stdout == "", bad_r0
        assert "way-back" in res_b.stderr and fixed_w0 in res_b.stderr, (bad_r0, res_b.stderr)
        assert (fixed_state / "ramp.txt").read_text(encoding="utf-8").strip() == existing_sentinel
        assert not (fixed_state / "ramp.txt.tmp").exists()

    for good_r0 in ("2026-12-22T12:00:00.001Z", "2026-12-22T12:00:01Z"):
        want_val = f"{good_r0},2026-12-22T12:01:00Z"
        res_g = subprocess.run(  # noqa: S603
            [bash, "-c", ramp_block],
            cwd=fixed_dir,
            env={**base_env, "HOME": str(fixed_dir), "RAMP": want_val},
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_g.returncode == 0, (good_r0, res_g.stderr)
        assert (fixed_state / "ramp.txt").read_text(encoding="utf-8").strip() == want_val

    for bad_wb_content in ("", "\n", "not-a-time\n", "2026-02-30T12:00:00Z\n", f"{fixed_w0}\nextra\n"):
        bad_dir = tmp_path / f"bad_wb_{abs(hash(bad_wb_content))}"
        bad_dir.mkdir()
        bad_state = bad_dir / ".tr-settle-weight"
        bad_state.mkdir()
        (bad_state / "way_back.txt").write_text(bad_wb_content, encoding="utf-8")
        res_bad_wb = subprocess.run(  # noqa: S603
            [bash, "-c", ramp_block],
            cwd=bad_dir,
            env={**base_env, "HOME": str(bad_dir), "RAMP": "2026-12-22T12:00:01Z,2026-12-22T12:01:00Z"},
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_bad_wb.returncode != 0 and not (bad_state / "ramp.txt").exists(), bad_wb_content
        assert res_bad_wb.stderr.strip() != ""

    # Setting WAY_BACK_OUT has no effect: step 6 still writes
    # $HOME/.tr-settle-weight/way_back.txt and the ramp record still reads it.
    custom_wb_dir = tmp_path / "custom_wb"
    custom_wb_dir.mkdir()
    custom_wb_state = custom_wb_dir / ".tr-settle-weight"
    custom_wb_state.mkdir()
    (custom_wb_state / "ramp.txt").write_text(f"{old_ramp}\n", encoding="utf-8")
    (custom_wb_state / "handoff.txt").write_text("5,2026-12-22T10:20:00Z,2026-12-22T10:20:30Z\n", encoding="utf-8")
    res_cwb = subprocess.run(  # noqa: S603
        [bash, "-c", way_back_block],
        cwd=custom_wb_dir,
        env={**base_env, "HOME": str(custom_wb_dir), "WAY_BACK_OUT": "custom_way_back.txt"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_cwb.returncode == 0, res_cwb.stderr
    assert (custom_wb_state / "way_back.txt").exists()
    assert not (custom_wb_dir / "custom_way_back.txt").exists()
    cwb_raw = (custom_wb_state / "way_back.txt").read_text(encoding="utf-8").strip()
    cwb_ms = gate.parse_utc_ms(cwb_raw)
    res_cwb_ref = subprocess.run(  # noqa: S603
        [bash, "-c", ramp_block],
        cwd=custom_wb_dir,
        env={
            **base_env,
            "HOME": str(custom_wb_dir),
            "WAY_BACK_OUT": "other_way_back.txt",
            "RAMP": f"{cwb_raw},{_ms_to_iso(cwb_ms + 30_000)}",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_cwb_ref.returncode != 0 and not (custom_wb_state / "ramp.txt").exists()
    cwb_good = f"{_ms_to_iso(cwb_ms + 1_000)},{_ms_to_iso(cwb_ms + 30_000)}"
    res_cwb_ok = subprocess.run(  # noqa: S603
        [bash, "-c", ramp_block],
        cwd=custom_wb_dir,
        env={**base_env, "HOME": str(custom_wb_dir), "WAY_BACK_OUT": "other_way_back.txt", "RAMP": cwb_good},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_cwb_ok.returncode == 0 and (custom_wb_state / "ramp.txt").read_text(encoding="utf-8").strip() == cwb_good


def test_start_pool_refuses_systemd_start_within_five_minutes_before_start(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """On a --start pool read (closing or not), the journal read must hold no
    fastpath.service systemd start line for a node in --nodes at a time T with
    S - 5 minutes < T < S. A start at exactly S - 5 minutes is allowed, a start
    1 ms later is refused naming the node and time, and a systemd start on a
    node not in --nodes is refused."""
    s_10_ms = START_MS
    s_10_iso = START_ISO
    e_11_ms = END_MS
    e_11_iso = END_ISO
    b_spec = "2026-12-22T11:20:00Z,2026-12-22T11:20:30Z"
    b0_ms = gate.parse_utc_ms("2026-12-22T11:20:00Z")
    b1_p_ms = gate.parse_utc_ms("2026-12-22T11:20:30Z") + 5 * MINUTE
    rj_0954 = [_systemd_start_entry(NODES[0], s_10_ms - 6 * MINUTE, process="p1")]

    def make_restarted_journal(
        sys_at_ms: int,
        *,
        node: str = NODES[0],
        end_ms: int = e_11_ms,
        compare_close: bool = False,
        sys_timestamp: str | None = "AUTO",
    ) -> list[dict[str, Any]]:
        other_node = NODES[1] if node == NODES[0] else NODES[0]
        proc_start_ms = min(sys_at_ms + 1_000, s_10_ms - 10_000)
        steady_other = _steady_journal(
            500,
            500,
            start_ms=s_10_ms,
            end_ms=end_ms,
            narrow_start_ms=s_10_ms,
            narrow_end_ms=b0_ms if compare_close else end_ms,
            compare_close=compare_close,
        )
        other_entries = [
            e for e in steady_other if e["labels"]["compute.googleapis.com/resource_name"] == other_node
        ]
        n_end_ms = b0_ms if compare_close else end_ms
        node_entries = [
            _systemd_start_entry(node, sys_at_ms, timestamp=sys_timestamp, process="new_proc"),
            _start_pass_entry(node, "new_proc", proc_start_ms),
            _pass_entry(node, "new_proc", proc_start_ms, s_10_ms - 5_000, added={"le_5ms": 0}),
            _pass_entry(node, "new_proc", proc_start_ms, s_10_ms + 30_000, added={"le_5ms": 0}),
            _pass_entry(node, "new_proc", proc_start_ms, n_end_ms - 30_000, added={"le_5ms": 500}),
            _pass_entry(node, "new_proc", proc_start_ms, end_ms + 30_000, added={"le_5ms": 500}),
            _settle_entry(node, "new_proc", s_10_ms - 5_000, totals={"arrived": 0}),
            _settle_entry(node, "new_proc", end_ms + 30_000, totals={"arrived": 500, "same": 500}),
        ]
        if compare_close:
            node_entries.append(
                _settle_entry(
                    node, "new_proc", end_ms + 5 * MINUTE + 30_000, totals={"arrived": 500, "same": 500}
                )
            )
        return node_entries + other_entries

    # Round 21 exact case: old binary boots at 09:54 (in restart journal), then
    # node restarts onto the new binary at 09:57 (in journal). Both ordinary
    # and closing --start 10:00 pool reads must refuse naming node and time.
    t_0957 = s_10_ms - 3 * MINUTE
    j_r21 = make_restarted_journal(t_0957)
    for w in (0, 1, 50):
        rc_r21, out_r21, err_r21 = _run_gate(
            tmp_path,
            capsys,
            weight=w,
            scope="pool",
            start=s_10_iso,
            end=e_11_iso,
            restart_journal=rj_0954,
            edge_lb=[],
            other_lb=[],
            journal=j_r21,
        )
        assert rc_r21 == 2 and out_r21 is None, (w, err_r21)
        assert NODES[0] in err_r21 and "2026-12-22T09:57:00Z" in err_r21, (w, err_r21)

    j_r21_close = make_restarted_journal(t_0957, end_ms=b1_p_ms, compare_close=True)
    rc_r21_cl, out_r21_cl, err_r21_cl = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        configured_weight=5,
        closing=True,
        scope="pool",
        start=s_10_iso,
        next_applied=b_spec,
        restart_journal=rj_0954,
        edge_lb=[],
        other_lb=[],
        journal=j_r21_close,
    )
    assert rc_r21_cl == 2 and out_r21_cl is None
    assert NODES[0] in err_r21_cl and "2026-12-22T09:57:00Z" in err_r21_cl

    # Late restart on the second listed node (NODES[1]) is also refused naming NODES[1].
    j_r21_n2 = make_restarted_journal(t_0957, node=NODES[1])
    rc_n2, out_n2, err_n2 = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=s_10_iso,
        end=e_11_iso,
        restart_journal=rj_0954,
        edge_lb=[],
        other_lb=[],
        journal=j_r21_n2,
    )
    assert rc_n2 == 2 and out_n2 is None
    assert NODES[1] in err_n2 and "2026-12-22T09:57:00Z" in err_n2

    # Prescribed start at 11:00 (restart journal sees 09:57, journal starts at
    # 10:55 so 09:57 is before the lookback) is accepted.
    rc_11, out_11, err_11 = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=HOUR2_ISO,
        end=HOUR2_END_ISO,
        restart_journal=[_systemd_start_entry(NODES[0], t_0957, process="p1")],
        edge_lb=[],
        other_lb=[],
        journal=_steady_journal(500, 500, start_ms=END_MS, end_ms=HOUR2_END_MS),
    )
    assert rc_11 == 0 and out_11 is not None, err_11

    # Exact boundary: S - 5 minutes (09:55:00Z) is accepted; 1 ms later
    # (09:55:00.001Z) and 1 ms before S (09:59:59.999Z) are refused (ordinary
    # and closing reads).
    s_minus_5m = s_10_ms - 5 * MINUTE
    rj_at_5m = [_systemd_start_entry(NODES[0], s_minus_5m, process="new_proc")]
    rc_exact, out_exact, err_exact = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=s_10_iso,
        end=e_11_iso,
        restart_journal=rj_at_5m,
        edge_lb=[],
        other_lb=[],
        journal=make_restarted_journal(s_minus_5m),
    )
    assert rc_exact == 0 and out_exact is not None, err_exact

    rc_exact_cl, out_exact_cl, err_exact_cl = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        configured_weight=5,
        closing=True,
        scope="pool",
        start=s_10_iso,
        next_applied=b_spec,
        restart_journal=rj_at_5m,
        edge_lb=[],
        other_lb=[],
        journal=make_restarted_journal(s_minus_5m, end_ms=b1_p_ms, compare_close=True),
    )
    assert rc_exact_cl == 0 and out_exact_cl is not None, err_exact_cl

    for bad_t, expected_ts in (
        (s_minus_5m + 1, "2026-12-22T09:55:00.001Z"),
        (s_10_ms - 1, "2026-12-22T09:59:59.999Z"),
    ):
        j_bad = (
            make_restarted_journal(bad_t)
            if bad_t < s_10_ms - 10_000
            else [
                *_steady_journal(500, 500, start_ms=s_10_ms, end_ms=e_11_ms)[8:],
                _pass_entry(NODES[0], "old_p", s_10_ms - 10 * MINUTE, s_10_ms - 30_000, added={"le_5ms": 10}, last=1),
                _settle_entry(NODES[0], "old_p", s_10_ms - 30_000, totals={"arrived": 10, "same": 10}, last=1),
                _systemd_start_entry(NODES[0], bad_t, process="new_p"),
                _start_pass_entry(NODES[0], "new_p", s_10_ms),
                _pass_entry(NODES[0], "new_p", s_10_ms, e_11_ms - 30_000, added={"le_5ms": 500}),
                _pass_entry(NODES[0], "new_p", s_10_ms, e_11_ms + 30_000, added={"le_5ms": 500}),
                _settle_entry(NODES[0], "new_p", e_11_ms + 30_000, totals={"arrived": 500, "same": 500}),
            ]
        )
        rc_bt, out_bt, err_bt = _run_gate(
            tmp_path,
            capsys,
            weight=1,
            scope="pool",
            start=s_10_iso,
            end=e_11_iso,
            restart_journal=rj_0954,
            edge_lb=[],
            other_lb=[],
            journal=j_bad,
        )
        assert rc_bt == 2 and out_bt is None, (expected_ts, err_bt)
        assert NODES[0] in err_bt and expected_ts in err_bt, (expected_ts, err_bt)

    # Sub-millisecond timestamp after S - 5 minutes (500 microseconds) is also refused.
    rc_subms, out_subms, err_subms = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=s_10_iso,
        end=e_11_iso,
        restart_journal=rj_0954,
        edge_lb=[],
        other_lb=[],
        journal=make_restarted_journal(s_minus_5m, sys_timestamp="2026-12-22T09:55:00.000500Z"),
    )
    assert rc_subms == 2 and out_subms is None
    assert NODES[0] in err_subms and "2026-12-22T09:55:00.000500Z" in err_subms

    # Closing read also refuses S - 5 minutes + 1 ms.
    rc_1ms_cl, out_1ms_cl, err_1ms_cl = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        configured_weight=5,
        closing=True,
        scope="pool",
        start=s_10_iso,
        next_applied=b_spec,
        restart_journal=rj_0954,
        edge_lb=[],
        other_lb=[],
        journal=make_restarted_journal(s_minus_5m + 1, end_ms=b1_p_ms, compare_close=True),
    )
    assert rc_1ms_cl == 2 and out_1ms_cl is None
    assert NODES[0] in err_1ms_cl and "2026-12-22T09:55:00.001Z" in err_1ms_cl

    # A clean restart at exactly S (10:00:00Z) does not trip the T < S check,
    # but on --scope pool the process starting at S is refused by the
    # no-pool-restart rule (naming node, process, and start), while --scope hour
    # still allows it.
    j_at_s = [
        *_steady_journal(500, 500, start_ms=s_10_ms, end_ms=e_11_ms)[8:],
        _pass_entry(NODES[0], "old_s", s_10_ms - 10 * MINUTE, s_10_ms - 30_000, added={"le_5ms": 10}),
        _pass_entry(NODES[0], "old_s", s_10_ms - 10 * MINUTE, s_10_ms - 10_000, added={"le_5ms": 10}, last=1),
        _settle_entry(NODES[0], "old_s", s_10_ms - 30_000, totals={"arrived": 10, "same": 10}),
        _settle_entry(NODES[0], "old_s", s_10_ms - 10_000, totals={"arrived": 10, "same": 10}, last=1),
        _systemd_start_entry(NODES[0], s_10_ms, process="new_s"),
        _start_pass_entry(NODES[0], "new_s", s_10_ms),
        _pass_entry(NODES[0], "new_s", s_10_ms, e_11_ms - 30_000, added={"le_5ms": 500}),
        _pass_entry(NODES[0], "new_s", s_10_ms, e_11_ms + 30_000, added={"le_5ms": 500}),
        _settle_entry(NODES[0], "new_s", e_11_ms + 30_000, totals={"arrived": 500, "same": 500}),
    ]
    rc_at_s, out_at_s, err_at_s = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=s_10_iso,
        end=e_11_iso,
        restart_journal=rj_0954,
        edge_lb=[],
        other_lb=[],
        journal=j_at_s,
    )
    assert rc_at_s == 2 and out_at_s is None, err_at_s
    assert NODES[0] in err_at_s and "new_s" in err_at_s and str(s_10_ms) in err_at_s
    assert "between --start minus 5 minutes and --start" not in err_at_s

    rc_at_s_hr, out_at_s_hr, err_at_s_hr = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        scope="hour",
        start=s_10_iso,
        end=e_11_iso,
        edge_lb=[],
        other_lb=[],
        journal=j_at_s,
    )
    assert rc_at_s_hr == 0 and out_at_s_hr is not None, err_at_s_hr

    # A systemd start on a node not in --nodes (at 09:57 or inside [S, E)) is
    # refused on ordinary and closing --start pools, --applied pools, and hour reads.
    clean_j = _steady_journal(500, 500, start_ms=s_10_ms, end_ms=e_11_ms)
    for unlisted_ts in (t_0957, s_10_ms + 10 * MINUTE):
        j_unlisted_start = [*clean_j, _systemd_start_entry("tr-fastpath-99", unlisted_ts)]
        rc_unlisted, out_unlisted, err_unlisted = _run_gate(
            tmp_path,
            capsys,
            weight=1,
            scope="pool",
            start=s_10_iso,
            end=e_11_iso,
            restart_journal=rj_0954,
            edge_lb=[],
            other_lb=[],
            journal=j_unlisted_start,
        )
        assert rc_unlisted == 2 and out_unlisted is None, (unlisted_ts, err_unlisted)
        assert "tr-fastpath-99" in err_unlisted and "--nodes" in err_unlisted, (unlisted_ts, err_unlisted)

        rc_unlisted_hr, out_unlisted_hr, err_unlisted_hr = _run_gate(
            tmp_path,
            capsys,
            weight=0,
            scope="hour",
            start=s_10_iso,
            end=e_11_iso,
            edge_lb=[],
            other_lb=[],
            journal=j_unlisted_start,
        )
        assert rc_unlisted_hr == 2 and out_unlisted_hr is None, (unlisted_ts, err_unlisted_hr)
        assert "tr-fastpath-99" in err_unlisted_hr and "--nodes" in err_unlisted_hr, (unlisted_ts, err_unlisted_hr)

    clean_close_j = _steady_journal(
        500, 500, start_ms=s_10_ms, end_ms=b1_p_ms, narrow_start_ms=s_10_ms, narrow_end_ms=b0_ms, compare_close=True
    )
    rc_unlisted_cl, out_unlisted_cl, err_unlisted_cl = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        configured_weight=5,
        closing=True,
        scope="pool",
        start=s_10_iso,
        next_applied=b_spec,
        restart_journal=rj_0954,
        edge_lb=[],
        other_lb=[],
        journal=[*clean_close_j, _systemd_start_entry("tr-fastpath-99", t_0957)],
    )
    assert rc_unlisted_cl == 2 and out_unlisted_cl is None, err_unlisted_cl
    assert "tr-fastpath-99" in err_unlisted_cl and "--nodes" in err_unlisted_cl

    a_unlisted_spec = "2026-12-22T10:20:00Z,2026-12-22T10:20:30Z"
    a_unlisted_0 = gate.parse_utc_ms("2026-12-22T10:20:00Z")
    a_unlisted_1p = gate.parse_utc_ms("2026-12-22T10:20:30Z") + 5 * MINUTE
    rc_unlisted_ap, out_unlisted_ap, err_unlisted_ap = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        applied=a_unlisted_spec,
        end=HOUR2_END_ISO,
        edge_lb=[],
        other_lb=[],
        journal=[
            *_steady_journal(
                50, 50, start_ms=a_unlisted_0, end_ms=HOUR2_END_MS, narrow_start_ms=a_unlisted_1p, narrow_end_ms=HOUR2_END_MS
            ),
            _systemd_start_entry("tr-fastpath-99", a_unlisted_0 + 10 * MINUTE),
        ],
    )
    assert rc_unlisted_ap == 2 and out_unlisted_ap is None, err_unlisted_ap
    assert "tr-fastpath-99" in err_unlisted_ap and "--nodes" in err_unlisted_ap

    # A non-start line (or wrong-unit line) on a node not in --nodes is still refused.
    rc_unlisted_bad, out_unlisted_bad, _ = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=s_10_iso,
        end=e_11_iso,
        restart_journal=rj_0954,
        edge_lb=[],
        other_lb=[],
        journal=[
            *clean_j,
            _systemd_start_entry("tr-fastpath-99", t_0957, unit="fastpath.service-check.service"),
        ],
    )
    assert rc_unlisted_bad == 2 and out_unlisted_bad is None

    # Step 5 wording refuses unlisted nodes' journal lines instead of ignoring them.
    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    flat5 = " ".join(step5.split())
    assert "starts on nodes not in `--nodes` are ignored" not in flat5
    assert (
        "On any read, a node not in `--nodes` whose last line is before `S - 5 minutes` "
        "does not refuse the read, while one with a line at or after `S - 5 minutes` refuses it."
    ) in flat5


    # Non---start reads (--scope hour and --applied pool) still allow a clean
    # restart in (S - 5m, S).
    rc_hr_ok, out_hr_ok, err_hr_ok = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        scope="hour",
        start=s_10_iso,
        end=e_11_iso,
        edge_lb=[],
        other_lb=[],
        journal=j_r21,
    )
    assert rc_hr_ok == 0 and out_hr_ok is not None, err_hr_ok


def test_non_closing_pool_end_must_be_hour_boundary_and_runbook_reads_last_hour_end(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An ordinary (non-closing) pool read requires --end to be an hour
    boundary YYYY-MM-DDTHH:00:00Z, and the runbook's pool command takes --end
    from last_hour_end.txt (failing closed when missing) instead of POOL_END."""
    # Round 21 exact case: weight 100 applied 10:20..10:20:30 with 1000 fast
    # passes by 11:40 and two passes over 1 s at 11:45 and 11:50. Reading --end
    # 11:40 must be refused (exit 2), while reading to 12:00 misses (exit 1).
    a0_iso = "2026-12-22T10:20:00Z"
    a1_iso = "2026-12-22T10:20:30Z"
    a_spec = f"{a0_iso},{a1_iso}"
    a0_ms = gate.parse_utc_ms(a0_iso)
    a1_p_ms = gate.parse_utc_ms(a1_iso) + 5 * MINUTE
    a1_p_iso = gate.format_utc_ms(a1_p_ms)
    t_1140 = gate.parse_utc_ms("2026-12-22T11:40:00Z")
    t_1145 = gate.parse_utc_ms("2026-12-22T11:45:00Z")
    t_1150 = gate.parse_utc_ms("2026-12-22T11:50:00Z")
    started = a0_ms - 20 * MINUTE
    ramp_spec = "2026-12-22T09:20:00Z,2026-12-22T09:20:30Z"
    w100_j = [
        _pass_entry(NODES[0], "p1", started, a0_ms - 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "p1", started, a1_p_ms + 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "p1", started, t_1140 - 30_000, added={"le_5ms": 600}),
        _pass_entry(NODES[0], "p1", started, t_1140 + 30_000, added={"le_5ms": 600}),
        _pass_entry(NODES[0], "p1", started, t_1145, added={"le_5ms": 600, "gt_1s": 1}),
        _pass_entry(NODES[0], "p1", started, t_1150, added={"le_5ms": 600, "gt_1s": 2}),
        _pass_entry(NODES[0], "p1", started, HOUR2_END_MS - 30_000, added={"le_5ms": 600, "gt_1s": 2}),
        _pass_entry(NODES[0], "p1", started, HOUR2_END_MS + 30_000, added={"le_5ms": 600, "gt_1s": 2}),
        _settle_entry(NODES[0], "p1", a0_ms - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "p1", HOUR2_END_MS + 30_000, totals={"arrived": 602, "same": 602}),
        _pass_entry(NODES[1], "p2", started, a0_ms - 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[1], "p2", started, a1_p_ms + 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[1], "p2", started, t_1140 - 30_000, added={"le_5ms": 600}),
        _pass_entry(NODES[1], "p2", started, t_1140 + 30_000, added={"le_5ms": 600}),
        _pass_entry(NODES[1], "p2", started, HOUR2_END_MS - 30_000, added={"le_5ms": 600}),
        _pass_entry(NODES[1], "p2", started, HOUR2_END_MS + 30_000, added={"le_5ms": 600}),
        _settle_entry(NODES[1], "p2", a0_ms - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[1], "p2", HOUR2_END_MS + 30_000, totals={"arrived": 600, "same": 600}),
    ]

    rc_1140, out_1140, err_1140 = _run_gate(
        tmp_path,
        capsys,
        weight=100,
        scope="pool",
        applied=a_spec,
        end="2026-12-22T11:40:00Z",
        previous_end=a1_p_iso,
        handoff=f"100,{a_spec}",
        ramp=ramp_spec,
        edge_lb=[],
        other_lb=[],
        journal=w100_j,
    )
    assert rc_1140 == 2 and out_1140 is None
    assert "--end" in err_1140 and "2026-12-22T11:40:00Z" in err_1140 and "YYYY-MM-DDTHH:00:00Z" in err_1140

    rc_1200, out_1200, err_1200 = _run_gate(
        tmp_path,
        capsys,
        weight=100,
        scope="pool",
        applied=a_spec,
        end=HOUR2_END_ISO,
        previous_end=a1_p_iso,
        handoff=f"100,{a_spec}",
        ramp=ramp_spec,
        edge_lb=[],
        other_lb=[],
        journal=w100_j,
    )
    assert rc_1200 == 1 and out_1200 is not None, err_1200
    assert out_1200["gates"]["added"]["state"] == "missed"
    assert out_1200["totals"]["over_1s"] == 2

    # Every non-canonical --end form is refused on both --applied and --start pools
    # even when every other input is valid for the 10:00..12:00 span.
    two_hr_lb: dict[str, list[dict[str, Any]]] = {START_ISO: [], HOUR2_ISO: []}
    clean_ap_j = _steady_journal(
        500, 500, start_ms=a0_ms, end_ms=HOUR2_END_MS, narrow_start_ms=a1_p_ms, narrow_end_ms=HOUR2_END_MS
    )
    clean_st_j = _steady_journal(500, 500, start_ms=START_MS, end_ms=HOUR2_END_MS)
    rc_ap_good, out_ap_good, err_ap_good = _run_gate(
        tmp_path,
        capsys,
        weight=100,
        scope="pool",
        applied=a_spec,
        end=HOUR2_END_ISO,
        previous_end=a1_p_iso,
        handoff=f"100,{a_spec}",
        ramp=ramp_spec,
        edge_lb=two_hr_lb,
        other_lb=two_hr_lb,
        journal=clean_ap_j,
    )
    assert rc_ap_good == 0 and out_ap_good is not None, err_ap_good

    rc_st_good, out_st_good, err_st_good = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=START_ISO,
        end=HOUR2_END_ISO,
        edge_lb=two_hr_lb,
        other_lb=two_hr_lb,
        journal=clean_st_j,
    )
    assert rc_st_good == 0 and out_st_good is not None, err_st_good

    bad_ends: tuple[tuple[str, str], ...] = (
        ("2026-12-22T11:40:00Z", "YYYY-MM-DDTHH:00:00Z"),
        ("2026-12-22T11:59:59.999Z", "YYYY-MM-DDTHH:00:00Z"),
        ("2026-12-22T12:00:00.001Z", "YYYY-MM-DDTHH:00:00Z"),
        ("2026-12-22T12:00:00.000Z", "YYYY-MM-DDTHH:00:00Z"),
        ("2026-12-22T12:00:00+00:00", "YYYY-MM-DDTHH:00:00Z"),
        ("2026-12-22T12:00:00z", "UTC ISO time"),
        ("2026-02-30T12:00:00Z", "UTC ISO time"),
    )
    for bad_end, expect_err in bad_ends:
        rc_ba, out_ba, err_ba = _run_gate(
            tmp_path,
            capsys,
            weight=100,
            scope="pool",
            applied=a_spec,
            end=None,
            previous_end=a1_p_iso,
            handoff=f"100,{a_spec}",
            ramp=ramp_spec,
            extra_args=[f"--end={bad_end}"],
            edge_lb=two_hr_lb,
            other_lb=two_hr_lb,
            journal=clean_ap_j,
        )
        assert rc_ba == 2 and out_ba is None and expect_err in err_ba, (bad_end, err_ba)

        rc_bs, out_bs, err_bs = _run_gate(
            tmp_path,
            capsys,
            weight=1,
            scope="pool",
            start=START_ISO,
            end=None,
            extra_args=[f"--end={bad_end}"],
            edge_lb=two_hr_lb,
            other_lb=two_hr_lb,
            journal=clean_st_j,
        )
        assert rc_bs == 2 and out_bs is None, (bad_end, err_bs)
        if bad_end in ("2026-12-22T12:00:00.000Z", "2026-12-22T12:00:00+00:00"):
            assert "YYYY-MM-DDTHH:00:00Z" in err_bs, (bad_end, err_bs)

    # Runbook pool command reads --end from $HOME/.tr-settle-weight/last_hour_end.txt,
    # never references POOL_END or LAST_HOUR_END_OUT, fails closed when
    # last_hour_end.txt is missing, and chains directly from the hourly evaluator block.
    bash = shutil.which("bash") or "/bin/bash"
    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    assert not re.search(r"\bPOOL_END\b", step5)
    assert "LAST_HOUR_END_OUT" not in step5
    blocks = [textwrap.dedent(b) for b in re.findall(r"```bash\n(.*?)```", step5, flags=re.S)]
    hour_block = next(b for b in blocks if "--scope hour" in b and "settle_weight_gate.py" in b)
    pool_block = next(b for b in blocks if "--handoff" in b and "--closing" not in b)
    assert "$HOME/.tr-settle-weight/last_hour_end.txt" in pool_block
    assert not re.search(r"\bPOOL_END\b", pool_block)

    work = tmp_path / "rb_pool_end"
    work.mkdir()
    state = work / ".tr-settle-weight"
    state.mkdir()
    sbin = work / "bin"
    sbin.mkdir()
    (sbin / "python3").symlink_to(sys.executable)
    hour3_iso = "2026-12-22T13:00:00Z"
    hour3_ms = gate.parse_utc_ms(hour3_iso)
    b0_iso = "2026-12-22T11:20:00Z"
    b1_iso = "2026-12-22T11:20:30Z"
    b_spec = f"{b0_iso},{b1_iso}"
    b0_ms = gate.parse_utc_ms(b0_iso)
    b1_p_ms = gate.parse_utc_ms(b1_iso) + 5 * MINUTE
    b1_p_iso = gate.format_utc_ms(b1_p_ms)

    for h_iso in (HOUR2_ISO, HOUR2_END_ISO):
        tag = h_iso.replace(":", "")
        (state / f"edge_lb_{tag}.json").write_text(
            json.dumps(_wrap_lb(h_iso, [], backend=gate.EDGE_BACKEND)), encoding="utf-8"
        )
        (state / f"other_lb_{tag}.json").write_text(
            json.dumps(_wrap_lb(h_iso, [], backend=gate.OTHER_BACKEND)), encoding="utf-8"
        )
    (state / "configured_weight.txt").write_text("50\n", encoding="utf-8")
    (state / "last_pool_end.txt").write_text(f"{b1_p_iso}\n", encoding="utf-8")
    (state / "handoff.txt").write_text(f"50,{b_spec}\n", encoding="utf-8")
    (state / "ramp.txt").write_text(f"{ramp_spec}\n", encoding="utf-8")
    (state / "journal.json").write_text(
        json.dumps(
            _steady_journal(
                500, 500, start_ms=b0_ms, end_ms=hour3_ms, narrow_start_ms=b1_p_ms, narrow_end_ms=hour3_ms
            )
        ),
        encoding="utf-8",
    )
    (work / "journal_h12.json").write_text(
        json.dumps(_steady_journal(500, 500, start_ms=HOUR2_END_MS, end_ms=hour3_ms)),
        encoding="utf-8",
    )
    (work / "compare_h12.json").write_text(
        json.dumps(_steady_compare(start_ms=HOUR2_END_MS, end_ms=hour3_ms)),
        encoding="utf-8",
    )
    base_env = {**os.environ, "HOME": str(work), "PATH": f"{sbin}:{os.environ['PATH']}"}

    # Missing last_hour_end.txt fails closed even when POOL_END is set in env.
    res_missing = subprocess.run(  # noqa: S603
        [bash, "-c", pool_block],
        cwd=ROOT,
        env={**base_env, "POOL_END": hour3_iso},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_missing.returncode != 0 and res_missing.stdout == ""

    # Non-hour value in last_hour_end.txt is refused (exit 2).
    (state / "last_hour_end.txt").write_text("2026-12-22T12:40:00Z\n", encoding="utf-8")
    res_mid = subprocess.run(  # noqa: S603
        [bash, "-c", pool_block],
        cwd=ROOT,
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_mid.returncode == 2 and res_mid.stdout == ""
    assert "YYYY-MM-DDTHH:00:00Z" in res_mid.stderr

    # Hourly evaluator writes 13:00:00Z to last_hour_end.txt, and the pool
    # command reads it directly (ignoring any POOL_END or LAST_HOUR_END_OUT env var).
    (state / "last_hour_end.txt").write_text(f"{HOUR2_END_ISO}\n", encoding="utf-8")
    res_hr = subprocess.run(  # noqa: S603
        [bash, "-c", hour_block],
        cwd=ROOT,
        env={
            **base_env,
            "HOUR": HOUR2_END_ISO,
            "JOURNAL_OUT": str(work / "journal_h12.json"),
            "COMPARE_OUT": str(work / "compare_h12.json"),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_hr.returncode == 0, res_hr.stdout + res_hr.stderr
    assert (state / "last_hour_end.txt").read_text(encoding="utf-8").strip() == hour3_iso

    res_pool_ok = subprocess.run(  # noqa: S603
        [bash, "-c", pool_block],
        cwd=ROOT,
        env={**base_env, "POOL_END": "2026-12-22T11:40:00Z"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_pool_ok.returncode == 0, res_pool_ok.stdout + res_pool_ok.stderr
    assert json.loads(res_pool_ok.stdout)["end"] == hour3_iso

    # LAST_HOUR_END_OUT is ignored: pool read fails closed when
    # $HOME/.tr-settle-weight/last_hour_end.txt is absent even if a custom file exists.
    (work / "custom_hr_end.txt").write_text(f"{hour3_iso}\n", encoding="utf-8")
    (state / "last_hour_end.txt").unlink()
    res_custom_hr = subprocess.run(  # noqa: S603
        [bash, "-c", pool_block],
        cwd=ROOT,
        env={**base_env, "LAST_HOUR_END_OUT": str(work / "custom_hr_end.txt")},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_custom_hr.returncode != 0 and res_custom_hr.stdout == ""


def test_way_back_flag_required_on_positive_pools_and_refuses_old_ramp(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every pool read (weight 0 and closing reads included) and every hourly
    read requires --way-back PATH, treats a missing file as no way back,
    refuses unreadable or malformed files, and refuses any ramp whose R0 is not
    after W0 naming both times."""
    r0_iso = "2026-12-22T10:20:00Z"
    r1_iso = "2026-12-22T10:20:30Z"
    r_spec = f"{r0_iso},{r1_iso}"
    r0_ms = gate.parse_utc_ms(r0_iso)
    r1_p_ms = gate.parse_utc_ms(r1_iso) + 5 * MINUTE
    b0_iso = "2026-12-22T11:20:00Z"
    b1_iso = "2026-12-22T11:20:30Z"
    b_spec = f"{b0_iso},{b1_iso}"
    b0_ms = gate.parse_utc_ms(b0_iso)
    b1_p_ms = gate.parse_utc_ms(b1_iso) + 5 * MINUTE
    hour3_iso = "2026-12-22T13:00:00Z"
    hour3_ms = gate.parse_utc_ms(hour3_iso)

    w1_j = _steady_journal(
        50, 50, start_ms=r0_ms, end_ms=HOUR2_END_MS, narrow_start_ms=r1_p_ms, narrow_end_ms=HOUR2_END_MS
    )
    w1_close_j = _steady_journal(
        50, 50, start_ms=r0_ms, end_ms=b1_p_ms, narrow_start_ms=r1_p_ms, narrow_end_ms=b0_ms, compare_close=True
    )
    st_j = _steady_journal(500, 500, start_ms=HOUR2_END_MS, end_ms=hour3_ms)
    st_rj = [_systemd_start_entry(NODES[0], HOUR2_END_MS - 10 * MINUTE, process="p1")]
    missing_wb = tmp_path / "absent_way_back.txt"

    # Missing --way-back is refused (exit 2) at every positive weight, on both
    # --applied and --start pools and on closing reads.
    for w in (1, 5, 50, 100):
        rc_miss_st, out_miss_st, err_miss_st = _run_gate(
            tmp_path,
            capsys,
            weight=w,
            scope="pool",
            start=HOUR2_END_ISO,
            end=hour3_iso,
            handoff=None if w == 1 else f"{w},{b_spec}",
            ramp=r_spec,
            way_back=None,
            restart_journal=st_rj,
            edge_lb=[],
            other_lb=[],
            journal=st_j,
        )
        assert rc_miss_st == 2 and out_miss_st is None and "requires --way-back" in err_miss_st, (w, err_miss_st)

    rc_miss_ap, out_miss_ap, err_miss_ap = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        applied=r_spec,
        end=HOUR2_END_ISO,
        handoff=None,
        ramp=r_spec,
        way_back=None,
        edge_lb=[],
        other_lb=[],
        journal=w1_j,
    )
    assert rc_miss_ap == 2 and out_miss_ap is None and "requires --way-back" in err_miss_ap

    rc_miss_cl, out_miss_cl, err_miss_cl = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        configured_weight=5,
        closing=True,
        scope="pool",
        applied=r_spec,
        next_applied=b_spec,
        handoff=None,
        ramp=r_spec,
        way_back=None,
        edge_lb=[],
        other_lb=[],
        journal=w1_close_j,
    )
    assert rc_miss_cl == 2 and out_miss_cl is None and "requires --way-back" in err_miss_cl

    # Missing --way-back is refused on --scope hour at every weight and at
    # weight 0 on --scope pool; passing a missing way-back file succeeds at
    # weight 0 on --scope pool.
    for w in (0, 1, 5, 50, 100):
        rc_hr, out_hr, err_hr = _run_gate(
            tmp_path,
            capsys,
            weight=w,
            scope="hour",
            start=START_ISO,
            end=END_ISO,
            way_back=None,
            edge_lb=[],
            other_lb=[],
            journal=_steady_journal(0, 0) if w == 0 else _steady_journal(500, 500),
        )
        assert rc_hr == 2 and out_hr is None and "requires --way-back" in err_hr, (w, err_hr)

    rc_w0_miss, out_w0_miss, err_w0_miss = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        scope="pool",
        start=START_ISO,
        end=END_ISO,
        ramp=None,
        way_back=None,
        edge_lb=[],
        other_lb=[],
        journal=_steady_journal(0, 0),
    )
    assert rc_w0_miss == 2 and out_w0_miss is None and "requires --way-back" in err_w0_miss

    rc_w0_wb, out_w0_wb, err_w0_wb = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        scope="pool",
        start=START_ISO,
        end=END_ISO,
        ramp=None,
        way_back=missing_wb,
        edge_lb=[],
        other_lb=[],
        journal=_steady_journal(0, 0),
    )
    assert rc_w0_wb == 0 and out_w0_wb is not None, err_w0_wb

    # Empty --way-back path is refused.
    rc_empty_arg, out_empty_arg, err_empty_arg = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        applied=r_spec,
        end=HOUR2_END_ISO,
        handoff=None,
        ramp=r_spec,
        way_back="",
        edge_lb=[],
        other_lb=[],
        journal=w1_j,
    )
    assert rc_empty_arg == 2 and out_empty_arg is None and "--way-back" in err_empty_arg and "empty" in err_empty_arg

    # Non-existent --way-back path means no way back has been taken.
    rc_no_wb, out_no_wb, err_no_wb = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        applied=r_spec,
        end=HOUR2_END_ISO,
        handoff=None,
        ramp=r_spec,
        way_back=missing_wb,
        edge_lb=[],
        other_lb=[],
        journal=w1_j,
    )
    assert rc_no_wb == 0 and out_no_wb is not None, err_no_wb

    # Exact 1 ms boundary between R0 and W0 across ordinary --applied, --start,
    # and --closing pool reads.
    for w0_val, want_rc in (
        ("2026-12-22T10:19:59Z", 0),
        ("2026-12-22T10:19:59.999Z", 0),
        ("2026-12-22T10:20:00Z", 2),
        ("2026-12-22T10:20:00.000Z", 2),
        ("2026-12-22T10:20:00+00:00", 2),
        ("2026-12-22T10:20:00.001Z", 2),
        ("2026-12-22T12:00:00Z", 2),
    ):
        wb_file = tmp_path / f"wb_{w0_val.replace(':', '_').replace('+', 'p')}.txt"
        wb_file.write_text(f"{w0_val}\n", encoding="utf-8")

        rc_ap, out_ap, err_ap = _run_gate(
            tmp_path,
            capsys,
            weight=1,
            scope="pool",
            applied=r_spec,
            end=HOUR2_END_ISO,
            handoff=None,
            ramp=r_spec,
            way_back=wb_file,
            edge_lb=[],
            other_lb=[],
            journal=w1_j,
        )
        assert rc_ap == want_rc, (w0_val, err_ap)
        if want_rc == 2:
            assert out_ap is None and r0_iso in err_ap and w0_val in err_ap, (w0_val, err_ap)
        else:
            assert out_ap is not None, w0_val

        rc_cl, out_cl, err_cl = _run_gate(
            tmp_path,
            capsys,
            weight=1,
            configured_weight=5,
            closing=True,
            scope="pool",
            applied=r_spec,
            next_applied=b_spec,
            handoff=None,
            ramp=r_spec,
            way_back=wb_file,
            edge_lb=[],
            other_lb=[],
            journal=w1_close_j,
        )
        assert rc_cl == want_rc, (w0_val, err_cl)
        if want_rc == 2:
            assert out_cl is None and r0_iso in err_cl and w0_val in err_cl, (w0_val, err_cl)
        else:
            assert out_cl is not None, w0_val

        rc_st, out_st, err_st = _run_gate(
            tmp_path,
            capsys,
            weight=5,
            scope="pool",
            start=HOUR2_END_ISO,
            end=hour3_iso,
            handoff=f"5,{b_spec}",
            ramp=r_spec,
            way_back=wb_file,
            restart_journal=st_rj,
            edge_lb=[],
            other_lb=[],
            journal=st_j,
        )
        assert rc_st == want_rc, (w0_val, err_st)
        if want_rc == 2:
            assert out_st is None and r0_iso in err_st and w0_val in err_st, (w0_val, err_st)
        else:
            assert out_st is not None, w0_val

    # Equivalent UTC form on R0 (R0 == W0 with +00:00) is also refused naming both times.
    wb_eq = tmp_path / "wb_eq.txt"
    wb_eq.write_text(f"{r0_iso}\n", encoding="utf-8")
    r_plus_zero = "2026-12-22T10:20:00+00:00,2026-12-22T10:20:30Z"
    rc_eq, out_eq, err_eq = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        applied=r_spec,
        end=HOUR2_END_ISO,
        handoff=None,
        ramp=r_plus_zero,
        way_back=wb_eq,
        edge_lb=[],
        other_lb=[],
        journal=w1_j,
    )
    assert rc_eq == 2 and out_eq is None
    assert "2026-12-22T10:20:00+00:00" in err_eq and r0_iso in err_eq

    # Malformed and unreadable --way-back files are refused (exit 2).
    for idx, bad_content in enumerate((
        "",
        "\n",
        "not-a-time\n",
        "2026-02-30T10:19:00Z\n",
        "2026-12-22T10:19:00+02:00\n",
        "2026-12-22T10:19:00Z\nextra\n",
        " 2026-12-22T10:19:00Z\n",
    )):
        bad_wb = tmp_path / f"bad_wb_{idx}.txt"
        bad_wb.write_text(bad_content, encoding="utf-8")
        rc_b, out_b, err_b = _run_gate(
            tmp_path,
            capsys,
            weight=1,
            scope="pool",
            applied=r_spec,
            end=HOUR2_END_ISO,
            handoff=None,
            ramp=r_spec,
            way_back=bad_wb,
            edge_lb=[],
            other_lb=[],
            journal=w1_j,
        )
        assert rc_b == 2 and out_b is None and "--way-back" in err_b, (idx, bad_content, err_b)

    bad_utf8 = tmp_path / "bad_utf8_wb.txt"
    bad_utf8.write_bytes(b"\xff\xfe\x00")
    wb_dir = tmp_path / "wb_is_dir"
    wb_dir.mkdir()
    broken_link = tmp_path / "broken_wb_link.txt"
    broken_link.symlink_to(tmp_path / "target_does_not_exist.txt")
    for unreadable in (bad_utf8, wb_dir, broken_link):
        rc_u, out_u, err_u = _run_gate(
            tmp_path,
            capsys,
            weight=1,
            scope="pool",
            applied=r_spec,
            end=HOUR2_END_ISO,
            handoff=None,
            ramp=r_spec,
            way_back=unreadable,
            edge_lb=[],
            other_lb=[],
            journal=w1_j,
        )
        assert rc_u == 2 and out_u is None and "--way-back" in err_u, (unreadable, err_u)

    # Runbook step 5 and step 6 remove WAY_BACK_OUT and pass --way-back way_back.txt
    # on every pool, closing, and hourly block.
    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    step6 = doc[doc.index("### 6. The way back") : doc.index("## Turning the edge policy")]
    assert "WAY_BACK_OUT" not in step5 and "WAY_BACK_OUT" not in step6
    assert "WAY_BACK_OUT" not in SCRIPT.read_text(encoding="utf-8")
    step5_blocks = [textwrap.dedent(b) for b in re.findall(r"```bash\n(.*?)```", step5, flags=re.S)]
    pool_blocks = [b for b in step5_blocks if "settle_weight_gate.py" in b and "--scope pool" in b]
    hour_blocks = [b for b in step5_blocks if "settle_weight_gate.py" in b and "--scope hour" in b]
    assert len(pool_blocks) == 2 and len(hour_blocks) == 1
    for blk in [*pool_blocks, *hour_blocks]:
        assert '--way-back "$HOME/.tr-settle-weight/way_back.txt"' in blk, blk


def test_start_pool_leading_process_requires_restart_journal_match(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """On a --start pool read (closing or not), a leading process starting at
    or after S - 5 minutes with no matching systemd start in --journal is
    accepted only if --restart-journal holds its systemd start by matching
    INVOCATION_ID for its node; reads without --start keep the leading-process
    exception inside [S - 5 minutes, S)."""
    s_10_ms = START_MS
    s_10_iso = START_ISO
    e_11_ms = END_MS
    e_11_iso = END_ISO
    b_spec = "2026-12-22T11:20:00Z,2026-12-22T11:20:30Z"
    b0_ms = gate.parse_utc_ms("2026-12-22T11:20:00Z")
    b1_p_ms = gate.parse_utc_ms("2026-12-22T11:20:30Z") + 5 * MINUTE
    t_0952 = gate.parse_utc_ms("2026-12-22T09:52:00Z")
    t_0957_05 = gate.parse_utc_ms("2026-12-22T09:57:05Z")

    def make_leading_journal(
        lead_start_ms: int,
        *,
        node: str = NODES[0],
        proc: str = "new_lead",
        start_ms: int = s_10_ms,
        end_ms: int = e_11_ms,
        narrow_start_ms: int | None = None,
        narrow_end_ms: int | None = None,
        compare_close: bool = False,
    ) -> list[dict[str, Any]]:
        other_node = NODES[1] if node == NODES[0] else NODES[0]
        n_start = start_ms if narrow_start_ms is None else narrow_start_ms
        n_end = end_ms if narrow_end_ms is None else narrow_end_ms
        steady = _steady_journal(
            500,
            500,
            start_ms=start_ms,
            end_ms=end_ms,
            narrow_start_ms=n_start,
            narrow_end_ms=n_end,
            compare_close=compare_close,
        )
        other_entries = [
            e for e in steady if e["labels"]["compute.googleapis.com/resource_name"] == other_node
        ]
        node_entries = [
            _start_pass_entry(node, proc, lead_start_ms),
            *(
                [_pass_entry(node, proc, lead_start_ms, start_ms - 5_000, added={"le_5ms": 0})]
                if lead_start_ms <= start_ms - 5_000
                else []
            ),
            _pass_entry(node, proc, lead_start_ms, n_start + 30_000, added={"le_5ms": 0}),
            _pass_entry(node, proc, lead_start_ms, n_end - 30_000, added={"le_5ms": 500}),
            _pass_entry(node, proc, lead_start_ms, end_ms + 30_000, added={"le_5ms": 500}),
            *(
                [_settle_entry(node, proc, start_ms - 5_000, totals={"arrived": 0})]
                if lead_start_ms <= start_ms - 5_000
                else []
            ),
            _settle_entry(node, proc, end_ms + 30_000, totals={"arrived": 500, "same": 500}),
        ]
        if compare_close:
            node_entries.append(
                _settle_entry(
                    node, proc, end_ms + 5 * MINUTE + 30_000, totals={"arrived": 500, "same": 500}
                )
            )
        return node_entries + other_entries

    # Old binary booted at 09:52 (different invocation id) and new binary's
    # process started at 09:57:05 with its own systemd line lost from --journal.
    # Ordinary and closing --start 10:00 pool reads must both refuse naming
    # node, process, and started_ms.
    rj_0952 = [_systemd_start_entry(NODES[0], t_0952, process="p1")]
    j_lead_0957 = make_leading_journal(t_0957_05)
    for w in (0, 1, 50):
        rc_r, out_r, err_r = _run_gate(
            tmp_path,
            capsys,
            weight=w,
            scope="pool",
            start=s_10_iso,
            end=e_11_iso,
            restart_journal=rj_0952,
            edge_lb=[],
            other_lb=[],
            journal=j_lead_0957,
        )
        assert rc_r == 2 and out_r is None, (w, err_r)
        assert NODES[0] in err_r and "new_lead" in err_r and str(t_0957_05) in err_r, (w, err_r)

    j_lead_close = make_leading_journal(
        t_0957_05, end_ms=b1_p_ms, narrow_start_ms=s_10_ms, narrow_end_ms=b0_ms, compare_close=True
    )
    rc_cl, out_cl, err_cl = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        configured_weight=5,
        closing=True,
        scope="pool",
        start=s_10_iso,
        next_applied=b_spec,
        restart_journal=rj_0952,
        edge_lb=[],
        other_lb=[],
        journal=j_lead_close,
    )
    assert rc_cl == 2 and out_cl is None, err_cl
    assert NODES[0] in err_cl and "new_lead" in err_cl and str(t_0957_05) in err_cl

    # Moving to the prescribed --start 11:00:00Z passes cleanly.
    rc_11, out_11, err_11 = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=HOUR2_ISO,
        end=HOUR2_END_ISO,
        restart_journal=[_systemd_start_entry(NODES[0], gate.parse_utc_ms("2026-12-22T09:57:00Z"), process="p1")],
        edge_lb=[],
        other_lb=[],
        journal=_steady_journal(500, 500, start_ms=END_MS, end_ms=HOUR2_END_MS),
    )
    assert rc_11 == 0 and out_11 is not None, err_11

    # Matching by invocation id in --restart-journal passes on ordinary and
    # closing --start pools even when the start is more than 240 s earlier
    # (09:52:00Z -> 09:57:05Z = 305 s), while a mismatched id refuses even at
    # 09:55:00Z.
    rj_matched = [_systemd_start_entry(NODES[0], t_0952, process="new_lead")]
    rc_ok, out_ok, err_ok = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=s_10_iso,
        end=e_11_iso,
        restart_journal=rj_matched,
        edge_lb=[],
        other_lb=[],
        journal=j_lead_0957,
    )
    assert rc_ok == 0 and out_ok is not None, err_ok

    rc_ok_cl, out_ok_cl, err_ok_cl = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        configured_weight=5,
        closing=True,
        scope="pool",
        start=s_10_iso,
        next_applied=b_spec,
        restart_journal=rj_matched,
        edge_lb=[],
        other_lb=[],
        journal=j_lead_close,
    )
    assert rc_ok_cl == 0 and out_ok_cl is not None, err_ok_cl

    s_minus_5m = s_10_ms - 5 * MINUTE
    rc_wrong_id, out_wrong_id, err_wrong_id = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=s_10_iso,
        end=e_11_iso,
        restart_journal=[_systemd_start_entry(NODES[0], s_minus_5m, process="p1")],
        edge_lb=[],
        other_lb=[],
        journal=j_lead_0957,
    )
    assert rc_wrong_id == 2 and out_wrong_id is None, err_wrong_id
    assert NODES[0] in err_wrong_id and "new_lead" in err_wrong_id and str(t_0957_05) in err_wrong_id

    # Restart journal start at exact S - 5m (09:55:00Z) with matching id
    # matches a leading process at S - 5m and at S - 1ms.
    rj_at_5m = [_systemd_start_entry(NODES[0], s_minus_5m, process="new_lead")]
    for lead_at in (s_minus_5m, s_10_ms - 1):
        rc_5m, out_5m, err_5m = _run_gate(
            tmp_path,
            capsys,
            weight=1,
            scope="pool",
            start=s_10_iso,
            end=e_11_iso,
            restart_journal=rj_at_5m,
            edge_lb=[],
            other_lb=[],
            journal=make_leading_journal(lead_at),
        )
        assert rc_5m == 0 and out_5m is not None, (lead_at, err_5m)

    # Matching start on the other node (even carrying the same id) does NOT
    # satisfy a leading process on NODES[1].
    j_lead_n2 = make_leading_journal(t_0957_05, node=NODES[1], proc="lead_n2")
    for wrong_node_inv in (_next_invocation_id(), _invocation_id(NODES[1], "lead_n2")):
        rc_other_node, out_other_node, err_other_node = _run_gate(
            tmp_path,
            capsys,
            weight=1,
            scope="pool",
            start=s_10_iso,
            end=e_11_iso,
            restart_journal=[
                _systemd_start_entry(NODES[0], gate.parse_utc_ms("2026-12-22T09:54:00Z"), invocation_id=wrong_node_inv)
            ],
            edge_lb=[],
            other_lb=[],
            journal=j_lead_n2,
        )
        assert rc_other_node == 2 and out_other_node is None, err_other_node
        assert NODES[1] in err_other_node and "lead_n2" in err_other_node

    # An out-of-window restart journal entry after S - 5m (09:57:00Z), even
    # carrying new_lead's id, is ignored by read_restart_journal and cannot
    # excuse the leading process at 09:57:05Z.
    rj_with_late = [
        _systemd_start_entry(NODES[0], t_0952, process="p1"),
        _systemd_start_entry(NODES[0], gate.parse_utc_ms("2026-12-22T09:57:00Z"), process="new_lead"),
    ]
    rc_late_rj, out_late_rj, err_late_rj = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=s_10_iso,
        end=e_11_iso,
        restart_journal=rj_with_late,
        edge_lb=[],
        other_lb=[],
        journal=j_lead_0957,
    )
    assert rc_late_rj == 2 and out_late_rj is None, err_late_rj
    assert NODES[0] in err_late_rj and "new_lead" in err_late_rj and str(t_0957_05) in err_late_rj

    # Reads without --start (--scope hour and --applied pool) keep the
    # leading-process exception unchanged.
    rc_hr_ok, out_hr_ok, err_hr_ok = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        scope="hour",
        start=s_10_iso,
        end=e_11_iso,
        edge_lb=[],
        other_lb=[],
        journal=j_lead_0957,
    )
    assert rc_hr_ok == 0 and out_hr_ok is not None, err_hr_ok

    # Unless another process of that node logged a line in the read before the
    # leading process started: its systemd start then lies in the read, and a
    # read without it refuses, on --scope hour too.
    t_0910 = gate.parse_utc_ms("2026-12-22T09:10:00Z")
    t_0956_55 = gate.parse_utc_ms("2026-12-22T09:56:55Z")
    j_lead_after_old = j_lead_0957 + [
        _pass_entry(NODES[0], "old_proc", t_0910, t_0956_55, added={"le_5ms": 0}),
        _settle_entry(NODES[0], "old_proc", t_0956_55, totals={"arrived": 0}),
    ]
    rc_hr_old, out_hr_old, err_hr_old = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        scope="hour",
        start=s_10_iso,
        end=e_11_iso,
        edge_lb=[],
        other_lb=[],
        journal=j_lead_after_old,
    )
    assert rc_hr_old == 2 and out_hr_old is None, err_hr_old
    assert NODES[0] in err_hr_old and "new_lead" in err_hr_old and "no matching systemd start" in err_hr_old, err_hr_old

    a_spec = "2026-12-22T10:20:00Z,2026-12-22T10:20:30Z"
    a0_ms = gate.parse_utc_ms("2026-12-22T10:20:00Z")
    a1_p_ms = gate.parse_utc_ms("2026-12-22T10:20:30Z") + 5 * MINUTE
    ap_lead_ms = a0_ms - 5 * MINUTE + 125_000
    j_ap_lead = make_leading_journal(
        ap_lead_ms, start_ms=a0_ms, end_ms=HOUR2_END_MS, narrow_start_ms=a1_p_ms, narrow_end_ms=HOUR2_END_MS
    )
    rc_ap_ok, out_ap_ok, err_ap_ok = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        applied=a_spec,
        end=HOUR2_END_ISO,
        handoff=None,
        ramp=a_spec,
        edge_lb=[],
        other_lb=[],
        journal=j_ap_lead,
    )
    assert rc_ap_ok == 0 and out_ap_ok is not None, err_ap_ok

    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    flat5 = " ".join(step5.split())
    assert (
        "A process started at or after `S - 5 minutes` whose start is not in the reads "
        "refuses a `--start` pool read; without `--restart-journal` (`--scope hour` or "
        "`--applied` pool), a leading process starting before `S` with no earlier process "
        "or systemd start on its node may have its start before `S - 5 minutes`."
    ) in flat5


def test_pool_read_refuses_restart_at_or_after_start_and_hour_keeps_gap(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """On a --scope pool read (closing reads included), any process of a node
    in --nodes whose started_ms is at or after S (A0 on an apply pool, --start
    on a restarted pool) refuses the read (exit 2), naming node, process, and
    start. --scope hour reads keep the 60-second restart gap."""
    a0_iso = "2026-12-22T10:20:00Z"
    a1_iso = "2026-12-22T10:20:30Z"
    a_spec = f"{a0_iso},{a1_iso}"
    a0_ms = gate.parse_utc_ms(a0_iso)
    a1_p_ms = gate.parse_utc_ms(a1_iso) + 5 * MINUTE
    a1_p_iso = gate.format_utc_ms(a1_p_ms)
    b0_iso = "2026-12-22T11:20:00Z"
    b1_iso = "2026-12-22T11:20:30Z"
    b_spec = f"{b0_iso},{b1_iso}"
    b0_ms = gate.parse_utc_ms(b0_iso)
    b1_p_ms = gate.parse_utc_ms(b1_iso) + 5 * MINUTE
    ramp_spec = "2026-12-22T09:20:00Z,2026-12-22T09:20:30Z"

    def make_crash_restart_journal(
        *,
        start_ms: int,
        end_ms: int,
        narrow_start_ms: int,
        narrow_end_ms: int,
        stop_at_ms: int,
        restart_at_ms: int,
        node: str = NODES[0],
        new_proc: str = "p_after_crash",
        compare_close: bool = False,
    ) -> list[dict[str, Any]]:
        other_node = NODES[1] if node == NODES[0] else NODES[0]
        steady = _steady_journal(
            500,
            500,
            start_ms=start_ms,
            end_ms=end_ms,
            narrow_start_ms=narrow_start_ms,
            narrow_end_ms=narrow_end_ms,
            compare_close=compare_close,
        )
        other_entries = [
            e for e in steady if e["labels"]["compute.googleapis.com/resource_name"] == other_node
        ]
        old_start = start_ms - 10 * MINUTE
        node_entries = [
            _pass_entry(node, "p_before_crash", old_start, start_ms - 30_000, added={"le_5ms": 50}),
            _pass_entry(node, "p_before_crash", old_start, narrow_start_ms + 30_000, added={"le_5ms": 50}),
            _pass_entry(node, "p_before_crash", old_start, stop_at_ms, added={"le_5ms": 300}, last=1),
            _settle_entry(node, "p_before_crash", start_ms - 30_000, totals={"arrived": 50, "same": 50}),
            _settle_entry(node, "p_before_crash", stop_at_ms, totals={"arrived": 300, "same": 300}, last=1),
            _systemd_start_entry(node, restart_at_ms - 1_000, process=new_proc),
            _start_pass_entry(node, new_proc, restart_at_ms),
            _pass_entry(node, new_proc, restart_at_ms, narrow_end_ms - 30_000, added={"le_5ms": 300}),
            _pass_entry(node, new_proc, restart_at_ms, end_ms + 30_000, added={"le_5ms": 300}),
            _settle_entry(node, new_proc, end_ms + 30_000, totals={"arrived": 300, "same": 300}),
        ]
        if compare_close:
            node_entries.append(
                _settle_entry(
                    node, new_proc, end_ms + 5 * MINUTE + 30_000, totals={"arrived": 300, "same": 300}
                )
            )
        return node_entries + other_entries

    # Exact review case: a failing process writes last=1 at S + 20m and systemd
    # restarts it 5 seconds later. Every pool read (applied, closing applied,
    # --start, closing --start, weight 0, positive weight, either node) refuses.
    ap_stop = a0_ms + 20 * MINUTE
    ap_restart = ap_stop + 5_000
    j_ap_crash = make_crash_restart_journal(
        start_ms=a0_ms,
        end_ms=HOUR2_END_MS,
        narrow_start_ms=a1_p_ms,
        narrow_end_ms=HOUR2_END_MS,
        stop_at_ms=ap_stop,
        restart_at_ms=ap_restart,
    )
    for w, prev_end, ho, r_val in (
        (1, None, None, a_spec),
        (50, a1_p_iso, f"50,{a_spec}", ramp_spec),
    ):
        rc_ap, out_ap, err_ap = _run_gate(
            tmp_path,
            capsys,
            weight=w,
            scope="pool",
            applied=a_spec,
            end=HOUR2_END_ISO,
            previous_end=prev_end,
            handoff=ho,
            ramp=r_val,
            edge_lb=[],
            other_lb=[],
            journal=j_ap_crash,
        )
        assert rc_ap == 2 and out_ap is None, (w, err_ap)
        assert NODES[0] in err_ap and "p_after_crash" in err_ap and str(ap_restart) in err_ap, (w, err_ap)

    j_ap_cl_crash = make_crash_restart_journal(
        start_ms=a0_ms,
        end_ms=b1_p_ms,
        narrow_start_ms=a1_p_ms,
        narrow_end_ms=b0_ms,
        stop_at_ms=ap_stop,
        restart_at_ms=ap_restart,
        node=NODES[1],
        new_proc="p_crash_n2",
        compare_close=True,
    )
    rc_ap_cl, out_ap_cl, err_ap_cl = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        configured_weight=50,
        closing=True,
        scope="pool",
        applied=a_spec,
        next_applied=b_spec,
        previous_end=a1_p_iso,
        handoff=f"5,{a_spec}",
        ramp=ramp_spec,
        edge_lb=[],
        other_lb=[],
        journal=j_ap_cl_crash,
    )
    assert rc_ap_cl == 2 and out_ap_cl is None, err_ap_cl
    assert NODES[1] in err_ap_cl and "p_crash_n2" in err_ap_cl and str(ap_restart) in err_ap_cl

    st_stop = START_MS + 20 * MINUTE
    st_restart = st_stop + 5_000
    j_st_crash = make_crash_restart_journal(
        start_ms=START_MS,
        end_ms=END_MS,
        narrow_start_ms=START_MS,
        narrow_end_ms=END_MS,
        stop_at_ms=st_stop,
        restart_at_ms=st_restart,
    )
    for w in (0, 1, 50):
        rc_st, out_st, err_st = _run_gate(
            tmp_path,
            capsys,
            weight=w,
            scope="pool",
            start=START_ISO,
            end=END_ISO,
            edge_lb=[],
            other_lb=[],
            journal=j_st_crash,
        )
        assert rc_st == 2 and out_st is None, (w, err_st)
        assert NODES[0] in err_st and "p_after_crash" in err_st and str(st_restart) in err_st, (w, err_st)

    j_st_cl_crash = make_crash_restart_journal(
        start_ms=START_MS,
        end_ms=b1_p_ms,
        narrow_start_ms=START_MS,
        narrow_end_ms=b0_ms,
        stop_at_ms=st_stop,
        restart_at_ms=st_restart,
        compare_close=True,
    )
    rc_st_cl, out_st_cl, err_st_cl = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        configured_weight=5,
        closing=True,
        scope="pool",
        start=START_ISO,
        next_applied=b_spec,
        handoff=None,
        edge_lb=[],
        other_lb=[],
        journal=j_st_cl_crash,
    )
    assert rc_st_cl == 2 and out_st_cl is None, err_st_cl
    assert NODES[0] in err_st_cl and "p_after_crash" in err_st_cl and str(st_restart) in err_st_cl

    # Exact 1 ms boundary at S = A0 on an apply pool: started_ms == A0 - 1 ms
    # is accepted; started_ms == A0 is refused naming node, process, and start.
    p2_ap = [
        e
        for e in _steady_journal(
            500, 500, start_ms=a0_ms, end_ms=HOUR2_END_MS, narrow_start_ms=a1_p_ms, narrow_end_ms=HOUR2_END_MS
        )
        if e["labels"]["compute.googleapis.com/resource_name"] == NODES[1]
    ]
    for offset_ms, want_rc in ((-1, 0), (0, 2)):
        proc_start = a0_ms + offset_ms
        j_bound = [
            _pass_entry(NODES[0], "p_prev", a0_ms - 10 * MINUTE, a0_ms - 30_000, added={"le_5ms": 50}),
            _pass_entry(NODES[0], "p_prev", a0_ms - 10 * MINUTE, a0_ms - 10_000, added={"le_5ms": 50}, last=1),
            _settle_entry(NODES[0], "p_prev", a0_ms - 30_000, totals={"arrived": 50, "same": 50}),
            _settle_entry(NODES[0], "p_prev", a0_ms - 10_000, totals={"arrived": 50, "same": 50}, last=1),
            _systemd_start_entry(NODES[0], proc_start - 1_000, process="p_edge"),
            _start_pass_entry(NODES[0], "p_edge", proc_start),
            _pass_entry(NODES[0], "p_edge", proc_start, a1_p_ms + 30_000, added={"le_5ms": 0}),
            _pass_entry(NODES[0], "p_edge", proc_start, HOUR2_END_MS - 30_000, added={"le_5ms": 500}),
            _pass_entry(NODES[0], "p_edge", proc_start, HOUR2_END_MS + 30_000, added={"le_5ms": 500}),
            _settle_entry(NODES[0], "p_edge", a1_p_ms + 30_000, totals={"arrived": 0}),
            _settle_entry(NODES[0], "p_edge", HOUR2_END_MS + 30_000, totals={"arrived": 500, "same": 500}),
            *p2_ap,
        ]
        rc_b, out_b, err_b = _run_gate(
            tmp_path,
            capsys,
            weight=1,
            scope="pool",
            applied=a_spec,
            end=HOUR2_END_ISO,
            handoff=None,
            ramp=a_spec,
            edge_lb=[],
            other_lb=[],
            journal=j_bound,
        )
        assert rc_b == want_rc, (offset_ms, err_b)
        if want_rc == 2:
            assert out_b is None and NODES[0] in err_b and "p_edge" in err_b and str(proc_start) in err_b
        else:
            assert out_b is not None

    # A restart in the post-E journal tail after the earlier process covered
    # [S, E) cleanly is accepted on both --scope pool and --scope hour.
    tail_stop = END_MS + 50_000
    tail_restart = END_MS + 60_000
    j_tail_restart = [
        *_steady_journal(500, 500, start_ms=START_MS, end_ms=END_MS),
        _pass_entry(NODES[0], "p1", START_MS - 10 * MINUTE, tail_stop, added={"le_5ms": 600}, last=1),
        _settle_entry(NODES[0], "p1", tail_stop, totals={"arrived": 600, "same": 600}, last=1),
        _systemd_start_entry(NODES[0], tail_restart - 1_000, process="p_tail"),
        _start_pass_entry(NODES[0], "p_tail", tail_restart),
    ]
    rc_tp, out_tp, err_tp = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=START_ISO,
        end=END_ISO,
        edge_lb=[],
        other_lb=[],
        journal=j_tail_restart,
    )
    assert rc_tp == 0 and out_tp is not None, err_tp

    rc_th, out_th, err_th = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        scope="hour",
        start=START_ISO,
        end=END_ISO,
        edge_lb=[],
        other_lb=[],
        journal=j_tail_restart,
    )
    assert rc_th == 0 and out_th is not None, err_th

    # --scope hour still accepts the 5-second restart and exact 60-second gap,
    # and refuses 60,001 ms.
    for gap_ms, want_rc in ((5_000, 0), (60_000, 0), (60_001, 2)):
        j_hr_gap = make_crash_restart_journal(
            start_ms=START_MS,
            end_ms=END_MS,
            narrow_start_ms=START_MS,
            narrow_end_ms=END_MS,
            stop_at_ms=st_stop,
            restart_at_ms=st_stop + gap_ms,
        )
        rc_hg, out_hg, err_hg = _run_gate(
            tmp_path,
            capsys,
            weight=0,
            scope="hour",
            start=START_ISO,
            end=END_ISO,
            edge_lb=[],
            other_lb=[],
            journal=j_hr_gap,
        )
        assert rc_hg == want_rc, (gap_ms, err_hg)
        if want_rc == 0:
            assert out_hg is not None

    # Starting the step again as a fresh --start pool at the first hour boundary
    # at least 5 minutes after the restart's systemd start line (without
    # --previous-end, with --restart-journal) reads clean.
    rc_fresh, out_fresh, err_fresh = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=HOUR2_ISO,
        end=HOUR2_END_ISO,
        previous_end=None,
        handoff=None,
        ramp=ramp_spec,
        restart_journal=[_systemd_start_entry(NODES[0], st_restart - 1_000, process="p1")],
        edge_lb=[],
        other_lb=[],
        journal=_steady_journal(500, 500, start_ms=END_MS, end_ms=HOUR2_END_MS),
    )
    assert rc_fresh == 0 and out_fresh is not None, err_fresh

    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    flat5 = " ".join(step5.split())
    assert "roll or replacement made by hand" not in flat5
    assert "Every restart within a pool, planned or not, starts the step again" in flat5
    assert "on `--scope hour`, a restart gap after a clean stop (`last=1`) may be at most 60 seconds" in flat5


def test_unlisted_node_systemd_start_refused_in_journal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every journal line of a node not in --nodes, including a valid systemd
    Started fastpath.service line, is refused on every scope and mode; round
    21's check for listed nodes in S - 5 minutes < T < S on --start pools stays."""
    import inspect

    assert "allow_unlisted_systemd_start" not in inspect.signature(gate._parse_journal_envelope).parameters
    assert "allow_unlisted_systemd_start" not in inspect.signature(gate.read_journal).parameters

    t_0957 = START_MS - 3 * MINUTE
    t_1015 = START_MS + 15 * MINUTE
    rj_0954 = [_systemd_start_entry(NODES[0], START_MS - 6 * MINUTE, process="p1")]
    clean_j = _steady_journal(500, 500, start_ms=START_MS, end_ms=END_MS)

    for unlisted_at in (t_0957, t_1015):
        bad_j = [*clean_j, _systemd_start_entry("tr-fastpath-99", unlisted_at)]
        rc_p, out_p, err_p = _run_gate(
            tmp_path,
            capsys,
            weight=1,
            scope="pool",
            start=START_ISO,
            end=END_ISO,
            restart_journal=rj_0954,
            edge_lb=[],
            other_lb=[],
            journal=bad_j,
        )
        assert rc_p == 2 and out_p is None and "tr-fastpath-99" in err_p and "--nodes" in err_p, (unlisted_at, err_p)

        for w in (0, 50):
            rc_h, out_h, err_h = _run_gate(
                tmp_path,
                capsys,
                weight=w,
                scope="hour",
                start=START_ISO,
                end=END_ISO,
                edge_lb=[],
                other_lb=[],
                journal=bad_j,
            )
            assert rc_h == 2 and out_h is None and "tr-fastpath-99" in err_h and "--nodes" in err_h, (w, err_h)

    b_spec = "2026-12-22T11:20:00Z,2026-12-22T11:20:30Z"
    b0_ms = gate.parse_utc_ms("2026-12-22T11:20:00Z")
    b1_p_ms = gate.parse_utc_ms("2026-12-22T11:20:30Z") + 5 * MINUTE
    a_spec = "2026-12-22T10:20:00Z,2026-12-22T10:20:30Z"
    a0_ms = gate.parse_utc_ms("2026-12-22T10:20:00Z")
    a1_p_ms = gate.parse_utc_ms("2026-12-22T10:20:30Z") + 5 * MINUTE
    close_j = _steady_journal(
        50, 50, start_ms=a0_ms, end_ms=b1_p_ms, narrow_start_ms=a1_p_ms, narrow_end_ms=b0_ms, compare_close=True
    )
    rc_ap_cl, out_ap_cl, err_ap_cl = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        configured_weight=5,
        closing=True,
        scope="pool",
        applied=a_spec,
        next_applied=b_spec,
        handoff=None,
        ramp=a_spec,
        edge_lb=[],
        other_lb=[],
        journal=[*close_j, _systemd_start_entry("tr-fastpath-99", a0_ms + 5 * MINUTE)],
    )
    assert rc_ap_cl == 2 and out_ap_cl is None and "tr-fastpath-99" in err_ap_cl and "--nodes" in err_ap_cl

    # Round 21 check on listed node in (S - 5m, S) still refuses.
    listed_late_j = [
        _systemd_start_entry(NODES[0], t_0957, process="new_p"),
        _start_pass_entry(NODES[0], "new_p", t_0957 + 1_000),
        _pass_entry(NODES[0], "new_p", t_0957 + 1_000, START_MS - 5_000, added={"le_5ms": 0}),
        _pass_entry(NODES[0], "new_p", t_0957 + 1_000, START_MS + 30_000, added={"le_5ms": 0}),
        _pass_entry(NODES[0], "new_p", t_0957 + 1_000, END_MS - 30_000, added={"le_5ms": 500}),
        _pass_entry(NODES[0], "new_p", t_0957 + 1_000, END_MS + 30_000, added={"le_5ms": 500}),
        _settle_entry(NODES[0], "new_p", START_MS - 5_000, totals={"arrived": 0}),
        _settle_entry(NODES[0], "new_p", END_MS + 30_000, totals={"arrived": 500, "same": 500}),
        *clean_j[8:],
    ]
    rc_r21, out_r21, err_r21 = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=START_ISO,
        end=END_ISO,
        restart_journal=rj_0954,
        edge_lb=[],
        other_lb=[],
        journal=listed_late_j,
    )
    assert rc_r21 == 2 and out_r21 is None
    assert NODES[0] in err_r21 and "2026-12-22T09:57:00Z" in err_r21

    # Unlisted node with entries strictly before S - 5m is ignored regardless
    # of its line text; an entry at exact S - 5m refuses.
    unlisted_pre = {
        "insertId": _next_id("unlisted-pre"),
        "timestamp": "2026-12-22T09:54:59.999999999Z",
        "labels": {"compute.googleapis.com/resource_name": "tr-fastpath-99"},
        "jsonPayload": {"MESSAGE": "not even a valid line"},
    }
    rc_up, out_up, err_up = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=START_ISO,
        end=END_ISO,
        restart_journal=rj_0954,
        edge_lb=[],
        other_lb=[],
        journal=[*clean_j, unlisted_pre],
    )
    assert rc_up == 0 and out_up is not None, err_up

    unlisted_at_entry = {**unlisted_pre, "insertId": _next_id("unlisted-at"), "timestamp": "2026-12-22T09:55:00Z"}
    rc_ua, out_ua, err_ua = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=START_ISO,
        end=END_ISO,
        restart_journal=rj_0954,
        edge_lb=[],
        other_lb=[],
        journal=[*clean_j, unlisted_at_entry],
    )
    assert rc_ua == 2 and out_ua is None and "tr-fastpath-99" in err_ua and "--nodes" in err_ua

    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    flat5 = " ".join(step5.split())
    assert "starts on nodes not in `--nodes` are ignored" not in flat5
    assert (
        "On any read, a node not in `--nodes` whose last line is before `S - 5 minutes` "
        "does not refuse the read, while one with a line at or after `S - 5 minutes` refuses it."
    ) in flat5


def test_closing_read_tail_restart_accepted_and_in_span_restart_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """On --scope pool reads (closing reads included), a listed node's process
    refuses the read only when its started_ms is in [S, end), where end is
    B1 + 5 minutes on a closing read and E otherwise. A clean restart at
    11:26:30 after weight 5 applied at 11:20:30 (closing end 11:25:30) is
    accepted, while the same restart at 11:24:00 is refused, and a coverage gap
    ending before the read's end still refuses the read."""
    a0_iso = "2026-12-22T10:20:00Z"
    a1_iso = "2026-12-22T10:20:30Z"
    a_spec = f"{a0_iso},{a1_iso}"
    a0_ms = gate.parse_utc_ms(a0_iso)
    a1_p_ms = gate.parse_utc_ms(a1_iso) + 5 * MINUTE
    b0_iso = "2026-12-22T11:20:00Z"
    b1_iso = "2026-12-22T11:20:30Z"
    b_spec = f"{b0_iso},{b1_iso}"
    b0_ms = gate.parse_utc_ms(b0_iso)
    b1_p_ms = gate.parse_utc_ms(b1_iso) + 5 * MINUTE
    b1_p_iso = gate.format_utc_ms(b1_p_ms)
    assert b1_p_iso == "2026-12-22T11:25:30Z"

    p2_close = [
        e
        for e in _steady_journal(
            50, 50, start_ms=a0_ms, end_ms=b1_p_ms, narrow_start_ms=a1_p_ms, narrow_end_ms=b0_ms, compare_close=True
        )
        if e["labels"]["compute.googleapis.com/resource_name"] == NODES[1]
    ]

    def make_closing_journal_with_restart(
        stop_at_ms: int,
        restart_at_ms: int,
        *,
        new_proc: str,
        include_tail_settle: bool = True,
        sys_at_ms: int | None = None,
    ) -> list[dict[str, Any]]:
        old_start = a0_ms - 10 * MINUTE
        if sys_at_ms is None:
            sys_at_ms = max(stop_at_ms, restart_at_ms - 1_000)
        entries: list[dict[str, Any]] = [
            _pass_entry(NODES[0], "p1", old_start, a0_ms - 30_000, added={"le_5ms": 50}),
            _pass_entry(NODES[0], "p1", old_start, a1_p_ms + 30_000, added={"le_5ms": 50}),
            _pass_entry(NODES[0], "p1", old_start, b0_ms - 30_000, added={"le_5ms": 100}),
            _settle_entry(NODES[0], "p1", a0_ms - 30_000, totals={"arrived": 50, "same": 50}),
        ]
        if stop_at_ms >= b1_p_ms + 2 * MINUTE:
            entries.append(_pass_entry(NODES[0], "p1", old_start, b1_p_ms + 30_000, added={"le_5ms": 100}))
            entries.append(_settle_entry(NODES[0], "p1", b1_p_ms + 30_000, totals={"arrived": 100, "same": 100}))
        entries.extend([
            _pass_entry(NODES[0], "p1", old_start, stop_at_ms, added={"le_5ms": 100}, last=1),
            _settle_entry(NODES[0], "p1", stop_at_ms, totals={"arrived": 100, "same": 100}, last=1),
            _systemd_start_entry(NODES[0], sys_at_ms, process=new_proc),
            _start_pass_entry(NODES[0], new_proc, restart_at_ms),
        ])
        if restart_at_ms < b1_p_ms:
            entries.extend([
                _pass_entry(NODES[0], new_proc, restart_at_ms, b1_p_ms + 30_000, added={"le_5ms": 20}),
                _settle_entry(
                    NODES[0],
                    new_proc,
                    b1_p_ms + 5 * MINUTE + 30_000,
                    started_ms=restart_at_ms,
                    totals={"arrived": 20, "same": 20},
                ),
            ])
        elif include_tail_settle:
            entries.append(
                _settle_entry(
                    NODES[0],
                    new_proc,
                    restart_at_ms + MINUTE,
                    started_ms=restart_at_ms,
                    totals={"arrived": 10, "same": 10},
                )
            )
        return entries + p2_close

    # Exact review case: clean restart at 11:26:30 after weight 5's apply ended
    # at 11:20:30 (closing end 11:25:30). Old process covered the whole span
    # through 11:26:20, so weight 1's closing read is accepted.
    t_1126_20 = gate.parse_utc_ms("2026-12-22T11:26:20Z")
    t_1126_30 = gate.parse_utc_ms("2026-12-22T11:26:30Z")
    for with_tail_settle in (False, True):
        j_tail_ok = make_closing_journal_with_restart(
            t_1126_20, t_1126_30, new_proc="p_1126", include_tail_settle=with_tail_settle
        )
        rc_ok, out_ok, err_ok = _run_gate(
            tmp_path,
            capsys,
            weight=1,
            configured_weight=5,
            closing=True,
            scope="pool",
            applied=a_spec,
            next_applied=b_spec,
            handoff=None,
            ramp=a_spec,
            edge_lb=[],
            other_lb=[],
            journal=j_tail_ok,
        )
        assert rc_ok == 0 and out_ok is not None, (with_tail_settle, err_ok)
        assert out_ok["end"] == b1_p_iso
        assert out_ok["next_weight"] == 5
        assert out_ok["totals"]["processes"] == 2
        assert out_ok["totals"]["narrow_passes"] == 100

    # Same clean restart at 11:24:00 (inside [10:20:00Z, 11:25:30Z)) is refused.
    t_1123_50 = gate.parse_utc_ms("2026-12-22T11:23:50Z")
    t_1124_00 = gate.parse_utc_ms("2026-12-22T11:24:00Z")
    j_in_span = make_closing_journal_with_restart(t_1123_50, t_1124_00, new_proc="p_1124")
    rc_ref, out_ref, err_ref = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        configured_weight=5,
        closing=True,
        scope="pool",
        applied=a_spec,
        next_applied=b_spec,
        handoff=None,
        ramp=a_spec,
        edge_lb=[],
        other_lb=[],
        journal=j_in_span,
    )
    assert rc_ref == 2 and out_ref is None, err_ref
    assert NODES[0] in err_ref and "p_1124" in err_ref and str(t_1124_00) in err_ref

    # Exact 1 ms boundaries at closing end 11:25:30.000Z:
    # - stop at 11:25:30.000Z, restart at 11:25:30.000Z -> accepted.
    # - restart at 11:25:29.999Z -> refused by the in-span restart check.
    # - stop at 11:25:29.999Z, restart at 11:25:30.000Z -> refused for coverage gap.
    rc_exact_end, out_exact_end, err_exact_end = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        configured_weight=5,
        closing=True,
        scope="pool",
        applied=a_spec,
        next_applied=b_spec,
        handoff=None,
        ramp=a_spec,
        edge_lb=[],
        other_lb=[],
        journal=make_closing_journal_with_restart(b1_p_ms, b1_p_ms, new_proc="p_at_end"),
    )
    assert rc_exact_end == 0 and out_exact_end is not None, err_exact_end

    rc_before_end, out_before_end, err_before_end = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        configured_weight=5,
        closing=True,
        scope="pool",
        applied=a_spec,
        next_applied=b_spec,
        handoff=None,
        ramp=a_spec,
        edge_lb=[],
        other_lb=[],
        journal=make_closing_journal_with_restart(b1_p_ms - 10, b1_p_ms - 1, new_proc="p_before_end"),
    )
    assert rc_before_end == 2 and out_before_end is None, err_before_end
    assert NODES[0] in err_before_end and "p_before_end" in err_before_end and str(b1_p_ms - 1) in err_before_end

    rc_gap, out_gap, err_gap = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        configured_weight=5,
        closing=True,
        scope="pool",
        applied=a_spec,
        next_applied=b_spec,
        handoff=None,
        ramp=a_spec,
        edge_lb=[],
        other_lb=[],
        journal=make_closing_journal_with_restart(b1_p_ms - 1, b1_p_ms, new_proc="p_after_gap", sys_at_ms=b1_p_ms),
    )
    assert rc_gap == 2 and out_gap is None, err_gap
    assert "coverage gap" in err_gap and str(b1_p_ms - 1) in err_gap and str(b1_p_ms) in err_gap

    # Runbook pins the way back when a restart within a closing read's span refuses it.
    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    flat5 = " ".join(step5.split())
    assert (
        "When a restart within a closing read's span refuses it, take the way back (step 6) "
        "and ramp again from weight `1`, since without that closing read's handoff no later "
        "weight can be read."
    ) in flat5


def test_pre_bound_restart_recovered_by_second_restart_at_or_after_bound(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """If weight 1 applies at 11:20:30 and a node restarts at 11:22:00 (before
    R1 + 5 minutes = 11:25:30), the apply pool refuses the new process and the
    --start 12:00 pool refuses the 11:22 restart; restarting that node once
    more at 11:40:00 (at or after the bound) makes --start 12:00 pass once the
    11:40 restart is in --restart-journal and --journal."""
    r0_iso = "2026-12-22T11:20:00Z"
    r1_iso = "2026-12-22T11:20:30Z"
    r_spec = f"{r0_iso},{r1_iso}"
    r0_ms = gate.parse_utc_ms(r0_iso)
    r1_p_ms = gate.parse_utc_ms(r1_iso) + 5 * MINUTE
    s_12_iso = "2026-12-22T12:00:00Z"
    e_13_iso = "2026-12-22T13:00:00Z"
    s_12_ms = gate.parse_utc_ms(s_12_iso)
    e_13_ms = gate.parse_utc_ms(e_13_iso)
    t_1122 = gate.parse_utc_ms("2026-12-22T11:22:00Z")
    t_1140 = gate.parse_utc_ms("2026-12-22T11:40:00Z")

    def make_pool_journal_with_proc(proc: str, proc_started_ms: int) -> list[dict[str, Any]]:
        p2 = [
            e
            for e in _steady_journal(500, 500, start_ms=s_12_ms, end_ms=e_13_ms)
            if e["labels"]["compute.googleapis.com/resource_name"] == NODES[1]
        ]
        return [
            _pass_entry(NODES[0], proc, proc_started_ms, s_12_ms - 30_000, added={"le_5ms": 50}),
            _pass_entry(NODES[0], proc, proc_started_ms, s_12_ms + 30_000, added={"le_5ms": 50}),
            _pass_entry(NODES[0], proc, proc_started_ms, e_13_ms - 30_000, added={"le_5ms": 550}),
            _pass_entry(NODES[0], proc, proc_started_ms, e_13_ms + 30_000, added={"le_5ms": 550}),
            _settle_entry(NODES[0], proc, s_12_ms - 30_000, started_ms=proc_started_ms, totals={"arrived": 50, "same": 50}),
            _settle_entry(NODES[0], proc, e_13_ms + 30_000, started_ms=proc_started_ms, totals={"arrived": 550, "same": 550}),
            *p2,
        ]

    # The apply pool refuses the 11:22 restart inside [11:20:00Z, 13:00:00Z).
    p2_ap = [
        e
        for e in _steady_journal(
            500, 500, start_ms=r0_ms, end_ms=e_13_ms, narrow_start_ms=r1_p_ms, narrow_end_ms=e_13_ms
        )
        if e["labels"]["compute.googleapis.com/resource_name"] == NODES[1]
    ]
    j_ap_1122 = [
        _pass_entry(NODES[0], "p_old", r0_ms - 10 * MINUTE, r0_ms - 30_000, added={"le_5ms": 50}),
        _pass_entry(NODES[0], "p_old", r0_ms - 10 * MINUTE, t_1122 - 5_000, added={"le_5ms": 50}, last=1),
        _settle_entry(NODES[0], "p_old", r0_ms - 30_000, totals={"arrived": 50, "same": 50}),
        _settle_entry(NODES[0], "p_old", t_1122 - 5_000, totals={"arrived": 50, "same": 50}, last=1),
        _systemd_start_entry(NODES[0], t_1122 - 1_000),
        _start_pass_entry(NODES[0], "p_1122", t_1122),
        _pass_entry(NODES[0], "p_1122", t_1122, r1_p_ms + 30_000, added={"le_5ms": 0}),
        _pass_entry(NODES[0], "p_1122", t_1122, e_13_ms - 30_000, added={"le_5ms": 500}),
        _pass_entry(NODES[0], "p_1122", t_1122, e_13_ms + 30_000, added={"le_5ms": 500}),
        _settle_entry(NODES[0], "p_1122", r1_p_ms + 30_000, totals={"arrived": 0}),
        _settle_entry(NODES[0], "p_1122", e_13_ms + 30_000, totals={"arrived": 500, "same": 500}),
        *p2_ap,
    ]
    rc_ap, out_ap, err_ap = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        applied=r_spec,
        end=e_13_iso,
        handoff=None,
        ramp=r_spec,
        edge_lb=[],
        other_lb=[],
        journal=j_ap_1122,
    )
    assert rc_ap == 2 and out_ap is None and "p_1122" in err_ap

    # With only the 11:22 restart, --start 12:00 is refused (before 11:25:30).
    rj_1122_only = [_systemd_start_entry(NODES[0], t_1122, process="p_1122")]
    j_1122 = make_pool_journal_with_proc("p_1122", t_1122 + 1_000)
    rc_before, out_before, err_before = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=s_12_iso,
        end=e_13_iso,
        handoff=None,
        ramp=r_spec,
        restart_journal=rj_1122_only,
        edge_lb=[],
        other_lb=[],
        journal=j_1122,
    )
    assert rc_before == 2 and out_before is None
    assert "earlier than --ramp apply end plus 5 minutes" in err_before and "11:25:30Z" in err_before

    # Once a second restart of that node at 11:40 is in --restart-journal
    # (alongside the 11:22 line) and the 11:40 process is in --journal, --start
    # 12:00 is accepted.
    rj_with_1140 = [
        _systemd_start_entry(NODES[0], t_1122, process="p_1122"),
        _systemd_start_entry(NODES[0], t_1140, process="p_1140"),
    ]
    j_1140 = make_pool_journal_with_proc("p_1140", t_1140 + 1_000)
    rc_after, out_after, err_after = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=s_12_iso,
        end=e_13_iso,
        handoff=None,
        ramp=r_spec,
        restart_journal=rj_with_1140,
        edge_lb=[],
        other_lb=[],
        journal=j_1140,
    )
    assert rc_after == 0 and out_after is not None, err_after
    assert out_after["gates"]["count"]["state"] == "met"
    assert out_after["gates"]["added"]["state"] == "met"

    # Same recovery at weight 5 against the handoff bound B1 + 5 minutes = 11:25:30.
    earlier_ramp = "2026-12-22T09:20:00Z,2026-12-22T09:20:30Z"
    w5_handoff = f"5,{r_spec}"
    rc_w5_ref, out_w5_ref, err_w5_ref = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        scope="pool",
        start=s_12_iso,
        end=e_13_iso,
        handoff=w5_handoff,
        ramp=earlier_ramp,
        restart_journal=rj_1122_only,
        edge_lb=[],
        other_lb=[],
        journal=j_1122,
    )
    assert rc_w5_ref == 2 and out_w5_ref is None
    assert "earlier than handoff apply end plus 5 minutes" in err_w5_ref

    rc_w5_ok, out_w5_ok, err_w5_ok = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        scope="pool",
        start=s_12_iso,
        end=e_13_iso,
        handoff=w5_handoff,
        ramp=earlier_ramp,
        restart_journal=rj_with_1140,
        edge_lb=[],
        other_lb=[],
        journal=j_1140,
    )
    assert rc_w5_ok == 0 and out_w5_ok is not None, err_w5_ok

    # Runbook pins the second-restart recovery rule.
    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    flat5 = " ".join(step5.split())
    assert (
        "When a restart falls before the bound a `--start` pool requires (`R1 + 5 minutes` at "
        "weight `1`; the handoff's `B1 + 5 minutes` at weights `5`, `50`, and `100`), restart "
        "that node once more by \"Taking a pinned release\"'s leave and restart (the other node "
        "serving, the balancer saying `HEALTHY` of it before and after) at or after the bound, "
        "then read the fresh `--start` pool at the first hour boundary at least five minutes "
        "after that start, as for any prescribed restart."
    ) in flat5


def test_start_pool_release_flag_and_old_binary_boot_refusal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every --start pool read (closing reads included) requires a 40-hex
    --release COMMIT, and refuses --release elsewhere. Only systemd start lines
    naming that exact release count as qualifying starts in --restart-journal
    or as matches for a leading process, while non-matching starts still count
    for every other check such as S - 5 minutes < T < S."""
    clean_j = _steady_journal(500, 500, start_ms=START_MS, end_ms=END_MS)
    b_spec = "2026-12-22T11:20:00Z,2026-12-22T11:20:30Z"
    b0_ms = gate.parse_utc_ms("2026-12-22T11:20:00Z")
    b1_p_ms = gate.parse_utc_ms("2026-12-22T11:20:30Z") + 5 * MINUTE
    close_j = _steady_journal(
        500, 500, start_ms=START_MS, end_ms=b1_p_ms, narrow_start_ms=START_MS, narrow_end_ms=b0_ms, compare_close=True
    )

    # Required on every --start pool read (weights 0, 1, 50, non-closing and closing).
    for w in (0, 1, 50):
        rc_m, out_m, err_m = _run_gate(
            tmp_path,
            capsys,
            weight=w,
            scope="pool",
            start=START_ISO,
            end=END_ISO,
            release=None,
            edge_lb=[],
            other_lb=[],
            journal=_steady_journal(0, 0) if w == 0 else clean_j,
        )
        assert rc_m == 2 and out_m is None and "--release" in err_m, (w, err_m)

    rc_cm, out_cm, err_cm = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        configured_weight=5,
        closing=True,
        scope="pool",
        start=START_ISO,
        next_applied=b_spec,
        handoff=None,
        release=None,
        edge_lb=[],
        other_lb=[],
        journal=close_j,
    )
    assert rc_cm == 2 and out_cm is None and "--release" in err_cm

    # Refused on --scope hour and on --applied pool reads (closing or not).
    for w in (0, 50):
        rc_hr, out_hr, err_hr = _run_gate(
            tmp_path,
            capsys,
            weight=w,
            scope="hour",
            start=START_ISO,
            end=END_ISO,
            release=TEST_RELEASE,
            edge_lb=[],
            other_lb=[],
            journal=_steady_journal(0, 0) if w == 0 else clean_j,
        )
        assert rc_hr == 2 and out_hr is None and "--release" in err_hr, (w, err_hr)

    a_spec = "2026-12-22T10:20:00Z,2026-12-22T10:20:30Z"
    a0_ms = gate.parse_utc_ms("2026-12-22T10:20:00Z")
    a1_p_ms = gate.parse_utc_ms("2026-12-22T10:20:30Z") + 5 * MINUTE
    rc_ap, out_ap, err_ap = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        applied=a_spec,
        end=HOUR2_END_ISO,
        handoff=None,
        ramp=a_spec,
        release=TEST_RELEASE,
        edge_lb=[],
        other_lb=[],
        journal=_steady_journal(
            500, 500, start_ms=a0_ms, end_ms=HOUR2_END_MS, narrow_start_ms=a1_p_ms, narrow_end_ms=HOUR2_END_MS
        ),
    )
    assert rc_ap == 2 and out_ap is None and "--release" in err_ap

    rc_ap_cl, out_ap_cl, err_ap_cl = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        configured_weight=5,
        closing=True,
        scope="pool",
        applied=a_spec,
        next_applied=b_spec,
        handoff=None,
        ramp=a_spec,
        release=TEST_RELEASE,
        edge_lb=[],
        other_lb=[],
        journal=_steady_journal(
            500, 500, start_ms=a0_ms, end_ms=b1_p_ms, narrow_start_ms=a1_p_ms, narrow_end_ms=b0_ms, compare_close=True
        ),
    )
    assert rc_ap_cl == 2 and out_ap_cl is None and "--release" in err_ap_cl

    # Malformed --release exits 2.
    for bad_rel in (
        "",
        "abc123",
        "a" * 39,
        "a" * 41,
        "A" * 40,
        "g" + "a" * 39,
        f" {TEST_RELEASE}",
        f"{TEST_RELEASE} ",
    ):
        rc_bad, out_bad, err_bad = _run_gate(
            tmp_path,
            capsys,
            weight=1,
            scope="pool",
            start=START_ISO,
            end=END_ISO,
            release=bad_rel,
            restart_journal=[_systemd_start_entry(NODES[0], START_MS - 10 * MINUTE, release=bad_rel)],
            edge_lb=[],
            other_lb=[],
            journal=clean_j,
        )
        assert rc_bad == 2 and out_bad is None and "40-character lowercase hex" in err_bad, (bad_rel, err_bad)

    # Exact review case: old binary booted at 09:54 naming OLD_RELEASE, new
    # process starts at 09:57:05 with its own 09:57 systemd line missing.
    t_0940 = gate.parse_utc_ms("2026-12-22T09:40:00Z")
    t_0954 = gate.parse_utc_ms("2026-12-22T09:54:00Z")
    t_0955 = gate.parse_utc_ms("2026-12-22T09:55:00Z")
    t_0957 = gate.parse_utc_ms("2026-12-22T09:57:00Z")
    t_0957_05 = gate.parse_utc_ms("2026-12-22T09:57:05Z")

    def make_0957_leading_journal(
        *,
        end_ms: int = END_MS,
        narrow_end_ms: int | None = None,
        compare_close: bool = False,
        extra_n0: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        n_end = end_ms if narrow_end_ms is None else narrow_end_ms
        p2 = [
            e
            for e in _steady_journal(
                500,
                500,
                start_ms=START_MS,
                end_ms=end_ms,
                narrow_start_ms=START_MS,
                narrow_end_ms=n_end,
                compare_close=compare_close,
            )
            if e["labels"]["compute.googleapis.com/resource_name"] == NODES[1]
        ]
        n0: list[dict[str, Any]] = [
            *(extra_n0 or ()),
            _start_pass_entry(NODES[0], "new_bin", t_0957_05),
            _pass_entry(NODES[0], "new_bin", t_0957_05, START_MS - 5_000, added={"le_5ms": 0}),
            _pass_entry(NODES[0], "new_bin", t_0957_05, START_MS + 30_000, added={"le_5ms": 0}),
            _pass_entry(NODES[0], "new_bin", t_0957_05, n_end - 30_000, added={"le_5ms": 500}),
            _pass_entry(NODES[0], "new_bin", t_0957_05, end_ms + 30_000, added={"le_5ms": 500}),
            _settle_entry(NODES[0], "new_bin", START_MS - 5_000, totals={"arrived": 0}),
            _settle_entry(NODES[0], "new_bin", end_ms + 30_000, totals={"arrived": 500, "same": 500}),
        ]
        if compare_close:
            n0.append(
                _settle_entry(
                    NODES[0], "new_bin", end_ms + 5 * MINUTE + 30_000, totals={"arrived": 500, "same": 500}
                )
            )
        return n0 + p2

    j_0957 = make_0957_leading_journal()

    # Refused when --restart-journal has only the 09:54 old-binary boot, and
    # ALSO refused when another node already has a qualifying start naming
    # TEST_RELEASE and new_bin's own start line names OLD_RELEASE or no release.
    for lbl, rj_entries in (
        ("only_old_boot", [_systemd_start_entry(NODES[0], t_0954, release=OLD_RELEASE, process="new_bin")]),
        ("only_bare_start", [_systemd_start_entry(NODES[0], t_0954, message="Started fastpath.service.", process="new_bin")]),
        (
            "peer_qualified_plus_old_boot",
            [
                _systemd_start_entry(NODES[1], t_0940, release=TEST_RELEASE),
                _systemd_start_entry(NODES[0], t_0954, release=OLD_RELEASE, process="new_bin"),
            ],
        ),
        (
            "peer_qualified_plus_bare_start",
            [
                _systemd_start_entry(NODES[1], t_0940, release=TEST_RELEASE),
                _systemd_start_entry(NODES[0], t_0954, message="Started fastpath.service.", process="new_bin"),
            ],
        ),
    ):
        rc_r, out_r, err_r = _run_gate(
            tmp_path,
            capsys,
            weight=1,
            scope="pool",
            start=START_ISO,
            end=END_ISO,
            release=TEST_RELEASE,
            restart_journal=rj_entries,
            edge_lb=[],
            other_lb=[],
            journal=j_0957,
        )
        assert rc_r == 2 and out_r is None and "--release" in err_r, (lbl, err_r)
        if "peer_qualified" in lbl:
            assert NODES[0] in err_r and "new_bin" in err_r and str(t_0957_05) in err_r, (lbl, err_r)

    # Same refusal on a closing --start 10:00 pool read.
    j_0957_close = make_0957_leading_journal(end_ms=b1_p_ms, narrow_end_ms=b0_ms, compare_close=True)
    rc_rcl, out_rcl, err_rcl = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        configured_weight=5,
        closing=True,
        scope="pool",
        start=START_ISO,
        next_applied=b_spec,
        handoff=None,
        release=TEST_RELEASE,
        restart_journal=[
            _systemd_start_entry(NODES[1], t_0940, release=TEST_RELEASE),
            _systemd_start_entry(NODES[0], t_0954, release=OLD_RELEASE, process="new_bin"),
        ],
        edge_lb=[],
        other_lb=[],
        journal=j_0957_close,
    )
    assert rc_rcl == 2 and out_rcl is None and "new_bin" in err_rcl and "--release" in err_rcl

    # Even a systemd start at exact S - 5m (09:55:00Z) in --journal naming
    # OLD_RELEASE cannot satisfy --release for new_bin; naming TEST_RELEASE at
    # 09:54:00Z with new_bin's id matches it.
    rc_55_old, out_55_old, err_55_old = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=START_ISO,
        end=END_ISO,
        release=TEST_RELEASE,
        restart_journal=[
            _systemd_start_entry(NODES[1], t_0940, release=TEST_RELEASE),
            _systemd_start_entry(NODES[0], t_0955, release=OLD_RELEASE, process="new_bin"),
        ],
        edge_lb=[],
        other_lb=[],
        journal=make_0957_leading_journal(
            extra_n0=[_systemd_start_entry(NODES[0], t_0955, release=OLD_RELEASE, process="new_bin")]
        ),
    )
    assert rc_55_old == 2 and out_55_old is None and "new_bin" in err_55_old and "--release" in err_55_old

    rc_54_new, out_54_new, err_54_new = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=START_ISO,
        end=END_ISO,
        release=TEST_RELEASE,
        restart_journal=[_systemd_start_entry(NODES[0], t_0954, release=TEST_RELEASE, process="new_bin")],
        edge_lb=[],
        other_lb=[],
        journal=j_0957,
    )
    assert rc_54_new == 0 and out_54_new is not None and out_54_new["release"] == TEST_RELEASE, err_54_new

    # The release a process ran is the one its own start line names: when
    # new_bin's own start line at 09:54:30 names OLD_RELEASE, an earlier start
    # naming TEST_RELEASE does not excuse it; when new_bin's own start line at
    # 09:53:30 names TEST_RELEASE, an unrelated OLD_RELEASE start at 09:54:30
    # does not taint it.
    t_0953_30 = gate.parse_utc_ms("2026-12-22T09:53:30Z")
    t_0954_30 = gate.parse_utc_ms("2026-12-22T09:54:30Z")
    rc_lo, out_lo, err_lo = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=START_ISO,
        end=END_ISO,
        release=TEST_RELEASE,
        restart_journal=[
            _systemd_start_entry(NODES[0], t_0953_30, release=TEST_RELEASE),
            _systemd_start_entry(NODES[0], t_0954_30, release=OLD_RELEASE, process="new_bin"),
        ],
        edge_lb=[],
        other_lb=[],
        journal=j_0957,
    )
    assert rc_lo == 2 and out_lo is None and "new_bin" in err_lo and "--release" in err_lo, err_lo

    rc_own_ok, out_own_ok, err_own_ok = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=START_ISO,
        end=END_ISO,
        release=TEST_RELEASE,
        restart_journal=[
            _systemd_start_entry(NODES[0], t_0953_30, release=TEST_RELEASE, process="new_bin"),
            _systemd_start_entry(NODES[0], t_0954_30, release=OLD_RELEASE),
        ],
        edge_lb=[],
        other_lb=[],
        journal=j_0957,
    )
    assert rc_own_ok == 0 and out_own_ok is not None, err_own_ok

    # Once the 09:57 line naming TEST_RELEASE is present:
    # - --start 10:00 is still refused (09:55 < 09:57 < 10:00),
    # - the prescribed --start 11:00 pool read (with the 09:57 line naming
    #   TEST_RELEASE in --restart-journal and new_bin steady through [11:00, 12:00))
    #   is accepted.
    rc_10_with_957, out_10_with_957, err_10_with_957 = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=START_ISO,
        end=END_ISO,
        release=TEST_RELEASE,
        restart_journal=[
            _systemd_start_entry(NODES[1], t_0940, release=TEST_RELEASE),
            _systemd_start_entry(NODES[0], t_0954, release=OLD_RELEASE),
        ],
        edge_lb=[],
        other_lb=[],
        journal=make_0957_leading_journal(
            extra_n0=[_systemd_start_entry(NODES[0], t_0957, release=TEST_RELEASE, process="new_bin")]
        ),
    )
    assert rc_10_with_957 == 2 and out_10_with_957 is None and "2026-12-22T09:57:00Z" in err_10_with_957

    p2_h11 = [
        e
        for e in _steady_journal(500, 500, start_ms=END_MS, end_ms=HOUR2_END_MS)
        if e["labels"]["compute.googleapis.com/resource_name"] == NODES[1]
    ]
    j_h11 = [
        _pass_entry(NODES[0], "new_bin", t_0957_05, END_MS - 30_000, added={"le_5ms": 500}),
        _pass_entry(NODES[0], "new_bin", t_0957_05, END_MS + 30_000, added={"le_5ms": 500}),
        _pass_entry(NODES[0], "new_bin", t_0957_05, HOUR2_END_MS - 30_000, added={"le_5ms": 1000}),
        _pass_entry(NODES[0], "new_bin", t_0957_05, HOUR2_END_MS + 30_000, added={"le_5ms": 1000}),
        _settle_entry(NODES[0], "new_bin", END_MS - 30_000, totals={"arrived": 500, "same": 500}),
        _settle_entry(NODES[0], "new_bin", HOUR2_END_MS + 30_000, totals={"arrived": 1000, "same": 1000}),
        *p2_h11,
    ]
    rc_11_ok, out_11_ok, err_11_ok = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=HOUR2_ISO,
        end=HOUR2_END_ISO,
        release=TEST_RELEASE,
        restart_journal=[
            _systemd_start_entry(NODES[0], t_0954, release=OLD_RELEASE),
            _systemd_start_entry(NODES[0], t_0957, release=TEST_RELEASE, process="new_bin"),
        ],
        edge_lb=[],
        other_lb=[],
        journal=j_h11,
    )
    assert rc_11_ok == 0 and out_11_ok is not None and out_11_ok["release"] == TEST_RELEASE, err_11_ok

    # A start naming OLD_RELEASE or no release still counts for every other
    # check, including round 21's S - 5 minutes < T < S check.
    for other_entry in (
        _systemd_start_entry(NODES[0], t_0957, release=OLD_RELEASE),
        _systemd_start_entry(NODES[0], t_0957, message="Started fastpath.service."),
    ):
        rc_r21, out_r21, err_r21 = _run_gate(
            tmp_path,
            capsys,
            weight=1,
            scope="pool",
            start=START_ISO,
            end=END_ISO,
            release=TEST_RELEASE,
            restart_journal=[_systemd_start_entry(NODES[0], t_0940, release=TEST_RELEASE)],
            edge_lb=[],
            other_lb=[],
            journal=[other_entry, *clean_j],
        )
        assert rc_r21 == 2 and out_r21 is None
        assert NODES[0] in err_r21 and "2026-12-22T09:57:00Z" in err_r21

    # Verify startup template matches the expected unit description and runbook
    # tells where --release comes from.
    startup_tpl = (ROOT / "infra" / "fastpath_node_startup.sh.tftpl").read_text(encoding="utf-8")
    assert "Description=TrustedRouter fast admission node ($release)" in startup_tpl
    tf_text = (ROOT / "infra" / "fastpath.tf").read_text(encoding="utf-8")
    assert re.search(r'fastpath_release\s*=\s*"[0-9a-f]{40}"', tf_text)
    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    flat5 = " ".join(step5.split())
    assert "Started fastpath.service - TrustedRouter fast admission node (COMMIT)." in flat5
    assert "read from `fastpath_release` in `infra/fastpath.tf` on the commit that pinned it" in flat5


def test_runbook_state_lives_in_home_and_way_back_from_other_cwd_blocks_earlier_ramp(
    tmp_path: Path,
) -> None:
    """Steps 5 and 6 keep every state file under fixed names in
    $HOME/.tr-settle-weight (created with mkdir -p by the first writer) with no
    *_OUT overrides for those files, so a way back taken from another working
    directory removes the earlier ramp and refuses its pool read and ramp
    record."""
    bash = shutil.which("bash") or "/bin/bash"
    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    step6 = doc[doc.index("### 6. The way back") : doc.index("## Turning the edge policy")]
    flat5 = " ".join(step5.split())
    assert (
        "One account on one machine runs the rollout from the repository root "
        "(`cd` to the repository root and invoke `scripts/fastpath/settle_weight_gate.py` "
        "by its repository path), while `$HOME/.tr-settle-weight` holds only state"
    ) in flat5

    for removed_override in (
        "RAMP_OUT",
        "HANDOFF_OUT",
        "LAST_HOUR_END_OUT",
        "LAST_POOL_END_OUT",
        "RESTART_JOURNAL_OUT",
        "CONFIGURED_WEIGHT_OUT",
        "WAY_BACK_OUT",
        "EDGE_LB_OUT",
        "OTHER_LB_OUT",
    ):
        assert removed_override not in step5 and removed_override not in step6, removed_override

    step5_blocks = [textwrap.dedent(b) for b in re.findall(r"```bash\n(.*?)```", step5, flags=re.S)]
    step6_blocks = [textwrap.dedent(b) for b in re.findall(r"```bash\n(.*?)```", step6, flags=re.S)]
    weight_block = next(b for b in step5_blocks if "url-maps describe trusted-router-control-map" in b)
    ramp_block = next(
        b for b in step5_blocks if "$HOME/.tr-settle-weight/ramp.txt" in b and "--scope pool" not in b
    )
    hourly_lb_block = next(
        b for b in step5_blocks if 'mv "$work/edge_out.json" "$HOME/.tr-settle-weight/edge_lb_${tag}.json"' in b
    )
    restart_block = next(
        b for b in step5_blocks if "$HOME/.tr-settle-weight/restart_journal.json" in b and "logging read" in b
    )
    closing_block = next(b for b in step5_blocks if "--closing --next-applied" in b)
    pool_block = next(b for b in step5_blocks if "--handoff" in b and "--closing" not in b)
    way_back_block = next(
        b for b in step6_blocks
        if "$HOME/.tr-settle-weight/ramp.txt" in b and "$HOME/.tr-settle-weight/handoff.txt" in b
    )

    sbin = tmp_path / "shared_bin"
    sbin.mkdir()
    (sbin / "python3").symlink_to(sys.executable)
    url_map_50 = json.dumps(_url_map_json(50))
    (sbin / "gcloud").write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "if sys.argv[1:4] == ['compute', 'url-maps', 'describe']:\n"
        f"    print({url_map_50!r})\n"
        "else:\n"
        "    print('[]')\n",
        encoding="utf-8",
    )
    (sbin / "gcloud").chmod(0o755)

    # Every writer block succeeds from a brand-new HOME where $HOME/.tr-settle-weight
    # does not yet exist.
    for writer_name, block, extra_env, expected_file in (
        ("weight", weight_block, {}, "configured_weight.txt"),
        ("ramp", ramp_block, {"RAMP": "2026-12-22T09:20:00Z,2026-12-22T09:20:30Z"}, "ramp.txt"),
        ("lb", hourly_lb_block, {"HOUR": HOUR2_ISO}, "edge_lb_2026-12-22T110000Z.json"),
        ("restart", restart_block, {}, "restart_journal.json"),
        ("way_back", way_back_block, {}, "way_back.txt"),
    ):
        fresh_home = tmp_path / f"fresh_home_{writer_name}"
        fresh_cwd = tmp_path / f"fresh_cwd_{writer_name}"
        fresh_home.mkdir()
        fresh_cwd.mkdir()
        res_f = subprocess.run(  # noqa: S603
            [bash, "-c", block],
            cwd=fresh_cwd,
            env={**os.environ, "HOME": str(fresh_home), "PATH": f"{sbin}:{os.environ['PATH']}", **extra_env},
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_f.returncode == 0, (writer_name, res_f.stdout, res_f.stderr)
        assert (fresh_home / ".tr-settle-weight" / expected_file).exists(), writer_name
        assert list(fresh_cwd.iterdir()) == [], (writer_name, list(fresh_cwd.iterdir()))

    # Cross-checkout lifecycle: start the ramp in checkout_a, take the way back
    # in checkout_b (different working directory, same HOME), then verify both
    # checkout_a's pool read and ramp record are refused.
    op_home = tmp_path / "operator_home"
    op_home.mkdir()
    state_dir = op_home / ".tr-settle-weight"
    checkout_a = tmp_path / "checkout_a"
    checkout_b = tmp_path / "checkout_b"
    checkout_a.mkdir()
    checkout_b.mkdir()
    (checkout_a / "scripts").symlink_to(ROOT / "scripts")
    op_env = {**os.environ, "HOME": str(op_home), "PATH": f"{sbin}:{os.environ['PATH']}"}

    old_ramp = "2026-12-22T09:20:00Z,2026-12-22T09:20:30Z"
    b0_iso = "2026-12-22T11:20:00Z"
    b1_iso = "2026-12-22T11:20:30Z"
    b_spec = f"{b0_iso},{b1_iso}"
    b0_ms = gate.parse_utc_ms(b0_iso)
    b1_p_ms = gate.parse_utc_ms(b1_iso) + 5 * MINUTE
    b1_p_iso = gate.format_utc_ms(b1_p_ms)
    hour3_iso = "2026-12-22T13:00:00Z"
    hour3_ms = gate.parse_utc_ms(hour3_iso)

    # 1. Record ramp and weight in checkout_a (creating $HOME/.tr-settle-weight).
    res_r1 = subprocess.run(  # noqa: S603
        [bash, "-c", ramp_block],
        cwd=checkout_a,
        env={**op_env, "RAMP": old_ramp},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_r1.returncode == 0, res_r1.stderr
    assert (state_dir / "ramp.txt").read_text(encoding="utf-8").strip() == old_ramp
    assert {p.name for p in checkout_a.iterdir()} == {"scripts"}

    res_w1 = subprocess.run([bash, "-c", weight_block], cwd=checkout_a, env=op_env, capture_output=True, text=True, check=False)  # noqa: S603
    assert res_w1.returncode == 0, res_w1.stderr

    for h_iso in (HOUR2_ISO, HOUR2_END_ISO):
        tag = h_iso.replace(":", "")
        (state_dir / f"edge_lb_{tag}.json").write_text(
            json.dumps(_wrap_lb(h_iso, [], backend=gate.EDGE_BACKEND)), encoding="utf-8"
        )
        (state_dir / f"other_lb_{tag}.json").write_text(
            json.dumps(_wrap_lb(h_iso, [], backend=gate.OTHER_BACKEND)), encoding="utf-8"
        )
    (state_dir / "last_hour_end.txt").write_text(f"{hour3_iso}\n", encoding="utf-8")
    (state_dir / "last_pool_end.txt").write_text(f"{b1_p_iso}\n", encoding="utf-8")
    (state_dir / "handoff.txt").write_text(f"50,{b_spec}\n", encoding="utf-8")
    (state_dir / "journal.json").write_text(
        json.dumps(
            _steady_journal(
                500, 500, start_ms=b0_ms, end_ms=hour3_ms, narrow_start_ms=b1_p_ms, narrow_end_ms=hour3_ms
            )
        ),
        encoding="utf-8",
    )

    # Pool read succeeds from checkout_a before way back.
    res_pool_before = subprocess.run(  # noqa: S603
        [bash, "-c", pool_block], cwd=checkout_a, env=op_env, capture_output=True, text=True, check=False
    )
    assert res_pool_before.returncode == 0, res_pool_before.stdout + res_pool_before.stderr
    assert {p.name for p in checkout_a.iterdir()} == {"scripts"}

    # 2. Take the way back from checkout_b (another working directory).
    res_wb_b = subprocess.run(  # noqa: S603
        [bash, "-c", f'export RAMP="{old_ramp}"\n{way_back_block}\nprintf "%s\\n" "${{RAMP-UNSET}}"\n'],
        cwd=checkout_b,
        env=op_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_wb_b.returncode == 0 and res_wb_b.stdout.strip() == "UNSET", res_wb_b.stderr
    assert list(checkout_b.iterdir()) == []
    assert not (state_dir / "ramp.txt").exists()
    assert not (state_dir / "handoff.txt").exists()
    assert not (state_dir / "last_hour_end.txt").exists()
    assert not (state_dir / "last_pool_end.txt").exists()
    assert not (state_dir / "configured_weight.txt").exists()
    wb_ts = (state_dir / "way_back.txt").read_text(encoding="utf-8").strip()

    # 3. Back in checkout_a: earlier ramp record is refused, and pool read fails closed.
    res_ramp_refused = subprocess.run(  # noqa: S603
        [bash, "-c", ramp_block],
        cwd=checkout_a,
        env={**op_env, "RAMP": old_ramp},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_ramp_refused.returncode != 0 and not (state_dir / "ramp.txt").exists()
    assert wb_ts in res_ramp_refused.stderr

    res_pool_missing = subprocess.run(  # noqa: S603
        [bash, "-c", pool_block], cwd=checkout_a, env=op_env, capture_output=True, text=True, check=False
    )
    assert res_pool_missing.returncode != 0 and res_pool_missing.stdout == ""

    # 4. Even if the earlier state files are put back, pool read
    # and closing read from checkout_a are still refused by way_back.txt (exit 2).
    (state_dir / "configured_weight.txt").write_text("50\n", encoding="utf-8")
    (state_dir / "ramp.txt").write_text(f"{old_ramp}\n", encoding="utf-8")
    (state_dir / "last_hour_end.txt").write_text(f"{hour3_iso}\n", encoding="utf-8")
    (state_dir / "last_pool_end.txt").write_text(f"{b1_p_iso}\n", encoding="utf-8")
    (state_dir / "handoff.txt").write_text(f"50,{b_spec}\n", encoding="utf-8")
    res_pool_refused = subprocess.run(  # noqa: S603
        [bash, "-c", pool_block], cwd=checkout_a, env=op_env, capture_output=True, text=True, check=False
    )
    assert res_pool_refused.returncode == 2 and res_pool_refused.stdout == ""
    assert "2026-12-22T09:20:00Z" in res_pool_refused.stderr and wb_ts in res_pool_refused.stderr

    (state_dir / "edge_lb_2026-12-22T100000Z.json").write_text(
        json.dumps(_wrap_lb(START_ISO, [], backend=gate.EDGE_BACKEND)), encoding="utf-8"
    )
    (state_dir / "other_lb_2026-12-22T100000Z.json").write_text(
        json.dumps(_wrap_lb(START_ISO, [], backend=gate.OTHER_BACKEND)), encoding="utf-8"
    )
    a0_ms = gate.parse_utc_ms("2026-12-22T10:20:00Z")
    a1_p_ms = gate.parse_utc_ms("2026-12-22T10:20:30Z") + 5 * MINUTE
    (state_dir / "last_pool_end.txt").write_text(f"{gate.format_utc_ms(a1_p_ms)}\n", encoding="utf-8")
    (state_dir / "handoff.txt").write_text("5,2026-12-22T10:20:00Z,2026-12-22T10:20:30Z\n", encoding="utf-8")
    (state_dir / "journal.json").write_text(
        json.dumps(
            _steady_journal(
                250, 250, start_ms=a0_ms, end_ms=b1_p_ms, narrow_start_ms=a1_p_ms, narrow_end_ms=b0_ms, compare_close=True
            )
        ),
        encoding="utf-8",
    )
    res_close_refused = subprocess.run(  # noqa: S603
        [bash, "-c", closing_block], cwd=checkout_a, env=op_env, capture_output=True, text=True, check=False
    )
    assert res_close_refused.returncode == 2 and res_close_refused.stdout == ""
    assert "2026-12-22T09:20:00Z" in res_close_refused.stderr and wb_ts in res_close_refused.stderr


def test_restart_journal_refuses_unlisted_node(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """In --restart-journal, an unlisted node whose entries are all strictly
    before S - 5 minutes is ignored (whatever its lines are), while any entry
    for an unlisted node at or after S - 5 minutes is refused naming the node,
    on every weight and on both ordinary and closing --start pools."""
    clean_j = _steady_journal(500, 500, start_ms=START_MS, end_ms=END_MS)
    b_spec = "2026-12-22T11:20:00Z,2026-12-22T11:20:30Z"
    b0_ms = gate.parse_utc_ms("2026-12-22T11:20:00Z")
    b1_p_ms = gate.parse_utc_ms("2026-12-22T11:20:30Z") + 5 * MINUTE
    close_j = _steady_journal(
        500, 500, start_ms=START_MS, end_ms=b1_p_ms, narrow_start_ms=START_MS, narrow_end_ms=b0_ms, compare_close=True
    )
    listed_start = _systemd_start_entry(NODES[0], START_MS - 10 * MINUTE, process="p1")
    unlisted_ignored = (
        ("in_window_with_listed", [_systemd_start_entry("tr-fastpath-99", START_MS - 15 * MINUTE), listed_start]),
        ("outside_early_with_listed", [_systemd_start_entry("tr-fastpath-99", START_MS - 70 * MINUTE), listed_start]),
        (
            "just_before_s_minus_5m_malformed_line",
            [
                {
                    "insertId": _next_id("unlisted-bad"),
                    "timestamp": "2026-12-22T09:54:59.999999999Z",
                    "labels": {"compute.googleapis.com/resource_name": "tr-fastpath-99"},
                    "jsonPayload": {"MESSAGE": "not a systemd start line"},
                },
                listed_start,
            ],
        ),
    )
    unlisted_refused = (
        ("at_s_minus_5m_with_listed", [_systemd_start_entry("tr-fastpath-99", START_MS - 5 * MINUTE), listed_start]),
        ("outside_late_with_listed", [_systemd_start_entry("tr-fastpath-99", START_MS - 2 * MINUTE), listed_start]),
    )
    for w in (0, 1, 50):
        j_w = _steady_journal(0, 0) if w == 0 else clean_j
        for lbl, rj_entries in unlisted_ignored:
            rc_ok, out_ok, err_ok = _run_gate(
                tmp_path,
                capsys,
                weight=w,
                scope="pool",
                start=START_ISO,
                end=END_ISO,
                restart_journal=rj_entries,
                edge_lb=[],
                other_lb=[],
                journal=j_w,
            )
            assert rc_ok == 0 and out_ok is not None, (w, lbl, err_ok)
        for lbl, rj_entries in unlisted_refused:
            rc_u, out_u, err_u = _run_gate(
                tmp_path,
                capsys,
                weight=w,
                scope="pool",
                start=START_ISO,
                end=END_ISO,
                restart_journal=rj_entries,
                edge_lb=[],
                other_lb=[],
                journal=j_w,
            )
            assert rc_u == 2 and out_u is None, (w, lbl, err_u)
            assert "tr-fastpath-99" in err_u and "--nodes" in err_u, (w, lbl, err_u)

    rc_cl_ok, out_cl_ok, err_cl_ok = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        configured_weight=5,
        closing=True,
        scope="pool",
        start=START_ISO,
        next_applied=b_spec,
        handoff=None,
        restart_journal=[_systemd_start_entry("tr-fastpath-99", START_MS - 15 * MINUTE), listed_start],
        edge_lb=[],
        other_lb=[],
        journal=close_j,
    )
    assert rc_cl_ok == 0 and out_cl_ok is not None, err_cl_ok

    rc_cl, out_cl, err_cl = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        configured_weight=5,
        closing=True,
        scope="pool",
        start=START_ISO,
        next_applied=b_spec,
        handoff=None,
        restart_journal=[_systemd_start_entry("tr-fastpath-99", START_MS - 5 * MINUTE), listed_start],
        edge_lb=[],
        other_lb=[],
        journal=close_j,
    )
    assert rc_cl == 2 and out_cl is None and "tr-fastpath-99" in err_cl and "--nodes" in err_cl

    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    flat5 = " ".join(step5.split())
    assert (
        "On any read, a node not in `--nodes` whose last line is before `S - 5 minutes` "
        "does not refuse the read, while one with a line at or after `S - 5 minutes` refuses it."
    ) in flat5


def test_systemd_start_refused_across_another_process_lines(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A process matches a systemd start solely by invocation id, so another
    process's start line (or a failed start with no process lines at all) can
    never satisfy a later process, and two processes sharing one invocation id
    are refused."""
    t_0953_30 = gate.parse_utc_ms("2026-12-22T09:53:30Z")
    t_0954 = gate.parse_utc_ms("2026-12-22T09:54:00Z")
    t_0954_05 = gate.parse_utc_ms("2026-12-22T09:54:05Z")
    t_0955 = gate.parse_utc_ms("2026-12-22T09:55:00Z")
    t_0956_55 = gate.parse_utc_ms("2026-12-22T09:56:55Z")
    t_0957 = gate.parse_utc_ms("2026-12-22T09:57:00Z")
    t_0957_05 = gate.parse_utc_ms("2026-12-22T09:57:05Z")
    b_spec = "2026-12-22T11:20:00Z,2026-12-22T11:20:30Z"
    b0_ms = gate.parse_utc_ms("2026-12-22T11:20:00Z")
    b1_p_ms = gate.parse_utc_ms("2026-12-22T11:20:30Z") + 5 * MINUTE

    def make_restarted_journal(
        *,
        end_ms: int = END_MS,
        narrow_end_ms: int | None = None,
        compare_close: bool = False,
        extra_n0: Sequence[dict[str, Any]] = (),
        p2_extra: Sequence[dict[str, Any]] = (),
    ) -> list[dict[str, Any]]:
        n_end = end_ms if narrow_end_ms is None else narrow_end_ms
        p2 = [
            e
            for e in _steady_journal(
                500,
                500,
                start_ms=START_MS,
                end_ms=end_ms,
                narrow_start_ms=START_MS,
                narrow_end_ms=n_end,
                compare_close=compare_close,
            )
            if e["labels"]["compute.googleapis.com/resource_name"] == NODES[1]
        ]
        n0: list[dict[str, Any]] = [
            *extra_n0,
            _start_pass_entry(NODES[0], "p_second", t_0957_05),
            _pass_entry(NODES[0], "p_second", t_0957_05, START_MS - 5_000, added={"le_5ms": 0}),
            _pass_entry(NODES[0], "p_second", t_0957_05, START_MS + 30_000, added={"le_5ms": 0}),
            _pass_entry(NODES[0], "p_second", t_0957_05, n_end - 30_000, added={"le_5ms": 500}),
            _pass_entry(NODES[0], "p_second", t_0957_05, end_ms + 30_000, added={"le_5ms": 500}),
            _settle_entry(NODES[0], "p_second", START_MS - 5_000, totals={"arrived": 0}),
            _settle_entry(NODES[0], "p_second", end_ms + 30_000, totals={"arrived": 500, "same": 500}),
        ]
        if compare_close:
            n0.append(
                _settle_entry(
                    NODES[0], "p_second", end_ms + 5 * MINUTE + 30_000, totals={"arrived": 500, "same": 500}
                )
            )
        return n0 + p2 + list(p2_extra)

    # 09:54 start belongs to p_first (different id from p_second); p_second
    # starts at 09:57:05 with its own 09:57 systemd line missing. Both ordinary
    # and closing --start 10:00 pools refuse naming node and p_second.
    first_both = [
        _pass_entry(NODES[0], "p_first", t_0954_05, t_0956_55, added={"le_5ms": 10}, last=1),
        _settle_entry(NODES[0], "p_first", t_0956_55, totals={"arrived": 10, "same": 10}, last=1),
    ]
    rj_0954 = [_systemd_start_entry(NODES[0], t_0954, release=TEST_RELEASE, process="p_first")]
    j_exact = make_restarted_journal(extra_n0=first_both)

    for w in (0, 1, 50):
        rc_ex, out_ex, err_ex = _run_gate(
            tmp_path,
            capsys,
            weight=w,
            scope="pool",
            start=START_ISO,
            end=END_ISO,
            release=TEST_RELEASE,
            restart_journal=rj_0954,
            edge_lb=[],
            other_lb=[],
            journal=j_exact,
        )
        assert rc_ex == 2 and out_ex is None, (w, err_ex)
        assert NODES[0] in err_ex and "p_second" in err_ex, (w, err_ex)

    j_exact_close = make_restarted_journal(
        end_ms=b1_p_ms, narrow_end_ms=b0_ms, compare_close=True, extra_n0=first_both
    )
    rc_cl, out_cl, err_cl = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        configured_weight=5,
        closing=True,
        scope="pool",
        start=START_ISO,
        next_applied=b_spec,
        handoff=None,
        release=TEST_RELEASE,
        restart_journal=rj_0954,
        edge_lb=[],
        other_lb=[],
        journal=j_exact_close,
    )
    assert rc_cl == 2 and out_cl is None, err_cl
    assert NODES[0] in err_cl and "p_second" in err_cl

    # Even if p_first and p_second claim the same _SYSTEMD_INVOCATION_ID,
    # two processes sharing one id is refused.
    shared_id = _invocation_id(NODES[0], "p_second")
    shared_first = [
        _pass_entry(NODES[0], "p_first", t_0954_05, t_0956_55, added={"le_5ms": 10}, last=1, invocation_id=shared_id),
        _settle_entry(NODES[0], "p_first", t_0956_55, totals={"arrived": 10, "same": 10}, last=1, invocation_id=shared_id),
    ]
    rc_sh, out_sh, err_sh = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=START_ISO,
        end=END_ISO,
        release=TEST_RELEASE,
        restart_journal=[_systemd_start_entry(NODES[0], t_0954, release=TEST_RELEASE, invocation_id=shared_id)],
        edge_lb=[],
        other_lb=[],
        journal=make_restarted_journal(extra_n0=shared_first),
    )
    assert rc_sh == 2 and out_sh is None and "share _SYSTEMD_INVOCATION_ID" in err_sh, err_sh

    # Moving to the prescribed --start 11:00:00Z pool with the 09:57:00Z start
    # in --restart-journal is accepted.
    p2_h11 = [
        e
        for e in _steady_journal(500, 500, start_ms=END_MS, end_ms=HOUR2_END_MS)
        if e["labels"]["compute.googleapis.com/resource_name"] == NODES[1]
    ]
    j_h11 = [
        _pass_entry(NODES[0], "p_second", t_0957_05, END_MS - 30_000, added={"le_5ms": 500}),
        _pass_entry(NODES[0], "p_second", t_0957_05, END_MS + 30_000, added={"le_5ms": 500}),
        _pass_entry(NODES[0], "p_second", t_0957_05, HOUR2_END_MS - 30_000, added={"le_5ms": 1000}),
        _pass_entry(NODES[0], "p_second", t_0957_05, HOUR2_END_MS + 30_000, added={"le_5ms": 1000}),
        _settle_entry(NODES[0], "p_second", END_MS - 30_000, totals={"arrived": 500, "same": 500}),
        _settle_entry(NODES[0], "p_second", HOUR2_END_MS + 30_000, totals={"arrived": 1000, "same": 1000}),
        *p2_h11,
    ]
    rc_11, out_11, err_11 = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=HOUR2_ISO,
        end=HOUR2_END_ISO,
        release=TEST_RELEASE,
        restart_journal=[
            _systemd_start_entry(NODES[0], t_0954, release=TEST_RELEASE, process="p_first"),
            _systemd_start_entry(NODES[0], t_0957, release=TEST_RELEASE, process="p_second"),
        ],
        edge_lb=[],
        other_lb=[],
        journal=j_h11,
    )
    assert rc_11 == 0 and out_11 is not None, err_11

    # In --journal with a 09:55:00Z systemd start belonging to p_first (or
    # unmatched), p_second cannot steal it on either ordinary or closing pools.
    sys_0955 = _systemd_start_entry(NODES[0], t_0955, release=TEST_RELEASE, process="p_first")
    rj_0955 = [_systemd_start_entry(NODES[0], t_0955, release=TEST_RELEASE, process="p_first")]
    for kind, other_entries in (
        ("both", first_both),
        ("no_p_first_lines", []),
    ):
        rc_m2, out_m2, err_m2 = _run_gate(
            tmp_path,
            capsys,
            weight=1,
            scope="pool",
            start=START_ISO,
            end=END_ISO,
            release=TEST_RELEASE,
            restart_journal=rj_0955,
            edge_lb=[],
            other_lb=[],
            journal=make_restarted_journal(extra_n0=[sys_0955, *other_entries]),
        )
        assert rc_m2 == 2 and out_m2 is None, (kind, err_m2)
        assert NODES[0] in err_m2 and "p_second" in err_m2, (kind, err_m2)

    # On --scope hour, p_new matches its own start by invocation id even when
    # the other node logs in between, while a mismatched id or extra unmatched
    # start is refused.
    t_mid = START_MS + 20 * MINUTE
    p2_hr = [
        e
        for e in _steady_journal(500, 500, start_ms=START_MS, end_ms=END_MS)
        if e["labels"]["compute.googleapis.com/resource_name"] == NODES[1]
    ]

    def make_hr_restart_journal(
        *,
        old_stop_ms: int,
        sys_entries_n0: Sequence[dict[str, Any]],
        new_start_ms: int,
        extra_n1: Sequence[dict[str, Any]] = (),
    ) -> list[dict[str, Any]]:
        old_start = START_MS - 10 * MINUTE
        return [
            _pass_entry(NODES[0], "p_old", old_start, START_MS - 30_000, added={"le_5ms": 50}),
            _pass_entry(NODES[0], "p_old", old_start, START_MS + 30_000, added={"le_5ms": 50}),
            _pass_entry(NODES[0], "p_old", old_start, old_stop_ms, added={"le_5ms": 200}, last=1),
            _settle_entry(NODES[0], "p_old", START_MS - 30_000, totals={"arrived": 50, "same": 50}),
            _settle_entry(NODES[0], "p_old", old_stop_ms, totals={"arrived": 200, "same": 200}, last=1),
            *sys_entries_n0,
            _start_pass_entry(NODES[0], "p_new", new_start_ms),
            _pass_entry(NODES[0], "p_new", new_start_ms, END_MS - 30_000, added={"le_5ms": 300}),
            _pass_entry(NODES[0], "p_new", new_start_ms, END_MS + 30_000, added={"le_5ms": 300}),
            _settle_entry(NODES[0], "p_new", END_MS + 30_000, totals={"arrived": 300, "same": 300}),
            *p2_hr,
            *extra_n1,
        ]

    rc_hr_ok, out_hr_ok, err_hr_ok = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        scope="hour",
        start=START_ISO,
        end=END_ISO,
        edge_lb=[],
        other_lb=[],
        journal=make_hr_restart_journal(
            old_stop_ms=t_mid,
            sys_entries_n0=[_systemd_start_entry(NODES[0], t_mid, process="p_new")],
            new_start_ms=t_mid + 10_000,
            extra_n1=[
                _pass_entry(NODES[1], "p2", START_MS - 10 * MINUTE, t_mid + 5_000, added={"le_5ms": 300}),
            ],
        ),
    )
    assert rc_hr_ok == 0 and out_hr_ok is not None, err_hr_ok

    # Extra unmatched start beside p_new's matched start is refused.
    rc_extra, out_extra, err_extra = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        scope="hour",
        start=START_ISO,
        end=END_ISO,
        edge_lb=[],
        other_lb=[],
        journal=make_hr_restart_journal(
            old_stop_ms=t_mid,
            sys_entries_n0=[
                _systemd_start_entry(NODES[0], t_mid - 10_000),
                _systemd_start_entry(NODES[0], t_mid, process="p_new"),
            ],
            new_start_ms=t_mid + 10_000,
        ),
    )
    assert rc_extra == 2 and out_extra is None and "unmatched systemd start" in err_extra
    _ = t_0953_30


def test_way_back_blocks_pre_way_back_hours_and_removes_checkpoint_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Step 6 removes last_hour_end.txt and last_pool_end.txt alongside
    ramp.txt and handoff.txt. Every --scope hour read requires --way-back PATH
    at every weight, accepts a missing file as no way back, and refuses any
    hour whose --start is before W0 when the file exists. The runbook's hourly
    command passes --way-back "$HOME/.tr-settle-weight/way_back.txt"."""
    h11_iso = "2026-12-22T11:00:00Z"
    h12_iso = "2026-12-22T12:00:00Z"
    h13_iso = "2026-12-22T13:00:00Z"
    h14_iso = "2026-12-22T14:00:00Z"
    h11_ms = gate.parse_utc_ms(h11_iso)
    h12_ms = gate.parse_utc_ms(h12_iso)
    h13_ms = gate.parse_utc_ms(h13_iso)
    h14_ms = gate.parse_utc_ms(h14_iso)
    wb_1210_iso = "2026-12-22T12:10:00Z"
    wb_1210 = tmp_path / "wb_1210.txt"
    wb_1210.write_text(f"{wb_1210_iso}\n", encoding="utf-8")

    # Exact review case: way back confirmed at 12:10 refuses the clean
    # 11:00-12:00 hour (and the straddling 12:00-13:00 hour) and accepts
    # 13:00-14:00, at weight 0 and at positive weights.
    for w in (0, 50):
        for s_iso, e_iso, s_ms, e_ms, want_rc in (
            (h11_iso, h12_iso, h11_ms, h12_ms, 2),
            (h12_iso, h13_iso, h12_ms, h13_ms, 2),
            (h13_iso, h14_iso, h13_ms, h14_ms, 0),
        ):
            rc, out, err = _run_gate(
                tmp_path,
                capsys,
                weight=w,
                scope="hour",
                start=s_iso,
                end=e_iso,
                way_back=wb_1210,
                edge_lb=[],
                other_lb=[],
                journal=_steady_journal(0 if w == 0 else 500, 0 if w == 0 else 500, start_ms=s_ms, end_ms=e_ms),
            )
            assert rc == want_rc, (w, s_iso, err)
            if want_rc == 2:
                assert out is None and s_iso in err and wb_1210_iso in err, (w, s_iso, err)
            else:
                assert out is not None and out["gates"]["hard"]["state"] == "met", (w, s_iso)

    # Direct-backend failure in the post-way-back 13:00-14:00 hour at weight 0
    # stops the zero-weight hold (exit 4).
    rc_fail, out_fail, err_fail = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        scope="hour",
        start=h13_iso,
        end=h14_iso,
        way_back=wb_1210,
        edge_lb=[],
        other_lb=[_other_lb(504, "24.000s", "backend_timeout", timestamp="2026-12-22T13:30:00Z")],
        journal=_steady_journal(0, 0, start_ms=h13_ms, end_ms=h14_ms),
    )
    assert rc_fail == 4 and out_fail is not None and out_fail["gates"]["hard"]["state"] == "stop", err_fail

    # Exact 1 ms boundary on --scope hour: --start == W0 accepts; --start 1 ms
    # before W0 refuses.
    wb_1200 = tmp_path / "wb_1200.txt"
    wb_1200.write_text(f"{h12_iso}\n", encoding="utf-8")
    wb_1200_1ms = tmp_path / "wb_1200_1ms.txt"
    wb_1200_1ms.write_text("2026-12-22T12:00:00.001Z\n", encoding="utf-8")

    rc_eq, out_eq, err_eq = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        scope="hour",
        start=h12_iso,
        end=h13_iso,
        way_back=wb_1200,
        edge_lb=[],
        other_lb=[],
        journal=_steady_journal(0, 0, start_ms=h12_ms, end_ms=h13_ms),
    )
    assert rc_eq == 0 and out_eq is not None, err_eq

    rc_1ms_before, out_1ms_before, err_1ms_before = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        scope="hour",
        start=h12_iso,
        end=h13_iso,
        way_back=wb_1200_1ms,
        edge_lb=[],
        other_lb=[],
        journal=_steady_journal(0, 0, start_ms=h12_ms, end_ms=h13_ms),
    )
    assert rc_1ms_before == 2 and out_1ms_before is None
    assert h12_iso in err_1ms_before and "2026-12-22T12:00:00.001Z" in err_1ms_before

    # Missing file means no way back has been taken; missing flag, empty path,
    # malformed file, and unreadable files are refused on --scope hour.
    missing_wb = tmp_path / "no_way_back_yet.txt"
    for w in (0, 50):
        rc_ok_absent, out_ok_absent, err_ok_absent = _run_gate(
            tmp_path,
            capsys,
            weight=w,
            scope="hour",
            start=h11_iso,
            end=h12_iso,
            way_back=missing_wb,
            edge_lb=[],
            other_lb=[],
            journal=_steady_journal(0 if w == 0 else 500, 0 if w == 0 else 500, start_ms=h11_ms, end_ms=h12_ms),
        )
        assert rc_ok_absent == 0 and out_ok_absent is not None, (w, err_ok_absent)

    for w in (0, 1, 5, 50, 100):
        rc_miss, out_miss, err_miss = _run_gate(
            tmp_path,
            capsys,
            weight=w,
            scope="hour",
            start=h11_iso,
            end=h12_iso,
            way_back=None,
            edge_lb=[],
            other_lb=[],
            journal=_steady_journal(0 if w == 0 else 500, 0 if w == 0 else 500, start_ms=h11_ms, end_ms=h12_ms),
        )
        assert rc_miss == 2 and out_miss is None and "requires --way-back" in err_miss, (w, err_miss)

    bad_wb = tmp_path / "bad_hr_wb.txt"
    bad_wb.write_text("not-a-timestamp\n", encoding="utf-8")
    broken_wb = tmp_path / "broken_hr_wb.txt"
    broken_wb.symlink_to(tmp_path / "missing_hr_target.txt")
    for bad_arg in ("", bad_wb, broken_wb):
        rc_bad, out_bad, err_bad = _run_gate(
            tmp_path,
            capsys,
            weight=0,
            scope="hour",
            start=h13_iso,
            end=h14_iso,
            way_back=bad_arg,
            edge_lb=[],
            other_lb=[],
            journal=_steady_journal(0, 0, start_ms=h13_ms, end_ms=h14_ms),
        )
        assert rc_bad == 2 and out_bad is None and "--way-back" in err_bad, (bad_arg, err_bad)

    # Runbook: step 6 removes last_hour_end.txt and last_pool_end.txt along
    # with ramp.txt and handoff.txt, and step 5's hourly command passes
    # --way-back "$HOME/.tr-settle-weight/way_back.txt" and refuses 11:00 after
    # a 12:10 way back while accepting 13:00.
    bash = shutil.which("bash") or "/bin/bash"
    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    step6 = doc[doc.index("### 6. The way back") : doc.index("## Turning the edge policy")]
    step5_blocks = [textwrap.dedent(b) for b in re.findall(r"```bash\n(.*?)```", step5, flags=re.S)]
    step6_blocks = [textwrap.dedent(b) for b in re.findall(r"```bash\n(.*?)```", step6, flags=re.S)]
    hour_block = next(b for b in step5_blocks if "settle_weight_gate.py" in b and "--scope hour" in b)
    way_back_block = next(
        b for b in step6_blocks
        if "$HOME/.tr-settle-weight/ramp.txt" in b and "$HOME/.tr-settle-weight/handoff.txt" in b
    )
    assert '--way-back "$HOME/.tr-settle-weight/way_back.txt"' in hour_block
    assert "$HOME/.tr-settle-weight/last_hour_end.txt" in way_back_block
    assert "$HOME/.tr-settle-weight/last_pool_end.txt" in way_back_block
    assert "$HOME/.tr-settle-weight/configured_weight.txt" in way_back_block

    work = tmp_path / "wb_hour_runbook"
    work.mkdir()
    state = work / ".tr-settle-weight"
    state.mkdir()
    sbin = work / "bin"
    sbin.mkdir()
    (sbin / "python3").symlink_to(sys.executable)
    (state / "ramp.txt").write_text("2026-12-22T09:20:00Z,2026-12-22T09:20:30Z\n", encoding="utf-8")
    (state / "handoff.txt").write_text("50,2026-12-22T10:20:00Z,2026-12-22T10:20:30Z\n", encoding="utf-8")
    (state / "last_hour_end.txt").write_text(f"{h11_iso}\n", encoding="utf-8")
    (state / "last_pool_end.txt").write_text("2026-12-22T10:25:30Z\n", encoding="utf-8")
    (state / "configured_weight.txt").write_text("50\n", encoding="utf-8")
    env = {**os.environ, "HOME": str(work), "PATH": f"{sbin}:{os.environ['PATH']}"}

    res_wb = subprocess.run(  # noqa: S603
        [bash, "-c", way_back_block], cwd=work, env=env, capture_output=True, text=True, check=False
    )
    assert res_wb.returncode == 0, res_wb.stderr
    assert (state / "way_back.txt").exists()
    for removed in ("ramp.txt", "handoff.txt", "last_hour_end.txt", "last_pool_end.txt", "configured_weight.txt"):
        assert not (state / removed).exists(), removed

    # Set way_back.txt to 12:10:00Z and configured_weight.txt to 0, prepare
    # clean 11:00 and 13:00 hour files, and execute the runbook's hourly
    # command.
    (state / "way_back.txt").write_text(f"{wb_1210_iso}\n", encoding="utf-8")
    (state / "configured_weight.txt").write_text("0\n", encoding="utf-8")
    for h_iso, h_ms, next_ms in ((h11_iso, h11_ms, h12_ms), (h13_iso, h13_ms, h14_ms)):
        tag = h_iso.replace(":", "")
        (state / f"edge_lb_{tag}.json").write_text(
            json.dumps(_wrap_lb(h_iso, [], backend=gate.EDGE_BACKEND)), encoding="utf-8"
        )
        (state / f"other_lb_{tag}.json").write_text(
            json.dumps(_wrap_lb(h_iso, [], backend=gate.OTHER_BACKEND)), encoding="utf-8"
        )
        (work / f"journal_{tag}.json").write_text(
            json.dumps(_steady_journal(0, 0, start_ms=h_ms, end_ms=next_ms)), encoding="utf-8"
        )

    hour_cmd_w0 = hour_block.replace(
        '    --compare "${COMPARE_OUT:-$HOME/.tr-settle-weight/compare_journal.json}" || exit $?',
        "    || exit $?",
    )
    # With last_hour_end.txt removed by step 6, the chained hourly block fails closed.
    res_no_ckpt = subprocess.run(  # noqa: S603
        [bash, "-c", hour_cmd_w0],
        cwd=ROOT,
        env={**env, "WEIGHT": "0", "HOUR": h11_iso, "JOURNAL_OUT": str(work / "journal_2026-12-22T110000Z.json")},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_no_ckpt.returncode != 0 and res_no_ckpt.stdout == ""

    # Even if last_hour_end.txt is put back at 11:00 (or omitted for the first
    # hour after way back), --way-back refuses the 11:00 hour (exit 2) without
    # advancing last_hour_end.txt, and accepts 13:00 (exit 0) writing 14:00.
    (state / "last_hour_end.txt").write_text(f"{h11_iso}\n", encoding="utf-8")
    res_11_ref = subprocess.run(  # noqa: S603
        [bash, "-c", hour_cmd_w0],
        cwd=ROOT,
        env={**env, "WEIGHT": "0", "HOUR": h11_iso, "JOURNAL_OUT": str(work / "journal_2026-12-22T110000Z.json")},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_11_ref.returncode == 2 and res_11_ref.stdout == ""
    assert h11_iso in res_11_ref.stderr and wb_1210_iso in res_11_ref.stderr
    assert (state / "last_hour_end.txt").read_text(encoding="utf-8").strip() == h11_iso

    (state / "last_hour_end.txt").unlink()
    first_hour_cmd_w0 = (
        hour_cmd_w0.replace('  prev_end="$(cat "$HOME/.tr-settle-weight/last_hour_end.txt")" || exit 1\n', "")
        .replace('    --previous-end "$prev_end" \\\n', "")
    )
    res_11_first_ref = subprocess.run(  # noqa: S603
        [bash, "-c", first_hour_cmd_w0],
        cwd=ROOT,
        env={**env, "WEIGHT": "0", "HOUR": h11_iso, "JOURNAL_OUT": str(work / "journal_2026-12-22T110000Z.json")},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_11_first_ref.returncode == 2 and res_11_first_ref.stdout == ""
    assert h11_iso in res_11_first_ref.stderr and wb_1210_iso in res_11_first_ref.stderr
    assert not (state / "last_hour_end.txt").exists()

    res_13_ok = subprocess.run(  # noqa: S603
        [bash, "-c", first_hour_cmd_w0],
        cwd=ROOT,
        env={**env, "WEIGHT": "0", "HOUR": h13_iso, "JOURNAL_OUT": str(work / "journal_2026-12-22T130000Z.json")},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_13_ok.returncode == 0, res_13_ok.stdout + res_13_ok.stderr
    assert json.loads(res_13_ok.stdout)["gates"]["hard"]["state"] == "met"
    assert (state / "last_hour_end.txt").read_text(encoding="utf-8").strip() == h14_iso


def test_node_replaced_under_new_name_runbook_sentence_and_recovery(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """When a node is replaced under a new name (node 21 starts at 09:50 and
    retiring node 19 finishes draining at 09:57), the 10:00 pool cannot be read
    with or without node 19 in --nodes, and at 11:00 node 21's 09:50 start is
    outside the restart journal window. Both step 5 and 'Turning the edge on'
    pin the recovery: once the old node has drained and is removed, restart a
    serving node once more by 'Taking a pinned release''s leave and restart,
    then read the fresh --start pool at the first hour boundary at least five
    minutes after that start with --nodes naming only the nodes that serve."""
    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    flat5 = " ".join(step5.split())
    edge_on = doc[doc.index("## Turning the edge on") : doc.index("## Raising the edge route weight")]
    flat_edge_on = " ".join(edge_on.split())

    step5_sentence = (
        "When a node is replaced or added under a new name during a step, once the old node has "
        "drained and is removed, restart a serving node once more by \"Taking a pinned release\"'s "
        "leave and restart (the other node serving, the balancer saying `HEALTHY` of it before and "
        "after) only once the retired node has written its last line, then read the fresh "
        "`--start` pool at the first hour boundary at least five minutes after that start, with "
        "`--nodes` naming only the nodes that serve, as for any prescribed restart."
    )
    edge_on_sentence = (
        "When a node is replaced or added under a new name during a settle-weight step "
        "(\"Raising the settle route weight\", step 5), once the old node has drained and is "
        "removed, restart a serving node once more by \"Taking a pinned release\"'s leave and "
        "restart (the other node serving, the balancer saying `HEALTHY` of it before and after) "
        "only once the retired node has written its last line, then read the fresh `--start` pool "
        "at the first hour boundary at least five minutes after that start, with `--nodes` naming "
        "only the nodes that serve, as for any prescribed restart."
    )
    assert step5_sentence in flat5
    assert edge_on_sentence in flat_edge_on

    # Verify the exact 09:50 / 09:57 / 10:10 / 11:00 scenario against the script.
    node19 = "tr-fastpath-19"
    node20 = "tr-fastpath-20"
    node21 = "tr-fastpath-21"
    t_0950 = gate.parse_utc_ms("2026-12-22T09:50:00Z")
    t_0957 = gate.parse_utc_ms("2026-12-22T09:57:00Z")
    t_1010 = gate.parse_utc_ms("2026-12-22T10:10:00Z")
    p20_start = START_MS - 60 * MINUTE
    p21_start = t_0950 + 5_000

    def steady_pair(s_ms: int, e_ms: int, p20_proc: str, p20_started: int) -> list[dict[str, Any]]:
        return [
            _pass_entry(node20, p20_proc, p20_started, s_ms - 30_000, added={"le_5ms": 100}),
            _pass_entry(node20, p20_proc, p20_started, s_ms + 30_000, added={"le_5ms": 100}),
            _pass_entry(node20, p20_proc, p20_started, e_ms - 30_000, added={"le_5ms": 600}),
            _pass_entry(node20, p20_proc, p20_started, e_ms + 30_000, added={"le_5ms": 600}),
            _settle_entry(node20, p20_proc, s_ms - 30_000, totals={"arrived": 100, "same": 100}),
            _settle_entry(node20, p20_proc, e_ms + 30_000, totals={"arrived": 600, "same": 600}),
            _pass_entry(node21, "p21", p21_start, s_ms - 30_000, added={"le_5ms": 100}),
            _pass_entry(node21, "p21", p21_start, s_ms + 30_000, added={"le_5ms": 100}),
            _pass_entry(node21, "p21", p21_start, e_ms - 30_000, added={"le_5ms": 600}),
            _pass_entry(node21, "p21", p21_start, e_ms + 30_000, added={"le_5ms": 600}),
            _settle_entry(node21, "p21", s_ms - 30_000, totals={"arrived": 100, "same": 100}),
            _settle_entry(node21, "p21", e_ms + 30_000, totals={"arrived": 600, "same": 600}),
        ]

    n19_drain = [
        _pass_entry(node19, "p19", START_MS - 60 * MINUTE, t_0957, added={"le_5ms": 100}, last=1),
        _settle_entry(node19, "p19", t_0957, totals={"arrived": 100, "same": 100}, last=1),
    ]
    j_10 = n19_drain + steady_pair(START_MS, END_MS, "p20_old", p20_start)
    rj_0950 = [_systemd_start_entry(node21, t_0950, process="p21")]

    # 10:00 pool without node 19 refuses node 19's final totals as unlisted.
    rc_unlisted, out_unlisted, err_unlisted = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=START_ISO,
        end=END_ISO,
        nodes=f"{node20},{node21}",
        restart_journal=rj_0950,
        edge_lb=[],
        other_lb=[],
        journal=j_10,
    )
    assert rc_unlisted == 2 and out_unlisted is None and node19 in err_unlisted and "--nodes" in err_unlisted

    # 10:00 pool with node 19 listed fails coverage on node 19.
    rc_cov, out_cov, err_cov = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=START_ISO,
        end=END_ISO,
        nodes=f"{node19},{node20},{node21}",
        restart_journal=rj_0950,
        edge_lb=[],
        other_lb=[],
        journal=j_10,
    )
    assert rc_cov == 2 and out_cov is None and node19 in err_cov and "coverage gap" in err_cov

    # 11:00 pool with only node 21's 09:50 start is outside (09:55, 10:55].
    j_11_before = steady_pair(END_MS, HOUR2_END_MS, "p20_old", p20_start)
    rc_window, out_window, err_window = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=HOUR2_ISO,
        end=HOUR2_END_ISO,
        nodes=f"{node20},{node21}",
        restart_journal=rj_0950,
        edge_lb=[],
        other_lb=[],
        journal=j_11_before,
    )
    assert rc_window == 2 and out_window is None and "restart journal has no Started fastpath.service entry" in err_window

    # After node 19 has drained and is removed, restarting serving node 20 at
    # 10:10 lets the fresh --start 11:00 pool pass with --nodes tr-fastpath-20,tr-fastpath-21.
    j_11_after = steady_pair(END_MS, HOUR2_END_MS, "p20_new", t_1010 + 5_000)
    rc_rec, out_rec, err_rec = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=HOUR2_ISO,
        end=HOUR2_END_ISO,
        nodes=f"{node20},{node21}",
        restart_journal=[_systemd_start_entry(node20, t_1010, process="p20_new")],
        edge_lb=[],
        other_lb=[],
        journal=j_11_after,
    )
    assert rc_rec == 0 and out_rec is not None, err_rec
    assert out_rec["nodes"] == [node20, node21]
    assert out_rec["gates"]["count"]["state"] == "met"
    assert out_rec["gates"]["added"]["state"] == "met"


def test_runbook_gate_commands_run_from_repo_root_with_home_state_only(
    tmp_path: Path,
) -> None:
    """Step 5 runs every gate command as written from the repository root while
    $HOME/.tr-settle-weight holds only state named by full path."""
    bash = shutil.which("bash") or "/bin/bash"
    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    flat5 = " ".join(step5.split())
    assert (
        "One account on one machine runs the rollout from the repository root "
        "(`cd` to the repository root and invoke `scripts/fastpath/settle_weight_gate.py` "
        "by its repository path), while `$HOME/.tr-settle-weight` holds only state"
    ) in flat5
    assert "runs the rollout, from `$HOME/.tr-settle-weight`" not in flat5

    blocks = [textwrap.dedent(b) for b in re.findall(r"```bash\n(.*?)```", step5, flags=re.S)]
    hour_block = next(b for b in blocks if "settle_weight_gate.py" in b and "--scope hour" in b)
    closing_block = next(b for b in blocks if "settle_weight_gate.py" in b and "--closing --next-applied" in b)
    pool_block = next(b for b in blocks if "settle_weight_gate.py" in b and "--handoff" in b and "--closing" not in b)
    for blk in (hour_block, closing_block, pool_block):
        assert "python3 scripts/fastpath/settle_weight_gate.py" in blk
        assert "$HOME/.tr-settle-weight/" in blk

    work = tmp_path / "home_root"
    work.mkdir()
    state = work / ".tr-settle-weight"
    state.mkdir()
    sbin = work / "bin"
    sbin.mkdir()
    (sbin / "python3").symlink_to(sys.executable)
    env = {**os.environ, "HOME": str(work), "PATH": f"{sbin}:{os.environ['PATH']}"}

    a0_iso = "2026-12-22T10:20:00Z"
    a1_iso = "2026-12-22T10:20:30Z"
    a_spec = f"{a0_iso},{a1_iso}"
    a0_ms = gate.parse_utc_ms(a0_iso)
    a1_p_ms = gate.parse_utc_ms(a1_iso) + 5 * MINUTE
    a1_p_iso = gate.format_utc_ms(a1_p_ms)
    b0_iso = "2026-12-22T11:20:00Z"
    b1_iso = "2026-12-22T11:20:30Z"
    b_spec = f"{b0_iso},{b1_iso}"
    b0_ms = gate.parse_utc_ms(b0_iso)
    b1_p_ms = gate.parse_utc_ms(b1_iso) + 5 * MINUTE
    b1_p_iso = gate.format_utc_ms(b1_p_ms)
    hour3_iso = "2026-12-22T13:00:00Z"
    hour3_ms = gate.parse_utc_ms(hour3_iso)

    for h_iso in (START_ISO, HOUR2_ISO, HOUR2_END_ISO):
        tag = h_iso.replace(":", "")
        (state / f"edge_lb_{tag}.json").write_text(
            json.dumps(_wrap_lb(h_iso, [], backend=gate.EDGE_BACKEND)), encoding="utf-8"
        )
        (state / f"other_lb_{tag}.json").write_text(
            json.dumps(_wrap_lb(h_iso, [], backend=gate.OTHER_BACKEND)), encoding="utf-8"
        )
    (state / "configured_weight.txt").write_text("50\n", encoding="utf-8")
    (state / "ramp.txt").write_text("2026-12-22T09:20:00Z,2026-12-22T09:20:30Z\n", encoding="utf-8")
    (state / "last_hour_end.txt").write_text(f"{HOUR2_END_ISO}\n", encoding="utf-8")
    (state / "journal.json").write_text(
        json.dumps(_steady_journal(500, 500, start_ms=HOUR2_END_MS, end_ms=hour3_ms)),
        encoding="utf-8",
    )
    (state / "compare_journal.json").write_text(
        json.dumps(_steady_compare(start_ms=HOUR2_END_MS, end_ms=hour3_ms)),
        encoding="utf-8",
    )

    # Running the hourly command from $HOME/.tr-settle-weight fails because
    # scripts/fastpath/settle_weight_gate.py is a repository-root path.
    res_bad_cwd = subprocess.run(  # noqa: S603
        [bash, "-c", hour_block],
        cwd=state,
        env={**env, "HOUR": HOUR2_END_ISO},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_bad_cwd.returncode != 0 and res_bad_cwd.stdout == ""
    assert "scripts/fastpath/settle_weight_gate.py" in res_bad_cwd.stderr

    # Running all three gate commands verbatim from the repository root passes.
    res_hr = subprocess.run(  # noqa: S603
        [bash, "-c", hour_block],
        cwd=ROOT,
        env={**env, "HOUR": HOUR2_END_ISO},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_hr.returncode == 0, res_hr.stdout + res_hr.stderr
    assert json.loads(res_hr.stdout)["end"] == hour3_iso
    assert (state / "last_hour_end.txt").read_text(encoding="utf-8").strip() == hour3_iso

    (state / "last_pool_end.txt").write_text(f"{a1_p_iso}\n", encoding="utf-8")
    (state / "handoff.txt").write_text(f"5,{a_spec}\n", encoding="utf-8")
    (state / "journal.json").write_text(
        json.dumps(
            _steady_journal(
                250,
                250,
                start_ms=a0_ms,
                end_ms=b1_p_ms,
                narrow_start_ms=a1_p_ms,
                narrow_end_ms=b0_ms,
                compare_close=True,
            )
        ),
        encoding="utf-8",
    )
    res_cl = subprocess.run(  # noqa: S603
        [bash, "-c", closing_block],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_cl.returncode == 0, res_cl.stdout + res_cl.stderr
    assert (state / "last_pool_end.txt").read_text(encoding="utf-8").strip() == b1_p_iso
    assert (state / "handoff.txt").read_text(encoding="utf-8").strip() == f"50,{b_spec}"

    (state / "journal.json").write_text(
        json.dumps(
            _steady_journal(
                500,
                500,
                start_ms=b0_ms,
                end_ms=hour3_ms,
                narrow_start_ms=b1_p_ms,
                narrow_end_ms=hour3_ms,
            )
        ),
        encoding="utf-8",
    )
    res_pl = subprocess.run(  # noqa: S603
        [bash, "-c", pool_block],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_pl.returncode == 0, res_pl.stdout + res_pl.stderr
    assert json.loads(res_pl.stdout)["end"] == hour3_iso
    assert {p.name for p in work.iterdir()} == {".tr-settle-weight", "bin"}


def test_journal_and_restart_journal_lookback_catch_early_intervening_activity(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Invocation-id matching refuses a failed startup even when it wrote no
    process lines (round 26 finding 1) without widening journal lookbacks, and
    a process already replaced before S - 5 minutes is excluded before shutdown
    completeness is checked so a lost final line cannot strand a restart
    (round 26 finding 2)."""
    assert not hasattr(gate, "JOURNAL_LOOKBACK_MS")
    assert not hasattr(gate, "RESTART_JOURNAL_LOOKBACK_MS")
    assert not hasattr(gate, "RESTART_JOURNAL_WINDOW_MS")

    # Removed CLI flags --journal-start and --restart-journal-start fail argparse.
    min_cli = [
        "--weight", "0", "--configured-weight", "0", "--scope", "hour",
        "--nodes", ",".join(NODES), "--edge-lb", "x", "--other-lb", "y", "--journal", "z",
    ]
    for removed_flag in ("--journal-start", "--restart-journal-start"):
        with pytest.raises(SystemExit) as exc_info:
            gate.main([*min_cli, removed_flag, "2026-12-22T09:51:00Z"])
        assert exc_info.value.code == 2
        cap_rem = capsys.readouterr()
        assert "unrecognized arguments" in cap_rem.err and removed_flag in cap_rem.err

    # Round 26 finding 1 exact case: pinned release starts at 09:54:45, fails a
    # secret read at 09:54:59 before creating its edge (zero process lines),
    # and systemd restarts it at 09:55:04 (missing from --journal). Process
    # p_second starts at 09:55:08 with its own invocation id and logs 110
    # passes with two at 150 ms after 90 earlier clean passes. Both ordinary
    # and closing --start 10:00 pools refuse p_second; the prescribed 11:00
    # pool catches the two slow passes among 110.
    t_0954_45 = gate.parse_utc_ms("2026-12-22T09:54:45Z")
    t_0955_04 = gate.parse_utc_ms("2026-12-22T09:55:04Z")
    t_0955_08 = gate.parse_utc_ms("2026-12-22T09:55:08Z")
    b_spec = "2026-12-22T11:20:00Z,2026-12-22T11:20:30Z"
    b0_ms = gate.parse_utc_ms("2026-12-22T11:20:00Z")
    b1_p_ms = gate.parse_utc_ms("2026-12-22T11:20:30Z") + 5 * MINUTE

    def make_finding1_journal(
        *,
        end_ms: int = END_MS,
        narrow_end_ms: int | None = None,
        compare_close: bool = False,
    ) -> list[dict[str, Any]]:
        n_end = end_ms if narrow_end_ms is None else narrow_end_ms
        p2 = [
            e
            for e in _steady_journal(
                0,
                0,
                start_ms=START_MS,
                end_ms=end_ms,
                narrow_start_ms=START_MS,
                narrow_end_ms=n_end,
                compare_close=compare_close,
            )
            if e["labels"]["compute.googleapis.com/resource_name"] == NODES[1]
        ]
        n0: list[dict[str, Any]] = [
            _start_pass_entry(NODES[0], "p_second", t_0955_08),
            _pass_entry(NODES[0], "p_second", t_0955_08, START_MS - 5_000, added={"le_5ms": 90}),
            _pass_entry(NODES[0], "p_second", t_0955_08, START_MS + 30_000, added={"le_5ms": 90}),
            _pass_entry(NODES[0], "p_second", t_0955_08, n_end - 30_000, added={"le_5ms": 198, "le_250ms": 2}),
            _pass_entry(NODES[0], "p_second", t_0955_08, end_ms + 30_000, added={"le_5ms": 198, "le_250ms": 2}),
            _settle_entry(NODES[0], "p_second", START_MS - 5_000, totals={"arrived": 90, "same": 90}),
            _settle_entry(NODES[0], "p_second", end_ms + 30_000, totals={"arrived": 200, "same": 200}),
        ]
        if compare_close:
            n0.append(
                _settle_entry(
                    NODES[0], "p_second", end_ms + 5 * MINUTE + 30_000, totals={"arrived": 200, "same": 200}
                )
            )
        return n0 + p2

    rj_failed_secret = [_systemd_start_entry(NODES[0], t_0954_45, release=TEST_RELEASE)]
    rc_ord, out_ord, err_ord = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=START_ISO,
        end=END_ISO,
        release=TEST_RELEASE,
        restart_journal=rj_failed_secret,
        edge_lb=[],
        other_lb=[],
        journal=make_finding1_journal(),
    )
    assert rc_ord == 2 and out_ord is None, err_ord
    assert NODES[0] in err_ord and "p_second" in err_ord

    rc_cl, out_cl, err_cl = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        configured_weight=5,
        closing=True,
        scope="pool",
        start=START_ISO,
        next_applied=b_spec,
        handoff=None,
        release=TEST_RELEASE,
        restart_journal=rj_failed_secret,
        edge_lb=[],
        other_lb=[],
        journal=make_finding1_journal(end_ms=b1_p_ms, narrow_end_ms=b0_ms, compare_close=True),
    )
    assert rc_cl == 2 and out_cl is None, err_cl
    assert NODES[0] in err_cl and "p_second" in err_cl

    p2_h11 = [
        e
        for e in _steady_journal(0, 0, start_ms=END_MS, end_ms=HOUR2_END_MS)
        if e["labels"]["compute.googleapis.com/resource_name"] == NODES[1]
    ]
    j_h11_miss = [
        _pass_entry(NODES[0], "p_second", t_0955_08, END_MS - 30_000, added={"le_5ms": 90}),
        _pass_entry(NODES[0], "p_second", t_0955_08, END_MS + 30_000, added={"le_5ms": 90}),
        _pass_entry(NODES[0], "p_second", t_0955_08, HOUR2_END_MS - 30_000, added={"le_5ms": 198, "le_250ms": 2}),
        _pass_entry(NODES[0], "p_second", t_0955_08, HOUR2_END_MS + 30_000, added={"le_5ms": 198, "le_250ms": 2}),
        _settle_entry(NODES[0], "p_second", END_MS - 30_000, totals={"arrived": 90, "same": 90}),
        _settle_entry(NODES[0], "p_second", HOUR2_END_MS + 30_000, totals={"arrived": 200, "same": 200}),
        *p2_h11,
    ]
    rj_h11 = [
        _systemd_start_entry(NODES[0], t_0954_45, release=TEST_RELEASE),
        _systemd_start_entry(NODES[0], t_0955_04, release=TEST_RELEASE, process="p_second"),
    ]
    rc_11_miss, out_11_miss, err_11_miss = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=HOUR2_ISO,
        end=HOUR2_END_ISO,
        release=TEST_RELEASE,
        restart_journal=rj_h11,
        edge_lb=[],
        other_lb=[],
        journal=j_h11_miss,
    )
    assert rc_11_miss == 1 and out_11_miss is not None, err_11_miss
    assert out_11_miss["gates"]["added"]["state"] == "missed"
    assert out_11_miss["totals"]["narrow_passes"] == 110
    assert out_11_miss["totals"]["narrow_over_100ms"] == 2

    # Round 26 finding 2 (decision 2): a process replaced before S - 5m whose
    # entries land at or after S - 5m (e.g., ingestion delay) is left out before
    # shutdown completeness is checked, even when it has settles last=1 without
    # a final pass total, pass last=1 without a final settles total, or neither.
    t_0954_57 = gate.parse_utc_ms("2026-12-22T09:54:57Z")
    t_0954_58 = gate.parse_utc_ms("2026-12-22T09:54:58Z")
    t_0954_59 = gate.parse_utc_ms("2026-12-22T09:54:59Z")
    t_0955_00 = START_MS - 5 * MINUTE
    t_0955_02 = t_0955_00 + 2_000
    ts_in_read = "2026-12-22T09:55:00.050Z"
    p2_rec = [
        e
        for e in _steady_journal(500, 500, start_ms=START_MS, end_ms=END_MS)
        if e["labels"]["compute.googleapis.com/resource_name"] == NODES[1]
    ]

    def make_pre_replaced_journal(
        old_entries: list[dict[str, Any]],
        *,
        rep_started_ms: int,
        rep_sys_in_journal: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        rep: list[dict[str, Any]] = [
            *([rep_sys_in_journal] if rep_sys_in_journal is not None else []),
            *(
                [_start_pass_entry(NODES[0], "p_recovered", rep_started_ms)]
                if rep_started_ms >= t_0955_00
                else []
            ),
            _pass_entry(NODES[0], "p_recovered", rep_started_ms, START_MS - 30_000, added={"le_5ms": 50}),
            _pass_entry(NODES[0], "p_recovered", rep_started_ms, START_MS + 30_000, added={"le_5ms": 50}),
            _pass_entry(NODES[0], "p_recovered", rep_started_ms, END_MS - 30_000, added={"le_5ms": 550}),
            _pass_entry(NODES[0], "p_recovered", rep_started_ms, END_MS + 30_000, added={"le_5ms": 550}),
            _settle_entry(NODES[0], "p_recovered", START_MS - 30_000, totals={"arrived": 50, "same": 50}),
            _settle_entry(NODES[0], "p_recovered", END_MS + 30_000, totals={"arrived": 550, "same": 550}),
        ]
        return [*old_entries, *rep, *p2_rec]

    old_modes = (
        (
            "lost_final_pass",
            [
                _pass_entry(NODES[0], "p_old", START_MS - 30 * MINUTE, t_0954_57, added={"le_5ms": 40}, timestamp=ts_in_read),
                _settle_entry(NODES[0], "p_old", t_0954_58, totals={"arrived": 40, "same": 40}, last=1, timestamp=ts_in_read),
            ],
        ),
        (
            "lost_final_settle",
            [
                _pass_entry(NODES[0], "p_old", START_MS - 30 * MINUTE, t_0954_58, added={"le_5ms": 40}, last=1, timestamp=ts_in_read),
                _settle_entry(NODES[0], "p_old", t_0954_57, totals={"arrived": 40, "same": 40}, timestamp=ts_in_read),
            ],
        ),
        (
            "unclean_no_last",
            [
                _pass_entry(NODES[0], "p_old", START_MS - 30 * MINUTE, t_0954_57, added={"le_5ms": 40}, timestamp=ts_in_read),
                _settle_entry(NODES[0], "p_old", t_0954_58, totals={"arrived": 40, "same": 40}, timestamp=ts_in_read),
            ],
        ),
    )
    for mode_lbl, old_entries in old_modes:
        # Replaced by p_recovered starting before S - 5m (09:54:59Z) and by
        # p_recovered whose systemd start was before S - 5m (09:54:59Z) with
        # started_ms at 09:55:02Z.
        for rep_lbl, rep_started_ms in (("started_before_5m", t_0954_59), ("sys_before_5m", t_0955_02)):
            rc_rec, out_rec, err_rec = _run_gate(
                tmp_path,
                capsys,
                weight=1,
                scope="pool",
                start=START_ISO,
                end=END_ISO,
                release=TEST_RELEASE,
                restart_journal=[_systemd_start_entry(NODES[0], t_0954_59, release=TEST_RELEASE, process="p_recovered")],
                edge_lb=[],
                other_lb=[],
                journal=make_pre_replaced_journal(old_entries, rep_started_ms=rep_started_ms),
            )
            assert rc_rec == 0 and out_rec is not None, (mode_lbl, rep_lbl, err_rec)

            # The pool's first hour reads the same journal. Given the pool's
            # --restart-journal it knows of the same replacement; without it, a
            # replacement whose systemd start is only there cannot be known.
            for hour_rj in ([_systemd_start_entry(NODES[0], t_0954_59, release=TEST_RELEASE, process="p_recovered")], None):
                rc_h1, out_h1, err_h1 = _run_gate(
                    tmp_path,
                    capsys,
                    weight=0,
                    scope="hour",
                    start=START_ISO,
                    end=END_ISO,
                    restart_journal=hour_rj,
                    edge_lb=[],
                    other_lb=[],
                    journal=make_pre_replaced_journal(old_entries, rep_started_ms=rep_started_ms),
                )
                if hour_rj is None and rep_lbl == "sys_before_5m":
                    assert rc_h1 == 2 and out_h1 is None, (mode_lbl, rep_lbl)
                else:
                    assert rc_h1 == 0 and out_h1 is not None, (mode_lbl, rep_lbl, err_h1)

    # Also accepted with --compare when p_old's pre-lookback settles line
    # appears in --compare (with last=1 or last=0) as well as --journal.
    for cmp_last in (1, 0):
        old_j = old_modes[0][1] if cmp_last == 1 else old_modes[2][1]
        cmp_with_pre_old = [
            _settle_entry(
                NODES[0], "p_old", t_0954_58, totals={"arrived": 40, "same": 40}, last=cmp_last, timestamp=ts_in_read
            ),
            _settle_entry(NODES[0], "p_recovered", START_MS - 30_000, totals={"arrived": 50, "same": 50}),
            _settle_entry(NODES[0], "p_recovered", END_MS + 5 * MINUTE + 30_000, totals={"arrived": 550, "same": 550}),
            _settle_entry(NODES[1], "p2", START_MS - 30_000, totals={"arrived": 100, "same": 100}),
            _settle_entry(NODES[1], "p2", END_MS + 5 * MINUTE + 30_000, totals={"arrived": 600, "same": 600}),
        ]
        rc_cmp_pre, out_cmp_pre, err_cmp_pre = _run_gate(
            tmp_path,
            capsys,
            weight=50,
            scope="hour",
            start=START_ISO,
            end=END_ISO,
            edge_lb=[],
            other_lb=[],
            journal=make_pre_replaced_journal(old_j, rep_started_ms=t_0954_59),
            compare=cmp_with_pre_old,
        )
        assert rc_cmp_pre == 0 and out_cmp_pre is not None, (cmp_last, err_cmp_pre)

    # Controls: if p_old was NOT replaced before S - 5m (replacement starts at
    # 09:55:02 with systemd start at 09:55:01 > S - 5m), or if p_old's own last
    # line is at exact S - 5m (09:55:00), lost final pass total still refuses.
    lost_pass_entries = old_modes[0][1]
    rc_late_rep, out_late_rep, err_late_rep = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        scope="hour",
        start=START_ISO,
        end=END_ISO,
        edge_lb=[],
        other_lb=[],
        journal=make_pre_replaced_journal(
            lost_pass_entries,
            rep_started_ms=t_0955_02,
            rep_sys_in_journal=_systemd_start_entry(NODES[0], t_0955_00 + 1_000, process="p_recovered"),
        ),
    )
    assert rc_late_rep == 2 and out_late_rep is None and "without final pass total" in err_late_rep

    old_at_floor = [
        _pass_entry(NODES[0], "p_old", START_MS - 30 * MINUTE, t_0954_57, added={"le_5ms": 40}, timestamp=ts_in_read),
        _settle_entry(NODES[0], "p_old", t_0955_00, totals={"arrived": 40, "same": 40}, last=1, timestamp=ts_in_read),
    ]
    rc_at_fl, out_at_fl, err_at_fl = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        scope="hour",
        start=START_ISO,
        end=END_ISO,
        edge_lb=[],
        other_lb=[],
        journal=make_pre_replaced_journal(
            old_at_floor,
            rep_started_ms=t_0955_02,
            rep_sys_in_journal=_systemd_start_entry(NODES[0], t_0955_00 + 1_000, process="p_recovered"),
        ),
    )
    assert rc_at_fl == 2 and out_at_fl is None and "without final pass total" in err_at_fl

    # Runbook queries use S - 5m and S - 65m defaults and omit removed flags.
    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    blocks = [textwrap.dedent(b) for b in re.findall(r"```bash\n(.*?)```", step5, flags=re.S)]
    journal_block = next(b for b in blocks if "fastpath edge settle pass total: " in b)
    restart_block = next(b for b in blocks if "$HOME/.tr-settle-weight/restart_journal.json" in b and "logging read" in b)
    assert 'timestamp>=\\"${J_START:-2026-12-22T09:55:00Z}\\"' in journal_block
    assert 'timestamp>=\\"${RESTART_START:-2026-12-22T08:55:00Z}\\"' in restart_block
    assert "--journal-start" not in step5
    assert "--restart-journal-start" not in step5


def test_pool_needs_a_serving_process_made_by_a_qualifying_start(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A start of the pinned release that failed before serving vouches for no
    other process: the pool wants a start that meets every bound and made a
    process that served in it, on ordinary and closing reads alike."""
    b_spec = "2026-12-22T11:20:00Z,2026-12-22T11:20:30Z"
    b0_ms = gate.parse_utc_ms("2026-12-22T11:20:00Z")
    b1_p_ms = gate.parse_utc_ms("2026-12-22T11:20:30Z") + 5 * MINUTE
    # p1 and p2 started at S - 10 minutes, before the read, so neither needs a
    # systemd line of its own.
    failed = _systemd_start_entry(NODES[0], START_MS - 7 * MINUTE)
    served = _systemd_start_entry(NODES[1], START_MS - 10 * MINUTE, process="p2")
    ramp_end_at_8 = f"{_ms_to_iso(START_MS - 14 * MINUTE)},{_ms_to_iso(START_MS - 13 * MINUTE)}"

    def read(restart_journal: list[dict[str, Any]], *, ramp: str | None = "AUTO", closing: bool = False) -> Any:
        if closing:
            return _run_gate(
                tmp_path,
                capsys,
                weight=1,
                configured_weight=5,
                closing=True,
                scope="pool",
                start=START_ISO,
                next_applied=b_spec,
                handoff=None,
                restart_journal=restart_journal,
                edge_lb=[],
                other_lb=[],
                journal=_steady_journal(500, 500, end_ms=b1_p_ms, narrow_end_ms=b0_ms, compare_close=True),
            )
        return _run_gate(
            tmp_path,
            capsys,
            weight=1,
            scope="pool",
            start=START_ISO,
            end=END_ISO,
            ramp=ramp,
            restart_journal=restart_journal,
            edge_lb=[],
            other_lb=[],
            journal=_steady_journal(500, 500),
        )

    for closing in (False, True):
        for restart_journal, want in (([failed], 2), ([served], 0), ([failed, served], 0)):
            rc, out, err = read(restart_journal, closing=closing)
            if want == 0:
                assert out is not None and rc != 2, (closing, err)
            else:
                assert rc == 2 and out is None and "no process that served" in err, (closing, err)

    # The start that made p2 is before the ramp's bound (09:52), the one that
    # meets it (09:53) served nothing: neither will do for the other.
    rc, out, err = read([failed, served], ramp=ramp_end_at_8)
    assert rc == 2 and out is None and "no process that served" in err, err


@pytest.mark.parametrize(("sys_at_ms", "want"), [
    (START_MS - 1, "between --start minus 5 minutes and --start"),
    (START_MS, "within pool span"),
    (START_MS + 100, "within pool span"),
    (END_MS - 1, "within pool span"),
])
def test_a_pool_is_held_to_systemds_start_of_a_process_too(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], sys_at_ms: int, want: str,
) -> None:
    """Another node's start qualifies the pool; this one's process matches its
    systemd start by invocation id, and says that it began before the pool."""
    qualifies = _systemd_start_entry(NODES[1], START_MS - 10 * MINUTE, process="p2")
    start = _systemd_start_entry(NODES[0], sys_at_ms, process="new_p")
    started_ms = START_MS - 100
    steady = [
        e for e in _steady_journal(500, 500) if e["labels"]["compute.googleapis.com/resource_name"] == NODES[1]
    ]
    old = [
        _pass_entry(NODES[0], "old_p", START_MS - 9 * MINUTE, started_ms, added={"le_5ms": 10}, last=1),
        _settle_entry(NODES[0], "old_p", started_ms, totals={"arrived": 10, "same": 10}, last=1),
    ]
    new = [
        _start_pass_entry(NODES[0], "new_p", started_ms),
        _pass_entry(NODES[0], "new_p", started_ms, END_MS - 30_000, added={"le_5ms": 500}),
        _pass_entry(NODES[0], "new_p", started_ms, END_MS + 30_000, added={"le_5ms": 500}),
        _settle_entry(NODES[0], "new_p", END_MS + 30_000, totals={"arrived": 500, "same": 500}),
    ]
    rc, out, err = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=START_ISO,
        end=END_ISO,
        restart_journal=[qualifies],
        edge_lb=[],
        other_lb=[],
        journal=[*steady, *old, start, *new],
    )
    assert rc == 2 and out is None and NODES[0] in err and want in err, err


def test_weight_zero_pool_enforces_way_back_and_runbook_passes_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every pool read, weight 0 included, requires --way-back PATH and refuses
    a --start or A0 before W0. After a 12:10 way back, a weight-0 10:00..11:00
    pool with earlier restart evidence is refused."""
    h12_iso = "2026-12-22T12:00:00Z"
    h13_iso = "2026-12-22T13:00:00Z"
    h14_iso = "2026-12-22T14:00:00Z"
    h12_ms = gate.parse_utc_ms(h12_iso)
    h13_ms = gate.parse_utc_ms(h13_iso)
    h14_ms = gate.parse_utc_ms(h14_iso)
    wb_1210_iso = "2026-12-22T12:10:00Z"
    wb_1210 = tmp_path / "wb_1210.txt"
    wb_1210.write_text(f"{wb_1210_iso}\n", encoding="utf-8")

    # Exact finding 3 case: after a 12:10 way back, weight-0 --start 10:00 --end 11:00
    # with the earlier release's 09:50 restart evidence is refused (exit 2).
    rc_old, out_old, err_old = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        scope="pool",
        start=START_ISO,
        end=END_ISO,
        ramp=None,
        way_back=wb_1210,
        restart_journal=[_systemd_start_entry(NODES[0], START_MS - 10 * MINUTE, release=OLD_RELEASE, process="p1")],
        release=OLD_RELEASE,
        edge_lb=[],
        other_lb=[],
        journal=_steady_journal(0, 0, start_ms=START_MS, end_ms=END_MS),
    )
    assert rc_old == 2 and out_old is None
    assert START_ISO in err_old and wb_1210_iso in err_old

    # Straddling 12:00..13:00 is refused; post-way-back 13:00..14:00 exits 0.
    rc_strad, out_strad, err_strad = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        scope="pool",
        start=h12_iso,
        end=h13_iso,
        ramp=None,
        way_back=wb_1210,
        edge_lb=[],
        other_lb=[],
        journal=_steady_journal(0, 0, start_ms=h12_ms, end_ms=h13_ms),
    )
    assert rc_strad == 2 and out_strad is None and h12_iso in err_strad and wb_1210_iso in err_strad

    rc_after, out_after, err_after = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        scope="pool",
        start=h13_iso,
        end=h14_iso,
        ramp=None,
        way_back=wb_1210,
        edge_lb=[],
        other_lb=[],
        journal=_steady_journal(0, 0, start_ms=h13_ms, end_ms=h14_ms),
    )
    assert rc_after == 0 and out_after is not None, err_after

    # Exact 1 ms boundary at weight 0: --start == W0 accepts, 1 ms before refuses.
    wb_1200 = tmp_path / "wb_1200.txt"
    wb_1200.write_text(f"{h12_iso}\n", encoding="utf-8")
    wb_1200_1ms = tmp_path / "wb_1200_1ms.txt"
    wb_1200_1ms.write_text("2026-12-22T12:00:00.001Z\n", encoding="utf-8")
    rc_eq, out_eq, err_eq = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        scope="pool",
        start=h12_iso,
        end=h13_iso,
        ramp=None,
        way_back=wb_1200,
        edge_lb=[],
        other_lb=[],
        journal=_steady_journal(0, 0, start_ms=h12_ms, end_ms=h13_ms),
    )
    assert rc_eq == 0 and out_eq is not None, err_eq

    rc_1ms, out_1ms, err_1ms = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        scope="pool",
        start=h12_iso,
        end=h13_iso,
        ramp=None,
        way_back=wb_1200_1ms,
        edge_lb=[],
        other_lb=[],
        journal=_steady_journal(0, 0, start_ms=h12_ms, end_ms=h13_ms),
    )
    assert rc_1ms == 2 and out_1ms is None and h12_iso in err_1ms and "2026-12-22T12:00:00.001Z" in err_1ms

    # Missing, empty, malformed, or unreadable --way-back on weight-0 pool is refused.
    bad_wb = tmp_path / "bad_w0_wb.txt"
    bad_wb.write_text("not-a-timestamp\n", encoding="utf-8")
    for bad_arg in (None, "", bad_wb):
        rc_b, out_b, err_b = _run_gate(
            tmp_path,
            capsys,
            weight=0,
            scope="pool",
            start=h13_iso,
            end=h14_iso,
            ramp=None,
            way_back=bad_arg,
            edge_lb=[],
            other_lb=[],
            journal=_steady_journal(0, 0, start_ms=h13_ms, end_ms=h14_ms),
        )
        assert rc_b == 2 and out_b is None and "--way-back" in err_b, (bad_arg, err_b)

    # Positive-weight pool also refuses --start < W0 and --applied A0 < W0 even
    # when --ramp R0 is after W0.
    ramp_after = "2026-12-22T12:20:00Z,2026-12-22T12:20:30Z"
    rc_pos_st, out_pos_st, err_pos_st = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=START_ISO,
        end=END_ISO,
        ramp=ramp_after,
        way_back=wb_1210,
        edge_lb=[],
        other_lb=[],
        journal=_steady_journal(500, 500, start_ms=START_MS, end_ms=END_MS),
    )
    assert rc_pos_st == 2 and out_pos_st is None and START_ISO in err_pos_st and wb_1210_iso in err_pos_st

    rc_pos_ap, out_pos_ap, err_pos_ap = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        scope="pool",
        applied="2026-12-22T12:05:00Z,2026-12-22T12:05:30Z",
        end=h13_iso,
        handoff="5,2026-12-22T12:05:00Z,2026-12-22T12:05:30Z",
        previous_end="2026-12-22T12:10:30Z",
        ramp=ramp_after,
        way_back=wb_1210,
        edge_lb=[],
        other_lb=[],
        journal=_steady_journal(
            500,
            500,
            start_ms=gate.parse_utc_ms("2026-12-22T12:05:00Z"),
            end_ms=h13_ms,
            narrow_start_ms=gate.parse_utc_ms("2026-12-22T12:10:30Z"),
            narrow_end_ms=h13_ms,
        ),
    )
    assert rc_pos_ap == 2 and out_pos_ap is None
    assert "2026-12-22T12:05:00Z" in err_pos_ap and wb_1210_iso in err_pos_ap

    # Runbook documents and passes --way-back on weight-zero pool reads; run the
    # adapted weight-0 pool command from the repository root.
    bash = shutil.which("bash") or "/bin/bash"
    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    flat5 = " ".join(step5.split())
    assert (
        'always passes `--way-back "$HOME/.tr-settle-weight/way_back.txt"` at every weight, '
        'weight `0` included'
    ) in flat5
    assert (
        'omit `ramp.txt` and `--ramp` on a weight-zero pool read while keeping '
        '`--way-back "$HOME/.tr-settle-weight/way_back.txt"`'
    ) in flat5

    blocks = [textwrap.dedent(b) for b in re.findall(r"```bash\n(.*?)```", step5, flags=re.S)]
    pool_block = next(b for b in blocks if "settle_weight_gate.py" in b and "--handoff" in b and "--closing" not in b)
    assert '--way-back "$HOME/.tr-settle-weight/way_back.txt"' in pool_block

    # Follow the runbook's instructions for a weight-zero restarted pool read:
    # omit ramp.txt/--ramp/prev_end/handoff, substitute --start/--restart-journal/
    # --release, and keep --way-back verbatim.
    w0_pool_cmd = (
        pool_block.replace('  applied="${APPLIED:-2026-12-22T11:20:00Z,2026-12-22T11:20:30Z}"\n', "")
        .replace('  prev_end="$(cat "$HOME/.tr-settle-weight/last_pool_end.txt")" || exit 1\n', "")
        .replace('  handoff="$(cat "$HOME/.tr-settle-weight/handoff.txt")" || exit 1\n', "")
        .replace('  test -f "$HOME/.tr-settle-weight/ramp.txt" && test -r "$HOME/.tr-settle-weight/ramp.txt" || exit 1\n', "")
        .replace(
            '    --applied "$applied" \\\n',
            '    --start "$POOL_START" \\\n'
            '    --restart-journal "$HOME/.tr-settle-weight/restart_journal.json" \\\n'
            f'    --release "{TEST_RELEASE}" \\\n',
        )
        .replace('    --previous-end "$prev_end" \\\n', "")
        .replace('    --handoff "$handoff" \\\n', "")
        .replace('    --ramp "$(cat "$HOME/.tr-settle-weight/ramp.txt")" \\\n', "")
    )
    assert '--way-back "$HOME/.tr-settle-weight/way_back.txt"' in w0_pool_cmd

    work = tmp_path / "rb_w0_pool"
    work.mkdir()
    state = work / ".tr-settle-weight"
    state.mkdir()
    sbin = work / "bin"
    sbin.mkdir()
    (sbin / "python3").symlink_to(sys.executable)
    (state / "configured_weight.txt").write_text("0\n", encoding="utf-8")
    (state / "way_back.txt").write_text(f"{wb_1210_iso}\n", encoding="utf-8")
    for h_iso in (START_ISO, h13_iso):
        tag = h_iso.replace(":", "")
        (state / f"edge_lb_{tag}.json").write_text(
            json.dumps(_wrap_lb(h_iso, [], backend=gate.EDGE_BACKEND)), encoding="utf-8"
        )
        (state / f"other_lb_{tag}.json").write_text(
            json.dumps(_wrap_lb(h_iso, [], backend=gate.OTHER_BACKEND)), encoding="utf-8"
        )
    env = {**os.environ, "HOME": str(work), "PATH": f"{sbin}:{os.environ['PATH']}", "WEIGHT": "0"}

    # Pre-way-back 10:00..11:00 pool is refused.
    (state / "last_hour_end.txt").write_text(f"{END_ISO}\n", encoding="utf-8")
    (state / "journal.json").write_text(json.dumps(_steady_journal(0, 0)), encoding="utf-8")
    (state / "restart_journal.json").write_text(
        json.dumps([_systemd_start_entry(NODES[0], START_MS - 10 * MINUTE, release=TEST_RELEASE, process="p1")]),
        encoding="utf-8",
    )
    res_w0_ref = subprocess.run(  # noqa: S603
        [bash, "-c", w0_pool_cmd],
        cwd=ROOT,
        env={
            **env,
            "HOURS": START_ISO,
            "POOL_START": START_ISO,
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_w0_ref.returncode == 2 and res_w0_ref.stdout == ""
    assert START_ISO in res_w0_ref.stderr and wb_1210_iso in res_w0_ref.stderr

    # Post-way-back 13:00..14:00 pool passes.
    (state / "last_hour_end.txt").write_text(f"{h14_iso}\n", encoding="utf-8")
    (state / "journal.json").write_text(
        json.dumps(_steady_journal(0, 0, start_ms=h13_ms, end_ms=h14_ms)), encoding="utf-8"
    )
    (state / "restart_journal.json").write_text(
        json.dumps([_systemd_start_entry(NODES[0], h13_ms - 10 * MINUTE, release=TEST_RELEASE, process="p1")]),
        encoding="utf-8",
    )
    res_w0_ok = subprocess.run(  # noqa: S603
        [bash, "-c", w0_pool_cmd],
        cwd=ROOT,
        env={
            **env,
            "HOURS": h13_iso,
            "POOL_START": h13_iso,
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_w0_ok.returncode == 0, res_w0_ok.stdout + res_w0_ok.stderr


def test_node_replacement_waits_for_retiring_starts_to_age_out_of_restart_window(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """When a node is replaced under a new name, restarting a serving node once
    the retiring node has drained, is removed, and has written its last line
    (with no 64-minute wait) lets the fresh --start pool pass even when the
    retiring node has starts or lines before S - 5 minutes, while any line of
    the retiring node at or after S - 5 minutes refuses the read."""
    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    edge_on = doc[doc.index("## Turning the edge on") : doc.index("## Raising the edge route weight")]
    flat5 = " ".join(step5.split())
    flat_edge_on = " ".join(edge_on.split())
    assert "64-minute" not in flat5 and "64 minutes" not in flat5
    assert "64-minute" not in flat_edge_on and "64 minutes" not in flat_edge_on
    assert "only once the retired node has written its last line" in flat5
    assert "only once the retired node has written its last line" in flat_edge_on

    # Round 26 finding 3 exact case: node 19 started at 08:00 (or even 09:58
    # inside 11:00's restart journal), finishes draining at 10:51:30, and
    # serving node 20 restarts at 10:54. The 11:00 pool passes even when node
    # 19's < 10:55 lines appear in --restart-journal, --journal, or --compare.
    node19 = "tr-fastpath-19"
    node20 = "tr-fastpath-20"
    node21 = "tr-fastpath-21"
    t_0958 = gate.parse_utc_ms("2026-12-22T09:58:00Z")
    t_1051_30 = gate.parse_utc_ms("2026-12-22T10:51:30Z")
    t_1054 = gate.parse_utc_ms("2026-12-22T10:54:00Z")
    t_1055 = END_MS - 5 * MINUTE  # 10:55:00Z (S - 5m for S = 11:00)

    def pair_journal(s_ms: int, e_ms: int, p20_started: int) -> list[dict[str, Any]]:
        p21_started = START_MS - 60 * MINUTE
        return [
            _pass_entry(node20, "p20", p20_started, s_ms - 30_000, added={"le_5ms": 100}),
            _pass_entry(node20, "p20", p20_started, s_ms + 30_000, added={"le_5ms": 100}),
            _pass_entry(node20, "p20", p20_started, e_ms - 30_000, added={"le_5ms": 600}),
            _pass_entry(node20, "p20", p20_started, e_ms + 30_000, added={"le_5ms": 600}),
            _settle_entry(node20, "p20", s_ms - 30_000, totals={"arrived": 100, "same": 100}),
            _settle_entry(node20, "p20", e_ms + 30_000, totals={"arrived": 600, "same": 600}),
            _pass_entry(node21, "p21", p21_started, s_ms - 30_000, added={"le_5ms": 100}),
            _pass_entry(node21, "p21", p21_started, s_ms + 30_000, added={"le_5ms": 100}),
            _pass_entry(node21, "p21", p21_started, e_ms - 30_000, added={"le_5ms": 600}),
            _pass_entry(node21, "p21", p21_started, e_ms + 30_000, added={"le_5ms": 600}),
            _settle_entry(node21, "p21", s_ms - 30_000, totals={"arrived": 100, "same": 100}),
            _settle_entry(node21, "p21", e_ms + 30_000, totals={"arrived": 600, "same": 600}),
        ]

    n19_drain_pre = [
        _pass_entry(node19, "p19", START_MS - 120 * MINUTE, t_1051_30, added={"le_5ms": 100}, last=1),
        _settle_entry(node19, "p19", t_1051_30, totals={"arrived": 100, "same": 100}, last=1),
    ]
    base_11_j = pair_journal(END_MS, HOUR2_END_MS, t_1054 + 5_000)
    base_11_cmp = [
        _settle_entry(node20, "p20", END_MS - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(node20, "p20", HOUR2_END_MS + 5 * MINUTE + 30_000, totals={"arrived": 600, "same": 600}),
        _settle_entry(node21, "p21", END_MS - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(node21, "p21", HOUR2_END_MS + 5 * MINUTE + 30_000, totals={"arrived": 600, "same": 600}),
    ]
    rj_11_with_n19 = [
        _systemd_start_entry(node19, t_0958, release=TEST_RELEASE),
        _systemd_start_entry(node20, t_1054, release=TEST_RELEASE, process="p20"),
    ]

    # Passes when node 19's last activity is at 10:51:30 (or even 10:54:59.999999999Z,
    # 1 ns before 10:55:00Z), across --restart-journal, --journal, and --compare.
    rc_11_ok, out_11_ok, err_11_ok = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=HOUR2_ISO,
        end=HOUR2_END_ISO,
        nodes=f"{node20},{node21}",
        restart_journal=rj_11_with_n19,
        edge_lb=[],
        other_lb=[],
        journal=n19_drain_pre + base_11_j,
        compare=[
            _settle_entry(node19, "p19", t_1051_30, totals={"arrived": 100, "same": 100}, last=1),
            *base_11_cmp,
        ],
    )
    assert rc_11_ok == 0 and out_11_ok is not None, err_11_ok

    # Exact 1 ns boundary at S - 5m (10:55:00Z) on --journal, --compare, and
    # --restart-journal: 10:54:59.999999999Z passes (even with garbage payload),
    # while 10:55:00Z refuses naming node 19 and --nodes.
    n19_1ns_before = {
        "insertId": _next_id("n19-pre"),
        "timestamp": "2026-12-22T10:54:59.999999999Z",
        "labels": {"compute.googleapis.com/resource_name": node19},
        "jsonPayload": {"MESSAGE": "retired node garbage line"},
    }
    rc_1ns_ok, out_1ns_ok, err_1ns_ok = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=HOUR2_ISO,
        end=HOUR2_END_ISO,
        nodes=f"{node20},{node21}",
        restart_journal=[n19_1ns_before, _systemd_start_entry(node20, t_1054, release=TEST_RELEASE, process="p20")],
        edge_lb=[],
        other_lb=[],
        journal=[{**n19_1ns_before, "insertId": _next_id("n19-j")}, *base_11_j],
        compare=[{**n19_1ns_before, "insertId": _next_id("n19-c")}, *base_11_cmp],
    )
    assert rc_1ns_ok == 0 and out_1ns_ok is not None, err_1ns_ok

    for where, extra_rj, extra_j, extra_c in (
        ("restart_journal", [_systemd_start_entry(node19, t_1055)], [], []),
        ("journal", [], [_pass_entry(node19, "p19", START_MS - 120 * MINUTE, t_1055, added={"le_5ms": 100}, last=1)], []),
        ("compare", [], [], [_settle_entry(node19, "p19", t_1055, totals={"arrived": 100, "same": 100}, last=1)]),
    ):
        rc_at, out_at, err_at = _run_gate(
            tmp_path,
            capsys,
            weight=1,
            scope="pool",
            start=HOUR2_ISO,
            end=HOUR2_END_ISO,
            nodes=f"{node20},{node21}",
            restart_journal=[*extra_rj, _systemd_start_entry(node20, t_1054, release=TEST_RELEASE, process="p20")],
            edge_lb=[],
            other_lb=[],
            journal=[*extra_j, *base_11_j],
            compare=[*extra_c, *base_11_cmp],
        )
        assert rc_at == 2 and out_at is None and node19 in err_at and "--nodes" in err_at, (where, err_at)


def test_closing_tail_unclean_death_names_the_way_back(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """When a process writes its pass close at 11:25:45 after a 11:25:30 closing
    end and dies at 11:26 without last=1 before its 11:30:30 comparison close,
    the closing read refuses and names the way back, as the runbook does: with
    no handoff from that read, no later weight can be read."""
    a0_iso = "2026-12-22T10:20:00Z"
    a1_iso = "2026-12-22T10:20:30Z"
    a_spec = f"{a0_iso},{a1_iso}"
    a0_ms = gate.parse_utc_ms(a0_iso)
    a1_p_ms = gate.parse_utc_ms(a1_iso) + 5 * MINUTE
    a1_p_iso = gate.format_utc_ms(a1_p_ms)
    a_handoff = f"5,{a_spec}"

    b0_iso = "2026-12-22T11:20:00Z"
    b1_iso = "2026-12-22T11:20:30Z"
    b_spec = f"{b0_iso},{b1_iso}"
    b0_ms = gate.parse_utc_ms(b0_iso)
    b1_p_ms = gate.parse_utc_ms(b1_iso) + 5 * MINUTE  # 11:25:30Z
    t_1125_45 = gate.parse_utc_ms("2026-12-22T11:25:45Z")
    t_1126_00 = gate.parse_utc_ms("2026-12-22T11:26:00Z")
    t_1126_05 = gate.parse_utc_ms("2026-12-22T11:26:05Z")
    t_1126_10 = gate.parse_utc_ms("2026-12-22T11:26:10Z")
    t_1131_00 = gate.parse_utc_ms("2026-12-22T11:31:00Z")
    started = a0_ms - 30 * MINUTE

    p2_close = [
        e
        for e in _steady_journal(
            250,
            250,
            start_ms=a0_ms,
            end_ms=b1_p_ms,
            narrow_start_ms=a1_p_ms,
            narrow_end_ms=b0_ms,
            compare_close=True,
        )
        if e["labels"]["compute.googleapis.com/resource_name"] == NODES[1]
    ]
    p1_before_death = [
        _pass_entry(NODES[0], "p1", started, a0_ms - 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "p1", started, a1_p_ms + 30_000, added={"le_5ms": 100}),
        _pass_entry(NODES[0], "p1", started, b0_ms - 30_000, added={"le_5ms": 350}),
        _pass_entry(NODES[0], "p1", started, t_1125_45, added={"le_5ms": 350}),
        _settle_entry(NODES[0], "p1", a0_ms - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "p1", t_1125_45, totals={"arrived": 350, "same": 350}),
    ]
    tail_replacement = [
        _systemd_start_entry(NODES[0], t_1126_05, release=TEST_RELEASE, process="p1_new"),
        _start_pass_entry(NODES[0], "p1_new", t_1126_10),
        _pass_entry(NODES[0], "p1_new", t_1126_10, t_1131_00, added={"le_5ms": 50}),
        _settle_entry(NODES[0], "p1_new", t_1131_00, totals={"arrived": 50, "same": 50}),
    ]

    # Case 1: p1 died at 11:26 without last=1 and was replaced in the closing
    # tail (11:26:05 systemd start, 11:26:10 p1_new). Both --journal-only and
    # --compare closing reads refuse naming permanent incompleteness and recovery.
    j_replaced = p1_before_death + tail_replacement + p2_close
    rc_rep, out_rep, err_rep = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        configured_weight=50,
        closing=True,
        scope="pool",
        applied=a_spec,
        next_applied=b_spec,
        previous_end=a1_p_iso,
        handoff=a_handoff,
        edge_lb=[],
        other_lb=[],
        journal=j_replaced,
        compare=None,
    )
    assert rc_rep == 2 and out_rep is None
    for phrase in (
        "p1",
        NODES[0],
        "E + 5 minutes",
        "last=1",
        "closing read can never complete",
        "once why it stopped is known, take the way back, runbook step 6, and ramp again from weight 1",
    ):
        assert phrase in err_rep, (phrase, err_rep)

    j_replaced_3m = [
        e for e in j_replaced if gate.parse_utc_ms(e["timestamp"]) <= b1_p_ms + 3 * MINUTE
    ]
    cmp_replaced = [
        _settle_entry(NODES[0], "p1", a0_ms - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[0], "p1", t_1125_45, totals={"arrived": 350, "same": 350}),
        _settle_entry(NODES[0], "p1_new", t_1131_00, totals={"arrived": 50, "same": 50}),
        _settle_entry(NODES[1], "p2", a0_ms - 30_000, totals={"arrived": 100, "same": 100}),
        _settle_entry(NODES[1], "p2", t_1131_00, totals={"arrived": 350, "same": 350}),
    ]
    rc_cmp_rep, out_cmp_rep, err_cmp_rep = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        configured_weight=50,
        closing=True,
        scope="pool",
        applied=a_spec,
        next_applied=b_spec,
        previous_end=a1_p_iso,
        handoff=a_handoff,
        edge_lb=[],
        other_lb=[],
        journal=j_replaced_3m,
        compare=cmp_replaced,
    )
    assert rc_cmp_rep == 2 and out_cmp_rep is None
    assert NODES[0] in err_cmp_rep and "p1 ended in the closing tail" in err_cmp_rep
    assert "closing read can never complete" in err_cmp_rep
    assert "take the way back, runbook step 6, and ramp again from weight 1" in err_cmp_rep

    # Case 2: p1 died at 11:26 without last=1 and no replacement process has
    # logged yet. Closing read still refuses naming the recovery.
    j_unreplaced = p1_before_death + p2_close
    rc_unrep, out_unrep, err_unrep = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        configured_weight=50,
        closing=True,
        scope="pool",
        applied=a_spec,
        next_applied=b_spec,
        previous_end=a1_p_iso,
        handoff=a_handoff,
        edge_lb=[],
        other_lb=[],
        journal=j_unreplaced,
        compare=None,
    )
    assert rc_unrep == 2 and out_unrep is None
    assert "closing read can never complete" in err_unrep
    assert "take the way back, runbook step 6, and ramp again from weight 1" in err_unrep

    # Case 3 (control): a clean stop with last=1 at 11:26:00 before the tail
    # restart completes the closing read with exit 0.
    j_clean_stop = [
        *p1_before_death,
        _pass_entry(NODES[0], "p1", started, t_1126_00, added={"le_5ms": 350}, last=1),
        _settle_entry(NODES[0], "p1", t_1126_00, totals={"arrived": 350, "same": 350}, last=1),
        *tail_replacement,
        *p2_close,
    ]
    rc_clean, out_clean, err_clean = _run_gate(
        tmp_path,
        capsys,
        weight=5,
        configured_weight=50,
        closing=True,
        scope="pool",
        applied=a_spec,
        next_applied=b_spec,
        previous_end=a1_p_iso,
        handoff=a_handoff,
        edge_lb=[],
        other_lb=[],
        journal=j_clean_stop,
        compare=None,
    )
    assert rc_clean == 0 and out_clean is not None, err_clean

    # Case 4: the runbook's step 5 recovery text covers permanent closing-tail
    # incompleteness and names the way back.
    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    flat5 = " ".join(step5.split())
    assert (
        "A closing read that can never complete, because a process ended in the closing tail "
        "without a `last=1` line before writing the comparison close at or after `E + 5 minutes`, "
        "is recovered as a restart within its span is: once why it stopped is known, take the way "
        "back (step 6) and ramp again from weight `1`."
    ) in flat5


def test_invocation_id_validation_and_uniqueness_across_all_reads(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every systemd start line carries a 32-char lowercase hex INVOCATION_ID,
    and every pass total, settle total, and settle_differs line carries a
    32-char lowercase hex _SYSTEMD_INVOCATION_ID. Missing, malformed, shared
    across two processes, changed within one process, or duplicated across two
    starts all refuse the read."""
    clean_j = _steady_journal(500, 500)
    clean_cmp = _steady_compare()
    bad_ids: tuple[Any, ...] = (
        None,
        "",
        123,
        "a" * 31,
        "a" * 33,
        "A" * 32,
        "g" + "a" * 31,
    )

    # Malformed or missing INVOCATION_ID in --restart-journal and --journal.
    for bad in bad_ids:
        bad_rj = _systemd_start_entry(NODES[0], START_MS - 10 * MINUTE, invocation_id=bad)
        if bad is None:
            bad_rj = {**bad_rj, "jsonPayload": {k: v for k, v in bad_rj["jsonPayload"].items() if k != "INVOCATION_ID"}}
        rc_rj, out_rj, err_rj = _run_gate(
            tmp_path,
            capsys,
            weight=1,
            scope="pool",
            start=START_ISO,
            end=END_ISO,
            restart_journal=[bad_rj],
            edge_lb=[],
            other_lb=[],
            journal=clean_j,
        )
        assert rc_rj == 2 and out_rj is None and "INVOCATION_ID" in err_rj, (bad, err_rj)

        bad_j_start = _systemd_start_entry(NODES[0], END_MS + 10_000, invocation_id=bad)
        if bad is None:
            bad_j_start = {
                **bad_j_start,
                "jsonPayload": {k: v for k, v in bad_j_start["jsonPayload"].items() if k != "INVOCATION_ID"},
            }
        rc_js, out_js, err_js = _run_gate(
            tmp_path,
            capsys,
            weight=0,
            scope="hour",
            edge_lb=[],
            other_lb=[],
            journal=[*clean_j, bad_j_start],
        )
        assert rc_js == 2 and out_js is None and "INVOCATION_ID" in err_js, (bad, err_js)

    # Malformed or missing _SYSTEMD_INVOCATION_ID on pass, settle, and
    # settle_differs lines in --journal and --compare.
    for bad in bad_ids:
        for idx, kind in ((0, "j_pass"), (4, "j_settle")):
            mod_j = list(clean_j)
            payload = dict(mod_j[idx]["jsonPayload"])
            if bad is None:
                payload.pop("_SYSTEMD_INVOCATION_ID", None)
            else:
                payload["_SYSTEMD_INVOCATION_ID"] = bad
            mod_j[idx] = {**mod_j[idx], "jsonPayload": payload}
            rc, out, err = _run_gate(tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=mod_j)
            assert rc == 2 and out is None and "_SYSTEMD_INVOCATION_ID" in err, (kind, bad, err)

        diff_j = _differs_entry(NODES[0], START_MS - 1_000)
        d_payload = dict(diff_j["jsonPayload"])
        if bad is None:
            d_payload.pop("_SYSTEMD_INVOCATION_ID", None)
        else:
            d_payload["_SYSTEMD_INVOCATION_ID"] = bad
        diff_j = {**diff_j, "jsonPayload": d_payload}
        rc_dj, out_dj, err_dj = _run_gate(
            tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=[*clean_j, diff_j]
        )
        assert rc_dj == 2 and out_dj is None and "_SYSTEMD_INVOCATION_ID" in err_dj, (bad, err_dj)

        mod_c = list(clean_cmp)
        c_payload = dict(mod_c[0]["jsonPayload"])
        if bad is None:
            c_payload.pop("_SYSTEMD_INVOCATION_ID", None)
        else:
            c_payload["_SYSTEMD_INVOCATION_ID"] = bad
        mod_c[0] = {**mod_c[0], "jsonPayload": c_payload}
        rc_c, out_c, err_c = _run_gate(
            tmp_path, capsys, weight=50, scope="hour", edge_lb=[], other_lb=[], journal=clean_j, compare=mod_c
        )
        assert rc_c == 2 and out_c is None and "_SYSTEMD_INVOCATION_ID" in err_c, (bad, err_c)

        rc_dc, out_dc, err_dc = _run_gate(
            tmp_path,
            capsys,
            weight=50,
            scope="hour",
            edge_lb=[],
            other_lb=[],
            journal=clean_j,
            compare=[*clean_cmp, diff_j],
        )
        assert rc_dc == 2 and out_dc is None and "_SYSTEMD_INVOCATION_ID" in err_dc, (bad, err_dc)

    # Two different processes sharing one _SYSTEMD_INVOCATION_ID (across nodes
    # in --journal, or across --journal and --compare) are refused.
    shared = _invocation_id(NODES[0], "p1")
    dup_proc_j = [
        {**e, "jsonPayload": {**e["jsonPayload"], "_SYSTEMD_INVOCATION_ID": shared}}
        if "process=p2 " in e["jsonPayload"]["MESSAGE"]
        else e
        for e in clean_j
    ]
    rc_dp, out_dp, err_dp = _run_gate(
        tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=dup_proc_j
    )
    assert rc_dp == 2 and out_dp is None and "share _SYSTEMD_INVOCATION_ID" in err_dp

    dup_proc_cmp = [
        *clean_cmp,
        _settle_entry(NODES[0], "p_ghost", START_MS - 30_000, totals={"arrived": 1, "same": 1}, last=1, invocation_id=shared),
    ]
    rc_dpc, out_dpc, err_dpc = _run_gate(
        tmp_path, capsys, weight=50, scope="hour", edge_lb=[], other_lb=[], journal=clean_j, compare=dup_proc_cmp
    )
    assert rc_dpc == 2 and out_dpc is None and "share _SYSTEMD_INVOCATION_ID" in err_dpc

    # One process changing _SYSTEMD_INVOCATION_ID within pass totals, within
    # settle totals, between pass and settle, or between --journal and --compare.
    other_id = _next_invocation_id()
    for label, idx in (("pass_changes", 1), ("settle_changes", 5)):
        chg_j = list(clean_j)
        chg_j[idx] = {**chg_j[idx], "jsonPayload": {**chg_j[idx]["jsonPayload"], "_SYSTEMD_INVOCATION_ID": other_id}}
        rc_ch, out_ch, err_ch = _run_gate(
            tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=chg_j
        )
        assert rc_ch == 2 and out_ch is None and "_SYSTEMD_INVOCATION_ID" in err_ch, (label, err_ch)

    cross_j = [
        {**e, "jsonPayload": {**e["jsonPayload"], "_SYSTEMD_INVOCATION_ID": other_id}}
        if "edge settles total" in e["jsonPayload"]["MESSAGE"] and "process=p1 " in e["jsonPayload"]["MESSAGE"]
        else e
        for e in clean_j
    ]
    rc_xs, out_xs, err_xs = _run_gate(
        tmp_path, capsys, weight=0, scope="hour", edge_lb=[], other_lb=[], journal=cross_j
    )
    assert rc_xs == 2 and out_xs is None and "differs between comparison totals and pass totals" in err_xs

    chg_cmp = [
        {**e, "jsonPayload": {**e["jsonPayload"], "_SYSTEMD_INVOCATION_ID": other_id}}
        if "process=p1 " in e["jsonPayload"]["MESSAGE"]
        else e
        for e in clean_cmp
    ]
    rc_cc, out_cc, err_cc = _run_gate(
        tmp_path, capsys, weight=50, scope="hour", edge_lb=[], other_lb=[], journal=clean_j, compare=chg_cmp
    )
    assert rc_cc == 2 and out_cc is None and "differs between --journal and --compare" in err_cc

    # Duplicate INVOCATION_ID across two systemd starts (within --restart-journal,
    # within --journal, or conflicting across --journal and --restart-journal).
    dup_start_id = _next_invocation_id()
    rc_drj, out_drj, err_drj = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=START_ISO,
        end=END_ISO,
        restart_journal=[
            _systemd_start_entry(NODES[0], START_MS - 15 * MINUTE, invocation_id=dup_start_id),
            _systemd_start_entry(NODES[0], START_MS - 10 * MINUTE, invocation_id=dup_start_id),
        ],
        edge_lb=[],
        other_lb=[],
        journal=clean_j,
    )
    assert rc_drj == 2 and out_drj is None and "duplicate restart journal INVOCATION_ID" in err_drj

    rc_dj_s, out_dj_s, err_dj_s = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        scope="hour",
        edge_lb=[],
        other_lb=[],
        journal=[
            *clean_j,
            _systemd_start_entry(NODES[0], END_MS + 10_000, invocation_id=dup_start_id),
            _systemd_start_entry(NODES[1], END_MS + 20_000, invocation_id=dup_start_id),
        ],
    )
    assert rc_dj_s == 2 and out_dj_s is None and "duplicate journal INVOCATION_ID" in err_dj_s

    # Same INVOCATION_ID at S - 5m with different text/timestamp between
    # --journal and --restart-journal is refused.
    s_minus_5m = START_MS - 5 * MINUTE
    rc_conf, out_conf, err_conf = _run_gate(
        tmp_path,
        capsys,
        weight=1,
        scope="pool",
        start=START_ISO,
        end=END_ISO,
        restart_journal=[_systemd_start_entry(NODES[0], s_minus_5m, release=TEST_RELEASE, invocation_id=dup_start_id)],
        edge_lb=[],
        other_lb=[],
        journal=[
            *clean_j,
            _systemd_start_entry(NODES[0], s_minus_5m, release=OLD_RELEASE, invocation_id=dup_start_id),
        ],
    )
    assert rc_conf == 2 and out_conf is None and "differs between --journal and --restart-journal" in err_conf

    # settle_differs on another node sharing p1's invocation id is refused.
    rc_dn, out_dn, err_dn = _run_gate(
        tmp_path,
        capsys,
        weight=0,
        scope="hour",
        edge_lb=[],
        other_lb=[],
        journal=[*clean_j, _differs_entry(NODES[1], START_MS - 1_000, invocation_id=shared)],
    )
    assert rc_dn == 2 and out_dn is None and "shares invocation id" in err_dn

    rc_dnc, out_dnc, err_dnc = _run_gate(
        tmp_path,
        capsys,
        weight=50,
        scope="hour",
        edge_lb=[],
        other_lb=[],
        journal=clean_j,
        compare=[*clean_cmp, _differs_entry(NODES[1], START_MS - 1_000, invocation_id=shared)],
    )
    assert rc_dnc == 2 and out_dnc is None and "shares invocation id" in err_dnc


def test_rollback_and_url_map_refresh_invalidate_configured_weight(tmp_path: Path) -> None:
    """Round 26 finding 4: step 6 removes configured_weight.txt so a post-rollback
    hourly read fails closed until the URL map is read again, and the URL-map
    read block removes the old configured_weight.txt before reading so a failed
    refresh leaves none and stops the next read."""
    bash = shutil.which("bash") or "/bin/bash"
    doc = RUNBOOK.read_text(encoding="utf-8")
    step5 = doc[doc.index("### 5. Steps of the weight") : doc.index("### 6. The way back")]
    step6 = doc[doc.index("### 6. The way back") : doc.index("## Turning the edge policy")]
    step5_blocks = [textwrap.dedent(b) for b in re.findall(r"```bash\n(.*?)```", step5, flags=re.S)]
    step6_blocks = [textwrap.dedent(b) for b in re.findall(r"```bash\n(.*?)```", step6, flags=re.S)]

    weight_block = next(b for b in step5_blocks if "url-maps describe trusted-router-control-map" in b)
    hour_block = next(b for b in step5_blocks if "settle_weight_gate.py" in b and "--scope hour" in b)
    way_back_block = next(b for b in step6_blocks if "$HOME/.tr-settle-weight/configured_weight.txt" in b)

    assert 'rm -f "$HOME/.tr-settle-weight/configured_weight.txt" || exit 1' in weight_block
    assert weight_block.index('rm -f "$HOME/.tr-settle-weight/configured_weight.txt"') < weight_block.index(
        "gcloud compute url-maps describe"
    )
    assert '"$HOME/.tr-settle-weight/configured_weight.txt"' in way_back_block

    work = tmp_path / "r26_f4"
    work.mkdir()
    state = work / ".tr-settle-weight"
    state.mkdir()
    sbin = work / "bin"
    sbin.mkdir()
    (sbin / "python3").symlink_to(sys.executable)
    (sbin / "gcloud").write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "mode = os.environ['GCLOUD_MODE']\n"
        "if mode == 'fail':\n"
        "    print('network error', file=sys.stderr)\n"
        "    sys.exit(1)\n"
        "if mode == 'bad_json':\n"
        "    print('not-json')\n"
        "    sys.exit(0)\n"
        "print(os.environ['URL_MAP_JSON'])\n",
        encoding="utf-8",
    )
    (sbin / "gcloud").chmod(0o755)

    h13_iso = "2026-12-22T13:00:00Z"
    h14_iso = "2026-12-22T14:00:00Z"
    h13_ms = gate.parse_utc_ms(h13_iso)
    h14_ms = gate.parse_utc_ms(h14_iso)
    tag = h13_iso.replace(":", "")
    (state / f"edge_lb_{tag}.json").write_text(
        json.dumps(_wrap_lb(h13_iso, [], backend=gate.EDGE_BACKEND)), encoding="utf-8"
    )
    (state / f"other_lb_{tag}.json").write_text(
        json.dumps(_wrap_lb(h13_iso, [], backend=gate.OTHER_BACKEND)), encoding="utf-8"
    )
    (state / "journal.json").write_text(
        json.dumps(_steady_journal(500, 500, start_ms=h13_ms, end_ms=h14_ms)), encoding="utf-8"
    )
    (state / "compare_journal.json").write_text(
        json.dumps(_steady_compare(start_ms=h13_ms, end_ms=h14_ms)), encoding="utf-8"
    )
    env = {
        **os.environ,
        "HOME": str(work),
        "PATH": f"{sbin}:{os.environ['PATH']}",
        "HOUR": h13_iso,
    }
    first_hour_cmd = (
        hour_block.replace('  prev_end="$(cat "$HOME/.tr-settle-weight/last_hour_end.txt")" || exit 1\n', "")
        .replace('    --previous-end "$prev_end" \\\n', "")
    )

    # 1. Start from a weight-50 ramp where configured_weight.txt holds 50.
    res_w50 = subprocess.run(  # noqa: S603
        [bash, "-c", weight_block],
        cwd=ROOT,
        env={**env, "GCLOUD_MODE": "ok", "URL_MAP_JSON": json.dumps(_url_map_json(50))},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_w50.returncode == 0 and (state / "configured_weight.txt").read_text(encoding="utf-8").strip() == "50"

    # 2. Take the way back (step 6): configured_weight.txt is removed, and a
    # first post-rollback hourly read using the command's default WEIGHT=50
    # stops for want of configured_weight.txt instead of exiting 0 with stale 50.
    res_wb = subprocess.run(  # noqa: S603
        [bash, "-c", way_back_block], cwd=ROOT, env=env, capture_output=True, text=True, check=False
    )
    assert res_wb.returncode == 0, res_wb.stderr
    assert not (state / "configured_weight.txt").exists()
    # Set way_back.txt to 12:10 so only the missing configured_weight.txt blocks 13:00.
    (state / "way_back.txt").write_text("2026-12-22T12:10:00Z\n", encoding="utf-8")

    res_hr_after_wb = subprocess.run(  # noqa: S603
        [bash, "-c", first_hour_cmd], cwd=ROOT, env=env, capture_output=True, text=True, check=False
    )
    assert res_hr_after_wb.returncode != 0 and res_hr_after_wb.stdout == ""
    assert "configured_weight.txt" in res_hr_after_wb.stderr

    # 3. URL-map refresh removes an existing configured_weight.txt BEFORE calling
    # gcloud, so either a gcloud failure or bad URL-map JSON leaves no file and
    # stops the next hourly read.
    for fail_mode in ("fail", "bad_json"):
        (state / "configured_weight.txt").write_text("50\n", encoding="utf-8")
        res_fail = subprocess.run(  # noqa: S603
            [bash, "-c", weight_block],
            cwd=ROOT,
            env={**env, "GCLOUD_MODE": fail_mode},
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_fail.returncode != 0, fail_mode
        assert not (state / "configured_weight.txt").exists(), fail_mode
        res_hr_after_fail = subprocess.run(  # noqa: S603
            [bash, "-c", first_hour_cmd], cwd=ROOT, env=env, capture_output=True, text=True, check=False
        )
        assert res_hr_after_fail.returncode != 0 and res_hr_after_fail.stdout == "", fail_mode
        assert "configured_weight.txt" in res_hr_after_fail.stderr, fail_mode

    # 4. A successful refresh writes the live weight (0), and the hourly read
    # with default WEIGHT=50 now stops for weight mismatch (configured 0 != 50)
    # while WEIGHT=0 succeeds.
    res_w0 = subprocess.run(  # noqa: S603
        [bash, "-c", weight_block],
        cwd=ROOT,
        env={**env, "GCLOUD_MODE": "ok", "URL_MAP_JSON": json.dumps(_url_map_json(0))},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_w0.returncode == 0 and (state / "configured_weight.txt").read_text(encoding="utf-8").strip() == "0"

    res_hr_mismatch = subprocess.run(  # noqa: S603
        [bash, "-c", first_hour_cmd], cwd=ROOT, env=env, capture_output=True, text=True, check=False
    )
    assert res_hr_mismatch.returncode == 2 and res_hr_mismatch.stdout == ""
    assert "--configured-weight" in res_hr_mismatch.stderr


HEARTBEAT_WORDS = (
    ("/internal/gateway/settle", "/internal/gateway/heartbeat"),
    ("fastpath edge settle pass total: ", "fastpath edge heartbeat pass total: "),
    ("fastpath edge settles total: metric=edge_settles ", "fastpath edge heartbeats total: metric=edge_heartbeats "),
    ("fastpath.settle_differs ", "fastpath.heartbeat_differs "),
)


def _in_heartbeat_words(text: str) -> str:
    for settle, heartbeat in HEARTBEAT_WORDS:
        text = text.replace(settle, heartbeat)
    return text


def _as_heartbeats(entries: Any) -> Any:
    """The same requests, journal lines or URL map, of the heartbeat route."""
    return json.loads(_in_heartbeat_words(json.dumps(entries)))


def _hour_of_heartbeats(**journal: Any) -> dict[str, Any]:
    return {
        "scope": "hour",
        "edge_lb": _as_heartbeats([_lb() for _ in range(3)]),
        "other_lb": _as_heartbeats([_other_lb() for _ in range(3)]),
        "journal": _as_heartbeats(_steady_journal(**journal)),
        "compare": _as_heartbeats(_steady_compare()),
    }


def test_the_heartbeat_route_is_read_by_its_own_requests_and_lines(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    hour = _hour_of_heartbeats()
    code, report, err = _run_gate(tmp_path, capsys, extra_args=["--route", "heartbeat"], **hour)
    assert (code, err) == (0, "") and report is not None
    assert report["route"] == "heartbeat"
    assert {name for name, one in report["gates"].items() if one["state"] == "met"} == {"hard", "comparison"}

    settle_code, settles, _ = _run_gate(tmp_path, capsys, scope="hour", compare=_steady_compare())
    assert settle_code == 0 and settles is not None
    assert settles["route"] == "settle"
    assert settles["gates"] == report["gates"]

    # Neither route's read takes any one file of the other's.
    of_settles = {
        "edge_lb": [_lb()], "other_lb": [_other_lb()],
        "journal": _steady_journal(), "compare": _steady_compare(),
    }
    for name, entries in of_settles.items():
        code, report, err = _run_gate(tmp_path, capsys, extra_args=["--route", "heartbeat"], **{**hour, name: entries})
        assert (code, report) == (2, None), name
        assert "heartbeat" in err, (name, err)
        code, report, err = _run_gate(tmp_path, capsys, **{"scope": "hour", **of_settles, name: hour[name]})
        assert (code, report) == (2, None), name
        assert "settle" in err, (name, err)


def _heartbeat_steps(home: Path) -> str:
    """What the runbook's command writes for the heartbeat route, from the settle route's steps."""
    doc = RUNBOOK.read_text(encoding="utf-8")
    section = doc[doc.index("## Raising the heartbeat route weight\n") : doc.index("## Turning the edge policy and the")]
    (command,) = [b for b in re.findall(r"```bash\n(.*?)```", section, flags=re.S) if "steps.md" in b]
    done = subprocess.run(  # noqa: S603
        [shutil.which("bash") or "/bin/bash", "-c", command],
        cwd=ROOT, env={**os.environ, "HOME": str(home)}, capture_output=True, text=True, check=False,
    )
    assert (done.returncode, done.stderr) == (0, "")
    return (home / ".tr-heartbeat-weight" / "steps.md").read_text(encoding="utf-8")


def test_the_heartbeat_routes_steps_are_the_settle_routes_with_its_own_names(tmp_path: Path) -> None:
    steps = _heartbeat_steps(tmp_path)
    doc = RUNBOOK.read_text(encoding="utf-8")
    settles = doc[doc.index("### 5. Steps of the weight\n") : doc.index("\n## Raising the heartbeat route weight\n")]
    blocks = re.findall(r"```bash\n(.*?)```", steps, flags=re.S)
    assert len(blocks) == len(re.findall(r"```bash\n(.*?)```", settles, flags=re.S)) >= 12
    bash = shutil.which("bash") or "/bin/bash"
    for block in blocks:
        read = subprocess.run([bash, "-n"], input=textwrap.dedent(block), capture_output=True, text=True, check=False)  # noqa: S603
        assert (read.returncode, read.stderr) == (0, ""), block
    # The script and two policies keep the names that they have; nothing else is of settles.
    kept = ("scripts/fastpath/settle_weight_gate.py", "TR Gateway: settle unavailable surge",
            "TR Gateway: settle 503 not marked retryable")
    rest = steps
    for name in kept:
        assert name in steps
        rest = rest.replace(name, "")
    assert "settle" not in rest.lower()
    alerts = "".join(path.read_text(encoding="utf-8") for path in (ROOT / "scripts/deploy/gateway-alerts").glob("*.yaml"))
    for policy in re.findall(r"`(TR Gateway: [^`]+)`", steps):
        assert f'displayName: "{policy}"' in alerts, policy
    assert steps.count("python3 scripts/fastpath/settle_weight_gate.py") == steps.count(
        "python3 scripts/fastpath/settle_weight_gate.py --route heartbeat ") == 3
    # The counted day reads no line of one counted apart, as a heartbeat has none, and
    # writes no file that the settle route's day writes.
    (day,) = [b for b in blocks if "comparison_day.py" in b]
    assert "--of edge_heartbeat " in day and "--apart" not in day and "heartbeats.log" in day
    assert "heartbeat_apart" not in steps and "apart.txt" not in steps
    assert "each settle that was counted apart or that differs" in settles and "each heartbeat that differs" in steps
    def written(text: str) -> set[str]:
        return set(re.findall(r" > ([a-z_]+[.](?:txt|log))\b", text))
    assert written(settles) == {"settles.log", "passes.log", "nodes.txt", "served_raw.txt", "served.txt"}
    assert written(steps) == {
        "heartbeats.log", "heartbeat_passes.log", "heartbeat_nodes.txt", "heartbeat_served_raw.txt", "heartbeat_served.txt",
    }
    assert "--passes heartbeat_passes.log " in day
    assert 'jsonPayload.MESSAGE:"fastpath edge heartbeat pass total: "' in steps and "settle pass total" not in steps
    # Both ends of the copy are there, and what holds for settles alone is not.
    assert steps.startswith("### 5. Steps of the weight\n") and "### 6. The way back" in steps
    assert "Hold weight `0` for an hour" in steps and steps.rstrip().endswith("on the release it has.")
    for left_out in (
        "Materiality:", "Go on to step", "The route keeps its 24 s", "Each settle that was counted apart must have its line",
    ):
        assert left_out in settles and left_out not in steps


def _journal_filter_takes(query: str, zone: str) -> list[str]:
    """Which of a node's lines a read of the journal takes, had they come from one in `zone`."""
    at = re.findall(r'timestamp\s*>=\s*"([^"]+)"', query)[0]
    lines = [{"labels": {"unit": "fastpath.service"}, "jsonPayload": {"MESSAGE": message}} for message in (
        "fastpath edge settle pass total: metric=x", "fastpath edge heartbeat pass total: metric=x",
        "fastpath edge settles total: metric=edge_settles x", "fastpath edge heartbeats total: metric=edge_heartbeats x",
        "fastpath.settle_differs x", "fastpath.heartbeat_differs x", "fastpath.settle_apart x",
        "fastpath edge snapshot: expired x",
    )] + [{"jsonPayload": {"UNIT": "fastpath.service", "MESSAGE": "Started fastpath.service"}}]
    query = query.replace('labels."unit"', "labels.unit")
    return [line["jsonPayload"]["MESSAGE"] for line in lines if matches(query, {
        **line, "timestamp": at, "logName": "projects/quill-cloud-proxy/logs/fastpath_journal",
        "resource": {"labels": {"zone": zone}},
    })]


def test_every_read_of_a_routes_steps_takes_its_own_regions_nodes_alone(tmp_path: Path) -> None:
    """A node of another region, which the balancer does not send to, has to be
    out of every read of the journal that the gate or the counted day is made
    from: the counted day has no list of nodes that would refuse its lines. Each
    read is taken as gcloud gets it from bash, and asked of a line of each node."""
    doc = RUNBOOK.read_text(encoding="utf-8")
    settles = doc[doc.index("### 5. Steps of the weight\n") : doc.index("\n## Raising the heartbeat route weight\n")]
    nodes = (ROOT / "infra" / "fastpath.tf").read_text(encoding="utf-8")
    (region,) = re.findall(r'^  fastpath_region\s*= "([a-z0-9-]+)"$', nodes, flags=re.M)
    for steps in (settles, _heartbeat_steps(tmp_path)):
        asked = tmp_path / "asked"
        asked.unlink(missing_ok=True)
        gcloud = f"gcloud() {{ printf '%s\\0' \"$3\" >>'{asked}'; }}\n"
        for block in re.findall(r"```bash\n(.*?)```", steps, flags=re.S):
            if "fastpath_journal" in block:
                ran = subprocess.run(  # noqa: S603
                    ["bash", "-c", gcloud + textwrap.dedent(block)], cwd=tmp_path, capture_output=True, text=True,  # noqa: S607
                    env={"HOME": str(tmp_path / "of-the-reads"), "PATH": os.environ["PATH"]})
                assert ran.returncode == 0, ran.stderr
        journals = asked.read_text(encoding="utf-8").split("\0")[:-1]
        assert len(journals) == 5
        for read in journals:
            said = [_journal_filter_takes(read, f"{region}-{zone}") for zone in "abcf"]
            assert said[0] and all(one == said[0] for one in said), read
            for zone in ("us-east4-a", "us-east4-b", "us-east4-c", "europe-west4-b", "southamerica-east1-c"):
                assert not _journal_filter_takes(read, zone), read



def test_the_heartbeat_routes_commands_run_end_to_end_into_the_script(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    steps = _heartbeat_steps(home)
    section = steps[: steps.index("### 6. The way back")]
    blocks = [textwrap.dedent(b) for b in re.findall(r"```bash\n(.*?)```", section, flags=re.S)]
    state = "$HOME/.tr-heartbeat-weight"
    hour_read = [
        next(b for b in blocks if words in b)
        for words in (
            "url-maps describe trusted-router-control-map",
            f'mv "$work/edge_out.json" "{state}/edge_lb_${{tag}}.json"',
            "fastpath edge heartbeat pass total: ",
            f"COMPARE_OUT:-{state}/compare_journal.json",
            "scripts/fastpath/settle_weight_gate.py",
        )
    ]
    edge = "tr-fastpath-edge-backend|2026-12-22T09:59:30Z|2026-12-22T11:00:00Z"
    other = "trusted-router-control-terminal-c1-backend|2026-12-22T09:59:30Z|2026-12-22T11:00:00Z"
    fixtures = _as_heartbeats({
        "url_map": _url_map_json(50),
        edge: [_lb(200, "0.100s", timestamp="2026-12-22T10:20:00Z") for _ in range(10)],
        other: [_other_lb(200, "0.090s", timestamp="2026-12-22T10:20:00Z") for _ in range(10)],
        "journal|2026-12-22T09:55:00Z|2026-12-22T11:03:00Z": _steady_journal(500, 500, start_ms=START_MS, end_ms=END_MS),
        "compare|2026-12-22T09:55:00Z|2026-12-22T11:07:00Z": _steady_compare(start_ms=START_MS, end_ms=END_MS),
    })
    fixtures_path = tmp_path / "fixtures.json"
    fixtures_path.write_text(json.dumps(fixtures), encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    of_heartbeats = _in_heartbeat_words(RUNBOOK_GCLOUD).replace("[.]settle_differs ", "[.]heartbeat_differs ")
    assert "settle" not in of_heartbeats
    (bin_dir / "gcloud").write_text(f"#!{sys.executable}\n{of_heartbeats}", encoding="utf-8")
    (bin_dir / "gcloud").chmod(0o755)
    (bin_dir / "python3").symlink_to(sys.executable)
    (home / ".tr-heartbeat-weight" / "last_hour_end.txt").write_text(f"{START_ISO}\n", encoding="utf-8")
    done = subprocess.run(  # noqa: S603
        [shutil.which("bash") or "/bin/bash", "-c", "\n".join(["set -e", *hour_read])],
        cwd=ROOT,
        env={**os.environ, "HOME": str(home), "PATH": f"{bin_dir}:{os.environ['PATH']}", "E2E_FIXTURES": str(fixtures_path)},
        capture_output=True, text=True, check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    report = json.loads(done.stdout)
    assert report["route"] == "heartbeat" and report["configured_weight"] == 50
    assert report["gates"]["hard"]["state"] == report["gates"]["comparison"]["state"] == "met"
    assert (home / ".tr-heartbeat-weight" / "last_hour_end.txt").read_text(encoding="utf-8").strip() == END_ISO
    assert not (home / ".tr-settle-weight").exists()


@pytest.mark.parametrize("fault", ["differs_line", "differs_total", "cut", "edge_502", "throttle"])
def test_a_heartbeat_that_the_edge_fails_or_answers_apart_stops_the_step(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], fault: str,
) -> None:
    hour = _hour_of_heartbeats(cut_n1=1 if fault == "cut" else 0)
    gate_name = "comparison" if fault.startswith("differs") else "hard"
    if fault == "differs_line":
        hour["compare"] += _as_heartbeats([_differs_entry(NODES[0], START_MS + 5 * MINUTE)])
    elif fault == "differs_total":
        hour["compare"] = _as_heartbeats(_steady_compare(close_differs_n1=1))
    elif fault == "edge_502":
        hour["edge_lb"] += _as_heartbeats([_lb(502, details="response_sent_by_backend")])
    elif fault == "throttle":
        hour["edge_lb"] += _as_heartbeats([_lb(429, details="response_sent_by_backend")])
    code, report, err = _run_gate(tmp_path, capsys, extra_args=["--route", "heartbeat"], **hour)
    assert code == 4 and report is not None, (code, err)
    assert report["gates"][gate_name]["state"] == "stop"
    # What it says of a heartbeat sends no one to a settle's lines.
    assert report["gates"][gate_name]["reasons"] and "settle" not in json.dumps(report["gates"])


@pytest.mark.parametrize("name", sorted(gate.ROUTES))
def test_each_route_reads_the_lines_that_the_edge_writes(name: str) -> None:
    edge = ROOT / "fastpath" / "internal" / "edge"
    written = "\n".join(
        (edge / one).read_text(encoding="utf-8")
        for one in ("pass_timing.go", "settle.go", "settle_compare.go", "heartbeat.go", "heartbeat_compare.go")
        if (edge / one).exists()
    )
    route = gate.ROUTES[name]
    pass_prefix = f"fastpath edge {name} pass total: "
    total_prefix = f"fastpath edge {name}s total: metric=edge_{name}s "
    differs = f"fastpath.{name}_differs authorization_id="
    for said in (pass_prefix, total_prefix, differs):
        assert f'"{said}' in written, said
    assert route.pass_total.search(f"2026/12/22 10:00:00 {pass_prefix}process=a started_ms=1 last=0 at_ms=2 totals={{}}")
    assert route.compared_total.search(
        f"2026/12/22 10:00:00 {total_prefix}process=a last=0 at_ms=2 totals={{}} held_back={{}}"
    )
    with_ns = (
        f"2026/12/22 10:00:00 {total_prefix}process=a last=0 at_ms=2 "
        f'totals={{"arrived":2,"answered":1,"same":1}} held_back={{}} not_streaming={{"answered":1,"same":1}}'
    )
    match_ns = route.compared_total.search(with_ns)
    if name == "settle":
        assert match_ns is not None
        parsed = gate._parse_settle_line("node-1", match_ns, "a" * 32)
        assert parsed.totals == {"arrived": 2, "answered": 1, "same": 1}
        bad_ns = (
            f"2026/12/22 10:00:00 {total_prefix}process=a last=0 at_ms=2 "
            f'totals={{"arrived":1,"same":1}} held_back={{}} not_streaming={{"same":-1}}'
        )
        bad_match = route.compared_total.search(bad_ns)
        assert bad_match is not None
        with pytest.raises(gate.Refused, match="not_streaming"):
            gate._parse_settle_line("node-1", bad_match, "a" * 32)
        with_msg = (
            f"2026/12/22 10:00:00 {total_prefix}process=a last=0 at_ms=2 "
            f'totals={{"arrived":4,"answered":2,"same":2}} held_back={{}} '
            f'not_streaming={{"answered":1,"same":1}} messages={{"answered":1,"same":1}}'
        )
        match_msg = route.compared_total.search(with_msg)
        assert match_msg is not None
        parsed_msg = gate._parse_settle_line("node-1", match_msg, "a" * 32)
        assert parsed_msg.totals == {"arrived": 4, "answered": 2, "same": 2}
        bad_msg = (
            f"2026/12/22 10:00:00 {total_prefix}process=a last=0 at_ms=2 "
            f'totals={{"arrived":1,"same":1}} held_back={{}} messages={{"same":-1}}'
        )
        bad_msg_match = route.compared_total.search(bad_msg)
        assert bad_msg_match is not None
        with pytest.raises(gate.Refused, match="messages"):
            gate._parse_settle_line("node-1", bad_msg_match, "a" * 32)
        over_msg = (
            f"2026/12/22 10:00:00 {total_prefix}process=a last=0 at_ms=2 "
            f'totals={{"arrived":2,"same":2}} held_back={{}} '
            f'not_streaming={{"same":1}} messages={{"same":2}}'
        )
        over_msg_match = route.compared_total.search(over_msg)
        assert over_msg_match is not None
        with pytest.raises(gate.Refused, match="messages"):
            gate._parse_settle_line("node-1", over_msg_match, "a" * 32)
        # What is of the edge's hundredth too is counted there once more, and is a part of that.
        for held_back, part, refused in (
            ('{"same":1}', 'messages={"same":2,"held_back.same":1}', False),
            ('{"same":2}', 'not_streaming={"same":1,"held_back.same":1} messages={"same":1,"held_back.same":1}', False),
            ('{"same":1}', 'messages={"same":2,"held_back.same":2}', True),
            ("{}", 'not_streaming={"same":2,"held_back.same":1}', True),
            ('{"same":2}', 'messages={"same":2,"held_back.same":2}', False),
            ('{"same":2}', 'messages={"same":1,"held_back.same":2}', True),
            ('{"same":1}', 'not_streaming={"same":1,"held_back.same":1} messages={"same":1,"held_back.same":1}', True),
        ):
            held = route.compared_total.search(
                f'2026/12/22 10:00:00 {total_prefix}process=a last=0 at_ms=2 totals={{"arrived":2,"same":2}} held_back={held_back} {part}'
            )
            assert held is not None
            if refused:
                with pytest.raises(gate.Refused, match="held_back.same exceeds? (totals|its own ends)"):
                    gate._parse_settle_line("node-1", held, "a" * 32)
            else:
                assert gate._parse_settle_line("node-1", held, "a" * 32).totals == {"arrived": 2, "same": 2}
    else:
        assert match_ns is None
        with_msg_hb = (
            f"2026/12/22 10:00:00 {total_prefix}process=a last=0 at_ms=2 "
            f'totals={{"arrived":2,"answered":1,"same":1}} held_back={{}} messages={{"answered":1,"same":1}}'
        )
        assert route.compared_total.search(with_msg_hb) is None
    assert route.differs.search(f"{differs}gwa-1")
    # Another line can be given the name in an id.
    assert not route.differs.search(f"fastpath.other authorization_id=fastpath.{name}_differs")
