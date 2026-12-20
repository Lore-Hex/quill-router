"""scripts/fastpath/close_off.py: what closes off a counted day, or a size of a
step, read out of lines taken from the logs
(docs/design/fast-admission-terminals.md, section 8, step 7 and section 8.1).

The reader is held to the writers' own formats: the record comparer's line
(fastpath/internal/auditor/compare.go), the routers' totals
(services/shape_counts.py), and the answers of gcloud and of Cloud Monitoring as
they were read from production. No test here waits or reads a clock.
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
    # A late one has a time as long, as the comparer's own line has.
    if "max_ms" not in counts:
        fields["max_ms"] = 120_001 if fields["over_2m"] else 30_000 if fields["over_30s"] else 0
    start = _at(minutes)
    wrote = start + dt.timedelta(minutes=10, seconds=written)
    line = (
        f"fastpath record compare: window_start={_z(start)} window_end={_z(start + dt.timedelta(minutes=10))} "
        + " ".join(f"{name}={fields[name]}" for name in close_off.COUNTS)
        + f" complete={'true' if complete else 'false'}"
    )
    stamp = entry or wrote.strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"
    return f"{stamp}\t{wrote.strftime('%Y/%m/%d %H:%M:%S')} {line}"


def _close(lines: list[str], *, through: int, of: int = 20, **options: Any) -> dict[str, Any]:
    """A size's close-off, of twenty marked rows unless it says."""
    return close_off.close_windows(close_off.read_windows(lines), start=DAY, through=_at(through), of=of, **options)


def _day(*others: str, through: int = 1445, each: int = 10, **first: int) -> dict[str, Any]:
    """A day's close-off: its 144 windows of `each` settles, the first as said, and
    what is given beside them."""
    first.setdefault("settles", each)
    lines = [_window(0, **first), *(_window(minutes, settles=each) for minutes in range(10, 1440, 10))]
    return close_off.close_windows(
        close_off.read_windows([*lines, *others]), start=DAY, through=_at(through), day_end=_at(1440))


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
    # The parts that the reader holds each line to are the ones the comparer
    # counts so: a short one that is timed, and a timed one that is late.
    count = source[source.index("func (w *compareWindow) count("):]
    assert "w.short++\n" in count and "w.shortLoad++" in count
    assert re.search(r"if s\.timed \{\s*w\.shortTimed\+\+\s*if s\.lag >= lateWarn \{\s*w\.shortLate\+\+", count)


def test_a_day_is_summed_by_each_windows_last_complete_line() -> None:
    # A node that took the key read a window again: it counts once, by the later
    # line, wherever in the read that line is. And the windows on to the
    # close-off's read: the next day's settles.
    closed = _day(_window(20, settles=13, written=900), _window(1440, settles=7), _window(1450, settles=9), through=1455)
    assert closed["windows"] == 146 and closed["missing"] == [] and closed["faults"] == []
    assert closed["from"] == "2026-12-19T10:30:00Z" and closed["through"] == "2026-12-20T10:40:00Z"
    assert closed["sums"]["settles"] == 1443 + 16
    # What there is, is of the twenty-four hours' windows alone.
    assert closed["in_day"] == {"settles": 1443, "compared": 1443, "timed": 1443, "short_timed": 0}
    assert closed["of"] == 1443 and closed["late"] == 0


def test_a_day_is_twenty_four_hours_of_whole_windows_and_has_a_thousand_compared() -> None:
    """Section 8.1: a gate's day compared a thousand. Nothing from outside the
    day is counted as of it, so its ends are the starts of windows, a day apart."""
    assert _day(_window(1440), each=7)["faults"] == []
    few = _day(_window(1440, settles=500), each=6)
    assert few["in_day"]["compared"] == 864
    assert few["faults"] == ["864 were compared in the day, of 1000 needed"]
    windows = close_off.read_windows([_window(minutes) for minutes in range(0, 1450, 10)])
    for start, end in ((0, 1430), (0, 1450), (0, 10), (2, 1442), (10, 1440)):
        with pytest.raises(close_off.Refused):
            close_off.close_windows(windows, start=_at(start), through=_at(1445), day_end=_at(end))
    with pytest.raises(close_off.Refused, match="before --day-end"):
        close_off.close_windows(windows, start=DAY, through=_at(1439), day_end=_at(1440))


