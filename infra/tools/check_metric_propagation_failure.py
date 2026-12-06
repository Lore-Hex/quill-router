"""Did a failed apply fail only on a log-based metric it had just created?

A new log-based metric takes up to ten minutes to reach Cloud Monitoring, and
until it does an alert policy that names it is refused:

    Error: Error creating AlertPolicy: googleapi: Error 404: Cannot find
    metric(s) that match type = "logging.googleapis.com/user/<name>". If a
    metric was created recently, it could take up to 10 minutes to become
    available. Please try again soon.

So a change that adds a metric and a policy over it fails its first apply
(the apply of #3203 did; the same job rerun ten minutes later passed).
infra-apply.yml waits and applies once more, from a fresh plan, on exactly
that failure. This script decides it: it reads the failed apply's output on
stdin and exits 0 only if every diagnostic box in it is whole, the output
reports at least one error, every error is that 404, word for word, for a
metric under logging.googleapis.com/user/, and every metric so named was
created earlier in the same apply, under exactly that name. Anything else
exits 1, and the job fails as it did before the retry existed. A capture cut
short must never pass: the error that forbids the retry may be the part that
is missing.
"""

from __future__ import annotations

import re
import sys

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


def metric_propagation_only(output: str) -> bool:
    lines = ANSI.sub("", output).splitlines()
    if not boxes_whole(lines):
        return False
    summaries = [match.group(1).strip() for line in lines if (match := ERROR.match(line))]
    if not summaries:
        return False
    created = {match.group(1) for line in lines if (match := CREATED.match(line))}
    for summary in summaries:
        match = PROPAGATING.fullmatch(summary)
        if match is None or match.group(1) not in created:
            return False
    return True


def main() -> int:
    # Bytes, decoded here: the box Terraform draws is not ASCII, and the
    # runner's locale should not decide whether a heading is found.
    if metric_propagation_only(sys.stdin.buffer.read().decode("utf-8", "replace")):
        print(
            "The apply failed only because alert policies name log-based metrics it has just created, which"
            " take up to ten minutes to reach Cloud Monitoring. Applying once more after the wait."
        )
        return 0
    print("The apply failed, and not only on a log-based metric it created: no retry.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
