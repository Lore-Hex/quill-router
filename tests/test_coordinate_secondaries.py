from __future__ import annotations

import errno
import json
import os
import signal
import sys
import time
from collections.abc import Iterator
from contextlib import nullcontext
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
    # us-central1 joins only in the tests that name it (with_primary).
    monkeypatch.delenv(coordinator.PRIMARY_KEY, raising=False)
    for region, key in REGIONS.items():
        monkeypatch.setenv(key, region + "-new")
        monkeypatch.setenv(key.replace("NEW_", "PREV_"), region + "-old")
    for key in coordinator.PRIMARY_NEEDS:
        monkeypatch.setenv(key, "given")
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
if region == os.environ.get('HANG_IN_DRAIN'):
    (ready.parent / (region + '.draining')).touch()
    time.sleep(120)
    (ready.parent / (region + '.slept')).touch()
if os.environ.get('HANG_IN_DRAIN'):
    # staged_traffic.sh: a drain ends with how us-central1 ended.
    result = pathlib.Path(os.environ['TR_PRIMARY_RESULT_FILE'])
    (ready.parent / (region + '.draining')).touch()
    wait_for(result.exists)
    event('primary ' + result.read_text().strip())
    sys.exit(1)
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


def wait_until(condition) -> None:
    deadline = time.monotonic() + HANG_GUARD_SECONDS
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(POLL)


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
        coordinate(worker, tmp_path, poll_seconds=POLL, abort_grace=0)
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
        coordinate(worker, tmp_path, poll_seconds=POLL, timeout=LIMIT, abort_grace=0)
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
    assert seen == {"serial": serial, "on_primary_live": coordinator.report_primary_live}


