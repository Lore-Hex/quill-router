"""The release journal when gcloud gives no answer (2026-12-18, GCP rollout
50227495860: two hung reads rolled back healthy regions and blocked the lease).

A read that is slow to answer gets a second process beside it, inside the same
time limit. A write is sent once: an unknown outcome is refused. The clock, sleep and gcloud are fake, except in the test that kills real processes.
"""

from __future__ import annotations

import contextlib
import copy
import json
import os
import signal
import subprocess
from pathlib import Path

import pytest

from scripts.deploy import cloud_rollout as rollout

HANG = float("inf")
OPERATION = "a" * 32
LIMIT = rollout.JOURNAL_TIMEOUT_SECONDS


class FakeProcess:
    """A gcloud read that answers after `delay` fake seconds."""

    def __init__(self, fake, delay, code):
        self.fake, self.due, self.code = fake, fake.now + delay, code
        self.killed = False

    def poll(self):
        if self.killed:
            return -9
        return self.code if self.fake.now >= self.due else None

    def kill(self):
        self.killed = True

    def wait(self, timeout=None):
        raise AssertionError("nothing may wait for a gcloud process to die")


class FakeGcloud:
    """The journal object behind a scripted gcloud."""

    def __init__(self, record, generation=7):
        self.record, self.generation = copy.deepcopy(record), generation
        self.now = 0.0
        self.calls: list[str] = []
        self.processes: list[FakeProcess] = []
        # step -> how the next calls of that step behave: a delay in seconds,
        # an (exit, stderr) answer, an exception, or a function (writes)
        self.script: dict[str, list[object]] = {}
        self.on_sleep = lambda: None

    def sleep(self, seconds):
        self.now += seconds
        self.on_sleep()

    def next(self, step, default):
        self.calls.append(step)
        planned = self.script.get(step)
        action = planned.pop(0) if planned else default
        if isinstance(action, Exception):
            raise action
        return action

    def popen(self, args, *, stdout, stderr, stdin):
        step = {"buckets": "retention", "objects": "generation", "cp": "download"}[args[2]]
        action = self.next(step, 1)
        code, text = action if isinstance(action, tuple) else (0, "")
        stderr.write(text if isinstance(text, bytes) else text.encode())
        delay = 1 if isinstance(action, tuple) else action
        if code == 0 and delay != HANG:
            if step == "retention":
                stdout.write(b'{"name": "bucket"}')
            elif step == "generation":
                stdout.write(f"{self.generation}\n".encode())
            else:
                Path(args[4]).write_text(json.dumps(self.record))
        elif step == "download":
            Path(args[4]).write_text('{"half":')
        process = FakeProcess(self, delay, code)
        self.processes.append(process)
        return process

    def apply(self, args):
        self.record = json.loads(Path(args[3]).read_text())
        self.generation += 1

    def run(self, args, *, timeout, **kwargs):
        assert args[2] == "cp" and args[4] == rollout.URI, "only writes may use run()"
        action = self.next("write", None)
        if callable(action):
            return action(args, timeout)
        if action == HANG:
            self.now += timeout
            raise subprocess.TimeoutExpired(args, timeout, output="ya29.secret", stderr="ya29.secret")
        if args[-1] != f"--if-generation-match={self.generation}":
            return subprocess.CompletedProcess(args, 1, "", "HTTPError 412: conditionNotMet")
        self.apply(args)
        return subprocess.CompletedProcess(args, 0, "", "")


def leased(**changes):
    lease = {"cloud": "gcp", "state": "active", "operation_id": OPERATION, "owner": "manual:test",
             "component": "control-plane", "created_at": 1, "expires_at": 10_000}
    return {"schema_version": 2, "holdback": {"cloud": "aws", "release": "b" * 40},
            "leases": {"gcp": {**lease, **changes}}}


@pytest.fixture
def gcloud(monkeypatch):
    fake = FakeGcloud(leased())
    monkeypatch.setattr(rollout.shutil, "which", lambda _: "/bin/gcloud")
    monkeypatch.setattr(rollout.subprocess, "run", fake.run)
    monkeypatch.setattr(rollout.subprocess, "Popen", fake.popen)
    monkeypatch.setattr(rollout.time, "sleep", fake.sleep)
    monkeypatch.setattr(rollout.time, "monotonic", lambda: fake.now)
    yield fake
    assert all(p.poll() is not None for p in fake.processes), "a gcloud process was left running"


def coordinator(now=lambda: 100):
    return rollout.Coordinator(rollout.GCSStore(), lambda _: "b" * 40, now)


@pytest.mark.parametrize("step", ["generation", "download"])
def test_one_hung_read_no_longer_refuses_a_lease_check(gcloud, step, capsys):
    gcloud.script[step] = [HANG]
    assert coordinator().check("gcp", OPERATION)["operation_id"] == OPERATION
    assert "write" not in gcloud.calls
    assert "cloud_rollout.journal_second_read" in capsys.readouterr().err


def test_a_hung_retention_check_gets_a_second_process(gcloud):
    gcloud.script["retention"] = [HANG]
    rollout.GCSStore().verify_retention()
    assert gcloud.calls == ["retention"] * 2


def test_a_read_that_never_answers_refuses_at_the_old_limit(gcloud, capsys):
    gcloud.script["generation"] = [HANG] * 3
    with pytest.raises(rollout.Refused) as caught:
        rollout.GCSStore().read()
    assert gcloud.calls == ["generation"] * 2
    assert LIMIT <= gcloud.now < LIMIT + 1
    assert "reservation may remain (read generation: gcloud gave no answer in 45 s, 2 tries)" in str(caught.value)
    assert "secret" not in str(caught.value) + capsys.readouterr().err


