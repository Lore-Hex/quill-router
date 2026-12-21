"""scripts/fastpath/instances_left.py: the gate before a front door goes back
(docs/runbooks/fastpath-deploy.md, "Stopping, and going back", step 6). An
instance that an answer left out is not one that is gone, so an answer that is
not whole is refused. The clock is given: no test here reads one or waits.
"""

from __future__ import annotations

import copy
import datetime as dt
import io
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from scripts.fastpath import instances_left
from tests.test_fastpath_close_off import as_the_shell_reads

START = dt.datetime(2026, 12, 21, 12, 0, tzinfo=dt.UTC)
END = START + dt.timedelta(minutes=10)
NOW = END + dt.timedelta(minutes=5)
PLACES = [
    ("trusted-router", "us-central1"), ("trusted-router", "us-east4"), ("trusted-router", "europe-west4"),
    ("trusted-router", "southamerica-east1"), ("trusted-router-settle-drain", "us-central1"),
]


def _z(when: dt.datetime) -> str:
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


def _revision(service: str, number: int = 7) -> str:
    return f"{service}-{number:05d}-abc"


def _point(when: dt.datetime, count: int) -> dict[str, Any]:
    stamp = _z(when)
    return {"interval": {"startTime": stamp, "endTime": stamp}, "value": {"int64Value": str(count)}}


def _series(
    service: str, region: str, revision: str, *counts: int, end: dt.datetime = END,
) -> dict[str, Any]:
    return {
        "metric": {"type": "run.googleapis.com/container/instance_count"},
        "metricKind": "GAUGE",
        "valueType": "INT64",
        "resource": {"type": "cloud_run_revision", "labels": {
            "project_id": instances_left.PROJECT, "service_name": service, "location": region,
            "revision_name": revision}},
        "points": [_point(end - dt.timedelta(minutes=k), count) for k, count in enumerate(counts)],
    }


def _response(*more: dict[str, Any], minutes: int = 10, end: dt.datetime = END) -> dict[str, Any]:
    counts = (2,) * minutes
    return {
        "timeSeries": [
            *(_series(service, region, _revision(service), *counts, end=end) for service, region in PLACES),
            *more,
        ],
        "unit": "1",
    }


SERVING = "".join(f"{service}/{region} {_revision(service)} ['false']\n" for service, region in PLACES)


def _run(
    tmp_path: Path, response: Any, *, serving: str = SERVING, after: dt.datetime = START,
    start: dt.datetime = START, end: dt.datetime = END, now: dt.datetime = NOW, more: tuple[str, ...] = (),
) -> int:
    path = tmp_path / "serving.txt"
    path.write_text(serving, encoding="utf-8")
    text = response if isinstance(response, str) else json.dumps(response)
    return instances_left.main(
        ["--serving", str(path), "--after", _z(after), "--start", _z(start), "--end", _z(end), *more],
        stdin=io.StringIO(text), now=lambda: now,
    )