def test_a_size_has_as_many_compared_as_were_written_and_the_hundredths_ten() -> None:
    """A size's whole is the marked rows that the store counted. The windows
    have each of them, and the ten of the hundredth beside them."""
    lines = [_window(0, settles=600), _window(10, settles=410)]
    assert _close(lines, through=15, of=1000)["faults"] == []
    assert _close(lines, through=15, of=1001)["faults"] == [
        "1010 were compared, fewer than the 1001 written and the 10 of the hundredth"]
    quiet = [_window(0, settles=0), _window(10, settles=0)]
    assert _close(quiet, through=15, of=1000)["faults"] == [
        "0 were compared, fewer than the 1000 written and the 10 of the hundredth"]
    # One that Python sent short was not compared.
    short = [_window(0, settles=600), _window(10, settles=410, short=1, short_timed=1)]
    assert "1009 were compared, fewer than the 1000 written and the 10 of the hundredth" in _close(
        short, through=15, of=1000, too_large=1)["faults"]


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
    closed = _day(_window(1440, **{field: 1}, **extra))
    assert closed["sums"][field] == 1 and f"{field}=1" in closed["faults"]
    assert closed["in_day"]["settles"] == 1440


def test_a_difference_in_any_line_of_a_window_is_one_to_explain() -> None:
    lines = [
        _window(0, differing=1), _window(0, written=700),
        _window(10, record_missing=2, complete=False, written=1), _window(10),
    ]
    closed = _close(lines, through=15)
    assert closed["sums"]["differing"] == 0 and closed["sums"]["record_missing"] == 0
    assert closed["explain"] == [
        {"window": "2026-12-19T10:30:00Z", "field": "differing", "most": 1},
        {"window": "2026-12-19T10:40:00Z", "field": "record_missing", "most": 2},
    ]
    assert closed["faults"] == ["2 differences in a line of a window to explain"]


def test_the_share_ready_in_time_is_of_full_records_and_fails_past_a_hundredth() -> None:
    # 1,530 timed in the day, of which 5 are short: 1,525 full ones, 15 of them late.
    first = {"settles": 100, "short": 5, "short_load": 5, "short_timed": 5, "over_30s": 18, "short_over_30s": 3}
    closed = _day(_window(1440, settles=0), **first)
    assert (closed["late"], closed["of"], closed["faults"]) == (15, 1525, [])
    # One more, in a window past the day's end, counts against the day.
    late = _day(_window(1440, settles=50, over_30s=1), **first)
    assert (late["late"], late["of"]) == (16, 1525)
    assert late["faults"] == ["16 of 1525 were ready after 30 seconds: more than a hundredth"]
    # A size's whole is given: the marked rows that the store counted.
    lines = [_window(0, settles=100), _window(10, settles=100, over_30s=1)]
    assert _close(lines, through=15, of=100)["faults"] == []
    assert _close(lines, through=15, of=99)["faults"] == [
        "1 of 99 were ready after 30 seconds: more than a hundredth"
    ]
    assert _close(lines, through=15, of=0)["faults"] == ["nothing to take the share that was ready in time of"]


def test_a_short_record_that_is_not_the_load_generators_fails() -> None:
    lines = [_window(0, short=3, short_load=1, short_timed=3), _window(10)]
    closed = _close(lines, through=15)
    assert closed["python_short"] == 2 and closed["faults"] == ["short is 2 more than short_load"]
    # But for those that a service named as too large to send whole.
    assert _close(lines, through=15, too_large=1)["faults"] == [
        "short is 2 more than short_load, of which 1 were too large"]
    assert _close(lines, through=15, too_large=2)["faults"] == []
    with pytest.raises(close_off.Refused, match="Python sent 2 short"):
        _close(lines, through=15, too_large=3)


def test_other_lines_are_passed_over() -> None:
    short = "2026-12-19T10:40:03Z\t2026/12/19 10:40:03 fastpath record compare short: window_start=x lease_auth=y"
    lines = ["", "2026-12-19T10:40:03Z\tfastpath: something else", short, _window(0), _window(10)]
    assert _close(lines, through=15)["faults"] == []


