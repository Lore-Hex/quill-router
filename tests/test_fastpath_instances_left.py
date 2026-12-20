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


def _series(service: str, region: str, revision: str, *counts: int) -> dict[str, Any]:
    return {
        "metric": {"type": "run.googleapis.com/container/instance_count"},
        "resource": {"type": "cloud_run_revision", "labels": {
            "service_name": service, "location": region, "revision_name": revision}},
        "points": [
            {"interval": {"startTime": _z(END), "endTime": _z(END)}, "value": {"int64Value": str(count)}}
            for count in counts
        ],
    }


def _response(*more: dict[str, Any]) -> dict[str, Any]:
    return {"timeSeries": [*(_series(service, region, _revision(service), 2) for service, region in PLACES), *more]}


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


def test_an_instance_of_a_revision_before_fails(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    old = _revision("trusted-router-settle-drain", 6)
    assert _run(tmp_path, _response(_series("trusted-router-settle-drain", "us-central1", old, 1))) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["left"] == [["trusted-router-settle-drain", "us-central1", old, 1]]
    assert out["faults"] == [f"trusted-router-settle-drain/us-central1: 1 of {old} left"]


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
    response["timeSeries"][1]["points"][0]["value"]["int64Value"] = "0"
    assert _run(tmp_path, response) == 1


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
    _spoiled(lambda r: r["timeSeries"].append(r["timeSeries"][0])),
    _spoiled(lambda r: r["timeSeries"][0]["resource"]["labels"].pop("revision_name")),
    _spoiled(lambda r: r["timeSeries"][0]["resource"].pop("labels")),
    _spoiled(lambda r: r["timeSeries"][0].update(points=[])),
    _spoiled(lambda r: r["timeSeries"][0]["points"].append(copy.deepcopy(r["timeSeries"][0]["points"][0]))),
    _spoiled(lambda r: r["timeSeries"][0]["points"][0].pop("interval")),
    _spoiled(lambda r: r["timeSeries"][0]["points"][0]["value"].pop("int64Value")),
    _spoiled(lambda r: r["timeSeries"][0]["points"][0]["value"].update(int64Value=2)),
    _spoiled(lambda r: r["timeSeries"][0]["points"][0]["value"].update(int64Value="-1")),
    _spoiled(lambda r: r["timeSeries"][0]["points"][0]["interval"].update(endTime=_z(END + dt.timedelta(seconds=1)))),
    _spoiled(lambda r: r["timeSeries"][0]["points"][0]["interval"].update(
        startTime=_z(START - dt.timedelta(seconds=1)))),
    _spoiled(lambda r: r["timeSeries"][0]["points"][0]["interval"].update(startTime=_z(START))),
    _spoiled(lambda r: r["timeSeries"][0]["points"][0]["interval"].update(
        startTime=_z(START + dt.timedelta(minutes=5)))),
    _spoiled(lambda r: r["timeSeries"][0]["points"][0]["interval"].update(startTime=None)),
    _spoiled(lambda r: r["timeSeries"][0]["points"][0]["interval"].update(startTime="2026-12-21T12:10:00.5Z")),
    _spoiled(lambda r: r["timeSeries"][0]["points"][0]["interval"].update(endTime="soon")),
    # A part of a second before or past the end is not the aligned endpoint.
    _spoiled(lambda r: r["timeSeries"][0]["points"][0]["interval"].update(endTime="2026-12-21T12:10:00.001Z")),
    _spoiled(lambda r: r["timeSeries"][0]["points"][0]["interval"].update(
        startTime="2026-12-21T12:09:59.999999999Z", endTime="2026-12-21T12:09:59.999999999Z")),
    _spoiled(lambda r: r["timeSeries"][0]["points"][0]["interval"].update(
        startTime="2026-12-21T12:10:00.000000001Z", endTime="2026-12-21T12:10:00.000000001Z")),
    _spoiled(lambda r: r["timeSeries"][0]["points"][0]["interval"].update(
        startTime="2026-12-21T12:10:00.5Z", endTime="2026-12-21T12:10:00.25Z")),
    # An answer to another query has series, labels and counts too.
    _spoiled(lambda r: r["timeSeries"][0]["metric"].update(type="run.googleapis.com/request_count")),
    _spoiled(lambda r: r["timeSeries"][0].pop("metric")),
    _spoiled(lambda r: r["timeSeries"][0]["resource"].update(type="cloud_run_job")),
    _spoiled(lambda r: r["timeSeries"][0]["resource"].pop("type")),
    _spoiled(lambda r: r["timeSeries"][0].update(metricKind="DELTA")),
    [],
    "{",
    # A member named twice: which of the two a reader takes is the reader's choice.
    json.dumps(_response())[:-1] + ', "timeSeries": []}',
    json.dumps(_response()).replace('"int64Value": "2"', '"int64Value": "0", "int64Value": "2"', 1),
], ids=["page", "errors", "unreachable", "empty", "no series", "twice", "no revision", "no labels", "no points",
        "two points", "no interval", "no count", "number", "negative", "after", "before", "start not end",
        "partial interval", "null start", "start after end", "time", "a millisecond after", "a nanosecond before",
        "a nanosecond after", "ends before it begins", "another metric", "no metric", "another resource",
        "no resource type", "not a gauge", "list", "not json", "two lists", "two counts"])
