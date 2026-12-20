"""Each guard that a model's claim rests on stands in the code (proofs/code_guards.py)."""

from __future__ import annotations

import fnmatch
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/proofs-code-guards.yml"


@pytest.mark.parametrize("arguments", [[], ["--self-test"]], ids=["the tables", "the script"])
def test_code_guards(arguments: list[str]) -> None:
    ran = subprocess.run(  # noqa: S603 - this repository's own script
        [sys.executable, "proofs/code_guards.py", *arguments], cwd=ROOT, capture_output=True, text=True)
    assert ran.returncode == 0, ran.stdout + ran.stderr


def test_the_guards_are_taken_out_again_when_a_file_that_a_table_names_changes() -> None:
    started_by = yaml.safe_load(WORKFLOW.read_text())[True]  # `on`, as YAML reads it
    paths = started_by["push"]["paths"]
    assert started_by["pull_request"]["paths"] == paths
    tables = sorted((ROOT / "proofs").glob("*.code.toml"))
    places = [place for table in tables for place in tomllib.loads(table.read_text())["place"] if "outside" not in place]
    named = {place["file"] for place in places} | {place["test"].partition("::")[0].partition(" ")[0] for place in places}
    assert named and not [name for name in named if not any(fnmatch.fnmatch(name, path) for path in paths)]
