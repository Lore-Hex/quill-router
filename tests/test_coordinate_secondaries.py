from __future__ import annotations

import json
import os
import signal
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.deploy import coordinate_secondaries as coordinator
from scripts.deploy.coordinate_secondaries import REGIONS, coordinate

HANG_GUARD_SECONDS = 120.0
POLL = .005
# The fake clock's first reading, between two tenths of a second: a start taken
# for zero, or rounded, shows in what is left of a limit.
STARTED = 1000.53125
# The clock the coordinator reads moves on by each sleep it asks for. Its limit
# is far more than the sleeps of a slow run add up to, so only a test's own
# step (install_clock) gets there.
LIMIT = 1000.0


@pytest.fixture
def worker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("TR_DEPLOY_MUTEX_OPERATION", "operation1")
    monkeypatch.setenv("TR_DEPLOY_MUTEX_GENERATION", "42")
    for region, key in REGIONS.items():
        monkeypatch.setenv(key, region + "-new")
    monkeypatch.setenv("EVENTS", str(tmp_path / "events"))
    # Real processes and handoff files, no cloud calls and no fake wait().
    program = tmp_path / "worker.py"
    program.write_text('''import json, os, pathlib, sys, time
region = sys.argv[1]
ready = pathlib.Path(os.environ['TR_SECONDARY_READY_FILE'])
abort = pathlib.Path(os.environ['TR_SECONDARY_ABORT_FILE'])
def event(name):
    with open(os.environ['EVENTS'], 'a') as stream:
        stream.write(json.dumps([region, name]) + '\\n')
def wait_for(condition):
    deadline = time.monotonic() + float(os.environ.get('WAIT', '120'))
    while not condition():
        if time.monotonic() > deadline:
            raise RuntimeError('test worker handshake timed out')
        time.sleep(.005)
event('ramp')
(ready.parent / (region + '.started')).touch()
if region == os.environ.get('FAIL_EARLY'):
    sys.exit(1)
if os.environ.get('HANG') or region == os.environ.get('HANG_REGION'):
    time.sleep(120)
    (ready.parent / (region + '.slept')).touch()
if os.environ.get('SIBLING_ABORT'):
    # staged_traffic.sh: a shift after a sibling's failure rolls back instead.
    wait_for(abort.exists)
    (ready.parent / (region + '.rolling_back')).touch()
    if os.environ.get('ROLLBACK_GATE'):
        wait_for((ready.parent / 'allow_rollback').exists)
    event('rolled_back')
    sys.exit(1)
if os.environ.get('BARRIER'):
    # No region canaries until every region has begun its ramp.
    barrier_abort = ready.parent / 'barrier_abort'
    wait_for(lambda: barrier_abort.exists() or all(
        (ready.parent / (name + '.started')).exists()
        for name in ('europe-west4', 'us-east4', 'southamerica-east1')))
    if barrier_abort.exists():
        sys.exit(1)
if os.environ.get('FAIL_LATE') and region == 'us-east4':
    wait_for(abort.exists)
    event('retained')
    event('billing')
    sys.exit(0)
event('canary')
bad = os.environ.get('BAD_HANDOFF_REGION')
if bad and region != bad:
    # staged_traffic.sh checks the abort file again before its handoff.
    wait_for(abort.exists)
    (ready.parent / (region + '.rolling_back')).touch()
    if os.environ.get('ROLLBACK_GATE'):
        wait_for((ready.parent / 'allow_rollback').exists)
    event('rolled_back')
    sys.exit(1)
if not os.environ.get('NO_HANDOFF'):
    # Match staged_traffic.sh: readers must never observe a partial handoff.
    pending = pathlib.Path(str(ready) + '.tmp')
    operation = 'old-operation' if region == bad else os.environ.get('HANDOFF_OPERATION', 'operation1')
    pending.write_text(region + '\\n' + region + '-new\\n' + operation + '\\n')
    pending.replace(ready)
event('drain')
if region == os.environ.get('FAIL_LATE'):
    wait_for((ready.parent / 'us-east4.started').exists)
    sys.exit(1)
if not os.environ.get('NO_HANDOFF'):
    wait_for((ready.parent / 'southamerica-east1.started').exists)
event('retained')
event('billing')
''')
    script = tmp_path / "worker.sh"
    script.write_text(f'#!/bin/bash\nexec {sys.executable} "{program}" "$2"\n')
    return script


