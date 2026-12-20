"""A day of a comparison, read from each process's running totals
(scripts/fastpath/comparison_day.py)."""

from __future__ import annotations

import importlib.util
import json
import re
import sys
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
START, DAY = 1_798_000_000_000, 86_400_000
END = START + DAY
METRIC = {"heartbeat": "heartbeat_rules", "settle": "edge_settles"}


def _line(at: int, process: str = "a1", last: int = 0, of: str = "heartbeat", open_: int = 0, **ends: int) -> str:
    totals = {"arrived": sum(ends.values()) + open_, **ends}
    return (
        f"2026-12-23T00:00:00Z INFO trusted_router metric={METRIC[of]} process={process} last={last} "
        f"at_ms={at} totals={json.dumps({word: n for word, n in totals.items() if n}, separators=(',', ':'))}\n"
    )


def _apart(number: int, word: str, who: str, process: str = "a1", of: str = "heartbeat") -> str:
    name = {"heartbeat": "heartbeat_rules_apart", "settle": "settle_apart"}[of]
    return f"x fastpath.{name} process={process} end={word} number={number} authorization_id={who}{' seq=3' * (of == 'heartbeat')}\n"


def _served(process: str = "a1", of: str = "heartbeat", had: int = 0, got: int = 1200, **more: int) -> list[str]:
    """A process that served the whole day: `had` from before it, `got` the same in
    it, some of them by the first of the day's lines and by the last, and `more` in
    its middle."""
    lines = [_line(START - MINUTE, process, of=of, same=had), _line(START + MINUTE, process, of=of, same=had + 1)]
    for at in range(START + 5 * MINUTE, END, 5 * MINUTE):
        lines.append(_line(at, process, of=of, same=had + got - 1, **more))
    return [*lines, _line(END + MINUTE, process, of=of, same=had + got, **more)]


def _day(lines: list[str], of: str = "heartbeat", explained: tuple[str, ...] = ()) -> dict[str, Any]:
    return comparison_day.day(lines, of, START, END, explained)[0]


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
        "of": of, "processes": 2, "arrived": 1209, "compared": 1198 + 4, "ends": {"same": 1209}, "faults": 0,
        "first_of_them": [], "ended_by_force": {}, "unexplained": [], "wrong": {}, "apart": 0, "whole": True, "counts": True,
    }


def test_a_line_that_is_lost_or_there_twice_changes_nothing() -> None:
    lines = _served()
    whole = _day(lines)
    assert whole["counts"] and _day([*lines, *lines]) == whole
    del lines[7]
    assert _day(lines) == _day(lines[::-1]) == whole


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
    assert not _day([])["counts"]


def test_the_streams_counted_apart_are_named_each_by_its_line(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    log, apart = tmp_path / "log", tmp_path / "apart"
    lines = _served(no_verdict=2, decided=1, not_taken=1)
    # One from before the day, which is not asked for.
    lines[0] = _line(START - MINUTE, same=0, decided=1)
    lines = [line.replace('"decided":1', '"decided":2') if i > 1 else line for i, line in enumerate(lines)]
    lines[1] = _line(START + MINUTE, same=1, decided=1)
    lines = [_bumped(line) for line in lines]
    lines += [_apart(1, "no_verdict", "gwa-x"), _apart(2, "no_verdict", "gwa-y"), _apart(2, "decided", "gwa-x")]
    log.write_text("".join(lines), encoding="utf-8")
    args = ["--of", "heartbeat", "--start", "2026-12-23T04:26:40Z", "--apart", str(apart), str(log)]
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
    (process, (line,)), = comparison_day.read(said, "heartbeat")[0].items()
    assert process == shape_counts.PROCESS and line.totals == {"arrived": 2, "same": 1} and line.open == 1 and not line.last


def test_the_edges_ends_that_have_a_line_are_the_ones_it_asks_for() -> None:
    source = (SCRIPT.parents[2] / "fastpath" / "internal" / "edge" / "settle.go").read_text(encoding="utf-8")
    body = source.split("func settleApart(", 1)[1].split("\n}\n", 1)[0]
    (cases,) = re.findall(r"case (.+):", body)
    assert tuple(re.findall(r'"(\w+)"', cases)) == comparison_day.APART["settle"]
    assert f"metric={comparison_day.METRIC['settle']} " in source and comparison_day.APART_LINE["settle"] + " process=" in source
