"""The regions' traffic ramps, each with a fully supervised retention window.

Each worker owns its region from the first traffic shift to the end: the ramp,
the 15-minute drain, rollback, final canary and billing gate.

us-central1 comes first and alone. Its operation-bound handoff, after three
healthy minutes at 100% and the billing gate, admits the other three, which
ramp together while its drain goes on. Until it has passed, no region gives
its old revision up; if it fails, or has not passed in time, every region goes
back to its old revision. Each other worker's handoff is checked as it appears
too.

With the repository variable TR_DEPLOY_SECONDARIES_SERIAL=1, us-central1
finishes first, drain included, and a handoff then admits only the next ramp
(the #695 serial containment).

Either way, failure stops admissions and asks in-flight ramps to roll back
before another shift; existing drains finish under their watchdogs. The caller
retains the cloud reservation until all workers and finalization finish.
"""

from __future__ import annotations

import os
import signal
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path

# Without NEW_US_CENTRAL1 the caller has ramped us-central1 itself, as the
# workflow did until 2026-12: a release can be newer than the workflow file
# that rolls it out (release_train.py).
PRIMARY = "us-central1"
PRIMARY_KEY = "NEW_US_CENTRAL1"
PRIMARY_NEEDS = ("PREV_US_CENTRAL1", "TR_PRIMARY_STARTED_AT")
REGIONS = {
    "europe-west4": "NEW_EU",
    "us-east4": "NEW_US_EAST4",
    "southamerica-east1": "NEW_SOUTHAMERICA_EAST1",
}
WORKER_TIMEOUT = 35 * 60
# Long enough for a sibling mid-ramp to end the step it is at, which can be a
# traffic change of two minutes, and to go back before it is killed.
ABORT_GRACE = 300
STOP_GRACE = 30
CANCELLATION = {signal.SIGTERM, signal.SIGINT}


class RolloutInterrupted(BaseException):
    """A cancellation signal (SIGINT/SIGTERM) raised from the signal handler.

    Deliberately not InterruptedError: that is an OSError, and
    ``Popen.poll()`` swallows any OSError raised inside its ``waitpid`` call.
    A signal landing there was silently dropped, so a cancelled rollout kept
    waiting out its grace and never killed the workers. Like
    KeyboardInterrupt, it also escapes ``except Exception`` handlers.
    """


@contextmanager
def cancellation_held() -> Iterator[None]:
    """Holds a cancellation back until the block is over.

    Between a worker's start and its entry in the list of workers, one would
    leave a traffic-changing child that nothing ends. The child is not held:
    a program starts without its parent's handlers."""
    came: list[int] = []
    before = {number: signal.signal(number, lambda number, _: came.append(number)) for number in CANCELLATION}
    try:
        yield
    finally:
        for number, handler in before.items():
            signal.signal(number, handler)
        if came:
            signal.raise_signal(came[0])


def serial_from_env() -> bool:
    return os.environ.get("TR_DEPLOY_SECONDARIES_SERIAL", "").strip() == "1"


