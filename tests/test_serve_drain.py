from __future__ import annotations

import asyncio
import errno
import http.client
import json
import logging
import math
import os
import re
import runpy
import select
import selectors
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Coroutine, Iterable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from types import SimpleNamespace
from typing import IO, Any

import pytest

from trusted_router import serve, stall_dump

ROOT = Path(__file__).parents[1]
# No passing test comes near it, with its application's import thirty times
# slower than on an idle machine (six seconds there). A wait inside a child
# that has started has 120 s, so that the child reports first.
GUARD = 300.0
# For a thread of this process. A test that fails at one waits for a few more
# as it cleans up, all within pytest's 600 s, which would end the whole run.
THREAD_GUARD = 100.0
STALL_BUDGET = 1.0


@pytest.fixture(autouse=True)
def the_sampler_claim_ends_with_its_test(monkeypatch: pytest.MonkeyPatch) -> None:
    """The process's one sampler claim is given back, so that a test that fails
    with it held fails alone."""
    monkeypatch.setattr(stall_dump, "_owner", stall_dump._owner)


def _child_env(**extra: str) -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT / "src")
    env.update(extra)
    return env


class _LineReader:
    """Line reader over a pipe descriptor bounded by the hang guard."""

    def __init__(self, stream: IO[bytes] | int) -> None:
        self._fd = stream if isinstance(stream, int) else stream.fileno()
        self._buf = bytearray()
        self.lines: list[str] = []
        self._cursor = 0

    def text(self) -> str:
        return "".join(self.lines) + self._buf.decode("utf-8", errors="replace")

    def _readable(self, wait_seconds: float) -> bool:
        with selectors.DefaultSelector() as waits:  # select() takes no number over 1023.
            waits.register(self._fd, selectors.EVENT_READ)
            return bool(waits.select(wait_seconds))

    def _fill(self, wait_seconds: float) -> bool:
        if not self._readable(wait_seconds):
            return False
        chunk = os.read(self._fd, 4096)
        if not chunk:
            if self._buf:
                self.lines.append(self._buf.decode("utf-8", errors="replace"))
                self._buf.clear()
            return True
        self._buf.extend(chunk)
        while (nl := self._buf.find(b"\n")) != -1:
            self.lines.append(self._buf[: nl + 1].decode("utf-8", errors="replace"))
            del self._buf[: nl + 1]
        return False

    def drain(self) -> None:
        while self._readable(0.0):
            if self._fill(0.0):
                return

    def _next(self, needle: str) -> str | None:
        while self._cursor < len(self.lines):
            line = self.lines[self._cursor]
            self._cursor += 1
            if needle in line:
                return line
        return None

    def read_next(self, needle: str, process: subprocess.Popen[bytes] | None = None) -> str:
        deadline = time.monotonic() + GUARD
        ended = False
        while (line := self._next(needle)) is None:
            code = process.poll() if process is not None else None
            assert not ended, f"EOF waiting for {needle!r} (rc={code}):\n{self.text()}"
            remaining = deadline - time.monotonic()
            assert remaining > 0, f"timed out waiting for {needle!r}:\n{self.text()}"
            ended = self._fill(remaining)
        return line

    def read_any(self, needle: str, process: subprocess.Popen[bytes] | None = None) -> str:
        """The first such line, read already or still to come."""
        cursor, self._cursor = self._cursor, 0
        try:
            return self.read_next(needle, process)
        finally:
            self._cursor = cursor

    def read_all(self) -> str:
        deadline = time.monotonic() + GUARD
        while True:
            remaining = deadline - time.monotonic()
            assert remaining > 0, f"timed out waiting for EOF:\n{self.text()}"
            if self._fill(remaining):
                return self.text()


def _server(monkeypatch: pytest.MonkeyPatch, drain: float = 3.0) -> serve.DrainingServer:
    server = serve.DrainingServer(serve.build_config({"PORT": "8080"}), drain_seconds=drain)
    # Keep uvicorn's once-per-second header refresh and callbacks out of the way.
    monkeypatch.setattr(server.config, "callback_notify", None, raising=False)
    return server


def test_first_sigterm_keeps_the_listener_open_until_the_drain_elapses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [1000.0]
    monkeypatch.setattr(serve, "monotonic", lambda: clock[0])
    server = _server(monkeypatch, drain=3.0)

    server.handle_exit(signal.SIGTERM, None)

    # Still accepting: uvicorn only closes the socket once should_exit flips.
    assert server.should_exit is False
    assert server.drain_deadline == 1003.0
    assert asyncio.run(server.on_tick(1)) is False
    clock[0] = 1002.9
    assert asyncio.run(server.on_tick(2)) is False
    assert server.should_exit is False
    clock[0] = 1003.0
    assert asyncio.run(server.on_tick(3)) is True
    assert server.should_exit is True


def test_second_sigterm_during_the_drain_starts_graceful_shutdown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(serve, "monotonic", lambda: 50.0)
    server = _server(monkeypatch)
    server.handle_exit(signal.SIGTERM, None)
    assert server.should_exit is False

    server.handle_exit(signal.SIGTERM, None)

    assert server.should_exit is True
    assert asyncio.run(server.on_tick(1)) is True


