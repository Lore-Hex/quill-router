"""A day of a comparison, read from each process's running totals
(scripts/fastpath/comparison_day.py)."""

from __future__ import annotations

import datetime as dt
import hashlib
import importlib.util
import json
import re
import shlex
import subprocess
import sys
from collections import defaultdict
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from trusted_router.services import shape_counts

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "fastpath" / "comparison_day.py"
_spec = importlib.util.spec_from_file_location("comparison_day", SCRIPT)
assert _spec and _spec.loader
comparison_day = importlib.util.module_from_spec(_spec)
sys.modules["comparison_day"] = comparison_day
_spec.loader.exec_module(comparison_day)

MINUTE = 60_000
HOUR = 60 * MINUTE
START, DAY = 1_798_000_000_000, 86_400_000
END = START + DAY
HB_PROC_A = "0123456789abcdef"
HB_PROC_B = "fedcba9876543210"
HB_PROC_C = "0011223344556677"
HB_PROC_D = "8899aabbccddeeff"
METRIC = {
    "heartbeat": "heartbeat_rules",
    "settle": "edge_settles",
    "edge_heartbeat": "edge_heartbeats",
}


def _inv(tag: str) -> str:
    """Derive a deterministic 32-lowercase-hex systemd invocation id from a tag."""
    if re.fullmatch(r"[0-9a-f]{32}", tag):
        return tag
    return hashlib.sha256(tag.encode("utf-8")).hexdigest()[:32]


def _systemd_start(at: int, invocation: str, instance: str = "node-a") -> str:
    inv = _inv(invocation)
    return (
        f"{instance}\t{_iso(at)}\t\t{inv}\t"
        "Started fastpath.service - TrustedRouter fast admission node (a9ddb48eef).\n"
    )


def _line(
    at: int,
    process: str = "a1",
    last: int = 0,
    of: str = "heartbeat",
    open_: int = 0,
    *,
    instance: str | None = None,
    held_back: dict[str, int] | None = None,
    invocation: str | None = None,
    **ends: int,
) -> str:
    totals = {"arrived": sum(ends.values()) + open_, **ends}
    inst = f"inst-{process}" if instance is None else instance
    if held_back is None and of == "edge_heartbeat":
        held_back = {}
    tail = f" held_back={json.dumps(held_back, separators=(',', ':'))}" if held_back is not None else ""
    payload = (
        f"metric={METRIC[of]} process={process} last={last} "
        f"at_ms={at} totals={json.dumps({word: n for word, n in totals.items() if n}, separators=(',', ':'))}{tail}"
    )
    if of == "edge_heartbeat" or invocation is not None:
        inv = _inv(process if invocation is None else invocation)
        return f"{inst}\t{_iso(at)}\t{inv}\t\tfastpath edge {of} total: {payload}\n"
    prefix = f"{inst} " if inst else ""
    return f"{prefix}2026-12-23T00:00:00Z INFO trusted_router {payload}\n"


def _apart(
    number: int,
    word: str,
    who: str,
    process: str = "a1",
    of: str = "heartbeat",
    *,
    instance: str | None = None,
    invocation: str | None = None,
    at: int = START + MINUTE,
) -> str:
    name = {"heartbeat": "heartbeat_rules_apart", "settle": "settle_apart"}[of]
    inst = f"inst-{process}" if instance is None else instance
    msg = f"fastpath.{name} process={process} end={word} number={number} authorization_id={who}{' seq=3' * (of == 'heartbeat')}"
    if invocation is not None:
        return f"{inst}\t{_iso(at)}\t{_inv(invocation)}\t\t{msg}\n"
    prefix = f"{inst} " if inst else ""
    return f"{prefix}{msg}\n"


def _diff(
    who: str,
    of: str = "settle",
    *,
    instance: str = "inst-a1",
    at: int | None = START + 2 * MINUTE,
    seq: int = 3,
    what: str | None = None,
    status: int = 200,
    members: str = "data",
    invocation: str | None = None,
) -> str:
    if of == "settle":
        kind = "answer" if what is None else what
        msg = f"fastpath.settle_differs authorization_id={who} what={kind} python={status} members={members}"
        if invocation is not None:
            stamp = _iso(at) if at is not None else ""
            return f"{instance}\t{stamp}\t{_inv(invocation)}\t\t{msg}\n"
        prefix = f"{instance} " if instance else ""
        stamp = f"{_iso(at)} " if at is not None else ""
        return f"{prefix}{stamp}{msg}\n"
    if of == "edge_heartbeat":
        kind = "accept_vs_refuse" if what is None else what
        inv = _inv(HB_PROC_A if invocation is None else invocation)
        stamp = _iso(at) if at is not None else ""
        return (
            f"{instance}\t{stamp}\t{inv}\t\t"
            f"fastpath.heartbeat_differs authorization_id={who} seq={seq} what={kind} "
            f"edge_status={status} edge_reason=accepted python_status=409 python_reason=already_terminal trace=-\n"
        )
    prefix = f"{instance} " if instance else ""
    stamp = f"{_iso(at)} " if at is not None else ""
    return (
        f"{prefix}{stamp}fastpath.heartbeat_rules_differ authorization_id={who} seq={seq} "
        "row_before=2 owner_before=2 row=accepted owner=stale_seq\n"
    )


# Copied verbatim from wantHB2 in fastpath/internal/edge/pass_timing_test.go.
_REAL_HB_TIMING_TOTALS = (
    '{"passes":2,"aborted":0,"cut":0,'
    '"added":{"le_5ms":1,"le_10ms":0,"le_25ms":0,"le_50ms":0,"le_100ms":0,"le_250ms":1,"le_1s":0,"gt_1s":0},'
    '"status":{"200":1,"503":1}}'
)
_PASS_BUCKETS_ORDER = ("le_5ms", "le_10ms", "le_25ms", "le_50ms", "le_100ms", "le_250ms", "le_1s", "gt_1s")


def _pass_totals_json(
    passes: int = 0,
    *,
    aborted: int = 0,
    cut: int = 0,
    added: dict[str, int] | None = None,
    status: dict[str, int] | None = None,
) -> str:
    """Build a pass totals JSON object matching fastpath/internal/edge/pass_timing.go."""
    base = json.loads(_REAL_HB_TIMING_TOTALS)
    added_map = {bucket: 0 for bucket in _PASS_BUCKETS_ORDER}
    if added is not None:
        added_map.update(added)
    else:
        added_map["le_5ms"] = passes
    if status is not None:
        status_map = dict(status)
    else:
        status_map = {"200": passes} if passes else {}
    base["passes"] = passes
    base["aborted"] = aborted
    base["cut"] = cut
    base["added"] = added_map
    base["status"] = status_map
    return json.dumps(base, separators=(",", ":"))


def _pass_line(
    at: int,
    process: str = HB_PROC_A,
    started_ms: int | None = None,
    last: int = 0,
    *,
    of: str = "edge_heartbeat",
    instance: str | None = None,
    invocation: str | None = None,
    passes: int = 0,
    aborted: int = 0,
    cut: int = 0,
    added: dict[str, int] | None = None,
    status: dict[str, int] | None = None,
    raw_totals: str | None = None,
) -> str:
    inst = f"inst-{process}" if instance is None else instance
    inv = _inv(process if invocation is None else invocation)
    started = at if started_ms is None else started_ms
    label = "fastpath edge heartbeat pass total: " if of == "edge_heartbeat" else "fastpath edge settle pass total: "
    totals = _pass_totals_json(passes, aborted=aborted, cut=cut, added=added, status=status) if raw_totals is None else raw_totals
    return (
        f"{inst}\t{_iso(at)}\t{inv}\t\t{label}process={process} started_ms={started} "
        f"last={last} at_ms={at} totals={totals}\n"
    )


def _served(
    process: str = "a1",
    of: str = "heartbeat",
    had: int = 0,
    got: int = 1200,
    *,
    instance: str | None = None,
    held_back: dict[str, int] | None = None,
    invocation: str | None = None,
    **more: int,
) -> list[str]:
    """A process that served the whole day: `had` from before it, `got` the same in
    it, some of them by the first of the day's lines and by the last, and `more` in
    its middle."""
    lines = [
        _line(START - MINUTE, process, of=of, instance=instance, held_back=held_back, invocation=invocation, same=had),
        _line(START + MINUTE, process, of=of, instance=instance, held_back=held_back, invocation=invocation, same=had + 1),
    ]
    for at in range(START + 5 * MINUTE, END, 5 * MINUTE):
        lines.append(_line(at, process, of=of, instance=instance, held_back=held_back, invocation=invocation, same=had + got - 1, **more))
    return [*lines, _line(END + MINUTE, process, of=of, instance=instance, held_back=held_back, invocation=invocation, same=had + got, **more)]


def _served_for(lines: Sequence[str], of: str = "heartbeat") -> dict[str, list[int]]:
    """Build platform serving records matching the valid in-day totals lines."""
    parsed = comparison_day.read(lines, of)
    records: dict[str, list[int]] = defaultdict(list)
    for said in parsed.totals.values():
        for line in said:
            if START <= line.at < END:
                records[line.instance].append(line.at)
    return dict(records)


def _iso(at: int) -> str:
    return dt.datetime.fromtimestamp(at / 1000, tz=dt.UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _write_served(path: Path, records: Mapping[str, Sequence[int]]) -> Path:
    rows = [f"{inst} {_iso(at)}\n" for inst, times in sorted(records.items()) for at in times]
    path.write_text("".join(rows), encoding="utf-8")
    return path


def _day(
    lines: list[str],
    of: str = "heartbeat",
    explained: tuple[str, ...] = (),
    *,
    served: Mapping[str, Sequence[int]] | None = None,
    earlier: Sequence[int] = (),
) -> dict[str, Any]:
    records = _served_for(lines, of) if served is None else served
    return comparison_day.day(lines, of, START, END, records, explained, earlier)[0]


@pytest.mark.parametrize("of", ["heartbeat", "settle", "edge_heartbeat"])
def test_a_whole_day(of: str) -> None:
    others = [other for other in METRIC if other != of]
    p_a = HB_PROC_A if of == "edge_heartbeat" else "a1"
    p_b = HB_PROC_B if of == "edge_heartbeat" else "b2"
    p_c = HB_PROC_C if of == "edge_heartbeat" else "c3"
    starts = (
        [
            _systemd_start(START - HOUR, p_a, f"inst-{p_a}"),
            _systemd_start(START + 30_000, p_b, f"inst-{p_b}"),
            _systemd_start(START - 2 * MINUTE, p_c, f"inst-{p_c}"),
        ]
        if of == "edge_heartbeat"
        else []
    )
    lines = [
        *starts,
        *_served(p_a, of, had=70),
        # One that stopped within the day, and one that stopped before it.
        _line(START + MINUTE, p_b, of=of, same=5), _line(START + 2 * MINUTE, p_b, last=1, of=of, same=9),
        _line(START - MINUTE, p_c, last=1, of=of, same=400),
        # Other comparisons' lines are nothing to this one.
        *(
            _line(START + MINUTE, f"{i:016x}" if other == "edge_heartbeat" else f"d{i}", of=other, differs=3)
            for i, other in enumerate(others, 4)
        ),
    ]
    # For edge_heartbeat, p_b began in the day so all 9 of its comparisons count
    # from zero; for legacy formats without start lines, its first 5 are excluded.
    b_compared = 9 if of == "edge_heartbeat" else 4
    assert _day(lines, of) == {
        "of": of, "start": comparison_day._iso_ms(START), "end": comparison_day._iso_ms(END),
        "processes": 2, "arrived": 1209, "compared": 1198 + b_compared, "least": 1000, "ends": {"same": 1209},
        "faults": 0, "first_of_them": [], "ended_by_force": {}, "unexplained": [], "wrong": {}, "apart": 0,
        "apart_sha256": hashlib.sha256(b"").hexdigest(),
        "whole": True, "counts": True,
    }


def test_a_line_that_is_lost_or_there_twice_changes_nothing() -> None:
    lines = _served()
    served = _served_for(lines)
    whole = _day(lines, served=served)
    assert whole["counts"] and _day([*lines, *lines], served=served) == whole
    del lines[7]
    assert _day(lines, served=served) == _day(lines[::-1], served=served) == whole


def test_a_process_that_says_nothing_for_long_is_found() -> None:
    lines = _served()
    del lines[7:9]
    assert _day(lines)["first_of_them"] == [f"process a1 says nothing from {START + 25 * MINUTE} to {START + 40 * MINUTE}"]


def test_one_that_arrived_and_never_ended_is_found_and_one_in_flight_is_not() -> None:
    lines = _served()
    lines[-2] = lines[-2].replace('"arrived":1199', '"arrived":1200')
    assert _day(lines)["whole"]
    # At the end the next line is waited for, by which it had ended.
    late = [*lines[:-1], _line(END + MINUTE, same=1200, open_=1), _line(END + 2 * MINUTE, same=1201, open_=1)]
    assert _day(late)["first_of_them"] == [f"process a1 has 1 at {END + 2 * MINUTE} that arrived and did not end"]
    found = _day([*late, _line(END + 3 * MINUTE, same=1204)])
    assert found["whole"] and found["counts"]


@pytest.mark.parametrize("at", [START - MINUTE, END + MINUTE], ids=["before", "after"])
def test_what_ends_across_the_days_turn_counts_only_against_it(at: int) -> None:
    """Its line's two neighbours are on either side of the turn."""
    lines = _served(got=1002)
    assert _day(lines)["compared"] == 1000 and _day(lines)["counts"]
    assert not _day(_served(got=1001))["counts"]
    if at < START:
        lines = [lines[0], *(line.replace('"same"', '"failed":1,"same"').replace('"arrived":', '"arrived":1') for line in lines[1:])]
        lines = [line if '"failed"' not in line else _bumped(line) for line in lines]
    else:
        lines[-1] = _line(at, same=1002, failed=1)
    found = _day(lines)
    assert found["wrong"] == {"failed": 1} and not found["counts"]


def _bumped(line: str) -> str:
    """The line with as many arrived as ended."""
    head, _, totals = line.partition("totals=")
    said = json.loads(totals)
    said["arrived"] = sum(n for word, n in said.items() if word != "arrived")
    return f"{head}totals={json.dumps(said, separators=(',', ':'))}\n"


def test_what_was_in_flight_at_the_days_first_line_is_not_counted_towards_it() -> None:
    lines = _served(got=1002)
    lines[1] = _line(START + MINUTE, same=1, open_=4)
    assert _day(lines)["compared"] == 996


def test_a_process_ended_by_force_is_asked_after() -> None:
    lines = [*_served(), _line(START + MINUTE, "b2", same=3), _line(START + 2 * MINUTE, "b2", same=8)]
    found = _day(lines)
    assert found["ended_by_force"] == {"b2": START + 2 * MINUTE} and found["unexplained"] == ["b2"] and not found["counts"]
    assert _day(lines, explained=("b2",))["counts"]
    # Not what it left open, whatever ended it.
    lines[-1] = _line(START + 2 * MINUTE, "b2", same=8, open_=1)
    assert not _day(lines, explained=("b2",))["whole"]


def test_a_process_of_the_day_is_counted_from_nothing() -> None:
    """One that started within the day, and one that has its last line alone: what
    its first line has is the day's, and none of it counts towards the thousand."""
    lines = _served()
    for late in (
        [_line(START + 3 * MINUTE, "b2", same=40, failed=1), _line(START + 4 * MINUTE, "b2", last=1, same=41, failed=1)],
        [_line(START + 3 * MINUTE, "b2", last=1, same=40, failed=1)],
    ):
        found = _day([*lines, *late])
        assert found["whole"] and found["wrong"] == {"failed": 1} and not found["counts"]
        assert found["compared"] == 1198 + (len(late) - 1)


def test_no_more_than_five_may_be_ended_by_force() -> None:
    names = [f"b{i}" for i in range(6)]
    lines = [*_served(), *(_line(START + MINUTE, name, same=3) for name in names)]
    assert _day(lines[:-1], explained=tuple(names))["counts"]
    assert _day(lines, explained=tuple(names))["first_of_them"] == ["6 processes were ended by force, more than 5"]


def test_totals_that_go_down_are_found() -> None:
    lines = [*_served(), _line(START + 12 * MINUTE, same=4)]
    assert f"process a1 counts less at {START + 12 * MINUTE} than at {START + 10 * MINUTE}" in _day(lines)["first_of_them"]


@pytest.mark.parametrize("end, counts", [("differs", False), ("failed", False), ("not_leased", True)])
def test_what_a_day_may_hold(end: str, counts: bool) -> None:
    lines = _served(**{end: 1})
    if end == "differs":
        # Under C7, a differs counted in totals without its differs line is a lost-line fault.
        lost = _day(lines)
        assert not lost["whole"] and not lost["counts"]
        assert any("differs within the day" in fault for fault in lost["first_of_them"])
        lines = [*lines, _diff("gwa-1", "heartbeat", instance="inst-a1")]
    found = _day(lines)
    assert found["whole"] and found["counts"] is counts and found["ends"][end] == 1


def test_a_settle_that_failed_by_a_reason_is_wrong_and_told_of() -> None:
    lines = [line.replace('"failed_busy"', '"failed.busy"') for line in _served(of="settle", failed_busy=1)]
    assert _day(lines, "settle")["first_of_them"] == ["process a1 has no line of its failed.busy number 1"]
    found = _day([*lines, _apart(1, "failed.busy", "-", of="settle")], "settle")
    assert found["whole"] and found["wrong"] == {"failed.busy": 1} and not found["counts"]


def test_an_empty_day_does_not_count() -> None:
    assert not _day([], served={})["counts"]


def test_the_streams_counted_apart_are_named_each_by_its_line(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    log, apart, served_file = tmp_path / "log", tmp_path / "apart", tmp_path / "served"
    lines = _served(no_verdict=2, decided=1, not_taken=1)
    # One from before the day, which is not asked for.
    lines[0] = _line(START - MINUTE, same=0, decided=1)
    lines = [line.replace('"decided":1', '"decided":2') if i > 1 else line for i, line in enumerate(lines)]
    lines[1] = _line(START + MINUTE, same=1, decided=1)
    lines = [_bumped(line) for line in lines]
    _write_served(served_file, _served_for(lines))
    lines += [_apart(1, "no_verdict", "gwa-x"), _apart(2, "no_verdict", "gwa-y"), _apart(2, "decided", "gwa-x")]
    log.write_text("".join(lines), encoding="utf-8")
    args = [
        "--of", "heartbeat", "--start", "2026-12-23T04:26:40Z",
        "--served", str(served_file), "--apart", str(apart), str(log),
    ]
    assert comparison_day.milliseconds(args[3]) == START
    assert comparison_day.main(args) == 0
    assert json.loads(capsys.readouterr().out)["apart"] == 2
    assert apart.read_text(encoding="utf-8").split() == ["gwa-x", "gwa-y"]
    log.write_text("".join(lines[:-1]), encoding="utf-8")
    assert comparison_day.main(args) == 1
    assert json.loads(capsys.readouterr().out)["first_of_them"] == ["process a1 has no line of its decided number 2"]


def test_it_reads_the_lines_that_the_router_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    said: list[str] = []
    monkeypatch.setattr(shape_counts, "emit", lambda text: said.append(text) or len(text))
    totals = shape_counts.RunningTotals("heartbeat_rules")
    for name in ("arrived", "arrived", "same"):
        totals.add(name)
    totals.flush()
    (process, (line,)), = comparison_day.read([f"inst-1 {one}" for one in said], "heartbeat")[0].items()
    assert process == shape_counts.PROCESS and line.totals == {"arrived": 2, "same": 1} and line.open == 1 and not line.last
    assert line.instance == "inst-1"


def test_the_edges_ends_that_have_a_line_are_the_ones_it_asks_for() -> None:
    source = (SCRIPT.parents[2] / "fastpath" / "internal" / "edge" / "settle.go").read_text(encoding="utf-8")
    body = source.split("func settleApart(", 1)[1].split("\n}\n", 1)[0]
    (cases,) = re.findall(r"case (.+):", body)
    assert tuple(re.findall(r'"(\w+)"', cases)) == comparison_day.APART["settle"]
    assert f"metric={comparison_day.METRIC['settle']} " in source and comparison_day.APART_LINE["settle"] + " process=" in source


def test_differs_line_formats_match_edge_and_router() -> None:
    edge_root = SCRIPT.parents[2] / "fastpath" / "internal" / "edge"
    edge_settle_source = (edge_root / "settle_compare.go").read_text(encoding="utf-8")
    edge_hb_source = (edge_root / "heartbeat.go").read_text(encoding="utf-8")
    edge_hb_compare_source = (edge_root / "heartbeat_compare.go").read_text(encoding="utf-8")
    router_source = (SCRIPT.parents[2] / "src" / "trusted_router" / "services" / "fastpath_heartbeat.py").read_text(encoding="utf-8")
    assert comparison_day.DIFF_LINE["settle"] + " authorization_id=" in edge_settle_source
    assert comparison_day.DIFF_LINE["edge_heartbeat"] + " authorization_id=" in edge_hb_compare_source
    assert f"metric={comparison_day.METRIC['edge_heartbeat']} " in edge_hb_source
    assert "heartbeat_apart" not in edge_hb_source and "heartbeat_apart" not in edge_hb_compare_source
    assert comparison_day.DIFF_LINE["heartbeat"] + " authorization_id=" in router_source


def test_served_option_is_required_and_validated(tmp_path: Path) -> None:
    log = tmp_path / "log"
    log.write_text("", encoding="utf-8")
    with pytest.raises(SystemExit) as missing:
        comparison_day.main(["--of", "heartbeat", "--start", "2026-12-23T04:26:40Z", str(log)])
    assert missing.value.code == 2

    parsed = comparison_day.read_served([
        "\n",
        "inst-a 2026-12-23T04:26:40Z\n",
        "inst-b\t2026-12-23T06:26:40.123+02:00\n",
    ])
    assert parsed == {"inst-a": [START], "inst-b": [START + 123]}

    for bad in (
        ["inst-a 2026-12-23T04:26:40\n"],
        ["\t2026-12-23T04:26:40Z\n"],
        ["inst-a\n"],
        ["inst-a 2026-12-23T04:26:40Z extra\n"],
        ["inst-a not-a-time\n"],
    ):
        with pytest.raises(ValueError):
            comparison_day.read_served(bad)
    # A line whose first column is empty names no instance, whatever follows:
    # its second word is not taken for one.
    with pytest.raises(ValueError, match="served line 1: missing instance"):
        comparison_day.read_served([" inst-a 2026-12-23T04:26:40Z\n"])

    bad_file = tmp_path / "bad_served"
    bad_file.write_text("inst-a 2026-12-23T04:26:40\n", encoding="utf-8")
    with pytest.raises(SystemExit) as bad_exit:
        comparison_day.main(["--of", "heartbeat", "--start", "2026-12-23T04:26:40Z", "--served", str(bad_file), str(log)])
    assert bad_exit.value.code == 2


def test_lines_without_an_instance_are_faults() -> None:
    base = _served(of="settle")
    served = _served_for(base, "settle")

    no_inst_totals = f"metric=edge_settles process=b2 last=1 at_ms={START + MINUTE} totals={{\"arrived\":5,\"same\":5}}\n"
    found = _day([*base, no_inst_totals], "settle", served=served)
    assert not found["whole"] and not found["counts"]
    assert found["first_of_them"] == [f"totals line for process b2 at {START + MINUTE} has no instance"]

    tab_totals = f"\tINFO trusted_router metric=edge_settles process=b2 last=1 at_ms={START + MINUTE} totals={{\"arrived\":5,\"same\":5}}\n"
    found_tab = _day([*base, tab_totals], "settle", served=served)
    assert not found_tab["whole"] and not found_tab["counts"]
    assert found_tab["first_of_them"] == [f"totals line for process b2 at {START + MINUTE} has no instance"]

    no_inst_apart = _apart(1, "failed.busy", "-", process="a1", of="settle", instance="")
    found_apart = _day([*base, no_inst_apart], "settle", served=served)
    assert not found_apart["whole"] and not found_apart["counts"]
    assert found_apart["wrong"] == {"failed.busy": 1} and found_apart["apart"] == 1
    assert any("has no instance" in fault for fault in found_apart["first_of_them"])

    no_inst_diff = _diff("gwa-1", "settle", instance="")
    found_diff = _day([*base, no_inst_diff], "settle", served=served)
    assert not found_diff["whole"] and not found_diff["counts"]
    assert found_diff["wrong"] == {"differs": 1}
    assert any("has no instance" in fault for fault in found_diff["first_of_them"])


def test_two_line_day_fails_when_platform_served_outside_it() -> None:
    """The reviewer's two-line day fails once the platform reports requests outside it,
    faulting once per instance and ten minutes rather than once per request."""
    lines = [
        f"inst-a1 metric=heartbeat_rules process=a1 last=0 at_ms={START + 12 * HOUR} totals={{}}\n",
        f"inst-a1 metric=heartbeat_rules process=a1 last=1 at_ms={START + 12 * HOUR + MINUTE} "
        'totals={"arrived":1000,"same":1000}\n',
    ]
    served = {
        "inst-a1": [
            START + 12 * HOUR + 30_000,
            START + 13 * HOUR + MINUTE,
            START + 13 * HOUR + 2 * MINUTE,
            START + 18 * HOUR + MINUTE,
        ],
    }
    found = _day(lines, "heartbeat", served=served)
    assert not found["whole"] and not found["counts"]
    assert found["faults"] == 4
    assert found["first_of_them"] == [
        f"instance inst-a1 served at {START + 13 * HOUR + MINUTE} with no totals line",
        f"instance inst-a1 served at {START + 18 * HOUR + MINUTE} with no totals line",
        f"no totals line reported from {START} to {START + 12 * HOUR}",
        f"no totals line reported from {START + 12 * HOUR + MINUTE} to {END}",
    ]

    # Exact ten-minute boundary: covered at t + 10 min, faulted at t + 10 min + 1 ms.
    base = _served("b2", got=1002)
    base_served = _served_for(base)
    fresh = [
        _line(START + 20 * MINUTE, "c1", same=1),
        *(_line(at, "c1", same=1) for at in range(START + 25 * MINUTE, END, 5 * MINUTE)),
        _line(END + MINUTE, "c1", same=1),
    ]
    assert _day([*base, *fresh], served={**base_served, "inst-c1": [START + 10 * MINUTE]})["counts"]
    miss = _day([*base, *fresh], served={**base_served, "inst-c1": [START + 10 * MINUTE - 1]})
    assert not miss["counts"]
    assert miss["first_of_them"] == [f"instance inst-c1 served at {START + 10 * MINUTE - 1} with no totals line"]

    # C1 / Finding 3: a last=1 line covers a served time t only within ten
    # minutes of t (the same bound as any totals line), never 24 minutes later
    # or twelve hours later.
    assert _day(
        [*base, _line(START + 11 * MINUTE, "d1", last=1, same=1)],
        served={**base_served, "inst-d1": [START + MINUTE]},
    )["counts"]
    late_last_1ms = _day(
        [*base, _line(START + 11 * MINUTE + 1, "d1", last=1, same=1)],
        served={**base_served, "inst-d1": [START + MINUTE]},
    )
    assert not late_last_1ms["whole"] and not late_last_1ms["counts"]
    assert late_last_1ms["first_of_them"] == [f"instance inst-d1 served at {START + MINUTE} with no totals line"]

    late_last_24m = _day(
        [*base, _line(START + 25 * MINUTE, "d1", last=1, same=1)],
        served={**base_served, "inst-d1": [START + MINUTE]},
    )
    assert not late_last_24m["whole"] and not late_last_24m["counts"]
    assert late_last_24m["first_of_them"] == [f"instance inst-d1 served at {START + MINUTE} with no totals line"]

    # Finding 3 reproducer: 00:01 and 12:00:30 served, empty totals at noon,
    # last=1 at 12:01 with 1,000 comparisons must NOT pass.
    twelve_hour_gap = _day(
        [
            f"inst-a1 metric=heartbeat_rules process=a1 last=0 at_ms={START + 12 * HOUR} totals={{}}\n",
            f"inst-a1 metric=heartbeat_rules process=a1 last=1 at_ms={START + 12 * HOUR + MINUTE} "
            'totals={"arrived":1000,"same":1000}\n',
        ],
        "heartbeat",
        served={"inst-a1": [START + MINUTE, START + 12 * HOUR + 30_000]},
    )
    assert not twelve_hour_gap["whole"] and not twelve_hour_gap["counts"]
    assert twelve_hour_gap["first_of_them"] == [
        f"instance inst-a1 served at {START + MINUTE} with no totals line",
        f"no totals line reported from {START} to {START + 12 * HOUR}",
        f"no totals line reported from {START + 12 * HOUR + MINUTE} to {END}",
    ]


def test_instance_that_served_with_no_lines_is_faulted_and_explainable() -> None:
    lines = _served()
    base_served = _served_for(lines)
    served = {
        **base_served,
        "inst-ghost": [START + MINUTE, START + 2 * MINUTE, START + 15 * MINUTE],
    }
    found = _day(lines, served=served)
    assert not found["whole"] and not found["counts"]
    assert found["ended_by_force"] == {"inst-ghost": START + 15 * MINUTE}
    assert found["unexplained"] == ["inst-ghost"]
    assert found["first_of_them"] == [
        f"instance inst-ghost served at {START + MINUTE} with no totals line",
        f"instance inst-ghost served at {START + 15 * MINUTE} with no totals line",
    ]

    explained = _day(lines, explained=("inst-ghost",), served=served)
    assert explained["whole"] and explained["counts"]
    assert explained["ended_by_force"] == {"inst-ghost": START + 15 * MINUTE}
    assert explained["unexplained"] == []

    # No-process instances count together with forced processes against the limit of five.
    forced_procs = [_line(START + MINUTE, f"b{i}", same=3) for i in range(3)]
    served_five = {
        **_served_for([*lines, *forced_procs]),
        "inst-g1": [START + MINUTE],
        "inst-g2": [START + MINUTE],
    }
    five = _day([*lines, *forced_procs], explained=("b0", "b1", "b2", "inst-g1", "inst-g2"), served=served_five)
    assert five["counts"] and len(five["ended_by_force"]) == 5

    served_six = {**served_five, "inst-g3": [START + MINUTE]}
    six = _day([*lines, *forced_procs], explained=("b0", "b1", "b2", "inst-g1", "inst-g2", "inst-g3"), served=served_six)
    assert not six["whole"] and not six["counts"]
    assert six["first_of_them"] == ["6 processes were ended by force, more than 5"]


def test_sampled_out_instance_with_totals_is_not_a_fault_and_counts() -> None:
    """Finding 10 / C6: --served comes from a tenth-sampled log, so an instance
    with totals lines that is absent from --served (or has no in-day served row)
    is not a fault, and its counts count."""
    base = _served()
    served_without_b2 = _served_for(base)

    # Replacement process serves one fast settle, reports it, and drains cleanly;
    # omitted from the tenth-sampled balancer log.
    lines = [*base, _line(START + MINUTE, "b2", same=1), _line(START + 2 * MINUTE, "b2", last=1, same=5)]
    found = _day(lines, served=served_without_b2)
    assert found["whole"] and found["counts"]
    assert found["arrived"] == 1205 and found["compared"] == 1198 + 4

    # A wrong end on an instance absent from --served still fails the day.
    bad_unsampled = [*base, _line(START + MINUTE, "b2", last=1, same=1, failed=1)]
    found_bad = _day(bad_unsampled, served=served_without_b2)
    assert found_bad["whole"] and not found_bad["counts"]
    assert found_bad["wrong"] == {"failed": 1}

    # A process that finished cleanly before the day does not need to appear in --served.
    before_only = [*base, _line(START - MINUTE, "c3", last=1, same=10)]
    assert _day(before_only, served=served_without_b2)["counts"]

    # An instance seen in --served only before the day that counted requests in
    # the day is not a fault either, and its counts count.
    only_before = {**served_without_b2, "inst-b2": [START - 5 * MINUTE]}
    in_day_work = [*base, _line(START + MINUTE, "b2", same=1), _line(START + 2 * MINUTE, "b2", last=1, same=5)]
    ok_before = _day(in_day_work, served=only_before)
    assert ok_before["whole"] and ok_before["counts"]
    assert ok_before["arrived"] == 1205 and ok_before["compared"] == 1198 + 4


def test_process_stopped_before_start_without_last_is_ended_by_force() -> None:
    base = _served()
    base_served = _served_for(base)

    # Stopped before start without last=1, and its instance served within the day.
    pre = _line(START - MINUTE, "b0", last=0, same=10)
    served = {**base_served, "inst-b0": [START + 30_000]}
    found = _day([*base, pre], served=served)
    assert not found["whole"] and not found["counts"]
    assert found["ended_by_force"] == {"b0": START - MINUTE}
    assert found["unexplained"] == ["b0"]

    # Explaining b0 allows serving within ten minutes of its last line, not later.
    assert _day([*base, pre], explained=("b0",), served=served)["counts"]
    late = _day([*base, pre], explained=("b0",), served={**base_served, "inst-b0": [START + 20 * MINUTE]})
    assert not late["whole"] and not late["counts"]
    assert late["first_of_them"] == [f"instance inst-b0 served at {START + 20 * MINUTE} with no totals line"]

    # Stopped before start without last=1 with an open request, even if the instance did not serve in the day.
    pre_open = _line(START - MINUTE, "b1", last=0, same=10, open_=2)
    found_open = _day([*base, pre_open], served=base_served)
    assert found_open["ended_by_force"] == {"b1": START - MINUTE}
    assert found_open["unexplained"] == ["b1"]
    assert found_open["first_of_them"] == [f"process b1 has 2 at {START - MINUTE} that arrived and did not end"]
    assert not _day([*base, pre_open], explained=("b1",), served=base_served)["whole"]

    # Stopped before start without last=1, nothing open, instance did not serve in the day: ignored.
    assert _day([*base, pre], served=base_served)["counts"]

    # Six such processes vanish no longer and fail the limit of five even when all are explained.
    names = [f"c{i}" for i in range(6)]
    six_pre = [_line(START - MINUTE, name, last=0, same=5) for name in names]
    six_served = {**base_served, **{f"inst-{name}": [START + 30_000] for name in names}}
    assert _day([*base, *six_pre[:5]], explained=tuple(names[:5]), served={**base_served, **{f"inst-{n}": [START + 30_000] for n in names[:5]}})["counts"]
    six_found = _day([*base, *six_pre], explained=tuple(names), served=six_served)
    assert not six_found["whole"] and not six_found["counts"]
    assert six_found["first_of_them"] == ["6 processes were ended by force, more than 5"]


def test_apart_line_past_last_totals_counts_even_when_explained() -> None:
    """The reviewer's input from item 2: an explained stop cannot hide an apart failure
    written after the process's last totals line."""
    base = _served("a1", "settle", got=1002)
    lines = [
        *base,
        _line(START + MINUTE, "cc", of="settle", same=53),
        _apart(1, "failed.busy", "-", process="cc", of="settle"),
    ]
    served = {**_served_for(base, "settle"), "inst-cc": [START + 30_000, START + 90_000]}
    found, apart_ids = comparison_day.day(lines, "settle", START, END, served, explained=("cc",))
    assert found["whole"] and not found["counts"]
    assert found["wrong"] == {"failed.busy": 1}
    assert found["ends"]["failed.busy"] == 1
    assert found["apart"] == 1
    assert apart_ids == ["-"]

    # A non-failed apart line past last totals is still added to ends and apart.
    hb_base = _served("a1", "heartbeat", got=1002)
    hb_lines = [
        *hb_base,
        _line(START + MINUTE, "cc", of="heartbeat", same=10),
        _apart(1, "no_verdict", "gwa-late", process="cc", of="heartbeat"),
    ]
    hb_served = {**_served_for(hb_base, "heartbeat"), "inst-cc": [START + 30_000]}
    hb_found, hb_apart = comparison_day.day(hb_lines, "heartbeat", START, END, hb_served, explained=("cc",))
    assert hb_found["counts"] and hb_found["ends"]["no_verdict"] == 1 and hb_apart == ["gwa-late"]

    # Missing numbers before a past apart line are still faulted.
    gap_lines = [
        *hb_base,
        _line(START + MINUTE, "cc", of="heartbeat", same=10),
        _apart(2, "no_verdict", "gwa-two", process="cc", of="heartbeat"),
    ]
    gap_found, gap_apart = comparison_day.day(gap_lines, "heartbeat", START, END, hb_served, explained=("cc",))
    assert not gap_found["whole"] and not gap_found["counts"]
    assert gap_found["first_of_them"] == ["process cc has no line of its no_verdict number 1"]
    assert gap_found["ends"]["no_verdict"] == 2 and gap_apart == ["gwa-two"]

    # A post-day apart line already reflected in a post-day totals line does not taint today.
    post_lines = [
        *base,
        _line(END + 5 * MINUTE, "a1", of="settle", same=1002, failed_busy=1).replace('"failed_busy"', '"failed.busy"'),
        _apart(1, "failed.busy", "gwa-tomorrow", process="a1", of="settle"),
    ]
    post_found, post_apart = comparison_day.day(post_lines, "settle", START, END, _served_for(base, "settle"))
    assert post_found["counts"] and post_found["wrong"] == {} and post_apart == []


@pytest.mark.parametrize("of", ["settle", "heartbeat", "edge_heartbeat"])
def test_differs_line_past_totals_counts_even_when_explained(of: str) -> None:
    p_a = HB_PROC_A if of == "edge_heartbeat" else "a1"
    p_b = HB_PROC_B if of == "edge_heartbeat" else "b2"
    p_c = HB_PROC_C if of == "edge_heartbeat" else "cc"
    start_a = [_systemd_start(START - HOUR, p_a, "inst-a1")] if of == "edge_heartbeat" else []
    start_c = [_systemd_start(START + 10_000, p_c, "inst-cc")] if of == "edge_heartbeat" else []
    base = [*start_a, *_served(p_a, of, got=1002, instance="inst-a1")]
    lines = [
        *base,
        *start_c,
        _line(START + MINUTE, p_c, of=of, instance="inst-cc", same=53),
        _diff("gwa-diff", of, instance="inst-cc", invocation=p_c if of == "edge_heartbeat" else None),
    ]
    served = {**_served_for(base, of), "inst-cc": [START + 30_000, START + 90_000]}
    exp_c = f"inst-cc/{_inv(p_c)}" if of == "edge_heartbeat" else p_c
    found = _day(lines, of, explained=(exp_c,), served=served)
    assert found["whole"] and not found["counts"]
    assert found["wrong"] == {"differs": 1}

    # A differs already counted in totals is not double-counted; a second uncounted one is added.
    one_in_totals = [*start_a, *_served(p_a, of, got=1002, instance="inst-a1", differs=1), _diff("gwa-1", of, instance="inst-a1")]
    assert _day(one_in_totals, of)["wrong"] == {"differs": 1}
    two_lines = [*one_in_totals, _diff("gwa-2", of, instance="inst-a1")]
    assert _day(two_lines, of)["wrong"] == {"differs": 2}

    # A post-day differs line (timestamped after END) counts for nothing.
    post = [
        *base,
        _line(END + 5 * MINUTE, p_a, of=of, instance="inst-a1", same=1002, differs=1),
        _diff("gwa-post", of, instance="inst-a1", at=END + 5 * MINUTE),
    ]
    assert _day(post, of, served=_served_for(base, of))["counts"]

    # Finding 4 / C2: process A writes an in-day differs after its last totals
    # and stops for an explained reason; process B on the SAME instance reports
    # a clean closing line, then increments differs 5 minutes after the day with
    # B's individual differs line lost. B's post-day increment must NOT absorb A's.
    if of == "edge_heartbeat":
        shared_b = [
            _systemd_start(START + 3 * MINUTE, p_b, "inst-shared"),
            _line(START + 4 * MINUTE, p_b, of=of, instance="inst-shared", same=1),
            *(_line(at, p_b, of=of, instance="inst-shared", same=1199) for at in range(START + 5 * MINUTE, END, 5 * MINUTE)),
            _line(END + MINUTE, p_b, of=of, instance="inst-shared", same=1200),
        ]
        finding4 = [
            _systemd_start(START - HOUR, p_a, "inst-shared"),
            _line(START - MINUTE, p_a, of=of, instance="inst-shared", same=10),
            _line(START + MINUTE, p_a, of=of, instance="inst-shared", same=20),
            _diff("gwa-from-a", of, instance="inst-shared", at=START + 2 * MINUTE, invocation=p_a),
            *shared_b,
            _line(END + 5 * MINUTE, p_b, of=of, instance="inst-shared", same=1200, differs=1),
        ]
        exp_a = f"inst-shared/{_inv(p_a)}"
    else:
        shared_b = _served(p_b, of, got=1200, instance="inst-shared")
        finding4 = [
            *shared_b,
            _line(END + 5 * MINUTE, p_b, of=of, instance="inst-shared", same=1200, differs=1),
            _line(START + MINUTE, p_a, of=of, instance="inst-shared", same=20),
            _diff("gwa-from-a", of, instance="inst-shared", at=START + 2 * MINUTE),
        ]
        exp_a = p_a
    found4 = _day(
        finding4,
        of,
        explained=(exp_a,),
        served=_served_for(shared_b, of),
    )
    assert found4["whole"] and not found4["counts"]
    assert found4["wrong"] == {"differs": 1}

    # Finding 11 / C2: a differs 5 minutes before midnight, already counted in
    # the last pre-midnight totals, whose individual line remains in the 10-min
    # pre-day padding, must NOT spoil the next day.
    pre_day_totals = _served(p_a, of, got=1200, instance="inst-a1", differs=1)
    pre_day_totals[0] = _line(START - MINUTE, p_a, of=of, instance="inst-a1", same=0, differs=1)
    pre_day_totals[1] = _line(START + MINUTE, p_a, of=of, instance="inst-a1", same=1, differs=1)
    finding11 = [
        *start_a,
        *pre_day_totals,
        _diff("gwa-before-midnight", of, instance="inst-a1", at=START - 5 * MINUTE),
    ]
    found11 = _day(finding11, of, served=_served_for(pre_day_totals, of))
    assert found11["whole"] and found11["counts"] and found11["wrong"] == {}

    # A pre-day differs on another instance that ended before START counts for nothing.
    old_inst_lines = (
        [
            _systemd_start(START - HOUR, p_c, "inst-gone"),
            _diff("gwa-old-inst", of, instance="inst-gone", at=START - 5 * MINUTE, invocation=p_c),
            _line(START - 2 * MINUTE, p_c, last=1, of=of, instance="inst-gone", differs=1),
        ]
        if of == "edge_heartbeat"
        else [_diff("gwa-old-inst", of, instance="inst-gone", at=START - 5 * MINUTE)]
    )
    found11_other = _day(
        [*base, *old_inst_lines],
        of,
        served=_served_for(base, of),
    )
    assert found11_other["whole"] and found11_other["counts"] and found11_other["wrong"] == {}

    # A differs line missing its timestamp is a fault and still counts as differs.
    no_ts = _day(
        [*base, _diff("gwa-no-ts", of, instance="inst-a1", at=None)],
        of,
        served=_served_for(base, of),
    )
    assert not no_ts["whole"] and not no_ts["counts"]
    assert no_ts["wrong"] == {"differs": 1}
    assert any("has no timestamp" in fault for fault in no_ts["first_of_them"])

    # A line whose node/instance is omitted is a fault.
    ts_first_diff = _diff("gwa-no-inst", of, instance="", at=START + MINUTE)
    found_ts_first = _day([*base, ts_first_diff], of, served=_served_for(base, of))
    assert not found_ts_first["whole"] and not found_ts_first["counts"]
    assert found_ts_first["wrong"] == {"differs": 1}
    want_no_node = "has no node" if of == "edge_heartbeat" else "has no instance"
    assert any(want_no_node in fault for fault in found_ts_first["first_of_them"])

    # Finding 4 / C7: a 23:59 differs line that first appears in totals at 00:01
    # counts ONCE (by its own line), never twice.
    late_diff_lines = [
        *base[:-1],
        _line(END + MINUTE, p_a, of=of, instance="inst-a1", same=1002, differs=1),
        _diff("gwa-2359", of, instance="inst-a1", at=END - MINUTE),
    ]
    found_2359 = _day(late_diff_lines, of, served=_served_for(base, of))
    assert found_2359["whole"] and not found_2359["counts"]
    assert found_2359["wrong"] == {"differs": 1} and found_2359["ends"]["differs"] == 1

    # Section 8.1: a difference that ended between the lines straddling START
    # counts against the day (while its timestamped pre-day line means no line
    # was lost, so whole stays True).
    carry_in = [
        *start_a,
        _line(START - MINUTE, p_a, of=of, instance="inst-a1", same=0),
        _line(START + MINUTE, p_a, of=of, instance="inst-a1", same=1, differs=1),
        *(_line(at, p_a, of=of, instance="inst-a1", same=1001, differs=1) for at in range(START + 5 * MINUTE, END, 5 * MINUTE)),
        _line(END + MINUTE, p_a, of=of, instance="inst-a1", same=1002, differs=1),
        _diff("gwa-prev-2359", of, instance="inst-a1", at=START - MINUTE),
    ]
    found_carry = _day(carry_in, of, served=_served_for(carry_in, of))
    assert found_carry["whole"] and not found_carry["counts"] and found_carry["wrong"] == {"differs": 1}

    # Same start-boundary differs with no diff line at all fails the day and
    # faults for the missing boundary line.
    carry_in_dropped = carry_in[:-1]
    found_carry_dropped = _day(carry_in_dropped, of, served=_served_for(carry_in_dropped, of))
    assert not found_carry_dropped["whole"] and not found_carry_dropped["counts"]
    assert found_carry_dropped["wrong"] == {"differs": 1}
    assert any("across the day boundary" in fault for fault in found_carry_dropped["first_of_them"])

    # End-boundary differs with dropped diff line fails the day and faults for
    # the missing boundary line.
    end_boundary_dropped = [*base[:-1], _line(END + MINUTE, p_a, of=of, instance="inst-a1", same=1002, differs=1)]
    found_end_dropped = _day(end_boundary_dropped, of, served=_served_for(base, of))
    assert not found_end_dropped["whole"] and not found_end_dropped["counts"]
    assert found_end_dropped["wrong"] == {"differs": 1}
    assert any("across the day boundary" in fault for fault in found_end_dropped["first_of_them"])

    # A restarted process first seen inside the day with {"arrived":1,"differs":1}
    # and a dropped diff line (e.g. Go shutdown deadline) counts from zero and fails
    # the day, even alongside 1,200 clean comparisons elsewhere.
    p_d = HB_PROC_D if of == "edge_heartbeat" else "c2"
    start_c1 = [_systemd_start(START, p_c, "inst-c1")] if of == "edge_heartbeat" else []
    for restart_lines in (
        [_line(START + 3 * MINUTE, p_c, last=1, of=of, instance="inst-c1", differs=1)],
        [_line(START, p_c, last=1, of=of, instance="inst-c1", differs=1)],
        [
            _line(START + 3 * MINUTE, p_c, last=0, of=of, instance="inst-c1", differs=1),
            _line(START + 4 * MINUTE, p_c, last=1, of=of, instance="inst-c1", differs=1),
        ],
    ):
        clean_other = [*start_a, *_served(p_a, of, got=1200, instance="inst-a1")]
        combined = [*clean_other, *start_c1, *restart_lines]
        res_restart = _day(combined, of, served=_served_for(combined, of))
        assert not res_restart["counts"], (of, restart_lines)
        assert not res_restart["whole"], (of, restart_lines)
        assert res_restart["wrong"] == {"differs": 1}, (of, restart_lines)
        assert any("totals report 1 differs within the day" in fault for fault in res_restart["first_of_them"])

    # A brand-new process whose first report lands after END with differs=1 also
    # counts from zero, fails the day, and faults when its diff line is missing.
    start_d = [_systemd_start(END - 30_000, p_d, "inst-c2")] if of == "edge_heartbeat" else []
    post_new = [
        *start_a,
        *_served(p_a, of, got=1200, instance="inst-a1"),
        *start_d,
        _line(END + MINUTE, p_d, last=1, of=of, instance="inst-c2", differs=1),
    ]
    res_post_new = _day(post_new, of, served=_served_for(post_new, of))
    assert not res_post_new["whole"] and not res_post_new["counts"]
    assert res_post_new["wrong"] == {"differs": 1}
    assert any("across the day boundary" in fault for fault in res_post_new["first_of_them"])

    # C7: sum across processes on one instance of within-day differs exceeding
    # timestamped within-day differs lines is a fault, and both differs
    # reported by totals count in wrong.
    if of == "edge_heartbeat":
        p2 = [
            _systemd_start(START, p_b, "inst-two"),
            _line(START + 2 * MINUTE, p_b, of=of, instance="inst-two", same=1),
            _line(START + 3 * MINUTE, p_b, last=1, of=of, instance="inst-two", same=2, differs=1),
            _pass_line(START + 3 * MINUTE, p_b, started_ms=START, last=1, instance="inst-two", passes=3),
        ]
        p1 = [
            _systemd_start(START + 4 * MINUTE, p_a, "inst-two"),
            _line(START + 5 * MINUTE, p_a, of=of, instance="inst-two", same=1, differs=1),
            *(_line(at, p_a, of=of, instance="inst-two", same=1001, differs=1) for at in range(START + 10 * MINUTE, END, 5 * MINUTE)),
            _line(END + MINUTE, p_a, of=of, instance="inst-two", same=1002, differs=1),
        ]
        only_one_line = _day(
            [*p1, *p2, _diff("gwa-only-1", of, instance="inst-two", at=START + 5 * MINUTE, invocation=p_a)],
            of,
            served=_served_for(p1, of),
        )
        assert not only_one_line["whole"] and not only_one_line["counts"]
        assert only_one_line["wrong"] == {"differs": 2}
        assert any("totals report 1 differs within the day" in fault for fault in only_one_line["first_of_them"])
        both_lines = _day(
            [
                *p1,
                *p2,
                _diff("gwa-only-1", of, instance="inst-two", at=START + 5 * MINUTE, invocation=p_a),
                _diff("gwa-only-2", of, instance="inst-two", at=START + 2 * MINUTE, invocation=p_b),
            ],
            of,
            served=_served_for(p1, of),
        )
    else:
        p1 = _served(p_a, of, got=1002, instance="inst-two", differs=1)
        p2 = [
            _line(START + 2 * MINUTE, p_b, of=of, instance="inst-two", same=1),
            _line(START + 3 * MINUTE, p_b, last=1, of=of, instance="inst-two", same=2, differs=1),
        ]
        only_one_line = _day([*p1, *p2, _diff("gwa-only-1", of, instance="inst-two")], of, served=_served_for(p1, of))
        assert not only_one_line["whole"] and not only_one_line["counts"]
        assert only_one_line["wrong"] == {"differs": 2}
        assert any("totals report 2 differs within the day" in fault for fault in only_one_line["first_of_them"])
        both_lines = _day(
            [*p1, *p2, _diff("gwa-only-1", of, instance="inst-two"), _diff("gwa-only-2", of, instance="inst-two")],
            of,
            served=_served_for(p1, of),
        )
    assert both_lines["whole"] and not both_lines["counts"]
    assert both_lines["wrong"] == {"differs": 2}


@pytest.mark.parametrize("of", ["settle", "heartbeat", "edge_heartbeat"])
def test_day_boundaries_are_half_open_start_inclusive_end_exclusive(of: str) -> None:
    """Finding 5 / C8: every in-day test is start <= t < end with millisecond
    flooring, so an event 500 us after midnight belongs only to the next day."""
    next_start, next_end = END, END + DAY
    p_a = HB_PROC_A if of == "edge_heartbeat" else "a1"
    start_a = [_systemd_start(START - HOUR, p_a, "inst-a1")] if of == "edge_heartbeat" else []
    # Two consecutive clean days for one process.
    day1_lines = [*start_a, *_served(p_a, of, got=1002, instance="inst-a1")]
    day2_lines = [
        *start_a,
        _line(next_start - MINUTE, p_a, of=of, instance="inst-a1", same=1001),
        _line(next_start + MINUTE, p_a, of=of, instance="inst-a1", same=1002),
        *(_line(at, p_a, of=of, instance="inst-a1", same=2002) for at in range(next_start + 5 * MINUTE, next_end, 5 * MINUTE)),
        _line(next_end + MINUTE, p_a, of=of, instance="inst-a1", same=2003),
    ]
    # Exact Finding 5 reproducer: 500 microseconds after midnight (END + 0.5 ms),
    # floored to END. Must NOT spoil Day 1, and MUST spoil Day 2.
    end_plus_500us = (
        dt.datetime.fromtimestamp(END / 1000, tz=dt.UTC).strftime("%Y-%m-%dT%H:%M:%S") + ".000500Z"
    )
    assert comparison_day.milliseconds(end_plus_500us) == END
    diff_name = comparison_day.DIFF_LINE[of]
    if of == "edge_heartbeat":
        diff_after_midnight = (
            f"inst-a1\t{end_plus_500us}\t{_inv(p_a)}\t\t{diff_name} authorization_id=gwa-500us seq=2 what=accept_vs_refuse "
            "edge_status=200 edge_reason=accepted python_status=409 python_reason=already_terminal trace=-\n"
        )
    else:
        diff_after_midnight = f"inst-a1 {end_plus_500us} {diff_name} authorization_id=gwa-500us\n"
    d1, _ = comparison_day.day([*day1_lines, diff_after_midnight], of, START, END, _served_for(day1_lines, of))
    assert d1["whole"] and d1["counts"] and d1["wrong"] == {}
    d2_served = {"inst-a1": [next_start + 5 * MINUTE]}
    d2, _ = comparison_day.day([*day2_lines, diff_after_midnight], of, next_start, next_end, d2_served)
    assert d2["whole"] and not d2["counts"] and d2["wrong"] == {"differs": 1}

    # A difference 1 ms before midnight belongs to Day 1 and NOT Day 2.
    diff_before_midnight = _diff("gwa-end-minus-1", of, instance="inst-a1", at=END - 1)
    d1_hit, _ = comparison_day.day([*day1_lines, diff_before_midnight], of, START, END, _served_for(day1_lines, of))
    assert d1_hit["whole"] and not d1_hit["counts"] and d1_hit["wrong"] == {"differs": 1}
    d2_clean, _ = comparison_day.day([*day2_lines, diff_before_midnight], of, next_start, next_end, d2_served)
    assert d2_clean["whole"] and d2_clean["counts"] and d2_clean["wrong"] == {}

    # Served time at END (or END + 500 us) is outside Day 1 and inside Day 2.
    next_start_lines = [_systemd_start(next_start, HB_PROC_B, "inst-next")] if of == "edge_heartbeat" else []
    d1_served_end, _ = comparison_day.day(
        [*day1_lines, *next_start_lines], of, START, END, {**_served_for(day1_lines, of), "inst-next": [END]},
    )
    assert d1_served_end["whole"] and d1_served_end["counts"]
    d2_served_start, _ = comparison_day.day(
        [*day2_lines, *next_start_lines], of, next_start, next_end, {**d2_served, "inst-next": [next_start]},
    )
    assert not d2_served_start["whole"] and not d2_served_start["counts"]
    if of == "edge_heartbeat":
        assert f"inst-next/{_inv(HB_PROC_B)}" in d2_served_start["ended_by_force"]
        d2_no_start, _ = comparison_day.day(
            day2_lines, of, next_start, next_end, {**d2_served, "inst-next": [next_start]},
        )
        assert not d2_no_start["whole"] and not d2_no_start["counts"]
        assert any("with no process start line" in fault for fault in d2_no_start["first_of_them"])
    else:
        assert "inst-next" in d2_served_start["ended_by_force"]

    # Totals line at END is excluded from Day 1's surely_within (so compared is
    # 999), while a differs reflected at END counts against Day 1 per section
    # 8.1 and faults when its individual differs line is missing.
    at_end_totals = [
        *start_a,
        _line(START - MINUTE, p_a, of=of, instance="inst-a1", same=0),
        _line(START + MINUTE, p_a, of=of, instance="inst-a1", same=1),
        *(_line(at, p_a, of=of, instance="inst-a1", same=1000) for at in range(START + 5 * MINUTE, END, 5 * MINUTE)),
        _line(END, p_a, of=of, instance="inst-a1", same=1001, differs=1),
    ]
    d1_at_end, _ = comparison_day.day(at_end_totals, of, START, END, _served_for(at_end_totals, of))
    assert d1_at_end["compared"] == 999 and not d1_at_end["whole"] and not d1_at_end["counts"]
    assert d1_at_end["wrong"] == {"differs": 1}

    # Even with >= 1,000 comparisons strictly within the day, differs at END fails Day 1
    # and faults when its individual differs line is missing.
    at_end_enough = [
        *start_a,
        _line(START - MINUTE, p_a, of=of, instance="inst-a1", same=0),
        _line(START + MINUTE, p_a, of=of, instance="inst-a1", same=1),
        *(_line(at, p_a, of=of, instance="inst-a1", same=1001) for at in range(START + 5 * MINUTE, END, 5 * MINUTE)),
        _line(END, p_a, of=of, instance="inst-a1", same=1002, differs=1),
    ]
    d1_end_enough, _ = comparison_day.day(at_end_enough, of, START, END, _served_for(at_end_enough, of))
    assert d1_end_enough["compared"] == 1000 and not d1_end_enough["whole"] and not d1_end_enough["counts"]
    assert d1_end_enough["wrong"] == {"differs": 1}


def test_answered_and_asked_ends_are_wrong_in_a_comparison_day() -> None:
    """Finding 5 / C3: answered and every asked.* end within the day are wrong
    for settle and heartbeat; edge_heartbeat rejects them outright as unknown
    words not emitted by the pinned Go writer."""
    # Exact Finding 5 scenario: 1,200 same + 80 answered = 1,280 arrivals.
    for of in ("settle", "heartbeat"):
        answered_day = _day(_served("a1", of, got=1200, answered=80), of)
        assert answered_day["whole"] and not answered_day["counts"], of
        assert answered_day["wrong"] == {"answered": 80}, of

    for word in ("asked.retry", "asked.failed", "asked.unknown", "asked"):
        lines = [line.replace('"asked_end"', f'"{word}"') for line in _served("a1", "settle", got=1200, asked_end=3)]
        found = _day(lines, "settle")
        assert found["whole"] and not found["counts"], word
        assert found["wrong"] == {word: 3}, word

    # Pre-day answered that does not grow during the day is not wrong for settle.
    pre_only = _served("a1", "settle", got=1200, answered=5)
    pre_only[0] = _line(START - MINUTE, "a1", of="settle", same=0, answered=5)
    pre_only[1] = _line(START + MINUTE, "a1", of="settle", same=1, answered=5)
    assert _day(pre_only, "settle")["counts"]

    # For edge_heartbeat, Go at a9ddb48eef emits neither answered nor asked.*;
    # every such line fails closed with an unknown-word fault.
    for word in ("answered", "asked.retry", "asked.failed", "asked.unknown", "asked"):
        lines = [
            _systemd_start(START - HOUR, HB_PROC_A, "inst-a1"),
            *(
                line.replace('"asked_end"', f'"{word}"')
                for line in _served(HB_PROC_A, "edge_heartbeat", got=1200, instance="inst-a1", asked_end=3)
            ),
        ]
        res = _day(lines, "edge_heartbeat", served={"inst-a1": [START + MINUTE]})
        assert not res["whole"] and not res["counts"], word
        assert any(f"unknown word {word!r}" in fault for fault in res["first_of_them"]), res["first_of_them"]


def test_totals_line_after_last_is_a_fault() -> None:
    """Finding 8 / C4: a process with any totals line after its last=1 line is
    a fault, whether last=1 occurred during the day or before the day started."""
    # Exact Finding 8 reproducer: last=1 with empty totals, then 1,001 arrivals
    # (1,000 same + 1 passed.no_rules).
    finding8 = [
        f"inst-a1 metric=edge_settles process=a1 last=1 at_ms={START + MINUTE} totals={{}}\n",
        f"inst-a1 metric=edge_settles process=a1 last=0 at_ms={START + 2 * MINUTE} "
        'totals={"arrived":1001,"same":1000,"passed.no_rules":1}\n',
    ]
    found8 = _day(finding8, "settle", served={"inst-a1": [START + MINUTE]})
    assert not found8["whole"] and not found8["counts"]
    assert any("after its last=1 line" in fault for fault in found8["first_of_them"])

    # Even if last=1 happened before the day's start, a subsequent totals line is a fault.
    base = _served("a1", "settle", got=1200)
    pre_last = [
        *base,
        _line(START - 2 * MINUTE, "b2", last=1, of="settle", same=0),
        _line(START + MINUTE, "b2", last=0, of="settle", same=5),
    ]
    found_pre = _day(pre_last, "settle", served=_served_for(base, "settle"))
    assert not found_pre["whole"] and not found_pre["counts"]
    assert any("process b2 has a totals line" in fault and "after its last=1 line" in fault for fault in found_pre["first_of_them"])

    # Finding 6 / C9: on an unsampled instance, a pre-day last=1 line with one
    # open request followed by a pre-day last=0 line closing it must still fault
    # (never skipped by early return).
    finding6 = [
        *base,
        _line(START - 2 * MINUTE, "f1", last=1, of="settle", instance="inst-unsampled", same=0, open_=1),
        _line(START - MINUTE, "f1", last=0, of="settle", instance="inst-unsampled", same=1, open_=0),
    ]
    found6 = _day(finding6, "settle", served=_served_for(base, "settle"))
    assert not found6["whole"] and not found6["counts"]
    assert any("process f1 has a totals line" in fault and "after its last=1 line" in fault for fault in found6["first_of_them"])

    # Also after the day on an unsampled instance.
    post_unsampled = [
        *base,
        _line(END + MINUTE, "f2", last=1, of="settle", instance="inst-unsampled-post", same=1),
        _line(END + 2 * MINUTE, "f2", last=0, of="settle", instance="inst-unsampled-post", same=2),
    ]
    found_post = _day(post_unsampled, "settle", served=_served_for(base, "settle"))
    assert not found_post["whole"] and not found_post["counts"]
    assert any("process f2 has a totals line" in fault and "after its last=1 line" in fault for fault in found_post["first_of_them"])


def test_hours_option_is_removed_and_day_is_always_24_hours(tmp_path: Path) -> None:
    """Finding 9 / C5: --hours is removed; a day is always 24 consecutive hours."""
    log, served_file = tmp_path / "log", tmp_path / "served"
    lines = _served(got=1200)
    log.write_text("".join(lines), encoding="utf-8")
    _write_served(served_file, _served_for(lines))

    with pytest.raises(SystemExit) as bad_cli:
        comparison_day.main([
            "--of", "heartbeat", "--start", "2026-12-23T04:26:40Z",
            "--served", str(served_file), "--hours", "1", str(log),
        ])
    assert bad_cli.value.code == 2

    with pytest.raises(ValueError, match="24 hours"):
        comparison_day.day(lines, "heartbeat", START, START + HOUR, _served_for(lines))


def test_impossible_totals_line_is_a_fault_and_counts_for_nothing() -> None:
    """The item 3 example: a first line with more ended than arrived must be a fault
    and count for nothing rather than turning 999 into 1,000."""
    lines = [
        f'inst-a1 metric=heartbeat_rules process=a1 last=0 at_ms={START + MINUTE} totals={{"arrived":0,"same":1}}\n',
        f'inst-a1 metric=heartbeat_rules process=a1 last=1 at_ms={START + 2 * MINUTE} totals={{"arrived":1000,"same":1000}}\n',
    ]
    found = _day(lines, served={"inst-a1": [START + MINUTE]})
    assert not found["whole"] and not found["counts"]
    assert found["compared"] == 0
    assert any("more than 0 arrived" in fault for fault in found["first_of_them"])

    # Every invalid value shape is rejected and cannot satisfy --served.
    for bad_totals in (
        '{"arrived":-1}',
        '{"arrived":2,"same":-1}',
        '{"arrived":1.5,"same":1}',
        '{"arrived":1,"same":true}',
        '{"arrived":"1","same":1}',
        '{"arrived":1,"same":null}',
        '{"arrived":5,"same":3,"not_leased":3}',
        '{"arrived":1,"arrived":1,"same":1}',
        "{not-json}",
    ):
        bad_line = f"inst-bad metric=heartbeat_rules process=bb last=1 at_ms={START + MINUTE} totals={bad_totals}\n"
        res = _day([*_served(), bad_line], served={**_served_for(_served()), "inst-bad": [START + 30_000]})
        assert not res["whole"] and not res["counts"]
        assert "inst-bad" in res["ended_by_force"]
        assert any("totals at" in fault for fault in res["first_of_them"])


def test_settle_passed_no_rules_is_wrong() -> None:
    lines = [line.replace('"passed_no_rules"', '"passed.no_rules"') for line in _served(of="settle", passed_no_rules=1)]
    found = _day(lines, "settle")
    assert found["whole"] and not found["counts"]
    assert found["wrong"] == {"passed.no_rules": 1}

    # Other passed.<reason> ends are not wrong.
    ok_lines = [line.replace('"passed_not_marked"', '"passed.not_marked"') for line in _served(of="settle", passed_not_marked=2)]
    ok = _day(ok_lines, "settle")
    assert ok["whole"] and ok["counts"] and ok["wrong"] == {}

    # passed.no_rules that happened only before the day is not wrong for this day.
    before_only = [
        _line(START - MINUTE, "a1", of="settle", same=0, passed_no_rules=1),
        _line(START + MINUTE, "a1", of="settle", same=1, passed_no_rules=1),
        *_served(of="settle", passed_no_rules=1)[2:],
    ]
    before_only = [line.replace('"passed_no_rules"', '"passed.no_rules"') for line in before_only]
    assert _day(before_only, "settle")["counts"]


def test_earlier_days_raise_the_least(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    lines = _served(got=1502)
    assert _day(lines)["least"] == 1000 and _day(lines)["counts"]
    # Half of 1,500 is 750, below 1,000, so 1,000 still governs.
    low = _day(lines, earlier=(1500,))
    assert low["least"] == 1000 and low["counts"]

    # Mean of 3,000 and 5,000 is 4,000; half is 2,000.
    short = _day(_served(got=2001), earlier=(3000, 5000))
    assert short["compared"] == 1999 and short["least"] == 2000 and not short["counts"]
    enough = _day(_served(got=2002), earlier=(3000, 5000))
    assert enough["compared"] == 2000 and enough["least"] == 2000 and enough["counts"]

    # Fractional half-mean rounds up: half of 2,001 is 1,000.5, so 1,000 is not enough and 1,001 is.
    assert not _day(_served(got=1002), earlier=(2001,))["counts"]
    odd_ok = _day(_served(got=1003), earlier=(2001,))
    assert odd_ok["least"] == 1001 and odd_ok["counts"]

    # Up to seven earlier days are accepted; eight or negative values are rejected.
    seven = _day(_served(got=2002), earlier=(4000,) * 7)
    assert seven["least"] == 2000 and seven["counts"]
    with pytest.raises(ValueError):
        _day(lines, earlier=(4000,) * 8)
    with pytest.raises(ValueError):
        _day(lines, earlier=(-1,))

    # CLI wiring for repeatable --earlier and the seven-day cap.
    log, served_file = tmp_path / "log", tmp_path / "served"
    ok_lines = _served(got=2002)
    log.write_text("".join(ok_lines), encoding="utf-8")
    _write_served(served_file, _served_for(ok_lines))
    base_args = ["--of", "heartbeat", "--start", "2026-12-23T04:26:40Z", "--served", str(served_file)]
    assert comparison_day.main([*base_args, "--earlier", "3000", "--earlier", "5000", str(log)]) == 0
    assert json.loads(capsys.readouterr().out)["least"] == 2000
    assert comparison_day.main([*base_args, "--earlier", "5000", str(log)]) == 1
    assert json.loads(capsys.readouterr().out)["least"] == 2500
    with pytest.raises(SystemExit) as too_many:
        comparison_day.main([*base_args, *sum((["--earlier", "1000"] for _ in range(8)), []), str(log)])
    assert too_many.value.code == 2


def test_edge_totals_with_held_back_is_read_and_ignored() -> None:
    held = {"arrived": 10, "same": 9, "failed.busy": 1}
    lines = _served("a1", "settle", held_back=held)
    found = _day(lines, "settle")
    assert found["whole"] and found["counts"]
    assert found["wrong"] == {} and found["ends"] == {"same": 1200}

    empty_held = _served("a1", "settle", held_back={})
    assert _day(empty_held, "settle")["counts"]

    # Exact Go edge totals line format with held_back.
    edge_line = (
        f"node-a fastpath edge settles total: metric=edge_settles process=a1 last=1 "
        f'at_ms={START + MINUTE} totals={{"arrived":2,"same":2}} held_back={{"arrived":1,"same":1}}\n'
    )
    (proc, (parsed_line,)), = comparison_day.read([edge_line], "settle")[0].items()
    assert proc == "a1" and parsed_line.instance == "node-a" and parsed_line.totals == {"arrived": 2, "same": 2}

    # Unexpected trailing fields that are not held_back={...} are still a fault.
    bad_tail = lines[1].rstrip("\n") + " extra={}\n"
    bad = _day([*lines, bad_tail], "settle", served=_served_for(lines, "settle"))
    assert not bad["whole"] and not bad["counts"]
    assert any("malformed edge_settles totals line" in fault for fault in bad["first_of_them"])


def test_edge_heartbeat_ends_and_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Edge heartbeat days count owner refusals, retries, row_changed, unanswered,
    and normal pass-throughs apart without apart lines, fail on wrong ends and
    diffs, and follow the same per-process rules as settles."""
    # Exact Go edge heartbeat totals format with systemd invocation id and held_back={}.
    inv_a = _inv(HB_PROC_A)
    edge_line = (
        f"node-a\t{_iso(START + MINUTE)}\t{inv_a}\t\tfastpath edge heartbeats total: "
        f'metric=edge_heartbeats process={HB_PROC_A} last=1 at_ms={START + MINUTE} '
        'totals={"arrived":4,"owner_refused":1,"same":3} held_back={}\n'
    )
    (proc, (parsed_line,)), = comparison_day.read([edge_line], "edge_heartbeat")[0].items()
    assert proc == inv_a and parsed_line.instance == "node-a"
    assert parsed_line.totals == {"arrived": 4, "owner_refused": 1, "same": 3}

    # Every non-wrong end written by heartbeat.go and heartbeat_compare.go is
    # counted apart (in ends, not in wrong, not in compared) with no apart lines.
    apart_and_passed = {
        "owner_refused": 12,
        "owner_retry": 3,
        "retry": 2,
        "row_changed": 4,
        "unanswered": 1,
        "passed.not_marked": 9,
        "passed.body": 2,
        "passed.content_type": 1,
        "passed.row_canceled": 1,
        "passed.row_unread": 1,
        "passed.row_unreadable": 1,
        "passed.no_snapshot": 1,
        "passed.boot_unread": 1,
        "passed.boot_unchecked": 1,
        "passed.usage_overflow": 1,
        "passed.other": 1,
    }
    start_a = _systemd_start(START - HOUR, HB_PROC_A, "inst-a1")
    start_b = _systemd_start(START + 2 * MINUTE, HB_PROC_B, "inst-b2")
    raw_lines = _served(
        HB_PROC_A, "edge_heartbeat", had=50, got=1002, instance="inst-a1", held_back={},
        **{k.replace(".", "_"): v for k, v in apart_and_passed.items()},
    )
    lines = [
        start_a,
        *(line.replace('"passed_', '"passed.') for line in raw_lines),
    ]
    # Add a second process that started within the day (counted from zero, its
    # first report included) and drained with last=1, plus owner refusals that
    # must not count toward the required thousand comparisons.
    lines.extend([
        start_b,
        _line(START + 3 * MINUTE, HB_PROC_B, of="edge_heartbeat", instance="inst-b2", held_back={}, same=5, owner_refused=30),
        _line(START + 4 * MINUTE, HB_PROC_B, last=1, of="edge_heartbeat", instance="inst-b2", held_back={}, same=6, owner_refused=40),
    ])
    found = _day(lines, "edge_heartbeat")
    assert found["whole"] and found["counts"]
    assert found["wrong"] == {}
    assert found["apart"] == 0
    assert found["compared"] == 1000 + 6
    assert found["ends"]["same"] == 1002 + 6
    assert found["ends"]["owner_refused"] == 12 + 40
    for word, count in apart_and_passed.items():
        if word != "owner_refused":
            assert found["ends"][word] == count, word

    # Wrong ends for edge_heartbeat: passed.no_rules, gap.body, failed.*, differs.
    for word in ("passed.no_rules", "gap.body", "failed.panic", "failed.body", "failed.busy"):
        key = word.replace(".", "_")
        bad_lines = [
            start_a,
            *(
                line.replace(f'"{key}"', f'"{word}"')
                for line in _served(HB_PROC_A, "edge_heartbeat", got=1200, instance="inst-a1", held_back={}, **{key: 1})
            ),
        ]
        res = _day(bad_lines, "edge_heartbeat")
        assert res["whole"] and not res["counts"], word
        assert res["wrong"] == {word: 1}, word

    # Pre-day passed.no_rules and gap.body that do not grow during the day do not spoil it.
    for word in ("passed.no_rules", "gap.body"):
        key = word.replace(".", "_")
        pre_lines = [
            start_a,
            _line(START - MINUTE, HB_PROC_A, of="edge_heartbeat", instance="inst-a1", held_back={}, same=0, **{key: 1}),
            _line(START + MINUTE, HB_PROC_A, of="edge_heartbeat", instance="inst-a1", held_back={}, same=1, **{key: 1}),
            *_served(HB_PROC_A, "edge_heartbeat", got=1200, instance="inst-a1", held_back={}, **{key: 1})[2:],
        ]
        pre_lines = [line.replace(f'"{key}"', f'"{word}"') for line in pre_lines]
        assert _day(pre_lines, "edge_heartbeat")["counts"], word

    # Per-process last=1 after-line fault and impossible totals fault apply identically.
    post_last = [
        *lines,
        _line(START + 5 * MINUTE, HB_PROC_B, last=0, of="edge_heartbeat", instance="inst-b2", held_back={}, same=7, owner_refused=40),
    ]
    res_post = _day(post_last, "edge_heartbeat", served=_served_for(lines, "edge_heartbeat"))
    assert not res_post["whole"] and not res_post["counts"]
    assert any("after its last=1 line" in fault for fault in res_post["first_of_them"])

    impossible = (
        f"inst-bad\t{_iso(START + MINUTE)}\t{_inv(HB_PROC_C)}\t\tfastpath edge heartbeats total: "
        f'metric=edge_heartbeats process={HB_PROC_C} last=1 at_ms={START + MINUTE} '
        'totals={"arrived":1,"same":2} held_back={}\n'
    )
    res_imp = _day([*lines, impossible], "edge_heartbeat", served=_served_for(lines, "edge_heartbeat"))
    assert not res_imp["whole"] and not res_imp["counts"]
    assert any("more than 1 arrived" in fault for fault in res_imp["first_of_them"])

    # CLI --of edge_heartbeat: clean day exits 0; adding a diff line exits 1.
    log, served_file = tmp_path / "heartbeats.log", tmp_path / "served.txt"
    log.write_text("".join(lines), encoding="utf-8")
    _write_served(served_file, _served_for(lines, "edge_heartbeat"))
    args = [
        "--of", "edge_heartbeat", "--start", "2026-12-23T04:26:40Z",
        "--served", str(served_file), str(log),
    ]
    assert comparison_day.main(args) == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["of"] == "edge_heartbeat" and cli_out["counts"] and cli_out["ends"]["owner_refused"] == 52

    log.write_text("".join([*lines, _diff("gwa-hb-1", "edge_heartbeat", instance="inst-a1")]), encoding="utf-8")
    assert comparison_day.main(args) == 1
    cli_diff = json.loads(capsys.readouterr().out)
    assert not cli_diff["counts"] and cli_diff["wrong"] == {"differs": 1}


def test_empty_or_out_of_window_served_fails_closed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """An empty served file, or one with only timestamps outside [start, end),
    refuses the day even when one node supplies 1,200 clean comparisons."""
    for of in ("heartbeat", "settle", "edge_heartbeat"):
        p_a = HB_PROC_A if of == "edge_heartbeat" else "a1"
        starts = [_systemd_start(START - HOUR, p_a, "inst-a1")] if of == "edge_heartbeat" else []
        clean = [*starts, *_served(p_a, of, got=1200, instance="inst-a1")]
        empty_res = _day(clean, of, served={})
        assert not empty_res["whole"] and not empty_res["counts"], of
        assert "served file has no requests within the window" in empty_res["first_of_them"], empty_res

        before_res = _day(clean, of, served={"inst-a1": [START - MINUTE]})
        assert not before_res["whole"] and not before_res["counts"], of
        assert "served file has no requests within the window" in before_res["first_of_them"], before_res

        after_res = _day(clean, of, served={"inst-a1": [END, END + MINUTE]})
        assert not after_res["whole"] and not after_res["counts"], of
        assert "served file has no requests within the window" in after_res["first_of_them"], after_res

    assert comparison_day.read_served(["\n", "   \n"]) == {}

    # CLI refuses empty and out-of-window served files with exit 1 and whole=False.
    log = tmp_path / "hb.log"
    clean_hb = [
        _systemd_start(START - HOUR, HB_PROC_A, "inst-a1"),
        *_served(HB_PROC_A, "edge_heartbeat", got=1200, instance="inst-a1", held_back={}),
    ]
    log.write_text("".join(clean_hb), encoding="utf-8")
    empty_served = tmp_path / "empty_served.txt"
    empty_served.write_text("", encoding="utf-8")
    assert comparison_day.main([
        "--of", "edge_heartbeat", "--start", "2026-12-23T04:26:40Z",
        "--served", str(empty_served), str(log),
    ]) == 1
    empty_out = json.loads(capsys.readouterr().out)
    assert not empty_out["whole"] and not empty_out["counts"]
    assert "served file has no requests within the window" in empty_out["first_of_them"]

    oob_served = tmp_path / "oob_served.txt"
    _write_served(oob_served, {"inst-a1": [START - MINUTE, END]})
    assert comparison_day.main([
        "--of", "edge_heartbeat", "--start", "2026-12-23T04:26:40Z",
        "--served", str(oob_served), str(log),
    ]) == 1
    oob_out = json.loads(capsys.readouterr().out)
    assert not oob_out["whole"] and not oob_out["counts"]
    assert "served file has no requests within the window" in oob_out["first_of_them"]


def test_unknown_end_words_and_malformed_held_back_fail_closed() -> None:
    """Malformed edge totals (arbitrary end words or malformed/non-empty
    held_back) fail closed with clear messages, and the edge_heartbeat
    vocabulary matches the Go writer in fastpath/internal/edge."""
    # Exact reviewer reproducer: unknown word "differ" + malformed held_back={garbage}.
    start_a = _systemd_start(START - HOUR, HB_PROC_A, "inst-a1")
    inv_a = _inv(HB_PROC_A)
    bad_hb = [
        start_a,
        f"inst-a1\t{_iso(START - MINUTE)}\t{inv_a}\t\tfastpath edge heartbeats total: "
        f'metric=edge_heartbeats process={HB_PROC_A} last=0 at_ms={START - MINUTE} totals={{}} held_back={{}}\n',
        f"inst-a1\t{_iso(START + MINUTE)}\t{inv_a}\t\tfastpath edge heartbeats total: "
        f'metric=edge_heartbeats process={HB_PROC_A} last=0 at_ms={START + MINUTE} totals={{"arrived":1,"same":1}} held_back={{}}\n',
        f"inst-a1\t{_iso(START + 2 * MINUTE)}\t{inv_a}\t\tfastpath edge heartbeats total: "
        f'metric=edge_heartbeats process={HB_PROC_A} last=1 at_ms={START + 2 * MINUTE} '
        'totals={"arrived":1201,"same":1200,"differ":1} held_back={garbage}\n',
    ]
    res = _day(bad_hb, "edge_heartbeat", served={"inst-a1": [START + MINUTE]})
    assert not res["whole"] and not res["counts"]
    assert any("unknown word 'differ'" in fault for fault in res["first_of_them"]), res["first_of_them"]
    assert any("invalid held_back" in fault and "not valid JSON" in fault for fault in res["first_of_them"]), res["first_of_them"]

    # Non-empty held_back on edge_heartbeat is refused (pinned writer emits held_back={}).
    nonempty_hb = [
        start_a,
        *(
            line.replace("held_back={}", 'held_back={"same":1}') if i == 1 else line
            for i, line in enumerate(_served(HB_PROC_A, "edge_heartbeat", got=1200, instance="inst-a1", held_back={}))
        ),
    ]
    res_nonempty = _day(nonempty_hb, "edge_heartbeat", served={"inst-a1": [START + MINUTE]})
    assert not res_nonempty["whole"] and not res_nonempty["counts"]
    assert any("non-empty held_back" in fault for fault in res_nonempty["first_of_them"]), res_nonempty["first_of_them"]

    # Malformed held_back on settle is refused too; unexpected held_back on heartbeat is refused.
    bad_settle = [
        line.replace("held_back={}", "held_back={garbage}") if i == 1 else line
        for i, line in enumerate(_served("a1", "settle", got=1200, held_back={}))
    ]
    res_settle = _day(bad_settle, "settle", served={"inst-a1": [START + MINUTE]})
    assert not res_settle["whole"] and not res_settle["counts"]
    assert any("invalid held_back" in fault for fault in res_settle["first_of_them"]), res_settle["first_of_them"]

    bad_settle_word = [
        line.replace("held_back={}", 'held_back={"differ":1}') if i == 1 else line
        for i, line in enumerate(_served("a1", "settle", got=1200, held_back={}))
    ]
    res_settle_word = _day(bad_settle_word, "settle", served={"inst-a1": [START + MINUTE]})
    assert not res_settle_word["whole"] and not res_settle_word["counts"]
    assert any("invalid held_back" in fault and "unknown word 'differ'" in fault for fault in res_settle_word["first_of_them"])

    bad_hb_rules = [
        line.replace("held_back={}", 'held_back={"differ":1}') if i == 1 else line
        for i, line in enumerate(_served("a1", "heartbeat", got=1200, held_back={}))
    ]
    res_hb_rules = _day(bad_hb_rules, "heartbeat", served={"inst-a1": [START + MINUTE]})
    assert not res_hb_rules["whole"] and not res_hb_rules["counts"]
    assert any("invalid held_back" in fault for fault in res_hb_rules["first_of_them"])

    # Unknown words on all three metrics are refused.
    for of in ("edge_heartbeat", "settle", "heartbeat"):
        p_a = HB_PROC_A if of == "edge_heartbeat" else "a1"
        bad_word_lines = [
            line.replace('"same":1200', '"same":1199,"differ":1') if '"same":1200' in line else line
            for line in _served(p_a, of, got=1200, instance="inst-a1")
        ]
        bad_res = _day(bad_word_lines, of, served={"inst-a1": [START + MINUTE]})
        assert not bad_res["whole"] and not bad_res["counts"], of
        expected_msg = "unknown heartbeat word 'differ'" if of == "heartbeat" else "unknown word 'differ'"
        assert any(expected_msg in fault for fault in bad_res["first_of_them"]), (of, bad_res["first_of_them"])

    # Hold EDGE_HEARTBEAT_WORDS to the exact ends emitted by fastpath/internal/edge.
    edge_root = SCRIPT.parents[2] / "fastpath" / "internal"
    hb_go = (edge_root / "edge" / "heartbeat.go").read_text(encoding="utf-8")
    hb_cmp_go = (edge_root / "edge" / "heartbeat_compare.go").read_text(encoding="utf-8")
    verdict_go = (edge_root / "edgeheartbeat" / "verdict.go").read_text(encoding="utf-8")
    lit_ends = set(re.findall(r'\.finish(?:WithReason)?\([^,]+,\s*[^,]+,\s*"([^"]+)",', hb_go + "\n" + hb_cmp_go))
    pass_causes = set(re.findall(r'Pass\w+\s+PassCause\s*=\s*"([^"]+)"', verdict_go))
    expected_words = {"arrived", *lit_ends, *(f"passed.{cause}" for cause in pass_causes if cause), "passed.other"}
    assert comparison_day.EDGE_HEARTBEAT_WORDS == expected_words
    assert 'totals=%s held_back={}' in hb_go


RUNBOOK = Path(__file__).resolve().parents[1] / "docs" / "runbooks" / "fastpath-deploy.md"
EDGE_BACKEND = Path(__file__).resolve().parents[1] / "infra" / "fastpath_edge_backend.tf"
NODES_LINES = """(set -o pipefail; gcloud logging read 'logName="projects/quill-cloud-proxy/logs/fastpath_journal"
  AND labels."unit"="fastpath.service"
  AND (jsonPayload.MESSAGE:"metric=edge_settles" OR jsonPayload.MESSAGE:"fastpath.settle_apart" OR jsonPayload.MESSAGE:"fastpath.settle_differs")
  AND timestamp>="2026-12-22T23:50:00Z" AND timestamp<"2026-12-24T00:10:00Z"' \\
  --project=quill-cloud-proxy --limit=1000000 \\
  --format='value(labels."compute.googleapis.com/resource_name",timestamp,jsonPayload.MESSAGE)' > settles.log) || exit 1
"""
SERVED_LINES = """(set -o pipefail; gcloud compute instances list --project=quill-cloud-proxy --filter='name~"^tr-fastpath-[0-9]+$"' \\
  --format='value(networkInterfaces[0].networkIP,name)' > nodes.txt) || exit 1
(set -o pipefail; gcloud logging read 'resource.type="http_load_balancer"
  AND resource.labels.backend_service_name="tr-fastpath-edge-backend"
  AND httpRequest.requestUrl=~"^https?://[^/?#]+/internal/gateway/settle([?].*)?$"
  AND httpRequest.serverIp:*
  AND timestamp>="2026-12-23T00:00:00Z" AND timestamp<"2026-12-24T00:00:00Z"' \\
  --project=quill-cloud-proxy --limit=1000000 --format='value(httpRequest.serverIp,timestamp)' > served_raw.txt) || exit 1
(set -o pipefail; awk -F'\\t' 'FILENAME == ARGV[1] { node[$1] = $2; known++; next }
    !($1 in node) { print "no node has " $1 ", which served at " $2 > "/dev/stderr"; bad = 1; next }
    { print node[$1], $2 }
    END { if (!known) { print "no node was read" > "/dev/stderr"; exit 1 } exit bad }' nodes.txt served_raw.txt > served.txt) || exit 1
"""
WHOLE_LINES = """test "$(wc -l < settles.log)" -lt 1000000 && test "$(wc -l < served.txt)" -lt 1000000 && echo whole
"""
DAY_LINES = """python3 scripts/fastpath/comparison_day.py --of settle --start 2026-12-23T00:00:00Z \\
  --served served.txt --apart apart.txt --earlier 2000 --earlier 2400 settles.log
"""


def _settle_weight_section() -> str:
    text = RUNBOOK.read_text(encoding="utf-8")
    start = text.index("## Raising the settle route weight\n")
    end = text.index("\n## ", start + 1)
    return text[start:end]


def _heartbeat_weight_section() -> str:
    text = RUNBOOK.read_text(encoding="utf-8")
    start = text.index("## Raising the heartbeat route weight\n")
    end = text.index("\n## ", start + 1)
    return text[start:end]


def _counted_day_blocks() -> list[str]:
    text = _settle_weight_section()
    section = text[text.index("### 5. Steps of the weight") : text.index("### 6. The way back")]
    day = section[section.index("The comparison's counted day is a day at `100`") :]
    return re.findall(r"```bash\n(.*?)```", day, flags=re.S)


def _heartbeat_counted_day_blocks() -> list[str]:
    text = _heartbeat_weight_section()
    section = text[text.index("### 5. Steps of the weight") : text.index("### 6. The way back")]
    day = section[section.index("The comparison's counted day is a full 24-hour day at weight `100`") :]
    return re.findall(r"```bash\n(.*?)```", day, flags=re.S)


def _served_awk(nodes: Path, answer: str) -> subprocess.CompletedProcess[str]:
    """The runbook's own awk, over a list of nodes and the balancer log's answer."""
    words = shlex.split(SERVED_LINES[SERVED_LINES.index("awk -F") : SERVED_LINES.index("nodes.txt served_raw.txt")])
    assert words[:2] == ["awk", "-F\\t"] and len(words) == 3
    return subprocess.run(  # noqa: S603
        [*words, str(nodes), "-"],  # noqa: S607
        input=answer,
        capture_output=True,
        text=True,
        check=False,
    )


def test_the_runbooks_counted_day_of_settles_is_held_whole() -> None:
    """What a filter leaves out cannot be seen in what it returns, so each command of the
    counted day is held as it is, and what it names is what the tool and the balancer have."""
    blocks = _counted_day_blocks()
    assert blocks[:4] == [NODES_LINES, SERVED_LINES, WHOLE_LINES, DAY_LINES]
    # R5 + R7 + R8 + R9 + R10: reconciliation steps follow DAY_LINES
    # (pending snapshot, pending primary-key wait + quarantine, pack+row origin check, edge wires).
    assert len(blocks) == 8
    pending_snap_block, pending_wait_block, reconcile_block, wires_block = blocks[4], blocks[5], blocks[6], blocks[7]
    assert "tr_lease_winners@{FORCE_INDEX=tr_lease_winners_by_work}" in pending_snap_block
    assert "work_done_at IS NULL" in pending_snap_block
    assert "ORDER BY workspace_id, lease_id, commit_version" in pending_snap_block
    assert "pending_packs.json" in pending_snap_block
    assert "--priority=low" in pending_snap_block
    assert "pending_packs.json" in pending_wait_block
    assert "FROM tr_lease_winners WHERE" in pending_wait_block
    assert "tr_lease_quarantine" in pending_wait_block
    assert "--priority=low" in pending_wait_block
    assert "tr_lease_winners@{FORCE_INDEX=tr_lease_winners_by_work}" in reconcile_block
    assert "work_done_at <= TIMESTAMP '{T}'" in reconcile_block
    assert "work_done_at < TIMESTAMP '{DAY_END}'" not in reconcile_block
    assert "work_done_at <= TIMESTAMP '{DAY_END}'" not in reconcile_block
    assert "late_band" in reconcile_block and "early_band" in reconcile_block
    assert "FROM tr_gateway_authorization WHERE authorization_id IN (" in reconcile_block
    assert "settle_origins" in reconcile_block
    assert "--priority=low" in reconcile_block
    assert 'jsonPayload.MESSAGE:"fastpath edge settles: arrived="' in wires_block
    assert "(set -o pipefail;" in wires_block

    for name in (
        f"metric={comparison_day.METRIC['settle']}",
        comparison_day.APART_LINE["settle"],
        comparison_day.DIFF_LINE["settle"],
    ):
        assert f'jsonPayload.MESSAGE:"{name}"' in NODES_LINES
    assert re.search(r'^\s*name\s*= "tr-fastpath-edge-backend"$', EDGE_BACKEND.read_text(encoding="utf-8"), flags=re.M)
    # The nodes' lines from ten minutes before the day to ten minutes after it; the
    # balancer's of the day itself; and the day is the one the tool is given.
    start = dt.datetime(2026, 12, 23, tzinfo=dt.UTC)
    stamp = "%Y-%m-%dT%H:%M:%SZ"
    ten, day = dt.timedelta(minutes=10), dt.timedelta(hours=24)
    assert f'timestamp>="{(start - ten).strftime(stamp)}" AND timestamp<"{(start + day + ten).strftime(stamp)}"' in NODES_LINES
    assert f'timestamp>="{start.strftime(stamp)}" AND timestamp<"{(start + day).strftime(stamp)}"' in SERVED_LINES
    assert f"--start {start.strftime(stamp)} " in DAY_LINES
    assert "--earlier " in DAY_LINES
    assert NODES_LINES.count("--limit=1000000") == SERVED_LINES.count("--limit=1000000") == 1
    assert WHOLE_LINES.count("-lt 1000000") == 2


def test_the_runbooks_counted_day_of_settles_is_one_the_tool_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The commands' own output, in the shape gcloud writes it, is a day that counts; and
    the same day does not count once a node that served says nothing."""
    start = comparison_day.milliseconds("2026-12-23T00:00:00Z")
    end = start + DAY

    def node_lines(node: str, process: str) -> list[str]:
        # One settle from before the day, one by the day's first line, one counted apart
        # in its middle, and the rest the same by its last.
        said = [(start - MINUTE, 1, 0, 0), (start + MINUTE, 2, 0, 0)]
        said += [(at, 600, 1, 0) for at in range(start + 5 * MINUTE, end, 5 * MINUTE)]
        said.append((end + MINUTE, 601, 1, 1))
        return [
            f"{node}\t{_iso(at)}\tfastpath edge settles total: metric=edge_settles process={process} last={last} "
            f'at_ms={at} totals={{"arrived":{same + apart},"same":{same},"undecided":{apart}}} held_back={{}}\n'
            for at, same, apart, last in said
        ] + [
            f"{node}\t{_iso(start + 5 * MINUTE)}\tfastpath.settle_apart process={process} "
            f"end=undecided number=1 authorization_id=gwa-{process}\n"
        ]

    nodes = tmp_path / "nodes.txt"
    nodes.write_text("10.0.0.19\ttr-fastpath-19\n10.0.0.20\ttr-fastpath-20\n", encoding="utf-8")
    answer = "".join(
        f"10.0.0.{node}\t{_iso(at)}\n" for node in (19, 20) for at in range(start + 2 * MINUTE, end - MINUTE, 7 * MINUTE)
    )
    made = _served_awk(nodes, answer)
    assert made.returncode == 0 and made.stderr == ""
    assert set(comparison_day.read_served(made.stdout.splitlines())) == {"tr-fastpath-19", "tr-fastpath-20"}
    (tmp_path / "served.txt").write_text(made.stdout, encoding="utf-8")

    words = shlex.split(DAY_LINES.replace("\\\n", " "))
    assert words[:2] == ["python3", "scripts/fastpath/comparison_day.py"]
    monkeypatch.chdir(tmp_path)

    (tmp_path / "settles.log").write_text(
        "".join(node_lines("tr-fastpath-19", "a1") + node_lines("tr-fastpath-20", "b2")), encoding="utf-8"
    )
    assert comparison_day.main(words[2:]) == 0
    found = json.loads(capsys.readouterr().out)
    assert found["counts"] and found["whole"] and found["least"] == 1100 and found["ends"] == {"same": 1200, "undecided": 2}
    assert (tmp_path / "apart.txt").read_text(encoding="utf-8").split() == ["gwa-a1", "gwa-b2"]

    # A node that served within the day and whose lines are not there: the day does not count.
    (tmp_path / "settles.log").write_text("".join(node_lines("tr-fastpath-19", "a1")), encoding="utf-8")
    assert comparison_day.main(words[2:]) == 1
    found = json.loads(capsys.readouterr().out)
    assert not found["whole"] and not found["counts"]


def test_the_served_file_is_not_made_from_an_address_that_no_node_has(tmp_path: Path) -> None:
    nodes = tmp_path / "nodes.txt"
    nodes.write_text("10.0.0.19\ttr-fastpath-19\n", encoding="utf-8")
    made = _served_awk(nodes, "10.0.0.19\t2026-12-23T00:00:01Z\n10.0.0.77\t2026-12-23T00:00:02Z\n")
    assert made.returncode == 1
    assert made.stdout == "tr-fastpath-19 2026-12-23T00:00:01Z\n"
    assert made.stderr == "no node has 10.0.0.77, which served at 2026-12-23T00:00:02Z\n"

    # A list with no node in it makes no file either, whatever was served.
    nodes.write_text("", encoding="utf-8")
    made = _served_awk(nodes, "10.0.0.19\t2026-12-23T00:00:01Z\n")
    assert made.returncode == 1 and made.stdout == ""
    assert made.stderr.endswith("no node was read\n")


def _instant_ns(raw: str) -> int:
    """A UTC timestamp with up to nine digits of a second, in nanoseconds."""
    m = re.fullmatch(r"([0-9-]+T[0-9:]+)(?:[.]([0-9]{1,9}))?Z", raw)
    assert m, raw
    base = dt.datetime.fromisoformat(m.group(1) + "+00:00")
    return int(base.timestamp()) * 10**9 + int((m.group(2) or "").ljust(9, "0"))


def test_runbook_settle_route_ramp_gates_pipefail_and_rollback(tmp_path: Path) -> None:
    """Findings 7-13 / R1-R13: verify post-apply backends, truncation and
    split-window recombination, weight-zero latency gate, no per-IP fallback,
    pipefail and file-checked reads on every block, paginated pending-pack wait,
    unbounded reconciliation with duplicate-winner detection, paginated
    Monitoring reads, and valid rollback references."""
    import os
    import shutil
    import textwrap

    bash = shutil.which("bash") or "/bin/bash"
    full_doc = RUNBOOK.read_text(encoding="utf-8")
    section = _settle_weight_section()
    bash_blocks = re.findall(r"```bash\n(.*?)```", section, flags=re.S)
    assert bash_blocks

    # R1 + R12: post-apply query reads BOTH tr-fastpath-edge-backend and
    # trusted-router-control-terminal-c1-backend; the count of settles, which
    # grows with the weight, and the latency gate apply from the first positive
    # weight (not weight 0).
    step4 = section[section.index("### 4.") : section.index("### 5.")]
    step4_blocks = re.findall(r"```bash\n(.*?)```", step4, flags=re.S)
    post_apply = step4_blocks[-1]
    assert 'resource.labels.backend_service_name="tr-fastpath-edge-backend"' in post_apply
    assert 'resource.labels.backend_service_name="trusted-router-control-terminal-c1-backend"' in post_apply
    step5 = section[section.index("### 5.") : section.index("### 6.")]
    flat_step5 = " ".join(step5.split())
    assert "Hold weight `0` for an hour" in step5
    assert "only `hard`, configured weight, node health, and alerts are read" in flat_step5
    assert "scripts/fastpath/settle_weight_gate.py" in flat_step5
    assert "defaultSettleBeforeTerminal" in flat_step5
    assert "Smaller differences are not what the gates are for." in flat_step5
    assert "Money is held by the comparison (`differs` 0) and the hard gate." in flat_step5
    assert "so no gate estimates a rate from samples." in flat_step5
    for alert_name in (
        "any policy whose name begins `TR Fast path`",
        "`TR Gateway: settle unavailable surge`",
        "`TR Gateway: billing path 5xx`",
        "`TR Gateway: settle 503 not marked retryable`",
    ):
        assert flat_step5.count(alert_name) >= 2, alert_name
    assert "none is open or opened during the span" in flat_step5
    assert "no incident is open or opened during the span" in flat_step5
    assert "the step's pool (`--scope pool --applied A0,A1 --end E`, from the apply through the latest completed hour's end `E`, once `E` is past `A1 + 5 minutes`)" in flat_step5
    assert "each hour, `hard` and `comparison` are read without a gap from the first step's start through weight `100` (the hour that holds an apply included), and either failing (`stop`, exit `4`) stops the step at once until why is known." in flat_step5
    assert "it fails at once when a pool gate is missed (exit `1`); and when `count` or `added` is still not met `72` hours after the step's start, it exits `5` and stays held at its weight for a person to decide rather than failing. A closing pool read has a fixed end, so if it is neither met nor missed it exits `5` at once, held for a person to decide. Any pool read whose wide span goes past `72` hours after the step's start first judges the pool at that `72`-hour hold point, exiting `1` if missed or `5` if undecided there and judging the whole span only if it was met there." in flat_step5
    assert "No rate gate or hourly statistical gate remains." in flat_step5
    assert "whatever weight is held when the timing release reaches the last node of `tr-fastpath-edge-backend` restarts its measurement (hours, pool, count, and 72-hour hold) at the first hour boundary at least five minutes after the last systemd start that came with the release" in flat_step5
    assert (
        "That prescribed restart starts both continuity chains afresh: read the fresh pool "
        "(`--start` at that hour boundary) without `--previous-end`, and read its first hourly "
        "read likewise without `--previous-end` and with the pool's `--restart-journal`. Pass `--restart-journal "
        "\"$HOME/.tr-settle-weight/restart_journal.json\"` and `--release COMMIT` (the 40-hex "
        "release the roll took, read from `fastpath_release` in `infra/fastpath.tf` on the "
        "commit that pinned it) on every `--start` pool read so the script verifies the "
        "restart, and at weights `5`, `50`, and `100` (closing reads included) also pass "
        "`--handoff` from `$HOME/.tr-settle-weight/handoff.txt` (omitted and refused at "
        "weights `0` and `1`, since weight `0` sends the edge no settles) so the restart line "
        "is verified to fall at or after `B1 + 5 minutes` when the weight was surely held."
    ) in flat_step5
    assert (
        "Otherwise, each positive weight's pool is read by its own apply times (`--applied A0,A1`, "
        "not an hour boundary), with overages from `A0` to `E` (or to `B1 + 5 minutes` on a closing "
        "read) and minimum count and proportional allowances from `A1 + 5 minutes` to `E` (or to "
        "`B0` on a closing read), so the five-minute propagation margin after an apply counts in "
        "both pools' overages and in neither pool's count, and a first positive weight after weight "
        "`0` is covered from its own apply. When raising from a positive weight (`1`, `5`, or `50`), "
        "read the step before it once more as a closing pool read (`--scope pool --closing "
        "--next-applied B0,B1`, with `--weight` set to the step it closes and `--configured-weight` "
        "at the next weight now held), where its `added` must still be met (its `count` already is), "
        "a miss is a failed read of the step it closes with the same way back from the weight now "
        "held as any missed pool read (section 6), and an undecided closing read exits `5` at once "
        "for a person to decide; passing that closing read's end (`B1 + 5 minutes`) as "
        "`--previous-end` and its `next_weight` and `next_applied` (`next_weight,B0,B1`) as `--handoff` chains the next step's "
        "pool while hourly `hard` and `comparison` reads continue without a gap across the handoff."
    ) in flat_step5
    assert "first hour boundary at least five minutes after its apply completed" not in flat_step5
    assert ("no active process's `differs` in its `fastpath edge settles total:` lines grew in either read from its "
            "last line strictly before the span's start (`at_ms < S`, zero for a process started after) to its "
            "closing line (its first line at or after `E + 5 minutes` or its `last=1` line in `--compare` and in "
            "`--journal` on a closing read without `--compare`, or its latest line in `--journal` otherwise).") in flat_step5
    assert (
        "through `E + 7 minutes`, run no earlier than `E + 7 minutes`, on a closing pool read without `--compare`"
    ) in flat_step5
    assert (
        "Every restart within a pool, planned or not, starts the step again (on a `--scope pool` read, "
        "closing reads included, any process of a node in `--nodes` whose `started_ms` or systemd start "
        "line is within the read's span, at or after the read's start `S` and before the read's end (`B1 + 5 minutes` on "
        "a closing read, `E` otherwise), refuses the read with exit `2`, while a process started at or "
        "after the read's end, in the read's tail, does not refuse it; the coverage rules are "
        "unchanged, so an old process that stopped before the end still leaves a gap that refuses the "
        "read). When a restart within a closing read's span refuses it, take the way back (step 6) and "
        "ramp again from weight `1`, since without that closing read's handoff no later weight can be "
        "read. A process that stopped within the step without a `last=1` line leaves differences that "
        "cannot be read: once why it stopped is known, the step starts again at the first hour "
        "boundary at least five minutes after the systemd start line that replaced the stopped "
        "process, the same rule as the timing release's, so the stopped process's lines fall before "
        "the read's five-minute lookback, its hours, count and baselines included. A closing read that "
        "can never complete, because a process ended in the closing tail without a `last=1` line before "
        "writing the comparison close at or after `E + 5 minutes`, is recovered as a restart within its "
        "span is: once why it stopped is known, take the way back (step 6) and ramp again from weight "
        "`1`. When a restart "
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
        "with `--nodes` naming only the nodes that serve, as for any prescribed restart. That "
        "prescribed restart starts both continuity chains afresh: read the fresh pool "
        "(`--start` at that hour boundary) without `--previous-end`, and read its first hourly read "
        "likewise without `--previous-end` and with the pool's `--restart-journal`. Pass `--restart-journal "
        "\"$HOME/.tr-settle-weight/restart_journal.json\"` and `--release COMMIT` (the 40-hex release "
        "the roll took, read from `fastpath_release` in `infra/fastpath.tf` on the commit that pinned "
        "it) on every `--start` pool read so the script verifies the restart, and at weights `5`, `50`, "
        "and `100` (closing reads included) also pass `--handoff` from "
        "`$HOME/.tr-settle-weight/handoff.txt` (omitted and refused at weights `0` and `1`, since "
        "weight `0` sends the edge no settles) so the restart line is verified to fall at or after "
        "`B1 + 5 minutes` when the weight was surely held."
    ) in flat_step5
    assert (
        "One account on one machine runs the rollout from the repository root (`cd` to the "
        "repository root and invoke `scripts/fastpath/settle_weight_gate.py` by its repository "
        "path), while `$HOME/.tr-settle-weight` holds only state"
    ) in flat_step5
    assert "from `$HOME/.tr-settle-weight`" not in flat_step5
    edge_on = full_doc[full_doc.index("## Turning the edge on") : full_doc.index("## Raising the edge route weight")]
    flat_edge_on = " ".join(edge_on.split())
    assert (
        "When a node is replaced or added under a new name during a settle-weight step "
        "(\"Raising the settle route weight\", step 5), once the old node has drained and is "
        "removed, restart a serving node once more by \"Taking a pinned release\"'s leave and "
        "restart (the other node serving, the balancer saying `HEALTHY` of it before and after) "
        "only once the retired node has written its last line, then read the fresh `--start` "
        "pool at the first hour boundary at least five minutes after that start, with `--nodes` "
        "naming only the nodes that serve, as for any prescribed restart."
    ) in flat_edge_on
    assert "read from `fastpath_release` in `infra/fastpath.tf` on the commit that pinned it" in flat_step5
    assert "roll or replacement made by hand" not in flat_step5
    assert "no sooner than five minutes after the hour's end" in flat_step5
    assert (
        "Wait at least five minutes after the read's end (the wide end on a pool or closing read) "
        "before fetching load balancer logs for any read; each load balancer file records `fetched` "
        "when its fetch began, and the script refuses any file without `fetched` or fetched earlier "
        "than five minutes after the earlier of the file's end and the read's end."
    ) in flat_step5

    # R3: aggregate ceiling check has no fallback to per-source request logs;
    # above the ceiling the ramp stops.
    assert "per-source rates have to be read from the request logs" not in flat_step5
    assert "At or above 6,000, the ramp stops" in flat_step5

    # R4 + R10: no read runs inside $(...) in Step 5 or Step 6, every piped
    # shell command uses `(set -o pipefail; ...)`, and text states nonzero exit
    # is a failed read.
    assert "nonzero exit" in flat_step5 and "failed read" in flat_step5
    step6 = section[section.index("### 6. The way back") :]
    step5_blocks = [textwrap.dedent(b) for b in re.findall(r"```bash\n(.*?)```", step5, flags=re.S)]
    step6_blocks = [textwrap.dedent(b) for b in re.findall(r"```bash\n(.*?)```", step6, flags=re.S)]
    for block in [*step5_blocks, *step6_blocks]:
        shell_part = block.split("<<'PY'", 1)[0]
        assert not re.search(r"\$\(\s*(?:gcloud|curl)\b", shell_part), block
        if re.search(r"(^|\s)\|\s*[a-zA-Z]", shell_part):
            assert "(set -o pipefail;" in shell_part, block

    # R2 + R13 + K2: the hourly LB read writes distinct files per hour and backend
    # with a 30s overlap, and the script summarizes each backend's entries cleanly.
    from scripts.fastpath import settle_weight_gate

    weight_block = next(b for b in step5_blocks if "url-maps describe trusted-router-control-map" in b)
    hourly_block = next(
        b for b in step5_blocks if 'mv "$work/edge_out.json" "$HOME/.tr-settle-weight/edge_lb_${tag}.json"' in b
    )
    assert 'mv "$work/other_out.json" "$HOME/.tr-settle-weight/other_lb_${tag}.json"' in hourly_block
    assert all("EDGE_LB_OUT" not in b and "OTHER_LB_OUT" not in b for b in step5_blocks)
    assert "EDGE_LB_OUT" not in step5 and "OTHER_LB_OUT" not in step5
    journal_block = next(b for b in step5_blocks if "JOURNAL_OUT:-$HOME/.tr-settle-weight/journal.json" in b)
    assert (
        '((labels.\\"unit\\"=\\"fastpath.service\\" AND ('
        'jsonPayload.MESSAGE:\\"fastpath edge settle pass total: \\" '
        'OR jsonPayload.MESSAGE:\\"fastpath edge settles total: metric=edge_settles \\" '
        'OR jsonPayload.MESSAGE:\\"fastpath.settle_differs\\"'
        ')) OR (jsonPayload.UNIT=\\"fastpath.service\\" AND jsonPayload.MESSAGE:\\"Started fastpath.service\\"))'
    ) in journal_block
    restart_block = next(
        b for b in step5_blocks if '$HOME/.tr-settle-weight/restart_journal.json' in b and "logging read" in b
    )
    assert 'jsonPayload.UNIT=\\"fastpath.service\\" AND jsonPayload.MESSAGE:\\"Started fastpath.service\\"' in restart_block
    compare_block = next(b for b in step5_blocks if "COMPARE_OUT:-$HOME/.tr-settle-weight/compare_journal.json" in b)
    assert shutil.which("jq"), "jq is required to test the runbook commands"
    real_mktemp = shutil.which("mktemp")
    assert real_mktemp, "mktemp is required"

    lb_dir = tmp_path / "hourly_lb_reads"
    lb_dir.mkdir()
    lb_bin = lb_dir / "bin"
    lb_bin.mkdir()
    lb_fixtures = {
        ("tr-fastpath-edge-backend", "2026-12-22T09:59:30Z", "2026-12-22T11:00:00Z"): [
            {"httpRequest": {"status": 200, "latency": "0.010s"}, "jsonPayload": {"statusDetails": "response_sent_by_backend"}},
            {"httpRequest": {"status": 200, "latency": "0.020s"}, "jsonPayload": {"statusDetails": "response_sent_by_backend"}},
        ],
        ("tr-fastpath-edge-backend", "2026-12-22T10:59:30Z", "2026-12-22T12:00:00Z"): [
            *({"httpRequest": {"status": 200, "latency": "0.900s"}, "jsonPayload": {"statusDetails": "response_sent_by_backend"}} for _ in range(5)),
            *({"httpRequest": {"status": 200, "latency": "1.500s"}, "jsonPayload": {"statusDetails": "response_sent_by_backend"}} for _ in range(10)),
        ],
        ("trusted-router-control-terminal-c1-backend", "2026-12-22T09:59:30Z", "2026-12-22T11:00:00Z"): [
            {"httpRequest": {"status": 200, "latency": "0.010s"}, "jsonPayload": {"statusDetails": "response_sent_by_backend"}},
            {"httpRequest": {"status": 200, "latency": "0.020s"}, "jsonPayload": {"statusDetails": "response_sent_by_backend"}},
            {"httpRequest": {"status": 200, "latency": "0.030s"}, "jsonPayload": {"statusDetails": "response_sent_by_backend"}},
        ],
        ("trusted-router-control-terminal-c1-backend", "2026-12-22T10:59:30Z", "2026-12-22T12:00:00Z"): [
            {"httpRequest": {"status": 200, "latency": "0.500s"}, "jsonPayload": {"statusDetails": "response_sent_by_backend"}},
            {"httpRequest": {"status": 200, "latency": "1.200s"}, "jsonPayload": {"statusDetails": "response_sent_by_backend"}},
            {"httpRequest": {"status": 200, "latency": "1.500s"}, "jsonPayload": {"statusDetails": "response_sent_by_backend"}},
        ],
    }
    lb_data_path = tmp_path / "lb_fixtures.json"
    lb_data_path.write_text(
        json.dumps({"|".join(k): v for k, v in lb_fixtures.items()}),
        encoding="utf-8",
    )
    (lb_bin / "gcloud").write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, re, sys\n"
        "query = sys.argv[3]\n"
        "assert 'httpRequest.requestUrl=~\"^https?://[^/?#]+/internal/gateway/settle([?].*)?$\"' in query, query\n"
        "backend = re.search(r'backend_service_name=\"([^\"]+)\"', query).group(1)\n"
        "start = re.search(r'timestamp>=\"([^\"]+)\"', query).group(1)\n"
        "end = re.search(r'timestamp<\"([^\"]+)\"', query).group(1)\n"
        "fixtures = json.loads(open(os.environ['LB_FIXTURES'], encoding='utf-8').read())\n"
        "print(json.dumps(fixtures[f'{backend}|{start}|{end}']))\n",
        encoding="utf-8",
    )
    (lb_bin / "gcloud").chmod(0o755)
    lb_base_env = {
        **os.environ,
        "HOME": str(lb_dir),
        "PATH": f"{lb_bin}:{os.environ['PATH']}",
        "LB_FIXTURES": str(lb_data_path),
    }

    hour_bounds = [
        ("2026-12-22T10:00:00Z", "2026-12-22T09:59:30Z", "2026-12-22T11:00:00Z"),
        ("2026-12-22T11:00:00Z", "2026-12-22T10:59:30Z", "2026-12-22T12:00:00Z"),
    ]
    for hour_val, _, _ in hour_bounds:
        h_res = subprocess.run(  # noqa: S603
            [bash, "-c", hourly_block],
            cwd=lb_dir,
            env={**lb_base_env, "HOUR": hour_val},
            capture_output=True, text=True, check=False,
        )
        assert h_res.returncode == 0, h_res.stdout + h_res.stderr
    bad_hour_marker = lb_dir / "bad_hour_gcloud_called"
    bad_lb_bin = lb_dir / "bad_bin"
    bad_lb_bin.mkdir()
    (bad_lb_bin / "gcloud").write_text(
        "#!/usr/bin/env bash\n"
        f'touch "{bad_hour_marker}"\n'
        "exit 1\n",
        encoding="utf-8",
    )
    (bad_lb_bin / "gcloud").chmod(0o755)
    frac_res = subprocess.run(  # noqa: S603
        [bash, "-c", hourly_block],
        cwd=lb_dir,
        env={**lb_base_env, "PATH": f"{bad_lb_bin}:{os.environ['PATH']}", "HOUR": "2026-12-22T11:00:00.000Z"},
        capture_output=True, text=True, check=False,
    )
    assert frac_res.returncode == 2 and frac_res.stdout == "" and not bad_hour_marker.exists()
    lb_state_dir = lb_dir / ".tr-settle-weight"
    edge_entries = []
    other_entries = []
    for hour_val, exp_start, exp_end in hour_bounds:
        tag = hour_val.replace(":", "")
        exp_start_ns = settle_weight_gate.parse_utc_ns(exp_start)
        exp_end_ns = settle_weight_gate.parse_utc_ns(exp_end)
        for prefix in ("edge_lb", "other_lb"):
            rec = json.loads((lb_state_dir / f"{prefix}_{tag}.json").read_text(encoding="utf-8"))
            assert re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", rec.get("fetched", ""))
        edge_entries.extend(
            settle_weight_gate.read_lb_file(
                lb_state_dir / f"edge_lb_{tag}.json",
                expected_backend=settle_weight_gate.EDGE_BACKEND,
                expected_start_ns=exp_start_ns,
                expected_end_ns=exp_end_ns,
            )
        )
        other_entries.extend(
            settle_weight_gate.read_lb_file(
                lb_state_dir / f"other_lb_{tag}.json",
                expected_backend=settle_weight_gate.OTHER_BACKEND,
                expected_start_ns=exp_start_ns,
                expected_end_ns=exp_end_ns,
            )
        )
    b1_out = settle_weight_gate.summarize_lb(edge_entries).to_dict()
    assert b1_out["slow"] == 10
    assert "all" not in b1_out and "rows" not in b1_out and "quick_by_status" not in b1_out
    comb_out = settle_weight_gate.summarize_lb(other_entries).to_dict()
    assert comb_out["slow"] == 2
    assert "all" not in comb_out and "rows" not in comb_out and "quick_by_status" not in comb_out

    # R7: execute pending-pack snapshot and primary-key wait across > 1,000 rows
    # (spanning 3 pages of 500) so a pack hidden behind 1,000 newer packs is
    # still captured and waited on until work_done_at is set.
    assert "does not record when it was won" in flat_step5
    assert "among those pending after the day's end" in flat_step5
    counted_blocks = [textwrap.dedent(b) for b in _counted_day_blocks()]
    pending_snap_block = counted_blocks[4]
    pending_wait_block = counted_blocks[5]
    reconcile_block = counted_blocks[6]
    wires_block = counted_blocks[7]

    pend_dir = tmp_path / "pending_wait"
    pend_dir.mkdir()
    pend_bin = pend_dir / "bin"
    pend_bin.mkdir()
    # 1,050 pending packs; the last one is ws-0001049, hidden past 1,000 rows.
    all_pending = [[f"ws-{i:07d}", "lease-made-up", i + 1] for i in range(1050)]
    pend_state = pend_dir / "state.json"
    pend_state.write_text(json.dumps({"pending": all_pending, "done_count": 1049, "quarantine": []}), encoding="utf-8")
    (pend_bin / "gcloud").write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, re, sys\n"
        "sql = next(a.split('=', 1)[1] for a in sys.argv[1:] if a.startswith('--sql='))\n"
        "state = json.loads(open(os.environ['PEND_STATE'], encoding='utf-8').read())\n"
        "if 'CURRENT_TIMESTAMP()' in sql:\n"
        "    print(json.dumps({'metadata': {'rowType': {'fields': [{'name': 'now'}]}}, "
        "'rows': [[state.get('now', '2026-12-24T01:00:00Z')]]}))\n"
        "elif 'tr_lease_quarantine' in sql:\n"
        "    rows = state['quarantine']\n"
        "    print(json.dumps({'metadata': {'rowType': {'fields': ["
        "{'name': 'authorization_id'}, {'name': 'reason'}, {'name': 'quarantined_at'}"
        "]}}, 'rows': rows}) if rows else '{}')\n"
        "elif 'tr_lease_winners_by_work' in sql:\n"
        "    limit = int(re.search(r'LIMIT (\\d+)', sql).group(1))\n"
        "    m = re.search(r\"workspace_id > '([^']+)'\", sql)\n"
        "    items = state['pending']\n"
        "    if m:\n"
        "        after_ws = m.group(1)\n"
        "        after_lease = re.search(r\"lease_id > '([^']+)'\", sql).group(1)\n"
        "        after_ver = int(re.search(r'commit_version > (\\d+)', sql).group(1))\n"
        "        items = [k for k in items if (k[0], k[1], k[2]) > (after_ws, after_lease, after_ver)]\n"
        "    page = items[:limit]\n"
        "    print(json.dumps({'metadata': {'rowType': {'fields': ["
        "{'name': 'workspace_id'}, {'name': 'lease_id'}, {'name': 'commit_version'}"
        "]}}, 'rows': [[ws, l, str(v)] for ws, l, v in page]}))\n"
        "else:\n"
        "    asked = {(m.group(1), m.group(2), int(m.group(3))) for m in re.finditer("
        "r\"workspace_id = '([^']+)' AND lease_id = '([^']+)' AND commit_version = (\\d+)\", sql)}\n"
        "    done_set = {tuple(k) for k in state['pending'][:state['done_count']]}\n"
        "    rows = [[ws, l, str(v), '2026-12-24T00:00:05Z' if (ws, l, v) in done_set else None] "
        "for ws, l, v in sorted(asked)]\n"
        "    print(json.dumps({'metadata': {'rowType': {'fields': ["
        "{'name': 'workspace_id'}, {'name': 'lease_id'}, {'name': 'commit_version'}, {'name': 'work_done_at'}"
        "]}}, 'rows': rows}))\n",
        encoding="utf-8",
    )
    (pend_bin / "gcloud").chmod(0o755)
    pend_env = {**os.environ, "PATH": f"{pend_bin}:{os.environ['PATH']}", "PEND_STATE": str(pend_state)}

    snap_run = subprocess.run(  # noqa: S603
        [bash, "-c", pending_snap_block],
        cwd=pend_dir, env=pend_env, capture_output=True, text=True, check=False,
    )
    assert snap_run.returncode == 0, snap_run.stdout + snap_run.stderr
    assert json.loads(snap_run.stdout)["pending_snapshot"] == 1050
    saved_keys = json.loads((pend_dir / "pending_packs.json").read_text(encoding="utf-8"))
    assert len(saved_keys) == 1050 and saved_keys[-1] == ["ws-0001049", "lease-made-up", 1050]

    wait_not_done = subprocess.run(  # noqa: S603
        [bash, "-c", pending_wait_block],
        cwd=pend_dir, env=pend_env, capture_output=True, text=True, check=False,
    )
    assert wait_not_done.returncode == 1
    wait_out = json.loads(wait_not_done.stdout)
    assert wait_out["checked"] == 1050 and wait_out["still_pending"] == 1
    assert wait_out["pending_sample"] == [["ws-0001049", "lease-made-up", 1050]]
    assert wait_out["wait_ended_at"] is None

    # Once the 1,050th pack has work_done_at set and quarantine is empty, wait
    # exits 0 and prints wait_ended_at in the same UTC format as DAY_START.
    pend_state.write_text(json.dumps({"pending": all_pending, "done_count": 1050, "quarantine": []}), encoding="utf-8")
    wait_done = subprocess.run(  # noqa: S603
        [bash, "-c", pending_wait_block],
        cwd=pend_dir, env=pend_env, capture_output=True, text=True, check=False,
    )
    assert wait_done.returncode == 0, wait_done.stdout + wait_done.stderr
    wait_done_out = json.loads(wait_done.stdout)
    assert wait_done_out["still_pending"] == 0
    assert re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", str(wait_done_out["wait_ended_at"]))
    # T is two minutes past the later of the database's time and the last
    # work_done_at the wait read (00:00:05), whichever of the two is later.
    assert wait_done_out["wait_ended_at"] == "2026-12-24T01:02:00Z"
    for now, want in (("2026-12-23T23:00:00Z", "2026-12-24T00:02:05Z"),
                      ("2026-12-24T00:00:05.000000001Z", "2026-12-24T00:02:06Z")):
        pend_state.write_text(
            json.dumps({"pending": all_pending, "done_count": 1050, "quarantine": [], "now": now}), encoding="utf-8")
        clocked = subprocess.run(  # noqa: S603
            [bash, "-c", pending_wait_block],
            cwd=pend_dir, env=pend_env, capture_output=True, text=True, check=False,
        )
        assert clocked.returncode == 0, clocked.stdout + clocked.stderr
        assert json.loads(clocked.stdout)["wait_ended_at"] == want, (now, clocked.stdout)
    # A database time that cannot be read ends the wait with nothing written down.
    pend_state.write_text(
        json.dumps({"pending": all_pending, "done_count": 1050, "quarantine": [], "now": "not-a-time"}),
        encoding="utf-8")
    unclocked = subprocess.run(  # noqa: S603
        [bash, "-c", pending_wait_block],
        cwd=pend_dir, env=pend_env, capture_output=True, text=True, check=False,
    )
    assert unclocked.returncode == 1
    assert "wait_ended_at" not in unclocked.stdout

    # Any quarantined settle still holds step 11 (exits 1).
    pend_state.write_text(
        json.dumps({"pending": all_pending, "done_count": 1050, "quarantine": [["gwa-q-1", "row_missing", "2026-12-23T12:00:00Z"]]}),
        encoding="utf-8",
    )
    wait_quar = subprocess.run(  # noqa: S603
        [bash, "-c", pending_wait_block],
        cwd=pend_dir, env=pend_env, capture_output=True, text=True, check=False,
    )
    wait_quar_out = json.loads(wait_quar.stdout)
    assert wait_quar.returncode == 1 and wait_quar_out["quarantined"] == 1
    assert wait_quar_out["wait_ended_at"] is None

    # R5 + R8 + R9 + K3 + K4: runbook text states T bounds the read, why every
    # winner of the day finished before T, how acked splits day counts and
    # late_band/early_band, and the band inequality.
    assert "DAY_START <= acked < DAY_END" in flat_step5
    assert "day_count - late_band <= edge_count <= day_count + early_band" in flat_step5
    assert "bounds the read" in flat_step5
    assert "finished before `T`" in flat_step5

    # Execute the runbook's reconciliation block against stub gcloud for a clean
    # day with: in-day winners, a 23:59:59 winner finishing at 00:00:01 (in-day
    # and in late_band), an early-band winner acked 30 s before DAY_START, ten
    # genuine next-day winners read before T (integrity-checked, excluded from
    # day counts), a refund winner without acked, bad origins, missing acked,
    # and duplicate winners.
    rec_dir = tmp_path / "reconcile"
    rec_dir.mkdir()
    (rec_dir / "apart.txt").write_text("gwa-apart-1\n", encoding="utf-8")
    rec_bin = rec_dir / "bin"
    rec_bin.mkdir()
    (rec_bin / "gcloud").write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "sql = next(a.split('=', 1)[1] for a in sys.argv[1:] if a.startswith('--sql='))\n"
        "with open(os.environ['REC_SQL_LOG'], 'a', encoding='utf-8') as log:\n"
        "    log.write(sql + '\\n')\n"
        "data = json.loads(open(os.environ['REC_DATA'], encoding='utf-8').read())\n"
        "if 'tr_lease_winners' in sql:\n"
        "    print(json.dumps(data['packs']))\n"
        "else:\n"
        "    print(json.dumps(data['auths']))\n",
        encoding="utf-8",
    )
    (rec_bin / "gcloud").chmod(0o755)
    early_band_pack = json.dumps({
        "v": 1,
        "winners": [
            {"a": "gwa-early-band", "kind": "settle", "work": {"origin": "async_v1", "acked": "2026-12-22T23:59:30Z"}},
        ],
    })
    clean_pack = json.dumps({
        "v": 1,
        "winners": [
            {"a": "gwa-marked-1", "kind": "settle", "work": {"origin": "async_v1", "acked": "2026-12-23T00:59:59Z"}},
            {"a": "gwa-marked-2", "kind": "settle", "work": {"origin": "older", "acked": "2026-12-23T00:59:59Z"}},
            {"a": "gwa-unmarked-1", "kind": "settle", "work": {"origin": "async_v1", "acked": "2026-12-23T00:59:59Z"}},
            {"a": "gwa-refund-1", "kind": "refund", "work": {}},
        ],
    })
    late_band_pack = json.dumps({
        "v": 1,
        "winners": [
            {"a": "gwa-after-midnight", "kind": "settle", "work": {"origin": "async_v1", "acked": "2026-12-23T23:59:59Z"}},
        ],
    })
    next_day_pack = json.dumps({
        "v": 1,
        "winners": [
            {"a": f"gwa-next-day-{n}", "kind": "settle", "work": {"origin": "async_v1", "acked": "2026-12-24T00:01:00Z"}}
            for n in range(1, 11)
        ],
    })
    clean_data = {
        "packs": {
            "metadata": {"rowType": {"fields": [
                {"name": "workspace_id"}, {"name": "lease_id"}, {"name": "commit_version"},
                {"name": "work_done_at"}, {"name": "pack_json"},
            ]}},
            "rows": [
                ["ws-made-up", "lease-1", "1", "2026-12-23T00:00:02Z", early_band_pack],
                ["ws-made-up", "lease-1", "2", "2026-12-23T01:00:00Z", clean_pack],
                # R8 + K3: settle acked at 23:59:59 whose work finished at 00:00:01.
                ["ws-made-up", "lease-1", "3", "2026-12-24T00:00:01Z", late_band_pack],
                # K3: ten genuine next-day winners read before T.
                ["ws-made-up", "lease-1", "4", "2026-12-24T00:02:00Z", next_day_pack],
            ],
        },
        "auths": {
            "metadata": {"rowType": {"fields": [
                {"name": "authorization_id"}, {"name": "lease_mark"}, {"name": "settled"},
                {"name": "finalization_outcome"}, {"name": "settle_origins"},
            ]}},
            "rows": [
                ["gwa-early-band", "settle", True, "settled", ["async_v1"]],
                ["gwa-marked-1", "settle", True, "settled", ["async_v1"]],
                ["gwa-marked-2", "settle", True, "settled", ["older"]],
                ["gwa-unmarked-1", None, True, "settled", None],
                ["gwa-after-midnight", "settle", True, "settled", ["async_v1"]],
                *(
                    [f"gwa-next-day-{n}", "settle", True, "settled", ["async_v1"]]
                    for n in range(1, 11)
                ),
                ["gwa-apart-1", "settle", True, "settled", ["sync"]],
            ],
        },
    }
    rec_data = rec_dir / "data.json"
    rec_sql_log = rec_dir / "sql.log"
    rec_data.write_text(json.dumps(clean_data), encoding="utf-8")
    rec_env = {
        **os.environ,
        "PATH": f"{rec_bin}:{os.environ['PATH']}",
        "REC_DATA": str(rec_data),
        "REC_SQL_LOG": str(rec_sql_log),
    }
    ok_rec = subprocess.run(  # noqa: S603
        [bash, "-c", reconcile_block],
        cwd=rec_dir, env=rec_env, capture_output=True, text=True, check=False,
    )
    assert ok_rec.returncode == 0, ok_rec.stdout + ok_rec.stderr
    rec_out = json.loads(ok_rec.stdout)
    # K3: ten next-day winners read before T and the early-band winner do NOT
    # enter marked_winners_by_origin; the 23:59:59 settle IS in late_band, and
    # the 23:59:30 pre-day settle IS in early_band.
    assert rec_out["marked_winners_by_origin"] == {"async_v1": 2, "older": 1}
    assert rec_out["late_band"] == {"async_v1": 1}
    assert rec_out["early_band"] == {"async_v1": 1}
    assert rec_out["unmarked_winners"] == 1
    assert rec_out["unmarked_late_band"] == 0
    assert rec_out["unmarked_early_band"] == 0
    assert rec_out["out_of_day_winners"] == 11
    assert rec_out["problem_count"] == 0
    # K4: verify SQL query bounds work_done_at by [DAY_START - 120s, T], not DAY_END.
    pack_sql = rec_sql_log.read_text(encoding="utf-8").splitlines()[0]
    assert "work_done_at >= TIMESTAMP '2026-12-22T23:58:00Z'" in pack_sql
    assert "work_done_at <= TIMESTAMP '2026-12-24T00:15:00Z'" in pack_sql
    assert "work_done_at < TIMESTAMP '2026-12-24T00:00:00Z'" not in pack_sql

    # K3 integrity preservation: a fault on a next-day winner read before T is
    # still caught even though next-day winners do not enter day counts.
    bad_next_day = json.loads(json.dumps(clean_data))
    bad_next_day["auths"]["rows"][5][4] = ["edge"]
    rec_data.write_text(json.dumps(bad_next_day), encoding="utf-8")
    bad_next_res = subprocess.run(  # noqa: S603
        [bash, "-c", reconcile_block],
        cwd=rec_dir, env=rec_env, capture_output=True, text=True, check=False,
    )
    assert bad_next_res.returncode == 1
    assert json.loads(bad_next_res.stdout)["problem_count"] == 2

    # K3: a settle winner with no acked (or unreadable acked) is a problem.
    for bad_acked in ("MISSING", None, "not-a-timestamp", "0001-01-01T00:00:00Z"):
        missing_acked = json.loads(json.dumps(clean_data))
        work_obj: dict[str, object] = {"origin": "async_v1"}
        if bad_acked != "MISSING":
            work_obj["acked"] = bad_acked
        missing_acked["packs"]["rows"][2][4] = json.dumps({
            "v": 1,
            "winners": [{"a": "gwa-after-midnight", "kind": "settle", "work": work_obj}],
        })
        rec_data.write_text(json.dumps(missing_acked), encoding="utf-8")
        miss_res = subprocess.run(  # noqa: S603
            [bash, "-c", reconcile_block],
            cwd=rec_dir, env=rec_env, capture_output=True, text=True, check=False,
        )
        assert miss_res.returncode == 1, bad_acked
        miss_out = json.loads(miss_res.stdout)
        assert miss_out["problem_count"] == 1, (bad_acked, miss_out)
        assert any("acked" in p for p in miss_out["problems"]), (bad_acked, miss_out)

    # A refund winner whose pack says "edge" is a fault too: the rule is for every winner.
    edge_refund = json.loads(json.dumps(clean_data))
    for pack_row in edge_refund["packs"]["rows"]:
        pack = json.loads(pack_row[4])
        for winner in pack["winners"]:
            if winner["a"] == "gwa-refund-1":
                winner["work"]["origin"] = "edge"
        pack_row[4] = json.dumps(pack)
    rec_data.write_text(json.dumps(edge_refund), encoding="utf-8")
    refund_res = subprocess.run(  # noqa: S603
        [bash, "-c", reconcile_block],
        cwd=rec_dir, env=rec_env, capture_output=True, text=True, check=False,
    )
    assert refund_res.returncode == 1, refund_res.stdout + refund_res.stderr
    assert any("gwa-refund-1" in p and "edge" in p for p in json.loads(refund_res.stdout)["problems"])

    # An unmarked winner whose pack says "edge" is a fault, whatever its row's mark.
    edge_unmarked = json.loads(json.dumps(clean_data))
    for pack_row in edge_unmarked["packs"]["rows"]:
        pack = json.loads(pack_row[4])
        for winner in pack["winners"]:
            if winner["a"] == "gwa-unmarked-1":
                winner["work"]["origin"] = "edge"
        pack_row[4] = json.dumps(pack)
    rec_data.write_text(json.dumps(edge_unmarked), encoding="utf-8")
    edge_res = subprocess.run(  # noqa: S603
        [bash, "-c", reconcile_block],
        cwd=rec_dir, env=rec_env, capture_output=True, text=True, check=False,
    )
    assert edge_res.returncode == 1, edge_res.stdout + edge_res.stderr
    edge_out = json.loads(edge_res.stdout)
    assert any("gwa-unmarked-1" in p and "edge" in p for p in edge_out["problems"]), edge_out

    # A DAY_START with a fraction of a second keeps it in the read's start.
    rec_data.write_text(json.dumps(clean_data), encoding="utf-8")
    rec_sql_log.write_text("", encoding="utf-8")
    frac_block = reconcile_block.replace(
        "DAY_START=2026-12-23T00:00:00Z DAY_END=2026-12-24T00:00:00Z",
        "DAY_START=2026-12-23T00:00:00.123456789Z DAY_END=2026-12-24T00:00:00.123456789Z",
    )
    assert frac_block != reconcile_block
    subprocess.run(  # noqa: S603
        [bash, "-c", frac_block],
        cwd=rec_dir, env=rec_env, capture_output=True, text=True, check=False,
    )
    frac_sql = rec_sql_log.read_text(encoding="utf-8").splitlines()[0]
    read_start = re.search(r"work_done_at >= TIMESTAMP '([^']+)'", frac_sql)
    assert read_start, frac_sql
    assert _instant_ns(read_start.group(1)) == _instant_ns("2026-12-23T00:00:00.123456789Z") - 120 * 10**9

    # A marked winner with missing settle_origins or unexpected "edge" origin fails.
    bad_data = json.loads(json.dumps(clean_data))
    bad_data["auths"]["rows"][1][4] = ["edge"]
    rec_data.write_text(json.dumps(bad_data), encoding="utf-8")
    bad_rec = subprocess.run(  # noqa: S603
        [bash, "-c", reconcile_block],
        cwd=rec_dir, env=rec_env, capture_output=True, text=True, check=False,
    )
    assert bad_rec.returncode == 1
    assert json.loads(bad_rec.stdout)["problem_count"] == 2  # unexpected edge + origin != pack

    # R9 / Finding 9: two packs reporting "older" then "async_v1" for the same
    # authorization must fail (never overwrite the first winner), and two packs
    # with the SAME origin must also fail as a duplicate winner.
    dup_conflict = json.loads(json.dumps(clean_data))
    dup_conflict["packs"]["rows"] = [
        ["ws-made-up", "lease-1", "1", "2026-12-23T01:00:00Z", json.dumps({
            "v": 1, "winners": [{"a": "gwa-marked-1", "kind": "settle", "work": {"origin": "older", "acked": "2026-12-23T00:59:59Z"}}],
        })],
        ["ws-made-up", "lease-1", "2", "2026-12-23T01:05:00Z", json.dumps({
            "v": 1, "winners": [{"a": "gwa-marked-1", "kind": "settle", "work": {"origin": "async_v1", "acked": "2026-12-23T00:59:59Z"}}],
        })],
    ]
    rec_data.write_text(json.dumps(dup_conflict), encoding="utf-8")
    dup_conflict_res = subprocess.run(  # noqa: S603
        [bash, "-c", reconcile_block],
        cwd=rec_dir, env=rec_env, capture_output=True, text=True, check=False,
    )
    assert dup_conflict_res.returncode == 1
    dup_conflict_out = json.loads(dup_conflict_res.stdout)
    assert dup_conflict_out["problem_count"] == 2
    assert any("duplicate winner" in p for p in dup_conflict_out["problems"])
    assert any("row origin 'async_v1' != pack origin 'older'" in p for p in dup_conflict_out["problems"])

    dup_same = json.loads(json.dumps(clean_data))
    dup_same["packs"]["rows"] = [
        ["ws-made-up", "lease-1", "1", "2026-12-23T01:00:00Z", json.dumps({
            "v": 1, "winners": [{"a": "gwa-marked-1", "kind": "settle", "work": {"origin": "async_v1", "acked": "2026-12-23T00:59:59Z"}}],
        })],
        ["ws-made-up", "lease-1", "2", "2026-12-23T01:05:00Z", json.dumps({
            "v": 1, "winners": [{"a": "gwa-marked-1", "kind": "settle", "work": {"origin": "async_v1", "acked": "2026-12-23T00:59:59Z"}}],
        })],
    ]
    rec_data.write_text(json.dumps(dup_same), encoding="utf-8")
    dup_same_res = subprocess.run(  # noqa: S603
        [bash, "-c", reconcile_block],
        cwd=rec_dir, env=rec_env, capture_output=True, text=True, check=False,
    )
    assert dup_same_res.returncode == 1
    dup_same_out = json.loads(dup_same_res.stdout)
    assert dup_same_out["problem_count"] == 1
    assert any("duplicate winner" in p for p in dup_same_out["problems"])

    # K4: moving-database paging test. Seed 450 rows in [DAY_START, T] (440
    # in-day + 10 next-day up to T, including a row right at T) and add 200 new
    # rows after T between every two page reads; the loop must terminate in 3
    # pages with all 450 rows up to T and none after T.
    k4_dir = tmp_path / "k4_moving_db"
    k4_dir.mkdir()
    k4_bin = k4_dir / "bin"
    k4_bin.mkdir()
    base_ts = dt.datetime(2026, 12, 23, 1, 0, 0, tzinfo=dt.UTC)
    t_str = "2026-12-24T00:15:00Z"
    initial_rows: list[list[object]] = []
    k4_auths: dict[str, list[object]] = {}
    for idx in range(440):
        done_ts = (base_ts + dt.timedelta(seconds=idx)).strftime("%Y-%m-%dT%H:%M:%SZ")
        acked_ts = (base_ts + dt.timedelta(seconds=idx)).strftime("%Y-%m-%dT%H:%M:%SZ")
        aid = f"gwa-k4-day-{idx:04d}"
        pack = json.dumps({"v": 1, "winners": [{"a": aid, "kind": "settle", "work": {"origin": "async_v1", "acked": acked_ts}}]})
        initial_rows.append([f"ws-{idx:04d}", "lease-k4", idx + 1, done_ts, pack])
        k4_auths[aid] = [aid, "settle", True, "settled", ["async_v1"]]
    for idx in range(10):
        done_ts = t_str if idx == 9 else f"2026-12-24T00:14:{idx:02d}Z"
        aid = f"gwa-k4-pre-t-{idx:04d}"
        pack = json.dumps({"v": 1, "winners": [{"a": aid, "kind": "settle", "work": {"origin": "async_v1", "acked": "2026-12-24T00:05:00Z"}}]})
        initial_rows.append([f"ws-t-{idx:04d}", "lease-k4", idx + 1, done_ts, pack])
        k4_auths[aid] = [aid, "settle", True, "settled", ["async_v1"]]
    # An early-band settle whose work was done before DAY_START is read and
    # counted in its band; a pack done before the read's start is not read.
    for aid, done_ts, acked_ts in (
        ("gwa-k4-early-band", "2026-12-22T23:59:31Z", "2026-12-22T23:59:30Z"),
        ("gwa-k4-before-read", "2026-12-22T23:57:59Z", "2026-12-22T23:57:58Z"),
        ("gwa-k4-just-after-t", "2026-12-24T00:15:00.000000001Z", "2026-12-24T00:10:00Z"),
    ):
        pack = json.dumps({"v": 1, "winners": [{"a": aid, "kind": "settle", "work": {"origin": "async_v1", "acked": acked_ts}}]})
        initial_rows.append(["ws-k4-edge", "lease-k4", len(initial_rows) + 1, done_ts, pack])
        k4_auths[aid] = [aid, "settle", True, "settled", ["async_v1"]]
    k4_state_path = k4_dir / "state.json"
    k4_state_path.write_text(
        json.dumps({"rows": initial_rows, "auths": k4_auths, "page_calls": 0, "added_after_t": 0, "seen_auth_ids": []}),
        encoding="utf-8",
    )
    (k4_bin / "gcloud").write_text(
        "#!/usr/bin/env python3\n"
        "import datetime as dt, json, os, re, sys\n"
        "sql = next(a.split('=', 1)[1] for a in sys.argv[1:] if a.startswith('--sql='))\n"
        "state_path = os.environ['K4_STATE']\n"
        "state = json.loads(open(state_path, encoding='utf-8').read())\n"
        "if 'tr_lease_winners' in sql:\n"
        "    state['page_calls'] += 1\n"
        "    if state['page_calls'] > 10:\n"
        "        raise SystemExit('unbounded pagination did not terminate')\n"
        "    limit = int(re.search(r'LIMIT (\\d+)', sql).group(1))\n"
        "    m_ge = re.search(r\"work_done_at >= TIMESTAMP '([^']+)'\", sql)\n"
        "    m_le = re.search(r\"work_done_at <= TIMESTAMP '([^']+)'\", sql)\n"
        "    m_gt = re.search(r\"work_done_at > TIMESTAMP '([^']+)' OR workspace_id > '([^']+)'\", sql)\n"
        "    def ts(s):\n"
        "        m = re.fullmatch(r'([0-9-]+T[0-9:]+)(?:[.]([0-9]{1,9}))?Z', s)\n"
        "        base = dt.datetime.fromisoformat(m.group(1) + '+00:00')\n"
        "        return int(base.timestamp()) * 10**9 + int((m.group(2) or '').ljust(9, '0'))\n"
        "    rows = list(state['rows'])\n"
        "    rows.sort(key=lambda r: (ts(r[3]), r[0], r[1], int(r[2])))\n"
        "    if m_ge:\n"
        "        rows = [r for r in rows if ts(r[3]) >= ts(m_ge.group(1))]\n"
        "    if m_le:\n"
        "        rows = [r for r in rows if ts(r[3]) <= ts(m_le.group(1))]\n"
        "    if m_gt:\n"
        "        at = m_gt.group(1)\n"
        "        ws = m_gt.group(2)\n"
        "        lease = re.search(r\"lease_id > '([^']+)'\", sql).group(1)\n"
        "        ver = int(re.search(r'commit_version > (\\d+)', sql).group(1))\n"
        "        rows = [r for r in rows if (ts(r[3]), r[0], r[1], int(r[2])) > (ts(at), ws, lease, ver)]\n"
        "    page = rows[:limit]\n"
        "    # Add 200 new packs after T between successive page reads.\n"
        "    base_after = dt.datetime(2026, 12, 24, 0, 15, 1, tzinfo=dt.UTC) + dt.timedelta(seconds=state['added_after_t'])\n"
        "    for j in range(200):\n"
        "        n = state['added_after_t'] + j\n"
        "        ts = (base_after + dt.timedelta(seconds=j)).strftime('%Y-%m-%dT%H:%M:%SZ')\n"
        "        aid = f'gwa-after-t-{n:05d}'\n"
        "        pack = json.dumps({'v': 1, 'winners': [{'a': aid, 'kind': 'settle', 'work': {'origin': 'async_v1', 'acked': ts}}]})\n"
        "        state['rows'].append([f'ws-post-{n:05d}', 'lease-post', n + 1, ts, pack])\n"
        "        state['auths'][aid] = [aid, 'settle', True, 'settled', ['async_v1']]\n"
        "    state['added_after_t'] += 200\n"
        "    open(state_path, 'w', encoding='utf-8').write(json.dumps(state))\n"
        "    print(json.dumps({'metadata': {'rowType': {'fields': ["
        "{'name': 'workspace_id'}, {'name': 'lease_id'}, {'name': 'commit_version'}, {'name': 'work_done_at'}, {'name': 'pack_json'}"
        "]}}, 'rows': [[r[0], r[1], str(r[2]), r[3], r[4]] for r in page]}))\n"
        "else:\n"
        "    asked = re.findall(r\"'([^']+)'\", sql.split('IN (', 1)[1])\n"
        "    state['seen_auth_ids'].extend(asked)\n"
        "    open(state_path, 'w', encoding='utf-8').write(json.dumps(state))\n"
        "    rows = [state['auths'][aid] for aid in asked if aid in state['auths']]\n"
        "    print(json.dumps({'metadata': {'rowType': {'fields': ["
        "{'name': 'authorization_id'}, {'name': 'lease_mark'}, {'name': 'settled'}, {'name': 'finalization_outcome'}, {'name': 'settle_origins'}"
        "]}}, 'rows': rows}))\n",
        encoding="utf-8",
    )
    (k4_bin / "gcloud").chmod(0o755)
    k4_res = subprocess.run(  # noqa: S603
        [bash, "-c", reconcile_block],
        cwd=k4_dir,
        env={**os.environ, "PATH": f"{k4_bin}:{os.environ['PATH']}", "K4_STATE": str(k4_state_path)},
        capture_output=True, text=True, check=False,
    )
    assert k4_res.returncode == 0, k4_res.stdout + k4_res.stderr
    k4_out = json.loads(k4_res.stdout)
    k4_final_state = json.loads(k4_state_path.read_text(encoding="utf-8"))
    assert k4_final_state["page_calls"] == 3
    assert k4_out["marked_winners_by_origin"] == {"async_v1": 440}
    assert k4_out["out_of_day_winners"] == 11
    assert k4_out["early_band"] == {"async_v1": 1}
    assert k4_out["problem_count"] == 0
    assert len(k4_final_state["seen_auth_ids"]) == 451
    assert "gwa-k4-early-band" in k4_final_state["seen_auth_ids"]
    assert "gwa-k4-before-read" not in k4_final_state["seen_auth_ids"]
    assert "gwa-k4-just-after-t" not in k4_final_state["seen_auth_ids"]
    assert "gwa-k4-pre-t-0009" in k4_final_state["seen_auth_ids"]
    assert not any(aid.startswith("gwa-after-t-") for aid in k4_final_state["seen_auth_ids"])

    # R11 / Finding 11 + K5 + K6: Monitoring reads follow nextPageToken across
    # pages, keep the access token only inside a private temp dir (umask 077,
    # mktemp -d, cleaned up on EXIT), never write token.txt in cwd, and reject
    # any page whose body is not one JSON object (empty body, [], multiple).
    ceiling_block = next(b for b in step5_blocks if "backend_request_count" in b)
    rollback_block = next(b for b in step6_blocks if "instance_count" in b)
    mon_dir = tmp_path / "monitoring_pages"
    mon_dir.mkdir()
    mon_tmp = tmp_path / "monitoring_tmp"
    mon_tmp.mkdir()
    mon_bin = tmp_path / "monitoring_bin"
    mon_bin.mkdir()
    mon_mktemp_log = tmp_path / "monitoring_mktemp.log"
    (mon_bin / "mktemp").write_text(
        f"#!/usr/bin/env bash\n"
        f'd="$({real_mktemp} -d "${{TMPDIR:?}}/work.XXXXXX")" || exit 1\n'
        'printf \'%s\\n\' "$d" >> "${MKTEMP_LOG:?}"\n'
        'printf \'%s\\n\' "$d"\n',
        encoding="utf-8",
    )
    (mon_bin / "mktemp").chmod(0o755)
    (mon_bin / "gcloud").write_text(
        "#!/usr/bin/env bash\n"
        'if [ "$1" = "auth" ]; then echo "stub-token"; exit 0; fi\n'
        'if [ "$1" = "run" ]; then echo "100% trusted-router-02000-new"; exit 0; fi\n'
        "exit 1\n",
        encoding="utf-8",
    )
    (mon_bin / "gcloud").chmod(0o755)
    (mon_bin / "curl").write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, stat, sys\n"
        "from pathlib import Path\n"
        "cwd = Path.cwd()\n"
        "assert not (cwd / 'token.txt').exists(), 'token.txt must not be written in cwd'\n"
        "tmp_root = Path(os.environ['TMPDIR'])\n"
        "token_files = list(tmp_root.glob('*/token.txt'))\n"
        "assert len(token_files) == 1, token_files\n"
        "tok_file = token_files[0]\n"
        "assert stat.S_IMODE(tok_file.parent.stat().st_mode) == 0o700\n"
        "assert stat.S_IMODE(tok_file.stat().st_mode) == 0o600\n"
        "args = ' '.join(sys.argv[1:])\n"
        "is_page2 = 'pageToken=tok-page-2' in args\n"
        "if 'instance_count' in args:\n"
        "    if not is_page2:\n"
        "        print(json.dumps({'timeSeries': [{'resource': {'labels': {'location': 'us-central1', 'revision_name': 'trusted-router-02000-new'}}, 'points': [{'value': {'int64Value': '2'}}]}], 'executionErrors': [], 'unreachable': [], 'nextPageToken': 'tok-page-2'}))\n"
        "    else:\n"
        "        print(json.dumps({'timeSeries': [{'resource': {'labels': {'location': 'europe-west4', 'revision_name': 'trusted-router-01999-old'}}, 'points': [{'value': {'int64Value': '3'}}]}]}))\n"
        "else:\n"
        "    if not is_page2:\n"
        "        print(json.dumps({'timeSeries': [{'points': [{'value': {'int64Value': '7500'}}]}], 'nextPageToken': 'tok-page-2'}))\n"
        "    else:\n"
        "        print(json.dumps({'timeSeries': [{'points': [{'value': {'int64Value': '1200'}}]}], 'executionErrors': []}))\n",
        encoding="utf-8",
    )
    (mon_bin / "curl").chmod(0o755)
    mon_env = {
        **os.environ,
        "PATH": f"{mon_bin}:{os.environ['PATH']}",
        "TMPDIR": str(mon_tmp),
        "MKTEMP_LOG": str(mon_mktemp_log),
    }

    rb_ok = subprocess.run(  # noqa: S603
        [bash, "-c", "umask 022\n" + rollback_block],
        cwd=mon_dir, env=mon_env, capture_output=True, text=True, check=False,
    )
    assert rb_ok.returncode == 0, rb_ok.stdout + rb_ok.stderr
    rb_json_start = rb_ok.stdout.index("[")
    rb_series = json.loads(rb_ok.stdout[rb_json_start:])
    assert rb_series == [
        {"region": "us-central1", "revision": "trusted-router-02000-new", "latest_instances": 2},
        {"region": "europe-west4", "revision": "trusted-router-01999-old", "latest_instances": 3},
    ]
    assert list(mon_dir.iterdir()) == []
    assert list(mon_tmp.iterdir()) == []

    ceil_ok = subprocess.run(  # noqa: S603
        [bash, "-c", "umask 022\n" + ceiling_block],
        cwd=mon_dir, env=mon_env, capture_output=True, text=True, check=False,
    )
    assert ceil_ok.returncode == 0, ceil_ok.stdout + ceil_ok.stderr
    # The highest count is on the first page: a read that kept only the
    # last page would print 1200.
    assert ceil_ok.stdout.strip() == "7500"
    assert list(mon_dir.iterdir()) == []
    assert list(mon_tmp.iterdir()) == []
    mon_dirs_made = mon_mktemp_log.read_text(encoding="utf-8").splitlines()
    assert len(mon_dirs_made) == 2 and all(not Path(d).exists() for d in mon_dirs_made)

    # K5 + K6: empty body, [], or two JSON values on page 1 or page 2 must make
    # both Monitoring reads exit 1, print nothing that looks like a result, and
    # leave no token file in cwd or TMPDIR.
    for block_name, block in (("ceiling", ceiling_block), ("rollback", rollback_block)):
        for bad_label, curl_script in (
            ("empty_page1", "#!/usr/bin/env bash\nexit 0\n"),
            ("array_page1", "#!/usr/bin/env bash\nprintf '[]\\n'\nexit 0\n"),
            ("two_objects_page1", "#!/usr/bin/env bash\nprintf '{}\\n{}\\n'\nexit 0\n"),
            (
                "empty_page2",
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "if 'pageToken=tok-2' in ' '.join(sys.argv[1:]):\n"
                "    sys.exit(0)\n"
                "print(json.dumps({'timeSeries': [], 'nextPageToken': 'tok-2'}))\n",
            ),
            (
                "array_page2",
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "if 'pageToken=tok-2' in ' '.join(sys.argv[1:]):\n"
                "    print('[]')\n"
                "    sys.exit(0)\n"
                "print(json.dumps({'timeSeries': [], 'nextPageToken': 'tok-2'}))\n",
            ),
            (
                "execution_errors_page1",
                "#!/usr/bin/env python3\n"
                "import json\n"
                "print(json.dumps({'timeSeries': [], 'executionErrors': [{'code': 4, 'message': 'partial'}]}))\n",
            ),
            (
                "execution_errors_full_page1",
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "if 'pageToken=tok-2' in ' '.join(sys.argv[1:]):\n"
                "    print(json.dumps({'timeSeries': [{'resource': {'labels': {'location': 'us-east4', 'revision_name': 'r'}}, 'points': [{'value': {'int64Value': '1'}}]}]}))\n"
                "    sys.exit(0)\n"
                "print(json.dumps({'timeSeries': [{'resource': {'labels': {'location': 'us-central1', 'revision_name': 'r'}}, 'points': [{'value': {'int64Value': '7500'}}]}], 'executionErrors': [{'code': 4, 'message': 'partial'}], 'nextPageToken': 'tok-2'}))\n",
            ),
            (
                "unreachable_page1",
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "if 'pageToken=tok-2' in ' '.join(sys.argv[1:]):\n"
                "    print(json.dumps({'timeSeries': [], 'executionErrors': []}))\n"
                "    sys.exit(0)\n"
                "print(json.dumps({'timeSeries': [{'resource': {'labels': {'location': 'us-central1', 'revision_name': 'r'}}, 'points': [{'value': {'int64Value': '7500'}}]}], 'executionErrors': [], 'unreachable': ['projects/x'], 'nextPageToken': 'tok-2'}))\n",
            ),
            (
                "unreachable_page2",
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "if 'pageToken=tok-2' in ' '.join(sys.argv[1:]):\n"
                "    print(json.dumps({'timeSeries': [], 'executionErrors': [], 'unreachable': ['projects/x']}))\n"
                "    sys.exit(0)\n"
                "print(json.dumps({'timeSeries': [], 'nextPageToken': 'tok-2'}))\n",
            ),
            (
                "unreachable_not_a_list",
                "#!/usr/bin/env python3\n"
                "import json\n"
                "print(json.dumps({'timeSeries': [], 'unreachable': False}))\n",
            ),
            (
                "execution_errors_not_a_list_page2",
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "if 'pageToken=tok-2' in ' '.join(sys.argv[1:]):\n"
                "    print(json.dumps({'timeSeries': [], 'executionErrors': {}}))\n"
                "    sys.exit(0)\n"
                "print(json.dumps({'timeSeries': [], 'nextPageToken': 'tok-2'}))\n",
            ),
            (
                "execution_errors_null",
                "#!/usr/bin/env python3\n"
                "import json\n"
                "print(json.dumps({'timeSeries': [], 'executionErrors': None}))\n",
            ),
            (
                "next_page_token_false",
                "#!/usr/bin/env python3\n"
                "import json\n"
                "print(json.dumps({'timeSeries': [{'resource': {'labels': {'location': 'us-central1', 'revision_name': 'r'}}, 'points': [{'value': {'int64Value': '7500'}}]}], 'nextPageToken': False}))\n",
            ),
            (
                "next_page_token_number_page2",
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "if 'pageToken=tok-2' in ' '.join(sys.argv[1:]):\n"
                "    print(json.dumps({'timeSeries': [], 'nextPageToken': 5}))\n"
                "    sys.exit(0)\n"
                "print(json.dumps({'timeSeries': [], 'nextPageToken': 'tok-2'}))\n",
            ),
            (
                "time_series_false_page2",
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "if 'pageToken=tok-2' in ' '.join(sys.argv[1:]):\n"
                "    print(json.dumps({'timeSeries': False}))\n"
                "    sys.exit(0)\n"
                "print(json.dumps({'timeSeries': [{'resource': {'labels': {'location': 'us-central1', 'revision_name': 'r'}}, 'points': [{'value': {'int64Value': '1200'}}]}], 'nextPageToken': 'tok-2'}))\n",
            ),
            (
                "execution_errors_page2",
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "if 'pageToken=tok-2' in ' '.join(sys.argv[1:]):\n"
                "    print(json.dumps({'timeSeries': [], 'executionErrors': [{'code': 4, 'message': 'partial'}]}))\n"
                "    sys.exit(0)\n"
                "print(json.dumps({'timeSeries': [], 'nextPageToken': 'tok-2'}))\n",
            ),
        ):
            sub_cwd = tmp_path / f"k5_{block_name}_{bad_label}_cwd"
            sub_tmp = tmp_path / f"k5_{block_name}_{bad_label}_tmp"
            sub_bin = tmp_path / f"k5_{block_name}_{bad_label}_bin"
            sub_mktemp_log = tmp_path / f"k5_{block_name}_{bad_label}_mktemp.log"
            sub_cwd.mkdir()
            sub_tmp.mkdir()
            sub_bin.mkdir()
            (sub_bin / "mktemp").write_text(
                f"#!/usr/bin/env bash\n"
                f'd="$({real_mktemp} -d "${{TMPDIR:?}}/work.XXXXXX")" || exit 1\n'
                'printf \'%s\\n\' "$d" >> "${MKTEMP_LOG:?}"\n'
                'printf \'%s\\n\' "$d"\n',
                encoding="utf-8",
            )
            (sub_bin / "mktemp").chmod(0o755)
            (sub_bin / "gcloud").write_text(
                "#!/usr/bin/env bash\n"
                'if [ "$1" = "auth" ]; then echo "stub-token"; exit 0; fi\n'
                'if [ "$1" = "run" ]; then echo "100% trusted-router-02000-new"; exit 0; fi\n'
                "exit 1\n",
                encoding="utf-8",
            )
            (sub_bin / "gcloud").chmod(0o755)
            (sub_bin / "curl").write_text(curl_script, encoding="utf-8")
            (sub_bin / "curl").chmod(0o755)
            res = subprocess.run(  # noqa: S603
                [bash, "-c", "umask 022\n" + block],
                cwd=sub_cwd,
                env={
                    **os.environ,
                    "PATH": f"{sub_bin}:{os.environ['PATH']}",
                    "TMPDIR": str(sub_tmp),
                    "MKTEMP_LOG": str(sub_mktemp_log),
                },
                capture_output=True, text=True, check=False,
            )
            assert res.returncode == 1, (block_name, bad_label, res.returncode, res.stdout, res.stderr)
            assert res.stdout.strip() == "", (block_name, bad_label, res.stdout)
            assert list(sub_cwd.iterdir()) == [], (block_name, bad_label, list(sub_cwd.iterdir()))
            assert list(sub_tmp.iterdir()) == [], (block_name, bad_label, list(sub_tmp.iterdir()))
            made_dirs = sub_mktemp_log.read_text(encoding="utf-8").splitlines()
            assert len(made_dirs) == 1 and not Path(made_dirs[0]).exists()
    for tok_block in (ceiling_block, rollback_block):
        assert "umask 077" in tok_block
        assert 'work="$(mktemp -d)"' in tok_block
        assert "trap 'rm -rf \"$work\"' EXIT" in tok_block
        assert 'type == "object"' in tok_block

    # R10 / Finding 10: every read block in Step 5 and Step 6 must exit nonzero
    # and print nothing that looks like a result when a read stub emits valid
    # partial output and exits 1.
    def _run_failing_read(
        name: str,
        block: str,
        *,
        gcloud_body: str,
        curl_body: str | None = None,
        prep: dict[str, str] | None = None,
    ) -> None:
        sub = tmp_path / f"fail_{name}"
        sub.mkdir()
        sbin = sub / "bin"
        sbin.mkdir()
        (sbin / "gcloud").write_text(gcloud_body, encoding="utf-8")
        (sbin / "gcloud").chmod(0o755)
        if curl_body is not None:
            (sbin / "curl").write_text(curl_body, encoding="utf-8")
            (sbin / "curl").chmod(0o755)
        for fname, content in (prep or {}).items():
            (sub / fname).write_text(content, encoding="utf-8")
        res = subprocess.run(  # noqa: S603
            [bash, "-c", block],
            cwd=sub,
            env={**os.environ, "HOME": str(sub), "PATH": f"{sbin}:{os.environ['PATH']}"},
            capture_output=True, text=True, check=False,
        )
        assert res.returncode != 0, (name, res.stdout, res.stderr)
        assert res.stdout.strip() == "", (name, res.stdout)

    _run_failing_read(
        "settles_log",
        counted_blocks[0],
        gcloud_body='#!/usr/bin/env bash\nprintf "tr-fastpath-19\\t2026-12-23T00:01:00Z\\tfastpath edge settles total: metric=edge_settles process=a1 last=0 at_ms=1 totals={}\\n"\nexit 1\n',
    )
    _run_failing_read(
        "served_instances_list",
        counted_blocks[1],
        gcloud_body=(
            "#!/usr/bin/env bash\n"
            'if [ "$1" = "compute" ]; then printf "addr-19\\ttr-fastpath-19\\n"; exit 1; fi\n'
            'printf "addr-19\\t2026-12-23T00:00:01Z\\n"; exit 0\n'
        ),
    )
    _run_failing_read(
        "served_logging_read",
        counted_blocks[1],
        gcloud_body=(
            "#!/usr/bin/env bash\n"
            'if [ "$1" = "compute" ]; then printf "addr-19\\ttr-fastpath-19\\n"; exit 0; fi\n'
            'printf "addr-19\\t2026-12-23T00:00:01Z\\n"; exit 1\n'
        ),
    )
    _run_failing_read(
        "configured_weight",
        weight_block,
        gcloud_body=(
            "#!/usr/bin/env bash\n"
            'printf \'{}\\n\'\n'
            "exit 1\n"
        ),
    )
    _run_failing_read(
        "hourly_gate",
        hourly_block,
        gcloud_body=(
            "#!/usr/bin/env bash\n"
            'printf \'[{"httpRequest":{"status":200,"latency":"0.100s"},"jsonPayload":{"statusDetails":"response_sent_by_backend"}}]\\n\'\n'
            "exit 1\n"
        ),
    )
    _run_failing_read(
        "journal_gate",
        journal_block,
        gcloud_body=(
            "#!/usr/bin/env bash\n"
            'printf \'[]\\n\'\n'
            "exit 1\n"
        ),
    )
    _run_failing_read(
        "restart_journal_gate",
        restart_block,
        gcloud_body=(
            "#!/usr/bin/env bash\n"
            'printf \'[]\\n\'\n'
            "exit 1\n"
        ),
    )
    _run_failing_read(
        "compare_journal_gate",
        compare_block,
        gcloud_body=(
            "#!/usr/bin/env bash\n"
            'printf \'[]\\n\'\n'
            "exit 1\n"
        ),
    )
    _run_failing_read(
        "wires_log",
        wires_block,
        gcloud_body=(
            "#!/usr/bin/env bash\n"
            'printf \'fastpath edge settles: arrived=10 wires={"async_v1":10}\\n\'\n'
            "exit 1\n"
        ),
    )
    _run_failing_read(
        "pending_snapshot",
        pending_snap_block,
        gcloud_body='#!/usr/bin/env bash\nprintf \'{"metadata":{"rowType":{"fields":[{"name":"workspace_id"},{"name":"lease_id"},{"name":"commit_version"}]}},"rows":[["ws-made-up","lease-1","1"]]}\\n\'\nexit 1\n',
    )
    assert not (tmp_path / "fail_pending_snapshot" / "pending_packs.json").exists()
    _run_failing_read(
        "pending_wait",
        pending_wait_block,
        prep={"pending_packs.json": json.dumps([["ws-made-up", "lease-1", 1]])},
        gcloud_body='#!/usr/bin/env bash\nprintf \'{"metadata":{"rowType":{"fields":[{"name":"workspace_id"},{"name":"lease_id"},{"name":"commit_version"},{"name":"work_done_at"}]}},"rows":[["ws-made-up","lease-1","1","2026-12-24T00:00:05Z"]]}\\n\'\nexit 1\n',
    )
    _run_failing_read(
        "reconcile",
        reconcile_block,
        gcloud_body='#!/usr/bin/env bash\nprintf \'{}\\n\'\nexit 1\n',
    )
    _run_failing_read(
        "rollback_describe",
        rollback_block,
        gcloud_body=(
            "#!/usr/bin/env bash\n"
            'if [ "$1" = "run" ]; then echo "100% trusted-router-02000-new"; exit 1; fi\n'
            'echo "stub-token"; exit 0\n'
        ),
        curl_body='#!/usr/bin/env bash\necho \'{"timeSeries":[]}\'\nexit 0\n',
    )
    _run_failing_read(
        "rollback_token",
        rollback_block,
        gcloud_body=(
            "#!/usr/bin/env bash\n"
            'if [ "$1" = "run" ]; then echo "100% trusted-router-02000-new"; exit 0; fi\n'
            'echo "stub-token"; exit 1\n'
        ),
        curl_body='#!/usr/bin/env bash\necho \'{"timeSeries":[]}\'\nexit 0\n',
    )
    _run_failing_read(
        "rollback_monitoring_page2",
        rollback_block,
        gcloud_body=(
            "#!/usr/bin/env bash\n"
            'if [ "$1" = "run" ]; then echo "100% trusted-router-02000-new"; exit 0; fi\n'
            'echo "stub-token"; exit 0\n'
        ),
        curl_body=(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "args = ' '.join(sys.argv[1:])\n"
            "if 'pageToken=tok-2' in args:\n"
            "    print(json.dumps({'timeSeries': []}))\n"
            "    sys.exit(1)\n"
            "print(json.dumps({'timeSeries': [], 'nextPageToken': 'tok-2'}))\n"
        ),
    )
    _run_failing_read(
        "ceiling_token",
        ceiling_block,
        gcloud_body='#!/usr/bin/env bash\necho "stub-token"\nexit 1\n',
        curl_body='#!/usr/bin/env bash\necho \'{"timeSeries":[]}\'\nexit 0\n',
    )
    _run_failing_read(
        "ceiling_monitoring_page2",
        ceiling_block,
        gcloud_body='#!/usr/bin/env bash\necho "stub-token"\nexit 0\n',
        curl_body=(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "args = ' '.join(sys.argv[1:])\n"
            "if 'pageToken=tok-2' in args:\n"
            "    print(json.dumps({'timeSeries': [{'points': [{'value': {'int64Value': '100'}}]}]}))\n"
            "    sys.exit(1)\n"
            "print(json.dumps({'timeSeries': [{'points': [{'value': {'int64Value': '100'}}]}], 'nextPageToken': 'tok-2'}))\n"
        ),
    )

    # R6 / Finding 16: rollback references only existing sections, documents
    # revision instance counting, names existing route tests, writes
    # $HOME/.tr-settle-weight/way_back.txt, removes ramp.txt and handoff.txt,
    # and unsets RAMP once weight 0 is confirmed.
    assert '--ramp "$(cat "$HOME/.tr-settle-weight/ramp.txt")"' in flat_step5
    assert '--way-back "$HOME/.tr-settle-weight/way_back.txt"' in flat_step5
    assert "evidence from before a way back must not count toward a later ramp" in flat_step5
    assert "before this record existed" in flat_step5
    assert not re.search(r"\bPOOL_END\b", step5)
    for removed_override in (
        "WAY_BACK_OUT",
        "RAMP_OUT",
        "HANDOFF_OUT",
        "LAST_HOUR_END_OUT",
        "LAST_POOL_END_OUT",
        "RESTART_JOURNAL_OUT",
        "CONFIGURED_WEIGHT_OUT",
    ):
        assert removed_override not in step5 and removed_override not in step6, removed_override
    assert "S - 5 minutes < T < S" in flat_step5
    assert "starts on nodes not in `--nodes` are ignored" not in flat_step5
    ramp_block = next(
        b for b in step5_blocks if "$HOME/.tr-settle-weight/ramp.txt" in b and "--scope pool" not in b
    )
    pool_blocks = [b for b in step5_blocks if "settle_weight_gate.py" in b and "--scope pool" in b]
    hour_blocks = [b for b in step5_blocks if "settle_weight_gate.py" in b and "--scope hour" in b]
    assert len(pool_blocks) == 2 and len(hour_blocks) == 1
    for blk in [*pool_blocks, *hour_blocks]:
        assert '--way-back "$HOME/.tr-settle-weight/way_back.txt"' in blk, blk
        assert "--journal-start" not in blk, blk
    for blk in pool_blocks:
        assert '--ramp "$(cat "$HOME/.tr-settle-weight/ramp.txt")"' in blk, blk
    non_closing_pool = next(b for b in pool_blocks if "--closing" not in b)
    assert "$HOME/.tr-settle-weight/last_hour_end.txt" in non_closing_pool
    assert not re.search(r"\bPOOL_END\b", non_closing_pool)
    cleanup_block = next(
        b for b in step6_blocks
        if "$HOME/.tr-settle-weight/ramp.txt" in b and "$HOME/.tr-settle-weight/handoff.txt" in b
    )
    assert "$HOME/.tr-settle-weight/way_back.txt" in cleanup_block and "unset RAMP" in cleanup_block
    assert "$HOME/.tr-settle-weight/configured_weight.txt" in cleanup_block
    assert "$HOME/.tr-settle-weight/last_hour_end.txt" in cleanup_block
    assert "$HOME/.tr-settle-weight/last_pool_end.txt" in cleanup_block
    ramp_home = tmp_path / "ramp_lifecycle_home"
    ramp_home.mkdir()
    ramp_state = ramp_home / ".tr-settle-weight"
    ramp_dir = tmp_path / "ramp_lifecycle_cwd1"
    ramp_dir.mkdir()
    ramp_dir2 = tmp_path / "ramp_lifecycle_cwd2"
    ramp_dir2.mkdir()
    ramp_env = {**os.environ, "HOME": str(ramp_home)}
    res_ramp_write = subprocess.run(  # noqa: S603
        [bash, "-c", ramp_block],
        cwd=ramp_dir,
        env={**ramp_env, "RAMP": "2026-12-22T09:20:00Z,2026-12-22T09:20:30Z"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_ramp_write.returncode == 0, res_ramp_write.stdout + res_ramp_write.stderr
    assert (ramp_state / "ramp.txt").read_text(encoding="utf-8").strip() == "2026-12-22T09:20:00Z,2026-12-22T09:20:30Z"
    (ramp_state / "handoff.txt").write_text("5,2026-12-22T10:20:00Z,2026-12-22T10:20:30Z\n", encoding="utf-8")
    (ramp_state / "configured_weight.txt").write_text("50\n", encoding="utf-8")
    (ramp_state / "last_hour_end.txt").write_text("2026-12-22T11:00:00Z\n", encoding="utf-8")
    (ramp_state / "last_pool_end.txt").write_text("2026-12-22T10:25:30Z\n", encoding="utf-8")
    res_ramp_cleanup = subprocess.run(  # noqa: S603
        [bash, "-c", 'export RAMP="2026-12-22T09:20:00Z,2026-12-22T09:20:30Z"\n' + cleanup_block + '\nprintf "%s\\n" "${RAMP-UNSET}"\n'],
        cwd=ramp_dir2,
        env=ramp_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_ramp_cleanup.returncode == 0, res_ramp_cleanup.stdout + res_ramp_cleanup.stderr
    assert res_ramp_cleanup.stdout.strip() == "UNSET"
    assert not (ramp_state / "ramp.txt").exists()
    assert not (ramp_state / "handoff.txt").exists()
    assert not (ramp_state / "configured_weight.txt").exists()
    assert not (ramp_state / "last_hour_end.txt").exists()
    assert not (ramp_state / "last_pool_end.txt").exists()
    wb_ts = (ramp_state / "way_back.txt").read_text(encoding="utf-8").strip()
    assert re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", wb_ts), wb_ts
    res_stale_write = subprocess.run(  # noqa: S603
        [bash, "-c", ramp_block],
        cwd=ramp_dir,
        env={**ramp_env, "RAMP": f"{wb_ts},2099-01-01T00:00:00Z"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_stale_write.returncode != 0 and not (ramp_state / "ramp.txt").exists()
    wb_next_s = (
        dt.datetime.fromisoformat(wb_ts.replace("Z", "+00:00")) + dt.timedelta(seconds=1)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    res_fresh_write = subprocess.run(  # noqa: S603
        [bash, "-c", ramp_block],
        cwd=ramp_dir,
        env={**ramp_env, "RAMP": f"{wb_next_s},2099-01-01T00:00:00Z"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_fresh_write.returncode == 0, res_fresh_write.stdout + res_fresh_write.stderr
    assert (ramp_state / "ramp.txt").read_text(encoding="utf-8").strip() == f"{wb_next_s},2099-01-01T00:00:00Z"

    assert "Marking settles" not in step6
    assert "Stopping, and going back" not in step6
    headings = {m.group(1).strip() for m in re.finditer(r"^#{2,4}\s+(.+)$", full_doc, flags=re.M)}
    for ref in (
        "Pinning a release",
        "Backfilling `lease_id` and running the lease census",
        "1. The old-writer wait",
    ):
        assert ref in step6 and ref in headings, ref
    assert "Taking a pinned release" in flat_step5 and "Taking a pinned release" in headings
    assert "run.googleapis.com/container/instance_count" in step6
    assert "nextPageToken" in step6
    assert "(set -o pipefail;" in step6
    repo_root = RUNBOOK.parents[2]
    for rel_path, fn_name in (
        ("tests/test_control_lb_deadlines.py", "test_settle_route_has_an_explicit_deadline_and_keeps_existing_rule_indices"),
        ("tests/test_control_lb_deadlines.py", "test_settle_weight_accepts_every_runbook_step_and_rejects_other_weights"),
        ("tests/test_billing_settle_503.py", "test_gate_default_grace_covers_settle_route_timeout_plus_ingestion_grace"),
        ("tests/test_control_lb_url_map_parity.py", "test_terminal_rule_parity_paths_backends_and_plain_service"),
        ("tests/test_deploy_watchdog.py", "test_terminal_route_is_read_from_terraform_and_matches_the_url_map_and_probes"),
        ("tests/test_deploy_watchdog.py", "test_terraform_split_settle_route_is_conclusive_at_any_weight"),
        ("tests/test_deploy_watchdog.py", "test_terraform_unreadable_split_keeps_versioned_usable_and_marks_unversioned_unreadable"),
        ("tests/test_deploy_watchdog.py", "test_weight_replacement_works_from_any_configured_step"),
    ):
        assert rel_path in step6 and fn_name in step6
        assert f"def {fn_name}(" in (repo_root / rel_path).read_text(encoding="utf-8")


HEARTBEAT_NODES_LINES = """(set -o pipefail; gcloud logging read 'logName="projects/quill-cloud-proxy/logs/fastpath_journal"
  AND ((labels."unit"="fastpath.service"
    AND (jsonPayload.MESSAGE:"metric=edge_heartbeats" OR jsonPayload.MESSAGE:"fastpath.heartbeat_differs" OR jsonPayload.MESSAGE:"fastpath edge heartbeat pass total: "))
    OR (jsonPayload.SYSLOG_IDENTIFIER="systemd" AND jsonPayload.UNIT="fastpath.service" AND jsonPayload.MESSAGE:"Started fastpath.service"))
  AND timestamp>="2026-12-22T23:50:00Z" AND timestamp<"2026-12-24T00:10:00Z"' \\
  --project=quill-cloud-proxy --limit=1000000 \\
  --format='value(labels."compute.googleapis.com/resource_name",timestamp,jsonPayload._SYSTEMD_INVOCATION_ID,jsonPayload.INVOCATION_ID,jsonPayload.MESSAGE)' > heartbeats.log) || exit 1
"""
HEARTBEAT_SERVED_LINES = """(set -o pipefail; gcloud compute instances list --project=quill-cloud-proxy --filter='name~"^tr-fastpath-[0-9]+$"' \\
  --format='value(networkInterfaces[0].networkIP,name)' > nodes.txt) || exit 1
(set -o pipefail; gcloud logging read 'resource.type="http_load_balancer"
  AND resource.labels.backend_service_name="tr-fastpath-edge-backend"
  AND httpRequest.requestUrl=~"^https?://[^/?#]+/internal/gateway/heartbeat([?].*)?$"
  AND httpRequest.serverIp:*
  AND timestamp>="2026-12-23T00:00:00Z" AND timestamp<"2026-12-24T00:00:00Z"' \\
  --project=quill-cloud-proxy --limit=1000000 --format='value(httpRequest.serverIp,timestamp)' > served_raw.txt) || exit 1
(set -o pipefail; awk -F'\\t' 'FILENAME == ARGV[1] { node[$1] = $2; known++; next }
    !($1 in node) { print "no node has " $1 ", which served at " $2 > "/dev/stderr"; bad = 1; next }
    { print node[$1], $2; seen++ }
    END { if (!known) { print "no node was read" > "/dev/stderr"; exit 1 } if (!seen) { print "no served entry was read" > "/dev/stderr"; exit 1 } exit bad }' nodes.txt served_raw.txt > served.txt) || exit 1
"""
HEARTBEAT_WHOLE_LINES = """test -s heartbeats.log && test "$(wc -l < heartbeats.log)" -lt 1000000 && test -s served.txt && test "$(wc -l < served.txt)" -lt 1000000 && echo whole
"""
HEARTBEAT_DAY_LINES = """python3 scripts/fastpath/comparison_day.py --of edge_heartbeat --start 2026-12-23T00:00:00Z \\
  --served served.txt --earlier 2000 --earlier 2400 heartbeats.log
"""


def test_the_runbooks_counted_day_of_heartbeats_is_held_whole() -> None:
    blocks = _heartbeat_counted_day_blocks()
    assert blocks == [
        HEARTBEAT_NODES_LINES,
        HEARTBEAT_SERVED_LINES,
        HEARTBEAT_WHOLE_LINES,
        HEARTBEAT_DAY_LINES,
    ]
    for name in (
        f"metric={comparison_day.METRIC['edge_heartbeat']}",
        comparison_day.DIFF_LINE["edge_heartbeat"],
        comparison_day.PASS_TOTAL_PREFIX["edge_heartbeat"],
        "Started fastpath.service",
    ):
        assert f'jsonPayload.MESSAGE:"{name}"' in HEARTBEAT_NODES_LINES
    assert 'jsonPayload.SYSLOG_IDENTIFIER="systemd"' in HEARTBEAT_NODES_LINES
    assert 'jsonPayload.UNIT="fastpath.service"' in HEARTBEAT_NODES_LINES
    assert "jsonPayload._SYSTEMD_INVOCATION_ID,jsonPayload.INVOCATION_ID" in HEARTBEAT_NODES_LINES
    assert "heartbeat_apart" not in HEARTBEAT_NODES_LINES
    assert re.search(r'^\s*name\s*= "tr-fastpath-edge-backend"$', EDGE_BACKEND.read_text(encoding="utf-8"), flags=re.M)
    start = dt.datetime(2026, 12, 23, tzinfo=dt.UTC)
    stamp = "%Y-%m-%dT%H:%M:%SZ"
    ten, day = dt.timedelta(minutes=10), dt.timedelta(hours=24)
    assert f'timestamp>="{(start - ten).strftime(stamp)}" AND timestamp<"{(start + day + ten).strftime(stamp)}"' in HEARTBEAT_NODES_LINES
    assert f'timestamp>="{start.strftime(stamp)}" AND timestamp<"{(start + day).strftime(stamp)}"' in HEARTBEAT_SERVED_LINES
    assert f"--start {start.strftime(stamp)} " in HEARTBEAT_DAY_LINES
    assert "--earlier " in HEARTBEAT_DAY_LINES
    assert HEARTBEAT_NODES_LINES.count("--limit=1000000") == HEARTBEAT_SERVED_LINES.count("--limit=1000000") == 1
    assert HEARTBEAT_WHOLE_LINES.count("-lt 1000000") == 2
    assert "test -s heartbeats.log" in HEARTBEAT_WHOLE_LINES
    assert "test -s served.txt" in HEARTBEAT_WHOLE_LINES


def test_the_runbooks_counted_day_of_heartbeats_is_one_the_tool_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    import shutil

    bash = shutil.which("bash") or "/bin/bash"
    start = comparison_day.milliseconds("2026-12-23T00:00:00Z")
    end = start + DAY

    def node_lines(node: str, process: str, pass_process: str, invocation: str) -> list[str]:
        said = [(start - MINUTE, 1, 0, 0), (start + MINUTE, 2, 1, 0)]
        said += [(at, 600, 15, 0) for at in range(start + 5 * MINUTE, end, 5 * MINUTE)]
        said.append((end + MINUTE, 601, 15, 1))
        started_ms = start - HOUR
        inv = _inv(invocation)
        pre_pass = _pass_totals_json(1, status={"200": 1})
        final_pass = _pass_totals_json(616, status={"200": 601, "409": 15})
        return [
            (
                f"{node}\t{_iso(start - MINUTE)}\t{inv}\t\tfastpath edge heartbeat pass total: "
                f"process={pass_process} started_ms={started_ms} last=0 at_ms={start - MINUTE} "
                f"totals={pre_pass}\n"
            ),
            *(
                f"{node}\t{_iso(at)}\t{inv}\t\tfastpath edge heartbeats total: metric=edge_heartbeats process={process} last={last} "
                f'at_ms={at} totals={{"arrived":{same + refused},"owner_refused":{refused},"same":{same}}} held_back={{}}\n'
                for at, same, refused, last in said
            ),
            (
                f"{node}\t{_iso(end + MINUTE)}\t{inv}\t\tfastpath edge heartbeat pass total: "
                f"process={pass_process} started_ms={started_ms} last=1 at_ms={end + MINUTE} "
                f"totals={final_pass}\n"
            ),
        ]

    nodes = tmp_path / "nodes.txt"
    nodes.write_text("node-addr-19\ttr-fastpath-19\nnode-addr-20\ttr-fastpath-20\n", encoding="utf-8")
    answer = "".join(
        f"node-addr-{node}\t{_iso(at)}\n" for node in (19, 20) for at in range(start + 2 * MINUTE, end - MINUTE, 7 * MINUTE)
    )
    words_awk = shlex.split(
        HEARTBEAT_SERVED_LINES[
            HEARTBEAT_SERVED_LINES.index("awk -F") : HEARTBEAT_SERVED_LINES.index("nodes.txt served_raw.txt")
        ]
    )
    # Empty served_raw.txt must fail awk rather than producing an empty served.txt.
    empty_awk = subprocess.run(  # noqa: S603
        [*words_awk, str(nodes), "-"],  # noqa: S607
        input="", capture_output=True, text=True, check=False,
    )
    assert empty_awk.returncode == 1 and "no served entry was read" in empty_awk.stderr

    made = subprocess.run(  # noqa: S603
        [*words_awk, str(nodes), "-"],  # noqa: S607
        input=answer, capture_output=True, text=True, check=False,
    )
    assert made.returncode == 0 and made.stderr == ""
    (tmp_path / "served.txt").write_text(made.stdout, encoding="utf-8")

    words = shlex.split(HEARTBEAT_DAY_LINES.replace("\\\n", " "))
    assert words[:2] == ["python3", "scripts/fastpath/comparison_day.py"]
    monkeypatch.chdir(tmp_path)

    both = (
        node_lines("tr-fastpath-19", HB_PROC_A, HB_PROC_C, "inv-node-19")
        + node_lines("tr-fastpath-20", HB_PROC_B, HB_PROC_D, "inv-node-20")
    )
    (tmp_path / "heartbeats.log").write_text("".join(both), encoding="utf-8")

    # Whole check prints whole when both files are non-empty and under limit,
    # and fails when either heartbeats.log or served.txt is empty.
    whole_ok = subprocess.run([bash, "-c", HEARTBEAT_WHOLE_LINES], cwd=tmp_path, capture_output=True, text=True, check=False)  # noqa: S603
    assert whole_ok.returncode == 0 and whole_ok.stdout.strip() == "whole"
    (tmp_path / "served.txt").write_text("", encoding="utf-8")
    whole_empty_served = subprocess.run([bash, "-c", HEARTBEAT_WHOLE_LINES], cwd=tmp_path, capture_output=True, text=True, check=False)  # noqa: S603
    assert whole_empty_served.returncode != 0 and whole_empty_served.stdout.strip() == ""
    (tmp_path / "served.txt").write_text(made.stdout, encoding="utf-8")
    (tmp_path / "heartbeats.log").write_text("", encoding="utf-8")
    whole_empty_log = subprocess.run([bash, "-c", HEARTBEAT_WHOLE_LINES], cwd=tmp_path, capture_output=True, text=True, check=False)  # noqa: S603
    assert whole_empty_log.returncode != 0 and whole_empty_log.stdout.strip() == ""
    (tmp_path / "heartbeats.log").write_text("".join(both), encoding="utf-8")

    assert comparison_day.main(words[2:]) == 0
    found = json.loads(capsys.readouterr().out)
    assert found["of"] == "edge_heartbeat" and found["counts"] and found["whole"]
    assert found["least"] == 1100 and found["ends"] == {"owner_refused": 30, "same": 1200}

    # A node that served within the day and whose lines are missing fails the day.
    (tmp_path / "heartbeats.log").write_text("".join(node_lines("tr-fastpath-19", HB_PROC_A, HB_PROC_C, "inv-node-19")), encoding="utf-8")
    assert comparison_day.main(words[2:]) == 1
    missing = json.loads(capsys.readouterr().out)
    assert not missing["whole"] and not missing["counts"]

    # A difference line within the day fails the day.
    diff_line = (
        f"tr-fastpath-19\t{_iso(start + 10 * MINUTE)}\t{_inv('inv-node-19')}\t\tfastpath.heartbeat_differs "
        "authorization_id=gwa-1 seq=2 what=accept_vs_refuse edge_status=200 edge_reason=accepted "
        "python_status=409 python_reason=already_terminal trace=-\n"
    )
    (tmp_path / "heartbeats.log").write_text("".join([*both, diff_line]), encoding="utf-8")
    assert comparison_day.main(words[2:]) == 1
    differed = json.loads(capsys.readouterr().out)
    assert not differed["counts"] and differed["wrong"] == {"differs": 1}


def test_runbook_heartbeat_route_ramp_gates_pipefail_and_rollback(tmp_path: Path) -> None:
    import os
    import shutil
    import textwrap

    bash = shutil.which("bash") or "/bin/bash"
    section = _heartbeat_weight_section()
    assert "FROM tr_lease_quarantine" not in section

    # Order: 1 Go already on every node, 2 TR_FASTPATH_EDGE_HEARTBEATS needing
    # step 12's TR_FASTPATH_MARKED_HEARTBEATS, 3 node stop, 4 watchdog/URL map/
    # alerts/logging and zero-weight route, 5 steps of weight, 6 way back.
    for heading in (
        "### 1. Go on every node",
        "### 2. The router's policy fields",
        "### 3. Every node stops after its requests",
        "### 4. The watchdog, the URL map script, alerts, and the zero-weight route",
        "### 5. Steps of the weight",
        "### 6. The way back",
    ):
        assert heading in section, heading

    step2 = section[section.index("### 2.") : section.index("### 3.")]
    flat_step2 = " ".join(step2.split())
    assert "TR_FASTPATH_EDGE_HEARTBEATS=true" in step2
    assert "TR_FASTPATH_MARKED_HEARTBEATS=true" in step2
    assert "X-TR-Heartbeat-Refusal-By" in step2
    assert "step 12's second (all-workspaces) day" in flat_step2
    assert "a single-workspace or 10% pilot does not satisfy step 13's gate" in flat_step2

    step3 = section[section.index("### 3.") : section.index("### 4.")]
    assert "Stopping" in step3 and "25 s" in step3 and "TimeoutStopSec" in step3 and "60 s" in step3

    step4 = section[section.index("### 4.") : section.index("### 5.")]
    step4_blocks = re.findall(r"```bash\n(.*?)```", step4, flags=re.S)
    post_apply = step4_blocks[-1]
    assert 'resource.labels.backend_service_name="tr-fastpath-edge-backend"' in post_apply
    assert 'resource.labels.backend_service_name="trusted-router-control-terminal-c1-backend"' in post_apply
    assert "/internal/gateway/heartbeat([?].*)?$" in post_apply

    step5 = section[section.index("### 5.") : section.index("### 6.")]
    step6 = section[section.index("### 6.") :]
    flat_step5 = " ".join(step5.split())
    assert "0 -> 1 -> 5 -> 50 -> 100" in flat_step5
    assert "At or above 6,000, the ramp stops" in flat_step5
    assert "applied by hand" in flat_step5
    assert "Hold weight `0` for an hour" in flat_step5
    assert "10 at `1`, 100 at `5`, and 1,000 at each of `50` and `100`" in flat_step5
    assert "fastpath edge heartbeats total:" in flat_step5
    assert "fastpath.heartbeat_differs" in flat_step5
    assert "owner_refused" in flat_step5
    assert "not from the windows' individual medians" in flat_step5
    assert "nonzero exit" in flat_step5 and "failed read" in flat_step5

    # Hold the amended settle safeguards explicitly for the heartbeat ramp.
    assert "The count is a sum over the nodes' processes (`process=` in their" in flat_step5
    assert (
        "its `arrived` in its last such line before the end of the last hour read (the line's `at_ms` less "
        "than the hour's end, which the request logs also leave out) less its `arrived` in its first such line "
        "at or after the step was applied"
    ) in flat_step5
    assert "A totals object with no `arrived` counts zero" in flat_step5
    assert (
        "Read the gates of each hour of the step once that hour has ended, the hours counted from the apply, "
        "whatever the count is by then"
    ) in flat_step5
    assert "and no sooner than 44 s after its end" in flat_step5
    assert "only once it has held for an hour, its count is met, and its gates hold" in flat_step5
    assert "latency gate is not read at weight `0`" in flat_step5
    assert "read from the first positive weight (`1`, `5`, `50`, `100`)" in flat_step5
    assert "At `1` and `5` the edge's log keeps few quick heartbeats" in flat_step5
    assert "pool each backend's entries of all of the step's hours, each backend apart" in flat_step5
    assert "with `WINDOWS` set to the step's hours, one window an hour" in flat_step5
    assert "The pool of every hour held at `50`, which `100` compares with, is read the same way." in flat_step5
    assert "compare with the pool of every hour held at `50`" in flat_step5
    assert "Neither gate passes on an empty pool" in flat_step5
    assert "the step holds and the two are read again with its next hour added" in flat_step5
    assert (
        "once 1,000 heartbeats (`arrived`, as above) have gone through the edge since the step was applied"
    ) in flat_step5
    assert "At `50` and `100` both gates are read each hour." in flat_step5
    assert (
        "no process's `differs`, `passed.no_rules`, `gap.*`, `failed.*`, `answered`, or `asked.*` in its "
        "`fastpath edge heartbeats total:` lines grew from its last line before the apply (zero for a process "
        "with no line before it) to its first line at least two minutes after the hour's end"
    ) in flat_step5
    assert "or to its `last=1` line if it stopped before then" in flat_step5
    assert (
        "A process that stopped within the step without a `last=1` line, or for anything but a roll or "
        "replacement made by hand, leaves differences that cannot be read: once why it stopped is known, the "
        "step starts again, read as if it had been applied at the start of the next hour, its hours, count and "
        "baselines included."
    ) in flat_step5

    # Hard gate requires owner-retry evidence (billing.heartbeat_owner_retry) and
    # does not excuse unmarked front-door timeout 503s from the LB log alone.
    assert "Never excuse a backend-sent heartbeat 503 from the load balancer log alone" in flat_step5
    assert "front-door timeout" in flat_step5
    assert "INFO trusted_router.routes.internal.gateway billing.heartbeat_owner_retry" in flat_step5
    assert "scripts/deploy/billing_5xx_lease_headroom.py" in flat_step5
    assert "[start, start + latency]" in flat_step5

    # Advance to step 14 holds every section 8 and 8.1 condition (not just CLI exit 0).
    assert "for each earlier day the comparison ran, counted or not" in flat_step5
    assert "earlier counted day" not in flat_step5
    assert "step 12's all-workspaces traffic" in flat_step5
    assert "A busy single-workspace or 10% pilot day does not satisfy step 13's gate" in flat_step5
    assert "synthetic match corpus" in flat_step5
    assert "heartbeat_verdicts" in flat_step5
    assert "calendar checks" in flat_step5
    assert "off-production fault suite" in flat_step5
    assert "restarts both the synthetic match and the 24-hour day" in flat_step5
    assert "restarts both the synthetic match and the day" in flat_step5
    assert "Nothing in section 4.6 that pages fired during the day" in flat_step5
    assert "99% of marked settles written within 30 s" in flat_step5
    assert "Roll out step 14 over two counted days" in flat_step5
    assert "keeping probe, monitor, and excluded workspaces off all policy lists" in flat_step5

    step5_blocks = [textwrap.dedent(b) for b in re.findall(r"```bash\n(.*?)```", step5, flags=re.S)]
    step6_blocks = [textwrap.dedent(b) for b in re.findall(r"```bash\n(.*?)```", step6, flags=re.S)]
    for block in [*step5_blocks, *step6_blocks]:
        shell_part = block.split("<<'PY'", 1)[0]
        assert not re.search(r"\$\(\s*(?:gcloud|curl)\b", shell_part), block
        if re.search(r"(^|\s)\|\s*[a-zA-Z]", shell_part):
            assert "(set -o pipefail;" in shell_part, block

    hourly_block = next(b for b in step5_blocks if "--limit=100000" in b and "window-*.json" not in b)
    split_block = next(b for b in step5_blocks if "window-*.json" in b)
    ceiling_block = next(b for b in step5_blocks if "backend_request_count" in b)
    rollback_block = next(b for b in step6_blocks if "instance_count" in b)
    assert "httpRequest.requestUrl=~\"^https?://[^/?#]+/internal/gateway/heartbeat([?].*)?$\"" in hourly_block

    # Execute hourly block (clean, truncated fail-closed, invalid JSON shapes,
    # 502/429 failure and throttle counts, and sampling predicate checks:
    # a 50 ms client disconnect with absent status must NOT be classified as a quick success).
    jq_dir = tmp_path / "hb_hourly"
    jq_dir.mkdir()
    jq_bin = jq_dir / "bin"
    jq_bin.mkdir()
    (jq_bin / "gcloud").write_text(
        "#!/usr/bin/env bash\n"
        'printf \'[{"httpRequest":{"status":200,"latency":"0.050s"},"jsonPayload":{"statusDetails":"response_sent_by_backend"}}]\\n\'\n',
        encoding="utf-8",
    )
    (jq_bin / "gcloud").chmod(0o755)
    ok_hour = subprocess.run(  # noqa: S603
        [bash, "-c", hourly_block],
        cwd=jq_dir, env={**os.environ, "PATH": f"{jq_bin}:{os.environ['PATH']}"},
        capture_output=True, text=True, check=False,
    )
    assert ok_hour.returncode == 0, ok_hour.stderr
    ok_hour_json = json.loads(ok_hour.stdout)
    assert ok_hour_json["quick_median_ms"] == 50 and ok_hour_json["all"] == 10
    assert ok_hour_json["failed"] == [] and ok_hour_json["throttled"] == 0
    trunc_hour = subprocess.run(  # noqa: S603
        [bash, "-c", hourly_block.replace(">= 100000", ">= 1")],
        cwd=jq_dir, env={**os.environ, "PATH": f"{jq_bin}:{os.environ['PATH']}"},
        capture_output=True, text=True, check=False,
    )
    assert trunc_hour.returncode != 0

    # Single-hour jq validates a single JSON array: {}, empty output, or two
    # arrays fail closed instead of producing zero failures and truncated: false.
    for bad_label, bad_payload in (
        ("object", "{}\n"),
        ("empty", ""),
        ("two_arrays", "[]\n[]\n"),
    ):
        (jq_bin / "gcloud").write_text(
            "#!/usr/bin/env python3\n"
            f"import sys\nsys.stdout.write({bad_payload!r})\n",
            encoding="utf-8",
        )
        bad_hour = subprocess.run(  # noqa: S603
            [bash, "-c", hourly_block],
            cwd=jq_dir, env={**os.environ, "PATH": f"{jq_bin}:{os.environ['PATH']}"},
            capture_output=True, text=True, check=False,
        )
        assert bad_hour.returncode != 0, (bad_label, bad_hour.stdout, bad_hour.stderr)
        assert bad_hour.stdout.strip() == "", (bad_label, bad_hour.stdout)

    # Single-hour block reports 502 in failed and 429 in throttled alongside quick successes.
    hourly_err_entries = [
        {"httpRequest": {"status": 200, "latency": "0.050s"}, "jsonPayload": {"statusDetails": "response_sent_by_backend"}},
        {"httpRequest": {"status": 502, "latency": "0.020s"}, "jsonPayload": {"statusDetails": "response_sent_by_backend"}},
        {"httpRequest": {"status": 429, "latency": "0.010s"}, "jsonPayload": {"statusDetails": "denied_by_security_policy"}},
    ]
    (jq_bin / "gcloud").write_text(
        "#!/usr/bin/env python3\n"
        f"import json\nprint(json.dumps({hourly_err_entries!r}))\n",
        encoding="utf-8",
    )
    err_hour = subprocess.run(  # noqa: S603
        [bash, "-c", hourly_block],
        cwd=jq_dir, env={**os.environ, "PATH": f"{jq_bin}:{os.environ['PATH']}"},
        capture_output=True, text=True, check=False,
    )
    assert err_hour.returncode == 0, err_hour.stderr
    err_hour_json = json.loads(err_hour.stdout)
    assert err_hour_json["rows"] == 3
    assert err_hour_json["failed"] == [{"status": 502, "details": "response_sent_by_backend", "n": 1}]
    assert err_hour_json["throttled"] == 1
    assert err_hour_json["all"] == 12
    assert err_hour_json["quick_median_ms"] == 50

    # Non-sampled entries (absent-status disconnect, partial disconnect, WARNING severity,
    # previewSecurityPolicy) must each add 1 (not 10) to all and leave quick_median_ms null.
    non_sampled_entries = [
        {"httpRequest": {"latency": "0.050s"}, "jsonPayload": {"statusDetails": "client_disconnected_before_any_response"}},
        {"httpRequest": {"status": 200, "latency": "0.080s"}, "jsonPayload": {"statusDetails": "client_disconnected_after_partial_response"}},
        {"severity": "WARNING", "httpRequest": {"status": 200, "latency": "0.040s"}, "jsonPayload": {"statusDetails": "response_sent_by_backend"}},
        {"httpRequest": {"status": 200, "latency": "0.030s"}, "jsonPayload": {"statusDetails": "response_sent_by_backend", "previewSecurityPolicy": {"name": "p"}}},
    ]
    (jq_bin / "gcloud").write_text(
        "#!/usr/bin/env python3\n"
        f"import json\nprint(json.dumps({non_sampled_entries!r}))\n",
        encoding="utf-8",
    )
    disc_hour = subprocess.run(  # noqa: S603
        [bash, "-c", hourly_block],
        cwd=jq_dir, env={**os.environ, "PATH": f"{jq_bin}:{os.environ['PATH']}"},
        capture_output=True, text=True, check=False,
    )
    assert disc_hour.returncode == 0, disc_hour.stderr
    disc_hour_json = json.loads(disc_hour.stdout)
    assert disc_hour_json["rows"] == 4
    assert disc_hour_json["all"] == 4
    assert disc_hour_json["quick_median_ms"] is None
    assert disc_hour_json["failed"] == [] and disc_hour_json["throttled"] == 0

    # Execute split-window recombination block on /internal/gateway/heartbeat,
    # including a 502, a 429, and an absent-status 50 ms disconnect that must
    # NOT enter quick successes.
    split_dir = tmp_path / "hb_split"
    split_dir.mkdir()
    split_bin = split_dir / "bin"
    split_bin.mkdir()
    (split_bin / "gcloud").write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "query = sys.argv[3]\n"
        "assert 'httpRequest.requestUrl=~\"^https?://[^/?#]+/internal/gateway/heartbeat([?].*)?$\"' in query, query\n"
        "if '10:00:00Z' in query:\n"
        "    print(json.dumps([\n"
        "        {'httpRequest': {'status': 200, 'latency': '0.010s'}, 'jsonPayload': {'statusDetails': 'response_sent_by_backend'}},\n"
        "        {'httpRequest': {'status': 200, 'latency': '0.020s'}, 'jsonPayload': {'statusDetails': 'response_sent_by_backend'}},\n"
        "        {'httpRequest': {'status': 200, 'latency': '0.030s'}, 'jsonPayload': {'statusDetails': 'response_sent_by_backend'}},\n"
        "        {'httpRequest': {'status': 502, 'latency': '0.015s'}, 'jsonPayload': {'statusDetails': 'response_sent_by_backend'}},\n"
        "    ]))\n"
        "else:\n"
        "    print(json.dumps([\n"
        "        {'httpRequest': {'status': 200, 'latency': '0.500s'}, 'jsonPayload': {'statusDetails': 'response_sent_by_backend'}},\n"
        "        {'httpRequest': {'status': 200, 'latency': '1.200s'}, 'jsonPayload': {'statusDetails': 'response_sent_by_backend'}},\n"
        "        {'httpRequest': {'status': 429, 'latency': '0.012s'}, 'jsonPayload': {'statusDetails': 'denied_by_security_policy'}},\n"
        "        {'httpRequest': {'latency': '0.050s'}, 'jsonPayload': {'statusDetails': 'client_disconnected_before_any_response'}},\n"
        "    ]))\n",
        encoding="utf-8",
    )
    (split_bin / "gcloud").chmod(0o755)
    split_ok = subprocess.run(  # noqa: S603
        [bash, "-c", split_block],
        cwd=split_dir,
        env={
            **os.environ,
            "PATH": f"{split_bin}:{os.environ['PATH']}",
            "BACKEND": "tr-fastpath-edge-backend",
            "WINDOWS": "2026-12-22T10:00:00Z,2026-12-22T10:30:00Z 2026-12-22T10:30:00Z,2026-12-22T11:00:00Z",
        },
        capture_output=True, text=True, check=False,
    )
    assert split_ok.returncode == 0, split_ok.stdout + split_ok.stderr
    split_out = json.loads(split_ok.stdout)
    assert split_out["rows"] == 8 and split_out["quick_median_ms"] == 30 and split_out["slow"] == 1
    assert split_out["failed"] == [{"status": 502, "details": "response_sent_by_backend", "n": 1}]
    assert split_out["throttled"] == 1
    assert split_out["all"] == 44

    # Split-window block with only an absent-status disconnect leaves quick_median_ms null.
    (split_bin / "gcloud").write_text(
        "#!/usr/bin/env python3\n"
        "import json\n"
        "print(json.dumps([{'httpRequest': {'latency': '0.050s'}, 'jsonPayload': {'statusDetails': 'client_disconnected_before_any_response'}}]))\n",
        encoding="utf-8",
    )
    split_disc = subprocess.run(  # noqa: S603
        [bash, "-c", split_block],
        cwd=split_dir,
        env={
            **os.environ,
            "PATH": f"{split_bin}:{os.environ['PATH']}",
            "BACKEND": "tr-fastpath-edge-backend",
            "WINDOWS": "2026-12-22T10:00:00Z,2026-12-22T10:30:00Z",
        },
        capture_output=True, text=True, check=False,
    )
    assert split_disc.returncode == 0, split_disc.stdout + split_disc.stderr
    split_disc_out = json.loads(split_disc.stdout)
    assert split_disc_out["rows"] == 1 and split_disc_out["all"] == 1 and split_disc_out["quick_median_ms"] is None
    assert split_disc_out["failed"] == [] and split_disc_out["throttled"] == 0

    # Execute paginated ceiling Monitoring block (token in private mktemp -d).
    # Production returns all 1,440 aligned one-minute points of the requested
    # 24-hour window in one series. Put the maximum (4,500) on page 2 so
    # removing pagination fails, and verify page 1 > page 2 so overwriting
    # page 1 fails.
    mon_dir = tmp_path / "hb_mon"
    mon_dir.mkdir()
    mon_bin = tmp_path / "hb_mon_bin"
    mon_bin.mkdir()
    (mon_bin / "gcloud").write_text(
        "#!/usr/bin/env bash\n"
        'if [ "$1" = "auth" ]; then echo "stub-token"; exit 0; fi\n'
        "exit 1\n",
        encoding="utf-8",
    )
    (mon_bin / "gcloud").chmod(0o755)
    (mon_bin / "curl").write_text(
        "#!/usr/bin/env python3\n"
        "import datetime as dt, json, os, sys\n"
        "args = sys.argv[1:]\n"
        "start_str = next(a.split('=', 1)[1] for a in args if a.startswith('interval.startTime='))\n"
        "end_str = next(a.split('=', 1)[1] for a in args if a.startswith('interval.endTime='))\n"
        "end_dt = dt.datetime.strptime(end_str, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=dt.UTC)\n"
        "start_dt = dt.datetime.strptime(start_str, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=dt.UTC)\n"
        "assert end_dt - start_dt == dt.timedelta(hours=24), (start_str, end_str)\n"
        "is_p2 = any(a == 'pageToken=p2' for a in args)\n"
        "mode = os.environ.get('CEIL_MODE', 'ok_two_pages')\n"
        "p1_val = os.environ.get('CEIL_P1', '1200')\n"
        "p2_val = os.environ.get('CEIL_P2', '4500')\n"
        "def pt(k, val, width_sec=60):\n"
        "    t_end = end_dt - dt.timedelta(minutes=k)\n"
        "    t_start = t_end - dt.timedelta(seconds=width_sec)\n"
        "    return {'interval': {'startTime': t_start.strftime('%Y-%m-%dT%H:%M:%SZ'), 'endTime': t_end.strftime('%Y-%m-%dT%H:%M:%SZ')}, 'value': {'int64Value': str(val)}}\n"
        "def series(points, extra=None):\n"
        "    entry = {'metric': {'type': 'loadbalancing.googleapis.com/https/backend_request_count'}, 'resource': {'type': 'https_lb_rule', 'labels': {'project_id': 'quill-cloud-proxy'}}, 'metricKind': 'DELTA', 'valueType': 'INT64', 'points': points}\n"
        "    if extra:\n"
        "        entry.update(extra)\n"
        "    return entry\n"
        "if mode == 'ok_two_pages':\n"
        "    if not is_p2:\n"
        "        pts = [pt(0, p1_val)] + [pt(k, 100) for k in range(1, 1000)]\n"
        "        print(json.dumps({'timeSeries': [series(pts)], 'nextPageToken': 'p2'}))\n"
        "    else:\n"
        "        pts = [pt(1000, p2_val)] + [pt(k, 100) for k in range(1001, 1440)]\n"
        "        print(json.dumps({'timeSeries': [series(pts)]}))\n"
        "elif mode == 'finding_empty_p2':\n"
        "    if not is_p2:\n"
        "        print(json.dumps({'timeSeries': [series([pt(0, 4500)])], 'nextPageToken': 'p2'}))\n"
        "    else:\n"
        "        print('{}')\n"
        "elif mode == 'full_p1_empty_p2':\n"
        "    if not is_p2:\n"
        "        pts = [pt(0, 4500)] + [pt(k, 100) for k in range(1, 1440)]\n"
        "        print(json.dumps({'timeSeries': [series(pts)], 'nextPageToken': 'p2'}))\n"
        "    else:\n"
        "        print('{}')\n"
        "elif mode == 'full_p1_empty_list_p2':\n"
        "    if not is_p2:\n"
        "        pts = [pt(0, 4500)] + [pt(k, 100) for k in range(1, 1440)]\n"
        "        print(json.dumps({'timeSeries': [series(pts)], 'nextPageToken': 'p2'}))\n"
        "    else:\n"
        "        print(json.dumps({'timeSeries': []}))\n"
        "elif mode == 'missing_one_minute':\n"
        "    pts = [pt(0, 4500)] + [pt(k, 100) for k in range(1, 1439)]\n"
        "    print(json.dumps({'timeSeries': [series(pts)]}))\n"
        "elif mode == 'duplicate_minute':\n"
        "    pts = [pt(0, 4500), pt(0, 4500)] + [pt(k, 100) for k in range(1, 1440)]\n"
        "    print(json.dumps({'timeSeries': [series(pts)]}))\n"
        "elif mode == 'dup_replaces_missing':\n"
        "    pts = [pt(0, 4500), pt(0, 100)] + [pt(k, 100) for k in range(1, 1439)]\n"
        "    print(json.dumps({'timeSeries': [series(pts)]}))\n"
        "elif mode == 'out_of_window_minute':\n"
        "    pts = [pt(0, 4500)] + [pt(k, 100) for k in range(1, 1439)] + [pt(1440, 100)]\n"
        "    print(json.dumps({'timeSeries': [series(pts)]}))\n"
        "elif mode == 'wrong_interval_width':\n"
        "    pts = [pt(0, 4500, width_sec=30)] + [pt(k, 100) for k in range(1, 1440)]\n"
        "    print(json.dumps({'timeSeries': [series(pts)]}))\n"
        "elif mode == 'two_series':\n"
        "    pts1 = [pt(k, 100) for k in range(0, 720)]\n"
        "    pts2 = [pt(k, 4500 if k == 720 else 100) for k in range(720, 1440)]\n"
        "    print(json.dumps({'timeSeries': [series(pts1), series(pts2)]}))\n",
        encoding="utf-8",
    )
    (mon_bin / "curl").chmod(0o755)
    mon_env = {**os.environ, "PATH": f"{mon_bin}:{os.environ['PATH']}"}
    ceil_p2_max = subprocess.run([bash, "-c", ceiling_block], cwd=mon_dir, env={**mon_env, "CEIL_P1": "1200", "CEIL_P2": "4500"}, capture_output=True, text=True, check=False)  # noqa: S603
    assert ceil_p2_max.returncode == 0 and ceil_p2_max.stdout.strip() == "4500", ceil_p2_max.stdout + ceil_p2_max.stderr
    ceil_p1_max = subprocess.run([bash, "-c", ceiling_block], cwd=mon_dir, env={**mon_env, "CEIL_P1": "4500", "CEIL_P2": "1200"}, capture_output=True, text=True, check=False)  # noqa: S603
    assert ceil_p1_max.returncode == 0 and ceil_p1_max.stdout.strip() == "4500", ceil_p1_max.stdout + ceil_p1_max.stderr

    for bad_mode, want_err in (
        ("finding_empty_p2", "timeSeries"),
        ("full_p1_empty_p2", "timeSeries"),
        ("full_p1_empty_list_p2", "timeSeries"),
        ("missing_one_minute", "1440 minutes"),
        ("duplicate_minute", "duplicate minute"),
        ("dup_replaces_missing", "duplicate minute"),
        ("out_of_window_minute", "outside"),
        ("wrong_interval_width", "one minute"),
        ("two_series", "more than one timeSeries"),
    ):
        bad_ceil = subprocess.run(  # noqa: S603
            [bash, "-c", ceiling_block],
            cwd=mon_dir, env={**mon_env, "CEIL_MODE": bad_mode},
            capture_output=True, text=True, check=False,
        )
        assert bad_ceil.returncode == 1, (bad_mode, bad_ceil.returncode, bad_ceil.stdout, bad_ceil.stderr)
        assert bad_ceil.stdout.strip() == "", (bad_mode, bad_ceil.stdout)
        assert want_err in bad_ceil.stderr, (bad_mode, bad_ceil.stderr)

    # Ceiling Monitoring responses with executionErrors, partialErrors, error,
    # or non-object bodies must fail closed (on page 1 or page 2).
    for bad_label, body_p1, body_p2, want_err in (
        ("exec_err_empty_p1", json.dumps({"timeSeries": [], "executionErrors": [{"code": 14, "message": "unavailable"}]}), None, "executionErrors"),
        ("exec_err_partial_p1", json.dumps({"timeSeries": [{"points": [{"value": {"int64Value": "10"}}]}], "executionErrors": [{"code": 4}]}), None, "executionErrors"),
        ("exec_err_p2", json.dumps({"timeSeries": [], "nextPageToken": "p2"}), json.dumps({"timeSeries": [], "executionErrors": [{"code": 14}]}), "executionErrors"),
        ("partial_errors_p1", json.dumps({"timeSeries": [], "partialErrors": [{"code": 4}]}), None, "partialErrors"),
        ("unreachable_p1", json.dumps({"timeSeries": [], "unreachable": ["projects/p/locations/us-central1"]}), None, "unreachable"),
        ("api_error_p1", json.dumps({"error": {"code": 500, "message": "boom"}}), None, "error"),
        ("empty_body_p1", "", None, "not one JSON object"),
        ("array_body_p1", "[]", None, "not one JSON object"),
    ):
        sub_dir = tmp_path / f"hb_mon_bad_ceiling_{bad_label}"
        sub_dir.mkdir()
        sub_bin = sub_dir / "bin"
        sub_bin.mkdir()
        (sub_bin / "gcloud").write_text(
            "#!/usr/bin/env bash\n"
            'if [ "$1" = "auth" ]; then echo "stub-token"; exit 0; fi\n'
            "exit 1\n",
            encoding="utf-8",
        )
        (sub_bin / "gcloud").chmod(0o755)
        (sub_bin / "curl").write_text(
            "#!/usr/bin/env python3\n"
            "import sys\n"
            "is_p2 = 'pageToken=p2' in ' '.join(sys.argv[1:])\n"
            f"body = {body_p2!r} if is_p2 else {body_p1!r}\n"
            "if body:\n"
            "    print(body)\n",
            encoding="utf-8",
        )
        (sub_bin / "curl").chmod(0o755)
        bad_mon = subprocess.run(  # noqa: S603
            [bash, "-c", ceiling_block],
            cwd=sub_dir, env={**os.environ, "PATH": f"{sub_bin}:{os.environ['PATH']}"},
            capture_output=True, text=True, check=False,
        )
        assert bad_mon.returncode == 1, (bad_label, bad_mon.returncode, bad_mon.stdout, bad_mon.stderr)
        assert bad_mon.stdout.strip() == "", (bad_label, bad_mon.stdout)
        assert want_err in bad_mon.stderr, (bad_label, bad_mon.stderr)

    # Rollback "no old publisher remains" uses scripts/fastpath/instances_left.py
    # with settled, positive four-region evidence, refuses to run when DEPLOYED
    # is unset, and bounds this procedure to releases at or after f2d71bb2e.
    flat_step6 = " ".join(step6.split())
    assert "scripts/fastpath/instances_left.py" in rollback_block
    assert "--expect 4" in rollback_block
    assert "scripts/deploy/resolve_active_revision.py" in rollback_block
    assert "TR_FASTPATH_EDGE_HEARTBEATS" in rollback_block
    assert ': "${DEPLOYED:?' in rollback_block
    assert "${DEPLOYED:-" not in rollback_block
    assert "or no series remains" not in flat_step6
    assert "latest_instances" not in flat_step6
    assert "f2d71bb2e" in flat_step6
    assert "keeps step 12's readers" in flat_step6
    assert "lease census and fresh zero-open-row procedure" in flat_step6
    assert "Stopping heartbeat marks, and going back" in flat_step6

    repo_root = RUNBOOK.parents[2]
    rb_bin = tmp_path / "hb_rb_bin"
    rb_bin.mkdir()
    rb_tmp = tmp_path / "hb_rb_tmp"
    rb_tmp.mkdir()
    rb_counter = tmp_path / "hb_rb_calls.txt"
    fixed_now = "2026-12-23T12:00:00Z"
    expected_start = "2026-12-23T11:45:00Z"
    expected_end = "2026-12-23T11:55:00Z"
    settled_deployed = "2026-12-23T11:00:00Z"
    boundary_deployed = "2026-12-23T11:45:00Z"
    just_too_recent_deployed = "2026-12-23T11:45:01Z"
    recent_deployed = "2026-12-23T11:59:00Z"
    (rb_bin / "python3").write_text(
        f"#!{sys.executable}\n"
        "import datetime as dt\n"
        "import importlib.util\n"
        "import os\n"
        "import runpy\n"
        "import sys\n"
        "from pathlib import Path\n"
        "window_now = dt.datetime.strptime(os.environ['RB_NOW'], '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=dt.UTC)\n"
        "checker_now = dt.datetime.strptime(\n"
        "    os.environ.get('RB_CHECKER_NOW', os.environ['RB_NOW']), '%Y-%m-%dT%H:%M:%SZ'\n"
        ").replace(tzinfo=dt.UTC)\n"
        "args = sys.argv[1:]\n"
        "if len(args) >= 2 and args[0] == '-c':\n"
        "    class FixedDateTime(dt.datetime):\n"
        "        @classmethod\n"
        "        def now(cls, tz=None):\n"
        "            return window_now if tz is None else window_now.astimezone(tz)\n"
        "    dt.datetime = FixedDateTime\n"
        "    exec(compile(args[1], '<runbook>', 'exec'), {})\n"
        "    sys.exit(0)\n"
        "if args and Path(args[0]).name == 'instances_left.py':\n"
        "    spec = importlib.util.spec_from_file_location('instances_left', args[0])\n"
        "    assert spec and spec.loader\n"
        "    mod = importlib.util.module_from_spec(spec)\n"
        "    spec.loader.exec_module(mod)\n"
        "    sys.exit(mod.main(args[1:], now=lambda: checker_now))\n"
        "if args:\n"
        "    sys.argv = args\n"
        "    runpy.run_path(args[0], run_name='__main__')\n"
        "    sys.exit(0)\n",
        encoding="utf-8",
    )
    (rb_bin / "python3").chmod(0o755)
    (rb_bin / "gcloud").write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "if args[0] == 'auth':\n"
        "    print('stub-token')\n"
        "    sys.exit(0)\n"
        "if args[0] == 'run' and args[1] == 'services' and args[2] == 'describe':\n"
        "    counter = Path(os.environ['RB_COUNTER'])\n"
        "    n = int(counter.read_text(encoding='utf-8')) if counter.exists() else 0\n"
        "    counter.write_text(str(n + 1), encoding='utf-8')\n"
        "    rev = 'trusted-router-02001-shifted' if (os.environ.get('RB_SHIFT') == '1' and n >= 4) else 'trusted-router-02000-new'\n"
        "    print(json.dumps({'status': {'traffic': [{'percent': 100, 'revisionName': rev}]}}))\n"
        "    sys.exit(0)\n"
        "if args[0] == 'run' and args[1] == 'revisions' and args[2] == 'describe':\n"
        "    flag = os.environ.get('RB_FLAG', 'false')\n"
        "    print(json.dumps({'spec': {'containers': [{'env': [{'name': 'TR_FASTPATH_EDGE_HEARTBEATS', 'value': flag}]}]}}))\n"
        "    sys.exit(0)\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    (rb_bin / "gcloud").chmod(0o755)
    (rb_bin / "curl").write_text(
        "#!/usr/bin/env python3\n"
        "import datetime as dt, json, os, sys\n"
        "start_str = next(a.split('=', 1)[1] for a in sys.argv[1:] if a.startswith('interval.startTime='))\n"
        "end_str = next(a.split('=', 1)[1] for a in sys.argv[1:] if a.startswith('interval.endTime='))\n"
        "assert start_str == os.environ['RB_EXPECT_START'], (start_str, os.environ['RB_EXPECT_START'])\n"
        "assert end_str == os.environ['RB_EXPECT_END'], (end_str, os.environ['RB_EXPECT_END'])\n"
        "end_dt = dt.datetime.strptime(end_str, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=dt.UTC)\n"
        "regions = ['us-central1', 'us-east4', 'europe-west4', 'southamerica-east1']\n"
        "def mk_series(region, rev, counts):\n"
        "    return {\n"
        "        'metric': {'type': 'run.googleapis.com/container/instance_count'},\n"
        "        'metricKind': 'GAUGE',\n"
        "        'valueType': 'INT64',\n"
        "        'resource': {'type': 'cloud_run_revision', 'labels': {\n"
        "            'project_id': 'quill-cloud-proxy',\n"
        "            'service_name': 'trusted-router',\n"
        "            'location': region,\n"
        "            'revision_name': rev,\n"
        "        }},\n"
        "        'points': [\n"
        "            {\n"
        "                'interval': {\n"
        "                    'startTime': (end_dt - dt.timedelta(minutes=k)).strftime('%Y-%m-%dT%H:%M:%SZ'),\n"
        "                    'endTime': (end_dt - dt.timedelta(minutes=k)).strftime('%Y-%m-%dT%H:%M:%SZ'),\n"
        "                },\n"
        "                'value': {'int64Value': str(c)},\n"
        "            }\n"
        "            for k, c in enumerate(counts)\n"
        "        ],\n"
        "    }\n"
        "mode = os.environ.get('RB_MODE', 'ok')\n"
        "base = [mk_series(r, 'trusted-router-02000-new', [2] * 10) for r in regions]\n"
        "if mode == 'ok':\n"
        "    print(json.dumps({'timeSeries': [*base, mk_series('us-east4', 'trusted-router-01999-old', [0])], 'unit': '1'}))\n"
        "elif mode == 'empty_series':\n"
        "    print(json.dumps({'timeSeries': [], 'unit': '1'}))\n"
        "elif mode == 'empty_bare':\n"
        "    print(json.dumps({'timeSeries': []}))\n"
        "elif mode == 'old_left':\n"
        "    print(json.dumps({'timeSeries': [*base, mk_series('europe-west4', 'trusted-router-01999-old', [1])], 'unit': '1'}))\n"
        "elif mode == 'missing_region':\n"
        "    print(json.dumps({'timeSeries': base[:3], 'unit': '1'}))\n"
        "elif mode == 'next_page':\n"
        "    print(json.dumps({'timeSeries': base, 'unit': '1', 'nextPageToken': 'p2'}))\n"
        "elif mode == 'exec_err':\n"
        "    print(json.dumps({'timeSeries': base, 'unit': '1', 'executionErrors': [{'code': 14}]}))\n"
        "elif mode == 'unreachable':\n"
        "    print(json.dumps({'timeSeries': base, 'unit': '1', 'unreachable': ['projects/p/locations/us-central1']}))\n"
        "elif mode == 'api_error':\n"
        "    print(json.dumps({'error': {'code': 500, 'message': 'boom'}}))\n"
        "elif mode == 'empty_body':\n"
        "    pass\n"
        "elif mode == 'array_body':\n"
        "    print('[]')\n",
        encoding="utf-8",
    )
    (rb_bin / "curl").chmod(0o755)

    def _run_rb(*, deployed: str | None = settled_deployed, **extra_env: str) -> subprocess.CompletedProcess[str]:
        if rb_counter.exists():
            rb_counter.unlink()
        env = {
            **os.environ,
            "PATH": f"{rb_bin}:{os.environ['PATH']}",
            "TMPDIR": str(rb_tmp),
            "RB_COUNTER": str(rb_counter),
            "RB_NOW": fixed_now,
            "RB_EXPECT_START": expected_start,
            "RB_EXPECT_END": expected_end,
            **extra_env,
        }
        if deployed is None:
            env.pop("DEPLOYED", None)
        else:
            env["DEPLOYED"] = deployed
        return subprocess.run(  # noqa: S603
            [bash, "-c", rollback_block],
            cwd=repo_root,
            env=env,
            capture_output=True, text=True, check=False,
        )

    # Unset or empty DEPLOYED must refuse immediately without querying GCP.
    for missing_deployed in (None, ""):
        rb_unset = _run_rb(deployed=missing_deployed, RB_MODE="ok")
        assert rb_unset.returncode != 0 and rb_unset.stdout.strip() == ""
        assert "DEPLOYED" in rb_unset.stderr
        assert not rb_counter.exists()

    rb_ok = _run_rb(RB_MODE="ok")
    assert rb_ok.returncode == 0, rb_ok.stdout + rb_ok.stderr
    assert json.loads(rb_ok.stdout) == {"faults": [], "left": [], "serving": 4}
    assert rb_counter.read_text(encoding="utf-8").strip() == "8"

    # Exact fixed-clock boundary: DEPLOYED at START passes, 1 s later fails.
    rb_boundary = _run_rb(deployed=boundary_deployed, RB_MODE="ok")
    assert rb_boundary.returncode == 0, rb_boundary.stdout + rb_boundary.stderr
    rb_one_sec_late = _run_rb(deployed=just_too_recent_deployed, RB_MODE="ok")
    assert rb_one_sec_late.returncode != 0 and rb_one_sec_late.stdout.strip() == ""
    assert "begins before the last deploy ended" in rb_one_sec_late.stderr

    # Checker uses the injected fixed clock rather than real time.
    rb_unsettled = _run_rb(RB_MODE="ok", RB_CHECKER_NOW="2026-12-23T11:59:59Z")
    assert rb_unsettled.returncode != 0 and rb_unsettled.stdout.strip() == ""
    assert "less than five minutes ago" in rb_unsettled.stderr

    # Empty timeSeries, partial/paginated/errored Monitoring answers, and
    # recent deploys must be refused (empty stdout, nonzero exit).
    for mode, want_err in (
        ("empty_series", "no time series"),
        ("empty_bare", "unit is not"),
        ("next_page", "nextPageToken"),
        ("exec_err", "executionErrors"),
        ("unreachable", "unreachable"),
        ("api_error", "error"),
        ("empty_body", "not JSON"),
        ("array_body", "not a JSON object"),
    ):
        rb_bad = _run_rb(RB_MODE=mode)
        assert rb_bad.returncode != 0, (mode, rb_bad.stdout, rb_bad.stderr)
        assert rb_bad.stdout.strip() == "", (mode, rb_bad.stdout)
        assert want_err in rb_bad.stderr, (mode, rb_bad.stderr)

    rb_recent = _run_rb(deployed=recent_deployed, RB_MODE="ok")
    assert rb_recent.returncode != 0 and rb_recent.stdout.strip() == ""
    assert "begins before the last deploy ended" in rb_recent.stderr

    # Older revision still running or a missing serving region fails the gate.
    rb_old = _run_rb(RB_MODE="old_left")
    assert rb_old.returncode != 0
    assert "trusted-router-01999-old" in rb_old.stdout

    rb_missing = _run_rb(RB_MODE="missing_region")
    assert rb_missing.returncode != 0
    assert "no instance of the revision that serves" in rb_missing.stdout

    # Active revision still publishing TR_FASTPATH_EDGE_HEARTBEATS=true or a
    # traffic shift during the read fails closed.
    rb_flag_on = _run_rb(RB_MODE="ok", RB_FLAG="true")
    assert rb_flag_on.returncode != 0 and rb_flag_on.stdout.strip() == ""

    rb_shifted = _run_rb(RB_MODE="ok", RB_SHIFT="1")
    assert rb_shifted.returncode != 0

    # Empty ceiling (no timeSeries points at all) fails closed instead of printing null.
    empty_ceil_dir = tmp_path / "hb_mon_empty_ceil"
    empty_ceil_dir.mkdir()
    empty_ceil_bin = empty_ceil_dir / "bin"
    empty_ceil_bin.mkdir()
    (empty_ceil_bin / "gcloud").write_text("#!/usr/bin/env bash\necho stub-token\n", encoding="utf-8")
    (empty_ceil_bin / "gcloud").chmod(0o755)
    (empty_ceil_bin / "curl").write_text('#!/usr/bin/env bash\necho \'{"timeSeries":[]}\'\n', encoding="utf-8")
    (empty_ceil_bin / "curl").chmod(0o755)
    empty_ceil_res = subprocess.run(  # noqa: S603
        [bash, "-c", ceiling_block],
        cwd=empty_ceil_dir, env={**os.environ, "PATH": f"{empty_ceil_bin}:{os.environ['PATH']}"},
        capture_output=True, text=True, check=False,
    )
    assert empty_ceil_res.returncode == 1 and empty_ceil_res.stdout.strip() == ""
    assert "no points" in empty_ceil_res.stderr

    # Failing read exits nonzero and emits nothing that looks like a result.
    fail_dir = tmp_path / "hb_fail_read"
    fail_dir.mkdir()
    fail_bin = fail_dir / "bin"
    fail_bin.mkdir()
    (fail_bin / "gcloud").write_text("#!/usr/bin/env bash\nprintf '[]\\n'\nexit 1\n", encoding="utf-8")
    (fail_bin / "gcloud").chmod(0o755)
    for name, block in (
        ("nodes", HEARTBEAT_NODES_LINES),
        ("served", HEARTBEAT_SERVED_LINES),
        ("hourly", hourly_block),
        ("split", split_block),
        ("ceiling", ceiling_block),
        ("rollback", rollback_block),
    ):
        fail_env = {**os.environ, "PATH": f"{fail_bin}:{os.environ['PATH']}", "TMPDIR": str(rb_tmp)}
        if name == "rollback":
            fail_env["DEPLOYED"] = settled_deployed
        res = subprocess.run(  # noqa: S603
            [bash, "-c", block],
            cwd=repo_root if name == "rollback" else fail_dir,
            env=fail_env,
            capture_output=True, text=True, check=False,
        )
        assert res.returncode != 0 and res.stdout.strip() == "", (name, res.returncode, res.stdout)


def test_heartbeat_comparison_lines_in_alerts_counts_and_design_docs() -> None:
    repo = RUNBOOK.parents[2]
    alerts = (repo / "docs" / "runbooks" / "fastpath-alerts.md").read_text(encoding="utf-8")
    counts = (repo / "docs" / "runbooks" / "fastpath-terminal-counts.md").read_text(encoding="utf-8")
    design = (repo / "docs" / "design" / "fast-admission-terminals.md").read_text(encoding="utf-8")

    for token in (
        "fastpath edge heartbeats:",
        "fastpath edge heartbeats total: metric=edge_heartbeats",
        "fastpath.heartbeat_differs",
        "owner_refused",
        "comparison_day.py --of edge_heartbeat",
    ):
        assert token in alerts, token
        assert token in counts, token
    assert "gap.body" in counts and "passed.no_rules" in counts

    # Design doc fixes: only unversioned heartbeat gets a weighted route timeout,
    # and step 13 writes per-request lines for differences alone.
    assert "Both heartbeat paths get a route" not in design
    assert "The unversioned heartbeat path gets" in design
    assert "/v1/internal/gateway/heartbeat` stays on the plain terminal rule" in design
    assert "Step 13 writes a line of its own for\n  differences alone (`fastpath.heartbeat_differs`)" in design


def _hour_at_or_after(ms: int) -> str:
    sec = ((ms // 1000) + 3599) // 3600 * 3600
    return dt.datetime.fromtimestamp(sec, tz=dt.UTC).strftime("%Y-%m-%dT%H")


def _hb_size_lines(
    *,
    start: int = START,
    end: int = START + 6 * HOUR,
    served_delta: int = 1000,
    held_same_delta: int = 10,
    first_open: int = 0,
    had_marked: int = 50,
    had_held: int = 3,
    held_hour: str | None = None,
    extra_totals: Mapping[str, int] | None = None,
    extra_held: Mapping[str, int] | None = None,
) -> list[str]:
    """Build causal heartbeat_rules lines over [start, end) with exact in-window
    deltas, emitting held_back admission hours only once each hour has begun."""
    hour = held_hour if held_hour is not None else _hour_at_or_after(start)
    hour_ms = comparison_day.milliseconds(hour + ":00:00Z")
    held_key = f"same@{hour}"
    pre_has_hour = hour_ms <= start - MINUTE
    base_totals = {
        "arrived": had_marked + had_held,
        "heartbeat_marked": had_marked,
        "same": had_held,
    }
    first_totals = {
        "arrived": had_marked + had_held + first_open,
        "heartbeat_marked": had_marked,
        "same": had_held,
    }
    mid_totals = {
        "arrived": had_marked + served_delta + had_held + held_same_delta,
        "heartbeat_marked": had_marked + served_delta,
        "same": had_held + held_same_delta,
        **(extra_totals or {}),
    }
    mid_totals["arrived"] = sum(v for k, v in mid_totals.items() if k != "arrived")
    base_held = {held_key: had_held} if (pre_has_hour and had_held) else None
    mid_held_count = (had_held if pre_has_hour else 0) + held_same_delta
    mid_held = {held_key: mid_held_count, **(extra_held or {})}
    activate_at = max(start + 5 * MINUTE, hour_ms)

    def raw_line(at: int, totals: dict[str, int], held: dict[str, int] | None, last: int = 0) -> str:
        tail = f" held_back={json.dumps(held, separators=(',', ':'))}" if held is not None else ""
        return (
            f"inst-a1 {_iso(at)} INFO trusted_router.services.shape_counts "
            f"metric=heartbeat_rules process=a1 last={last} at_ms={at} "
            f"totals={json.dumps(totals, separators=(',', ':'))}{tail}\n"
        )

    lines = [
        raw_line(start - MINUTE, base_totals, base_held),
        raw_line(start + MINUTE, first_totals, base_held),
    ]
    for at in range(start + 5 * MINUTE, end, 5 * MINUTE):
        if at < activate_at:
            lines.append(raw_line(at, first_totals, base_held))
        else:
            lines.append(raw_line(at, mid_totals, mid_held))
    lines.append(raw_line(end + MINUTE, mid_totals, mid_held))
    return lines


def test_heartbeat_held_back_is_validated_strictly() -> None:
    """For --of heartbeat, held_back must be valid JSON with whole non-negative
    counts, no duplicate keys, keys of the form <same|differs>@YYYY-MM-DDTHH
    naming valid non-future UTC hours (at most 28 hours), bounded by totals
    both cumulatively and per increment between lines, and monotonic across lines."""
    past_hour = dt.datetime.fromtimestamp((START - MINUTE) // 1000, tz=dt.UTC).strftime("%Y-%m-%dT%H")
    good = _served("a1", "heartbeat", held_back={f"same@{past_hour}": 0})
    assert _day(good, "heartbeat")["whole"]

    def make_bad(held_raw: str) -> list[str]:
        base = _served("a1", "heartbeat")
        bad_line = (
            f"inst-a1 {_iso(START + 2 * MINUTE)} INFO trusted_router.services.shape_counts "
            f"metric=heartbeat_rules process=a1 last=0 at_ms={START + 2 * MINUTE} "
            f'totals={{"arrived":5,"same":5}} held_back={held_raw}\n'
        )
        return [*base, bad_line]

    for bad_held, needle in (
        ("{not-json}", "invalid held_back"),
        (f'{{"same@{past_hour}":1,"same@{past_hour}":2}}', "duplicate keys"),
        (f'{{"same@{past_hour}":-1}}', "whole number"),
        (f'{{"same@{past_hour}":true}}', "whole number"),
        ('{"":1}', "whole number"),
        ('{"same":1}', "not <same|differs>@YYYY-MM-DDTHH"),
        (f'{{"arrived@{past_hour}":1}}', "not <same|differs>@YYYY-MM-DDTHH"),
        (f'{{"not_asked@{past_hour}":1}}', "not <same|differs>@YYYY-MM-DDTHH"),
        ('{"same@2026-12-28T99":1}', "not <same|differs>@YYYY-MM-DDTHH"),
        (f'{{"same@{past_hour}":6}}', "exceeds totals"),
        (f'{{"same@{past_hour}":1', "malformed heartbeat_rules totals line"),
    ):
        found = _day(make_bad(bad_held), "heartbeat", served=_served_for(_served("a1", "heartbeat"), "heartbeat"))
        assert not found["whole"] and not found["counts"], bad_held
        assert any(needle in f for f in found["first_of_them"]), (bad_held, found["first_of_them"])

    # More than HEARTBEAT_HELD_BACK_HOURS distinct past hours in one line is rejected.
    start_hour = dt.datetime.fromtimestamp((START // 1000) // 3600 * 3600, tz=dt.UTC)
    too_many_hours = {
        f"same@{(start_hour - dt.timedelta(hours=idx)).strftime('%Y-%m-%dT%H')}": 0
        for idx in range(comparison_day.HEARTBEAT_HELD_BACK_HOURS + 1)
    }
    found_many = _day(
        make_bad(json.dumps(too_many_hours, separators=(",", ":"))),
        "heartbeat",
        served=_served_for(_served("a1", "heartbeat"), "heartbeat"),
    )
    assert not found_many["whole"] and not found_many["counts"]
    assert any("admission hours" in f for f in found_many["first_of_them"])

    # Decreasing held_back between lines is a fault even when totals stay monotonic.
    end = START + 2 * HOUR
    hour = _hour_at_or_after(START)
    lines = _hb_size_lines(start=START, end=end, served_delta=1000, held_same_delta=10)
    assert f'held_back={{"same@{hour}":10}}' in lines[-2]
    lines[-2] = lines[-2].replace(f'held_back={{"same@{hour}":10}}', f'held_back={{"same@{hour}":9}}')
    parsed_served = _served_for(lines, "heartbeat")
    dec, _ = comparison_day.day(lines, "heartbeat", START, end, parsed_served, size=True)
    assert not dec["whole"] and not dec["counts"]
    assert any("counts less held_back" in f for f in dec["first_of_them"])


def test_held_back_increment_must_be_bounded_by_totals_increment() -> None:
    """Start with 20 same and no held_back; finish with 20 same, 1,000 more
    heartbeat_marked, and 10 held_back same. Even though cumulative 10 <= 20,
    the held_back increment (10) exceeds the totals increment (0) and must fail."""
    end = START + 2 * HOUR
    hour = _hour_at_or_after(START)
    hour_ms = comparison_day.milliseconds(hour + ":00:00Z")
    t0 = {"arrived": 20, "same": 20}
    t1 = {"arrived": 1020, "same": 20, "heartbeat_marked": 1000}

    def raw(at: int, totals: dict[str, int], held: dict[str, int] | None = None) -> str:
        tail = f" held_back={json.dumps(held, separators=(',', ':'))}" if held is not None else ""
        return (
            f"inst-a1 {_iso(at)} INFO trusted_router.services.shape_counts "
            f"metric=heartbeat_rules process=a1 last=0 at_ms={at} "
            f"totals={json.dumps(totals, separators=(',', ':'))}{tail}\n"
        )

    lines = [
        raw(START - MINUTE, t0),
        raw(START + MINUTE, t0),
        *(
            raw(at, t1, {f"same@{hour}": 10}) if at >= hour_ms else raw(at, t0)
            for at in range(START + 5 * MINUTE, end, 5 * MINUTE)
        ),
        raw(end + MINUTE, t1, {f"same@{hour}": 10}),
    ]
    found, _ = comparison_day.day(lines, "heartbeat", START, end, _served_for(lines, "heartbeat"), size=True)
    assert not found["whole"] and not found["counts"]
    assert any("exceeds totals increment" in f for f in found["first_of_them"])


def test_pre_start_and_post_end_held_back_admission_hours_do_not_count_for_size() -> None:
    """Streams admitted in a UTC hour before S or at/after E never count
    towards held_back_compared in --size even when their heartbeats run during
    the size window."""
    end = START + 6 * HOUR
    # START is 2026-12-23T04:26:40Z, so 2026-12-23T04 began before START.
    pre_hour = dt.datetime.fromtimestamp(START // 1000, tz=dt.UTC).strftime("%Y-%m-%dT%H")
    pre_lines = _hb_size_lines(start=START, end=end, served_delta=1000, held_same_delta=10, held_hour=pre_hour)
    pre_found, _ = comparison_day.day(pre_lines, "heartbeat", START, end, _served_for(pre_lines, "heartbeat"), size=True)
    assert pre_found["whole"] and not pre_found["counts"]
    assert pre_found["served"] == 1000 and pre_found["held_back_compared"] == 0

    # An admission hour at END (within permitted clock skew near END, or on the
    # post-END closing line) is valid but excluded from held_back_compared.
    aligned_end = comparison_day.milliseconds("2026-12-23T10:00:00Z")
    post_hour = "2026-12-23T10"
    t0 = {"arrived": 50, "heartbeat_marked": 50}
    t1 = {"arrived": 1060, "heartbeat_marked": 1050, "same": 10}

    def raw(at: int, totals: dict[str, int], held: dict[str, int] | None = None) -> str:
        tail = f" held_back={json.dumps(held, separators=(',', ':'))}" if held is not None else ""
        return (
            f"inst-a1 {_iso(at)} INFO trusted_router.services.shape_counts "
            f"metric=heartbeat_rules process=a1 last=0 at_ms={at} "
            f"totals={json.dumps(totals, separators=(',', ':'))}{tail}\n"
        )

    post_lines = [
        raw(START - MINUTE, t0),
        raw(START + MINUTE, t0),
        *(raw(at, t0) for at in range(START + 5 * MINUTE, aligned_end - MINUTE, 5 * MINUTE)),
        raw(aligned_end - 30_000, t1, {f"same@{post_hour}": 10}),
        raw(aligned_end + MINUTE, t1, {f"same@{post_hour}": 10}),
    ]
    post_found, _ = comparison_day.day(
        post_lines, "heartbeat", START, aligned_end, _served_for(post_lines, "heartbeat"), size=True,
    )
    assert post_found["whole"] and not post_found["counts"]
    assert post_found["served"] == 1000 and post_found["held_back_compared"] == 0


def test_boundary_differs_with_lost_log_line_fails_day_and_size() -> None:
    """A difference just before E, first reflected in totals after E, fails
    both a gate day and a size even when its individual differs line is lost."""
    base = _served("a1", "heartbeat", got=1200)
    boundary_day = [*base[:-1], _line(END + MINUTE, "a1", of="heartbeat", same=1200, differs=1)]
    found_day = _day(boundary_day, "heartbeat", served=_served_for(base, "heartbeat"))
    assert not found_day["whole"] and not found_day["counts"]
    assert found_day["wrong"] == {"differs": 1}
    assert any("across the day boundary" in f for f in found_day["first_of_them"])

    end = START + 6 * HOUR
    size_lines = _hb_size_lines(start=START, end=end, served_delta=1000, held_same_delta=10)
    # Bump differs by 1 on the post-E closing line with no differs log line.
    last_line = size_lines[-1]
    assert '"arrived":1063' in last_line
    size_lines[-1] = last_line.replace('"arrived":1063', '"arrived":1064,"differs":1')
    found_size, _ = comparison_day.day(
        size_lines, "heartbeat", START, end, _served_for(size_lines, "heartbeat"), size=True,
    )
    assert not found_size["whole"] and not found_size["counts"]
    assert found_size["wrong"] == {"differs": 1}
    assert any("across the day boundary" in f for f in found_size["first_of_them"])

    # Even with a post-E differs log line inside [within[-1], close], section
    # 8.1 counts the boundary difference against the day (whole=True, counts=False).
    with_post_diff = [*boundary_day, _diff("gwa-after-e", "heartbeat", instance="inst-a1", at=END + 30_000)]
    found_logged = _day(with_post_diff, "heartbeat", served=_served_for(base, "heartbeat"))
    assert found_logged["whole"] and not found_logged["counts"]
    assert found_logged["wrong"] == {"differs": 1}


def test_heartbeat_vocabulary_and_usable_served_evidence_are_required(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Unknown heartbeat end words such as failedd fail closed, vocabulary stays
    aligned with shape_counts, and empty or out-of-window --served files fail."""
    from trusted_router.services import shape_counts

    assert comparison_day.HEARTBEAT_TOTAL_WORDS == shape_counts.HEARTBEAT_RULE_ENDS | {"arrived", "answered"}

    # An unknown end such as failedd balances arrived in JSON but is refused as a fault.
    base = _served("a1", "heartbeat", got=1200)
    typo_line = (
        f"inst-a1 {_iso(START + 2 * MINUTE)} INFO trusted_router.services.shape_counts "
        f'metric=heartbeat_rules process=a1 last=0 at_ms={START + 2 * MINUTE} '
        f'totals={{"arrived":10,"same":9,"failedd":1}}\n'
    )
    found_typo = _day([*base, typo_line], "heartbeat", served=_served_for(base, "heartbeat"))
    assert not found_typo["whole"] and not found_typo["counts"]
    assert any("unknown heartbeat word 'failedd'" in f for f in found_typo["first_of_them"])

    # Unknown apart word on a heartbeat apart line is also a fault.
    bad_apart = (
        f"inst-a1 {_iso(START + 2 * MINUTE)} fastpath.heartbeat_rules_apart "
        "process=a1 end=failedd number=1 authorization_id=gwa-bad\n"
    )
    found_bad_apart = _day([*base, bad_apart], "heartbeat", served=_served_for(base, "heartbeat"))
    assert not found_bad_apart["whole"] and not found_bad_apart["counts"]
    assert any("unknown heartbeat apart end 'failedd'" in f for f in found_bad_apart["first_of_them"])

    # Empty --served or --served with only out-of-window timestamps fails closed.
    empty_served = _day(base, "heartbeat", served={})
    assert not empty_served["whole"] and not empty_served["counts"]
    assert any("no requests within the window" in f for f in empty_served["first_of_them"])

    out_of_window = _day(base, "heartbeat", served={"inst-a1": [START - MINUTE, END, END + MINUTE]})
    assert not out_of_window["whole"] and not out_of_window["counts"]
    assert any("no requests within the window" in f for f in out_of_window["first_of_them"])

    # CLI with an empty --served file exits 1 (not 0) even with 1,200 compared.
    log_path = tmp_path / "hb.txt"
    served_path = tmp_path / "empty_served.txt"
    log_path.write_text("".join(base), encoding="utf-8")
    served_path.write_text("", encoding="utf-8")
    assert comparison_day.main([
        "--of", "heartbeat", "--start", _iso(START), "--served", str(served_path), str(log_path),
    ]) == 1
    out = json.loads(capsys.readouterr().out)
    assert not out["whole"] and not out["counts"]


def test_heartbeat_size_mode_thresholds_open_subtraction_and_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """--of heartbeat --size accepts any positive [start, end), requires whole +
    zero wrong + served >= 1000 + held_back_compared >= 10 after subtracting
    first.open, and rejects misuse on --of settle or with --earlier/--end."""
    end = START + 6 * HOUR
    lines = _hb_size_lines(start=START, end=end, served_delta=1000, held_same_delta=10)
    served = _served_for(lines, "heartbeat")
    found, apart = comparison_day.day(lines, "heartbeat", START, end, served, size=True)
    assert apart == []
    assert found["size"] is True and found["whole"] is True and found["counts"] is True
    assert found["served"] == 1000 and found["served_least"] == 1000
    assert found["held_back_compared"] == 10 and found["held_back_least"] == 10
    assert found["held_back_ends"] == {"same": 10}
    assert "least" not in found

    # One short of served threshold fails.
    short_served = _hb_size_lines(start=START, end=end, served_delta=999, held_same_delta=10)
    f_short_served, _ = comparison_day.day(short_served, "heartbeat", START, end, _served_for(short_served), size=True)
    assert f_short_served["whole"] and not f_short_served["counts"] and f_short_served["served"] == 999

    # One short of held_back_compared threshold fails.
    short_held = _hb_size_lines(start=START, end=end, served_delta=1000, held_same_delta=9)
    f_short_held, _ = comparison_day.day(short_held, "heartbeat", START, end, _served_for(short_held), size=True)
    assert f_short_held["whole"] and not f_short_held["counts"] and f_short_held["held_back_compared"] == 9

    # Requests in flight at the first in-window line are subtracted from both served and held_back_compared.
    with_open = _hb_size_lines(start=START, end=end, served_delta=1000, held_same_delta=10, first_open=1)
    f_open, _ = comparison_day.day(with_open, "heartbeat", START, end, _served_for(with_open), size=True)
    assert f_open["whole"] and not f_open["counts"]
    assert f_open["served"] == 999 and f_open["held_back_compared"] == 9

    # Any wrong word (failed) fails the size even when thresholds are met.
    with_failed = _hb_size_lines(start=START, end=end, served_delta=1000, held_same_delta=10, extra_totals={"failed": 1})
    f_failed, _ = comparison_day.day(with_failed, "heartbeat", START, end, _served_for(with_failed), size=True)
    assert f_failed["whole"] and not f_failed["counts"] and f_failed["wrong"] == {"failed": 1}

    # Direct API rejections.
    with pytest.raises(ValueError, match="--size is only for --of heartbeat"):
        comparison_day.day(lines, "settle", START, end, served, size=True)
    with pytest.raises(ValueError, match="after its start"):
        comparison_day.day(lines, "heartbeat", START, START, served, size=True)
    with pytest.raises(ValueError, match="--earlier"):
        comparison_day.day(lines, "heartbeat", START, end, served, earlier=(1000,), size=True)

    # CLI wiring for --size --end and invalid argument combinations.
    log_path = tmp_path / "hb_rules.txt"
    served_path = _write_served(tmp_path / "hb_served.txt", served)
    apart_path = tmp_path / "apart.txt"
    log_path.write_text("".join(lines), encoding="utf-8")
    start_iso = _iso(START)
    end_iso = _iso(end)
    assert comparison_day.main([
        "--of", "heartbeat", "--size", "--start", start_iso, "--end", end_iso,
        "--served", str(served_path), "--apart", str(apart_path), str(log_path),
    ]) == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["counts"] and cli_out["served"] == 1000 and cli_out["held_back_compared"] == 10
    assert apart_path.read_text(encoding="utf-8") == ""

    for bad_argv in (
        ["--of", "settle", "--size", "--start", start_iso, "--served", str(served_path), str(log_path)],
        ["--of", "heartbeat", "--start", start_iso, "--end", end_iso, "--served", str(served_path), str(log_path)],
        ["--of", "heartbeat", "--size", "--start", start_iso, "--earlier", "1000", "--served", str(served_path), str(log_path)],
        ["--of", "heartbeat", "--size", "--start", end_iso, "--end", start_iso, "--served", str(served_path), str(log_path)],
    ):
        with pytest.raises(SystemExit) as bad_cli:
            comparison_day.main(bad_argv)
        assert bad_cli.value.code == 2


def test_sub_millisecond_failure_at_start_is_not_swallowed_by_baseline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failure at S+100us followed by RunningTotals.flush at S+800us floors
    at_ms to S. Because the pre-window baseline must be strictly before S, the
    failure stays in wrong for both a 24-hour day and a heartbeat size."""
    s_iso = "2026-12-28T10:30:00Z"
    s_ms = comparison_day.milliseconds(s_iso)
    s_ns = s_ms * 1_000_000
    day_end = s_ms + DAY
    size_end = s_ms + 6 * HOUR

    # Drive real RunningTotals.flush with a pinned clock at S+800us to confirm
    # at_ms floors to S.
    emitted: list[str] = []
    monkeypatch.setattr(shape_counts, "emit", lambda text: emitted.append(text) or len(text))
    monkeypatch.setattr(shape_counts.time, "time_ns", lambda: s_ns + 800_000)
    tally = shape_counts.RunningTotals("heartbeat_rules")
    tally.on = True
    tally.add("arrived")
    tally.add("failed")
    tally.flush()
    assert len(emitted) == 1
    assert f"at_ms={s_ms} " in emitted[0]
    proc = re.search(r"process=([0-9a-f]+)", emitted[0])
    assert proc is not None
    pid = proc.group(1)
    inst = f"inst-{pid}"
    flushed_at_s = f"{inst} {s_iso} {emitted[0].strip()}\n"

    # 1. With a pre-S baseline at S-1ms (failed=0) and flush at S+800us
    # (at_ms=S, failed=1): failure is reported in wrong for a 24-hour day.
    served = {inst: [s_ms + 5 * MINUTE]}
    day_lines = [
        _line(s_ms - 1, pid, of="heartbeat", same=0),
        flushed_at_s,
        *(_line(at, pid, of="heartbeat", same=1200, failed=1) for at in range(s_ms + 5 * MINUTE, day_end, 5 * MINUTE)),
        _line(day_end + MINUTE, pid, of="heartbeat", same=1200, failed=1),
    ]
    found_day, _ = comparison_day.day(day_lines, "heartbeat", s_ms, day_end, served)
    assert found_day["whole"] and not found_day["counts"], found_day
    assert found_day["wrong"] == {"failed": 1}

    # 2. Same scenario in --size mode (failure at S+100us, flushed at S+800us).
    size_hour = "2026-12-28T11"
    size_hour_ms = comparison_day.milliseconds(size_hour + ":00:00Z")
    size_lines = [
        _line(s_ms - MINUTE, pid, of="heartbeat", heartbeat_marked=50),
        (
            f"{inst} {s_iso} INFO trusted_router.services.shape_counts "
            f"metric=heartbeat_rules process={pid} last=0 at_ms={s_ms} "
            f'totals={{"arrived":51,"failed":1,"heartbeat_marked":50}}\n'
        ),
        *(
            (
                f"{inst} {_iso(at)} INFO trusted_router.services.shape_counts "
                f"metric=heartbeat_rules process={pid} last=0 at_ms={at} "
                f'totals={{"arrived":1061,"failed":1,"heartbeat_marked":1050,"same":10}} '
                f'held_back={{"same@{size_hour}":10}}\n'
            )
            if at >= size_hour_ms
            else (
                f"{inst} {_iso(at)} INFO trusted_router.services.shape_counts "
                f"metric=heartbeat_rules process={pid} last=0 at_ms={at} "
                f'totals={{"arrived":51,"failed":1,"heartbeat_marked":50}}\n'
            )
            for at in range(s_ms + 5 * MINUTE, size_end, 5 * MINUTE)
        ),
        (
            f"{inst} {_iso(size_end + MINUTE)} INFO trusted_router.services.shape_counts "
            f"metric=heartbeat_rules process={pid} last=0 at_ms={size_end + MINUTE} "
            f'totals={{"arrived":1061,"failed":1,"heartbeat_marked":1050,"same":10}} '
            f'held_back={{"same@{size_hour}":10}}\n'
        ),
    ]
    found_size, _ = comparison_day.day(size_lines, "heartbeat", s_ms, size_end, served, size=True)
    assert found_size["whole"] and not found_size["counts"], found_size
    assert found_size["wrong"] == {"failed": 1}

    # 3. Also when no line exists before S, a failure flushed at at_ms=S is not dropped.
    no_pre_lines = day_lines[1:]
    found_no_pre, _ = comparison_day.day(no_pre_lines, "heartbeat", s_ms, day_end, served)
    assert found_no_pre["whole"] and not found_no_pre["counts"], found_no_pre
    assert found_no_pre["wrong"] == {"failed": 1}

    # 4. Control: a failure flushed strictly before S (at_ms = S-1) belongs to
    # the prior window and does not spoil [S, day_end).
    pre_only_lines = [
        _line(s_ms - 1, pid, of="heartbeat", same=0, failed=1),
        _line(s_ms + MINUTE, pid, of="heartbeat", same=1, failed=1),
        *(_line(at, pid, of="heartbeat", same=1200, failed=1) for at in range(s_ms + 5 * MINUTE, day_end, 5 * MINUTE)),
        _line(day_end + MINUTE, pid, of="heartbeat", same=1200, failed=1),
    ]
    found_pre, _ = comparison_day.day(pre_only_lines, "heartbeat", s_ms, day_end, served)
    assert found_pre["whole"] and found_pre["counts"] and found_pre["wrong"] == {}, found_pre


def test_future_held_back_admission_hour_beyond_clock_skew_is_rejected() -> None:
    """Reject held_back admission hours that could not have begun by the
    snapshot timestamp beyond permitted clock skew, including crediting the
    05:00 UTC hour by 04:31:40 UTC."""
    end = START + 6 * HOUR
    # START is 2026-12-23T04:26:40Z; 05:00 UTC begins at 05:00:00Z.
    hour = "2026-12-23T05"
    hour_ms = comparison_day.milliseconds(hour + ":00:00Z")
    assert START + 5 * MINUTE == comparison_day.milliseconds("2026-12-23T04:31:40Z")

    def raw(at: int, totals: dict[str, int], held: dict[str, int] | None = None) -> str:
        tail = f" held_back={json.dumps(held, separators=(',', ':'))}" if held is not None else ""
        return (
            f"inst-a1 {_iso(at)} INFO trusted_router.services.shape_counts "
            f"metric=heartbeat_rules process=a1 last=0 at_ms={at} "
            f"totals={json.dumps(totals, separators=(',', ':'))}{tail}\n"
        )

    t0 = {"arrived": 50, "heartbeat_marked": 50}
    t1 = {"arrived": 1060, "heartbeat_marked": 1050, "same": 10}
    # Crediting 05:00 admissions at 04:31:40Z fails closed as a fault.
    future_lines = [
        raw(START - MINUTE, t0),
        raw(START + MINUTE, t0),
        *(raw(at, t1, {f"same@{hour}": 10}) for at in range(START + 5 * MINUTE, end, 5 * MINUTE)),
        raw(end + MINUTE, t1, {f"same@{hour}": 10}),
    ]
    found_future, _ = comparison_day.day(
        future_lines, "heartbeat", START, end, _served_for(future_lines, "heartbeat"), size=True,
    )
    assert not found_future["whole"] and not found_future["counts"]
    assert any("future held_back admission hour" in f for f in found_future["first_of_them"])

    # Exact clock skew boundary: hour_ms - HELD_BACK_CLOCK_SKEW_MS passes,
    # while 1 ms earlier fails closed.
    skew = comparison_day.HELD_BACK_CLOCK_SKEW_MS
    for offset, expect_whole in ((skew, True), (skew + 1, False)):
        snap_at = hour_ms - offset
        boundary_lines = [
            raw(START - MINUTE, t0),
            raw(START + MINUTE, t0),
            *(raw(at, t0) for at in range(START + 5 * MINUTE, snap_at, 5 * MINUTE)),
            raw(snap_at, t1, {f"same@{hour}": 10}),
            *(raw(at, t1, {f"same@{hour}": 10}) for at in range(hour_ms + 5 * MINUTE, end, 5 * MINUTE)),
            raw(end + MINUTE, t1, {f"same@{hour}": 10}),
        ]
        found_b, _ = comparison_day.day(
            boundary_lines, "heartbeat", START, end, _served_for(boundary_lines, "heartbeat"), size=True,
        )
        assert found_b["whole"] is expect_whole, offset
        assert found_b["counts"] is expect_whole, offset
        if not expect_whole:
            assert any("future held_back admission hour" in f for f in found_b["first_of_them"])

    # Direct surely_within_held_back defense-in-depth rejects future hours too.
    direct_lines = [
        comparison_day.Line(START + MINUTE, False, t0, "inst-a1", {}),
        comparison_day.Line(START + 5 * MINUTE, False, t1, "inst-a1", {f"same@{hour}": 10}),
    ]
    assert comparison_day.surely_within_held_back(direct_lines, START, end) == 0


def test_comparison_summary_binds_window_and_sorted_apart_sha256(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Summary JSON binds start, end, and apart_sha256 to the exact sorted
    authorization list written to --apart."""
    base = _served("a1", "heartbeat", got=1200)
    # Emit two apart lines in reverse alphabetical order.
    with_apart = [
        base[0],
        _line(START + MINUTE, "a1", of="heartbeat", same=1, decided=2),
        *(
            _line(at, "a1", of="heartbeat", same=1200, decided=2)
            for at in range(START + 5 * MINUTE, END, 5 * MINUTE)
        ),
        _line(END + MINUTE, "a1", of="heartbeat", same=1201, decided=2),
        _apart(1, "decided", "gwa-z-second", "a1", "heartbeat"),
        _apart(2, "decided", "gwa-a-first", "a1", "heartbeat"),
    ]
    served = _served_for(with_apart, "heartbeat")
    log_path = tmp_path / "hb.txt"
    served_path = _write_served(tmp_path / "served.txt", served)
    apart_path = tmp_path / "apart.txt"
    log_path.write_text("".join(with_apart), encoding="utf-8")

    code = comparison_day.main([
        "--of", "heartbeat", "--start", _iso(START), "--served", str(served_path),
        "--apart", str(apart_path), str(log_path),
    ])
    assert code == 0
    out = json.loads(capsys.readouterr().out)
    apart_bytes = apart_path.read_bytes()
    assert apart_bytes == b"gwa-a-first\ngwa-z-second\n"
    assert out["start"] == comparison_day._iso_ms(START)
    assert out["end"] == comparison_day._iso_ms(END)
    assert out["apart"] == 2
    assert out["apart_sha256"] == hashlib.sha256(apart_bytes).hexdigest()


def test_size_guards_held_back_admission_cutoff_by_clock_skew() -> None:
    """An admission hour counts towards step 12's held-back reference minimum
    only when it begins at least HELD_BACK_CLOCK_SKEW_MS after S, so a stream
    admitted before S on a fast clock cannot satisfy the reference minimum."""
    s_11 = comparison_day.milliseconds("2026-12-28T11:00:00Z")
    e_17 = comparison_day.milliseconds("2026-12-28T17:00:00Z")
    hour_11 = "2026-12-28T11"
    hour_12 = "2026-12-28T12"

    # With S at 11:00 UTC, 10 heartbeats from the 11:00 bucket (which can hold
    # a stream admitted at 10:59:45 on a clock 30 seconds fast) earn 0 credit.
    lines_11 = _hb_size_lines(start=s_11, end=e_17, served_delta=1000, held_same_delta=10, held_hour=hour_11)
    found_11, _ = comparison_day.day(
        lines_11, "heartbeat", s_11, e_17, {"inst-a1": [s_11 + 5 * MINUTE]}, size=True,
    )
    assert found_11["whole"] is True and found_11["counts"] is False
    assert found_11["served"] == 1000
    assert found_11["held_back_compared"] == 0
    assert found_11["held_back_ends"] == {}

    # Direct surely_within_held_back also excludes the unguarded 11:00 bucket.
    t0 = {"arrived": 50, "heartbeat_marked": 50}
    t1 = {"arrived": 1060, "heartbeat_marked": 1050, "same": 10}
    direct_lines = [
        comparison_day.Line(s_11 + MINUTE, False, t0, "inst-a1", {}),
        comparison_day.Line(s_11 + 5 * MINUTE, False, t1, "inst-a1", {f"same@{hour_11}": 10}),
    ]
    assert comparison_day.surely_within_held_back(direct_lines, s_11, e_17) == 0

    # 1 ms short of HELD_BACK_CLOCK_SKEW_MS before 11:00 UTC still excludes 11:00.
    s_short = s_11 - comparison_day.HELD_BACK_CLOCK_SKEW_MS + 1
    lines_short = _hb_size_lines(start=s_short, end=e_17, served_delta=1000, held_same_delta=10, held_hour=hour_11)
    found_short, _ = comparison_day.day(
        lines_short, "heartbeat", s_short, e_17, {"inst-a1": [s_short + 5 * MINUTE]}, size=True,
    )
    assert found_short["whole"] is True and found_short["counts"] is False
    assert found_short["held_back_compared"] == 0
    assert found_short["held_back_ends"] == {}

    # Exact boundary: S = 11:00 UTC minus HELD_BACK_CLOCK_SKEW_MS includes 11:00.
    s_exact = s_11 - comparison_day.HELD_BACK_CLOCK_SKEW_MS
    lines_exact = _hb_size_lines(start=s_exact, end=e_17, served_delta=1000, held_same_delta=10, held_hour=hour_11)
    found_exact, _ = comparison_day.day(
        lines_exact, "heartbeat", s_exact, e_17, {"inst-a1": [s_exact + 5 * MINUTE]}, size=True,
    )
    assert found_exact["whole"] is True and found_exact["counts"] is True
    assert found_exact["held_back_compared"] == 10
    assert found_exact["held_back_ends"] == {"same": 10}

    # With S at 11:00 UTC, the 12:00 bucket begins well past the skew guard and counts.
    lines_12 = _hb_size_lines(start=s_11, end=e_17, served_delta=1000, held_same_delta=10, held_hour=hour_12)
    found_12, _ = comparison_day.day(
        lines_12, "heartbeat", s_11, e_17, {"inst-a1": [s_11 + 5 * MINUTE]}, size=True,
    )
    assert found_12["whole"] is True and found_12["counts"] is True
    assert found_12["held_back_compared"] == 10
    assert found_12["held_back_ends"] == {"same": 10}


def test_boundary_precision_finer_than_milliseconds_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """--start and --end refuse sub-millisecond fractional timestamps with
    BOUNDARY_PRECISION_ERROR while accepting whole-millisecond boundaries and
    keeping microsecond support in log and --served timestamps."""
    end = START + 6 * HOUR
    lines = _hb_size_lines(start=START, end=end, served_delta=1000, held_same_delta=10)
    log_path = tmp_path / "hb.log"
    served_path = _write_served(tmp_path / "hb.served", _served_for(lines, "heartbeat"))
    log_path.write_text("".join(lines), encoding="utf-8")

    for bad_start, bad_end in (
        ("2026-12-28T10:30:00Z", "2026-12-28T16:30:00.123456Z"),
        ("2026-12-28T10:30:00Z", "2026-12-28T16:30:00.1234Z"),
        ("2026-12-28T10:30:00Z", "2026-12-28T16:30:00.123000001Z"),
        ("2026-12-28T10:30:00.000000001Z", "2026-12-28T16:30:00Z"),
    ):
        with pytest.raises(SystemExit) as exc:
            comparison_day.main([
                "--of", "heartbeat", "--size",
                "--start", bad_start, "--end", bad_end,
                "--served", str(served_path), str(log_path),
            ])
        assert exc.value.code == 2
        assert comparison_day.BOUNDARY_PRECISION_ERROR in capsys.readouterr().err

    assert comparison_day.boundary_milliseconds("2026-12-28T16:30:00.123Z") == comparison_day.milliseconds("2026-12-28T16:30:00.123Z")
    assert comparison_day.boundary_milliseconds("2026-12-28T16:30:00.123000Z") == comparison_day.milliseconds("2026-12-28T16:30:00.123Z")
    assert comparison_day.boundary_milliseconds("2026-12-28T16:30:00.123000000Z") == comparison_day.milliseconds("2026-12-28T16:30:00.123Z")
    assert comparison_day.boundary_milliseconds("2026-12-28T16:30:00Z") == comparison_day.milliseconds("2026-12-28T16:30:00Z")
    assert comparison_day.milliseconds("2026-12-28T16:30:00.123456Z") == comparison_day.milliseconds("2026-12-28T16:30:00.123Z")

    for bad_syntax in (
        "2026-12-28T16:30:00.1230000000Z",
        "2026-12-28 16:30:00Z",
        "2026-12-28t16:30:00Z",
        "2026-12-28T16:30:00z",
        "2026-12-28T16:30:00,123Z",
        "2026-12-28T16:30Z",
    ):
        with pytest.raises(SystemExit) as exc:
            comparison_day.main([
                "--of", "heartbeat", "--size",
                "--start", "2026-12-28T10:30:00Z", "--end", bad_syntax,
                "--served", str(served_path), str(log_path),
            ])
        assert exc.value.code == 2
        assert "not an RFC 3339 time" in capsys.readouterr().err


def test_edge_heartbeat_requires_exact_go_record_format() -> None:
    """The edge heartbeat reader accepts only records shaped as the pinned Go
    writer emits them: 16 lowercase hex process id, mandatory held_back={},
    and full difference lines with sequence and verdict fields."""
    inv_a = _inv(HB_PROC_A)
    start_a = _systemd_start(START - HOUR, HB_PROC_A, "node-a")
    clean_totals = _served(HB_PROC_A, "edge_heartbeat", got=1200, instance="node-a", held_back={})
    clean = [start_a, *clean_totals]
    clean_served = {"node-a": [START + MINUTE]}
    assert _day(clean, "edge_heartbeat", served=clean_served)["counts"]

    # A final last=1 report missing held_back={} cannot close a clean day.
    missing_hb_last = [
        start_a,
        *clean_totals[:-1],
        (
            f"node-a\t{_iso(END + MINUTE)}\t{inv_a}\t\tfastpath edge heartbeats total: "
            f'metric=edge_heartbeats process={HB_PROC_A} last=1 at_ms={END + MINUTE} '
            'totals={"arrived":1200,"same":1200}\n'
        ),
    ]
    res_missing_hb = _day(missing_hb_last, "edge_heartbeat", served=clean_served)
    assert not res_missing_hb["whole"] and not res_missing_hb["counts"]
    assert any("missing held_back={}" in f for f in res_missing_hb["first_of_them"]), res_missing_hb

    # Whitespace inside held_back braces is also refused for edge_heartbeat.
    spaced_hb = [
        start_a,
        *(line.replace("held_back={}", "held_back={ }") if i == 1 else line for i, line in enumerate(clean_totals)),
    ]
    res_spaced = _day(spaced_hb, "edge_heartbeat", served=clean_served)
    assert not res_spaced["whole"] and not res_spaced["counts"]
    assert any("invalid held_back" in f for f in res_spaced["first_of_them"]), res_spaced

    # Non-16-hex process IDs (such as a1, 15 chars, 17 chars, or uppercase) fail closed.
    for bad_proc in ("a1", "0123456789abcde", "0123456789abcdef0", "0123456789ABCDEF"):
        bad_proc_lines = [start_a, *(line.replace(f"process={HB_PROC_A}", f"process={bad_proc}") for line in clean_totals)]
        res_proc = _day(bad_proc_lines, "edge_heartbeat", served=clean_served)
        assert not res_proc["whole"] and not res_proc["counts"], bad_proc
        assert res_proc["first_of_them"], bad_proc

    # Incomplete or malformed fastpath.heartbeat_differs lines fail closed even
    # when timestamped outside the day, and still count as differences.
    bad_diffs = [
        "fastpath.heartbeat_differs authorization_id=x",
        "fastpath.heartbeat_differs authorization_id=x seq=1",
        "fastpath.heartbeat_differs authorization_id=x what=accept_vs_refuse edge_status=200 edge_reason=accepted python_status=409 python_reason=already_terminal trace=-",
        "fastpath.heartbeat_differs authorization_id=x seq=1 what=answer edge_status=200 edge_reason=accepted python_status=409 python_reason=already_terminal trace=-",
        "fastpath.heartbeat_differs authorization_id=x seq=1 what=accept_vs_refuse edge_status=99 edge_reason=accepted python_status=409 python_reason=already_terminal trace=-",
        "fastpath.heartbeat_differs authorization_id=x seq=1 what=accept_vs_refuse edge_status=200 edge_reason=accepted python_status=409 trace=-",
        "fastpath.heartbeat_differs authorization_id=x seq=1 what=accept_vs_refuse edge_status=200 edge_reason=accepted python_status=409 python_reason=already_terminal",
        "fastpath.heartbeat_differs authorization_id=x seq=1 what=accept_vs_refuse edge_status=200 edge_reason=accepted python_status=409 python_reason=already_terminal trace=short",
        "fastpath.heartbeat_differs authorization_id=x seq=1 what=accept_vs_refuse edge_status=200 edge_reason=accepted python_status=409 python_reason=already_terminal trace=- extra=1",
    ]
    for payload in bad_diffs:
        bad_diff_line = f"node-a\t{_iso(END + 5 * MINUTE)}\t{inv_a}\t\t{payload}\n"
        res_diff = _day([*clean, bad_diff_line], "edge_heartbeat", served=clean_served)
        assert not res_diff["whole"] and not res_diff["counts"], payload
        assert any("malformed fastpath.heartbeat_differs line" in f for f in res_diff["first_of_them"]), (payload, res_diff)
        assert res_diff["wrong"] == {"differs": 1}, payload

    # Valid pinned Go diff lines (with "-", 32-hex trace, or reread=failed) parse
    # cleanly without malformed faults; outside-day lines do not spoil the day,
    # while an in-day line fails with differs=1 and whole=True.
    valid_post_diffs = [
        f"node-a\t{_iso(END + 5 * MINUTE)}\t{inv_a}\t\tfastpath.heartbeat_differs authorization_id=gwa-1 seq=2 what=accept_vs_refuse edge_status=200 edge_reason=accepted python_status=409 python_reason=already_terminal trace=-\n",
        f"node-a\t{_iso(END + 6 * MINUTE)}\t{inv_a}\t\tfastpath.heartbeat_differs authorization_id=gwa-2 seq=0 what=running_micro edge_status=200 edge_reason=accepted python_status=200 python_reason=accepted trace=0123456789abcdef0123456789abcdef reread=failed\n",
    ]
    res_post_valid = _day([*clean, *valid_post_diffs], "edge_heartbeat", served=clean_served)
    assert res_post_valid["whole"] and res_post_valid["counts"] and res_post_valid["wrong"] == {}

    valid_in_day = (
        f"node-a\t{_iso(START + 5 * MINUTE)}\t{inv_a}\t\tfastpath.heartbeat_differs authorization_id=gwa-3 seq=-1 "
        "what=refusal_reason edge_status=409 edge_reason=endpoint_mismatch python_status=409 "
        "python_reason=out_of_cohort trace=0123456789abcdef0123456789abcdef reread=failed\n"
    )
    res_in_valid = _day([*clean, valid_in_day], "edge_heartbeat", served=clean_served)
    assert res_in_valid["whole"] and not res_in_valid["counts"] and res_in_valid["wrong"] == {"differs": 1}


def test_optional_held_back_snapshots_sort_without_type_error() -> None:
    """Two otherwise identical snapshots, one with held_back={} and one without,
    must sort without TypeError on heartbeat, settle, and edge_heartbeat."""
    for of in ("heartbeat", "settle"):
        with_hb = _served("a1", of, got=1200, instance="inst-a1", held_back={})
        without_hb = _served("a1", of, got=1200, instance="inst-a1", held_back=None)
        combined = [*with_hb, *without_hb]
        res = _day(combined, of, served={"inst-a1": [START + MINUTE]})
        assert res["whole"] and res["counts"], (of, res)
        assert res["ends"] == {"same": 1200}, of

    # On edge_heartbeat, the same pair must not raise TypeError either; it must
    # cleanly reject the line missing held_back={}.
    start_a = _systemd_start(START - HOUR, HB_PROC_A, "node-a")
    hb_with = _served(HB_PROC_A, "edge_heartbeat", got=1200, instance="node-a", held_back={})
    hb_missing = hb_with[1].replace(" held_back={}", "")
    res_edge = _day([start_a, *hb_with, hb_missing], "edge_heartbeat", served={"node-a": [START + MINUTE]})
    assert not res_edge["whole"] and not res_edge["counts"]
    assert any("missing held_back={}" in f for f in res_edge["first_of_them"]), res_edge


def test_replacement_idle_process_cannot_conceal_missing_process() -> None:
    """A replacement process reporting totals={} held_back={} cannot cover an
    earlier served request from a process that died before its first report;
    the missing process counts as a forced stop requiring explanation by
    node and invocation id."""
    node_a = [
        _systemd_start(START - HOUR, HB_PROC_A, "node-a"),
        *_served(HB_PROC_A, "edge_heartbeat", got=1200, instance="node-a", held_back={}),
    ]
    dead_inv = _inv("dead-idle-1")
    dead_key = f"node-b/{dead_inv}"
    # Node B starts, serves at START + 1 min, dies before its first report, and
    # its replacement starts at START + 90 s and reports totals={} held_back={}.
    idle_b = [
        _systemd_start(START, dead_inv, "node-b"),
        _systemd_start(START + 90_000, HB_PROC_B, "node-b"),
        *(
            _line(at, HB_PROC_B, of="edge_heartbeat", instance="node-b", held_back={})
            for at in (START + 2 * MINUTE, *range(START + 7 * MINUTE, END, 5 * MINUTE), END + MINUTE)
        ),
    ]
    served = {"node-a": [START + MINUTE], "node-b": [START + MINUTE]}
    found = _day([*node_a, *idle_b], "edge_heartbeat", served=served)
    assert not found["whole"] and not found["counts"]
    assert found["ended_by_force"] == {dead_key: START + MINUTE}
    assert found["unexplained"] == [dead_key]
    assert found["first_of_them"] == [f"instance node-b process {dead_inv} served at {START + MINUTE} with no totals line"]

    # Naming only the node does not clear the missing process; naming node and
    # invocation id clears it while still counting it toward the five-stop limit.
    bare_node = _day([*node_a, *idle_b], "edge_heartbeat", explained=("node-b",), served=served)
    assert not bare_node["whole"] and not bare_node["counts"]
    assert bare_node["unexplained"] == [dead_key]

    explained = _day([*node_a, *idle_b], "edge_heartbeat", explained=(dead_key,), served=served)
    assert explained["whole"] and explained["counts"]
    assert explained["ended_by_force"] == {dead_key: START + MINUTE}
    assert explained["unexplained"] == []

    # Six such idle replacements across nodes exceed the five-stop limit even when all explained.
    six_idle_lines = list(node_a)
    six_served = {"node-a": [START + MINUTE]}
    six_names: list[str] = []
    for idx in range(6):
        inst = f"node-b{idx}"
        dead_i = _inv(f"dead-six-{idx}")
        proc = f"{idx + 10:016x}"
        six_names.append(f"{inst}/{dead_i}")
        six_served[inst] = [START + MINUTE]
        six_idle_lines.append(_systemd_start(START, dead_i, inst))
        six_idle_lines.append(_systemd_start(START + 90_000, proc, inst))
        six_idle_lines.extend(
            _line(at, proc, of="edge_heartbeat", instance=inst, held_back={})
            for at in (START + 2 * MINUTE, *range(START + 7 * MINUTE, END, 5 * MINUTE), END + MINUTE)
        )
    six_res = _day(six_idle_lines, "edge_heartbeat", explained=tuple(six_names), served=six_served)
    assert not six_res["whole"] and not six_res["counts"]
    assert six_res["first_of_them"] == ["6 processes were ended by force, more than 5"]

    # Even if the replacement later serves a request of its own within ten
    # minutes, the earlier dead process still requires explanation.
    later_busy_b = [
        _systemd_start(START, dead_inv, "node-b"),
        _systemd_start(START + 90_000, HB_PROC_B, "node-b"),
        _line(START + 2 * MINUTE, HB_PROC_B, of="edge_heartbeat", instance="node-b", held_back={}),
        *(
            _line(at, HB_PROC_B, of="edge_heartbeat", instance="node-b", held_back={}, same=1)
            for at in (START + 6 * MINUTE, *range(START + 11 * MINUTE, END, 5 * MINUTE), END + MINUTE)
        ),
    ]
    res_later = _day(
        [*node_a, *later_busy_b],
        "edge_heartbeat",
        served={"node-a": [START + MINUTE], "node-b": [START + MINUTE, START + 5 * MINUTE]},
    )
    assert not res_later["whole"] and not res_later["counts"]
    assert res_later["ended_by_force"] == {dead_key: START + MINUTE}
    assert res_later["unexplained"] == [dead_key]

    # An idle carryover process from before the day (zero arrivals during the
    # day) also cannot cover a served request in the day.
    carryover_idle_b = [
        _systemd_start(START - HOUR, HB_PROC_C, "node-b"),
        *(
            _line(at, HB_PROC_C, of="edge_heartbeat", instance="node-b", held_back={}, same=50)
            for at in (START - MINUTE, START + 2 * MINUTE, *range(START + 7 * MINUTE, END, 5 * MINUTE), END + MINUTE)
        ),
    ]
    res_carryover = _day([*node_a, *carryover_idle_b], "edge_heartbeat", served=served)
    assert not res_carryover["whole"] and not res_carryover["counts"]
    assert any("served at least 1 sampled requests" in f for f in res_carryover["first_of_them"]), res_carryover

    # Control: a process that flushes totals={} at the exact same millisecond as
    # t and then reports arrived=1 a minute later covers t cleanly.
    same_ms_b = [
        _systemd_start(START + 30_000, HB_PROC_D, "node-b"),
        _line(START + MINUTE, HB_PROC_D, of="edge_heartbeat", instance="node-b", held_back={}),
        *(
            _line(at, HB_PROC_D, of="edge_heartbeat", instance="node-b", held_back={}, same=1)
            for at in (START + 2 * MINUTE, *range(START + 7 * MINUTE, END, 5 * MINUTE), END + MINUTE)
        ),
    ]
    res_same_ms = _day([*node_a, *same_ms_b], "edge_heartbeat", served=served)
    assert res_same_ms["whole"] and res_same_ms["counts"]
    assert res_same_ms["ended_by_force"] == {}


def test_busy_replacement_cannot_conceal_missing_process() -> None:
    """A busy replacement process cannot conceal a process that served a
    sampled request and died before reporting. Both edge_heartbeat and settle
    tie sampled requests to systemd invocation lives."""
    noon = START + 12 * HOUR
    inv1 = _inv("busy-dead-1")
    inv2 = _inv("busy-repl-2")
    p2 = "2222222222222222"
    q2 = "3333333333333333"
    node_a = [
        _systemd_start(START - HOUR, HB_PROC_A, "node-a"),
        *_served(HB_PROC_A, "edge_heartbeat", got=1200, instance="node-a", held_back={}),
    ]
    served = {
        "node-a": [START + MINUTE],
        "node-b": [noon, noon + 40_000],
    }

    for replacement_same in (1, 50):
        # Pass totals (p2) and heartbeat totals (q2) have distinct Go hex ids
        # and share systemd invocation id inv2.
        node_b = [
            _systemd_start(noon - 5_000, inv1, "node-b"),
            _systemd_start(noon + 25_000, inv2, "node-b"),
            _pass_line(noon + 25_000, p2, instance="node-b", invocation=inv2),
            _line(noon + 75_000, q2, of="edge_heartbeat", instance="node-b", held_back={}, invocation=inv2, same=replacement_same),
            *(
                _line(at, q2, of="edge_heartbeat", instance="node-b", held_back={}, invocation=inv2, same=replacement_same)
                for at in range(noon + 5 * MINUTE, END, 5 * MINUTE)
            ),
            _line(END + MINUTE, q2, of="edge_heartbeat", instance="node-b", held_back={}, invocation=inv2, same=replacement_same),
        ]
        found = _day([*node_a, *node_b], "edge_heartbeat", served=served)
        assert not found["whole"] and not found["counts"], replacement_same
        assert found["ended_by_force"] == {f"node-b/{inv1}": noon}
        assert found["unexplained"] == [f"node-b/{inv1}"]
        assert found["first_of_them"] == [f"instance node-b process {inv1} served at {noon} with no totals line"]

        bare = _day([*node_a, *node_b], "edge_heartbeat", explained=("node-b",), served=served)
        assert not bare["whole"] and not bare["counts"]
        assert bare["unexplained"] == [f"node-b/{inv1}"]

        explained = _day([*node_a, *node_b], "edge_heartbeat", explained=(f"node-b/{inv1}",), served=served)
        assert explained["whole"] and explained["counts"]
        assert explained["ended_by_force"] == {f"node-b/{inv1}": noon}
        assert explained["unexplained"] == []

    # Missing the dead process's start line fails closed and cannot be cleared.
    no_p1_start = [
        _systemd_start(noon + 25_000, inv2, "node-b"),
        _line(noon + 75_000, q2, of="edge_heartbeat", instance="node-b", held_back={}, invocation=inv2, same=1),
        *(
            _line(at, q2, of="edge_heartbeat", instance="node-b", held_back={}, invocation=inv2, same=1)
            for at in range(noon + 5 * MINUTE, END, 5 * MINUTE)
        ),
        _line(END + MINUTE, q2, of="edge_heartbeat", instance="node-b", held_back={}, invocation=inv2, same=1),
    ]
    missing_start = _day([*node_a, *no_p1_start], "edge_heartbeat", explained=("node-b", f"node-b/{inv1}"), served=served)
    assert not missing_start["whole"] and not missing_start["counts"]
    assert any("with no process start line" in fault for fault in missing_start["first_of_them"])

    # Settle with systemd invocation ids catches the same busy-replacement case.
    settle_a = [
        _systemd_start(START - HOUR, HB_PROC_A, "node-a"),
        *_served(HB_PROC_A, "settle", got=1200, instance="node-a", invocation=HB_PROC_A),
    ]
    settle_b = [
        _systemd_start(noon - 5_000, inv1, "node-b"),
        _systemd_start(noon + 25_000, inv2, "node-b"),
        _line(noon + 75_000, p2, of="settle", instance="node-b", invocation=inv2, same=1),
        *(_line(at, p2, of="settle", instance="node-b", invocation=inv2, same=1) for at in range(noon + 5 * MINUTE, END, 5 * MINUTE)),
        _line(END + MINUTE, p2, of="settle", instance="node-b", invocation=inv2, same=1),
    ]
    settle_found = _day([*settle_a, *settle_b], "settle", served=served)
    assert not settle_found["whole"] and not settle_found["counts"]
    assert settle_found["ended_by_force"] == {f"node-b/{inv1}": noon}
    assert settle_found["unexplained"] == [f"node-b/{inv1}"]


def test_six_crashes_on_one_node_fail_even_when_all_explained() -> None:
    """Six crashes before first report on a single node, separated by clean
    restarts, produce six distinct forced-stop entries and fail section 8.1's
    five-process limit even when every process is explained."""
    node_a = [
        _systemd_start(START - HOUR, HB_PROC_A, "node-a"),
        *_served(HB_PROC_A, "edge_heartbeat", got=1200, instance="node-a", held_back={}),
    ]

    def build_crashes(count: int) -> tuple[list[str], dict[str, list[int]], list[str]]:
        lines = list(node_a)
        node_b_served: list[int] = []
        dead_keys: list[str] = []
        for idx in range(count):
            base_t = START + (idx + 1) * HOUR
            dead_inv = _inv(f"crash-dead-{idx}")
            clean_inv = _inv(f"crash-clean-{idx}")
            clean_pass_id = f"bb{idx:014x}"
            clean_hb_id = f"cc{idx:014x}"
            dead_keys.append(f"node-b/{dead_inv}")
            lines.append(_systemd_start(base_t, dead_inv, "node-b"))
            node_b_served.append(base_t + 10_000)
            # Independently observed clean restart between crashes.
            restart_t = base_t + 2 * MINUTE
            end_t = base_t + 5 * MINUTE
            lines.extend([
                _systemd_start(restart_t, clean_inv, "node-b"),
                _pass_line(restart_t, clean_pass_id, instance="node-b", invocation=clean_inv, passes=0),
                _line(restart_t + MINUTE, clean_hb_id, of="edge_heartbeat", instance="node-b", held_back={}, invocation=clean_inv, same=5),
                _line(end_t, clean_hb_id, last=1, of="edge_heartbeat", instance="node-b", held_back={}, invocation=clean_inv, same=6),
                _pass_line(end_t, clean_pass_id, started_ms=restart_t, last=1, instance="node-b", invocation=clean_inv, passes=6),
            ])
            node_b_served.append(restart_t + 30_000)
        return lines, {"node-a": [START + MINUTE], "node-b": node_b_served}, dead_keys

    six_lines, six_served, six_keys = build_crashes(6)
    unexplained = _day(six_lines, "edge_heartbeat", served=six_served)
    assert not unexplained["whole"] and not unexplained["counts"]
    assert set(unexplained["ended_by_force"]) == set(six_keys)
    assert unexplained["unexplained"] == sorted(six_keys)

    # One --explained node-b clears none of the six processes.
    bare_node = _day(six_lines, "edge_heartbeat", explained=("node-b",), served=six_served)
    assert not bare_node["whole"] and not bare_node["counts"]
    assert bare_node["unexplained"] == sorted(six_keys)

    # Explaining all six processes still fails the limit of five.
    all_six = _day(six_lines, "edge_heartbeat", explained=tuple(six_keys), served=six_served)
    assert not all_six["whole"] and not all_six["counts"]
    assert all_six["unexplained"] == []
    assert all_six["first_of_them"] == ["6 processes were ended by force, more than 5"]

    # Control: five crashes on one node pass only when all five are explained.
    five_lines, five_served, five_keys = build_crashes(5)
    four_of_five = _day(five_lines, "edge_heartbeat", explained=tuple(five_keys[:4]), served=five_served)
    assert not four_of_five["whole"] and not four_of_five["counts"]
    assert four_of_five["unexplained"] == [five_keys[4]]

    all_five = _day(five_lines, "edge_heartbeat", explained=tuple(five_keys), served=five_served)
    assert all_five["whole"] and all_five["counts"]
    assert len(all_five["ended_by_force"]) == 5 and all_five["unexplained"] == []


def test_partial_day_and_uncovered_process_lifetimes_fail() -> None:
    """The day is whole only when reports cover the full [S, E) window and
    each process that ran in [S, E) reports within ten minutes of its start
    (or S), has no gap above ten minutes, and reports within ten minutes of
    its end (or E)."""
    # Exact finding case: only the last five minutes of both files, with an
    # initial empty snapshot, 1,200 clean comparisons, a sampled success, and
    # a balanced closing snapshot.
    for of in ("edge_heartbeat", "settle", "heartbeat"):
        proc = HB_PROC_A if of == "edge_heartbeat" else "a1"
        last_five_totals = [
            _line(END - 5 * MINUTE, proc, of=of, instance="node-a"),
            _line(END - MINUTE, proc, of=of, instance="node-a", same=1200),
            _line(END, proc, of=of, instance="node-a", same=1200),
        ]
        served = {"node-a": [END - 3 * MINUTE]}
        if of == "edge_heartbeat":
            for started_at in (END - 5 * MINUTE, START - HOUR):
                lines = [_systemd_start(started_at, proc, "node-a"), *last_five_totals]
                found = _day(lines, of, served=served)
                assert not found["whole"] and not found["counts"], (of, started_at)
                assert any("no totals line reported from" in f for f in found["first_of_them"]), found
        else:
            found = _day(last_five_totals, of, served=served)
            assert not found["whole"] and not found["counts"], of
            assert any("no totals line reported from" in f for f in found["first_of_them"]), found

    # First five minutes only (closed with last=1 at START + 5m) also fails.
    first_five = [
        _systemd_start(START, HB_PROC_A, "node-a"),
        _line(START, HB_PROC_A, of="edge_heartbeat", instance="node-a", held_back={}),
        _line(START + 4 * MINUTE, HB_PROC_A, of="edge_heartbeat", instance="node-a", held_back={}, same=1200),
        _line(START + 5 * MINUTE, HB_PROC_A, last=1, of="edge_heartbeat", instance="node-a", held_back={}, same=1200),
        _pass_line(START + 5 * MINUTE, HB_PROC_A, started_ms=START, last=1, instance="node-a", passes=1200),
    ]
    res_first_five = _day(first_five, "edge_heartbeat", served={"node-a": [START + 2 * MINUTE]})
    assert not res_first_five["whole"] and not res_first_five["counts"]
    assert any(f"no totals line reported from {START + 5 * MINUTE} to {END}" in f for f in res_first_five["first_of_them"])

    # Mid-day 15-minute blackout between two clean processes fails.
    mid = START + 12 * HOUR
    gap_lines = [
        _systemd_start(START - HOUR, HB_PROC_A, "node-a"),
        _line(START - MINUTE, HB_PROC_A, of="edge_heartbeat", instance="node-a", held_back={}),
        *(
            _line(at, HB_PROC_A, of="edge_heartbeat", instance="node-a", held_back={}, same=600)
            for at in range(START + 5 * MINUTE, mid, 5 * MINUTE)
        ),
        _line(mid, HB_PROC_A, last=1, of="edge_heartbeat", instance="node-a", held_back={}, same=600),
        _pass_line(mid, HB_PROC_A, started_ms=START - HOUR, last=1, instance="node-a", passes=600),
        _systemd_start(mid + 15 * MINUTE, HB_PROC_B, "node-a"),
        _line(mid + 15 * MINUTE, HB_PROC_B, of="edge_heartbeat", instance="node-a", held_back={}),
        *(
            _line(at, HB_PROC_B, of="edge_heartbeat", instance="node-a", held_back={}, same=600)
            for at in range(mid + 20 * MINUTE, END, 5 * MINUTE)
        ),
        _line(END + MINUTE, HB_PROC_B, of="edge_heartbeat", instance="node-a", held_back={}, same=601),
    ]
    res_gap = _day(gap_lines, "edge_heartbeat", served={"node-a": [START + 10 * MINUTE, mid + 25 * MINUTE]})
    assert not res_gap["whole"] and not res_gap["counts"]
    assert any(f"no totals line reported from {mid} to {mid + 15 * MINUTE}" in f for f in res_gap["first_of_them"])

    # Per-process start, carryover, and end bounds while node-a covers the full day.
    node_a = [
        _systemd_start(START - HOUR, HB_PROC_A, "node-a"),
        *_served(HB_PROC_A, "edge_heartbeat", got=1200, instance="node-a", held_back={}),
    ]
    base_served = {"node-a": [START + MINUTE]}
    proc_start = START + HOUR

    # Report at start + 10m passes; start + 10m + 1ms fails.
    exact_start_b = [
        _systemd_start(proc_start, HB_PROC_B, "node-b"),
        _line(proc_start + 10 * MINUTE, HB_PROC_B, last=1, of="edge_heartbeat", instance="node-b", held_back={}, same=2),
        _pass_line(proc_start + 10 * MINUTE, HB_PROC_B, started_ms=proc_start, last=1, instance="node-b", passes=2),
    ]
    assert _day([*node_a, *exact_start_b], "edge_heartbeat", served=base_served)["counts"]

    late_start_b = [
        _systemd_start(proc_start, HB_PROC_B, "node-b"),
        _line(proc_start + 10 * MINUTE + 1, HB_PROC_B, last=1, of="edge_heartbeat", instance="node-b", held_back={}, same=2),
        _pass_line(proc_start + 10 * MINUTE + 1, HB_PROC_B, started_ms=proc_start, last=1, instance="node-b", passes=2),
    ]
    res_late_start = _day([*node_a, *late_start_b], "edge_heartbeat", served=base_served)
    assert not res_late_start["whole"] and not res_late_start["counts"]
    assert any("has no report within 600000 ms" in f for f in res_late_start["first_of_them"])

    # Carryover process started before S - 10m with no pre-S baseline report fails.
    missing_pre_b = [
        _systemd_start(START - HOUR, HB_PROC_C, "node-b"),
        _line(START + 2 * MINUTE, HB_PROC_C, last=1, of="edge_heartbeat", instance="node-b", held_back={}, same=5),
        _pass_line(START + 2 * MINUTE, HB_PROC_C, started_ms=START - HOUR, last=1, instance="node-b", passes=5),
    ]
    res_missing_pre = _day([*node_a, *missing_pre_b], "edge_heartbeat", served=base_served)
    assert not res_missing_pre["whole"] and not res_missing_pre["counts"]
    assert any("with no report before" in f for f in res_missing_pre["first_of_them"])

    # Process whose totals stop more than 10m before its pass-total end fails
    # both for last=1 and for an explained forced stop.
    early_last_b = [
        _systemd_start(proc_start, HB_PROC_D, "node-b"),
        _line(proc_start + 2 * MINUTE, HB_PROC_D, last=1, of="edge_heartbeat", instance="node-b", held_back={}, same=2),
        _pass_line(proc_start + 13 * MINUTE, HB_PROC_D, started_ms=proc_start, last=1, instance="node-b", passes=2),
    ]
    res_early_last = _day([*node_a, *early_last_b], "edge_heartbeat", served=base_served)
    assert not res_early_last["whole"] and not res_early_last["counts"]
    assert any("has no report within 600000 ms" in f for f in res_early_last["first_of_them"])

    silent_forced_b = [
        _systemd_start(proc_start, HB_PROC_D, "node-b"),
        _line(proc_start + 2 * MINUTE, HB_PROC_D, last=0, of="edge_heartbeat", instance="node-b", held_back={}, same=2),
        _pass_line(proc_start + 13 * MINUTE, HB_PROC_D, started_ms=proc_start, last=0, instance="node-b", passes=2),
    ]
    res_silent_forced = _day(
        [*node_a, *silent_forced_b],
        "edge_heartbeat",
        explained=(f"node-b/{_inv(HB_PROC_D)}",),
        served=base_served,
    )
    assert not res_silent_forced["whole"] and not res_silent_forced["counts"]
    assert any("went silent from" in f for f in res_silent_forced["first_of_them"])


def test_impossible_go_counts_above_int64_and_open_last_report_fail() -> None:
    """Counts above Go's int64 range are refused, and any last=1 report whose
    arrivals have not all ended fails because the pinned Go writers wait for
    every arrival to end before snapshotting last=1."""
    over_int64 = comparison_day.INT64_MAX + 1
    assert over_int64 == 9_223_372_036_854_775_808

    # Counts exceeding int64 (2**63) are refused on edge_heartbeat and settle,
    # while exact INT64_MAX (2**63 - 1) is accepted.
    for of in ("edge_heartbeat", "settle"):
        proc = HB_PROC_A if of == "edge_heartbeat" else "a1"
        starts = [_systemd_start(START - HOUR, proc, "node-a")] if of == "edge_heartbeat" else []
        overflow_lines = [
            *starts,
            _line(START - MINUTE, proc, of=of, instance="node-a"),
            _line(START + MINUTE, proc, of=of, instance="node-a"),
            *(
                _line(at, proc, of=of, instance="node-a", same=over_int64)
                for at in range(START + 5 * MINUTE, END, 5 * MINUTE)
            ),
            _line(END + MINUTE, proc, of=of, instance="node-a", same=over_int64),
        ]
        res_over = _day(overflow_lines, of, served={"node-a": [START + MINUTE]})
        assert not res_over["whole"] and not res_over["counts"], of
        assert res_over["compared"] == 0, of
        assert any("exceeds int64 range" in f for f in res_over["first_of_them"]), res_over

        max_ok_lines = [
            *starts,
            _line(START - MINUTE, proc, of=of, instance="node-a"),
            _line(START + MINUTE, proc, of=of, instance="node-a"),
            *(
                _line(at, proc, of=of, instance="node-a", same=comparison_day.INT64_MAX)
                for at in range(START + 5 * MINUTE, END, 5 * MINUTE)
            ),
            _line(END + MINUTE, proc, of=of, instance="node-a", same=comparison_day.INT64_MAX),
        ]
        res_max = _day(max_ok_lines, of, served={"node-a": [START + MINUTE]})
        assert res_max["whole"] and res_max["counts"], of

    # Out-of-range at_ms and edge_heartbeat diff seq also fail closed.
    inv_a = _inv(HB_PROC_A)
    base_hb = [
        _systemd_start(START - HOUR, HB_PROC_A, "node-a"),
        *_served(HB_PROC_A, "edge_heartbeat", got=1200, instance="node-a", held_back={}),
    ]
    bad_at_ms = (
        f"node-a\t{_iso(END + MINUTE)}\t{inv_a}\t\tfastpath edge heartbeats total: "
        f'metric=edge_heartbeats process={HB_PROC_A} last=0 at_ms={over_int64} totals={{"arrived":1200,"same":1200}} held_back={{}}\n'
    )
    res_bad_at = _day([*base_hb, bad_at_ms], "edge_heartbeat", served={"node-a": [START + MINUTE]})
    assert not res_bad_at["whole"] and not res_bad_at["counts"]
    assert any("at_ms exceeds int64 range" in f for f in res_bad_at["first_of_them"])

    bad_seq_diff = _diff("gwa-over-seq", "edge_heartbeat", instance="node-a", at=END + 5 * MINUTE, seq=over_int64)
    res_bad_seq = _day([*base_hb, bad_seq_diff], "edge_heartbeat", served={"node-a": [START + MINUTE]})
    assert not res_bad_seq["whole"] and not res_bad_seq["counts"]
    assert any("malformed fastpath.heartbeat_differs line" in f for f in res_bad_seq["first_of_them"])

    # A balanced closing report followed by last=1 with one open arrival fails
    # across edge_heartbeat, settle, and heartbeat, while a balanced last=1 passes.
    for of in ("edge_heartbeat", "settle", "heartbeat"):
        proc = HB_PROC_A if of == "edge_heartbeat" else "a1"
        starts = [_systemd_start(START - HOUR, proc, "node-a")] if of == "edge_heartbeat" else []
        clean = [*starts, *_served(proc, of, got=1200, instance="node-a")]
        open_last = [
            *clean,
            _line(END + 2 * MINUTE, proc, last=1, of=of, instance="node-a", same=1200, open_=1),
        ]
        res_open_last = _day(open_last, of, served={"node-a": [START + MINUTE]})
        assert not res_open_last["whole"] and not res_open_last["counts"], of
        assert any("has 1 open at its last=1 line" in f for f in res_open_last["first_of_them"]), res_open_last

        closed_last = [
            *clean,
            _line(END + 2 * MINUTE, proc, last=1, of=of, instance="node-a", same=1201),
        ]
        res_closed_last = _day(closed_last, of, served={"node-a": [START + MINUTE]})
        assert res_closed_last["whole"] and res_closed_last["counts"], of

    # An in-day last=1 line with one open arrival on a second process also fails.
    in_day_open_last = [
        *base_hb,
        _systemd_start(START + HOUR, HB_PROC_B, "node-b"),
        _line(START + HOUR + MINUTE, HB_PROC_B, last=1, of="edge_heartbeat", instance="node-b", held_back={}, same=5, open_=1),
    ]
    res_in_day = _day(in_day_open_last, "edge_heartbeat", served={"node-a": [START + MINUTE]})
    assert not res_in_day["whole"] and not res_in_day["counts"]
    assert any("has 1 open at its last=1 line" in f for f in res_in_day["first_of_them"])


def test_invocation_id_identity_faults() -> None:
    """Missing or malformed systemd invocation ids, one id on two nodes, one id
    with two start lines, multiple startless lives on one node, or a startless
    life logging after a later start are all faults."""
    inv_a = _inv(HB_PROC_A)
    inv_b = _inv(HB_PROC_B)
    base = [
        _systemd_start(START - HOUR, HB_PROC_A, "node-a"),
        *_served(HB_PROC_A, "edge_heartbeat", got=1200, instance="node-a", held_back={}),
    ]
    served = {"node-a": [START + MINUTE]}
    assert _day(base, "edge_heartbeat", served=served)["counts"]

    # Process line missing invocation column (old 3-column TSV format) fails.
    three_col = (
        f"node-b\t{_iso(START + MINUTE)}\tfastpath edge heartbeats total: "
        f'metric=edge_heartbeats process={HB_PROC_B} last=1 at_ms={START + MINUTE} totals={{"arrived":1,"same":1}} held_back={{}}\n'
    )
    res_3col = _day([*base, three_col], "edge_heartbeat", served=served)
    assert not res_3col["whole"] and not res_3col["counts"]
    assert any("missing its invocation id column" in f for f in res_3col["first_of_them"]), res_3col

    # Process line with empty col 3, or id placed in col 4, or both cols populated fails.
    msg_b = (
        f"fastpath edge heartbeats total: metric=edge_heartbeats process={HB_PROC_B} "
        f'last=1 at_ms={START + MINUTE} totals={{"arrived":1,"same":1}} held_back={{}}'
    )
    for bad_line, want in (
        (f"node-b\t{_iso(START + MINUTE)}\t\t\t{msg_b}\n", "missing _SYSTEMD_INVOCATION_ID"),
        (f"node-b\t{_iso(START + MINUTE)}\t\t{inv_b}\t{msg_b}\n", "missing _SYSTEMD_INVOCATION_ID"),
        (f"node-b\t{_iso(START + MINUTE)}\t{inv_b}\t{inv_b}\t{msg_b}\n", "both invocation id columns"),
    ):
        res = _day([*base, bad_line], "edge_heartbeat", served=served)
        assert not res["whole"] and not res["counts"], bad_line
        assert any(want in f for f in res["first_of_them"]), (bad_line, res["first_of_them"])

    # Malformed invocation ids on process lines and systemd start lines fail.
    for bad_inv in ("short", "a" * 31, "a" * 33, "A" * 32, "g" + "0" * 31):
        bad_proc = f"node-b\t{_iso(START + MINUTE)}\t{bad_inv}\t\t{msg_b}\n"
        res_p = _day([*base, bad_proc], "edge_heartbeat", served=served)
        assert not res_p["whole"] and any("malformed invocation id" in f for f in res_p["first_of_them"]), bad_inv

        bad_start = f"node-b\t{_iso(START + MINUTE)}\t\t{bad_inv}\tStarted fastpath.service - node.\n"
        res_s = _day([*base, bad_start], "edge_heartbeat", served=served)
        assert not res_s["whole"] and any("malformed invocation id" in f for f in res_s["first_of_them"]), bad_inv

    # Systemd start line missing INVOCATION_ID, carrying _SYSTEMD_INVOCATION_ID,
    # missing node, or invalid timestamp all fail.
    for bad_start, want in (
        (f"node-b\t{_iso(START + MINUTE)}\t\t\tStarted fastpath.service - node.\n", "missing INVOCATION_ID"),
        (f"node-b\t{_iso(START + MINUTE)}\t{inv_b}\t\tStarted fastpath.service - node.\n", "missing INVOCATION_ID"),
        (f"\t{_iso(START + MINUTE)}\t\t{inv_b}\tStarted fastpath.service - node.\n", "has no node"),
        (f"node-b\tnot-a-time\t\t{inv_b}\tStarted fastpath.service - node.\n", "invalid timestamp"),
    ):
        res = _day([*base, bad_start], "edge_heartbeat", served=served)
        assert not res["whole"] and any(want in f for f in res["first_of_them"]), (bad_start, res["first_of_them"])

    # One invocation id appearing on two nodes is a fault.
    two_nodes = [
        *base,
        _line(START + 2 * MINUTE, HB_PROC_A, last=0, of="edge_heartbeat", instance="node-b", invocation=inv_a, same=5),
    ]
    res_two_nodes = _day(two_nodes, "edge_heartbeat", served=served)
    assert not res_two_nodes["whole"] and not res_two_nodes["counts"]
    assert any("more than one node" in f for f in res_two_nodes["first_of_them"]), res_two_nodes

    # One invocation id with two systemd start lines is a fault.
    two_starts = [*base, _systemd_start(START - 30 * MINUTE, inv_a, "node-a")]
    res_two_starts = _day(two_starts, "edge_heartbeat", served=served)
    assert not res_two_starts["whole"] and not res_two_starts["counts"]
    assert any("more than one start line" in f for f in res_two_starts["first_of_them"]), res_two_starts

    # Two lives on one node without systemd start lines fail.
    two_startless = [
        *base,
        _line(START - MINUTE, HB_PROC_B, last=0, of="edge_heartbeat", instance="node-b", same=1),
        _line(START + MINUTE, HB_PROC_B, last=1, of="edge_heartbeat", instance="node-b", same=2),
        _line(START - MINUTE, HB_PROC_C, last=0, of="edge_heartbeat", instance="node-b", same=1),
        _line(START + 2 * MINUTE, HB_PROC_C, last=1, of="edge_heartbeat", instance="node-b", same=2),
    ]
    res_startless = _day(two_startless, "edge_heartbeat", served=served)
    assert not res_startless["whole"] and any("multiple lives without a systemd start line" in f for f in res_startless["first_of_them"])

    # Startless pre-read life writing a line at or after a later systemd start fails.
    late_startless = [
        *base,
        _line(START - MINUTE, HB_PROC_B, last=0, of="edge_heartbeat", instance="node-b", same=1),
        _systemd_start(START + 2 * MINUTE, HB_PROC_C, "node-b"),
        _line(START + 3 * MINUTE, HB_PROC_B, last=1, of="edge_heartbeat", instance="node-b", same=2),
        _line(START + 3 * MINUTE, HB_PROC_C, last=1, of="edge_heartbeat", instance="node-b", same=1),
    ]
    res_late = _day(late_startless, "edge_heartbeat", served=served)
    assert not res_late["whole"] and any("at or after the next systemd start" in f for f in res_late["first_of_them"])

    # Settle with 5-column invocation ids enforces the same identity rules.
    settle_inv = [
        _systemd_start(START - HOUR, HB_PROC_A, "node-a"),
        *_served(HB_PROC_A, "settle", got=1200, instance="node-a", invocation=HB_PROC_A),
    ]
    assert _day(settle_inv, "settle", served=served)["counts"]
    res_settle_dup = _day([*settle_inv, _systemd_start(START - 30 * MINUTE, HB_PROC_A, "node-a")], "settle", served=served)
    assert not res_settle_dup["whole"] and any("more than one start line" in f for f in res_settle_dup["first_of_them"])


def test_crash_across_midnight_and_silent_life_are_forced_stops() -> None:
    """A process whose last line is before START while its replacement starts
    inside the day overlaps [START, END) and counts as a forced stop, as does
    an in-day life that wrote no line at all."""
    node_a = [
        _systemd_start(START - HOUR, HB_PROC_A, "node-a"),
        *_served(HB_PROC_A, "edge_heartbeat", got=1200, instance="node-a", held_back={}),
    ]
    old_inv = _inv("midnight-old")
    new_inv = _inv("midnight-new")
    new_proc = "2222222222222222"
    old_key = f"node-b/{old_inv}"

    # Exact finding case: last balanced heartbeat and pass reports at 23:59:30
    # without last=1, crashes at 00:00:10 after an unsampled request, and its
    # replacement starts at 00:00:20 and serves normally. Test both without a
    # start line (started before the read) and with a pre-midnight start line.
    for include_old_start in (False, True):
        old_start = [_systemd_start(START - 8 * MINUTE, old_inv, "node-b")] if include_old_start else []
        node_b = [
            *old_start,
            _pass_line(START - 30_000, HB_PROC_B, started_ms=START - HOUR, last=0, instance="node-b", invocation=old_inv, passes=50),
            _line(START - 30_000, HB_PROC_B, last=0, of="edge_heartbeat", instance="node-b", invocation=old_inv, same=50),
            _systemd_start(START + 20_000, new_inv, "node-b"),
            _line(START + MINUTE, new_proc, of="edge_heartbeat", instance="node-b", invocation=new_inv, same=10),
            *(_line(at, new_proc, of="edge_heartbeat", instance="node-b", invocation=new_inv, same=20) for at in range(START + 5 * MINUTE, END, 5 * MINUTE)),
            _line(END + MINUTE, new_proc, of="edge_heartbeat", instance="node-b", invocation=new_inv, same=21),
        ]
        served = {"node-a": [START + MINUTE], "node-b": [START + 40_000]}
        unexplained = _day([*node_a, *node_b], "edge_heartbeat", served=served)
        assert not unexplained["whole"] and not unexplained["counts"], include_old_start
        assert unexplained["ended_by_force"] == {old_key: START - 30_000}, unexplained
        assert unexplained["unexplained"] == [old_key]

        explained = _day([*node_a, *node_b], "edge_heartbeat", explained=(old_key,), served=served)
        assert explained["whole"] and explained["counts"], include_old_start
        assert explained["ended_by_force"] == {old_key: START - 30_000}
        assert explained["unexplained"] == []

    # Six midnight-crossing crashes exceed the limit of five even when all explained.
    six_lines = list(node_a)
    six_served = {"node-a": [START + MINUTE]}
    six_keys: list[str] = []
    for idx in range(6):
        inst = f"node-m{idx}"
        o_inv = _inv(f"mid-old-{idx}")
        n_inv = _inv(f"mid-new-{idx}")
        o_proc = f"aa{idx:014x}"
        n_proc = f"bb{idx:014x}"
        six_keys.append(f"{inst}/{o_inv}")
        six_served[inst] = [START + 40_000]
        six_lines.extend([
            _line(START - 30_000, o_proc, last=0, of="edge_heartbeat", instance=inst, invocation=o_inv, same=50),
            _systemd_start(START + 20_000, n_inv, inst),
            _line(START + MINUTE, n_proc, of="edge_heartbeat", instance=inst, invocation=n_inv, same=5),
            *(_line(at, n_proc, of="edge_heartbeat", instance=inst, invocation=n_inv, same=6) for at in range(START + 5 * MINUTE, END, 5 * MINUTE)),
            _line(END + MINUTE, n_proc, of="edge_heartbeat", instance=inst, invocation=n_inv, same=7),
        ])
    res_six = _day(six_lines, "edge_heartbeat", explained=tuple(six_keys), served=six_served)
    assert not res_six["whole"] and not res_six["counts"]
    assert res_six["first_of_them"] == ["6 processes were ended by force, more than 5"]

    # Control: replacement starting before START (or at exact START) means the
    # old life ended before [START, END) and requires no explanation.
    for repl_at in (START - 10_000, START):
        pre_crash_b = [
            _line(START - 30_000, HB_PROC_B, last=0, of="edge_heartbeat", instance="node-b", invocation=old_inv, same=50),
            _systemd_start(repl_at, new_inv, "node-b"),
            _line(START + MINUTE, new_proc, of="edge_heartbeat", instance="node-b", invocation=new_inv, same=10),
            *(_line(at, new_proc, of="edge_heartbeat", instance="node-b", invocation=new_inv, same=20) for at in range(START + 5 * MINUTE, END, 5 * MINUTE)),
            _line(END + MINUTE, new_proc, of="edge_heartbeat", instance="node-b", invocation=new_inv, same=21),
        ]
        res_pre = _day([*node_a, *pre_crash_b], "edge_heartbeat", served={"node-a": [START + MINUTE], "node-b": [START + 40_000]})
        assert res_pre["whole"] and res_pre["counts"] and res_pre["ended_by_force"] == {}, repl_at

    # A life that started in the day and wrote no line at all (nor served any
    # sampled request) is still a forced stop requiring explanation.
    noon = START + 12 * HOUR
    silent_inv = _inv("silent-life")
    after_inv = _inv("after-silent")
    silent_key = f"node-b/{silent_inv}"
    silent_b = [
        _systemd_start(noon, silent_inv, "node-b"),
        _systemd_start(noon + 35_000, after_inv, "node-b"),
        _line(noon + MINUTE, new_proc, last=1, of="edge_heartbeat", instance="node-b", invocation=after_inv, same=1),
    ]
    res_silent = _day([*node_a, *silent_b], "edge_heartbeat", served={"node-a": [START + MINUTE]})
    assert not res_silent["whole"] and not res_silent["counts"]
    assert res_silent["ended_by_force"] == {silent_key: noon}
    assert res_silent["unexplained"] == [silent_key]

    res_silent_ok = _day([*node_a, *silent_b], "edge_heartbeat", explained=(silent_key,), served={"node-a": [START + MINUTE]})
    assert res_silent_ok["whole"] and res_silent_ok["counts"]
    assert res_silent_ok["ended_by_force"] == {silent_key: noon}

    # A silent life with pass totals more than ten minutes after start fails even if explained.
    silent_long = [
        _systemd_start(noon, silent_inv, "node-b"),
        _pass_line(noon + 11 * MINUTE, HB_PROC_C, started_ms=noon, last=0, instance="node-b", invocation=silent_inv, passes=0),
    ]
    res_silent_long = _day([*node_a, *silent_long], "edge_heartbeat", explained=(silent_key,), served={"node-a": [START + MINUTE]})
    assert not res_silent_long["whole"] and any("has no report within 600000 ms" in f for f in res_silent_long["first_of_them"])


def test_in_day_start_counts_from_zero_and_post_day_start_counts_for_nothing() -> None:
    """A life that began in the day counts from zero with its first report
    included; a life that began at or after END counts for nothing, faults and
    failures included."""
    # Exact finding 4: 999 comparisons elsewhere + new in-day process whose sole
    # last=1 report has one clean comparison reaches 1,000 and counts.
    node_a_999 = [
        _systemd_start(START - HOUR, HB_PROC_A, "node-a"),
        *_served(HB_PROC_A, "edge_heartbeat", got=1001, instance="node-a", held_back={}),
    ]
    served = {"node-a": [START + MINUTE]}
    assert _day(node_a_999, "edge_heartbeat", served=served)["compared"] == 999

    sole_in_day_b = [
        _systemd_start(START + 10 * MINUTE, HB_PROC_B, "node-b"),
        _line(START + 11 * MINUTE, HB_PROC_B, last=1, of="edge_heartbeat", instance="node-b", same=1),
        _pass_line(START + 11 * MINUTE, HB_PROC_B, started_ms=START + 10 * MINUTE, last=1, instance="node-b", passes=1),
    ]
    res_1000 = _day([*node_a_999, *sole_in_day_b], "edge_heartbeat", served=served)
    assert res_1000["whole"] and res_1000["counts"] and res_1000["compared"] == 1000

    # Control: a life begun before START with only one in-day line cannot prove
    # that comparison happened after START, so it contributes 0 to compared.
    carryover_sole_b = [
        _systemd_start(START - HOUR, HB_PROC_B, "node-b"),
        _line(START - MINUTE, HB_PROC_B, last=0, of="edge_heartbeat", instance="node-b", same=50),
        _line(START + MINUTE, HB_PROC_B, last=1, of="edge_heartbeat", instance="node-b", same=51),
        _pass_line(START + MINUTE, HB_PROC_B, started_ms=START - HOUR, last=1, instance="node-b", passes=51),
    ]
    res_999 = _day([*node_a_999, *carryover_sole_b], "edge_heartbeat", served=served)
    assert res_999["whole"] and not res_999["counts"] and res_999["compared"] == 999

    # Exact finding 5: replacement starting at END + 2m reporting failed.busy at
    # END + 3m (and a life starting at exact END with failures, diffs, malformed
    # totals, and no last=1) counts for nothing.
    node_a_1200 = [
        _systemd_start(START - HOUR, HB_PROC_A, "node-a"),
        *_served(HB_PROC_A, "edge_heartbeat", got=1200, instance="node-a", held_back={}),
    ]
    post_busy = [
        _systemd_start(END + 2 * MINUTE, HB_PROC_B, "node-b"),
        _line(END + 3 * MINUTE, HB_PROC_B, last=0, of="edge_heartbeat", instance="node-b", failed_busy=1).replace('"failed_busy"', '"failed.busy"'),
    ]
    res_post_busy = _day([*node_a_1200, *post_busy], "edge_heartbeat", served=served)
    assert res_post_busy["whole"] and res_post_busy["counts"]
    assert res_post_busy["wrong"] == {} and res_post_busy["faults"] == 0 and res_post_busy["ended_by_force"] == {}

    inv_c = _inv(HB_PROC_C)
    at_end_everything = [
        _systemd_start(END, HB_PROC_C, "node-c"),
        _line(END + MINUTE, HB_PROC_C, last=0, of="edge_heartbeat", instance="node-c", failed_busy=1, differs=1).replace('"failed_busy"', '"failed.busy"'),
        _diff("gwa-after-end", "edge_heartbeat", instance="node-c", at=END + MINUTE, invocation=inv_c),
        f"node-c\t{_iso(END + 2 * MINUTE)}\t{inv_c}\t\tfastpath edge heartbeats total: metric=edge_heartbeats process={HB_PROC_C} last=0 at_ms={END + 2 * MINUTE} totals={{not-json}} held_back={{}}\n",
    ]
    res_at_end = _day([*node_a_1200, *at_end_everything], "edge_heartbeat", served=served)
    assert res_at_end["whole"] and res_at_end["counts"]
    assert res_at_end["wrong"] == {} and res_at_end["faults"] == 0 and res_at_end["ended_by_force"] == {}

    # Control: a life starting 1 ms before END IS judged and fails on failed.busy.
    before_end_busy = [
        _systemd_start(END - 1, HB_PROC_D, "node-d"),
        _line(END + 3 * MINUTE, HB_PROC_D, last=1, of="edge_heartbeat", instance="node-d", failed_busy=1).replace('"failed_busy"', '"failed.busy"'),
    ]
    res_before_end = _day([*node_a_1200, *before_end_busy], "edge_heartbeat", served=served)
    assert not res_before_end["counts"] and res_before_end["wrong"] == {"failed.busy": 1}


def test_sampled_requests_and_pass_totals_catch_missing_comparisons() -> None:
    """Cumulative arrivals must account for each life's sampled requests (with a
    1 s margin on periodic lines and none at last=1), and at last=1 of both
    comparison and pass totals, arrivals must agree with pass totals as far as
    both count the same requests."""
    noon = START + 12 * HOUR
    node_a = [
        _systemd_start(START - HOUR, HB_PROC_A, "node-a"),
        *_served(HB_PROC_A, "edge_heartbeat", got=1200, instance="node-a", held_back={}),
    ]
    base_served = {"node-a": [START + MINUTE]}

    # Exact must-fix 2 scenario: two sampled heartbeats at 12:00 and 12:00:40,
    # pass totals close with 2 completed 200s, heartbeat totals close with 1.
    node_b_both = [
        _systemd_start(noon - MINUTE, HB_PROC_B, "node-b"),
        _pass_line(noon + 50_000, HB_PROC_C, started_ms=noon - MINUTE, last=1, instance="node-b", invocation=HB_PROC_B, passes=2),
        _line(noon + 50_000, HB_PROC_B, last=1, of="edge_heartbeat", instance="node-b", same=1),
    ]
    res_both = _day([*node_a, *node_b_both], "edge_heartbeat", served={**base_served, "node-b": [noon, noon + 40_000]})
    assert not res_both["whole"] and not res_both["counts"]
    assert any("served at least 2 sampled requests" in f for f in res_both["first_of_them"]), res_both
    assert any("arrived 1 at last=1 does not match pass totals 2" in f for f in res_both["first_of_them"]), res_both

    # Sampled-request check alone (no pass totals) catches 2 samples vs 1 arrival.
    node_b_samples_only = [
        _systemd_start(noon - MINUTE, HB_PROC_B, "node-b"),
        _line(noon + 50_000, HB_PROC_B, last=1, of="edge_heartbeat", instance="node-b", same=1),
    ]
    res_samples = _day([*node_a, *node_b_samples_only], "edge_heartbeat", served={**base_served, "node-b": [noon, noon + 40_000]})
    assert not res_samples["whole"] and any("served at least 2 sampled requests" in f for f in res_samples["first_of_them"])

    # Periodic last=0 1-second margin: 500 ms after 2nd sample allows arrived=1
    # when last=1 closes at arrived=2; 1,000 ms after 2nd sample fails; last=1
    # 500 ms after 2nd sample leaves nothing out and fails.
    skew_ok = [
        _systemd_start(noon - MINUTE, HB_PROC_B, "node-b"),
        _line(noon + 40_500, HB_PROC_B, last=0, of="edge_heartbeat", instance="node-b", same=1),
        _line(noon + MINUTE, HB_PROC_B, last=1, of="edge_heartbeat", instance="node-b", same=2),
    ]
    assert _day([*node_a, *skew_ok], "edge_heartbeat", served={**base_served, "node-b": [noon, noon + 40_000]})["counts"]

    skew_exact_1s_fail = [
        _systemd_start(noon - MINUTE, HB_PROC_B, "node-b"),
        _line(noon + 41_000, HB_PROC_B, last=0, of="edge_heartbeat", instance="node-b", same=1),
        _line(noon + MINUTE, HB_PROC_B, last=1, of="edge_heartbeat", instance="node-b", same=2),
    ]
    res_1s = _day([*node_a, *skew_exact_1s_fail], "edge_heartbeat", served={**base_served, "node-b": [noon, noon + 40_000]})
    assert not res_1s["whole"] and any("served at least 2 sampled requests" in f for f in res_1s["first_of_them"])

    last_no_skew_fail = [
        _systemd_start(noon - MINUTE, HB_PROC_B, "node-b"),
        _line(noon + 40_500, HB_PROC_B, last=1, of="edge_heartbeat", instance="node-b", same=1),
    ]
    res_last_skew = _day([*node_a, *last_no_skew_fail], "edge_heartbeat", served={**base_served, "node-b": [noon, noon + 40_000]})
    assert not res_last_skew["whole"] and any("served at least 2 sampled requests" in f for f in res_last_skew["first_of_them"])

    # Carryover process subtracts its pre-day baseline arrived count.
    for final_same, expect_ok in ((51, False), (52, True)):
        carry = [
            _systemd_start(START - HOUR, HB_PROC_B, "node-b"),
            _line(START - MINUTE, HB_PROC_B, last=0, of="edge_heartbeat", instance="node-b", same=50),
            _line(START + 2 * MINUTE, HB_PROC_B, last=1, of="edge_heartbeat", instance="node-b", same=final_same),
        ]
        res_carry = _day([*node_a, *carry], "edge_heartbeat", served={**base_served, "node-b": [START + 10_000, START + 20_000]})
        assert res_carry["counts"] is expect_ok, final_same

    # Pass-totals cross-check alone (no sampled requests on node-b) for edge_heartbeat:
    # arrived == passes passes; arrived < passes or arrived > passes fails; and
    # pass last=0 exceeding comp last=1 arrived also fails.
    for arrived_same, pass_count, expect_ok in ((2, 2, True), (1, 2, False), (3, 2, False)):
        hb_pair = [
            _systemd_start(noon - MINUTE, HB_PROC_B, "node-b"),
            _line(noon + MINUTE, HB_PROC_B, last=1, of="edge_heartbeat", instance="node-b", same=arrived_same),
            _pass_line(noon + MINUTE, HB_PROC_C, started_ms=noon - MINUTE, last=1, instance="node-b", invocation=HB_PROC_B, passes=pass_count),
        ]
        res_pair = _day([*node_a, *hb_pair], "edge_heartbeat", served=base_served)
        assert res_pair["counts"] is expect_ok, (arrived_same, pass_count)
        if not expect_ok:
            assert any("does not match pass totals" in f for f in res_pair["first_of_them"]), res_pair

    pass_open_over = [
        _systemd_start(noon - MINUTE, HB_PROC_B, "node-b"),
        _line(noon + MINUTE, HB_PROC_B, last=1, of="edge_heartbeat", instance="node-b", same=1),
        _pass_line(noon + 30_000, HB_PROC_C, started_ms=noon - MINUTE, last=0, instance="node-b", invocation=HB_PROC_B, passes=2),
    ]
    res_open_over = _day([*node_a, *pass_open_over], "edge_heartbeat", served=base_served)
    assert not res_open_over["whole"] and any("is less than pass totals" in f for f in res_open_over["first_of_them"])

    # Settle with invocation ids: settlePasses counts sync/older/boot settles too,
    # so arrived - answered <= passes passes, while arrived - answered > passes fails.
    settle_a = [
        _systemd_start(START - HOUR, HB_PROC_A, "node-a"),
        *_served(HB_PROC_A, "settle", got=1200, instance="node-a", invocation=HB_PROC_A),
    ]
    for same_n, answered_n, pass_n, expect_pass_fault in (
        (2, 0, 2, False),
        (2, 0, 5, False),
        (5, 0, 4, True),
        (4, 1, 4, False),
    ):
        ends_kw = {"same": same_n, **({"answered": answered_n} if answered_n else {})}
        settle_b = [
            _systemd_start(noon - MINUTE, HB_PROC_B, "node-b"),
            _line(noon + MINUTE, HB_PROC_B, last=1, of="settle", instance="node-b", invocation=HB_PROC_B, **ends_kw),
            _pass_line(noon + MINUTE, HB_PROC_C, started_ms=noon - MINUTE, last=1, of="settle", instance="node-b", invocation=HB_PROC_B, passes=pass_n),
        ]
        res_s = _day([*settle_a, *settle_b], "settle", served=base_served)
        has_pass_fault = any("more than pass totals" in f for f in res_s["first_of_them"])
        assert has_pass_fault is expect_pass_fault, (same_n, answered_n, pass_n, res_s)
        if not expect_pass_fault and not answered_n:
            assert res_s["whole"] and res_s["counts"], (same_n, pass_n, res_s)


def test_pass_totals_validation_matches_go_writer() -> None:
    """Pass totals are validated against fastpath/internal/edge/pass_timing.go:
    exact bucket names, status keys, per-line invariants, monotonicity, and
    impossible step deltas."""
    edge_dir = SCRIPT.parents[2] / "fastpath" / "internal" / "edge"
    pass_go = (edge_dir / "pass_timing.go").read_text(encoding="utf-8")
    pass_test_go = (edge_dir / "pass_timing_test.go").read_text(encoding="utf-8")

    # Pin PASS_ADDED_BUCKETS to addedBuckets in pass_timing.go.
    buckets_match = re.search(r"addedBuckets\s*=\s*\[\]string\{([^}]+)\}", pass_go)
    assert buckets_match is not None
    go_buckets = set(re.findall(r'"([^"]+)"', buckets_match.group(1)))
    assert comparison_day.PASS_ADDED_BUCKETS == go_buckets

    # Pin _REAL_HB_TIMING_TOTALS to wantHB2 in pass_timing_test.go.
    flat_go_test = pass_test_go.replace("` +\n\t\t\t\t`", "")
    assert _REAL_HB_TIMING_TOTALS in flat_go_test

    base = [
        _systemd_start(START - HOUR, HB_PROC_A, "node-a"),
        *_served(HB_PROC_A, "edge_heartbeat", got=1200, instance="node-a", held_back={}),
    ]
    served = {"node-a": [START + MINUTE]}
    noon = START + 12 * HOUR

    # Real Go test snapshots (wantHB2 and wantAuth2 with aborted=1, cut=2, status none) pass.
    want_auth2 = (
        '{"passes":3,"aborted":1,"cut":2,'
        '"added":{"le_5ms":2,"le_10ms":0,"le_25ms":1,"le_50ms":0,"le_100ms":0,"le_250ms":0,"le_1s":0,"gt_1s":0},'
        '"status":{"200":1,"402":1,"none":1}}'
    )
    assert want_auth2 in flat_go_test
    for raw_ok, arrived_n in ((_REAL_HB_TIMING_TOTALS, 2), (want_auth2, 3)):
        ok_b = [
            _systemd_start(noon - MINUTE, HB_PROC_B, "node-b"),
            _pass_line(noon + MINUTE, HB_PROC_C, started_ms=noon - MINUTE, last=1, instance="node-b", invocation=HB_PROC_B, raw_totals=raw_ok),
            _line(noon + MINUTE, HB_PROC_B, last=1, of="edge_heartbeat", instance="node-b", same=arrived_n),
        ]
        res_ok = _day([*base, *ok_b], "edge_heartbeat", served=served)
        assert res_ok["whole"] and res_ok["counts"], (raw_ok, res_ok)

    # Reject the old invented 7-bucket fixture, the finding's impossible line,
    # bad keys/buckets/status entries, and broken per-line sum/bound invariants.
    old_seven_buckets = (
        '{"passes":0,"aborted":0,"cut":0,'
        '"added":{"0-5ms":0,"5-10ms":0,"10-20ms":0,"20-50ms":0,"50-100ms":0,"100-200ms":0,"200ms+":0},"status":{}}'
    )
    valid_zero_added = '{"le_5ms":0,"le_10ms":0,"le_25ms":0,"le_50ms":0,"le_100ms":0,"le_250ms":0,"le_1s":0,"gt_1s":0}'
    valid_one_added = '{"le_5ms":1,"le_10ms":0,"le_25ms":0,"le_50ms":0,"le_100ms":0,"le_250ms":0,"le_1s":0,"gt_1s":0}'
    bad_payloads = [
        (old_seven_buckets, "bad added buckets"),
        ('{"passes":0,"aborted":1,"cut":0,"added":{},"status":{}}', "bad added buckets"),
        (f'{{"passes":0,"aborted":1,"cut":0,"added":{valid_zero_added},"status":{{}}}}', "aborted exceeds answered passes"),
        (f'{{"passes":1,"aborted":1,"cut":1,"added":{valid_one_added},"status":{{"none":1}}}}', "aborted exceeds answered passes"),
        (f'{{"passes":1,"aborted":0,"cut":1,"added":{valid_one_added},"status":{{"200":1}}}}', "cut exceeds aborted plus status none"),
        (f'{{"passes":2,"aborted":0,"cut":0,"added":{valid_one_added},"status":{{"200":2}}}}', "added buckets do not sum to passes"),
        (f'{{"passes":1,"aborted":0,"cut":0,"added":{valid_one_added},"status":{{"200":2}}}}', "status counts do not sum to passes"),
        (f'{{"passes":1,"aborted":0,"cut":0,"added":{valid_one_added},"status":{{"200":1,"503":0}}}}', "bad status entry"),
        (f'{{"passes":1,"aborted":0,"cut":0,"added":{valid_one_added},"status":{{"99":1}}}}', "bad status entry"),
        (f'{{"passes":1,"aborted":0,"cut":0,"added":{valid_one_added},"status":{{"1000":1}}}}', "bad status entry"),
        (f'{{"passes":1,"aborted":0,"cut":0,"added":{valid_one_added},"status":{{"ok":1}}}}', "bad status entry"),
        (f'{{"passes":0,"aborted":0,"cut":0,"added":{valid_zero_added},"status":{{}},"extra":0}}', "unexpected keys"),
        (f'{{"passes":-1,"aborted":0,"cut":0,"added":{valid_zero_added},"status":{{}}}}', "bad passes count"),
        (f'{{"passes":true,"aborted":0,"cut":0,"added":{valid_one_added},"status":{{"200":1}}}}', "bad passes count"),
        ("{not-json}", "not valid JSON"),
    ]
    for raw_bad, want in bad_payloads:
        bad_b = [
            _systemd_start(noon - MINUTE, HB_PROC_B, "node-b"),
            _pass_line(noon, HB_PROC_C, started_ms=noon - MINUTE, last=0, instance="node-b", invocation=HB_PROC_B, raw_totals=raw_bad),
            _line(noon + MINUTE, HB_PROC_B, last=1, of="edge_heartbeat", instance="node-b", same=1),
        ]
        res_bad = _day([*base, *bad_b], "edge_heartbeat", served=served)
        assert not res_bad["whole"] and not res_bad["counts"], raw_bad
        assert any(want in f for f in res_bad["first_of_them"]), (raw_bad, res_bad["first_of_them"])

    # Non-monotonic pass totals across lines fail.
    non_mono = [
        _systemd_start(noon - MINUTE, HB_PROC_B, "node-b"),
        _pass_line(noon, HB_PROC_C, started_ms=noon - MINUTE, last=0, instance="node-b", invocation=HB_PROC_B, passes=2),
        _pass_line(noon + MINUTE, HB_PROC_C, started_ms=noon - MINUTE, last=1, instance="node-b", invocation=HB_PROC_B, passes=1),
        _line(noon + MINUTE, HB_PROC_B, last=1, of="edge_heartbeat", instance="node-b", same=1),
    ]
    res_mono = _day([*base, *non_mono], "edge_heartbeat", served=served)
    assert not res_mono["whole"] and any("pass totals count less" in f for f in res_mono["first_of_them"])

    # Two individually valid monotonic lines with an impossible step delta fail:
    # pass 1 was status="none" (not cut), pass 2 was status=200 (not aborted),
    # yet cut increased by 1 (dc=1 > da + dn = 0).
    bad_step = [
        _systemd_start(noon - MINUTE, HB_PROC_B, "node-b"),
        _pass_line(noon, HB_PROC_C, started_ms=noon - MINUTE, last=0, instance="node-b", invocation=HB_PROC_B, passes=1, aborted=0, cut=0, status={"none": 1}),
        _pass_line(noon + MINUTE, HB_PROC_C, started_ms=noon - MINUTE, last=1, instance="node-b", invocation=HB_PROC_B, passes=2, aborted=0, cut=1, status={"200": 1, "none": 1}),
        _line(noon + MINUTE, HB_PROC_B, last=1, of="edge_heartbeat", instance="node-b", same=2),
    ]
    res_step = _day([*base, *bad_step], "edge_heartbeat", served=served)
    assert not res_step["whole"] and any("impossible pass totals step" in f for f in res_step["first_of_them"])

    # A pass totals line after last=1 fails, as do conflicting started_ms or process tags.
    after_last = [
        _systemd_start(noon - MINUTE, HB_PROC_B, "node-b"),
        _pass_line(noon, HB_PROC_C, started_ms=noon - MINUTE, last=1, instance="node-b", invocation=HB_PROC_B, passes=1),
        _pass_line(noon + MINUTE, HB_PROC_C, started_ms=noon - MINUTE, last=0, instance="node-b", invocation=HB_PROC_B, passes=1),
        _line(noon + MINUTE, HB_PROC_B, last=1, of="edge_heartbeat", instance="node-b", same=1),
    ]
    res_after = _day([*base, *after_last], "edge_heartbeat", served=served)
    assert not res_after["whole"] and any("pass totals line" in f and "after its last=1" in f for f in res_after["first_of_them"])

    conflict_started = [
        _systemd_start(noon - MINUTE, HB_PROC_B, "node-b"),
        _pass_line(noon, HB_PROC_C, started_ms=noon - MINUTE, last=0, instance="node-b", invocation=HB_PROC_B, passes=1),
        _pass_line(noon + MINUTE, HB_PROC_C, started_ms=noon - 30_000, last=1, instance="node-b", invocation=HB_PROC_B, passes=1),
        _line(noon + MINUTE, HB_PROC_B, last=1, of="edge_heartbeat", instance="node-b", same=1),
    ]
    res_started = _day([*base, *conflict_started], "edge_heartbeat", served=served)
    assert not res_started["whole"] and any("conflicting started_ms" in f for f in res_started["first_of_them"])
