#!/usr/bin/env python3
"""Hold the code to the guards its models' claims rest on.

<Spec>.guards.toml says of every guard of a spec what breaks without it. A
guard that a claim rests on has to stand in the code too, where the action
does. <Spec>.code.toml says where, for each, and which test says so:

  [[place]]
  action = "Retire"         the guard, as <Spec>.guards.toml has it
  text = '''/\\ closed'''
  file = "fastpath/internal/store/sweep.go"
  old = '''...'''           the code that is the guard, once in the file
  new = '''...'''           the same without it, which compiles
  test = "fastpath/internal/store TestX"    or "tests/test_x.py::test_y", or one
                            case of it: "... TestX/case", "...::test_y[case]"
  emulator = true           if the test needs the Spanner emulator

A guard can stand in several places, and has a [[place]] for each. Where two
checks in a file each hold it alone, `old` and `new` are lists, which are taken out
together, and do not overlap. One that no code of ours can break says who holds it
instead:

  [[place]]
  action = "Drop"
  text = '''...'''
  outside = "what holds it, and where that is checked"

A row whose guard breaks nothing, only TypeOK, or only the spec's evaluation has
its reason in <Spec>.guards.toml and needs no place here.

Run: proofs/code_guards.py                   check the tables, in seconds: every
                                             such guard has a place, its code is
                                             there once, and its test exists
     proofs/code_guards.py --plant [SPEC ...] [--shard I/N] [--action A]
                                             take each out of a copy of the
                                             code, and see its test fail
     proofs/code_guards.py --self-test       test this script

--plant first runs each test on the code as it is, where it and each case of it
must pass, with none skipped. With the guard out a case that passed has to fail,
then to pass once the guard is back, and to fail again without it, so that a slow
emulator is not taken for the guard. Code that does not compile fails the check.
The emulator is found by SPANNER_EMULATOR_HOST.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
import xml.etree.ElementTree as ET
from collections.abc import Iterable
from pathlib import Path
from typing import Any

PROOFS = Path(__file__).resolve().parent
ROOT = PROOFS.parent
# The specs whose guards are held to the code. A table that goes missing is missed.
SPECS = ("AuditorCommit", "RecordHandover", "SettleAnswers", "TerminalOrder", "WinnerRepair")
PLACE = {"action", "text", "file", "old", "new", "test", "emulator"}
OUTSIDE = {"action", "text", "outside"}
TIMEOUT_SECONDS = 600
# What says that there is an emulator, to a test that uses one if it is there.
EMULATOR = {"SPANNER_EMULATOR_HOST", "FASTPATH_SPANNER_EMULATOR", "TR_CONFORMANCE_EMULATOR_SCHEMA"}

Place = dict[str, Any]


def _table(path: Path, name: str) -> list[dict[str, Any]]:
    with path.open("rb") as file:
        rows = tomllib.load(file).get(name, [])
    assert isinstance(rows, list)
    return rows


def rested_on(guards: Iterable[dict[str, Any]]) -> set[tuple[str, str]]:
    """The guards that a claim rests on, by action and text."""
    return {(row["action"], row["text"]) for row in guards if row["breaks"] not in {"nothing", "TypeOK", "evaluation"}}


def edits(place: Place) -> list[tuple[str, str]]:
    """What is taken out of a place's file, and what is put for it."""
    old, new = ([one] if isinstance(one, str) else one for one in (place["old"], place["new"]))
    return list(zip(old, new, strict=True))


def without(whole: str, place: Place) -> str:
    """A file's text with the place's guard taken out. Raises ValueError where that
    cannot be done as the place says."""
    taken = sorted((whole.find(old), old, new) for old, new in edits(place))
    if not taken:
        raise ValueError("nothing is taken out")
    changed, end = "", 0
    for at, old, new in taken:
        if whole.count(old) != 1 or not old.strip():
            raise ValueError(f"its code is {whole.count(old)} times in {place['file']}")
        if old == new:
            raise ValueError("nothing is taken out")
        if at < end:
            raise ValueError("what is taken out overlaps")
        changed, end = changed + whole[end:at] + new, at + len(old)
    return changed + whole[end:]


def _test_exists(test: str, root: Path) -> bool:
    if "::" in test:
        path, _, name = test.partition("::")
        function = re.escape(name.partition("[")[0])
        return (root / path).is_file() and bool(re.search(rf"^(async )?def {function}\(", (root / path).read_text(), re.M))
    package, _, name = test.partition(" ")
    function = re.escape(name.partition("/")[0])
    return any(re.search(rf"^func {function}\(t \*testing\.T\)", path.read_text(), re.M)
               for path in (root / package).glob("*_test.go"))