def test_an_answer_that_is_not_whole_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], response: Any,
) -> None:
    assert _run(tmp_path, response) == 2
    said = capsys.readouterr()
    assert said.out == "" and said.err.startswith("refused: ")


def test_a_point_with_a_fraction_of_a_second_is_read(tmp_path: Path) -> None:
    response = _response()
    # Trailing zero fractional digits still name the exact aligned endpoint.
    response["timeSeries"][0]["points"][0]["interval"] = {"startTime": "2026-12-21T12:10:00.000Z",
                                                         "endTime": "2026-12-21T12:10:00.000000000Z"}
    assert _run(tmp_path, response) == 0
    # For a GAUGE metric, startTime is optional and defaults to endTime.
    response["timeSeries"][0]["points"][0]["interval"] = {"endTime": "2026-12-21T12:10:00.0Z"}
    response["timeSeries"][0]["metricKind"] = "GAUGE"
    assert _run(tmp_path, response) == 0
    # Points ending before END, even by a nanosecond, are not aligned to END.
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
    # An answer with several points in a series was not aligned over one period.
    old = _revision("trusted-router-settle-drain", 6)
    assert _run(tmp_path, _response(_series("trusted-router-settle-drain", "us-central1", old, 0, 1, 0))) == 2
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
    assert _run(tmp_path, _response(), after=START - dt.timedelta(hours=1), start=START - dt.timedelta(minutes=5)) == 0
    capsys.readouterr()
    # Its last five minutes may have samples yet to come.
    assert _run(tmp_path, _response(), now=END + dt.timedelta(seconds=299)) == 2
    assert "less than five minutes ago" in capsys.readouterr().err
    assert _run(tmp_path, _response(), now=END + dt.timedelta(seconds=300)) == 0
    # A fleet of another size is said so.
    assert _run(tmp_path, _response(), more=("--expect", "4")) == 2


def test_the_runbook_asks_for_what_this_reads() -> None:
    """The command of the runbook's step sums by the three labels that this
    reads, takes the most of the interval, and gives this the same interval."""
    runbook = (Path(__file__).resolve().parents[1] / "docs" / "runbooks" / "fastpath-deploy.md").read_text(
        encoding="utf-8")
    step = runbook[runbook.index("**Gate: no instance with the setting on is left.**"):]
    step = step[:step.index("7. Only then, and no sooner than two hours")]
    for label in ("service_name", "location", "revision_name"):
        assert f"aggregation.groupByFields=resource.labels.{label}" in step
    assert "aggregation.alignmentPeriod=600s" in step
    assert "aggregation.perSeriesAligner=ALIGN_MAX" in step and "aggregation.crossSeriesReducer=REDUCE_SUM" in step
    assert 'interval.startTime=$START' in step and 'interval.endTime=$END' in step
    assert 'scripts/fastpath/instances_left.py --serving serving.txt --after "$DEPLOYED" --start "$START" --end "$END"' in step
    assert "jq" not in step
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
    [program] = re.findall(r"curl -sS --fail https://trustedrouter\.com/fleet\.json \\\n\s*\| python3 -c '([^']*)'", step)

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
