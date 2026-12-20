"""scripts/fastpath/close_off.py: what closes off a counted day, or a size of a
step, read out of lines taken from the logs
(docs/design/fast-admission-terminals.md, section 8, step 7 and section 8.1).

The reader is held to the two writers' own formats: the record comparer's line
(fastpath/internal/auditor/compare.go) and the routers' totals
(services/shape_counts.py). No test here waits or reads a clock.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path
from typing import Any

import pytest

from scripts.fastpath import close_off
from trusted_router.services import shape_counts

ROOT = Path(__file__).resolve().parents[1]
DAY = dt.datetime(2026, 12, 19, 10, 30, tzinfo=dt.UTC)
ZERO = dict.fromkeys((name for name in close_off.COUNTS if name not in close_off.WORDS), 0)


def _at(minutes: int) -> dt.datetime:
    return DAY + dt.timedelta(minutes=minutes)


def _z(when: dt.datetime) -> str:
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


def _window(minutes: int, *, complete: bool = True, written: float = 3.5, entry: str | None = None, **counts: int) -> str:
    """The comparer's line of the ten minutes that begin `minutes` into the day,
    as the logs give it: its entry's time, a tab, the node's line. `settles`
    full records that were all compared, equal and timed, but for what is said."""
    fields: dict[str, Any] = {**ZERO, "diff_fields": "none", "harmless_names": "none"}
    settles = counts.pop("settles", 20)
    fields.update(settles=settles, timed=settles - counts.get("untimed", 0), **counts)
    fields["compared"] = settles - fields["record_missing"] - fields["row_missing"] - fields["short"]
    fields["equal"] = fields["compared"] - fields["harmless"] - fields["differing"]
    start = _at(minutes)
    wrote = start + dt.timedelta(minutes=10, seconds=written)
    line = (
        f"fastpath record compare: window_start={_z(start)} window_end={_z(start + dt.timedelta(minutes=10))} "
        + " ".join(f"{name}={fields[name]}" for name in close_off.COUNTS)
        + f" complete={'true' if complete else 'false'}"
    )
    stamp = entry or wrote.strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"
    return f"{stamp}\t{wrote.strftime('%Y/%m/%d %H:%M:%S')} {line}"


def _close(lines: list[str], *, through: int, day_end: int | None = None, of: int | None = None) -> dict[str, Any]:
    return close_off.close_windows(
        close_off.read_windows(lines),
        start=DAY,
        through=_at(through),
        day_end=_at(day_end) if day_end is not None else None,
        of=of,
    )


def test_the_reader_takes_the_comparers_line_as_the_comparer_writes_it() -> None:
    """The fields and their order are the Go constant's: a field added there
    fails here before a read of production's lines is refused."""
    source = (ROOT / "fastpath" / "internal" / "auditor" / "compare.go").read_text(encoding="utf-8")
    constant = re.search(r"const CompareSummaryLine = ((?:\s*\"[^\"]*\"\s*\+?)+)", source)
    assert constant
    written = "".join(re.findall(r'"([^"]*)"', constant.group(1)))
    assert written.startswith(close_off.WINDOW_MARK)
    assert re.findall(r"(\w+)=%", written) == ["window_start", "window_end", *close_off.COUNTS, "complete"]
    words = {name for name, verb in re.findall(r"(\w+)=%(\w)", written) if verb == "s"}
    assert words == {"window_start", "window_end", *close_off.WORDS}


def test_a_day_is_summed_by_each_windows_last_complete_line() -> None:
    lines = [_window(minutes, settles=10) for minutes in range(0, 1440, 10)]
    # A node that took the key read a window again: it counts once, by the later
    # line, wherever in the read that line is.
    lines.insert(0, _window(20, settles=13, written=900))
    # The windows on to the close-off's read: the next day's settles.
    lines += [_window(1440, settles=7), _window(1450, settles=9)]
    closed = _close(lines, through=1455, day_end=1440)
    assert closed["windows"] == 146 and closed["missing"] == [] and closed["faults"] == []
    assert closed["from"] == "2026-12-19T10:30:00Z" and closed["through"] == "2026-12-20T10:40:00Z"
    assert closed["sums"]["settles"] == 1443 + 16
    # What there is, is of the twenty-four hours' windows alone.
    assert closed["in_day"] == {"settles": 1443, "compared": 1443, "timed": 1443, "short_timed": 0}
    assert closed["of"] == 1443 and closed["late"] == 0


