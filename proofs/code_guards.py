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
  test = "fastpath/internal/store TestX"    or "tests/test_x.py::test_y"
  emulator = true           if the test needs the Spanner emulator

A guard can stand in several places, and has a [[place]] for each. Where two
checks in a file each hold it alone, `old` and `new` are lists, which are taken out
together. One that no code of ours can break says who holds it instead:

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

--plant first runs each test on the code as it is, where it must pass. A test
fails of the guard only if it says so by name: code that does not compile, or a
test that was skipped or did not run, fails the check. The emulator is found by
SPANNER_EMULATOR_HOST.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Iterable
from pathlib import Path
from typing import Any

PROOFS = Path(__file__).resolve().parent
ROOT = PROOFS.parent
PLACE = {"action", "text", "file", "old", "new", "test", "emulator"}
OUTSIDE = {"action", "text", "outside"}
TIMEOUT_SECONDS = 600
# What says that there is an emulator, to a test that uses one if it is there.
EMULATOR = {"SPANNER_EMULATOR_HOST", "FASTPATH_SPANNER_EMULATOR", "TR_CONFORMANCE_EMULATOR_SCHEMA"}

Place = dict[str, Any]


def specs(proofs: Path = PROOFS) -> list[str]:
    return sorted(path.name.removesuffix(".code.toml") for path in proofs.glob("*.code.toml"))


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
        for old, new in edits(place):
            times = path.read_text().count(old) if path.is_file() else 0
            if times != 1 or not old.strip():
                found.append(f"{where}: its code is {times} times in {place['file']}")
            if old == new:
                found.append(f"{where}: nothing is taken out")
        if not _test_exists(place["test"], root):
            found.append(f"{where}: there is no test {place['test']}")
    found += [f"{spec}: no place for the guard of {action}: {text}" for action, text in sorted(needed - set(held))]
    found += [f"{spec}: the guard of {action} is both in the code and outside: {text}"
              for (action, text), ways in sorted(held.items()) if len(ways) == 2]
    return found


def _run(test: str, *, emulator: bool, tree: Path) -> tuple[str, str]:
    """"passed", "failed" if the test itself says so, or "neither"; and the output."""
    env = {name: value for name, value in os.environ.items() if emulator or name not in EMULATOR}
    for name in ("GOOGLE_APPLICATION_CREDENTIALS", "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE"):
        env.pop(name, None)
    if emulator:
        env |= {"FASTPATH_SPANNER_EMULATOR": "1", "TR_CONFORMANCE_EMULATOR_SCHEMA": "1"}
    if "::" in test:
        # Nor a compiled file, which one of the same size and second would be taken for.
        env |= {"PYTHONPATH": "src:.", "PYTHONDONTWRITEBYTECODE": "1"}
        command, cwd = [sys.executable, "-m", "pytest", "-q", "-rA", "-p", "no:cacheprovider", test], tree
        failed, passed = rf"^FAILED {re.escape(test)}", rf"^PASSED {re.escape(test)}"
    else:
        package, _, name = test.partition(" ")
        module, _, inside = package.partition("/")
        pattern = "/".join(f"^{re.escape(part)}$" for part in name.split("/"))
        command, cwd = ["go", "test", "-count=1", "-v", "-run", pattern, f"./{inside}"], tree / module
        failed, passed = rf"^\s*--- FAIL: {re.escape(name)} ", rf"^\s*--- PASS: {re.escape(name)} "
    try:
        ran = subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True, timeout=TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        return "neither", f"no end in {TIMEOUT_SECONDS} s"
    out = ran.stdout + ran.stderr
    if re.search(failed, out, re.M):
        return "failed", out
    return ("passed" if ran.returncode == 0 and re.search(passed, out, re.M) else "neither"), out