def test_sigint_starts_graceful_shutdown_without_draining(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _server(monkeypatch)
    server.handle_exit(signal.SIGINT, None)
    assert server.should_exit is True
    assert server.drain_deadline is None


def test_zero_drain_behaves_like_stock_uvicorn(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _server(monkeypatch, drain=0.0)
    server.handle_exit(signal.SIGTERM, None)
    assert server.should_exit is True
    assert server.drain_deadline is None


def test_drain_is_capped_below_cloud_run_sigkill(monkeypatch: pytest.MonkeyPatch) -> None:
    assert serve.drain_seconds_from_env({}) == 3.0
    assert serve.drain_seconds_from_env({serve.DRAIN_SECONDS_ENV: "1.5"}) == 1.5
    assert serve.drain_seconds_from_env({serve.DRAIN_SECONDS_ENV: "5"}) == 3.0
    assert serve.drain_seconds_from_env({serve.DRAIN_SECONDS_ENV: "30"}) == 3.0
    assert serve.drain_seconds_from_env({serve.DRAIN_SECONDS_ENV: "-1"}) == 0.0
    assert serve.drain_seconds_from_env({serve.DRAIN_SECONDS_ENV: "soon"}) == 3.0
    assert serve.drain_seconds_from_env({serve.DRAIN_SECONDS_ENV: " "}) == 3.0
    server = _server(monkeypatch, drain=30.0)
    assert server.drain_seconds == 3.0


@pytest.mark.parametrize("value", ["NaN", "inf", "-inf"])
def test_nonfinite_drain_uses_default_and_warns(
    value: str, caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="trusted_router.serve"):
        assert serve.drain_seconds_from_env({serve.DRAIN_SECONDS_ENV: value}) == 3.0
    assert f"serve.invalid_drain_seconds value={value!r} using default" in caplog.text


def test_drain_logs_start_and_completion(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    clock = [10.0]
    monkeypatch.setattr(serve, "monotonic", lambda: clock[0])
    server = _server(monkeypatch, drain=1.0)
    with caplog.at_level(logging.INFO, logger="trusted_router.serve"):
        server.handle_exit(signal.SIGTERM, None)
        clock[0] = 11.0
        asyncio.run(server.on_tick(1))
    messages = [r.getMessage() for r in caplog.records]
    assert any("serve.sigterm_drain_started drain_seconds=1.0" in m for m in messages)
    assert any("serve.sigterm_drain_complete" in m for m in messages)


def test_config_binds_the_container_port_and_the_app() -> None:
    config = serve.build_config({"PORT": "9090"})
    assert config.app == "trusted_router.main:app"
    assert config.host == "0.0.0.0"  # noqa: S104 - container listener
    assert config.port == 9090
    assert serve.build_config({}).port == 8080
    assert serve.build_config({"PORT": "eight"}).port == 8080
    assert config.timeout_keep_alive == 5
    assert config.proxy_headers is True
    assert config.forwarded_allow_ips == "127.0.0.1"
    assert config.workers == 1


def test_config_honours_keep_alive_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UVICORN_TIMEOUT_KEEP_ALIVE", "17")
    assert serve.build_config().timeout_keep_alive == 17


@pytest.mark.parametrize("value", ["false", "0", "off", "no"])
def test_config_honours_proxy_headers_env(value: str) -> None:
    assert serve.build_config({"UVICORN_PROXY_HEADERS": value}).proxy_headers is False


def test_config_rejects_invalid_proxy_headers_env() -> None:
    with pytest.raises(ValueError, match="UVICORN_PROXY_HEADERS.*expected a boolean"):
        serve.build_config({"UVICORN_PROXY_HEADERS": "maybe"})


def test_config_honours_forwarded_allow_ips_env() -> None:
    assert serve.build_config({"FORWARDED_ALLOW_IPS": "10.0.0.1"}).forwarded_allow_ips == "10.0.0.1"
    config = serve.build_config({
        "FORWARDED_ALLOW_IPS": "10.0.0.1",
        "UVICORN_FORWARDED_ALLOW_IPS": "10.0.0.2,10.0.0.3",
    })
    assert config.forwarded_allow_ips == "10.0.0.2,10.0.0.3"


@pytest.mark.parametrize("name", ["WEB_CONCURRENCY", "UVICORN_WORKERS"])
def test_main_rejects_multiple_workers_before_running(
    name: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(name, "2")
    monkeypatch.setattr(serve.DrainingServer, "run", lambda self: pytest.fail("server ran"))
    with pytest.raises(ValueError, match=rf"{name}.*one worker.*no supervisor"):
        serve.main()


def test_config_accepts_one_worker() -> None:
    # Positive compatibility control; the rejection tests prove worker parsing.
    assert serve.build_config({"WEB_CONCURRENCY": "1", "UVICORN_WORKERS": "1"}).workers == 1


def test_image_runs_the_draining_server() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert 'CMD ["/app/.venv/bin/python", "-m", "trusted_router.serve"]' in dockerfile
    assert "uvicorn trusted_router.main:app" not in dockerfile.replace("\n", " ")
    assert (ROOT / "src/trusted_router/serve.py").is_file()


def test_drain_lines_reach_the_package_logger_when_run_as_main(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # The image runs `python -m trusted_router.serve`, so the module executes
    # as "__main__". Its records must still carry the package logger name or
    # the console handler installed on "trusted_router" never sees them.
    import runpy

    import uvicorn

    # This in-process entry supplies no launch input. Restore all bridge state
    # afterward so it cannot claim the runner's fd 3 or retain an earlier owner.
    monkeypatch.setattr(serve.launch_descriptor_state, "LAUNCH_FD_PRESENT", False)
    monkeypatch.setattr(serve.launch_descriptor_state, "INHERITED_FD", None)
    monkeypatch.setattr(serve.launch_descriptor_state, "_claimed", False)

    clock = [500.0]
    monkeypatch.setattr("time.monotonic", lambda: clock[0])

    def fake_run(self: uvicorn.Server, sockets: object = None) -> None:
        self.handle_exit(signal.SIGTERM, None)
        clock[0] += 60.0
        asyncio.run(self.on_tick(1))

    monkeypatch.setattr(uvicorn.Server, "run", fake_run)
    monkeypatch.setenv("PORT", "18099")
    with caplog.at_level(logging.INFO), pytest.raises(SystemExit) as exit_info:
        runpy.run_module("trusted_router.serve", run_name="__main__", alter_sys=True)
    assert exit_info.value.code == 0
    names = {r.name for r in caplog.records if "serve.sigterm_drain" in r.getMessage()}
    assert names == {"trusted_router.serve"}, names
    messages = [r.getMessage() for r in caplog.records if r.name == "trusted_router.serve"]
    assert any("serve.sigterm_drain_started" in m for m in messages)
    assert any("serve.sigterm_drain_complete" in m for m in messages)


@pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX SIGTERM")
@pytest.mark.parametrize("shutdown_signal", [signal.SIGTERM, signal.SIGINT], ids=["sigterm", "sigint"])
def test_real_shutdown_completes_slow_settlement(
    tmp_path: Path, shutdown_signal: signal.Signals,
) -> None:
    # Equivalent to settle_gateway's await run_in_threadpool(sync_body), without
    # authentication or database writes. Exercise real Uvicorn cancellation,
    # HTTP response handling, and OS signals in an isolated process.
    script = """
import asyncio
import functools
import logging
import socket
import sys
import threading

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from trusted_router import serve

logging.basicConfig(level=logging.INFO)
now = [100.0]
serve.monotonic = lambda: now[0]
release = threading.Event()

def control():
    try:
        for line in sys.stdin.buffer:
            cmd = line.strip()
            if cmd == b"release":
                release.set()
            elif cmd.startswith(b"clock "):
                now[0] = float(cmd.split()[1])
            elif cmd == b"hours":
                server.loop.call_soon_threadsafe(pass_hours)
    finally:
        release.set()

def pass_hours():
    # Every limit set until now runs out, in its order, before this is told.
    loop, time = server.loop, server.loop.time
    loop.call_later(7200, functools.partial(print, "hours_passed", flush=True))
    loop.time = lambda: time() + 10800

threading.Thread(target=control, daemon=True).start()

def settle_sync():
    print("settlement_started", flush=True)
    release.wait()
    print("settlement_completed", flush=True)
    return "settled"

async def settle(request):
    print("settlement_request_started", flush=True)
    if server.drain_deadline is not None:
        assert not server.should_exit
    return PlainTextResponse(await run_in_threadpool(settle_sync))

class Server(serve.DrainingServer):
    async def startup(self, sockets=None):
        self.loop = asyncio.get_running_loop()
        await super().startup(sockets=sockets)
        print("listening", flush=True)

    async def _wait_tasks_to_complete(self):
        print(f"timeout_graceful_shutdown={self.config.timeout_graceful_shutdown!r}", flush=True)
        await super()._wait_tasks_to_complete()

config = serve.build_config({})
config.loop = "asyncio"  # Its clock can be moved; uvloop's cannot.
config.app = Starlette(routes=[Route("/settle", settle, methods=["POST"])])
server = Server(config, drain_seconds=serve.drain_seconds_from_env({}))
server.run(sockets=[socket.socket(fileno=int(sys.argv[1]))])
"""
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        process = subprocess.Popen(  # noqa: S603 - fixed local test program
            [sys.executable, "-c", script, str(listener.fileno())],
            cwd=tmp_path, env=_child_env(), pass_fds=(listener.fileno(),),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        assert process.stdin is not None and process.stdout is not None
        reader = _LineReader(process.stdout)
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=GUARD)
        try:
            reader.read_next("listening", process)
            if shutdown_signal == signal.SIGTERM:
                process.send_signal(shutdown_signal)
                reader.read_next("serve.sigterm_drain_started", process)
            connection.request("POST", "/settle", headers={"Connection": "close"})
            reader.read_next("settlement_request_started", process)
            reader.read_next("settlement_started", process)
            if shutdown_signal == signal.SIGTERM:
                process.stdin.write(b"clock 200\n")
                process.stdin.flush()
                reader.read_next("serve.sigterm_drain_complete", process)
            else:
                process.send_signal(shutdown_signal)
            reader.read_next("Shutting down", process)
            # Keep uvicorn's graceful shutdown timeout unset so shutdown waits
            # for an in-flight settlement longer than a short cap (such as 5 s)
            # instead of cancelling it; the runtime's SIGKILL bounds the wait.
            timeout_line = reader.read_next("timeout_graceful_shutdown=", process)
            assert timeout_line.strip() == "timeout_graceful_shutdown=None", timeout_line
            reader.read_next("Waiting for connections to close", process)
            # Nor does a limit set anywhere else cancel it.
            process.stdin.write(b"hours\n")
            process.stdin.flush()
            reader.read_next("hours_passed", process)

            process.stdin.write(b"release\n")
            process.stdin.flush()
            process.stdin.close()

            response = connection.getresponse()
            body = response.read()
            logs = reader.read_all()
            process.wait(timeout=GUARD)
            assert response.status == 200, (body, logs)
            assert body == b"settled"
            assert "settlement_completed" in logs
            assert logs.index("Shutting down") < logs.index("settlement_completed")
            if shutdown_signal == signal.SIGTERM:
                assert logs.index("serve.sigterm_drain_started") < logs.index(
                    "settlement_request_started"
                )
            assert process.returncode in {0, -shutdown_signal}, logs
            assert "Application shutdown complete" in logs
        finally:
            connection.close()
            if not process.stdin.closed:
                process.stdin.close()
            if process.poll() is None:
                process.kill()
                process.wait(timeout=GUARD)
            process.stdout.close()


@pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX SIGTERM")
def test_real_sigterm_serves_fresh_connection_during_drain(tmp_path: Path) -> None:
    with socket.socket() as probe:
        try:
            probe.bind(("0.0.0.0", 0))  # noqa: S104 - match the container listener
        except OSError as exc:
            if exc.errno in {errno.EACCES, errno.EPERM}:
                pytest.skip(f"local port binding is not permitted: {exc}")
            raise
        port = probe.getsockname()[1]

    # Isolate from operator settings and .env files, while retaining the
    # production package logging configuration (in particular, no root INFO).
    env = {
        key: value for key, value in os.environ.items()
        if not key.startswith(("TR_", "UVICORN_", "AXIOM_", "SENTRY_"))
        and key not in {"WEB_CONCURRENCY", "FORWARDED_ALLOW_IPS"}
    }
    env.update({
        "PYTHONPATH": str(ROOT / "src"),
        "PORT": str(port),
        "TR_STORAGE_BACKEND": "memory",
        "TR_ENVIRONMENT": "test",
        "TR_SHUTDOWN_DRAIN_SECONDS": "3",
        "TR_SYNTHETIC_SCHEDULER_INTERVAL_SECONDS": "0",
        "TR_ACTIVATION_REMINDER_INTERVAL_SECONDS": "0",
        "TR_REMEDIATOR_IN_PROCESS_ENABLED": "false",
        "TR_SETTLE_OUTBOX_ENABLED": "false",
        "TR_FEDERATION_DEFERRED_SETTLEMENT_ENABLED": "false",
    })
    wrapper = """
import os
import sys
import threading
from trusted_router import serve

now = [100.0]
serve.monotonic = lambda: now[0]
on_tick = serve.DrainingServer.on_tick

async def told(server, counter):
    # The last startup line is out by now, and not still being written: a
    # signal that lands in that write cannot log its own line.
    if counter == 0:
        os.write(2, b"first tick\\n")
    return await on_tick(server, counter)

serve.DrainingServer.on_tick = told

def read_clock():
    for line in sys.stdin.buffer:
        text = line.strip()
        if text:
            now[0] = float(text)

threading.Thread(target=read_clock, daemon=True).start()
serve.launch_descriptor_state.claim()
sys.exit(serve.main())
"""
    process = subprocess.Popen(  # noqa: S603 - fixed local entry point, isolated test environment
        [sys.executable, "-c", wrapper],
        cwd=tmp_path, env=env,
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )
    assert process.stdin is not None and process.stderr is not None
    reader = _LineReader(process.stderr)
    try:
        reader.read_next("Uvicorn running on", process)
        reader.read_next("first tick", process)
        process.send_signal(signal.SIGTERM)
        reader.read_next("serve.sigterm_drain_started", process)

        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=GUARD)
        try:
            connection.request("GET", "/health", headers={"Connection": "close"})
            response = connection.getresponse()
            response.read()
            assert response.status == 200
        finally:
            connection.close()

        reader.drain()
        assert "serve.sigterm_drain_complete" not in reader.text()

        process.stdin.write(b"200\n")
        process.stdin.flush()
        process.stdin.close()

        logs = reader.read_all()
        process.wait(timeout=GUARD)
        assert "serve.sigterm_drain_started drain_seconds=3.0" in logs
        assert "serve.sigterm_drain_complete" in logs
        assert logs.index("serve.sigterm_drain_complete") < logs.index("Shutting down")
        assert "Application shutdown complete" in logs
        assert "Finished server process" in logs
        # Uvicorn re-raises the captured signal after orderly shutdown.
        assert process.returncode in {0, -signal.SIGTERM}, logs
    finally:
        if not process.stdin.closed:
            process.stdin.close()
        if process.poll() is None:
            process.kill()
            process.wait(timeout=GUARD)
        process.stderr.close()



def _stall_server(monkeypatch: pytest.MonkeyPatch, stall: float | None) -> serve.DrainingServer:
    server = serve.DrainingServer(
        serve.build_config({"PORT": "8080"}), drain_seconds=3.0, stall_seconds=stall,
    )
    monkeypatch.setattr(server.config, "callback_notify", None, raising=False)
    return server


def _record_arming(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, object]]:
    calls: list[tuple[str, object]] = []
    monkeypatch.setattr(serve, "LoopStallDiagnostics", lambda *args, **kwargs: None)
    monkeypatch.setattr(serve, "stall_dump_fd", lambda fd: calls.append(("dump_fd", fd)) or 99)
    monkeypatch.setattr(serve.faulthandler, "dump_traceback_later",
                        lambda timeout, exit=False, file=None: calls.append(("dump", (timeout, exit, file))))
    monkeypatch.setattr(serve.faulthandler, "cancel_dump_traceback_later",
                        lambda: calls.append(("cancel", None)))
    return calls


def test_each_second_of_ticks_rearms_the_stall_watchdog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _record_arming(monkeypatch)
    clock = [1000.0]
    monkeypatch.setattr(serve, "monotonic", lambda: clock[0])
    server = _stall_server(monkeypatch, 30.5)

    for counter in range(21):
        asyncio.run(server.on_tick(counter))
        clock[0] += 0.1

    arm = ("dump", (30.5, True, 99))
    assert calls == [("dump_fd", sys.stderr.fileno()), arm, arm, arm]


def test_slow_ticks_rearm_the_stall_watchdog_on_every_tick(monkeypatch: pytest.MonkeyPatch) -> None:
    # Ten ticks 3.1 s apart would outlast a 30 s budget; each one re-arms.
    calls = _record_arming(monkeypatch)
    clock = [1000.0]
    monkeypatch.setattr(serve, "monotonic", lambda: clock[0])
    server = _stall_server(monkeypatch, 30.0)

    for counter in range(10):
        asyncio.run(server.on_tick(counter))
        clock[0] += 3.1

    assert calls.count(("dump", (30.0, True, 99))) == 10


def test_without_a_stall_budget_ticks_arm_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _record_arming(monkeypatch)
    server = _stall_server(monkeypatch, None)

    for counter in range(21):
        asyncio.run(server.on_tick(counter))

    assert calls == []


def test_shutdown_disarms_the_stall_watchdog(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _record_arming(monkeypatch)

    async def stock_shutdown(self: object, sockets: object = None) -> None:
        calls.append(("stock_shutdown", None))

    monkeypatch.setattr(serve.uvicorn.Server, "shutdown", stock_shutdown)
    server = _stall_server(monkeypatch, 30.0)

    asyncio.run(server.shutdown())

    assert calls == [("cancel", None), ("stock_shutdown", None)]


@pytest.mark.parametrize(("raw", "expected"), [
    (None, None), ("", None), (" ", None), ("30", 30.0), ("2", 2.0),
    ("1.9", None), ("0", None), ("-5", None), ("nan", None), ("inf", None), ("thirty", None),
])
def test_stall_budget_comes_from_env(raw: str | None, expected: float | None) -> None:
    env = {} if raw is None else {serve.LOOP_STALL_ENV: raw}
    assert serve.loop_stall_seconds_from_env(env) == expected


def test_trusted_router_rollout_sets_the_stall_budget_with_continuous_cpu() -> None:
    rollout = (ROOT / "scripts/deploy/rollout.sh").read_text()
    assert f'"{serve.LOOP_STALL_ENV}=30"' in rollout
    assert "--no-cpu-throttling" in rollout


_STALL_SCRIPT = """
import os
import socket
import sys
import threading

from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from trusted_router import serve

FILL_STDERR = sys.argv[2] == "fill"
BUDGET = float(sys.argv[3])

def wedged_call():
    # Arms from within, so this frame is on the stack whenever the timer fires.
    try:
        server.on_tick(0).send(None)
    except StopIteration:
        threading.Event().wait()

async def block(request):
    if FILL_STDERR:
        os.set_blocking(2, False)
        try:
            while True:
                os.write(2, b"x" * 4096)
        except BlockingIOError:
            pass
        os.set_blocking(2, True)
    print("blocking", flush=True)
    server.stall_seconds = BUDGET
    server._stall_armed_at = None
    wedged_call()
    return PlainTextResponse("unreachable")

class Server(serve.DrainingServer):
    async def startup(self, sockets=None):
        await super().startup(sockets=sockets)
        print("listening", flush=True)

config = serve.build_config({})
config.app = Starlette(routes=[Route("/block", block)])
server = Server(config, drain_seconds=0, stall_seconds=None)
server.run(sockets=[socket.socket(fileno=int(sys.argv[1]))])
"""


def _run_stalled_server(tmp_path: Path, *, fill_stderr: bool) -> tuple[int, str]:
    err_path = tmp_path / "stderr.log"
    read_end = write_end = None
    if fill_stderr:
        # A pipe nobody reads stands for a backed-up log collector.
        read_end, write_end = os.pipe()
    with socket.socket() as listener, err_path.open("w") as err:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        process = subprocess.Popen(  # noqa: S603 - fixed local test program
            [
                sys.executable, "-c", _STALL_SCRIPT, str(listener.fileno()),
                "fill" if fill_stderr else "drain", str(STALL_BUDGET),
            ],
            cwd=tmp_path, env=_child_env(), pass_fds=(listener.fileno(),),
            stdout=subprocess.PIPE, stderr=write_end if write_end is not None else err,
        )
        if write_end is not None:
            os.close(write_end)
        assert process.stdout is not None
        reader = _LineReader(process.stdout)
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=GUARD)
        try:
            reader.read_next("listening", process)
            connection.request("GET", "/block", headers={"Connection": "close"})
            reader.read_next("blocking", process)
            with pytest.raises((OSError, http.client.HTTPException)) as exc:
                connection.getresponse()
            assert not isinstance(exc.value, TimeoutError), err_path.read_text()
            out = reader.read_all()
            returncode = process.wait(timeout=GUARD)
            assert "blocking" in out
            return returncode, err_path.read_text()
        finally:
            connection.close()
            if process.poll() is None:
                process.kill()
                process.wait(timeout=GUARD)
            process.stdout.close()
            if read_end is not None:
                os.close(read_end)


def test_real_stalled_loop_exits_with_every_stack(tmp_path: Path) -> None:
    returncode, logs = _run_stalled_server(tmp_path, fill_stderr=False)
    assert returncode == 1, logs
    assert "Timeout (0:00:01)!" in logs
    assert "in wedged_call" in logs


def test_real_server_rearms_stall_watchdog_across_requests(tmp_path: Path) -> None:
    script = """
import faulthandler
import os
import socket
import sys
import threading

lock = threading.Lock()
now = [100.0]
arms = [0]
seen_requests = [0]
state = {"step": 0, "arms_before": 0, "ticks": 0, "reported": -1, "due": True}

orig_arm = faulthandler.dump_traceback_later
orig_cancel = faulthandler.cancel_dump_traceback_later

def arm(timeout, repeat=False, file=None, exit=False):
    arms[0] += 1
    print(f"arm {arms[0]} {timeout} {exit}", flush=True)
    if file is None:
        return orig_arm(timeout, repeat=repeat, exit=exit)
    return orig_arm(timeout, repeat=repeat, file=file, exit=exit)

def cancel():
    print("cancel", flush=True)
    return orig_cancel()

# Before any module could keep the originals.
faulthandler.dump_traceback_later = arm
faulthandler.cancel_dump_traceback_later = cancel

from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from trusted_router import serve

serve.monotonic = lambda: now[0]
reopened = serve.stall_dump_fd

def dump_fd(stderr_fd):
    fd = reopened(stderr_fd)
    # Without /proc it is stderr itself, which blocks, and nothing would sample.
    return os.open(sys.argv[2], os.O_WRONLY | os.O_APPEND | os.O_NONBLOCK) if os.get_blocking(fd) else fd

serve.stall_dump_fd = dump_fd

async def health(request):
    return PlainTextResponse("ok")

class Server(serve.DrainingServer):
    async def startup(self, sockets=None):
        await super().startup(sockets=sockets)
        print("listening", flush=True)

    async def on_tick(self, counter):
        with lock:
            began_in = state["step"]
        result = await super().on_tick(counter)
        assert self._stall_diagnostics._ready.wait(120), "nothing samples"
        total = self.server_state.total_requests
        if total != seen_requests[0]:
            seen_requests[0] = total
            print(f"requests {total}", flush=True)
        with lock:
            step_id = state["step"]
            # A tick that the clock moved under belongs to neither time.
            if step_id == began_in and arms[0] == state["arms_before"]:
                state["ticks"] += 1
                if state["ticks"] >= 2 and state["reported"] != step_id:
                    state["reported"] = step_id
                    if not state["due"]:
                        print(f"not yet {step_id}", flush=True)
                        return result
                    print(f"missed {step_id} {arms[0]}", flush=True)
                    self.should_exit = True
                    return True
        return result

config = serve.build_config({})
config.app = Starlette(routes=[Route("/health", health)])
server = Server(config, drain_seconds=0, stall_seconds=3600.0)

def control():
    buf = bytearray()
    try:
        while True:
            chunk = os.read(0, 4096)
            if not chunk:
                return
            buf.extend(chunk)
            while (nl := buf.find(b"\\n")) != -1:
                cmd = bytes(buf[:nl]).strip()
                del buf[: nl + 1]
                if cmd == b"stop":
                    server.should_exit = True
                    return
                if cmd.startswith((b"clock ", b"creep ")):
                    value = float(cmd.split()[1])
                    with lock:
                        state["due"] = cmd.startswith(b"clock ")
                        now[0] = value
                        state["step"] += 1
                        state["arms_before"] = arms[0]
                        state["ticks"] = 0
    finally:
        server.should_exit = True

threading.Thread(target=control, daemon=True).start()
server.run(sockets=[socket.socket(fileno=int(sys.argv[1]))])
assert server._stall_diagnostics._finished.wait(120), "the sampler goes on"
"""
    err_path = tmp_path / "rearm-stderr.log"
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        with err_path.open("w") as err:
            process = subprocess.Popen(  # noqa: S603 - fixed local test program
                [sys.executable, "-c", script, str(listener.fileno()), str(err_path)],
                cwd=tmp_path, env=_child_env(), pass_fds=(listener.fileno(),),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err,
            )
        assert process.stdin is not None and process.stdout is not None
        reader = _LineReader(process.stdout)

        def get_health(expected_requests: int) -> None:
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=GUARD)
            try:
                connection.request("GET", "/health", headers={"Connection": "close"})
                response = connection.getresponse()
                body = response.read()
                assert response.status == 200, (response.status, body)
                assert body == b"ok", body
            finally:
                connection.close()
            reader.read_next(f"requests {expected_requests}", process)

        def step_clock(value: float, expected_arm: int) -> None:
            assert process.stdin is not None
            process.stdin.write(f"clock {value}\n".encode())
            process.stdin.flush()
            reader.read_next(f"arm {expected_arm} 3600.0 True", process)

        def creep_clock(value: float, step: int) -> None:
            """Two ticks or more at this time, and it is too soon to re-arm."""
            assert process.stdin is not None
            process.stdin.write(f"creep {value}\n".encode())
            process.stdin.flush()
            reader.read_next(f"not yet {step}", process)

        try:
            reader.read_next("listening", process)
            reader.read_next("arm 1 3600.0 True", process)
            step_clock(110, 2)
            get_health(1)
            step_clock(120, 3)
            get_health(2)
            step_clock(130, 4)
            # A loop that ticks far more often than it re-arms, as it does.
            creep_clock(130 + 0.4 * serve._REARM_SECONDS, 4)
            creep_clock(130 + 0.8 * serve._REARM_SECONDS, 5)
            step_clock(130 + 1.2 * serve._REARM_SECONDS, 5)
            assert process.poll() is None
            process.stdin.write(b"stop\n")
            process.stdin.flush()
            process.stdin.close()
            reader.read_next("cancel", process)
            out = reader.read_all()
            process.wait(timeout=GUARD)
            assert process.returncode == 0, err_path.read_text()
            arm_lines = [line for line in out.splitlines() if line.startswith("arm ")]
            assert arm_lines == [f"arm {i} 3600.0 True" for i in range(1, 6)], out
        except AssertionError as exc:
            if err_path.is_file():
                exc.add_note(err_path.read_text())
            raise
        finally:
            if not process.stdin.closed:
                process.stdin.close()
            if process.poll() is None:
                process.kill()
                process.wait(timeout=GUARD)
            process.stdout.close()


@pytest.mark.skipif(not Path("/proc/self/fd").is_dir(), reason="the dump descriptor reopens stderr through /proc")
def test_real_stalled_loop_exits_when_stderr_is_backed_up(tmp_path: Path) -> None:
    # The dump cannot be written, but the exit is not held behind it.
    returncode, _ = _run_stalled_server(tmp_path, fill_stderr=True)
    assert returncode == 1


@pytest.mark.skipif(not Path("/proc/self/fd").is_dir(), reason="the dump descriptor reopens stderr through /proc")
def test_dump_descriptor_is_nonblocking_without_changing_stderr() -> None:
    read_end, write_end = os.pipe()
    try:
        fd = serve.stall_dump_fd(write_end)
        assert fd != write_end
        assert os.get_blocking(write_end) is True
        assert os.get_blocking(fd) is False
        os.write(fd, b"stack")
        assert os.read(read_end, 16) == b"stack"
        os.close(fd)
    finally:
        os.close(read_end)
        os.close(write_end)


def test_dump_descriptor_falls_back_to_stderr_when_it_cannot_reopen(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    from trusted_router import stall_dump

    before = stall_dump.DROPPED_DIAGNOSTIC_FAILURES

    def refuse(*args: object, **kwargs: object) -> int:
        raise FileNotFoundError("no /proc")

    monkeypatch.setattr(serve.os, "open", refuse)
    read_end, write_end = os.pipe()
    try:
        with caplog.at_level(logging.WARNING, logger="trusted_router.serve"):
            assert serve.stall_dump_fd(write_end) == write_end
        assert os.get_blocking(write_end) is True
        assert stall_dump.DROPPED_DIAGNOSTIC_FAILURES == before + 1
        assert not caplog.text
    finally:
        os.close(read_end)
        os.close(write_end)


def test_drain_immediate_dump_preserves_the_live_event_loop_watchdog() -> None:
    # Run both real dump mechanisms in one process. The process has one C timer,
    # and only these two faulthandler calls move it: after the drain's dump the
    # loop's arm must be the last of them.
    code = """
import asyncio
import faulthandler
import os
original_arm = faulthandler.dump_traceback_later
original_cancel = faulthandler.cancel_dump_traceback_later
def arm(*args, **kwargs):
    print(f'arm {args[0]}', flush=True)
    return original_arm(*args, **kwargs)
def cancel():
    print('cancel', flush=True)
    return original_cancel()
faulthandler.dump_traceback_later = arm
faulthandler.cancel_dump_traceback_later = cancel
from trusted_router import serve
from trusted_router.services import settle_outbox_worker as worker
assert serve.stall_dump_fd is worker.stall_dump_fd
server = serve.DrainingServer(serve.build_config({}), drain_seconds=0, stall_seconds=3600.0)
worker.os._exit = lambda code: print(f'exit {code}', flush=True)
asyncio.run(server.on_tick(0))
worker._exit_stalled_worker()
os.fstat(server._stall_dump_fd)
print('the watchdog can still write', flush=True)
"""
    process = subprocess.run(  # noqa: S603 - fixed test program, no external inputs
        [sys.executable, "-c", code], cwd=ROOT, env=_child_env(),
        capture_output=True, text=True, timeout=GUARD,
    )
    assert process.returncode == 0, process.stderr
    assert process.stdout.splitlines() == ["arm 3600.0", "exit 70", "the watchdog can still write"]
    assert "in _exit_stalled_worker" in process.stderr  # immediate dump happened


@pytest.mark.skipif(not Path("/proc/self/fd").is_dir(), reason="the dump descriptor reopens stderr through /proc")
def test_real_drain_stall_exits_when_stderr_is_backed_up() -> None:
    # No socket required. Fill stderr after imports; returning with exit code 70
    # proves the dump did not wait on the full pipe: one that waits for room
    # returns 71.
    code = """
import os
import select
import selectors
import sys
import threading
import time
from trusted_router.services import settle_outbox_worker as worker
fd = sys.stderr.fileno()
os.set_blocking(fd, False)
try:
    while True:
        os.write(fd, b'x' * 4096)
except BlockingIOError:
    pass
os.set_blocking(fd, True)

def waited(*args, **kwargs):
    os._exit(71)

# Through any selector, or by a name a module took for itself, too.
guarded = [
    (select, 'select'), (select, 'poll'), (select, 'epoll'), (selectors, 'DefaultSelector'),
    (time, 'sleep'), (threading.Event, 'wait'), (threading.Condition, 'wait'), (threading.Thread, 'join'),
]
guarded += [(getattr(selectors, name), 'select') for name in ('SelectSelector', 'PollSelector', 'EpollSelector')]
taken = [getattr(owner, name) for owner, name in guarded]
for owner, name in guarded:
    setattr(owner, name, waited)
for module in [module for name, module in sys.modules.items() if name.split('.')[0] == 'trusted_router']:
    for name, value in list(vars(module).items()):
        if any(value is one for one in taken):
            setattr(module, name, waited)
worker._exit_stalled_worker()
"""
    read_end, write_end = os.pipe()
    try:
        process = subprocess.run(  # noqa: S603 - fixed test program, no external inputs
            [sys.executable, "-c", code], cwd=ROOT, env=_child_env(),
            stdout=subprocess.DEVNULL, stderr=write_end, timeout=GUARD,
        )
        assert process.returncode == 70
    finally:
        os.close(read_end)
        os.close(write_end)


def _sample_lines(logs: str) -> list[str]:
    return [line for line in logs.splitlines() if "serve.loop_stall_sample " in line]


def _fill_pipe(fd: int) -> None:
    was_blocking = os.get_blocking(fd)
    os.set_blocking(fd, False)
    try:
        while True:
            os.write(fd, b"x" * 4096)
    except BlockingIOError:
        pass
    finally:
        os.set_blocking(fd, was_blocking)


def _advance(clock: list[float], delta: float) -> None:
    prev = clock[0]
    clock[0] = prev + delta
    if delta > 0 and clock[0] == prev:
        clock[0] = math.nextafter(prev, math.inf)


def _assert_closed(fd: int | None) -> None:
    assert fd is not None
    with pytest.raises(OSError) as exc:
        os.fstat(fd)
    assert exc.value.errno == errno.EBADF


def _close_left_open(writers: Iterable[int], pipe: os.stat_result) -> None:
    """Close those of `writers` that the code left open: those that are still
    `pipe`, for the number of one it closed may be another file's by now."""
    for fd in writers:
        with suppress(OSError):
            if os.path.samestat(os.fstat(fd), pipe):
                os.close(fd)


def _is_open(fd: int) -> bool:
    try:
        os.fstat(fd)
    except OSError:
        return False
    return True


class _DeferredThread(threading.Thread):
    """The pulse's thread, which the test runs itself, where it likes: alive from
    its start to its end, as any other. `made` gets each, started or not."""

    def __init__(self, made: list[_DeferredThread], *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.diag: stall_dump.LoopStallDiagnostics = kwargs["target"].__self__
        self.writers = [fd for fd in (kwargs["args"][0], self.diag._fd) if fd is not None]
        self.pipe = os.fstat(self.writers[0])
        self.ran = self._alive = False
        made.append(self)

    def start(self) -> None:
        self._alive = True

    def is_alive(self) -> bool:
        return self._alive

    def run(self) -> None:
        self.ran = True
        try:
            super().run()
        finally:
            self._alive = False

    def end(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Leave neither a sampler that runs nor a pipe of its behind."""
        self.diag.stop()
        self.diag._startup_finished.set()  # The pulse waits for it with no limit.
        try:
            if not self.ran:
                with _refusing_waits(monkeypatch):
                    self.run()
        finally:
            _close_left_open(self.writers, self.pipe)


class _FakeProcess:
    """A helper that ends within a second of its pipe's, and is gone only once
    a wait has seen its end. It keeps what was sent to end it, and which of
    `writers`, the pipe's, a wait found still open: a helper that can still
    read its pipe has not been told to end."""

    def __init__(
        self,
        polls: list[int | None] | None = None,
        on_wait: Callable[[], None] | None = None,
    ) -> None:
        self._polls = list(polls) if polls is not None else []
        self._on_wait = on_wait
        self.ended_by: list[str] = []
        self.writers: tuple[int, ...] = ()
        self.open_at_wait: list[int] = []
        self.returncode: int | None = None
        self.polled = self.waited = 0

    def check(self) -> None:
        """The pulse swallows what poll() raises."""
        assert self.polled <= 1000, "the pulse goes on"

    def poll(self) -> int | None:
        self.polled += 1
        self.check()
        if self._polls:
            self.returncode = self._polls.pop(0)
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        self.waited += 1
        self.open_at_wait += [fd for fd in self.writers if _is_open(fd)]
        if self._on_wait is not None:
            self._on_wait()
        if self.returncode is None:
            if timeout is not None and timeout < 1.0:
                raise subprocess.TimeoutExpired("helper", timeout)
            self.returncode = -signal.SIGKILL if self.ended_by else 0
        return self.returncode

    def kill(self) -> None:
        self.ended_by.append("kill")

    def terminate(self) -> None:
        self.ended_by.append("terminate")

    def send_signal(self, signum: int) -> None:
        self.ended_by.append(f"signal {signum}")


class _ScriptedStop:
    """The pulse's stop event. What fails in its wait ends the pulse, which
    swallows it, so it is kept for check()."""

    def __init__(self, on_wait: Callable[[float], bool], *, limit: int = 1000) -> None:
        self._on_wait = on_wait
        self._limit = limit
        self._set = False
        self._raised: list[BaseException] = []
        self.waits: list[float] = []

    def check(self) -> None:
        if self._raised:
            raise self._raised[0]

    def is_set(self) -> bool:
        return self._set

    def set(self) -> None:
        self._set = True

    def wait(self, timeout: float | None = None) -> bool:
        try:
            # A longer wait would leave the helper without a heartbeat.
            assert timeout is not None and 0 < timeout <= stall_dump.PULSE_SECONDS, timeout
            self.waits.append(timeout)
            assert len(self.waits) <= self._limit, "the pulse goes on"
            if self._on_wait(timeout):
                self._set = True
        except BaseException as exc:
            self._raised.append(exc)
            raise
        return self._set


@contextmanager
def _refusing_waits(
    monkeypatch: pytest.MonkeyPatch,
    diag: stall_dump.LoopStallDiagnostics | None = None,
    *,
    here: Callable[[], bool] | None = None,
) -> Iterator[None]:
    """In here, a wait of this thread's fails at once, or of the thread and at
    the times `here` says: for a descriptor, as the helper's pipe is, for
    another thread, or for time to pass, by a name the router's own modules
    took for themselves too. Told again at the end, for code that swallows it.
    An event already set is no wait, nor is making a loop, nor the loop's look
    at its descriptors while it has more to run: one that waits for a timer, or
    for anything else, is refused. The loop's clock stands still, so no timer
    is due by the time the loop looks, however long that takes."""
    serving = threading.get_ident()
    waited: list[str] = []
    making = {"DefaultSelector", "epoll", "kqueue"}
    loops_look = asyncio.BaseEventLoop._run_once.__code__  # type: ignore[attr-defined]
    selectors_here = [
        getattr(selectors, name) for name in (
            "SelectSelector", "PollSelector", "EpollSelector", "DevpollSelector", "KqueueSelector",
        ) if hasattr(selectors, name)
    ]

    def refusing(name: str, original: Callable[..., Any]) -> Callable[..., Any]:
        def wait(*args: Any, **kwargs: Any) -> Any:
            if not (threading.get_ident() == serving if here is None else here()):
                return original(*args, **kwargs)
            if args and isinstance(args[0], threading.Event) and args[0].is_set():
                return original(*args, **kwargs)
            if name in making and here is None and asyncio._get_running_loop() is None:
                return original(*args, **kwargs)
            if name == "select" and sys._getframe(1).f_code is loops_look and args[1:] == (0,):
                return original(*args, **kwargs)
            waited.append(name)
            raise AssertionError(f"waited: {name}")

        return wait

    ours = [
        (module, name, value)
        for path, module in list(sys.modules.items()) if path.split(".")[0] == "trusted_router"
        for name, value in list(vars(module).items()) if callable(value)
    ]
    with monkeypatch.context() as patch:
        for owner, name in (
            (select, "select"), (select, "poll"), (selectors, "DefaultSelector"), (time, "sleep"),
            (threading.Event, "wait"), (threading.Condition, "wait"), (threading.Thread, "join"),
            (select, "epoll"), (select, "kqueue"), *((owner, "select") for owner in selectors_here),
        ):
            if hasattr(owner, name):
                original = getattr(owner, name)
                refuses = refusing(name, original)
                patch.setattr(owner, name, refuses)
                for module, taken in [(m, n) for m, n, value in ours if value is original]:
                    patch.setattr(module, taken, refuses)
        if here is None:
            stands_still = time.monotonic()
            patch.setattr(asyncio.BaseEventLoop, "time", lambda loop: stands_still)
        if diag is not None:
            patch.setattr(diag._stopped, "wait", refusing("the pulse's own wait", diag._stopped.wait))
        yield
    assert not waited, waited


def _drive_pulse(
    monkeypatch: pytest.MonkeyPatch,
    dump: Path,
    *,
    thresholds: tuple[float, ...] = (0.3, 0.8),
    pulse_seconds: float = 0.05,
    start: float = 100.0,
    on_wait: Callable[[float, list[float], stall_dump.LoopStallDiagnostics], bool],
    process: _FakeProcess | None = None,
    fill_beat_pipe: bool = False,
    helper_gone: bool = False,
    stop_before: bool = False,
    before_pulse: Callable[[list[float], stall_dump.LoopStallDiagnostics], None] | None = None,
    wrap_call: Callable[[Callable[[], None]], None] | None = None,
    diagnostics: stall_dump.LoopStallDiagnostics | None = None,
) -> tuple[stall_dump.LoopStallDiagnostics, _ScriptedStop, _FakeProcess, str, bytes]:
    clock = [start]
    monkeypatch.setattr(stall_dump, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(stall_dump, "SAMPLE_SECONDS", thresholds)
    monkeypatch.setattr(stall_dump, "PULSE_SECONDS", pulse_seconds)
    monkeypatch.setattr(stall_dump._thread, "start_new_thread", lambda fn, args: 1)

    dump_fd = os.open(dump, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NONBLOCK, 0o600)
    pipe_r, pipe_w = os.pipe()
    os.set_blocking(pipe_r, False)
    os.set_blocking(pipe_w, False)
    pulse_fd = os.dup(pipe_w)
    pipe = os.fstat(pipe_w)
    proc = process if process is not None else _FakeProcess()
    failures = stall_dump.DIAGNOSTIC_FAILURES
    pulse = 0  # The thread it runs in, but for its own wait.

    def own_wait(wait: float) -> bool:
        nonlocal pulse
        running, pulse = pulse, 0
        try:
            return on_wait(wait, clock, diag)
        finally:
            pulse = running

    try:
        if fill_beat_pipe:
            _fill_pipe(pipe_w)
        if helper_gone:
            os.close(pipe_r)
        diag = diagnostics if diagnostics is not None else stall_dump.LoopStallDiagnostics(dump_fd, 30)
        diag._dump_fd = dump_fd
        diag._thresholds = thresholds
        diag._process = proc  # type: ignore[assignment]
        diag._fd = pipe_w
        proc.writers = (pipe_w, pulse_fd)
        # As _start leaves a sampler that runs.
        diag._ready.set()
        diag._startup_finished.set()
        stop = _ScriptedStop(own_wait)
        if stop_before:
            stop.set()
        diag._stopped = stop  # type: ignore[assignment]
        if before_pulse is not None:
            before_pulse(clock, diag)

        def run() -> None:
            nonlocal pulse
            pulse = threading.get_ident()
            try:
                diag._pulse(pulse_fd)
            finally:
                pulse = 0

        with _refusing_waits(monkeypatch, here=lambda: threading.get_ident() == pulse):
            if wrap_call is not None:
                wrap_call(run)
            else:
                run()
        stop.check()
        assert stall_dump.DIAGNOSTIC_FAILURES == failures, "the pulse ended by an error"
        proc.check()
        assert proc.returncode is not None, "the helper still runs"
        assert proc.open_at_wait == [], "reaped with its pipe still open"
        beats = bytearray()
        while not helper_gone:
            try:
                chunk = os.read(pipe_r, 4096)
            except BlockingIOError:
                break
            if not chunk:
                break
            beats.extend(chunk)
        _assert_closed(pipe_w)
        _assert_closed(pulse_fd)
        return diag, stop, proc, dump.read_text(), bytes(beats)
    finally:
        _close_left_open((pulse_fd, pipe_w), pipe)
        if not helper_gone:
            os.close(pipe_r)
        os.close(dump_fd)


def _ticking_server(monkeypatch: pytest.MonkeyPatch, now: list[float]) -> serve.DrainingServer:
    """A server that has ticked once, whose sampler only a test's pulse runs."""
    monkeypatch.setattr(stall_dump._thread, "start_new_thread", lambda fn, args: 1)
    monkeypatch.setattr(serve, "monotonic", lambda: now[0])
    monkeypatch.setattr(stall_dump, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(serve, "stall_dump_fd", lambda _: 99)
    monkeypatch.setattr(serve.faulthandler, "dump_traceback_later", lambda *a, **kw: None)
    monkeypatch.setattr(serve.faulthandler, "cancel_dump_traceback_later", lambda: None)
    monkeypatch.setattr(serve.uvicorn.Server, "shutdown", _stock_shutdown)
    server = _stall_server(monkeypatch, 30.0)
    with _refusing_waits(monkeypatch):
        asyncio.run(server.on_tick(0))
    return server


async def _stock_shutdown(self: object, sockets: object = None) -> None:
    """Uvicorn's part of a shutdown, which waits for requests."""


def _drive_sample_parent(
    monkeypatch: pytest.MonkeyPatch,
    steps: list[tuple[float, bytes | None, int]],
    *,
    parent_pid: int = 4242,
    pulse_seconds: float = 1.0,
    thresholds: tuple[float, ...] = (5.0, 15.0),
    start: float = 100.0,
) -> list[tuple[int, str]]:
    """Run the helper's program, with production's arguments, over `steps`, the
    last of which must end it."""
    clock = [start]
    pending = list(steps)
    chunks: list[bytes] = []
    written: list[tuple[int, str]] = []

    def fake_getppid() -> int:
        if pending:
            clock[0] = pending[0][0]
            return pending[0][2]
        return parent_pid

    def fake_select(
        rlist: object, wlist: object, xlist: object, wait: float,
    ) -> tuple[list[int], list[int], list[int]]:
        assert rlist == [0]
        assert 0 < wait <= 1, "a stall is told within a second"
        assert pending, "the helper went on past its end"
        now, chunk, _ = pending.pop(0)
        clock[0] = now
        if chunk is None:
            return ([], [], [])
        chunks.append(chunk)
        return ([0], [], [])

    def fake_read(fd: int, size: int) -> bytes:
        assert fd == 0
        return chunks.pop(0)

    def fake_write(fd: int, data: bytes) -> int:
        written.append((fd, data.decode("ascii")))
        return len(data)

    program = str(Path(stall_dump.__file__).resolve())
    argv = [program, str(parent_pid), str(pulse_seconds), *(str(value) for value in thresholds)]
    with monkeypatch.context() as patch:
        patch.setitem(sys.modules, "time", SimpleNamespace(monotonic=lambda: clock[0]))
        patch.setattr(os, "getppid", fake_getppid)
        patch.setattr(select, "select", fake_select)
        patch.setattr(os, "read", fake_read)
        patch.setattr(os, "write", fake_write)
        patch.setattr(sys, "argv", argv)
        runpy.run_path(program, run_name="__main__")
    assert all(parent != parent_pid for _, _, parent in pending), "the helper ended early"
    return written


def test_pulse_samples_on_stall_recovers_and_stops_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    recovered = False
    passes: list[float] = []
    ticks = [100.0]

    def on_wait(wait: float, clock: list[float], diag: stall_dump.LoopStallDiagnostics) -> bool:
        nonlocal recovered
        passes.append(clock[0])
        _advance(clock, wait)
        if not recovered and clock[0] >= 101.0:
            recovered = True
            ticks.append(clock[0])
            diag.beat()
        return clock[0] >= 102.0

    def in_blocked_loop(run: Callable[[], None]) -> None:
        def blocked_loop() -> None:
            run()

        blocked_loop()

    diag, _, proc, logs, beats = _drive_pulse(
        monkeypatch, tmp_path / "pulse.log", on_wait=on_wait, wrap_call=in_blocked_loop,
    )
    samples = _sample_lines(logs)
    assert len(samples) == 4, logs
    assert [line.split("threshold_seconds=")[1].split()[0] for line in samples] == [
        "0.3", "0.8", "0.3", "0.8",
    ]
    assert all("python_progress=running" in line for line in samples), logs
    assert all("loop_phase=tick" in line for line in samples), logs
    assert "in blocked_loop" in logs
    assert "Timeout (" not in logs
    assert diag._finished.is_set()
    assert proc.waited == 1
    # Each pass tells the helper two things: when the loop last ticked, and
    # that Python ran just now, which is the pass's own time and not the
    # tick's. With the tick's time there a blocked loop looks like a held GIL.
    records = list(stall_dump._BEAT.iter_unpack(beats))
    assert [at for kind, at in records if kind == b"P"] == passes
    assert len(records) == 2 * len(passes)
    assert sorted({at for kind, at in records if kind == b"T"}) == ticks

    def fail_wait(wait: float, clock: list[float], diag: stall_dump.LoopStallDiagnostics) -> bool:
        pytest.fail("stopped pulse must not wait")

    def advance_past(clock: list[float], diag: stall_dump.LoopStallDiagnostics) -> None:
        clock[0] = 200.0

    stopped_diag, _, stopped_proc, stopped_logs, _ = _drive_pulse(
        monkeypatch, tmp_path / "stopped.log",
        on_wait=fail_wait, stop_before=True, before_pulse=advance_past,
    )
    assert stopped_logs == ""
    assert stopped_diag._finished.is_set()
    assert stopped_proc.waited == 1


def test_pulse_reports_rearm_phase_inside_watchdog_wrapper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(stall_dump._thread, "start_new_thread", lambda fn, args: 1)
    monkeypatch.setattr(stall_dump, "time", SimpleNamespace(monotonic=lambda: 100.0))
    monkeypatch.setattr(serve, "stall_dump_fd", lambda _: 99)
    monkeypatch.setattr(serve.faulthandler, "dump_traceback_later", lambda *a, **kw: None)
    server = _stall_server(monkeypatch, 5.0)
    with _refusing_waits(monkeypatch):
        asyncio.run(server.on_tick(0))
    diag = server._stall_diagnostics
    assert diag is not None

    def on_wait(wait: float, clock: list[float], d: stall_dump.LoopStallDiagnostics) -> bool:
        _advance(clock, wait)
        return clock[0] >= 101.0

    def reset_tick(clock: list[float], d: stall_dump.LoopStallDiagnostics) -> None:
        d.beat()

    rearm_tids: list[int] = []
    sampler_tids: list[int] = []

    def during_rearm(run: Callable[[], None]) -> None:
        rearm_entered = threading.Event()
        release_rearm = threading.Event()
        errors: list[BaseException] = []
        timed_out: list[str] = []

        def run_sampler() -> None:
            try:
                if not rearm_entered.wait(THREAD_GUARD):
                    timed_out.append("sampler")
                    return
                sampler_tids.append(threading.get_ident())
                run()
            except BaseException as exc:
                errors.append(exc)
            finally:
                release_rearm.set()

        def blocked_rearm(*args: object, **kwargs: object) -> None:
            rearm_tids.append(threading.get_ident())
            rearm_entered.set()
            if not release_rearm.wait(THREAD_GUARD):
                timed_out.append("rearm")

        monkeypatch.setattr(serve.faulthandler, "dump_traceback_later", blocked_rearm)
        server._stall_armed_at = None
        sampler = threading.Thread(target=run_sampler, name="test-rearm-sampler")
        sampler.start()
        try:
            asyncio.run(server.on_tick(1))
        finally:
            release_rearm.set()
            sampler.join(timeout=THREAD_GUARD)
        assert not sampler.is_alive()
        assert not timed_out, timed_out
        if errors:
            raise errors[0]

    _, _, _, logs, _ = _drive_pulse(
        monkeypatch, tmp_path / "rearm.log",
        on_wait=on_wait, before_pulse=reset_tick, wrap_call=during_rearm, diagnostics=diag,
    )
    assert rearm_tids and sampler_tids and rearm_tids[0] != sampler_tids[0]
    samples = _sample_lines(logs)
    assert len(samples) == 2, logs
    assert all("loop_phase=rearm" in line for line in samples), logs
    assert all("python_progress=running" in line for line in samples), logs
    assert "in blocked_rearm" in logs


def test_pulse_skips_recovered_or_healthy_loop_and_collapses_overdue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A blocked worker alone must neither trigger samples nor stop serving ticks.
    # The server's own ticks say the loop is well, each of them and not only
    # the one a second that re-arms the exit timer.
    now = [100.0]
    ticks: list[float] = []
    server = _ticking_server(monkeypatch, now)
    release = threading.Event()
    worker = threading.Thread(target=release.wait)
    worker.start()
    try:
        def tick(clock: list[float]) -> None:
            now[0] = clock[0]
            ticks.append(clock[0])
            asyncio.run(server.on_tick(len(ticks)))

        def healthy_wait(
            wait: float, clock: list[float], diag: stall_dump.LoopStallDiagnostics,
        ) -> bool:
            _advance(clock, wait)
            if clock[0] - ticks[-1] >= 0.1:
                tick(clock)
            return clock[0] >= 102.0

        _, _, _, healthy_logs, _ = _drive_pulse(
            monkeypatch, tmp_path / "healthy.log", on_wait=healthy_wait,
            before_pulse=lambda clock, diag: tick(clock), diagnostics=server._stall_diagnostics,
        )
        assert healthy_logs == ""
        assert len(ticks) >= 10
        assert worker.is_alive()
    finally:
        release.set()
        worker.join(timeout=THREAD_GUARD)

    # A loop that ticked just before the pulse woke is not sampled, even when
    # the pulse's sleep outlasted both thresholds.
    steps = [0]

    def recovered_wait(
        wait: float, clock: list[float], diag: stall_dump.LoopStallDiagnostics,
    ) -> bool:
        steps[0] += 1
        clock[0] += 2.8
        diag.beat()
        clock[0] += 0.2
        return steps[0] >= 3

    _, stop, _, recovered_logs, _ = _drive_pulse(
        monkeypatch, tmp_path / "recovered.log",
        thresholds=(0.6, 1.2), pulse_seconds=2.0, on_wait=recovered_wait,
    )
    assert stop.waits[0] == pytest.approx(0.6)
    assert recovered_logs == ""

    # Jumping past both thresholds in one pause emits only the highest passed.
    def jump_wait(wait: float, clock: list[float], diag: stall_dump.LoopStallDiagnostics) -> bool:
        clock[0] += 2.0
        return clock[0] >= 104.0

    _, _, _, jump_logs, _ = _drive_pulse(
        monkeypatch, tmp_path / "jump.log", on_wait=jump_wait,
    )
    samples = _sample_lines(jump_logs)
    assert len(samples) == 1, jump_logs
    assert "threshold_seconds=0.8 " in samples[0]



def test_a_helper_that_died_fails_no_tick(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The server goes on ticking while nothing reads the pipe, where a write
    fails with EPIPE, and once the pulse has seen the helper's exit."""
    now = [100.0]
    server = _ticking_server(monkeypatch, now)

    def tick_with_no_reader(
        wait: float, clock: list[float], diag: stall_dump.LoopStallDiagnostics,
    ) -> bool:
        assert diag.dropped_records == 2
        with _refusing_waits(monkeypatch, diag):
            _advance(clock, 0.1)
            asyncio.run(server.on_tick(1))
        assert diag._last_tick == (b"T", clock[0])
        return False

    diag, stop, proc, logs, _ = _drive_pulse(
        monkeypatch, tmp_path / "helper-exit.log", on_wait=tick_with_no_reader, helper_gone=True,
        process=_FakeProcess(polls=[None, -signal.SIGKILL]), diagnostics=server._stall_diagnostics,
    )
    assert len(stop.waits) == 1
    assert logs == ""
    assert diag._finished.is_set()
    assert proc.waited == 1
    with _refusing_waits(monkeypatch, diag):
        asyncio.run(server.on_tick(2))
        assert not server.should_exit
        asyncio.run(server.shutdown())
    assert diag._stopped.is_set()


def test_helper_reports_only_when_pulses_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    pack = stall_dump._BEAT.pack
    rearm_beat = pack(b"A", 140.0)
    steps: list[tuple[float, bytes | None, int]] = [
        (110.0, None, 4242),  # No tick yet.
        (100.0, pack(b"T", 100.0) + pack(b"P", 100.0), 4242),
        (105.0, pack(b"P", 105.0), 4242),
        (115.0, pack(b"P", 115.0), 4242),
        (120.0, pack(b"P", 120.0), 4242),
        (122.9, None, 4242),  # python_age 2.9 < 3 * 1.0.
        (123.0, None, 4242),  # First pass past threshold: only 5.
        (123.1, None, 4242),  # Second pass: 15.
        (130.0, None, 4242),  # Already emitted for tick 100.0.
        (131.0, pack(b"T", 100.0), 4242),  # Same tick does not re-arm.
        (140.0, rearm_beat[:4], 4242),  # Split record across two reads.
        (140.0, rearm_beat[4:] + pack(b"P", 140.0), 4242),
        (145.0, None, 4242),
        (155.0, None, 4242),
        (160.0, None, 4242),
        (160.0, b"", 4242),
    ]
    written = _drive_sample_parent(monkeypatch, steps)
    assert [fd for fd, _ in written] == [2, 2, 2, 2], written
    lines = [line for _, line in written]
    assert "threshold_seconds=5 " in lines[0] and "loop_phase=tick " in lines[0]
    assert "loop_age_seconds=23.000 " in lines[0]
    assert "threshold_seconds=15 " in lines[1] and "loop_phase=tick " in lines[1]
    assert "loop_age_seconds=23.100 " in lines[1]
    assert "threshold_seconds=5 " in lines[2] and "loop_phase=rearm " in lines[2]
    assert "threshold_seconds=15 " in lines[3] and "loop_phase=rearm " in lines[3]
    assert all("python_progress=stalled " in line and "pid=4242 " in line for line in lines)


def test_helper_goes_by_the_pulse_interval_it_is_given(monkeypatch: pytest.MonkeyPatch) -> None:
    pack = stall_dump._BEAT.pack
    written = _drive_sample_parent(monkeypatch, [
        (100.4375, pack(b"T", 100.0) + pack(b"P", 100.375), 4242),
        (100.5, None, 4242),  # Both are due, but a pulse came within three intervals.
        (100.5625, None, 4242),
        (100.625, None, 4242),
        (100.75, b"", 4242),
    ], pulse_seconds=0.05, thresholds=(0.2, 0.4))
    assert [line.split(" loop_phase")[0] for _, line in written] == [
        "serve.loop_stall_sample threshold_seconds=0.2 loop_age_seconds=0.562",
        "serve.loop_stall_sample threshold_seconds=0.4 loop_age_seconds=0.625",
    ]


@pytest.mark.parametrize("reason", ["stop_beat", "eof", "parent_gone"])
def test_helper_stops_silently_on_stop_eof_or_parent_exit(
    monkeypatch: pytest.MonkeyPatch, reason: str,
) -> None:
    pack = stall_dump._BEAT.pack
    final: tuple[float, bytes | None, int] = {
        "stop_beat": (200.0, pack(b"S", 200.0), 4242),
        "eof": (200.0, b"", 4242),
        "parent_gone": (200.0, None, 1),
    }[reason]
    written = _drive_sample_parent(
        monkeypatch, [(100.0, pack(b"T", 100.0) + pack(b"P", 100.0), 4242), final],
    )
    assert written == []


def test_real_gil_block_emits_helper_line_without_stacks(tmp_path: Path) -> None:
    code = r'''
import ctypes
import errno
import os
import sys
import threading
from trusted_router import stall_dump

gate_r, gate2_r, dump_w, helper_gate = (int(value) for value in sys.argv[1:5])
stall_dump.SAMPLE_SECONDS = (0.2, 0.4)
stall_dump.PULSE_SECONDS = 0.05

# The helper production starts, with production's own arguments, begins only
# once the test opens the gate: whatever it reports is from after that.
start_helper = stall_dump.subprocess.Popen
launched = []
expected = [str(os.getpid()), "0.05", "0.2", "0.4"]
def gated_helper(argv, **kwargs):
    launched.append(argv[3:])
    if argv[3:] != expected:
        raise OSError("not production's arguments")  # None starts, to hold the pipe open.
    wait = f"import os, sys; os.read({helper_gate}, 1); os.execv(sys.argv[1], sys.argv[1:])"
    kwargs.pop("close_fds")
    return start_helper(
        [sys.executable, "-c", wait, *argv], close_fds=True, pass_fds=(helper_gate,), **kwargs)
stall_dump.subprocess.Popen = gated_helper

libc = ctypes.PyDLL(None, use_errno=True)
libc.read.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t]
libc.read.restype = ctypes.c_ssize_t
libc.write.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t]
libc.write.restype = ctypes.c_ssize_t

sample_lock = threading.Lock()
state_lock = threading.Lock()
done = threading.Event()
state = {"tick": None, "saw_tick": False, "saw_pulse": False, "wrong_kind": None, "waits": 0, "missing": False}
samples = [0]

orig_write = stall_dump._write

def tracked_write(fd, data):
    ok = orig_write(fd, data)
    if ok and fd != dump_w and len(data) == stall_dump._BEAT.size:
        kind, ts = stall_dump._BEAT.unpack(data)
        with state_lock:
            tick = state["tick"]
            if tick is not None and not done.is_set():
                if kind == b"P":
                    if state["saw_tick"]:
                        state["saw_pulse"] = True
                        done.set()
                elif ts == tick and not state["saw_tick"]:
                    state["saw_tick"] = True
                elif state["saw_tick"]:
                    state["wrong_kind"] = kind
                    done.set()
    return ok

class TrackingStop:
    def __init__(self, inner):
        self._inner = inner

    def is_set(self):
        return self._inner.is_set()

    def set(self):
        self._inner.set()

    def wait(self, timeout=None):
        with state_lock:
            if state["tick"] is not None and not done.is_set():
                state["waits"] += 1
                if state["waits"] >= 2:
                    state["missing"] = True
                    done.set()
        return self._inner.wait(timeout)

orig_pulse = stall_dump.LoopStallDiagnostics._pulse

published = threading.Event()

def tracked_pulse(self, pulse_fd):
    # No beat before the one the helper is to judge: it reads them in parts.
    assert published.wait(120), "no beat was published"
    self._stopped = TrackingStop(self._stopped)
    try:
        return orig_pulse(self, pulse_fd)
    finally:
        done.set()

orig_sample = stall_dump.LoopStallDiagnostics._sample

def guarded_sample(self, *args):
    with sample_lock:
        result = orig_sample(self, *args)
        with state_lock:
            samples[0] += 1
        return result

stall_dump._write = tracked_write
stall_dump.LoopStallDiagnostics._pulse = tracked_pulse
stall_dump.LoopStallDiagnostics._sample = guarded_sample
diagnostics = stall_dump.LoopStallDiagnostics(dump_w, 3600)
assert diagnostics._startup_finished.wait(120)
assert diagnostics._ready.is_set() and launched == [expected], launched

def blocked_main():
    buf = ctypes.create_string_buffer(1)
    held_marker = b"GIL_HELD\n"
    released_marker = b"GIL_RELEASED\n"
    with state_lock:
        samples_before = samples[0]
        diagnostics.beat()
        state["tick"] = diagnostics._last_tick[1]
        state["waits"] = 0
    published.set()
    assert done.wait(120)
    assert state["wrong_kind"] is None, f"pulse thread sent non-pulse record: {state!r}"
    assert state["saw_pulse"], f"pulse thread did not write tick and pulse: {state!r}"
    sys.setswitchinterval(1000)
    with sample_lock:
        already_sampled = samples[0] > samples_before
        assert libc.write(dump_w, held_marker, len(held_marker)) == len(held_marker)
        while True:
            n = libc.read(gate_r, buf, 1)
            if n >= 0 or ctypes.get_errno() != errno.EINTR:
                assert n >= 0, ctypes.get_errno()
                break
        assert libc.write(dump_w, released_marker, len(released_marker)) == len(released_marker)
    sys.setswitchinterval(0.005)
    if already_sampled:
        diagnostics.beat()
    os.read(gate2_r, 1)

blocked_main()
diagnostics.stop()
assert diagnostics._finished.wait(120)
os.close(dump_w)
os.close(gate_r)
os.close(gate2_r)
os.close(helper_gate)
'''
    gate_r, gate_w = os.pipe()
    gate2_r, gate2_w = os.pipe()
    helper_r, helper_w = os.pipe()
    dump_r, dump_w = os.pipe()
    os.set_blocking(dump_w, False)
    err_path = tmp_path / "gil-stderr.log"
    open_writers = [gate_w, gate2_w, helper_w]
    process: subprocess.Popen[bytes] | None = None
    try:
        with err_path.open("w") as err:
            process = subprocess.Popen(  # noqa: S603 - fixed isolated diagnostic scenario
                [sys.executable, "-c", code, *(str(fd) for fd in (gate_r, gate2_r, dump_w, helper_r))],
                cwd=ROOT, env=_child_env(), pass_fds=(gate_r, gate2_r, dump_w, helper_r),
                stdout=subprocess.DEVNULL, stderr=err,
            )
        for child_fd in (gate_r, gate2_r, dump_w, helper_r):
            os.close(child_fd)
        gate_r = gate2_r = dump_w = helper_r = -1
        reader = _LineReader(dump_r)
        reader.read_next("GIL_HELD", process)
        os.close(helper_w)
        open_writers.remove(helper_w)
        for threshold in ("0.2", "0.4"):
            stalled = reader.read_next("python_progress=stalled", process)
            assert f"serve.loop_stall_sample threshold_seconds={threshold} " in stalled, stalled
        os.close(gate_w)
        open_writers.remove(gate_w)
        reader.read_next("GIL_RELEASED", process)
        held = reader.text().split("GIL_HELD\n", 1)[1].split("GIL_RELEASED\n", 1)[0]
        assert "most recent call first" not in held, held
        assert "python_progress=running" not in held, held
        assert held.count("python_progress=stalled") == 2, held
        running = reader.read_next("python_progress=running", process)
        assert "serve.loop_stall_sample threshold_seconds=0." in running, running
        reader.read_next("in blocked_main", process)
        os.close(gate2_w)
        open_writers.remove(gate2_w)
        reader.read_all()
        process.wait(timeout=GUARD)
        assert process.returncode == 0, err_path.read_text()
    except AssertionError as exc:
        if err_path.is_file():
            exc.add_note(err_path.read_text())
        raise
    finally:
        for fd in open_writers:
            os.close(fd)
        for fd in (gate_r, gate2_r, dump_w, helper_r):
            if fd >= 0:
                os.close(fd)
        if process is not None and process.poll() is None:
            process.kill()
            process.wait(timeout=GUARD)
        os.close(dump_r)


@pytest.mark.parametrize("backed_up", [False, True], ids=["file", "backed_up"])
def test_c_timer_exits_after_early_samples(tmp_path: Path, backed_up: bool) -> None:
    code = r'''
import asyncio
import faulthandler
import math
import os
import sys
import threading
import time
from types import SimpleNamespace

orig_arm = faulthandler.dump_traceback_later
orig_cancel = faulthandler.cancel_dump_traceback_later
def arm(*args, **kwargs):
    print(f"arm {args[0]}", flush=True)
    return orig_arm(*args, **kwargs)
def cancel():
    print("cancel", flush=True)
    return orig_cancel()
faulthandler.dump_traceback_later = arm
faulthandler.cancel_dump_traceback_later = cancel
from trusted_router import serve, stall_dump

dump_path, mode, budget = sys.argv[1], sys.argv[2], float(sys.argv[3])
if mode == "backed_up":
    read_end, fd = os.pipe()
    os.set_blocking(fd, False)
    try:
        while True:
            os.write(fd, b"x" * 4096)
    except BlockingIOError:
        pass
else:
    fd = os.open(dump_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NONBLOCK, 0o600)
serve.stall_dump_fd = lambda _: fd

clock = [float(math.floor(time.monotonic()) + 1_000_000)]
stall_dump.time = SimpleNamespace(monotonic=lambda: clock[0])
waiting = threading.Event()
go = threading.Event()

class Gate:
    def is_set(self):
        return False

    def set(self):
        go.set()

    def wait(self, timeout=None):
        waiting.set()
        go.wait()
        go.clear()
        return False

orig_pulse = stall_dump.LoopStallDiagnostics._pulse
def gated_pulse(self, pulse_fd):
    self._stopped = Gate()
    return orig_pulse(self, pulse_fd)
stall_dump.LoopStallDiagnostics._pulse = gated_pulse

def step(delta):
    clock[0] += delta
    waiting.clear()
    go.set()
    assert waiting.wait(120)

server = serve.DrainingServer(serve.build_config({}), drain_seconds=0, stall_seconds=3600.0)
async def main():
    await server.on_tick(0)
    assert waiting.wait(120)
    step(5.0)
    step(10.0)
    print("sampled", flush=True)
    server.stall_seconds = budget
    server._stall_armed_at = None
    await server.on_tick(1)
    threading.Event().wait()
asyncio.run(main())
'''
    dump = tmp_path / "early-exit.log"
    result = subprocess.run(  # noqa: S603 - fixed isolated diagnostic scenario
        [sys.executable, "-c", code, str(dump), "backed_up" if backed_up else "file", str(STALL_BUDGET)],
        cwd=ROOT, env=_child_env(), capture_output=True, text=True, timeout=GUARD,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert result.stdout.splitlines() == ["arm 3600.0", "sampled", "arm 1.0"], result.stdout
    if not backed_up:
        logs = dump.read_text()
        samples = _sample_lines(logs)
        assert len(samples) == 2, logs
        assert "threshold_seconds=5 " in samples[0]
        assert "threshold_seconds=15 " in samples[1]
        assert "Timeout (0:00:01)!" in logs


def test_full_pulse_pipe_never_blocks_tick_pulse_or_shutdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [100.0]
    server = _ticking_server(monkeypatch, now)

    def tick_and_stop(
        wait: float, clock: list[float], diag: stall_dump.LoopStallDiagnostics,
    ) -> bool:
        assert diag.dropped_records == 2
        with _refusing_waits(monkeypatch, diag):
            _advance(clock, 0.1)
            asyncio.run(server.on_tick(1))
            assert diag._last_tick == (b"T", clock[0])
            asyncio.run(server.shutdown())
        return False  # The pulse goes on unless the shutdown ended it.

    diag, stopped, proc, _, _ = _drive_pulse(
        monkeypatch, tmp_path / "full-pipe.log", on_wait=tick_and_stop,
        fill_beat_pipe=True, diagnostics=server._stall_diagnostics,
    )
    assert stopped.is_set(), "the shutdown did not end the pulse"
    assert diag.dropped_records == 2
    assert diag._finished.is_set()
    assert proc.waited == 1


def test_stall_diagnostic_setup_failure_keeps_exit_watchdog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _record_arming(monkeypatch)

    def fail(*args: object, **kwargs: object) -> None:
        raise OSError("helper unavailable")

    monkeypatch.setattr(serve, "LoopStallDiagnostics", fail)
    server = _stall_server(monkeypatch, 30)
    asyncio.run(server.on_tick(0))
    assert calls[-1] == ("dump", (30, True, 99))


def test_stall_diagnostic_fd_exhaustion_closes_partial_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from trusted_router import stall_dump
    from trusted_router.stall_dump import LoopStallDiagnostics

    failures = stall_dump.DIAGNOSTIC_FAILURES
    fd = os.open(tmp_path / "dump", os.O_WRONLY | os.O_CREAT | os.O_NONBLOCK, 0o600)
    read_fd, write_fd = os.pipe()
    monkeypatch.setattr(os, "pipe", lambda: (read_fd, write_fd))

    def exhausted(*args: object) -> int:
        raise OSError(errno.EMFILE, "no descriptors")

    monkeypatch.setattr(os, "dup", exhausted)
    try:
        diagnostics = LoopStallDiagnostics(fd, 30)
        assert diagnostics._finished.wait(THREAD_GUARD)
        assert stall_dump.DIAGNOSTIC_FAILURES == failures + 1
        for closed in (read_fd, write_fd):
            _assert_closed(closed)
    finally:
        os.close(fd)


def test_failed_helper_with_blocking_stderr_preserves_progress_and_exit(tmp_path: Path) -> None:
    # Separate nonblocking dump FD, production-style synchronous stderr
    # handler, a full blocking stderr pipe, then Popen(EAGAIN).
    code = r'''
import asyncio
import errno
import faulthandler
import logging
import os
import sys
import threading
arms = []
original_arm = faulthandler.dump_traceback_later
def arm(timeout, **kwargs):
    arms.append(timeout)
    original_arm(timeout, **kwargs)
faulthandler.dump_traceback_later = arm
from trusted_router import serve, stall_dump
stall_dump.SAMPLE_SECONDS = (0.3, 0.8)
fd = os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT | os.O_NONBLOCK, 0o600)
budget = float(sys.argv[2])
serve.stall_dump_fd = lambda _: fd
serve.logger.addHandler(logging.StreamHandler(sys.stderr))
def fail(*args, **kwargs):
    raise OSError(errno.EAGAIN, "helper start failed")
stall_dump.subprocess.Popen = fail
now = [100.0]
serve.monotonic = lambda: now[0]
os.set_blocking(2, False)
try:
    while True:
        os.write(2, b"x" * 4096)
except BlockingIOError:
    pass
os.set_blocking(2, True)
server = serve.DrainingServer(serve.build_config({}), drain_seconds=0, stall_seconds=3600.0)
async def run():
    await server.on_tick(0)
    assert server._stall_diagnostics is not None
    assert server._stall_diagnostics._finished.wait(120)
    print("armed", flush=True)
    for i in range(1, 5):
        now[0] += 1000.0
        await server.on_tick(i)
    print("progress", arms, flush=True)
    print("stall", flush=True)
    server.stall_seconds = budget
    server._stall_armed_at = None
    await server.on_tick(5)
    threading.Event().wait()
asyncio.run(run())
'''
    read_fd, write_fd = os.pipe()
    dump = tmp_path / "failure-dump"
    try:
        result = subprocess.run(  # noqa: S603 - fixed isolated failure probe
            [sys.executable, "-c", code, str(dump), str(STALL_BUDGET)], cwd=ROOT,
            env=_child_env(), stdout=subprocess.PIPE, stderr=write_fd, text=True, timeout=GUARD,
        )
    finally:
        os.close(read_fd)
        os.close(write_fd)
    assert result.returncode == 1, result.stdout
    assert result.stdout.splitlines() == [
        "armed", f"progress {[3600.0] * 5}", "stall",  # armed at the start and at each tick
    ], result.stdout
    logs = dump.read_text()
    assert "serve.stall_diagnostics_unavailable" in logs
    assert "Timeout (0:00:01)!" in logs


@pytest.mark.parametrize("mode", ["spawn", "cleanup", "reap"])
def test_slow_helper_start_and_cleanup_never_delay_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    fd = os.open(tmp_path / "dump", os.O_WRONLY | os.O_CREAT | os.O_NONBLOCK, 0o600)
    monkeypatch.setattr(serve, "stall_dump_fd", lambda _: fd)
    monkeypatch.setattr(stall_dump, "time", SimpleNamespace(monotonic=lambda: 100.0))
    monkeypatch.setattr(stall_dump, "PULSE_SECONDS", 0.01)
    entered = threading.Event()
    release = threading.Event()
    helper_ended = threading.Event()
    workers: list[int] = []
    events: list[str] = []
    timed_out: list[str] = []
    failures = stall_dump.DIAGNOSTIC_FAILURES
    procs: list[_FakeProcess] = []
    helper_reads: list[int] = []
    writers: list[int] = []
    pipes: list[os.stat_result] = []
    told_to_end: list[bool] = []
    original_start = threading.Thread.start

    def wait_for_release() -> None:
        if not release.wait(THREAD_GUARD):
            timed_out.append(mode)

    def on_wait() -> None:
        # A helper ends at its pipe's end: reaped before that, it is killed.
        try:
            while os.read(helper_reads[0], 4096):
                pass
            told_to_end.append(True)
        except BlockingIOError:
            told_to_end.append(False)
        if mode in {"cleanup", "reap"}:
            workers.append(threading.get_ident())
            entered.set()
            wait_for_release()

    def fake_popen(*args: object, **kwargs: object) -> _FakeProcess:
        workers.append(threading.get_ident())
        events.append("popen")
        helper_reads.append(os.dup(kwargs["stdin"]))  # type: ignore[arg-type]
        os.set_blocking(helper_reads[-1], False)
        writer = made[-1]._fd
        assert writer is not None
        writers.append(writer)
        pipes.append(os.fstat(writer))
        if mode == "spawn":
            entered.set()
            wait_for_release()
        proc = _FakeProcess(on_wait=on_wait)
        if mode == "reap":
            polls = proc.poll

            def poll() -> int | None:
                polls()
                if not helper_ended.wait(THREAD_GUARD):
                    timed_out.append("poll")
                return 0

            monkeypatch.setattr(proc, "poll", poll)
        procs.append(proc)
        return proc

    def fake_start(self: threading.Thread) -> None:
        if self.name == "loop-stall-pulse" and mode == "cleanup":
            raise RuntimeError("pulse startup failure")
        if self.name == "loop-stall-pulse":
            writers.append(self._args[0])  # type: ignore[attr-defined]
        original_start(self)

    def serve_until_done(work: Coroutine[Any, Any, Any]) -> None:
        """Every wait of the serving thread's fails, in its first tick and its
        shutdown: with a limit or without, the other requests wait too."""
        with asyncio.Runner() as runner:
            runner.get_loop()
            with _refusing_waits(monkeypatch):
                runner.run(work)

    original_diag = serve.LoopStallDiagnostics

    made: list[stall_dump.LoopStallDiagnostics] = []

    def tracked_diag(*args: Any, **kwargs: Any) -> stall_dump.LoopStallDiagnostics:
        events.append("init")
        # Kept before it is set up: one whose setup fails may run already.
        made.append(object.__new__(original_diag))
        made[-1].__init__(*args, **kwargs)  # type: ignore[misc]
        return made[-1]

    monkeypatch.setattr(serve, "LoopStallDiagnostics", tracked_diag)
    monkeypatch.setattr(stall_dump.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(threading.Thread, "start", fake_start)
    monkeypatch.setattr(
        serve.faulthandler, "dump_traceback_later", lambda *a, **kw: events.append("arm"),
    )
    monkeypatch.setattr(
        serve.faulthandler, "cancel_dump_traceback_later", lambda: events.append("cancel"),
    )

    monkeypatch.setattr(serve.uvicorn.Server, "shutdown", _stock_shutdown)
    server = _stall_server(monkeypatch, 30.0)
    loop_tid = threading.get_ident()
    diagnostics: stall_dump.LoopStallDiagnostics | None = None
    try:
        serve_until_done(server.on_tick(0))
        diagnostics = server._stall_diagnostics
        assert diagnostics is not None
        if mode == "reap":
            assert diagnostics._ready.wait(THREAD_GUARD)
            assert diagnostics._startup_finished.wait(THREAD_GUARD)
            assert diagnostics._fd is not None and not os.get_blocking(diagnostics._fd)
            assert procs
            helper_ended.set()
        assert entered.wait(THREAD_GUARD)
        diagnostics.beat()
        serve_until_done(server.shutdown())
        returned_while_blocked = entered.is_set() and not release.is_set()
        assert not timed_out, f"worker wait guard expired: {timed_out}"
        assert returned_while_blocked, (entered.is_set(), release.is_set())
        assert not release.is_set()
        assert diagnostics._stopped.is_set(), "shutdown left a sampler that was not ready yet"
        release.set()
        assert diagnostics._finished.wait(THREAD_GUARD)
        if diagnostics._thread is not None and mode == "reap":
            diagnostics._thread.join(timeout=THREAD_GUARD)
        assert not timed_out, f"worker wait guard expired: {timed_out}"
        assert events[:2] == ["arm", "init"], events
        assert "popen" in events[2:], events
        assert workers and all(tid != loop_tid for tid in workers), (loop_tid, workers)
        assert [proc.waited for proc in procs] == [1], "the helper was left unreaped"
        assert procs[0].returncode is not None
        procs[0].check()
        # Only the pulse that did not start is a failure.
        assert stall_dump.DIAGNOSTIC_FAILURES - failures == (mode == "cleanup")
        assert told_to_end == [True], "reaped with its pipe still open"
    finally:
        release.set()
        helper_ended.set()
        for diagnostics in made:
            diagnostics.stop()
            diagnostics._finished.wait(THREAD_GUARD)
            # Whatever a thread of its still waits for: it ends with this test.
            diagnostics._startup_finished.set()
            diagnostics._finished.set()
        for thread in threading.enumerate():
            if thread.name.startswith("loop-stall"):
                thread.join(THREAD_GUARD)
        for pipe in pipes:
            _close_left_open(writers, pipe)
        for helper_read in helper_reads:
            os.close(helper_read)
        os.close(fd)


def test_production_stall_thresholds_and_exit_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rollout = (ROOT / "scripts/deploy/rollout.sh").read_text()
    match = re.search(r'"TR_LOOP_STALL_EXIT_SECONDS=(\d+)"', rollout)
    assert match is not None
    budget = serve.loop_stall_seconds_from_env({serve.LOOP_STALL_ENV: match[1]})
    assert budget == 30
    assert stall_dump.SAMPLE_SECONDS == (5.0, 15.0)

    clock = [100.0]
    arms: list[tuple[object, ...]] = []
    bootstrap: list[tuple[Callable[..., Any], tuple[Any, ...]]] = []
    pulses: list[_DeferredThread] = []
    procs: list[_FakeProcess] = []
    helper_reads: list[int] = []
    helper_argv: list[list[str]] = []
    original_thread = stall_dump.threading.Thread

    def fake_thread(*args: Any, **kwargs: Any) -> Any:
        if kwargs.get("name") == "loop-stall-pulse":
            return _DeferredThread(pulses, *args, **kwargs)
        return original_thread(*args, **kwargs)

    def fake_popen(argv: list[str], **kwargs: Any) -> _FakeProcess:
        helper_argv.append(argv)
        stdin_fd = kwargs.get("stdin")
        if isinstance(stdin_fd, int):
            helper_reads.append(os.dup(stdin_fd))
        proc = _FakeProcess()
        procs.append(proc)
        return proc

    dump = tmp_path / "production.log"
    dump_fd = os.open(dump, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NONBLOCK, 0o600)
    monkeypatch.setattr(stall_dump, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(
        stall_dump._thread, "start_new_thread",
        lambda fn, args: bootstrap.append((fn, args)) or 1,
    )
    monkeypatch.setattr(stall_dump.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(serve, "stall_dump_fd", lambda _: dump_fd)
    monkeypatch.setattr(
        serve.faulthandler, "dump_traceback_later",
        lambda timeout, exit=False, file=None: arms.append((timeout, exit, file)),
    )
    monkeypatch.setattr(serve.faulthandler, "cancel_dump_traceback_later", lambda: None)

    diag: stall_dump.LoopStallDiagnostics | None = None
    try:
        server = _stall_server(monkeypatch, budget)
        with _refusing_waits(monkeypatch):
            asyncio.run(server.on_tick(0))
        monkeypatch.setattr(stall_dump.threading, "Thread", fake_thread)
        assert arms == [(30.0, True, dump_fd)], arms
        diag = server._stall_diagnostics
        assert isinstance(diag, stall_dump.LoopStallDiagnostics)
        assert len(bootstrap) == 1
        start_fn, start_args = bootstrap.pop()
        with _refusing_waits(monkeypatch):
            start_fn(*start_args)
        assert diag._ready.is_set()
        assert diag._startup_finished.is_set()
        assert [pulse.is_alive() for pulse in pulses] == [True], "the pulse was not started"
        assert helper_argv == [[
            sys.executable, "-I", str(Path(stall_dump.__file__).resolve()),
            str(os.getpid()), "1.0", "5.0", "15.0",
        ]]

        def on_wait(wait: float) -> bool:
            _advance(clock, wait)
            return clock[0] >= 130.0

        stop = _ScriptedStop(on_wait)
        diag._stopped = stop  # type: ignore[assignment]
        with _refusing_waits(monkeypatch):
            pulses[0].run()

        stop.check()
        assert max(stop.waits) == stall_dump.PULSE_SECONDS == 1
        assert diag._finished.is_set()
        assert len(procs) == 1 and procs[0].waited == 1
        procs[0].check()
        logs = dump.read_text()
        samples = _sample_lines(logs)
        assert len(samples) == 2, logs
        assert "threshold_seconds=5 loop_age_seconds=5.000 " in samples[0]
        assert "threshold_seconds=15 loop_age_seconds=15.000 " in samples[1]
        assert all("python_progress=running" in line for line in samples), logs
        assert diag._thresholds == (5.0, 15.0)
    finally:
        if diag is not None:
            diag.stop()
        if bootstrap:
            start_fn, start_args = bootstrap.pop()
            with _refusing_waits(monkeypatch):
                start_fn(*start_args)
        for pulse in pulses:
            pulse.end(monkeypatch)
        for fd in helper_reads:
            os.close(fd)
        os.close(dump_fd)


@pytest.mark.parametrize("state", ["available", "failed", "stopped"])
def test_exit_arm_precedes_every_diagnostic_callback(
    monkeypatch: pytest.MonkeyPatch, state: str,
) -> None:
    calls = _record_arming(monkeypatch)
    clock = [1000.0]
    monkeypatch.setattr(serve, "monotonic", lambda: clock[0])

    class Diagnostics:
        def __init__(self, *args: object, **kwargs: object) -> None:
            calls.append(("setup", None))
            if state == "failed":
                raise OSError("unavailable")

        def beat(self) -> None:
            calls.append(("beat", None))

        def stop(self) -> None:
            calls.append(("stop", None))

    monkeypatch.setattr(serve, "LoopStallDiagnostics", Diagnostics)
    monkeypatch.setattr(serve, "diagnostic_failure", lambda fd: calls.append(("failed", fd)))
    server = _stall_server(monkeypatch, 30)
    asyncio.run(server.on_tick(1))
    arm = ("dump", (30, True, 99))
    assert calls[:3] == [("dump_fd", sys.stderr.fileno()), arm, ("setup", None)]
    if state == "stopped":
        assert server._stall_diagnostics is not None
        server._stall_diagnostics.stop()
    calls.clear()
    clock[0] += 1.1
    asyncio.run(server.on_tick(2))
    assert calls == ([arm] if state == "failed" else [arm, ("beat", None)])


def test_stop_before_bootstrap_does_not_allocate_or_register(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from trusted_router import stall_dump

    pending = []
    monkeypatch.setattr(stall_dump._thread, "start_new_thread",
                        lambda fn, args: pending.append((fn, args)) or 1)
    monkeypatch.setattr(stall_dump.os, "pipe", lambda: pytest.fail("allocated after stop"))
    monkeypatch.setattr(stall_dump.faulthandler, "register",
                        lambda *a, **kw: pytest.fail("registered after stop"))
    diagnostics = stall_dump.LoopStallDiagnostics(99, 30)
    diagnostics.stop()
    fn, args = pending.pop()
    fn(*args)
    assert diagnostics._finished.is_set()
    assert diagnostics._process is None


def test_sampler_does_not_start_on_a_descriptor_that_blocks(tmp_path: Path) -> None:
    # A sample holds the GIL while it writes every thread's stack. Into a
    # blocking descriptor on a full pipe that write would wait, and every
    # Python thread with it, so the sampler must refuse such a descriptor:
    # no helper, no sampling thread, the failure counted.
    from trusted_router import stall_dump

    failures = stall_dump.DIAGNOSTIC_FAILURES
    fd = os.open(tmp_path / "dump", os.O_WRONLY | os.O_CREAT, 0o600)
    assert os.get_blocking(fd)
    diagnostics = stall_dump.LoopStallDiagnostics(fd, 30)
    try:
        assert diagnostics._finished.wait(THREAD_GUARD)
        assert not diagnostics._ready.is_set()
        assert diagnostics._process is None
        assert diagnostics._thread is None
        assert stall_dump.DIAGNOSTIC_FAILURES == failures + 1
    finally:
        # If the guard ever goes, the sampler this started must not outlive
        # the test: it would keep the process's one sampler claim and write
        # stacks into whatever file next gets this descriptor's number.
        diagnostics.stop()
        diagnostics._finished.wait(THREAD_GUARD)
        os.close(fd)


def test_failed_second_sampler_cannot_stop_live_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [100.0]
    procs: list[_FakeProcess] = []
    pulses: list[_DeferredThread] = []
    original_thread = stall_dump.threading.Thread

    def fake_thread(*args: Any, **kwargs: Any) -> Any:
        if kwargs.get("name") == "loop-stall-pulse":
            return _DeferredThread(pulses, *args, **kwargs)
        return original_thread(*args, **kwargs)

    monkeypatch.setattr(stall_dump, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(
        stall_dump.subprocess, "Popen", lambda *a, **kw: procs.append(_FakeProcess()) or procs[-1],
    )
    monkeypatch.setattr(stall_dump.threading, "Thread", fake_thread)
    failures = stall_dump.DIAGNOSTIC_FAILURES
    dump = tmp_path / "owner-dump"
    fd = os.open(dump, os.O_WRONLY | os.O_CREAT | os.O_NONBLOCK, 0o600)
    samplers: list[stall_dump.LoopStallDiagnostics] = []
    try:
        owner = stall_dump.LoopStallDiagnostics(fd, 30)
        samplers.append(owner)
        assert owner._ready.wait(THREAD_GUARD)
        assert owner._startup_finished.wait(THREAD_GUARD)
        other = stall_dump.LoopStallDiagnostics(fd, 30)
        samplers.append(other)
        assert other._finished.wait(THREAD_GUARD)
        assert not other._ready.is_set()
        assert other._process is None
        assert other._thread is None
        assert stall_dump.DIAGNOSTIC_FAILURES == failures + 1
        assert len(procs) == 1 and procs[0].poll() is None and procs[0].ended_by == []
        assert stall_dump._owner is owner
        assert not owner._stopped.is_set()
        assert not owner._finished.is_set()

        clock[0] = 101.0
        owner.beat()
        assert owner._last_tick == (b"T", 101.0)
        clock[0] = 106.0
        stop = _ScriptedStop(lambda _: True)
        if owner._stopped.is_set():
            stop.set()
        owner._stopped = stop  # type: ignore[assignment]
        assert [pulse.is_alive() for pulse in pulses] == [True], "the pulse was not started"
        with _refusing_waits(monkeypatch):
            pulses[0].run()
        stop.check()
        assert owner._finished.is_set()
        assert procs[0].waited == 1 and procs[0].ended_by == []
        procs[0].check()
        logs = dump.read_text()
        assert "serve.loop_stall_sample threshold_seconds=5 " in logs, logs
        assert "Current thread" in logs
    finally:
        for sampler in samplers:
            sampler.stop()
        for pulse in pulses:
            pulse.end(monkeypatch)
        os.close(fd)


def test_stall_sampler_installs_no_signal_handler(tmp_path: Path) -> None:
    # faulthandler's own signal handler reads every thread's frames without the
    # GIL, which can fault while those threads run. A sampler that registered
    # one would also take the signal away from the handler installed here.
    code = r'''
import math
import os
import signal
import sys
import time
from types import SimpleNamespace
from trusted_router import stall_dump
frozen = float(math.floor(time.monotonic()) + 1_000_000)
stall_dump.time = SimpleNamespace(monotonic=lambda: frozen)
received = []
wake_r, wake_w = os.pipe()
os.set_blocking(wake_w, False)
def handle(signum, frame):
    received.append(signum)
    os.write(wake_w, b"1")
for signum in (signal.SIGUSR1, signal.SIGUSR2):
    signal.signal(signum, handle)
fd = os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT | os.O_NONBLOCK, 0o600)
diagnostics = stall_dump.LoopStallDiagnostics(fd, 30)
assert diagnostics._ready.wait(120)
for signum in (signal.SIGUSR1, signal.SIGUSR2):
    assert signal.getsignal(signum) is handle
for signum in (signal.SIGUSR1, signal.SIGUSR2):
    os.kill(os.getpid(), signum)
got = 0
while got < 2:
    chunk = os.read(wake_r, 2 - got)
    assert chunk
    got += len(chunk)
for signum in (signal.SIGUSR1, signal.SIGUSR2):
    assert signal.getsignal(signum) is handle
diagnostics.stop()
assert diagnostics._finished.wait(120)
os.close(fd)
os.close(wake_r)
os.close(wake_w)
assert sorted(received) == sorted([signal.SIGUSR1, signal.SIGUSR2]), received
'''
    dump = tmp_path / "signal-dump"
    result = subprocess.run(  # noqa: S603 - fixed signal disposition probe
        [sys.executable, "-c", code, str(dump)], cwd=ROOT, env=_child_env(),
        capture_output=True, text=True, timeout=GUARD,
    )
    assert result.returncode == 0, result.stderr
    assert "most recent call first" not in dump.read_text()


def test_stall_samples_cannot_crash_a_process_whose_threads_are_running(tmp_path: Path) -> None:
    # The failure this guards: a sample taken just as a stall ended, with other
    # threads running Python, ended the process with SIGSEGV. Each thread here
    # recurses past one 16 KiB frame-stack chunk, so it keeps freeing the memory
    # a reader without the GIL would be walking. Drive the sampling thread for
    # exactly 50 samples across fresh stalls without racing the wall clock.
    code = r'''
import math
import os
import sys
import threading
import time
from types import SimpleNamespace
from trusted_router import stall_dump

target_samples = 50
sys.setswitchinterval(0.0005)
fd = os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NONBLOCK, 0o600)

stop_busy = threading.Event()
all_busy = threading.Event()
first_sample = threading.Event()
ready_lock = threading.Lock()
ready_count = [0]

def recurse(depth, on_bottom):
    a = 1
    b = 2
    c = 3
    if depth > 0:
        return recurse(depth - 1, on_bottom)
    if on_bottom is not None:
        on_bottom()
    return a + b + c

def busy(holds):
    def mark_ready():
        with ready_lock:
            ready_count[0] += 1
            if ready_count[0] == 3:
                all_busy.set()
        if holds:  # One stays inside the recursion for the first sample to find.
            assert first_sample.wait(120)
    recurse(150, mark_ready)
    while not stop_busy.is_set():
        recurse(150, None)

for holds in (True, False, False):
    threading.Thread(target=busy, args=(holds,), daemon=True).start()

clock = [float(math.floor(time.monotonic()) + 1_000_000)]
stall_dump.time = SimpleNamespace(monotonic=lambda: clock[0])
samples = [0]
orig_sample = stall_dump.LoopStallDiagnostics._sample

def counted_sample(self, *args):
    orig_sample(self, *args)
    samples[0] += 1
    first_sample.set()

class DrivenStop:
    def __init__(self, diag):
        self._diag = diag
        self._event = threading.Event()

    def is_set(self):
        return self._event.is_set()

    def set(self):
        self._event.set()

    def wait(self, timeout=None):
        if samples[0] >= target_samples:
            self._event.set()
            return True
        clock[0] += timeout
        if clock[0] - self._diag._last_tick[1] > 15.0:
            self._diag.beat()
            clock[0] += 5.0
        return self._event.is_set()

orig_pulse = stall_dump.LoopStallDiagnostics._pulse

def driven_pulse(self, pulse_fd):
    assert all_busy.wait(120)
    self._stopped = DrivenStop(self)
    return orig_pulse(self, pulse_fd)

stall_dump.LoopStallDiagnostics._sample = counted_sample
stall_dump.LoopStallDiagnostics._pulse = driven_pulse

diagnostics = stall_dump.LoopStallDiagnostics(fd, 30)
assert diagnostics._ready.wait(120)
assert diagnostics._finished.wait(120)
stop_busy.set()
os.close(fd)
'''
    dump = tmp_path / "stress-stacks.log"
    process = subprocess.run(  # noqa: S603 - fixed isolated stress scenario
        [sys.executable, "-c", code, str(dump)], cwd=ROOT, env=_child_env(),
        capture_output=True, text=True, timeout=GUARD,
    )
    died = signal.Signals(-process.returncode).name if process.returncode < 0 else ""
    assert process.returncode == 0, f"sampled process ended: {died or process.returncode} {process.stderr}"
    logs = dump.read_text(errors="replace")
    assert logs.count("serve.loop_stall_sample ") == 50, logs[-2000:]
    assert logs.count("Current thread") == 50, logs[-2000:]
    assert "in recurse" in logs


_LIVENESS_SERVER = r'''
import socket
import sys
import threading

import sentry_sdk
from sentry_sdk.transport import HttpTransport
from trusted_router import sentry_config, serve
from trusted_router.config import Settings
from trusted_router.main import create_app

server_ref = [None]
worker_missing = [False]

# Retain the real integrations, sampling, transport queue and worker. Replace
# only final envelope delivery so this regression cannot contact the network.
def delivered(self, envelope):
    if threading.current_thread() is not self._worker._thread:
        print("LIVENESS_WRONG_THREAD", flush=True)
        worker_missing[0] = True
        if server_ref[0] is not None:
            server_ref[0].should_exit = True
        return
    print("LIVENESS_ENVELOPE", flush=True)

orig_capture = HttpTransport.capture_envelope

def checked_capture(self, envelope):
    orig_capture(self, envelope)
    if not self._worker.is_alive and (server_ref[0] is None or not server_ref[0].should_exit):
        print("LIVENESS_WORKER_NOT_STARTED", flush=True)
        worker_missing[0] = True
        if server_ref[0] is not None:
            server_ref[0].should_exit = True

HttpTransport._send_envelope = delivered
HttpTransport.capture_envelope = checked_capture
# Test environment disables unrelated background IO. Bypass only the pytest
# suppression hook so the production init_sentry setup runs.
sentry_config._running_under_pytest = lambda settings: False
app = create_app(Settings(
    environment="test", service_surface="internal", storage_backend="memory",
    sentry_dsn="https://public@example.invalid/1", sentry_traces_sample_rate=1.0,
), init_observability=True)
client = sentry_sdk.get_client()
assert client.is_active()
assert {"fastapi", "starlette", "logging"} <= client.integrations.keys()
print("LIVENESS_SENTRY_ACTIVE", flush=True)

class Server(serve.DrainingServer):
    async def startup(self, sockets=None):
        await super().startup(sockets=sockets)
        print("listening", flush=True)

    async def on_tick(self, counter):
        if worker_missing[0]:
            self.should_exit = True
            return True
        return await super().on_tick(counter)

config = serve.build_config({})
config.app = app
assert config.access_log  # Include synchronous uvicorn access logging.
server = Server(config, drain_seconds=0, stall_seconds=3600.0)
server_ref[0] = server
server.run(sockets=[socket.socket(fileno=int(sys.argv[1]))])
if server._stall_diagnostics is not None:
    server._stall_diagnostics._finished.wait(120)
'''


@pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX signals and inherited listener")
def test_served_app_initializes_sentry_worker_and_access_log(tmp_path: Path) -> None:
    env = {
        key: value for key, value in os.environ.items()
        if not key.startswith(("TR_", "UVICORN_", "AXIOM_", "SENTRY_"))
        and key not in {"PYTEST_CURRENT_TEST", "WEB_CONCURRENCY", "FORWARDED_ALLOW_IPS"}
    }
    env.update({
        "PYTHONPATH": str(ROOT / "src"),
        "TR_STORAGE_BACKEND": "memory",
        "TR_ENVIRONMENT": "test",
        "TR_SYNTHETIC_SCHEDULER_INTERVAL_SECONDS": "0",
        "TR_ACTIVATION_REMINDER_INTERVAL_SECONDS": "0",
        "TR_REMEDIATOR_IN_PROCESS_ENABLED": "false",
        "TR_SETTLE_OUTBOX_ENABLED": "false",
        "TR_FEDERATION_DEFERRED_SETTLEMENT_ENABLED": "false",
    })
    with socket.socket() as listener:
        try:
            listener.bind(("127.0.0.1", 0))
        except OSError as exc:
            if exc.errno in {errno.EACCES, errno.EPERM}:
                pytest.skip(f"local port binding is not permitted: {exc}")
            raise
        port = listener.getsockname()[1]
        process = subprocess.Popen(  # noqa: S603 - fixed local regression program
            [sys.executable, "-c", _LIVENESS_SERVER, str(listener.fileno())],
            cwd=tmp_path, env=env, pass_fds=(listener.fileno(),),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        assert process.stdout is not None
        reader = _LineReader(process.stdout)
        try:
            reader.read_next("LIVENESS_SENTRY_ACTIVE", process)
            reader.read_next("listening", process)
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=GUARD)
            try:
                connection.request("GET", "/health", headers={"Connection": "close"})
                response = connection.getresponse()
                body = response.read()
                assert response.status == 200, (response.status, body, reader.text())
                assert isinstance(json.loads(body), dict), body
            finally:
                connection.close()
            reader.read_any("LIVENESS_ENVELOPE", process)
            reader.read_any('"GET /health HTTP/1.1" 200', process)
            process.send_signal(signal.SIGTERM)
            logs = reader.read_all()
            process.wait(timeout=GUARD)
            assert process.returncode in {0, -signal.SIGTERM}, logs
            assert "LIVENESS_WRONG_THREAD" not in logs, logs
            assert "LIVENESS_WORKER_NOT_STARTED" not in logs, logs
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=GUARD)
            process.stdout.close()
