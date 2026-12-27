"""Tests for the long-lived Pool round worker service."""

from __future__ import annotations

import ast
import http.client
import json
import logging
import os
import re
import signal
import subprocess
import sys
import threading
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import psycopg
import pytest
from psycopg import sql

import trusted_router.token_auction.book as book_mod
import trusted_router.token_auction.fence_cli as fence_cli
import trusted_router.token_auction.round_worker as round_worker
import trusted_router.token_auction.service as service_mod
import trusted_router.token_auction.tick_cli as tick_cli
from tests.patience import HANG
from trusted_router.config import Settings
from trusted_router.storage import _STORE_PROXY, InMemoryStore, configure_store
from trusted_router.synthetic import fleet as fleet_mod
from trusted_router.token_auction.fence import BookFence, FenceOutcome, FenceReport
from trusted_router.token_auction.service import (
    AuctionService,
    GradeRoundReport,
    LedgerDrainReport,
    RoundOutcome,
    RoundRefusedReason,
    SweepReport,
    TickReport,
    build_auction_service,
)
from trusted_router.typed_balance import live_credit_summary

# Pool's money path with made-up sellers: see pool_sells_any_model in tests/conftest.py.
pytestmark = pytest.mark.usefixtures("pool_sells_any_model")

# Only stops a child process that hangs. No test's answer depends on it.
HANG_GUARD_SECONDS = 120.0

# For a child that a signal ends. Its stop event waits until the event is set, whatever
# the timeout. A signal that finds the main thread inside Event.wait, holding the event's
# lock, cannot set the event, and in production the watchdog then ends the process
# (round_worker). So this wait holds no lock, and the child has no watchdog, which would
# also end a child that is only slow.
_SIGNALLED_CHILD = """
import threading, time

class _Stop(threading.Event):
    def wait(self, timeout=None):
        print("WAITS", flush=True)
        while not self.is_set():
            time.sleep(0.01)
        return True

class _NoWatchdog:
    def arm(self, seconds):
        pass
    def close(self):
        pass
"""


class _NullHealthServer:
    """In-process health server double recording status changes and close calls."""

    def __init__(self) -> None:
        self.statuses: list[str] = []
        self.closed = False
        self.close_calls = 0

    def set_status(self, status: str) -> None:
        self.statuses.append(status)

    def close(self) -> None:
        self.close_calls += 1
        self.closed = True


class _RecordingWatchdog:
    """In-process watchdog double recording arm durations and close calls."""

    def __init__(self) -> None:
        self.armed: list[float] = []
        self.close_calls = 0

    def arm(self, seconds: float) -> None:
        self.armed.append(seconds)

    def close(self) -> None:
        self.close_calls += 1


class _FakeStopEvent:
    """Deterministic stop event whose ``wait`` advances a fake wall clock."""

    def __init__(
        self,
        clock_box: list[datetime],
        *,
        on_wait: Callable[[float], float | None] | None = None,
    ) -> None:
        self._clock_box = clock_box
        self._on_wait = on_wait
        self._is_set = False
        self.waits: list[float] = []

    def is_set(self) -> bool:
        return self._is_set

    def set(self) -> None:
        self._is_set = True

    def wait(self, timeout: float | None = None) -> bool:
        if self._is_set:
            return True
        if timeout is None:
            self._is_set = True
            return True
        self.waits.append(timeout)
        advance = timeout
        if self._on_wait is not None:
            override = self._on_wait(timeout)
            if override is not None:
                advance = override
        if not self._is_set:
            self._clock_box[0] = self._clock_box[0] + timedelta(seconds=advance)
        return self._is_set


class _ForbiddenCalls:
    """Callable double that fails immediately when reached."""

    def __init__(self, message: str) -> None:
        self.message = message
        self.calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def __call__(self, *args: object, **kwargs: object) -> Any:
        self.calls.append((args, kwargs))
        raise AssertionError(self.message)


def _sample_report(
    *,
    fence: FenceReport | None = None,
    all_failed: bool = False,
) -> TickReport:
    if fence is None:
        fence = FenceReport(outcome=FenceOutcome.OPEN, book_mark=1, ledger_mark=1)
    if fence.outcome is FenceOutcome.PAUSED:
        return TickReport(
            rounds=(),
            sweep=SweepReport(
                lapsed_grants=0,
                calls=0,
                more_remain=False,
                budget_exhausted=False,
                error_type=None,
                duration_ms=0,
            ),
            ledger=LedgerDrainReport(
                applied=0,
                refused=0,
                failed=0,
                calls=0,
                reached_end=False,
                budget_exhausted=False,
                error_type=None,
                duration_ms=0,
            ),
            error_count=0,
            rounds_duration_ms=0,
            duration_ms=1,
            book_id="0123456789ab",
            fence=fence,
            resting=(),
        )
    if all_failed or fence.outcome in (FenceOutcome.STOPPED, FenceOutcome.UNVERIFIED):
        err = (
            "BookStopped"
            if fence.outcome is FenceOutcome.STOPPED
            else (fence.error_type or "OperationalError")
        )
        return TickReport(
            rounds=(
                GradeRoundReport(
                    grade="advanced",
                    outcome=RoundOutcome.ERROR,
                    index_level=None,
                    price=None,
                    volume=0,
                    grants=0,
                    expired_orders=0,
                    self_match_blocked=0,
                    refused_reason=None,
                    error_type=err,
                    duration_ms=0,
                ),
            ),
            sweep=SweepReport(
                lapsed_grants=0,
                calls=0,
                more_remain=False,
                budget_exhausted=False,
                error_type=err,
                duration_ms=0,
            ),
            ledger=LedgerDrainReport(
                applied=0,
                refused=0,
                failed=0,
                calls=0,
                reached_end=False,
                budget_exhausted=False,
                error_type=err,
                duration_ms=0,
            ),
            error_count=3,
            rounds_duration_ms=0,
            duration_ms=1,
            book_id="0123456789ab",
            fence=fence,
            resting=(),
        )
    return TickReport(
        rounds=(
            GradeRoundReport(
                grade="advanced",
                outcome=RoundOutcome.NO_TRADE,
                index_level=500_000_000,
                price=None,
                volume=0,
                grants=0,
                expired_orders=0,
                self_match_blocked=0,
                refused_reason=None,
                error_type=None,
                duration_ms=1,
            ),
        ),
        sweep=SweepReport(
            lapsed_grants=0,
            calls=1,
            more_remain=False,
            budget_exhausted=False,
            error_type=None,
            duration_ms=0,
        ),
        ledger=LedgerDrainReport(
            applied=0,
            refused=0,
            failed=0,
            calls=1,
            reached_end=True,
            budget_exhausted=False,
            error_type=None,
            duration_ms=0,
        ),
        error_count=0,
        rounds_duration_ms=1,
        duration_ms=2,
        book_id="0123456789ab",
        fence=fence,
        resting=(),
    )


def _make_cfg(
    dsn: str = "postgresql://user:pw@localhost/auction",
    schema: str = "auction",
    *,
    enabled: bool = True,
    grades: str = "advanced",
) -> Settings:
    return Settings(
        _env_file=None,
        environment="test",
        auction_enabled=enabled,
        auction_database_url=dsn,
        auction_database_schema=schema,
        auction_grades=grades,
        auction_fee_bps=550,
    )


def _cold_subprocess_env(empty_dir: Path) -> dict[str, str]:
    src_dir = Path(__file__).resolve().parents[1] / "src"
    env = {k: v for k, v in os.environ.items() if not k.startswith("TR_")}
    env["HOME"] = str(empty_dir)
    env["PYTEST_CURRENT_TEST"] = "test_token_auction_round_worker::subprocess"
    env["PYTHONPATH"] = str(src_dir)
    return env


def _run_child(
    script: str, empty_dir: Path, *, signal_when: Callable[[Callable[[], str]], None] | None = None,
) -> tuple[int, str, str]:
    """Run the script in a new process and return its exit code, output and errors.

    ``signal_when`` reads the child's lines and returns at the moment to send SIGTERM."""
    empty_dir.mkdir()
    proc = subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", script],
        cwd=str(empty_dir),
        env=_cold_subprocess_env(empty_dir),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    hang_guard = threading.Timer(HANG_GUARD_SECONDS, proc.kill)
    hang_guard.start()
    try:
        if signal_when is not None:
            stdout = proc.stdout
            assert stdout is not None
            signal_when(lambda: stdout.readline().strip())
            proc.send_signal(signal.SIGTERM)
        out, err = proc.communicate()
    finally:
        hang_guard.cancel()
        proc.kill()
        proc.wait()
    return proc.returncode, out, err


def _http_request(port: int, method: str, path: str) -> tuple[int, str, bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=HANG_GUARD_SECONDS)
    try:
        conn.request(method, path)
        resp = conn.getresponse()
        body = resp.read()
        return resp.status, resp.getheader("Content-Type") or "", body
    finally:
        conn.close()


def _http_health(port: int) -> tuple[int, dict[str, Any]]:
    status, ctype, body = _http_request(port, "GET", "/health")
    assert ctype == "application/json"
    return status, json.loads(body)


def _patch_fresh_index(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        service_mod,
        "token_index",
        SimpleNamespace(
            AS_OF_ISO=datetime.now(UTC).date().isoformat(),
            QUOTES={"A": {"value": 500}, "B": {"value": 133}, "C": {"value": 30}},
        ),
    )


def _seed_workspaces(store: InMemoryStore, *, buyer_credits: int = 50_000_000) -> tuple[str, str]:
    buyer_user = store.ensure_user("u-rw-buyer", "rw-buyer@example.com")
    buyer_ws = store.create_workspace(
        str(buyer_user.id), "rw-buyer-ws", trial_credit_microdollars=0
    )
    buyer_id = str(buyer_ws.id)
    assert store.credit_workspace_once(buyer_id, buyer_credits, "seed-rw-buyer") is True

    seller_user = store.ensure_user("u-rw-seller", "rw-seller@example.com")
    seller_ws = store.create_workspace(
        str(seller_user.id), "rw-seller-ws", trial_credit_microdollars=0
    )
    return buyer_id, str(seller_ws.id)


def _balances(store: InMemoryStore, buyer_id: str, seller_id: str) -> dict[str, int]:
    buyer_summary = live_credit_summary(buyer_id, store=store)
    seller_summary = live_credit_summary(seller_id, store=store)
    assert buyer_summary is not None and seller_summary is not None
    return {
        "buyer": int(buyer_summary["available"]),
        "seller": int(seller_summary["available"]),
    }


@pytest.fixture(scope="module")
def pg_dsn() -> str:
    dsn = os.environ.get("TR_CONFORMANCE_POSTGRES_DSN")
    if not dsn:
        pytest.skip("set TR_CONFORMANCE_POSTGRES_DSN to run PostgreSQL round worker tests")
    return dsn


@pytest.fixture(scope="module")
def admin_conn(pg_dsn: str) -> Iterator[psycopg.Connection[Any]]:
    with psycopg.connect(pg_dsn, autocommit=True) as conn:
        yield conn


@pytest.fixture()
def scratch_schema(admin_conn: psycopg.Connection[Any]) -> Iterator[str]:
    schema = f"auction_rw_{uuid.uuid4().hex[:16]}"
    try:
        yield schema
    finally:
        admin_conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))


