"""CI's shards of the model checks (proofs/check.sh --shard) run every
configuration and every mutant once. TLC does not run here: a stand-in `java`
answers as it does for a model that holds, and the mutant runner's own checks
are replaced by a list of what it was asked to check."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml

from proofs import check_mutants, shards

ROOT = Path(__file__).resolve().parents[1]
PROOFS = ROOT / "proofs"


@pytest.fixture
def fake_tools(tmp_path: Path) -> dict[str, str]:
    """`java` that says every model holds, and `python3` that does all but the
    model checking of check.sh: its digest, and nothing for the two scripts."""
    (tmp_path / "java").write_text(
        "#!/bin/sh\necho 'Model checking completed. No error has been found.'\n"
        "echo '3 states generated, 2 distinct states found, 0 states left on queue.'\n")
    (tmp_path / "python3").write_text(
        f'#!/bin/sh\ncase "$1" in check_mutants.py|guard_sweep.py) echo "RAN $*" ;; *) exec {sys.executable} "$@" ;; esac\n')
    for name in ("java", "python3"):
        (tmp_path / name).chmod(0o755)
    return {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"}


def _check(env: dict[str, str], *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["bash", str(PROOFS / "check.sh"), *arguments],  # noqa: S603, S607 - this repository's script
                          env=env, capture_output=True, text=True, timeout=120, check=False)


def test_the_shards_of_check_sh_check_every_configuration_once(fake_tools: dict[str, str]) -> None:
    configurations = sorted(path.stem for path in PROOFS.glob("*.cfg"))
    whole = _check(fake_tools)
    assert whole.returncode == 0, whole.stdout + whole.stderr
    assert sorted(re.findall(r"^=== TLC: (\S+) ===$", whole.stdout, re.M)) == configurations
    assert re.findall(r"^RAN (.*)$", whole.stdout, re.M) == [
        "check_mutants.py --shard 1/1", "check_mutants.py --self-test", "guard_sweep.py --self-test"]
    seen = []
    for shard in range(1, 6):
        ran = _check(fake_tools, "--shard", f"{shard}/5")
        assert ran.returncode == 0, ran.stdout + ran.stderr
        own = re.findall(r"^=== TLC: (\S+) ===$", ran.stdout, re.M)
        assert own and ran.stdout.count("    OK\n") == len(own)
        # The runners' own tests are a job of their own.
        assert re.findall(r"^RAN (.*)$", ran.stdout, re.M) == [f"check_mutants.py --shard {shard}/5"]
        seen += own
    assert sorted(seen) == configurations


def test_the_runners_own_tests_run_alone_and_can_fail(fake_tools: dict[str, str], tmp_path: Path) -> None:
    ran = _check(fake_tools, "--self-test")
    assert ran.returncode == 0 and "TLC" not in ran.stdout.replace("TLC_WORKERS", "")
    assert re.findall(r"^RAN (.*)$", ran.stdout, re.M) == ["check_mutants.py --self-test", "guard_sweep.py --self-test"]
    python = (tmp_path / "python3").read_text()
    for failing in ("check_mutants.py", "guard_sweep.py"):
        (tmp_path / "python3").write_text(python.replace("#!/bin/sh\n", f'#!/bin/sh\n[ "$1 $2" != "{failing} --self-test" ] || exit 1\n'))
        assert _check(fake_tools, "--self-test").returncode == 1, failing
        assert _check(fake_tools).returncode == 1, failing


def test_ci_runs_the_runners_tests_and_every_shard() -> None:
    job = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]["proofs"]
    parts = job["strategy"]["matrix"]["part"]
    count = len(parts) - 1
    assert parts == ["--self-test", *(f"--shard {shard}/{count}" for shard in range(1, count + 1))]
    assert job["strategy"]["fail-fast"] is False
    step = job["steps"][-1]
    assert step["run"] == "./proofs/check.sh ${{ matrix.part }}"
    assert not {"if", "continue-on-error"} & set(step)


def test_the_longest_checks_go_to_different_shards() -> None:
    seconds = {"a": 100.0, "b": 60.0, "c": 50.0, "gone": 900.0}
    placed = shards.place(["a", "b", "c", "x", "y"], seconds, 2)
    assert placed == {"a": 1, "b": 2, "c": 2, "x": 1, "y": 1}
    # Every name that has a recorded time is a check's.
    known = shards.placement(1)
    assert set(json.loads((PROOFS / "shard-seconds.json").read_text())) <= set(known)
    assert set(known.values()) == {1}


def test_a_shard_fails_on_its_own_counterexample(fake_tools: dict[str, str], tmp_path: Path) -> None:
    (tmp_path / "java").write_text("#!/bin/sh\necho 'Error: Invariant Safe is violated.'\n")
    assert _check(fake_tools, "--shard", "2/5").returncode == 1


@pytest.mark.parametrize("arguments", [["--shard"], ["--shard", "0/5"], ["--shard", "6/5"], ["--shard", "1"],
                                       ["1/5"], ["--shard", "1/5", "more"], ["--other", "1/5"]])
def test_a_shard_that_does_not_exist_runs_nothing(fake_tools: dict[str, str], arguments: list[str]) -> None:
    ran = _check(fake_tools, *arguments)
    assert ran.returncode == 2 and "usage:" in ran.stderr and "TLC" not in ran.stdout


def _without_java(monkeypatch: pytest.MonkeyPatch) -> None:
    # Each of these starts java.
    monkeypatch.setattr(check_mutants, "self_test", lambda: True)
    monkeypatch.setattr(check_mutants, "jar_identity", lambda: "the jar")
    monkeypatch.setattr(check_mutants, "guard_problems", lambda *_: [])


def test_the_shards_of_the_mutant_runner_check_every_mutant_once(monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = tomllib.loads((PROOFS / "manifest.toml").read_text())
    expected = [(name, entry[1]["name"]) for name, spec in sorted(manifest.items())
                for entry in (*((0, m) for m in spec.get("mutants", [])), *((1, s) for s in spec.get("survivors", [])))]
    checked: list[tuple[str, str]] = []

    def check(name: str, _spec: str, _cfg: str, entry: dict) -> bool:
        checked.append((name, entry["name"]))
        return True

    _without_java(monkeypatch)
    monkeypatch.setattr(check_mutants, "check_mutant", check)
    monkeypatch.setattr(check_mutants, "check_survivor", check)
    monkeypatch.setattr(sys, "stdout", sys.__stdout__)
    assert check_mutants.main([]) == 0
    assert checked == expected
    checked.clear()
    for shard in range(1, 6):
        assert check_mutants.main(["--shard", f"{shard}/5"]) == 0
    assert sorted(checked) == sorted(expected)


def test_a_mutant_that_survives_fails_its_shard_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    _without_java(monkeypatch)
    monkeypatch.setattr(sys, "stdout", sys.__stdout__)
    calls = iter(range(10_000))
    monkeypatch.setattr(check_mutants, "check_mutant", lambda *_: next(calls) != 0)  # the first one it checks
    monkeypatch.setattr(check_mutants, "check_survivor", lambda *_: True)
    assert check_mutants.main(["--shard", "1/5"]) == 1
    assert check_mutants.main(["--shard", "2/5"]) == 0