def coordinate(script: Path, directory: Path, *, poll_seconds: float = 1,
               timeout: float = WORKER_TIMEOUT, serial: bool = True,
               abort_grace: float = ABORT_GRACE,
               on_primary_live: Callable[[], None] | None = None) -> int:
    operation = os.environ.get("TR_DEPLOY_MUTEX_OPERATION")
    if not operation or not os.environ.get("TR_DEPLOY_MUTEX_GENERATION"):
        raise ValueError("secondary coordination requires the outer deployment fence")
    # Validate all inputs before allowing the first mutation.
    revisions = {region: os.environ[key] for region, key in REGIONS.items()}
    if PRIMARY_KEY in os.environ:
        revisions = {PRIMARY: os.environ[PRIMARY_KEY], **revisions}
    needed = [key for new in REGIONS.values() for key in (new, new.replace("NEW_", "PREV_"))]
    if PRIMARY in revisions:
        needed += [PRIMARY_KEY, *PRIMARY_NEEDS]
    if missing := [key for key in needed if not os.environ.get(key)]:
        raise ValueError(f"the deploy job gave no {', '.join(missing)}")
    abort = directory / "abort"
    primary_result = directory / "primary-result"
    # Both words are written before any traffic moves (_primary_result.sh): a
    # full disk must not keep one from the regions later.
    passed_word, failed_word = (directory / f"primary-result.{word}" for word in ("passed", "failed"))
    passed_word.write_text("passed\n")
    failed_word.write_text("failed\n")
    workers: list[tuple[str, subprocess.Popen, float]] = []
    handed_off: set[str] = set()
    failed = False
    interrupted = False

    def call_off() -> None:
        with suppress(FileExistsError):
            abort.hardlink_to(failed_word)

    def publish_primary(*, given_up: bool = False) -> None:
        """Tell every region, once, how us-central1 ended, if its own worker has
        not. It goes back like the others if it was given up before it passed."""
        if primary_result.exists():
            return
        for region, worker, _ in workers:
            result = worker.poll()
            if region == PRIMARY and (result is not None or given_up):
                with suppress(FileExistsError):
                    primary_result.hardlink_to(passed_word if result == 0 else failed_word)

    def check_workers() -> None:
        nonlocal failed
        publish_primary()
        for region, worker, started in workers:
            result = worker.poll()
            if result not in (None, 0):
                failed = True
                call_off()
            if result is None and time.monotonic() - started > timeout:
                raise TimeoutError(f"{region}: worker exceeded {timeout}s; retaining reservation")

    def handed_off_now(region: str) -> bool:
        nonlocal failed
        ready = directory / f"{region}.ready"
        if region in handed_off or not ready.exists():
            return region in handed_off
        if ready.read_text().splitlines() != [region, revisions[region], operation]:
            if serial:
                raise ValueError(f"{region}: invalid retention handoff")
            # Together, siblings may be mid-ramp: fail like a worker, so each
            # rolls back at its next shift and drains finish under watch.
            print(f"::error::{region}: invalid retention handoff", flush=True)
            failed = True
            call_off()
            handed_off.add(region)
            return True
        handed_off.add(region)
        print(f"{region}: canary passed; retention remains supervised", flush=True)
        return True

    try:
        for region in revisions:
            check_workers()
            if failed:
                break
            env = dict(os.environ, TR_SECONDARY_ABORT_FILE=str(abort))
            if region != PRIMARY or not serial:
                # Serially, us-central1 offers no handoff: it ends first.
                env["TR_SECONDARY_READY_FILE"] = str(directory / f"{region}.ready")
            if PRIMARY in revisions:
                env["TR_PRIMARY_RESULT_FILE"] = str(primary_result)
            with cancellation_held():
                worker = subprocess.Popen(  # noqa: S603 - fixed local deployment script
                    ["bash", str(script), "--region", region],  # noqa: S607
                    env=env, start_new_session=True,
                )
                workers.append((region, worker, time.monotonic()))
            while serial or region == PRIMARY:
                check_workers()
                # Held/already-current workers can finish without handoff. One
                # that made a handoff did so before it ended: look in that order.
                ended = worker.poll() == 0
                if handed_off_now(region) or failed or ended:
                    break
                time.sleep(poll_seconds)
            if region == PRIMARY and not failed and on_primary_live is not None:
                on_primary_live()
        while any(worker.poll() is None for _, worker, _ in workers):
            check_workers()
            for region, _, _ in workers:
                handed_off_now(region)
            time.sleep(poll_seconds)
        check_workers()
        for region, _, _ in workers:
            handed_off_now(region)
        return 1 if failed else 0
    except RolloutInterrupted:
        interrupted = True
        raise
    finally:
        # On cancellation/timeout retain drain tags and the cloud reservation.
        # Kill the process groups, including their watchdog and CLI children,
        # rather than orphaning a traffic-changing child after this job exits.
        try:
            with suppress(OSError):  # Whatever becomes of these, the grace counts.
                call_off()
            if not interrupted:
                # A timeout is no cancellation: a worker may be part way, or
                # going back, and a killed ramp is left split. Let each go back
                # first (staged_traffic.sh called_back). So does the script under
                # a worker that has died.
                # A us-central1 that has not passed by now has failed them all.
                with suppress(OSError):
                    publish_primary(given_up=True)
                deadline = time.monotonic() + abort_grace
                while not all(over(worker) for _, worker, _ in workers) and time.monotonic() < deadline:
                    time.sleep(poll_seconds)
        finally:
            # A cancellation or an error anywhere in this cleanup ends the
            # grace early but never skips the kill.
            stop_all([worker for _, worker, _ in workers])


