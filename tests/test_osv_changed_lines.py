"""GitHub's osv-scanner check on a pull request: what the scan-pr job uploads for it."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import yaml

from tests.patience import HANG

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ".github/workflows/dependency-scan.yml"
JOBS = yaml.safe_load((ROOT / WORKFLOW).read_text())["jobs"]

UV_LOCK = """version = 1

[[package]]
name = "certifi"
version = "{certifi}"
sdist = {{ url = "https://files.pythonhosted.org/certifi-{certifi}.tar.gz" }}

[[package]]
name = "google-cloud-storage"
version = "{storage}"
sdist = {{ url = "https://files.pythonhosted.org/google_cloud_storage-{storage}.tar.gz" }}

[[package]]
name = "pillow"
version = "13.0.0"
sdist = {{ url = "https://files.pythonhosted.org/pillow-13.0.0.tar.gz" }}
"""
TEMPLATES = "# jinja2 renders these.\nboto3>=1.35.0\ncertifi>=2026.10.23\npsycopg>=3.3.6\n"


def test_a_pull_request_uploads_in_the_category_of_mains_results() -> None:
    # GitHub compares the two only within one category, and gives an upload
    # that names none the workflow's path and the job's name. While they
    # differed, the check of every pull request was neutral.
    categories = {name: step["with"].get("category", f"{WORKFLOW}:{name}") for name, job in JOBS.items()
                  for step in job["steps"] if step.get("uses", "").startswith("github/codeql-action/upload-sarif@")}
    assert categories == {"scan-full": f"{WORKFLOW}:scan-full", "scan-pr": f"{WORKFLOW}:scan-full"}


def test_the_base_is_scanned_after_the_pull_request() -> None:
    # An advisory that comes out between them is then only in the base's. All
    # output is in .git, where no file that the pull request commits can take
    # its place.
    steps = [step.get("run") or re.findall(r"--output=(.*)", step["with"].get("scan-args", "")) for step in JOBS["scan-pr"]["steps"]]
    assert steps[1:5] == [[".git/new-results.json"], "git checkout -f HEAD^1", [".git/old-results.json"], 'git checkout -f "$GITHUB_SHA"']
    assert steps[6:8] == [[".git/introduced.sarif"], [".git/results.sarif"]]


def finding(package: str, manifest: str) -> dict:
    """As OSV-Scanner 2.7.0 writes one: a manifest, and no line."""
    return {
        "ruleId": "CVE-2020-14343", "ruleIndex": 0, "level": "warning",
        "message": {"text": f"Package '{package}' is vulnerable to 'CVE-2020-14343' (also known as "
                            "'PYSEC-2021-142', 'GHSA-8q59-q68h-6hv4')."},
        "locations": [{"physicalLocation": {"artifactLocation": {"uri": manifest}}}],
        "partialFingerprints": {"primaryLocationLineHash": f"CVE-2020-14343:{manifest}:{package}"},
    }


def test_only_what_the_pull_request_adds_gets_a_line(tmp_path: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",  # noqa: S603, S607
                        "-c", "commit.gpgsign=false", *args], cwd=tmp_path, check=True, capture_output=True, timeout=HANG)

    def commit(files: dict[str, str]) -> None:
        for path, text in files.items():
            (tmp_path / path).parent.mkdir(exist_ok=True)
            (tmp_path / path).write_text(text, "latin-1")
        git("add", "--all")
        git("commit", "--quiet", "--message=.")

    git("init", "--quiet", "--initial-branch=main")
    commit({"requirements.txt": "boto3>=1.35.0\n", "uv.lock": UV_LOCK.format(certifi="2026.10.23", storage="3.15.0"),
            "go.mod": "module x\n", "old.txt": TEMPLATES})
    git("checkout", "--quiet", "-b", "change")
    # Renamed in two commits, so only main's side of the merge shows that it is.
    git("rm", "--quiet", "old.txt")
    commit({"requirements.txt": "boto3>=1.35.0\n# Café.\npyyaml==5.3\n", "new é/requirements.txt": "# Clients.\nrequests==2.19.0\n"})
    commit({"uv.lock": UV_LOCK.format(certifi="2026.12.1", storage="3.1.0"), "jinja2.txt": TEMPLATES + "# Old.\njinja2==2.10\n"})
    # Main moves on, so the merge commit's lines are not the branch's, and one that names pyyaml is main's.
    git("checkout", "--quiet", "main")
    commit({"requirements.txt": "types-PyYAML>=6.0.12\nboto3>=1.35.0\n"})
    git("merge", "--quiet", "--no-ff", "--message=.", "change")

    introduced = {
        ("pyyaml@5.3.0", "requirements.txt"): "pyyaml==5.3",
        ("requests@2.19.0", "new é/requirements.txt"): "requests==2.19.0",
        ("google-cloud-storage@3.1.0", "uv.lock"):
            'sdist = { url = "https://files.pythonhosted.org/google_cloud_storage-3.1.0.tar.gz" }',
        # Main has another line that names it, in the file that the pull request renames.
        ("jinja2@2.10.0", "jinja2.txt"): "jinja2==2.10",
        # One that another requirement brings along: no line names it, so the first added one.
        ("idna@3.9.0", "new é/requirements.txt"): "# Clients.",
        # A vendored library is in a directory.
        ("https://github.com/madler/zlib@1.2.11", "new é"): None,
        # The pull request did not touch this file.
        ("golang.org/x/net@0.1.0", "go.mod"): None,
    }
    # Main has this one too, though the pull request changes its manifest.
    expected = introduced | {("pillow@13.0.0", "uv.lock"): None}

    for name, found in (("results.sarif", expected), ("introduced.sarif", introduced)):
        (tmp_path / name).write_text(json.dumps({"runs": [{"results": [finding(*key) for key in found]}]}))
    output = subprocess.run(  # noqa: S603
        [sys.executable, str(ROOT / "scripts/ci/osv_changed_lines.py"), "results.sarif", "introduced.sarif"],
        cwd=tmp_path, check=True, capture_output=True, text=True, timeout=HANG).stdout

    results = json.loads(output)["runs"][0]["results"]
    regions = [result["locations"][0]["physicalLocation"].pop("region", None) for result in results]
    assert results == [finding(*key) for key in expected]  # all of them, otherwise unchanged
    assert [region and (tmp_path / manifest).read_text("latin-1").split("\n")[region["startLine"] - 1]
            for region, (_, manifest) in zip(regions, expected, strict=True)] == list(expected.values())
