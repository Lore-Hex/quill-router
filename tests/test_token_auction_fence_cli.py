"""Tests for the operator fence command-line interface."""

from __future__ import annotations

import ast
import json
import logging
import os
import re
import subprocess
import sys
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg import sql

import trusted_router.token_auction.fence_cli as fence_cli
from trusted_router.config import Settings
from trusted_router.storage import STORE, InMemoryStore
from trusted_router.synthetic import fleet as fleet_mod
from trusted_router.token_auction.book import BookStopped, RestingOrders
from trusted_router.token_auction.fence import (
    BookFence,
    BookMarkStore,
    FenceState,
)
from trusted_router.token_auction.service import (
    AuctionService,
    build_auction_service,
)


class _ForbiddenCalls:
    """Stand-in callable that records calls and fails if reached."""

    def __init__(self, message: str) -> None:
        self.message = message
        self.calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def __call__(self, *args: object, **kwargs: object) -> Any:
        self.calls.append((args, kwargs))
        raise AssertionError(self.message)


class _ClosableMarkStore:
    """Credit-store wrapper tracking close calls and optional mark hooks."""

    def __init__(
        self,
        inner: InMemoryStore,
        *,
        on_get: Callable[[str, Callable[[str], int | None]], Any] | None = None,
        on_put: Callable[[str, int, Callable[[str, int], None]], None] | None = None,
        on_get_pause: Callable[[Callable[[], bool]], Any] | None = None,
        on_put_pause: Callable[[bool, Callable[[bool], None]], None] | None = None,
        close_error: Exception | None = None,
    ) -> None:
        self._inner = inner
        self._on_get = on_get
        self._on_put = on_put
        self._on_get_pause = on_get_pause
        self._on_put_pause = on_put_pause
        self._close_error = close_error
        self.closed = False
        self.close_calls = 0

    def debit_workspace_guarded(self, *args: Any, **kwargs: Any) -> str:
        return self._inner.debit_workspace_guarded(*args, **kwargs)

    def credit_workspace_once(self, *args: Any, **kwargs: Any) -> bool:
        return self._inner.credit_workspace_once(*args, **kwargs)

    def record_prepaid_generation(self, *args: Any, **kwargs: Any) -> bool:
        return self._inner.record_prepaid_generation(*args, **kwargs)

    def get_pool_book_mark(self, book_id: str) -> Any:
        if self._on_get is not None:
            return self._on_get(book_id, self._inner.get_pool_book_mark)
        return self._inner.get_pool_book_mark(book_id)

    def put_pool_book_mark(self, book_id: str, mark: int) -> None:
        if self._on_put is not None:
            self._on_put(book_id, mark, self._inner.put_pool_book_mark)
            return
        self._inner.put_pool_book_mark(book_id, mark)

    def get_pool_rounds_paused(self) -> Any:
        if self._on_get_pause is not None:
            return self._on_get_pause(self._inner.get_pool_rounds_paused)
        return self._inner.get_pool_rounds_paused()

    def put_pool_rounds_paused(self, paused: bool) -> None:
        if self._on_put_pause is not None:
            self._on_put_pause(paused, self._inner.put_pool_rounds_paused)
            return
        self._inner.put_pool_rounds_paused(paused)

    def close(self) -> None:
        self.close_calls += 1
        self.closed = True
        if self._close_error is not None:
            raise self._close_error


def _cold_subprocess_env(empty_dir: Path) -> dict[str, str]:
    src_dir = Path(__file__).resolve().parents[1] / "src"
    env = {k: v for k, v in os.environ.items() if not k.startswith("TR_")}
    env["HOME"] = str(empty_dir)
    env["PYTEST_CURRENT_TEST"] = "test_token_auction_fence_cli::cold_process"
    env["PYTHONPATH"] = str(src_dir)
    return env


def _extract_status_lines(caplog: pytest.LogCaptureFixture) -> list[tuple[str, dict[str, Any]]]:
    found: list[tuple[str, dict[str, Any]]] = []
    for record in caplog.records:
        message = record.getMessage()
        if message.startswith("auction_fence.status "):
            assert record.levelno == logging.INFO
            raw = message.removeprefix("auction_fence.status ")
            found.append((raw, json.loads(raw)))
    return found


@pytest.fixture(scope="module")
def pg_dsn() -> str:
    dsn = os.environ.get("TR_CONFORMANCE_POSTGRES_DSN")
    if not dsn:
        pytest.skip("set TR_CONFORMANCE_POSTGRES_DSN to run PostgreSQL fence CLI tests")
    return dsn


@pytest.fixture(scope="module")
def admin_conn(pg_dsn: str) -> Iterator[psycopg.Connection[Any]]:
    with psycopg.connect(pg_dsn, autocommit=True) as conn:
        yield conn


@pytest.fixture()
def scratch_schema(admin_conn: psycopg.Connection[Any]) -> Iterator[str]:
    schema = f"auction_fence_cli_{uuid.uuid4().hex[:16]}"
    try:
        yield schema
    finally:
        admin_conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))


def _make_cfg(pg_dsn: str, schema: str, *, grades: str = "advanced,efficient") -> Settings:
    return Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url=pg_dsn,
        auction_database_schema=schema,
        auction_grades=grades,
    )


def _apply_schema(cfg: Settings, store: BookMarkStore) -> str:
    svc = build_auction_service(cfg, store=store)  # type: ignore[arg-type]
    try:
        applied = svc.apply_schema()
        return applied.book_id
    finally:
        svc.close()


