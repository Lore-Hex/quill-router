"""A day of a comparison, read from each process's running totals
(scripts/fastpath/comparison_day.py)."""

from __future__ import annotations

import datetime as dt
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
METRIC = {"heartbeat": "heartbeat_rules", "settle": "edge_settles"}


def _line(
    at: int,
    process: str = "a1",
    last: int = 0,
    of: str = "heartbeat",
    open_: int = 0,
    *,
    instance: str | None = None,
    held_back: dict[str, int] | None = None,
    **ends: int,
) -> str:
    totals = {"arrived": sum(ends.values()) + open_, **ends}
    inst = f"inst-{process}" if instance is None else instance
    prefix = f"{inst} " if inst else ""
    tail = f" held_back={json.dumps(held_back, separators=(',', ':'))}" if held_back is not None else ""
    return (
        f"{prefix}2026-12-23T00:00:00Z INFO trusted_router metric={METRIC[of]} process={process} last={last} "
        f"at_ms={at} totals={json.dumps({word: n for word, n in totals.items() if n}, separators=(',', ':'))}{tail}\n"
    )


def _apart(
    number: int,
    word: str,
    who: str,
    process: str = "a1",
    of: str = "heartbeat",
    *,
    instance: str | None = None,
) -> str:
    name = {"heartbeat": "heartbeat_rules_apart", "settle": "settle_apart"}[of]
    inst = f"inst-{process}" if instance is None else instance
    prefix = f"{inst} " if inst else ""
    return f"{prefix}fastpath.{name} process={process} end={word} number={number} authorization_id={who}{' seq=3' * (of == 'heartbeat')}\n"


def _diff(
    who: str,
    of: str = "settle",
    *,
    instance: str = "inst-a1",
    seq: int = 3,
    what: str = "answer",
    status: int = 200,
    members: str = "data",
) -> str:
    prefix = f"{instance} " if instance else ""
    if of == "settle":
        return f"{prefix}fastpath.settle_differs authorization_id={who} what={what} python={status} members={members}\n"
    return (
        f"{prefix}fastpath.heartbeat_rules_differ authorization_id={who} seq={seq} "
        "row_before=2 owner_before=2 row=accepted owner=stale_seq\n"
    )


def _served(
    process: str = "a1",
    of: str = "heartbeat",
    had: int = 0,
    got: int = 1200,
    *,
    instance: str | None = None,
    held_back: dict[str, int] | None = None,
    **more: int,
) -> list[str]:
    """A process that served the whole day: `had` from before it, `got` the same in
    it, some of them by the first of the day's lines and by the last, and `more` in
    its middle."""
    lines = [
        _line(START - MINUTE, process, of=of, instance=instance, held_back=held_back, same=had),
        _line(START + MINUTE, process, of=of, instance=instance, held_back=held_back, same=had + 1),
    ]
    for at in range(START + 5 * MINUTE, END, 5 * MINUTE):
        lines.append(_line(at, process, of=of, instance=instance, held_back=held_back, same=had + got - 1, **more))
    return [*lines, _line(END + MINUTE, process, of=of, instance=instance, held_back=held_back, same=had + got, **more)]


def _served_for(lines: Sequence[str], of: str = "heartbeat") -> dict[str, list[int]]:
    """Build platform serving records matching the valid in-day totals lines."""
    parsed = comparison_day.read(lines, of)
    records: dict[str, list[int]] = defaultdict(list)
    for said in parsed.totals.values():
        for line in said:
            if START <= line.at <= END:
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