STARTED_WORKERS: list = []


@pytest.fixture(autouse=True)
def no_worker_outlives_its_test() -> Iterator[None]:
    """A test that fails on the way may leave the coordinator before it has
    ended its workers."""
    yield
    while STARTED_WORKERS:
        child = STARTED_WORKERS.pop()
        if child.poll() is None:
            os.killpg(child.pid, signal.SIGKILL)
        type(child).wait(child)


def record_children(monkeypatch: pytest.MonkeyPatch) -> list:
    """The workers, as they start. A wait for one to end comes after it was
    told to: before that it would go on until the wait's limit."""
    children = []
    told = []
    popen, killpg = coordinator.subprocess.Popen, os.killpg

    def tell(group: int, signum: int) -> None:
        killpg(group, signum)
        if signum in (signal.SIGTERM, signal.SIGKILL):
            told.append(group)

    def record_child(*args, **kwargs):
        child = popen(*args, **kwargs)
        children.append(child)
        STARTED_WORKERS.append(child)
        wait = child.wait

        def wait_for_the_end(timeout=None):
            assert child.pid in told or child.poll() is not None, "waits for a worker not told to end"
            return wait(timeout)

        child.wait = wait_for_the_end
        return child

    monkeypatch.setattr(coordinator.subprocess, "Popen", record_child)
    monkeypatch.setattr(coordinator.os, "killpg", tell)
    return children


def install_clock(monkeypatch: pytest.MonkeyPatch, on_sleep) -> list[float]:
    now = [STARTED]
    real_deadline = time.monotonic() + HANG_GUARD_SECONDS

    def fake_sleep(seconds: float) -> None:
        assert time.monotonic() < real_deadline, "timed out waiting for coordinator step"
        assert seconds == POLL, "the coordinator looks again after one poll interval"
        now[0] += seconds
        on_sleep(now)
        time.sleep(POLL)

    monkeypatch.setattr(
        coordinator, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=fake_sleep),
    )
    return now


def events(tmp_path: Path) -> list[list[str]]:
    return [json.loads(line) for line in (tmp_path / "events").read_text().splitlines()]


def test_ramps_are_serial_but_full_drains_overlap(worker: Path, tmp_path: Path) -> None:
    assert coordinate(worker, tmp_path, poll_seconds=POLL) == 0
    log = events(tmp_path)
    regions = list(REGIONS)
    for first, second in zip(regions, regions[1:], strict=False):
        assert log.index([first, "canary"]) < log.index([second, "ramp"])
        assert log.index([second, "ramp"]) < log.index([first, "retained"])
    for region in regions:
        assert [region, "retained"] in log and [region, "billing"] in log


