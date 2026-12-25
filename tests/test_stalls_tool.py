"""scripts/ci/stalls.py: which changed test files it runs, and what it will not pass."""

from __future__ import annotations

import os
import signal
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from scripts.ci import stalls
from tests.test_check_apply_is_of_main import GIT_ENV
from tests.test_no_real_time import ALLOWED


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # Nothing of the machine's own git reaches the commands here or those of the
    # tool: no index or folder that a hook names, no signing, no hooks.
    for name in [name for name in os.environ if name.startswith("GIT_")]:
        monkeypatch.delenv(name)
    for name, value in GIT_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(stalls, "ROOT", tmp_path)
    git(tmp_path, "init", "-q")
    commit(tmp_path, {"tests/test_old.py": "1", "tests/test_same.py": "1"}, {"tests/test_old.py": 2})
    return tmp_path


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True)  # noqa: S603, S607 - fixed git commands


def commit(repo: Path, files: dict[str, str], allowed: dict[str, int]) -> None:
    files = {**files, "tests/test_no_real_time.py": f"ALLOWED: dict[str, int] = {allowed!r}\n"}
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "change")


def main(monkeypatch: pytest.MonkeyPatch) -> tuple[int, list[str]]:
    """main() for a pull request on HEAD^, and what it would have run."""
    commands: list[list[str]] = []

    def run(command: list[str], **_: object) -> int:
        commands.append(command)
        report = next(arg for arg in command if arg.startswith("--junitxml=")).partition("=")[2]
        Path(report).write_text('''<testsuites><testsuite>
            <testcase classname="tests.test_new" name="a"/>
            <testcase classname="tests.test_new_too" name="a"><skipped/></testcase>
            </testsuite></testsuites>''')
        return 0

    monkeypatch.setattr(stalls, "run", run)
    monkeypatch.setattr("sys.argv", ["stalls.py", "--seed", "1", "--changed-since", "HEAD^"])
    status = stalls.main()
    return status, [arg for command in commands for arg in command if arg.startswith("tests/")]


def test_it_runs_the_changed_files_that_were_not_excused_before(repo, monkeypatch, capsys) -> None:
    commit(repo, {"tests/test_new.py": "2", "tests/test_café.py": "2", "tests/test_old.py": "2",
                  "tests/helper.py": "2"}, {"tests/test_old.py": 1})
    status, files = main(monkeypatch)
    assert (status, sorted(files)) == (0, ["tests/test_café.py", "tests/test_new.py", "tests/test_no_real_time.py"])
    assert "still wait in real time: tests/test_old.py" in capsys.readouterr().out


def test_it_names_the_files_that_were_skipped_whole(repo, monkeypatch, capsys) -> None:
    commit(repo, {"tests/test_new.py": "2", "tests/test_new_too.py": "2"}, {"tests/test_old.py": 2})
    assert main(monkeypatch)[0] == 0
    assert "every test was skipped or deselected here: tests/test_new_too.py\n" in capsys.readouterr().out


@pytest.mark.parametrize(("test", "status", "said"), [
    # Left out by the default markers: nothing to try, and it says so.
    ("import pytest\n\n@pytest.mark.live\ndef test_it() -> None:\n    raise AssertionError\n", 0, True),
    ("def test_it() -> None:\n    raise AssertionError\n", 1, False),
    # A file that cannot be read is a failure, not a file without tests.
    ("import no_such_module\n", 1, False),
])
def test_pytest_itself_says_what_passes(repo, monkeypatch, capfd, test: str, status: int, said: bool) -> None:
    (repo / "pytest.ini").write_text('[pytest]\nmarkers = live\naddopts = -m "not live"\n')
    commit(repo, {"tests/test_new.py": test}, {"tests/test_old.py": 2, "tests/test_no_real_time.py": 1})
    commit(repo, {"tests/test_new.py": test + "# changed\n"}, {"tests/test_old.py": 2, "tests/test_no_real_time.py": 1})
    monkeypatch.chdir(repo)
    # No freeze: what is asked here is how the outcome is read.
    monkeypatch.setattr("sys.argv", ["stalls.py", "--every", "1000000", "--seed", "1", "--changed-since", "HEAD^"])
    assert stalls.main() == status
    assert ("every test was skipped or deselected here: tests/test_new.py\n" in capfd.readouterr().out) is said


