"""CI's shards divide the suite: every test file and test in exactly one."""
from __future__ import annotations

import argparse
import json
import random
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.ci import commit_scope
from scripts.ci import shard_files as sf
from scripts.ci import shard_plugin as sp
from scripts.ci.commit_scope import HEAVY_SHARDS, HEAVY_TESTS, ORACLE_TESTS, POST_CUTOVER_SHARDS
from scripts.ci.shard_common import WORKERS, fraction

ROOT = Path(__file__).resolve().parents[1]
DURATIONS = {"default": ROOT / ".test_durations", "post-cutover": ROOT / ".test_durations-post-cutover",
             "emulator": ROOT / ".test_durations-emulator", "oracle": ROOT / ".test_durations-oracle"}


def _shard_counts() -> dict[str, int]:
    import yaml

    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
    return {"test": int(jobs["test"]["env"]["TEST_SHARDS"]),
            "conformance": int(jobs["spanner-emulator"]["env"]["CONFORMANCE_SHARDS"]),
            "oracle": len(jobs["proof-oracle"]["strategy"]["matrix"]["shard"])}


def _whole_once(shards: list[list[sf.Piece]], files: list[str]) -> None:
    """Each file is in one shard, or all its parts are in different ones."""
    seen: dict[str, list[tuple[int, int, int]]] = {}
    for at, pieces in enumerate(shards):
        assert pieces, f"shard {at + 1} has no file"
        for piece in pieces:
            seen.setdefault(piece.path, []).append((piece.part, piece.parts, at))
    assert sorted(seen) == sorted(files)
    for path, parts in seen.items():
        assert sorted(part for part, _, _ in parts) == list(range(1, parts[0][1] + 1)), path
        assert {total for _, total, _ in parts} == {len(parts)}, path
        assert len({at for _, _, at in parts}) == len(parts), path


def test_the_jobs_of_ci_divide_the_real_suite() -> None:
    everything = commit_scope.test_files(ROOT)
    counts = _shard_counts()
    default = [path for path in everything if path not in HEAVY_TESTS]
    conformance = [path for path in everything if path.startswith("tests/conformance/")
                   and path.rsplit("/", 1)[1] not in ("test_fastpath_faults_native.py", "test_fastpath_corpus_native.py")]
    assert len(default) + len(HEAVY_TESTS) == len(everything)
    for files, clock, shards in ((default, "default", counts["test"]), (list(HEAVY_TESTS), "default", HEAVY_SHARDS),
                                 (everything, "post-cutover", POST_CUTOVER_SHARDS),
                                 (conformance, "emulator", counts["conformance"]),
                                 (list(ORACLE_TESTS), "oracle", counts["oracle"])):
        weights = sf.read_durations(DURATIONS[clock])
        placed = sf.plan(files, weights, shards)
        _whole_once(placed, files)
        # The slowest job sets the run's time. This is the plan, by recorded weight.
        loads = [sum(piece.weight for piece in pieces) for pieces in placed]
        assert max(loads) <= 1.35 * sum(loads) / shards, (clock, shards, [round(load) for load in loads])


def test_the_shards_share_out_every_file_that_pytest_looks_for_tests_in() -> None:
    # The planner lists files by their names. What else pytest took tests from,
    # no shard would run. These are its own rules, as long as nothing here
    # changes them.
    options = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["pytest"]["ini_options"]
    assert not {"python_files", "norecursedirs", "collect_imported_tests"} & set(options)
    assert not [word for word in options["addopts"] if "doctest" in word]
    for conftest in (ROOT / "tests").rglob("conftest.py"):
        assert not re.search(r"pytest_collect_(file|directory)|pytest_ignore_collect|collect_ignore", conftest.read_text()), conftest
    inside = [path for path in (ROOT / "tests").rglob("*") if "__pycache__" not in path.parts]
    found = {path.relative_to(ROOT).as_posix() for path in inside
             if path.is_file() and any(path.match(name) for name in ("test_*.py", "*_test.py", "test*.txt"))}
    assert found == set(commit_scope.test_files(ROOT))
    # pytest loads the conftest.py of a directory with such a name first, also
    # in a shard that has none of its files.
    assert [path for path in inside if path.is_dir() and path.match("test*")] == []


