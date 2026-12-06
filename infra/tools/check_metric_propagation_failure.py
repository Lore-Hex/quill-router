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
stdin and exits 0 only if the output reports at least one error, every error
is that 404 for a metric under logging.googleapis.com/user/, and every metric
so named was created earlier in the same apply. Anything else exits 1, and
the job fails as it did before the retry existed.
"""

from __future__ import annotations

import re
import sys

ANSI = re.compile(r"\x1b\[[0-9;]*m")
# A diagnostic's heading. With colour, Terraform draws a box and the heading is
# "│ Error: <summary>"; with -no-color it is "Error: <summary>" alone.
ERROR = re.compile(r"^(?:│\s*)?Error: (.*)$", re.MULTILINE)
PROPAGATING = re.compile(
    r"Error (?:creating|updating) AlertPolicy: googleapi: Error 404: Cannot find metric\(s\) that match type"
    r' = "logging\.googleapis\.com/user/([^"/]+)"\.'
)
# google_logging_metric's id is the metric's name.
CREATED = re.compile(
    r"^google_logging_metric\.\S+: Creation complete after \S+ \[id=(?:[^\]]*/)?([^\]/]+)\]$", re.MULTILINE
)


def metric_propagation_only(output: str) -> bool:
    text = ANSI.sub("", output)
    errors = ERROR.findall(text)
    if not errors:
        return False
    created = set(CREATED.findall(text))
    for error in errors:
        match = PROPAGATING.match(error)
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