@pytest.mark.parametrize("spoil", [
    lambda line: line[: line.index(" complete=")],                       # cut short
    lambda line: line + " complete=true",                                # something after its end
    lambda line: line + line.split("\t", 1)[1],                          # two written into one
    lambda line: line.split("\t", 1)[1],                                 # no time of its entry
    lambda line: "yesterday\t" + line.split("\t", 1)[1],
    lambda line: "2026-13-19T10:40:03Z\t" + line.split("\t", 1)[1],      # an entry's time that is none
    lambda line: "2026-12-19T10:61:03.5Z\t" + line.split("\t", 1)[1],
    lambda line: line.replace("settles=20", "settles=2O"),               # not a number
    lambda line: line.replace("settles=20", "settles=21"),               # counts that do not add up
    lambda line: line.replace("equal=20", "equal=19"),
    lambda line: line.replace("short_load=0", "short_load=1"),           # more of a part than of its whole
    lambda line: line.replace("short_timed=0", "short_timed=1"),
    lambda line: line.replace("short_timed=0 short_over_30s=0", "short_timed=0 short_over_30s=1"),
    lambda line: line.replace(" over_30s=0", " over_30s=21").replace("max_ms=0", "max_ms=40000"),
    lambda line: line.replace("over_2m=0", "over_2m=1"),
    lambda line: line.replace("p99_ms=0", "p99_ms=5"),
    lambda line: line.replace(" over_30s=0", " over_30s=1"),             # a late one, and no time as long
    lambda line: line.replace(" over_30s=0 over_2m=0", " over_30s=1 over_2m=1").replace("max_ms=0", "max_ms=120000"),
    lambda line: line.replace("window_start=2026-12-19T10:30:00Z", "window_start=2026-12-19T10:31:00Z"),
    lambda line: line.replace("window_end=2026-12-19T10:40:00Z", "window_end=2026-12-19T10:50:00Z"),
    lambda line: line.replace("window_start=2026-12-19T10:30:00Z", "window_start=2026-12-19T10:30:00+00:00"),
    lambda line: line.replace("complete=true", "complete=True"),
], ids=["cut", "tail", "joined", "no entry", "bad entry", "month 13", "minute 61", "letter", "sum", "compared", "load part",
        "short timed", "short late", "late of timed", "two minutes of late", "p99 of max", "late and quick",
        "two minutes and quick", "off the tenth", "twenty minutes", "offset", "case"])
def test_a_line_that_is_not_whole_refuses_the_read(spoil: Any) -> None:
    good = _window(0)
    assert close_off.read_windows([good])
    assert spoil(good) != good
    with pytest.raises(close_off.Refused):
        close_off.read_windows([_window(10), spoil(good)])


def test_a_summary_that_cannot_be_is_refused_before_anything_is_summed() -> None:
    """With `short=0` and eleven short ones timed and late, every late settle
    would be taken off as a short one's, though there is no short one."""
    line = _window(0, settles=1010, over_30s=11).replace("short_timed=0 short_over_30s=0", "short_timed=11 short_over_30s=11")
    with pytest.raises(close_off.Refused, match="more short_timed than short"):
        close_off.read_windows([line])
    # As the comparer writes it, the eleven are late, of a thousand: too many.
    assert _close([_window(0, settles=1010, over_30s=11)], through=5, of=1000)["faults"] == [
        "11 of 1000 were ready after 30 seconds: more than a hundredth"]


def test_two_lines_of_one_window_and_one_time_are_one_or_refused() -> None:
    at = "2026-12-19T10:40:03.5Z"
    twice = [_window(0, entry=at), _window(0, entry=at), _window(10)]
    assert _close(twice, through=15)["sums"]["settles"] == 40
    # The same instant written with more digits is the same.
    assert len(close_off.read_windows([_window(0, entry=at), _window(0, entry="2026-12-19T10:40:03.500000Z")])[DAY]) == 1
    # Two that differ have no order: which is the last cannot be said.
    for other in (_window(0, entry=at, differing=1), _window(0, entry=at, complete=False)):
        with pytest.raises(close_off.Refused, match="one time that differ"):
            close_off.read_windows([_window(0, entry=at), other])


def test_the_ends_of_a_close_off_are_checked() -> None:
    windows = close_off.read_windows([_window(0)])
    ends: dict[str, Any] = {"start": DAY, "through": _at(5)}
    assert close_off.close_windows(windows, **ends, of=10)["faults"] == []
    # A day or a size, and not both: one with neither has nothing to pass by.
    with pytest.raises(close_off.Refused, match="one of --day-end"):
        close_off.close_windows(windows, **ends)
    with pytest.raises(close_off.Refused, match="one of --day-end"):
        close_off.close_windows(windows, **ends, of=10, day_end=_at(1440))
    with pytest.raises(close_off.Refused, match="before --from"):
        close_off.close_windows(windows, start=_at(10), through=_at(0), of=10)
    # A size's start is a window's: one that began within a window would be
    # given the whole of it.
    with pytest.raises(close_off.Refused, match="start of a window"):
        close_off.close_windows(windows, start=_at(2), through=_at(5), of=10)
    for bad in ("2026-12-19 10:30:00Z", "2026-12-19T10:30:00+00:00", "2026-13-19T10:30:00Z", "2026-12-19T10:30Z"):
        with pytest.raises(close_off.Refused):
            close_off.instant(bad)


# --- the routers' totals of the settles that were held back ---

S, E = _at(0), _at(720)
HEAD = "INFO trusted_router.services.shape_counts metric=settle_held_back "


def _hour(hours: int) -> str:
    """The name of the hour that begins `hours` after 10:00 of the day."""
    return f"step=8 admitted={dt.datetime(2026, 12, 19, 10, tzinfo=dt.UTC) + dt.timedelta(hours=hours):%Y-%m-%dT%H}"


