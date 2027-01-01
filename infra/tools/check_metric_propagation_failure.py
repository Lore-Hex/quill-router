"""Did a failed apply fail only on a log-based metric it had just created?

A new log-based metric takes up to ten minutes to reach Cloud Monitoring, and
until it does an alert policy that names it is refused:

    Error: Error creating AlertPolicy: googleapi: Error 404: Cannot find
    metric(s) that match type = "logging.googleapis.com/user/<name>". If a
    metric was created recently, it could take up to 10 minutes to become
    available. Please try again soon.

A policy whose condition is PromQL is refused in other words (the apply of
#4268), with the metric under its PromQL name:

    Error: Error creating AlertPolicy: googleapi: Error 400: The following
    PromQL metric(s) are invalid:  logging_googleapis_com:user_<name>_sum

So a change that adds a metric and a policy over it fails its first apply
(the apply of #3203 did; the same job rerun ten minutes later passed).
infra-apply.yml waits and applies once more, from a fresh plan, on exactly
that failure. This script decides it: it reads the failed apply's output on
stdin, and the plan that was applied as JSON from the file it is given. It
exits 0 only if the output ends with a whole line, every diagnostic box in it
is whole, it reports at least one error, every error is one of those two, word
for word, for one metric under logging.googleapis.com/user/, and every metric
so named was created earlier in the same apply, under exactly that name. In
PromQL a distribution is read by its series (_sum, _count, _bucket), and no
other metric has one: the plan says which kind a metric is, and a policy that
names a series the metric never has is refused for good. Anything else exits 1,
and the job fails as it did before the retry existed. A capture cut short must
never pass: the error that forbids the retry may be the part that is missing.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

ANSI = re.compile(r"\x1b\[[0-9;]*m")
# With colour, Terraform draws a box round each diagnostic: a line "╷", lines
# that start "│" (the first is the heading, "│ Error: <summary>"), and a line
# "╵". With -no-color it draws no box and the heading is "Error: <summary>".
# The summary may be empty, and an empty one is still an error.
BOX_TOP, BOX_SIDE, BOX_BOTTOM = "╷", "│", "╵"
ERROR = re.compile(r"^(?:│\s*)?Error:(.*)$")
# The provider's wording: "Error creating AlertPolicy: %s" and "Error updating
# AlertPolicy %q: %s" (the policy's id), then the API's message, whole.
PROPAGATING = re.compile(
    r'Error (?:creating AlertPolicy|updating AlertPolicy "[^"]+"): googleapi: Error 404: Cannot find metric\(s\)'
    r' that match type = "logging\.googleapis\.com/user/([^"]+)"\. If a metric was created recently, it could'
    r" take up to 10 minutes to become available\. Please try again soon\."
)
# The same refusal of a PromQL condition, for one metric. PromQL writes each
# character of a metric's name that it does not take as "_", and adds the
# series of a distribution that the query reads. The name ends the message, so
# nothing in the message says that it is whole: the line has to be.
PROMQL_PROPAGATING = re.compile(
    r'Error (?:creating AlertPolicy|updating AlertPolicy "[^"]+"): googleapi: Error 400: The following PromQL'
    r" metric\(s\) are invalid:\s+logging_googleapis_com:user_([A-Za-z0-9_]+)"
)
DISTRIBUTION_SERIES = ("_sum", "_count", "_bucket")
# google_logging_metric's id is the metric's name, kept whole: a name may hold
# "/" (nginx/requests), and the 404 names the metric by its whole name too.
CREATED = re.compile(r"^google_logging_metric\.\S+: Creation complete after \S+ \[id=([^\]]+)\]$")


def boxes_whole(lines: list[str]) -> bool:
    """Every box is opened, closed, and not opened again inside itself."""
    inside = False
    for line in lines:
        if line.startswith(BOX_TOP):
            if inside:
                return False
            inside = True
        elif line.startswith(BOX_BOTTOM):
            if not inside:
                return False
            inside = False
        elif line.startswith(BOX_SIDE) and not inside:
            return False
    return not inside


def distributions(plan: Any) -> set[str]:
    """The names of the plan's log-based metrics whose values are distributions."""
    names = set()
    for change in plan.get("resource_changes") or []:
        after = change["change"].get("after") or {}
        if change["type"] == "google_logging_metric" and any(
            descriptor.get("value_type") == "DISTRIBUTION" for descriptor in after.get("metric_descriptor") or []
        ):
            names.add(after["name"])
    return names


def promql_names(metric: str, distribution: bool) -> set[str]:
    name = re.sub(r"[^A-Za-z0-9_]", "_", metric)
    return {name + series for series in DISTRIBUTION_SERIES} if distribution else {name}


def metric_propagation_only(output: str, plan: Any) -> bool:
    if not output.endswith("\n"):
        return False
    lines = ANSI.sub("", output).splitlines()
    if not boxes_whole(lines):
        return False
    summaries = [match.group(1).strip() for line in lines if (match := ERROR.match(line))]
    if not summaries:
        return False
    created = {match.group(1) for line in lines if (match := CREATED.match(line))}
    of_distributions = distributions(plan)
    in_promql = {name for metric in created for name in promql_names(metric, metric in of_distributions)}
    for summary in summaries:
        if match := PROPAGATING.fullmatch(summary):
            known = match.group(1) in created
        elif match := PROMQL_PROPAGATING.fullmatch(summary):
            known = match.group(1) in in_promql
        else:
            return False
        if not known:
            return False
    return True


def main() -> int:
    plan = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    # Bytes, decoded here: the box Terraform draws is not ASCII, and the
    # runner's locale should not decide whether a heading is found.
    if metric_propagation_only(sys.stdin.buffer.read().decode("utf-8", "replace"), plan):
        print(
            "The apply failed only because alert policies name log-based metrics it has just created, which"
            " take up to ten minutes to reach Cloud Monitoring. Applying once more after the wait."
        )
        return 0
    print("The apply failed, and not only on a log-based metric it created: no retry.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
