"""Says whether an instance of any revision but the one that serves is left
(docs/runbooks/fastpath-deploy.md, "Stopping, and going back", step 6).

    instances_left.py --serving FILE --after T --start S --end E [--expect 5] < RESPONSE

RESPONSE is Cloud Monitoring's answer for run.googleapis.com/container/instance_count
over S to E: the most instances in it of each service, region and revision.
FILE has the lines of the loop that reads where requests go, as it printed
them: `service/region revision ...`. T is when the last deploy ended.

The read is refused (exit 2), and shows nothing, when the answer is not whole
(another page, an error of the query's, a place that could not be reached),
when it is of another metric or not a gauge, when a series does not have one
aligned point ending at E or has no count, when the interval began before the
last deploy ended, when it is shorter than ten minutes, and when it ends less
than five minutes ago, whose samples may not have arrived: an instance that the
answer left out is not one that is gone.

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

INSTANT = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z"
POINT_TIME = re.compile(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}))?Z")
METRIC = "run.googleapis.com/container/instance_count"
RESOURCE = "cloud_run_revision"
NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
# A whole response says nothing under these.
NOT_WHOLE = ("nextPageToken", "executionErrors", "unreachable")
# Samples of the last minutes may not have arrived.
SETTLED_SECONDS = 300
# An instance is sampled once a minute: a shorter time could have no sample of one.
INTERVAL_SECONDS = 600

# A time and what is after its second, in nanoseconds: nothing is cut off, so a
# point a part of a second past the end is past it.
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


def read_response(data: Any, *, start: dt.datetime, end: dt.datetime) -> dict[tuple[str, str, str], int]:
    """The most instances of each service, region and revision in the interval."""
    if not isinstance(data, dict):
        raise Refused("the response is not a JSON object")
    for name in NOT_WHOLE:
        if data.get(name):
            raise Refused(f"the response is not whole: it has {name}")
    series = data.get("timeSeries")
    if not isinstance(series, list) or not series:
        raise Refused("the response has no time series: nothing was read")
    most: dict[tuple[str, str, str], int] = {}
    for entry in series:
        resource = entry.get("resource") if isinstance(entry, dict) else None
        metric = entry.get("metric") if isinstance(entry, dict) else None
        labels = resource.get("labels") if isinstance(resource, dict) else None
        if not isinstance(resource, dict) or not isinstance(labels, dict):
            raise Refused("a time series without its resource's labels")
        # An answer to another query has series and labels too.
        if not isinstance(metric, dict) or metric.get("type") != METRIC or resource.get("type") != RESOURCE:
            raise Refused("a time series that is not of a revision's instances")
        if "metricKind" in entry and entry["metricKind"] != "GAUGE":
            raise Refused("a time series that is not a gauge")
        names = [labels.get(name) for name in ("service_name", "location", "revision_name")]
        if not all(isinstance(name, str) and NAME.fullmatch(name) for name in names):
            raise Refused(f"a time series that does not say whose it is: {labels!r}")
        key = (str(names[0]), str(names[1]), str(names[2]))
        if key in most:
            raise Refused(f"two time series of {'/'.join(key)}: the answer was not summed by revision")
        # run.googleapis.com/container/instance_count is a GAUGE metric. With
        # ALIGN_MAX over one 600 s alignment period on (start, end], Cloud
        # Monitoring returns one point per series at the end of that period:
        # endTime is end, and startTime equals endTime (or is omitted, which
        # defaults to endTime). A series with another number of points or a
        # point at another time does not match the runbook's query.
        points = entry.get("points")
        if not isinstance(points, list) or len(points) != 1:
            raise Refused(f"{'/'.join(key)} does not have one aligned point")
        point = points[0]
        interval = point.get("interval") if isinstance(point, dict) else None
        value = point.get("value") if isinstance(point, dict) else None
        if not isinstance(interval, dict) or not isinstance(value, dict):
            raise Refused(f"{'/'.join(key)} has a point without its interval or value")
        ends = _point_time(interval.get("endTime"))
        begins = _point_time(interval.get("startTime", interval.get("endTime")))
        if ends != (end, 0):
            raise Refused(f"{'/'.join(key)} has a point that does not end at the interval's end")
        if begins != ends:
            raise Refused(f"{'/'.join(key)} has a point whose start time is not its end time")
        count = value.get("int64Value")
        if not isinstance(count, str) or not re.fullmatch(r"\d{1,9}", count):
            raise Refused(f"{'/'.join(key)} has a point without a count")
        most[key] = int(count)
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
    args = parser.parse_args(argv)
    try:
        after, start, end = instant(args.after), instant(args.start), instant(args.end)
        if not after <= start < end:
            raise Refused("the interval begins before the last deploy ended, or does not end after it begins")
        if (end - start).total_seconds() < INTERVAL_SECONDS:
            raise Refused("the interval is shorter than ten minutes")
        if (now() - end).total_seconds() < SETTLED_SECONDS:
            raise Refused("the interval ends less than five minutes ago: its samples may not have arrived")
        with open(args.serving, encoding="utf-8") as fh:
            serving = read_serving(fh.read().split("\n"), expect=args.expect)
        try:
            data = json.load(stdin if stdin is not None else sys.stdin, object_pairs_hook=_members)
        except ValueError as exc:
            raise Refused("the response is not JSON") from exc
        result = close(serving, read_response(data, start=start, end=end))
    except (Refused, OSError, UnicodeDecodeError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=1, sort_keys=True))
    return 1 if result["faults"] else 0


if __name__ == "__main__":
    sys.exit(main())