def _totals(process: str, minutes: float, counts: dict[int, int] | None = None, *, last: bool = False) -> str:
    """A process's line `minutes` into the size, with its counts by the hour after 10:00."""
    at_ms = int((DAY + dt.timedelta(minutes=minutes)).timestamp() * 1000)
    totals = {_hour(hours): count for hours, count in (counts or {}).items()}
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
    held.add(_hour(1))
    held.add(_hour(1))
    shape_counts.last_lines()  # the flusher is stopped in a test, so this writes nothing
    held.flush()
    assert len(written) == 2 and all(line.endswith("\n") for line in written)
    (process, lines), = close_off.read_held_back(written).items()
    assert process == shape_counts.PROCESS
    # Two lines of one millisecond are in the order that their totals grew in.
    assert lines == [(1_788_307_200_123, {}), (1_788_307_200_123, {_hour(1): 2})]


def test_a_sizes_count_is_each_processs_last_line_before_its_end_and_the_hours_after_its_start() -> None:
    """A settle is counted by the hour in which its request was admitted. One
    that was admitted before the size began may have been compared in a window
    before it, however late it was written, so its hour is left out; and a
    router's clock may be minutes off, so the hours begin ten minutes or more
    after the size does."""
    assert (S, E) == (dt.datetime(2026, 12, 19, 10, 30, tzinfo=dt.UTC), dt.datetime(2026, 12, 19, 22, 30, tzinfo=dt.UTC))
    lines = [
        # Hour 0 is 10:00, in which the size began: left out. 11:00 to 22:00 count.
        _totals(A, 5, {0: 40}), _totals(A, 300, {0: 41, 1: 3, 4: 2}), _totals(A, 719, {0: 41, 1: 3, 4: 2, 12: 2}),
        # A line at the end or after it may have what was written after the end.
        _totals(A, 720, {0: 41, 1: 3, 4: 2, 12: 9}), _totals(A, 800, {0: 41, 1: 3, 4: 2, 12: 9, 13: 5}),
        # Started within the size; its one line is enough, since its totals are from its start.
        _totals(B, 102.5, {2: 4}, last=True),
        # An hour that begins at the end or after it: no request was admitted in it before the end.
        _totals(C, 700, {5: 1, 13: 30}),
        _totals("d" * 16, 10), _totals("d" * 16, 11),
    ]
    closed = _held(lines)
    assert closed["hours_from"] == "2026-12-19T11:00:00Z"
    assert closed["held_back_at_least"] == (3 + 2 + 2) + 4 + 1
    assert (closed["processes"], closed["counted_processes"]) == (4, 4)
    assert closed["compared_at_least"] == 12 and closed["faults"] == []
    # A line read twice is one, and their order in the read is nothing.
    assert _held([*reversed(lines), *lines])["held_back_at_least"] == 12
    # A line that the read lost only lowers the sum.
    for lost in range(len(lines)):
        assert _held(lines[:lost] + lines[lost + 1:])["held_back_at_least"] <= 12, lost
    assert _held([line for line in lines if line != _totals(A, 300, {0: 41, 1: 3, 4: 2})])["held_back_at_least"] == 12


@pytest.mark.parametrize(("start", "first"), [
    (0, "2026-12-19T11:00:00Z"),     # 10:30: the hour of 11:00 began half an hour after it
    (20, "2026-12-19T11:00:00Z"),    # 10:50: ten minutes after it, exactly
    (30, "2026-12-19T12:00:00Z"),    # 11:00: the hour that began with the size is not one after it
    (-30, "2026-12-19T11:00:00Z"),   # 10:00
    (-40, "2026-12-19T10:00:00Z"),   # 09:50
])
def test_the_hours_that_count_begin_ten_minutes_or_more_after_the_size(start: int, first: str) -> None:
    closed = close_off.close_held_back({}, start=_at(start), end=_at(start + 720))
    assert closed["hours_from"] == first
    with pytest.raises(close_off.Refused, match="start of a window"):
        close_off.close_held_back({}, start=_at(start + 1), end=_at(start + 720))


def test_ten_are_needed_after_the_short_ones_are_taken_off() -> None:
    lines = [_totals(A, 700, {1: 11})]
    assert _held(lines)["faults"] == []
    # A record too large to send whole is not compared: each such, whosever it was, is taken off.
    closed = _held(lines, short=2)
    assert closed["compared_at_least"] == 9
    assert closed["faults"] == ["9 held back and compared at least, of 10 needed"]
    assert _held(lines, short=2, need=9)["faults"] == []
    assert _held([])["faults"] == ["0 held back and compared at least, of 10 needed"]
    # Ten of the hour in which the size began are none.
    assert _held([_totals(A, 700, {0: 10})])["faults"] == ["0 held back and compared at least, of 10 needed"]


ONE = '{"' + _hour(1) + '":3}'