def test_the_plan_is_the_same_whatever_order_the_files_come_in() -> None:
    # Every shard plans for itself.
    durations = {f"tests/test_{n}.py::test_{k}": float(n * k % 7) for n in range(40) for k in range(9)}
    files = [f"tests/test_{n}.py" for n in range(40)]
    assert sf.plan(files, durations, 5) == sf.plan(files[::-1], dict(reversed(durations.items())), 5)


@pytest.mark.parametrize("weights", [{}, {"tests/a.py::test": 1e6}, {"tests/gone.py::test": 1e6}])
def test_weights_that_are_missing_or_wrong_cost_no_file(weights: dict[str, float]) -> None:
    files = [f"tests/{name}.py" for name in "abcdefgh"]
    for shards in (1, 3, 8):
        _whole_once(sf.plan(files, weights, shards), files)


def test_a_file_is_divided_only_when_it_is_heavy_and_into_no_more_parts_than_tests() -> None:
    files = ["tests/big.py", "tests/one.py", *(f"tests/s{n}.py" for n in range(20))]
    durations = ({f"tests/big.py::test_{n}": 10.0 for n in range(100)} | {"tests/one.py::test": 900.0}
                 | {f"{path}::test": 5.0 for path in files[2:]})
    pieces = [piece for shard in sf.plan(files, durations, 4) for piece in shard]
    parts = {piece.path: piece.parts for piece in pieces}
    assert parts.pop("tests/big.py") == 4
    assert set(parts.values()) == {1}  # one.py is as heavy, and one test


def test_a_file_that_needs_most_of_the_shards_gets_a_part_in_each() -> None:
    # Parts in 5 of 8 would leave three with only the small file.
    files = ["tests/big.py", "tests/small.py"]
    durations = {f"tests/big.py::test_{n}": 10.0 for n in range(60)} | {f"tests/small.py::test_{n}": 10.0 for n in range(36)}
    placed = sf.plan(files, durations, 8)
    _whole_once(placed, files)
    assert sum(piece.path == "tests/big.py" for pieces in placed for piece in pieces) == 8
    assert [sf.parts_of(pieces, 100, 8) for pieces in (0.2, 1.0, 1.1, 4.0, 4.1, 9.0)] == [1, 1, 2, 4, 8, 8]
    assert sf.parts_of(9.0, 3, 8) == 3


def test_a_repeated_or_empty_list_is_refused() -> None:
    for files in ([], ["tests/a.py", "tests/a.py"]):
        with pytest.raises(ValueError, match="at least one test file, and each only once"):
            sf.plan(files, {}, 2)


def test_a_selection_gets_the_shards_its_weight_needs() -> None:
    durations = {f"tests/{n}.py::test": 500.0 for n in range(10)}
    files = [f"tests/{n}.py" for n in range(10)]
    assert sf.shards_for(files[:1], durations, 28) == 1
    assert sf.shards_for(files, durations, 28) == 6
    assert sf.shards_for(files, durations, 4) == 4
    # One file is one shard, however heavy: a second shard could hold nothing.
    assert sf.shards_for(["tests/big.py"], {"tests/big.py::test": 1e6}, 28) == 1


def _item(nodeid: str) -> SimpleNamespace:
    return SimpleNamespace(nodeid=nodeid)


def test_the_parts_of_a_file_hold_every_test_once() -> None:
    items = [_item(f"tests/big.py::test[{n}]") for n in range(50)] + [_item("tests/a.py::test")]
    paths = [item.nodeid.split("::")[0] for item in items]
    durations = {item.nodeid: float(at % 11) for at, item in enumerate(items[:40])}
    weights = sp.item_weights(items[:50], durations)
    kept = [sp.keep(items, paths, durations, {"tests/big.py": (part, 3)}) for part in (1, 2, 3)]
    big = [[item.nodeid for item in part if item.nodeid.startswith("tests/big.py")] for part in kept]
    assert sorted(sum(big, [])) == sorted(item.nodeid for item in items[:50])
    assert all(items[-1] in part for part in kept)  # a file this shard has whole
    loads = [sum(weights[nodeid] for nodeid in part) for part in big]
    assert max(loads) - min(loads) <= 11


