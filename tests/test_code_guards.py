"""Each guard that a model's claim rests on stands in the code (proofs/code_guards.py)."""

from __future__ import annotations

import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml

from proofs import code_guards

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/proofs-code-guards.yml"


@pytest.mark.parametrize("arguments", [[], ["--self-test"]], ids=["the tables", "the script"])
def test_code_guards(arguments: list[str]) -> None:
    ran = subprocess.run(  # noqa: S603 - this repository's own script
        [sys.executable, "proofs/code_guards.py", *arguments], cwd=ROOT, capture_output=True, text=True)
    assert ran.returncode == 0, ran.stdout + ran.stderr


@pytest.mark.parametrize("arguments, says", [
    (["--shard=6/6"], "there is no shard 6/6"), (["--shard=-1/6"], "there is no shard -1/6"),
    (["--action=NoSuchAction"], "that is no place at all"),
])
def test_a_run_of_no_place_is_refused(arguments: list[str], says: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as refused:
        code_guards.main(["--plant", *arguments])
    assert refused.value.code == 2 and says in capsys.readouterr().err


def test_every_table_is_one_that_the_readme_and_the_script_name() -> None:
    tables = sorted(path.name.removesuffix(".code.toml") for path in (ROOT / "proofs").glob("*.code.toml"))
    readme = (ROOT / "proofs/README.md").read_text()
    assert tables == list(code_guards.SPECS) == sorted(set(re.findall(r"\| `(\w+)\.code\.toml` \|", readme)))


def test_the_workflow_takes_out_every_guard() -> None:
    job = yaml.safe_load(WORKFLOW.read_text())["jobs"]["plant"]
    (asked,) = re.findall(r"--shard \$\{\{ matrix\.shard \}\}/(\d+)", job["steps"][-1]["run"])
    assert job["strategy"]["matrix"]["shard"] == list(range(int(asked)))


def _starts(path: str, pattern: str) -> bool:
    """Whether a workflow's path filter takes a path: there `*` stops at a slash."""
    parts = re.split(r"(\*\*|\*)", pattern)
    return bool(re.fullmatch("".join({"**": ".*", "*": "[^/]*"}.get(part, re.escape(part)) for part in parts), path))


def test_the_guards_are_taken_out_again_when_a_file_that_a_table_names_changes() -> None:
    started_by = yaml.safe_load(WORKFLOW.read_text())[True]  # `on`, as YAML reads it
    paths = started_by["push"]["paths"]
    assert started_by["pull_request"]["paths"] == paths
    tables = sorted((ROOT / "proofs").glob("*.code.toml"))
    places = [place for table in tables for place in tomllib.loads(table.read_text())["place"] if "outside" not in place]
    named = {place["file"] for place in places}
    for place in places:
        where = ROOT / place["test"].partition("::")[0].partition(" ")[0]
        files = [where] if where.is_file() else list(where.glob("*.go"))
        assert files, place["test"]
        named |= {str(file.relative_to(ROOT)) for file in files}
    assert named and not [name for name in named if not any(_starts(name, path) for path in paths)]
    assert not _starts("fastpath/internal/store/close.go", "fastpath/*")
