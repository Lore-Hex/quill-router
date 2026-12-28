"""Give the vulnerabilities a pull request introduces a line of its diff.

Code scanning counts a finding against a pull request, and fails its
osv-scanner check for a high or critical one, only when the finding's line is
in the pull request's diff. OSV-Scanner names a manifest and no line, so none
would count, and the check would pass whatever a pull request added, as it did
at first on #4130.

The scan-pr job of .github/workflows/dependency-scan.yml runs this on the pull
request's merge commit when its comparison with the base branch fails:

    osv_changed_lines.py results.sarif introduced.sarif > located.sarif

results.sarif has every vulnerability, introduced.sarif only those that the
comparison found new. The output is all of results.sarif, and there each new
one is at the line, of those the pull request adds to its manifest, that names
the package best. The others keep no line, so the check counts neither main's
backlog nor an advisory published since main's last scan. A new one whose
manifest gained no line keeps none either. Once it finds a new one anywhere,
the comparison takes all those of a renamed manifest for new.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from functools import cache
from pathlib import Path
from typing import Any


def findings(sarif: dict[str, Any]) -> list[dict[str, Any]]:
    return [finding for run in sarif["runs"] for finding in run["results"] or []]


def fingerprint(finding: dict[str, Any]) -> str:
    """OSV-Scanner's hash of the vulnerability, the manifest and the package's version."""
    return finding["partialFingerprints"]["primaryLocationLineHash"]


@cache
def added_lines(manifest: str) -> list[tuple[int, str]]:
    """The number and the text of each line of this file that HEAD, a pull
    request's merge commit, adds to its first parent, the base branch. Blame
    puts "^" before a line that the base has, in a renamed file as well."""
    if not Path(manifest).is_file():  # for a vendored library, OSV-Scanner names its directory
        return []
    blame = subprocess.run(["git", "blame", "-s", "--first-parent", "HEAD^1..HEAD", "--", manifest],  # noqa: S603, S607
                           capture_output=True, check=True).stdout.decode(errors="replace")
    lines = enumerate(blame.split("\n")[:-1], 1)
    return [(number, line.partition(") ")[2]) for number, line in lines if not line.startswith("^")]


def plain(name: str) -> str:
    """google-cloud-storage and google_cloud_storage, its name in a wheel's, alike."""
    return re.sub(r"[-_.]+", "-", name.lower())


def best_line(finding: dict[str, Any], lines: list[tuple[int, str]]) -> int:
    """The first line with the package's name and version, or else with its
    name, or else with its version, or else the first."""
    # "Package 'pillow@13.0.0' is vulnerable to 'CVE-2026-137940' (also ..."
    package, _, version = finding["message"]["text"].split("'")[1].rpartition("@")
    return max(lines, key=lambda line: (plain(package) in plain(line[1]), plain(version) in plain(line[1])))[0]


def main(results: str, introduced: str) -> None:
    sarif = json.loads(Path(results).read_text())
    new = {fingerprint(finding) for finding in findings(json.loads(Path(introduced).read_text()))}
    for finding in findings(sarif):
        if fingerprint(finding) in new:
            place = finding["locations"][0]["physicalLocation"]
            manifest = place["artifactLocation"]["uri"]
            if lines := added_lines(manifest):
                place["region"] = {"startLine": best_line(finding, lines)}
            print(f"{manifest}:{place.get('region', {}).get('startLine', '-')}: {finding['message']['text']}", file=sys.stderr)
    json.dump(sarif, sys.stdout)


if __name__ == "__main__":
    main(*sys.argv[1:])