def test_a_window_with_no_complete_line_is_missing() -> None:
    lines = [_window(0), _window(10, complete=False), _window(20)]
    closed = _close(lines, through=25)
    assert closed["missing"] == ["2026-12-19T10:40:00Z"]
    assert closed["faults"] == ["1 windows have no complete line"]
    # One that was never written is missing the same.
    assert _close([_window(0), _window(20)], through=25)["missing"] == ["2026-12-19T10:40:00Z"]
    # And a complete line after it mends it.
    assert _close([*lines, _window(10, written=700)], through=25)["faults"] == []


@pytest.mark.parametrize("field", ["differing", "record_missing", "row_missing", "untimed", "over_2m"])
def test_what_is_wrong_counts_in_every_window_also_past_the_days_end(field: str) -> None:
    extra = {"over_30s": 1} if field == "over_2m" else {}
    lines = [_window(0, settles=400), _window(10, settles=400), _window(20, **{field: 1}, **extra)]
    closed = _close(lines, through=20, day_end=20)
    assert closed["sums"][field] == 1 and f"{field}=1" in closed["faults"]
    assert closed["in_day"]["settles"] == 800


def test_a_difference_in_any_line_of_a_window_is_one_to_explain() -> None:
    lines = [_window(0, differing=1), _window(0, written=700), _window(10, record_missing=2, complete=False), _window(10)]
    closed = _close(lines, through=15)
    assert closed["sums"]["differing"] == 0 and closed["sums"]["record_missing"] == 0
    assert closed["explain"] == [
        {"window": "2026-12-19T10:30:00Z", "field": "differing", "most": 1},
        {"window": "2026-12-19T10:40:00Z", "field": "record_missing", "most": 2},
    ]
    assert closed["faults"] == ["2 differences in a line of a window to explain"]


def test_the_share_ready_in_time_is_of_full_records_and_fails_past_a_hundredth() -> None:
    # 200 timed in the day, of which 100 are short: 100 full ones. One of those late.
    lines = [
        _window(0, settles=100, short=100, short_load=100, short_timed=100, over_30s=3, short_over_30s=3),
        _window(10, settles=100, over_30s=1),
    ]
    closed = _close([*lines, _window(20, settles=0)], through=25, day_end=20)
    assert (closed["late"], closed["of"], closed["faults"]) == (1, 100, [])
    # One more, in a window past the day's end, counts against the day.
    late = _close([*lines, _window(20, settles=50, over_30s=1)], through=25, day_end=20)
    assert (late["late"], late["of"]) == (2, 100)
    assert late["faults"] == ["2 of 100 were ready after 30 seconds: more than a hundredth"]
    # A size's whole is given: the marked rows that the store counted.
    assert _close(lines, through=15, of=99)["faults"] == [
        "1 of 99 were ready after 30 seconds: more than a hundredth"
    ]
    assert _close(lines, through=15, of=0)["faults"] == ["nothing to take the share that was ready in time of"]


def test_a_short_record_that_is_not_the_load_generators_fails() -> None:
    lines = [_window(0, short=3, short_load=1, short_timed=3)]
    closed = _close(lines, through=5)
    assert closed["python_short"] == 2 and closed["faults"] == ["short is 2 more than short_load"]
    # But for those that a service named as too large to send whole.
    windows = close_off.read_windows(lines)
    ends = {"start": DAY, "through": _at(5)}
    assert close_off.close_windows(windows, **ends, too_large=1)["faults"] == [
        "short is 2 more than short_load, of which 1 were too large"]
    assert close_off.close_windows(windows, **ends, too_large=2)["faults"] == []
    with pytest.raises(close_off.Refused, match="Python sent 2 short"):
        close_off.close_windows(windows, **ends, too_large=3)