@pytest.mark.parametrize("line", [
    _totals(A, 5, {1: 3})[:-1],                                         # cut short
    _totals(A, 5, {1: 3}) + " ",                                        # something after its end
    _totals(A, 5, {1: 3}) + _totals(A, 6, {1: 3}),                      # two written into one
    "x" + _totals(A, 5, {1: 3}),
    _totals("A" * 16, 5, {1: 3}),                                       # not a process's name
    _totals("a" * 15, 5, {1: 3}),
    _totals(A, 5, {1: 3}).replace("last=0", "last=2"),
    _totals(A, 5, {1: 3}).replace(ONE, ONE.replace(":3", ":-3")),
    _totals(A, 5, {1: 3}).replace(ONE, ONE.replace(":3", ":3.0")),
    _totals(A, 5, {1: 3}).replace(ONE, ONE.replace(":3", ":true")),
    _totals(A, 5, {1: 3}).replace(ONE, ONE.replace(":3", ':"3"')),
    _totals(A, 5, {1: 3}).replace(ONE, ONE[:-1]),
    _totals(A, 5, {1: 3}).replace("at_ms=", "at_ms=-"),
    _totals(A, 5, {1: 3}).replace(ONE, '{"step=8":3}'),                 # no hour
    _totals(A, 5, {1: 3}).replace(ONE, '{"step=11 admitted=2026-12-19T11":3}'),
    _totals(A, 5, {1: 3}).replace(ONE, '{"step=8 admitted=2026-12-19T24":3}'),
    _totals(A, 5, {1: 3}).replace(ONE, '{"step=8 admitted=2026-12-19T11:00":3}'),
    _totals(A, 5, {1: 3}).replace(ONE, ONE[:-1] + "," + ONE[1:]),       # an hour named twice
], ids=["cut", "tail", "joined", "head", "upper", "short name", "last", "negative", "float", "bool", "text", "brace",
        "time", "no hour", "another step", "hour 24", "minutes", "twice"])
def test_a_totals_line_that_is_not_whole_refuses_the_read(line: str) -> None:
    assert close_off.read_held_back([_totals(B, 5, {1: 1}), _totals(A, 5, {1: 3})])
    with pytest.raises(close_off.Refused):
        close_off.read_held_back([_totals(B, 5, {1: 1}), line])


def test_totals_that_fall_refuse_the_read_and_an_hour_long_ago_may_go() -> None:
    with pytest.raises(close_off.Refused, match="fall"):
        close_off.read_held_back([_totals(A, 5, {1: 3}), _totals(A, 6, {1: 2})])
    with pytest.raises(close_off.Refused, match="fall"):
        close_off.read_held_back([_totals(A, 5, {1: 3}), _totals(A, 6)])
    with pytest.raises(close_off.Refused, match="fall"):
        close_off.read_held_back([_totals(A, 5, {1: 3, 2: 1}), _totals(A, 5, {1: 2, 2: 2})])
    # A process keeps its last hours only: the first may go, and no other.
    kept = [_totals(A, 5, {1: 3, 2: 1, 3: 1}), _totals(A, 6, {2: 1, 3: 2, 4: 1})]
    assert _held(kept)["held_back_at_least"] == 4
    with pytest.raises(close_off.Refused, match="fall"):
        close_off.read_held_back([_totals(A, 5, {1: 3, 2: 1, 3: 1}), _totals(A, 6, {1: 3, 3: 2, 4: 1})])
    with pytest.raises(close_off.Refused):
        close_off.close_held_back({}, start=E, end=S)


def test_a_process_keeps_the_hours_that_a_size_reads_and_its_line_stays_small(monkeypatch: pytest.MonkeyPatch) -> None:
    """The totals are by the hour, so a process that lives long would write a
    line that grows. It keeps its last two days of hours, which is more than a
    size lasts, and the line stays under the limit of one write."""
    written: list[str] = []
    monkeypatch.setattr(shape_counts, "emit", lambda text: written.append(text) or len(text))
    held = shape_counts.HELD_BACK
    assert held.keep == shape_counts.HELD_BACK_HOURS == 48
    for hours in range(100):
        for _ in range(3):
            held.add(_hour(hours))
    # One of long ago, written late, is not kept in place of a later one.
    held.add(_hour(-500))
    assert sorted(held.totals()) == [_hour(hours) for hours in range(52, 100)]
    assert set(held.totals().values()) == {3}
    for name in held.totals():
        held._totals[name] = 999_999_999
    held.flush()
    assert len(written[-1].encode()) < shape_counts.LINE_BYTES
    assert close_off.read_held_back(written)


# --- the close-off's read of the store, and the auditor's backlog ---

FIELDS = [{"name": name, "type": {"code": "INT64" if name == "commit_version" else "STRING"}} for name in close_off.READ_FIELDS]


