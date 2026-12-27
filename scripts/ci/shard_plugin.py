"""The pytest options that say which part of the suite a CI shard runs.

scripts/ci/shard_files.py chooses a shard's files and prints these options;
tests/conftest.py loads this module in every session. None of the options is
given outside CI, and then it changes nothing. It does not import the planner:
what tests/conftest.py loads decides which changes run the heavy lane
(commit_scope.py's heavy closure), and the planner names most of scripts/ci.

PYTEST_DONT_REWRITE: named in pytest_plugins, like failure_record.py.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any, NoReturn

import pytest

from scripts.ci.shard_common import cost, fraction

# A test this long starts first, or one worker is still on it when the others
# are done.
LONG_TEST = 30.0


def lightest_first(weights: Mapping[str, float], bins: int) -> dict[str, int]:
    """Each key's bin: heaviest key first, into the lightest bin."""
    loads = [0.0] * bins
    placed: dict[str, int] = {}
    for key in sorted(weights, key=lambda key: (-weights[key], key)):
        at = min(range(bins), key=lambda index: (loads[index], index))
        loads[at] += weights[key]
        placed[key] = at
    return placed


def file_part(text: str) -> tuple[str, tuple[int, int]]:
    path, _, part = text.rpartition("=")
    if not path:
        raise argparse.ArgumentTypeError(f"expected FILE=K/N, not {text!r}")
    return path, fraction(part)


def pytest_addoption(parser: Any) -> None:
    group = parser.getgroup("CI shards (scripts/ci/shard_files.py)")
    group.addoption("--ci-shard", type=fraction, default=None, metavar="K/N", help="which shard this session is")
    group.addoption("--ci-weights", default=None, metavar="FILE", help="recorded seconds of each test")
    group.addoption("--ci-file", action="append", default=[], metavar="FILE",
                    help="collect no test file but these, which must all be under the paths given")
    group.addoption("--ci-part", type=file_part, action="append", default=[], metavar="FILE=K/N",
                    help="run only part K of N of FILE's tests")


# The files this session collected, when --ci-file names some.
_FOUND = pytest.StashKey[set[str]]()
# How many tests the shard's files hold, before any is deselected, if that can
# be why none is left for the shard. With pytest-xdist only the workers know,
# and each tells the controller, which keeps what every one said.
_HELD = pytest.StashKey[list[int]]()


def pytest_ignore_collect(collection_path: Path, config: Any) -> bool | None:
    files = config.getoption("ci_file")
    if not files:
        return None
    path = collection_path.relative_to(config.rootpath).as_posix()
    if collection_path.is_dir():
        # Nor a directory without any: its conftest.py would be loaded, which
        # commit_scope.py does not count among what the shard's job runs.
        return None if path == "." or any(file.startswith(f"{path}/") for file in files) else True
    return True if collection_path.suffix == ".py" and path not in files else None


@pytest.hookimpl(wrapper=True)
def pytest_collect_file(file_path: Path, parent: Any) -> Iterator[None]:
    # Found is what something collects. A conftest.py or an option can leave a
    # file out before, and pytest passes over a name that is no test file's.
    collectors = yield
    if collectors and parent.config.getoption("ci_file"):
        found = parent.config.stash.setdefault(_FOUND, set())
        found.add(file_path.relative_to(parent.config.rootpath).as_posix())
    return collectors


def refuse(config: Any, message: str) -> NoReturn:
    # pytest-xdist drops the message of a worker that stops here, but the
    # worker's stderr is the job's.
    with config.pluginmanager.getplugin("capturemanager").global_and_fixture_disabled():
        print(f"::error title=Test shards::{message}", file=sys.stderr, flush=True)
    raise pytest.UsageError(message)