def test_other_lines_are_passed_over() -> None:
    short = "2026-12-19T10:40:03Z\t2026/12/19 10:40:03 fastpath record compare short: window_start=x lease_auth=y"
    assert _close(["", "2026-12-19T10:40:03Z\tfastpath: something else", short, _window(0)], through=5)["faults"] == []


@pytest.mark.parametrize("spoil", [
    lambda line: line[: line.index(" complete=")],                       # cut short
    lambda line: line + " complete=true",                                # something after its end
    lambda line: line + line.split("\t", 1)[1],                          # two written into one
    lambda line: line.split("\t", 1)[1],                                 # no time of its entry
    lambda line: "yesterday\t" + line.split("\t", 1)[1],
    lambda line: line.replace("settles=20", "settles=2O"),               # not a number
    lambda line: line.replace("settles=20", "settles=21"),               # counts that do not add up
    lambda line: line.replace("equal=20", "equal=19"),
    lambda line: line.replace("short_load=0", "short_load=1"),           # more of a part than of its whole
    lambda line: line.replace("window_start=2026-12-19T10:30:00Z", "window_start=2026-12-19T10:31:00Z"),
    lambda line: line.replace("window_end=2026-12-19T10:40:00Z", "window_end=2026-12-19T10:50:00Z"),
    lambda line: line.replace("window_start=2026-12-19T10:30:00Z", "window_start=2026-12-19T10:30:00+00:00"),
    lambda line: line.replace("complete=true", "complete=True"),
], ids=["cut", "tail", "joined", "no entry", "bad entry", "letter", "sum", "compared", "part", "off the tenth",
        "twenty minutes", "offset", "case"])
def test_a_line_that_is_not_whole_refuses_the_read(spoil: Any) -> None:
    good = _window(0)
    assert close_off.read_windows([good])
    with pytest.raises(close_off.Refused):
        close_off.read_windows([_window(10), spoil(good)])


def test_the_ends_of_a_close_off_are_checked() -> None:
    windows = close_off.read_windows([_window(0)])
    with pytest.raises(close_off.Refused):
        close_off.close_windows(windows, start=_at(10), through=_at(0))
    with pytest.raises(close_off.Refused):
        close_off.close_windows(windows, start=_at(0), through=_at(5), day_end=_at(10))
    for bad in ("2026-12-19 10:30:00Z", "2026-12-19T10:30:00+00:00", "2026-13-19T10:30:00Z", "2026-12-19T10:30Z"):
        with pytest.raises(close_off.Refused):
            close_off.instant(bad)


# --- the routers' totals of the settles that were held back ---

S, E = _at(0), _at(720)
HEAD = "INFO trusted_router.services.shape_counts metric=settle_held_back "


def _totals(process: str, minutes: float, count: int | None, *, last: bool = False) -> str:
    at_ms = int((DAY + dt.timedelta(minutes=minutes)).timestamp() * 1000)
    totals = {} if count is None else {"step=8": count}
    return f"{HEAD}process={process} last={int(last)} at_ms={at_ms} totals={json.dumps(totals, separators=(',', ':'))}"


A, B, C = "a" * 16, "b" * 16, "c" * 16


def _held(lines: list[str], **options: Any) -> dict[str, Any]:
    return close_off.close_held_back(close_off.read_held_back(lines), start=S, end=E, **options)


def test_the_reader_takes_the_routers_line_as_the_router_writes_it(monkeypatch: pytest.MonkeyPatch) -> None:
    written: list[str] = []
    monkeypatch.setattr(shape_counts, "emit", lambda text: written.append(text) or len(text))
    monkeypatch.setattr(shape_counts.time, "time_ns", lambda: 1_788_307_200_123_456_789)
    held = shape_counts.HELD_BACK
    assert held.metric == "settle_held_back"
    held.on = True
    held.flush()
    held.add("step=8")
    held.add("step=8")
    shape_counts.last_lines()  # the flusher is stopped in a test, so this writes nothing
    held.flush()
    assert len(written) == 2 and all(line.endswith("\n") for line in written)
    (process, lines), = close_off.read_held_back(written).items()
    assert process == shape_counts.PROCESS
    # Two lines of one millisecond are in the order that their totals grew in.
    assert lines == [(1_788_307_200_123, False, {}), (1_788_307_200_123, True, {"step=8": 2})]