def _read(*rows: list[Any], **changes: Any) -> str:
    """The read's answer as gcloud prints it with --format=json. With no row it has no `rows`."""
    answer: dict[str, Any] = {"metadata": {"rowType": {"fields": FIELDS}, "transaction": {}, "undeclaredParameters": {}}}
    if rows:
        answer["rows"] = list(rows)
    return json.dumps({**answer, **changes}, indent=2)


def _waits(lease: str, version: int) -> list[Any]:
    return ["waiting", "workspace-1", lease, None, str(version)]


def _undecided(lease: str) -> list[Any]:
    return ["undecided", "workspace-1", lease, "gwa-1", None]


def _waiting(first: str, last: str) -> dict[str, Any]:
    return close_off.close_waiting(close_off.read_store(first, "the first read"), close_off.read_store(last, "the last read"))


def test_the_packs_of_the_first_read_have_all_been_done_by_the_last() -> None:
    first = _read(_waits("lease-1", 7), _waits("lease-1", 8), _waits("lease-2", 7))
    closed = _waiting(first, _read(_waits("lease-3", 1)))
    assert closed == {
        "first_undecided": 0, "first_waiting": 3, "last_undecided": 0, "last_waiting": 1, "still_waiting": 0, "faults": []}
    assert _waiting(_read(), _read())["faults"] == []
    # One of the first that waits yet: by its workspace, its lease and its version, all three.
    still = _waiting(first, _read(_waits("lease-1", 8), _waits("lease-2", 8)))
    assert still["still_waiting"] == 1
    assert still["faults"] == ["1 packs that waited in the first read wait in the last"]
    # A row of a drain log that is in no pack: the last read may have none, whatever the first had.
    assert _waiting(_read(_undecided("lease-1")), _read())["faults"] == []
    assert _waiting(_read(), _read(_undecided("lease-1"), _undecided("lease-2")))["faults"] == [
        "2 rows of a drain log from before the end are in no pack"]
    # And it prints no id.
    assert "lease" not in json.dumps(still) and "workspace-1" not in json.dumps(still)


@pytest.mark.parametrize("answer", [
    "",                                                                   # the read did not end
    _read(_waits("lease-1", 7))[:-20],
    "[]",
    json.dumps({"rows": [_waits("lease-1", 7)]}),                         # another statement's, or none
    _read(metadata={"rowType": {"fields": FIELDS[:4]}}),
    _read(metadata={"rowType": {"fields": [*FIELDS[1:], FIELDS[0]]}}),
    _read(rows={}),
    _read(["waiting", "workspace-1", "lease-1", None]),
    _read(["done", "workspace-1", "lease-1", None, "7"]),
    _read(["waiting", "", "lease-1", None, "7"]),
    _read(["waiting", "workspace-1", None, None, "7"]),
    _read(["waiting", "workspace-1", "lease-1", None, None]),
    _read(["waiting", "workspace-1", "lease-1", None, 7]),
    _read(["undecided", "workspace-1", "lease-1", None, None]),
    _read(_waits("lease-1", 7), _waits("lease-1", 7)),
    _read(_waits("lease-1", 7))[:-1] + ', "rows": []}',                   # a member named twice
], ids=["empty", "cut", "a list", "no columns", "four columns", "another order", "rows", "short row", "another kind",
        "no workspace", "no lease", "no version", "a number", "no authorization", "twice", "two rows members"])
def test_an_answer_of_the_store_that_is_not_whole_refuses_the_read(answer: str) -> None:
    with pytest.raises(close_off.Refused):
        close_off.read_store(answer, "the read")


def _ages(*samples: tuple[int, int | str], **changes: Any) -> dict[str, Any]:
    """Cloud Monitoring's answer for the auditor's oldest unacked message's age: one
    sample of (minutes after the end, seconds) each."""
    series = {
        "metric": {"type": "pubsub.googleapis.com/subscription/oldest_unacked_message_age"},
        "resource": {"type": "pubsub_subscription", "labels": {"project_id": "p", "subscription_id": "auditor"}},
        "metricKind": "GAUGE",
        "valueType": "INT64",
        "points": [
            {"interval": {"startTime": _z(E + dt.timedelta(minutes=after)), "endTime": _z(E + dt.timedelta(minutes=after))},
             "value": {"int64Value": str(age)}}
            for after, age in samples
        ],
    }
    return {"timeSeries": [{**series, **changes}], "unit": "s"}


