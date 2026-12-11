"""A batch job's process ends promptly with main's exit code (job_exit).

Each case runs a child Python. Where the case is a hang, a control first shows
that a plain ``raise SystemExit`` really does hang on it, so the case proves
something. The child prints ``returning`` as main returns; the exit is timed
from that line, so a slow interpreter start cannot pass for a hang.
"""

from __future__ import annotations

import ast
import gzip
import os
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from trusted_router import job_exit

ROOT = Path(__file__).resolve().parents[1]
HUNG = 3.0  # seconds after main returned that count as a hang

LINGERING_THREAD = """
import atexit, sys, threading
from trusted_router.job_exit import run_job

def linger_forever():
    threading.Event().wait()

threading.Thread(target=linger_forever, name="lingering-worker").start()
atexit.register(lambda: print("exit handler ran", file=sys.stderr, flush=True))

def main():
    print("buffered line")  # no flush: a pipe is block buffered
    print("returning", file=sys.stderr, flush=True)
    return 3

if sys.argv[1] == "helper":
    run_job(main, join_seconds=0.5)
raise SystemExit(main())
"""

# What hung the jobs: grpc closes a channel when its call state is collected,
# and the close waits for the subscription's connectivity watch, which the
# daemon poll thread can no longer complete once finalization has begun.
SUBSCRIBED_CHANNEL = """
import gc, sys, time
import grpc
from trusted_router.job_exit import run_job

gc.disable()  # the channel is left for the collection during finalization
channel = grpc.insecure_channel("localhost:1")
channel.subscribe(lambda state: None, try_to_connect=False)
time.sleep(0.5)  # the poll thread's watch is outstanding
garbage = {"channel": channel}
garbage["self"] = garbage
del channel, garbage

def main():
    print("returning", file=sys.stderr, flush=True)
    return 0

if sys.argv[1] == "helper":
    run_job(main)
raise SystemExit(main())
"""

HUNG_EXIT_HANDLER = """
import atexit, sys, threading
from trusted_router.job_exit import run_job

def hang_in_exit_handler():
    threading.Event().wait()

atexit.register(hang_in_exit_handler)

def main():
    print("returning", file=sys.stderr, flush=True)
    return 5

run_job(main, join_seconds=0.5, exit_handler_seconds=0.5)
"""

RAISES = """
import sys
from trusted_router.job_exit import run_job

def main():
    print("returning", file=sys.stderr, flush=True)
    raise RuntimeError("synthetic failure")

run_job(main)
"""


@dataclass
class Exit:
    seconds: float | None  # None: still running HUNG seconds after main returned
    code: int | None
    stdout: str
    stderr: str


def _child_env() -> dict[str, str]:
    path = os.pathsep.join(filter(None, [str(ROOT / "src"), os.environ.get("PYTHONPATH")]))
    return {**os.environ, "PYTHONPATH": path}


def _run(tmp_path: Path, script: str, *args: str) -> Exit:
    stdout_path, stderr_path = tmp_path / "stdout", tmp_path / "stderr"
    with stdout_path.open("wb") as stdout, stderr_path.open("wb") as stderr:
        child = subprocess.Popen(  # noqa: S603 - this interpreter, a fixed script
            [sys.executable, "-c", script, *args],
            stdout=stdout,
            stderr=stderr,
            env=_child_env(),
            cwd=tmp_path,
        )
        try:
            started = _wait_for_returning(child, stderr_path)
            try:
                child.wait(timeout=HUNG)
                seconds: float | None = time.monotonic() - started
            except subprocess.TimeoutExpired:
                seconds = None
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()
    return Exit(
        seconds=seconds,
        code=None if seconds is None else child.returncode,
        stdout=stdout_path.read_text(),
        stderr=stderr_path.read_text(),
    )


def _wait_for_returning(child: subprocess.Popen[Any], stderr_path: Path) -> float:
    deadline = time.monotonic() + 60
    while "returning\n" not in stderr_path.read_text():
        assert child.poll() is None, stderr_path.read_text()
        assert time.monotonic() < deadline, "main never returned"
        time.sleep(0.01)
    return time.monotonic()