def test_a_spans_count_is_each_processs_last_line_less_its_first() -> None:
    lines = [
        _totals(A, -1, 4), _totals(A, 0, 5), _totals(A, 300, 9), _totals(A, 719, 12), _totals(A, 720, 20),
        # Started within the span: its first line has what it counted before it, which is left out.
        _totals(B, 100.5, 2), _totals(B, 101.5, 2), _totals(B, 102.5, 6, last=True),
        # One line in the span is no difference; nor is a process that counted nothing.
        _totals(C, 50, 30),
        _totals("d" * 16, 10, None), _totals("d" * 16, 11, None),
    ]
    closed = _held(lines)
    assert closed["held_back_at_least"] == (12 - 5) + (6 - 2)
    assert (closed["processes"], closed["counted_processes"]) == (4, 3)
    assert closed["compared_at_least"] == 11 and closed["faults"] == []
    # A line read twice is one, and their order in the read is nothing.
    assert _held([*reversed(lines), *lines])["held_back_at_least"] == 11
    # A line that the read lost only lowers the sum: in the middle not at all.
    for lost in range(len(lines)):
        fewer = _held(lines[:lost] + lines[lost + 1:])["held_back_at_least"]
        assert fewer <= 11, lost
    assert _held([line for line in lines if line != _totals(A, 300, 9)])["held_back_at_least"] == 11


def test_ten_are_needed_after_the_short_ones_are_taken_off() -> None:
    lines = [_totals(A, 1, 0), _totals(A, 700, 11)]
    assert _held(lines)["faults"] == []
    # A record too large to send whole is not compared: each such, whosever it was, is taken off.
    closed = _held(lines, short=2)
    assert closed["compared_at_least"] == 9
    assert closed["faults"] == ["9 held back and compared at least, of 10 needed"]
    assert _held(lines, short=2, need=9)["faults"] == []
    assert _held([])["faults"] == ["0 held back and compared at least, of 10 needed"]


@pytest.mark.parametrize("line", [
    _totals(A, 5, 3)[:-1],                                              # cut short
    _totals(A, 5, 3) + " ",                                             # something after its end
    _totals(A, 5, 3) + _totals(A, 6, 3),                                # two written into one
    "x" + _totals(A, 5, 3),
    _totals("A" * 16, 5, 3),                                            # not a process's name
    _totals("a" * 15, 5, 3),
    _totals(A, 5, 3).replace("last=0", "last=2"),
    _totals(A, 5, 3).replace('{"step=8":3}', '{"step=8":-3}'),
    _totals(A, 5, 3).replace('{"step=8":3}', '{"step=8":3.0}'),
    _totals(A, 5, 3).replace('{"step=8":3}', '{"step=8":true}'),
    _totals(A, 5, 3).replace('{"step=8":3}', '{"step=8":"3"}'),
    _totals(A, 5, 3).replace('{"step=8":3}', '{"step=8":3'),
    _totals(A, 5, 3).replace("at_ms=", "at_ms=-"),
], ids=["cut", "tail", "joined", "head", "upper", "short name", "last", "negative", "float", "bool", "text", "brace",
        "time"])
def test_a_totals_line_that_is_not_whole_refuses_the_read(line: str) -> None:
    with pytest.raises(close_off.Refused):
        close_off.read_held_back([_totals(B, 5, 1), line])


