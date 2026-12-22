"""Says whether an instance of any revision but the one that serves is left
(docs/runbooks/fastpath-deploy.md, "Stopping, and going back", step 6).

    instances_left.py --serving FILE --after T --start S --end E [--expect 5] [--project P] < RESPONSE

RESPONSE is Cloud Monitoring's answer for run.googleapis.com/container/instance_count
over S to E, aligned in 60-second periods with ALIGN_MAX and summed by service,
region and revision. FILE has the lines of the loop that reads where requests
go, as it printed them: `service/region revision ...`. T is when the last
deploy ended. The answer is of production's project unless P names another.

The read is refused (exit 2), and shows nothing, when the answer is not whole
(another page, an error of the query's, a place that could not be reached, a
member that an answer of the query has not), when a series is of another
metric, resource or project, is not summed as the query sums (it has a label
of the metric's, as the instances' state, or another of the resource's), or
does not declare metricKind GAUGE and valueType INT64, when a series has no
points, two points of one minute, a point outside the interval's minutes, a
point whose start is not its end, or a value that is not an int64Value count
alone, when some minute of the interval has no point from any revision that
serves, when the interval began before the last deploy ended, when it is
shorter than ten minutes or not a whole number of minutes, and when it ends
less than five minutes ago, whose samples may not have arrived: an instance
that the answer left out is not one that is gone.

Exit 1 is a read that was made and does not pass: an instance of another
revision, an instance of a service or region that the loop did not print, or
no instance of a revision that serves, which says that the read is of another
time than the loop's lines. 0 is one that passes.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
from collections.abc import Callable, Iterable, Sequence
from typing import Any, TextIO

INSTANT = r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z"
POINT_TIME = re.compile(r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})(?:\.([0-9]{1,9}))?Z")
METRIC = "run.googleapis.com/container/instance_count"
# What Cloud Monitoring says the values of that metric's answer are: a count.
UNIT = "1"
# docs/runbooks/fastpath-deploy.md: production's project in the monitoring URL.
PROJECT = "quill-cloud-proxy"
RESOURCE = "cloud_run_revision"
NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
# Cloud Monitoring populates these when more pages remain, part of the query
# failed, or a scoped location could not be queried. A whole response leaves
# all three absent or empty.
NOT_WHOLE = ("nextPageToken", "executionErrors", "unreachable")
# What each of them is in an answer that is whole and has it all the same: empty, and of its kind.
NOT_WHOLE_EMPTY: tuple[Any, ...] = ("", [], [])
# The members of a time series of an answer, and the labels that the runbook's
# query sums by. Cloud Monitoring adds the project's.
SERIES_MEMBERS = frozenset({"metric", "metricKind", "points", "resource", "valueType"})
SUMMED_BY = frozenset({"service_name", "location", "revision_name"})
# Cloud Monitoring samples of the last minutes may not have arrived yet.
SETTLED_SECONDS = 300
# The query aligns into 60-second periods; at least ten whole minutes are needed
# so a live revision has several chances to be sampled.
PERIOD_SECONDS = 60
INTERVAL_SECONDS = 600

# A time and what is after its second, in nanoseconds: nothing is cut off, so a
# point a part of a second off a minute boundary is refused.
Moment = tuple[dt.datetime, int]

Key = tuple[str, str]


class Refused(Exception):
    """The read cannot show what it is asked to."""


def instant(text: str) -> dt.datetime:
    if not re.fullmatch(INSTANT, text):
        raise Refused(f"not a time as 2026-01-02T03:04:05Z: {text!r}")
    try:
        return dt.datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.UTC)
    except ValueError as exc:
        raise Refused(f"not a time: {text!r}") from exc


def _interval_minutes(start: dt.datetime, end: dt.datetime) -> frozenset[Moment]:
    """The aligned minute endpoints of (start, end] for a 60-second alignment period."""
    # Cloud Monitoring aligns (start, end] into 60-second periods ending at
    # end minus k minutes for k from 0 to minutes - 1, with no point at start.
    # Requiring a whole number of minutes gives exact endpoints to the nanosecond.
    span = end - start
    if span < dt.timedelta(seconds=INTERVAL_SECONDS):
        raise Refused("the interval is shorter than ten minutes")
    if span % dt.timedelta(seconds=PERIOD_SECONDS) != dt.timedelta(0):
        raise Refused("the interval is not a whole number of minutes")
    count = span // dt.timedelta(seconds=PERIOD_SECONDS)
    return frozenset((end - dt.timedelta(minutes=k), 0) for k in range(count))


def _point_time(raw: Any) -> Moment:
    found = POINT_TIME.fullmatch(raw) if isinstance(raw, str) else None
    if not found:
        raise Refused(f"a point's time that is not one: {raw!r}")
    try:
        second = dt.datetime.strptime(found[1], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=dt.UTC)
    except ValueError as exc:
        raise Refused(f"a point's time that is not one: {raw!r}") from exc
    return second, int(f"{found[2] or '':0<9}")


def _members(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    names = [name for name, _ in pairs]
    if len(set(names)) != len(names):
        raise Refused("the response names a member of an object twice")
    return dict(pairs)


def read_serving(lines: Iterable[str], *, expect: int) -> dict[Key, str]:
    """The revision that serves each service and region, from the loop's lines."""
    serving: dict[Key, str] = {}
    for number, raw in enumerate(lines, 1):
        words = raw.split()
        if not words:
            continue
        place = words[0].split("/")
        if len(words) < 2 or len(place) != 2 or not all(NAME.fullmatch(word) for word in (*place, words[1])):
            raise Refused(f"line {number} of the serving revisions: not `service/region revision`")
        key = (place[0], place[1])
        if key in serving:
            raise Refused(f"line {number} of the serving revisions: {words[0]} is named twice")
        serving[key] = words[1]
    if len(serving) != expect:
        raise Refused(f"{len(serving)} serving revisions are named, and {expect} are expected")
    return serving