def test_fence_cli_cold_import_disabled_missing_url_and_main_wiring(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Importing fence_cli or refusing disabled or unconfigured settings never imports storage."""
    for code in (
        (
            "import sys, trusted_router.token_auction.fence_cli; "
            "assert 'trusted_router.storage' not in sys.modules"
        ),
        (
            "import sys; "
            "from trusted_router.config import Settings; "
            "from trusted_router.token_auction import fence_cli; "
            "cfg = Settings(_env_file=None, environment='test', auction_enabled=False, "
            "auction_database_url='postgresql://u:p@127.0.0.1:1/auction'); "
            "rc = fence_cli.main(['status'], settings=cfg); "
            "assert rc == 1, f'expected 1, got {rc}'; "
            "assert 'trusted_router.storage' not in sys.modules"
        ),
        (
            "import sys; "
            "from trusted_router.config import Settings; "
            "from trusted_router.token_auction import fence_cli; "
            "cfg = Settings.model_construct(environment='test', auction_enabled=True, "
            "auction_database_url='   '); "
            "rc = fence_cli.main(['status'], settings=cfg); "
            "assert rc == 1, f'expected 1, got {rc}'; "
            "assert 'trusted_router.storage' not in sys.modules"
        ),
    ):
        empty_dir = tmp_path / f"cold_{uuid.uuid4().hex[:8]}"
        empty_dir.mkdir()
        proc = subprocess.run(  # noqa: S603
            [sys.executable, "-c", code],
            cwd=str(empty_dir),
            env=_cold_subprocess_env(empty_dir),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr or proc.stdout

    forbid_sentry = _ForbiddenCalls("init_sentry must not run when disabled or unconfigured")
    forbid_store = _ForbiddenCalls("store_factory must not run when disabled or unconfigured")
    forbid_service = _ForbiddenCalls("service_factory must not run when disabled or unconfigured")
    monkeypatch.setattr(fence_cli, "init_sentry", forbid_sentry)

    # Disabled: one ERROR line, exit 1, nothing connected.
    disabled_cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=False,
        auction_database_url="postgresql://u:p@127.0.0.1:1/auction",
    )
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="trusted_router.token_auction.fence_cli"):
        rc_disabled = fence_cli.main(
            ["status"],
            settings=disabled_cfg,
            store_factory=forbid_store,
            service_factory=forbid_service,
        )
    assert rc_disabled == 1
    assert len(caplog.records) == 1
    assert caplog.records[0].levelno == logging.ERROR
    assert caplog.records[0].getMessage().startswith("auction_fence.disabled ")

    # Missing database URL: one ERROR line, exit 1, nothing connected.
    missing_url_cfg = Settings.model_construct(
        environment="test",
        auction_enabled=True,
        auction_database_url="   ",
    )
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="trusted_router.token_auction.fence_cli"):
        rc_missing = fence_cli.main(
            ["stop"],
            settings=missing_url_cfg,
            store_factory=forbid_store,
            service_factory=forbid_service,
        )
    assert rc_missing == 1
    assert len(caplog.records) == 1
    assert caplog.records[0].levelno == logging.ERROR
    assert caplog.records[0].getMessage() == "auction_fence.config_error reason=missing_database_url"

    # Settings factory failure logs only the error type without exception text.
    marker = "SETTINGS_ERROR_MARKER"
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        rc_settings = fence_cli.main(
            ["status"],
            settings_factory=lambda: (_ for _ in ()).throw(ValueError(f"bad env: {marker}")),
            store_factory=forbid_store,
            service_factory=forbid_service,
        )
    assert rc_settings == 1
    assert any(
        r.levelno == logging.ERROR
        and r.getMessage() == "auction_fence.settings_error error_type=ValueError"
        for r in caplog.records
    )
    captured = capsys.readouterr()
    assert marker not in (caplog.text + captured.out + captured.err)
    assert forbid_sentry.calls == []
    assert forbid_store.calls == []
    assert forbid_service.calls == []

    # The module entry block exits through run_job(main).
    source = Path(fence_cli.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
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
    assert any(
        isinstance(call, ast.Call)
        and isinstance(call.func, ast.Name)
        and call.func.id == "run_job"
        and len(call.args) == 1
        and isinstance(call.args[0], ast.Name)
        and call.args[0].id == "main"
        for call in ast.walk(main_ifs[0])
    )


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["unknown"],
        ["clear"],
        ["clear", "--ledger-mark", "abc"],
        ["clear", "--ledger-mark", "-1"],
        ["clear", "--ledger-mark", "1.5"],
        ["status", "--extra"],
        ["stop", "--ledger-mark", "1"],
        ["pause", "--extra"],
        ["resume", "--ledger-mark", "1"],
    ],
)
def test_fence_cli_bad_arguments_exit_two_without_loading_settings(
    argv: list[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Bad command-line arguments exit with code 2 before loading settings or factories."""
    forbid = _ForbiddenCalls("must not load settings or build dependencies on bad arguments")
    with pytest.raises(SystemExit) as exc_info:
        fence_cli.main(
            argv,
            settings_factory=forbid,
            store_factory=forbid,
            service_factory=forbid,
        )
    assert exc_info.value.code == 2
    assert forbid.calls == []
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err


def test_fence_cli_status_stop_clear_lifecycle_format_and_side_effect_bounds(
    pg_dsn: str,
    scratch_schema: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """status, stop, and clear act on real Postgres, print fresh compact JSON, and close resources."""
    cfg = _make_cfg(pg_dsn, scratch_schema)
    raw_store = InMemoryStore()
    book_id = _apply_schema(cfg, raw_store)

    # Seed resting orders (one funded order and one pending order) in advanced, none in efficient.
    seed_svc = build_auction_service(cfg, store=raw_store)
    try:
        seed_svc.book.place_order(
            order_id="ord-cli-open",
            grade="advanced",
            owner="buyer-cli",
            batch_id="batch-cli-open",
            limit_price=50_000_000,
            quantity=3,
            hold_microdollars=1_000_000,
            lifetime_seconds=3600,
        )
        seed_svc.book.record_hold_result("ord-cli-open", refused=False)
        seed_svc.book.place_order(
            order_id="ord-cli-pending",
            grade="advanced",
            owner="buyer-cli",
            batch_id="batch-cli-pending",
            limit_price=50_000_000,
            quantity=2,
            hold_microdollars=1_000_000,
            lifetime_seconds=3600,
        )
    finally:
        seed_svc.close()

    expected_resting = [
        {"grade": "advanced", "open_orders": 2, "open_quantity": 5, "pending_orders": 1},
        {"grade": "efficient", "open_orders": 0, "open_quantity": 0, "pending_orders": 0},
    ]

    store_factory_kwargs: list[dict[str, Any]] = []
    built_stores: list[_ClosableMarkStore] = []
    built_services: list[AuctionService] = []

    def _store_factory(_settings: Settings, **kwargs: Any) -> _ClosableMarkStore:
        store_factory_kwargs.append(dict(kwargs))
        wrapped = _ClosableMarkStore(raw_store)
        built_stores.append(wrapped)
        return wrapped

    def _service_factory(settings: Settings, *, store: Any) -> AuctionService:
        svc = build_auction_service(settings, store=store)
        built_services.append(svc)
        return svc

    fleet_mod.reset_for_tests()
    # 1. status before any tick.
    caplog.clear()
    with caplog.at_level(logging.INFO):
        rc_initial = fence_cli.main(
            ["status"],
            settings=cfg,
            store_factory=_store_factory,
            service_factory=_service_factory,
        )
    assert rc_initial == 0
    assert store_factory_kwargs == [{"initialize_schema": False}]
    assert built_stores[-1].closed is True
    assert built_services[-1]._closed is True
    raw_initial, parsed_initial = _extract_status_lines(caplog)[0]
    assert len(_extract_status_lines(caplog)) == 1
    assert raw_initial == json.dumps(parsed_initial, sort_keys=True, separators=(",", ":"))
    assert " " not in raw_initial
    assert parsed_initial == {
        "book_id": book_id,
        "book_mark": 0,
        "ledger_mark": None,
        "rounds_paused": False,
        "verified_at": None,
        "stopped_at": None,
        "stop_reason": None,
        "stop_ledger_mark": None,
        "resting": expected_resting,
    }
    # No tick ran, no heartbeat was written, and the book's mark did not move.
    assert raw_store.get_pool_book_mark(book_id) is None
    assert (
        STORE.synthetic_probe_samples(
            target="job:auction-tick",
            probe_type=fleet_mod.HEARTBEAT_PROBE,
            limit=10,
        )
        == []
    )

    # Run one tick so verified_at is populated and marks reach 1.
    tick_svc = build_auction_service(cfg, store=raw_store)
    try:
        assert tick_svc.tick(budget_seconds=40.0).error_count == 0
    finally:
        tick_svc.close()

    # 2. status after one tick: verified_at is RFC 3339 UTC ending in Z.
    caplog.clear()
    with caplog.at_level(logging.INFO):
        rc_after_tick = fence_cli.main(["status"], settings=cfg, store=raw_store)
    assert rc_after_tick == 0
    _, parsed_tick = _extract_status_lines(caplog)[0]
    assert parsed_tick["book_id"] == book_id
    assert parsed_tick["book_mark"] == 1
    assert parsed_tick["ledger_mark"] == 1
    assert isinstance(parsed_tick["verified_at"], str)
    assert parsed_tick["verified_at"].endswith("Z")
    assert datetime.fromisoformat(parsed_tick["verified_at"]).tzinfo == UTC
    assert parsed_tick["stopped_at"] is None
    assert parsed_tick["stop_reason"] is None
    assert parsed_tick["stop_ledger_mark"] is None

    # 3. stop: stops book and puts ledger_mark ahead of book_mark.
    caplog.clear()
    with caplog.at_level(logging.INFO):
        rc_stop = fence_cli.main(["stop"], settings=cfg, store=raw_store)
    assert rc_stop == 0
    raw_stop, parsed_stop = _extract_status_lines(caplog)[0]
    assert raw_stop == json.dumps(parsed_stop, sort_keys=True, separators=(",", ":"))
    assert parsed_stop["book_mark"] == 1
    assert parsed_stop["ledger_mark"] == 2
    assert parsed_stop["stop_ledger_mark"] == 2
    assert parsed_stop["stop_reason"] == "operator"
    assert isinstance(parsed_stop["stopped_at"], str) and parsed_stop["stopped_at"].endswith("Z")
    assert datetime.fromisoformat(parsed_stop["stopped_at"]).tzinfo == UTC
    assert raw_store.get_pool_book_mark(book_id) == 2

    # 4. clear --ledger-mark 2: lifts stop, takes both marks past 2, clears verified_at.
    caplog.clear()
    with caplog.at_level(logging.INFO):
        rc_clear = fence_cli.main(
            ["clear", "--ledger-mark", "2"],
            settings=cfg,
            store=raw_store,
        )
    assert rc_clear == 0
    _, parsed_clear = _extract_status_lines(caplog)[0]
    assert parsed_clear["book_mark"] == 3
    assert parsed_clear["ledger_mark"] == 3
    assert parsed_clear["stopped_at"] is None
    assert parsed_clear["stop_reason"] is None
    assert parsed_clear["stop_ledger_mark"] is None
    assert parsed_clear["verified_at"] is None

    # Verify non-UTC datetimes from a custom state are normalized to RFC 3339 UTC ending in Z.
    non_utc = datetime(2026, 12, 7, 15, 30, 0, tzinfo=timezone(timedelta(hours=5, minutes=30)))
    formatted = fence_cli.status_payload(
        book_id=book_id,
        state=FenceState(
            mark=2,
            verified_at=non_utc,
            stopped_at=non_utc,
            stop_reason="operator",
            stop_ledger_mark=3,
        ),
        ledger_mark=3,
        resting=(),
    )
    assert formatted["verified_at"] == "2026-12-07T10:00:00Z"
    assert formatted["stopped_at"] == "2026-12-07T10:00:00Z"


def test_fence_cli_unavailable_credit_store_still_acts_on_book_and_exits_one(
    pg_dsn: str,
    scratch_schema: str,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """When the credit store cannot be opened or fails, status and stop still act on the book."""
    cfg = _make_cfg(pg_dsn, scratch_schema)
    raw_store = InMemoryStore()
    book_id = _apply_schema(cfg, raw_store)

    marker_init = "FENCE_CLI_STORE_INIT_MARKER"

    def _failing_store_factory(_settings: Settings, **_kwargs: Any) -> Any:
        raise ConnectionError(f"store init down: {marker_init}")

    # 1. status with unavailable store: prints book state with ledger_mark=null and exits 1.
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        rc_status = fence_cli.main(
            ["status"],
            settings=cfg,
            store_factory=_failing_store_factory,
        )
    assert rc_status == 1
    assert any(
        r.levelno == logging.ERROR
        and r.getMessage() == "auction_fence.credit_store_unavailable error_type=ConnectionError"
        for r in caplog.records
    )
    mark_err_status = [
        r for r in caplog.records if r.getMessage().startswith("auction_fence.mark_unavailable ")
    ]
    assert len(mark_err_status) == 1
    assert mark_err_status[0].levelno == logging.ERROR
    assert mark_err_status[0].getMessage() == "auction_fence.mark_unavailable error_type=ConnectionError"
    status_lines = _extract_status_lines(caplog)
    assert len(status_lines) == 1
    assert status_lines[0][1]["book_id"] == book_id
    assert status_lines[0][1]["book_mark"] == 0
    assert status_lines[0][1]["ledger_mark"] is None
    assert status_lines[0][1]["rounds_paused"] is None
    assert status_lines[0][1]["stopped_at"] is None
    assert marker_init not in (caplog.text + capsys.readouterr().err)

    # 2. stop with unavailable store: stops the book in Postgres, logs mark_unavailable once, exits 1.
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        rc_stop = fence_cli.main(
            ["stop"],
            settings=cfg,
            store_factory=_failing_store_factory,
        )
    assert rc_stop == 1
    mark_err_stop = [
        r for r in caplog.records if r.getMessage().startswith("auction_fence.mark_unavailable ")
    ]
    assert len(mark_err_stop) == 1
    assert mark_err_stop[0].getMessage() == "auction_fence.mark_unavailable error_type=ConnectionError"
    stop_lines = _extract_status_lines(caplog)
    assert len(stop_lines) == 1
    assert stop_lines[0][1]["stopped_at"] is not None
    assert stop_lines[0][1]["stop_reason"] == "operator"
    assert stop_lines[0][1]["stop_ledger_mark"] == 1
    assert stop_lines[0][1]["ledger_mark"] is None
    assert marker_init not in (caplog.text + capsys.readouterr().err)

    # 3. clear with unavailable store: refuses to clear, prints status still stopped, exits 1.
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        rc_clear = fence_cli.main(
            ["clear", "--ledger-mark", "1"],
            settings=cfg,
            store_factory=_failing_store_factory,
        )
    assert rc_clear == 1
    assert any(
        r.levelno == logging.ERROR
        and r.getMessage() == "auction_fence.mark_unavailable error_type=ConnectionError"
        for r in caplog.records
    )
    clear_lines = _extract_status_lines(caplog)
    assert len(clear_lines) == 1
    assert clear_lines[0][1]["stopped_at"] is not None
    assert clear_lines[0][1]["stop_ledger_mark"] == 1
    assert clear_lines[0][1]["ledger_mark"] is None

    # 4. stop where reading the store mark works but writing fails: keeps readable ledger_mark in status.
    marker_write = "FENCE_CLI_MARK_WRITE_MARKER"
    raw_store.put_pool_book_mark(book_id, 0)
    write_fail_store = _ClosableMarkStore(
        raw_store,
        on_put=lambda _bid, _m, _real: (_ for _ in ()).throw(
            RuntimeError(f"put failed: {marker_write}")
        ),
    )
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        rc_write_fail = fence_cli.main(["stop"], settings=cfg, store=write_fail_store)
    assert rc_write_fail == 1
    assert any(
        r.levelno == logging.ERROR
        and r.getMessage() == "auction_fence.mark_unavailable error_type=RuntimeError"
        for r in caplog.records
    )
    wf_lines = _extract_status_lines(caplog)
    assert len(wf_lines) == 1
    assert wf_lines[0][1]["stopped_at"] is not None
    assert wf_lines[0][1]["stop_ledger_mark"] == 1
    assert wf_lines[0][1]["ledger_mark"] == 0
    assert marker_write not in (caplog.text + capsys.readouterr().err)


def test_fence_cli_clear_refused_logs_reason_prints_status_and_changes_nothing(
    pg_dsn: str,
    scratch_schema: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Every ClearRefused reason logs at ERROR, leaves the book unchanged, prints status, and exits 1."""
    cfg = _make_cfg(pg_dsn, scratch_schema)
    store = InMemoryStore()
    book_id = _apply_schema(cfg, store)

    # 1. not_stopped on a running book.
    caplog.clear()
    with caplog.at_level(logging.INFO):
        rc_not_stopped = fence_cli.main(
            ["clear", "--ledger-mark", "1"],
            settings=cfg,
            store=store,
        )
    assert rc_not_stopped == 1
    assert any(
        r.levelno == logging.ERROR
        and r.getMessage() == "auction_fence.clear_refused reason=not_stopped"
        for r in caplog.records
    )
    lines1 = _extract_status_lines(caplog)
    assert len(lines1) == 1
    assert lines1[0][1]["stopped_at"] is None
    assert lines1[0][1]["book_mark"] == 0

    # Stop the book (stop_ledger_mark = 1).
    assert fence_cli.main(["stop"], settings=cfg, store=store) == 0

    # 2. other_mark with wrong number.
    caplog.clear()
    with caplog.at_level(logging.INFO):
        rc_other = fence_cli.main(
            ["clear", "--ledger-mark", "99"],
            settings=cfg,
            store=store,
        )
    assert rc_other == 1
    assert any(
        r.levelno == logging.ERROR
        and r.getMessage() == "auction_fence.clear_refused reason=other_mark"
        for r in caplog.records
    )
    lines2 = _extract_status_lines(caplog)
    assert len(lines2) == 1
    assert lines2[0][1]["stopped_at"] is not None
    assert lines2[0][1]["stop_ledger_mark"] == 1

    # 3. mark_moved when credit store moved past stop_ledger_mark.
    store.put_pool_book_mark(book_id, 5)
    caplog.clear()
    with caplog.at_level(logging.INFO):
        rc_moved = fence_cli.main(
            ["clear", "--ledger-mark", "1"],
            settings=cfg,
            store=store,
        )
    assert rc_moved == 1
    assert any(
        r.levelno == logging.ERROR
        and r.getMessage() == "auction_fence.clear_refused reason=mark_moved"
        for r in caplog.records
    )
    lines3 = _extract_status_lines(caplog)
    assert len(lines3) == 1
    assert lines3[0][1]["stopped_at"] is not None
    assert lines3[0][1]["stop_ledger_mark"] == 1
    assert lines3[0][1]["ledger_mark"] == 5


def test_fence_cli_missing_fence_table_logs_missing_once_and_exits_one(
    pg_dsn: str,
    scratch_schema: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """When auction_fence is missing, every sub-command logs auction_fence.missing and exits 1."""
    cfg = _make_cfg(pg_dsn, scratch_schema)
    store = InMemoryStore()
    _apply_schema(cfg, store)

    with psycopg.connect(pg_dsn, autocommit=True) as conn:
        conn.execute(
            sql.SQL("DROP TABLE {}.auction_fence").format(sql.Identifier(scratch_schema))
        )

    for argv in (["status"], ["stop"], ["clear", "--ledger-mark", "1"]):
        caplog.clear()
        with caplog.at_level(logging.INFO):
            rc = fence_cli.main(argv, settings=cfg, store=store)
        assert rc == 1
        missing = [r for r in caplog.records if r.getMessage() == "auction_fence.missing"]
        assert len(missing) == 1
        assert missing[0].levelno == logging.ERROR
        assert not any(
            r.getMessage().startswith("auction_fence.failed ") for r in caplog.records
        )
        assert _extract_status_lines(caplog) == []


def test_fence_cli_resting_unreadable_prints_null_resting_and_exits_one(
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """When resting counts cannot be read, the status line carries null resting and exits 1."""
    marker = "RESTING_FAIL_CLI_MARKER"
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url="postgresql://user:pw@localhost/auction",
    )

    class _StubFence:
        def state(self) -> FenceState:
            return FenceState(
                mark=4,
                verified_at=datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC),
                stopped_at=None,
                stop_reason="",
                stop_ledger_mark=None,
            )

        def ledger_mark(self) -> int | None:
            return 4

        def paused(self) -> bool:
            return False

    class _RestingFailBook:
        def book_id(self) -> str:
            return "abcdef012345"

        def resting_orders(self) -> tuple[RestingOrders, ...]:
            raise RuntimeError(f"resting failed: {marker}")

    class _StubService:
        fence = _StubFence()
        book = _RestingFailBook()
        closed = False

        def close(self) -> None:
            self.closed = True

    svc = _StubService()
    with caplog.at_level(logging.DEBUG):
        rc = fence_cli.main(["status"], settings=cfg, service=svc)
    assert rc == 1
    assert svc.closed is True
    lines = _extract_status_lines(caplog)
    assert len(lines) == 1
    assert lines[0][1] == {
        "book_id": "abcdef012345",
        "book_mark": 4,
        "ledger_mark": 4,
        "rounds_paused": False,
        "verified_at": "2026-12-07T12:00:00Z",
        "stopped_at": None,
        "stop_reason": None,
        "stop_ledger_mark": None,
        "resting": None,
    }
    assert any(
        r.levelno == logging.ERROR
        and re.fullmatch(
            r"auction_fence\.resting_unavailable error_type=RuntimeError where=[^:\s]+:[^:\s]+:\d+",
            r.getMessage(),
        )
        for r in caplog.records
    )
    captured = capsys.readouterr()
    assert marker not in (caplog.text + captured.out + captured.err)
    assert all(r.exc_info is None for r in caplog.records)


def test_fence_cli_unexpected_init_run_and_close_failures_exit_one_and_sanitize(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Unexpected errors during setup, execution, or close log fixed events and exit 1."""
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url="postgresql://user:pw@localhost/auction",
    )

    # 1. init_sentry fails.
    sentry_marker = "SENTRY_FENCE_MARKER"
    monkeypatch.setattr(
        fence_cli,
        "init_sentry",
        lambda _s: (_ for _ in ()).throw(RuntimeError(f"sentry boom: {sentry_marker}")),
    )
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        assert fence_cli.main(["status"], settings=cfg) == 1
    assert any(
        r.levelno == logging.ERROR
        and re.fullmatch(
            r"auction_fence\.failed error_type=RuntimeError where=[^:\s]+:[^:\s]+:\d+",
            r.getMessage(),
        )
        for r in caplog.records
    )
    assert sentry_marker not in (caplog.text + capsys.readouterr().err)
    monkeypatch.setattr(fence_cli, "init_sentry", lambda _s: None)

    # 2. service_factory fails after store_factory succeeded, and store.close also raises.
    init_marker = "INIT_FENCE_MARKER"
    store_close_marker = "STORE_CLOSE_FENCE_MARKER"
    built = _ClosableMarkStore(
        InMemoryStore(),
        close_error=OSError(f"store close boom: {store_close_marker}"),
    )
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        rc_init = fence_cli.main(
            ["status"],
            settings=cfg,
            store_factory=lambda _s, **_k: built,
            service_factory=lambda _s, *, store: (_ for _ in ()).throw(
                RuntimeError(f"build boom: {init_marker}")
            ),
        )
    assert rc_init == 1
    assert built.close_calls == 1
    assert any(
        r.levelno == logging.ERROR
        and re.fullmatch(
            r"auction_fence\.init_failed error_type=RuntimeError where=[^:\s]+:[^:\s]+:\d+",
            r.getMessage(),
        )
        for r in caplog.records
    )
    assert any(
        r.levelno == logging.ERROR
        and re.fullmatch(
            r"auction_fence\.store_close_failed error_type=OSError where=[^:\s]+:[^:\s]+:\d+",
            r.getMessage(),
        )
        for r in caplog.records
    )
    combined_init = caplog.text + capsys.readouterr().err
    assert init_marker not in combined_init
    assert store_close_marker not in combined_init

    # 3. Unexpected error during execution (e.g., BookStopped with a reason other than missing,
    #    or OperationalError) logs auction_fence.failed and closes both service and built store.
    run_marker = "RUN_FENCE_MARKER"
    close_marker = "SVC_CLOSE_FENCE_MARKER"
    built2 = _ClosableMarkStore(
        InMemoryStore(),
        close_error=OSError(f"store close 2: {store_close_marker}"),
    )

    class _ExplodingService:
        def __init__(self, exc: Exception) -> None:
            self._exc = exc
            self.close_calls = 0

        @property
        def fence(self) -> Any:
            raise self._exc

        def close(self) -> None:
            self.close_calls += 1
            raise OSError(f"svc close boom: {close_marker}")

    for exc, expected_type in (
        (RuntimeError(f"db broke: {run_marker}"), "RuntimeError"),
        (BookStopped("stopped"), "BookStopped"),
    ):
        svc_err = _ExplodingService(exc)
        built2.close_calls = 0
        caplog.clear()
        with caplog.at_level(logging.DEBUG):
            rc_err = fence_cli.main(
                ["status"],
                settings=cfg,
                store_factory=lambda _s, **_k: built2,
                service_factory=lambda _s, *, store, s=svc_err: s,
            )
        assert rc_err == 1
        assert svc_err.close_calls == 1
        assert built2.close_calls == 1
        assert any(
            r.levelno == logging.ERROR
            and re.fullmatch(
                rf"auction_fence\.failed error_type={expected_type} where=[^:\s]+:[^:\s]+:\d+",
                r.getMessage(),
            )
            for r in caplog.records
        )
        assert any(
            r.levelno == logging.ERROR
            and re.fullmatch(
                r"auction_fence\.close_failed error_type=OSError where=[^:\s]+:[^:\s]+:\d+",
                r.getMessage(),
            )
            for r in caplog.records
        )
        assert any(
            r.levelno == logging.ERROR
            and re.fullmatch(
                r"auction_fence\.store_close_failed error_type=OSError where=[^:\s]+:[^:\s]+:\d+",
                r.getMessage(),
            )
            for r in caplog.records
        )
        combined_err = caplog.text + capsys.readouterr().err
        for marker in (run_marker, close_marker, store_close_marker):
            assert marker not in combined_err
        assert all(r.exc_info is None for r in caplog.records)

    # 4. Successful status whose service.close() raises still exits 1.
    class _OkThenCloseErrorService:
        class _Fence:
            def state(self) -> FenceState:
                return FenceState(
                    mark=1,
                    verified_at=None,
                    stopped_at=None,
                    stop_reason="",
                    stop_ledger_mark=None,
                )

            def ledger_mark(self) -> int | None:
                return 1

            def paused(self) -> bool:
                return False

        class _Book:
            def book_id(self) -> str:
                return "0123456789ab"

            def resting_orders(self) -> tuple[RestingOrders, ...]:
                return ()

        fence = _Fence()
        book = _Book()

        def close(self) -> None:
            raise OSError(f"close fail: {close_marker}")

    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        rc_close_only = fence_cli.main(
            ["status"],
            settings=cfg,
            service=_OkThenCloseErrorService(),
        )
    assert rc_close_only == 1
    assert len(_extract_status_lines(caplog)) == 1
    assert any(
        r.levelno == logging.ERROR and r.getMessage().startswith("auction_fence.close_failed ")
        for r in caplog.records
    )
    assert close_marker not in (caplog.text + capsys.readouterr().err)


def test_fence_cli_pause_and_resume_lifecycle(
    pg_dsn: str,
    scratch_schema: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """pause and resume update the switch in the credit store, log at INFO, and print status."""
    cfg = _make_cfg(pg_dsn, scratch_schema)
    store = InMemoryStore()
    book_id = _apply_schema(cfg, store)

    # Pause writes True, logs auction_fence.rounds_paused, and prints rounds_paused=true.
    caplog.clear()
    with caplog.at_level(logging.INFO):
        rc_pause = fence_cli.main(["pause"], settings=cfg, store=store)
    assert rc_pause == 0
    assert store.get_pool_rounds_paused() is True
    paused_logs = [
        r for r in caplog.records if r.getMessage() == "auction_fence.rounds_paused"
    ]
    assert len(paused_logs) == 1
    assert paused_logs[0].levelno == logging.INFO
    status_after_pause = _extract_status_lines(caplog)
    assert len(status_after_pause) == 1
    assert status_after_pause[0][1]["book_id"] == book_id
    assert status_after_pause[0][1]["rounds_paused"] is True

    # status reports rounds_paused=true without changing the switch.
    caplog.clear()
    with caplog.at_level(logging.INFO):
        rc_status = fence_cli.main(["status"], settings=cfg, store=store)
    assert rc_status == 0
    assert _extract_status_lines(caplog)[0][1]["rounds_paused"] is True

    # Resume writes False, logs auction_fence.rounds_resumed, and prints rounds_paused=false.
    caplog.clear()
    with caplog.at_level(logging.INFO):
        rc_resume = fence_cli.main(["resume"], settings=cfg, store=store)
    assert rc_resume == 0
    assert store.get_pool_rounds_paused() is False
    resumed_logs = [
        r for r in caplog.records if r.getMessage() == "auction_fence.rounds_resumed"
    ]
    assert len(resumed_logs) == 1
    assert resumed_logs[0].levelno == logging.INFO
    status_after_resume = _extract_status_lines(caplog)
    assert len(status_after_resume) == 1
    assert status_after_resume[0][1]["rounds_paused"] is False


def test_fence_cli_pause_and_resume_write_switch_even_when_exchange_db_unreadable(
    pg_dsn: str,
    scratch_schema: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """When the exchange database cannot be read, pause and resume write the switch, log the error, and exit 0."""
    cfg = _make_cfg(pg_dsn, scratch_schema)
    store = InMemoryStore()
    _apply_schema(cfg, store)

    with psycopg.connect(pg_dsn, autocommit=True) as conn:
        conn.execute(
            sql.SQL("DROP TABLE {}.auction_fence").format(sql.Identifier(scratch_schema))
        )

    caplog.clear()
    with caplog.at_level(logging.INFO):
        rc_pause = fence_cli.main(["pause"], settings=cfg, store=store)
    assert rc_pause == 0
    assert store.get_pool_rounds_paused() is True
    assert any(
        r.levelno == logging.INFO and r.getMessage() == "auction_fence.rounds_paused"
        for r in caplog.records
    )
    assert any(
        r.levelno == logging.ERROR and r.getMessage() == "auction_fence.missing"
        for r in caplog.records
    )
    assert _extract_status_lines(caplog) == []

    caplog.clear()
    with caplog.at_level(logging.INFO):
        rc_resume = fence_cli.main(["resume"], settings=cfg, store=store)
    assert rc_resume == 0
    assert store.get_pool_rounds_paused() is False
    assert any(
        r.levelno == logging.INFO and r.getMessage() == "auction_fence.rounds_resumed"
        for r in caplog.records
    )
    assert any(
        r.levelno == logging.ERROR and r.getMessage() == "auction_fence.missing"
        for r in caplog.records
    )
    assert _extract_status_lines(caplog) == []


def test_fence_cli_pause_resume_exit_zero_and_status_exits_one_when_exchange_down(
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """When state() raises OperationalError, pause and resume exit 0 while status exits 1."""
    cfg = _make_cfg("postgresql://user:pw@localhost/auction", "auction")
    store = InMemoryStore()
    detail_marker = "EXCHANGE_DOWN_DETAIL_MARKER"

    class _DownExchangePool:
        def connection(self) -> Any:
            raise psycopg.OperationalError(f"exchange unreachable: {detail_marker}")

    class _DownExchangeBook:
        def book_id(self) -> str:
            raise psycopg.OperationalError(f"exchange unreachable: {detail_marker}")

        def resting_orders(self) -> tuple[RestingOrders, ...]:
            raise psycopg.OperationalError(f"exchange unreachable: {detail_marker}")

    class _DownExchangeService:
        def __init__(self) -> None:
            self.book = _DownExchangeBook()
            self.fence = BookFence(
                _DownExchangePool(),  # type: ignore[arg-type]
                store,
                book_id=self.book.book_id,
            )

        def close(self) -> None:
            return None

    svc = _DownExchangeService()

    # pause succeeds and exits 0 while logging the exchange status read error.
    caplog.clear()
    with caplog.at_level(logging.INFO):
        rc_pause = fence_cli.main(["pause"], settings=cfg, service=svc)
    assert rc_pause == 0
    assert store.get_pool_rounds_paused() is True
    assert any(
        r.levelno == logging.INFO and r.getMessage() == "auction_fence.rounds_paused"
        for r in caplog.records
    )
    assert any(
        r.levelno == logging.ERROR
        and r.getMessage().startswith("auction_fence.failed error_type=OperationalError where=")
        for r in caplog.records
    )
    assert detail_marker not in (caplog.text + capsys.readouterr().err)

    # status against the same down exchange still exits 1.
    caplog.clear()
    with caplog.at_level(logging.INFO):
        rc_status = fence_cli.main(["status"], settings=cfg, service=svc)
    assert rc_status == 1
    assert any(
        r.levelno == logging.ERROR
        and r.getMessage().startswith("auction_fence.failed error_type=OperationalError where=")
        for r in caplog.records
    )
    assert detail_marker not in (caplog.text + capsys.readouterr().err)

    # resume succeeds and exits 0 while logging the exchange status read error.
    caplog.clear()
    with caplog.at_level(logging.INFO):
        rc_resume = fence_cli.main(["resume"], settings=cfg, service=svc)
    assert rc_resume == 0
    assert store.get_pool_rounds_paused() is False
    assert any(
        r.levelno == logging.INFO and r.getMessage() == "auction_fence.rounds_resumed"
        for r in caplog.records
    )
    assert any(
        r.levelno == logging.ERROR
        and r.getMessage().startswith("auction_fence.failed error_type=OperationalError where=")
        for r in caplog.records
    )
    assert detail_marker not in (caplog.text + capsys.readouterr().err)


def test_fence_cli_pause_write_and_read_failures_log_mark_unavailable_and_exit_one(
    pg_dsn: str,
    scratch_schema: str,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A failing switch write or read logs auction_fence.mark_unavailable, prints status, and exits 1."""
    cfg = _make_cfg(pg_dsn, scratch_schema)
    raw_store = InMemoryStore()
    book_id = _apply_schema(cfg, raw_store)
    raw_store.put_pool_book_mark(book_id, 4)

    # 1. pause fails to write: logs mark_unavailable, does not log rounds_paused, prints status, exits 1.
    write_marker = "PAUSE_WRITE_SECRET_MARKER"
    write_fail_store = _ClosableMarkStore(
        raw_store,
        on_put_pause=lambda _paused, _real: (_ for _ in ()).throw(
            ConnectionError(f"pause write failed: {write_marker}")
        ),
    )
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        rc_pause_fail = fence_cli.main(["pause"], settings=cfg, store=write_fail_store)
    assert rc_pause_fail == 1
    assert raw_store.get_pool_rounds_paused() is False
    assert any(
        r.levelno == logging.ERROR
        and r.getMessage() == "auction_fence.mark_unavailable error_type=ConnectionError"
        for r in caplog.records
    )
    assert not any(r.getMessage() == "auction_fence.rounds_paused" for r in caplog.records)
    pause_fail_status = _extract_status_lines(caplog)
    assert len(pause_fail_status) == 1
    assert pause_fail_status[0][1]["ledger_mark"] == 4
    assert pause_fail_status[0][1]["rounds_paused"] is False
    assert write_marker not in (caplog.text + capsys.readouterr().err)

    # 2. resume fails to write: logs mark_unavailable, does not log rounds_resumed, exits 1.
    raw_store.put_pool_rounds_paused(True)
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        rc_resume_fail = fence_cli.main(["resume"], settings=cfg, store=write_fail_store)
    assert rc_resume_fail == 1
    assert raw_store.get_pool_rounds_paused() is True
    assert any(
        r.levelno == logging.ERROR
        and r.getMessage() == "auction_fence.mark_unavailable error_type=ConnectionError"
        for r in caplog.records
    )
    assert not any(r.getMessage() == "auction_fence.rounds_resumed" for r in caplog.records)
    resume_fail_status = _extract_status_lines(caplog)
    assert len(resume_fail_status) == 1
    assert resume_fail_status[0][1]["rounds_paused"] is True

    # 3. status when ledger_mark works but rounds_paused cannot be read: rounds_paused is null, exits 1.
    read_marker = "PAUSE_READ_SECRET_MARKER"
    read_fail_store = _ClosableMarkStore(
        raw_store,
        on_get_pause=lambda _real: (_ for _ in ()).throw(
            ValueError(f"corrupt pause row: {read_marker}")
        ),
    )
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        rc_read_fail = fence_cli.main(["status"], settings=cfg, store=read_fail_store)
    assert rc_read_fail == 1
    mark_errors = [
        r for r in caplog.records if r.getMessage().startswith("auction_fence.mark_unavailable ")
    ]
    assert len(mark_errors) == 1
    assert mark_errors[0].getMessage() == "auction_fence.mark_unavailable error_type=ValueError"
    read_fail_status = _extract_status_lines(caplog)
    assert len(read_fail_status) == 1
    assert read_fail_status[0][1]["ledger_mark"] == 4
    assert read_fail_status[0][1]["rounds_paused"] is None
    assert read_marker not in (caplog.text + capsys.readouterr().err)