def test_the_auditor_has_taken_what_there_was_at_the_end() -> None:
    """At some time T after E, the oldest message that waits is younger than
    the time from E to T: everything from before E has been taken."""
    closed = close_off.close_age(_ages((3, 200), (2, 119), (1, 60), (0, 0), (-1, 0)), end=E)
    assert closed == {
        "end": "2026-12-19T22:30:00Z", "samples": 5, "at": "2026-12-19T22:32:00Z", "age_seconds": 119,
        "since_end_seconds": 120, "faults": []}
    # One as old as the time since the end may be of the end's own instant.
    late = close_off.close_age(_ages((2, 120), (1, 61), (0, 0), (-5, 0)), end=E)
    assert late["faults"] == ["no sample after the end is less than the time since it"] and "at" not in late


@pytest.mark.parametrize("answer", [
    [],
    {},
    {"timeSeries": []},
    {**_ages((1, 0)), "nextPageToken": "x"},
    {**_ages((1, 0)), "executionErrors": [{"code": 3}]},
    {**_ages((1, 0)), "unreachable": ["projects/p"]},
    {"timeSeries": _ages((1, 0))["timeSeries"] * 2},
    _ages((1, 0), metric={"type": "pubsub.googleapis.com/subscription/num_undelivered_messages"}),
    _ages((1, 0), resource={"type": "pubsub_subscription", "labels": {"subscription_id": "stager"}}),
    _ages((1, 0), resource={"type": "pubsub_topic", "labels": {"subscription_id": "auditor"}}),
    _ages((1, 0), resource=None),
    _ages(),
    _ages((1, "1.5")),
    _ages((1, "-1")),
    _ages((1, 0), points=[{"interval": {"endTime": "soon"}, "value": {"int64Value": "0"}}]),
    _ages((1, 0), points=[{"interval": {"endTime": "2026-12-19T22:31:00Z"}, "value": {"doubleValue": 0.0}}]),
    _ages((1, 0), points=[{"value": {"int64Value": "0"}}]),
], ids=["a list", "nothing", "no series", "another page", "an error", "unreachable", "two series", "another metric",
        "another subscription", "another resource", "no resource", "no points", "a fraction", "negative", "no time",
        "no whole seconds", "no interval"])
def test_an_answer_of_the_monitor_that_is_not_whole_refuses_the_read(answer: Any) -> None:
    assert close_off.close_age(_ages((1, 0)), end=E)["faults"] == []
    with pytest.raises(close_off.Refused):
        close_off.close_age(answer, end=E)


