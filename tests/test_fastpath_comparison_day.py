"""A day of a comparison, read from each process's running totals
(scripts/fastpath/comparison_day.py)."""

from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import importlib.util
import io
import itertools
import json
import os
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
METRIC = {"heartbeat": "heartbeat_rules", "settle": "edge_settles", "edge_heartbeat": "edge_heartbeats"}


def _line(
    at: int,
    process: str = "a1",
    last: int = 0,
    of: str = "heartbeat",
    open_: int = 0,
    *,
    instance: str | None = None,
    held_back: dict[str, int] | None = None,
    not_streaming: dict[str, int] | None = None,
    messages: dict[str, int] | None = None,
    **ends: int,
) -> str:
    totals = {"arrived": sum(ends.values()) + open_, **ends}
    inst = f"inst-{process}" if instance is None else instance
    prefix = f"{inst} " if inst else ""
    tail = f" held_back={json.dumps(held_back, separators=(',', ':'))}" if held_back is not None else ""
    if not_streaming is not None:
        tail += f" not_streaming={json.dumps(not_streaming, separators=(',', ':'))}"
    if messages is not None:
        tail += f" messages={json.dumps(messages, separators=(',', ':'))}"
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
    owner: str | None = None,
) -> str:
    prefix = f"{instance} " if instance else ""
    stamp = f"{_iso(at)} " if at is not None else ""
    if of == "settle":
        return f"{prefix}{stamp}fastpath.settle_differs authorization_id={who} what={what} python={status} members={members}\n"
    if of == "edge_heartbeat" and owner is not None:
        # The owner's answer that is not as the rules have it, as the nodes' own test has the line.
        words = SCRIPT.parents[2] / "fastpath" / "testdata" / "edge_heartbeat_words_v1.json"
        said = json.loads(words.read_text(encoding="utf-8"))["owner_diff_line"].replace("AUTHORIZATION", who).replace("SEQ", str(seq))
        return f"{prefix}{stamp}{said.replace('STATUS', owner)}\n"
    if of == "edge_heartbeat":
        return (
            f"{prefix}{stamp}fastpath.heartbeat_differs authorization_id={who} seq={seq} what=seq edge_status=200 "
            "edge_reason=accepted python_status=200 python_reason=accepted trace=-\n"
        )
    return (
        f"{prefix}{stamp}fastpath.heartbeat_rules_differ authorization_id={who} seq={seq} "
        "row_before=2 owner_before=2 row=accepted owner=stale_seq\n"
    )


def _owner_of(word: str) -> str | None:
    """The owner's answer that this word of the counts is of, if it is one."""
    return word.removeprefix("asked.") if word.startswith("asked.") else None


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


def _served_for(lines: Sequence[str], of: str = "heartbeat", end: int = END) -> dict[str, list[int]]:
    """Build platform serving records matching the valid totals lines before the end."""
    parsed = comparison_day.read(lines, of)
    records: dict[str, list[int]] = defaultdict(list)
    for said in parsed.totals.values():
        for line in said:
            if START <= line.at < end:
                records[line.instance].append(line.at)
    return dict(records)


def _passes_for(lines: Sequence[str], of: str) -> dict[str, Any]:
    """What each process of the lines wrote of its passes: a line with each of its totals."""
    return {
        process: comparison_day.Passes(
            said[0].at, [line.at for line in said], next((line.at for line in said if line.last), None))
        for process, said in comparison_day.read(lines, of).totals.items()
    }


