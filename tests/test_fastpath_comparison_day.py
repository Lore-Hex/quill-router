"""A day of a comparison, read from each process's running totals
(scripts/fastpath/comparison_day.py)."""

from __future__ import annotations

import base64
import contextlib
import datetime as dt
import hashlib
import importlib.util
import inspect
import io
import json
import re
import shlex
import subprocess
import sys
import textwrap
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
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
    at: int | None = START + 2 * MINUTE,
    seq: int = 3,
    what: str = "answer",
    status: int = 200,
    members: str = "data",
) -> str:
    prefix = f"{instance} " if instance else ""
    stamp = f"{_iso(at)} " if at is not None else ""
    if of == "settle":
        return f"{prefix}{stamp}fastpath.settle_differs authorization_id={who} what={what} python={status} members={members}\n"
    return (
        f"{prefix}{stamp}fastpath.heartbeat_rules_differ authorization_id={who} seq={seq} "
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
        "of": of, "start": comparison_day._iso_ms(START), "end": comparison_day._iso_ms(END),
        "processes": 2, "arrived": 1209, "compared": 1198 + 4, "least": 1000, "ends": {"same": 1209},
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
    assert twelve_hour_gap["first_of_them"] == [f"instance inst-a1 served at {START + MINUTE} with no totals line"]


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

    # A post-day differs line (timestamped after END) counts for nothing.
    post = [
        *base,
        _line(END + 5 * MINUTE, "a1", of=of, same=1002, differs=1),
        _diff("gwa-post", of, instance="inst-a1", at=END + 5 * MINUTE),
    ]
    assert _day(post, of, served=_served_for(base, of))["counts"]

    # Finding 4 / C2: process A writes an in-day differs after its last totals
    # and stops for an explained reason; process B on the SAME instance reports
    # a clean closing line, then increments differs 5 minutes after the day with
    # B's individual differs line lost. B's post-day increment must NOT absorb A's.
    shared_b = _served("b2", of, got=1200, instance="inst-shared")
    finding4 = [
        *shared_b,
        _line(END + 5 * MINUTE, "b2", of=of, instance="inst-shared", same=1200, differs=1),
        _line(START + MINUTE, "a1", of=of, instance="inst-shared", same=20),
        _diff("gwa-from-a", of, instance="inst-shared", at=START + 2 * MINUTE),
    ]
    found4 = _day(
        finding4,
        of,
        explained=("a1",),
        served=_served_for(shared_b, of),
    )
    assert found4["whole"] and not found4["counts"]
    assert found4["wrong"] == {"differs": 1}

    # Finding 11 / C2: a differs 5 minutes before midnight, already counted in
    # the last pre-midnight totals, whose individual line remains in the 10-min
    # pre-day padding, must NOT spoil the next day.
    pre_day_totals = _served("a1", of, got=1200, differs=1)
    pre_day_totals[0] = _line(START - MINUTE, "a1", of=of, same=0, differs=1)
    pre_day_totals[1] = _line(START + MINUTE, "a1", of=of, same=1, differs=1)
    finding11 = [
        *pre_day_totals,
        _diff("gwa-before-midnight", of, instance="inst-a1", at=START - 5 * MINUTE),
    ]
    found11 = _day(finding11, of, served=_served_for(pre_day_totals, of))
    assert found11["whole"] and found11["counts"] and found11["wrong"] == {}

    # A pre-day differs on another instance with no totals lines also counts for nothing.
    found11_other = _day(
        [*base, _diff("gwa-old-inst", of, instance="inst-gone", at=START - 5 * MINUTE)],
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

    # A line whose first word is a timestamp (instance omitted) is a fault.
    ts_first_diff = f"{_iso(START + MINUTE)} fastpath.{comparison_day.DIFF_LINE[of].split('.', 1)[1]} authorization_id=gwa-no-inst\n"
    found_ts_first = _day([*base, ts_first_diff], of, served=_served_for(base, of))
    assert not found_ts_first["whole"] and not found_ts_first["counts"]
    assert found_ts_first["wrong"] == {"differs": 1}
    assert any("has no instance" in fault for fault in found_ts_first["first_of_them"])

    # Finding 4 / C7: a 23:59 differs line that first appears in totals at 00:01
    # counts ONCE (by its own line), never twice.
    late_diff_lines = [*base[:-1], _line(END + MINUTE, "a1", of=of, same=1002, differs=1), _diff("gwa-2359", of, instance="inst-a1", at=END - MINUTE)]
    found_2359 = _day(late_diff_lines, of, served=_served_for(base, of))
    assert found_2359["whole"] and not found_2359["counts"]
    assert found_2359["wrong"] == {"differs": 1} and found_2359["ends"]["differs"] == 1

    # Section 8.1: a difference that ended between the lines straddling START
    # counts against the day (while its timestamped pre-day line means no line
    # was lost, so whole stays True).
    carry_in = [
        _line(START - MINUTE, "a1", of=of, same=0),
        _line(START + MINUTE, "a1", of=of, same=1, differs=1),
        *(_line(at, "a1", of=of, same=1001, differs=1) for at in range(START + 5 * MINUTE, END, 5 * MINUTE)),
        _line(END + MINUTE, "a1", of=of, same=1002, differs=1),
        _diff("gwa-prev-2359", of, instance="inst-a1", at=START - MINUTE),
    ]
    found_carry = _day(carry_in, of, served=_served_for(carry_in, of))
    assert found_carry["whole"] and not found_carry["counts"] and found_carry["wrong"] == {"differs": 1}

    # C7: sum across processes on one instance of (last - first) within-day
    # differs exceeding timestamped within-day differs lines is a fault, and
    # both differs reported by totals count in wrong.
    p1 = _served("a1", of, got=1002, instance="inst-two", differs=1)
    p2 = [
        _line(START + 2 * MINUTE, "b2", of=of, instance="inst-two", same=1),
        _line(START + 3 * MINUTE, "b2", last=1, of=of, instance="inst-two", same=2, differs=1),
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


@pytest.mark.parametrize("of", ["settle", "heartbeat"])
def test_day_boundaries_are_half_open_start_inclusive_end_exclusive(of: str) -> None:
    """Finding 5 / C8: every in-day test is start <= t < end with millisecond
    flooring, so an event 500 us after midnight belongs only to the next day."""
    next_start, next_end = END, END + DAY
    # Two consecutive clean days for one process.
    day1_lines = _served("a1", of, got=1002)
    day2_lines = [
        _line(next_start - MINUTE, "a1", of=of, same=1001),
        _line(next_start + MINUTE, "a1", of=of, same=1002),
        *(_line(at, "a1", of=of, same=2002) for at in range(next_start + 5 * MINUTE, next_end, 5 * MINUTE)),
        _line(next_end + MINUTE, "a1", of=of, same=2003),
    ]
    # Exact Finding 5 reproducer: 500 microseconds after midnight (END + 0.5 ms),
    # floored to END. Must NOT spoil Day 1, and MUST spoil Day 2.
    end_plus_500us = (
        dt.datetime.fromtimestamp(END / 1000, tz=dt.UTC).strftime("%Y-%m-%dT%H:%M:%S") + ".000500Z"
    )
    assert comparison_day.milliseconds(end_plus_500us) == END
    diff_name = comparison_day.DIFF_LINE[of]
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
    d1_served_end, _ = comparison_day.day(
        day1_lines, of, START, END, {**_served_for(day1_lines, of), "inst-next": [END]},
    )
    assert d1_served_end["whole"] and d1_served_end["counts"]
    d2_served_start, _ = comparison_day.day(
        day2_lines, of, next_start, next_end, {**d2_served, "inst-next": [next_start]},
    )
    assert not d2_served_start["whole"] and not d2_served_start["counts"]
    assert "inst-next" in d2_served_start["ended_by_force"]

    # Totals line at END is excluded from Day 1's surely_within (so compared is
    # 999), while a differs reflected at END counts against Day 1 per section
    # 8.1 and faults when its individual differs line is missing.
    at_end_totals = [
        _line(START - MINUTE, "a1", of=of, same=0),
        _line(START + MINUTE, "a1", of=of, same=1),
        *(_line(at, "a1", of=of, same=1000) for at in range(START + 5 * MINUTE, END, 5 * MINUTE)),
        _line(END, "a1", of=of, same=1001, differs=1),
    ]
    d1_at_end, _ = comparison_day.day(at_end_totals, of, START, END, _served_for(at_end_totals, of))
    assert d1_at_end["compared"] == 999 and not d1_at_end["whole"] and not d1_at_end["counts"]
    assert d1_at_end["wrong"] == {"differs": 1}


def test_answered_and_asked_ends_are_wrong_in_a_comparison_day() -> None:
    """Finding 5 / C3: answered and every asked.* end within the day are wrong."""
    # Exact Finding 5 scenario: 1,200 same + 80 answered = 1,280 arrivals; for heartbeats too.
    for of in ("settle", "heartbeat"):
        answered_day = _day(_served("a1", of, got=1200, answered=80), of)
        assert answered_day["whole"] and not answered_day["counts"], of
        assert answered_day["wrong"] == {"answered": 80}, of

    for word in ("asked.retry", "asked.failed", "asked.unknown", "asked"):
        lines = [line.replace('"asked_end"', f'"{word}"') for line in _served("a1", "settle", got=1200, asked_end=3)]
        found = _day(lines, "settle")
        assert found["whole"] and not found["counts"]
        assert found["wrong"] == {word: 3}

    # Pre-day answered or asked.* that does not grow during the day is not wrong.
    pre_only = _served("a1", "settle", got=1200, answered=5)
    pre_only[0] = _line(START - MINUTE, "a1", of="settle", same=0, answered=5)
    pre_only[1] = _line(START + MINUTE, "a1", of="settle", same=1, answered=5)
    assert _day(pre_only, "settle")["counts"]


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
    end = text.index("\n## Turning the edge policy and the decide shadow on\n", start)
    return text[start:end]


def _counted_day_blocks() -> list[str]:
    text = RUNBOOK.read_text(encoding="utf-8")
    section = text[text.index("### 5. Steps of the weight") : text.index("### 6. The way back")]
    day = section[section.index("The comparison's counted day is a day at `100`") :]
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
    assert "late_band" in reconcile_block
    assert "FROM tr_lease_record" in reconcile_block
    assert "AND kind = 'generation'" in reconcile_block
    assert "FROM tr_gateway_authorization WHERE authorization_id IN (" in reconcile_block
    assert "payload_lease_mark" in reconcile_block
    assert "settle_origins" in reconcile_block
    assert "--priority=low" in reconcile_block
    assert "fastpath_envelope" not in reconcile_block
    assert "winner_digest" not in reconcile_block
    assert "hashlib" not in reconcile_block
    assert "base64" not in reconcile_block
    assert 'jsonPayload.MESSAGE:"fastpath edge settles: arrived="' in wires_block
    assert "(set -o pipefail;" in wires_block

    full_doc = RUNBOOK.read_text(encoding="utf-8")
    step5_text = _settle_weight_section()
    step2_text = step5_text[step5_text.index("\n2. First confirm") : step5_text.index("```bash\n   DAY_START=")]
    flat_step2 = " ".join(step2_text.split())
    assert "`close_off.py windows` (`scripts/fastpath/close_off.py`)" in flat_step2
    assert '"Closing off a day, or a size", step 3' in flat_step2
    assert "### Closing off a day, or a size" in full_doc
    assert "projection of rows read by primary key and not a search of JSON bodies" in flat_step2
    edgepolicy_src = (
        Path(__file__).resolve().parents[1] / "fastpath" / "internal" / "routingsnapshot" / "edgepolicy.go"
    ).read_text(encoding="utf-8")
    edge_ws_match = re.search(r"workspaceID\s*=\s*regexp\.MustCompile\(`([^`]+)`\)", edgepolicy_src)
    assert edge_ws_match is not None
    assert f'WS_RE = re.compile(r"{edge_ws_match.group(1)}")' in reconcile_block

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
    assert "hold each positive step for an hour and a count of settles through the edge" in flat_step5
    assert "10 at `1`, 100 at `5`, and 1,000 at each of `50` and `100`" in flat_step5
    # At 1 and 5 alone: latency and traffic read once over the step's pooled
    # hours, each backend apart; an empty pool passes nothing; the step fails
    # only past 1,000 arrived since its apply; 100 compares with every hour at 50.
    assert ("its `arrived` in its last such line before the end of the last hour read (the line's `at_ms` less "
            "than the hour's end, which the request logs also leave out) less its `arrived` in its first such line "
            "at or after the step was applied") in flat_step5
    assert ("no process's `differs` in its `fastpath edge settles total:` lines grew from its last line before the "
            "apply (zero for a process with no line before it) to its first line at least five minutes after the "
            "hour's end, or to its `last=1` line if it stopped before then") in flat_step5
    assert ("A process that stopped within the step without a `last=1` line, or for anything but a roll or "
            "replacement made by hand, leaves differences that cannot be read: once why it stopped is known, the "
            "step starts again, read as if it had been applied at the start of the next hour, its hours, count and "
            "baselines included.") in flat_step5
    assert "this gate is read no sooner than five minutes after the hour's end" in flat_step5
    assert "The count is a sum over the nodes' processes (`process=` in their" in flat_step5
    assert "A totals object with no `arrived` counts zero" in flat_step5
    assert ("Read the gates of each hour of the step once that hour has ended, the hours counted from the apply, "
            "whatever the count is by then") in flat_step5
    assert "and no sooner than 44 s after its end" in flat_step5
    assert "only once it has held for an hour, its count is met, and its gates hold" in flat_step5
    assert "the step holds and the two are read again with its next hour added" in flat_step5
    assert "with `WINDOWS` set to the step's hours, one window an hour" in flat_step5
    assert "At `1` and `5` the edge's log keeps few quick settles" in flat_step5
    assert "pool each backend's entries of all of the step's hours, each backend apart" in flat_step5
    assert "The pool of every hour held at `50`, which `100` compares with, is read the same way." in flat_step5
    assert "Neither gate passes on an empty pool" in flat_step5
    assert ("once 1,000 settles (`arrived`, as above) have gone through the edge since the step was applied"
            in flat_step5)
    assert "At `50` and `100` both gates are read each hour." in flat_step5
    assert "compare with the pool of every hour held at `50`" in flat_step5
    assert "latency gate is not read at weight `0`" in flat_step5
    assert "read from the first positive weight (`1`, `5`, `50`, `100`)" in flat_step5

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

    # R2 + R13 + K2: hourly query checks truncation against 100,000, fails when
    # truncated, and the split-window block uses a fresh mktemp -d directory
    # per backend and hour and combines underlying quick-success latencies from
    # that directory's windows only (not per-window medians).
    hourly_block = next(b for b in step5_blocks if "--limit=100000" in b)
    split_block = next(b for b in step5_blocks if "window-*.json" in b)
    assert "truncated: ($rows >= 100000)" in hourly_block
    assert "not from the windows' individual medians" in flat_step5
    assert shutil.which("jq"), "jq is required to test the runbook commands"
    jq_dir = tmp_path / "hourly_ok"
    jq_dir.mkdir()
    jq_bin = jq_dir / "bin"
    jq_bin.mkdir()
    (jq_bin / "gcloud").write_text(
        "#!/usr/bin/env bash\n"
        'printf \'[{"httpRequest":{"status":200,"latency":"0.100s"},"jsonPayload":{"statusDetails":"response_sent_by_backend"}}]\\n\'\n',
        encoding="utf-8",
    )
    (jq_bin / "gcloud").chmod(0o755)
    ok_hour = subprocess.run(  # noqa: S603
        [bash, "-c", hourly_block],
        cwd=jq_dir,
        env={**os.environ, "PATH": f"{jq_bin}:{os.environ['PATH']}"},
        capture_output=True, text=True, check=False,
    )
    assert ok_hour.returncode == 0, ok_hour.stderr
    parsed_hour = json.loads(ok_hour.stdout)
    assert parsed_hour["rows"] == 1 and parsed_hour["truncated"] is False

    trunc_hour = subprocess.run(  # noqa: S603
        [bash, "-c", hourly_block.replace(">= 100000", ">= 1")],
        cwd=jq_dir,
        env={**os.environ, "PATH": f"{jq_bin}:{os.environ['PATH']}"},
        capture_output=True, text=True, check=False,
    )
    assert trunc_hour.returncode != 0

    # K2 + R13: run two backends in the SAME working directory where the first
    # needs 3 windows (with heavy slow outliers in window-3) and the second
    # needs 2 windows whose per-window medians are 20 ms and 500 ms (avg 260 ms)
    # while its combined quick-success latencies [10, 20, 30, 500] ms have
    # median 30 ms and slow fraction 2/42. The second's figures must come from
    # its own two windows only.
    split_dir = tmp_path / "split_windows"
    split_dir.mkdir()
    split_tmp = tmp_path / "split_tmp"
    split_tmp.mkdir()
    split_bin = split_dir / "bin"
    split_bin.mkdir()
    real_mktemp = shutil.which("mktemp")
    assert real_mktemp, "mktemp is required"
    split_mktemp_log = tmp_path / "split_mktemp.log"
    (split_bin / "mktemp").write_text(
        f"#!/usr/bin/env bash\n"
        f'd="$({real_mktemp} -d "${{TMPDIR:?}}/work.XXXXXX")" || exit 1\n'
        'printf \'%s\\n\' "$d" >> "${MKTEMP_LOG:?}"\n'
        'printf \'%s\\n\' "$d"\n',
        encoding="utf-8",
    )
    (split_bin / "mktemp").chmod(0o755)
    split_fixtures = {
        ("tr-fastpath-edge-backend", "2026-12-22T10:00:00Z", "2026-12-22T10:20:00Z"): [
            {"httpRequest": {"status": 200, "latency": "0.010s"}, "jsonPayload": {"statusDetails": "response_sent_by_backend"}},
        ],
        ("tr-fastpath-edge-backend", "2026-12-22T10:20:00Z", "2026-12-22T10:40:00Z"): [
            {"httpRequest": {"status": 200, "latency": "0.020s"}, "jsonPayload": {"statusDetails": "response_sent_by_backend"}},
        ],
        ("tr-fastpath-edge-backend", "2026-12-22T10:40:00Z", "2026-12-22T11:00:00Z"): [
            *({"httpRequest": {"status": 200, "latency": "0.900s"}, "jsonPayload": {"statusDetails": "response_sent_by_backend"}} for _ in range(5)),
            *({"httpRequest": {"status": 200, "latency": "1.500s"}, "jsonPayload": {"statusDetails": "response_sent_by_backend"}} for _ in range(10)),
        ],
        ("trusted-router-control-terminal-c1-backend", "2026-12-22T10:00:00Z", "2026-12-22T10:30:00Z"): [
            {"httpRequest": {"status": 200, "latency": "0.010s"}, "jsonPayload": {"statusDetails": "response_sent_by_backend"}},
            {"httpRequest": {"status": 200, "latency": "0.020s"}, "jsonPayload": {"statusDetails": "response_sent_by_backend"}},
            {"httpRequest": {"status": 200, "latency": "0.030s"}, "jsonPayload": {"statusDetails": "response_sent_by_backend"}},
        ],
        ("trusted-router-control-terminal-c1-backend", "2026-12-22T10:30:00Z", "2026-12-22T11:00:00Z"): [
            {"httpRequest": {"status": 200, "latency": "0.500s"}, "jsonPayload": {"statusDetails": "response_sent_by_backend"}},
            {"httpRequest": {"status": 200, "latency": "1.200s"}, "jsonPayload": {"statusDetails": "response_sent_by_backend"}},
            {"httpRequest": {"status": 200, "latency": "1.500s"}, "jsonPayload": {"statusDetails": "response_sent_by_backend"}},
        ],
    }
    split_data_path = tmp_path / "split_fixtures.json"
    split_data_path.write_text(
        json.dumps({"|".join(k): v for k, v in split_fixtures.items()}),
        encoding="utf-8",
    )
    (split_bin / "gcloud").write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, re, sys\n"
        "query = sys.argv[3]\n"
        "assert 'httpRequest.requestUrl=~\"^https?://[^/?#]+/internal/gateway/settle([?].*)?$\"' in query, query\n"
        "backend = re.search(r'backend_service_name=\"([^\"]+)\"', query).group(1)\n"
        "start = re.search(r'timestamp>=\"([^\"]+)\"', query).group(1)\n"
        "end = re.search(r'timestamp<\"([^\"]+)\"', query).group(1)\n"
        "fixtures = json.loads(open(os.environ['SPLIT_FIXTURES'], encoding='utf-8').read())\n"
        "print(json.dumps(fixtures[f'{backend}|{start}|{end}']))\n",
        encoding="utf-8",
    )
    (split_bin / "gcloud").chmod(0o755)
    split_base_env = {
        **os.environ,
        "PATH": f"{split_bin}:{os.environ['PATH']}",
        "TMPDIR": str(split_tmp),
        "MKTEMP_LOG": str(split_mktemp_log),
        "SPLIT_FIXTURES": str(split_data_path),
    }

    b1_res = subprocess.run(  # noqa: S603
        [bash, "-c", split_block],
        cwd=split_dir,
        env={
            **split_base_env,
            "BACKEND": "tr-fastpath-edge-backend",
            "WINDOWS": "2026-12-22T10:00:00Z,2026-12-22T10:20:00Z 2026-12-22T10:20:00Z,2026-12-22T10:40:00Z 2026-12-22T10:40:00Z,2026-12-22T11:00:00Z",
        },
        capture_output=True, text=True, check=False,
    )
    assert b1_res.returncode == 0, b1_res.stdout + b1_res.stderr
    b1_out = json.loads(b1_res.stdout)
    assert b1_out["rows"] == 17
    assert b1_out["quick_median_ms"] == 900
    assert b1_out["slow"] == 10
    assert b1_out["all"] == 80

    b2_res = subprocess.run(  # noqa: S603
        [bash, "-c", split_block],
        cwd=split_dir,
        env={
            **split_base_env,
            "BACKEND": "trusted-router-control-terminal-c1-backend",
            "WINDOWS": "2026-12-22T10:00:00Z,2026-12-22T10:30:00Z 2026-12-22T10:30:00Z,2026-12-22T11:00:00Z",
        },
        capture_output=True, text=True, check=False,
    )
    assert b2_res.returncode == 0, b2_res.stdout + b2_res.stderr
    comb_out = json.loads(b2_res.stdout)
    assert comb_out["rows"] == 6
    assert comb_out["quick_median_ms"] == 30
    assert comb_out["slow"] == 2
    assert comb_out["all"] == 42
    assert [p.name for p in split_dir.iterdir()] == ["bin"]
    assert list(split_tmp.iterdir()) == []
    split_dirs_made = split_mktemp_log.read_text(encoding="utf-8").splitlines()
    assert len(split_dirs_made) == 2 and len(set(split_dirs_made)) == 2
    assert all(not Path(d).exists() for d in split_dirs_made)
    assert "mktemp -d" in split_block

    # Any individual window reaching the limit fails closed.
    trunc_split = subprocess.run(  # noqa: S603
        [bash, "-c", split_block.replace(">= 100000", ">= 3")],
        cwd=split_dir,
        env={
            **split_base_env,
            "BACKEND": "trusted-router-control-terminal-c1-backend",
            "WINDOWS": "2026-12-22T10:00:00Z,2026-12-22T10:30:00Z 2026-12-22T10:30:00Z,2026-12-22T11:00:00Z",
        },
        capture_output=True, text=True, check=False,
    )
    assert trunc_split.returncode != 0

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
    # late_band, and the least that the edge must have seen.
    assert "DAY_START <= acked < DAY_END" in flat_step5
    assert "edge_count >= day_count - late_band" in flat_step5
    assert "a retry is a second request for one winner" in flat_step5
    assert "bounds the read" in flat_step5
    assert "finished before `T`" in flat_step5

    # Execute the runbook's reconciliation block against stub gcloud for a clean
    # day with: in-day winners whose owner and gateway ids differ, a 23:59:59
    # winner finishing at 00:00:01 (in-day and in late_band), a pre-day
    # winner acked 30 s before DAY_START, ten genuine next-day winners read
    # before T (integrity-checked, excluded from day counts), a refund winner
    # without acked, bad origins, missing acked, and duplicate winners.
    fake_sql_mod = tmp_path / "fake_spanner_sql.py"
    fake_sql_mod.write_text(
        "from __future__ import annotations\n"
        "import base64, datetime as dt, json, re\n"
        "from collections.abc import Mapping, Sequence\n"
        "from typing import Any\n\n"
        + inspect.getsource(_eval_spanner_sql)
        + "\n",
        encoding="utf-8",
    )

    def _encode_tables(tables: Mapping[str, Sequence[Mapping[str, Any]]]) -> dict[str, list[dict[str, Any]]]:
        out: dict[str, list[dict[str, Any]]] = {}
        for tname, rows in tables.items():
            encoded_rows: list[dict[str, Any]] = []
            for row in rows:
                item: dict[str, Any] = {}
                for k, v in row.items():
                    item[k] = {"__b64__": base64.b64encode(v).decode("ascii")} if isinstance(v, bytes) else v
                encoded_rows.append(item)
            out[tname] = encoded_rows
        return out

    rec_dir = tmp_path / "reconcile"
    rec_dir.mkdir()
    (rec_dir / "apart.txt").write_text("row-apart-1\n", encoding="utf-8")
    rec_bin = rec_dir / "bin"
    rec_bin.mkdir()
    (rec_bin / "gcloud").write_text(
        "#!/usr/bin/env python3\n"
        "import base64, json, os, sys\n"
        f"sys.path.insert(0, {str(tmp_path)!r})\n"
        "import fake_spanner_sql\n"
        "sql = next(a.split('=', 1)[1] for a in sys.argv[1:] if a.startswith('--sql='))\n"
        "with open(os.environ['REC_SQL_LOG'], 'a', encoding='utf-8') as log:\n"
        "    log.write(sql + '\\n')\n"
        "raw = json.loads(open(os.environ['REC_DATA'], encoding='utf-8').read())\n"
        "tables = {\n"
        "    t: [{k: base64.b64decode(v['__b64__']) if isinstance(v, dict) and '__b64__' in v else v for k, v in r.items()} for r in rows]\n"
        "    for t, rows in raw.items()\n"
        "}\n"
        "print(json.dumps(fake_spanner_sql._eval_spanner_sql(sql, tables)))\n",
        encoding="utf-8",
    )
    (rec_bin / "gcloud").chmod(0o755)

    w_early, r_early, a_early = _reconcile_settle_fixture(
        "ws-made-up", "lease-1", "lease-auth-pre-day", "row-pre-day",
        origin="async_v1", acked="2026-12-22T23:59:30Z",
    )
    w_m1, r_m1, a_m1 = _reconcile_settle_fixture(
        "ws-made-up", "lease-1", "lease-auth-marked-1", "row-marked-1",
        origin="async_v1", acked="2026-12-23T00:59:59Z",
    )
    w_m2, r_m2, a_m2 = _reconcile_settle_fixture(
        "ws-made-up", "lease-1", "lease-auth-marked-2", "row-marked-2",
        origin="older", acked="2026-12-23T00:59:59Z",
    )
    w_unm, r_unm, a_unm = _reconcile_settle_fixture(
        "ws-made-up", "lease-1", "lease-auth-unmarked-1", "row-3",
        origin="async_v1", acked="2026-12-23T00:59:59Z", mark=None,
    )
    w_late, r_late, a_late = _reconcile_settle_fixture(
        "ws-made-up", "lease-1", "lease-auth-after-midnight", "row-after-midnight",
        origin="async_v1", acked="2026-12-23T23:59:59Z",
    )
    next_fixtures = [
        _reconcile_settle_fixture(
            "ws-made-up", "lease-1", f"lease-auth-next-day-{n}", f"row-next-day-{n}",
            origin="async_v1", acked="2026-12-24T00:01:00Z",
        )
        for n in range(1, 11)
    ]
    assert a_early and a_m1 and a_m2 and a_unm and a_late
    pre_day_pack = json.dumps({"v": 1, "winners": [w_early]}).encode("utf-8")
    clean_pack = json.dumps({
        "v": 1,
        "winners": [w_m1, w_m2, w_unm, {"a": "lease-auth-refund-1", "kind": "refund", "charge": 0, "work": {}}],
    }).encode("utf-8")
    late_band_pack = json.dumps({"v": 1, "winners": [w_late]}).encode("utf-8")
    next_day_pack = json.dumps({"v": 1, "winners": [w for w, _, _ in next_fixtures]}).encode("utf-8")
    apart_row_dict: dict[str, Any] = {
        "authorization_id": "row-apart-1",
        "workspace_id": "ws-made-up",
        "lease_id": "lease-1",
        "lease_mark": "settle",
        "settled": True,
        "finalization_outcome": "settled",
        "settle_origins": ["sync"],
        "payload": json.dumps({"id": "row-apart-1", "workspace_id": "ws-made-up", "lease_mark": "settle"}),
    }
    clean_tables: dict[str, list[dict[str, Any]]] = {
        "tr_lease_winners": [
            {"workspace_id": "ws-made-up", "lease_id": "lease-1", "commit_version": 1, "work_done_at": "2026-12-23T00:00:02Z", "pack": pre_day_pack},
            {"workspace_id": "ws-made-up", "lease_id": "lease-1", "commit_version": 2, "work_done_at": "2026-12-23T01:00:00Z", "pack": clean_pack},
            # R8 + K3: settle acked at 23:59:59 whose work finished at 00:00:01.
            {"workspace_id": "ws-made-up", "lease_id": "lease-1", "commit_version": 3, "work_done_at": "2026-12-24T00:00:01Z", "pack": late_band_pack},
            # K3: ten genuine next-day winners read before T.
            {"workspace_id": "ws-made-up", "lease_id": "lease-1", "commit_version": 4, "work_done_at": "2026-12-24T00:02:00Z", "pack": next_day_pack},
        ],
        "tr_lease_record": [r_early, r_m1, r_m2, r_unm, r_late, *(r for _, r, _ in next_fixtures)],
        "tr_gateway_authorization": [
            a_early, a_m1, a_m2, a_unm, a_late,
            *(a for _, _, a in next_fixtures if a is not None),
            apart_row_dict,
        ],
    }
    clean_data = _encode_tables(clean_tables)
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
    # K3: ten next-day winners read before T and the pre-day winner do NOT
    # enter marked_winners_by_origin; the 23:59:59 settle IS in late_band.
    # The 23:59:30 settle counts as out of the day.
    assert rec_out["marked_winners_by_origin"] == {"async_v1": 2, "older": 1}
    assert rec_out["late_band"] == {"async_v1": 1}
    assert rec_out["unmarked_winners"] == 1
    assert rec_out["unmarked_late_band"] == 0
    assert rec_out["load"] == 0
    assert rec_out["out_of_day_winners"] == 11
    assert rec_out["apart_rows"] == {"settle:settled:sync": 1}
    assert rec_out["problem_count"] == 0
    # K4: verify SQL query bounds work_done_at by [DAY_START - 120s, T], not DAY_END.
    pack_sql = rec_sql_log.read_text(encoding="utf-8").splitlines()[0]
    assert "work_done_at >= TIMESTAMP '2026-12-22T23:58:00Z'" in pack_sql
    assert "work_done_at <= TIMESTAMP '2026-12-24T00:15:00Z'" in pack_sql
    assert "work_done_at < TIMESTAMP '2026-12-24T00:00:00Z'" not in pack_sql

    # K3 integrity preservation: a fault on a next-day winner read before T is
    # still caught even though next-day winners do not enter day counts.
    bad_next_day = json.loads(json.dumps(clean_data))
    bad_next_day["tr_gateway_authorization"][5]["settle_origins"] = ["edge"]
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
        work_obj: dict[str, object] = {"v": 1, "est": 110, "digest": w_late["work"]["digest"], "origin": "async_v1"}
        if bad_acked != "MISSING":
            work_obj["acked"] = bad_acked
        bad_pack_bytes = json.dumps({
            "v": 1,
            "winners": [{"a": "lease-auth-after-midnight", "kind": "settle", "charge": 100, "work": work_obj}],
        }).encode("utf-8")
        missing_acked["tr_lease_winners"][2]["pack"] = {"__b64__": base64.b64encode(bad_pack_bytes).decode("ascii")}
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
    for pack_row in edge_refund["tr_lease_winners"]:
        pack = json.loads(base64.b64decode(pack_row["pack"]["__b64__"]).decode("utf-8"))
        for winner in pack["winners"]:
            if winner["a"] == "lease-auth-refund-1":
                winner["work"]["origin"] = "edge"
        pack_row["pack"] = {"__b64__": base64.b64encode(json.dumps(pack).encode("utf-8")).decode("ascii")}
    rec_data.write_text(json.dumps(edge_refund), encoding="utf-8")
    refund_res = subprocess.run(  # noqa: S603
        [bash, "-c", reconcile_block],
        cwd=rec_dir, env=rec_env, capture_output=True, text=True, check=False,
    )
    assert refund_res.returncode == 1, refund_res.stdout + refund_res.stderr
    assert any("lease-auth-refund-1" in p and "edge" in p for p in json.loads(refund_res.stdout)["problems"])

    # An unmarked winner whose pack says "edge" is a fault, whatever its row's mark.
    edge_unmarked = json.loads(json.dumps(clean_data))
    for pack_row in edge_unmarked["tr_lease_winners"]:
        pack = json.loads(base64.b64decode(pack_row["pack"]["__b64__"]).decode("utf-8"))
        for winner in pack["winners"]:
            if winner["a"] == "lease-auth-unmarked-1":
                winner["work"]["origin"] = "edge"
        pack_row["pack"] = {"__b64__": base64.b64encode(json.dumps(pack).encode("utf-8")).decode("ascii")}
    rec_data.write_text(json.dumps(edge_unmarked), encoding="utf-8")
    edge_res = subprocess.run(  # noqa: S603
        [bash, "-c", reconcile_block],
        cwd=rec_dir, env=rec_env, capture_output=True, text=True, check=False,
    )
    assert edge_res.returncode == 1, edge_res.stdout + edge_res.stderr
    edge_out = json.loads(edge_res.stdout)
    assert any("lease-auth-unmarked-1" in p and "edge" in p for p in edge_out["problems"]), edge_out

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
    bad_data["tr_gateway_authorization"][1]["settle_origins"] = ["edge"]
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
    w_m1_older = json.loads(json.dumps(w_m1))
    w_m1_older["work"]["origin"] = "older"
    dup_conflict = json.loads(json.dumps(clean_data))
    dup_conflict["tr_lease_winners"] = _encode_tables({
        "tr_lease_winners": [
            {"workspace_id": "ws-made-up", "lease_id": "lease-1", "commit_version": 1, "work_done_at": "2026-12-23T01:00:00Z", "pack": json.dumps({"v": 1, "winners": [w_m1_older]}).encode("utf-8")},
            {"workspace_id": "ws-made-up", "lease_id": "lease-1", "commit_version": 2, "work_done_at": "2026-12-23T01:05:00Z", "pack": json.dumps({"v": 1, "winners": [w_m1]}).encode("utf-8")},
        ],
    })["tr_lease_winners"]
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
    dup_same["tr_lease_winners"] = _encode_tables({
        "tr_lease_winners": [
            {"workspace_id": "ws-made-up", "lease_id": "lease-1", "commit_version": 1, "work_done_at": "2026-12-23T01:00:00Z", "pack": json.dumps({"v": 1, "winners": [w_m1]}).encode("utf-8")},
            {"workspace_id": "ws-made-up", "lease_id": "lease-1", "commit_version": 2, "work_done_at": "2026-12-23T01:05:00Z", "pack": json.dumps({"v": 1, "winners": [w_m1]}).encode("utf-8")},
        ],
    })["tr_lease_winners"]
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
    initial_packs: list[dict[str, Any]] = []
    k4_records_list: list[dict[str, Any]] = []
    k4_auths_list: list[dict[str, Any]] = []
    for idx in range(440):
        done_ts = (base_ts + dt.timedelta(seconds=idx)).strftime("%Y-%m-%dT%H:%M:%SZ")
        acked_ts = (base_ts + dt.timedelta(seconds=idx)).strftime("%Y-%m-%dT%H:%M:%SZ")
        ws = f"ws-{idx:04d}"
        lease_aid = f"lease-auth-k4-day-{idx:04d}"
        row_aid = f"row-k4-day-{idx:04d}"
        w_item, r_item, a_item = _reconcile_settle_fixture(
            ws, "lease-k4", lease_aid, row_aid, origin="async_v1", acked=acked_ts,
        )
        assert a_item is not None
        initial_packs.append({
            "workspace_id": ws, "lease_id": "lease-k4", "commit_version": idx + 1,
            "work_done_at": done_ts, "pack": json.dumps({"v": 1, "winners": [w_item]}).encode("utf-8"),
        })
        k4_records_list.append(r_item)
        k4_auths_list.append(a_item)
    for idx in range(10):
        done_ts = t_str if idx == 9 else f"2026-12-24T00:14:{idx:02d}Z"
        ws = f"ws-t-{idx:04d}"
        lease_aid = f"lease-auth-k4-pre-t-{idx:04d}"
        row_aid = f"row-k4-pre-t-{idx:04d}"
        w_item, r_item, a_item = _reconcile_settle_fixture(
            ws, "lease-k4", lease_aid, row_aid, origin="async_v1", acked="2026-12-24T00:05:00Z",
        )
        assert a_item is not None
        initial_packs.append({
            "workspace_id": ws, "lease_id": "lease-k4", "commit_version": idx + 1,
            "work_done_at": done_ts, "pack": json.dumps({"v": 1, "winners": [w_item]}).encode("utf-8"),
        })
        k4_records_list.append(r_item)
        k4_auths_list.append(a_item)
    # A pre-day settle whose work was done before DAY_START is read and
    # counted in its band; a pack done before the read's start is not read.
    for suffix, done_ts, acked_ts in (
        ("pre-day", "2026-12-22T23:59:31Z", "2026-12-22T23:59:30Z"),
        ("before-read", "2026-12-22T23:57:59Z", "2026-12-22T23:57:58Z"),
        ("just-after-t", "2026-12-24T00:15:00.000000001Z", "2026-12-24T00:10:00Z"),
    ):
        lease_aid = f"lease-auth-k4-{suffix}"
        row_aid = f"row-k4-{suffix}"
        w_item, r_item, a_item = _reconcile_settle_fixture(
            "ws-k4-edge", "lease-k4", lease_aid, row_aid, origin="async_v1", acked=acked_ts,
        )
        assert a_item is not None
        initial_packs.append({
            "workspace_id": "ws-k4-edge", "lease_id": "lease-k4", "commit_version": len(initial_packs) + 1,
            "work_done_at": done_ts, "pack": json.dumps({"v": 1, "winners": [w_item]}).encode("utf-8"),
        })
        k4_records_list.append(r_item)
        k4_auths_list.append(a_item)
    k4_state_path = k4_dir / "state.json"
    k4_state_path.write_text(
        json.dumps({
            "tables": _encode_tables({
                "tr_lease_winners": initial_packs,
                "tr_lease_record": k4_records_list,
                "tr_gateway_authorization": k4_auths_list,
            }),
            "page_calls": 0, "added_after_t": 0, "seen_record_ids": [], "seen_auth_ids": [],
        }),
        encoding="utf-8",
    )
    (k4_bin / "gcloud").write_text(
        "#!/usr/bin/env python3\n"
        "import base64, datetime as dt, json, os, re, sys\n"
        f"sys.path.insert(0, {str(tmp_path)!r})\n"
        "import fake_spanner_sql\n"
        "sql = next(a.split('=', 1)[1] for a in sys.argv[1:] if a.startswith('--sql='))\n"
        "state_path = os.environ['K4_STATE']\n"
        "state = json.loads(open(state_path, encoding='utf-8').read())\n"
        "tables = {\n"
        "    t: [{k: base64.b64decode(v['__b64__']) if isinstance(v, dict) and '__b64__' in v else v for k, v in r.items()} for r in rows]\n"
        "    for t, rows in state['tables'].items()\n"
        "}\n"
        "if 'tr_lease_winners' in sql:\n"
        "    state['page_calls'] += 1\n"
        "    if state['page_calls'] > 10:\n"
        "        raise SystemExit('unbounded pagination did not terminate')\n"
        "    result = fake_spanner_sql._eval_spanner_sql(sql, tables)\n"
        "    base_after = dt.datetime(2026, 12, 24, 0, 15, 1, tzinfo=dt.UTC) + dt.timedelta(seconds=state['added_after_t'])\n"
        "    for j in range(200):\n"
        "        n = state['added_after_t'] + j\n"
        "        ts_s = (base_after + dt.timedelta(seconds=j)).strftime('%Y-%m-%dT%H:%M:%SZ')\n"
        "        ws_post = f'ws-post-{n:05d}'\n"
        "        lease_aid = f'lease-auth-after-t-{n:05d}'\n"
        "        row_aid = f'row-after-t-{n:05d}'\n"
        "        rec_body = json.dumps({'v': 1, 'kind': 'settle', 'authorization_id': row_aid, 'workspace_id': ws_post}).encode('utf-8')\n"
        "        pack_bytes = json.dumps({'v': 1, 'winners': [{'a': lease_aid, 'kind': 'settle', 'charge': 100, 'work': {'v': 1, 'est': 110, 'origin': 'async_v1', 'acked': ts_s}}]}).encode('utf-8')\n"
        "        state['tables']['tr_lease_winners'].append({'workspace_id': ws_post, 'lease_id': 'lease-post', 'commit_version': n + 1, 'work_done_at': ts_s, 'pack': {'__b64__': base64.b64encode(pack_bytes).decode('ascii')}})\n"
        "        state['tables']['tr_lease_record'].append({'authorization_id': lease_aid, 'kind': 'generation', 'workspace_id': ws_post, 'lease_id': 'lease-post', 'outcome': 'settled', 'body': {'__b64__': base64.b64encode(rec_body).decode('ascii')}})\n"
        "        state['tables']['tr_gateway_authorization'].append({'authorization_id': row_aid, 'workspace_id': ws_post, 'lease_id': 'lease-post', 'lease_mark': 'settle', 'settled': True, 'finalization_outcome': 'settled', 'settle_origins': ['async_v1'], 'payload': json.dumps({'id': row_aid, 'workspace_id': ws_post, 'lease_mark': 'settle'})})\n"
        "    state['added_after_t'] += 200\n"
        "    open(state_path, 'w', encoding='utf-8').write(json.dumps(state))\n"
        "    print(json.dumps(result))\n"
        "else:\n"
        "    asked = re.findall(r\"'([^']+)'\", sql.split('IN (', 1)[1].split(')', 1)[0])\n"
        "    if 'tr_lease_record' in sql:\n"
        "        state['seen_record_ids'].extend(asked)\n"
        "    else:\n"
        "        state['seen_auth_ids'].extend(asked)\n"
        "    open(state_path, 'w', encoding='utf-8').write(json.dumps(state))\n"
        "    print(json.dumps(fake_spanner_sql._eval_spanner_sql(sql, tables)))\n",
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
    assert k4_out["problem_count"] == 0
    assert len(k4_final_state["seen_record_ids"]) == 451
    assert len(k4_final_state["seen_auth_ids"]) == 451
    assert "lease-auth-k4-pre-day" in k4_final_state["seen_record_ids"]
    assert "row-k4-pre-day" in k4_final_state["seen_auth_ids"]
    assert "row-k4-before-read" not in k4_final_state["seen_auth_ids"]
    assert "row-k4-just-after-t" not in k4_final_state["seen_auth_ids"]
    assert "row-k4-pre-t-0009" in k4_final_state["seen_auth_ids"]
    assert not any(aid.startswith("row-after-t-") for aid in k4_final_state["seen_auth_ids"])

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
        "        print(json.dumps({'timeSeries': [{'resource': {'labels': {'location': 'us-central1', 'revision_name': 'trusted-router-02000-new'}}, 'points': [{'value': {'int64Value': '2'}}]}], 'nextPageToken': 'tok-page-2'}))\n"
        "    else:\n"
        "        print(json.dumps({'timeSeries': [{'resource': {'labels': {'location': 'europe-west4', 'revision_name': 'trusted-router-01999-old'}}, 'points': [{'value': {'int64Value': '3'}}]}]}))\n"
        "else:\n"
        "    if not is_page2:\n"
        "        print(json.dumps({'timeSeries': [{'points': [{'value': {'int64Value': '7500'}}]}], 'nextPageToken': 'tok-page-2'}))\n"
        "    else:\n"
        "        print(json.dumps({'timeSeries': [{'points': [{'value': {'int64Value': '1200'}}]}]}))\n",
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
            env={**os.environ, "PATH": f"{sbin}:{os.environ['PATH']}"},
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
        "hourly_gate",
        hourly_block,
        gcloud_body=(
            "#!/usr/bin/env bash\n"
            'printf \'[{"httpRequest":{"status":200,"latency":"0.100s"},"jsonPayload":{"statusDetails":"response_sent_by_backend"}}]\\n\'\n'
            "exit 1\n"
        ),
    )
    _run_failing_read(
        "split_window_gate",
        split_block,
        gcloud_body=(
            "#!/usr/bin/env bash\n"
            'printf \'[{"httpRequest":{"status":200,"latency":"0.100s"},"jsonPayload":{"statusDetails":"response_sent_by_backend"}}]\\n\'\n'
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
    # revision instance counting, and names existing route tests.
    assert "Marking settles" not in step6
    assert "Stopping, and going back" not in step6
    headings = {m.group(1).strip() for m in re.finditer(r"^#{2,4}\s+(.+)$", full_doc, flags=re.M)}
    for ref in (
        "Pinning a release",
        "Backfilling `lease_id` and running the lease census",
        "1. The old-writer wait",
    ):
        assert ref in step6 and ref in headings, ref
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


_UNSET = object()


def _eval_spanner_sql(
    sql: str,
    tables: Mapping[str, Sequence[Mapping[str, Any]]],
) -> dict[str, Any]:
    """Evaluate a SELECT over fake Spanner tables, returning only the columns
    and expressions that the statement actually projects."""

    def split_top(text: str, sep: str) -> list[str]:
        parts: list[str] = []
        depth = 0
        in_str = False
        start = 0
        i = 0
        n = len(text)
        sep_len = len(sep)
        while i < n:
            ch = text[i]
            if in_str:
                if ch == "'":
                    if i + 1 < n and text[i + 1] == "'":
                        i += 2
                        continue
                    in_str = False
                i += 1
                continue
            if ch == "'":
                in_str = True
                i += 1
                continue
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            elif depth == 0 and text[i : i + sep_len].upper() == sep.upper():
                if sep.isalpha():
                    before_ok = i == 0 or not (text[i - 1].isalnum() or text[i - 1] == "_")
                    after_ok = i + sep_len == n or not (text[i + sep_len].isalnum() or text[i + sep_len] == "_")
                    if not (before_ok and after_ok):
                        i += 1
                        continue
                parts.append(text[start:i].strip())
                i += sep_len
                start = i
                continue
            i += 1
        parts.append(text[start:].strip())
        return parts

    def find_top_kw(text: str, kw: str, *, last: bool = False) -> int:
        depth = 0
        in_str = False
        i = 0
        n = len(text)
        klen = len(kw)
        found = -1
        while i < n:
            ch = text[i]
            if in_str:
                if ch == "'":
                    if i + 1 < n and text[i + 1] == "'":
                        i += 2
                        continue
                    in_str = False
                i += 1
                continue
            if ch == "'":
                in_str = True
                i += 1
                continue
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            elif depth == 0 and text[i : i + klen].upper() == kw.upper():
                before_ok = i == 0 or not (text[i - 1].isalnum() or text[i - 1] == "_")
                after_ok = i + klen == n or not (text[i + klen].isalnum() or text[i + klen] == "_")
                if before_ok and after_ok:
                    found = i
                    if not last:
                        return found
            i += 1
        return found

    def matching_paren(text: str, open_idx: int) -> int:
        depth = 0
        in_str = False
        i = open_idx
        n = len(text)
        while i < n:
            ch = text[i]
            if in_str:
                if ch == "'":
                    if i + 1 < n and text[i + 1] == "'":
                        i += 2
                        continue
                    in_str = False
                i += 1
                continue
            if ch == "'":
                in_str = True
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    return i
            i += 1
        raise AssertionError(f"unmatched paren in SQL: {text}")

    def ts_ns(raw: str) -> int:
        m = re.fullmatch(r"([0-9-]+T[0-9:]+)(?:[.]([0-9]{1,9}))?Z", raw)
        assert m, raw
        base = dt.datetime.fromisoformat(m.group(1) + "+00:00")
        return int(base.timestamp()) * 10**9 + int((m.group(2) or "").ljust(9, "0"), 10)

    def strip_parens(expr: str) -> str:
        s = expr.strip()
        while s.startswith("(") and matching_paren(s, 0) == len(s) - 1:
            s = s[1:-1].strip()
        return s

    def sql_and(a: Any, b: Any) -> Any:
        if a is False or b is False:
            return False
        if a is None or b is None:
            return None
        return bool(a) and bool(b)

    def sql_or(a: Any, b: Any) -> Any:
        if a is True or b is True:
            return True
        if a is None or b is None:
            return None
        return bool(a) or bool(b)

    def eval_expr(expr: str, row: Mapping[str, Any]) -> Any:
        s = strip_parens(expr)
        or_parts = split_top(s, "OR")
        if len(or_parts) > 1:
            acc: Any = False
            for part in or_parts:
                acc = sql_or(acc, eval_expr(part, row))
            return acc
        and_parts = split_top(s, "AND")
        if len(and_parts) > 1:
            acc = True
            for part in and_parts:
                acc = sql_and(acc, eval_expr(part, row))
            return acc
        m_null = re.match(r"^(.*)\s+IS\s+(NOT\s+)?NULL$", s, flags=re.I | re.S)
        if m_null and find_top_kw(s, "IS", last=True) != -1:
            idx = find_top_kw(s, "IS", last=True)
            tail = s[idx:].strip().upper()
            if tail == "IS NULL":
                return eval_expr(s[:idx], row) is None
            if tail == "IS NOT NULL":
                return eval_expr(s[:idx], row) is not None
        for op in ("!=", ">=", "="):
            parts = split_top(s, op)
            if len(parts) == 2:
                left = eval_expr(parts[0], row)
                right = eval_expr(parts[1], row)
                if left is None or right is None:
                    return None
                if op == "!=":
                    return left != right
                if op == ">=":
                    return left >= right
                return left == right
        upper = s.upper()
        if upper == "NULL":
            return None
        if upper == "TRUE":
            return True
        if upper == "FALSE":
            return False
        if re.fullmatch(r"-?[0-9]+", s):
            return int(s)
        if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
            return s[1:-1].replace("''", "'")
        fn_match = re.match(r"^([A-Za-z_][A-Za-z0-9_.]*)\s*\(", s)
        if fn_match and matching_paren(s, fn_match.end() - 1) == len(s) - 1:
            fname = fn_match.group(1).upper()
            inner = s[fn_match.end() : -1].strip()
            if fname == "SAFE_CAST":
                as_idx = find_top_kw(inner, "AS", last=True)
                assert as_idx != -1, s
                target_type = inner[as_idx + 2 :].strip().upper()
                assert target_type == "INT64", s
                val = eval_expr(inner[:as_idx], row)
                if isinstance(val, str) and re.fullmatch(r"-?(?:0|[1-9][0-9]*)", val):
                    num = int(val)
                    return num if -(1 << 63) <= num < (1 << 63) else None
                return None
            args = split_top(inner, ",")
            if fname == "IF":
                assert len(args) == 3, s
                cond = eval_expr(args[0], row)
                return eval_expr(args[1], row) if cond is True else eval_expr(args[2], row)
            if fname == "COALESCE":
                for arg in args:
                    val = eval_expr(arg, row)
                    if val is not None:
                        return val
                return None
            if fname == "SAFE_CONVERT_BYTES_TO_STRING":
                assert len(args) == 1, s
                val = eval_expr(args[0], row)
                if val is None:
                    return None
                assert isinstance(val, bytes), f"expected BYTES column for {s}, got {type(val).__name__}"
                return val.decode("utf-8", errors="replace")
            if fname == "SAFE.PARSE_JSON":
                assert len(args) == 1, s
                val = eval_expr(args[0], row)
                if val is None:
                    return None
                assert isinstance(val, str), f"expected STRING for SAFE.PARSE_JSON, got {type(val).__name__}"
                try:
                    return ("_json", json.loads(val))
                except ValueError:
                    return None
            if fname == "JSON_VALUE":
                assert len(args) == 2, s
                src = eval_expr(args[0], row)
                path = eval_expr(args[1], row)
                if src is None or path is None:
                    return None
                assert isinstance(path, str) and path.startswith("$."), path
                key = path[2:]
                if isinstance(src, tuple) and len(src) == 2 and src[0] == "_json":
                    doc = src[1]
                else:
                    assert isinstance(src, str), f"expected STRING/JSON for JSON_VALUE, got {type(src).__name__}"
                    try:
                        doc = json.loads(src)
                    except ValueError:
                        return None
                if not isinstance(doc, dict) or key not in doc:
                    return None
                val = doc[key]
                if val is None or isinstance(val, (dict, list)):
                    return None
                if isinstance(val, bool):
                    return "true" if val else "false"
                return str(val)
            if fname == "JSON_QUERY":
                assert len(args) == 2, s
                src = eval_expr(args[0], row)
                path = eval_expr(args[1], row)
                if src is None or path is None:
                    return None
                assert isinstance(path, str) and path.startswith("$."), path
                key = path[2:]
                if isinstance(src, tuple) and len(src) == 2 and src[0] == "_json":
                    doc = src[1]
                    if not isinstance(doc, dict) or key not in doc:
                        return None
                    return ("_json", doc[key])
                assert isinstance(src, str), f"expected STRING/JSON for JSON_QUERY, got {type(src).__name__}"
                try:
                    doc = json.loads(src)
                except ValueError:
                    return None
                if not isinstance(doc, dict) or key not in doc:
                    return None
                return json.dumps(doc[key], separators=(",", ":"))
            if fname == "JSON_TYPE":
                assert len(args) == 1, s
                val = eval_expr(args[0], row)
                if val is None:
                    return None
                assert isinstance(val, tuple) and len(val) == 2 and val[0] == "_json", val
                inner_v = val[1]
                if inner_v is None:
                    return "null"
                if isinstance(inner_v, bool):
                    return "boolean"
                if isinstance(inner_v, (int, float)):
                    return "number"
                if isinstance(inner_v, str):
                    return "string"
                if isinstance(inner_v, list):
                    return "array"
                if isinstance(inner_v, dict):
                    return "object"
                raise AssertionError(f"unexpected JSON value: {inner_v!r}")
            if fname == "JSON_REMOVE":
                assert len(args) >= 2, s
                val = eval_expr(args[0], row)
                if val is None:
                    return None
                assert isinstance(val, tuple) and len(val) == 2 and val[0] == "_json", val
                if not isinstance(val[1], dict):
                    return val
                copied = dict(val[1])
                for path_arg in args[1:]:
                    p = eval_expr(path_arg, row)
                    assert isinstance(p, str) and p.startswith("$."), p
                    copied.pop(p[2:], None)
                return ("_json", copied)
            if fname == "TO_JSON_STRING":
                assert len(args) == 1, s
                val = eval_expr(args[0], row)
                if val is None:
                    return None
                assert isinstance(val, tuple) and len(val) == 2 and val[0] == "_json", val
                return json.dumps(val[1], separators=(",", ":"), sort_keys=True)
            raise AssertionError(f"unsupported SQL function {fname} in {s}")
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", s):
            if s not in row:
                raise KeyError(f"column {s!r} not available in row {sorted(row)}")
            return row[s]
        raise AssertionError(f"unsupported SQL expression: {s}")

    def run_select(query: str) -> tuple[list[str], list[dict[str, Any]]]:
        q = query.strip()
        assert q[:6].upper() == "SELECT", q
        from_idx = find_top_kw(q, "FROM")
        assert from_idx != -1, q
        select_part = q[6:from_idx].strip()
        after_from = q[from_idx + 4 :].strip()

        if after_from.startswith("("):
            close_idx = matching_paren(after_from, 0)
            _, source_rows = run_select(after_from[1:close_idx])
        else:
            t_match = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)(?:@\{[^}]+\})?", after_from)
            assert t_match is not None, after_from
            table_name = t_match.group(1)
            assert table_name in tables, f"unknown table {table_name}"
            rows = list(tables[table_name])
            clause = after_from[t_match.end() :].strip()
            if table_name == "tr_lease_winners":
                rows.sort(key=lambda r: (ts_ns(str(r["work_done_at"])), str(r["workspace_id"]), str(r["lease_id"]), int(r["commit_version"])))
                m_ge = re.search(r"work_done_at >= TIMESTAMP '([^']+)'", clause)
                m_le = re.search(r"work_done_at <= TIMESTAMP '([^']+)'", clause)
                m_gt = re.search(r"work_done_at > TIMESTAMP '([^']+)' OR workspace_id > '([^']+)'", clause)
                if m_ge:
                    rows = [r for r in rows if ts_ns(str(r["work_done_at"])) >= ts_ns(m_ge.group(1))]
                if m_le:
                    rows = [r for r in rows if ts_ns(str(r["work_done_at"])) <= ts_ns(m_le.group(1))]
                if m_gt:
                    at, ws = m_gt.group(1), m_gt.group(2)
                    lease_m = re.search(r"lease_id > '([^']+)'", clause)
                    ver_m = re.search(r"commit_version > (\d+)", clause)
                    assert lease_m and ver_m
                    key_gt = (ts_ns(at), ws, lease_m.group(1), int(ver_m.group(1)))
                    rows = [
                        r for r in rows
                        if (ts_ns(str(r["work_done_at"])), str(r["workspace_id"]), str(r["lease_id"]), int(r["commit_version"])) > key_gt
                    ]
                lim_m = re.search(r"LIMIT (\d+)", clause)
                if lim_m:
                    rows = rows[: int(lim_m.group(1))]
            elif table_name == "tr_lease_record":
                assert "kind = 'generation'" in clause, clause
                in_clause = clause.split("IN (", 1)[1].split(")", 1)[0]
                asked = re.findall(r"'([^']+)'", in_clause)
                assert len(asked) <= 500
                asked_set = set(asked)
                rows = [r for r in rows if r["authorization_id"] in asked_set and r.get("kind") == "generation"]
            elif table_name == "tr_gateway_authorization":
                in_clause = clause.split("IN (", 1)[1].split(")", 1)[0]
                asked = re.findall(r"'([^']+)'", in_clause)
                assert len(asked) <= 500
                asked_set = set(asked)
                rows = [r for r in rows if r["authorization_id"] in asked_set]
            else:
                raise AssertionError(f"unexpected table: {table_name}")
            source_rows = [dict(r) for r in rows]

        projections: list[tuple[str, str]] = []
        for item in split_top(select_part, ","):
            as_idx = find_top_kw(item, "AS", last=True)
            if as_idx != -1:
                expr_text = item[:as_idx].strip()
                alias = item[as_idx + 2 :].strip()
            else:
                expr_text = item.strip()
                alias = expr_text
            assert re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", alias), f"bad column alias: {alias!r}"
            projections.append((expr_text, alias))

        col_names = [alias for _, alias in projections]
        out_rows = [{alias: eval_expr(expr_text, row) for expr_text, alias in projections} for row in source_rows]
        return col_names, out_rows

    def to_gcloud(val: Any) -> Any:
        if val is None or isinstance(val, bool):
            return val
        if isinstance(val, int):
            return str(val)
        if isinstance(val, bytes):
            return base64.b64encode(val).decode("ascii")
        if isinstance(val, tuple) and len(val) == 2 and val[0] == "_json":
            return json.dumps(val[1], separators=(",", ":"))
        return val

    def without_nulls_at_the_end(values: list[Any]) -> list[Any]:
        # As gcloud prints a row: it then has fewer values than columns.
        while values and values[-1] is None:
            values.pop()
        return values

    cols, evaluated = run_select(sql)
    return {
        "metadata": {"rowType": {"fields": [{"name": name} for name in cols]}},
        "rows": [without_nulls_at_the_end([to_gcloud(row[name]) for name in cols]) for row in evaluated],
    }


def _reconcile_settle_fixture(
    ws: str,
    lease: str,
    lease_aid: str,
    row_aid: str | None = None,
    *,
    origin: str = "async_v1",
    acked: str = "2026-12-23T01:00:00Z",
    mark: str | None = "settle",
    payload_mark: Any = _UNSET,
    settled: bool = True,
    finalization_outcome: str | None = "settled",
    settle_origins: Any = _UNSET,
    charge: int = 100,
    short: bool = False,
    load: bool = False,
    record_body_override: bytes | None = None,
    record_ws: str | None = None,
    record_lease: str | None = None,
    record_outcome: str = "settled",
    row_ws: str | None = None,
    row_lease: str | None = None,
    pad_bytes: int = 0,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None]:
    """Build one pack winner and raw table rows for tr_lease_record and
    tr_gateway_authorization where owner and gateway ids differ."""
    if record_body_override is not None:
        raw_body = record_body_override
    elif load:
        raw_body = json.dumps(
            {
                "boot": base64.b64encode(b"boot-1").decode("ascii"),
                "charge": charge,
                "request": f"req-{lease_aid}",
            },
            separators=(",", ":"),
        ).encode("utf-8")
    elif short:
        assert row_aid is not None
        raw_body = json.dumps(
            {
                "boot": base64.b64encode(b"boot-1").decode("ascii"),
                "kind": "settle",
                "authorization_id": row_aid,
                "workspace_id": ws,
                "generation_id": "gen-short",
                "model": "openai/gpt-4o-mini",
                "charge": charge,
                "estimate": charge + 10,
            },
            separators=(",", ":"),
        ).encode("utf-8")
    else:
        assert row_aid is not None
        body_obj: dict[str, Any] = {
            "v": 1,
            "boot": base64.b64encode(b"boot-1").decode("ascii"),
            "kind": "settle",
            "authorization_id": row_aid,
            "workspace_id": ws,
            "charge": charge,
            "estimate": charge + 10,
        }
        if pad_bytes > 0:
            body_obj["pad"] = "x" * pad_bytes
        raw_body = json.dumps(body_obj, separators=(",", ":")).encode("utf-8")

    digest_bytes = hashlib.sha256(raw_body).digest()
    digest_b64 = base64.b64encode(digest_bytes).decode("ascii")
    work: dict[str, Any] = {
        "v": 1,
        "est": charge + 10,
        "digest": digest_b64,
        "acked": acked,
    }
    if origin:
        work["origin"] = origin
    winner: dict[str, Any] = {
        "a": lease_aid,
        "kind": "settle",
        "charge": charge,
        "work": work,
    }
    record_row: dict[str, Any] = {
        "authorization_id": lease_aid,
        "kind": "generation",
        "workspace_id": ws if record_ws is None else record_ws,
        "lease_id": lease if record_lease is None else record_lease,
        "outcome": record_outcome,
        "cost": charge,
        "winner_digest": digest_bytes,
        "body": raw_body,
    }
    if load or row_aid is None:
        return winner, record_row, None

    eff_payload_mark = mark if payload_mark is _UNSET else payload_mark
    payload_obj: dict[str, Any] = {
        "id": row_aid,
        "workspace_id": ws if row_ws is None else row_ws,
    }
    if eff_payload_mark is not None:
        payload_obj["lease_mark"] = eff_payload_mark
    eff_origins = ([origin] if mark == "settle" and origin else None) if settle_origins is _UNSET else settle_origins
    auth_row: dict[str, Any] = {
        "authorization_id": row_aid,
        "workspace_id": ws if row_ws is None else row_ws,
        "lease_id": lease if row_lease is None else row_lease,
        "lease_mark": mark,
        "settled": settled,
        "finalization_outcome": finalization_outcome,
        "settle_origins": eff_origins,
        "payload": json.dumps(payload_obj, separators=(",", ":")),
    }
    return winner, record_row, auth_row


def _exec_reconcile_block(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    packs: Sequence[Mapping[str, Any]],
    records: Sequence[Mapping[str, Any]],
    auths: Sequence[Mapping[str, Any]],
    apart_ids: Sequence[str] = (),
    source_transform: Callable[[str], str] | None = None,
) -> tuple[int, dict[str, Any], list[str], list[dict[str, Any]]]:
    """Run the step 2 reconciliation Python block from docs/runbooks/fastpath-deploy.md
    against fake Spanner tables whose run_sql returns only selected columns."""
    block = textwrap.dedent(_counted_day_blocks()[6])
    py_source = block.split("<<'PY'", 1)[1].split("\n", 1)[1].rsplit("\nPY", 1)[0]
    if source_transform is not None:
        py_source = source_transform(py_source)
    sqls: list[str] = []
    responses: list[dict[str, Any]] = []
    tables = {
        "tr_lease_winners": list(packs),
        "tr_lease_record": list(records),
        "tr_gateway_authorization": list(auths),
    }

    def fake_subprocess_run(
        cmd: Sequence[str], **_kwargs: Any,
    ) -> subprocess.CompletedProcess[str]:
        assert cmd[:4] == ["gcloud", "spanner", "databases", "execute-sql"]
        assert "--priority=low" in cmd
        assert "--format=json" in cmd
        sql = next(arg.split("=", 1)[1] for arg in cmd if arg.startswith("--sql="))
        sqls.append(sql)
        payload = _eval_spanner_sql(sql, tables)
        responses.append(payload)
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

    work_dir = tmp_path / "run"
    work_dir.mkdir(exist_ok=True)
    apart_path = work_dir / "apart.txt"
    if apart_ids:
        apart_path.write_text("".join(f"{aid}\n" for aid in apart_ids), encoding="utf-8")
    elif apart_path.exists():
        apart_path.unlink()

    monkeypatch.chdir(work_dir)
    monkeypatch.setenv("DAY_START", "2026-12-23T00:00:00Z")
    monkeypatch.setenv("DAY_END", "2026-12-24T00:00:00Z")
    monkeypatch.setenv("T", "2026-12-24T00:15:00Z")
    monkeypatch.setattr(subprocess, "run", fake_subprocess_run)

    stdout = io.StringIO()
    exit_code = 0
    with contextlib.redirect_stdout(stdout):
        try:
            exec(compile(py_source, "fastpath-deploy.md:step2", "exec"), {"__name__": "__main__"})  # noqa: S102
        except SystemExit as exc:
            if isinstance(exc.code, int):
                exit_code = exc.code
            else:
                raise
    return exit_code, json.loads(stdout.getvalue()), sqls, responses


def _pack_row(
    ws: str,
    lease: str,
    ver: int,
    done_at: str,
    winners: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    return {
        "workspace_id": ws,
        "lease_id": lease,
        "commit_version": ver,
        "work_done_at": done_at,
        "pack": json.dumps({"v": 1, "winners": list(winners)}, separators=(",", ":")).encode("utf-8"),
    }


def test_reconcile_block_clean_pass_with_distinct_owner_and_gateway_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A clean day carrying every kind of winner passes: each marked origin
    (async_v1, older, sync, drain), unmarked settled, unmarked open, short
    record, load generator records (sync and absent origin), an edge-policy
    workspace id, a refund, bands, apart rows, and multi-batch large bodies."""
    w_async, r_async, a_async = _reconcile_settle_fixture(
        "org:ws/1", "lease-a", "la-async-1", "row-async-1",
        origin="async_v1", acked="2026-12-23T01:00:00Z", mark="settle",
    )
    w_older, r_older, a_older = _reconcile_settle_fixture(
        "org:ws/1", "lease-a", "la-older-1", "row-older-1",
        origin="older", acked="2026-12-23T02:00:00Z", mark="settle",
    )
    w_sync, r_sync, a_sync = _reconcile_settle_fixture(
        "ws-1", "lease-b", "la-sync-1", "row-sync-1",
        origin="sync", acked="2026-12-23T03:00:00Z", mark="settle",
    )
    w_drain, r_drain, a_drain = _reconcile_settle_fixture(
        "ws-1", "lease-b", "la-drain-1", "row-drain-1",
        origin="drain", acked="2026-12-23T23:59:30Z", mark="settle",
    )
    w_unm_settled, r_unm_settled, a_unm_settled = _reconcile_settle_fixture(
        "ws-1", "lease-b", "la-unm-settled", "row-unm-settled",
        origin="async_v1", acked="2026-12-23T04:00:00Z", mark=None,
        settled=True, finalization_outcome="settled",
    )
    w_unm_open, r_unm_open, a_unm_open = _reconcile_settle_fixture(
        "ws-1", "lease-b", "la-unm-open", "row-unm-open",
        origin="older", acked="2026-12-23T05:00:00Z", mark=None,
        settled=False, finalization_outcome=None,
    )
    w_short, r_short, a_short = _reconcile_settle_fixture(
        "ws-1", "lease-b", "la-short-1", "row-short-1",
        origin="", acked="2026-12-23T06:00:00Z", mark=None, short=True,
        settled=True, finalization_outcome="settled",
    )
    w_load_sync, r_load_sync, _ = _reconcile_settle_fixture(
        "ws-load", "lease-load", "la-load-sync",
        origin="sync", acked="2026-12-23T07:00:00Z", load=True,
    )
    w_load_empty, r_load_empty, _ = _reconcile_settle_fixture(
        "ws-load", "lease-load", "la-load-empty",
        origin="", acked="2026-12-23T08:00:00Z", load=True,
    )
    w_early, r_early, a_early = _reconcile_settle_fixture(
        "ws-1", "lease-b", "la-early-1", "row-early-1",
        origin="async_v1", acked="2026-12-22T23:59:30Z", mark="settle",
    )
    apart_marked: dict[str, Any] = {
        "authorization_id": "row-apart-marked",
        "workspace_id": "ws-1",
        "lease_id": "lease-b",
        "lease_mark": "settle",
        "settled": True,
        "finalization_outcome": "settled",
        "settle_origins": ["sync"],
        "payload": json.dumps({"id": "row-apart-marked", "lease_mark": "settle"}),
    }
    apart_unmarked: dict[str, Any] = {
        "authorization_id": "row-apart-unmarked",
        "workspace_id": "ws-1",
        "lease_id": "lease-b",
        "lease_mark": None,
        "settled": False,
        "finalization_outcome": None,
        "settle_origins": None,
        "payload": json.dumps({"id": "row-apart-unmarked"}),
    }
    packs = [
        _pack_row("org:ws/1", "lease-a", 1, "2026-12-23T02:01:00Z", [w_async, w_older]),
        _pack_row(
            "ws-1", "lease-b", 1, "2026-12-23T23:59:40Z",
            [
                w_early, w_sync, w_drain, w_unm_settled, w_unm_open, w_short,
                {"a": "la-refund-1", "kind": "refund", "charge": 0, "work": {}},
            ],
        ),
        _pack_row("ws-load", "lease-load", 1, "2026-12-23T08:01:00Z", [w_load_sync, w_load_empty]),
    ]
    records = [
        r_async, r_older, r_sync, r_drain, r_unm_settled, r_unm_open,
        r_short, r_load_sync, r_load_empty, r_early,
    ]
    auths = [
        a for a in (
            a_async, a_older, a_sync, a_drain, a_unm_settled, a_unm_open,
            a_short, a_early, apart_marked, apart_unmarked,
        )
        if a is not None
    ]
    code, out, sqls, responses = _exec_reconcile_block(
        tmp_path, monkeypatch,
        packs=packs, records=records, auths=auths,
        apart_ids=("row-apart-marked", "row-apart-unmarked"),
    )
    assert code == 0, out
    assert out["problem_count"] == 0
    assert out["marked_winners_by_origin"] == {"async_v1": 1, "drain": 1, "older": 1, "sync": 1}
    assert out["late_band"] == {"drain": 1}
    assert out["unmarked_winners"] == 3
    assert out["load"] == 2
    assert out["out_of_day_winners"] == 1
    assert out["apart_rows"] == {"settle:settled:sync": 1, "unmarked:open:-": 1}

    record_sqls = [s for s in sqls if "tr_lease_record" in s]
    auth_sqls = [s for s in sqls if "tr_gateway_authorization" in s]
    assert len(record_sqls) == 1 and len(auth_sqls) == 1
    assert "la-async-1" in record_sqls[0]
    assert "la-refund-1" not in record_sqls[0]
    assert "row-async-1" in auth_sqls[0]
    assert "la-async-1" not in auth_sqls[0]
    assert "la-load-sync" not in auth_sqls[0]
    assert "la-load-empty" not in auth_sqls[0]
    record_idx = sqls.index(record_sqls[0])
    record_field_names = [f["name"] for f in responses[record_idx]["metadata"]["rowType"]["fields"]]
    assert "body" not in record_field_names and "body_s" not in record_field_names

    # Over 500 settle winners with 24 KiB bodies batch at 500 and return no body bytes.
    many_winners: list[dict[str, Any]] = []
    many_records: list[dict[str, Any]] = []
    many_auths: list[dict[str, Any]] = []
    for idx in range(501):
        w_i, r_i, a_i = _reconcile_settle_fixture(
            "ws-batch", "lease-batch", f"la-b-{idx:04d}", f"row-b-{idx:04d}",
            origin="async_v1", acked="2026-12-23T04:00:00Z", pad_bytes=24_000,
        )
        assert a_i is not None
        many_winners.append(w_i)
        many_records.append(r_i)
        many_auths.append(a_i)
    b_code, b_out, b_sqls, b_resps = _exec_reconcile_block(
        tmp_path, monkeypatch,
        packs=[_pack_row("ws-batch", "lease-batch", 1, "2026-12-23T04:01:00Z", many_winners)],
        records=many_records,
        auths=many_auths,
    )
    assert b_code == 0, b_out
    assert b_out["marked_winners_by_origin"] == {"async_v1": 501}
    assert sum("tr_lease_record" in s for s in b_sqls) == 2
    assert sum("tr_gateway_authorization" in s for s in b_sqls) == 2
    for sql_i, resp_i in zip(b_sqls, b_resps, strict=True):
        if "tr_lease_record" in sql_i:
            assert len(json.dumps(resp_i).encode("utf-8")) < 200_000


def test_reconcile_block_fake_sql_enforces_selected_projections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Replacing any projected JSON column with NULL causes the fake to return
    NULL for that column and fails the corresponding check."""
    w_marked, r_marked, a_marked = _reconcile_settle_fixture(
        "ws-1", "lease-a", "la-proj-1", "row-proj-1",
        origin="async_v1", acked="2026-12-23T01:00:00Z", mark="settle",
    )
    w_load, r_load, _ = _reconcile_settle_fixture(
        "ws-1", "lease-a", "la-proj-load",
        origin="sync", acked="2026-12-23T01:00:00Z", load=True,
    )
    assert a_marked is not None
    packs = [_pack_row("ws-1", "lease-a", 1, "2026-12-23T01:01:00Z", [w_marked, w_load])]
    records = [r_marked, r_load]
    auths = [a_marked]

    for old, new, label in (
        ("JSON_VALUE(body_s, '$.authorization_id') AS row_authorization_id", "NULL AS row_authorization_id", "row_authorization_id"),
        ("JSON_VALUE(body_s, '$.v') AS body_v", "NULL AS body_v", "body_v"),
        ("FALSE), FALSE) AS is_load", "FALSE), FALSE) AND FALSE AS is_load", "is_load"),
        ("JSON_VALUE(payload, '$.lease_mark') AS payload_lease_mark", "NULL AS payload_lease_mark", "payload_lease_mark"),
    ):
        def mutate(src: str, o: str = old, n: str = new) -> str:
            assert o in src, o
            return src.replace(o, n, 1)

        code, out, _, _ = _exec_reconcile_block(
            tmp_path, monkeypatch,
            packs=packs, records=records, auths=auths, source_transform=mutate,
        )
        assert code == 1 and out["problem_count"] >= 1, (label, out)


def test_reconcile_block_handles_load_generator_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Valid load-generator records ({boot, charge, request}) with sync or empty
    origin count as load and skip tr_gateway_authorization; wrong origin or wrong
    body shape fails and never counts as load."""
    # Valid load generator records with zero charge and positive charge.
    w_sync, r_sync, _ = _reconcile_settle_fixture(
        "ws-1", "lease-a", "la-load-1", origin="sync", charge=100, load=True,
    )
    w_empty, r_empty, _ = _reconcile_settle_fixture(
        "ws-1", "lease-a", "la-load-2", origin="", charge=0, load=True,
    )
    code, out, sqls, _ = _exec_reconcile_block(
        tmp_path, monkeypatch,
        packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T01:01:00Z", [w_sync, w_empty])],
        records=[r_sync, r_empty],
        auths=[],
    )
    assert code == 0, out
    assert out["load"] == 2
    assert out["marked_winners_by_origin"] == {}
    assert out["unmarked_winners"] == 0
    assert out["out_of_day_winners"] == 0
    assert not any("tr_gateway_authorization" in s for s in sqls)

    # Load generator record with an invalid pack origin fails.
    for bad_origin in ("async_v1", "older", "drain"):
        w_bad, r_bad, _ = _reconcile_settle_fixture(
            "ws-1", "lease-a", "la-load-bad-origin", origin=bad_origin, load=True,
        )
        code, out, _, _ = _exec_reconcile_block(
            tmp_path, monkeypatch,
            packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T01:01:00Z", [w_bad])],
            records=[r_bad],
            auths=[],
        )
        assert code == 1 and out["load"] == 0, (bad_origin, out)
        assert any("load generator record has unexpected origin" in p for p in out["problems"]), (bad_origin, out)

    # Malformed or extra-key bodies do not match load generator records.
    bad_bodies = [
        ("extra key", {"boot": "YQ==", "charge": 100, "request": "r1", "extra": 1}),
        ("null v key", {"boot": "YQ==", "charge": 100, "request": "r1", "v": None}),
        ("missing charge", {"boot": "YQ==", "request": "r1"}),
        ("missing boot", {"charge": 100, "request": "r1"}),
        ("empty boot", {"boot": "", "charge": 100, "request": "r1"}),
        ("empty request", {"boot": "YQ==", "charge": 100, "request": ""}),
        ("string charge", {"boot": "YQ==", "charge": "100", "request": "r1"}),
        ("negative charge", {"boot": "YQ==", "charge": -1, "request": "r1"}),
        ("float charge", {"boot": "YQ==", "charge": 10.5, "request": "r1"}),
        ("non-string boot", {"boot": 123, "charge": 100, "request": "r1"}),
        ("non-string request", {"boot": "YQ==", "charge": 100, "request": 42}),
    ]
    for label, body_obj in bad_bodies:
        w_bad, r_bad, _ = _reconcile_settle_fixture(
            "ws-1", "lease-a", "la-not-load", origin="sync",
            record_body_override=json.dumps(body_obj, separators=(",", ":")).encode("utf-8"),
        )
        code, out, _, _ = _exec_reconcile_block(
            tmp_path, monkeypatch,
            packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T01:01:00Z", [w_bad])],
            records=[r_bad],
            auths=[],
        )
        assert code == 1 and out["load"] == 0, (label, out)
        assert any("names no valid row authorization" in p for p in out["problems"]), (label, out)


def test_reconcile_block_validates_short_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A short record (no v) must name its row, have an unmarked row with no
    settle_origins, and have no pack origin."""
    # Clean short records: both settled and open unmarked rows pass.
    w_s1, r_s1, a_s1 = _reconcile_settle_fixture(
        "ws-1", "lease-a", "la-short-settled", "row-short-settled",
        origin="", mark=None, short=True, settled=True, finalization_outcome="settled",
    )
    w_s2, r_s2, a_s2 = _reconcile_settle_fixture(
        "ws-1", "lease-a", "la-short-open", "row-short-open",
        origin="", mark=None, short=True, settled=False, finalization_outcome=None,
    )
    assert a_s1 and a_s2
    code, out, _, _ = _exec_reconcile_block(
        tmp_path, monkeypatch,
        packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T01:01:00Z", [w_s1, w_s2])],
        records=[r_s1, r_s2],
        auths=[a_s1, a_s2],
    )
    assert code == 0 and out["unmarked_winners"] == 2, out

    # Short record with a pack origin fails.
    w_orig, r_orig, a_orig = _reconcile_settle_fixture(
        "ws-1", "lease-a", "la-short-orig", "row-short-orig",
        origin="sync", mark=None, short=True,
    )
    assert a_orig
    code, out, _, _ = _exec_reconcile_block(
        tmp_path, monkeypatch,
        packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T01:01:00Z", [w_orig])],
        records=[r_orig],
        auths=[a_orig],
    )
    assert code == 1 and out["unmarked_winners"] == 0, out
    assert any("short record has pack origin" in p for p in out["problems"]), out

    # Short record with a marked row (with or without pack origin) fails.
    for pack_orig in ("", "async_v1"):
        w_mk, r_mk, a_mk = _reconcile_settle_fixture(
            "ws-1", "lease-a", "la-short-marked", "row-short-marked",
            origin=pack_orig, mark="settle", short=True, settle_origins=["async_v1"],
        )
        assert a_mk
        code, out, _, _ = _exec_reconcile_block(
            tmp_path, monkeypatch,
            packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T01:01:00Z", [w_mk])],
            records=[r_mk],
            auths=[a_mk],
        )
        assert code == 1 and out["marked_winners_by_origin"] == {}, (pack_orig, out)
        assert any("short record has marked row" in p for p in out["problems"]), (pack_orig, out)

    # Short record with an unmarked row that carries settle_origins fails.
    w_so, r_so, a_so = _reconcile_settle_fixture(
        "ws-1", "lease-a", "la-short-origins", "row-short-origins",
        origin="", mark=None, short=True, settle_origins=["sync"],
    )
    assert a_so
    code, out, _, _ = _exec_reconcile_block(
        tmp_path, monkeypatch,
        packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T01:01:00Z", [w_so])],
        records=[r_so],
        auths=[a_so],
    )
    assert code == 1 and out["unmarked_winners"] == 0, out
    assert any("unmarked row carries settle_origins" in p for p in out["problems"]), out

    # Unsupported version fails.
    w_v2, r_v2, a_v2 = _reconcile_settle_fixture(
        "ws-1", "lease-a", "la-v2", "row-v2",
        record_body_override=json.dumps({"v": 2, "authorization_id": "row-v2"}).encode("utf-8"),
    )
    assert a_v2
    code, out, _, _ = _exec_reconcile_block(
        tmp_path, monkeypatch,
        packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T01:01:00Z", [w_v2])],
        records=[r_v2],
        auths=[a_v2],
    )
    assert code == 1 and out["marked_winners_by_origin"] == {}, out
    assert any("unsupported lease record version" in p for p in out["problems"]), out


def test_reconcile_block_reports_missing_lease_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A settle winner with no tr_lease_record row fails and reports a missing lease record."""
    w1, r1, a1 = _reconcile_settle_fixture(
        "ws-1", "lease-a", "la-missing-rec", "row-present",
        origin="async_v1", acked="2026-12-23T01:00:00Z",
    )
    assert a1
    activity_only = {**r1, "kind": "activity"}
    code, out, sqls, _ = _exec_reconcile_block(
        tmp_path, monkeypatch,
        packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T01:01:00Z", [w1])],
        records=[activity_only],
        auths=[a1],
    )
    assert code == 1
    assert out["problem_count"] == 1
    assert any("missing lease record" in p and "la-missing-rec" in p for p in out["problems"]), out
    assert any("tr_lease_record" in s for s in sqls)


def test_reconcile_block_reports_lease_record_bound_to_another_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tr_lease_record row of another workspace or lease, or with outcome other
    than settled, is reported with its own words."""
    cases: list[tuple[str, dict[str, Any], str]] = [
        ("other workspace", {"record_ws": "ws-other"}, "lease record belongs to"),
        ("other lease", {"record_lease": "lease-other"}, "lease record belongs to"),
        ("refunded outcome", {"record_outcome": "refunded"}, "lease record outcome"),
        ("reaped outcome", {"record_outcome": "reaped_snapshot"}, "lease record outcome"),
        ("released outcome", {"record_outcome": "released"}, "lease record outcome"),
    ]
    for label, overrides, needle in cases:
        w1, r1, a1 = _reconcile_settle_fixture(
            "ws-1", "lease-a", "la-bound", "row-bound",
            origin="async_v1", acked="2026-12-23T01:00:00Z", **overrides,
        )
        assert a1
        code, out, _, _ = _exec_reconcile_block(
            tmp_path, monkeypatch,
            packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T01:01:00Z", [w1])],
            records=[r1],
            auths=[a1],
        )
        assert code == 1, label
        assert out["problem_count"] == 1, (label, out)
        assert out["marked_winners_by_origin"] == {}, (label, out)
        assert any(needle in p for p in out["problems"]), (label, out)


def test_reconcile_block_reports_record_naming_no_or_another_authorization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A record that names no row, two winners that name one row, a missing row,
    and a row of another workspace or lease each fail with their own words."""
    # 1. Lease record naming no valid row authorization.
    for label, raw in (
        ("empty object", b"{}"),
        ("missing authorization_id", b'{"v":1,"kind":"settle"}'),
        ("invalid authorization_id", b'{"v":1,"authorization_id":"bad id!"}'),
        ("not json", b"not-json"),
    ):
        w_no, r_no, _ = _reconcile_settle_fixture(
            "ws-1", "lease-a", "la-no-row", "row-unused",
            record_body_override=raw,
        )
        code, out, _, _ = _exec_reconcile_block(
            tmp_path, monkeypatch,
            packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T01:01:00Z", [w_no])],
            records=[r_no],
            auths=[],
        )
        assert code == 1 and out["problem_count"] == 1, (label, out)
        assert any("lease record names no valid row authorization" in p for p in out["problems"]), (label, out)

    # 2. Two settle winners whose records name the same row.
    w_dup1, r_dup1, a_dup1 = _reconcile_settle_fixture(
        "ws-1", "lease-a", "la-claim-1", "row-shared",
        origin="async_v1", acked="2026-12-23T01:00:00Z",
    )
    w_dup2, r_dup2, _ = _reconcile_settle_fixture(
        "ws-1", "lease-a", "la-claim-2", "row-shared",
        origin="async_v1", acked="2026-12-23T01:00:00Z",
    )
    assert a_dup1
    code, out, _, _ = _exec_reconcile_block(
        tmp_path, monkeypatch,
        packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T01:01:00Z", [w_dup1, w_dup2])],
        records=[r_dup1, r_dup2],
        auths=[a_dup1],
    )
    assert code == 1 and out["problem_count"] == 1, out
    assert out["marked_winners_by_origin"] == {}, out
    assert any("multiple settle winners name the same row" in p for p in out["problems"]), out

    # 3. Missing authorization row.
    w_miss, r_miss, _ = _reconcile_settle_fixture(
        "ws-1", "lease-a", "la-miss-row", "row-absent",
        origin="async_v1", acked="2026-12-23T01:00:00Z",
    )
    code, out, _, _ = _exec_reconcile_block(
        tmp_path, monkeypatch,
        packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T01:01:00Z", [w_miss])],
        records=[r_miss],
        auths=[],
    )
    assert code == 1 and out["problem_count"] == 1, out
    assert any("missing authorization row" in p for p in out["problems"]), out

    # 4. Authorization row of another workspace or lease.
    for row_ws, row_lease in (("ws-other", None), (None, "lease-other")):
        w_row, r_row, a_row = _reconcile_settle_fixture(
            "ws-1", "lease-a", "la-bad-row", "row-bad-lease",
            row_ws=row_ws, row_lease=row_lease,
        )
        assert a_row
        code, out, _, _ = _exec_reconcile_block(
            tmp_path, monkeypatch,
            packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T01:01:00Z", [w_row])],
            records=[r_row],
            auths=[a_row],
        )
        assert code == 1 and out["problem_count"] == 1, ((row_ws, row_lease), out)
        assert any("authorization row belongs to" in p for p in out["problems"]), ((row_ws, row_lease), out)


def test_reconcile_block_reports_a_mark_that_step_10_does_not_have(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """For both winner rows and apart.txt rows, column lease_mark and payload
    lease_mark must agree and be none or settle, and an unmarked winner row must
    be open or settled as settled."""
    # Winner row: disagreeing marks and non-settle marks all fail.
    for col_mark, pay_mark, needle in (
        ("settle,hb", "settle,hb", "unexpected lease_mark"),
        ("settle", "settle,hb", "!= payload lease_mark"),
        ("settle", None, "!= payload lease_mark"),
        (None, "settle", "!= payload lease_mark"),
        (None, "settle,hb", "!= payload lease_mark"),
    ):
        w1, r1, a1 = _reconcile_settle_fixture(
            "ws-1", "lease-a", "la-mark-1", "row-mark-1",
            origin="async_v1", acked="2026-12-23T01:00:00Z",
            mark=col_mark, payload_mark=pay_mark, settle_origins=["async_v1"] if col_mark == "settle" else None,
        )
        assert a1
        code, out, _, _ = _exec_reconcile_block(
            tmp_path, monkeypatch,
            packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T01:01:00Z", [w1])],
            records=[r1],
            auths=[a1],
        )
        assert code == 1, (col_mark, pay_mark, out)
        assert out["marked_winners_by_origin"] == {} and out["unmarked_winners"] == 0, (col_mark, pay_mark, out)
        assert any(needle in p and "row-mark-1" in p for p in out["problems"]), (col_mark, pay_mark, out)

    # apart.txt-only rows with a second mark or disagreeing mark fail the block.
    for col_mark, pay_mark, needle in (
        ("settle,hb", "settle,hb", "unexpected lease_mark"),
        ("settle", "settle,hb", "!= payload lease_mark"),
        ("settle", None, "!= payload lease_mark"),
        (None, "settle", "!= payload lease_mark"),
    ):
        apart_payload: dict[str, Any] = {"id": "row-apart-bad"}
        if pay_mark is not None:
            apart_payload["lease_mark"] = pay_mark
        apart_row: dict[str, Any] = {
            "authorization_id": "row-apart-bad",
            "workspace_id": "ws-1",
            "lease_id": "lease-a",
            "lease_mark": col_mark,
            "settled": True,
            "finalization_outcome": "settled",
            "settle_origins": ["sync"],
            "payload": json.dumps(apart_payload),
        }
        code, out, _, _ = _exec_reconcile_block(
            tmp_path, monkeypatch,
            packs=[], records=[], auths=[apart_row], apart_ids=("row-apart-bad",),
        )
        assert code == 1 and out["problem_count"] == 1, (col_mark, pay_mark, out)
        assert any("apart row-apart-bad" in p and needle in p for p in out["problems"]), (col_mark, pay_mark, out)

    # Unmarked winner rows: open (False, None) and settled (True, settled) pass;
    # any other finalization fails and never increments unmarked_winners.
    for settled_val, outcome_val in (
        (False, None),
        (True, "settled"),
    ):
        w_ok, r_ok, a_ok = _reconcile_settle_fixture(
            "ws-1", "lease-a", "la-unm-ok", "row-unm-ok",
            origin="async_v1", mark=None, settled=settled_val, finalization_outcome=outcome_val,
        )
        assert a_ok
        code, out, _, _ = _exec_reconcile_block(
            tmp_path, monkeypatch,
            packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T01:01:00Z", [w_ok])],
            records=[r_ok],
            auths=[a_ok],
        )
        assert code == 0 and out["unmarked_winners"] == 1, (settled_val, outcome_val, out)

    for settled_val, outcome_val in (
        (True, "refunded"),
        (True, "reaped_snapshot"),
        (True, "released"),
        (True, None),
        (False, "refunded"),
        (False, "settled"),
    ):
        w_bad, r_bad, a_bad = _reconcile_settle_fixture(
            "ws-1", "lease-a", "la-unm-bad", "row-unm-bad",
            origin="async_v1", mark=None, settled=settled_val, finalization_outcome=outcome_val,
        )
        assert a_bad
        code, out, _, _ = _exec_reconcile_block(
            tmp_path, monkeypatch,
            packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T01:01:00Z", [w_bad])],
            records=[r_bad],
            auths=[a_bad],
        )
        assert code == 1 and out["unmarked_winners"] == 0, (settled_val, outcome_val, out)
        assert any("unmarked winner has unexpected finalization" in p for p in out["problems"]), (settled_val, outcome_val, out)


def test_reconcile_block_validates_workspace_and_lease_ids_before_sql(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Edge-policy workspace ids like org:ws/1 pass, including across keyset
    pagination cursors, while invalid workspace or lease ids exit before SQL."""
    # 201 packs so the cursor row uses workspace id org:ws/1 in SQL.
    ws_ids = ["org:ws/1", "a.b+c@d:e/f_g-h"]
    packs: list[dict[str, Any]] = []
    records: list[dict[str, Any]] = []
    auths: list[dict[str, Any]] = []
    base = dt.datetime(2026, 12, 23, 1, 0, 0, tzinfo=dt.UTC)
    for idx in range(201):
        ws = ws_ids[0] if idx == 199 else ws_ids[idx % 2]
        done_ts = (base + dt.timedelta(seconds=idx)).strftime("%Y-%m-%dT%H:%M:%SZ")
        w_i, r_i, a_i = _reconcile_settle_fixture(
            ws, "lease-a", f"la-ws-{idx:04d}", f"row-ws-{idx:04d}",
            origin="async_v1", acked=done_ts,
        )
        assert a_i is not None
        packs.append(_pack_row(ws, "lease-a", idx + 1, done_ts, [w_i]))
        records.append(r_i)
        auths.append(a_i)
    code, out, sqls, _ = _exec_reconcile_block(
        tmp_path, monkeypatch, packs=packs, records=records, auths=auths,
    )
    assert code == 0 and out["marked_winners_by_origin"] == {"async_v1": 201}, out
    pack_sqls = [s for s in sqls if "tr_lease_winners" in s]
    assert len(pack_sqls) == 2 and "workspace_id > 'org:ws/1'" in pack_sqls[1]

    # Invalid workspace ids and invalid lease ids (including org:ws/1 as lease id)
    # exit before any follow-up SQL runs.
    for bad_ws, bad_lease in (
        ("org'bad", "lease-a"),
        ("ws with space", "lease-a"),
        ("", "lease-a"),
        ("w" * 65, "lease-a"),
        ("org:ws/1", "org:ws/1"),
        ("org:ws/1", "lease'bad"),
        ("org:ws/1", ""),
    ):
        bad_packs = [
            *packs[:199],
            _pack_row(bad_ws, bad_lease, 200, "2026-12-23T01:03:19Z", []),
            packs[200],
        ]
        with pytest.raises(SystemExit) as exc:
            _exec_reconcile_block(tmp_path, monkeypatch, packs=bad_packs, records=records, auths=auths)
        assert "invalid pack lease key" in str(exc.value), (bad_ws, bad_lease, exc.value)


def test_reconcile_block_reads_apart_ids_directly_as_row_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """apart.txt holds the row authorization ids emitted by fastpath.settle_apart,
    so the block reads them directly from tr_gateway_authorization without looking
    them up in tr_lease_record."""
    w1, r1, a1 = _reconcile_settle_fixture(
        "ws-1", "lease-a", "la-winner-1", "row-winner-1",
        origin="async_v1", acked="2026-12-23T01:00:00Z",
    )
    assert a1
    apart_row: dict[str, Any] = {
        "authorization_id": "row-apart-only",
        "workspace_id": "ws-1",
        "lease_id": "lease-a",
        "lease_mark": "settle",
        "settled": True,
        "finalization_outcome": "settled",
        "settle_origins": ["sync"],
        "payload": json.dumps({"id": "row-apart-only", "lease_mark": "settle"}),
    }
    code, out, sqls, _ = _exec_reconcile_block(
        tmp_path, monkeypatch,
        packs=[_pack_row("ws-1", "lease-a", 1, "2026-12-23T01:01:00Z", [w1])],
        records=[r1],
        auths=[a1, apart_row],
        apart_ids=("row-apart-only",),
    )
    assert code == 0, out
    assert out["problem_count"] == 0
    assert out["marked_winners_by_origin"] == {"async_v1": 1}
    assert out["apart_rows"] == {"settle:settled:sync": 1}
    record_sql = next(s for s in sqls if "tr_lease_record" in s)
    auth_sql = next(s for s in sqls if "tr_gateway_authorization" in s)
    assert "la-winner-1" in record_sql
    assert "row-apart-only" not in record_sql
    assert "row-winner-1" in auth_sql
    assert "row-apart-only" in auth_sql


def test_heartbeat_marked_is_wrong_before_step_12_and_allowed_in_size_reading(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Before step 12's second marks, one heartbeat_marked fails a comparison day
    with 1,000 compared same outcomes. In step 12's --size reading,
    heartbeat_marked is allowed and is not reported in wrong."""
    # Pre-step-12 day: 1,000 compared same outcomes plus 1 heartbeat_marked fails.
    pre_step12 = _served("a1", "heartbeat", got=1002, heartbeat_marked=1)
    found = _day(pre_step12, "heartbeat")
    assert found["whole"] is True
    assert found["compared"] == 1000
    assert found["ends"]["heartbeat_marked"] == 1
    assert found["wrong"] == {"heartbeat_marked": 1}
    assert found["counts"] is False

    # CLI exits 1 for the pre-step-12 day.
    log_path = tmp_path / "hb_pre.log"
    served_path = _write_served(tmp_path / "hb_pre.served", _served_for(pre_step12, "heartbeat"))
    log_path.write_text("".join(pre_step12), encoding="utf-8")
    assert comparison_day.main([
        "--of", "heartbeat", "--start", _iso(START), "--served", str(served_path), str(log_path),
    ]) == 1
    cli_pre = json.loads(capsys.readouterr().out)
    assert cli_pre["whole"] is True and cli_pre["counts"] is False
    assert cli_pre["wrong"] == {"heartbeat_marked": 1}

    # Pre-day heartbeat_marked that does not increase during [START, END) is not wrong.
    before_only = _served("a1", "heartbeat", got=1002, heartbeat_marked=2)
    before_only[0] = _line(START - MINUTE, "a1", of="heartbeat", same=0, heartbeat_marked=2)
    before_only[1] = _line(START + MINUTE, "a1", of="heartbeat", same=1, heartbeat_marked=2)
    found_before = _day(before_only, "heartbeat")
    assert found_before["whole"] is True and found_before["wrong"] == {} and found_before["counts"] is True

    # Boundary heartbeat_marked reflected on the post-END closing line still fails.
    boundary_marked = _served("a1", "heartbeat", got=1002)
    boundary_marked[-1] = _line(END + MINUTE, "a1", of="heartbeat", same=1002, heartbeat_marked=1)
    found_boundary = _day(boundary_marked, "heartbeat")
    assert found_boundary["whole"] is True and found_boundary["counts"] is False
    assert found_boundary["wrong"] == {"heartbeat_marked": 1}

    # Step 12's --size reading over a full 24-hour day: heartbeat_marked is not wrong
    # and a size meeting the served and held-back minimums passes cleanly.
    hour = _hour_at_or_after(START + comparison_day.HELD_BACK_CLOCK_SKEW_MS)
    size_lines = _hb_size_lines(
        start=START, end=END, served_delta=1000, held_same_delta=10,
        had_marked=0, had_held=0, held_hour=hour,
        extra_totals={"same": 1000},
    )
    size_served = _served_for(size_lines, "heartbeat")
    found_size, _ = comparison_day.day(size_lines, "heartbeat", START, END, size_served, size=True)
    assert found_size["whole"] is True
    assert found_size["wrong"] == {}
    assert found_size["served"] == 1000
    assert found_size["held_back_compared"] == 10
    assert found_size["counts"] is True

    size_log = tmp_path / "hb_size.log"
    size_served_path = _write_served(tmp_path / "hb_size.served", size_served)
    size_log.write_text("".join(size_lines), encoding="utf-8")
    assert comparison_day.main([
        "--of", "heartbeat", "--size", "--start", _iso(START), "--end", _iso(END),
        "--served", str(size_served_path), str(size_log),
    ]) == 0
    cli_size = json.loads(capsys.readouterr().out)
    assert cli_size["whole"] is True and cli_size["wrong"] == {} and cli_size["counts"] is True

    # Even with only 1 heartbeat_marked and 1,000 same, --size does not mark
    # heartbeat_marked as wrong (counts is False only because served < 1,000).
    one_marked_size = _hb_size_lines(
        start=START, end=END, served_delta=1, held_same_delta=10,
        had_marked=0, had_held=0, held_hour=hour,
        extra_totals={"same": 1000},
    )
    found_one_size, _ = comparison_day.day(
        one_marked_size, "heartbeat", START, END, _served_for(one_marked_size, "heartbeat"), size=True,
    )
    assert found_one_size["whole"] is True
    assert found_one_size["wrong"] == {}
    assert found_one_size["served"] == 1
    assert found_one_size["counts"] is False