def plant(places: Iterable[tuple[str, Place]], root: Path = ROOT) -> int:
    """Take each out of a copy of the code. Returns how many no test noticed."""
    missed = 0
    with tempfile.TemporaryDirectory(prefix="code-guards-") as folder:
        # Some tests hold the path that git says they are at to their own.
        tree = Path(folder).resolve()
        tracked = subprocess.run(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                                 cwd=root, capture_output=True, check=True).stdout
        subprocess.run(["rsync", "-a", "--from0", "--files-from=-", f"{root}/", f"{tree}/"], input=tracked, check=True)
        for command in (["init", "-q"], ["add", "-A", "-f"]):
            # Some tests ask git what is tracked.
            subprocess.run(["git", "-C", str(tree), *command], check=True)
        sound: dict[tuple[str, bool], bool] = {}
        for spec, place in places:
            test, emulator = place["test"], place.get("emulator", False)
            what = f"{spec} {place['action']}: {' '.join(place['text'].split())} [{place['file']}]"
            if (test, emulator) not in sound:
                end, out = _run(test, emulator=emulator, tree=tree)
                sound[test, emulator] = end == "passed"
                if end != "passed":
                    print(f"{test} does not pass on the code as it is\n{out[-2000:]}", flush=True)
            path = tree / place["file"]
            whole = path.read_text()
            changed = whole
            for old, new in edits(place):
                changed = changed.replace(old, new)
            path.write_text(changed)
            end, out = _run(test, emulator=emulator, tree=tree) if sound[test, emulator] else ("neither", "")
            path.write_text(whole)
            print(f"{'noticed' if end == 'failed' else 'MISSED '} {what} {test}", flush=True)
            if end != "failed":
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

        assert specs(root / "proofs") == [] and said(good) == [] and specs(root / "proofs") == ["S"]
        for old, new, problem in (
            ('text = "small"', 'text = "odd"', "no place for the guard of Add: small"),
            ('text = "small"', 'text = "big"', "the spec has no such guard"),
            ("if n < 3", "if n < 4", "0 times in code.py"), ("if n < 3", "n", "times in code.py"),
            ('new = "if True"', 'new = "if n < 3"', "nothing is taken out"),
            ("test_small", "test_big", "there is no test"), ('"the caller"', '" "', "says by what"),
            ('file = "code.py"\n', "", "needs"), ('text = "outer"', 'text = "small"', "both in the code and outside"),
        ):
            table = good.replace(old, new, 1)
            assert table != good and any(problem in each for each in said(table)), (old, new, said(table))
    place = _placed(good)[0]
    for missed, test, new in ((0, "test_small", "if True"), (1, "test_any", "if True"), (1, "test_small", "if (")):
        _planted(dict(place, test=f"test_own.py::{test}", file="own.py", new=new), missed)


def _placed(table: str) -> list[Place]:
    return [dict(place) for place in tomllib.loads(table)["place"]]


def _planted(place: Place, missed: int) -> None:
    """A run of one place over a small tree of its own."""
    with tempfile.TemporaryDirectory(prefix="code-guards-test-") as folder:
        root = Path(folder)
        (root / "own.py").write_text("def add(n):\n    return n if n < 3 else 0\n")
        (root / "test_own.py").write_text(
            "from own import add\n\n\ndef test_small():\n    assert add(9) == 0\n\n\ndef test_any():\n    assert add(1) == 1\n")
        for command in (["git", "init", "-q"], ["git", "add", "-A"]):
            subprocess.run(command, cwd=root, check=True)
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
    names = asked.spec or specs()
    wrong = [problem for name in names for problem in problems(name)]
    for problem in wrong:
        print(problem, file=sys.stderr)
    if wrong or not asked.plant:
        return bool(wrong)
    index, of = (int(part) for part in asked.shard.split("/"))
    places = [(name, place) for name in names for place in _table(PROOFS / f"{name}.code.toml", "place")
              if "outside" not in place and asked.action in (None, place["action"])]
    return bool(plant(places[index::of]))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