def read_response(
    data: Any, *, start: dt.datetime, end: dt.datetime, serving: dict[Key, str], project: str = PROJECT,
) -> dict[tuple[str, str, str], int]:
    """The most instances of each service, region and revision in the interval."""
    expected = _interval_minutes(start, end)
    if not isinstance(data, dict):
        raise Refused("the response is not a JSON object")
    for name, empty in zip(NOT_WHOLE, NOT_WHOLE_EMPTY, strict=True):
        # Empty and of its kind, or not there: a 0 or a null in its place is no answer of the query's.
        if name in data and (type(data[name]) is not type(empty) or data[name] != empty):
            raise Refused(f"the response is not whole: it has {name}")
    extra = sorted(set(data) - {"timeSeries", "unit", *NOT_WHOLE})
    if extra:
        raise Refused(f"the response has {extra[0]}, which a whole answer of the query has not")
    # Cloud Monitoring says what the values of an answer are. A count of
    # instances is a bare number; series of other or of differing units are
    # another answer.
    if data.get("unit") != UNIT:
        raise Refused(f"the response does not say that its values are counts: its unit is not {UNIT!r}")
    series = data.get("timeSeries")
    if not isinstance(series, list) or not series:
        raise Refused("the response has no time series: nothing was read")
    most: dict[tuple[str, str, str], int] = {}
    covered: set[Moment] = set()
    for entry in series:
        if not isinstance(entry, dict):
            raise Refused("a time series that is not a JSON object")
        resource = entry.get("resource")
        metric = entry.get("metric")
        labels = resource.get("labels") if isinstance(resource, dict) else None
        if not isinstance(resource, dict) or not isinstance(labels, dict):
            raise Refused("a time series without its resource's labels")
        # Cloud Monitoring sets metric.type, resource.type, metricKind and
        # valueType on every series. run.googleapis.com/container/instance_count
        # on cloud_run_revision is always a GAUGE with INT64 values, so a series
        # missing or differing on any of these came from another query.
        if not isinstance(metric, dict) or metric.get("type") != METRIC or resource.get("type") != RESOURCE:
            raise Refused("a time series that is not of a revision's instances")
        # The query sums over everything but the service, the region and the
        # revision. A series with a label of the metric's, or another of the
        # resource's, is of a part of a revision's instances: of those in
        # one state, say.
        if (
            set(entry) != SERIES_MEMBERS
            or set(metric) != {"type"}
            or set(resource) != {"type", "labels"}
            or set(labels) != SUMMED_BY | {"project_id"}
        ):
            raise Refused("a time series that is not summed as the runbook's query sums: it answers another question")
        if not project or labels["project_id"] != project:
            raise Refused(f"a time series that is not of project {project!r}")
        if entry.get("metricKind") != "GAUGE":
            raise Refused("a time series that is not declared a gauge")
        if entry.get("valueType") != "INT64":
            raise Refused("a time series whose valueType is not INT64")
        names = [labels.get(name) for name in ("service_name", "location", "revision_name")]
        if not all(isinstance(name, str) and NAME.fullmatch(name) for name in names):
            raise Refused(f"a time series that does not say whose it is: {labels!r}")
        key = (str(names[0]), str(names[1]), str(names[2]))
        # REDUCE_SUM grouped by service_name, location and revision_name emits
        # at most one series per revision.
        if key in most:
            raise Refused(f"two time series of {'/'.join(key)}: the answer was not summed by revision")
        # With ALIGN_MAX and a 60-second alignmentPeriod on (start, end], Cloud
        # Monitoring returns one point for each minute in which the revision had
        # a sample, with endTime at end minus k minutes (0 <= k < minutes, none
        # at start). Because this is a GAUGE metric, startTime equals endTime
        # (or is omitted, which defaults to endTime). A revision with no sample
        # in the interval has no series, so every returned series has at least
        # one point and at most one point per minute.
        points = entry.get("points")
        if not isinstance(points, list) or not points:
            raise Refused(f"{'/'.join(key)} has no points")
        seen: set[Moment] = set()
        peak = -1
        for point in points:
            interval = point.get("interval") if isinstance(point, dict) else None
            value = point.get("value") if isinstance(point, dict) else None
            if not isinstance(interval, dict) or not isinstance(value, dict):
                raise Refused(f"{'/'.join(key)} has a point without its interval or value")
            # A point of this query is an interval and a value, and its interval
            # an end and, written or not, a start. A member more is of an answer
            # to another question.
            if set(point) != {"interval", "value"} or not {"endTime"} <= set(interval) <= {"startTime", "endTime"}:
                raise Refused(f"{'/'.join(key)} has a point that is not as the runbook's query gives it")
            ends = _point_time(interval.get("endTime"))
            begins = _point_time(interval.get("startTime", interval.get("endTime")))
            if ends not in expected:
                raise Refused(f"{'/'.join(key)} has a point outside the interval's minutes")
            if begins != ends:
                raise Refused(f"{'/'.join(key)} has a point whose start time is not its end time")
            if ends in seen:
                raise Refused(f"{'/'.join(key)} has two points at one minute")
            seen.add(ends)
            # Cloud Monitoring encodes an INT64 TypedValue with int64Value as
            # its only member, serialized in JSON as a decimal string.
            if set(value) != {"int64Value"}:
                raise Refused(f"{'/'.join(key)} has a point whose value is not int64Value alone")
            count = value["int64Value"]
            if not isinstance(count, str) or not re.fullmatch(r"0|[1-9][0-9]{0,8}", count):
                raise Refused(f"{'/'.join(key)} has a point without a count")
            peak = max(peak, int(count))
        most[key] = peak
        if serving.get((key[0], key[1])) == key[2]:
            covered |= seen
    # A GAUGE point is instantaneous (startTime equals endTime), so a single
    # point at end carries no proof of how long the query interval was. A
    # shorter query ending at end only returns points in that shorter span.
    # Requiring every minute of (start, end] to appear in at least one serving
    # revision's series establishes coverage of the whole interval while
    # allowing a serving revision in a region with no minimum instances to miss
    # some minutes.
    missing = sorted(expected - covered)
    if missing:
        first = missing[0][0].strftime("%Y-%m-%dT%H:%M:%SZ")
        raise Refused(
            f"no serving revision has a point for {first} ({len(missing)} of {len(expected)} minutes missing)"
        )
    return most