def test_totals_that_fall_or_differ_at_one_time_refuse_the_read() -> None:
    with pytest.raises(close_off.Refused, match="fall"):
        close_off.read_held_back([_totals(A, 5, 3), _totals(A, 6, 2)])
    with pytest.raises(close_off.Refused, match="fall"):
        close_off.read_held_back([_totals(A, 5, 3), _totals(A, 6, None)])
    with pytest.raises(close_off.Refused, match="fall"):
        close_off.read_held_back([
            f"{HEAD}process={A} last=0 at_ms=5 totals=" + '{"step=8":3,"step=11":1}',
            f"{HEAD}process={A} last=0 at_ms=5 totals=" + '{"step=8":2,"step=11":2}',
        ])
    with pytest.raises(close_off.Refused):
        close_off.close_held_back({}, start=E, end=S)


def test_the_command_says_what_it_read_and_how_it_ended(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    windows = tmp_path / "windows.txt"
    windows.write_text("\n".join([_window(0), _window(10), ""]), encoding="utf-8")
    ends = ["--from", _z(DAY), "--through", _z(_at(15))]
    assert close_off.main(["windows", *ends, str(windows)]) == 0
    assert json.loads(capsys.readouterr().out)["sums"]["compared"] == 40
    # A read that was made and does not pass is 1, and says why.
    assert close_off.main(["windows", "--from", _z(DAY), "--through", _z(_at(25)), str(windows)]) == 1
    assert json.loads(capsys.readouterr().out)["missing"] == ["2026-12-19T10:50:00Z"]
    assert close_off.main(["windows", *ends, "--of", "0", str(windows)]) == 1
    assert close_off.main(["windows", *ends, "--too-large", "1", str(windows)]) == 2
    capsys.readouterr()
    # One that cannot be read is 2, and nothing is summed.
    windows.write_text(_window(0)[:-5] + "\n", encoding="utf-8")
    assert close_off.main(["windows", *ends, str(windows)]) == 2
    refused = capsys.readouterr()
    assert refused.out == "" and refused.err.startswith("refused: line 1")
    assert close_off.main(["windows", *ends, str(tmp_path / "none.txt")]) == 2
    assert close_off.main(["windows", "--from", "soon", "--through", _z(_at(15)), str(windows)]) == 2
    capsys.readouterr()

    totals = tmp_path / "totals.txt"
    totals.write_text("\n".join([_totals(A, 1, 0), _totals(A, 700, 11), ""]), encoding="utf-8")
    span = ["--from", _z(S), "--to", _z(E)]
    assert close_off.main(["held-back", *span, str(totals)]) == 0
    assert json.loads(capsys.readouterr().out)["compared_at_least"] == 11
    assert close_off.main(["held-back", *span, "--short", "2", str(totals)]) == 1
    assert json.loads(capsys.readouterr().out)["faults"] == ["9 held back and compared at least, of 10 needed"]
    with pytest.raises(SystemExit):
        close_off.main(["held-back", *span, "--short", "-1", str(totals)])


def test_the_runbook_runs_the_reader_with_arguments_that_it_takes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Each command of the deploy runbook that runs this reader, a size's
    and a day's, is one that it parses: an argument that it has not would end
    a close-off at its last step."""
    import shlex

    runbook = (Path(__file__).resolve().parents[1] / "docs" / "runbooks" / "fastpath-deploy.md").read_text(encoding="utf-8")
    commands = re.findall(r"python3 scripts/fastpath/close_off\.py ((?:[^\n]*\\\n)*[^\n]*)", runbook)
    assert sorted(command.split()[0] for command in commands) == ["held-back", "windows"]
    empty = tmp_path / "lines.txt"
    empty.write_text("", encoding="utf-8")
    for command in commands:
        words = shlex.split(command.replace("\\\n", " "))
        assert words[-1].endswith(".txt"), words
        # Parsed, and then failed or refused for a file with no line in it:
        # never argparse's exit, which raises.
        assert close_off.main([*words[:-1], str(empty)]) in (1, 2), words
        assert "usage:" not in capsys.readouterr().err
    # The size's form, which the runbook describes in words.
    assert "`--of N` goes in place of" in " ".join(runbook.split())
    assert close_off.main(["windows", "--from", "2026-12-20T12:00:00Z", "--through", "2026-12-21T12:31:00Z", "--of", "1000",
                           "--too-large", "0", str(empty)]) in (1, 2)