def test_failure_before_handoff_stops_other_regions(worker: Path, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("FAIL_EARLY", "europe-west4")
    assert coordinate(worker, tmp_path, poll_seconds=POLL) == 1
    assert events(tmp_path) == [["europe-west4", "ramp"]]


def test_late_failure_stops_admission_and_joins_retention(worker: Path, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("FAIL_LATE", "europe-west4")
    assert coordinate(worker, tmp_path, poll_seconds=POLL) == 1
    log = events(tmp_path)
    assert ["us-east4", "retained"] in log
    assert ["southamerica-east1", "ramp"] not in log


def test_no_handoff_falls_back_to_serial_completion(worker: Path, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("NO_HANDOFF", "1")
    assert coordinate(worker, tmp_path, poll_seconds=POLL) == 0
    log = events(tmp_path)
    assert log.index(["europe-west4", "retained"]) < log.index(["us-east4", "ramp"])


def test_wrong_operation_cannot_admit_next_region(worker: Path, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HANDOFF_OPERATION", "old-operation")
    with pytest.raises(ValueError, match="invalid retention handoff"):
        coordinate(worker, tmp_path, poll_seconds=POLL)
    assert ["us-east4", "ramp"] not in events(tmp_path)


def test_timeout_reaps_workers_without_starting_another(worker: Path, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HANG", "1")
    children = record_children(monkeypatch)
    phase = [0]

    def advance(now: list[float]) -> None:
        assert len(children) == 1 and not (tmp_path / "us-east4.started").exists()
        if phase[0] == 0 and (tmp_path / "europe-west4.started").exists():
            phase[0] = 1
            now[0] = STARTED + LIMIT / 2
        elif phase[0] == 1:
            # Looked at once more halfway: still the one worker, and alive.
            assert children[0].poll() is None
            phase[0] = 2
            now[0] = STARTED + LIMIT - 0.25
        elif phase[0] == 2:
            assert children[0].poll() is None
            phase[0] = 3
            now[0] = STARTED + LIMIT + 0.25

    now = install_clock(monkeypatch, advance)
    with pytest.raises(TimeoutError, match="retaining reservation"):
        coordinate(worker, tmp_path, poll_seconds=POLL, timeout=LIMIT)
    assert phase[0] == 3 and now[0] == STARTED + LIMIT + 0.25
    assert len(children) == 1 and children[0].poll() is not None
    assert not (tmp_path / "europe-west4.slept").exists()
    assert events(tmp_path) == [["europe-west4", "ramp"]]


def test_ramps_start_together_by_default(worker: Path, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("BARRIER", "1")
    assert coordinate(worker, tmp_path, poll_seconds=POLL, serial=False) == 0
    log = events(tmp_path)
    regions = list(REGIONS)
    last_ramp = max(log.index([region, "ramp"]) for region in regions)
    for region in regions:
        assert log.index([region, "canary"]) > last_ramp
        assert [region, "retained"] in log and [region, "billing"] in log


def test_serial_ramps_never_overlap_a_sibling_ramp(worker: Path, tmp_path: Path, monkeypatch) -> None:
    # The barrier needs every ramp begun before any canary: serial cannot.
    monkeypatch.setenv("BARRIER", "1")
    children = record_children(monkeypatch)
    waited, aborted = [0], [False]

    def stop_barrier(now: list[float]) -> None:
        if not aborted[0] and (tmp_path / "europe-west4.started").exists():
            assert len(children) == 1
            assert not (tmp_path / "us-east4.started").exists()
            if waited[0] < 4:
                # The first ramp goes on for minutes, short of the limit.
                waited[0] += 1
                now[0] += LIMIT / 5
                return
            aborted[0] = True
            (tmp_path / "barrier_abort").touch()

    install_clock(monkeypatch, stop_barrier)
    try:
        assert coordinate(worker, tmp_path, poll_seconds=POLL, timeout=LIMIT) == 1
    finally:
        (tmp_path / "barrier_abort").touch()
    assert aborted[0]
    assert ["us-east4", "ramp"] not in events(tmp_path)


def test_together_a_failure_rolls_back_in_flight_siblings(worker: Path, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("FAIL_EARLY", "southamerica-east1")
    monkeypatch.setenv("SIBLING_ABORT", "1")
    monkeypatch.setenv("ROLLBACK_GATE", "1")
    children = record_children(monkeypatch)
    released = [False]

    def release_rollback(_now: list[float]) -> None:
        if (not released[0]
                and (tmp_path / "europe-west4.rolling_back").exists()
                and (tmp_path / "us-east4.rolling_back").exists()):
            assert children[0].poll() is None and children[1].poll() is None
            released[0] = True
            (tmp_path / "allow_rollback").touch()

    install_clock(monkeypatch, release_rollback)
    try:
        assert coordinate(worker, tmp_path, poll_seconds=POLL, serial=False) == 1
    finally:
        (tmp_path / "allow_rollback").touch()
    assert released[0]
    log = events(tmp_path)
    assert ["europe-west4", "rolled_back"] in log and ["us-east4", "rolled_back"] in log
    assert not [event for event in log if event[1] == "canary"]


def test_together_a_wrong_operation_handoff_fails_like_a_worker(worker: Path, tmp_path: Path, monkeypatch) -> None:
    # Siblings may be mid-ramp: the coordinator's abort rolls them back at
    # their next check rather than killing them part way.
    monkeypatch.setenv("BAD_HANDOFF_REGION", "europe-west4")
    monkeypatch.setenv("ROLLBACK_GATE", "1")
    children = record_children(monkeypatch)
    released = [False]

    def release_rollback(_now: list[float]) -> None:
        if (not released[0]
                and (tmp_path / "us-east4.rolling_back").exists()
                and (tmp_path / "southamerica-east1.rolling_back").exists()):
            assert children[1].poll() is None and children[2].poll() is None
            released[0] = True
            (tmp_path / "allow_rollback").touch()

    install_clock(monkeypatch, release_rollback)
    try:
        assert coordinate(worker, tmp_path, poll_seconds=POLL, serial=False) == 1
    finally:
        (tmp_path / "allow_rollback").touch()
    assert released[0]
    log = events(tmp_path)
    assert ["us-east4", "rolled_back"] in log and ["southamerica-east1", "rolled_back"] in log
    assert ["europe-west4", "billing"] in log


@pytest.mark.parametrize("grace", [2 * LIMIT, 20.0], ids=["long", "short"])
def test_together_a_timeout_lets_siblings_roll_back_before_the_kill(worker: Path, tmp_path: Path,
                                                                      monkeypatch, grace: float) -> None:
    monkeypatch.setenv("HANG_REGION", "europe-west4")
    monkeypatch.setenv("SIBLING_ABORT", "1")
    monkeypatch.setenv("ROLLBACK_GATE", "1")
    children = record_children(monkeypatch)
    phase = [0]
    late = STARTED + LIMIT + 1  # The grace begins as this is seen.

    def step(now: list[float]) -> None:
        assert phase[0] != 4, "the coordinator goes on waiting once the grace is over"
        if phase[0] in (1, 2):
            # However long the workers take, the grace stands where it was.
            now[0] -= POLL
        if phase[0] == 0 and all((tmp_path / f"{region}.started").exists() for region in REGIONS):
            phase[0] = 1
            now[0] = late
        elif (phase[0] == 1
              and (tmp_path / "abort").exists()
              and (tmp_path / "us-east4.rolling_back").exists()
              and (tmp_path / "southamerica-east1.rolling_back").exists()):
            assert children[1].poll() is None and children[2].poll() is None
            phase[0] = 2
            now[0] = late + grace / 2
            (tmp_path / "allow_rollback").touch()
        elif phase[0] == 2 and children[1].poll() is not None and children[2].poll() is not None:
            assert children[0].poll() is None
            # The hung one is still given the rest of the grace, to its end.
            phase[0] = 3
            now[0] = late + grace - 0.25
        elif phase[0] == 3:
            assert children[0].poll() is None
            phase[0] = 4
            now[0] = late + grace + 0.25

    install_clock(monkeypatch, step)
    try:
        with pytest.raises(TimeoutError, match="retaining reservation"):
            coordinate(worker, tmp_path, poll_seconds=POLL, timeout=LIMIT, serial=False, abort_grace=grace)
    finally:
        (tmp_path / "allow_rollback").touch()
    # The hung worker is killed once the grace ends, not when its sleep does.
    assert phase[0] == 4
    assert all(child.poll() is not None for child in children)
    assert not (tmp_path / "europe-west4.slept").exists()
    log = events(tmp_path)
    assert ["us-east4", "rolled_back"] in log and ["southamerica-east1", "rolled_back"] in log
    assert ["europe-west4", "rolled_back"] not in log


def test_together_a_cancellation_during_the_grace_still_kills(worker: Path, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HANG", "1")
    children = record_children(monkeypatch)
    phase = [0]

    def step(now: list[float]) -> None:
        if phase[0] == 0 and all((tmp_path / f"{region}.started").exists() for region in REGIONS):
            phase[0] = 1
            now[0] = STARTED + LIMIT + 1
        elif phase[0] == 1 and (tmp_path / "abort").exists():
            phase[0] = 2
            os.kill(os.getpid(), signal.SIGINT)

    now = install_clock(monkeypatch, step)

    def interrupted(signum: int, _frame: object) -> None:
        raise coordinator.RolloutInterrupted(f"signal {signum}")

    previous = signal.signal(signal.SIGINT, interrupted)
    try:
        with pytest.raises(coordinator.RolloutInterrupted):
            coordinate(worker, tmp_path, poll_seconds=POLL, timeout=LIMIT, serial=False, abort_grace=LIMIT)
    finally:
        signal.signal(signal.SIGINT, previous)
    assert phase[0] == 2 and LIMIT < now[0] - STARTED < 2 * LIMIT
    assert len(children) == 3 and all(child.poll() is not None for child in children)
    assert not any((tmp_path / f"{region}.slept").exists() for region in REGIONS)


def test_a_cancellation_inside_poll_is_not_swallowed(worker: Path, tmp_path: Path, monkeypatch) -> None:
    # Popen.poll() catches OSError around its waitpid call, so a signal handler
    # raising InterruptedError (an OSError) there was silently dropped: the
    # rollout then waited out the whole grace instead of killing (the CI
    # flake). Deliver the signal's exception from inside waitpid itself.
    monkeypatch.setenv("HANG", "1")
    poll = coordinator.subprocess.Popen._internal_poll
    children = record_children(monkeypatch)
    names = poll.__code__.co_varnames[1:poll.__code__.co_argcount]
    defaults = dict(zip(names[-len(poll.__defaults__):], poll.__defaults__, strict=True))
    real_waitpid = defaults["_waitpid"]
    raised = [False]

    def waitpid(pid: int, options: int):
        if not raised[0] and all((tmp_path / f"{region}.started").exists() for region in REGIONS):
            raised[0] = True
            raise coordinator.RolloutInterrupted("signal inside waitpid")
        return real_waitpid(pid, options)

    def expire_if_swallowed(now: list[float]) -> None:
        if raised[0]:
            now[0] += 2 * LIMIT

    defaults["_waitpid"] = waitpid
    monkeypatch.setattr(poll, "__defaults__", tuple(defaults.values()))
    now = install_clock(monkeypatch, expire_if_swallowed)
    with pytest.raises(coordinator.RolloutInterrupted):
        coordinate(worker, tmp_path, poll_seconds=POLL, timeout=LIMIT, serial=False, abort_grace=LIMIT)
    assert raised[0] and now[0] - STARTED < LIMIT
    assert len(children) == 3 and all(child.poll() is not None for child in children)
    assert not any((tmp_path / f"{region}.slept").exists() for region in REGIONS)
    assert not issubclass(coordinator.RolloutInterrupted, OSError)


def test_together_held_regions_finish_without_a_handoff(worker: Path, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("NO_HANDOFF", "1")
    assert coordinate(worker, tmp_path, poll_seconds=POLL, serial=False) == 0
    assert sorted(region for region, name in events(tmp_path) if name == "billing") == sorted(REGIONS)


@pytest.mark.parametrize(("value", "serial"), [("1", True), (" 1 ", True), ("", False), ("0", False), ("true", False)])
def test_the_repository_variable_restores_serial_ramps(monkeypatch, value: str, serial: bool) -> None:
    monkeypatch.setenv("TR_DEPLOY_SECONDARIES_SERIAL", value)
    seen = {}
    monkeypatch.setattr(coordinator.signal, "signal", lambda *_: None)
    monkeypatch.setattr(coordinator, "coordinate", lambda *_, **kwargs: seen.update(kwargs) or 0)
    assert coordinator.main() == 0
    assert seen == {"serial": serial}


def test_outer_fence_required(worker: Path, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("TR_DEPLOY_MUTEX_GENERATION")
    with pytest.raises(ValueError, match="outer deployment fence"):
        coordinate(worker, tmp_path)
    assert not (tmp_path / "events").exists()
