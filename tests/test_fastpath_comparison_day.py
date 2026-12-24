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
        "read likewise without `--previous-end`. Pass `--restart-journal "
        "\"$HOME/.tr-settle-weight/restart_journal.json\"`, `--restart-journal-start "
        "\"$RESTART_START\"`, and `--release COMMIT` (the 40-hex "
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
    from scripts.fastpath import settle_weight_gate as gate_mod

    rj_window_min = gate_mod.RESTART_JOURNAL_WINDOW_MS // 60_000
    rj_lookback_min = gate_mod.RESTART_JOURNAL_LOOKBACK_MS // 60_000
    rj_five_min = gate_mod.FIVE_MINUTES_MS // 60_000
    assert (
        "Every restart within a pool, planned or not, starts the step again (on a `--scope pool` read, "
        "closing reads included, any process of a node in `--nodes` whose `started_ms` is within the "
        "read's span, at or after the read's start `S` and before the read's end (`B1 + 5 minutes` on "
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
        "writing the comparison close at or after `E + 5 minutes`, is recovered as an in-span restart "
        "is: once why it stopped is known, restart the step from a fresh `--start` pool at the first "
        "hour boundary at least five minutes after the last start, by the same procedure. When a restart "
        "falls before the bound a `--start` pool requires (`R1 + 5 minutes` at weight `1`; the "
        "handoff's `B1 + 5 minutes` at weights `5`, `50`, and `100`), restart that node once more by "
        "\"Taking a pinned release\"'s leave and restart (the other node serving, the balancer saying "
        "`HEALTHY` of it before and after) at or after the bound, then read the fresh `--start` pool "
        "at the first hour boundary at least five minutes after that start, as for any prescribed "
        "restart. When a node is replaced or added under a new name during a step, once the old "
        "node has drained and is removed, restart a serving node once more by \"Taking a pinned "
        "release\"'s leave and restart (the other node serving, the balancer saying `HEALTHY` of "
        "it before and after) only once every systemd start of the retiring node is older than "
        f"the {rj_window_min}-minute window `[S - {rj_lookback_min} minutes, S - {rj_five_min} minutes]` "
        "that the next `--start` pool's `--restart-journal` reads (older than "
        f"{rj_lookback_min} minutes before that pool's `--start` `S`, which holds once the retiring "
        f"node's last start is more than {rj_window_min} minutes old), then read the fresh `--start` "
        "pool at the first hour boundary at least five minutes after that start, with `--nodes` naming "
        "only the nodes that serve, as for any prescribed restart. That prescribed restart starts both continuity chains afresh: read the fresh pool "
        "(`--start` at that hour boundary) without `--previous-end`, and read its first hourly read "
        "likewise without `--previous-end`. Pass `--restart-journal "
        "\"$HOME/.tr-settle-weight/restart_journal.json\"`, `--restart-journal-start "
        "\"$RESTART_START\"`, and `--release COMMIT` (the 40-hex release "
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
        f"only once every systemd start of the retiring node is older than the {rj_window_min}-minute "
        f"window `[S - {rj_lookback_min} minutes, S - {rj_five_min} minutes]` that the next `--start` "
        f"pool's `--restart-journal` reads (older than {rj_lookback_min} minutes before that pool's "
        f"`--start` `S`, which holds once the retiring node's last start is more than {rj_window_min} "
        "minutes old), then read the fresh `--start` pool at the first hour boundary at least five "
        "minutes after that start, with `--nodes` naming only the nodes that serve, as for any "
        "prescribed restart."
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
        assert '--journal-start "$j_start"' in blk, blk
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