def test_the_shards_agree_on_a_file_with_unrecorded_tests_whatever_else_they_run() -> None:
    # Each shard divides the file for itself, beside other files of its own.
    # An unrecorded test once counted for the usual test of the whole shard,
    # and two shards then left the same tests to each other.
    rng = random.Random(3)  # noqa: S311 - test data
    for _ in range(60):
        big = [_item(f"tests/big.py::test[{n}]") for n in range(rng.randint(3, 40))]
        durations = {item.nodeid: rng.choice([0.01, 1.0, 9.0, 80.0]) for item in big if rng.random() < 0.7}
        count = rng.randint(2, 3)
        ran: list[str] = []
        for part in range(1, count + 1):
            others = [_item(f"tests/other{part}.py::test[{n}]") for n in range(rng.randint(0, 60))]
            durations |= {item.nodeid: rng.choice([0.001, 0.5, 30.0, 300.0]) for item in others}
            items = rng.sample([*big, *others], len(big) + len(others))
            kept = sp.keep(items, [item.nodeid.split("::")[0] for item in items], durations,
                           {"tests/big.py": (part, count)})
            ran += [item.nodeid for item in kept if item.nodeid.startswith("tests/big.py")]
            assert sum(item in others for item in kept) == len(others)
        assert sorted(ran) == sorted(item.nodeid for item in big)


def test_tests_recorded_at_no_time_are_spread_over_the_parts() -> None:
    # None costs nothing, and an unrecorded one takes the median.
    items = [_item(f"tests/a.py::test[{n}]") for n in range(80)]
    durations = {items[0].nodeid: 5.0} | {item.nodeid: 0.0 for item in items[1:6]}
    parts = sp.lightest_first(sp.item_weights(items, durations), 8)
    sizes = [list(parts.values()).count(at) for at in range(8)]
    assert sizes[parts[items[0].nodeid]] == 1 and min(sizes[1:]) >= 11
    # Enough of them fill up a lighter part, and then both.
    items = [_item(f"tests/a.py::test[{n}]") for n in range(6002)]
    durations = {item.nodeid: 0.0 for item in items} | {items[0].nodeid: 2.0, items[1].nodeid: 1.0}
    parts = sp.lightest_first(sp.item_weights(items, durations), 2)
    assert sorted(list(parts.values()).count(at) for at in range(2)) == [2001, 4001]


def test_records_of_too_few_tests_still_fill_every_shard() -> None:
    files = ["tests/a.py", "tests/b.py"]
    for durations in ({}, {"tests/a.py::test": 3.0}, {f"tests/{name}.py::test_{n}": 1.0 for name in "ab" for n in range(3)}):
        placed = sf.plan(files, durations, 32)
        assert all(sorted(piece.path for piece in pieces) == files for pieces in placed)
        _whole_once(placed, files)
    # Enough of them: as planned by weight.
    assert any(len(pieces) == 1 for pieces in sf.plan(files, {f"tests/a.py::test_{n}": 1.0 for n in range(99)}, 32))


def test_a_grouped_tests_weight_is_found_under_either_id() -> None:
    # A loadgroup worker appends "@<group>" before or after this hook runs.
    durations = {"tests/a.py::test_x@pg": 9.0, "tests/a.py::test_y": 4.0}
    items = [_item(nodeid) for nodeid in ("tests/a.py::test_x@pg", "tests/a.py::test_x", "tests/a.py::test_y@other",
                                          "tests/a.py::test_new")]
    assert sp.item_weights(items, durations) == {
        "tests/a.py::test_x@pg": 36.0, "tests/a.py::test_x": 36.0, "tests/a.py::test_y@other": 4.0,
        "tests/a.py::test_new": 36.0}


@pytest.mark.parametrize("text", ["0/2", "3/2", "1", "1/", "/2", "a/b", "1/2/3", "-1/2", "1 /2"])
def test_a_shard_that_does_not_exist_is_refused(text: str) -> None:
    with pytest.raises(argparse.ArgumentTypeError):
        fraction(text)
    with pytest.raises(argparse.ArgumentTypeError):
        sp.file_part(f"tests/a.py={text}")