@pytest.mark.parametrize(
    ("now", "last_minute", "expected_wait", "expected_minute"),
    [
        # Startup (last_minute is None): due at once, or half a second into the minute.
        (
            datetime(2026, 12, 8, 12, 0, 0, 500_000, tzinfo=UTC),
            None,
            0.0,
            datetime(2026, 12, 8, 12, 0, tzinfo=UTC),
        ),
        (
            datetime(2026, 12, 8, 12, 0, 0, 100_000, tzinfo=UTC),
            None,
            0.4,
            datetime(2026, 12, 8, 12, 0, tzinfo=UTC),
        ),
        # Already ran in this minute: wait until next minute + 0.5s.
        (
            datetime(2026, 12, 8, 12, 0, 0, 500_000, tzinfo=UTC),
            datetime(2026, 12, 8, 12, 0, tzinfo=UTC),
            60.0,
            datetime(2026, 12, 8, 12, 0, tzinfo=UTC),
        ),
        (
            datetime(2026, 12, 8, 12, 0, 37, 200_000, tzinfo=UTC),
            datetime(2026, 12, 8, 12, 0, tzinfo=UTC),
            23.3,
            datetime(2026, 12, 8, 12, 0, tzinfo=UTC),
        ),
        (
            datetime(2026, 12, 8, 12, 1, 0, 400_000, tzinfo=UTC),
            datetime(2026, 12, 8, 12, 0, tzinfo=UTC),
            0.1,
            datetime(2026, 12, 8, 12, 1, tzinfo=UTC),
        ),
        # Half a second into the next minute: run at once.
        (
            datetime(2026, 12, 8, 12, 1, 0, 500_000, tzinfo=UTC),
            datetime(2026, 12, 8, 12, 0, tzinfo=UTC),
            0.0,
            datetime(2026, 12, 8, 12, 1, tzinfo=UTC),
        ),
        # Missed several minutes: run once for current minute, do not make up missed ones.
        (
            datetime(2026, 12, 8, 12, 5, 10, 0, tzinfo=UTC),
            datetime(2026, 12, 8, 12, 0, tzinfo=UTC),
            0.0,
            datetime(2026, 12, 8, 12, 5, tzinfo=UTC),
        ),
        # Wall clock jumped backwards to an earlier minute: run immediately.
        (
            datetime(2026, 12, 8, 12, 3, 1, 0, tzinfo=UTC),
            datetime(2026, 12, 8, 12, 5, tzinfo=UTC),
            0.0,
            datetime(2026, 12, 8, 12, 3, tzinfo=UTC),
        ),
    ],
)
def test_next_run_wait_seconds_arithmetic(
    now: datetime,
    last_minute: datetime | None,
    expected_wait: float,
    expected_minute: datetime,
) -> None:
    assert round_worker.START_DELAY_SECONDS == 0.5
    wait, current_minute = round_worker.next_run_wait_seconds(now, last_minute)
    assert wait == pytest.approx(expected_wait)
    assert current_minute == expected_minute
    assert current_minute.tzinfo == UTC


def test_a_process_that_has_not_held_a_round_starts_before_one_that_has() -> None:
    now = datetime(2026, 12, 8, 12, 1, 0, 100_000, tzinfo=UTC)
    last = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    first, _ = round_worker.next_run_wait_seconds(now, last, round_worker.FIRST_START_DELAY_SECONDS)
    later, _ = round_worker.next_run_wait_seconds(now, last)
    assert (first, later) == (pytest.approx(0.15), pytest.approx(0.4))