def _iso(at: int) -> str:
    return dt.datetime.fromtimestamp(at / 1000, tz=dt.UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _write_served(path: Path, records: Mapping[str, Sequence[int]]) -> Path:
    rows = [f"{inst} {_iso(at)}\n" for inst, times in sorted(records.items()) for at in times]
    path.write_text("".join(rows), encoding="utf-8")
    return path


def _gone_on(lines: Sequence[str], of: str, end: int) -> list[str]:
    """The lines, and past the ten minutes after the end one more of each process that was
    there after it and had not ended: it goes on with the totals it had."""
    latest: dict[str, tuple[int, str]] = {}
    for line in lines:
        said = re.search(rf"metric={METRIC[of]} process=(\w+) last=([01]) at_ms=(\d+)", line)
        if said and (said[1] not in latest or int(said[3]) >= latest[said[1]][0]):
            latest[said[1]] = (int(said[3]), line)
    return [*lines, *(
        line.replace(f"at_ms={at}", f"at_ms={end + 10 * MINUTE}") for at, line in latest.values()
        if end <= at < end + 10 * MINUTE and "last=0" in line)]


@pytest.fixture(autouse=True)
def _no_least_forgives_nothing_but_the_numbers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Whatever a log of Python's heartbeats lacks in these tests, a size says
    the same of it with --no-least as without, but for how many it needs."""
    real = comparison_day.day

    def day(lines: Sequence[str], of: str, start: int, end: int, served: Mapping[str, Sequence[int]],
            explained: Sequence[str] = (), *rest: Any, **more: Any) -> tuple[dict[str, Any], list[str]]:
        lines = list(lines)
        found = real(lines, of, start, end, served, explained, *rest, **more)
        if of == "heartbeat" and comparison_day.size_fault(of, start, end) is None:
            (least, whose), (none, too) = (
                real(lines, of, start, end, served, explained, size=True, no_least=no) for no in (False, True))
            assert (none["no_least"], none["served_least"], none["held_back_least"]) == (True, 0, 0)
            assert none["counts"] is (none["whole"] and not none["wrong"])
            needed, asked = ({name: said for name, said in one.items() if name not in ("no_least", "served_least", "held_back_least", "counts")}
                             for one in (least, none))
            assert asked == needed and none.keys() == least.keys() and too == whose
        return found

    monkeypatch.setattr(comparison_day, "day", day)


def _judge(lines: Sequence[str], of: str, start: int, end: int, *rest: Any, **more: Any) -> tuple[dict[str, Any], list[str]]:
    return comparison_day.day(_gone_on(lines, of, end), of, start, end, *rest, **more)


def _day(
    lines: list[str],
    of: str = "heartbeat",
    explained: tuple[str, ...] = (),
    *,
    served: Mapping[str, Sequence[int]] | None = None,
    earlier: Sequence[int] = (),
) -> dict[str, Any]:
    records = _served_for(lines, of) if served is None else served
    return _judge(lines, of, START, END, records, explained, earlier)[0]


@pytest.mark.parametrize("of", ["heartbeat", "settle", "edge_heartbeat"])
def test_a_whole_day(of: str) -> None:
    lines = [
        *_served("a1", of, had=70),
        # One that stopped within the day, and one that stopped before it.
        _line(START + MINUTE, "b2", of=of, same=5), _line(START + 2 * MINUTE, "b2", last=1, of=of, same=9),
        _line(START - MINUTE, "c3", last=1, of=of, same=400),
        # Another comparison's lines are nothing to this one.
        *(_line(START + MINUTE, f"d{n}", of=other, differs=3) for n, other in enumerate(METRIC) if other != of),
    ]
    assert _day(lines, of) == {
        # 1200 and 9, of which the first of a1's, its last and the first five of b2's
        # may have been of other days.
        "of": of, "start": comparison_day._iso_ms(START), "end": comparison_day._iso_ms(END),
        "processes": 2, "arrived": 1209, "compared": 1198 + 4, "least": 1000, "ends": {"same": 1209},
        "faults": 0, "first_of_them": [], "ended_by_force": {}, "unexplained": [], "wrong": {}, "between_snapshots": 0, "apart": 0,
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
    assert _day(late)["first_of_them"] == [f"process a1 has 1 at {END + 10 * MINUTE} that arrived and did not end"]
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


NO_SNAPSHOT = "failed.no_snapshot"


def _snapshot_ended(at: int, instance: str = "inst-a1") -> str:
    """A node's line of the end of its routing snapshot, which has whole seconds."""
    assert at % 1000 == 0
    return (f"{instance} {_iso(at + 2)} 2026/12/23 04:30:00 fastpath edge snapshot: expired "
            f"sha256={'5e' * 32} not_after={at // 1000}\n")


def _without_snapshot(number: int, at: int, process: str = "a1", instance: str = "inst-a1") -> str:
    """The line of a settle that found its node without a routing snapshot, as the node's journal has it."""
    said = _apart(number, NO_SNAPSHOT, f"gwa-{process}-{number}", process, "settle", instance="")
    return f"{instance} {_iso(at)} 2026/12/23 04:30:00 {said}"


@pytest.mark.parametrize(("after", "right"), [(-1, False), (0, True), (13_300, True), (60_000, True), (60_001, False)])
def test_a_settle_just_after_its_nodes_snapshot_ended_is_right(after: int, right: bool) -> None:
    """The edge has none until the router has compiled the next, and passes the settle on."""
    ended = START + 3 * HOUR
    lines = [*_served(of="settle", **{NO_SNAPSHOT: 2}), _snapshot_ended(ended),
             _without_snapshot(1, ended + 500), _without_snapshot(2, ended + after)]
    found = _day(lines, "settle")
    assert found["whole"] and found["counts"] is right, found
    assert found["wrong"] == ({} if right else {NO_SNAPSHOT: 1})
    assert found["between_snapshots"] == (2 if right else 1)
    assert found["ends"][NO_SNAPSHOT] == found["apart"] == 2


@pytest.mark.parametrize("ended", ["nowhere", "on another node", "before the last end", "without a time"])
def test_a_settle_without_a_snapshot_is_wrong_when_its_node_told_of_no_end(ended: str) -> None:
    at = START + 3 * HOUR
    told = {
        "nowhere": [],
        "on another node": [_snapshot_ended(at - 1000, "inst-b2")],
        # A node that got no other snapshot after that one.
        "before the last end": [_snapshot_ended(at - HOUR)],
        "without a time": [_snapshot_ended(at - 1000)],
    }[ended]
    apart = _without_snapshot(1, at)
    if ended == "without a time":
        apart = _apart(1, NO_SNAPSHOT, "gwa-1", of="settle")
    found = _day([*_served(of="settle", **{NO_SNAPSHOT: 1}), *told, apart], "settle")
    assert found["whole"] and not found["counts"], found
    assert found["wrong"] == {NO_SNAPSHOT: 1} and found["between_snapshots"] == 0


def test_a_settle_without_a_snapshot_that_a_process_did_not_count_is_judged_alike() -> None:
    """One that was ended by force has not said all in its totals; its lines have the rest."""
    lines = [*_served(of="settle", **{NO_SNAPSHOT: 1}), _snapshot_ended(END - HOUR), _without_snapshot(1, END - HOUR + 900)]
    assert _day([*lines, _without_snapshot(2, END - HOUR + 950)], "settle")["wrong"] == {}
    found = _day([*lines, _without_snapshot(2, END - 30 * MINUTE)], "settle")
    assert found["wrong"] == {NO_SNAPSHOT: 1} and found["between_snapshots"] == 1 and not found["counts"]


def test_one_without_a_snapshot_whose_line_is_lost_is_a_fault() -> None:
    lost = _day([*_served(of="settle", **{NO_SNAPSHOT: 1}), _snapshot_ended(START + HOUR)], "settle")
    assert not lost["whole"] and not lost["counts"] and lost["wrong"] == {NO_SNAPSHOT: 1}


def test_no_other_failure_is_let_through_just_after_a_snapshots_end() -> None:
    at = START + HOUR
    other = _apart(1, "failed.no_admitter", "gwa-1", of="settle", instance="")
    lines = [*_served(of="settle", **{NO_SNAPSHOT: 1, "failed.no_admitter": 1}), _snapshot_ended(at),
             _without_snapshot(1, at + 10), f"inst-a1 {_iso(at + 20)} {other}"]
    found = _day(lines, "settle")
    assert found["whole"] and not found["counts"] and found["wrong"] == {"failed.no_admitter": 1}


def test_another_failure_just_after_a_snapshots_end_does_not_speak_for_one_without_a_snapshot() -> None:
    """Each kind of failure has a first of its own."""
    at = START + HOUR
    other = _apart(1, "failed.busy", "gwa-1", of="settle", instance="")
    lines = [*_served(of="settle", **{NO_SNAPSHOT: 1, "failed.busy": 1}), _snapshot_ended(at),
             f"inst-a1 {_iso(at + 20)} {other}", _without_snapshot(1, at + HOUR)]
    found = _day(lines, "settle")
    assert found["whole"] and found["wrong"] == {"failed.busy": 1, NO_SNAPSHOT: 1} and found["between_snapshots"] == 0


def test_a_heartbeat_that_failed_without_a_snapshot_is_wrong() -> None:
    """The edge says "passed" of those, so the word itself is a fault there, whatever ended."""
    found = _day([*_served(of="edge_heartbeat", **{NO_SNAPSHOT: 1}), _snapshot_ended(START + HOUR)], "edge_heartbeat")
    assert not found["counts"] and found["wrong"] == {NO_SNAPSHOT: 1}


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
    log.write_text("".join(_gone_on(lines, "heartbeat", END)), encoding="utf-8")
    args = [
        "--of", "heartbeat", "--start", "2026-12-23T04:26:40Z",
        "--served", str(served_file), "--apart", str(apart), str(log),
    ]
    assert comparison_day.milliseconds(args[3]) == START
    assert comparison_day.main(args) == 0
    assert json.loads(capsys.readouterr().out)["apart"] == 2
    assert apart.read_text(encoding="utf-8").split() == ["gwa-x", "gwa-y"]
    log.write_text("".join(_gone_on(lines[:-1], "heartbeat", END)), encoding="utf-8")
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
    lines = json.loads((SCRIPT.parents[2] / "fastpath" / "testdata" / "edge_lines_v1.json").read_text(encoding="utf-8"))
    assert len(lines["heartbeat_differs"]) == 2
    for form in lines["heartbeat_differs"]:
        assert form.startswith(comparison_day.DIFF_LINE["edge_heartbeat"] + " authorization_id=")
    assert f" metric={comparison_day.METRIC['edge_heartbeat']} process=" in lines["heartbeats_total"]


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
    found, apart_ids = _judge(lines, "settle", START, END, served, explained=("cc",))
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
    hb_found, hb_apart = _judge(hb_lines, "heartbeat", START, END, hb_served, explained=("cc",))
    assert hb_found["counts"] and hb_found["ends"]["no_verdict"] == 1 and hb_apart == ["gwa-late"]

    # Missing numbers before a past apart line are still faulted.
    gap_lines = [
        *hb_base,
        _line(START + MINUTE, "cc", of="heartbeat", same=10),
        _apart(2, "no_verdict", "gwa-two", process="cc", of="heartbeat"),
    ]
    gap_found, gap_apart = _judge(gap_lines, "heartbeat", START, END, hb_served, explained=("cc",))
    assert not gap_found["whole"] and not gap_found["counts"]
    assert gap_found["first_of_them"] == ["process cc has no line of its no_verdict number 1"]
    assert gap_found["ends"]["no_verdict"] == 2 and gap_apart == ["gwa-two"]

    # A post-day apart line already reflected in a post-day totals line does not taint today.
    post_lines = [
        *base,
        _line(END + 5 * MINUTE, "a1", of="settle", same=1002, failed_busy=1).replace('"failed_busy"', '"failed.busy"'),
        _apart(1, "failed.busy", "gwa-tomorrow", process="a1", of="settle"),
    ]
    post_found, post_apart = _judge(post_lines, "settle", START, END, _served_for(base, "settle"))
    assert post_found["counts"] and post_found["wrong"] == {} and post_apart == []


@pytest.mark.parametrize("of", ["settle", "heartbeat", "edge_heartbeat"])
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

    # One more than ten minutes after the day counts for nothing.
    post = [
        *base,
        _line(END + 10 * MINUTE, "a1", of=of, same=1002),
        _line(END + 12 * MINUTE, "a1", of=of, same=1002, differs=1),
        _diff("gwa-post", of, instance="inst-a1", at=END + 11 * MINUTE),
    ]
    assert _day(post, of, served=_served_for(base, of))["counts"]

    # Finding 4 / C2: process A writes an in-day differs after its last totals
    # and stops for an explained reason; process B on the SAME instance reports
    # a clean closing line, then increments differs 5 minutes after the day with
    # B's individual differs line lost. A's line may stand for B's there, and the
    # day does not count either way.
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

    # Finding 11 / C2: a differs more than ten minutes before the day, already
    # counted in the last totals from before those ten, must NOT spoil the day.
    pre_day_totals = _served("a1", of, got=1200, differs=1)
    pre_day_totals[0] = _line(START - MINUTE, "a1", of=of, same=0, differs=1)
    pre_day_totals[1] = _line(START + MINUTE, "a1", of=of, same=1, differs=1)
    finding11 = [
        _line(START - 10 * MINUTE - 1, "a1", of=of, same=0, differs=1),
        *pre_day_totals,
        _diff("gwa-before-midnight", of, instance="inst-a1", at=START - 11 * MINUTE),
    ]
    found11 = _day(finding11, of, served=_served_for(pre_day_totals, of))
    assert found11["whole"] and found11["counts"] and found11["wrong"] == {}

    # A pre-day differs on another instance with no totals lines also counts for nothing.
    found11_other = _day(
        [*base, _diff("gwa-old-inst", of, instance="inst-gone", at=START - 11 * MINUTE)],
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
    """Finding 5 / C8: every in-day test but that of a difference is start <= t < end,
    with millisecond flooring. A difference near midnight is of both days."""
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
    # floored to END. It spoils both days.
    end_plus_500us = (
        dt.datetime.fromtimestamp(END / 1000, tz=dt.UTC).strftime("%Y-%m-%dT%H:%M:%S") + ".000500Z"
    )
    assert comparison_day.milliseconds(end_plus_500us) == END
    diff_name = comparison_day.DIFF_LINE[of]
    diff_after_midnight = f"inst-a1 {end_plus_500us} {diff_name} authorization_id=gwa-500us\n"
    d1, _ = _judge([*day1_lines, diff_after_midnight], of, START, END, _served_for(day1_lines, of))
    assert d1["whole"] and not d1["counts"] and d1["wrong"] == {"differs": 1}
    d2_served = {"inst-a1": [next_start + 5 * MINUTE]}
    d2, _ = _judge([*day2_lines, diff_after_midnight], of, next_start, next_end, d2_served)
    assert d2["whole"] and not d2["counts"] and d2["wrong"] == {"differs": 1}

    # So does one 1 ms before midnight, and without one both days count.
    diff_before_midnight = _diff("gwa-end-minus-1", of, instance="inst-a1", at=END - 1)
    d1_hit, _ = _judge([*day1_lines, diff_before_midnight], of, START, END, _served_for(day1_lines, of))
    assert d1_hit["whole"] and not d1_hit["counts"] and d1_hit["wrong"] == {"differs": 1}
    d2_hit, _ = _judge([*day2_lines, diff_before_midnight], of, next_start, next_end, d2_served)
    assert d2_hit["whole"] and not d2_hit["counts"] and d2_hit["wrong"] == {"differs": 1}
    assert _judge(day1_lines, of, START, END, _served_for(day1_lines, of))[0]["counts"]
    assert _judge(day2_lines, of, next_start, next_end, d2_served)[0]["counts"]

    # Served time at END (or END + 500 us) is outside Day 1 and inside Day 2.
    d1_served_end, _ = _judge(
        day1_lines, of, START, END, {**_served_for(day1_lines, of), "inst-next": [END]},
    )
    assert d1_served_end["whole"] and d1_served_end["counts"]
    d2_served_start, _ = _judge(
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
    d1_at_end, _ = _judge(at_end_totals, of, START, END, _served_for(at_end_totals, of))
    assert d1_at_end["compared"] == 999 and not d1_at_end["whole"] and not d1_at_end["counts"]
    assert d1_at_end["wrong"] == {"differs": 1}


@pytest.mark.parametrize("of", sorted(METRIC))
def test_a_difference_within_ten_minutes_of_the_day_counts_against_it(of: str) -> None:
    """A process ended by force says nothing of what it had in flight, so whose day a
    difference so near is of cannot be told, whatever else is known of its instance."""
    whole = _served("a1", of, got=1200)
    near = (START - comparison_day.SILENT, START - 1, END + 1, END + comparison_day.SILENT - 1)
    # A clean report, then an explained stop, with and without a sampled request after it;
    # one in the day whose request came before it; and a process that never reported, its
    # instance's next one having done so since.
    stopped = [_line(END - 90_000, "b2", of=of, same=30), _line(END - 30_000, "b2", of=of, same=40)]
    opening = [_line(START - 30_000, "b2", of=of, same=5)]
    replaced = [_line(END + 90_000, "c3", of=of, instance="inst-b2", same=0)]
    for lines, times in (
        (stopped, [END - 30_000, END - 100]),
        (stopped, [END - 30_000]),
        (opening, [START + 500]),
        (replaced, [END - 100]),
    ):
        served = {**_served_for(whole, of), "inst-b2": times}
        clean = _day([*whole, *lines], of, explained=("b2",), served=served)
        assert clean["counts"], (lines, times)
        for at in near:
            found = _day([*whole, *lines, _diff("gwa-near", of, instance="inst-b2", at=at)], of, explained=("b2",), served=served)
            assert found["wrong"] == {"differs": 1} and not found["counts"], (lines, times, at)
        for at in (START - comparison_day.SILENT - 1, END + comparison_day.SILENT):
            far = [*whole, *lines, _diff("gwa-far", of, instance="inst-b2", at=at)]
            assert _day(far, of, explained=("b2",), served=served)["counts"], (lines, times, at)


@pytest.mark.parametrize("members", ["-", "charge,shard"])
def test_a_record_that_differs_is_counted_by_its_first_line_alone(members: str) -> None:
    """The newer release says the members in a second line and the older in the first. A node
    that stopped after it has neither its totals nor the second line to tell of it."""
    lines = _served(of="settle")
    diff = _diff("gwa-record", what="record", members=members)
    assert _day(lines, "settle")["counts"]
    found = _day([*lines, diff], "settle")
    assert found["wrong"] == {"differs": 1} and not found["counts"]


@pytest.mark.parametrize("name", ["settle_apart", "settle_differs"])
def test_a_line_given_an_events_name_in_an_id_is_not_that_event(name: str) -> None:
    lines = _served(of="settle")
    said = f"inst-a1 {_iso(START + MINUTE)} fastpath.settle_record_members authorization_id=fastpath.{name} members=unread\n"
    assert _day([*lines, said], "settle") == _day(lines, "settle")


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

    # And at a size of step 11, whether the later line is a last one or not.
    for last in (0, 1):
        after = [*_settle_size(), _line(START + 5 * MINUTE, "b2", last=1, of="settle", held_back={}, answered=5),
                 _line(START + 6 * MINUTE, "b2", last=last, of="settle", held_back={}, answered=5)]
        passes = {"a1": A1_PASSES, "b2": _passes(START + 4 * MINUTE, START + 4 * MINUTE, START + 6 * MINUTE)}
        found_size = _read_settle_size(after, passes=passes)
        assert not found_size["whole"] and not found_size["counts"]
        assert any("process b2 has a totals line" in fault for fault in found_size["first_of_them"]), found_size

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


def test_hours_option_is_removed_and_no_read_is_shorter_than_a_gates_window(tmp_path: Path) -> None:
    """Finding 9 / C5: --hours is removed. Without --end a day is 24 consecutive hours."""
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

    with pytest.raises(ValueError, match="four hours or more"):
        _judge(lines, "heartbeat", START, START + HOUR, _served_for(lines))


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


@pytest.mark.parametrize("end, wrong", [
    ("passed.no_rules", True), ("gap.body", True), ("failed.busy", True), ("failed.panic", True),
    # Of an edge that answers, as it does from step 14 on.
    ("answered.accepted", True), ("answered.replay", True), ("asked.retry", True), ("unwritten", True),
    ("same.would_pass", True),
    ("passed.not_marked", False), ("owner_refused", False), ("owner_retry", False), ("retry", False),
    ("row_changed", False), ("unanswered", False),
])
def test_an_edge_heartbeats_ends_need_no_line_and_the_wrong_ones_are_told_of(end: str, wrong: bool) -> None:
    lines = [line.replace('"the_end"', f'"{end}"') for line in _served(of="edge_heartbeat", the_end=1)]
    found = _day(lines, "edge_heartbeat")
    assert found["whole"] and found["ends"] == {"same": 1200, end: 1}
    assert found["wrong"] == ({end: 1} if wrong else {}) and found["counts"] is not wrong
    # Owner disagreements (such as asked.stale) write a fastpath.heartbeat_differs line,
    # so missing that line fails whole while providing it keeps whole=True and wrong={word: 1}.
    if end == "asked.retry":
        stale_lines = [line.replace('"the_end"', '"asked.stale"') for line in _served(of="edge_heartbeat", the_end=1)]
        missing_diff = _day(stale_lines, "edge_heartbeat")
        assert not missing_diff["whole"] and missing_diff["wrong"] == {"asked.stale": 1} and not missing_diff["counts"]
        with_diff = _day([*stale_lines, _diff("gwa-1", "edge_heartbeat", at=START + 3 * MINUTE, owner="stale")], "edge_heartbeat")
        assert with_diff["whole"] and with_diff["ends"] == {"same": 1200, "asked.stale": 1}
        assert with_diff["wrong"] == {"asked.stale": 1} and not with_diff["counts"]


def test_every_end_that_the_edge_gives_a_heartbeat_is_one_that_was_judged() -> None:
    """A new end is wrong or right on a day by someone's choice, not by being
    unknown to the reader. The edge's own test holds what it writes to the shared
    file (TestEdgeHeartbeatVocabularyAndHeldBack)."""
    words = SCRIPT.parents[2] / "fastpath" / "testdata" / "edge_heartbeat_words_v1.json"
    shared = json.loads(words.read_text(encoding="utf-8"))
    totals, unlisted = set(shared["totals"]), shared["unlisted"]
    right = {
        "same", "owner_refused", "owner_retry", "retry", "row_changed", "unanswered",
        "passed.body", "passed.boot_missing", "passed.boot_unchecked", "passed.boot_unread", "passed.cached_refusal",
        "passed.content_type", "passed.no_snapshot", "passed.not_marked", "passed.row_canceled", "passed.row_unread",
        "passed.row_unreadable", "passed.usage_overflow",
    }
    # What an answer, or a question to an owner, ends as: on a day the edge gives none.
    answering = {word for word in totals if word.split(".")[0] in ("answered", "asked")}
    assert len(answering) == 22
    wrong = {
        "differs", "gap.body", "failed.body", "failed.busy", "failed.panic", "passed.no_rules", "same.would_pass", "unwritten",
    } | answering
    assert not right & wrong and right | wrong == totals - {"arrived"}
    # Every other heartbeat of that day is the same.
    for word in totals - {"arrived", "same"}:
        lines = [line.replace('"the_end"', f'"{word}"') for line in _served(of="edge_heartbeat", the_end=1)]
        assert _day(lines, "edge_heartbeat")["wrong"] == ({word: 1} if word in wrong else {}), word
    # An end that the edge's code gave no word fails a day, however many heartbeats are the same, and a size.
    assert unlisted not in totals
    lines = [line.replace('"the_end"', f'"{unlisted}"') for line in _served(of="edge_heartbeat", the_end=1)]
    found = _day(lines, "edge_heartbeat")
    assert found["whole"] and found["ends"] == {"same": 1200, unlisted: 1}
    assert found["wrong"] == {unlisted: 1} and not found["counts"]
    assert _read_settle_size(_settle_size(of="edge_heartbeat"), of="edge_heartbeat")["counts"]
    size = _read_settle_size(_settle_size(of="edge_heartbeat", **{unlisted: 1}), of="edge_heartbeat")
    assert not size["whole"] and not size["counts"], size
    assert any(repr(unlisted) in fault for fault in size["first_of_them"]), size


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
    log.write_text("".join(_gone_on(ok_lines, "heartbeat", END)), encoding="utf-8")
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


def test_edge_totals_with_not_streaming_is_read_and_validated() -> None:
    """Decision 6: comparison_day reads edge settles total lines with and
    without not_streaming={...}, validates its counts against totals, and
    refuses it on non-settle lines."""
    without_ns = (
        f"node-a fastpath edge settles total: metric=edge_settles process=a1 last=1 "
        f'at_ms={START + MINUTE} totals={{"arrived":3,"answered":1,"same":2}} held_back={{"same":1}}\n'
    )
    with_ns = (
        f"node-a fastpath edge settles total: metric=edge_settles process=a1 last=1 "
        f'at_ms={START + MINUTE} totals={{"arrived":3,"answered":1,"same":2}} '
        f'held_back={{"same":1}} not_streaming={{"answered":1,"same":1}}\n'
    )
    parsed_without = comparison_day.read([without_ns], "settle", size=True)
    assert parsed_without.faults == []
    assert dict(parsed_without.totals["a1"][0].not_streaming) == {}

    parsed_with = comparison_day.read([with_ns], "settle", size=True)
    assert parsed_with.faults == []
    assert dict(parsed_with.totals["a1"][0].not_streaming) == {"answered": 1, "same": 1}

    # Plain mode (without --size) accepts not_streaming too.
    parsed_plain = comparison_day.read([with_ns], "settle")
    assert parsed_plain.faults == []
    assert dict(parsed_plain.totals["a1"][0].not_streaming) == {"answered": 1, "same": 1}

    # Exceeds totals is refused.
    over_totals = (
        f"node-a fastpath edge settles total: metric=edge_settles process=a1 last=1 "
        f'at_ms={START + MINUTE} totals={{"arrived":2,"same":2}} held_back={{}} not_streaming={{"same":3}}\n'
    )
    assert any("impossible not_streaming" in f for f in comparison_day.read([over_totals], "settle").faults)

    # arrived in not_streaming is refused.
    has_arrived = (
        f"node-a fastpath edge settles total: metric=edge_settles process=a1 last=1 "
        f'at_ms={START + MINUTE} totals={{"arrived":2,"same":2}} held_back={{}} not_streaming={{"arrived":1}}\n'
    )
    assert any("not_streaming" in f for f in comparison_day.read([has_arrived], "settle").faults)

    # Unknown word under --size is refused.
    bad_word = (
        f"node-a fastpath edge settles total: metric=edge_settles process=a1 last=1 "
        f'at_ms={START + MINUTE} totals={{"arrived":2,"same":2}} held_back={{}} not_streaming={{"bogus":1}}\n'
    )
    assert any("invalid settle word" in f for f in comparison_day.read([bad_word], "settle", size=True).faults)

    # not_streaming on heartbeat lines is refused.
    hb_with_ns = (
        f"node-a fastpath edge heartbeats total: metric=edge_heartbeats process=a1 last=1 "
        f'at_ms={START + MINUTE} totals={{"arrived":1,"same":1}} held_back={{}} not_streaming={{"same":1}}\n'
    )
    assert any("unexpected not_streaming" in f for f in comparison_day.read([hb_with_ns], "edge_heartbeat").faults)


def test_edge_totals_with_messages_is_read_and_validated() -> None:
    """comparison_day reads edge settles total lines with messages={...} (alone
    or right after not_streaming={...}), validates disjoint counts against totals,
    and refuses messages={...} on heartbeat lines."""
    with_msg = (
        f"node-a fastpath edge settles total: metric=edge_settles process=a1 last=1 "
        f'at_ms={START + MINUTE} totals={{"arrived":5,"answered":2,"same":3}} '
        f'held_back={{"same":1}} not_streaming={{"answered":1,"same":1}} messages={{"answered":1,"same":2}}\n'
    )
    parsed = comparison_day.read([with_msg], "settle", size=True)
    assert parsed.faults == []
    assert dict(parsed.totals["a1"][0].not_streaming) == {"answered": 1, "same": 1}
    assert dict(parsed.totals["a1"][0].messages) == {"answered": 1, "same": 2}

    msg_only = (
        f"node-a fastpath edge settles total: metric=edge_settles process=a1 last=1 "
        f'at_ms={START + MINUTE} totals={{"arrived":2,"same":2}} held_back={{}} messages={{"same":2}}\n'
    )
    parsed_only = comparison_day.read([msg_only], "settle", size=True)
    assert parsed_only.faults == [] and dict(parsed_only.totals["a1"][0].messages) == {"same": 2}

    # Combined not_streaming + messages exceeding totals is refused.
    over_combined = (
        f"node-a fastpath edge settles total: metric=edge_settles process=a1 last=1 "
        f'at_ms={START + MINUTE} totals={{"arrived":2,"same":2}} held_back={{}} '
        f'not_streaming={{"same":1}} messages={{"same":2}}\n'
    )
    assert any("impossible not_streaming and messages" in f for f in comparison_day.read([over_combined], "settle").faults)

    # arrived in messages is refused.
    has_arrived = (
        f"node-a fastpath edge settles total: metric=edge_settles process=a1 last=1 "
        f'at_ms={START + MINUTE} totals={{"arrived":2,"same":2}} held_back={{}} messages={{"arrived":1}}\n'
    )
    assert any("messages" in f for f in comparison_day.read([has_arrived], "settle").faults)

    # Unknown word under --size is refused.
    bad_word = (
        f"node-a fastpath edge settles total: metric=edge_settles process=a1 last=1 "
        f'at_ms={START + MINUTE} totals={{"arrived":2,"same":2}} held_back={{}} messages={{"bogus":1}}\n'
    )
    assert any("invalid settle word" in f for f in comparison_day.read([bad_word], "settle", size=True).faults)

    # messages on heartbeat lines is refused.
    hb_with_msg = (
        f"node-a fastpath edge heartbeats total: metric=edge_heartbeats process=a1 last=1 "
        f'at_ms={START + MINUTE} totals={{"arrived":1,"same":1}} held_back={{}} messages={{"same":1}}\n'
    )
    assert any("unexpected messages" in f for f in comparison_day.read([hb_with_msg], "edge_heartbeat").faults)


@pytest.mark.parametrize(("held_back", "not_streaming", "messages", "fault"), [
    ({"same": 3}, {"same": 2, "held_back.same": 1}, {"same": 2, "held_back.same": 2}, None),
    ({"same": 1}, {"same": 2, "held_back.same": 1}, None, None),
    # More than all of the hundredth, than all of its own, and both together than all of the hundredth.
    ({"same": 1}, {"same": 2, "held_back.same": 2}, None, "impossible not_streaming"),
    ({"same": 3}, {"same": 1, "held_back.same": 2}, None, "impossible not_streaming"),
    ({"same": 3}, {"answered": 1, "held_back.same": 1}, None, "impossible not_streaming"),
    ({}, None, {"same": 2, "held_back.same": 1}, "impossible messages"),
    ({"same": 2}, None, {"same": 1, "held_back.same": 2}, "impossible messages"),
    ({"same": 2}, {"same": 2, "held_back.same": 1}, {"same": 2, "held_back.same": 2}, "impossible not_streaming and messages"),
    # What the edge answered was not of the hundredth, and no other word is.
    ({}, {"answered": 1, "held_back.answered": 1}, None, "invalid settle word 'held_back.answered' in not_streaming"),
    ({}, None, {"held_back.bogus": 1}, "invalid settle word 'held_back.bogus' in messages"),
    ({}, None, {"held_back.": 1}, "invalid settle word 'held_back.' in messages"),
])
def test_what_is_of_the_hundredth_in_a_part_is_in_both(
    held_back: dict[str, int], not_streaming: dict[str, int] | None, messages: dict[str, int] | None, fault: str | None,
) -> None:
    line = _line(START + MINUTE, of="settle", held_back=held_back, not_streaming=not_streaming, messages=messages, same=5, answered=1)
    faults = comparison_day.read([line], "settle", size=True).faults
    assert [fault for fault in faults if "impossible" in fault or "invalid" in fault] == faults
    assert len(faults) == (fault is not None) and all(fault is not None and fault in one for one in faults), faults
    # A day, which is of no size, reads nothing of the hundredth.
    if fault is None:
        [read] = comparison_day.read([line], "settle").totals["a1"]
        assert dict(read.not_streaming) == ({"same": 2} if not_streaming else {})


@pytest.mark.parametrize("part", ["not_streaming", "messages"])
def test_the_hundredths_part_grows_with_what_it_is_part_of(part: str) -> None:
    """From one line to the next, no more of the hundredth than the hundredth
    grew by, and than its own ends of that word did; and it never shrinks."""
    def faults(first: dict[str, int], then: dict[str, int], held: int) -> list[str]:
        lines = [
            _line(at, of="settle", held_back={"same": back}, same=same, not_streaming=None if part == "messages" else counts,
                  messages=counts if part == "messages" else None)
            for at, back, same, counts in ((START + MINUTE, 5, 20, first), (START + 2 * MINUTE, held, 30, then))
        ]
        parsed = comparison_day.read(lines, "settle", size=True)
        assert parsed.faults == []
        return comparison_day.faults_of("a1", parsed.totals["a1"], START, START + HOUR, of="settle")

    had = {"same": 6, "held_back.same": 2}
    assert faults(had, {"same": 8, "held_back.same": 4}, 7) == []
    [more_than_the_hundredth] = faults(had, {"same": 8, "held_back.same": 4}, 6)
    [more_than_its_own] = faults(had, {"same": 7, "held_back.same": 4}, 9)
    for said in (more_than_the_hundredth, more_than_its_own):
        assert f"{part} increment for held_back.same" in said
    [less] = faults(had, {"same": 8, "held_back.same": 1}, 7)
    assert f"counts less {part}" in less


def test_the_two_parts_grow_by_no_more_together_than_what_they_are_parts_of() -> None:
    """An end is of one route: each part alone may grow as the whole did, and
    both together may not grow by more."""
    def faults(whole: int) -> list[str]:
        lines = [
            _line(at, of="settle", held_back={}, same=same, not_streaming={"same": n}, messages={"same": n})
            for at, same, n in ((START + MINUTE, 20, 2), (START + 2 * MINUTE, whole, 5))
        ]
        parsed = comparison_day.read(lines, "settle", size=True)
        assert parsed.faults == []
        return comparison_day.faults_of("a1", parsed.totals["a1"], START, START + HOUR, of="settle")

    assert faults(26) == []
    [together] = faults(25)
    assert "not_streaming and messages increment for same" in together


RUNBOOK = Path(__file__).resolve().parents[1] / "docs" / "runbooks" / "fastpath-deploy.md"
EDGE_BACKEND = Path(__file__).resolve().parents[1] / "infra" / "fastpath_edge_backend.tf"
NODES_LINES = """(set -o pipefail; gcloud logging read 'logName="projects/quill-cloud-proxy/logs/fastpath_journal"
  AND resource.labels.zone:"us-central1-"
  AND labels."unit"="fastpath.service"
  AND (jsonPayload.MESSAGE:"metric=edge_settles" OR jsonPayload.MESSAGE=~"(^| )fastpath[.]settle_apart " OR jsonPayload.MESSAGE=~"^fastpath[.]settle_differs " OR jsonPayload.MESSAGE:"fastpath edge snapshot: expired ")
  AND timestamp>="2026-12-22T23:48:00Z" AND timestamp<"2026-12-24T00:12:00Z"' \\
  --project=quill-cloud-proxy --limit=1000000 \\
  --format='value(labels."compute.googleapis.com/resource_name",timestamp,jsonPayload.MESSAGE)' > settles.log) || exit 1
"""
PASSED_LINES = """(set -o pipefail; gcloud logging read 'logName="projects/quill-cloud-proxy/logs/fastpath_journal"
  AND resource.labels.zone:"us-central1-"
  AND labels."unit"="fastpath.service"
  AND jsonPayload.MESSAGE:"fastpath edge settle pass total: "
  AND timestamp>="2026-12-22T23:48:00Z" AND timestamp<"2026-12-24T00:12:00Z"' \\
  --project=quill-cloud-proxy --limit=1000000 --format='value(jsonPayload.MESSAGE)' > passes.log) || exit 1
"""
SERVED_LINES = """(set -o pipefail; gcloud logging read 'resource.type="http_load_balancer"
  AND resource.labels.backend_service_name="tr-fastpath-edge-backend"
  AND httpRequest.requestUrl=~"^https?://[^/?#]+/internal/gateway/settle([?].*)?$"
  AND httpRequest.serverIp:*
  AND timestamp>="2026-12-23T00:00:00Z" AND timestamp<"2026-12-24T00:00:00Z"' \\
  --project=quill-cloud-proxy --limit=1000000 --format='value(httpRequest.serverIp,timestamp)' > served_raw.txt) || exit 1
(set -o pipefail; for ip in $(cut -f1 served_raw.txt | sort -u); do for order in asc desc; do
    gcloud logging read 'logName="projects/quill-cloud-proxy/logs/compute.googleapis.com%2Fvpc_flows"
      AND jsonPayload.connection.dest_ip="'"$ip"'" AND jsonPayload.dest_instance.vm_name:*
      AND timestamp>="2026-12-22T23:00:00Z" AND timestamp<"2026-12-24T01:00:00Z"' \\
      --project=quill-cloud-proxy --order="$order" --limit=1 \\
      --format='value(jsonPayload.connection.dest_ip,jsonPayload.dest_instance.vm_name,jsonPayload.start_time,jsonPayload.end_time)' || exit 1
  done; done > nodes.txt) || exit 1
(set -o pipefail; awk -F'\\t' '
    function time(t) { sub(/Z$/, "", t); return substr((t ~ /[.]/ ? t : t ".") "000000000", 1, 29) }
    FILENAME == ARGV[1] {
      if (($1 in node) && node[$1] != $2) { print $1 " was of " node[$1] " and of " $2 > "/dev/stderr"; bad = 1 }
      if ($3 == "" || $4 == "") { print "a flow to " $1 " has no start or no end" > "/dev/stderr"; bad = 1 }
      node[$1] = $2; known++
      if (!($1 in from) || time($3) < from[$1]) from[$1] = time($3)
      if (time($4) > to[$1]) to[$1] = time($4)
      next }
    !($1 in node) { print "no node has " $1 ", which served at " $2 > "/dev/stderr"; bad = 1; next }
    { at = time($2) }
    at < from[$1] || at > to[$1] { print "the flow log has " $1 " from " from[$1] " to " to[$1] ", and it served at " at > "/dev/stderr"; bad = 1; next }
    { print node[$1], $2 }
    END { if (!known) { print "no node was read" > "/dev/stderr"; exit 1 } exit bad }' nodes.txt served_raw.txt > served.txt) || exit 1
"""
WHOLE_LINES = """log=$(wc -l < settles.log) && passed=$(wc -l < passes.log) && sample=$(wc -l < served.txt) \\
  && test "$log" -lt 1000000 && test "$passed" -lt 1000000 && test "$sample" -lt 1000000 && echo whole
"""
DAY_LINES = """python3 scripts/fastpath/comparison_day.py --of settle --start 2026-12-23T00:00:00Z \\
  --served served.txt --passes passes.log --apart apart.txt --earlier 2000 --earlier 2400 settles.log
"""


def _settle_weight_section() -> str:
    text = RUNBOOK.read_text(encoding="utf-8")
    start = text.index("## Raising the settle route weight\n")
    end = text.index("\n## Raising the heartbeat route weight\n", start)
    return text[start:end]


def _counted_day_blocks() -> list[str]:
    text = RUNBOOK.read_text(encoding="utf-8")
    section = text[text.index("### 5. Steps of the weight") : text.index("### 6. The way back")]
    day = section[section.index("The comparison's counted day is a day at `100`") :]
    return re.findall(r"```bash\n(.*?)```", day, flags=re.S)


@pytest.mark.parametrize(
    ("written", "refused"),
    [
        ([("19", "passes", "a1"), ("19", "comparison", "a1"), ("20", "passes", "b2"), ("20", "comparison", "b2")], []),
        # As a release from before the passes' totals writes them, and one from before #3884.
        ([("19", "passes", "a1"), ("19", "comparison", "a1"), ("20", "comparison", "b2")], ["20"]),
        ([("19", "passes", "a1"), ("19", "comparison", "a1"), ("20", "passes", "b2")], ["20"]),
        ([("19", "passes", "a1"), ("19", "comparison", "c3"), ("20", "passes", "b2"), ("20", "comparison", "b2")], ["19"]),
        # An id that is none, or that has more after it than an id has, and one that is not there.
        ([("19", "passes", "a1X"), ("19", "comparison", "a1Y")], []),
        ([("19", "passes", ""), ("19", "comparison", "")], []),
        ([], None),
    ],
)
def test_step_13_begins_with_both_totals_of_one_process_on_each_node(
    written: list[tuple[str, str, str]], refused: list[str] | None
) -> None:
    text = RUNBOOK.read_text(encoding="utf-8")
    section = text[text.index("## Raising the heartbeat route weight") :]
    block = section[section.index("  awk '!match($0, / process=") :]
    words = shlex.split(block[: block.index(") || exit 1")])
    said = {
        "passes": "fastpath edge heartbeat pass total: ",
        "comparison": "fastpath edge heartbeats total: metric=edge_heartbeats ",
    }
    lines = [
        f"tr-fastpath-{node}\t2026/12/24 09:30:41 {said[kind]}process={process} last=0\n"
        for node, kind, process in written
    ]
    done = subprocess.run(words, input="".join(lines * 2), capture_output=True, text=True, check=False)  # noqa: S603
    named = [process for _, _, process in written]
    unread = any(not re.fullmatch("[0-9a-f]+", process) for process in named)
    assert done.returncode == (0 if refused == [] and not unread else 1), done
    told = done.stdout.splitlines()
    if unread:
        assert told and all(line.endswith("a line names no process") for line in told)
        return
    assert len(told) == len({node for node, _, _ in written})
    assert sorted(line.split()[0].removeprefix("tr-fastpath-") for line in told if "not both" in line) == (refused or [])


def test_step_11_waits_for_a_whole_read_of_the_quarantine() -> None:
    """A settle that the books kept out is in no comparison, so the day alone does not show it."""
    text = " ".join(RUNBOOK.read_text(encoding="utf-8").split())
    only_once = text[text.index("Go on to step 11 (`TR_FASTPATH_EDGE_SETTLE_WORKSPACES`") : text.index("### 6. The way back")]
    assert "only once: - it has exited 0 for the window, or for a day." in only_once
    assert (
        '`tr_lease_quarantine`, read whole as step 7 of "Stopping, and going back" reads it, '
        "has no entry but those whose cause is mended and written down."
    ) in only_once
    stopping = text[text.index("### Stopping, and going back") :]
    read = "SELECT authorization_id, reason, quarantined_at FROM tr_lease_quarantine WHERE authorization_id > '$AFTER' ORDER BY authorization_id LIMIT 100"
    assert re.search(r" 7\. .*?read `tr_lease_quarantine` whole, a page at a time by its key", stopping)
    assert read in stopping


def _flows(ip: str, node: str, first: int, last: int) -> str:
    """An address's first flow and its last, as the runbook's second command writes them."""
    return "".join(f"{ip}\t{node}\t{_iso(a)}\t{_iso(b)}\n" for a, b in ((first, first + MINUTE), (last - MINUTE, last)))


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
    assert blocks == [NODES_LINES, PASSED_LINES, SERVED_LINES, WHOLE_LINES, DAY_LINES]
    assert f'jsonPayload.MESSAGE:"metric={comparison_day.METRIC["settle"]}"' in NODES_LINES
    apart_line = comparison_day.APART_LINE["settle"].replace(".", "[.]")
    # The node's logger puts the time before an apart line, and nothing before a difference.
    (apart_filter,) = re.findall(r'jsonPayload[.]MESSAGE=~"([^"]*settle_apart )"', NODES_LINES)
    assert apart_filter == f"(^| ){apart_line} "
    said = "fastpath.settle_apart process=a1 end=failed.busy number=1 authorization_id=gwa-1"
    assert re.search(apart_filter, said) and re.search(apart_filter, f"2026/12/23 23:59:59 {said}")
    assert not re.search(apart_filter, "fastpath.settle_record_members authorization_id=fastpath.settle_apart members=unread")
    # A difference pages, so its line is told from one that has the name in an id.
    differs = re.escape(comparison_day.DIFF_LINE["settle"]).replace("\\.", "[.]")
    assert f'jsonPayload.MESSAGE=~"^{differs} "' in NODES_LINES
    assert re.search(r'^\s*name\s*= "tr-fastpath-edge-backend"$', EDGE_BACKEND.read_text(encoding="utf-8"), flags=re.M)
    # The nodes' lines from twelve minutes before the day to twelve after it; the
    # balancer's of the day itself; and the day is the one the tool is given.
    start = dt.datetime(2026, 12, 23, tzinfo=dt.UTC)
    stamp = "%Y-%m-%dT%H:%M:%SZ"
    twelve, day = dt.timedelta(minutes=12), dt.timedelta(hours=24)
    # Two of its lines at least from outside the ten minutes that the tool looks at.
    assert twelve == dt.timedelta(milliseconds=comparison_day.SILENT + 2 * MINUTE)
    for lines in (NODES_LINES, PASSED_LINES):
        assert f'timestamp>="{(start - twelve).strftime(stamp)}" AND timestamp<"{(start + day + twelve).strftime(stamp)}"' in lines
        assert lines.count("--limit=1000000") == 1
    assert f'jsonPayload.MESSAGE:"{_pass_line().split("process=")[0][20:]}"' in PASSED_LINES
    assert SERVED_LINES.count(f'timestamp>="{start.strftime(stamp)}" AND timestamp<"{(start + day).strftime(stamp)}"') == 1
    # The flow log's have an hour more on either side, so that a node there all day is in it before and after.
    hour = dt.timedelta(hours=1)
    assert SERVED_LINES.count(f'timestamp>="{(start - hour).strftime(stamp)}" AND timestamp<"{(start + day + hour).strftime(stamp)}"') == 1
    ended = _snapshot_ended(START)
    assert 'OR jsonPayload.MESSAGE:"fastpath edge snapshot: expired ")' in NODES_LINES
    assert "fastpath edge snapshot: expired " in ended and comparison_day.SNAPSHOT_ENDED.search(ended)
    # As the edge writes it.
    logged = (RUNBOOK.parents[2] / "fastpath/internal/edge/snapshot.go").read_text(encoding="utf-8")
    assert 'p.logf("fastpath edge snapshot: expired sha256=%s not_after=%d", h.claims.SHA256, h.claims.NotAfter)' in logged
    assert f"--start {start.strftime(stamp)} " in DAY_LINES
    assert "--earlier " in DAY_LINES
    assert NODES_LINES.count("--limit=1000000") == SERVED_LINES.count("--limit=1000000") == 1
    assert WHOLE_LINES.count("-lt 1000000") == 3


@pytest.mark.parametrize(
    ("log", "passed", "sample", "fails", "whole"),
    [(2, 2, 2, "", True), (3, 2, 2, "", False), (2, 3, 2, "", False), (2, 2, 3, "", False),
     (2, 2, 2, "settles.log", False), (2, 2, 2, "passes.log", False), (2, 2, 2, "served.txt", False)],
)
def test_the_runbooks_counted_day_is_whole_only_by_counts_that_ended_well(
    tmp_path: Path, log: int, passed: int, sample: int, fails: str, whole: bool
) -> None:
    """A count that failed on the way has what it had counted."""
    for name, lines in (("settles.log", log), ("passes.log", passed), ("served.txt", sample)):
        (tmp_path / name).write_text("one\n" * lines, encoding="utf-8")
    text = WHOLE_LINES.replace("1000000", "3")
    if fails:
        text = text.replace(f"$(wc -l < {fails})", f"$(wc -l < {fails}; exit 1)")
        assert "; exit 1)" in text
    done = subprocess.run(["bash", "-c", text], cwd=tmp_path, capture_output=True, text=True, check=False)  # noqa: S603, S607
    assert (done.stdout == "whole\n") is whole and (done.returncode == 0) is whole, done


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
        said.append((end + MINUTE, 601, 1, 0))
        # And from outside the ten minutes at either end, as the read's times have them.
        said = [(start - 11 * MINUTE, 1, 0, 0), *said, (end + 11 * MINUTE, 601, 1, 0)]
        return [
            f"{node}\t{_iso(at)}\tfastpath edge settles total: metric=edge_settles process={process} last={last} "
            f'at_ms={at} totals={{"arrived":{same + apart},"same":{same},"undecided":{apart}}} held_back={{}}\n'
            for at, same, apart, last in said
        ] + [
            f"{node}\t{_iso(start + 5 * MINUTE)}\tfastpath.settle_apart process={process} "
            f"end=undecided number=1 authorization_id=gwa-{process}\n"
        ]

    nodes = tmp_path / "nodes.txt"
    nodes.write_text("".join(_flows(f"10.0.0.{n}", f"tr-fastpath-{n}", start - HOUR, end + HOUR) for n in (19, 20)), encoding="utf-8")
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
    passes = [_pass_line(process, start - HOUR, at) for process in ("a1", "b2")
              for at in range(start - 12 * MINUTE, end + 12 * MINUTE, MINUTE)]
    (tmp_path / "passes.log").write_text("".join(passes), encoding="utf-8")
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
    day = START, START + DAY
    nodes.write_text(_flows("10.0.0.19", "tr-fastpath-19", *day), encoding="utf-8")
    at = _iso(START + MINUTE)
    made = _served_awk(nodes, f"10.0.0.19\t{at}\n10.0.0.77\t{at}\n")
    assert made.returncode == 1
    assert made.stdout == f"tr-fastpath-19 {at}\n"
    assert made.stderr == f"no node has 10.0.0.77, which served at {at}\n"

    # Nor from an address that two nodes had: whose request it was is not known.
    nodes.write_text(_flows("10.0.0.19", "tr-fastpath-19", *day) + _flows("10.0.0.19", "tr-fastpath-21", *day), encoding="utf-8")
    made = _served_awk(nodes, f"10.0.0.19\t{at}\n")
    assert (made.returncode, made.stderr) == (1, "10.0.0.19 was of tr-fastpath-19 and of tr-fastpath-21\n")

    # A list with no node in it makes no file either, whatever was served.
    nodes.write_text("", encoding="utf-8")
    made = _served_awk(nodes, f"10.0.0.19\t{at}\n")
    assert made.returncode == 1 and made.stdout == ""
    assert made.stderr.endswith("no node was read\n")


@pytest.mark.parametrize(("at", "said"), [(-1000, False), (0, True), (HOUR, True), (HOUR + 1, False), (-1, False)])
def test_a_request_from_outside_an_addresss_flows_is_of_no_known_node(tmp_path: Path, at: int, said: bool) -> None:
    """Another node may have had the address then: before the first flow, or after the last that is written yet."""
    first = START // 1000 * 1000
    nodes = tmp_path / "nodes.txt"
    # The first flow and the last, in either order: each has the times of its own first and last packet.
    for lines in ([(first, first + MINUTE), (first + 50 * MINUTE, first + HOUR)], [(first + 50 * MINUTE, first + HOUR), (first, first + MINUTE)]):
        nodes.write_text("".join(f"10.0.0.19\ttr-fastpath-19\t{_iso(a)}\t{_iso(b)}\n" for a, b in lines), encoding="utf-8")
        made = _served_awk(nodes, f"10.0.0.19\t{_iso(first + at)}\n")
        assert made.returncode == (0 if said else 1)
        assert made.stdout == (f"tr-fastpath-19 {_iso(first + at)}\n" if said else "")
        assert ("the flow log has 10.0.0.19 from " in made.stderr) is not said


@pytest.mark.parametrize(("start", "end", "at", "said"), [
    ("2026-12-23T05:00:00Z", "2026-12-23T06:00:00.5Z", "2026-12-23T06:00:00.500000Z", True),
    ("2026-12-23T05:00:00Z", "2026-12-23T06:00:00.5Z", "2026-12-23T06:00:00.500000001Z", False),
    ("2026-12-23T05:00:00.000000001Z", "2026-12-23T06:00:00Z", "2026-12-23T05:00:00Z", False),
    ("2026-12-23T05:00:00.000000001Z", "2026-12-23T06:00:00Z", "2026-12-23T06:00:00Z", True),
    ("", "2026-12-23T06:00:00Z", "2026-12-23T05:30:00Z", False),
    ("2026-12-23T05:00:00Z", "", "2026-12-23T05:30:00Z", False),
])
def test_a_flows_times_are_read_to_the_last_digit_and_both_are_wanted(
    tmp_path: Path, start: str, end: str, at: str, said: bool
) -> None:
    """The log writes as many digits of a second as it has."""
    nodes = tmp_path / "nodes.txt"
    nodes.write_text(f"10.0.0.19\ttr-fastpath-19\t{start}\t{end}\n", encoding="utf-8")
    made = _served_awk(nodes, f"10.0.0.19\t{at}\n")
    assert (made.returncode == 0) is said, made
    assert (" has no start or no end" in made.stderr) is (not start or not end)


@pytest.mark.parametrize(
    ("fails", "code", "named"),
    [
        ("", 0, "10.0.0.19\ttr-fastpath-19\tasc\n10.0.0.19\ttr-fastpath-21\tdesc\n"
                "10.0.0.20\ttr-fastpath-20\tasc\n10.0.0.20\ttr-fastpath-20\tdesc\n"),
        # A read that fails is no address without a node, whichever of them it is.
        ("10.0.0.19 asc", 1, None), ("10.0.0.19 desc", 1, None), ("10.0.0.20 desc", 1, None),
    ],
)
def test_the_served_addresses_get_the_first_name_and_the_last_that_each_had(
    tmp_path: Path, fails: str, code: int, named: str | None
) -> None:
    """The runbook's own command, over a flow log that gives one line of one address in one order."""
    names = SERVED_LINES[SERVED_LINES.index("(set -o pipefail; for ip in ") : SERVED_LINES.index("(set -o pipefail; awk ")]
    (tmp_path / "gcloud").write_text(
        """#!/bin/bash
ip=$(sed -n 's/.*dest_ip="\\([^"]*\\)".*/\\1/p' <<< "$3"); order=
for word in "$@"; do case "$word" in --order=*) order=${word#--order=} ;; --limit=1) one=yes ;; esac; done
echo "$ip $order $one" >> asked.txt
[ "$ip $order" = "$FAILS" ] && exit 1
case "$ip $order" in
  "10.0.0.19 asc") printf '%s\\t%s\\t%s\\n' "$ip" tr-fastpath-19 "$order" ;;
  "10.0.0.19 desc") printf '%s\\t%s\\t%s\\n' "$ip" tr-fastpath-21 "$order" ;;
  "10.0.0.20 "*) printf '%s\\t%s\\t%s\\n' "$ip" tr-fastpath-20 "$order" ;;
esac
""", encoding="utf-8")
    (tmp_path / "gcloud").chmod(0o755)
    (tmp_path / "served_raw.txt").write_text(
        "10.0.0.20\tone\n10.0.0.19\ttwo\n10.0.0.20\tthree\n", encoding="utf-8")
    done = subprocess.run(  # noqa: S603
        ["bash", "-c", names], cwd=tmp_path, capture_output=True, text=True, check=False,  # noqa: S607
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "FAILS": fails},
    )
    assert (done.returncode, done.stderr) == (code, ""), done
    if named is not None:
        assert (tmp_path / "nodes.txt").read_text(encoding="utf-8") == named
        asked = (tmp_path / "asked.txt").read_text(encoding="utf-8").splitlines()
        assert asked == [f"10.0.0.{node} {order} yes" for node in (19, 20) for order in ("asc", "desc")]


def test_runbook_settle_route_ramp_gates_pipefail_and_rollback(tmp_path: Path) -> None:
    """Findings 7-13 / R1-R13: verify post-apply backends, truncation and
    split-window recombination, weight-zero latency gate, no per-IP fallback,
    pipefail and file-checked reads on every block, paginated Monitoring reads,
    and valid rollback references."""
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
        'OR jsonPayload.MESSAGE=~\\"^fastpath[.]settle_differs \\"'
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

    counted_blocks = [textwrap.dedent(b) for b in _counted_day_blocks()]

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
        "passes_log",
        counted_blocks[1],
        gcloud_body=f"#!/usr/bin/env bash\ncat <<'EOF'\n{_pass_line()}EOF\nexit 1\n",
    )
    _run_failing_read(
        "served_flow_log",
        counted_blocks[2],
        gcloud_body=(
            "#!/usr/bin/env bash\n"
            'if grep -q vpc_flows <<< "$3"; then printf "addr-19\\ttr-fastpath-19\\n"; exit 1; fi\n'
            'printf "addr-19\\t2026-12-23T00:00:01Z\\n"; exit 0\n'
        ),
    )
    _run_failing_read(
        "served_logging_read",
        counted_blocks[2],
        gcloud_body=(
            "#!/usr/bin/env bash\n"
            'if grep -q vpc_flows <<< "$3"; then printf "addr-19\\ttr-fastpath-19\\n"; exit 0; fi\n'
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
        ("tests/test_control_lb_deadlines.py", "test_each_weight_accepts_every_runbook_step_and_rejects_other_weights"),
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


SETTLE_SIZE_END = START + 6 * HOUR


def _settle_size(
    answered: int = 1000,
    held: int = 10,
    *,
    others: int = 200,
    first_open: int = 0,
    end: int = SETTLE_SIZE_END,
    end_held: Mapping[str, int] | None = None,
    of: str = "settle",
    **more: int,
) -> list[str]:
    """An edge that answered 50 settles before a size and `answered` in it, and
    compared 23 before it, 3 of them of the hundredth, and in it `held` of the
    hundredth and `others` of workspaces that it does not answer yet. Its lines
    go on from before the ten minutes before the size to after those after it.
    Of heartbeats, with `of`, those that it answered had their owner's accept."""
    def line(at: int, open_: int, held_back: Mapping[str, int], **ends: int) -> str:
        return _line(at, of=of, open_=open_, held_back=dict(held_back), **ends)

    did = {"settle": "answered", "edge_heartbeat": "answered.accepted"}[of]
    had = {"same": 3}
    got = {"same": 3 + held}
    before = {did: 50, "same": 23}
    after = {did: 50 + answered, "same": 23 + held + others, **more}
    return [
        line(START - 11 * MINUTE, 0, had, **before),
        line(START - MINUTE, 0, had, **before),
        line(START + MINUTE, first_open, had, **before),
        *(line(at, 0, got, **after) for at in range(START + 5 * MINUTE, end, 5 * MINUTE)),
        line(end + MINUTE, 0, end_held if end_held is not None else got, **after),
        line(end + 10 * MINUTE, 0, end_held if end_held is not None else got, **after),
    ]


@pytest.mark.parametrize("held", [0, 2])
@pytest.mark.parametrize(("late", "right"), [(0, True), (1, False)])
def test_a_settle_just_after_its_nodes_snapshot_ended_is_right_at_a_size(held: int, late: int, right: bool) -> None:
    """Of the hundredth as of the others, and one that came a minute later is of neither."""
    ended = START + 2 * HOUR
    lines = _settle_size(end_held={"same": 13, NO_SNAPSHOT: held}, **{NO_SNAPSHOT: 3})
    lines = [line.replace('held_back={"same":13}', f'held_back={{"same":13,"{NO_SNAPSHOT}":{held}}}') for line in lines]
    found = _read_settle_size([
        *lines, _snapshot_ended(ended), *(_without_snapshot(n, ended + n * 1000 + late * MINUTE * (n == 3)) for n in (1, 2, 3))])
    assert found["whole"] and found["counts"] is right, found
    assert found["wrong"] == ({} if right else {NO_SNAPSHOT: 1}) and found["held_back_ends"].get(NO_SNAPSHOT, 0) == held


GATE_END = START + 4 * HOUR


def _gate(of: str, more: Mapping[str, int] | None = None, end: int = GATE_END, near: int = 0) -> list[str]:
    """A process from an hour before a gate's window to an hour after it, with 1,000 the same in
    it and `more` in its middle. `near` are that many the same just outside either end."""
    more = more or {}
    def at(when: int, same: int) -> str:
        return _line(when, of=of, same=same, **(more if when > START + HOUR else {}))
    return [
        at(START - HOUR, 40), at(START - MINUTE, 50 + near),
        *(at(when, 50 + near if when == START + MINUTE else 1050 + near)
          for when in range(START + MINUTE, end + MINUTE, 5 * MINUTE)),
        *(at(when, 1050 + 2 * near) for when in range(end + 2 * MINUTE, end + HOUR, 5 * MINUTE)),
    ]


def _read_gate(
    lines: Sequence[str], of: str, tmp_path: Path, capsys: pytest.CaptureFixture[str], *words: str, end: int = GATE_END
) -> tuple[int, dict[str, Any]]:
    """What the command makes of a gate's window."""
    log, served, passes = tmp_path / "log", tmp_path / "served", tmp_path / "passes"
    log.write_text("".join(lines), encoding="utf-8")
    _write_served(served, _served_for(lines, of))
    if of in comparison_day.PASSES:
        passes.write_text("".join(
            _pass_line(process, one.began, at, last=int(at == one.ended), of=of)
            for process, one in _passes_for(lines, of).items() for at in one.at), encoding="utf-8")
        words = ("--passes", str(passes), *words)
    code = comparison_day.main([
        "--of", of, "--start", _iso(START), "--end", _iso(end), "--served", str(served), *words, str(log)])
    return code, json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("of", ["heartbeat", "settle", "edge_heartbeat"])
def test_a_gate_is_read_over_four_hours_or_more(
    of: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, found = _read_gate(_gate(of), of, tmp_path, capsys)
    assert code == 0 and found["counts"] and found["whole"] and found["least"] == 1000, found
    assert (found["start"], found["end"]) == (comparison_day._iso_ms(START), comparison_day._iso_ms(GATE_END))
    assert found["compared"] == 1000
    assert comparison_day.WINDOW_MS == GATE_END - START
    # What the lines outside it hold is not of it, however much that is.
    code, found = _read_gate(_gate(of, near=5000), of, tmp_path, capsys)
    assert code == 0 and found["compared"] == 1000, found
    # A longer one too, and none that is shorter.
    longer = START + 9 * HOUR
    code, found = _read_gate(_gate(of, end=longer), of, tmp_path, capsys, end=longer)
    assert code == 0 and (found["end"], found["compared"]) == (comparison_day._iso_ms(longer), 1000)
    served = _served_for(_gate(of), of)
    with pytest.raises(ValueError, match="four hours or more"):
        _judge(_gate(of), of, START, GATE_END - 1, served)
    with pytest.raises(SystemExit):
        _read_gate(_gate(of), of, tmp_path, capsys, end=GATE_END - 1)
    assert "four hours or more" in capsys.readouterr().err


def test_the_runbook_reads_step_11s_gate_over_the_window_that_the_tool_takes() -> None:
    text = " ".join(_settle_weight_section().split())
    [said] = re.findall(r"From step 11's gate on, a window .*? begin it again[.]", text)
    assert "four hours in a row or more at weight `100`" in said and "`--end` and no `--earlier`" in said


def test_a_gates_window_takes_no_share_of_an_earlier_day(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    served = _served_for(_gate("settle"), "settle")
    with pytest.raises(ValueError, match="for a day of 24 hours"):
        _judge(_gate("settle"), "settle", START, GATE_END, served, earlier=(2000,))
    with pytest.raises(SystemExit):
        _read_gate(_gate("settle"), "settle", tmp_path, capsys, "--earlier", "2000")
    assert "--earlier is for a day" in capsys.readouterr().err


@pytest.mark.parametrize(("word", "right"), [("differs", False), ("answered", False), ("asked.refused", False),
                                             ("failed.busy", False), ("passed.no_rules", False), ("passed.not_marked", True)])
def test_a_gates_window_is_held_to_what_a_day_is(
    word: str, right: bool, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    lines = _gate("settle", {word: 1})
    if word == "differs":
        lines.append(_diff("gwa-1", at=START + HOUR + 2 * MINUTE))
    if word == "failed.busy":
        lines.append(_apart(1, word, "gwa-1", of="settle"))
    code, found = _read_gate(lines, "settle", tmp_path, capsys)
    assert found["whole"] and found["counts"] is right and code == (0 if right else 1), found
    assert found["wrong"] == ({} if right else {word: 1})


@pytest.mark.parametrize(("after", "right"), [(1000, True), (61_000, False)])
def test_a_gates_window_has_the_settles_between_two_snapshots(
    after: int, right: bool, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ended = START + HOUR
    lines = [*_gate("settle", {NO_SNAPSHOT: 1}), _snapshot_ended(ended), _without_snapshot(1, ended + after)]
    code, found = _read_gate(lines, "settle", tmp_path, capsys)
    assert found["whole"] and found["counts"] is right and code == (0 if right else 1), found
    assert (found["wrong"], found["between_snapshots"]) == (({}, 1) if right else ({NO_SNAPSHOT: 1}, 0))


@pytest.mark.parametrize("of", ["heartbeat", "settle", "edge_heartbeat"])
@pytest.mark.parametrize(("after", "counts"), [(7, False), (12, True)])
def test_a_difference_that_only_later_totals_tell_of_is_of_a_gates_window(
    after: int, counts: bool, of: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The window's own closing line is clean, and the difference's line is lost. What it had
    more than ten minutes before the window counts for nothing."""
    lines = _gate(of)
    assert f"at_ms={GATE_END + 2 * MINUTE} " in "".join(lines) and f"at_ms={GATE_END + after * MINUTE} " in "".join(lines)
    said = sorted([GATE_END + 10 * MINUTE, *(int(line.split("at_ms=")[1].split()[0]) for line in lines)])
    lines = [_line(at, of=of, same=50 if at < START + 5 * MINUTE else 1050, differs=4 + (at >= GATE_END + after * MINUTE)) for at in said]
    code, found = _read_gate(lines, of, tmp_path, capsys)
    assert found["counts"] is counts and code == (0 if counts else 1), found
    assert found["wrong"] == ({} if counts else {"differs": 1}) and found["whole"] is counts
    # With its line there, nothing is lost, and it is one difference and not two.
    code, found = _read_gate([*lines, _diff("gwa-1", of, at=GATE_END + (after - 1) * MINUTE)], of, tmp_path, capsys)
    assert found["whole"] and found["counts"] is counts and found["wrong"] == ({} if counts else {"differs": 1})


@pytest.mark.parametrize("of", ["heartbeat", "settle", "edge_heartbeat"])
@pytest.mark.parametrize(("before", "counts"), [(1, False), (9, False), (11, True)])
def test_a_difference_that_only_earlier_totals_tell_of_is_of_a_gates_window(
    before: int, counts: bool, of: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Each totals line within the window has it, and its own line is lost."""
    said = [START - 12 * MINUTE, *range(START - 11 * MINUTE, GATE_END + 12 * MINUTE, MINUTE)]
    lines = [_line(at, of=of, same=50 if at < START + 5 * MINUTE else 1050, differs=int(at >= START - before * MINUTE)) for at in said]
    code, found = _read_gate(lines, of, tmp_path, capsys)
    assert found["counts"] is counts and code == (0 if counts else 1), found
    assert found["wrong"] == ({} if counts else {"differs": 1}) and found["whole"] is counts


@pytest.mark.parametrize("of", ["heartbeat", "settle", "edge_heartbeat"])
@pytest.mark.parametrize(("until", "differs", "counts"), [(12, 0, True), (12, 1, False), (10, 1, False), (10, 0, False)])
def test_a_gate_wants_a_processes_totals_from_past_the_ten_minutes_after_it(
    until: int, differs: int, counts: bool, of: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A difference of 9:45 after the end, its own line lost, is first in the totals of 10:30."""
    said = range(START - 12 * MINUTE + MINUTE // 2, GATE_END + until * MINUTE, MINUTE)
    lines = [_line(at, of=of, same=50 if at < START + 5 * MINUTE else 1050, differs=differs * (at > GATE_END + 10 * MINUTE)) for at in said]
    code, found = _read_gate(lines, of, tmp_path, capsys)
    assert found["counts"] is counts and code == (0 if counts else 1), found
    assert found["wrong"] == ({"differs": 1} if until == 12 and differs else {})
    assert found["ended_by_force"] == ({} if until == 12 else {"a1": GATE_END + 9 * MINUTE + MINUTE // 2})


def _gate_day(
    lines: Sequence[str], of: str, passes: Mapping[str, Any] | None = None, served: Mapping[str, Sequence[int]] | None = None
) -> dict[str, Any]:
    """A gate's window as `_read_gate` has it, with more `passes` than the lines have totals for."""
    said = {**_passes_for(lines, of), **(passes or {})} if of in comparison_day.PASSES else None
    return comparison_day.day(
        lines, of, START, GATE_END, _served_for(lines, of) if served is None else served, passes=said)[0]


@pytest.mark.parametrize("of", ["settle", "edge_heartbeat"])
def test_a_gate_names_a_process_that_never_wrote_its_totals(of: str) -> None:
    """The node's next process has totals for each of its requests, and the first could be lost behind it."""
    assert _gate_day(_gate(of), of)["counts"]
    began = START + HOUR
    found = _gate_day(_gate(of), of, {"b2": _passes(began, began, began + 5 * MINUTE)})
    assert not found["whole"] and not found["counts"]
    assert found["first_of_them"] == [f"process b2 has no totals within ten minutes of {began}"]


@pytest.mark.parametrize("of", ["heartbeat", "settle", "edge_heartbeat"])
def test_a_gate_does_not_go_by_totals_that_went_down_just_before_it(of: str) -> None:
    """The process had ended by the start, or said no more, and its differences near it are the window's."""
    for less, last in itertools.product((0, 1), (1, 0) if of == "heartbeat" else (1,)):
        lines = [*_gate(of), *(_line(START - at * MINUTE, "b2", last=last * (at == 1), of=of, same=5 - less * (at == 1)) for at in (3, 2, 1))]
        found = _gate_day(lines, of)
        assert found["whole"] is found["counts"] is not less, found
        assert any(f"process b2 counts less at {START - MINUTE} than" in fault for fault in found["first_of_them"]) is bool(less)


@pytest.mark.parametrize("of", ["settle", "edge_heartbeat"])
@pytest.mark.parametrize(("after", "counts"), [(0, False), (10 * MINUTE - 1, False), (10 * MINUTE, True)])
def test_a_process_that_began_well_after_the_window_has_no_part_in_it(of: str, after: int, counts: bool) -> None:
    """Its first totals come a minute after its start, and are within the read's twelve."""
    began = GATE_END + after
    lines = [*_gate(of), _line(began + MINUTE, "b2", of=of, same=9, differs=1)]
    found = _gate_day(lines, of, {"b2": _passes(began, began, began + 2 * MINUTE)})
    assert found["counts"] is counts and found["wrong"] == ({} if counts else {"differs": 1}), found


@pytest.mark.parametrize("of", ["settle", "edge_heartbeat"])
@pytest.mark.parametrize(("after", "counts"), [(0, False), (10 * MINUTE - 1, False), (10 * MINUTE, True)])
def test_a_gate_does_not_go_by_totals_that_went_down_just_after_it(of: str, after: int, counts: bool) -> None:
    """A difference of the ten minutes after the window could be hidden by them."""
    began = GATE_END + after
    lines = [*_gate(of), *(_line(began + at * MINUTE, "b2", of=of, same=10 - at) for at in (1, 2))]
    found = _gate_day(lines, of, {"b2": _passes(began, began, began + 3 * MINUTE)})
    assert found["counts"] is counts, found
    assert found["first_of_them"] == ([] if counts else [f"process b2 counts less at {began + 2 * MINUTE} than at {began + MINUTE}"])


@pytest.mark.parametrize(("after", "counts"), [(-1, False), (10 * MINUTE - 1, False), (10 * MINUTE + 1, True)])
def test_a_difference_within_ten_minutes_after_a_gates_window_is_of_it(
    after: int, counts: bool, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Its totals come later still: the line alone says so."""
    lines = [*_gate("settle"), _diff("gwa-1", at=GATE_END + after)]
    code, found = _read_gate(lines, "settle", tmp_path, capsys)
    assert found["counts"] is counts and code == (0 if counts else 1), found


@pytest.mark.parametrize("of", ["settle", "edge_heartbeat"])
@pytest.mark.parametrize(("began", "until", "last", "stopped"), [
    # Its difference of 9:45, whose own line is lost, is first in its totals of 10:30.
    (8 * MINUTE + MINUTE // 2, 9 * MINUTE + MINUTE // 2, 0, 9 * MINUTE + MINUTE // 2),
    (8 * MINUTE + MINUTE // 2, 10 * MINUTE + MINUTE // 2, 0, None),
    (8 * MINUTE + MINUTE // 2, 9 * MINUTE + MINUTE // 2, 1, None),
    (0, 10 * MINUTE - 1, 0, 10 * MINUTE - 1),
    (0, 10 * MINUTE, 0, None),
    # It ended before its first totals.
    (0, None, 0, 0), (10 * MINUTE - 1, None, 0, 10 * MINUTE - 1), (10 * MINUTE, None, 0, None),
])
def test_a_process_that_began_just_after_the_window_has_totals_past_the_ten_minutes_too(
    of: str, began: int, until: int | None, last: int, stopped: int | None
) -> None:
    lines = [*_gate(of), *([] if until is None else [_line(GATE_END + until, "b2", last=last, of=of, same=9)])]
    passes = {**_passes_for(_gate(of), of), "b2": _passes(GATE_END + began, GATE_END + began, GATE_END + 12 * MINUTE)}
    for explained in ((), ("b2",)):
        found, _ = comparison_day.day(
            lines, of, START, GATE_END, _served_for(_gate(of), of), explained=explained, passes=passes)
        assert found["counts"] is (stopped is None or bool(explained)), found
        assert found["ended_by_force"] == ({} if stopped is None else {"b2": GATE_END + stopped})


def _passes(began: int, first: int, until: int, ended: int | None = None) -> Any:
    """A process's lines of its passes, one each minute, and its last."""
    return comparison_day.Passes(began, list(range(first, until, MINUTE)) + ([] if ended is None else [ended]), ended)


A1_PASSES = _passes(START - HOUR, START - 10 * MINUTE, SETTLE_SIZE_END)


def _read_settle_size(
    lines: Sequence[str], explained: Sequence[str] = (), passes: Mapping[str, Any] | None = None, of: str = "settle"
) -> dict[str, Any]:
    served = _served_for(lines, of)
    found, _ = comparison_day.day(
        lines, of, START, SETTLE_SIZE_END, served, explained, size=True,
        passes=_passes_for(lines, of) if passes is None else passes)
    return dict(found)


@pytest.mark.parametrize("of", ["settle", "edge_heartbeat"])
def test_a_size_of_step_11_or_14_counts_what_the_edge_answered_and_what_it_held_back(of: str) -> None:
    found = _read_settle_size(_settle_size(of=of), of=of)
    assert found["whole"] and found["counts"] and found["wrong"] == {}, found
    assert (found["served"], found["held_back_compared"]) == (1000, 10)


@pytest.mark.parametrize("of", ["settle", "edge_heartbeat"])
@pytest.mark.parametrize(("answered", "held", "first_open"), [(999, 10, 0), (1000, 9, 0), (1000, 10, 1)])
def test_a_size_of_step_11_or_14_needs_a_thousand_answers_and_ten_compared(
    of: str, answered: int, held: int, first_open: int
) -> None:
    """One that was open at the first line within the size may have come before it."""
    found = _read_settle_size(_settle_size(answered, held, first_open=first_open, of=of), of=of)
    assert found["whole"] and found["wrong"] == {} and not found["counts"], found
    assert (found["served"], found["held_back_compared"]) == (answered - first_open, held - first_open)


@pytest.mark.parametrize(
    ("word", "right"),
    [
        ("asked.refused", True), ("asked.unclear", True), ("passed.not_marked", True),
        ("failed.busy", False), ("passed.no_rules", False), ("differs", False),
    ],
)
def test_only_an_answer_and_a_question_are_right_at_a_size_and_wrong_on_a_day(word: str, right: bool) -> None:
    lines = _settle_size(**{word: 1})
    if word == "differs":
        lines.append(_diff("gwa-1", at=START + 3 * MINUTE))
    if word == "failed.busy":
        lines.append(_apart(1, word, "gwa-1", of="settle"))
    found = _read_settle_size(lines)
    assert found["whole"] and found["counts"] is right, found
    assert found["wrong"] == ({} if right else {word: 1})
    # On step 10's day the edge answers nothing, so there both are wrong.
    day = _day(_served("a1", "settle", **{word: 1}), "settle")
    assert (word in day["wrong"]) is (not right or word.startswith("asked."))
    assert _day(_served("a1", "settle", answered=1), "settle")["wrong"] == {"answered": 1}


@pytest.mark.parametrize(
    ("word", "right"),
    [
        ("answered.accepted", True), ("answered.replay", True), ("answered.owner_stale_seq", True),
        ("answered.usage_exceeds_cap", True), ("answered.heartbeats_disabled", True), ("unwritten", True),
        ("same.would_pass", True), ("asked.retry", True), ("asked.decided", True),
        ("asked.deadline_passed", True), ("asked.unknown", True), ("passed.cached_refusal", True),
        ("passed.not_marked", True), ("passed.no_snapshot", True), ("retry", True),
        ("asked.accepted", False), ("asked.stale", False), ("asked.rejected", False), ("asked.invalid", False),
        ("differs", False), ("passed.no_rules", False), ("gap.body", False), ("failed.busy", False),
        ("failed.panic", False),
    ],
)
def test_what_is_right_of_a_heartbeat_at_a_size(word: str, right: bool) -> None:
    """The edge writes a line of a difference with each answer of an owner that is not as the rules have it,
    just as it does for differs: without that line the read is not whole, and with it the word is wrong."""
    base_lines = _settle_size(of="edge_heartbeat", **({} if word == "answered.accepted" else {word: 1}))
    lines = list(base_lines)
    if word in ("differs", "asked.accepted", "asked.stale", "asked.rejected", "asked.invalid"):
        # Missing the detail line fails both whole and counts.
        without_line = _read_settle_size(base_lines, of="edge_heartbeat")
        assert not without_line["whole"] and not without_line["counts"], without_line
        assert without_line["wrong"] == {word: 1}
        lines.append(_diff("gwa-1", "edge_heartbeat", at=START + 3 * MINUTE, owner=_owner_of(word)))
    found = _read_settle_size(lines, of="edge_heartbeat")
    assert found["whole"] and found["counts"] is right, found
    assert found["wrong"] == ({} if right else {word: 1})


@pytest.mark.parametrize("word", ("differs", "asked.accepted", "asked.stale", "asked.rejected", "asked.invalid"))
@pytest.mark.parametrize(("said", "whole"), [
    (START - 3_000, False), (START + 10 * MINUTE, True), (SETTLE_SIZE_END + 3_000, False),
])
def test_what_the_totals_have_within_a_size_has_its_line_within_it(word: str, said: int, whole: bool) -> None:
    """One counted between two lines of the size's own totals was written of
    within it: a line of seconds before the start or after the end is another's."""
    lines = _settle_size(of="edge_heartbeat", **{word: 1})
    found = _read_settle_size([*lines, _diff("gwa-1", "edge_heartbeat", at=said, owner=_owner_of(word))], of="edge_heartbeat")
    assert found["whole"] is whole, found
    assert found["wrong"] == {word: 1} and not found["counts"], found
    assert whole or any("lines were timestamped within the day" in f for f in found["first_of_them"]), found


@pytest.mark.parametrize("word", ("differs", "asked.accepted", "asked.stale", "asked.rejected", "asked.invalid"))
@pytest.mark.parametrize("where", ["before_start", "after_end"])
def test_owner_disagreement_near_either_size_boundary_without_detail_line_fails(word: str, where: str) -> None:
    """Every word in DIFF_WORDS['edge_heartbeat'] (differs and the four owner disagreements) is checked
    ten minutes on each side of [S, E): one five minutes before S or five minutes after E fails the size
    even when its detail line is lost, while one more than ten minutes before S does not."""
    def size_with_boundary(at_boundary: int) -> list[str]:
        def mk(at: int, held: int, ans: int, same: int, extra: int) -> str:
            totals: dict[str, int] = {"answered.accepted": ans, "same": same}
            if extra:
                totals[word] = extra
            return _line(at, of="edge_heartbeat", held_back={"same": held}, **totals)

        pts = [
            (START - 11 * MINUTE, 3, 50, 23),
            (START - 5 * MINUTE, 3, 50, 23),
            (START - MINUTE, 3, 50, 23),
            (START + MINUTE, 3, 50, 23),
            *(
                (at, 13, 1050, 233)
                for at in range(START + 5 * MINUTE, SETTLE_SIZE_END + 11 * MINUTE, 5 * MINUTE)
            ),
            (SETTLE_SIZE_END + 11 * MINUTE, 13, 1050, 233),
        ]
        return [mk(at, held, ans, same, int(at >= at_boundary)) for at, held, ans, same in pts]

    boundary = START - 5 * MINUTE if where == "before_start" else SETTLE_SIZE_END + 5 * MINUTE
    lines = size_with_boundary(boundary)
    # Without the detail line: fails whole, wrong names the disagreement word, and size does not count.
    found = _read_settle_size(lines, of="edge_heartbeat")
    assert not found["whole"] and not found["counts"], (word, where, found)
    assert found["wrong"] == {word: 1}, (word, where, found)
    assert any("across the day boundary" in f for f in found["first_of_them"]), found["first_of_them"]

    # With the detail line at the boundary: whole=True, still fails counts with wrong={word: 1}.
    with_line = _read_settle_size([*lines, _diff("gwa-1", "edge_heartbeat", at=boundary, owner=_owner_of(word))], of="edge_heartbeat")
    assert with_line["whole"] and not with_line["counts"], (word, where, with_line)
    assert with_line["wrong"] == {word: 1}, (word, where, with_line)

    # Control: an increment already present before START - 10m belongs to an earlier window.
    earlier_lines = size_with_boundary(START - 11 * MINUTE)
    earlier = _read_settle_size(earlier_lines, of="edge_heartbeat")
    assert earlier["whole"] and earlier["counts"] and earlier["wrong"] == {}, (word, earlier)


@pytest.mark.parametrize("word", ("differs", "asked.accepted", "asked.stale", "asked.rejected", "asked.invalid"))
@pytest.mark.parametrize(("first_with_it", "is_of_it"), [
    (START - 10 * MINUTE - 1, False), (START - 10 * MINUTE, True),
    (SETTLE_SIZE_END + 10 * MINUTE, True), (SETTLE_SIZE_END + 10 * MINUTE + 1, False),
])
def test_ten_minutes_on_either_side_are_of_a_size_to_the_moment(word: str, first_with_it: int, is_of_it: bool) -> None:
    """The totals that first have the word were written then, and one says
    nothing of it at each other moment that counts: only what was there more
    than ten minutes before, or came more than ten minutes after, is another's."""
    moments = {START + at for at in (-11 * MINUTE, -10 * MINUTE - 1, -10 * MINUTE, -MINUTE, MINUTE)}
    moments |= set(range(START + 5 * MINUTE, SETTLE_SIZE_END, 5 * MINUTE))
    moments |= {SETTLE_SIZE_END + at for at in (MINUTE, 10 * MINUTE, 10 * MINUTE + 1, 11 * MINUTE)}
    lines = [
        _line(at, of="edge_heartbeat", held_back={"same": 13 if at > START + MINUTE else 3},
              **{"answered.accepted": 1050 if at > START + MINUTE else 50, "same": 233 if at > START + MINUTE else 23},
              **({word: 1} if at >= first_with_it else {}))
        for at in sorted(moments)
    ]
    found = _read_settle_size(lines, of="edge_heartbeat")
    assert found["wrong"] == ({word: 1} if is_of_it else {}), found
    assert found["whole"] is found["counts"] is not is_of_it, found


@pytest.mark.parametrize("word", ["asked.accepted", "asked.retry"])
@pytest.mark.parametrize("owner", [None, "accepted", "stale", "rejected", "invalid"])
def test_an_owners_answer_that_is_not_as_the_rules_have_it_is_wrong_by_its_line_too(word: str, owner: str | None) -> None:
    """Here its count is lost, as with a process that was ended by force."""
    lines = _settle_size(of="edge_heartbeat")
    line = _diff("gwa-1", "edge_heartbeat", at=START + 3 * MINUTE, owner=owner)
    found = _read_settle_size([*lines, line], of="edge_heartbeat")
    assert found["whole"] and found["wrong"] == {"differs": 1} and not found["counts"], found
    lines = _settle_size(of="edge_heartbeat", **{word: 1})
    found = _read_settle_size([*lines, line], of="edge_heartbeat")
    assert found["whole"] and not found["counts"], found
    assert found["wrong"] == ({word: 1} if word == "asked.accepted" else {"differs": 1}), found
    # A second diff line whose count was lost still appears alongside asked.accepted.
    two = _read_settle_size(
        [*lines, line, _diff("gwa-2", "edge_heartbeat", at=START + 4 * MINUTE, owner=owner)],
        of="edge_heartbeat",
    )
    assert two["wrong"] == ({word: 1, "differs": 1} if word == "asked.accepted" else {"differs": 2}), two


@pytest.mark.parametrize("counted", [
    {"asked.accepted": 2},
    {"asked.accepted": 2, "asked.stale": 1},
    {"asked.accepted": 1, "asked.stale": 1, "asked.rejected": 1, "asked.invalid": 1},
    {"differs": 2, "asked.invalid": 3},
])
@pytest.mark.parametrize("lost", [0, 1])
def test_each_answer_that_is_not_as_the_rules_have_it_is_one_disagreement(counted: dict[str, int], lost: int) -> None:
    """However many there are of a kind or of kinds, a line of one whose count is
    there is no other, and one whose count was lost is one more."""
    names = [word for word, n in counted.items() for _ in range(n)] + ["asked.retry"] * lost
    told = [
        _diff(f"gwa-{n}", "edge_heartbeat", at=START + 3 * MINUTE + n, owner=_owner_of(word) if word != "asked.retry" else "stale")
        for n, word in enumerate(names)
    ]
    found = _read_settle_size([*_settle_size(of="edge_heartbeat", **counted), *told], of="edge_heartbeat")
    wrong = dict(counted)
    if lost:
        wrong["differs"] = wrong.get("differs", 0) + lost
    assert found["whole"] and not found["counts"] and found["wrong"] == wrong, found


@pytest.mark.parametrize("words", [("asked.stale", "asked.stale"), ("asked.stale", "asked.invalid"), ("differs", "asked.accepted")])
def test_each_of_two_processes_of_a_node_has_its_own_disagreements(words: tuple[str, str]) -> None:
    """One began when the other had ended, and each counts from nothing: what the
    second says is added to what the first did, under the word of each."""
    turn = START + 2 * HOUR
    ends = {word: dict.fromkeys([word], 1) for word in words}
    lines = _settle_size(end=turn - 10 * MINUTE, of="edge_heartbeat", **ends[words[0]])[:-2]
    last = json.loads(lines[-1].split("totals=")[1].split(" held_back=")[0])
    last.pop("arrived")
    lines += [
        _line(turn - 5 * MINUTE, last=1, of="edge_heartbeat", held_back={"same": 13}, **last),
        _line(turn, "b2", of="edge_heartbeat", instance="inst-a1", held_back={}),
        *(_line(at, "b2", of="edge_heartbeat", instance="inst-a1", held_back={}, **ends[words[1]])
          for at in range(turn + 5 * MINUTE, SETTLE_SIZE_END + 11 * MINUTE, 5 * MINUTE)),
    ]
    told = [_diff(f"gwa-{n}", "edge_heartbeat", at=turn + (2 * n - 1) * 3 * MINUTE - 6 * MINUTE * (n == 0), owner=_owner_of(word))
            for n, word in enumerate(words)]
    found = _read_settle_size([*lines, *told], of="edge_heartbeat")
    assert found["whole"] and not found["counts"], found
    assert found["wrong"] == {word: words.count(word) for word in words}, found
    # Nor does the line of one stand for the other's: a lost one is missed, whichever it is.
    for there in told:
        found = _read_settle_size([*lines, there], of="edge_heartbeat")
        assert not found["whole"] and not found["counts"], found
        assert any("totals report 2 differs" in fault and "only 1 " in fault for fault in found["first_of_them"]), found


@pytest.mark.parametrize(("first", "second"), [("a1", "b2"), ("c3", "b2")])
def test_two_processes_of_a_node_disagreed_at_the_two_edges_of_a_size(first: str, second: str) -> None:
    """The first just before the size began and the second just after it ended, so
    neither counts one more within it. Whichever's name comes first, both are of the
    size, the lines of both are where they should be, and a lost one is missed."""
    turn, late, word = START + 2 * HOUR, SETTLE_SIZE_END + 5 * MINUTE, "asked.stale"

    def line(at: int, process: str, held: int, last: int = 0, **ends: int) -> str:
        return _line(at, process, last, "edge_heartbeat", instance="inst-a1", held_back={"same": held} if held else {},
                     **{name: n for name, n in ends.items() if n})

    had, did = {"answered.accepted": 50, "same": 23}, {"answered.accepted": 1050, "same": 233, word: 1}
    lines = [
        line(START - 11 * MINUTE, first, 3, **had),
        *(line(START + n * MINUTE, first, 3, **had, **{word: 1}) for n in (-5, -1, 1)),
        *(line(at, first, 13, **did) for at in range(START + 5 * MINUTE, turn - 5 * MINUTE, 5 * MINUTE)),
        line(turn - 5 * MINUTE, first, 13, 1, **did),
        *(line(at, second, 0, **{word: int(at >= late)}) for at in range(turn, SETTLE_SIZE_END + 11 * MINUTE, 5 * MINUTE)),
    ]
    told = [_diff(f"gwa-{n}", "edge_heartbeat", at=at, owner=_owner_of(word))
            for n, at in enumerate((START - 10 * MINUTE - 30_000, late - MINUTE))]
    found = _read_settle_size([*lines, *told], of="edge_heartbeat")
    assert found["whole"] and not found["counts"] and found["wrong"] == {word: 2}, found
    for there in told:
        found = _read_settle_size([*lines, there], of="edge_heartbeat")
        assert not found["whole"] and not found["counts"] and found["wrong"] == {word: 2}, found
        assert [fault for fault in found["first_of_them"] if "differs" in fault] == [
            "instance inst-a1 totals report 2 differs across the day boundary "
            "but only 1 fastpath.heartbeat_differs lines were logged in that span"], found


@pytest.mark.parametrize("word", ["answered.usage_exceeds_cap", "answered.heartbeats_disabled", "asked.retry", "unwritten"])
def test_a_size_of_step_14_counts_the_owners_verdicts_and_not_what_the_edge_refused_by_itself(word: str) -> None:
    """A thousand refusals would tell nothing of how it asks a lease's owner."""
    found = _read_settle_size(_settle_size(0, of="edge_heartbeat", **{word: 1000}), of="edge_heartbeat")
    assert found["whole"] and found["wrong"] == {} and found["served"] == 0 and not found["counts"], found


@pytest.mark.parametrize("word", [
    "answered.replay", "answered.owner_stale_seq", "answered.owner_endpoint_mismatch",
    "answered.owner_usage_regression",
])
def test_an_owners_verdict_that_the_edge_gave_is_an_answer_of_a_size(word: str) -> None:
    found = _read_settle_size(_settle_size(999, of="edge_heartbeat", **{word: 1}), of="edge_heartbeat")
    assert found["whole"] and found["counts"] and found["served"] == 1000 and found["wrong"] == {}, found


@pytest.mark.parametrize(
    ("end_held", "said"),
    [
        ({"same": 234}, "impossible held_back"),
        ({"same": 14}, "exceeds totals increment"),
        ({"same": 12}, "counts less held_back"),
        ({}, "counts less held_back"),
    ],
)
@pytest.mark.parametrize("of", ["settle", "edge_heartbeat"])
def test_a_held_back_that_cannot_be_leaves_its_size_unread(of: str, end_held: dict[str, int], said: str) -> None:
    """The hundredth is a part of the totals and only grows."""
    found = _read_settle_size(_settle_size(end_held=end_held, of=of), of=of)
    assert not found["whole"] and not found["counts"]
    assert any(said in fault for fault in found["first_of_them"]), found["first_of_them"]


@pytest.mark.parametrize("of", ["settle", "edge_heartbeat"])
def test_a_hundredth_that_no_comparison_was_made_of_counts_for_nothing(of: str) -> None:
    """Ten more of it with no more compared, all told, are not ten compared."""
    lines = _settle_size(others=-10, of=of)
    found = _read_settle_size(lines, of=of)
    assert not found["whole"] and not found["counts"]
    assert any("exceeds totals increment" in fault for fault in found["first_of_them"])


@pytest.mark.parametrize("of", ["settle", "edge_heartbeat"])
def test_a_line_of_a_size_without_its_held_back_is_no_line_with_none(of: str) -> None:
    """The edge writes the member on every line, empty or not. Taken for none, a
    line cut off before it would make what was held back before the size new."""
    lines = _settle_size(held=0, others=10, of=of)
    whole = _read_settle_size(lines, of=of)
    assert whole["whole"] and whole["held_back_compared"] == 0
    lines[1] = lines[1].split(" held_back=")[0] + "\n"
    found = _read_settle_size(lines, of=of)
    assert not found["whole"] and not found["counts"]
    assert any("has no held_back" in fault for fault in found["first_of_them"])


@pytest.mark.parametrize(
    ("at", "last", "missed"),
    [(START - MINUTE // 2, 0, True), (START - 10 * MINUTE, 0, True), (START - 10 * MINUTE - 1, 0, False),
     (START - MINUTE // 2, 1, False)],
)
def test_a_process_that_stopped_unsaid_by_a_sizes_start_is_to_explain(at: int, last: int, missed: bool) -> None:
    """What it answered after its last line is in no line, and the balancer's
    sample may have none of it: here its node has no request in served.txt."""
    lines = [*_settle_size(), _line(at, "b2", last=last, of="settle", held_back={}, answered=5)]
    found = _read_settle_size(lines)
    assert found["whole"] is not missed and found["counts"] is not missed, found
    if missed:
        assert list(found["ended_by_force"]) == ["b2"]
        assert _read_settle_size(lines, explained=("b2",))["counts"]
    # At a gate too, whose totals are the edge's own; Python's heartbeats have no passes to ask.
    for of in ("settle", "edge_heartbeat", "heartbeat"):
        lines = [*_gate(of), _line(at, "b2", last=last, of=of, same=5)]
        found = _gate_day(lines, of, served={"inst-a1": [START]})
        assert found["whole"] is not (missed and of != "heartbeat"), (of, found)


@pytest.mark.parametrize(("of", "word"), [
    *(("settle", word) for word in (
        "differs@2026-12-23T05", "same@2026-12-23T05", "Same", "asked.", "asked", "failed", "heartbeat_marked",
        "differs.record", "same.record", "answered.late", "decided", "passed.no_rule", "gap.not_marked")),
    *(("edge_heartbeat", word) for word in (
        "differs@2026-12-23T05", "same@2026-12-23T05", "Same", "asked.", "asked", "asked.typo", "asked.admitted",
        "asked.won", "asked.busy", "asked.failed", "failed", "heartbeat_marked",
        "answered.", "answered.owner_", "answered.owner_other", "same.record", "decided", "failed.no_snapshot",
        "passed.no_rule", "gap.not_marked")),
])
def test_a_word_that_the_edge_never_writes_leaves_a_size_unread(of: str, word: str) -> None:
    """The words of Python's heartbeats have an hour: one here would be compared and never wrong."""
    lines = _settle_size(end_held={"same": 13, word: 10}, of=of, **{word: 10})
    found = _read_settle_size(lines, of=of)
    assert not found["whole"] and not found["counts"]
    assert any(f"invalid {of} word {word!r} in totals" in fault for fault in found["first_of_them"])


@pytest.mark.parametrize(("of", "word"), [
    *(("settle", word) for word in (
        "answered", "asked.refused", "arrived", "passed.ticket_expired", "gap.body", "passed.no_rules", "failed.busy")),
    *(("edge_heartbeat", word) for word in (
        "answered.accepted", "answered.replay", "asked.retry", "arrived", "unwritten", "gap.body", "passed.body",
        "passed.not_marked", "passed.row_unread", "passed.cached_refusal", "failed.busy")),
])
def test_one_that_the_edge_held_back_it_had_read_and_neither_asked_about_nor_answered(of: str, word: str) -> None:
    more = {} if word in ("answered", "answered.accepted", "arrived") else {word: 1}
    lines = _settle_size(end_held={"same": 13, word: 1}, of=of, **more)
    found = _read_settle_size(lines, of=of)
    assert not found["whole"] and not found["counts"]
    assert any(f"invalid {of} word {word!r} in held_back" in fault for fault in found["first_of_them"])


def test_a_size_reads_every_end_that_the_edge_writes_of_a_settle_and_no_other() -> None:
    """By the Go code: what ends a settle, and the reasons of each."""
    internal = Path(__file__).resolve().parents[1] / "fastpath" / "internal"
    edge = "".join((internal / "edge" / name).read_text(encoding="utf-8") for name in ("settle.go", "settle_compare.go"))

    def body(name: str) -> str:
        return edge.split(f"\nfunc (s *settles) {name}(", 1)[1].split("\n}\n", 1)[0]

    said = dict(re.findall(
        r'^\t(Reason\w+)\s+Reason = "(\w+)"', (internal / "asyncsettle" / "reason.go").read_text(encoding="utf-8"), re.M))
    why = {
        name: {said[reason] for reason in re.findall(
            r"return (?:nil, |openRow\{\}, )?(Reason\w+)$",
            (internal / "asyncsettle" / name).read_text(encoding="utf-8"), re.M) if reason in said}
        for name in ("price.go", "record.go")
    }
    assert why["price.go"] | why["record.go"] == set(said.values()) and "ticket_expired" in why["price.go"]
    prepare = body("prepare")
    passed = set(re.findall(r'return nil, "(\w+)", ""', prepare))
    failed = set(re.findall(r'return nil, "", "(\w+)"', prepare))
    assert passed and failed
    assert why["price.go"] == comparison_day.SETTLE_READ_REASONS
    assert why["record.go"] | passed == comparison_day.SETTLE_COMPOSE_REASONS

    ended = re.findall(r'\.finish\((?:"-"|[\w.]+), "([a-z_.]+)"( ?\+)?', edge)
    ended += re.findall(r'return (?:nil|ask\.Won), "([a-z_.]+)"( ?\+)?', body("answer"))
    heads = {word for word, more in ended if more}
    assert heads == {"passed.", "gap.", "failed.", "asked."}
    reasons = comparison_day.SETTLE_READ_REASONS | comparison_day.SETTLE_COMPOSE_REASONS
    words = {word for word, more in ended if not more} | {"arrived"}
    words |= {f"failed.{one}" for one in failed} | {f"{end}.{one}" for end in ("passed", "gap") for one in reasons}
    # compare ends one that is not marked before it looks for Python's answer.
    assert comparison_day.SETTLE_WORDS == words - {"gap.not_marked"}
    # What ends a settle with no id ("-"), or an answer, is of none held back.
    unread = {word for word, _ in re.findall(r'\.finish\("-", "([a-z_.]+)"()', edge)} - {"unanswered", "failed.panic"}
    of_read = {f"{end}.{one}" for end in ("passed", "gap") for one in comparison_day.SETTLE_READ_REASONS}
    assert comparison_day.SETTLE_HELD_BACK_WORDS == comparison_day.SETTLE_WORDS - unread - of_read - {"arrived", "answered"}


def test_a_size_reads_every_end_that_the_edge_writes_of_a_heartbeat_and_no_other() -> None:
    """Held to the shared file of its words, to which the edge's own test holds
    what it writes, a status that a front door may come to give too
    (TestEdgeHeartbeatVocabularyAndHeldBack in fastpath/internal/edge/heartbeat_test.go)."""
    root = Path(__file__).resolve().parents[1]
    shared = json.loads((root / "fastpath" / "testdata" / "edge_heartbeat_words_v1.json").read_text(encoding="utf-8"))
    assert comparison_day.EDGE_HEARTBEAT_WORDS == set(shared["totals"])
    # An end that the edge has no word for: refused, as any other that is not in the list.
    assert shared["unlisted"] and shared["unlisted"] not in comparison_day.EDGE_HEARTBEAT_WORDS
    assert comparison_day.EDGE_HEARTBEAT_ASKED == set(shared["asked"])
    assert comparison_day.EDGE_HEARTBEAT_HELD_BACK_WORDS == set(shared["held_back"])
    assert comparison_day.EDGE_HEARTBEAT_NOT_THE_RULES == set(shared["not_the_rules"])
    assert set(comparison_day.SERVED["edge_heartbeat"]) == set(shared["served"])
    assert comparison_day.DIFF_WORDS["edge_heartbeat"] == {"differs"} | set(shared["not_the_rules"])
    assert comparison_day.EDGE_WORDS["edge_heartbeat"] == (
        comparison_day.EDGE_HEARTBEAT_WORDS,
        None,
        comparison_day.EDGE_HEARTBEAT_HELD_BACK_WORDS,
    )


def test_heartbeat_size_no_least_checks_completeness_and_errors_with_quiet_routers(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """--of heartbeat --size --no-least drops only the served and held-back minimums,
    still requiring every process to report whole with zero failed and zero differs,
    including when most routers saw no heartbeat in the window."""
    end = START + 4 * HOUR

    def quiet_router(process: str, *, begin: int = START - 15 * MINUTE, until: int = end + 15 * MINUTE,
                     last: int = 0, gap_start: int | None = None,
                     base: dict[str, int] | None = None, extra: dict[str, int] | None = None, unfinished: int = 0) -> list[str]:
        inst = f"inst-{process}"
        out: list[str] = []
        times = list(range(begin, until + 1, 5 * MINUTE))
        for at in times:
            if gap_start is not None and gap_start <= at < gap_start + 15 * MINUTE:
                continue
            totals = dict(base) if base else {}
            if extra and at >= START + 10 * MINUTE:
                for k, v in extra.items():
                    totals[k] = totals.get(k, 0) + v
            if totals or unfinished:
                totals["arrived"] = sum(v for k, v in totals.items() if k != "arrived") + unfinished
            is_last = 1 if (last and at == times[-1]) else 0
            out.append(
                f"{inst} {_iso(at)} INFO trusted_router.services.shape_counts "
                f"metric=heartbeat_rules process={process} last={is_last} at_ms={at} "
                f"totals={json.dumps(totals, separators=(',', ':'))}\n"
            )
        return out

    # Four quiet routers with zero heartbeats in [S, E) (absent from served.txt):
    # one empty all window, one with unchanged pre-window totals, one scaling down
    # cleanly mid-window (last=1), and one starting mid-window, plus one router with 2 heartbeats.
    busy = [
        _line(START - 15 * MINUTE, "a1", of="heartbeat", heartbeat_marked=5),
        _line(START - MINUTE, "a1", of="heartbeat", heartbeat_marked=5),
        _line(START + MINUTE, "a1", of="heartbeat", heartbeat_marked=5),
        *(
            _line(at, "a1", of="heartbeat", heartbeat_marked=7)
            for at in range(START + 5 * MINUTE, end + 16 * MINUTE, 5 * MINUTE)
        ),
    ]
    quiet = [
        *quiet_router("b2"),
        *quiet_router("c3", base={"heartbeat_marked": 4}),
        *quiet_router("d4", until=START + HOUR, last=1),
        *quiet_router("e5", begin=START + HOUR),
    ]
    served = {"inst-a1": [START + 5 * MINUTE]}
    all_lines = [*busy, *quiet]

    # Without --no-least, fails on traffic minimums.
    with_least, _ = _judge(all_lines, "heartbeat", START, end, served, size=True)
    assert with_least["whole"] and with_least["wrong"] == {} and not with_least["counts"]
    assert (with_least["served"], with_least["served_least"]) == (2, 1000)

    # With --no-least, passes with 2 served and 0 held_back_compared, and via CLI.
    found, _ = _judge(all_lines, "heartbeat", START, end, served, size=True, no_least=True)
    assert found["whole"] and found["counts"] and found["no_least"] is True
    assert (found["served"], found["served_least"]) == (2, 0)
    assert (found["held_back_compared"], found["held_back_least"]) == (0, 0)

    log_path = tmp_path / "hb_rules_size.txt"
    served_path = _write_served(tmp_path / "hb_served_size.txt", served)
    log_path.write_text("".join(all_lines), encoding="utf-8")
    assert comparison_day.main([
        "--of", "heartbeat", "--size", "--no-least",
        "--start", _iso(START), "--end", _iso(end),
        "--served", str(served_path), str(log_path),
    ]) == 0
    cli_found = json.loads(capsys.readouterr().out)
    assert cli_found["counts"] and cli_found["no_least"] is True and cli_found["served_least"] == 0

    # Zero heartbeat_marked and zero held-back (e.g. only not_leased reached Python) also passes.
    only_not_leased = [
        _line(START - 15 * MINUTE, "a1", of="heartbeat", not_leased=0),
        _line(START - MINUTE, "a1", of="heartbeat", not_leased=0),
        *(
            _line(at, "a1", of="heartbeat", not_leased=1)
            for at in range(START + 5 * MINUTE, end + 16 * MINUTE, 5 * MINUTE)
        ),
        *quiet,
    ]
    zero_served, _ = _judge(only_not_leased, "heartbeat", START, end, served, size=True, no_least=True)
    assert zero_served["whole"] and zero_served["counts"] and zero_served["served"] == 0

    # One failed on a quiet router (not in served.txt) fails.
    with_failed = [*busy, *quiet_router("b2", extra={"failed": 1})]
    f_failed, _ = _judge(with_failed, "heartbeat", START, end, served, size=True, no_least=True)
    assert f_failed["whole"] and not f_failed["counts"] and f_failed["wrong"] == {"failed": 1}

    # One differs on a quiet router fails even when its diff line is present.
    with_diff = [
        *busy,
        *quiet_router("b2", extra={"differs": 1}),
        _diff("gwa-1", "heartbeat", instance="inst-b2", at=START + 10 * MINUTE),
    ]
    f_diff, _ = _judge(with_diff, "heartbeat", START, end, served, size=True, no_least=True)
    assert f_diff["whole"] and not f_diff["counts"] and f_diff["wrong"] == {"differs": 1}

    # One that no rule judged is no fault, but the line that says whose it was is
    # to be there, with its number.
    unjudged = [*busy, *quiet_router("b2", extra={"no_verdict": 2}), _apart(1, "no_verdict", "gwa-1", process="b2")]
    said, who = _judge([*unjudged, _apart(2, "no_verdict", "gwa-2", process="b2")], "heartbeat", START, end, served, size=True, no_least=True)
    assert said["whole"] and said["counts"] and said["ends"]["no_verdict"] == 2 and who == ["gwa-1", "gwa-2"]
    unsaid, _ = _judge(unjudged, "heartbeat", START, end, served, size=True, no_least=True)
    assert not unsaid["whole"] and not unsaid["counts"]
    assert unsaid["first_of_them"] == ["process b2 has no line of its no_verdict number 2"]

    # A reporting gap (> 10m) on a quiet router fails.
    with_gap = [*busy, *quiet_router("b2", gap_start=START + HOUR)]
    f_gap, _ = _judge(with_gap, "heartbeat", START, end, served, size=True, no_least=True)
    assert not f_gap["whole"] and not f_gap["counts"]

    # An unexplained forced stop on a quiet router fails.
    with_stop = [*busy, *quiet_router("b2", until=START + HOUR, last=0)]
    f_stop, _ = _judge(with_stop, "heartbeat", START, end, served, size=True, no_least=True)
    assert not f_stop["whole"] and not f_stop["counts"] and f_stop["unexplained"] == ["b2"]

    # One that arrived and never ended fails, at a quiet router and at one that says it was its last.
    for stopped in ({}, {"until": START + HOUR, "last": 1}):
        with_open = [*busy, *quiet_router("b2", unfinished=1, **stopped)]
        f_open, _ = _judge(with_open, "heartbeat", START, end, served, size=True, no_least=True)
        assert not f_open["whole"] and not f_open["counts"]
        assert ["b2" in fault and "did not end" in fault for fault in f_open["first_of_them"]] == [True]

    # What a router says beside its totals has to agree with them: nothing after its
    # last line, and totals of whatever process or router says that two differ or one is unjudged.
    for more, why in (
        ([*quiet_router("b2", until=START + HOUR, last=1), *quiet_router("b2", begin=START + 65 * MINUTE)], "after its last=1 line"),
        ([_apart(1, "no_verdict", "gwa-1", process="b2")], "process b2 has a line of no_verdict and no totals"),
        ([_diff("gwa-1", "heartbeat", instance="inst-b2", at=START + 10 * MINUTE)], "instance inst-b2 has a line of fastpath.heartbeat_rules_differ and no totals"),
    ):
        beside, _ = _judge([*busy, *more], "heartbeat", START, end, served, size=True, no_least=True)
        assert not beside["whole"] and not beside["counts"]
        assert any(why in fault for fault in beside["first_of_them"]), beside

    # A router that served one and has no totals at all fails, beside the others and alone.
    for lines, by in ((all_lines, {**served, "inst-f6": [START + 5 * MINUTE]}), ([], served), ([], {"inst-f6": [end - 1]})):
        f_none, _ = _judge(lines, "heartbeat", START, end, by, size=True, no_least=True)
        assert not f_none["whole"] and not f_none["counts"], by
        silent = "inst-f6" if "inst-f6" in by else "inst-a1"
        assert any(silent in fault for fault in f_none["first_of_them"]), f_none
        (tmp_path / "none.txt").write_text("".join(lines), encoding="utf-8")
        assert comparison_day.main([
            "--of", "heartbeat", "--size", "--no-least", "--start", _iso(START), "--end", _iso(end),
            "--served", str(_write_served(tmp_path / "none_served.txt", by)), str(tmp_path / "none.txt"),
        ]) == 1
        assert not json.loads(capsys.readouterr().out)["counts"]

    # An empty served file still fails closed.
    f_no_served, _ = _judge(all_lines, "heartbeat", START, end, {}, size=True, no_least=True)
    assert not f_no_served["whole"] and not f_no_served["counts"]

    # Invalid flag combinations and window lengths are rejected in both day() and main().
    for bad_kwargs in (
        {"of": "heartbeat", "size": False, "no_least": True},
        {"of": "settle", "size": True, "no_least": True},
        {"of": "edge_heartbeat", "size": True, "no_least": True},
        {"of": "heartbeat", "size": True, "tenth": True, "no_least": True},
    ):
        with pytest.raises(ValueError, match="--no-least"):
            comparison_day.day(all_lines, bad_kwargs["of"], START, end, served,
                               size=bad_kwargs["size"], tenth=bad_kwargs.get("tenth", False),
                               no_least=bad_kwargs["no_least"])
    with pytest.raises(ValueError, match="four hours or more"):
        comparison_day.day(all_lines, "heartbeat", START, START + 4 * HOUR - 1, served, size=True, no_least=True)
    with pytest.raises(ValueError, match="day at most"):
        comparison_day.day(all_lines, "heartbeat", START, START + DAY + 1, served, size=True, no_least=True)

    for bad_argv in (
        ["--of", "heartbeat", "--no-least", "--start", _iso(START), "--served", str(served_path), str(log_path)],
        ["--of", "heartbeat", "--size", "--tenth", "--no-least", "--start", _iso(START), "--end", _iso(START + DAY),
         "--served", str(served_path), str(log_path)],
        ["--of", "edge_heartbeat", "--size", "--no-least", "--start", _iso(START), "--end", _iso(end),
         "--served", str(served_path), "--passes", str(served_path), str(log_path)],
        ["--of", "settle", "--size", "--no-least", "--start", _iso(START), "--end", _iso(end),
         "--served", str(served_path), "--passes", str(served_path), str(log_path)],
    ):
        with pytest.raises(SystemExit) as refused:
            comparison_day.main(bad_argv)
        assert refused.value.code == 2 and "--no-least" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("began", "first", "whole"),
    [
        # It passed settles for the fifteen minutes before its first totals, or for ten.
        (START + MINUTE, START + 16 * MINUTE, False),
        (START + MINUTE, START + 11 * MINUTE, True),
        (START + MINUTE, START + 11 * MINUTE + 1, False),
        # One from long before has totals by the size's start.
        (START - HOUR, START, True),
        (START - HOUR, START + 1, False),
        (START + MINUTE, None, False),
    ],
)
def test_a_process_that_passed_settles_has_totals_within_ten_minutes(
    began: int, first: int | None, whole: bool
) -> None:
    """Of what it did before them, the balancer's sample may have nothing."""
    lines = _settle_size()
    last = began + MINUTE if first is None else first + 2 * MINUTE
    if first is not None:
        lines += [_line(first, "b2", of="settle", held_back={}, answered=5),
                  _line(last, "b2", last=1, of="settle", held_back={}, answered=9)]
    passes = {"a1": A1_PASSES, "b2": _passes(began, max(began, START - 10 * MINUTE), last)}
    found = _read_settle_size(lines, passes=passes)
    assert found["whole"] is whole and found["counts"] is whole, found
    if not whole:
        assert any("process b2 has no totals within ten minutes" in fault for fault in found["first_of_them"])
    assert _read_settle_size(lines)["whole"]


@pytest.mark.parametrize(("began", "first", "whole"), [
    (SETTLE_SIZE_END - 5 * MINUTE, 10, True), (SETTLE_SIZE_END - 5 * MINUTE, 11, False),
    (SETTLE_SIZE_END - 1, 11, False), (SETTLE_SIZE_END, 11, True)])
def test_a_process_that_started_at_a_sizes_end_has_totals_within_ten_minutes_too(
    began: int, first: int, whole: bool
) -> None:
    """Its first ten minutes go on after the size. One that started at the end or later is not of it."""
    lines = [*_settle_size(), *(_line(began + at * MINUTE, "b2", of="settle", held_back={}, answered=5)
                                for at in range(first, 18))]
    passes = {"a1": A1_PASSES, "b2": _passes(began, began, began + 18 * MINUTE)}
    found = _read_settle_size(lines, passes=passes)
    assert found["whole"] is whole and found["counts"] is whole, found
    assert any("process b2 has no totals within ten minutes" in fault for fault in found["first_of_them"]) is not whole


@pytest.mark.parametrize(("first", "whole"), [(START, True), (START + 1, False), (START + 11 * MINUTE, False)])
def test_a_process_from_before_a_size_has_written_by_its_start(first: int, whole: bool) -> None:
    """Both files begin ten minutes before the size: without their beginning,
    neither tells of the other's."""
    lines = [*_settle_size(), _line(first, "b2", of="settle", held_back={}, answered=5),
             _line(first + 2 * MINUTE, "b2", last=1, of="settle", held_back={}, answered=9)]
    passes = {"a1": A1_PASSES, "b2": _passes(START - HOUR, first, first + 2 * MINUTE)}
    found = _read_settle_size(lines, passes=passes)
    assert found["whole"] is whole and found["counts"] is whole, found
    said = {fault for fault in found["first_of_them"] if fault.startswith("process b2 has no ")}
    assert said == (set() if whole else {
        f"process b2 has no {what} within ten minutes of {START - 10 * MINUTE}" for what in ("passes", "totals")})


@pytest.mark.parametrize(("silent", "whole"), [(10, True), (11, False), (20, False)])
@pytest.mark.parametrize("of", ["passes", "totals"])
def test_neither_report_of_a_process_stops_for_more_than_ten_minutes(of: str, silent: int, whole: bool) -> None:
    """The other goes on each minute meanwhile, and has one of it near on either side."""
    quiet = range(START + 21 * MINUTE, START + (20 + silent) * MINUTE)
    lines = [*_settle_size(), *(
        _line(at, "b2", of="settle", held_back={}, answered=5)
        for at in range(START - 10 * MINUTE, SETTLE_SIZE_END + 11 * MINUTE, MINUTE) if of == "passes" or at not in quiet)]
    said = _passes(START - HOUR, START - 10 * MINUTE, SETTLE_SIZE_END + 2 * MINUTE)
    if of == "passes":
        said = said._replace(at=[at for at in said.at if at not in quiet])
    found = _read_settle_size(lines, passes={"a1": A1_PASSES, "b2": said})
    assert found["whole"] is whole and found["counts"] is whole, found
    fault = f"process b2 has no {of} within ten minutes of {START + 20 * MINUTE}"
    assert (fault in found["first_of_them"]) is not whole


@pytest.mark.parametrize(
    ("last", "ended", "whole"),
    [
        (START + 3 * MINUTE, START + 3 * MINUTE, True),
        # It passes no more, and has not said its last totals. They may have more.
        (START + 3 * MINUTE, START + 3 * MINUTE - 1, False),
        (None, START + 3 * MINUTE, False),
        # Ended by force between its last totals and its last passes.
        (START + 3 * MINUTE, None, True),
    ],
)
def test_a_process_says_its_last_totals_and_then_its_last_passes(
    last: int | None, ended: int | None, whole: bool
) -> None:
    lines = [*_settle_size(), _line(START + 2 * MINUTE, "b2", of="settle", held_back={}, answered=5)]
    if last is not None:
        lines.append(_line(last, "b2", last=1, of="settle", held_back={}, answered=9))
    passes = {"a1": A1_PASSES, "b2": _passes(START + MINUTE, START + MINUTE, START + 2 * MINUTE, ended)}
    found = _read_settle_size(lines, explained=("b2",), passes=passes)
    assert found["whole"] is whole and found["counts"] is whole, found
    assert (f"process b2 wrote its last passes at {ended} and no last totals by then" in found["first_of_them"]) is not whole


@pytest.mark.parametrize(("passed_until", "seen"), [(9, True), (0, False)])
def test_a_process_that_went_on_passing_before_a_size_has_its_stop_explained(passed_until: int, seen: bool) -> None:
    """Its last totals are from just before the ten minutes, and the balancer's
    sample has none of its node."""
    at = START - 10 * MINUTE - 1
    lines = [*_settle_size(), _line(at, "b2", of="settle", held_back={}, answered=5)]
    passes = {"a1": A1_PASSES, "b2": _passes(START - HOUR, at, at + passed_until * MINUTE + 1)}
    found = _read_settle_size(lines, passes=passes)
    assert found["whole"] is found["counts"] is not seen, found
    assert ("b2" in found["ended_by_force"]) is seen
    assert _read_settle_size(lines, explained=("b2",) * seen, passes=passes)["whole"]


def test_the_first_passes_of_a_process_are_due_by_themselves() -> None:
    """Its totals began in time, and its passes nine minutes after them."""
    lines = [*_settle_size(), _line(START + 10 * MINUTE, "b2", of="settle", held_back={}, answered=5),
             _line(START + 20 * MINUTE, "b2", last=1, of="settle", held_back={}, answered=9)]
    passes = {"a1": A1_PASSES, "b2": _passes(START + MINUTE, START + 19 * MINUTE, START + 21 * MINUTE)}
    found = _read_settle_size(lines, passes=passes)
    assert found["first_of_them"] == [f"process b2 has no passes within ten minutes of {START + MINUTE}"]
    assert not found["whole"] and not found["counts"]


@pytest.mark.parametrize(("first", "whole"), [(9, True), (8, False)])
def test_a_process_has_no_totals_from_before_it_started(first: int, whole: bool) -> None:
    lines = [*_settle_size(), _line(START + first * MINUTE, "b2", of="settle", held_back={}, answered=5),
             _line(START + 12 * MINUTE, "b2", last=1, of="settle", held_back={}, answered=9)]
    passes = {"a1": A1_PASSES, "b2": _passes(START + 9 * MINUTE, START + 9 * MINUTE, START + 12 * MINUTE)}
    found = _read_settle_size(lines, passes=passes)
    assert found["whole"] is whole and found["counts"] is whole, found
    assert any("before it started" in fault for fault in found["first_of_them"]) is not whole


@pytest.mark.parametrize("word", ["gap.not_marked", "gap.other", "failed.other", "failed.pamic", "same"])
def test_a_size_takes_no_numbered_line_of_an_end_that_the_edge_has_not(word: str) -> None:
    """One past the last totals is of a process that was ended by force, and
    would say so of itself alone."""
    found = _read_settle_size([*_settle_size(), _apart(1, word, "gwa-x", of="settle")])
    assert not found["whole"] and not found["counts"]
    assert any(f"unknown settle apart end {word!r}" in fault for fault in found["first_of_them"]), found


def test_what_a_process_writes_after_a_size_is_not_of_it() -> None:
    passes = _passes(START - HOUR, START - 10 * MINUTE, SETTLE_SIZE_END + 30 * MINUTE)
    found = _read_settle_size(_settle_size(), passes={"a1": passes})
    assert found["whole"] and found["counts"], found


@pytest.mark.parametrize(
    "passes",
    [_passes(SETTLE_SIZE_END + 10 * MINUTE, SETTLE_SIZE_END + 10 * MINUTE, SETTLE_SIZE_END + 12 * MINUTE),
     _passes(START - HOUR, START - 11 * MINUTE, START - 11 * MINUTE + 1, START - 10 * MINUTE - 1)],
    ids=["after it", "before it"],
)
def test_a_process_that_was_not_there_in_a_size_is_not_of_it(passes: Any) -> None:
    """The files have the beginning of the one and the end of the other."""
    found = _read_settle_size(_settle_size(), passes={"a1": A1_PASSES, "b2": passes})
    assert found["whole"] and found["counts"], found


@pytest.mark.parametrize("last", [0, 1])
@pytest.mark.parametrize(("began", "right"), [(-1, False), (0, True)])
def test_what_a_process_that_started_after_a_size_did_is_not_of_it(began: int, right: bool, last: int) -> None:
    """It passed one for want of rules, failed one that its totals do not have yet, and stopped, by itself or not.
    Of one that started before the end, all that is of the size. How it stopped has to be explained of either."""
    at = SETTLE_SIZE_END + 2 * MINUTE
    lines = [*_settle_size(), _line(at, "b2", last=last, of="settle", held_back={}, answered=7, **{"passed.no_rules": 1}),
             _apart(1, "failed.busy", "gwa-1", "b2", "settle")]
    start = SETTLE_SIZE_END + began
    passes = {"a1": A1_PASSES, "b2": _passes(start, start, at + 1, at + 1 if last else None)}
    found = _read_settle_size(lines, passes=passes)
    assert found["counts"] is (right and bool(last)) and (found["whole"] or not found["counts"]), found
    assert found["wrong"] == ({} if right else {"failed.busy": 1, "passed.no_rules": 1})
    assert found["ended_by_force"] == ({} if last else {"b2": at}) and found["ends"]["answered"] == (1000 if right else 1007)


@pytest.mark.parametrize(("passed_until", "whole"), [(6, True), (16, True), (17, False), (60, False)])
def test_a_process_that_goes_on_passing_settles_goes_on_with_its_totals(passed_until: int, whole: bool) -> None:
    """Its totals stop five minutes into the size. How it ended is explained,
    and not what it answered until then."""
    lines = [*_settle_size(), _line(START + 5 * MINUTE, "b2", of="settle", held_back={}, answered=5)]
    passes = {"a1": A1_PASSES, "b2": _passes(START + 4 * MINUTE, START + 4 * MINUTE, START + passed_until * MINUTE)}
    found = _read_settle_size(lines, explained=("b2",), passes=passes)
    assert found["whole"] is whole and found["counts"] is whole, found
    assert any("process b2 has no totals within ten minutes" in f for f in found["first_of_them"]) is not whole


@pytest.mark.parametrize(
    ("passes", "said"),
    [
        ({"a1": A1_PASSES}, "process b2 has no passes within ten minutes"),
        # All but its first twenty minutes, which its start tells of.
        ({"a1": A1_PASSES, "b2": _passes(START + MINUTE, START + 20 * MINUTE, START + 30 * MINUTE)},
         "process b2 has no totals within ten minutes"),
        ({"a1": _passes(START - HOUR, START - 10 * MINUTE, START + HOUR)}, "process a1 has no passes within ten minutes"),
    ],
    ids=["none of a process", "none of its start", "none after an hour"],
)
def test_an_export_of_passes_that_lacks_some_leaves_a_size_unread(
    passes: dict[str, Any], said: str
) -> None:
    lines = [*_settle_size(),
             _line(START + 20 * MINUTE, "b2", of="settle", held_back={}, answered=5),
             _line(START + 30 * MINUTE, "b2", last=1, of="settle", held_back={}, answered=9)]
    found = _read_settle_size(lines, passes=passes)
    assert not found["whole"] and not found["counts"]
    assert any(said in fault for fault in found["first_of_them"]), found["first_of_them"]


@pytest.mark.parametrize(("began", "whole"), [(-5, True), (-4, True), (1, False)])
def test_a_process_says_nothing_of_what_was_served_before_it_started(began: int, whole: bool) -> None:
    """Node b served four minutes before the size's end, and its next totals are
    from two minutes after it. A process that started in between is not the one
    that served, which nothing else in the files shows."""
    lines = [*_settle_size(), *(_line(SETTLE_SIZE_END + at * MINUTE, "b2", of="settle", held_back={}, answered=3) for at in (2, 11))]
    served = {**_served_for(_settle_size(), "settle"), "inst-b2": [SETTLE_SIZE_END - 4 * MINUTE]}
    passes = {"a1": A1_PASSES,
              "b2": _passes(SETTLE_SIZE_END + began * MINUTE, SETTLE_SIZE_END + began * MINUTE, SETTLE_SIZE_END + 3 * MINUTE)}
    found, _ = comparison_day.day(lines, "settle", START, SETTLE_SIZE_END, served, size=True, passes=passes)
    assert found["whole"] is whole and found["counts"] is whole, found
    said = f"instance inst-b2 served at {SETTLE_SIZE_END - 4 * MINUTE} with no totals line"
    assert (said in found["first_of_them"]) is not whole


S, E, SECOND = START, SETTLE_SIZE_END, 1000


@pytest.mark.parametrize(
    ("began", "totals", "ended", "differs"),
    [
        (S - HOUR, [(S - 11 * MINUTE, 2), (E + 11 * MINUTE, 2)], False, 0),
        (S - HOUR, [(S - 11 * MINUTE, 2), (E, 2), (E + 2 * MINUTE, 3), (E + 11 * MINUTE, 3)], False, 1),
        # Within the ten minutes on either side, and first in totals from outside them or near.
        (S - HOUR, [(S - 10 * MINUTE - 15 * SECOND, 0), (S - 9 * MINUTE - 15 * SECOND, 1), (E + 11 * MINUTE, 1)], False, 1),
        (S - HOUR, [(S - 11 * MINUTE, 0), (E + 9 * MINUTE + 30 * SECOND, 0), (E + 10 * MINUTE + 30 * SECOND, 1)], False, 1),
        # What came later is of no size that ended here.
        (S - HOUR, [(S - 11 * MINUTE, 0), (E + 10 * MINUTE, 0), (E + 11 * MINUTE, 1)], False, 0),
        # Of a process that was gone before the size, by itself or by force.
        (S - 9 * MINUTE, [(S - 8 * MINUTE, 0), (S - 3 * MINUTE, 1)], True, 1),
        (S - 9 * MINUTE, [(S - 8 * MINUTE, 0), (S - 3 * MINUTE, 1)], False, 1),
        (S - HOUR, [(S - 12 * MINUTE, 0), (S - 11 * MINUTE, 1)], True, 0),
        # Without totals from before, it has all that they show.
        (S - HOUR, [(S - 9 * MINUTE, 1), (E + 11 * MINUTE, 1)], False, 1),
    ],
    ids=["none", "after the end", "before the start", "first seen after ten minutes", "later", "ended before",
         "stopped before", "before both", "none from before"],
)
def test_a_difference_that_only_the_totals_show_near_a_size_is_of_it(
    began: int, totals: list[tuple[int, int]], ended: bool, differs: int
) -> None:
    """Its own line was lost."""
    said = dict(totals)
    first, last = totals[0][0], totals[-1][0]
    for at in range(first + 5 * MINUTE, min(last, E), 5 * MINUTE):
        said.setdefault(at, max((one for one in totals if one[0] <= at), key=lambda one: one[0])[1])
    lines = [*_settle_size(), *(
        _line(at, "b2", last=int(ended and at == last), of="settle", held_back={}, answered=1, **{"differs": n} if n else {})
        for at, n in sorted(said.items()))]
    passes = {"a1": A1_PASSES, "b2": _passes(began, first, last, ended=last + 1 if ended else None)}
    served = _served_for(_settle_size(), "settle")
    explained = [] if ended or last > E else ["b2"]
    found, _ = comparison_day.day(lines, "settle", S, E, served, explained, size=True, passes=passes)
    assert found["wrong"] == ({"differs": differs} if differs else {}), found
    assert found["counts"] is (not differs), found


@pytest.mark.parametrize(
    ("until", "ended", "explained", "whole"),
    [(10, False, (), True), (9, False, (), False), (9, True, (), True), (9, False, ("b2",), True)],
)
def test_the_totals_of_a_size_go_on_for_ten_minutes_after_it(
    until: int, ended: bool, explained: tuple[str, ...], whole: bool
) -> None:
    """A difference of a settle of its last minute may take as long."""
    lines = [*_settle_size(), _line(E - 5 * MINUTE, "b2", of="settle", held_back={}, answered=1),
             _line(E + until * MINUTE, "b2", last=int(ended), of="settle", held_back={}, answered=1)]
    passes = {"a1": A1_PASSES, "b2": _passes(E - 5 * MINUTE, E - 5 * MINUTE, E)}
    served = _served_for(_settle_size(), "settle")
    found, _ = comparison_day.day(lines, "settle", S, E, served, explained, size=True, passes=passes)
    assert found["whole"] is whole and found["counts"] is whole, found
    assert found["unexplained"] == ([] if whole else ["b2"])
    assert found["ended_by_force"] == ({} if ended or until == 10 else {"b2": E + until * MINUTE})
    # A gate's too.
    for of in ("settle", "edge_heartbeat"):
        lines = [*_gate(of), _line(GATE_END - 5 * MINUTE, "b2", of=of, same=1), _line(GATE_END + until * MINUTE, "b2", last=int(ended), of=of, same=1)]
        served = _served_for(_gate(of), of)
        found, _ = comparison_day.day(lines, of, START, GATE_END, served, explained, passes=_passes_for(lines, of))
        assert found["whole"] is whole and found["unexplained"] == ([] if whole else ["b2"]), (of, found)


@pytest.mark.parametrize(("differs", "ended", "at"), [(1, True, 11), (1, False, 11), (0, True, 11), (1, True, 10)])
def test_a_settle_that_ends_long_after_a_size_is_still_of_it(differs: int, ended: bool, at: int) -> None:
    """It arrived in the size's last minute, and is open ten minutes after it.
    Its end is on a later line, which can have the same time."""
    def line(at: int, open_: int, last: int = 0, **ends: int) -> str:
        return _line(E + at * MINUTE, "b2", last=last, of="settle", open_=open_, held_back={}, **ends)

    lines = [*_settle_size(), line(-5, 0, answered=1), line(-1, 1, answered=1), line(10, 1, answered=1),
             line(at, 0, int(ended), answered=1, **({"differs": 1} if differs else {"same": 1}))]
    passes = {"a1": A1_PASSES, "b2": _passes(E - 5 * MINUTE, E - 5 * MINUTE, E)}
    served = _served_for(_settle_size(), "settle")
    found, _ = comparison_day.day(lines, "settle", S, E, served, size=True, passes=passes)
    assert found["wrong"] == ({"differs": 1} if differs else {}), found
    assert found["counts"] is (not differs), found


def test_counts_that_fall_before_a_size_leave_it_unread() -> None:
    """A process that ended before the size, whose last totals have less than
    those before them: which of the two is right is not known."""
    lines = [*_settle_size(), _line(S - 3 * MINUTE, "b2", of="settle", held_back={}, differs=1),
             _line(S - 2 * MINUTE, "b2", last=1, of="settle", held_back={}, answered=1)]
    passes = {"a1": A1_PASSES, "b2": _passes(S - 9 * MINUTE, S - 9 * MINUTE, S - 2 * MINUTE)}
    found, _ = comparison_day.day(lines, "settle", S, E, _served_for(_settle_size(), "settle"), size=True, passes=passes)
    assert not found["counts"]
    assert any("process b2 counts less" in fault for fault in found["first_of_them"]), found


@pytest.mark.parametrize(("stops", "whole"), [(5, True), (6, False)])
def test_no_more_than_five_stops_are_explained_the_ones_just_after_a_size_as_well(stops: int, whole: bool) -> None:
    names = [f"b{n}" for n in range(stops)]
    lines, passes = _settle_size(), {"a1": A1_PASSES}
    for name in names:
        lines += [_line(E + at * MINUTE, name, of="settle", held_back={}, answered=1) for at in (-5, 1)]
        passes[name] = _passes(E - 5 * MINUTE, E - 5 * MINUTE, E)
    served = _served_for(_settle_size(), "settle")
    found, _ = comparison_day.day(lines, "settle", S, E, served, names, size=True, passes=passes)
    assert found["whole"] is whole and len(found["ended_by_force"]) == stops, found


@pytest.mark.parametrize(("next_began", "whole"), [(None, True), (-4, True), (-6, False)])
def test_an_explained_stop_excuses_nothing_after_the_next_process_started(next_began: int | None, whole: bool) -> None:
    """Node b's process last reported nine minutes before the size's end, and
    was explained. A request five minutes before the end is its own unless
    another process, which was gone before it could report the request, had
    taken its place by then."""
    end = SETTLE_SIZE_END
    lines = [*_settle_size(), _line(end - 14 * MINUTE, "b2", of="settle", held_back={}, answered=1),
             _line(end - 9 * MINUTE, "b2", of="settle", held_back={}, answered=2)]
    passes = {"a1": A1_PASSES, "b2": _passes(end - 14 * MINUTE, end - 14 * MINUTE, end - 9 * MINUTE)}
    if next_began is not None:
        since = end + next_began * MINUTE
        # It ended cleanly, before the request where it came before it.
        last = since + 30_000
        lines.append(_line(last, "c3", last=1, instance="inst-b2", of="settle", held_back={}))
        passes["c3"] = _passes(since, since, last, ended=last + 1)
    served = {**_served_for(_settle_size(), "settle"), "inst-b2": [end - 5 * MINUTE]}
    found, _ = comparison_day.day(lines, "settle", START, end, served, explained=["b2"], size=True, passes=passes)
    said = f"instance inst-b2 served at {end - 5 * MINUTE} with no totals line"
    assert (said in found["first_of_them"]) is not whole, found


@pytest.mark.parametrize(("of", "word"), [
    ("settle", "passed.other"), ("settle", "failed.other"), ("settle", "gap.other"),
    ("edge_heartbeat", "passed.other"), ("edge_heartbeat", "answered.other"), ("edge_heartbeat", "asked.other"),
])
def test_a_word_for_what_a_node_did_not_tell_apart_fails_a_size(of: str, word: str) -> None:
    """A node that counts 64 words may have put a wrong end under this one."""
    lines = [*_settle_size(of=of), _line(START + HOUR, "b2", last=1, of=of, held_back={}, **{word: 1})]
    found = _read_settle_size(lines, of=of)
    assert not found["counts"]
    assert any(f"more {of} words than it counts, {word!r}" in fault for fault in found["first_of_them"]), found


def _size(of: str, length: int, served: int = 1000, held: int = 10, **more: Any) -> dict[str, Any]:
    """A size of that length, as the function reads it."""
    end = START + length
    lines = _size_lines(of, end, served, held)
    passes = {"passes": _passes_for(lines, of)} if of in comparison_day.PASSES else {}
    found, _ = _judge(lines, of, START, end, _served_for(lines, of, end), size=True, **passes, **more)
    return found


def _size_lines(of: str, end: int, served: int, held: int) -> list[str]:
    return (_settle_size(answered=served, held=held, end=end, of=of) if of in comparison_day.PASSES
            else _hb_size_lines(end=end, served_delta=served, held_same_delta=held))


def _window(of: str, length: int, *words: str) -> str | None:
    """Why the command refuses a window, or none. It reads no file before that."""
    said = io.StringIO()
    argv = ["--of", of, "--size", *words, "--start", _iso(START), "--end", _iso(START + length), "--served", "/nowhere/no.txt"]
    with contextlib.redirect_stderr(said), pytest.raises(SystemExit) as refused:
        comparison_day.main([*argv, "--passes", "no.log"] if of in comparison_day.PASSES else argv)
    assert refused.value.code == 2
    told = said.getvalue().rsplit("error: ", 1)[1].strip()
    return None if "no.txt" in told else told


SHORT, LONG, EARLY = (
    "a size's window is four hours or more", "a size of heartbeats is a day at most", "a tenth with too few has run a day or more")


@pytest.mark.parametrize(("of", "length", "tenth", "fault"), [
    ("settle", 4 * HOUR - 1, False, SHORT), ("heartbeat", 4 * HOUR - 1, False, SHORT),
    ("settle", 4 * HOUR, False, None), ("heartbeat", 4 * HOUR, False, None),
    ("settle", 2 * DAY, False, None), ("heartbeat", DAY, False, None), ("heartbeat", DAY + 1, False, LONG),
    ("settle", DAY - 1, True, EARLY), ("heartbeat", DAY - 1, True, EARLY),
    ("settle", DAY, True, None), ("heartbeat", DAY, True, None),
    ("settle", 2 * DAY, True, None), ("heartbeat", DAY + 1, True, LONG),
    ("edge_heartbeat", 4 * HOUR - 1, False, SHORT), ("edge_heartbeat", 4 * HOUR, False, None),
    ("edge_heartbeat", 2 * DAY, False, None), ("edge_heartbeat", DAY - 1, True, EARLY),
    ("edge_heartbeat", 2 * DAY, True, None),
])
def test_a_sizes_window(of: str, length: int, tenth: bool, fault: str | None) -> None:
    """Four hours or more; for step 12's heartbeats a day at most, since a process keeps its
    held-back ones for 28 hours of admission and a longer size would lose the first
    of them, while the edge counts its own without their hour; and for a tenth
    with too few a day or more. The function and the command say the same."""
    assert _window(of, length, *(["--tenth"] if tenth else [])) == fault
    if fault is None:
        found = _size(of, length, tenth=tenth)
        assert found["whole"] and found["counts"] and found["tenth"] is tenth, found
        assert (found["served"], found["held_back_compared"]) == (1000, 10)
    else:
        with pytest.raises(ValueError, match=re.escape(fault)):
            _size(of, length, tenth=tenth)


@pytest.mark.parametrize("of", ["settle", "heartbeat", "edge_heartbeat"])
def test_a_tenth_with_too_few_counts_with_a_hundred(of: str) -> None:
    found = _size(of, DAY, served=100, held=0, tenth=True)
    assert found["whole"] and found["counts"], found
    assert (found["served"], found["served_least"]) == (100, 100)
    assert (found["held_back_compared"], found["held_back_least"]) == (0, 0)
    assert not _size(of, DAY, served=99, held=0, tenth=True)["counts"]
    # As any other size it needs the thousand, and the ten of its hundredth.
    assert not _size(of, DAY, served=100, held=10)["counts"] and not _size(of, DAY, held=0)["counts"]


def _of_the_hundredth(held: int) -> dict[str, int]:
    """How the edge's line has, of the settles that do not stream or of messages, those of its hundredth: no word of none."""
    return {"held_back.same": held} if held else {}


def _step_17(
    answered: int, compared: int, *, held: int = 0, streams: int = 5000, end: int = SETTLE_SIZE_END,
    first_open: int = 0, at_end: Mapping[str, int] | None = None, **more: int,
) -> list[str]:
    """An edge that had answered 7 settles that do not stream before a size and
    compared 40, and in it did as many as it is told, `held` of the compared as
    of its hundredth, beside `streams` that it answered and 60 of them that it
    held back."""
    def line(at: int, open_: int, ns: Mapping[str, int], held: int, **ends: int) -> str:
        return _line(at, of="settle", open_=open_, held_back={"same": held}, not_streaming=dict(ns), **ends)

    had = {"answered": 7, "same": 40}
    got = {"answered": 7 + answered, "same": 40 + compared, **_of_the_hundredth(held), **more}
    before = {"answered": 57, "same": 50}
    after = {"answered": 57 + streams + answered, "same": 50 + 60 + compared, **more}
    last = got if at_end is None else at_end
    return [
        line(START - 11 * MINUTE, 0, had, 4, **before),
        line(START - MINUTE, 0, had, 4, **before),
        line(START + MINUTE, first_open, had, 4, **before),
        *(line(at, 0, got, 64 + held, **after) for at in range(START + 5 * MINUTE, end, 5 * MINUTE)),
        line(end + MINUTE, 0, last, 64 + held, **after), line(end + 10 * MINUTE, 0, last, 64 + held, **after),
    ]


def _read_step_17(lines: list[str], what: str | None, *, end: int = SETTLE_SIZE_END, tenth: bool = False) -> dict[str, Any]:
    found, _ = _judge(lines, "settle", START, end, _served_for(lines, "settle", end), size=True, tenth=tenth,
                      not_streaming=what, passes=_passes_for(lines, "settle"))
    return dict(found)


@pytest.mark.parametrize(("what", "answered", "compared", "first_open", "counts", "held_back_least"), [
    # While the edge leaves them to Python: how many it compared, and the routers count the hundredth.
    ("compared", 0, 1000, 0, True, 0), ("compared", 0, 999, 0, False, 0), ("compared", 0, 1000, 1, False, 0),
    # Once it answers them: how many it answered, and ten that it only compared.
    ("answered", 1000, 10, 0, True, 10), ("answered", 999, 10, 0, False, 10), ("answered", 1000, 9, 0, False, 10),
    ("answered", 1001, 10, 1, False, 10), ("answered", 1000, 11, 1, False, 10), ("answered", 1001, 11, 1, True, 10),
    ("answered", 0, 1000, 0, False, 10),
])
def test_a_size_of_step_17_is_filled_by_what_does_not_stream_alone(
    what: str, answered: int, compared: int, first_open: int, counts: bool, held_back_least: int,
) -> None:
    held = compared if what == "answered" else 0
    lines = _step_17(answered, compared, held=held, first_open=first_open)
    found = _read_step_17(lines, what)
    assert found["whole"] and found["wrong"] == {} and found["counts"] is counts, found
    assert found["not_streaming"] == what and found["held_back_least"] == held_back_least
    assert found["served"] == max(0, (compared if what == "compared" else answered) - first_open)
    assert found["held_back_compared"] == max(0, held - first_open) and found["held_back_ends"] == {"same": 60 + held}
    assert found["not_streaming_ends"] == {
        word: n for word, n in (("answered", answered), ("same", compared), ("held_back.same", held)) if n}
    # A size of step 11 of the same lines has the streams', and says nothing of these.
    streams = _read_step_17(lines, None)
    assert streams["counts"] and "not_streaming_ends" not in streams


@pytest.mark.parametrize("ends", [{"answered": 1}, {"asked.refused": 1}, {"answered": 2, "asked.unreachable": 3}])
def test_a_settle_that_does_not_stream_and_is_answered_too_soon_stops_the_size(ends: dict[str, int]) -> None:
    """The edge's own setting is still off, whatever it does with a stream's."""
    lines = _step_17(ends.get("answered", 0), 1000, **{word: n for word, n in ends.items() if word != "answered"})
    found = _read_step_17(lines, "compared")
    assert found["whole"] and not found["counts"], found
    assert found["wrong"] == {f"not_streaming.{word}": n for word, n in ends.items()}
    # Of streams alone it is what step 11 is for.
    assert _read_step_17(lines, None)["wrong"] == {}


@pytest.mark.parametrize(("compared", "held", "first_open", "wrong", "hundredth"), [
    (1000, 1000, 0, 0, 1000), (1000, 0, 0, 1000, 0), (1000, 999, 0, 1, 999), (1000, 999, 1, 1, 998),
])
def test_what_the_edge_compares_beside_its_hundredth_stops_the_size_of_the_answers(
    compared: int, held: int, first_open: int, wrong: int, hundredth: int,
) -> None:
    """A router that has the setting off yet, or a node that has its policy: there
    the edge answers none, and what it compares is not the hundredth. An open
    request at the first line lowers the least count and never hides a forbidden
    comparison."""
    found = _read_step_17(_step_17(2000, compared, held=held, first_open=first_open), "answered")
    assert found["whole"] and found["held_back_compared"] == hundredth, found
    assert found["wrong"] == ({"compared_beside_the_hundredth": wrong} if wrong else {})
    assert found["counts"] is (not wrong)


def test_a_forbidden_comparison_on_first_line_or_boundary_stops_answered_size() -> None:
    """Forbidden comparisons are counted from the last line before the window (or
    from none) to the closing line, apart from the least counts."""
    base = _step_17(1000, 10, held=10)
    assert _read_step_17(base, "answered")["counts"]

    # Restarted process whose first report already carries one forbidden comparison.
    restarted_bad = [
        _line(at, "b2", of="settle", instance="inst-b2", held_back={}, not_streaming={"same": 1}, same=1)
        for at in range(START + 10 * MINUTE, SETTLE_SIZE_END + 11 * MINUTE, 5 * MINUTE)
    ]
    found_restart = _read_step_17([*base, *restarted_bad], "answered")
    assert found_restart["whole"] and not found_restart["counts"], found_restart
    assert found_restart["wrong"] == {"compared_beside_the_hundredth": 1}
    assert found_restart["not_streaming_ends"] == {"answered": 1000, "same": 11, "held_back.same": 10}

    # Of two such processes, each is counted, and one before or after a clean one alike.
    earlier_bad = [line.replace("process=b2", "process=a0").replace("inst-b2", "inst-a0") for line in restarted_bad]
    for more, wrong in ((earlier_bad, 1), ([*earlier_bad, *restarted_bad], 2)):
        assert _read_step_17([*more, *base], "answered")["wrong"] == {"compared_beside_the_hundredth": wrong}

    # One that counts a settle of its hundredth only after the comparison was in an
    # earlier line has none to spare for another process.
    late = [
        _line(at, "a0", of="settle", instance="inst-a0", held_back={"same": 1} if at > START else {},
              not_streaming={"same": 1, **_of_the_hundredth(int(at > START))}, same=1)
        for at in range(START - 5 * MINUTE, SETTLE_SIZE_END + 11 * MINUTE, 5 * MINUTE)
    ]
    for more, wrong in ((late, {}), ([*late, *restarted_bad], {"compared_beside_the_hundredth": 1})):
        assert _read_step_17([*more, *base], "answered")["wrong"] == wrong

    # Same restarted process, with its first comparison explained by held_back.
    restarted_ok = [
        _line(at, "b2", of="settle", instance="inst-b2", held_back={"same": 1},
              not_streaming={"same": 1, "held_back.same": 1}, same=1)
        for at in range(START + 10 * MINUTE, SETTLE_SIZE_END + 11 * MINUTE, 5 * MINUTE)
    ]
    found_ok = _read_step_17([*base, *restarted_ok], "answered")
    assert found_ok["whole"] and found_ok["wrong"] == {} and found_ok["counts"], found_ok

    # Forbidden comparison between the pre-window baseline and the first in-window line.
    across_start = list(base)
    across_start[2] = _line(
        START + MINUTE, of="settle", held_back={"same": 4}, not_streaming={"answered": 7, "same": 41},
        answered=57, same=51,
    )
    for idx in range(3, len(across_start)):
        across_start[idx] = across_start[idx].replace('"same":120', '"same":121').replace('"same":50', '"same":51').replace('"arrived":6177', '"arrived":6178')
    found_start = _read_step_17(across_start, "answered")
    assert found_start["whole"] and not found_start["counts"], found_start
    assert found_start["wrong"] == {"compared_beside_the_hundredth": 1}

    # Forbidden comparison between the last in-window line and the closing line.
    across_end = list(base)
    for idx in (-2, -1):
        across_end[idx] = across_end[idx].replace('"same":120', '"same":121').replace('"same":50', '"same":51').replace('"arrived":6177', '"arrived":6178')
    found_end = _read_step_17(across_end, "answered")
    assert found_end["whole"] and not found_end["counts"], found_end
    assert found_end["wrong"] == {"compared_beside_the_hundredth": 1}


def test_a_tenth_of_step_17_needs_a_hundred_that_do_not_stream(capsys: pytest.CaptureFixture[str]) -> None:
    end = START + DAY
    assert _read_step_17(_step_17(0, 100, end=end), "compared", end=end, tenth=True)["counts"]
    assert not _read_step_17(_step_17(0, 99, end=end), "compared", end=end, tenth=True)["counts"]
    assert not _read_step_17(_step_17(0, 100, end=end), "compared", end=end)["counts"]
    # The answers have one size, every workspace.
    with pytest.raises(ValueError, match="its answers have one size"):
        _read_step_17(_step_17(1000, 10, held=10, end=end), "answered", end=end, tenth=True)
    with pytest.raises(SystemExit) as refused:
        comparison_day.main(["--of", "settle", "--size", "--tenth", "--not-streaming", "answered", "--start", _iso(START),
                             "--served", "no.txt", "--passes", "no.log"])
    assert refused.value.code == 2 and "its answers have one size" in capsys.readouterr().err


def test_what_stops_a_size_of_step_17_is_read_of_the_streams_too() -> None:
    lines = [line.replace('"answered":5057', '"failed.busy":1,"answered":5056') for line in _step_17(0, 1000)]
    found = _read_step_17([*lines, _apart(1, "failed.busy", "-", of="settle")], "compared")
    assert found["whole"] and found["wrong"] == {"failed.busy": 1} and not found["counts"], found


@pytest.mark.parametrize(("at_end", "said"), [
    ({"answered": 7, "same": 1039}, "counts less not_streaming"),
    ({"answered": 7}, "counts less not_streaming"),
    ({"answered": 8, "same": 1040}, "not_streaming increment for answered"),
])
def test_counts_of_what_does_not_stream_only_grow_and_no_more_than_the_totals(at_end: dict[str, int], said: str) -> None:
    for what in ("compared", None):
        found = _read_step_17(_step_17(0, 1000, at_end=at_end), what)
        assert not found["whole"] and not found["counts"]
        assert any(said in fault for fault in found["first_of_them"]), found


def test_a_process_that_had_none_that_does_not_stream_has_no_such_member() -> None:
    """The edge writes the member with its first one; lines without it are not
    read as zero for the least counts, which begin at the first line that has it."""
    lines = _step_17(0, 1000)
    lines[:3] = [line.split(" not_streaming=")[0] + "\n" for line in lines[:3]]
    lines[3:] = [line.replace('{"answered":7,"same":1040}', '{"same":1000}') for line in lines[3:]]
    # Every line carrying not_streaming has the same count, so nothing is proved in between.
    flat = _read_step_17(lines, "compared")
    assert flat["whole"] and flat["served"] == 0 and not flat["counts"], flat
    # Once the first line carrying not_streaming has 1 and later lines grow by 1000, it counts.
    grown = _step_17(0, 1001)
    grown[:3] = [line.split(" not_streaming=")[0] + "\n" for line in grown[:3]]
    grown[3] = _line(
        START + 5 * MINUTE, of="settle", held_back={"same": 64}, not_streaming={"same": 1},
        answered=5057, same=111,
    )
    grown[4:] = [line.replace('{"answered":7,"same":1041}', '{"same":1001}') for line in grown[4:]]
    found = _read_step_17(grown, "compared")
    assert found["whole"] and found["served"] == 1000 and found["counts"], found


def test_truncated_first_not_streaming_member_cannot_inflate_minimum() -> None:
    """Cutting a line right before not_streaming= with accompanying stream traffic
    cannot turn 999 served (or 9 held back) into 1000 (or 10)."""
    # Compared mode: 1 pre-window comparison truncated on the first in-window line, 999 in window.
    compared_lines = _step_17(0, 999)
    compared_lines[:3] = [line.split(" not_streaming=")[0] + "\n" for line in compared_lines[:3]]
    compared_lines[3:] = [line.replace('{"answered":7,"same":1039}', '{"same":1000}') for line in compared_lines[3:]]
    found_cmp = _read_step_17(compared_lines, "compared")
    assert found_cmp["whole"] and found_cmp["served"] == 0 and not found_cmp["counts"], found_cmp
    # Even with a baseline of 1 at the first line carrying not_streaming, only 999 are counted.
    compared_lines[3] = _line(
        START + 5 * MINUTE, of="settle", held_back={"same": 64}, not_streaming={"same": 1},
        answered=5057, same=110,
    )
    found_cmp2 = _read_step_17(compared_lines, "compared")
    assert found_cmp2["whole"] and found_cmp2["served"] == 999 and not found_cmp2["counts"], found_cmp2

    # Answered mode: 999 answered and 9 held-back compared with 1 pre-window truncated cannot pass.
    ans_lines = _step_17(999, 9, held=9)
    ans_lines[:3] = [line.split(" not_streaming=")[0] + "\n" for line in ans_lines[:3]]
    ans_lines[3:] = [line.replace('{"answered":1006,"same":49,', '{"answered":1000,"same":10,') for line in ans_lines[3:]]
    found_ans = _read_step_17(ans_lines, "answered")
    assert found_ans["whole"] and found_ans["served"] == 0 and found_ans["held_back_compared"] == 0 and not found_ans["counts"], found_ans
    # With 1000 answered after the first not_streaming line, 9 held-back still cannot reach 10.
    ans_lines2 = _step_17(1001, 10, held=10)
    ans_lines2[:3] = [line.split(" not_streaming=")[0] + "\n" for line in ans_lines2[:3]]
    ans_lines2[3] = _line(
        START + 5 * MINUTE, of="settle", held_back={"same": 65}, not_streaming={"answered": 1, "same": 1, "held_back.same": 1},
        answered=5058, same=111,
    )
    ans_lines2[4:] = [
        line.replace('{"answered":1008,"same":50,', '{"answered":1001,"same":10,') for line in ans_lines2[4:]
    ]
    found_ans2 = _read_step_17(ans_lines2, "answered")
    assert found_ans2["whole"] and found_ans2["served"] == 1000 and found_ans2["held_back_compared"] == 9 and not found_ans2["counts"], found_ans2


@pytest.mark.parametrize("words", [
    ["--of", "settle"], ["--of", "edge_heartbeat", "--size"], ["--of", "heartbeat", "--size"],
])
def test_only_a_size_of_settles_is_one_of_step_17(words: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    of = words[1]
    with pytest.raises(ValueError, match="--not-streaming is for a size of --of settle"):
        comparison_day.day([], of, START, START + DAY, {}, size="--size" in words, not_streaming="compared")
    passes = ["--passes", "no.log"] if of in comparison_day.PASSES else []
    argv = [*words, "--start", _iso(START), "--served", "no.txt", *passes]
    with pytest.raises(SystemExit) as refused:
        comparison_day.main([*argv, "--not-streaming", "compared"])
    assert refused.value.code == 2 and "--not-streaming is for a size of --of settle" in capsys.readouterr().err


def test_the_command_reads_a_size_of_step_17(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    lines = _step_17(0, 1000)
    log, passes = tmp_path / "settles.log", tmp_path / "passes.log"
    log.write_text("".join(lines), encoding="utf-8")
    passes.write_text("".join(_pass_line(said, seen.began, at) for said, seen in _passes_for(lines, "settle").items()
                              for at in seen.at), encoding="utf-8")
    argv = ["--of", "settle", "--size", "--start", _iso(START), "--end", _iso(SETTLE_SIZE_END), "--passes", str(passes),
            "--served", str(_write_served(tmp_path / "served.txt", _served_for(lines, "settle")))]
    assert comparison_day.main([*argv, "--not-streaming", "compared", str(log)]) == 0
    assert json.loads(capsys.readouterr().out)["not_streaming"] == "compared"
    assert comparison_day.main([*argv, "--not-streaming", "answered", str(log)]) == 1


def _step_15(
    answered: int, compared: int, *, held: int = 0, streams: int = 5000, ns_answered: int = 200,
    ns_compared: int = 0, ns_held: int = 0, end: int = SETTLE_SIZE_END, first_open: int = 0,
    at_end: Mapping[str, int] | None = None, **more: int,
) -> list[str]:
    """An edge that had answered 5 messages settles before a size and compared
    30, beside streams and non-streaming settles, and in it did as many as told:
    of each of the two, `held` and `ns_held` of the compared as of its hundredth."""
    def line(
        at: int, open_: int, ns: Mapping[str, int], msg: Mapping[str, int], held: int, **ends: int,
    ) -> str:
        return _line(
            at, of="settle", open_=open_, held_back={"same": held},
            not_streaming=dict(ns), messages=dict(msg), **ends,
        )

    ns_had = {"answered": 7, "same": 40}
    ns_got = {"answered": 7 + ns_answered, "same": 40 + ns_compared, **_of_the_hundredth(ns_held)}
    had, got = {"answered": 5, "same": 30}, {"answered": 5 + answered, "same": 30 + compared, **_of_the_hundredth(held), **more}
    before = {"answered": 62, "same": 80}
    after = {"answered": 62 + streams + ns_answered + answered, "same": 80 + 60 + ns_compared + compared, **more}
    last = got if at_end is None else at_end
    held += ns_held
    return [
        line(START - 11 * MINUTE, 0, ns_had, had, 4, **before),
        line(START - MINUTE, 0, ns_had, had, 4, **before),
        line(START + MINUTE, first_open, ns_had, had, 4, **before),
        *(line(at, 0, ns_got, got, 64 + held, **after) for at in range(START + 5 * MINUTE, end, 5 * MINUTE)),
        line(end + MINUTE, 0, ns_got, last, 64 + held, **after),
        line(end + 10 * MINUTE, 0, ns_got, last, 64 + held, **after),
    ]


def _read_step_15(
    lines: list[str], what: str | None, *, end: int = SETTLE_SIZE_END, tenth: bool = False,
) -> dict[str, Any]:
    found, _ = _judge(
        lines, "settle", START, end, _served_for(lines, "settle", end), size=True, tenth=tenth,
        messages=what, passes=_passes_for(lines, "settle"),
    )
    return dict(found)


@pytest.mark.parametrize(("what", "answered", "compared", "first_open", "counts", "held_back_least"), [
    ("compared", 0, 1000, 0, True, 0), ("compared", 0, 999, 0, False, 0), ("compared", 0, 1000, 1, False, 0),
    ("answered", 1000, 10, 0, True, 10), ("answered", 999, 10, 0, False, 10), ("answered", 1000, 9, 0, False, 10),
    ("answered", 1001, 10, 1, False, 10), ("answered", 1000, 11, 1, False, 10), ("answered", 1001, 11, 1, True, 10),
    ("answered", 0, 1000, 0, False, 10),
])
def test_a_size_of_step_15_is_filled_by_messages_alone(
    what: str, answered: int, compared: int, first_open: int, counts: bool, held_back_least: int,
) -> None:
    held = compared if what == "answered" else 0
    lines = _step_15(answered, compared, held=held, first_open=first_open)
    found = _read_step_15(lines, what)
    assert found["whole"] and found["wrong"] == {} and found["counts"] is counts, found
    assert found["messages"] == what and found["held_back_least"] == held_back_least
    assert found["served"] == max(0, (compared if what == "compared" else answered) - first_open)
    assert found["held_back_compared"] == max(0, held - first_open) and found["held_back_ends"] == {"same": 60 + held}
    assert found["messages_ends"] == {
        word: n for word, n in (("answered", answered), ("same", compared), ("held_back.same", held)) if n}
    # Streams size says nothing of messages_ends.
    streams = _read_step_15(lines, None)
    assert streams["counts"] and "messages_ends" not in streams


@pytest.mark.parametrize(("messages", "not_streaming", "wrong_15", "wrong_17"), [
    # (compared, of them of the hundredth) of each.
    ((10, 10), (10, 10), 0, 0),
    # Step 17's answers are off, so the edge compares every one of its, and step 15's are on; and the reverse.
    ((10, 10), (500, 0), 0, 500), ((10, 10), (500, 5), 0, 495),
    ((500, 0), (10, 10), 500, 0), ((500, 5), (10, 10), 495, 0),
    # A single one of the other's changes nothing, and one of its own does.
    ((10, 10), (1, 0), 0, 1), ((11, 10), (10, 10), 1, 0),
])
def test_the_answers_of_the_two_steps_are_read_apart(
    messages: tuple[int, int], not_streaming: tuple[int, int], wrong_15: int, wrong_17: int,
) -> None:
    """Whether the edge answers messages and whether it answers what does not
    stream are two settings. What it compares of the one, since it does not answer
    them or since they are of its hundredth, says nothing of the other's size."""
    lines = _step_15(1000, messages[0], held=messages[1], ns_answered=1000, ns_compared=not_streaming[0], ns_held=not_streaming[1])
    for found, held, wrong in (
        (_read_step_15(lines, "answered"), messages[1], wrong_15),
        (_read_step_17(lines, "answered"), not_streaming[1], wrong_17),
    ):
        assert found["whole"] and found["served"] == 1000 and found["held_back_compared"] == held, found
        assert found["wrong"] == ({"compared_beside_the_hundredth": wrong} if wrong else {})
        assert found["counts"] is (not wrong and held >= 10)


def test_a_node_that_does_not_say_which_are_of_its_hundredth_stops_the_size_of_the_answers() -> None:
    """A release from before the edge wrote held_back.<word> beside the words of
    those that do not stream: nothing there says that a comparison was its hundredth's."""
    lines = [line.replace(',"held_back.same":10', "") for line in _step_17(1000, 10, held=10)]
    found = _read_step_17(lines, "answered")
    assert found["whole"] and not found["counts"] and found["held_back_compared"] == 0
    assert found["wrong"] == {"compared_beside_the_hundredth": 10}


@pytest.mark.parametrize("ends", [{"answered": 1}, {"asked.refused": 1}, {"answered": 2, "asked.unreachable": 3}])
def test_a_messages_settle_answered_too_soon_stops_the_size(ends: dict[str, int]) -> None:
    lines = _step_15(ends.get("answered", 0), 1000, **{word: n for word, n in ends.items() if word != "answered"})
    found = _read_step_15(lines, "compared")
    assert found["whole"] and not found["counts"], found
    assert found["wrong"] == {f"messages.{word}": n for word, n in ends.items()}
    assert _read_step_15(lines, None)["wrong"] == {}


def test_step_15_tenth_and_refusal_of_both_flags(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    end = START + DAY
    assert _read_step_15(_step_15(0, 100, end=end), "compared", end=end, tenth=True)["counts"]
    assert not _read_step_15(_step_15(0, 99, end=end), "compared", end=end, tenth=True)["counts"]
    with pytest.raises(ValueError, match="its answers have one size"):
        _read_step_15(_step_15(1000, 10, held=10, end=end), "answered", end=end, tenth=True)
    with pytest.raises(ValueError, match="cannot be used together"):
        comparison_day.day([], "settle", START, end, {}, size=True, not_streaming="compared", messages="compared")
    with pytest.raises(SystemExit) as refused:
        comparison_day.main([
            "--of", "settle", "--size", "--not-streaming", "compared", "--messages", "compared",
            "--start", _iso(START), "--served", "no.txt", "--passes", "no.log",
        ])
    assert refused.value.code == 2 and "cannot be used together" in capsys.readouterr().err

    lines = _step_15(0, 1000)
    log, passes = tmp_path / "msg_settles.log", tmp_path / "msg_passes.log"
    log.write_text("".join(lines), encoding="utf-8")
    passes.write_text("".join(_pass_line(said, seen.began, at) for said, seen in _passes_for(lines, "settle").items()
                              for at in seen.at), encoding="utf-8")
    argv = ["--of", "settle", "--size", "--start", _iso(START), "--end", _iso(SETTLE_SIZE_END), "--passes", str(passes),
            "--served", str(_write_served(tmp_path / "msg_served.txt", _served_for(lines, "settle")))]
    assert comparison_day.main([*argv, "--messages", "compared", str(log)]) == 0
    assert json.loads(capsys.readouterr().out)["messages"] == "compared"
    assert comparison_day.main([*argv, "--messages", "answered", str(log)]) == 1


def _read_quiet(step: int, lines: list[str], hours: int = 12, explained: tuple[str, ...] = ()) -> dict[str, Any]:
    """A window of a step's first size, asked whether it got next to none of the step's own."""
    end = START + hours * HOUR
    found, _ = _judge(
        lines, "settle", START, end, _served_for(lines, "settle", end), explained, size=True, quiet_tenth=True,
        passes=_passes_for(lines, "settle"), **{"messages" if step == 15 else "not_streaming": "compared"})
    return dict(found)


def _of_step(step: int, compared: int, hours: int = 12, **more: int) -> list[str]:
    """The step's own, `compared` of them, beside streams and, for step 15, 200 that do not stream."""
    made = _step_15 if step == 15 else _step_17
    return made(0, compared, end=START + hours * HOUR, **more)


@pytest.mark.parametrize("step", [15, 17])
@pytest.mark.parametrize(("hours", "compared", "held", "below", "quiet"), [
    (12, 0, 0, 25, True), (12, 24, 0, 25, True), (12, 25, 0, 25, False), (13, 27, 0, 28, True), (13, 28, 0, 28, False),
    (24, 49, 0, 50, True), (24, 50, 0, 50, False),
    # A tenth's hundred is one, however long it took.
    (60, 99, 0, 100, True), (60, 100, 0, 100, False),
    # One of the hundredth is in the line twice, and is one all the same.
    (12, 24, 5, 25, True),
])
def test_a_tenth_got_next_to_none_below_fifty_a_day(
    step: int, hours: int, compared: int, held: int, below: int, quiet: bool,
) -> None:
    found = _read_quiet(step, _of_step(step, compared, hours, held=held), hours)
    assert found["whole"] and not found["wrong"] and found["counts"] is quiet, found
    assert (found["step_ends"], found["step_ends_below"], found["not_quiet"]) == (compared, below, [])
    assert found["quiet_tenth"] is True and found["served_least"] == found["held_back_least"] == 0


@pytest.mark.parametrize("step", [15, 17])
def test_every_end_counts_against_a_quiet_tenth_also_of_one_that_arrived_before_it(step: int) -> None:
    """A size leaves out what was under way as it began. That would make this one of 25 into one of 24."""
    found = _read_quiet(step, _of_step(step, 25, first_open=1))
    assert (found["served"], found["step_ends"], found["step_ends_below"], found["counts"]) == (24, 25, 25, False), found


@pytest.mark.parametrize("step", [15, 17])
def test_a_tenth_whose_edge_never_had_one_of_the_step_is_quiet(step: int) -> None:
    """The edge's line has the step's member only once it has had one."""
    lines = _settle_size(answered=9000, held=60, end=START + 12 * HOUR)
    assert not any("not_streaming=" in line or "messages=" in line for line in lines)
    found = _read_quiet(step, lines)
    assert found["counts"] and found["step_ends"] == 0, found


@pytest.mark.parametrize("step", [15, 17])
@pytest.mark.parametrize(("word", "known"), [
    ("no_verdict", True), ("passed.settled", True), ("no_verdict", False), ("gap.not_taken", False), ("passed.price", False)])
def test_one_that_ended_otherwise_is_no_quiet_tenth(step: int, word: str, known: bool) -> None:
    """Whether the edge had read whose it is, or ended before that. Nothing else tells it
    from a tenth that got none: the window is whole, and nothing in it is wrong."""
    lines = _of_step(step, 0, **{word: 1})
    lines = lines if known else _left_to_the_streams(lines, word)
    said = [_apart(1, word, "gwa-1", of="settle")] if word in comparison_day.SETTLE_APART_WORDS else []
    found = _read_quiet(step, [*lines, *said])
    assert found["whole"] and not found["wrong"] and found["step_ends"] == known, found
    assert found["not_quiet"] == [word] and not found["counts"]


def _left_to_the_streams(lines: list[str], word: str) -> list[str]:
    """The lines with this word in the totals alone, as the edge has it of a settle that it did not take for the step's."""
    def without(said: re.Match[str]) -> str:
        counts = {name: n for name, n in json.loads(said[2]).items() if name != word}
        return said[1] + json.dumps(counts, separators=(",", ":"))

    changed = [re.sub(r"( (?:not_streaming|messages)=)(\{[^{}]*\})", without, line) for line in lines]
    assert changed != lines
    return changed


@pytest.mark.parametrize("step", [15, 17])
@pytest.mark.parametrize("word", ["passed.not_marked", "asked.failed"])
def test_the_usual_ends_of_other_settles_leave_a_tenth_quiet(step: int, word: str) -> None:
    lines = _left_to_the_streams(_of_step(step, 0, **{word: 1}), word)
    found = _read_quiet(step, lines)
    assert found["counts"] and found["ends"][word] == 1 and found["not_quiet"] == [], found


@pytest.mark.parametrize("step", [15, 17])
def test_what_stops_a_size_stops_a_quiet_tenth(step: int) -> None:
    """A stream's wrong end too; and a process that was ended by force, however well that is explained."""
    found = _read_quiet(step, _left_to_the_streams(_of_step(step, 0, **{"passed.no_rules": 1}), "passed.no_rules"))
    assert found["whole"] and found["wrong"] == {"passed.no_rules": 1} and not found["counts"], found
    assert (found["step_ends"], found["ended_by_force"]) == (0, {})
    # One of the step's own that the edge answered: few, and an end that others have every day.
    too_soon = _read_quiet(step, (_step_15 if step == 15 else _step_17)(1, 0, end=START + 12 * HOUR))
    assert (too_soon["step_ends"], too_soon["not_quiet"], too_soon["counts"]) == (1, [], False), too_soon
    assert too_soon["wrong"] == {f"{'messages' if step == 15 else 'not_streaming'}.answered": 1}
    stopped = [_line(START + at * MINUTE, "b2", of="settle", held_back={}, answered=5) for at in (-1, 1, 5)]
    assert _read_quiet(step, _of_step(step, 0))["counts"]
    ended = _read_quiet(step, [*_of_step(step, 0), *stopped], explained=("b2",))
    assert ended["whole"] and ended["ended_by_force"] == {"b2": START + 5 * MINUTE} and not ended["counts"], ended


@pytest.mark.parametrize(("words", "why"), [
    ({}, "is for a size with"), ({"not_streaming": "answered"}, "is for a size with"),
    ({"messages": "answered"}, "is for a size with"), ({"not_streaming": "compared", "tenth": None, "end": START + DAY}, "is for a size with"),
    ({"messages": "compared", "end": START + 12 * HOUR - 1}, "has run twelve hours or more"),
    ({"messages": "compared"}, None), ({"not_streaming": "compared"}, None),
])
def test_what_may_be_asked_whether_it_is_quiet(words: dict[str, Any], why: str | None) -> None:
    """The function and the command refuse the same."""
    asked: dict[str, Any] = {"end": START + 12 * HOUR, **words}
    end = asked.pop("end")
    flags = [f"--{name.replace('_', '-')}" + (f"={value}" if value else "") for name, value in asked.items()]
    told = _window("settle", end - START, "--quiet-tenth", *flags)
    if why is None:
        assert told is None
        return
    assert told is not None and why in told
    with pytest.raises(ValueError, match=re.escape(told)):
        comparison_day.day([], "settle", START, end, {}, size=True, quiet_tenth=True,
                           **{name: value or True for name, value in asked.items()})


def _read_few(step: int, lines: list[str], explained: tuple[str, ...] = (), few: bool = True) -> dict[str, Any]:
    """A size of six hours of the step's, with the flag for one whose requests mostly have no ticket, or without it."""
    found, _ = _judge(
        lines, "settle", START, SETTLE_SIZE_END, _served_for(lines, "settle", SETTLE_SIZE_END), explained, size=True,
        few_tickets=few, passes=_passes_for(lines, "settle"), **{"messages" if step == 15 else "not_streaming": "compared"})
    return dict(found)


@pytest.mark.parametrize("step", [15, 17])
@pytest.mark.parametrize("compared", [0, 8, 999, 1000])
def test_a_size_with_few_tickets_is_asked_for_no_thousand(step: int, compared: int) -> None:
    lines = _of_step(step, compared, 6)
    found = _read_few(step, lines)
    assert found["whole"] and not found["wrong"] and found["counts"] and found["not_quiet"] == [], found
    assert (found["served"], found["served_least"], found["held_back_least"], found["few_tickets"]) == (compared, 0, 0, True)
    # It is no quiet tenth, and without the flag it is any size, which says nothing of the flag.
    assert "quiet_tenth" not in found and "step_ends" not in found
    plain = _read_few(step, lines, few=False)
    assert plain["counts"] is (compared >= 1000) and plain["served_least"] == 1000 and "few_tickets" not in plain, plain


@pytest.mark.parametrize("step", [15, 17])
def test_few_tickets_does_not_excuse_a_window_in_which_nothing_was_compared(step: int) -> None:
    """The step's own may be none, and one of a stream's shows that the edge compares at all. So does one of its own."""
    flag = {"messages" if step == 15 else "not_streaming": "compared"}
    for streams, counts in ((0, False), (1, True)):
        lines = _settle_size(answered=9000, held=streams, others=0)
        found, _ = _judge(lines, "settle", START, SETTLE_SIZE_END, _served_for(lines, "settle", SETTLE_SIZE_END), size=True,
                          few_tickets=True, passes=_passes_for(lines, "settle"), **flag)
        assert found["whole"] and not found["wrong"] and found["not_quiet"] == [], found
        assert (found["compared"], found["served"], found["counts"]) == (streams, 0, counts), found
    own = "messages" if step == 15 else "not_streaming"
    lines = [_line(at, of="settle", held_back={}, answered=9000, same=n, **{own: {"same": n}})
             for at in (START - 11 * MINUTE, *range(START - MINUTE, SETTLE_SIZE_END + 11 * MINUTE, MINUTE))
             for n in (1 if at <= START + MINUTE else 2,)]
    found = _read_few(step, lines)
    assert (found["compared"], found["served"], found["counts"]) == (1, 1, True), found


def test_the_command_says_that_few_tickets_is_for_a_quarter_alone(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as shown:
        comparison_day.main(["--help"])
    # The words after the flag, up to the next one: none of another flag's.
    [told] = re.findall(r" --few-tickets((?: (?!--)\S+)*)", " ".join(capsys.readouterr().out.split()))
    assert shown.value.code == 0
    assert all(words in told for words in ("for a quarter alone", "only once the owner", "never for all")), told


@pytest.mark.parametrize("step", [15, 17])
def test_few_tickets_does_not_excuse_a_window_that_is_not_whole(step: int) -> None:
    lines = _of_step(step, 8, 6)
    silent = [line for line in lines if not START + HOUR < int(line.split(" at_ms=", 1)[1].split()[0]) < START + 2 * HOUR]
    assert 0 < len(silent) < len(lines) and _read_few(step, lines)["counts"]
    found = _read_few(step, silent)
    assert not found["whole"] and not found["counts"] and found["not_quiet"] == [], found


@pytest.mark.parametrize("step", [15, 17])
@pytest.mark.parametrize(("word", "known"), [("no_verdict", True), ("no_verdict", False), ("passed.price", False), ("gap.not_taken", False)])
def test_few_tickets_does_not_excuse_a_comparison_that_did_not_come_about(step: int, word: str, known: bool) -> None:
    """Few compared is what a broken comparison looks like too. An end like these stops no
    other size, and nothing in it is wrong or missing."""
    lines = _of_step(step, 1000, 6, **{word: 1})
    lines = lines if known else _left_to_the_streams(lines, word)
    said = [_apart(1, word, "gwa-1", of="settle")] if word in comparison_day.SETTLE_APART_WORDS else []
    found = _read_few(step, [*lines, *said])
    assert found["whole"] and not found["wrong"] and found["not_quiet"] == [word] and not found["counts"], found
    assert _read_few(step, [*lines, *said], few=False)["counts"]


@pytest.mark.parametrize("step", [15, 17])
def test_what_stops_a_size_stops_one_with_few_tickets(step: int) -> None:
    """A wrong end, of the step's own or of a stream's, and a process ended by force, however well that is explained."""
    lines = _left_to_the_streams(_of_step(step, 0, 6, **{"passed.no_rules": 1}), "passed.no_rules")
    assert _read_few(step, lines)["wrong"] == {"passed.no_rules": 1} and not _read_few(step, lines)["counts"]
    too_soon = _read_few(step, (_step_15 if step == 15 else _step_17)(1, 0))
    assert too_soon["wrong"] == {f"{'messages' if step == 15 else 'not_streaming'}.answered": 1} and not too_soon["counts"], too_soon
    assert too_soon["not_quiet"] == []
    stopped = [_line(START + at * MINUTE, "b2", of="settle", held_back={}, answered=5) for at in (-1, 1, 5)]
    for compared in (8, 1000):
        ended = _read_few(step, [*_of_step(step, compared, 6), *stopped], explained=("b2",))
        assert ended["whole"] and ended["ended_by_force"] == {"b2": START + 5 * MINUTE} and not ended["counts"], ended
    assert _read_few(step, [*_of_step(step, 1000, 6), *stopped], explained=("b2",), few=False)["counts"]


@pytest.mark.parametrize(("words", "why"), [
    ({}, "is for a size with"), ({"not_streaming": "answered"}, "is for a size with"), ({"messages": "answered"}, "is for a size with"),
    ({"not_streaming": "compared", "tenth": None}, "is for a size with"),
    ({"messages": "compared", "quiet_tenth": None}, "is for a size with"),
    ({"messages": "compared"}, None), ({"not_streaming": "compared"}, None),
])
def test_what_may_have_few_tickets(words: dict[str, Any], why: str | None) -> None:
    """The function and the command refuse the same."""
    flags = [f"--{name.replace('_', '-')}" + (f"={value}" if value else "") for name, value in words.items()]
    told = _window("settle", DAY, "--few-tickets", *flags)
    if why is None:
        assert told is None
        return
    assert told is not None and why in told and "--few-tickets" in told
    with pytest.raises(ValueError, match=re.escape(told)):
        comparison_day.day([], "settle", START, START + DAY, {}, size=True, few_tickets=True,
                           **{name: value or True for name, value in words.items()})


def test_a_wrong_end_fails_a_tenth() -> None:
    end = START + DAY
    lines = [*_settle_size(answered=100, held=0, end=end, **{"failed.busy": 1}), _apart(1, "failed.busy", "-", of="settle")]
    found, _ = _judge(lines, "settle", START, end, _served_for(lines, "settle"), size=True, tenth=True,
                      passes=_passes_for(lines, "settle"))
    assert found["whole"] and found["wrong"] == {"failed.busy": 1} and not found["counts"], found


def test_only_a_size_is_a_tenth(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(ValueError, match="--tenth is for a size"):
        comparison_day.day([], "heartbeat", START, START + DAY, {}, tenth=True)
    with pytest.raises(SystemExit) as refused:
        comparison_day.main(["--of", "heartbeat", "--tenth", "--start", _iso(START), "--served", "no.txt"])
    assert refused.value.code == 2 and "--tenth is for a size" in capsys.readouterr().err


@pytest.mark.parametrize("of", ["settle", "heartbeat", "edge_heartbeat"])
def test_the_command_reads_a_tenth(of: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    end = START + DAY
    lines = _size_lines(of, end, 100, 0)
    log = tmp_path / "totals.log"
    log.write_text("".join(_gone_on(lines, of, end)), encoding="utf-8")
    argv = ["--of", of, "--size", "--start", _iso(START), "--end", _iso(end),
            "--served", str(_write_served(tmp_path / "served.txt", _served_for(lines, of)))]
    if of in comparison_day.PASSES:
        passes = tmp_path / "passes.log"
        passes.write_text("".join(_pass_line(said, seen.began, at, of=of) for said, seen in _passes_for(lines, of).items()
                                  for at in seen.at), encoding="utf-8")
        argv += ["--passes", str(passes)]
    assert comparison_day.main([*argv, "--tenth", str(log)]) == 0
    assert json.loads(capsys.readouterr().out)["tenth"] is True
    assert comparison_day.main([*argv, str(log)]) == 1
    assert json.loads(capsys.readouterr().out)["tenth"] is False


@pytest.mark.parametrize(("until", "whole"), [(-5, True), (-11, False)])
def test_totals_that_go_on_past_a_size_are_not_of_it(until: int, whole: bool) -> None:
    """What a process leaves unsaid after a size's end is no fault of it, in its
    totals as in its passes; ten minutes within it are."""
    lines = [*_settle_size(), _line(SETTLE_SIZE_END + (until - 1) * MINUTE, "b2", of="settle", held_back={}, answered=1),
             _line(SETTLE_SIZE_END + until * MINUTE, "b2", of="settle", held_back={}, answered=2),
             _line(SETTLE_SIZE_END + 11 * MINUTE, "b2", of="settle", held_back={}, answered=2)]
    passes = {"a1": A1_PASSES,
              "b2": _passes(SETTLE_SIZE_END + (until - 1) * MINUTE, SETTLE_SIZE_END + (until - 1) * MINUTE, SETTLE_SIZE_END + 7 * MINUTE)}
    served = _served_for(_settle_size(), "settle")
    found, _ = comparison_day.day(lines, "settle", START, SETTLE_SIZE_END, served, size=True, passes=passes)
    assert found["whole"] is whole and found["counts"] is whole, found
    assert any("process b2 has no totals within ten minutes" in fault for fault in found["first_of_them"]) is not whole


def _pass_line(
    process: str = "a1", began: int = 17, at: int = 18, totals: str = '{"passes":3,"added":{"1":3}}', last: int = 0,
    of: str = "settle",
) -> str:
    what = "settle" if of == "settle" else "heartbeat"
    return (f"2026/12/26 14:00:00 fastpath edge {what} pass total: "
            f"process={process} started_ms={began} last={last} at_ms={at} totals={totals}\n")


@pytest.mark.parametrize(
    "text",
    ["", "\n", "fastpath edge settle pass total: pro\n", _pass_line(began=16), _pass_line("c3", 19), _pass_line(at=22, last=1), _pass_line(totals=""),
     _pass_line(totals='{"passes":3,"added":{"1":3}'), _pass_line().split("totals=")[0],
     _pass_line().replace(" settle ", " heartbeat ")],
    ids=["nothing", "no line", "a name", "another start", "before its start", "another last", "no totals", "cut totals", "cut before totals", "heartbeats"],
)
def test_passes_that_are_not_whole_are_no_evidence(text: str) -> None:
    """A line that was cut off may be the only one of its process."""
    good = [_pass_line(at=20, last=1), _pass_line(), "\n", _pass_line(at=19), _pass_line("b2", 20, 21)]
    assert comparison_day.read_passes(good) == {"a1": (17, [20, 18, 19], 20), "b2": (20, [21], None)}
    with pytest.raises(ValueError, match="passes"):
        comparison_day.read_passes([text] if not text.strip() else [*good, text])


def test_a_size_of_step_11_is_read_from_the_command_line(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    lines = _settle_size()
    log = tmp_path / "settles.log"
    log.write_text("".join(lines), encoding="utf-8")
    served = _write_served(tmp_path / "served.txt", _served_for(lines, "settle"))
    passes = tmp_path / "passes.log"
    passes.write_text("".join(_pass_line("a1", START - HOUR, at) for at in A1_PASSES.at), encoding="utf-8")
    words = ["--of", "settle", "--size", "--start", _iso(START), "--end", _iso(SETTLE_SIZE_END),
             "--served", str(served)]
    assert comparison_day.main([*words, "--passes", str(passes), str(log)]) == 0
    found = json.loads(capsys.readouterr().out)
    assert found["size"] and (found["served"], found["held_back_compared"]) == (1000, 10)
    passes.write_text(passes.read_text(encoding="utf-8").replace("=a1 ", "=b2 "), encoding="utf-8")
    assert comparison_day.main([*words, "--passes", str(passes), str(log)]) == 1
    capsys.readouterr()
    for wrong in ([*words, str(log)], ["--of", "heartbeat", *words[2:], "--passes", str(passes), str(log)],
                  ["--of", "settle", "--start", _iso(START), "--served", str(served), str(log)],
                  ["--of", "edge_heartbeat", "--start", _iso(START), "--served", str(served), str(log)]):
        with pytest.raises(SystemExit):
            comparison_day.main(wrong)
        assert "--passes" in capsys.readouterr().err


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
    end = START + 4 * HOUR
    hour = _hour_at_or_after(START)
    lines = _hb_size_lines(start=START, end=end, served_delta=1000, held_same_delta=10)
    assert f'held_back={{"same@{hour}":10}}' in lines[-2]
    lines[-2] = lines[-2].replace(f'held_back={{"same@{hour}":10}}', f'held_back={{"same@{hour}":9}}')
    parsed_served = _served_for(lines, "heartbeat")
    dec, _ = _judge(lines, "heartbeat", START, end, parsed_served, size=True)
    assert not dec["whole"] and not dec["counts"]
    assert any("counts less held_back" in f for f in dec["first_of_them"])


def test_held_back_increment_must_be_bounded_by_totals_increment() -> None:
    """Start with 20 same and no held_back; finish with 20 same, 1,000 more
    heartbeat_marked, and 10 held_back same. Even though cumulative 10 <= 20,
    the held_back increment (10) exceeds the totals increment (0) and must fail."""
    end = START + 4 * HOUR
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
    found, _ = _judge(lines, "heartbeat", START, end, _served_for(lines, "heartbeat"), size=True)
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
    pre_found, _ = _judge(pre_lines, "heartbeat", START, end, _served_for(pre_lines, "heartbeat"), size=True)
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
    post_found, _ = _judge(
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
    found_size, _ = _judge(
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
    """--of heartbeat --size accepts [start, end) of four hours to a day, requires
    whole + zero wrong + served >= 1000 + held_back_compared >= 10 after
    subtracting first.open, and rejects --earlier and an end before the start."""
    end = START + 6 * HOUR
    lines = _hb_size_lines(start=START, end=end, served_delta=1000, held_same_delta=10)
    served = _served_for(lines, "heartbeat")
    found, apart = _judge(lines, "heartbeat", START, end, served, size=True)
    assert apart == []
    assert found["size"] is True and found["whole"] is True and found["counts"] is True
    assert found["served"] == 1000 and found["served_least"] == 1000
    assert found["held_back_compared"] == 10 and found["held_back_least"] == 10
    assert found["held_back_ends"] == {"same": 10}
    assert "least" not in found

    # One short of served threshold fails.
    short_served = _hb_size_lines(start=START, end=end, served_delta=999, held_same_delta=10)
    f_short_served, _ = _judge(short_served, "heartbeat", START, end, _served_for(short_served), size=True)
    assert f_short_served["whole"] and not f_short_served["counts"] and f_short_served["served"] == 999

    # One short of held_back_compared threshold fails.
    short_held = _hb_size_lines(start=START, end=end, served_delta=1000, held_same_delta=9)
    f_short_held, _ = _judge(short_held, "heartbeat", START, end, _served_for(short_held), size=True)
    assert f_short_held["whole"] and not f_short_held["counts"] and f_short_held["held_back_compared"] == 9

    # Requests in flight at the first in-window line are subtracted from both served and held_back_compared.
    with_open = _hb_size_lines(start=START, end=end, served_delta=1000, held_same_delta=10, first_open=1)
    f_open, _ = _judge(with_open, "heartbeat", START, end, _served_for(with_open), size=True)
    assert f_open["whole"] and not f_open["counts"]
    assert f_open["served"] == 999 and f_open["held_back_compared"] == 9

    # Any wrong word (failed) fails the size even when thresholds are met.
    with_failed = _hb_size_lines(start=START, end=end, served_delta=1000, held_same_delta=10, extra_totals={"failed": 1})
    f_failed, _ = _judge(with_failed, "heartbeat", START, end, _served_for(with_failed), size=True)
    assert f_failed["whole"] and not f_failed["counts"] and f_failed["wrong"] == {"failed": 1}

    # Direct API rejections.
    with pytest.raises(ValueError, match="after its start"):
        _judge(lines, "heartbeat", START, START, served, size=True)
    with pytest.raises(ValueError, match="--earlier"):
        _judge(lines, "heartbeat", START, end, served, earlier=(1000,), size=True)

    # CLI wiring for --size --end and invalid argument combinations.
    log_path = tmp_path / "hb_rules.txt"
    served_path = _write_served(tmp_path / "hb_served.txt", served)
    apart_path = tmp_path / "apart.txt"
    log_path.write_text("".join(_gone_on(lines, "heartbeat", end)), encoding="utf-8")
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
        ["--of", "heartbeat", "--start", start_iso, "--end", _iso(START + 4 * HOUR - 1), "--served", str(served_path), str(log_path)],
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
    found_day, _ = _judge(day_lines, "heartbeat", s_ms, day_end, served)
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
    found_size, _ = _judge(size_lines, "heartbeat", s_ms, size_end, served, size=True)
    assert found_size["whole"] and not found_size["counts"], found_size
    assert found_size["wrong"] == {"failed": 1}

    # 3. Also when no line exists before S, a failure flushed at at_ms=S is not dropped.
    no_pre_lines = day_lines[1:]
    found_no_pre, _ = _judge(no_pre_lines, "heartbeat", s_ms, day_end, served)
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
    found_pre, _ = _judge(pre_only_lines, "heartbeat", s_ms, day_end, served)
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
    found_future, _ = _judge(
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
        found_b, _ = _judge(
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
    log_path.write_text("".join(_gone_on(with_apart, "heartbeat", END)), encoding="utf-8")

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
    found_11, _ = _judge(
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
    found_short, _ = _judge(
        lines_short, "heartbeat", s_short, e_17, {"inst-a1": [s_short + 5 * MINUTE]}, size=True,
    )
    assert found_short["whole"] is True and found_short["counts"] is False
    assert found_short["held_back_compared"] == 0
    assert found_short["held_back_ends"] == {}

    # Exact boundary: S = 11:00 UTC minus HELD_BACK_CLOCK_SKEW_MS includes 11:00.
    s_exact = s_11 - comparison_day.HELD_BACK_CLOCK_SKEW_MS
    lines_exact = _hb_size_lines(start=s_exact, end=e_17, served_delta=1000, held_same_delta=10, held_hour=hour_11)
    found_exact, _ = _judge(
        lines_exact, "heartbeat", s_exact, e_17, {"inst-a1": [s_exact + 5 * MINUTE]}, size=True,
    )
    assert found_exact["whole"] is True and found_exact["counts"] is True
    assert found_exact["held_back_compared"] == 10
    assert found_exact["held_back_ends"] == {"same": 10}

    # With S at 11:00 UTC, the 12:00 bucket begins well past the skew guard and counts.
    lines_12 = _hb_size_lines(start=s_11, end=e_17, served_delta=1000, held_same_delta=10, held_hour=hour_12)
    found_12, _ = _judge(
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
    log_path.write_text("".join(_gone_on(pre_step12, "heartbeat", END)), encoding="utf-8")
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
    found_size, _ = _judge(size_lines, "heartbeat", START, END, size_served, size=True)
    assert found_size["whole"] is True
    assert found_size["wrong"] == {}
    assert found_size["served"] == 1000
    assert found_size["held_back_compared"] == 10
    assert found_size["counts"] is True

    size_log = tmp_path / "hb_size.log"
    size_served_path = _write_served(tmp_path / "hb_size.served", size_served)
    size_log.write_text("".join(_gone_on(size_lines, "heartbeat", END)), encoding="utf-8")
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
    found_one_size, _ = _judge(
        one_marked_size, "heartbeat", START, END, _served_for(one_marked_size, "heartbeat"), size=True,
    )
    assert found_one_size["whole"] is True
    assert found_one_size["wrong"] == {}
    assert found_one_size["served"] == 1
    assert found_one_size["counts"] is False