def problems(spec: str, root: Path = ROOT) -> list[str]:
    """What is wrong with the table of a spec."""
    proofs = root / "proofs"
    if not (proofs / f"{spec}.code.toml").is_file():
        return [f"{spec}: it has no table"]
    guards = _table(proofs / f"{spec}.guards.toml", "guard")
    places: list[Place] = _table(proofs / f"{spec}.code.toml", "place")
    needed, known = rested_on(guards), {(row["action"], row["text"]) for row in guards}
    found: list[str] = []
    held: dict[tuple[str, str], set[bool]] = {}
    for number, place in enumerate(places, 1):
        guard = place.get("action", ""), place.get("text", "")
        where = f"{spec} place {number} ({guard[0]}: {guard[1]})"
        held.setdefault(guard, set()).add("outside" in place)
        if guard not in known:
            found.append(f"{where}: the spec has no such guard")
        if "outside" in place:
            if set(place) != OUTSIDE or not place["outside"].strip():
                found.append(f"{where}: one that is held outside has only that, and says by what")
            continue
        if set(place) - {"emulator"} != PLACE - {"emulator"}:
            found.append(f"{where}: needs {sorted(PLACE - {'emulator'})}")
            continue
        path = root / place["file"]
        try:
            without(path.read_text() if path.is_file() else "", place)
        except ValueError as wrong:
            found.append(f"{where}: {wrong}")
        if not _test_exists(place["test"], root):
            found.append(f"{where}: there is no test {place['test']}")
    found += [f"{spec}: no place for the guard of {action}: {text}" for action, text in sorted(needed - set(held))]
    found += [f"{spec}: the guard of {action} is both in the code and outside: {text}"
              for (action, text), ways in sorted(held.items()) if len(ways) == 2]
    return found


def _go_cases(said: str, test: str) -> tuple[dict[str, str], str]:
    """How a test of Go and each case of it ended, and the output, from go test -json."""
    ends: dict[str, str] = {}
    out: list[str] = []
    for line in said.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            out.append(line + "\n")
            continue
        out.append(event.get("Output", ""))
        name = event.get("Test", "")
        if event["Action"] in {"pass", "fail", "skip"} and (name == test or name.startswith(test + "/")):
            ends[name] = event["Action"]
    return ends, "".join(out)


def _python_cases(report: Path, test: str) -> dict[str, str]:
    """The same of a test of Python, from pytest's own report."""
    path, *classes, name = test.split("::")
    inside = ".".join((path.removesuffix(".py").replace("/", "."), *classes))
    if not report.is_file():
        return {}
    return {
        case.attrib["name"]: "skip" if case.find("skipped") is not None
        else "fail" if case.find("failure") is not None or case.find("error") is not None else "pass"
        for case in ET.parse(report).iter("testcase")  # noqa: S314 - pytest's own, of this run
        if case.attrib.get("classname") == inside
        and (case.attrib["name"] == name or case.attrib["name"].startswith(name + "["))
    }


def _run(test: str, *, emulator: bool, tree: Path) -> tuple[bool, dict[str, str], str]:
    """Whether the run ended well, how the test and each case of it ended, and the output."""
    env = {name: value for name, value in os.environ.items() if emulator or name not in EMULATOR}
    for name in ("GOOGLE_APPLICATION_CREDENTIALS", "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE"):
        env.pop(name, None)
    if emulator:
        env |= {"FASTPATH_SPANNER_EMULATOR": "1", "TR_CONFORMANCE_EMULATOR_SCHEMA": "1"}
    if "::" in test:
        # Nor a compiled file, which one of the same size and second would be taken for.
        env |= {"PYTHONPATH": "src:.", "PYTHONDONTWRITEBYTECODE": "1"}
        report = tree / ".code-guards.xml"
        report.unlink(missing_ok=True)
        command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", f"--junitxml={report}", test]
        cwd = tree
    else:
        package, _, name = test.partition(" ")
        module, _, inside = package.partition("/")
        pattern = "/".join(f"^{re.escape(part)}$" for part in name.split("/"))
        command, cwd = ["go", "test", "-count=1", "-json", "-run", pattern, f"./{inside}"], tree / module
    try:
        ran = subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True, timeout=TIMEOUT_SECONDS)  # noqa: S603 - a test command that a reviewed table names
    except subprocess.TimeoutExpired:
        return False, {}, f"no end in {TIMEOUT_SECONDS} s"
    if "::" in test:
        ends, out = _python_cases(report, test), ran.stdout
    else:
        ends, out = _go_cases(ran.stdout, name)
    return ran.returncode == 0, ends, out + ran.stderr