def close(serving: dict[Key, str], most: dict[tuple[str, str, str], int]) -> dict[str, Any]:
    left = sorted(
        [service, region, revision, count]
        for (service, region, revision), count in most.items()
        if count > 0 and serving.get((service, region)) != revision
    )
    unknown = sorted({f"{service}/{region}" for service, region, _, _ in left if (service, region) not in serving})
    unseen = sorted(
        f"{service}/{region}" for (service, region), revision in serving.items()
        if most.get((service, region, revision), 0) <= 0
    )
    faults = [f"{service}/{region}: {count} of {revision} left" for service, region, revision, count in left]
    faults += [f"{place}: has instances, and the loop printed no line for it" for place in unknown]
    faults += [f"{place}: no instance of the revision that serves, so this is not a read of now" for place in unseen]
    return {"serving": len(serving), "left": left, "faults": faults}


def main(
    argv: Sequence[str] | None = None, *, stdin: TextIO | None = None,
    now: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC),
) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--serving", required=True)
    parser.add_argument("--after", required=True)
    parser.add_argument("--start", required=True)
    parser.add_argument("--end", required=True)
    parser.add_argument("--expect", type=int, default=5)
    parser.add_argument("--project", default=PROJECT)
    args = parser.parse_args(argv)
    try:
        after, start, end = instant(args.after), instant(args.start), instant(args.end)
        if not after <= start < end:
            raise Refused("the interval begins before the last deploy ended, or does not end after it begins")
        _interval_minutes(start, end)
        if (now() - end).total_seconds() < SETTLED_SECONDS:
            raise Refused("the interval ends less than five minutes ago: its samples may not have arrived")
        with open(args.serving, encoding="utf-8") as fh:
            serving = read_serving(fh.read().split("\n"), expect=args.expect)
        try:
            data = json.load(stdin if stdin is not None else sys.stdin, object_pairs_hook=_members)
        except ValueError as exc:
            raise Refused("the response is not JSON") from exc
        result = close(serving, read_response(data, start=start, end=end, serving=serving, project=args.project))
    except (Refused, OSError, UnicodeDecodeError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=1, sort_keys=True))
    return 1 if result["faults"] else 0


if __name__ == "__main__":
    sys.exit(main())