def item_weights(items: Sequence[Any], durations: Mapping[str, float]) -> dict[str, float]:
    """What each collected test is expected to take of the shard. A loadgroup
    worker appends "@<group>" to the ID of a test in an xdist group, before or
    after this module's hook, so an ID that is not recorded is looked up
    without it."""
    durations = {nodeid: cost(nodeid, seconds) for nodeid, seconds in durations.items()}
    plain = {nodeid.partition("@")[0]: seconds for nodeid, seconds in durations.items()}
    found = {item.nodeid: durations.get(item.nodeid, plain.get(item.nodeid.partition("@")[0])) for item in items}
    # What an unrecorded test counts for. It must depend on nothing but `items`:
    # see keep().
    usual = statistics.median([seconds for seconds in found.values() if seconds is not None] or [1.0])
    return {nodeid: usual if seconds is None else seconds for nodeid, seconds in found.items()}


def keep(items: Sequence[Any], paths: Sequence[str], durations: Mapping[str, float],
         parts: Mapping[str, tuple[int, int]]) -> list[Any]:
    """The items of this shard: of a divided file, those placed in its part.

    Every shard that has a part of a file places all the file's tests, and each
    must come to the same result, or a test runs nowhere and no one is told. So
    a file is placed by its own tests alone: the shards' other files differ."""
    kept = set()
    for path, (part, count) in parts.items():
        own = item_weights([item for item, its in zip(items, paths, strict=True) if its == path], durations)
        kept |= {nodeid for nodeid, at in lightest_first(own, count).items() if at == part - 1}
    return [item for item, its in zip(items, paths, strict=True) if its not in parts or item.nodeid in kept]


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_collection_modifyitems(config: Any, items: list[Any]) -> Iterator[None]:
    """After -m and -k have deselected: keep this shard's parts, and start long tests first."""
    held = len(items)
    yield
    if config.getoption("ci_shard") is None:
        return
    if missed := sorted(set(config.getoption("ci_file")) - config.stash.get(_FOUND, set())):
        # Something else left them out, and their tests would run nowhere.
        refuse(config, f"--ci-file names files that were not collected: {' '.join(missed)}")
    if twice := [nodeid for nodeid, count in Counter(item.nodeid for item in items).items() if count > 1]:
        # pytest-xdist runs one test of an ID, and says nothing of the others.
        refuse(config, f"several tests have one ID: {' '.join(sorted(twice)[:5])}")
    recorded = json.loads(Path(config.rootpath, config.getoption("ci_weights")).read_text(encoding="utf-8"))
    if not items and set(config.getoption("ci_file")) & {nodeid.partition("::")[0] for nodeid in recorded}:
        # -m and -k left nothing of files whose tests have run in this job: the
        # marker has another name now, or the job.
        held = 0
    config.stash[_HELD] = [held]
    if hasattr(config, "workeroutput"):
        config.workeroutput["ci_held"] = held
    paths = [item.path.relative_to(config.rootpath).as_posix() for item in items]
    chosen = keep(items, paths, recorded, dict(config.getoption("ci_part")))
    if len(chosen) != len(items):
        ours = {id(item) for item in chosen}
        config.hook.pytest_deselected(items=[item for item in items if id(item) not in ours])
    weights = item_weights(chosen, recorded)
    items[:] = sorted(chosen, key=lambda item: -weights[item.nodeid] if weights[item.nodeid] >= LONG_TEST else 0.0)


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node: Any) -> None:
    """In pytest-xdist's controller, when a worker has ended."""
    held = getattr(node, "workeroutput", {}).get("ci_held", 0)
    node.config.stash.setdefault(_HELD, []).append(held)


@pytest.hookimpl(tryfirst=True)
def pytest_sessionfinish(session: Any, exitstatus: Any) -> None:
    """A shard whose files hold tests, all of them another shard's or left out
    by a marker, has passed. That can only be known here: which tests a file
    has, and which a marker leaves out, pytest finds out by collecting. A
    session that collected nothing still fails, as does one that misses a file,
    that a marker leaves without tests which ran before, or whose worker did not
    say, and so does the only shard."""
    config = session.config
    shard, held = config.getoption("ci_shard"), min(config.stash.get(_HELD, [0]))
    if exitstatus == pytest.ExitCode.NO_TESTS_COLLECTED and shard is not None and shard[1] > 1 and held:
        session.exitstatus = pytest.ExitCode.OK
        print(f"\nshard {shard[0]}/{shard[1]}: its files hold {held} tests, none of them for this shard")