def test_only_the_serving_revisions_have_instances(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # A revision before that has none left is in the answer with 0, and is no fault.
    assert _run(tmp_path, _response(_series("trusted-router", "us-east4", _revision("trusted-router", 6), 0))) == 0
    assert json.loads(capsys.readouterr().out) == {"faults": [], "left": [], "serving": 5}
    # A ten-minute interval on non-zero seconds expects end minus 0..9 minutes.
    odd_start = dt.datetime(2026, 12, 21, 13, 26, 26, tzinfo=dt.UTC)
    odd_end = odd_start + dt.timedelta(minutes=10)
    assert _run(
        tmp_path, _response(end=odd_end), after=odd_start, start=odd_start, end=odd_end,
        now=odd_end + dt.timedelta(minutes=5),
    ) == 0
    assert json.loads(capsys.readouterr().out) == {"faults": [], "left": [], "serving": 5}
    # The members that say an answer is not whole may be there and empty: the answer is whole, and read as before.
    whole = {**_response(), **{name: empty for name, empty in zip(instances_left.NOT_WHOLE, ("", [], []), strict=True)}}
    assert _run(tmp_path, whole) == 0
    assert json.loads(capsys.readouterr().out) == {"faults": [], "left": [], "serving": 5}
    assert instances_left.NOT_WHOLE_EMPTY == ("", [], [])
    # Empty, and of its kind: anything else in its place is refused, a nothing of another kind too.
    for name, wrongs in zip(instances_left.NOT_WHOLE, ((0, None, False, [], {}, "t"), (0, None, False, "", {}, [{}]),
                                                        (0, None, False, "", {}, ["r"])), strict=True):
        for wrong in wrongs:
            assert _run(tmp_path, {**_response(), name: wrong}) == 2
            said = capsys.readouterr()
            assert said.out == "" and f"not whole: it has {name}" in said.err


def test_an_instance_of_a_revision_before_fails(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    old = _revision("trusted-router-settle-drain", 6)
    # An older revision sampled in only one minute is still a fault and is named.
    single_minute = _series(
        "trusted-router-settle-drain", "us-central1", old, 1, end=END - dt.timedelta(minutes=7),
    )
    assert _run(tmp_path, _response(single_minute)) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["left"] == [["trusted-router-settle-drain", "us-central1", old, 1]]
    assert out["faults"] == [f"trusted-router-settle-drain/us-central1: 1 of {old} left"]
    # An older revision with zero in nine minutes and a positive count in one reports its peak.
    ten_minutes = _series("trusted-router-settle-drain", "us-central1", old, 0, 0, 0, 0, 0, 0, 0, 3, 0, 0)
    assert _run(tmp_path, _response(ten_minutes)) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["left"] == [["trusted-router-settle-drain", "us-central1", old, 3]]
    assert out["faults"] == [f"trusted-router-settle-drain/us-central1: 3 of {old} left"]


def test_an_instance_where_the_loop_printed_no_line_fails(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert _run(tmp_path, _response(_series("trusted-router", "asia-east1", _revision("trusted-router"), 1))) == 1
    assert "trusted-router/asia-east1: has instances, and the loop printed no line for it" in json.loads(
        capsys.readouterr().out)["faults"]


def test_no_instance_of_a_serving_revision_fails(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    response = _response()
    del response["timeSeries"][1]
    assert _run(tmp_path, response) == 1
    assert json.loads(capsys.readouterr().out)["faults"] == [
        "trusted-router/us-east4: no instance of the revision that serves, so this is not a read of now"]
    response = _response()
    for point in response["timeSeries"][1]["points"]:
        point["value"]["int64Value"] = "0"
    assert _run(tmp_path, response) == 1


def test_serving_coverage_across_regions_and_missing_minute(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    # A region without a minimum of instances can miss some minutes when another
    # serving series covers them.
    response = _response()
    response["timeSeries"][3]["points"] = response["timeSeries"][3]["points"][:3]
    assert _run(tmp_path, response) == 0
    assert json.loads(capsys.readouterr().out) == {"faults": [], "left": [], "serving": 5}
    # Coverage is checked across all serving revisions together, not per region.
    split = _response()
    split["timeSeries"][0]["points"] = split["timeSeries"][0]["points"][:5]
    split["timeSeries"][1]["points"] = split["timeSeries"][1]["points"][5:]
    for entry in split["timeSeries"][2:]:
        entry["points"] = entry["points"][:1]
    assert _run(tmp_path, split) == 0
    capsys.readouterr()
    # When no serving revision has a point for a minute, the answer is refused.
    gap = _response()
    for entry in gap["timeSeries"]:
        del entry["points"][5]
    assert _run(tmp_path, gap) == 2
    said = capsys.readouterr()
    assert said.out == "" and said.err.startswith("refused: ")
    # A non-serving revision covering that minute does not satisfy serving coverage.
    old = _revision("trusted-router", 6)
    gap["timeSeries"].append(_series("trusted-router", "us-central1", old, 0, end=END - dt.timedelta(minutes=5)))
    assert _run(tmp_path, gap) == 2
    said = capsys.readouterr()
    assert said.out == "" and said.err.startswith("refused: ")


def test_reviewer_one_minute_response_is_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # A one-minute ALIGN_MAX answer ending at END has one point per serving
    # revision at END and no evidence for the earlier nine minutes.
    one_minute = _response(minutes=1)
    assert _run(tmp_path, one_minute) == 2
    said = capsys.readouterr()
    assert said.out == ""
    assert said.err.startswith("refused: ")
    assert "9 of 10 minutes missing" in said.err


def _spoiled(change: Any) -> dict[str, Any]:
    response = copy.deepcopy(_response())
    change(response)
    return response


@pytest.mark.parametrize("response", [
    _spoiled(lambda r: r.update(nextPageToken="abc")),
    _spoiled(lambda r: r.update(executionErrors=[{"code": 4}])),
    _spoiled(lambda r: r.update(unreachable=["projects/x"])),
    _spoiled(lambda r: r.update(timeSeries=[])),
    _spoiled(lambda r: r.pop("timeSeries")),
    _spoiled(lambda r: r["timeSeries"].__setitem__(0, "not-an-object")),
    _spoiled(lambda r: r["timeSeries"].append(r["timeSeries"][0])),
    _spoiled(lambda r: r["timeSeries"][0]["resource"]["labels"].pop("revision_name")),
    _spoiled(lambda r: r["timeSeries"][0]["resource"].pop("labels")),
    _spoiled(lambda r: r["timeSeries"][0].update(points=[])),
    _spoiled(lambda r: r["timeSeries"][0]["points"].append(copy.deepcopy(r["timeSeries"][0]["points"][0]))),
    _spoiled(lambda r: r["timeSeries"][0]["points"].append({
        "interval": {"startTime": "2026-12-21T12:10:00.000Z", "endTime": "2026-12-21T12:10:00.000Z"},
        "value": {"int64Value": "2"},
    })),
    _spoiled(lambda r: r["timeSeries"][0]["points"][0].pop("interval")),
    _spoiled(lambda r: r["timeSeries"][0]["points"][0]["value"].pop("int64Value")),
    _spoiled(lambda r: r["timeSeries"][0]["points"][0]["value"].update(doubleValue=2.0)),
    _spoiled(lambda r: r["timeSeries"][0]["points"][0]["value"].update(int64Value=2)),
    _spoiled(lambda r: r["timeSeries"][0]["points"][0]["value"].update(int64Value="-1")),
    _spoiled(lambda r: r["timeSeries"][0]["points"][0]["interval"].update(endTime=_z(END + dt.timedelta(seconds=1)))),
    _spoiled(lambda r: r["timeSeries"][0]["points"][-1]["interval"].update(
        startTime=_z(START - dt.timedelta(minutes=1)), endTime=_z(START - dt.timedelta(minutes=1)))),
    _spoiled(lambda r: r["timeSeries"][0]["points"][-1]["interval"].update(
        startTime=_z(START), endTime=_z(START))),
    _spoiled(lambda r: r["timeSeries"][0]["points"][0]["interval"].update(
        startTime=_z(END - dt.timedelta(seconds=30)), endTime=_z(END - dt.timedelta(seconds=30)))),
    _spoiled(lambda r: r["timeSeries"][0]["points"][0]["interval"].update(
        startTime=_z(START - dt.timedelta(seconds=1)))),
    _spoiled(lambda r: r["timeSeries"][0]["points"][0]["interval"].update(startTime=_z(START))),
    _spoiled(lambda r: r["timeSeries"][0]["points"][0]["interval"].update(
        startTime=_z(END - dt.timedelta(minutes=1)))),
    _spoiled(lambda r: r["timeSeries"][0]["points"][0]["interval"].update(startTime=None)),
    _spoiled(lambda r: r["timeSeries"][0]["points"][0]["interval"].update(startTime="2026-12-21T12:10:00.5Z")),
    _spoiled(lambda r: r["timeSeries"][0]["points"][0]["interval"].update(endTime="soon")),
    # A part of a second before or past a minute boundary is not an aligned endpoint.
    _spoiled(lambda r: r["timeSeries"][0]["points"][0]["interval"].update(endTime="2026-12-21T12:10:00.001Z")),
    _spoiled(lambda r: r["timeSeries"][0]["points"][0]["interval"].update(
        startTime="2026-12-21T12:09:59.999999999Z", endTime="2026-12-21T12:09:59.999999999Z")),
    _spoiled(lambda r: r["timeSeries"][0]["points"][0]["interval"].update(
        startTime="2026-12-21T12:10:00.000000001Z", endTime="2026-12-21T12:10:00.000000001Z")),
    _spoiled(lambda r: r["timeSeries"][0]["points"][5]["interval"].update(
        startTime="2026-12-21T12:05:00.000000001Z", endTime="2026-12-21T12:05:00.000000001Z")),
    _spoiled(lambda r: r["timeSeries"][0]["points"][0]["interval"].update(
        startTime="2026-12-21T12:10:00.5Z", endTime="2026-12-21T12:10:00.25Z")),
    # An answer to another query has series, labels and counts too.
    _spoiled(lambda r: r["timeSeries"][0]["metric"].update(type="run.googleapis.com/request_count")),
    _spoiled(lambda r: r["timeSeries"][0].pop("metric")),
    _spoiled(lambda r: r["timeSeries"][0]["resource"].update(type="cloud_run_job")),
    _spoiled(lambda r: r["timeSeries"][0]["resource"].pop("type")),
    _spoiled(lambda r: r["timeSeries"][0].update(metricKind="DELTA")),
    _spoiled(lambda r: r["timeSeries"][0].pop("metricKind")),
    _spoiled(lambda r: r["timeSeries"][0].update(valueType="DOUBLE")),
    _spoiled(lambda r: r["timeSeries"][0].pop("valueType")),
    # An answer of another question has series, labels and counts too.
    _spoiled(lambda r: r.update(error={"code": 503})),
    _spoiled(lambda r: r.update(summary={})),
    _spoiled(lambda r: r["timeSeries"][0]["metric"].update(labels={"state": "active"})),
    _spoiled(lambda r: r["timeSeries"][0]["metric"].update(labels={})),
    _spoiled(lambda r: r["timeSeries"][0]["resource"]["labels"].update(configuration_name="trusted-router")),
    _spoiled(lambda r: r["timeSeries"][0]["resource"].update(userLabels={})),
    _spoiled(lambda r: r["timeSeries"][0].update(metadata={})),
    _spoiled(lambda r: r["timeSeries"][0]["resource"]["labels"].pop("project_id")),
    _spoiled(lambda r: r["timeSeries"][0]["resource"]["labels"].update(project_id="another-project")),
    # A count is written in ASCII digits, with no zero before it.
    _spoiled(lambda r: r["timeSeries"][0]["points"][0]["value"].update(int64Value="\uff10")),
    _spoiled(lambda r: r["timeSeries"][0]["points"][0]["value"].update(int64Value="02")),
    _spoiled(lambda r: r["timeSeries"][0]["points"][0]["value"].update(int64Value="1234567890")),
    _spoiled(lambda r: r["timeSeries"][0]["points"][0]["interval"].update(
        startTime="2026-12-21T12:1\uff10:00Z", endTime="2026-12-21T12:1\uff10:00Z")),
    [],
    "{",
    # A member named twice: which of the two a reader takes is the reader's choice.
    json.dumps(_response())[:-1] + ', "timeSeries": []}',
    json.dumps(_response()).replace('"int64Value": "2"', '"int64Value": "0", "int64Value": "2"', 1),
    # The answer says what its values are: counts, as production's does.
    {**_response(), "unit": "s"},
    {name: value for name, value in _response().items() if name != "unit"},
    {**_response(), "unit": "{not_a_unit}"},
    {**_response(), "unit": 1},
], ids=["page", "errors", "unreachable", "empty", "no series", "series not object", "twice", "no revision",
        "no labels", "no points", "two points of one time", "two points of one time fractional", "no interval",
        "no count", "two value members", "number", "negative", "after", "before interval", "at start",
        "half minute", "start before interval", "start not end", "one minute span", "null start",
        "start after end", "time", "a millisecond after", "a nanosecond before", "a nanosecond after",
        "a nanosecond off interior minute", "ends before it begins", "another metric", "no metric",
        "another resource", "no resource type", "not a gauge", "no metricKind", "double valueType",
        "no valueType", "an error beside samples", "another member", "a state's instances", "metric labels",
        "another resource label", "another resource member", "another series member", "no project",
        "another project", "a full-width count", "a zero before a count", "ten digits", "a full-width time",
        "list", "not json", "two lists", "two counts", "seconds", "no unit", "not a unit", "unit a number"])
def test_an_answer_that_is_not_whole_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], response: Any,
) -> None:
    assert _run(tmp_path, response) == 2
    said = capsys.readouterr()
    assert said.out == "" and said.err.startswith("refused: ")


def test_the_answer_says_that_its_values_are_counts(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Cloud Monitoring says what the values of an answer are, and says of
    series whose units differ that there is none. A count of instances is a
    bare number: an answer that says seconds, or nothing, is of something else."""
    assert _response()["unit"] == instances_left.UNIT == "1"
    assert _run(tmp_path, _response()) == 0
    capsys.readouterr()
    without = {name: value for name, value in _response().items() if name != "unit"}
    for response in (without, *({**_response(), "unit": unit} for unit in ("s", "{not_a_unit}", "", "1 ", "By", None, 1))):
        assert _run(tmp_path, response) == 2
        said = capsys.readouterr()
        assert said.out == "" and "does not say that its values are counts" in said.err


def test_an_answer_that_counts_a_part_of_the_instances_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """The runbook's query sums over everything but service, region and
    revision. An answer whose series keep the instances' state apart can be of
    the active ones alone, and an earlier revision's idle instance is in none."""
    active = _response()
    for entry in active["timeSeries"]:
        entry["metric"]["labels"] = {"state": "active"}
    assert _run(tmp_path, active) == 2
    said = capsys.readouterr()
    assert said.out == "" and "not summed as the runbook's query sums" in said.err
    # A zero is 0: one written otherwise is no count, whichever revision's it is.
    before = _series("trusted-router", "us-east4", _revision("trusted-router", 6), 0)
    assert _run(tmp_path, _response(before)) == 0
    capsys.readouterr()
    before["points"][0]["value"]["int64Value"] = "\uff10"
    assert _run(tmp_path, _response(before)) == 2
    assert "has a point without a count" in capsys.readouterr().err
    # The answer is of production's project unless another is named.
    other = _response()
    for entry in other["timeSeries"]:
        entry["resource"]["labels"]["project_id"] = "another-project"
    assert _run(tmp_path, other) == 2
    assert f"not of project '{instances_left.PROJECT}'" in capsys.readouterr().err
    assert _run(tmp_path, other, more=("--project", "another-project")) == 0
    capsys.readouterr()
    assert _run(tmp_path, _response(), more=("--project", "")) == 2
    assert "not of project ''" in capsys.readouterr().err
    # No name is no project, also for an answer that names none.
    for entry in other["timeSeries"]:
        entry["resource"]["labels"]["project_id"] = ""
    assert _run(tmp_path, other, more=("--project", "")) == 2
    assert "not of project ''" in capsys.readouterr().err


def test_a_point_with_a_member_more_is_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A point of the runbook's query is an interval and a value, and its
    interval an end and, written or not, a start. With a member more (a
    partial answer's, say) the answer is of another question: five serving
    revisions with ten minutes of such points would pass as nothing left."""
    assert _run(tmp_path, _response()) == 0
    capsys.readouterr()
    for where in ("point", "interval"):
        answer = _response()
        point = answer["timeSeries"][0]["points"][0]
        (point if where == "point" else point["interval"])["partial"] = True
        assert _run(tmp_path, answer) == 2
        said = capsys.readouterr()
        assert said.out == "" and "has a point that is not as the runbook's query gives it" in said.err
    # A start that is not written is the end, as before.
    answer = _response()
    for entry in answer["timeSeries"]:
        for point in entry["points"]:
            del point["interval"]["startTime"]
    assert _run(tmp_path, answer) == 0
    capsys.readouterr()
    # And a point without its end is not this query's.
    answer = _response()
    del answer["timeSeries"][0]["points"][0]["interval"]["endTime"]
    assert _run(tmp_path, answer) == 2
    assert "has a point that is not as the runbook's query gives it" in capsys.readouterr().err


def test_a_point_with_a_fraction_of_a_second_is_read(tmp_path: Path) -> None:
    response = _response()
    # Trailing zero fractional digits still name the exact aligned minute.
    response["timeSeries"][0]["points"][0]["interval"] = {"startTime": "2026-12-21T12:10:00.000Z",
                                                          "endTime": "2026-12-21T12:10:00.000000000Z"}
    assert _run(tmp_path, response) == 0
    # For a GAUGE metric, startTime is optional and defaults to endTime.
    response["timeSeries"][0]["points"][0]["interval"] = {"endTime": "2026-12-21T12:10:00.0Z"}
    assert _run(tmp_path, response) == 0
    # Points off a minute boundary, even by a nanosecond, are refused.
    response["timeSeries"][0]["points"][0]["interval"] = {"startTime": "2026-12-21T12:05:00.250Z",
                                                          "endTime": "2026-12-21T12:05:00.250Z"}
    assert _run(tmp_path, response) == 2
    response["timeSeries"][0]["points"][0]["interval"] = {"startTime": "2026-12-21T12:09:59.9Z",
                                                          "endTime": "2026-12-21T12:09:59.999999999Z"}
    assert _run(tmp_path, response) == 2
    assert instances_left._point_time("2026-12-21T12:09:59.5Z")[1] == 500_000_000
    assert instances_left._point_time("2026-12-21T12:09:59Z")[1] == 0


def test_a_shorter_or_unaligned_response_is_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # A response from the first second alone cannot pass the ten-minute gate.
    first_second = _z(START + dt.timedelta(seconds=1))
    response = _response()
    for entry in response["timeSeries"]:
        entry["points"] = [{"interval": {"startTime": first_second, "endTime": first_second},
                            "value": {"int64Value": "1"}}]
    assert _run(tmp_path, response) == 2
    said = capsys.readouterr()
    assert said.out == "" and said.err.startswith("refused: ")
    # Points at half minutes are not aligned to the interval's minutes.
    half_minutes = _response(end=END - dt.timedelta(seconds=30))
    assert _run(tmp_path, half_minutes) == 2
    said = capsys.readouterr()
    assert said.out == "" and said.err.startswith("refused: ")
    # A ten-minute response does not satisfy a fifteen-minute interval.
    assert _run(
        tmp_path, _response(minutes=10), after=START - dt.timedelta(hours=1), start=START - dt.timedelta(minutes=5),
    ) == 2
    said = capsys.readouterr()
    assert said.out == "" and said.err.startswith("refused: ")


@pytest.mark.parametrize("serving", [
    SERVING.replace("trusted-router/us-east4", "trusted-router/us-central1"),   # one named twice
    "".join(SERVING.splitlines(keepends=True)[:-1]),                            # a line the loop passed over
    SERVING + "trusted-router/asia-east1 trusted-router-00007-abc\n",
    SERVING.replace("trusted-router/us-east4 ", "trusted-router/us-east4"),
    SERVING.replace("trusted-router/us-east4", "trusted-router us-east4"),
    "",
], ids=["twice", "fewer", "more", "no revision", "no place", "empty"])
def test_serving_lines_that_are_not_the_loops_are_refused(tmp_path: Path, serving: str) -> None:
    assert _run(tmp_path, _response(), serving=serving) == 2


def test_the_interval_is_after_the_deploy_and_settled(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # Begun before the last deploy ended: an instance of then is not one of now.
    assert _run(tmp_path, _response(), after=START + dt.timedelta(seconds=1)) == 2
    assert _run(tmp_path, _response(), end=START) == 2
    capsys.readouterr()
    # An instance is sampled once a minute: a second, or nine minutes, could have no sample of one.
    assert _run(tmp_path, _response(), start=START + dt.timedelta(seconds=1)) == 2
    assert "shorter than ten minutes" in capsys.readouterr().err
    assert _run(tmp_path, _response(), start=END - dt.timedelta(seconds=1)) == 2
    capsys.readouterr()
    # The interval must be a whole number of minutes for exact 60-second periods.
    assert _run(
        tmp_path, _response(), after=START - dt.timedelta(minutes=1), start=START - dt.timedelta(seconds=30),
    ) == 2
    assert "whole number of minutes" in capsys.readouterr().err
    # Fifteen whole minutes pass when all fifteen minutes are covered.
    assert _run(
        tmp_path, _response(minutes=15), after=START - dt.timedelta(hours=1), start=START - dt.timedelta(minutes=5),
    ) == 0
    capsys.readouterr()
    # Its last five minutes may have samples yet to come.
    assert _run(tmp_path, _response(), now=END + dt.timedelta(seconds=299)) == 2
    assert "less than five minutes ago" in capsys.readouterr().err
    assert _run(tmp_path, _response(), now=END + dt.timedelta(seconds=300)) == 0
    # A fleet of another size is said so.
    assert _run(tmp_path, _response(), more=("--expect", "4")) == 2


def test_the_runbook_asks_for_what_this_reads() -> None:
    """The command of the runbook's step sums by the three labels that this
    reads, takes the most of each minute, and gives this the same interval."""
    runbook = (Path(__file__).resolve().parents[1] / "docs" / "runbooks" / "fastpath-deploy.md").read_text(
        encoding="utf-8")
    step = runbook[runbook.index("**Gate: no instance with the setting on is left.**"):]
    step = step[:step.index("7. Only then, and no sooner than R,")]
    for label in ("service_name", "location", "revision_name"):
        assert f"aggregation.groupByFields=resource.labels.{label}" in step
    assert step.count("aggregation.groupByFields=") == len(instances_left.SUMMED_BY) == 3
    assert f"https://monitoring.googleapis.com/v3/projects/{instances_left.PROJECT}/timeSeries" in step
    assert f'filter=metric.type="{instances_left.METRIC}" AND ' in step
    assert "aggregation.alignmentPeriod=60s" in step
    assert "aggregation.alignmentPeriod=600s" not in step
    assert "aggregation.perSeriesAligner=ALIGN_MAX" in step and "aggregation.crossSeriesReducer=REDUCE_SUM" in step
    assert 'interval.startTime=$START' in step and 'interval.endTime=$END' in step
    assert 'scripts/fastpath/instances_left.py --serving serving.txt --after "$DEPLOYED" --start "$START" --end "$END"' in step
    assert "jq" not in step
    # The query is held whole. A predicate more in its filter (of the instances' state, or
    # against a revision) leaves series out before they are summed, and the answer has the
    # same members as one that left none out: nothing in it shows what was not counted.
    blocks = [block for block in re.findall(r"^ *```bash\n(.*?)^ *```$", step, re.MULTILINE | re.DOTALL)
              if "instances_left.py" in block]
    assert len(blocks) == 1
    lines = as_the_shell_reads(blocks[0])
    assert re.fullmatch(r"DEPLOYED=\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", lines[0])
    assert lines[1] == (
        "read -r START END < <(python3 -c 'import datetime as d; now = d.datetime.now(d.timezone.utc); "
        'print(*((now - d.timedelta(minutes=m)).strftime("%Y-%m-%dT%H:%M:%SZ") for m in (15, 5)))\')')
    assert lines[2:] == [
        'curl -sS -G -H "Authorization: Bearer $(gcloud auth print-access-token)" \\',
        f"https://monitoring.googleapis.com/v3/projects/{instances_left.PROJECT}/timeSeries \\",
        f"--data-urlencode 'filter=metric.type=\"{instances_left.METRIC}\" AND "
        "resource.labels.service_name=one_of(\"trusted-router\",\"trusted-router-settle-drain\")' \\",
        '--data-urlencode "interval.startTime=$START" \\',
        '--data-urlencode "interval.endTime=$END" \\',
        "--data-urlencode 'aggregation.alignmentPeriod=60s' \\",
        "--data-urlencode 'aggregation.perSeriesAligner=ALIGN_MAX' \\",
        "--data-urlencode 'aggregation.crossSeriesReducer=REDUCE_SUM' \\",
        "--data-urlencode 'aggregation.groupByFields=resource.labels.service_name' \\",
        "--data-urlencode 'aggregation.groupByFields=resource.labels.location' \\",
        "--data-urlencode 'aggregation.groupByFields=resource.labels.revision_name' \\",
        '| python3 scripts/fastpath/instances_left.py --serving serving.txt --after "$DEPLOYED" --start "$START" '
        '--end "$END"',
    ]
    # The services of the filter are the ones whose revisions the loop prints.
    assert {service for service, _ in PLACES} == {"trusted-router", "trusted-router-settle-drain"}
    # The two ends are of one reading of the clock, ten minutes apart: read
    # twice, they could be a second less.
    assert step.count("datetime.now") == 1 and "for m in (15, 5)" in step
    assert "read -r START END < <(python3 -c" in step
    # And the revisions that serve are read again after the gate, and are the same.
    assert "cmp serving.txt serving-after.txt" in step


def test_the_follow_ups_row_is_gone_only_of_an_answer_that_has_the_list() -> None:
    """Going back with the follow-ups off, the public page has their row no
    more (the runbook's step 5). An answer that failed, or that has no list of
    heartbeats, has no such row either, and fails with a message on stderr:
    the check is run here as the runbook has it, both plain and with -O."""
    runbook = (Path(__file__).resolve().parents[1] / "docs" / "runbooks" / "fastpath-deploy.md").read_text(
        encoding="utf-8")
    step = runbook[runbook.index("### Stopping, and going back"):]
    # The check is its block's two lines as the shell reads them: nothing that only looks like a
    # space is before `curl` or before the pipe.
    [block] = [block for block in re.findall(r"^ *```bash\n(.*?)^ *```$", step, re.MULTILINE | re.DOTALL)
               if "fleet.json" in block]
    first, second = as_the_shell_reads(block)
    assert first == "curl -sS --fail https://trustedrouter.com/fleet.json \\"
    [program] = re.findall(r"\| python3 -c '([^']*)'", second)
    assert second == f"| python3 -c '{program}'"

    def check(answer: str, *, flags: tuple[str, ...] = (), optimize_env: bool = False) -> tuple[int, str, str]:
        env = {**os.environ, "PYTHONOPTIMIZE": "1"} if optimize_env else None
        ran = subprocess.run(  # noqa: S603 - the runbook's own one-line check
            [sys.executable, *flags, "-c", program],
            input=answer, capture_output=True, text=True, check=False, env=env,
        )
        return ran.returncode, ran.stdout.strip(), ran.stderr.strip()

    others = [{"name": "scheduler:refill-outbox"}, {"name": "scheduler:settle-outbox"}]
    row = {"name": "scheduler:settle-followups", "last_beat_at": "2026-12-21T12:00:00Z"}
    for flags, optimize_env in (((), False), (("-O",), False), ((), True)):
        assert check(json.dumps({"data": {"heartbeats": others}}), flags=flags, optimize_env=optimize_env) == (
            0, "gone, of 2", "")
        code, said, err = check(json.dumps({"data": {"heartbeats": [row]}}), flags=flags, optimize_env=optimize_env)
        assert code != 0 and said == "" and err == "the row is still there"
        code, said, err = check(json.dumps({"data": {"heartbeats": []}}), flags=flags, optimize_env=optimize_env)
        assert code != 0 and said == "" and err == "no list of heartbeats"
        for answer in (
            json.dumps({"data": {"heartbeats": [*others, row]}}),      # the row is still there
            json.dumps({"data": {}}),                                  # no list
            json.dumps({"data": None}),
            json.dumps([]),
            json.dumps({"data": {"heartbeats": {"scheduler:refill-outbox": {}}}}),
            json.dumps({"data": {"heartbeats": [{}]}}),
            json.dumps({"data": {"heartbeats": [{"name": ""}]}}),
            json.dumps({"data": {"heartbeats": [{"name": 1}]}}),
            json.dumps({"data": {"heartbeats": [None]}}),
            json.dumps({"error": {"message": "unavailable"}}),
            "",                                                        # curl failed, and wrote nothing
            "<html>",
        ):
            code, said, err = check(answer, flags=flags, optimize_env=optimize_env)
            assert code != 0 and said == "" and err != "", (flags, optimize_env, answer, code, said, err)
    # And the step says when the row is to stay.
    assert "If the follow-ups stay on, the row stays" in " ".join(step.split())