@pytest.mark.parametrize("of", ["heartbeat", "settle"])
def test_a_whole_day(of: str) -> None:
    lines = [
        *_served("a1", of, had=70),
        # One that stopped within the day, and one that stopped before it.
        _line(START + MINUTE, "b2", of=of, same=5), _line(START + 2 * MINUTE, "b2", last=1, of=of, same=9),
        _line(START - MINUTE, "c3", last=1, of=of, same=400),
        # Another comparison's lines are nothing to this one.
        _line(START + MINUTE, "d4", of="settle" if of == "heartbeat" else "heartbeat", differs=3),
    ]
    assert _day(lines, of) == {
        # 1200 and 9, of which the first of a1's, its last and the first five of b2's
        # may have been of other days.
        "of": of, "processes": 2, "arrived": 1209, "compared": 1198 + 4, "least": 1000, "ends": {"same": 1209},
        "faults": 0, "first_of_them": [], "ended_by_force": {}, "unexplained": [], "wrong": {}, "apart": 0,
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
        lines = [lines[0], *(line.replace('"same"', '"differs":1,"same"').replace('"arrived":', '"arrived":1') for line in lines[1:])]
        lines = [line if '"differs"' not in line else _bumped(line) for line in lines]
    else:
        lines[-1] = _line(at, same=1002, differs=1)
    found = _day(lines)
    assert found["wrong"] == {"differs": 1} and not found["counts"]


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
    found = _day(_served(**{end: 1}))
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
    edge_source = (SCRIPT.parents[2] / "fastpath" / "internal" / "edge" / "settle_compare.go").read_text(encoding="utf-8")
    router_source = (SCRIPT.parents[2] / "src" / "trusted_router" / "services" / "fastpath_heartbeat.py").read_text(encoding="utf-8")
    assert comparison_day.DIFF_LINE["settle"] + " authorization_id=" in edge_source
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
    assert found["faults"] == 2
    assert found["first_of_them"] == [
        f"instance inst-a1 served at {START + 13 * HOUR + MINUTE} with no totals line",
        f"instance inst-a1 served at {START + 18 * HOUR + MINUTE} with no totals line",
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

    # A last=1 line at or after t covers t even when later than ten minutes after t.
    assert _day(
        [*base, _line(START + 25 * MINUTE, "d1", last=1, same=1)],
        served={**base_served, "inst-d1": [START + MINUTE]},
    )["counts"]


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


def test_process_in_day_on_unknown_instance_is_a_fault() -> None:
    lines = [*_served(), _line(START + MINUTE, "b2", last=1, same=5)]
    served_without_b2 = _served_for(_served())
    found = _day(lines, served=served_without_b2)
    assert not found["whole"] and not found["counts"]
    assert found["first_of_them"] == ["process b2 is on instance inst-b2, which is not in --served"]

    # A process that finished cleanly before the day does not need to appear in --served.
    before_only = [*_served(), _line(START - MINUTE, "c3", last=1, same=10)]
    assert _day(before_only, served=served_without_b2)["counts"]

    # An instance known only before the day still fails if its process counted requests in the day.
    only_before = {**served_without_b2, "inst-b2": [START - 5 * MINUTE]}
    in_day_work = [*_served(), _line(START + MINUTE, "b2", same=1), _line(START + 2 * MINUTE, "b2", last=1, same=5)]
    stale_served = _day(in_day_work, served=only_before)
    assert not stale_served["whole"] and not stale_served["counts"]
    assert any("counted requests in the day" in fault for fault in stale_served["first_of_them"])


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


@pytest.mark.parametrize("of", ["settle", "heartbeat"])
def test_differs_line_past_totals_counts_even_when_explained(of: str) -> None:
    base = _served("a1", of, got=1002)
    lines = [
        *base,
        _line(START + MINUTE, "cc", of=of, same=53),
        _diff("gwa-diff", of, instance="inst-cc"),
    ]
    served = {**_served_for(base, of), "inst-cc": [START + 30_000, START + 90_000]}
    found = _day(lines, of, explained=("cc",), served=served)
    assert found["whole"] and not found["counts"]
    assert found["wrong"] == {"differs": 1}

    # A differs already counted in totals is not double-counted; a second uncounted one is added.
    one_in_totals = [*_served("a1", of, got=1002, differs=1), _diff("gwa-1", of, instance="inst-a1")]
    assert _day(one_in_totals, of)["wrong"] == {"differs": 1}
    two_lines = [*one_in_totals, _diff("gwa-2", of, instance="inst-a1")]
    assert _day(two_lines, of)["wrong"] == {"differs": 2}

    # A post-day differs line already reflected in a post-day totals line does not taint today.
    post = [*base, _line(END + 5 * MINUTE, "a1", of=of, same=1002, differs=1), _diff("gwa-post", of, instance="inst-a1")]
    assert _day(post, of, served=_served_for(base, of))["counts"]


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


RUNBOOK = Path(__file__).resolve().parents[1] / "docs" / "runbooks" / "fastpath-deploy.md"
EDGE_BACKEND = Path(__file__).resolve().parents[1] / "infra" / "fastpath_edge_backend.tf"
NODES_LINES = """gcloud logging read 'logName="projects/quill-cloud-proxy/logs/fastpath_journal"
  AND labels."unit"="fastpath.service"
  AND (jsonPayload.MESSAGE:"metric=edge_settles" OR jsonPayload.MESSAGE:"fastpath.settle_apart" OR jsonPayload.MESSAGE:"fastpath.settle_differs")
  AND timestamp>="2026-12-22T23:50:00Z" AND timestamp<"2026-12-24T00:10:00Z"' \\
  --project=quill-cloud-proxy --limit=1000000 \\
  --format='value(labels."compute.googleapis.com/resource_name",jsonPayload.MESSAGE)' > settles.log
"""
SERVED_LINES = """gcloud compute instances list --project=quill-cloud-proxy --filter='name~"^tr-fastpath-[0-9]+$"' \\
  --format='value(networkInterfaces[0].networkIP,name)' > nodes.txt
gcloud logging read 'resource.type="http_load_balancer"
  AND resource.labels.backend_service_name="tr-fastpath-edge-backend"
  AND httpRequest.requestUrl=~"^https?://[^/?#]+/internal/gateway/settle([?].*)?$"
  AND httpRequest.serverIp:*
  AND timestamp>="2026-12-23T00:00:00Z" AND timestamp<"2026-12-24T00:00:00Z"' \\
  --project=quill-cloud-proxy --limit=1000000 --format='value(httpRequest.serverIp,timestamp)' \\
  | awk -F'\\t' 'FILENAME == ARGV[1] { node[$1] = $2; known++; next }
      !($1 in node) { print "no node has " $1 ", which served at " $2 > "/dev/stderr"; bad = 1; next }
      { print node[$1], $2 }
      END { if (!known) { print "no node was read" > "/dev/stderr"; exit 1 } exit bad }' nodes.txt - > served.txt
"""
WHOLE_LINES = """test "$(wc -l < settles.log)" -lt 1000000 && test "$(wc -l < served.txt)" -lt 1000000 && echo whole
"""
DAY_LINES = """python3 scripts/fastpath/comparison_day.py --of settle --start 2026-12-23T00:00:00Z \\
  --served served.txt --apart apart.txt settles.log
"""


def _counted_day_blocks() -> list[str]:
    text = RUNBOOK.read_text(encoding="utf-8")
    section = text[text.index("### 5. Steps of the weight") : text.index("### 6. The way back")]
    day = section[section.index("The comparison's counted day is a day at `100`") :]
    return re.findall(r"```bash\n(.*?)```", day, flags=re.S)


def _served_awk(nodes: Path, answer: str) -> subprocess.CompletedProcess[str]:
    """The runbook's own awk, over a list of nodes and the balancer log's answer."""
    words = shlex.split(SERVED_LINES[SERVED_LINES.index("| awk") + 2 : SERVED_LINES.index("nodes.txt - >")])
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
    assert _counted_day_blocks() == [NODES_LINES, SERVED_LINES, WHOLE_LINES, DAY_LINES]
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
            f"{node}\tfastpath edge settles total: metric=edge_settles process={process} last={last} "
            f'at_ms={at} totals={{"arrived":{same + apart},"same":{same},"undecided":{apart}}} held_back={{}}\n'
            for at, same, apart, last in said
        ] + [f"{node}\tfastpath.settle_apart process={process} end=undecided number=1 authorization_id=gwa-{process}\n"]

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
    assert found["counts"] and found["whole"] and found["ends"] == {"same": 1200, "undecided": 2}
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