@pytest.mark.parametrize("delay", [22, 44, LIMIT - 0.02])
def test_a_slow_answer_costs_no_more_than_before(gcloud, delay):
    """The first process keeps running beside the second, and still wins."""
    gcloud.script["generation"] = [delay, HANG]
    gcloud.script["download"] = [delay, HANG]
    assert rollout.GCSStore().read()[1] == 7
    assert gcloud.now < 2 * delay + 1


def test_a_first_read_survives_a_second_that_cannot_start(gcloud):
    gcloud.script["generation"] = [20, BlockingIOError("fork")]
    assert rollout.GCSStore().read()[1] == 7


def test_an_answer_that_is_ready_is_taken_before_a_second_read_starts(gcloud):
    gcloud.script["generation"] = [rollout.JOURNAL_SECOND_READ_AFTER_SECONDS]
    assert rollout.GCSStore().read()[1] == 7
    assert gcloud.calls == ["generation", "download"]


def test_an_answer_after_the_limit_is_not_taken(gcloud):
    gcloud.script["generation"] = [LIMIT + 0.5, HANG]
    with pytest.raises(rollout.Refused, match="no answer in 45 s"):
        rollout.GCSStore().read()


def test_an_answer_that_is_not_text_is_never_read_as_a_missing_journal(gcloud):
    gcloud.script["generation"] = [(1, b"not found\xff")]
    with pytest.raises(rollout.Refused, match="not text"):
        rollout.GCSStore().read()


def test_nothing_is_printed_until_the_read_is_answered(gcloud, tmp_path, capsys):
    """A blocked log pipe must not stop the polling."""
    printed = []
    gcloud.on_sleep = lambda: printed.append(capsys.readouterr().err)
    gcloud.script["generation"] = [20, HANG]
    store = rollout.GCSStore()
    store.read_command("read generation", lambda _: ["objects"], tmp_path)
    assert "".join(printed) == ""
    assert "journal_second_read: read generation: answered after 20 s" in capsys.readouterr().err


def test_the_same_reads_make_the_same_gcloud_calls(gcloud, monkeypatch):
    """Rollout tests compare whole runs, so a try's folder has no random name."""
    seen = []
    original = gcloud.popen
    monkeypatch.setattr(rollout.subprocess, "Popen",
                        lambda args, **kwargs: seen.append(args) or original(args, **kwargs))
    gcloud.script["download"] = [HANG]
    rollout.GCSStore().read()
    assert [Path(args[4]).parent.name for args in seen if args[2] == "cp"] == ["read-journal-1", "read-journal-2"]


def test_gcloud_that_cannot_start_is_named_without_its_text(gcloud):
    gcloud.script["generation"] = [PermissionError("/home/runner/private")]
    with pytest.raises(rollout.Refused, match="gcloud did not run: PermissionError") as caught:
        rollout.GCSStore().read()
    assert "private" not in str(caught.value)


def test_an_error_answer_to_a_read_is_not_retried(gcloud):
    gcloud.script["generation"] = [(1, "403 ya29.secret")]
    with pytest.raises(rollout.Refused, match=r"unreadable.*gcloud exit 1") as caught:
        rollout.GCSStore().read()
    assert gcloud.calls == ["generation"] and "secret" not in str(caught.value)


def test_a_lease_that_expires_during_the_second_read_is_refused(gcloud):
    gcloud.record = leased(expires_at=103)
    gcloud.generation = 7
    with pytest.raises(rollout.Refused, match="expired"):
        coordinator(lambda: 100 + gcloud.now).check("gcp", OPERATION)


@pytest.mark.parametrize("action,cause", [
    (HANG, "write journal: gcloud gave no answer in 45 s"),
    (PermissionError("ya29.secret"), "write journal: gcloud did not run: PermissionError"),
    (lambda args, _: subprocess.CompletedProcess(args, 1, "", "503 ya29.secret"), "write journal: gcloud exit 1"),
])
def test_a_write_of_unknown_outcome_is_refused_and_never_sent_again(gcloud, action, cause):
    gcloud.script["write"] = [action]
    before = copy.deepcopy(gcloud.record)
    with pytest.raises(rollout.Refused) as caught:
        coordinator().release("gcp", OPERATION, success=True)
    assert cause in str(caught.value) and "secret" not in str(caught.value)
    assert gcloud.calls.count("write") == 1
    assert (gcloud.record, gcloud.generation) == (before, 7)


def test_a_losing_process_is_killed(monkeypatch, tmp_path):
    """Real processes: one hangs, the other answers."""
    fake = tmp_path / "gcloud"
    fake.write_text(
        "#!/bin/sh\n"
        f'if mkdir "{tmp_path}/first" 2>/dev/null; then\n'
        f'  echo $$ > "{tmp_path}/pid.tmp"; mv "{tmp_path}/pid.tmp" "{tmp_path}/pid"\n'
        "  exec sleep 600\n"
        "fi\n"
        f'while [ ! -e "{tmp_path}/pid" ]; do sleep 0.01; done\n'
        "echo 41\n")
    fake.chmod(0o755)
    monkeypatch.setattr(rollout.shutil, "which", lambda _: str(fake))
    monkeypatch.setattr(rollout, "JOURNAL_SECOND_READ_AFTER_SECONDS", 0)
    result, _ = rollout.GCSStore().read_command("read generation", lambda _: ["x"], tmp_path)
    assert (result.returncode, result.stdout) == (0, "41\n")
    # Returns when the process is dead; Python may have reaped it already.
    with contextlib.suppress(ChildProcessError):
        _, status = os.waitpid(int((tmp_path / "pid").read_text()), 0)
        assert os.WTERMSIG(status) == signal.SIGKILL
