"""A day of a comparison, read from its two lines for each request
(scripts/fastpath/comparison_day.py)."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "fastpath" / "comparison_day.py"
_spec = importlib.util.spec_from_file_location("comparison_day", SCRIPT)
assert _spec and _spec.loader
comparison_day = importlib.util.module_from_spec(_spec)
sys.modules["comparison_day"] = comparison_day
_spec.loader.exec_module(comparison_day)

START, DAY = 1_798_000_000_000, 86_400_000
END = START + DAY


def _arrived(number: int, process: str = "a1", of: str = "heartbeat") -> str:
    return f"2026-12-23T00:00:00Z INFO trusted_router fastpath.comparison_arrived of={of} process={process} number={number}\n"


def _ended(number: int, at: int, end: str = "same", process: str = "a1", of: str = "heartbeat", who: str = "") -> str:
    seq = " seq=3" if of == "heartbeat" else ""
    return (
        f"x fastpath.comparison_ended of={of} process={process} number={number} arrived_ms={at} "
        f"authorization_id={who or f'gwa-{process}-{number}'}{seq} end={end}\n"
    )


def _both(numbers: range, *, process: str = "a1", first: int = START, of: str = "heartbeat") -> list[str]:
    """A thousandth of a second apart, from `first`."""
    return [line for i, n in enumerate(numbers) for line in (_arrived(n, process, of), _ended(n, first + i, "same", process, of))]


def _day(lines: list[str], of: str = "heartbeat") -> dict[str, Any]:
    return comparison_day.day(lines, of, START, END)[0]


@pytest.mark.parametrize("of", ["heartbeat", "settle"])
def test_a_whole_day(of: str) -> None:
    lines = (
        _both(range(1, 701), process="a1", of=of)
        # One that ran before the day, and one that ran on past it.
        + _both(range(41, 46), process="b2", first=START - 5, of=of) + _both(range(46, 146), process="b2", of=of)
        + _both(range(1, 201), process="c3", first=END - 200, of=of) + _both(range(201, 211), process="c3", first=END, of=of)
        # Another comparison's lines are nothing to this one.
        + _both(range(5, 9), process="d4", of="settle" if of == "heartbeat" else "heartbeat")
    )
    assert _day(lines, of) == {
        "of": of, "processes": 3, "arrived": 1000, "compared": 1000, "ends": {"same": 1000}, "lines_missing_or_twice": 0,
        "first_of_them": [], "wrong": {}, "apart": 0, "whole": True, "counts": True,
    }


@pytest.mark.parametrize("without, fault", [
    (_arrived(500), "number 500: 0 arrived, 1 ended"),
    (_ended(500, START + 499), "number 500: 1 arrived, 0 ended"),
    (_ended(1200, START + 1199), "number 1200: 1 arrived, 0 ended"),
    (_arrived(1), "number 1: 0 arrived, 1 ended"),
    (_ended(1, START), "number 1: 1 arrived, 0 ended"),
])
def test_a_line_that_is_missing_is_found(without: str, fault: str) -> None:
    lines = _both(range(1, 1201))
    lines.remove(without)
    found = _day(lines)
    assert found["first_of_them"] == [f"process a1 {fault}"] and not found["whole"] and not found["counts"]


def test_a_request_with_neither_line_is_found_by_its_number() -> None:
    lines = _both(range(1, 601)) + _both(range(602, 1202), first=START + 601)
    assert _day(lines)["first_of_them"] == ["process a1 number 601: 0 arrived, 0 ended"]
    # Also the last of the day, when the next day's are there.
    lines = _both(range(1, 1101)) + _both(range(1102, 1110), first=END)
    assert _day(lines)["first_of_them"] == ["process a1 number 1101: 0 arrived, 0 ended"]


@pytest.mark.parametrize("at", [START, END], ids=["of the day", "of the next"])
def test_a_process_that_was_idle_before_the_day_is_asked_for_its_last_one(at: int) -> None:
    lines = [*_both(range(1, 1001)), *_both(range(57, 60), process="b2", first=at)]
    assert _day(lines)["first_of_them"] == ["process b2 begins at number 57: the line that ended 56 is wanted"]
    assert _day([*lines, _ended(56, START - 7_200_000, process="b2")])["whole"]
    # One from the day itself says that there is more to have.
    assert not _day([*lines, _ended(56, START + 1, process="b2")])["whole"]


def test_a_line_written_twice_is_found() -> None:
    found = _day([*_both(range(1, 1201)), _ended(7, START + 6)])
    assert found["first_of_them"] == ["process a1 number 7: 1 arrived, 2 ended"] and not found["counts"]


def test_two_that_arrived_together_at_the_days_turn_are_each_in_their_own_day() -> None:
    lines = _both(range(1, 5), first=START - 10)
    lines += [_arrived(5), _ended(5, START), _arrived(6), _ended(6, START - 1), *_both(range(7, 1107), first=START + 1)]
    lines += [_arrived(1107), _ended(1107, END), _arrived(1108), _ended(1108, END - 1)]
    found = _day(lines)
    assert found["whole"] and found["arrived"] == 1 + 1100 + 1


@pytest.mark.parametrize("end, counts", [("differs", False), ("failed", False), ("failed.busy", False), ("not_leased", True)])
def test_what_a_day_may_hold(end: str, counts: bool) -> None:
    found = _day([*_both(range(1, 1201)), _arrived(1201), _ended(1201, START + 1200, end)])
    assert found["whole"] and found["counts"] is counts and found["ends"][end] == 1


def test_a_day_needs_a_thousand_compared() -> None:
    few = _both(range(1, 1000))
    assert not _day(few)["counts"] and _day(few)["whole"]
    assert _day([*few, _arrived(1000), _ended(1000, START + 999)])["counts"]
    assert not _day([])["counts"]


def test_the_streams_counted_apart_are_named(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    log, apart = tmp_path / "log", tmp_path / "apart"
    lines = _both(range(1, 1001))
    for i, word in enumerate(("no_verdict", "decided", "other_sequence", "not_asked", "not_taken", "no_verdict"), start=1001):
        lines += [_arrived(i), _ended(i, START + i, word, who="gwa-x" if i in (1001, 1006) else "")]
    log.write_text("".join(lines), encoding="utf-8")
    args = ["--of", "heartbeat", "--start", "2026-12-23T04:26:40Z", "--apart", str(apart), str(log)]
    assert comparison_day.milliseconds(args[3]) == START
    assert comparison_day.main(args) == 0
    assert json.loads(capsys.readouterr().out)["apart"] == 4
    assert apart.read_text(encoding="utf-8").split() == ["gwa-a1-1002", "gwa-a1-1003", "gwa-a1-1004", "gwa-x"]
    log.write_text("".join(lines[:-1]), encoding="utf-8")
    assert comparison_day.main(args) == 1