def test_the_command_says_what_it_read_and_how_it_ended(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    windows = tmp_path / "windows.txt"
    windows.write_text("\n".join([_window(0), _window(10), ""]), encoding="utf-8")
    ends = ["--from", _z(DAY), "--through", _z(_at(15))]
    assert close_off.main(["windows", *ends, "--of", "30", str(windows)]) == 0
    assert json.loads(capsys.readouterr().out)["sums"]["compared"] == 40
    # A read that was made and does not pass is 1, and says why.
    assert close_off.main(["windows", "--from", _z(DAY), "--through", _z(_at(25)), "--of", "30", str(windows)]) == 1
    assert json.loads(capsys.readouterr().out)["missing"] == ["2026-12-19T10:50:00Z"]
    assert close_off.main(["windows", *ends, "--of", "0", str(windows)]) == 1
    assert close_off.main(["windows", *ends, "--of", "31", str(windows)]) == 1
    # One that cannot be read is 2, and nothing is summed.
    assert close_off.main(["windows", *ends, "--of", "30", "--too-large", "1", str(windows)]) == 2
    assert close_off.main(["windows", *ends, str(windows)]) == 2
    assert close_off.main(["windows", *ends, "--day-end", _z(_at(10)), str(windows)]) == 2
    capsys.readouterr()
    windows.write_text(_window(0)[:-5] + "\n", encoding="utf-8")
    assert close_off.main(["windows", *ends, "--of", "30", str(windows)]) == 2
    refused = capsys.readouterr()
    assert refused.out == "" and refused.err.startswith("refused: line 1")
    assert close_off.main(["windows", *ends, "--of", "30", str(tmp_path / "none.txt")]) == 2
    assert close_off.main(["windows", "--from", "soon", "--through", _z(_at(15)), "--of", "30", str(windows)]) == 2
    capsys.readouterr()

    totals = tmp_path / "totals.txt"
    totals.write_text("\n".join([_totals(A, 1), _totals(A, 700, {1: 11}), ""]), encoding="utf-8")
    span = ["--from", _z(S), "--to", _z(E)]
    assert close_off.main(["held-back", *span, str(totals)]) == 0
    assert json.loads(capsys.readouterr().out)["compared_at_least"] == 11
    assert close_off.main(["held-back", *span, "--short", "2", str(totals)]) == 1
    assert json.loads(capsys.readouterr().out)["faults"] == ["9 held back and compared at least, of 10 needed"]
    with pytest.raises(SystemExit):
        close_off.main(["held-back", *span, "--short", "-1", str(totals)])
    capsys.readouterr()

    first, last, age = tmp_path / "closeoff-1.json", tmp_path / "closeoff-2.json", tmp_path / "age.json"
    first.write_text(_read(_waits("lease-1", 7)), encoding="utf-8")
    last.write_text(_read(), encoding="utf-8")
    assert close_off.main(["waiting", str(first), str(last)]) == 0
    assert json.loads(capsys.readouterr().out)["first_waiting"] == 1
    assert close_off.main(["waiting", str(first), str(first)]) == 1
    assert close_off.main(["waiting", str(first), str(totals)]) == 2
    capsys.readouterr()
    age.write_text(json.dumps(_ages((2, 30))), encoding="utf-8")
    assert close_off.main(["age", "--end", _z(E), str(age)]) == 0
    assert json.loads(capsys.readouterr().out)["at"] == "2026-12-19T22:32:00Z"
    assert close_off.main(["age", "--end", _z(E + dt.timedelta(minutes=2)), str(age)]) == 1
    age.write_text(json.dumps(_ages((2, 30)))[:-1] + ', "unit": "s"}', encoding="utf-8")
    assert close_off.main(["age", "--end", _z(E), str(age)]) == 2
    assert "names a member twice" in capsys.readouterr().err


def test_the_runbook_runs_the_reader_with_arguments_that_it_takes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Each command of the deploy runbook that runs this reader, a size's
    and a day's, is one that it parses: an argument that it has not would end
    a close-off at its last step."""
    import shlex

    runbook = (ROOT / "docs" / "runbooks" / "fastpath-deploy.md").read_text(encoding="utf-8")
    commands = re.findall(r"python3 scripts/fastpath/close_off\.py ((?:[^\n]*\\\n)*[^\n]*)", runbook)
    assert sorted(command.split()[0] for command in commands) == ["age", "held-back", "waiting", "windows", "windows"]
    empty = tmp_path / "nothing"
    empty.write_text("", encoding="utf-8")
    for command in commands:
        words = shlex.split(command.replace("\\\n", " "))
        files = [i for i, word in enumerate(words) if word.endswith((".txt", ".json"))]
        assert files and files == list(range(len(words) - len(files), len(words))), words
        # Parsed, and then failed or refused for a file with nothing in it:
        # never argparse's exit, which raises.
        assert close_off.main([*words[: files[0]], *[str(empty)] * len(files)]) in (1, 2), words
        assert "usage:" not in capsys.readouterr().err
    # A day's and a size's: each of the two forms of `windows` is there.
    forms = sorted(("--day-end" in command, "--of" in command) for command in commands if command.startswith("windows"))
    assert forms == [(False, True), (True, False)]


def test_the_runbooks_reads_are_each_of_a_time_that_can_be_said() -> None:
    """What a size or a day is closed off by is read at times that the runbook
    states, and kept: a count read "now" is of rows written after the size's
    end too, and a list written over is no longer the one to hold a later to."""
    runbook = (ROOT / "docs" / "runbooks" / "fastpath-deploy.md").read_text(encoding="utf-8")
    blocks = re.findall(r"```bash\n(.*?)```", runbook, re.DOTALL)
    # The marked rows are counted as of the size's start and as of its end.
    counts = [block for block in blocks if "AS written" in block]
    assert len(counts) == 1 and re.search(r"--read-timestamp=\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", counts[0])
    assert "--strong" not in counts[0]
    flat = " ".join(runbook.split())
    assert "with S, and then E, in place of the time" in flat
    assert "The store keeps an instant for a day (`version_retention_period`)" in flat
    # The store's lists are each kept: the first is what every later one is held to.
    reads = [block for block in blocks if "> closeoff" in block]
    assert len(reads) == 1 and "> closeoff-1.json" in reads[0] and "closeoff.json" not in runbook
    assert "No file is written over" in flat
    # The auditor's backlog is read of its own metric and subscription, from the end on.
    ages = [block for block in blocks if "close_off.py age" in block]
    assert len(ages) == 1
    assert f'metric.type = "{close_off.AGE_METRIC}"' in ages[0]
    assert 'resource.labels.subscription_id = "auditor"' in ages[0]
    assert 'interval.startTime=$E' in ages[0] and '--end "$E" age.json' in ages[0]
    # The routers' totals are read by times of their own, not by how fresh a line is.
    held = [block for block in blocks if "close_off.py held-back" in block]
    assert len(held) == 1 and 'timestamp>="' in held[0] and 'timestamp<="' in held[0]
    assert "--freshness" not in held[0]
    # A short record is allowed only if a service named it as too large within the windows that count.
    assert "a short record that only it sent is named by nobody and cannot be allowed" in flat
    # A size's end is chosen, and the list stays until the size is closed off.
    assert "E is a later time that a person chooses, and is written down before anything is read" in flat