@pytest.fixture
def suite(tmp_path: Path) -> Path:
    tests = tmp_path / "tests"
    tests.mkdir()
    for name in "abcd":
        (tests / f"test_{name}.py").write_text("def test_it(): pass\n")
    (tests / "test_big.py").write_text(
        "import pytest\n\n@pytest.mark.parametrize('n', range(12))\ndef test_n(n): pass\n")
    (tmp_path / "weights.json").write_text(json.dumps(
        {f"tests/test_big.py::test_n[{n}]": 30.0 + n for n in range(12)}
        | {f"tests/test_{name}.py::test_it": 20.0 for name in "abcd"}))
    return tmp_path


def _main(arguments: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    code = sf.main(arguments)
    out = capsys.readouterr()
    return code, out.out, out.err


def test_a_group_of_tests_costs_every_worker() -> None:
    # An xdist group runs on one worker. test_nyte_resale_ledger.py took a
    # shard 15 minutes as 495 test-seconds that four workers could not share.
    durations = {f"tests/group.py::test[{n}]@pg": 5.0 for n in range(100)} | {
        f"tests/{n}.py::test[a@b]": 50.0 for n in range(40)}
    files = ["tests/group.py", *(f"tests/{n}.py" for n in range(40))]
    assert sf.file_weights(files, durations)["tests/group.py"] == 500 * WORKERS + sf.PER_FILE
    assert sf.file_weights(files, durations)["tests/0.py"] == 50 + sf.PER_FILE
    for pieces in sf.plan(files, durations, 4):
        on_one_worker = sum(piece.weight for piece in pieces if piece.path == "tests/group.py") / WORKERS
        assert on_one_worker <= 1.1 * sum(piece.weight for piece in pieces) / WORKERS


@pytest.mark.parametrize("workers", [[], ["-n", "2", "--dist", "loadgroup"]])
def test_the_shards_run_every_test_of_a_suite_once(suite: Path, monkeypatch: pytest.MonkeyPatch,
                                                   capsys: pytest.CaptureFixture[str], workers: list[str]) -> None:
    # The command line and the plugin together, in real pytest sessions.
    monkeypatch.chdir(suite)
    ran: list[str] = []
    for shard in range(1, 4):
        code, line, _ = _main(["--shard", f"{shard}/3", "--weights", "weights.json"], capsys)
        assert code == 0 and line.count("\n") == 1
        result = _pytest(suite, *workers, *line.split())
        assert result.returncode == 0, result.stdout + result.stderr
        passed = [word for text in result.stdout.splitlines() if "PASSED" in text
                  for word in text.split() if "::" in word]
        assert passed, result.stdout
        ran += passed
    assert sorted(ran) == sorted([f"tests/test_{name}.py::test_it" for name in "abcd"]
                                 + [f"tests/test_big.py::test_n[{n}]" for n in range(12)])


def _pytest(suite: Path, *arguments: str, **extra: str) -> subprocess.CompletedProcess[str]:
    import os

    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("PYTEST_", "GITHUB_", "TR_", "COV_"))} | {"PYTHONPATH": str(ROOT), **extra}
    return subprocess.run(  # noqa: S603 - this interpreter, a suite made here
        [sys.executable, "-m", "pytest", "-p", "scripts.ci.shard_plugin", "-p", "no:cacheprovider", "-v", *arguments],
        cwd=suite, env=env, capture_output=True, text=True, timeout=120, check=False)


@pytest.mark.parametrize("workers", [[], ["-n", "2"]])
def test_a_file_that_something_else_leaves_out_is_an_error(suite: Path, workers: list[str]) -> None:
    line = ["--ci-shard=1/1", "--ci-weights=weights.json", "--ci-file=tests/test_a.py", "--ci-file=tests/test_b.py"]
    assert _pytest(suite, *workers, *line, "tests").returncode == 0
    (suite / "tests/conftest.py").write_text("collect_ignore = ['test_b.py']\n")
    ran = _pytest(suite, *workers, *line, "tests")
    assert ran.returncode not in (0, 5)
    assert "--ci-file names files that were not collected: tests/test_b.py" in ran.stdout + ran.stderr
    # Also when the shard's other tests are all left out by a marker, which
    # alone would pass.
    line[0] = "--ci-shard=1/2"
    ran = _pytest(suite, *workers, *line, "-k", "nothing", "tests")
    assert ran.returncode != 0
    assert "--ci-file names files that were not collected: tests/test_b.py" in ran.stdout + ran.stderr