def _passes(run: tuple[bool, dict[str, str], str]) -> bool:
    """The test ran, and it and each case of it passed."""
    well, ends, _ = run
    return well and bool(ends) and set(ends.values()) == {"pass"}


def _fails(run: tuple[bool, dict[str, str], str], sound: dict[str, str]) -> bool:
    """A case that passed before failed, and none that did not."""
    well, ends, _ = run
    failed = {case for case, end in ends.items() if end == "fail"}
    return not well and bool(failed) and failed <= set(sound)


def plant(places: Iterable[tuple[str, Place]], root: Path = ROOT) -> int:
    """Take each out of a copy of the code. Returns how many no test noticed."""
    missed = 0
    with tempfile.TemporaryDirectory(prefix="code-guards-") as folder:
        # Some tests hold the path that git says they are at to their own.
        tree = Path(folder).resolve()
        tracked = subprocess.run(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],  # noqa: S603,S607 - git, fixed argv
                                 cwd=root, capture_output=True, check=True).stdout
        subprocess.run(["rsync", "-a", "--from0", "--files-from=-", f"{root}/", f"{tree}/"], input=tracked, check=True)  # noqa: S603,S607 - rsync, fixed argv
        for command in (["init", "-q"], ["add", "-A", "-f"]):
            # Some tests ask git what is tracked.
            subprocess.run(["git", "-C", str(tree), *command], check=True)  # noqa: S603,S607 - git, fixed argv
        sound: dict[tuple[str, bool], dict[str, str]] = {}
        for spec, place in places:
            test, emulator = place["test"], place.get("emulator", False)
            what = f"{spec} {place['action']}: {' '.join(place['text'].split())} [{place['file']}]"
            path = tree / place["file"]
            whole = path.read_text()

            if (test, emulator) not in sound:
                first = _run(test, emulator=emulator, tree=tree)
                sound[test, emulator] = first[1] if _passes(first) else {}
                if not _passes(first):
                    print(f"{test} does not pass on the code as it is\n{first[2][-2000:]}", flush=True)
            before, changed, out = sound[test, emulator], without(whole, place), ""
            noticed = bool(before)
            for text in (changed, whole, changed) if noticed else ():
                path.write_text(text)
                again = _run(test, emulator=emulator, tree=tree)
                if not (_passes(again) if text == whole else _fails(again, before)):
                    noticed, out = False, again[2]
                    break
            path.write_text(whole)
            print(f"{'noticed' if noticed else 'MISSED '} {what} {test}", flush=True)
            if not noticed:
                missed += 1
                print(out[-2000:], flush=True)
    return missed