def test_health_server_endpoints_port_env_and_silent_access_log(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """HealthServer answers 503/200 on GET /health, 404 on other GET paths, and 501 on other methods."""
    assert round_worker.health_port_from_env({}) == 8080
    assert round_worker.health_port_from_env({"PORT": "9123"}) == 9123
    assert round_worker.health_port_from_env({"PORT": "0"}) == 0
    assert round_worker.health_port_from_env({"PORT": "bad"}) == 8080
    assert round_worker.health_port_from_env({"PORT": "70000"}) == 8080

    server = round_worker.HealthServer(host="127.0.0.1", port=0)
    try:
        assert server.port > 0
        status, ctype, body = _http_request(server.port, "GET", "/health")
        assert status == 503
        assert ctype == "application/json"
        assert json.loads(body) == {"status": "starting"}

        server.set_status("ok")
        status_ok, _, body_ok = _http_request(server.port, "GET", "/health")
        assert status_ok == 200
        assert json.loads(body_ok) == {"status": "ok"}

        server.set_status("idle")
        status_idle, _, body_idle = _http_request(server.port, "GET", "/health")
        assert status_idle == 200
        assert json.loads(body_idle) == {"status": "idle"}

        for path in ("/", "/healthz", "/health/extra"):
            code, _, _ = _http_request(server.port, "GET", path)
            assert code == 404, (path, code)

        for method in ("POST", "HEAD", "PUT"):
            code, _, _ = _http_request(server.port, method, "/health")
            assert code == 501, (method, code)
    finally:
        server.close()

    captured = capsys.readouterr()
    assert "GET /health" not in (captured.out + captured.err)
    assert "HTTP/1.1" not in (captured.out + captured.err)


def test_health_503_before_and_during_first_run_then_200_after_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Health answers 503 before and during the first run, then 200 once it succeeds."""
    monkeypatch.setattr(round_worker, "init_sentry", lambda _s: None)
    wall = [datetime(2026, 12, 8, 12, 0, 0, 500_000, tzinfo=UTC)]
    observed: list[tuple[str, int, dict[str, Any]]] = []
    server_box: list[round_worker.HealthServer] = []

    def _make_health() -> round_worker.HealthServer:
        srv = round_worker.HealthServer(host="127.0.0.1", port=0)
        server_box.append(srv)
        return srv

    class _Service:
        def tick(self, *, budget_seconds: float = 40.0, clock: Any = None) -> TickReport:
            _ = (budget_seconds, clock)
            code, payload = _http_health(server_box[0].port)
            observed.append(("during_run_1", code, payload))
            wall[0] = wall[0] + timedelta(seconds=0.1)
            return _sample_report()

        def close(self) -> None:
            return None

    def _service_factory(_s: Settings, *, store: Any) -> _Service:
        _ = store
        code, payload = _http_health(server_box[0].port)
        observed.append(("before_run_1", code, payload))
        return _Service()

    def _on_wait(_timeout: float) -> float | None:
        code, payload = _http_health(server_box[0].port)
        observed.append(("after_run_1", code, payload))
        stop.set()
        return None

    stop = _FakeStopEvent(wall, on_wait=_on_wait)
    rc = round_worker.main(
        settings=_make_cfg(),
        store=InMemoryStore(),
        service_factory=_service_factory,
        now=lambda: wall[0],
        stop_event=stop,
        watchdog=_RecordingWatchdog(),
        health_server_factory=_make_health,
        heartbeat=lambda *_a, **_k: None,
        pending_pauses=lambda *_a, **_k: 0,
        sender_available=lambda _s: False,
    )
    assert rc == 0
    assert observed == [
        ("before_run_1", 503, {"status": "starting"}),
        ("during_run_1", 503, {"status": "starting"}),
        ("after_run_1", 200, {"status": "ok"}),
    ]


def test_health_503_after_failed_first_run_then_200_after_second(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Health stays 503 after a failed first run and turns 200 after the second succeeds."""
    monkeypatch.setattr(round_worker, "init_sentry", lambda _s: None)
    wall = [datetime(2026, 12, 8, 12, 0, 0, 500_000, tzinfo=UTC)]
    server = round_worker.HealthServer(host="127.0.0.1", port=0)
    plan = [_sample_report(all_failed=True), _sample_report()]
    observed: list[tuple[str, int, dict[str, Any]]] = []
    waits_seen = 0

    class _Service:
        def tick(self, *, budget_seconds: float = 40.0, clock: Any = None) -> TickReport:
            _ = (budget_seconds, clock)
            wall[0] = wall[0] + timedelta(seconds=0.1)
            return plan.pop(0)

        def close(self) -> None:
            return None

    def _on_wait(_timeout: float) -> float | None:
        nonlocal waits_seen
        waits_seen += 1
        code, payload = _http_health(server.port)
        observed.append((f"after_run_{waits_seen}", code, payload))
        if waits_seen == 2:
            stop.set()
        return None

    stop = _FakeStopEvent(wall, on_wait=_on_wait)
    rc = round_worker.main(
        settings=_make_cfg(),
        service=_Service(),
        now=lambda: wall[0],
        stop_event=stop,
        watchdog=_RecordingWatchdog(),
        health_server=server,
        heartbeat=lambda *_a, **_k: None,
        pending_pauses=lambda *_a, **_k: 0,
        sender_available=lambda _s: False,
    )
    assert rc == 0
    assert observed == [
        ("after_run_1", 503, {"status": "starting"}),
        ("after_run_2", 200, {"status": "ok"}),
    ]


def test_health_stays_200_after_later_failed_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Once ready, health remains 200 even if a subsequent run fails."""
    monkeypatch.setattr(round_worker, "init_sentry", lambda _s: None)
    wall = [datetime(2026, 12, 8, 12, 0, 0, 500_000, tzinfo=UTC)]
    server = round_worker.HealthServer(host="127.0.0.1", port=0)
    plan = [_sample_report(), _sample_report(all_failed=True)]
    observed: list[tuple[str, int, dict[str, Any]]] = []
    waits_seen = 0

    class _Service:
        def tick(self, *, budget_seconds: float = 40.0, clock: Any = None) -> TickReport:
            _ = (budget_seconds, clock)
            wall[0] = wall[0] + timedelta(seconds=0.1)
            return plan.pop(0)

        def close(self) -> None:
            return None

    def _on_wait(_timeout: float) -> float | None:
        nonlocal waits_seen
        waits_seen += 1
        code, payload = _http_health(server.port)
        observed.append((f"after_run_{waits_seen}", code, payload))
        if waits_seen == 2:
            stop.set()
        return None

    stop = _FakeStopEvent(wall, on_wait=_on_wait)
    rc = round_worker.main(
        settings=_make_cfg(),
        service=_Service(),
        now=lambda: wall[0],
        stop_event=stop,
        watchdog=_RecordingWatchdog(),
        health_server=server,
        heartbeat=lambda *_a, **_k: None,
        pending_pauses=lambda *_a, **_k: 0,
        sender_available=lambda _s: False,
    )
    assert rc == 0
    assert observed == [
        ("after_run_1", 200, {"status": "ok"}),
        ("after_run_2", 200, {"status": "ok"}),
    ]


@pytest.mark.parametrize("outcome", [FenceOutcome.PAUSED, FenceOutcome.STOPPED])
def test_health_200_after_first_run_paused_or_stopped(
    monkeypatch: pytest.MonkeyPatch,
    outcome: FenceOutcome,
) -> None:
    """A first run that finds the book paused or stopped makes health answer 200."""
    monkeypatch.setattr(round_worker, "init_sentry", lambda _s: None)
    wall = [datetime(2026, 12, 8, 12, 0, 0, 500_000, tzinfo=UTC)]
    server = round_worker.HealthServer(host="127.0.0.1", port=0)
    fence = (
        FenceReport(outcome=FenceOutcome.PAUSED, ledger_mark=1)
        if outcome is FenceOutcome.PAUSED
        else FenceReport(
            outcome=FenceOutcome.STOPPED,
            book_mark=1,
            ledger_mark=2,
            stop_reason="operator",
        )
    )
    observed: list[tuple[str, int, dict[str, Any]]] = []

    class _Service:
        def tick(self, *, budget_seconds: float = 40.0, clock: Any = None) -> TickReport:
            _ = (budget_seconds, clock)
            code, payload = _http_health(server.port)
            observed.append(("during_run_1", code, payload))
            wall[0] = wall[0] + timedelta(seconds=0.1)
            return _sample_report(fence=fence)

        def close(self) -> None:
            return None

    def _on_wait(_timeout: float) -> float | None:
        code, payload = _http_health(server.port)
        observed.append(("after_run_1", code, payload))
        stop.set()
        return None

    stop = _FakeStopEvent(wall, on_wait=_on_wait)
    rc = round_worker.main(
        settings=_make_cfg(),
        service=_Service(),
        now=lambda: wall[0],
        stop_event=stop,
        watchdog=_RecordingWatchdog(),
        health_server=server,
        heartbeat=lambda *_a, **_k: None,
        pending_pauses=lambda *_a, **_k: 0,
        sender_available=lambda _s: False,
    )
    assert rc == 0
    assert observed == [
        ("during_run_1", 503, {"status": "starting"}),
        ("after_run_1", 200, {"status": "ok"}),
    ]


_ROUND_ERROR = (RoundOutcome.ERROR, None)
_ROUND_CONFLICT = (RoundOutcome.REFUSED, RoundRefusedReason.CONFLICT)
_ROUND_BOOK_REFUSED = (RoundOutcome.REFUSED, RoundRefusedReason.BOOK_REFUSED)


@pytest.mark.parametrize(
    ("rounds", "expected"),
    [
        ((_ROUND_ERROR, _ROUND_ERROR), "failed"),
        ((_ROUND_CONFLICT, _ROUND_CONFLICT), "failed"),
        ((_ROUND_BOOK_REFUSED, _ROUND_ERROR), "failed"),
        (((RoundOutcome.CLEARED, None), _ROUND_ERROR), "held"),
        (((RoundOutcome.NO_TRADE, None), _ROUND_CONFLICT), "held"),
        (((RoundOutcome.HALTED, RoundRefusedReason.HALTED), _ROUND_ERROR), "held"),
        # Another process, such as the revision to be replaced, held it first.
        (((RoundOutcome.REFUSED, RoundRefusedReason.TOO_SOON), _ROUND_ERROR), "held elsewhere"),
    ],
)
def test_the_rounds_of_a_run_decide_whether_the_worker_is_ready_and_whether_it_gives_up(
    rounds: tuple[tuple[RoundOutcome, RoundRefusedReason | None], ...],
    expected: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The sweep and the drain work every time here, which makes no difference to either."""
    monkeypatch.setattr(round_worker, "init_sentry", lambda _s: None)
    report = TickReport(
        rounds=tuple(
            GradeRoundReport(
                grade, outcome, None, None, 0, 0, 0, 0, refused,
                "OperationalError" if outcome is RoundOutcome.ERROR else None, 1,
            )
            for grade, (outcome, refused) in zip(("advanced", "efficient"), rounds, strict=True)
        ),
        sweep=SweepReport(0, 1, False, False, None, 0),
        ledger=LedgerDrainReport(0, 0, 0, 1, True, False, None, 0),
        error_count=sum(outcome is RoundOutcome.ERROR for outcome, _ in rounds),
        rounds_duration_ms=1,
        duration_ms=2,
        book_id="0123456789ab",
        fence=FenceReport(outcome=FenceOutcome.OPEN, book_mark=1, ledger_mark=1),
        resting=(),
    )
    assert report.all_failed is False

    wall = [datetime(2026, 12, 8, 12, 0, 0, 500_000, tzinfo=UTC)]
    server = round_worker.HealthServer(host="127.0.0.1", port=0)
    observed: list[tuple[int, dict[str, Any]]] = []
    heartbeats: list[str] = []
    runs = round_worker.MAX_FAILED_RUNS
    starting = (503, {"status": "starting"})

    class _Service:
        def tick(self, *, budget_seconds: float = 40.0, clock: Any = None) -> TickReport:
            wall[0] = wall[0] + timedelta(seconds=0.1)
            return report

        def close(self) -> None:
            return None

    def _on_wait(_timeout: float) -> float | None:
        observed.append(_http_health(server.port))
        if expected == "held" or len(observed) > runs:
            stop.set()
        return None

    stop = _FakeStopEvent(wall, on_wait=_on_wait)
    with caplog.at_level(logging.ERROR):
        rc = round_worker.main(
            settings=_make_cfg(grades="advanced,efficient"),
            service=_Service(),
            now=lambda: wall[0],
            stop_event=stop,
            watchdog=_RecordingWatchdog(),
            health_server=server,
            heartbeat=lambda target, *, settings: heartbeats.append(target),
            pending_pauses=lambda *_a, **_k: 0,
            sender_available=lambda _s: False,
        )
    gave_up = any(r.getMessage() == f"auction_rounds.giving_up failed_runs={runs}" for r in caplog.records)
    if expected == "held":
        assert (rc, observed, gave_up) == (0, [(200, {"status": "ok"})], False)
    elif expected == "held elsewhere":
        assert (rc, gave_up) == (0, False)
        assert set(map(str, observed)) == {str(starting)} and len(heartbeats) > runs
    else:
        assert (rc, observed, gave_up) == (1, [starting] * (runs - 1), True)
        # The heartbeat is the run's own and follows the job's rule: some part worked.
        assert len(heartbeats) == runs


@pytest.mark.parametrize("can_hold_a_round", [True, False])
def test_a_new_revision_is_ready_only_once_it_has_held_a_round_before_the_one_it_replaces(
    can_hold_a_round: bool,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The revision being replaced holds each minute's round 0.5 s in; this one starts at 0:40."""
    monkeypatch.setattr(round_worker, "init_sentry", lambda _s: None)
    wall = [datetime(2026, 12, 8, 12, 0, 40, tzinfo=UTC)]
    server = round_worker.HealthServer(host="127.0.0.1", port=0)
    runs: list[tuple[str, RoundOutcome]] = []
    statuses: list[int] = []

    class _Service:
        def tick(self, *, budget_seconds: float = 40.0, clock: Any = None) -> TickReport:
            started = wall[0]
            in_minute = started.second + started.microsecond / 1e6
            # A minute has one round, so whichever of the two comes first decides.
            refused = RoundRefusedReason.TOO_SOON if not statuses or in_minute > 0.5 else None
            if refused is not None:
                outcome = RoundOutcome.REFUSED
            else:
                outcome = RoundOutcome.NO_TRADE if can_hold_a_round else RoundOutcome.ERROR
            runs.append((started.strftime("%M:%S.%f")[:-3], outcome))
            wall[0] = started + timedelta(seconds=0.1)
            return TickReport(
                rounds=(
                    GradeRoundReport("advanced", outcome, None, None, 0, 0, 0, 0, refused, None, 1),
                ),
                sweep=SweepReport(0, 1, False, False, None, 0),
                ledger=LedgerDrainReport(0, 0, 0, 1, True, False, None, 0),
                error_count=int(outcome is RoundOutcome.ERROR),
                rounds_duration_ms=1,
                duration_ms=2,
                book_id="0123456789ab",
                fence=FenceReport(outcome=FenceOutcome.OPEN, book_mark=1, ledger_mark=1),
                resting=(),
            )

        def close(self) -> None:
            return None

    def _on_wait(_timeout: float) -> float | None:
        statuses.append(_http_health(server.port)[0])
        if len(statuses) == 3:
            stop.set()
        return None

    stop = _FakeStopEvent(wall, on_wait=_on_wait)
    with caplog.at_level(logging.ERROR):
        rc = round_worker.main(
            settings=_make_cfg(),
            service=_Service(),
            now=lambda: wall[0],
            stop_event=stop,
            watchdog=_RecordingWatchdog(),
            health_server=server,
            heartbeat=lambda *_a, **_k: None,
            pending_pauses=lambda *_a, **_k: 0,
            sender_available=lambda _s: False,
        )
    assert rc == 0
    if can_hold_a_round:
        assert statuses == [503, 200, 200]
        assert runs == [
            ("00:40.000", RoundOutcome.REFUSED),
            ("01:00.250", RoundOutcome.NO_TRADE),
            ("02:00.500", RoundOutcome.NO_TRADE),
        ]
    else:
        assert statuses == [503, 503, 503]
        assert runs == [
            ("00:40.000", RoundOutcome.REFUSED),
            ("01:00.250", RoundOutcome.ERROR),
            ("02:00.250", RoundOutcome.ERROR),
        ]


def test_health_503_when_settings_fail_never_200(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Health starts before settings; unreadable settings log no secret, never answer 200, and exit 1."""
    order: list[str] = []
    statuses_set: list[str] = []
    observed: list[tuple[int, dict[str, Any]]] = []
    server_box: list[round_worker.HealthServer] = []
    marker = "RW_SETTINGS_SECRET_MARKER"
    forbid_sentry = _ForbiddenCalls("init_sentry must not run when settings fail")
    forbid_store = _ForbiddenCalls("store_factory must not run when settings fail")
    forbid_service = _ForbiddenCalls("service_factory must not run when settings fail")
    monkeypatch.setattr(round_worker, "init_sentry", forbid_sentry)

    def _make_health() -> round_worker.HealthServer:
        order.append("health")
        srv = round_worker.HealthServer(host="127.0.0.1", port=0)
        real_set_status = srv.set_status

        def _record_status(status: str) -> None:
            statuses_set.append(status)
            real_set_status(status)

        srv.set_status = _record_status  # type: ignore[method-assign]
        server_box.append(srv)
        return srv

    def _bad_settings() -> Settings:
        order.append("settings")
        observed.append(_http_health(server_box[0].port))
        raise ValueError(f"bad env {marker}")

    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        rc = round_worker.main(
            settings_factory=_bad_settings,
            health_server_factory=_make_health,
            watchdog=_RecordingWatchdog(),
            store_factory=forbid_store,
            service_factory=forbid_service,
        )
    assert rc == 1
    assert order == ["health", "settings"]
    assert observed == [(503, {"status": "starting"})]
    assert statuses_set == []
    assert any(
        r.levelno == logging.ERROR
        and r.getMessage() == "auction_rounds.settings_error error_type=ValueError"
        for r in caplog.records
    )
    assert marker not in (caplog.text + capsys.readouterr().err)
    assert forbid_sentry.calls == []
    assert forbid_store.calls == []
    assert forbid_service.calls == []


def test_health_idle_200_after_reading_settings(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """With the market off, health turns 200 idle after settings, logs idle once, and arms no watchdog."""
    forbid_sentry = _ForbiddenCalls("init_sentry must not run when disabled")
    forbid_store = _ForbiddenCalls("store_factory must not run when disabled")
    forbid_service = _ForbiddenCalls("service_factory must not run when disabled")
    monkeypatch.setattr(round_worker, "init_sentry", forbid_sentry)

    server = round_worker.HealthServer(host="127.0.0.1", port=0)
    watchdog = _RecordingWatchdog()
    observed: list[tuple[str, int, dict[str, Any]]] = []

    def _load_idle_settings() -> Settings:
        code, payload = _http_health(server.port)
        observed.append(("before_settings", code, payload))
        return _make_cfg(enabled=False)

    class _IdleStop:
        def __init__(self) -> None:
            self._set = False

        def is_set(self) -> bool:
            return self._set

        def set(self) -> None:
            self._set = True

        def wait(self, timeout: float | None = None) -> bool:
            _ = timeout
            code, payload = _http_health(server.port)
            observed.append(("idle_wait", code, payload))
            self._set = True
            return True

    caplog.clear()
    with caplog.at_level(logging.INFO):
        rc = round_worker.main(
            settings_factory=_load_idle_settings,
            health_server=server,
            watchdog=watchdog,
            stop_event=_IdleStop(),  # type: ignore[arg-type]
            store_factory=forbid_store,
            service_factory=forbid_service,
        )
    assert rc == 0
    assert observed == [
        ("before_settings", 503, {"status": "starting"}),
        ("idle_wait", 200, {"status": "idle"}),
    ]
    assert watchdog.armed == []
    idle_logs = [r for r in caplog.records if r.getMessage() == "auction_rounds.idle"]
    assert len(idle_logs) == 1
    assert idle_logs[0].levelno == logging.INFO
    assert forbid_sentry.calls == []
    assert forbid_store.calls == []
    assert forbid_service.calls == []


def test_signal_handler_arms_watchdog_before_setting_stop_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stop signals arm the shutdown watchdog before setting the stop event."""
    monkeypatch.setattr(round_worker, "init_sentry", lambda _s: None)
    wall = [datetime(2026, 12, 8, 12, 0, 0, 500_000, tzinfo=UTC)]
    events: list[str] = []

    class _OrderWatchdog:
        def arm(self, seconds: float) -> None:
            events.append(f"arm:{seconds}")

        def close(self) -> None:
            events.append("close")

    class _OrderStopEvent:
        def __init__(self) -> None:
            self._set = False

        def is_set(self) -> bool:
            return self._set

        def set(self) -> None:
            events.append("set")
            self._set = True

        def wait(self, timeout: float | None = None) -> bool:
            _ = timeout
            events.append("wait")
            signal.raise_signal(signal.SIGTERM)
            signal.raise_signal(signal.SIGTERM)
            return self._set

    class _OnceService:
        def tick(self, *, budget_seconds: float = 40.0, clock: Any = None) -> TickReport:
            _ = (budget_seconds, clock)
            wall[0] = wall[0] + timedelta(seconds=0.1)
            return _sample_report()

        def close(self) -> None:
            return None

    rc = round_worker.main(
        settings=_make_cfg(),
        service=_OnceService(),
        now=lambda: wall[0],
        stop_event=_OrderStopEvent(),  # type: ignore[arg-type]
        watchdog=_OrderWatchdog(),
        health_server=_NullHealthServer(),
        heartbeat=lambda *_a, **_k: None,
        pending_pauses=lambda *_a, **_k: 0,
        sender_available=lambda _s: False,
    )
    assert rc == 0
    after_wait = events[events.index("wait") + 1 :]
    assert after_wait == [f"arm:{round_worker.STOP_LIMIT_SECONDS}", "set", "set", "close"]


def test_sigterm_during_arm_rearms_stop_limit_and_skips_run_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stop signal arriving as the run watchdog arms restores the stop limit and skips run_once."""
    monkeypatch.setattr(round_worker, "init_sentry", lambda _s: None)
    wall = [datetime(2026, 12, 8, 12, 0, 0, 500_000, tzinfo=UTC)]
    built = False
    fired = False
    run_once_calls = 0

    class _RaceWatchdog:
        def __init__(self) -> None:
            self.armed: list[float] = []

        def arm(self, seconds: float) -> None:
            nonlocal fired
            if built and not fired:
                fired = True
                handler = signal.getsignal(signal.SIGTERM)
                assert callable(handler)
                handler(signal.SIGTERM, None)
            self.armed.append(seconds)

        def close(self) -> None:
            return None

    class _IdleService:
        def tick(self, *, budget_seconds: float = 40.0, clock: Any = None) -> TickReport:
            _ = (budget_seconds, clock)
            return _sample_report()

        def close(self) -> None:
            return None

    def _service_factory(_s: Settings, *, store: Any) -> _IdleService:
        nonlocal built
        _ = store
        built = True
        return _IdleService()

    orig_run_once = tick_cli.TickRunner.run_once

    def _spy_run_once(self: tick_cli.TickRunner, **kwargs: Any) -> tuple[int, TickReport | None]:
        nonlocal run_once_calls
        run_once_calls += 1
        return orig_run_once(self, **kwargs)

    monkeypatch.setattr(tick_cli.TickRunner, "run_once", _spy_run_once)
    watchdog = _RaceWatchdog()
    rc = round_worker.main(
        settings=_make_cfg(),
        store=InMemoryStore(),
        service_factory=_service_factory,
        now=lambda: wall[0],
        stop_event=threading.Event(),
        watchdog=watchdog,
        health_server=_NullHealthServer(),
        heartbeat=lambda *_a, **_k: None,
        pending_pauses=lambda *_a, **_k: 0,
        sender_available=lambda _s: False,
    )
    assert rc == 0
    assert fired is True
    assert watchdog.armed[-1] == round_worker.STOP_LIMIT_SECONDS
    assert run_once_calls == 0


def test_slow_build_runs_once_in_minute_build_ended_then_next_minute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 70-second build stays under the watchdog, runs once in the ending minute, then at the next minute."""
    monkeypatch.setattr(round_worker, "init_sentry", lambda _s: None)
    original_store = _STORE_PROXY.target
    fleet_mod.reset_for_tests()
    try:
        configure_store(InMemoryStore())
        wall = [datetime(2026, 12, 8, 12, 0, 0, 500_000, tzinfo=UTC)]
        stop = _FakeStopEvent(wall)
        watchdog = _RecordingWatchdog()
        run_times: list[datetime] = []
        armed_before_build: list[list[float]] = []

        class _SlowBuiltService:
            def tick(self, *, budget_seconds: float = 40.0, clock: Any = None) -> TickReport:
                _ = (budget_seconds, clock)
                run_times.append(wall[0])
                wall[0] = wall[0] + timedelta(seconds=0.2)
                if len(run_times) == 2:
                    stop.set()
                return _sample_report()

            def close(self) -> None:
                return None

        def _slow_store_factory(_s: Settings, **_k: Any) -> InMemoryStore:
            armed_before_build.append(list(watchdog.armed))
            wall[0] = wall[0] + timedelta(seconds=40.0)
            return InMemoryStore()

        def _slow_service_factory(_s: Settings, *, store: Any) -> _SlowBuiltService:
            _ = store
            wall[0] = wall[0] + timedelta(seconds=30.0)
            return _SlowBuiltService()

        rc = round_worker.main(
            settings=_make_cfg(),
            now=lambda: wall[0],
            stop_event=stop,
            watchdog=watchdog,
            health_server=_NullHealthServer(),
            store_factory=_slow_store_factory,
            service_factory=_slow_service_factory,
            heartbeat=lambda *_a, **_k: None,
            pending_pauses=lambda *_a, **_k: 0,
            sender_available=lambda _s: False,
        )
        assert rc == 0
        assert armed_before_build == [[round_worker.RUN_LIMIT_SECONDS]]
        assert run_times == [
            datetime(2026, 12, 8, 12, 1, 10, 500_000, tzinfo=UTC),
            datetime(2026, 12, 8, 12, 2, 0, 500_000, tzinfo=UTC),
        ]
        assert stop.waits == pytest.approx([49.8])
        assert watchdog.armed == pytest.approx([150.0, 150.0, 79.8, 150.0])
    finally:
        fleet_mod.reset_for_tests()
        configure_store(original_store)


def test_failed_build_counts_as_minutes_failed_run_under_watchdog(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A build failure stays under the watchdog, takes that minute, and gives up after five minutes."""
    monkeypatch.setattr(round_worker, "init_sentry", lambda _s: None)
    wall = [datetime(2026, 12, 8, 12, 0, 0, 250_000, tzinfo=UTC)]
    stop = _FakeStopEvent(wall)
    watchdog = _RecordingWatchdog()
    health = _NullHealthServer()
    build_times: list[datetime] = []

    def _failing_service_factory(_s: Settings, *, store: Any) -> Any:
        _ = store
        assert watchdog.armed[-1] == round_worker.RUN_LIMIT_SECONDS
        build_times.append(wall[0])
        wall[0] = wall[0] + timedelta(seconds=0.1)
        raise RuntimeError("build down")

    caplog.clear()
    with caplog.at_level(logging.ERROR):
        rc = round_worker.main(
            settings=_make_cfg(),
            store=InMemoryStore(),
            service_factory=_failing_service_factory,
            now=lambda: wall[0],
            stop_event=stop,
            watchdog=watchdog,
            health_server=health,
            heartbeat=lambda *_a, **_k: None,
            pending_pauses=lambda *_a, **_k: 0,
            sender_available=lambda _s: False,
        )
    assert rc == 1
    assert build_times == [
        datetime(2026, 12, 8, 12, minute, 0, 250_000, tzinfo=UTC) for minute in range(5)
    ]
    assert stop.waits == pytest.approx([59.9, 59.9, 59.9, 59.9])
    assert health.statuses == []
    assert any(r.getMessage() == "auction_rounds.giving_up failed_runs=5" for r in caplog.records)


def test_round_worker_config_errors_and_module_wiring(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Missing database URL and Sentry errors exit 1 cleanly; module entry wiring stays lightweight."""
    watchdog = _RecordingWatchdog()
    forbid_sentry = _ForbiddenCalls("init_sentry must not run when unconfigured")
    forbid_store = _ForbiddenCalls("store_factory must not run when unconfigured")
    forbid_service = _ForbiddenCalls("service_factory must not run when unconfigured")
    monkeypatch.setattr(round_worker, "init_sentry", forbid_sentry)

    # 1. Missing database URL: logs auction_rounds.config_error, exits 1.
    health = _NullHealthServer()
    missing_url_cfg = Settings.model_construct(
        environment="test",
        auction_enabled=True,
        auction_database_url="   ",
    )
    caplog.clear()
    with caplog.at_level(logging.INFO):
        rc_missing = round_worker.main(
            settings=missing_url_cfg,
            health_server=health,
            watchdog=watchdog,
            store_factory=forbid_store,
            service_factory=forbid_service,
        )
    assert rc_missing == 1
    assert health.closed is True
    assert any(
        r.levelno == logging.ERROR
        and r.getMessage() == "auction_rounds.config_error reason=missing_database_url"
        for r in caplog.records
    )

    # 2. init_sentry error: logs auction_rounds.failed without exception text, exits 1.
    sentry_marker = "RW_SENTRY_SECRET_MARKER"
    monkeypatch.setattr(
        round_worker,
        "init_sentry",
        lambda _s: (_ for _ in ()).throw(RuntimeError(f"sentry boom {sentry_marker}")),
    )
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        rc_sentry = round_worker.main(
            settings=_make_cfg(),
            health_server=_NullHealthServer(),
            watchdog=watchdog,
            store_factory=forbid_store,
            service_factory=forbid_service,
        )
    assert rc_sentry == 1
    assert any(
        r.levelno == logging.ERROR
        and re.fullmatch(
            r"auction_rounds\.failed error_type=RuntimeError where=[^:\s]+:[^:\s]+:\d+",
            r.getMessage(),
        )
        for r in caplog.records
    )
    assert sentry_marker not in (caplog.text + capsys.readouterr().err)
    assert forbid_store.calls == []
    assert forbid_service.calls == []

    # 3. Entry block uses run_job(main, ...) with waits fitting inside 10s, and no FastAPI/uvicorn.
    source = Path(round_worker.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported_modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported_modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_modules.add(node.module)
    for forbidden in ("fastapi", "uvicorn", "trusted_router.main"):
        assert not any(
            mod == forbidden or mod.startswith(f"{forbidden}.") for mod in imported_modules
        )
    main_ifs = [
        node
        for node in tree.body
        if isinstance(node, ast.If)
        and isinstance(node.test, ast.Compare)
        and isinstance(node.test.left, ast.Name)
        and node.test.left.id == "__name__"
        and len(node.test.comparators) == 1
        and isinstance(node.test.comparators[0], ast.Constant)
        and node.test.comparators[0].value == "__main__"
    ]
    assert len(main_ifs) == 1
    run_job_calls = [
        call
        for call in ast.walk(main_ifs[0])
        if isinstance(call, ast.Call)
        and isinstance(call.func, ast.Name)
        and call.func.id == "run_job"
        and len(call.args) == 1
        and isinstance(call.args[0], ast.Name)
        and call.args[0].id == "main"
    ]
    assert len(run_job_calls) == 1
    assert {kw.arg: ast.unparse(kw.value) for kw in run_job_calls[0].keywords} == {
        "join_seconds": "EXIT_JOIN_SECONDS",
        "exit_handler_seconds": "EXIT_HANDLER_SECONDS",
    }
    assert (
        round_worker.STOP_LIMIT_SECONDS
        + round_worker.EXIT_JOIN_SECONDS
        + round_worker.EXIT_HANDLER_SECONDS
        < 10.0
    )


def test_round_worker_fake_clock_schedule_slow_run_mid_minute_early_wake_and_rollback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Loop schedules at :00.5, handles a 75s run, a :37 start, early wakeups, and clock rollback."""
    monkeypatch.setattr(round_worker, "init_sentry", lambda _s: None)
    cfg = _make_cfg()

    # (a) Regular runs at :00.5 with a simulated early wakeup on the first wait.
    wall = [datetime(2026, 12, 8, 12, 0, 0, 500_000, tzinfo=UTC)]
    run_times: list[datetime] = []
    early_done = [False]

    def _on_wait_a(timeout: float) -> float | None:
        if not early_done[0] and timeout > 1.0:
            early_done[0] = True
            return timeout - 0.25  # Wake 0.25s early; loop must wait the remaining 0.25s.
        return None

    stop_a = _FakeStopEvent(wall, on_wait=_on_wait_a)
    watchdog_a = _RecordingWatchdog()

    class _ClockedService:
        def __init__(self, durations: list[float], *, rollback_after: tuple[int, datetime] | None = None) -> None:
            self._durations = list(durations)
            self._rollback_after = rollback_after
            self.closed = False

        def tick(self, *, budget_seconds: float = 40.0, clock: Any = None) -> TickReport:
            _ = clock
            assert budget_seconds == tick_cli.DEFAULT_BUDGET_SECONDS
            run_times.append(wall[0])
            dur = self._durations.pop(0)
            wall[0] = wall[0] + timedelta(seconds=dur)
            if self._rollback_after is not None and len(run_times) == self._rollback_after[0]:
                wall[0] = self._rollback_after[1]
            if not self._durations:
                stop_a.set()
            return _sample_report()

        def close(self) -> None:
            self.closed = True

    svc_a = _ClockedService([0.2, 0.2, 0.2])
    rc_a = round_worker.main(
        settings=cfg,
        service=svc_a,
        now=lambda: wall[0],
        stop_event=stop_a,
        watchdog=watchdog_a,
        health_server=_NullHealthServer(),
        heartbeat=lambda *_a, **_k: None,
        pending_pauses=lambda *_a, **_k: 0,
        sender_available=lambda _s: False,
    )
    assert rc_a == 0
    assert svc_a.closed is True
    assert run_times == [
        datetime(2026, 12, 8, 12, 0, 0, 500_000, tzinfo=UTC),
        datetime(2026, 12, 8, 12, 1, 0, 500_000, tzinfo=UTC),
        datetime(2026, 12, 8, 12, 2, 0, 500_000, tzinfo=UTC),
    ]
    assert stop_a.waits == pytest.approx([59.8, 0.25, 59.8])
    assert watchdog_a.armed == pytest.approx([150.0, 150.0, 89.8, 30.25, 150.0, 89.8, 150.0])

    # (b) Run taking 75s is followed immediately by one run for the minute it ended in, then :02:00.5.
    wall = [datetime(2026, 12, 8, 12, 0, 0, 500_000, tzinfo=UTC)]
    run_times.clear()
    stop_b = _FakeStopEvent(wall)
    stop_a = stop_b
    svc_b = _ClockedService([75.0, 0.2, 0.2])
    assert (
        round_worker.main(
            settings=cfg,
            service=svc_b,
            now=lambda: wall[0],
            stop_event=stop_b,
            watchdog=_RecordingWatchdog(),
            health_server=_NullHealthServer(),
            heartbeat=lambda *_a, **_k: None,
            pending_pauses=lambda *_a, **_k: 0,
            sender_available=lambda _s: False,
        )
        == 0
    )
    assert run_times == [
        datetime(2026, 12, 8, 12, 0, 0, 500_000, tzinfo=UTC),
        datetime(2026, 12, 8, 12, 1, 15, 500_000, tzinfo=UTC),
        datetime(2026, 12, 8, 12, 2, 0, 500_000, tzinfo=UTC),
    ]
    assert stop_b.waits == pytest.approx([44.8])

    # (c) Start at second 37 runs immediately, then waits until the next minute's :00.5.
    wall = [datetime(2026, 12, 8, 12, 0, 37, 0, tzinfo=UTC)]
    run_times.clear()
    stop_c = _FakeStopEvent(wall)
    stop_a = stop_c
    svc_c = _ClockedService([0.2, 0.2])
    assert (
        round_worker.main(
            settings=cfg,
            service=svc_c,
            now=lambda: wall[0],
            stop_event=stop_c,
            watchdog=_RecordingWatchdog(),
            health_server=_NullHealthServer(),
            heartbeat=lambda *_a, **_k: None,
            pending_pauses=lambda *_a, **_k: 0,
            sender_available=lambda _s: False,
        )
        == 0
    )
    assert run_times == [
        datetime(2026, 12, 8, 12, 0, 37, 0, tzinfo=UTC),
        datetime(2026, 12, 8, 12, 1, 0, 500_000, tzinfo=UTC),
    ]
    assert stop_c.waits == pytest.approx([23.3])

    # (d) Wall clock set backwards runs at once and keeps looping on the new clock.
    wall = [datetime(2026, 12, 8, 12, 5, 0, 500_000, tzinfo=UTC)]
    run_times.clear()
    stop_d = _FakeStopEvent(wall)
    stop_a = stop_d
    svc_d = _ClockedService(
        [0.5, 0.2, 0.2],
        rollback_after=(1, datetime(2026, 12, 8, 12, 3, 1, 0, tzinfo=UTC)),
    )
    assert (
        round_worker.main(
            settings=cfg,
            service=svc_d,
            now=lambda: wall[0],
            stop_event=stop_d,
            watchdog=_RecordingWatchdog(),
            health_server=_NullHealthServer(),
            heartbeat=lambda *_a, **_k: None,
            pending_pauses=lambda *_a, **_k: 0,
            sender_available=lambda _s: False,
        )
        == 0
    )
    assert run_times == [
        datetime(2026, 12, 8, 12, 5, 0, 500_000, tzinfo=UTC),
        datetime(2026, 12, 8, 12, 3, 1, 0, tzinfo=UTC),
        datetime(2026, 12, 8, 12, 4, 0, 500_000, tzinfo=UTC),
    ]
    assert stop_d.waits == pytest.approx([59.3])


def test_round_worker_builds_once_and_rebuilds_after_store_or_service_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Store and service are reused across runs, but rebuilt on the next minute after open failure."""
    monkeypatch.setattr(round_worker, "init_sentry", lambda _s: None)
    original_store = _STORE_PROXY.target
    fleet_mod.reset_for_tests()
    try:
        configure_store(InMemoryStore())
        cfg = _make_cfg()

        # 1. Built once over 4 runs and closed once at shutdown.
        wall = [datetime(2026, 12, 8, 12, 0, 0, 500_000, tzinfo=UTC)]
        stop1 = _FakeStopEvent(wall)
        store_builds = 0
        service_builds = 0
        store_closes = 0
        service_closes = 0
        ticks = 0

        class _TrackedStore(InMemoryStore):
            def close(self) -> None:
                nonlocal store_closes
                store_closes += 1

        class _TrackedService:
            def __init__(self, target_ticks: int, *, fail: bool = False) -> None:
                self._target_ticks = target_ticks
                self._fail = fail

            def tick(self, *, budget_seconds: float = 40.0, clock: Any = None) -> TickReport:
                nonlocal ticks
                _ = (budget_seconds, clock)
                ticks += 1
                wall[0] = wall[0] + timedelta(seconds=0.2)
                if ticks >= self._target_ticks:
                    stop1.set()
                if self._fail:
                    return _sample_report(
                        fence=FenceReport(outcome=FenceOutcome.UNVERIFIED, error_type="ConnectionError")
                    )
                return _sample_report()

            def close(self) -> None:
                nonlocal service_closes
                service_closes += 1

        def _store_factory_ok(_s: Settings, **_k: Any) -> _TrackedStore:
            nonlocal store_builds
            store_builds += 1
            return _TrackedStore()

        def _service_factory_ok(_s: Settings, *, store: Any) -> _TrackedService:
            nonlocal service_builds
            _ = store
            service_builds += 1
            return _TrackedService(target_ticks=4)

        rc1 = round_worker.main(
            settings=cfg,
            now=lambda: wall[0],
            stop_event=stop1,
            watchdog=_RecordingWatchdog(),
            health_server=_NullHealthServer(),
            store_factory=_store_factory_ok,
            service_factory=_service_factory_ok,
            heartbeat=lambda *_a, **_k: None,
            pending_pauses=lambda *_a, **_k: 0,
            sender_available=lambda _s: False,
        )
        assert rc1 == 0
        assert (ticks, store_builds, service_builds, service_closes, store_closes) == (4, 1, 1, 1, 1)

        # 2. Store open fails on run 1 -> run 1 still ticks (reporting failed), closes service,
        #    rebuilds on run 2, and reuses the rebuilt store/service on runs 2, 3, 4.
        wall = [datetime(2026, 12, 8, 12, 0, 0, 500_000, tzinfo=UTC)]
        stop2 = _FakeStopEvent(wall)
        stop1 = stop2
        store_builds = 0
        service_builds = 0
        store_closes = 0
        service_closes = 0
        ticks = 0
        seen_store_types: list[type[Any]] = []

        def _flaky_store_factory(_s: Settings, **_k: Any) -> _TrackedStore:
            nonlocal store_builds
            store_builds += 1
            if store_builds == 1:
                raise ConnectionError("store down at startup")
            return _TrackedStore()

        def _service_factory_record(_s: Settings, *, store: Any) -> _TrackedService:
            nonlocal service_builds
            service_builds += 1
            seen_store_types.append(type(store))
            is_unavailable = isinstance(store, service_mod._UnavailableCreditStore)
            return _TrackedService(target_ticks=4, fail=is_unavailable)

        rc2 = round_worker.main(
            settings=cfg,
            now=lambda: wall[0],
            stop_event=stop2,
            watchdog=_RecordingWatchdog(),
            health_server=_NullHealthServer(),
            store_factory=_flaky_store_factory,
            service_factory=_service_factory_record,
            heartbeat=lambda *_a, **_k: None,
            pending_pauses=lambda *_a, **_k: 0,
            sender_available=lambda _s: False,
        )
        assert rc2 == 0
        assert ticks == 4
        assert store_builds == 2
        assert service_builds == 2
        assert seen_store_types == [service_mod._UnavailableCreditStore, _TrackedStore]
        assert service_closes == 2  # Once after failed-store run 1, once at shutdown.
        assert store_closes == 1

        # 3. Service build fails on run 1 -> store closed, rebuilt on run 2 and kept for run 3.
        wall = [datetime(2026, 12, 8, 12, 0, 0, 500_000, tzinfo=UTC)]
        stop3 = _FakeStopEvent(wall)
        stop1 = stop3
        store_builds = 0
        service_builds = 0
        store_closes = 0
        service_closes = 0
        ticks = 0

        def _flaky_service_factory(_s: Settings, *, store: Any) -> _TrackedService:
            nonlocal service_builds
            _ = store
            service_builds += 1
            if service_builds == 1:
                raise RuntimeError("service init failed")
            return _TrackedService(target_ticks=2)

        rc3 = round_worker.main(
            settings=cfg,
            now=lambda: wall[0],
            stop_event=stop3,
            watchdog=_RecordingWatchdog(),
            health_server=_NullHealthServer(),
            store_factory=_store_factory_ok,
            service_factory=_flaky_service_factory,
            heartbeat=lambda *_a, **_k: None,
            pending_pauses=lambda *_a, **_k: 0,
            sender_available=lambda _s: False,
        )
        assert rc3 == 0
        assert (ticks, store_builds, service_builds, service_closes, store_closes) == (2, 2, 2, 1, 2)
    finally:
        fleet_mod.reset_for_tests()
        configure_store(original_store)


def test_round_worker_failures_raises_giving_up_recovery_paused_and_stopped_book(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Five failures give up; raises stay in the loop; good, paused, or 20 stopped runs reset count."""
    monkeypatch.setattr(round_worker, "init_sentry", lambda _s: None)
    cfg = _make_cfg()

    # 1. Five failures in a row (mix of exit-code-1 reports, tick raises, and run_once raises) give up.
    wall = [datetime(2026, 12, 8, 12, 0, 0, 500_000, tzinfo=UTC)]
    stop1 = _FakeStopEvent(wall)
    run_fail_marker = "RUN_FAILED_EXCLUSION_MARKER"
    step_outcomes: list[Any] = [
        _sample_report(all_failed=True),
        RuntimeError("tick-raised-secret"),
        "raise_run_once",
        _sample_report(all_failed=True),
        _sample_report(all_failed=True),
        _sample_report(),  # Must never be reached because run 5 gives up.
    ]
    run_calls = 0
    closed_flag = False

    class _ScriptedService:
        def tick(self, *, budget_seconds: float = 40.0, clock: Any = None) -> TickReport:
            nonlocal run_calls
            _ = (budget_seconds, clock)
            run_calls += 1
            wall[0] = wall[0] + timedelta(seconds=0.1)
            item = step_outcomes.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        def close(self) -> None:
            nonlocal closed_flag
            closed_flag = True

    orig_run_once = tick_cli.TickRunner.run_once

    def _patched_run_once(self: tick_cli.TickRunner, **kwargs: Any) -> tuple[int, TickReport | None]:
        if step_outcomes and step_outcomes[0] == "raise_run_once":
            step_outcomes.pop(0)
            wall[0] = wall[0] + timedelta(seconds=0.1)
            raise RuntimeError(f"outer run_once boom {run_fail_marker}")
        return orig_run_once(self, **kwargs)

    monkeypatch.setattr(tick_cli.TickRunner, "run_once", _patched_run_once)
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        rc_give_up = round_worker.main(
            settings=cfg,
            service=_ScriptedService(),
            now=lambda: wall[0],
            stop_event=stop1,
            watchdog=_RecordingWatchdog(),
            health_server=_NullHealthServer(),
            heartbeat=lambda *_a, **_k: None,
            pending_pauses=lambda *_a, **_k: 0,
            sender_available=lambda _s: False,
        )
    monkeypatch.setattr(tick_cli.TickRunner, "run_once", orig_run_once)
    assert rc_give_up == 1
    assert closed_flag is True
    assert len(step_outcomes) == 1  # The 6th item was never run.
    assert any(
        r.levelno == logging.ERROR
        and re.fullmatch(
            r"auction_rounds\.run_failed error_type=RuntimeError where=[^:\s]+:[^:\s]+:\d+",
            r.getMessage(),
        )
        for r in caplog.records
    )
    assert any(
        r.levelno == logging.ERROR and r.getMessage() == "auction_rounds.giving_up failed_runs=5"
        for r in caplog.records
    )
    assert not any(r.getMessage() == "auction_rounds.stopped" for r in caplog.records)
    assert run_fail_marker not in (caplog.text + capsys.readouterr().err)

    # 2. Four failures, one good run, four failures: resets count and never gives up.
    wall = [datetime(2026, 12, 8, 12, 0, 0, 500_000, tzinfo=UTC)]
    stop2 = _FakeStopEvent(wall)
    plan2 = [
        *([_sample_report(all_failed=True)] * 4),
        _sample_report(),
        *([_sample_report(all_failed=True)] * 4),
    ]
    executed2 = 0

    class _PlanService:
        def __init__(self, plan: list[TickReport], stop_ev: _FakeStopEvent) -> None:
            self._plan = list(plan)
            self._stop = stop_ev
            self.count = 0

        def tick(self, *, budget_seconds: float = 40.0, clock: Any = None) -> TickReport:
            _ = (budget_seconds, clock)
            self.count += 1
            wall[0] = wall[0] + timedelta(seconds=0.1)
            rep = self._plan.pop(0)
            if not self._plan:
                self._stop.set()
            return rep

        def close(self) -> None:
            return None

    svc2 = _PlanService(plan2, stop2)
    rc2 = round_worker.main(
        settings=cfg,
        service=svc2,
        now=lambda: wall[0],
        stop_event=stop2,
        watchdog=_RecordingWatchdog(),
        health_server=_NullHealthServer(),
        heartbeat=lambda *_a, **_k: None,
        pending_pauses=lambda *_a, **_k: 0,
        sender_available=lambda _s: False,
    )
    executed2 = svc2.count
    assert rc2 == 0
    assert executed2 == 9

    # 3. Four failures, one PAUSED run, four failures: PAUSED resets failure count.
    wall = [datetime(2026, 12, 8, 12, 0, 0, 500_000, tzinfo=UTC)]
    stop3 = _FakeStopEvent(wall)
    plan3 = [
        *([_sample_report(all_failed=True)] * 4),
        _sample_report(fence=FenceReport(outcome=FenceOutcome.PAUSED, ledger_mark=2)),
        *([_sample_report(all_failed=True)] * 4),
    ]
    svc3 = _PlanService(plan3, stop3)
    rc3 = round_worker.main(
        settings=cfg,
        service=svc3,
        now=lambda: wall[0],
        stop_event=stop3,
        watchdog=_RecordingWatchdog(),
        health_server=_NullHealthServer(),
        heartbeat=lambda *_a, **_k: None,
        pending_pauses=lambda *_a, **_k: 0,
        sender_available=lambda _s: False,
    )
    assert rc3 == 0
    assert svc3.count == 9

    # 4. Four failures followed by a STOPPED book for twenty minutes: STOPPED resets and never gives up.
    wall = [datetime(2026, 12, 8, 12, 0, 0, 500_000, tzinfo=UTC)]
    stop4 = _FakeStopEvent(wall)
    stopped_report = _sample_report(
        fence=FenceReport(
            outcome=FenceOutcome.STOPPED,
            book_mark=1,
            ledger_mark=2,
            stop_reason="operator",
        )
    )
    plan4 = [
        *([_sample_report(all_failed=True)] * 4),
        *([stopped_report] * 20),
        *([_sample_report(all_failed=True)] * 4),
    ]
    svc4 = _PlanService(plan4, stop4)
    rc4 = round_worker.main(
        settings=cfg,
        service=svc4,
        now=lambda: wall[0],
        stop_event=stop4,
        watchdog=_RecordingWatchdog(),
        health_server=_NullHealthServer(),
        heartbeat=lambda *_a, **_k: None,
        pending_pauses=lambda *_a, **_k: 0,
        sender_available=lambda _s: False,
    )
    assert rc4 == 0
    assert svc4.count == 28


def test_round_worker_and_tick_cli_changeover_concurrent_real_postgres(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Worker and tick_cli racing behind a barrier clear at most once per minute and apply money once."""
    _patch_fresh_index(monkeypatch)
    monkeypatch.setattr(round_worker, "init_sentry", lambda _s: None)
    monkeypatch.setattr(tick_cli, "init_sentry", lambda _s: None)

    db_now = [datetime(2030, 7, 1, 12, 0, 0, tzinfo=UTC)]
    monkeypatch.setattr(book_mod, "_clock_timestamp", lambda _conn: db_now[0])

    initial_buyer = 50_000_000
    store = InMemoryStore()
    buyer_id, seller_id = _seed_workspaces(store, buyer_credits=initial_buyer)
    cfg = _make_cfg(pg_dsn, scratch_schema, grades="advanced,efficient")

    admin_svc = build_auction_service(cfg, store=store)
    try:
        admin_svc.apply_schema()
        assert admin_svc.tick(budget_seconds=40.0).error_count == 0

        admin_svc.book.place_offer(
            offer_id="off-adv",
            grade="advanced",
            owner=seller_id,
            provider="tinfoil",
            model="m/adv",
            limit_price=40_000_000,
            max_concurrency=10,
        )
        admin_svc.book.resume_offer("off-adv")
        admin_svc.book.place_offer(
            offer_id="off-eff",
            grade="efficient",
            owner=seller_id,
            provider="tinfoil",
            model="m/eff",
            limit_price=20_000_000,
            max_concurrency=10,
        )
        admin_svc.book.resume_offer("off-eff")

        # Coordinate one persistent round_worker.main thread with a fresh tick_cli.main per minute.
        worker_wall = [datetime(2026, 12, 8, 12, 0, 0, 500_000, tzinfo=UTC)]
        next_minute_ready = threading.Event()
        worker_minute_done = threading.Event()
        current_barrier: list[threading.Barrier] = []
        worker_rc: list[int] = []
        worker_errors: list[BaseException] = []
        worker_service_builds = [0]

        class _ChangeoverStop:
            def __init__(self) -> None:
                self._stopped = False

            def is_set(self) -> bool:
                return self._stopped

            def set(self) -> None:
                self._stopped = True
                next_minute_ready.set()

            def wait(self, timeout: float | None = None) -> bool:
                _ = timeout
                worker_minute_done.set()
                next_minute_ready.wait(timeout=HANG)
                next_minute_ready.clear()
                return self._stopped

        worker_stop = _ChangeoverStop()

        def _worker_now() -> datetime:
            return worker_wall[0]

        def _worker_service_factory(settings: Settings, *, store: Any) -> Any:
            worker_service_builds[0] += 1
            real = build_auction_service(settings, store=store)

            class _BarrierService:
                def tick(self, *, budget_seconds: float = 40.0, clock: Any = None) -> TickReport:
                    current_barrier[0].wait(timeout=HANG)
                    return real.tick(budget_seconds=budget_seconds, clock=clock)

                def close(self) -> None:
                    real.close()

                def __getattr__(self, name: str) -> Any:
                    return getattr(real, name)

            return _BarrierService()

        def _worker_thread_target() -> None:
            try:
                next_minute_ready.wait(timeout=HANG)
                next_minute_ready.clear()
                rc = round_worker.main(
                    settings=cfg,
                    store=store,
                    now=_worker_now,
                    stop_event=worker_stop,  # type: ignore[arg-type]
                    watchdog=_RecordingWatchdog(),
                    health_server=_NullHealthServer(),
                    service_factory=_worker_service_factory,
                    heartbeat=lambda *_a, **_k: None,
                    pending_pauses=lambda *_a, **_k: 0,
                    sender_available=lambda _s: False,
                )
                worker_rc.append(rc)
            except BaseException as exc:
                worker_errors.append(exc)
                worker_minute_done.set()

        t_worker = threading.Thread(target=_worker_thread_target, daemon=True)
        t_worker.start()

        def _run_concurrent_minute(minute_idx: int) -> None:
            db_now[0] = datetime(2030, 7, 1, 12, minute_idx, 0, tzinfo=UTC)
            worker_wall[0] = datetime(2026, 12, 8, 12, minute_idx, 0, 500_000, tzinfo=UTC)
            barrier = threading.Barrier(2)
            current_barrier[:] = [barrier]
            cli_rc: list[int] = []
            cli_errors: list[BaseException] = []

            def _cli_service_factory(settings: Settings, *, store: Any) -> Any:
                real = build_auction_service(settings, store=store)

                class _CliBarrierService:
                    def tick(self, *, budget_seconds: float = 40.0, clock: Any = None) -> TickReport:
                        barrier.wait(timeout=HANG)
                        return real.tick(budget_seconds=budget_seconds, clock=clock)

                    def close(self) -> None:
                        real.close()

                    def __getattr__(self, name: str) -> Any:
                        return getattr(real, name)

                return _CliBarrierService()

            def _run_cli() -> None:
                try:
                    cli_rc.append(
                        tick_cli.main(
                            ["--no-align"],
                            settings=cfg,
                            store=store,
                            service_factory=_cli_service_factory,
                            heartbeat=lambda *_a, **_k: None,
                            pending_pauses=lambda *_a, **_k: 0,
                            sender_available=lambda _s: False,
                        )
                    )
                except BaseException as exc:
                    cli_errors.append(exc)

            worker_minute_done.clear()
            t_cli = threading.Thread(target=_run_cli, daemon=True)
            t_cli.start()
            next_minute_ready.set()
            assert worker_minute_done.wait(timeout=HANG)
            t_cli.join(timeout=HANG)
            assert not worker_errors, worker_errors
            assert not cli_errors, cli_errors
            assert cli_rc == [0]

        def _settle_offered_grants() -> None:
            with admin_svc.book_pool.connection() as conn, conn.transaction():
                offered_orders = [
                    str(r[0])
                    for r in conn.execute(
                        "SELECT DISTINCT order_id FROM auction_grants WHERE status = 'offered'"
                    ).fetchall()
                ]
            for oid in offered_orders:
                claimed = admin_svc.book.claim_grants(
                    order_id=oid,
                    gateway_id="gw-changeover",
                    limit=10,
                    lease_seconds=3600,
                )
                for grant in claimed:
                    admin_svc.book.settle_grant(
                        grant.grant_id,
                        "gw-changeover",
                        delivered_quantity=1,
                        input_tokens=200_000,
                        output_tokens=40_000,
                        fee_bps=cfg.auction_fee_bps,
                    )

        caplog.clear()
        with caplog.at_level(logging.INFO):
            for minute_idx in range(1, 5):
                # Place one order per grade (creating pending holds for the drain).
                admin_svc.book.place_order(
                    order_id=f"ord-adv-{minute_idx}",
                    grade="advanced",
                    owner=buyer_id,
                    batch_id=f"batch-adv-{minute_idx}",
                    limit_price=100_000_000,
                    quantity=1,
                    hold_microdollars=500_000,
                    lifetime_seconds=3600,
                )
                admin_svc.book.place_order(
                    order_id=f"ord-eff-{minute_idx}",
                    grade="efficient",
                    owner=buyer_id,
                    batch_id=f"batch-eff-{minute_idx}",
                    limit_price=100_000_000,
                    quantity=1,
                    hold_microdollars=300_000,
                    lifetime_seconds=3600,
                )
                _run_concurrent_minute(minute_idx)
                _settle_offered_grants()

            # Minute 5 clears minute 4's orders (whose holds drained in minute 4); settle them,
            # then verify a second tick_cli pass five seconds later in minute 5 is refused too_soon,
            # and minute 6 drains the final charges and releases concurrently.
            _run_concurrent_minute(5)
            db_now[0] = datetime(2030, 7, 1, 12, 5, 5, tzinfo=UTC)
            assert (
                tick_cli.main(
                    ["--no-align"],
                    settings=cfg,
                    store=store,
                    heartbeat=lambda *_a, **_k: None,
                    pending_pauses=lambda *_a, **_k: 0,
                    sender_available=lambda _s: False,
                )
                == 0
            )
            _settle_offered_grants()
            _run_concurrent_minute(6)
            worker_stop.set()
            t_worker.join(timeout=HANG)
            assert not t_worker.is_alive()
            assert not worker_errors, worker_errors
            assert worker_rc == [0]
            assert worker_service_builds == [1]

        # Inspect every logged tick report: zero errors, refused reasons only too_soon/conflict, open fence.
        report_records = [
            json.loads(r.getMessage().removeprefix("auction_tick.report "))
            for r in caplog.records
            if r.getMessage().startswith("auction_tick.report ")
        ]
        assert len(report_records) == 13
        refused_reasons = {
            gr["refused_reason"]
            for rep in report_records
            for gr in rep["rounds"]
            if gr["outcome"] == "refused"
        }
        assert "too_soon" in refused_reasons
        for rep in report_records:
            assert rep["error_count"] == 0
            assert rep["fence"]["outcome"] == "open"
            for gr in rep["rounds"]:
                assert gr["outcome"] != "error"
                if gr["outcome"] == "refused":
                    assert gr["refused_reason"] in {"too_soon", "conflict"}

        # The fence never stopped the book.
        assert admin_svc.fence.state().stopped_at is None

        # At most one clear per (grade, UTC calendar minute) in PostgreSQL.
        with admin_svc.book_pool.connection() as conn, conn.transaction():
            per_minute = conn.execute(
                """
                SELECT grade, date_trunc('minute', cleared_at AT TIME ZONE 'UTC') AS m, COUNT(*)
                FROM auction_clears
                GROUP BY grade, m
                """
            ).fetchall()
            assert per_minute
            assert all(int(count) == 1 for _grade, _m, count in per_minute)

            outbox_rows = conn.execute(
                """
                SELECT kind, applied_at, refused, amount_microdollars, provider_microdollars
                FROM auction_ledger_outbox
                ORDER BY outbox_id
                """
            ).fetchall()

        kinds_seen = {str(kind) for kind, _app, _ref, _amt, _prov in outbox_rows}
        assert kinds_seen == {"hold", "charge", "release"}
        assert all(applied_at is not None and not refused for _k, applied_at, refused, _a, _p in outbox_rows)

        total_holds = sum(int(amt) for kind, _ap, _rf, amt, _pr in outbox_rows if kind == "hold")
        total_charges = sum(int(amt) for kind, _ap, _rf, amt, _pr in outbox_rows if kind == "charge")
        total_provider = sum(int(pr) for kind, _ap, _rf, _a, pr in outbox_rows if kind == "charge")
        total_releases = sum(int(amt) for kind, _ap, _rf, amt, _pr in outbox_rows if kind == "release")
        assert total_holds > 0 and total_charges > 0 and total_provider > 0 and total_releases > 0
        assert total_holds - total_releases == total_charges

        bal = _balances(store, buyer_id, seller_id)
        assert bal["seller"] == total_provider
        assert bal["buyer"] == initial_buyer - total_holds + total_releases
    finally:
        admin_svc.close()


def test_round_worker_survives_terminated_postgres_connections_without_rebuilding_service(
    pg_dsn: str,
    admin_conn: psycopg.Connection[Any],
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Terminating pooled PostgreSQL backends between runs leaves the worker healthy on the same service."""
    _patch_fresh_index(monkeypatch)
    monkeypatch.setattr(round_worker, "init_sentry", lambda _s: None)

    app_name = f"rw_term_{uuid.uuid4().hex[:12]}"
    sep = "&" if "?" in pg_dsn else "?"
    tagged_dsn = f"{pg_dsn}{sep}application_name={app_name}"
    cfg = _make_cfg(tagged_dsn, scratch_schema)
    store = InMemoryStore()

    setup_svc = build_auction_service(cfg, store=store)
    try:
        setup_svc.apply_schema()
    finally:
        setup_svc.close()

    wall = [datetime(2026, 12, 8, 12, 0, 0, 500_000, tzinfo=UTC)]
    db_now = [datetime(2030, 8, 1, 12, 0, 0, tzinfo=UTC)]
    monkeypatch.setattr(book_mod, "_clock_timestamp", lambda _conn: db_now[0])

    service_builds = 0
    terminated_pids: list[int] = []
    runs_done = 0

    def _on_wait(_timeout: float) -> float | None:
        nonlocal runs_done
        runs_done += 1
        if runs_done == 1:
            rows = admin_conn.execute(
                """
                SELECT pid, pg_terminate_backend(pid)
                FROM pg_stat_activity
                WHERE application_name = %s AND pid <> pg_backend_pid()
                """,
                [app_name],
            ).fetchall()
            terminated_pids.extend(int(pid) for pid, ok in rows if ok)
            db_now[0] = datetime(2030, 8, 1, 12, 1, 0, tzinfo=UTC)
            return None
        stop.set()
        return None

    stop = _FakeStopEvent(wall, on_wait=_on_wait)

    def _counting_service_factory(settings: Settings, *, store: Any) -> AuctionService:
        nonlocal service_builds
        service_builds += 1
        return build_auction_service(settings, store=store)

    caplog.clear()
    with caplog.at_level(logging.INFO):
        rc = round_worker.main(
            settings=cfg,
            store=store,
            now=lambda: wall[0],
            stop_event=stop,
            watchdog=_RecordingWatchdog(),
            health_server=_NullHealthServer(),
            service_factory=_counting_service_factory,
            heartbeat=lambda *_a, **_k: None,
            pending_pauses=lambda *_a, **_k: 0,
            sender_available=lambda _s: False,
        )

    assert rc == 0
    assert service_builds == 1
    assert len(terminated_pids) >= 1
    reports = [
        json.loads(r.getMessage().removeprefix("auction_tick.report "))
        for r in caplog.records
        if r.getMessage().startswith("auction_tick.report ")
    ]
    assert len(reports) == 2
    assert [rep["error_count"] for rep in reports] == [0, 0]
    assert [rep["fence"]["book_mark"] for rep in reports] == [1, 2]


def test_paused_switch_stops_worker_and_tick_cli_and_resume_restarts_real_postgres(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Paused switch prevents rounds, heartbeats, and fence writes for both worker and tick_cli."""
    _patch_fresh_index(monkeypatch)
    monkeypatch.setattr(round_worker, "init_sentry", lambda _s: None)
    monkeypatch.setattr(tick_cli, "init_sentry", lambda _s: None)
    monkeypatch.setattr(fence_cli, "init_sentry", lambda _s: None)

    db_now = [datetime(2030, 9, 1, 12, 0, 0, tzinfo=UTC)]
    monkeypatch.setattr(book_mod, "_clock_timestamp", lambda _conn: db_now[0])

    store = InMemoryStore()
    cfg = _make_cfg(pg_dsn, scratch_schema)
    inspector = build_auction_service(cfg, store=store)
    try:
        inspector.apply_schema()
        assert inspector.tick(budget_seconds=40.0).error_count == 0
        fence_before = inspector.fence.state()
        assert fence_before.mark == 1
        assert fence_before.verified_at is not None

        def _clear_count() -> int:
            with inspector.book_pool.connection() as conn, conn.transaction():
                row = conn.execute("SELECT COUNT(*) FROM auction_clears").fetchone()
                assert row is not None
                return int(row[0])

        assert _clear_count() == 1

        # Pause rounds via fence_cli.
        assert fence_cli.main(["pause"], settings=cfg, store=store) == 0
        assert store.get_pool_rounds_paused() is True

        # 1. tick_cli.main while paused: exit 0, no round, no heartbeat, fence row unchanged.
        db_now[0] = datetime(2030, 9, 1, 12, 1, 0, tzinfo=UTC)
        cli_heartbeats: list[str] = []
        caplog.clear()
        with caplog.at_level(logging.INFO):
            rc_cli_paused = tick_cli.main(
                ["--no-align"],
                settings=cfg,
                store=store,
                heartbeat=lambda target, *, settings: cli_heartbeats.append(target),
            )
        assert rc_cli_paused == 0
        assert cli_heartbeats == []
        assert _clear_count() == 1
        assert inspector.fence.state() == fence_before

        # 2. round_worker while paused on minute 1, then resumed before minute 2.
        wall = [datetime(2026, 12, 8, 12, 2, 0, 500_000, tzinfo=UTC)]
        db_now[0] = datetime(2030, 9, 1, 12, 2, 0, tzinfo=UTC)
        worker_heartbeats: list[str] = []
        wait_step = [0]

        def _on_wait(_timeout: float) -> float | None:
            wait_step[0] += 1
            if wait_step[0] == 1:
                assert _clear_count() == 1
                assert worker_heartbeats == []
                assert inspector.fence.state() == fence_before
                assert fence_cli.main(["resume"], settings=cfg, store=store) == 0
                db_now[0] = datetime(2030, 9, 1, 12, 3, 0, tzinfo=UTC)
                return None
            stop.set()
            return None

        stop = _FakeStopEvent(wall, on_wait=_on_wait)
        rc_worker = round_worker.main(
            settings=cfg,
            store=store,
            now=lambda: wall[0],
            stop_event=stop,
            watchdog=_RecordingWatchdog(),
            health_server=_NullHealthServer(),
            heartbeat=lambda target, *, settings: worker_heartbeats.append(target),
            pending_pauses=lambda *_a, **_k: 0,
            sender_available=lambda _s: False,
        )
        assert rc_worker == 0
        assert _clear_count() == 2
        assert worker_heartbeats == [tick_cli.HEARTBEAT_TARGET]
        assert inspector.fence.state().mark == 2
    finally:
        inspector.close()


def test_round_worker_paused_runs_ten_minutes_with_exchange_down(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """When paused, the worker runs ten minutes against a failing exchange without failing or giving up."""
    monkeypatch.setattr(round_worker, "init_sentry", lambda _s: None)
    store = InMemoryStore()
    store.put_pool_rounds_paused(True)
    exchange_calls: list[str] = []

    class _DeadPool:
        def __getattr__(self, name: str) -> Any:
            def _fail(*_args: object, **_kwargs: object) -> Any:
                exchange_calls.append(f"pool.{name}")
                raise psycopg.OperationalError(f"exchange down on pool.{name}")

            return _fail

    class _DeadBook:
        def __getattr__(self, name: str) -> Any:
            def _fail(*_args: object, **_kwargs: object) -> Any:
                exchange_calls.append(f"book.{name}")
                raise psycopg.OperationalError(f"exchange down on book.{name}")

            return _fail

    class _DeadWorker:
        def drain(self, *_args: object, **_kwargs: object) -> Any:
            exchange_calls.append("worker.drain")
            raise psycopg.OperationalError("exchange down on drain")

    dead_book = _DeadBook()
    service = AuctionService(
        book=dead_book,  # type: ignore[arg-type]
        worker=_DeadWorker(),
        fence=BookFence(_DeadPool(), store, book_id=dead_book.book_id),  # type: ignore[arg-type]
        fee_bps=550,
        grades=("advanced", "efficient"),
    )
    wall = [datetime(2026, 12, 8, 12, 0, 0, 500_000, tzinfo=UTC)]
    health = _NullHealthServer()
    heartbeats: list[str] = []
    waits_seen = [0]

    def _on_wait(_timeout: float) -> float | None:
        waits_seen[0] += 1
        if waits_seen[0] >= 10:
            stop.set()
        return None

    stop = _FakeStopEvent(wall, on_wait=_on_wait)
    caplog.clear()
    with caplog.at_level(logging.INFO):
        rc = round_worker.main(
            settings=_make_cfg(grades="advanced,efficient"),
            service=service,
            now=lambda: wall[0],
            stop_event=stop,
            watchdog=_RecordingWatchdog(),
            health_server=health,
            heartbeat=lambda target, *, settings: heartbeats.append(target),
            pending_pauses=lambda *_a, **_k: 0,
            sender_available=lambda _s: False,
        )

    assert rc == 0
    assert waits_seen[0] == 10
    assert health.statuses == ["ok"]
    assert heartbeats == []
    assert exchange_calls == []
    reports = [
        json.loads(r.getMessage().removeprefix("auction_tick.report "))
        for r in caplog.records
        if r.getMessage().startswith("auction_tick.report ")
    ]
    assert len(reports) == 10
    for rep in reports:
        assert rep["error_count"] == 0
        assert rep["book_id"] is None
        assert rep["resting"] is None
        assert rep["fence"] == {
            "outcome": "paused",
            "book_mark": None,
            "ledger_mark": None,
            "stop_reason": None,
            "error_type": None,
        }
    assert not any(r.levelno >= logging.ERROR for r in caplog.records)


def test_subprocess_sigterm_during_wait_and_during_run(tmp_path: Path) -> None:
    """In a real child process, SIGTERM during wait or during a run exits 0 cleanly and stops new runs."""
    # (a) SIGTERM during wait.
    wait_script = _SIGNALLED_CHILD + """
import sys
from datetime import UTC, datetime
from trusted_router.config import Settings
from trusted_router.token_auction import round_worker
from trusted_router.token_auction.fence import FenceOutcome, FenceReport
from trusted_router.token_auction.service import (
    GradeRoundReport, LedgerDrainReport, RoundOutcome, SweepReport, TickReport,
)

round_worker.init_sentry = lambda _s: None
cfg = Settings(
    _env_file=None,
    environment="test",
    auction_enabled=True,
    auction_database_url="postgresql://user:pw@localhost/auction",
)

class _Svc:
    def __init__(self):
        self.ticks = 0
        self.closed = False
    def tick(self, *, budget_seconds=40.0, clock=None):
        self.ticks += 1
        print(f"TICK={self.ticks}", flush=True)
        return TickReport(
            rounds=(GradeRoundReport("advanced", RoundOutcome.NO_TRADE, 1, None, 0, 0, 0, 0, None, None, 1),),
            sweep=SweepReport(0, 1, False, False, None, 0),
            ledger=LedgerDrainReport(0, 0, 0, 1, True, False, None, 0),
            error_count=0,
            rounds_duration_ms=1,
            duration_ms=1,
            book_id="0123456789ab",
            fence=FenceReport(FenceOutcome.OPEN, book_mark=1, ledger_mark=1),
            resting=(),
        )
    def close(self):
        self.closed = True

svc = _Svc()
rc = round_worker.main(
    settings=cfg,
    service=svc,
    stop_event=_Stop(),
    watchdog=_NoWatchdog(),
    now=lambda: datetime(2026, 12, 8, 12, 0, 1, 0, tzinfo=UTC),
    health_server_factory=lambda: round_worker.HealthServer(host="127.0.0.1", port=0),
    heartbeat=lambda *_a, **_k: None,
    pending_pauses=lambda *_a, **_k: 0,
    sender_available=lambda _s: False,
)
print(f"DONE rc={rc} ticks={svc.ticks} closed={svc.closed}", flush=True)
sys.exit(rc)
"""

    def waits(line: Callable[[], str]) -> None:
        assert [line(), line()] == ["TICK=1", "WAITS"]

    code, out, err = _run_child(wait_script, tmp_path / "sigterm_wait", signal_when=waits)
    assert code == 0, err
    assert "DONE rc=0 ticks=1 closed=True" in out
    assert "auction_rounds.stopped" in err

    # (b) SIGTERM during an in-flight run: finishes that run, starts no second run, closes, exits 0.
    run_script = _SIGNALLED_CHILD + """
import sys
from datetime import UTC, datetime, timedelta
from trusted_router.config import Settings
from trusted_router.token_auction import round_worker
from trusted_router.token_auction.fence import FenceOutcome, FenceReport
from trusted_router.token_auction.service import (
    GradeRoundReport, LedgerDrainReport, RoundOutcome, SweepReport, TickReport,
)

round_worker.init_sentry = lambda _s: None
cfg = Settings(
    _env_file=None,
    environment="test",
    auction_enabled=True,
    auction_database_url="postgresql://user:pw@localhost/auction",
)
minute = [0]
stop = _Stop()

class _Svc:
    def __init__(self):
        self.ticks = 0
        self.finished = 0
        self.closed = False
    def tick(self, *, budget_seconds=40.0, clock=None):
        self.ticks += 1
        print(f"IN_RUN={self.ticks}", flush=True)
        stop.wait()  # The signal comes while this run is in flight.
        self.finished += 1
        minute[0] += 1
        return TickReport(
            rounds=(GradeRoundReport("advanced", RoundOutcome.NO_TRADE, 1, None, 0, 0, 0, 0, None, None, 1),),
            sweep=SweepReport(0, 1, False, False, None, 0),
            ledger=LedgerDrainReport(0, 0, 0, 1, True, False, None, 0),
            error_count=0,
            rounds_duration_ms=1,
            duration_ms=1,
            book_id="0123456789ab",
            fence=FenceReport(FenceOutcome.OPEN, book_mark=1, ledger_mark=1),
            resting=(),
        )
    def close(self):
        self.closed = True

svc = _Svc()
rc = round_worker.main(
    settings=cfg,
    service=svc,
    stop_event=stop,
    watchdog=_NoWatchdog(),
    now=lambda: datetime(2026, 12, 8, 12, 0, 1, 0, tzinfo=UTC) + timedelta(minutes=minute[0]),
    health_server_factory=lambda: round_worker.HealthServer(host="127.0.0.1", port=0),
    heartbeat=lambda *_a, **_k: None,
    pending_pauses=lambda *_a, **_k: 0,
    sender_available=lambda _s: False,
)
print(f"DONE rc={rc} ticks={svc.ticks} finished={svc.finished} closed={svc.closed}", flush=True)
sys.exit(rc)
"""

    def in_flight(line: Callable[[], str]) -> None:
        assert [line(), line()] == ["IN_RUN=1", "WAITS"]

    code, out, err = _run_child(run_script, tmp_path / "sigterm_run", signal_when=in_flight)
    assert code == 0, err
    assert "DONE rc=0 ticks=1 finished=1 closed=True" in out
    assert "auction_rounds.stopped" in err


def test_subprocess_hanging_tick_killed_by_watchdog_with_stack_on_stderr(tmp_path: Path) -> None:
    """The watchdog that a run has armed ends a hanging tick with exit code 1 and its stack on stderr.

    Its time starts to run once the tick hangs, so that a slow start cannot use it up."""
    hang_script = """
import threading
from trusted_router.config import Settings
from trusted_router.token_auction import round_worker

round_worker.init_sentry = lambda _s: None
round_worker.RUN_LIMIT_SECONDS = 0.125
cfg = Settings(
    _env_file=None,
    environment="test",
    auction_enabled=True,
    auction_database_url="postgresql://user:pw@localhost/auction",
)

class _Watchdog(round_worker._FaultHandlerWatchdog):
    armed = None
    def arm(self, seconds):
        self.armed = seconds

watchdog = _Watchdog()

def _deliberately_hanging_tick():
    assert watchdog.armed == round_worker.RUN_LIMIT_SECONDS
    round_worker._FaultHandlerWatchdog.arm(watchdog, watchdog.armed)
    threading.Event().wait()

class _HangingService:
    def tick(self, *, budget_seconds=40.0, clock=None):
        _deliberately_hanging_tick()
    def close(self):
        return None

round_worker.main(
    settings=cfg,
    service=_HangingService(),
    watchdog=watchdog,
    health_server_factory=lambda: round_worker.HealthServer(host="127.0.0.1", port=0),
    heartbeat=lambda *_a, **_k: None,
    pending_pauses=lambda *_a, **_k: 0,
    sender_available=lambda _s: False,
)
"""
    code, _, err = _run_child(hang_script, tmp_path / "hang_watchdog")
    assert code == 1, err  # The watchdog's own exit. The hang guard's kill gives another.
    assert "Timeout (" in err
    assert "_deliberately_hanging_tick" in err


def test_subprocess_idle_does_not_import_storage(tmp_path: Path) -> None:
    """With the market off, a fresh process answers 200 idle and never imports storage."""
    idle_script = _SIGNALLED_CHILD + """
import logging, sys
from trusted_router.config import Settings
from trusted_router.token_auction import round_worker

assert "trusted_router.storage" not in sys.modules

class _NotifyIdle(logging.Handler):
    def emit(self, record):
        if record.getMessage() == "auction_rounds.idle":
            print("IDLE_READY", flush=True)

round_worker.logger.addHandler(_NotifyIdle())
cfg = Settings(
    _env_file=None,
    environment="test",
    auction_enabled=False,
    auction_database_url="postgresql://user:pw@localhost/auction",
)

def _make_health():
    srv = round_worker.HealthServer(host="127.0.0.1", port=0)
    print(f"PORT={srv.port}", flush=True)
    return srv

rc = round_worker.main(
    settings=cfg,
    stop_event=_Stop(),
    watchdog=_NoWatchdog(),
    health_server_factory=_make_health,
)
assert "trusted_router.storage" not in sys.modules
print("STORAGE_NOT_IMPORTED", flush=True)
sys.exit(rc)
"""

    def idle(line: Callable[[], str]) -> None:
        port = int(line().removeprefix("PORT="))
        assert [line(), line()] == ["IDLE_READY", "WAITS"]
        status, _, body = _http_request(port, "GET", "/health")
        assert status == 200
        assert json.loads(body) == {"status": "idle"}

    code, out, err = _run_child(idle_script, tmp_path / "health_idle", signal_when=idle)
    assert code == 0, err
    assert "STORAGE_NOT_IMPORTED" in out