@pytest.mark.parametrize("workers", [[], ["-n", "2", "--dist", "loadgroup"]])
def test_a_file_that_pytest_passes_over_and_two_tests_of_one_id_are_errors(suite: Path, workers: list[str]) -> None:
    line = ["--ci-shard=1/2", "--ci-weights=weights.json", "--ci-file=tests/test_a.py"]
    (suite / "tests/renamed.py").write_text("def test_it(): assert False\n")
    ran = _pytest(suite, *workers, *line, "--ci-file=tests/renamed.py", "tests")
    assert ran.returncode not in (0, 5)
    assert "--ci-file names files that were not collected: tests/renamed.py" in ran.stdout + ran.stderr
    # test_it[a-b-c] twice: as x=a, y=b-c, which passes, and as x=a-b, y=c.
    # pytest-xdist's loadgroup runs one of them.
    (suite / "tests/test_a.py").write_text(
        "import pytest\n\n@pytest.mark.parametrize('y', ['b-c', 'c'])\n@pytest.mark.parametrize('x', ['a', 'a-b'])\n"
        "def test_it(x, y): assert (x, y) != ('a-b', 'c')\n")
    ran = _pytest(suite, *workers, *line, "tests")
    assert ran.returncode not in (0, 5)
    assert "several tests have one ID: tests/test_a.py::test_it[a-b-c]" in ran.stdout + ran.stderr


def test_a_shard_loads_no_conftest_of_a_directory_without_its_files(suite: Path) -> None:
    # commit_scope.py does not count it among what the heavy and oracle jobs run.
    for name in ("near", "far/inner"):
        (suite / "tests" / name).mkdir(parents=True)
        (suite / "tests" / name / "conftest.py").write_text(f"print('loaded {name}')\n")
        (suite / "tests" / name / "test_it.py").write_text("def test_it(): pass\n")
    ran = _pytest(suite, "-s", "--ci-shard=1/2", "--ci-weights=weights.json",
                  "--ci-file=tests/far/inner/test_it.py", "--ci-file=tests/test_a.py", "tests")
    assert ran.returncode == 0, ran.stdout
    assert "loaded far/inner" in ran.stdout and "loaded near" not in ran.stdout and "2 passed" in ran.stdout


def test_a_directory_that_is_a_link_is_refused(suite: Path, monkeypatch: pytest.MonkeyPatch,
                                               capsys: pytest.CaptureFixture[str]) -> None:
    # pytest would run the tests in it, and no shard has them.
    monkeypatch.chdir(suite)
    (suite / "elsewhere").mkdir()
    (suite / "tests/linked").symlink_to(suite / "elsewhere", target_is_directory=True)
    code, line, error = _main(["--shard", "1/3", "--weights", "weights.json"], capsys)
    assert (code, line) == (1, "") and "tests/linked" in error


@pytest.mark.parametrize("workers", [[], ["-n", "2"]])
def test_a_shard_passes_when_its_files_tests_are_all_for_others(suite: Path, workers: list[str]) -> None:
    def run(shard: str, *arguments: str) -> int:
        return _pytest(suite, *workers, f"--ci-shard={shard}", "--ci-weights=weights.json", *arguments, "tests").returncode

    # One test, in the first of three parts; and a file that a marker leaves
    # out, and always did: no test of it is recorded.
    part = ["--ci-file=tests/test_a.py", "--ci-part=tests/test_a.py=3/3"]
    assert run("3/3", *part) == 0
    (suite / "tests/test_other.py").write_text("def test_it(): pass\n")
    assert run("2/3", "--ci-file=tests/test_other.py", "-k", "nothing") == 0
    # Still failures: a file whose test ran here before, the only shard, and
    # files that hold no test at all.
    assert run("2/3", "--ci-file=tests/test_a.py", "--ci-file=tests/test_other.py", "-k", "nothing") == 5
    assert run("1/1", "--ci-file=tests/test_other.py", "-k", "nothing") == 5
    (suite / "tests/test_empty.py").write_text("")
    assert run("2/3", "--ci-file=tests/test_empty.py") == 5
    # The failure record, which reads the end of the session, says the same.
    recorded = _pytest(suite, *workers, "-p", "scripts.ci.failure_record", "--ci-shard=3/3",
                       "--ci-weights=weights.json", *part, "tests", GITHUB_ACTIONS="true", RUNNER_TEMP=str(suite))
    record = json.loads((suite / "test-failures/failures.json").read_text())
    assert recorded.returncode == 0 and record["complete"] is True and record["exitstatus"] == 0
    # A test that fails is still a failure.
    (suite / "tests/test_a.py").write_text("def test_it(): assert False\n")
    assert run("1/3", "--ci-file=tests/test_a.py") == 1