def self_test() -> None:
    guards = "\n".join(
        f"[[guard]]\naction = '{action}'\ntext = '{text}'\nbreaks = '{breaks}'"
        for action, text, breaks in (
            ("Add", "small", "Sum"), ("Add", "odd", "nothing"), ("Add", "outer", "Sum"), ("End", "open", "TypeOK")))
    good = '''
[[place]]
action = "Add"
text = "small"
file = "code.py"
old = "if n < 3"
new = "if True"
test = "test_code.py::test_small"

[[place]]
action = "Add"
text = "outer"
outside = "the caller"
'''
    with tempfile.TemporaryDirectory(prefix="code-guards-test-") as folder:
        root = Path(folder)
        (root / "proofs").mkdir()
        (root / "proofs/S.guards.toml").write_text(guards)
        (root / "code.py").write_text("def add(n):\n    return n if n < 3 else 0\n")
        (root / "test_code.py").write_text(
            "from code import add\ndef test_small():\n    assert add(9) == 0\ndef test_any():\n    assert add(1) == 1\n")

        def said(table: str) -> list[str]:
            (root / "proofs/S.code.toml").write_text(table)
            return problems("S", root)

        assert problems("S", root) == ["S: it has no table"] and said(good) == []
        for old, new, problem in (
            ('text = "small"', 'text = "odd"', "no place for the guard of Add: small"),
            ('text = "small"', 'text = "big"', "the spec has no such guard"),
            ("if n < 3", "if n < 4", "0 times in code.py"), ("if n < 3", "n", "times in code.py"),
            ('new = "if True"', 'new = "if n < 3"', "nothing is taken out"),
            ('old = "if n < 3"\nnew = "if True"', "old = []\nnew = []", "nothing is taken out"),
            ('old = "if n < 3"\nnew = "if True"', 'old = ["if n < 3", "3 else"]\nnew = ["if True", "4 else"]', "overlaps"),
            ("test_small", "test_big", "there is no test"), ('"the caller"', '" "', "says by what"),
            ('file = "code.py"\n', "", "needs"), ('text = "outer"', 'text = "small"', "both in the code and outside"),
        ):
            table = good.replace(old, new, 1)
            assert table != good and any(problem in each for each in said(table)), (old, new, said(table))
    # What one puts in is nothing to another: "n < 3" comes from the first here.
    both = dict(_placed(good)[0], old=["add(n)", "if n < 3"], new=["add(n, m=n < 3)", "if m"])
    assert without("def add(n):\n    return n if n < 3 else 0\n", both) == "def add(n, m=n < 3):\n    return n if m else 0\n"
    place = _placed(good)[0]
    for missed, test, new in (
        (0, "test_small", "if True"), (1, "test_any", "if True"), (1, "test_small", "if ("),
        (1, "test_says_so", "if True"), (0, "test_each", "if True"), (0, "test_each[9]", "if True"),
        (1, "test_each[1]", "if True"), (1, "test_some", "if True"), (1, "test_once", "if True"),
    ):
        _planted(dict(place, test=f"test_own.py::{test}", file="own.py", new=new), missed)
    events = [("run", "TestX"), ("fail", "TestX/a"), ("pass", "TestX/b"), ("output", "TestX"), ("fail", "TestX"), ("pass", "TestXs")]
    said_by_go = "\n".join(json.dumps({"Action": action, "Test": test, "Output": "--- FAIL: TestXs (0.00s)\n" * (action == "output")})
                          for action, test in events)
    assert _go_cases("# built\n" + said_by_go, "TestX") == (
        {"TestX/a": "fail", "TestX/b": "pass", "TestX": "fail"}, "# built\n--- FAIL: TestXs (0.00s)\n")
    passed = {"TestX": "pass", "TestX/a": "pass"}
    for well, ends, seen in (
        (False, {"TestX": "fail", "TestX/a": "fail"}, True), (True, {"TestX": "fail"}, False), (False, {}, False),
        (False, {"TestX": "fail", "TestX/new": "fail"}, False), (False, {"TestX": "pass"}, False),
    ):
        assert _fails((well, ends, ""), passed) is seen
    assert not _passes((True, {"TestX": "pass", "TestX/a": "skip"}, "")) and not _passes((True, {}, ""))


OWN_TESTS = '''
from pathlib import Path

import pytest
from own import add


def test_small():
    assert add(9) == 0


def test_any():
    assert add(1) == 1


def test_says_so():
    print("FAILED test_own.py::test_says_so", add(9))


@pytest.mark.parametrize("n", [1, 9])
def test_each(n):
    assert add(n) == n % 9


@pytest.mark.parametrize("n", [1, 9])
def test_some(n):
    if n == 1:
        pytest.skip("this one is not run")
    assert add(n) == 0


def test_once():
    # Fails at its second run, whatever the code is, as on a slow machine.
    runs = Path("runs")
    runs.write_text(runs.read_text() + "x" if runs.exists() else "x")
    assert runs.read_text() != "xx"
'''


def _placed(table: str) -> list[Place]:
    return [dict(place) for place in tomllib.loads(table)["place"]]


def _planted(place: Place, missed: int) -> None:
    """A run of one place over a small tree of its own."""
    with tempfile.TemporaryDirectory(prefix="code-guards-test-") as folder:
        root = Path(folder)
        (root / "own.py").write_text("def add(n):\n    return n if n < 3 else 0\n")
        (root / "test_own.py").write_text(OWN_TESTS)
        for command in (["git", "init", "-q"], ["git", "add", "-A"]):
            subprocess.run(command, cwd=root, check=True)  # noqa: S603 - a planting command made here
        assert plant([("S", place)], root) == missed, place


def main(arguments: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("spec", nargs="*")
    parser.add_argument("--plant", action="store_true")
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--shard", default="0/1")
    parser.add_argument("--action")
    asked = parser.parse_args(arguments)
    if asked.self_test:
        self_test()
        return 0
    names = asked.spec or SPECS
    wrong = [problem for name in names for problem in problems(name)]
    for problem in wrong:
        print(problem, file=sys.stderr)
    if wrong or not asked.plant:
        return bool(wrong)
    index, of = (int(part) for part in asked.shard.split("/"))
    if not 0 <= index < of:
        parser.error(f"there is no shard {asked.shard}")
    places = [(name, place) for name in names for place in _table(PROOFS / f"{name}.code.toml", "place")
              if "outside" not in place and asked.action in (None, place["action"])]
    if not places[index::of]:
        parser.error("that is no place at all")
    return bool(plant(places[index::of]))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