def over(worker: subprocess.Popen) -> bool:
    """Whether a worker has ended and, unless it passed, all it started too."""
    if worker.poll() is None:
        return False
    if worker.returncode != 0:
        try:
            os.killpg(worker.pid, 0)
            return False
        except (ProcessLookupError, PermissionError):
            pass  # All gone; macOS says the second of a group of ended ones.
    return True


def stop_all(workers: list[subprocess.Popen]) -> None:
    """Whatever comes: GitHub sends SIGTERM some seconds after its SIGINT."""
    cancelled = None
    while True:
        try:
            with cancellation_held():
                stop(workers)
            break
        except RolloutInterrupted as again:
            cancelled = again
    if cancelled is not None:
        raise cancelled


def stop(workers: list[subprocess.Popen]) -> None:
    """End each worker and all it started. The worker itself ends at once; the
    traffic script under it first says which tags it leaves."""
    active = [worker for worker in workers if not over(worker)]
    for worker in active:
        try:
            os.killpg(worker.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    deadline = time.monotonic() + STOP_GRACE
    for worker in active:
        try:
            worker.wait(timeout=max(0, deadline - time.monotonic()))
            while time.monotonic() < deadline:
                os.killpg(worker.pid, 0)
                time.sleep(.05)
        except subprocess.TimeoutExpired:
            pass
        except (ProcessLookupError, PermissionError):
            continue  # All gone; macOS says the second of a group of ended ones.
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(worker.pid, signal.SIGKILL)
        worker.wait()


def report_primary_live() -> None:
    """The time from the reservation to the new revision serving us-central1,
    for the timing report. It must never fail a rollout."""
    try:
        reserved = datetime.fromisoformat(os.environ["TR_DEPLOY_MUTEX_CREATED_AT"])
        seconds = max(0, int((datetime.now(UTC) - reserved).total_seconds()))
        print(f"primary live after {seconds}s from mutex acquisition", flush=True)
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            output.write(f"primary_live_seconds={seconds}\n")
    except (KeyError, OSError, TypeError, ValueError) as exc:
        print(f"::warning::primary-live timing was not recorded: {exc!r}", flush=True)


def interrupted(signum: int, _frame: object) -> None:
    """The first cancellation ends the rollout. The next, which GitHub sends some
    seconds later, must not end the cleanup."""
    for number in CANCELLATION:
        signal.signal(number, signal.SIG_IGN)
    raise RolloutInterrupted(f"rollout interrupted by signal {signum}")


def main() -> int:
    for number in CANCELLATION:
        signal.signal(number, interrupted)
    serial = serial_from_env()
    print(f"secondary ramps: {'serial' if serial else 'together'} "
          f"(TR_DEPLOY_SECONDARIES_SERIAL={os.environ.get('TR_DEPLOY_SECONDARIES_SERIAL', '')!r})", flush=True)
    with tempfile.TemporaryDirectory(prefix="tr-secondary-", dir=os.environ.get("RUNNER_TEMP")) as tmp:
        return coordinate(Path(__file__).with_name("ramp_secondaries.sh"), Path(tmp),
                          serial=serial, on_primary_live=report_primary_live)


if __name__ == "__main__":
    raise SystemExit(main())
