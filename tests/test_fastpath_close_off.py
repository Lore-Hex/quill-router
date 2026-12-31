"""scripts/fastpath/close_off.py: what closes off a counted day, or a size of a
step, read out of lines taken from the logs
(docs/design/fast-admission-terminals.md, section 8, step 7 and section 8.1).

The reader is held to the writers' own formats: the record comparer's line
(fastpath/internal/auditor/compare.go), the routers' totals
(services/shape_counts.py), and the answers of gcloud and of Cloud Monitoring as
they were read from production. No test here waits or reads a clock.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import textwrap
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from scripts.fastpath import close_off, comparison_day
from trusted_router.services import fastpath_marks, shape_counts

ROOT = Path(__file__).resolve().parents[1]
DAY = dt.datetime(2026, 12, 19, 10, 30, tzinfo=dt.UTC)
ZERO = dict.fromkeys((name for name in close_off.COUNTS if name not in close_off.WORDS), 0)


def _at(minutes: int) -> dt.datetime:
    return DAY + dt.timedelta(minutes=minutes)


def _z(when: dt.datetime) -> str:
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


def _window(minutes: int, *, complete: bool = True, written: float = 3.5, entry: str | None = None, **counts: Any) -> str:
    """The comparer's line of the ten minutes that begin `minutes` into the day,
    as the logs give it: its entry's time, a tab, the node's line. `settles`
    full records that were all compared, equal and timed, but for what is said."""
    fields: dict[str, Any] = {**ZERO, "diff_fields": "none", "harmless_names": "none"}
    settles = counts.pop("settles", 20)
    fields.update(settles=settles, timed=settles - counts.get("untimed", 0), **counts)
    if "compared" not in counts:
        fields["compared"] = settles - fields["record_missing"] - fields["row_missing"] - fields["short"]
    if "equal" not in counts:
        fields["equal"] = fields["compared"] - fields["harmless"] - fields["differing"]
    # A late one has a time as long, as the comparer's own line has.
    if "max_ms" not in counts:
        fields["max_ms"] = 120_001 if fields["over_2m"] else 30_000 if fields["over_30s"] else 0
    if "p99_ms" not in counts and fields["timed"] > 0:
        timed = fields["timed"]
        target = (timed * 99 + 99) // 100
        if target == timed or timed - fields["over_2m"] < target:
            fields["p99_ms"] = fields["max_ms"]
        elif timed - fields["over_30s"] < target:
            fields["p99_ms"] = min(30_000, fields["max_ms"])
    if "diff_fields" not in counts and fields["differing"] > 0:
        fields["diff_fields"] = f"record.charge={fields['differing']}"
    if "harmless_names" not in counts and fields["harmless"] > 0:
        fields["harmless_names"] = f"{close_off.HARMLESS_NAME}={fields['harmless']}"
    start = _at(minutes)
    # The comparer reads a window ten minutes after its end.
    wrote = start + dt.timedelta(minutes=20, seconds=written)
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
    assert "lateWarn       = 30 * time.Second" in source
    assert "latePage       = 2 * time.Minute" in source
    assert "target := (h.count*99 + 99) / 100" in source
    # The comparer has one harmless name, so a second cannot be added without updating the reader.
    record_source = (ROOT / "fastpath" / "internal" / "auditor" / "compare_record.go").read_text(encoding="utf-8")
    assert re.findall(r'const\s+(Harmless\w+)\s*=\s*"([^"]+)"', record_source) == [
        ("HarmlessGenerationTime", close_off.HARMLESS_NAME)
    ]
    assert re.search(
        r'harmlessNames := "none"\s+if w\.harmless > 0 \{\s+'
        r'harmlessNames = fmt\.Sprintf\("%s=%d", HarmlessGenerationTime, w\.harmless\)\s+\}',
        source,
    )


def test_a_day_is_summed_by_each_windows_last_complete_line() -> None:
    # A node that took the key read a window again: it counts once, by the later
    # line, wherever in the read that line is. And the windows on to the
    # close-off's read: the next day's settles.
    closed = _day(
        _window(20, settles=10, harmless=2, written=900),
        _window(1440, settles=7),
        _window(1450, settles=9),
        through=1455,
    )
    assert closed["windows"] == 146 and closed["missing"] == [] and closed["faults"] == []
    assert closed["from"] == "2026-12-19T10:30:00Z" and closed["through"] == "2026-12-20T10:40:00Z"
    assert closed["sums"]["settles"] == 1440 + 16
    assert closed["sums"]["harmless"] == 2 and closed["sums"]["equal"] == 1440 + 16 - 2
    # What there is, is of the twenty-four hours' windows alone.
    assert closed["in_day"] == {"settles": 1440, "compared": 1440, "timed": 1440, "short_timed": 0}
    assert closed["hundredth_of"] == 1440 and closed["late"] == 0
    # Input order does not change which complete line is chosen.
    reordered = close_off.close_windows(
        close_off.read_windows([
            _window(20, settles=10, harmless=2, written=900),
            *(_window(minutes, settles=10) for minutes in range(0, 1440, 10)),
            _window(1440, settles=7),
            _window(1450, settles=9),
        ]),
        start=DAY,
        through=_at(1455),
        day_end=_at(1440),
    )
    assert reordered == closed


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
    """A size's whole is the count of marked rows that the store gave. The
    windows have as many compared as that and the hundredth's ten: a count,
    which pairs no row with a comparison."""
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
    assert closed["faults"] == ["explain has 2: each a window and a count that a line of it has above 0"]
    # What is counted is a window and a count, and not the settles: five that differed in one line are one.
    five = _close([_window(0, settles=30, differing=5), _window(0, settles=30, written=700)], through=5)
    assert five["explain"] == [{"window": "2026-12-19T10:30:00Z", "field": "differing", "most": 5}]
    assert five["faults"] == ["explain has 1: each a window and a count that a line of it has above 0"]


def test_the_windows_late_are_held_to_a_hundredth_of_the_whole() -> None:
    # 1,530 timed in the day, of which 5 are short: 1,525 full ones, 15 of them late.
    first = {"settles": 100, "short": 5, "short_load": 5, "short_timed": 5, "over_30s": 18, "short_over_30s": 3}
    closed = _day(_window(1440, settles=0), **first)
    assert (closed["late"], closed["hundredth_of"], closed["faults"]) == (15, 1525, [])
    # One more, in a window past the day's end, counts against the day.
    late = _day(_window(1440, settles=50, over_30s=1), **first)
    assert (late["late"], late["hundredth_of"]) == (16, 1525)
    assert late["faults"] == ["late is 16 over the windows: a hundredth of 1525 allows 15"]
    # A size's whole is given: the marked rows that the store counted.
    lines = [_window(0, settles=100), _window(10, settles=100, over_30s=1)]
    assert _close(lines, through=15, of=100)["faults"] == []
    assert _close(lines, through=15, of=99)["faults"] == [
        "late is 1 over the windows: a hundredth of 99 allows 0"
    ]
    assert _close(lines, through=15, of=0)["faults"] == ["nothing to take a hundredth of"]
    # The late are the windows', whoever's they are: there can be more of them than a size has rows.
    many = _close([_window(0, settles=2010, over_30s=1001, p99_ms=31_000, max_ms=31_000)], through=5, of=1000)
    assert (many["late"], many["hundredth_of"]) == (1001, 1000)
    assert many["faults"] == ["late is 1001 over the windows: a hundredth of 1000 allows 10"]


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
        "late is 11 over the windows: a hundredth of 1000 allows 10"]


def test_contradictory_timing_and_short_summaries_are_refused() -> None:
    """Each line is held to every relation that the comparer keeps between its
    counts, timing thresholds, and millisecond rounding."""
    # A maximum past two minutes requires at least one settle in over_2m.
    bad_max = _window(0, settles=1010, over_30s=1, over_2m=0, p99_ms=0, max_ms=120_001)
    with pytest.raises(close_off.Refused, match="over_2m and max_ms"):
        close_off.read_windows([bad_max])
    # With over_2m corrected, the window fails because over_2m is nonzero.
    fixed_max = _window(0, settles=1010, over_30s=1, over_2m=1, p99_ms=0, max_ms=120_001)
    assert "over_2m=1" in _close([fixed_max], through=5, of=1000)["faults"]

    # Every short settle that is not in short_timed must be in untimed.
    bad_day_first = {
        "settles": 2000, "short": 1000, "short_load": 1000, "short_timed": 0,
        "untimed": 0, "over_30s": 11, "max_ms": 30_000, "p99_ms": 0,
    }
    with pytest.raises(close_off.Refused, match="untimed short"):
        _day(_window(1440, settles=0), each=0, **bad_day_first)
    # With short_timed corrected to 1,000, the day fails at 11 late of 1,000 full settles.
    fixed_day = _day(_window(1440, settles=0), each=0, **{**bad_day_first, "short_timed": 1000})
    assert fixed_day["faults"] == ["late is 11 over the windows: a hundredth of 1000 allows 10"]

    # Full late settles cannot exceed full timed settles: over_30s - short_over_30s <= timed - short_timed.
    with pytest.raises(close_off.Refused, match="full late"):
        close_off.read_windows([
            _window(0, settles=20, short=10, short_timed=10, short_over_30s=0, over_30s=11, max_ms=30_000, p99_ms=30_000),
        ])

    # Max-to-over_30s in both directions, respecting Go's roundedUpMs.
    with pytest.raises(close_off.Refused, match="over_30s and max_ms"):
        close_off.read_windows([_window(0, settles=1010, over_30s=0, max_ms=30_001, p99_ms=0)])
    # A lag in (29.999s, 30s) rounds up to 30,000 ms while staying under 30s.
    assert close_off.read_windows([_window(0, settles=100, over_30s=0, max_ms=30_000, p99_ms=0)])
    assert close_off.read_windows([_window(0, settles=20, over_30s=0, max_ms=30_000, p99_ms=30_000)])
    # Exact 120s is not strictly over 2m, so max_ms=120000 with over_2m=0 is valid.
    assert close_off.read_windows([_window(0, settles=100, over_30s=1, over_2m=0, max_ms=120_000, p99_ms=0)])

    # No timed settle means max_ms must be zero.
    with pytest.raises(close_off.Refused, match="no timed settle"):
        close_off.read_windows([_window(0, settles=20, untimed=20, max_ms=1, p99_ms=0)])

    # p99_ms relations against timed, over_30s, over_2m and max_ms.
    with pytest.raises(close_off.Refused, match="p99_ms must equal max_ms"):
        close_off.read_windows([_window(0, settles=20, max_ms=500, p99_ms=100)])
    with pytest.raises(close_off.Refused, match="p99_ms and over_30s"):
        close_off.read_windows([_window(0, settles=100, over_30s=2, max_ms=30_000, p99_ms=29_000)])
    with pytest.raises(close_off.Refused, match="p99_ms and over_30s"):
        close_off.read_windows([_window(0, settles=100, over_30s=1, max_ms=40_000, p99_ms=31_000)])
    with pytest.raises(close_off.Refused, match="p99_ms and over_2m"):
        close_off.read_windows([_window(0, settles=100, over_30s=2, over_2m=2, max_ms=120_001, p99_ms=120_000)])
    with pytest.raises(close_off.Refused, match="p99_ms and over_2m"):
        close_off.read_windows([_window(0, settles=100, over_30s=2, over_2m=1, max_ms=120_001, p99_ms=120_001)])

    # Incomplete lines still keep compared == equal + harmless + differing and counted <= settles.
    assert close_off.read_windows([_window(0, complete=False, settles=20, compared=10, equal=10)])
    with pytest.raises(close_off.Refused, match="compared is not"):
        close_off.read_windows([_window(0, complete=False, settles=20, compared=10, equal=9)])
    with pytest.raises(close_off.Refused, match="do not add up"):
        close_off.read_windows([_window(0, complete=False, settles=20, compared=21, equal=21)])

    # Untold alerts come only from over_2m, differing, record_missing and row_missing.
    with pytest.raises(close_off.Refused, match="untold"):
        close_off.read_windows([_window(0, settles=20, untold=1)])


def test_named_diff_and_harmless_fields_are_checked_on_every_line() -> None:
    """diff_fields and harmless_names must match their counters on incomplete
    and complete lines alike."""
    # An incomplete line cannot name diff_fields when differing and missing counts are zero.
    inc = _window(
        0, complete=False, written=1, settles=1010, compared=0, equal=0,
        diff_fields="authorization.payload.fastpath_envelope=1",
    )
    clean = _window(0, settles=1010)
    with pytest.raises(close_off.Refused, match="diff_fields count exceeds"):
        close_off.read_windows([inc, clean])

    # A window cannot name an unrecognized harmless difference.
    bad_harmless = _window(0, settles=1010, harmless=1010, harmless_names="unknown=1010")
    with pytest.raises(close_off.Refused, match="harmless_names"):
        close_off.read_windows([bad_harmless])
    # Same check on an incomplete line, and on count mismatch or missing name.
    with pytest.raises(close_off.Refused, match="harmless_names"):
        close_off.read_windows([_window(0, complete=False, settles=20, compared=1, equal=0, harmless=1, harmless_names="unknown=1")])
    with pytest.raises(close_off.Refused, match="harmless_names"):
        close_off.read_windows([_window(0, settles=20, harmless=2, harmless_names="generation_created_at=1")])
    with pytest.raises(close_off.Refused, match="harmless_names"):
        close_off.read_windows([_window(0, settles=20, harmless=0, harmless_names="generation_created_at=0")])
    # The one recognized harmless difference passes.
    good_harmless = _window(0, settles=1010, harmless=1010, harmless_names="generation_created_at=1010")
    assert _close([good_harmless], through=5, of=1000)["faults"] == []

    # diff_fields vs differing/record_missing/row_missing and format checks.
    for bad in (
        _window(0, differing=1, diff_fields="none"),
        _window(0, differing=2, diff_fields="record.charge=1"),
        _window(0, differing=1, diff_fields="record.charge=2"),
        _window(0, differing=2, diff_fields="record.v=1,record.charge=1"),
        _window(0, differing=2, diff_fields="record.charge=1,record.charge=1"),
        _window(0, differing=0, diff_fields="record.charge=0"),
        _window(0, differing=1, diff_fields="record.charge=01"),
        _window(0, differing=1, diff_fields="none=1"),
        _window(0, differing=1, diff_fields="record.charge"),
    ):
        with pytest.raises(close_off.Refused, match="diff_fields"):
            close_off.read_windows([bad])
    # Multiple distinct fields summing to differing, and record_missing with winner.work, are valid.
    multi = _window(0, settles=20, differing=2, diff_fields="record.charge=1,record.v=1")
    assert close_off.read_windows([multi])
    inc_missing = _window(0, complete=False, written=1, settles=20, compared=0, equal=0, record_missing=1, diff_fields="winner.work=1")
    assert _close([inc_missing, _window(0)], through=5)["explain"] == [
        {"window": "2026-12-19T10:30:00Z", "field": "record_missing", "most": 1}
    ]


def test_two_lines_of_one_window_and_one_time_are_one_or_refused() -> None:
    at = "2026-12-19T10:50:03.5Z"
    twice = [_window(0, entry=at), _window(0, entry=at), _window(10)]
    assert _close(twice, through=15)["sums"]["settles"] == 40
    # The same instant written with more digits is the same.
    assert len(close_off.read_windows([_window(0, entry=at), _window(0, entry="2026-12-19T10:50:03.500000Z")])[DAY]) == 1
    # Two that differ have no order: which is the last cannot be said.
    for other in (_window(0, entry=at, differing=1), _window(0, entry=at, complete=False)):
        with pytest.raises(close_off.Refused, match="one time that differ"):
            close_off.read_windows([_window(0, entry=at), other])


def test_a_window_counts_by_the_worst_that_any_of_its_lines_shows() -> None:
    """A reading that stopped had said of every settle that it timed whether
    its record was whole: eleven late whole ones. A later reading that calls
    eleven late ones short takes those back from nobody."""
    stopped = _window(0, complete=False, written=1, settles=1000, over_30s=11, p99_ms=31_000, max_ms=31_000)
    short = dict(short=11, short_load=11, short_timed=11, short_over_30s=11)
    whole = _window(0, settles=1021, compared=1010, equal=1010, over_30s=11, p99_ms=31_000, max_ms=31_000, **short)
    late = "late is 11 over the windows: a hundredth of 1000 allows 10"
    assert _close([whole], through=5, of=1000)["faults"] == []
    for lines in ([stopped, whole], [whole, stopped]):
        said = _close(lines, through=5, of=1000)
        assert said["faults"] == [late] and said["late"] == 11 and said["sums"]["compared"] == 1010
    # A day's gate goes by the same.
    rest = [_window(10 * n, settles=0) for n in range(1, 145)]
    day = close_off.close_windows(
        close_off.read_windows([stopped, whole, *rest]), start=DAY, through=_at(1445), day_end=_at(1440))
    assert day["late"] == 11 and day["faults"] == ["late is 11 over the windows: a hundredth of 1010 allows 10"]
    assert close_off.close_windows(
        close_off.read_windows([whole, *rest]), start=DAY, through=_at(1445), day_end=_at(1440))["faults"] == []
    # A reading times a page before it says of any of the page's settles what
    # its record is: eleven that it had timed and not yet said that of can be
    # the eleven short ones, and then it shows no late whole one for certain.
    unsaid = _window(
        0, complete=False, written=1, settles=1000, compared=989, equal=989, over_30s=11, p99_ms=31_000, max_ms=31_000)
    assert close_off.established_late(close_off.read_windows([unsaid])[DAY][0][1]) == 0
    assert _close([unsaid, whole], through=5, of=1000)["faults"] == []
    # With ten of them unsaid, one is late and whole for certain.
    one = _window(
        0, complete=False, written=1, settles=1000, compared=990, equal=990, over_30s=11, p99_ms=31_000, max_ms=31_000)
    assert _close([one, whole], through=5, of=1000)["late"] == 1


def test_a_line_is_of_a_read_that_the_comparer_could_make() -> None:
    """The comparer reads a window ten minutes after its end
    (fastpath/internal/service/service.go, Compare), so a line with an earlier
    time was not written by it."""
    service = (ROOT / "fastpath" / "internal" / "service" / "service.go").read_text(encoding="utf-8")
    assert "Compare: auditor.CompareConfig{Window: 10 * time.Minute, Delay: 10 * time.Minute," in service
    assert close_off.COMPARE_DELAY_SECONDS == close_off.WINDOW_SECONDS == 600
    # The window from 10:30 to 10:40 is first read at 10:50.
    assert close_off.read_windows([_window(0, entry="2026-12-19T10:50:00Z")])
    for early in ("2026-12-19T10:49:59.999999999Z", "2026-12-19T10:40:03.5Z", "2026-12-19T10:32:00Z"):
        with pytest.raises(close_off.Refused, match="line 1: written before its window could be read"):
            close_off.read_windows([_window(0, entry=early)])
    # One window with a line of its own third minute does not close a size off.
    clean = _window(0, settles=1010, entry="2026-12-19T10:32:00Z")
    with pytest.raises(close_off.Refused, match="written before"):
        _close([clean], through=3, of=1000)


def test_readings_that_stopped_agree_on_what_they_timed() -> None:
    """The packs of a window are read in one order, so what two readings timed
    is the same as far as both went."""
    # The one late settle of a window is as late in every reading that has it.
    stopped = _window(0, complete=False, written=1, settles=1000, over_30s=1, p99_ms=10, max_ms=31_000)
    with pytest.raises(close_off.Refused, match="incomplete line with every late settle disagrees on max_ms"):
        close_off.read_windows([stopped, _window(0, settles=1010, over_30s=1, p99_ms=10, max_ms=41_000)])
    assert close_off.read_windows([stopped, _window(0, settles=1010, over_30s=1, p99_ms=10, max_ms=31_000)])
    # Two that stopped at as many settles timed the same ones.
    none = _window(0, complete=False, written=1, settles=100, p99_ms=10, max_ms=10)
    late = _window(0, complete=False, written=2, settles=100, over_30s=1, p99_ms=10, max_ms=31_000)
    whole = _window(0, settles=1010, over_30s=1, p99_ms=10, max_ms=31_000)
    assert close_off.read_windows([none, whole]) and close_off.read_windows([late, whole])
    with pytest.raises(close_off.Refused, match="incomplete lines of 100 settles disagree on over_30s"):
        close_off.read_windows([none, late, whole])
    with pytest.raises(close_off.Refused, match="incomplete lines of 100 settles disagree on over_30s"):
        close_off.read_windows([none, late])
    # One that went further can have timed a late one that the other had not come to.
    further = _window(0, complete=False, written=2, settles=200, over_30s=1, p99_ms=10, max_ms=31_000)
    assert close_off.read_windows([none, further, whole])


def test_contradictory_readings_of_one_window_are_refused() -> None:
    """Two complete lines for one window cannot disagree on pack-derived or
    short-record counts, and an incomplete line cannot exceed what a complete
    line allows."""
    # Reviewer Finding 1: an earlier failing reading and a later clean reading.
    slow = _window(0, settles=1010, over_30s=11, p99_ms=31_000, max_ms=31_000, written=10)
    fast = _window(0, settles=1010, over_30s=0, p99_ms=10, max_ms=10, written=700)
    assert _close([slow], through=5, of=1000)["faults"] == [
        "late is 11 over the windows: a hundredth of 1000 allows 10"
    ]
    with pytest.raises(close_off.Refused, match="complete lines disagree"):
        close_off.read_windows([slow, fast])
    # Reversed timestamps are refused just the same.
    fast_first = _window(0, settles=1010, over_30s=0, p99_ms=10, max_ms=10, written=10)
    slow_second = _window(0, settles=1010, over_30s=11, p99_ms=31_000, max_ms=31_000, written=700)
    with pytest.raises(close_off.Refused, match="complete lines disagree"):
        close_off.read_windows([fast_first, slow_second])

    # Direct close_windows calls also refuse contradictions without read_windows.
    first_parsed = close_off.read_windows([slow])[DAY][0]
    second_parsed = close_off.read_windows([fast])[DAY][0]
    with pytest.raises(close_off.Refused, match="complete lines disagree"):
        close_off.close_windows({DAY: [first_parsed, second_parsed]}, start=DAY, through=_at(5), of=1000)

    # Disagreement on every other immutable field between two complete lines is refused.
    for first_line, second_line in (
        (_window(0, settles=10, written=10), _window(0, settles=13, written=700)),
        (_window(0, reaps=1, written=10), _window(0, reaps=0, written=700)),
        (_window(0, refunds=1, written=10), _window(0, refunds=0, written=700)),
        (_window(0, releases=1, written=10), _window(0, releases=0, written=700)),
        (_window(0, untimed=1, written=10), _window(0, untimed=0, written=700)),
        (_window(0, settles=1010, over_30s=1, over_2m=1, p99_ms=10, max_ms=120_001, written=10),
         _window(0, settles=1010, over_30s=1, over_2m=0, p99_ms=10, max_ms=120_000, written=700)),
        (_window(0, settles=1010, p99_ms=10, max_ms=20, written=10),
         _window(0, settles=1010, p99_ms=20, max_ms=20, written=700)),
        (_window(0, settles=1010, p99_ms=10, max_ms=10, written=10),
         _window(0, settles=1010, p99_ms=10, max_ms=20, written=700)),
        # Reclassifying late full settles as load-generator shorts cannot erase a latency fault.
        (_window(0, settles=1010, over_30s=11, p99_ms=31_000, max_ms=31_000, written=10),
         _window(0, settles=1010, over_30s=11, short=11, short_load=11, short_timed=11, short_over_30s=11,
                 p99_ms=31_000, max_ms=31_000, written=700)),
        (_window(0, settles=20, short=2, short_load=2, short_timed=2, written=10),
         _window(0, settles=20, short=2, short_load=1, short_timed=2, written=700)),
        (_window(0, settles=20, untimed=2, short=2, short_load=2, short_timed=0, written=10),
         _window(0, settles=20, untimed=2, short=2, short_load=2, short_timed=1, written=700)),
    ):
        with pytest.raises(close_off.Refused, match="complete lines disagree"):
            close_off.read_windows([first_line, second_line])

    # Fields that depend on Python's rows or per-node alert rate limiting may differ between complete lines.
    assert _close(
        [_window(0, settles=20, harmless=3, written=10), _window(0, settles=20, harmless=0, written=700)],
        through=5, of=10,
    )["faults"] == []
    row_settled = _close(
        [_window(0, settles=20, row_missing=2, written=10), _window(0, settles=20, written=700)],
        through=5, of=10,
    )
    assert row_settled["explain"] == [{"window": "2026-12-19T10:30:00Z", "field": "row_missing", "most": 2}]
    rate_limited = _close(
        [
            _window(0, settles=20, over_30s=1, over_2m=1, untold=1, written=10),
            _window(0, settles=20, over_30s=1, over_2m=1, untold=0, written=700),
        ],
        through=5, of=10,
    )
    assert "over_2m=1" in rate_limited["faults"]

    # An incomplete line whose observed counts exceed what the complete line permits is refused.
    for inc_line, full_line in (
        (_window(0, complete=False, settles=1010, over_30s=11, p99_ms=31_000, max_ms=31_000, written=1), fast),
        (_window(0, complete=False, settles=25, written=1), _window(0, settles=20, written=700)),
        (_window(0, complete=False, settles=10, reaps=2, written=1), _window(0, settles=20, reaps=1, written=700)),
        (_window(0, complete=False, settles=10, refunds=2, written=1), _window(0, settles=20, refunds=1, written=700)),
        (_window(0, complete=False, settles=10, releases=2, written=1), _window(0, settles=20, releases=1, written=700)),
        (_window(0, complete=False, settles=10, untimed=2, written=1), _window(0, settles=20, untimed=1, written=700)),
        (_window(0, complete=False, settles=10, max_ms=50, p99_ms=50, written=1),
         _window(0, settles=20, max_ms=40, p99_ms=40, written=700)),
        (_window(0, complete=False, settles=10, short=3, short_load=3, short_timed=3, written=1),
         _window(0, settles=20, short=2, short_load=2, short_timed=2, written=700)),
        # More on-time settles in the incomplete reading than in the complete reading.
        (_window(0, complete=False, settles=10, over_30s=0, written=1),
         _window(0, settles=15, over_30s=6, p99_ms=30_000, max_ms=30_000, written=700)),
        # More 30s-to-2m settles in the incomplete reading than in the complete reading.
        (_window(0, complete=False, settles=10, over_30s=5, over_2m=0, p99_ms=30_000, max_ms=30_000, written=1),
         _window(0, settles=20, over_30s=6, over_2m=2, p99_ms=120_001, max_ms=120_001, written=700)),
        # More Python short settles, untimed short settles, or on-time short settles.
        (_window(0, complete=False, settles=10, short=2, short_load=0, short_timed=2, written=1),
         _window(0, settles=20, short=3, short_load=2, short_timed=3, written=700)),
        (_window(0, complete=False, settles=10, untimed=2, short=2, short_load=2, short_timed=0, written=1),
         _window(0, settles=20, untimed=2, short=3, short_load=3, short_timed=2, written=700)),
        (_window(0, complete=False, settles=10, over_30s=0, short=2, short_load=2, short_timed=2, short_over_30s=0, written=1),
         _window(0, settles=20, over_30s=3, short=3, short_load=3, short_timed=3, short_over_30s=2, written=700)),
        # More non-short settles counted in the incomplete reading than the complete reading permits.
        (_window(0, complete=False, settles=1010, compared=1010, equal=1010, over_30s=11,
                 p99_ms=31_000, max_ms=31_000, written=1),
         _window(0, settles=1010, over_30s=11, short=11, short_load=11, short_timed=11, short_over_30s=11,
                 p99_ms=31_000, max_ms=31_000, written=700)),
        # All timed settles seen in incomplete reading, yet p99_ms disagrees.
        (_window(0, complete=False, settles=1010, compared=500, equal=500, p99_ms=20, max_ms=20, written=1),
         _window(0, settles=1010, p99_ms=10, max_ms=20, written=700)),
        # Incomplete p99_ms requires more high samples than the complete p99_ms allows.
        (_window(0, complete=False, settles=500, p99_ms=20_000, max_ms=20_000, written=1),
         _window(0, settles=550, p99_ms=10, max_ms=20_000, written=700)),
        # Incomplete p99_ms requires more low samples than the complete p99_ms allows.
        (_window(0, complete=False, settles=999, p99_ms=10, max_ms=10, written=1),
         _window(0, settles=1000, over_30s=11, p99_ms=30_000, max_ms=30_000, written=700)),
    ):
        with pytest.raises(close_off.Refused, match="incomplete line"):
            close_off.read_windows([inc_line, full_line])

    # Valid incomplete readings that the real producer can write are accepted:
    # 1. Fewer settles and late settles before the complete reading.
    assert _close(
        [
            _window(0, complete=False, settles=500, over_30s=5, p99_ms=30_000, max_ms=30_000, written=1),
            _window(0, settles=1010, over_30s=10, p99_ms=30_000, max_ms=30_000, written=700),
        ],
        through=5, of=1000,
    )["faults"] == []
    # 2. A smaller prefix of slow settles can legitimately have a higher p99_ms than the full window.
    assert _close(
        [
            _window(0, complete=False, settles=10, over_30s=10, p99_ms=40_000, max_ms=40_000, written=1),
            _window(0, settles=1010, over_30s=10, p99_ms=10, max_ms=40_000, written=700),
        ],
        through=5, of=1000,
    )["faults"] == []
    # 3. settlesOf times a page before compare/count classifies its short records.
    assert _close(
        [
            _window(0, complete=False, settles=10, compared=0, equal=0, over_30s=10, p99_ms=30_000, max_ms=30_000, written=1),
            _window(0, settles=1020, over_30s=10, short=10, short_load=10, short_timed=10, short_over_30s=10,
                    p99_ms=10, max_ms=30_000, written=700),
        ],
        through=5, of=1000,
    )["faults"] == []
    # 4. A later interrupted reread during lookback after a complete reading.
    assert _close(
        [
            _window(0, settles=1010, p99_ms=10, max_ms=20, written=10),
            _window(0, complete=False, settles=200, p99_ms=10, max_ms=20, written=700),
        ],
        through=5, of=1000,
    )["faults"] == []


def test_p99_bucket_endpoints_match_the_go_histogram_and_refuse_other_values() -> None:
    """When p99_ms is less than max_ms it must be one of the Go histogram's
    bucket upper endpoints, parsed directly from compare.go."""
    source = (ROOT / "fastpath" / "internal" / "auditor" / "compare.go").read_text(encoding="utf-8")
    buckets_match = re.search(r"buckets\s+\[([0-9]+)\]int64", source)
    assert buckets_match
    num_buckets = int(buckets_match.group(1))
    p99_source = source[source.index("func (h *timingHist) p99Ms() int64"):]
    switch_match = re.search(r"switch\s*\{(.*?)\n\t\t\}\n\t\treturn min\(upper, maxV\)", p99_source, re.DOTALL)
    assert switch_match
    arms = re.findall(r"(case [^:]+|default):\s*\n\s*([^\n]+)", switch_match.group(1))
    assert arms and arms[-1] == ("default", "return maxV")
    # Every case line in the switch must be parsed so a new tier in Go fails here.
    assert len(arms) == len(re.findall(r"\b(?:case|default)\b", switch_match.group(1)))
    rules: list[tuple[int, int, int, int]] = []
    for cond, stmt in arms[:-1]:
        if cond == "case i == 0":
            zero = re.fullmatch(r"upper = ([0-9]+)", stmt)
            assert zero
            rules.append((0, int(zero.group(1)), 0, 0))
        else:
            bound = re.fullmatch(r"case i <= ([0-9]+)", cond)
            expr = re.fullmatch(r"upper = (?:([0-9]+) \+ )?int64\(i(?:-([0-9]+))?\)\s*\*\s*([0-9]+)", stmt)
            assert bound and expr, (cond, stmt)
            rules.append((int(bound.group(1)), int(expr.group(1) or 0), int(expr.group(2) or 0), int(expr.group(3))))
    go_uppers: list[int] = []
    for i in range(num_buckets):
        for limit, base, offset, step in rules:
            if i <= limit:
                go_uppers.append(base + (i - offset) * step)
                break
    assert tuple(go_uppers) == close_off.P99_BUCKET_UPPERS

    # Reviewer Finding 6: p99_ms=1 with max_ms=10 is impossible for Go's histogram.
    with pytest.raises(close_off.Refused, match="bucket endpoint"):
        close_off.read_windows([_window(0, settles=1010, p99_ms=1, max_ms=10)])
    # With max_ms=10, 0 and 10 are valid; with max_ms=5, p99_ms=5 equals max_ms and is valid.
    assert _close([_window(0, settles=1010, p99_ms=0, max_ms=10)], through=5, of=1000)["faults"] == []
    assert _close([_window(0, settles=1010, p99_ms=10, max_ms=10)], through=5, of=1000)["faults"] == []
    assert _close([_window(0, settles=1010, p99_ms=5, max_ms=5)], through=5, of=1000)["faults"] == []

    # Invalid non-endpoints across each step regime and above the top finite bucket.
    for bad_p99, max_ms, over_30s, over_2m in (
        (1, 10, 0, 0),
        (15, 100, 0, 0),
        (1_010, 1_100, 0, 0),
        (10_500, 11_000, 0, 0),
        (185_000, 190_000, 20, 20),
        (3_610_000, 3_700_000, 20, 20),
    ):
        with pytest.raises(close_off.Refused, match="bucket endpoint"):
            close_off.read_windows([
                _window(0, settles=1010, over_30s=over_30s, over_2m=over_2m, p99_ms=bad_p99, max_ms=max_ms)
            ])

    # Valid bucket endpoints across every tier, plus bucket 703 returning max_ms.
    for ok_p99, max_ms, over_30s, over_2m in (
        (0, 10, 0, 0),
        (10, 20, 0, 0),
        (1_000, 1_100, 0, 0),
        (1_100, 1_200, 0, 0),
        (10_000, 11_000, 0, 0),
        (11_000, 12_000, 0, 0),
        (180_000, 190_000, 20, 20),
        (3_600_000, 3_700_000, 20, 20),
        (3_700_000, 3_700_000, 20, 20),
    ):
        assert close_off.read_windows([
            _window(0, settles=1010, over_30s=over_30s, over_2m=over_2m, p99_ms=ok_p99, max_ms=max_ms)
        ])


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


def _hour(hours: int, step: int = 8) -> str:
    """The name of the hour that begins `hours` after 10:00 of the day."""
    return f"step={step} admitted={dt.datetime(2026, 12, 19, 10, tzinfo=dt.UTC) + dt.timedelta(hours=hours):%Y-%m-%dT%H}"


def _totals(process: str, minutes: float, counts: dict[int, int] | None = None, *, last: bool = False) -> str:
    """A process's line `minutes` into the size, with its counts by the hour after 10:00."""
    at_ms = int((DAY + dt.timedelta(minutes=minutes)).timestamp() * 1000)
    totals = {_hour(hours): count for hours, count in (counts or {}).items()}
    return f"{HEAD}process={process} last={int(last)} at_ms={at_ms} totals={json.dumps(totals, separators=(',', ':'))}"


A, B, C = "a" * 16, "b" * 16, "c" * 16


def _ms(at: dt.datetime) -> int:
    return int(at.timestamp() * 1000)


def _parsed_at(line: str) -> int:
    return int(line.split("at_ms=")[1].split(" ")[0])


def _held(lines: list[str], **options: Any) -> dict[str, Any]:
    return close_off.close_held_back(close_off.read_held_back(lines), start=S, end=E, **options)


def _steady(
    process: str,
    counts: dict[int, int] | None = None,
    *,
    minutes: int = 720,
    step: int = 8,
    step_17: dict[int, int] | None = None,
) -> list[str]:
    """One process reporting every ten minutes across [0, minutes) with `counts` by the end."""
    prefix = [_totals(process, m) for m in range(5, minutes - 5, 10)]
    if step_17 is not None:
        return [*prefix, _of_both_steps(minutes - 5, counts or {}, step_17, process=process)]
    if step != 8:
        names = {_hour(h, step): n for h, n in (counts or {}).items()}
        final = _totals(process, minutes - 5).replace("totals={}", f"totals={json.dumps(names, separators=(',', ':'))}")
        return [*prefix, final]
    return [*prefix, _totals(process, minutes - 5, counts)]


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
    assert lines == [(1_788_307_200_123, False, {}), (1_788_307_200_123, True, {_hour(1): 2})]


def test_a_sizes_count_is_each_processs_last_line_before_its_end_and_the_hours_after_its_start() -> None:
    """A settle is counted by the hour in which its request was admitted. One
    that was admitted before the size began may have been compared in a window
    before it, however late it was written, so its hour is left out; and a
    router's clock may be minutes off, so the hours begin ten minutes or more
    after the size does."""
    assert (S, E) == (dt.datetime(2026, 12, 19, 10, 30, tzinfo=dt.UTC), dt.datetime(2026, 12, 19, 22, 30, tzinfo=dt.UTC))
    lines = [
        # Hour 0 is 10:00, in which the size began: left out. 11:00 to 22:00 count.
        *(_totals(A, m, {0: 40}) for m in range(5, 300, 10)),
        *(_totals(A, m, {0: 41, 1: 3, 4: 2}) for m in range(300, 715, 10)),
        _totals(A, 719, {0: 41, 1: 3, 4: 2, 12: 2}),
        # A line at the end or after it may have what was written after the end.
        _totals(A, 720, {0: 41, 1: 3, 4: 2, 12: 9}), _totals(A, 800, {0: 41, 1: 3, 4: 2, 12: 9, 13: 5}),
        # Started within the size; its one line is enough, since its totals are from its start.
        _totals(B, 102.5, {2: 4}, last=True),
        _totals(C, 715, {5: 1}),
        _totals("d" * 16, 10), _totals("d" * 16, 11, last=True),
    ]
    closed = _held(lines)
    assert closed["hours_from"] == "2026-12-19T11:00:00Z"
    assert closed["held_back_at_least"] == (3 + 2 + 2) + 4 + 1
    assert (closed["processes"], closed["counted_processes"]) == (4, 4)
    assert closed["compared_at_least"] == 12 and closed["faults"] == []
    # A line read twice is one, and their order in the read is nothing.
    assert _held([*reversed(lines), *lines])["held_back_at_least"] == 12
    # Of these lines, one that the read lost only lowers the sum.
    for lost in range(len(lines)):
        assert _held(lines[:lost] + lines[lost + 1:])["held_back_at_least"] <= 12, lost
    # That is not so of every read: the line that was lost can be the one that shows a total to have
    # fallen, and the read that would have been refused passes. So the runbook runs the reader only
    # after a read that is whole (test_lines_are_read_whole_or_their_reader_does_not_run).
    fell = [_totals(A, 300, {1: 11}), _totals(A, 301, {1: 10})]
    with pytest.raises(close_off.Refused, match="fall"):
        _held(fell)
    assert _held(fell[1:])["held_back_at_least"] == 10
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


def test_an_hour_that_has_not_begun_is_no_admission() -> None:
    """The clock of the machine that admitted may be ten minutes ahead of the
    one that writes the line, and no more: a line with a later hour is no
    router's, whatever its other lines say."""
    end = _at(690)  # 22:00, at which hour 12 begins

    def held(at: float, hour: int, step: int) -> dict[str, Any]:
        lines = [line for line in _steady(A, {1: 10}, step_17={2: 10}) if _parsed_at(line) < _ms(end)]
        lines.append(_of_both_steps(685, {1: 10}, {2: 10}))
        # Of each line at its own time: by the time of a later one the hour may have begun.
        lines += [_of_both_steps(m, *(({hour: 30}, {}) if step == 8 else ({}, {hour: 30})), process=B) for m in sorted({at, max(at, 685)})]
        return close_off.close_held_back(close_off.read_held_back(lines), start=S, end=end, not_streaming=step == 17)

    for step in (8, 17):
        # The end's own hour, by a clock that is ten minutes ahead: it is there, and is not counted.
        assert held(680, 12, step)["held_back_at_least"] == 10
        assert held(20, 1, step)["held_back_at_least"] == 40
        for at, hour in ((680 - 1 / 60_000, 12), (20 - 1 / 60_000, 1), (5, 7), (689, 13), (700, 13)):
            with pytest.raises(close_off.Refused, match="has the later hour"):
                held(at, hour, step)


def test_ten_are_needed_after_the_short_ones_are_taken_off() -> None:
    lines = _steady(A, {1: 11})
    assert _held(lines)["faults"] == []
    # A record too large to send whole is not compared: each such, whosever it was, is taken off.
    closed = _held(lines, short=2)
    assert closed["compared_at_least"] == 9
    assert closed["faults"] == ["9 held back and compared at least, of 10 needed"]
    assert _held(lines, short=2, need=9)["faults"] == []
    assert _held([])["faults"] == [f"no process reports from {_ms(S)} to {_ms(E)}", "0 held back and compared at least, of 10 needed"]
    assert _held([], need=0)["faults"] == [f"no process reports from {_ms(S)} to {_ms(E)}"]
    # Ten of the hour in which the size began are none.
    assert _held(_steady(A, {0: 10}))["faults"] == ["0 held back and compared at least, of 10 needed"]


def _of_both_steps(
    minutes: float, counts: dict[int, int], step_17: dict[int, int], *, last: bool = False, process: str = A,
) -> str:
    """A line with the hundredths of steps 8 and 17, whose names the router drops by their hour."""
    names = {**{_hour(h): n for h, n in counts.items()}, **{_hour(h, 17): n for h, n in step_17.items()}}
    return _totals(process, minutes, last=last).replace("totals={}", f"totals={json.dumps(names, separators=(',', ':'))}")


def test_each_steps_hundredth_is_read_by_itself() -> None:
    lines = _steady(A, {0: 9, 1: 11}, step_17={0: 30, 2: 12})
    streams, not_streaming = _held(lines), _held(lines, not_streaming=True)
    # Without the word the answer is as it was, and names no step.
    assert "of" not in streams and (streams["held_back_at_least"], streams["faults"]) == (11, [])
    assert (not_streaming["of"], not_streaming["held_back_at_least"], not_streaming["faults"]) == ("step=17", 12, [])
    # Neither has the other's ten.
    assert _held(_steady(A, {1: 50}, step_17={1: 9}), not_streaming=True)["compared_at_least"] == 9
    assert _held(_steady(A, {1: 9}, step_17={1: 50}))["compared_at_least"] == 9


def test_step_15_held_back_is_read_by_itself_and_refuses_combination_with_step_17(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    names = {
        _hour(1, 8): 50,
        _hour(1, 17): 40,
        _hour(0, 15): 30,
        _hour(2, 15): 12,
    }
    prefix = [_totals(A, m) for m in range(5, 715, 10)]
    final = _totals(A, 715).replace("totals={}", f"totals={json.dumps(names, separators=(',', ':'))}")
    lines = [*prefix, final]

    messages = _held(lines, messages=True)
    assert (messages["of"], messages["held_back_at_least"], messages["faults"]) == ("step=15", 12, [])
    assert _held(lines)["held_back_at_least"] == 50
    assert _held(lines, not_streaming=True)["held_back_at_least"] == 40
    # Step 15 does not borrow from step 8 or step 17.
    low_names = {_hour(1, 8): 50, _hour(1, 17): 50, _hour(1, 15): 9}
    low_final = _totals(A, 715).replace("totals={}", f"totals={json.dumps(low_names, separators=(',', ':'))}")
    assert _held([*prefix, low_final], messages=True)["compared_at_least"] == 9

    # Combining --not-streaming and --messages is refused in both API and CLI.
    with pytest.raises(close_off.Refused, match="cannot be used together"):
        _held(lines, not_streaming=True, messages=True)
    log_path = tmp_path / "held15.txt"
    log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert close_off.main([
        "held-back", "--not-streaming", "--messages",
        "--from", "2026-12-19T10:30:00Z", "--to", "2026-12-19T22:30:00Z", str(log_path),
    ]) == 2
    assert "cannot be used together" in capsys.readouterr().err
    assert close_off.main([
        "held-back", "--messages",
        "--from", "2026-12-19T10:30:00Z", "--to", "2026-12-19T22:30:00Z", str(log_path),
    ]) == 0
    out = json.loads(capsys.readouterr().out)
    assert (out["of"], out["held_back_at_least"], out["faults"]) == ("step=15", 12, [])


@pytest.mark.parametrize(("not_streaming", "messages", "kept"), [
    (0, 0, 48), (10, 0, 72), (0, 10, 72), (100, 100, 72),
])
def test_start_held_back_keeps_72_when_messages_percent_is_on(
    monkeypatch: pytest.MonkeyPatch, not_streaming: int, messages: int, kept: int,
) -> None:
    held = shape_counts.HELD_BACK
    monkeypatch.setattr(held, "keep", None)
    settings: Any = SimpleNamespace(
        fastpath_marked_settles=True,
        fastpath_not_streaming_percent=not_streaming,
        fastpath_messages_percent=messages,
    )
    shape_counts.start_held_back(settings)
    assert held.keep == kept


@pytest.mark.parametrize(("not_streaming", "messages"), [
    (False, False), (True, False), (False, True),
], ids=["step-8", "step-17", "step-15"])
def test_held_back_requires_continuous_ten_minute_reporting_for_both_steps(
    not_streaming: bool, messages: bool,
) -> None:
    """Every process that reports in the window must report at least once every
    SILENT ms until it ends cleanly with last=1 or the window ends, and the
    window may have no silent span over SILENT ms with no process reporting."""
    step = 17 if not_streaming else 15 if messages else 8
    end = _at(240)  # four-hour size
    base_ms = int(S.timestamp() * 1000)

    def line(process: str, ms_offset: int, counts: dict[int, int] | None = None, *, last: bool = False) -> str:
        names = {_hour(h, step): n for h, n in (counts or {}).items()}
        return (
            f"{HEAD}process={process} last={int(last)} at_ms={base_ms + ms_offset} "
            f"totals={json.dumps(names, separators=(',', ':'))}"
        )

    def judge(lines: list[str]) -> dict[str, Any]:
        return close_off.close_held_back(
            close_off.read_held_back(lines), start=S, end=end,
            not_streaming=not_streaming, messages=messages,
        )

    # Healthy continuous process across the four-hour window passes.
    healthy = [*(line(A, m * 60_000) for m in range(5, 240, 10)), line(A, 239 * 60_000, {1: 10})]
    assert judge(healthy)["faults"] == []

    # Reviewer reproducer 1: report at +5m and ten settles at +239m (234-minute gap) fails.
    gap_234m = judge([line(A, 5 * 60_000), line(A, 239 * 60_000, {1: 10})])
    assert gap_234m["compared_at_least"] == 10
    assert any(f"process {A} says nothing from" in f for f in gap_234m["faults"]), gap_234m

    # Reviewer reproducer 2: a single final report (last=0 or last=1) fails.
    for is_last in (False, True):
        single_final = judge([line(A, 239 * 60_000, {1: 10}, last=is_last)])
        assert single_final["compared_at_least"] == 10
        assert any("no process reports from" in f for f in single_final["faults"]), single_final

    # Process stopping without last=1 more than 10m before end fails even beside a healthy process.
    steady = [line(B, m * 60_000) for m in range(5, 230, 10)]
    stopped_abrupt = judge([*healthy, *steady, line(B, 230 * 60_000 - 1)])
    assert stopped_abrupt["faults"] == [
        f"process {B} says nothing from {base_ms + 230 * 60_000 - 1} to {base_ms + 240 * 60_000}"], stopped_abrupt
    # As does one that had said nothing since before the start, and did not end cleanly.
    silent = judge([*healthy, line(B, -5 * 60_000)])
    assert silent["faults"] == [f"process {B} says nothing from {base_ms - 5 * 60_000} to {base_ms + 240 * 60_000}"], silent
    # Each such process is named, and not the last one alone.
    two = judge([*healthy, line(B, -5 * 60_000), line(C, -4 * 60_000)])
    assert [fault.split(" says")[0] for fault in two["faults"]] == [f"process {name}" for name in sorted((B, C))], two
    # Stopping exactly SILENT (10m) before end without last=1 passes; 1ms more fails.
    stopped_exact = judge([*healthy, *steady, line(B, 230 * 60_000)])
    assert stopped_exact["faults"] == [], stopped_exact
    # Ending cleanly with last=1 mid-window passes, as does starting mid-window.
    ended_clean = judge([*healthy, line(B, 5 * 60_000), line(B, 10 * 60_000, last=True)])
    assert ended_clean["faults"] == [], ended_clean
    started_late = judge([*healthy, *(line(B, m * 60_000) for m in range(120, 240, 10)), line(B, 239 * 60_000)])
    assert started_late["faults"] == [], started_late
    # Ended cleanly before window start, or started at/after window end: ignored.
    outside = judge([*healthy, line(B, -65 * 60_000), line(B, -5 * 60_000, last=True), line(C, 240 * 60_000), line(C, 300 * 60_000)])
    assert outside["faults"] == [], outside

    # Exact SILENT (600,000 ms) internal boundary: 600,000 ms passes, 600,001 ms fails.
    at_limit = [
        line(A, 0),
        *(line(A, m * 60_000) for m in range(10, 240, 10)),
        line(A, 239 * 60_000, {1: 10}),
    ]
    assert judge(at_limit)["faults"] == []
    over_limit = [
        line(A, 0),
        line(A, close_off.SILENT + 1),
        *(line(A, m * 60_000) for m in range(20, 240, 10)),
        line(A, 239 * 60_000, {1: 10}),
    ]
    assert any(f"process {A} says nothing from" in f for f in judge(over_limit)["faults"])

    # Gaps wholly before start or wholly after end do not fail; gaps straddling start or end do.
    before_and_after = [line(A, -60 * 60_000), line(A, -2 * 60_000), *healthy, line(A, 242 * 60_000, {1: 10}), line(A, 300 * 60_000, {1: 10})]
    assert judge(before_and_after)["faults"] == []
    straddle_start = [line(A, -2 * 60_000), line(A, 9 * 60_000), *healthy[1:]]
    assert any(f"process {A} says nothing from" in f for f in judge(straddle_start)["faults"])
    straddle_end = [*healthy[:-1], line(A, 235 * 60_000, {1: 10}), line(A, 246 * 60_000, {1: 10})]
    assert any(f"process {A} says nothing from" in f for f in judge(straddle_end)["faults"])


def test_with_both_steps_a_process_drops_the_oldest_hours_name_whichever_steps_it_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In the order of their text every name of step 17 would come before each of step 8's. The lines are
    the router's own, all of one millisecond, read in either order."""
    written: list[str] = []
    monkeypatch.setattr(shape_counts, "emit", lambda text: written.append(text) or len(text))
    monkeypatch.setattr(shape_counts.time, "time_ns", lambda: 1_788_307_200_123_456_789)
    held = shape_counts.HELD_BACK
    # As a router starts it once step 17 has a share.
    started: Any = SimpleNamespace(fastpath_marked_settles=True, fastpath_not_streaming_percent=10)
    monkeypatch.setattr(held, "keep", None)  # put back after the test
    shape_counts.start_held_back(started)
    for hour in range(close_off.HELD_BACK_KEEP_OF_MORE // 2 + 6):
        for step in (8, 17):
            held.add(_hour(hour, step))
            held.flush()
    assert len(held.totals()) == close_off.HELD_BACK_KEEP_OF_MORE
    (_, lines), = close_off.read_held_back(written[::-1]).items()
    assert [totals for _, _, totals in lines] == [json.loads(line.split("totals=")[1]) for line in written]
    # One that goes though an older one stays was not the router's to drop.
    hours = close_off.HELD_BACK_KEEP_OF_MORE // 2
    both = {hour: 1 for hour in range(hours)}
    whole = [_of_both_steps(5, both, both)]
    without_a_later_one = _of_both_steps(6, {**both, hours: 1}, {hour: 1 for hour in range(hours) if hour != 1})
    with pytest.raises(close_off.Refused, match="fall"):
        close_off.read_held_back([*whole, without_a_later_one])


ONE = '{"' + _hour(1) + '":3}'


@pytest.mark.parametrize("line", [
    _totals(A, 5, {1: 3})[:-1],                                         # cut short
    _totals(A, 5, {1: 3}) + " ",                                        # something after its end
    _totals(A, 5, {1: 3}) + _totals(A, 6, {1: 3}),                      # two written into one
    "x" + _totals(A, 5, {1: 3}),
    _totals("A" * 16, 5, {1: 3}),                                       # not a process's name
    _totals("a" * 15, 5, {1: 3}),
    _totals(A, 5, {1: 3}).replace("last=0", "last=2"),
    _totals(A, 5, {1: 3}).replace(ONE, ONE.replace(":3", ":0")),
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
    _totals(A, 5, {hour: 1 for hour in range(73)}),  # more than any keeps
], ids=["cut", "tail", "joined", "head", "upper", "short name", "last", "zero", "negative", "float", "bool", "text", "brace",
        "time", "no hour", "another step", "hour 24", "minutes", "twice", "too many hours"])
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
    # An hour cannot be dropped before as many later ones as are kept.
    with pytest.raises(close_off.Refused, match="fall"):
        close_off.read_held_back([_totals(A, 5, {1: 3, 2: 1, 3: 1}), _totals(A, 6, {2: 1, 3: 2, 4: 1})])
    # Losing an hour and restoring it with a smaller count is refused.
    with pytest.raises(close_off.Refused, match="fall"):
        close_off.read_held_back([
            _totals(A, 150, {3: 99}),
            _totals(A, 210, {4: 1}),
            _totals(A, 260, {3: 1, 4: 9}),
        ])
    with pytest.raises(close_off.Refused):
        close_off.close_held_back({}, start=E, end=S)


@pytest.mark.parametrize("keep", [48, 72])
def test_a_full_process_drops_its_oldest_hour_and_no_later_one(keep: int) -> None:
    """A process keeps 48 names, or 72 while two steps are counted, and a size
    reads those of either, a release from before the second was counted too."""
    full_before = {hour: 1 for hour in range(3 - keep, 3)}
    full_before[3 - keep] = 5
    full_after = {hour: 1 for hour in range(4 - keep, 4)}
    full_after[2] = 2
    assert len(full_before) == len(full_after) == keep
    # At 12:55 and at 13:05, whose hours are the latest of each.
    assert _held([_totals(A, 145, full_before), _totals(A, 155, full_after)])["held_back_at_least"] == 4
    # Dropping a non-oldest hour still refuses.
    dropped_middle = {hour: 1 for hour in range(3 - keep, 4)}
    del dropped_middle[4 - keep]
    with pytest.raises(close_off.Refused, match="fall"):
        close_off.read_held_back([_totals(A, 5, full_before), _totals(A, 6, dropped_middle)])
    # Once evicted, an older hour cannot reappear later.
    reappeared = {hour: 1 for hour in range(5 - keep, 4)}
    reappeared[3 - keep] = 1
    with pytest.raises(close_off.Refused, match="fall"):
        close_off.read_held_back([_totals(A, 5, full_before), _totals(A, 6, full_after), _totals(A, 7, reappeared)])
    # One hour short of full, it had room for the one that it dropped.
    del full_before[2], full_after[2]
    with pytest.raises(close_off.Refused, match="fall"):
        close_off.read_held_back([_totals(A, 5, full_before), _totals(A, 6, full_after)])


def test_a_process_that_said_more_than_48_hours_keeps_72() -> None:
    more = {hour: 1 for hour in range(49)}
    dropped = {hour: 1 for hour in range(2, 50)}
    assert len(dropped) == 48
    with pytest.raises(close_off.Refused, match="before 72 later ones"):
        close_off.read_held_back([_totals(A, 5, more), _totals(A, 6, dropped)])
    # One name of step 17's says so too, for a process has that step's hundredth only with 72 to keep:
    # full at 48, a line drops its oldest name and has another.
    for of_17 in ({47: 1}, {hour: 1 for hour in range(24)}):
        of_8 = {hour: 1 for hour in range(48 - len(of_17))}
        later_17 = {hour: 1 for hour in of_17 if hour}
        later_8 = {hour: 1 for hour in of_8 if hour or len(later_17) < len(of_17)} | {60: 1}
        assert len(of_8) + len(of_17) == len(later_8) + len(later_17) == 48
        with pytest.raises(close_off.Refused, match="before 72 later ones"):
            close_off.read_held_back([_of_both_steps(5, of_8, of_17), _of_both_steps(6, later_8, later_17)])
    # Also of a line from before the one that says so, however early it dropped.
    full = {hour: 1 for hour in range(48)}
    early = {hour: 1 for hour in range(1, 49)}
    with pytest.raises(close_off.Refused, match="before 72 later ones"):
        close_off.read_held_back([_totals(A, 5, full), _totals(A, 6, early), _totals(A, 7, {**early, 49: 1})])
    # It grows from 48 to 72, and only then drops one.
    grown = {hour: 1 for hour in range(72)}
    after = {hour: 1 for hour in range(1, 73)}
    assert close_off.read_held_back([_totals(A, 5, full), _totals(A, 6, grown), _totals(A, 7, after)])
    # It is by process, and one's number says nothing of another's.
    fewer = {hour: 1 for hour in range(1, 49)}
    assert close_off.read_held_back([_totals(A, 5, more), _totals(B, 5, fewer), _totals(B, 6, dropped)])


def test_equal_millisecond_evictions_are_ordered_by_valid_transition() -> None:
    """A delayed admission can evict the oldest hour while lowering the sum and
    keeping the newest hour unchanged, all within one millisecond."""
    snap1 = {0: 100, **{hour: 1 for hour in range(1, 71)}, 72: 1}
    snap2 = {hour: 1 for hour in range(1, 73)}
    snap3 = {**snap2, 72: 2}
    line1 = _totals(A, 5, snap1)
    line2 = _totals(A, 5, snap2)
    line3 = _totals(A, 5, snap3)
    # Valid in every input order.
    for order in ([line1, line2], [line2, line1], [line3, line1, line2]):
        parsed = close_off.read_held_back(order)[A]
        assert [totals for _, _, totals in parsed] == [
            {_hour(h): c for h, c in snap.items()}
            for snap in ([snap1, snap2] if len(order) == 2 else [snap1, snap2, snap3])
        ]
    # Two lines at one millisecond with no valid transition in either order are refused.
    bad_snap2 = {**snap2, 72: 1}
    bad_snap1 = {**snap1, 72: 2}
    with pytest.raises(close_off.Refused, match="fall"):
        close_off.read_held_back([_totals(A, 5, bad_snap1), _totals(A, 5, bad_snap2)])
    with pytest.raises(close_off.Refused, match="fall"):
        close_off.read_held_back([_totals(A, 5, {1: 1, 2: 1}), _totals(A, 5, {1: 1, 3: 1})])


def test_process_history_after_last_line_is_refused() -> None:
    """last=1 is set only once after a process drains and never resets or counts again."""
    # Reviewer Finding 8: 9 settles with last=1, followed a minute later by 10 with last=0.
    with pytest.raises(close_off.Refused, match="last=0 after last=1"):
        close_off.read_held_back([_totals(A, 10, {1: 9}, last=True), _totals(A, 11, {1: 10}, last=False)])
    # Flipping last back to 0 even with unchanged totals is refused.
    with pytest.raises(close_off.Refused, match="last=0 after last=1"):
        close_off.read_held_back([_totals(A, 10, {1: 9}, last=True), _totals(A, 11, {1: 9}, last=False)])
    # Growing totals after last=1 is refused, even if last stays 1.
    with pytest.raises(close_off.Refused, match="after last=1"):
        close_off.read_held_back([_totals(A, 10, {1: 9}, last=True), _totals(A, 11, {1: 10}, last=True)])
    # Evicting an hour after last=1 is refused too.
    full_before = {hour: 1 for hour in range(-69, 3)}
    full_after = {hour: 1 for hour in range(-68, 4)}
    with pytest.raises(close_off.Refused, match="after last=1"):
        close_off.read_held_back([_totals(A, 10, full_before, last=True), _totals(A, 11, full_after, last=True)])
    # Same-millisecond contradictions with last=1.
    with pytest.raises(close_off.Refused, match="fall"):
        close_off.read_held_back([_totals(A, 10, {1: 9}, last=True), _totals(A, 10, {1: 10}, last=False)])
    with pytest.raises(close_off.Refused, match="after last=1"):
        close_off.read_held_back([_totals(A, 10, {1: 9}, last=True), _totals(A, 10, {1: 10}, last=True)])

    # Valid histories: last=0 to last=1 in the same millisecond (either order), repeated identical last=1,
    # and independent processes.
    for order in (
        [_totals(A, 40, {1: 9}, last=False), _totals(A, 40, {1: 10}, last=True)],
        [_totals(A, 40, {1: 10}, last=True), _totals(A, 40, {1: 9}, last=False)],
    ):
        assert _held(order)["held_back_at_least"] == 10
    assert _held([_totals(A, 40, {1: 9}, last=False), _totals(A, 40, {1: 9}, last=True)])["held_back_at_least"] == 9
    assert _held([_totals(A, 40, {1: 10}, last=True), _totals(A, 41, {1: 10}, last=True)])["held_back_at_least"] == 10
    assert _held([_totals(A, 40, {1: 9}, last=True), _totals(B, 41, {1: 1}, last=False)])["held_back_at_least"] == 10


@pytest.mark.parametrize(
    ("not_streaming", "messages", "kept"),
    [(0, 0, 48), (1, 0, 72), (100, 0, 72), (0, 1, 72), (0, 100, 72), (100, 100, 72)],
)
def test_a_process_keeps_the_hours_that_a_size_reads_and_its_line_stays_small(
    monkeypatch: pytest.MonkeyPatch, not_streaming: int, messages: int, kept: int,
) -> None:
    """The totals are by the hour, so a process that lives long would write a
    line that grows. It keeps the last 48 names, and 72 while requests that do
    not stream or /v1/messages requests have a share too: a day of hours of all
    three steps, more than a size lasts, and the line stays under the limit of
    one write."""
    written: list[str] = []
    monkeypatch.setattr(shape_counts, "emit", lambda text: written.append(text) or len(text))
    # The line's time is one that the test gives, as the reader's test above gives it.
    monkeypatch.setattr(shape_counts.time, "time_ns", lambda: 1_788_307_200_123_456_789)
    held = shape_counts.HELD_BACK
    monkeypatch.setattr(held, "keep", None)  # put back after the test
    for marked in (False, True):
        settings: Any = SimpleNamespace(
            fastpath_marked_settles=marked,
            fastpath_not_streaming_percent=not_streaming,
            fastpath_messages_percent=messages,
        )
        shape_counts.start_held_back(settings)
        assert held.on is marked and held.keep == kept
    assert (close_off.HELD_BACK_KEEP, close_off.HELD_BACK_KEEP_OF_MORE) == (48, 72)
    # Each step that can have a share has names of its own, the longest among them.
    steps = (8,) if kept == 48 else (8, 15, 17)
    for hours in range(100):
        for step in steps * 3:
            held.add(_hour(hours, step))
    # One of long ago, written late, is not kept in place of a later one.
    held.add(_hour(-500))
    assert held.totals().keys() == {_hour(hours, step) for hours in range(100 - kept // len(steps), 100) for step in steps}
    assert set(held.totals().values()) == {3}
    for name in held.totals():
        held._totals[name] = 999_999_999
    held.flush()
    assert len(written[-1].encode()) < shape_counts.LINE_BYTES
    assert close_off.read_held_back(written)


# --- the close-off's read of the store, and the auditor's backlog ---

# The five columns of the statement, written out here: were they taken from the reader, a name changed
# there by mistake would change here with it, and the reader would refuse the command's real answer.
FIELDS = [{"name": name, "type": {"code": code}} for name, code in (
    ("what", "STRING"), ("workspace_id", "STRING"), ("lease_id", "STRING"), ("authorization_id", "STRING"),
    ("commit_version", "INT64"))]


EMPTY: dict[str, Any] = {"transaction": {}, "undeclaredParameters": {}}


def _printed(row: list[Any]) -> list[Any]:
    """A row as gcloud prints it, without the NULLs that it ends with."""
    return row[:max((at for at, value in enumerate(row, 1) if value is not None), default=0)]


def _read(*rows: list[Any], **changes: Any) -> str:
    """The read's answer as gcloud prints it with --format=json. With no row it has no `rows`."""
    answer: dict[str, Any] = {"metadata": {"rowType": {"fields": FIELDS}, **EMPTY}}
    if rows:
        answer["rows"] = [_printed(row) for row in rows]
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
    # A first read with undecided rows cannot serve as the baseline, because an
    # undecided row can become a new waiting pack in the last read.
    escaped = _waiting(_read(_undecided("lease-1")), _read(_waits("lease-1", 8)))
    assert escaped["first_undecided"] == 1 and escaped["last_waiting"] == 1
    assert escaped["faults"] == [
        "1 rows of a drain log from before the end are undecided in the first read: "
        "begin from the first read with none undecided"
    ]
    assert _waiting(_read(_undecided("lease-1")), _read())["faults"] == [
        "1 rows of a drain log from before the end are undecided in the first read: "
        "begin from the first read with none undecided"
    ]
    # One file given twice fails when it has undecided rows.
    same_undecided = _read(_undecided("lease-1"))
    assert len(_waiting(same_undecided, same_undecided)["faults"]) == 2
    assert _waiting(_read(), _read(_undecided("lease-1"), _undecided("lease-2")))["faults"] == [
        "2 rows of a drain log from before the end are in no pack"]
    # Pack versions are stored and compared as integers, including canonical INT64 bounds.
    assert close_off.read_store(_read(_waits("lease-1", 0), _waits("lease-2", (1 << 63) - 1)), "the read") == (
        0, {("workspace-1", "lease-1", 0), ("workspace-1", "lease-2", (1 << 63) - 1)}
    )
    # A plan-only response or non-canonical version cannot close out a waiting pack.
    with pytest.raises(close_off.Refused, match="stats"):
        _waiting(_read(_waits("lease-1", 8)), _read(stats={"queryPlan": {"planNodes": []}}))
    with pytest.raises(close_off.Refused, match="canonical INT64"):
        _waiting(_read(_waits("lease-1", 8)), _read(["waiting", "workspace-1", "lease-1", None, "08"]))
    # And it prints no id.
    assert "lease" not in json.dumps(still) and "workspace-1" not in json.dumps(still)


@pytest.mark.parametrize("answer", [
    "",                                                                   # the read did not end
    _read(_waits("lease-1", 7))[:-20],
    "[]",
    json.dumps({"rows": [_waits("lease-1", 7)]}),                         # another statement's, or none
    _read(metadata=None),
    _read(metadata={"rowType": None, **EMPTY}),
    _read(metadata={"rowType": {"fields": FIELDS[:4]}, **EMPTY}),
    _read(metadata={"rowType": {"fields": [*FIELDS[1:], FIELDS[0]]}, **EMPTY}),
    _read(metadata={"rowType": {"fields": FIELDS}, **EMPTY, "partial": True}),    # a member more, at each depth
    _read(metadata={"rowType": {"fields": FIELDS, "partial": True}, **EMPTY}),
    _read(metadata={"rowType": {"fields": [{**FIELDS[0], "partial": True}, *FIELDS[1:]]}, **EMPTY}),
    _read(metadata={"rowType": {"fields": FIELDS}, **EMPTY, "transaction": {"id": "t"}}),
    _read(metadata={"rowType": {"fields": FIELDS}, **EMPTY, "undeclaredParameters": {"fields": []}}),
    _read(metadata={"rowType": {"fields": FIELDS}, **EMPTY, "transaction": None}),
    _read(metadata={"rowType": {"fields": FIELDS}}),                              # or one of the two fewer
    _read(metadata={"rowType": {"fields": FIELDS}, "transaction": {}}),
    _read(metadata={"rowType": {"fields": FIELDS}, "undeclaredParameters": {}}),
    _read(stats={"queryPlan": {"planNodes": []}}),                        # plan-only response
    _read(_waits("lease-1", 7), stats={"queryStats": {}}),
    _read(stats={}),
    _read(queryPlan={}),
    _read(values=[]),                                                     # partial result indicators
    _read(chunkedValue=True),
    _read(resumeToken="tok"),
    _read(last=False),
    _read(nextPageToken="page"),
    _read(error={"code": 4}),
    _read(rows={}),
    _read(["waiting", "workspace-1", "lease-1", None]),
    _read(["done", "workspace-1", "lease-1", None, "7"]),
    _read(["waiting", "", "lease-1", None, "7"]),
    _read(["waiting", "workspace-1", None, None, "7"]),
    _read(["waiting", "workspace-1", "lease-1", None, None]),
    _read(["waiting", "workspace-1", "lease-1", "gwa-1", "7"]),
    _read(["waiting", "workspace-1", "lease-1", None, 7]),
    _read(["waiting", "workspace-1", "lease-1", None, "08"]),             # non-canonical INT64
    _read(["waiting", "workspace-1", "lease-1", None, "00"]),
    _read(["waiting", "workspace-1", "lease-1", None, "+8"]),
    _read(["waiting", "workspace-1", "lease-1", None, "-1"]),
    _read(["waiting", "workspace-1", "lease-1", None, str(1 << 63)]),
    _read(["undecided", "workspace-1", "lease-1", None, None]),
    _read(["undecided", "workspace-1", "lease-1", "gwa-1", "7"]),
    _read(_waits("lease-1", 7), _waits("lease-1", 7)),
    _read(_waits("lease-1", 7))[:-1] + ', "rows": []}',                   # a member named twice
    _read(partial=True),                                                  # a member that the read's answer has not
    _read(errors=[{"code": 4}]),
    _read(Rows=[_undecided("lease-1")]),
    _read(_waits("lease-1", 7), warnings=[]),
], ids=["empty", "cut", "a list", "no columns", "null metadata", "null rowType", "four columns", "another order",
        "metadata member", "rowType member", "field member", "a transaction", "a parameter", "null transaction",
        "neither empty object", "no parameters object", "no transaction object", "queryPlan stats", "queryStats", "empty stats", "top queryPlan", "values", "chunkedValue", "resumeToken",
        "last", "nextPageToken", "error", "rows", "short row", "another kind", "no workspace", "no lease",
        "no version", "waiting with auth", "a number", "leading zero", "double zero", "plus sign", "negative",
        "int64 overflow", "no authorization", "undecided with version", "twice", "two rows members",
        "partial", "errors", "rows by another name", "another member"])
def test_an_answer_of_the_store_that_is_not_whole_refuses_the_read(answer: str) -> None:
    with pytest.raises(close_off.Refused):
        close_off.read_store(answer, "the read")


def test_the_reads_answer_has_its_metadata_and_its_rows_and_nothing_else() -> None:
    """gcloud prints the read's answer with its metadata, and its rows if it
    has any. An answer with nothing waiting has no rows at all, so one that
    says under another name that it is a part, or failed, or has its rows
    elsewhere, would read as nothing waiting."""
    assert close_off.read_store(_read(), "the read") == (0, set())
    assert close_off.read_store(_read(_waits("lease-1", 7)), "the read") == (0, {("workspace-1", "lease-1", 7)})
    for name, value in (("partial", True), ("errors", [{"code": 4}]), ("Rows", [_undecided("lease-1")]),
                        ("warnings", []), ("truncated", False), ("", None)):
        with pytest.raises(close_off.Refused, match="which the read's answer has not"):
            close_off.read_store(_read(**{name: value}), "the read")


def test_waiting_refuses_wrong_column_types() -> None:
    """The waiting reader validates Spanner column type codes as well as names."""
    # Reviewer Finding 11: last read declares commit_version as BYTES with zero rows.
    first = _read(_waits("lease-1", 7))
    bad_fields = [
        {"name": name, "type": {"code": "BYTES" if name == "commit_version" else "STRING"}}
        for name in close_off.READ_FIELDS
    ]
    bad_last = _read(metadata={"rowType": {"fields": bad_fields}, "transaction": {}, "undeclaredParameters": {}})
    with pytest.raises(close_off.Refused, match="columns and types"):
        _waiting(first, bad_last)

    # The names are this file's own, and the rest of the metadata is as it must be: with the right
    # columns the read is taken, so each of these is refused for its columns and for nothing else.
    names = [field["name"] for field in FIELDS]
    close_off.read_store(_read(metadata={"rowType": {"fields": FIELDS}, **EMPTY}), "the read")
    for bad_col_fields in (
        [{"name": name, "type": {"code": "STRING"}} for name in names],
        [{"name": name, "type": {"code": "INT64" if name == "what" else ("INT64" if name == "commit_version" else "STRING")}}
         for name in names],
        [{"name": name, "type": {"code": "BYTES" if name == "workspace_id" else ("INT64" if name == "commit_version" else "STRING")}}
         for name in names],
        [{"name": name} for name in names],
        [{"name": name, "type": None} for name in names],
        [{"name": name, "type": "INT64" if name == "commit_version" else "STRING"} for name in names],
        [{"name": name, "type": {"code": "INT64", "arrayElementType": {"code": "INT64"}} if name == "commit_version" else {"code": "STRING"}}
         for name in names],
    ):
        bad = _read(metadata={"rowType": {"fields": bad_col_fields}, **EMPTY})
        with pytest.raises(close_off.Refused, match="columns and types"):
            close_off.read_store(bad, "the read")


def _ages(
    *samples: tuple[int, int | str], project: str = close_off.AGE_PROJECT, end: dt.datetime = E, **changes: Any,
) -> dict[str, Any]:
    """Cloud Monitoring's answer for the auditor's oldest unacked message's age: one
    sample of (minutes after the end, seconds) each."""
    series = {
        "metric": {"type": "pubsub.googleapis.com/subscription/oldest_unacked_message_age"},
        "resource": {"type": "pubsub_subscription", "labels": {"project_id": project, "subscription_id": "auditor"}},
        "metricKind": "GAUGE",
        "valueType": "INT64",
        "points": [
            {"interval": {"startTime": _z(end + dt.timedelta(minutes=after)), "endTime": _z(end + dt.timedelta(minutes=after))},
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


def test_each_regions_auditor_is_read_by_itself() -> None:
    """A region's settle log is taken by its own auditor alone, so the age of
    another's says nothing of it, whichever the two are."""
    def of(subscription: str) -> dict[str, Any]:
        labels = {"project_id": close_off.AGE_PROJECT, "subscription_id": subscription}
        return _ages((2, 119), resource={"type": "pubsub_subscription", "labels": labels})

    assert close_off.close_age(of("auditor-us-east4"), end=E, region="us-east4") == close_off.close_age(
        of("auditor"), end=E, region="us-central1") == close_off.close_age(of("auditor"), end=E)
    for region, others in (
        ("us-central1", ("auditor-us-east4", "auditor-us-central1", "stager")),
        ("us-east4", ("auditor", "auditor-europe-west4", "stager-us-east4")),
    ):
        for other in others:
            with pytest.raises(close_off.Refused, match="not of the auditor's subscription"):
                close_off.close_age(of(other), end=E, region=region)
    for wrong in ("", "us-east4 ", "US-EAST4", "us-east4\n", "us", "auditor", "us-east4-b"):
        with pytest.raises(close_off.Refused, match="not a region"):
            close_off.close_age(of(f"auditor-{wrong}"), end=E, region=wrong)
    # The names are the ones that the nodes open (fastpath/cmd/fastpath/names_test.go).
    cases = json.loads((ROOT / "fastpath" / "testdata" / "region_names_v1.json").read_text(encoding="utf-8"))["regions"]
    assert len(cases) > 1 and close_off.AGE_REGION in {case["region"] for case in cases}
    for case in cases:
        assert close_off.auditor_of(case["region"]) == case["auditor"]


def test_an_age_is_read_only_of_an_answer_that_says_seconds() -> None:
    """Cloud Monitoring says what the values of an answer are. A sample of 2 a
    minute after the end passes as two seconds. Of an answer in minutes it is
    two minutes, which is more than the minute since the end and shows
    nothing; and an answer that says no unit says nothing of its values."""
    answer = _ages((1, 2))
    assert answer["unit"] == close_off.AGE_UNIT == "s"
    read = close_off.close_age(answer, end=E)
    assert read["faults"] == [] and read["age_seconds"] == 2
    for unit in ("min", "ms", "{not_a_unit}", "S", "", " s", "1", None, 1, ["s"]):
        with pytest.raises(close_off.Refused, match="does not say that its ages are seconds"):
            close_off.close_age({**answer, "unit": unit}, end=E)
    without = {name: value for name, value in answer.items() if name != "unit"}
    with pytest.raises(close_off.Refused, match="does not say that its ages are seconds"):
        close_off.close_age(without, end=E)


def test_an_age_is_read_only_of_points_as_the_query_gives_them() -> None:
    """A point of the runbook's query is an interval and a value, and its
    interval a start and an end. One with a member more is of an answer to
    another question (a partial one, say), and is read as no age whatever it
    says: a sample of two seconds a minute after the end would pass
    otherwise."""
    assert close_off.close_age(_ages((1, 2)), end=E)["faults"] == []
    refusal = "a point that is not as the runbook's query gives it"
    for where in ("point", "interval"):
        answer = _ages((1, 2))
        point = answer["timeSeries"][0]["points"][0]
        (point if where == "point" else point["interval"])["partial"] = True
        with pytest.raises(close_off.Refused, match=refusal):
            close_off.close_age(answer, end=E)
    # A gauge's point of this metric has its start written, equal to its end.
    answer = _ages((1, 2))
    del answer["timeSeries"][0]["points"][0]["interval"]["startTime"]
    with pytest.raises(close_off.Refused, match=refusal):
        close_off.close_age(answer, end=E)


def test_age_checks_project_and_keeps_fractional_sample_time() -> None:
    """Another project's auditor series is refused, and a fractional sample
    time is compared whole without discarding sub-seconds."""
    end = dt.datetime(2026, 12, 19, 12, 0, tzinfo=dt.UTC)
    stage_answer = _ages(
        project="stage",
        points=[{"interval": {"startTime": "2026-12-19T12:01:00Z", "endTime": "2026-12-19T12:01:00Z"},
                 "value": {"int64Value": "0"}}],
    )
    with pytest.raises(close_off.Refused, match=close_off.AGE_PROJECT):
        close_off.close_age(stage_answer, end=end)
    assert close_off.close_age(stage_answer, end=end, project="stage")["faults"] == []
    # The members that say an answer is not whole may be there and empty: the answer is whole, and read as before.
    whole = {**stage_answer, **{name: empty for name, empty in zip(close_off.NOT_WHOLE, ("", [], []), strict=True)}}
    assert close_off.close_age(whole, end=end, project="stage") == close_off.close_age(stage_answer, end=end, project="stage")
    assert close_off.NOT_WHOLE_EMPTY == ("", [], [])
    # Empty, and of its kind: anything else in its place is refused, a nothing of another kind too.
    for name, wrongs in zip(close_off.NOT_WHOLE, ((0, None, False, [], {}, "t"), (0, None, False, "", {}, [{}]),
                                                   (0, None, False, "", {}, ["r"])), strict=True):
        for wrong in wrongs:
            with pytest.raises(close_off.Refused, match=f"not whole: it has {name}"):
                close_off.close_age({**stage_answer, name: wrong}, end=end, project="stage")
    with pytest.raises(close_off.Refused, match="empty"):
        close_off.close_age(stage_answer, end=end, project="")

    # E at 12:00:00 and sample at 12:01:00.500 with age 60 satisfies 60 < 60.5.
    half_second = _ages(
        points=[{"interval": {"startTime": "2026-12-19T12:01:00.500Z", "endTime": "2026-12-19T12:01:00.500Z"},
                 "value": {"int64Value": "60"}}],
    )
    assert close_off.close_age(half_second, end=end) == {
        "end": "2026-12-19T12:00:00Z",
        "samples": 1,
        "at": "2026-12-19T12:01:00.5Z",
        "age_seconds": 60,
        "since_end_seconds": 60.5,
        "faults": [],
    }
    # Exact nanosecond precision and ordering within one second.
    nano = _ages(
        points=[
            {"interval": {"startTime": "2026-12-19T12:01:00.500Z", "endTime": "2026-12-19T12:01:00.500Z"},
             "value": {"int64Value": "60"}},
            {"interval": {"startTime": "2026-12-19T12:01:00.000000001Z", "endTime": "2026-12-19T12:01:00.000000001Z"},
             "value": {"int64Value": "60"}},
        ],
    )
    assert close_off.close_age(nano, end=end)["at"] == "2026-12-19T12:01:00.000000001Z"
    assert close_off.close_age(
        _ages(points=[{"interval": {"startTime": "2026-12-19T12:00:00.500Z", "endTime": "2026-12-19T12:00:00.500Z"},
                       "value": {"int64Value": "0"}}]),
        end=end,
    )["faults"] == []
    for ts, age in (
        ("2026-12-19T12:01:00.000Z", "60"),
        ("2026-12-19T12:01:00.500Z", "61"),
        ("2026-12-19T11:59:59.500Z", "0"),
    ):
        assert close_off.close_age(
            _ages(points=[{"interval": {"startTime": ts, "endTime": ts}, "value": {"int64Value": age}}]),
            end=end,
        )["faults"] == ["no sample after the end is less than the time since it"]


def test_age_refuses_contradictory_samples_and_non_gauge_intervals() -> None:
    """Contradictory samples at one normalized instant, non-gauge series, and
    non-instant gauge intervals are refused."""
    # Reviewer Finding 10 (case 1): two points at E+60s with ages 90 and 0.
    with pytest.raises(close_off.Refused, match="different ages"):
        close_off.close_age(_ages((1, 90), (1, 0)), end=E)
    # Same normalized instant written with different fractional precision.
    same_instant = _ages(
        points=[
            {"interval": {"startTime": _z(E + dt.timedelta(minutes=1)), "endTime": _z(E + dt.timedelta(minutes=1))},
             "value": {"int64Value": "90"}},
            {"interval": {"startTime": "2026-12-19T22:31:00.000Z", "endTime": "2026-12-19T22:31:00.000Z"},
             "value": {"int64Value": "0"}},
        ],
    )
    with pytest.raises(close_off.Refused, match="different ages"):
        close_off.close_age(same_instant, end=E)
    # Conflicting samples before E still refuse the answer even with a good sample after E.
    with pytest.raises(close_off.Refused, match="different ages"):
        close_off.close_age(_ages((-1, 90), (-1, 0), (1, 0)), end=E)
    # Identical value at the same normalized instant is accepted.
    same_value = _ages(
        points=[
            {"interval": {"startTime": "2026-12-19T22:31:00Z", "endTime": "2026-12-19T22:31:00.000Z"},
             "value": {"int64Value": "0"}},
            {"interval": {"startTime": "2026-12-19T22:31:00.000000Z", "endTime": "2026-12-19T22:31:00Z"},
             "value": {"int64Value": "0"}},
        ],
    )
    assert close_off.close_age(same_value, end=E)["faults"] == []

    # Reviewer Finding 10 (case 2): DELTA series with interval E-60s to E+60s and value 0.
    delta_series = _ages(
        metricKind="DELTA",
        points=[{
            "interval": {
                "startTime": _z(E - dt.timedelta(minutes=1)),
                "endTime": _z(E + dt.timedelta(minutes=1)),
            },
            "value": {"int64Value": "0"},
        }],
    )
    with pytest.raises(close_off.Refused, match="not a gauge"):
        close_off.close_age(delta_series, end=E)
    # Non-instant interval even when metricKind is GAUGE.
    wide_gauge = _ages(
        points=[{
            "interval": {
                "startTime": _z(E - dt.timedelta(minutes=1)),
                "endTime": _z(E + dt.timedelta(minutes=1)),
            },
            "value": {"int64Value": "0"},
        }],
    )
    with pytest.raises(close_off.Refused, match="start time is not its end time"):
        close_off.close_age(wide_gauge, end=E)
    # One nanosecond between startTime and endTime is refused.
    one_ns = _ages(
        points=[{
            "interval": {"startTime": "2026-12-19T22:31:00.000000000Z", "endTime": "2026-12-19T22:31:00.000000001Z"},
            "value": {"int64Value": "0"},
        }],
    )
    with pytest.raises(close_off.Refused, match="start time is not its end time"):
        close_off.close_age(one_ns, end=E)
    # Missing startTime, wrong or missing metricKind / valueType, and extra value fields are refused.
    no_kind = _ages((1, 0))
    del no_kind["timeSeries"][0]["metricKind"]
    no_type = _ages((1, 0))
    del no_type["timeSeries"][0]["valueType"]
    for bad in (
        _ages(points=[{"interval": {"endTime": "2026-12-19T22:31:00Z"}, "value": {"int64Value": "0"}}]),
        _ages(points=[{"interval": {"startTime": None, "endTime": "2026-12-19T22:31:00Z"}, "value": {"int64Value": "0"}}]),
        _ages((1, 0), metricKind="CUMULATIVE"),
        no_kind,
        _ages((1, 0), valueType="DOUBLE"),
        no_type,
        _ages(points=[{
            "interval": {"startTime": "2026-12-19T22:31:00Z", "endTime": "2026-12-19T22:31:00Z"},
            "value": {"int64Value": "0", "doubleValue": 99.0},
        }]),
    ):
        with pytest.raises(close_off.Refused):
            close_off.close_age(bad, end=E)


def test_non_ascii_digits_are_refused_in_every_wire_grammar(tmp_path: Path) -> None:
    """Every number and timestamp in every wire grammar requires ASCII digits."""
    # Reviewer Finding 9 (case 1): full-width digits in held-back admission year.
    fullwidth_hour = f"{HEAD}process={A} last=0 at_ms={int(_at(700).timestamp() * 1000)} " + 'totals={"step=8 admitted=\uff12\uff10\uff12\uff15-01-01T00":10}'
    with pytest.raises(close_off.Refused, match="hour of admission"):
        close_off.read_held_back([fullwidth_hour])
    # Direct close_held_back call also refuses non-ASCII admission hours.
    with pytest.raises(close_off.Refused, match="hour of admission"):
        close_off.close_held_back(
            {A: [(int(_at(700).timestamp() * 1000), False, {"step=8 admitted=\uff12\uff10\uff12\uff15-01-01T00": 10})]},
            start=S, end=E,
        )
    # Non-ASCII digits in held-back at_ms, leading zero in at_ms, and Arabic-Indic hour digits.
    good_held = _totals(A, 700, {1: 10})
    with pytest.raises(close_off.Refused):
        close_off.read_held_back([good_held.replace("at_ms=1", "at_ms=\uff11", 1)])
    with pytest.raises(close_off.Refused):
        close_off.read_held_back([good_held.replace("at_ms=", "at_ms=0", 1)])
    with pytest.raises(close_off.Refused):
        close_off.read_held_back([good_held.replace("T11", "T\u0661\u0661")])

    # Reviewer Finding 9 (case 2): non-ASCII digits in waiting commit_version.
    for bad_version in ("1\uff12", "\uff17", "1\u0662"):
        with pytest.raises(close_off.Refused, match="canonical INT64"):
            close_off.read_store(_read(["waiting", "workspace-1", "lease-1", None, bad_version]), "the read")

    # Non-ASCII digits and leading zeros in windows lines and instant().
    good_window = _window(0)
    for bad_window in (
        good_window.replace("window_start=2026", "window_start=\uff12\uff10\uff12\uff16"),
        good_window.replace("window_end=2026", "window_end=\uff12\uff10\uff12\uff16"),
        "\uff12" + good_window[1:],
        good_window.replace(".500000Z\t", ".\uff1500000Z\t"),
        good_window.replace("settles=20", "settles=\uff12\uff10"),
        good_window.replace("settles=20", "settles=020"),
        _window(0, differing=12, diff_fields="record.charge=1\uff12"),
    ):
        with pytest.raises(close_off.Refused):
            close_off.read_windows([bad_window])
    with pytest.raises(close_off.Refused):
        close_off.instant("\uff12\uff10\uff12\uff16-12-19T10:30:00Z")

    # Non-ASCII digits in age timestamps and int64Value.
    for bad_age in (
        _ages((1, "1\uff12")),
        _ages((1, "\uff10")),
        _ages(points=[{
            "interval": {"startTime": "\uff12\uff10\uff12\uff16-12-19T22:31:00Z", "endTime": "\uff12\uff10\uff12\uff16-12-19T22:31:00Z"},
            "value": {"int64Value": "0"},
        }]),
        _ages(points=[{
            "interval": {"startTime": "2026-12-19T22:31:00.\uff15Z", "endTime": "2026-12-19T22:31:00.\uff15Z"},
            "value": {"int64Value": "0"},
        }]),
    ):
        with pytest.raises(close_off.Refused):
            close_off.close_age(bad_age, end=E)

    # Non-ASCII digits in CLI count flags are rejected by argparse.
    dummy = tmp_path / "dummy.txt"
    dummy.write_text("", encoding="utf-8")
    with pytest.raises(SystemExit):
        close_off.main(["windows", "--from", _z(DAY), "--through", _z(_at(15)), "--of", "\uff11\uff10\uff10\uff10", str(dummy)])
    with pytest.raises(SystemExit):
        close_off.main(["held-back", "--from", _z(S), "--to", _z(E), "--short", "\uff12", str(dummy)])


@pytest.mark.parametrize("answer", [
    [],
    {},
    {"timeSeries": [], "unit": "s"},
    {**_ages((1, 0)), "nextPageToken": "x"},
    {**_ages((1, 0)), "executionErrors": [{"code": 3}]},
    {**_ages((1, 0)), "unreachable": ["projects/p"]},
    {"timeSeries": _ages((1, 0))["timeSeries"] * 2, "unit": "s"},
    _ages((1, 0), metric={"type": "pubsub.googleapis.com/subscription/num_undelivered_messages"}),
    _ages((1, 0), resource={"type": "pubsub_subscription", "labels": {"project_id": close_off.AGE_PROJECT, "subscription_id": "stager"}}),
    _ages((1, 0), resource={"type": "pubsub_subscription", "labels": {"project_id": "stage", "subscription_id": "auditor"}}),
    _ages((1, 0), resource={"type": "pubsub_subscription", "labels": {"subscription_id": "auditor"}}),
    _ages((1, 0), resource={"type": "pubsub_topic", "labels": {"project_id": close_off.AGE_PROJECT, "subscription_id": "auditor"}}),
    _ages((1, 0), resource=None),
    _ages(),
    _ages((1, "1.5")),
    _ages((1, "-1")),
    _ages((1, "01")),
    _ages((1, 0), points=[{"interval": {"startTime": "soon", "endTime": "soon"}, "value": {"int64Value": "0"}}]),
    _ages((1, 0), points=[{"interval": {"startTime": "2026-12-19T22:31:00Z", "endTime": "2026-12-19T22:31:00Z"}, "value": {"doubleValue": 0.0}}]),
    _ages((1, 0), points=[{"value": {"int64Value": "0"}}]),
    # An answer of another question has samples that pass too.
    {**_ages((1, 0)), "error": {"code": 503}},
    {**_ages((1, 0)), "summary": {}},
    _ages((1, 0), metric={"type": close_off.AGE_METRIC, "labels": {"state": "active"}}),
    _ages((1, 0), resource={"type": "pubsub_subscription", "labels": {
        "project_id": close_off.AGE_PROJECT, "subscription_id": "auditor", "region": "us-central1"}}),
    _ages((1, 0), resource={"type": "pubsub_subscription", "userLabels": {}, "labels": {
        "project_id": close_off.AGE_PROJECT, "subscription_id": "auditor"}}),
    _ages((1, 0), metadata={}),
    _ages((1, "\uff10")),
], ids=["a list", "nothing", "no series", "another page", "an error", "unreachable", "two series", "another metric",
        "another subscription", "another project", "no project", "another resource", "no resource", "no points",
        "a fraction", "negative", "leading zero", "no time", "no whole seconds", "no interval",
        "an error beside samples", "another member", "a label of the metric", "another label of the resource",
        "another member of the resource", "another member of the series", "a full-width count"])
def test_an_answer_of_the_monitor_that_is_not_whole_refuses_the_read(answer: Any) -> None:
    assert close_off.close_age(_ages((1, 0)), end=E)["faults"] == []
    with pytest.raises(close_off.Refused):
        close_off.close_age(answer, end=E)


@pytest.mark.parametrize("series", [[], _ages((1, 0))["timeSeries"] * 2, ["one"], None],
                         ids=["none", "two", "no object", "no list"])
def test_an_answer_that_is_not_one_series_is_refused_for_that(series: Any) -> None:
    """It has its unit, as the query gives it, so what refuses it is the
    number of its series. Without the unit it is refused for that first."""
    with pytest.raises(close_off.Refused, match="^the answer is not one time series$"):
        close_off.close_age({"timeSeries": series, "unit": "s"}, end=E)
    with pytest.raises(close_off.Refused, match="^the answer does not say that its ages are seconds"):
        close_off.close_age({"timeSeries": series}, end=E)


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
    totals.write_text("\n".join([*_steady(A, {1: 11}), ""]), encoding="utf-8")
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
    assert close_off.main(["age", "--end", _z(E), "--project", "stage", str(age)]) == 2
    assert "stage" in capsys.readouterr().err
    assert close_off.main(["age", "--end", _z(E), "--region", "us-east4", str(age)]) == 2
    assert "auditor-us-east4" in capsys.readouterr().err
    stage_age = tmp_path / "stage-age.json"
    stage_age.write_text(json.dumps(_ages((2, 30), project="stage")), encoding="utf-8")
    assert close_off.main(["age", "--end", _z(E), str(stage_age)]) == 2
    assert close_off.AGE_PROJECT in capsys.readouterr().err
    assert close_off.main(["age", "--end", _z(E), "--project", "stage", str(stage_age)]) == 0
    capsys.readouterr()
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
    # Each is in a block of commands, and begins a line of it as the shell reads the line, alone or
    # after `&&`: a character before it that only looks like a space would be a part of its name.
    blocks = [block for block in re.findall(r"^ *```bash\n(.*?)^ *```$", runbook, re.MULTILINE | re.DOTALL)
              if "scripts/fastpath/close_off.py" in block]
    commands, asked = [], []
    for block in blocks:
        read = "\n".join(as_the_shell_reads(block))
        found = re.findall(r"^(?:&& )?python3 scripts/fastpath/close_off\.py ((?:[^\n]*\\\n)*[^\n]*)", read, re.MULTILINE)
        commands += found
        # With each command, the files that its block's own read writes, and what the block sets for the shell.
        made = re.findall(rf"> ({A_FILE})(?= \\\n|\n)", read + "\n")
        asked += [(command, made, dict(re.findall(r"^([A-Z]+)=(\S+)$", read, re.MULTILINE))) for command in found]
    assert len(commands) == runbook.count("scripts/fastpath/close_off.py ") == 9
    assert sorted(command.split()[0] for command in commands) == [
        "age", "heartbeat-apart", "heartbeat-apart", "held-back", "held-back", "waiting", "windows", "windows", "windows",
    ]
    empty = tmp_path / "nothing"
    empty.write_text("", encoding="utf-8")
    # How each ends for a file with nothing in it, once every argument before the file is taken: a
    # reader of lines finds none and says what is missing, and a reader of an answer finds no JSON.
    # An argument that it does not take ends it otherwise: refused in other words, or by argparse.
    ends = {
        "windows": (1, ""),
        "held-back": (1, ""),
        "age": (2, "refused: the answer: not JSON\n"),
        "waiting": (2, "refused: the first read: not JSON\n"),
        "heartbeat-apart": (2, "refused: comparison: not JSON\n"),
    }
    # The files that the runbook's reads write, by the redirection that writes each (plus
    # apart.txt written by comparison_day.py --apart).
    written = set(re.findall(rf"> ({A_FILE})(?= \\\n|\n)", runbook))
    assert written == {
        "held.txt", "age.json", "closeoff-1.json", "windows.txt",
        "hb-comparison.json", "apart-auths-1.json", "apart-winners-1.json",
        "instances.json",  # which instances_left.py reads
    }, written
    apart_written = set(re.findall(rf"--apart ({A_FILE})", runbook))
    assert apart_written == {"apart.txt"}, apart_written
    all_written = written | apart_written
    assert [command for command, _, _ in asked] == commands
    for command, made, sets in asked:
        assert command.isascii(), command
        as_written = shlex.split(command.replace("\\\n", " "))
        # A word that the shell fills in is one that the command's own block sets, whole.
        words = [sets[word[1:]] if word.startswith("$") else word for word in as_written]
        assert not any("$" in word for word in words) and (words != as_written) == bool(sets), as_written
        files = [i for i, word in enumerate(words) if word.endswith((".txt", ".json"))]
        if words[0] == "heartbeat-apart":
            assert files and all(words[i - 1] in {"--comparison", "--apart", "--auths", "--winners"} for i in files), words
        else:
            assert files and files == list(range(len(words) - len(files), len(words))), words
        # A file is named as a read of the runbook writes it, with nothing else in its name.
        assert all(_is_a_reads_file(words[i], all_written) for i in files), words
        # And it is the file of the reader's own read: another read's would be refused, or read as nothing.
        assert _reads_its_own(words, made), (words, made)
        file_indices = set(files)
        argv = [str(empty) if i in file_indices else word for i, word in enumerate(words)]
        code = close_off.main(argv)
        said = capsys.readouterr()
        assert (code, said.err) == ends[words[0]], (words, code, said.err)
        assert code == 2 or json.loads(said.out)["faults"], words
        if words[0] == "age":
            # An answer that is one, so that the end is read too: as the block sets it, it is a time,
            # and as the word stands before the shell fills it in, it is none.
            end = close_off.instant(words[words.index("--end") + 1])
            good = tmp_path / "an-answer.json"
            good.write_text(json.dumps(_ages((2, 30), end=end)), encoding="utf-8")
            assert close_off.main([*words[: files[0]], str(good)]) == 0
            capsys.readouterr()
            assert close_off.main([*as_written[: files[0]], str(good)]) == 2
            assert "not a time" in capsys.readouterr().err
    # The control: the size's command with a time that is none ends otherwise, and a name with a
    # character before it that only looks like a space is no file's name here.
    size = shlex.split(next(c for c in commands if c.startswith("windows") and "--of" in c).replace("\\\n", " "))
    size[size.index("--through") + 1] = "bad"
    assert close_off.main([*size[:-1], str(empty)]) == 2
    assert capsys.readouterr().err not in {said for _, said in ends.values()}
    odd = "\u00a0windows.txt"
    assert _is_a_reads_file("windows.txt", written) and not _is_a_reads_file(odd, written | {odd})
    # A reader is given its own read's file: not another read's, and, where its block makes one, that one.
    assert _reads_its_own(["windows", "--of", "1000", "windows.txt"], [])
    assert not _reads_its_own(["windows", "--of", "1000", "held.txt"], [])
    assert not _reads_its_own(["held-back", "--short", "0", "held.txt"], ["windows.txt"])
    assert not _reads_its_own(["waiting", "closeoff-1.json", "age.json"], ["closeoff-1.json"])
    assert not _reads_its_own(["age", "--end", "x", "closeoff-1.json"], ["age.json"])
    # Nor is a word that begins as an option a file's name, or a file that no read writes.
    assert not _is_a_reads_file("-windows.txt", written | {"-windows.txt"})
    assert not _is_a_reads_file("other.txt", written) and _is_a_reads_file("other.txt", {"other.txt"})
    # The size's own command is held as it was reviewed, as each of the others is by its own test: the
    # reading above is not the shell's, which keeps a word's quoting, fills a word in from what was set
    # before it alone, and joins a continued line to the next with nothing between.
    (sizes,) = [block for block in blocks if "--of" in block]
    assert as_the_shell_reads(sizes) == [
        "python3 scripts/fastpath/close_off.py windows --from 2026-12-21T00:10:00Z \\",
        "--through 2026-12-21T12:31:00Z --of 1000 windows.txt",
    ]
    # A day's, a settle size's, and a heartbeat size's: each of the three forms of `windows` is there.
    forms = sorted(
        ("--day-end" in command, "--of" in command, "--size-end" in command)
        for command in commands
        if command.startswith("windows")
    )
    assert forms == [(False, False, True), (False, True, False), (True, False, False)]


A_FILE = r"[a-z0-9][a-z0-9-]*\.(?:txt|json)"


# The files that each reader is given, as the read of its kind writes them.
READS = {
    "windows": ["windows.txt"],
    "held-back": ["held.txt"],
    "age": ["age.json"],
    "waiting": ["closeoff-1.json", "closeoff-1.json"],
    "heartbeat-apart": ["hb-comparison.json", "apart.txt", "apart-auths-1.json", "apart-winners-1.json"],
}


def _reads_its_own(words: list[str], made: list[str]) -> bool:
    """Whether a reader's command uses the files of its own kind's read, those and in that
    order, and, where its block makes a file, in that one."""
    files = READS[words[0]]
    if words[0] == "heartbeat-apart":
        named = [word for word in words if word.endswith((".txt", ".json"))]
        return named == files and (not made or set(made) <= set(files))
    return words[-len(files):] == files and (not made or set(made) == set(files))


def _is_a_reads_file(word: str, written: set[str]) -> bool:
    """Whether a word of a command is a file that a read of the runbook writes, with nothing
    else in its name: not one that begins as an option does, and not one that no read writes."""
    return bool(re.fullmatch(A_FILE, word)) and word in written


def _reasons(sources: list[str]) -> list[str]:
    """The reasons that Go code declares, sorted: the string of every name that begins `Quarantine`,
    however its declaration is spaced, typed or commented. A line that gives such a name a value is
    that and no more, a plain string whole; a name that is given two values fails here, and so does
    one that is used and given none."""
    declared: dict[str, str] = {}
    used: set[str] = set()
    for source in sources:
        for line in (line.split("//")[0] for line in source.splitlines()):
            used.update(re.findall(r"\b(Quarantine\w+)\b", line))
            if re.search(r"\bQuarantine\w+\b(?:[ \t]+\w+)?[ \t]*:?=(?!=)", line):
                whole = re.fullmatch(
                    r'[ \t]*(?:(?:const|var)[ \t]+)?(Quarantine\w+)(?:[ \t]+\w+)?[ \t]*=[ \t]*"(\w+)"[ \t]*', line)
                assert whole, line
                assert declared.setdefault(whole[1], whole[2]) == whole[2], line
    assert used == set(declared), sorted(used ^ set(declared))
    return sorted(declared.values())


def _names_the_table(tree: Path) -> dict[str, list[str]]:
    """Each Go file of a tree that is no test's and names the quarantine's table outside a
    comment line, by its path in the tree, with those lines."""
    found: dict[str, list[str]] = {}
    for path in sorted(tree.rglob("*.go")):
        if path.name.endswith("_test.go"):
            continue
        lines = [line.strip() for line in path.read_text(encoding="utf-8").splitlines()
                 if "tr_lease_quarantine" in line and not line.strip().startswith("//")]
        if lines:
            found[path.relative_to(tree).as_posix()] = lines
    return found


def test_the_reader_of_the_tables_writers_finds_a_write_however_it_is_laid_out(tmp_path: Path) -> None:
    files = {
        "internal/store/settlewrite.go": 'x := spanner.Delete("tr_lease_quarantine", k)\n// of tr_lease_quarantine\n',
        "internal/store/settlewrite_test.go": 'spanner.Delete("tr_lease_quarantine", k)\n',
        # A call over several lines, a statement in SQL, and a file of the same name in another package.
        "internal/other/mend.go": 'm := spanner.Delete(\n\t"tr_lease_quarantine",\n\tspanner.Key{id},\n)\n',
        "cmd/tool/main.go": 'stmt := "DELETE FROM tr_lease_quarantine WHERE TRUE"\n',
        "internal/auditor/settlewrite.go": '\tspanner.InsertMap("tr_lease_quarantine", row)\n',
        "internal/auditor/tell.go": "// tell tells a person of a settle that is in tr_lease_quarantine\n",
    }
    for name, text in files.items():
        tmp_path.joinpath(name).parent.mkdir(parents=True, exist_ok=True)
        tmp_path.joinpath(name).write_text(text, encoding="utf-8")
    assert _names_the_table(tmp_path) == {
        "cmd/tool/main.go": ['stmt := "DELETE FROM tr_lease_quarantine WHERE TRUE"'],
        "internal/auditor/settlewrite.go": ['spanner.InsertMap("tr_lease_quarantine", row)'],
        "internal/other/mend.go": ['"tr_lease_quarantine",'],
        "internal/store/settlewrite.go": ['x := spanner.Delete("tr_lease_quarantine", k)'],
    }


def as_the_shell_reads(block: str) -> list[str]:
    """A command block's lines, for holding to what was reviewed, once
    nothing of its whitespace can change what the shell runs: a blank line
    ends a command that a backslash was to continue, and so does a space
    after the backslash. The spaces before a line are the document's, and
    nothing else is taken off it: any other character there, one that
    looks like a space too, is the shell's to read as part of a word."""
    lines = block.split("\n")
    assert lines[-1].strip(" ") == "", "what is before the closing fence is not plain spaces"
    lines = lines[:-1]
    assert lines and all(line.strip() for line in lines), "a blank line within the command"
    assert all(line == line.rstrip() for line in lines), "a line that ends in a space"
    checked = subprocess.run(  # noqa: S603 - the shell reads the block and runs nothing
        ["bash", "-n"], input=textwrap.dedent("\n".join(lines)) + "\n", capture_output=True, text=True, check=False)  # noqa: S607
    assert checked.returncode == 0, checked.stderr
    return [line.lstrip(" ") for line in lines]


def test_a_commands_lines_keep_what_is_no_plain_space() -> None:
    plain = "   gcloud read \\\n     > out.txt \\\n     && python3 reader out.txt\n"
    assert as_the_shell_reads(plain) == ["gcloud read \\", "> out.txt \\", "&& python3 reader out.txt"]
    # A space that is not one: bash reads it as the first character of the command's name.
    other = plain.replace("&& python3", "&& \u00a0python3")
    assert as_the_shell_reads(other) != as_the_shell_reads(plain)
    assert as_the_shell_reads(plain.replace("     > out", "\u00a0    > out")) != as_the_shell_reads(plain)
    assert as_the_shell_reads(plain.replace("     > out", "\t> out")) != as_the_shell_reads(plain)
    with pytest.raises(AssertionError, match="ends in a space"):
        as_the_shell_reads(plain.replace("gcloud read \\\n", "gcloud read \\\u00a0\n"))
    # What is before the closing fence, where a block is taken up to the fence itself, is the document's too.
    assert as_the_shell_reads(plain + "   ") == as_the_shell_reads(plain)
    for other_space in ("\u00a0", "\t", "\u2003"):
        with pytest.raises(AssertionError, match="before the closing fence"):
            as_the_shell_reads(plain + "  " + other_space)


# The two statements that a size and a day are closed off by, whole: the count of marked rows that a
# settle ended, and the read of what waits. A predicate more, or one fewer, reads other rows and says
# nothing of it: the answer has the same columns.
STORE_READS = {
    "AS written": [
        "gcloud spanner databases execute-sql trusted-router --instance=trusted-router-nam6 \\",
        "--project=quill-cloud-proxy --priority=low --timeout=30s --read-timestamp=2026-12-21T00:10:00Z \\",
        '--sql="SELECT COUNT(*) AS written FROM '
        "tr_gateway_authorization@{FORCE_INDEX=tr_gateway_authorization_by_mark} "
        "WHERE lease_mark = 'settle' AND settled = TRUE AND finalization_outcome = 'settled'\"",
    ],
    "> closeoff-1.json": [
        "gcloud spanner databases execute-sql trusted-router --instance=trusted-router-nam6 \\",
        "--project=quill-cloud-proxy --priority=low --timeout=30s --format=json \\",
        '--sql="'
        'WITH live AS (SELECT workspace_id, lease_id FROM tr_lease@{FORCE_INDEX=tr_lease_by_state} WHERE '
        "state IN ('open', 'draining')), won AS (SELECT p.workspace_id, p.lease_id, JSON_VALUE(w, '$.a') "
        'AS authorization_id FROM live l JOIN tr_lease_winners p ON p.workspace_id = l.workspace_id AND '
        'p.lease_id = l.lease_id CROSS JOIN UNNEST(JSON_QUERY_ARRAY(SAFE_CONVERT_BYTES_TO_STRING(p.pack), '
        "'$.winners')) AS w), drained AS (SELECT DISTINCT d.workspace_id, d.lease_id, d.authorization_id "
        'FROM live l JOIN tr_lease_drain d ON d.workspace_id = l.workspace_id AND d.lease_id = l.lease_id '
        "WHERE d.commit_ts < TIMESTAMP '2026-12-21T12:00:00Z') SELECT 'undecided' AS what, d.workspace_id, "
        'd.lease_id, d.authorization_id, CAST(NULL AS INT64) AS commit_version FROM drained d LEFT '
        'JOIN@{JOIN_METHOD=HASH_JOIN} won w ON w.workspace_id = d.workspace_id AND w.lease_id = d.lease_id '
        'AND w.authorization_id = d.authorization_id WHERE w.authorization_id IS NULL UNION ALL SELECT '
        "'waiting' AS what, workspace_id, lease_id, CAST(NULL AS STRING) AS authorization_id, "
        'commit_version FROM tr_lease_winners@{FORCE_INDEX=tr_lease_winners_by_work} WHERE work_done_at IS '
        'NULL'
        '" \\',
        "> closeoff-1.json \\",
        "&& python3 scripts/fastpath/close_off.py waiting closeoff-1.json closeoff-1.json",
    ],
}


@pytest.mark.parametrize("mark", sorted(STORE_READS))
def test_the_close_offs_statements_are_the_ones_that_were_reviewed(mark: str) -> None:
    runbook = (ROOT / "docs" / "runbooks" / "fastpath-deploy.md").read_text(encoding="utf-8")
    blocks = [block for block in re.findall(r"^ *```bash\n(.*?)^ *```$", runbook, re.MULTILINE | re.DOTALL)
              if mark in block]
    assert len(blocks) == 1
    assert as_the_shell_reads(blocks[0]) == STORE_READS[mark]


READ_WHOLE = {
    "windows": ("windows.txt", [
        "gcloud logging read 'logName=\"projects/quill-cloud-proxy/logs/fastpath_journal\"",
        'AND jsonPayload.MESSAGE:"fastpath record compare: window_start="',
        "AND timestamp>=\"2026-12-20T12:00:00Z\"' \\",
        "--project=quill-cloud-proxy --limit=5000 \\",
        "--format='value(timestamp,jsonPayload.MESSAGE)' > windows.txt \\",
        '&& lines=$(wc -l < windows.txt) && test "$lines" -lt 5000 \\',
        "&& python3 scripts/fastpath/close_off.py windows --from 2026-12-20T12:00:00Z \\",
        "--through 2026-12-21T12:31:00Z --day-end 2026-12-21T12:00:00Z windows.txt",
    ]),
    "held-back": ("held.txt", [
        "gcloud logging read 'resource.type=\"cloud_run_revision\"",
        'AND textPayload:"metric=settle_held_back"',
        'AND timestamp>="2026-12-21T00:10:00Z" AND timestamp<="2026-12-21T12:00:00Z"\' \\',
        "--project=quill-cloud-proxy --limit=200000 --format='value(textPayload)' > held.txt \\",
        '&& lines=$(wc -l < held.txt) && test "$lines" -lt 200000 \\',
        "&& python3 scripts/fastpath/close_off.py held-back --from 2026-12-21T00:10:00Z \\",
        "--to 2026-12-21T12:00:00Z --short 0 held.txt",
    ]),
}


@pytest.mark.parametrize("reader", sorted(READ_WHOLE))
def test_lines_are_read_whole_or_their_reader_does_not_run(tmp_path: Path, reader: str) -> None:
    """Lines of a log come newest first, so a read that its limit cut off has
    lost the oldest, and a read that failed has what it had. Either can leave
    a window with its last line alone, which may say less than an earlier one
    did, or a process without the earlier line that shows its total to have
    fallen. So each of the runbook's two commands that read lines runs its
    reader only after a read that exited 0 with fewer lines than its limit:
    run here as it is written, with a read and a reader that stand in for the
    real ones. And each is what was reviewed, its filter and what it prints
    of an entry too: a filter that left lines out would leave no trace."""
    file, reviewed = READ_WHOLE[reader]
    runbook = (ROOT / "docs" / "runbooks" / "fastpath-deploy.md").read_text(encoding="utf-8")
    blocks = [
        block for block in re.findall(r"^ *```bash\n(.*?)^ *```$", runbook, re.MULTILINE | re.DOTALL)
        if "gcloud logging read " in block and f"close_off.py {reader} " in block
    ]
    assert len(blocks) == 1
    block = textwrap.dedent(blocks[0])
    assert as_the_shell_reads(blocks[0]) == reviewed
    limits = re.findall(r"--limit=(\d+)", block)
    held = re.findall(rf'&& lines=\$\(wc -l < {re.escape(file)}\) && test "\$lines" -lt (\d+) \\\n', block)
    assert len(limits) == 1 and held == limits, (limits, held)
    limit = int(limits[0])
    # The read, then the count of its lines, then the reader: each only after the one before.
    order = [block.index(part) for part in (
        "gcloud logging read ", f"> {file} \\\n", f"&& lines=$(wc -l < {file})",
        f"&& python3 scripts/fastpath/close_off.py {reader} ")]
    assert order == sorted(order) and ";" not in block and "||" not in block
    stubs = tmp_path / "bin"
    stubs.mkdir()
    (stubs / "gcloud").write_text('#!/bin/sh\nyes line | head -n "$LINES_OUT"\nexit "$READ_EXIT"\n', encoding="utf-8")
    (stubs / "python3").write_text('#!/bin/sh\necho "$@" > "$RAN"\n', encoding="utf-8")
    # A count that failed on the way has what it had counted.
    (stubs / "wc").write_text('#!/bin/sh\nPATH=/usr/bin:/bin wc "$@"\nexit "$COUNT_EXIT"\n', encoding="utf-8")
    for stub in stubs.iterdir():
        stub.chmod(0o755)
    for lines, code, count, runs in (
        (limit - 1, 0, 0, True), (0, 0, 0, True), (limit, 0, 0, False), (limit - 1, 1, 0, False), (0, 1, 0, False),
        (limit - 1, 0, 1, False),
    ):
        work = tmp_path / f"{lines}-{code}-{count}"
        work.mkdir()
        ran = work / "ran"
        done = subprocess.run(  # noqa: S603 - the runbook's own command, with stand-ins on its PATH
            ["bash", "-c", block], cwd=work, capture_output=True, text=True, check=False,  # noqa: S607
            env={"PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}", "LINES_OUT": str(lines), "READ_EXIT": str(code),
                 "COUNT_EXIT": str(count),
                 "RAN": str(ran)})
        assert ran.exists() is runs, (lines, code, done.stderr)
        assert (done.returncode == 0) is runs, (lines, code, done.returncode)
        if runs:
            assert ran.read_text(encoding="utf-8").split()[:2] == ["scripts/fastpath/close_off.py", reader]
            assert ran.read_text(encoding="utf-8").split()[-1] == file
    flat = " ".join(runbook.split())
    for sentence in (
        "The reader runs only if the read exited 0 and gave fewer lines than its limit.",
        "The read gives the newest lines first, so one that its limit cut off has lost the oldest, and with them "
        "an earlier line of a window, which can say what a later one no longer does: read again with a higher "
        "`--limit`, and the same number in the `test`.",
        "The reader of these lines runs only if their read exited 0 and gave fewer lines than its limit, as the "
        "windows' does in \"Closing off a day, or a size\"; for a read that its limit cut off, read again with a "
        "higher `--limit`, and the same number in the `test`.",
        "The command refuses lines that are not whole, and a process whose total is lower in a later line than "
        "in an earlier one: a total only rises.",
        "The read gives the newest lines first, so one that failed, or that its limit cut off, can have lost the "
        "earlier line that shows a total to have fallen, and the reader does not run after such a read. With "
        "every line there the number is never too large.",
    ):
        assert flat.count(sentence) == 1, sentence
    # The old words took a lost line for one that only lowers the number.
    assert "a line that the read lost only lowers the number" not in flat
    # And no other text of the reader's says so of the sum.
    for said in ("scripts/fastpath/close_off.py", "docs/runbooks/fastpath-terminal-counts.md"):
        assert "read lost only" not in " ".join((ROOT / said).read_text(encoding="utf-8").split()), said


def test_the_runbook_says_what_the_reader_does_not_read() -> None:
    """What closes a day off and is no argument of the reader is in the
    runbook as a step: the half of the days before, the searches for the lines
    that allow a short record, and what going back waits for."""
    runbook = " ".join((ROOT / "docs" / "runbooks" / "fastpath-deploy.md").read_text(encoding="utf-8").split())
    start = runbook.index("### Closing off a day, or a size")
    closing = runbook[start : runbook.index("A day that counts has more to it (section 8.1)", start)]
    for sentence in (
        # The share of the days before is the design's, and no number of one day.
        "A gate's day has one number more, which the command does not read. Once the comparison has run a day, "
        "the day's `in_day.compared` is at least half the mean of that number over the days that it has run "
        "before, up to seven of them (section 8.1): each day's answer is kept for that. A comparison's first day "
        "has the thousand alone.",
        # A line is written when it is, and not within the window that it is of.
        "Neither is searched for by the windows' own times.",
        "its lines are taken from S to the time of the read above, with no earlier end, and of them those whose "
        "`window_start` is of a window that counts.",
        "A service writes its line as the settle is sent, which can be before the window in which its winner's "
        "work was done, and before S: its lines are taken from a day before S.",
        "A line that a search does not reach leaves its record named by nobody, so a search that is too narrow "
        "fails the day and never passes it.",
        "Each search has its `timestamp>=` in the filter and a `--limit` above what it returns, and not the "
        "`--freshness` and the limits of the commands in \"Turning the full record on\", step 5, which are for a "
        "look at the last day:",
    ):
        assert sentence in closing, sentence
    # The design has the half, as the runbook says that it has.
    design = " ".join((ROOT / "docs" / "design" / "fast-admission-terminals.md").read_text(encoding="utf-8").split())
    assert ("once it has run a day, at least half what it did on the mean day of those it has run, up to seven."
            in design[design.index("#### A day that counts") :])
    # Going back: the tests of the fleet ask nothing with the setting off, the
    # unit goes back and the binary does not, and no node is given a release
    # from before the mark.
    back = runbook[runbook.index("ask what they ask only while the setting is on") - 200 :]
    for sentence in (
        "The fleet's tests (`tests/test_fastpath_marked_settles_fleet.py`) ask what they ask only while the "
        "setting is on, so this change and 7's leave them as they are, and turning the setting on again asks it "
        "all again.",
        "7. Only then, and no sooner than R, do nodes whose unit has no `-write-settles` take over, on the "
        "release that the nodes run or a later one",
        "R is of the time at which the count of 3 first read 0, closed off as a day's end is: steps 1 and 2 of "
        "\"Closing off a day, or a size\" with that time as E, until the command of step 2, given the first list "
        "and the last read, exits 0. R is when that last read returned.",
        "A pack with a marked settle can wait for another winner's record after its own row was written, and "
        "its work is an auditor's that writes settles.",
        "The count of 3 does not see that, and `pending_work_overdue` says it of a pack once an hour at most "
        "from each auditor that sees it, so an hour without it does not show that the pack is done.",
        "R does: every pack that waited when the count read 0 had its work done by R, and no marked settle is "
        "written after that, so from R on no pack is left for an auditor that writes none.",
        "The unit goes back and the binary does not: the nodes are made anew from the startup script without "
        "the flag, with the pin as it is.",
        "No node and no load generator is given a release from before the mark by this runbook, at any time "
        "after the first mark.",
        "Such a release opens no envelope that has an admission (`fastpath/internal/frontdoor/envelope.go`), and "
        "Python puts one into the envelope of every hold of a workspace whose settles are marked, of its "
        "unmarked rows too.",
        "A refill that waits for its booking in `tr_settle_outbox` asks `/v1/disposition` with its row's "
        "envelope each time it is tried, for as long as it waits, and an older front door would refuse it each "
        "time, so that it went on waiting.",
        "An older comparer would read a marked row's envelope as broken: a `fastpath_envelope` difference, and "
        "`record_compare_diff` for a settle that was right.",
        "Going further back is not a step of this text: it is a change of its own, reviewed as one, that first "
        "shows that nothing names such an envelope.",
    ):
        assert sentence in back, sentence
    # What the order is for, with no older release of a node in it.
    stopping = runbook[runbook.index("### Stopping, and going back") : runbook.index("## Turning the fleet audit on")]
    for sentence in (
        "**Neither setting below goes off, and the nodes' unit does not go back, while a marked row is open or "
        "could still be inserted.**",
        "an auditor whose unit lacks `-write-settles` writes no marked settle. No node's release goes back at all (7).",
        "While a router has the setting on, every node writes settles: the fleet's tests hold that of the "
        "repository, and this gate holds it of what runs, before 7 takes the flag from the nodes.",
    ):
        assert sentence in stopping, sentence
    assert "older front door refuses" not in stopping and "nothing to say that the refill is stuck" not in runbook
    # No wait is counted for an older release's comparer: none takes over.
    assert "two hours" not in back[: back.index("## Turning the fleet audit on")]
    assert "older pin" not in back[: back.index("## Turning the fleet audit on")]
    # The wait does not begin at a count or at an hour without a page: neither shows a pack done.
    assert "first read 0 with no `pending_work_overdue` since" not in back
    # What "once an hour at most" stands on: the reminder of a pack that waits.
    pending = (ROOT / "fastpath" / "internal" / "auditor" / "pending.go").read_text(encoding="utf-8")
    assert re.findall(r"^const overdueAgain = (.+)$", pending, re.MULTILINE) == ["time.Hour"], "see the runbook's step 7"
    # "From each auditor that sees it": when a pack was last told of is kept in
    # the process that told it, so two auditors can each say it in one hour.
    assert re.search(r"^\ttold +map\[string\]time\.Time$", pending, re.MULTILINE)
    assert "(!again || now.Sub(told) >= overdueAgain)" in pending
    # What "opens no envelope that has an admission" stands on: a front door
    # writes an opened envelope out again and takes it only if that gives the
    # bytes that were sealed, and a release from before the mark has no
    # admission to write.
    envelope = (ROOT / "fastpath" / "internal" / "frontdoor" / "envelope.go").read_text(encoding="utf-8")
    assert re.search(r'^\tAdmission string `json:"r,omitempty"`$', envelope, re.MULTILINE)
    assert "if again, err := json.Marshal(e); err != nil || !bytes.Equal(again, payload) {" in envelope
    # What "asks `/v1/disposition` with its row's envelope" stands on.
    refills = (ROOT / "src" / "trusted_router" / "services" / "refill_followups.py").read_text(encoding="utf-8")
    assert "    envelope = authorization.fastpath_envelope\n" in refills
    assert "answer = client.disposition(envelope=str(envelope), row=" in refills


def test_going_back_reads_the_count_and_the_table_each_for_what_it_says() -> None:
    """The count of open marked rows is of authorizations, and the table is of
    entries: neither says the other's. A kept settle's authorization can be
    open, settled or missing whatever its entry's reason, and only an open
    marked one is in the count. So going back reads the table itself, by its
    key, before a node without the flag is made, and takes it for what is
    there at that read: not for every settle that was ever kept."""
    whole = (ROOT / "docs" / "runbooks" / "fastpath-deploy.md").read_text(encoding="utf-8")
    section = whole[whole.index("### Stopping, and going back") : whole.index("## Turning the fleet audit on")]
    flat = " ".join(section.split())
    for sentence in (
        "3. Wait until no marked row is open (the count above is 0). That count is of authorizations, and it is "
        "not the quarantine's.",
        "A settle that the auditor kept in `tr_lease_quarantine` holds the count above 0 only while its "
        "authorization is open and marked: mend that one first (`fastpath-alerts.md`, `settle_quarantined`).",
        # A reason is of the read that kept the entry, and the count of the rows as they are.
        "An entry's reason is of the read that kept it, and the count is of the rows as they are now.",
        "Whether an entry's authorization is in the count is read of the authorization, by its key, and not of "
        "the entry's reason.",
        "The close-off of 7 passes with entries there: 7 reads the table itself.",
        "4's count is of follow-ups and has nothing of the table either: a follow-up that was written with the "
        "rows of a settle kept as `usage_unbooked` waits in 4's count as any settle's does, whatever becomes of "
        "the entry, and what it asks can be replaced by a later settle's asking before it is made.",
        "No follow-up of its key's windows was written, since its usage was not booked on the key: those are "
        "for the change that books it.",
        # A census that goes on failing for a kept settle is mended before the count is waited for.
        "Where it goes on exiting 3 for a row that does not finish, the row may be a marked one whose settle the "
        "auditor kept: an entry of `tr_lease_quarantine` whose authorization is open and marked is not written "
        "by Python, and nothing says that an auditor will come to it again (`fastpath-alerts.md`, \"Mending a "
        "kept settle\"), so the census can say the same until it is mended.",
        # A mend is a change of its own, and neither text has rules for one.
        "Read the table by the read of 7. Each entry whose authorization is open and marked is mended by a "
        "change of its own (`fastpath-alerts.md`, \"Mending a kept settle\"), and going back waits for that: "
        "this text has no rules for a mend. Then run the whole guarded census again with the same T.",
        "An entry that is gone does not say that its settle is written. The two reads of the table in 7 are made "
        "all the same.",
        "What the table holds is written down before the nodes change. After R, read "
        "`tr_lease_quarantine` whole, a page at a time by its key, with `\"\"` for AFTER and then the last id of "
        "the page before, until a page has fewer than a hundred rows:",
        # The read is of what is there, and does not say that it has every settle that was ever kept.
        "The table holds nothing while all is well. What it holds at this read is not every settle that was ever "
        "kept: an entry can have gone since with no mend (`fastpath-alerts.md`, \"Mending a kept settle\"), and "
        "of those only their alerts can tell, which not every entry has (`fastpath-alerts.md`, "
        "`settle_quarantined`).",
        "Whether a marked row is still open is for the count of 3 to say, and not for this read.",
        "Each entry that is there is taken as its `settle_quarantined` says (`fastpath-alerts.md`), one at a "
        "time, and written down with its reason and what was done, before a node without the flag is made: such "
        "a node knows nothing of the table, so nothing tells of an entry again, and none goes or changes by "
        "itself.",
        "An entry that is written down so can stay in the table, as one that says `usage_unbooked` does "
        "whatever was booked since; one that is not written down cannot.",
        "A node with the flag can write an entry, or change one, for as long as it runs, also after this read "
        "has passed the entry's key.",
        "So the table is read the same way once more, ten minutes after the last node with the flag is off, and "
        "has no entry then that is not written down as it is then.",
    ):
        assert sentence in flat, sentence
    # And the census's own words for a row that stays open point there.
    assert " ".join(whole.split()).count(
        "inspect any row that remains open longer: a marked one whose settle the auditor kept in "
        "`tr_lease_quarantine` can stay open until it is mended, as \"Stopping, and going back\" says in its "
        "step 2), then rerun the complete guarded `lease-census` block above with the same `T`") == 1
    assert "None of those is in the count" not in flat and "has no authorization, and" not in flat
    # No reason is said to show how an authorization stood, and no limit to be all that keeps an alert back.
    for gone in ("had no authorization then", "had a settled one", "where the limit of alerts was not reached"):
        assert gone not in " ".join(whole.split()), gone
    assert "by the rules of" not in flat and "An entry that a person mended" not in flat
    # The old sentence took the count for the table's.
    assert "stays open until it is written" not in flat
    # The read is one statement, by the table's key from the last id on, a hundred at a time:
    # a page is a seek, and no statement reads the table from its beginning to its end.
    reads = [block for block in re.findall(r"^ *```bash\n(.*?)^ *```$", section, re.MULTILINE | re.DOTALL)
             if "tr_lease_quarantine" in block]
    assert [as_the_shell_reads(block) for block in reads] == [[
        'AFTER=""',
        "gcloud spanner databases execute-sql trusted-router --instance=trusted-router-nam6 \\",
        "--project=quill-cloud-proxy --priority=low --timeout=10s \\",
        '--sql="SELECT authorization_id, reason, quarantined_at FROM tr_lease_quarantine '
        "WHERE authorization_id > '$AFTER' ORDER BY authorization_id LIMIT 100\"",
    ]]
    schema = (ROOT / "fastpath" / "schema" / "fastpath.sql").read_text(encoding="utf-8")
    table = schema[schema.index("CREATE TABLE tr_lease_quarantine (") :]
    table = table[: table.index(";") + 1]
    assert table.endswith(") PRIMARY KEY (authorization_id);")
    for column in ("  authorization_id STRING(64) NOT NULL,\n", "  reason STRING(32) NOT NULL,\n",
                   "  quarantined_at TIMESTAMP NOT NULL OPTIONS (allow_commit_timestamp=true),\n"):
        assert column in table, column
    # The reasons are the writer's, and the alerts' text is where each is taken up.
    writer = (ROOT / "fastpath" / "internal" / "store" / "settlewrite.go").read_text(encoding="utf-8")
    alerts = (ROOT / "docs" / "runbooks" / "fastpath-alerts.md").read_text(encoding="utf-8")
    for reason in ("usage_unbooked", "row_missing", "row_settled_otherwise"):
        assert f'= "{reason}"\n' in writer and f"`{reason}`" in alerts
    # Going back names one reason, the one whose entry stays whatever is booked, and says of no other
    # how its authorization stood.
    assert "`usage_unbooked`" in flat and "`row_missing`" not in flat and "`row_settled_otherwise`" not in flat
    assert "read the table a page at a time by its key, which holds nothing while all is well" in alerts
    # Neither text says what a pass does with an entry, or that none comes to it: that is the code's,
    # and the texts say only that an entry can change or go with no mend.
    for gone in ("tried by nothing again", "since the settle is written", "is begun on by no pass",
                 "keeps it again while", "begins on the entry again", "An entry goes by itself when",
                 "goes by no pass", "Every settle that was kept is accounted for", "so what that work kept is in"):
        assert gone not in flat and gone not in alerts, gone
    assert ("An entry that does not say `usage_unbooked` can go, or come to say another reason, with no mend: so "
            "one that is gone does not say that its settle is written. |") in alerts


def test_what_was_held_back_is_not_said_to_be_all_compared() -> None:
    """A record that Python sent short was not compared, and no line says
    whose it was: a held-back settle's, or another's. Both descriptions of
    the count say that the short ones are taken off the sum, as the command
    does, and that what is left is the least that were held back and compared,
    not a count of them. And a settle that was admitted in a size is said to
    be in a window of the size's, not to have been compared in it."""
    told = " ".join((close_off.__doc__ or "").split())
    assert ("A record that Python sent short was not compared, and no line says whose it was, a held-back settle's "
            "or another's: `--short` is how many Python sent short (the `python_short` that `windows` prints), "
            "each is taken off, and what is left is the least that were held back and compared, and no count of "
            "them. Left at 0, it takes none off.") in told
    assert "held back and compared in the size" not in told and "so it is in a window of the size's" in told
    counts = " ".join((ROOT / "docs" / "runbooks" / "fastpath-terminal-counts.md").read_text(encoding="utf-8").split())
    assert ("A record that Python sent short was not compared, and no line says whose it was: it may be one of "
            "those, or a settle's that was not held back. So the sum less every record that Python sent short "
            "(`--short`, the `python_short` of the `windows` command; left at 0 it takes none off) is the least "
            "that were held back and compared, and no count of them.") in counts
    assert "and compared in that size, never a share" not in counts and "the count of those compared" not in counts
    assert "so one admitted after a size began is in a window of that size." in counts
    deploy = " ".join((ROOT / "docs" / "runbooks" / "fastpath-deploy.md").read_text(encoding="utf-8").split())
    assert ("so a settle that was admitted after S is in a window of this size, however long after that its row "
            "was written; one that was admitted before S may be in a window before it") in deploy
    assert "so the time at which a settle was counted says nothing of the window that it is in." in counts
    assert ("One that they count as `settle_already_decided`, whose answer was the authorization's disposition "
            "and no win of its own, is not among them: the count is of no more than were written, and can be of "
            "fewer.") in deploy
    design = " ".join((ROOT / "docs" / "design" / "fast-admission-terminals.md").read_text(encoding="utf-8").split())
    assert ("since a settle admitted then is in one of its windows, whenever its row was written, and was compared "
            "there unless its record came short.") in design
    assert ("and not one whose answer was the authorization's disposition and no win of its own "
            "(`settle_already_decided`), so the count is of no more than were written and can be of fewer") in design
    assert "the routers count as they write each" not in design
    # And what a size holds its late settles to is a share of that thousand, as the runbook's step says.
    assert ("So a size's thousand is read from the marked rows themselves, and the late settles of its windows "
            "are held to a hundredth of it (`docs/runbooks/fastpath-deploy.md`, \"Marking settles\").") in design
    assert "late is held against the marked ones alone" not in design
    services = ROOT / "src" / "trusted_router" / "services"
    wire = " ".join((services / "leased_wire.py").read_text(encoding="utf-8").split())
    assert ("since the lease's auditor takes each as it does any other, comparing it unless its record came short, "
            "and keeps no count of its own of whose they are.") in wire
    assert "so one that was admitted after a size began is in a window of that size, however long this write took" in wire
    # The words are the counter's own, and say nothing of when a record is written: a marked one's need not be yet.
    assert ("A leased settle, counted where the module's text says: one the lease let win, or, `closed`, one "
            "whose answer was the authorization's disposition and no win of its own. A marked one's records are "
            "the auditor's to write, and need not be written yet.") in wire
    assert "were just written" not in wire
    # What leaves a settle out is the answer that it had, and not when the lease's books came to hold its win.
    for text in (deploy, design, wire):
        assert "books already held" not in text
    shapes = " ".join(line.strip().lstrip("#").strip()
                      for line in (services / "shape_counts.py").read_text(encoding="utf-8").splitlines())
    assert "a settle that was admitted then is in a window of the size's." in shapes
    for text in (told, counts, deploy, design, wire, shapes):
        for gone in ("compared in a window", "compared in one of its windows", "the window it was compared in",
                     "compares each as it does any other"):
            assert gone not in text, gone


def test_the_table_of_kept_settles_is_read_whole_before_the_first_mark() -> None:
    """A node with the flag keeps entries from its first day, before
    anybody is marked, and not every entry is told of. So the last thing
    before the first mark is the table itself, read by the one statement
    that going back has for it."""
    whole = (ROOT / "docs" / "runbooks" / "fastpath-deploy.md").read_text(encoding="utf-8")
    section = whole[whole.index("## Marking settles\n") : whole.index("### Closing off a day, or a size\n")]
    before = section[section.index("**Everything that reads a mark is live before the first one.**") :
                     section.index("**Then mark**")]
    # It is the last of the list, after the rest of the design's gate.
    numbered = re.findall(r"^(\d)\. ", before, re.MULTILINE)
    assert numbered == ["1", "2", "3", "4", "5"], numbered
    last = " ".join(before[before.index("\n5. ") :].split())
    assert last == (
        "5. Last, `tr_lease_quarantine` is read whole, by the read of \"Stopping, and going back\", step 7, from "
        "`\"\"` on until a page has fewer than a hundred rows. A node with the flag keeps entries there from its "
        "first day, of settles that nobody marked, and an entry can be there that no alert told of. Each entry is "
        "taken as its `settle_quarantined` says (`fastpath-alerts.md`) and written down with its reason and what "
        "was done. Nobody is marked before this read is made and its entries are written down so. An entry that "
        "is found later, and is not among those, was not in what this read saw, which does not say when it was "
        "kept: a node can keep one while the pages are read, below the last id that a page ended at."
    )
    # A drain's row with no beat is not only one that has never run.
    listed = " ".join(before.split())
    assert listed.count(
        "A row with no `last_beat_at` has no pass that ended well written down: the drain has never run, a "
        "failure of the store's ended each pass that it made, or the write of its beat failed or has not reached "
        "the page's store yet. It is read again.") == 1
    assert "is a drain that has never run, or one whose first beat" not in listed
    # The read that it names is there, in that step, and is the only statement in marking that reads the table.
    back = whole[whole.index("### Stopping, and going back") : whole.index("## Turning the fleet audit on")]
    seventh = back[back.index("\n7. ") : back.index("\n8. ")] if "\n8. " in back else back[back.index("\n7. ") :]
    assert seventh.count("FROM tr_lease_quarantine WHERE authorization_id > '$AFTER' ORDER BY authorization_id LIMIT 100") == 1
    # It is the only one that marking has. The settle route's weight steps read the table too, for an
    # emptiness check of their own ("Raising the settle route weight", step 5), which is not this read.
    marking = whole[whole.index("## Marking settles\n") : whole.index("## Turning the fleet audit on")]
    assert marking.count("FROM tr_lease_quarantine") == 1
    start = whole.index("## Raising the settle route weight\n")
    weight = whole[start : whole.index("\n## ", start + 1)]
    assert whole.count("FROM tr_lease_quarantine") == marking.count("FROM tr_lease_quarantine") + weight.count(
        "FROM tr_lease_quarantine")
    # The auditor keeps an entry whether or not anybody is marked: the writer reads no setting.
    writer = (ROOT / "fastpath" / "internal" / "store" / "settlewrite.go").read_text(encoding="utf-8")
    for setting in ("MarkWorkspaces", "MarkPercent", "os.Getenv"):
        assert setting not in writer, setting
    # A settle is timed by its pack, kept or written. The text does not say that a kept one is in no
    # count of late ones, that a short one is not taken away, or that one is sure to page.
    flat = " ".join(section.split())
    for sentence in (
        "A settle is timed to when its pack's work is done (`work_done_at`), which is once the work of every "
        "winner of the pack is done: for a marked settle that is no sooner than the first writing or keeping of "
        "it by an auditor (`settle_quarantined`), and can be later, since a winner's work is more than its rows "
        "(`fastpath/internal/auditor/pending.go`).",
        "As 2's count, this one is of the settles of the windows that count, and of no row of N by name: a row of "
        "N whose pack's work was done before S is in neither.",
        "So a marked settle with a full record that was timed is in `over_30s` where its pack's work was done 30 "
        "seconds or more after a front door began to publish it, whether the auditor wrote it or kept it; one "
        "that was not timed is in `untimed`, which fails the size by itself; and the time at which a mend writes "
        "a kept one's rows at last is in no count.",
        "What says that one was kept is its alert, or the table while its entry is there.",
        "That neither does is not to say that none was kept: an entry can go, and not every entry has an alert "
        "(`fastpath-alerts.md`, `settle_quarantined`).",
        # The second number is a count: it pairs no row with a comparison, and says so.
        "2. *As many were compared, and none was counted as differing.*",
        "That is a count, and it pairs no row of N with a comparison.",
        "A row is in the window in which its pack's work was done, and not in the one in which it was written.",
        "And one that was written just after S can be of a pack whose work another auditor had done just before "
        "S, in a window before the first that counts, which this gate does not read.",
        "A difference of a kind that the comparer takes for no fault is counted as compared and not as "
        "`differing` (`harmless`, `fastpath/internal/auditor/compare.go`), and this gate passes with those.",
        "So the gate says that the windows that count were whole, counted nothing as `differing`, "
        "`record_missing` or `row_missing`, and compared no fewer than N and the ten, and not that each row of N "
        "is among them.",
        # The third is of what the windows show, and says nothing of a row of N that is in none.
        "So the sum is of the late settles that the windows that count do not say were short, whoever's they "
        "are, held to a hundredth of N.",
        "It may fail a size for the others', and it does not say that 99 of each hundred rows of N were written "
        "in 30 seconds: a row of N that is in neither count can have been late.",
        "The comparer's shares are of every settle on a lease, marked or not, and do not show them: what each "
        "of the four is a count of is said with it.",
        "A marked settle whose record came short is taken away with the other short ones where it was late.",
        "The auditor writes none from a short record, and keeps it (`settle_quarantined`): that is not for this "
        "sum to say.",
    ):
        assert flat.count(sentence) == 1, sentence
    # The comparer's own account of its times is what the text goes by: every one is of the pack's time.
    compare = (ROOT / "fastpath" / "internal" / "auditor" / "compare.go").read_text(encoding="utf-8")
    assert ("// p99_ms and max_ms are of work_done_at less that time, the two counts exactly") in compare
    assert compare.count("s.lag, s.timed = w.time(winner.AuthorizationID, origin.PublishBegan, pack.WorkDoneAt)") == 1
    # And a difference that it takes for no fault is one of the compared, and none of the differing.
    assert compare.count("\t\tcase c.harmless:\n\t\t\tw.compared++\n\t\t\tw.harmless++\n\t\t\treturn\n") == 1
    for gone in ("none differed", "had no difference", "holds the marked ones to the 99%", "They were written in time",
                 "each is read of the marked ones"):
        assert gone not in flat, gone
    assert len(re.findall(r"\bw\.time\(", compare)) == 1
    for gone in ("One that it kept is not, however long", "is not among those taken away for being short",
                 "it is in the table, and pages", "A pack is done only once its marked settles' rows are written",
                 "*Each was compared", "so a complete window left none out", "once the auditor has written it or kept it"):
        assert gone not in whole, gone


def test_a_kept_settle_has_no_rules_for_a_mend_and_no_account_of_the_auditor() -> None:
    """A mend of a kept settle is a change of its own. The text has no rules
    for one, and no account of what the auditor does around an entry: that
    is the code's, which the text names. What it says is for whoever reads
    the table: an entry can change or go with no mend, so a settle's rows say
    how it stands, and its entry does not."""
    alerts = (ROOT / "docs" / "runbooks" / "fastpath-alerts.md").read_text(encoding="utf-8")
    section = alerts[alerts.index("## Mending a kept settle\n") : alerts.index("## Retirement overdue\n")]
    # The section whole: a sentence more of what a pass does is a sentence to hold to the code.
    assert " ".join(section.split()) == (
        "## Mending a kept settle "
        "A settle that the auditor kept (`settle_quarantined`) and whose authorization is open and marked is not "
        "written by Python, which does not write the settle that a lease says won for a marked authorization, and "
        "nothing says that an auditor will come to it again: it can stay open until it is mended. A day on which "
        "`settle_quarantined` fired is not a day that counts for a wider mark (`fastpath-deploy.md`, \"Marking "
        "settles\"). That it did not fire does not say that none was kept: the kinds' row says when no alert "
        "tells of an entry. "
        "This text has no procedure for mending one and no rules for it, and no settle is written from it. A mend "
        "is a change of its own: written for the entry at hand, from what was read of it, from the design "
        "(`docs/design/fast-admission-terminals.md`, 4.4 and 4.5) and from the code as it is then, with its "
        "tests, and reviewed as any change to the money path is. No tool writes a settle by hand. Until that "
        "change is made nobody changes the entry or its rows by hand: they are read, each by its key, and written "
        "down. "
        "Nor does this text say what the auditor does around an entry by itself. That is the settle writer's and "
        "the pending work's (`fastpath/internal/store/settlewrite.go`, and `pending.go` and `settlerows.go` in "
        "`fastpath/internal/auditor`), with their tests, and a mend is written against them as they are at its "
        "commit: an account of them here would be shorter than they are, and wrong somewhere. One thing of it is "
        "for whoever reads the table: "
        "**An entry can change, or go, with no mend**, unless it says `usage_unbooked`. An auditor can come to an "
        "entry again, and what it does then is the code's: it can leave the entry as it is, give it another "
        "reason, or take it out, and it takes one out for more causes than having written the settle. One that "
        "says `usage_unbooked` it leaves as it is, whatever is booked later. Nothing here says that an auditor "
        "will come to an entry. So an entry that is gone does not say that its settle is written, and one that "
        "is there does not say that what its reason names is still so. What says how a settle stands is its "
        "rows: the authorization, its reservation and what a settle writes, each read by its key."
    )
    # The one thing that is said of the writer, in the section, in the kinds' row and where going back reads
    # the table: an entry that says that the usage is not booked is left as it is. Its case is the first
    # of the three that decide what becomes of an entry, it writes nothing of the entry, and nothing
    # else writes the table.
    writer = (ROOT / "fastpath" / "internal" / "store" / "settlewrite.go").read_text(encoding="utf-8")
    function = writer[writer.index("func (s *Store) writeSettles(") : writer.index("// ReadQuarantined reads")]
    cases = re.findall(r"^\t\t\tcase (.*):$", function, re.MULTILINE)
    assert cases == ["reason == QuarantineUnbooked", 'has && got.Reason == ""', 'got.Reason != ""'], cases
    assert function.count("\t\t\tcase reason == QuarantineUnbooked:\n"
                          "\t\t\t\t// Its rows are written, and stay so; the usage, and the entry, are for\n"
                          "\t\t\t\t// a hand.\n\t\t\t\tgot.Reason = reason\n"
                          '\t\t\tcase has && got.Reason == "":\n') == 1
    # Every line of the Go that names the table outside a comment, in a file that is no test's, by the
    # file's path: three writes and one read, all in the writer's file, however a call is laid out.
    assert _names_the_table(ROOT / "fastpath") == {"internal/store/settlewrite.go": [
        'mutations = append(mutations, spanner.Delete("tr_lease_quarantine", spanner.Key{id}))',
        'err := from.ReadWithOptions(ctx, "tr_lease_quarantine", stringKeySet(ids), []string{"authorization_id", "reason"},',
        'return spanner.UpdateMap("tr_lease_quarantine", row), nil',
        'return spanner.InsertMap("tr_lease_quarantine", row), nil',
    ]}
    assert function.count('spanner.Delete("tr_lease_quarantine", spanner.Key{id})') == 1
    assert writer.count('spanner.UpdateMap("tr_lease_quarantine", row)') == 1
    assert writer.count('spanner.InsertMap("tr_lease_quarantine", row)') == 1
    # It is kept so only for a charge above zero that was not booked, as the row says.
    assert writer.count("\t\tif out.Winners[i].Done == SettleWritten && w.Winner.Charge > 0 && unbooked[w.usageOf()] {\n"
                        "\t\t\tout.Winners[i].Reason = QuarantineUnbooked\n") == 1
    # The code that it names is there, with its tests.
    for path in ("store/settlewrite.go", "store/settlewrite_test.go", "auditor/pending.go", "auditor/pending_test.go",
                 "auditor/settlerows.go", "auditor/settlerows_test.go", "auditor/compare_record.go"):
        assert (ROOT / "fastpath" / "internal" / path).is_file(), path
    # The kinds' row: no rule of a mend's and no account of a pass, and of an entry that says that the
    # usage is not booked, what it is and that it stays.
    row = next(line for line in alerts.splitlines() if line.startswith("| `settle_quarantined` | "))
    for sentence in (
        # What a reason is: a name of the writer's, and no account of the rows.
        "Its authorization may be missing, settled or open, whatever the reason says: it is read by its key.",
        "Then `reason=`, and, where the writer names what was wrong, `diff=` with names of it, as "
        "`record_compare_diff` has them, never a value: the first 16 where there are more, and then how many "
        "more.",
        "A reason is the writer's name for the check that the settle did not pass: `row_missing`, "
        "`row_settled_otherwise`, `record_not_its_rows`, `reservation_not_open`, `record_unreadable` or "
        "`usage_unbooked`.",
        "What each check asks, and every case that ends in its name, is the code's (`settlerows.go` and "
        "`compare_record.go` in `fastpath/internal/auditor`, and `fastpath/internal/store/settlewrite.go`, with "
        "their tests): the name says which check and `diff=` names fields, not always all of them, and neither "
        "says how the rows are, so they are read.",
        "Each node's writer tells of at most 500 in each 30 seconds, counted from the first one that it told, and "
        "its `settle rows:` line counts the others as `untold`.",
        "An alert tells of a writer's result that names a reason, and not of an entry: the result of the writer "
        "that wrote the entry, or of another that found the entry there. A writer that stopped before it told "
        "leaves no alert of its own and nothing in `untold`. So an entry can have no alert, or more than one. |",
        "`usage_unbooked`, the key has no row of counters, and the charge is above zero.",
        "No follow-up of the key's windows was made with it, since its usage was not booked on the key.",
        "The entry stays whatever is booked later, and does not say that the usage is still owed.",
        'Nothing is mended by hand from this text: a mend is a change of its own ("Mending a kept settle" below). '
        "An entry that does not say `usage_unbooked` can go, or come to say another reason, with no mend: so one "
        "that is gone does not say that its settle is written. |",
    ):
        assert row.count(sentence) == 1, sentence
    # The reasons that the row names are the writer's own, all of them and no other.
    internal = ROOT / "fastpath" / "internal"
    reasons = _reasons([path.read_text(encoding="utf-8") for path in sorted(internal.rglob("*.go"))
                        if not path.name.endswith("_test.go")])
    named = row[row.index("did not pass: ") : row.index(". What each check asks")]
    assert sorted(re.findall(r"`(\w+)`", named)) == reasons and len(reasons) == 6, (named, reasons)
    # Of a key's counters the row says where their writers are listed, and nothing of what removes them.
    assert row.count("when it was kept, so find why: every writer of the key's counter rows is listed in "
                     "`tests/test_key_limit_writer_inventory.py`.") == 1
    assert "no deletion of a key" not in row and (ROOT / "tests" / "test_key_limit_writer_inventory.py").is_file()
    # An alert is of a result that names a reason, whoever wrote the entry, and shows 16 names at most.
    told = (internal / "auditor" / "settlerows.go").read_text(encoding="utf-8")
    assert told.count('\t\tif result.Reason != "" && !w.tell(s, result.Reason) {\n') == 1
    assert (internal / "auditor" / "compare.go").read_text(encoding="utf-8").count("\tmaxAlertFields = 16\n") == 1
    # The control of the reasons' reader: a name that is declared otherwise is read too, and one
    # that is given no plain string is refused.
    assert _reasons(['const QuarantineOther = "other"\n', '\tQuarantineMore string = "more" // a note\n',
                     "use(store.QuarantineOther, QuarantineMore)\n"]) == ["more", "other"]
    with pytest.raises(AssertionError):
        _reasons(["var QuarantineOther = reason()\n"])
    with pytest.raises(AssertionError):
        _reasons(['\tQuarantineOther = "other"\n', "use(QuarantineUnnamed)\n"])
    # Nor is the start of a value taken for the whole of it, or a second value passed over, in the same
    # source or another; the same value again is the same reason.
    for more in ('\tQuarantineOther = "other" + "_v2"\n', '\tQuarantineOther = "another"\n',
                 '\tQuarantineOther := "other"\n', "\tQuarantineOther = other.Reason\n"):
        with pytest.raises(AssertionError):
            _reasons(['\tQuarantineOther = "other"\n', more])
        with pytest.raises(AssertionError):
            _reasons(['\tQuarantineOther = "other"\n' + more])
    assert _reasons(['\tQuarantineOther = "other"\n', 'const QuarantineOther = "other"\n']) == ["other"]
    for gone in ("stays open, since Python", "is by the reason", "no authorization row with an id",
                 "the reservation is missing or settled", "sealed for another winner", "At most 500 are told",
                 "which writes no marked row", "A day on which one was kept", "by the writer that wrote it",
                 "with those names", "which fields"):
        assert gone not in section and gone not in row, gone
    for gone in ("keeps to", "It writes only where", "A person's does what", "mends only what stood in its way",
                 "only the key's counters are owed", "What was mended is not mended again", "as the workspace's was",
                 "nothing looks at that column again", "terminal_at", "taken out by no pass", "writes the settle whole",
                 "written by nobody as it stands",
                 "settled_without_intent", "is never alone with its entry"):
        assert gone not in section and gone not in row, gone
    assert not re.search(r"^(?:\d\. |- )", section, re.MULTILINE)


def test_the_runbook_says_the_latency_gate_as_the_command_has_it() -> None:
    """A window's part of `late` is the most that any one of its lines shows
    of settles timed late that it has not said were short, a line that is not
    complete too, with what a reading that stopped had not yet said of taken
    for late short ones. The runbook said the sum of the last complete lines,
    which the command no longer takes."""
    whole = " ".join((ROOT / "docs" / "runbooks" / "fastpath-deploy.md").read_text(encoding="utf-8").split())
    for sentence in (
        "3. *The windows' late records were no more than a hundredth of N.* By the same command, over the "
        "windows that count, its `late` is no more than a hundredth of N, and `over_2m` and `untimed` are 0 in "
        "each.",
        "A window's part of `late` is the most that any one of its lines shows of settles timed at 30 seconds "
        "or more that it has not said were short, a line that is not complete too: `over_30s` less "
        "`short_over_30s`, and "
        "less the settles that a reading which stopped had timed and had not yet said of whether their record "
        "is short (`settles` less `compared`, `record_missing`, `row_missing` and `short`), each of which is "
        "taken for a late short one. One whose record was missing is not taken off, though that record could "
        "have been short: `record_missing` fails the size by itself (2). A later line that shows fewer takes "
        "nothing back.",
        "Each window counts once: its part of `late` by the line that shows the most, as 3 says, and "
        "everything else by the last of its lines that say `complete=true`;",
        "a sum of `differing`, `record_missing`, `row_missing`, `untimed` or `over_2m` that is not 0, one of the "
        "first three that is not 0 in any line of a window, which is to explain though a later line has it no "
        "more, more late than a hundredth allows,",
    ):
        assert whole.count(sentence) == 1, sentence
    # The two bounds are the comparer's, each on its own side: a lag of 30 s is late, and one of
    # two minutes is not yet over two.
    compare = (ROOT / "fastpath" / "internal" / "auditor" / "compare.go").read_text(encoding="utf-8")
    assert "\tlateWarn       = 30 * time.Second\n" in compare and "\tlatePage       = 2 * time.Minute\n" in compare
    assert compare.count("\tif lag >= lateWarn {\n\t\th.over30s++\n") == 1
    assert compare.count("\tif lag > latePage {\n\t\th.over2m++\n") == 1
    assert "ready after 30 seconds, a line" not in whole and "untimed or took two minutes" not in whole
    assert "the sum of `over_30s` less `short_over_30s`" not in whole
    assert "Each window counts once, by the last of its lines" not in whole
    for gone in ("shows for certain", "a settle that differed", "a bound on the late records", "more than a hundredth late"):
        assert gone not in whole, gone
    # What the sentences say is what the command does: the regression case of the window whose
    # incomplete line shows eleven late and whose complete line calls them short.
    fields = dict.fromkeys(close_off.COUNTS, 0)
    line = {**fields, "settles": 20, "compared": 20, "over_30s": 11, "short_over_30s": 0}
    assert close_off.established_late(line) == 11
    # A reading that stopped: eleven timed late, and nine not yet said of, each taken for a late short one.
    assert close_off.established_late({**line, "compared": 11}) == 2
    assert close_off.established_late({**line, "compared": 9}) == 0
    # Those said of count as said: missing a record or a row, or short.
    assert close_off.established_late({**line, "compared": 11, "short": 5, "record_missing": 3, "row_missing": 1}) == 11
    assert close_off.established_late({**line, "short_over_30s": 4}) == 7
    # One whose record was missing is timed with the rest and is not taken off, as the text says.
    missed = {**fields, "settles": 1011, "compared": 1010, "record_missing": 1, "over_30s": 1}
    assert close_off.established_late(missed) == 1
    # And what the closing instructions name fails or passes as they say: a difference that the comparer
    # takes for no fault is in none of those counts.
    assert _close([_window(0, settles=1010, harmless=1010)], through=5, of=1000)["faults"] == []
    assert _close([_window(0, settles=1010, differing=1)], through=5, of=1000)["faults"] == [
        "differing=1", "explain has 1: each a window and a count that a line of it has above 0"]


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
    assert f"/projects/{close_off.AGE_PROJECT}/timeSeries" in ages[0]
    assert f'metric.type = "{close_off.AGE_METRIC}"' in ages[0]
    assert 'resource.labels.subscription_id = "auditor"' in ages[0]
    assert f'resource.labels.project_id = "{close_off.AGE_PROJECT}"' in ages[0]
    assert "refuses an answer that is not whole or is of another project or subscription" in flat
    # The first list is one with nothing undecided: what is in no pack yet is in no list.
    assert ("A read with an `undecided` row is no first list: a row that is in no pack yet is in none of its "
            "list's, so nothing later could be held to it. The first list is the first read that was whole and "
            "had no `undecided` row") in flat
    assert 'interval.startTime=$E' in ages[0] and '--end "$E" age.json' in ages[0]
    # The query is held whole: what an answer left out before it summed or chose is not in the answer.
    assert as_the_shell_reads(ages[0]) == [
        "E=2026-12-21T12:00:00Z",
        # A login or a clock that fails inside curl's own words would not stop it.
        "token=$(gcloud auth print-access-token) \\",
        "&& now=$(python3 -c 'import datetime as d; "
        "print(d.datetime.now(d.timezone.utc).strftime(\"%Y-%m-%dT%H:%M:%SZ\"))') \\",
        '&& curl -fsS -G -H "Authorization: Bearer $token" \\',
        f"https://monitoring.googleapis.com/v3/projects/{close_off.AGE_PROJECT}/timeSeries \\",
        "--data-urlencode 'filter=resource.type = \"pubsub_subscription\" AND "
        f'metric.type = "{close_off.AGE_METRIC}" AND resource.labels.project_id = "{close_off.AGE_PROJECT}" AND '
        "resource.labels.subscription_id = \"auditor\"' \\",
        '--data-urlencode "interval.startTime=$E" \\',
        '--data-urlencode "interval.endTime=$now" \\',
        "> age.json \\",
        '&& python3 scripts/fastpath/close_off.py age --end "$E" age.json',
    ]
    # The routers' totals are read by times of their own, not by how fresh a line is.
    held = [block for block in blocks if "close_off.py held-back" in block]
    # Step 17's size reads its own of the same file, over the same kind of times.
    [again] = [block for block in held if "--not-streaming" in block]
    held.remove(again)
    assert (
        "gcloud" not in again
        and "--freshness" not in again
        and re.search(r"--from \d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", again)
        and re.search(r"--to \d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", again)
        and "held.txt" in again
    )
    assert len(held) == 1 and 'timestamp>="' in held[0] and 'timestamp<="' in held[0]
    assert "--freshness" not in held[0]
    # A short record is allowed only if a service named it as too large within the windows that count.
    assert "a short record that only it sent is named by nobody and cannot be allowed" in flat
    # A size's end is chosen, and the list stays until the size is closed off.
    assert "E is a later time that a person chooses, and is written down before anything is read" in flat


_DEFAULT_COMP_START = "2026-12-28T10:30:00Z"
_DEFAULT_COMP_END = "2026-12-29T10:30:00Z"
_SAMPLE_COUNTS = {
    "cache_creation_input_tokens": 0,
    "cache_read_input_tokens": 0,
    "input_tokens": 120,
    "output_tokens": 45,
    "price_tier_input_tokens": 0,
    "reasoning_tokens": 0,
}
_SAMPLE_DIGEST = b"\x33" * 32
_SAMPLE_BOOT = b"boot-binding"


def _make_b64_id(raw16: bytes) -> str:
    assert len(raw16) == 16
    return base64.urlsafe_b64encode(raw16).rstrip(b"=").decode("ascii")


def _b64std(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _make_envelope(
    lease_auth: str,
    workspace: str,
    lease: str,
    eol: str,
    *,
    owner: str = "node:8080",
    estimate: Any = 1000,
    stream: Any = True,
    admission: str | None = None,
    extra: dict[str, Any] | None = None,
    omit: set[str] | None = None,
) -> str:
    payload: dict[str, Any] = {
        "a": lease_auth,
        "w": workspace,
        "l": lease,
        "o": owner,
        "e": estimate,
        "s": stream,
        "eol": eol,
    }
    if admission is not None:
        payload["r"] = admission
    if extra:
        payload.update(extra)
    for key in omit or ():
        payload.pop(key, None)
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    p = base64.urlsafe_b64encode(body).rstrip(b"=").decode("ascii")
    m = base64.urlsafe_b64encode(b"\x11" * 32).rstrip(b"=").decode("ascii")
    return f"v1.{p}.{m}"


def _row_admission(
    auth_id: str,
    workspace: str,
    *,
    key_hash: str = "kh-default",
    reservation_id: str = "res-default",
    idempotency_key: str = "ik-default",
    fingerprint: str = "fp-default",
    estimate: int = 1000,
) -> str:
    return close_off._admission_digest(
        authorization_id=auth_id,
        reservation_id=reservation_id,
        workspace_id=workspace,
        key_hash=key_hash,
        idempotency_key=idempotency_key,
        fingerprint=fingerprint,
        estimate=estimate,
    )


def _auth_row(
    auth_id: str,
    workspace: str,
    lease: str | None,
    env: str | None,
    eol_row: str | None,
    state: str | None,
    close_kind: str | None,
    expiry: str | None,
    closed_at: str | None,
    lease_commit_version: str | None,
    *,
    key_hash: str = "kh-default",
    reservation_id: str | None = "res-default",
    estimate: str = "1000",
    fingerprint: str | None = "fp-default",
    idempotency_key: str | None = "ik-default",
    lease_mark: str | None = "settle,hb",
    payload_lease_mark: str | None = "settle,hb",
) -> list[Any]:
    return [
        auth_id,
        workspace,
        key_hash,
        reservation_id,
        estimate,
        fingerprint,
        idempotency_key,
        lease_mark,
        payload_lease_mark,
        lease,
        env,
        eol_row,
        state,
        close_kind,
        expiry,
        closed_at,
        lease_commit_version,
    ]


def _pack_bytes(winners: list[dict[str, Any]], *, v: int = 1) -> bytes:
    return json.dumps({"v": v, "winners": winners}, separators=(",", ":")).encode("utf-8")


def _settle_work(*, estimate: int = 1000, digest: bytes = _SAMPLE_DIGEST) -> dict[str, Any]:
    return {"v": 1, "est": estimate, "digest": _b64std(digest)}


def _disp_work(*, estimate: int = 1000, boot: bytes | None = _SAMPLE_BOOT) -> dict[str, Any]:
    work: dict[str, Any] = {"v": 1, "est": estimate}
    if boot is not None:
        work["boot"] = _b64std(boot)
    return work


def _drain_settle_work(
    *,
    estimate: int = 1000,
    digest: bytes = _SAMPLE_DIGEST,
    money: bytes = b'{"cost":10}',
    cause: str = "past_cutoff",
) -> dict[str, Any]:
    return {
        "v": 1,
        "est": estimate,
        "digest": _b64std(digest),
        "money": _b64std(money),
        "cause": cause,
    }


def _drain_refund_work(
    *,
    estimate: int = 1000,
    money: bytes = b'{"cost":0}',
    cause: str = "past_cutoff",
    boot: bytes | None = None,
) -> dict[str, Any]:
    work: dict[str, Any] = {
        "v": 1,
        "est": estimate,
        "money": _b64std(money),
        "cause": cause,
    }
    if boot is not None:
        work["boot"] = _b64std(boot)
    return work


_UNSET: Any = object()


def _drain_settle_id(
    charge: int = 10,
    digest: bytes = _SAMPLE_DIGEST,
    money: bytes = b'{"cost":10}',
) -> str:
    return close_off._drain_row_id("settle", charge, digest, money)


def _drain_refund_id(money: bytes = b'{"cost":0}') -> str:
    return close_off._drain_row_id("refund", 0, b"", money)


def _pack_row(
    workspace: str,
    lease: str,
    state: str,
    close_kind: str | None,
    expiry: str,
    closed_at: str | None,
    lease_commit_version: str,
    pack_count: str,
    commit_version: str | None = None,
    winner_count: str | None = None,
    pack_raw: bytes | None = None,
    work_done_at: str | None = None,
    *,
    holds_listed_seq: str | None = None,
    boundary_seq: Any = _UNSET,
    gap_seq: str | None = None,
    hold_count: str = "0",
    drain_auth_count: str = "0",
) -> list[Any]:
    if boundary_seq is _UNSET:
        has_ver = isinstance(lease_commit_version, str) and lease_commit_version.isdigit() and int(lease_commit_version) >= 1
        if gap_seq is None and has_ver and (
            (state == "closed" and close_kind == "auditor") or state == "draining"
        ):
            base = int(holds_listed_seq) + 1 if isinstance(holds_listed_seq, str) and holds_listed_seq.isdigit() else 100
            boundary_seq = str(max(base, 100))
        else:
            boundary_seq = None
    return [
        "pack",
        workspace,
        lease,
        state,
        close_kind,
        expiry,
        closed_at,
        lease_commit_version,
        holds_listed_seq,
        boundary_seq,
        gap_seq,
        pack_count,
        hold_count,
        drain_auth_count,
        commit_version,
        winner_count,
        _b64std(pack_raw) if pack_raw is not None else None,
        work_done_at,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
    ]


def _hold_row(workspace: str, lease: str, lease_auth: str) -> list[Any]:
    return [
        "hold",
        workspace,
        lease,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        lease_auth,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
    ]


def _drain_auth_row(workspace: str, lease: str, lease_auth: str) -> list[Any]:
    return [
        "drain_auth",
        workspace,
        lease,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        lease_auth,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
    ]


def _drain_reap_row(
    workspace: str,
    lease: str,
    lease_auth: str,
    *,
    record_id: str | None = None,
    charge: str = "0",
    estimate: str = "1000",
    door_raise: str = "0",
    digest: bytes | None = _SAMPLE_DIGEST,
    money: bytes = b'{"charge":0,"est":1000}',
    snapshot_owner_seq: str = "0",
    cause: str = "reap",
) -> list[Any]:
    return [
        "drain_reap",
        workspace,
        lease,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        lease_auth,
        record_id if record_id is not None else f"reap-{lease_auth}",
        charge,
        estimate,
        door_raise,
        _b64std(digest) if digest is not None else None,
        _b64std(money),
        snapshot_owner_seq,
        cause,
    ]


def _owner_reap_winner(
    lease_auth: str,
    *,
    charge: int = 100,
    estimate: int = 1000,
    record_id: str = "o5",
    snap: int = 2,
    counts: dict[str, int] | None = None,
    endpoint: str | None = "anthropic/test",
) -> dict[str, Any]:
    work: dict[str, Any] = {
        "v": 1,
        "est": estimate,
        "digest": _b64std(_SAMPLE_DIGEST),
        "snap": snap,
    }
    if counts is not None:
        work["counts"] = counts
    if endpoint is not None:
        work["endpoint"] = endpoint
    return {"a": lease_auth, "kind": "reap", "charge": charge, "record_id": record_id, "work": work}


def _drain_reap_winner(
    lease_auth: str,
    *,
    charge: int = 0,
    estimate: int = 1000,
    ceil: int | None = None,
    snap: int | None = None,
    counts: dict[str, int] | None = None,
    endpoint: str | None = None,
) -> tuple[dict[str, Any], bytes]:
    money_obj: dict[str, int] = {"charge": charge, "est": estimate}
    if ceil is not None:
        money_obj["ceil"] = ceil
    money_bytes = json.dumps(money_obj, separators=(",", ":")).encode("utf-8")
    work: dict[str, Any] = {
        "v": 1,
        "est": estimate,
        "digest": _b64std(_SAMPLE_DIGEST),
        "cause": "reap",
        "money": _b64std(money_bytes),
    }
    if snap is not None:
        work["snap"] = snap
    if counts is not None:
        work["counts"] = counts
    if endpoint is not None:
        work["endpoint"] = endpoint
    return (
        {
            "a": lease_auth,
            "kind": "reap",
            "charge": charge,
            "from_drain": True,
            "record_id": f"reap-{lease_auth}",
            "work": work,
        },
        money_bytes,
    )


def _apart_sha256(ids: list[str]) -> str:
    return hashlib.sha256("".join(f"{one}\n" for one in sorted(ids)).encode("utf-8")).hexdigest()


def _comparison_json(
    apart_ids_or_count: list[str] | int,
    *,
    start: str = _DEFAULT_COMP_START,
    end: str = _DEFAULT_COMP_END,
    of: str = "heartbeat",
    whole: bool = True,
    counts: bool = True,
    faults: int = 0,
    wrong: dict[str, int] | None = None,
    apart_sha256: str | None = None,
) -> str:
    if isinstance(apart_ids_or_count, list):
        apart_count = len(apart_ids_or_count)
        digest = _apart_sha256(apart_ids_or_count) if apart_sha256 is None else apart_sha256
    else:
        apart_count = apart_ids_or_count
        digest = hashlib.sha256(b"").hexdigest() if apart_sha256 is None else apart_sha256
    return json.dumps({
        "of": of,
        "start": start,
        "end": end,
        "processes": 1,
        "arrived": 1000,
        "compared": 1000,
        "ends": {"same": 1000},
        "faults": faults,
        "first_of_them": [],
        "ended_by_force": {},
        "unexplained": [],
        "wrong": {} if wrong is None else wrong,
        "apart": apart_count,
        "apart_sha256": digest,
        "whole": whole,
        "counts": counts,
    })


def _result_set(columns: tuple[tuple[str, str], ...], rows: list[list[Any]]) -> str:
    return json.dumps({
        "metadata": {
            "rowType": {"fields": [{"name": name, "type": {"code": code}} for name, code in columns]},
            "transaction": {},
            "undeclaredParameters": {},
        },
        "rows": [_printed(row) for row in rows],
    })


@pytest.mark.parametrize(("printed", "read"), [
    ([["x", None, "7"]], [["x", None, "7"]]),
    ([["x", "y"], ["x"]], [["x", "y", None], ["x", None, None]]),
    ([["x", None, None]], [["x", None, None]]),
    ([[None, "y"]], [[None, "y", None]]),
    ([["x", "y", "7", None]], None),
    ([["x", "y", "7"], []], None),
    ([["x", "y", "7"], None], None),
    ([["x", "y", "7"], {"a": "x"}], None),
], ids=["whole", "without what it ends with", "with it", "NULL first", "too long", "empty", "no row", "no list"])
def test_a_row_is_read_without_the_nulls_that_it_ends_with(printed: list[Any], read: list[Any] | None) -> None:
    """gcloud prints ('x', NULL, NULL) as ["x"]: its printer leaves out the
    empty values that a list ends with, and keeps those before another value."""
    columns = (("a", "STRING"), ("b", "STRING"), ("c", "INT64"))
    answer = json.dumps({**json.loads(_result_set(columns, [])), "rows": printed})
    if read is None:
        with pytest.raises(close_off.Refused, match="a row that is not one of the read's"):
            close_off._read_result_set(answer, "the read", columns, columns_error="columns")
    else:
        assert close_off._read_result_set(answer, "the read", columns, columns_error="columns") == read


def test_heartbeat_apart_allowance_matches_service_go() -> None:
    """APART timing constants match Store.MaxLife, Store.Grace, Store.Skew,
    Store.PublishDeadline, and Runtime.DrainOverdue in
    fastpath/internal/service/service.go."""
    service = (ROOT / "fastpath" / "internal" / "service" / "service.go").read_text(encoding="utf-8")
    assert "maxLife := 2*time.Hour + 20*time.Minute" in service
    assert "Skew: 2 * time.Second," in service
    assert "PublishDeadline: 5 * time.Second, MaxLife: maxLife, Grace: time.Minute" in service
    assert "DrainOverdue: 10 * time.Minute" in service
    assert "FirstHeartbeat: 10 * time.Second," in service
    assert close_off.APART_MAX_LIFE_SECONDS == 2 * 3600 + 20 * 60
    assert close_off.APART_FIRST_HEARTBEAT_SECONDS == 10
    assert close_off.APART_GRACE_SECONDS == 60
    assert close_off.APART_SKEW_SECONDS == 2
    assert close_off.APART_PUBLISH_DEADLINE_SECONDS == 5
    assert close_off.APART_FENCE_SECONDS == 7
    assert close_off.APART_CLOSED_MIN_SECONDS == (2 * 3600 + 20 * 60) + 60
    assert close_off.APART_CLOSED_ALLOWANCE_SECONDS == (2 * 3600 + 20 * 60) + 60 + (10 * 60)
    assert close_off.APART_WINNER_ALLOWANCE_SECONDS == 15 * 60


def test_close_off_admission_digest_matches_fastpath_marks() -> None:
    """close_off._admission_digest matches fastpath_marks.admission identically."""
    kwargs: dict[str, Any] = {
        "authorization_id": "gwa-auth-1",
        "reservation_id": "res-1",
        "workspace_id": "ws-alpha",
        "key_hash": "kh-123",
        "idempotency_key": "idem-key-1",
        "fingerprint": "fp-abc",
        "estimate": 123456,
    }
    assert close_off._admission_digest(**kwargs) == fastpath_marks.admission(**kwargs)


def test_heartbeat_apart_passes_for_empty_and_valid_winners_and_closed_leases(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Empty apart bound to a passing comparison with apart=0 exits 0; settle,
    refund, release, owner snapshot reap, drain snapshot reap, drain zero reap
    with tr_lease_drain confirmation, verified empty heartbeat-only packs,
    unmarked rows (with or without r), and auditor-closed leases pass across
    batched files, printing counts and window metadata with zero ids."""
    empty = tmp_path / "empty.txt"
    empty.write_text("", encoding="utf-8")
    comp_zero = tmp_path / "comp0.json"
    comp_zero.write_text(_comparison_json([]), encoding="utf-8")
    assert (
        close_off.main([
            "heartbeat-apart",
            "--start", _DEFAULT_COMP_START,
            "--end", _DEFAULT_COMP_END,
            "--comparison", str(comp_zero),
            "--apart", str(empty),
        ])
        == 0
    )
    out_empty = json.loads(capsys.readouterr().out)
    assert out_empty["apart"] == 0 and out_empty["faults"] == []
    assert out_empty["start"] == _DEFAULT_COMP_START and out_empty["end"] == _DEFAULT_COMP_END
    assert out_empty["apart_sha256"] == hashlib.sha256(b"").hexdigest()

    lease_w = _make_b64_id(b"lease-winners-01")
    lease_d = _make_b64_id(b"lease-draining04")
    lease_c = _make_b64_id(b"lease-closed--02")
    lease_e = _make_b64_id(b"lease-emptypk-03")
    eol_env = "2026-12-28T12:00:00.123456789Z"
    eol_row_utc = "2026-12-28T12:00:00.123456Z"
    eol_row_tz = "2026-12-28T07:00:00.123456-05:00"
    eol_env_zero_us = "2026-12-28T12:00:00.000000789Z"
    eol_row_zero_us = "2026-12-28T12:00:00Z"
    done_exact = "2026-12-28T12:15:00.123456789Z"
    done_zero_us = "2026-12-28T12:15:00.000000789Z"
    expiry = "2026-12-28T10:00:00.500000000Z"
    expiry_open = "2026-12-28T12:05:00.500000000Z"
    closed_exact = "2026-12-28T12:31:00.500000000Z"

    # lease_w is open with 7 packs (commit_version 1..7, lease_commit_version=7):
    # 1: verified empty pack; 2: settle; 3: refund (unmarked with r);
    # 4: owner snapshot reap; 5: release (unmarked without r);
    # 6: owner snapshot reap charging above hold estimate up to stream ceiling;
    # 7: unrelated winner with raw 0xff opaque work.
    # lease_d is draining with 3 packs (commit_version 1..3, lease_commit_version=3):
    # 1: verified empty pack; 2: drain snapshot reap (with ceil > est);
    # 3: drain zero reap (confirmed by drain_reap row).
    auth_rows_1: list[list[Any]] = []
    winner_rows_1: list[list[Any]] = [
        _pack_row("ws-alpha", lease_w, "open", None, expiry_open, None, "7", "7", "1", "0", _pack_bytes([]), "2026-12-28T11:59:00Z"),
        _pack_row("ws-alpha", lease_d, "draining", None, expiry, None, "3", "3", "1", "0", _pack_bytes([]), "2026-12-28T11:59:00Z", holds_listed_seq="6", drain_auth_count="2"),
    ]
    apart_ids: list[str] = []

    def add_win_case(
        row_id: str,
        rand_tag: bytes,
        pack_ver: int,
        winner_obj: dict[str, Any],
        *,
        target_lease: str = lease_w,
        lease_state: str = "open",
        lease_expiry: str = expiry_open,
        lease_ver: str = "7",
        env_eol: str = eol_env,
        row_eol: str = eol_row_utc,
        done_at: str = done_exact,
        lease_mark: str | None = "settle,hb",
        include_r: bool = True,
        env_est: int = 1000,
        row_est: int = 1000,
        holds_listed_seq: str | None = None,
        drain_auth_count: str = "0",
    ) -> str:
        apart_ids.append(row_id)
        la = "gwa-" + target_lease + _make_b64_id(rand_tag)
        adm = _row_admission(row_id, "ws-alpha", estimate=row_est) if include_r else None
        env = _make_envelope(la, "ws-alpha", target_lease, env_eol, estimate=env_est, admission=adm)
        auth_rows_1.append(
            _auth_row(
                row_id, "ws-alpha", target_lease, env, row_eol, lease_state, None, lease_expiry, None, lease_ver,
                estimate=str(row_est), lease_mark=lease_mark, payload_lease_mark=lease_mark,
            )
        )
        w_copy = {**winner_obj, "a": la}
        if w_copy.get("from_drain"):
            w_copy["record_id"] = f"reap-{la}"
        winner_rows_1.append(
            _pack_row(
                "ws-alpha", target_lease, lease_state, None, lease_expiry, None, lease_ver, lease_ver,
                str(pack_ver), "1", _pack_bytes([w_copy]), done_at,
                holds_listed_seq=holds_listed_seq, drain_auth_count=drain_auth_count,
            )
        )
        return la

    add_win_case("row-win-0-settle", b"rand-winner-0000", 2, {"kind": "settle", "charge": 50, "record_id": "o2", "work": _settle_work()})
    add_win_case(
        "row-win-1-refund", b"rand-winner-0001", 3, {"kind": "refund", "charge": 0, "record_id": "o3", "work": _disp_work()},
        row_eol=eol_row_tz, lease_mark=None, include_r=True,
    )
    add_win_case(
        "row-win-2-reap-owner", b"rand-winner-0002", 4,
        _owner_reap_winner("placeholder", charge=100, estimate=1000, record_id="o5", snap=4, counts=_SAMPLE_COUNTS, endpoint="anthropic/test"),
        env_eol=eol_env_zero_us, row_eol=eol_row_zero_us, done_at=done_zero_us,
    )
    add_win_case(
        "row-win-3-release", b"rand-winner-0003", 5, {"kind": "release", "charge": 0, "record_id": "o6", "work": _disp_work()},
        lease_mark=None, include_r=False,
    )
    add_win_case(
        "row-win-6-reap-owner-ceil", b"rand-winner-0006", 6,
        _owner_reap_winner("placeholder", charge=1500, estimate=1000, record_id="o7", snap=1, counts=_SAMPLE_COUNTS, endpoint="anthropic/test"),
        env_est=1000, row_est=2000,
    )
    drain_snap_la = "gwa-" + lease_d + _make_b64_id(b"rand-winner-0004")
    drain_snap_w, drain_snap_money = _drain_reap_winner(
        drain_snap_la, charge=1500, estimate=1000, ceil=2000, snap=4, counts=_SAMPLE_COUNTS, endpoint="openai/stream",
    )
    add_win_case(
        "row-win-4-reap-drain-snap", b"rand-winner-0004", 2, drain_snap_w,
        target_lease=lease_d, lease_state="draining", lease_expiry=expiry, lease_ver="3",
        env_est=1000, row_est=2000, holds_listed_seq="6", drain_auth_count="2",
    )
    winner_rows_1.append(
        _drain_reap_row(
            "ws-alpha", lease_d, drain_snap_la, charge="1500", estimate="1000", door_raise="500",
            money=drain_snap_money, snapshot_owner_seq="4",
        )
    )
    winner_rows_1.append(_drain_auth_row("ws-alpha", lease_d, drain_snap_la))
    drain_zero_la = "gwa-" + lease_d + _make_b64_id(b"rand-winner-0005")
    drain_zero_w, drain_zero_money = _drain_reap_winner(drain_zero_la, charge=0, estimate=1000)
    add_win_case(
        "row-win-5-reap-drain-zero", b"rand-winner-0005", 3, drain_zero_w,
        target_lease=lease_d, lease_state="draining", lease_expiry=expiry, lease_ver="3",
        holds_listed_seq="6", drain_auth_count="2",
    )
    winner_rows_1.append(_drain_reap_row("ws-alpha", lease_d, drain_zero_la, money=drain_zero_money))
    winner_rows_1.append(_drain_auth_row("ws-alpha", lease_d, drain_zero_la))

    # Pack 7 on lease_w: unrelated pending winner whose opaque work contains
    # raw 0xff (Go decodePackStrict allows it while Pending.Do leaves work_done_at NULL).
    other_la = "gwa-" + lease_w + _make_b64_id(b"rand-unrelated-9")
    raw_ff_pack = (
        f'{{"v":1,"winners":[{{"a":"{other_la}","kind":"settle","charge":1,"record_id":"o9","work":{{"bad":"'.encode("ascii")
        + b"\xff"
        + b'"}}]}'
    )
    winner_rows_1.append(
        _pack_row("ws-alpha", lease_w, "open", None, expiry_open, None, "7", "7", "7", "1", raw_ff_pack, None)
    )

    # Closed lease with boundary pack (auths read while draining v=0, winners read after close v=2).
    closed_row_id = "row-closed-0"
    apart_ids.append(closed_row_id)
    closed_la = "gwa-" + lease_c + _make_b64_id(b"rand-closed-0001")
    closed_env = _make_envelope(closed_la, "ws-beta", lease_c, eol_env, admission=_row_admission(closed_row_id, "ws-beta"))
    auth_rows_2: list[list[Any]] = [
        _auth_row(closed_row_id, "ws-beta", lease_c, closed_env, eol_row_utc, "draining", None, expiry, None, "0"),
    ]
    winner_rows_2: list[list[Any]] = [
        _pack_row("ws-beta", lease_c, "closed", "auditor", expiry, closed_exact, "2", "1", "1", "0", _pack_bytes([]), "2026-12-28T11:00:00Z"),
    ]

    # Closed lease with only a verified empty pack (pack v=1 < lease_commit_version=2).
    empty_pack_row_id = "row-closed-empty-pack"
    apart_ids.append(empty_pack_row_id)
    empty_pack_la = "gwa-" + lease_e + _make_b64_id(b"rand-empty-00001")
    empty_pack_env = _make_envelope(
        empty_pack_la, "ws-gamma", lease_e, eol_env, admission=_row_admission(empty_pack_row_id, "ws-gamma")
    )
    auth_rows_2.append(
        _auth_row(
            empty_pack_row_id, "ws-gamma", lease_e, empty_pack_env, eol_row_utc,
            "closed", "auditor", expiry, closed_exact, "2", lease_mark="settle", payload_lease_mark="settle",
        )
    )
    winner_rows_2.append(
        _pack_row("ws-gamma", lease_e, "closed", "auditor", expiry, closed_exact, "2", "1", "1", "0", _pack_bytes([]), "2026-12-28T11:00:00Z")
    )

    apart_ids.sort()
    comp_file = tmp_path / "comp.json"
    comp_file.write_text(_comparison_json(apart_ids), encoding="utf-8")
    apart_file = tmp_path / "apart.txt"
    apart_file.write_text("".join(f"{one}\n" for one in apart_ids), encoding="utf-8")
    a1 = tmp_path / "a1.json"
    a2 = tmp_path / "a2.json"
    w1 = tmp_path / "w1.json"
    w2 = tmp_path / "w2.json"
    a1.write_text(_result_set(close_off.APART_AUTH_COLUMNS, auth_rows_1), encoding="utf-8")
    a2.write_text(_result_set(close_off.APART_AUTH_COLUMNS, auth_rows_2), encoding="utf-8")
    w1.write_text(_result_set(close_off.APART_WINNER_COLUMNS, winner_rows_1), encoding="utf-8")
    w2.write_text(_result_set(close_off.APART_WINNER_COLUMNS, winner_rows_2), encoding="utf-8")

    code = close_off.main([
        "heartbeat-apart",
        "--start", _DEFAULT_COMP_START,
        "--end", _DEFAULT_COMP_END,
        "--comparison", str(comp_file),
        "--apart", str(apart_file),
        "--auths", str(a1), "--auths", str(a2),
        "--winners", str(w1), "--winners", str(w2),
    ])
    captured = capsys.readouterr()
    assert code == 0 and captured.err == "", captured.err
    out = json.loads(captured.out)
    assert out["apart"] == 9 and out["winners"] == 7 and out["closed_released"] == 2 and out["faults"] == []
    assert out["start"] == _DEFAULT_COMP_START and out["end"] == _DEFAULT_COMP_END
    assert out["apart_sha256"] == _apart_sha256(apart_ids)
    for secret in (*apart_ids, "ws-alpha", "ws-beta", "ws-gamma", lease_w, lease_d, lease_c, lease_e, closed_la):
        assert secret not in captured.out


@pytest.mark.parametrize(
    ("case", "expected_key"),
    [
        ("winner_late_1ns", "winner_late"),
        ("winner_pending", "winner_pending"),
        ("duplicate_winner", "duplicate_winner"),
        ("still_open", "still_open"),
        ("still_draining", "still_open"),
        ("operator_closed", "operator_closed"),
        ("closed_late_1ns", "closed_late"),
        ("missing_auth", "missing_auth"),
        ("missing_lease", "missing_lease"),
        ("bad_envelope_ws", "bad_envelope"),
        ("bad_envelope_eol", "bad_envelope"),
        ("bad_envelope_eol_9digits", "bad_envelope"),
        ("bad_envelope_eol_rounded", "bad_envelope"),
        ("bad_envelope_eol_zero_us", "bad_envelope"),
        ("bad_envelope_eol_plus_zero", "bad_envelope"),
        ("bad_envelope_corrupt", "bad_envelope"),
        ("bad_envelope_no_owner", "bad_envelope"),
        ("bad_envelope_neg_estimate", "bad_envelope"),
        ("bad_envelope_bool_estimate", "bad_envelope"),
        ("bad_envelope_not_stream", "bad_envelope"),
        ("bad_envelope_missing_stream", "bad_envelope"),
        ("bad_envelope_extra_field", "bad_envelope"),
        ("bad_envelope_bad_admission", "bad_envelope"),
        ("marked_missing_admission", "bad_envelope"),
        ("marked_settle_missing_admission", "bad_envelope"),
        ("marked_wrong_admission_b_envelope", "bad_envelope"),
        ("unmarked_wrong_admission", "bad_envelope"),
        ("mark_column_payload_mismatch", "bad_envelope"),
        ("reap_charged_snap_no_counts", "bad_reap"),
        ("reap_charged_counts_only", "bad_reap"),
        ("reap_charged_bad_endpoint", "bad_reap"),
        ("reap_owner_snap_ge_seq", "bad_reap"),
        ("reap_owner_with_money", "bad_reap"),
        ("reap_owner_over_spend_ceiling", "bad_reap"),
        ("reap_owner_over_stream_ceiling", "bad_reap"),
        ("reap_owner_contradicted_by_drain_reap_row", "bad_reap"),
        ("reap_drain_bad_money", "bad_reap"),
        ("reap_drain_over_bound", "bad_reap"),
        ("reap_drain_ceil_over_spend_ceiling", "bad_reap"),
        ("reap_drain_snap_contradicted_by_zero_drain_row", "bad_reap"),
        ("reap_drain_snap_contradicted_by_drain_row_charge", "bad_reap"),
        ("reap_drain_snap_contradicted_by_drain_row_snap", "bad_reap"),
        ("reap_drain_snap_missing_drain_row", "bad_reap"),
        ("reap_est_mismatch", "bad_reap"),
        ("reap_zero_missing_drain_row", "bad_reap"),
        ("reap_zero_drain_row_seq_1", "bad_reap"),
        ("reap_zero_drain_row_door_raise", "bad_reap"),
        ("reap_zero_with_heartbeat_key", "bad_reap"),
    ],
)
def test_heartbeat_apart_fails_on_every_gate_violation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], case: str, expected_key: str,
) -> None:
    lease = _make_b64_id(b"lease-fail-case1")
    la = "gwa-" + lease + _make_b64_id(b"rand-fail-case01")
    la_b = "gwa-" + lease + _make_b64_id(b"rand-fail-case02")
    eol_env = "2026-12-28T12:00:00.123456789Z"
    eol_row = "2026-12-28T12:00:00.123456Z"
    expiry = "2026-12-28T10:00:00.500000000Z"
    adm = _row_admission("row-1", "ws-fail")
    env = _make_envelope(la, "ws-fail", lease, eol_env, admission=adm)

    auth_rows: list[list[Any]] = [
        _auth_row("row-1", "ws-fail", lease, env, eol_row, "open", None, expiry, None, "0"),
    ]
    winner_rows: list[list[Any]] = [
        _pack_row("ws-fail", lease, "open", None, expiry, None, "0", "0"),
    ]

    def set_single_winner(
        winner_obj: dict[str, Any],
        *,
        done_at: str | None = "2026-12-28T12:05:00Z",
        state: str | None = None,
        holds_listed_seq: str | None = None,
        has_drain_auth: bool = False,
    ) -> None:
        is_drain = bool(winner_obj.get("from_drain"))
        lease_state = state if state is not None else ("draining" if is_drain else "open")
        drain_count = "1" if (is_drain or has_drain_auth) else "0"
        auth_rows[0][12] = lease_state
        if is_drain:
            auth_rows[0][16] = "2"
            winner_rows[:] = [
                _pack_row("ws-fail", lease, lease_state, None, expiry, None, "2", "2", "1", "0", _pack_bytes([]), "2026-12-28T11:59:00Z", holds_listed_seq=holds_listed_seq, drain_auth_count=drain_count),
                _pack_row("ws-fail", lease, lease_state, None, expiry, None, "2", "2", "2", "1", _pack_bytes([winner_obj]), done_at, holds_listed_seq=holds_listed_seq, drain_auth_count=drain_count),
                _drain_auth_row("ws-fail", lease, winner_obj["a"]),
            ]
        else:
            auth_rows[0][16] = "1"
            winner_rows[:] = [
                _pack_row("ws-fail", lease, lease_state, None, expiry, None, "1", "1", "1", "1", _pack_bytes([winner_obj]), done_at, holds_listed_seq=holds_listed_seq, drain_auth_count=drain_count)
            ]
            if has_drain_auth:
                winner_rows.append(_drain_auth_row("ws-fail", lease, winner_obj["a"]))

    if case == "winner_late_1ns":
        set_single_winner({"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": _settle_work()}, done_at="2026-12-28T12:15:00.123456790Z")
    elif case == "winner_pending":
        set_single_winner({"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": _settle_work()}, done_at=None)
    elif case == "duplicate_winner":
        auth_rows[0][16] = "2"
        winner_rows = [
            _pack_row("ws-fail", lease, "open", None, expiry, None, "2", "2", "1", "1", _pack_bytes([{"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": _settle_work()}]), "2026-12-28T12:05:00Z"),
            _pack_row("ws-fail", lease, "open", None, expiry, None, "2", "2", "2", "1", _pack_bytes([{"a": la, "kind": "refund", "charge": 0, "record_id": "o2", "work": _disp_work()}]), "2026-12-28T12:06:00Z"),
        ]
    elif case == "still_draining":
        auth_rows[0][12] = "draining"
        winner_rows[0][3] = "draining"
    elif case == "operator_closed":
        auth_rows[0][12:] = ["closed", "operator", expiry, "2026-12-28T11:00:00Z", "0"]
        winner_rows = [_pack_row("ws-fail", lease, "closed", "operator", expiry, "2026-12-28T11:00:00Z", "0", "0")]
    elif case == "closed_late_1ns":
        closed_late = "2026-12-28T12:31:00.500000001Z"
        auth_rows[0][12:] = ["closed", "auditor", expiry, closed_late, "2"]
        winner_rows = [
            _pack_row("ws-fail", lease, "closed", "auditor", expiry, closed_late, "2", "1", "1", "0", _pack_bytes([]), "2026-12-28T11:00:00Z")
        ]
    elif case == "missing_auth":
        auth_rows = []
    elif case == "missing_lease":
        auth_rows[0][12:] = [None, None, None, None, None]
    elif case == "bad_envelope_ws":
        auth_rows[0][10] = _make_envelope(la, "ws-other", lease, eol_env, admission=adm)
    elif case == "bad_envelope_eol":
        auth_rows[0][11] = "2026-12-28T12:00:01Z"
    elif case == "bad_envelope_eol_9digits":
        auth_rows[0][11] = eol_env
    elif case == "bad_envelope_eol_rounded":
        auth_rows[0][11] = "2026-12-28T12:00:00.123457Z"
    elif case == "bad_envelope_eol_zero_us":
        auth_rows[0][10] = _make_envelope(la, "ws-fail", lease, "2026-12-28T12:00:00.000000789Z", admission=adm)
        auth_rows[0][11] = "2026-12-28T12:00:00.000000Z"
    elif case == "bad_envelope_eol_plus_zero":
        auth_rows[0][11] = "2026-12-28T12:00:00.123456+00:00"
    elif case == "bad_envelope_corrupt":
        auth_rows[0][10] = "v2.bad.sig"
    elif case == "bad_envelope_no_owner":
        auth_rows[0][10] = _make_envelope(la, "ws-fail", lease, eol_env, admission=adm, omit={"o"})
    elif case == "bad_envelope_neg_estimate":
        auth_rows[0][10] = _make_envelope(la, "ws-fail", lease, eol_env, estimate=-1, admission=adm)
    elif case == "bad_envelope_bool_estimate":
        auth_rows[0][10] = _make_envelope(la, "ws-fail", lease, eol_env, estimate=True, admission=adm)
    elif case == "bad_envelope_not_stream":
        auth_rows[0][10] = _make_envelope(la, "ws-fail", lease, eol_env, stream=False, admission=adm)
    elif case == "bad_envelope_missing_stream":
        auth_rows[0][10] = _make_envelope(la, "ws-fail", lease, eol_env, admission=adm, omit={"s"})
    elif case == "bad_envelope_extra_field":
        auth_rows[0][10] = _make_envelope(la, "ws-fail", lease, eol_env, admission=adm, extra={"x": 1})
    elif case == "bad_envelope_bad_admission":
        auth_rows[0][10] = _make_envelope(la, "ws-fail", lease, eol_env, admission="A" * 64)
    elif case == "marked_missing_admission":
        auth_rows[0][10] = _make_envelope(la, "ws-fail", lease, eol_env, admission=None)
        set_single_winner({"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": _settle_work()})
    elif case == "marked_settle_missing_admission":
        auth_rows[0][7] = "settle"
        auth_rows[0][8] = "settle"
        auth_rows[0][10] = _make_envelope(la, "ws-fail", lease, eol_env, admission=None)
        set_single_winner({"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": _settle_work()})
    elif case == "marked_wrong_admission_b_envelope":
        # Marked A is given B's genuine envelope and eol on the same lease while
        # B has a timely winner; A's admission digest rejects the substitution.
        adm_b = _row_admission("row-b", "ws-fail")
        auth_rows[0][10] = _make_envelope(la_b, "ws-fail", lease, eol_env, admission=adm_b)
        set_single_winner({"a": la_b, "kind": "settle", "charge": 10, "record_id": "o1", "work": _settle_work()})
    elif case == "unmarked_wrong_admission":
        auth_rows[0][7] = None
        auth_rows[0][8] = None
        adm_b = _row_admission("row-b", "ws-fail")
        auth_rows[0][10] = _make_envelope(la_b, "ws-fail", lease, eol_env, admission=adm_b)
        set_single_winner({"a": la_b, "kind": "settle", "charge": 10, "record_id": "o1", "work": _settle_work()})
    elif case == "mark_column_payload_mismatch":
        auth_rows[0][7] = None
        auth_rows[0][8] = "settle,hb"
        auth_rows[0][10] = _make_envelope(la, "ws-fail", lease, eol_env, admission=None)
        set_single_winner({"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": _settle_work()})
    elif case == "reap_charged_snap_no_counts":
        set_single_winner(_owner_reap_winner(la, charge=100, counts=None, endpoint=None))
    elif case == "reap_charged_counts_only":
        set_single_winner(_owner_reap_winner(la, charge=100, counts=_SAMPLE_COUNTS, endpoint=None))
    elif case == "reap_charged_bad_endpoint":
        set_single_winner(_owner_reap_winner(la, charge=100, counts=_SAMPLE_COUNTS, endpoint=" anthropic/test "))
    elif case == "reap_owner_snap_ge_seq":
        set_single_winner(_owner_reap_winner(la, charge=100, record_id="o2", snap=2, counts=_SAMPLE_COUNTS, endpoint="anthropic/test"))
    elif case == "reap_owner_with_money":
        w = _owner_reap_winner(la, charge=100, counts=_SAMPLE_COUNTS, endpoint="anthropic/test")
        w["work"]["money"] = _b64std(b'{"charge":100,"est":1000}')
        set_single_winner(w)
    elif case == "reap_owner_over_spend_ceiling":
        set_single_winner(
            _owner_reap_winner(la, charge=1001, estimate=1000, counts=_SAMPLE_COUNTS, endpoint="anthropic/test")
        )
    elif case == "reap_owner_over_stream_ceiling":
        adm_2000 = _row_admission("row-1", "ws-fail", estimate=2000)
        auth_rows[0][4] = "2000"
        auth_rows[0][10] = _make_envelope(la, "ws-fail", lease, eol_env, estimate=1000, admission=adm_2000)
        set_single_winner(
            _owner_reap_winner(la, charge=2001, estimate=1000, counts=_SAMPLE_COUNTS, endpoint="anthropic/test")
        )
    elif case == "reap_owner_contradicted_by_drain_reap_row":
        set_single_winner(
            _owner_reap_winner(la, charge=100, estimate=1000, counts=_SAMPLE_COUNTS, endpoint="anthropic/test"),
            state="draining",
            holds_listed_seq="7",
            has_drain_auth=True,
        )
        winner_rows.append(_drain_reap_row("ws-fail", lease, la))
    elif case == "reap_drain_bad_money":
        w, _ = _drain_reap_winner(la, charge=100, snap=2, counts=_SAMPLE_COUNTS, endpoint="anthropic/test")
        w["work"]["money"] = _b64std(b'{"charge":99,"est":1000}')
        set_single_winner(w)
    elif case == "reap_drain_over_bound":
        w, _ = _drain_reap_winner(la, charge=1001, estimate=1000, snap=2, counts=_SAMPLE_COUNTS, endpoint="anthropic/test")
        set_single_winner(w)
    elif case == "reap_drain_ceil_over_spend_ceiling":
        w, _ = _drain_reap_winner(
            la, charge=1500, estimate=1000, ceil=2000, snap=2, counts=_SAMPLE_COUNTS, endpoint="anthropic/test",
        )
        set_single_winner(w)
    elif case == "reap_drain_snap_contradicted_by_zero_drain_row":
        adm_2000 = _row_admission("row-1", "ws-fail", estimate=2000)
        auth_rows[0][4] = "2000"
        auth_rows[0][10] = _make_envelope(la, "ws-fail", lease, eol_env, estimate=1000, admission=adm_2000)
        w, _ = _drain_reap_winner(
            la, charge=1500, estimate=1000, ceil=2000, snap=4, counts=_SAMPLE_COUNTS, endpoint="openai/stream",
        )
        set_single_winner(w, holds_listed_seq="6")
        winner_rows.append(
            _drain_reap_row("ws-fail", lease, la, charge="0", estimate="1000", door_raise="0", snapshot_owner_seq="0")
        )
    elif case == "reap_drain_snap_contradicted_by_drain_row_charge":
        adm_2000 = _row_admission("row-1", "ws-fail", estimate=2000)
        auth_rows[0][4] = "2000"
        auth_rows[0][10] = _make_envelope(la, "ws-fail", lease, eol_env, estimate=1000, admission=adm_2000)
        w, money_bytes = _drain_reap_winner(
            la, charge=1500, estimate=1000, ceil=2000, snap=4, counts=_SAMPLE_COUNTS, endpoint="openai/stream",
        )
        set_single_winner(w)
        winner_rows.append(
            _drain_reap_row(
                "ws-fail", lease, la, charge="1400", estimate="1000", door_raise="500",
                money=money_bytes, snapshot_owner_seq="4",
            )
        )
    elif case == "reap_drain_snap_contradicted_by_drain_row_snap":
        adm_2000 = _row_admission("row-1", "ws-fail", estimate=2000)
        auth_rows[0][4] = "2000"
        auth_rows[0][10] = _make_envelope(la, "ws-fail", lease, eol_env, estimate=1000, admission=adm_2000)
        w, money_bytes = _drain_reap_winner(
            la, charge=1500, estimate=1000, ceil=2000, snap=4, counts=_SAMPLE_COUNTS, endpoint="openai/stream",
        )
        set_single_winner(w)
        winner_rows.append(
            _drain_reap_row(
                "ws-fail", lease, la, charge="1500", estimate="1000", door_raise="500",
                money=money_bytes, snapshot_owner_seq="5",
            )
        )
    elif case == "reap_drain_snap_missing_drain_row":
        adm_2000 = _row_admission("row-1", "ws-fail", estimate=2000)
        auth_rows[0][4] = "2000"
        auth_rows[0][10] = _make_envelope(la, "ws-fail", lease, eol_env, estimate=1000, admission=adm_2000)
        w, _ = _drain_reap_winner(
            la, charge=1500, estimate=1000, ceil=2000, snap=4, counts=_SAMPLE_COUNTS, endpoint="openai/stream",
        )
        set_single_winner(w)
    elif case == "reap_est_mismatch":
        set_single_winner(_owner_reap_winner(la, charge=100, estimate=999, counts=_SAMPLE_COUNTS, endpoint="anthropic/test"))
    elif case == "reap_zero_missing_drain_row":
        w, _ = _drain_reap_winner(la, charge=0)
        set_single_winner(w, holds_listed_seq="5")
    elif case == "reap_zero_drain_row_seq_1":
        w, money_bytes = _drain_reap_winner(la, charge=0)
        set_single_winner(w, holds_listed_seq="5")
        winner_rows.append(_drain_reap_row("ws-fail", lease, la, money=money_bytes, snapshot_owner_seq="1"))
    elif case == "reap_zero_drain_row_door_raise":
        w, money_bytes = _drain_reap_winner(la, charge=0)
        set_single_winner(w, holds_listed_seq="5")
        winner_rows.append(_drain_reap_row("ws-fail", lease, la, money=money_bytes, door_raise="1"))
    elif case == "reap_zero_with_heartbeat_key":
        w, money_bytes = _drain_reap_winner(la, charge=0)
        w["work"]["gseq"] = 1
        set_single_winner(w, holds_listed_seq="5")
        winner_rows.append(_drain_reap_row("ws-fail", lease, la, money=money_bytes))

    comp_file = tmp_path / "comp.json"
    comp_file.write_text(_comparison_json(["row-1"]), encoding="utf-8")
    apart_file = tmp_path / "apart.txt"
    apart_file.write_text("row-1\n", encoding="utf-8")
    a_file = tmp_path / "auths.json"
    w_file = tmp_path / "winners.json"
    a_file.write_text(_result_set(close_off.APART_AUTH_COLUMNS, auth_rows), encoding="utf-8")
    w_file.write_text(_result_set(close_off.APART_WINNER_COLUMNS, winner_rows), encoding="utf-8")

    code = close_off.main([
        "heartbeat-apart",
        "--start", _DEFAULT_COMP_START,
        "--end", _DEFAULT_COMP_END,
        "--comparison", str(comp_file),
        "--apart", str(apart_file),
        "--auths", str(a_file),
        "--winners", str(w_file),
    ])
    captured = capsys.readouterr()
    assert code == 1, (case, captured.out, captured.err)
    out = json.loads(captured.out)
    assert out[expected_key] == 1 and len(out["faults"]) == 1, (case, out)
    assert "row-1" not in captured.out and "ws-fail" not in captured.out and lease not in captured.out


def test_heartbeat_apart_refuses_incomplete_stale_swapped_or_malformed_inputs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Truncated or swapped apart files, mismatched windows, stale winners
    exports paired with closed leases, packs rejected by Go decodePackStrict
    (including v=2 empty packs), missing leases/packs, duplicate lease-auth
    claims, bad columns, unsorted/duplicate apart ids, violated tr_lease
    constraints, and conflicting batch rows all refuse with exit 2."""
    lease = _make_b64_id(b"lease-refuse-001")
    la = "gwa-" + lease + _make_b64_id(b"rand-refuse-0001")
    la_b = "gwa-" + lease + _make_b64_id(b"rand-refuse-0002")
    eol = "2026-12-28T12:00:00Z"
    expiry = "2026-12-28T10:00:00Z"
    closed_at = "2026-12-28T12:25:00Z"
    env = _make_envelope(la, "ws-refuse", lease, eol, admission=_row_admission("row-1", "ws-refuse"))

    comp_file = tmp_path / "comp.json"
    comp_file.write_text(_comparison_json(["row-1"]), encoding="utf-8")
    apart_file = tmp_path / "apart.txt"
    apart_file.write_text("row-1\n", encoding="utf-8")
    valid_auths = _result_set(
        close_off.APART_AUTH_COLUMNS,
        [_auth_row("row-1", "ws-refuse", lease, env, eol, "closed", "auditor", expiry, closed_at, "2")],
    )
    valid_closed_winners = _result_set(
        close_off.APART_WINNER_COLUMNS,
        [_pack_row("ws-refuse", lease, "closed", "auditor", expiry, closed_at, "2", "1", "1", "0", _pack_bytes([]), "2026-12-28T10:50:00Z")],
    )
    a_file = tmp_path / "auths.json"
    w_file = tmp_path / "winners.json"
    a_file.write_text(valid_auths, encoding="utf-8")
    w_file.write_text(valid_closed_winners, encoding="utf-8")

    def run_cli(
        *,
        start: str = _DEFAULT_COMP_START,
        end: str = _DEFAULT_COMP_END,
        comp: Path = comp_file,
        apart: Path = apart_file,
        auths: list[Path] | None = None,
        winners: list[Path] | None = None,
    ) -> tuple[int, str]:
        argv = [
            "heartbeat-apart", "--start", start, "--end", end,
            "--comparison", str(comp), "--apart", str(apart),
        ]
        for p in [a_file] if auths is None else auths:
            argv += ["--auths", str(p)]
        for p in [w_file] if winners is None else winners:
            argv += ["--winners", str(p)]
        code = close_off.main(argv)
        return code, capsys.readouterr().err

    # 1. Truncated apart.txt is refused.
    empty_apart = tmp_path / "empty_apart.txt"
    empty_apart.write_text("", encoding="utf-8")
    code, err = run_cli(apart=empty_apart, auths=[], winners=[])
    assert code == 2 and "apart file has 0 authorizations, but comparison reported 1" in err

    # 2. Swapped apart file (same count=1, different authorization id) is refused by apart_sha256.
    swapped_apart = tmp_path / "swapped_apart.txt"
    swapped_apart.write_text("row-yesterday\n", encoding="utf-8")
    code, err = run_cli(apart=swapped_apart)
    assert code == 2 and "apart_sha256" in err

    # 3. Yesterday's comparison + yesterday's apart file passed for today's window is refused.
    code, err = run_cli(start="2026-12-29T10:30:00Z", end="2026-12-30T10:30:00Z")
    assert code == 2 and "comparison window does not match" in err

    # 4. Unsorted apart file is refused.
    comp_two = tmp_path / "comp2.json"
    comp_two.write_text(_comparison_json(["row-1", "row-2"]), encoding="utf-8")
    unsorted_apart = tmp_path / "unsorted.txt"
    unsorted_apart.write_text("row-2\nrow-1\n", encoding="utf-8")
    code, err = run_cli(comp=comp_two, apart=unsorted_apart)
    assert code == 2 and "not sorted" in err

    # 5. Earlier winners export (draining v=1 with 1 empty pack) paired with later
    # closed auths export (closed, auditor v=3) is refused (Finding 2).
    a_file.write_text(_result_set(
        close_off.APART_AUTH_COLUMNS,
        [_auth_row("row-1", "ws-refuse", lease, env, eol, "closed", "auditor", expiry, closed_at, "3")],
    ), encoding="utf-8")
    w_file.write_text(_result_set(
        close_off.APART_WINNER_COLUMNS,
        [_pack_row("ws-refuse", lease, "draining", None, expiry, None, "1", "1", "1", "0", _pack_bytes([]), "2026-12-28T10:50:00Z")],
    ), encoding="utf-8")
    code, err = run_cli()
    assert code == 2 and "does not match the closed lease snapshot" in err

    # Also refuse closed winners with stale lease_commit_version (v=2 vs auths v=3).
    w_file.write_text(_result_set(
        close_off.APART_WINNER_COLUMNS,
        [_pack_row("ws-refuse", lease, "closed", "auditor", expiry, closed_at, "2", "1", "1", "0", _pack_bytes([]), "2026-12-28T10:50:00Z")],
    ), encoding="utf-8")
    code, err = run_cli()
    assert code == 2 and "does not match the closed lease snapshot" in err

    # Refuse auditor-closed lease whose pack commit_version equals lease_commit_version.
    a_file.write_text(_result_set(
        close_off.APART_AUTH_COLUMNS,
        [_auth_row("row-1", "ws-refuse", lease, env, eol, "closed", "auditor", expiry, closed_at, "2")],
    ), encoding="utf-8")
    w_file.write_text(_result_set(
        close_off.APART_WINNER_COLUMNS,
        [
            _pack_row("ws-refuse", lease, "closed", "auditor", expiry, closed_at, "2", "2", "1", "0", _pack_bytes([]), "2026-12-28T10:50:00Z"),
            _pack_row("ws-refuse", lease, "closed", "auditor", expiry, closed_at, "2", "2", "2", "0", _pack_bytes([]), "2026-12-28T10:51:00Z"),
        ],
    ), encoding="utf-8")
    code, err = run_cli()
    assert code == 2 and "pack_count exceeds lease_commit_version bound" in err

    # Restore valid closed auths + winners for subsequent checks.
    a_file.write_text(valid_auths, encoding="utf-8")
    w_file.write_text(valid_closed_winners, encoding="utf-8")

    # 6. Failed, wrong-kind, or unbound comparison JSON is refused.
    for bad_comp in (
        _comparison_json(["row-1"], of="settle"),
        _comparison_json(["row-1"], whole=False),
        _comparison_json(["row-1"], counts=False),
        _comparison_json(["row-1"], faults=1),
        _comparison_json(["row-1"], wrong={"differs": 1}),
        json.dumps({"of": "heartbeat", "whole": True, "counts": True, "faults": 0, "wrong": {}, "apart": 1}),
    ):
        bad_c = tmp_path / "bad_comp.json"
        bad_c.write_text(bad_comp, encoding="utf-8")
        code, _ = run_cli(comp=bad_c)
        assert code == 2

    # 7. Non-empty apart without --auths or --winners is refused.
    code, err = run_cli(auths=[], winners=[])
    assert code == 2 and "refused:" in err

    # 8. Lease missing from --winners is refused.
    w_file.write_text(_result_set(close_off.APART_WINNER_COLUMNS, []), encoding="utf-8")
    code, err = run_cli()
    assert code == 2 and "does not cover every lease" in err

    # 9. Dropping an entire pack from a two-pack lease is refused.
    a_file.write_text(_result_set(
        close_off.APART_AUTH_COLUMNS,
        [_auth_row("row-1", "ws-refuse", lease, env, eol, "open", None, expiry, None, "2")],
    ), encoding="utf-8")
    w_file.write_text(_result_set(
        close_off.APART_WINNER_COLUMNS,
        [_pack_row("ws-refuse", lease, "open", None, expiry, None, "2", "2", "1", "1", _pack_bytes([{"a": la_b, "kind": "settle", "charge": 1, "record_id": "o1", "work": _settle_work()}]), "2026-12-28T11:00:00Z")],
    ), encoding="utf-8")
    code, err = run_cli()
    assert code == 2 and "does not include every pack" in err

    # 10. Two apart rows claiming the same lease authorization are refused.
    env_2_dup = _make_envelope(la, "ws-refuse", lease, eol, admission=_row_admission("row-2", "ws-refuse"))
    apart_two = tmp_path / "apart2.txt"
    apart_two.write_text("row-1\nrow-2\n", encoding="utf-8")
    dup_claim_auths = tmp_path / "dup_claim_auths.json"
    dup_claim_auths.write_text(_result_set(
        close_off.APART_AUTH_COLUMNS,
        [
            _auth_row("row-1", "ws-refuse", lease, env, eol, "open", None, expiry, None, "1"),
            _auth_row("row-2", "ws-refuse", lease, env_2_dup, eol, "open", None, expiry, None, "1"),
        ],
    ), encoding="utf-8")
    w_file.write_text(_result_set(
        close_off.APART_WINNER_COLUMNS,
        [_pack_row("ws-refuse", lease, "open", None, expiry, None, "1", "1", "1", "1", _pack_bytes([{"a": la, "kind": "settle", "charge": 1, "record_id": "o1", "work": _settle_work()}]), "2026-12-28T12:05:00Z")],
    ), encoding="utf-8")
    code, err = run_cli(comp=comp_two, apart=apart_two, auths=[dup_claim_auths])
    assert code == 2 and "claims the same lease authorization" in err

    # 11. Every malformed pack rejected by Go decodePackStrict (Finding 4).
    a_file.write_text(_result_set(
        close_off.APART_AUTH_COLUMNS,
        [_auth_row("row-1", "ws-refuse", lease, env, eol, "closed", "auditor", expiry, closed_at, "2")],
    ), encoding="utf-8")
    bad_packs: list[tuple[str, bytes, str]] = [
        ("v2 empty", b'{"v":2,"winners":[]}', "0"),
        ("v0 empty", b'{"v":0,"winners":[]}', "0"),
        ("missing v", b'{"winners":[]}', "0"),
        ("v float", b'{"v":1.0,"winners":[]}', "0"),
        ("v null", b'{"v":null,"winners":[]}', "0"),
        ("missing winners", b'{"v":1}', "0"),
        ("null winners", b'{"v":1,"winners":null}', "0"),
        ("object winners", b'{"v":1,"winners":{}}', "0"),
        ("count mismatch", b'{"v":1,"winners":[]}', "1"),
        ("dup v", b'{"v":1,"v":1,"winners":[]}', "0"),
        ("case V", b'{"V":1,"v":1,"winners":[]}', "0"),
        ("case Winners", b'{"v":1,"Winners":[],"winners":[]}', "0"),
        ("trailing token", b'{"v":1,"winners":[]} {}', "0"),
        ("trailing comma", b'{"v":1,"winners":[],}', "0"),
        ("utf8 bom", b'\xef\xbb\xbf{"v":1,"winners":[]}', "0"),
        ("raw ff outer key", b'{"v":1,"winners":[],"k\xff":1}', "0"),
        ("lone surrogate outer key", b'{"v":1,"winners":[],"\\uD800":1}', "0"),
        ("bad kind case", f'{{"v":1,"winners":[{{"a":"{la}","kind":"Settle","charge":0,"record_id":"o1"}}]}}'.encode(), "1"),
        ("kelvin kind", f'{{"v":1,"winners":[{{"a":"{la}","\\u212aind":"settle","kind":"settle","charge":0,"record_id":"o1"}}]}}'.encode(), "1"),
        ("neg zero charge", f'{{"v":1,"winners":[{{"a":"{la}","kind":"settle","charge":-0,"record_id":"o1"}}]}}'.encode(), "1"),
        ("float charge", f'{{"v":1,"winners":[{{"a":"{la}","kind":"settle","charge":1.0,"record_id":"o1"}}]}}'.encode(), "1"),
        ("overflow charge", f'{{"v":1,"winners":[{{"a":"{la}","kind":"settle","charge":9223372036854775808,"record_id":"o1"}}]}}'.encode(), "1"),
        ("string from_drain", f'{{"v":1,"winners":[{{"a":"{la}","kind":"settle","charge":0,"record_id":"o1","from_drain":"true"}}]}}'.encode(), "1"),
        ("empty record_id", f'{{"v":1,"winners":[{{"a":"{la}","kind":"settle","charge":0,"record_id":""}}]}}'.encode(), "1"),
        ("dup auth in pack", f'{{"v":1,"winners":[{{"a":"{la}","kind":"settle","charge":0,"record_id":"o1"}},{{"a":"{la}","kind":"refund","charge":0,"record_id":"o2"}}]}}'.encode(), "2"),
        ("lone surrogate in a", b'{"v":1,"winners":[{"a":"a\\uD800","kind":"settle","charge":0,"record_id":"o1"}]}', "1"),
        ("raw ff winner val", f'{{"v":1,"winners":[{{"a":"{la}","kind":"settle","charge":0,"record_id":"o1","k":"'.encode() + b"\xff" + b'"}]}', "1"),
    ]
    for label, raw_pack, wcount in bad_packs:
        w_file.write_text(_result_set(
            close_off.APART_WINNER_COLUMNS,
            [_pack_row("ws-refuse", lease, "closed", "auditor", expiry, closed_at, "2", "1", "1", wcount, raw_pack, "2026-12-28T11:00:00Z")],
        ), encoding="utf-8")
        code, _ = run_cli()
        assert code == 2, label

    # 12. Conflicting lease snapshots across two --winners files is refused.
    a_file.write_text(_result_set(
        close_off.APART_AUTH_COLUMNS,
        [_auth_row("row-1", "ws-refuse", lease, env, eol, "open", None, expiry, None, "1")],
    ), encoding="utf-8")
    w2_file = tmp_path / "winners2.json"
    w_file.write_text(_result_set(
        close_off.APART_WINNER_COLUMNS,
        [_pack_row("ws-refuse", lease, "open", None, expiry, None, "1", "1", "1", "0", _pack_bytes([]), "2026-12-28T11:00:00Z")],
    ), encoding="utf-8")
    w2_file.write_text(_result_set(
        close_off.APART_WINNER_COLUMNS,
        [_pack_row("ws-refuse", lease, "open", None, expiry, None, "2", "1", "1", "0", _pack_bytes([]), "2026-12-28T11:00:00Z")],
    ), encoding="utf-8")
    code, err = run_cli(winners=[w_file, w2_file])
    assert code == 2 and "conflicting lease snapshot" in err


def test_windows_size_end_supports_mid_minute_heartbeat_sizes_and_delayed_work(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """close_off.py windows --size-end accepts an arbitrary start (such as
    10:32:17Z), covers windows from floor_10m(S) through window_of(R) for
    delayed work, and computes the section 4.6 latency denominator from timed
    full records in complete windows wholly inside [S, E) alone."""
    base = dt.datetime(2026, 12, 28, 10, 30, tzinfo=dt.UTC)
    s = "2026-12-28T10:32:17Z"
    e = "2026-12-28T11:12:17Z"
    r = "2026-12-28T11:25:00Z"

    def wline(offset_min: int, **counts: Any) -> str:
        ws = base + dt.timedelta(minutes=offset_min)
        we = ws + dt.timedelta(minutes=10)
        entry = (we + dt.timedelta(minutes=10, seconds=3)).strftime("%Y-%m-%dT%H:%M:%S.5Z")
        vals = {**ZERO, **counts}
        if "timed" not in counts:
            vals["timed"] = vals["settles"] - vals["untimed"]
        if "compared" not in counts:
            vals["compared"] = vals["settles"] - vals["record_missing"] - vals["row_missing"] - vals["short"]
        if "equal" not in counts:
            vals["equal"] = vals["compared"] - vals["harmless"] - vals["differing"]
        if "max_ms" not in counts:
            if vals["over_2m"]:
                vals["max_ms"] = 121_000
            elif vals["over_30s"]:
                vals["max_ms"] = 31_000
            elif vals["timed"]:
                vals["max_ms"] = 500
        if "p99_ms" not in counts and vals["timed"]:
            target = (vals["timed"] * 99 + 99) // 100
            if target == vals["timed"]:
                vals["p99_ms"] = vals["max_ms"]
            elif vals["timed"] - vals["over_2m"] < target:
                vals["p99_ms"] = vals["max_ms"]
            elif vals["timed"] - vals["over_30s"] < target:
                vals["p99_ms"] = 31_000
            else:
                vals["p99_ms"] = min(500, vals["max_ms"])
        fields = " ".join(f"{name}={vals[name]}" for name in close_off.COUNTS if name not in close_off.WORDS)
        diff_fields = "none" if not vals["differing"] else f"cost={vals['differing']}"
        harmless_names = "none" if not vals["harmless"] else f"generation_created_at={vals['harmless']}"
        line = (
            f"fastpath record compare: window_start={_z(ws)} window_end={_z(we)} "
            f"settles={vals['settles']} compared={vals['compared']} equal={vals['equal']} "
            f"differing={vals['differing']} diff_fields={diff_fields} harmless={vals['harmless']} "
            f"harmless_names={harmless_names} record_missing={vals['record_missing']} "
            f"row_missing={vals['row_missing']} short={vals['short']} reaps={vals['reaps']} "
            f"refunds={vals['refunds']} releases={vals['releases']} timed={vals['timed']} "
            f"untimed={vals['untimed']} over_30s={vals['over_30s']} over_2m={vals['over_2m']} "
            f"p99_ms={vals['p99_ms']} max_ms={vals['max_ms']} short_timed={vals['short_timed']} "
            f"short_over_30s={vals['short_over_30s']} short_load={vals['short_load']} "
            f"untold={vals['untold']} complete=true"
        )
        assert fields
        return f"{entry}\t{line}"

    # Covering windows: 10:30, 10:40, 10:50, 11:00, 11:10, 11:20 (6 windows).
    # Complete windows wholly inside [10:32:17, 11:12:17): 10:40, 10:50, 11:00 (3 windows).
    # Put 1000 quick settles in partial opening/tail windows and 100 timed full
    # records in the 3 inner windows (100 total -> allows at most 1 late).
    good_lines = [
        wline(0, settles=1000),
        wline(10, settles=40),
        wline(20, settles=30),
        wline(30, settles=30),
        wline(40, settles=1000),
        wline(50, settles=1000, over_30s=1),
    ]
    wpath = tmp_path / "windows.txt"
    wpath.write_text("\n".join(good_lines) + "\n", encoding="utf-8")
    code = close_off.main(["windows", "--from", s, "--through", r, "--size-end", e, str(wpath)])
    assert code == 0
    out = json.loads(capsys.readouterr().out)
    assert out["from"] == "2026-12-28T10:30:00Z" and out["through"] == "2026-12-28T11:20:00Z"
    assert out["windows"] == 6 and out["hundredth_of"] == 100 and out["late"] == 1 and out["faults"] == []

    # One more late record in the opening partial window [10:30, 10:40) pushes
    # late to 2 > 1% of 100 -> fails even though opening/tail windows have 3,000 quick settles.
    too_late = [wline(0, settles=1000, over_30s=1), *good_lines[1:]]
    wpath.write_text("\n".join(too_late) + "\n", encoding="utf-8")
    code = close_off.main(["windows", "--from", s, "--through", r, "--size-end", e, str(wpath)])
    assert code == 1
    out_late = json.loads(capsys.readouterr().out)
    assert out_late["hundredth_of"] == 100 and out_late["late"] == 2
    assert any("allows 1" in f for f in out_late["faults"])

    # Missing delayed-work window 11:20 fails the check.
    wpath.write_text("\n".join(good_lines[:-1]) + "\n", encoding="utf-8")
    assert close_off.main(["windows", "--from", s, "--through", r, "--size-end", e, str(wpath)]) == 1
    capsys.readouterr()

    # Refusals on invalid flag combinations and ordering.
    for bad_args in (
        ["windows", "--from", s, "--through", r, "--size-end", s, str(wpath)],
        ["windows", "--from", s, "--through", "2026-12-28T11:00:00Z", "--size-end", e, str(wpath)],
        ["windows", "--from", "2026-12-28T10:30:00Z", "--through", r, "--size-end", e, "--of", "100", str(wpath)],
        # A settle size and a day each ask for a number of their own.
        ["windows", "--from", "2026-12-28T10:30:00Z", "--through", r, "--of", "100", "--may-be-empty", str(wpath)],
        ["windows", "--from", "2026-12-28T10:30:00Z", "--through", "2026-12-29T10:45:00Z", "--day-end", "2026-12-29T10:30:00Z",
         "--may-be-empty", str(wpath)],
    ):
        assert close_off.main(bad_args) == 2
        capsys.readouterr()


def test_a_window_that_may_be_empty_is_held_to_all_but_a_number_timed() -> None:
    """A late one within the window or after its end is a fault with none on time beside it."""
    def faults(first: dict[str, int], after: dict[str, int], *, may_be_empty: bool = True) -> list[str]:
        lines = [_window(0, **first), _window(10, **after)]
        found = close_off.close_windows(
            close_off.read_windows(lines), start=DAY, through=_at(15), size_end=_at(10), may_be_empty=may_be_empty)
        return [fault.split(":", 1)[0] for fault in found["faults"]]

    none, one, late = {"settles": 0}, {"settles": 1}, {"settles": 1, "over_30s": 1}
    assert faults(none, none) == faults(none, one) == faults(one, none) == []
    assert faults(none, none, may_be_empty=False) == faults(none, one, may_be_empty=False) == ["nothing to take a hundredth of"]
    assert faults(none, late) == faults(late, none) == ["late is 1 over the windows"]


def test_comparison_day_to_heartbeat_apart_round_trip_blocks_swapped_apart_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """End-to-end binding between comparison_day.py and close_off.py
    heartbeat-apart: two windows each with one apart stream cannot exchange
    their apart files."""
    s1 = comparison_day.milliseconds("2026-12-27T10:30:00Z")
    e1 = s1 + 6 * 3_600_000
    s2 = comparison_day.milliseconds("2026-12-28T10:30:00Z")
    e2 = s2 + 6 * 3_600_000

    def run_window(name: str, start_ms: int, end_ms: int, auth_id: str) -> tuple[Path, Path]:
        hour = dt.datetime.fromtimestamp((start_ms // 1000 // 3600 + 1) * 3600, tz=dt.UTC).strftime("%Y-%m-%dT%H")
        hour_ms = comparison_day.milliseconds(hour + ":00:00Z")
        t0 = '{"arrived":0}'
        t1 = '{"arrived":1011,"decided":1,"heartbeat_marked":1000,"same":10}'
        lines = [
            f"inst-1 {comparison_day._iso_ms(start_ms - 60_000)} INFO trusted_router.services.shape_counts metric=heartbeat_rules process=a1 last=0 at_ms={start_ms - 60_000} totals={t0}\n",
            f"inst-1 {comparison_day._iso_ms(start_ms + 60_000)} INFO trusted_router.services.shape_counts metric=heartbeat_rules process=a1 last=0 at_ms={start_ms + 60_000} totals={t0}\n",
        ]
        for at in range(start_ms + 5 * 60_000, end_ms, 5 * 60_000):
            if at < hour_ms:
                lines.append(f"inst-1 {comparison_day._iso_ms(at)} INFO trusted_router.services.shape_counts metric=heartbeat_rules process=a1 last=0 at_ms={at} totals={t0}\n")
            else:
                lines.append(
                    f"inst-1 {comparison_day._iso_ms(at)} INFO trusted_router.services.shape_counts metric=heartbeat_rules process=a1 last=0 at_ms={at} totals={t1} "
                    f'held_back={{"same@{hour}":10}}\n'
                )
        lines.extend(
            f"inst-1 {comparison_day._iso_ms(after)} INFO trusted_router.services.shape_counts metric=heartbeat_rules process=a1 last=0 at_ms={after} totals={t1} "
            f'held_back={{"same@{hour}":10}}\n'
            for after in (end_ms + 60_000, end_ms + 11 * 60_000)
        )
        lines.append(f"inst-1 fastpath.heartbeat_rules_apart process=a1 end=decided number=1 authorization_id={auth_id} seq=2\n")
        log_f = tmp_path / f"{name}.log"
        served_f = tmp_path / f"{name}.served"
        apart_f = tmp_path / f"{name}.apart"
        comp_f = tmp_path / f"{name}.comp.json"
        log_f.write_text("".join(lines), encoding="utf-8")
        served_f.write_text(f"inst-1 {comparison_day._iso_ms(start_ms + 5 * 60_000)}\n", encoding="utf-8")
        assert (
            comparison_day.main([
                "--of", "heartbeat", "--size",
                "--start", comparison_day._iso_ms(start_ms), "--end", comparison_day._iso_ms(end_ms),
                "--served", str(served_f), "--apart", str(apart_f), str(log_f),
            ])
            == 0
        )
        comp_f.write_text(capsys.readouterr().out, encoding="utf-8")
        return comp_f, apart_f

    comp_y, apart_y = run_window("yesterday", s1, e1, "auth-yesterday-b")
    comp_t, apart_t = run_window("today", s2, e2, "auth-today-a")

    lease_y = _make_b64_id(b"lease-yester-001")
    la_y = "gwa-" + lease_y + _make_b64_id(b"rand-yester-0001")
    eol_y = "2026-12-27T12:00:00Z"
    exp_y = "2026-12-27T10:00:00Z"
    env_y = _make_envelope(la_y, "ws-1", lease_y, eol_y, admission=_row_admission("auth-yesterday-b", "ws-1"))
    auths_y = tmp_path / "auths_y.json"
    winners_y = tmp_path / "winners_y.json"
    auths_y.write_text(_result_set(
        close_off.APART_AUTH_COLUMNS,
        [_auth_row("auth-yesterday-b", "ws-1", lease_y, env_y, eol_y, "open", None, exp_y, None, "1")],
    ), encoding="utf-8")
    winners_y.write_text(_result_set(
        close_off.APART_WINNER_COLUMNS,
        [_pack_row("ws-1", lease_y, "open", None, exp_y, None, "1", "1", "1", "1", _pack_bytes([{"a": la_y, "kind": "settle", "charge": 10, "record_id": "o1", "work": _settle_work()}]), "2026-12-27T12:05:00Z")],
    ), encoding="utf-8")

    # Yesterday's genuine pair passes for yesterday's window.
    assert (
        close_off.main([
            "heartbeat-apart",
            "--start", "2026-12-27T10:30:00Z", "--end", "2026-12-27T16:30:00Z",
            "--comparison", str(comp_y), "--apart", str(apart_y),
            "--auths", str(auths_y), "--winners", str(winners_y),
        ])
        == 0
    )
    capsys.readouterr()

    # Swapping yesterday's apart file into today's comparison is refused (exit 2).
    assert (
        close_off.main([
            "heartbeat-apart",
            "--start", "2026-12-28T10:30:00Z", "--end", "2026-12-28T16:30:00Z",
            "--comparison", str(comp_t), "--apart", str(apart_y),
            "--auths", str(auths_y), "--winners", str(winners_y),
        ])
        == 2
    )
    assert "apart_sha256" in capsys.readouterr().err

    # Passing yesterday's comparison + apart file for today's window is refused (exit 2).
    assert (
        close_off.main([
            "heartbeat-apart",
            "--start", "2026-12-28T10:30:00Z", "--end", "2026-12-28T16:30:00Z",
            "--comparison", str(comp_y), "--apart", str(apart_y),
            "--auths", str(auths_y), "--winners", str(winners_y),
        ])
        == 2
    )
    assert "comparison window does not match" in capsys.readouterr().err
    assert apart_t.read_text(encoding="utf-8") == "auth-today-a\n"


def test_heartbeat_apart_reads_a_commit_with_no_winner_with_or_without_its_empty_pack(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """A commit with no winner stores no pack (commit.go); the releases before
    stored an empty one. The two exports of a lease get one answer, whatever it
    is. An export that has fewer packs than the lease's count is refused."""
    lease = _make_b64_id(b"lease-packs-0001")
    la = "gwa-" + lease + _make_b64_id(b"rand-packs-00001")
    eol = "2026-12-28T12:00:00Z"
    expiry = "2026-12-28T10:00:00Z"
    closed_at = "2026-12-28T12:25:00Z"
    env = _make_envelope(la, "ws-packs", lease, eol, admission=_row_admission("row-1", "ws-packs"))
    comp_file = tmp_path / "comp.json"
    comp_file.write_text(_comparison_json(["row-1"]), encoding="utf-8")
    apart_file = tmp_path / "apart.txt"
    apart_file.write_text("row-1\n", encoding="utf-8")
    a_file = tmp_path / "auths.json"
    w_file = tmp_path / "winners.json"

    def run_case(auth_row: list[Any], win_rows: list[list[Any]]) -> tuple[int, str, str]:
        a_file.write_text(_result_set(close_off.APART_AUTH_COLUMNS, [auth_row]), encoding="utf-8")
        w_file.write_text(_result_set(close_off.APART_WINNER_COLUMNS, win_rows), encoding="utf-8")
        code = close_off.main([
            "heartbeat-apart",
            "--start", _DEFAULT_COMP_START,
            "--end", _DEFAULT_COMP_END,
            "--comparison", str(comp_file),
            "--apart", str(apart_file),
            "--auths", str(a_file),
            "--winners", str(w_file),
        ])
        cap = capsys.readouterr()
        return code, cap.out, cap.err

    settle = {"a": la, "kind": "settle", "charge": 10, "work": _settle_work()}
    adopted = {"a": "gwa-" + lease + _make_b64_id(b"rand-packs-00002"), "kind": "refund", "charge": 0,
               "record_id": _drain_refund_id(), "work": _disp_work()}
    released = _auth_row("row-1", "ws-packs", lease, env, eol, "closed", "auditor", expiry, closed_at, "3")
    settled = _auth_row("row-1", "ws-packs", lease, env, eol, "open", None, expiry, None, "3")

    def packs(auth: list[Any], stored: list[tuple[str, list[dict[str, Any]], str]]) -> list[list[Any]]:
        lease_part = auth[-5:]
        assert lease_part in (["closed", "auditor", expiry, closed_at, "3"], ["open", None, expiry, None, "3"])
        head = ("ws-packs", lease, *lease_part, str(len(stored)))
        return [
            _pack_row(*head, version, str(len(winners)), _pack_bytes(winners), done) for version, winners, done in stored
        ] or [_pack_row(*head)]

    early, late = "2026-12-28T10:30:00Z", "2026-12-28T12:05:00Z"
    cases: list[tuple[str, list[Any], list[tuple[str, list[dict[str, Any]], str]], int, Any]] = [
        ("closed with no winner at all", released, [("1", [], early), ("2", [], early)], 0, {"closed_released": 1, "winners": 0}),
        ("a settle after commits without one", settled,
         [("1", [], early), ("2", [], early), ("3", [{**settle, "record_id": "o3"}], late)], 0, {"closed_released": 0, "winners": 1}),
        # Each commit without a winner took a number of the owner's at least.
        ("a settle whose number the commits before it took", settled,
         [("1", [], early), ("2", [], early), ("3", [{**settle, "record_id": "o2"}], late)], 2, "must strictly increase"),
        # The adopted refund's number is after those two, so it is 3 at least.
        ("a settle whose number the winner before it in its pack took", settled,
         [("1", [], early), ("2", [], early),
          ("3", [adopted, {**settle, "record_id": "o3"}], late)],
         2, "must strictly increase within a pack"),
    ]
    for name, auth, stored, want, said in cases:
        whole = run_case(auth, packs(auth, stored))
        sparse = run_case(auth, packs(auth, [row for row in stored if row[1]]))
        assert whole == sparse, name
        code, out_text, err = whole
        assert code == want, (name, whole)
        assert said in err if want else said.items() <= json.loads(out_text).items(), (name, whole)

    # Commits without a pack are counted, not listed. The last number that there
    # is can be adopted, and by one winner only.
    last = 2**63 - 1
    other = {**adopted, "a": "gwa-" + lease + _make_b64_id(b"rand-packs-00003")}
    taking = {**settle, "record_id": _drain_settle_id()}
    for commits, winners, refused in (
        (2**62, [{**settle, "record_id": f"o{2**62}"}], None),
        (last, [{**settle, "record_id": f"o{2**62}"}], "must strictly increase"),
        (last, [taking], None),
        (last, [taking, other], "exceed INT64 range"),
    ):
        # An adopted winner has its row in the drain log.
        drained = [_drain_auth_row("ws-packs", lease, w["a"]) for w in winners if not w["record_id"].startswith("o")]
        row = _pack_row("ws-packs", lease, *settled[-5:-1], str(commits), "1", str(commits), str(len(winners)),
                        _pack_bytes(winners), late, drain_auth_count=str(len(drained)))
        code, out_text, err = run_case([*settled[:-1], str(commits)], [row, *drained])
        assert code == (2 if refused else 0), (commits, winners, out_text, err)
        assert refused in err if refused else json.loads(out_text)["winners"] == 1, (commits, winners, out_text, err)

    # A version that the lease has not reached is no commit of its, whoever asks.
    a_file.write_text(_result_set(close_off.APART_AUTH_COLUMNS, [settled]), encoding="utf-8")
    auths = close_off.read_apart_auths([("auths", a_file.read_text(encoding="utf-8"))])
    for reached, code_ok in ((3, True), (2, False), (1, False)):
        rows = packs(settled, [("3", [{**settle, "record_id": "o3"}], late)])
        snaps, by_auth, drains = close_off.read_apart_winners(
            [("winners", _result_set(close_off.APART_WINNER_COLUMNS, rows))])
        snaps["ws-packs", lease]["lease_commit_version"] = reached
        for row in auths.values():
            row["lease_commit_version"] = reached
        if code_ok:
            assert close_off.close_heartbeat_apart(["row-1"], auths, snaps, by_auth, drains)["winners"] == 1
            continue
        with pytest.raises(close_off.Refused, match="outside its lease_commit_version bound"):
            close_off.close_heartbeat_apart(["row-1"], auths, snaps, by_auth, drains)

    # The lease's own count says how many packs there are.
    for auth, stored in ((released, [("1", [], early)]), (settled, [("3", [{**settle, "record_id": "o3"}], late)])):
        rows = packs(auth, stored)
        for row in rows:
            row[[name for name, _ in close_off.APART_WINNER_COLUMNS].index("pack_count")] = "2"
        code, _, err = run_case(auth, rows)
        assert code == 2 and "does not include every pack" in err


def test_heartbeat_apart_refuses_contradictory_drain_and_closure_evidence(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """An auditor-closed lease with no winner despite an exported drain reap
    (close.go:163-188), a drain reap row on an open lease (reap.go:87-90), and
    a from_drain winner on an open lease (commit.go:586-590) are refused. A
    charged drain snapshot reap whose exported drain row matches passes."""
    lease = _make_b64_id(b"lease-drain-0001")
    la = "gwa-" + lease + _make_b64_id(b"rand-drain-00001")
    eol = "2026-12-28T12:00:00Z"
    expiry = "2026-12-28T10:00:00Z"
    closed_at = "2026-12-28T12:25:00Z"
    env = _make_envelope(la, "ws-drain", lease, eol, admission=_row_admission("row-1", "ws-drain"))
    comp_file = tmp_path / "comp.json"
    comp_file.write_text(_comparison_json(["row-1"]), encoding="utf-8")
    apart_file = tmp_path / "apart.txt"
    apart_file.write_text("row-1\n", encoding="utf-8")
    a_file = tmp_path / "auths.json"
    w_file = tmp_path / "winners.json"

    def run_case(auth_row: list[Any], win_rows: list[list[Any]]) -> tuple[int, str, str]:
        a_file.write_text(_result_set(close_off.APART_AUTH_COLUMNS, [auth_row]), encoding="utf-8")
        w_file.write_text(_result_set(close_off.APART_WINNER_COLUMNS, win_rows), encoding="utf-8")
        code = close_off.main([
            "heartbeat-apart",
            "--start", _DEFAULT_COMP_START,
            "--end", _DEFAULT_COMP_END,
            "--comparison", str(comp_file),
            "--apart", str(apart_file),
            "--auths", str(a_file),
            "--winners", str(w_file),
        ])
        cap = capsys.readouterr()
        return code, cap.out, cap.err

    # 1. Auditor-closed lease with no winner for A despite an exported
    # drain_reap row for A is refused via CLI (read_apart_winners).
    code, _, err = run_case(
        _auth_row("row-1", "ws-drain", lease, env, eol, "closed", "auditor", expiry, closed_at, "2"),
        [
            _pack_row("ws-drain", lease, "closed", "auditor", expiry, closed_at, "2", "1", "1", "0", _pack_bytes([]), "2026-12-28T10:30:00Z", holds_listed_seq="5"),
            _drain_reap_row("ws-drain", lease, la),
        ],
    )
    assert code == 2 and "drain_reap row with no stored winner" in err

    # 2. Direct close_heartbeat_apart call also refuses an auditor-closed lease
    # with no winner when drain_reaps names that authorization.
    auths = close_off.read_apart_auths([(
        "auths",
        _result_set(
            close_off.APART_AUTH_COLUMNS,
            [_auth_row("row-1", "ws-drain", lease, env, eol, "closed", "auditor", expiry, closed_at, "2")],
        ),
    )])
    lease_snaps, winners_map, _ = close_off.read_apart_winners([(
        "winners",
        _result_set(
            close_off.APART_WINNER_COLUMNS,
            [
                _pack_row("ws-drain", lease, "closed", "auditor", expiry, closed_at, "2", "1", "1", "0", _pack_bytes([]), "2026-12-28T10:30:00Z", holds_listed_seq="5"),
            ],
        ),
    )])
    lease_snaps[("ws-drain", lease)]["drain_auths"] = frozenset({la})
    direct_drain = {
        ("ws-drain", lease, la, f"reap-{la}"): {
            "charge": 0,
            "estimate": 1000,
            "door_raise": 0,
            "record_digest": _SAMPLE_DIGEST,
            "money": b'{"charge":0,"est":1000}',
            "snapshot_owner_seq": 0,
            "cause": "reap",
        },
    }
    with pytest.raises(close_off.Refused, match="undecided authorization in tr_lease_drain"):
        close_off.close_heartbeat_apart(["row-1"], auths, lease_snaps, winners_map, direct_drain)

    # 3. Drain reap row on an open lease is refused (reap.go:87-90).
    code, _, err = run_case(
        _auth_row("row-1", "ws-drain", lease, env, eol, "open", None, expiry, None, "1"),
        [
            _pack_row("ws-drain", lease, "open", None, expiry, None, "1", "1", "1", "0", _pack_bytes([]), "2026-12-28T10:30:00Z", drain_auth_count="1"),
            _drain_reap_row("ws-drain", lease, la),
            _drain_auth_row("ws-drain", lease, la),
        ],
    )
    assert code == 2 and "open lease" in err

    # 4. A from_drain winner on an open lease is refused (commit.go:586-590).
    drain_snap_w, _ = _drain_reap_winner(
        la, charge=100, estimate=1000, snap=2, counts=_SAMPLE_COUNTS, endpoint="openai/stream",
    )
    code, _, err = run_case(
        _auth_row("row-1", "ws-drain", lease, env, eol, "open", None, expiry, None, "2"),
        [
            _pack_row("ws-drain", lease, "open", None, expiry, None, "2", "2", "1", "0", _pack_bytes([]), "2026-12-28T11:59:00Z", drain_auth_count="1"),
            _pack_row("ws-drain", lease, "open", None, expiry, None, "2", "2", "2", "1", _pack_bytes([drain_snap_w]), "2026-12-28T12:05:00Z", drain_auth_count="1"),
            _drain_auth_row("ws-drain", lease, la),
        ],
    )
    assert code == 2 and "from_drain winner on an open lease" in err

    # 5. Control: a draining lease with a boundary pack, a charged drain
    # snapshot reap in pack 2, and its exact matching drain_reap row passes.
    adm_2000 = _row_admission("row-1", "ws-drain", estimate=2000)
    env_2000 = _make_envelope(la, "ws-drain", lease, eol, estimate=1000, admission=adm_2000)
    w_match, money_match = _drain_reap_winner(
        la, charge=1500, estimate=1000, ceil=2000, snap=4, counts=_SAMPLE_COUNTS, endpoint="openai/stream",
    )
    code, out_text, err = run_case(
        _auth_row("row-1", "ws-drain", lease, env_2000, eol, "draining", None, expiry, None, "2", estimate="2000"),
        [
            _pack_row("ws-drain", lease, "draining", None, expiry, None, "2", "2", "1", "0", _pack_bytes([]), "2026-12-28T11:59:00Z", drain_auth_count="1"),
            _pack_row("ws-drain", lease, "draining", None, expiry, None, "2", "2", "2", "1", _pack_bytes([w_match]), "2026-12-28T12:05:00Z", drain_auth_count="1"),
            _drain_reap_row(
                "ws-drain", lease, la, charge="1500", estimate="1000", door_raise="500",
                money=money_match, snapshot_owner_seq="4",
            ),
            _drain_auth_row("ws-drain", lease, la),
        ],
    )
    assert code == 0 and err == ""
    assert json.loads(out_text)["winners"] == 1

    # 6. Removing the matching drain_reap row from the same snap=4 drain reap
    # denies winner credit and fails as bad_reap.
    code, out_text, err = run_case(
        _auth_row("row-1", "ws-drain", lease, env_2000, eol, "draining", None, expiry, None, "2", estimate="2000"),
        [
            _pack_row("ws-drain", lease, "draining", None, expiry, None, "2", "2", "1", "0", _pack_bytes([]), "2026-12-28T11:59:00Z", drain_auth_count="1"),
            _pack_row("ws-drain", lease, "draining", None, expiry, None, "2", "2", "2", "1", _pack_bytes([w_match]), "2026-12-28T12:05:00Z", drain_auth_count="1"),
            _drain_auth_row("ws-drain", lease, la),
        ],
    )
    assert code == 1 and err == ""
    out_missing = json.loads(out_text)
    assert out_missing["winners"] == 0 and out_missing["bad_reap"] == 1


def test_heartbeat_apart_refuses_impossible_zero_charge_terminal_kinds(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Refund and release winners with non-zero charge are forbidden by
    fastpath/internal/record/record.go:363-375 and are refused both during pack
    decoding and in direct close_heartbeat_apart calls."""
    lease = _make_b64_id(b"lease-zerochg-01")
    la = "gwa-" + lease + _make_b64_id(b"rand-zerochg-001")
    eol = "2026-12-28T12:00:00Z"
    expiry = "2026-12-28T10:00:00Z"
    env = _make_envelope(la, "ws-zero", lease, eol, admission=_row_admission("row-1", "ws-zero"))
    comp_file = tmp_path / "comp.json"
    comp_file.write_text(_comparison_json(["row-1"]), encoding="utf-8")
    apart_file = tmp_path / "apart.txt"
    apart_file.write_text("row-1\n", encoding="utf-8")
    a_file = tmp_path / "auths.json"
    w_file = tmp_path / "winners.json"
    auth_row = _auth_row("row-1", "ws-zero", lease, env, eol, "open", None, expiry, None, "1")
    a_file.write_text(_result_set(close_off.APART_AUTH_COLUMNS, [auth_row]), encoding="utf-8")

    for kind in ("refund", "release"):
        bad_winner = {"a": la, "kind": kind, "charge": 1, "record_id": "o1", "work": _disp_work()}
        w_file.write_text(
            _result_set(
                close_off.APART_WINNER_COLUMNS,
                [_pack_row("ws-zero", lease, "open", None, expiry, None, "1", "1", "1", "1", _pack_bytes([bad_winner]), "2026-12-28T12:05:00Z")],
            ),
            encoding="utf-8",
        )
        code = close_off.main([
            "heartbeat-apart",
            "--start", _DEFAULT_COMP_START,
            "--end", _DEFAULT_COMP_END,
            "--comparison", str(comp_file),
            "--apart", str(apart_file),
            "--auths", str(a_file),
            "--winners", str(w_file),
        ])
        err = capsys.readouterr().err
        assert code == 2 and "strict pack decoder" in err, (kind, code, err)

        # Direct close_heartbeat_apart call also refuses non-zero refund/release.
        auths = close_off.read_apart_auths([("auths", a_file.read_text(encoding="utf-8"))])
        lease_snaps, _, _ = close_off.read_apart_winners([(
            "winners",
            _result_set(
                close_off.APART_WINNER_COLUMNS,
                [_pack_row("ws-zero", lease, "open", None, expiry, None, "1", "1", "1", "0", _pack_bytes([]), "2026-12-28T12:05:00Z")],
            ),
        )])
        done_ts = close_off._moment("2026-12-28T12:05:00Z")
        with pytest.raises(close_off.Refused, match="non-zero charge"):
            close_off.close_heartbeat_apart(
                ["row-1"],
                auths,
                lease_snaps,
                {("ws-zero", lease, la): {1: ({**bad_winner, "from_drain": False, "work": json.dumps(_disp_work()).encode("utf-8")}, done_ts)}},
                {},
            )

    # Control: an owner reap charging exactly the spend ceiling (1000) passes
    # once the lease's expiry exceeds the stream reap cutoff.
    exact_reap = _owner_reap_winner(
        la, charge=1000, estimate=1000, record_id="o5", snap=2, counts=_SAMPLE_COUNTS, endpoint="anthropic/test",
    )
    a_file.write_text(
        _result_set(
            close_off.APART_AUTH_COLUMNS,
            [_auth_row("row-1", "ws-zero", lease, env, eol, "open", None, "2026-12-28T11:50:00Z", None, "1")],
        ),
        encoding="utf-8",
    )
    w_file.write_text(
        _result_set(
            close_off.APART_WINNER_COLUMNS,
            [_pack_row("ws-zero", lease, "open", None, "2026-12-28T11:50:00Z", None, "1", "1", "1", "1", _pack_bytes([exact_reap]), "2026-12-28T12:05:00Z")],
        ),
        encoding="utf-8",
    )
    assert close_off.main([
        "heartbeat-apart",
        "--start", _DEFAULT_COMP_START,
        "--end", _DEFAULT_COMP_END,
        "--comparison", str(comp_file),
        "--apart", str(apart_file),
        "--auths", str(a_file),
        "--winners", str(w_file),
    ]) == 0
    assert json.loads(capsys.readouterr().out)["winners"] == 1


def test_heartbeat_apart_refuses_impossible_boundary_histories(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Auditor closure and drain winners both require an earlier boundary commit
    that itself produced a pack (commit.go:495-508,805-809 and close.go:49-52)."""
    lease = _make_b64_id(b"lease-bound-0001")
    la = "gwa-" + lease + _make_b64_id(b"rand-bound-00001")
    eol = "2026-12-28T12:00:00Z"
    expiry = "2026-12-28T10:00:00Z"
    closed_at = "2026-12-28T12:25:00Z"
    env = _make_envelope(la, "ws-bound", lease, eol, admission=_row_admission("row-1", "ws-bound"))
    comp_file = tmp_path / "comp.json"
    comp_file.write_text(_comparison_json(["row-1"]), encoding="utf-8")
    apart_file = tmp_path / "apart.txt"
    apart_file.write_text("row-1\n", encoding="utf-8")
    a_file = tmp_path / "auths.json"
    w_file = tmp_path / "winners.json"

    def run_case(auth_row: list[Any], win_rows: list[list[Any]]) -> tuple[int, str, str]:
        a_file.write_text(_result_set(close_off.APART_AUTH_COLUMNS, [auth_row]), encoding="utf-8")
        w_file.write_text(_result_set(close_off.APART_WINNER_COLUMNS, win_rows), encoding="utf-8")
        code = close_off.main([
            "heartbeat-apart",
            "--start", _DEFAULT_COMP_START,
            "--end", _DEFAULT_COMP_END,
            "--comparison", str(comp_file),
            "--apart", str(apart_file),
            "--auths", str(a_file),
            "--winners", str(w_file),
        ])
        cap = capsys.readouterr()
        return code, cap.out, cap.err

    # 1. Auditor closure at version 1 with zero packs is refused.
    code, _, err = run_case(
        _auth_row("row-1", "ws-bound", lease, env, eol, "draining", None, expiry, None, "0"),
        [_pack_row("ws-bound", lease, "closed", "auditor", expiry, closed_at, "1", "0")],
    )
    assert code == 2 and "lease_commit_version >= 2" in err

    code, _, err = run_case(
        _auth_row("row-1", "ws-bound", lease, env, eol, "closed", "auditor", expiry, closed_at, "1"),
        [_pack_row("ws-bound", lease, "closed", "auditor", expiry, closed_at, "1", "0")],
    )
    assert code == 2 and "lease_commit_version >= 2" in err

    # Direct close_heartbeat_apart call also refuses auditor closure below version 2.
    auths_draining = close_off.read_apart_auths([(
        "auths",
        _result_set(
            close_off.APART_AUTH_COLUMNS,
            [_auth_row("row-1", "ws-bound", lease, env, eol, "draining", None, expiry, None, "0")],
        ),
    )])
    with pytest.raises(close_off.Refused, match="below lease_commit_version 2"):
        close_off.close_heartbeat_apart(
            ["row-1"],
            auths_draining,
            {
                ("ws-bound", lease): {
                    "state": "closed",
                    "close_kind": "auditor",
                    "expiry": close_off._moment(expiry),
                    "closed_at": close_off._moment(closed_at),
                    "lease_commit_version": 1,
                    "holds_listed_seq": None,
                    "boundary_seq": 0,
                    "gap_seq": None,
                    "pack_count": 0,
                    "open_holds": frozenset(),
                    "drain_auths": frozenset(),
                }
            },
            {},
            {},
        )

    # 2. A drain winner in pack 1 on a draining lease is refused, both directly
    # in read_apart_winners and via CLI.
    drain_w, drain_money = _drain_reap_winner(
        la, charge=100, estimate=1000, snap=2, counts=_SAMPLE_COUNTS, endpoint="openai/stream",
    )
    drain_pack1_rows = [
        _pack_row("ws-bound", lease, "draining", None, expiry, None, "1", "1", "1", "1", _pack_bytes([drain_w]), "2026-12-28T12:05:00Z", drain_auth_count="1"),
        _drain_reap_row("ws-bound", lease, la, charge="100", estimate="1000", door_raise="0", money=drain_money, snapshot_owner_seq="2"),
        _drain_auth_row("ws-bound", lease, la),
    ]
    with pytest.raises(close_off.Refused, match="earlier boundary commit"):
        close_off.read_apart_winners([("winners", _result_set(close_off.APART_WINNER_COLUMNS, drain_pack1_rows))])
    code, _, err = run_case(
        _auth_row("row-1", "ws-bound", lease, env, eol, "draining", None, expiry, None, "1"),
        drain_pack1_rows,
    )
    assert code == 2 and "earlier boundary commit" in err

    # Direct close_heartbeat_apart call also refuses a drain winner in pack 1.
    done_ts = close_off._moment("2026-12-28T12:05:00Z")
    with pytest.raises(close_off.Refused, match="earlier boundary commit"):
        close_off.close_heartbeat_apart(
            ["row-1"],
            auths_draining,
            {
                ("ws-bound", lease): {
                    "state": "draining",
                    "close_kind": None,
                    "expiry": close_off._moment(expiry),
                    "closed_at": None,
                    "lease_commit_version": 1,
                    "holds_listed_seq": None,
                    "boundary_seq": 2,
                    "gap_seq": None,
                    "pack_count": 1,
                    "open_holds": frozenset(),
                    "drain_auths": frozenset({la}),
                }
            },
            {("ws-bound", lease, la): {1: ({**drain_w, "work": json.dumps(drain_w["work"]).encode("utf-8")}, done_ts)}},
            {},
        )

    # 3. A drain_reap row on a draining lease with commit_version 0 is refused.
    code, _, err = run_case(
        _auth_row("row-1", "ws-bound", lease, env, eol, "draining", None, expiry, None, "0"),
        [
            _pack_row("ws-bound", lease, "draining", None, expiry, None, "0", "0", drain_auth_count="1"),
            _drain_reap_row("ws-bound", lease, la),
            _drain_auth_row("ws-bound", lease, la),
        ],
    )
    assert code == 2 and "no boundary commit" in err

    # 4. An open lease at version 1 cannot close as auditor at version 2 because
    # boundary_seq is null while open and needs its own commit before close.
    code, _, err = run_case(
        _auth_row("row-1", "ws-bound", lease, env, eol, "open", None, expiry, None, "1"),
        [_pack_row("ws-bound", lease, "closed", "auditor", expiry, closed_at, "2", "1", "1", "0", _pack_bytes([]), "2026-12-28T10:30:00Z")],
    )
    assert code == 2 and "auditor close without advancing" in err

    # Control: open at version 1 -> auditor closed at version 3 (packs 1 and 2) passes.
    code, out_text, err = run_case(
        _auth_row("row-1", "ws-bound", lease, env, eol, "open", None, expiry, None, "1"),
        [
            _pack_row("ws-bound", lease, "closed", "auditor", expiry, closed_at, "3", "2", "1", "0", _pack_bytes([]), "2026-12-28T10:20:00Z"),
            _pack_row("ws-bound", lease, "closed", "auditor", expiry, closed_at, "3", "2", "2", "0", _pack_bytes([]), "2026-12-28T10:30:00Z"),
        ],
    )
    assert code == 0 and err == ""
    assert json.loads(out_text)["closed_released"] == 1

    # 5. An open lease at version 1 cannot have a drain winner in pack 2 because
    # commit 2 is the earliest commit that can store boundary_seq.
    code, _, err = run_case(
        _auth_row("row-1", "ws-bound", lease, env, eol, "open", None, expiry, None, "1"),
        [
            _pack_row("ws-bound", lease, "draining", None, expiry, None, "2", "2", "1", "0", _pack_bytes([]), "2026-12-28T10:20:00Z", drain_auth_count="1"),
            _pack_row("ws-bound", lease, "draining", None, expiry, None, "2", "2", "2", "1", _pack_bytes([drain_w]), "2026-12-28T12:05:00Z", drain_auth_count="1"),
            _drain_reap_row("ws-bound", lease, la, charge="100", estimate="1000", door_raise="0", money=drain_money, snapshot_owner_seq="2"),
            _drain_auth_row("ws-bound", lease, la),
        ],
    )
    assert code == 2 and "earlier boundary commit" in err

    # Control: open at version 1 -> draining at version 3 with drain winner in pack 3 passes.
    code, out_text, err = run_case(
        _auth_row("row-1", "ws-bound", lease, env, eol, "open", None, expiry, None, "1"),
        [
            _pack_row("ws-bound", lease, "draining", None, expiry, None, "3", "3", "1", "0", _pack_bytes([]), "2026-12-28T10:20:00Z", drain_auth_count="1"),
            _pack_row("ws-bound", lease, "draining", None, expiry, None, "3", "3", "2", "0", _pack_bytes([]), "2026-12-28T10:30:00Z", drain_auth_count="1"),
            _pack_row("ws-bound", lease, "draining", None, expiry, None, "3", "3", "3", "1", _pack_bytes([drain_w]), "2026-12-28T12:05:00Z", drain_auth_count="1"),
            _drain_reap_row("ws-bound", lease, la, charge="100", estimate="1000", door_raise="0", money=drain_money, snapshot_owner_seq="2"),
            _drain_auth_row("ws-bound", lease, la),
        ],
    )
    assert code == 0 and err == ""
    assert json.loads(out_text)["winners"] == 1


def test_heartbeat_apart_refuses_drain_reap_contradicting_non_reap_or_mismatched_winner(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """A stored winner deletes the hold (commit.go:625-627) and Store.Reap
    requires that hold and no earlier drain terminal (reap.go:95-135), so an
    exported drain reap cannot coexist with a settle, refund, release, or
    non-matching winner."""
    lease = _make_b64_id(b"lease-reapc-0001")
    la = "gwa-" + lease + _make_b64_id(b"rand-reapc-00001")
    eol = "2026-12-28T12:00:00Z"
    expiry = "2026-12-28T10:00:00Z"
    closed_at = "2026-12-28T11:00:00Z"
    env = _make_envelope(la, "ws-reapc", lease, eol, admission=_row_admission("row-1", "ws-reapc"))
    comp_file = tmp_path / "comp.json"
    comp_file.write_text(_comparison_json(["row-1"]), encoding="utf-8")
    apart_file = tmp_path / "apart.txt"
    apart_file.write_text("row-1\n", encoding="utf-8")
    a_file = tmp_path / "auths.json"
    w_file = tmp_path / "winners.json"

    def run_case(auth_row: list[Any], win_rows: list[list[Any]]) -> tuple[int, str, str]:
        a_file.write_text(_result_set(close_off.APART_AUTH_COLUMNS, [auth_row]), encoding="utf-8")
        w_file.write_text(_result_set(close_off.APART_WINNER_COLUMNS, win_rows), encoding="utf-8")
        code = close_off.main([
            "heartbeat-apart",
            "--start", _DEFAULT_COMP_START,
            "--end", _DEFAULT_COMP_END,
            "--comparison", str(comp_file),
            "--apart", str(apart_file),
            "--auths", str(a_file),
            "--winners", str(w_file),
        ])
        cap = capsys.readouterr()
        return code, cap.out, cap.err

    # 1. Exported zero drain reap alongside a timely owner settle, refund,
    # release, or drain settle is refused on both draining and closed leases.
    non_reap_winners: list[dict[str, Any]] = [
        {"a": la, "kind": "settle", "charge": 50, "record_id": "o1", "work": _settle_work()},
        {"a": la, "kind": "refund", "charge": 0, "record_id": "o1", "work": _disp_work()},
        {"a": la, "kind": "release", "charge": 0, "record_id": "o1", "work": _disp_work()},
        {"a": la, "kind": "settle", "charge": 50, "from_drain": True, "record_id": _drain_settle_id(charge=50), "work": _drain_settle_work()},
    ]
    for w_obj in non_reap_winners:
        win_rows_non_reap = [
            _pack_row("ws-reapc", lease, "draining", None, expiry, None, "2", "2", "1", "0", _pack_bytes([]), "2026-12-28T11:59:00Z", holds_listed_seq="6", drain_auth_count="1"),
            _pack_row("ws-reapc", lease, "draining", None, expiry, None, "2", "2", "2", "1", _pack_bytes([w_obj]), "2026-12-28T12:05:00Z", holds_listed_seq="6", drain_auth_count="1"),
            _drain_reap_row("ws-reapc", lease, la),
            _drain_auth_row("ws-reapc", lease, la),
        ]
        with pytest.raises(close_off.Refused, match="non-reap stored winner"):
            close_off.read_apart_winners([("winners", _result_set(close_off.APART_WINNER_COLUMNS, win_rows_non_reap))])
        code, _, err = run_case(
            _auth_row("row-1", "ws-reapc", lease, env, eol, "draining", None, expiry, None, "2"),
            win_rows_non_reap,
        )
        assert code == 2 and "non-reap stored winner" in err, (w_obj, code, err)

    code, _, err = run_case(
        _auth_row("row-1", "ws-reapc", lease, env, eol, "closed", "auditor", expiry, closed_at, "2"),
        [
            _pack_row("ws-reapc", lease, "closed", "auditor", expiry, closed_at, "2", "1", "1", "1", _pack_bytes([non_reap_winners[0]]), "2026-12-28T12:05:00Z", holds_listed_seq="6", drain_auth_count="1"),
            _drain_reap_row("ws-reapc", lease, la),
            _drain_auth_row("ws-reapc", lease, la),
        ],
    )
    assert code == 2 and "non-reap stored winner" in err

    # 2. Direct close_heartbeat_apart call also refuses an owner settle paired
    # with an exported drain reap row.
    auths = close_off.read_apart_auths([(
        "auths",
        _result_set(
            close_off.APART_AUTH_COLUMNS,
            [_auth_row("row-1", "ws-reapc", lease, env, eol, "draining", None, expiry, None, "1")],
        ),
    )])
    lease_snaps, winners_map, _ = close_off.read_apart_winners([(
        "winners",
        _result_set(
            close_off.APART_WINNER_COLUMNS,
            [
                _pack_row("ws-reapc", lease, "draining", None, expiry, None, "1", "1", "1", "1", _pack_bytes([non_reap_winners[0]]), "2026-12-28T12:05:00Z", holds_listed_seq="6", drain_auth_count="1"),
                _drain_auth_row("ws-reapc", lease, la),
            ],
        ),
    )])
    direct_drain = {
        ("ws-reapc", lease, la, f"reap-{la}"): {
            "charge": 0,
            "estimate": 1000,
            "door_raise": 0,
            "record_digest": _SAMPLE_DIGEST,
            "money": b'{"charge":0,"est":1000}',
            "snapshot_owner_seq": 0,
            "cause": "reap",
        },
    }
    with pytest.raises(close_off.Refused, match="non-reap stored winner"):
        close_off.close_heartbeat_apart(["row-1"], auths, lease_snaps, winners_map, direct_drain)

    # 3. Exported drain reap on an auditor-closed lease with an owner reap
    # instead of the matching drain reap is refused in read_apart_winners, via
    # CLI, and in direct close_heartbeat_apart calls.
    owner_reap = _owner_reap_winner(
        la, charge=100, estimate=1000, record_id="o5", snap=2, counts=_SAMPLE_COUNTS, endpoint="anthropic/test",
    )
    closed_owner_reap_rows = [
        _pack_row("ws-reapc", lease, "closed", "auditor", expiry, closed_at, "2", "1", "1", "1", _pack_bytes([owner_reap]), "2026-12-28T12:05:00Z", holds_listed_seq="7", drain_auth_count="1"),
        _drain_reap_row("ws-reapc", lease, la),
        _drain_auth_row("ws-reapc", lease, la),
    ]
    with pytest.raises(close_off.Refused, match="matching drain reap winner"):
        close_off.read_apart_winners([("winners", _result_set(close_off.APART_WINNER_COLUMNS, closed_owner_reap_rows))])
    code, _, err = run_case(
        _auth_row("row-1", "ws-reapc", lease, env, eol, "closed", "auditor", expiry, closed_at, "2"),
        closed_owner_reap_rows,
    )
    assert code == 2 and "matching drain reap winner" in err

    auths_closed = close_off.read_apart_auths([(
        "auths",
        _result_set(
            close_off.APART_AUTH_COLUMNS,
            [_auth_row("row-1", "ws-reapc", lease, env, eol, "closed", "auditor", expiry, closed_at, "2")],
        ),
    )])
    snaps_closed, winners_owner_reap, _ = close_off.read_apart_winners([(
        "winners",
        _result_set(
            close_off.APART_WINNER_COLUMNS,
            [
                _pack_row("ws-reapc", lease, "closed", "auditor", expiry, closed_at, "2", "1", "1", "1", _pack_bytes([owner_reap]), "2026-12-28T12:05:00Z", holds_listed_seq="7", drain_auth_count="1"),
                _drain_auth_row("ws-reapc", lease, la),
            ],
        ),
    )])
    with pytest.raises(close_off.Refused, match="matching drain reap winner"):
        close_off.close_heartbeat_apart(["row-1"], auths_closed, snaps_closed, winners_owner_reap, direct_drain)

    # 4. Duplicate drain_reap rows for one authorization with distinct record_ids
    # are refused, as is a drain reap whose record_id differs from the winner.
    zero_w, zero_money = _drain_reap_winner(la, charge=0, estimate=1000)
    code, _, err = run_case(
        _auth_row("row-1", "ws-reapc", lease, env, eol, "draining", None, expiry, None, "2"),
        [
            _pack_row("ws-reapc", lease, "draining", None, expiry, None, "2", "2", "1", "0", _pack_bytes([]), "2026-12-28T11:59:00Z", holds_listed_seq="6", drain_auth_count="1"),
            _pack_row("ws-reapc", lease, "draining", None, expiry, None, "2", "2", "2", "1", _pack_bytes([zero_w]), "2026-12-28T12:05:00Z", holds_listed_seq="6", drain_auth_count="1"),
            _drain_reap_row("ws-reapc", lease, la, money=zero_money),
            _drain_reap_row("ws-reapc", lease, la, record_id="reap-other", money=zero_money),
            _drain_auth_row("ws-reapc", lease, la),
        ],
    )
    assert code == 2 and "duplicate drain_reap row" in err

    snap_w, snap_money = _drain_reap_winner(
        la, charge=100, estimate=1000, snap=2, counts=_SAMPLE_COUNTS, endpoint="openai/stream",
    )
    code, _, err = run_case(
        _auth_row("row-1", "ws-reapc", lease, env, eol, "draining", None, expiry, None, "2"),
        [
            _pack_row("ws-reapc", lease, "draining", None, expiry, None, "2", "2", "1", "0", _pack_bytes([]), "2026-12-28T11:59:00Z", holds_listed_seq="6", drain_auth_count="1"),
            _pack_row("ws-reapc", lease, "draining", None, expiry, None, "2", "2", "2", "1", _pack_bytes([snap_w]), "2026-12-28T12:05:00Z", holds_listed_seq="6", drain_auth_count="1"),
            _drain_reap_row("ws-reapc", lease, la, record_id="reap-other", charge="100", estimate="1000", door_raise="0", money=snap_money, snapshot_owner_seq="2"),
            _drain_auth_row("ws-reapc", lease, la),
        ],
    )
    assert code == 2 and "does not match its drain reap winner" in err

    # 5. Control: exported zero drain reap alongside its matching drain reap
    # winner passes.
    code, out_text, err = run_case(
        _auth_row("row-1", "ws-reapc", lease, env, eol, "draining", None, expiry, None, "2"),
        [
            _pack_row("ws-reapc", lease, "draining", None, expiry, None, "2", "2", "1", "0", _pack_bytes([]), "2026-12-28T11:59:00Z", holds_listed_seq="6", drain_auth_count="1"),
            _pack_row("ws-reapc", lease, "draining", None, expiry, None, "2", "2", "2", "1", _pack_bytes([zero_w]), "2026-12-28T12:05:00Z", holds_listed_seq="6", drain_auth_count="1"),
            _drain_reap_row("ws-reapc", lease, la, money=zero_money),
            _drain_auth_row("ws-reapc", lease, la),
        ],
    )
    assert code == 0 and err == ""
    assert json.loads(out_text)["winners"] == 1


def test_heartbeat_apart_refuses_draining_lease_expiry_change(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Only open leases can renew (fastpath/internal/store/lease.go:240-244), so
    a draining lease cannot reappear with a different expiry in winners."""
    lease = _make_b64_id(b"lease-expir-0001")
    la = "gwa-" + lease + _make_b64_id(b"rand-expir-00001")
    eol = "2026-12-28T12:00:00Z"
    exp_1000 = "2026-12-28T10:00:00Z"
    exp_1001 = "2026-12-28T10:01:00Z"
    exp_0959 = "2026-12-28T09:59:00Z"
    closed_late_for_1000 = "2026-12-28T12:31:30Z"
    env = _make_envelope(la, "ws-exp", lease, eol, admission=_row_admission("row-1", "ws-exp"))
    comp_file = tmp_path / "comp.json"
    comp_file.write_text(_comparison_json(["row-1"]), encoding="utf-8")
    apart_file = tmp_path / "apart.txt"
    apart_file.write_text("row-1\n", encoding="utf-8")
    a_file = tmp_path / "auths.json"
    w_file = tmp_path / "winners.json"

    def run_case(auth_row: list[Any], win_rows: list[list[Any]]) -> tuple[int, str, str]:
        a_file.write_text(_result_set(close_off.APART_AUTH_COLUMNS, [auth_row]), encoding="utf-8")
        w_file.write_text(_result_set(close_off.APART_WINNER_COLUMNS, win_rows), encoding="utf-8")
        code = close_off.main([
            "heartbeat-apart",
            "--start", _DEFAULT_COMP_START,
            "--end", _DEFAULT_COMP_END,
            "--comparison", str(comp_file),
            "--apart", str(apart_file),
            "--auths", str(a_file),
            "--winners", str(w_file),
        ])
        cap = capsys.readouterr()
        return code, cap.out, cap.err

    # 1. Draining lease with expiry 10:00 reappearing auditor-closed with expiry
    # 10:01 and closure at 12:31:30 is refused instead of earning closed_released.
    code, _, err = run_case(
        _auth_row("row-1", "ws-exp", lease, env, eol, "draining", None, exp_1000, None, "1"),
        [_pack_row("ws-exp", lease, "closed", "auditor", exp_1001, closed_late_for_1000, "2", "1", "1", "0", _pack_bytes([]), "2026-12-28T10:30:00Z")],
    )
    assert code == 2 and "changes expiry of a draining lease" in err

    # 2. Draining lease with expiry 10:00 moving to 10:01 while still draining,
    # or moving backward to 09:59 on close, is also refused.
    code, _, err = run_case(
        _auth_row("row-1", "ws-exp", lease, env, eol, "draining", None, exp_1000, None, "1"),
        [_pack_row("ws-exp", lease, "draining", None, exp_1001, None, "1", "1", "1", "0", _pack_bytes([]), "2026-12-28T10:30:00Z")],
    )
    assert code == 2 and "changes expiry of a draining lease" in err

    code, _, err = run_case(
        _auth_row("row-1", "ws-exp", lease, env, eol, "draining", None, exp_1000, None, "1"),
        [_pack_row("ws-exp", lease, "closed", "auditor", exp_0959, "2026-12-28T12:25:00Z", "2", "1", "1", "0", _pack_bytes([]), "2026-12-28T10:30:00Z")],
    )
    assert code == 2 and "changes expiry of a draining lease" in err

    # 3. Control: an open lease with expiry 10:00 can renew to 10:01 before
    # draining and closing at 12:31:30.
    code, out_text, err = run_case(
        _auth_row("row-1", "ws-exp", lease, env, eol, "open", None, exp_1000, None, "0"),
        [_pack_row("ws-exp", lease, "closed", "auditor", exp_1001, closed_late_for_1000, "2", "1", "1", "0", _pack_bytes([]), "2026-12-28T10:30:00Z")],
    )
    assert code == 0 and err == ""
    assert json.loads(out_text)["closed_released"] == 1


def test_heartbeat_apart_refuses_conflicting_owner_sequence_claims(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """One owner sequence on a lease identifies one record
    (auditor/member.go:675-706,729-732), so conflicting sequence claims across
    winners or drain reap rows on one lease are refused."""
    lease_1 = _make_b64_id(b"lease-seq-000001")
    lease_2 = _make_b64_id(b"lease-seq-000002")
    la_a = "gwa-" + lease_1 + _make_b64_id(b"rand-seq-0000001")
    la_b = "gwa-" + lease_1 + _make_b64_id(b"rand-seq-0000002")
    la_other_lease = "gwa-" + lease_2 + _make_b64_id(b"rand-seq-0000003")
    eol = "2026-12-28T12:00:00Z"
    expiry = "2026-12-28T10:00:00Z"
    env_a = _make_envelope(la_a, "ws-seq", lease_1, eol, admission=_row_admission("row-a", "ws-seq"))
    env_b = _make_envelope(la_b, "ws-seq", lease_1, eol, admission=_row_admission("row-b", "ws-seq"))
    env_other = _make_envelope(la_other_lease, "ws-seq", lease_2, eol, admission=_row_admission("row-b", "ws-seq"))
    comp_file = tmp_path / "comp.json"
    comp_file.write_text(_comparison_json(["row-a", "row-b"]), encoding="utf-8")
    apart_file = tmp_path / "apart.txt"
    apart_file.write_text("row-a\nrow-b\n", encoding="utf-8")
    a_file = tmp_path / "auths.json"
    w_file = tmp_path / "winners.json"

    def run_case(auth_rows: list[list[Any]], win_rows: list[list[Any]]) -> tuple[int, str, str]:
        a_file.write_text(_result_set(close_off.APART_AUTH_COLUMNS, auth_rows), encoding="utf-8")
        w_file.write_text(_result_set(close_off.APART_WINNER_COLUMNS, win_rows), encoding="utf-8")
        code = close_off.main([
            "heartbeat-apart",
            "--start", _DEFAULT_COMP_START,
            "--end", _DEFAULT_COMP_END,
            "--comparison", str(comp_file),
            "--apart", str(apart_file),
            "--auths", str(a_file),
            "--winners", str(w_file),
        ])
        cap = capsys.readouterr()
        return code, cap.out, cap.err

    auth_pair_open = [
        _auth_row("row-a", "ws-seq", lease_1, env_a, eol, "open", None, expiry, None, "2"),
        _auth_row("row-b", "ws-seq", lease_1, env_b, eol, "open", None, expiry, None, "2"),
    ]

    # 1. Refund at o2 and another authorization's owner reap claiming snap=2
    # collide on owner sequence 2 (refused in read_apart_winners, CLI, and
    # direct close_heartbeat_apart calls).
    refund_o2 = {"a": la_a, "kind": "refund", "charge": 0, "record_id": "o2", "work": _disp_work()}
    reap_snap2 = _owner_reap_winner(
        la_b, charge=100, estimate=1000, record_id="o5", snap=2, counts=_SAMPLE_COUNTS, endpoint="anthropic/test",
    )
    conflict_rows = [
        _pack_row("ws-seq", lease_1, "open", None, expiry, None, "2", "2", "1", "1", _pack_bytes([refund_o2]), "2026-12-28T12:05:00Z"),
        _pack_row("ws-seq", lease_1, "open", None, expiry, None, "2", "2", "2", "1", _pack_bytes([reap_snap2]), "2026-12-28T12:05:00Z"),
    ]
    with pytest.raises(close_off.Refused, match="conflicting owner sequence claims"):
        close_off.read_apart_winners([("winners", _result_set(close_off.APART_WINNER_COLUMNS, conflict_rows))])
    code, _, err = run_case(auth_pair_open, conflict_rows)
    assert code == 2 and "conflicting owner sequence claims" in err

    # Direct close_heartbeat_apart call also refuses the same sequence conflict.
    done_ts = close_off._moment("2026-12-28T12:05:00Z")
    auths_direct = close_off.read_apart_auths([("auths", _result_set(close_off.APART_AUTH_COLUMNS, auth_pair_open))])
    snaps_direct = {
        ("ws-seq", lease_1): {
            "state": "open",
            "close_kind": None,
            "expiry": close_off._moment(expiry),
            "closed_at": None,
            "lease_commit_version": 2,
            "holds_listed_seq": None,
            "pack_count": 2,
        }
    }
    winners_conflict: close_off.ApartWinners = {
        ("ws-seq", lease_1, la_a): {1: ({**refund_o2, "from_drain": False, "work": json.dumps(_disp_work()).encode("utf-8")}, done_ts)},
        ("ws-seq", lease_1, la_b): {
            2: ({**reap_snap2, "from_drain": False, "work": json.dumps(reap_snap2["work"]).encode("utf-8")}, done_ts)
        },
    }
    with pytest.raises(close_off.Refused, match="conflicting owner sequence claims"):
        close_off.close_heartbeat_apart(["row-a", "row-b"], auths_direct, snaps_direct, winners_conflict, {})

    # 2. Two different authorizations both claiming snap=3 on one lease are refused.
    reap_a_snap3 = _owner_reap_winner(
        la_a, charge=100, estimate=1000, record_id="o5", snap=3, counts=_SAMPLE_COUNTS, endpoint="anthropic/test",
    )
    reap_b_snap3 = _owner_reap_winner(
        la_b, charge=100, estimate=1000, record_id="o6", snap=3, counts=_SAMPLE_COUNTS, endpoint="anthropic/test",
    )
    code, _, err = run_case(
        auth_pair_open,
        [
            _pack_row("ws-seq", lease_1, "open", None, expiry, None, "2", "2", "1", "1", _pack_bytes([reap_a_snap3]), "2026-12-28T12:05:00Z"),
            _pack_row("ws-seq", lease_1, "open", None, expiry, None, "2", "2", "2", "1", _pack_bytes([reap_b_snap3]), "2026-12-28T12:05:00Z"),
        ],
    )
    assert code == 2 and "conflicting owner sequence claims" in err

    # 3. Two different authorizations both claiming o2 on one lease are refused.
    settle_b_o2 = {"a": la_b, "kind": "settle", "charge": 10, "record_id": "o2", "work": _settle_work()}
    code, _, err = run_case(
        auth_pair_open,
        [
            _pack_row("ws-seq", lease_1, "open", None, expiry, None, "2", "2", "1", "1", _pack_bytes([refund_o2]), "2026-12-28T12:05:00Z"),
            _pack_row("ws-seq", lease_1, "open", None, expiry, None, "2", "2", "2", "1", _pack_bytes([settle_b_o2]), "2026-12-28T12:05:00Z"),
        ],
    )
    assert code == 2 and "conflicting owner sequence claims" in err

    # 4. Terminal o4 for A and a drain_reap row claiming snapshot_owner_seq=4
    # for B on the same draining lease are refused.
    settle_a_o4 = {"a": la_a, "kind": "settle", "charge": 10, "record_id": "o4", "work": _settle_work()}
    drain_b_snap4, drain_b_money = _drain_reap_winner(
        la_b, charge=100, estimate=1000, snap=4, counts=_SAMPLE_COUNTS, endpoint="openai/stream",
    )
    auth_pair_draining = [
        _auth_row("row-a", "ws-seq", lease_1, env_a, eol, "draining", None, expiry, None, "2"),
        _auth_row("row-b", "ws-seq", lease_1, env_b, eol, "draining", None, expiry, None, "2"),
    ]
    code, _, err = run_case(
        auth_pair_draining,
        [
            _pack_row("ws-seq", lease_1, "draining", None, expiry, None, "2", "2", "1", "1", _pack_bytes([settle_a_o4]), "2026-12-28T12:05:00Z"),
            _pack_row("ws-seq", lease_1, "draining", None, expiry, None, "2", "2", "2", "1", _pack_bytes([drain_b_snap4]), "2026-12-28T12:05:00Z"),
            _drain_reap_row("ws-seq", lease_1, la_b, charge="100", estimate="1000", door_raise="0", money=drain_b_money, snapshot_owner_seq="4"),
        ],
    )
    assert code == 2 and "conflicting owner sequence claims" in err

    # 5. Control: matching drain reap winner and drain_reap row both naming
    # snap=4 for B alongside o2 for A pass, and identical sequence numbers on
    # two separate leases pass.
    code, out_text, err = run_case(
        auth_pair_draining,
        [
            _pack_row("ws-seq", lease_1, "draining", None, expiry, None, "2", "2", "1", "1", _pack_bytes([refund_o2]), "2026-12-28T12:05:00Z", drain_auth_count="1"),
            _pack_row("ws-seq", lease_1, "draining", None, expiry, None, "2", "2", "2", "1", _pack_bytes([drain_b_snap4]), "2026-12-28T12:05:00Z", drain_auth_count="1"),
            _drain_reap_row("ws-seq", lease_1, la_b, charge="100", estimate="1000", door_raise="0", money=drain_b_money, snapshot_owner_seq="4"),
            _drain_auth_row("ws-seq", lease_1, la_b),
        ],
    )
    assert code == 0 and err == ""
    assert json.loads(out_text)["winners"] == 2

    reap_other_snap2 = _owner_reap_winner(
        la_other_lease, charge=100, estimate=1000, record_id="o5", snap=2, counts=_SAMPLE_COUNTS, endpoint="anthropic/test",
    )
    expiry_reap = "2026-12-28T11:50:00Z"
    code, out_text, err = run_case(
        [
            _auth_row("row-a", "ws-seq", lease_1, env_a, eol, "open", None, expiry, None, "1"),
            _auth_row("row-b", "ws-seq", lease_2, env_other, eol, "open", None, expiry_reap, None, "1"),
        ],
        [
            _pack_row("ws-seq", lease_1, "open", None, expiry, None, "1", "1", "1", "1", _pack_bytes([refund_o2]), "2026-12-28T12:05:00Z"),
            _pack_row("ws-seq", lease_2, "open", None, expiry_reap, None, "1", "1", "1", "1", _pack_bytes([reap_other_snap2]), "2026-12-28T12:05:00Z"),
        ],
    )
    assert code == 0 and err == ""
    assert json.loads(out_text)["winners"] == 2


def test_heartbeat_apart_applies_strongest_open_snapshot_to_all_lease_drain_winners(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """An open snapshot on any authorization of a lease sets the earliest
    possible boundary commit for every drain winner and drain reap row on that
    lease (fastpath/internal/store/commit.go:581-590, reap.go:87-90)."""
    lease = _make_b64_id(b"lease-openb-0001")
    la_a = "gwa-" + lease + _make_b64_id(b"rand-openb-00001")
    la_b = "gwa-" + lease + _make_b64_id(b"rand-openb-00002")
    eol = "2026-12-28T12:00:00Z"
    expiry = "2026-12-28T10:00:00Z"
    env_a = _make_envelope(la_a, "ws-openb", lease, eol, admission=_row_admission("row-a", "ws-openb"))
    env_b = _make_envelope(la_b, "ws-openb", lease, eol, admission=_row_admission("row-b", "ws-openb"))
    comp_file = tmp_path / "comp.json"
    comp_file.write_text(_comparison_json(["row-a", "row-b"]), encoding="utf-8")
    apart_file = tmp_path / "apart.txt"
    apart_file.write_text("row-a\nrow-b\n", encoding="utf-8")
    a_file = tmp_path / "auths.json"
    w_file = tmp_path / "winners.json"

    def run_case(auth_rows: list[list[Any]], win_rows: list[list[Any]]) -> tuple[int, str, str]:
        a_file.write_text(_result_set(close_off.APART_AUTH_COLUMNS, auth_rows), encoding="utf-8")
        w_file.write_text(_result_set(close_off.APART_WINNER_COLUMNS, win_rows), encoding="utf-8")
        code = close_off.main([
            "heartbeat-apart",
            "--start", _DEFAULT_COMP_START,
            "--end", _DEFAULT_COMP_END,
            "--comparison", str(comp_file),
            "--apart", str(apart_file),
            "--auths", str(a_file),
            "--winners", str(w_file),
        ])
        cap = capsys.readouterr()
        return code, cap.out, cap.err

    refund_a = {"a": la_a, "kind": "refund", "charge": 0, "record_id": "o2", "work": _disp_work()}
    drain_b, drain_b_money = _drain_reap_winner(
        la_b, charge=100, estimate=1000, snap=4, counts=_SAMPLE_COUNTS, endpoint="openai/stream",
    )
    drain_b_row = _drain_reap_row(
        "ws-openb", lease, la_b, charge="100", estimate="1000", door_raise="0",
        money=drain_b_money, snapshot_owner_seq="4",
    )

    # 1. A's export shows open version 1 and B's later batch shows draining
    # version 2. B's drain reap in pack 2 is refused because version 2 is the
    # earliest possible boundary commit and B needs pack 3.
    mixed_auths = [
        _auth_row("row-a", "ws-openb", lease, env_a, eol, "open", None, expiry, None, "1"),
        _auth_row("row-b", "ws-openb", lease, env_b, eol, "draining", None, expiry, None, "2"),
    ]
    pack2_drain = [
        _pack_row("ws-openb", lease, "draining", None, expiry, None, "2", "2", "1", "1", _pack_bytes([refund_a]), "2026-12-28T12:05:00Z", drain_auth_count="1"),
        _pack_row("ws-openb", lease, "draining", None, expiry, None, "2", "2", "2", "1", _pack_bytes([drain_b]), "2026-12-28T12:05:00Z", drain_auth_count="1"),
        drain_b_row,
        _drain_auth_row("ws-openb", lease, la_b),
    ]
    code, _, err = run_case(mixed_auths, pack2_drain)
    assert code == 2 and "earlier boundary commit" in err

    # Reversing which row is open also refuses B's drain reap in pack 2.
    code, _, err = run_case(
        [
            _auth_row("row-a", "ws-openb", lease, env_a, eol, "draining", None, expiry, None, "2"),
            _auth_row("row-b", "ws-openb", lease, env_b, eol, "open", None, expiry, None, "1"),
        ],
        pack2_drain,
    )
    assert code == 2 and "earlier boundary commit" in err

    # 2. When A is open at version 1 and B is open at version 2, the strongest
    # open snapshot is version 2 so a drain winner in pack 3 is refused.
    code, _, err = run_case(
        [
            _auth_row("row-a", "ws-openb", lease, env_a, eol, "open", None, expiry, None, "1"),
            _auth_row("row-b", "ws-openb", lease, env_b, eol, "open", None, expiry, None, "2"),
        ],
        [
            _pack_row("ws-openb", lease, "draining", None, expiry, None, "3", "3", "1", "1", _pack_bytes([refund_a]), "2026-12-28T12:05:00Z", drain_auth_count="1"),
            _pack_row("ws-openb", lease, "draining", None, expiry, None, "3", "3", "2", "0", _pack_bytes([]), "2026-12-28T12:05:00Z", drain_auth_count="1"),
            _pack_row("ws-openb", lease, "draining", None, expiry, None, "3", "3", "3", "1", _pack_bytes([drain_b]), "2026-12-28T12:05:00Z", drain_auth_count="1"),
            drain_b_row,
            _drain_auth_row("ws-openb", lease, la_b),
        ],
    )
    assert code == 2 and "earlier boundary commit" in err

    # 3. A open at version 1 and B draining at version 1 with a drain_reap row
    # at version 1 is refused because no boundary commit occurred after open v1.
    code, _, err = run_case(
        [
            _auth_row("row-a", "ws-openb", lease, env_a, eol, "open", None, expiry, None, "1"),
            _auth_row("row-b", "ws-openb", lease, env_b, eol, "draining", None, expiry, None, "1"),
        ],
        [
            _pack_row("ws-openb", lease, "draining", None, expiry, None, "1", "1", "1", "1", _pack_bytes([refund_a]), "2026-12-28T12:05:00Z", drain_auth_count="1"),
            drain_b_row,
            _drain_auth_row("ws-openb", lease, la_b),
        ],
    )
    assert code == 2 and "boundary commit after the open lease snapshot" in err

    # 4. Control: with open version 1 on A and draining version 2 on B, pack 2
    # holds the boundary commit and pack 3 holds B's drain reap.
    code, out_text, err = run_case(
        mixed_auths,
        [
            _pack_row("ws-openb", lease, "draining", None, expiry, None, "3", "3", "1", "1", _pack_bytes([refund_a]), "2026-12-28T12:05:00Z", drain_auth_count="1"),
            _pack_row("ws-openb", lease, "draining", None, expiry, None, "3", "3", "2", "0", _pack_bytes([]), "2026-12-28T12:05:00Z", drain_auth_count="1"),
            _pack_row("ws-openb", lease, "draining", None, expiry, None, "3", "3", "3", "1", _pack_bytes([drain_b]), "2026-12-28T12:05:00Z", drain_auth_count="1"),
            drain_b_row,
            _drain_auth_row("ws-openb", lease, la_b),
        ],
    )
    assert code == 0 and err == ""
    assert json.loads(out_text)["winners"] == 2


def test_heartbeat_apart_refuses_premature_auditor_closure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """A winnerless apart authorization can come only from an unlisted lease
    whose owner crashed before logging the hold. That lease cannot close before
    expiry + MaxLife + Grace (2h21m) (store/close.go:49-54,
    auditor/runtime.go:844-859)."""
    lease = _make_b64_id(b"lease-early-0001")
    la = "gwa-" + lease + _make_b64_id(b"rand-early-00001")
    eol = "2026-12-28T12:00:00Z"
    expiry = "2026-12-28T10:00:00.500000000Z"
    env = _make_envelope(la, "ws-early", lease, eol, admission=_row_admission("row-1", "ws-early"))
    comp_file = tmp_path / "comp.json"
    comp_file.write_text(_comparison_json(["row-1"]), encoding="utf-8")
    apart_file = tmp_path / "apart.txt"
    apart_file.write_text("row-1\n", encoding="utf-8")
    a_file = tmp_path / "auths.json"
    w_file = tmp_path / "winners.json"

    def run_case(auth_row: list[Any], win_rows: list[list[Any]]) -> tuple[int, str, str]:
        a_file.write_text(_result_set(close_off.APART_AUTH_COLUMNS, [auth_row]), encoding="utf-8")
        w_file.write_text(_result_set(close_off.APART_WINNER_COLUMNS, win_rows), encoding="utf-8")
        code = close_off.main([
            "heartbeat-apart",
            "--start", _DEFAULT_COMP_START,
            "--end", _DEFAULT_COMP_END,
            "--comparison", str(comp_file),
            "--apart", str(apart_file),
            "--auths", str(a_file),
            "--winners", str(w_file),
        ])
        cap = capsys.readouterr()
        return code, cap.out, cap.err

    # 1. Closure at 11:00 and closure 1ns before expiry + 2h21m are both refused.
    for premature in ("2026-12-28T11:00:00Z", "2026-12-28T12:21:00.499999999Z"):
        code, _, err = run_case(
            _auth_row("row-1", "ws-early", lease, env, eol, "open", None, expiry, None, "1"),
            [
                _pack_row("ws-early", lease, "closed", "auditor", expiry, premature, "3", "2", "1", "0", _pack_bytes([]), "2026-12-28T10:20:00Z"),
                _pack_row("ws-early", lease, "closed", "auditor", expiry, premature, "3", "2", "2", "0", _pack_bytes([]), "2026-12-28T10:30:00Z"),
            ],
        )
        assert code == 2 and "before expiry plus 2h21m" in err, (premature, code, err)

    # 2. Control: exact earliest permissible release (expiry + 2h21m) passes.
    earliest = "2026-12-28T12:21:00.500000000Z"
    code, out_text, err = run_case(
        _auth_row("row-1", "ws-early", lease, env, eol, "open", None, expiry, None, "1"),
        [
            _pack_row("ws-early", lease, "closed", "auditor", expiry, earliest, "3", "2", "1", "0", _pack_bytes([]), "2026-12-28T10:20:00Z"),
            _pack_row("ws-early", lease, "closed", "auditor", expiry, earliest, "3", "2", "2", "0", _pack_bytes([]), "2026-12-28T10:30:00Z"),
        ],
    )
    assert code == 0 and err == ""
    assert json.loads(out_text)["closed_released"] == 1

    # 3. An unlisted lease cannot close before expiry + 2h21m even when the
    # queried authorization has a timely winner (store/close.go:49-54,
    # auditor/runtime.go:844-861).
    settle_a = {"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": _settle_work()}
    for premature in ("2026-12-28T11:00:00Z", "2026-12-28T12:21:00.499999999Z"):
        unlisted_early_rows = [
            _pack_row(
                "ws-early", lease, "closed", "auditor", expiry, premature,
                "2", "1", "1", "1", _pack_bytes([settle_a]), "2026-12-28T10:50:00Z",
            ),
        ]
        with pytest.raises(close_off.Refused, match="before expiry plus 2h21m"):
            close_off.read_apart_winners([("winners", _result_set(close_off.APART_WINNER_COLUMNS, unlisted_early_rows))])
        code, _, err = run_case(
            _auth_row("row-1", "ws-early", lease, env, eol, "closed", "auditor", expiry, premature, "2"),
            unlisted_early_rows,
        )
        assert code == 2 and "before expiry plus 2h21m" in err, (premature, code, err)

    auths_early_win = close_off.read_apart_auths([(
        "auths",
        _result_set(
            close_off.APART_AUTH_COLUMNS,
            [_auth_row("row-1", "ws-early", lease, env, eol, "closed", "auditor", expiry, "2026-12-28T11:00:00Z", "2")],
        ),
    )])
    settle_work_bytes = json.dumps(_settle_work(), separators=(",", ":")).encode("utf-8")
    with pytest.raises(close_off.Refused, match="before expiry plus 2h21m"):
        close_off.close_heartbeat_apart(
            ["row-1"],
            auths_early_win,
            {
                ("ws-early", lease): {
                    "state": "closed", "close_kind": "auditor", "expiry": close_off._moment(expiry),
                    "closed_at": close_off._moment("2026-12-28T11:00:00Z"), "lease_commit_version": 2,
                    "holds_listed_seq": None, "boundary_seq": 1, "gap_seq": None,
                    "pack_count": 1, "open_holds": frozenset(), "drain_auths": frozenset(),
                }
            },
            {("ws-early", lease, la): {1: ({**settle_a, "from_drain": False, "work": settle_work_bytes}, close_off._moment("2026-12-28T10:50:00Z"))}},
            {},
        )

    # 4. Controls: an unlisted lease with a winner passes once it closes at or
    # after expiry + 2h21m, and a listed lease with a winner may close at 11:00.
    code, out_text, err = run_case(
        _auth_row("row-1", "ws-early", lease, env, eol, "closed", "auditor", expiry, earliest, "2"),
        [
            _pack_row(
                "ws-early", lease, "closed", "auditor", expiry, earliest,
                "2", "1", "1", "1", _pack_bytes([settle_a]), "2026-12-28T10:50:00Z",
            ),
        ],
    )
    assert code == 0 and err == ""
    assert json.loads(out_text)["winners"] == 1

    code, out_text, err = run_case(
        _auth_row("row-1", "ws-early", lease, env, eol, "closed", "auditor", expiry, "2026-12-28T11:00:00Z", "2"),
        [
            _pack_row(
                "ws-early", lease, "closed", "auditor", expiry, "2026-12-28T11:00:00Z",
                "2", "1", "1", "1", _pack_bytes([settle_a]), "2026-12-28T10:50:00Z",
                holds_listed_seq="2",
            ),
        ],
    )
    assert code == 0 and err == ""
    assert json.loads(out_text)["winners"] == 1


def test_heartbeat_apart_refuses_backward_owner_sequences_and_owner_after_drain(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Owner terminal sequences strictly increase within each pack and across
    commit versions, and no owner winner can appear in or after a drain-winner
    pack (auditor/member.go:675-706,976-979, store/commit.go:575,586)."""
    lease = _make_b64_id(b"lease-order-0001")
    la_a = "gwa-" + lease + _make_b64_id(b"rand-order-00001")
    la_b = "gwa-" + lease + _make_b64_id(b"rand-order-00002")
    la_c = "gwa-" + lease + _make_b64_id(b"rand-order-00003")
    eol = "2026-12-28T12:00:00Z"
    expiry = "2026-12-28T10:00:00Z"
    env_a = _make_envelope(la_a, "ws-order", lease, eol, admission=_row_admission("row-a", "ws-order"))
    env_b = _make_envelope(la_b, "ws-order", lease, eol, admission=_row_admission("row-b", "ws-order"))
    comp_file = tmp_path / "comp.json"
    comp_file.write_text(_comparison_json(["row-a", "row-b"]), encoding="utf-8")
    apart_file = tmp_path / "apart.txt"
    apart_file.write_text("row-a\nrow-b\n", encoding="utf-8")
    a_file = tmp_path / "auths.json"
    w_file = tmp_path / "winners.json"

    def run_case(auth_rows: list[list[Any]], win_rows: list[list[Any]]) -> tuple[int, str, str]:
        a_file.write_text(_result_set(close_off.APART_AUTH_COLUMNS, auth_rows), encoding="utf-8")
        w_file.write_text(_result_set(close_off.APART_WINNER_COLUMNS, win_rows), encoding="utf-8")
        code = close_off.main([
            "heartbeat-apart",
            "--start", _DEFAULT_COMP_START,
            "--end", _DEFAULT_COMP_END,
            "--comparison", str(comp_file),
            "--apart", str(apart_file),
            "--auths", str(a_file),
            "--winners", str(w_file),
        ])
        cap = capsys.readouterr()
        return code, cap.out, cap.err

    settle_a_o5 = {"a": la_a, "kind": "settle", "charge": 50, "record_id": "o5", "work": _settle_work()}
    refund_b_o2 = {"a": la_b, "kind": "refund", "charge": 0, "record_id": "o2", "work": _disp_work()}
    adopted_a = {"a": la_a, "kind": "settle", "charge": 50, "record_id": "settle-0123456789abcdef0123456789abcdef", "work": _settle_work()}
    drain_b_settle = {
        "a": la_b, "kind": "settle", "charge": 25, "from_drain": True,
        "record_id": _drain_settle_id(charge=25),
        "work": _drain_settle_work(),
    }
    done_ts = close_off._moment("2026-12-28T12:05:00Z")
    settle_work_bytes = json.dumps(_settle_work(), separators=(",", ":")).encode("utf-8")
    drain_settle_work_bytes = json.dumps(_drain_settle_work(), separators=(",", ":")).encode("utf-8")
    disp_work_bytes = json.dumps(_disp_work(), separators=(",", ":")).encode("utf-8")

    # 1. Backward cross-pack owner sequences: o5 in pack 1, o2 in pack 2.
    open_auths_2 = [
        _auth_row("row-a", "ws-order", lease, env_a, eol, "open", None, expiry, None, "2"),
        _auth_row("row-b", "ws-order", lease, env_b, eol, "open", None, expiry, None, "2"),
    ]
    backward_rows = [
        _pack_row("ws-order", lease, "open", None, expiry, None, "2", "2", "1", "1", _pack_bytes([settle_a_o5]), "2026-12-28T12:05:00Z"),
        _pack_row("ws-order", lease, "open", None, expiry, None, "2", "2", "2", "1", _pack_bytes([refund_b_o2]), "2026-12-28T12:05:00Z"),
    ]
    with pytest.raises(close_off.Refused, match="strictly increase with commit_version"):
        close_off.read_apart_winners([("winners", _result_set(close_off.APART_WINNER_COLUMNS, backward_rows))])
    code, _, err = run_case(open_auths_2, backward_rows)
    assert code == 2 and "strictly increase with commit_version" in err

    auths_direct = close_off.read_apart_auths([("auths", _result_set(close_off.APART_AUTH_COLUMNS, open_auths_2))])
    snaps_open_2 = {
        ("ws-order", lease): {
            "state": "open", "close_kind": None, "expiry": close_off._moment(expiry),
            "closed_at": None, "lease_commit_version": 2, "holds_listed_seq": None, "pack_count": 2,
        }
    }
    with pytest.raises(close_off.Refused, match="strictly increase with commit_version"):
        close_off.close_heartbeat_apart(
            ["row-a", "row-b"],
            auths_direct,
            snaps_open_2,
            {
                ("ws-order", lease, la_a): {1: ({**settle_a_o5, "from_drain": False, "work": settle_work_bytes}, done_ts)},
                ("ws-order", lease, la_b): {2: ({**refund_b_o2, "from_drain": False, "work": disp_work_bytes}, done_ts)},
            },
            {},
        )

    # 2. Backward intra-pack owner sequences: [o5, o2] in pack 1.
    open_auths_1 = [
        _auth_row("row-a", "ws-order", lease, env_a, eol, "open", None, expiry, None, "1"),
        _auth_row("row-b", "ws-order", lease, env_b, eol, "open", None, expiry, None, "1"),
    ]
    intrapack_rows = [
        _pack_row("ws-order", lease, "open", None, expiry, None, "1", "1", "1", "2", _pack_bytes([settle_a_o5, refund_b_o2]), "2026-12-28T12:05:00Z"),
    ]
    with pytest.raises(close_off.Refused, match="strictly increase within a pack"):
        close_off.read_apart_winners([("winners", _result_set(close_off.APART_WINNER_COLUMNS, intrapack_rows))])
    code, _, err = run_case(open_auths_1, intrapack_rows)
    assert code == 2 and "strictly increase within a pack" in err

    # 3. Owner winner in the same pack as a drain winner (pack 2).
    draining_auths_2 = [
        _auth_row("row-a", "ws-order", lease, env_a, eol, "draining", None, expiry, None, "2"),
        _auth_row("row-b", "ws-order", lease, env_b, eol, "draining", None, expiry, None, "2"),
    ]
    same_pack_rows = [
        _pack_row("ws-order", lease, "draining", None, expiry, None, "2", "2", "1", "0", _pack_bytes([]), "2026-12-28T11:59:00Z"),
        _pack_row("ws-order", lease, "draining", None, expiry, None, "2", "2", "2", "2", _pack_bytes([settle_a_o5, drain_b_settle]), "2026-12-28T12:05:00Z"),
    ]
    with pytest.raises(close_off.Refused, match="in or after a drain-winner pack"):
        close_off.read_apart_winners([("winners", _result_set(close_off.APART_WINNER_COLUMNS, same_pack_rows))])
    code, _, err = run_case(draining_auths_2, same_pack_rows)
    assert code == 2 and "in or after a drain-winner pack" in err

    # 4. Owner winner (both o<seq> and adopted drain row) in pack 3 after a
    # drain winner in pack 2.
    draining_auths_3 = [
        _auth_row("row-a", "ws-order", lease, env_a, eol, "draining", None, expiry, None, "3"),
        _auth_row("row-b", "ws-order", lease, env_b, eol, "draining", None, expiry, None, "3"),
    ]
    for late_owner in (settle_a_o5, adopted_a):
        after_drain_rows = [
            _pack_row("ws-order", lease, "draining", None, expiry, None, "3", "3", "1", "0", _pack_bytes([]), "2026-12-28T11:59:00Z"),
            _pack_row("ws-order", lease, "draining", None, expiry, None, "3", "3", "2", "1", _pack_bytes([drain_b_settle]), "2026-12-28T12:05:00Z"),
            _pack_row("ws-order", lease, "draining", None, expiry, None, "3", "3", "3", "1", _pack_bytes([late_owner]), "2026-12-28T12:05:00Z"),
        ]
        code, _, err = run_case(draining_auths_3, after_drain_rows)
        assert code == 2 and "in or after a drain-winner pack" in err

    # Direct close_heartbeat_apart call also refuses owner winner after drain.
    auths_dr3 = close_off.read_apart_auths([("auths", _result_set(close_off.APART_AUTH_COLUMNS, draining_auths_3))])
    snaps_dr3 = {
        ("ws-order", lease): {
            "state": "draining", "close_kind": None, "expiry": close_off._moment(expiry),
            "closed_at": None, "lease_commit_version": 3, "holds_listed_seq": None, "pack_count": 3,
        }
    }
    with pytest.raises(close_off.Refused, match="in or after a drain-winner pack"):
        close_off.close_heartbeat_apart(
            ["row-a", "row-b"],
            auths_dr3,
            snaps_dr3,
            {
                ("ws-order", lease, la_b): {2: ({**drain_b_settle, "work": drain_settle_work_bytes}, done_ts)},
                ("ws-order", lease, la_a): {3: ({**settle_a_o5, "from_drain": False, "work": settle_work_bytes}, done_ts)},
            },
            {},
        )

    # 5. Control: ascending owner winners in packs 1 and 2 followed by a drain
    # winner in pack 3 pass.
    unrelated_c_o1 = {"a": la_c, "kind": "refund", "charge": 0, "record_id": "o1", "work": _disp_work()}
    code, out_text, err = run_case(
        draining_auths_3,
        [
            _pack_row("ws-order", lease, "draining", None, expiry, None, "3", "3", "1", "1", _pack_bytes([unrelated_c_o1]), "2026-12-28T11:59:00Z", drain_auth_count="1"),
            _pack_row("ws-order", lease, "draining", None, expiry, None, "3", "3", "2", "1", _pack_bytes([settle_a_o5]), "2026-12-28T12:05:00Z", drain_auth_count="1"),
            _pack_row("ws-order", lease, "draining", None, expiry, None, "3", "3", "3", "1", _pack_bytes([drain_b_settle]), "2026-12-28T12:05:00Z", drain_auth_count="1"),
            _drain_auth_row("ws-order", lease, la_b),
        ],
    )
    assert code == 0 and err == ""
    assert json.loads(out_text)["winners"] == 2


def test_heartbeat_apart_refuses_drain_release_and_non_owner_release_id(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """tr_lease_drain permits only settle, refund, and reap (fastpath.sql:485,
    auditor/member.go:443-463), and owner release never adopts a drain row
    (record/record.go:365, auditor/member.go:426-430)."""
    lease = _make_b64_id(b"lease-relk-00001")
    la = "gwa-" + lease + _make_b64_id(b"rand-relk-000001")
    eol = "2026-12-28T12:00:00Z"
    expiry = "2026-12-28T10:00:00Z"
    env = _make_envelope(la, "ws-relk", lease, eol, admission=_row_admission("row-1", "ws-relk"))
    comp_file = tmp_path / "comp.json"
    comp_file.write_text(_comparison_json(["row-1"]), encoding="utf-8")
    apart_file = tmp_path / "apart.txt"
    apart_file.write_text("row-1\n", encoding="utf-8")
    a_file = tmp_path / "auths.json"
    w_file = tmp_path / "winners.json"

    def run_case(auth_row: list[Any], win_rows: list[list[Any]]) -> tuple[int, str, str]:
        a_file.write_text(_result_set(close_off.APART_AUTH_COLUMNS, [auth_row]), encoding="utf-8")
        w_file.write_text(_result_set(close_off.APART_WINNER_COLUMNS, win_rows), encoding="utf-8")
        code = close_off.main([
            "heartbeat-apart",
            "--start", _DEFAULT_COMP_START,
            "--end", _DEFAULT_COMP_END,
            "--comparison", str(comp_file),
            "--apart", str(apart_file),
            "--auths", str(a_file),
            "--winners", str(w_file),
        ])
        cap = capsys.readouterr()
        return code, cap.out, cap.err

    # 1. Zero-charge release with from_drain=true in pack 2 of a draining lease
    # is refused in read_apart_winners, CLI, and direct close_heartbeat_apart.
    drain_release = {
        "a": la, "kind": "release", "charge": 0, "from_drain": True,
        "record_id": "release-0123456789abcdef0123456789abcdef",
        "work": _disp_work(),
    }
    drain_release_rows = [
        _pack_row("ws-relk", lease, "draining", None, expiry, None, "2", "2", "1", "0", _pack_bytes([]), "2026-12-28T11:59:00Z"),
        _pack_row("ws-relk", lease, "draining", None, expiry, None, "2", "2", "2", "1", _pack_bytes([drain_release]), "2026-12-28T12:05:00Z"),
    ]
    with pytest.raises(close_off.Refused, match="from_drain winner cannot have kind 'release'"):
        close_off.read_apart_winners([("winners", _result_set(close_off.APART_WINNER_COLUMNS, drain_release_rows))])
    code, _, err = run_case(
        _auth_row("row-1", "ws-relk", lease, env, eol, "draining", None, expiry, None, "2"),
        drain_release_rows,
    )
    assert code == 2 and "from_drain winner cannot have kind 'release'" in err

    done_ts = close_off._moment("2026-12-28T12:05:00Z")
    disp_work_bytes = json.dumps(_disp_work(), separators=(",", ":")).encode("utf-8")
    auths_dr2 = close_off.read_apart_auths([(
        "auths",
        _result_set(
            close_off.APART_AUTH_COLUMNS,
            [_auth_row("row-1", "ws-relk", lease, env, eol, "draining", None, expiry, None, "2")],
        ),
    )])
    snaps_dr2 = {
        ("ws-relk", lease): {
            "state": "draining", "close_kind": None, "expiry": close_off._moment(expiry),
            "closed_at": None, "lease_commit_version": 2, "holds_listed_seq": None, "pack_count": 2,
        }
    }
    with pytest.raises(close_off.Refused, match="from_drain winner cannot have kind 'release'"):
        close_off.close_heartbeat_apart(
            ["row-1"],
            auths_dr2,
            snaps_dr2,
            {("ws-relk", lease, la): {2: ({**drain_release, "work": disp_work_bytes}, done_ts)}},
            {},
        )

    # 2. Owner release with a non-o<seq> record_id is refused.
    for bad_rid in ("bogus", "o0", "o01", "refund-0123456789abcdef0123456789abcdef"):
        bad_rel = {"a": la, "kind": "release", "charge": 0, "record_id": bad_rid, "work": _disp_work()}
        code, _, err = run_case(
            _auth_row("row-1", "ws-relk", lease, env, eol, "open", None, expiry, None, "1"),
            [_pack_row("ws-relk", lease, "open", None, expiry, None, "1", "1", "1", "1", _pack_bytes([bad_rel]), "2026-12-28T12:05:00Z")],
        )
        assert code == 2 and "canonical o<seq> owner record_id" in err, (bad_rid, code, err)

    # 3. Control: owner release with o1 (on a lease alive past eol + Grace + Skew)
    # and drain refund in pack 2 both pass.
    expiry_rel = "2026-12-28T12:05:00Z"
    code, out_text, err = run_case(
        _auth_row("row-1", "ws-relk", lease, env, eol, "open", None, expiry_rel, None, "1"),
        [_pack_row("ws-relk", lease, "open", None, expiry_rel, None, "1", "1", "1", "1", _pack_bytes([{"a": la, "kind": "release", "charge": 0, "record_id": "o1", "work": _disp_work()}]), "2026-12-28T12:05:00Z")],
    )
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 1

    drain_refund = {
        "a": la, "kind": "refund", "charge": 0, "from_drain": True,
        "record_id": _drain_refund_id(),
        "work": _drain_refund_work(),
    }
    code, out_text, err = run_case(
        _auth_row("row-1", "ws-relk", lease, env, eol, "draining", None, expiry, None, "2"),
        [
            _pack_row("ws-relk", lease, "draining", None, expiry, None, "2", "2", "1", "0", _pack_bytes([]), "2026-12-28T11:59:00Z", drain_auth_count="1"),
            _pack_row("ws-relk", lease, "draining", None, expiry, None, "2", "2", "2", "1", _pack_bytes([drain_refund]), "2026-12-28T12:05:00Z", drain_auth_count="1"),
            _drain_auth_row("ws-relk", lease, la),
        ],
    )
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 1


def test_heartbeat_apart_refuses_impossible_lease_and_winner_timings(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Enforce Go timing invariants with conservative grace and skew
    (service/service.go:207-208,528-532, store/lease.go:308,393-394,
    auditor/member.go:907-910, store/close.go:50,128,255, store/reap.go:137-139,
    owner/owner.go:605-607, owner/requests.go:161,177)."""
    lease = _make_b64_id(b"lease-time-00001")
    la = "gwa-" + lease + _make_b64_id(b"rand-time-000001")
    eol = "2026-12-28T12:00:00Z"
    expiry = "2026-12-28T10:00:00Z"
    env = _make_envelope(la, "ws-time", lease, eol, admission=_row_admission("row-1", "ws-time"))
    comp_file = tmp_path / "comp.json"
    comp_file.write_text(_comparison_json(["row-1"]), encoding="utf-8")
    apart_file = tmp_path / "apart.txt"
    apart_file.write_text("row-1\n", encoding="utf-8")
    a_file = tmp_path / "auths.json"
    w_file = tmp_path / "winners.json"

    def run_case(auth_row: list[Any], win_rows: list[list[Any]]) -> tuple[int, str, str]:
        a_file.write_text(_result_set(close_off.APART_AUTH_COLUMNS, [auth_row]), encoding="utf-8")
        w_file.write_text(_result_set(close_off.APART_WINNER_COLUMNS, win_rows), encoding="utf-8")
        code = close_off.main([
            "heartbeat-apart",
            "--start", _DEFAULT_COMP_START,
            "--end", _DEFAULT_COMP_END,
            "--comparison", str(comp_file),
            "--apart", str(apart_file),
            "--auths", str(a_file),
            "--winners", str(w_file),
        ])
        cap = capsys.readouterr()
        return code, cap.out, cap.err

    settle_o1 = {"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": _settle_work()}
    drain_settle = {
        "a": la, "kind": "settle", "charge": 10, "from_drain": True,
        "record_id": _drain_settle_id(charge=10),
        "work": _drain_settle_work(),
    }
    settle_work_bytes = json.dumps(_settle_work(), separators=(",", ":")).encode("utf-8")
    drain_settle_work_bytes = json.dumps(_drain_settle_work(), separators=(",", ":")).encode("utf-8")

    # 1. Auditor-closed lease closing before expiry + fence (7s) is refused
    # in auths, winners, CLI, and direct close_heartbeat_apart calls, while
    # closing at exact expiry + fence (10:00:07Z) on a listed lease passes.
    for bad_closed in (expiry, "2026-12-28T09:59:59.999999999Z", "2026-12-28T10:00:06.999999999Z"):
        bad_auth_row = _auth_row("row-1", "ws-time", lease, env, eol, "closed", "auditor", expiry, bad_closed, "2")
        bad_pack_row = _pack_row("ws-time", lease, "closed", "auditor", expiry, bad_closed, "2", "1", "1", "1", _pack_bytes([settle_o1]), "2026-12-28T10:00:07Z", holds_listed_seq="2")
        with pytest.raises(close_off.Refused, match="before expiry plus fence"):
            close_off.read_apart_auths([("auths", _result_set(close_off.APART_AUTH_COLUMNS, [bad_auth_row]))])
        with pytest.raises(close_off.Refused, match="before expiry plus fence"):
            close_off.read_apart_winners([("winners", _result_set(close_off.APART_WINNER_COLUMNS, [bad_pack_row]))])
        code, _, err = run_case(bad_auth_row, [bad_pack_row])
        assert code == 2 and "before expiry plus fence" in err, (bad_closed, code, err)

    code, out_text, err = run_case(
        _auth_row("row-1", "ws-time", lease, env, eol, "closed", "auditor", expiry, "2026-12-28T10:00:07Z", "2"),
        [_pack_row("ws-time", lease, "closed", "auditor", expiry, "2026-12-28T10:00:07Z", "2", "1", "1", "1", _pack_bytes([settle_o1]), "2026-12-28T10:00:07Z", holds_listed_seq="2")],
    )
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 1

    auths_open = close_off.read_apart_auths([(
        "auths",
        _result_set(
            close_off.APART_AUTH_COLUMNS,
            [_auth_row("row-1", "ws-time", lease, env, eol, "open", None, expiry, None, "0")],
        ),
    )])
    with pytest.raises(close_off.Refused, match="before expiry plus fence"):
        close_off.close_heartbeat_apart(
            ["row-1"],
            auths_open,
            {
                ("ws-time", lease): {
                    "state": "closed", "close_kind": "auditor", "expiry": close_off._moment(expiry),
                    "closed_at": close_off._moment("2026-12-28T10:00:06.999999999Z"), "lease_commit_version": 2,
                    "holds_listed_seq": 2, "boundary_seq": 2, "gap_seq": None,
                    "pack_count": 1, "open_holds": frozenset(), "drain_auths": frozenset(),
                }
            },
            {("ws-time", lease, la): {1: ({**settle_o1, "from_drain": False, "work": settle_work_bytes}, close_off._moment("2026-12-28T10:00:07Z"))}},
            {},
        )

    # 2. from_drain winner with work_done_at before expiry + fence is refused
    # in read_apart_winners, CLI, and direct close_heartbeat_apart calls, while
    # expiry + fence (10:00:07Z) passes.
    for bad_done in (expiry, "2026-12-28T09:55:00Z", "2026-12-28T10:00:06.999999999Z"):
        bad_drain_rows = [
            _pack_row("ws-time", lease, "draining", None, expiry, None, "2", "2", "1", "0", _pack_bytes([]), "2026-12-28T10:00:07Z", drain_auth_count="1"),
            _pack_row("ws-time", lease, "draining", None, expiry, None, "2", "2", "2", "1", _pack_bytes([drain_settle]), bad_done, drain_auth_count="1"),
            _drain_auth_row("ws-time", lease, la),
        ]
        with pytest.raises(close_off.Refused, match="work_done_at cannot be before lease expiry plus fence"):
            close_off.read_apart_winners([("winners", _result_set(close_off.APART_WINNER_COLUMNS, bad_drain_rows))])
        code, _, err = run_case(
            _auth_row("row-1", "ws-time", lease, env, eol, "draining", None, expiry, None, "2"),
            bad_drain_rows,
        )
        assert code == 2 and "work_done_at cannot be before lease expiry plus fence" in err, (bad_done, code, err)

    code, out_text, err = run_case(
        _auth_row("row-1", "ws-time", lease, env, eol, "draining", None, expiry, None, "2"),
        [
            _pack_row("ws-time", lease, "draining", None, expiry, None, "2", "2", "1", "0", _pack_bytes([]), "2026-12-28T10:00:07Z", drain_auth_count="1"),
            _pack_row("ws-time", lease, "draining", None, expiry, None, "2", "2", "2", "1", _pack_bytes([drain_settle]), "2026-12-28T10:00:07Z", drain_auth_count="1"),
            _drain_auth_row("ws-time", lease, la),
        ],
    )
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 1

    auths_dr2 = close_off.read_apart_auths([(
        "auths",
        _result_set(
            close_off.APART_AUTH_COLUMNS,
            [_auth_row("row-1", "ws-time", lease, env, eol, "draining", None, expiry, None, "2")],
        ),
    )])
    snaps_dr2: dict[tuple[str, str], dict[str, Any]] = {
        ("ws-time", lease): {
            "state": "draining", "close_kind": None, "expiry": close_off._moment(expiry),
            "closed_at": None, "lease_commit_version": 2, "holds_listed_seq": None,
            "boundary_seq": 0, "gap_seq": None, "pack_count": 2,
            "open_holds": frozenset(), "drain_auths": frozenset({la}),
        }
    }
    with pytest.raises(close_off.Refused, match="work_done_at cannot be before lease expiry plus fence"):
        close_off.close_heartbeat_apart(
            ["row-1"],
            auths_dr2,
            snaps_dr2,
            {("ws-time", lease, la): {2: ({**drain_settle, "work": drain_settle_work_bytes}, close_off._moment("2026-12-28T10:00:06.999999999Z"))}},
            {},
        )

    # 3. Drain zero reap with work_done_at before end_of_life + Grace - Skew
    # (12:00:58Z, including 1ns after eol) is refused, while 12:00:58Z and a
    # drain snapshot reap before end_of_life both pass.
    zero_w, zero_money = _drain_reap_winner(la, charge=0, estimate=1000)
    zero_row = _drain_reap_row("ws-time", lease, la, money=zero_money)
    for bad_zero_done in (
        eol,
        "2026-12-28T11:00:00Z",
        "2026-12-28T12:00:00.000000001Z",
        "2026-12-28T12:00:57.999999999Z",
    ):
        code, _, err = run_case(
            _auth_row("row-1", "ws-time", lease, env, eol, "draining", None, expiry, None, "2"),
            [
                _pack_row("ws-time", lease, "draining", None, expiry, None, "2", "2", "1", "0", _pack_bytes([]), "2026-12-28T10:30:00Z", holds_listed_seq="5", drain_auth_count="1"),
                _pack_row("ws-time", lease, "draining", None, expiry, None, "2", "2", "2", "1", _pack_bytes([zero_w]), bad_zero_done, holds_listed_seq="5", drain_auth_count="1"),
                zero_row,
                _drain_auth_row("ws-time", lease, la),
            ],
        )
        assert code == 2 and "before hold end_of_life plus Grace minus Skew" in err, (bad_zero_done, code, err)

    code, out_text, err = run_case(
        _auth_row("row-1", "ws-time", lease, env, eol, "draining", None, expiry, None, "2"),
        [
            _pack_row("ws-time", lease, "draining", None, expiry, None, "2", "2", "1", "0", _pack_bytes([]), "2026-12-28T10:30:00Z", holds_listed_seq="5", drain_auth_count="1"),
            _pack_row("ws-time", lease, "draining", None, expiry, None, "2", "2", "2", "1", _pack_bytes([zero_w]), "2026-12-28T12:00:58.000000000Z", holds_listed_seq="5", drain_auth_count="1"),
            zero_row,
            _drain_auth_row("ws-time", lease, la),
        ],
    )
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 1

    # Snapshot reaps (both drain and owner) enforce the deployed stream reap
    # floor: for noon end_of_life (09:40 admission), completion before 11:40 is
    # refused while exact 11:40 passes (service.go:238-245, owner.go:163-178,
    # auditor/member.go:722-725, store/reap.go:137-139).
    snap_w, snap_money = _drain_reap_winner(
        la, charge=100, estimate=1000, snap=4, counts=_SAMPLE_COUNTS, endpoint="openai/stream",
    )
    snap_row = _drain_reap_row(
        "ws-time", lease, la, charge="100", estimate="1000", door_raise="0", money=snap_money, snapshot_owner_seq="4",
    )
    for bad_snap_done in ("2026-12-28T11:30:00Z", "2026-12-28T11:39:59.999999999Z"):
        code, _, err = run_case(
            _auth_row("row-1", "ws-time", lease, env, eol, "draining", None, expiry, None, "2"),
            [
                _pack_row("ws-time", lease, "draining", None, expiry, None, "2", "2", "1", "0", _pack_bytes([]), "2026-12-28T10:30:00Z", drain_auth_count="1"),
                _pack_row("ws-time", lease, "draining", None, expiry, None, "2", "2", "2", "1", _pack_bytes([snap_w]), bad_snap_done, drain_auth_count="1"),
                snap_row,
                _drain_auth_row("ws-time", lease, la),
            ],
        )
        assert code == 2 and "before hold admission plus 2h" in err, (bad_snap_done, code, err)

    code, out_text, err = run_case(
        _auth_row("row-1", "ws-time", lease, env, eol, "draining", None, expiry, None, "2"),
        [
            _pack_row("ws-time", lease, "draining", None, expiry, None, "2", "2", "1", "0", _pack_bytes([]), "2026-12-28T10:30:00Z", drain_auth_count="1"),
            _pack_row("ws-time", lease, "draining", None, expiry, None, "2", "2", "2", "1", _pack_bytes([snap_w]), "2026-12-28T11:40:00.000000000Z", drain_auth_count="1"),
            snap_row,
            _drain_auth_row("ws-time", lease, la),
        ],
    )
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 1

    owner_snap_w = _owner_reap_winner(
        la, charge=100, estimate=1000, record_id="o5", snap=4, counts=_SAMPLE_COUNTS, endpoint="anthropic/test",
    )
    expiry_reap = "2026-12-28T11:45:00Z"
    for bad_snap_done in ("2026-12-28T11:30:00Z", "2026-12-28T11:39:59.999999999Z"):
        code, _, err = run_case(
            _auth_row("row-1", "ws-time", lease, env, eol, "open", None, expiry_reap, None, "1"),
            [_pack_row("ws-time", lease, "open", None, expiry_reap, None, "1", "1", "1", "1", _pack_bytes([owner_snap_w]), bad_snap_done)],
        )
        assert code == 2 and "before hold admission plus 2h" in err, (bad_snap_done, code, err)

    code, out_text, err = run_case(
        _auth_row("row-1", "ws-time", lease, env, eol, "open", None, expiry_reap, None, "1"),
        [_pack_row("ws-time", lease, "open", None, expiry_reap, None, "1", "1", "1", "1", _pack_bytes([owner_snap_w]), "2026-12-28T11:40:00.000000000Z")],
    )
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 1

    # Control: a non-reap settle is not bounded by the 2h stream reap floor.
    code, out_text, err = run_case(
        _auth_row("row-1", "ws-time", lease, env, eol, "open", None, expiry, None, "1"),
        [_pack_row("ws-time", lease, "open", None, expiry, None, "1", "1", "1", "1", _pack_bytes([settle_o1]), "2026-12-28T11:30:00Z")],
    )
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 1

    # 4. Envelope end_of_life at or past lease expiry + MaxLife - Skew
    # (12:19:58Z, including 1ns before expiry + MaxLife) is refused, while 1ns
    # before expiry + MaxLife - Skew passes.
    for bad_eol_env, bad_eol_row in (
        ("2026-12-28T12:19:58Z", "2026-12-28T12:19:58Z"),
        ("2026-12-28T12:19:59.999999999Z", "2026-12-28T12:19:59.999999Z"),
        ("2026-12-28T12:20:00Z", "2026-12-28T12:20:00Z"),
        ("2026-12-28T13:00:00Z", "2026-12-28T13:00:00Z"),
    ):
        bad_env = _make_envelope(la, "ws-time", lease, bad_eol_env, admission=_row_admission("row-1", "ws-time"))
        code, _, err = run_case(
            _auth_row("row-1", "ws-time", lease, bad_env, bad_eol_row, "open", None, expiry, None, "1"),
            [_pack_row("ws-time", lease, "open", None, expiry, None, "1", "1", "1", "1", _pack_bytes([settle_o1]), "2026-12-28T12:25:00Z")],
        )
        assert code == 2 and "not before lease expiry plus MaxLife minus Skew" in err, (bad_eol_env, code, err)

    ok_eol_env = "2026-12-28T12:19:57.999999999Z"
    ok_eol_row = "2026-12-28T12:19:57.999999Z"
    ok_env = _make_envelope(la, "ws-time", lease, ok_eol_env, admission=_row_admission("row-1", "ws-time"))
    code, out_text, err = run_case(
        _auth_row("row-1", "ws-time", lease, ok_env, ok_eol_row, "open", None, expiry, None, "1"),
        [_pack_row("ws-time", lease, "open", None, expiry, None, "1", "1", "1", "1", _pack_bytes([settle_o1]), "2026-12-28T12:25:00Z")],
    )
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 1

    # 5. Winner work_done_at predating admission (env_eol - MaxLife = 09:40:00Z)
    # beyond Skew (2s) is refused, while 09:39:58Z passes.
    for too_early_done in ("2026-12-28T09:00:00Z", "2026-12-28T09:39:57.999999999Z"):
        code, _, err = run_case(
            _auth_row("row-1", "ws-time", lease, env, eol, "open", None, expiry, None, "1"),
            [_pack_row("ws-time", lease, "open", None, expiry, None, "1", "1", "1", "1", _pack_bytes([settle_o1]), too_early_done)],
        )
        assert code == 2 and "predates hold admission beyond clock tolerance" in err, (too_early_done, code, err)

    code, out_text, err = run_case(
        _auth_row("row-1", "ws-time", lease, env, eol, "open", None, expiry, None, "1"),
        [_pack_row("ws-time", lease, "open", None, expiry, None, "1", "1", "1", "1", _pack_bytes([settle_o1]), "2026-12-28T09:39:58.000000000Z")],
    )
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 1


def test_heartbeat_apart_refuses_conflicting_auth_lease_snapshots(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Multiple authorization batches reading one lease cannot disagree with
    monotonic lease state, commit_version, and expiry transitions
    (lease.go:240-244,307-311,362-365, commit.go:805)."""
    lease = _make_b64_id(b"lease-xsnp-00001")
    la_a = "gwa-" + lease + _make_b64_id(b"rand-xsnp-000001")
    la_b = "gwa-" + lease + _make_b64_id(b"rand-xsnp-000002")
    eol = "2026-12-28T12:00:00Z"
    exp_1000 = "2026-12-28T10:00:00Z"
    exp_1005 = "2026-12-28T10:05:00Z"
    env_a = _make_envelope(la_a, "ws-xsnp", lease, eol, admission=_row_admission("row-a", "ws-xsnp"))
    env_b = _make_envelope(la_b, "ws-xsnp", lease, eol, admission=_row_admission("row-b", "ws-xsnp"))
    comp_file = tmp_path / "comp.json"
    comp_file.write_text(_comparison_json(["row-a", "row-b"]), encoding="utf-8")
    apart_file = tmp_path / "apart.txt"
    apart_file.write_text("row-a\nrow-b\n", encoding="utf-8")
    a_file = tmp_path / "auths.json"
    w_file = tmp_path / "winners.json"

    def run_case(auth_rows: list[list[Any]], win_rows: list[list[Any]]) -> tuple[int, str, str]:
        a_file.write_text(_result_set(close_off.APART_AUTH_COLUMNS, auth_rows), encoding="utf-8")
        w_file.write_text(_result_set(close_off.APART_WINNER_COLUMNS, win_rows), encoding="utf-8")
        code = close_off.main([
            "heartbeat-apart",
            "--start", _DEFAULT_COMP_START,
            "--end", _DEFAULT_COMP_END,
            "--comparison", str(comp_file),
            "--apart", str(apart_file),
            "--auths", str(a_file),
            "--winners", str(w_file),
        ])
        cap = capsys.readouterr()
        return code, cap.out, cap.err

    w_a = {"a": la_a, "kind": "settle", "charge": 10, "record_id": "o1", "work": _settle_work()}
    w_b = {"a": la_b, "kind": "refund", "charge": 0, "record_id": "o2", "work": _disp_work()}

    # 1. A shows open v=2 while B shows draining v=1, with winners draining v=2.
    code, _, err = run_case(
        [
            _auth_row("row-a", "ws-xsnp", lease, env_a, eol, "open", None, exp_1000, None, "2"),
            _auth_row("row-b", "ws-xsnp", lease, env_b, eol, "draining", None, exp_1000, None, "1"),
        ],
        [
            _pack_row("ws-xsnp", lease, "draining", None, exp_1000, None, "2", "2", "1", "1", _pack_bytes([w_a]), "2026-12-28T12:05:00Z"),
            _pack_row("ws-xsnp", lease, "draining", None, exp_1000, None, "2", "2", "2", "1", _pack_bytes([w_b]), "2026-12-28T12:05:00Z"),
        ],
    )
    assert code == 2 and "higher lease_commit_version than a non-open snapshot" in err

    # 2. A shows open v=1 expiry=10:05 while B shows open v=2 expiry=10:00,
    # with winners open v=2 expiry=10:05.
    code, _, err = run_case(
        [
            _auth_row("row-a", "ws-xsnp", lease, env_a, eol, "open", None, exp_1005, None, "1"),
            _auth_row("row-b", "ws-xsnp", lease, env_b, eol, "open", None, exp_1000, None, "2"),
        ],
        [
            _pack_row("ws-xsnp", lease, "open", None, exp_1005, None, "2", "2", "1", "1", _pack_bytes([w_a]), "2026-12-28T12:05:00Z"),
            _pack_row("ws-xsnp", lease, "open", None, exp_1005, None, "2", "2", "2", "1", _pack_bytes([w_b]), "2026-12-28T12:05:00Z"),
        ],
    )
    assert code == 2 and "expiry moving backward" in err

    # 3. Control: A open v=1 expiry=10:00 and B open v=2 expiry=10:05 with
    # winners draining v=2 expiry=10:05 passes.
    code, out_text, err = run_case(
        [
            _auth_row("row-a", "ws-xsnp", lease, env_a, eol, "open", None, exp_1000, None, "1"),
            _auth_row("row-b", "ws-xsnp", lease, env_b, eol, "open", None, exp_1005, None, "2"),
        ],
        [
            _pack_row("ws-xsnp", lease, "draining", None, exp_1005, None, "2", "2", "1", "1", _pack_bytes([w_a]), "2026-12-28T12:05:00Z"),
            _pack_row("ws-xsnp", lease, "draining", None, exp_1005, None, "2", "2", "2", "1", _pack_bytes([w_b]), "2026-12-28T12:05:00Z"),
        ],
    )
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 2


def test_heartbeat_apart_refuses_listed_lease_winnerless_release_and_missing_column(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """A listed lease enumerated every open hold under lock and closure
    requires none remaining (owner/handoff.go:141-166, auditor/member.go:838-883,
    store/close.go:73-77, store/reap.go:147-149), so winnerless release credit
    requires holds_listed_seq to be null, zero drain reaps require non-null
    holds_listed_seq, and exports missing holds_listed_seq are refused."""
    lease = _make_b64_id(b"lease-listd-0001")
    la_a = "gwa-" + lease + _make_b64_id(b"rand-listd-00001")
    la_b = "gwa-" + lease + _make_b64_id(b"rand-listd-00002")
    eol = "2026-12-28T12:00:00Z"
    expiry = "2026-12-28T10:00:00Z"
    closed_at = "2026-12-28T12:25:00Z"
    env_a = _make_envelope(la_a, "ws-listd", lease, eol, admission=_row_admission("row-a", "ws-listd"))
    env_b = _make_envelope(la_b, "ws-listd", lease, eol, admission=_row_admission("row-b", "ws-listd"))
    comp_file = tmp_path / "comp.json"
    comp_file.write_text(_comparison_json(["row-a", "row-b"]), encoding="utf-8")
    apart_file = tmp_path / "apart.txt"
    apart_file.write_text("row-a\nrow-b\n", encoding="utf-8")
    a_file = tmp_path / "auths.json"
    w_file = tmp_path / "winners.json"

    def run_case(auth_rows: list[list[Any]], win_rows: list[list[Any]]) -> tuple[int, str, str]:
        a_file.write_text(_result_set(close_off.APART_AUTH_COLUMNS, auth_rows), encoding="utf-8")
        w_file.write_text(_result_set(close_off.APART_WINNER_COLUMNS, win_rows), encoding="utf-8")
        code = close_off.main([
            "heartbeat-apart",
            "--start", _DEFAULT_COMP_START,
            "--end", _DEFAULT_COMP_END,
            "--comparison", str(comp_file),
            "--apart", str(apart_file),
            "--auths", str(a_file),
            "--winners", str(w_file),
        ])
        cap = capsys.readouterr()
        return code, cap.out, cap.err

    auth_pair = [
        _auth_row("row-a", "ws-listd", lease, env_a, eol, "closed", "auditor", expiry, closed_at, "3"),
        _auth_row("row-b", "ws-listd", lease, env_b, eol, "closed", "auditor", expiry, closed_at, "3"),
    ]
    zero_b, zero_b_money = _drain_reap_winner(la_b, charge=0, estimate=1000)
    zero_b_row = _drain_reap_row("ws-listd", lease, la_b, money=zero_b_money)

    # 1. Listed lease with B's zero drain reap in pack 2 and no winner for A
    # is refused instead of crediting A as closed_released.
    listed_rows = [
        _pack_row("ws-listd", lease, "closed", "auditor", expiry, closed_at, "3", "2", "1", "0", _pack_bytes([]), "2026-12-28T10:30:00Z", holds_listed_seq="5", drain_auth_count="1"),
        _pack_row("ws-listd", lease, "closed", "auditor", expiry, closed_at, "3", "2", "2", "1", _pack_bytes([zero_b]), "2026-12-28T12:05:00Z", holds_listed_seq="5", drain_auth_count="1"),
        zero_b_row,
        _drain_auth_row("ws-listd", lease, la_b),
    ]
    code, _, err = run_case(auth_pair, listed_rows)
    assert code == 2 and "listed lease cannot earn winnerless release credit" in err

    # 2. Forging holds_listed_seq=NULL alongside B's zero drain reap is refused
    # in both read_apart_winners and direct close_heartbeat_apart calls.
    forged_null_rows = [
        _pack_row("ws-listd", lease, "closed", "auditor", expiry, closed_at, "3", "2", "1", "0", _pack_bytes([]), "2026-12-28T10:30:00Z", holds_listed_seq=None, drain_auth_count="1"),
        _pack_row("ws-listd", lease, "closed", "auditor", expiry, closed_at, "3", "2", "2", "1", _pack_bytes([zero_b]), "2026-12-28T12:05:00Z", holds_listed_seq=None, drain_auth_count="1"),
        zero_b_row,
        _drain_auth_row("ws-listd", lease, la_b),
    ]
    with pytest.raises(close_off.Refused, match="zero drain reap requires a listed lease"):
        close_off.read_apart_winners([("winners", _result_set(close_off.APART_WINNER_COLUMNS, forged_null_rows))])
    code, _, err = run_case(auth_pair, forged_null_rows)
    assert code == 2 and "zero drain reap requires a listed lease" in err

    # 3. Winners export lacking the holds_listed_seq column is refused.
    old_columns = tuple(c for c in close_off.APART_WINNER_COLUMNS if c[0] != "holds_listed_seq")
    old_row = [*listed_rows[0][:8], *listed_rows[0][9:]]
    with pytest.raises(close_off.Refused, match="not an answer of the heartbeat-apart winners read"):
        close_off.read_apart_winners([("winners", _result_set(old_columns, [old_row]))])

    # 4. Direct close_heartbeat_apart call missing holds_listed_seq on a lease
    # snapshot is refused.
    auths_direct = close_off.read_apart_auths([("auths", _result_set(close_off.APART_AUTH_COLUMNS, auth_pair))])
    with pytest.raises(close_off.Refused, match="lacks holds_listed_seq"):
        close_off.close_heartbeat_apart(
            ["row-a", "row-b"],
            auths_direct,
            {
                ("ws-listd", lease): {
                    "state": "closed", "close_kind": "auditor", "expiry": close_off._moment(expiry),
                    "closed_at": close_off._moment(closed_at), "lease_commit_version": 3, "pack_count": 2,
                }
            },
            {},
            {},
        )

    # 5. Non-positive or non-canonical holds_listed_seq (even with no zero drain
    # reap), or holds_listed_seq colliding with an owner terminal sequence, is refused.
    settle_a = {"a": la_a, "kind": "settle", "charge": 10, "record_id": "o1", "work": _settle_work()}
    refund_b = {"a": la_b, "kind": "refund", "charge": 0, "record_id": "o2", "work": _disp_work()}
    for bad_seq in ("0", "01"):
        code, _, err = run_case(
            auth_pair,
            [
                _pack_row("ws-listd", lease, "closed", "auditor", expiry, closed_at, "3", "2", "1", "1", _pack_bytes([settle_a]), "2026-12-28T10:30:00Z", holds_listed_seq=bad_seq),
                _pack_row("ws-listd", lease, "closed", "auditor", expiry, closed_at, "3", "2", "2", "1", _pack_bytes([refund_b]), "2026-12-28T12:05:00Z", holds_listed_seq=bad_seq),
            ],
        )
        assert code == 2 and "holds_listed_seq" in err, (bad_seq, code, err)

    code, _, err = run_case(
        auth_pair,
        [
            _pack_row("ws-listd", lease, "closed", "auditor", expiry, closed_at, "3", "2", "1", "1", _pack_bytes([settle_a]), "2026-12-28T10:30:00Z", holds_listed_seq="1", drain_auth_count="1"),
            _pack_row("ws-listd", lease, "closed", "auditor", expiry, closed_at, "3", "2", "2", "1", _pack_bytes([zero_b]), "2026-12-28T12:05:00Z", holds_listed_seq="1", drain_auth_count="1"),
            zero_b_row,
            _drain_auth_row("ws-listd", lease, la_b),
        ],
    )
    assert code == 2 and "conflicting owner sequence claims" in err

    # 6. Controls: a listed lease where both A and B have timely winners passes,
    # and an unlisted lease with no zero drain reaps earns closed_released.
    code, out_text, err = run_case(
        auth_pair,
        [
            _pack_row("ws-listd", lease, "closed", "auditor", expiry, closed_at, "3", "2", "1", "1", _pack_bytes([settle_a]), "2026-12-28T10:30:00Z", holds_listed_seq="5", drain_auth_count="1"),
            _pack_row("ws-listd", lease, "closed", "auditor", expiry, closed_at, "3", "2", "2", "1", _pack_bytes([zero_b]), "2026-12-28T12:05:00Z", holds_listed_seq="5", drain_auth_count="1"),
            zero_b_row,
            _drain_auth_row("ws-listd", lease, la_b),
        ],
    )
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 2

    code, out_text, err = run_case(
        auth_pair,
        [
            _pack_row("ws-listd", lease, "closed", "auditor", expiry, closed_at, "3", "2", "1", "0", _pack_bytes([]), "2026-12-28T10:30:00Z", holds_listed_seq=None),
            _pack_row("ws-listd", lease, "closed", "auditor", expiry, closed_at, "3", "2", "2", "0", _pack_bytes([]), "2026-12-28T10:40:00Z", holds_listed_seq=None),
        ],
    )
    assert code == 0 and err == "" and json.loads(out_text)["closed_released"] == 2


def test_heartbeat_apart_requires_feasible_boundary_commit_timestamp(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Empty and non-empty packs retain work_done_at, and any lease needing a
    boundary commit must have a feasible candidate pack that did not finish
    before expiry + fence (store/lease.go:308,393-394,
    auditor/member.go:907-910, store/commit.go:581-590)."""
    lease = _make_b64_id(b"lease-bfnc-00001")
    la = "gwa-" + lease + _make_b64_id(b"rand-bfnc-000001")
    la_other = "gwa-" + lease + _make_b64_id(b"rand-bfnc-000002")
    eol = "2026-12-28T12:00:00Z"
    expiry = "2026-12-28T10:00:00Z"
    env = _make_envelope(la, "ws-bfnc", lease, eol, admission=_row_admission("row-1", "ws-bfnc"))
    comp_file = tmp_path / "comp.json"
    comp_file.write_text(_comparison_json(["row-1"]), encoding="utf-8")
    apart_file = tmp_path / "apart.txt"
    apart_file.write_text("row-1\n", encoding="utf-8")
    a_file = tmp_path / "auths.json"
    w_file = tmp_path / "winners.json"

    def run_case(auth_row: list[Any], win_rows: list[list[Any]]) -> tuple[int, str, str]:
        a_file.write_text(_result_set(close_off.APART_AUTH_COLUMNS, [auth_row]), encoding="utf-8")
        w_file.write_text(_result_set(close_off.APART_WINNER_COLUMNS, win_rows), encoding="utf-8")
        code = close_off.main([
            "heartbeat-apart",
            "--start", _DEFAULT_COMP_START,
            "--end", _DEFAULT_COMP_END,
            "--comparison", str(comp_file),
            "--apart", str(apart_file),
            "--auths", str(a_file),
            "--winners", str(w_file),
        ])
        cap = capsys.readouterr()
        return code, cap.out, cap.err

    drain_refund = {
        "a": la, "kind": "refund", "charge": 0, "from_drain": True,
        "record_id": _drain_refund_id(),
        "work": _drain_refund_work(),
    }
    other_o2 = {"a": la_other, "kind": "settle", "charge": 10, "record_id": "o2", "work": _settle_work()}

    # 1. Sole empty boundary pack 1 finishing before expiry + fence (09:59,
    # 10:00:00, 10:00:06.999999999) before pack 2's drain refund is refused.
    for early_boundary in ("2026-12-28T09:59:00Z", expiry, "2026-12-28T10:00:06.999999999Z"):
        early_rows = [
            _pack_row("ws-bfnc", lease, "draining", None, expiry, None, "2", "2", "1", "0", _pack_bytes([]), early_boundary, drain_auth_count="1"),
            _pack_row("ws-bfnc", lease, "draining", None, expiry, None, "2", "2", "2", "1", _pack_bytes([drain_refund]), "2026-12-28T12:05:00Z", drain_auth_count="1"),
            _drain_auth_row("ws-bfnc", lease, la),
        ]
        with pytest.raises(close_off.Refused, match="boundary pack work_done_at cannot be before lease expiry plus fence"):
            close_off.read_apart_winners([("winners", _result_set(close_off.APART_WINNER_COLUMNS, early_rows))])
        code, _, err = run_case(
            _auth_row("row-1", "ws-bfnc", lease, env, eol, "draining", None, expiry, None, "2"),
            early_rows,
        )
        assert code == 2 and "boundary pack work_done_at cannot be before lease expiry plus fence" in err, (early_boundary, code, err)

    # 2. Auditor-closed lease whose only pack finished at 09:59 is refused.
    code, _, err = run_case(
        _auth_row("row-1", "ws-bfnc", lease, env, eol, "closed", "auditor", expiry, "2026-12-28T12:25:00Z", "2"),
        [_pack_row("ws-bfnc", lease, "closed", "auditor", expiry, "2026-12-28T12:25:00Z", "2", "1", "1", "0", _pack_bytes([]), "2026-12-28T09:59:00Z")],
    )
    assert code == 2 and "boundary pack work_done_at cannot be before lease expiry plus fence" in err

    # 3. Three-pack lease where pack 1 finished at 10:05 and pack 2 (empty or
    # owner winner) finished at 09:59 before pack 3's drain refund is refused.
    for pack2_wcount, pack2_body in (("0", _pack_bytes([])), ("1", _pack_bytes([other_o2]))):
        code, _, err = run_case(
            _auth_row("row-1", "ws-bfnc", lease, env, eol, "draining", None, expiry, None, "3"),
            [
                _pack_row("ws-bfnc", lease, "draining", None, expiry, None, "3", "3", "1", "0", _pack_bytes([]), "2026-12-28T10:05:00Z", drain_auth_count="1"),
                _pack_row("ws-bfnc", lease, "draining", None, expiry, None, "3", "3", "2", pack2_wcount, pack2_body, "2026-12-28T09:59:00Z", drain_auth_count="1"),
                _pack_row("ws-bfnc", lease, "draining", None, expiry, None, "3", "3", "3", "1", _pack_bytes([drain_refund]), "2026-12-28T12:05:00Z", drain_auth_count="1"),
                _drain_auth_row("ws-bfnc", lease, la),
            ],
        )
        assert code == 2 and "boundary pack work_done_at cannot be before lease expiry plus fence" in err

    # 4. Direct close_heartbeat_apart call with retained empty pack_done_at
    # before expiry + fence is also refused.
    auths_dr2 = close_off.read_apart_auths([(
        "auths",
        _result_set(
            close_off.APART_AUTH_COLUMNS,
            [_auth_row("row-1", "ws-bfnc", lease, env, eol, "draining", None, expiry, None, "2")],
        ),
    )])
    disp_work_bytes = json.dumps(_drain_refund_work(), separators=(",", ":")).encode("utf-8")
    with pytest.raises(close_off.Refused, match="boundary pack work_done_at cannot be before lease expiry plus fence"):
        close_off.close_heartbeat_apart(
            ["row-1"],
            auths_dr2,
            {
                ("ws-bfnc", lease): {
                    "state": "draining", "close_kind": None, "expiry": close_off._moment(expiry),
                    "closed_at": None, "lease_commit_version": 2, "holds_listed_seq": None,
                    "boundary_seq": 0, "gap_seq": None, "pack_count": 2,
                    "open_holds": frozenset(), "drain_auths": frozenset({la}),
                    "pack_done_at": {1: close_off._moment("2026-12-28T09:59:00Z"), 2: close_off._moment("2026-12-28T12:05:00Z")},
                }
            },
            {("ws-bfnc", lease, la): {2: ({**drain_refund, "work": disp_work_bytes}, close_off._moment("2026-12-28T12:05:00Z"))}},
            {},
        )

    # 5. Controls: pack 1 at exact expiry + fence (10:00:07Z), pack 1 still
    # pending (None), or pack 1 at 09:59 with pack 2 at 10:05 all pass.
    for pack1_done in ("2026-12-28T10:00:07Z", None):
        code, out_text, err = run_case(
            _auth_row("row-1", "ws-bfnc", lease, env, eol, "draining", None, expiry, None, "2"),
            [
                _pack_row("ws-bfnc", lease, "draining", None, expiry, None, "2", "2", "1", "0", _pack_bytes([]), pack1_done, drain_auth_count="1"),
                _pack_row("ws-bfnc", lease, "draining", None, expiry, None, "2", "2", "2", "1", _pack_bytes([drain_refund]), "2026-12-28T12:05:00Z", drain_auth_count="1"),
                _drain_auth_row("ws-bfnc", lease, la),
            ],
        )
        assert code == 0 and err == "" and json.loads(out_text)["winners"] == 1

    code, out_text, err = run_case(
        _auth_row("row-1", "ws-bfnc", lease, env, eol, "draining", None, expiry, None, "3"),
        [
            _pack_row("ws-bfnc", lease, "draining", None, expiry, None, "3", "3", "1", "0", _pack_bytes([]), "2026-12-28T09:59:00Z", drain_auth_count="1"),
            _pack_row("ws-bfnc", lease, "draining", None, expiry, None, "3", "3", "2", "0", _pack_bytes([]), "2026-12-28T10:05:00Z", drain_auth_count="1"),
            _pack_row("ws-bfnc", lease, "draining", None, expiry, None, "3", "3", "3", "1", _pack_bytes([drain_refund]), "2026-12-28T12:05:00Z", drain_auth_count="1"),
            _drain_auth_row("ws-bfnc", lease, la),
        ],
    )
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 1


def test_heartbeat_apart_validates_completed_pack_pending_work(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Completed packs must satisfy auditor/pending.go:530-566,585-591 before
    MarkPackDone: readable version-1 work for every winner and a 32-byte digest
    for staged winners (settle and reap)."""
    lease = _make_b64_id(b"lease-work-00001")
    la = "gwa-" + lease + _make_b64_id(b"rand-work-000001")
    la_other = "gwa-" + lease + _make_b64_id(b"rand-work-000002")
    eol = "2026-12-28T12:00:00Z"
    expiry = "2026-12-28T10:00:00Z"
    env = _make_envelope(la, "ws-work", lease, eol, admission=_row_admission("row-1", "ws-work"))
    comp_file = tmp_path / "comp.json"
    comp_file.write_text(_comparison_json(["row-1"]), encoding="utf-8")
    apart_file = tmp_path / "apart.txt"
    apart_file.write_text("row-1\n", encoding="utf-8")
    a_file = tmp_path / "auths.json"
    w_file = tmp_path / "winners.json"

    def run_case(auth_row: list[Any], win_rows: list[list[Any]]) -> tuple[int, str, str]:
        a_file.write_text(_result_set(close_off.APART_AUTH_COLUMNS, [auth_row]), encoding="utf-8")
        w_file.write_text(_result_set(close_off.APART_WINNER_COLUMNS, win_rows), encoding="utf-8")
        code = close_off.main([
            "heartbeat-apart",
            "--start", _DEFAULT_COMP_START,
            "--end", _DEFAULT_COMP_END,
            "--comparison", str(comp_file),
            "--apart", str(apart_file),
            "--auths", str(a_file),
            "--winners", str(w_file),
        ])
        cap = capsys.readouterr()
        return code, cap.out, cap.err

    # 1. Completed settle, refund, release, and reap winners with missing,
    # null, empty, non-v1, bad-base64, or missing/short staged digest work are
    # refused in read_apart_winners and via CLI.
    bad_completed_winners: list[tuple[str, dict[str, Any]]] = [
        ("settle_no_work", {"a": la, "kind": "settle", "charge": 10, "record_id": "o1"}),
        ("settle_null_work", {"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": None}),
        ("settle_empty_work", {"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": {}}),
        ("settle_v2_work", {"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": {"v": 2, "est": 1000, "digest": _b64std(_SAMPLE_DIGEST)}}),
        ("settle_no_digest", {"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": {"v": 1, "est": 1000}}),
        ("settle_short_digest", {"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": {"v": 1, "est": 1000, "digest": _b64std(b"short")}}),
        ("refund_no_work", {"a": la, "kind": "refund", "charge": 0, "record_id": "o1"}),
        ("refund_bad_boot_b64", {"a": la, "kind": "refund", "charge": 0, "record_id": "o1", "work": {"v": 1, "est": 1000, "boot": "not!base64"}}),
        ("release_no_work", {"a": la, "kind": "release", "charge": 0, "record_id": "o1"}),
        ("reap_charged_no_work", {"a": la, "kind": "reap", "charge": 100, "record_id": "o5"}),
        ("reap_charged_null_work", {"a": la, "kind": "reap", "charge": 100, "record_id": "o5", "work": None}),
        ("reap_charged_empty_work", {"a": la, "kind": "reap", "charge": 100, "record_id": "o5", "work": {}}),
        ("settle_bad_began", {"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": {**_settle_work(), "began": "not-a-time"}}),
        ("settle_bad_acked", {"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": {**_settle_work(), "acked": "not-a-time"}}),
        ("settle_null_began", {"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": {**_settle_work(), "began": None}}),
        ("settle_int_began", {"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": {**_settle_work(), "began": 123}}),
        ("settle_invalid_date_began", {"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": {**_settle_work(), "began": "2026-13-01T00:00:00Z"}}),
        ("settle_empty_acked", {"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": {**_settle_work(), "acked": ""}}),
        ("settle_str_snap", {"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": {**_settle_work(), "snap": "bad"}}),
        ("settle_neg_snap", {"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": {**_settle_work(), "snap": -1}}),
        ("settle_float_snap", {"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": {**_settle_work(), "snap": 1.5}}),
        ("settle_null_snap", {"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": {**_settle_work(), "snap": None}}),
        ("settle_str_counts", {"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": {**_settle_work(), "counts": "bad"}}),
        ("settle_short_counts", {"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": {**_settle_work(), "counts": {"input_tokens": 1}}}),
        ("settle_neg_counts", {"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": {**_settle_work(), "counts": {**_SAMPLE_COUNTS, "output_tokens": -1}}}),
        ("settle_null_counts", {"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": {**_settle_work(), "counts": None}}),
        ("reap_charged_bad_counts", _owner_reap_winner(la, charge=100, counts={**_SAMPLE_COUNTS, "output_tokens": -1}, endpoint="anthropic/test")),
        ("settle_int_cause", {"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": {**_settle_work(), "cause": 123}}),
        ("settle_int_endpoint", {"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": {**_settle_work(), "endpoint": 123}}),
        ("settle_int_origin", {"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": {**_settle_work(), "origin": 123}}),
        ("settle_str_est", {"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": {**_settle_work(), "est": "1000"}}),
        ("settle_neg_est", {"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": {**_settle_work(), "est": -1}}),
        ("settle_bad_money_b64", {"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": {**_settle_work(), "money": "not!base64"}}),
    ]
    auth_open_1 = _auth_row("row-1", "ws-work", lease, env, eol, "open", None, expiry, None, "1")
    for label, bad_w in bad_completed_winners:
        win_rows = [_pack_row("ws-work", lease, "open", None, expiry, None, "1", "1", "1", "1", _pack_bytes([bad_w]), "2026-12-28T12:05:00Z")]
        with pytest.raises(close_off.Refused, match="valid version-1 pending work"):
            close_off.read_apart_winners([("winners", _result_set(close_off.APART_WINNER_COLUMNS, win_rows))])
        code, _, err = run_case(auth_open_1, win_rows)
        assert code == 2 and "valid version-1 pending work" in err, (label, code, err)

    # 2. Direct close_heartbeat_apart call with completed work=None is refused.
    auths_direct = close_off.read_apart_auths([("auths", _result_set(close_off.APART_AUTH_COLUMNS, [auth_open_1]))])
    with pytest.raises(close_off.Refused, match="valid version-1 pending work"):
        close_off.close_heartbeat_apart(
            ["row-1"],
            auths_direct,
            {
                ("ws-work", lease): {
                    "state": "open", "close_kind": None, "expiry": close_off._moment(expiry),
                    "closed_at": None, "lease_commit_version": 1, "holds_listed_seq": None, "pack_count": 1,
                }
            },
            {("ws-work", lease, la): {1: ({"a": la, "kind": "settle", "charge": 10, "from_drain": False, "record_id": "o1", "work": None}, close_off._moment("2026-12-28T12:05:00Z"))}},
            {},
        )

    # 3. Completed pack with an unrelated raw-0xff winner is refused, while the
    # same pack with work_done_at=NULL (pending) is allowed.
    good_settle = {"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": _settle_work()}
    raw_ff_pack = (
        f'{{"v":1,"winners":[{{"a":"{la_other}","kind":"settle","charge":1,"record_id":"o9","work":{{"bad":"'.encode("ascii")
        + b"\xff"
        + b'"}}]}'
    )
    auth_open_2 = _auth_row("row-1", "ws-work", lease, env, eol, "open", None, expiry, None, "2")
    code, _, err = run_case(
        auth_open_2,
        [
            _pack_row("ws-work", lease, "open", None, expiry, None, "2", "2", "1", "1", _pack_bytes([good_settle]), "2026-12-28T12:05:00Z"),
            _pack_row("ws-work", lease, "open", None, expiry, None, "2", "2", "2", "1", raw_ff_pack, "2026-12-28T12:06:00Z"),
        ],
    )
    assert code == 2 and "valid version-1 pending work" in err

    code, out_text, err = run_case(
        auth_open_2,
        [
            _pack_row("ws-work", lease, "open", None, expiry, None, "2", "2", "1", "1", _pack_bytes([good_settle]), "2026-12-28T12:05:00Z"),
            _pack_row("ws-work", lease, "open", None, expiry, None, "2", "2", "2", "1", raw_ff_pack, None),
        ],
    )
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 1

    # 3b. Completed pack with an unrelated winner carrying invalid began is
    # refused, while the same pack with work_done_at=NULL (pending) is allowed.
    unrelated_bad_began = {"a": la_other, "kind": "settle", "charge": 1, "record_id": "o9", "work": {**_settle_work(), "began": "not-a-time"}}
    code, _, err = run_case(
        auth_open_2,
        [
            _pack_row("ws-work", lease, "open", None, expiry, None, "2", "2", "1", "1", _pack_bytes([good_settle]), "2026-12-28T12:05:00Z"),
            _pack_row("ws-work", lease, "open", None, expiry, None, "2", "2", "2", "1", _pack_bytes([unrelated_bad_began]), "2026-12-28T12:06:00Z"),
        ],
    )
    assert code == 2 and "valid version-1 pending work" in err

    code, out_text, err = run_case(
        auth_open_2,
        [
            _pack_row("ws-work", lease, "open", None, expiry, None, "2", "2", "1", "1", _pack_bytes([good_settle]), "2026-12-28T12:05:00Z"),
            _pack_row("ws-work", lease, "open", None, expiry, None, "2", "2", "2", "1", _pack_bytes([unrelated_bad_began]), None),
        ],
    )
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 1

    # 4. Controls: valid version-1 settle (with digest and typed origin, began,
    # acked fields), refund, release, and owner snapshot reap pass.
    typed_settle = {
        "a": la,
        "kind": "settle",
        "charge": 10,
        "record_id": "o1",
        "work": {
            **_settle_work(),
            "origin": "sync",
            "began": "2026-12-28T09:50:00.123456789Z",
            "acked": "2026-12-28T09:50:00.25Z",
        },
    }
    expiry_reap = "2026-12-28T11:50:00Z"
    expiry_rel = "2026-12-28T12:05:00Z"
    auth_open_reap = _auth_row("row-1", "ws-work", lease, env, eol, "open", None, expiry_reap, None, "1")
    auth_open_rel = _auth_row("row-1", "ws-work", lease, env, eol, "open", None, expiry_rel, None, "1")
    for good_w, auth_row, use_exp in (
        (good_settle, auth_open_1, expiry),
        (typed_settle, auth_open_1, expiry),
        ({"a": la, "kind": "refund", "charge": 0, "record_id": "o1", "work": _disp_work()}, auth_open_1, expiry),
        ({"a": la, "kind": "release", "charge": 0, "record_id": "o1", "work": _disp_work()}, auth_open_rel, expiry_rel),
        (
            _owner_reap_winner(la, charge=100, record_id="o5", snap=2, counts=_SAMPLE_COUNTS, endpoint="anthropic/test"),
            auth_open_reap,
            expiry_reap,
        ),
    ):
        code, out_text, err = run_case(
            auth_row,
            [_pack_row("ws-work", lease, "open", None, use_exp, None, "1", "1", "1", "1", _pack_bytes([good_w]), "2026-12-28T12:05:00Z")],
        )
        assert code == 0 and err == "" and json.loads(out_text)["winners"] == 1


def test_heartbeat_apart_reserves_adoption_sequences_and_validates_ids(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Adopted drain rows consume a positive owner sequence (owner/adopt.go:315-325,
    owner/requests.go:748-767) and must match frontdoor/frontdoor.go:739-746,
    while malformed owner and drain record_ids such as o02 and o05 are refused."""
    lease = _make_b64_id(b"lease-adpt-00001")
    la_a = "gwa-" + lease + _make_b64_id(b"rand-adpt-000001")
    la_b = "gwa-" + lease + _make_b64_id(b"rand-adpt-000002")
    la_c = "gwa-" + lease + _make_b64_id(b"rand-adpt-000003")
    eol = "2026-12-28T12:00:00Z"
    expiry = "2026-12-28T10:00:00Z"
    env_a = _make_envelope(la_a, "ws-adpt", lease, eol, admission=_row_admission("row-a", "ws-adpt"))
    env_b = _make_envelope(la_b, "ws-adpt", lease, eol, admission=_row_admission("row-b", "ws-adpt"))
    comp_file = tmp_path / "comp.json"
    comp_file.write_text(_comparison_json(["row-a", "row-b"]), encoding="utf-8")
    apart_file = tmp_path / "apart.txt"
    apart_file.write_text("row-a\nrow-b\n", encoding="utf-8")
    a_file = tmp_path / "auths.json"
    w_file = tmp_path / "winners.json"

    def run_case(auth_rows: list[list[Any]], win_rows: list[list[Any]]) -> tuple[int, str, str]:
        a_file.write_text(_result_set(close_off.APART_AUTH_COLUMNS, auth_rows), encoding="utf-8")
        w_file.write_text(_result_set(close_off.APART_WINNER_COLUMNS, win_rows), encoding="utf-8")
        code = close_off.main([
            "heartbeat-apart",
            "--start", _DEFAULT_COMP_START,
            "--end", _DEFAULT_COMP_END,
            "--comparison", str(comp_file),
            "--apart", str(apart_file),
            "--auths", str(a_file),
            "--winners", str(w_file),
        ])
        cap = capsys.readouterr()
        return code, cap.out, cap.err

    adopted_a = {"a": la_a, "kind": "settle", "charge": 50, "record_id": "settle-0123456789abcdef0123456789abcdef", "work": _settle_work()}
    adopted_c = {"a": la_c, "kind": "refund", "charge": 0, "record_id": "refund-fedcba9876543210fedcba9876543210", "work": _disp_work()}
    refund_b_o1 = {"a": la_b, "kind": "refund", "charge": 0, "record_id": "o1", "work": _disp_work()}
    refund_b_o2 = {"a": la_b, "kind": "refund", "charge": 0, "record_id": "o2", "work": _disp_work()}
    refund_b_o3 = {"a": la_b, "kind": "refund", "charge": 0, "record_id": "o3", "work": _disp_work()}
    settle_c_o1 = {"a": la_c, "kind": "settle", "charge": 10, "record_id": "o1", "work": _settle_work()}
    auth_open_2 = [
        _auth_row("row-a", "ws-adpt", lease, env_a, eol, "open", None, expiry, None, "2"),
        _auth_row("row-b", "ws-adpt", lease, env_b, eol, "open", None, expiry, None, "2"),
    ]
    auth_open_1 = [
        _auth_row("row-a", "ws-adpt", lease, env_a, eol, "open", None, expiry, None, "1"),
        _auth_row("row-b", "ws-adpt", lease, env_b, eol, "open", None, expiry, None, "1"),
    ]

    # 1. Adopted settle in pack 1 followed by B's refund o1 in pack 2 is
    # refused in read_apart_winners, CLI, and direct close_heartbeat_apart.
    adopted_then_o1 = [
        _pack_row("ws-adpt", lease, "open", None, expiry, None, "2", "2", "1", "1", _pack_bytes([adopted_a]), "2026-12-28T12:05:00Z"),
        _pack_row("ws-adpt", lease, "open", None, expiry, None, "2", "2", "2", "1", _pack_bytes([refund_b_o1]), "2026-12-28T12:05:00Z"),
    ]
    with pytest.raises(close_off.Refused, match="strictly increase with commit_version"):
        close_off.read_apart_winners([("winners", _result_set(close_off.APART_WINNER_COLUMNS, adopted_then_o1))])
    code, _, err = run_case(auth_open_2, adopted_then_o1)
    assert code == 2 and "strictly increase with commit_version" in err

    done_ts = close_off._moment("2026-12-28T12:05:00Z")
    settle_work_bytes = json.dumps(_settle_work(), separators=(",", ":")).encode("utf-8")
    disp_work_bytes = json.dumps(_disp_work(), separators=(",", ":")).encode("utf-8")
    auths_direct = close_off.read_apart_auths([("auths", _result_set(close_off.APART_AUTH_COLUMNS, auth_open_2))])
    with pytest.raises(close_off.Refused, match="strictly increase with commit_version"):
        close_off.close_heartbeat_apart(
            ["row-a", "row-b"],
            auths_direct,
            {
                ("ws-adpt", lease): {
                    "state": "open", "close_kind": None, "expiry": close_off._moment(expiry),
                    "closed_at": None, "lease_commit_version": 2, "holds_listed_seq": None, "pack_count": 2,
                }
            },
            {
                ("ws-adpt", lease, la_a): {1: ({**adopted_a, "from_drain": False, "work": settle_work_bytes}, done_ts)},
                ("ws-adpt", lease, la_b): {2: ({**refund_b_o1, "from_drain": False, "work": disp_work_bytes}, done_ts)},
            },
            {},
        )

    # 2. Two adoptions in pack 1 leave no room for o2 in pack 2, while o3 passes.
    code, _, err = run_case(
        auth_open_2,
        [
            _pack_row("ws-adpt", lease, "open", None, expiry, None, "2", "2", "1", "2", _pack_bytes([adopted_a, adopted_c]), "2026-12-28T12:05:00Z"),
            _pack_row("ws-adpt", lease, "open", None, expiry, None, "2", "2", "2", "1", _pack_bytes([refund_b_o2]), "2026-12-28T12:05:00Z"),
        ],
    )
    assert code == 2 and "strictly increase with commit_version" in err

    code, out_text, err = run_case(
        auth_open_2,
        [
            _pack_row("ws-adpt", lease, "open", None, expiry, None, "2", "2", "1", "2", _pack_bytes([adopted_a, adopted_c]), "2026-12-28T12:05:00Z", drain_auth_count="2"),
            _pack_row("ws-adpt", lease, "open", None, expiry, None, "2", "2", "2", "1", _pack_bytes([refund_b_o3]), "2026-12-28T12:05:00Z", drain_auth_count="2"),
            _drain_auth_row("ws-adpt", lease, la_a),
            _drain_auth_row("ws-adpt", lease, la_c),
        ],
    )
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 2

    # 3. Intra-pack ordering reserves sequence positions for adoptions:
    # [adopted_a, o1] and [o1, adopted_a, o2] fail while [o1, adopted_a, o3] passes.
    for bad_intrapack in ([adopted_a, refund_b_o1], [settle_c_o1, adopted_a, refund_b_o2]):
        code, _, err = run_case(
            auth_open_1,
            [
                _pack_row("ws-adpt", lease, "open", None, expiry, None, "1", "1", "1", str(len(bad_intrapack)), _pack_bytes(bad_intrapack), "2026-12-28T12:05:00Z", drain_auth_count="1"),
                _drain_auth_row("ws-adpt", lease, la_a),
            ],
        )
        assert code == 2 and "strictly increase within a pack" in err

    code, out_text, err = run_case(
        auth_open_1,
        [
            _pack_row("ws-adpt", lease, "open", None, expiry, None, "1", "1", "1", "3", _pack_bytes([settle_c_o1, adopted_a, refund_b_o3]), "2026-12-28T12:05:00Z", drain_auth_count="1"),
            _drain_auth_row("ws-adpt", lease, la_a),
        ],
    )
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 2

    # 4. Heartbeat snap=1 blocks seq 1, so adopted_a in pack 1 cannot precede
    # owner reap o2 (snap=1) in pack 2.
    reap_b_o2_snap1 = _owner_reap_winner(
        la_b, charge=100, estimate=1000, record_id="o2", snap=1, counts=_SAMPLE_COUNTS, endpoint="anthropic/test",
    )
    snap1_blocks_adopted_rows = [
        _pack_row("ws-adpt", lease, "open", None, expiry, None, "2", "2", "1", "1", _pack_bytes([adopted_a]), "2026-12-28T12:05:00Z"),
        _pack_row("ws-adpt", lease, "open", None, expiry, None, "2", "2", "2", "1", _pack_bytes([reap_b_o2_snap1]), "2026-12-28T12:05:00Z"),
    ]
    with pytest.raises(close_off.Refused, match="strictly increase with commit_version"):
        close_off.read_apart_winners([("winners", _result_set(close_off.APART_WINNER_COLUMNS, snap1_blocks_adopted_rows))])
    code, _, err = run_case(auth_open_2, snap1_blocks_adopted_rows)
    assert code == 2 and "strictly increase with commit_version" in err

    # 5. Malformed owner, adopted, and drain record_ids are refused, including
    # o02, o05 on owner reap, wrong-kind adoption, uppercase hex, and short hex.
    bad_id_winners: list[tuple[str, dict[str, Any], str]] = [
        ("settle_o02", {"a": la_a, "kind": "settle", "charge": 10, "record_id": "o02", "work": _settle_work()}, "invalid record_id"),
        ("refund_o0", {"a": la_a, "kind": "refund", "charge": 0, "record_id": "o0", "work": _disp_work()}, "invalid record_id"),
        ("settle_refund_adopted", {"a": la_a, "kind": "settle", "charge": 10, "record_id": "refund-0123456789abcdef0123456789abcdef", "work": _settle_work()}, "invalid record_id"),
        ("refund_settle_adopted", {"a": la_a, "kind": "refund", "charge": 0, "record_id": "settle-0123456789abcdef0123456789abcdef", "work": _disp_work()}, "invalid record_id"),
        ("settle_upper_hex", {"a": la_a, "kind": "settle", "charge": 10, "record_id": "settle-0123456789ABCDEF0123456789ABCDEF", "work": _settle_work()}, "invalid record_id"),
        ("settle_short_hex", {"a": la_a, "kind": "settle", "charge": 10, "record_id": "settle-01234567", "work": _settle_work()}, "invalid record_id"),
        ("reap_owner_o05", _owner_reap_winner(la_a, charge=100, record_id="o05", snap=2, counts=_SAMPLE_COUNTS, endpoint="anthropic/test"), "canonical o<seq> owner record_id"),
        ("reap_owner_adopted", _owner_reap_winner(la_a, charge=100, record_id="settle-0123456789abcdef0123456789abcdef", snap=2, counts=_SAMPLE_COUNTS, endpoint="anthropic/test"), "canonical o<seq> owner record_id"),
    ]
    for label, bad_w, expect_msg in bad_id_winners:
        code, _, err = run_case(
            auth_open_2,
            [
                _pack_row("ws-adpt", lease, "open", None, expiry, None, "2", "2", "1", "1", _pack_bytes([bad_w]), "2026-12-28T12:05:00Z"),
                _pack_row("ws-adpt", lease, "open", None, expiry, None, "2", "2", "2", "1", _pack_bytes([refund_b_o3]), "2026-12-28T12:05:00Z"),
            ],
        )
        assert code == 2 and expect_msg in err, (label, code, err)

    bad_drain_settle = {"a": la_b, "kind": "settle", "charge": 10, "from_drain": True, "record_id": "o2", "work": _drain_settle_work()}
    code, _, err = run_case(
        [
            _auth_row("row-a", "ws-adpt", lease, env_a, eol, "draining", None, expiry, None, "2"),
            _auth_row("row-b", "ws-adpt", lease, env_b, eol, "draining", None, expiry, None, "2"),
        ],
        [
            _pack_row("ws-adpt", lease, "draining", None, expiry, None, "2", "2", "1", "1", _pack_bytes([adopted_a]), "2026-12-28T10:30:00Z"),
            _pack_row("ws-adpt", lease, "draining", None, expiry, None, "2", "2", "2", "1", _pack_bytes([bad_drain_settle]), "2026-12-28T12:05:00Z"),
        ],
    )
    assert code == 2 and "from_drain settle winner carries an invalid record_id" in err

    # 6. Control: adopted_a in pack 1 followed by B's refund o2 in pack 2 passes.
    code, out_text, err = run_case(
        auth_open_2,
        [
            _pack_row("ws-adpt", lease, "open", None, expiry, None, "2", "2", "1", "1", _pack_bytes([adopted_a]), "2026-12-28T12:05:00Z", drain_auth_count="1"),
            _pack_row("ws-adpt", lease, "open", None, expiry, None, "2", "2", "2", "1", _pack_bytes([refund_b_o2]), "2026-12-28T12:05:00Z", drain_auth_count="1"),
            _drain_auth_row("ws-adpt", lease, la_a),
        ],
    )
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 2


def test_heartbeat_apart_requires_listed_history_before_holds_listed_seq(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Owner terminals, adoptions, and heartbeat snapshots must precede
    holds_listed_seq, leaving room for at least one handoff chunk whenever
    drain evidence proves a nonempty handoff (owner/handoff.go:141-166,205-230,
    owner/requests.go:764)."""
    lease = _make_b64_id(b"lease-lcap-00001")
    la_a = "gwa-" + lease + _make_b64_id(b"rand-lcap-000001")
    la_b = "gwa-" + lease + _make_b64_id(b"rand-lcap-000002")
    la_c = "gwa-" + lease + _make_b64_id(b"rand-lcap-000003")
    la_d = "gwa-" + lease + _make_b64_id(b"rand-lcap-000004")
    la_e = "gwa-" + lease + _make_b64_id(b"rand-lcap-000005")
    eol = "2026-12-28T12:00:00Z"
    expiry = "2026-12-28T10:00:00Z"
    closed_at = "2026-12-28T12:25:00Z"
    env_a = _make_envelope(la_a, "ws-lcap", lease, eol, admission=_row_admission("row-a", "ws-lcap"))
    env_b = _make_envelope(la_b, "ws-lcap", lease, eol, admission=_row_admission("row-b", "ws-lcap"))
    comp_file = tmp_path / "comp.json"
    comp_file.write_text(_comparison_json(["row-a", "row-b"]), encoding="utf-8")
    apart_file = tmp_path / "apart.txt"
    apart_file.write_text("row-a\nrow-b\n", encoding="utf-8")
    a_file = tmp_path / "auths.json"
    w_file = tmp_path / "winners.json"

    def run_case(auth_rows: list[list[Any]], win_rows: list[list[Any]]) -> tuple[int, str, str]:
        a_file.write_text(_result_set(close_off.APART_AUTH_COLUMNS, auth_rows), encoding="utf-8")
        w_file.write_text(_result_set(close_off.APART_WINNER_COLUMNS, win_rows), encoding="utf-8")
        code = close_off.main([
            "heartbeat-apart",
            "--start", _DEFAULT_COMP_START,
            "--end", _DEFAULT_COMP_END,
            "--comparison", str(comp_file),
            "--apart", str(apart_file),
            "--auths", str(a_file),
            "--winners", str(w_file),
        ])
        cap = capsys.readouterr()
        return code, cap.out, cap.err

    auth_pair = [
        _auth_row("row-a", "ws-lcap", lease, env_a, eol, "closed", "auditor", expiry, closed_at, "3"),
        _auth_row("row-b", "ws-lcap", lease, env_b, eol, "closed", "auditor", expiry, closed_at, "3"),
    ]
    zero_b, zero_b_money = _drain_reap_winner(la_b, charge=0, estimate=1000)
    zero_b_row = _drain_reap_row("ws-lcap", lease, la_b, money=zero_b_money)

    # 1. With holds_listed_seq=5 and B's zero drain reap (proving a nonempty
    # handoff chunk at seq 4), A's o6 and o4 are refused while o3 passes.
    for bad_seq in ("o6", "o4"):
        settle_bad = {"a": la_a, "kind": "settle", "charge": 10, "record_id": bad_seq, "work": _settle_work()}
        rows = [
            _pack_row("ws-lcap", lease, "closed", "auditor", expiry, closed_at, "3", "2", "1", "1", _pack_bytes([settle_bad]), "2026-12-28T10:30:00Z", holds_listed_seq="5"),
            _pack_row("ws-lcap", lease, "closed", "auditor", expiry, closed_at, "3", "2", "2", "1", _pack_bytes([zero_b]), "2026-12-28T12:05:00Z", holds_listed_seq="5"),
            zero_b_row,
        ]
        with pytest.raises(close_off.Refused, match="must precede holds_listed_seq"):
            close_off.read_apart_winners([("winners", _result_set(close_off.APART_WINNER_COLUMNS, rows))])
        code, _, err = run_case(auth_pair, rows)
        assert code == 2 and "must precede holds_listed_seq" in err, (bad_seq, code, err)

    # Direct close_heartbeat_apart also refuses A's o6 with holds_listed_seq=5.
    auths_direct = close_off.read_apart_auths([("auths", _result_set(close_off.APART_AUTH_COLUMNS, auth_pair))])
    settle_o6 = {"a": la_a, "kind": "settle", "charge": 10, "from_drain": False, "record_id": "o6", "work": json.dumps(_settle_work(), separators=(",", ":")).encode("utf-8")}
    zero_b_direct = {**zero_b, "work": json.dumps(zero_b["work"], separators=(",", ":")).encode("utf-8")}
    with pytest.raises(close_off.Refused, match="must precede holds_listed_seq"):
        close_off.close_heartbeat_apart(
            ["row-a", "row-b"],
            auths_direct,
            {
                ("ws-lcap", lease): {
                    "state": "closed", "close_kind": "auditor", "expiry": close_off._moment(expiry),
                    "closed_at": close_off._moment(closed_at), "lease_commit_version": 3,
                    "holds_listed_seq": 5, "pack_count": 2,
                }
            },
            {
                ("ws-lcap", lease, la_a): {1: (settle_o6, close_off._moment("2026-12-28T10:30:00Z"))},
                ("ws-lcap", lease, la_b): {2: (zero_b_direct, close_off._moment("2026-12-28T12:05:00Z"))},
            },
            {
                ("ws-lcap", lease, la_b, f"reap-{la_b}"): {
                    "charge": 0, "estimate": 1000, "door_raise": 0, "record_digest": _SAMPLE_DIGEST,
                    "money": zero_b_money, "snapshot_owner_seq": 0, "cause": "reap",
                }
            },
        )

    settle_o3 = {"a": la_a, "kind": "settle", "charge": 10, "record_id": "o3", "work": _settle_work()}
    code, out_text, err = run_case(
        auth_pair,
        [
            _pack_row("ws-lcap", lease, "closed", "auditor", expiry, closed_at, "3", "2", "1", "1", _pack_bytes([settle_o3]), "2026-12-28T10:30:00Z", holds_listed_seq="5", drain_auth_count="1"),
            _pack_row("ws-lcap", lease, "closed", "auditor", expiry, closed_at, "3", "2", "2", "1", _pack_bytes([zero_b]), "2026-12-28T12:05:00Z", holds_listed_seq="5", drain_auth_count="1"),
            zero_b_row,
            _drain_auth_row("ws-lcap", lease, la_b),
        ],
    )
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 2

    # 2. A nonempty handoff cannot list at seq 1 (no room for the handoff chunk),
    # while seq 2 with no prior owner terminals passes.
    zero_a, zero_a_money = _drain_reap_winner(la_a, charge=0, estimate=1000)
    zero_a_row = _drain_reap_row("ws-lcap", lease, la_a, money=zero_a_money)
    code, _, err = run_case(
        auth_pair,
        [
            _pack_row("ws-lcap", lease, "closed", "auditor", expiry, closed_at, "3", "2", "1", "0", _pack_bytes([]), "2026-12-28T10:30:00Z", holds_listed_seq="1", drain_auth_count="2"),
            _pack_row("ws-lcap", lease, "closed", "auditor", expiry, closed_at, "3", "2", "2", "2", _pack_bytes([zero_a, zero_b]), "2026-12-28T12:05:00Z", holds_listed_seq="1", drain_auth_count="2"),
            zero_a_row,
            zero_b_row,
            _drain_auth_row("ws-lcap", lease, la_a),
            _drain_auth_row("ws-lcap", lease, la_b),
        ],
    )
    assert code == 2 and "handoff chunk" in err

    code, out_text, err = run_case(
        auth_pair,
        [
            _pack_row("ws-lcap", lease, "closed", "auditor", expiry, closed_at, "3", "2", "1", "0", _pack_bytes([]), "2026-12-28T10:30:00Z", holds_listed_seq="2", drain_auth_count="2"),
            _pack_row("ws-lcap", lease, "closed", "auditor", expiry, closed_at, "3", "2", "2", "2", _pack_bytes([zero_a, zero_b]), "2026-12-28T12:05:00Z", holds_listed_seq="2", drain_auth_count="2"),
            zero_a_row,
            zero_b_row,
            _drain_auth_row("ws-lcap", lease, la_a),
            _drain_auth_row("ws-lcap", lease, la_b),
        ],
    )
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 2

    # 3. On a listed lease without drain evidence, o6 exceeds holds_listed_seq=5
    # while o4 (preceding final checkpoint at 5) passes.
    settle_a_o1 = {"a": la_a, "kind": "settle", "charge": 10, "record_id": "o1", "work": _settle_work()}
    refund_b_o6 = {"a": la_b, "kind": "refund", "charge": 0, "record_id": "o6", "work": _disp_work()}
    refund_b_o4 = {"a": la_b, "kind": "refund", "charge": 0, "record_id": "o4", "work": _disp_work()}
    code, _, err = run_case(
        auth_pair,
        [
            _pack_row("ws-lcap", lease, "closed", "auditor", expiry, closed_at, "3", "2", "1", "1", _pack_bytes([settle_a_o1]), "2026-12-28T10:30:00Z", holds_listed_seq="5"),
            _pack_row("ws-lcap", lease, "closed", "auditor", expiry, closed_at, "3", "2", "2", "1", _pack_bytes([refund_b_o6]), "2026-12-28T12:05:00Z", holds_listed_seq="5"),
        ],
    )
    assert code == 2 and "must precede holds_listed_seq" in err

    code, out_text, err = run_case(
        auth_pair,
        [
            _pack_row("ws-lcap", lease, "closed", "auditor", expiry, closed_at, "3", "2", "1", "1", _pack_bytes([settle_a_o1]), "2026-12-28T10:30:00Z", holds_listed_seq="5"),
            _pack_row("ws-lcap", lease, "closed", "auditor", expiry, closed_at, "3", "2", "2", "1", _pack_bytes([refund_b_o4]), "2026-12-28T12:05:00Z", holds_listed_seq="5"),
        ],
    )
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 2

    # 4. Adopted owner sequences must also precede holds_listed_seq (minus
    # chunk when required): 4 adoptions fail under holds_listed_seq=5 with a
    # zero drain reap, while 3 adoptions pass.
    adopted_list = [
        {"a": auth_la, "kind": "settle", "charge": 10, "record_id": f"settle-{i:032x}", "work": _settle_work()}
        for i, auth_la in enumerate((la_a, la_c, la_d, la_e), 1)
    ]
    code, _, err = run_case(
        auth_pair,
        [
            _pack_row("ws-lcap", lease, "closed", "auditor", expiry, closed_at, "3", "2", "1", "4", _pack_bytes(adopted_list), "2026-12-28T10:30:00Z", holds_listed_seq="5"),
            _pack_row("ws-lcap", lease, "closed", "auditor", expiry, closed_at, "3", "2", "2", "1", _pack_bytes([zero_b]), "2026-12-28T12:05:00Z", holds_listed_seq="5"),
            zero_b_row,
        ],
    )
    assert code == 2 and "adopted owner sequence must precede holds_listed_seq" in err

    code, out_text, err = run_case(
        auth_pair,
        [
            _pack_row("ws-lcap", lease, "closed", "auditor", expiry, closed_at, "3", "2", "1", "3", _pack_bytes(adopted_list[:3]), "2026-12-28T10:30:00Z", holds_listed_seq="5", drain_auth_count="4"),
            _pack_row("ws-lcap", lease, "closed", "auditor", expiry, closed_at, "3", "2", "2", "1", _pack_bytes([zero_b]), "2026-12-28T12:05:00Z", holds_listed_seq="5", drain_auth_count="4"),
            zero_b_row,
            _drain_auth_row("ws-lcap", lease, la_a),
            _drain_auth_row("ws-lcap", lease, la_b),
            _drain_auth_row("ws-lcap", lease, la_c),
            _drain_auth_row("ws-lcap", lease, la_d),
        ],
    )
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 2

    # 5. Heartbeat snapshots must precede holds_listed_seq (minus chunk when
    # required): snap=4 and snap=6 on a drain snapshot reap fail under
    # holds_listed_seq=5, while snap=3 passes.
    for bad_snap in (4, 6):
        snap_b, snap_b_money = _drain_reap_winner(
            la_b, charge=100, estimate=1000, snap=bad_snap, counts=_SAMPLE_COUNTS, endpoint="openai/stream",
        )
        snap_b_row = _drain_reap_row(
            "ws-lcap", lease, la_b, charge="100", estimate="1000", door_raise="0",
            money=snap_b_money, snapshot_owner_seq=str(bad_snap),
        )
        code, _, err = run_case(
            auth_pair,
            [
                _pack_row("ws-lcap", lease, "closed", "auditor", expiry, closed_at, "3", "2", "1", "1", _pack_bytes([settle_a_o1]), "2026-12-28T10:30:00Z", holds_listed_seq="5", drain_auth_count="1"),
                _pack_row("ws-lcap", lease, "closed", "auditor", expiry, closed_at, "3", "2", "2", "1", _pack_bytes([snap_b]), "2026-12-28T12:05:00Z", holds_listed_seq="5", drain_auth_count="1"),
                snap_b_row,
                _drain_auth_row("ws-lcap", lease, la_b),
            ],
        )
        assert code == 2 and "heartbeat snapshot sequence must precede holds_listed_seq" in err, (bad_snap, code, err)

    snap_b_ok, snap_b_ok_money = _drain_reap_winner(
        la_b, charge=100, estimate=1000, snap=3, counts=_SAMPLE_COUNTS, endpoint="openai/stream",
    )
    snap_b_ok_row = _drain_reap_row(
        "ws-lcap", lease, la_b, charge="100", estimate="1000", door_raise="0",
        money=snap_b_ok_money, snapshot_owner_seq="3",
    )
    code, out_text, err = run_case(
        auth_pair,
        [
            _pack_row("ws-lcap", lease, "closed", "auditor", expiry, closed_at, "3", "2", "1", "1", _pack_bytes([settle_a_o1]), "2026-12-28T10:30:00Z", holds_listed_seq="5", drain_auth_count="1"),
            _pack_row("ws-lcap", lease, "closed", "auditor", expiry, closed_at, "3", "2", "2", "1", _pack_bytes([snap_b_ok]), "2026-12-28T12:05:00Z", holds_listed_seq="5", drain_auth_count="1"),
            snap_b_ok_row,
            _drain_auth_row("ws-lcap", lease, la_b),
        ],
    )
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 2

    # 6. Excess trailing empty packs before drain cannot exceed holds_listed_seq
    # on a nonempty handoff: with holds_listed_seq=2, four empty packs before
    # drain require at least three owner sequences (> 2), while three pass.
    auth_pair_5 = [
        _auth_row("row-a", "ws-lcap", lease, env_a, eol, "closed", "auditor", expiry, closed_at, "6"),
        _auth_row("row-b", "ws-lcap", lease, env_b, eol, "closed", "auditor", expiry, closed_at, "6"),
    ]
    code, _, err = run_case(
        auth_pair_5,
        [
            _pack_row("ws-lcap", lease, "closed", "auditor", expiry, closed_at, "6", "5", "1", "0", _pack_bytes([]), "2026-12-28T10:30:00Z", holds_listed_seq="2"),
            _pack_row("ws-lcap", lease, "closed", "auditor", expiry, closed_at, "6", "5", "2", "0", _pack_bytes([]), "2026-12-28T10:31:00Z", holds_listed_seq="2"),
            _pack_row("ws-lcap", lease, "closed", "auditor", expiry, closed_at, "6", "5", "3", "0", _pack_bytes([]), "2026-12-28T10:32:00Z", holds_listed_seq="2"),
            _pack_row("ws-lcap", lease, "closed", "auditor", expiry, closed_at, "6", "5", "4", "0", _pack_bytes([]), "2026-12-28T10:33:00Z", holds_listed_seq="2"),
            _pack_row("ws-lcap", lease, "closed", "auditor", expiry, closed_at, "6", "5", "5", "2", _pack_bytes([zero_a, zero_b]), "2026-12-28T12:05:00Z", holds_listed_seq="2"),
            zero_a_row,
            zero_b_row,
        ],
    )
    assert code == 2 and "empty owner packs exceed holds_listed_seq" in err


def test_heartbeat_apart_counts_empty_owner_packs_in_sequence_space(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Empty owner packs cannot be fence ticks or drain commits and therefore
    consume at least one positive owner sequence each, while no empty pack can
    follow a drain-winner pack (auditor/member.go:655-706,905-915,975-1003,
    auditor/runtime.go:1263-1264)."""
    lease = _make_b64_id(b"lease-empq-00001")
    la_a = "gwa-" + lease + _make_b64_id(b"rand-empq-000001")
    la_b = "gwa-" + lease + _make_b64_id(b"rand-empq-000002")
    eol = "2026-12-28T12:00:00Z"
    expiry = "2026-12-28T10:00:00Z"
    env_a = _make_envelope(la_a, "ws-empq", lease, eol, admission=_row_admission("row-a", "ws-empq"))
    env_b = _make_envelope(la_b, "ws-empq", lease, eol, admission=_row_admission("row-b", "ws-empq"))
    comp_file = tmp_path / "comp.json"
    comp_file.write_text(_comparison_json(["row-a", "row-b"]), encoding="utf-8")
    apart_file = tmp_path / "apart.txt"
    apart_file.write_text("row-a\nrow-b\n", encoding="utf-8")
    a_file = tmp_path / "auths.json"
    w_file = tmp_path / "winners.json"

    def run_case(auth_rows: list[list[Any]], win_rows: list[list[Any]]) -> tuple[int, str, str]:
        a_file.write_text(_result_set(close_off.APART_AUTH_COLUMNS, auth_rows), encoding="utf-8")
        w_file.write_text(_result_set(close_off.APART_WINNER_COLUMNS, win_rows), encoding="utf-8")
        code = close_off.main([
            "heartbeat-apart",
            "--start", _DEFAULT_COMP_START,
            "--end", _DEFAULT_COMP_END,
            "--comparison", str(comp_file),
            "--apart", str(apart_file),
            "--auths", str(a_file),
            "--winners", str(w_file),
        ])
        cap = capsys.readouterr()
        return code, cap.out, cap.err

    auth_open_2 = [
        _auth_row("row-a", "ws-empq", lease, env_a, eol, "open", None, expiry, None, "2"),
        _auth_row("row-b", "ws-empq", lease, env_b, eol, "open", None, expiry, None, "2"),
    ]
    auth_open_3 = [
        _auth_row("row-a", "ws-empq", lease, env_a, eol, "open", None, expiry, None, "3"),
        _auth_row("row-b", "ws-empq", lease, env_b, eol, "open", None, expiry, None, "3"),
    ]
    settle_a_o1 = {"a": la_a, "kind": "settle", "charge": 10, "record_id": "o1", "work": _settle_work()}
    settle_a_o2 = {"a": la_a, "kind": "settle", "charge": 10, "record_id": "o2", "work": _settle_work()}
    refund_b_o2 = {"a": la_b, "kind": "refund", "charge": 0, "record_id": "o2", "work": _disp_work()}
    refund_b_o3 = {"a": la_b, "kind": "refund", "charge": 0, "record_id": "o3", "work": _disp_work()}
    adopted_a = {"a": la_a, "kind": "settle", "charge": 10, "record_id": "settle-0123456789abcdef0123456789abcdef", "work": _settle_work()}

    # 1. Open lease: empty pack 1 followed by o1 in pack 2 is refused in
    # read_apart_winners, CLI, and direct close_heartbeat_apart, while o2 passes.
    empty_then_o1 = [
        _pack_row("ws-empq", lease, "open", None, expiry, None, "2", "2", "1", "0", _pack_bytes([]), "2026-12-28T11:59:00Z"),
        _pack_row("ws-empq", lease, "open", None, expiry, None, "2", "2", "2", "2", _pack_bytes([settle_a_o1, refund_b_o2]), "2026-12-28T12:05:00Z"),
    ]
    with pytest.raises(close_off.Refused, match="strictly increase with commit_version"):
        close_off.read_apart_winners([("winners", _result_set(close_off.APART_WINNER_COLUMNS, empty_then_o1))])
    code, _, err = run_case(auth_open_2, empty_then_o1)
    assert code == 2 and "strictly increase with commit_version" in err

    auths_direct = close_off.read_apart_auths([("auths", _result_set(close_off.APART_AUTH_COLUMNS, auth_open_2))])
    done_ts = close_off._moment("2026-12-28T12:05:00Z")
    with pytest.raises(close_off.Refused, match="strictly increase with commit_version"):
        close_off.close_heartbeat_apart(
            ["row-a", "row-b"],
            auths_direct,
            {
                ("ws-empq", lease): {
                    "state": "open", "close_kind": None, "expiry": close_off._moment(expiry),
                    "closed_at": None, "lease_commit_version": 2, "holds_listed_seq": None, "pack_count": 2,
                }
            },
            {
                ("ws-empq", lease, la_a): {2: ({**settle_a_o1, "from_drain": False, "work": json.dumps(_settle_work(), separators=(",", ":")).encode("utf-8")}, done_ts)},
                ("ws-empq", lease, la_b): {2: ({**refund_b_o2, "from_drain": False, "work": json.dumps(_disp_work(), separators=(",", ":")).encode("utf-8")}, done_ts)},
            },
            {},
        )

    code, out_text, err = run_case(
        auth_open_2,
        [
            _pack_row("ws-empq", lease, "open", None, expiry, None, "2", "2", "1", "0", _pack_bytes([]), "2026-12-28T11:59:00Z"),
            _pack_row("ws-empq", lease, "open", None, expiry, None, "2", "2", "2", "2", _pack_bytes([settle_a_o2, refund_b_o3]), "2026-12-28T12:05:00Z"),
        ],
    )
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 2

    # 2. Open lease: o1 in pack 1, empty pack 2, then o2 in pack 3 is refused,
    # while o3 in pack 3 passes.
    code, _, err = run_case(
        auth_open_3,
        [
            _pack_row("ws-empq", lease, "open", None, expiry, None, "3", "3", "1", "1", _pack_bytes([settle_a_o1]), "2026-12-28T11:58:00Z"),
            _pack_row("ws-empq", lease, "open", None, expiry, None, "3", "3", "2", "0", _pack_bytes([]), "2026-12-28T11:59:00Z"),
            _pack_row("ws-empq", lease, "open", None, expiry, None, "3", "3", "3", "1", _pack_bytes([refund_b_o2]), "2026-12-28T12:05:00Z"),
        ],
    )
    assert code == 2 and "strictly increase with commit_version" in err

    code, out_text, err = run_case(
        auth_open_3,
        [
            _pack_row("ws-empq", lease, "open", None, expiry, None, "3", "3", "1", "1", _pack_bytes([settle_a_o1]), "2026-12-28T11:58:00Z"),
            _pack_row("ws-empq", lease, "open", None, expiry, None, "3", "3", "2", "0", _pack_bytes([]), "2026-12-28T11:59:00Z"),
            _pack_row("ws-empq", lease, "open", None, expiry, None, "3", "3", "3", "1", _pack_bytes([refund_b_o3]), "2026-12-28T12:05:00Z"),
        ],
    )
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 2

    # 3. Open lease: empty pack 1 followed by adopted_a in pack 2 consumes seqs
    # 1 and 2, so o2 in pack 3 is refused while o3 passes.
    code, _, err = run_case(
        auth_open_3,
        [
            _pack_row("ws-empq", lease, "open", None, expiry, None, "3", "3", "1", "0", _pack_bytes([]), "2026-12-28T11:58:00Z"),
            _pack_row("ws-empq", lease, "open", None, expiry, None, "3", "3", "2", "1", _pack_bytes([adopted_a]), "2026-12-28T11:59:00Z"),
            _pack_row("ws-empq", lease, "open", None, expiry, None, "3", "3", "3", "1", _pack_bytes([refund_b_o2]), "2026-12-28T12:05:00Z"),
        ],
    )
    assert code == 2 and "strictly increase with commit_version" in err

    # 4. Control: empty pack 1 carrying heartbeat snap=1 followed by owner reap
    # o2 (snap=1) and o3 in pack 2 passes.
    reap_a_o2 = _owner_reap_winner(
        la_a, charge=100, estimate=1000, record_id="o2", snap=1, counts=_SAMPLE_COUNTS, endpoint="anthropic/test",
    )
    expiry_reap = "2026-12-28T11:50:00Z"
    code, out_text, err = run_case(
        [
            _auth_row("row-a", "ws-empq", lease, env_a, eol, "open", None, expiry_reap, None, "2"),
            _auth_row("row-b", "ws-empq", lease, env_b, eol, "open", None, expiry_reap, None, "2"),
        ],
        [
            _pack_row("ws-empq", lease, "open", None, expiry_reap, None, "2", "2", "1", "0", _pack_bytes([]), "2026-12-28T11:58:00Z"),
            _pack_row("ws-empq", lease, "open", None, expiry_reap, None, "2", "2", "2", "2", _pack_bytes([reap_a_o2, refund_b_o3]), "2026-12-28T12:05:00Z"),
        ],
    )
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 2

    # 5. Draining lease: empty pack 1 before owner winner o1 in pack 2 is
    # refused, and an empty pack after a drain-winner pack is refused.
    drain_b = {
        "a": la_b, "kind": "refund", "charge": 0, "from_drain": True,
        "record_id": "refund-fedcba9876543210fedcba9876543210", "work": _drain_refund_work(),
    }
    auth_dr_3 = [
        _auth_row("row-a", "ws-empq", lease, env_a, eol, "draining", None, expiry, None, "3"),
        _auth_row("row-b", "ws-empq", lease, env_b, eol, "draining", None, expiry, None, "3"),
    ]
    code, _, err = run_case(
        auth_dr_3,
        [
            _pack_row("ws-empq", lease, "draining", None, expiry, None, "3", "3", "1", "0", _pack_bytes([]), "2026-12-28T10:30:00Z"),
            _pack_row("ws-empq", lease, "draining", None, expiry, None, "3", "3", "2", "1", _pack_bytes([settle_a_o1]), "2026-12-28T10:31:00Z"),
            _pack_row("ws-empq", lease, "draining", None, expiry, None, "3", "3", "3", "1", _pack_bytes([drain_b]), "2026-12-28T12:05:00Z"),
        ],
    )
    assert code == 2 and "strictly increase with commit_version" in err

    drain_a = {
        "a": la_a, "kind": "settle", "charge": 10, "from_drain": True,
        "record_id": "settle-0123456789abcdef0123456789abcdef", "work": _drain_settle_work(),
    }
    empty_after_drain_rows = [
        _pack_row("ws-empq", lease, "draining", None, expiry, None, "3", "3", "1", "0", _pack_bytes([]), "2026-12-28T10:30:00Z"),
        _pack_row("ws-empq", lease, "draining", None, expiry, None, "3", "3", "2", "2", _pack_bytes([drain_a, drain_b]), "2026-12-28T12:05:00Z"),
        _pack_row("ws-empq", lease, "draining", None, expiry, None, "3", "3", "3", "0", _pack_bytes([]), "2026-12-28T12:06:00Z"),
    ]
    with pytest.raises(close_off.Refused, match="empty pack cannot appear after a drain-winner pack"):
        close_off.read_apart_winners([("winners", _result_set(close_off.APART_WINNER_COLUMNS, empty_after_drain_rows))])
    code, _, err = run_case(auth_dr_3, empty_after_drain_rows)
    assert code == 2 and "empty pack cannot appear after a drain-winner pack" in err


def test_heartbeat_apart_and_comparison_day_agree_on_fractional_window_boundaries(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Both comparison_day.py and close_off.py refuse window boundaries finer
    than whole milliseconds with the same error message, and accept matching
    whole-millisecond fractional boundaries end to end."""
    assert close_off.BOUNDARY_PRECISION_ERROR == comparison_day.BOUNDARY_PRECISION_ERROR
    msg = close_off.BOUNDARY_PRECISION_ERROR

    start_ms = comparison_day.milliseconds("2026-12-28T10:30:00.123Z")
    end_ms = comparison_day.milliseconds("2026-12-28T16:30:00.456Z")
    hour = "2026-12-28T11"
    hour_ms = comparison_day.milliseconds(f"{hour}:00:00Z")
    t0 = '{"arrived":50,"heartbeat_marked":50}'
    t1 = '{"arrived":1060,"heartbeat_marked":1050,"same":10}'
    lines = [
        f"inst-1 {comparison_day._iso_ms(start_ms - 60_000)} INFO trusted_router.services.shape_counts metric=heartbeat_rules process=a1 last=0 at_ms={start_ms - 60_000} totals={t0}\n",
        f"inst-1 {comparison_day._iso_ms(start_ms + 60_000)} INFO trusted_router.services.shape_counts metric=heartbeat_rules process=a1 last=0 at_ms={start_ms + 60_000} totals={t0}\n",
    ]
    for at in range(start_ms + 5 * 60_000, end_ms, 5 * 60_000):
        if at < hour_ms:
            lines.append(f"inst-1 {comparison_day._iso_ms(at)} INFO trusted_router.services.shape_counts metric=heartbeat_rules process=a1 last=0 at_ms={at} totals={t0}\n")
        else:
            lines.append(
                f"inst-1 {comparison_day._iso_ms(at)} INFO trusted_router.services.shape_counts metric=heartbeat_rules process=a1 last=0 at_ms={at} totals={t1} "
                f'held_back={{"same@{hour}":10}}\n'
            )
    lines.extend(
        f"inst-1 {comparison_day._iso_ms(after)} INFO trusted_router.services.shape_counts metric=heartbeat_rules process=a1 last=0 at_ms={after} totals={t1} "
        f'held_back={{"same@{hour}":10}}\n'
        for after in (end_ms + 60_000, end_ms + 11 * 60_000)
    )
    log_f = tmp_path / "size.log"
    served_f = tmp_path / "size.served"
    apart_f = tmp_path / "size.apart"
    comp_f = tmp_path / "size.comp.json"
    log_f.write_text("".join(lines), encoding="utf-8")
    served_f.write_text(f"inst-1 {comparison_day._iso_ms(start_ms + 5 * 60_000)}\n", encoding="utf-8")

    # 1. Sub-millisecond boundaries are refused by both readers with the same message.
    for bad_start, bad_end in (
        ("2026-12-28T10:30:00Z", "2026-12-28T16:30:00.123456Z"),
        ("2026-12-28T10:30:00.1234Z", "2026-12-28T16:30:00Z"),
        ("2026-12-28T10:30:00Z", "2026-12-28T16:30:00.000000001Z"),
    ):
        with pytest.raises(SystemExit) as comp_exit:
            comparison_day.main([
                "--of", "heartbeat", "--size",
                "--start", bad_start, "--end", bad_end,
                "--served", str(served_f), "--apart", str(apart_f), str(log_f),
            ])
        assert comp_exit.value.code == 2
        assert msg in capsys.readouterr().err

        comp_f.write_text(_comparison_json([], start="2026-12-28T10:30:00Z", end="2026-12-28T16:30:00.123Z"), encoding="utf-8")
        apart_f.write_text("", encoding="utf-8")
        code = close_off.main([
            "heartbeat-apart",
            "--start", bad_start, "--end", bad_end,
            "--comparison", str(comp_f), "--apart", str(apart_f),
        ])
        assert code == 2
        assert msg in capsys.readouterr().err

    # 2. A comparison JSON carrying a sub-millisecond boundary is also refused.
    with pytest.raises(close_off.Refused, match=re.escape(msg)):
        close_off.read_heartbeat_comparison(
            _comparison_json([], start="2026-12-28T10:30:00Z", end="2026-12-28T16:30:00.123456Z")
        )

    # 3. Controls: whole-millisecond boundaries (including trailing zeros) pass
    # both readers with the identical arguments.
    for ok_start, ok_end in (
        ("2026-12-28T10:30:00.123Z", "2026-12-28T16:30:00.456Z"),
        ("2026-12-28T10:30:00.123000Z", "2026-12-28T16:30:00.456000Z"),
    ):
        assert (
            comparison_day.main([
                "--of", "heartbeat", "--size",
                "--start", ok_start, "--end", ok_end,
                "--served", str(served_f), "--apart", str(apart_f), str(log_f),
            ])
            == 0
        )
        comp_f.write_text(capsys.readouterr().out, encoding="utf-8")
        assert (
            close_off.main([
                "heartbeat-apart",
                "--start", ok_start, "--end", ok_end,
                "--comparison", str(comp_f), "--apart", str(apart_f),
            ])
            == 0
        )
        out = json.loads(capsys.readouterr().out)
        assert out["start"] == "2026-12-28T10:30:00.123Z"
        assert out["end"] == "2026-12-28T16:30:00.456Z"


def test_heartbeat_apart_refuses_escaped_timestamps_in_completed_work(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Go time.Time.UnmarshalJSON parses the raw bytes inside quotes without
    unescaping, so any JSON escape in began or acked makes a completed pack
    unreadable before MarkPackDone (src/time/time.go:1604-1615,
    auditor/pending.go:530-566)."""
    lease = _make_b64_id(b"lease-esct-00001")
    la = "gwa-" + lease + _make_b64_id(b"rand-esct-000001")
    la_other = "gwa-" + lease + _make_b64_id(b"rand-esct-000002")
    eol = "2026-12-28T12:00:00Z"
    expiry = "2026-12-28T10:00:00Z"
    env = _make_envelope(la, "ws-esct", lease, eol, admission=_row_admission("row-1", "ws-esct"))
    comp_file = tmp_path / "comp.json"
    comp_file.write_text(_comparison_json(["row-1"]), encoding="utf-8")
    apart_file = tmp_path / "apart.txt"
    apart_file.write_text("row-1\n", encoding="utf-8")
    a_file = tmp_path / "auths.json"
    w_file = tmp_path / "winners.json"

    def run_case(auth_row: list[Any], win_rows: list[list[Any]]) -> tuple[int, str, str]:
        a_file.write_text(_result_set(close_off.APART_AUTH_COLUMNS, [auth_row]), encoding="utf-8")
        w_file.write_text(_result_set(close_off.APART_WINNER_COLUMNS, win_rows), encoding="utf-8")
        code = close_off.main([
            "heartbeat-apart",
            "--start", _DEFAULT_COMP_START,
            "--end", _DEFAULT_COMP_END,
            "--comparison", str(comp_file),
            "--apart", str(apart_file),
            "--auths", str(a_file),
            "--winners", str(w_file),
        ])
        cap = capsys.readouterr()
        return code, cap.out, cap.err

    typed_settle = {
        "a": la,
        "kind": "settle",
        "charge": 10,
        "record_id": "o1",
        "work": {
            **_settle_work(),
            "origin": "sync",
            "began": "2026-12-28T09:50:00.123456789Z",
            "acked": "2026-12-28T09:50:00.25Z",
        },
    }
    raw_valid = _pack_bytes([typed_settle])
    auth_open_1 = _auth_row("row-1", "ws-esct", lease, env, eol, "open", None, expiry, None, "1")

    # 1. Replacing Z with \u005a in began or acked, or 2 with \u0032 in began,
    # produces valid JSON that Go time.Time.UnmarshalJSON refuses.
    escaped_packs = [
        ("began_u005a", raw_valid.replace(b'123456789Z"', b'123456789\\u005a"')),
        ("acked_u005a", raw_valid.replace(b'25Z"', b'25\\u005a"')),
        ("began_u0032", raw_valid.replace(b'"began":"2026-', b'"began":"\\u0032026-')),
    ]
    for label, escaped_raw in escaped_packs:
        assert escaped_raw != raw_valid, label
        rows = [_pack_row("ws-esct", lease, "open", None, expiry, None, "1", "1", "1", "1", escaped_raw, "2026-12-28T12:05:00Z")]
        with pytest.raises(close_off.Refused, match="valid version-1 pending work"):
            close_off.read_apart_winners([("winners", _result_set(close_off.APART_WINNER_COLUMNS, rows))])
        code, _, err = run_case(auth_open_1, rows)
        assert code == 2 and "valid version-1 pending work" in err, (label, code, err)

    # Direct close_heartbeat_apart call also refuses escaped work bytes.
    auths_direct = close_off.read_apart_auths([("auths", _result_set(close_off.APART_AUTH_COLUMNS, [auth_open_1]))])
    escaped_work = json.dumps(typed_settle["work"], separators=(",", ":")).encode("utf-8").replace(
        b'123456789Z"', b'123456789\\u005a"'
    )
    with pytest.raises(close_off.Refused, match="valid version-1 pending work"):
        close_off.close_heartbeat_apart(
            ["row-1"],
            auths_direct,
            {
                ("ws-esct", lease): {
                    "state": "open", "close_kind": None, "expiry": close_off._moment(expiry),
                    "closed_at": None, "lease_commit_version": 1, "holds_listed_seq": None,
                    "boundary_seq": None, "gap_seq": None, "pack_count": 1,
                    "open_holds": frozenset(), "drain_auths": frozenset(),
                }
            },
            {("ws-esct", lease, la): {1: ({**typed_settle, "from_drain": False, "work": escaped_work}, close_off._moment("2026-12-28T12:05:00Z"))}},
            {},
        )

    # 2. An unrelated completed winner with escaped began is refused, while the
    # same pack with work_done_at=NULL (pending) is allowed.
    other_escaped = _pack_bytes([{**typed_settle, "a": la_other, "record_id": "o2"}]).replace(
        b'123456789Z"', b'123456789\\u005a"'
    )
    auth_open_2 = _auth_row("row-1", "ws-esct", lease, env, eol, "open", None, expiry, None, "2")
    code, _, err = run_case(
        auth_open_2,
        [
            _pack_row("ws-esct", lease, "open", None, expiry, None, "2", "2", "1", "1", raw_valid, "2026-12-28T12:05:00Z"),
            _pack_row("ws-esct", lease, "open", None, expiry, None, "2", "2", "2", "1", other_escaped, "2026-12-28T12:06:00Z"),
        ],
    )
    assert code == 2 and "valid version-1 pending work" in err

    code, out_text, err = run_case(
        auth_open_2,
        [
            _pack_row("ws-esct", lease, "open", None, expiry, None, "2", "2", "1", "1", raw_valid, "2026-12-28T12:05:00Z"),
            _pack_row("ws-esct", lease, "open", None, expiry, None, "2", "2", "2", "1", other_escaped, None),
        ],
    )
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 1

    # 3. Control: unescaped timestamps pass.
    code, out_text, err = run_case(
        auth_open_1,
        [_pack_row("ws-esct", lease, "open", None, expiry, None, "1", "1", "1", "1", raw_valid, "2026-12-28T12:05:00Z")],
    )
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 1


def test_heartbeat_apart_requires_owner_reap_issuance_before_lease_expiry(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """An owner stream reap cannot be issued before admission + 2h + Skew and
    must be issued strictly before lease expiry - Skew (owner/owner.go:163-178,
    605-607, owner/adopt.go:376-383, owner/requests.go:650,764), checked against
    the latest lease expiry while allowing completion after expiry."""
    lease = _make_b64_id(b"lease-rexp-00001")
    la = "gwa-" + lease + _make_b64_id(b"rand-rexp-000001")
    eol = "2026-12-28T12:00:00Z"
    env = _make_envelope(la, "ws-rexp", lease, eol, admission=_row_admission("row-1", "ws-rexp"))
    comp_file = tmp_path / "comp.json"
    comp_file.write_text(_comparison_json(["row-1"]), encoding="utf-8")
    apart_file = tmp_path / "apart.txt"
    apart_file.write_text("row-1\n", encoding="utf-8")
    a_file = tmp_path / "auths.json"
    w_file = tmp_path / "winners.json"

    def run_case(auth_row: list[Any], win_rows: list[list[Any]]) -> tuple[int, str, str]:
        a_file.write_text(_result_set(close_off.APART_AUTH_COLUMNS, [auth_row]), encoding="utf-8")
        w_file.write_text(_result_set(close_off.APART_WINNER_COLUMNS, win_rows), encoding="utf-8")
        code = close_off.main([
            "heartbeat-apart",
            "--start", _DEFAULT_COMP_START,
            "--end", _DEFAULT_COMP_END,
            "--comparison", str(comp_file),
            "--apart", str(apart_file),
            "--auths", str(a_file),
            "--winners", str(w_file),
        ])
        cap = capsys.readouterr()
        return code, cap.out, cap.err

    owner_reap = _owner_reap_winner(
        la, charge=100, estimate=1000, record_id="o5", snap=4, counts=_SAMPLE_COUNTS, endpoint="anthropic/test",
    )

    # 1. With noon eol, earliest owner issuance is 11:40:02 and latest cutoff is
    # expiry - 2s, so expiry 10:00:00 and exact boundary 11:40:04.000000000 fail.
    for bad_expiry in ("2026-12-28T10:00:00Z", "2026-12-28T11:40:04.000000000Z"):
        code, _, err = run_case(
            _auth_row("row-1", "ws-rexp", lease, env, eol, "open", None, bad_expiry, None, "1"),
            [_pack_row("ws-rexp", lease, "open", None, bad_expiry, None, "1", "1", "1", "1", _pack_bytes([owner_reap]), "2026-12-28T11:40:00Z")],
        )
        assert code == 2 and "cannot be issued before lease expiry cutoff" in err, (bad_expiry, code, err)

    # 2. One nanosecond past the issuance cutoff passes, and a lease seen open
    # at 10:00 in auths that renewed to 11:41 before the winners read passes
    # even when work_done_at (11:45) follows expiry.
    ok_boundary_exp = "2026-12-28T11:40:04.000000001Z"
    code, out_text, err = run_case(
        _auth_row("row-1", "ws-rexp", lease, env, eol, "open", None, ok_boundary_exp, None, "1"),
        [_pack_row("ws-rexp", lease, "open", None, ok_boundary_exp, None, "1", "1", "1", "1", _pack_bytes([owner_reap]), "2026-12-28T11:40:00Z")],
    )
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 1

    code, out_text, err = run_case(
        _auth_row("row-1", "ws-rexp", lease, env, eol, "open", None, "2026-12-28T10:00:00Z", None, "0"),
        [_pack_row("ws-rexp", lease, "draining", None, "2026-12-28T11:41:00Z", None, "1", "1", "1", "1", _pack_bytes([owner_reap]), "2026-12-28T11:45:00Z")],
    )
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 1

    # 3. Control: a drain snapshot reap is issued by the auditor after expiry,
    # so 10:00 expiry with 11:40 completion still passes.
    drain_snap_w, drain_snap_money = _drain_reap_winner(
        la, charge=100, estimate=1000, snap=4, counts=_SAMPLE_COUNTS, endpoint="openai/stream",
    )
    code, out_text, err = run_case(
        _auth_row("row-1", "ws-rexp", lease, env, eol, "draining", None, "2026-12-28T10:00:00Z", None, "2"),
        [
            _pack_row("ws-rexp", lease, "draining", None, "2026-12-28T10:00:00Z", None, "2", "2", "1", "0", _pack_bytes([]), "2026-12-28T10:30:00Z", drain_auth_count="1"),
            _pack_row("ws-rexp", lease, "draining", None, "2026-12-28T10:00:00Z", None, "2", "2", "2", "1", _pack_bytes([drain_snap_w]), "2026-12-28T11:40:00Z", drain_auth_count="1"),
            _drain_reap_row("ws-rexp", lease, la, charge="100", estimate="1000", door_raise="0", money=drain_snap_money, snapshot_owner_seq="4"),
            _drain_auth_row("ws-rexp", lease, la),
        ],
    )
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 1


def test_heartbeat_apart_applies_reap_floor_to_auditor_closure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """An auditor-closed listed lease cannot close before a winning drain reap
    could be appended and committed (owner/handoff.go:165-166,
    store/reap.go:133-139, store/close.go:73-86), while work_done_at may
    legitimately follow closed_at."""
    lease = _make_b64_id(b"lease-rcls-00001")
    la_a = "gwa-" + lease + _make_b64_id(b"rand-rcls-000001")
    la_b = "gwa-" + lease + _make_b64_id(b"rand-rcls-000002")
    eol = "2026-12-28T12:00:00Z"
    expiry = "2026-12-28T10:00:00Z"
    env_a = _make_envelope(la_a, "ws-rcls", lease, eol, admission=_row_admission("row-a", "ws-rcls"))
    env_b = _make_envelope(la_b, "ws-rcls", lease, eol, admission=_row_admission("row-b", "ws-rcls"))
    comp_file = tmp_path / "comp.json"
    comp_file.write_text(_comparison_json(["row-a", "row-b"]), encoding="utf-8")
    apart_file = tmp_path / "apart.txt"
    apart_file.write_text("row-a\nrow-b\n", encoding="utf-8")
    a_file = tmp_path / "auths.json"
    w_file = tmp_path / "winners.json"

    def run_case(auth_rows: list[list[Any]], win_rows: list[list[Any]]) -> tuple[int, str, str]:
        a_file.write_text(_result_set(close_off.APART_AUTH_COLUMNS, auth_rows), encoding="utf-8")
        w_file.write_text(_result_set(close_off.APART_WINNER_COLUMNS, win_rows), encoding="utf-8")
        code = close_off.main([
            "heartbeat-apart",
            "--start", _DEFAULT_COMP_START,
            "--end", _DEFAULT_COMP_END,
            "--comparison", str(comp_file),
            "--apart", str(apart_file),
            "--auths", str(a_file),
            "--winners", str(w_file),
        ])
        cap = capsys.readouterr()
        return code, cap.out, cap.err

    settle_o3 = {"a": la_a, "kind": "settle", "charge": 10, "record_id": "o3", "work": _settle_work()}
    zero_b, zero_b_money = _drain_reap_winner(la_b, charge=0, estimate=1000)
    zero_b_row = _drain_reap_row("ws-rcls", lease, la_b, money=zero_b_money)

    # 1. Drain zero reap cannot allow auditor closure at 11:00 or 12:00:57.999999999,
    # even when work_done_at is 12:05 (or still pending), while 12:00:58 with
    # work_done_at=12:05 passes.
    for bad_closed in ("2026-12-28T11:00:00Z", "2026-12-28T12:00:57.999999999Z"):
        for done_b in ("2026-12-28T12:05:00Z", None):
            code, _, err = run_case(
                [
                    _auth_row("row-a", "ws-rcls", lease, env_a, eol, "closed", "auditor", expiry, bad_closed, "3"),
                    _auth_row("row-b", "ws-rcls", lease, env_b, eol, "closed", "auditor", expiry, bad_closed, "3"),
                ],
                [
                    _pack_row("ws-rcls", lease, "closed", "auditor", expiry, bad_closed, "3", "2", "1", "1", _pack_bytes([settle_o3]), "2026-12-28T10:30:00Z", holds_listed_seq="5", drain_auth_count="1"),
                    _pack_row("ws-rcls", lease, "closed", "auditor", expiry, bad_closed, "3", "2", "2", "1", _pack_bytes([zero_b]), done_b, holds_listed_seq="5", drain_auth_count="1"),
                    zero_b_row,
                    _drain_auth_row("ws-rcls", lease, la_b),
                ],
            )
            assert code == 2 and "closed before a winning drain zero reap was due" in err, (bad_closed, done_b, code, err)

    ok_zero_closed = "2026-12-28T12:00:58.000000000Z"
    code, out_text, err = run_case(
        [
            _auth_row("row-a", "ws-rcls", lease, env_a, eol, "closed", "auditor", expiry, ok_zero_closed, "3"),
            _auth_row("row-b", "ws-rcls", lease, env_b, eol, "closed", "auditor", expiry, ok_zero_closed, "3"),
        ],
        [
            _pack_row("ws-rcls", lease, "closed", "auditor", expiry, ok_zero_closed, "3", "2", "1", "1", _pack_bytes([settle_o3]), "2026-12-28T10:30:00Z", holds_listed_seq="5", drain_auth_count="1"),
            _pack_row("ws-rcls", lease, "closed", "auditor", expiry, ok_zero_closed, "3", "2", "2", "1", _pack_bytes([zero_b]), "2026-12-28T12:05:00Z", holds_listed_seq="5", drain_auth_count="1"),
            zero_b_row,
            _drain_auth_row("ws-rcls", lease, la_b),
        ],
    )
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 2

    # 2. Drain snapshot reap cannot allow auditor closure before 11:40, while
    # 11:40 closure with work_done_at=12:05 passes.
    snap_b, snap_b_money = _drain_reap_winner(
        la_b, charge=100, estimate=1000, snap=2, counts=_SAMPLE_COUNTS, endpoint="openai/stream",
    )
    snap_b_row = _drain_reap_row(
        "ws-rcls", lease, la_b, charge="100", estimate="1000", door_raise="0", money=snap_b_money, snapshot_owner_seq="2",
    )
    for bad_snap_closed in ("2026-12-28T11:00:00Z", "2026-12-28T11:39:59.999999999Z"):
        for done_b in ("2026-12-28T12:05:00Z", None):
            code, _, err = run_case(
                [
                    _auth_row("row-a", "ws-rcls", lease, env_a, eol, "closed", "auditor", expiry, bad_snap_closed, "3"),
                    _auth_row("row-b", "ws-rcls", lease, env_b, eol, "closed", "auditor", expiry, bad_snap_closed, "3"),
                ],
                [
                    _pack_row("ws-rcls", lease, "closed", "auditor", expiry, bad_snap_closed, "3", "2", "1", "1", _pack_bytes([settle_o3]), "2026-12-28T10:30:00Z", holds_listed_seq="5", drain_auth_count="1"),
                    _pack_row("ws-rcls", lease, "closed", "auditor", expiry, bad_snap_closed, "3", "2", "2", "1", _pack_bytes([snap_b]), done_b, holds_listed_seq="5", drain_auth_count="1"),
                    snap_b_row,
                    _drain_auth_row("ws-rcls", lease, la_b),
                ],
            )
            assert code == 2 and "closed before a winning snapshot reap was due" in err, (bad_snap_closed, done_b, code, err)

    ok_snap_closed = "2026-12-28T11:40:00.000000000Z"
    code, out_text, err = run_case(
        [
            _auth_row("row-a", "ws-rcls", lease, env_a, eol, "closed", "auditor", expiry, ok_snap_closed, "3"),
            _auth_row("row-b", "ws-rcls", lease, env_b, eol, "closed", "auditor", expiry, ok_snap_closed, "3"),
        ],
        [
            _pack_row("ws-rcls", lease, "closed", "auditor", expiry, ok_snap_closed, "3", "2", "1", "1", _pack_bytes([settle_o3]), "2026-12-28T10:30:00Z", holds_listed_seq="5", drain_auth_count="1"),
            _pack_row("ws-rcls", lease, "closed", "auditor", expiry, ok_snap_closed, "3", "2", "2", "1", _pack_bytes([snap_b]), "2026-12-28T12:05:00Z", holds_listed_seq="5", drain_auth_count="1"),
            snap_b_row,
            _drain_auth_row("ws-rcls", lease, la_b),
        ],
    )
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 2


def test_heartbeat_apart_enforces_owner_release_floor_and_expiry_cutoff(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Gateway admissions never send OpenHeartbeat (fastpath_frontdoor.py:465-474,
    edge/decide_path.go:613-614), so owner/adopt.go:141-156,247-248 releases
    only at end_of_life + Grace (12:00:58 allowing Skew) and requires lease
    expiry strictly past end_of_life + Grace + Skew (12:01:02)."""
    lease = _make_b64_id(b"lease-relf-00001")
    la = "gwa-" + lease + _make_b64_id(b"rand-relf-000001")
    eol = "2026-12-28T12:00:00Z"
    expiry = "2026-12-28T12:05:00Z"
    env = _make_envelope(la, "ws-relf", lease, eol, admission=_row_admission("row-1", "ws-relf"))
    comp_file = tmp_path / "comp.json"
    comp_file.write_text(_comparison_json(["row-1"]), encoding="utf-8")
    apart_file = tmp_path / "apart.txt"
    apart_file.write_text("row-1\n", encoding="utf-8")
    a_file = tmp_path / "auths.json"
    w_file = tmp_path / "winners.json"

    def run_case(auth_row: list[Any], win_rows: list[list[Any]]) -> tuple[int, str, str]:
        a_file.write_text(_result_set(close_off.APART_AUTH_COLUMNS, [auth_row]), encoding="utf-8")
        w_file.write_text(_result_set(close_off.APART_WINNER_COLUMNS, win_rows), encoding="utf-8")
        code = close_off.main([
            "heartbeat-apart",
            "--start", _DEFAULT_COMP_START,
            "--end", _DEFAULT_COMP_END,
            "--comparison", str(comp_file),
            "--apart", str(apart_file),
            "--auths", str(a_file),
            "--winners", str(w_file),
        ])
        cap = capsys.readouterr()
        return code, cap.out, cap.err

    rel = {"a": la, "kind": "release", "charge": 0, "record_id": "o1", "work": _disp_work()}
    auth_open = _auth_row("row-1", "ws-relf", lease, env, eol, "open", None, expiry, None, "1")

    # 1. Noon eol means release is due only at noon + Grace (12:01:00), or
    # 12:00:58 allowing Skew: 09:40:10, 09:41:08, and 12:00:57.999999999 all
    # fail, while exact 12:00:58.000000000 passes.
    for bad_done in (
        "2026-12-28T09:40:10Z",
        "2026-12-28T09:41:08.000000000Z",
        "2026-12-28T12:00:57.999999999Z",
    ):
        code, _, err = run_case(
            auth_open,
            [_pack_row("ws-relf", lease, "open", None, expiry, None, "1", "1", "1", "1", _pack_bytes([rel]), bad_done)],
        )
        assert code == 2 and "end_of_life plus Grace minus Skew" in err, (bad_done, code, err)

    code, out_text, err = run_case(
        auth_open,
        [_pack_row("ws-relf", lease, "open", None, expiry, None, "1", "1", "1", "1", _pack_bytes([rel]), "2026-12-28T12:00:58.000000000Z")],
    )
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 1

    # 2. Release issuance requires lease expiry strictly past 12:01:02 (eol + Grace + Skew).
    for bad_exp in ("2026-12-28T10:00:00Z", "2026-12-28T12:01:02.000000000Z"):
        code, _, err = run_case(
            _auth_row("row-1", "ws-relf", lease, env, eol, "open", None, bad_exp, None, "1"),
            [_pack_row("ws-relf", lease, "open", None, bad_exp, None, "1", "1", "1", "1", _pack_bytes([rel]), "2026-12-28T12:05:00Z")],
        )
        assert code == 2 and "a release cannot be issued before lease expiry cutoff" in err, (bad_exp, code, err)

    ok_exp = "2026-12-28T12:01:02.000000001Z"
    code, out_text, err = run_case(
        _auth_row("row-1", "ws-relf", lease, env, eol, "open", None, ok_exp, None, "1"),
        [_pack_row("ws-relf", lease, "open", None, ok_exp, None, "1", "1", "1", "1", _pack_bytes([rel]), "2026-12-28T12:05:00Z")],
    )
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 1

    # 2b. A pending release on an auditor-closed lease that closed before
    # 12:00:58 is refused.
    code, _, err = run_case(
        _auth_row("row-1", "ws-relf", lease, env, eol, "closed", "auditor", "2026-12-28T10:00:00Z", "2026-12-28T10:05:00Z", "2"),
        [
            _pack_row("ws-relf", lease, "closed", "auditor", "2026-12-28T10:00:00Z", "2026-12-28T10:05:00Z", "2", "1", "1", "1", _pack_bytes([rel]), None, holds_listed_seq="2", boundary_seq="2"),
        ],
    )
    assert code == 2 and "auditor-closed lease closed before a winning release was due" in err

    # 3. Controls: owner settle and owner refund can finish at 09:40:10.
    for other_w in (
        {"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": _settle_work()},
        {"a": la, "kind": "refund", "charge": 0, "record_id": "o1", "work": _disp_work()},
    ):
        code, out_text, err = run_case(
            auth_open,
            [_pack_row("ws-relf", lease, "open", None, expiry, None, "1", "1", "1", "1", _pack_bytes([other_w]), "2026-12-28T09:40:10Z")],
        )
        assert code == 0 and err == "" and json.loads(out_text)["winners"] == 1


def test_heartbeat_apart_refuses_impossible_typed_winner_work(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Completed winning work must match Go's per-kind owner and drain
    invariants (owner/requests.go:676-685, record/record.go:296-341,462-493,
    auditor/member.go:427-463, store/drain.go:67-80) and envelope estimate."""
    lease = _make_b64_id(b"lease-tinv-00001")
    la = "gwa-" + lease + _make_b64_id(b"rand-tinv-000001")
    eol = "2026-12-28T12:00:00Z"
    expiry = "2026-12-28T10:00:00Z"
    expiry_reap = "2026-12-28T11:50:00Z"
    env = _make_envelope(la, "ws-tinv", lease, eol, estimate=1000, admission=_row_admission("row-1", "ws-tinv"))
    comp_file = tmp_path / "comp.json"
    comp_file.write_text(_comparison_json(["row-1"]), encoding="utf-8")
    apart_file = tmp_path / "apart.txt"
    apart_file.write_text("row-1\n", encoding="utf-8")
    a_file = tmp_path / "auths.json"
    w_file = tmp_path / "winners.json"

    def run_case(auth_row: list[Any], win_rows: list[list[Any]]) -> tuple[int, str, str]:
        a_file.write_text(_result_set(close_off.APART_AUTH_COLUMNS, [auth_row]), encoding="utf-8")
        w_file.write_text(_result_set(close_off.APART_WINNER_COLUMNS, win_rows), encoding="utf-8")
        code = close_off.main([
            "heartbeat-apart",
            "--start", _DEFAULT_COMP_START,
            "--end", _DEFAULT_COMP_END,
            "--comparison", str(comp_file),
            "--apart", str(apart_file),
            "--auths", str(a_file),
            "--winners", str(w_file),
        ])
        cap = capsys.readouterr()
        return code, cap.out, cap.err

    auth_open = _auth_row("row-1", "ws-tinv", lease, env, eol, "open", None, expiry, None, "1")
    auth_drain = _auth_row("row-1", "ws-tinv", lease, env, eol, "draining", None, expiry, None, "2")

    # 1. Envelope estimate mismatch on non-reap winners is refused.
    for label, winner_obj, is_drain in (
        ("owner_settle_est999", {"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": _settle_work(estimate=999)}, False),
        ("owner_refund_est999", {"a": la, "kind": "refund", "charge": 0, "record_id": "o1", "work": _disp_work(estimate=999)}, False),
        ("owner_release_est999", {"a": la, "kind": "release", "charge": 0, "record_id": "o1", "work": _disp_work(estimate=999)}, False),
        ("drain_settle_est999", {"a": la, "kind": "settle", "charge": 10, "from_drain": True, "record_id": _drain_settle_id(charge=10), "work": _drain_settle_work(estimate=999)}, True),
        ("drain_refund_est999", {"a": la, "kind": "refund", "charge": 0, "from_drain": True, "record_id": _drain_refund_id(), "work": _drain_refund_work(estimate=999)}, True),
    ):
        if is_drain:
            rows = [
                _pack_row("ws-tinv", lease, "draining", None, expiry, None, "2", "2", "1", "0", _pack_bytes([]), "2026-12-28T10:30:00Z", drain_auth_count="1"),
                _pack_row("ws-tinv", lease, "draining", None, expiry, None, "2", "2", "2", "1", _pack_bytes([winner_obj]), "2026-12-28T12:05:00Z", drain_auth_count="1"),
                _drain_auth_row("ws-tinv", lease, la),
            ]
            code, _, err = run_case(auth_drain, rows)
        else:
            rows = [_pack_row("ws-tinv", lease, "open", None, expiry, None, "1", "1", "1", "1", _pack_bytes([winner_obj]), "2026-12-28T12:05:00Z")]
            code, _, err = run_case(auth_open, rows)
        assert code == 2 and "estimate does not match envelope estimate" in err, (label, code, err)

    # 2. Per-kind work-shape violations on owner and drain winners are refused.
    bad_owner_cases: list[tuple[str, dict[str, Any]]] = [
        ("settle_missing_est", {"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": {"v": 1, "digest": _b64std(_SAMPLE_DIGEST)}}),
        ("settle_with_snap", {"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": {**_settle_work(), "snap": 1}}),
        ("settle_with_boot", {"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": {**_settle_work(), "boot": _b64std(_SAMPLE_BOOT)}}),
        ("settle_with_money", {"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": {**_settle_work(), "money": _b64std(b"{}")}}),
        ("settle_with_cause", {"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": {**_settle_work(), "cause": "past_cutoff"}}),
        ("settle_with_counts", {"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": {**_settle_work(), "counts": _SAMPLE_COUNTS}}),
        ("settle_with_endpoint", {"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": {**_settle_work(), "endpoint": "openai/test"}}),
        ("settle_with_unknown_key", {"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": {**_settle_work(), "extra": 1}}),
        ("settle_bad_origin", {"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": {**_settle_work(), "origin": "Bad-Origin"}}),
        ("settle_lone_began", {"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": {**_settle_work(), "began": "2026-12-28T12:00:00Z"}}),
        ("settle_lone_acked", {"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": {**_settle_work(), "acked": "2026-12-28T12:00:00Z"}}),
        ("settle_acked_before_began", {"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": {**_settle_work(), "began": "2026-12-28T12:00:01Z", "acked": "2026-12-28T12:00:00Z"}}),
        ("owner_refund_no_boot", {"a": la, "kind": "refund", "charge": 0, "record_id": "o1", "work": {"v": 1, "est": 1000}}),
        ("owner_refund_empty_boot", {"a": la, "kind": "refund", "charge": 0, "record_id": "o1", "work": {"v": 1, "est": 1000, "boot": ""}}),
        ("owner_refund_with_digest", {"a": la, "kind": "refund", "charge": 0, "record_id": "o1", "work": {**_disp_work(), "digest": _b64std(_SAMPLE_DIGEST)}}),
        ("owner_refund_with_snap", {"a": la, "kind": "refund", "charge": 0, "record_id": "o1", "work": {**_disp_work(), "snap": 1}}),
        ("owner_refund_with_money", {"a": la, "kind": "refund", "charge": 0, "record_id": "o1", "work": {**_disp_work(), "money": _b64std(b"{}")}}),
        ("owner_refund_with_origin", {"a": la, "kind": "refund", "charge": 0, "record_id": "o1", "work": {**_disp_work(), "origin": "sync"}}),
        ("owner_release_no_boot", {"a": la, "kind": "release", "charge": 0, "record_id": "o1", "work": {"v": 1, "est": 1000}}),
        ("owner_release_empty_boot", {"a": la, "kind": "release", "charge": 0, "record_id": "o1", "work": {"v": 1, "est": 1000, "boot": ""}}),
        ("owner_release_with_digest", {"a": la, "kind": "release", "charge": 0, "record_id": "o1", "work": {**_disp_work(), "digest": _b64std(_SAMPLE_DIGEST)}}),
        ("owner_release_with_money", {"a": la, "kind": "release", "charge": 0, "record_id": "o1", "work": {**_disp_work(), "money": _b64std(b"{}")}}),
    ]
    for label, bad_w in bad_owner_cases:
        rows = [_pack_row("ws-tinv", lease, "open", None, expiry, None, "1", "1", "1", "1", _pack_bytes([bad_w]), "2026-12-28T12:05:00Z")]
        with pytest.raises(close_off.Refused, match="valid version-1 pending work"):
            close_off.read_apart_winners([("winners", _result_set(close_off.APART_WINNER_COLUMNS, rows))])
        code, _, err = run_case(auth_open, rows)
        assert code == 2 and "valid version-1 pending work" in err, (label, code, err)

    bad_drain_cases: list[tuple[str, dict[str, Any]]] = [
        ("drain_settle_no_money_or_cause", {"a": la, "kind": "settle", "charge": 10, "from_drain": True, "record_id": _drain_settle_id(charge=10), "work": _settle_work()}),
        ("drain_settle_no_cause", {"a": la, "kind": "settle", "charge": 10, "from_drain": True, "record_id": _drain_settle_id(charge=10), "work": {**_settle_work(), "money": _b64std(b'{"cost":10}')}}),
        ("drain_settle_empty_money", {"a": la, "kind": "settle", "charge": 10, "from_drain": True, "record_id": _drain_settle_id(charge=10), "work": {**_settle_work(), "money": "", "cause": "past_cutoff"}}),
        ("drain_settle_with_boot", {"a": la, "kind": "settle", "charge": 10, "from_drain": True, "record_id": _drain_settle_id(charge=10), "work": {**_drain_settle_work(), "boot": _b64std(_SAMPLE_BOOT)}}),
        ("drain_settle_with_snap", {"a": la, "kind": "settle", "charge": 10, "from_drain": True, "record_id": _drain_settle_id(charge=10), "work": {**_drain_settle_work(), "snap": 1}}),
        ("drain_refund_no_money_or_cause", {"a": la, "kind": "refund", "charge": 0, "from_drain": True, "record_id": _drain_refund_id(), "work": _disp_work()}),
        ("drain_refund_empty_cause", {"a": la, "kind": "refund", "charge": 0, "from_drain": True, "record_id": _drain_refund_id(), "work": {**_drain_refund_work(), "cause": ""}}),
        ("drain_refund_empty_boot", {"a": la, "kind": "refund", "charge": 0, "from_drain": True, "record_id": _drain_refund_id(), "work": {**_drain_refund_work(), "boot": ""}}),
        ("drain_refund_with_digest", {"a": la, "kind": "refund", "charge": 0, "from_drain": True, "record_id": _drain_refund_id(), "work": {**_drain_refund_work(), "digest": _b64std(_SAMPLE_DIGEST)}}),
    ]
    for label, bad_w in bad_drain_cases:
        rows = [
            _pack_row("ws-tinv", lease, "draining", None, expiry, None, "2", "2", "1", "0", _pack_bytes([]), "2026-12-28T10:30:00Z", drain_auth_count="1"),
            _pack_row("ws-tinv", lease, "draining", None, expiry, None, "2", "2", "2", "1", _pack_bytes([bad_w]), "2026-12-28T12:05:00Z", drain_auth_count="1"),
            _drain_auth_row("ws-tinv", lease, la),
        ]
        with pytest.raises(close_off.Refused, match="valid version-1 pending work"):
            close_off.read_apart_winners([("winners", _result_set(close_off.APART_WINNER_COLUMNS, rows))])
        code, _, err = run_case(auth_drain, rows)
        assert code == 2 and "valid version-1 pending work" in err, (label, code, err)

    # 3. Owner reap carrying boot or settle origin fails as bad_reap.
    for extra_key, extra_val in (("boot", _b64std(_SAMPLE_BOOT)), ("origin", "sync")):
        bad_reap = _owner_reap_winner(la, charge=100, estimate=1000, record_id="o5", snap=2, counts=_SAMPLE_COUNTS, endpoint="anthropic/test")
        bad_reap["work"][extra_key] = extra_val
        code, out_text, _ = run_case(
            _auth_row("row-1", "ws-tinv", lease, env, eol, "open", None, expiry_reap, None, "1"),
            [_pack_row("ws-tinv", lease, "open", None, expiry_reap, None, "1", "1", "1", "1", _pack_bytes([bad_reap]), "2026-12-28T12:05:00Z")],
        )
        assert code == 1 and json.loads(out_text)["bad_reap"] == 1, (extra_key, code, out_text)

    # 4. Controls: valid drain settle and drain refund (both with and without boot) pass.
    for good_drain_w in (
        {"a": la, "kind": "settle", "charge": 10, "from_drain": True, "record_id": _drain_settle_id(charge=10), "work": _drain_settle_work()},
        {"a": la, "kind": "refund", "charge": 0, "from_drain": True, "record_id": _drain_refund_id(), "work": _drain_refund_work()},
        {"a": la, "kind": "refund", "charge": 0, "from_drain": True, "record_id": _drain_refund_id(), "work": _drain_refund_work(boot=_SAMPLE_BOOT)},
    ):
        code, out_text, err = run_case(
            auth_drain,
            [
                _pack_row("ws-tinv", lease, "draining", None, expiry, None, "2", "2", "1", "0", _pack_bytes([]), "2026-12-28T10:30:00Z", drain_auth_count="1"),
                _pack_row("ws-tinv", lease, "draining", None, expiry, None, "2", "2", "2", "1", _pack_bytes([good_drain_w]), "2026-12-28T12:05:00Z", drain_auth_count="1"),
                _drain_auth_row("ws-tinv", lease, la),
            ],
        )
        assert code == 0 and err == "" and json.loads(out_text)["winners"] == 1


def test_heartbeat_apart_refuses_present_hold_row_for_credited_winner_or_closed_lease(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Commit deletes tr_lease_hold for every stored winner (store/commit.go:623-626)
    and auditor closure requires zero rows in tr_lease_hold (store/close.go:73-86),
    so leaving a hold row present alongside a winner or closed lease is refused."""
    lease = _make_b64_id(b"lease-hold-00001")
    lease_other = _make_b64_id(b"lease-hold-00002")
    la = "gwa-" + lease + _make_b64_id(b"rand-hold-000001")
    la_other = "gwa-" + lease + _make_b64_id(b"rand-hold-000002")
    la_wrong_lease = "gwa-" + lease_other + _make_b64_id(b"rand-hold-000003")
    eol = "2026-12-28T12:00:00Z"
    expiry = "2026-12-28T10:00:00Z"
    closed_at = "2026-12-28T12:25:00Z"
    env = _make_envelope(la, "ws-hold", lease, eol, admission=_row_admission("row-1", "ws-hold"))
    comp_file = tmp_path / "comp.json"
    comp_file.write_text(_comparison_json(["row-1"]), encoding="utf-8")
    apart_file = tmp_path / "apart.txt"
    apart_file.write_text("row-1\n", encoding="utf-8")
    a_file = tmp_path / "auths.json"
    w_file = tmp_path / "winners.json"

    def run_case(auth_row: list[Any], win_rows: list[list[Any]]) -> tuple[int, str, str]:
        a_file.write_text(_result_set(close_off.APART_AUTH_COLUMNS, [auth_row]), encoding="utf-8")
        w_file.write_text(_result_set(close_off.APART_WINNER_COLUMNS, win_rows), encoding="utf-8")
        code = close_off.main([
            "heartbeat-apart",
            "--start", _DEFAULT_COMP_START,
            "--end", _DEFAULT_COMP_END,
            "--comparison", str(comp_file),
            "--apart", str(apart_file),
            "--auths", str(a_file),
            "--winners", str(w_file),
        ])
        cap = capsys.readouterr()
        return code, cap.out, cap.err

    settle_o1 = {"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": _settle_work()}
    auth_open = _auth_row("row-1", "ws-hold", lease, env, eol, "open", None, expiry, None, "1")
    auth_closed = _auth_row("row-1", "ws-hold", lease, env, eol, "closed", "auditor", expiry, closed_at, "2")

    # 1. Credited completed settle whose hold row remains in tr_lease_hold is
    # refused in read_apart_winners, CLI, and direct close_heartbeat_apart.
    present_hold_rows = [
        _pack_row("ws-hold", lease, "open", None, expiry, None, "1", "1", "1", "1", _pack_bytes([settle_o1]), "2026-12-28T12:05:00Z", hold_count="1"),
        _hold_row("ws-hold", lease, la),
    ]
    with pytest.raises(close_off.Refused, match="stored winner still has a row in tr_lease_hold"):
        close_off.read_apart_winners([("winners", _result_set(close_off.APART_WINNER_COLUMNS, present_hold_rows))])
    code, _, err = run_case(auth_open, present_hold_rows)
    assert code == 2 and "stored winner still has a row in tr_lease_hold" in err

    auths_direct = close_off.read_apart_auths([("auths", _result_set(close_off.APART_AUTH_COLUMNS, [auth_open]))])
    settle_work_bytes = json.dumps(_settle_work(), separators=(",", ":")).encode("utf-8")
    with pytest.raises(close_off.Refused, match="stored winner still has a row in tr_lease_hold"):
        close_off.close_heartbeat_apart(
            ["row-1"],
            auths_direct,
            {
                ("ws-hold", lease): {
                    "state": "open", "close_kind": None, "expiry": close_off._moment(expiry),
                    "closed_at": None, "lease_commit_version": 1, "holds_listed_seq": None,
                    "boundary_seq": None, "gap_seq": None, "pack_count": 1,
                    "open_holds": frozenset({la}), "drain_auths": frozenset(),
                }
            },
            {("ws-hold", lease, la): {1: ({**settle_o1, "from_drain": False, "work": settle_work_bytes}, close_off._moment("2026-12-28T12:05:00Z"))}},
            {},
        )

    # 2. Auditor-closed lease with any hold row still present is refused.
    closed_with_hold = [
        _pack_row("ws-hold", lease, "closed", "auditor", expiry, closed_at, "2", "1", "1", "0", _pack_bytes([]), "2026-12-28T10:30:00Z", hold_count="1"),
        _hold_row("ws-hold", lease, la_other),
    ]
    with pytest.raises(close_off.Refused, match="auditor-closed lease still has rows in tr_lease_hold"):
        close_off.read_apart_winners([("winners", _result_set(close_off.APART_WINNER_COLUMNS, closed_with_hold))])
    code, _, err = run_case(auth_closed, closed_with_hold)
    assert code == 2 and "auditor-closed lease still has rows in tr_lease_hold" in err

    # 3. Missing hold row, extra hold row, duplicate hold row, wrong-lease hold
    # auth, orphan hold row, malformed hold row, old export without hold_count,
    # and direct close_heartbeat_apart without open_holds are all refused.
    bad_hold_exports: list[tuple[str, list[list[Any]], str]] = [
        (
            "missing_hold_row",
            [_pack_row("ws-hold", lease, "open", None, expiry, None, "1", "1", "1", "1", _pack_bytes([settle_o1]), "2026-12-28T12:05:00Z", hold_count="1")],
            "does not include every hold row",
        ),
        (
            "extra_hold_row",
            [
                _pack_row("ws-hold", lease, "open", None, expiry, None, "1", "1", "1", "1", _pack_bytes([settle_o1]), "2026-12-28T12:05:00Z", hold_count="0"),
                _hold_row("ws-hold", lease, la_other),
            ],
            "does not include every hold row",
        ),
        (
            "dup_hold_row",
            [
                _pack_row("ws-hold", lease, "open", None, expiry, None, "1", "1", "1", "1", _pack_bytes([settle_o1]), "2026-12-28T12:05:00Z", hold_count="2"),
                _hold_row("ws-hold", lease, la_other),
                _hold_row("ws-hold", lease, la_other),
            ],
            "duplicate hold row",
        ),
        (
            "wrong_lease_hold_auth",
            [
                _pack_row("ws-hold", lease, "open", None, expiry, None, "1", "1", "1", "1", _pack_bytes([settle_o1]), "2026-12-28T12:05:00Z", hold_count="1"),
                _hold_row("ws-hold", lease, la_wrong_lease),
            ],
            "hold row authorization does not belong to its lease",
        ),
        (
            "orphan_hold_row",
            [
                _pack_row("ws-hold", lease, "open", None, expiry, None, "1", "1", "1", "1", _pack_bytes([settle_o1]), "2026-12-28T12:05:00Z", hold_count="0"),
                _hold_row("ws-hold", lease_other, la_wrong_lease),
            ],
            "hold row names a lease missing from pack rows",
        ),
        (
            "non_hold_field_on_hold_row",
            [
                _pack_row("ws-hold", lease, "open", None, expiry, None, "1", "1", "1", "1", _pack_bytes([settle_o1]), "2026-12-28T12:05:00Z", hold_count="1"),
                [*_hold_row("ws-hold", lease, la_other)[:3], "open", *_hold_row("ws-hold", lease, la_other)[4:]],
            ],
            "non-hold fields present on a hold row",
        ),
    ]
    for label, rows, expect_msg in bad_hold_exports:
        code, _, err = run_case(auth_open, rows)
        assert code == 2 and expect_msg in err, (label, code, err)

    old_cols = tuple(c for c in close_off.APART_WINNER_COLUMNS if c[0] != "hold_count")
    full_row = _pack_row("ws-hold", lease, "open", None, expiry, None, "1", "1", "1", "1", _pack_bytes([settle_o1]), "2026-12-28T12:05:00Z")
    old_row = [*full_row[:12], *full_row[13:]]
    with pytest.raises(close_off.Refused, match="not an answer of the heartbeat-apart winners read"):
        close_off.read_apart_winners([("winners", _result_set(old_cols, [old_row]))])

    with pytest.raises(close_off.Refused, match="lacks open_holds"):
        close_off.close_heartbeat_apart(
            ["row-1"],
            auths_direct,
            {
                ("ws-hold", lease): {
                    "state": "open", "close_kind": None, "expiry": close_off._moment(expiry),
                    "closed_at": None, "lease_commit_version": 1, "holds_listed_seq": None,
                    "boundary_seq": None, "gap_seq": None, "pack_count": 1,
                }
            },
            {("ws-hold", lease, la): {1: ({**settle_o1, "from_drain": False, "work": settle_work_bytes}, close_off._moment("2026-12-28T12:05:00Z"))}},
            {},
        )

    # 4. Control: an open lease with a credited settle for la still passes when
    # an unrelated open hold (la_other) remains in tr_lease_hold.
    code, out_text, err = run_case(
        auth_open,
        [
            _pack_row("ws-hold", lease, "open", None, expiry, None, "1", "1", "1", "1", _pack_bytes([settle_o1]), "2026-12-28T12:05:00Z", hold_count="1"),
            _hold_row("ws-hold", lease, la_other),
        ],
    )
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 1


def test_heartbeat_apart_bounds_empty_packs_on_open_and_non_drain_listed_leases(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Even without drain evidence and allowing an empty manifest after a final
    checkpoint, an open or non-drain listed lease cannot produce more owner
    commits than holds_listed_seq + 1 (owner/spanner.go:216-243,
    owner/handoff.go:148-155,225-230)."""
    lease = _make_b64_id(b"lease-lseq-00001")
    la = "gwa-" + lease + _make_b64_id(b"rand-lseq-000001")
    eol = "2026-12-28T12:00:00Z"
    expiry = "2026-12-28T10:00:00Z"
    closed_at = "2026-12-28T12:25:00Z"
    env = _make_envelope(la, "ws-lseq", lease, eol, admission=_row_admission("row-1", "ws-lseq"))
    comp_file = tmp_path / "comp.json"
    comp_file.write_text(_comparison_json(["row-1"]), encoding="utf-8")
    apart_file = tmp_path / "apart.txt"
    apart_file.write_text("row-1\n", encoding="utf-8")
    a_file = tmp_path / "auths.json"
    w_file = tmp_path / "winners.json"

    def run_case(auth_row: list[Any], win_rows: list[list[Any]]) -> tuple[int, str, str]:
        a_file.write_text(_result_set(close_off.APART_AUTH_COLUMNS, [auth_row]), encoding="utf-8")
        w_file.write_text(_result_set(close_off.APART_WINNER_COLUMNS, win_rows), encoding="utf-8")
        code = close_off.main([
            "heartbeat-apart",
            "--start", _DEFAULT_COMP_START,
            "--end", _DEFAULT_COMP_END,
            "--comparison", str(comp_file),
            "--apart", str(apart_file),
            "--auths", str(a_file),
            "--winners", str(w_file),
        ])
        cap = capsys.readouterr()
        return code, cap.out, cap.err

    settle_o1 = {"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": _settle_work()}

    # 1. Open listed lease with holds_listed_seq=2, o1 in pack 1, and three
    # subsequent empty packs (4 packs total) is refused in read_apart_winners,
    # CLI, and direct close_heartbeat_apart.
    open_too_many = [
        _pack_row("ws-lseq", lease, "open", None, expiry, None, "4", "4", "1", "1", _pack_bytes([settle_o1]), "2026-12-28T11:55:00Z", holds_listed_seq="2"),
        _pack_row("ws-lseq", lease, "open", None, expiry, None, "4", "4", "2", "0", _pack_bytes([]), "2026-12-28T11:56:00Z", holds_listed_seq="2"),
        _pack_row("ws-lseq", lease, "open", None, expiry, None, "4", "4", "3", "0", _pack_bytes([]), "2026-12-28T11:57:00Z", holds_listed_seq="2"),
        _pack_row("ws-lseq", lease, "open", None, expiry, None, "4", "4", "4", "0", _pack_bytes([]), "2026-12-28T11:58:00Z", holds_listed_seq="2"),
    ]
    with pytest.raises(close_off.Refused, match="empty owner packs exceed holds_listed_seq"):
        close_off.read_apart_winners([("winners", _result_set(close_off.APART_WINNER_COLUMNS, open_too_many))])
    auth_open_4 = _auth_row("row-1", "ws-lseq", lease, env, eol, "open", None, expiry, None, "4")
    code, _, err = run_case(auth_open_4, open_too_many)
    assert code == 2 and "empty owner packs exceed holds_listed_seq" in err

    auths_direct = close_off.read_apart_auths([("auths", _result_set(close_off.APART_AUTH_COLUMNS, [auth_open_4]))])
    settle_work_bytes = json.dumps(_settle_work(), separators=(",", ":")).encode("utf-8")
    with pytest.raises(close_off.Refused, match="empty owner packs exceed holds_listed_seq"):
        close_off.close_heartbeat_apart(
            ["row-1"],
            auths_direct,
            {
                ("ws-lseq", lease): {
                    "state": "open", "close_kind": None, "expiry": close_off._moment(expiry),
                    "closed_at": None, "lease_commit_version": 4, "holds_listed_seq": 2,
                    "pack_count": 4, "open_holds": frozenset(),
                }
            },
            {("ws-lseq", lease, la): {1: ({**settle_o1, "from_drain": False, "work": settle_work_bytes}, close_off._moment("2026-12-28T11:55:00Z"))}},
            {},
        )

    # Control: open listed lease with holds_listed_seq=2, o1 in pack 1, and two
    # subsequent empty packs (final checkpoint at 2 + empty manifest at 3) passes.
    code, out_text, err = run_case(
        _auth_row("row-1", "ws-lseq", lease, env, eol, "open", None, expiry, None, "3"),
        [
            _pack_row("ws-lseq", lease, "open", None, expiry, None, "3", "3", "1", "1", _pack_bytes([settle_o1]), "2026-12-28T11:55:00Z", holds_listed_seq="2"),
            _pack_row("ws-lseq", lease, "open", None, expiry, None, "3", "3", "2", "0", _pack_bytes([]), "2026-12-28T11:56:00Z", holds_listed_seq="2"),
            _pack_row("ws-lseq", lease, "open", None, expiry, None, "3", "3", "3", "0", _pack_bytes([]), "2026-12-28T11:57:00Z", holds_listed_seq="2"),
        ],
    )
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 1

    # 2. Auditor-closed listed lease without drain evidence: 3 trailing empty
    # packs (final checkpoint + empty manifest + boundary tick) pass, 4 fail.
    code, out_text, err = run_case(
        _auth_row("row-1", "ws-lseq", lease, env, eol, "closed", "auditor", expiry, closed_at, "5"),
        [
            _pack_row("ws-lseq", lease, "closed", "auditor", expiry, closed_at, "5", "4", "1", "1", _pack_bytes([settle_o1]), "2026-12-28T10:30:00Z", holds_listed_seq="2"),
            _pack_row("ws-lseq", lease, "closed", "auditor", expiry, closed_at, "5", "4", "2", "0", _pack_bytes([]), "2026-12-28T10:31:00Z", holds_listed_seq="2"),
            _pack_row("ws-lseq", lease, "closed", "auditor", expiry, closed_at, "5", "4", "3", "0", _pack_bytes([]), "2026-12-28T10:32:00Z", holds_listed_seq="2"),
            _pack_row("ws-lseq", lease, "closed", "auditor", expiry, closed_at, "5", "4", "4", "0", _pack_bytes([]), "2026-12-28T10:33:00Z", holds_listed_seq="2"),
        ],
    )
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 1

    code, _, err = run_case(
        _auth_row("row-1", "ws-lseq", lease, env, eol, "closed", "auditor", expiry, closed_at, "6"),
        [
            _pack_row("ws-lseq", lease, "closed", "auditor", expiry, closed_at, "6", "5", "1", "1", _pack_bytes([settle_o1]), "2026-12-28T10:30:00Z", holds_listed_seq="2"),
            _pack_row("ws-lseq", lease, "closed", "auditor", expiry, closed_at, "6", "5", "2", "0", _pack_bytes([]), "2026-12-28T10:31:00Z", holds_listed_seq="2"),
            _pack_row("ws-lseq", lease, "closed", "auditor", expiry, closed_at, "6", "5", "3", "0", _pack_bytes([]), "2026-12-28T10:32:00Z", holds_listed_seq="2"),
            _pack_row("ws-lseq", lease, "closed", "auditor", expiry, closed_at, "6", "5", "4", "0", _pack_bytes([]), "2026-12-28T10:33:00Z", holds_listed_seq="2"),
            _pack_row("ws-lseq", lease, "closed", "auditor", expiry, closed_at, "6", "5", "5", "0", _pack_bytes([]), "2026-12-28T10:34:00Z", holds_listed_seq="2"),
        ],
    )
    assert code == 2 and "empty owner packs exceed holds_listed_seq" in err


def test_size_commands_accept_fractional_millisecond_boundaries_consistently(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Every command the runbook runs for a size (age --end, windows --from/
    --through/--size-end, held-back --to, heartbeat-apart, and comparison_day)
    accepts whole-millisecond boundaries such as 16:30:00.123Z and offsets, and
    refuses precision finer than whole milliseconds with the same error."""
    start = "2026-12-28T10:30:00.123Z"
    end = "2026-12-28T16:30:00.123Z"
    through = "2026-12-28T16:45:00.456Z"
    end_offset = "2026-12-28T11:30:00.123-05:00"
    start_offset = "2026-12-28T05:30:00.123-05:00"

    # 1. close_off.py age --end accepts 16:30:00.123Z (and equivalent offset),
    # computes exact sub-second elapsed time from end, and refuses sub-ms end.
    age_fail = tmp_path / "age_fail.json"
    age_fail.write_text(
        json.dumps(_ages(points=[{
            "interval": {"startTime": "2026-12-28T16:30:01.123Z", "endTime": "2026-12-28T16:30:01.123Z"},
            "value": {"int64Value": "1"},
        }])),
        encoding="utf-8",
    )
    assert close_off.main(["age", "--end", end, str(age_fail)]) == 1
    out_age_fail = json.loads(capsys.readouterr().out)
    assert out_age_fail["end"] == end and out_age_fail["faults"]

    age_pass = tmp_path / "age_pass.json"
    age_pass.write_text(
        json.dumps(_ages(points=[{
            "interval": {"startTime": "2026-12-28T16:30:01.124Z", "endTime": "2026-12-28T16:30:01.124Z"},
            "value": {"int64Value": "1"},
        }])),
        encoding="utf-8",
    )
    for end_arg in (end, end_offset):
        assert close_off.main(["age", "--end", end_arg, str(age_pass)]) == 0
        out_age = json.loads(capsys.readouterr().out)
        assert out_age["end"] == end and out_age["since_end_seconds"] == 1.001 and out_age["faults"] == []

    age_zero = tmp_path / "age_zero.json"
    age_zero.write_text(
        json.dumps(_ages(points=[{
            "interval": {"startTime": "2026-12-28T16:30:01Z", "endTime": "2026-12-28T16:30:01Z"},
            "value": {"int64Value": "0"},
        }])),
        encoding="utf-8",
    )
    assert close_off.main(["age", "--end", end, str(age_zero)]) == 0
    assert json.loads(capsys.readouterr().out)["since_end_seconds"] == 0.877

    # 2. close_off.py windows --from/--through/--size-end accepts whole-ms
    # boundaries and excludes partial opening/closing windows at ms precision.
    base = dt.datetime(2026, 12, 28, 10, 30, tzinfo=dt.UTC)

    def make_wline(offset_min: int, settles: int, over_30s: int = 0) -> str:
        ws = base + dt.timedelta(minutes=offset_min)
        we = ws + dt.timedelta(minutes=10)
        entry = (we + dt.timedelta(minutes=10, seconds=3)).strftime("%Y-%m-%dT%H:%M:%S.5Z")
        max_ms = 31_000 if over_30s else 500
        target = (settles * 99 + 99) // 100
        p99_ms = 31_000 if settles - over_30s < target else 500
        return (
            f"{entry}\tfastpath record compare: window_start={_z(ws)} window_end={_z(we)} "
            f"settles={settles} compared={settles} equal={settles} differing=0 diff_fields=none "
            f"harmless=0 harmless_names=none record_missing=0 row_missing=0 short=0 reaps=0 "
            f"refunds=0 releases=0 timed={settles} untimed=0 over_30s={over_30s} over_2m=0 "
            f"p99_ms={p99_ms} max_ms={max_ms} short_timed=0 short_over_30s=0 short_load=0 "
            f"untold=0 complete=true"
        )

    # Size [10:30:00.123Z, 11:00:00.123Z) through 11:15:00.456Z:
    # covering windows are 10:30, 10:40, 10:50, 11:00, 11:10 (5 windows);
    # inner complete windows are 10:40 and 10:50 (40 + 60 = 100 settles).
    wpath = tmp_path / "size_ms_windows.txt"
    wpath.write_text(
        "\n".join([
            make_wline(0, 500),
            make_wline(10, 40),
            make_wline(20, 60),
            make_wline(30, 500),
            make_wline(40, 500, over_30s=1),
        ]) + "\n",
        encoding="utf-8",
    )
    short_end = "2026-12-28T11:00:00.123Z"
    short_through = "2026-12-28T11:15:00.456Z"
    for s_arg, e_arg in ((start, short_end), (start_offset, "2026-12-28T06:00:00.123-05:00")):
        assert close_off.main([
            "windows", "--from", s_arg, "--through", short_through, "--size-end", e_arg, str(wpath),
        ]) == 0
        out_w = json.loads(capsys.readouterr().out)
        assert out_w["windows"] == 5 and out_w["hundredth_of"] == 100 and out_w["late"] == 1
        assert out_w["size_from"] == start and out_w["size_end"] == short_end

    # Moving size_end 124ms earlier (10:59:59.999Z) excludes [10:50, 11:00) from
    # the denominator (leaving 40 settles -> 1 late fails the 1% bound).
    assert close_off.main([
        "windows", "--from", start, "--through", short_through, "--size-end", "2026-12-28T10:59:59.999Z", str(wpath),
    ]) == 1
    assert json.loads(capsys.readouterr().out)["hundredth_of"] == 40

    # Also verify full six-hour end 16:30:00.123Z on windows --size-end.
    full_wpath = tmp_path / "full_size_ms_windows.txt"
    full_wpath.write_text(
        "\n".join(make_wline(m, 100) for m in range(0, 380, 10)) + "\n",
        encoding="utf-8",
    )
    assert close_off.main([
        "windows", "--from", start, "--through", through, "--size-end", end, str(full_wpath),
    ]) == 0
    out_full_w = json.loads(capsys.readouterr().out)
    assert out_full_w["size_from"] == start and out_full_w["size_end"] == end and out_full_w["faults"] == []

    # 3. close_off.py held-back --to accepts 16:30:00.123Z and respects the
    # exact millisecond boundary.
    hb_start_ms = int((dt.datetime(2026, 12, 28, 10, 30, tzinfo=dt.UTC) - dt.datetime(1970, 1, 1, tzinfo=dt.UTC)) // dt.timedelta(milliseconds=1))
    end_ms = int((dt.datetime(2026, 12, 28, 16, 30, 0, 123_000, tzinfo=dt.UTC) - dt.datetime(1970, 1, 1, tzinfo=dt.UTC)) // dt.timedelta(milliseconds=1))
    hb_file = tmp_path / "held_ms.txt"
    hb_file.write_text(
        "".join(f"{HEAD}process={A} last=0 at_ms={hb_start_ms + m * 60_000} totals={{}}\n" for m in range(5, 360, 10))
        + f'{HEAD}process={A} last=0 at_ms={end_ms - 1} totals={{"step=8 admitted=2026-12-28T11":10}}\n'
        + f'{HEAD}process={A} last=0 at_ms={end_ms} totals={{"step=8 admitted=2026-12-28T11":25}}\n',
        encoding="utf-8",
    )
    assert close_off.main(["held-back", "--from", "2026-12-28T10:30:00Z", "--to", end, str(hb_file)]) == 0
    out_hb = json.loads(capsys.readouterr().out)
    assert out_hb["to"] == end and out_hb["held_back_at_least"] == 10

    # 4. Sub-millisecond boundaries are refused across age, windows, and held-back.
    sub_ms = "2026-12-28T16:30:00.123456Z"
    for bad_cmd in (
        ["age", "--end", sub_ms, str(age_pass)],
        ["windows", "--from", start, "--through", through, "--size-end", sub_ms, str(full_wpath)],
        ["windows", "--from", "2026-12-28T10:30:00.123456Z", "--through", through, "--size-end", end, str(full_wpath)],
        ["windows", "--from", start, "--through", "2026-12-28T16:45:00.123456Z", "--size-end", end, str(full_wpath)],
        ["held-back", "--from", "2026-12-28T10:30:00Z", "--to", sub_ms, str(hb_file)],
    ):
        assert close_off.main(bad_cmd) == 2, bad_cmd
        assert close_off.BOUNDARY_PRECISION_ERROR in capsys.readouterr().err, bad_cmd


def test_heartbeat_apart_enforces_go_base64_padding_rules(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Go base64.StdEncoding rejects excess or misplaced padding such as
    'YWJj=' even though Python's b64decode(validate=True) accepts it.
    Completed work and exported base64 columns must follow Go's padding rules."""
    lease = _make_b64_id(b"lease-b64p-00001")
    la = "gwa-" + lease + _make_b64_id(b"rand-b64p-000001")
    eol = "2026-12-28T12:00:00Z"
    expiry = "2026-12-28T10:00:00Z"
    env = _make_envelope(la, "ws-b64p", lease, eol, admission=_row_admission("row-1", "ws-b64p"))
    comp_file = tmp_path / "comp.json"
    comp_file.write_text(_comparison_json(["row-1"]), encoding="utf-8")
    apart_file = tmp_path / "apart.txt"
    apart_file.write_text("row-1\n", encoding="utf-8")
    a_file = tmp_path / "auths.json"
    w_file = tmp_path / "winners.json"

    def run_case(win_rows: list[list[Any]]) -> tuple[int, str, str]:
        a_file.write_text(
            _result_set(
                close_off.APART_AUTH_COLUMNS,
                [_auth_row("row-1", "ws-b64p", lease, env, eol, "open", None, expiry, None, "1")],
            ),
            encoding="utf-8",
        )
        w_file.write_text(_result_set(close_off.APART_WINNER_COLUMNS, win_rows), encoding="utf-8")
        code = close_off.main([
            "heartbeat-apart",
            "--start", _DEFAULT_COMP_START,
            "--end", _DEFAULT_COMP_END,
            "--comparison", str(comp_file),
            "--apart", str(apart_file),
            "--auths", str(a_file),
            "--winners", str(w_file),
        ])
        cap = capsys.readouterr()
        return code, cap.out, cap.err

    # 1. Excess and invalid padding in boot on a completed owner refund are
    # refused, including 'YWJj=' accepted by Python 3.11 and 3.12.
    for bad_boot in (
        "YWJj=",
        "YWJj==",
        "YWJj====",
        "Y===",
        "YW=",
        "YWJ",
        "YW=j",
        "YWJ=YWJj",
    ):
        refund = {"a": la, "kind": "refund", "charge": 0, "record_id": "o1", "work": {"v": 1, "est": 1000, "boot": bad_boot}}
        code, _, err = run_case(
            [_pack_row("ws-b64p", lease, "open", None, expiry, None, "1", "1", "1", "1", _pack_bytes([refund]), "2026-12-28T12:05:00Z")],
        )
        assert code == 2 and "valid version-1 pending work" in err, (bad_boot, code, err)

    # 2. Excess padding on digest in a completed settle and on pack bytes is
    # refused.
    bad_digest = _b64std(_SAMPLE_DIGEST) + "="
    bad_settle = {"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": {"v": 1, "est": 1000, "digest": bad_digest}}
    code, _, err = run_case(
        [_pack_row("ws-b64p", lease, "open", None, expiry, None, "1", "1", "1", "1", _pack_bytes([bad_settle]), "2026-12-28T12:05:00Z")],
    )
    assert code == 2 and "valid version-1 pending work" in err

    valid_refund = {"a": la, "kind": "refund", "charge": 0, "record_id": "o1", "work": {"v": 1, "est": 1000, "boot": "YWJj"}}
    bad_pack_row = _pack_row("ws-b64p", lease, "open", None, expiry, None, "1", "1", "1", "1", _pack_bytes([valid_refund]), "2026-12-28T12:05:00Z")
    pack_idx = [name for name, _ in close_off.APART_WINNER_COLUMNS].index("pack")
    bad_pack_row[pack_idx] = bad_pack_row[pack_idx] + "="
    code, _, err = run_case([bad_pack_row])
    assert code == 2 and "invalid base64 bytes" in err

    # 3. Controls: canonical 0-, 1-, and 2-equals padding and line breaks
    # ignored by Go base64.StdEncoding pass.
    for good_boot in ("YWJj", "YWJ=", "YW==", "YW\r\nJ="):
        refund = {"a": la, "kind": "refund", "charge": 0, "record_id": "o1", "work": {"v": 1, "est": 1000, "boot": good_boot}}
        code, out_text, err = run_case(
            [_pack_row("ws-b64p", lease, "open", None, expiry, None, "1", "1", "1", "1", _pack_bytes([refund]), "2026-12-28T12:05:00Z")],
        )
        assert code == 0 and err == "" and json.loads(out_text)["winners"] == 1, (good_boot, code, err)


def test_heartbeat_apart_refuses_escaped_envelope_eol(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Go frontdoor/envelope.go unmarshals eol with time.Time.UnmarshalJSON
    (raw bytes between quotes, no JSON unescaping) and requires canonical UTC
    JSON. An envelope with escaped characters or non-canonical eol must fail as
    bad_envelope instead of earning credit."""
    lease = _make_b64_id(b"lease-eeol-00001")
    la = "gwa-" + lease + _make_b64_id(b"rand-eeol-000001")
    eol = "2026-12-28T12:00:00Z"
    expiry = "2026-12-28T10:00:00Z"
    adm = _row_admission("row-1", "ws-eeol")
    base_env = _make_envelope(la, "ws-eeol", lease, eol, admission=adm)
    raw_body = json.dumps(
        {"a": la, "w": "ws-eeol", "l": lease, "o": "node:8080", "e": 1000, "s": True, "eol": eol, "r": adm},
        separators=(",", ":"),
    ).encode("ascii")

    def seal_raw(body: bytes) -> str:
        p = base64.urlsafe_b64encode(body).rstrip(b"=").decode("ascii")
        m = base64.urlsafe_b64encode(b"\x11" * 32).rstrip(b"=").decode("ascii")
        return f"v1.{p}.{m}"

    comp_file = tmp_path / "comp.json"
    comp_file.write_text(_comparison_json(["row-1"]), encoding="utf-8")
    apart_file = tmp_path / "apart.txt"
    apart_file.write_text("row-1\n", encoding="utf-8")
    a_file = tmp_path / "auths.json"
    w_file = tmp_path / "winners.json"
    win = {"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": _settle_work()}
    w_file.write_text(
        _result_set(
            close_off.APART_WINNER_COLUMNS,
            [_pack_row("ws-eeol", lease, "open", None, expiry, None, "1", "1", "1", "1", _pack_bytes([win]), "2026-12-28T12:05:00Z")],
        ),
        encoding="utf-8",
    )

    for bad_eol_bytes in (
        b'"2026-12-28T12:00:00\\u005a"',
        b'"\\u0032026-12-28T12:00:00Z"',
        b'"2026-12-28T12:00:00+00:00"',
        b'"2026-12-28T12:00:00.000Z"',
    ):
        tampered_body = raw_body.replace(b'"2026-12-28T12:00:00Z"', bad_eol_bytes, 1)
        assert tampered_body != raw_body
        tampered_env = seal_raw(tampered_body)
        assert close_off._decode_envelope(tampered_env) is None, bad_eol_bytes
        a_file.write_text(
            _result_set(
                close_off.APART_AUTH_COLUMNS,
                [_auth_row("row-1", "ws-eeol", lease, tampered_env, eol, "open", None, expiry, None, "1")],
            ),
            encoding="utf-8",
        )
        code = close_off.main([
            "heartbeat-apart",
            "--start", _DEFAULT_COMP_START,
            "--end", _DEFAULT_COMP_END,
            "--comparison", str(comp_file),
            "--apart", str(apart_file),
            "--auths", str(a_file),
            "--winners", str(w_file),
        ])
        out = json.loads(capsys.readouterr().out)
        assert code == 1 and out["bad_envelope"] == 1 and out["winners"] == 0, (bad_eol_bytes, out)

    # Control: unescaped canonical UTC eol passes.
    a_file.write_text(
        _result_set(
            close_off.APART_AUTH_COLUMNS,
            [_auth_row("row-1", "ws-eeol", lease, base_env, eol, "open", None, expiry, None, "1")],
        ),
        encoding="utf-8",
    )
    code = close_off.main([
        "heartbeat-apart",
        "--start", _DEFAULT_COMP_START,
        "--end", _DEFAULT_COMP_END,
        "--comparison", str(comp_file),
        "--apart", str(apart_file),
        "--auths", str(a_file),
        "--winners", str(w_file),
    ])
    out = json.loads(capsys.readouterr().out)
    assert code == 0 and out["bad_envelope"] == 0 and out["winners"] == 1


def test_heartbeat_apart_checks_expiry_against_every_snapshot_with_winning_version(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """A renewal after a pack committed cannot explain an owner winner in that
    pack. Expiry cutoffs for owner reaps, owner releases, and owner settle
    publish intervals must hold against every observed lease snapshot whose
    lease_commit_version already includes the winning pack."""
    lease = _make_b64_id(b"lease-renv-00001")
    la1 = "gwa-" + lease + _make_b64_id(b"rand-renv-000001")
    la2 = "gwa-" + lease + _make_b64_id(b"rand-renv-000002")
    eol = "2026-12-28T12:00:00Z"
    exp_early = "2026-12-28T10:00:00Z"
    exp_reap = "2026-12-28T11:41:00Z"
    exp_rel = "2026-12-28T12:05:00Z"
    env1 = _make_envelope(la1, "ws-renv", lease, eol, admission=_row_admission("row-1", "ws-renv"))
    env2 = _make_envelope(la2, "ws-renv", lease, eol, admission=_row_admission("row-2", "ws-renv"))
    comp_file = tmp_path / "comp.json"
    apart_file = tmp_path / "apart.txt"
    a_file = tmp_path / "auths.json"
    w_file = tmp_path / "winners.json"

    def run_case(
        ids: list[str], auth_rows: list[list[Any]], win_rows: list[list[Any]],
    ) -> tuple[int, str, str]:
        comp_file.write_text(_comparison_json(ids), encoding="utf-8")
        apart_file.write_text("".join(f"{x}\n" for x in ids), encoding="utf-8")
        a_file.write_text(_result_set(close_off.APART_AUTH_COLUMNS, auth_rows), encoding="utf-8")
        w_file.write_text(_result_set(close_off.APART_WINNER_COLUMNS, win_rows), encoding="utf-8")
        code = close_off.main([
            "heartbeat-apart",
            "--start", _DEFAULT_COMP_START,
            "--end", _DEFAULT_COMP_END,
            "--comparison", str(comp_file),
            "--apart", str(apart_file),
            "--auths", str(a_file),
            "--winners", str(w_file),
        ])
        cap = capsys.readouterr()
        return code, cap.out, cap.err

    # 1. Owner snapshot reap in pack 1: an auth snapshot at version 1 with
    # expiry 10:00 proves pack 1 existed before renewal to 11:41 -> refused.
    owner_reap = _owner_reap_winner(
        la1, charge=100, estimate=1000, record_id="o2", snap=1, counts=_SAMPLE_COUNTS, endpoint="anthropic/test",
    )
    win_reap = [
        _pack_row("ws-renv", lease, "open", None, exp_reap, None, "1", "1", "1", "1", _pack_bytes([owner_reap]), "2026-12-28T11:40:05Z"),
    ]
    code, _, err = run_case(
        ["row-1"],
        [_auth_row("row-1", "ws-renv", lease, env1, eol, "open", None, exp_early, None, "1")],
        win_reap,
    )
    assert code == 2 and "lease expiry cutoff" in err

    # Control: when the 10:00 snapshot was at version 0 (before pack 1
    # committed), renewal to 11:41 before pack 1 is valid -> passes.
    code, out_text, err = run_case(
        ["row-1"],
        [_auth_row("row-1", "ws-renv", lease, env1, eol, "open", None, exp_early, None, "0")],
        win_reap,
    )
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 1

    # 2. A second authorization on the same lease holding the version-1 10:00
    # snapshot also catches the impossible pack-1 reap even when row-1 itself
    # was read after renewal.
    settle_ok = {"a": la2, "kind": "settle", "charge": 10, "record_id": "o3", "work": _settle_work()}
    win_two_packs = [
        _pack_row("ws-renv", lease, "open", None, exp_reap, None, "2", "2", "1", "1", _pack_bytes([owner_reap]), "2026-12-28T11:40:05Z"),
        _pack_row("ws-renv", lease, "open", None, exp_reap, None, "2", "2", "2", "1", _pack_bytes([settle_ok]), "2026-12-28T11:40:10Z"),
    ]
    code, _, err = run_case(
        ["row-1", "row-2"],
        [
            _auth_row("row-1", "ws-renv", lease, env1, eol, "open", None, exp_reap, None, "2"),
            _auth_row("row-2", "ws-renv", lease, env2, eol, "open", None, exp_early, None, "1"),
        ],
        win_two_packs,
    )
    assert code == 2 and "lease expiry cutoff" in err

    # 3. Same renewal trap for an owner release in pack 1 (10:00 at version 1,
    # later renewed to 12:05).
    owner_rel = {"a": la1, "kind": "release", "charge": 0, "record_id": "o1", "work": _disp_work()}
    win_rel = [
        _pack_row("ws-renv", lease, "open", None, exp_rel, None, "1", "1", "1", "1", _pack_bytes([owner_rel]), "2026-12-28T12:01:05Z"),
    ]
    code, _, err = run_case(
        ["row-1"],
        [_auth_row("row-1", "ws-renv", lease, env1, eol, "open", None, exp_early, None, "1")],
        win_rel,
    )
    assert code == 2 and "a release cannot be issued before lease expiry cutoff" in err

    code, out_text, err = run_case(
        ["row-1"],
        [_auth_row("row-1", "ws-renv", lease, env1, eol, "open", None, exp_early, None, "0")],
        win_rel,
    )
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 1

    # 4. Same renewal trap for an owner settle in pack 1 publishing at 11:00Z
    # when version 1 already existed at 10:00 expiry before renewal to 12:05.
    late_pub_settle = {
        "a": la1,
        "kind": "settle",
        "charge": 10,
        "record_id": "o1",
        "work": {**_settle_work(), "began": "2026-12-28T11:00:00Z", "acked": "2026-12-28T11:00:01Z"},
    }
    win_settle = [
        _pack_row("ws-renv", lease, "open", None, exp_rel, None, "1", "1", "1", "1", _pack_bytes([late_pub_settle]), "2026-12-28T11:05:00Z"),
    ]
    code, _, err = run_case(
        ["row-1"],
        [_auth_row("row-1", "ws-renv", lease, env1, eol, "open", None, exp_early, None, "1")],
        win_settle,
    )
    assert code == 2 and "owner settle publish interval" in err

    code, out_text, err = run_case(
        ["row-1"],
        [_auth_row("row-1", "ws-renv", lease, env1, eol, "open", None, exp_early, None, "0")],
        win_settle,
    )
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 1


def test_heartbeat_apart_refuses_impossible_settle_publish_intervals(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Completed settle publish intervals must be UTC Z timestamps, end within
    Skew of work_done_at and auditor closed_at, stay before lease expiry plus
    Skew for owner settles (frontdoor/frontdoor.go:705-732,
    owner/requests.go:650,764), and not predate hold admission beyond 2*Skew."""
    lease = _make_b64_id(b"lease-pubi-00001")
    la = "gwa-" + lease + _make_b64_id(b"rand-pubi-000001")
    eol = "2026-12-28T12:00:00Z"
    expiry = "2026-12-28T10:00:00Z"
    env = _make_envelope(la, "ws-pubi", lease, eol, admission=_row_admission("row-1", "ws-pubi"))
    comp_file = tmp_path / "comp.json"
    comp_file.write_text(_comparison_json(["row-1"]), encoding="utf-8")
    apart_file = tmp_path / "apart.txt"
    apart_file.write_text("row-1\n", encoding="utf-8")
    a_file = tmp_path / "auths.json"
    w_file = tmp_path / "winners.json"

    def run_case(auth_row: list[Any], win_rows: list[list[Any]]) -> tuple[int, str, str]:
        a_file.write_text(_result_set(close_off.APART_AUTH_COLUMNS, [auth_row]), encoding="utf-8")
        w_file.write_text(_result_set(close_off.APART_WINNER_COLUMNS, win_rows), encoding="utf-8")
        code = close_off.main([
            "heartbeat-apart",
            "--start", _DEFAULT_COMP_START,
            "--end", _DEFAULT_COMP_END,
            "--comparison", str(comp_file),
            "--apart", str(apart_file),
            "--auths", str(a_file),
            "--winners", str(w_file),
        ])
        cap = capsys.readouterr()
        return code, cap.out, cap.err

    auth_open = _auth_row("row-1", "ws-pubi", lease, env, eol, "open", None, expiry, None, "1")

    # 1. Owner settle publishing at noon despite a 10:00 lease expiry is
    # refused, as is exact expiry + Skew (10:00:02.000000000Z), while
    # expiry + Skew - 1ns passes.
    for began, acked in (
        ("2026-12-28T12:00:00Z", "2026-12-28T12:00:00.25Z"),
        ("2026-12-28T10:00:01Z", "2026-12-28T10:00:02.000000000Z"),
    ):
        w = {"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": {**_settle_work(), "began": began, "acked": acked}}
        code, _, err = run_case(
            auth_open,
            [_pack_row("ws-pubi", lease, "open", None, expiry, None, "1", "1", "1", "1", _pack_bytes([w]), "2026-12-28T12:05:00Z")],
        )
        assert code == 2 and "owner settle publish interval" in err, (began, acked, code, err)

    ok_skew_settle = {
        "a": la,
        "kind": "settle",
        "charge": 10,
        "record_id": "o1",
        "work": {**_settle_work(), "began": "2026-12-28T10:00:01Z", "acked": "2026-12-28T10:00:01.999999999Z"},
    }
    code, out_text, err = run_case(
        auth_open,
        [_pack_row("ws-pubi", lease, "open", None, expiry, None, "1", "1", "1", "1", _pack_bytes([ok_skew_settle]), "2026-12-28T10:00:05Z")],
    )
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 1

    # 2. Publication ending past work_done_at + Skew is refused, while exact
    # work_done_at + Skew passes.
    past_done = {
        "a": la,
        "kind": "settle",
        "charge": 10,
        "record_id": "o1",
        "work": {**_settle_work(), "began": "2026-12-28T09:50:00Z", "acked": "2026-12-28T09:50:02.000000001Z"},
    }
    code, _, err = run_case(
        auth_open,
        [_pack_row("ws-pubi", lease, "open", None, expiry, None, "1", "1", "1", "1", _pack_bytes([past_done]), "2026-12-28T09:50:00Z")],
    )
    assert code == 2 and "extends past work_done_at" in err

    exact_done = {
        "a": la,
        "kind": "settle",
        "charge": 10,
        "record_id": "o1",
        "work": {**_settle_work(), "began": "2026-12-28T09:50:00Z", "acked": "2026-12-28T09:50:02.000000000Z"},
    }
    code, out_text, err = run_case(
        auth_open,
        [_pack_row("ws-pubi", lease, "open", None, expiry, None, "1", "1", "1", "1", _pack_bytes([exact_done]), "2026-12-28T09:50:00Z")],
    )
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 1

    # 3. Drain settle may publish after lease expiry, but not past work_done_at
    # + Skew or auditor closed_at + Skew.
    drain_late_work = {**_drain_settle_work(), "began": "2026-12-28T11:00:00Z", "acked": "2026-12-28T11:00:02.000000001Z"}
    drain_w = {"a": la, "kind": "settle", "charge": 50, "from_drain": True, "record_id": _drain_settle_id(charge=50), "work": drain_late_work}
    auth_closed = _auth_row("row-1", "ws-pubi", lease, env, eol, "closed", "auditor", expiry, "2026-12-28T11:00:00Z", "3")
    code, _, err = run_case(
        auth_closed,
        [
            _pack_row("ws-pubi", lease, "closed", "auditor", expiry, "2026-12-28T11:00:00Z", "3", "2", "1", "0", _pack_bytes([]), "2026-12-28T10:01:00Z", holds_listed_seq="2", boundary_seq="2", drain_auth_count="1"),
            _pack_row("ws-pubi", lease, "closed", "auditor", expiry, "2026-12-28T11:00:00Z", "3", "2", "2", "1", _pack_bytes([drain_w]), "2026-12-28T11:05:00Z", holds_listed_seq="2", boundary_seq="2", drain_auth_count="1"),
            _drain_auth_row("ws-pubi", lease, la),
        ],
    )
    assert code == 2 and "extends past auditor lease closed_at" in err

    drain_ok_work = {**_drain_settle_work(), "began": "2026-12-28T10:59:00Z", "acked": "2026-12-28T10:59:01Z"}
    drain_ok = {"a": la, "kind": "settle", "charge": 50, "from_drain": True, "record_id": _drain_settle_id(charge=50), "work": drain_ok_work}
    code, out_text, err = run_case(
        auth_closed,
        [
            _pack_row("ws-pubi", lease, "closed", "auditor", expiry, "2026-12-28T11:00:00Z", "3", "2", "1", "0", _pack_bytes([]), "2026-12-28T10:01:00Z", holds_listed_seq="2", boundary_seq="2", drain_auth_count="1"),
            _pack_row("ws-pubi", lease, "closed", "auditor", expiry, "2026-12-28T11:00:00Z", "3", "2", "2", "1", _pack_bytes([drain_ok]), "2026-12-28T11:05:00Z", holds_listed_seq="2", boundary_seq="2", drain_auth_count="1"),
            _drain_auth_row("ws-pubi", lease, la),
        ],
    )
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 1

    # 4. Non-UTC offsets (such as +02:00 and +00:00) and Go zero time are
    # refused per record/record.go:497-515,532-535.
    for bad_began, bad_acked in (
        ("2026-12-28T11:50:00+02:00", "2026-12-28T11:50:01+02:00"),
        ("2026-12-28T09:50:00+00:00", "2026-12-28T09:50:01+00:00"),
        ("0001-01-01T00:00:00Z", "0001-01-01T00:00:00Z"),
    ):
        w = {"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": {**_settle_work(), "began": bad_began, "acked": bad_acked}}
        code, _, err = run_case(
            auth_open,
            [_pack_row("ws-pubi", lease, "open", None, expiry, None, "1", "1", "1", "1", _pack_bytes([w]), "2026-12-28T09:55:00Z")],
        )
        assert code == 2 and "valid version-1 pending work" in err, (bad_began, bad_acked, code, err)

    # 5. Publication beginning before hold admission (09:40:00Z) beyond 2*Skew
    # (09:39:55.999999999Z) is refused, while exact 09:39:56Z passes.
    early_pub = {
        "a": la,
        "kind": "settle",
        "charge": 10,
        "record_id": "o1",
        "work": {**_settle_work(), "began": "2026-12-28T09:39:55.999999999Z", "acked": "2026-12-28T09:40:00Z"},
    }
    code, _, err = run_case(
        auth_open,
        [_pack_row("ws-pubi", lease, "open", None, expiry, None, "1", "1", "1", "1", _pack_bytes([early_pub]), "2026-12-28T09:41:00Z")],
    )
    assert code == 2 and "predates hold admission" in err

    exact_early_pub = {
        "a": la,
        "kind": "settle",
        "charge": 10,
        "record_id": "o1",
        "work": {**_settle_work(), "began": "2026-12-28T09:39:56.000000000Z", "acked": "2026-12-28T09:40:00Z"},
    }
    code, out_text, err = run_case(
        auth_open,
        [_pack_row("ws-pubi", lease, "open", None, expiry, None, "1", "1", "1", "1", _pack_bytes([exact_early_pub]), "2026-12-28T09:41:00Z")],
    )
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 1


def test_heartbeat_apart_validates_drain_cause_row_id_and_listed_refund_boot(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Drain settle and refund winners must carry a frontdoor cause in
    {'unreachable', 'budget', 'past_cutoff'} and the exact rowID derived from
    kind, charge, digest, and money. On a listed lease, a drain refund must
    also supply its boot."""
    lease = _make_b64_id(b"lease-drnv-00001")
    la = "gwa-" + lease + _make_b64_id(b"rand-drnv-000001")
    eol = "2026-12-28T12:00:00Z"
    expiry = "2026-12-28T10:00:00Z"
    env = _make_envelope(la, "ws-drnv", lease, eol, admission=_row_admission("row-1", "ws-drnv"))
    comp_file = tmp_path / "comp.json"
    comp_file.write_text(_comparison_json(["row-1"]), encoding="utf-8")
    apart_file = tmp_path / "apart.txt"
    apart_file.write_text("row-1\n", encoding="utf-8")
    a_file = tmp_path / "auths.json"
    w_file = tmp_path / "winners.json"

    def run_case(win_rows: list[list[Any]]) -> tuple[int, str, str]:
        a_file.write_text(
            _result_set(
                close_off.APART_AUTH_COLUMNS,
                [_auth_row("row-1", "ws-drnv", lease, env, eol, "draining", None, expiry, None, "2")],
            ),
            encoding="utf-8",
        )
        w_file.write_text(_result_set(close_off.APART_WINNER_COLUMNS, win_rows), encoding="utf-8")
        code = close_off.main([
            "heartbeat-apart",
            "--start", _DEFAULT_COMP_START,
            "--end", _DEFAULT_COMP_END,
            "--comparison", str(comp_file),
            "--apart", str(apart_file),
            "--auths", str(a_file),
            "--winners", str(w_file),
        ])
        cap = capsys.readouterr()
        return code, cap.out, cap.err

    def drain_rows(winner: dict[str, Any], *, holds_listed_seq: str | None = None) -> list[list[Any]]:
        b_seq = holds_listed_seq if holds_listed_seq is not None else "0"
        return [
            _pack_row("ws-drnv", lease, "draining", None, expiry, None, "2", "2", "1", "0", _pack_bytes([]), "2026-12-28T10:01:00Z", holds_listed_seq=holds_listed_seq, boundary_seq=b_seq, drain_auth_count="1"),
            _pack_row("ws-drnv", lease, "draining", None, expiry, None, "2", "2", "2", "1", _pack_bytes([winner]), "2026-12-28T10:02:00Z", holds_listed_seq=holds_listed_seq, boundary_seq=b_seq, drain_auth_count="1"),
            _drain_auth_row("ws-drnv", lease, la),
        ]

    # 1. Changing drain settle or drain refund cause to 'reap' or 'other' is
    # refused; all three valid causes pass.
    valid_settle_id = _drain_settle_id(charge=10)
    valid_refund_id = _drain_refund_id()
    for bad_cause in ("reap", "other"):
        bad_ds = {"a": la, "kind": "settle", "charge": 10, "from_drain": True, "record_id": valid_settle_id, "work": _drain_settle_work(cause=bad_cause)}
        code, _, err = run_case(drain_rows(bad_ds))
        assert code == 2 and "valid version-1 pending work" in err, (bad_cause, code, err)

        bad_dr = {"a": la, "kind": "refund", "charge": 0, "from_drain": True, "record_id": valid_refund_id, "work": _drain_refund_work(cause=bad_cause)}
        code, _, err = run_case(drain_rows(bad_dr))
        assert code == 2 and "valid version-1 pending work" in err, (bad_cause, code, err)

    for good_cause in ("unreachable", "budget", "past_cutoff"):
        good_ds = {"a": la, "kind": "settle", "charge": 10, "from_drain": True, "record_id": valid_settle_id, "work": _drain_settle_work(cause=good_cause)}
        code, out_text, err = run_case(drain_rows(good_ds))
        assert code == 0 and err == "" and json.loads(out_text)["winners"] == 1, (good_cause, code, err)

    # 2. Flipping one hex digit of drain settle or drain refund record_id, or
    # changing charge without updating record_id, is refused.
    flipped_settle_id = valid_settle_id[:-1] + ("0" if valid_settle_id[-1] != "0" else "1")
    flipped_refund_id = valid_refund_id[:-1] + ("0" if valid_refund_id[-1] != "0" else "1")
    for bad_w in (
        {"a": la, "kind": "settle", "charge": 10, "from_drain": True, "record_id": flipped_settle_id, "work": _drain_settle_work()},
        {"a": la, "kind": "settle", "charge": 11, "from_drain": True, "record_id": valid_settle_id, "work": _drain_settle_work()},
        {"a": la, "kind": "refund", "charge": 0, "from_drain": True, "record_id": flipped_refund_id, "work": _drain_refund_work()},
    ):
        code, _, err = run_case(drain_rows(bad_w))
        assert code == 2 and "valid version-1 pending work" in err, (bad_w, code, err)

    # 3. A bootless drain refund passes on an unlisted lease, is refused when
    # holds_listed_seq=2, and passes on that listed lease when boot is present.
    bootless_refund = {"a": la, "kind": "refund", "charge": 0, "from_drain": True, "record_id": valid_refund_id, "work": _drain_refund_work(boot=None)}
    code, out_text, err = run_case(drain_rows(bootless_refund, holds_listed_seq=None))
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 1

    code, _, err = run_case(drain_rows(bootless_refund, holds_listed_seq="2"))
    assert code == 2 and "valid version-1 pending work" in err

    booted_refund = {"a": la, "kind": "refund", "charge": 0, "from_drain": True, "record_id": valid_refund_id, "work": _drain_refund_work(boot=_SAMPLE_BOOT)}
    code, out_text, err = run_case(drain_rows(booted_refund, holds_listed_seq="2"))
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 1


def test_heartbeat_apart_enforces_hold_le_auth_estimate_and_exact_drain_reap_ceiling(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Both gateway writers forbid a hold estimate above the authorization's
    estimated_microdollars (gateway.py:2253-2259,2304, edge/decide.go:891-913),
    and auditor/runtime.go:807-829 copies the hold's exact ceiling into a drain
    reap's money (omitting ceil when hold == ceiling and writing exact ceiling
    when hold < ceiling)."""
    lease = _make_b64_id(b"lease-ceil-00001")
    la = "gwa-" + lease + _make_b64_id(b"rand-ceil-000001")
    eol = "2026-12-28T12:00:00Z"
    expiry = "2026-12-28T10:00:00Z"
    comp_file = tmp_path / "comp.json"
    comp_file.write_text(_comparison_json(["row-1"]), encoding="utf-8")
    apart_file = tmp_path / "apart.txt"
    apart_file.write_text("row-1\n", encoding="utf-8")
    a_file = tmp_path / "auths.json"
    w_file = tmp_path / "winners.json"

    def run_case(auth_row: list[Any], win_rows: list[list[Any]]) -> tuple[int, str, str]:
        a_file.write_text(_result_set(close_off.APART_AUTH_COLUMNS, [auth_row]), encoding="utf-8")
        w_file.write_text(_result_set(close_off.APART_WINNER_COLUMNS, win_rows), encoding="utf-8")
        code = close_off.main([
            "heartbeat-apart",
            "--start", _DEFAULT_COMP_START,
            "--end", _DEFAULT_COMP_END,
            "--comparison", str(comp_file),
            "--apart", str(apart_file),
            "--auths", str(a_file),
            "--winners", str(w_file),
        ])
        cap = capsys.readouterr()
        return code, cap.out, cap.err

    # 1. Envelope and owner settle estimates set to 1001 while authorization
    # estimate and admission digest stay at 1000 fail as bad_envelope (both
    # marked and unmarked).
    env_1001 = _make_envelope(la, "ws-ceil", lease, eol, estimate=1001, admission=_row_admission("row-1", "ws-ceil", estimate=1000))
    settle_1001 = {"a": la, "kind": "settle", "charge": 100, "record_id": "o1", "work": _settle_work(estimate=1001)}
    win_settle_1001 = [
        _pack_row("ws-ceil", lease, "open", None, expiry, None, "1", "1", "1", "1", _pack_bytes([settle_1001]), "2026-12-28T09:50:00Z"),
    ]
    for mark in ("settle,hb", None):
        code, out_text, err = run_case(
            _auth_row(
                "row-1", "ws-ceil", lease, env_1001, eol, "open", None, expiry, None, "1",
                estimate="1000", lease_mark=mark, payload_lease_mark=mark,
            ),
            win_settle_1001,
        )
        out = json.loads(out_text)
        assert code == 1 and err == "" and out["bad_envelope"] == 1 and out["winners"] == 0, (mark, out)

    # 2. Drain reap with auth estimate 2000 and hold estimate 1000: changing
    # ceil from 2000 to 1600 consistently in both money copies, or omitting
    # ceil, fails as bad_reap; exact ceil=2000 passes.
    env_1000_of_2000 = _make_envelope(la, "ws-ceil", lease, eol, estimate=1000, admission=_row_admission("row-1", "ws-ceil", estimate=2000))
    auth_2000 = _auth_row("row-1", "ws-ceil", lease, env_1000_of_2000, eol, "draining", None, expiry, None, "2", estimate="2000")
    for bad_ceil in (1600, None):
        bad_w, bad_money = _drain_reap_winner(
            la, charge=1000, estimate=1000, ceil=bad_ceil, snap=2, counts=_SAMPLE_COUNTS, endpoint="anthropic/test",
        )
        code, out_text, err = run_case(
            auth_2000,
            [
                _pack_row("ws-ceil", lease, "draining", None, expiry, None, "2", "2", "1", "0", _pack_bytes([]), "2026-12-28T11:45:00Z", boundary_seq="2", drain_auth_count="1"),
                _pack_row("ws-ceil", lease, "draining", None, expiry, None, "2", "2", "2", "1", _pack_bytes([bad_w]), "2026-12-28T11:50:00Z", boundary_seq="2", drain_auth_count="1"),
                _drain_reap_row("ws-ceil", lease, la, charge="1000", estimate="1000", door_raise="0", money=bad_money, snapshot_owner_seq="2"),
                _drain_auth_row("ws-ceil", lease, la),
            ],
        )
        out = json.loads(out_text)
        assert code == 1 and err == "" and out["bad_reap"] == 1 and out["winners"] == 0, (bad_ceil, out)

    good_w, good_money = _drain_reap_winner(
        la, charge=1500, estimate=1000, ceil=2000, snap=2, counts=_SAMPLE_COUNTS, endpoint="anthropic/test",
    )
    code, out_text, err = run_case(
        auth_2000,
        [
            _pack_row("ws-ceil", lease, "draining", None, expiry, None, "2", "2", "1", "0", _pack_bytes([]), "2026-12-28T11:45:00Z", boundary_seq="2", drain_auth_count="1"),
            _pack_row("ws-ceil", lease, "draining", None, expiry, None, "2", "2", "2", "1", _pack_bytes([good_w]), "2026-12-28T11:50:00Z", boundary_seq="2", drain_auth_count="1"),
            _drain_reap_row("ws-ceil", lease, la, charge="1500", estimate="1000", door_raise="500", money=good_money, snapshot_owner_seq="2"),
            _drain_auth_row("ws-ceil", lease, la),
        ],
    )
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 1

    # 3. When hold estimate == auth estimate (1000 == 1000), a spurious ceil
    # field in drain reap money is also refused as bad_reap.
    env_1000 = _make_envelope(la, "ws-ceil", lease, eol, estimate=1000, admission=_row_admission("row-1", "ws-ceil", estimate=1000))
    auth_1000 = _auth_row("row-1", "ws-ceil", lease, env_1000, eol, "draining", None, expiry, None, "2", estimate="1000")
    spurious_w, spurious_money = _drain_reap_winner(
        la, charge=500, estimate=1000, ceil=1000, snap=2, counts=_SAMPLE_COUNTS, endpoint="anthropic/test",
    )
    code, out_text, err = run_case(
        auth_1000,
        [
            _pack_row("ws-ceil", lease, "draining", None, expiry, None, "2", "2", "1", "0", _pack_bytes([]), "2026-12-28T11:45:00Z", boundary_seq="2", drain_auth_count="1"),
            _pack_row("ws-ceil", lease, "draining", None, expiry, None, "2", "2", "2", "1", _pack_bytes([spurious_w]), "2026-12-28T11:50:00Z", boundary_seq="2", drain_auth_count="1"),
            _drain_reap_row("ws-ceil", lease, la, charge="500", estimate="1000", door_raise="0", money=spurious_money, snapshot_owner_seq="2"),
            _drain_auth_row("ws-ceil", lease, la),
        ],
    )
    out = json.loads(out_text)
    assert code == 1 and err == "" and out["bad_reap"] == 1 and out["winners"] == 0


def test_heartbeat_apart_refuses_undecided_drain_auth_missing_boundary_or_gap_on_close(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """store/close.go:47-52,82-86,163-189 forbids auditor closure without a
    stored boundary_seq, with a non-null gap_seq, or while any authorization in
    tr_lease_drain lacks a stored winner."""
    lease = _make_b64_id(b"lease-cls8-00001")
    la = "gwa-" + lease + _make_b64_id(b"rand-cls8-000001")
    la_other = "gwa-" + lease + _make_b64_id(b"rand-cls8-000002")
    eol = "2026-12-28T12:00:00Z"
    expiry = "2026-12-28T10:00:00Z"
    closed_at = "2026-12-28T12:25:00Z"
    env = _make_envelope(la, "ws-cls8", lease, eol, admission=_row_admission("row-1", "ws-cls8"))
    comp_file = tmp_path / "comp.json"
    comp_file.write_text(_comparison_json(["row-1"]), encoding="utf-8")
    apart_file = tmp_path / "apart.txt"
    apart_file.write_text("row-1\n", encoding="utf-8")
    a_file = tmp_path / "auths.json"
    w_file = tmp_path / "winners.json"

    def run_case(auth_row: list[Any], win_rows: list[list[Any]]) -> tuple[int, str, str]:
        a_file.write_text(_result_set(close_off.APART_AUTH_COLUMNS, [auth_row]), encoding="utf-8")
        w_file.write_text(_result_set(close_off.APART_WINNER_COLUMNS, win_rows), encoding="utf-8")
        code = close_off.main([
            "heartbeat-apart",
            "--start", _DEFAULT_COMP_START,
            "--end", _DEFAULT_COMP_END,
            "--comparison", str(comp_file),
            "--apart", str(apart_file),
            "--auths", str(a_file),
            "--winners", str(w_file),
        ])
        cap = capsys.readouterr()
        return code, cap.out, cap.err

    auth_closed = _auth_row("row-1", "ws-cls8", lease, env, eol, "closed", "auditor", expiry, closed_at, "2")

    # 1. Control: winnerless auditor-closed lease with stored boundary_seq=0,
    # gap_seq=NULL, and no undecided drain authorizations earns closed_released.
    code, out_text, err = run_case(
        auth_closed,
        [_pack_row("ws-cls8", lease, "closed", "auditor", expiry, closed_at, "2", "1", "1", "0", _pack_bytes([]), closed_at, boundary_seq="0")],
    )
    assert code == 0 and err == "" and json.loads(out_text)["closed_released"] == 1

    # 2. Adding a drain_auth row (representing an undecided drain settle or
    # refund) for the credited authorization or another authorization is refused.
    for d_auth in (la, la_other):
        code, _, err = run_case(
            auth_closed,
            [
                _pack_row("ws-cls8", lease, "closed", "auditor", expiry, closed_at, "2", "1", "1", "0", _pack_bytes([]), closed_at, boundary_seq="0", drain_auth_count="1"),
                _drain_auth_row("ws-cls8", lease, d_auth),
            ],
        )
        assert code == 2 and "undecided authorization in tr_lease_drain" in err, (d_auth, code, err)

    # 3. Missing boundary_seq or non-null gap_seq on an auditor-closed lease is
    # refused.
    code, _, err = run_case(
        auth_closed,
        [_pack_row("ws-cls8", lease, "closed", "auditor", expiry, closed_at, "2", "1", "1", "0", _pack_bytes([]), closed_at, boundary_seq=None)],
    )
    assert code == 2 and "must have a non-null boundary_seq" in err

    code, _, err = run_case(
        auth_closed,
        [_pack_row("ws-cls8", lease, "closed", "auditor", expiry, closed_at, "2", "1", "1", "0", _pack_bytes([]), closed_at, boundary_seq=None, gap_seq="5")],
    )
    assert code == 2 and "cannot have a non-null gap_seq" in err

    code, _, err = run_case(
        auth_closed,
        [_pack_row("ws-cls8", lease, "closed", "auditor", expiry, closed_at, "2", "1", "1", "0", _pack_bytes([]), closed_at, boundary_seq="0", gap_seq="5")],
    )
    assert code == 2 and "cannot have both boundary_seq and gap_seq" in err

    # 4. Dropping a drain_auth row while drain_auth_count=1, or reporting
    # drain_auth_count=0 with an extra drain_auth row, is refused.
    code, _, err = run_case(
        auth_closed,
        [_pack_row("ws-cls8", lease, "closed", "auditor", expiry, closed_at, "2", "1", "1", "0", _pack_bytes([]), closed_at, boundary_seq="0", drain_auth_count="1")],
    )
    assert code == 2 and "every drain authorization" in err

    code, _, err = run_case(
        auth_closed,
        [
            _pack_row("ws-cls8", lease, "closed", "auditor", expiry, closed_at, "2", "1", "1", "0", _pack_bytes([]), closed_at, boundary_seq="0", drain_auth_count="0"),
            _drain_auth_row("ws-cls8", lease, la),
        ],
    )
    assert code == 2 and "every drain authorization" in err

    # 5. Open lease cannot carry boundary_seq, and owner sequence cannot exceed
    # boundary_seq or reach gap_seq - 1.
    auth_open = _auth_row("row-1", "ws-cls8", lease, env, eol, "open", None, expiry, None, "1")
    win_o2 = {"a": la, "kind": "settle", "charge": 10, "record_id": "o2", "work": _settle_work()}
    code, _, err = run_case(
        auth_open,
        [_pack_row("ws-cls8", lease, "open", None, expiry, None, "1", "1", "1", "1", _pack_bytes([win_o2]), "2026-12-28T09:50:00Z", boundary_seq="2")],
    )
    assert code == 2 and "open lease cannot have a non-null boundary_seq" in err

    code, _, err = run_case(
        auth_open,
        [_pack_row("ws-cls8", lease, "open", None, expiry, None, "1", "1", "1", "1", _pack_bytes([win_o2]), "2026-12-28T09:50:00Z", gap_seq="3")],
    )
    assert code == 2 and "reaches gap_seq" in err

    code, out_text, err = run_case(
        auth_open,
        [_pack_row("ws-cls8", lease, "open", None, expiry, None, "1", "1", "1", "1", _pack_bytes([win_o2]), "2026-12-28T09:50:00Z", gap_seq="4")],
    )
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 1

    # 6. Direct close_heartbeat_apart calls refuse missing boundary_seq,
    # gap_seq, or drain_auths keys in lease_snapshots.
    auths = close_off.read_apart_auths([("auths", _result_set(close_off.APART_AUTH_COLUMNS, [auth_closed]))])
    snaps, winners_map, drain_map = close_off.read_apart_winners([(
        "winners",
        _result_set(
            close_off.APART_WINNER_COLUMNS,
            [_pack_row("ws-cls8", lease, "closed", "auditor", expiry, closed_at, "2", "1", "1", "0", _pack_bytes([]), closed_at, boundary_seq="0")],
        ),
    )])
    for missing_key in ("boundary_seq", "gap_seq", "drain_auths"):
        bad_snaps = {k: {fk: fv for fk, fv in v.items() if fk != missing_key} for k, v in snaps.items()}
        with pytest.raises(close_off.Refused, match=f"lacks {missing_key}"):
            close_off.close_heartbeat_apart(["row-1"], auths, bad_snaps, winners_map, drain_map)


def test_heartbeat_apart_requires_handoff_chunk_when_open_holds_remain(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """A final checkpoint requires zero open holds (owner/spanner.go:229-233),
    and a nonempty handoff writes a chunk before its manifest
    (owner/handoff.go:204-230). An open hold therefore requires room for a
    handoff chunk before holds_listed_seq."""
    lease = _make_b64_id(b"lease-hchk-00001")
    la = "gwa-" + lease + _make_b64_id(b"rand-hchk-000001")
    la_other = "gwa-" + lease + _make_b64_id(b"rand-hchk-000002")
    eol = "2026-12-28T12:00:00Z"
    expiry = "2026-12-28T10:00:00Z"
    env = _make_envelope(la, "ws-hchk", lease, eol, admission=_row_admission("row-1", "ws-hchk"))
    comp_file = tmp_path / "comp.json"
    comp_file.write_text(_comparison_json(["row-1"]), encoding="utf-8")
    apart_file = tmp_path / "apart.txt"
    apart_file.write_text("row-1\n", encoding="utf-8")
    a_file = tmp_path / "auths.json"
    w_file = tmp_path / "winners.json"

    def run_case(auth_row: list[Any], win_rows: list[list[Any]]) -> tuple[int, str, str]:
        a_file.write_text(_result_set(close_off.APART_AUTH_COLUMNS, [auth_row]), encoding="utf-8")
        w_file.write_text(_result_set(close_off.APART_WINNER_COLUMNS, win_rows), encoding="utf-8")
        code = close_off.main([
            "heartbeat-apart",
            "--start", _DEFAULT_COMP_START,
            "--end", _DEFAULT_COMP_END,
            "--comparison", str(comp_file),
            "--apart", str(apart_file),
            "--auths", str(a_file),
            "--winners", str(w_file),
        ])
        cap = capsys.readouterr()
        return code, cap.out, cap.err

    win_o1 = {"a": la, "kind": "settle", "charge": 10, "record_id": "o1", "work": _settle_work()}

    # 1. With no open holds, o1 in pack 1 and holds_listed_seq=2 passes (final
    # checkpoint at sequence 2). Adding an unrelated open hold and hold_count=1
    # leaves no room for a handoff chunk before sequence 2 and is refused.
    auth_v2 = _auth_row("row-1", "ws-hchk", lease, env, eol, "open", None, expiry, None, "2")
    code, out_text, err = run_case(
        auth_v2,
        [
            _pack_row("ws-hchk", lease, "open", None, expiry, None, "2", "2", "1", "1", _pack_bytes([win_o1]), "2026-12-28T09:50:00Z", holds_listed_seq="2"),
            _pack_row("ws-hchk", lease, "open", None, expiry, None, "2", "2", "2", "0", _pack_bytes([]), "2026-12-28T09:51:00Z", holds_listed_seq="2"),
        ],
    )
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 1

    code, _, err = run_case(
        auth_v2,
        [
            _pack_row("ws-hchk", lease, "open", None, expiry, None, "2", "2", "1", "1", _pack_bytes([win_o1]), "2026-12-28T09:50:00Z", holds_listed_seq="2", hold_count="1"),
            _pack_row("ws-hchk", lease, "open", None, expiry, None, "2", "2", "2", "0", _pack_bytes([]), "2026-12-28T09:51:00Z", holds_listed_seq="2", hold_count="1"),
            _hold_row("ws-hchk", lease, la_other),
        ],
    )
    assert code == 2 and "must precede holds_listed_seq" in err

    # 2. Moving holds_listed_seq to 3 (o1 at 1, chunk at 2, manifest at 3)
    # passes, while an extra empty owner pack past manifest 3 is refused.
    auth_v3 = _auth_row("row-1", "ws-hchk", lease, env, eol, "open", None, expiry, None, "3")
    code, out_text, err = run_case(
        auth_v3,
        [
            _pack_row("ws-hchk", lease, "open", None, expiry, None, "3", "3", "1", "1", _pack_bytes([win_o1]), "2026-12-28T09:50:00Z", holds_listed_seq="3", hold_count="1"),
            _pack_row("ws-hchk", lease, "open", None, expiry, None, "3", "3", "2", "0", _pack_bytes([]), "2026-12-28T09:51:00Z", holds_listed_seq="3", hold_count="1"),
            _pack_row("ws-hchk", lease, "open", None, expiry, None, "3", "3", "3", "0", _pack_bytes([]), "2026-12-28T09:52:00Z", holds_listed_seq="3", hold_count="1"),
            _hold_row("ws-hchk", lease, la_other),
        ],
    )
    assert code == 0 and err == "" and json.loads(out_text)["winners"] == 1

    auth_v4 = _auth_row("row-1", "ws-hchk", lease, env, eol, "open", None, expiry, None, "4")
    code, _, err = run_case(
        auth_v4,
        [
            _pack_row("ws-hchk", lease, "open", None, expiry, None, "4", "4", "1", "1", _pack_bytes([win_o1]), "2026-12-28T09:50:00Z", holds_listed_seq="3", hold_count="1"),
            _pack_row("ws-hchk", lease, "open", None, expiry, None, "4", "4", "2", "0", _pack_bytes([]), "2026-12-28T09:51:00Z", holds_listed_seq="3", hold_count="1"),
            _pack_row("ws-hchk", lease, "open", None, expiry, None, "4", "4", "3", "0", _pack_bytes([]), "2026-12-28T09:52:00Z", holds_listed_seq="3", hold_count="1"),
            _pack_row("ws-hchk", lease, "open", None, expiry, None, "4", "4", "4", "0", _pack_bytes([]), "2026-12-28T09:53:00Z", holds_listed_seq="3", hold_count="1"),
            _hold_row("ws-hchk", lease, la_other),
        ],
    )
    assert code == 2 and "empty owner packs exceed holds_listed_seq" in err

    # 3. holds_listed_seq=1 with an open hold leaves no room for a chunk.
    auth_v1 = _auth_row("row-1", "ws-hchk", lease, env, eol, "open", None, expiry, None, "1")
    code, _, err = run_case(
        auth_v1,
        [
            _pack_row("ws-hchk", lease, "open", None, expiry, None, "1", "1", "1", "0", _pack_bytes([]), "2026-12-28T09:51:00Z", holds_listed_seq="1", hold_count="1"),
            _hold_row("ws-hchk", lease, la_other),
        ],
    )
    assert code == 2 and "required handoff chunk" in err


def test_all_boundary_commands_share_exact_rfc3339_grammar(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """comparison_day.py and every close_off.py command share one boundary
    parser, so ten fractional digits and non-RFC-3339 forms fail identically
    everywhere while nine fractional digits ending in whole milliseconds pass."""
    import argparse

    from scripts.fastpath import comparison_day

    ten_frac = "2026-12-28T16:30:00.1230000000Z"
    nine_frac = "2026-12-28T16:30:00.123000000Z"
    invalid_boundaries = (
        ten_frac,
        "2026-12-28 16:30:00Z",
        "2026-12-28t16:30:00Z",
        "2026-12-28T16:30:00z",
        "2026-12-28T16:30:00,123Z",
        "2026-12-28T16:30Z",
        "2026-12-28T16:30:00+00:00:00",
    )

    age_file = tmp_path / "age.json"
    age_file.write_text(json.dumps({"timeSeries": []}), encoding="utf-8")
    win_file = tmp_path / "win.txt"
    win_file.write_text("", encoding="utf-8")
    held_file = tmp_path / "held.txt"
    held_file.write_text("", encoding="utf-8")
    comp_file = tmp_path / "comp.json"
    comp_file.write_text(_comparison_json([], start="2026-12-28T10:30:00Z", end="2026-12-28T16:30:00.123Z"), encoding="utf-8")
    apart_file = tmp_path / "apart.txt"
    apart_file.write_text("", encoding="utf-8")

    for bad in invalid_boundaries:
        with pytest.raises(argparse.ArgumentTypeError):
            comparison_day.boundary_milliseconds(bad)
        assert close_off.main(["age", "--end", bad, str(age_file)]) == 2
        capsys.readouterr()
        assert close_off.main([
            "windows", "--from", "2026-12-28T10:30:00Z", "--through", "2026-12-28T16:45:00Z",
            "--size-end", bad, str(win_file),
        ]) == 2
        capsys.readouterr()
        assert close_off.main(["held-back", "--from", "2026-12-28T10:30:00Z", "--to", bad, str(held_file)]) == 2
        capsys.readouterr()
        assert close_off.main([
            "heartbeat-apart", "--start", "2026-12-28T10:30:00Z", "--end", bad,
            "--comparison", str(comp_file), "--apart", str(apart_file),
        ]) == 2
        capsys.readouterr()
        with pytest.raises(close_off.Refused):
            close_off.read_heartbeat_comparison(_comparison_json([], start="2026-12-28T10:30:00Z", end=bad))

    # Control: nine fractional digits ending on a whole millisecond pass both
    # comparison_day and close_off identically.
    want_ms = comparison_day.milliseconds("2026-12-28T16:30:00.123Z")
    assert comparison_day.boundary_milliseconds(nine_frac) == want_ms
    assert close_off.main([
        "heartbeat-apart", "--start", "2026-12-28T10:30:00Z", "--end", nine_frac,
        "--comparison", str(comp_file), "--apart", str(apart_file),
    ]) == 0
    capsys.readouterr()