def test_a_lingering_non_daemon_thread_no_longer_holds_the_exit(tmp_path: Path) -> None:
    plain = _run(tmp_path, LINGERING_THREAD, "plain")
    assert plain.seconds is None, "control: Python's own exit should wait for the thread"

    bounded = _run(tmp_path, LINGERING_THREAD, "helper")
    assert bounded.seconds is not None and bounded.seconds < HUNG, bounded.stderr
    assert bounded.code == 3
    # The output main buffered and the exit handlers survive the hard exit.
    assert bounded.stdout == "buffered line\n"
    assert "exit handler ran" in bounded.stderr
    # The thread that held the exit is named, with the stack it is stuck in.
    assert "job_exit.threads_still_running seconds=0.5 threads=lingering-worker" in bounded.stderr
    assert "job_exit.stacks reason=threads still running" in bounded.stderr
    assert "Thread lingering-worker (most recent call last):" in bounded.stderr
    assert "in linger_forever" in bounded.stderr


def test_a_subscribed_grpc_channel_collected_at_exit_no_longer_hangs_it(tmp_path: Path) -> None:
    plain = _run(tmp_path, SUBSCRIBED_CHANNEL, "plain")
    assert plain.seconds is None, (
        "control: grpc no longer hangs closing a channel during finalization; "
        "this case proves nothing until it is rewritten (see job_exit's docstring)"
    )

    bounded = _run(tmp_path, SUBSCRIBED_CHANNEL, "helper")
    assert bounded.seconds is not None and bounded.seconds < HUNG, bounded.stderr
    assert bounded.code == 0
    assert "job_exit." not in bounded.stderr  # nothing lingered


def test_a_hung_exit_handler_dumps_every_stack_and_keeps_the_code(tmp_path: Path) -> None:
    hung = _run(tmp_path, HUNG_EXIT_HANDLER)
    assert hung.seconds is not None and hung.seconds < HUNG, hung.stderr
    assert hung.code == 5
    assert "job_exit.stacks reason=exit handlers still running after 0.5s" in hung.stderr
    assert "in hang_in_exit_handler" in hung.stderr


def test_an_exception_from_main_is_printed_and_exits_1(tmp_path: Path) -> None:
    failed = _run(tmp_path, RAISES)
    assert failed.seconds is not None and failed.seconds < HUNG, failed.stderr
    assert failed.code == 1
    assert "Traceback (most recent call last):" in failed.stderr
    assert "RuntimeError: synthetic failure" in failed.stderr


# The first event's answer is held, so Sentry's one sender thread still has
# the second event queued when main returns: only Sentry's exit flush, which
# waits for the queue, can deliver it.
SENTRY_QUEUED_EVENT = """
import os, sys
import sentry_sdk
from trusted_router.job_exit import run_job

sentry_sdk.init(dsn=sys.argv[1], _experiments={"transport_compression_level": 0})

def main():
    sentry_sdk.capture_message("held answer")
    sentry_sdk.capture_message("queued at return")
    print("returning", file=sys.stderr, flush=True)
    return 0

if sys.argv[2] == "helper":
    run_job(main)
main()
os._exit(0)
"""


class _SentryIngest(BaseHTTPRequestHandler):
    received: list[bytes]

    def do_POST(self) -> None:  # noqa: N802 - the http.server hook name
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if self.headers.get("Content-Encoding") == "gzip":
            body = gzip.decompress(body)
        self.received.append(body)
        if b"held answer" in body:
            time.sleep(0.5)
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args: Any) -> None:
        return


class _QuietServer(ThreadingHTTPServer):
    def handle_error(self, request: Any, client_address: Any) -> None:
        return  # the bare control's child is gone before its answer


def _delivered(tmp_path: Path, mode: str) -> tuple[Exit, list[bytes]]:
    received: list[bytes] = []
    handler = type("Ingest", (_SentryIngest,), {"received": received})
    server = _QuietServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        dsn = f"http://public@127.0.0.1:{server.server_port}/1"
        return _run(tmp_path, SENTRY_QUEUED_EVENT, dsn, mode), received
    finally:
        server.shutdown()
        server.server_close()