def test_outer_fence_required(worker: Path, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("TR_DEPLOY_MUTEX_GENERATION")
    with pytest.raises(ValueError, match="outer deployment fence"):
        coordinate(worker, tmp_path)
    assert not (tmp_path / "events").exists()


def test_a_primary_that_never_ends_takes_the_other_regions_back(worker: Path, tmp_path: Path, monkeypatch) -> None:
    # Its limit passes while the others drain. They learn of it within the
    # grace, before anything is killed.
    monkeypatch.setenv(coordinator.PRIMARY_KEY, "us-central1-new")
    monkeypatch.setenv("HANG_IN_DRAIN", coordinator.PRIMARY)
    children = record_children(monkeypatch)
    phase = [0]

    def step(now: list[float]) -> None:
        if phase[0] == 0 and all((tmp_path / f"{region}.draining").exists()
                                 for region in (coordinator.PRIMARY, *REGIONS)):
            assert not (tmp_path / "primary-result").exists()
            phase[0] = 1
            now[0] = STARTED + LIMIT + 1
        elif phase[0] == 1:
            now[0] -= POLL  # However long they take, the grace stands where it was.
            if all(child.poll() is not None for child in children[1:]):
                assert children[0].poll() is None
                phase[0] = 2
                now[0] = STARTED + 4 * LIMIT

    install_clock(monkeypatch, step)
    with pytest.raises(TimeoutError, match="us-central1: worker exceeded"):
        coordinate(worker, tmp_path, poll_seconds=POLL, timeout=LIMIT, serial=False, abort_grace=2 * LIMIT)
    assert phase[0] == 2 and len(children) == 4
    assert all(child.poll() is not None for child in children)
    assert not (tmp_path / "us-central1.slept").exists()
    assert sorted(entry for entry in events(tmp_path) if entry[1].startswith("primary ")) == sorted(
        [region, "primary failed"] for region in REGIONS)


def test_what_the_primary_has_said_of_itself_stands(worker: Path, tmp_path: Path, monkeypatch) -> None:
    # It has passed. The coordinator does not know yet when its time is up.
    worker.write_text('echo passed >"$TR_PRIMARY_RESULT_FILE"\ntouch "$TR_PRIMARY_RESULT_FILE.said"\nexec sleep 120\n')
    monkeypatch.setenv(coordinator.PRIMARY_KEY, "us-central1-new")
    record_children(monkeypatch)

    def step(now: list[float]) -> None:
        if (tmp_path / "primary-result.said").exists():
            now[0] += LIMIT + 1

    install_clock(monkeypatch, step)
    with pytest.raises(TimeoutError):
        coordinate(worker, tmp_path, poll_seconds=POLL, timeout=LIMIT, serial=False, abort_grace=LIMIT)
    assert (tmp_path / "primary-result").read_text() == "passed\n"


def test_a_word_that_cannot_be_said_does_not_cost_the_grace(worker: Path, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv(coordinator.PRIMARY_KEY, "us-central1-new")
    monkeypatch.setenv("HANG_IN_DRAIN", coordinator.PRIMARY)
    children = record_children(monkeypatch)
    limits = []

    def step(now: list[float]) -> None:
        if all((tmp_path / f"{region}.draining").exists() for region in (coordinator.PRIMARY, *REGIONS)):
            assert all(child.poll() is None for child in children)
            limits.append(now[0])
            now[0] += LIMIT + 1

    def full(self: Path, target: Path) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    install_clock(monkeypatch, step)
    monkeypatch.setattr(Path, "hardlink_to", full)
    with pytest.raises(TimeoutError, match="retaining reservation"):
        coordinate(worker, tmp_path, poll_seconds=POLL, timeout=LIMIT, serial=False, abort_grace=LIMIT)
    assert len(limits) == 2  # The workers', and then the grace's.
    assert len(children) == 4 and all(child.poll() is not None for child in children)


def test_serially_too_a_region_at_its_time_limit_goes_back_first(worker: Path, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("SIBLING_ABORT", "1")
    children = record_children(monkeypatch)
    late = STARTED + LIMIT + 1

    def step(now: list[float]) -> None:
        if (tmp_path / "europe-west4.started").exists():
            now[0] = late  # However long the worker takes, the grace stands where it was.

    install_clock(monkeypatch, step)
    with pytest.raises(TimeoutError, match="retaining reservation"):
        coordinate(worker, tmp_path, poll_seconds=POLL, timeout=LIMIT, serial=True, abort_grace=LIMIT)
    assert events(tmp_path) == [["europe-west4", "ramp"], ["europe-west4", "rolled_back"]]
    assert [child.returncode for child in children] == [1]


def test_a_full_disk_stops_the_rollout_before_any_worker_starts(worker: Path, tmp_path: Path, monkeypatch) -> None:
    # What the coordinator will have to say later is on the disk by then.
    children = record_children(monkeypatch)

    def full(self: Path, *_: object, **__: object) -> int:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(Path, "write_text", full)
    with pytest.raises(OSError, match="No space left"):
        coordinate(worker, tmp_path, poll_seconds=POLL, serial=False)
    assert children == []


def test_only_the_first_cancellation_interrupts() -> None:
    before = {number: signal.getsignal(number) for number in coordinator.CANCELLATION}
    try:
        for number in coordinator.CANCELLATION:
            signal.signal(number, coordinator.interrupted)
        with pytest.raises(coordinator.RolloutInterrupted):
            signal.raise_signal(signal.SIGINT)
        signal.raise_signal(signal.SIGTERM)
        signal.raise_signal(signal.SIGINT)
    finally:
        for number, handler in before.items():
            signal.signal(number, handler)


def test_a_stopped_worker_is_over_when_the_script_under_it_is(tmp_path: Path, monkeypatch) -> None:
    # ramp_secondaries.sh ends at once. staged_traffic.sh under it first says
    # which tags it leaves, and that takes as long as its cloud calls.
    inner, outer = tmp_path / "inner.sh", tmp_path / "outer.sh"
    inner.write_text("""cd "$(dirname "$0")"
trap 'until [ -e go ]; do /bin/sleep 0.01; done; touch said; exit 1' TERM
touch trapped
while :; do /bin/sleep 0.01; done
""")
    outer.write_text(f'bash "{inner}"\necho over\n')
    child = coordinator.subprocess.Popen(["bash", str(outer)], start_new_session=True)  # noqa: S603, S607
    STARTED_WORKERS.append(child)
    wait_until((tmp_path / "trapped").exists)
    waited = []

    def looks_again(seconds: float) -> None:
        waited.append(seconds)
        (tmp_path / "go").touch()
        time.sleep(seconds)

    monkeypatch.setattr(coordinator, "time", SimpleNamespace(monotonic=time.monotonic, sleep=looks_again))
    coordinator.stop([child])
    assert waited and (tmp_path / "said").exists()


def test_a_second_cancellation_does_not_end_the_wait_for_the_scripts(tmp_path: Path, monkeypatch) -> None:
    # GitHub sends SIGTERM some seconds after its SIGINT.
    inner, outer = tmp_path / "inner.sh", tmp_path / "outer.sh"
    inner.write_text("""cd "$(dirname "$0")"
trap 'until [ -e go ]; do /bin/sleep 0.01; done; touch said; exit 1' TERM
touch trapped
while :; do /bin/sleep 0.01; done
""")
    outer.write_text(f'bash "{inner}"\necho over\n')
    child = coordinator.subprocess.Popen(["bash", str(outer)], start_new_session=True)  # noqa: S603, S607
    STARTED_WORKERS.append(child)
    wait_until((tmp_path / "trapped").exists)

    def interrupted(number: int, frame: object) -> None:
        raise coordinator.RolloutInterrupted("again")

    def looks_again(seconds: float) -> None:
        if not (tmp_path / "go").exists():
            signal.raise_signal(signal.SIGTERM)
        (tmp_path / "go").touch()
        time.sleep(seconds)

    monkeypatch.setattr(coordinator, "time", SimpleNamespace(monotonic=time.monotonic, sleep=looks_again))
    before = signal.signal(signal.SIGTERM, interrupted)
    try:
        with pytest.raises(coordinator.RolloutInterrupted, match="again"):
            coordinator.stop_all([child])
    finally:
        signal.signal(signal.SIGTERM, before)
    assert (tmp_path / "said").exists()


def test_a_cancellation_right_before_the_clean_up_does_not_skip_it(monkeypatch) -> None:
    child = coordinator.subprocess.Popen(["sleep", "600"], start_new_session=True)  # noqa: S603, S607
    STARTED_WORKERS.append(child)
    held, entered = coordinator.cancellation_held, []

    def interrupted_at_first() -> object:
        entered.append(1)
        if len(entered) == 1:
            raise coordinator.RolloutInterrupted("again")
        return held()

    monkeypatch.setattr(coordinator, "cancellation_held", interrupted_at_first)
    with pytest.raises(coordinator.RolloutInterrupted, match="again"):
        coordinator.stop_all([child])
    assert child.returncode is not None


def test_what_a_dead_worker_started_is_ended_too(worker: Path, tmp_path: Path, monkeypatch) -> None:
    # Its traffic script would go on to the next shift.
    worker.write_text(f"""cd "{tmp_path}"
bash -c 'echo $$ >pid.tmp; mv pid.tmp pid; while :; do /bin/sleep 0.01; done' &
until [ -e pid ]; do /bin/sleep 0.01; done
kill -KILL $$
""")
    assert coordinate(worker, tmp_path, poll_seconds=POLL, serial=True, abort_grace=0) == 1
    script = int((tmp_path / "pid").read_text())

    def gone() -> bool:
        try:
            os.kill(script, 0)
        except ProcessLookupError:
            return True
        return False

    try:
        wait_until(gone)
    finally:
        if not gone():
            os.kill(script, signal.SIGKILL)


def test_a_script_that_does_not_end_is_killed(tmp_path: Path, monkeypatch) -> None:
    inner, outer = tmp_path / "inner.sh", tmp_path / "outer.sh"
    inner.write_text(f"""trap '' TERM
echo $$ >"{tmp_path}/pid.tmp"; mv "{tmp_path}/pid.tmp" "{tmp_path}/pid"
while :; do /bin/sleep 0.01; done
""")
    outer.write_text(f'bash "{inner}"\necho over\n')
    child = coordinator.subprocess.Popen(["bash", str(outer)], start_new_session=True)  # noqa: S603, S607
    STARTED_WORKERS.append(child)
    wait_until((tmp_path / "pid").exists)
    now = [STARTED]

    def later(seconds: float) -> None:
        now[0] += coordinator.STOP_GRACE

    monkeypatch.setattr(coordinator, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=later))
    coordinator.stop([child])

    def gone() -> bool:
        try:
            os.killpg(child.pid, 0)
        except (ProcessLookupError, PermissionError):
            return True
        return False

    wait_until(gone)


def test_a_primarys_wrong_handoff_admits_no_region(worker: Path, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv(coordinator.PRIMARY_KEY, "us-central1-new")
    monkeypatch.setenv("HANDOFF_OPERATION", "old-operation")
    monkeypatch.setenv("FAIL_LATE", "")
    (tmp_path / "southamerica-east1.started").touch()  # The stand-in's drain waits for it.
    live = []
    assert coordinate(worker, tmp_path, poll_seconds=POLL, serial=False,
                      on_primary_live=lambda: live.append(1)) == 1
    assert {region for region, _ in events(tmp_path)} == {coordinator.PRIMARY}
    assert live == []


@pytest.mark.parametrize("serial", [False, True])
def test_a_wrong_handoff_of_a_worker_that_has_ended_well_admits_no_region(
    worker: Path, tmp_path: Path, monkeypatch, serial: bool,
) -> None:
    worker.write_text('echo "$2 started" >>"$EVENTS"\necho wrong >"$TR_SECONDARY_READY_FILE"\n')
    if not serial:
        monkeypatch.setenv(coordinator.PRIMARY_KEY, "us-central1-new")
    start = coordinator.subprocess.Popen

    def start_and_wait(*args, **kwargs):
        # It has ended before the coordinator looks for the first time.
        child = start(*args, **kwargs)
        child.wait()
        return child

    monkeypatch.setattr(coordinator.subprocess, "Popen", start_and_wait)
    with pytest.raises(ValueError, match="invalid retention handoff") if serial else nullcontext():
        assert coordinate(worker, tmp_path, poll_seconds=POLL, serial=serial) == 1
    first = "europe-west4" if serial else coordinator.PRIMARY
    assert (tmp_path / "events").read_text().split() == [first, "started"]


def test_a_cancellation_as_a_worker_starts_still_ends_it(worker: Path, tmp_path: Path, monkeypatch) -> None:
    # Between the start and the list of workers nobody would have ended it.
    monkeypatch.setenv("HANG", "1")
    children = record_children(monkeypatch)
    start = coordinator.subprocess.Popen

    def start_and_cancel(*args, **kwargs):
        child = start(*args, **kwargs)
        os.kill(os.getpid(), signal.SIGTERM)
        return child

    monkeypatch.setattr(coordinator.subprocess, "Popen", start_and_cancel)

    def interrupted(signum: int, _frame: object) -> None:
        raise coordinator.RolloutInterrupted(f"signal {signum}")

    previous = signal.signal(signal.SIGTERM, interrupted)
    try:
        with pytest.raises(coordinator.RolloutInterrupted):
            coordinate(worker, tmp_path, poll_seconds=POLL, serial=False)
        assert signal.getsignal(signal.SIGTERM) is interrupted
    finally:
        signal.signal(signal.SIGTERM, previous)
    assert len(children) == 1 and children[0].poll() == -signal.SIGTERM


def test_the_primarys_time_is_reported_and_never_fails_a_rollout(tmp_path: Path, monkeypatch, capsys) -> None:
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("TR_DEPLOY_MUTEX_CREATED_AT", "2026-12-25T00:00:00Z")
    coordinator.report_primary_live()
    name, seconds = output.read_text().strip().split("=")
    assert name == "primary_live_seconds" and int(seconds) >= 0
    output.write_text("")
    for value in ("", "yesterday", "2026-12-25T00:00:00"):  # The last names no timezone.
        monkeypatch.setenv("TR_DEPLOY_MUTEX_CREATED_AT", value)
        coordinator.report_primary_live()
    monkeypatch.delenv("GITHUB_OUTPUT")
    coordinator.report_primary_live()
    assert output.read_text() == ""
    assert capsys.readouterr().out.count("::warning::primary-live timing was not recorded") == 4