@pytest.mark.parametrize(("before", "status"), [("assert True", 0), ("assert False", 1)])
def test_a_round_out_of_time_fails_only_for_what_failed(repo, monkeypatch, capfd, before: str, status: int) -> None:
    (repo / "pytest.ini").write_text("[pytest]\n")
    (repo / "tests" / "conftest.py").write_text("""
import pathlib, pytest

def pytest_configure(config):
    config.pluginmanager.register(Reported(hasattr(config, "workerinput")))

class Reported:
    def __init__(self, worker):
        self.worker = worker

    @pytest.hookimpl(trylast=True)
    def pytest_runtest_logreport(self, report):
        if not self.worker and report.when == "teardown" and "test_first" in report.nodeid:
            pathlib.Path("reported").touch()
""")
    commit(repo, {"tests/test_new.py": f"""
import time

def test_first() -> None:
    {before}

def test_too_long() -> None:
    while True:
        time.sleep(0.01)
"""}, {"tests/test_old.py": 2})
    monkeypatch.chdir(repo)
    # Its hour is over once pytest has the first test's result. The second never ends.
    clock = SimpleNamespace(monotonic=lambda: 3600.0 * (repo / "reported").exists(), sleep=time.sleep)
    monkeypatch.setattr(stalls, "time", clock)
    monkeypatch.setattr("sys.argv", ["stalls.py", "--every", "0.2", "--stall", "0", "--minutes", "60",
                                     "--seed", "1", "--changed-since", "HEAD^"])
    assert stalls.main() == status
    assert "::notice::stopped after 60 minutes" in capfd.readouterr().out


def test_a_round_that_ends_before_pytest_began_is_no_failure(repo, monkeypatch, capsys) -> None:
    commit(repo, {"tests/test_new.py": "2"}, {"tests/test_old.py": 2})
    def late(*_args: Any, **_options: Any) -> int:
        raise stalls.OutOfTime(-signal.SIGINT)

    monkeypatch.setattr(stalls, "run", late)
    monkeypatch.setattr("sys.argv", ["stalls.py", "--minutes", "0", "--changed-since", "HEAD^"])
    assert stalls.main() == 0
    assert "0 tests tried" in capsys.readouterr().out


@pytest.mark.parametrize("in_time", [True, False])
@pytest.mark.parametrize("status", [-signal.SIGHUP, -signal.SIGKILL, 1, 3, 4])
def test_a_pytest_that_dies_is_a_failure(repo, monkeypatch, status, in_time) -> None:
    commit(repo, {"tests/test_new.py": "2"}, {"tests/test_old.py": 2})

    def dies(*_args: Any, **_options: Any) -> int:
        if in_time:
            return status
        raise stalls.OutOfTime(status)

    monkeypatch.setattr(stalls, "run", dies)
    monkeypatch.setattr("sys.argv", ["stalls.py", "--minutes", "60", "--changed-since", "HEAD^"])
    assert stalls.main() != 0


def test_another_seed_begins_with_another_file(repo) -> None:
    commit(repo, {f"tests/test_{n}.py": "2" for n in range(20)}, {"tests/test_old.py": 2})
    orders = [stalls.changed_tests("HEAD^", seed, {}) for seed in range(8)]
    assert orders[0] == stalls.changed_tests("HEAD^", 0, {})
    assert len({order[0] for order in orders}) > 1 and {len(set(order)) for order in orders} == {stalls.MOST}


@pytest.mark.parametrize("allowed", [{"tests/test_old.py": 3}, {"tests/test_old.py": 2, "tests/test_new.py": 1}])
def test_nobody_may_excuse_more(repo, monkeypatch, capsys, allowed) -> None:
    commit(repo, {"tests/test_new.py": "2"}, allowed)
    assert main(monkeypatch) == (1, [])
    assert "may only shrink" in capsys.readouterr().out


def test_it_reads_the_list_of_this_checkout() -> None:
    source = Path(__file__).with_name("test_no_real_time.py").read_text(encoding="utf-8")
    assert stalls.excuses(source) == ALLOWED != {}
