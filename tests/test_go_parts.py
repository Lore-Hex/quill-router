"""The parts of CI's two Go jobs test every package of fastpath/ (ci.yml)."""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
FASTPATH = ROOT / "fastpath"
SCRIPT = ROOT / "scripts/ci/go_packages.sh"


def _parts(job: str) -> list[dict[str, str]]:
    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
    strategy = jobs[job]["strategy"]
    assert strategy["fail-fast"] is False and set(strategy["matrix"]) == {"include"}
    return strategy["matrix"]["include"]


def _test_packages() -> set[str]:
    return {path.parent.relative_to(FASTPATH).as_posix() for path in FASTPATH.rglob("*_test.go")}


@pytest.mark.parametrize("kind", ["race", "tlc"])
def test_each_kind_of_run_has_every_package_once(kind: str) -> None:
    parts = [part for part in _parts("fastpath") if part["part"].startswith(f"{kind}-")]
    named = [name for part in parts for name in part.get("packages", "").split()]
    rest = [part for part in parts if "packages" not in part]
    # One part is all the others leave, so a new package is in it.
    assert len(rest) == 1 and sorted(rest[0]["but"].split()) == sorted(named) == sorted(set(named))
    assert set(named) <= _test_packages()


def test_the_fastpath_job_has_no_part_that_tests_nothing() -> None:
    assert all(part["part"].startswith(("race-", "tlc-")) for part in _parts("fastpath"))


def test_every_package_that_needs_the_emulator_is_in_one_part() -> None:
    # Their tests skip in the fastpath job: a package in no part would run nowhere.
    # storetest.Enabled and storetest.Start are how a test asks for the emulator.
    needs = {path.parent.relative_to(FASTPATH).as_posix() for path in FASTPATH.rglob("*_test.go")
             if "storetest.Enabled(" in (text := path.read_text()) or "storetest.Start(" in text}
    assert {"internal/store", "internal/service", "internal/owner"} <= needs
    parts = _parts("fastpath-spanner")
    # A package that `tests` divides is alone in its parts, which are all of K/N.
    divided: dict[str, list[str]] = {}
    for part in parts:
        if "tests" in part:
            divided.setdefault(part["packages"], []).append(part["tests"])
    assert divided and all(shares == [f"{k}/{len(shares)}" for k in range(1, len(shares) + 1)]
                           for shares in divided.values())
    assert all(not package.endswith("/...") and " " not in package for package in divided)
    patterns = [*divided, *(tree for part in parts if "tests" not in part for tree in part["packages"].split())]
    trees = [tree.removeprefix("./").removesuffix("/...") for tree in patterns]
    for package in needs:
        assert len([tree for tree, pattern in zip(trees, patterns, strict=True)
                    if package == tree or pattern.endswith("/...") and package.startswith(f"{tree}/")]) == 1, package
    assert all((FASTPATH / tree).is_dir() for tree in trees)


def _choose(tmp_path: Path, **env: str) -> subprocess.CompletedProcess[str]:
    """go_packages.sh with a stand-in `go` whose module has four packages."""
    go = tmp_path / "go"
    go.write_text('#!/bin/sh\ncase "$*" in "list -m") echo m ;; "list ./...") printf "m/a\\nm/a/b\\nm/c\\nm/d\\n" ;; esac\n')
    go.chmod(0o755)
    return subprocess.run([str(SCRIPT)], env={"PATH": f"{tmp_path}:{os.environ['PATH']}", **env},  # noqa: S603
                          capture_output=True, text=True, check=False)


def test_the_packages_of_a_part(tmp_path: Path) -> None:
    def chosen(**env: str) -> list[str]:
        ran = _choose(tmp_path, **env)
        assert ran.returncode == 0 and ran.stdout.startswith("GO_PACKAGES=") and ran.stdout.count("\n") == 1, ran
        return ran.stdout.removeprefix("GO_PACKAGES=").split()

    # ci.yml sets the one that a part has not to the empty string.
    assert chosen(PACKAGES="a c", BUT="") == ["m/a", "m/c"]
    assert chosen(PACKAGES="", BUT="a c") == ["m/a/b", "m/d"]
    assert chosen() == ["m/a", "m/a/b", "m/c", "m/d"]


@pytest.mark.parametrize("env", [{"PACKAGES": "gone"}, {"BUT": "gone"}, {"PACKAGES": "a gone"}, {"PACKAGES": "m/a"},
                                 {"BUT": "a a/b c d"}])
def test_a_name_that_is_no_package_or_a_part_without_one_is_an_error(tmp_path: Path, env: dict[str, str]) -> None:
    ran = _choose(tmp_path, **env)
    assert ran.returncode != 0 and ran.stdout == ""


TEST_PART = ROOT / "scripts/ci/go_test_part.sh"
LISTED = ["TestA", "TestB", "ExampleC", "FuzzD", "TestE"]


def _test_part(tmp_path: Path, *arguments: str, listed: list[str] = LISTED) -> subprocess.CompletedProcess[str]:
    """go_test_part.sh with a stand-in `go` that lists these tests, and says how it was called."""
    go = tmp_path / "go"
    names = "".join(f"echo {name}\n" for name in listed)
    go.write_text(f'#!/bin/sh\necho "$*" > {tmp_path}/called\n{names}printf "ok  \\tm/a\\t0.1s\\n"\n')
    go.chmod(0o755)
    return subprocess.run([str(TEST_PART), *arguments], env={"PATH": f"{tmp_path}:{os.environ['PATH']}"},  # noqa: S603
                          capture_output=True, text=True, check=False)


@pytest.mark.parametrize("parts", [1, 2, 3, 5])
def test_the_parts_of_a_package_run_each_of_its_tests_once(tmp_path: Path, parts: int) -> None:
    patterns = []
    for part in range(1, parts + 1):
        ran = _test_part(tmp_path, f"{part}/{parts}", "./a", "-race")
        assert ran.returncode == 0 and ran.stdout.count("\n") == 1, ran
        assert (tmp_path / "called").read_text() == "test -race -list . ./a\n"
        patterns.append(ran.stdout.strip())
    for name in LISTED:
        assert len([pattern for pattern in patterns if re.search(pattern, name)]) == 1, name
    # Anchored: a test whose name only begins like another's is not run twice.
    assert not any(re.search(pattern, "TestAB") for pattern in patterns)


@pytest.mark.parametrize("arguments", [[], ["1/3"], ["0/3", "./a"], ["4/3", "./a"], ["1", "./a"], ["01/3", "./a"]])
def test_a_part_of_a_package_that_does_not_exist_is_an_error(tmp_path: Path, arguments: list[str]) -> None:
    ran = _test_part(tmp_path, *arguments)
    assert ran.returncode == 2 and ran.stdout == "" and "usage:" in ran.stderr


def test_a_part_without_a_test_is_an_error(tmp_path: Path) -> None:
    for arguments, listed in ((["6/6", "./a"], LISTED), (["1/1", "./a"], [])):
        ran = _test_part(tmp_path, *arguments, listed=listed)
        assert ran.returncode == 1 and ran.stdout == "" and "has no test" in ran.stderr


def test_a_package_that_does_not_build_has_no_part(tmp_path: Path) -> None:
    (tmp_path / "go").write_text("#!/bin/sh\necho broken >&2\nexit 1\n")
    (tmp_path / "go").chmod(0o755)
    ran = subprocess.run([str(TEST_PART), "1/1", "./a"], env={"PATH": f"{tmp_path}:{os.environ['PATH']}"},  # noqa: S603
                         capture_output=True, text=True, check=False)
    assert ran.returncode == 1 and ran.stdout == ""