def test_the_sentry_event_queued_when_main_returns_is_delivered(tmp_path: Path) -> None:
    bare, received = _delivered(tmp_path, "bare")
    assert bare.code == 0
    assert not any(b"queued at return" in body for body in received), (
        "control: a bare os._exit should drop the queued event"
    )

    flushed, received = _delivered(tmp_path, "helper")
    assert flushed.seconds is not None and flushed.seconds < HUNG, flushed.stderr
    assert flushed.code == 0
    assert any(b"queued at return" in body for body in received), flushed.stderr


def _returns(value: Any) -> Any:
    return lambda: value


def _raises(error: BaseException) -> Any:
    def main() -> None:
        raise error

    return main


@pytest.mark.parametrize(
    ("main", "code", "printed", "hooked"),
    [
        (_returns(0), 0, "", []),
        (_returns(None), 0, "", []),
        (_returns(2), 2, "", []),
        (_returns(True), 1, "", []),
        (_returns(256 + 7), 7, "", []),  # the OS keeps the low byte
        (_raises(SystemExit(4)), 4, "", []),
        (_raises(SystemExit(None)), 0, "", []),
        (_raises(SystemExit("refused: a message")), 1, "refused: a message\n", []),
        (_raises(KeyError("synthetic")), 1, "", [KeyError]),
    ],
)
def test_the_code_is_what_sys_exit_would_give(
    main: Any,
    code: int,
    printed: str,
    hooked: list[type[BaseException]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    seen: list[type[BaseException]] = []
    monkeypatch.setattr(sys, "excepthook", lambda kind, value, tb: seen.append(kind))
    assert job_exit._run_main(main) == code
    assert capsys.readouterr().err == printed
    assert seen == hooked


# The module's own __main__ block, with a thread that would hold Python's exit.
WIRED_ENTRY_POINT = """
import runpy, sys, threading
import trusted_router.job_exit as job_exit

job_exit.JOIN_SECONDS = 0.2
threading.Thread(target=threading.Event().wait, name="lingering-worker").start()
module = sys.argv[1]
sys.argv = [module, "--help"]
runpy.run_module(module, run_name="__main__", alter_sys=True)
"""


@pytest.mark.parametrize(
    "module",
    [
        "trusted_router.fastpath_enabler",
        "trusted_router.trust_reconcile_cli",
        "trusted_router.trust_tier_cli",
    ],
)
def test_the_scheduled_jobs_exit_through_run_job(module: str, tmp_path: Path) -> None:
    """``--help`` ends main with SystemExit(0) after writing to a buffered
    stdout. Through run_job the lingering thread is left behind, the text
    still arrives, and the code is 0; a plain exit would wait for the thread."""
    completed = subprocess.run(  # noqa: S603 - this interpreter, a fixed script
        [sys.executable, "-c", WIRED_ENTRY_POINT, module],
        capture_output=True,
        text=True,
        env=_child_env(),
        cwd=tmp_path,
        timeout=120,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.startswith("usage: "), completed.stdout
    assert "job_exit.threads_still_running seconds=0.2 threads=lingering-worker" in completed.stderr


@pytest.mark.parametrize("module", ["scripts.sync_provider_ops_access", "scripts.shard_workspace"])
def test_the_workflow_scripts_exit_through_run_job(module: str, tmp_path: Path) -> None:
    """The deploy's provider dashboard sync printed its result and then never
    ended (2026-12-05, the step's 8-minute timeout): the store's grpc channel
    held Python's own exit. Through run_job a lingering thread is left behind
    and the code is 0."""
    env = _child_env()
    env["PYTHONPATH"] = os.pathsep.join([str(ROOT), env["PYTHONPATH"]])
    completed = subprocess.run(  # noqa: S603 - this interpreter, a fixed script
        [sys.executable, "-c", WIRED_ENTRY_POINT, module],
        capture_output=True,
        text=True,
        env=env,
        cwd=tmp_path,
        timeout=60,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.startswith("usage: "), completed.stdout
    assert "job_exit.threads_still_running seconds=0.2 threads=lingering-worker" in completed.stderr


def test_the_synthetic_key_check_exits_through_run_job_with_its_code(tmp_path: Path) -> None:
    """secrets.sh relies on the validator's status: an empty key on stdin is
    refused with 1, through run_job, past a thread that would hold the exit."""
    env = _child_env()
    env["PYTHONPATH"] = os.pathsep.join([str(ROOT), env["PYTHONPATH"]])
    env["TR_STORAGE_BACKEND"] = "memory"
    completed = subprocess.run(  # noqa: S603 - this interpreter, a fixed script
        [sys.executable, "-c", WIRED_ENTRY_POINT, "scripts.validate_synthetic_monitor_key"],
        capture_output=True,
        text=True,
        env=env,
        cwd=tmp_path,
        stdin=subprocess.DEVNULL,
        timeout=60,
    )
    assert completed.returncode == 1, completed.stderr
    assert "ERROR: " in completed.stderr
    assert "job_exit.threads_still_running seconds=0.2 threads=lingering-worker" in completed.stderr


# Anything that builds a Spanner client, whose grpc channel can hold Python's
# exit: the store's constructors and factories, named or passed as a value,
# and a raw client.
_BUILDS_A_CLIENT = re.compile(r"\b(?:SpannerStore|create_store|build_store)\b|\bspanner\.Client\b")
# How a deploy script names a sibling script: through its own directory.
_DEPLOY_SIBLING = re.compile(
    r'(?:\$\{?(?:SCRIPT_DIR|script_dir|coordinator_dir)\}?|\$\(dirname "\$\{BASH_SOURCE\[0\]\}"\))/'
)


def _callers() -> str:
    """Every workflow and composite action, and every deploy shell script with
    its siblings named from the repository root."""
    texts = [
        path.read_text(encoding="utf-8")
        for path in (*sorted((ROOT / ".github" / "workflows").glob("*.y*ml")),
                     *sorted((ROOT / ".github" / "actions").rglob("*.y*ml")))
    ]
    texts += [
        _DEPLOY_SIBLING.sub("scripts/deploy/", path.read_text(encoding="utf-8"))
        for path in sorted((ROOT / "scripts" / "deploy").glob("*.sh"))
    ]
    return "\n".join(texts)


def _runs(relative: Path, callers: str) -> bool:
    parts = relative.with_suffix("").parts
    module = ".".join(parts[1:] if parts[0] == "src" else parts)
    by_path = rf"(?<![\w-]){re.escape(relative.as_posix())}\b"
    by_module = rf"-m[\s,]*{re.escape(module)}(?![\w.])"  # also a job's "--args=-m,module"
    return bool(re.search(by_path, callers) or re.search(by_module, callers))


def _entry_points_run_by_workflows() -> list[Path]:
    """The scripts and trusted_router modules a workflow runs, directly or
    through a deploy shell script."""
    callers = _callers()
    candidates = [*sorted((ROOT / "scripts").rglob("*.py")), *sorted((ROOT / "src" / "trusted_router").rglob("*.py"))]
    # A module named only in a comment or a paths: filter is a library, not an
    # entry point: only one with a __main__ block can be run.
    return [path for path in candidates if _runs(path.relative_to(ROOT), callers) and _has_main_block(path)]


def _has_main_block(path: Path) -> bool:
    return any(isinstance(node, ast.If) and _is_main_guard(node.test)
               for node in ast.parse(path.read_text(encoding="utf-8")).body)


def _is_main_guard(test: ast.expr) -> bool:
    return (
        isinstance(test, ast.Compare)
        and isinstance(test.left, ast.Name)
        and test.left.id == "__name__"
        and len(test.comparators) == 1
        and isinstance(test.comparators[0], ast.Constant)
        and test.comparators[0].value == "__main__"
    )


def _exits_through_run_job(source: str) -> bool:
    """The module's ``if __name__ == "__main__":`` block calls run_job or
    exit_job, with any arguments. Text elsewhere (a docstring) does not count."""
    for node in ast.parse(source).body:
        if isinstance(node, ast.If) and _is_main_guard(node.test):
            for call in ast.walk(node):
                if isinstance(call, ast.Call):
                    name = getattr(call.func, "id", None) or getattr(call.func, "attr", None)
                    if name in {"run_job", "exit_job"}:
                        return True
    return False


@pytest.mark.parametrize(
    ("source", "bounded"),
    [
        ('if __name__ == "__main__":\n    run_job(main)\n', True),
        ('if __name__ == "__main__":\n    run_job(main, join_seconds=5.0)\n', True),
        ('if __name__ == "__main__":\n    job_exit.run_job(_main)\n', True),
        ('if __name__ == "__main__":\n    exit_job(main())\n', True),
        ('if __name__ == "__main__":\n    sys.exit(main())\n', False),
        ('"""Ends with run_job(main)."""\nif __name__ == "__main__":\n    raise SystemExit(main())\n', False),
        ("run_job(main)\n", False),
    ],
)
def test_the_guard_reads_the_main_block(source: str, bounded: bool) -> None:
    assert _exits_through_run_job(source) is bounded


@pytest.mark.parametrize(
    "sibling",
    [
        '"${SCRIPT_DIR}/x.py"',
        '"$SCRIPT_DIR/x.py"',
        '"${script_dir}/x.py"',  # cloud_bake_gate.sh, deploy_mutex.sh
        '"${coordinator_dir}/x.py"',  # cloud_bake_gate.sh
        '"$(dirname "${BASH_SOURCE[0]}")/x.py"',
    ],
)
def test_the_guard_names_a_deploy_scripts_sibling_from_the_root(sibling: str) -> None:
    assert _DEPLOY_SIBLING.sub("scripts/deploy/", sibling) == '"scripts/deploy/x.py"'


def test_the_guard_reads_the_composite_actions() -> None:
    # No composite action runs a repository entry point today; one that starts
    # to is still read.
    actions = sorted((ROOT / ".github" / "actions").rglob("*.y*ml"))
    assert actions
    callers = _callers()
    assert all(action.read_text(encoding="utf-8") in callers for action in actions)


def test_every_workflow_entry_point_that_builds_a_client_exits_through_run_job() -> None:
    """A workflow step that builds a Spanner client and ends with Python's own
    exit can hang after its work is done, until the step's timeout (or a job's
    360-minute default) fails the run."""
    run = _entry_points_run_by_workflows()
    # Positive controls, one per way a workflow runs an entry point.
    for expected in (
        "scripts/deploy/url_map_capture.py",  # a deploy script's sibling, "${SCRIPT_DIR}/x.py"
        "src/trusted_router/fastpath_enabler.py",  # a Cloud Run job's --args="-m,trusted_router.x"
    ):
        assert ROOT / expected in run, expected
    # Found, and recognised as building a client: one per way of running an
    # entry point and per kind of client.
    for expected in (
        "scripts/sync_provider_ops_access.py",  # python -m scripts.x; SpannerStore(...)
        "scripts/audit_typed_counters.py",  # python scripts/x.py; create_store passed as a value
        "scripts/audit_spanner_schema.py",  # a raw spanner.Client
        "scripts/validate_synthetic_monitor_key.py",  # a deploy script, from the root
        "src/trusted_router/receipt_key_backfill_cli.py",  # python -m trusted_router.x
        "src/trusted_router/trust_backfill_cli.py",  # a Cloud Run job's "-m,trusted_router.x"
    ):
        assert ROOT / expected in run, expected
        assert _BUILDS_A_CLIENT.search((ROOT / expected).read_text(encoding="utf-8")), expected
    # Nothing is an entry point without a __main__ block.
    assert all(_has_main_block(path) for path in run)
    unbounded = [
        str(path.relative_to(ROOT))
        for path in run
        if _BUILDS_A_CLIENT.search(source := path.read_text(encoding="utf-8")) and not _exits_through_run_job(source)
    ]
    assert unbounded == []