def test_long_tests_start_first_and_without_the_option_nothing_changes(tmp_path: Path) -> None:
    items = [SimpleNamespace(nodeid=f"tests/a.py::{name}", path=tmp_path / "tests/a.py") for name in ("x", "y", "long")]

    (tmp_path / "w").write_text('{"tests/a.py::long": 31.0, "tests/a.py::x": 1.0}')

    def config(**options: object) -> SimpleNamespace:
        return SimpleNamespace(rootpath=tmp_path, getoption=options.get, hook=None, stash=pytest.Stash())

    def collected(settings: SimpleNamespace) -> list[SimpleNamespace]:
        ours = list(items)
        assert len(list(sp.pytest_collection_modifyitems(settings, ours))) == 1  # around the other hooks
        return ours

    assert collected(config()) == items
    ordered = collected(config(ci_shard=(1, 2), ci_weights="w", ci_part=[], ci_file=[]))
    # y was never timed: it takes the usual weight, and is no long test.
    assert [item.nodeid[-1] for item in ordered] == ["g", "x", "y"]


def test_the_command_line_refuses_what_would_run_too_much_or_too_little(
        suite: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.chdir(suite)
    weights = ["--weights", "weights.json"]
    # A shard with no file would give pytest no argument, and that is the whole suite.
    code, out, err = _main(["--shard", "2/2", *weights, "tests/test_a.py"], capsys)
    assert code == 0 and "--ci-part=tests/test_a.py=2/2 --ci-file=tests/test_a.py tests" in out
    code, out, err = _main(["--shard", "1/1", *weights, "tests/test_gone.py"], capsys)
    assert (code, out) == (1, "") and "tests/test_gone.py" in err
    code, out, err = _main(["--shard", "1/1", *weights, "--under", "tests/nowhere"], capsys)
    assert (code, out) == (1, "") and "no test files" in err
    code, out, err = _main(["--shard", "1/1", *weights, "--except", "tests/test_gone.py"], capsys)
    assert (code, out) == (1, "") and "--except names files that are not there" in err
    (suite / "tests/test_a b.py").write_text("")
    code, out, err = _main(["--shard", "1/1", *weights], capsys)
    assert (code, out) == (1, "") and "test_a b.py" in err


def test_except_and_under_choose_the_files(suite: Path, monkeypatch: pytest.MonkeyPatch,
                                           capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.chdir(suite)
    (suite / "tests/sub").mkdir()
    (suite / "tests/sub/test_e.py").write_text("")
    line = _main(["--shard", "1/1", "--weights", "weights.json", "--except", "tests/test_a.py"], capsys)[1]
    assert line.split()[2:] == [
        "--ci-file=tests/sub/test_e.py", "--ci-file=tests/test_b.py", "--ci-file=tests/test_big.py",
        "--ci-file=tests/test_c.py", "--ci-file=tests/test_d.py", "tests"]
    line = _main(["--shard", "1/1", "--weights", "weights.json", "--under", "tests/sub"], capsys)[1]
    assert line.split()[2:] == ["--ci-file=tests/sub/test_e.py", "tests/sub"]


def test_the_root_conftest_loads_the_plugin() -> None:
    assert '"scripts.ci.shard_plugin"' in (ROOT / "tests/conftest.py").read_text()
